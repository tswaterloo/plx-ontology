"""Direct external links into source systems (SharePoint, Outlook, Teams, Calendar,
Business Central) for citation handles a reader has already been authorized to see.

Every lookup is read-only and strictly keyed by handle: callers MUST ONLY pass handles
that already passed this reader's own session or door gates (``plx.open``, ``plx.search``,
``plx.sql``, ``plx.read_document``, ``/api/source``). Any missing store, unreadable file,
or unconfigured system fails closed to ``(None, None)``.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote, unquote, urlsplit

# SharePoint's claims for every member of the organisation (one definition)
from operating.instruct_files import SP_EVERYONE as _SP_EVERYONE


@dataclass(frozen=True)
class LinkReader:
    """Who a link is for. A link is given only where its system will open it for this reader;
    anywhere else the item opens in the app's own viewer and ``unlinked`` says why.

    * Outlook (mail and calendar) opens an item only in the mailbox that holds that copy
      (``ItemID`` links are per mailbox): ``mailboxes`` are the reader's own mailbox ids
      (Entra object ids, lower case); ``find_copies(handles, mailboxes)`` maps a message
      handle to the handle of the same message (its internet message id) in one of those
      mailboxes, where the reader has one.
    * Teams opens a chat or channel message only for the conversation's members: linked only
      when one of ``mailboxes`` is among the members the capture read for its conversation.
    * SharePoint opens a file or list item only for whom its permissions name: linked only when
      the item's captured permissions grant one of ``identities`` (the reader's own object ids
      and addresses, lower case) directly, or every staff member (SharePoint's "everyone"
      claims). A grant through a group or a site group is not resolvable here (the capture
      reads no group's members), so it gets no link: never one that may ask to sign in and
      fail.
    * Business Central opens only for a user with a BC account: linked only when one of
      ``identities`` is among the accounts ``ontology/source_links.json`` names
      (``systems.bc.users_env``); none named, no BC link for anyone.

    ``unlinked`` is filled by ``resolve_external_links_batch`` with why each item got no link
    (``no_link_reason`` says it)."""
    mailboxes: frozenset[str]
    find_copies: Optional[Callable[[Sequence[str], frozenset[str]], Mapping[str, str]]] = None
    identities: frozenset[str] = frozenset()
    unlinked: dict[str, str] = field(default_factory=dict, compare=False, hash=False, repr=False)

    def own(self) -> frozenset[str]:
        """The reader's own ids and addresses, lower case (mailbox ids among them)."""
        return frozenset(i.strip().lower() for i in (*self.mailboxes, *self.identities)
                         if isinstance(i, str) and i.strip())


# the schemes whose link is given only where it opens for the reader (``LinkReader``)
READER_CHECKED = ("graph-mail://", "teams-chat://", "teams-channel://", "calendar-event://",
                  "sharepoint://", "sharepoint-list://", "bc://")


_BC_ENTITY_TO_TYPE: dict[str, str] = {
    "purchaseorders": "PurchaseOrder",
    "purchaseorderlines": "PurchaseOrder",
    "purchase_orders": "PurchaseOrder",
    "purchase_order_lines": "PurchaseOrder",
    "purchaseinvoices": "PurchaseInvoice",
    "purchase_invoices": "PurchaseInvoice",
    "postedpurchaseinvoices": "PurchaseInvoice",
    "purchasereceipts": "Receipt",
    "purchase_receipts": "Receipt",
    "receipts": "Receipt",
    "salesshipments": "Shipment",
    "sales_shipments": "Shipment",
    "shipments": "Shipment",
    "salesorders": "SalesOrder",
    "salesorderlines": "SalesOrder",
    "sales_orders": "SalesOrder",
    "sales_order_lines": "SalesOrder",
    "salesinvoices": "SalesInvoice",
    "salesinvoicelines": "SalesInvoice",
    "sales_invoices": "SalesInvoice",
    "sales_invoice_lines": "SalesInvoice",
    "salesquotes": "Quote",
    "sales_quotes": "Quote",
    "quotes": "Quote",
    "items": "Product",
    "item": "Product",
    "products": "Product",
    "vendors": "Supplier",
    "suppliers": "Supplier",
    "customers": "Customer",
}

_BC_ENTITY_TO_RAW_TYPE: dict[str, str] = {
    **_BC_ENTITY_TO_TYPE,
    "purchaseorderlines": "PurchaseOrderLine",
    "purchase_order_lines": "PurchaseOrderLine",
    "salesorderlines": "SalesOrderLine",
    "sales_order_lines": "SalesOrderLine",
    "salesinvoicelines": "SalesInvoiceLine",
    "sales_invoice_lines": "SalesInvoiceLine",
}

_BC_LINE_RECORD_TYPES = frozenset({
    "PurchaseOrderLine",
    "SalesOrderLine",
    "SalesInvoiceLine",
})

_BC_DOC_RECORD_TYPES = frozenset({
    "PurchaseOrder",
    "SalesOrder",
    "SalesInvoice",
    "Quote",
    "SalesQuote",
    "PurchaseInvoice",
    "Receipt",
    "Shipment",
}) | _BC_LINE_RECORD_TYPES

_ITEM_CODE_KEYS = (
    "item_code",
    "item_no",
    "item_number",
    "product_code",
    "sku",
    "row.item_code",
    "row.item_no",
    "row.item_number",
    "row.product_code",
    "row.sku",
)

_RECORD_TYPE_NUMBER_KEYS: dict[str, tuple[str, ...]] = {
    "Customer": (
        "erp_code",
        "customer_no",
        "customer_code",
        "number",
        "no",
        "code",
        "row.erp_code",
        "row.customer_no",
        "row.customer_code",
        "row.number",
        "row.no",
        "row.code",
    ),
    "Supplier": (
        "erp_code",
        "vendor_no",
        "vendor_code",
        "supplier_code",
        "number",
        "no",
        "code",
        "row.erp_code",
        "row.vendor_no",
        "row.vendor_code",
        "row.supplier_code",
        "row.number",
        "row.no",
        "row.code",
    ),
    "Vendor": (
        "erp_code",
        "vendor_no",
        "vendor_code",
        "supplier_code",
        "number",
        "no",
        "code",
        "row.erp_code",
        "row.vendor_no",
        "row.vendor_code",
        "row.supplier_code",
        "row.number",
        "row.no",
        "row.code",
    ),
    "Product": (
        "item_no",
        "item_code",
        "item_number",
        "product_code",
        "sku",
        "number",
        "no",
        "No",
        "code",
        "row.item_no",
        "row.item_code",
        "row.item_number",
        "row.product_code",
        "row.sku",
        "row.number",
        "row.no",
        "row.No",
        "row.code",
    ),
    "Item": (
        "item_no",
        "item_code",
        "item_number",
        "product_code",
        "sku",
        "number",
        "no",
        "No",
        "code",
        "row.item_no",
        "row.item_code",
        "row.item_number",
        "row.product_code",
        "row.sku",
        "row.number",
        "row.no",
        "row.No",
        "row.code",
    ),
    "PurchaseOrder": (
        "po_number",
        "document_number",
        "number",
        "no",
        "row.po_number",
        "row.document_number",
        "row.number",
        "row.no",
    ),
    "PurchaseOrderLine": (
        "po_number",
        "document_number",
        "document_no",
        "row.po_number",
        "row.document_number",
        "row.document_no",
    ),
    "SalesOrder": (
        "so_number",
        "order_number",
        "document_number",
        "number",
        "no",
        "row.so_number",
        "row.order_number",
        "row.document_number",
        "row.number",
        "row.no",
    ),
    "SalesOrderLine": (
        "so_number",
        "order_number",
        "document_number",
        "document_no",
        "row.so_number",
        "row.order_number",
        "row.document_number",
        "row.document_no",
    ),
    "SalesInvoice": (
        "invoice_number",
        "document_number",
        "number",
        "no",
        "row.invoice_number",
        "row.document_number",
        "row.number",
        "row.no",
    ),
    "SalesInvoiceLine": (
        "invoice_number",
        "document_number",
        "document_no",
        "row.invoice_number",
        "row.document_number",
        "row.document_no",
    ),
    "Quote": (
        "quote_number",
        "document_number",
        "number",
        "no",
        "row.quote_number",
        "row.document_number",
        "row.number",
        "row.no",
    ),
    "SalesQuote": (
        "quote_number",
        "document_number",
        "number",
        "no",
        "row.quote_number",
        "row.document_number",
        "row.number",
        "row.no",
    ),
    "PurchaseInvoice": (
        "bc_number",
        "invoice_number",
        "document_number",
        "number",
        "no",
        "row.bc_number",
        "row.invoice_number",
        "row.document_number",
        "row.number",
        "row.no",
    ),
    "Receipt": (
        "bc_number",
        "receipt_number",
        "document_number",
        "number",
        "no",
        "row.bc_number",
        "row.receipt_number",
        "row.document_number",
        "row.number",
        "row.no",
    ),
    "Shipment": (
        "bc_number",
        "shipment_number",
        "document_number",
        "number",
        "no",
        "row.bc_number",
        "row.shipment_number",
        "row.document_number",
        "row.number",
        "row.no",
    ),
}

_BC_TYPE_ALIASES: dict[str, str] = {
    "SalesQuote": "Quote",
    "Vendor": "Supplier",
    "Item": "Product",
    "PurchaseOrderLine": "PurchaseOrder",
    "SalesOrderLine": "SalesOrder",
    "SalesInvoiceLine": "SalesInvoice",
}

_NUMBER_FIELD_KEYS = (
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
    "vendor_code",
    "vendor_no",
    "supplier_code",
    "customer_code",
    "customer_no",
    "buy_from_vendor_no",
    "sell_to_customer_no",
    "item_no",
    "item_code",
    "sku",
    "row.number",
    "row.no",
    "row.bc_number",
    "row.po_number",
    "row.so_number",
    "row.order_number",
    "row.invoice_number",
    "row.quote_number",
    "row.document_number",
    "row.erp_code",
    "row.code",
)


def _safe_https(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    parts = urlsplit(cleaned)
    if parts.scheme.lower() != "https" or not parts.netloc:
        return None
    return cleaned


def _is_short_ref(handle: str) -> bool:
    """True for session-scoped short refs (``<scheme>://r.<10 base32>``) which cannot be
    looked up directly in capture stores without prior expansion."""
    if "://r." not in handle:
        return False
    from operating import open_refs

    return open_refs.is_ref(handle)


def _is_portal_api_handle(handle: str) -> bool:
    if not handle.startswith("api://"):
        return False
    schema = unquote(handle[len("api://"):].split("/", 1)[0]).split(".", 1)[0]
    return schema.strip().lower() != "sage"


def label_for_external_url(url: str, handle: str = "") -> str:
    """Human action label for a verified external source URL."""
    host = (urlsplit(url).hostname or "").lower()
    if handle.startswith("calendar-event://"):
        return "Open in Outlook Calendar"
    if handle.startswith("graph-mail://") or "outlook.office" in host or "outlook.live" in host:
        return "Open in Outlook"
    if (
        handle.startswith(("teams-chat://", "teams-channel://"))
        or host.endswith("teams.microsoft.com")
        or host.endswith("teams.cloud.microsoft")
    ):
        return "Open in Teams"
    if handle.startswith(("sharepoint://", "sharepoint-list://")) or host.endswith(".sharepoint.com"):
        if "-my.sharepoint.com" in host:
            return "Open in OneDrive"
        return "Open in SharePoint"
    if handle.startswith("bc://") or "businesscentral.dynamics.com" in host:
        return "Open in Business Central"
    if handle.startswith("portal://") or _is_portal_api_handle(handle):
        return "Open in Portal"
    if handle.startswith(("mc://", "mission-control://")):
        return "Open in Mission Control"
    if handle.startswith("planner-task://") or host.endswith(("tasks.office.com", "planner.cloud.microsoft")):
        return "Open in Planner"
    return "Open original"


def _bc_raw_type_from_handle(handle: Optional[str]) -> Optional[str]:
    if not isinstance(handle, str) or not handle.startswith("bc://"):
        return None
    parts = handle[len("bc://"):].split("/")
    if len(parts) >= 3:
        entity = unquote(parts[2]).split("@", 1)[0].strip().lower()
        return _BC_ENTITY_TO_RAW_TYPE.get(entity)
    return None


def _number_from_fields(
    fields: Optional[Mapping[str, Any]],
    *,
    record_type: Optional[str] = None,
    handle: Optional[str] = None,
) -> Optional[str]:
    if not isinstance(fields, Mapping):
        return None
    handle_type = _bc_raw_type_from_handle(handle)
    raw_type = handle_type or record_type
    keys = _RECORD_TYPE_NUMBER_KEYS.get(raw_type or "", _NUMBER_FIELD_KEYS)
    for key in keys:
        val = fields.get(key)
        if isinstance(val, bool) or val is None:
            continue
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val).strip()
    return None


def _bc_number_for_item(
    handle: str,
    record_type: Optional[str],
    explicit_number: Any,
    fields: Optional[Mapping[str, Any]],
) -> Optional[str]:
    """Resolve the Business Central card filter number for ``handle`` using per-record-type
    keys. Line handles (``PurchaseOrderLine``, ``SalesOrderLine``, ``SalesInvoiceLine``)
    and document headers NEVER use ``item_code`` / ``item_no`` / ``sku``."""
    handle_type = _bc_raw_type_from_handle(handle)
    raw_type = handle_type or record_type
    item_vals: set[str] = set()
    if isinstance(fields, Mapping):
        item_vals = {
            str(fields.get(k)).strip()
            for k in _ITEM_CODE_KEYS
            if not isinstance(fields.get(k), bool) and fields.get(k) not in (None, "")
        }
    exp = "" if isinstance(explicit_number, bool) or explicit_number is None else str(explicit_number).strip()
    from_fields = _number_from_fields(fields, record_type=raw_type, handle=handle)
    if raw_type in _BC_DOC_RECORD_TYPES and from_fields in item_vals:
        from_fields = None

    if raw_type in _BC_LINE_RECORD_TYPES:
        # Lines only link when their parent header number is actually present.
        if from_fields:
            return from_fields
        if isinstance(fields, Mapping):
            return None
        return exp or None

    if from_fields and not exp:
        return from_fields
    if exp:
        if raw_type in _BC_DOC_RECORD_TYPES and exp in item_vals:
            return from_fields
        return exp
    return from_fields


def _open_ro(path: Path) -> Optional[sqlite3.Connection]:
    if not path.is_file():
        return None
    try:
        if path.stat().st_size == 0:
            return None
    except OSError:
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
        conn.execute("PRAGMA query_only = ON")
        return conn
    except sqlite3.Error:
        return None


def _open_capture_store(base: Path, subdir: str) -> Optional[sqlite3.Connection]:
    """Open the live capture SQLite store for ``subdir``, preferring non-empty
    ``capture.db`` and falling back to non-empty ``capture.sqlite``."""
    folder = base / subdir
    for filename in ("capture.db", "capture.sqlite"):
        conn = _open_ro(folder / filename)
        if conn is not None:
            return conn
    return None


def _split_version(handle: str, scheme: str) -> tuple[str, str]:
    """Return ``(handle_without_fragment, path_without_version)`` for a scheme handle."""
    base = handle.split("#", 1)[0]
    rest = base[len(scheme):]
    if "/" not in rest:
        return base, rest.rsplit("@", 1)[0]
    head, _, tail = rest.rpartition("/")
    item_id = tail.partition("@")[0]
    return base, f"{head}/{item_id}"


def _mail_url(conn: sqlite3.Connection, handle: str,
              links: Optional[sqlite3.Connection] = None) -> Optional[str]:
    """The Outlook link of a captured message (or of an attachment's parent message).

    The stored ``webLink`` carries the immutable id, which Outlook on the web cannot open
    ("moved or deleted"). When the REST-id sidecar exists (``integrations.mail_links``),
    the link is built from the translated REST id of the same message, and a message with
    no translation (not yet synced, or gone from the mailbox) has no link. Without the
    sidecar (fixtures) the stored link is returned as before."""
    base, path_no_ver = _split_version(handle, "graph-mail://")
    url_expr = (
        "COALESCE("
        "json_extract(record, '$.original_url'), "
        "json_extract(record, '$.web_link'), "
        "json_extract(record, '$.webLink'))"
    )

    def finish(row) -> Optional[str]:
        if not row or not row[2]:
            return None
        if links is None:
            return _safe_https(row[2])
        from integrations import mail_links
        # the folder the message is in now (its current version): a REST id made in another
        # folder (moved since) opens "moved or deleted", so it is no link until re-translated
        cur = conn.execute(
            "SELECT folder_id FROM messages WHERE mailbox_id = ? AND message_id = ? "
            "ORDER BY (superseded_at IS NOT NULL) ASC, version_id DESC LIMIT 1",
            (row[0], row[1])).fetchone()
        return mail_links.lookup(links, row[0], row[1], cur[0] if cur else None)

    row = conn.execute(
        f"SELECT mailbox_id, message_id, {url_expr} FROM messages WHERE l1_handle = ? LIMIT 1",
        (base,),
    ).fetchone()
    if row and row[2]:
        return finish(row)
    if "/" in path_no_ver:
        mailbox_raw, msg_raw = path_no_ver.split("/", 1)
        mailbox = unquote(mailbox_raw)
        msg_id = unquote(msg_raw)
        msg_candidates = [msg_id] if msg_id == msg_raw else [msg_id, msg_raw]
        placeholders = ",".join("?" for _ in msg_candidates)
        row = conn.execute(
            f"SELECT mailbox_id, message_id, {url_expr} FROM messages "
            f"WHERE mailbox_id = ? AND message_id IN ({placeholders}) "
            "ORDER BY (superseded_at IS NOT NULL) ASC, version_id DESC LIMIT 1",
            [mailbox, *msg_candidates],
        ).fetchone()
        if row and row[2]:
            return finish(row)
    # Attachment handle fallback: resolve parent message_handle from attachments table.
    if "#attachment=" in handle:
        try:
            att_row = conn.execute(
                "SELECT message_handle FROM attachments WHERE l1_handle = ? LIMIT 1",
                (handle,),
            ).fetchone()
        except sqlite3.Error:
            att_row = None
        if att_row and isinstance(att_row[0], str) and att_row[0].startswith("graph-mail://"):
            parent_base, _ = _split_version(att_row[0], "graph-mail://")
            if parent_base != base:
                row = conn.execute(
                    f"SELECT mailbox_id, message_id, {url_expr} FROM messages "
                    "WHERE l1_handle = ? LIMIT 1",
                    (parent_base,),
                ).fetchone()
                if row and row[2]:
                    return finish(row)
    return None


def _sharepoint_url(conn: sqlite3.Connection, handle: str) -> Optional[str]:
    base, path_no_ver = _split_version(handle, "sharepoint://")
    url_expr = (
        "COALESCE("
        "json_extract(record, '$.original_url'), "
        "json_extract(record, '$.webUrl'), "
        "json_extract(record, '$.web_url'))"
    )
    row = conn.execute(
        f"SELECT {url_expr} FROM items WHERE l1_handle = ? LIMIT 1",
        (base,),
    ).fetchone()
    if row and row[0]:
        return _safe_https(row[0])
    if "/" not in path_no_ver:
        return None
    drive_raw, item_raw = path_no_ver.split("/", 1)
    drive_id = unquote(drive_raw)
    item_id = unquote(item_raw)
    row = conn.execute(
        f"SELECT {url_expr} FROM items "
        "WHERE drive_id = ? AND item_id = ? "
        "ORDER BY (superseded_at IS NOT NULL) ASC, version_id DESC LIMIT 1",
        (drive_id, item_id),
    ).fetchone()
    if row and row[0]:
        return _safe_https(row[0])
    return None


# A capture's own record that its source no longer holds an item (``versions``: the run that
# should have seen it did not since that time; 12-16 measure: 3 of 59 calendar links were
# recurring-meeting occurrences gone from Outlook since 12-07, all marked so): no link, the
# item opens here as captured. A store without the column holds no such record.
def _gone(conn: sqlite3.Connection) -> str:
    """The ``versions`` column that says since when the source no longer holds an item, or
    ``NULL`` for a store without it (fixtures, older stores)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(versions)")}
    return "missing_from_source_since" if "missing_from_source_since" in cols else "NULL"


def _teams_path_variants(handle: str, scheme: str) -> list[str]:
    _, raw_path = _split_version(handle, scheme)
    if "/" not in raw_path:
        return [raw_path]
    head, _, msg_id = raw_path.rpartition("/")
    norm_segs: list[str] = []
    unq_segs: list[str] = []
    for seg in head.split("/"):
        decoded = seg
        for _ in range(2):
            nxt = unquote(decoded)
            if nxt == decoded:
                break
            decoded = nxt
        norm_segs.append(quote(decoded, safe=""))
        unq_segs.append(decoded)
    canon = "/".join(norm_segs) + "/" + msg_id
    unq = "/".join(unq_segs) + "/" + unquote(msg_id)
    out: list[str] = []
    for cand in (canon, raw_path, unq):
        if cand not in out:
            out.append(cand)
    return out


def _teams_url(conn: sqlite3.Connection, handle: str) -> Optional[str]:
    if handle.startswith("teams-chat://"):
        kind, scheme = "teams_chat", "teams-chat://"
    else:
        kind, scheme = "teams_channel", "teams-channel://"
    candidates = _teams_path_variants(handle, scheme)
    placeholders = ",".join("?" for _ in candidates)
    url_expr = (
        "COALESCE("
        "json_extract(payload, '$.row.original_url'), "
        "json_extract(payload, '$.row.web_url'), "
        "json_extract(payload, '$.row.webUrl'))"
    )
    row = conn.execute(
        f"SELECT {url_expr}, {_gone(conn)} FROM versions "
        f"WHERE kind = ? AND path IN ({placeholders}) "
        "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
        [kind, *candidates],
    ).fetchone()
    if row and row[0] and not row[1]:
        return _safe_https(row[0])
    return None


_TEAMS_COPY = "our captured copy of the message opens here"


def _teams_outside(conn: sqlite3.Connection, handle: str, ids: frozenset[str]) -> Optional[str]:
    """Why Teams would not open ``handle`` for the reader whose Entra object ids are ``ids``
    (Teams opens a message only for its conversation's members), or None when the reader is
    one of the members the capture read for that conversation (its ``<thread>/conversation``
    row). A membership the capture did not read, or cut, is never taken as the reader's: the
    message then opens here as captured, never through a link that may be dead."""
    import json

    channel = handle.startswith("teams-channel://")
    kind, scheme = ("teams_channel", "teams-channel://") if channel else ("teams_chat", "teams-chat://")
    where = "this Teams channel's team" if channel else "this Teams chat"
    if not ids:
        return f"Your Teams account is not known here, so Teams may not open {where} for you; {_TEAMS_COPY}."
    candidates = [p.rpartition("/")[0] + "/conversation"
                  for p in _teams_path_variants(handle, scheme) if "/" in p]
    if not candidates:
        return f"The members of {where} are not known here, so a Teams link may not open for you; {_TEAMS_COPY}."
    row = conn.execute(
        "SELECT json_extract(payload, '$.row.participants'), "
        "json_extract(payload, '$.row.participants_truncated') FROM versions "
        f"WHERE kind = ? AND path IN ({','.join('?' for _ in candidates)}) "
        "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
        [kind, *candidates],
    ).fetchone()
    try:
        members = json.loads(row[0]) if row and isinstance(row[0], str) else None
    except ValueError:
        members = None
    found = {str(m.get("id") or "").strip().lower() for m in members
             if isinstance(m, Mapping)} - {""} if isinstance(members, list) else set()
    if found & {i.lower() for i in ids}:
        return None
    if not found or (row and row[1]):
        return f"The members of {where} are not known here, so a Teams link may not open for you; {_TEAMS_COPY}."
    if channel:
        return f"You are not a member of {where}, so Teams cannot open it for you; {_TEAMS_COPY}."
    return f"You are not in {where}, so Teams cannot open it for you; {_TEAMS_COPY}."


_SP_COPY = "our captured copy opens here"


def _acl_grants(acl: Any, own: frozenset[str]) -> Optional[bool]:
    """Whether a captured SharePoint permission set (``source_acl``) grants one of ``own``
    directly or every staff member; None when the permissions were not read."""
    if isinstance(acl, str):
        try:
            acl = json.loads(acl)
        except ValueError:
            return None
    if not isinstance(acl, Mapping) or acl.get("status", "read") != "read":
        return None
    ids = acl.get("identities")
    if not isinstance(ids, list):
        return None
    named = {str(i).strip().lower() for i in ids if isinstance(i, str)}
    if any(any(e in i for e in _SP_EVERYONE) for i in named):
        return True
    # "i:0#.f|membership|<address>": SharePoint's claim for one user
    named |= {i.rsplit("|", 1)[-1] for i in named if i.startswith("i:0#.f|membership|")}
    return bool(named & own)


def _sharepoint_outside(acl: Any, own: frozenset[str], what: str) -> Optional[str]:
    """Why SharePoint would not open an item whose captured permissions are ``acl`` for the
    reader whose ids and addresses are ``own``, or None when they grant the reader."""
    if not own:
        return f"Your SharePoint account is not known here, so SharePoint may not open this {what} for you; {_SP_COPY}."
    granted = _acl_grants(acl, own)
    if granted is None:
        return f"The permissions of this SharePoint {what} were not read, so a SharePoint link may not open for you; {_SP_COPY}."
    if granted:
        return None
    return (f"This SharePoint {what} is shared with you through a group or not at all, so "
            f"SharePoint may ask you to sign in or refuse it; {_SP_COPY}.")


def _sharepoint_acl(conn: sqlite3.Connection, handle: str) -> Any:
    base, path_no_ver = _split_version(handle, "sharepoint://")
    row = conn.execute("SELECT source_acl FROM items WHERE l1_handle = ? "
                       "ORDER BY (superseded_at IS NOT NULL) ASC, version_id DESC LIMIT 1",
                       (base,)).fetchone()
    if row is None and "/" in path_no_ver:
        drive_raw, item_raw = path_no_ver.split("/", 1)
        row = conn.execute("SELECT source_acl FROM items WHERE drive_id = ? AND item_id = ? "
                           "ORDER BY (superseded_at IS NOT NULL) ASC, version_id DESC LIMIT 1",
                           (unquote(drive_raw), unquote(item_raw))).fetchone()
    return row[0] if row else None


def _sharepoint_list_acl(conn: sqlite3.Connection, handle: str) -> Any:
    candidates = _sp_list_paths(handle)
    if not candidates:
        return None
    row = conn.execute("SELECT json_extract(payload, '$.meta.source_acl') FROM versions "
                       f"WHERE kind = 'sharepoint_list' AND path IN ({','.join('?' for _ in candidates)}) "
                       "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
                       candidates).fetchone()
    return row[0] if row else None


def bc_users(environ: Optional[Mapping[str, str]] = None,
             config: Optional[Mapping[str, Any]] = None) -> frozenset[str]:
    """The Business Central accounts (addresses or Entra object ids, lower case) named by the
    setting ``ontology/source_links.json`` gives (``systems.bc.users_env``); none: empty."""
    env = os.environ if environ is None else environ
    if config is None:
        from operating import alert_playbooks as ap
        config = ap.load_links()
    spec = ((config.get("systems") or {}).get("bc") or {}) if isinstance(config, Mapping) else {}
    name = spec.get("users_env") if isinstance(spec, Mapping) else None
    raw = str(env.get(str(name)) or "") if isinstance(name, str) and name else ""
    return frozenset(x.strip().lower() for x in raw.split(",") if x.strip())


def _bc_outside(own: frozenset[str], users: frozenset[str]) -> Optional[str]:
    """Why Business Central would not open for this reader, or None when they hold an account."""
    if not users:
        return ("Who holds a Business Central account is not set up here, so Business Central "
                "may ask you to sign in or refuse it; the record opens here.")
    if own & users:
        return None
    return ("You have no Business Central account known here, so Business Central would ask "
            "you to sign in or refuse it; the record opens here.")


def _calendar_mailbox(handle: str) -> str:
    _, path = _split_version(handle, "calendar-event://")
    return unquote(path.split("/", 1)[0]).strip().lower()


def _calendar_url(conn: sqlite3.Connection, handle: str) -> Optional[str]:
    _, raw_path = _split_version(handle, "calendar-event://")
    candidates = [raw_path]
    if "/" in raw_path:
        mailbox, ev = raw_path.split("/", 1)
        unq = f"{unquote(mailbox)}/{unquote(ev)}"
        enc = f"{quote(unquote(mailbox), safe='')}/{quote(unquote(ev), safe='')}"
        for cand in (unq, enc):
            if cand not in candidates:
                candidates.append(cand)
    placeholders = ",".join("?" for _ in candidates)
    url_expr = (
        "COALESCE("
        "json_extract(payload, '$.row.web_link'), "
        "json_extract(payload, '$.row.webLink'), "
        "json_extract(payload, '$.row.original_url'))"
    )
    row = conn.execute(
        f"SELECT {url_expr}, {_gone(conn)} FROM versions "
        f"WHERE kind = 'calendar_event' AND path IN ({placeholders}) "
        "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
        candidates,
    ).fetchone()
    if row and row[0] and not row[1]:
        return _safe_https(row[0])
    return None


def calendar_join_urls(handles: Sequence[str], *, state_dir: Optional[Path]) -> dict[str, str]:
    """``{handle: Teams join link}`` of calendar events as the meetings capture stored them
    (Graph's own ``onlineMeeting.joinUrl``, never one read out of the location's text); an
    event with none stored, or not in the capture, is left out."""
    wanted = [h for h in dict.fromkeys(handles) if isinstance(h, str)
              and h.startswith("calendar-event://")]
    if not wanted or state_dir is None:
        return {}
    conn = _open_capture_store(Path(state_dir), "meetings-capture")
    if conn is None:
        return {}
    from operating.briefs import _join_url   # the one check of a join link
    out: dict[str, str] = {}
    try:
        for h in wanted:
            _, raw_path = _split_version(h, "calendar-event://")
            candidates = list(dict.fromkeys([raw_path, unquote(raw_path)] + (
                [f"{quote(unquote(raw_path.split('/', 1)[0]), safe='')}/"
                 f"{quote(unquote(raw_path.split('/', 1)[1]), safe='')}"] if "/" in raw_path else [])))
            row = conn.execute(
                "SELECT json_extract(payload, '$.row.online_meeting') FROM versions "
                f"WHERE kind = 'calendar_event' AND path IN ({','.join('?' for _ in candidates)}) "
                "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
                candidates).fetchone()
            url = _join_url(row[0]) if row and row[0] else None
            if url:
                out[h] = url
    except sqlite3.Error:
        # the meetings list still shows; their join links are missing, said in the log
        logging.getLogger(__name__).warning("calendar join links unread", exc_info=True)
    finally:
        conn.close()
    return out


def _sp_list_paths(handle: str) -> list[str]:
    """The capture paths a ``sharepoint-list://<site>/<list>/<item>@...`` handle may be stored
    under (as written, canonical, encoded, decoded); none for a malformed handle."""
    _, raw_path = _split_version(handle, "sharepoint-list://")
    if not raw_path or "/" not in raw_path:
        return []
    candidates: list[str] = [raw_path]
    segs = raw_path.split("/")
    if len(segs) == 3:
        decoded = [unquote(s) for s in segs]
        canon = "/".join(
            quote(p.lower() if i < 2 else p, safe="") for i, p in enumerate(decoded)
        )
        unq = "/".join(p.lower() if i < 2 else p for i, p in enumerate(decoded))
        exact_enc = "/".join(quote(p, safe="") for p in decoded)
        for cand in (canon, exact_enc, unq):
            if cand and cand not in candidates:
                candidates.append(cand)
    return candidates


def _sharepoint_list_url(conn: sqlite3.Connection, handle: str,
                         roots: Optional[dict[str, Optional[str]]] = None) -> Optional[str]:
    """Captured ``webUrl`` of a ``sharepoint-list://<site>/<list>/<item>@...`` item from
    ``sharepoint-list-capture/capture.db`` (read-only, fail closed on missing)."""
    candidates = _sp_list_paths(handle)
    if not candidates:
        return None
    placeholders = ",".join("?" for _ in candidates)
    url_expr = (
        "COALESCE("
        "json_extract(payload, '$.row.webUrl'), "
        "json_extract(payload, '$.row.web_url'), "
        "json_extract(payload, '$.row.original_url'))"
    )
    row = conn.execute(
        f"SELECT {url_expr}, path, json_extract(payload, '$.row.id'), {_gone(conn)} FROM versions "
        f"WHERE kind = 'sharepoint_list' AND path IN ({placeholders}) "
        "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
        candidates,
    ).fetchone()
    if not row or not _safe_https(row[0]) or row[3]:
        return None
    return _list_item_page(conn, row[0], row[1], row[2], {} if roots is None else roots)


def _list_root(conn: sqlite3.Connection, site_list: str) -> Optional[str]:
    """The address of a list as its captured items show it: the folder every one of its
    items sits in or below. Its items' folders are read once; the shortest is the list only
    when it holds every other one (an item kept in a sub-folder sits deeper). When it does
    not (12-14: a Tasks list whose items are all in sub-folders, no item at its top), the
    list's address is not known from the capture and its items get no link. The capture
    does not read a list's own address; a list whose items all sit in one sub-folder cannot
    be told from its top here (said in the decision record)."""
    parents = {str(u).rstrip("/").rpartition("/")[0] for (u,) in conn.execute(
        "SELECT json_extract(payload, '$.row.webUrl') FROM versions "
        "WHERE kind = 'sharepoint_list' AND path >= ? AND path < ? AND superseded_at IS NULL",
        (site_list, site_list + "\uffff")) if isinstance(u, str) and u.endswith("_.000")}
    root = min(parents, key=len, default=None)
    if root is None or any(p != root and not p.startswith(root + "/") for p in parents):
        return None
    return root


def _list_item_page(conn: sqlite3.Connection, web_url: str, path: str, item_id: Any,
                    roots: dict[str, Optional[str]]) -> Optional[str]:
    """The page a SharePoint list item opens on. Graph's ``webUrl`` of an item in a list is
    its hidden ``<id>_.000`` file, which a browser cannot open (12-14 measure: 15,802 of
    15,811 captured list items); the item opens on its list's display form,
    ``<list>/DispForm.aspx?ID=<id>`` (SharePoint's own item page). The list's address is the
    folder its items sit in: the shortest such folder among the list's captured items (an
    item kept in a sub-folder sits deeper). Any other ``webUrl`` (a library's file) is the
    item's own page. A ``_.000`` file that is not the item's own id's, or an item whose list
    address is not found that way, gets no link."""
    ident = str(item_id or "").strip()
    parent, _, leaf = web_url.rstrip("/").rpartition("/")
    if not leaf.endswith("_.000"):
        return _safe_https(web_url)
    if not ident or leaf != f"{ident}_.000":
        return None
    site_list = path.rsplit("/", 1)[0] + "/"
    if site_list not in roots:
        roots[site_list] = _list_root(conn, site_list)   # once per list in a batch
    root = roots[site_list]
    if not root or not (parent == root or parent.startswith(root + "/")):
        return None
    return _safe_https(f"{root}/DispForm.aspx?ID={quote(ident, safe='')}")


def _planner_url(handle: str) -> Optional[str]:
    """Direct Microsoft Planner task URL for ``planner-task://<plan_id>/<task_id>@...``."""
    if not handle.startswith("planner-task://"):
        return None
    _, path_no_ver = _split_version(handle, "planner-task://")
    if "/" not in path_no_ver:
        return None
    plan_raw, task_raw = path_no_ver.split("/", 1)
    plan_id = unquote(plan_raw).strip()
    task_id = unquote(task_raw).strip()
    if (
        not plan_id
        or not task_id
        or "/" in plan_id
        or "/" in task_id
        or plan_id in (".", "..")
        or task_id in (".", "..")
    ):
        return None
    return _safe_https(
        f"https://planner.cloud.microsoft/webui/plan/{quote(plan_id, safe='')}"
        f"/view/board/task/{quote(task_id, safe='')}"
    )


def _bc_captured_number(
    conn: Optional[sqlite3.Connection],
    handle: str,
    record_type: Optional[str] = None,
) -> Optional[str]:
    """Look up a BC record's card filter number (e.g. Item ``number``) from ``bc-capture``
    when the evidence row itself did not carry the number field (read-only, fail closed)."""
    if conn is None or not handle.startswith("bc://"):
        return None
    _, raw_path = _split_version(handle, "bc://")
    if not raw_path or "/" not in raw_path:
        return None
    segs = [unquote(s) for s in raw_path.split("/")]
    if len(segs) != 4 or not all(segs):
        return None
    candidates = [raw_path]
    rebuilt = "/".join(quote(s, safe="") for s in segs)
    low_env = "/".join([quote(segs[0].lower(), safe=""), quote(segs[1].lower(), safe=""),
                        quote(segs[2], safe=""), quote(segs[3].lower(), safe="")])
    for cand in (rebuilt, low_env, "/".join(segs)):
        if cand and cand not in candidates:
            candidates.append(cand)
    placeholders = ",".join("?" for _ in candidates)
    try:
        row = conn.execute(
            f"SELECT payload FROM versions WHERE kind = 'bc' AND path IN ({placeholders}) "
            "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
            candidates,
        ).fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    try:
        payload = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    except ValueError:
        return None
    rec_row = payload.get("row") if isinstance(payload, Mapping) else None
    if not isinstance(rec_row, Mapping):
        return None
    return _bc_number_for_item(handle, record_type, None, rec_row)


def _bc_url(
    handle: str,
    *,
    record_type: Optional[str] = None,
    number: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    if not handle.startswith("bc://") or not number:
        return None
    env = os.environ if environ is None else environ
    if not str(env.get("PLX_BC_WEB_URL") or "").strip().startswith("https://"):
        return None
    handle_rtype: Optional[str] = None
    parts = handle[len("bc://"):].split("/")
    if len(parts) >= 3:
        entity = unquote(parts[2]).split("@", 1)[0].strip().lower()
        handle_rtype = _BC_ENTITY_TO_TYPE.get(entity)
    rtype = handle_rtype or (_BC_TYPE_ALIASES.get(record_type, record_type) if record_type else None)
    if not rtype:
        return None
    try:
        from operating import alert_playbooks as ap

        links = ap.source_links(
            f"{rtype}:bc.live:lookup",
            number,
            ap.load_links(),
            env,
            handle=handle,
        )
    except Exception:  # noqa: BLE001 - fail closed when link config unavailable
        return None
    for entry in links:
        if entry.get("status") == "ready":
            url = _safe_https(entry.get("url"))
            if url:
                return url
    return None


def _portal_row(handle: str) -> tuple[Optional[str], Mapping[str, Any]]:
    """``(table, key)`` of a cited Portal row ``api://public.<table>/<key json>@<version>``;
    ``(None, {})`` for anything else (never parsed past what the handle states)."""
    if not _is_portal_api_handle(handle):
        return None, {}
    rest = handle[len("api://"):].split("#", 1)[0]
    relation, _, key_part = rest.partition("/")
    table = unquote(relation).split(".")[-1].strip().lower() or None
    key_text = unquote(key_part.rsplit("@", 1)[0]) if key_part else ""
    try:
        key = json.loads(key_text) if key_text else {}
    except ValueError:
        key = {}
    return table, key if isinstance(key, Mapping) else {}


def _field_value(fields: Optional[Mapping[str, Any]], name: str) -> Optional[str]:
    """A record field as the record page and the evidence carry it (``name`` or ``row.name``)."""
    if not isinstance(fields, Mapping):
        return None
    for key in (name, f"row.{name}"):
        val = fields.get(key)
        if isinstance(val, bool) or val is None:
            continue
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val).strip()
    return None


def portal_page(handle: str, fields: Optional[Mapping[str, Any]] = None,
                environ: Optional[Mapping[str, str]] = None,
                config: Optional[Mapping[str, Any]] = None) -> tuple[Optional[str], str]:
    """``(url, "")`` of a cited Portal row's page (``portal_link``), else ``(None, why)``."""
    url, _label, why = portal_link(handle, fields, environ, config)
    return url, why


PORTAL_LABEL = "Open in Portal"


def parent_label(what: str) -> str:
    """The link label of a page that is the record's parent's, not its own: it says so."""
    return f"Open its {what} in Portal"


def portal_link(handle: str, fields: Optional[Mapping[str, Any]] = None,
                environ: Optional[Mapping[str, str]] = None,
                config: Optional[Mapping[str, Any]] = None
                ) -> tuple[Optional[str], str, str]:
    """The Portal page of a cited Portal row: ``(url, label, "")``, else ``(None, "", why)``.
    The page is the one ``ontology/source_links.json`` (``systems.portal.pages``) declares for
    the row's table, filled with the id both Portal databases hold (the handle's key column,
    past a declared ``key_prefix`` when the shared id is only the rest; the record field the
    entry names; its FileMaker twin's id). A kind with no page of its own opens its parent's
    (``parents``: ``portal_ids`` reads the parent's id) and the label says it is the parent's,
    as it does for a page entry that is its record's parent (``opens_parent``). The base is
    ``PLX_PORTAL_WEB_URL`` (https). A table with no declared page, a row without its id or an
    unset base gets no link, never a guessed one."""
    env = os.environ if environ is None else environ
    if config is None:
        from operating import alert_playbooks as ap
        config = ap.load_links()
    spec = ((config.get("systems") or {}).get("portal") or {}) if isinstance(config, Mapping) else {}
    base = _safe_https(env.get(str(spec.get("base_env") or "PLX_PORTAL_WEB_URL")))
    if not base:
        return None, "", "Portal links are not set up on this server; it opens here."
    table, key = _portal_row(handle)
    pages = spec.get("pages") or {}
    page = pages.get(table or "")
    if not isinstance(page, Mapping):
        return None, "", "The Portal has no page of its own for this kind of record; it opens here."
    from .portal_ids import UNREAD, parent_key, parents, twin_key
    unread = isinstance(fields, Mapping) and bool(fields.get(UNREAD))
    if not isinstance(page.get("path"), str):
        ups = parents(page)
        for p in ups:
            ppage = pages.get(str(p["table"]))
            value = _field_value(fields, parent_key(str(p["table"])))
            if value and isinstance(ppage, Mapping) and isinstance(ppage.get("path"), str):
                path = ppage["path"].replace("{value}", quote(value, safe=""))
                url = _safe_https(base.rstrip("/") + path)
                if url:
                    return url, parent_label(str(p.get("label") or "record")), ""
        if not ups:
            return None, "", "The Portal has no page of its own for this kind of record; it opens here."
        if unread:
            return None, "", ("The Portal id of this record's parent could not be read just now, "
                              "so it opens here.")
        what = str(ups[0].get("label") or "parent record")
        return None, "", (f"The Portal has no page of its own for this kind of record, and its "
                          f"{what} has no id the live Portal shares with the copy read here, so "
                          f"it opens here.")
    if page.get("key"):
        raw = key.get(page["key"])
        value = str(raw).strip() if isinstance(raw, (str, int)) and not isinstance(raw, bool) else None
        prefix = page.get("key_prefix")
        if value and isinstance(prefix, str) and prefix:
            # only an id issued by FileMaker is in both databases: the rest after its prefix
            value = value[len(prefix):].strip() if value.startswith(prefix) else None
    elif isinstance(page.get("twin"), Mapping):
        # the FileMaker row that is the same record (``portal_ids``): its id, when one row is it
        value = _field_value(fields, twin_key(str(page["twin"].get("binding") or "")))
    else:
        value = _field_value(fields, str(page.get("field") or ""))
    if not value:
        if unread:
            return None, "", ("The Portal id of this record could not be read just now, so it "
                              "opens here.")
        return None, "", ("This Portal record has no id the live Portal shares with the copy "
                          "read here, so it opens here.")
    path = page["path"].replace("{value}", quote(value, safe=""))
    url = _safe_https(base.rstrip("/") + path)
    if not url:
        return None, "", "No link into the Portal is known for this record; it opens here."
    what = page.get("opens_parent")
    return url, (parent_label(str(what)) if isinstance(what, str) and what else PORTAL_LABEL), ""


def _portal_url(
    handle: str,
    *,
    fields: Optional[Mapping[str, Any]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> tuple[Optional[str], str]:
    """``(url, label)`` of a ``portal://`` path under ``PLX_PORTAL_WEB_URL``, or of a cited
    Portal row's page (``portal_link``: a parent's page says so in its label)."""
    if handle.startswith("portal://"):
        env = os.environ if environ is None else environ
        base = _safe_https(env.get("PLX_PORTAL_WEB_URL"))
        _, rel = _split_version(handle, "portal://")
        rel_clean = rel.strip("/")
        url = _safe_https(f"{base.rstrip('/')}/{rel_clean}") if base and rel_clean else None
        return url, PORTAL_LABEL
    try:
        url, label, _ = portal_link(handle, fields, environ)
        return url, label or PORTAL_LABEL
    except Exception:  # noqa: BLE001 - logged; the record opens here and no_link_reason says why
        logging.getLogger(__name__).warning("portal link failed for %s", handle[:80], exc_info=True)
        return None, ""


def _mc_spec(config: Optional[Mapping[str, Any]] = None) -> Mapping[str, Any]:
    if config is None:
        from operating import alert_playbooks as ap
        config = ap.load_links()
    spec = ((config.get("systems") or {}).get("mc") or {}) if isinstance(config, Mapping) else {}
    return spec if isinstance(spec, Mapping) else {}


def _mc_base(spec: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Mission Control's web address: the setting ``base_env`` names (https) when set, else the
    declared ``base`` (``ontology/source_links.json`` ``systems.mc``)."""
    env = os.environ if environ is None else environ
    base = _safe_https(env.get(str(spec.get("base_env") or ""))) or _safe_https(spec.get("base"))
    return base.rstrip("/") if base else None


def _mc_parts(handle: str) -> list[str]:
    scheme = "mc://" if handle.startswith("mc://") else "mission-control://"
    _, path_no_ver = _split_version(handle, scheme)
    parts = [unquote(p) for p in path_no_ver.split("/") if p]
    if len(parts) >= 3 and parts[0].lower() in ("live", "production", "staging", "sandbox", "dev"):
        parts = parts[1:]
    return parts


def _mc_captured_row(conn: Optional[sqlite3.Connection], handle: str) -> Mapping[str, Any]:
    """The captured MC row of ``handle`` (its ``task_id``, an approval's ``gate_scope``), else {}."""
    if conn is None:
        return {}
    scheme = "mc://" if handle.startswith("mc://") else "mission-control://"
    _, path = _split_version(handle, scheme)
    row = conn.execute(
        "SELECT json_extract(payload, '$.row') FROM versions "
        "WHERE path = ? ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
        (path,),
    ).fetchone()
    try:
        got = json.loads(row[0]) if row and isinstance(row[0], str) else {}
    except ValueError:
        got = {}
    return got if isinstance(got, Mapping) else {}


def _mc_page(spec: Mapping[str, Any], base: str, collection: str, value: Any
             ) -> Optional[str]:
    """The page of an MC record of ``collection`` with id ``value``, when the id is the kind
    that page opens (MC sends any other id home)."""
    page = (spec.get("pages") or {}).get(collection)
    if not isinstance(page, Mapping) or not isinstance(page.get("path"), str):
        return None
    ident = str(value or "").strip()
    pattern = page.get("id")
    if not ident or not isinstance(pattern, str) or not re.fullmatch(pattern, ident):
        return None
    return _safe_https(base + page["path"].replace("{id}", quote(ident, safe="")))


def mc_links(
    handle: str,
    *,
    environ: Optional[Mapping[str, str]] = None,
    conn: Optional[sqlite3.Connection] = None,
    config: Optional[Mapping[str, Any]] = None,
) -> list[tuple[str, str]]:
    """``[(url, label), ...]`` where a cited Mission Control record opens, its own page first
    (``ontology/source_links.json`` ``systems.mc``): a task, a project, a bucket on their
    pages; an approval gate on the Approvals screen where it is decided, then its task's page
    and the pull request its captured ``gate_scope`` names; a task event on its task's page.
    A record MC has no page for, or an id that page would not open, gets none (never a
    guessed route)."""
    spec = _mc_spec(config)
    base = _mc_base(spec, environ)
    parts = _mc_parts(handle)
    if not base or len(parts) < 2:
        return []
    collection, item_id = parts[0].lower(), parts[1].split("~", 1)[0]
    page = (spec.get("pages") or {}).get(collection)
    if not isinstance(page, Mapping):
        return []
    row = _mc_captured_row(conn, handle) if (page.get("task") or page.get("pr")) else {}
    out: list[tuple[str, str]] = []
    own = _mc_page(spec, base, collection, item_id)
    if own:
        out.append((own, str(page.get("label") or "Open in Mission Control")))
    if page.get("task"):
        task = _mc_page(spec, base, "tasks", row.get("task_id") or
                        (item_id if collection == "task_events" else None))
        if task:
            out.append((task, "Open in Mission Control" if not out else
                        f"Open in Mission Control: {str(row.get('task_id')).upper()}"))
    pr_spec = spec.get("pull_request")
    scope = row.get("gate_scope") if page.get("pr") else None
    if isinstance(pr_spec, Mapping) and isinstance(scope, Mapping):
        repo, pr = str(scope.get("repo") or ""), scope.get("pr")
        if (isinstance(pr, int) and not isinstance(pr, bool) and pr > 0
                and re.fullmatch(str(pr_spec.get("repo") or "^$"), repo)):
            url = _safe_https(str(pr_spec.get("url") or "").replace("{repo}", repo)
                              .replace("{pr}", str(pr)))
            if url:
                out.append((url, str(pr_spec.get("label") or "Open pull request")
                            .replace("{pr}", str(pr))))
    return list(dict.fromkeys(out))


def _mail_mailbox(handle: str) -> str:
    _, path = _split_version(handle, "graph-mail://")
    return unquote(path.split("/", 1)[0]).strip().lower()


def mailbox_copies(handles: Sequence[str], *, state_dir: Optional[Path]) -> dict[str, tuple[str, str]]:
    """``{handle: (mailbox address, captured at)}`` for messages (or their attachments) as the
    mail capture holds them: whose Outlook the copy is in and when it was captured. A handle
    the capture does not hold is left out."""
    wanted = [h for h in dict.fromkeys(handles) if isinstance(h, str) and h.startswith("graph-mail://")]
    if not wanted or state_dir is None:
        return {}
    conn = _open_capture_store(Path(state_dir), "mail-capture")
    if conn is None:
        return {}
    out: dict[str, tuple[str, str]] = {}
    try:
        for h in wanted:
            base, path = _split_version(h, "graph-mail://")
            row = conn.execute(
                "SELECT b.upn, m.recorded_at FROM messages m JOIN mailboxes b USING (mailbox_id) "
                "WHERE m.l1_handle = ? LIMIT 1", (base,)).fetchone()
            if row is None and "/" in path:
                box, msg = path.split("/", 1)
                row = conn.execute(
                    "SELECT b.upn, m.recorded_at FROM messages m JOIN mailboxes b USING (mailbox_id) "
                    "WHERE m.mailbox_id = ? AND m.message_id = ? "
                    "ORDER BY (m.superseded_at IS NOT NULL) ASC, m.version_id DESC LIMIT 1",
                    (unquote(box), unquote(msg))).fetchone()
            if row and row[0]:
                out[h] = (str(row[0]), str(row[1] or ""))
    except sqlite3.Error:
        logging.getLogger(__name__).warning("mailbox copies not read", exc_info=True)
    finally:
        conn.close()
    return out


def copy_note(mailbox: str, captured_at: str = "") -> str:
    """How a message in another person's mailbox opens: as the copy captured from it."""
    day = ""
    if captured_at:
        from datetime import datetime
        try:
            day = datetime.fromisoformat(captured_at.replace("Z", "+00:00")).strftime("%-d %b %Y")
        except ValueError:
            day = ""
    when = f", captured {day}" if day else ""
    return f"Copy from {mailbox}'s Outlook{when}; not in your mailbox. It opens here as captured."


def no_link_reason(handle: str, system: str = "", *, reader: Optional[LinkReader] = None,
                   fields: Optional[Mapping[str, Any]] = None,
                   copy: Optional[tuple[str, str]] = None) -> str:
    """Why an item has no link into its original system, in plain words (said, never a dead
    link). The in-app view still opens it."""
    h = str(handle or "")
    if reader is not None and h in reader.unlinked and not h.startswith("graph-mail://"):
        # the reader's own reason (not a member, not granted, no account): said before any
        # scheme's general one
        return reader.unlinked[h]
    if h.startswith("sql://"):
        # before any system's reason: a calculation over Sage rows is still a calculation
        return ("A calculation over the records, not a record in another system: it opens here, "
                "with how the figure was worked out and the records behind it.")
    if h.startswith("graph-mail://"):
        if reader is not None and _mail_mailbox(h) not in reader.mailboxes:
            if copy:
                return copy_note(*copy)
            return ("This copy is in another person's mailbox and you have no copy of it, so "
                    "Outlook cannot open it for you; it opens here as captured.")
        return ("Outlook has no openable link for this message yet (or it is no longer in the mailbox); "
                "it opens here.")
    if h.startswith(("mc://", "mission-control://")):
        return "Mission Control has no page of its own for this kind of record; it opens here."
    if h.startswith("bc://"):
        return "Business Central links are not set up on this server; it opens here."
    if (h.startswith("api://") and not _is_portal_api_handle(h)) or system == "Sage":
        return "Sage 300 has no web page to link to; this is the Sage record as read, opened here."
    if h.startswith(("filemaker://", "fm://", "api://fm.")) or system == "FileMaker":
        return "FileMaker (desktop) has no web page to link to; this is the FileMaker record as read, and it opens here."
    if h.startswith("portal://"):
        return "Portal links are not set up on this server; it opens here."
    if _is_portal_api_handle(h):
        try:
            return portal_page(h, fields)[1] or "No link into the Portal is known for this record; it opens here."
        except Exception:  # noqa: BLE001 - the reason stays plain
            return "Portal links are not set up on this server; it opens here."
    if h.startswith("doc://"):
        return "A query result over the records: what it covers and its first rows are shown above; it has no page of its own."
    if h.startswith("record://"):
        return "A row as the answer read it, shown above; its record could not be matched to a single page."
    if h.startswith(("teams-chat://", "teams-channel://")):
        return "Teams gave no link for this message; it opens here."
    if h.startswith("calendar-event://"):
        return ("Outlook has no openable link for this event (cancelled, or changed since it "
                "was captured); it opens here as captured.")
    if h.startswith("sharepoint-list://"):
        return "SharePoint gave no web address for this list item; it opens here."
    if h.startswith("planner-task://"):
        return "Planner has no direct link for this task; it opens here."
    if h.startswith("sharepoint://"):
        return "SharePoint gave no web address for this file; it opens here."
    return "No link into the original system is known for this item; it opens here."


def attachment_names(handles: Sequence[str], *, state_dir: Optional[Path]) -> dict[str, str]:
    """``{handle: file name}`` for mail attachment handles (``...#attachment=...``), as the
    mail capture stores each attachment's name; a handle not found there is left out."""
    wanted = [h for h in dict.fromkeys(handles) if isinstance(h, str) and h.startswith("graph-mail://")
              and "#attachment=" in h]
    if not wanted or state_dir is None:
        return {}
    conn = _open_capture_store(Path(state_dir), "mail-capture")
    if conn is None:
        return {}
    out: dict[str, str] = {}
    try:
        for h in wanted:
            row = conn.execute("SELECT json_extract(metadata, '$.name') FROM attachments "
                               "WHERE l1_handle = ? LIMIT 1", (h,)).fetchone()
            if row and isinstance(row[0], str) and row[0].strip():
                out[h] = row[0].strip()
    except sqlite3.Error:
        return out
    finally:
        conn.close()
    return out


def resolve_external_links_batch(
    items: Sequence[Mapping[str, Any]],
    *,
    state_dir: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    reader: Optional[LinkReader] = None,
    also: Optional[dict[str, list[tuple[str, str]]]] = None,
) -> dict[str, tuple[str, str]]:
    """Resolve ``{handle: (external_url, external_label)}`` for a batch of handles
    already returned to this reader. Opens each needed capture SQLite store at most once.
    With ``reader``, a message is linked only through the reader's own copy (``LinkReader``):
    another mailbox's copy gets no link (``no_link_reason`` says why).

    A link is only ever its system's own, worked out from the handle and the capture (the one
    definition): a URL a row or a tool result happens to carry is never taken for the
    record's (12-14: Portal search pages shown as "Open in Portal" on Sage and BC records).
    ``also``, when given, receives the further places a record opens beside its own page
    (an MC approval's task page and pull request)."""
    resolved: dict[str, tuple[str, str]] = {}
    mail_handles: list[str] = []
    sp_handles: list[str] = []
    sp_list_handles: list[str] = []
    teams_handles: list[str] = []
    cal_handles: list[str] = []
    bc_items: list[tuple[str, Optional[str], Optional[str]]] = []
    portal_items: list[tuple[str, Any]] = []
    mc_handles: list[str] = []

    for item in items:
        handle = str(item.get("handle") or "").strip()
        if not handle or handle in resolved or _is_short_ref(handle):
            continue
        if handle.startswith("https://"):
            url = _safe_https(handle)
            if url:
                resolved[handle] = (url, label_for_external_url(url, handle))
            continue
        if handle.startswith("planner-task://"):
            url = _planner_url(handle)
            if url:
                resolved[handle] = (url, "Open in Planner")
            continue
        if handle.startswith("graph-mail://"):
            mail_handles.append(handle)
        elif handle.startswith("sharepoint://"):
            sp_handles.append(handle)
        elif handle.startswith("sharepoint-list://"):
            sp_list_handles.append(handle)
        elif handle.startswith(("teams-chat://", "teams-channel://")):
            teams_handles.append(handle)
        elif handle.startswith("calendar-event://"):
            cal_handles.append(handle)
        elif handle.startswith("bc://"):
            rtype = item.get("record_type")
            num = _bc_number_for_item(handle, rtype, item.get("number"), item.get("fields"))
            bc_items.append((handle, rtype, num))
        elif handle.startswith("portal://") or _is_portal_api_handle(handle):
            portal_items.append((handle, item.get("fields")))
        elif handle.startswith(("mc://", "mission-control://")):
            mc_handles.append(handle)

    # the reader's own copy of each message (never another mailbox's: its link is dead here)
    mail_via: dict[str, str] = {h: h for h in mail_handles}
    if reader is not None and mail_handles:
        foreign = [h for h in mail_handles if _mail_mailbox(h) not in reader.mailboxes]
        copies: Mapping[str, str] = {}
        if foreign and reader.find_copies is not None and reader.mailboxes:
            try:
                copies = reader.find_copies(foreign, reader.mailboxes) or {}
            except Exception:  # noqa: BLE001 - no copy found: no link, said by no_link_reason
                copies = {}
        for h in foreign:
            copy = copies.get(h)
            if copy and _mail_mailbox(copy) in reader.mailboxes:
                mail_via[h] = copy
            else:
                mail_via.pop(h, None)

    if state_dir is not None:
        base = Path(state_dir)
        if mail_via:
            conn = _open_capture_store(base, "mail-capture")
            if conn is not None:
                try:
                    from integrations import mail_links
                    links = mail_links.open_store(base)
                except (sqlite3.Error, OSError):
                    links = None
                try:
                    for h, via in mail_via.items():
                        url = _mail_url(conn, via, links)
                        if url:
                            resolved[h] = (url, label_for_external_url(url, h))
                except sqlite3.Error:
                    pass
                finally:
                    conn.close()
                    if links is not None:
                        links.close()
        list_roots: dict[str, Optional[str]] = {}   # each list's address, read once a batch
        for handles, store, url_of, acl_of, what in (
                (sp_handles, "sharepoint-capture", _sharepoint_url, _sharepoint_acl, "file"),
                (sp_list_handles, "sharepoint-list-capture",
                 lambda conn, h: _sharepoint_list_url(conn, h, list_roots),
                 _sharepoint_list_acl, "list item")):
            if not handles:
                continue
            conn = _open_capture_store(base, store)
            if conn is None:
                continue
            try:
                for h in handles:
                    url = url_of(conn, h)
                    if url and reader is not None:
                        outside = _sharepoint_outside(acl_of(conn, h), reader.own(), what)
                        if outside:
                            reader.unlinked[h] = outside
                            continue
                    if url:
                        resolved[h] = (url, label_for_external_url(url, h))
            except sqlite3.Error:
                # the items left open here as captured; said in the log, never silently
                logging.getLogger(__name__).warning("sharepoint links unread", exc_info=True)
            finally:
                conn.close()
        if teams_handles:
            conn = _open_capture_store(base, "teams-capture")
            if conn is not None:
                try:
                    for h in teams_handles:
                        url = _teams_url(conn, h)
                        if url and reader is not None:
                            outside = _teams_outside(conn, h, reader.mailboxes)
                            if outside:
                                reader.unlinked[h] = outside
                                continue
                        if url:
                            resolved[h] = (url, label_for_external_url(url, h))
                except sqlite3.Error:
                    # the messages left open here as captured; said in the log, never silently
                    import logging
                    logging.getLogger(__name__).warning("teams links unread", exc_info=True)
                finally:
                    conn.close()
        if cal_handles:
            conn = _open_capture_store(base, "meetings-capture")
            if conn is not None:
                try:
                    for h in cal_handles:
                        if reader is not None and _calendar_mailbox(h) not in reader.mailboxes:
                            reader.unlinked[h] = (
                                "This event is in another person's calendar, so Outlook cannot "
                                "open it for you; it opens here as captured.")
                            continue
                        url = _calendar_url(conn, h)
                        if url:
                            resolved[h] = (url, label_for_external_url(url, h))
                except sqlite3.Error:
                    logging.getLogger(__name__).warning("calendar links unread", exc_info=True)
                finally:
                    conn.close()

    if bc_items and reader is not None:
        outside = _bc_outside(reader.own(), bc_users(environ))
        if outside:
            for h, _, _ in bc_items:
                reader.unlinked[h] = outside
            bc_items = []
    if bc_items:
        need_bc_store = state_dir is not None and any(not num for _, _, num in bc_items)
        bc_conn = _open_capture_store(Path(state_dir), "bc-capture") if need_bc_store else None
        try:
            for h, rtype, num in bc_items:
                if not num and bc_conn is not None:
                    num = _bc_captured_number(bc_conn, h, rtype)
                url = _bc_url(h, record_type=rtype, number=num, environ=environ)
                if url:
                    resolved[h] = (url, "Open in Business Central")
        finally:
            if bc_conn is not None:
                bc_conn.close()

    for h, fields in portal_items:
        url, label = _portal_url(h, fields=fields, environ=environ)
        if url:
            resolved[h] = (url, label)

    if mc_handles:
        mc_conn = _open_capture_store(Path(state_dir), "mc-capture") if state_dir is not None else None
        try:
            for h in mc_handles:
                try:
                    got = mc_links(h, environ=environ, conn=mc_conn)
                except sqlite3.Error:
                    # the record opens here; said in the log, never silently
                    logging.getLogger(__name__).warning("mc links unread", exc_info=True)
                    got = []
                if got:
                    resolved[h] = got[0]
                    if also is not None and got[1:]:
                        also[h] = got[1:]
        finally:
            if mc_conn is not None:
                mc_conn.close()

    return resolved


COPY_LABEL = "Opens copy"


def describe_source_link(
    handle: str,
    system: str = "",
    *,
    external_url: Optional[str] = None,
    external_label: Optional[str] = None,
    reader: Optional[LinkReader] = None,
    fields: Optional[Mapping[str, Any]] = None,
    copy: Optional[tuple[str, str]] = None,
    no_link_override: Optional[str] = None,
) -> dict[str, Any]:
    """Return honest link metadata for any source handle.

    - Verified native external ``https://`` URL -> ``opens_copy=False``, ``copy_label=None``, ``no_link=None``.
    - Otherwise (opens captured copy in Workbench) -> ``opens_copy=True``,
      ``copy_label="Opens copy"``, and a plain ``no_link`` reason explaining why it opens a copy.
    """
    safe = _safe_https(external_url)
    if safe:
        return {
            "external_url": safe,
            "external_label": external_label or label_for_external_url(safe, handle),
            "opens_copy": False,
            "copy_label": None,
            "no_link": None,
        }
    reason = no_link_override or no_link_reason(
        handle, system, reader=reader, fields=fields, copy=copy,
    )
    return {
        "external_url": None,
        "external_label": None,
        "opens_copy": True,
        "copy_label": COPY_LABEL,
        "no_link": reason,
    }


def is_link_honest(item: Mapping[str, Any]) -> bool:
    """True when an evidence/source payload either has a verified https external URL to its
    original system OR plainly marks itself as opening a captured copy."""
    ext = _safe_https(item.get("external_url"))
    if ext:
        return True
    if bool(item.get("opens_copy")) and str(item.get("copy_label") or "").strip():
        return True
    note = str(item.get("no_link") or item.get("copy_note") or "").strip().lower()
    return bool(note and ("copy" in note or "opens here" in note or "no page" in note))


def resolve_external_link(
    handle: str,
    *,
    fields: Optional[Mapping[str, Any]] = None,
    record_type: Optional[str] = None,
    number: Optional[str] = None,
    state_dir: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    reader: Optional[LinkReader] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve ``(external_url, external_label)`` for one authorized handle."""
    got = resolve_external_links_batch(
        [{"handle": handle, "fields": fields, "record_type": record_type, "number": number}],
        state_dir=state_dir,
        environ=environ,
        reader=reader,
    )
    return got.get(handle, (None, None))
