"""The one read of a purchase order line for the readers that work from typed-graph objects
(the autopilot payables match, the unit-cost-jump alert, the inbound-supply readers, the
billed-but-not-received alert), taken from ``biz.purchase_order_lines`` and ``biz.purchase_orders``,
which state it once (``business_views_supply``, ``business_views_supply_pricing``): a migrated
copy no origin line checks is ``migrated_unverified`` and has NO price (its own figure is kept
apart as ``stated_unit_price``); a FileMaker-mirrored line's raw ``received_quantity`` is
ETL-seeded 0 where the definition reads the origin line's; an order's status is the one
purchase-order reader's (open, closed, draft, unknown), never a word matched in a header text.
A raw ``unit_price``, ``received_quantity`` or ``status`` of the typed objects would state
another picture than Home does. ``stated`` answers per ``PurchaseOrderLine`` object id, through
``biz.lineage`` as ``stock_reads.stated`` does, the row ``{object_id, unit_price, line_total,
amount_basis, currency, ordered_quantity, received_quantity, uom, expected_date, expected_basis,
po_status, po_total, po_total_currency, handles}`` (money and quantities as decimal text,
``expected_date`` ISO text; ``handles``: figure -> the cell to cite).

Left out, as ``stock_reads`` leaves them: a row no AI reader may open or whose ``unit_price``
column carries a marking or requirement, and a BC pilot or test record. A figure whose own column
carries a marking, or the definition does not state (NULL: an unverified line's price), is None
and has no handle, never 0. One line id on two rows that disagree on any figure is not stated at
all. A store that is not Postgres states nothing."""

from __future__ import annotations

import json
from typing import Any, Iterable

from operating.pg import view_reads as vr

OBJECT_TYPE = "PurchaseOrderLine"
# the line's figures, in the order the row's columns select them
_FIGURES = ("unit_price", "line_total", "ordered_quantity", "received_quantity", "expected_date",
            "po_status")
_MONEY = ("unit_price", "line_total")
_QUANTITY = ("ordered_quantity", "received_quantity")


def _cell_pair(col: str, expr: str | None = None) -> str:
    return f"{vr.open_col(col, expr)}, l.cites -> '{col}' ->> 0"


_SQL = (
    "SELECT u.oid, b.amount_basis, b.expected_basis, b.uom, b.po_handle, b.unit_price_currency, "
    + ", ".join(_cell_pair(q, "b.expected_date::text" if q == "expected_date" else None)
                for q in _FIGURES)
    + " " + vr.from_view("purchase_order_lines", "unit_price",
                         extra=" AND starts_with(u.oid, 'PurchaseOrderLine:')"))
# the orders' totals (the one PO value), by the handle a line names
_HEADER = (
    "SELECT b.handle, " + _cell_pair("total") + ", b.total_currency "
    + vr.from_view("purchase_orders", "total", by_oids=False,
                   extra=" AND b.handle IN (SELECT value FROM json_each(?))"))


def _rows(conn: Any, ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, list[dict[str, Any]]] = {}
    for oid, basis, expected_basis, uom, po_handle, currency, *cells in conn.execute(
            _SQL + " ORDER BY u.oid, b.handle", (json.dumps(ids),)):
        values, handles = {}, {}
        for name, value, handle in zip(_FIGURES, cells[0::2], cells[1::2]):
            values[name] = (vr.money_text(value) if name in _MONEY + _QUANTITY else
                            None if value is None else str(value))
            handles[name] = handle if value is not None else None
        rows.setdefault(oid, []).append({
            "object_id": oid, **values, "amount_basis": basis, "currency": currency,
            "expected_basis": expected_basis, "uom": uom, "po_handle": po_handle,
            "handles": handles})
    return rows


def stated(conn: Any, object_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Line object id -> the row the definition states for it (see the module text). A line
    with no readable row, or whose rows disagree on a figure, is absent; a figure the
    definition does not state is None (an unverified line's ``unit_price``)."""
    ids = sorted({i for i in object_ids if i})
    if not ids or not getattr(conn, "postgres", False):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for oid, group in _rows(conn, ids).items():
        if vr.disagree(group, _FIGURES):
            continue                    # rows of one line disagree: nothing is stated
        out[oid] = dict(group[0])       # rows agree: the first by handle, deterministically
    heads = sorted({r["po_handle"] for r in out.values() if r["po_handle"]})
    totals = {h: (vr.money_text(t), cur, cite) for h, t, cite, cur in conn.execute(
        _HEADER, (json.dumps(heads),))} if heads else {}
    for row in out.values():
        total, currency, cite = totals.get(row.pop("po_handle"), (None, None, None))
        row["po_total"], row["po_total_currency"] = total, currency if total else None
        row["handles"]["po_total"] = cite if total is not None else None
    return out


def unit_prices(conn: Any, object_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Line object id -> ``{object_id, value, amount_basis, l1_handle}``: the unit price the
    definition states for it, for the readers that need only that. A line it states no price
    for (an unverified one) is absent."""
    return {oid: {"object_id": oid, "value": row["unit_price"],
                  "amount_basis": row["amount_basis"], "l1_handle": row["handles"]["unit_price"]}
            for oid, row in stated(conn, object_ids).items() if row["unit_price"] is not None}
