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
    if basis == "supplier_promised_date" and due:
        return f"Supplier's delivery date {day_words(due)}, still open"
    if due and promised == due:
        return f"Supplier's delivery date {day_words(due)}, still open"
    out = f"Needed by {day_words(due)}, still open" if due else "Past its needed-by date"
    if promised and promised != due:
        out += f"; supplier promised {day_words(promised)}"
    return out


# what a record page and the late list say beside a sum of lines no origin line checks
UNVERIFIED_LINES = "unverified: migrated lines nothing checks (may be extended amounts)"


def unverified_lines_note(n: int, of: int) -> str:
    return f"{n} of {of} lines have no verified price and are counted in no sum."


def late_value(row: Mapping[str, Any]) -> tuple[Optional[m.Money], Optional[str], Optional[int], list[str]]:
    """(amount, why it is not the open value, unreceived lines, data issues) of a late order.
    The amount is what is still to receive: each open line's own stated total prorated by its
    unreceived share (its unreceived quantity x unit price only when it states no total;
    ``page_reads.OPEN_LINES``), in their one currency. Only when no open line is priced
    in one currency is a whole-order figure shown, named for what it is (never as open value).
    The order's amount before tax that differs from the sum of its lines is said."""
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
    if open_lines and value is not None and single:
        said = _order_lines_differ(row)
        if said:
            issues.append(said)
        return value, None, open_lines, issues
    # no unreceived line is priced in one currency: the order's own figure, named for what it
    # is (before tax as its copies state it, else its total with tax, else its lines' sum)
    amount, what = None, None
    for col, words in _WHOLE_ORDER:
        if q._hidden(row, col):
            continue
        amount = q._money(row.get(col), row.get(f"{col}_currency"))
        if amount is not None:
            what = words
            break
    if amount is not None and what == "its lines' sum" and row.get("lines_basis") == "unverified":
        issues.append(UNVERIFIED_LINES)
    suspect = (f"No unreceived line is priced in one currency: this is the whole order's "
               f"{what}, not what is still to receive") if amount is not None and open_lines \
        else None
    return amount, suspect, open_lines, issues


# the whole order's figures a late row shows when no open line is priced, each said by name
_WHOLE_ORDER = (("subtotal", "amount before tax"), ("total", "total with tax"),
                ("lines_total", "its lines' sum"))


def _order_lines_differ(row: Mapping[str, Any]) -> Optional[str]:
    """The order's amount before tax (its copies' ``subtotal``) beside its lines' sum when
    both are stated in one currency and differ: said, never settled."""
    from . import page_sql as q
    if q._hidden(row, "subtotal") or q._hidden(row, "lines_total"):
        return None
    head = q._money(row.get("subtotal"), row.get("subtotal_currency"))
    lines_amt = q._money(row.get("lines_total"), row.get("lines_total_currency"))
    if (head is not None and lines_amt is not None and head.currency == lines_amt.currency
            and abs(Decimal(str(head.amount)) - Decimal(str(lines_amt.amount))) > Decimal("0.01")):
        return (f"the order's amount before tax {head.amount} {head.currency} differs from its "
                f"lines' {lines_amt.amount} {lines_amt.currency}")
    return None
