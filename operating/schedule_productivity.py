"""The production manager's Schedule page: runs, readiness, QC holds, orders at risk,
inbound supply, production progress and blockers ranked by impact (door-guarded).

Reads strictly through the authenticated reader's guarded PostgreSQL schema
(``<biz_schema>_sql`` via ``operating.ontology_tools_sql.scoped_read``) plus
door-checked ``assist.matters`` / ``assist.matter_items`` in the same snapshot.

Definitions (one each, used by every section):
- **Stale**: no activity for ``STALE_AFTER_DAYS``. Activity is the record's own latest
  date: an order's latest of last activity / order / required date, a matter's last
  message, a task's latest of created / start / due, a PO's latest of order / expected
  date, a batch's made date (else its run date).
  Stale items are kept in their own group, never deleted and never ranked with live work.
- **QC hold**: the Portal states ``quality_status = On-Hold`` on every batch until QC
  releases it, so an unmade batch saying On-Hold is waiting to be made, not held. A
  batch is on QC hold when it is made (``Realized`` or a made date) and its QC status is
  still On-Hold with no release date recorded (a copy that records the release wins).
- **Open batch**: not made and not cancelled, its run date inside the stale window or
  later; older unmade batches are stale plan rows, counted apart.
- **Production relevance** is learned from the records: the departments of the people
  who create runs, test or check batches and buy materials (``learn_production_departments``).
  Orders, POs, runs and QC holds are production records by type.
- **This week / next week**: Monday to Sunday in the business day (``business_today``).

Other rules: no guessed dates or rates (missing ones are counted and said), no
``pilot=true`` test records, no keyword routing (typed columns only), currency order
USD | CAD | functional CAD at Sage's own stored rate.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
import re
from statistics import median
from typing import Any, Callable, Iterable, Literal, Mapping, Optional, Sequence
from urllib.parse import quote

LOG = logging.getLogger(__name__)

from operating import fx_rate
from operating.measures import bc_pilot_sql, test_record_sql
from operating.pg import copies_sql, row_reads
from operating.po_status import business_today
from operating.schedule_productivity_measures import (  # noqa: F401 - re-exported for callers
    PAST_DATE_NOT_LATE,
    PAST_DATE_NOT_LATE_SAYS,
    inbound_pos_sql,
    open_orders_sql,
    po_blockers_sql,
    read_late_orders,
    validate_guarded_schema,
)

BlockerCategory = Literal["qc_hold", "late_order", "material_po", "waiting_on_people", "overdue_task"]
BlockerSeverity = Literal["critical", "high", "medium"]
AreaKind = Literal["department", "planner_plan", "mc_project"]
RunKind = Literal["fill_pack", "bulk"]
RunWeek = Literal["behind", "this", "next"]
CheckState = Literal["ok", "wait", "blocked", "unknown"]
RunVerdict = Literal["done", "ready", "waiting", "blocked", "unchecked"]
OrderRisk = Literal["late", "due_soon", "undated"]

BLOCKER_CATEGORIES: tuple[BlockerCategory, ...] = (
    "qc_hold",
    "late_order",
    "material_po",
    "waiting_on_people",
    "overdue_task",
)
# Impact order: what stops goods being made or shipped first, people and tasks after.
_IMPACT_RANK: dict[str, int] = {c: i for i, c in enumerate(BLOCKER_CATEGORIES)}
BLOCKER_GROUPS = ("active", "stale")

# One staleness definition for every section (see module docstring).
STALE_AFTER_DAYS = 60
# Window for learning which departments do production work from the records.
PRODUCTION_PEOPLE_WINDOW_DAYS = 365
# A department counts as production when its people are named on at least this share
# of the production records that name someone.
PRODUCTION_DEPARTMENT_MIN_SHARE = Decimal("0.02")
# Open matters read per page build (newest first); the total is counted and stated.
MATTERS_READ_LIMIT = 1500
# Rows each list returns; the full count is always returned beside it.
LIST_LIMIT = 200
_AREA_LIMIT = 40

MC_BASE_URL = "https://mc.plxcustomer.io"
MC_GOALS_URL = f"{MC_BASE_URL}/goals"
MC_TASKS_URL = f"{MC_BASE_URL}/tasks/"
PORTAL_BASE_URL = "https://www.plxcustomer.io"
PLANNER_TASK_URL = "https://planner.cloud.microsoft/webui/task/"

_MC_TASK_ID_RE = re.compile(r"\b(TASK-\d+)\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

# Terminal MC stages from the MC 9-stage lifecycle (typed enum values, never keyword guesses).
_MC_TERMINAL_STAGES = frozenset({"merged", "cancelled"})
# Terminal batch statuses excluded from open production backlog / active holds.
_BATCH_CLOSED_STATUSES = frozenset({"cancelled", "realized"})
_BATCH_CANCELLED_STATUSES = frozenset({"cancelled"})
# Open matter kinds that can block work (MC approvals excluded per business rule D2; an open
# "conversation" is a thread with no ask in it, so it is not a blocker).
_SCHEDULE_MATTER_KINDS = ("wait", "promise", "task")


def _parse_date(val: Any) -> Optional[date]:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    text = str(val).strip()
    m = _ISO_DATE_RE.match(text)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _parse_decimal(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    try:
        d = Decimal(str(val).replace(",", "").strip())
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _fmt_money(val: Optional[Decimal]) -> Optional[str]:
    if val is None:
        return None
    return str(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _fmt_rate(val: Optional[Decimal]) -> Optional[str]:
    if val is None:
        return None
    return str(val.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


def _is_pilot(row: Mapping[str, Any]) -> bool:
    raw = row.get("pilot")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "t", "1", "yes")
    return bool(raw)


def _severity_for_age(age_days: Optional[int]) -> BlockerSeverity:
    if age_days is not None and age_days >= 30:
        return "critical"
    if age_days is not None and age_days >= 7:
        return "high"
    return "medium"


def _order_ref(order_list: Any, po_number: Any) -> Optional[str]:
    """A batch's order list as stated, one line per order, repeats said once."""
    lines: list[str] = []
    for line in re.split(r"[\r\n]+", str(order_list or "")):
        text = " ".join(line.split())
        if text and text not in lines:
            lines.append(text)
    return "; ".join(lines)[:160] or (_clean_text(po_number, max_len=40) or None)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _clean_text(val: Any, *, max_len: int = 240) -> str:
    text = " ".join(str(val or "").split()).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _safe_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _json_obj(val: Any) -> dict[str, Any]:
    if isinstance(val, Mapping):
        return dict(val)
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            return dict(parsed) if isinstance(parsed, Mapping) else {}
        except ValueError:
            return {}
    return {}


def _system_label(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return "Workbench"
    if "bc" in text or "business_central" in text or "business central" in text:
        return "Business Central"
    if "sage" in text:
        return "Sage"
    if "portal" in text or "public." in text:
        return "Portal"
    if "mc" in text or "mission" in text:
        return "Mission Control"
    if "planner" in text:
        return "Planner"
    if "teams" in text:
        return "Teams"
    if "email" in text or "mail" in text or "outlook" in text:
        return "Email"
    if "filemaker" in text or "fm" == text:
        return "FileMaker"
    return str(raw).strip()


def _source_open_url(handle: Optional[str]) -> str:
    h = str(handle or "").strip()
    if not h:
        return "/"
    return f"/source?handle={quote(h, safe='')}"


def _matter_links(
    row: Mapping[str, Any],
) -> tuple[str, Optional[str], Optional[str], str, Optional[str]]:
    """Derive exact clickable open_url, optional external_url/label, system, and handle."""
    handles = [str(h).strip() for h in (row.get("handles") or ()) if str(h or "").strip()]
    sources = _json_obj(row.get("sources"))
    rec_handles = [
        str(h).strip()
        for h in (sources.get("records") or ())
        if isinstance(h, str) and h.strip()
    ]
    all_handles = rec_handles + [h for h in handles if h not in rec_handles]
    primary_handle = all_handles[0] if all_handles else None
    subject_key = str(row.get("subject_key") or "").strip()
    source_kind = str(row.get("source") or "").strip().lower()

    # Check for Mission Control task reference
    for candidate in (subject_key, primary_handle or ""):
        m = _MC_TASK_ID_RE.search(candidate)
        if m:
            tid = m.group(1).upper()
            open_u = _source_open_url(primary_handle) if primary_handle else f"{MC_TASKS_URL}{quote(tid, safe='')}"
            return (
                open_u,
                f"{MC_TASKS_URL}{quote(tid, safe='')}",
                "Open in Mission Control",
                "Mission Control",
                primary_handle or tid,
            )

    # Check for Planner task handle
    for h in (subject_key, *all_handles):
        if h.startswith("planner-task://"):
            raw_id = h.split("planner-task://", 1)[1].split("@", 1)[0].strip()
            ext = f"{PLANNER_TASK_URL}{quote(raw_id, safe='')}" if raw_id else None
            return (
                _source_open_url(primary_handle or h),
                ext,
                "Open in Planner" if ext else None,
                "Planner",
                primary_handle or h,
            )

    # Check for mail/teams/ERP handles
    if primary_handle:
        low = primary_handle.lower()
        if low.startswith("graph-mail://"):
            return (_source_open_url(primary_handle), None, None, "Email", primary_handle)
        if low.startswith("teams-chat://") or low.startswith("teams://"):
            return (_source_open_url(primary_handle), None, None, "Teams", primary_handle)
        if low.startswith("bc://"):
            return (_source_open_url(primary_handle), None, None, "Business Central", primary_handle)
        if low.startswith("api://public."):
            return (_source_open_url(primary_handle), None, None, "Portal", primary_handle)
        if low.startswith("api://sage."):
            return (_source_open_url(primary_handle), None, None, "Sage", primary_handle)
        return (_source_open_url(primary_handle), None, None, _system_label(source_kind), primary_handle)

    mid = str(row.get("matter_id") or "").strip()
    sys_name = "Email" if source_kind == "emails" else "Teams" if source_kind == "teams_messages" else _system_label(source_kind or row.get("kind"))
    return (f"/assist?matter={quote(mid, safe='')}" if mid else "/assist", None, None, sys_name, None)


# --------------------------------------------------------------------------- data models


@dataclass(frozen=True)
class TaskThroughput:
    closed_7d: Optional[int]
    closed_prior_7d: Optional[int]
    opened_7d: Optional[int]
    opened_prior_7d: Optional[int]
    mc_closed_7d: Optional[int]
    mc_closed_prior_7d: Optional[int]
    mc_opened_7d: Optional[int]
    mc_opened_prior_7d: Optional[int]
    planner_closed_7d: Optional[int]
    planner_closed_prior_7d: Optional[int]
    planner_opened_7d: Optional[int]
    planner_opened_prior_7d: Optional[int]
    note: Optional[str] = None


@dataclass(frozen=True)
class SalesOrderThroughput:
    closed_7d: Optional[int]
    closed_prior_7d: Optional[int]
    opened_7d: Optional[int]
    opened_prior_7d: Optional[int]
    note: Optional[str] = None


@dataclass(frozen=True)
class ProductionSnapshot:
    """``open_batches``: not made, not cancelled, run date in the stale window or later.
    ``active_holds``: made batches QC has not released, made inside the stale window."""
    open_batches: Optional[int]
    active_holds: Optional[int]
    by_status: dict[str, int] = field(default_factory=dict)
    note: Optional[str] = None
    stale_unmade_batches: Optional[int] = None
    older_holds: Optional[int] = None


@dataclass(frozen=True)
class ProductionProgress:
    """Production done in the last 7 days against the 7 before (``None``: not measured)."""
    batches_made_7d: Optional[int] = None
    batches_made_prior_7d: Optional[int] = None
    runs_done_7d: Optional[int] = None
    runs_done_prior_7d: Optional[int] = None
    orders_shipped_7d: Optional[int] = None
    orders_shipped_prior_7d: Optional[int] = None
    shipments_7d: Optional[int] = None
    shipments_prior_7d: Optional[int] = None
    receipts_7d: Optional[int] = None
    receipts_prior_7d: Optional[int] = None
    note: Optional[str] = None


@dataclass(frozen=True)
class ThroughputSummary:
    window_days: int
    tasks: TaskThroughput
    sales_orders: SalesOrderThroughput
    production: ProductionSnapshot
    progress: ProductionProgress = field(default_factory=ProductionProgress)


@dataclass(frozen=True)
class OpenBacklogSummary:
    open_orders_count: int
    live_orders_count: int
    stale_orders_count: int
    nothing_outstanding_count: int
    past_required_date_count: int
    missing_required_date_count: int
    usd_amount: Optional[str]
    usd_order_count: int
    cad_amount: Optional[str]
    cad_order_count: int
    other_currency_order_count: int
    missing_value_or_currency_count: int
    functional_currency: str
    functional_cad_amount: Optional[str]
    applied_usd_to_cad_rate: Optional[str]
    fx_rate_as_of: Optional[str]
    fx_rate_source: Optional[str]
    missing_fx_rate_order_count: int
    note: Optional[str] = None
    # Open orders with goods still to ship (live + stale), and of those the ones with
    # activity inside the stale window.
    to_ship_count: int = 0
    active_count: int = 0
    # Late sales orders: the catalogue measure ``late_orders`` read through the reader's door
    # (``read_late_orders``; the one figure Home, Insights and Ask give), None when it could not
    # be read; ``late_left_out``: what that measure leaves out, each with its own words and count.
    late_active_count: Optional[int] = None
    late_left_out: tuple[dict[str, Any], ...] = ()
    late_definition: Optional[str] = None
    due_soon_count: int = 0
    undated_active_count: int = 0
    undated_reason: Optional[str] = None


@dataclass(frozen=True)
class ScheduleBlocker:
    blocker_id: str
    category: BlockerCategory
    severity: BlockerSeverity
    title: str
    record_label: str
    handle: Optional[str]
    open_url: str
    external_url: Optional[str]
    external_label: Optional[str]
    system: str
    age_days: Optional[int]
    due_date: Optional[str]
    owner_name: Optional[str]
    owner_department: Optional[str]
    area: Optional[str]
    kind: Optional[str]
    state: Optional[str]
    why: str
    value: Optional[str] = None
    currency: Optional[str] = None
    # Latest dated activity on the record, whether it is stale by that date, whether it
    # touches production (by record type or learned department) and the ranking reason.
    last_activity: Optional[str] = None
    stale: bool = False
    production: bool = False
    impact: Optional[str] = None


@dataclass(frozen=True)
class BlockerSummary:
    """Counts and ages of the active group; the stale group is counted apart."""
    total_blockers: int
    by_category: dict[str, int]
    oldest_blocker_days: Optional[int]
    median_wait_days: Optional[float]
    matters_measured: bool
    matters_note: Optional[str] = None
    stale_blockers: int = 0
    stale_by_category: dict[str, int] = field(default_factory=dict)
    production_blockers: int = 0
    stale_after_days: int = STALE_AFTER_DAYS
    production_departments: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RunCheck:
    key: Literal["bulk", "qc", "materials"]
    state: CheckState
    label: str


@dataclass(frozen=True)
class ScheduledRun:
    run_id: str
    kind: RunKind
    code: str
    product: Optional[str]
    item_code: Optional[str]
    scheduled_date: str
    week: RunWeek
    status: str
    made: bool
    made_date: Optional[str]
    verdict: RunVerdict
    verdict_label: str
    checks: list[RunCheck]
    batch_code: Optional[str]
    handle: Optional[str]
    open_url: str
    days_behind: Optional[int] = None
    waiting_runs: list[str] = field(default_factory=list)
    order_ref: Optional[str] = None


@dataclass(frozen=True)
class RunSummary:
    week_start: str
    week_end: str
    next_week_end: str
    this_week: int
    this_week_done: int
    this_week_ready: int
    this_week_waiting: int
    this_week_blocked: int
    this_week_unchecked: int
    next_week: int
    behind: int
    materials_recorded: int
    materials_runs: int
    note: Optional[str] = None
    # Runs dated before this week and not marked made: ones with a later run of the same
    # item scheduled, and ones dated before last week (inside the stale window). Counted,
    # not listed.
    replanned: int = 0
    older_unmade: int = 0


@dataclass(frozen=True)
class QcHold:
    batch_code: str
    product: Optional[str]
    made_date: Optional[str]
    days_waiting: Optional[int]
    stale: bool
    waiting_runs: list[str]
    order_ref: Optional[str]
    handle: Optional[str]
    open_url: str
    # Open customer orders (with goods to ship) the batch's order list names exactly.
    blocked_orders: list[str] = field(default_factory=list)
    # Who checked / tested the batch, as the batch record states (the people to ask).
    checked_by: Optional[str] = None
    tested_by: Optional[str] = None


@dataclass(frozen=True)
class OrderAtRisk:
    order_number: str
    customer: str
    risk: OrderRisk
    required_date: Optional[str]
    order_date: Optional[str]
    days: Optional[int]
    last_activity: Optional[str]
    stale: bool
    value: Optional[str]
    currency: Optional[str]
    salesperson: Optional[str]
    why: str
    handle: Optional[str]
    open_url: str
    external_url: Optional[str]


@dataclass(frozen=True)
class InboundPo:
    po_number: str
    supplier: str
    order_date: Optional[str]
    expected_date: Optional[str]
    expected_basis: Optional[str]
    days_to_expected: Optional[int]
    late: bool
    stale: bool
    value: Optional[str]
    currency: Optional[str]
    purchaser: Optional[str]
    handle: Optional[str]
    open_url: str


@dataclass(frozen=True)
class InboundReceipt:
    receipt_number: str
    received_date: Optional[str]
    supplier: Optional[str]
    po_number: Optional[str]
    system: str
    handle: Optional[str]
    open_url: str


@dataclass(frozen=True)
class InboundSummary:
    open_pos: int
    late: int
    due_in_window: int
    no_date: int
    no_date_active: int
    received_7d: int
    pos: list[InboundPo] = field(default_factory=list)
    receipts: list[InboundReceipt] = field(default_factory=list)
    note: Optional[str] = None


@dataclass(frozen=True)
class ScheduleAreaRow:
    area_id: str
    area_name: str
    area_kind: AreaKind
    closed_7d: Optional[int]
    opened_7d: Optional[int]
    open_blockers: int
    oldest_blocker_days: Optional[int]
    median_wait_days: Optional[float]
    open_url: Optional[str] = None
    note: Optional[str] = None


@dataclass(frozen=True)
class ScheduleProductivityOverview:
    as_of: date
    mc_goals_url: str
    throughput: ThroughputSummary
    open_backlog: OpenBacklogSummary
    blocker_summary: BlockerSummary
    blockers: list[ScheduleBlocker]
    areas: list[ScheduleAreaRow]
    data_notes: list[str] = field(default_factory=list)
    stale_blockers: list[ScheduleBlocker] = field(default_factory=list)
    runs: list[ScheduledRun] = field(default_factory=list)
    run_summary: Optional[RunSummary] = None
    qc_holds: list[QcHold] = field(default_factory=list)
    orders: list[OrderAtRisk] = field(default_factory=list)
    inbound: Optional[InboundSummary] = None


# --------------------------------------------------------------------------- staff lookup


def _build_staff_index(
    staff_rows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, tuple[str, Optional[str]]], dict[str, str]]:
    """Map lowercased person_id / email / name -> (display_name, department)."""
    by_token: dict[str, tuple[str, Optional[str]]] = {}
    name_to_dept: dict[str, str] = {}
    for row in staff_rows:
        name = _clean_text(row.get("name"), max_len=120)
        dept = _clean_text(row.get("department"), max_len=120) or None
        email = str(row.get("email") or "").strip().lower()
        pid = str(row.get("person_id") or "").strip().lower()
        if not name and email:
            name = email.split("@", 1)[0].replace(".", " ").title()
        if not name:
            continue
        info = (name, dept)
        if pid:
            by_token[pid] = info
        if email:
            by_token[email] = info
            local_part = email.split("@", 1)[0]
            if local_part and local_part not in by_token:
                by_token[local_part] = info
        low_name = name.lower()
        if low_name not in by_token:
            by_token[low_name] = info
        if dept:
            name_to_dept[low_name] = dept
    return by_token, name_to_dept


def _resolve_person(
    raw: Any,
    staff_index: Mapping[str, tuple[str, Optional[str]]],
) -> tuple[Optional[str], Optional[str]]:
    if raw is None:
        return None, None
    if isinstance(raw, (list, tuple)):
        for item in raw:
            name, dept = _resolve_person(item, staff_index)
            if name:
                return name, dept
        return None, None
    text = str(raw).strip()
    if not text or text.lower() in ("none", "null", "[]", "{}"):
        return None, None
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return _resolve_person(parsed, staff_index)
        except ValueError:
            pass
    # Comma/semicolon separated list of assignees: resolve the first named person.
    first = re.split(r"[,;]+", text, maxsplit=1)[0].strip()
    hit = staff_index.get(first.lower())
    if hit:
        return hit
    if "@" in first:
        local = first.split("@", 1)[0].strip().lower()
        if local in staff_index:
            return staff_index[local]
    # Avoid returning raw opaque GUIDs or pool IDs as person names.
    if first.lower().startswith("pool:") or re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", first, re.I
    ):
        return None, None
    return _clean_text(first, max_len=100), None


# --------------------------------------------------------------------------- shared rules

# Plain words for ``sales_orders.required_date_note`` reason codes (``sales_order_status``).
_UNDATED_REASON = {
    "required_date_own_day": "have a required date equal to the order day in the source, an entry default, so it is not used as a ship date",
    "required_date_default": "carry a required date the source fills in by default",
    "no_required_date": "state no required date",
    "required_date_unreadable": "have a required date that cannot be read",
    "required_date_disputed": "have copies that disagree on the required date",
}


def week_bounds(today: date) -> tuple[date, date, date]:
    """(this Monday, this Sunday, next Sunday) for ``today``."""
    start = today - timedelta(days=today.weekday())
    return start, start + timedelta(days=6), start + timedelta(days=13)


def _latest(*vals: Any) -> Optional[date]:
    days = [d for d in (_parse_date(v) for v in vals) if d is not None]
    return max(days) if days else None


def _is_stale(last: Optional[date], today: date) -> bool:
    """Stale when the latest activity is older than ``STALE_AFTER_DAYS``; a record with no
    dated activity at all is stale too (nothing shows it is alive)."""
    return last is None or (today - last).days > STALE_AFTER_DAYS


def learn_production_departments(
    people_rows: Sequence[Mapping[str, Any]],
    staff_rows: Sequence[Mapping[str, Any]],
) -> tuple[list[str], dict[str, int], frozenset[str]]:
    """Who does production work, learned from the records: each row of ``people_rows`` is
    a person named on a production record (``who``) and how many records name them (``n``).
    People resolve to staff (name, mail local part, person id; a bare first name only when
    one staff member has it). A department is a production department when its people hold
    at least ``PRODUCTION_DEPARTMENT_MIN_SHARE`` of the resolved mentions and at least two
    of them do; a person at that share in another department counts alone (one buyer does
    not make the whole department production). Returns the departments (most first), the
    mention count per department, and the person ids of everyone counted."""
    by_token: dict[str, dict[str, Any]] = {}
    for r in staff_rows:
        pid = str(r.get("person_id") or "").strip().lower()
        name = _clean_text(r.get("name"), max_len=120)
        email = str(r.get("email") or "").strip().lower()
        info = {"pid": pid, "name": name, "dept": _clean_text(r.get("department"), max_len=120) or None}
        for key in (pid, email, email.split("@", 1)[0] if email else "", name.lower()):
            if key and key not in by_token:
                by_token[key] = info
    firsts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in staff_rows:
        name = _clean_text(r.get("name"), max_len=120).lower()
        if " " in name:
            firsts[name.split(" ", 1)[0]].append(by_token.get(name) or {})
    per_person: dict[str, int] = defaultdict(int)
    people: dict[str, dict[str, Any]] = {}
    for row in people_rows:
        n = _safe_int(row.get("n")) or 0
        who = str(row.get("who") or "").strip().lower()
        if n <= 0 or not who:
            continue
        hit = by_token.get(who)
        if hit is None and len(firsts.get(who, ())) == 1:
            hit = firsts[who][0]
        if not hit or not hit.get("pid"):
            continue
        per_person[hit["pid"]] += n
        people[hit["pid"]] = hit
    total = sum(per_person.values())
    if total <= 0:
        return [], {}, frozenset()
    floor = PRODUCTION_DEPARTMENT_MIN_SHARE * total
    weights: dict[str, int] = defaultdict(int)
    members: dict[str, set[str]] = defaultdict(set)
    for pid, n in per_person.items():
        dept = people[pid].get("dept")
        if dept:
            weights[dept] += n
            members[dept].add(pid)
    depts = [d for d, w in sorted(weights.items(), key=lambda kv: (-kv[1], kv[0]))
             if Decimal(w) >= floor and len(members[d]) >= 2]
    keep = set(depts)
    ids = {str(r.get("person_id") or "").strip().lower() for r in staff_rows
           if _clean_text(r.get("department"), max_len=120) in keep and str(r.get("person_id") or "").strip()}
    ids |= {pid for pid, n in per_person.items() if Decimal(n) >= floor}
    return depts, {d: weights[d] for d in depts}, frozenset(ids)


# --------------------------------------------------------------------------- runs and readiness


def _word(val: Any) -> str:
    return str(val or "").strip().lower()


def _qc_check(quality: Any, made: bool, released: Any = None) -> RunCheck:
    q = _word(quality)
    rel = _parse_date(released)
    if rel is not None:
        return RunCheck("qc", "ok", f"QC released {rel.isoformat()}")
    if not made:
        return RunCheck("qc", "wait", "QC release follows once the bulk is made")
    if q.startswith("release"):
        return RunCheck("qc", "ok", "QC released")
    if "hold" in q or "quarantin" in q:
        return RunCheck("qc", "blocked", "Made, QC has not released it")
    if q.startswith("reject"):
        return RunCheck("qc", "blocked", "QC rejected it")
    return RunCheck("qc", "unknown", "QC status not stated" if not q else f"QC status: {quality}")


def _verdict(made: bool, checks: Sequence[RunCheck]) -> tuple[RunVerdict, str]:
    if made:
        return "done", "Made"
    states = [c.state for c in checks]
    if "blocked" in states:
        return "blocked", "; ".join(c.label for c in checks if c.state == "blocked")
    if "wait" in states:
        return "waiting", "; ".join(c.label for c in checks if c.state == "wait")
    if states and all(s == "ok" for s in states):
        return "ready", "Bulk, QC and materials ready"
    unknown = [c.label for c in checks if c.state == "unknown"]
    return "unchecked", "; ".join(unknown) or "Readiness not recorded"


def _run_week(sched: date, today: date) -> Optional[RunWeek]:
    """This week, next week, or last week (``behind`` when not made); older dates are
    counted apart (``older_unmade``), not listed."""
    start, end, next_end = week_bounds(today)
    if start <= sched <= end:
        return "this"
    if end < sched <= next_end:
        return "next"
    if start - timedelta(days=7) <= sched < start:
        return "behind"
    return None


def build_runs(
    run_rows: Sequence[Mapping[str, Any]],
    bulk_rows: Sequence[Mapping[str, Any]],
    today: date,
) -> tuple[list[ScheduledRun], RunSummary]:
    """Fill-and-pack runs (assembly orders) and bulk batches scheduled this week or next,
    plus unmade ones behind schedule inside the stale window, each with its readiness.

    Assembly orders held twice (the Portal app and FileMaker copies) count once: the copy
    that carries a bulk batch and material lines wins."""
    start, end, next_end = week_bounds(today)
    by_code: dict[str, Mapping[str, Any]] = {}
    for r in run_rows:
        code = _clean_text(r.get("order_number"), max_len=60)
        if r.get("code_disagree") and r.get("handle"):
            # its copies state two codes (the column joins them, none chosen): kept as its
            # own run under its handle, its code said as the copies state it
            code = f"{r['handle']}"
        # a status its copies state differently (joined, "Cancelled / Released") is no one
        # status: never read as cancelled
        if not code or (not r.get("status_disagree")
                        and _word(r.get("status")).startswith("cancel")):
            continue
        prev = by_code.get(code)
        score = (1 if r.get("batch_code") else 0, _safe_int(r.get("comps")) or 0)
        if prev is None or score > (1 if prev.get("batch_code") else 0, _safe_int(prev.get("comps")) or 0):
            by_code[code] = r

    runs: list[ScheduledRun] = []
    waiting_by_batch: dict[str, list[str]] = defaultdict(list)
    materials_runs = materials_recorded = replanned = older_unmade = 0
    for code, r in by_code.items():
        sched = _parse_date(r.get("scheduled_date"))
        if sched is None:
            continue
        made_dt = _parse_date(r.get("realized_date"))
        made = _word(r.get("status")) == "realized" or made_dt is not None
        # copies stating two codes: the run is said as they state it (none chosen)
        shown = _clean_text(r.get("code_disagree"), max_len=120) or code
        if r.get("batch_handle") and not made:
            waiting_by_batch[str(r["batch_handle"])].append(shown)
        week = _run_week(sched, today)
        if not made and sched < start and r.get("has_later"):
            replanned += 1
            continue
        if week is None and not made and sched < start:
            older_unmade += 1
            continue
        if week is None or (week == "behind" and made):
            continue
        checks: list[RunCheck] = []
        batch = _clean_text(r.get("batch_code"), max_len=40) or None
        if batch:
            b_status = _word(r.get("b_status"))
            b_made = b_status == "realized" or _parse_date(r.get("b_made")) is not None
            b_sched = _parse_date(r.get("b_sched"))
            if b_made:
                made_on = _parse_date(r.get("b_made"))
                checks.append(RunCheck("bulk", "ok", f"Bulk {batch} made" + (f" {made_on.isoformat()}" if made_on else "")))
            elif b_status.startswith("cancel"):
                checks.append(RunCheck("bulk", "blocked", f"Bulk {batch} was cancelled"))
            elif b_sched is not None and b_sched > sched:
                checks.append(RunCheck("bulk", "blocked", f"Bulk {batch} is scheduled {b_sched.isoformat()}, after this run"))
            else:
                checks.append(RunCheck("bulk", "wait", f"Bulk {batch} not made yet" + (f" (scheduled {b_sched.isoformat()})" if b_sched else "")))
            checks.append(_qc_check(r.get("b_quality"), b_made, r.get("b_released")))
        else:
            checks.append(RunCheck("bulk", "unknown", "No bulk batch linked in the Portal"))
            checks.append(RunCheck("qc", "unknown", "QC follows the bulk batch, none linked"))
        comps = _safe_int(r.get("comps")) or 0
        ready = _safe_int(r.get("comps_ready")) or 0
        if not made:  # coverage is stated over the runs still to make
            materials_runs += 1
            materials_recorded += 1 if comps > 0 else 0
        if comps > 0:
            state: CheckState = "ok" if ready >= comps else "wait"
            checks.append(RunCheck("materials", state, f"{ready} of {comps} material lines have a lot assigned"))
        else:
            checks.append(RunCheck("materials", "unknown", "Material lines not recorded for this run"))
        verdict, label = _verdict(made, checks)
        behind = (today - sched).days if (not made and sched < today) else None
        handle = str(r.get("handle") or "").strip() or None
        runs.append(ScheduledRun(
            run_id=f"ao:{code}", kind="fill_pack", code=shown,
            product=_clean_text(r.get("product"), max_len=140) or None,
            item_code=_clean_text(r.get("item_code"), max_len=60) or None,
            scheduled_date=sched.isoformat(), week=week, status=_clean_text(r.get("status_disagree"), max_len=120) or _clean_text(r.get("status"), max_len=30) or "Unknown",
            made=made, made_date=made_dt.isoformat() if made_dt else None, verdict=verdict, verdict_label=label,
            checks=checks, batch_code=batch, handle=handle, open_url=_source_open_url(handle),
            days_behind=behind, order_ref=None,
        ))

    seen_bulk: set[str] = set()
    for b in bulk_rows:
        code = _clean_text(b.get("batch_code"), max_len=40)
        st = _word(b.get("status"))
        if not code or code in seen_bulk or st.startswith("cancel"):
            continue
        sched = _parse_date(b.get("scheduled_date"))
        if sched is None:
            continue
        made_dt = _parse_date(b.get("realized_date"))
        made = st == "realized" or made_dt is not None
        week = _run_week(sched, today)
        seen_bulk.add(code)
        if not made and sched < start and b.get("has_later"):
            replanned += 1
            continue
        if week is None and not made and sched < start:
            older_unmade += 1
            continue
        if week is None or (week == "behind" and made):
            continue
        handle = str(b.get("handle") or "").strip() or None
        # A bulk batch's own readiness is its raw materials (not recorded per batch in
        # the captured data); QC applies once it is made.
        checks = [RunCheck("materials", "unknown", "Raw material lines not recorded for batches")]
        if made:
            checks.insert(0, _qc_check(b.get("quality_status"), True, b.get("released_date")))
        verdict, label = _verdict(made, checks)
        order_ref = _order_ref(b.get("order_list"), b.get("po_number"))
        runs.append(ScheduledRun(
            run_id=f"batch:{code}", kind="bulk", code=code,
            product=_clean_text(b.get("product"), max_len=140) or None,
            item_code=_clean_text(b.get("item_code"), max_len=60) or None,
            scheduled_date=sched.isoformat(), week=week, status=_clean_text(b.get("status"), max_len=30) or "Unknown",
            made=made, made_date=made_dt.isoformat() if made_dt else None, verdict=verdict, verdict_label=label,
            checks=checks, batch_code=code, handle=handle, open_url=_source_open_url(handle),
            days_behind=(today - sched).days if (not made and sched < today) else None,
            waiting_runs=sorted(waiting_by_batch.get(handle or "", [])), order_ref=order_ref,
        ))

    week_order = {"behind": 0, "this": 1, "next": 2}
    runs.sort(key=lambda x: (week_order[x.week], x.scheduled_date, 0 if x.kind == "bulk" else 1, x.code))
    this = [x for x in runs if x.week == "this"]
    summary = RunSummary(
        week_start=start.isoformat(), week_end=end.isoformat(), next_week_end=next_end.isoformat(),
        this_week=len(this),
        this_week_done=sum(1 for x in this if x.verdict == "done"),
        this_week_ready=sum(1 for x in this if x.verdict == "ready"),
        this_week_waiting=sum(1 for x in this if x.verdict == "waiting"),
        this_week_blocked=sum(1 for x in this if x.verdict == "blocked"),
        this_week_unchecked=sum(1 for x in this if x.verdict == "unchecked"),
        next_week=sum(1 for x in runs if x.week == "next"),
        behind=sum(1 for x in runs if x.week == "behind"),
        materials_recorded=materials_recorded,
        materials_runs=materials_runs,
        note=(f"Material lines are recorded for {materials_recorded} of {materials_runs} fill and pack runs "
              "still to make; labels are packaging lines and are not typed apart in the item master.")
        if materials_runs else None,
        replanned=replanned,
        older_unmade=older_unmade,
    )
    return runs, summary


def qc_hold_sql(schema: str) -> str:
    """The one read of the made batches on QC hold (module text: made, QC status On-Hold, no
    release recorded, not cancelled) with the unmade runs that fill from each (``waiting_runs``),
    over ``schema``'s ``batches`` and ``assembly_orders``: a reader's guarded schema (the
    Schedule page, the Ask) or the store's own (the Assist matters cycle,
    ``operating.assist_record_checks``)."""
    return f"""
        SELECT b.batch_code, b.product, b.realized_date, b.scheduled_date, b.order_list,
               b.po_number, b.handle, b.tested_by, b.checked_by,
               array_remove(array_agg(DISTINCT coalesce({copies_sql.disagreement("a", "order_number", "code")}, a.order_number)), NULL) AS waiting_runs
        FROM {schema}.batches b
        LEFT JOIN {schema}.assembly_orders a
               ON a.batch_handle = b.handle
              AND lower(coalesce(a.status, '')) NOT IN ('realized', 'cancelled')
              AND a.realized_date IS NULL
        WHERE (lower(coalesce(b.status, '')) = 'realized' OR b.realized_date IS NOT NULL)
          AND coalesce(b.on_hold, false) AND b.released_date IS NULL
          AND lower(coalesce(b.status, '')) <> 'cancelled'
        GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9
        """


def is_open_to_ship(row: Mapping[str, Any]) -> bool:
    """Whether a sales order row is an order of record still open with something to ship
    (the one rule the backlog, the late orders and a QC hold's blocked orders use)."""
    if row.get("of_record") is False:
        return False
    if str(row.get("status") or "").strip().lower() != "open":
        return False
    return str(row.get("open_state") or "").strip().lower() != "nothing_outstanding"


def build_qc_holds(
    rows: Sequence[Mapping[str, Any]],
    today: date,
    open_orders: Optional[Mapping[str, str]] = None,
) -> list[QcHold]:
    """Made batches whose QC status is still On-Hold, the ones blocking work first, with
    the unmade runs that fill from them (``waiting_runs``) and the open customer orders
    (``open_orders``: order number -> customer) their order list names exactly."""
    out: list[QcHold] = []
    open_orders = open_orders or {}
    for r in rows:
        code = _clean_text(r.get("batch_code"), max_len=40)
        if not code:
            continue
        made = _parse_date(r.get("realized_date"))
        handle = str(r.get("handle") or "").strip() or None
        waiting = [w for w in (r.get("waiting_runs") or ()) if w]
        order_ref = _order_ref(r.get("order_list"), r.get("po_number"))
        tokens = re.split(r"[\s,;]+", str(r.get("order_list") or "")) + [str(r.get("po_number") or "")]
        blocked = sorted({f"{t} {open_orders[t]}".strip() for t in (x.strip() for x in tokens) if t and t in open_orders})
        out.append(QcHold(
            checked_by=_clean_text(r.get("checked_by"), max_len=80) or None,
            tested_by=_clean_text(r.get("tested_by"), max_len=80) or None,
            blocked_orders=blocked,
            batch_code=code, product=_clean_text(r.get("product"), max_len=140) or None,
            made_date=made.isoformat() if made else None,
            days_waiting=(today - made).days if made else None,
            stale=_is_stale(made, today), waiting_runs=sorted(set(str(w) for w in waiting)),
            order_ref=order_ref, handle=handle, open_url=_source_open_url(handle),
        ))
    out.sort(key=lambda h: (h.stale, -(len(h.waiting_runs) + len(h.blocked_orders)),
                            h.days_waiting if h.days_waiting is not None else 10**6, h.batch_code))
    return out


# an assembly order realized by one copy's status while another copy states another: its
# status is empty (none chosen); counted apart from runs done and said in the note
_RUN_DISPUTED = (copies_sql.disputed("a", "status", "status") + " AND "
                 + copies_sql.some_copy("a", "status", "lower(btrim(v)) = 'realized'"))


def build_progress(counts: Optional[Mapping[str, Any]]) -> ProductionProgress:
    if counts is None:
        return ProductionProgress(note="not measured")
    g = lambda k: _safe_int(counts.get(k))  # noqa: E731
    disputed = g("runs_disputed_7d")
    said = [_clean_text(counts.get("note")) or ""]
    if disputed:
        said.append(f"{disputed} more run{'s' if disputed != 1 else ''} in the last 7 days "
                    "realized by one system's status while another system states another "
                    "(systems disagree): not counted in runs done")
    return ProductionProgress(
        batches_made_7d=g("batches_made_7d"), batches_made_prior_7d=g("batches_made_prior_7d"),
        runs_done_7d=g("runs_done_7d"), runs_done_prior_7d=g("runs_done_prior_7d"),
        orders_shipped_7d=g("orders_shipped_7d"), orders_shipped_prior_7d=g("orders_shipped_prior_7d"),
        shipments_7d=g("shipments_7d"), shipments_prior_7d=g("shipments_prior_7d"),
        receipts_7d=g("receipts_7d"), receipts_prior_7d=g("receipts_prior_7d"),
        note="; ".join(x for x in said if x) or None,
    )


def build_inbound(
    po_rows: Sequence[Mapping[str, Any]],
    receipt_rows: Sequence[Mapping[str, Any]],
    today: date,
    staff_index: Optional[Mapping[str, tuple[str, Optional[str]]]] = None,
) -> InboundSummary:
    """Every open purchase order as open_purchase_orders counts them (late first, then by
    expected date, then the undated newest first) and the receipts of the last 7 days."""
    _start, _end, next_end = week_bounds(today)
    pos: list[InboundPo] = []
    late = due = no_date = no_date_active = 0
    for r in po_rows:
        if "counted_late" in r:
            pass    # the loader's rows are open_purchase_orders' own (a BC pilot order counts)
        elif _word(r.get("status")) != "open":
            continue
        promised = _parse_date(r.get("promised_date"))
        requested = _parse_date(r.get("requested_date"))
        expected = promised or requested
        order_dt = _parse_date(r.get("order_date"))
        is_late = (bool(r["counted_late"]) if "counted_late" in r
                   else _word(r.get("verdict")) == "late" or (expected is not None and expected < today))
        stale = _is_stale(_latest(order_dt, expected), today)
        if expected is None:
            no_date += 1
            if not stale:
                no_date_active += 1
        if is_late:
            late += 1
        elif expected is not None and expected <= next_end:
            due += 1
        handle = str(r.get("handle") or "").strip() or None
        po_no = _clean_text(r.get("po_number"), max_len=60) or "PO"
        owner, _dept = _resolve_person(r.get("purchaser"), staff_index or {})
        pos.append(InboundPo(
            po_number=po_no, supplier=_clean_text(r.get("supplier"), max_len=100) or "Supplier not stated",
            order_date=order_dt.isoformat() if order_dt else None,
            expected_date=expected.isoformat() if expected else None,
            expected_basis="supplier promised" if promised else ("requested" if requested else None),
            days_to_expected=(expected - today).days if expected else None,
            late=is_late, stale=stale,
            value=_fmt_money(_parse_decimal(r.get("total"))),
            currency=str(r.get("total_currency") or "").strip().upper() or None,
            purchaser=owner, handle=handle,
            open_url=f"/po/{quote(po_no, safe='')}" if po_no != "PO" else _source_open_url(handle),
        ))
    far = date.max.toordinal()
    pos.sort(key=lambda p: (
        0 if p.late else 1 if p.expected_date else 2,
        _parse_date(p.expected_date).toordinal() if p.expected_date else far,
        -(_parse_date(p.order_date).toordinal() if p.order_date else 0),
        p.po_number,
    ))
    receipts: list[InboundReceipt] = []
    for r in receipt_rows:
        handle = str(r.get("handle") or "").strip() or None
        rd = _parse_date(r.get("received_date"))
        receipts.append(InboundReceipt(
            receipt_number=_clean_text(r.get("receipt_number"), max_len=60) or "Receipt",
            received_date=rd.isoformat() if rd else None,
            supplier=_clean_text(r.get("supplier"), max_len=100) or None,
            po_number=_clean_text(r.get("po_number"), max_len=60) or None,
            system=_system_label(r.get("source_systems")), handle=handle,
            open_url=_source_open_url(handle),
        ))
    receipts.sort(key=lambda x: (x.received_date or "", x.receipt_number), reverse=True)
    note = None
    if no_date:
        note = (f"{no_date} of {len(pos)} open purchase orders state no supplier promised or "
                f"requested date; they are listed by order date.")
    return InboundSummary(
        open_pos=len(pos), late=late, due_in_window=due, no_date=no_date,
        no_date_active=no_date_active, received_7d=len(receipts),
        pos=pos[:LIST_LIMIT], receipts=receipts[:LIST_LIMIT], note=note,
    )


# --------------------------------------------------------------------------- pure builder


def _median_or_none(values: Sequence[int]) -> Optional[float]:
    if not values:
        return None
    return round(float(median(values)), 1)


def _in_window(d: Optional[date], start_inclusive: date, end_inclusive: date) -> bool:
    return d is not None and start_inclusive <= d <= end_inclusive


def build_schedule_productivity_overview(
    *,
    as_of: Optional[date] = None,
    sales_orders: Optional[Sequence[Mapping[str, Any]]] = None,
    purchase_orders: Optional[Sequence[Mapping[str, Any]]] = None,
    batches: Optional[Sequence[Mapping[str, Any]]] = None,
    tasks: Optional[Sequence[Mapping[str, Any]]] = None,
    mc_projects: Optional[Sequence[Mapping[str, Any]]] = None,
    mc_buckets: Optional[Sequence[Mapping[str, Any]]] = None,
    matters: Optional[Sequence[Mapping[str, Any]]] = None,
    staff: Optional[Sequence[Mapping[str, Any]]] = None,
    fx_rates: Optional[Sequence[Mapping[str, Any]]] = None,
    # Optional pre-aggregated SQL counts (used by fast PG path to avoid streaming all 75k closed SOs / 12k tasks)
    sales_order_throughput: Optional[Mapping[str, Any]] = None,
    task_throughput: Optional[Mapping[str, Any]] = None,
    production_counts: Optional[Mapping[str, Any]] = None,
    area_task_aggregates: Optional[Sequence[Mapping[str, Any]]] = None,
    matters_measured: bool = True,
    matters_note: Optional[str] = None,
    run_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    bulk_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    qc_hold_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    progress_counts: Optional[Mapping[str, Any]] = None,
    inbound_po_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    receipt_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    production_people: Optional[Sequence[Mapping[str, Any]]] = None,
    matters_total: Optional[int] = None,
    matters_stale: Optional[int] = None,
    late_orders: Optional[Mapping[str, Any]] = None,
) -> ScheduleProductivityOverview:
    """Assemble Jesse's schedule & productivity overview from real measured records.

    Works both from raw row sequences (unit tests / small datasets) and from
    pre-aggregated PG summaries + top blocker slices (fast production reads).
    """
    today = as_of or business_today()
    cur_start = today - timedelta(days=6)  # 7-day inclusive window [today-6, today]
    prev_start = today - timedelta(days=13)
    prev_end = today - timedelta(days=7)

    staff_index, _ = _build_staff_index(staff or ())
    data_notes: list[str] = []
    week_start, _week_end, next_week_end = week_bounds(today)
    prod_depts, prod_weights, prod_ids = learn_production_departments(production_people or (), staff or ())
    prod_dept_set = {d.lower() for d in prod_depts}
    prod_names = {_clean_text(r.get("name"), max_len=100).lower() for r in staff or ()
                  if str(r.get("person_id") or "").strip().lower() in prod_ids}
    if prod_depts:
        data_notes.append(
            "Production departments, learned from who creates runs, tests or checks batches and "
            f"buys materials in the last {PRODUCTION_PEOPLE_WINDOW_DAYS} days: "
            + ", ".join(f"{d} ({prod_weights[d]} records)" for d in prod_depts) + "."
        )

    def _is_prod_dept(dept: Optional[str], name: Optional[str] = None) -> bool:
        return (bool(dept) and str(dept).strip().lower() in prod_dept_set) or (
            bool(name) and str(name).strip().lower() in prod_names)

    # --- 1. FX rates from real non-pilot Sage sales_invoices ---
    usd_to_cad: Optional[Decimal] = None
    fx_as_of: Optional[str] = None
    fx_by_currency: dict[str, tuple[Decimal, Optional[date]]] = {"CAD": (Decimal("1"), today)}
    for row in fx_rates or ():
        cur = str(row.get("currency") or row.get("total_currency") or "").strip().upper()
        inv_dt = _parse_date(row.get("invoice_date") or row.get("as_of"))
        # the one meaning of a rate (``fx_rate``): usable and stating its source and date, else
        # it is never applied (the audit's rule, so a backlog converts what the audit converts)
        stated = fx_rate.read(row.get("exchange_rate"), row.get("source_systems"),
                              inv_dt.isoformat() if inv_dt else None)
        rate = stated.rate if stated.attributed else None
        if not cur or rate is None:
            continue
        existing = fx_by_currency.get(cur)
        if existing is None or (inv_dt is not None and (existing[1] is None or inv_dt >= existing[1])):
            fx_by_currency[cur] = (rate, inv_dt)
    if "USD" in fx_by_currency:
        usd_to_cad, usd_dt = fx_by_currency["USD"]
        fx_as_of = usd_dt.isoformat() if usd_dt else None

    # --- 2. Sales Orders: throughput + open backlog + late order blockers ---
    so_list = list(sales_orders or ())
    so_measured = sales_orders is not None or sales_order_throughput is not None

    if sales_order_throughput is not None:
        so_tp = SalesOrderThroughput(
            closed_7d=_safe_int(sales_order_throughput.get("closed_7d")),
            closed_prior_7d=_safe_int(sales_order_throughput.get("closed_prior_7d")),
            opened_7d=_safe_int(sales_order_throughput.get("opened_7d")),
            opened_prior_7d=_safe_int(sales_order_throughput.get("opened_prior_7d")),
            note=_clean_text(sales_order_throughput.get("note")) or None,
        )
    elif sales_orders is not None:
        c7 = cp7 = o7 = op7 = 0
        for r in so_list:
            if r.get("of_record") is False:
                continue
            od = _parse_date(r.get("order_date"))
            if _in_window(od, cur_start, today):
                o7 += 1
            elif _in_window(od, prev_start, prev_end):
                op7 += 1
            st = str(r.get("status") or "").strip().lower()
            la = _parse_date(r.get("last_activity"))
            if st == "closed":
                if _in_window(la, cur_start, today):
                    c7 += 1
                elif _in_window(la, prev_start, prev_end):
                    cp7 += 1
        so_tp = SalesOrderThroughput(
            closed_7d=c7,
            closed_prior_7d=cp7,
            opened_7d=o7,
            opened_prior_7d=op7,
            note=None,
        )
    else:
        so_tp = SalesOrderThroughput(
            closed_7d=None,
            closed_prior_7d=None,
            opened_7d=None,
            opened_prior_7d=None,
            note="not measured",
        )

    open_orders_count = 0
    live_orders_count = 0
    stale_orders_count = 0
    nothing_outstanding_count = 0
    past_required_date_count = 0
    missing_required_date_count = 0
    usd_sum = Decimal("0")
    usd_count = 0
    cad_sum = Decimal("0")
    cad_count = 0
    other_cur_count = 0
    other_converted_cad = Decimal("0")
    missing_val_cur_count = 0
    missing_fx_count = 0

    late_order_blockers: list[ScheduleBlocker] = []
    orders_at_risk: list[OrderAtRisk] = []
    to_ship_count = active_count = due_soon_count = undated_active_count = 0
    undated_notes: dict[str, int] = defaultdict(int)
    open_to_ship: dict[str, str] = {}
    # open orders (open_orders counts them) past their required date that late_orders does not
    # count: not listed as late, so their number is said beside the late figure
    past_date_not_late: Optional[int] = None

    if any("counted_open" in r for r in so_list):
        past_date_not_late = 0
    for r in so_list:
        # the loader marks each row with the measures' own conditions (``open_orders_sql``):
        # the open count is open_orders' and the late rows late_orders', one definition; a
        # caller's unmarked rows are read by their fields
        marked = "counted_open" in r
        if marked and r["counted_open"]:
            open_orders_count += 1
        if r.get("of_record") is False:
            continue
        st = str(r.get("status") or "").strip().lower()
        if st != "open":
            continue
        if not marked:
            open_orders_count += 1
        counted_late = bool(r["counted_late"]) if "counted_late" in r else None
        open_state = str(r.get("open_state") or "").strip().lower()
        # the order view states what is owed (12-08): any open state but nothing owed or a copy
        if open_state == "nothing_outstanding":
            nothing_outstanding_count += 1
        elif open_state != "copy_of_record":
            live_orders_count += 1

        req_dt = _parse_date(r.get("required_date"))
        if req_dt is None:
            missing_required_date_count += 1
        if marked and r["counted_open"] and not counted_late and req_dt is not None \
                and req_dt < today:
            past_date_not_late = (past_date_not_late or 0) + 1

        to_ship = is_open_to_ship(r)
        ord_dt = _parse_date(r.get("order_date"))
        last_dt = _latest(r.get("last_activity"), ord_dt, req_dt)
        o_stale = r.get("undated") is None and _is_stale(last_dt, today)
        if to_ship:
            to_ship_count += 1
            if r.get("order_number"):
                open_to_ship[str(r["order_number"]).strip()] = _clean_text(r.get("customer"), max_len=100)
            if not o_stale:
                active_count += 1
            order_no_r = _clean_text(r.get("order_number"), max_len=60) or "Sales Order"
            customer_r = _clean_text(r.get("customer"), max_len=100) or "Customer not stated"
            handle_r = str(r.get("handle") or "").strip() or None
            risk: Optional[OrderRisk] = None
            days: Optional[int] = None
            why_r = ""
            if counted_late or (counted_late is None and req_dt is not None and req_dt < today):
                days = (today - req_dt).days if req_dt is not None else _safe_int(r.get("days_late"))
                risk = "late"
                why_r = (f"Required {req_dt.isoformat()}, {days}d ago" if req_dt is not None
                         else f"{days}d past its required date")
            elif req_dt is not None and req_dt < today:
                # past its date and not counted late by late_orders: a row its stated
                # exclusions leave out is said in their counts, a row open_orders counts in
                # past_date_not_late; the row is not listed as late
                pass
            elif req_dt is not None and req_dt <= next_week_end:
                risk, days = "due_soon", (req_dt - today).days
                why_r = f"Required {req_dt.isoformat()}, in {days}d"
                due_soon_count += 1
            elif req_dt is None:
                risk, days = "undated", (today - ord_dt).days if ord_dt else None
                note_key = str(r.get("required_date_note") or "no_required_date").strip()
                undated_notes[note_key] += 1
                why_r = (f"No ship date in {_system_label(r.get('source_systems'))}; ordered "
                         f"{ord_dt.isoformat()}, {days}d ago") if ord_dt else "No ship date or order date"
                if not o_stale:
                    undated_active_count += 1
            seen_dt = _parse_date(r.get("last_activity"))  # said as is; staleness also counts the order's dates
            if risk is not None:
                if seen_dt is not None:
                    why_r += f"; last activity {seen_dt.isoformat()}"
                sp_name, _sp_dept = _resolve_person(r.get("salesperson"), staff_index)
                if sp_name and re.fullmatch(r"[A-Z0-9]{2,6}", sp_name):
                    sp_name = f"Sales rep {sp_name}"
                orders_at_risk.append(OrderAtRisk(
                    order_number=order_no_r, customer=customer_r, risk=risk,
                    required_date=req_dt.isoformat() if req_dt else None,
                    order_date=ord_dt.isoformat() if ord_dt else None, days=days,
                    last_activity=seen_dt.isoformat() if seen_dt else None,
                    # a late order late_orders counts is never folded away as stale: the
                    # tab counts what the headline counts
                    stale=False if risk == "late" and counted_late else o_stale,
                    value=_fmt_money(_parse_decimal(r.get("value"))),
                    currency=str(r.get("value_currency") or "").strip().upper() or None,
                    salesperson=sp_name, why=why_r, handle=handle_r,
                    open_url=f"/order/{quote(order_no_r, safe='')}" if order_no_r != "Sales Order" else _source_open_url(handle_r),
                    external_url=f"{PORTAL_BASE_URL}/mrp/sales-orders?q={quote(order_no_r, safe='')}" if order_no_r != "Sales Order" else None,
                ))

        val = _parse_decimal(r.get("value"))
        cur = str(r.get("value_currency") or "").strip().upper()
        # Count monetary backlog on every owed open order (or when open_state is unspecified).
        if open_state != "nothing_outstanding":
            if val is None or not cur:
                missing_val_cur_count += 1
            elif cur == "USD":
                usd_sum += val
                usd_count += 1
                if usd_to_cad is None:
                    missing_fx_count += 1
            elif cur == "CAD":
                cad_sum += val
                cad_count += 1
            else:
                other_cur_count += 1
                fx_entry = fx_by_currency.get(cur)
                if fx_entry is not None:
                    other_converted_cad += val * fx_entry[0]
                else:
                    missing_fx_count += 1

        raw_late = _safe_int(r.get("days_late"))
        days_late: Optional[int] = None
        if req_dt is not None and req_dt < today:
            days_late = (today - req_dt).days
        elif raw_late is not None and raw_late > 0 and req_dt is not None:
            days_late = raw_late

        past_due = open_state != "nothing_outstanding" and days_late is not None and days_late > 0
        if past_due:
            past_required_date_count += 1
        if counted_late or (counted_late is None and past_due):
            days_late = days_late if days_late is not None else raw_late
            order_no = _clean_text(r.get("order_number"), max_len=60) or "Sales Order"
            customer = _clean_text(r.get("customer"), max_len=100) or "Unknown customer"
            handle = str(r.get("handle") or "").strip() or None
            owner_name, owner_dept = _resolve_person(r.get("salesperson"), staff_index)
            if owner_name and re.fullmatch(r"[A-Z0-9]{2,6}", owner_name):
                owner_name = f"Sales rep {owner_name}"
                owner_dept = owner_dept or "Sales"
            val_str = _fmt_money(val)
            why_parts = [f"Past required date {req_dt.isoformat()} by {days_late}d"
                         if req_dt is not None else f"Past its required date by {days_late}d"]
            if open_state and open_state != "outstanding":
                why_parts.append(f"state: {open_state.replace('_', ' ')}")
            if val_str and cur:
                why_parts.append(f"order value {cur} {val_str}")
            open_u = f"/order/{quote(order_no, safe='')}" if order_no != "Sales Order" else _source_open_url(handle)
            ext_u = f"{PORTAL_BASE_URL}/mrp/sales-orders?q={quote(order_no, safe='')}" if order_no != "Sales Order" else None
            late_order_blockers.append(
                ScheduleBlocker(
                    blocker_id=f"so:{order_no}",
                    category="late_order",
                    severity=_severity_for_age(days_late),
                    title=f"{order_no} · {customer}",
                    record_label=order_no,
                    handle=handle,
                    open_url=open_u,
                    external_url=ext_u,
                    external_label="Open in Portal" if ext_u else None,
                    system=_system_label(r.get("source_systems") or "Portal"),
                    age_days=days_late,
                    due_date=req_dt.isoformat() if req_dt else None,
                    owner_name=owner_name,
                    owner_department=owner_dept,
                    area=owner_dept or "Sales & Customer Orders",
                    kind="late_sales_order",
                    state=open_state or st,
                    why="; ".join(why_parts),
                    value=val_str,
                    currency=cur or None,
                    last_activity=last_dt.isoformat() if last_dt else None,
                    stale=o_stale,
                    production=True,
                    impact="Customer order past its required date",
                )
            )

    # Functional CAD calculation: NEVER guess an FX rate.
    functional_cad: Optional[Decimal] = None
    backlog_notes: list[str] = []
    if not so_measured:
        backlog_notes.append("not measured")
    else:
        if usd_count > 0 and usd_to_cad is None:
            backlog_notes.append("Functional CAD not measured: no real Sage USD->CAD exchange rate found.")
        elif other_cur_count > 0 and missing_fx_count > 0:
            backlog_notes.append(
                f"Functional CAD excludes {_plural(missing_fx_count, 'non-CAD order')} without an observed Sage exchange rate."
            )
            functional_cad = cad_sum + (usd_sum * usd_to_cad if usd_to_cad is not None else Decimal("0")) + other_converted_cad
        else:
            functional_cad = cad_sum + (usd_sum * usd_to_cad if usd_to_cad is not None else Decimal("0")) + other_converted_cad
        if missing_val_cur_count > 0:
            backlog_notes.append(
                f"{_plural(missing_val_cur_count, 'open order')} without a value or currency on record."
            )

    undated_reason = None
    if undated_notes:
        parts = [f"{n} {_UNDATED_REASON.get(k, k.replace('_', ' '))}"
                 for k, n in sorted(undated_notes.items(), key=lambda kv: (-kv[1], kv[0]))]
        undated_reason = "; ".join(parts) + "."
    orders_at_risk.sort(key=lambda o: (
        o.stale, {"late": 0, "due_soon": 1, "undated": 2}[o.risk],
        # late: most recent activity first; due soon: nearest first; undated: oldest first
        -(_parse_date(o.last_activity).toordinal() if o.last_activity else 0) if o.risk == "late" else
        (o.days if o.days is not None else 10**6) if o.risk == "due_soon" else -(o.days or 0),
        o.order_number,
    ))

    open_backlog = OpenBacklogSummary(
        open_orders_count=open_orders_count,
        live_orders_count=live_orders_count,
        stale_orders_count=stale_orders_count,
        nothing_outstanding_count=nothing_outstanding_count,
        past_required_date_count=past_required_date_count,
        missing_required_date_count=missing_required_date_count,
        usd_amount=_fmt_money(usd_sum) if so_measured else None,
        usd_order_count=usd_count,
        cad_amount=_fmt_money(cad_sum) if so_measured else None,
        cad_order_count=cad_count,
        other_currency_order_count=other_cur_count,
        missing_value_or_currency_count=missing_val_cur_count,
        functional_currency="CAD",
        functional_cad_amount=_fmt_money(functional_cad) if functional_cad is not None else None,
        applied_usd_to_cad_rate=_fmt_rate(usd_to_cad),
        fx_rate_as_of=fx_as_of,
        fx_rate_source="Sage sales_invoices exchange_rate" if usd_to_cad is not None else "not measured",
        missing_fx_rate_order_count=missing_fx_count,
        note=" ".join(backlog_notes) or None,
        to_ship_count=to_ship_count,
        active_count=active_count,
        late_active_count=(late_orders or {}).get("count"),
        late_left_out=tuple((late_orders or {}).get("left_out") or ()) + (
            ({"parameter": PAST_DATE_NOT_LATE, "says": PAST_DATE_NOT_LATE_SAYS,
              "n": past_date_not_late},) if past_date_not_late is not None else ()),
        late_definition=(late_orders or {}).get("definition"),
        due_soon_count=due_soon_count,
        undated_active_count=undated_active_count,
        undated_reason=undated_reason,
    )

    # --- 3. Purchase Order / Material Blockers ---
    po_blockers: list[ScheduleBlocker] = []
    for r in purchase_orders or ():
        # a BC pilot order is read like any other and said as pilot (its record class)
        st = str(r.get("status") or "").strip().lower()
        if st in ("closed", "cancelled", "draft"):
            continue
        verdict = str(r.get("verdict") or "").strip().lower()
        promised_dt = _parse_date(r.get("promised_date"))
        requested_dt = _parse_date(r.get("requested_date"))
        order_dt = _parse_date(r.get("order_date"))
        raw_late = _safe_int(r.get("days_late"))

        due_dt = promised_dt or requested_dt
        age_days: Optional[int] = None
        if due_dt is not None and due_dt < today:
            age_days = (today - due_dt).days
        elif raw_late is not None and raw_late > 0:
            age_days = raw_late

        # the loader's rows say whether late_purchase_orders counts them (one definition)
        is_late = (bool(r["counted_late"]) if "counted_late" in r
                   else verdict == "late" or (age_days is not None and age_days > 0))
        unconfirmed_wait = (
            promised_dt is None
            and st == "open"
            and order_dt is not None
            and (today - order_dt).days >= 7
        )
        if not is_late and not unconfirmed_wait:
            continue

        if age_days is None and order_dt is not None:
            age_days = max(0, (today - order_dt).days)

        po_no = _clean_text(r.get("po_number"), max_len=60) or "PO"
        supplier = _clean_text(r.get("supplier"), max_len=100) or "Unknown supplier"
        handle = str(r.get("handle") or "").strip() or None
        owner_name, owner_dept = _resolve_person(r.get("purchaser"), staff_index)
        val = _parse_decimal(r.get("total"))
        cur = str(r.get("total_currency") or "").strip().upper() or None
        val_str = _fmt_money(val)

        if is_late:
            why_parts = []
            if promised_dt is not None and promised_dt < today:
                why_parts.append(f"Past supplier promised date {promised_dt.isoformat()} by {(today - promised_dt).days}d")
            elif requested_dt is not None and requested_dt < today:
                why_parts.append(f"Past requested date {requested_dt.isoformat()} by {(today - requested_dt).days}d")
            elif raw_late is not None and raw_late > 0:
                why_parts.append(f"Late by {raw_late}d")
            else:
                why_parts.append("Marked late in ERP")
            verdict_reason = _clean_text(r.get("verdict_reason"), max_len=140)
            if verdict_reason:
                why_parts.append(verdict_reason)
            if _is_pilot(r):
                why_parts.append("Business Central pilot order")
            kind = "late_po"
        else:
            wait_d = (today - order_dt).days if order_dt else 0
            why_parts = [f"Open {wait_d}d since {order_dt.isoformat()} with no supplier ETA/promised date"]
            kind = "unconfirmed_po"

        po_last = _latest(order_dt, due_dt)
        po_label = po_no if po_no.upper().startswith("PO") else f"PO {po_no}"
        open_u = f"/po/{quote(po_no, safe='')}"
        ext_u = f"{PORTAL_BASE_URL}/mrp/purchase-orders?q={quote(po_no, safe='')}"
        po_blockers.append(
            ScheduleBlocker(
                blocker_id=f"po:{po_no}",
                category="material_po",
                severity=_severity_for_age(age_days),
                title=f"{po_label} · {supplier}",
                record_label=po_label,
                handle=handle,
                open_url=open_u,
                external_url=ext_u,
                external_label="Open in Portal",
                system=_system_label(r.get("source_systems") or "Business Central"),
                age_days=age_days,
                due_date=due_dt.isoformat() if due_dt else None,
                owner_name=owner_name,
                owner_department=owner_dept,
                area=owner_dept or "Purchasing & Materials",
                kind=kind,
                state=verdict if verdict and verdict != "neither" else st,
                why="; ".join(why_parts),
                value=val_str,
                currency=cur,
                last_activity=po_last.isoformat() if po_last else None,
                stale=_is_stale(po_last, today),
                production=True,
                impact="Supplier PO past its date" if kind == "late_po" else "Supplier has given no date",
            )
        )


    # --- 4. Production batches: open plan and QC holds (definitions in the module docstring) ---
    if production_counts is not None:
        prod_snap = ProductionSnapshot(
            open_batches=_safe_int(production_counts.get("open_batches")),
            active_holds=_safe_int(production_counts.get("active_holds")),
            by_status={
                str(k): int(v)
                for k, v in (production_counts.get("by_status") or {}).items()
                if int(v or 0) > 0
            },
            note=_clean_text(production_counts.get("note")) or None,
            stale_unmade_batches=_safe_int(production_counts.get("stale_unmade_batches")),
            older_holds=_safe_int(production_counts.get("older_holds")),
        )
    elif batches is not None:
        open_b = stale_b = hold_recent = hold_old = 0
        by_st: dict[str, int] = defaultdict(int)
        for b in batches:
            st = str(b.get("status") or "").strip()
            st_low = st.lower()
            if st_low in _BATCH_CANCELLED_STATUSES:
                continue
            made_dt = _parse_date(b.get("realized_date"))
            sched_dt = _parse_date(b.get("scheduled_date"))
            if st_low == "realized" or made_dt is not None:
                if bool(b.get("on_hold")) and _parse_date(b.get("released_date")) is None:
                    if _is_stale(made_dt or sched_dt, today):
                        hold_old += 1
                    else:
                        hold_recent += 1
                continue
            if sched_dt is not None and (today - sched_dt).days > STALE_AFTER_DAYS:
                stale_b += 1
                continue
            open_b += 1
            by_st[st or "Unknown"] += 1
        prod_snap = ProductionSnapshot(
            open_batches=open_b,
            active_holds=hold_recent,
            by_status=dict(sorted(by_st.items(), key=lambda kv: (-kv[1], kv[0]))),
            note=None,
            stale_unmade_batches=stale_b,
            older_holds=hold_old,
        )
    else:
        prod_snap = ProductionSnapshot(
            open_batches=None,
            active_holds=None,
            by_status={},
            note="not measured",
        )

    runs, run_summary = build_runs(run_rows or (), bulk_rows or (), today) if run_rows is not None or bulk_rows is not None else ([], None)
    qc_holds = build_qc_holds(qc_hold_rows or (), today, open_to_ship)
    progress = build_progress(progress_counts)
    inbound = build_inbound(inbound_po_rows or (), receipt_rows or (), today, staff_index) if inbound_po_rows is not None else None

    qc_blockers: list[ScheduleBlocker] = []
    for h in qc_holds:
        why = f"Made {h.made_date}, QC has not released it ({h.days_waiting}d)" if h.made_date else "Made, QC has not released it"
        if h.waiting_runs:
            why += f"; runs waiting on it: {', '.join(h.waiting_runs[:6])}"
        if h.blocked_orders:
            why += f"; made for open customer {'orders' if len(h.blocked_orders) > 1 else 'order'} {', '.join(h.blocked_orders)}"
        elif h.order_ref:
            why += f"; the batch notes: {h.order_ref}"
        blocking = bool(h.waiting_runs or h.blocked_orders)
        qc_owner, qc_dept = _resolve_person(h.checked_by or h.tested_by, staff_index)
        if h.checked_by or h.tested_by:
            why += "; " + ", ".join(p for p in (f"tested by {h.tested_by}" if h.tested_by else "",
                                                  f"checked by {h.checked_by}" if h.checked_by else "") if p)
        qc_blockers.append(ScheduleBlocker(
            blocker_id=f"qc:{h.batch_code}", category="qc_hold",
            severity="critical" if blocking else _severity_for_age(h.days_waiting),
            title=f"{h.batch_code}" + (f" · {h.product}" if h.product else ""),
            record_label=h.batch_code, handle=h.handle, open_url=h.open_url,
            external_url=None, external_label=None, system="Portal",
            age_days=h.days_waiting, due_date=None, owner_name=qc_owner, owner_department=qc_dept,
            area="Quality release", kind="qc_hold", state="on_hold", why=why,
            last_activity=h.made_date, stale=h.stale, production=True,
            impact=("Blocks a customer shipment" if h.blocked_orders else
                    f"Blocks {_plural(len(h.waiting_runs), 'run')}" if h.waiting_runs else "Made goods waiting on QC release"),
        ))

    # --- 5. MCTask & PlannerTask Throughput + Overdue Tasks + Area Breakdown ---
    project_names: dict[str, str] = {}
    for p in mc_projects or ():
        f = _json_obj(p.get("fields")) if "fields" in p else dict(p)
        pid = str(f.get("project_id") or p.get("record_id") or "").strip()
        pname = _clean_text(f.get("name") or p.get("label"), max_len=120)
        if pid and pname:
            project_names[pid] = pname

    bucket_to_project: dict[str, tuple[str, str]] = {}
    for bk in mc_buckets or ():
        f = _json_obj(bk.get("fields")) if "fields" in bk else dict(bk)
        bid = str(f.get("bucket_id") or bk.get("record_id") or "").strip()
        pid = str(f.get("project") or "").strip()
        bname = _clean_text(f.get("name") or bk.get("label"), max_len=120)
        if bid:
            pname = project_names.get(pid) or bname or pid or "Mission Control"
            bucket_to_project[bid] = (pid or bid, pname)

    overdue_task_blockers: list[ScheduleBlocker] = []
    # Track per-area stats: key -> {name, kind, closed_7d, opened_7d, ages, open_blockers, open_url}
    area_stats: dict[tuple[AreaKind, str], dict[str, Any]] = {}

    def _area_slot(kind: AreaKind, key: str, name: str, open_url: Optional[str] = None) -> dict[str, Any]:
        slot = area_stats.get((kind, key))
        if slot is None:
            slot = {
                "area_id": f"{kind}:{key}",
                "area_name": name,
                "area_kind": kind,
                "closed_7d": 0,
                "opened_7d": 0,
                "open_blockers": 0,
                "ages": [],
                "open_url": open_url,
            }
            area_stats[(kind, key)] = slot
        return slot

    if area_task_aggregates:
        for agg in area_task_aggregates:
            akind_raw = str(agg.get("area_kind") or "planner_plan")
            akind: AreaKind = (
                akind_raw if akind_raw in ("department", "planner_plan", "mc_project") else "planner_plan"
            )
            akey = str(agg.get("area_key") or agg.get("area_name") or "").strip()
            aname = _clean_text(agg.get("area_name") or akey, max_len=120)
            if not akey or not aname:
                continue
            slot = _area_slot(akind, akey, aname, agg.get("open_url"))
            slot["closed_7d"] += int(agg.get("closed_7d") or 0)
            slot["opened_7d"] += int(agg.get("opened_7d") or 0)
            slot["open_blockers"] += int(agg.get("open_blockers") or 0)
            oldest = _safe_int(agg.get("oldest_blocker_days"))
            if oldest is not None:
                slot["pre_oldest"] = max(slot.get("pre_oldest", 0), oldest)
            med = agg.get("median_wait_days")
            if med is not None:
                try:
                    slot["pre_median"] = round(float(med), 1)
                except (TypeError, ValueError):
                    pass

    mc_c7 = mc_cp7 = mc_o7 = mc_op7 = 0
    pl_c7 = pl_cp7 = pl_o7 = pl_op7 = 0
    have_raw_tasks = tasks is not None

    for t in tasks or ():
        ttype = str(t.get("type") or "").strip()
        f = _json_obj(t.get("fields")) if "fields" in t else dict(t)
        handle = str(t.get("handle") or "").strip() or None

        if ttype == "MCTask":
            stage = str(f.get("stage") or "").strip().lower()
            comp_dt = _parse_date(f.get("completed_at"))
            open_dt = _parse_date(t.get("record_date")) or _parse_date(t.get("first_seen"))
            due_dt = _parse_date(f.get("due_date") or f.get("due_at"))
            bucket_id = str(f.get("bucket") or "").strip()
            proj_key, proj_name = bucket_to_project.get(bucket_id, (bucket_id or "mc", "Mission Control"))

            if not area_task_aggregates:
                slot = _area_slot("mc_project", proj_key, proj_name, MC_BASE_URL)
                if _in_window(comp_dt, cur_start, today):
                    mc_c7 += 1
                    slot["closed_7d"] += 1
                elif _in_window(comp_dt, prev_start, prev_end):
                    mc_cp7 += 1
                if _in_window(open_dt, cur_start, today):
                    mc_o7 += 1
                    slot["opened_7d"] += 1
                elif _in_window(open_dt, prev_start, prev_end):
                    mc_op7 += 1

            is_open = stage not in _MC_TERMINAL_STAGES and comp_dt is None
            if is_open and due_dt is not None and due_dt < today:
                age = (today - due_dt).days
                mc_last = _latest(open_dt, due_dt)
                mc_stale = _is_stale(mc_last, today)
                if not area_task_aggregates and not mc_stale:
                    slot = _area_slot("mc_project", proj_key, proj_name, MC_BASE_URL)
                    slot["open_blockers"] += 1
                    slot["ages"].append(age)
                tid = _clean_text(f.get("task_id") or t.get("record_id"), max_len=40) or "MCTask"
                title = _clean_text(f.get("title") or t.get("label") or tid, max_len=160)
                owner_name, owner_dept = _resolve_person(
                    f.get("assignee") or f.get("accountable_owner"), staff_index
                )
                ext = f"{MC_TASKS_URL}{quote(tid, safe='')}" if _MC_TASK_ID_RE.search(tid) else MC_BASE_URL
                overdue_task_blockers.append(
                    ScheduleBlocker(
                        blocker_id=f"mc:{tid}",
                        category="overdue_task",
                        severity=_severity_for_age(age),
                        title=title,
                        record_label=tid,
                        handle=handle,
                        open_url=_source_open_url(handle) if handle else ext,
                        external_url=ext,
                        external_label="Open in Mission Control",
                        system="Mission Control",
                        age_days=age,
                        due_date=due_dt.isoformat(),
                        owner_name=owner_name,
                        owner_department=owner_dept,
                        area=proj_name,
                        kind="MCTask",
                        state=stage or "open",
                        why=f"MC task past due date {due_dt.isoformat()} by {age}d (stage: {stage or 'open'})",
                        last_activity=mc_last.isoformat() if mc_last else None,
                        stale=mc_stale,
                        production=_is_prod_dept(owner_dept, owner_name),
                        impact="Overdue task",
                    )
                )

        elif ttype == "PlannerTask":
            pct = _safe_int(f.get("percent_complete"))
            comp_dt = _parse_date(f.get("completed_at"))
            created_dt = _parse_date(f.get("created_at")) or _parse_date(t.get("record_date"))
            due_dt = _parse_date(f.get("due_at") or f.get("due_date"))
            plan_title = _clean_text(f.get("plan_title"), max_len=120) or "Planner"
            plan_key = str(f.get("plan_id") or plan_title).strip()

            if not area_task_aggregates:
                slot = _area_slot("planner_plan", plan_key, plan_title)
                if _in_window(comp_dt, cur_start, today):
                    pl_c7 += 1
                    slot["closed_7d"] += 1
                elif _in_window(comp_dt, prev_start, prev_end):
                    pl_cp7 += 1
                if _in_window(created_dt, cur_start, today):
                    pl_o7 += 1
                    slot["opened_7d"] += 1
                elif _in_window(created_dt, prev_start, prev_end):
                    pl_op7 += 1

            bucket_name = _clean_text(f.get("bucket_name"), max_len=80)
            bucket_closed = bucket_name.strip().lower() in {
                "complete", "completed", "done", "closed", "finished", "archived", "cancelled", "canceled",
            }
            is_open = (pct is None or pct < 100) and comp_dt is None and not bucket_closed
            if is_open and due_dt is not None and due_dt < today:
                age = (today - due_dt).days
                pl_last = _latest(created_dt, f.get("start_at"), due_dt)
                pl_stale = _is_stale(pl_last, today)
                if not area_task_aggregates and not pl_stale:
                    slot = _area_slot("planner_plan", plan_key, plan_title)
                    slot["open_blockers"] += 1
                    slot["ages"].append(age)
                raw_id = str(f.get("id") or t.get("record_id") or "").strip()
                title = _clean_text(f.get("title") or t.get("label") or "Planner task", max_len=160)
                owner_name, owner_dept = _resolve_person(f.get("assignees"), staff_index)
                ext = f"{PLANNER_TASK_URL}{quote(raw_id, safe='')}" if raw_id else None
                why = f"Planner task past due date {due_dt.isoformat()} by {age}d"
                if bucket_name:
                    why += f" ({plan_title} / {bucket_name})"
                else:
                    why += f" ({plan_title})"
                overdue_task_blockers.append(
                    ScheduleBlocker(
                        blocker_id=f"planner:{raw_id or handle or title[:32]}",
                        category="overdue_task",
                        severity=_severity_for_age(age),
                        title=title,
                        record_label=plan_title,
                        handle=handle,
                        open_url=_source_open_url(handle),
                        external_url=ext,
                        external_label="Open in Planner" if ext else None,
                        system="Planner",
                        age_days=age,
                        due_date=due_dt.isoformat(),
                        owner_name=owner_name,
                        owner_department=owner_dept,
                        area=plan_title,
                        kind="PlannerTask",
                        state="in_progress" if pct == 50 else "open",
                        why=why,
                        last_activity=pl_last.isoformat() if pl_last else None,
                        stale=pl_stale,
                        production=_is_prod_dept(owner_dept, owner_name),
                        impact="Overdue Planner task",
                    )
                )

    if task_throughput is not None:
        t_mc_c7 = _safe_int(task_throughput.get("mc_closed_7d"))
        t_mc_cp7 = _safe_int(task_throughput.get("mc_closed_prior_7d"))
        t_mc_o7 = _safe_int(task_throughput.get("mc_opened_7d"))
        t_mc_op7 = _safe_int(task_throughput.get("mc_opened_prior_7d"))
        t_pl_c7 = _safe_int(task_throughput.get("planner_closed_7d"))
        t_pl_cp7 = _safe_int(task_throughput.get("planner_closed_prior_7d"))
        t_pl_o7 = _safe_int(task_throughput.get("planner_opened_7d"))
        t_pl_op7 = _safe_int(task_throughput.get("planner_opened_prior_7d"))
        c7 = (t_mc_c7 or 0) + (t_pl_c7 or 0) if (t_mc_c7 is not None or t_pl_c7 is not None) else None
        cp7 = (t_mc_cp7 or 0) + (t_pl_cp7 or 0) if (t_mc_cp7 is not None or t_pl_cp7 is not None) else None
        o7 = (t_mc_o7 or 0) + (t_pl_o7 or 0) if (t_mc_o7 is not None or t_pl_o7 is not None) else None
        op7 = (t_mc_op7 or 0) + (t_pl_op7 or 0) if (t_mc_op7 is not None or t_pl_op7 is not None) else None
        task_tp = TaskThroughput(
            closed_7d=c7,
            closed_prior_7d=cp7,
            opened_7d=o7,
            opened_prior_7d=op7,
            mc_closed_7d=t_mc_c7,
            mc_closed_prior_7d=t_mc_cp7,
            mc_opened_7d=t_mc_o7,
            mc_opened_prior_7d=t_mc_op7,
            planner_closed_7d=t_pl_c7,
            planner_closed_prior_7d=t_pl_cp7,
            planner_opened_7d=t_pl_o7,
            planner_opened_prior_7d=t_pl_op7,
            note=_clean_text(task_throughput.get("note")) or None,
        )
    elif have_raw_tasks:
        task_tp = TaskThroughput(
            closed_7d=mc_c7 + pl_c7,
            closed_prior_7d=mc_cp7 + pl_cp7,
            opened_7d=mc_o7 + pl_o7,
            opened_prior_7d=mc_op7 + pl_op7,
            mc_closed_7d=mc_c7,
            mc_closed_prior_7d=mc_cp7,
            mc_opened_7d=mc_o7,
            mc_opened_prior_7d=mc_op7,
            planner_closed_7d=pl_c7,
            planner_closed_prior_7d=pl_cp7,
            planner_opened_7d=pl_o7,
            planner_opened_prior_7d=pl_op7,
            note=None,
        )
    else:
        task_tp = TaskThroughput(
            closed_7d=None,
            closed_prior_7d=None,
            opened_7d=None,
            opened_prior_7d=None,
            mc_closed_7d=None,
            mc_closed_prior_7d=None,
            mc_opened_7d=None,
            mc_opened_prior_7d=None,
            planner_closed_7d=None,
            planner_closed_prior_7d=None,
            planner_opened_7d=None,
            planner_opened_prior_7d=None,
            note="not measured",
        )

    # --- 6. Open Assist Matters Waiting / Blocked on People ---
    matter_blockers: list[ScheduleBlocker] = []
    seen_matters: set[tuple[str, str]] = set()
    duplicate_matters = 0
    for mrow in matters or ():
        kind = str(mrow.get("kind") or "").strip().lower()
        state = str(mrow.get("state") or "").strip().lower()
        if kind == "approval":
            # Business rule D2: Mission Control approvals stay out of Workbench queues.
            continue
        if kind not in _SCHEDULE_MATTER_KINDS:
            continue
        if state not in ("open", "unverified"):
            continue
        # One matter held by several people (a team task) is one blocker.
        mkey = (kind, str(mrow.get("subject_key") or "").strip() or _clean_text(mrow.get("title")).lower())
        if mkey[1] and mkey in seen_matters:
            duplicate_matters += 1
            continue
        seen_matters.add(mkey)

        basis_dt = _parse_date(mrow.get("basis_at")) or _parse_date(mrow.get("opened_at"))
        due_dt = _parse_date(mrow.get("due_at"))
        wait_days = max(0, (today - basis_dt).days) if basis_dt is not None else None
        owner_name, owner_dept = _resolve_person(mrow.get("owner_person"), staff_index)
        counterpart = _clean_text(mrow.get("counterpart"), max_len=100)
        title = _clean_text(mrow.get("title"), max_len=160) or f"Open {kind}"
        detail = _clean_text(mrow.get("detail"), max_len=160)
        open_u, ext_u, ext_lbl, sys_name, handle = _matter_links(mrow)
        mid = str(mrow.get("matter_id") or "").strip() or title[:24]

        dept_name = owner_dept or "Unassigned Department"
        m_stale = _is_stale(basis_dt, today)
        if not m_stale:
            slot = _area_slot("department", dept_name.lower(), dept_name)
            slot["open_blockers"] += 1
            if wait_days is not None:
                slot["ages"].append(wait_days)

        why_parts: list[str] = []
        if kind == "wait":
            why_parts.append(
                f"Waiting {wait_days}d" + (f" on {counterpart}" if counterpart else "")
                if wait_days is not None
                else f"Waiting" + (f" on {counterpart}" if counterpart else "")
            )
        elif kind == "promise":
            why_parts.append(
                f"Open commitment ({wait_days}d)" + (f" to {counterpart}" if counterpart else "")
                if wait_days is not None
                else "Open commitment"
            )
        elif kind == "task":
            why_parts.append(
                f"Open task matter ({wait_days}d)" if wait_days is not None else "Open task matter"
            )
        else:
            why_parts.append(
                f"Open thread ({wait_days}d)" + (f" with {counterpart}" if counterpart else "")
                if wait_days is not None
                else "Open thread"
            )
        if due_dt is not None:
            why_parts.append(f"due {due_dt.isoformat()}")
        if detail and detail.lower() != title.lower():
            why_parts.append(detail)

        matter_blockers.append(
            ScheduleBlocker(
                blocker_id=f"matter:{mid}",
                category="waiting_on_people",
                severity=_severity_for_age(wait_days),
                title=title,
                record_label=kind.title(),
                handle=handle,
                open_url=open_u,
                external_url=ext_u,
                external_label=ext_lbl,
                system=sys_name,
                age_days=wait_days,
                due_date=due_dt.isoformat() if due_dt else None,
                owner_name=owner_name,
                owner_department=owner_dept,
                area=dept_name,
                kind=kind,
                state=state,
                why="; ".join(why_parts),
                last_activity=basis_dt.isoformat() if basis_dt else None,
                stale=m_stale,
                production=_is_prod_dept(owner_dept, owner_name),
                impact={"promise": "Someone is waiting on us", "wait": "We are waiting on someone",
                        "task": "Open task"}.get(kind, "Open thread"),
            )
        )

    # Also tally department closed/opened 7d from matters when state == 'done' or opened in window
    for mrow in matters or ():
        kind = str(mrow.get("kind") or "").strip().lower()
        if kind == "approval" or kind not in _SCHEDULE_MATTER_KINDS:
            continue
        state = str(mrow.get("state") or "").strip().lower()
        _, owner_dept = _resolve_person(mrow.get("owner_person"), staff_index)
        dept_name = owner_dept or "Unassigned Department"
        done_dt = _parse_date(mrow.get("done_at"))
        opened_dt = _parse_date(mrow.get("opened_at")) or _parse_date(mrow.get("basis_at"))
        if state == "done" and _in_window(done_dt, cur_start, today):
            slot = _area_slot("department", dept_name.lower(), dept_name)
            slot["closed_7d"] += 1
        if _in_window(opened_dt, cur_start, today):
            slot = _area_slot("department", dept_name.lower(), dept_name)
            slot["opened_7d"] += 1

    # --- 7. Combine and rank by impact on what is made and shipped ---
    every = qc_blockers + late_order_blockers + po_blockers + matter_blockers + overdue_task_blockers
    active = [b for b in every if not b.stale]
    stale_list = [b for b in every if b.stale]

    def _recency(b: ScheduleBlocker) -> int:
        d = _parse_date(b.last_activity)
        return -(d.toordinal()) if d else 0

    def _sort_key(b: ScheduleBlocker) -> tuple[Any, ...]:
        # Production work first, then the record type's impact (QC holds and late customer
        # orders stop shipments, late POs stop runs, people and tasks after), runs blocked
        # before anything else of its type, then the most recent activity.
        blocks_runs = 0 if (b.category == "qc_hold" and b.severity == "critical") else 1
        late_po = 0 if b.kind == "late_po" else 1
        return (0 if b.production else 1, _IMPACT_RANK.get(b.category, 9), blocks_runs, late_po,
                _recency(b), -(b.age_days or 0), b.title.lower(), b.blocker_id)

    def _stale_key(b: ScheduleBlocker) -> tuple[Any, ...]:
        return (0 if b.production else 1, _IMPACT_RANK.get(b.category, 9), _recency(b), b.blocker_id)

    active.sort(key=_sort_key)
    stale_list.sort(key=_stale_key)
    all_blockers = active

    by_category = {cat: 0 for cat in BLOCKER_CATEGORIES}
    stale_by_category = {cat: 0 for cat in BLOCKER_CATEGORIES}
    active_ages: list[int] = []
    for b in active:
        by_category[b.category] = by_category.get(b.category, 0) + 1
        if b.age_days is not None:
            active_ages.append(b.age_days)
    for b in stale_list:
        stale_by_category[b.category] = stale_by_category.get(b.category, 0) + 1

    extra_stale_matters = max(0, int(matters_stale or 0))
    if extra_stale_matters:
        stale_by_category["waiting_on_people"] += extra_stale_matters
    if duplicate_matters:
        data_notes.append(f"{_plural(duplicate_matters, 'matter')} held by more than one person counted once.")
    if matters_total is not None and matters is not None:
        loaded = sum(1 for m in matters if str(m.get("state") or "").lower() in ("open", "unverified"))
        if matters_total > loaded:
            data_notes.append(
                f"Waiting on people reads the newest {loaded} of {matters_total} open matters "
                f"active in the last {STALE_AFTER_DAYS} days."
            )
    blocker_summary = BlockerSummary(
        total_blockers=len(active),
        by_category=by_category,
        oldest_blocker_days=max(active_ages) if active_ages else None,
        median_wait_days=_median_or_none(active_ages),
        matters_measured=matters_measured,
        matters_note=matters_note if matters_note else (None if matters_measured else "not measured"),
        stale_blockers=len(stale_list) + extra_stale_matters,
        stale_by_category=stale_by_category,
        production_blockers=sum(1 for b in active if b.production),
        stale_after_days=STALE_AFTER_DAYS,
        production_departments=list(prod_depts),
    )
    # Every blocker is kept; the API pages through them and reports exact totals.
    shown_blockers = active
    shown_stale = stale_list

    # --- 8. Build Per-Team / Area Productivity Table ---
    areas: list[ScheduleAreaRow] = []
    for slot in area_stats.values():
        ages: list[int] = slot["ages"]
        oldest = max(ages) if ages else slot.get("pre_oldest")
        med = _median_or_none(ages) if ages else slot.get("pre_median")
        if (
            slot["closed_7d"] == 0
            and slot["opened_7d"] == 0
            and slot["open_blockers"] == 0
        ):
            continue
        areas.append(
            ScheduleAreaRow(
                area_id=slot["area_id"],
                area_name=slot["area_name"],
                area_kind=slot["area_kind"],
                closed_7d=int(slot["closed_7d"]),
                opened_7d=int(slot["opened_7d"]),
                open_blockers=int(slot["open_blockers"]),
                oldest_blocker_days=oldest,
                median_wait_days=med,
                open_url=slot["open_url"],
                note=None,
            )
        )

    if len(areas) > _AREA_LIMIT:
        data_notes.append(f"Team and area table shows the top {_AREA_LIMIT} of {len(areas)} areas.")
    areas.sort(
        key=lambda a: (
            -a.open_blockers,
            -(a.closed_7d or 0),
            -(a.oldest_blocker_days or 0),
            a.area_name.lower(),
        )
    )

    return ScheduleProductivityOverview(
        as_of=today,
        mc_goals_url=MC_GOALS_URL,
        throughput=ThroughputSummary(
            window_days=7,
            tasks=task_tp,
            sales_orders=so_tp,
            production=prod_snap,
            progress=progress,
        ),
        open_backlog=open_backlog,
        blocker_summary=blocker_summary,
        blockers=shown_blockers,
        areas=areas[:_AREA_LIMIT],
        data_notes=data_notes,
        stale_blockers=shown_stale,
        runs=runs,
        run_summary=run_summary,
        qc_holds=qc_holds,
        orders=orders_at_risk,
        inbound=inbound,
    )


# --------------------------------------------------------------------------- guarded PG loader


def _fetch_dicts(pg: Any, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    cur = pg.execute(row_reads.resolve_on(pg, sql), params)
    cols = [d.name for d in (cur.description or ())]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def load_biz_schedule_inputs_from_pg(
    pg: Any,
    *,
    guarded_schema: str,
    as_of: Optional[date] = None,
    max_per_category: int = 120,
) -> dict[str, Any]:
    """Read all business-view inputs strictly through ``guarded_schema`` (``*_sql``/``*_page``).

    Designed to run inside ``operating.ontology_tools_sql.scoped_read`` so Postgres
    enforces row- and column-level permissions per reader. Every query is indexed
    or tightly scoped so cold latency stays well under 1.5s.
    """
    schema = validate_guarded_schema(guarded_schema)
    today = as_of or business_today()
    cur_start = today - timedelta(days=6)
    prev_start = today - timedelta(days=13)
    prev_end = today - timedelta(days=7)
    cur_start_s = cur_start.isoformat()
    prev_start_s = prev_start.isoformat()
    prev_end_s = prev_end.isoformat()
    today_s = today.isoformat()

    # 1. Sales order throughput (7d vs prior 7d) — date-bounded to hit date index (<5ms)
    so_tp_rows = _fetch_dicts(
        pg,
        f"""
        SELECT
            count(*) FILTER (WHERE status = 'closed' AND last_activity >= %s AND last_activity <= %s) AS closed_7d,
            count(*) FILTER (WHERE status = 'closed' AND last_activity >= %s AND last_activity <= %s) AS closed_prior_7d,
            count(*) FILTER (WHERE order_date >= %s AND order_date <= %s) AS opened_7d,
            count(*) FILTER (WHERE order_date >= %s AND order_date <= %s) AS opened_prior_7d
        FROM {schema}.sales_orders
        WHERE coalesce(of_record, true)
          AND (order_date >= %s OR last_activity >= %s)
        """,
        (cur_start, today, prev_start, prev_end, cur_start, today, prev_start, prev_end, prev_start, prev_start),
    )
    so_tp = so_tp_rows[0] if so_tp_rows else None

    # 2. The open sales orders the open_orders measure sorts (small set: ~500-600 rows), each
    # marked by whether open_orders and late_orders count it: their own conditions (one
    # definition), over the guarded view named as the measures name it
    open_so_rows = _fetch_dicts(pg, open_orders_sql(schema))

    # 3. Latest real Sage exchange rates per currency (no pilot or test invoice; a rate that is
    # usable and states its source, the one meaning of ``fx_rate``; date-bounded for index speed)
    fx_since_90 = today - timedelta(days=90)
    fx_source = "NULLIF(btrim(source_systems), '')"
    fx_sql = f"""
        SELECT DISTINCT ON (upper(total_currency))
               upper(total_currency) AS currency,
               exchange_rate,
               invoice_date,
               {bc_pilot_sql('sales_invoices')} AS pilot,
               {fx_source} AS source_systems
        FROM {schema}.sales_invoices
        WHERE invoice_date >= %s
          AND NOT {test_record_sql('sales_invoices')}
          AND document_kind = 'invoice'
          AND {fx_rate.applied_sql("exchange_rate", fx_source)}
          AND total_currency IS NOT NULL
          AND total_currency <> ''
        ORDER BY upper(total_currency), invoice_date DESC NULLS LAST
    """
    fx_rows = _fetch_dicts(pg, fx_sql, (fx_since_90,))
    if not fx_rows:
        fx_rows = _fetch_dicts(pg, fx_sql, (today - timedelta(days=365),))

    # 4. Late purchase orders (late_purchase_orders) and open ones the supplier has given no
    # date for a week (unconfirmed: said as such, never as late)
    po_rows = _fetch_dicts(
        pg, po_blockers_sql(schema),
        (today - timedelta(days=7), max(200, max_per_category * 2)),
    )

    # 5. Production batches: open plan, stale plan rows and QC holds (module docstring).
    stale_cut = today - timedelta(days=STALE_AFTER_DAYS)
    week_start, _week_end, next_week_end = week_bounds(today)
    made_sql = "(lower(coalesce(status, '')) = 'realized' OR realized_date IS NOT NULL)"
    batch_rows = _fetch_dicts(
        pg,
        f"""
        SELECT coalesce(status, 'Unknown') AS status,
               count(*) FILTER (WHERE NOT {made_sql}
                                  AND (scheduled_date IS NULL OR scheduled_date >= %s)) AS open_cnt,
               count(*) FILTER (WHERE NOT {made_sql} AND scheduled_date < %s) AS stale_cnt,
               count(*) FILTER (WHERE {made_sql} AND coalesce(on_hold, false) AND released_date IS NULL
                                  AND coalesce(realized_date, scheduled_date) >= %s) AS hold_cnt,
               count(*) FILTER (WHERE {made_sql} AND coalesce(on_hold, false) AND released_date IS NULL
                                  AND (coalesce(realized_date, scheduled_date) < %s
                                       OR coalesce(realized_date, scheduled_date) IS NULL)) AS old_hold_cnt
        FROM {schema}.batches
        WHERE lower(coalesce(status, '')) <> 'cancelled'
        GROUP BY 1
        """,
        (stale_cut, stale_cut, stale_cut, stale_cut),
    )
    production_counts = {
        "open_batches": sum(int(r.get("open_cnt") or 0) for r in batch_rows),
        "stale_unmade_batches": sum(int(r.get("stale_cnt") or 0) for r in batch_rows),
        "active_holds": sum(int(r.get("hold_cnt") or 0) for r in batch_rows),
        "older_holds": sum(int(r.get("old_hold_cnt") or 0) for r in batch_rows),
        "by_status": {str(r["status"]): int(r["open_cnt"]) for r in batch_rows if int(r.get("open_cnt") or 0) > 0},
    }

    # 5b. Runs: fill-and-pack runs (assembly orders) and bulk batches from the stale cut
    # (runs behind schedule) to the end of next week, with the linked bulk batch and how
    # many of the run's material lines have a lot assigned.
    # Query record_links and records via bound handle arrays (separate queries) because
    # guarded views are security_barrier views: a LATERAL join cannot push the handle
    # predicate into record_links_to_handle_idx and times out (>15s), whereas bound
    # ANY(%s) hits the btree index in ~15ms.
    run_rows = _fetch_dicts(
        pg,
        f"""
        SELECT a.order_number, a.status, a.product, a.item_code, a.scheduled_date, a.realized_date,
               a.batch_code, a.batch_handle, a.handle,
               {copies_sql.disagreement("a", "order_number", "code")} AS code_disagree,
               {copies_sql.disagreement("a", "status", "status")} AS status_disagree,
               b.status AS b_status, b.quality_status AS b_quality, b.realized_date AS b_made,
               b.scheduled_date AS b_sched, b.released_date AS b_released,
               EXISTS (SELECT 1 FROM {schema}.assembly_orders a2
                       WHERE a2.item_code = a.item_code AND a2.scheduled_date > a.scheduled_date
                         AND a2.handle <> a.handle
                         AND (a2.order_number IS NULL OR a.order_number IS NULL
                              OR a2.order_number <> a.order_number)
                         AND lower(coalesce(a2.status, '')) <> 'cancelled') AS has_later
        FROM {schema}.assembly_orders a
        LEFT JOIN {schema}.batches b ON b.handle = a.batch_handle
        WHERE a.scheduled_date BETWEEN %s AND %s
        """,
        (stale_cut, next_week_end),
    )
    run_handles = sorted({str(r["handle"]) for r in run_rows if r.get("handle")})
    comp_counts: dict[str, tuple[int, int]] = {}
    if run_handles:
        comp_links = _fetch_dicts(
            pg,
            f"""
            SELECT l.to_handle, l.from_handle
            FROM {schema}.record_links l
            WHERE l.to_handle = ANY(%s)
              AND l.link_type = 'AssemblyOrderComponent.component_of'
            """,
            (run_handles,),
        )
        comp_from = sorted({str(r["from_handle"]) for r in comp_links if r.get("from_handle")})
        readable_comps: dict[str, bool] = {}
        if comp_from:
            comp_recs = _fetch_dicts(
                pg,
                f"""
                SELECT cr.handle,
                       (nullif(cr.fields->>'lot_number', '') IS NOT NULL) AS has_lot
                FROM {schema}.records cr
                WHERE cr.handle = ANY(%s)
                """,
                (comp_from,),
            )
            readable_comps = {
                str(r["handle"]): bool(r.get("has_lot"))
                for r in comp_recs
                if r.get("handle")
            }
        for lnk in comp_links:
            th = str(lnk.get("to_handle") or "")
            fh = str(lnk.get("from_handle") or "")
            if not th or fh not in readable_comps:
                continue
            prev_total, prev_ready = comp_counts.get(th, (0, 0))
            comp_counts[th] = (prev_total + 1, prev_ready + (1 if readable_comps[fh] else 0))
    for r in run_rows:
        tot, rdy = comp_counts.get(str(r.get("handle") or ""), (0, 0))
        r["comps"] = tot
        r["comps_ready"] = rdy
    bulk_rows = _fetch_dicts(
        pg,
        f"""
        SELECT b.batch_code, b.product, b.item_code, b.status, b.quality_status, b.scheduled_date,
               b.realized_date, b.released_date, b.order_list, b.po_number, b.handle,
               (b.item_code IS NOT NULL AND EXISTS (
                   SELECT 1 FROM {schema}.batches b2
                   WHERE b2.item_code = b.item_code AND b2.scheduled_date > b.scheduled_date
                     AND b2.batch_code <> b.batch_code
                     AND lower(coalesce(b2.status, '')) <> 'cancelled')) AS has_later
        FROM {schema}.batches b
        WHERE b.scheduled_date BETWEEN %s AND %s
        """,
        (stale_cut, next_week_end),
    )
    qc_hold_rows = _fetch_dicts(pg, qc_hold_sql(schema))

    # 5c. Production progress: last 7 days against the 7 before (test rows excluded).
    prog = _fetch_dicts(
        pg,
        f"""
        SELECT
          (SELECT count(*) FROM {schema}.batches WHERE lower(status) = 'realized' AND realized_date BETWEEN %s AND %s) AS batches_made_7d,
          (SELECT count(*) FROM {schema}.batches WHERE lower(status) = 'realized' AND realized_date BETWEEN %s AND %s) AS batches_made_prior_7d,
          (SELECT count(DISTINCT coalesce(order_number, handle)) FROM {schema}.assembly_orders WHERE lower(status) = 'realized' AND realized_date BETWEEN %s AND %s) AS runs_done_7d,
          (SELECT count(DISTINCT coalesce(order_number, handle)) FROM {schema}.assembly_orders WHERE lower(status) = 'realized' AND realized_date BETWEEN %s AND %s) AS runs_done_prior_7d,
          (SELECT count(*) FROM {schema}.assembly_orders a WHERE {_RUN_DISPUTED} AND realized_date BETWEEN %s AND %s) AS runs_disputed_7d,
          (SELECT count(DISTINCT order_number) FROM {schema}.shipments WHERE NOT {test_record_sql('shipments')} AND ship_date BETWEEN %s AND %s) AS orders_shipped_7d,
          (SELECT count(DISTINCT order_number) FROM {schema}.shipments WHERE NOT {test_record_sql('shipments')} AND ship_date BETWEEN %s AND %s) AS orders_shipped_prior_7d,
          (SELECT count(*) FROM {schema}.shipments WHERE NOT {test_record_sql('shipments')} AND ship_date BETWEEN %s AND %s) AS shipments_7d,
          (SELECT count(*) FROM {schema}.shipments WHERE NOT {test_record_sql('shipments')} AND ship_date BETWEEN %s AND %s) AS shipments_prior_7d,
          (SELECT count(*) FROM {schema}.receipts WHERE NOT {test_record_sql('receipts')} AND received_date BETWEEN %s AND %s) AS receipts_7d,
          (SELECT count(*) FROM {schema}.receipts WHERE NOT {test_record_sql('receipts')} AND received_date BETWEEN %s AND %s) AS receipts_prior_7d
        """,
        (cur_start, today, prev_start, prev_end) * 5 + (cur_start, today),
    )
    progress_counts = prog[0] if prog else None

    # 5d. Inbound: every open non-test PO and the receipts of the last 7 days.
    inbound_po_rows = _fetch_dicts(pg, inbound_pos_sql(schema))
    receipt_rows = _fetch_dicts(
        pg,
        f"""
        SELECT receipt_number, received_date, supplier, po_number, source_systems,
               {bc_pilot_sql('receipts')} AS pilot, handle
        FROM {schema}.receipts
        WHERE received_date BETWEEN %s AND %s AND NOT {test_record_sql('receipts')}
        """,
        (cur_start, today),
    )

    # 5e. People named on production records (for learning production departments).
    people_since = today - timedelta(days=PRODUCTION_PEOPLE_WINDOW_DAYS)
    production_people = _fetch_dicts(
        pg,
        f"""
        SELECT lower(btrim(who)) AS who, count(*) AS n FROM (
            SELECT created_by AS who FROM {schema}.assembly_orders WHERE scheduled_date >= %s
            UNION ALL SELECT tested_by FROM {schema}.batches WHERE scheduled_date >= %s
            UNION ALL SELECT checked_by FROM {schema}.batches WHERE scheduled_date >= %s
            UNION ALL SELECT purchaser FROM {schema}.purchase_orders
                      WHERE order_date >= %s
        ) p
        WHERE nullif(btrim(who), '') IS NOT NULL
        GROUP BY 1
        """,
        (people_since, people_since, people_since, people_since),
    )

    # 6. Single index-backed scan of biz_sql.records for MCProject, MCBucket, MCTask, PlannerTask.
    # Projecting only needed scalar fields avoids multi-MB description blobs and avoids 5x scans.
    rec_rows = _fetch_dicts(
        pg,
        f"""
        SELECT
            record_id,
            type,
            label,
            record_date,
            first_seen,
            handle,
            fields->>'project_id' AS project_id,
            fields->>'bucket_id' AS bucket_id,
            fields->>'project' AS project,
            fields->>'name' AS name,
            fields->>'task_id' AS task_id,
            fields->>'id' AS planner_id,
            fields->>'title' AS title,
            fields->>'stage' AS stage,
            fields->>'bucket' AS bucket,
            fields->>'assignee' AS assignee,
            fields->>'accountable_owner' AS accountable_owner,
            fields->>'assignees' AS assignees,
            fields->>'completed_at' AS completed_at,
            fields->>'created_at' AS created_at,
            fields->>'due_date' AS due_date,
            fields->>'due_at' AS due_at,
            fields->>'percent_complete' AS percent_complete,
            fields->>'plan_id' AS plan_id,
            fields->>'plan_title' AS plan_title,
            fields->>'bucket_name' AS bucket_name,
            fields->>'start_at' AS start_at
        FROM {schema}.records
        WHERE type = ANY(%s)
        """,
        (["MCProject", "MCBucket", "MCTask", "PlannerTask"],),
    )

    mc_projects: list[dict[str, Any]] = []
    mc_buckets: list[dict[str, Any]] = []
    task_rows: list[dict[str, Any]] = []
    for r in rec_rows:
        rtype = str(r.get("type") or "")
        if rtype == "MCProject":
            mc_projects.append(
                {
                    "record_id": r.get("record_id"),
                    "label": r.get("label"),
                    "handle": r.get("handle"),
                    "fields": {"project_id": r.get("project_id"), "name": r.get("name")},
                }
            )
        elif rtype == "MCBucket":
            mc_buckets.append(
                {
                    "record_id": r.get("record_id"),
                    "label": r.get("label"),
                    "handle": r.get("handle"),
                    "fields": {
                        "bucket_id": r.get("bucket_id"),
                        "project": r.get("project"),
                        "name": r.get("name"),
                    },
                }
            )
        elif rtype == "MCTask":
            task_rows.append(
                {
                    "type": "MCTask",
                    "record_id": r.get("record_id"),
                    "label": r.get("label"),
                    "record_date": r.get("record_date"),
                    "first_seen": r.get("first_seen"),
                    "handle": r.get("handle"),
                    "fields": {
                        "task_id": r.get("task_id"),
                        "title": r.get("title"),
                        "stage": r.get("stage"),
                        "bucket": r.get("bucket"),
                        "assignee": r.get("assignee"),
                        "accountable_owner": r.get("accountable_owner"),
                        "completed_at": r.get("completed_at"),
                        "due_date": r.get("due_date"),
                    },
                }
            )
        elif rtype == "PlannerTask":
            task_rows.append(
                {
                    "type": "PlannerTask",
                    "record_id": r.get("record_id"),
                    "label": r.get("label"),
                    "record_date": r.get("record_date"),
                    "first_seen": r.get("first_seen"),
                    "handle": r.get("handle"),
                    "fields": {
                        "id": r.get("planner_id"),
                        "title": r.get("title"),
                        "plan_id": r.get("plan_id"),
                        "plan_title": r.get("plan_title"),
                        "bucket_name": r.get("bucket_name"),
                        "assignees": r.get("assignees"),
                        "percent_complete": r.get("percent_complete"),
                        "created_at": r.get("created_at"),
                        "start_at": r.get("start_at"),
                        "completed_at": r.get("completed_at"),
                        "due_at": r.get("due_at"),
                    },
                }
            )

    # 7. Staff directory (small: ~165 rows)
    staff_rows = _fetch_dicts(
        pg,
        f"SELECT name, title, department, email, person_id FROM {schema}.staff",
    )

    return {
        "as_of": today,
        "sales_orders": open_so_rows,
        "sales_order_throughput": so_tp,
        "purchase_orders": po_rows,
        "production_counts": production_counts,
        "tasks": task_rows,
        "task_throughput": None,
        "mc_projects": mc_projects,
        "mc_buckets": mc_buckets,
        "area_task_aggregates": None,
        "staff": staff_rows,
        "fx_rates": fx_rows,
        "run_rows": run_rows,
        "bulk_rows": bulk_rows,
        "qc_hold_rows": qc_hold_rows,
        "progress_counts": progress_counts,
        "inbound_po_rows": inbound_po_rows,
        "receipt_rows": receipt_rows,
        "late_orders": read_late_orders(pg),
        "production_people": production_people,
        "production_person_ids": sorted(learn_production_departments(production_people, staff_rows)[2]),
    }


def load_open_matters_raw_from_pg(
    pg: Any,
    *,
    owner_tokens: Optional[Sequence[str]] = None,
    everyone: bool = False,
    limit: int = MATTERS_READ_LIMIT,
    as_of: Optional[date] = None,
) -> tuple[list[dict[str, Any]], bool, Optional[str], dict[str, int]]:
    """Read open ``assist.matter_items`` (or ``assist.matters``) rows active inside the
    stale window, newest first, up to ``limit``; also count every open one in scope
    (``total_active``, ``stale``) so the page states what it did not read.

    ``owner_tokens`` scopes the rows to those owners; ``everyone`` lifts the scope (full
    readers). Must run as the store's own role (``scoped_read(..., after=...)``) and the
    caller MUST filter returned rows through the reader's door before exposing any item.
    Each read runs in a savepoint so a missing privilege never poisons the transaction.
    """
    from contextlib import nullcontext

    tx_fn = getattr(pg, "transaction", None)

    def _subtx() -> Any:
        return tx_fn() if callable(tx_fn) else nullcontext()

    owners = sorted({str(o).strip().lower() for o in (owner_tokens or ()) if str(o or "").strip()})
    if not everyone and not owners:
        return [], True, None, {"total_active": 0, "stale": 0}
    cut = (as_of or business_today()) - timedelta(days=STALE_AFTER_DAYS)
    kinds = list(_SCHEDULE_MATTER_KINDS)

    from operating.crypto import app_seal

    matters_rel = app_seal.relation("assist.matters", named=True)
    scope = """state IN ('open', 'unverified')
              AND kind = ANY(%s)
              AND owner_person NOT LIKE 'pool:%%'
              AND (%s OR lower(owner_person) = ANY(%s))"""
    candidates: tuple[tuple[str, str, str], ...] = (
        (
            "assist.matter_items",
            f"""
            SELECT matter_id, owner_person, kind, state, subject_key, sources,
                   basis_at, opened_at, title, detail, due_at, counterpart,
                   audiences, markings, handles, source, NULL::timestamptz AS done_at
            FROM assist.matter_items
            WHERE {scope} AND coalesce(basis_at, opened_at) >= %s
            ORDER BY coalesce(basis_at, opened_at) DESC NULLS LAST
            LIMIT %s
            """,
            f"""
            SELECT count(*) FILTER (WHERE coalesce(basis_at, opened_at) >= %s) AS total_active,
                   count(*) FILTER (WHERE coalesce(basis_at, opened_at) < %s
                                      OR coalesce(basis_at, opened_at) IS NULL) AS stale
            FROM assist.matter_items WHERE {scope}
            """,
        ),
        (
            "assist.matters",
            f"""
            SELECT matter_id, owner_person, kind, state, subject_key, sources,
                   basis_at, opened_at, title, detail, due_at, counterpart,
                   audiences, markings, ARRAY[]::text[] AS handles, NULL::text AS source,
                   done_at
            FROM {matters_rel}
            WHERE {scope} AND coalesce(basis_at, opened_at) >= %s
            ORDER BY coalesce(basis_at, opened_at) DESC NULLS LAST
            LIMIT %s
            """,
            f"""
            SELECT count(*) FILTER (WHERE coalesce(basis_at, opened_at) >= %s) AS total_active,
                   count(*) FILTER (WHERE coalesce(basis_at, opened_at) < %s
                                      OR coalesce(basis_at, opened_at) IS NULL) AS stale
            FROM {matters_rel} WHERE {scope}
            """,
        ),
    )

    for rel, sql, count_sql in candidates:
        try:
            with _subtx():
                exists = pg.execute("SELECT to_regclass(%s) IS NOT NULL", (rel,)).fetchone()
                if not exists or not exists[0]:
                    continue
                rows = _fetch_dicts(pg, sql, (kinds, bool(everyone), owners, cut, int(limit)))
                counted = _fetch_dicts(pg, count_sql, (cut, cut, kinds, bool(everyone), owners))
                counts = {
                    "total_active": int((counted[0] if counted else {}).get("total_active") or 0),
                    "stale": int((counted[0] if counted else {}).get("stale") or 0),
                }
                # Recently closed (7d) matters, door-checked the same way, measure each
                # department's closed count.
                try:
                    with _subtx():
                        has_mt = pg.execute("SELECT to_regclass('assist.matters') IS NOT NULL").fetchone()
                        if has_mt and has_mt[0]:
                            closed_rows = _fetch_dicts(
                                pg,
                                f"""
                                SELECT matter_id, owner_person, kind, state, subject_key, sources,
                                       basis_at, opened_at, ''::text AS title, ''::text AS detail,
                                       due_at, ''::text AS counterpart,
                                       audiences, markings, ARRAY[]::text[] AS handles,
                                       NULL::text AS source, done_at
                                FROM {matters_rel}
                                WHERE state = 'done'
                                  AND done_at >= now() - interval '7 days'
                                  AND kind = ANY(%s)
                                  AND owner_person NOT LIKE 'pool:%%'
                                  AND (%s OR lower(owner_person) = ANY(%s))
                                LIMIT 500
                                """,
                                (kinds, bool(everyone), owners),
                            )
                            rows.extend(closed_rows)
                except Exception:  # noqa: BLE001 - optional closed-7d enrichment
                    pass
                return rows, True, None, counts
        except Exception:  # noqa: BLE001 - privilege/view fallback; savepoint keeps tx clean
            continue

    return [], False, "not measured", {"total_active": 0, "stale": 0}
