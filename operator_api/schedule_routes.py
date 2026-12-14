"""Jesse's Progress, Blockers & Productivity Hub API (`GET /api/schedule/overview`).

Serves 100% measured throughput, ranked blockers by age, per-team/area productivity,
and open order backlog in Vince's currency display order (USD | CAD | Functional CAD)
strictly through the authenticated reader's guarded PG schema (`*_sql` via
`operating.ontology_tools_sql.scoped_read`) plus door-filtered `assist.matters`.

Never queries raw `biz` / `ontology` / `public` schemas, never leaks `pilot=true`
test records, and caches per-reader with a 60s TTL strictly keyed by reader identity
and active door digest.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict
from datetime import date
import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable, Literal, Mapping, Optional, Sequence

from fastapi import Depends, FastAPI, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from operating.card_text import mask_served_in
from operating.po_status import business_today
from operating.schedule_productivity import (
    BLOCKER_CATEGORIES,
    BLOCKER_GROUPS,
    LIST_LIMIT,
    ScheduleBlocker,
    ScheduleProductivityOverview,
    build_schedule_productivity_overview,
    load_biz_schedule_inputs_from_pg,
    load_open_matters_raw_from_pg,
    validate_guarded_schema,
)
from .errors import UserFacing

LOG = logging.getLogger(__name__)

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
SCHEDULE_MAX_OFFSET = 10_000
SCHEDULE_READ_SECONDS = 15.0
SCHEDULE_CACHE_TTL_SECONDS = 60.0
SCHEDULE_CACHE_MAX_ENTRIES = 64
SCHEDULE_OVERVIEW_CACHE_MAX_ENTRIES = 32


class _ScheduleModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScheduleTaskThroughput(_ScheduleModel):
    closed_7d: Optional[int] = None
    closed_prior_7d: Optional[int] = None
    opened_7d: Optional[int] = None
    opened_prior_7d: Optional[int] = None
    mc_closed_7d: Optional[int] = None
    mc_closed_prior_7d: Optional[int] = None
    mc_opened_7d: Optional[int] = None
    mc_opened_prior_7d: Optional[int] = None
    planner_closed_7d: Optional[int] = None
    planner_closed_prior_7d: Optional[int] = None
    planner_opened_7d: Optional[int] = None
    planner_opened_prior_7d: Optional[int] = None
    note: Optional[str] = None


class ScheduleSalesOrderThroughput(_ScheduleModel):
    closed_7d: Optional[int] = None
    closed_prior_7d: Optional[int] = None
    opened_7d: Optional[int] = None
    opened_prior_7d: Optional[int] = None
    note: Optional[str] = None


class ScheduleProductionSnapshot(_ScheduleModel):
    open_batches: Optional[int] = None
    active_holds: Optional[int] = None
    by_status: dict[str, int] = Field(default_factory=dict)
    note: Optional[str] = None
    stale_unmade_batches: Optional[int] = None
    older_holds: Optional[int] = None


class ScheduleProductionProgress(_ScheduleModel):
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


class ScheduleThroughput(_ScheduleModel):
    window_days: int = 7
    tasks: ScheduleTaskThroughput
    sales_orders: ScheduleSalesOrderThroughput
    production: ScheduleProductionSnapshot
    progress: ScheduleProductionProgress = Field(default_factory=ScheduleProductionProgress)


class ScheduleLateLeftOut(_ScheduleModel):
    parameter: str
    says: str
    n: Optional[int] = None


class ScheduleOpenBacklog(_ScheduleModel):
    open_orders_count: int
    live_orders_count: int
    stale_orders_count: int
    nothing_outstanding_count: int
    past_required_date_count: int
    missing_required_date_count: int
    usd_amount: Optional[str] = None
    usd_order_count: int
    cad_amount: Optional[str] = None
    cad_order_count: int
    other_currency_order_count: int
    missing_value_or_currency_count: int
    functional_currency: str = "CAD"
    functional_cad_amount: Optional[str] = None
    applied_usd_to_cad_rate: Optional[str] = None
    fx_rate_as_of: Optional[str] = None
    fx_rate_source: Optional[str] = None
    missing_fx_rate_order_count: int
    note: Optional[str] = None
    to_ship_count: int = 0
    active_count: int = 0
    late_active_count: Optional[int] = Field(
        None, description="Late sales orders: the catalogue measure late_orders, the figure Home "
        "and Insights show (None: it could not be read now).")
    late_left_out: list[ScheduleLateLeftOut] = Field(
        default_factory=list, description="What that measure leaves out, each in its own words "
        "with its count (n None: not counted).")
    late_definition: Optional[str] = None
    due_soon_count: int = 0
    undated_active_count: int = 0
    undated_reason: Optional[str] = None


class ScheduleBlockerItem(_ScheduleModel):
    blocker_id: str
    category: Literal["qc_hold", "late_order", "material_po", "waiting_on_people", "overdue_task"]
    severity: Literal["critical", "high", "medium"]
    title: str
    record_label: str
    handle: Optional[str] = None
    open_url: str
    external_url: Optional[str] = None
    external_label: Optional[str] = None
    system: str
    age_days: Optional[int] = None
    due_date: Optional[str] = None
    owner_name: Optional[str] = None
    owner_department: Optional[str] = None
    area: Optional[str] = None
    kind: Optional[str] = None
    state: Optional[str] = None
    why: str
    value: Optional[str] = None
    currency: Optional[str] = None
    last_activity: Optional[str] = None
    stale: bool = False
    production: bool = False
    impact: Optional[str] = None


class ScheduleBlockerSummary(_ScheduleModel):
    total_blockers: int
    by_category: dict[str, int] = Field(default_factory=dict)
    oldest_blocker_days: Optional[int] = None
    median_wait_days: Optional[float] = None
    matters_measured: bool = True
    matters_note: Optional[str] = None
    stale_blockers: int = 0
    stale_by_category: dict[str, int] = Field(default_factory=dict)
    production_blockers: int = 0
    stale_after_days: int = 60
    production_departments: list[str] = Field(default_factory=list)


class ScheduleRunCheck(_ScheduleModel):
    key: Literal["bulk", "qc", "materials"]
    state: Literal["ok", "wait", "blocked", "unknown"]
    label: str


class ScheduleRun(_ScheduleModel):
    run_id: str
    kind: Literal["fill_pack", "bulk"]
    code: str
    product: Optional[str] = None
    item_code: Optional[str] = None
    scheduled_date: str
    week: Literal["behind", "this", "next"]
    status: str
    made: bool
    made_date: Optional[str] = None
    verdict: Literal["done", "ready", "waiting", "blocked", "unchecked"]
    verdict_label: str
    checks: list[ScheduleRunCheck] = Field(default_factory=list)
    batch_code: Optional[str] = None
    handle: Optional[str] = None
    open_url: str
    days_behind: Optional[int] = None
    waiting_runs: list[str] = Field(default_factory=list)
    order_ref: Optional[str] = None


class ScheduleRunSummary(_ScheduleModel):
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
    replanned: int = 0
    older_unmade: int = 0


class ScheduleQcHold(_ScheduleModel):
    batch_code: str
    product: Optional[str] = None
    made_date: Optional[str] = None
    days_waiting: Optional[int] = None
    stale: bool
    waiting_runs: list[str] = Field(default_factory=list)
    order_ref: Optional[str] = None
    handle: Optional[str] = None
    open_url: str
    blocked_orders: list[str] = Field(default_factory=list)
    checked_by: Optional[str] = None
    tested_by: Optional[str] = None


class ScheduleOrderAtRisk(_ScheduleModel):
    order_number: str
    customer: str
    risk: Literal["late", "due_soon", "undated"]
    required_date: Optional[str] = None
    order_date: Optional[str] = None
    days: Optional[int] = None
    last_activity: Optional[str] = None
    stale: bool
    value: Optional[str] = None
    currency: Optional[str] = None
    salesperson: Optional[str] = None
    why: str
    handle: Optional[str] = None
    open_url: str
    external_url: Optional[str] = None


class ScheduleInboundPo(_ScheduleModel):
    po_number: str
    supplier: str
    order_date: Optional[str] = None
    expected_date: Optional[str] = None
    expected_basis: Optional[str] = None
    days_to_expected: Optional[int] = None
    late: bool
    stale: bool
    value: Optional[str] = None
    currency: Optional[str] = None
    purchaser: Optional[str] = None
    handle: Optional[str] = None
    open_url: str


class ScheduleInboundReceipt(_ScheduleModel):
    receipt_number: str
    received_date: Optional[str] = None
    supplier: Optional[str] = None
    po_number: Optional[str] = None
    system: str
    handle: Optional[str] = None
    open_url: str


class ScheduleInbound(_ScheduleModel):
    open_pos: int
    late: int
    due_in_window: int
    no_date: int
    no_date_active: int
    received_7d: int
    pos: list[ScheduleInboundPo] = Field(default_factory=list)
    receipts: list[ScheduleInboundReceipt] = Field(default_factory=list)
    note: Optional[str] = None


class ScheduleAreaSummary(_ScheduleModel):
    area_id: str
    area_name: str
    area_kind: Literal["department", "planner_plan", "mc_project"]
    closed_7d: Optional[int] = None
    opened_7d: Optional[int] = None
    open_blockers: int
    oldest_blocker_days: Optional[int] = None
    median_wait_days: Optional[float] = None
    open_url: Optional[str] = None
    note: Optional[str] = None


class ScheduleOverviewResponse(_ScheduleModel):
    as_of: str
    mc_goals_url: str
    throughput: ScheduleThroughput
    open_backlog: ScheduleOpenBacklog
    blocker_summary: ScheduleBlockerSummary
    blockers: list[ScheduleBlockerItem] = Field(default_factory=list)
    areas: list[ScheduleAreaSummary] = Field(default_factory=list)
    data_notes: list[str] = Field(default_factory=list)
    total: int
    limit: int
    offset: int
    has_more: bool
    group: Literal["active", "stale"] = "active"
    runs: list[ScheduleRun] = Field(default_factory=list)
    run_summary: Optional[ScheduleRunSummary] = None
    qc_holds: list[ScheduleQcHold] = Field(default_factory=list)
    orders: list[ScheduleOrderAtRisk] = Field(default_factory=list)
    orders_total: int = 0
    inbound: Optional[ScheduleInbound] = None


def _mock_schedule_overview() -> ScheduleProductivityOverview:
    """Synthetic fixture overview for `--mock` / contract testing (zero real data)."""
    as_of = date(2026, 12, 2)
    return build_schedule_productivity_overview(
        as_of=as_of,
        staff=[
            {"name": "Jordan Patel", "department": "Operations", "email": "jpatel@example.com", "person_id": "p-ops-1"},
            {"name": "Alex Chen", "department": "Purchasing", "email": "achen@example.com", "person_id": "p-pur-1"},
            {"name": "Morgan Lee", "department": "Quality Assurance", "email": "mlee@example.com", "person_id": "p-qa-1"},
            {"name": "Taylor Brooks", "department": "Customer Service", "email": "tbrooks@example.com", "person_id": "p-cs-1"},
        ],
        fx_rates=[
            {"currency": "USD", "exchange_rate": "1.250000", "invoice_date": "2026-12-01", "source_systems": "sage", "pilot": False},
            {"currency": "CAD", "exchange_rate": "1.000000", "invoice_date": "2026-12-01", "source_systems": "sage", "pilot": False},
        ],
        sales_orders=[
            {
                "order_number": "SO-91001",
                "customer": "Summit Retail Group",
                "order_date": "2026-11-10",
                "required_date": "2026-11-22",
                "status": "open",
                "open_state": "outstanding",
                "days_late": 10,
                "value": "48500.00",
                "value_currency": "USD",
                "salesperson": "tbrooks@example.com",
                "of_record": True,
                "source_systems": "Portal",
                "handle": "api://public.order_entry/91001",
            },
            {
                "order_number": "SO-91008",
                "customer": "Cascade Bath & Body",
                "order_date": "2026-11-28",
                "required_date": None,
                "status": "open",
                "open_state": "outstanding",
                "days_late": None,
                "value": "31200.00",
                "value_currency": "CAD",
                "salesperson": "tbrooks@example.com",
                "of_record": True,
                "source_systems": "Portal",
                "handle": "api://public.order_entry/91008",
            },
            {
                "order_number": "SO-90980",
                "customer": "Pacific Hospitality Supply",
                "order_date": "2026-11-26",
                "required_date": "2026-11-30",
                "status": "closed",
                "open_state": "",
                "last_activity": "2026-11-30",
                "value": "19400.00",
                "value_currency": "CAD",
                "salesperson": "tbrooks@example.com",
                "of_record": True,
                "source_systems": "Sage",
                "handle": "api://sage.oe_order/90980",
            },
        ],
        purchase_orders=[
            {
                "po_number": "PO-88412",
                "supplier": "Harbor Botanicals Supply",
                "order_date": "2026-11-01",
                "requested_date": "2026-11-18",
                "promised_date": "2026-11-18",
                "status": "open",
                "verdict": "late",
                "verdict_reason": "Supplier promised date passed with no ERP receipt.",
                "days_late": 14,
                "total": "22400.00",
                "total_currency": "USD",
                "purchaser": "achen@example.com",
                "pilot": False,
                "source_systems": "Business Central",
                "handle": "bc://demo/purchaseOrders/PO-88412",
            },
            {
                "po_number": "PO-88499",
                "supplier": "Pilot Sandbox Supplier",
                "order_date": "2026-10-01",
                "requested_date": "2026-10-15",
                "status": "open",
                "verdict": "late",
                "days_late": 48,
                "total": "999999.00",
                "total_currency": "CAD",
                "pilot": True,
                "source_systems": "Business Central",
                "handle": "bc://demo/purchaseOrders/PO-88499",
            },
        ],
        batches=[
            {"batch_code": "B-401", "status": "Allocated", "on_hold": True},
            {"batch_code": "B-402", "status": "Committed", "on_hold": False},
            {"batch_code": "B-403", "status": "Cancelled", "on_hold": True},
            {"batch_code": "B-404", "status": "Realized", "on_hold": False},
        ],
        mc_projects=[
            {"record_id": "PRJ-LINE-SCALE", "fields": {"project_id": "PRJ-LINE-SCALE", "name": "Production Scheduling"}},
        ],
        mc_buckets=[
            {"record_id": "BKT-FILLING", "fields": {"bucket_id": "BKT-FILLING", "project": "PRJ-LINE-SCALE", "name": "Filling Line Readiness"}},
        ],
        tasks=[
            {
                "type": "MCTask",
                "record_id": "TASK-4102",
                "record_date": "2026-11-28",
                "fields": {
                    "task_id": "TASK-4102",
                    "title": "Confirm bottle cap torque spec for Line 2 run",
                    "stage": "progress",
                    "bucket": "BKT-FILLING",
                    "assignee": "jpatel@example.com",
                    "due_date": "2026-11-25",
                },
                "handle": "mc://demo/tasks/TASK-4102",
            },
            {
                "type": "MCTask",
                "record_id": "TASK-4109",
                "record_date": "2026-11-26",
                "fields": {
                    "task_id": "TASK-4109",
                    "title": "Release updated batch sheet template",
                    "stage": "merged",
                    "bucket": "BKT-FILLING",
                    "completed_at": "2026-11-30",
                },
                "handle": "mc://demo/tasks/TASK-4109",
            },
            {
                "type": "PlannerTask",
                "record_id": "pln-901",
                "fields": {
                    "id": "pln-901",
                    "title": "Micro clearance sign-off for Lot 26-114",
                    "plan_id": "plan-qa",
                    "plan_title": "QA/QC Release Board",
                    "bucket_name": "Stability & Micro",
                    "assignees": "mlee@example.com",
                    "percent_complete": 0,
                    "created_at": "2026-11-12",
                    "due_at": "2026-11-20",
                },
                "handle": "planner-task://pln-901",
            },
            {
                "type": "PlannerTask",
                "record_id": "pln-120",
                "fields": {
                    "id": "pln-120",
                    "title": "Choose a new website domain",
                    "plan_id": "plan-web",
                    "plan_title": "Website Refresh",
                    "bucket_name": "Ideas",
                    "assignees": "tbrooks@example.com",
                    "percent_complete": 0,
                    "created_at": "2021-03-02",
                    "due_at": "2021-04-15",
                },
                "handle": "planner-task://pln-120",
            },
        ],
        production_people=[
            {"who": "jpatel", "n": 40},
            {"who": "mlee", "n": 25},
        ],
        run_rows=[
            {
                "order_number": "AO-90337A", "status": "Allocated", "product": "Cascade Hand Wash 1 Gallon",
                "item_code": "CBB-HW-1G", "scheduled_date": "2026-12-03", "realized_date": None,
                "batch_code": "B-402", "batch_handle": "api://public.batch/B-402",
                "handle": "api://public.manufacturing_order/AO-90337A",
                "b_status": "Committed", "b_quality": "On-Hold", "b_made": None, "b_sched": "2026-12-02",
                "comps": 6, "comps_ready": 4, "has_later": False,
            },
            {
                "order_number": "AO-90335C", "status": "Realized", "product": "Summit Body Lotion 250ml",
                "item_code": "SRG-BL-250", "scheduled_date": "2026-12-01", "realized_date": "2026-12-01",
                "batch_code": "B-404", "batch_handle": "api://public.batch/B-404",
                "handle": "api://public.manufacturing_order/AO-90335C",
                "b_status": "Realized", "b_quality": "Released", "b_made": "2026-11-28", "b_sched": "2026-11-27",
                "comps": 0, "comps_ready": 0, "has_later": False,
            },
        ],
        bulk_rows=[
            {
                "batch_code": "B-402", "product": "Cascade Hand Wash Bulk", "item_code": "CBB-HW-BULK",
                "status": "Committed", "quality_status": "On-Hold", "scheduled_date": "2026-12-02",
                "realized_date": None, "order_list": "SO-91008", "po_number": None,
                "handle": "api://public.batch/B-402", "has_later": False,
            },
        ],
        qc_hold_rows=[
            {
                "batch_code": "B-399", "product": "Summit Body Lotion Bulk", "realized_date": "2026-11-20",
                "scheduled_date": "2026-11-18", "order_list": "SO-91001", "po_number": None,
                "handle": "api://public.batch/B-399", "waiting_runs": ["AO-90341B"],
            },
        ],
        progress_counts={
            "batches_made_7d": 6, "batches_made_prior_7d": 4, "runs_done_7d": 9, "runs_done_prior_7d": 7,
            "orders_shipped_7d": 12, "orders_shipped_prior_7d": 14, "shipments_7d": 13, "shipments_prior_7d": 15,
            "receipts_7d": 5, "receipts_prior_7d": 3,
        },
        inbound_po_rows=[
            {
                "po_number": "PO-88520", "supplier": "Northline Packaging", "order_date": "2026-11-20",
                "requested_date": "2026-12-08", "promised_date": None, "status": "open", "verdict": "neither",
                "total": "6400.00", "total_currency": "CAD", "purchaser": "achen@example.com", "pilot": False,
                "handle": "api://public.purchase_order/PO-88520",
            },
            {
                "po_number": "PO-88531", "supplier": "Harbor Botanicals Supply", "order_date": "2026-11-27",
                "requested_date": None, "promised_date": None, "status": "open", "verdict": "unknown",
                "total": "2100.00", "total_currency": "USD", "purchaser": "achen@example.com", "pilot": False,
                "handle": "api://public.purchase_order/PO-88531",
            },
        ],
        receipt_rows=[
            {
                "receipt_number": "RC-55120", "received_date": "2026-12-01", "supplier": "Northline Packaging",
                "po_number": "PO-88490", "source_systems": "filemaker", "pilot": False,
                "handle": "api://public.receipt/RC-55120",
            },
        ],
        matters=[
            {
                "matter_id": "m-wait-101",
                "owner_person": "p-pur-1",
                "kind": "wait",
                "state": "open",
                "subject_key": "thread-supplier-eta-88412",
                "title": "Waiting for revised carrier ETA on Harbor Botanicals shipment",
                "detail": "Requested updated delivery window after port delay.",
                "basis_at": "2026-11-20T14:00:00Z",
                "opened_at": "2026-11-20T14:00:00Z",
                "counterpart": "Harbor Botanicals Supply",
                "handles": ["graph-mail://demo/messages/msg-88412"],
                "source": "emails",
                "sources": {"records": ["bc://demo/purchaseOrders/PO-88412"]},
            },
        ],
    )


def _reader_cache_key(who: Any) -> str:
    """Build a strict per-reader ACL identity key that never collides across readers or modes."""
    base_key = str(getattr(who, "key", "") or "")
    session = getattr(who, "session", None)
    principals = tuple(sorted(str(p) for p in (getattr(session, "principals", None) or ())))
    parts = {
        "key": base_key,
        "tenant": getattr(session, "tenant", None),
        "principals": principals,
        "clearance": getattr(session, "clearance", None),
        "access": getattr(session, "access", None),
        "service": getattr(session, "service", None),
        "object_id": getattr(session, "object_id", None),
        "view_as": bool(getattr(session, "view_as", False)),
        "mode": getattr(who, "mode", None),
    }
    return json.dumps(parts, sort_keys=True, default=str, separators=(",", ":"))


def _resolve_reader_door(
    backend: Any,
    who: Any,
) -> tuple[Optional[tuple[Any, Any, Any]], str]:
    """Resolve the reader's active guarded door (failing closed when undecided) and compute its digest."""
    today_iso = business_today().isoformat()
    custom = getattr(backend, "schedule_overview", None)
    if callable(custom):
        digest_src = json.dumps(
            {"kind": "custom", "backend_id": id(backend), "as_of": today_iso},
            sort_keys=True,
            separators=(",", ":"),
        )
        return None, hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:32]

    doors = getattr(backend, "doors", None)
    if doors is not None:
        held = doors.get(who) or doors.decide_now(who)
        if held is None:
            rec_fn = getattr(doors, "record_door_now", None)
            if callable(rec_fn):
                held = rec_fn(who)
        if held is None:
            raise UserFacing(
                "not_ready",
                "Your schedule overview access is updating; try again in a moment.",
                503,
            )
        door_obj, dsn, comms = held
        access_mark_fn = getattr(doors, "access_mark", None)
        access_mark = access_mark_fn(who) if callable(access_mark_fn) else None
        stamp_fn = getattr(doors, "stamp", None)
        stamp = stamp_fn() if callable(stamp_fn) else None
        digest_payload = {
            "kind": "doors",
            "access_mark": access_mark,
            "stamp": stamp,
            "grant": getattr(door_obj, "grant", None),
            "decided": getattr(door_obj, "decided", None),
            "comms": dict(comms) if isinstance(comms, Mapping) else None,
            "dsn_hash": hashlib.sha256(str(dsn).encode("utf-8")).hexdigest()[:16],
            "as_of": today_iso,
        }
        digest_src = json.dumps(digest_payload, sort_keys=True, default=str, separators=(",", ":"))
        return (door_obj, dsn, comms), hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:32]

    if type(backend).__name__ == "MockBackend" or getattr(backend, "is_mock", False):
        digest_src = json.dumps(
            {"kind": "mock", "backend_id": id(backend), "as_of": today_iso},
            sort_keys=True,
            separators=(",", ":"),
        )
        return None, hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:32]

    raise UserFacing(
        "not_ready",
        "The schedule overview requires an active guarded database connection.",
        503,
    )


class _PerReaderScheduleCache:
    """Thread-safe bounded 60s TTL cache strictly isolated by `(reader_key, door_digest, ...)`."""

    def __init__(
        self,
        *,
        ttl_seconds: float = SCHEDULE_CACHE_TTL_SECONDS,
        max_entries: int = SCHEDULE_CACHE_MAX_ENTRIES,
        max_overviews: int = SCHEDULE_OVERVIEW_CACHE_MAX_ENTRIES,
    ) -> None:
        self._ttl = float(ttl_seconds)
        self._max_entries = max(1, int(max_entries))
        self._max_overviews = max(1, int(max_overviews))
        self._lock = threading.Lock()
        self._responses: OrderedDict[tuple[Any, ...], tuple[float, str]] = OrderedDict()
        self._overviews: OrderedDict[tuple[Any, ...], tuple[float, ScheduleProductivityOverview]] = OrderedDict()

    @staticmethod
    def _prune(
        store: OrderedDict[tuple[Any, ...], tuple[float, Any]],
        now: float,
        max_size: int,
    ) -> None:
        expired = [k for k, (exp, _val) in store.items() if exp <= now]
        for k in expired:
            store.pop(k, None)
        while len(store) > max_size:
            store.popitem(last=False)

    def get_response(self, key: tuple[Any, ...]) -> Optional[str]:
        now = time.monotonic()
        with self._lock:
            hit = self._responses.get(key)
            if hit is None:
                return None
            exp, body = hit
            if exp <= now:
                self._responses.pop(key, None)
                return None
            self._responses.move_to_end(key)
            return body

    def put_response(self, key: tuple[Any, ...], body: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._responses[key] = (now + self._ttl, body)
            self._responses.move_to_end(key)
            self._prune(self._responses, now, self._max_entries)

    def get_overview(self, key: tuple[Any, ...]) -> Optional[ScheduleProductivityOverview]:
        now = time.monotonic()
        with self._lock:
            hit = self._overviews.get(key)
            if hit is None:
                return None
            exp, overview = hit
            if exp <= now:
                self._overviews.pop(key, None)
                return None
            self._overviews.move_to_end(key)
            return overview

    def put_overview(self, key: tuple[Any, ...], overview: ScheduleProductivityOverview) -> None:
        now = time.monotonic()
        with self._lock:
            self._overviews[key] = (now + self._ttl, overview)
            self._overviews.move_to_end(key)
            self._prune(self._overviews, now, self._max_overviews)

    def invalidate_reader(self, reader_id: str) -> None:
        with self._lock:
            for k in [k for k in self._responses if k[0] == reader_id]:
                self._responses.pop(k, None)
            for k in [k for k in self._overviews if k[0] == reader_id]:
                self._overviews.pop(k, None)


def _reader_matter_scope(backend: Any, who: Any) -> tuple[bool, list[str]]:
    """Determine whether ``who`` can read team-wide matters or only their own."""
    session = getattr(who, "session", None)
    view_as = bool(getattr(session, "view_as", False))
    is_owner_fn = getattr(backend, "_apa_is_owner", None)
    is_owner = False if view_as else bool(is_owner_fn(who) if callable(is_owner_fn) else getattr(session, "owner", False))
    access = str(getattr(session, "access", "") or "").lower()
    has_full = not view_as and (is_owner or access == "full" or bool(getattr(session, "ops_reader", False)))

    ids: set[str] = set()
    for attr in ("key", "email", "object_id"):
        v = getattr(who, attr, None) or getattr(session, attr, None)
        if isinstance(v, str) and v.strip():
            ids.add(v.strip().lower())
    for p in getattr(session, "principals", None) or ():
        if isinstance(p, str) and p.strip():
            ids.add(p.strip().lower())
    ids_fn = getattr(backend, "_apa_person_ids", None)
    if callable(ids_fn):
        try:
            for v in ids_fn(who) or ():
                if isinstance(v, str) and v.strip():
                    ids.add(v.strip().lower())
        except Exception:  # noqa: BLE001
            pass
    return has_full, sorted(ids)


def _filter_matters_through_door(
    backend: Any,
    who: Any,
    raw_matters: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], bool, Optional[str]]:
    """Filter candidate ``assist.matters`` rows through the reader's door (fail closed)."""
    if not raw_matters:
        return [], True, None
    try:
        from . import assist_routes

        door_fn = assist_routes._door(backend, who)
    except Exception:  # noqa: BLE001 - fail closed if door checker cannot be built
        return [], False, "not measured"

    candidates: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(raw_matters):
        mid = str(row.get("matter_id") or f"m-{idx}")
        aud = row.get("audiences")
        if isinstance(aud, str):
            try:
                aud = json.loads(aud)
            except ValueError:
                aud = []
        marks = row.get("markings")
        if isinstance(marks, str):
            try:
                marks = json.loads(marks)
            except ValueError:
                marks = []
        handles = [str(h) for h in (row.get("handles") or ()) if isinstance(h, str) and "://" in h]
        sources = row.get("sources")
        if isinstance(sources, str):
            try:
                sources = json.loads(sources)
            except ValueError:
                sources = {}
        if isinstance(sources, Mapping):
            for h in sources.get("records") or ():
                if isinstance(h, str) and "://" in h and h not in handles:
                    handles.append(h)
        candidates.append(
            {
                "item_id": mid,
                "audiences": list(aud) if isinstance(aud, (list, tuple)) else [],
                "markings": list(marks) if isinstance(marks, (list, tuple)) else [],
                "citations": handles,
            }
        )
        by_id[mid] = dict(row)

    try:
        allowed_ids = door_fn(candidates)
    except Exception:  # noqa: BLE001 - fail closed
        return [], False, "not measured"

    return [by_id[c["item_id"]] for c in candidates if c["item_id"] in allowed_ids], True, None


def _load_overview_for_reader(
    backend: Any,
    who: Any,
    *,
    held_door: Optional[tuple[Any, Any, Any]] = None,
) -> ScheduleProductivityOverview:
    """Load the schedule productivity overview strictly through the reader's guarded PG schema."""
    custom = getattr(backend, "schedule_overview", None)
    if callable(custom):
        return custom(who)

    doors = getattr(backend, "doors", None)
    if doors is not None:
        held = held_door if held_door is not None else (doors.get(who) or doors.decide_now(who))
        if held is None:
            rec_fn = getattr(doors, "record_door_now", None)
            if callable(rec_fn):
                held = rec_fn(who)
        if held is None:
            raise UserFacing(
                "not_ready",
                "Your schedule overview access is updating; try again in a moment.",
                503,
            )
        door_obj, dsn, comms = held
        from operating.ontology_tools_sql import Door, ToolError, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import sql_views

        guarded = validate_guarded_schema(sql_views.guarded_schema())
        want_all_matters, owner_ids = _reader_matter_scope(backend, who)

        def _work(pg: Any) -> dict[str, Any]:
            return load_biz_schedule_inputs_from_pg(
                pg,
                guarded_schema=guarded,
                as_of=business_today(),
            )

        def _after(pg: Any, biz: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, Optional[str], dict[str, int]]:
            # A full reader sees the production departments' matters (learned from the
            # records); everyone else sees their own, as before.
            prod_ids = list(biz.get("production_person_ids") or ())
            if want_all_matters and prod_ids:
                return load_open_matters_raw_from_pg(pg, owner_tokens=prod_ids, everyone=False, as_of=biz["as_of"])
            return load_open_matters_raw_from_pg(
                pg,
                owner_tokens=owner_ids,
                everyone=want_all_matters,
                as_of=biz["as_of"],
            )

        try:
            with pool_for(dsn).connection() as pg:
                biz_inputs, matters_pack = scoped_read(
                    pg,
                    Door(door_obj.grant),
                    _work,
                    SCHEDULE_READ_SECONDS,
                    person=False,
                    extra=comms if isinstance(comms, Mapping) else None,
                    after=_after,
                )
        except ToolError as exc:
            status = 503 if exc.code in ("not_ready", "busy", "timeout") else 500
            # the read's own failure (a SQL error inside scoped_read) is logged with its
            # traceback; the reader sees the plain message only
            LOG.error("schedule overview read failed (%s): %r; cause %r", exc.code, exc,
                      exc.__cause__ or exc.__context__,
                      exc_info=(type(exc), exc, exc.__traceback__))
            raise UserFacing(
                "schedule_unavailable",
                "The schedule overview could not be read right now; try again in a moment.",
                status,
            ) from None

        raw_matters, matters_ok, matters_note, matter_counts = matters_pack
        if matters_ok and raw_matters:
            filtered_matters, door_ok, door_note = _filter_matters_through_door(backend, who, raw_matters)
            if not door_ok:
                matters_ok = False
                matters_note = door_note
                filtered_matters = []
        else:
            filtered_matters = []

        return build_schedule_productivity_overview(
            as_of=biz_inputs["as_of"],
            sales_orders=biz_inputs["sales_orders"],
            sales_order_throughput=biz_inputs["sales_order_throughput"],
            purchase_orders=biz_inputs["purchase_orders"],
            production_counts=biz_inputs["production_counts"],
            tasks=biz_inputs["tasks"],
            task_throughput=biz_inputs["task_throughput"],
            mc_projects=biz_inputs["mc_projects"],
            mc_buckets=biz_inputs["mc_buckets"],
            area_task_aggregates=biz_inputs["area_task_aggregates"],
            matters=filtered_matters,
            staff=biz_inputs["staff"],
            fx_rates=biz_inputs["fx_rates"],
            matters_measured=matters_ok,
            matters_note=matters_note,
            # Sections a loader did not read stay None: the page says "not measured".
            run_rows=biz_inputs.get("run_rows"),
            bulk_rows=biz_inputs.get("bulk_rows"),
            qc_hold_rows=biz_inputs.get("qc_hold_rows"),
            progress_counts=biz_inputs.get("progress_counts"),
            inbound_po_rows=biz_inputs.get("inbound_po_rows"),
            receipt_rows=biz_inputs.get("receipt_rows"),
            production_people=biz_inputs.get("production_people"),
            matters_total=matter_counts.get("total_active") if matters_ok else None,
            matters_stale=matter_counts.get("stale") if matters_ok else None,
            late_orders=biz_inputs.get("late_orders"),
        )

    if type(backend).__name__ == "MockBackend" or getattr(backend, "is_mock", False):
        return _mock_schedule_overview()

    raise UserFacing(
        "not_ready",
        "The schedule overview requires an active guarded database connection.",
        503,
    )


def _serialize_blocker(item: ScheduleBlocker) -> ScheduleBlockerItem:
    return ScheduleBlockerItem(
        blocker_id=item.blocker_id,
        category=item.category,
        severity=item.severity,
        title=item.title,
        record_label=item.record_label,
        handle=item.handle,
        open_url=item.open_url,
        external_url=item.external_url,
        external_label=item.external_label,
        system=item.system,
        age_days=item.age_days,
        due_date=item.due_date,
        owner_name=item.owner_name,
        owner_department=item.owner_department,
        area=item.area,
        kind=item.kind,
        state=item.state,
        why=item.why,
        value=item.value,
        currency=item.currency,
        last_activity=item.last_activity,
        stale=item.stale,
        production=item.production,
        impact=item.impact,
    )


def _orders_for_page(overview: ScheduleProductivityOverview) -> list[Any]:
    """Late and due-soon orders (stale ones flagged, after the live ones) and undated
    orders that are still active; the full count is returned beside the list."""
    return [o for o in overview.orders if o.risk != "undated" or not o.stale]


def _drop_none_dict(obj: Any) -> Any:
    """Recursively remove keys whose value is ``None`` from a JSON-serializable dict/list."""
    if isinstance(obj, dict):
        return {k: _drop_none_dict(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_drop_none_dict(x) for x in obj]
    return obj


def _compact_schedule_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Drop ``None`` fields from heavy production-panel lists (``runs``, ``orders``,
    ``qc_holds``, ``inbound``) where the UI uses nullish checks, while keeping ``None``
    intact on ``blockers`` / ``areas`` / summary metrics."""
    for key in ("runs", "orders", "qc_holds"):
        if key in raw and isinstance(raw[key], list):
            raw[key] = _drop_none_dict(raw[key])
    if isinstance(raw.get("inbound"), dict):
        raw["inbound"] = _drop_none_dict(raw["inbound"])
    return raw


def build_schedule_response(
    overview: ScheduleProductivityOverview,
    *,
    category: Optional[str] = None,
    area: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    group: str = "active",
    summary: bool = False,
) -> ScheduleOverviewResponse:
    """Apply blocker group/category/area filters and pagination over a built overview.

    When ``summary=True`` (used by Home's ``?limit=1`` banner and ``?summary=1``), omit the
    heavy production-list arrays (``runs``, ``qc_holds``, ``orders``, ``areas``, ``inbound``)
    while keeping all counts, ``throughput``, ``open_backlog``, ``blocker_summary``,
    ``run_summary``, ``orders_total``, and the requested ``blockers`` page intact.
    """
    stale_group = group == "stale"
    omit_lists = stale_group or summary
    filtered = list(overview.stale_blockers if stale_group else overview.blockers)
    if category:
        filtered = [b for b in filtered if b.category == category]
    if area:
        needle = area.strip().lower()
        filtered = [
            b
            for b in filtered
            if needle in (b.area or "").lower()
            or needle in (b.owner_department or "").lower()
            or needle in (b.owner_name or "").lower()
            or needle in b.title.lower()
            or needle in b.record_label.lower()
        ]

    page_slice = filtered[offset : offset + limit]
    orders = _orders_for_page(overview)
    tp = overview.throughput
    ob = overview.open_backlog
    bs = overview.blocker_summary

    return ScheduleOverviewResponse(
        as_of=overview.as_of.isoformat(),
        mc_goals_url=overview.mc_goals_url,
        throughput=ScheduleThroughput(
            window_days=tp.window_days,
            tasks=ScheduleTaskThroughput(
                closed_7d=tp.tasks.closed_7d,
                closed_prior_7d=tp.tasks.closed_prior_7d,
                opened_7d=tp.tasks.opened_7d,
                opened_prior_7d=tp.tasks.opened_prior_7d,
                mc_closed_7d=tp.tasks.mc_closed_7d,
                mc_closed_prior_7d=tp.tasks.mc_closed_prior_7d,
                mc_opened_7d=tp.tasks.mc_opened_7d,
                mc_opened_prior_7d=tp.tasks.mc_opened_prior_7d,
                planner_closed_7d=tp.tasks.planner_closed_7d,
                planner_closed_prior_7d=tp.tasks.planner_closed_prior_7d,
                planner_opened_7d=tp.tasks.planner_opened_7d,
                planner_opened_prior_7d=tp.tasks.planner_opened_prior_7d,
                note=tp.tasks.note,
            ),
            sales_orders=ScheduleSalesOrderThroughput(
                closed_7d=tp.sales_orders.closed_7d,
                closed_prior_7d=tp.sales_orders.closed_prior_7d,
                opened_7d=tp.sales_orders.opened_7d,
                opened_prior_7d=tp.sales_orders.opened_prior_7d,
                note=tp.sales_orders.note,
            ),
            production=ScheduleProductionSnapshot(
                open_batches=tp.production.open_batches,
                active_holds=tp.production.active_holds,
                by_status=dict(tp.production.by_status),
                note=tp.production.note,
                stale_unmade_batches=tp.production.stale_unmade_batches,
                older_holds=tp.production.older_holds,
            ),
            progress=ScheduleProductionProgress(**asdict(tp.progress)),
        ),
        open_backlog=ScheduleOpenBacklog(
            open_orders_count=ob.open_orders_count,
            live_orders_count=ob.live_orders_count,
            stale_orders_count=ob.stale_orders_count,
            nothing_outstanding_count=ob.nothing_outstanding_count,
            past_required_date_count=ob.past_required_date_count,
            missing_required_date_count=ob.missing_required_date_count,
            usd_amount=ob.usd_amount,
            usd_order_count=ob.usd_order_count,
            cad_amount=ob.cad_amount,
            cad_order_count=ob.cad_order_count,
            other_currency_order_count=ob.other_currency_order_count,
            missing_value_or_currency_count=ob.missing_value_or_currency_count,
            functional_currency=ob.functional_currency,
            functional_cad_amount=ob.functional_cad_amount,
            applied_usd_to_cad_rate=ob.applied_usd_to_cad_rate,
            fx_rate_as_of=ob.fx_rate_as_of,
            fx_rate_source=ob.fx_rate_source,
            missing_fx_rate_order_count=ob.missing_fx_rate_order_count,
            note=ob.note,
            to_ship_count=ob.to_ship_count,
            active_count=ob.active_count,
            late_active_count=ob.late_active_count,
            late_left_out=[ScheduleLateLeftOut(**x) for x in ob.late_left_out],
            late_definition=ob.late_definition,
            due_soon_count=ob.due_soon_count,
            undated_active_count=ob.undated_active_count,
            undated_reason=ob.undated_reason,
        ),
        blocker_summary=ScheduleBlockerSummary(
            total_blockers=bs.total_blockers,
            by_category={k: int(bs.by_category.get(k, 0)) for k in BLOCKER_CATEGORIES},
            oldest_blocker_days=bs.oldest_blocker_days,
            median_wait_days=bs.median_wait_days,
            matters_measured=bs.matters_measured,
            matters_note=bs.matters_note,
            stale_blockers=bs.stale_blockers,
            stale_by_category={k: int(bs.stale_by_category.get(k, 0)) for k in BLOCKER_CATEGORIES},
            production_blockers=bs.production_blockers,
            stale_after_days=bs.stale_after_days,
            production_departments=list(bs.production_departments),
        ),
        blockers=[_serialize_blocker(b) for b in page_slice],
        areas=[] if summary else [
            ScheduleAreaSummary(
                area_id=a.area_id,
                area_name=a.area_name,
                area_kind=a.area_kind,
                closed_7d=a.closed_7d,
                opened_7d=a.opened_7d,
                open_blockers=a.open_blockers,
                oldest_blocker_days=a.oldest_blocker_days,
                median_wait_days=a.median_wait_days,
                open_url=a.open_url,
                note=a.note,
            )
            for a in overview.areas
        ],
        data_notes=list(overview.data_notes),
        total=len(filtered),
        limit=limit,
        offset=offset,
        has_more=(offset + len(page_slice)) < len(filtered),
        group="stale" if stale_group else "active",
        # The production sections ride with the active group only; a stale-group or summary
        # request carries just its summary figures and blockers.
        runs=[] if omit_lists else [ScheduleRun(**asdict(r)) for r in overview.runs],
        run_summary=ScheduleRunSummary(**asdict(overview.run_summary)) if overview.run_summary and not stale_group else None,
        qc_holds=[] if omit_lists else [ScheduleQcHold(**asdict(h)) for h in overview.qc_holds],
        orders=[] if omit_lists else [ScheduleOrderAtRisk(**asdict(o)) for o in orders[:LIST_LIMIT]],
        orders_total=0 if stale_group else len(orders),
        inbound=ScheduleInbound(**asdict(overview.inbound)) if overview.inbound and not omit_lists else None,
    )


def register(app: FastAPI, backend: Any, reader: Callable[..., Any]) -> None:
    """Register `GET /api/schedule/overview` directly on `app`."""
    cache = _PerReaderScheduleCache()

    @app.get(
        "/api/schedule/overview",
        response_model=ScheduleOverviewResponse,
        tags=["home"],
        responses={401: {}, 422: {}, 503: {}},
    )
    def schedule_overview(
        request: Request,
        category: Optional[str] = Query(
            None,
            max_length=40,
            description="Filter blockers by category: qc_hold, late_order, material_po, waiting_on_people, overdue_task",
        ),
        area: Optional[str] = Query(
            None,
            max_length=200,
            description="Case-insensitive filter on area, department, person, or record label",
        ),
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0, le=SCHEDULE_MAX_OFFSET),
        group: Optional[str] = Query(
            None,
            max_length=10,
            description="Blocker group: active (default) or stale (no activity in 60+ days)",
        ),
        who: Any = Depends(reader),
    ) -> Response:
        """Return measured 7-day throughput, ranked blockers by age, per-area productivity, and open backlog."""
        cat_norm = category.strip().lower() if category and category.strip() else None
        if cat_norm is not None and cat_norm not in BLOCKER_CATEGORIES:
            raise UserFacing(
                "invalid_request",
                f"Unknown category '{cat_norm}'. Expected one of: {', '.join(BLOCKER_CATEGORIES)}.",
                422,
            )
        area_norm = area.strip() if area and area.strip() else None
        group_norm = group.strip().lower() if group and group.strip() else "active"
        if group_norm not in BLOCKER_GROUPS:
            raise UserFacing(
                "invalid_request",
                f"Unknown group '{group_norm}'. Expected one of: {', '.join(BLOCKER_GROUPS)}.",
                422,
            )

        # Resolve reader ACL & active door BEFORE any cache lookup (fail-closed on undecided/revoked door).
        reader_id = _reader_cache_key(who)
        held_door, door_digest = _resolve_reader_door(backend, who)

        raw_refresh = (request.query_params.get("refresh") or "").strip().lower()
        force_refresh = raw_refresh in ("1", "true", "yes")
        if force_refresh:
            cache.invalidate_reader(reader_id)

        raw_summary = (request.query_params.get("summary") or "").strip().lower()
        summary_mode = raw_summary in ("1", "true", "yes") or (
            limit == 1
            and offset == 0
            and cat_norm is None
            and area_norm is None
            and group_norm == "active"
        )

        resp_key = (
            reader_id,
            door_digest,
            cat_norm,
            (area_norm or "").lower(),
            limit,
            offset,
            group_norm,
            summary_mode,
        )
        if not force_refresh:
            cached_json = cache.get_response(resp_key)
            if cached_json is not None:
                return Response(
                    cached_json,
                    media_type="application/json",
                    headers={"Cache-Control": "no-store"},
                )

        overview_key = (reader_id, door_digest)
        overview = None if force_refresh else cache.get_overview(overview_key)
        if overview is None:
            try:
                overview = _load_overview_for_reader(
                    backend,
                    who,
                    held_door=held_door,
                )
            except UserFacing:
                raise
            except Exception:  # noqa: BLE001 - logged with its traceback, said plainly
                LOG.exception("schedule overview failed")
                raise UserFacing(
                    "schedule_unavailable",
                    "The schedule overview could not be read right now; try again in a moment.",
                    500,
                ) from None
            cache.put_overview(overview_key, overview)

        payload = build_schedule_response(
            overview,
            category=cat_norm,
            area=area_norm,
            limit=limit,
            offset=offset,
            group=group_norm,
            summary=summary_mode,
        )
        masked = mask_served_in(_compact_schedule_payload(payload.model_dump(mode="json")))
        encoded = json.dumps(masked, ensure_ascii=False, separators=(",", ":"))
        cache.put_response(resp_key, encoded)
        return Response(
            encoded,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
