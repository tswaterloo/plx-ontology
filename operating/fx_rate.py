"""The one meaning of an invoice's stated exchange rate (the stored Sage invoice rate,
``sales_invoices.exchange_rate``: home currency per one unit of the invoice's currency), read
by the currency audit's flags (``missing_fx_rate``, ``unattributed_fx_rate``), its Home and
Insights totals and their label ("the Sage invoice rate"), and the Schedule's backlog
conversion, so a rate is usable, attributed or missing the same way everywhere.

* usable: a positive number; anything else (absent, zero, negative, unreadable) is missing.
* attributed: usable and stating where it comes from (the invoice's source system) and when
  (its ISO date). A usable rate that states neither is unattributed and is never applied.
* the label of a converted total names the source of the rates it used: the source column of
  the same invoice row the rate is read from (``INVOICE_RATE_SOURCE``), never a second column.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple, Optional

# The invoice's own source system, the line's when the invoice states none: the one column a
# rate's source is read from (the alias ``i`` is the invoice, ``l`` its line).
INVOICE_RATE_SOURCE = ("COALESCE(NULLIF(btrim(i.source_systems), ''), "
                       "NULLIF(btrim(l.source_systems), ''), '')")
INVOICE_RATE = "i.exchange_rate"


def usable(raw: Any) -> Optional[Decimal]:
    """The rate as a positive finite Decimal; None when absent, zero, negative or unreadable."""
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        rate = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return rate if rate.is_finite() and rate > 0 else None


class RateRead(NamedTuple):
    rate: Optional[Decimal]       # the usable rate, else None
    flags: tuple[str, ...]        # missing_fx_rate / invalid_fx_rate, missing_fx_source / _date, unattributed_fx_rate
    attributed: bool              # usable and stating its source and date


def read(rate: Optional[Decimal], source: Optional[str], fx_date: Optional[str]) -> RateRead:
    """What a stated rate with its source and ISO date says (None source/date: not stated)."""
    flags: list[str] = []
    ok = usable(rate)
    source = source.strip() if isinstance(source, str) else source   # a blank source states none
    fx_date = fx_date.strip() if isinstance(fx_date, str) else fx_date
    if rate is not None and ok is None and rate <= 0:
        flags.append("invalid_fx_rate")
    if ok is None:
        flags.append("missing_fx_rate")
        return RateRead(None, tuple(flags), False)
    if not source:
        flags.append("missing_fx_source")
    if not fx_date:
        flags.append("missing_fx_date")
    attributed = bool(source and fx_date)
    if not attributed:
        flags.append("unattributed_fx_rate")
    return RateRead(ok, tuple(flags), attributed)


def usable_sql(col: str = INVOICE_RATE) -> str:
    """SQL true when ``col`` is a usable rate (``usable``)."""
    return f"({col} IS NOT NULL AND {col} > 0)"


def stated_sql(source: str) -> str:
    """SQL true when ``source`` states a source: not NULL, not blank (trimmed, as ``read``)."""
    return f"btrim(coalesce({source}, '')) <> ''"


def applied_sql(rate: str = INVOICE_RATE, source: str = INVOICE_RATE_SOURCE) -> str:
    """SQL true when the row's rate is applied: usable and attributed (the invoice date is the
    line's own, always stated in a dated read). The statement every audit conversion, the
    Schedule's backlog conversion and the missing count share, so no row is converted that the
    flag calls missing."""
    return f"({usable_sql(rate)} AND {stated_sql(source)})"


def not_applied_sql(rate: str = INVOICE_RATE, source: str = INVOICE_RATE_SOURCE) -> str:
    """SQL true when the row's rate is missing or unattributed, NULL-safe."""
    return f"NOT coalesce({applied_sql(rate, source)}, false)"


def source_label(sources: set[str], has_converted: bool, has_any: bool) -> str:
    """The label of the rates a total used, from their sources (``INVOICE_RATE_SOURCE``)."""
    if not has_any:
        return "not_applicable"
    if not has_converted:
        return "missing"
    lowered = {s.strip().lower() for s in sources if s and str(s).strip()}
    if lowered and all("sage" in s for s in lowered):
        return "sage_invoice_exchange_rate"
    if lowered and any("sage" in s for s in lowered):
        return "erp_invoice_exchange_rate"
    return "invoice_exchange_rate"
