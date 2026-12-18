"""Extract exact original evidence items from an Ask session's tool events
(``plx.open``, ``plx.read_document``, ``plx.read_web_link``, ``plx.search``,
``plx.sql`` and ``plx.object``),
expand session short refs back to full handles, suppress unread search noise,
and attach direct external source URLs."""

from __future__ import annotations

import json
from pathlib import Path
import logging
import re
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote, unquote

from operating import open_refs

from .ask_queries import rid_of
from .ask_refs import source_mark
from .serving import object_url as source_object_url, open_url as source_open_url, record_words, system_of
from .source_links import (LinkReader, attachment_names, mailbox_copies, no_link_reason,
                           resolve_external_links_batch)


# No cut on items or rows (owner 11-23: no top-N on what Ask shows). The list is what the
# answer stands on (``Answered``): documents and records it opened, and rows and records it
# names or references; a row or hit only read on the way is not in it (12-02: Vince's
# 12-01 freight answer listed POs the session merely looked at). The 60-item, 40/12-row,
# 25/20/15-entry and search-noise cuts went with that rule.
LOG = logging.getLogger(__name__)
_MAX_EXCERPT_CHARS = 240
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_OBJECT_ID_RE = re.compile(
    r"^(PurchaseOrder|SalesOrder|SalesInvoice|SalesQuote|Quote|PurchaseInvoice|"
    r"Customer|Supplier|Product|Batch|Lot|Receipt|Shipment|CalendarEvent|MCTask|MCApproval):"
    r"([^:\s]+):(.+)$"
)
_FILENAME_EXT_RE = re.compile(
    r"\.(?:pdf|xlsx?|xlsm|csv|docx?|pptx?|msg|eml|txt|png|jpe?g|webp|gif|zip)$",
    re.IGNORECASE,
)
_RE_FWD_PREFIX_RE = re.compile(r"^(?:(?:re|fw|fwd|aw)\s*:\s*)+", re.IGNORECASE)

_VALID_SYSTEMS = frozenset({
    "BC",
    "Portal",
    "Sage",
    "FileMaker",
    "Email",
    "Teams",
    "File",
    "MC",
    "Calendar",
    "Planner",
    "Workbench",
})

_HANDLE_PREFIXES = (
    "graph-mail://",
    "sharepoint://",
    "sharepoint-list://",
    "teams-chat://",
    "teams-channel://",
    "calendar-event://",
    "meeting-transcript://",
    "planner-task://",
    "bc://",
    "api://",
    "portal://",
    "mc://",
    "mission-control://",
    "original://",
    "https://",
)

_HANDLE_COLS = frozenset({
    "handle",
    "file_handle",
    "message_handle",
    "source_handle",
    "mail_handle",
    "email_handle",
    "attachment_handle",
    "meeting_handle",
    "record_handle",
    "document_handle",
    "doc_handle",
    "item_handle",
    "po_handle",
    "so_handle",
    "invoice_handle",
    "thread_handle",
    "citation",
    "l1_handle",
    "original_url",
    "web_url",
    "web_link",
})

_OBJECT_ID_COLS = frozenset({
    "object_id",
    "record_id",
    "entity_id",
})

_VIEW_TO_TYPE: dict[str, tuple[str, str]] = {
    "purchase_orders": ("PurchaseOrder", "Purchase order"),
    "purchase_order_lines": ("PurchaseOrder", "Purchase order"),
    "sales_orders": ("SalesOrder", "Sales order"),
    "sales_order_lines": ("SalesOrder", "Sales order"),
    "sales_invoices": ("SalesInvoice", "Sales invoice"),
    "sales_invoice_lines": ("SalesInvoice", "Sales invoice"),
    "supplier_invoices": ("PurchaseInvoice", "Supplier invoice"),
    "supplier_balances": ("Supplier", "Supplier balance"),
    "customer_balances": ("Customer", "Customer balance"),
    "quotes": ("Quote", "Quote"),
    "sales_quotes": ("Quote", "Quote"),
    "customers": ("Customer", "Customer"),
    "suppliers": ("Supplier", "Supplier"),
    "products": ("Product", "Product"),
    "stock": ("Product", "Inventory"),
    "batches": ("Batch", "Production batch"),
    "production_batches": ("Batch", "Production batch"),
    "receipts": ("Receipt", "Receipt"),
    "receipt_lines": ("Receipt", "Receipt"),
    "lots": ("Lot", "Lot"),
    "freight_bills": ("FreightBill", "Freight bill"),
    "staff": ("Person", "Staff"),
    "mail": ("Email", "Email"),
    "emails": ("Email", "Email"),
    "attachments": ("EmailAttachment", "Email attachment"),
    "teams_messages": ("TeamsMessage", "Teams message"),
    "sharepoint_files": ("File", "SharePoint file"),
    "meetings": ("CalendarEvent", "Calendar event"),
    "meeting_transcripts": ("CalendarEvent", "Meeting transcript"),
    "records": ("Record", "Business record"),
    "record_links": ("Record", "Business record"),
}

_VIEW_TO_SYSTEM: dict[str, str] = {
    "purchase_orders": "BC",
    "purchase_order_lines": "BC",
    "sales_orders": "Sage",
    "sales_order_lines": "Sage",
    "sales_invoices": "Sage",
    "sales_invoice_lines": "Sage",
    "supplier_invoices": "Sage",
    "supplier_balances": "Sage",
    "customer_balances": "Sage",
    "receivable_documents": "Sage",
    "quotes": "BC",
    "sales_quotes": "BC",
    "customers": "BC",
    "suppliers": "BC",
    "products": "BC",
    "stock": "Portal",
    "batches": "Portal",
    "production_batches": "Portal",
    "receipts": "Portal",
    "receipt_lines": "Portal",
    "lots": "Portal",
    "freight_bills": "Portal",
    "staff": "Portal",
    "mail": "Email",
    "emails": "Email",
    "attachments": "Email",
    "teams_messages": "Teams",
    "sharepoint_files": "File",
    "meetings": "Calendar",
    "meeting_transcripts": "Calendar",
}

_TYPE_TO_KIND: dict[str, str] = {
    "PurchaseOrder": "Purchase order",
    "SalesOrder": "Sales order",
    "SalesInvoice": "Sales invoice",
    "SalesQuote": "Quote",
    "Quote": "Quote",
    "PurchaseInvoice": "Supplier invoice",
    "Customer": "Customer",
    "Supplier": "Supplier",
    "Product": "Product",
    "Batch": "Production batch",
    "Lot": "Lot",
    "Receipt": "Receipt",
    "Shipment": "Shipment",
    "CalendarEvent": "Calendar event",
    "MCTask": "Mission Control task",
    "MCApproval": "Mission Control approval",
}


def _tool_name(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith("mcp__"):
        parts = text.split("__", 2)
        if len(parts) == 3:
            text = parts[2]
    if text.startswith("plx_"):
        text = "plx." + text[len("plx_"):]
    return text


def _unwrap(value: Any, _depth: int = 0) -> Optional[str]:
    """A value as display text: the text of an ``untrusted_text`` envelope (the host's output
    boundary wraps every source-written value in one, at any depth: an address's ``address``
    or ``name`` can itself be an envelope), a person's name or address, never a container's
    repr. A string that is itself a serialized envelope (JSON or a Python repr, as a value
    stringified upstream arrives) is read as that envelope, else it stays as written."""
    if value is None or _depth > 6:
        return None
    if isinstance(value, Mapping):
        if "untrusted_text" in value:
            inner = value["untrusted_text"]
        elif "display_name" in value or "displayName" in value or "name" in value:
            inner = value.get("display_name") or value.get("displayName") or value.get("name")
        elif "email" in value or "address" in value or "emailAddress" in value:
            inner = value.get("email") or value.get("address") or value.get("emailAddress")
        elif "l1_handle" in value:
            inner = value["l1_handle"]
        else:
            return None
        return _unwrap(inner, _depth + 1)
    if isinstance(value, (list, tuple)):
        parts = [p for p in (_unwrap(v, _depth + 1) for v in value[:4]) if p]
        return ", ".join(parts) if parts else None
    text = str(value).strip()
    if text.startswith(("{", "[")) and "untrusted_text" in text:
        parsed = _envelope_text(text)
        if parsed is not None:
            return _unwrap(parsed, _depth + 1)
    if not text or text.lower() in ("null", "none", "undefined", "[]", "{}"):
        return None
    return text


def display_text(value: Any) -> Optional[str]:
    """``_unwrap``: a value as display text (envelopes unwrapped), for every card that shows
    a source's sender, subject or title."""
    return _unwrap(value)


def _envelope_text(text: str) -> Any:
    """A serialized value (JSON, else a Python literal: ``ast.literal_eval`` evaluates no
    code) or None when it is not one."""
    try:
        return json.loads(text)
    except ValueError:
        pass
    import ast
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None


def _parsed(raw: Any) -> Any:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                return json.loads(s)
            except ValueError:
                return None
    return None


def _normalize_calendar_object_id(raw: str) -> Optional[str]:
    if not raw.startswith("CalendarEvent:"):
        return None
    _, _, rest = raw.partition(":")
    _, _, key_str = rest.partition(":")
    key_str = key_str.strip()
    if not (key_str.startswith("{") and key_str.endswith("}")):
        return None
    try:
        parsed = json.loads(key_str)
    except ValueError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    mbx = parsed.get("mailbox")
    ev_id = parsed.get("id")
    if isinstance(mbx, str) and mbx.strip() and isinstance(ev_id, str) and ev_id.strip():
        return f"calendar-event://{mbx.strip()}/{quote(unquote(ev_id.strip()), safe='')}"
    return None


def _build_ref_map(events: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Build ``{short_ref: full_handle}`` from every non-error event in this session so
    short refs (``graph-mail://r.xxxx``, ``sharepoint://r.xxxx``, etc.) in ``plx.open`` /
    ``plx.read_document`` arguments or results always resolve to their exact full handle."""
    ref_map: dict[str, str] = {}

    def register(handle: Any, explicit_ref: Any = None) -> None:
        h = _unwrap(handle)
        if not h or open_refs.is_ref(h):
            return
        if not h.startswith(_HANDLE_PREFIXES):
            return
        if isinstance(explicit_ref, str) and open_refs.is_ref(explicit_ref):
            ref_map.setdefault(explicit_ref, h)
        scheme = h.split("://", 1)[0]
        if scheme in open_refs.SCHEMES and len(h) >= open_refs.MIN_CHARS:
            ref_map.setdefault(open_refs.short(h), h)

    def walk(obj: Any) -> None:
        if isinstance(obj, Mapping):
            ref_val = obj.get("ref")
            for k, rk in (
                ("citation", "ref"), ("handle", "ref"), ("file_handle", "ref"),
                ("message_handle", "ref"), ("l1_handle", "ref"),
                ("email_handle", "email_ref"), ("attachment_handle", "attachment_ref"),
                ("po_handle", "po_ref"), ("order_handle", "order_ref"),
            ):
                if k in obj:
                    register(obj.get(k), obj.get(rk) if rk in obj else ref_val)
            for v in obj.values():
                if isinstance(v, (Mapping, list)):
                    walk(v)
        elif isinstance(obj, list):
            for entry in obj:
                if isinstance(entry, (Mapping, list)):
                    walk(entry)

    for event in events:
        if event.get("is_error"):
            continue
        raw_res = event.get("result")
        if isinstance(raw_res, str) and "://" in raw_res:
            open_refs.handles_in(raw_res, ref_map)
        res = _parsed(raw_res)
        if isinstance(res, Mapping):
            if not isinstance(raw_res, str):
                try:
                    open_refs.handles_in(json.dumps(res, default=str), ref_map)
                except (TypeError, ValueError):
                    pass
            walk(res)
            # Explicit SQL row.ref -> handle cell mapping
            if isinstance(res.get("columns"), list) and isinstance(res.get("rows"), list):
                cols = [str(c).strip().lower() for c in res["columns"]]
                h_idxs = [i for i, c in enumerate(cols) if c in _HANDLE_COLS]
                for row in res["rows"]:
                    if not isinstance(row, Mapping):
                        continue
                    cells = row.get("cells")
                    if not isinstance(cells, list):
                        continue
                    row_ref = row.get("ref")
                    for hi in h_idxs:
                        if hi < len(cells):
                            register(cells[hi], row_ref)
                    for cell in cells:
                        if isinstance(cell, str) and "://" in cell:
                            register(cell, row_ref)
    return ref_map


def _is_handle(value: Any, ref_map: Optional[Mapping[str, str]] = None) -> Optional[str]:
    text = _unwrap(value)
    if not text:
        return None
    if open_refs.is_ref(text):
        if ref_map and text in ref_map:
            return ref_map[text]
        return None
    if text.startswith("CalendarEvent:"):
        cal = _normalize_calendar_object_id(text)
        if cal:
            return cal
    if text.startswith(_HANDLE_PREFIXES):
        return text
    return None


def _clean_excerpt(raw: Any) -> Optional[str]:
    text = _unwrap(raw)
    if not text:
        return None
    cleaned = _HTML_TAG_RE.sub(" ", text)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_EXCERPT_CHARS:
        cleaned = cleaned[: _MAX_EXCERPT_CHARS - 1].rstrip() + "…"
    return cleaned


def _kind_for_handle(handle: str, view_kind: Optional[str] = None) -> str:
    if handle.startswith("graph-mail://"):
        if "#attachment=" in handle:
            return "Email attachment"
        return "Email"
    if handle.startswith("sharepoint-list://"):
        return "SharePoint list item"
    if handle.startswith("sharepoint://"):
        return "SharePoint file"
    if handle.startswith("teams-chat://"):
        return "Teams chat"
    if handle.startswith("teams-channel://"):
        return "Teams channel"
    if handle.startswith("calendar-event://"):
        return "Calendar event"
    if handle.startswith("meeting-transcript://"):
        return "Meeting transcript"
    if handle.startswith("planner-task://"):
        return "Planner task"
    if handle.startswith(("mc://", "mission-control://")):
        return "Mission Control"
    if handle.startswith("portal://"):
        return view_kind or "Portal record"
    if handle.startswith("original://"):
        return "Document"
    if handle.startswith("https://"):
        return "Web page"
    if view_kind:
        return view_kind
    words = record_words(handle)
    return words or "Record"


def _system_for_handle(handle: str, fallback: str = "BC") -> str:
    if handle.startswith(("https://", "sharepoint-list://")):
        return "File"
    if handle.startswith("portal://"):
        return "Portal"
    if handle.startswith("meeting-transcript://"):
        return "Calendar"
    sys_name = system_of(handle)
    return sys_name if sys_name in _VALID_SYSTEMS else fallback


def _system_for_binding(binding: str) -> str:
    b = binding.strip().lower()
    if b.startswith("bc"):
        return "BC"
    if b.startswith("portal"):
        return "Portal"
    if b.startswith("sage"):
        return "Sage"
    if b.startswith(("fm", "filemaker")):
        return "FileMaker"
    if b.startswith(("mc", "mission")):
        return "MC"
    if b.startswith(("meetings", "calendar")):
        return "Calendar"
    if b.startswith("planner"):
        return "Planner"
    return "BC"


def _first_field(mapping: Mapping[str, Any], keys: Sequence[str]) -> Optional[str]:
    for key in keys:
        val = _unwrap(mapping.get(key))
        if val:
            return val
    for nested_key in ("row", "fields", "metadata"):
        row = mapping.get(nested_key)
        if isinstance(row, Mapping):
            for key in keys:
                val = _unwrap(row.get(key))
                if val:
                    return val
    return None


def _teams_sender(who: Optional[str]) -> Optional[str]:
    """A Teams message's sender as a name. ``teams_messages.sender`` holds the Graph ``from``
    party as JSON text (``{"display_name": ..., "id": ..., "kind": "user"}``, every captured
    message that has a sender), which a ``plx.sql`` row carries as it is: read as that party,
    its name; any other text stays as written."""
    if not who or not who.startswith("{"):
        return who
    try:
        party = json.loads(who)
    except ValueError:
        return who
    return _unwrap(party) if isinstance(party, Mapping) else who


def _basename(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    cleaned = unquote(path).rstrip("/")
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    return cleaned.strip() or None


# a record's number by the generic names, in order; a reference to another record (an item
# or party code) last: a lot row's ``item_code`` is its product's, never the lot's number
NUMBER_KEYS: tuple[str, ...] = (
    "number", "no", "po_number", "so_number", "order_number", "invoice_number",
    "quote_number", "document_number", "batch_code", "batch_number", "code",
    "customer_code", "vendor_code", "supplier_code",
    "item_code", "item_no", "item_number", "product_code", "sku",
)


def _own_number(kind: str, mapping: Mapping[str, Any]) -> Optional[str]:
    """The number a record's row holds under its own kind's name (a Lot's ``lot_number``, a
    Production batch's ``batch_code``, a Sales order's ``order_number``)."""
    words = [w for w in re.split(r"[^a-z]+", str(kind or "").lower()) if w]
    for w in reversed(words):
        got = _first_field(mapping, (f"{w}_number", f"{w}_no", f"{w}_code"))
        # a placeholder ("N", "X", "-") is no number: then the record has none of its own
        if got and any(ch.isdigit() for ch in got):
            return got
    return None


def _has_own_column(kind: str, mapping: Mapping[str, Any]) -> bool:
    words = [w for w in re.split(r"[^a-z]+", str(kind or "").lower()) if w]
    keys = {f"{w}_{x}" for w in words for x in ("number", "no", "code")}
    return any(k in keys for k in mapping) or any(
        isinstance(mapping.get(n), Mapping) and any(k in keys for k in mapping[n])
        for n in ("row", "fields"))


def record_number(kind: str, mapping: Mapping[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """(the record's own number, the other record it is of): its kind's own number first,
    with the generic number (an item code) as context when that differs; else the generic
    number alone. One definition for every title an answer's source gets."""
    own = _own_number(kind, mapping)
    generic = _first_field(mapping, NUMBER_KEYS)
    if own:
        return own, (generic if generic and generic.lower() not in own.lower() else None)
    if generic and _has_own_column(kind, mapping):
        # a lot whose own number is blank: never titled by its item's code, said as of it
        return None, generic
    return generic, None


def _title_for(
    handle: str,
    kind: str,
    mapping: Mapping[str, Any],
    *,
    who: Optional[str] = None,
    number: Optional[str] = None,
    of: Optional[str] = None,
) -> str:
    raw = _first_field(mapping, (
        "subject",
        "title",
        "filename",
        "file_name",
        "name",
        "label",
        "chat_topic",
        "channel_name",
        "document_name",
        "item_name",
    ))
    if not raw:
        raw = _basename(_first_field(mapping, ("path", "file_path", "relative_path")))
    if handle.startswith(("bc://", "api://", "portal://", "mc://", "mission-control://", "record://")):
        if number and raw and number.lower() not in raw.lower():
            return f"{kind} {number} · {raw}"[:220]
        if number and of:   # a lot of an item: the lot's number, the item as context
            return f"{kind} {number} · {of}"[:220]
        if of and not number:   # no number of its own: what it is of
            return f"{kind} of {of}"[:220]
        if number:
            if who and who.lower() not in number.lower():
                return f"{kind} {number} · {who}"[:220]
            return f"{kind} {number}"[:220]
    if raw:
        return raw[:220]
    if who:
        return f"{kind} from {who}"[:220]
    if handle.startswith("https://"):
        return handle[:220]
    return kind


def _mapping_handle(mapping: Mapping[str, Any],
                    ref_map: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Source of one hit, in the same priority for extraction and presentation."""
    return (
        _is_handle(mapping.get("citation"), ref_map)
        or _is_handle(mapping.get("handle"), ref_map)
        or _is_handle(mapping.get("file_handle"), ref_map)
        or _is_handle(mapping.get("message_handle"), ref_map)
        or _is_handle(mapping.get("final_url"), ref_map)
        or _is_handle(mapping.get("url"), ref_map)
    )


def _extract_from_mapping(
    mapping: Mapping[str, Any],
    *,
    ref_map: Optional[Mapping[str, str]] = None,
    fallback_handle: Optional[str] = None,
    opened: bool = False,
    from_search: bool = False,
    view_type: Optional[str] = None,
    view_kind: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    handle = _mapping_handle(mapping, ref_map) or _is_handle(fallback_handle, ref_map)
    if not handle:
        return None
    kind = _kind_for_handle(handle, view_kind=view_kind)
    who = _first_field(mapping, (
        "from",
        "sender",
        "sender_name",
        "author",
        "organizer",
        "vendor_name",
        "vendor",
        "supplier_name",
        "supplier",
        "customer_name",
        "customer",
        "party",
        "counterparty",
    ))
    if handle.startswith(("teams-chat://", "teams-channel://")):
        who = _teams_sender(who)
    when = _first_field(mapping, (
        "sent_at",
        "received_at",
        "created_at",
        "modified_at",
        "last_modified",
        "start_at",
        "order_date",
        "invoice_date",
        "document_date",
        "posting_date",
        "due_date",
        "date",
        "at",
        "record_date",
        "as_of",
        "captured_at",
    ))
    number, of = record_number(kind, mapping)
    raw_text = _first_field(mapping, ("text", "said", "body", "content", "snippet", "body_preview"))
    excerpt = _clean_excerpt(
        _first_field(mapping, ("snippet", "text", "said", "body", "body_preview", "content"))
    )
    title = _title_for(handle, kind, mapping, who=who, number=number, of=of)
    fields_for_links: dict[str, Any] = {}
    for src in (
        mapping,
        mapping.get("row") if isinstance(mapping.get("row"), Mapping) else {},
        mapping.get("fields") if isinstance(mapping.get("fields"), Mapping) else {},
    ):
        # the ids a record's page is found by; never a URL the row carries (a record's link
        # is its system's own, ``resolve_external_links_batch``)
        for k in (
            "number",
            "no",
            "bc_number",
            "po_number",
            "so_number",
            "order_number",
            "invoice_number",
            "quote_number",
            "document_number",
            "erp_code",
            "code",
            "customer_code",
            "vendor_code",
            "item_code", "item_no", "item_number", "product_code", "sku", "batch_code",
        ):
            v = _unwrap(src.get(k)) if isinstance(src, Mapping) else None
            if v and k not in fields_for_links:
                fields_for_links[k] = v
    if number and "number" not in fields_for_links:
        fields_for_links["number"] = number
    sys_name = _system_for_handle(handle)
    in_app_url = None if handle.startswith("https://") else source_open_url(handle)
    # a file's own name and folder (never its display title): what ``machine_files`` judges
    file_name = _first_field(mapping, ("filename", "file_name", "name"))
    folder = _first_field(mapping, ("path", "folder", "file_path", "relative_path"))
    return {
        "_file_name": file_name,
        "_folder": folder,
        "handle": handle,
        "system": sys_name,
        "kind": kind,
        "title": title,
        "who": who[:140] if who else None,
        "when": when[:64] if when else None,
        "excerpt": excerpt,
        "opened": opened,
        "open_url": in_app_url,
        "_fields": fields_for_links,
        "_record_type": view_type,
        "_number": number,
        "_from_search": from_search,
        "_text": raw_text,
    }


def _extract_object_id_row(
    object_id: str,
    row_map: Mapping[str, Any],
    *,
    opened: bool = False,
    view_type: Optional[str] = None,
    view_kind: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    match = _OBJECT_ID_RE.match(object_id.strip())
    if not match:
        return None
    obj_type, binding, _ = match.groups()
    if obj_type == "CalendarEvent":
        cal = _normalize_calendar_object_id(object_id)
        if cal:
            return _extract_from_mapping(row_map, fallback_handle=cal, opened=opened, view_type="CalendarEvent", view_kind="Calendar event")
    kind = view_kind or _TYPE_TO_KIND.get(obj_type, obj_type)
    sys_name = _system_for_binding(binding)
    who = _first_field(row_map, ("vendor_name", "vendor", "supplier_name", "supplier", "customer_name", "customer", "party"))
    when = _first_field(row_map, ("order_date", "invoice_date", "document_date", "due_date", "date", "record_date", "as_of"))
    number, of = record_number(kind, row_map)
    label = _first_field(row_map, ("label", "name", "title", "subject"))
    if number and label and number.lower() not in label.lower():
        title = f"{kind} {number} · {label}"[:220]
    elif number and of:
        title = f"{kind} {number} · {of}"[:220]
    elif of:
        title = f"{kind} of {of}"[:220]
    elif number:
        title = f"{kind} {number} · {who}"[:220] if who and who.lower() not in number.lower() else f"{kind} {number}"[:220]
    elif label:
        title = label[:220]
    else:
        title = kind
    return {
        "handle": object_id.strip(),
        "system": sys_name,
        "kind": kind,
        "title": title,
        "who": who[:140] if who else None,
        "when": when[:64] if when else None,
        "excerpt": None,
        "opened": opened,
        "open_url": source_object_url(obj_type, object_id.strip()),
        "_fields": {},
        "_record_type": view_type or obj_type,
        "_number": number,
        "_from_search": False,
    }


def _merge_item(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    # One number can occur in different result rows. A merged card must never
    # point to one arbitrary row as the source of them all.
    if existing.get("_row_cite") != incoming.get("_row_cite"):
        existing.pop("_row_cite", None)
    if incoming.get("opened"):
        existing["opened"] = True
    if not incoming.get("_from_search"):
        existing["_from_search"] = False
    # Prefer a specific title over a generic fallback equal to kind
    if incoming.get("title") and (
        not existing.get("title")
        or existing["title"] == existing.get("kind")
        or (incoming.get("opened") and len(incoming["title"]) > len(existing["title"]))
    ):
        existing["title"] = incoming["title"]
    for field in ("who", "when", "excerpt", "_record_type", "_number", "_file_name", "_folder"):
        if not existing.get(field) and incoming.get(field):
            existing[field] = incoming[field]
    # the longest text read of it (an opened document over its search snippet)
    if len(str(incoming.get("_text") or "")) > len(str(existing.get("_text") or "")):
        existing["_text"] = incoming["_text"]
    if incoming.get("_fields"):
        existing.setdefault("_fields", {}).update(incoming["_fields"])


def _one_card_per_record(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``items`` with every item whose handle names the same record merged into the first
    (``_merge_item``), its distinct row readings joined; order kept, nothing dropped."""
    first: dict[str, dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for it in items:
        key = _canonical_key(str(it.get("handle") or ""))
        had = first.get(key)
        if had is None:
            first[key] = it
            out.append(it)
            continue
        said = [x for x in (had.get("excerpt"), it.get("excerpt")) if x]
        _merge_item(had, it)
        # what the answer said or referenced of the merged row still counts for the card
        had["_said"] = had.get("_said") or it.get("_said")
        for row in (it.get("_row"), *(it.get("_rows_also") or ())):
            if isinstance(row, tuple):
                had.setdefault("_rows_also", []).append(row)
        if len(said) == 2 and said[1] not in said[0]:
            had["excerpt"] = f"{said[0]}; {said[1]}"
    return out


def _canonical_key(handle: str) -> str:
    """Group superseded/versionless handles of the same item together while keeping
    distinct attachments separate."""
    if handle.startswith(("https://", "record://", "sql://")):
        return handle
    base, frag_sep, frag = handle.partition("#")
    if "/" in base:
        head, _, tail = base.rpartition("/")
        item = tail.partition("@")[0]
        canon = f"{head}/{item}"
    else:
        canon = base.rsplit("@", 1)[0]
    return f"{canon}#{frag}" if frag_sep else canon


def _cited_in_answer(item: Mapping[str, Any], answer_lower: str) -> bool:
    """Strict, non-fuzzy check for whether an evidence item is explicitly referenced in
    the final answer text. Never matches on bare party names alone (prevents wrong-party
    false positives)."""
    if not answer_lower:
        return False
    handle = str(item.get("handle") or "").strip().lower()
    if handle and handle.startswith("https://") and handle in answer_lower:
        return True
    num = str(item.get("_number") or "").strip()
    if len(num) >= 4:
        # Exact word-boundary match on record identifier (e.g. PO100109, PS-INV103095, NIUB01)
        if re.search(rf"(?<![a-z0-9]){re.escape(num.lower())}(?![a-z0-9])", answer_lower):
            return True
    title = str(item.get("title") or "").strip()
    if title:
        # Exact filename with extension (e.g. DHL_INVY0919838.pdf, BOL.pdf)
        if _FILENAME_EXT_RE.search(title) and title.lower() in answer_lower:
            return True
        # Distinctive exact subject/title (>= 14 chars after stripping RE:/FW:)
        clean_title = _RE_FWD_PREFIX_RE.sub("", title).strip().lower()
        if len(clean_title) >= 14 and clean_title != str(item.get("kind") or "").strip().lower():
            if clean_title in answer_lower:
                return True
    return False


def _view_meta(views: Sequence[str]) -> tuple[Optional[str], Optional[str], Optional[str], str]:
    """Return ``(record_type, kind, system, bare_view)`` for the first recognized SQL view.
    Multi-system views (such as ``records`` / ``record_links``) return ``None`` for system
    so rows derive their system from ``source_systems``/``system``/``handle`` rather than
    mislabeling as ``BC``."""
    for v in views:
        bare = str(v).strip().lower().split(".")[-1]
        if bare in _VIEW_TO_TYPE:
            vt, vk = _VIEW_TO_TYPE[bare]
            return vt, vk, _VIEW_TO_SYSTEM.get(bare), bare
    bare = str(views[0]).strip().lower().split(".")[-1] if views else "records"
    return None, None, _VIEW_TO_SYSTEM.get(bare), bare


def _extract_sql_card(
    card: Mapping[str, Any],
    *,
    ref_map: Mapping[str, str],
    add: Any,
) -> None:
    """Extract evidence from a ``plx.sql({"record": ...})`` card payload."""
    rec = card.get("record") if isinstance(card.get("record"), Mapping) else card
    if isinstance(rec, Mapping):
        item = _extract_from_mapping(rec, ref_map=ref_map, opened=True)
        if item:
            add(item)
        else:
            oid = _unwrap(rec.get("object_id"))
            if oid:
                add(_extract_object_id_row(oid, rec, opened=True))
    for key in ("linked", "neighbors", "related", "records"):
        entries = card.get(key)
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, Mapping):
                    item = _extract_from_mapping(entry, ref_map=ref_map, opened=False)
                    if item:
                        add(item)
                    else:
                        oid = _unwrap(entry.get("object_id"))
                        if oid:
                            add(_extract_object_id_row(oid, entry, opened=False))
    newest = card.get("newest")
    if isinstance(newest, list):
        for msg in newest:
            if isinstance(msg, Mapping):
                has_body = bool(_first_field(msg, ("body", "text", "said", "snippet")))
                add(_extract_from_mapping(msg, ref_map=ref_map, opened=has_body))


_TOKEN = re.compile(r"[a-z0-9]+")
_REF_ROW = re.compile(r"((?:sql|doc)://[0-9a-f]{20})(#row=([0-9]{1,5}))?")
_WINDOW = 8   # the longest run of words an identifier or title is matched as
_REPLY_MARKS = frozenset({"re", "fw", "fwd", "aw"})
_EXTENSIONS = frozenset({"pdf", "xlsx", "xls", "xlsm", "csv", "docx", "doc", "png", "jpg",
                         "jpeg", "webp", "gif", "msg", "eml", "txt", "pptx", "ppt", "zip"})
_SYSTEM_NAMES = {
    "bc": "BC",
    "portal": "Portal",
    "sage": "Sage",
    "filemaker": "FileMaker",
    "email": "Email",
    "mail": "Email",
    "teams": "Teams",
    "sharepoint": "File",
    "mc": "MC",
    "mission": "MC",
    "calendar": "Calendar",
    "meetings": "Calendar",
    "planner": "Planner",
}


def _row_ref(result: Mapping[str, Any], row: Mapping[str, Any]) -> tuple[str, Optional[int]]:
    """(result id, row number in the whole result) of one ``plx.sql`` row."""
    m = re.search(r"#row=([0-9]+)$", str(row.get("cite") or ""))
    try:
        index = int(m.group(1)) if m else None
    except ValueError:
        index = None
    return str(result.get("result") or ""), index


def _systems_of(value: Any) -> list[str]:
    text = _unwrap(value) or ""
    return [_SYSTEM_NAMES[w] for w in _TOKEN.findall(text.lower()) if w in _SYSTEM_NAMES]


def _row_system(row_map: Mapping[str, Any], default: Optional[str]) -> Optional[str]:
    """A row's system from its own ``source_systems`` or ``system`` (one system: that one),
    else from its ``handle`` when present, else the view's default (never ``BC`` for a Sage
    or multi-system view)."""
    for col in ("source_systems", "system"):
        got = list(dict.fromkeys(_systems_of(row_map.get(col))))
        if len(got) == 1:
            return got[0]
    h = _is_handle(row_map.get("handle"))
    if h:
        sys_name = _system_for_handle(h, fallback="")
        if sys_name:
            return sys_name
    return default


def _rows_system(col_names: Sequence[str], rows: Sequence[Any], default: Optional[str]) -> Optional[str]:
    """A whole result's system: the one ``source_systems`` or ``system`` every row names,
    else the view's default."""
    col = next((c for c in ("source_systems", "system") if c in col_names), None)
    if col is None:
        return default
    at = list(col_names).index(col)
    seen: set[str] = set()
    for row in rows:
        cells = row.get("cells") if isinstance(row, Mapping) else None
        if isinstance(cells, list) and at < len(cells):
            seen.update(_systems_of(cells[at]))
    return seen.pop() if len(seen) == 1 else default


_MESSAGE_SCHEMES = ("graph-mail://", "mail://", "teams-chat://", "teams-channel://")
_SNAPSHOT_CHARS = 400


def _cell_text(value: Any) -> str:
    text = _unwrap(value)
    if text is None and isinstance(value, (int, float)) and not isinstance(value, bool):
        text = str(value)
    return " ".join(str(text or "").split())


def _said_value(text: str) -> str:
    """A cell as people read it: a calendar day ("2025-12-04") as "4 Dec 2025", anything
    else (a time, a code, an amount) as read."""
    from datetime import date
    try:
        day = date.fromisoformat(text) if len(text) == 10 else None
    except ValueError:
        day = None
    return f"{day.day} {day:%b %Y}" if day is not None else text


def _row_snapshot(row_map: Mapping[str, Any], shown: Sequence[str] = ()) -> Optional[str]:
    """One row as read, for people (owner 12-09: "po_number: ... verdict: late" dumps): each
    filled cell as "Column name value" in the result's order, an amount with its currency
    column ("Total 9006.67 CAD"), a day as "27 Nov 2026"; a cell already in the card's title
    (``shown``: its number and party), a handle and a bare currency column are not repeated.
    No column is chosen or renamed by what it means: every other cell is said."""
    said_in_title = {str(v).strip().lower() for v in shown if v}
    parts = []
    for k, v in row_map.items():
        text = _cell_text(v)
        if not text or k == "handle" or k.endswith("_handle") or (
                k.endswith("_currency") and k[:-len("_currency")] in row_map):
            continue
        if text.lower() in said_in_title:
            continue
        cur = _cell_text(row_map.get(f"{k}_currency"))
        label = k.replace("_", " ").strip()
        label = label[:1].upper() + label[1:]
        parts.append(f"{label} {_said_value(text)[:80]}{' ' + cur if cur else ''}")
    text = " · ".join(parts)
    return (text[:_SNAPSHOT_CHARS - 1] + "…") if len(text) > _SNAPSHOT_CHARS else (text or None)


def _result_snapshot(result: Mapping[str, Any], col_names: Sequence[str], rows: Sequence[Any]) -> Optional[str]:
    """A query result as read: the host's scope line (what it covers), then its first rows."""
    parts: list[str] = []
    scope = _cell_text(result.get("scope"))
    if scope:
        parts.append(scope)
    for row in list(rows)[:3]:
        cells = row.get("cells") if isinstance(row, Mapping) else None
        if isinstance(cells, list):
            snap = _row_snapshot({col_names[i]: cells[i] for i in range(min(len(col_names), len(cells)))})
            if snap:
                parts.append(snap)
    text = " | ".join(parts)
    return (text[:_SNAPSHOT_CHARS - 1] + "…") if len(text) > _SNAPSHOT_CHARS else (text or None)


from .row_identity import (  # noqa: F401 - the row identity rule, one definition (row_identity)
    NUMBER_COLUMNS, NUMBER_KINDS, PARTY_COLUMNS, _one, _row_parts, paired_handle,
    resolve_rows, resolved_row_system, row_finder, row_handle, row_record)


# A record Business Central holds a copy of: the system it is the business's record in. BC is a
# test company (12-02: "Sage 300 is LIVE", every receivable is Sage), so a record whose own
# ``source_systems`` names Sage is Sage's, and its source opens the app's page for it, never the
# BC copy (an Ask on receivables cited 19 "Business Central" customers). The merged views name
# their systems themselves (``source_systems``), so the choice is read from the data, never
# from the handle's scheme. ``RECORD_PAGES``: the record types whose page the app has, with the
# merged view that holds them, its code column and the page's path.
LIVE_ERP = "sage"
RECORD_PAGES: dict[str, tuple[str, str, str]] = {
    "Customer": ("customers", "customer_code", "/customer/"),
}
_BC_SEGMENT_TO_TYPE: dict[str, str] = {
    "customers": "Customer",
}
LIVE_COPY_NO_LINK = ("Sage 300 has no web page to link to; this is the record as the Sage "
                     "ledger has it, opened here.")


CALCULATION_KIND = "Calculation"
_COMPUTED = "Computed from "


# the company's who-does-what matrix as a source (``who_tool``): each activity a plx.who read
# returned, at its place on the Team page (12-16: "who works in maintenance with Max" was
# answered from plx.who and listed no source at all)
WHO_KIND = "Who does what"
WHO_PAGE = "/team#who-does-what"


def _who_items(result: Mapping[str, Any], ref_map: Mapping[str, str]) -> list[dict[str, Any]]:
    """The sources of one ``plx.who`` read: each activity of the matrix it returned (handle
    ``raci://<version>/<row key>``, its line as the excerpt, the matrix's document and date),
    and each document an org-chart note it returned rests on (its own handle, opened as any
    document is)."""
    from .who_tool import HANDLE_SCHEME   # one definition of the matrix's source handles
    matrix = result.get("matrix") if isinstance(result.get("matrix"), Mapping) else {}
    out: list[dict[str, Any]] = []
    for it in result.get("items") or ():
        if not isinstance(it, Mapping):
            continue
        if it.get("kind") == "activity" and _unwrap(it.get("key")):
            version = _unwrap(it.get("version")) or _unwrap(matrix.get("version")) or ""
            what = " / ".join(str(_unwrap(it.get(k)) or "").strip() for k in
                              ("area", "action") if str(_unwrap(it.get(k)) or "").strip())
            out.append({
                "handle": f"{HANDLE_SCHEME}{version}/{_unwrap(it.get('key'))}",
                "system": "Workbench", "kind": WHO_KIND,
                "title": (f"{what} · {_unwrap(it.get('document')) or _unwrap(matrix.get('document')) or ''}"
                          .strip(" ·"))[:220] or WHO_KIND,
                "who": None,
                "when": str(_unwrap(it.get("as_of")) or _unwrap(matrix.get("as_of")) or "")[:64]
                or None,
                "excerpt": str(_unwrap(it.get("line")) or "")[:2000] or None,
                "opened": True, "open_url": WHO_PAGE,
                "_fields": {}, "_record_type": None, "_number": None, "_from_search": False})
        elif it.get("kind") == "org_note":
            for raw in it.get("evidence") or ():
                handle = _is_handle(raw, ref_map)
                if handle:
                    got = _extract_from_mapping({"citation": handle}, ref_map=ref_map,
                                                fallback_handle=handle, opened=False)
                    if got:
                        out.append(got)
    return out


def calculation_item(item: dict[str, Any]) -> dict[str, Any]:
    """A query result of ours (``sql://``) as the evidence list shows it: a calculation, never
    a record of a system (12-04: 13 of 22 items cited in one answer were our own calculations
    shown as FileMaker lots, receipts and batches). Its kind is ``Calculation`` and its title
    says what it was computed from (the views it read, how many rows); it opens as how it was
    worked out, where each record it was computed from links to its original
    (``ask_queries.open_source``). Its ``system`` stays where its records are held."""
    if not str(item.get("handle") or "").startswith("sql://"):
        return item
    title = str(item.get("title") or "").strip() or "business records"
    if not title.startswith(_COMPUTED):
        title = _COMPUTED + title[:1].lower() + title[1:]
    item["kind"] = CALCULATION_KIND
    item["title"] = title[:220]
    return item


def _bc_record_type(handle: Any, record_type: Any) -> str:
    """Resolve a ``bc://`` handle's record type from ``record_type`` or its own path segment
    (``bc://.../customers/<id>`` -> ``Customer``), so items opened via ``plx.open`` or
    ``plx.search`` (where ``_record_type`` is None) still resolve to the live Sage record."""
    t = str(record_type or "")
    if t in RECORD_PAGES:
        return t
    h = str(handle or "")
    if not h.startswith("bc://"):
        return ""
    parts = [p.lower() for p in h[5:].split("@", 1)[0].split("/") if p]
    for seg in parts:
        mapped = _BC_SEGMENT_TO_TYPE.get(seg)
        if mapped in RECORD_PAGES:
            return mapped
    return ""


def name_live_system(items: list[dict[str, Any]], systems: Any) -> list[dict[str, Any]]:
    """Items citing a Business Central copy of a record that Sage also holds are named Sage and
    open the app's page for the record (``systems(type, handles)``: ``{handle: (source_systems,
    code)}`` of the merged view). Two copies of one record (BC has one per company) are one item.
    A lookup that fails is logged and the items stand as read (BC, said by their handle)."""
    by_type: dict[str, list[str]] = {}
    resolved_types: list[str] = []
    for it in items:
        h = str(it.get("handle") or "")
        t = _bc_record_type(h, it.get("_record_type")) if h.startswith("bc://") else ""
        resolved_types.append(t)
        if t in RECORD_PAGES:
            by_type.setdefault(t, []).append(h)
    found: dict[str, tuple[str, str]] = {}
    for t, handles in by_type.items():
        try:
            found.update(systems(t, list(dict.fromkeys(handles))) or {})
        except Exception as error:  # noqa: BLE001 - said in the log; the item keeps its own system
            LOG.warning("ask evidence: systems of %s records not read (%s: %s)", t,
                        type(error).__name__, error)
    out: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    for it, t in zip(items, resolved_types):
        got = found.get(str(it.get("handle") or ""))
        if got and t in RECORD_PAGES and LIVE_ERP in _TOKEN.findall(got[0].lower()) and got[1]:
            it["system"] = "Sage"
            it["open_url"] = RECORD_PAGES[t][2] + quote(got[1], safe="")
            it["_live_copy"] = True
            twin = seen.get(it["open_url"])
            if twin is not None:
                _merge_item(twin, it)
                continue
            seen[it["open_url"]] = it
        out.append(it)
    return out


def file_places_finder(backend: Any) -> Optional[Any]:
    """``places(handles)``: ``{handle: (file name, folder path)}`` for each SharePoint file
    (``biz.sharepoint_files``, any version: the handle before "@") and mail attachment
    (``biz.attachments``, its name; an attachment has no folder) among ``handles``, for
    ``machine_files``. None without a database."""
    from operating.crypto import comms   # the comms columns opened (switch off: the tables)
    from . import assist_routes
    pool = assist_routes._pool(backend)
    if pool is None:
        return None

    def places(handles: Sequence[str]) -> dict[str, tuple[str, str]]:
        bare = {h.split("@", 1)[0]: h for h in handles if h.startswith("sharepoint://")}
        att = {_attachment_key(h): h for h in handles if "#attachment=" in h}
        if not bare and not att:
            return {}
        out: dict[str, tuple[str, str]] = {}
        with pool.connection() as pg:
            pg.execute("SET LOCAL statement_timeout = '5s'")
            if bare:
                rows = pg.execute(
                    "SELECT b, f.name, f.path FROM unnest(%s::text[]) AS b, LATERAL (SELECT name, "
                    f"path FROM {comms.relation('sharepoint_files')} f0 WHERE f0.handle >= b || '@' "
                    "AND f0.handle < b || '@~' "
                    "ORDER BY f0.handle DESC LIMIT 1) AS f", (list(bare),)).fetchall()
                out.update({bare[b]: (str(name or ""), str(path or "")) for b, name, path in rows
                            if b in bare})
            if att:
                rows = pg.execute(f"SELECT a.handle, a.name FROM {comms.relation('attachments')} a "
                                  "WHERE a.handle = ANY(%s)", (list(att),)).fetchall()
                out.update({att[h]: (str(name or ""), "") for h, name in rows if h in att})
            pg.rollback()
        return out

    return places


def _attachment_key(handle: str) -> str:
    """An attachment's handle as ``biz.attachments`` keys it: without a page ("&page=2")."""
    return re.sub(r"&page=[0-9]+$", "", handle)


def machine_files(items: Sequence[Mapping[str, Any]],
                  places: Mapping[str, tuple[str, str]]) -> dict[str, str]:
    """``{handle: why}`` for the files among ``items`` that a system keeps for itself
    (``record_evidence.machine_file``: a cache or hidden folder, a database, log or temp
    file), judged by the file's own name and folder path (``places``, else what the read
    carried as ``_file_name`` / ``_folder``), never by its display title. A file whose name
    and folder are both unknown is kept: a source is never hidden on a guess."""
    from operating.record_evidence import machine_file
    out: dict[str, str] = {}
    for it in items:
        h = str(it.get("handle") or "")
        if not (h.startswith("sharepoint://") or "#attachment=" in h):
            continue
        name, folder = places.get(h) or ("", "")
        name = name or str(it.get("_file_name") or "")
        folder = folder or str(it.get("_folder") or "")
        if not name and not folder:
            continue
        why = machine_file(name, folder)
        if why:
            out[h] = why
    return out


def sources_left_out(machine: Mapping[str, str]) -> Optional[dict[str, Any]]:
    """The answer's ``sources_left_out``: how many machine files were read and what they
    were, each kind once; None when there were none."""
    if not machine:
        return None
    return {"count": len(machine), "kinds": sorted(set(machine.values()))}


def record_systems_finder(backend: Any) -> Optional[Any]:
    """``systems(type, handles)``: for the records of ``type`` that ``handles`` name (as the
    merged view holds them — primary ``handle`` OR any merged copy in ``party_handles``, with
    or without the version after "@"), ``{handle: (source_systems, code)}``. None without a
    database."""
    from . import assist_routes
    pool = assist_routes._pool(backend)
    if pool is None:
        return None

    def systems(record_type: str, handles: Sequence[str]) -> dict[str, tuple[str, str]]:
        from psycopg import sql
        view, code, _ = RECORD_PAGES[record_type]
        bare = {h.split("@", 1)[0]: h for h in handles}
        bare_list = list(bare)
        with pool.connection() as pg:
            pg.execute("SET LOCAL statement_timeout = '5s'")
            if view == "customers":
                rows = pg.execute(sql.SQL(
                    "SELECT handle, party_handles, source_systems, {c} FROM {t} "
                    "WHERE split_part(handle, '@', 1) = ANY(%s) "
                    "OR EXISTS (SELECT 1 FROM unnest(coalesce(party_handles, ARRAY[]::text[])) ph "
                    "WHERE split_part(ph, '@', 1) = ANY(%s))"
                ).format(c=sql.Identifier(code), t=sql.Identifier("biz", view)),
                    (bare_list, bare_list)).fetchall()
            else:
                rows = pg.execute(sql.SQL(
                    "SELECT handle, NULL::text[], source_systems, {c} FROM {t} "
                    "WHERE split_part(handle, '@', 1) = ANY(%s)"
                ).format(c=sql.Identifier(code), t=sql.Identifier("biz", view)),
                    (bare_list,)).fetchall()
            pg.rollback()
        out: dict[str, tuple[str, str]] = {}
        for h, party_handles, s, c in rows:
            val = (str(s or ""), str(c or ""))
            for cand in (h, *(party_handles or ())):
                key = str(cand or "").split("@", 1)[0]
                if key in bare and bare[key] not in out:
                    out[bare[key]] = val
        return out

    return systems


_DOCUMENT_SCHEMES = tuple(f"{x}://" for x in open_refs.SCHEMES) + ("mail://", "https://")


def _party_key(who: Any) -> str:
    return " ".join(_TOKEN.findall(str(_unwrap(who) or "").lower()))


def _identity(it: Mapping[str, Any]) -> tuple[str, str, str]:
    """(number key, party key, label) a record item is known by: its own number and party;
    ("", "", "") for neither (a message or file is its own, never a record's)."""
    num, who = it.get("_number"), it.get("who")
    if str(it.get("handle") or "").startswith(_DOCUMENT_SCHEMES):
        num = who = None
    key = "".join(_TOKEN.findall(str(num or "").lower()))
    party = _party_key(who)
    if len(key) < 4 or not any(ch.isdigit() for ch in key) or not party:
        return "", "", ""
    return key, party, f"{num} · {_unwrap(who)}"


def shared_numbers(items: list[dict[str, Any]], answer: "Answered") -> list[dict[str, Any]]:
    """Items whose number a record of another party holds too (a BC PO of one supplier and a
    Portal PO of another, both PO100109): each stays only when the answer names its party
    (its name, or the first word of it), or marks or references it as a source; the bare
    number never decides. Each one kept says which other record shares its number, so the
    two are never read as one. Parties whose names begin with the same word are not told
    apart here (one supplier's names in two systems): nothing is dropped for them."""
    groups: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for it in items:
        key, party, _ = _identity(it)
        if key:
            groups.setdefault(key, {}).setdefault(party.split()[0], []).append(it)
    out_drop: set[int] = set()
    for key, parties in groups.items():
        if len(parties) < 2:
            continue
        labels = {first: _identity(its[0])[2] for first, its in parties.items()}
        for first, its in parties.items():
            names = {_identity(it)[1] for it in its}
            named = (len(first) >= 3 and first in answer.words) or any(
                answer.names(n) for n in names)
            others = "; ".join(labels[o] for o in parties if o != first)
            for it in its:
                row = it.get("_row")
                referenced = bool(it.get("_said")) or (
                    isinstance(row, tuple) and row[0] and (
                        row[0] in answer.whole or (row[1] is not None
                                                   and (row[0], row[1]) in answer.rows)))
                if not (named or referenced):
                    out_drop.add(id(it))
                    continue
                it["_shared"] = f"a different record shares its number: {others}"
    return [it for it in items if id(it) not in out_drop]


_ROW_MARK = re.compile(r"^((?:sql|doc)://[0-9a-f]{20})#row=([0-9]{1,5})$")


def _mark_sources(items: list[dict[str, Any]], sources: Mapping[str, Sequence[str]],
                  ref_map: Mapping[str, str], events: Sequence[Mapping[str, Any]]
                  ) -> list[dict[str, Any]]:
    """Each source mark's item gets the statements it is the source of (``_said``); a mark
    naming what this session read but no item holds yet becomes one (returned, to add). A
    mark naming nothing the session read is left out and logged (fail closed: never an item
    for a handle the session did not see)."""
    by_canon = {_canonical_key(str(it["handle"])): it for it in items}
    by_row = {it["_row"]: it for it in items if isinstance(it.get("_row"), tuple)}
    seen = set(ref_map.values())
    new: dict[str, dict[str, Any]] = {}
    for ref, said in sources.items():
        row = _ROW_MARK.match(ref)
        if rid_of(ref):   # a whole result: the statement's source is its rows
            its = [it for it in items if it.get("handle") == ref
                   or (isinstance(it.get("_row"), tuple) and it["_row"][0] == ref)]
            if not its:
                LOG.warning("ask evidence: source mark %s names nothing this session read",
                            ref[:80])
            for it in its:
                kept = it.setdefault("_said", [])
                kept.extend(x for x in said if x not in kept)
                if not said and not kept:
                    kept.append("")
            continue
        if row:
            it = by_row.get((row.group(1), int(row.group(2))))
        else:
            h = _is_handle(ref, ref_map)
            if h and not open_refs.is_ref(ref) and h not in seen and \
                    _canonical_key(h) not in by_canon:
                h = None     # a full handle no result of this session showed
            it = by_canon.get(_canonical_key(h)) if h else None
            if it is None and h:
                it = new.get(h) or _item_for(h, ref_map, events)
                if it is not None:
                    new[h] = it
        if it is None:
            LOG.warning("ask evidence: source mark %s names nothing this session read",
                        ref[:80])
            continue
        kept = it.setdefault("_said", [])
        kept.extend(x for x in said if x not in kept)
        if not said and not kept:
            kept.append("")
    return list(new.values())


def _item_for(handle: str, ref_map: Mapping[str, str], events: Sequence[Mapping[str, Any]]
              ) -> Optional[dict[str, Any]]:
    """The item for a handle a session's result showed (the mapping that carried it, else
    the handle alone: its page reads the rest)."""
    found: list[Mapping[str, Any]] = []

    def walk(obj: Any) -> None:
        if found:
            return
        if isinstance(obj, Mapping):
            for k in ("citation", "handle", "file_handle", "message_handle", "l1_handle"):
                if _is_handle(obj.get(k), ref_map) == handle:
                    found.append(obj)
                    return
            for v in obj.values():
                if isinstance(v, (Mapping, list)):
                    walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    for event in events:
        if not event.get("is_error"):
            walk(_parsed(event.get("result")))
        if found:
            break
    return _extract_from_mapping(found[0] if found else {"handle": handle}, ref_map=ref_map,
                                 fallback_handle=handle)


_BRACES = re.compile(r"\{\{(.*?)\}\}", re.S)
_STATEMENT_END = re.compile(r"(?:[.!?](?=\s)|\n)")
_SAID_CHARS = 200


def _statement_before(text: str, at: int) -> str:
    """The statement a source mark at ``at`` follows (the sentence or list line before it),
    as the person reads it: other marks dropped, any other reference shown as "…"."""
    head = text[:at].rstrip()
    end = len(head)
    if head.endswith((".", "!", "?")):
        head = head[:-1]
    start = 0
    for m in _STATEMENT_END.finditer(head):
        start = m.end()
    said = _BRACES.sub(lambda m: "" if source_mark(m.group(1)) is not None else "…",
                       text[start:end])
    said = " ".join(said.replace("**", "").split()).lstrip("-*• ").strip(" |")
    said = said.replace(" | ", " · ")   # a table row's cells, as one line
    return said if len(said) <= _SAID_CHARS else said[:_SAID_CHARS - 1].rstrip() + "…"


class Answered:
    """The answer an evidence list is for: the words it shows (``shown``) and the
    references it was written with (``written``: ``{{sql://<id>#row=N.col}}`` names one
    row, ``{{sum(sql://<id>.col)}}`` every row of that result)."""

    def __init__(self, written: str, shown: str) -> None:
        words = _TOKEN.findall(str(shown or "").lower())
        self.words: set[str] = set(words)
        self.keys: set[str] = set()
        for i in range(len(words)):
            for n in range(1, _WINDOW + 1):
                if i + n > len(words):
                    break
                self.keys.add("".join(words[i:i + n]))
        self.rows: set[tuple[str, int]] = set()
        self.whole: set[str] = set()
        for m in _REF_ROW.finditer(str(written or "")):
            if m.group(3) is not None:
                self.rows.add((m.group(1), int(m.group(3))))
            else:
                self.whole.add(m.group(1))
        # the source marks (``ask_refs.source_mark``): each ref, with the statement it follows
        self.sources: dict[str, list[str]] = {}
        text = str(written or "")
        for m in _BRACES.finditer(text):
            refs = source_mark(m.group(1))
            if not refs:
                continue
            said = _statement_before(text, m.start())
            for ref in refs:
                kept = self.sources.setdefault(ref, [])
                if said and said not in kept:
                    kept.append(said)

    def names(self, value: Any) -> bool:
        """Whether the answer shows ``value`` (an identifier or a title) as its own words:
        the same letters and digits whatever the punctuation ("PO#4344" names PO4344). A
        bare word (no digit) counts only from 6 letters; a file's extension and a reply's
        "RE:" are not needed."""
        text = _unwrap(value)
        if not text:
            return False
        words = _TOKEN.findall(text.lower())
        if len(words) > 1 and words[-1] in _EXTENSIONS:
            words = words[:-1]
        while len(words) > 1 and words[0] in _REPLY_MARKS:
            words = words[1:]
        if not words or len(words) > _WINDOW:
            return False
        key = "".join(words)
        if any(ch.isdigit() for ch in key):
            if len(key) < 4:
                return False
        elif len(key) < 6:
            return False
        return key in self.keys

    def stands_on(self, item: Mapping[str, Any]) -> bool:
        """A row its references name (or a whole result it sums), or a record or file it
        names by its own number or title."""
        for row in (item.get("_row"), *(item.get("_rows_also") or ())):
            if isinstance(row, tuple) and row[0] and (
                    row[0] in self.whole or (row[1] is not None and (row[0], row[1]) in self.rows)):
                return True
        title = item.get("title")
        if str(item.get("handle") or "").startswith(_MESSAGE_SCHEMES):
            # a message's subject of one plain word ("Revised") is a word of the answer, not
            # its name: a mail titled "Revised" about another rate was linked under a PO 106866
            # answer (12-02). A record named by one word (a party, "Robertet") still is.
            words = _TOKEN.findall(str(_unwrap(title) or "").lower())
            if len(words) == 1 and not any(ch.isdigit() for ch in words[0]):
                title = None
        return self.names(item.get("_number")) or self.names(title)


from .sheet_rows import sheet_row_words  # noqa: E402  (a sheet row in words; split out for size)


def evidence_items(
    events: Sequence[Mapping[str, Any]],
    *,
    state_dir: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    answer_text: Optional[str] = None,
    answer: Optional["Answered"] = None,
    reader: Optional[LinkReader] = None,
    find_rows: Any = None,
    record_systems: Any = None,
    portal_ids: Any = None,
    file_places: Any = None,
    left_out: Optional[dict[str, str]] = None,
    row_origins: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    """Extract exact original items read during an Ask run, expand short refs, rank what
    the answer names first (then what was opened), and attach direct external source URLs
    (``reader``: a message links through the reader's own copy; none: ``no_link`` says
    why). Each item's ``excerpt`` is the passage of what was read that shares most with the
    answer (verbatim), and ``why`` says its part in the answer. A file a system keeps for
    itself (``machine_files``) is not listed: it goes into ``left_out`` (handle: why), which
    the answer carries as ``sources_left_out`` so the panel says so."""
    ref_map = _build_ref_map(events)
    answer_lower = str(answer_text or "").strip().lower()
    if answer is None and answer_lower:
        answer = Answered("", str(answer_text))

    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def add(item: Optional[dict[str, Any]]) -> None:
        if not item:
            return
        key = _canonical_key(item["handle"])
        if key in by_key:
            _merge_item(by_key[key], item)
        else:
            by_key[key] = item
            order.append(key)

    for event in events:
        if event.get("is_error"):
            continue
        name = _tool_name(event.get("name"))
        result = _parsed(event.get("result"))
        if not isinstance(result, Mapping) or "error" in result:
            continue
        raw_args = event.get("arguments")
        if not isinstance(raw_args, Mapping):
            raw_args = event.get("input")
        args = raw_args if isinstance(raw_args, Mapping) else {}

        if name == "plx.open":
            if isinstance(result.get("opened"), list):
                arg_cites = args.get("citations") if isinstance(args.get("citations"), list) else []
                for idx, sub in enumerate(result["opened"]):
                    if isinstance(sub, Mapping) and "error" not in sub:
                        fb_raw = arg_cites[idx] if idx < len(arg_cites) else None
                        add(_extract_from_mapping(
                            sub,
                            ref_map=ref_map,
                            fallback_handle=_is_handle(fb_raw, ref_map),
                            opened=True,
                        ))
            else:
                add(_extract_from_mapping(
                    result,
                    ref_map=ref_map,
                    fallback_handle=_is_handle(args.get("citation"), ref_map),
                    opened=True,
                ))

        elif name == "plx.read_document":
            fb = (
                _is_handle(args.get("citation"), ref_map)
                or _is_handle(args.get("handle"), ref_map)
                or _is_handle(args.get("file_handle"), ref_map)
            )
            add(_extract_from_mapping(result, ref_map=ref_map, fallback_handle=fb, opened=True))

        elif name == "plx.read_web_link":
            url = (
                _is_handle(result.get("final_url"), ref_map)
                or _is_handle(result.get("url"), ref_map)
                or _is_handle(args.get("url"), ref_map)
            )
            if url and url.startswith("https://"):
                add(_extract_from_mapping(result, ref_map=ref_map, fallback_handle=url, opened=True))

        elif name == "plx.object":
            obj = result.get("object") if isinstance(result.get("object"), Mapping) else result
            oid = _unwrap(obj.get("object_id")) or _unwrap(args.get("object_id"))
            if isinstance(obj, Mapping):
                cit = _is_handle(obj.get("citation"), ref_map) or _is_handle(obj.get("handle"), ref_map)
                if cit:
                    add(_extract_from_mapping(obj, ref_map=ref_map, fallback_handle=cit, opened=True))
                elif oid:
                    add(_extract_object_id_row(oid, obj, opened=True))

        elif name == "plx.who":
            for it in _who_items(result, ref_map):
                add(it)

        elif name == "plx.search":
            docs = result.get("documents")
            if isinstance(docs, list):
                for hit in docs:
                    if isinstance(hit, Mapping):
                        add(_extract_from_mapping(hit, ref_map=ref_map, opened=False, from_search=True))

        elif name == "plx.sql":
            if isinstance(result.get("card"), Mapping):
                _extract_sql_card(result["card"], ref_map=ref_map, add=add)
            columns = result.get("columns")
            rows = result.get("rows")
            if not isinstance(columns, list) or not isinstance(rows, list) or not rows:
                continue
            col_names = [str(c).strip().lower() for c in columns]
            views = [str(v).strip().lower() for v in (result.get("views") or ())]
            view_type, view_kind, view_sys, bare_view = _view_meta(views)
            as_of = _unwrap(result.get("as_of"))

            # 1) Explicit handle columns OR dynamically detected handle-bearing columns
            handle_idxs = [i for i, c in enumerate(col_names) if c in _HANDLE_COLS]
            if not handle_idxs:
                for row in rows[:3]:
                    cells = row.get("cells") if isinstance(row, Mapping) else None
                    if not isinstance(cells, list):
                        continue
                    for ci, val in enumerate(cells):
                        if ci < len(col_names) and _is_handle(val, ref_map):
                            if ci not in handle_idxs:
                                handle_idxs.append(ci)
                    if handle_idxs:
                        break

            oid_idxs = [i for i, c in enumerate(col_names) if c in _OBJECT_ID_COLS]
            if not oid_idxs:
                for row in rows[:3]:
                    cells = row.get("cells") if isinstance(row, Mapping) else None
                    if not isinstance(cells, list):
                        continue
                    for ci, val in enumerate(cells):
                        s = _unwrap(val)
                        if s and _OBJECT_ID_RE.match(s) and ci not in oid_idxs:
                            oid_idxs.append(ci)
                    if oid_idxs:
                        break

            extracted_from_sql = 0
            if handle_idxs:
                for row in rows:
                    if not isinstance(row, Mapping):
                        continue
                    cells = row.get("cells")
                    if not isinstance(cells, list):
                        continue
                    row_map = {
                        col_names[i]: cells[i]
                        for i in range(min(len(col_names), len(cells)))
                    }
                    if as_of and "as_of" not in row_map:
                        row_map["as_of"] = as_of
                    for hi in handle_idxs:
                        if hi < len(cells):
                            h = _is_handle(cells[hi], ref_map)
                            if h:
                                item = _extract_from_mapping(
                                    row_map,
                                    ref_map=ref_map,
                                    fallback_handle=h,
                                    opened=False,
                                    view_type=view_type,
                                    view_kind=view_kind,
                                )
                                if item:
                                    item["_row"] = _row_ref(result, row)
                                    add(item)
                                    extracted_from_sql += 1
                                break
            elif oid_idxs:
                for row in rows:
                    if not isinstance(row, Mapping):
                        continue
                    cells = row.get("cells")
                    if not isinstance(cells, list):
                        continue
                    row_map = {
                        col_names[i]: cells[i]
                        for i in range(min(len(col_names), len(cells)))
                    }
                    if as_of and "as_of" not in row_map:
                        row_map["as_of"] = as_of
                    for oi in oid_idxs:
                        if oi < len(cells):
                            oid_val = _unwrap(cells[oi])
                            if oid_val:
                                item = _extract_object_id_row(
                                    oid_val,
                                    row_map,
                                    opened=False,
                                    view_type=view_type,
                                    view_kind=view_kind,
                                )
                                if item:
                                    item["_row"] = _row_ref(result, row)
                                    add(item)
                                    extracted_from_sql += 1
                                break
            else:
                # 2) Handle-less ERP SQL query: extract record-number rows when present,
                #    else emit one clean view-level ERP query evidence entry so SQL-only
                #    answers NEVER have an empty Chain of Custody.
                # Skip internal `names` lookup tables (kind, status, blocked, active, n, kind_total)
                if set(col_names) >= {"kind", "kind_total", "example"} and "sql" not in args:
                    continue
                row_candidates: list[dict[str, Any]] = []
                for row in rows:
                    if not isinstance(row, Mapping):
                        continue
                    cells = row.get("cells")
                    if not isinstance(cells, list):
                        continue
                    row_map = {
                        col_names[i]: cells[i]
                        for i in range(min(len(col_names), len(cells)))
                    }
                    num = _first_field(row_map, NUMBER_COLUMNS)
                    if not num:
                        continue
                    num_col = next((c for c in NUMBER_COLUMNS if _unwrap(row_map.get(c)) == num),
                                   None)
                    who = _first_field(row_map, (
                        "customer", "customer_name", "supplier", "supplier_name",
                        "vendor", "vendor_name", "party", "name",
                    ))
                    when = _first_field(row_map, (
                        "order_date", "invoice_date", "document_date", "due_date",
                        "oldest_due", "date", "as_of",
                    )) or as_of
                    kind_label = view_kind or bare_view.replace("_", " ").capitalize()
                    row_type, row_views = view_type, [v.split(".")[-1] for v in views]
                    named = NUMBER_KINDS.get(str(num_col or ""))
                    kind_views: list[str] = []
                    if named and bare_view not in named[2]:
                        # the number names another kind's record (a batch row's item code is
                        # a product's; a source table's row reads no view at all): titled as
                        # that kind and looked for in its views when the statement's own
                        # views name no one record (``resolve_rows``)
                        row_type, kind_label = named[0], named[1]
                        kind_views = [v for v in named[2] if v not in row_views]
                    title = (
                        f"{kind_label} {num} · {who}"[:220]
                        if who and who.lower() not in num.lower()
                        else f"{kind_label} {num}"[:220]
                    )
                    syn_handle = row_handle(bare_view, num, who)
                    rid, index = _row_ref(result, row)
                    cite = row.get("cite")
                    row_candidates.append({
                        "_row": (rid, index),
                        "_row_cite": cite if index is not None and cite == f"{rid}#row={index}" else None,
                        "handle": syn_handle,
                        "system": _row_system(row_map, view_sys),
                        "kind": kind_label,
                        "title": title,
                        "who": who[:140] if who else None,
                        "when": when[:64] if when else None,
                        # the row as the session read it (the reader's own result): what it shows
                        # when the record itself cannot be opened
                        "excerpt": _row_snapshot(row_map, (num, who)),
                        "opened": False,
                        # a search page is not the record (12-02 watch: 37 such links, none
                        # opened): the record's own handle is found by its number
                        # (``resolve_rows``), else the row's snapshot is what is shown
                        "open_url": None,
                        "_fields": {},
                        "_record_type": row_type,
                        "_number": num,
                        "_from_search": False,
                        "_view": bare_view,
                        # every view the statement read: the number may be another view's
                        # column than the first one named (a receipt row with its PO's number)
                        "_views": row_views,
                        "_kind_views": kind_views,
                        "_num_col": num_col,
                    })
                if row_candidates:
                    if answer_lower:
                        row_candidates.sort(
                            key=lambda it: 0 if _cited_in_answer(it, answer_lower) else 1
                        )
                    for cand in row_candidates:
                        add(cand)
                        extracted_from_sql += 1
                if extracted_from_sql == 0:
                    total_rows = int(result.get("row_count") or len(rows))
                    human_view = (
                        ", ".join(v.split(".")[-1].replace("_", " ") for v in views).capitalize()
                        if views
                        else "Business records"
                    )
                    row_noun = "row" if total_rows == 1 else "rows"
                    res_id = _unwrap(result.get("result")) or f"{bare_view}:{total_rows}"
                    sql_handle = res_id if res_id.startswith("sql://") else f"sql://{res_id}"
                    add(calculation_item({
                        "handle": sql_handle,
                        "system": _rows_system(col_names, rows, view_sys),
                        "kind": view_kind or "Business records",
                        "title": f"{human_view} ({total_rows:,} {row_noun})"[:220],
                        "who": None,
                        "when": as_of[:64] if as_of else None,
                        # what the result covers, as the host wrote it, and its first rows
                        "excerpt": _result_snapshot(result, col_names, rows),
                        "opened": True,
                        # a plx.sql result opens as how it was worked out, once the answer is
                        # kept (``ask_queries.keep``; one not kept loses this link, said why)
                        "open_url": source_open_url(sql_handle) if rid_of(sql_handle) else None,
                        "_fields": {},
                        "_record_type": view_type,
                        "_number": None,
                        "_from_search": False,
                    }))

    items = [by_key[k] for k in order]
    if answer is not None and answer.sources:
        items += _mark_sources(items, answer.sources, ref_map, events)
    if not items:
        return []

    if find_rows is not None:
        resolve_rows(items, find_rows)
        # rows of one record read from two results (a PO's header and its lines) resolve to
        # the record's one handle: one card, with each row's reading (12-09: copies listed)
        items = _one_card_per_record(items)
    if record_systems is not None:
        items = name_live_system(items, record_systems)

    # an attachment named only by its kind ("Email attachment") gets its own file name, before
    # the answer is checked for it: the answer names a file by that name
    names = attachment_names([it["handle"] for it in items if it.get("title") == it.get("kind")],
                             state_dir=state_dir)
    for it in items:
        if it["handle"] in names:
            it["title"] = names[it["handle"]][:220]

    # Annotate exact answer citations (never fuzzy party matching)
    for it in items:
        it["_cited"] = bool(it.get("_said")) or _cited_in_answer(it, answer_lower) or (
            answer is not None and answer.stands_on(it))
    # one number, several records (a BC PO and a Portal PO of other suppliers): a record is
    # the answer's only when the answer names its party too, or marks or references it
    if answer is not None:
        items = shared_numbers(items, answer)
    if answer is not None:
        # the chain of custody: what the answer stands on, nothing read on the way (no
        # answer to check against: every item read, unread search hits last)
        items = [it for it in items if it.get("opened") or it.get("_cited")]

    # the passage of each item that bears on the answer, and how much of the answer it holds
    from .card_evidence import _quote, _terms, _weight
    answer_keys = {k: _weight(k) for k in _terms(str(answer_text or ""))}
    for it in items:
        it["_share"] = 0.0
        if answer_keys and it.get("_text"):
            text = _HTML_TAG_RE.sub(" ", str(it["_text"]))
            passage, _shown, share = _quote(text, answer_keys)
            if passage and share > 0:
                it["excerpt"], it["_share"] = sheet_row_words(text, passage) or passage, share

    def _rank_key(it: Mapping[str, Any]) -> tuple[int, int, float]:
        # Neon's tiers (read and named, read, named unread, the rest; unread search hits last),
        # and within a tier, the item holding more of the answer's own terms first
        opened_flag = bool(it.get("opened"))
        cited_flag = bool(it.get("_cited"))
        from_search = bool(it.get("_from_search"))
        share = -float(it.get("_share") or 0.0)
        if it.get("_said"):
            return (0, -1, share)   # the source of a statement the answer makes: first
        if opened_flag:
            return (0, 0 if cited_flag else 1, share)
        if cited_flag:
            return (1, 0 if not from_search else 1, share)
        if not from_search:
            return (2, 0, share)
        return (3, 0, share)

    # Stable sort preserves original reading order within each priority tier.
    items.sort(key=_rank_key)

    fill_portal_ids(items, portal_ids)
    links = resolve_external_links_batch(
        [
            {
                "handle": it["handle"],
                "fields": it.get("_fields"),
                "record_type": it.get("_record_type"),
                "number": it.get("_number"),
            }
            for it in items
        ],
        state_dir=state_dir,
        environ=environ,
        reader=reader,
    )

    # the same passage in several copies (one document saved in several mailboxes) is one item:
    # the first (best ranked) is kept and says how many other copies hold it
    kept: list[dict[str, Any]] = []
    by_passage: dict[str, dict[str, Any]] = {}
    for it in items:
        passage = " ".join(re.findall(r"[a-z0-9]+", str(it.get("excerpt") or "").lower()))
        if len(passage) >= 24 and passage in by_passage:
            twin = by_passage[passage]
            twin["_copies"] = twin.get("_copies", 0) + 1
            for said in it.get("_said") or ():   # the statements it is the source of stay
                twin.setdefault("_said", [])
                if said not in twin["_said"]:
                    twin["_said"].append(said)
            continue
        if len(passage) >= 24:
            by_passage[passage] = it
        kept.append(it)
    items = kept

    # a message the reader holds no copy of opens as the copy captured from its mailbox: say whose
    copies = mailbox_copies([it["handle"] for it in items if it["handle"] not in links],
                            state_dir=state_dir) if reader is not None else {}
    # a file a system keeps for itself (a cache, a log, a database) is never a source
    files = [it for it in items if str(it.get("handle") or "").startswith("sharepoint://")
             or "#attachment=" in str(it.get("handle") or "")]
    try:
        places = file_places([str(it["handle"]) for it in files]) if (files and file_places) else {}
    except Exception as error:  # noqa: BLE001 - what the read carried decides then, logged
        LOG.warning("ask evidence: file names and folders not read (%s)", type(error).__name__)
        places = {}
    machine = machine_files(items, places)
    if left_out is not None:
        left_out.update(machine)   # counted on the answer: the panel says they were read
    out: list[dict[str, Any]] = []
    for it in items:
        if it["handle"] in machine:
            continue
        if (row_origins is not None and it.get("_row_cite") and not it.get("_rows_also")
                and it["handle"].startswith("record://") and not it.get("open_url")):
            row_origins[it["handle"]] = it["_row_cite"]
        calculation_item(it)   # however a query result came in (a mark, a reference): ours
        ext_url, ext_label = links.get(it["handle"], (None, None))
        if it.get("_live_copy"):
            ext_url, ext_label = None, None     # the BC copy's page is not this record's
        sys_val = it["system"] if it["system"] in _VALID_SYSTEMS else "File"
        if it.get("_said"):
            said = [x for x in it["_said"] if x]
            why = (f"Source of: \u201c{said[0]}\u201d" if len(said) == 1
                   else f"Source of {len(said)} statements in the answer, the first: \u201c{said[0]}\u201d"
                   if said else "Source of a statement in the answer")
        elif it.get("_cited"):
            why = "Named in the answer" if it.get("opened") else "Named in the answer (not opened)"
        elif it.get("opened"):
            why = "Opened while answering"
        else:
            why = "Found while searching"
        if it.get("_shared"):
            why += "; " + it["_shared"]
        if it.get("_copies"):
            n = it["_copies"]
            why += f"; the same passage is in {n} other {'copy' if n == 1 else 'copies'}"
        from .source_links import describe_source_link
        honest = describe_source_link(
            it["handle"], sys_val,
            external_url=ext_url, external_label=ext_label,
            reader=reader, fields=it.get("_fields"), copy=copies.get(it["handle"]),
            no_link_override=LIVE_COPY_NO_LINK if it.get("_live_copy") else None,
        )
        out.append({
            "handle": it["handle"],
            "system": sys_val,
            "kind": it["kind"],
            "title": it["title"],
            "who": it["who"],
            "when": it["when"],
            "excerpt": it["excerpt"],
            "opened": bool(it["opened"]),
            "open_url": it["open_url"],
            "external_url": honest["external_url"],
            "external_label": honest["external_label"],
            "why": why,
            "no_link": honest["no_link"],
            "opens_copy": honest["opens_copy"],
            "copy_label": honest["copy_label"],
        })
    return out


# ---- the reader's links and rows, for the app's Ask (``simple_ask.answer_payload``)


def fill_portal_ids(items: list[dict[str, Any]], portal_ids: Any) -> None:
    """Each cited Portal row's fields gain the ids its live Portal page is opened by
    (``portal_ids.finder``: a row property or its FileMaker twin's id); a read that failed
    marks the rows ``UNREAD`` so their reason says so (never "no shared id")."""
    if portal_ids is None:
        return
    from .portal_ids import UNREAD
    from .source_links import _is_portal_api_handle
    portal = [it for it in items if _is_portal_api_handle(str(it.get("handle") or ""))]
    if not portal:
        return
    got = portal_ids([it["handle"] for it in portal])
    for it in portal:
        fields = it.setdefault("_fields", {})
        if got is None:
            fields[UNREAD] = True
        else:
            for k, v in (got.get(it["handle"]) or {}).items():
                fields.setdefault(k, v)


def link_reader_for(backend: Any, reader: Any) -> Optional[Any]:
    """Whose links the evidence carries (``card_evidence.link_reader``). Unknown: no mailbox
    of the reader's, so no message gets an Outlook link (never one that may be dead)."""
    from .card_evidence import link_reader
    from .source_links import LinkReader
    try:
        return link_reader(backend, reader)
    except Exception:  # noqa: BLE001 - the answer stands; its messages open in the app
        LOG.warning("ask evidence: no link reader", exc_info=True)
        return LinkReader(mailboxes=frozenset())





def _resolved_for(backend: Any, reader: Any, handles: Sequence[str]) -> dict[str, Any]:
    """Every handle's link as it opens for ``reader`` now: the one resolver
    (``resolve_external_links_batch``) with the places a live answer reads (Portal ids, the
    reader's mailboxes and copies)."""
    from .simple_ask import _payload_places
    places = _payload_places(backend, reader)
    state_dir = places["state_dir"]
    rows = [{"handle": h, "_fields": {}} for h in dict.fromkeys(handles)]
    fill_portal_ids(rows, places["portal_ids"])
    also: dict[str, list[tuple[str, str]]] = {}
    links = resolve_external_links_batch(
        [{"handle": r["handle"], "fields": r["_fields"]} for r in rows],
        state_dir=state_dir, reader=places["link_reader"], also=also)
    fields = {r["handle"]: r["_fields"] for r in rows}
    return {"links": links, "also": also, "reader": places["link_reader"], "fields": fields,
            "copies": mailbox_copies([h for h in fields if h not in links], state_dir=state_dir)}


def reader_links(backend: Any, reader: Any, handles: Sequence[str]
                 ) -> dict[str, list[tuple[str, str]]]:
    """``{handle: [(url, label), ...]}``: where each record opens in its own system for
    ``reader`` now, its own page first (``_resolved_for``); a handle with none is left out.
    A failed read gives {} and is logged (the items open in the app)."""
    if not handles:
        return {}
    try:
        got = _resolved_for(backend, reader, handles)
    except Exception:  # noqa: BLE001 - logged; the items open in the app
        LOG.warning("record links not worked out", exc_info=True)
        return {}
    return {h: [got["links"][h], *got["also"].get(h, [])] for h in got["links"]}


def relink(backend: Any, reader: Any, evidence_lists: Sequence[list[dict[str, Any]]]) -> None:
    """Each kept answer's evidence links worked out again for ``reader`` now, in place (one
    batch for every list): a link is kept with the answer as it was when the answer ran, so
    a later fix, a setting made since or another reader of a shared answer would otherwise
    keep a link that no longer opens, or none where one does (12-14 measure: 129 of 477
    Portal rows in kept answers said "not set up" while their page opened). The same
    resolver and words as a live answer (``evidence_items``); a source a live answer marked
    as a live copy (``LIVE_COPY_NO_LINK``) keeps that, and a source this reader may not open
    (``can_open`` false: a shared answer's row only its owner opens) is left as shown. A
    failed read leaves the kept links and is logged."""
    items = [it for lst in evidence_lists for it in lst
             if isinstance(it, dict) and isinstance(it.get("handle"), str) and it["handle"]
             and it.get("no_link") != LIVE_COPY_NO_LINK and it.get("can_open") is not False]
    if not items:
        return
    from .source_links import describe_source_link
    try:
        got = _resolved_for(backend, reader, [it["handle"] for it in items])
    except Exception:  # noqa: BLE001 - the kept links stand; logged, never silent
        LOG.warning("ask evidence: kept links not worked out again", exc_info=True)
        return
    for it in items:
        h = it["handle"]
        url, label = got["links"].get(h, (None, None))
        it.update(describe_source_link(h, str(it.get("system") or ""), external_url=url,
                                       external_label=label, reader=got["reader"],
                                       fields=got["fields"].get(h), copy=got["copies"].get(h)))
