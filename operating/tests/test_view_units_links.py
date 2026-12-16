"""Contract C4 (every quantity has a stated unit) and C6 (links are declared and their coverage
tracked): the rules on the registry, the readings ``column_health`` keeps, and the
``link_coverage`` alarm. Evidence: isolated-fixture."""
from __future__ import annotations

import importlib
import pkgutil
import unittest
from unittest import mock

import operating.pg as pg_pkg
from operating.pg import business_views as bv
from operating.pg import business_views_links as links
from operating.pg import business_views_units as units


def _views() -> dict:
    for m in pkgutil.iter_modules(pg_pkg.__path__):
        if m.name.startswith("business_views"):
            importlib.import_module(f"operating.pg.{m.name}")
    return bv.VIEWS


def _columns(v) -> list[tuple[str, str]]:
    return [(c.name, "numeric" if c.kind == "numeric" else "text" if c.kind == "text"
             else c.kind) for c in v.cols]


class EveryQuantityHasAUnit(unittest.TestCase):
    def test_no_registered_view_has_a_quantity_without_a_unit_or_a_reason(self):
        found = 0
        for name, v in _views().items():
            got = units.pairing(name, _columns(v))
            found += len(got)
            self.assertEqual(units.gaps(name, _columns(v)), [], name)
        self.assertGreater(found, 40)

    def test_the_census_example_is_declared_unknown_with_a_reason(self):
        v = _views()["assembly_orders"]
        how, reason = units.pairing("assembly_orders", _columns(v))["expected_quantity"]
        self.assertEqual(how, units.UNKNOWN)
        self.assertGreaterEqual(len(reason), units.MIN_WHY)

    def test_resolved_c4_units_and_remaining_honest_unknowns(self):
        views = _views()
        # batch_materials inferred fixed kg with census evidence
        bm = units.pairing("batch_materials", _columns(views["batch_materials"]))
        for col in ("planned_quantity", "actual_quantity", "variance"):
            how, spec = bm[col]
            self.assertEqual(how, units.FIXED, col)
            self.assertEqual((spec.unit, spec.basis), ("kg", "inferred"))
            self.assertGreaterEqual(len(spec.signal), units.MIN_WHY)
        # sibling unit columns carried on sales_history, stock_monthly, stock_movements, finished_products
        self.assertEqual(
            units.pairing("sales_history", _columns(views["sales_history"]))["quantity_sold"],
            (units.SIBLING, "unit"))
        self.assertEqual(
            units.pairing("stock_movements", _columns(views["stock_movements"]))["quantity"],
            (units.SIBLING, "unit"))
        self.assertEqual(
            units.pairing("finished_products", _columns(views["finished_products"]))["min_inventory"],
            (units.SIBLING, "min_inventory_unit"))
        sm = units.pairing("stock_monthly", _columns(views["stock_monthly"]))
        self.assertEqual(len(sm), 10)
        self.assertTrue(all(v == (units.SIBLING, "unit") for v in sm.values()))
        # only the genuinely unitless columns remain declared unknown (assembly_orders'
        # per-system copies carry their system's truth: FileMaker bare numbers, the Portal
        # yield whose uom is its quantity's, not shown to be the yield's)
        unknowns = sorted(
            (name, col)
            for name, v in views.items()
            for col, (how, _d) in units.pairing(name, _columns(v)).items()
            if how == units.UNKNOWN)
        self.assertEqual(unknowns, [
            ("assembly_orders", "expected_quantity"),
            ("assembly_orders", "filemaker_expected_quantity"),
            ("assembly_orders", "filemaker_final_quantity"),
            ("assembly_orders", "portal_expected_quantity"),
            ("assembly_orders", "portal_final_quantity"),
            ("assembly_orders", "sample_quantity"),
            ("projects", "moq"),
            ("receipts", "total_received_qty")])

    def test_a_sibling_unit_column_pairs_by_convention_and_by_declaration(self):
        got = units.pairing("sales_order_lines", [("ordered_quantity", "numeric"),
                                                  ("uom", "text")])
        self.assertEqual(got["ordered_quantity"], (units.SIBLING, "uom"))
        cols = [("quantity", "numeric"), ("quantity_unit", "text")]
        self.assertEqual(units.pairing("a_new_view", cols)["quantity"],
                         (units.SIBLING, "quantity_unit"))

    def test_an_unpaired_quantity_is_a_gap_a_new_view_cannot_add_silently(self):
        cols = [("expected_qty", "numeric"), ("on_hand", "numeric"), ("name", "text"),
                ("received_lots", "integer"), ("margin_pct", "numeric")]
        self.assertEqual(units.gaps("a_new_view", cols), ["expected_qty", "on_hand"])

    def test_a_declaration_with_no_sibling_or_no_evidence_is_still_a_gap(self):
        view = "a_new_view"
        cols = [("on_hand", "numeric"), ("uom", "numeric"), ("quantity", "numeric"),
                ("received", "numeric")]
        try:
            units.UNITS[view] = {"on_hand": "uom", "quantity": units.FixedUnit(
                "kg", "inferred", "x"), "received": units.UnknownUnit("n/a")}
            self.assertEqual(units.gaps(view, cols), ["on_hand", "quantity", "received"])
            units.UNITS[view] = {"quantity": units.FixedUnit(
                "kg", "inferred", "every line of this source that states one states kg")}
            self.assertEqual(units.pairing(view, cols[2:3])["quantity"][0], units.FIXED)
        finally:
            units.UNITS.pop(view, None)

    def test_declarations_name_columns_their_views_have(self):
        views = _views()
        for name, decl in units.UNITS.items():
            self.assertIn(name, views)
            have = dict(_columns(views[name]))
            for col, spec in decl.items():
                self.assertIn(col, have, (name, col))
                if isinstance(spec, str):
                    self.assertEqual(have.get(spec), "text", (name, col, spec))

    def test_the_unit_reading_is_the_share_of_quantities_stating_a_unit(self):
        got = units.unit_reading(units.SIBLING, "uom", 10, 7)
        self.assertEqual(got["fill"], 0.7)
        self.assertEqual(got["top_values"]["unit_rows"], 7)
        self.assertIsNone(units.unit_reading(units.UNKNOWN, "why")["fill"])


class MoneyIsNeverAQuantity(unittest.TestCase):
    def test_live_style_types_with_every_column_numeric_leave_money_out(self):
        from operating.pg import column_health as ch
        views = _views()
        found, money = 0, 0
        for name, v in views.items():
            live = [(c.name, "numeric") for c in v.cols]   # the database types money as numeric
            got = units.pairing(name, ch.typed(name, live))
            kinds = {c.name: c.kind for c in v.cols}
            found += len(got)
            for col in got:
                self.assertNotIn(kinds[col], ("money", "currency"), (name, col))
            money += sum(1 for k in kinds.values() if k == "money")
            self.assertEqual([c for c, (h, _d) in got.items() if h == units.NONE], [], name)
        self.assertGreater(money, 20)
        # 56 + assembly_orders' four per-system quantities (filemaker_/portal_ expected and
        # final quantity, landed with each system's own values 12-14)
        self.assertEqual(found, 60)
        invoices = ch.typed("sales_invoices", [("remaining", "numeric"), ("subtotal", "numeric")])
        self.assertEqual(units.pairing("sales_invoices", invoices), {})


class EveryLinkIsDeclared(unittest.TestCase):
    def test_every_handle_column_is_a_declared_link_to_a_registered_view(self):
        views, seen = _views(), 0
        for name, v in views.items():
            cols = _columns(v)
            self.assertEqual(links.undeclared_links(cols, name), [], name)
            for col, target in links.links_of(cols, name).items():
                self.assertIn(target, views, (name, col))
                seen += 1
        self.assertGreater(seen, 60)

    def test_the_main_links_are_declared(self):
        got = links.links_of(_columns(_views()["sales_invoices"]))
        self.assertEqual(got["customer_handle"], "customers")
        self.assertEqual(got["order_handle"], "sales_orders")
        self.assertEqual(links.links_of(_columns(_views()["receipt_lines"]))["lot_handle"],
                         "lots")

    def test_one_name_can_target_another_view_in_one_view_only(self):
        cols = [("order_handle", "text")]
        self.assertEqual(links.links_of(cols, "freight_bills"), {"order_handle": "sales_orders"})
        self.assertEqual(links.links_of(cols, "stock_history"), {"order_handle": "batches"})
        self.assertEqual(links.links_of(cols), {"order_handle": "sales_orders"})

    def test_an_undeclared_handle_column_is_found(self):
        self.assertEqual(links.undeclared_links([("widget_handle", "text"), ("handle", "text"),
                                                 ("customer_handle", "text"),
                                                 ("order_handles", "list")]),
                         ["widget_handle"])

    def test_a_reading_is_the_two_shares_and_a_drop_is_more_than_the_threshold(self):
        r = links.link_reading(100, 80, 60, {"non_null": 0.9, "match": 0.78})
        self.assertEqual((r["fill"], r["top_share"]), (0.8, 0.75))
        self.assertEqual(links.link_drops(r["top_values"], r["fill"], r["top_share"]),
                         ["non_null"])   # match 0.78 -> 0.75 is within the threshold
        self.assertEqual(links.link_drops({"previous": {"non_null": 0.8, "match": 0.8}},
                                          0.79, 0.7), ["match"])
        self.assertEqual(links.link_drops(None, 0.1, 0.1), [])


class ReadingsAndTheAlarm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from operating.tests import test_view_contract as tvc
        tvc.ContractOnTheFixture.setUpClass.__func__(cls)

    def test_measure_keeps_unit_and_link_rows_and_the_previous_reading(self):
        import psycopg
        from operating.pg import column_health as ch
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("DELETE FROM biz.column_health WHERE view = 'sales_order_lines'")
            ch.measure(c, "biz", ["sales_order_lines"], [])
            rows = {r["column"]: r for r in ch.read(c, "biz", "sales_order_lines")}
            unit = rows["(unit) ordered_quantity"]
            self.assertEqual(unit["kind"], "unit")
            self.assertEqual(unit["top_values"]["unit_column"], "uom")
            link = rows["(link) customer_handle -> customers"]
            self.assertEqual(link["kind"], "link")
            tv = link["top_values"]
            self.assertIsNone(tv["previous"])
            self.assertEqual(link["fill"], tv["linked"] / tv["rows"])
            self.assertLessEqual(tv["matched"], tv["linked"])
            c.execute("UPDATE biz.column_health SET fill = 1.0 WHERE view = 'sales_order_lines' "
                      "AND \"column\" = '(link) customer_handle -> customers'")
            ch.measure(c, "biz", ["sales_order_lines"], [])
            again = {r["column"]: r for r in ch.read(c, "biz", "sales_order_lines")}
            tv2 = again["(link) customer_handle -> customers"]["top_values"]
            self.assertEqual(tv2["previous"]["non_null"], 1.0)

    def test_ask_describes_links_and_units_apart_from_the_columns(self):
        import psycopg
        from operating import ontology_tools_sql as sql
        from operating.pg import column_health as ch
        with psycopg.connect(self.dsn, autocommit=True) as c:
            ch.measure(c, "biz", ["sales_order_lines"], [])
            got = sql.SqlTool._health(c, "sales_order_lines")
        self.assertFalse([x for x in got["columns"] if x["column"].startswith("(")])
        self.assertFalse([x for x in got["columns"] if x.get("kind") in ("link", "unit")])
        link = next(x for x in got["links"] if x["link"] == "customer_handle -> customers")
        self.assertEqual(set(link), {"link", "filled", "resolves"})
        self.assertTrue(0 <= link["resolves"] <= 1)
        self.assertIn("ordered_quantity", [x["quantity"] for x in got["units"]])

    def test_a_link_not_measured_this_run_keeps_its_previous_row(self):
        import psycopg
        from operating.pg import column_health as ch
        with psycopg.connect(self.dsn, autocommit=True) as c:
            ch.measure(c, "biz", ["sales_order_lines"], [])
            before = {r["column"]: r["top_values"] for r in ch.read(c, "biz", "sales_order_lines")
                      if r["kind"] == "link"}
            self.assertTrue(before)
            with mock.patch.object(ch, "link_sql", return_value="SELECT nope"):
                with self.assertLogs("operating.pg.column_health", level="WARNING"):
                    ch.measure(c, "biz", ["sales_order_lines"], [])
            after = {r["column"]: r["top_values"] for r in ch.read(c, "biz", "sales_order_lines")
                     if r["kind"] == "link"}
            self.assertEqual(after, before)

    def test_the_alarm_breaches_on_a_fall_and_is_ok_otherwise(self):
        import psycopg
        from operating.pg import column_health as ch
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("DELETE FROM biz.column_health WHERE kind = 'link'")
            name = "(link) customer_handle -> customers"
            for view, prev in (("sales_orders", 0.9), ("sales_invoices", 0.5)):
                c.execute(
                    'INSERT INTO biz.column_health (view, "column", fill, top_share, top_values, '
                    "kind) VALUES (%s, %s, 0.8, 0.9, %s::jsonb, 'link')",
                    (view, name, '{"previous": {"non_null": %s, "match": 0.9}}' % prev))
            got = ch.alarm_checks(c, "biz")[0]
            self.assertEqual((got["name"], got["state"]), ("link_coverage", "breach"))
            self.assertIn("sales_orders.customer_handle -> customers (non_null)", got["detail"])
            self.assertNotIn("sales_invoices", got["detail"])
            c.execute("DELETE FROM biz.column_health WHERE view = 'sales_orders' AND kind = 'link'")
            self.assertEqual(ch.alarm_checks(c, "biz")[0]["state"], "ok")


if __name__ == "__main__":
    unittest.main()
