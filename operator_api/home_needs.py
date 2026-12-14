"""Home's "Needs you" endpoint and the helpers other pages share.

``build`` is the one per-person model judgement (``operator_api.needs_you`` over
``operating.needs_judgement``, owner 12-09): the regex title cleaning, the kind, section and
badge guessing and the ``needs_rank`` formula that were here are gone. What stays: the
person's remembered dismiss and later choices (``HomeItemStateStore``), the owner's app
notices (``_feedback``, ``_gaps``), and the reader-routing and matter helpers the alerts
page and Assist still read (``reader_routing``, ``reader_suggestion_ownership``,
``are_same_event_raw_matters`` ...), until the rule alerts they serve retire.
"""
from __future__ import annotations

from datetime import date, datetime, time as day_time, timedelta, timezone
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Mapping, Optional
import weakref

from . import models as m
from .page_core import clean_person, clean_subject, clean_text
from .presentation import counted_words, stamps_in_words

LOG = logging.getLogger(__name__)

# guard-ok: display labels for typed source values; no meaning is guessed from these words.
SOURCE_WORDS = {
    "work": "Open work",
    "mail": "Mail",
    "teams": "Teams",
    "mc": "Mission Control",
    "planner": "Planner",
    "alerts": "Alerts",
    "pos": "POs",
    "feedback": "Feedback",
    "gaps": "Gaps",
    "pricing": "Pricing to review",
    "system": "System",
    "projects": "Projects",
}
from operating.time_window import business_today
from operating.briefs import STALE_ALERT_DAYS  # one definition: a late alert older than this is stale
LEGACY_ZOMBIE_DAYS = 365
PRICING_EVENTS = frozenset({
    "price_below_cost",
    "price_below_typical",
    "negative_margin",
    "margin_erosion",
    "customer_price_drop",
})
QC_HOLD_EVENTS = frozenset({"quality_hold", "qc_hold", "lot_on_hold", "batch_hold", "quality_hold_aging"})
PURCHASING_BROADCAST_EVENTS = frozenset({
    "po_late", "late_po", "po_due", "po_undated", "eta_slipped", "vendor_no_reply",
})
SALES_BROADCAST_EVENTS = frozenset({
    "customer_order_at_risk", "customer_order_late", "customer_order_open_long",
    "customer_order_slower_than_usual", "price_below_cost", "price_below_typical",
    "customer_demand_drop", "customer_price_drop", "negative_margin",
})
_HEX24_RE = re.compile(r"^[0-9a-f]{24}$")
_POSSESSIVE_SPACE_RE = re.compile(r"\s+(['\u2019]s)\b")


def _iso(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _moment(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, day_time.min, tzinfo=timezone.utc)
    try:
        text = str(value).replace("Z", "+00:00")
        got = datetime.fromisoformat(text)
        return got if got.tzinfo else got.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _et_now() -> tuple[datetime, date]:
    now = datetime.now(timezone.utc)
    return now, business_today(now)


def _part(source: str, status: str, *, total: Optional[int] = None, note: str = "",
          as_of: Any = None) -> m.HomeNeedPart:
    named = {
        "ok": "ok",
        "partial": "partial",
        "stale": "stale",
        "off": "off",
        "read": "ok",
        "not_connected": "failed",
        "refused": "failed",
    }.get(status, "failed")
    return m.HomeNeedPart(
        source=source,
        label=SOURCE_WORDS.get(source, source),
        status=named,
        note=stamps_in_words(note) or None,
        total=total,
        as_of=_iso(as_of),
    )


def _clean_plain(text: Any) -> str:
    if text is None:
        return ""
    raw = str(text).replace("\u2014", " - ").replace("\u2013", " - ").strip()
    if not raw:
        return ""
    cleaned = clean_text(raw, strip_email_noise=True)
    out = str(counted_words(cleaned) or "").strip() if cleaned else ""
    if out:
        out = _POSSESSIVE_SPACE_RE.sub(r"\1", out)
    return out


def _feedback_item(row: Mapping[str, Any]) -> m.HomeNeedItem:
    label = clean_subject(
        row.get("label") or row.get("question") or row.get("note") or "Feedback",
        fallback="Feedback",
        max_len=160,
    )
    note = _clean_plain(row.get("note") or row.get("expected") or row.get("verdict") or "")
    fid = str(row.get("id") or "")
    return m.HomeNeedItem(
        id=f"feedback:{fid}",
        kind="feedback",
        source="feedback",
        source_label=SOURCE_WORDS["feedback"],
        title=label,
        line=note or "Read the feedback and decide what to do.",
        person=clean_person(row.get("reader_name")),
        basis_at=_iso(row.get("at")),
        action="decide",
        action_label="Triage",
        href=f"/feedback#{fid}",
        object_id=row.get("object_id"),
        object_type=row.get("object_type"),
        rank=1,
    )


def _gap_item(row: Mapping[str, Any]) -> m.HomeNeedItem:
    kind = str(row.get("kind") or "measure")
    name = str(row.get("name") or "")
    asked = int(row.get("asked") or 0)
    times = "once" if asked == 1 else f"{asked} times"
    return m.HomeNeedItem(
        id=f"gap:{kind}:{name}",
        kind="gap",
        source="gaps",
        source_label=SOURCE_WORDS["gaps"],
        title=f"{name} ({kind})",
        line=f"Asked {times}, no definition.",
        basis_at=_iso(row.get("last")),
        action="decide",
        action_label="Define",
        href="/data-health#answers-gaps",
        rank=1,
    )


LEGACY_ZOMBIE_TASK_DAYS = 180
LEGACY_ZOMBIE_PLANNER_PAST_DUE_DAYS = 90
LEGACY_ZOMBIE_WAIT_DAYS = 120


def _is_legacy_zombie_matter(item: Mapping[str, Any], *, now: Optional[datetime] = None) -> bool:
    """True for stale legacy Planner/unupdated task matters (>180d undated Planner,
    >90d past-due recurring/stale Planner task with no recent activity, or >365d unupdated
    task with no future due_at) and ancient undated waits/promises (>120d without an
    upcoming due_at)."""
    kind = str(item.get("kind_of_matter") or "").strip().lower()
    if kind not in ("task", "wait", "promise"):
        return False
    ref = now or _et_now()[0]
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    due = _moment(item.get("due_at"))
    if due is not None and due >= ref:
        return False
    basis = _moment(item.get("basis_at"))
    touched = _moment(item.get("touched_at"))
    last = max((t for t in (basis, touched) if t is not None), default=None)
    if last is None:
        return False
    if kind in ("wait", "promise"):
        if due is None and last < ref - timedelta(days=LEGACY_ZOMBIE_WAIT_DAYS):
            return True
        return False
    # task
    src = str(item.get("source") or item.get("channel") or "").lower()
    note = str(item.get("note") or item.get("detail") or "").lower()
    subj = str(item.get("subject") or "").lower()
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    recs = " ".join(str(r) for r in (detail.get("records") or ())).lower()
    is_planner = (
        "planner" in src
        or "planner" in note
        or subj.startswith("plannertask:")
        or "plannertask:" in recs
    )
    if is_planner and due is None and last < ref - timedelta(days=LEGACY_ZOMBIE_TASK_DAYS):
        return True
    if is_planner and due is not None:
        planner_cutoff = ref - timedelta(days=LEGACY_ZOMBIE_PLANNER_PAST_DUE_DAYS)
        if due < planner_cutoff and last < planner_cutoff:
            return True
    max_cutoff = ref - timedelta(days=LEGACY_ZOMBIE_DAYS)
    if last < max_cutoff and (due is None or due < max_cutoff):
        return True
    return False


def _reader_identities(reader: Any) -> set[str]:
    session = getattr(reader, "session", None)
    raw = [
        getattr(reader, "email", None),
        getattr(reader, "key", None),
        getattr(session, "subject_oid", None),
        *(getattr(session, "identities", ()) or ()),
    ]
    return {str(v).strip().lower() for v in raw if v and str(v).strip().lower() != "unknown"}


_STAFF_ROWS_CACHE_LOCK = threading.Lock()
_STAFF_ROWS_CACHE: weakref.WeakKeyDictionary[Any, tuple[int, str, float, list[dict[str, Any]]]] = weakref.WeakKeyDictionary()
_STAFF_ROWS_CACHE_EPOCH = 0
_STAFF_ROWS_ATTR = "_home_staff_rows_cache"
_STAFF_ROWS_CACHE_TTL_SECONDS = 60.0


def _clear_staff_rows_cache() -> None:
    global _STAFF_ROWS_CACHE_EPOCH
    with _STAFF_ROWS_CACHE_LOCK:
        _STAFF_ROWS_CACHE_EPOCH += 1
        _STAFF_ROWS_CACHE.clear()


def _load_staff_rows(backend: Any) -> list[dict[str, Any]]:
    from operating import autopilot_roster as roster
    pg_dsn = getattr(backend, "pg_dsn", None) if backend is not None else None
    dsn_key = str(pg_dsn) if pg_dsn else None
    if backend is not None and dsn_key is not None:
        now_m = time.monotonic()
        with _STAFF_ROWS_CACHE_LOCK:
            epoch = _STAFF_ROWS_CACHE_EPOCH
            cached = getattr(backend, _STAFF_ROWS_ATTR, None)
            if cached is None:
                try:
                    cached = _STAFF_ROWS_CACHE.get(backend)
                except TypeError:
                    cached = None
            if (
                isinstance(cached, tuple)
                and len(cached) == 4
                and cached[0] == epoch
                and cached[1] == dsn_key
                and (now_m - cached[2]) < _STAFF_ROWS_CACHE_TTL_SECONDS
            ):
                return list(cached[3])
    rows: list[dict[str, Any]] = []
    if backend is not None and dsn_key is not None and callable(getattr(backend, "pg", None)):
        try:
            with backend.pg().connection() as conn:
                if conn.execute("SELECT to_regclass('biz.staff') IS NOT NULL").fetchone()[0]:
                    for pid, name, email, dept, title, reports, manager in conn.execute(
                        "SELECT person_id, COALESCE(to_jsonb(s)->>'name', ''), email, "
                        "to_jsonb(s)->>'department', "
                        "to_jsonb(s)->>'title', "
                        "COALESCE((to_jsonb(s)->>'reports_count')::int, 0), "
                        "COALESCE(to_jsonb(s)->>'manager', '') "
                        "FROM biz.staff s WHERE person_id IS NOT NULL"
                    ).fetchall():
                        rows.append({
                            "person_id": str(pid or "").strip().lower(),
                            "name": str(name or "").strip(),
                            "email": str(email or "").strip().lower(),
                            "department": str(dept or "").strip(),
                            "title": str(title or "").strip(),
                            "reports_count": int(reports or 0),
                            "manager": str(manager or "").strip(),
                        })
        except Exception:  # guard-ok: best-effort staff lookup falls back to org capture
            rows = []
    result = rows or roster._load_staff_rows()
    if backend is not None and dsn_key is not None and rows:
        with _STAFF_ROWS_CACHE_LOCK:
            entry = (_STAFF_ROWS_CACHE_EPOCH, dsn_key, time.monotonic(), list(rows))
            try:
                setattr(backend, _STAFF_ROWS_ATTR, entry)
            except (AttributeError, TypeError):
                try:
                    _STAFF_ROWS_CACHE[backend] = entry
                except TypeError:
                    pass
    return result


def _matched_staff_rows(backend: Any, reader: Any) -> list[dict[str, Any]]:
    idents = _reader_identities(reader)
    if not idents:
        return []
    staff = _load_staff_rows(backend)
    return [
        r for r in staff
        if (r.get("person_id") and str(r["person_id"]).strip().lower() in idents)
        or (r.get("email") and str(r["email"]).strip().lower() in idents)
    ]


# The alert types each broadcast group holds: a group reaches the reader when any of its
# types is routed to them (``briefing.Routing``), never by department or title.
_SCOPE_EVENTS = {"qc": QC_HOLD_EVENTS, "purchasing": PURCHASING_BROADCAST_EVENTS,
                 "sales": SALES_BROADCAST_EVENTS | PRICING_EVENTS}


def reader_routing(backend: Any, reader: Any) -> Any:
    """The reader's ``briefing.Routing`` (``page_sql.reader_scope``: what they chose, what
    the model suggested from their work, the owner every type); None when it cannot be read
    (logged; the caller fails closed)."""
    from . import page_sql
    own = getattr(backend, "alert_routing", None)
    if callable(own):   # a backend that states its own routing (the demo: a fixture)
        return own(reader)
    try:
        return page_sql.reader_scope(backend, reader).routing
    except Exception as error:  # noqa: BLE001 - logged; callers route nothing
        LOG.warning("home needs: routing not read: %s", type(error).__name__)
        return None


def _reader_broadcast_scopes(backend: Any, reader: Any) -> frozenset[str]:
    """Which company-wide broadcast groups (``qc``, ``purchasing``, ``sales``) reach this
    reader when an item is not addressed to them: a group whose alert types are routed to
    them (``reader_routing``). No department, title or org-chart size decides it; routing
    that cannot be read reaches none."""
    routing = reader_routing(backend, reader)
    routes = getattr(routing, "routes", None)
    if not callable(routes):
        return frozenset()
    return frozenset(scope for scope, events in _SCOPE_EVENTS.items()
                     if any(routes(e) for e in events))


_SUGGESTION_PO_RULES = frozenset({
    "po_late", "po_due", "eta_slipped", "vendor_no_reply", "po_undated",
})
_SUGGESTION_MARGIN_RULES = frozenset({"negative_margin"})
_SUGGESTION_CUSTOMER_RULES = frozenset({"customer_order_late", "customer_order_at_risk"})


def _staff_identity_tokens(
    name: str,
    email: str,
    *,
    include_initials: bool = True,
) -> frozenset[str]:
    """Derive normalized matching tokens (email local-part, full name, first name, optional
    initials and 4-char first-name code) for comparing ERP ``purchaser`` / ``salesperson``
    fields against a staff directory row."""
    tokens: set[str] = set()
    em = str(email or "").strip().lower()
    if "@" in em:
        local = em.split("@", 1)[0].strip()
        if local and (include_initials or len(local) >= 3):
            tokens.add(local)
            first_local = re.split(r"[._-]+", local)[0]
            if len(first_local) >= (2 if include_initials else 3):
                tokens.add(first_local)
    nm = " ".join(str(name or "").strip().lower().split())
    if nm:
        tokens.add(nm)
        parts = [re.sub(r"[^a-z]", "", p) for p in nm.split()]
        parts = [p for p in parts if p]
        if parts:
            if len(parts[0]) >= (2 if include_initials else 3):
                tokens.add(parts[0])
            if include_initials and len(parts[0]) >= 4:
                tokens.add(parts[0][:4])
            if len(parts) >= 2:
                if include_initials:
                    tokens.add(parts[0][0] + parts[-1][0])
                tokens.add(f"{parts[0]} {parts[-1]}")
    return frozenset(tokens)


def is_fixture_routing(routing: Any, reader: Any = None) -> bool:
    """True ONLY for isolated fixture or non-employee test/local sessions that carry no
    real employee identity (``basis == "fixture"``, or ``basis == "not_an_employee"`` with
    ``everything=True`` and no email/person_id on ``reader``)."""
    if routing is None:
        return False
    if isinstance(routing, Mapping):
        basis = str(routing.get("basis") or "").strip()
        everything = bool(routing.get("everything", False))
    else:
        basis = str(getattr(routing, "basis", None) or "").strip()
        everything = bool(getattr(routing, "everything", False))
    if basis == "fixture":
        return True
    if basis == "not_an_employee" and everything:
        session = getattr(reader, "session", None)
        has_real_identity = bool(
            getattr(reader, "email", None)
            or getattr(session, "subject_oid", None)
            or (getattr(session, "identities", ()) or ())
        )
        return not has_real_identity
    return False


def reader_suggestion_ownership(
    backend: Any,
    reader: Any,
    *,
    is_fixture: bool = False,
) -> Optional[dict[str, Any]]:
    """Personal draft ownership for ``/api/suggestions`` (Assist Ready drafts). ``None``
    ONLY for fixture readers (``is_fixture=True``). Otherwise: a record whose owner field
    (``purchaser`` on POs, ``salesperson`` on SOs) names the reader is theirs (their own
    names and addresses, never initials for POs); a record naming nobody, or someone else,
    is theirs only when its alert type is routed to them (``reader_routing``: chosen by
    them or suggested from their work). No department or job title decides it; routing
    that cannot be read owns nothing beyond their named records."""
    if is_fixture:
        return None
    routing = reader_routing(backend, reader)
    routes = getattr(routing, "routes", None)

    def routed(rules: frozenset[str]) -> bool:
        return callable(routes) and any(routes(r) for r in rules)
    names: list[tuple[str, str]] = [(str(r.get("name") or ""), str(r.get("email") or ""))
                                    for r in _matched_staff_rows(backend, reader)]
    names.append((str(getattr(reader, "display_name", "") or ""),
                  str(getattr(reader, "email", "") or "")))
    tokens: set[str] = set()
    po_tokens: set[str] = set()
    for name, email in names:
        tokens.update(_staff_identity_tokens(name, email, include_initials=True))
        po_tokens.update(_staff_identity_tokens(name, email, include_initials=False))
    margin = routed(_SUGGESTION_MARGIN_RULES)
    return {
        "purchasing": routed(_SUGGESTION_PO_RULES),
        "finance_margin": margin,
        "finance_all": margin,
        "customer_sales": routed(_SUGGESTION_CUSTOMER_RULES),
        "sales_rep": False,
        "tokens": frozenset(tokens),
        "po_tokens": frozenset(po_tokens),
        "other_sales_tokens": frozenset(),
    }


def suggestion_row_owned_by_reader(
    rule: str,
    owner_code: str,
    ownership: Mapping[str, Any],
) -> bool:
    """Whether one suggestion alert row (given its rule and ERP record owner such as
    ``purchase_orders.purchaser`` or ``sales_orders.salesperson``) belongs in this
    reader's personal ``Needs you`` / ``Ready drafts`` queue."""
    ev = str(rule or "").strip().lower()
    owner_norm = " ".join(str(owner_code or "").strip().lower().split())
    tokens: frozenset[str] = ownership.get("tokens") or frozenset()
    po_tokens: frozenset[str] = ownership.get("po_tokens") if "po_tokens" in ownership else tokens
    if ev in _SUGGESTION_PO_RULES:
        if owner_norm:
            return owner_norm in po_tokens
        return bool(ownership.get("purchasing"))
    if owner_norm and owner_norm in tokens and ev in (_SUGGESTION_MARGIN_RULES
                                                      | _SUGGESTION_CUSTOMER_RULES):
        return True   # the record names the reader as its owner
    if ev in _SUGGESTION_MARGIN_RULES:
        if not ownership.get("finance_margin"):
            return False
        if ownership.get("finance_all"):
            return True
        if not owner_norm:
            return True
        if owner_norm in tokens:
            return True
        return False
    if ev in _SUGGESTION_CUSTOMER_RULES:
        # an order naming its salesperson is theirs (above when it is the reader); one naming
        # nobody reaches whoever chose (or was suggested) the type, as POs do
        return bool(ownership.get("customer_sales")) and not owner_norm
    return False


def _feedback(backend: Any, reader: Any, store: Any) -> tuple[list[m.HomeNeedItem], m.HomeNeedPart]:
    from . import feedback as fb
    if store is None or getattr(reader.session, "view_as", False) or not fb.owner_open(reader.session):
        return [], _part("feedback", "off", total=0, note="feedback triage is for the owner")
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        page, _total, _counts = store.list(reader=None, status="new", limit=200, offset=offset)
        rows.extend(page)
        if len(page) < 200:
            break
        offset += len(page)
    viewer = fb.Viewer(backend, reader, rows)
    return (
        [_feedback_item(viewer.entry(r)) for r in rows],
        _part("feedback", "ok", total=len(rows)),
    )


def _gaps(reader: Any) -> tuple[list[m.HomeNeedItem], m.HomeNeedPart]:
    """Unresolved Ask/Genie gap alerts ("Asked N times, no definition.") surfaced on the owner's
    Needs-you list; hidden from non-owners and view-as sessions."""
    from operating import gap_list
    from . import feedback as fb
    if getattr(reader.session, "view_as", False) or not fb.owner_open(reader.session):
        return [], _part("gaps", "off", total=0, note="gap alerts are for the owner")
    if gap_list.path() is None:
        return [], _part("gaps", "off", total=0, note="the gap list is not switched on")
    rows = [_gap_item(g) for g in gap_list.counts() if not gap_list.defined(g["kind"], g["name"])]
    return rows, _part("gaps", "ok", total=len(rows))


def are_same_event_raw_matters(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """True when two raw Assist matters (a 'promise'/'wait' and a 'conversation') come from
    the same thread (keys only)."""
    owner_a = str(a.get("owner") or "").strip().lower()
    owner_b = str(b.get("owner") or "").strip().lower()
    if owner_a and owner_b and owner_a != owner_b:
        return False
    kind_a = str(a.get("kind_of_matter") or "").strip().lower()
    kind_b = str(b.get("kind_of_matter") or "").strip().lower()
    pair = {kind_a, kind_b}
    if pair not in ({"promise", "conversation"}, {"wait", "conversation"}, {"promise", "wait"}):
        return False
    # One thread (subject_key) is one event; nothing else merges two matters (audit 12-08 F5:
    # a time window with shared words merged different asks)
    skey_a = str(a.get("subject_key") or "").strip().lower()
    skey_b = str(b.get("subject_key") or "").strip().lower()
    return bool(skey_a and skey_b and skey_a == skey_b)


def raw_matter_richness(item: Mapping[str, Any]) -> tuple[int, int, int, int, int, int]:
    """Preference score when collapsing duplicate raw matters: prefer draft_ready / planned
    conversation items over bare promise or wait items."""
    plan_status = str(item.get("plan_status") or "").strip().lower()
    kind = str(item.get("kind_of_matter") or "").strip().lower()
    return (
        1 if str(item.get("body") or "").strip() else 0,
        1 if plan_status in ("drafted", "planned") else 0,
        1 if kind not in ("promise", "wait") else 0,
        1 if item.get("facts") else 0,
        1 if str(item.get("ask") or "").strip() else 0,
        len(str(item.get("summary") or "")) + len(str(item.get("note") or "")),
    )


class HomeItemStateStore:
    """Persistent per-reader close/dismiss/snooze state for every Home Needs-you item."""

    def __init__(self, path: Optional[Path]) -> None:
        self.path = path
        self._lock = threading.RLock()
        if path is None:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        else:
            from operating.file_modes import keep_private
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            keep_private(path.parent, 0o700)
            self._conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False, isolation_level=None)
            self._conn.execute("PRAGMA journal_mode = WAL")
            keep_private(path, 0o600)
            for side in ("-wal", "-shm"):
                extra = path.with_name(path.name + side)
                if extra.exists():
                    keep_private(extra, 0o600)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS home_item_actions ("
            "reader_key TEXT NOT NULL, item_id TEXT NOT NULL, state TEXT NOT NULL, "
            "until TEXT, at TEXT NOT NULL, reason TEXT, PRIMARY KEY (reader_key, item_id))"
        )

    def set_state(
        self,
        reader_key: str,
        item_id: str,
        state: str,
        *,
        until: Optional[str] = None,
        reason: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        at_iso = ts.isoformat(timespec="seconds").replace("+00:00", "Z")
        until_iso: Optional[str] = None
        if state == "snoozed":
            parsed = _moment(until) if until else ts + timedelta(hours=24)
            if parsed is None or parsed <= ts or parsed > ts + timedelta(days=90):
                from .errors import UserFacing
                raise UserFacing("bad_request", "Snooze needs a time in the next 90 days.", 422)
            until_iso = parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self._lock:
            if state == "open":
                self._conn.execute(
                    "DELETE FROM home_item_actions WHERE reader_key = ? AND item_id = ?",
                    (reader_key, item_id),
                )
            else:
                self._conn.execute(
                    "INSERT INTO home_item_actions (reader_key, item_id, state, until, at, reason) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(reader_key, item_id) DO UPDATE SET "
                    "state = excluded.state, until = excluded.until, at = excluded.at, reason = excluded.reason",
                    (reader_key, item_id, state, until_iso, at_iso, (reason or "").strip() or None),
                )
        return {"item_id": item_id, "state": state, "until": until_iso, "at": at_iso}

    def states(self, reader_key: str) -> list[tuple[str, str, Optional[str]]]:
        """Every remembered choice of the reader: (item id, closed or snoozed, until)."""
        with self._lock:
            return [(str(i), str(st), u) for i, st, u in self._conn.execute(
                "SELECT item_id, state, until FROM home_item_actions WHERE reader_key = ?",
                (reader_key,)).fetchall()]

    def hidden_ids(self, reader_key: str, *, now: Optional[datetime] = None) -> set[str]:
        ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            rows = self._conn.execute(
                "SELECT item_id, state, until FROM home_item_actions WHERE reader_key = ?",
                (reader_key,),
            ).fetchall()
        out: set[str] = set()
        for item_id, state, until in rows:
            if state == "closed":
                out.add(str(item_id))
            elif state == "snoozed":
                due = _moment(until)
                if due is None or due > ts:
                    out.add(str(item_id))
        return out


_STORE_LOCK = threading.Lock()


def item_state_store(backend: Any) -> HomeItemStateStore:
    with _STORE_LOCK:
        got = getattr(backend, "_home_item_actions_store", None)
        if got is not None:
            return got
        base = getattr(backend, "state_dir", None) or getattr(backend, "data_dir", None)
        path = Path(base) / "home-item-actions.sqlite" if base else None
        store = HomeItemStateStore(path)
        setattr(backend, "_home_item_actions_store", store)
        return store


def _propagate_item_state(
    backend: Any,
    reader: Any,
    req: m.HomeItemStateRequest,
    until: Optional[str],
    *,
    item_id: Optional[str] = None,
) -> bool:
    """Best-effort propagation to Assist/Autopilot/Watcher when the Home item backs one."""
    if req.state not in ("closed", "snoozed", "open"):
        return False
    clean_id = (item_id if item_id is not None else req.item_id).strip()
    matter_id = (req.matter_id or "").strip() or (clean_id[len("matter:"):] if clean_id.startswith("matter:") else "")
    if matter_id:
        if req.state == "open":
            if _HEX24_RE.fullmatch(matter_id):
                try:
                    from . import assist_routes
                    return bool(assist_routes.reopen_matter(backend, reader, matter_id, reason=req.reason))
                except Exception:  # guard-ok: universal home restore remains authoritative if matter store unavailable
                    return False
            reopen = getattr(backend, "autopilot_reopen", None)
            if callable(reopen):
                try:
                    return bool(reopen(reader, matter_id, reason=req.reason))
                except Exception:  # guard-ok: universal home restore remains authoritative if queue store unavailable
                    return False
            return False
        prop_until = until
        if req.state == "snoozed" and until:
            from .autopilot_area import SNOOZE_DAYS, _iso as _apa_iso
            parsed_until = _moment(until)
            max_until = datetime.now(timezone.utc) + timedelta(days=SNOOZE_DAYS) - timedelta(seconds=60)
            if parsed_until is not None and parsed_until > max_until:
                prop_until = _apa_iso(max_until)
        decision = "reject" if req.state == "closed" else "snooze"
        body = m.AutopilotDecisionRequest(decision=decision, until=prop_until, note=req.reason)
        if _HEX24_RE.fullmatch(matter_id):
            try:
                from . import assist_routes
                assist_routes.decide_matter(backend, reader, matter_id, body)
                return True
            except Exception:  # guard-ok: universal home close remains authoritative if matter store unavailable
                return False
        decide = getattr(backend, "autopilot_decide", None)
        if callable(decide):
            try:
                decide(reader, matter_id, body)
                return True
            except Exception:  # guard-ok: universal home close remains authoritative if queue item missing
                return False
    watcher_id = (
        clean_id[len("alert:"):]
        if clean_id.startswith("alert:watcher:")
        else (clean_id if clean_id.startswith("watcher:") else "")
    )
    if watcher_id:
        watcher_fn = getattr(backend, "watcher_item_state", None)
        if callable(watcher_fn):
            try:
                wstate = "dismissed" if req.state == "closed" else ("snoozed" if req.state == "snoozed" else "open")
                wuntil: Optional[str] = None
                if wstate == "snoozed" and until:
                    today_utc = datetime.now(timezone.utc).date()
                    cand = until[:10]
                    try:
                        cand_day = date.fromisoformat(cand)
                        if cand_day <= today_utc:
                            cand_day = today_utc + timedelta(days=1)
                        wuntil = cand_day.isoformat()
                    except ValueError:
                        wuntil = (today_utc + timedelta(days=1)).isoformat()
                watcher_fn(reader, watcher_id, m.WatcherItemStateRequest(state=wstate, until=wuntil, reason=req.reason))
                return True
            except Exception:  # guard-ok: universal home close remains authoritative if watcher unavailable
                return False
    return False


def set_home_item_state(backend: Any, reader: Any, req: m.HomeItemStateRequest) -> m.HomeItemStateResponse:
    """Persist a reader's close/snooze/restore action on any Home item and invalidate their
    cached ``home_needs`` screen immediately."""
    item_id = req.item_id.strip()
    store = item_state_store(backend)
    saved = store.set_state(reader.key, item_id, req.state, until=req.until, reason=req.reason)
    propagated = _propagate_item_state(backend, reader, req, saved["until"], item_id=item_id)
    drop = getattr(backend, "_drop_good", None)
    if callable(drop):
        mode = getattr(reader, "mode", None)
        drop((reader.key, mode, ("home_needs",)))
        drop((reader.key, mode, ("home",)))
        drop((reader.key, mode, ("home", "alerts")))
    wrote = getattr(backend, "reader_wrote", None)
    if callable(wrote):
        wrote(reader, ("home_needs", "home", "briefing", "briefing_items"))
    return m.HomeItemStateResponse(
        item_id=saved["item_id"],
        state=saved["state"],
        until=saved["until"],
        at=saved["at"],
        propagated=propagated,
    )


def build(backend: Any, reader: Any, feedback_store: Any = None) -> m.HomeNeeds:
    """Home's "Needs you": the one per-person model judgement (``operator_api.needs_you``)."""
    from . import needs_you
    return needs_you.build(backend, reader, feedback_store)


def reading() -> m.HomeNeeds:
    return m.HomeNeeds(
        status="unknown",
        why="Reading your needs-you list.",
        total=0,
        older_total=0,
        older_after_days=STALE_ALERT_DAYS,
        reading=True,
    )
