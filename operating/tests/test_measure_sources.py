"""Catalogue measures over a source table (``operating/measure_sources.py``): one business
view's rows with columns of the views it joins by handle. The statement every period shape
makes over them passes the door's checker, every relation a source reads is a curated business
view (never the generic ``records``/``record_links``: contract census C9), a source that is not
plain, names a record type or a column its views lack is refused when the catalogue loads, and
the version of an entry changes with its source. isolated-fixture."""
from __future__ import annotations

import re
import unittest

from operating import measure_sources as srcs
from operating import measures as M
from operating.ontology_tools_sql import check
from operating.pg import business_views as bv
from operating.pg import sql_views

SOURCES = {n: m for n, m in M.measures().items() if m.get("source")}
MOVED = ("ledger_posted", "receipt_lead_time", "assembly_orders_realized",
         "shipments_on_time_share", "purchases_by_category")


class Statements(unittest.TestCase):
    def test_every_period_shape_of_every_source_measure_passes_the_checker(self):
        """The shapes (to date, same period last year, year over year by month, a pivot, a
        breakdown, unusual) are the grammar's own: they hold for a measure over a source table
        as for one over a view."""
        n = 0
        for name, m in SOURCES.items():
            dim = m["dimensions"][0]
            shapes = [{}, {"by": dim}, {"by": "month", "days": 400},
                      {"period": "year_to_date"},
                      {"period": "year_to_date", "compare": True, "against": "same_period_last_year"},
                      {"period": "year_to_date", "compare": True, "by": "month",
                       "against": "same_period_last_year"},
                      {"period": "last_year", "by": [dim, "month"]},
                      {"compare": True, "days": 30}, {"unusual": True, "days": 30},
                      # which dimension holds a change, ranked over every dimension at once
                      {"why": True, "period": "last_month"}]
            for kw in shapes:
                # a rate has no month-by-month comparison (its parts are not additive)
                if M.is_rate(m) and kw.get("compare") and kw.get("by") == "month":
                    continue
                with self.subTest(name=name, **{k: str(v) for k, v in kw.items()}):
                    sql, cite = M.statement(name, unchecked=True, **kw)
                    check(sql)
                    n += 1
                    self.assertEqual(cite["source"], f"source:{m['source']['view']}")
        self.assertGreaterEqual(n, 5 * 10 - 1)

    def test_every_source_reads_curated_views_only(self):
        """The five measures that read the generic records (C9) read the views stating the same
        facts: every relation of their source table is a business view, none a raw one."""
        self.assertTrue(set(MOVED) <= set(SOURCES))
        for name, m in SOURCES.items():
            sql = M.from_of(m)
            named = set(re.findall(r"\b(?:FROM|JOIN)\s+(?:LATERAL\s+)?([a-z_][a-z_0-9]*)\b", sql))
            named -= {"select"}
            self.assertTrue(named, name)
            self.assertTrue(named <= set(bv.VIEWS), (name, named - set(bv.VIEWS)))
            self.assertEqual(named & set(sql_views.RAW), set(), name)
            self.assertEqual(set(srcs.views_of(m)), named, name)
        self.assertEqual(SOURCES["ledger_posted"]["source"]["view"], "gl_postings")
        self.assertEqual(srcs.views_of(SOURCES["receipt_lead_time"]),
                         ["receipts", "purchase_orders"])

    def test_the_filter_by_one_account_is_the_ledger_measures_own_statement(self):
        sql, _ = M.statement("ledger_posted", by="account", period="year_to_date",
                             filter={"account": "41900310001"}, unchecked=True)
        self.assertIn("41900310001", sql)
        self.assertIn("(coalesce(entry_type = 'CL', false)) IS NOT TRUE", sql)          # closing entries: stated exclusion
        self.assertIn("FROM gl_postings r", sql)
        with_closing, _ = M.statement("ledger_posted", period="year_to_date", unchecked=True,
                                      parameters={"closing_entries": True})
        self.assertNotIn("entry_type = 'CL'", with_closing)

    def test_a_date_column_is_a_date_column_of_its_view(self):
        for name, m in SOURCES.items():
            how = m["source"]["columns"][m["date"]]
            view = bv.VIEWS[how.get("to") or m["source"]["view"]]
            kinds = {c.name: c.kind for c in view.cols}
            self.assertIn(kinds[how["column"]], ("date", "timestamp"), name)

    def test_a_source_that_is_not_plain_is_refused(self):
        base = {"id": "x", "per": "", "date": "", "dimensions": [], "source": {
            "view": "receipts", "columns": {"d": {"column": "received_date"}}}}
        srcs.check({**base, "date": "d"})
        cols = base["source"]["columns"]
        bad = [
            # a raw record type is no source: the generic records are no measure's to read
            {**base, "source": {"type": "Receipt", "columns": cols}},
            {**base, "source": {"view": "records", "columns": cols}},
            {**base, "source": {"view": "receipts; DROP", "columns": cols}},
            {**base, "source": {"view": "receipts", "columns": {"d": {"column": "nope"}}}},
            {**base, "source": {"view": "receipts", "columns": {"D": {"column": "status"}}}},
            {**base, "source": {"view": "receipts", "columns": {"d": {"column": "x'y"}}}},
            {**base, "source": {"view": "receipts", "columns": {"d": {"field": "status"}}}},
            # a joined column reaches a business view by one of this view's own columns
            {**base, "source": {"view": "receipts", "columns": {"d": {
                "via": "nope", "to": "purchase_orders", "column": "order_date", "as": "min"}}}},
            {**base, "source": {"view": "receipts", "columns": {"d": {
                "via": "po_handle", "to": "record_links", "column": "to_id", "as": "min"}}}},
            {**base, "source": {"view": "receipts", "columns": {"d": {
                "via": "po_handle", "to": "purchase_orders", "column": "order_date", "as": "sum"}}}},
            {**base, "source": {"view": "receipts", "columns": cols,
                                "derived": {"e": "d; DROP TABLE x"}}},
            # the date a period is read on is a date column, never text read as one
            {**base, "date": "s", "source": {"view": "receipts", "columns": {"s": {"column": "status"}}}},
            {**base, "date": "nope"},
            {**base, "dimensions": ["nope"]},
            # a value kept on one basis names a column of its own view and a plain value
            {**base, "source": {"view": "receipts", "columns": {"d": {
                "column": "received_date", "only": {"column": "nope", "is": "x"}}}}},
            {**base, "source": {"view": "receipts", "columns": {"d": {
                "column": "received_date", "only": {"column": "status", "is": "x'; --"}}}}},
            {**base, "source": {"view": "receipts", "columns": {"d": {
                "column": "received_date", "only": {"column": "status"}}}}},
            {**base, "source": {"view": "receipts", "columns": {"d": {
                "via": "po_handle", "to": "purchase_orders", "column": "order_date",
                "as": "min", "only": {"column": "status", "is": "x"}}}}},
        ]
        for entry in bad:
            with self.assertRaises(srcs.SourceError, msg=str(entry)[:80]):
                srcs.check(entry)

    def test_purchases_are_dated_only_by_the_date_bc_states(self):
        """The line's date is BC's own expected receipt date: a date the view estimates from
        the supplier's lead time (``expected_basis`` supplier_lead_time, its lowest trust) is
        no line date, so a thin stated date reads "not measurable" with its true fill rather
        than a figure bucketed by estimates."""
        m = SOURCES["purchases_by_category"]
        how = m["source"]["columns"]["line_date"]
        self.assertEqual(how, {"column": "expected_date", "only": {
            "column": "expected_basis", "is": "bc_expected_receipt_date"}})
        sql = srcs.from_sql(m)
        self.assertIn("CASE WHEN r.expected_basis = 'bc_expected_receipt_date' THEN "
                      "r.expected_date END AS line_date", sql)
        self.assertNotIn("r.expected_date AS line_date", sql)
        self.assertIn({"column": "line_date", "min_fill": 0.5}, m["requires"])
        self.assertIn("estimated from the supplier's lead time is no line date", m["definition"])
        self.assertEqual(M.version(m), m["version"])
        without = {**m, "source": {**m["source"], "columns": {
            **m["source"]["columns"], "line_date": {"column": "expected_date"}}}}
        self.assertNotEqual(M.version(without), m["version"])
        check(M.statement("purchases_by_category", unchecked=True)[0])

    def test_the_version_of_a_source_measure_follows_its_source(self):
        m = SOURCES["ledger_posted"]
        self.assertEqual(M.version(m), m["version"])
        moved = {**m, "source": {**m["source"], "view": "sales_history"}}
        self.assertNotEqual(M.version(moved), m["version"])
        # moved onto their sources 12-06; purchases_by_category restated 12-09 (no estimated
        # line date, 0264096a9b / a1867b7c62)
        restated = {"purchases_by_category": "2026-12-09"}
        for name in MOVED:
            self.assertEqual(M.defined_on(SOURCES[name]), restated.get(name, "2026-12-06"), name)
        # a view measure's version has no source term: the older versions stand
        self.assertEqual(M.version(M.measures()["revenue"]), M.measures()["revenue"]["version"])

    def test_a_stated_exclusion_never_drops_a_row_through_a_null(self):
        """NOT (x < 0) is NULL when x is NULL, so a row with no value fell out of the count of
        the OTHER exclusion (live pilot: 'unlinked' read 0 beside 1,816 receipts with no
        order): every exclusion of a source measure is NULL-safe, and an average is shown to
        two places."""
        for name, m in SOURCES.items():
            for p in M.parameters_of(m):
                self.assertTrue(p["excludes_where"].startswith("coalesce(")
                                or p["excludes_where"].endswith(" IS NULL"), (name, p["id"]))
        sql, _ = M.statement("receipt_lead_time", unchecked=True)
        self.assertIn("round(avg(lead_days), 2)", sql)

    def test_a_joined_column_is_one_value_per_row_never_a_row_per_match(self):
        sql = srcs.from_sql(SOURCES["receipt_lead_time"])
        self.assertIn("LEFT JOIN LATERAL (SELECT min(t.order_date) AS order_date FROM "
                      "purchase_orders t WHERE t.handle = r.po_handle) j_order_date ON true", sql)
        self.assertIn("FROM biz.receipts r", srcs.from_sql(SOURCES["receipt_lead_time"], "biz"))


if __name__ == "__main__":
    unittest.main()
