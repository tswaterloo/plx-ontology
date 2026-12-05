"""Regression tests for Ask SQL/search performance & correctness fixes:
1. comms_search.count_sql filters chunk_words with w.words @@ %(q)s::tsquery in the
   pre-sidecar branch (preventing unbounded 2.5M-row joins).
2. ontology_tools_chain._Walk.starts() separates handle equality from label ILIKE
   so B-tree/trigram indexes are used instead of OR full scans.
3. ontology_tools_sql._describe() and _comms_count() bound statement_timeout so heavy
   views/counts degrade cleanly instead of hanging for minutes.
"""
from __future__ import annotations

from contextlib import contextmanager
import unittest
from unittest import mock

from operating.pg import comms_search as cs
from operating import ontology_tools_chain as chain
from operating import ontology_tools_sql as ots


class CommsCountFilterTest(unittest.TestCase):
    def test_count_sql_pre_sidecar_branch_filters_chunk_words(self):
        sql = cs.count_sql(
            ["emails"], guarded="biz_sql", biz="biz",
            since=False, until=False, side=frozenset(["emails"]), query=True,
        )
        # The 4th UNION ALL branch joins ontology.chunk_words w directly (not CTE wm),
        # so it MUST carry w.words @@ %(q)s::tsquery on that branch.
        tail = sql.rsplit("UNION ALL", 1)[-1]
        self.assertIn("ontology.chunk_words w", tail)
        self.assertIn("w.words @@ %(q)s::tsquery", tail)

    def test_search_sql_wm_branch_keeps_wm_without_duplicate_pred(self):
        match, _ = cs._side_pieces("emails", "biz", "received_at", [], "", words_from="wm w")
        tail = match.rsplit("UNION ALL", 1)[-1]
        self.assertIn("JOIN wm w", tail)
        self.assertNotIn("w.words @@", tail)


class ChainStartsIndexTest(unittest.TestCase):
    def _walk(self):
        seen_sql: list[str] = []

        class FakeTool:
            def _statement(self, conn, sql):
                return sql

            def _read(self, conn, scope, sql, actor):
                seen_sql.append(sql)
                return {"cols": ["record_id", "type", "handle", "label", "record_date",
                                 "system", "fields"],
                        "rows": [["r1", "SalesOrder", "api://x/1", "SO-1", None, "portal", "{}"]]}

        return chain._Walk(FakeTool(), None, None, None), seen_sql

    def test_handle_lookup_uses_handle_equality_only(self):
        walk, seen = self._walk()
        walk.starts("api://public.order_entry/123", None)
        self.assertEqual(len(seen), 1)
        self.assertIn("WHERE handle = ", seen[0])
        self.assertNotIn("label ILIKE", seen[0])

    def test_number_lookup_uses_label_ilike_only(self):
        walk, seen = self._walk()
        walk.starts("PO100109", None)
        self.assertEqual(len(seen), 1)
        self.assertIn("WHERE label ILIKE ", seen[0])
        self.assertNotIn("handle =", seen[0])


class DescribeAndCountTimeoutTest(unittest.TestCase):
    def test_describe_caps_statement_timeout_and_recovers_from_heavy_view_timeout(self):
        executed: list[tuple[str, object]] = []

        class FakeCursor:
            description = [mock.Mock(name="c1")]

            def __init__(self, rows):
                self._rows = rows
                self.description = [type("D", (), {"name": "status"})()]

            def fetchall(self):
                return self._rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class FakePg:
            @contextmanager
            def transaction(self):
                yield

            def execute(self, sql, params=None):
                executed.append((sql, params))
                if "LIMIT 3" in sql:
                    return FakeCursor([("open",)])
                if "GROUP BY 1" in sql or "SELECT count(*)" in sql:
                    raise RuntimeError("canceling statement due to statement timeout")
                return FakeCursor([])

        tool = ots.SqlTool.__new__(ots.SqlTool)
        tool._reader = lambda actor: (None, mock.Mock())
        tool._full = lambda actor: True
        tool._health = lambda pg, what: {"columns": [], "note": "ok"}
        tool._scoped = lambda conn, door, work, extra=None: work(FakePg())

        with mock.patch.object(ots, "reader_grant", return_value=mock.Mock()):
            out = tool._describe("sales_orders", mock.Mock())

        self.assertIn("sample", out)
        self.assertEqual(out["sample"]["rows"], [{"status": "open"}])
        self.assertNotIn("rows_you_can_read", out["sample"])
        timeouts = [sql for sql, _ in executed if "statement_timeout" in sql]
        self.assertTrue(any("2500" in s for s in timeouts))
        self.assertTrue(any("'0'" in s for s in timeouts))

    def test_comms_count_sets_statement_timeout_and_returns_none_on_timeout(self):
        executed: list[str] = []

        class FakePg:
            def execute(self, sql, params=None):
                executed.append(sql)
                if "statement_timeout" in sql:
                    return None
                raise RuntimeError("canceling statement due to statement timeout")

        tool = ots.SqlTool.__new__(ots.SqlTool)
        tool._comms_scoped = lambda conn, settings, work, actor: work(FakePg())

        with mock.patch.object(cs, "sidecar", return_value={}), \
                mock.patch.object(cs, "teams_members_ready", return_value=False):
            got = tool._comms_count(None, {}, "biz_sql", mock.Mock(), ["emails"], "'a'", None, None)

        self.assertIsNone(got)
        limit = str(int(ots.COUNT_SECONDS * 1000))
        self.assertTrue(any("statement_timeout" in s and limit in s for s in executed))

    def test_describe_skip_col_filters_high_cardinality_and_keeps_enums(self):
        self.assertTrue(ots._describe_skip_col("handle"))
        self.assertTrue(ots._describe_skip_col("customer_handle"))
        self.assertTrue(ots._describe_skip_col("order_number"))
        self.assertTrue(ots._describe_skip_col("description"))
        self.assertTrue(ots._describe_skip_col("customer", distinct=450))
        self.assertFalse(ots._describe_skip_col("status", distinct=4))
        self.assertFalse(ots._describe_skip_col("verdict", distinct=4))
        self.assertFalse(ots._describe_skip_col("source_systems", distinct=12))
        self.assertFalse(ots._describe_skip_col("open_state", distinct=5))

    def test_describe_type_caps_statement_timeout_and_recovers(self):
        executed: list[str] = []

        class FakeCursor:
            def __init__(self, rows, cols=("type", "name")):
                self._rows = rows
                self.description = [type("D", (), {"name": c})() for c in cols]

            def fetchall(self):
                return self._rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class FakePg:
            @contextmanager
            def transaction(self):
                yield

            def execute(self, sql, params=None):
                executed.append(sql)
                if "to_regclass" in sql:
                    return FakeCursor([("biz_sql.records",)], ("to_regclass",))
                if "FROM record_types" in sql:
                    return FakeCursor([("MCTask", "Task")])
                if "ORDER BY record_date" in sql:
                    return FakeCursor([("h1", "Task 1", "2026-11-30", {"stage": "backlog"})],
                                      ("handle", "label", "record_date", "fields"))
                if "jsonb_each_text" in sql or "SELECT count(*)" in sql:
                    raise RuntimeError("canceling statement due to statement timeout")
                return FakeCursor([])

        tool = ots.SqlTool.__new__(ots.SqlTool)
        tool._reader = lambda actor: (None, mock.Mock())
        tool._full = lambda actor: True
        tool._scoped = lambda conn, door, work, extra=None: work(FakePg())

        with mock.patch.object(ots, "reader_grant", return_value=mock.Mock()), \
                mock.patch("operating.ontology_tools_dict.for_type", return_value={"type": "MCTask"}):
            out = tool._describe_type("MCTask", mock.Mock(), {"views": {}})

        self.assertEqual(len(out["sample"]["rows"]), 1)
        self.assertNotIn("records_you_can_read", out["sample"])
        timeouts = [s for s in executed if "statement_timeout" in s]
        self.assertTrue(any("2500" in s for s in timeouts))
        self.assertTrue(any("'0'" in s for s in timeouts))


class InvoiceLineHeaderCurrencyFallbackTest(unittest.TestCase):
    def test_line_economics_inherits_header_currency_when_line_currency_is_none(self):
        from decimal import Decimal
        from operating.pg import business_views as bv

        head_cur_cell = bv.Cell("CAD", None, None, "currency", 1, "[]", "api://h/1")
        head_home_cell = bv.Cell("CAD", None, None, "home_currency", 1, "[]", "api://h/1")
        head_rec = bv.Rec(
            "SalesInvoice:1", "SalesInvoice", "portal.sage_oe_invoice_header", "plx:all",
            handles={"api://h/1": "[]"},
            cells={"currency": [head_cur_cell], "home_currency": [head_home_cell]},
        )
        line_rec = bv.Rec(
            "SalesInvoiceLine:1", "SalesInvoiceLine", "portal.sage_oe_invoice_detail", "plx:all",
            handles={"api://l/1": "[]"},
            cells={
                "invoiced_quantity": [bv.Cell("1", Decimal("1"), None, "qty", 1, "[]", "api://l/1", "EA")],
                "extended_amount": [bv.Cell("1875", Decimal("1875"), None, "ext", 1, "[]", "api://l/1")],
                "invoice_discount_share": [bv.Cell("0", Decimal("0"), None, "disc", 1, "[]", "api://l/1")],
                "unit_cost": [bv.Cell("0", Decimal("0"), None, "uc", 1, "[]", "api://l/1")],
                "unit_price": [bv.Cell("1875", Decimal("1875"), None, "up", 1, "[]", "api://l/1")],
            },
        )
        thing = bv.Thing([head_rec])
        hcur = bv.header_currency(thing, ("currency", "subtotal", "total_amount"))
        hhome = bv.header_currency(thing, ("home_currency",))
        got = bv.line_economics(line_rec, header_currency=hcur, home_currency=hhome)
        self.assertIsNotNone(got["revenue"])
        self.assertEqual(got["revenue"][0], Decimal("1875"))
        self.assertEqual(got["revenue"][1], "CAD")
        self.assertEqual(got["cost"][0], Decimal("0"))
        self.assertEqual(got["cost"][1], "CAD")
        self.assertEqual(got["margin"][0], Decimal("1875.00"))
        self.assertEqual(got["basis"], "same_currency")
        # money() fallback also populates unit_price + unit_price_currency
        row = bv.Row(bv.Thing([line_rec]))
        bv.money(row, "unit_price", line_rec.cell("unit_price"), line_rec, currency=hcur[1])
        self.assertEqual(row.values["unit_price"], Decimal("1875"))
        self.assertEqual(row.values["unit_price_currency"], "CAD")


if __name__ == "__main__":
    unittest.main()


class ChainFactsName(unittest.TestCase):
    """HARD20 h06 (12-03): a BC purchase invoice is labelled by BC's own number (108002); the
    supplier's number on it (INVOICETEST2) was not among the chain's facts, so the answer
    named 108002 and told the person their INVOICETEST2 was wrong. The facts carry every
    identifier the catalog declares, beside dates, money and categories; free text stays out."""

    ENTRY = {"fields": [{"kind": "identifier", "name": "bc_number"},
                        {"kind": "identifier", "name": "vendor_invoice_number"},
                        {"kind": "identifier", "name": "order_number"},
                        {"kind": "date", "name": "invoice_date"},
                        {"kind": "text", "name": "status"},
                        {"kind": "money", "name": "total_amount"}], "kinds": {}}

    def test_every_number_the_record_goes_by_is_a_fact(self):
        record = {"label": "108002", "fields": {
            "bc_number": "108002", "vendor_invoice_number": "INVOICETEST2",
            "order_number": "PO100109", "invoice_date": "2026-07-14", "status": "Paid",
            "total_amount": 332105, "total_amount_currency": "CAD", "note": "free text"}}
        got = chain.facts(record, self.ENTRY)
        self.assertEqual(got, {"bc_number": "108002", "vendor_invoice_number": "INVOICETEST2",
                               "order_number": "PO100109", "invoice_date": "2026-07-14",
                               "total_amount": 332105, "total_amount_currency": "CAD"})
        self.assertEqual(chain.facts(record, None), {})
