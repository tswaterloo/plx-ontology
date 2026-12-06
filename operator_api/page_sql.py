"""Page numbers through the one read door (ARCH-FINAL 5): a page endpoint asks the host's
``plx.page`` (``operating.page_reads``) for a few named SQL reads over the reader-scoped
business views, as the reader, and builds its model from the rows. No inbox, no per-item
gate: the views scope rows and cells inside Postgres.

Behind the switch ``PLX_PAGES_DOOR=1`` (off by default until the business model is built
and refreshed on the served store); off, every page reads as before.

The call runs on the access worker (short jobs only: never behind a page's long read or an
Ask) or, without one, first on the read queue; its SQL runs on the page pool's own
connections. A failed or timed-out read raises ``PageDoorUnavailable``: a page then says
its numbers are unavailable, never "none"."""
from __future__ import annotations

import os
import re
import threading
import time
from contextlib import nullcontext
from urllib.parse import quote
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Collection, Mapping, Optional, Sequence

from operating import record_lists
from . import models as m
from .late_po_rows import NO_VERIFIED_TOTAL, late_reason, late_value, unverified_lines_note
from .page_core import (
    clean_alert_label,
    clean_enum,
    clean_money_amount,
    clean_number_text,
    clean_subject,
    clean_text,
    join_clean,
)
from .serving import object_url, open_url, record_words, system_of

SWITCH = "PLX_PAGES_DOOR"
PAGE_TIMEOUT = 5.0
TOOL = "plx.page"


class PageDoorUnavailable(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


PAGE_KINDS = ("customer", "chain", "supplier", "purchase_order", "sales_order", "product",
              "batch", "supplier_invoice")


def on(kind: Optional[str] = None) -> bool:
    """``PLX_PAGES_DOOR``: ``1`` every page through the door; else a comma list of the page
    kinds switched on (``customer,chain,sales_order``: those pages and their links only).
    Without ``kind``: whether every kind is on (the search box, Home's late POs)."""
    raw = os.environ.get(SWITCH, "").strip()
    if raw == "1":
        return True
    if kind is None:
        return False
    return kind in {k.strip() for k in raw.split(",")} and kind in PAGE_KINDS


def read(backend: Any, reader: Any, reads: Sequence[Mapping[str, Any]], *, ids: bool = False
         ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, str]]]:
    """(each read's rows as dicts by column, the record each returned handle opens)."""
    args = {"reads": [dict(r) for r in reads], "ids": ids}
    out = _call(backend, reader, args)
    if not isinstance(out, Mapping) or "error" in out or not isinstance(out.get("reads"),
                                                                       Mapping):
        err = (out or {}).get("error") if isinstance(out, Mapping) else None
        raise PageDoorUnavailable(str((err or {}).get("code") or "unreadable"),
                                  str((err or {}).get("message") or ""))
    rows = {name: [dict(zip(got["columns"], row)) for row in got["rows"]]
            for name, got in out["reads"].items()}
    return rows, dict(out.get("ids") or {})


# the record page each kind of record opens through the door (``record_url``, ``resolve``)
DOOR_KINDS = {"PurchaseOrder": "purchase_order", "SalesOrder": "sales_order",
              "Customer": "customer", "Supplier": "supplier", "Product": "product",
              "Batch": "batch", "SupplierInvoice": "supplier_invoice",
              "PurchaseInvoice": "supplier_invoice", "RelSageApOpenDocument": "supplier_invoice"}
_VIEW_OF = {"purchase_order": "purchase_orders", "sales_order": "sales_orders",
            "customer": "customers", "supplier": "suppliers", "product": "products",
            "batch": "batches", "supplier_invoice": "supplier_invoices"}
# only the parties' and orders' kinds have a page of their own address (/account, /order);
# an item's, a batch's and an invoice's open as the record page, which reads their door page
# beside it
_KIND_OF_VIEW = {v: k for k, v in _VIEW_OF.items()
                 if k not in ("product", "batch", "supplier_invoice")}


def _call(backend: Any, reader: Any, args: Mapping[str, Any]) -> Any:
    """``plx.page``'s answer to ``args`` for ``reader``. A backend that keeps doors
    (``operator_api.doors``: every served API) reads with the reader's door decided ahead, on
    this thread, through the page pool: no worker, no workspace, no decision in the request
    (speed specs 9.3 V1, 1.2.2). A reader with no door ahead is decided now on this thread
    (``Doors.get`` logs ``door_not_ahead``, alarmed); one that cannot be decided is refused
    (``not_ready``), never read with another door. A backend without doors (tools, tests of
    the old host) asks the host's ``plx.page`` on its worker, as before."""
    doors = getattr(backend, "doors", None)
    if doors is not None:
        held = doors.get(reader) or doors.decide_now(reader)
        if held is None:
            raise PageDoorUnavailable("not_ready", "this reader's door is not decided")
        from operating.ontology_tools_sql import Door
        from operating.page_reads import PageReads
        # a fresh Door over the held grant: ``_decide`` re-checks its stamp and the people
        # exclusion in the read's own snapshot (scoped_read), as every page read does
        return PageReads(None).call(args, None, door=Door(held[0].grant), dsn=held[1])
    from .page_core import CORE_PRIORITY
    worker = getattr(backend, "access_worker", None) or getattr(backend, "reads", None)
    if worker is None or not callable(getattr(worker, "run", None)):
        raise PageDoorUnavailable("not_ready", "page door worker unavailable")
    try:
        return worker.run(reader, lambda view: view._call(TOOL, args),
                          timeout=_timeout(worker, reader), priority=CORE_PRIORITY)
    except TimeoutError:
        raise PageDoorUnavailable("timeout") from None


def resolve(backend: Any, reader: Any, kind: str, object_id: str) -> str:
    """The door's row ``kind``'s record ``object_id`` was read into (its handle, for the
    page's own read through the door); ``NotFound`` without one."""
    view = _VIEW_OF.get(kind)
    if view is None or not object_id or len(object_id) > 700:
        raise NotFound(kind)
    out = _call(backend, reader, {"resolve": {"view": view, "object_id": object_id}})
    if not isinstance(out, Mapping) or "error" in out:
        err = (out or {}).get("error") if isinstance(out, Mapping) else None
        raise PageDoorUnavailable(str((err or {}).get("code") or "unreadable"))
    if not isinstance(out.get("handle"), str):
        raise NotFound(kind)
    return out["handle"]


def record_url(table: Optional[str], handle: Optional[str], otype: str = "",
               oid: str = "") -> str:
    """Where a record a door read returned opens: its record page through the door while
    the door is on (``table``: its business table), else the record's own page, else its
    source."""
    kind = _KIND_OF_VIEW.get(table or "")
    if kind and on(kind) and isinstance(handle, str) and handle:
        return account_url(kind, handle)
    if otype and oid:
        return object_url(otype, oid)
    return open_url(handle) if isinstance(handle, str) and handle else ""


# A reader's first read on a worker decides their workspace and policy first (2-4 s on a
# fresh process, more under load: 11-18 walk, the late list's first read ran past 5 s and
# said "could not be read"): that one read waits up to this long, every later one
# PAGE_TIMEOUT.
PAGE_COLD_TIMEOUT = 20.0


def _timeout(worker: Any, reader: Any, warm: float = PAGE_TIMEOUT) -> float:
    """``warm`` (PAGE_TIMEOUT) once a job finished for the reader on every worker of
    ``worker``'s queue (``Worker.warm_for``: their policy is decided on whichever takes
    the read; a workspace merely made, its first job still deciding, is not), else
    PAGE_COLD_TIMEOUT (never less than ``warm``)."""
    warm_for = getattr(worker, "warm_for", None)
    if not callable(warm_for) or getattr(getattr(reader, "session", None), "principals",
                                         None) is None:
        return warm
    return warm if warm_for(reader) else max(warm, PAGE_COLD_TIMEOUT)


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value if isinstance(value, str) and value else None


def _money(amount: Any, currency: Any, *, max_decimals: int = 2) -> Optional[m.Money]:
    if amount is None or not isinstance(currency, str) or not currency:
        return None
    text = clean_money_amount(amount, max_decimals=max_decimals)
    if text is None:
        return None
    return m.Money(amount=text, currency=currency)


def po_digits(number: Any) -> str:
    """A purchase order number's digits (the one key, ``purchasing_events.digits``)."""
    from operating.purchasing_events import digits
    return digits(number)


def late_po(row: Mapping[str, Any], ids: Mapping[str, Mapping[str, str]], *, stale: bool = False
            ) -> m.LatePo:
    """One late purchase order of ``late_po_list`` as the late list shows it."""
    handle = row.get("handle")
    rec = ids.get(handle) if isinstance(handle, str) else None
    oid = str(rec["object_id"]) if rec else str(handle or row.get("po_number") or "")
    url = record_url("purchase_orders", handle, str(rec["object_type"]) if rec else "",
                     oid if rec else "")
    due = _iso(row.get("requested_date"))
    promised = _iso(row.get("promised_date"))
    days = _purchase_order_live_days_late(row)
    # the number staff and the supplier use (FileMaker's, else Sage's: purchase_orders.
    # supplier_po_number); the Portal's own number beside it when it differs
    ours = row.get("supplier_po_number")
    portal = row.get("po_number")
    reason = late_reason(row, due, promised)
    if ours and portal and po_digits(ours) != po_digits(portal):
        reason += f" (Portal {portal})"
    supplier = clean_text(row.get("supplier")) if isinstance(row.get("supplier"), str) else None
    amount, suspect, open_lines, issues = late_value(row)
    if issues:
        reason += "; data check: " + "; ".join(issues)
    return m.LatePo(
        object_id=oid, label=_numbered("PO", ours or portal) or "PO ?",
        supplier=supplier or None,
        due_date=due, days_late=int(days) if isinstance(days, int) else None, stale=stale,
        date_basis=(str(row["date_basis"]) if row.get("date_basis") else None),
        amount=amount, amount_suspect=suspect, open_lines=open_lines, reason=clean_text(reason),
        open_url=url, sources=[m.Source(system=system_of(handle), handle=handle,
                                        label=record_words(handle), open_url=open_url(handle))]
        if isinstance(handle, str) else [])


def late_pos(backend: Any, reader: Any, *, offset: int = 0, limit: int = 25, stale: bool = False
             ) -> tuple[int, list[m.LatePo], Optional[str]]:
    """(every late PO the reader may see that is neither closed nor probably closed, the page of
    them from ``offset``, the views' as-of), all from one transaction. ``stale``: the late orders
    that show no sign of life instead (``operating.page_reads``: the two are complements)."""
    from . import po_closing
    pre = "late_po_stale" if stale else "late_po"
    gone = po_closing.params(backend, reader)
    rows, ids = read(backend, reader, [
        {"name": f"{pre}_count", "params": gone},
        {"name": f"{pre}_list", "params": {**gone, "limit": limit, "offset": offset}},
        {"name": "views_as_of"}], ids=True)
    total = int(rows[f"{pre}_count"][0]["late"])
    built = [r.get("built_at") for r in rows["views_as_of"] if r.get("view") == "purchase_orders"]
    return total, [late_po(r, ids, stale=stale) for r in rows[f"{pre}_list"]], (
        _iso(built[0]) if built else None)




def po_dating(backend: Any, reader: Any) -> m.PoDating:
    """What the late count can judge (``po_dating``): the open purchase orders the reader may
    see, how many nothing dates, how many its mail says arrived unreceived, and how many no
    record settles as open or closed."""
    from . import po_closing
    gone = po_closing.params(backend, reader)
    rows, _ids = read(backend, reader, [{"name": "po_dating", "params": {"closed": gone["closed"]}}])
    row = rows["po_dating"][0]
    d = m.PoDating(open=int(row["open"]), undated=int(row["undated"]),
                   delivered=int(row["delivered"]), status_unknown=int(row["status_unknown"]),
                   ship_only=int(row.get("ship_only") or 0))
    return d.model_copy(update={"words": dating_words(d)})


def dating_words(d: m.PoDating) -> str:
    """The one sentence saying what a late count can judge (every page shows this text)."""
    parts = [f"{d.open - d.undated} of {d.open} open orders have an expected date"]
    if d.undated:
        parts.append(f"{d.undated} have none yet, so they can't be counted late"
                     + (f" ({d.ship_only} with only a ship or ready date from the supplier)"
                        if d.ship_only else ""))
    if d.delivered:
        parts.append(f"{d.delivered} arrived by the supplier's mail with no receipt posted")
    if d.status_unknown:
        parts.append(f"{d.status_unknown} more aren't settled as open or closed")
    return "; ".join(parts) + "."


# ---- the SQL alerts (``operating.pg.alerts``) ---------------------------------------
# Behind ``PLX_ALERTS_SQL=1`` (off: Home, the late list and the briefing read the gap
# inbox as before). On, they read the alerts table through the same door: the guarded
# ``alerts`` view shows an alert only when the reader may read every row it was computed
# from, as the door is at read time (people exclusion, classes and column classes now).
# Only the alert types on for the reader (on by default, or named by one of their own
# watch rules) and routed to them (``briefing.Routing``: their departments or role) are
# listed; a type on but routed elsewhere is counted as other teams'. A type whose rule has
# not finished within ``alerts.STALE_MINUTES`` shows "unavailable since", never old items.

ALERTS_SWITCH = "PLX_ALERTS_SQL"


def alerts_on() -> bool:
    return os.environ.get(ALERTS_SWITCH, "").strip() == "1"


def alert_types(enabled: Sequence[str] = (), *, home: bool = False,
                suggestions: bool = False) -> list[str]:
    """The SQL rules' alert types on for a reader: on by default in the registry or
    switched on by them (``enabled``), and (``home``) reaching My work. A type the
    registry or the API does not know is never asked for (fail closed)."""
    from typing import get_args
    from operating import alert_kinds
    from operating.pg.alerts import RULES
    known = set(get_args(m.EventType))
    out = []
    for name in sorted(RULES):
        if name not in known or alert_kinds.entry(name) is None:
            continue
        if home and not alert_kinds.home(name):
            continue
        if alert_kinds.shown(name, enabled) or (suggestions and alert_kinds.suggested(name)):
            out.append(name)
    return out


def _paged(name: str) -> bool:
    """A rule whose alerts this page path can show (a mail rule's never are: the page
    view has no comms door, so its type is said unavailable here, never "none")."""
    from operating.pg.alerts import RULES
    rule = RULES.get(name)
    return rule is not None and not rule.comms


_QC_HOLD_EVENT_TYPES = frozenset({
    "lot_on_hold", "quality_hold", "quality_hold_aging", "qc_hold", "batch_hold",
})
_QC_HOLD_DEPARTMENTS = ("QUALITY", "QA", "QC", "LAB", "REGULATORY")
_NON_LIVE_OPEN_STATES = frozenset({"nothing_outstanding", "stale", "copy_of_record"})
_NOREPLY_WHY_RE = re.compile(  # guard-ok: RFC/operational automated no-reply addresses filtered out of reply-owed alerts
    r"(?:^|[\s<(\"'])(?:no-?reply|do-?not-?reply|updates|newsletter|notifications?|"
    r"microsoftstore|mailer-daemon|postmaster|bounces?)@",
    re.IGNORECASE,
)
_COS_SYSTEM_RE = re.compile(  # guard-ok: operational system monitoring subjects from cos@petrasoap.com excluded from human reply alerts
    r"\b(?:health|sync|monitor(?:ing)?|digest|cron|pipeline|ci\s+red|merge[- ]class|relay|"
    r"stale\s+views?|unavailable|status\s+report|on\s+staging|storage[- ]finalize|"
    r"gha\s+dispatch|work[- ]routing)\b",
    re.IGNORECASE,
)


def routed(event_type: str, routing: Any) -> bool:
    """Routed to this reader (``briefing.Routing``); unknown routing routes nothing.
    Quality/QC holds route strictly to Quality/QA/QC/Lab/Regulatory, the company owner,
    or Executive/fixture-everything routing -- never broadcast via Portal SUPER_ADMIN/ADMIN
    to general IT or Production staff."""
    from operating import briefing as bf
    spec = bf.EVENT_TYPES.get(event_type)
    routes = getattr(routing, "routes", None)
    if not (spec and callable(routes)):
        return False
    if event_type in _QC_HOLD_EVENT_TYPES:
        if getattr(routing, "everything", False) or getattr(routing, "is_owner", False):
            return True
        depts = {str(d).strip().upper() for d in (getattr(routing, "departments", ()) or ())}
        return bool(depts & (set(_QC_HOLD_DEPARTMENTS) | set(bf.EVERYTHING)))
    depts = spec.get("departments") or ()
    return bool(routes(depts))


import threading as _threading

_HANDLE_SET_TTL_S = 20.0
_CHOICES_TTL_S = 60.0
_PAGE_SQL_CACHE_LOCK = _threading.Lock()
_HANDLE_SET_CACHE: dict[tuple[Any, ...], tuple[float, set[str]]] = {}
_CHOICES_CACHE: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]]]] = {}


def _door_mark_of(backend: Any, reader: Any) -> Optional[str]:
    doors = getattr(backend, "doors", None)
    fn = getattr(doors, "access_mark", None)
    if not callable(fn):
        return None
    try:
        mark = fn(reader)
        return mark if isinstance(mark, str) and mark else None
    except Exception:  # noqa: BLE001
        return None


def _sales_order_non_live_handles(backend: Any, handles: Sequence[Any]) -> set[str]:
    """Batch-read ``biz.sales_orders`` handles whose ``open_state`` is ``nothing_outstanding``,
    ``stale``, or ``copy_of_record`` so list and customer views never surface zombie ``days_late``."""
    clean = [str(h) for h in handles if isinstance(h, str) and h]
    if not clean or backend is None or not getattr(backend, "pg_dsn", None) or not callable(getattr(backend, "pg", None)):
        return set()
    cache_key = (getattr(backend, "pg_dsn", ""), id(backend), "sales_orders_non_live", tuple(sorted(set(clean))))
    now = time.monotonic()
    with _PAGE_SQL_CACHE_LOCK:
        hit = _HANDLE_SET_CACHE.get(cache_key)
        if hit is not None and now - hit[0] < _HANDLE_SET_TTL_S:
            return set(hit[1])
    try:
        from operating.pg import business_views as bv
        pg_fn = getattr(backend, "pg_read", None)
        with (pg_fn() if callable(pg_fn) else backend.pg()).connection() as conn:
            rows = conn.execute(
                f"SELECT handle FROM {bv.SCHEMA}.sales_orders "
                "WHERE handle = ANY(%s) AND open_state IN ('nothing_outstanding', 'stale', 'copy_of_record')",
                (clean,),
            ).fetchall()
        found = {str(r[0]) for r in rows if r and r[0]}
        with _PAGE_SQL_CACHE_LOCK:
            _HANDLE_SET_CACHE[cache_key] = (time.monotonic(), found)
            if len(_HANDLE_SET_CACHE) > 256:
                _HANDLE_SET_CACHE.pop(next(iter(_HANDLE_SET_CACHE)))
        return set(found)
    except Exception:  # guard-ok: best-effort open_state lookup; falls back to row fields
        return set()


def _batches_released_handles(
    backend: Any,
    handles: Sequence[Any],
) -> set[str]:
    """Batch handles whose newest copy's ``quality_status`` in ``ontology.object_values``
    is no longer a hold word (e.g. FileMaker released a batch whose older Portal row still
    said On-Hold). Mirrors ``operating.pg.alerts.LOT_ON_HOLD`` so /quality's holds table
    reconciles with Home Needs."""
    wanted = sorted({str(h) for h in handles if isinstance(h, str) and h})
    if not wanted or not getattr(backend, "pg_dsn", None) or not callable(getattr(backend, "pg", None)):
        return set()
    try:
        from operating.pg.alerts import HOLD_WORDS
        pg_fn = getattr(backend, "pg_read", None)
        with (pg_fn() if callable(pg_fn) else backend.pg()).connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT ON (lg.handle) lg.handle, lower(btrim(v.value)) "
                "FROM biz.lineage lg "
                "CROSS JOIN LATERAL unnest(lg.object_ids) x(oid) "
                "JOIN ontology.object_values v "
                "  ON v.object_id = x.oid AND v.superseded_at IS NULL AND v.property = 'quality_status' "
                "WHERE lg.view = 'batches' AND lg.handle = ANY(%s) AND v.value IS NOT NULL "
                "ORDER BY lg.handle, v.recorded_at::timestamptz DESC, "
                "  lower(btrim(v.value)) = ANY(%s) DESC",
                (wanted, list(HOLD_WORDS)),
            ).fetchall()
        hold_set = {w.lower() for w in HOLD_WORDS}
        return {str(h) for h, qs in rows if isinstance(qs, str) and qs not in hold_set}
    except Exception:  # noqa: BLE001 - fail open to view's own rows on any PG error
        return set()


# purchase_orders.status_reason of a closed order (business_views_supply.CLOSED_BY) in words:
# the one definition (``unjudged_words.CLOSED_WORDS``) every list and page says
from operating.unjudged_words import CLOSED_WORDS as _PO_CLOSED_BY  # noqa: E402


def _sales_order_live_days_late(
    row: Mapping[str, Any],
    non_live_handles: Collection[str] = (),
) -> Optional[int]:
    """Live ``days_late`` for a sales order row, or None when closed, stale, or nothing left to ship."""
    status = str(row.get("status") or "").strip().lower()
    if status and status != "open":
        return None
    if str(row.get("open_state") or "").strip().lower() in _NON_LIVE_OPEN_STATES:
        return None
    handle = row.get("handle")
    if isinstance(handle, str) and handle in non_live_handles:
        return None
    days = row.get("days_late")
    if isinstance(days, bool) or not isinstance(days, (int, Decimal)):
        return None
    val = int(days)
    return val if val > 0 else None


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _purchase_order_live_days_late(
    row: Mapping[str, Any],
    non_live_handles: Collection[str] = (),
    *,
    as_of_day: Optional[date] = None,
) -> Optional[int]:
    """Live ``days_late`` for a purchase order row, or None when closed or verdict is not late.
    Computes live elapsed days against today's business day from ``requested_date`` (or
    ages stored ``days_late`` from ``as_of_day``) so Home, /late, /records, and /po/{id} report
    the exact same days-late count."""
    from operating.pg import business_views as bv
    status = str(row.get("status") or "").strip().lower()
    if status and status != "open":
        return None
    verdict = str(row.get("verdict") or "").strip().lower()
    if verdict and verdict != "late":
        return None
    handle = row.get("handle")
    if isinstance(handle, str) and handle in non_live_handles:
        return None
    days = row.get("days_late")
    if isinstance(days, bool) or not isinstance(days, (int, Decimal)):
        return None
    val = int(days)
    if val <= 0:
        return None
    today_day = bv.today()
    req_day = _as_date(row.get("requested_date"))
    if req_day is not None:
        live = (today_day - req_day).days
        if live > 0:
            return live
    if as_of_day is not None:
        delta = (today_day - as_of_day).days
        if delta > 0:
            return val + delta
    return val


class ReaderScope:
    """What a reader's alerts are chosen by: their last visit, routing and own types."""

    def __init__(self, visit: Optional[str], routing: Any, enabled: Sequence[str],
                 rules: Any = None) -> None:
        self.visit, self.routing, self.enabled = visit, routing, tuple(enabled)
        # (the reader's watch-rule store, its stamp taken before the rules were read):
        # a kept scope is served only while the store's stamp is the same
        self.rules = rules


def _file_stamp(path: Any) -> Any:
    """(size, mtime) of a SQLite store and its write-ahead log (None: absent)."""
    out = []
    for p in (str(path), str(path) + "-wal"):
        try:
            st = os.stat(p)
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


def _rule_types(view: Any, seen: Optional[list] = None) -> list[str]:
    """The alert types the reader's own watch rules name (their signal kinds as types);
    ``seen`` gets (their store, its stamp taken before reading it)."""
    from operating import briefing as bf
    from operating import watchlists as wl
    from .watch import view_context
    ctx = view_context(view)
    if ctx.path is None:
        return []
    if seen is not None:
        seen.append((ctx.path, _file_stamp(ctx.path)))
    out: set[str] = set()
    for rule in wl.WatchStore(ctx.path).rules(ctx.reader):
        spec = rule.get("spec") if isinstance(rule, Mapping) else None
        signal = spec.get("signal") if isinstance(spec, Mapping) else None
        kinds = signal.get("kinds") if isinstance(signal, Mapping) else None
        for kind in kinds if isinstance(kinds, (list, tuple)) else ():
            if isinstance(kind, str):
                out.add(bf.TYPE_OF_KIND.get(kind, kind))
    return sorted(out)


# A reader's scope read once serves the burst of door reads one screen makes (Home: its
# at-risk list, the briefing and each group's next page: 7 queued jobs per visit, 11-18
# walk) for this long; a visit marked seen drops it (``forget_scope``), a change to the
# reader's watch rules (their store's stamp) reads it again.
SCOPE_SECONDS = 5.0
_SCOPES_LOCK = threading.Lock()


def _scopes(backend: Any) -> dict:
    """The scopes kept on ``backend`` (each backend its own: never another's)."""
    with _SCOPES_LOCK:
        got = getattr(backend, "_door_scopes", None)
        if got is None:
            got = {}
            setattr(backend, "_door_scopes", got)
        return got


def _scope_key(reader: Any) -> tuple:
    principals = getattr(getattr(reader, "session", None), "principals", None) or ()
    return (getattr(reader, "key", None), getattr(reader, "mode", None),
            ",".join(sorted(principals)))


def forget_scope(backend: Any, reader: Any) -> None:
    """The reader's kept scope dropped (their visit was just marked seen)."""
    kept = _scopes(backend)
    with _SCOPES_LOCK:
        kept.pop(_scope_key(reader), None)


def reader_scope(backend: Any, reader: Any) -> ReaderScope:
    """``_reader_scope`` kept per reader (key, mode, principals) on ``backend`` for
    ``SCOPE_SECONDS`` while their watch-rule store is unchanged."""
    kept, key = _scopes(backend), _scope_key(reader)
    now = time.monotonic()
    with _SCOPES_LOCK:
        hit = kept.get(key)
    if hit is not None and now - hit[0] <= SCOPE_SECONDS and (
            hit[1].rules is None or _file_stamp(hit[1].rules[0]) == hit[1].rules[1]):
        return hit[1]
    got = _reader_scope(backend, reader)
    with _SCOPES_LOCK:
        kept[key] = (now, got)
        if len(kept) > 512:
            for k in [k for k, v in kept.items() if now - v[0] > SCOPE_SECONDS]:
                kept.pop(k, None)
    return got


_STAFF_ROLE_TO_ROUTING_DEPTS: dict[str, tuple[str, ...]] = {
    "executive": ("EXEC",),
    "owner": ("EXEC",),
    "finance": ("FIN",),
    "finance_ap": ("FIN", "PROC"),
    "purchasing": ("PROC",),
    "quality": ("QUALITY", "QA", "QC"),
    "customer_service": ("ACCTMGMT", "SALES"),
    "production": ("WH", "PROD", "OPS"),
    "warehouse": ("WH", "SHIP", "OPS", "PROD"),
    "operations": ("OPS", "PROD", "WH"),
}


def _enrich_routing_from_staff(backend: Any, reader: Any, routing: Any) -> Any:
    """When an employee's entitlement has no routing departments on record (for example under
    View-As or when Entra department is unmapped/blank) or when ``biz.staff`` identifies a
    company-wide executive leader (e.g. CEO with ``reports_count >= 15`` whose AD department
    is legacy ``IT``), enrich ``routing.departments`` from the org chart (``biz.staff``).
    Never widens Postgres row/column ACLs; only routes already-readable alert categories."""
    from operating import briefing as bf
    if not isinstance(routing, bf.Routing):
        return routing
    # Never alter fixture or non-employee routings.
    if routing.basis in ("fixture", "not_an_employee"):
        return routing
    try:
        from .home_needs import reader_primary_role
        role = reader_primary_role(backend, reader)
    except Exception:  # noqa: BLE001 - best-effort org-chart routing enrichment
        role = None
    if not role:
        return routing
    extra = _STAFF_ROLE_TO_ROUTING_DEPTS.get(role)
    if not extra:
        return routing
    # Always elevate a verified executive leader; for departmental staff, fill in when
    # routing has no departments on record (e.g. no_department_on_record under View-As).
    if role not in ("executive", "owner") and (routing.departments or routing.all_types):
        return routing
    merged = frozenset(routing.departments) | frozenset(extra)
    basis = "employee" if merged else routing.basis
    return bf.Routing(
        departments=merged,
        role=routing.role,
        basis=basis,
        everything=routing.everything,
        is_owner=routing.is_owner,
    )


def _reader_scope(backend: Any, reader: Any) -> ReaderScope:
    """The reader's last visit, routing and watch-rule types, read as the reader. What
    cannot be read fails toward fewer alerts: no rules switch nothing on, the visit unknown
    counts every alert as new. A routing that cannot be read at all (the worker failed or
    timed out, or the routing lookup raised) raises ``PageDoorUnavailable``: never a
    reader routed to nothing, which would read as an empty, complete briefing."""
    from operating import briefing as bf
    from .page_parts import last_visit_of
    from .page_core import CORE_PRIORITY
    worker = getattr(backend, "access_worker", None) or backend.reads

    def job(view: Any) -> ReaderScope:
        try:
            visit = last_visit_of(view)[1]
        except Exception:  # noqa: BLE001 - no visit known
            visit = None
        try:
            routing = view.routing()
        except Exception:  # noqa: BLE001 - unresolved: unavailable, not routed nothing
            return None  # type: ignore[return-value]
        routing = _enrich_routing_from_staff(backend, reader, routing)
        seen: list = []
        # one request: the reader's policy kept for the session (``HostAccess.request``),
        # not decided again outside one at each visit
        request = getattr(getattr(view, "access", None), "request", None)
        try:
            with request() if callable(request) else nullcontext():
                enabled = _rule_types(view, seen)
        except Exception:  # noqa: BLE001 - rules unreadable: only the default-on types
            enabled = []
        return ReaderScope(visit if isinstance(visit, str) else None, routing, enabled,
                           seen[0] if seen else None)
    try:
        got = worker.run(reader, job, timeout=_timeout(worker, reader), priority=CORE_PRIORITY)
    except Exception:  # noqa: BLE001 - nothing known of the reader
        raise PageDoorUnavailable("routing_unread") from None
    if not isinstance(got, ReaderScope):
        raise PageDoorUnavailable("routing_unread")
    return got


def _when(value: Any) -> Optional[str]:
    """A run time in US Eastern words: "Nov 18, 3:07 PM ET"."""
    if not isinstance(value, datetime):
        return None
    from zoneinfo import ZoneInfo
    t = value.astimezone(ZoneInfo("America/New_York"))
    return f"{t:%b} {t.day}, {t:%I:%M %p}".replace(" 0", " ") + " ET"


def runs_state(rows: Sequence[Mapping[str, Any]], now: Optional[datetime] = None
               ) -> dict[str, tuple[bool, Optional[datetime]]]:
    """Per rule (fresh, its last finished run) from ``alert_runs``: fresh when that run is
    within ``alerts.STALE_MINUTES``; a rule with no row: not fresh, never finished."""
    from datetime import timedelta, timezone
    from operating.pg.alerts import RULES, STALE_MINUTES
    now = now or datetime.now(timezone.utc)
    got = {str(r.get("rule")): r.get("ok_at") for r in rows}
    out: dict[str, tuple[bool, Optional[datetime]]] = {}
    for name in RULES:
        ok = got.get(name)
        ok = ok if isinstance(ok, datetime) and _paged(name) else None
        out[name] = (ok is not None and now - ok <= timedelta(minutes=STALE_MINUTES), ok)
    return out


RUNS_SECONDS = 30   # how long the alert rules' freshness is held before it is read again
RUNS_AHEAD_SECONDS = 15   # past this age the next read is started off the request (a request never waits at the 30 s edge)
_RUNS_LOCK = threading.Lock()


def _read_runs(backend: Any) -> Any:
    got: Any = "unread"
    try:
        from operating.pg import business_views as bv
        pool = backend.pg() if getattr(backend, "pg_dsn", None) else None
        if pool is not None:
            with pool.connection() as conn:
                rows = conn.execute(
                    f"SELECT rule, ok_at FROM {bv.SCHEMA}.alert_runs").fetchall()
            state = runs_state([{"rule": r[0], "ok_at": r[1]} for r in rows])
            got = tuple(sorted((name, fresh) for name, (fresh, _ok) in state.items()))
    except Exception:  # noqa: BLE001 - unread: the constant
        got = "unread"
    return got


def _refresh_runs(backend: Any) -> None:
    """The read of the alert runs, kept for the next ``runs_fresh`` (off any request)."""
    try:
        got = _read_runs(backend)
        with _RUNS_LOCK:
            backend.__dict__["_runs_fresh"] = (time.monotonic(), got)
    finally:
        with _RUNS_LOCK:
            backend.__dict__["_runs_ahead"] = False


def runs_fresh(backend: Any) -> Any:
    """Which alert rules are current now (``alerts.STALE_MINUTES``), as one value for a kept
    screen's inputs: when the rules stop running it changes, so a Home, briefing or sidebar
    kept from before is read again (and says unavailable) instead of being served as current.
    Read from the alert runs on the backend's Postgres pool, held ``RUNS_SECONDS``, and read
    again off the request once the held one is ``RUNS_AHEAD_SECONDS`` old (the answer is
    never older than ``RUNS_SECONDS``: a request that finds it that old reads it itself);
    a pool or table that cannot be read gives one constant ("unread"): the screens then
    stand on the read's own stale check (``alerts_stale``) as before."""
    now = time.monotonic()
    with _RUNS_LOCK:
        held = backend.__dict__.get("_runs_fresh")
        if held is not None and now - held[0] < RUNS_SECONDS:
            if now - held[0] >= RUNS_AHEAD_SECONDS and not backend.__dict__.get("_runs_ahead"):
                backend.__dict__["_runs_ahead"] = True
                threading.Thread(target=_refresh_runs, args=(backend,), daemon=True,
                                 name="alert-runs-ahead").start()
            return held[1]
    got = _read_runs(backend)
    with _RUNS_LOCK:
        backend.__dict__["_runs_fresh"] = (now, got)
    return got


def alerts_stale(label: str, since: Optional[datetime]) -> Any:
    from .errors import UserFacing
    when = _when(since)
    return UserFacing("alerts_stale", f"{label} are unavailable" + (
        f" since {when}" if when else "") + ": their check has not run on the current data. "
        "They show again after its next run.", 404)


def open_po_ids(backend: Any, reader: Any, limit: int) -> list[str]:
    """The record ids of the open purchase orders this reader may see, late first then newest
    (``open_po_list``), at most ``limit``: the warm-up's pages."""
    rows, ids = read(backend, reader, [{"name": "open_po_list", "params": {"limit": limit}}],
                     ids=True)
    out = []
    for r in rows["open_po_list"]:
        rec = ids.get(r.get("handle"))
        if rec and rec.get("object_type") == "PurchaseOrder" and rec.get("object_id"):
            out.append(str(rec["object_id"]))
    return list(dict.fromkeys(out))


def alert_late_pos(backend: Any, reader: Any, *, offset: int = 0, limit: int = 25,
                   stale: bool = False) -> tuple[int, list[m.LatePo], Optional[str]]:
    """``late_pos`` from the po_late alerts: the alert joined to its order's guarded row;
    as of the rule's last finished run. Its rule not run within two refresh cycles:
    ``alerts_stale`` (raised), never the old list. Closed orders are in neither list;
    ``stale``: the ones that show no sign of life (``late_pos``)."""
    from . import po_closing
    pre = "alerts_late_po_stale" if stale else "alerts_late_po"
    gone = po_closing.params(backend, reader)
    rows, ids = read(backend, reader, [
        {"name": f"{pre}_count", "params": gone},
        {"name": f"{pre}_list", "params": {**gone, "limit": limit, "offset": offset}},
        {"name": "alert_runs"}], ids=True)
    fresh, ok = runs_state(rows["alert_runs"]).get("po_late", (False, None))
    if not fresh:
        raise alerts_stale("Late purchase orders", ok)
    total = int(rows[f"{pre}_count"][0]["late"])
    return total, [late_po(r, ids, stale=stale) for r in rows[f"{pre}_list"]], _iso(ok)


def _drop_reply_alert(row: Mapping[str, Any], *, now: Optional[datetime] = None) -> bool:
    """True when a ``needs_my_reply`` / ``reply_owed`` alert row is stale (>14 days) or an
    automated Microsoft / Teams / Planner / noreply / system notification, OR when an open
    order or purchase-order alert is a multi-year legacy ERP artifact (>365 days) that must
    not pollute active Home or Alerts queues."""
    from operating.pg.alerts import (
        REPLY_ALERT_NAMES,
        is_below_demand_drop_floor,
        is_filtered_reply_alert,
        is_legacy_stale_order_alert,
    )
    rule = str(row.get("rule") or "").strip().lower()
    kind = str(row.get("kind") or "").strip().lower()
    why = str(row.get("why") or "")
    if rule in REPLY_ALERT_NAMES or kind in REPLY_ALERT_NAMES:
        if _NOREPLY_WHY_RE.search(why):
            return True
        hay = f"{why} {row.get('subject') or ''}"
        if "cos@petrasoap.com" in hay.lower() and _COS_SYSTEM_RE.search(hay):
            return True
    if is_filtered_reply_alert(
        rule=row.get("rule"),
        kind=row.get("kind"),
        since=row.get("since") or row.get("first_seen"),
        text=why,
        subject=row.get("subject") or "",
        now=now,
    ):
        return True
    if is_below_demand_drop_floor(rule=rule, kind=kind, text=why):
        return True
    return is_legacy_stale_order_alert(
        rule=row.get("rule"),
        kind=row.get("kind"),
        since=row.get("since"),
        text=why,
        now=now,
    )


def _filter_reply_rows(
    rows: Sequence[Mapping[str, Any]],
    counts: Optional[dict[str, int]] = None,
    *,
    now: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Drop stale (>14 days) or automated ``needs_my_reply`` / ``reply_owed`` alert rows
    and adjust per-rule counts accordingly."""
    kept: list[dict[str, Any]] = []
    for row in rows:
        if _drop_reply_alert(row, now=now):
            if counts is not None:
                rule = str(row.get("rule") or "")
                if rule in counts:
                    counts[rule] = max(0, counts[rule] - 1)
            continue
        kept.append(dict(row))
    return kept


def alert_home(backend: Any, reader: Any, *, limit: int = 25
               ) -> tuple[int, list[m.LatePo], Optional[str], list[m.AtRisk],
                          dict[str, Optional[datetime]], int, int]:
    """Home's late POs (``alert_late_pos``) and its at-risk list (the open alerts of the
    home types other than late POs routed to the reader) in ONE
    read through the door (one transaction) after the reader's scope: two door reads
    queued one after the other on the access workers cost Home 0.3-0.8 s each warm (11-18
    walk). (late total, the first ``limit`` late, as of, at risk, the stale home types, how many
    open alerts of the at-risk types the reader may read in all: the list is its first
    ``limit``, and how many late orders show no sign of life: counted here, listed on the late
    list).
    The late POs' rule not current: ``alerts_stale`` (raised), never the old list."""
    scope = reader_scope(backend, reader)
    types = [t for t in alert_types(scope.enabled, home=True)
             if t != "po_late" and routed(t, scope.routing)]
    from . import po_closing
    gone = po_closing.params(backend, reader)
    reads: list[dict[str, Any]] = [
        {"name": "alerts_late_po_count", "params": gone},
        {"name": "alerts_late_po_list", "params": {**gone, "limit": limit, "offset": 0}},
        {"name": "alerts_late_po_stale_count", "params": gone},
        {"name": "alert_runs"}]
    if types:
        reads += [{"name": "alerts_count", "params": {"rules": ",".join(types),
                                                      "closed": gone["closed"]}},
                  {"name": "alerts_open", "params": {"rules": ",".join(types),
                                                     "closed": gone["closed"],
                                                     "limit": limit, "offset": 0}}]
    rows, ids = read(backend, reader, reads, ids=True)
    runs = runs_state(rows["alert_runs"])
    fresh, ok = runs.get("po_late", (False, None))
    if not fresh:
        raise alerts_stale("Late purchase orders", ok)
    total = int(rows["alerts_late_po_count"][0]["late"])
    late = [late_po(r, ids) for r in rows["alerts_late_po_list"]]
    counts_by_rule = {str(r["rule"]): int(r["open"]) for r in rows.get("alerts_count", ())}
    open_rows = _filter_reply_rows(rows.get("alerts_open", []), counts_by_rule)
    risk = []
    for row in open_rows:
        oid, _otype, url, sources = _alert_ref(row, ids)
        risk.append(m.AtRisk(object_id=oid, label=alert_label(row), kind=str(row.get("kind")),
                             reason=clean_text(row.get("why") or "", strip_email_noise=True),
                             open_url=url, sources=sources))
    # as the briefing's: a mail type is never paged here (its group says unavailable), so
    # it never holds Home in "refreshing" (live 11-21: needs_my_reply kept Home's
    # "Refreshing" on for good and the app polled /api/home every few seconds)
    stale = {t: runs.get(t, (False, None))[1] for t in types
             if _paged(t) and not runs.get(t, (False, None))[0]}
    risk_total = sum(counts_by_rule.values())
    return (total, late, _iso(ok), risk, stale, max(risk_total, len(risk)),
            int(rows["alerts_late_po_stale_count"][0]["late"]))


def late_suppliers(backend: Any, reader: Any, *, limit: int = 10
                   ) -> tuple[int, list[tuple[str, int]], int]:
    """The sidebar's late POs: (every late PO the reader may see, the ``limit`` suppliers
    with the most of them as (name, count) most first, how many suppliers have one), in one
    transaction; under ``PLX_ALERTS_SQL`` from the po_late alerts as Home reads them (the
    rule not current: ``alerts_stale``, raised, never an old count)."""
    alerts = alerts_on()
    count, by = (("alerts_late_po_count", "alerts_late_po_suppliers") if alerts
                 else ("late_po_count", "late_po_suppliers"))
    from . import po_closing
    gone = po_closing.params(backend, reader)
    reads: list[dict[str, Any]] = [{"name": count, "params": gone},
                                   {"name": by, "params": {**gone, "limit": limit}}]
    if alerts:
        reads.append({"name": "alert_runs"})
    rows, _ids = read(backend, reader, reads)
    if alerts:
        fresh, ok = runs_state(rows["alert_runs"]).get("po_late", (False, None))
        if not fresh:
            raise alerts_stale("Late purchase orders", ok)
    got = rows[by]
    return (int(rows[count][0]["late"]),
            [(str(r["supplier"]), int(r["late"])) for r in got],
            int(got[0]["suppliers"]) if got else 0)


def _alert_ref(row: Mapping[str, Any], ids: Mapping[str, Mapping[str, str]]
               ) -> tuple[str, str, str, list[m.Source]]:
    """(object id, object type, open url, sources) of an alert's record."""
    handle = str(row.get("handle") or "")
    rec = ids.get(handle)
    otype = str(rec["object_type"]) if rec else ""
    oid = str(rec["object_id"]) if rec else handle
    url = record_url(row.get("record_table"), handle, otype, oid if rec else "")
    return oid, otype, url, [m.Source(system=system_of(handle), handle=handle,
                                      label=record_words(handle), open_url=open_url(handle))]


def _subject(row: Mapping[str, Any], otype: str) -> str:
    """The alerted record's own name ("BE FIT NOW", "106001"); without one (a record this
    reader may not see in ``records``) its kind in words ("Purchase order"), never the
    source system's table words ("BC production", "Portal customer")."""
    name = clean_subject(row.get("subject") or "", max_len=200)
    if name:
        return name
    if otype:
        return clean_enum(otype, "object_type") or (
            re.sub(r"(?<=[a-z])(?=[A-Z])", " ", otype).lower().capitalize()
        )
    return record_words(str(row.get("handle") or ""))


def alert_label(row: Mapping[str, Any]) -> str:
    from operating import alert_kinds
    rule = str(row.get("rule") or "")
    entry = alert_kinds.entry(rule) or {}
    return clean_alert_label(
        rule,
        entry.get("label") or alert_kinds.kind_label(str(row.get("kind") or "")),
        row.get("kind"),
    )


def alerts_read(backend: Any, reader: Any, types: Sequence[str], *, limit: int = 25,
                offset: int = 0, counted: Sequence[str] = ()
                ) -> tuple[dict[str, int], list[dict[str, Any]], dict[str, dict[str, str]],
                           dict[str, tuple[bool, Optional[datetime]]]]:
    """(open alerts per type of ``types`` + ``counted``, the page of ``types``' oldest
    first, the record each opens, each rule's (fresh, last finished run)), in one
    transaction; a stale rule's alerts are neither counted nor listed (the read itself
    leaves them out). Nothing asked: only the runs are read."""
    counts, rows, ids, runs, _impact = alerts_read_with_impact(
        backend, reader, types, limit=limit, offset=offset, counted=counted)
    return counts, rows, ids, runs


IMPACT_ROWS = 3   # the biggest alerts of one Financials kind Home lists (app: its section)


def alerts_read_with_impact(backend: Any, reader: Any, types: Sequence[str], *, limit: int = 25,
                            offset: int = 0, counted: Sequence[str] = (),
                            impact: Sequence[str] = (), impact_rows: int = IMPACT_ROWS
                            ) -> tuple[dict[str, int], list[dict[str, Any]],
                                       dict[str, dict[str, str]],
                                       dict[str, tuple[bool, Optional[datetime]]],
                                       list[dict[str, Any]]]:
    """``alerts_read`` and, in the same transaction, the ``impact`` types' biggest
    ``impact_rows`` open alerts each (money impact first: ``alerts_impact_top``)."""
    from . import po_closing
    closed = po_closing.closed_param(backend)
    reads: list[dict[str, Any]] = [{"name": "alert_runs"}]
    every = list(dict.fromkeys([*types, *counted, *impact]))
    if every:
        reads.append({"name": "alerts_count", "params": {"rules": ",".join(every),
                                                         "closed": closed}})
    if types:
        reads.append({"name": "alerts_open", "params": {"rules": ",".join(types),
                                                        "closed": closed,
                                                        "limit": limit, "offset": offset}})
    if impact:
        reads.append({"name": "alerts_impact_top", "params": {"rules": ",".join(impact),
                                                              "limit": impact_rows}})
    rows, ids = read(backend, reader, reads, ids=bool(types or impact))
    counts = {str(r["rule"]): int(r["open"]) for r in rows.get("alerts_count", ())}
    open_rows = _filter_reply_rows(rows.get("alerts_open", []), counts)
    return (counts, open_rows, ids, runs_state(rows["alert_runs"]),
            rows.get("alerts_impact_top", []))


_WHY_DAYS_LATE_RE = re.compile(
    r"\b(\d{1,5})\s+days?\s+(?:late|past\s+due|overdue)\b",
    re.IGNORECASE,
)


def _alert_days_late(row: Mapping[str, Any], rule: str, summary: str) -> Optional[int]:
    """Extract days late for an alert row from its joined ``days_late`` column, ``days``
    field, summary wording, or ``since`` date (for lateness rules)."""
    status = str(row.get("status") or "").strip().lower()
    if (status and status != "open") or str(row.get("open_state") or "").strip().lower() in _NON_LIVE_OPEN_STATES:
        return None
    for key in ("days_late", "days"):
        val = row.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    found = _WHY_DAYS_LATE_RE.search(summary)
    if found:
        n = int(found.group(1))
        if n > 0:
            return n
    if rule in ("po_late", "customer_order_late", "so_late"):
        since = row.get("since")
        since_day: Optional[date] = None
        if isinstance(since, datetime):
            since_day = since.date()
        elif isinstance(since, date):
            since_day = since
        elif isinstance(since, str) and len(since) >= 10:
            try:
                since_day = date.fromisoformat(since[:10])
            except ValueError:
                since_day = None
        if since_day is not None:
            delta = (date.today() - since_day).days
            if delta > 0:
                return delta
    return None


_PO_LATE_WHY_RE = re.compile(
    r"\b(\d+)\s+days?\s+(past\s+its\s+requested\s+date\s+of\s+([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}))"
)


def _reconcile_po_late_summary(rule: str, summary: str) -> tuple[str, Optional[int]]:
    """Age a snapshot ``po_late`` alert summary's days-late count to today's business day
    so Home Needs and Alerts match the live PO page."""
    if rule != "po_late" or not summary:
        return summary, None
    match = _PO_LATE_WHY_RE.search(summary)
    if not match:
        return summary, None
    try:
        from operating.pg import business_views as bv
        req_day = datetime.strptime(match.group(3), "%b %d, %Y").date()
        live = (bv.today() - req_day).days
    except ValueError:
        return summary, None
    if live <= 0:
        return summary, None
    old = int(match.group(1))
    if live == old:
        return summary, live
    unit = "day" if live == 1 else "days"
    updated = summary[:match.start()] + f"{live} {unit} {match.group(2)}" + summary[match.end():]
    return updated, live


def alert_item(row: Mapping[str, Any], ids: Mapping[str, Mapping[str, str]], rank: int,
               last_visit: Optional[str]) -> m.BriefingItem:
    """One open alert as a briefing item (Watching lists and counts these)."""
    from operating import alert_kinds
    from operating.briefing import NEXT_ACTIONS
    oid, otype, url, sources = _alert_ref(row, ids)
    rule = str(row.get("rule"))
    # the kind's own next step (the one the briefing's items carry); a kind without one
    # keeps the plain step
    step = NEXT_ACTIONS.get(rule) or ("Open the record and check it.", rule)
    seen = _iso(row.get("first_seen"))
    since = _iso(row.get("since"))
    new = bool(seen and (last_visit is None or seen > last_visit))
    basis_seen = since if (since and (seen is None or since[:10] < seen[:10])) else seen
    summary = clean_text(row.get("why") or "", strip_email_noise=True)
    summary, live_po_days = _reconcile_po_late_summary(rule, summary)
    days = live_po_days if live_po_days is not None else _alert_days_late(row, rule, summary)
    supplier = clean_text(row.get("supplier") or "") if row.get("supplier") else None
    return m.BriefingItem(
        rank=rank, id=f"alert:{rule}:{row.get('handle')}:{row.get('topic') or ''}",
        event_type=rule, label=alert_label(row), evidence="live", object_id=oid,
        object_type=otype, subject_label=_subject(row, otype),
        counterpart=supplier or None,
        summary=summary,
        next_action=m.NextAction(text=clean_text(step[0]), rule=step[1]),
        days=days,
        new_since_visit=new, new_this_generation=new, alert_kind=alert_kinds.kind_of(rule),
        default_on=alert_kinds.default_on(rule), home=alert_kinds.home(rule),
        section=alert_kinds.section(rule), first_seen=basis_seen, open_url=url, sources=sources)


# what each money impact is, in the words a row says it with (``amount_basis``)
IMPACT_BASIS = {"price_below_cost": "below_cost", "customer_price_drop": "price_drop"}


def _impact_item(row: Mapping[str, Any], ids: Mapping[str, Mapping[str, str]], rank: int,
                 last_visit: Optional[str]) -> m.BriefingItem:
    """One open alert of a Financials type as a briefing item with its money impact (the
    amount, in the currency of its own lines; none when the impact could not be worked out)."""
    item = alert_item(row, ids, rank, last_visit)
    impact, cur = row.get("impact"), row.get("cur")
    if impact is not None and cur:
        item.amount = m.Money(amount=f"{Decimal(str(impact)):.2f}", currency=str(cur))
        item.amount_basis = IMPACT_BASIS.get(item.event_type)
    return item


SUGGESTION_ALERTS_READ = 500   # open alerts read for the suggestion cards (the page cap)


def _suggestion_record_owners(
    backend: Any,
    po_handles: Sequence[str],
    so_handles: Sequence[str],
) -> Optional[dict[str, str]]:
    """Batch-load ERP record owners (``purchase_orders.purchaser`` and
    ``sales_orders.salesperson``) for suggestion alert handles.

    Returns ``None`` on a database/lookup failure (or when handles need verification and no
    Postgres pool is available) so callers fail closed instead of treating unverified rows as
    unassigned."""
    uniq_po = list(dict.fromkeys(str(h) for h in po_handles if h))
    uniq_so = list(dict.fromkeys(str(h) for h in so_handles if h))
    if not uniq_po and not uniq_so:
        return {}
    pool_fn = getattr(backend, "pg", None)
    if not callable(pool_fn) or not getattr(backend, "pg_dsn", None):
        return None
    try:
        from operating.pg import business_views as bv
        owners: dict[str, str] = {}
        with pool_fn().connection() as conn:
            if uniq_po:
                for h, purchaser in conn.execute(
                    f"SELECT handle, COALESCE(purchaser, '') FROM {bv.SCHEMA}.purchase_orders "
                    "WHERE handle = ANY(%s)",
                    (uniq_po,),
                ).fetchall():
                    if h:
                        owners[str(h)] = str(purchaser or "").strip()
            if uniq_so:
                for h, sp in conn.execute(
                    f"SELECT handle, COALESCE(salesperson, '') FROM {bv.SCHEMA}.sales_orders "
                    "WHERE handle = ANY(%s)",
                    (uniq_so,),
                ).fetchall():
                    if h:
                        owners[str(h)] = str(sp or "").strip()
        return owners
    except Exception:  # noqa: BLE001 - fail closed when ownership lookup cannot complete
        return None


def alert_suggestion_items(backend: Any, reader: Any, types: Collection[str], *,
                           limit: int = SUGGESTION_ALERTS_READ) -> dict[str, Any]:
    """The open alerts of ``types`` (the suggestion kinds' event types) on for the reader
    and routed to them, as briefing items (``alert_item`` dumped), oldest first, for the
    suggestion cards: the same alerts Home lists, so each card lands on a row Home shows.
    For real staff (non-fixture), strictly narrows routed alerts by operational draft
    ownership (PO purchaser / Purchasing buyers for late-PO chases; Finance / Sales owners
    for margin reviews; Sales / CS for customer order updates) so admins, executives, IT,
    and unrelated staff never receive another team's drafts in their personal ``Needs you``.
    ``status`` "read" or "unavailable" (a failed scope or read: never an empty, complete
    list); ``complete`` only when every asked type is current and every open alert was
    read; ``as_of`` the oldest last finished run among them. A type the registry or the
    API does not know is never asked for (``alert_types``)."""
    from .home_needs import (
        _SUGGESTION_CUSTOMER_RULES,
        _SUGGESTION_MARGIN_RULES,
        _SUGGESTION_PO_RULES,
        is_fixture_routing,
        reader_suggestion_ownership,
        suggestion_row_owned_by_reader,
    )
    try:
        scope = reader_scope(backend, reader)
    except PageDoorUnavailable:
        return {"status": "unavailable", "items": [], "complete": False}
    wanted = set(types)
    is_fixture = is_fixture_routing(scope.routing, reader)
    ownership = reader_suggestion_ownership(backend, reader, is_fixture=is_fixture)
    base_routed = [
        t for t in alert_types(scope.enabled, suggestions=True)
        if t in wanted and routed(t, scope.routing)
    ]
    if ownership is not None:
        # Strictly narrow routed suggestion types by operational draft ownership (never widen
        # past ``routed(t, scope.routing)`` and stay consistent with ``suggestion_row_owned_by_reader``).
        asked = []
        for t in base_routed:
            if t in _SUGGESTION_PO_RULES:
                if ownership["purchasing"] or ownership.get("po_tokens"):
                    asked.append(t)
            elif t in _SUGGESTION_MARGIN_RULES:
                if ownership["finance_margin"]:
                    asked.append(t)
            elif t in _SUGGESTION_CUSTOMER_RULES:
                if ownership["customer_sales"]:
                    asked.append(t)
    else:
        asked = base_routed
    # a type this page path cannot show (a mail rule: no comms door here) is said unavailable,
    # never counted as none
    unavailable = [t for t in asked if not _paged(t)]
    mine = [t for t in asked if _paged(t)]
    if not mine:
        return {"status": "read", "items": [], "complete": not unavailable, "as_of": None,
                "unavailable_types": unavailable}
    try:
        counts, rows, ids, runs = alerts_read(backend, reader, mine, limit=limit)
    except PageDoorUnavailable:
        return {"status": "unavailable", "items": [], "complete": False}
    counts = dict(counts)
    rows = _filter_reply_rows(rows, counts)
    if ownership is not None and rows:
        po_handles = list(dict.fromkeys(
            str(r["handle"]) for r in rows
            if r.get("handle") and str(r.get("rule") or "").lower() in _SUGGESTION_PO_RULES
        ))
        so_handles = list(dict.fromkeys(
            str(r["handle"]) for r in rows
            if r.get("handle") and str(r.get("rule") or "").lower() in (
                _SUGGESTION_MARGIN_RULES | _SUGGESTION_CUSTOMER_RULES
            )
        ))
        rec_owners = _suggestion_record_owners(backend, po_handles, so_handles)
        if rec_owners is None:
            return {"status": "unavailable", "items": [], "complete": False}
        filtered: list[dict[str, Any]] = []
        removed_by_rule: dict[str, int] = {}
        for r in rows:
            rule = str(r.get("rule") or "").lower()
            handle = str(r.get("handle") or "")
            if handle and handle in rec_owners and suggestion_row_owned_by_reader(rule, rec_owners[handle], ownership):
                filtered.append(r)
            elif not handle and rule in _SUGGESTION_MARGIN_RULES and ownership.get("finance_all"):
                filtered.append(r)
            else:
                removed_by_rule[rule] = removed_by_rule.get(rule, 0) + 1
        for rule, removed in removed_by_rule.items():
            if rule in counts:
                counts[rule] = max(0, counts[rule] - removed)
        rows = filtered
    items = [alert_item(r, ids, i + 1, scope.visit).model_dump(mode="json")
             for i, r in enumerate(rows)]
    current = all(runs.get(t, (False, None))[0] for t in mine)
    return {"status": "read", "items": items,
            "rank_basis": "business impact first, then the oldest open alert",
            "complete": current and not unavailable
            and sum(counts.get(t, 0) for t in mine) <= len(rows),
            "unavailable_types": unavailable,
            "as_of": _oldest({t: runs.get(t, (False, None))[1] for t in mine})}


def _oldest(times: Mapping[str, Optional[datetime]]) -> Optional[str]:
    known = [t for t in times.values() if isinstance(t, datetime)]
    return _iso(min(known)) if known else None


def alert_briefing(backend: Any, reader: Any, *, since_visit: bool = False,
                   top: int = 7) -> m.Briefing:
    """The briefing (Home's counts and Watching) from the alerts table: every type on for
    the reader and routed to them, counted per type (as of its rule's last finished run);
    the oldest ``top`` one by one; a type not current is a group saying "unavailable
    since", with no items; types on but routed elsewhere counted as other teams'. A failed
    read is ``unavailable``, never an empty briefing."""
    from operating import alert_kinds
    try:
        scope = reader_scope(backend, reader)
    except PageDoorUnavailable:
        return m.Briefing(status="unavailable", count=0, new_since_visit=0,
                          since_visit=since_visit, other_teams=0, rank_basis="",
                          routing_basis="", complete=False, digest_preview="")
    on = alert_types(scope.enabled)
    mine = [t for t in on if routed(t, scope.routing)]
    others = [t for t in on if t not in mine and _paged(t)]
    # the types the registry gathers into a Home section (Financials) are counted and their
    # biggest few read by money impact; the oldest-first top items are the others'
    sectioned = [t for t in mine if _paged(t) and alert_kinds.section(t)]
    try:
        counts, rows, ids, runs, biggest = alerts_read_with_impact(
            backend, reader, [t for t in mine if _paged(t) and t not in sectioned],
            limit=top, counted=[*others, *sectioned], impact=sectioned)
    except PageDoorUnavailable:
        return m.Briefing(status="unavailable", count=0, new_since_visit=0,
                          since_visit=since_visit, other_teams=0, rank_basis="",
                          routing_basis="", complete=False, digest_preview="")
    counts = dict(counts)
    rows = _filter_reply_rows(rows, counts)
    items = [alert_item(r, ids, i + 1, scope.visit) for i, r in enumerate(rows)]
    # a gathered type counts and lists only while its rule is current, like every other
    items += [_impact_item(r, ids, len(items) + i + 1, scope.visit)
              for i, r in enumerate(biggest) if runs.get(str(r.get("rule")), (False, None))[0]]
    if since_visit:
        items = [i for i in items if i.new_since_visit]
    # a paged type not current: the briefing is refreshing (a mail type is never paged
    # here: its group says unavailable, it does not hold the briefing in "refreshing")
    stale = {t: runs.get(t, (False, None))[1] for t in mine
             if _paged(t) and not runs.get(t, (False, None))[0]}
    groups = []
    for t in mine:
        fresh, ok = runs.get(t, (False, None))
        n = counts.get(t, 0) if fresh else 0
        if fresh and not n:
            continue
        groups.append(m.BriefingGroup(
            event_type=t, label=alert_label({"rule": t}), count=n,
            section=alert_kinds.section(t),
            in_top=sum(1 for i in items if i.event_type == t),
            new_since_visit=sum(1 for i in items if i.event_type == t and i.new_since_visit),
            acknowledged=0, as_of=_iso(ok) if fresh else None, unavailable=not fresh,
            unavailable_since=None if fresh else _iso(ok)))
    mine_counts = {t: n for t, n in counts.items() if t in mine}
    total = sum(mine_counts.values())
    as_of = [ok for t in mine if runs.get(t, (False, None))[0]
             for ok in [runs[t][1]] if ok is not None]
    return m.Briefing(
        status="read", count=total, new_since_visit=sum(1 for i in items if i.new_since_visit),
        since_visit=since_visit, other_teams=sum(n for t, n in counts.items() if t in others),
        late_total=mine_counts.get("po_late", 0)
        if ("po_late" in mine and runs.get("po_late", (False, None))[0]) else None,
        home_count=sum(n for t, n in mine_counts.items() if alert_kinds.needs_you(t)),
        watching_count=sum(n for t, n in mine_counts.items() if not alert_kinds.home(t)),
        rank_basis="oldest first", routing_basis="every alert type on for you, routed to "
        "your departments, that you may read (routing: "
        f"{clean_enum(getattr(scope.routing, 'basis', '') or 'unknown', 'routing_basis')})",
        last_visit=scope.visit,
        as_of=_iso(min(as_of)) if as_of else None,
        complete=not stale, refreshing=bool(stale), checked_on=_oldest(stale),
        more=total > len(items), items=items, groups=groups, digest_preview="")


def alert_briefing_items(backend: Any, reader: Any, event_type: str, *, offset: int = 0,
                         limit: int = 25) -> m.BriefingItems:
    """One type's open alerts a page at a time; a type not on for the reader or not routed
    to them: none. A failed read: ``alerts_not_read`` (raised); a type not current:
    ``alerts_stale`` (raised), never its old items."""
    from .briefs import alerts_not_read
    try:
        scope = reader_scope(backend, reader)
    except PageDoorUnavailable:
        raise alerts_not_read() from None
    if event_type not in alert_types(scope.enabled) or not routed(event_type, scope.routing):
        return m.BriefingItems(event_type=event_type, total=0, offset=offset)
    try:
        counts, rows, ids, runs = alerts_read(
            backend, reader, [event_type] if _paged(event_type) else [], limit=limit,
            offset=offset)
    except PageDoorUnavailable:
        raise alerts_not_read() from None
    fresh, ok = runs.get(event_type, (False, None))
    if not fresh:
        raise alerts_stale(alert_label({"rule": event_type}), ok)
    counts = dict(counts)
    rows = _filter_reply_rows(rows, counts)
    total = counts.get(event_type, 0)
    return m.BriefingItems(event_type=event_type, total=total, offset=offset,
                           items=[alert_item(r, ids, offset + i + 1, scope.visit)
                                  for i, r in enumerate(rows)],
                           more=offset + len(rows) < total)


def alert_briefing_groups_items(
    backend: Any, reader: Any, event_types: Sequence[str], *, page_size: int = 500
) -> tuple[list[m.BriefingItem], list[str]]:
    """Fetch open alerts for ALL requested ``event_types`` in a single door transaction
    (paginated only when total exceeds ``page_size``), returning ``(items, stale_types)``.
    Enforces the exact same ``reader_scope``, ``alert_types``, ``routed``, ``_paged``,
    ``runs_state`` freshness, and ``_filter_reply_rows`` rules as ``alert_briefing_items``."""
    from .briefs import alerts_not_read
    try:
        scope = reader_scope(backend, reader)
    except PageDoorUnavailable:
        raise alerts_not_read() from None
    enabled = set(alert_types(scope.enabled))
    allowed = [t for t in dict.fromkeys(event_types) if t in enabled and routed(t, scope.routing)]
    if not allowed:
        return [], []
    paged = [t for t in allowed if _paged(t)]
    items: list[m.BriefingItem] = []
    stale_types: list[str] = []
    offset = 0
    while True:
        try:
            counts, rows, ids, runs = alerts_read(
                backend, reader, paged, limit=page_size, offset=offset)
        except PageDoorUnavailable:
            raise alerts_not_read() from None
        if offset == 0:
            stale_types = [t for t in allowed if not runs.get(t, (False, None))[0]]
        fresh_set = {t for t in allowed if runs.get(t, (False, None))[0]}
        counts = dict(counts)
        rows = _filter_reply_rows(rows, counts)
        for i, r in enumerate(rows):
            if str(r.get("rule") or "") in fresh_set:
                items.append(alert_item(r, ids, offset + i + 1, scope.visit))
        total_paged = sum(counts.get(t, 0) for t in paged if t in fresh_set)
        if not rows or len(rows) < page_size or offset + len(rows) >= total_paged:
            break
        offset += len(rows)
    return items, stale_types


# ---- the one search box ---------------------------------------------------------------

SEARCH_TYPES = {"customer": "Customer", "chain": "Chain", "supplier": "Supplier",
                "staff": "Person",
                "sales_order": "SalesOrder", "purchase_order": "PurchaseOrder",
                "product": "Product", "batch": "Batch", "assembly_order": "AssemblyOrder",
                "sales_invoice": "SalesInvoice",
                "supplier_invoice": "SupplierInvoice", "shipment": "Shipment",
                "receipt": "Receipt", "lot": "Lot", "credit_note": "SalesCreditMemo",
                "purchase_credit_note": "PurchaseCreditMemo",
                "purchase_invoice": "PurchaseInvoice"}
_SYSTEMS = {"bc": "BC", "fm": "FileMaker", "filemaker": "FileMaker", "mc": "MC",
            "api": "Portal", "portal": "Portal", "sage": "Sage", "vmc": "VMC"}
_EFT_NAME_RE = re.compile(r"(?:\(\s*EFT\s*\)|-\s*EFT)\s*$", re.IGNORECASE)


def is_eft_payment_vendor(name: Any) -> bool:
    """Whether a supplier name carries the EFT payment-vendor suffix (``(EFT)`` or ``- EFT``)."""
    return isinstance(name, str) and bool(_EFT_NAME_RE.search(name))


def _systems_label(source_systems: Any) -> Optional[str]:
    """Comma-separated source systems as a concise slash-joined label (e.g. ``BC/Portal``)."""
    if not isinstance(source_systems, str) or not source_systems.strip():
        return None
    parts: list[str] = []
    for raw in source_systems.split(","):
        key = raw.strip().lower()
        if not key:
            continue
        label = _SYSTEMS.get(key, raw.strip().title())
        if label not in parts:
            parts.append(label)
    return "/".join(parts) or None


def supplier_role_label(name: Any, *, blocked: Any = None, source_systems: Any = None,
                        currency: Any = None, include_currency: bool = False) -> str:
    """Clear supplier role derived strictly from record fields: EFT payment vendor vs
    purchasing vendor (or blocked supplier), with source systems and optional currency."""
    if is_eft_payment_vendor(name):
        role = "Payment vendor (EFT)"
    elif isinstance(blocked, str) and blocked.strip():
        role = "Supplier (blocked)"
    else:
        role = "Purchasing vendor"
    parts = [role]
    systems = _systems_label(source_systems)
    if systems:
        parts.append(systems)
    if include_currency and isinstance(currency, str) and currency.strip():
        parts.append(currency.strip())
    return " · ".join(parts)


def account_url(kind: str, handle: Optional[str] = None, chain: Optional[str] = None,
                record: Optional[str] = None) -> str:
    if kind == "chain":
        return f"/account?kind=chain&chain={quote(chain or '', safe='')}"
    page = "order" if kind in ("purchase_order", "sales_order") else "account"
    url = f"/{page}?kind={kind}&h={quote(handle or '', safe='')}"
    if record:
        url += f"&record={quote(record, safe='')}"
    return url


def find_url(text: Any, *, kind: Optional[str] = None, list_view: Optional[str] = None) -> Optional[str]:
    """The search (Ask, with search open on it) for a number or code a cell shows (an item, an
    order, a PO): the records that carry it, best match first. ``kind`` and ``list_view`` are
    kept for callers; there is no list page to narrow (owner 12-02)."""
    t = str(text).strip() if text is not None else ""
    if not t or len(t) > 80:
        return None
    return f"/ask?find={quote(t, safe='')}"


def _row_url(row: Mapping[str, Any], ids: Mapping[str, Mapping[str, str]]) -> Optional[str]:
    """The record page of the record a returned row is (``ids``: the record each handle
    opens), None when the door named none."""
    rec = ids.get(str(row.get("handle") or ""))
    if rec and rec.get("object_id") and rec.get("object_type"):
        return object_url(rec["object_type"], rec["object_id"])
    return None


def codes_text(codes: Any, primary: Any = None) -> Optional[str]:
    """One code up front, the rest behind: 'sage:ACME, portal:ACME, bc:C01' with primary ACME
    is 'ACME. Same code in Portal, Sage. Other systems: BC C01'. Without a primary code the
    systems' own codes are listed ('Portal ACME, Sage ACME')."""
    if not isinstance(codes, str) or not codes.strip():
        return None
    pairs = []
    for part in codes.split(","):
        system, _, code = part.strip().partition(":")
        if code:
            pairs.append((_SYSTEMS.get(system.lower(), system.title()), code))
    pairs = sorted(dict.fromkeys(pairs))
    if not pairs:
        return None
    if not isinstance(primary, str) or not primary.strip():
        return ", ".join(f"{s} {c}" for s, c in pairs)
    same = [s for s, c in pairs if c == primary]
    other = [f"{s} {c}" for s, c in pairs if c != primary]
    text = primary
    if same:
        text += f". Same code in {', '.join(same)}"
    if other:
        text += f". Other systems: {', '.join(other)}"
    return text


_SERVICE_MAILBOX_LOCALS = frozenset({
    "invoice", "invoices", "billing", "accounts", "ap", "ar", "accountspayable",
    "accountsreceivable", "orders", "order", "sales", "info", "support", "helpdesk",
    "help", "noreply", "no-reply", "donotreply", "do-not-reply", "admin", "shipping",
    "receiving", "purchasing", "procurement", "warehouse", "quality", "qc", "qa",
    "hr", "payroll", "reception", "office", "mail", "scanner", "printer", "fax",
    "test", "system", "notifications", "notification", "alerts", "alert",
    "mailer-daemon", "postmaster", "accounting", "finance", "customerservice",
    "service", "logistics", "dispatch", "production", "operations", "ops",
    "packaging", "compliance", "regulatory", "lab", "laboratory", "inventory",
})
_SERVICE_PERSON_TITLE_RE = re.compile(
    r"^(?:invoice(?:s)?\b|billing\b|accounts?\s+(?:payable|receivable)\b|"
    r"shared\s+mailbox\b|distribution\b|no[\s-]?reply\b|mailer[\s-]?daemon\b|"
    r"postmaster\b|customer\s+service\b|help\s*desk\b|receiving\b|shipping\b|"
    r"accounts?\s+dept\b|ar\s+invoices?\b|ap\s+invoices?\b)",
    re.IGNORECASE,
)
_PERSON_TAG_SUFFIX_RE = re.compile(r"\s*(?:\[[^\]]*\]|\([^)]*\))\s*$")


def _is_non_person_mailbox(title: str, email: Any) -> bool:
    """True when a staff/directory row is a shared service mailbox or system account
    (e.g. ``Invoice PS/PS-1`` / ``invoice@petrasoap.com``) rather than a person."""
    t = title.strip()
    if not t:
        return True
    if _SERVICE_PERSON_TITLE_RE.search(t):
        return True
    if isinstance(email, str) and "@" in email:
        local = email.strip().lower().split("@", 1)[0]
        if local in _SERVICE_MAILBOX_LOCALS:
            return True
    return False


def _person_base_name(title: str) -> str:
    """Canonical person display name with trailing org/alias tags (e.g. ``[1HR]``) stripped."""
    return _PERSON_TAG_SUFFIX_RE.sub("", title.strip()).strip().lower()


def _person_match_tier(title: str, q_low: str) -> int:
    """0=exact display name, 1=display-name prefix, 2=word prefix in display name,
    3=substring in display name, 4=email-only match (display name does not contain query)."""
    t_low = title.strip().lower()
    if t_low == q_low:
        return 0
    if t_low.startswith(q_low):
        return 1
    if any(w.startswith(q_low) for w in re.split(r"[\s\-_/.]+", t_low) if w):
        return 2
    if q_low in t_low:
        return 3
    return 4


def _is_internal_staff(row: Mapping[str, Any], title: str) -> bool:
    email = str(row.get("code") or "").strip().lower()
    has_ctx = bool(isinstance(row.get("context"), str) and row["context"].strip())
    has_tag = bool(_PERSON_TAG_SUFFIX_RE.search(title.strip()))
    return (email.endswith("@petrasoap.com") or has_ctx) and not has_tag


def search(backend: Any, reader: Any, q: str, limit: int) -> list[m.Suggestion]:
    """Every kind of record by name or number, one result per real thing, ranked (the
    ``find`` read); a chain's head account is the chain's result, never a second one."""
    from operating.page_reads import OBJECT_KINDS
    text = " ".join(q.split())[:100]
    if len(text) < 2:
        return []
    rows, ids = read(backend, reader, [{"name": "find", "params": {
        "q": text, "limit": min(50, limit + 15)}}], ids=True)
    hits = rows["find"]
    if not hits and len(text) >= 4:
        # nothing by name or number: a close spelling, one more read (never merged into a find
        # that found something)
        try:
            got, more = read(backend, reader, [{"name": "find_near", "params": {
                "q": text, "limit": min(10, limit)}}], ids=True)
            hits, ids = got["find_near"], {**ids, **more}
        except PageDoorUnavailable:
            pass   # no close spelling could be read: the exact search stands, said as no match
    chains = {str(r["title"]).lower() for r in hits if r["kind"] == "chain" and r["title"]}
    q_low = text.lower()
    # Count duplicate (kind, title) pairs so colliding orders (e.g. BC vs Portal PO100090)
    # include their system tag and prefer open BC records over closed Portal copies.
    title_counts: dict[tuple[str, str], int] = {}
    for r in hits:
        t = r.get("title")
        if isinstance(t, str) and t:
            k = (str(r["kind"]), (clean_text(t) or t).lower())
            title_counts[k] = title_counts.get(k, 0) + 1

    _TEST_RECORD_RE = re.compile(r"(?:INVOICETEST|[-_\s]UAT\b|\bUAT[-_\s]|TEST#)", re.I)
    _KIND_PRI = {
        "chain": 0, "customer": 1, "supplier": 2, "staff": 2,
        "purchase_order": 3, "sales_order": 3, "sales_invoice": 3,
        "supplier_invoice": 3, "batch": 3, "assembly_order": 3,
        "product": 5,
    }

    def _hit_sort_key(item: tuple[int, Mapping[str, Any]]) -> tuple:
        idx, r = item
        kind = str(r.get("kind") or "")
        title = str(r.get("title") or "")
        rank = int(r.get("rank") or 0)
        is_test_rec = 1 if _TEST_RECORD_RE.search(title) else 0
        kind_pri = _KIND_PRI.get(kind, 4)
        if kind == "staff":
            tier = _person_match_tier(title, q_low)
            internal = 0 if _is_internal_staff(r, title) else 1
            # Promote exact/prefix display-name matches (e.g. "Vince Alton") above
            # email-only matches ("Lube'd" with vince@lube-d.com) and non-person noise.
            eff_rank = 1 if tier == 0 else (2 if tier <= 2 else max(rank, 4))
            return (is_test_rec, eff_rank, kind_pri, tier, internal, len(title), idx)
        if kind in ("purchase_order", "sales_order"):
            st = str(r.get("status") or "").strip().lower()
            st_pri = 0 if st == "open" else (2 if st in ("closed", "cancelled", "canceled") else 1)
            handle = str(r.get("handle") or "")
            sys_pri = 0 if handle.startswith("bc://") else (1 if handle.startswith("api://") else 2)
            return (is_test_rec, rank, kind_pri, st_pri, sys_pri, idx)
        # Preserve SQL's exact ORDER BY (pilot after system-of-record, length, title, handle)
        return (is_test_rec, rank, kind_pri, 1, 1, idx)

    ordered_hits = [r for _, r in sorted(enumerate(hits), key=_hit_sort_key)]
    seen_people: set[str] = set()
    out: list[m.Suggestion] = []
    for r in ordered_hits:
        title = r.get("title")
        if not isinstance(title, str) or not title:
            continue
        kind, handle = str(r["kind"]), r.get("handle")
        if kind == "customer" and isinstance(r.get("context"), str) \
                and r["context"].lower() == title.lower() and title.lower() in chains:
            continue   # the chain's head account: found as the chain
        if kind == "staff":
            if _is_non_person_mailbox(title, r.get("code")):
                continue
            base_name = _person_base_name(title)
            if base_name and base_name in seen_people:
                continue
            if base_name:
                seen_people.add(base_name)
        if kind in OBJECT_KINDS:
            rec = ids.get(handle) if isinstance(handle, str) else None
            url = object_url(str(rec["object_type"]), str(rec["object_id"])) if rec else (
                open_url(handle) if isinstance(handle, str) else "")
        elif kind == "chain":
            url = account_url("chain", chain=title)
        elif kind == "staff":
            url = f"/team?person={quote(title, safe='')}"
        elif isinstance(handle, str):
            url = account_url(kind, handle)
        else:
            continue
        rank = int(r.get("rank") or 0)
        clean_title = clean_text(title) or title
        sub = []
        if kind == "chain":
            sub.append(f"Chain of {r.get('members')} accounts")
        if kind == "supplier":
            ctx = r.get("context")
            parts = ctx.split("|") if isinstance(ctx, str) else []
            src_sys = parts[0] if len(parts) > 0 else None
            currency = parts[1] if len(parts) > 1 else None
            blocked = parts[2] if len(parts) > 2 else None
            sub.append(supplier_role_label(title, blocked=blocked, source_systems=src_sys,
                                           currency=currency, include_currency=True))
            code = r.get("code")
            if isinstance(code, str) and code and code.strip().lower() != title.strip().lower():
                sub.append(code)
        elif kind == "customer":
            for key in ("code", "status", "context"):
                v = r.get(key)
                if isinstance(v, str) and v.strip() and v.strip().lower() != title.strip().lower():
                    sub.append(v.strip())
        elif kind == "staff":
            for key in ("context", "code"):
                v = r.get(key)
                if isinstance(v, str) and v.strip() and v.strip().lower() != title.strip().lower():
                    sub.append(v.strip())
            if not sub:
                sub.append("Team")
        else:
            is_dup_order = kind in ("purchase_order", "sales_order") and isinstance(handle, str) and title_counts.get((kind, clean_title.lower()), 0) > 1
            order_status = clean_enum(r["status"], "status") if isinstance(r.get("status"), str) and kind in ("sales_order", "purchase_order") else None
            if is_dup_order:
                for tag in (system_of(handle), order_status):
                    if tag:
                        sub.append(tag)
            for key in ("context", "code"):
                v = r.get(key)
                if isinstance(v, str) and v.strip() and v.strip().lower() != title.strip().lower():
                    sub.append(_numbered("PO", v) if kind in ("sales_order", "sales_invoice") and key == "code" else v)
            if order_status and not is_dup_order:
                sub.append(order_status)
        sub_filtered = [s for s in sub if clean_text(s).lower() != clean_title.lower()]
        if kind == "staff":
            tier = _person_match_tier(clean_title, q_low)
            match_kind = "exact" if tier == 0 else ("prefix" if tier <= 2 else "fuzzy")
            score = 1.0 if tier == 0 else (0.9 if tier <= 2 else 0.7)
        else:
            match_kind = "exact" if rank <= 1 else "prefix" if rank <= 4 else "fuzzy"
            score = round(1 - rank / 10, 2)
        out.append(m.Suggestion(
            object_id=str(handle or f"chain:{title}"), type=SEARCH_TYPES[kind],
            label=clean_title,
            sublabel=join_clean(sub_filtered) or None,
            match=match_kind,
            score=score, open_url=url))
        if len(out) >= limit:
            break
    return out


# ---- record pages ----------------------------------------------------------------------

BUCKETS = ("current", "1-30", "31-60", "61-90", "over 90")
LIST_ROWS = 25


def business_day() -> str:
    from operating.pg import business_views as bv
    return bv.today().isoformat()


def _hidden(row: Mapping[str, Any], col: str) -> bool:
    return col in (row.get("withheld") or ())


def _t(row: Mapping[str, Any], col: str, href: Optional[str] = None, *,
       enum_kind: str = "") -> m.BizCell:
    v = row.get(col)
    if v is None:
        return m.BizCell(hidden=_hidden(row, col))
    text = clean_enum(v, enum_kind) if enum_kind else clean_text(v)
    return m.BizCell(text=text or None, href=href)


def _d(row: Mapping[str, Any], col: str) -> m.BizCell:
    return m.BizCell(day=_iso(row.get(col)), hidden=row.get(col) is None and _hidden(row, col))


def _n(row: Mapping[str, Any], col: str) -> m.BizCell:
    v = row.get(col)
    if v is None:
        return m.BizCell(hidden=_hidden(row, col))
    return m.BizCell(number=clean_number_text(v))


def _m(row: Mapping[str, Any], amount: str, currency: Optional[str] = None, *,
       max_decimals: int = 2) -> m.BizCell:
    money = _money(row.get(amount), row.get(currency or f"{amount}_currency"),
                   max_decimals=max_decimals)
    return m.BizCell(money=money, hidden=money is None and _hidden(row, amount))


def _sum(amount: Any, currency: Any, hidden: Any = 0, *, zero_if_none: bool = True) -> m.BizCell:
    if amount is None and not hidden and not zero_if_none:
        return m.BizCell(text="–")
    money = _money(amount if amount is not None else (0 if not hidden else None), currency)
    return m.BizCell(money=money, hidden=bool(hidden) and money is None)


def _hidden_note(n: int, what: str) -> Optional[str]:
    return (f"{n} {what} you can't see {'is' if n == 1 else 'are'} left out of the totals."
            if n else None)


def _owed(rows: list[Mapping[str, Any]], title: str) -> m.BizTable:
    """What is owed, by currency and aging bucket (each currency its own row). A bucket
    holding any amount the reader may not see is shown hidden, and so is its currency's
    total: never the sum of the amounts they may see as if it were all (11-18 staff walk: a
    supplier's CAD 126,051.50 owed read "0.00" to a reader without finance)."""
    by: dict[Any, dict[str, Any]] = {}
    hidden = 0
    for r in rows:
        cur = by.setdefault(r.get("currency"), {"_docs": 0, "_hidden": set()})
        bucket = r.get("aging_bucket")
        cur[bucket] = cur.get(bucket, Decimal(0)) + Decimal(str(r.get("amount") or 0))
        cur["_docs"] += int(r.get("documents") or 0)
        if int(r.get("hidden") or 0):
            cur["_hidden"].add(bucket)
        hidden += int(r.get("hidden") or 0)
    out = []
    for currency in sorted(by, key=lambda c: (c is None, c or "")):
        if currency is None:
            continue   # amounts whose currency is withheld: counted in the note only
        got = by[currency]
        withheld = got["_hidden"]
        total = sum((v for k, v in got.items() if k not in ("_docs", "_hidden")), Decimal(0))
        out.append([m.BizCell(text=currency)]
                   + [m.BizCell(hidden=True) if b in withheld
                      else _sum(got.get(b, Decimal(0)), currency) for b in BUCKETS]
                   + [m.BizCell(hidden=True) if withheld else _sum(total, currency),
                      m.BizCell(number=str(got["_docs"]))])
    hidden += by.get(None, {}).get("_docs", 0)
    note = _hidden_note(hidden, "open document" if hidden == 1 else "open documents")
    return m.BizTable(key="owed", title=title, columns=[
        "Currency", "Not yet due", "1-30 days", "31-60 days", "61-90 days", "Over 90 days",
        "Total", "Documents"], rows=out, total=sum(int(r.get("documents") or 0) for r in rows),
        note=note or (None if out else "Nothing open."))


def _years(rows: list[Mapping[str, Any]], title: str, as_of: str) -> m.BizTable:
    out, hidden, unpriced = [], 0, 0
    for r in rows:
        cur = r.get("currency")
        hidden += sum(int(r.get(f"{k}_hidden") or 0)
                      for k in ("this_year", "last_year_to_date", "last_year"))
        unpriced += sum(int(r.get(f"{k}_unpriced") or 0)
                        for k in ("this_year", "last_year_to_date", "last_year"))
        if cur is None:
            continue
        out.append([m.BizCell(text=cur),
                    _sum(r.get("this_year"), cur, r.get("this_year_hidden"), zero_if_none=False),
                    _sum(r.get("last_year_to_date"), cur, r.get("last_year_to_date_hidden"), zero_if_none=False),
                    _sum(r.get("last_year"), cur, r.get("last_year_hidden"), zero_if_none=False)])
    year = int(as_of[:4])
    return m.BizTable(key="years", title=title, columns=[
        "Currency", f"{year} to {as_of[5:]}", f"{year - 1} to {as_of[5:]}", f"All of {year - 1}"],
        rows=out, note=" ".join(n for n in (
            _hidden_note(hidden, "amount" if hidden == 1 else "amounts"),
            unpriced and f"{unpriced} unpriced (no price on record), counted as nothing.") if n) or (None if out else f"Nothing since 1 January {year - 1}."))


def _open_totals(rows: list[Mapping[str, Any]]) -> tuple[int, int, list[str], int]:
    """(orders, late, 'CAD 1,234.00'-style totals, orders with no value shown)."""
    n = sum(int(r.get("orders") or 0) for r in rows)
    late = sum(int(r.get("late") or 0) for r in rows)
    unvalued = sum(int(r.get("unvalued") or 0) for r in rows)
    totals = [f"{r['currency']} {Decimal(str(r['value'])):,.2f}" for r in rows
              if r.get("currency") and r.get("value") is not None]
    return n, late, totals, unvalued


def _orders_note(n: int, late: int, totals: list[str], unvalued: int, shown: int,
                 pilot: int = 0) -> str:
    """``pilot``: the BC pilot orders the count leaves out (said beside it, never added)."""
    if not n:
        return "None open."
    parts = [f"{n} open" + (f", {late} late" if late else "")
             + (f", {pilot} BC pilot left out" if pilot else "")]
    if totals:
        parts.append("worth " + " and ".join(totals))
    if unvalued:
        parts.append(f"{unvalued} without a value you can see")
    if shown < n:
        parts.append(f"the first {shown} shown")
    return "; ".join(parts) + "."


def _sources(accounts: list[Mapping[str, Any]], built: Mapping[str, Any],
             views: Sequence[str], held_in: Any = None) -> str:
    """The systems the page's records come from (the accounts' codes, or a record's own
    ``source_systems``: "bc,portal" or a list) and the oldest read's time."""
    systems = sorted({(codes_text(f"{p}") or "").split(" ")[0] for a in accounts
                      for p in str(a.get("codes") or "").split(",") if ":" in p} - {""})
    named = held_in.split(",") if isinstance(held_in, str) else held_in \
        if isinstance(held_in, (list, tuple)) else ()
    systems = sorted(set(systems) | {_SYSTEMS.get(str(n).strip().lower(), str(n).strip().title())
                                     for n in named if str(n).strip()})
    stamps = [built[v] for v in views if isinstance(built.get(v), datetime)]
    when = None
    if stamps:
        from zoneinfo import ZoneInfo
        t = min(stamps).astimezone(ZoneInfo("America/New_York"))
        when = f"{t:%b} {t.day}, {t:%I:%M %p}".replace(" 0", " ") + " ET"
    return ("Sources: " + (", ".join(systems) if systems else "Business records")
            + (f" · Updated {when}" if when else ""))


def _built(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    return {r.get("view"): r.get("built_at") for r in rows}


class NotFound(LookupError):
    pass


def account(backend: Any, reader: Any, kind: str, *, handle: str = "", chain: str = ""
            ) -> m.BizPage:
    """The account page of a customer (``handle``), a chain (``chain``: its store accounts
    rolled up) or a supplier (``handle``), all from one transaction through the door."""
    started = time.perf_counter()
    day = business_day()
    if kind == "supplier":
        return _supplier(backend, reader, handle, day, started)
    if kind not in ("customer", "chain") or not (handle if kind == "customer" else chain):
        raise NotFound(kind)
    key = {"handle": handle if kind == "customer" else "", "chain": chain if kind == "chain"
           else ""}
    reads = [{"name": "customer_accounts", "params": key},
             {"name": "customer_open_orders", "params": {**key, "limit": LIST_ROWS}},
             {"name": "customer_open_totals", "params": key},
             {"name": "customer_owed", "params": key},
             {"name": "customer_invoices", "params": {**key, "limit": 10}},
             {"name": "customer_sales_years", "params": {**key, "as_of": day}},
             {"name": "views_as_of"}]
    if kind == "customer":
        reads.append({"name": "customer_chain_size", "params": {"handle": handle}})
    rows, ids = read(backend, reader, reads, ids=True)
    accounts = rows["customer_accounts"]
    if not accounts:
        raise NotFound(kind)
    head = accounts[0]
    facts: list[m.BizFact] = []
    if kind == "customer":
        title = str(head.get("name") or head.get("customer_code") or "Customer")
        n_chain = int((rows.get("customer_chain_size") or [{}])[0].get("accounts") or 0)
        if head.get("chain") and n_chain > 1:
            facts.append(m.BizFact(label="Chain", value=m.BizCell(
                text=f"{head['chain']} ({n_chain} accounts)",
                href=account_url("chain", chain=str(head["chain"])))))
        codes = codes_text(head.get("codes"), head.get("customer_code"))
        facts.append(m.BizFact(label="Codes", value=m.BizCell(
            text=codes or head.get("customer_code"), hidden=not codes and _hidden(head, "codes"))))
        for label, col in (("Currency", "currency"), ("Rep", "salesperson"),
                           ("Contact", "contact_person"), ("Email", "email"),
                           ("Phone", "phone")):
            if head.get(col) is not None or _hidden(head, col):
                facts.append(m.BizFact(label=label, value=_t(head, col)))
        if _hidden(head, "credit_limit"):
            facts.append(m.BizFact(label="Credit limit", value=_m(head, "credit_limit")))
        elif head.get("credit_limit") is not None:
            try:
                cl_dec = Decimal(str(head["credit_limit"]))
            except (InvalidOperation, TypeError, ValueError):
                cl_dec = Decimal(0)
            if cl_dec > 0:
                cl_row = dict(head)
                if head.get("currency") and not head.get("credit_limit_currency"):
                    cl_row["credit_limit_currency"] = head["currency"]
                facts.append(m.BizFact(label="Credit limit", value=_m(cl_row, "credit_limit")))
        if clean_text(head.get("blocked")):
            facts.append(m.BizFact(label="Blocked", value=_t(head, "blocked")))
        # Authoritative per-currency AR balance & overdue from biz.customer_balances
        _bal_by_ccy: dict[str, Decimal] = {}
        _od_by_ccy: dict[str, Decimal] = {}
        _head_ccy = str(head.get("currency") or "").strip().upper()
        for _orow in (rows.get("customer_owed") or ()):
            _raw = _orow.get("amount")
            if _raw in (None, ""):
                continue
            try:
                _amt = Decimal(str(_raw))
            except (InvalidOperation, ValueError):
                continue
            if _amt == 0:
                continue
            _c = str(_orow.get("currency") or _head_ccy or "").strip().upper()
            _bal_by_ccy[_c] = _bal_by_ccy.get(_c, Decimal(0)) + _amt
            _bkt = str(_orow.get("aging_bucket") or "").strip().lower()
            if _bkt not in ("", "current", "not_due", "not yet due", "0"):
                _od_by_ccy[_c] = _od_by_ccy.get(_c, Decimal(0)) + _amt
        if _bal_by_ccy:
            _bal_s = " + ".join(
                f"${amt:,.2f} {c}".strip()
                for c, amt in sorted(_bal_by_ccy.items(), key=lambda kv: -abs(kv[1]))
            )
            facts.append(m.BizFact(label="Balance due", value=m.BizCell(text=_bal_s)))
        _od_pos = sorted(((c, amt) for c, amt in _od_by_ccy.items() if amt > 0), key=lambda kv: -abs(kv[1]))
        if _od_pos:
            _od_s = " + ".join(f"${amt:,.2f} {c}".strip() for c, amt in _od_pos)
            facts.append(m.BizFact(label="Overdue", value=m.BizCell(text=_od_s)))
        # the code and currency identify the account (298 names are 838 accounts, often CAD/USD
        # Sage twins): in the header, so two accounts of one name are never read as one
        subtitle = " · ".join(x for x in ("Customer", clean_text(head.get("customer_code")),
                                          clean_text(head.get("currency"))) if x)
    else:
        title = chain
        subtitle = f"Chain of {len(accounts)} accounts"
        currencies = sorted({a["currency"] for a in accounts if a.get("currency")})
        if currencies:
            facts.append(m.BizFact(label="Currency", value=m.BizCell(text=", ".join(currencies))))
        reps = sorted({a["salesperson"] for a in accounts if a.get("salesperson")})
        if reps:
            facts.append(m.BizFact(label="Rep", value=m.BizCell(text=", ".join(reps))))
        code = next((a.get("chain_code") for a in accounts if a.get("chain_code")), None)
        if code:
            facts.append(m.BizFact(label="Chain code", value=m.BizCell(text=str(code))))
    sections: list[m.BizTable] = []
    if kind == "chain":
        sections.append(m.BizTable(key="accounts", title="Accounts", columns=[
            "Account", "Code", "Currency", "Rep"], rows=[[
                _t(a, "name", account_url("customer", a.get("handle"))), _t(a, "customer_code"),
                _t(a, "currency"), _t(a, "salesperson")] for a in accounts],
            total=len(accounts)))
    n, late, totals, unvalued = _open_totals(rows["customer_open_totals"])
    listed = rows["customer_open_orders"]
    of_record_pos = {
        str(o.get("customer_po") or "").strip()
        for o in listed
        if o.get("of_record") is True and str(o.get("customer_po") or "").strip()
    }
    non_live = _sales_order_non_live_handles(backend, [o.get("handle") for o in listed])
    cols = ["Order", "Customer PO", "Ordered", "Required by", "Days late", "Value"]
    if kind == "chain":
        cols.insert(1, "Account")

    def _order_cell(o: Mapping[str, Any]) -> m.BizCell:
        cell = _t(o, "order_number", account_url("sales_order", o.get("handle")))
        cpo = str(o.get("customer_po") or "").strip()
        is_mirror = (
            o.get("of_record") is False
            and str(o.get("source_systems") or "").strip().lower() == "bc"
            and cpo in of_record_pos
        )
        if is_mirror and cell.text:
            return cell.model_copy(update={"text": f"{cell.text} (BC pilot mirror)"})
        return cell

    sections.append(m.BizTable(key="open_orders", title="Open orders", columns=cols, rows=[
        [_order_cell(o)]
        + ([_t(o, "customer")] if kind == "chain" else [])
        + [_t(o, "customer_po"), _d(o, "order_date"), _d(o, "required_date"),
           _n(o, "days_late") if _sales_order_live_days_late(o, non_live) is not None else m.BizCell(),
           _m(o, "value")] for o in listed], total=n,
        note=_orders_note(n, late, totals, unvalued, len(listed))))
    sections.append(_owed(rows["customer_owed"], "What they owe"))
    inv = list(rows["customer_invoices"])
    open_order_handles = {
        str(o.get("order_number") or "").strip(): str(o.get("handle") or "")
        for o in listed
        if o.get("order_number") and o.get("handle")
    }

    def _inv_order_href(inv_row: Mapping[str, Any]) -> Optional[str]:
        oh = str(inv_row.get("order_handle") or "").strip()
        if oh:
            return account_url("sales_order", oh)
        order_num = inv_row.get("order_number")
        num = str(order_num).strip() if order_num is not None else ""
        if not num:
            return None
        if num in open_order_handles:
            return account_url("sales_order", open_order_handles[num])
        return find_url(num, kind="orders", list_view="sales_orders")

    sections.append(m.BizTable(key="invoices", title="Last invoices", columns=[
        "Invoice", "Date", "Due", "Order", "Total", "Still owed"], rows=[[
            _t(i, "invoice_number", _row_url(i, ids)), _d(i, "invoice_date"), _d(i, "due_date"),
            _t(i, "order_number", _inv_order_href(i)), _m(i, "total"),
            _m(i, "remaining")] for i in inv],
        note=record_lists.invoices_note(inv)))
    sections.append(_years(rows["customer_sales_years"], "Sales this year and last (before tax)",
                           day))
    built = _built(rows["views_as_of"])
    return m.BizPage(kind=kind, title=title, subtitle=subtitle, facts=facts,
                     sections=sections, as_of=day, sources=_sources(accounts, built, (
                         "customers", "sales_orders", "customer_balances", "sales_invoices")),
                     took_ms=int((time.perf_counter() - started) * 1000))


def _supplier(backend: Any, reader: Any, handle: str, day: str, started: float) -> m.BizPage:
    if not handle:
        raise NotFound("supplier")
    key = {"handle": handle}
    rows, ids = read(backend, reader, [
        {"name": "supplier_account", "params": key},
        {"name": "supplier_open_pos", "params": {**key, "limit": LIST_ROWS}},
        {"name": "supplier_open_totals", "params": key},
        {"name": "supplier_owed", "params": key},
        {"name": "supplier_invoices", "params": {**key, "limit": 10}},
        {"name": "supplier_buys_years", "params": {**key, "as_of": day}},
        {"name": "supplier_same_name", "params": key},
        {"name": "views_as_of"}], ids=True)
    if not rows["supplier_account"]:
        raise NotFound("supplier")
    head = rows["supplier_account"][0]
    facts = []
    codes = codes_text(head.get("codes"), head.get("supplier_code"))
    facts.append(m.BizFact(label="Codes", value=m.BizCell(
        text=codes or head.get("supplier_code"), hidden=not codes and _hidden(head, "codes"))))
    for label, col in (("Currency", "currency"), ("Status", "status"),
                       ("Incoterms", "incoterms"), ("Lead time (days)", "lead_time_days"),
                       ("Email", "email"), ("Phone", "phone"), ("Blocked", "blocked")):
        if col == "blocked" and not _hidden(head, col) and not clean_text(head.get(col)):
            continue
        if head.get(col) is not None or _hidden(head, col):
            facts.append(m.BizFact(
                label=label,
                value=_t(head, col, enum_kind="status" if col == "status" else ""),
            ))
    n, late, totals, unvalued = _open_totals(rows["supplier_open_totals"])
    listed = rows["supplier_open_pos"]
    sections = [m.BizTable(key="open_orders", title="Open purchase orders", columns=[
        "PO", "Ordered", "Needed by", "Promised", "Days late", "Total"], rows=[[
            _t(p, "po_number", account_url("purchase_order", p.get("handle"))),
            _d(p, "order_date"), _d(p, "requested_date"), _d(p, "promised_date"),
            m.BizCell(number=clean_number_text(d_late)) if (d_late := _purchase_order_live_days_late(p)) is not None else m.BizCell(),
            _m(p, "total")] for p in listed], total=n,
        note=_orders_note(n, late, totals, unvalued, len(listed),
                          pilot=sum(int(r.get("pilot") or 0)
                                    for r in rows["supplier_open_totals"])))]
    sections.append(_owed(rows["supplier_owed"], "What we owe them"))
    inv = rows["supplier_invoices"]
    sections.append(m.BizTable(key="invoices", title="Last invoices", columns=[
        "Document", "Type", "Date", "Due", "PO", "Amount", "Still owed"], rows=[[
            _t(i, "document_number", _row_url(i, ids)),
            _t(i, "document_type", enum_kind="document_type"),
            _d(i, "document_date"), _d(i, "due_date"),
            _t(i, "po_number", find_url(i.get("po_number"))), _m(i, "original_amount"),
            _m(i, "amount_due")] for i in inv], note=None if inv else "No invoices."))
    sections.append(_years(rows["supplier_buys_years"], "Ordered this year and last", day))
    same = rows.get("supplier_same_name") or []
    if same:
        # BC keeps a payment vendor ("X (EFT)") beside the purchasing vendor the POs name:
        # each its own account, listed here, never added into this one
        sections.append(m.BizTable(key="same_name", title="Other accounts by this name",
                                   columns=["Account", "Code", "Open POs", "Role"], rows=[[
                                       _t(r, "name", account_url("supplier", r.get("handle"))),
                                       _t(r, "supplier_code"), _n(r, "open_pos"),
                                       m.BizCell(text=supplier_role_label(
                                           r.get("name"), blocked=r.get("blocked"),
                                           source_systems=r.get("source_systems")))]
                                       for r in same], total=len(same),
                                   note="Separate accounts in the source systems; their "
                                   "orders and balances are on their own pages."))
    built = _built(rows["views_as_of"])
    subtitle = " · ".join(x for x in (
        supplier_role_label(head.get("name"), blocked=head.get("blocked"),
                            source_systems=head.get("source_systems")),
        clean_text(head.get("supplier_code"))) if x)
    return m.BizPage(kind="supplier", title=str(head.get("name") or head.get("supplier_code")
                                                or "Supplier"), subtitle=subtitle,
                     facts=facts, sections=sections, as_of=day,
                     sources=_sources([head], built, ("suppliers", "purchase_orders",
                                                      "supplier_balances", "supplier_invoices")),
                     took_ms=int((time.perf_counter() - started) * 1000))


RECORD_SWITCH = "PLX_RECORD_DOOR"


def record_door_on() -> bool:
    """``PLX_RECORD_DOOR=1``: a purchase order's page reads its header, cells and lines from
    the precomputed page (``operating.pg.record_pages``) in one read; off (the default), from
    the business views as before. Exactly ``1``: anything else (a space, ``true``) is off."""
    return os.environ.get(RECORD_SWITCH, "") == "1"


def _payload(item: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """An item's payload with its numbers as Decimals of the stored scale (the text read:
    1993.30 stays 1993.30, as the business view's numeric gives it), None when it is NULL."""
    import json
    text = item.get("payload_text")
    if not isinstance(text, str):
        return None
    got = json.loads(text, parse_float=Decimal)
    return got if isinstance(got, dict) else None


def _from_record_page(items: Sequence[Mapping[str, Any]]
                      ) -> Optional[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """A purchase order's header row and line rows as the business views give them, rebuilt
    from the record page's items (``operating.pg.record_pages``): the header's payload plus each
    cell item's one column, a cell whose payload the reader may not read (NULL, its column named
    by its handle's last part) listed in ``withheld``. None when the page cannot say it whole
    (no header, a header read as a whole refused): the caller reads the views."""
    items = [{**i, "payload": _payload(i)} for i in items]
    header = [i for i in items if i["section"] == "header"]
    if len(header) != 1 or not isinstance(header[0].get("payload"), dict):
        return None
    h: dict[str, Any] = dict(header[0]["payload"])
    h["handle"] = header[0]["src_handle"]
    hidden: list[str] = list(header[0].get("withheld") or ())
    for i in items:
        if i["section"] != "cell":
            continue
        col = str(i["handle"]).rsplit("#", 1)[-1]
        if isinstance(i.get("payload"), dict) and col in i["payload"]:
            h[col] = i["payload"][col]
        else:
            h.setdefault(col, None)
            hidden.append(col)
    h["withheld"] = hidden
    by_line: dict[str, dict[str, Any]] = {}
    order_: list[str] = []
    for i in items:
        if i["section"] == "lines":
            if not isinstance(i.get("payload"), dict):
                return None
            row = dict(i["payload"])
            row["handle"] = i["src_handle"]
            row["withheld"] = list(i.get("withheld") or ())
            by_line[i["src_handle"]] = row
            order_.append(i["src_handle"])
    for i in items:
        if i["section"] != "line_cell":
            continue
        row = by_line.get(i["src_handle"])
        if row is None:
            continue                  # a cell of a line the reader may not read
        col = str(i["handle"]).rsplit("#", 1)[-1]
        if isinstance(i.get("payload"), dict) and col in i["payload"]:
            row[col] = i["payload"][col]
        else:
            row.setdefault(col, None)
            row["withheld"].append(col)
    return h, [by_line[k] for k in order_]


RECORD_PAGE_LIMIT = 2000
_DOOR_COUNTS = {"served": 0, "fell_back": 0}
_DOOR_LOG_EVERY = 3600.0   # seconds between the log lines of how often the door served
_DOOR_LAST = [time.monotonic()]


def count_door(served: bool) -> None:
    """Count one purchase order page read through the record door (served from the items, or
    fell back to the views) and log the counts about once an hour, then start again: how often
    the precomputed page helps."""
    import logging
    _DOOR_COUNTS["served" if served else "fell_back"] += 1
    now = time.monotonic()
    if now - _DOOR_LAST[0] >= _DOOR_LOG_EVERY:
        logging.getLogger("operator_api.page_sql").info(
            "record door: %d served, %d fell back in the last %.0f s",
            _DOOR_COUNTS["served"], _DOOR_COUNTS["fell_back"], now - _DOOR_LAST[0])
        _DOOR_COUNTS.update(served=0, fell_back=0)
        _DOOR_LAST[0] = now


def order_from_record(backend: Any, reader: Any, record_id: str) -> Optional[m.BizPage]:
    """A purchase order's page from the record page of ``record_id`` (one indexed read, the
    reader's door), or None when it cannot be built whole from it (no page items for the record,
    a refused header, a page cut at the read's limit, more lines than the page shows): the
    caller then reads the business views."""
    if not record_id or len(record_id) > 700:
        return None
    rows, _ = read(backend, reader, [
        {"name": "record_page", "params": {"record_id": record_id,
                                           "limit": RECORD_PAGE_LIMIT}},
        {"name": "views_as_of"}])
    items = rows["record_page"]
    if not items or len(items) >= RECORD_PAGE_LIMIT:
        return None
    built = items_built(rows["views_as_of"])
    if built is None:
        return None          # the items are older than a view they rest on (or say nothing)
    got = _from_record_page(items)
    if got is None or len(got[1]) > MAX_LINES:
        return None
    # the page's as-of is the items' own, never the views' (they may be newer)
    return order(backend, reader, "purchase_order", got[0].get("handle") or "",
                 loaded=(got[0], got[1], [{"view": "purchase_orders", "built_at": built},
                                          {"view": "purchase_order_lines", "built_at": built}]))


# the views the page's header, cells and lines are built from: their build stamps (``view_state``).
# The same freshness test as ``record_pages.stale`` (the order views' stamps plus the links'
# count and newest version, which the door cannot see: and this page shows no link). Never the
# ``records`` stamp: the generic refresh rewrites it every cycle (generic_records.py), which
# ``stale`` ignores, so it would send most reads back to the views.
ITEM_SOURCES = ("purchase_orders", "purchase_order_lines")


def items_built(states: Sequence[Mapping[str, Any]]) -> Optional[datetime]:
    """When the record page's items were built, or None when they cannot be trusted: no stamp
    of their own, or either order view they are built from (``ITEM_SOURCES``)
    built AFTER them (the follow-up build failed or has not run: their rows are old, never
    served under a fresh as-of). An unreadable stamp is not trusted either."""
    def when(value: Any) -> Optional[datetime]:
        try:
            got = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
        return got if got.tzinfo else got.replace(tzinfo=timezone.utc)
    stamps = {r.get("view"): r.get("built_at") for r in states}
    from operating.pg.page_items import state_view
    mine = when(stamps.get(state_view("record"))) if state_view("record") in stamps else None
    if mine is None:
        return None
    for view in ITEM_SOURCES:
        if view not in stamps:
            continue
        theirs = when(stamps[view])
        if theirs is None or theirs > mine:
            return None
    return mine


def _line_expected_date(lines: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Earliest expected receipt date across a purchase order's open lines (falling back to all
    lines when quantities are absent), matching Late POs' line-level fallback when header
    requested_date is null. Skips hidden cells."""
    open_dates: list[str] = []
    all_dates: list[str] = []
    for row in lines:
        if _hidden(row, "expected_date"):
            continue
        day = _iso(row.get("expected_date"))
        if not day:
            continue
        day = day[:10]
        all_dates.append(day)
        ordered = row.get("ordered_quantity")
        received = row.get("received_quantity")
        is_open = True
        if ordered is not None and received is not None:
            try:
                is_open = Decimal(str(received)) < Decimal(str(ordered))
            except ArithmeticError:
                is_open = True
        if is_open:
            open_dates.append(day)
    chosen = open_dates or all_dates
    return min(chosen) if chosen else None


def order(backend: Any, reader: Any, kind: str, handle: str,
          loaded: Optional[tuple[dict[str, Any], list[dict[str, Any]], list[Any]]] = None
          ) -> m.BizPage:
    """A purchase order or a customer order: its header, then its lines. ``loaded``: the
    header, lines and views' times already read (the record page's: ``order_from_record``)."""
    started = time.perf_counter()
    if kind not in ("purchase_order", "sales_order") or not handle:
        raise NotFound(kind)
    if loaded is not None:
        h, lines, as_of = loaded
        rows = {"views_as_of": as_of}
    else:
        rows, _ = read(backend, reader, [
            {"name": kind, "params": {"handle": handle}},
            {"name": f"{kind}_lines", "params": {"handle": handle, "limit": MAX_LINES}},
            {"name": "views_as_of"}])
        if not rows[kind]:
            raise NotFound(kind)
        h, lines = rows[kind][0], rows[f"{kind}_lines"]
    facts: list[m.BizFact] = []
    if kind == "purchase_order":
        # the number staff and suppliers quote (FileMaker's, else Sage's: 47 of 60 sampled
        # orders' FileMaker number is in mail, none of their Portal numbers), the other
        # copies' numbers beside it: a Portal or BC number alone is two suppliers' orders
        # for hundreds of numbers (``operating.record_identity``)
        from operating import record_identity
        shown = record_identity.display("purchase_order", h)
        title = _numbered("PO", shown["number"])
        party = _t(h, "supplier", account_url("supplier", h["supplier_handle"])
                   if h.get("supplier_handle") else None)
        facts.append(m.BizFact(label="Supplier", value=party))
        if shown["also"]:
            facts.append(m.BizFact(label="Also numbered", value=m.BizCell(text=shown["also"])))
        spec = (("Status", "status", lambda r, c: _t(r, c, enum_kind="status")),
                ("Ordered", "order_date", _d),
                ("Needed by", "requested_date", _d), ("Promised", "promised_date", _d),
                ("Purchaser", "purchaser", _t))
        money = "total"
        cols = ["Item", "Description", "Ordered", "Received", "Invoiced", "Unit",
                "Unit price", "Line total", "Expected"]
        body = [[_t(r, "item_code", find_url(r.get("item_code"))), _t(r, "description"),
                 _n(r, "ordered_quantity"),
                 _n(r, "received_quantity"), _n(r, "invoiced_quantity"), _t(r, "uom"),
                 _m(r, "unit_price", max_decimals=4), _m(r, "line_total"), _d(r, "expected_date")]
                for r in lines]
        live_po_days = _purchase_order_live_days_late(h)
        if live_po_days is not None:
            facts.append(m.BizFact(label="Days late", value=m.BizCell(number=clean_number_text(live_po_days))))
        closed_by = _PO_CLOSED_BY.get(h.get("status_reason") or "") \
            if h.get("status") == "closed" else None
        if closed_by is not None:
            # a copy's header can still say B.Order (FileMaker leaves it stale) or Draft (BC's
            # posting): the page says what closed the order beside the status
            facts.append(m.BizFact(label="Closed because", value=m.BizCell(text=closed_by)))
        if h.get("copy_statuses") is not None or _hidden(h, "copy_statuses"):
            facts.append(m.BizFact(label="Each system says", value=_t(h, "copy_statuses")))
        if h.get("pilot"):
            facts.append(m.BizFact(label="Business Central pilot", value=m.BizCell(
                text="Held in Business Central and issued by no other system: left out of "
                     "late lists, alerts and purchase totals")))
    else:
        title = _numbered("SO", h.get("order_number"))
        party = _t(h, "customer", account_url("customer", h["customer_handle"])
                   if h.get("customer_handle") else None)
        facts.append(m.BizFact(label="Customer", value=party))
        spec = (("Status", "status", lambda r, c: _t(r, c, enum_kind="status")),
                ("Customer PO", "customer_po", _t),
                ("Ordered", "order_date", _d), ("Required by", "required_date", _d),
                ("Rep", "salesperson", _t))
        money = "value"
        cols = ["Item", "Name", "Ordered", "Shipped", "Still to ship", "Unit", "Unit price",
                "Amount"]
        body = [[_t(r, "item_code", find_url(r.get("item_code"))),
                 _t(r, "item_name") if r.get("item_name") is not None
                 else _t(r, "description"), _n(r, "ordered_quantity"), _n(r, "shipped_quantity"),
                 _n(r, "outstanding_quantity"), _t(r, "uom"), _m(r, "unit_price", max_decimals=4),
                 _m(r, "line_amount")] for r in lines]
        if h.get("status") == "open" and (h.get("days_late") or 0) > 0:
            # only a live order is late: one with nothing left to ship, or that nobody has
            # worked for longer than closed orders take, is open on the books and said so
            not_live = {"nothing_outstanding": "Every line states nothing left to ship",
                        "stale": "Nobody has ordered or invoiced it for longer than closed "
                                 "orders take",
                        "copy_of_record": "Duplicate copy of an order of record in another "
                                          "system"}.get(h.get("open_state") or "")
            facts.append(m.BizFact(label="Past its required date, not counted late",
                                   value=m.BizCell(text=not_live)) if not_live
                         else m.BizFact(label="Days late", value=_n(h, "days_late")))
    for label, col, cell in spec:
        if h.get(col) is not None or _hidden(h, col):
            facts.append(m.BizFact(label=label, value=cell(h, col)))
    note = None if lines else "No lines on record."
    line_due = (_line_expected_date(lines)
                if kind == "purchase_order" and h.get("requested_date") is None
                and not _hidden(h, "requested_date") else None)
    if line_due is not None:
        facts.append(m.BizFact(label="Needed by (from lines)", value=m.BizCell(day=line_due)))
    elif kind == "purchase_order" and h.get("status") == "open" and all(
            h.get(c) is None and not _hidden(h, c) for c in ("requested_date", "promised_date")):
        # a PO nobody dated can never be late: say so beside the other facts, never leave it
        # out (live 11-23: 102 of 111 open POs carry no needed-by or promised date)
        facts.append(m.BizFact(label="Needed by", value=m.BizCell(
            text="No date on record")))
    if money == "total" and h.get("total") is None and not _hidden(h, "total"):
        # the view stores NULL where the source states no price (a total of 0 and no priced
        # line): no amount is known, never "$0.00"
        facts.append(m.BizFact(label="Total", value=m.BizCell(
            text=NO_VERIFIED_TOTAL if h.get("total_basis") == "lines_unverified"
            else "No price on record")))
    elif money == "total" and h.get("total_basis") == "lines":
        # no copy states a total above 0: the order is worth its priced lines, said so
        facts.append(m.BizFact(label="Total (sum of lines)", value=_m(h, "total")))
    elif money == "value":
        val = h.get("value")
        any_priced = any(r.get("line_amount") is not None and Decimal(str(r["line_amount"])) != 0
                         for r in lines if not _hidden(r, "line_amount"))
        if val is None and not _hidden(h, "value"):
            facts.append(m.BizFact(label="Value", value=m.BizCell(text="No price on record")))
        elif val is not None and Decimal(str(val)) == 0 and not any_priced:
            facts.append(m.BizFact(label="Value", value=m.BizCell(
                text="No price on record")))
        else:
            facts.append(m.BizFact(label="Value", value=_m(h, money)))
    else:
        facts.append(m.BizFact(label="Total", value=_m(h, money)))
        if h.get("header_lines_differ"):
            # the header and its lines disagree: both shown, the order's value is the header
            facts.append(m.BizFact(label="Lines total", value=_m(h, "lines_total")))
    if kind == "sales_order" and lines and all(
            r.get("shipped_quantity") is None and not _hidden(r, "shipped_quantity")
            for r in lines):
        note = "Shipped and still-to-ship quantities are not on these order lines."
    expected = h.get("line_count")
    if isinstance(expected, int) and expected > len(lines):
        note = f"{len(lines)} of {expected} lines shown."
    if kind == "purchase_order":
        # the lines and any sum of them say how many carry no price the view trusts
        unpriced = sum(1 for r in lines if r.get("unit_price") is None and r.get("line_total") is None
                       and not _hidden(r, "unit_price") and not _hidden(r, "line_total"))
        if unpriced:
            note = " ".join(n for n in (note, unverified_lines_note(unpriced, len(lines))) if n)
    built = _built(rows["views_as_of"])
    table = "purchase_orders" if kind == "purchase_order" else "sales_orders"
    return m.BizPage(kind=kind, title=title, subtitle=(
        "Purchase order" if kind == "purchase_order" else "Customer order"), facts=facts,
        sections=[m.BizTable(key="lines", title="Lines", columns=cols, rows=body,
                             total=len(lines), note=note)],
        sources=_sources([], built, (table, f"{table[:-1]}_lines"), h.get("source_systems")),
        as_of=None, took_ms=int((time.perf_counter() - started) * 1000))


MAX_LINES = 500

def record_views() -> list[m.RecordView]:
    """Every list Records offers: one per business view the page door serves, from the
    views' own metadata (``operating.record_lists``)."""
    from operating import record_lists
    return [m.RecordView(view=s.view, title=s.title) for s in record_lists.specs().values()]


_LIST_ENUM_COLS = {
    "status": "status",
    "po_status": "status",
    "order_status": "status",
    "pick_request_status": "status",
    "qc_status": "status",
    "quality_status": "status",
    "verdict": "verdict",
    "aging_bucket": "aging_bucket_cell",
    "quote_kind": "quote_kind",
    "blocked": "status",
    "item_type": "item_type",
    "document_type": "document_type",
    "payee_class": "payee_class",
    "active": "boolean",
}


def _cell(spec_col: Any, row: Mapping[str, Any], href: Optional[str]) -> m.BizCell:
    """One list cell, as its column's kind reads it (money with its currency, a day, a
    number, yes/no, text); the row's link goes on the column named for it."""
    name = spec_col.name
    if spec_col.kind == "money":
        decimals = 4 if name in ("unit_price", "unit_cost") else 2
        return _m(row, name, spec_col.currency, max_decimals=decimals)
    if spec_col.kind == "date":
        return _d(row, name)
    if spec_col.kind == "number":
        return _n(row, name)
    if spec_col.kind == "boolean":
        v = row.get(name)
        return m.BizCell(text=None if v is None else ("Yes" if v else "No"),
                         hidden=v is None and _hidden(row, name))
    return _t(row, name, href, enum_kind=_LIST_ENUM_COLS.get(name, ""))


def _say_why(spec: Any, row: Mapping[str, Any], cells: list[m.BizCell]) -> None:
    """The row's reasons in words on their cells (``ListSpec.reasons``: a status read with its
    ``<column>_reason``), and a BC pilot row said on its status cell (``po_pilot.PILOT_WORDS``)."""
    from operating.po_pilot import PILOT_WORDS
    from operating.unjudged_words import reason_words
    at = {c.name: i for i, c in enumerate(spec.columns)}
    for col, reason_col in spec.reasons:
        words = reason_words(row.get(reason_col))
        if words and col in at and not cells[at[col]].hidden:
            cells[at[col]].why = words
    if spec.pilot and row.get("pilot") is True:
        target = next((c for c in ("status", "verdict") if c in at), None)
        if target is not None:
            cell = cells[at[target]]
            cell.why = PILOT_WORDS + (" " + cell.why if cell.why else "")


def record_list(backend: Any, reader: Any, view: str, *, filters: Optional[Mapping[str, str]] = None,
                q: str = "", sort: str = "", direction: str = "", offset: int = 0,
                limit: int = 25, with_filters: bool = True) -> m.RecordList:
    """A Records list of one business view through the reader's door (a row the reader may
    not read is not here; a cell they may not read is hidden): its columns, filters and sort
    come from the view's metadata (``operating.record_lists``). An unknown view, sort column
    or direction, filter or filter value is refused (``NotFound``), never ignored."""
    from operating import record_lists as rl
    started = time.perf_counter()
    spec = rl.specs().get(view)
    if spec is None or len(q) > rl.MAX_SEARCH:
        raise NotFound(view)
    sort, direction = sort or spec.sort, direction or spec.direction
    if spec.column(sort) is None or direction not in ("asc", "desc"):
        raise NotFound(view)
    bound: dict[str, Any] = {}
    for name, value in (filters or {}).items():
        f = spec.filter(name)
        if f is None or len(value) > rl.MAX_FILTER_VALUE or (
                f.kind == "boolean" and value not in ("", "yes", "no")) or (
                f.kind == "scope" and value not in {v for v, _ in rl.SCOPE_OPTIONS}):
            raise NotFound(view)
        bound[rl.param(name)] = value
    for f in spec.filters:
        bound.setdefault(rl.param(f.name), "")
    if spec.search:
        bound["q"] = q.strip()
    # the SQL sorts on the live-judged days (``record_lists._LIVE_DAYS``): the sales orders'
    # window is exact; a purchase order's days are aged to today after the read, so it reads a window
    late_sort = view == "purchase_orders" and sort == "days_late" and offset + limit <= 400
    fetch_limit = min(500, max(offset + limit + 120, 200)) if late_sort else limit
    fetch_offset = 0 if late_sort else offset
    reads: list[dict[str, Any]] = [
        {"name": rl.list_name(view, sort, direction),
         "params": {**bound, "limit": fetch_limit, "offset": fetch_offset}},
        {"name": f"list__{view}__count", "params": bound}, {"name": "views_as_of"}]
    if spec.scoped:
        reads.append({"name": f"list__{view}__left_out", "params": bound})
    choices = with_filters and any(f.kind == "choice" for f in spec.filters)
    dmark = _door_mark_of(backend, reader) if choices else None
    choices_key = (
        (id(backend), getattr(reader, "key", None), dmark, view,
         tuple(bound.get(k, "") for k in rl.scope_params(spec)))
        if choices and isinstance(dmark, str) and dmark
        else None
    )
    cached_choices: Optional[list[dict[str, Any]]] = None
    if choices_key is not None:
        now_c = time.monotonic()
        with _PAGE_SQL_CACHE_LOCK:
            hit_c = _CHOICES_CACHE.get(choices_key)
            if hit_c is not None and now_c - hit_c[0] < _CHOICES_TTL_S:
                cached_choices = [dict(r) for r in hit_c[1]]
    if choices and cached_choices is None:
        reads.append({"name": f"list__{view}__choices",
                      "params": {k: bound.get(k, "") for k in rl.scope_params(spec)}})
    rows, ids = read(backend, reader, reads, ids=True)
    if cached_choices is not None:
        rows[f"list__{view}__choices"] = cached_choices
    elif choices_key is not None and f"list__{view}__choices" in rows:
        with _PAGE_SQL_CACHE_LOCK:
            _CHOICES_CACHE[choices_key] = (
                time.monotonic(),
                [dict(r) for r in rows[f"list__{view}__choices"]],
            )
            if len(_CHOICES_CACHE) > 256:
                _CHOICES_CACHE.pop(next(iter(_CHOICES_CACHE)))
    total = int(rows[f"list__{view}__count"][0]["n"])
    left_out = [(str(r["kind"]), int(r["n"])) for r in rows.get(f"list__{view}__left_out") or ()]
    first = spec.columns[0].name
    raw_list = list(rows[rl.list_name(view, sort, direction)])
    non_live = (
        _sales_order_non_live_handles(backend, [r.get("handle") for r in raw_list])
        if view == "sales_orders" else set()
    )
    if view in ("sales_orders", "purchase_orders"):
        po_as_of_day = None
        if view == "purchase_orders":
            built_rows = [r.get("built_at") for r in rows.get("views_as_of") or () if r.get("view") == "purchase_orders"]
            if built_rows:
                po_as_of_day = _as_date(built_rows[0])
        cleaned_list: list[dict[str, Any]] = []
        for r in raw_list:
            row_copy = dict(r)
            if view == "sales_orders":
                if _sales_order_live_days_late(row_copy, non_live) is None:
                    row_copy["days_late"] = None
            else:
                row_copy["days_late"] = _purchase_order_live_days_late(
                    row_copy, non_live, as_of_day=po_as_of_day)
            cleaned_list.append(row_copy)
        if late_sort:
            sign = -1 if direction == "desc" else 1
            cleaned_list.sort(
                key=lambda r: (
                    r.get("days_late") is None,
                    sign * int(r["days_late"]) if r.get("days_late") is not None else 0,
                    str(r.get("handle") or ""),
                )
            )
            cleaned_list = cleaned_list[offset : offset + limit]
        raw_list = cleaned_list
    elif view == "batches" and bound.get(rl.param("on_hold")) == "yes":
        released = _batches_released_handles(backend, [r.get("handle") for r in raw_list])
        if released:
            before_n = len(raw_list)
            raw_list = [r for r in raw_list if str(r.get("handle") or "") not in released]
            removed_n = before_n - len(raw_list)
            total = max(len(raw_list), total - removed_n)
    _FALLBACK_OBJ: dict[str, tuple[str, str]] = {
        "batches": ("Batch", "batch_code"),
        "products": ("Product", "item_code"),
        "lots": ("Lot", "lot_number"),
        "sales_invoices": ("SalesInvoice", "invoice_number"),
        "supplier_invoices": ("SupplierInvoice", "document_number"),
    }
    body = []
    for r in raw_list:
        href = _row_url(r, ids)
        if href is None:
            handle = str(r.get("handle") or "").strip()
            door_kind = _KIND_OF_VIEW.get(view)
            if door_kind and handle:
                href = account_url(door_kind, handle)
            elif handle and ":" in handle and "://" not in handle:
                href = object_url(handle.split(":", 1)[0], handle)
            elif view in _FALLBACK_OBJ:
                otype, ref_col = _FALLBACK_OBJ[view]
                ref_val = str(r.get(ref_col) or "").strip()
                if ref_val:
                    href = object_url(otype, ref_val)
        link_col = first
        if href is not None and not clean_text(r.get(first)):
            link_col = next(
                (c.name for c in spec.columns if c.kind == "text" and clean_text(r.get(c.name))),
                first,
            )
        cells = [_cell(c, r, href if c.name == link_col else None) for c in spec.columns]
        _say_why(spec, r, cells)
        body.append(cells)
    offered: list[m.RecordFilter] = []
    if with_filters:
        by_col: dict[str, list[m.RecordFilterOption]] = {}
        for r in rows.get(f"list__{view}__choices", []):
            col_name = str(r["col"])
            raw_val = str(r["value"])
            ek = _LIST_ENUM_COLS.get(col_name, "")
            opt_label = (clean_enum(raw_val, ek) if ek else clean_text(raw_val)) or raw_val
            by_col.setdefault(col_name, []).append(m.RecordFilterOption(
                value=raw_val, label=opt_label, count=int(r["n"])))
        for f in spec.filters:
            options = ([m.RecordFilterOption(value=v, label=lab) for v, lab in rl.SCOPE_OPTIONS]
                       if f.kind == "scope" else
                       [m.RecordFilterOption(value="", label="All")] + by_col.get(f.name, [])
                       if f.kind == "choice" else [
                m.RecordFilterOption(value="", label="All"),
                m.RecordFilterOption(value="yes", label="Yes"),
                m.RecordFilterOption(value="no", label="No")])
            offered.append(m.RecordFilter(key=f.name, label=f.label, options=options))
    built = _built(rows["views_as_of"]).get(view)
    after = offset + len(body)
    return m.RecordList(
        view=view, title=spec.title,
        table=m.BizTable(key=view, title=spec.title, columns=[c.label for c in spec.columns],
                         rows=body, total=total,
                         note=rl.left_out_note(total, left_out, bool(body))),
        column_keys=[c.name for c in spec.columns], sort=sort, direction=direction,
        searchable=bool(spec.search), filters=offered, total=total, offset=offset,
        more=after < total, next_offset=after, as_of=_iso(built))


def _qty(row: Mapping[str, Any], col: str, unit: Optional[str] = None) -> m.BizCell:
    """A quantity with its unit said beside it ("120 kg")."""
    cell = _n(row, col)
    if cell.number is not None and unit:
        cell.number = f"{cell.number} {unit}"
    return cell


def item(backend: Any, reader: Any, handle: str) -> m.BizPage:
    """An item's page: what it is, its stock (its unit and day), recent batches, and what the
    business knows of it (``page_item``: formula, 24 h QC, specs, orders, lots, cost)."""
    from . import page_item
    started = time.perf_counter()
    if not handle:
        raise NotFound("product")
    key = {"handle": handle}
    rows, ids = read(backend, reader, [
        {"name": "product", "params": key},
        {"name": "product_stock", "params": key},
        {"name": "product_batches", "params": {**key, "limit": 25}},
        *page_item.reads(key),
        {"name": "views_as_of"}], ids=True)
    if not rows["product"]:
        raise NotFound("product")
    h = rows["product"][0]
    facts: list[m.BizFact] = []
    for label, col, cell in (
            ("Item code", "item_code", _t),
            ("Type", "item_type", lambda r, c: _t(r, c, enum_kind="item_type")),
            ("Category", "category", _t), ("Unit", "uom", _t),
            ("Active", "active", lambda r, c: _t(r, c, enum_kind="boolean")),
            ("Blocked", "blocked", lambda r, c: _t(r, c, enum_kind="boolean"))):
        if h.get(col) is not None or _hidden(h, col):
            facts.append(m.BizFact(label=label, value=cell(h, col)))
    for label, col in (("Unit cost", "unit_cost"), ("Unit price", "unit_price")):
        if h.get(col) is not None or _hidden(h, col):
            facts.append(m.BizFact(label=label, value=_m(h, col, max_decimals=4)))
    stock = rows["product_stock"]
    facts = page_item.with_units(facts, h, stock) + page_item.item_facts(h)
    batches = rows["product_batches"]
    built = _built(rows["views_as_of"])
    sections = [page_item.batches_section(batches, ids)]
    sections = page_item.item_sections(h, rows) + sections   # the business row's own first
    note = None if stock else "No source states a quantity on hand for this item."
    return m.BizPage(
        kind="product", title=clean_text(h.get("name") or h.get("item_code")) or "Item",
        subtitle="Item", facts=facts, sections=sections,
        sources=_sources([], built, ("products", "stock", "batches", *page_item.VIEWS)) +
        (f". {note}" if note else ""), as_of=_iso(stock[0].get("as_of")) if stock else None,
        took_ms=int((time.perf_counter() - started) * 1000))


def batch(backend: Any, reader: Any, handle: str) -> m.BizPage:
    """A production batch's page: its product, lot, status, dates, quantities and QC."""
    started = time.perf_counter()
    if not handle:
        raise NotFound("batch")
    rows, _ = read(backend, reader, [{"name": "batch", "params": {"handle": handle}},
                                     {"name": "views_as_of"}])
    if not rows["batch"]:
        raise NotFound("batch")
    h = rows["batch"][0]
    facts: list[m.BizFact] = []
    prod_uom = clean_text(h.get("product_uom")) or None
    planned_unit = clean_text(h.get("planned_quantity_unit")) or prod_uom
    produced_unit = clean_text(h.get("produced_quantity_unit")) or planned_unit or prod_uom
    if planned_unit and planned_unit.upper() == "KG":
        planned_unit = "kg"
    if produced_unit and produced_unit.upper() == "KG":
        produced_unit = "kg"
    raw_orders = clean_text(h.get("order_list") or h.get("linked_orders") or "")
    order_tokens = list(dict.fromkeys(
        t.strip() for t in re.split(r"[\r\n,;]+", raw_orders) if t.strip()
    )) if raw_orders else []
    for label, col, cell in (
            ("Product", "product", lambda r, c: _t(r, c, find_url(r.get("item_code") or r.get(c)))),
            ("Item code", "item_code", lambda r, c: _t(r, c, find_url(r.get(c)))),
            ("Lot", "lot_number", lambda r, c: _t(r, c, find_url(r.get(c)))),
            ("Status", "status", lambda r, c: _t(r, c, enum_kind="status")),
            ("QC status", "quality_status", lambda r, c: _t(r, c, enum_kind="status")),
            ("Scheduled", "scheduled_date", _d), ("Made", "realized_date", _d),
            ("Released", "released_date", _d),
            ("Planned", "planned_quantity", lambda r, c: _qty(r, c, planned_unit)),
            ("Produced", "produced_quantity", lambda r, c: _qty(r, c, produced_unit)),
            ("Line", "production_line", _t),
            ("Customer PO", "po_number", lambda r, c: _t(r, c, find_url(r.get(c)))),
            ("Tested by", "tested_by", _t), ("Checked by", "checked_by", _t)):
        if h.get(col) is not None or _hidden(h, col):
            facts.append(m.BizFact(label=label, value=cell(h, col)))
    if order_tokens:
        order_label = "Sales order" if len(order_tokens) == 1 else "Order list"
        facts.append(m.BizFact(
            label=order_label,
            value=m.BizCell(
                text=", ".join(order_tokens),
                href=find_url(order_tokens[0], kind="orders", list_view="sales_orders"),
            ),
        ))
    if h.get("on_hold") is True:
        # a cancelled or unmade batch is on no QC hold (the lists and measures leave it out);
        # its QC status line still says what was recorded
        status_low = str(h.get("status") or "").strip().lower()
        cancelled = status_low == "cancelled"
        produced = h.get("produced_quantity")
        no_output = produced is None or Decimal(str(produced)) == 0
        made_status = status_low in ("realized", "completed", "manufactured", "filled",
                                     "shipped", "released", "closed", "done")
        unmade = not cancelled and not h.get("realized_date") and no_output and not made_status
        hold_reason = clean_text(h.get("hold_reason") or "")
        if cancelled:
            facts.insert(0, m.BizFact(label="Hold", value=m.BizCell(
                text="Cancelled; QC status still reads on hold")))
        elif unmade:
            facts.insert(0, m.BizFact(label="Production", value=m.BizCell(
                text="Not made yet; QC status reads on hold")))
        else:
            facts.insert(0, m.BizFact(label="Hold", value=m.BizCell(
                text="QC holds this batch")))
            if hold_reason:
                facts.insert(1, m.BizFact(label="Hold reason", value=m.BizCell(text=hold_reason)))
    qc = [(label, col) for label, col in (
        ("pH after 24 h", "qc_ph_24h"), ("Viscosity after 24 h", "qc_viscosity_24h"),
        ("Plate count / yeast and mould", "qc_tpc_yeast")) if h.get(col) is not None
        or _hidden(h, col)]
    sections = [m.BizTable(key="qc", title="QC readings", columns=["Reading", "Result"],
                           rows=[[m.BizCell(text=label), _t(h, col)] for label, col in qc],
                           total=len(qc))] if qc else []
    built = _built(rows["views_as_of"])
    return m.BizPage(
        kind="batch", title=_numbered("Batch", h.get("batch_code")), subtitle="Production batch",
        facts=facts, sections=sections, sources=_sources([], built, ("batches",)), as_of=None,
        took_ms=int((time.perf_counter() - started) * 1000))


def supplier_invoice(backend: Any, reader: Any, handle: str) -> m.BizPage:
    """A supplier invoice's page (a Sage payables document or a BC purchase invoice): who
    billed it, its number, type and dates, what it was for and what is still owed."""
    started = time.perf_counter()
    if not handle:
        raise NotFound("supplier_invoice")
    rows, _ = read(backend, reader, [{"name": "supplier_invoice", "params": {"handle": handle}},
                                     {"name": "views_as_of"}])
    if not rows["supplier_invoice"]:
        raise NotFound("supplier_invoice")
    h = rows["supplier_invoice"][0]
    party = _t(h, "supplier", account_url("supplier", h["supplier_handle"])
               if h.get("supplier_handle") else None)
    facts: list[m.BizFact] = [m.BizFact(label="Supplier", value=party)]
    for label, col, cell in (
            ("Supplier code", "supplier_code", _t), ("Document", "document_number", _t),
            ("Type", "document_type", lambda r, c: _t(r, c, enum_kind="document_type")),
            ("Dated", "document_date", _d),
            ("Due", "due_date", _d), ("Amount", "original_amount", _m),
            ("Still owed", "amount_due", _m),
            ("Purchase order", "po_number", lambda r, c: _t(r, c, find_url(r.get(c)))),
            ("For", "description", _t), ("Supplier group", "vendor_group", _t),
            ("Kind of payee", "payee_class", lambda r, c: _t(r, c, enum_kind="payee_class"))):
        if h.get(col) is not None or _hidden(h, col):
            facts.append(m.BizFact(label=label, value=cell(h, col)))
    if h.get("paid") is not None:
        facts.append(m.BizFact(label="Paid", value=m.BizCell(text="Yes" if h["paid"] else "No")))
    if h.get("pilot") is True:
        facts.append(m.BizFact(label="Source", value=m.BizCell(
            text="A Business Central pilot record, not the system of record")))
    built = _built(rows["views_as_of"])
    return m.BizPage(
        kind="supplier_invoice", title=_numbered("Invoice", h.get("document_number")),
        subtitle="Supplier invoice", facts=facts, sections=[],
        sources=_sources([], built, ("supplier_invoices",)), as_of=None,
        took_ms=int((time.perf_counter() - started) * 1000))


def _numbered(word: str, number: Any) -> str:
    """'PO 106093'; a number that already says it ('PO-1', 'PO100587') is said once."""
    text = clean_text(number)
    if not text:
        return word
    return text if text.upper().startswith(word.upper()) else f"{word} {text}".strip()

__all__ = ["SWITCH", "NotFound", "PageDoorUnavailable", "account", "account_url", "batch",
           "codes_text", "item", "late_po", "late_pos", "record_list", "record_views", "on", "order", "read", "search",
           "supplier_invoice"]


# ---- a number several records hold: the record page's choices ------------------------
# A bare PO or order number is no one record (numbers repeat across systems and
# counterparties: two suppliers' orders share a PO100xxx): the page lists the business
# records it names, one per business row (copies of one order are one row), by number and
# counterparty, each read through the reader's door (a row they may not read is left out,
# never counted). At most CHOICES_MOST records are looked at.
CHOICES_MOST = 12
_SYSTEM_WORDS = {"bc": "BC", "portal": "Portal", "filemaker": "FileMaker", "sage": "Sage"}
# a business row's number and counterparty columns, by page kind (the door's own reads)
_CHOICE_COLS = {"purchase_order": ("po_number", "supplier"),
                "sales_order": ("order_number", "customer")}


def _choice_label(row: Mapping[str, Any], number: str, party: str) -> str:
    bits = [row[c] for c in (number, party) if row.get(c) is not None]
    systems = ", ".join(_SYSTEM_WORDS.get(s.strip(), s.strip()) for s in
                        str(row.get("source_systems") or "").split(",") if s.strip())
    status = clean_enum(row.get("status"), "status") or ""
    tail = ", ".join(x for x in (systems, status) if x)
    return join_clean(bits) + (f" ({tail})" if tail else "")


def choices(backend: Any, reader: Any, object_ids: Sequence[str]) -> list[m.ObjectRef]:
    """The records ``object_ids`` name that ``reader`` may open, one per business row.
    Orders open records (preferring BC) ahead of closed/cancelled ones."""
    ranked: list[tuple[int, int, int, m.ObjectRef]] = []
    seen: set[str] = set()
    plain_ids: list[str] = []
    for idx, oid in enumerate(sorted(object_ids)[:CHOICES_MOST]):
        otype = oid.split(":", 1)[0]
        kind = DOOR_KINDS.get(otype)
        if kind not in _CHOICE_COLS or not on(kind):
            plain_ids.append(oid)
            continue
        try:
            handle = resolve(backend, reader, kind, oid)
        except NotFound:
            plain_ids.append(oid)   # no business row: the record's own page
            continue
        if handle in seen:
            continue   # another copy of the same order
        seen.add(handle)
        rows, _ = read(backend, reader, [{"name": kind, "params": {"handle": handle}}])
        if not rows.get(kind):
            continue   # a row this reader may not read: left out, never counted
        row = rows[kind][0]
        st = str(row.get("status") or "").strip().lower()
        st_pri = 0 if st == "open" else (2 if st in ("closed", "cancelled", "canceled") else 1)
        sys_pri = 0 if str(handle).startswith("bc://") else 1
        ranked.append((st_pri, sys_pri, idx, m.ObjectRef(
            object_id=oid, type=otype,
            label=_choice_label(row, *_CHOICE_COLS[kind])[:200],
            open_url=account_url(kind, handle, record=oid))))
    out: list[m.ObjectRef] = [ref for _, _, _, ref in sorted(ranked, key=lambda x: x[:3])]
    if plain_ids:
        worker = getattr(backend, "access_worker", None) or backend.reads
        from .page_core import CORE_PRIORITY
        from .serving import plain
        try:
            words = worker.run(reader, lambda v: v.access.object_words(plain_ids),
                               timeout=_timeout(worker, reader), priority=CORE_PRIORITY)
        except TimeoutError:
            raise PageDoorUnavailable("timeout") from None
        for oid in plain_ids:
            got = (words or {}).get(oid)
            if got is None:
                continue   # not one this reader may read
            otype = oid.split(":", 1)[0]
            base_lbl = str(plain(got.get("display")) or otype)
            binding = oid.split(":", 2)[1] if oid.count(":") >= 2 else ""
            sys_word = (
                "Sage" if "sage_" in binding or binding.startswith("gen.sage") else
                "FileMaker" if "fm_" in binding or "filemaker" in binding else
                "BC" if binding.startswith("bc.") else
                "Portal" if binding.startswith("portal.") else ""
            )
            lbl = f"{base_lbl} ({sys_word})" if sys_word and f"({sys_word})" not in base_lbl else base_lbl
            out.append(m.ObjectRef(object_id=oid, type=otype,
                                   label=lbl[:200],
                                   open_url=object_url(otype, oid)))
    return out


def choices_page(backend: Any, reader: Any, object_type: str, ref: str,
                 object_ids: Sequence[str]) -> m.ObjectPage:
    """The record page of a reference several records hold: its choices (``choices``);
    ``RecordNotFound`` when this reader may open none of them."""
    from .errors import RecordNotFound
    try:
        found = choices(backend, reader, object_ids)
    except PageDoorUnavailable:
        raise TimeoutError("workbench_busy") from None   # as a read worker's: try again
    if not found:
        raise RecordNotFound()
    what, n = found[0].type, len(found)
    text = (f"{n} records have the number {ref}: numbers repeat across systems and "
            "counterparties. Pick the one you mean." if n > 1 else "")
    return m.ObjectPage(object_id=ref, type=what, label=ref, summary=text,
                        status=m.ObjectStatus(state="choose", text=text), choices=found,
                        freshness=m.Freshness(),
                        complete=True)
