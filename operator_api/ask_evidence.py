"""Extract exact original evidence items from an Ask session's tool events
(``plx.open``, ``plx.read_document``, ``plx.read_web_link``, ``plx.search``, and
handle-bearing ``plx.sql`` rows) and attach direct external source URLs."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import unquote

from .serving import open_url as source_open_url, record_words, system_of
from .source_links import resolve_external_links_batch


_MAX_EVIDENCE_ITEMS = 60
_MAX_SQL_ROWS_PER_QUERY = 40
_MAX_EXCERPT_CHARS = 240
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_HANDLE_PREFIXES = (
    "graph-mail://",
    "sharepoint://",
    "teams-chat://",
    "teams-channel://",
    "calendar-event://",
    "planner-task://",
    "bc://",
    "api://",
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
    "citation",
    "l1_handle",
})

_VIEW_TO_TYPE: dict[str, tuple[str, str]] = {
    "purchase_orders": ("PurchaseOrder", "Purchase order"),
    "purchase_order_lines": ("PurchaseOrder", "Purchase order"),
    "sales_orders": ("SalesOrder", "Sales order"),
    "sales_order_lines": ("SalesOrder", "Sales order"),
    "sales_invoices": ("SalesInvoice", "Sales invoice"),
    "sales_invoice_lines": ("SalesInvoice", "Sales invoice"),
    "supplier_invoices": ("PurchaseInvoice", "Supplier invoice"),
    "quotes": ("Quote", "Quote"),
    "customers": ("Customer", "Customer"),
    "suppliers": ("Supplier", "Supplier"),
    "products": ("Product", "Product"),
    "mail": ("Email", "Email"),
    "teams_messages": ("TeamsMessage", "Teams message"),
    "sharepoint_files": ("File", "SharePoint file"),
    "meetings": ("CalendarEvent", "Calendar event"),
}


def _unwrap(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, Mapping):
        if "untrusted_text" in value:
            value = value["untrusted_text"]
        elif "display_name" in value or "displayName" in value or "name" in value:
            value = value.get("display_name") or value.get("displayName") or value.get("name")
        elif "email" in value or "address" in value:
            value = value.get("email") or value.get("address")
        else:
            return None
    if isinstance(value, (list, tuple)):
        parts = [p for p in (_unwrap(v) for v in value[:4]) if p]
        return ", ".join(parts) if parts else None
    text = str(value).strip()
    if not text or text.lower() in ("null", "none", "undefined", "[]", "{}"):
        return None
    return text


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


def _is_handle(value: Any) -> Optional[str]:
    text = _unwrap(value)
    if not text:
        return None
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
    if handle.startswith("sharepoint://"):
        return "SharePoint file"
    if handle.startswith("teams-chat://"):
        return "Teams chat"
    if handle.startswith("teams-channel://"):
        return "Teams channel"
    if handle.startswith("calendar-event://"):
        return "Calendar event"
    if handle.startswith("planner-task://"):
        return "Planner task"
    if handle.startswith(("mc://", "mission-control://")):
        return "Mission Control"
    if handle.startswith("original://"):
        return "Document"
    if handle.startswith("https://"):
        return "Web page"
    if view_kind:
        return view_kind
    words = record_words(handle)
    return words or "Record"


def _first_field(mapping: Mapping[str, Any], keys: Sequence[str]) -> Optional[str]:
    for key in keys:
        val = _unwrap(mapping.get(key))
        if val:
            return val
    row = mapping.get("row") or mapping.get("fields")
    if isinstance(row, Mapping):
        for key in keys:
            val = _unwrap(row.get(key))
            if val:
                return val
    return None


def _basename(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    cleaned = unquote(path).rstrip("/")
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    return cleaned.strip() or None


def _title_for(
    handle: str,
    kind: str,
    mapping: Mapping[str, Any],
    *,
    who: Optional[str] = None,
    number: Optional[str] = None,
) -> str:
    raw = _first_field(mapping, (
        "subject",
        "title",
        "filename",
        "file_name",
        "name",
        "chat_topic",
        "channel_name",
        "document_name",
        "item_name",
    ))
    if not raw:
        raw = _basename(_first_field(mapping, ("path", "file_path", "relative_path")))
    if handle.startswith(("bc://", "api://", "mc://", "mission-control://")):
        if number and raw and number.lower() not in raw.lower():
            return f"{kind} {number} · {raw}"[:220]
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


def _extract_from_mapping(
    mapping: Mapping[str, Any],
    *,
    fallback_handle: Optional[str] = None,
    opened: bool = False,
    view_type: Optional[str] = None,
    view_kind: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    handle = (
        _is_handle(mapping.get("citation"))
        or _is_handle(mapping.get("handle"))
        or _is_handle(mapping.get("file_handle"))
        or _is_handle(mapping.get("message_handle"))
        or _is_handle(mapping.get("url"))
        or _is_handle(fallback_handle)
    )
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
        "captured_at",
    ))
    number = _first_field(mapping, (
        "number",
        "no",
        "po_number",
        "so_number",
        "invoice_number",
        "document_number",
        "code",
        "sku",
    ))
    excerpt = _clean_excerpt(
        _first_field(mapping, ("snippet", "text", "said", "body", "body_preview", "content"))
    )
    title = _title_for(handle, kind, mapping, who=who, number=number)
    fields_for_links: dict[str, Any] = {}
    for src in (mapping, mapping.get("row") if isinstance(mapping.get("row"), Mapping) else {},
                mapping.get("fields") if isinstance(mapping.get("fields"), Mapping) else {}):
        for k in ("original_url", "web_url", "web_link", "webUrl", "webLink", "url", "number", "no", "document_number"):
            v = _unwrap(src.get(k)) if isinstance(src, Mapping) else None
            if v and k not in fields_for_links:
                fields_for_links[k] = v
    if number and "number" not in fields_for_links:
        fields_for_links["number"] = number
    sys_name = "File" if handle.startswith("https://") else system_of(handle)
    in_app_url = None if handle.startswith("https://") else source_open_url(handle)
    return {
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
    }


def _merge_item(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    if incoming.get("opened"):
        existing["opened"] = True
    # Prefer a specific title over a generic fallback equal to kind
    if incoming.get("title") and (
        not existing.get("title")
        or existing["title"] == existing.get("kind")
        or (incoming.get("opened") and len(incoming["title"]) > len(existing["title"]))
    ):
        existing["title"] = incoming["title"]
    for field in ("who", "when", "excerpt", "_record_type", "_number"):
        if not existing.get(field) and incoming.get(field):
            existing[field] = incoming[field]
    if incoming.get("_fields"):
        existing.setdefault("_fields", {}).update(incoming["_fields"])


def _canonical_key(handle: str) -> str:
    """Group superseded/versionless handles of the same item together while keeping
    distinct attachments separate."""
    if handle.startswith("https://"):
        return handle
    base, frag_sep, frag = handle.partition("#")
    if "/" in base:
        head, _, tail = base.rpartition("/")
        item = tail.partition("@")[0]
        canon = f"{head}/{item}"
    else:
        canon = base.rsplit("@", 1)[0]
    return f"{canon}#{frag}" if frag_sep else canon


def evidence_items(
    events: Sequence[Mapping[str, Any]],
    *,
    state_dir: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    """Extract exact original items read during an Ask run and attach direct external URLs."""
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
        name = str(event.get("name") or "")
        result = _parsed(event.get("result"))
        if not isinstance(result, Mapping) or "error" in result:
            continue
        args = event.get("arguments") if isinstance(event.get("arguments"), Mapping) else {}

        if name == "plx.open":
            if isinstance(result.get("opened"), list):
                for sub in result["opened"]:
                    if isinstance(sub, Mapping) and "error" not in sub:
                        add(_extract_from_mapping(sub, opened=True))
            else:
                add(_extract_from_mapping(
                    result,
                    fallback_handle=_is_handle(args.get("citation")),
                    opened=True,
                ))

        elif name == "plx.read_document":
            fb = (
                _is_handle(args.get("citation"))
                or _is_handle(args.get("handle"))
                or _is_handle(args.get("file_handle"))
            )
            add(_extract_from_mapping(result, fallback_handle=fb, opened=True))

        elif name == "plx.read_web_link":
            url = _is_handle(result.get("url")) or _is_handle(args.get("url"))
            if url and url.startswith("https://"):
                add(_extract_from_mapping(result, fallback_handle=url, opened=True))

        elif name == "plx.search":
            docs = result.get("documents")
            if isinstance(docs, list):
                for hit in docs:
                    if isinstance(hit, Mapping):
                        add(_extract_from_mapping(hit, opened=False))

        elif name == "plx.sql":
            columns = result.get("columns")
            rows = result.get("rows")
            if not isinstance(columns, list) or not isinstance(rows, list):
                continue
            col_names = [str(c).strip().lower() for c in columns]
            handle_idxs = [i for i, c in enumerate(col_names) if c in _HANDLE_COLS]
            if not handle_idxs:
                continue
            views = [str(v).strip().lower() for v in (result.get("views") or ())]
            view_type, view_kind = (None, None)
            for v in views:
                bare = v.split(".")[-1]
                if bare in _VIEW_TO_TYPE:
                    view_type, view_kind = _VIEW_TO_TYPE[bare]
                    break
            for row in rows[:_MAX_SQL_ROWS_PER_QUERY]:
                if not isinstance(row, Mapping):
                    continue
                cells = row.get("cells")
                if not isinstance(cells, list):
                    continue
                row_map = {
                    col_names[i]: cells[i]
                    for i in range(min(len(col_names), len(cells)))
                }
                for hi in handle_idxs:
                    if hi < len(cells):
                        h = _is_handle(cells[hi])
                        if h:
                            add(_extract_from_mapping(
                                row_map,
                                fallback_handle=h,
                                opened=False,
                                view_type=view_type,
                                view_kind=view_kind,
                            ))
                            break

    items = [by_key[k] for k in order]
    # Directly opened originals come first, preserving reading order within each tier.
    items.sort(key=lambda it: (0 if it.get("opened") else 1))
    items = items[:_MAX_EVIDENCE_ITEMS]

    if not items:
        return []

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
    )

    out: list[dict[str, Any]] = []
    for it in items:
        ext_url, ext_label = links.get(it["handle"], (None, None))
        out.append({
            "handle": it["handle"],
            "system": it["system"],
            "kind": it["kind"],
            "title": it["title"],
            "who": it["who"],
            "when": it["when"],
            "excerpt": it["excerpt"],
            "opened": bool(it["opened"]),
            "open_url": it["open_url"],
            "external_url": ext_url,
            "external_label": ext_label,
        })
    return out
