"""Direct external links into source systems (SharePoint, Outlook, Teams, Calendar,
Business Central) for citation handles a reader has already been authorized to see.

Every lookup is read-only and strictly keyed by handle: callers MUST ONLY pass handles
that already passed this reader's own session or door gates (``plx.open``, ``plx.search``,
``plx.sql``, ``plx.read_document``, ``/api/source``). Any missing store, unreadable file,
or unconfigured system fails closed to ``(None, None)``.
"""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote, unquote, urlsplit


_BC_ENTITY_TO_TYPE: dict[str, str] = {
    "purchaseorders": "PurchaseOrder",
    "purchaseorderlines": "PurchaseOrder",
    "purchase_orders": "PurchaseOrder",
    "purchase_order_lines": "PurchaseOrder",
    "salesorders": "SalesOrder",
    "salesorderlines": "SalesOrder",
    "sales_orders": "SalesOrder",
    "sales_order_lines": "SalesOrder",
    "salesinvoices": "SalesInvoice",
    "salesinvoicelines": "SalesInvoice",
    "sales_invoices": "SalesInvoice",
    "sales_invoice_lines": "SalesInvoice",
    "salesquotes": "Quote",
    "quotes": "Quote",
    "items": "Product",
    "products": "Product",
    "vendors": "Supplier",
    "suppliers": "Supplier",
    "customers": "Customer",
}

_FIELD_URL_KEYS = (
    "external_url",
    "original_url",
    "web_url",
    "web_link",
    "webUrl",
    "webLink",
    "row.original_url",
    "row.web_url",
    "row.web_link",
    "row.webUrl",
    "row.webLink",
)

_NUMBER_FIELD_KEYS = (
    "number",
    "no",
    "po_number",
    "so_number",
    "invoice_number",
    "document_number",
    "code",
    "vendor_code",
    "customer_code",
    "item_no",
    "sku",
    "row.number",
    "row.no",
    "row.document_number",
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


def label_for_external_url(url: str, handle: str = "") -> str:
    """Human action label for a verified external source URL."""
    host = (urlsplit(url).hostname or "").lower()
    if handle.startswith("calendar-event://"):
        return "Open in Outlook Calendar"
    if handle.startswith("graph-mail://") or "outlook.office" in host or "outlook.live" in host:
        return "Open in Outlook"
    if handle.startswith(("teams-chat://", "teams-channel://")) or "teams.microsoft.com" in host:
        return "Open in Teams"
    if handle.startswith("sharepoint://") or host.endswith(".sharepoint.com"):
        if "-my.sharepoint.com" in host:
            return "Open in OneDrive"
        return "Open in SharePoint"
    if handle.startswith("bc://") or "businesscentral.dynamics.com" in host:
        return "Open in Business Central"
    return "Open original"


def _url_from_fields(fields: Optional[Mapping[str, Any]], handle: str) -> tuple[Optional[str], Optional[str]]:
    if not isinstance(fields, Mapping):
        return None, None
    for key in _FIELD_URL_KEYS:
        url = _safe_https(fields.get(key))
        if url:
            return url, label_for_external_url(url, handle)
    return None, None


def _number_from_fields(fields: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not isinstance(fields, Mapping):
        return None
    for key in _NUMBER_FIELD_KEYS:
        val = fields.get(key)
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val).strip()
    return None


def _open_ro(path: Path) -> Optional[sqlite3.Connection]:
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
        conn.execute("PRAGMA query_only = ON")
        return conn
    except sqlite3.Error:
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


def _mail_url(conn: sqlite3.Connection, handle: str) -> Optional[str]:
    base, path_no_ver = _split_version(handle, "graph-mail://")
    row = conn.execute(
        "SELECT json_extract(record, '$.original_url') FROM messages "
        "WHERE l1_handle = ? LIMIT 1",
        (base,),
    ).fetchone()
    if row and row[0]:
        return _safe_https(row[0])
    if "/" not in path_no_ver:
        return None
    mailbox_raw, msg_raw = path_no_ver.split("/", 1)
    mailbox = unquote(mailbox_raw)
    msg_id = unquote(msg_raw)
    row = conn.execute(
        "SELECT json_extract(record, '$.original_url') FROM messages "
        "WHERE mailbox_id = ? AND message_id = ? "
        "ORDER BY (superseded_at IS NOT NULL) ASC, version_id DESC LIMIT 1",
        (mailbox, msg_id),
    ).fetchone()
    if row and row[0]:
        return _safe_https(row[0])
    return None


def _sharepoint_url(conn: sqlite3.Connection, handle: str) -> Optional[str]:
    base, path_no_ver = _split_version(handle, "sharepoint://")
    row = conn.execute(
        "SELECT json_extract(record, '$.original_url') FROM items "
        "WHERE l1_handle = ? LIMIT 1",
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
        "SELECT json_extract(record, '$.original_url') FROM items "
        "WHERE drive_id = ? AND item_id = ? "
        "ORDER BY (superseded_at IS NOT NULL) ASC, version_id DESC LIMIT 1",
        (drive_id, item_id),
    ).fetchone()
    if row and row[0]:
        return _safe_https(row[0])
    return None


def _teams_path_variants(handle: str, scheme: str) -> tuple[str, str]:
    _, raw_path = _split_version(handle, scheme)
    if "/" not in raw_path:
        return raw_path, raw_path
    head, _, msg_id = raw_path.rpartition("/")
    norm_segs: list[str] = []
    for seg in head.split("/"):
        decoded = seg
        for _ in range(2):
            nxt = unquote(decoded)
            if nxt == decoded:
                break
            decoded = nxt
        norm_segs.append(quote(decoded, safe=""))
    canon = "/".join(norm_segs) + "/" + msg_id
    return canon, raw_path


def _teams_url(conn: sqlite3.Connection, handle: str) -> Optional[str]:
    if handle.startswith("teams-chat://"):
        kind, scheme = "teams_chat", "teams-chat://"
    else:
        kind, scheme = "teams_channel", "teams-channel://"
    canon, raw = _teams_path_variants(handle, scheme)
    row = conn.execute(
        "SELECT json_extract(payload, '$.row.original_url') FROM versions "
        "WHERE kind = ? AND path IN (?, ?) "
        "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
        (kind, canon, raw),
    ).fetchone()
    if row and row[0]:
        return _safe_https(row[0])
    return None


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
    row = conn.execute(
        f"SELECT json_extract(payload, '$.row.web_link') FROM versions "
        f"WHERE kind = 'calendar_event' AND path IN ({placeholders}) "
        "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1",
        candidates,
    ).fetchone()
    if row and row[0]:
        return _safe_https(row[0])
    return None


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
    rtype = record_type
    if not rtype:
        parts = handle[len("bc://"):].split("/")
        if len(parts) >= 3:
            entity = unquote(parts[2]).split("@", 1)[0].strip().lower()
            rtype = _BC_ENTITY_TO_TYPE.get(entity)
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


def resolve_external_links_batch(
    items: Sequence[Mapping[str, Any]],
    *,
    state_dir: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> dict[str, tuple[str, str]]:
    """Resolve ``{handle: (external_url, external_label)}`` for a batch of handles
    already returned to this reader. Opens each needed capture SQLite store at most once."""
    resolved: dict[str, tuple[str, str]] = {}
    mail_handles: list[str] = []
    sp_handles: list[str] = []
    teams_handles: list[str] = []
    cal_handles: list[str] = []
    bc_items: list[tuple[str, Optional[str], Optional[str]]] = []

    for item in items:
        handle = str(item.get("handle") or "").strip()
        if not handle or handle in resolved:
            continue
        direct_url, direct_label = _url_from_fields(item.get("fields"), handle)
        if direct_url and direct_label:
            resolved[handle] = (direct_url, direct_label)
            continue
        if handle.startswith("https://"):
            url = _safe_https(handle)
            if url:
                resolved[handle] = (url, label_for_external_url(url, handle))
            continue
        if handle.startswith("graph-mail://"):
            mail_handles.append(handle)
        elif handle.startswith("sharepoint://"):
            sp_handles.append(handle)
        elif handle.startswith(("teams-chat://", "teams-channel://")):
            teams_handles.append(handle)
        elif handle.startswith("calendar-event://"):
            cal_handles.append(handle)
        elif handle.startswith("bc://"):
            num = item.get("number") or _number_from_fields(item.get("fields"))
            bc_items.append((handle, item.get("record_type"), str(num).strip() if num else None))

    if state_dir is not None:
        base = Path(state_dir)
        if mail_handles:
            conn = _open_ro(base / "mail-capture" / "capture.db")
            if conn is not None:
                try:
                    for h in mail_handles:
                        url = _mail_url(conn, h)
                        if url:
                            resolved[h] = (url, label_for_external_url(url, h))
                except sqlite3.Error:
                    pass
                finally:
                    conn.close()
        if sp_handles:
            conn = _open_ro(base / "sharepoint-capture" / "capture.db")
            if conn is not None:
                try:
                    for h in sp_handles:
                        url = _sharepoint_url(conn, h)
                        if url:
                            resolved[h] = (url, label_for_external_url(url, h))
                except sqlite3.Error:
                    pass
                finally:
                    conn.close()
        if teams_handles:
            conn = _open_ro(base / "teams-capture" / "capture.db")
            if conn is not None:
                try:
                    for h in teams_handles:
                        url = _teams_url(conn, h)
                        if url:
                            resolved[h] = (url, label_for_external_url(url, h))
                except sqlite3.Error:
                    pass
                finally:
                    conn.close()
        if cal_handles:
            conn = _open_ro(base / "meetings-capture" / "capture.db")
            if conn is not None:
                try:
                    for h in cal_handles:
                        url = _calendar_url(conn, h)
                        if url:
                            resolved[h] = (url, label_for_external_url(url, h))
                except sqlite3.Error:
                    pass
                finally:
                    conn.close()

    for h, rtype, num in bc_items:
        url = _bc_url(h, record_type=rtype, number=num, environ=environ)
        if url:
            resolved[h] = (url, "Open in Business Central")

    return resolved


def resolve_external_link(
    handle: str,
    *,
    fields: Optional[Mapping[str, Any]] = None,
    record_type: Optional[str] = None,
    number: Optional[str] = None,
    state_dir: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve ``(external_url, external_label)`` for one authorized handle."""
    got = resolve_external_links_batch(
        [{"handle": handle, "fields": fields, "record_type": record_type, "number": number}],
        state_dir=state_dir,
        environ=environ,
    )
    return got.get(handle, (None, None))
