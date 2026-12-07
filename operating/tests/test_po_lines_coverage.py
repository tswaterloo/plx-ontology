"""Every real PO line a source states is on ``purchase_order_lines`` once.

An order shows the lines of its carrier copy; a line another copy holds of a product the
carrier has no line of (a FileMaker order with more items than the Portal's migrated copy) is
a real line the view used to leave out. It is added once, priced from the origin system's own
item cost (``amount_basis`` origin_item_cost) and counted in the order's ``line_count`` and
``lines_total``; a twin of a carrier line never is."""
from __future__ import annotations

import datetime as dt
import unittest
from decimal import Decimal

from operating.pg import business_views as bv
from operating.pg import business_views_supply as bvs
from operating.pg.business_views_supply_lines import add_uncarried_lines
from operating.pg.business_views_supply_pricing import ORIGIN_PRICED, STATED, line_money
from operating.tests.test_business_views_data_integrity import _FakeReader, _cell, _rec

AS_OF = dt.date(2026, 11, 28)
FM = "portal.fm_generated_purchase_order_item"


class _FakeRead:
    need = None
    promise = None
    status = type("S", (), {"cls": "open", "reason": None})()


def _money(value: str, currency: str = "CAD") -> bv.Cell:
    return _cell(value, num=Decimal(value), currency=currency)


def _order(*, carrier_product: bool = True, fm_has_carrier_product: bool = True):
    """A Portal copy holding one line (product A, 10 at 5.00) and a FileMaker copy of the same
    order holding that line's twin (A) and a line of product B (5 at item cost 12.00)."""
    sup = _rec("Supplier:portal.app_supplier:1", "Supplier", "portal.app_supplier",
               {"name": _cell("ChemCo"), "code": _cell("V-CHEM")})
    prod_a = _rec("Product:portal.app_product:1", "Product", "portal.app_product",
                  {"name": _cell("Glycerin"), "code": _cell("RM-A")})
    prod_b = _rec("Product:portal.app_product:2", "Product", "portal.app_product",
                  {"name": _cell("Lye"), "code": _cell("RM-B")})
    portal = _rec("PurchaseOrder:portal.app_purchase_order:1", "PurchaseOrder",
                  "portal.app_purchase_order", {"po_number": _cell("PO-1"),
                                                "currency": _cell("CAD"),
                                                "status": _cell("Pending")})
    fm_po = _rec("PurchaseOrder:portal.fm_generated_purchase_order:1", "PurchaseOrder",
                 "portal.fm_generated_purchase_order", {"po_number": _cell("PO-1"),
                                                        "currency": _cell("CAD")})
    own = _rec("PurchaseOrderLine:portal.app_purchase_order_line:1", "PurchaseOrderLine",
               "portal.app_purchase_order_line", {
                   "ordered_quantity": _cell("10", num=Decimal("10")),
                   "unit_price": _money("5.00"), "line_total": _money("50.00")})
    twin = _rec(f"PurchaseOrderLine:{FM}:1", "PurchaseOrderLine", FM, {
        "ordered_quantity": _cell("10", num=Decimal("10")), "fm_item_cost": _money("5.00")})
    extra = _rec(f"PurchaseOrderLine:{FM}:2", "PurchaseOrderLine", FM, {
        "ordered_quantity": _cell("5", num=Decimal("5")), "fm_item_cost": _money("12.00")})
    other = _rec(f"PurchaseOrderLine:{FM}:3", "PurchaseOrderLine", FM, {
        "ordered_quantity": _cell("2", num=Decimal("2")), "fm_item_cost": _money("7.00")})
    fm_lines = [twin, extra] if fm_has_carrier_product else [other, extra]
    purchase = bvs.Purchase(
        bv.Thing([portal, fm_po]), _FakeRead(), "unknown", "no_requested_date", None, set(),
        [(own.object_id, "[]")], bvs.Sources(), {}, carrier=portal.object_id,
        copy_lines={portal.object_id: [(own.object_id, "[]")],
                    fm_po.object_id: [(ln.object_id, "[]") for ln in fm_lines]})
    items = {own.object_id: [(prod_a.object_id, "[]")] if carrier_product else [],
             twin.object_id: [(prod_a.object_id, "[]")],
             extra.object_id: [(prod_b.object_id, "[]")],
             other.object_id: [(prod_b.object_id, "[]")]}
    rd = _FakeReader(
        {"Supplier": {sup.object_id: sup},
         "Product": {prod_a.object_id: prod_a, prod_b.object_id: prod_b},
         "PurchaseOrder": {portal.object_id: portal, fm_po.object_id: fm_po},
         "PurchaseOrderLine": {r.object_id: r for r in (own, twin, extra, other)}},
        {"PurchaseOrder.ordered_from": {portal.object_id: [(sup.object_id, "[]")],
                                        fm_po.object_id: [(sup.object_id, "[]")]},
         "PurchaseOrderLine.for_item": items})
    rd._memos["purchase_orders"] = {"orders": {portal.object_id: purchase}}
    return rd, purchase, {"own": own, "twin": twin, "extra": extra, "other": other}


def _lines(rd):
    return {r.objects[0]: r for r in bv.VIEWS["purchase_order_lines"].build(rd, AS_OF)}


class PoLinesCoverage(unittest.TestCase):
    def test_a_line_of_a_product_the_carrier_lacks_appears_once_priced_by_item_cost(self):
        rd, _po, recs = _order()
        shown = _lines(rd)
        self.assertEqual(sorted(shown), sorted([recs["own"].object_id,
                                                recs["extra"].object_id]))
        extra = shown[recs["extra"].object_id].values
        self.assertEqual((extra["ordered_quantity"], extra["unit_price"], extra["line_total"],
                          extra["amount_basis"]),
                         (Decimal("5"), Decimal("12.00"), Decimal("60.00"), ORIGIN_PRICED))
        self.assertEqual(shown[recs["own"].object_id].values["amount_basis"], STATED)

    def test_the_orders_count_and_total_include_it_and_its_twin_is_not_counted(self):
        rd, _po, _recs = _order()
        row = next(iter(bv.VIEWS["purchase_orders"].build(rd, AS_OF)))
        self.assertEqual(row.values["line_count"], 2)
        self.assertEqual(row.values["lines_total"], Decimal("110.00"))

    def test_building_twice_never_adds_a_line_twice(self):
        rd, po, recs = _order()
        self.assertEqual(len(_lines(rd)), 2)
        products, pthings = bvs.product_things(rd)
        for_item = rd.linked("PurchaseOrderLine.for_item", rd.records("PurchaseOrderLine"),
                             products)
        again = add_uncarried_lines({"orders": {"po": po}}, rd.records("PurchaseOrderLine"),
                                    for_item, pthings)
        self.assertEqual(again, 0)
        self.assertEqual([ln for ln, _m in po.lines].count(recs["extra"].object_id), 1)

    def test_no_line_is_added_when_a_carrier_line_may_be_the_twin_of_any(self):
        """A carrier line of no one product could be a copy's twin: nothing is added, never
        a line twice."""
        rd, _po, recs = _order(carrier_product=False)
        self.assertEqual(sorted(_lines(rd)), [recs["own"].object_id])

    def test_no_line_is_added_when_the_copy_does_not_hold_every_carrier_line(self):
        """The copy names its products differently (no pairing proves a twin): its lines stay
        out of the order rather than double it."""
        rd, _po, recs = _order(fm_has_carrier_product=False)
        self.assertEqual(sorted(_lines(rd)), [recs["own"].object_id])

    def test_a_filemaker_lines_own_item_cost_is_its_basis_and_others_stay_stated(self):
        fm = _rec(f"PurchaseOrderLine:{FM}:9", "PurchaseOrderLine", FM, {
            "ordered_quantity": _cell("3", num=Decimal("3")),
            "fm_item_cost": _money("4.00")})
        up, lt, basis = line_money(fm, None)
        self.assertEqual((up.num, lt.num, basis), (Decimal("4.00"), Decimal("12.00"),
                                                   ORIGIN_PRICED))
        bc = _rec("PurchaseOrderLine:bc.purchase_order_lines:9", "PurchaseOrderLine",
                  "bc.purchase_order_lines", {
                      "ordered_quantity": _cell("3", num=Decimal("3")),
                      "bc_direct_unit_cost": _money("4.00"),
                      "bc_amount_excluding_tax": _money("12.00")})
        self.assertEqual(line_money(bc, None)[2], STATED)

    def test_view_versions_moved_with_the_output(self):
        self.assertGreaterEqual(bv.VIEWS["purchase_order_lines"].version, 14)
        self.assertGreaterEqual(bv.VIEWS["purchase_orders"].version, 15)


if __name__ == "__main__":
    unittest.main()
