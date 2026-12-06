"""Finance & Dual-Currency Numbers Audit routes (``GET /api/finance/currency-audit``).

Serves monthly and YTD sales revenue totals strictly through the authenticated reader's
guarded Postgres door (``biz_page`` via ``scoped_read(..., person=True)``) in the
required display order:

1. ``usd_amount`` (exact USD revenue)
2. ``cad_amount`` (exact CAD revenue)
3. ``functional_cad`` (exact CAD + USD * real Sage/ERP invoice exchange rate)

Never queries raw ``biz`` schemas, never mixes ``pilot`` records, and never invents an FX
rate for rows lacking one.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from fastapi import Depends, FastAPI, Query
from pydantic import BaseModel, ConfigDict, Field

from operating.currency_audit import (
    CurrencyAuditBucket,
    CurrencyAuditReport,
    DISPLAY_ORDER,
    load_currency_audit_from_pg,
    resolve_audit_window,
    validate_guarded_schema,
)
from . import models as m
from .auth import Reader
from .errors import UserFacing

AUDIT_READ_SECONDS = 15.0


class _FinanceModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CurrencyAuditBucketModel(_FinanceModel):
    """Exact USD, CAD, and Functional CAD totals for one period."""

    period: str
    usd_amount: float = 0.0
    cad_amount: float = 0.0
    functional_cad: float = 0.0
    exchange_rate_applied: Optional[float] = None
    rate_source: str = "not_applicable"
    missing_rate_count: int = 0
    missing_rate_usd: float = 0.0
    invoice_count: int = 0
    line_count: int = 0
    hidden_line_count: int = 0
    other_currency_totals: dict[str, float] = Field(default_factory=dict)
    margin_usd: float = 0.0
    margin_cad: float = 0.0
    margin_functional_cad: float = 0.0
    margin_missing_rate_usd: float = 0.0
    margin_unknown_cost_cad: float = 0.0
    margin_unknown_cost_usd: float = 0.0


class CurrencyAuditResponse(_FinanceModel):
    """Response for ``GET /api/finance/currency-audit``."""

    year: int
    since: str
    until: str
    as_of: str
    display_order: list[str] = Field(default_factory=lambda: list(DISPLAY_ORDER))
    pilot_excluded: bool = True
    ytd: CurrencyAuditBucketModel
    months: list[CurrencyAuditBucketModel] = Field(default_factory=list)


def _mock_currency_audit(year: int, since: str, until: str) -> CurrencyAuditReport:
    """Deterministic fixture report for MockBackend / OpenAPI schema tests (synthetic figures)."""
    m1 = CurrencyAuditBucket(
        period=f"{year:04d}-01",
        usd_amount=100_000.0,
        cad_amount=150_000.0,
        functional_cad=275_000.0,
        exchange_rate_applied=1.25,
        rate_source="sage_invoice_exchange_rate",
        missing_rate_count=0,
        missing_rate_usd=0.0,
        invoice_count=24,
        line_count=90,
        hidden_line_count=0,
    )
    m2 = CurrencyAuditBucket(
        period=f"{year:04d}-02",
        usd_amount=80_000.0,
        cad_amount=120_000.0,
        functional_cad=220_000.0,
        exchange_rate_applied=1.25,
        rate_source="sage_invoice_exchange_rate",
        missing_rate_count=0,
        missing_rate_usd=0.0,
        invoice_count=19,
        line_count=72,
        hidden_line_count=0,
    )
    ytd = CurrencyAuditBucket(
        period="ytd",
        usd_amount=180_000.0,
        cad_amount=270_000.0,
        functional_cad=495_000.0,
        exchange_rate_applied=1.25,
        rate_source="sage_invoice_exchange_rate",
        missing_rate_count=0,
        missing_rate_usd=0.0,
        invoice_count=43,
        line_count=162,
        hidden_line_count=0,
    )
    return CurrencyAuditReport(
        year=year,
        since=since,
        until=until,
        as_of=datetime.now(timezone.utc).isoformat(),
        display_order=DISPLAY_ORDER,
        ytd=ytd,
        months=[m1, m2],
        pilot_excluded=True,
    )


def _load_currency_audit_for_reader(
    backend: Any,
    who: Reader,
    *,
    year: Optional[int] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    customer_handle: str = "",
) -> CurrencyAuditReport:
    resolved_year, since_iso, until_iso = resolve_audit_window(
        year=year, since=since, until=until
    )

    custom = getattr(backend, "currency_audit_report", None)
    if callable(custom):
        return custom(
            who,
            year=resolved_year,
            since=since_iso,
            until=until_iso,
            customer_handle=customer_handle,
        )

    doors = getattr(backend, "doors", None)
    if doors is not None:
        held = doors.get(who) or doors.decide_now(who)
        if held is None:
            raise UserFacing(
                "not_ready",
                "Your finance audit access is updating; try again in a moment.",
                503,
            )
        door_obj, dsn, comms = held
        from operating.ontology_tools_sql import Door, ToolError, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import sql_views

        guarded = validate_guarded_schema(sql_views.page_schema())

        def _work(pg: Any) -> CurrencyAuditReport:
            return load_currency_audit_from_pg(
                pg,
                guarded_schema=guarded,
                year=resolved_year,
                since=since_iso,
                until=until_iso,
                customer_handle=customer_handle,
            )

        try:
            with pool_for(dsn).connection() as pg:
                return scoped_read(
                    pg,
                    Door(door_obj.grant),
                    _work,
                    AUDIT_READ_SECONDS,
                    person=True,
                    extra=comms if isinstance(comms, Mapping) else None,
                )
        except ToolError as exc:
            status = 503 if exc.code in ("not_ready", "busy", "timeout") else 500
            raise UserFacing(
                "finance_audit_unavailable",
                "The currency audit could not be read right now; try again in a moment.",
                status,
            ) from None

    if type(backend).__name__ == "MockBackend" or getattr(backend, "is_mock", False):
        return _mock_currency_audit(resolved_year, since_iso, until_iso)

    raise UserFacing(
        "not_ready",
        "The currency audit requires an active guarded database connection.",
        503,
    )


def install(app: FastAPI, backend: Any, reader: Callable[..., Reader]) -> None:
    """Register finance audit routes on ``app``."""

    @app.get(
        "/api/finance/currency-audit",
        response_model=CurrencyAuditResponse,
        tags=["finance"],
        responses={
            401: {"model": m.ErrorResponse},
            422: {"model": m.ErrorResponse},
            503: {"model": m.ErrorResponse},
        },
    )
    def finance_currency_audit(
        year: Optional[int] = Query(None, ge=2000, le=2100),
        since: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        until: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        customer_handle: str = Query("", max_length=160),
        who: Reader = Depends(reader),
    ) -> CurrencyAuditResponse:
        """Monthly and YTD sales revenue totals in USD, CAD, and Sage Functional CAD
        (strictly non-pilot, door-guarded, stating the exact weighted FX rate applied)."""
        try:
            report = _load_currency_audit_for_reader(
                backend,
                who,
                year=year,
                since=since,
                until=until,
                customer_handle=customer_handle,
            )
        except ValueError as exc:
            raise UserFacing("invalid_request", f"Invalid audit window: {exc}", 422) from None
        return CurrencyAuditResponse(**report.to_dict())
