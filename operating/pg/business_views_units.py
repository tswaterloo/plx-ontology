"""C4, units: every quantity column of every business view states its unit, as money states
its currency (``business_views_contract.money``). A quantity column is a numeric column
(not an integer count) whose name says a quantity (``is_quantity``: quantity, qty, on hand, on order, committed,
allocated, ...) or that ``UNITS`` names; it is paired with ONE of

* a sibling unit column (a text column of the same view: ``<column>_unit`` by convention, or
  the one ``UNITS`` names);
* a ``FixedUnit``: the unit its definition fixes, with the ``basis`` (``stated``: the column's
  own definition says it; ``inferred``: only with the evidence in ``signal``);
* an ``UnknownUnit`` with the reason no unit is known. Unknown is allowed, silence is not.

A quantity column of none of these is a gap (``pairing`` returns ``NONE``): reported beside the
column's health (``column_health``, kind ``unit``) and failed by the view-contract test, so a
view cannot add one silently. It never fails a build or a release.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

UNIT_KIND = "unit"
SIBLING, FIXED, UNKNOWN, NONE = "sibling", "fixed", "unknown", "none"
BASES = ("stated", "inferred")

_NAME = re.compile(
    r"(^|_)(quantity|qty|on_hand|on_order|on_sales_orders|committed|allocated|reserved|"
    r"available|expired|received|used|adjusted|produced|free|remaining|total_units|pieces|"
    r"boxes|moq)(_|$)")
_NUMBER = frozenset({"numeric", "integer", "bigint", "double precision", "real", "smallint"})
# a count of things (an integer: received_lots) is no quantity of a stock unit unless declared
_MEASURED = frozenset({"numeric", "double precision", "real"})
MIN_WHY = 20   # a signal or reason is a sentence, never a word


@dataclass(frozen=True)
class FixedUnit:
    """The unit a column's definition fixes: ``basis`` ``stated`` (the definition says it) or
    ``inferred`` (read from other records: ``signal`` is the evidence)."""
    unit: str
    basis: str
    signal: str


@dataclass(frozen=True)
class UnknownUnit:
    """No unit is known for the column; ``reason`` says why."""
    reason: str


def _all(spec: Any, *columns: str) -> dict[str, Any]:
    return {c: spec for c in columns}


_NO_UNIT_SOURCE = UnknownUnit("the source states this quantity as a bare number: no unit field "
                              "on the record and none read from its item")

# {view: {quantity column: sibling unit column | FixedUnit | UnknownUnit}}; a column whose
# sibling is ``<column>_unit`` needs no entry (the convention pairs it)
_FM_AO_BARE = UnknownUnit(
    "FileMaker's assembly order states the expected production quantity as a bare "
    "number: no unit field on the order (census 12-06)")
# the Portal's manufacturing order states a uom on every order (Pieces 15,511, Boxes 3,092,
# EA 2,920, CSE 12 of 21,535 raw rows, 12-15), the unit of its own ``quantity`` (0 or blank on
# every order, AUD-08); nothing shows it is the unit of yield_expected / yield_actual (Boxes
# orders: 247 of 1,505 state yield_expected equal to quantity), so it is not paired
_PORTAL_MO_YIELD = UnknownUnit(
    "the Portal manufacturing order's yield (yield_expected / yield_actual) is a bare number: "
    "its uom field is the unit of the order's quantity, not shown to be the yield's")
UNITS: dict[str, dict[str, Any]] = {
    "assembly_orders": {
        "expected_quantity": _FM_AO_BARE,
        # each system's own statement (``AO_STATED``): that system's unit truth
        "filemaker_expected_quantity": _FM_AO_BARE,
        "portal_expected_quantity": _PORTAL_MO_YIELD,
        "filemaker_final_quantity": UnknownUnit(
            "FileMaker's assembly order states the final quantity (finalqty) as a bare "
            "number: no unit field on the order (census 12-06)"),
        "portal_final_quantity": _PORTAL_MO_YIELD,
        "sample_quantity": _NO_UNIT_SOURCE,
        "ordered_pieces": FixedUnit("piece", "stated", "the column counts pieces by its own "
                                    "definition (ordered pieces)"),
        "ordered_boxes": FixedUnit("box", "stated", "the column counts boxes by its own "
                                   "definition (ordered boxes)")},
    "batch_materials": _all(FixedUnit(
        "kg", "inferred",
        "all 99,695 linked batch material lines reference raw materials whose unit is kg "
        "(0 other units) and per-batch planned totals match batches.planned_quantity in kg "
        "(census 12-07)"), "planned_quantity", "actual_quantity", "variance"),
    "bin_stock": {"quantity": "unit"},
    "bom_components": {"quantity": "unit", "build_quantity": "build_unit"},
    "finished_products": {
        "units_per_box": FixedUnit("piece", "stated", "pieces in one box by its own definition"),
        "min_inventory": "min_inventory_unit"},
    "item_stock_by_location": _all("unit", "on_hand", "on_order", "on_sales_orders",
                                   "committed"),
    "lot_stock": _all("unit", "on_hand", "available", "reserved"),
    "lots": {"remaining_quantity": "remaining_unit"},
    "projects": {
        "moq": _NO_UNIT_SOURCE,
        "case_quantity": FixedUnit("unit", "stated", "units per master case by its own "
                                   "definition")},
    "purchase_order_lines": _all("uom", "ordered_quantity", "received_quantity",
                                 "invoiced_quantity"),
    "receipt_lines": {"received_quantity": "unit"},
    "receipts": {"total_received_qty": UnknownUnit(
        "a sum across receipt lines that may state different units: no one unit is read")},
    "sales_history": {"quantity_sold": "unit"},
    "sales_order_lines": _all("uom", "ordered_quantity", "shipped_quantity",
                              "outstanding_quantity"),
    "shipments": {"total_units": FixedUnit("unit", "stated", "a count of units by its own "
                                           "definition (total units shipped)")},
    "stock_history": {**_all("unit", "on_hand_change", "used", "received", "produced",
                             "adjusted", "committed", "allocated"),
                      "on_hand_change_stock_unit": "stock_unit"},
    "stock_monthly": _all("unit", "on_hand", "allocated", "committed", "free", "on_order",
                          "expired", "received", "used", "adjusted", "produced"),
    "stock_movements": {"quantity": "unit"},
}


def is_quantity(view: str, column: str, data_type: str) -> bool:
    """Whether ``column`` of ``view`` (a numeric ``data_type``) is a quantity: its name says
    one, or ``UNITS`` names it."""
    return data_type in _NUMBER and (column in UNITS.get(view, {}) or (
        data_type in _MEASURED and bool(_NAME.search(column))))


def pairing(view: str, columns: Sequence[tuple[str, str]]) -> dict[str, tuple[str, Any]]:
    """{quantity column: (``SIBLING`` unit column | ``FIXED`` FixedUnit | ``UNKNOWN`` reason |
    ``NONE``, None)} for the quantity columns of ``view``, given its ``columns`` as (name,
    data type). A declaration that names a missing or non-text sibling, a thin signal or a
    reason of a word, is no pairing (``NONE``)."""
    kinds = dict(columns)
    declared = UNITS.get(view, {})
    out: dict[str, tuple[str, Any]] = {}
    for name, data_type in columns:
        if not is_quantity(view, name, data_type):
            continue
        spec = declared.get(name, name + "_unit" if name + "_unit" in kinds else None)
        if isinstance(spec, str) and kinds.get(spec) in ("text", "character varying"):
            out[name] = (SIBLING, spec)
        elif isinstance(spec, FixedUnit) and spec.unit and spec.basis in BASES and len(
                spec.signal) >= MIN_WHY:
            out[name] = (FIXED, spec)
        elif isinstance(spec, UnknownUnit) and len(spec.reason) >= MIN_WHY:
            out[name] = (UNKNOWN, spec.reason)
        else:
            out[name] = (NONE, None)
    return out


def gaps(view: str, columns: Sequence[tuple[str, str]]) -> list[str]:
    """The quantity columns of ``view`` with no unit paired, declared or declared unknown."""
    return [c for c, (how, _x) in pairing(view, columns).items() if how == NONE]


def unit_column(column: str) -> str:
    """The name a quantity's unit reading has in ``column_health`` (no column is named so)."""
    return "(unit) " + column


def units_sql(schema: str, table: str, siblings: Mapping[str, str]) -> str:
    """ONE statement: per sibling-paired quantity (column -> unit column), the rows stating
    the quantity and, of those, the rows stating its unit."""
    def q(n: str) -> str:
        return '"' + n.replace('"', '""') + '"'
    parts = [f"count({q(c)}), count({q(u)}) FILTER (WHERE {q(c)} IS NOT NULL)"
             for c, u in siblings.items()]
    return f"SELECT {', '.join(parts)} FROM {schema}.{q(table)}"


def unit_reading(how: str, detail: Any, with_quantity: int | None = None,
                 with_unit: int | None = None) -> dict[str, Any]:
    """A pairing as ``column_health`` stores it: ``fill`` the share of rows stating the
    quantity that state its unit (a sibling; None for a fixed or unknown unit), ``top_values``
    the pairing and counts (no business value)."""
    top: dict[str, Any] = {"pairing": how}
    if how == SIBLING:
        top.update(unit_column=detail, quantity_rows=with_quantity, unit_rows=with_unit)
    elif how == FIXED:
        top.update(unit=detail.unit, basis=detail.basis)
    elif how == UNKNOWN:
        top.update(reason=detail)
    return {"fill": (with_unit / with_quantity) if with_quantity else None, "top_values": top}
