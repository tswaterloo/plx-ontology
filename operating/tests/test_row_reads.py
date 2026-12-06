"""Whole-row reads resolved to their columns (``operating.pg.row_reads``): Home's late-PO
list read ``to_jsonb(p) ->> 'record_class'`` over the guarded view and took 32 s (12-06)."""
import re
import unittest

from operating.pg import row_reads as rr

_LEFT = re.compile(r"to_jsonb\(\s*[a-z_][a-z0-9_]*\s*\)\s*(->>|\?)")


def _catalog_for(sql: str, typ: str = "text") -> dict:
    """Every relation the reads need, holding every column they name."""
    cat: dict = {}
    for alias, _op, col in rr._READ.findall(sql):
        for rel in rr.relations(sql).get(alias, ()):
            cat.setdefault(rel, {})[col] = typ
    return cat


class ResolveTest(unittest.TestCase):
    def test_a_column_the_relation_has_is_read_directly(self):
        sql = "SELECT 1 FROM purchase_orders p WHERE (to_jsonb(p) ->> 'record_class') = 'pilot'"
        got = rr.resolve(sql, {"purchase_orders": {"record_class": "text"}})
        self.assertEqual(got, "SELECT 1 FROM purchase_orders p WHERE (p.record_class) = 'pilot'")

    def test_a_column_the_relation_lacks_reads_null_and_has_is_false(self):
        sql = ("SELECT 1 FROM sales_orders s WHERE coalesce(to_jsonb(s) ->> 'open_state', "
               "'live') = 'live' AND (to_jsonb(s) ? 'undated')")
        got = rr.resolve(sql, {"sales_orders": {"handle": "text"}})
        self.assertIn("coalesce(NULL::text, 'live')", got)
        self.assertIn("(false)", got)
        self.assertIsNone(_LEFT.search(got))

    def test_a_boolean_or_number_reads_as_its_text(self):
        sql = "SELECT (to_jsonb(purchase_orders) ->> 'is_test') = 'true' FROM purchase_orders"
        got = rr.resolve(sql, {"purchase_orders": {"is_test": "boolean"}})
        self.assertIn("(purchase_orders.is_test)::text", got)

    def test_a_type_whose_text_differs_is_left_as_written(self):
        sql = "SELECT to_jsonb(p) ->> 'built_at' FROM purchase_orders p"
        got = rr.resolve(sql, {"purchase_orders": {"built_at": "timestamp with time zone"}})
        self.assertEqual(got, sql)

    def test_an_alias_naming_two_relations_is_left_as_written(self):
        sql = ("SELECT to_jsonb(p) ->> 'x' FROM purchase_orders p "
               "UNION ALL SELECT to_jsonb(p) ->> 'x' FROM sales_orders p")
        got = rr.resolve(sql, {"purchase_orders": {"x": "text"}, "sales_orders": {"x": "text"}})
        self.assertEqual(got, sql)

    def test_no_catalog_read_leaves_the_text(self):
        sql = "SELECT to_jsonb(p) ->> 'x' FROM purchase_orders p"
        self.assertEqual(rr.resolve(sql, {}), sql)

    def test_a_cte_body_is_its_own_scope(self):
        sql = ("WITH base AS MATERIALIZED (SELECT p.handle, to_jsonb(p) ->> 'date_basis' AS db "
               "FROM purchase_orders p WHERE p.note <> 'a (quoted) paren''s') "
               "SELECT p.handle FROM base p")
        got = rr.resolve(sql, {"purchase_orders": {"date_basis": "text", "handle": "text"}})
        self.assertIn("p.date_basis AS db", got)
        self.assertTrue(got.endswith("SELECT p.handle FROM base p"))
        self.assertIsNone(_LEFT.search(got))

    def test_needed_names_only_the_relations_read_whole(self):
        sql = "SELECT 1 FROM purchase_orders p JOIN suppliers s ON true WHERE to_jsonb(p) ? 'x'"
        self.assertEqual(rr.needed([sql]), {"purchase_orders"})
        self.assertEqual(rr.needed(["SELECT 1 FROM purchase_orders"]), set())


class PageReadsTest(unittest.TestCase):
    def test_no_page_read_keeps_a_whole_row_read_once_its_columns_are_known(self):
        """Every named page read (Home's late list among them) resolves to plain columns when
        the catalog holds the columns it names: no read serialises a guarded row."""
        from operating import page_reads as pr
        left = {}
        for name, q in pr.QUERIES.items():
            text = q.text()
            got = rr.resolve(text, _catalog_for(text))
            if _LEFT.search(got):
                left[name] = _LEFT.findall(got)[:3]
        self.assertEqual(left, {})
        self.assertNotIn("to_jsonb(p) ->>", rr.resolve(
            pr.QUERIES["late_po_list"].text(), _catalog_for(pr.QUERIES["late_po_list"].text())))


class GuardedRecordsTest(unittest.TestCase):
    def test_no_page_read_filters_records_by_handle_and_more_unfenced(self):
        """A correlated read of ``records`` (security_barrier over the whole store) that adds
        a condition beside the handle is fenced to the handle first (``OFFSET 0``): unfenced,
        a non-leakproof condition turned Home's stale-late check into an anti-join scanning
        every record (30.8 s through the door, 12-06)."""
        from operating import page_reads as pr
        unfenced = re.compile(r"FROM records ([a-z_]+) WHERE \1\.handle = [a-z_]+\.handle AND")
        bad = sorted(n for n, q in pr.QUERIES.items() if unfenced.search(q.text()))
        self.assertEqual(bad, [])
        self.assertIn("WHERE r.handle = p.handle OFFSET 0", pr.STALE_CORE)


if __name__ == "__main__":
    unittest.main()
