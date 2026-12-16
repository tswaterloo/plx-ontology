"""Contract C5 made visible: every column the registry marks zero-prone says what its 0 means
(the source's unset default, kept as stated and shown as evidence, real, or ambiguous), the census's open cases
are settled, a stated 0 is never blanked, and ``column_health``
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
                (contract.UNSET_READINGS[0],))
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


class AStatedZeroIsKept(unittest.TestCase):
    """Business rule 12-09: data is never blanked by rule. Every source 0 the registry reads as
    its likely unset default (``UNSET_READINGS``, evidence only) stays in the view as stated."""

    def _every_reading(self):
        for rule in contract.UNSET_READINGS:
            for path in rule.fields:
                rec = bv.Rec(f"Line:{rule.binding.rstrip('._')}:x", "Line",
                             rule.binding if not rule.binding.endswith((".", "_"))
                             else rule.binding + "x", "aud")
                for prop, want in rule.when:
                    value = want.lstrip(">=").rstrip("?")
                    rec.cells[prop] = [_cell(value, f"row.{prop}")]
                yield rule, path, rec

    def test_a_stated_zero_stays_through_money_and_pick_for_every_unset_reading(self):
        n = 0
        for rule, path, rec in self._every_reading():
            rec.cells["figure"] = [_cell("0", path)]
            row = bv.Row()
            contract.money(row, "figure", rec.cell("figure"), rec)
            self.assertEqual(row.values["figure"], Decimal("0"), (rule.binding, path))
            cell, _r = bv.pick(bv.Thing([rec]), "figure")
            self.assertIsNotNone(cell, (rule.binding, path))
            self.assertEqual(bv.to_decimal(cell.value), Decimal("0"))
            n += 1
        self.assertEqual(n, sum(len(r.fields) for r in contract.UNSET_READINGS))  # none skipped

    def test_the_unset_evidence_is_still_served_and_nothing_is_applied(self):
        self.assertFalse(hasattr(contract, "declared_blank"))
        self.assertTrue(all(r.kind != contract.DATE for r in contract.UNSET_READINGS))
        self.assertGreater(len(contract.UNSET_READINGS), 12)
        for view, cols in zeros.ZEROS.items():
            for col, z in cols.items():
                if z.decision == zeros.BLANK:
                    self.assertTrue(z.rules and all(r in contract.UNSET_READINGS for r in z.rules))
        self.assertGreaterEqual(_views()["sales_order_lines"].version, 11)
        self.assertGreaterEqual(_views()["customers"].version, 9)

    def test_only_the_date_zero_is_read_as_no_date_and_other_records_serves_numbers_whole(self):
        from operating.pg import other_records

        class Pg:
            def __init__(self, source: str, field: str):
                self.source, self.field = source, field

            def execute(self, sql, args=()):
                if "record_types" in sql:
                    return [("T", [self.source], [{"name": self.field, "kind": "money"}])]
                return [(self.field,)]
        held = frozenset()
        for source, field in (("bc.customers", "creditLimit"),
                              ("portal.sage_oe_order_detail", "unit_price")):
            self.assertEqual(other_records.blank_sql(Pg(source, field), "biz", held),
                             't."fields"')
        self.assertIsNone(bv.to_date("0"))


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
            # every undeclared column is named, none cut from the line (12-15: the line
            # named 8 and four more PO columns were found only after those were decided)
            names = [f"undeclared_{i}" for i in range(11)]
            for name in names:
                c.execute('INSERT INTO biz.column_health (view, "column", fill, kind) '
                          "VALUES ('purchase_orders', %s, 0.5, 'zero')", (f"(zero) {name}",))
            got = {x["name"]: x for x in ch.alarm_checks(c, "biz")}["zero_defaults"]
            self.assertEqual(got["value"], 11)
            for name in names:
                self.assertIn(f"purchase_orders.{name} (50%)", got["detail"])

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
