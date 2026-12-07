"""A receipt that names no purchase order itself reaches the one order its own lines were
received against (``receipts.po_handle``: ReceiptLine.receives_line, then PurchaseOrderLine.
line_of), and none when its lines name two orders' lines or the receipt itself names two
orders (a disagreeing source states nothing). Evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import unittest

from operating.pg import business_views as bv
from operating.pg import business_views_supply as bvs
from operating.tests.test_business_views_data_integrity import _FakeReader, _cell, _rec

AS_OF = dt.date(2026, 12, 7)
FM_R, FM_RL = "portal.fm_receipt", "portal.fm_receipt_raw_material"
FM_PO, FM_POL = "portal.fm_generated_purchase_order", "portal.fm_generated_purchase_order_item"


class _Reader(_FakeReader):
    """The isolated reader, taking the receipts view's ``include_empty`` (every line held)."""

    def records(self, object_type, props=None, include_empty=False):
        return super().records(object_type, props)


class _FakeRead:
    need = None
    promise = None
    status = type("S", (), {"cls": "closed", "reason": None, "code": None})()


def _world():
    """Orders 1 and 2 (one line each). Receipt 1's two lines name order 1's line; receipt 2's
    lines name a line of each order; receipt 3 names both orders itself, its line order 1's."""
    pos = {n: _rec(f"PurchaseOrder:{FM_PO}:{n}", "PurchaseOrder", FM_PO,
                   {"po_number": _cell(f"PO{n}")}) for n in (1, 2)}
    pols = {n: _rec(f"PurchaseOrderLine:{FM_POL}:{n}", "PurchaseOrderLine", FM_POL, {})
            for n in (1, 2)}
    rcpts = {n: _rec(f"Receipt:{FM_R}:{n}", "Receipt", FM_R, {"fm_status": _cell("Received")})
             for n in (1, 2, 3)}
    lines = {n: _rec(f"ReceiptLine:{FM_RL}:{n}", "ReceiptLine", FM_RL, {
        "received_quantity": _cell("1")}) for n in (1, 2, 3, 4, 5)}
    of_receipt = {1: 1, 2: 1, 3: 2, 4: 2, 5: 3}
    of_pol = {1: 1, 2: 1, 3: 1, 4: 2, 5: 1}
    links = {
        "ReceiptLine.line_of": {lines[n].object_id: [(rcpts[r].object_id, "[]")]
                                for n, r in of_receipt.items()},
        "ReceiptLine.receives_line": {lines[n].object_id: [(pols[p].object_id, "[]")]
                                      for n, p in of_pol.items()},
        "PurchaseOrderLine.line_of": {pols[n].object_id: [(pos[n].object_id, "[]")]
                                      for n in (1, 2)},
        "Receipt.receives": {rcpts[3].object_id: [(pos[1].object_id, "[]"),
                                                  (pos[2].object_id, "[]")]},
    }
    rd = _Reader({"Receipt": {r.object_id: r for r in rcpts.values()},
                      "ReceiptLine": {r.object_id: r for r in lines.values()},
                      "PurchaseOrder": {r.object_id: r for r in pos.values()},
                      "PurchaseOrderLine": {r.object_id: r for r in pols.values()}}, links)
    rd._memos["purchase_orders"] = {"orders": {
        p.object_id: bvs.Purchase(bv.Thing([p]), _FakeRead(), None, None, None, set(), [],
                                  bvs.Sources(), {}) for p in pos.values()}}
    handles = {bv._rep_handle(p): n for n, p in pos.items()}
    return rd, rcpts, handles


class ReceiptsPoOfLines(unittest.TestCase):
    def setUp(self):
        rd, rcpts, self.handles = _world()
        self.rows = {r.objects[0]: r.values for r in bv.VIEWS["receipts"].build(rd, AS_OF)}
        self.rcpts = rcpts

    def po_of(self, n):
        return self.handles.get(self.rows[self.rcpts[n].object_id]["po_handle"])

    def test_a_receipt_naming_no_order_reaches_the_one_its_lines_were_received_against(self):
        self.assertEqual(self.po_of(1), 1)
        self.assertEqual(self.rows[self.rcpts[1].object_id]["po_number"], "PO1")

    def test_lines_naming_two_orders_name_none(self):
        self.assertIsNone(self.po_of(2))

    def test_a_receipt_naming_two_orders_itself_is_not_settled_by_its_lines(self):
        self.assertIsNone(self.po_of(3))

    def test_the_version_moved_with_the_output(self):
        self.assertGreaterEqual(bv.VIEWS["receipts"].version, 5)


if __name__ == "__main__":
    unittest.main()
