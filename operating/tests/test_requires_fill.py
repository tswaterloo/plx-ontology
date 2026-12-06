"""The fill contract (G5): every measure declares what it reads; on the newest exported
column health each declared column exists and is filled at least as declared; a measure on
an empty column is refused and reads as not measurable."""
from __future__ import annotations

import unittest

from operating import fill_contract as fc
from operating import measures as M


class FillContract(unittest.TestCase):
    def test_every_measure_over_a_view_is_measurable_on_the_newest_column_health(self):
        got = fc.health()
        bad = {n: fc.problems(m, got) for n, m in M.typed().items() if fc.problems(m, got)}
        self.assertEqual(bad, {})

    def test_a_measure_over_records_is_measurable_or_refused_with_the_fills_that_say_why(self):
        """Every ``source`` measure has measured fills for every column it requires (a missing
        measurement is itself a refusal, never a pass), and its read says which: measurable
        reads a statement, the others are refused ``not_measurable`` naming the column and
        its fill."""
        from operating.ontology_tools_identity import ToolError
        got = fc.health()
        sources = {n: m for n, m in M.measures().items() if m.get("source")}
        self.assertTrue(sources)
        for name, m in sources.items():
            cols = got.get(f"source:{name}")
            self.assertIsNotNone(cols, name)            # measured on the data (source-health.json)
            for r in m["requires"]:
                self.assertIn(r["column"], cols, name)
            why = fc.problems(m, got)
            if why:
                with self.assertRaises(ToolError) as e:
                    M.statement(name)
                self.assertEqual(e.exception.code, "not_measurable")
                for line in why:
                    self.assertIn(line, e.exception.message)
                self.assertRegex(e.exception.message, r"filled on \d+(\.\d+)?%, needs \d+%")
            else:
                self.assertTrue(M.statement(name)[0])

    def test_the_thin_ones_are_the_ones_the_data_says(self):
        """Shipments on time (a required date on a fifth of the orders) and purchases by
        category (amounts and categories on a few lines) are measured thin; the ledger,
        receipt lead time and assembly orders are not. Quotes are Sage quote orders in the
        order view now (12-02: 136 in a year against 5 Portal quote drafts), no source."""
        got = fc.health()
        thin = {n for n, m in M.measures().items() if m.get("source") and fc.problems(m, got)}
        self.assertEqual(thin, {"shipments_on_time_share", "purchases_by_category"})
        self.assertEqual(M.measures()["quotes_issued"]["view"], "sales_orders")

    def test_a_column_whose_empty_rows_the_measure_reports_is_not_judged_by_a_share(self):
        """The order total is NULL where the source states no price (never 0). A measure that
        reports how many rows it leaves out (its ``unread_cells``, or an unpriced count of its
        own) is a figure that says so: the share of the view's rows that hold one cannot make
        it thin. It still needs the column to exist and hold a value somewhere."""
        measure = {"id": "x", "view": "purchase_orders", "requires": [
            {"column": "total", "reports_unfilled": True}]}

        def health(fill):
            return {"purchase_orders": {"total": {"fill": fill}}}
        self.assertEqual(fc.problems(measure, health(0.3)), [])
        self.assertEqual(fc.problems(measure, health(0.004)), [])
        self.assertTrue(fc.problems(measure, health(0.0)))
        self.assertTrue(fc.problems(measure, {"purchase_orders": {}}))
        # the flag is its own declaration: without it the same fill is judged as before
        plain = {**measure, "requires": [{"column": "total", "min_fill": 0.5}]}
        self.assertTrue(fc.problems(plain, health(0.3)))
        # and a share beside the flag is not read
        both = {**measure, "requires": [{"column": "total", "min_fill": 0.5,
                                         "reports_unfilled": True}]}
        self.assertEqual(fc.problems(both, health(0.3)), [])

    def test_every_measure_that_declares_reports_unfilled_really_reports_the_rows_it_leaves_out(self):
        """The flag is only honest where the measure's own read counts the rows it leaves out:
        each flagged measure's statement runs on a throwaway Postgres holding orders of which
        some state no total (NULL), and its result carries that count (the generic value path's
        ``unread_cells``, a saved SQL's own ``..._unpriced``), beside a value that is the sum of
        the priced orders only, never counting a NULL as 0."""
        import psycopg
        from decimal import Decimal
        from operating.tests import pg_testdb
        flagged = [(n, r["column"], m) for n, m in M.measures().items()
                   for r in m.get("requires") or () if r.get("reports_unfilled") is True]
        self.assertTrue({"purchases_ordered", "po_count_and_value_by_supplier"} <= {n for n, *_ in flagged})
        name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute("CREATE TABLE purchase_orders (handle text, supplier text, "
                       "supplier_handle text, purchaser text, status text, verdict text, "
                       "order_date date, total numeric, total_currency text, "
                       "header_lines_differ boolean)")
            for h, total in (("a", "10.50"), ("b", "4.00"), ("c", None), ("d", None)):
                pg.execute("INSERT INTO purchase_orders VALUES (%s, 'S', 'sh', 'P', 'open', "
                           "'on_time', current_date - 1, %s, 'CAD', NULL)", (h, total))
            for flagged_name, column, m in flagged:
                self.assertEqual(column, "total", flagged_name)
                sql = m["sql"] if m.get("sql") else M.statement(flagged_name, days=30)[0]
                cur = pg.execute(sql)
                names = [d.name for d in cur.description]
                rows = [dict(zip(names, r)) for r in cur.fetchall()]
                counts = [n for n in names if n == "unread_cells" or n.endswith("unpriced")]
                self.assertEqual(len(counts), 1, (flagged_name, names))
                self.assertEqual(sum(int(r[counts[0]]) for r in rows), 2, flagged_name)
                value = next(n for n in names if n in ("value", "current", "po_value"))
                self.assertEqual(sum(Decimal(str(r[value])) for r in rows), Decimal("14.50"),
                                 flagged_name)

    def test_health_that_cannot_be_read_says_so_and_the_read_goes_on(self):
        from unittest import mock
        with mock.patch.object(fc, "health", side_effect=OSError("gone")):
            with self.assertLogs("operating.fill_contract", level="WARNING"):
                why, note = fc.verdict(M.measures()["revenue"])
        self.assertEqual(why, "")
        self.assertIn("could not be checked", note)
        with mock.patch.object(fc, "health", side_effect=OSError("gone")):
            with self.assertLogs("operating.fill_contract", level="WARNING"):
                _sql, cite = M.statement("revenue")
        self.assertIn("could not be checked", cite["fill_unchecked"])

    def test_a_missing_measurement_is_a_refusal_not_a_pass(self):
        m = {**M.measures()["ledger_posted"]}
        self.assertTrue(fc.problems(m, {}))
        self.assertTrue(fc.problems(m, {"source:ledger_posted": {}}))

    def test_a_measure_on_an_empty_column_is_refused_and_says_so(self):
        got = fc.health()
        self.assertIn("due_date", got["sales_invoices"])
        planted = {"id": "invoices_due", "view": "sales_invoices",
                   "requires": [{"column": "due_date", "min_fill": 0.5}]}
        if got["sales_invoices"]["due_date"]["fill"] >= 0.5:
            self.skipTest("sales_invoices.due_date is filled now: the planted case no longer holds")
        self.assertTrue(fc.problems(planted, got))
        read = fc.measurable(planted, got)
        self.assertEqual(read["status"], "unknown")
        self.assertIn("sales_invoices.due_date filled on", read["why"])
        for bad in ({**planted, "requires": []},
                    {**planted, "requires": [{"column": "nope", "min_fill": 0.5}]},
                    {**planted, "requires": [{"column": "due_date", "min_fill": 5}]},
                    {**planted, "view": "no_such_view"}):
            self.assertTrue(fc.problems(bad, got), bad)


if __name__ == "__main__":
    unittest.main()
