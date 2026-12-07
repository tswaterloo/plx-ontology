"""The readers of a purchase order line's figures take them from the line definition
(``operating.pg.po_line_reads``), not from the typed line's raw fields: the unit-cost-jump alert,
the stock-out alert's inbound supply, the billed-but-not-received alert and the promise date's
supply (``autopilot_handlers.supply_flows``).

The definition is stood in for by ``po_line_world`` (a fixture store holds no views); a case states
otherwise than the raw record as the views do (an unverified migrated line has no price, a mirrored
line's raw received of 0 is not what was received, an order the definition calls closed supplies
nothing, a received figure not stated is unknown). SYNTHETIC rows only; evidence label:
isolated-fixture."""
from __future__ import annotations

import unittest

from operating import autopilot_queue
from operating import proactive_business as pb
from operating.tests import po_line_world
from operating.tests.test_autopilot import Fixture
from operating.tests.test_briefing import Case, po_with
from operating.tests.test_proactive_business import (BusinessAlerts, cost_line, item,
                                                     purchase, sales_order)
from operating.tests.test_proactive_engine import World

UNVERIFIED = {"unit_price": None, "amount_basis": "migrated_unverified"}


def line_of(w: World, order: str) -> str:
    """The one purchase order line linked to ``order``."""
    (found,) = [l["from_object"] for l in w.rows["links"]
                if l["link_type"] == "PurchaseOrderLine.line_of" and l["to_object"] == order]
    return found


class CostAndSupply(BusinessAlerts):
    def history(self, w: World, latest: str = "15") -> tuple[str, str]:
        p = w.obj("Product", {"code": "SYNTH-ITEM"}, audience="api:items")
        for cost, day in (("10", "2026-03-01"), ("11", "2026-05-01"), ("9", "2026-07-01")):
            cost_line(w, p, cost, day)
        return p, cost_line(w, p, latest, "2026-10-10")

    def test_an_unverified_line_is_not_a_unit_cost_jump(self):
        w = World()
        _p, latest = self.history(w)
        po_line_world.patch(self, {line_of(w, latest): UNVERIFIED})
        self.run_rules(w)
        self.assertEqual(self.kinds(pb.COST_JUMP), [])

    def test_the_cost_is_the_definitions_not_the_raw_field(self):
        w = World()
        p, latest = self.history(w)                      # the raw latest cost is 15 (+50%)
        po_line_world.patch(self, {line_of(w, latest): {"unit_price": "20"}})
        self.run_rules(w)
        (gap,) = self.kinds(pb.COST_JUMP)
        self.assertEqual(gap["object_id"], p)
        self.assertIn("Unit cost up 100%: 20 CAD/kg", gap["summary"])

    # ------------------------------------------------------------------ inbound supply

    def short_item(self, w: World, **po) -> str:
        p = item(w, ("100",))
        sales_order(w, p, "150", "2026-10-25")           # 50 kg beyond on hand
        purchase(w, p, "100", expected="2026-10-20", **po)
        return p

    def test_an_open_order_covers_the_shortfall(self):
        w = World()
        self.short_item(w)
        self.run_rules(w)
        self.assertEqual(self.kinds(pb.STOCK_OUT), [])

    def test_a_mirrored_order_with_a_seeded_zero_received_is_not_nothing_received(self):
        w = World()
        p = self.short_item(w)                           # raw received 0 of 100: all still due
        (order,) = [o["object_id"] for o in w.rows["objects"] if o["object_type"] == "PurchaseOrder"]
        po_line_world.patch(self, {line_of(w, order): {"received_quantity": "100"}})
        self.run_rules(w)
        (gap,) = self.kinds(pb.STOCK_OUT)
        self.assertEqual(gap["object_id"], p)
        self.assertIn("50 kg short", gap["summary"])

    def test_an_order_closed_by_the_definition_is_not_open_supply(self):
        w = World()
        p = self.short_item(w)                           # its header word says Pending
        (order,) = [o["object_id"] for o in w.rows["objects"] if o["object_type"] == "PurchaseOrder"]
        po_line_world.patch(self, {line_of(w, order): {"po_status": "closed"}})
        self.run_rules(w)
        (gap,) = self.kinds(pb.STOCK_OUT)
        self.assertEqual(gap["object_id"], p)

    def test_a_line_the_definition_does_not_state_makes_the_item_not_evaluated(self):
        w = World()
        self.short_item(w)
        (order,) = [o["object_id"] for o in w.rows["objects"] if o["object_type"] == "PurchaseOrder"]
        po_line_world.patch(self, {line_of(w, order): None})
        summary = self.run_rules(w)
        self.assertEqual(self.kinds(pb.STOCK_OUT), [])
        self.assertEqual(summary["not_evaluated"][pb.STOCK_OUT], {"quantity_unknown": 1})


class BilledNotReceived(Case):
    def mismatch(self, received_raw: str, states: dict | None = {}) -> list[dict]:
        w = World()
        order = po_with(w)
        thing = w.obj("Product", {})
        line = w.obj("PurchaseOrderLine", {"received_quantity": (received_raw, "ea", "received")})
        w.link("PurchaseOrderLine.line_of", line, order)
        w.link("PurchaseOrderLine.for_item", line, thing)
        invoice = w.obj("PurchaseInvoice", {"status": "Open"})
        w.link("PurchaseInvoice.invoices", invoice, order)
        billed = w.obj("PurchaseInvoiceLine", {"invoiced_quantity": ("8", "ea", "invoiced")})
        w.link("PurchaseInvoiceLine.line_of", billed, invoice)
        w.link("PurchaseInvoiceLine.for_item", billed, thing)
        po_line_world.patch(self, {line: states})
        self.run_engine(w)
        # the kind is one the alert registry keeps off: read as found
        return self.events(include_off=True).get("invoice_quantity_mismatch", [])

    def test_billed_above_the_definitions_received_fires(self):
        found = self.mismatch("5")
        self.assertEqual(len(found), 1)
        self.assertIn("Invoiced 8 ea of an item, received 5 ea", found[0]["summary"])

    def test_a_seeded_zero_raw_received_does_not_fire_when_the_definition_says_received(self):
        found = self.mismatch("0", {"received_quantity": "8"})
        self.assertEqual(found, [])

    def test_a_received_figure_the_definition_does_not_state_is_unknown_so_nothing_fires(self):
        self.assertEqual(self.mismatch("5", {"received_quantity": None}), [])

    def test_a_line_the_definition_does_not_state_is_unknown_so_nothing_fires(self):
        self.assertEqual(self.mismatch("5", None), [])


class PromiseDate(Fixture):
    def setup_order(self) -> tuple[str, str]:
        order = self.w.obj("SalesOrder", {"order_number": "SO-8002", "status": "Open"})
        thing = self.w.obj("Product", {"code": "SYN-3", "quantity_on_hand": ("0", "EA")})
        line = self.w.obj("SalesOrderLine", {"outstanding_quantity": "5", "uom": "EA"})
        self.w.link(autopilot_queue.SO_LINE_OF, line, order)
        self.w.link(autopilot_queue.SO_LINE_ITEM, line, thing)
        self.pol = self.w.obj("PurchaseOrderLine", {"ordered_quantity": ("10", "EA"),
                                                    "received_quantity": "0",
                                                    "bc_expected_receipt_date": "2026-10-25"})
        self.w.link(autopilot_queue.PO_LINE_ITEM, self.pol, thing)
        return order, thing

    def test_an_open_line_supplies_on_its_expected_date(self):
        order, _thing = self.setup_order()
        self.assertEqual(self.availability(order)["date"], "2026-10-25")

    def test_a_line_of_an_order_the_definition_calls_closed_supplies_nothing(self):
        order, _thing = self.setup_order()
        po_line_world.patch(self, {self.pol: {"po_status": "closed"}})
        got = self.availability(order)
        self.assertIsNone(got["date"])
        self.assertEqual(got["unknown_reasons"], {"supply_short": 1})

    def test_a_seeded_zero_received_is_not_what_was_received(self):
        order, _thing = self.setup_order()               # raw received 0 of 10
        po_line_world.patch(self, {self.pol: {"received_quantity": "10"}})
        self.assertIsNone(self.availability(order)["date"])

    def test_a_line_the_definition_does_not_state_leaves_the_promise_unknown(self):
        order, _thing = self.setup_order()
        po_line_world.patch(self, {self.pol: None})
        got = self.availability(order)
        self.assertIsNone(got["date"])
        self.assertEqual(got["unknown_reasons"], {"supply_not_stated": 1})


if __name__ == "__main__":
    unittest.main()
