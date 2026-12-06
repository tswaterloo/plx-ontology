"""The late purchase-order list's rows, worded: which date the order is late against and what is
still to receive (judged per unreceived line, ``operating.page_reads.OPEN_LINES``). Dates in
sentences go through ``presentation.day_words``; the structured fields stay ISO. Also the
wording a record page and the Ask share for an order whose lines carry no verified price."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Optional

from . import models as m
from .presentation import day_words


def late_reason(row: Mapping[str, Any], due: Optional[str], promised: Optional[str]) -> str:
    """Which date the order is late against, said (``date_basis``): an unreceived line's own
    expected date, or the header's requested-by date, or the supplier's promise; a header that
    differs from the line's date is said beside it, never silently chosen."""
    from . import page_sql as q
    basis = row.get("date_basis")
    if basis == "line_expected_date" and due:
        out = f"An unreceived line's expected date {day_words(due)} has passed"
        header = q._iso(row.get("header_requested_date"))
        return out + (f"; the order header says needed by {day_words(header)}" if header else "")
    if basis in ("supplier_lead_time", "lead_time") and due:
        whose = "the supplier's item lead time" if basis == "supplier_lead_time" else "the order's lead time"
        return (f"Expected by {day_words(due)}, worked out from the order date and {whose} "
                "(an estimate: no requested or promised date is on record), still open")
    if basis == "supplier_promised_date" and due:
        return f"Supplier's delivery date {day_words(due)}, still open"
    if due and promised == due:
        return f"Supplier's delivery date {day_words(due)}, still open"
    out = f"Needed by {day_words(due)}, still open" if due else "Past its needed-by date"
    if promised and promised != due:
        out += f"; supplier promised {day_words(promised)}"
    return out


# what a record page and the Ask both say of an order whose lines no source checks
NO_VERIFIED_TOTAL = "No verified price: its lines are migrated copies nothing checks"


def unverified_lines_note(n: int, of: int) -> str:
    return f"{n} of {of} lines have no verified price and are counted in no sum."


def late_value(row: Mapping[str, Any]) -> tuple[Optional[m.Money], Optional[str], Optional[int], list[str]]:
    """(amount, why it is not the open value, unreceived lines, data issues) of a late order.
    The amount is what is still to receive: each open line's own stated total prorated by its
    unreceived share (its unreceived quantity x unit price only when it states no total;
    ``page_reads.OPEN_LINES``), in their one currency. Only when no open line is priced
    in one currency is the order's whole header total shown, and then marked as that (never as
    open value). A header total that differs from the sum of its lines is said."""
    from . import page_sql as q
    n = row.get("open_lines")
    open_lines = int(n) if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None
    issues: list[str] = []
    single = row.get("open_currencies") in (None, 1)
    value = q._money(row.get("open_value"), row.get("open_currency")) if single else None
    unpriced = row.get("open_unpriced")
    if open_lines and isinstance(unpriced, int) and unpriced > 0 and value is not None:
        issues.append(f"{unpriced} of {open_lines} unreceived lines have no price (none stated, "
                      "or a migrated line no FileMaker line checks), so the open value "
                      "counts only the priced ones")
    differs = row.get("open_basis_differs")
    if open_lines and isinstance(differs, int) and differs > 0 and value is not None:
        issues.append(f"price basis differs from line total on {differs} of {open_lines} unreceived "
                      "lines, so the open value follows the line total")
    if open_lines and value is not None and single and not q._hidden(row, "lines_total"):
        head = q._money(row.get("total"), row.get("total_currency"))
        lines_amt = q._money(row.get("lines_total"), row.get("lines_total_currency"))
        if (head is not None and lines_amt is not None and head.currency == lines_amt.currency
                and abs(Decimal(str(head.amount)) - Decimal(str(lines_amt.amount))) > Decimal("0.01")):
            issues.append(f"the header total {head.amount} {head.currency} differs from its lines' "
                          f"{lines_amt.amount} {lines_amt.currency}")
        return value, None, open_lines, issues
    amount = q._money(row.get("total"), row.get("total_currency"))
    if not q._hidden(row, "total"):
        lines_amt = q._money(row.get("lines_total"), row.get("lines_total_currency"))
        is_zero = amount is not None and Decimal(str(amount.amount)) == 0
        if amount is None or (is_zero and lines_amt is not None and Decimal(str(lines_amt.amount)) > 0):
            if row.get("total") is not None and not is_zero and row.get("lines_total_currency"):
                amount = q._money(row.get("total"), row.get("lines_total_currency")) or lines_amt
            elif lines_amt is not None:
                amount = lines_amt
    suspect = ("No unreceived line is priced in one currency: this is the whole order's total, "
               "not what is still to receive") if amount is not None and open_lines else None
    return amount, suspect, open_lines, issues
