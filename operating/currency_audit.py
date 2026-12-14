"""Dual-currency and functional-currency financial audit utilities.

Every commercial quote, unit cost, and margin figure carries both CAD and USD
amounts computed with exact ``Decimal`` arithmetic, explicit ERP functional
currency attribution (Business Central vs Sage vs FileMaker/Portal), and an
attributed FX rate (rate, source, and effective date).

Fail-closed rules:
* Never guess or silently default an exchange rate. When an FX rate is absent or
  unattributed, the missing currency is left ``None`` and surfaced via typed
  audit flags (``missing_fx_rate``, ``unattributed_fx_rate``).
* Never subtract CAD cost from USD revenue without an attributed FX rate. Cross-
  currency margin audits refuse cleanly with ``refused=True`` and an explicit
  ``refusal_reason``.
* Margin % follows the house convention (margin on price: ``(price - cost) / price * 100``).

Evidence label: ``isolated-fixture`` (``operating/tests/test_purchasing_loop_and_currency.py``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any, Mapping, Optional, Union

from operating import fx_rate as _fx
from operating.pg import row_reads

CENT = Decimal("0.01")
UNIT_PRECISION = Decimal("0.0001")
PCT_PRECISION = Decimal("0.01")
DEFAULT_THIN_MARGIN_FLOOR_PCT = Decimal("20.00")

_ISO_CODE_RE = re.compile(r"^[A-Z]{3}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Canonical ERP identifiers -> default functional currency and display label.
ERP_SYSTEM_DEFAULTS: dict[str, tuple[str, str]] = {
    "bc": ("CAD", "BC"),
    "business_central": ("CAD", "BC"),
    "bc_manufacturing": ("CAD", "BC"),
    "bc_distribution": ("CAD", "BC"),
    "sage": ("CAD", "Sage"),
    "sage300": ("CAD", "Sage"),
    "sage_300": ("CAD", "Sage"),
    "filemaker": ("CAD", "FileMaker"),
    "fm": ("CAD", "FileMaker"),
    "portal": ("CAD", "Portal"),
}

_ERP_CANON_MAP: dict[str, str] = {
    "bc": "bc",
    "business_central": "bc",
    "bc_manufacturing": "bc",
    "bc_distribution": "bc",
    "sage": "sage",
    "sage300": "sage",
    "sage_300": "sage",
    "filemaker": "filemaker",
    "fm": "filemaker",
    "portal": "portal",
}


def to_decimal(value: Any, *, field_name: str = "amount") -> Decimal:
    """Convert numeric input to an exact ``Decimal`` without binary float drift."""
    if isinstance(value, Decimal):
        if value.is_nan() or value.is_infinite():
            raise ValueError(f"{field_name} must be finite")
        return value
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name} is required and must be numeric")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        # String round-trip avoids IEEE-754 representation artifacts like 1.4325000000000001.
        text = repr(value)
        dec = Decimal(text)
        if dec.is_nan() or dec.is_infinite():
            raise ValueError(f"{field_name} must be finite")
        return dec
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned:
            raise ValueError(f"{field_name} cannot be blank")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} is not a valid decimal: {value!r}") from exc
        if dec.is_nan() or dec.is_infinite():
            raise ValueError(f"{field_name} must be finite")
        return dec
    raise ValueError(f"{field_name} has unsupported type: {type(value).__name__}")


def _opt_decimal(value: Any, *, field_name: str) -> Optional[Decimal]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return to_decimal(value, field_name=field_name)


def normalize_currency(code: Any, *, field_name: str = "currency") -> str:
    """Validate and uppercase a 3-letter ISO-4217 currency code."""
    if not isinstance(code, str) or not code.strip():
        raise ValueError(f"{field_name} must be a 3-letter ISO currency code")
    norm = code.strip().upper()
    if not _ISO_CODE_RE.fullmatch(norm):
        raise ValueError(f"{field_name} must be a 3-letter ISO currency code, got {code!r}")
    return norm


def normalize_iso_date(raw: Any) -> Optional[str]:
    """Return canonical ``YYYY-MM-DD`` string when valid, else ``None``."""
    if raw is None:
        return None
    if isinstance(raw, date):
        return raw.isoformat()
    text = str(raw).strip()
    if not text:
        return None
    if not _ISO_DATE_RE.fullmatch(text):
        return None
    try:
        date.fromisoformat(text)
    except ValueError:
        return None
    return text


def resolve_erp_functional_currency(
    erp_system: str,
    functional_currency: Optional[str] = None,
) -> tuple[str, str, str]:
    """Return ``(canonical_erp, functional_currency, display_label)``."""
    key = str(erp_system or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key not in ERP_SYSTEM_DEFAULTS:
        raise ValueError(f"Unsupported erp_system: {erp_system!r}")
    default_func, label = ERP_SYSTEM_DEFAULTS[key]
    canon_erp = _ERP_CANON_MAP[key]
    resolved_func = (
        normalize_currency(functional_currency, field_name="functional_currency")
        if functional_currency
        else default_func
    )
    return canon_erp, resolved_func, label


def quantize_money(value: Decimal, decimals: int = 2) -> Decimal:
    """Round ``value`` to ``decimals`` places using standard commercial ``ROUND_HALF_UP``."""
    if decimals < 0 or decimals > 6:
        raise ValueError(f"decimals must be between 0 and 6, got {decimals}")
    step = Decimal(1) if decimals == 0 else Decimal(f"1e-{decimals}")
    return value.quantize(step, rounding=ROUND_HALF_UP)


def _format_rate(rate: Decimal) -> str:
    """Format FX rate cleanly (at least 4 decimals, preserving extra significant digits)."""
    q4 = rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if q4 == rate:
        return f"{q4:.4f}"
    text = format(rate.normalize(), "f")
    if "." not in text:
        return f"{text}.0000"
    whole, frac = text.split(".", 1)
    if len(frac) < 4:
        frac = frac.ljust(4, "0")
    return f"{whole}.{frac}"


@dataclass(frozen=True)
class DualAmount:
    """An audited monetary amount with both CAD and USD values and ERP attribution.

    ``fx_rate`` is expressed as **CAD per 1 USD** (for example ``Decimal("1.4325")``
    means ``1 USD = 1.4325 CAD``). When ``fx_rate`` is missing or non-positive, the
    counterpart currency remains ``None`` and ``flags`` records ``missing_fx_rate``.
    """

    amount: Decimal
    currency: str
    functional_currency: str
    erp_system: str
    erp_label: str
    fx_rate: Optional[Decimal]
    fx_source: Optional[str]
    fx_date: Optional[str]
    cad: Optional[Decimal]
    usd: Optional[Decimal]
    cad_exact: Optional[Decimal]
    usd_exact: Optional[Decimal]
    fx_attributed: bool
    flags: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_input(
        cls,
        amount: Union[Decimal, int, float, str],
        currency: str,
        *,
        erp_system: str = "bc",
        functional_currency: Optional[str] = None,
        fx_rate: Optional[Union[Decimal, int, float, str]] = None,
        fx_source: Optional[str] = None,
        fx_date: Optional[Union[str, date]] = None,
        decimals: int = 2,
    ) -> "DualAmount":
        dec_amount = to_decimal(amount, field_name="amount")
        curr = normalize_currency(currency, field_name="currency")
        canon_erp, func_curr, erp_label = resolve_erp_functional_currency(
            erp_system, functional_currency
        )
        rate = _opt_decimal(fx_rate, field_name="fx_rate")
        source_clean = str(fx_source).strip() if fx_source and str(fx_source).strip() else None
        date_clean = normalize_iso_date(fx_date)

        # the one meaning of a stated rate (operating.fx_rate: usable, attributed or missing)
        stated = _fx.read(rate, source_clean, date_clean)
        flags: list[str] = list(stated.flags)
        rate = stated.rate
        valid_rate = rate is not None
        fx_attributed = stated.attributed
        if curr != func_curr:
            flags.append("currency_differs_from_functional")

        cad_exact: Optional[Decimal] = None
        usd_exact: Optional[Decimal] = None
        if curr == "CAD":
            cad_exact = dec_amount
            if valid_rate and rate is not None:
                usd_exact = dec_amount / rate
        elif curr == "USD":
            usd_exact = dec_amount
            if valid_rate and rate is not None:
                cad_exact = dec_amount * rate
        else:
            flags.append("unsupported_currency_pair")

        cad_q = quantize_money(cad_exact, decimals) if cad_exact is not None else None
        usd_q = quantize_money(usd_exact, decimals) if usd_exact is not None else None

        return cls(
            amount=dec_amount,
            currency=curr,
            functional_currency=func_curr,
            erp_system=canon_erp,
            erp_label=erp_label,
            fx_rate=rate,
            fx_source=source_clean,
            fx_date=date_clean,
            cad=cad_q,
            usd=usd_q,
            cad_exact=cad_exact,
            usd_exact=usd_exact,
            fx_attributed=fx_attributed,
            flags=tuple(flags),
        )

    @property
    def functional_amount(self) -> Optional[Decimal]:
        if self.functional_currency == "CAD":
            return self.cad
        if self.functional_currency == "USD":
            return self.usd
        if self.currency == self.functional_currency:
            return quantize_money(self.amount)
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "amount": str(self.amount),
            "currency": self.currency,
            "erp_system": self.erp_system,
            "erp_label": self.erp_label,
            "functional_currency": self.functional_currency,
            "cad": f"{self.cad:.2f}" if self.cad is not None else None,
            "usd": f"{self.usd:.2f}" if self.usd is not None else None,
            "fx_rate": _format_rate(self.fx_rate) if self.fx_rate is not None else None,
            "fx_source": self.fx_source,
            "fx_date": self.fx_date,
            "fx_attributed": self.fx_attributed,
            "flags": list(self.flags),
            "formatted": format_dual_money(self),
        }


def format_currency_audit_badge(
    erp_system: str,
    functional_currency: Optional[str] = None,
    document_currency: Optional[str] = None,
) -> str:
    """Render an explicit ERP functional currency label (e.g. ``BC functional: CAD | Doc: USD``)."""
    _canon, func_curr, label = resolve_erp_functional_currency(erp_system, functional_currency)
    base = f"{label} functional: {func_curr}"
    if document_currency:
        doc_curr = normalize_currency(document_currency, field_name="document_currency")
        return f"{base} | Doc: {doc_curr}"
    return base


def format_dual_money(
    value: Union[DualAmount, Decimal, int, float, str],
    currency: Optional[str] = None,
    *,
    erp_system: str = "bc",
    functional_currency: Optional[str] = None,
    fx_rate: Optional[Union[Decimal, int, float, str]] = None,
    fx_source: Optional[str] = None,
    fx_date: Optional[Union[str, date]] = None,
    primary_currency: str = "USD",
    decimals: int = 2,
    show_erp: bool = False,
) -> str:
    """Render a side-by-side dual-currency money string with FX attribution.

    Example::

        "USD 98.45 (CAD 141.03 @ 1.4325 BC FX 2026-12-01)"
    """
    if isinstance(value, DualAmount):
        dual = value
    else:
        if not currency:
            raise ValueError("currency is required when value is not a DualAmount")
        dual = DualAmount.from_input(
            value,
            currency,
            erp_system=erp_system,
            functional_currency=functional_currency,
            fx_rate=fx_rate,
            fx_source=fx_source,
            fx_date=fx_date,
            decimals=decimals,
        )

    primary = normalize_currency(primary_currency, field_name="primary_currency")
    fmt_spec = f",.{decimals}f"

    usd_val = quantize_money(dual.usd_exact, decimals) if dual.usd_exact is not None else None
    cad_val = quantize_money(dual.cad_exact, decimals) if dual.cad_exact is not None else None

    if primary == "USD":
        first_code, first_val = "USD", usd_val
        second_code, second_val = "CAD", cad_val
    elif primary == "CAD":
        first_code, first_val = "CAD", cad_val
        second_code, second_val = "USD", usd_val
    else:
        first_code, first_val = dual.currency, quantize_money(dual.amount, decimals)
        second_code, second_val = ("CAD", cad_val) if dual.currency != "CAD" else ("USD", usd_val)

    if first_val is None:
        # Primary currency unavailable (e.g. CAD input with no FX rate).
        avail_val = quantize_money(dual.amount, decimals)
        rendered = f"{dual.currency} {avail_val:{fmt_spec}} ({first_code} unavailable - missing FX)"
    elif second_val is None:
        rendered = f"{first_code} {first_val:{fmt_spec}} ({second_code} unavailable - missing FX)"
    else:
        rate_part = _format_rate(dual.fx_rate) if dual.fx_rate is not None else "unattributed"
        meta_parts = [rate_part]
        if dual.fx_source:
            meta_parts.append(dual.fx_source)
        if dual.fx_date:
            meta_parts.append(dual.fx_date)
        if not dual.fx_attributed:
            meta_parts.append("UNATTRIBUTED FX")
        meta_str = " ".join(meta_parts)
        rendered = f"{first_code} {first_val:{fmt_spec}} ({second_code} {second_val:{fmt_spec}} @ {meta_str})"

    if show_erp:
        rendered = f"{rendered} [{dual.erp_label} functional: {dual.functional_currency}]"
    return rendered


@dataclass(frozen=True)
class QuoteMarginAudit:
    """Complete dual-currency margin audit for a quote or pricing line."""

    unit_cost: DualAmount
    packaging_cost: DualAmount
    overhead_cost: DualAmount
    total_cost: DualAmount
    proposed_price: DualAmount
    cost_cad: Optional[Decimal]
    cost_usd: Optional[Decimal]
    price_cad: Optional[Decimal]
    price_usd: Optional[Decimal]
    gross_profit_unit_cad: Optional[Decimal]
    gross_profit_unit_usd: Optional[Decimal]
    gross_profit_case_cad: Optional[Decimal]
    gross_profit_case_usd: Optional[Decimal]
    gross_profit_pallet_cad: Optional[Decimal]
    gross_profit_pallet_usd: Optional[Decimal]
    gross_margin_pct: Optional[Decimal]
    units_per_case: Decimal
    cases_per_pallet: Decimal
    fx_rate: Optional[Decimal]
    fx_source: Optional[str]
    fx_date: Optional[str]
    fx_attributed: bool
    erp_functional_summary: dict[str, str]
    flags: tuple[str, ...]
    refused: bool
    refusal_reason: Optional[str]
    formatted: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "refused": self.refused,
            "refusal_reason": self.refusal_reason,
            "cost_cad": f"{self.cost_cad:.2f}" if self.cost_cad is not None else None,
            "cost_usd": f"{self.cost_usd:.2f}" if self.cost_usd is not None else None,
            "price_cad": f"{self.price_cad:.2f}" if self.price_cad is not None else None,
            "price_usd": f"{self.price_usd:.2f}" if self.price_usd is not None else None,
            "gross_profit_unit_cad": (
                f"{self.gross_profit_unit_cad:.2f}" if self.gross_profit_unit_cad is not None else None
            ),
            "gross_profit_unit_usd": (
                f"{self.gross_profit_unit_usd:.2f}" if self.gross_profit_unit_usd is not None else None
            ),
            "gross_profit_case_cad": (
                f"{self.gross_profit_case_cad:.2f}" if self.gross_profit_case_cad is not None else None
            ),
            "gross_profit_case_usd": (
                f"{self.gross_profit_case_usd:.2f}" if self.gross_profit_case_usd is not None else None
            ),
            "gross_profit_pallet_cad": (
                f"{self.gross_profit_pallet_cad:.2f}" if self.gross_profit_pallet_cad is not None else None
            ),
            "gross_profit_pallet_usd": (
                f"{self.gross_profit_pallet_usd:.2f}" if self.gross_profit_pallet_usd is not None else None
            ),
            "gross_margin_pct": (
                f"{self.gross_margin_pct:.2f}" if self.gross_margin_pct is not None else None
            ),
            "units_per_case": str(self.units_per_case),
            "cases_per_pallet": str(self.cases_per_pallet),
            "fx_rate": _format_rate(self.fx_rate) if self.fx_rate is not None else None,
            "fx_source": self.fx_source,
            "fx_date": self.fx_date,
            "fx_attributed": self.fx_attributed,
            "erp_functional_summary": dict(self.erp_functional_summary),
            "flags": list(self.flags),
            "formatted": dict(self.formatted),
            "components": {
                "unit_cost": self.unit_cost.to_dict(),
                "packaging_cost": self.packaging_cost.to_dict(),
                "overhead_cost": self.overhead_cost.to_dict(),
                "total_cost": self.total_cost.to_dict(),
                "proposed_price": self.proposed_price.to_dict(),
            },
        }


def _coerce_dual(
    raw: Union[DualAmount, Decimal, int, float, str],
    *,
    currency: str,
    erp_system: str,
    functional_currency: Optional[str],
    fx_rate: Optional[Union[Decimal, int, float, str]],
    fx_source: Optional[str],
    fx_date: Optional[Union[str, date]],
) -> DualAmount:
    if isinstance(raw, DualAmount):
        return raw
    return DualAmount.from_input(
        raw,
        currency,
        erp_system=erp_system,
        functional_currency=functional_currency,
        fx_rate=fx_rate,
        fx_source=fx_source,
        fx_date=fx_date,
    )


def audit_quote_margin(
    *,
    unit_cost: Union[DualAmount, Decimal, int, float, str],
    proposed_price: Union[DualAmount, Decimal, int, float, str],
    packaging_cost: Union[DualAmount, Decimal, int, float, str] = Decimal("0"),
    overhead_cost: Union[DualAmount, Decimal, int, float, str] = Decimal("0"),
    unit_cost_currency: str = "CAD",
    unit_cost_erp: str = "bc",
    unit_cost_functional_currency: Optional[str] = None,
    packaging_cost_currency: Optional[str] = None,
    packaging_cost_erp: Optional[str] = None,
    packaging_cost_functional_currency: Optional[str] = None,
    overhead_cost_currency: Optional[str] = None,
    overhead_cost_erp: Optional[str] = None,
    proposed_price_currency: str = "USD",
    proposed_price_erp: str = "bc",
    proposed_price_functional_currency: Optional[str] = None,
    fx_rate: Optional[Union[Decimal, int, float, str]] = None,
    fx_source: Optional[str] = None,
    fx_date: Optional[Union[str, date]] = None,
    units_per_case: Union[int, Decimal, str] = 1,
    cases_per_pallet: Union[int, Decimal, str] = 1,
    thin_margin_floor_pct: Union[Decimal, int, float, str] = DEFAULT_THIN_MARGIN_FLOOR_PCT,
    require_attributed_fx: bool = False,
) -> QuoteMarginAudit:
    """Audit quote unit economics in both CAD and USD with exact ``Decimal`` math.

    Flags:
    * ``missing_fx_rate``: FX rate absent or non-positive.
    * ``unattributed_fx_rate``: FX rate supplied without ``fx_source`` and ISO ``fx_date``.
    * ``zero_or_negative_price``: proposed price <= 0.
    * ``negative_margin``: gross margin % < 0.
    * ``thin_margin``: 0 <= gross margin % < ``thin_margin_floor_pct``.
    * ``cross_erp_currency_audit``: inputs come from different ERPs (e.g. BC + Sage)
      or differing functional currencies.
    """
    upc = to_decimal(units_per_case, field_name="units_per_case")
    cpp = to_decimal(cases_per_pallet, field_name="cases_per_pallet")
    floor_pct = to_decimal(thin_margin_floor_pct, field_name="thin_margin_floor_pct")
    if upc <= 0:
        raise ValueError("units_per_case must be positive")
    if cpp <= 0:
        raise ValueError("cases_per_pallet must be positive")

    # Inherit FX from DualAmount inputs if not explicitly supplied at top level.
    eff_rate = fx_rate
    eff_source = fx_source
    eff_date = fx_date
    for candidate in (unit_cost, packaging_cost, overhead_cost, proposed_price):
        if isinstance(candidate, DualAmount):
            if eff_rate is None and candidate.fx_rate is not None:
                eff_rate = candidate.fx_rate
            if eff_source is None and candidate.fx_source is not None:
                eff_source = candidate.fx_source
            if eff_date is None and candidate.fx_date is not None:
                eff_date = candidate.fx_date

    u_dual = _coerce_dual(
        unit_cost,
        currency=unit_cost_currency,
        erp_system=unit_cost_erp,
        functional_currency=unit_cost_functional_currency,
        fx_rate=eff_rate,
        fx_source=eff_source,
        fx_date=eff_date,
    )
    p_dual = _coerce_dual(
        packaging_cost,
        currency=packaging_cost_currency or u_dual.currency,
        erp_system=packaging_cost_erp or u_dual.erp_system,
        functional_currency=packaging_cost_functional_currency or u_dual.functional_currency,
        fx_rate=eff_rate,
        fx_source=eff_source,
        fx_date=eff_date,
    )
    o_dual = _coerce_dual(
        overhead_cost,
        currency=overhead_cost_currency or u_dual.currency,
        erp_system=overhead_cost_erp or u_dual.erp_system,
        functional_currency=u_dual.functional_currency,
        fx_rate=eff_rate,
        fx_source=eff_source,
        fx_date=eff_date,
    )
    price_dual = _coerce_dual(
        proposed_price,
        currency=proposed_price_currency,
        erp_system=proposed_price_erp,
        functional_currency=proposed_price_functional_currency,
        fx_rate=eff_rate,
        fx_source=eff_source,
        fx_date=eff_date,
    )

    flags: list[str] = []

    def _add_flag(code: str) -> None:
        if code not in flags:
            flags.append(code)

    for comp in (u_dual, p_dual, o_dual, price_dual):
        for f in comp.flags:
            if f in ("missing_fx_rate", "invalid_fx_rate", "missing_fx_source",
                     "missing_fx_date", "unattributed_fx_rate", "unsupported_currency_pair"):
                _add_flag(f)

    erps_seen = {u_dual.erp_system, p_dual.erp_system, o_dual.erp_system, price_dual.erp_system}
    funcs_seen = {
        u_dual.functional_currency,
        p_dual.functional_currency,
        o_dual.functional_currency,
        price_dual.functional_currency,
    }
    if len(erps_seen) > 1 or len(funcs_seen) > 1:
        _add_flag("cross_erp_currency_audit")

    erp_summary = {
        "unit_cost": format_currency_audit_badge(
            u_dual.erp_system, u_dual.functional_currency, u_dual.currency
        ),
        "packaging_cost": format_currency_audit_badge(
            p_dual.erp_system, p_dual.functional_currency, p_dual.currency
        ),
        "proposed_price": format_currency_audit_badge(
            price_dual.erp_system, price_dual.functional_currency, price_dual.currency
        ),
    }

    dec_rate = u_dual.fx_rate or price_dual.fx_rate
    clean_source = u_dual.fx_source or price_dual.fx_source
    clean_date = u_dual.fx_date or price_dual.fx_date
    fx_attributed = _fx.read(dec_rate, clean_source, clean_date).attributed

    # Compute exact CAD and USD totals where available.
    cad_parts = (u_dual.cad_exact, p_dual.cad_exact, o_dual.cad_exact)
    usd_parts = (u_dual.usd_exact, p_dual.usd_exact, o_dual.usd_exact)
    cost_cad_exact = sum(cad_parts, Decimal("0")) if all(x is not None for x in cad_parts) else None
    cost_usd_exact = sum(usd_parts, Decimal("0")) if all(x is not None for x in usd_parts) else None

    if cost_cad_exact is not None:
        total_cost_dual = DualAmount.from_input(
            cost_cad_exact,
            "CAD",
            erp_system=u_dual.erp_system,
            functional_currency=u_dual.functional_currency,
            fx_rate=dec_rate,
            fx_source=clean_source,
            fx_date=clean_date,
        )
    elif cost_usd_exact is not None:
        total_cost_dual = DualAmount.from_input(
            cost_usd_exact,
            "USD",
            erp_system=u_dual.erp_system,
            functional_currency=u_dual.functional_currency,
            fx_rate=dec_rate,
            fx_source=clean_source,
            fx_date=clean_date,
        )
    else:
        total_cost_dual = DualAmount.from_input(
            Decimal("0"),
            u_dual.currency,
            erp_system=u_dual.erp_system,
            functional_currency=u_dual.functional_currency,
            fx_rate=dec_rate,
            fx_source=clean_source,
            fx_date=clean_date,
        )

    cost_cad = quantize_money(cost_cad_exact) if cost_cad_exact is not None else None
    cost_usd = quantize_money(cost_usd_exact) if cost_usd_exact is not None else None
    price_cad = quantize_money(price_dual.cad_exact) if price_dual.cad_exact is not None else None
    price_usd = quantize_money(price_dual.usd_exact) if price_dual.usd_exact is not None else None

    currencies_involved = {u_dual.currency, p_dual.currency, o_dual.currency, price_dual.currency}
    cross_currency = len(currencies_involved) > 1

    refused = False
    refusal_reason: Optional[str] = None

    if price_dual.amount <= Decimal("0"):
        _add_flag("zero_or_negative_price")
        refused = True
        refusal_reason = "proposed_price must be greater than zero to compute gross margin"
    elif cross_currency and (dec_rate is None or dec_rate <= 0):
        refused = True
        refusal_reason = (
            "Cannot compute cross-currency margin without an explicit FX rate "
            f"(currencies involved: {', '.join(sorted(currencies_involved))})"
        )
    elif require_attributed_fx and not fx_attributed:
        refused = True
        refusal_reason = "FX rate must include rate, source, and ISO date when require_attributed_fx=True"

    gp_unit_cad: Optional[Decimal] = None
    gp_unit_usd: Optional[Decimal] = None
    gp_case_cad: Optional[Decimal] = None
    gp_case_usd: Optional[Decimal] = None
    gp_pallet_cad: Optional[Decimal] = None
    gp_pallet_usd: Optional[Decimal] = None
    margin_pct: Optional[Decimal] = None

    if not refused:
        if cost_cad_exact is not None and price_dual.cad_exact is not None:
            gp_unit_cad_exact = price_dual.cad_exact - cost_cad_exact
            gp_unit_cad = quantize_money(gp_unit_cad_exact)
            gp_case_cad = quantize_money(gp_unit_cad_exact * upc)
            gp_pallet_cad = quantize_money(gp_unit_cad_exact * upc * cpp)
        if cost_usd_exact is not None and price_dual.usd_exact is not None:
            gp_unit_usd_exact = price_dual.usd_exact - cost_usd_exact
            gp_unit_usd = quantize_money(gp_unit_usd_exact)
            gp_case_usd = quantize_money(gp_unit_usd_exact * upc)
            gp_pallet_usd = quantize_money(gp_unit_usd_exact * upc * cpp)

        # Compute margin % from exact unrounded figures in the quote's currency (or CAD fallback).
        if price_dual.currency == "USD" and cost_usd_exact is not None and price_dual.usd_exact:
            raw_margin = (price_dual.usd_exact - cost_usd_exact) / price_dual.usd_exact * Decimal("100")
            margin_pct = raw_margin.quantize(PCT_PRECISION, rounding=ROUND_HALF_UP)
        elif cost_cad_exact is not None and price_dual.cad_exact:
            raw_margin = (price_dual.cad_exact - cost_cad_exact) / price_dual.cad_exact * Decimal("100")
            margin_pct = raw_margin.quantize(PCT_PRECISION, rounding=ROUND_HALF_UP)

        if margin_pct is not None:
            if margin_pct < Decimal("0"):
                _add_flag("negative_margin")
            elif margin_pct < floor_pct:
                _add_flag("thin_margin")

    formatted: dict[str, str] = {
        "total_cost": format_dual_money(total_cost_dual, show_erp=True),
        "proposed_price": format_dual_money(price_dual, show_erp=True),
    }
    if gp_unit_usd is not None or gp_unit_cad is not None:
        gp_unit_dual = DualAmount.from_input(
            gp_unit_usd if gp_unit_usd is not None else gp_unit_cad,  # type: ignore[arg-type]
            "USD" if gp_unit_usd is not None else "CAD",
            erp_system=price_dual.erp_system,
            functional_currency=price_dual.functional_currency,
            fx_rate=dec_rate,
            fx_source=clean_source,
            fx_date=clean_date,
        )
        formatted["gross_profit_unit"] = format_dual_money(gp_unit_dual)
    if gp_case_usd is not None or gp_case_cad is not None:
        gp_case_dual = DualAmount.from_input(
            gp_case_usd if gp_case_usd is not None else gp_case_cad,  # type: ignore[arg-type]
            "USD" if gp_case_usd is not None else "CAD",
            erp_system=price_dual.erp_system,
            functional_currency=price_dual.functional_currency,
            fx_rate=dec_rate,
            fx_source=clean_source,
            fx_date=clean_date,
        )
        formatted["gross_profit_case"] = format_dual_money(gp_case_dual)
    if gp_pallet_usd is not None or gp_pallet_cad is not None:
        gp_pallet_dual = DualAmount.from_input(
            gp_pallet_usd if gp_pallet_usd is not None else gp_pallet_cad,  # type: ignore[arg-type]
            "USD" if gp_pallet_usd is not None else "CAD",
            erp_system=price_dual.erp_system,
            functional_currency=price_dual.functional_currency,
            fx_rate=dec_rate,
            fx_source=clean_source,
            fx_date=clean_date,
        )
        formatted["gross_profit_pallet"] = format_dual_money(gp_pallet_dual)
    if margin_pct is not None:
        formatted["gross_margin_pct"] = f"{margin_pct:.2f}%"

    return QuoteMarginAudit(
        unit_cost=u_dual,
        packaging_cost=p_dual,
        overhead_cost=o_dual,
        total_cost=total_cost_dual,
        proposed_price=price_dual,
        cost_cad=cost_cad,
        cost_usd=cost_usd,
        price_cad=price_cad,
        price_usd=price_usd,
        gross_profit_unit_cad=gp_unit_cad,
        gross_profit_unit_usd=gp_unit_usd,
        gross_profit_case_cad=gp_case_cad,
        gross_profit_case_usd=gp_case_usd,
        gross_profit_pallet_cad=gp_pallet_cad,
        gross_profit_pallet_usd=gp_pallet_usd,
        gross_margin_pct=margin_pct,
        units_per_case=upc,
        cases_per_pallet=cpp,
        fx_rate=dec_rate,
        fx_source=clean_source,
        fx_date=clean_date,
        fx_attributed=fx_attributed,
        erp_functional_summary=erp_summary,
        flags=tuple(flags),
        refused=refused,
        refusal_reason=refusal_reason,
        formatted=formatted,
    )


# ---------------------------------------------------------------------------
# Sales-invoice monthly & YTD dual-currency audit (USD | CAD | Functional CAD)
# ---------------------------------------------------------------------------

from collections import defaultdict as _defaultdict
from datetime import datetime as _datetime, timezone as _timezone
from typing import Iterable as _Iterable, Sequence as _Sequence
from zoneinfo import ZoneInfo as _ZoneInfo

EASTERN = _ZoneInfo("America/New_York")
DISPLAY_ORDER: tuple[str, str, str] = ("USD", "CAD", "FUNCTIONAL_CAD")
_SCHEMA_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_RATE_QUANT = Decimal("0.0001")


def _audit_to_decimal(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    if isinstance(val, Decimal):
        return val
    try:
        return Decimal(str(val))
    except Exception:  # noqa: BLE001
        return None


def _round_money(val: Decimal) -> float:
    return float(val.quantize(CENT, rounding=ROUND_HALF_UP))


def _round_rate(val: Decimal) -> float:
    return float(val.quantize(_RATE_QUANT, rounding=ROUND_HALF_UP))


def validate_guarded_schema(schema: str) -> str:
    """Validate that a guarded schema name is a safe identifier ending in ``_sql`` or ``_page``."""
    s = str(schema or "").strip()
    if not _SCHEMA_RE.match(s) or not (s.endswith("_sql") or s.endswith("_page")):
        raise ValueError(f"invalid_guarded_schema:{s!r}")
    return s


@dataclass
class CurrencyAuditBucket:
    """Exact USD, CAD, and Sage Functional CAD totals for one period (month or YTD)."""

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
    other_currency_totals: dict[str, float] = field(default_factory=dict)
    # gross margin (the gross_margin measure's own rows) per currency and in the home
    # currency, USD margin at its own invoice's stated rate like the revenue above
    margin_usd: float = 0.0
    margin_cad: float = 0.0
    margin_functional_cad: float = 0.0
    margin_missing_rate_usd: float = 0.0
    # revenue on lines that state no cost (a cost of 0 or none), in its own currency: left
    # out of the margin above, never read as 100% margin (the revenue_without_cost measure)
    margin_unknown_cost_cad: float = 0.0
    margin_unknown_cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "usd_amount": self.usd_amount,
            "cad_amount": self.cad_amount,
            "functional_cad": self.functional_cad,
            "exchange_rate_applied": self.exchange_rate_applied,
            "rate_source": self.rate_source,
            "missing_rate_count": self.missing_rate_count,
            "missing_rate_usd": self.missing_rate_usd,
            "invoice_count": self.invoice_count,
            "line_count": self.line_count,
            "hidden_line_count": self.hidden_line_count,
            "other_currency_totals": dict(self.other_currency_totals),
            "margin_usd": self.margin_usd,
            "margin_cad": self.margin_cad,
            "margin_functional_cad": self.margin_functional_cad,
            "margin_missing_rate_usd": self.margin_missing_rate_usd,
            "margin_unknown_cost_cad": self.margin_unknown_cost_cad,
            "margin_unknown_cost_usd": self.margin_unknown_cost_usd,
        }


@dataclass
class CurrencyAuditReport:
    """Monthly and YTD dual-currency audit report in USD | CAD | Functional CAD display order."""

    year: int
    since: str
    until: str
    as_of: str
    display_order: tuple[str, str, str] = DISPLAY_ORDER
    ytd: CurrencyAuditBucket = field(default_factory=lambda: CurrencyAuditBucket(period="ytd"))
    months: list[CurrencyAuditBucket] = field(default_factory=list)
    pilot_excluded: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "year": self.year,
            "since": self.since,
            "until": self.until,
            "as_of": self.as_of,
            "display_order": list(self.display_order),
            "pilot_excluded": self.pilot_excluded,
            "ytd": self.ytd.to_dict(),
            "months": [m.to_dict() for m in self.months],
        }


def _new_audit_acc() -> dict[str, Any]:
    return {
        "usd": Decimal("0"),
        "cad": Decimal("0"),
        "usd_with_rate": Decimal("0"),
        "usd_converted_cad": Decimal("0"),
        "missing_rate_count": 0,
        "missing_rate_usd": Decimal("0"),
        "invoices": set(),
        "line_count": 0,
        "hidden_line_count": 0,
        "rate_sources": set(),
        "other": _defaultdict(lambda: Decimal("0")),
        "margin_usd": Decimal("0"),
        "margin_cad": Decimal("0"),
        "margin_usd_converted_cad": Decimal("0"),
        "margin_missing_rate_usd": Decimal("0"),
        "margin_unknown_cost_cad": Decimal("0"),
        "margin_unknown_cost_usd": Decimal("0"),
    }


def _finalize_audit_acc(period: str, acc: Mapping[str, Any]) -> CurrencyAuditBucket:
    usd = acc["usd"]
    cad = acc["cad"]
    usd_with_rate = acc["usd_with_rate"]
    usd_converted = acc["usd_converted_cad"]
    functional_cad = cad + usd_converted
    has_converted = usd_with_rate > 0
    has_any_usd = usd != 0 or acc["missing_rate_count"] > 0
    weighted_rate: Optional[float] = (
        _round_rate(usd_converted / usd_with_rate) if has_converted else None
    )
    rate_source = _fx.source_label(acc["rate_sources"], has_converted, has_any_usd)
    other = {
        cur: _round_money(amt)
        for cur, amt in sorted(acc["other"].items())
        if amt != 0
    }
    return CurrencyAuditBucket(
        period=period,
        usd_amount=_round_money(usd),
        cad_amount=_round_money(cad),
        functional_cad=_round_money(functional_cad),
        exchange_rate_applied=weighted_rate,
        rate_source=rate_source,
        missing_rate_count=int(acc["missing_rate_count"]),
        missing_rate_usd=_round_money(acc["missing_rate_usd"]),
        invoice_count=len(acc["invoices"]),
        line_count=int(acc["line_count"]),
        hidden_line_count=int(acc["hidden_line_count"]),
        other_currency_totals=other,
        margin_usd=_round_money(acc["margin_usd"]),
        margin_cad=_round_money(acc["margin_cad"]),
        margin_functional_cad=_round_money(acc["margin_cad"] + acc["margin_usd_converted_cad"]),
        margin_missing_rate_usd=_round_money(acc["margin_missing_rate_usd"]),
        margin_unknown_cost_cad=_round_money(acc["margin_unknown_cost_cad"]),
        margin_unknown_cost_usd=_round_money(acc["margin_unknown_cost_usd"]),
    )


def _audit_month_key(raw_date: Any) -> Optional[str]:
    if raw_date is None:
        return None
    if isinstance(raw_date, _datetime):
        return raw_date.strftime("%Y-%m")
    if isinstance(raw_date, date):
        return raw_date.strftime("%Y-%m")
    s = str(raw_date).strip()
    if len(s) >= 7 and s[4] == "-":
        return s[:7]
    return None


def compute_currency_audit(
    rows: _Iterable[Mapping[str, Any]],
    *,
    year: int,
    since: str,
    until: str,
    as_of: Optional[str] = None,
    exclude_pilot: bool = False,
) -> CurrencyAuditReport:
    """Compute monthly and YTD USD | CAD | Functional CAD totals from invoice-line rows.

    Pilot rows (``pilot=True`` or ``invoice_pilot=True``) are counted like any other
    (``exclude_pilot=False``, the named choice: True leaves them out). USD rows
    lacking a positive invoice exchange rate are never converted with a guessed rate and are
    counted in ``missing_rate_count`` and ``missing_rate_usd``.
    """
    ytd_acc = _new_audit_acc()
    by_month: dict[str, dict[str, Any]] = _defaultdict(_new_audit_acc)

    for row in rows:
        if exclude_pilot and (row.get("pilot") is True or row.get("invoice_pilot") is True):
            continue
        mkey = _audit_month_key(row.get("invoice_date"))
        if not mkey:
            continue
        m_acc = by_month[mkey]
        inv_handle = str(row.get("invoice_handle") or "").strip()
        rev = _audit_to_decimal(row.get("revenue"))
        cur = str(row.get("revenue_currency") or "").strip().upper()
        src = str(row.get("source_systems") or "").strip()
        stated = _fx.read(_audit_to_decimal(row.get("exchange_rate")), src or None,
                        normalize_iso_date(row.get("invoice_date")))
        rate = stated.rate if stated.attributed else None   # an unattributed rate is never applied

        for acc in (ytd_acc, m_acc):
            acc["line_count"] += 1
            if inv_handle:
                acc["invoices"].add(inv_handle)
            if rev is None:
                acc["hidden_line_count"] += 1
                continue
            if cur == "USD":
                acc["usd"] += rev
                if rate is not None:
                    acc["usd_with_rate"] += rev
                    acc["usd_converted_cad"] += rev * rate
                    if src:
                        acc["rate_sources"].add(src)
                else:
                    acc["missing_rate_count"] += 1
                    acc["missing_rate_usd"] += rev
            elif cur == "CAD":
                acc["cad"] += rev
            else:
                acc["other"][cur or "UNKNOWN"] += rev

    months = [_finalize_audit_acc(mk, by_month[mk]) for mk in sorted(by_month.keys())]
    ytd = _finalize_audit_acc("ytd", ytd_acc)
    stamp = as_of or _datetime.now(_timezone.utc).isoformat()
    return CurrencyAuditReport(
        year=year,
        since=since,
        until=until,
        as_of=stamp,
        display_order=DISPLAY_ORDER,
        ytd=ytd,
        months=months,
        pilot_excluded=True,
    )


def resolve_audit_window(
    *,
    year: Optional[int] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    today: Optional[date] = None,
) -> tuple[int, str, str]:
    """Validate and resolve ``(year, since_iso, until_exclusive_iso)`` for an audit query."""
    ref = today or _datetime.now(EASTERN).date()
    if since is not None or until is not None:
        if not since or not _ISO_DATE_RE.match(since):
            raise ValueError("since must be YYYY-MM-DD")
        if not until or not _ISO_DATE_RE.match(until):
            raise ValueError("until must be YYYY-MM-DD")
        d_since = date.fromisoformat(since)
        d_until = date.fromisoformat(until)
        if d_until <= d_since:
            raise ValueError("until must be after since")
        return d_since.year, d_since.isoformat(), d_until.isoformat()
    resolved_year = int(year) if year is not None else ref.year
    if resolved_year < 2000 or resolved_year > 2100:
        raise ValueError("year out of range")
    return resolved_year, f"{resolved_year:04d}-01-01", f"{resolved_year + 1:04d}-01-01"


# the rate's one meaning in SQL (operating.fx_rate): converted rows and the missing count share it
_FX_SQL = {"applied": _fx.applied_sql(), "not_applied": _fx.not_applied_sql(),
           "rate_source": _fx.INVOICE_RATE_SOURCE}

_MONTHLY_AUDIT_SQL = """
SELECT
    to_char(date_trunc('month', l.invoice_date), 'YYYY-MM') AS month_key,
    {rate_source} AS source_systems,
    COUNT(*) AS line_count,
    COUNT(*) FILTER (WHERE l.revenue IS NULL) AS hidden_line_count,
    COUNT(DISTINCT l.invoice_handle) FILTER (WHERE l.document_kind = 'invoice') AS invoice_count,   -- a credit note is no invoice issued
    COALESCE(SUM(l.revenue) FILTER (WHERE UPPER(l.revenue_currency) = 'USD'), 0) AS usd_amount,
    COALESCE(SUM(l.revenue) FILTER (WHERE UPPER(l.revenue_currency) = 'CAD'), 0) AS cad_amount,
    COALESCE(SUM(l.revenue) FILTER (
        WHERE UPPER(l.revenue_currency) = 'USD'
          AND {applied}
    ), 0) AS usd_with_rate,
    COALESCE(SUM(l.revenue * i.exchange_rate) FILTER (
        WHERE UPPER(l.revenue_currency) = 'USD'
          AND {applied}
    ), 0) AS usd_converted_cad,
    COUNT(*) FILTER (
        WHERE UPPER(l.revenue_currency) = 'USD'
          AND l.revenue IS NOT NULL
          AND {not_applied}
    ) AS missing_rate_count,
    COALESCE(SUM(l.revenue) FILTER (
        WHERE UPPER(l.revenue_currency) = 'USD'
          AND {not_applied}
    ), 0) AS missing_rate_usd
FROM {schema}.sales_invoice_lines l
LEFT JOIN {schema}.sales_invoices i
  ON i.handle = l.invoice_handle
WHERE {revenue_where}
  AND l.invoice_date >= %(since)s::date
  AND l.invoice_date < %(until)s::date
  AND (%(customer_handle)s = '' OR l.customer_handle = %(customer_handle)s)
GROUP BY 1, 2
ORDER BY 1 ASC, 2 ASC
"""

# Gross margin per month: the gross_margin measure's own rows (its where, one definition:
# operating.measures.where_sql) read from the lines alone (so the measure's bare column names
# are never ambiguous with the invoice's), the USD margin converted at its own invoice's
# stated rate exactly like the revenue above.
_MARGIN_AUDIT_SQL = """
SELECT
    to_char(date_trunc('month', l.invoice_date), 'YYYY-MM') AS month_key,
    COALESCE(SUM(l.margin) FILTER (WHERE UPPER(l.margin_currency) = 'USD'), 0) AS margin_usd,
    COALESCE(SUM(l.margin) FILTER (WHERE UPPER(l.margin_currency) = 'CAD'), 0) AS margin_cad,
    COALESCE(SUM(l.margin * i.exchange_rate) FILTER (
        WHERE UPPER(l.margin_currency) = 'USD'
          AND {applied}
    ), 0) AS margin_usd_converted_cad,
    COALESCE(SUM(l.margin) FILTER (
        WHERE UPPER(l.margin_currency) = 'USD'
          AND {not_applied}
    ), 0) AS margin_missing_rate_usd
FROM (
    SELECT * FROM {schema}.sales_invoice_lines l
    WHERE {margin_where}
      AND l.invoice_date >= %(since)s::date
      AND l.invoice_date < %(until)s::date
      AND (%(customer_handle)s = '' OR l.customer_handle = %(customer_handle)s)
) l
LEFT JOIN {schema}.sales_invoices i
  ON i.handle = l.invoice_handle
GROUP BY 1
ORDER BY 1 ASC
"""

# The revenue the margin leaves out because its lines state no cost (the revenue_without_cost
# measure's own rows), per month and currency: said beside the margin, never counted in it.
_UNKNOWN_COST_SQL = """
SELECT
    to_char(date_trunc('month', l.invoice_date), 'YYYY-MM') AS month_key,
    COALESCE(SUM(l.revenue) FILTER (WHERE UPPER(l.revenue_currency) = 'CAD'), 0) AS unknown_cost_cad,
    COALESCE(SUM(l.revenue) FILTER (WHERE UPPER(l.revenue_currency) = 'USD'), 0) AS unknown_cost_usd
FROM {schema}.sales_invoice_lines l
WHERE {unknown_where}
  AND l.invoice_date >= %(since)s::date
  AND l.invoice_date < %(until)s::date
  AND (%(customer_handle)s = '' OR l.customer_handle = %(customer_handle)s)
GROUP BY 1
ORDER BY 1 ASC
"""

_OTHER_CURRENCY_SQL = """
SELECT
    to_char(date_trunc('month', l.invoice_date), 'YYYY-MM') AS month_key,
    UPPER(COALESCE(NULLIF(TRIM(l.revenue_currency), ''), 'UNKNOWN')) AS cur,
    COALESCE(SUM(l.revenue), 0) AS amount
FROM {schema}.sales_invoice_lines l
WHERE {revenue_where}
  AND l.revenue IS NOT NULL
  AND (l.revenue_currency IS NULL OR UPPER(l.revenue_currency) NOT IN ('USD', 'CAD'))
  AND l.invoice_date >= %(since)s::date
  AND l.invoice_date < %(until)s::date
  AND (%(customer_handle)s = '' OR l.customer_handle = %(customer_handle)s)
GROUP BY 1, 2
ORDER BY 1 ASC, 2 ASC
"""

_YTD_INVOICE_COUNT_SQL = """
SELECT COUNT(DISTINCT l.invoice_handle) FILTER (WHERE l.document_kind = 'invoice') AS invoice_count
FROM {schema}.sales_invoice_lines l
WHERE {revenue_where}
  AND l.invoice_date >= %(since)s::date
  AND l.invoice_date < %(until)s::date
  AND (%(customer_handle)s = '' OR l.customer_handle = %(customer_handle)s)
"""


def _build_report_from_aggregates(
    monthly_rows: _Sequence[Mapping[str, Any]],
    other_rows: _Sequence[Mapping[str, Any]],
    margin_rows: _Sequence[Mapping[str, Any]] = (),
    unknown_cost_rows: _Sequence[Mapping[str, Any]] = (),
    *,
    ytd_invoice_count: int,
    year: int,
    since: str,
    until: str,
    as_of: Optional[str] = None,
) -> CurrencyAuditReport:
    ytd_acc = _new_audit_acc()
    by_month: dict[str, dict[str, Any]] = _defaultdict(_new_audit_acc)
    month_invoices: dict[str, int] = _defaultdict(int)

    for r in monthly_rows:
        mkey = str(r.get("month_key") or "").strip()
        if not mkey:
            continue
        m_acc = by_month[mkey]
        src = str(r.get("source_systems") or "").strip()
        line_cnt = int(r.get("line_count") or 0)
        hidden_cnt = int(r.get("hidden_line_count") or 0)
        inv_cnt = int(r.get("invoice_count") or 0)
        usd = _audit_to_decimal(r.get("usd_amount")) or Decimal("0")
        cad = _audit_to_decimal(r.get("cad_amount")) or Decimal("0")
        usd_wr = _audit_to_decimal(r.get("usd_with_rate")) or Decimal("0")
        usd_conv = _audit_to_decimal(r.get("usd_converted_cad")) or Decimal("0")
        miss_cnt = int(r.get("missing_rate_count") or 0)
        miss_usd = _audit_to_decimal(r.get("missing_rate_usd")) or Decimal("0")

        month_invoices[mkey] += inv_cnt
        for acc in (ytd_acc, m_acc):
            acc["line_count"] += line_cnt
            acc["hidden_line_count"] += hidden_cnt
            acc["usd"] += usd
            acc["cad"] += cad
            acc["usd_with_rate"] += usd_wr
            acc["usd_converted_cad"] += usd_conv
            acc["missing_rate_count"] += miss_cnt
            acc["missing_rate_usd"] += miss_usd
            if src and usd_wr > 0:
                acc["rate_sources"].add(src)

    for r in other_rows:
        mkey = str(r.get("month_key") or "").strip()
        cur = str(r.get("cur") or "UNKNOWN").strip().upper()
        amt = _audit_to_decimal(r.get("amount")) or Decimal("0")
        if mkey and amt != 0:
            by_month[mkey]["other"][cur] += amt
            ytd_acc["other"][cur] += amt

    for r in margin_rows:
        mkey = str(r.get("month_key") or "").strip()
        if not mkey:
            continue
        for acc in (ytd_acc, by_month[mkey]):
            acc["margin_usd"] += _audit_to_decimal(r.get("margin_usd")) or Decimal("0")
            acc["margin_cad"] += _audit_to_decimal(r.get("margin_cad")) or Decimal("0")
            acc["margin_usd_converted_cad"] += (
                _audit_to_decimal(r.get("margin_usd_converted_cad")) or Decimal("0"))
            acc["margin_missing_rate_usd"] += (
                _audit_to_decimal(r.get("margin_missing_rate_usd")) or Decimal("0"))

    for r in unknown_cost_rows:
        mkey = str(r.get("month_key") or "").strip()
        if not mkey:
            continue
        for acc in (ytd_acc, by_month[mkey]):
            acc["margin_unknown_cost_cad"] += (
                _audit_to_decimal(r.get("unknown_cost_cad")) or Decimal("0"))
            acc["margin_unknown_cost_usd"] += (
                _audit_to_decimal(r.get("unknown_cost_usd")) or Decimal("0"))

    months: list[CurrencyAuditBucket] = []
    for mk in sorted(by_month.keys()):
        bucket = _finalize_audit_acc(mk, by_month[mk])
        bucket.invoice_count = month_invoices[mk]
        months.append(bucket)

    ytd = _finalize_audit_acc("ytd", ytd_acc)
    ytd.invoice_count = int(ytd_invoice_count)
    stamp = as_of or _datetime.now(_timezone.utc).isoformat()
    return CurrencyAuditReport(
        year=year,
        since=since,
        until=until,
        as_of=stamp,
        display_order=DISPLAY_ORDER,
        ytd=ytd,
        months=months,
        pilot_excluded=True,
    )


def _fetch_audit_dicts(pg: Any, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
    cur = pg.execute(row_reads.resolve_on(pg, sql), params)
    cols = [d.name for d in (cur.description or ())]
    rows = cur.fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, Mapping):
            out.append(dict(row))
        else:
            out.append(dict(zip(cols, row)))
    return out


def load_currency_audit_from_pg(
    pg: Any,
    *,
    guarded_schema: str,
    year: Optional[int] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    customer_handle: str = "",
    as_of: Optional[str] = None,
) -> CurrencyAuditReport:
    """Execute the door-guarded dual-currency revenue audit against a reader-scoped PG session."""
    schema = validate_guarded_schema(guarded_schema)
    resolved_year, since_iso, until_iso = resolve_audit_window(
        year=year, since=since, until=until
    )
    params = {
        "since": since_iso,
        "until": until_iso,
        "customer_handle": str(customer_handle or "").strip(),
    }
    from operating import governed_truth as _governed_truth
    # one definition of which lines count: the revenue measure's own rows (a pilot or test
    # record is left out as the measure leaves it out), the margin's and the unknown-cost
    # revenue's by their measures; a line's own columns only, so none is ambiguous with the
    # invoice's in the join
    revenue_where = _governed_truth.governed_where("revenue", alias="l")
    monthly_rows = _fetch_audit_dicts(
        pg, _MONTHLY_AUDIT_SQL.format(schema=schema, revenue_where=revenue_where, **_FX_SQL), params)
    other_rows = _fetch_audit_dicts(
        pg, _OTHER_CURRENCY_SQL.format(schema=schema, revenue_where=revenue_where), params)
    margin_rows = _fetch_audit_dicts(
        pg,
        _MARGIN_AUDIT_SQL.format(
            schema=schema, **_FX_SQL,
            margin_where=_governed_truth.governed_where("gross_margin", alias="l"),
        ),
        params,
    )
    unknown_rows = _fetch_audit_dicts(
        pg,
        _UNKNOWN_COST_SQL.format(
            schema=schema,
            unknown_where=_governed_truth.governed_where("revenue_without_cost", alias="l"),
        ),
        params,
    )
    inv_rows = _fetch_audit_dicts(
        pg, _YTD_INVOICE_COUNT_SQL.format(schema=schema, revenue_where=revenue_where), params)
    ytd_inv = int(inv_rows[0].get("invoice_count") or 0) if inv_rows else 0
    return _build_report_from_aggregates(
        monthly_rows,
        other_rows,
        margin_rows,
        unknown_rows,
        ytd_invoice_count=ytd_inv,
        year=resolved_year,
        since=since_iso,
        until=until_iso,
        as_of=as_of,
    )
