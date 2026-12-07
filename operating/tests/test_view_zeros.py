"""Contract C5 made visible: every column the registry marks zero-prone says what its 0 means
(blank by a ``BLANKS`` rule, real, or ambiguous, with its evidence), the census's open cases
are settled, a conditional blank holds only where its record says so, and ``column_health``
keeps a zero reading per number column and source system that the ``zero_defaults`` alarm
reads. Evidence: isolated-fixture."""
from __future__ import annotations

import importlib
import pkgutil
import unittest
from decimal import Decimal

import operating.pg as pg_pkg
from operating.pg import business_views as bv
from operating.pg import business_views_contract as contract
from operating.pg import business_views_zeros as zeros


def _views() -> dict:
    for m in pkgutil.iter_modules(pg_pkg.__path__):
        if m.name.startswith("business_views"):
            importlib.import_module(f"operating.pg.{m.name}")
    return bv.VIEWS


def _cell(value: str, path: str) -> bv.Cell:
    return bv.Cell(value, contract.to_decimal(value), "CAD", path, 0, "[]", "api://x/1@1")


def _rec(binding: str, oid: str, **cells: str) -> bv.Rec:
    r = bv.Rec(f"Line:{binding}:{oid}", "Line", binding, "aud")
    for prop, value in cells.items():
        r.cells[prop] = [_cell(value, f"row.{prop}")]
    return r


class EveryZeroProneColumnIsDecided(unittest.TestCase):
    def test_no_marked_column_lacks_a_decision(self):
        self.assertEqual(zeros.gaps(), [])
        marked = [(v, c) for v, cs in zeros.ZERO_PRONE.items() for c in cs if zeros.prone(v, c)]
        self.assertGreater(len(marked), 50)

    def test_marks_and_decisions_name_number_columns_of_registered_views(self):
        views = _views()
        for registry in (zeros.ZERO_PRONE, zeros.ZEROS):
            for view, cols in registry.items():
                self.assertIn(view, views)
                for col in cols:
                    got = views[view].col(col)
                    self.assertIsNotNone(got, (view, col))
                    self.assertIn(got.kind, ("money", "numeric"), (view, col))
        for view, cols in zeros.ZEROS.items():   # a decision is of a column measured zero-prone
            for col in cols:
                self.assertTrue(zeros.prone(view, col), (view, col))

    def test_a_marked_column_without_a_valid_decision_is_a_gap(self):
        view = "a_new_view"
        stray = contract.Blank("x.y", contract.COST, ("0",), "a rule the contract never held")
        try:
            zeros.ZERO_PRONE[view] = {c: (50, 100) for c in ("price", "qty", "cost", "tax")}
            zeros.ZERO_PRONE[view]["rare"] = (5, 100)        # under ZERO_SHARE: not prone
            zeros.ZEROS[view] = {
                "qty": zeros.Zero(zeros.REAL, "a word"),
                "cost": zeros.Zero(zeros.BLANK, "50 of 100 rows state 0, its default", (stray,)),
                "tax": zeros.Zero(zeros.AMBIGUOUS, "not settled: 50 of 100 rows state 0 here")}
            self.assertEqual(zeros.gaps([view]), [(view, "price"), (view, "qty"), (view, "cost")])
            zeros.ZEROS[view]["price"] = zeros.Zero(
                zeros.BLANK, "50 of 100 rows state 0, the card's unfilled default",
                (contract.BLANKS[0],))
            self.assertNotIn((view, "price"), zeros.gaps([view]))
        finally:
            zeros.ZERO_PRONE.pop(view, None)
            zeros.ZEROS.pop(view, None)

    def test_the_census_open_cases_are_settled(self):
        want = {("projects", "moq"): zeros.BLANK, ("projects", "target_price"): zeros.BLANK,
                ("quotes", "total"): zeros.BLANK,
                ("purchase_order_lines", "unit_price"): zeros.BLANK,
                ("sales_order_lines", "unit_price"): zeros.BLANK,
                ("stock", "on_hand"): zeros.REAL,
                ("assembly_orders", "expected_quantity"): zeros.BLANK,
                ("bin_stock", "quantity"): zeros.REAL,
                ("stock_monthly", "on_order"): zeros.BLANK}
        self.assertEqual({k: zeros.decision(*k).decision for k in want}, want)
        fields = {k: {f for r in zeros.decision(*k).rules for f in r.fields}
                  for k, d in want.items() if d == zeros.BLANK}
        self.assertEqual(fields[("projects", "moq")], {"row.moq", "row.packmcqty"})
        self.assertEqual(fields[("assembly_orders", "expected_quantity")],
                         {"row.qtymanufold", "row.yield_expected"})
        self.assertEqual(fields[("stock_monthly", "on_order")], {"row.amtordered_c"})


class AConditionalBlankHoldsWhereItsRecordSaysSo(unittest.TestCase):
    def test_a_misc_charge_lines_zero_price_is_blank_and_an_item_lines_stays(self):
        b, path = "portal.sage_oe_order_detail", "row.unitprice"
        misc, item = _rec(b, "l1", line_type="2"), _rec(b, "l2", line_type="1")
        self.assertIsNotNone(contract.declared_blank(b, _cell("0", path), misc))
        self.assertIsNone(contract.declared_blank(b, _cell("0", path), item))
        self.assertIsNone(contract.declared_blank(b, _cell("0", path)))     # no record: kept
        self.assertIsNone(contract.declared_blank(b, _cell("12.50", path), misc))
        misc.cells["unit_price"] = [_cell("0.000", path)]
        self.assertEqual(bv.pick(bv.Thing([misc]), "unit_price"), (None, None))
        for qpath in ("row.origqty", "row.qtyshptodt", "row.qtyordered"):
            self.assertIsNotNone(contract.declared_blank(b, _cell("0", qpath), misc), qpath)
            self.assertIsNone(contract.declared_blank(b, _cell("0", qpath), item), qpath)
            self.assertIsNone(contract.declared_blank(b, _cell("5", qpath), misc), qpath)
        self.assertGreaterEqual(_views()["sales_order_lines"].version, 8)

    def test_a_portal_po_lines_zero_price_is_blank_only_when_no_qty_is_stated(self):
        b = "portal.app_purchase_order_line"
        # 0 ordered and received/invoiced absent -> blank
        row = bv.Row()
        contract.money(row, "unit_price", _cell("0", "row.unit_price"),
                       _rec(b, "p1", ordered_quantity="0.0000"))
        self.assertEqual((row.values["unit_price"], row.values["unit_price_currency"]),
                         (None, None))
        # 0 ordered, 0 received, 0 invoiced -> blank
        row = bv.Row()
        contract.money(row, "unit_price", _cell("0", "row.unit_price"),
                       _rec(b, "p1b", ordered_quantity="0", received_quantity="0.0",
                            invoiced_quantity="0"))
        self.assertEqual((row.values["unit_price"], row.values["unit_price_currency"]),
                         (None, None))
        # ordered > 0 -> stays
        row = bv.Row()
        contract.money(row, "unit_price", _cell("0", "row.unit_price"),
                       _rec(b, "p2", ordered_quantity="4"))
        self.assertEqual((row.values["unit_price"], row.values["unit_price_currency"]),
                         (Decimal("0"), "CAD"))
        # ordered 0 but received > 0 -> stays
        row = bv.Row()
        contract.money(row, "unit_price", _cell("0", "row.unit_price"),
                       _rec(b, "p3", ordered_quantity="0", received_quantity="5"))
        self.assertEqual((row.values["unit_price"], row.values["unit_price_currency"]),
                         (Decimal("0"), "CAD"))
        # ordered 0 but invoiced > 0 -> stays
        row = bv.Row()
        contract.money(row, "unit_price", _cell("0", "row.unit_price"),
                       _rec(b, "p4", ordered_quantity="0", invoiced_quantity="2"))
        self.assertEqual((row.values["unit_price"], row.values["unit_price_currency"]),
                         (Decimal("0"), "CAD"))

    def test_assembly_orders_expected_quantity_is_blank_only_from_2025_on(self):
        for binding, path in (("portal.fm_assembly_order", "row.qtymanufold"),
                              ("portal.app_manufacturing_order", "row.yield_expected")):
            r25 = _rec(binding, "a25", scheduled_date="2025-01-01")
            r24 = _rec(binding, "a24", scheduled_date="2024-12-31")
            r_no_dt = _rec(binding, "a0")
            self.assertIsNotNone(contract.declared_blank(binding, _cell("0", path), r25), binding)
            self.assertIsNone(contract.declared_blank(binding, _cell("250", path), r25), binding)
            self.assertIsNone(contract.declared_blank(binding, _cell("0", path), r24), binding)
            self.assertIsNone(contract.declared_blank(binding, _cell("0", path), r_no_dt), binding)
            self.assertIsNone(contract.declared_blank(binding, _cell("0", path)), binding)
        views = _views()
        self.assertGreaterEqual(views["assembly_orders"].version, 4)
        self.assertGreaterEqual(views["purchase_order_lines"].version, 18)

    def test_projects_target_price_is_blank_only_when_moq_is_zero(self):
        b, path = "gen.public.project", "row.targetprice"
        self.assertIsNotNone(contract.declared_blank(b, _cell("0", path), _rec(b, "p1", moq="0")))
        self.assertIsNone(contract.declared_blank(b, _cell("0", path), _rec(b, "p2", moq="500")))
        self.assertIsNone(contract.declared_blank(b, _cell("0", path), _rec(b, "p3")))
        self.assertIsNone(contract.declared_blank(b, _cell("0", path)))
        self.assertIsNone(contract.declared_blank(b, _cell("3.50", path), _rec(b, "p1", moq="0")))

    def test_the_census_defaults_are_blank_and_a_stated_figure_stays(self):
        for binding, path in (("gen.public.project", "row.moq"),
                              ("gen.public.project", "row.packmcqty"),
                              ("portal.app_quote", "row.total_amount"),
                              ("gen.public.inventory_raw", "row.amtordered_c"),
                              ("gen.public.inventory_trade", "row.amtordered_c"),
                              ("gen.public.packaging_inventory", "row.amtordered_c")):
            self.assertIsNotNone(contract.declared_blank(binding, _cell("0", path)), binding)
            self.assertIsNone(contract.declared_blank(binding, _cell("250", path)), binding)
        # FileMaker's on hand is a counted balance: its 0 is a value
        self.assertIsNone(contract.declared_blank("gen.public.inventory_raw",
                                                  _cell("0", "row.amtonhand_c")))

    def test_other_records_leaves_a_conditional_rule_out(self):
        from operating.pg import other_records

        class Pg:
            def __init__(self, source: str, field: str):
                self.source, self.field = source, field

            def execute(self, sql, args=()):
                if "record_types" in sql:
                    return [("T", [self.source], [{"name": self.field, "kind": "money"}])]
                return [(self.field,)]
        held = frozenset()
        self.assertEqual(other_records.blank_sql(Pg("portal.sage_oe_order_detail",
                                                    "unit_price"), "biz", held), 't."fields"')
        self.assertIn("bc.customers", other_records.blank_sql(Pg("bc.customers", "creditLimit"),
                                                              "biz", held))


class ZeroReadingsAndTheAlarm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from operating.tests import test_view_contract as tvc
        tvc.ContractOnTheFixture.setUpClass.__func__(cls)

    def test_a_reading_is_the_zero_share_overall_and_per_system(self):
        got = zeros.zero_reading("sales_order_lines", "unit_price",
                                 {"sage": (10, 8, 4), "portal": (5, 5, 1)})
        self.assertAlmostEqual(got["fill"], 5 / 13)
        self.assertEqual((got["top_share"], got["distinct_n"]), (0.5, 5))
        self.assertEqual(got["top_values"]["by_system"], {"portal": [5, 5, 1], "sage": [10, 8, 4]})
        self.assertEqual(got["top_values"]["decision"], zeros.BLANK)
        self.assertFalse(got["top_values"]["undeclared"])
        loud = zeros.zero_reading("sales_invoices", "subtotal", {"": (10, 10, 5)})
        self.assertTrue(loud["top_values"]["undeclared"])
        self.assertEqual(loud["top_values"]["by_system"], {})

    def test_measure_keeps_a_zero_reading_per_number_column(self):
        import psycopg
        from operating.pg import column_health as ch
        with psycopg.connect(self.dsn, autocommit=True) as c:
            ch.measure(c, "biz", ["sales_order_lines"], [])
            rows = {r["column"]: r for r in ch.read(c, "biz", "sales_order_lines")
                    if r["kind"] == zeros.ZERO_KIND}
            self.assertIn("(zero) unit_price", rows)
            self.assertIn("(zero) ordered_quantity", rows)
            self.assertNotIn("(zero) order_number", rows)
            for name, r in rows.items():
                col = name.removeprefix("(zero) ")
                filled, at_zero = c.execute(
                    f'SELECT count("{col}"), count(*) FILTER (WHERE "{col}" = 0) '
                    "FROM biz.sales_order_lines").fetchone()
                tv = r["top_values"]
                self.assertEqual((tv["filled"], tv["zeros"]), (filled, at_zero), col)
                self.assertEqual(sum(g[2] for g in tv["by_system"].values()), at_zero, col)
                if filled:
                    self.assertAlmostEqual(r["fill"], at_zero / filled, places=9, msg=col)
            self.assertEqual(rows["(zero) unit_price"]["top_values"]["decision"], zeros.BLANK)

    def test_the_alarm_breaches_on_an_undeclared_zero_prone_column_only(self):
        import psycopg
        from operating.pg import column_health as ch
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("DELETE FROM biz.column_health WHERE kind = 'zero'")
            for view, col, share in (("sales_order_lines", "(zero) unit_price", 0.4),
                                     ("sales_invoices", "(zero) subtotal", 0.5),
                                     ("sales_orders", "(zero) value", 0.05)):
                c.execute('INSERT INTO biz.column_health (view, "column", fill, kind) '
                          "VALUES (%s, %s, %s, 'zero')", (view, col, share))
            got = {x["name"]: x for x in ch.alarm_checks(c, "biz")}
            self.assertIn("link_coverage", got)
            self.assertEqual(got["zero_defaults"]["state"], "breach")
            self.assertIn("sales_invoices.subtotal", got["zero_defaults"]["detail"])
            self.assertNotIn("sales_order_lines", got["zero_defaults"]["detail"])   # decided
            self.assertNotIn("sales_orders", got["zero_defaults"]["detail"])        # under 10%
            c.execute("DELETE FROM biz.column_health WHERE view = 'sales_invoices' "
                      "AND kind = 'zero'")
            got = {x["name"]: x for x in ch.alarm_checks(c, "biz")}
            self.assertEqual(got["zero_defaults"]["state"], "ok")
            # Ambiguous column within ZERO_DRIFT stays ok; past ZERO_DRIFT breaches
            base = zeros.declared_share("sales_invoices", "tax")
            self.assertIsNotNone(base)
            c.execute('INSERT INTO biz.column_health (view, "column", fill, kind) '
                      "VALUES ('sales_invoices', '(zero) tax', %s, 'zero')", (base + 0.05,))
            got = {x["name"]: x for x in ch.alarm_checks(c, "biz")}
            self.assertEqual(got["zero_defaults"]["state"], "ok")
            c.execute("UPDATE biz.column_health SET fill = %s WHERE view = 'sales_invoices' "
                      "AND \"column\" = '(zero) tax'", (base + zeros.ZERO_DRIFT + 0.05,))
            got = {x["name"]: x for x in ch.alarm_checks(c, "biz")}
            self.assertEqual(got["zero_defaults"]["state"], "breach")
            self.assertIn("sales_invoices.tax", got["zero_defaults"]["detail"])
            # Non-ambiguous (BLANK / REAL) columns do not trigger ambiguous drift
            c.execute("DELETE FROM biz.column_health WHERE view = 'sales_invoices' "
                      "AND kind = 'zero'")
            c.execute("UPDATE biz.column_health SET fill = 0.99 WHERE view = 'sales_order_lines' "
                      "AND \"column\" = '(zero) unit_price'")
            got = {x["name"]: x for x in ch.alarm_checks(c, "biz")}
            self.assertEqual(got["zero_defaults"]["state"], "ok")

    def test_ask_lists_zero_readings_apart_with_what_a_zero_means(self):
        import psycopg
        from operating import ontology_tools_sql as sql
        from operating.pg import column_health as ch
        with psycopg.connect(self.dsn, autocommit=True) as c:
            ch.measure(c, "biz", ["sales_order_lines"], [])
            c.execute("UPDATE biz.column_health SET fill = 0.3 WHERE view = 'sales_order_lines' "
                      "AND \"column\" = '(zero) unit_price'")
            got = sql.SqlTool._health(c, "sales_order_lines")
        self.assertFalse([x for x in got["columns"] if x.get("column", "").startswith("(")])
        self.assertIn({"column": "unit_price", "zero_share": 0.3, "zero_means": zeros.BLANK},
                      got["zeros"])


if __name__ == "__main__":
    unittest.main()
