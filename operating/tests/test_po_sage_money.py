"""A Sage purchase order's money as Sage states it (``purchase_orders``, ``purchase_order_lines``).

Sage's PO line serves no unit cost and its ``extended`` is the cost still outstanding (0 once
the line is complete); the header states the outstanding sum and the cost received. So a
completed Sage order and its lines state no price: its lines are ``not_stated`` (never
``stated`` with a NULL price) and its total is Sage's own document total as stated (0 once
complete: never blanked, never replaced; ``sage_total`` names it Sage's), while
``received_value`` says what it received and ``outstanding`` what is still to come, each NULL (never 0) where a system states
none. The nightly invariants reconcile an order's outstanding with its lines' (row by row,
``numbers_invariants.po_outstanding``).
Evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import unittest
from decimal import Decimal

from operating.pg import business_views as bv
from operating.pg import business_views_supply as bvs
from operating.pg.business_views_supply_pricing import NOT_STATED, STATED, line_money
from operating.tests.test_business_views_data_integrity import _FakeReader, _cell, _rec
from operating.tests.test_numbers_invariants import run_rules

AS_OF = dt.date(2026, 12, 7)
HEAD, DETAIL = "portal.sage_po_header", "portal.sage_po_detail"


class _FakeRead:
    need = None
    promise = None

    def __init__(self, cls: str) -> None:
        self.status = type("S", (), {"cls": cls, "reason": None, "code": None})()


def _money(value: str, currency: str | None = "CAD") -> bv.Cell:
    return _cell(value, num=Decimal(value), currency=currency)


def _sage_order(*, complete: bool):
    """One Sage order with one line of 10 units: complete (nothing outstanding, 120.00 received,
    a zero document total) or open (50.00 outstanding, nothing received)."""
    po = _rec(f"PurchaseOrder:{HEAD}:1", "PurchaseOrder", HEAD, {
        "sage_po_number": _cell("PO-S-1"), "currency": _cell("CAD"),
        "sage_is_complete": _cell("1" if complete else "0"),
        "total_cost": _money("0.00" if complete else "56.50"),
        "outstanding_cost": _money("0.00" if complete else "50.00"),
        "received_cost": _money("120.00" if complete else "0.00")})
    line = _rec(f"PurchaseOrderLine:{DETAIL}:1", "PurchaseOrderLine", DETAIL, {
        "ordered_quantity": _cell("10", num=Decimal("10")),
        "received_quantity": _cell("10" if complete else "0",
                                   num=Decimal("10" if complete else "0")),
        "outstanding_cost": _money("0.00" if complete else "50.00")})
    purchase = bvs.Purchase(
        bv.Thing([po]), _FakeRead("closed" if complete else "open"), None, None, None, set(),
        [(line.object_id, "[]")], bvs.Sources(), {}, carrier=po.object_id,
        copy_lines={po.object_id: [(line.object_id, "[]")]})
    rd = _FakeReader({"PurchaseOrder": {po.object_id: po},
                      "PurchaseOrderLine": {line.object_id: line}}, {})
    rd._memos["purchase_orders"] = {"orders": {po.object_id: purchase}}
    return rd


def _built(rd):
    order = next(iter(bv.VIEWS["purchase_orders"].build(rd, AS_OF))).values
    line = next(iter(bv.VIEWS["purchase_order_lines"].build(rd, AS_OF))).values
    return order, line


class SageMoney(unittest.TestCase):
    def test_a_line_stating_no_price_is_not_stated_and_a_priced_one_stays_stated(self):
        bare = _rec(f"PurchaseOrderLine:{DETAIL}:9", "PurchaseOrderLine", DETAIL,
                    {"ordered_quantity": _cell("4", num=Decimal("4"))})
        self.assertEqual(line_money(bare, None), (None, None, NOT_STATED))
        priced = _rec("PurchaseOrderLine:bc.purchase_order_lines:9", "PurchaseOrderLine",
                      "bc.purchase_order_lines", {
                          "ordered_quantity": _cell("4", num=Decimal("4")),
                          "bc_direct_unit_cost": _money("2.00"),
                          "bc_amount_excluding_tax": _money("8.00")})
        self.assertEqual(line_money(priced, None)[2], STATED)

    def test_a_completed_sage_order_says_what_it_received_and_no_price(self):
        order, line = _built(_sage_order(complete=True))
        self.assertEqual((line["amount_basis"], line["unit_price"], line["line_total"]),
                         (NOT_STATED, None, None))
        self.assertEqual((line["outstanding"], line["outstanding_currency"]),
                         (Decimal("0.00"), "CAD"))
        # Sage's stated document total of 0 stays 0, said as Sage's own (owner 12-10: a
        # view never blanks or replaces a stated value); what it received is beside it
        self.assertEqual((order["total"], order["sage_total"], order["sage_total_currency"],
                          order["lines_total"], order["lines_basis"]),
                         (Decimal("0.00"), Decimal("0.00"), "CAD", None, None))
        self.assertEqual((order["received_value"], order["received_value_currency"]),
                         (Decimal("120.00"), "CAD"))
        self.assertEqual(order["outstanding"], Decimal("0.00"))

    def test_an_open_sage_order_states_its_outstanding_once_on_the_order_and_its_line(self):
        order, line = _built(_sage_order(complete=False))
        self.assertEqual((order["outstanding"], order["outstanding_currency"]),
                         (Decimal("50.00"), "CAD"))
        self.assertEqual((line["outstanding"], line["outstanding_currency"]),
                         (Decimal("50.00"), "CAD"))
        self.assertEqual(line["amount_basis"], NOT_STATED)
        self.assertEqual((order["total"], order["sage_total"], order["portal_total"]),
                         (Decimal("56.50"), Decimal("56.50"), None))

    def test_a_system_stating_no_outstanding_figure_is_null_never_zero(self):
        rd = _sage_order(complete=False)
        po = rd._records["PurchaseOrder"][f"PurchaseOrder:{HEAD}:1"]
        line = rd._records["PurchaseOrderLine"][f"PurchaseOrderLine:{DETAIL}:1"]
        for rec in (po, line):
            del rec.cells["outstanding_cost"]
        del po.cells["received_cost"]
        order, row = _built(rd)
        self.assertEqual((order["outstanding"], order["outstanding_currency"],
                          order["received_value"], row["outstanding"]), (None, None, None, None))

    def test_the_versions_moved_with_the_output(self):
        self.assertGreaterEqual(bv.VIEWS["purchase_orders"].version, 24)
        self.assertGreaterEqual(bv.VIEWS["purchase_order_lines"].version, 15)


class OutstandingReconcile(unittest.TestCase):
    def test_orders_off_their_lines_and_stated_lines_with_no_price_are_counted(self):
        _got, rules = run_rules(answers={"po_stated_unpriced": [(36000, 11)],
                                         "po_outstanding": [(5329, 3)]})
        self.assertEqual((rules["po_outstanding.stated_line_unpriced"]["count"],
                          rules["po_outstanding.stated_line_unpriced"]["of"]), (11, 36000))
        self.assertEqual((rules["po_outstanding.header_vs_lines"]["count"],
                          rules["po_outstanding.header_vs_lines"]["of"]), (3, 5329))

    def test_a_healthy_night_counts_nothing(self):
        _got, rules = run_rules()
        self.assertEqual(rules["po_outstanding.header_vs_lines"]["count"], 0)
        self.assertEqual(rules["po_outstanding.stated_line_unpriced"]["count"], 0)


if __name__ == "__main__":
    unittest.main()
