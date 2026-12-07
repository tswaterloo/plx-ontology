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


class LateFamilyTest(unittest.TestCase):
    def test_the_groups_read_the_same_base_closed_and_stale_tests_as_the_count_and_lists(self):
        """The card's count, the list's pages and the groups are one definition: each read of a
        family opens with the same ``base`` CTE and judges stale by the same text, so the groups
        add up to the lists' totals (12-06: a card said 43 where its list could page 9)."""
        from operating import page_reads as pr
        for family in ("late_po", "alerts_late_po"):
            count = pr.QUERIES[f"{family}_count"].sql
            cte = count[:count.index("SELECT count(DISTINCT")]
            groups = pr.QUERIES[f"{family}_buckets"]
            self.assertTrue(groups.sql.startswith(cte), family)
            self.assertIn(pr.STALE + " IS TRUE AS stale", groups.sql)
            self.assertEqual(groups.params, pr.QUERIES[f"{family}_count"].params)
            self.assertIn("GROUP BY 1, 2", groups.sql)

    def test_what_the_late_measure_leaves_out_is_counted_for_each_stated_exclusion(self):
        from operating import measures as M
        from operating import page_reads as pr
        sql = pr.QUERIES["late_po_left_out"].sql
        for p, _cond in M.left_out_sql("late_purchase_orders"):
            self.assertIn(f"AS {p['id']}", sql)
        # the class is the plain column over the query's own alias, never a whole-row read
        self.assertIn(M.record_class_sql("p"), sql)
        self.assertNotIn("purchase_orders.record_class", sql)
        self.assertNotIn("to_jsonb(purchase_orders)", sql)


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


class _Cur:
    def __init__(self, rows):
        self.rows = rows
        self.description = []

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)


class _Pg:
    """A connection answering the catalog read with every column the reads name (as text) and
    every other statement with no rows; ``sent`` is what it was sent, in order."""

    def __init__(self, text: str = "", as_dict: bool = False):
        self.cols = sorted({c for _a, _o, c in rr._READ.findall(text)})
        self.as_dict = as_dict
        self.sent: list[str] = []

    def execute(self, sql, params=None):
        self.sent.append(sql)
        if "pg_catalog.pg_class" in sql:
            rels = params[-1]
            rows = [(r, c, "text") for r in rels for c in self.cols]
            if self.as_dict:
                rows = [dict(zip(("relname", "attname", "format_type"), r)) for r in rows]
            return _Cur(rows)
        return _Cur([])

    def transaction(self):
        import contextlib
        return contextlib.nullcontext()

    def ran(self) -> str:
        return self.sent[-1]


class ResolveOnTest(unittest.TestCase):
    def test_a_statement_with_no_whole_row_read_reads_no_catalog(self):
        pg = _Pg()
        self.assertEqual(rr.resolve_on(pg, "SELECT 1 FROM purchase_orders"), "SELECT 1 FROM purchase_orders")
        self.assertEqual(pg.sent, [])

    def test_the_catalog_is_read_in_the_schema_the_read_names(self):
        sql = "SELECT 1 FROM biz.purchase_orders p WHERE to_jsonb(p) ->> 'record_class' = 'pilot'"
        pg = _Pg(sql)
        got = rr.resolve_on(pg, sql, "biz")
        self.assertIn("p.record_class", got)
        self.assertEqual(len(pg.sent), 1)

    def test_a_relation_named_in_another_schema_is_left_as_written(self):
        sql = "SELECT 1 FROM other.purchase_orders p WHERE to_jsonb(p) ->> 'record_class' = 'pilot'"
        self.assertEqual(rr.resolve_on(_Pg(sql), sql, "biz"), sql)

    def test_a_cte_named_as_a_relation_is_the_cte_not_the_schemas_relation(self):
        sql = ("WITH purchase_orders AS (SELECT 1 AS x) "
               "SELECT 1 FROM purchase_orders p WHERE to_jsonb(p) ->> 'x' = '1'")
        self.assertEqual(rr.needed([sql]), set())
        self.assertEqual(rr.resolve(sql, {"purchase_orders": {"x": "text"}}), sql)

    def test_either_row_factory_reads_the_catalog(self):
        sql = "SELECT 1 FROM purchase_orders p WHERE to_jsonb(p) ->> 'record_class' = 'pilot'"
        self.assertIn("p.record_class", rr.resolve_on(_Pg(sql, as_dict=True), sql))


def _scopes(sql: str):
    """``sql`` split as ``resolve`` reads it: each CTE body, and the rest, each its own scope."""
    out, pos, outer = [], 0, []
    for m in rr._CTE.finditer(sql):
        if m.start() < pos:
            continue
        end = rr._close(sql, m.end())
        if end < 0:
            return [sql]
        outer.append(sql[pos:m.end()])
        out.extend(_scopes(sql[m.end():end]))
        pos = end
    outer.append(sql[pos:])
    return out + ["".join(outer)]


def _no_whole_row_read(test: unittest.TestCase, text: str) -> None:
    test.assertIsNone(_LEFT.search(text), _LEFT.findall(text)[:3])


class ChokePointsTest(unittest.TestCase):
    """Every path that runs a measure's text resolves its whole-row reads against the catalog
    of the transaction it runs in, once, just before it executes."""

    def test_the_measures_runner_reads_plain_columns(self):
        from operating import measures as M
        from operating.pg import measure_values as mv
        m = M.measures()["late_purchase_orders"]
        pg = _Pg(mv.statement(m))
        mv.rows(pg, m)
        _no_whole_row_read(self, pg.ran())
        self.assertIn("record_class", pg.ran())

    def test_the_measures_check_reads_plain_columns(self):
        from operating import measures as M
        from operating.pg import measure_values as mv
        m = M.measures()["late_purchase_orders"]
        sql, _cite = M.statement(m["id"])
        pg = _Pg(sql)
        try:
            mv.check(pg, m, [])
        except (IndexError, KeyError, TypeError):
            pass   # nothing was read for the comparison: the statement sent is what is checked
        _no_whole_row_read(self, pg.ran())

    def test_an_alert_rules_text_reads_plain_columns(self):
        from operating.pg import alerts
        for name, rule in alerts.RULES.items():
            raw = alerts.rule_sql(rule, "biz", "2026-12-06")
            if "to_jsonb(" not in raw:
                continue
            pg = _Pg(raw)
            got = alerts.rule_sql_on(pg, rule, "biz", "2026-12-06")
            # a read left names the row of a CTE (its columns are the query's own), never a table
            # of the schema: judged in the scope the read is in
            for scope in _scopes(got):
                names = rr.relations(scope)
                for alias in re.findall(r"to_jsonb\(\s*([a-z_][a-z0-9_]*)\s*\)\s*(?:->>|\?)", scope):
                    self.assertTrue(names.get(alias, set()) <= rr.ctes(raw), (name, alias))

    def test_the_numbers_check_reads_plain_columns(self):
        from operating.measures import pilot_or_test_sql
        from operating.numbers_check import Db
        sql = "SELECT 1 FROM biz.sales_invoices WHERE NOT " + pilot_or_test_sql("sales_invoices")
        db = Db("postgresql:///none")
        db.conn = pg = _Pg(sql)
        db.q(sql)
        _no_whole_row_read(self, pg.ran())

    def test_the_packages_read_plain_columns(self):
        from operating import ontology_tools_packages as pk
        sql = pk.party_open_pos_sql()
        pg = _Pg(sql)
        pk._fetch_dicts(pg, sql, {"h": []})
        _no_whole_row_read(self, pg.ran())

    def test_the_schedule_read_reads_plain_columns(self):
        from operating import schedule_productivity as sp
        from operating.measures import pilot_or_test_sql
        sql = f"SELECT 1 FROM biz.shipments WHERE NOT {pilot_or_test_sql('shipments')}"
        pg = _Pg(sql)
        sp._fetch_dicts(pg, sql)
        _no_whole_row_read(self, pg.ran())

    def test_the_sql_tool_resolves_before_it_plans(self):
        """``plx.sql`` (the Ask, Insights, charts and every measure read through it) resolves the
        statement it is about to plan, in its own transaction."""
        import inspect
        from operating import ontology_tools_sql as ts
        body = inspect.getsource(ts.SqlTool._read)
        self.assertLess(body.index("row_reads.resolve_on"), body.index("EXPLAIN (FORMAT JSON)"))


class RenderedSqlTest(unittest.TestCase):
    def test_no_measure_statement_keeps_a_whole_row_read_once_its_columns_are_known(self):
        from operating import measures as M
        left = {}
        for mid in M.measures():
            try:
                sql, _cite = M.statement(mid, unchecked=True)
            except Exception:   # noqa: BLE001 - a measure with no statement of its own
                continue
            got = rr.resolve(sql, _catalog_for(sql))
            if _LEFT.search(got):
                left[mid] = _LEFT.findall(got)[:2]
        self.assertEqual(left, {})

    def test_no_measure_left_out_or_where_text_keeps_one(self):
        from operating import measures as M
        left = {}
        for mid, m in M.measures().items():
            if not m.get("view") or m.get("sql") or m.get("source"):
                continue
            texts = [M.where_sql(mid)] if m.get("where") else []
            texts += [c for _p, c in M.left_out_sql(mid)]
            for t in texts:
                sql = f"SELECT 1 FROM {m['view']} WHERE {t}"
                if _LEFT.search(rr.resolve(sql, _catalog_for(sql))):
                    left[mid] = t[:80]
        self.assertEqual(left, {})

    def test_no_insights_builtin_keeps_one(self):
        import json
        from pathlib import Path
        from operating import measures as M
        raw = json.loads((Path(__file__).resolve().parents[2] / "operator_api"
                          / "insights_builtin.json").read_text())
        items = raw if isinstance(raw, list) else next(v for v in raw.values() if isinstance(v, list))
        left = []
        for e in items:
            sql = M.fill(str(e.get("sql") or ""))
            if _LEFT.search(rr.resolve(sql, _catalog_for(sql))):
                left.append(e.get("id"))
        self.assertEqual(left, [])


if __name__ == "__main__":
    unittest.main()
