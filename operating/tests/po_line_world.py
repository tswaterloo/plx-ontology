"""Stand-in for ``po_line_reads.stated`` over a fixture store (the purchase-order-line definition
lives in Postgres views): it states what the fixture records hold as a line's unit price (a BC
direct unit cost, else a FileMaker item cost), quantities, expected date and its order's status
(the one purchase-order status vocabulary applied to the header word and the line's quantities; a
line with no header states "open"), as the definition would for a real line. A figure a record
does not hold is None (never 0). ``patch`` can state otherwise than the records hold, as the
definition does: ``overrides`` maps a line id to None (not stated) or to the figures it states
instead (an unverified line: ``unit_price`` None; an FM-mirrored line: a ``received_quantity``
the raw seeded 0 does not show)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping
from unittest import mock

from operating import po_status
from operating.pg import po_line_reads

_PRICE = ("bc_direct_unit_cost", "fm_item_cost")
_PROPS = (*_PRICE, "ordered_quantity", "received_quantity", "bc_expected_receipt_date", "uom")


def _number(raw: Any) -> Decimal | None:
    try:
        return Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None


def world_po_lines(conn: Any, object_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    wanted = {o for o in object_ids if str(o).startswith("PurchaseOrderLine:")}
    held: dict[str, dict[str, tuple]] = {}
    for oid, prop, value, unit, currency, handle in conn.execute(
            "SELECT object_id, property, value, unit, currency, l1_handle FROM object_values "
            f"WHERE property IN ({', '.join(repr(p) for p in _PROPS)}) AND superseded_at IS NULL"):
        if oid in wanted:
            held.setdefault(oid, {})[prop] = (value, unit, currency, handle)
    orders = {f: t for f, t in conn.execute(
        "SELECT from_object, to_object FROM links WHERE link_type = 'PurchaseOrderLine.line_of'")}
    statuses = dict(conn.execute("SELECT object_id, value FROM object_values WHERE property = "
                                 "'status' AND superseded_at IS NULL"))
    out = {}
    for oid in wanted:
        cells = held.get(oid, {})
        cell = lambda p: cells.get(p, (None, None, None, None))      # noqa: E731
        price = next((cells[p] for p in _PRICE if p in cells), (None, None, None, None))
        ordered, received = cell("ordered_quantity"), cell("received_quantity")
        if received[0] is None and ordered[0] is not None:     # none recorded: none received
            received = ("0", ordered[1], None, None)
        header = orders.get(oid)
        status = ("open" if header is None else
                  po_status.classify(statuses.get(header), _number(ordered[0]),
                                     _number(received[0])).cls)
        out[oid] = {
            "object_id": oid, "unit_price": price[0], "line_total": None,
            "amount_basis": "stated" if price[0] is not None else None,
            "currency": price[2], "ordered_quantity": ordered[0],
            "received_quantity": received[0],
            "uom": price[1] or ordered[1] or received[1] or cell("uom")[0],
            "expected_date": cell("bc_expected_receipt_date")[0],
            "expected_basis": "bc_expected_receipt_date" if cell("bc_expected_receipt_date")[0]
            else None, "po_status": status, "po_total": None, "po_total_currency": None,
            "handles": {"unit_price": price[3], "ordered_quantity": ordered[3],
                        "received_quantity": received[3],
                        "expected_date": cell("bc_expected_receipt_date")[3],
                        "po_status": None, "po_total": None, "line_total": None}}
    return out


def patch(case: Any, overrides: Mapping[str, Mapping[str, Any] | None] | None = None) -> None:
    """Patch ``po_line_reads.stated`` for ``case`` (undone at its cleanup)."""
    def stated(conn: Any, object_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        object_ids = list(object_ids)
        got = world_po_lines(conn, object_ids)
        for oid, change in (overrides or {}).items():
            if change is None:
                got.pop(oid, None)
            elif oid in object_ids:
                got[oid] = {**got.get(oid, {"object_id": oid, "handles": {}}), **change}
        return got
    patched = mock.patch.object(po_line_reads, "stated", stated)
    patched.start()
    case.addCleanup(patched.stop)
