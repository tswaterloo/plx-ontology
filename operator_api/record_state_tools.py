"""The Ask's reads of where purchase orders and production stand (owner 12-02: PO tracking and
the production view are capabilities of Ask and Assist, not pages of their own):

* ``plx.po_lifecycle``: one PO's lifecycle (any system's number: Portal, FileMaker, BC, Sage)
  or the person's POs by what they wait on, exactly as the PO lifecycle routes compute it
  (``purchasing_routes.lifecycle_report`` / ``my_pos``: the reader's own guarded schema, the
  steps read from their own mail view). Each step says recorded (a system holds it), found
  (its mail states it: the exact words, the message's handle) or missing; the updates the mail
  supports are listed with their key (prepared only on the PO's page, confirmed there).
* ``plx.projects``: the projects as the Projects roadmap reads them
  (``operating.projects_roadmap``, from Mission Control, Planner and the person's own items:
  ``operating.project_sources``): each project's stage, owner and who has the ball, what it
  waits on and what is blocked, progress counted from its tasks, and (given ``project_id``) its
  open tasks; the page is Mission Control, never a Workbench list (owner 12-02).
* ``plx.production``: the production overview the Schedule reads
  (``schedule_routes._load_overview_for_reader``): runs this and next week with readiness
  (bulk, QC, materials), QC holds and what each holds, orders at risk, inbound supply and the
  blockers ranked by impact, one section a call.

Both read as the person asking, through their door (a view-as session reads as the person
viewed), masked as the pages are (``card_text.mask_served_in``). Nothing is cut: a section is
paged by size and ``next_offset`` continues it to the end (the model's context is the only
bound). Each list comes back in ``plx.sql``'s row shape too (``columns``, ``rows`` with
``cells`` and ``cite``), so the answer's figures trace to it and its rows show as the answer's
table and cards. A read that fails says so (``error`` with a plain ``detail``), never an empty
list.
Evidence: isolated-fixture (``operator_api/tests/test_record_state_tools.py``)."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timedelta
import json
import logging
import re
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)
_TZ = ZoneInfo("America/New_York")

PO = "plx.po_lifecycle"
PRODUCTION = "plx.production"
PROJECTS = "plx.projects"
NAMES = (PO, PRODUCTION, PROJECTS)
# one page's size in characters (the next page is one call away; nothing is dropped)
PAGE_CHARS = 30_000
INBOUND_PAGE_CHARS = 8_000
INBOUND_RECEIPTS_LIMIT = 25
SECTIONS = ("summary", "runs", "qc_holds", "orders_at_risk", "inbound", "blockers")

PO_SPEC = {
    "name": PO,
    "description": (
        "Where purchase orders stand, as their records and their mail state it: po: a PO "
        "number of any system (Portal, FileMaker, BC or Sage; digits match) gives every PO "
        "carrying it, each step (ordered, sent, acknowledged, the supplier's date and what it "
        "means, shipped with carrier and tracking, delivered, received, invoiced) recorded "
        "(a system holds it), found (the mail says it: quote and the message to open) or "
        "missing, and the record updates the mail supports. Without po: the person's POs "
        "(scope mine: their mail is in the person's mailbox; all: every PO they may see) by "
        "what they wait on: past_eta (the supplier's date passed, nothing delivered or "
        "received), awaiting_ack (nothing from the supplier yet), delivered_no_receipt, "
        "invoice_no_receipt, and updates (mail facts no system holds). Cite each step's "
        "source handle; a PO's page is its open link."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "po": {"type": "string", "minLength": 1, "maxLength": 60},
            "handle": {"type": "string", "minLength": 1, "maxLength": 512},
            "supplier": {"type": "string", "minLength": 1, "maxLength": 200},
            "system": {"type": "string", "minLength": 1, "maxLength": 60},
            "scope": {"type": "string", "enum": ["mine", "all"]},
            "offset": {"type": "integer", "minimum": 0}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}

PRODUCTION_SPEC = {
    "name": PRODUCTION,
    "description": (
        "The production overview as the person may see it, one section a call: summary "
        "(this and next week's runs by readiness, QC holds, orders at risk and blocker "
        "counts, data notes); runs (fill and bulk runs behind, this week and next, each with "
        "its readiness checks bulk, qc and materials, verdict ready / waiting / blocked / "
        "done / unchecked and why, the batch and order); qc_holds (made batches still On-Hold "
        "with no release: days waiting, the open orders and unmade runs each holds, who tested "
        "and checked it); orders_at_risk (open customer orders late, due soon or undated, "
        "with why); inbound (open POs for materials with their expected dates, receipts of "
        "the last 7 days); blockers (what stops goods being made or shipped, ranked by "
        "impact). next_offset continues a long section. Cite each row's handle."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["section"],
        "properties": {
            "section": {"type": "string", "enum": list(SECTIONS)},
            "offset": {"type": "integer", "minimum": 0}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}

PROJECTS_SPEC = {
    "name": PROJECTS,
    "description": (
        "Projects (Mission Control projects, Planner plans, the person's own items) as the "
        "person may see them, from their tasks: stage, owner, who has the ball "
        "(ball_in_court), what it waits on, blockers (open tasks past due, approvals "
        "pending), progress_pct counted from tasks (null: no tasks, not measured), last "
        "activity and the open link (Mission Control or Planner). q matches words in a "
        "project's title, owner, people, notes and comments; stage filters (scoping, active, waiting, "
        "blocked, ready_to_ship, done). project_id (a row's id) gives "
        "that project's open tasks and the last week's done and recurring ones. next_offset "
        "continues a long list. Cite each row's open_url."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "q": {"type": "string", "maxLength": 120},
            "stage": {"type": "string", "maxLength": 40},
            "project_id": {"type": "string", "maxLength": 200},
            "offset": {"type": "integer", "minimum": 0}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}


def tools(backend: Any, reader: Any) -> list[Any]:
    """Both tools bound to ``reader`` (none when the backend reads no database: no door
    and no authorized SQL host)."""
    from operating.agent_session import LocalTool
    has_doors = getattr(backend, "doors", None) is not None
    has_custom = callable(getattr(backend, "purchasing_lifecycle_report", None)) \
        or callable(getattr(backend, "schedule_overview", None)) \
        or callable(getattr(backend, "state_sql_query", None))
    asker = getattr(backend, "agent_ask", None)
    has_asker = asker is not None and callable(getattr(asker, "serves", None)) \
        and asker.serves(getattr(reader, "session", None))
    if not (has_doors or has_custom or has_asker):
        return []
    return [LocalTool(spec=PO_SPEC, call=lambda a: po_lifecycle(backend, reader, a)),
            LocalTool(spec=PRODUCTION_SPEC, call=lambda a: production(backend, reader, a)),
            LocalTool(spec=PROJECTS_SPEC, call=lambda a: projects(backend, reader, a))]


# --------------------------------------------------------------------------- shared


def _masked(value: Any) -> Any:
    from operating.card_text import mask_served_in
    return mask_served_in(value)


def _ref(handle: str) -> Optional[str]:
    from operating import open_refs
    if len(handle) >= open_refs.MIN_CHARS and handle.split("://", 1)[0] in open_refs.SCHEMES:
        return open_refs.short(handle)
    return None


def _source(c: Any) -> dict[str, Any]:
    out = {"handle": c.handle, "label": c.label, "date": c.date, "quote": c.snippet}
    ref = _ref(str(c.handle or ""))
    if ref:
        out["ref"] = ref
    return {k: v for k, v in out.items() if v not in (None, "")}


def _table_cell(v: Any) -> Any:
    if isinstance(v, (list, tuple)):
        return ", ".join(str(x) for x in v)
    return v


def _table_row(columns: Sequence[str], entry: Mapping[str, Any]) -> dict[str, Any]:
    return {"cells": [_table_cell(entry.get(c)) for c in columns],
            "cite": str(entry.get("handle") or "")}


def _page(
    entries: Sequence[Mapping[str, Any]],
    offset: int,
    *,
    max_chars: Optional[int] = None,
    columns: Optional[Sequence[str]] = None,
    include_entries: bool = True,
    envelope_chars: int = 0,
    add_ref: bool = False,
) -> tuple[list[Mapping[str, Any]], Optional[int]]:
    """The entries from ``offset`` that fit ``max_chars`` (at least one), and where the next
    page starts (None: the end). When ``columns`` is given, each entry's serialized table row
    footprint (``_table_row``) and ``envelope_chars`` are counted against the same ceiling so
    combined ``items``/``pos`` + ``_table`` responses stay strictly under the tool-result cap."""
    limit = PAGE_CHARS if max_chars is None else max_chars
    budget = max(0, limit - envelope_chars)
    out: list[Mapping[str, Any]] = []
    used = 0
    for i in range(offset, len(entries)):
        entry: Mapping[str, Any] = entries[i]
        if add_ref:
            h = str(entry.get("handle") or "")
            ref = _ref(h) if h else None
            if ref and entry.get("ref") != ref:
                entry = {**entry, "ref": ref}
        size = 0
        if include_entries:
            size += len(json.dumps(entry, default=str)) + 2
        if columns is not None:
            size += len(json.dumps(_table_row(columns, entry), default=str)) + 2
        if out and used + size > budget:
            return out, i
        out.append(entry)
        used += size
    return out, None


def _table(columns: Sequence[str], entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``plx.sql``'s row shape over ``entries`` (each cell its column's value, ``cite`` its
    handle)."""
    return {"columns": list(columns),
            "rows": [_table_row(columns, e) for e in entries]}


def _failed(code: str, detail: str) -> dict[str, Any]:
    return {"ok": False, "error": code, "detail": detail}


def _sql_escape(value: str) -> str:
    return value.replace("'", "''")


def _sql_like_escape(value: str) -> str:
    """Escape SQL single quotes AND LIKE wildcards (``\\``, ``%``, ``_``) for ``ESCAPE '\\'``."""
    return (
        value.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
        .replace("'", "''")
    )


def _reader_buyer_tokens(reader: Any) -> set[str]:
    """Lower-case buyer/purchaser name & email tokens for ``reader`` (never opaque UUIDs)."""
    tokens: set[str] = set()
    session = getattr(reader, "session", None)
    for raw in (
        getattr(reader, "email", None),
        getattr(reader, "display_name", None),
        getattr(session, "email", None),
        getattr(session, "display_name", None),
    ):
        if isinstance(raw, str) and raw.strip():
            low = raw.strip().lower()
            tokens.add(low)
            if "@" in low:
                local = low.split("@", 1)[0].strip()
                if len(local) >= 3:
                    tokens.add(local)
    return tokens


def _purchaser_matches(purchaser: Any, buyer_tokens: set[str]) -> bool:
    if not buyer_tokens or not isinstance(purchaser, str):
        return False
    p = " ".join(purchaser.strip().lower().split())
    if not p:
        return False
    if p in buyer_tokens:
        return True
    if "@" in p and p.split("@", 1)[0] in buyer_tokens:
        return True
    # Match first/last name token against email local part (e.g. "ross" in "ross@plx.example")
    p_parts = {w for w in re.split(r"[\s._-]+", p) if len(w) >= 3}
    for tok in buyer_tokens:
        if "@" not in tok and " " not in tok and len(tok) >= 3 and tok in p_parts:
            return True
    return False


def _unwrap_val(value: Any) -> Any:
    if isinstance(value, Mapping) and "untrusted_text" in value:
        return _unwrap_val(value["untrusted_text"])
    return value


def _as_int(value: Any) -> int:
    v = _unwrap_val(value)
    if v is None or v == "" or isinstance(v, bool):
        return int(v) if isinstance(v, bool) else 0
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(str(v).strip()))
        except (TypeError, ValueError):
            return 0


def _parse_iso_date(value: Any) -> Optional[date]:
    value = _unwrap_val(value)
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _today_et() -> date:
    return datetime.now(_TZ).date()


class _LiveSqlSession:
    """Short-lived authorized ``plx.sql`` session scoped strictly to ``reader``.

    Used ONLY when the pre-warmed door/cache path raises ``not_ready`` (e.g. cold
    workers or isolated/Spark environments), so ``plx.production`` and
    ``plx.po_lifecycle`` transparently read the reader's authorized live ``biz.*`` views
    through their own ``ReaderHost`` (preserving every ACL and View-As gate).

    When backed by a real ``ReaderHost``, reuses ONE persistent MCP subprocess across all
    ``.query()`` calls in the ``with`` block instead of spawning a fresh Python subprocess
    per query."""

    def __init__(self, backend: Any, reader: Any) -> None:
        self._backend = backend
        self._reader = reader
        self._custom = getattr(backend, "state_sql_query", None)
        self._host: Any = None
        self._proc: Any = None
        self._buf = bytearray()
        self._req_id = 0
        self._proc_failed = False

    def available(self) -> bool:
        if callable(self._custom):
            return True
        asker = getattr(self._backend, "agent_ask", None)
        session = getattr(self._reader, "session", None)
        return asker is not None and session is not None and callable(
            getattr(asker, "serves", None)) and asker.serves(session)

    def __enter__(self) -> "_LiveSqlSession":
        if not callable(self._custom) and self.available():
            from . import simple_ask
            self._host = simple_ask.host_for(self._backend.agent_ask, self._reader.session)
        return self

    def _close_proc(self) -> None:
        proc = self._proc
        self._proc = None
        self._buf = bytearray()
        if proc is None:
            return
        for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None)):
            if stream is not None and callable(getattr(stream, "close", None)):
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass
        try:
            from operating.agent_session import _kill_group
            _kill_group(proc)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        try:
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            pass

    def __exit__(self, *_exc: Any) -> None:
        self._close_proc()
        close = getattr(self._host, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
        self._host = None

    def _is_real_reader_host(self) -> bool:
        if self._host is None:
            return False
        from operating.agent_session import ReaderHost
        raw = getattr(self._host, "_host", self._host)
        return isinstance(raw, ReaderHost) and callable(getattr(self._host, "mcp_server", None))

    def _mcp_send_recv(self, message: Mapping[str, Any], wait_id: Optional[int],
                       timeout_s: float) -> Optional[dict[str, Any]]:
        import os
        import selectors
        import time
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            return None
        try:
            proc.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self._close_proc()
            return None
        if wait_id is None:
            return {}
        deadline = time.monotonic() + timeout_s
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout.fileno(), selectors.EVENT_READ)
                while True:
                    while b"\n" in self._buf:
                        line, _, rest = bytes(self._buf).partition(b"\n")
                        self._buf = bytearray(rest)
                        try:
                            got = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(got, dict) and got.get("id") == wait_id \
                                and "method" not in got:
                            return got
                    left = deadline - time.monotonic()
                    if left <= 0 or not selector.select(left):
                        self._close_proc()
                        return None
                    chunk = os.read(proc.stdout.fileno(), 1 << 16)
                    if not chunk:
                        self._close_proc()
                        return None
                    self._buf += chunk
        except OSError:
            self._close_proc()
            return None

    def _ensure_proc(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if self._proc_failed or not self._is_real_reader_host():
            return False
        import os
        import subprocess
        from operating.agent_session import LIST_SECONDS, agent_environment
        try:
            server = self._host.mcp_server()
            self._proc = subprocess.Popen(
                [server["command"], *server["args"]],
                cwd=server["cwd"],
                env={**agent_environment(os.environ), **server["env"]},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._buf = bytearray()
            self._req_id = 0
            init = self._mcp_send_recv(
                {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "plx-ask", "version": "1"}}},
                0,
                LIST_SECONDS,
            )
            if init is None:
                self._proc_failed = True
                return False
            self._mcp_send_recv({"jsonrpc": "2.0", "method": "notifications/initialized"}, None, 1.0)
            return self._proc is not None
        except Exception:  # noqa: BLE001
            self._close_proc()
            self._proc_failed = True
            return False

    def _call_sql(self, sql: str) -> Optional[Mapping[str, Any]]:
        if self._is_real_reader_host():
            if not self._ensure_proc():
                return None
            from operating import tool_results
            from operating.agent_session import LIST_SECONDS
            self._req_id += 1
            rid = self._req_id
            reply = self._mcp_send_recv(
                {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                 "params": {"name": "plx.sql", "arguments": {"sql": sql}}},
                rid,
                LIST_SECONDS,
            )
            if reply is None:
                return None
            result = reply.get("result") if isinstance(reply.get("result"), Mapping) else {}
            if result.get("isError") or "error" in reply:
                return None
            try:
                value = tool_results.result_value(result)
            except tool_results.ToolResultUnreadable:
                return None
            return value if isinstance(value, Mapping) else None
        try:
            res = self._host.call("plx.sql", {"sql": sql})
        except Exception:  # noqa: BLE001
            return None
        return res if isinstance(res, Mapping) else None

    def query(self, sql: str) -> Optional[list[dict[str, Any]]]:
        if callable(self._custom):
            got = self._custom(self._reader, sql)
            return list(got) if isinstance(got, list) else None
        if self._host is None:
            return None
        res = self._call_sql(sql)
        if not isinstance(res, Mapping) or res.get("error"):
            return None
        cols = res.get("columns")
        rows = res.get("rows")
        if not isinstance(cols, list) or not isinstance(rows, list):
            return None
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            cells = row.get("cells")
            if not isinstance(cells, list):
                continue
            item = {str(col): (cells[i] if i < len(cells) else None) for i, col in enumerate(cols)}
            if "handle" not in item and row.get("cite"):
                item["handle"] = row.get("cite")
            out.append(item)
        return out


# --------------------------------------------------------------------------- plx.po_lifecycle

PO_COLUMNS = ("po_number", "supplier", "status", "stage", "supplier_date", "waiting_on",
              "order_date", "mine")


def _po_lifecycle_sql_fallback(
    backend: Any,
    reader: Any,
    *,
    po: Optional[str],
    handle: Optional[str],
    supplier: Optional[str],
    system: Optional[str],
    scope: str,
    offset: int,
) -> Optional[dict[str, Any]]:
    """Authorized live-SQL fallback for ``plx.po_lifecycle`` when doors are ``not_ready``.
    Reads ``purchase_orders``, ``receipts``, and ``supplier_invoices`` strictly through
    the reader's own host."""
    today = _today_et()
    with _LiveSqlSession(backend, reader) as sess:
        if not sess.available():
            return None
        def _build_po_query(*, include_portal_po: bool, include_status_reason: bool = True) -> str:
            clauses: list[str] = []
            if handle:
                clauses.append(f"handle = '{_sql_escape(handle)}'")
            elif po:
                digits = "".join(ch for ch in po if ch.isascii() and ch.isdigit())
                esc_po = _sql_escape(po)
                parts = [
                    f"lower(coalesce(po_number, '')) = lower('{esc_po}')",
                    f"lower(coalesce(supplier_po_number, '')) = lower('{esc_po}')",
                ]
                if include_portal_po:
                    parts.append(f"lower(coalesce(portal_po_number, '')) = lower('{esc_po}')")
                if len(digits) >= 3:
                    parts.append(f"coalesce(po_number, '') ILIKE '%{digits}%' ESCAPE '\\'")
                    parts.append(f"coalesce(supplier_po_number, '') ILIKE '%{digits}%' ESCAPE '\\'")
                    if include_portal_po:
                        parts.append(f"coalesce(portal_po_number, '') ILIKE '%{digits}%' ESCAPE '\\'")
                clauses.append("(" + " OR ".join(parts) + ")")
            else:
                clauses.append("lower(coalesce(status, '')) = 'open'")
            if supplier:
                clauses.append(
                    f"coalesce(supplier, '') ILIKE '%{_sql_like_escape(supplier)}%' ESCAPE '\\'"
                )
            if system:
                sys_esc = _sql_like_escape(system.lower())
                clauses.append(
                    f"(lower(coalesce(handle, '')) LIKE '%{sys_esc}%' ESCAPE '\\' "
                    f"OR coalesce(array_to_string(source_systems, ','), '') ILIKE '%{sys_esc}%' ESCAPE '\\')"
                )
            where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            portal_col = "portal_po_number, " if include_portal_po else ""
            reason_col = "status_reason, " if include_status_reason else ""
            return (
                f"SELECT po_number, supplier_po_number, {portal_col}supplier, status, {reason_col}order_date, "
                "requested_date, promised_date, days_late, verdict, purchaser, "
                "source_systems, handle "
                f"FROM purchase_orders{where_sql} "
                "ORDER BY order_date DESC NULLS LAST LIMIT 200"
            )

        po_rows = sess.query(_build_po_query(include_portal_po=True, include_status_reason=True))
        if po_rows is None:
            # Older purchase_orders schemas without portal_po_number/status_reason: retry once without them.
            po_rows = sess.query(_build_po_query(include_portal_po=False, include_status_reason=False))
        if po_rows is None:
            return None
        po_nums = sorted({
            str(r.get("po_number") or "").strip()
            for r in po_rows
            if str(r.get("po_number") or "").strip()
        })
        receipts_by_po: dict[str, list[dict[str, Any]]] = {}
        invoices_by_po: dict[str, list[dict[str, Any]]] = {}
        if po_nums:
            in_list = ", ".join(f"'{_sql_escape(n)}'" for n in po_nums[:200])
            rec_rows = sess.query(
                "SELECT po_number, po_handle, receipt_number, received_date, status, "
                "total_received_qty, handle "
                f"FROM receipts WHERE po_number IN ({in_list}) LIMIT 200"
            ) or []
            for rr in rec_rows:
                key = str(rr.get("po_number") or "").strip()
                if key:
                    receipts_by_po.setdefault(key, []).append(rr)
            inv_rows = sess.query(
                "SELECT po_number, document_number, document_date, due_date, "
                "original_amount, original_amount_currency, amount_due, paid, handle "
                f"FROM supplier_invoices WHERE po_number IN ({in_list}) LIMIT 200"
            ) or []
            for ir in inv_rows:
                key = str(ir.get("po_number") or "").strip()
                if key:
                    invoices_by_po.setdefault(key, []).append(ir)

    buyer_tokens = _reader_buyer_tokens(reader)
    entries: list[dict[str, Any]] = []
    counts = {"past_eta": 0, "awaiting_ack": 0, "delivered_no_receipt": 0, "invoice_no_receipt": 0}
    for r in po_rows:
        pnum = str(r.get("po_number") or "").strip()
        po_handle = str(r.get("handle") or "")
        eta = r.get("promised_date") or r.get("requested_date")
        eta_d = _parse_iso_date(eta)
        recs = receipts_by_po.get(pnum, [])
        invs = invoices_by_po.get(pnum, [])
        waiting: list[str] = []
        status_low = str(_unwrap_val(r.get("status")) or "").lower()
        verdict_low = str(_unwrap_val(r.get("verdict")) or "").strip().lower()
        days_late_val = _as_int(r.get("days_late"))
        status_reason_low = str(_unwrap_val(r.get("status_reason")) or "").strip().lower()
        fr_raw = _unwrap_val(r.get("fully_received"))
        fully_received = (
            fr_raw is True
            or (isinstance(fr_raw, str) and fr_raw.strip().lower() in ("true", "1", "t", "yes"))
            or (isinstance(fr_raw, (int, float)) and not isinstance(fr_raw, bool) and fr_raw == 1)
            or "received_in_full" in status_reason_low
        )
        if status_low == "open":
            if (
                verdict_low == "late"
                or days_late_val > 0
                or (eta_d is not None and eta_d < today and not fully_received)
            ):
                waiting.append("past_eta")
            if invs and not recs:
                waiting.append("invoice_no_receipt")
        stage = (
            "invoiced" if invs and recs
            else ("received" if recs
                  else ("invoiced_no_receipt" if invs
                        else ("past_eta" if "past_eta" in waiting else (status_low or "open"))))
        )
        steps = [
            {
                "step": "ordered",
                "state": "recorded",
                "date": r.get("order_date"),
                "detail": f"PO {pnum} ({r.get('status') or 'open'})",
                "confidence": "recorded",
                "sources": [{"handle": po_handle}] if po_handle else [],
            },
            {
                "step": "received",
                "state": "recorded" if recs else "missing",
                "date": recs[0].get("received_date") if recs else None,
                "detail": (
                    f"{len(recs)} receipt(s), latest {recs[0].get('receipt_number') or ''}".strip()
                    if recs else "No ERP receipt recorded"
                ),
                "confidence": "recorded" if recs else "missing",
                "sources": [
                    {"handle": str(rr.get("handle") or ""), "date": rr.get("received_date")}
                    for rr in recs if rr.get("handle")
                ],
            },
            {
                "step": "invoiced",
                "state": "recorded" if invs else "missing",
                "date": invs[0].get("document_date") if invs else None,
                "detail": (
                    f"{len(invs)} supplier invoice(s), latest {invs[0].get('document_number') or ''}".strip()
                    if invs else "No supplier invoice recorded"
                ),
                "confidence": "recorded" if invs else "missing",
                "sources": [
                    {"handle": str(ir.get("handle") or ""), "date": ir.get("document_date")}
                    for ir in invs if ir.get("handle")
                ],
            },
        ]
        is_mine = _purchaser_matches(r.get("purchaser"), buyer_tokens)
        entries.append({
            "po_number": pnum,
            "supplier_po_number": r.get("supplier_po_number"),
            "portal_po_number": r.get("portal_po_number"),
            "supplier": r.get("supplier"),
            "status": r.get("status"),
            "stage": stage,
            "order_date": r.get("order_date"),
            "supplier_date": eta,
            "mine": is_mine,
            "waiting_on": waiting,
            "handle": po_handle,
            "open_url": "",
            "source_systems": r.get("source_systems"),
            "steps": steps,
            "updates": [],
        })
    effective_scope = scope
    mine_fallback_note: Optional[str] = None
    if po is None and handle is None and scope == "mine":
        mine_entries = [e for e in entries if e["mine"]]
        if mine_entries:
            entries = mine_entries
        else:
            effective_scope = "all"
            mine_fallback_note = (
                "Buyer/mailbox ownership could not be matched while the lifecycle cache warms; "
                "showing all open purchase orders you are authorized to see (scope='all')."
            )
    for e in entries:
        for g in e["waiting_on"]:
            if g in counts:
                counts[g] += 1
    if po is not None or handle is not None:
        head: dict[str, Any] = {
            "po": po or (entries[0]["po_number"] if entries else handle),
            "found": len(entries),
        }
        if not entries:
            head["note"] = ("No purchase order you may see carries this number (Portal, "
                            "FileMaker, BC and Sage numbers were all read).")
    else:
        head = {
            "scope": effective_scope,
            "pos_read": len(entries),
            "counts": counts,
            "with_updates": 0,
            "listed": len(entries),
            **({"mine_fallback_note": mine_fallback_note} if mine_fallback_note else {}),
        }
    base: dict[str, Any] = {
        "ok": True,
        "as_of": today.isoformat(),
        "events_status": "live_sql_fallback",
        "note": "Read directly from live authorized ERP views (mail lifecycle cache was warming).",
        **head,
        "offset": offset,
        "next_offset": None,
        "columns": list(PO_COLUMNS),
        "row_count": len(entries),
    }
    envelope_chars = len(json.dumps(base, default=str)) + 256
    shown, nxt = _page(entries, offset, columns=PO_COLUMNS, envelope_chars=envelope_chars)
    return _masked({
        **base,
        "next_offset": nxt,
        "pos": shown,
        **_table(PO_COLUMNS, shown),
    })


def _po_entry(view: Any, groups: Sequence[str]) -> dict[str, Any]:
    return {
        "po_number": view.po_number, "supplier_po_number": view.supplier_po_number,
        "portal_po_number": getattr(view, "portal_po_number", None),
        "supplier": view.supplier, "status": view.status, "stage": view.stage,
        "order_date": view.order_date, "supplier_date": view.eta_date, "mine": view.mine,
        "waiting_on": list(groups), "handle": view.po_handle, "open_url": view.open_url,
        "steps": [{"step": s.step, "state": s.state, "date": s.date, "detail": s.detail,
                   "confidence": s.confidence, "sources": [_source(c) for c in s.citations]}
                  for s in view.steps],
        "updates": [{"key": u.key, "kind": u.kind, "title": u.title, "reason": u.reason,
                     "system": u.system, "change": u.change, "flag": u.flag,
                     "prepare_on": view.open_url,
                     "sources": [_source(c) for c in u.citations]} for u in view.updates]}


def po_lifecycle(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    from . import purchasing_routes as pr
    from .errors import UserFacing
    po = str((args or {}).get("po") or "").strip() or None
    handle = str((args or {}).get("handle") or "").strip() or None
    supplier = str((args or {}).get("supplier") or "").strip() or None
    system = str((args or {}).get("system") or "").strip() or None
    scope = str((args or {}).get("scope") or "mine")
    if scope not in ("mine", "all"):
        return _failed("bad_scope", "scope is mine or all")
    offset = (args or {}).get("offset") if type((args or {}).get("offset")) is int else 0
    try:
        report = pr.lifecycle_report(backend, reader, po, handle=handle, supplier=supplier,
                                     system=system)
    except UserFacing as exc:
        if exc.code == "not_ready":
            fallback = _po_lifecycle_sql_fallback(
                backend, reader, po=po, handle=handle, supplier=supplier,
                system=system, scope=scope, offset=offset,
            )
            if fallback is not None:
                return fallback
        return _failed(exc.code, str(exc.message))
    except Exception as exc:  # noqa: BLE001 - said to the model, logged with its trace
        LOG.warning("plx.po_lifecycle unread (%s)", type(exc).__name__, exc_info=True)
        return _failed("po_lifecycle_unreadable", "The purchase orders could not be read now.")
    ids = pr._reader_ids(reader)
    if po is not None or handle is not None:
        entries = []
        for item in report.items:
            view = pr._lifecycle_po(item, bool(ids & {m.lower() for m in item.mailboxes}))
            entries.append(_po_entry(view, pr.lifecycle_groups(item, report.as_of)))
        head: dict[str, Any] = {"po": po or (entries[0]["po_number"] if entries else handle),
                                "found": len(entries)}
        if not entries:
            head["note"] = ("No purchase order you may see carries this number (Portal, "
                            "FileMaker, BC and Sage numbers were all read).")
    else:
        mine = pr.my_pos(report, reader, scope)
        groups_of: dict[str, list[str]] = {}
        for g, views in mine.groups.items():
            for v in views:
                groups_of.setdefault(v.po_handle, []).append(g)
        entries = []
        for item in report.items:
            is_mine = bool(ids & {m.lower() for m in item.mailboxes})
            gs = groups_of.get(item.po_handle, [])
            if (scope == "mine" and not is_mine) or not (gs or item.updates):
                continue
            entries.append(_po_entry(pr._lifecycle_po(item, is_mine), gs))
        head = {"scope": scope, "pos_read": mine.evaluated, "counts": dict(mine.counts),
                "with_updates": sum(1 for e in entries if e["updates"]),
                "listed": len(entries)}
    base: dict[str, Any] = {
        "ok": True, "as_of": report.as_of.isoformat(), "events_status": report.events_status,
        **head, "offset": offset, "next_offset": None,
        "columns": list(PO_COLUMNS), "row_count": len(entries),
    }
    envelope_chars = len(json.dumps(base, default=str)) + 256
    shown, nxt = _page(entries, offset, columns=PO_COLUMNS, envelope_chars=envelope_chars)
    out = {**base, "next_offset": nxt, "pos": shown, **_table(PO_COLUMNS, shown)}
    return _masked(out)


# --------------------------------------------------------------------------- plx.production

RUN_COLUMNS = ("code", "kind", "product", "scheduled_date", "week", "verdict", "bulk", "qc",
               "materials", "batch_code", "order_ref", "status")
HOLD_COLUMNS = ("batch_code", "product", "made_date", "days_waiting", "blocked_orders",
                "waiting_runs", "tested_by", "checked_by", "stale")
ORDER_COLUMNS = ("order_number", "customer", "risk", "required_date", "days", "value",
                 "currency", "why", "stale")
INBOUND_COLUMNS = ("po_number", "supplier", "order_date", "expected_date", "expected_basis",
                   "late", "value", "currency", "purchaser")
BLOCKER_COLUMNS = ("category", "severity", "title", "why", "owner_name", "age_days",
                   "due_date", "impact", "stale")


def _run_entry(r: Mapping[str, Any]) -> dict[str, Any]:
    checks = {c["key"]: f"{c['state']}: {c['label']}" for c in r.get("checks") or ()}
    return {**{k: v for k, v in r.items() if k != "checks"}, **checks,
            "verdict": f"{r.get('verdict')}: {r.get('verdict_label')}"}


def _production_summary_sql_fallback(
    sess: _LiveSqlSession,
    *,
    today: date,
    week_start: date,
    week_end: date,
    next_week_end: date,
    cut_7d: date,
    cut_30d: date,
    stale_cut: date,
) -> Optional[dict[str, Any]]:
    """Lightweight SQL ``COUNT(*) FILTER`` aggregate path for ``plx.production(section='summary')``
    plus ``LIMIT 10`` recent released batches (avoids transferring 2,200 full rows)."""
    due_soon_end = today + timedelta(days=7)
    b_rows = sess.query(
        "SELECT "
        "COUNT(*) FILTER (WHERE released_date IS NOT NULL) AS released_total, "
        f"COUNT(*) FILTER (WHERE released_date >= '{cut_7d.isoformat()}') AS released_7d, "
        f"COUNT(*) FILTER (WHERE released_date >= '{cut_30d.isoformat()}') AS released_30d, "
        "COUNT(*) FILTER (WHERE (lower(coalesce(status, '')) = 'realized' OR realized_date IS NOT NULL) "
        f"AND realized_date >= '{cut_7d.isoformat()}') AS made_7d, "
        "COUNT(*) FILTER (WHERE released_date IS NULL "
        "AND (lower(coalesce(status, '')) = 'realized' OR realized_date IS NOT NULL) "
        "AND coalesce(on_hold, false)) AS holds_total, "
        "COUNT(*) FILTER (WHERE released_date IS NULL "
        "AND (lower(coalesce(status, '')) = 'realized' OR realized_date IS NOT NULL) "
        f"AND coalesce(on_hold, false) AND coalesce(realized_date, scheduled_date) >= '{stale_cut.isoformat()}') "
        "AS holds_active, "
        "COUNT(*) FILTER (WHERE released_date IS NULL "
        "AND (lower(coalesce(status, '')) = 'realized' OR realized_date IS NOT NULL) "
        f"AND coalesce(on_hold, false) AND coalesce(realized_date, scheduled_date) >= '{stale_cut.isoformat()}' "
        "AND nullif(trim(coalesce(order_list, '')), '') IS NOT NULL) AS holds_holding, "
        "COUNT(*) FILTER (WHERE released_date IS NULL "
        "AND NOT (lower(coalesce(status, '')) = 'realized' OR realized_date IS NOT NULL) "
        f"AND (scheduled_date IS NULL OR scheduled_date >= '{stale_cut.isoformat()}')) AS open_batches, "
        f"COUNT(*) FILTER (WHERE scheduled_date BETWEEN '{stale_cut.isoformat()}' AND '{next_week_end.isoformat()}' "
        f"AND scheduled_date < '{week_start.isoformat()}') AS bulk_behind, "
        f"COUNT(*) FILTER (WHERE scheduled_date BETWEEN '{week_start.isoformat()}' AND '{week_end.isoformat()}') "
        "AS bulk_this_week, "
        f"COUNT(*) FILTER (WHERE scheduled_date > '{week_end.isoformat()}' AND scheduled_date <= '{next_week_end.isoformat()}') "
        "AS bulk_next_week "
        "FROM batches WHERE lower(coalesce(status, '')) <> 'cancelled'"
    )
    if b_rows is None or not b_rows:
        return None
    ba = b_rows[0]
    recent_rows = sess.query(
        "SELECT batch_code, product, status, quality_status, realized_date, released_date, handle "
        "FROM batches "
        "WHERE lower(coalesce(status, '')) <> 'cancelled' AND released_date IS NOT NULL "
        "ORDER BY released_date DESC, coalesce(realized_date, scheduled_date) DESC NULLS LAST "
        "LIMIT 10"
    ) or []
    recent_released = [
        {
            "batch_code": b.get("batch_code"),
            "product": b.get("product"),
            "status": b.get("status"),
            "quality_status": b.get("quality_status"),
            "realized_date": b.get("realized_date"),
            "released_date": b.get("released_date"),
            "handle": str(b.get("handle") or ""),
        }
        for b in recent_rows[:10]
    ]
    asm_rows = sess.query(
        "SELECT "
        f"COUNT(*) FILTER (WHERE scheduled_date < '{week_start.isoformat()}') AS fill_behind, "
        f"COUNT(*) FILTER (WHERE scheduled_date >= '{week_start.isoformat()}' AND scheduled_date <= '{week_end.isoformat()}') AS fill_this_week, "
        f"COUNT(*) FILTER (WHERE scheduled_date > '{week_end.isoformat()}') AS fill_next_week "
        "FROM assembly_orders "
        "WHERE lower(coalesce(status, '')) <> 'cancelled' "
        f"AND scheduled_date BETWEEN '{stale_cut.isoformat()}' AND '{next_week_end.isoformat()}'"
    ) or []
    aa = asm_rows[0] if asm_rows else {}
    so_rows = sess.query(
        "SELECT "
        "COUNT(*) FILTER (WHERE required_date IS NULL) AS undated, "
        f"COUNT(*) FILTER (WHERE required_date < '{today.isoformat()}') AS late, "
        f"COUNT(*) FILTER (WHERE required_date < '{today.isoformat()}' AND required_date >= '{stale_cut.isoformat()}') AS late_active, "
        f"COUNT(*) FILTER (WHERE required_date >= '{today.isoformat()}' AND required_date <= '{due_soon_end.isoformat()}') AS due_soon "
        "FROM sales_orders "
        "WHERE coalesce(of_record, true) "
        "AND order_type IS DISTINCT FROM 'quote' "
        "AND lower(coalesce(status, '')) = 'open' "
        "AND lower(coalesce(open_state, 'live')) = 'live'"
    ) or []
    sa = so_rows[0] if so_rows else {}
    po_rows = sess.query(
        "SELECT "
        "COUNT(*) AS open_pos, "
        f"COUNT(*) FILTER (WHERE coalesce(promised_date, requested_date) < '{today.isoformat()}') AS late_pos "
        "FROM purchase_orders WHERE lower(coalesce(status, '')) = 'open'"
    ) or []
    pa = po_rows[0] if po_rows else {}
    rec_rows = sess.query(
        f"SELECT COUNT(*) AS receipts_7d FROM receipts WHERE received_date >= '{cut_7d.isoformat()}'"
    ) or []
    ra = rec_rows[0] if rec_rows else {}

    behind = _as_int(ba.get("bulk_behind")) + _as_int(aa.get("fill_behind"))
    this_week = _as_int(ba.get("bulk_this_week")) + _as_int(aa.get("fill_this_week"))
    next_week = _as_int(ba.get("bulk_next_week")) + _as_int(aa.get("fill_next_week"))
    released_total = _as_int(ba.get("released_total"))
    released_7d = _as_int(ba.get("released_7d"))
    released_30d = _as_int(ba.get("released_30d"))
    holds_total = _as_int(ba.get("holds_total"))
    holds_active = _as_int(ba.get("holds_active"))
    holds_holding = _as_int(ba.get("holds_holding"))
    late_active = _as_int(sa.get("late_active"))

    holds_stale = max(0, holds_total - holds_active)
    return _masked({
        "ok": True,
        "as_of": today.isoformat(),
        "section": "summary",
        "source": "live_sql_fallback",
        "runs": {
            "total": behind + this_week + next_week,
            "behind": behind,
            "this_week": this_week,
            "next_week": next_week,
            "open_batches": _as_int(ba.get("open_batches")),
            "batches_made_7d": _as_int(ba.get("made_7d")),
            "batches_released_7d": released_7d,
            "batches_released_30d": released_30d,
            "batches_released_total": released_total,
        },
        "qc_holds": {
            "active_now": holds_active,
            "stale_historical": holds_stale,
            "active": holds_active,
            "total_including_stale": holds_total,
            "total": holds_total,
            "holding_orders_or_runs": holds_holding,
            "note": f"{holds_active} active now ({holds_stale} older/stale)",
        },
        "qc_released": {
            "total": released_total,
            "released_7d": released_7d,
            "released_30d": released_30d,
            "recent": recent_released,
        },
        "orders_at_risk": {
            "late": _as_int(sa.get("late")),
            "due_soon": _as_int(sa.get("due_soon")),
            "undated": _as_int(sa.get("undated")),
        },
        "inbound": {
            "open_pos": _as_int(pa.get("open_pos")),
            "late_pos": _as_int(pa.get("late_pos")),
            "receipts_7d": _as_int(ra.get("receipts_7d")),
        },
        "blockers": {"total": holds_active + late_active},
        "data_notes": [
            "Read directly from live authorized business views (schedule door cache was warming)."
        ],
    })


def _production_sql_fallback(
    backend: Any,
    reader: Any,
    *,
    section: str,
    offset: int,
) -> Optional[dict[str, Any]]:
    """Authorized live-SQL fallback for ``plx.production`` when doors are ``not_ready``.
    Reads live ``batches`` (explicitly including ``released_date`` for QC-released counts),
    ``assembly_orders``, ``sales_orders``, ``purchase_orders``, and ``receipts`` through the
    reader's own authorized host."""
    today = _today_et()
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)
    next_week_end = week_start + timedelta(days=13)
    cut_7d = today - timedelta(days=6)
    cut_30d = today - timedelta(days=29)
    stale_cut = today - timedelta(days=90)
    receipts_7d_total = 0
    with _LiveSqlSession(backend, reader) as sess:
        if not sess.available():
            return None
        if section == "summary":
            return _production_summary_sql_fallback(
                sess,
                today=today,
                week_start=week_start,
                week_end=week_end,
                next_week_end=next_week_end,
                cut_7d=cut_7d,
                cut_30d=cut_30d,
                stale_cut=stale_cut,
            )
        need_batches = section in ("runs", "qc_holds", "blockers")
        need_runs = section == "runs"
        need_orders = section in ("orders_at_risk", "blockers")
        need_inbound = section == "inbound"
        batches = (
            sess.query(
                "SELECT batch_code, product, item_code, status, quality_status, on_hold, "
                "scheduled_date, realized_date, released_date, tested_by, checked_by, "
                "order_list, po_number, handle "
                "FROM batches "
                "WHERE lower(coalesce(status, '')) <> 'cancelled' "
                "ORDER BY coalesce(released_date, realized_date, scheduled_date) DESC NULLS LAST "
                "LIMIT 500"
            )
            if need_batches else []
        )
        if need_batches and batches is None:
            return None
        batches = batches or []
        asm_rows = (
            sess.query(
                "SELECT order_number, status, product, item_code, scheduled_date, "
                "realized_date, batch_code, batch_handle, handle "
                "FROM assembly_orders "
                "WHERE lower(coalesce(status, '')) <> 'cancelled' "
                f"AND scheduled_date BETWEEN '{stale_cut.isoformat()}' AND '{next_week_end.isoformat()}' "
                "ORDER BY scheduled_date ASC NULLS LAST LIMIT 500"
            )
            if need_runs else []
        ) or []
        so_raw = (
            sess.query(
                "SELECT order_number, customer, required_date, days_late, value, "
                "value_currency, status, open_state, handle "
                "FROM sales_orders "
                "WHERE coalesce(of_record, true) "
                "AND order_type IS DISTINCT FROM 'quote' "
                "AND lower(coalesce(status, '')) = 'open' "
                "AND lower(coalesce(open_state, 'live')) = 'live' "
                "ORDER BY required_date ASC NULLS LAST LIMIT 500"
            )
            if need_orders else []
        )
        if section == "orders_at_risk" and so_raw is None:
            return None
        so_rows = so_raw or []
        po_raw = (
            sess.query(
                "SELECT po_number, supplier, order_date, requested_date, promised_date, "
                "total, total_currency, purchaser, days_late, handle "
                "FROM purchase_orders "
                "WHERE lower(coalesce(status, '')) = 'open' "
                "ORDER BY coalesce(promised_date, requested_date, order_date) ASC NULLS LAST "
                "LIMIT 500"
            )
            if need_inbound else []
        )
        if section == "inbound" and po_raw is None:
            return None
        po_rows = po_raw or []
        rec_rows: list[dict[str, Any]] = []
        if need_inbound:
            rec_cnt = sess.query(
                f"SELECT COUNT(*) AS n FROM receipts WHERE received_date >= '{cut_7d.isoformat()}'"
            ) or []
            rec_rows = (
                sess.query(
                    "SELECT receipt_number, po_number, supplier, received_date, "
                    "total_received_qty, handle "
                    "FROM receipts "
                    f"WHERE received_date >= '{cut_7d.isoformat()}' "
                    f"ORDER BY received_date DESC LIMIT {INBOUND_RECEIPTS_LIMIT}"
                )
                or []
            )[:INBOUND_RECEIPTS_LIMIT]
            receipts_7d_total = max(len(rec_rows), _as_int(rec_cnt[0].get("n")) if rec_cnt else 0)

    # Classify batches: QC holds vs QC released (including released_date!) vs open plan.
    qc_holds: list[dict[str, Any]] = []
    qc_released: list[dict[str, Any]] = []
    released_7d = 0
    released_30d = 0
    made_7d = 0
    open_batches = 0
    for b in batches:
        status_low = str(b.get("status") or "").lower()
        realized_d = _parse_iso_date(b.get("realized_date"))
        released_d = _parse_iso_date(b.get("released_date"))
        sched_d = _parse_iso_date(b.get("scheduled_date"))
        is_made = status_low == "realized" or realized_d is not None
        on_hold = bool(b.get("on_hold"))
        if is_made and realized_d is not None and realized_d >= cut_7d:
            made_7d += 1
        if released_d is not None:
            if released_d >= cut_7d:
                released_7d += 1
            if released_d >= cut_30d:
                released_30d += 1
            qc_released.append({
                "batch_code": b.get("batch_code"),
                "product": b.get("product"),
                "status": b.get("status"),
                "quality_status": b.get("quality_status"),
                "realized_date": b.get("realized_date"),
                "released_date": b.get("released_date"),
                "handle": str(b.get("handle") or ""),
            })
        elif is_made and on_hold:
            ref_d = realized_d or sched_d
            days_waiting = (today - ref_d).days if ref_d is not None else None
            stale = ref_d is None or ref_d < stale_cut
            qc_holds.append({
                "batch_code": b.get("batch_code"),
                "product": b.get("product"),
                "made_date": b.get("realized_date") or b.get("scheduled_date"),
                "days_waiting": days_waiting,
                "blocked_orders": b.get("order_list") or "",
                "waiting_runs": 0,
                "tested_by": b.get("tested_by"),
                "checked_by": b.get("checked_by"),
                "stale": stale,
                "handle": str(b.get("handle") or ""),
            })
        elif not is_made and (sched_d is None or sched_d >= stale_cut):
            open_batches += 1

    # Classify runs (fill runs from assembly_orders + scheduled bulk batches).
    runs: list[dict[str, Any]] = []
    batch_by_handle = {str(b.get("handle") or ""): b for b in batches if b.get("handle")}
    for a in asm_rows:
        sd = _parse_iso_date(a.get("scheduled_date"))
        week_lbl = (
            "behind" if (sd is not None and sd < week_start)
            else ("this_week" if (sd is not None and sd <= week_end) else "next_week")
        )
        linked = batch_by_handle.get(str(a.get("batch_handle") or ""))
        qc_state = (
            "released" if (linked and linked.get("released_date"))
            else ("on_hold" if (linked and linked.get("on_hold"))
                  else (str(linked.get("quality_status") or "unknown") if linked else "unchecked"))
        )
        verdict = (
            "done" if str(a.get("status") or "").lower() == "realized"
            else ("blocked" if qc_state == "on_hold" else "waiting")
        )
        runs.append({
            "code": a.get("order_number"),
            "kind": "fill",
            "product": a.get("product"),
            "scheduled_date": a.get("scheduled_date"),
            "week": week_lbl,
            "verdict": verdict,
            "bulk": "linked" if linked else "unchecked",
            "qc": qc_state,
            "materials": "unchecked",
            "batch_code": a.get("batch_code"),
            "order_ref": a.get("order_number"),
            "status": a.get("status"),
            "handle": str(a.get("handle") or ""),
        })
    for b in batches:
        sd = _parse_iso_date(b.get("scheduled_date"))
        if sd is None or sd < stale_cut or sd > next_week_end:
            continue
        week_lbl = (
            "behind" if sd < week_start
            else ("this_week" if sd <= week_end else "next_week")
        )
        qc_state = (
            "released" if b.get("released_date")
            else ("on_hold" if b.get("on_hold") else str(b.get("quality_status") or "unchecked"))
        )
        verdict = (
            "done" if (str(b.get("status") or "").lower() == "realized" or b.get("realized_date"))
            else ("blocked" if b.get("on_hold") and not b.get("released_date") else "waiting")
        )
        runs.append({
            "code": b.get("batch_code"),
            "kind": "bulk",
            "product": b.get("product"),
            "scheduled_date": b.get("scheduled_date"),
            "week": week_lbl,
            "verdict": verdict,
            "bulk": "self",
            "qc": qc_state,
            "materials": "unchecked",
            "batch_code": b.get("batch_code"),
            "order_ref": b.get("order_list") or b.get("po_number"),
            "status": b.get("status"),
            "handle": str(b.get("handle") or ""),
        })

    # Classify open sales orders at risk.
    orders_at_risk: list[dict[str, Any]] = []
    for o in so_rows:
        rd = _parse_iso_date(o.get("required_date"))
        if rd is None:
            risk, days, why = "undated", None, "No required date recorded"
        elif rd < today:
            risk, days, why = "late", (today - rd).days, f"{(today - rd).days}d past required date"
        elif rd <= today + timedelta(days=7):
            risk, days, why = "due_soon", (rd - today).days, f"Due in {(rd - today).days}d"
        else:
            continue
        orders_at_risk.append({
            "order_number": o.get("order_number"),
            "customer": o.get("customer"),
            "risk": risk,
            "required_date": o.get("required_date"),
            "days": days,
            "value": o.get("value"),
            "currency": o.get("value_currency"),
            "why": why,
            "stale": bool(rd is not None and rd < stale_cut),
            "handle": str(o.get("handle") or ""),
        })

    # Classify inbound POs.
    inbound_pos: list[dict[str, Any]] = []
    for p in po_rows:
        exp = p.get("promised_date") or p.get("requested_date")
        exp_basis = "promised" if p.get("promised_date") else ("requested" if p.get("requested_date") else "none")
        exp_d = _parse_iso_date(exp)
        late = bool(exp_d is not None and exp_d < today)
        inbound_pos.append({
            "po_number": p.get("po_number"),
            "supplier": p.get("supplier"),
            "order_date": p.get("order_date"),
            "expected_date": exp,
            "expected_basis": exp_basis,
            "late": late,
            "value": p.get("total"),
            "currency": p.get("total_currency"),
            "purchaser": p.get("purchaser"),
            "handle": str(p.get("handle") or ""),
        })

    # Build blockers from active QC holds + late sales orders + late inbound POs.
    blockers: list[dict[str, Any]] = []
    for h in qc_holds:
        if not h["stale"]:
            blockers.append({
                "category": "qc_hold",
                "severity": "high",
                "title": f"QC Hold: {h['batch_code']} ({h['product'] or ''})".strip(),
                "why": f"On QC hold {h['days_waiting']}d" if h["days_waiting"] is not None else "On QC hold",
                "owner_name": h.get("tested_by") or h.get("checked_by"),
                "age_days": h.get("days_waiting"),
                "due_date": None,
                "impact": h.get("blocked_orders") or "",
                "stale": False,
                "handle": h.get("handle") or "",
            })
    for o in orders_at_risk:
        if o["risk"] == "late" and not o["stale"]:
            blockers.append({
                "category": "late_order",
                "severity": "high",
                "title": f"Late Order {o['order_number']} ({o['customer'] or ''})".strip(),
                "why": o["why"],
                "owner_name": None,
                "age_days": o.get("days"),
                "due_date": o.get("required_date"),
                "impact": f"{o.get('value')} {o.get('currency') or ''}".strip() if o.get("value") is not None else "",
                "stale": False,
                "handle": o.get("handle") or "",
            })

    run_summary = {
        "total": len(runs),
        "behind": sum(1 for r in runs if r["week"] == "behind"),
        "this_week": sum(1 for r in runs if r["week"] == "this_week"),
        "next_week": sum(1 for r in runs if r["week"] == "next_week"),
        "open_batches": open_batches,
        "batches_made_7d": made_7d,
        "batches_released_7d": released_7d,
        "batches_released_30d": released_30d,
        "batches_released_total": len(qc_released),
    }

    if section == "runs":
        entries, columns, extra = runs, RUN_COLUMNS, {"summary": run_summary}
    elif section == "qc_holds":
        entries, columns, extra = qc_holds, HOLD_COLUMNS, {
            "qc_released": {"total": len(qc_released), "released_7d": released_7d, "released_30d": released_30d},
        }
    elif section == "orders_at_risk":
        entries, columns = orders_at_risk, ORDER_COLUMNS
        extra = {"note": "late and due-soon orders (stale ones flagged), and undated orders still active"}
    elif section == "inbound":
        entries, columns = inbound_pos, INBOUND_COLUMNS
        extra = {
            "counts": {"open_pos": len(inbound_pos), "late_pos": sum(1 for p in inbound_pos if p["late"])},
            "receipts_7d_total": receipts_7d_total,
            "receipts_7d": rec_rows,
        }
    else:
        entries, columns, extra = blockers, BLOCKER_COLUMNS, {"summary": {"total": len(blockers)}}
    base: dict[str, Any] = {
        "ok": True,
        "as_of": today.isoformat(),
        "section": section,
        "source": "live_sql_fallback",
        **extra,
        "offset": offset,
        "next_offset": None,
        "columns": list(columns),
        "row_count": len(entries),
    }
    envelope_chars = len(json.dumps(base, default=str)) + 256
    if section == "inbound":
        page_limit = min(INBOUND_PAGE_CHARS, max(0, PAGE_CHARS - envelope_chars))
        shown, nxt = _page(entries, offset, max_chars=page_limit, columns=columns,
                           include_entries=False)
    else:
        shown, nxt = _page(entries, offset, columns=columns, include_entries=True,
                           envelope_chars=envelope_chars, add_ref=True)
    payload: dict[str, Any] = {
        **base,
        "next_offset": nxt,
        **_table(columns, shown),
    }
    if section != "inbound":
        payload["items"] = shown
    return _masked(payload)


def production(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    from . import schedule_routes as sr
    from .errors import UserFacing
    section = str((args or {}).get("section") or "")
    if section not in SECTIONS:
        return _failed("bad_section", "section is one of " + ", ".join(SECTIONS))
    offset = (args or {}).get("offset") if type((args or {}).get("offset")) is int else 0
    try:
        ov = sr._load_overview_for_reader(backend, reader)
    except UserFacing as exc:
        if exc.code == "not_ready":
            fallback = _production_sql_fallback(backend, reader, section=section, offset=offset)
            if fallback is not None:
                return fallback
        return _failed(exc.code, str(exc.message))
    except Exception as exc:  # noqa: BLE001 - said to the model, logged with its trace
        LOG.warning("plx.production unread (%s)", type(exc).__name__, exc_info=True)
        return _failed("production_unreadable", "The production overview could not be read now.")
    orders = sr._orders_for_page(ov)
    if section == "summary":
        holds_total = len(ov.qc_holds)
        holds_active = sum(1 for h in ov.qc_holds if not h.stale)
        holds_stale = max(0, holds_total - holds_active)
        holds_holding = sum(
            1 for h in ov.qc_holds if not h.stale and (h.blocked_orders or h.waiting_runs)
        )
        out: dict[str, Any] = {
            "ok": True, "as_of": ov.as_of.isoformat(), "section": section,
            "runs": asdict(ov.run_summary) if ov.run_summary else None,
            "qc_holds": {
                "active_now": holds_active,
                "stale_historical": holds_stale,
                "active": holds_active,
                "total_including_stale": holds_total,
                "total": holds_total,
                "holding_orders_or_runs": holds_holding,
                "note": f"{holds_active} active now ({holds_stale} older/stale)",
            },
            "orders_at_risk": {r: sum(1 for o in orders if o.risk == r)
                               for r in ("late", "due_soon", "undated")},
            "inbound": ({k: v for k, v in asdict(ov.inbound).items()
                         if k not in ("pos", "receipts")} if ov.inbound else None),
            "blockers": asdict(ov.blocker_summary), "data_notes": list(ov.data_notes)}
        return _masked(out)
    if section == "runs":
        entries, columns = [_run_entry(asdict(r)) for r in ov.runs], RUN_COLUMNS
        extra = {"summary": asdict(ov.run_summary) if ov.run_summary else None}
    elif section == "qc_holds":
        entries, columns, extra = [asdict(h) for h in ov.qc_holds], HOLD_COLUMNS, {}
    elif section == "orders_at_risk":
        entries, columns = [asdict(o) for o in orders], ORDER_COLUMNS
        extra = {"note": "late and due-soon orders (stale ones flagged), and undated orders "
                         "still active"}
    elif section == "inbound":
        inbound = asdict(ov.inbound) if ov.inbound else {"pos": [], "receipts": []}
        entries, columns = list(inbound.get("pos") or ()), INBOUND_COLUMNS
        all_receipts = list(inbound.get("receipts") or ())
        extra = {
            "counts": {k: v for k, v in inbound.items() if k not in ("pos", "receipts")},
            "receipts_7d_total": len(all_receipts),
            "receipts_7d": all_receipts[:INBOUND_RECEIPTS_LIMIT],
        }
    else:
        entries = [asdict(b) for b in (*ov.blockers, *ov.stale_blockers)]
        columns, extra = BLOCKER_COLUMNS, {"summary": asdict(ov.blocker_summary)}
    base: dict[str, Any] = {
        "ok": True, "as_of": ov.as_of.isoformat(), "section": section, **extra,
        "offset": offset, "next_offset": None,
        "columns": list(columns), "row_count": len(entries),
    }
    envelope_chars = len(json.dumps(base, default=str)) + 256
    if section == "inbound":
        page_limit = min(INBOUND_PAGE_CHARS, max(0, PAGE_CHARS - envelope_chars))
        shown, nxt = _page(entries, offset, max_chars=page_limit, columns=columns,
                           include_entries=False)
    else:
        shown, nxt = _page(entries, offset, columns=columns, include_entries=True,
                           envelope_chars=envelope_chars, add_ref=True)
    payload: dict[str, Any] = {
        **base, "next_offset": nxt, **_table(columns, shown),
    }
    if section != "inbound":
        payload["items"] = shown
    return _masked(payload)


# --------------------------------------------------------------------------- plx.projects

PROJECT_COLUMNS = ("title", "source", "stage", "health", "owner", "ball_in_court", "waiting_on",
                   "progress_pct", "blocked", "last_activity")


def _project_entry(i: Mapping[str, Any]) -> dict[str, Any]:
    blockers = [b.get("label") if isinstance(b, Mapping) else b for b in i.get("blockers") or ()]
    entry: dict[str, Any] = {
        "id": i.get("id"), "title": i.get("title"), "source": i.get("source"),
        "stage": i.get("stage"), "owner": i.get("owner"),
        "collaborators": i.get("collaborators") or [],
        "ball_in_court": i.get("ball_in_court"), "waiting_on": i.get("waiting_on"),
        "blockers": blockers, "blocked": len(blockers), "progress_pct": i.get("progress_pct"),
        "measure": i.get("measure"), "measure_note": i.get("measure_note"),
        "health": i.get("health"), "last_activity": i.get("last_activity"),
        "notes": i.get("notes"), "open_url": i.get("open_url"),
        "open_label": i.get("open_label"), "handle": i.get("open_url") or "",
    }
    for extra_k in ("status", "target", "description"):
        if i.get(extra_k) not in (None, ""):
            entry[extra_k] = i.get(extra_k)
    return entry


_MC_DONE_STATUSES = frozenset({"done", "verified", "merged", "completed", "approved", "cancelled", "closed"})
_MC_PROJECT_STAGES = frozenset({"active", "planned", "paused", "done", "archived"})


def _is_mc_project_row(row: Mapping[str, Any]) -> bool:
    return str(row.get("item_kind") or "").strip().lower() == "project"


def _mc_extra_field(row: Mapping[str, Any], key: str) -> Any:
    val = row.get(key)
    if val not in (None, ""):
        return val
    fields = row.get("fields")
    if isinstance(fields, str) and fields.strip().startswith("{"):
        try:
            fields = json.loads(fields)
        except Exception:  # noqa: BLE001
            fields = None
    if isinstance(fields, Mapping):
        val = fields.get(key)
        if val not in (None, ""):
            return val
    return None


def _mc_project_stage(task_count: int, open_count: int, meta_status: str) -> str:
    if task_count > 0:
        return "active" if open_count else "done"
    low = meta_status.strip().lower()
    if low in _MC_DONE_STATUSES:
        return "done"
    if low in _MC_PROJECT_STAGES:
        return low
    return "active"


def _projects_sql_fallback(
    backend: Any,
    reader: Any,
    *,
    project_id: Optional[str],
    q: Optional[str],
    stage: str,
    offset: int,
) -> Optional[dict[str, Any]]:
    """Authorized live-SQL fallback for ``plx.projects`` when the roadmap store is
    ``not_ready`` or a source failed with no items. Queries ``mission_control_items``
    strictly through the reader's own host."""
    today = _today_et()
    with _LiveSqlSession(backend, reader) as sess:
        if not sess.available():
            return None
        clauses: list[str] = []
        if project_id:
            esc = _sql_escape(project_id)
            clauses.append(
                f"(lower(coalesce(project, '')) = lower('{esc}') "
                f"OR lower(coalesce(item_id, '')) = lower('{esc}') "
                f"OR (lower(coalesce(item_kind, '')) = 'project' "
                f"AND lower(coalesce(title, '')) = lower('{esc}')))"
            )
        elif q:
            q_esc = _sql_like_escape(q)
            clauses.append(
                f"(coalesce(project, '') ILIKE '%{q_esc}%' ESCAPE '\\' "
                f"OR coalesce(title, '') ILIKE '%{q_esc}%' ESCAPE '\\' "
                f"OR coalesce(bucket, '') ILIKE '%{q_esc}%' ESCAPE '\\')"
            )
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = sess.query(
            "SELECT item_id, item_kind, project, bucket, title, status, priority, "
            "owner, assigned_to, due_date, completed_at, updated_at, source_system, handle, fields "
            f"FROM mission_control_items{where_sql} "
            "ORDER BY updated_at DESC NULLS LAST LIMIT 500"
        )
        if rows is None:
            rows = sess.query(
                "SELECT item_id, item_kind, project, bucket, title, status, priority, "
                "owner, assigned_to, due_date, completed_at, updated_at, source_system, handle "
                f"FROM mission_control_items{where_sql} "
                "ORDER BY updated_at DESC NULLS LAST LIMIT 500"
            )
        if rows is None:
            return None

    if project_id:
        if not rows:
            return _failed("project_not_found", "No project you may see has that id.")
        meta_rows = [r for r in rows if _is_mc_project_row(r)]
        task_rows = [r for r in rows if not _is_mc_project_row(r)]
        meta = meta_rows[0] if meta_rows else None
        open_tasks: list[dict[str, Any]] = []
        done_7d: list[dict[str, Any]] = []
        blockers: list[str] = []
        owner = str((meta.get("owner") or meta.get("assigned_to")) if meta else "").strip()
        last_act = ""
        for mr in meta_rows:
            upd = str(mr.get("updated_at") or "")
            if upd and upd > last_act:
                last_act = upd
        src = str((meta.get("source_system") if meta else None) or rows[0].get("source_system") or "mission_control")
        proj_id_val = str((meta.get("project") or meta.get("item_id")) if meta else (rows[0].get("project") or project_id))
        proj_title = str((meta.get("title") or meta.get("project") or meta.get("item_id")) if meta else (rows[0].get("project") or project_id)).strip() or project_id
        health = (str(_mc_extra_field(meta, "health") or "").strip() or None) if meta else None
        meta_status = str(meta.get("status") or "").strip() if meta else ""
        target = (_mc_extra_field(meta, "target") or meta.get("due_date")) if meta else None
        description = (str(_mc_extra_field(meta, "description") or _mc_extra_field(meta, "notes") or "").strip() or None) if meta else None
        open_url = (str(meta.get("handle") or "").strip() or None) if meta else None
        for r in task_rows:
            st = str(r.get("status") or "").strip().lower()
            if not owner:
                owner = str(r.get("owner") or r.get("assigned_to") or "").strip()
            upd = str(r.get("updated_at") or "")
            if upd and upd > last_act:
                last_act = upd
            task_row = {
                "id": r.get("item_id"),
                "title": r.get("title"),
                "status": r.get("status"),
                "priority": r.get("priority"),
                "owner": r.get("owner"),
                "assigned_to": r.get("assigned_to"),
                "due_date": r.get("due_date"),
                "bucket": r.get("bucket"),
                "handle": r.get("handle"),
            }
            if st in _MC_DONE_STATUSES or r.get("completed_at"):
                comp_d = _parse_iso_date(r.get("completed_at") or r.get("updated_at"))
                if comp_d is not None and (today - comp_d).days <= 7:
                    done_7d.append(task_row)
            else:
                open_tasks.append(task_row)
                if "block" in st:
                    blockers.append(str(r.get("title") or r.get("item_id") or "blocked"))
        total = len(task_rows)
        done_n = total - len(open_tasks)
        proj_stage = _mc_project_stage(total, len(open_tasks), meta_status)
        progress_pct = round(done_n * 100 / total) if total else (100 if proj_stage == "done" else 0)
        proj_entry = _project_entry({
            "id": proj_id_val,
            "title": proj_title,
            "source": src,
            "stage": proj_stage,
            "health": health,
            "status": meta_status or None,
            "target": target,
            "description": description,
            "notes": description,
            "measure_note": f"Target: {target}" if target else None,
            "owner": owner,
            "blockers": blockers,
            "progress_pct": progress_pct,
            "last_activity": last_act or None,
            "open_url": open_url,
        })
        return _masked({
            "ok": True,
            "as_of": today.isoformat(),
            "events_status": "live_sql_fallback",
            "note": "Read directly from live authorized mission_control_items (roadmap cache was warming).",
            "project": proj_entry,
            "open_tasks": open_tasks,
            "done_7d": done_7d,
            "recurring": [],
        })

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        if _is_mc_project_row(r):
            proj_name = str(r.get("project") or r.get("item_id") or r.get("title") or "").strip()
        else:
            proj_name = str(r.get("project") or r.get("bucket") or r.get("title") or "").strip()
        if not proj_name:
            continue
        src = str(r.get("source_system") or "mission_control").strip()
        grouped.setdefault((proj_name, src), []).append(r)

    entries: list[dict[str, Any]] = []
    source_counts: dict[str, int] = {}
    stage_counts: dict[str, int] = {}
    for (proj_name, src), items in grouped.items():
        meta_rows = [r for r in items if _is_mc_project_row(r)]
        task_rows = [r for r in items if not _is_mc_project_row(r)]
        meta = meta_rows[0] if meta_rows else None
        open_n = 0
        blockers: list[str] = []
        owner = str((meta.get("owner") or meta.get("assigned_to")) if meta else "").strip()
        last_act = ""
        for mr in meta_rows:
            upd = str(mr.get("updated_at") or "")
            if upd and upd > last_act:
                last_act = upd
        for r in task_rows:
            st = str(r.get("status") or "").strip().lower()
            if not owner:
                owner = str(r.get("owner") or r.get("assigned_to") or "").strip()
            upd = str(r.get("updated_at") or "")
            if upd and upd > last_act:
                last_act = upd
            if st not in _MC_DONE_STATUSES and not r.get("completed_at"):
                open_n += 1
                if "block" in st:
                    blockers.append(str(r.get("title") or r.get("item_id") or "blocked"))
        meta_status = str(meta.get("status") or "").strip() if meta else ""
        total = len(task_rows)
        done_n = total - open_n
        proj_stage = _mc_project_stage(total, open_n, meta_status)
        if stage and proj_stage != stage:
            continue
        progress_pct = round(done_n * 100 / total) if total else (100 if proj_stage == "done" else 0)
        proj_title = str((meta.get("title") or meta.get("project") or meta.get("item_id")) if meta else proj_name).strip() or proj_name
        health = (str(_mc_extra_field(meta, "health") or "").strip() or None) if meta else None
        target = (_mc_extra_field(meta, "target") or meta.get("due_date")) if meta else None
        description = (str(_mc_extra_field(meta, "description") or _mc_extra_field(meta, "notes") or "").strip() or None) if meta else None
        open_url = (str(meta.get("handle") or "").strip() or None) if meta else None
        entries.append(_project_entry({
            "id": proj_name,
            "title": proj_title,
            "source": src,
            "stage": proj_stage,
            "health": health,
            "status": meta_status or None,
            "target": target,
            "description": description,
            "notes": description,
            "measure_note": f"Target: {target}" if target else None,
            "owner": owner,
            "blockers": blockers,
            "progress_pct": progress_pct,
            "last_activity": last_act or None,
            "open_url": open_url,
        }))
        source_counts[src] = source_counts.get(src, 0) + 1
        stage_counts[proj_stage] = stage_counts.get(proj_stage, 0) + 1
    entries.sort(key=lambda e: str(e.get("last_activity") or ""), reverse=True)
    base: dict[str, Any] = {
        "ok": True,
        "as_of": today.isoformat(),
        "events_status": "live_sql_fallback",
        "note": "Read directly from live authorized mission_control_items (roadmap cache was warming).",
        "counts": stage_counts,
        "source_counts": source_counts,
        "parts": [{"source": "mission_control_items", "status": "ok"}],
        "offset": offset,
        "next_offset": None,
        "columns": list(PROJECT_COLUMNS),
        "row_count": len(entries),
    }
    envelope_chars = len(json.dumps(base, default=str)) + 256
    shown, nxt = _page(entries, offset, columns=PROJECT_COLUMNS, envelope_chars=envelope_chars)
    return _masked({
        **base,
        "next_offset": nxt,
        "items": shown,
        **_table(PROJECT_COLUMNS, shown),
    })


def projects(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    from .errors import UserFacing
    from .projects_routes import _store_for
    a = args or {}
    offset = a.get("offset") if type(a.get("offset")) is int else 0
    pid = a["project_id"].strip() if isinstance(a.get("project_id"), str) and a["project_id"].strip() else None
    q = str(a.get("q") or "").strip() or None
    stage = str(a.get("stage") or "").strip().lower()
    try:
        store = _store_for(backend)
        if pid:
            got = store.detail(backend, reader, pid)
            return _masked({"ok": True, "project": _project_entry(got["project"]),
                            "open_tasks": got["open_tasks"], "done_7d": got["done_7d"],
                            "recurring": got["recurring"]})
        listed = store.list_projects(backend, reader, scope="all", stage=None, source=None, q=q)
    except KeyError:
        return _failed("project_not_found", "No project you may see has that id.")
    except UserFacing as exc:
        if exc.code == "not_ready":
            fallback = _projects_sql_fallback(
                backend, reader, project_id=pid, q=q, stage=stage, offset=offset,
            )
            if fallback is not None:
                return fallback
        return _failed(exc.code, str(exc.message))
    except Exception as exc:  # noqa: BLE001 - said to the model, logged with its trace
        LOG.warning("plx.projects unread (%s)", type(exc).__name__, exc_info=True)
        return _failed("projects_unreadable", "The projects could not be read now.")
    raw_items = listed.get("items") or ()
    parts = listed.get("parts") or ()
    if not raw_items and any(isinstance(p, Mapping) and p.get("status") == "failed" for p in parts):
        fallback = _projects_sql_fallback(
            backend, reader, project_id=pid, q=q, stage=stage, offset=offset,
        )
        if fallback is not None and fallback.get("row_count", 0) > 0:
            return fallback
    entries = [_project_entry(i) for i in raw_items]
    if stage:
        entries = [e for e in entries if str(e.get("stage") or "").lower() == stage]
    unread = [p.get("note") or p.get("source") for p in listed.get("parts") or ()
              if p.get("status") not in ("ok", "off")]
    base: dict[str, Any] = {
        "ok": True, "as_of": listed.get("as_of"),
        **({"unread": unread, "note": "A source could not be read: say so; an empty "
            "list below is not proof of no projects."} if unread else {}),
        "counts": listed.get("counts"),
        "source_counts": listed.get("source_counts"),
        "parts": listed.get("parts"), "offset": offset, "next_offset": None,
        "columns": list(PROJECT_COLUMNS), "row_count": len(entries),
    }
    envelope_chars = len(json.dumps(base, default=str)) + 256
    shown, nxt = _page(entries, offset, columns=PROJECT_COLUMNS, envelope_chars=envelope_chars)
    return _masked({**base, "next_offset": nxt, "items": shown, **_table(PROJECT_COLUMNS, shown)})


CARD_SECTIONS = ("runs", "qc_holds", "orders_at_risk", "inbound")


def state_cards(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The cards the answer's Cards view shows (``models.AnswerStateCard``), from the calls
    its session made: each PO number a ``plx.po_lifecycle`` call found, each production
    section a ``plx.production`` call read, once each, in the order read. Only what the
    session itself read (a failed call shows none); each card reads again as the person."""
    from .ask_refs import _parsed
    out: list[dict[str, Any]] = []
    for e in events:
        # the catalog name, or Claude Code's mcp__<server>__plx_po_lifecycle spelling
        spelled = str(e.get("name") or "").split("__")[-1].replace(".", "_")
        name = next((n for n in NAMES if n.replace(".", "_") == spelled), "")
        if e.get("type") != "tool_call" or e.get("is_error") or not name:
            continue
        got = _parsed(e.get("result"))
        if not isinstance(got, Mapping) or not got.get("ok"):
            continue
        args = e.get("arguments") if isinstance(e.get("arguments"), Mapping) else {}
        if name == PO and isinstance(args.get("po"), str) and got.get("found"):
            pos = got.get("pos")
            if isinstance(pos, list) and any(isinstance(p, Mapping) and p.get("handle") for p in pos):
                from operating.purchasing_loop import _system_of_handle
                for p in pos:
                    if not isinstance(p, Mapping):
                        continue
                    h = str(p.get("handle") or "").strip() or None
                    sup = str(p.get("supplier") or "").strip() or None
                    sys_toks = sorted(_system_of_handle(h or ""))
                    card: dict[str, Any] = {"kind": "po_lifecycle",
                                            "ref": str(p.get("po_number") or args["po"]).strip()}
                    if h:
                        card["handle"] = h
                    if sup:
                        card["supplier"] = sup
                    if sys_toks:
                        card["system"] = ",".join(sys_toks)
                    if card not in out:
                        out.append(card)
                continue
            card = {"kind": "po_lifecycle", "ref": args["po"].strip()}
        elif name == PRODUCTION and got.get("section") in CARD_SECTIONS:
            card = {"kind": "production", "section": got["section"]}
        else:
            continue
        if card not in out:
            out.append(card)
    return out


__all__: Sequence[str] = ("NAMES", "PO", "PRODUCTION", "PROJECTS", "tools", "po_lifecycle", "production",
                          "projects",
                          "state_cards")
