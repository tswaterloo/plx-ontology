"""How a purchase order line's money is read and how an order's one value is settled
(``operating.pg.business_views_supply``, which imports these names: import ``business_views``,
never this module first).

The Portal's migration copied FileMaker's line into ``unit_price`` as the item cost for one
order and as item cost x quantity for another, then multiplied by the quantity again into
``line_total`` (measured on the live mirror: of 270 multi-unit migrated orders with a
FileMaker twin, 118 carry cost x quantity in ``unit_price`` and 136 the cost; the stated header
equals the origin's cost x quantity in both). No field of the migrated line says which; the
origin's own line does. A migrated line it cannot price is ``MIGRATED_UNVERIFIED``: the view
carries no money for it (NULL ``unit_price``/``line_total``, the source's figures kept apart in
``stated_unit_price``/``stated_line_total``), so every reader sees an unpriced line, never a
trusted wrong one."""
from __future__ import annotations

from dataclasses import replace as dc_replace
from decimal import Decimal
from typing import Sequence

from operating.pg.business_views import (
    Cell, Rec, Row, Thing, _text, cents, clear_money, pick, to_currency, to_decimal)
from operating.pg.business_views_contract import _pop_col_meta

# how a line's money was read (``purchase_order_lines.amount_basis``)
STATED = "stated"                          # the line's own unit price and total
ORIGIN_PRICED = "origin_item_cost"         # the origin system's item cost x its quantity (a
#                                            migrated line's twin, or a FileMaker line's own)
MIGRATED_UNVERIFIED = "migrated_unverified"   # a migration's copy no origin line checks
NOT_STATED = "not_stated"                  # the line's system states no unit price and no total

# What Sage states of an order's money (source mirror, 2026-12-07): its PO line serves no unit
# cost, and its line ``extended`` is the cost of the quantity still OUTSTANDING (0 on all 10,912
# completed lines, set on 153 of 159 open ones), the header ``extended`` their sum (5,329 of
# 5,329 orders) and ``doctotal`` that plus tax; ``extreceive`` is the cost received (equal to the
# sum of the order's receipts' extended on 4,825 of 5,120 completed orders that have receipts).
# So a completed Sage order and its lines state no price; what it received is said apart.
OUTSTANDING_DOC = ("what is still to receive on the order, before tax, as the ordering system "
                   "states it: Sage's outstanding extended cost (oqoutstand x its unit cost; 0 "
                   "once complete), WITHOUT tax: Sage's document total (doctotal, which "
                   "purchase_orders.total reads) is the header's outstanding plus tax. NULL "
                   "where the system states none (Portal, FileMaker and BC state no "
                   "outstanding figure), never 0")
RECEIVED_DOC = ("the cost received against the order, before tax, as the ordering system states "
                "it: Sage's extended received cost (extreceive). It is the value of a completed "
                "Sage order, whose total and lines state no price (Sage zeroes a completed "
                "order's document total and line costs, and its mirror serves no unit cost); it "
                "is never the order's total. NULL where the system states none, never 0")

# a PO line's unit price, in the order each system states it (Portal, BC, FileMaker)
UNIT_PRICE_PROPS = ("unit_price", "bc_direct_unit_cost", "fm_item_cost")

# A header total and the order's priced lines agree when the lines are within this band of the
# header (a header carries tax, freight and charges the lines do not; the audit's own 20 %).
TOTALS_AGREE = (Decimal("0.8"), Decimal("1.2"))


def cell_dec(cell: Cell | None) -> Decimal | None:
    if cell is None:
        return None
    return to_decimal(cell.num if cell.num is not None else cell.value)


def stated(rec: Rec, *props: str) -> Cell | None:
    """The first of ``props`` the record states (``pick``'s rule: a blank is stated by none)."""
    return next((c for c in (pick(Thing([rec]), p)[0] for p in props) if c is not None), None)


def unit_price_cell(rec: Rec) -> Cell | None:
    return stated(rec, *UNIT_PRICE_PROPS)


def line_total_cell(rec: Rec) -> Cell | None:
    """A line's total: its own stated one (``line_total``, else BC's amount excluding tax);
    for a system that states none (FileMaker's lines hold a quantity and an item cost only),
    its ordered quantity x its unit price to the cent, in the unit price's currency, cited
    to the unit price's cell; None when either is missing (never a guess)."""
    cell = stated(rec, "line_total", "bc_amount_excluding_tax")
    if cell is not None:
        return cell
    qty, price_cell = cell_dec(stated(rec, "ordered_quantity")), unit_price_cell(rec)
    price = cell_dec(price_cell)
    if qty is None or price is None or price_cell is None:
        return None
    amount = cents(qty * price)
    return dc_replace(price_cell, num=amount, value=str(amount))


def _unit(rec: Rec) -> str | None:
    """The unit a line states its quantity in (its ``uom``, else its quantity cell's unit),
    folded the way the receiving side folds units; None when it states none."""
    from ontology.units import unit_token
    cell = rec.cell("uom")
    text = _text(cell.value) if cell is not None else None
    if text is None:
        qty = rec.cell("ordered_quantity")
        text = _text(qty.unit) if qty is not None and qty.unit else None
    return unit_token(text) if text is not None else None


def origin_price(line: Rec, twins: Sequence[Rec]) -> Rec | None:
    """The origin system's own line that prices a migrated copy's ``line``: exactly one of
    ``twins`` (the same product in the order's other copies) from the system the migration
    copied this line from (``source_precedence.ORIGIN``), stating an item cost and the same
    ordered quantity in the same unit. A line that states no quantity matches nothing (a twin
    cannot confirm what the line does not say), and neither does a unit that differs when both
    state one. None: no single such line.

    A Portal price edited after the migration at the same quantity is overwritten by the
    FileMaker cost: the Portal line carries no edit time of its own (``updated_at`` is bumped
    by the ETL, a stamp and never proof of a change), so no line can be told apart."""
    from operating.source_precedence import ORIGIN
    origins = {ORIGIN.get(x) for x in line.lineages}
    if len(origins) != 1 or None in origins:
        return None
    origin = origins.pop()
    qty, unit = cell_dec(line.cell("ordered_quantity")), _unit(line)
    if qty is None:
        return None
    found = []
    for rec in twins:
        cost, ordered = cell_dec(rec.cell("fm_item_cost")), cell_dec(rec.cell("ordered_quantity"))
        twin_unit = _unit(rec)
        if origin not in rec.lineages or cost is None or cost <= 0 or ordered != qty \
                or (unit is not None and twin_unit is not None and unit != twin_unit):
            continue
        found.append(rec)
    return found[0] if len(found) == 1 else None


def line_money(rec: Rec, origin: Rec | None) -> tuple[Cell | None, Cell | None, str]:
    """(unit price cell, line total cell, basis) of a line. Priced by its origin system's
    line when ``origin`` (``origin_price``): the unit price is its item cost, the total its
    quantity x item cost, as that system states them, in the currency the migrated line itself
    states (else the order's). Else the line's own; a migrated copy of more than one unit, or of
    an unstated quantity, with no origin line to check it against is ``MIGRATED_UNVERIFIED``:
    its stated unit price may hold the extended amount, so what it states is no trusted money
    figure (the caller carries it as stated, not as price). A line stating neither a unit price
    nor a total is ``NOT_STATED``, never ``STATED``."""
    up, lt = unit_price_cell(rec), line_total_cell(rec)
    if origin is not None:
        cost = origin.cell("fm_item_cost")
        own = next((to_currency(c.currency) for c in (up, lt)
                    if c is not None and to_currency(c.currency)), None)
        amount = cents(cell_dec(origin.cell("ordered_quantity")) * cell_dec(cost))
        cost = dc_replace(cost, currency=own)
        return cost, dc_replace(cost, num=amount, value=str(amount)), ORIGIN_PRICED
    from operating.source_precedence import ORIGIN
    migrated = any(ORIGIN.get(x) for x in rec.lineages)
    priced = any((cell_dec(c) or 0) > 0 for c in (up, lt))
    qty = cell_dec(rec.cell("ordered_quantity"))
    if migrated and priced and (qty is None or qty != 1):
        return up, lt, MIGRATED_UNVERIFIED
    if up is None and lt is None:
        return None, None, NOT_STATED   # no price is on record: never read as one
    if up is not None and stated(rec, "unit_price", "bc_direct_unit_cost") is None \
            and stated(rec, "line_total", "bc_amount_excluding_tax") is None:
        return up, lt, ORIGIN_PRICED   # the origin system's own item cost, its total derived
    return up, lt, STATED


def settle_total(row: Row) -> None:
    """The one order value and whether its two sources agree.

    A source that states a total of 0 and prices no line states no price: ``total`` is NULL
    (never 0, which a sum would count as a free order); lines that all state 0 sum to no price
    too: ``lines_total`` is NULL, never 0. A total built from the lines is stated
    only when every line is trusted (``lines_total`` is NULL when any line is unverified): where
    some line is unverified and no header states a price, ``total`` is NULL and its basis says
    ``lines_unverified``. ``header_lines_differ`` is true when the header and the priced lines
    are both stated and the lines fall outside ``TOTALS_AGREE`` of the header (or are in another
    currency), so a disagreement is said on the row and never chosen between silently; NULL
    (unknown) when either side is not stated, and never False for a total no line checks."""
    total, lines = row.values.get("total"), row.values.get("lines_total")
    if total is not None and total == 0 and not (lines is not None and lines > 0):
        clear_money(row, "total")
        row.values["total_basis"] = None
        _pop_col_meta(row, "total_basis")
        total = None
    if lines is not None and lines <= 0:
        # lines that all state a total of 0 state no price either: NULL, never a sum of zeros
        clear_money(row, "lines_total")
        row.values["lines_basis"] = None
        _pop_col_meta(row, "lines_basis")
        lines = None
    if total is None and row.values.get("lines_basis") == "unverified":
        row.values["total_basis"] = "lines_unverified"
    if total is None or total <= 0 or lines is None or lines <= 0:
        row.values["header_lines_differ"] = None
    elif row.values.get("total_basis") == "lines":
        row.values["header_lines_differ"] = False
    else:
        low, high = TOTALS_AGREE
        row.values["header_lines_differ"] = (
            row.values.get("lines_total_currency") != row.values.get("total_currency")
            or not low * total <= lines <= high * total)
