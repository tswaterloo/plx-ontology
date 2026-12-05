"""Live 6-stage purchasing lifecycle API (`GET /api/po/pipeline`).

Exposes the end-to-end purchasing tracker (`PO -> Sent -> ETA -> Shipped/BOL ->
POD -> ERP Receipt`) strictly through the authenticated reader's own guarded PG
schema (`*_sql` via `operating.ontology_tools_sql.scoped_read` and the reader's
decided door). Never queries raw `biz` / `ontology` / `public` schemas and never
bypasses ACLs, doors, or people exclusion.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import date
import hashlib
import json
import threading
import time
from typing import Any, Callable, Literal, Mapping, Optional
from urllib.parse import quote

from fastapi import Depends, FastAPI, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from operating.card_text import mask_served_in
from operating.po_status import business_today
from operating.purchasing_loop import (
    LIFECYCLE_GROUPS,
    lifecycle_groups,
    LOOP_EXCEPTION_NEXT_STEP,
    PURCHASING_STAGE_SEQUENCE,
    PurchasingLoopItem,
    PurchasingLoopReport,
    build_purchasing_loop,
    load_purchasing_loop_from_pg,
    validate_guarded_schema,
)
from .errors import UserFacing

PIPELINE_STAGES: tuple[str, ...] = PURCHASING_STAGE_SEQUENCE
PIPELINE_EXCEPTIONS: tuple[str, ...] = tuple(LOOP_EXCEPTION_NEXT_STEP.keys())
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
PIPELINE_MAX_OFFSET = 10_000
MAX_FETCH_WINDOW = 500
PIPELINE_READ_SECONDS = 15.0
PIPELINE_CACHE_TTL_SECONDS = 45.0
PIPELINE_CACHE_MAX_ENTRIES = 64
PIPELINE_REPORT_CACHE_MAX_ENTRIES = 32


class _PipelineModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CitationValues(_PipelineModel):
    """A receipt's or supplier invoice's stored values (its ``receipts`` /
    ``supplier_invoices`` row): quantities and amounts as decimal strings, each amount in its
    own currency, never parsed from the citation's snippet."""
    number: Optional[str] = None
    quantity: Optional[str] = None
    amount: Optional[str] = None
    currency: Optional[str] = None
    amount_due: Optional[str] = None
    due_currency: Optional[str] = None
    paid: Optional[bool] = None
    due_date: Optional[str] = None
    payment: Optional[Literal["paid", "credit_applied", "open", "credit", "unpaid"]] = None


class PurchasingEvidenceCitation(_PipelineModel):
    kind: str
    handle: str
    label: str
    date: Optional[str] = None
    snippet: Optional[str] = None
    system: Optional[str] = None
    open_url: str
    values: Optional[CitationValues] = None


class PurchasingActionDraft(_PipelineModel):
    action_kind: str
    recommended_step: str
    requires_confirmation: bool = True
    editable_fields: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    template_id: Optional[str] = None


class PurchasingPipelineException(_PipelineModel):
    exception_kind: str
    severity: str
    why: str
    recommended_next_step: str
    citations: list[PurchasingEvidenceCitation] = Field(default_factory=list)
    draft: PurchasingActionDraft


class PurchasingPipelineItem(_PipelineModel):
    po_number: str
    supplier_po_number: Optional[str] = None
    po_handle: str
    open_url: str
    supplier: str
    supplier_handle: Optional[str] = None
    status: str
    stage: str
    stage_index: int
    stage_timestamps: dict[str, Optional[str]] = Field(default_factory=dict)
    order_date: Optional[str] = None
    requested_date: Optional[str] = None
    eta_date: Optional[str] = None
    eta_source: Optional[str] = None
    days_overdue: Optional[int] = None
    carrier: Optional[str] = None
    tracking_number: Optional[str] = None
    bol_number: Optional[str] = None
    pod_status: Literal["received", "missing", "pending"]
    receipt_status: Literal["posted", "short", "missing", "pending"]
    receipt_numbers: list[str] = Field(default_factory=list)
    invoice_numbers: list[str] = Field(default_factory=list)
    ordered_qty: Optional[str] = None
    received_qty: Optional[str] = None
    receipt_gap_qty: Optional[str] = None
    exceptions: list[str] = Field(default_factory=list)
    exception_details: list[PurchasingPipelineException] = Field(default_factory=list)
    why: Optional[str] = None
    citations: list[PurchasingEvidenceCitation] = Field(default_factory=list)
    recommended_next_step: Optional[str] = None
    draft_followup: Optional[PurchasingActionDraft] = None


class PurchasingPipelineSummary(_PipelineModel):
    as_of: str
    total_evaluated: int
    stages: dict[str, int]
    exceptions: dict[str, int]


class PurchasingPipelineResponse(_PipelineModel):
    summary: PurchasingPipelineSummary
    items: list[PurchasingPipelineItem]
    total: int
    limit: int
    offset: int
    has_more: bool


def _citation_url(kind: str, handle: str, po_number: str) -> str:
    if kind == "purchase_order" and po_number:
        return f"/po/{quote(po_number, safe='')}"
    return f"/source?handle={quote(handle, safe='')}"


def _serialize_citation(cite: Any, po_number: str) -> PurchasingEvidenceCitation:
    return PurchasingEvidenceCitation(
        kind=cite.kind,
        handle=cite.handle,
        label=cite.label,
        date=cite.date,
        snippet=cite.snippet,
        system=cite.system,
        open_url=_citation_url(cite.kind, cite.handle, po_number),
        values=CitationValues(**got) if (got := getattr(cite, "values", None)) else None,
    )


def _serialize_draft(draft: Any) -> PurchasingActionDraft:
    return PurchasingActionDraft(
        action_kind=draft.action_kind,
        recommended_step=draft.recommended_step,
        requires_confirmation=bool(draft.requires_confirmation),
        editable_fields=dict(draft.editable_fields),
        missing_fields=list(draft.missing_fields),
        template_id=draft.template_id,
    )


def _pod_status(item: PurchasingLoopItem) -> Literal["received", "missing", "pending"]:
    exc_kinds = {exc.exception_kind for exc in item.exceptions}
    if item.stage_timestamps.get("pod_received") or item.stage == "pod_received":
        return "received"
    if "shipped_no_pod" in exc_kinds:
        return "missing"
    if item.stage == "receipt_posted":
        return "received"
    return "pending"


def _receipt_status(item: PurchasingLoopItem) -> Literal["posted", "short", "missing", "pending"]:
    exc_kinds = {exc.exception_kind for exc in item.exceptions}
    if item.receipt_gap_qty is not None and item.receipt_gap_qty > 0:
        return "short"
    if item.receipt_numbers:
        return "posted"
    if "pod_missing_erp_receipt" in exc_kinds:
        return "missing"
    return "pending"


def _days_overdue(item: PurchasingLoopItem, as_of: date) -> Optional[int]:
    if item.stage in ("pod_received", "receipt_posted"):
        return None
    if item.eta_date is not None and item.eta_date < as_of:
        return (as_of - item.eta_date).days
    if item.eta_date is None and item.requested_date is not None and item.requested_date < as_of:
        return (as_of - item.requested_date).days
    return None


def _serialize_item(item: PurchasingLoopItem, as_of: date) -> PurchasingPipelineItem:
    primary_exc = item.exceptions[0] if item.exceptions else None
    exc_details = [
        PurchasingPipelineException(
            exception_kind=exc.exception_kind,
            severity=exc.severity,
            why=exc.why,
            recommended_next_step=exc.recommended_next_step,
            citations=[_serialize_citation(c, item.po_number) for c in exc.citations],
            draft=_serialize_draft(exc.draft),
        )
        for exc in item.exceptions
    ]
    return PurchasingPipelineItem(
        po_number=item.po_number,
        supplier_po_number=item.supplier_po_number,
        po_handle=item.po_handle,
        open_url=f"/po/{quote(item.po_number, safe='')}",
        supplier=item.supplier,
        supplier_handle=item.supplier_handle,
        status=item.status,
        stage=item.stage,
        stage_index=item.stage_index,
        stage_timestamps=dict(item.stage_timestamps),
        order_date=item.order_date.isoformat() if item.order_date else None,
        requested_date=item.requested_date.isoformat() if item.requested_date else None,
        eta_date=item.eta_date.isoformat() if item.eta_date else None,
        eta_source=item.eta_source,
        days_overdue=_days_overdue(item, as_of),
        carrier=item.carrier,
        tracking_number=item.tracking_number,
        bol_number=item.bol_number,
        pod_status=_pod_status(item),
        receipt_status=_receipt_status(item),
        receipt_numbers=list(item.receipt_numbers),
        invoice_numbers=list(item.invoice_numbers),
        ordered_qty=str(item.ordered_qty) if item.ordered_qty is not None else None,
        received_qty=str(item.received_qty) if item.received_qty is not None else None,
        receipt_gap_qty=str(item.receipt_gap_qty) if item.receipt_gap_qty is not None else None,
        exceptions=[exc.exception_kind for exc in item.exceptions],
        exception_details=exc_details,
        why=primary_exc.why if primary_exc else None,
        citations=[_serialize_citation(c, item.po_number) for c in item.citations],
        recommended_next_step=primary_exc.recommended_next_step if primary_exc else None,
        draft_followup=_serialize_draft(primary_exc.draft) if primary_exc else None,
    )


def _mock_pipeline_report() -> PurchasingLoopReport:
    """Synthetic fixture report for `--mock` / contract testing (zero real vendor data)."""
    as_of = date(2026, 10, 29)
    return build_purchasing_loop(
        purchase_orders=[
            {
                "handle": "bc://demo/purchaseOrders/90410",
                "po_number": "90410",
                "supplier": "Harbor Botanicals Supply",
                "status": "draft",
                "order_date": "2026-10-29",
                "requested_date": "2026-11-12",
                "ordered_qty": "2500",
                "erp_system": "bc",
            },
            {
                "handle": "bc://demo/purchaseOrders/90412",
                "po_number": "90412",
                "supplier": "Maple Leaf Soapworks",
                "supplier_email": "orders@mapleleaf.example",
                "status": "open",
                "order_date": "2026-10-10",
                "requested_date": "2026-10-17",
                "ordered_qty": "5000",
                "erp_system": "bc",
            },
            {
                "handle": "bc://demo/purchaseOrders/90388",
                "po_number": "90388",
                "supplier": "Northwind Packaging",
                "supplier_email": "dispatch@northwind.example",
                "status": "open",
                "order_date": "2026-10-08",
                "requested_date": "2026-10-24",
                "promised_date": "2026-10-24",
                "ordered_qty": "12000",
                "erp_system": "bc",
            },
            {
                "handle": "bc://demo/purchaseOrders/90455",
                "po_number": "90455",
                "supplier": "Ridgeway Labels",
                "supplier_email": "shipping@ridgeway.example",
                "status": "open",
                "order_date": "2026-10-14",
                "requested_date": "2026-10-25",
                "promised_date": "2026-10-26",
                "ordered_qty": "8000",
                "erp_system": "bc",
            },
            {
                "handle": "bc://demo/purchaseOrders/90460",
                "po_number": "90460",
                "supplier": "Cedar Creek Containers",
                "supplier_email": "logistics@cedarcreek.example",
                "status": "open",
                "order_date": "2026-10-12",
                "requested_date": "2026-10-22",
                "promised_date": "2026-10-23",
                "ordered_qty": "4000",
                "erp_system": "bc",
            },
            {
                "handle": "bc://demo/purchaseOrders/90472",
                "po_number": "90472",
                "supplier": "Summit Fragrances",
                "supplier_email": "ap@summitfragrance.example",
                "status": "open",
                "order_date": "2026-10-02",
                "requested_date": "2026-10-18",
                "promised_date": "2026-10-18",
                "ordered_qty": "1000",
                "erp_system": "bc",
            },
        ],
        emails=[
            {
                "handle": "graph-mail://demo/messages/msg-5531",
                "message_id": "msg-5531",
                "subject": "PO 90455 shipped - BOL-7712 via FedEx",
                "sender": "shipping@ridgeway.example",
                "received_date": "2026-10-21",
                "said": "Dispatched via FedEx tracking 1Z999AA10123456784 with BOL-7712.",
                "records": ["bc://demo/purchaseOrders/90455"],
            },
            {
                "handle": "graph-mail://demo/messages/msg-5540",
                "message_id": "msg-5540",
                "subject": "Signed Proof of Delivery for PO 90460",
                "sender": "logistics@cedarcreek.example",
                "received_date": "2026-10-24",
                "said": "Attached signed delivery receipt (POD) for PO 90460 via Old Dominion.",
                "records": ["bc://demo/purchaseOrders/90460"],
            },
        ],
        attachments=[
            {
                "handle": "sp://demo/attachments/BOL-7712.pdf",
                "name": "BOL-7712.pdf",
                "message_ref": "msg-5531",
                "seen_at": "2026-10-21",
                "records": ["bc://demo/purchaseOrders/90455"],
            },
            {
                "handle": "sp://demo/attachments/POD-90460-signed.pdf",
                "name": "POD-90460-signed.pdf",
                "message_ref": "msg-5540",
                "seen_at": "2026-10-24",
                "records": ["bc://demo/purchaseOrders/90460"],
            },
        ],
        # what the model read in those messages (the steps come only from such readings)
        events=[
            {"message_key": "msg-5531", "n": 1, "po_handle": "bc://demo/purchaseOrders/90455",
             "kind": "shipped", "event_date": "2026-10-21", "quote": "Dispatched via FedEx",
             "cited_in": "message", "confidence": "high", "said_at": "2026-10-21T15:00:00+00:00",
             "handle": "graph-mail://demo/messages/msg-5531", "mailbox": "demo",
             "sender": "shipping@ridgeway.example", "subject": "PO 90455 shipped",
             "carrier": "FedEx", "tracking": "1Z999AA10123456784", "bol": "BOL-7712"},
            {"message_key": "msg-5540", "n": 1, "po_handle": "bc://demo/purchaseOrders/90460",
             "kind": "delivered", "event_date": "2026-10-24",
             "quote": "Attached signed delivery receipt (POD)", "cited_in": "message",
             "confidence": "high", "said_at": "2026-10-24T15:00:00+00:00",
             "handle": "graph-mail://demo/messages/msg-5540", "mailbox": "demo",
             "sender": "logistics@cedarcreek.example", "subject": "Signed Proof of Delivery"},
        ],
        receipts=[
            {
                "handle": "bc://demo/receipts/REC-90472",
                "receipt_number": "REC-90472",
                "po_handle": "bc://demo/purchaseOrders/90472",
                "po_number": "90472",
                "supplier": "Summit Fragrances",
                "received_date": "2026-10-19",
                "total_received_qty": "1000",
            },
        ],
        as_of=as_of,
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
    custom = getattr(backend, "purchasing_loop_report", None)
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
                "Your purchasing pipeline access is updating; try again in a moment.",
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
        "The purchasing pipeline requires an active guarded database connection.",
        503,
    )


class _PerReaderPipelineCache:
    """Thread-safe bounded TTL cache strictly isolated by `(reader_key, door_digest, ...)`."""

    def __init__(
        self,
        *,
        ttl_seconds: float = PIPELINE_CACHE_TTL_SECONDS,
        max_entries: int = PIPELINE_CACHE_MAX_ENTRIES,
        max_reports: int = PIPELINE_REPORT_CACHE_MAX_ENTRIES,
    ) -> None:
        self._ttl = float(ttl_seconds)
        self._max_entries = max(1, int(max_entries))
        self._max_reports = max(1, int(max_reports))
        self._lock = threading.Lock()
        self._responses: OrderedDict[tuple[Any, ...], tuple[float, str]] = OrderedDict()
        self._reports: OrderedDict[tuple[Any, ...], tuple[float, PurchasingLoopReport]] = OrderedDict()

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

    def get_report(self, key: tuple[Any, ...]) -> Optional[PurchasingLoopReport]:
        now = time.monotonic()
        with self._lock:
            hit = self._reports.get(key)
            if hit is None:
                return None
            exp, report = hit
            if exp <= now:
                self._reports.pop(key, None)
                return None
            self._reports.move_to_end(key)
            return report

    def put_report(self, key: tuple[Any, ...], report: PurchasingLoopReport) -> None:
        now = time.monotonic()
        with self._lock:
            self._reports[key] = (now + self._ttl, report)
            self._reports.move_to_end(key)
            self._prune(self._reports, now, self._max_reports)

    def invalidate_reader(self, reader_id: str) -> None:
        with self._lock:
            for k in [k for k in self._responses if k[0] == reader_id]:
                self._responses.pop(k, None)
            for k in [k for k in self._reports if k[0] == reader_id]:
                self._reports.pop(k, None)


def _load_report_for_reader(
    backend: Any,
    who: Any,
    *,
    fetch_limit: int,
    held_door: Optional[tuple[Any, Any, Any]] = None,
) -> PurchasingLoopReport:
    """Load the purchasing lifecycle report strictly through the reader's guarded PG schema."""
    custom = getattr(backend, "purchasing_loop_report", None)
    if callable(custom):
        return custom(who, limit=fetch_limit)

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
                "Your purchasing pipeline access is updating; try again in a moment.",
                503,
            )
        door_obj, dsn, comms = held
        from operating.ontology_tools_sql import Door, ToolError, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import sql_views

        guarded = validate_guarded_schema(sql_views.guarded_schema())

        def _work(pg: Any) -> PurchasingLoopReport:
            return load_purchasing_loop_from_pg(
                pg,
                guarded_schema=guarded,
                as_of=business_today(),
                limit=fetch_limit,
                offset=0,
            )

        try:
            with pool_for(dsn).connection() as pg:
                return scoped_read(
                    pg,
                    Door(door_obj.grant),
                    _work,
                    PIPELINE_READ_SECONDS,
                    person=False,
                    extra=comms if isinstance(comms, Mapping) else None,
                )
        except ToolError as exc:
            status = 503 if exc.code in ("not_ready", "busy", "timeout") else 500
            raise UserFacing(
                "pipeline_unavailable",
                "The purchasing pipeline could not be read right now; try again in a moment.",
                status,
            ) from None

    if type(backend).__name__ == "MockBackend" or getattr(backend, "is_mock", False):
        return _mock_pipeline_report()

    raise UserFacing(
        "not_ready",
        "The purchasing pipeline requires an active guarded database connection.",
        503,
    )


def build_pipeline_response(
    report: PurchasingLoopReport,
    *,
    stage: Optional[str] = None,
    exception: Optional[str] = None,
    supplier: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> PurchasingPipelineResponse:
    """Apply stage/exception/supplier filters and pagination over an evaluated report."""
    filtered: list[PurchasingLoopItem] = list(report.items)
    has_filters = False

    if stage:
        has_filters = True
        filtered = [item for item in filtered if item.stage == stage]
    if exception:
        has_filters = True
        filtered = [
            item
            for item in filtered
            if any(exc.exception_kind == exception for exc in item.exceptions)
        ]
    if supplier:
        has_filters = True
        needle = supplier.strip().lower()
        filtered = [
            item
            for item in filtered
            if needle in item.supplier.lower()
            or needle in item.po_number.lower()
            or (item.supplier_po_number and needle in item.supplier_po_number.lower())
        ]

    # Sort actionable exceptions first (overdue/missing highest priority), then earliest stage.
    filtered.sort(
        key=lambda it: (
            0 if it.exceptions else 1,
            it.stage_index,
            it.eta_date or it.requested_date or date.max,
            it.po_number,
        )
    )

    page_slice = filtered[offset : offset + limit]
    filtered_total = len(filtered) if has_filters else max(report.total, len(filtered))
    has_more = (offset + len(page_slice) < len(filtered)) or (
        not has_filters and report.has_more
    )

    summary = PurchasingPipelineSummary(
        as_of=report.as_of.isoformat(),
        total_evaluated=len(report.items),
        stages={s: int(report.stage_counts.get(s, 0)) for s in PIPELINE_STAGES},
        exceptions={e: int(report.exception_counts.get(e, 0)) for e in PIPELINE_EXCEPTIONS},
    )

    return PurchasingPipelineResponse(
        summary=summary,
        items=[_serialize_item(item, report.as_of) for item in page_slice],
        total=filtered_total,
        limit=limit,
        offset=offset,
        has_more=has_more,
    )


def register(app: FastAPI, backend: Any, reader: Callable[..., Any]) -> None:
    """Register the 6-stage purchasing pipeline API route on `app`."""
    cache = _PerReaderPipelineCache()

    @app.get(
        "/api/po/pipeline",
        response_model=PurchasingPipelineResponse,
        tags=["home"],
        responses={401: {}, 422: {}, 503: {}},
    )
    def po_pipeline(
        request: Request,
        stage: Optional[str] = Query(
            None,
            max_length=40,
            description="Filter by lifecycle stage: created, sent, eta_confirmed, shipped_bol, pod_received, receipt_posted",
        ),
        exception: Optional[str] = Query(
            None,
            max_length=40,
            description="Filter by exception kind: missing_eta, overdue_eta, shipped_no_pod, pod_missing_erp_receipt, receipt_missing_invoice",
        ),
        supplier: Optional[str] = Query(
            None,
            max_length=200,
            description="Case-insensitive filter on supplier name or PO number",
        ),
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0, le=PIPELINE_MAX_OFFSET),
        who: Any = Depends(reader),
    ) -> Response:
        """Return the authenticated reader's 6-stage purchasing pipeline and actionable exceptions."""
        stage_norm = stage.strip().lower() if stage and stage.strip() else None
        if stage_norm is not None and stage_norm not in PIPELINE_STAGES:
            raise UserFacing(
                "invalid_request",
                f"Unknown stage '{stage_norm}'. Expected one of: {', '.join(PIPELINE_STAGES)}.",
                422,
            )
        exc_norm = exception.strip().lower() if exception and exception.strip() else None
        if exc_norm is not None and exc_norm not in PIPELINE_EXCEPTIONS:
            raise UserFacing(
                "invalid_request",
                f"Unknown exception '{exc_norm}'. Expected one of: {', '.join(PIPELINE_EXCEPTIONS)}.",
                422,
            )
        supplier_norm = supplier.strip() if supplier and supplier.strip() else None
        fetch_limit = min(MAX_FETCH_WINDOW, max(200, offset + limit))

        # Resolve reader ACL & active door BEFORE any cache lookup (fail-closed on undecided/revoked door).
        reader_id = _reader_cache_key(who)
        held_door, door_digest = _resolve_reader_door(backend, who)

        # Read ?refresh=1 from raw query_params to avoid mutating the OpenAPI contract.
        raw_refresh = (request.query_params.get("refresh") or "").strip().lower()
        force_refresh = raw_refresh in ("1", "true", "yes")
        if force_refresh:
            cache.invalidate_reader(reader_id)

        resp_key = (
            reader_id,
            door_digest,
            stage_norm,
            exc_norm,
            (supplier_norm or "").lower(),
            limit,
            offset,
        )
        if not force_refresh:
            cached_json = cache.get_response(resp_key)
            if cached_json is not None:
                return Response(
                    cached_json,
                    media_type="application/json",
                    headers={"Cache-Control": "no-store"},
                )

        report_key = (reader_id, door_digest, fetch_limit)
        report = None if force_refresh else cache.get_report(report_key)
        if report is None:
            report = _load_report_for_reader(
                backend,
                who,
                fetch_limit=fetch_limit,
                held_door=held_door,
            )
            cache.put_report(report_key, report)

        payload = build_pipeline_response(
            report,
            stage=stage_norm,
            exception=exc_norm,
            supplier=supplier_norm,
            limit=limit,
            offset=offset,
        )
        masked = mask_served_in(payload.model_dump(mode="json"))
        encoded = json.dumps(masked, ensure_ascii=False, separators=(",", ":"))
        cache.put_response(resp_key, encoded)
        return Response(
            encoded,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )


# --------------------------------------------------------------------------- PO lifecycle
# Each PO's lifecycle as its records and its mail state it (``operating.purchasing_events``
# reads the mail; ``purchasing_loop.lifecycle_steps`` lays out the steps), the reader's own
# "my POs" groups, and the found-but-not-recorded facts as changes the reader prepares and
# then confirms on the prepared-writes desk. Nothing here writes anything.

MAX_PREPARE = 50


class LifecycleStepView(_PipelineModel):
    step: str
    state: Literal["recorded", "found", "missing"]
    date: Optional[str] = None
    detail: str
    confidence: Optional[str] = None
    citations: list[PurchasingEvidenceCitation] = Field(default_factory=list)


class LifecycleUpdateView(_PipelineModel):
    key: str
    kind: Literal["portal_po_update", "bc_po_comment", "flag"]
    po_number: str
    supplier: str
    title: str
    reason: str
    confidence: str
    citations: list[PurchasingEvidenceCitation] = Field(default_factory=list)
    system: Optional[str] = None
    operation: Optional[str] = None
    change: dict[str, Any] = Field(default_factory=dict)
    flag: Optional[str] = None


class LifecyclePo(_PipelineModel):
    po_number: str
    supplier_po_number: Optional[str] = None
    po_handle: str
    open_url: str
    supplier: str
    status: str
    order_date: Optional[str] = None
    eta_date: Optional[str] = None
    stage: str
    mine: bool = False
    steps: list[LifecycleStepView] = Field(default_factory=list)
    updates: list[LifecycleUpdateView] = Field(default_factory=list)


class PoLifecycleResponse(_PipelineModel):
    as_of: str
    events_status: str
    items: list[LifecyclePo]


class MyPosResponse(_PipelineModel):
    as_of: str
    events_status: str
    scope: Literal["mine", "all"]
    evaluated: int
    counts: dict[str, int]
    groups: dict[str, list[LifecyclePo]]
    updates: list[LifecycleUpdateView]


class PrepareUpdatesRequest(_PipelineModel):
    keys: list[str] = Field(min_length=1, max_length=MAX_PREPARE)


class PreparedUpdateResult(_PipelineModel):
    key: str
    prepared_id: Optional[str] = None
    error: Optional[str] = None


class PrepareUpdatesResponse(_PipelineModel):
    results: list[PreparedUpdateResult]


def _update_view(u: Any) -> LifecycleUpdateView:
    args = (u.proposal or {}).get("arguments") or {}
    return LifecycleUpdateView(
        key=u.key, kind=u.kind, po_number=u.po_number, supplier=u.supplier, title=u.title,
        reason=u.reason, confidence=u.confidence,
        citations=[_serialize_citation(c, u.po_number) for c in u.citations],
        system=args.get("system"), operation=args.get("operation"),
        change=dict(args.get("change") or {}), flag=u.flag)


def _lifecycle_po(item: PurchasingLoopItem, mine: bool) -> LifecyclePo:
    from .presentation import counted_words
    return LifecyclePo(
        po_number=item.po_number, supplier_po_number=item.supplier_po_number,
        po_handle=item.po_handle, open_url=f"/po/{quote(item.po_number, safe='')}",
        supplier=item.supplier, status=item.status,
        order_date=item.order_date.isoformat() if item.order_date else None,
        eta_date=item.eta_date.isoformat() if item.eta_date else None, stage=item.stage,
        mine=mine,
        # the source's "n thing(s)" said with the plural its count calls for, as every shown
        # sentence is (``presentation.counted_words``)
        steps=[LifecycleStepView(step=s.step, state=s.state, date=s.date,
                                 detail=counted_words(s.detail),
                                 confidence=s.confidence,
                                 citations=[_serialize_citation(c, item.po_number)
                                            for c in s.citations]) for s in item.lifecycle],
        updates=[_update_view(u) for u in item.updates])


def _reader_ids(who: Any) -> set[str]:
    """The reader's own mailbox ids: their personal object ids and email identities from the
    session (handles both bare ids and ``employee:<oid>`` / ``user:<oid>`` principals, never
    groups or staff/role tags)."""
    session = getattr(who, "session", None)
    out: set[str] = set()
    for raw in (getattr(session, "principals", None) or ()):
        s = str(raw or "").strip().lower()
        if not s:
            continue
        if ":" in s:
            prefix, rest = s.split(":", 1)
            if prefix in ("employee", "user", "entra") and rest and ":" not in rest:
                out.add(rest)
        else:
            out.add(s)
    for raw in (getattr(session, "identities", None) or ()):
        s = str(raw or "").strip().lower()
        if not s:
            continue
        if ":" in s:
            prefix, rest = s.split(":", 1)
            if prefix in ("employee", "user", "entra") and rest and ":" not in rest:
                out.add(rest)
        else:
            out.add(s)
    oid = str(getattr(session, "subject_oid", None) or "").strip().lower()
    if oid:
        out.add(oid)
    return out


def _guarded_read(backend: Any, who: Any, work: Callable[[Any, str], Any]) -> Any:
    """``work(pg, guarded_schema)`` through the reader's own decided door (fail closed)."""
    doors = getattr(backend, "doors", None)
    if doors is None:
        raise UserFacing("not_ready", "Purchase order lifecycles need the database.", 503)
    held = doors.get(who) or doors.decide_now(who)
    if held is None:
        rec_fn = getattr(doors, "record_door_now", None)
        if callable(rec_fn):
            held = rec_fn(who)
    if held is None:
        raise UserFacing("not_ready", "Your access is updating; try again in a moment.", 503)
    door_obj, dsn, comms = held
    from operating.ontology_tools_sql import Door, ToolError, scoped_read
    from operating.page_reads import pool_for
    from operating.pg import sql_views
    guarded = validate_guarded_schema(sql_views.guarded_schema())
    try:
        with pool_for(dsn).connection() as pg:
            return scoped_read(pg, Door(door_obj.grant), lambda c: work(c, guarded),
                               PIPELINE_READ_SECONDS, person=False,
                               extra=comms if isinstance(comms, Mapping) else None)
    except ToolError as exc:
        status = 503 if exc.code in ("not_ready", "busy", "timeout") else 500
        raise UserFacing("lifecycle_unavailable", "The purchase order lifecycle could not be "
                         "read right now; try again in a moment.", status) from None


def _record_row(backend: Any, who: Any, record: str) -> Optional[str]:
    """The handle of the purchase order row ``record`` was read into (``page_sql.resolve``:
    the business view's own lineage; the row's read through the reader's door decides
    whether they see it); None when it is no PO's row."""
    from . import page_sql
    try:
        return page_sql.resolve(backend, who, "purchase_order", record)
    except page_sql.NotFound:
        return None
    except page_sql.PageDoorUnavailable:
        raise UserFacing("lifecycle_unavailable", "The purchase order lifecycle could not be "
                         "read right now; try again in a moment.", 503) from None


def lifecycle_report(backend: Any, who: Any, po_number: Optional[str] = None,
                     *, handle: Optional[str] = None, supplier: Optional[str] = None,
                     system: Optional[str] = None) -> PurchasingLoopReport:
    """The reader's lifecycle report: every PO still to follow, or the POs of one number
    (strictly narrowed by ``handle``/``supplier``/``system`` when provided; fails closed)."""
    from dataclasses import replace
    from operating.purchasing_loop import _matches_po_identity, load_lifecycle_from_pg
    custom = getattr(backend, "purchasing_lifecycle_report", None)
    if callable(custom):
        report = custom(who, po_number)
        if handle or supplier or system:
            kept = tuple(
                i for i in report.items
                if _matches_po_identity(
                    {"po_handle": i.po_handle, "supplier": i.supplier},
                    handle=handle, supplier=supplier, system=system,
                )
            )
            return replace(report, items=kept, total=len(kept))
        return report
    return _guarded_read(backend, who, lambda pg, schema: load_lifecycle_from_pg(
        pg, schema, as_of=business_today(), po_number=po_number,
        handle=handle, supplier=supplier, system=system))


def my_pos(report: PurchasingLoopReport, who: Any, scope: str) -> MyPosResponse:
    ids = _reader_ids(who)
    groups: dict[str, list[LifecyclePo]] = {g: [] for g in LIFECYCLE_GROUPS}
    updates: list[LifecycleUpdateView] = []
    for item in report.items:
        mine = bool(ids & {m.lower() for m in item.mailboxes})
        if scope == "mine" and not mine:
            continue
        view = _lifecycle_po(item, mine)
        for g in lifecycle_groups(item, report.as_of):
            groups[g].append(view)
        updates += view.updates
    for g in groups.values():
        g.sort(key=lambda p: (p.eta_date or p.order_date or "", p.po_number))
    return MyPosResponse(
        as_of=report.as_of.isoformat(), events_status=report.events_status, scope=scope,
        evaluated=len(report.items), counts={g: len(v) for g, v in groups.items()},
        groups=groups, updates=updates)


def register_lifecycle(app: FastAPI, backend: Any, reader: Callable[..., Any]) -> None:
    """The PO lifecycle routes: one PO's timeline, the reader's POs, and preparing the
    changes the mail supports (each confirmed by the reader on ``/api/prepared/{id}``)."""

    @app.get("/api/po/lifecycle", response_model=PoLifecycleResponse, tags=["home"],
             responses={401: {}, 422: {}, 503: {}})
    def po_lifecycle(po: str = Query(..., min_length=1, max_length=60),
                     handle: Optional[str] = Query(None, min_length=1, max_length=512),
                     supplier: Optional[str] = Query(None, min_length=1, max_length=200),
                     system: Optional[str] = Query(None, min_length=1, max_length=60),
                     record: Optional[str] = Query(None, min_length=1, max_length=700),
                     who: Any = Depends(reader)) -> Response:
        """Every PO carrying this number that you can see (its Portal, FileMaker, BC or Sage
        number): each step recorded, found in its mail (the exact words, opening the
        original) or missing, and the changes the mail supports. Optional ``handle``,
        ``supplier``, and ``system`` key the lookup to one canonical PO (fail closed).
        ``record``: a record id (a record page's own); the one PO whose business row that
        record was read into, never another order under the same number (none when the
        record is no PO's)."""
        if record is not None and handle is None:
            handle = _record_row(backend, who, record)
        if record is not None and handle is None:
            body = PoLifecycleResponse(as_of=business_today().isoformat(), events_status="ok",
                                       items=[])   # the record is no PO's: none, never by number
        else:
            report = lifecycle_report(backend, who, po, handle=handle, supplier=supplier,
                                      system=system)
            ids = _reader_ids(who)
            body = PoLifecycleResponse(
                as_of=report.as_of.isoformat(), events_status=report.events_status,
                items=[_lifecycle_po(i, bool(ids & {m.lower() for m in i.mailboxes}))
                       for i in report.items])
        return Response(json.dumps(mask_served_in(body.model_dump(mode="json")),
                                   ensure_ascii=False, separators=(",", ":")), media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    @app.get("/api/po/mine", response_model=MyPosResponse, tags=["home"],
             responses={401: {}, 422: {}, 503: {}})
    def po_mine(scope: Literal["mine", "all"] = Query("mine"),
                who: Any = Depends(reader)) -> Response:
        """Your POs (their mail is in your mailbox; ``all``: every PO you can see) still to
        follow: past the supplier's date, awaiting acknowledgement, delivered with no
        receipt, invoiced with no receipt, and the review list of record updates."""
        body = my_pos(lifecycle_report(backend, who), who, scope)
        return Response(json.dumps(mask_served_in(body.model_dump(mode="json")),
                                   ensure_ascii=False, separators=(",", ":")), media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    @app.post("/api/po/updates/prepare", response_model=PrepareUpdatesResponse,
              tags=["actions"], responses={401: {}, 422: {}, 503: {}})
    def po_updates_prepare(body: PrepareUpdatesRequest, who: Any = Depends(reader)
                           ) -> PrepareUpdatesResponse:
        """Prepare the record updates you picked (by key) for your two-step confirm: each is
        rebuilt from what you can see now (never from what the page sent), read from its
        system as you and checked like any prepared change. Nothing is written here; a flag
        (receipt, AP) is never prepared."""
        report = lifecycle_report(backend, who)
        found = {u.key: u for i in report.items for u in i.updates if u.proposal}
        out: list[PreparedUpdateResult] = []
        for key in dict.fromkeys(body.keys):
            u = found.get(key)
            if u is None:
                out.append(PreparedUpdateResult(key=key, error="Not a change you can prepare "
                                                "now (gone, a flag, or not visible to you)."))
                continue
            try:
                pid = backend.prepare_proposal(
                    who, u.proposal, origin="po_lifecycle",
                    citations=[c.handle for c in u.citations])
            except UserFacing as exc:
                out.append(PreparedUpdateResult(key=key, error=str(exc.message)[:300]))
                continue
            out.append(PreparedUpdateResult(key=key, prepared_id=pid))
        return PrepareUpdatesResponse(results=out)
