"""Landed cost goods rest on the price the purchase order line definition states.

``plan_run`` takes ``line_prices`` (``operating.pg.po_line_reads.stated``): a line the definition
leaves unpriced (a migrated copy no origin line checks) has no goods cost, named UNPRICED_LINE,
never 0 and never the typed object's raw ``unit_price``; a priced line is priced from the
definition's figure and cites the view cell the reader returned.
Evidence label: isolated-fixture (synthetic rows, never live PLX data).
"""

from __future__ import annotations

import json
import unittest

from operating import landed_cost as lc
from operating.tests import test_landed_cost_estimate as est

CELL = "view://purchase_order_lines/cell-{n}"


def _stated(price, n, currency="USD"):
    """One reader row, as ``po_line_reads.stated`` returns it."""
    return {"unit_price": price, "currency": currency, "handles": {"unit_price": CELL.format(n=n)}}


def run(lines, definition, resolved=None):
    """``est.plan`` with typed price entries named as the engine's are and ``line_prices``."""
    original = lc.plan_run

    def with_definition(args, evidence, *a, **k):
        for entry in evidence["unit_price"]:
            entry["property"] = "unit_price"
        typed = k["resolver"]
        # a stated cell is a handle of the cell's own row: the claim reader resolves it
        k["resolver"] = lambda h, actor: (resolved.append(h) if resolved is not None else None) or (
            {"unit_price": next(r["unit_price"] for r in definition.values()
                                if r["handles"]["unit_price"] == h)}
            if h.startswith("view://") else typed(h, actor))
        return original(args, evidence, *a, **k,
                        line_prices=lambda ids: {o: definition[o] for o in ids if o in definition})
    lc.plan_run = with_definition
    try:
        return est.plan(lines)
    finally:
        lc.plan_run = original


class LineDefinitionPricesGoods(unittest.TestCase):
    def test_a_line_the_definition_leaves_unpriced_has_no_goods_cost_and_no_raw_price(self):
        out = run([("7.77", "10", "0")], {
            "PurchaseOrderLine:1": {"unit_price": None, "currency": "USD",
                                    "handles": {"unit_price": None}}})
        line = out["by_name"]["landed_cost_estimate_line_1"]
        self.assertIsNone(line["value"])
        gaps = [g for g in out["gaps"] if g["reason"] == "unpriced_line"]
        self.assertTrue(gaps, out["gaps"])
        self.assertIn("goods cost is not stated", gaps[0]["detail"])
        self.assertIn("unpriced_line", out["reasons"])
        shown = json.dumps([e for e in out["entries"]])
        self.assertNotIn("7.77", shown)
        self.assertIsNone(out["by_name"]["landed_cost_estimate"]["value"])

    def test_a_line_with_no_readable_row_is_unpriced_too(self):
        out = run([("7.77", "10", "0")], {})
        self.assertIsNone(out["by_name"]["landed_cost_estimate_line_1"]["value"])
        self.assertTrue([g for g in out["gaps"] if g["reason"] == "unpriced_line"])

    def test_a_priced_line_uses_the_definitions_price_and_cites_the_view_cell(self):
        # the typed object says 6.4321, the definition 2.50: the definition's figure is used
        resolved: list = []
        out = run([("6.4321", "10", "0")], {"PurchaseOrderLine:1": _stated("2.5", 1)}, resolved)
        line = out["by_name"]["landed_cost_estimate_line_1"]
        # (10 x 2.5 goods + 100 freight + 6.5% default duty on goods) / 10
        self.assertEqual(line["value"], "12.6625")
        self.assertNotIn("unpriced_line", out["reasons"])
        # the engine re-read the price at the view cell
        self.assertIn(CELL.format(n=1), resolved)
        self.assertNotIn("6.4321", json.dumps(line))

    def test_without_the_reader_the_typed_price_stands(self):
        out = est.plan([("3.00", "10", "0")])
        self.assertEqual(out["by_name"]["landed_cost_estimate_line_1"]["value"], "13.195")


class RawPriceNeverReachesTheAnswer(unittest.TestCase):
    """Through the real investigate path (a canned host): the typed object's own unit price is
    not in the final answer when the definition does not state it, or states another figure."""

    def answer(self, definition):
        from ontology.types import Actor
        from operating import ontology_tools_investigate as oi
        from tests import test_investigate_landed_cost as world
        host = world.CannedHostTests("table")

        def prices(ids):
            if isinstance(definition, Exception):
                raise definition
            return {o: r for o, r in definition.items() if o in ids}
        tools = oi.InvestigateTools(host.table(), rows=host.rows, scope=host.scope,
                                    line_prices=prices)
        result = tools.call("plx.investigate", {"family": "landed_cost", "root": host.PO,
                                                "as_known_at": world.AT},
                            Actor("plx", frozenset({"x"})))
        return host, result

    def shown(self, host, result):
        price = [e for e in result["answer"] if e.get("property") == "unit_price"]
        self.assertTrue(price, "the entry stays")
        for e in price:
            self.assertIsNone(e["value"])
            self.assertNotIn("citation", e)
        self.assertTrue([e for e in result["answer"] if e.get("object_id") == host.LINE
                         and e.get("property") == "ordered_quantity"], "the line record stays")
        self.assertNotIn('"2.5"', json.dumps(result))

    def test_an_unstated_line_shows_no_typed_price_and_names_why(self):
        host, result = self.answer({})
        self.shown(host, result)
        self.assertTrue([g for g in result["gaps"] if g["reason"] == "unpriced_line"])

    def test_a_line_stated_differently_shows_only_the_definitions_price(self):
        host, result = self.answer({
            world_line(): _stated("4", 1)})
        self.shown(host, result)

    def test_an_unreadable_definition_is_named_not_read_as_no_price(self):
        host, result = self.answer(RuntimeError("down"))
        self.shown(host, result)
        self.assertIn("po_line_definition_unreadable", {g["reason"] for g in result["gaps"]})


def world_line():
    from tests import test_investigate_landed_cost as world
    return world.CannedHostTests.LINE


if __name__ == "__main__":
    unittest.main()
