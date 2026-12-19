"""Wave 28C: Kill 1.28M ``people_excluded_objects`` ``array_agg &&`` catastrophe in
``operating.pg.door.exclude`` and ``operating.exclusion_leak.business_unmarked``.

Evidence label: isolated-fixture + disposable scratch Postgres (``pg_testdb``), zero live mutations.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import unittest
from unittest import mock

from operating import exclusion_leak
from operating.pg import access_classes as ac
from operating.pg import door

try:
    import psycopg
    from operating.tests import pg_testdb
except ImportError:
    psycopg = None
    pg_testdb = None

ROOT = Path(__file__).resolve().parents[2]


class _SQLRecorderProxy:
    """Thin proxy around a real ``psycopg.Connection`` that records executed SQL + params."""

    def __init__(self, real) -> None:
        self._real = real
        self.calls: list[tuple[str, object]] = []

    @property
    def info(self):
        return self._real.info

    def transaction(self):
        return self._real.transaction()

    def execute(self, sql: str, params=None):
        self.calls.append((" ".join(str(sql).split()), params))
        if params is None:
            return self._real.execute(sql)
        return self._real.execute(sql, params)

    def cursor(self, *args, **kwargs):
        return _CursorRecorderProxy(self._real.cursor(*args, **kwargs), self.calls)


class _CursorRecorderProxy:
    def __init__(self, cur, calls: list[tuple[str, object]]) -> None:
        self._cur = cur
        self._calls = calls

    def __enter__(self):
        self._cur.__enter__()
        return self

    def __exit__(self, *args):
        return self._cur.__exit__(*args)

    def execute(self, sql: str, params=None):
        self._calls.append((" ".join(str(sql).split()), params))
        if params is None:
            return self._cur.execute(sql)
        return self._cur.execute(sql, params)

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


@contextmanager
def _scratch_door_db(*, nullable_lineage_arrays: bool = False):
    """Create a disposable scratch Postgres DB matching migration 0040 + 0041 DDL."""
    if psycopg is None or pg_testdb is None:
        raise unittest.SkipTest("psycopg/pg_testdb unavailable")
    name, dsn = pg_testdb.create_db()
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA ontology; CREATE SCHEMA biz;")
            conn.execute(
                "CREATE TABLE ontology.people_excluded_objects ("
                "l1_handle text NOT NULL, object_id text NOT NULL, reason text NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX people_excluded_objects_by_object "
                "ON ontology.people_excluded_objects USING hash (object_id)"
            )
            conn.execute(
                "CREATE TABLE ontology.people_excluded_state ("
                "one boolean PRIMARY KEY DEFAULT true, exclusion text, covered_ver bigint)"
            )
            conn.execute(
                "INSERT INTO ontology.people_excluded_state (one, exclusion, covered_ver) "
                "VALUES (true, 'tag-v1', 42)"
            )
            conn.execute(
                "CREATE TABLE biz.access_classes ("
                "id integer PRIMARY KEY, audience_keys text[] NOT NULL, "
                "rec_marks text[] NOT NULL DEFAULT ARRAY['[]'], "
                "doc_marks text[] NOT NULL DEFAULT '{}', "
                "blocked boolean NOT NULL DEFAULT false)"
            )
            conn.execute(
                "CREATE TABLE biz.col_classes ("
                "id integer PRIMARY KEY, marks jsonb NOT NULL DEFAULT '{}', "
                "needs jsonb NOT NULL DEFAULT '{}')"
            )
            arr_null = "" if nullable_lineage_arrays else "NOT NULL DEFAULT '{}'"
            conn.execute(
                "CREATE TABLE biz.lineage ("
                "view text NOT NULL, handle text NOT NULL, "
                f"object_ids text[] {arr_null}, "
                f"read_ids text[] {arr_null}, "
                "col_objects jsonb NOT NULL DEFAULT '{}', "
                "cites jsonb NOT NULL DEFAULT '{}', "
                "systems text[] NOT NULL DEFAULT '{}', "
                "copies integer NOT NULL DEFAULT 0, "
                "PRIMARY KEY (view, handle))"
            )
            conn.execute("CREATE INDEX lineage_object_ids ON biz.lineage USING gin (object_ids)")
            conn.execute("CREATE INDEX lineage_read_ids ON biz.lineage USING gin (read_ids)")
            conn.execute(
                "CREATE TABLE biz.class_counts ("
                "view text NOT NULL, access_class integer NOT NULL, "
                "col_class integer NOT NULL, rows bigint NOT NULL, "
                "PRIMARY KEY (view, access_class, col_class))"
            )
            door.ensure(conn, "biz")
            conn.execute(
                "CREATE TABLE biz.orders ("
                "handle text PRIMARY KEY, note text, "
                "access_class integer NOT NULL, col_class integer NOT NULL, "
                "ai_ok boolean NOT NULL DEFAULT true)"
            )
            conn.execute(
                "CREATE TABLE biz.invoices ("
                "handle text PRIMARY KEY, note text, "
                "access_class integer NOT NULL, col_class integer NOT NULL, "
                "ai_ok boolean NOT NULL DEFAULT true)"
            )
            conn.execute(
                "INSERT INTO biz.access_classes (id, audience_keys, rec_marks, doc_marks, blocked) VALUES "
                "(1, ARRAY['staff:ops'], ARRAY['[]'], '{}', false), "
                "(2, ARRAY[%s, 'staff:ops'], ARRAY['[]'], '{}', false)",
                (ac.OWNER_KEY,),
            )
            conn.execute("INSERT INTO biz.col_classes (id, marks, needs) VALUES (0, '{}', '{}')")
            yield conn
    finally:
        pg_testdb.drop_db(name)


class Wave28CSourceGuardTests(unittest.TestCase):
    def test_no_people_excluded_array_agg_overlap_in_door_or_exclusion_leak(self) -> None:
        import ast

        def _string_literals(rel: str) -> str:
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            return "\n".join(
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            )

        door_sql = _string_literals("operating/pg/door.py")
        leak_sql = _string_literals("operating/exclusion_leak.py")
        self.assertNotIn("array_agg", door_sql)
        self.assertNotIn("pe_arr", (ROOT / "operating/pg/door.py").read_text(encoding="utf-8"))
        self.assertNotIn("array_agg", leak_sql)
        self.assertNotIn("WITH pe AS MATERIALIZED", leak_sql)
        # && only against a bounded parameter array (the set's ids in parts of door's GIN
        # bound: SET_CHUNK), never against the set as one array
        for part in leak_sql.split("&&")[1:]:
            self.assertTrue(part.lstrip().startswith("%s::text[]"), part[:60])
        from operating import exclusion_leak
        from operating.pg import door
        self.assertEqual(exclusion_leak.SET_CHUNK, door._GIN_AMONG_MAX)


@unittest.skipIf(psycopg is None or pg_testdb is None, "psycopg/pg_testdb unavailable")
class Wave28CPostgresExclusionTests(unittest.TestCase):
    def test_exclusion_leak_exact_semantics_nulls_empty_owner_and_indexed_plan(self) -> None:
        """``exclusion_leak.business_unmarked`` handles NULL arrays, empty arrays, NULL elements,
        ``object_ids`` matches, ``read_ids`` matches, excludes owner-only rows, catches non-owner
        rows, and reads the lineage through its GIN indexes, the set's ids in parts."""
        with _scratch_door_db(nullable_lineage_arrays=True) as conn:
            conn.execute(
                "INSERT INTO biz.orders (handle, note, access_class, col_class) VALUES "
                "('h_obj', 'keep', 1, 0), "
                "('h_read', 'keep', 1, 0), "
                "('h_clean', 'keep', 1, 0), "
                "('h_owner', 'keep', 2, 0), "
                "('h_null_both', 'keep', 1, 0), "
                "('h_null_obj_hit_read', 'keep', 1, 0), "
                "('h_hit_obj_null_read', 'keep', 1, 0), "
                "('h_empty', 'keep', 1, 0), "
                "('h_null_elem', 'keep', 1, 0)"
            )
            conn.execute(
                "INSERT INTO biz.lineage (view, handle, object_ids, read_ids) VALUES "
                "('orders', 'h_obj', ARRAY['obj:exc1'], '{}'), "
                "('orders', 'h_read', ARRAY['obj:ok'], ARRAY['obj:exc2']), "
                "('orders', 'h_clean', ARRAY['obj:ok'], ARRAY['obj:ok2']), "
                "('orders', 'h_owner', ARRAY['obj:exc1'], ARRAY['obj:exc2']), "
                "('orders', 'h_null_both', NULL, NULL), "
                "('orders', 'h_null_obj_hit_read', NULL, ARRAY['obj:exc2']), "
                "('orders', 'h_hit_obj_null_read', ARRAY['obj:exc1'], NULL), "
                "('orders', 'h_empty', '{}', '{}'), "
                "('orders', 'h_null_elem', ARRAY[NULL, 'obj:ok'], ARRAY[NULL::text])"
            )

            # 1. Empty people_excluded_objects -> 0 leaks
            proxy = _SQLRecorderProxy(conn)
            with proxy.cursor() as cur:
                self.assertEqual(exclusion_leak.business_unmarked(cur), 0)

            # 2. Populate excluded objects (including duplicate object_id across handles)
            conn.execute(
                "INSERT INTO ontology.people_excluded_objects (l1_handle, object_id, reason) VALUES "
                "('l1:1', 'obj:exc1', 'own_unit'), "
                "('l1:2', 'obj:exc1', 'participant'), "
                "('l1:3', 'obj:exc2', 'own_unit')"
            )

            proxy.calls.clear()
            with proxy.cursor() as cur:
                leaked = exclusion_leak.business_unmarked(cur)
            # Matches: h_obj, h_read, h_null_obj_hit_read, h_hit_obj_null_read (4 rows).
            # Excludes: h_owner (already OWNER_KEY), h_clean, h_null_both, h_empty, h_null_elem.
            self.assertEqual(leaked, 4)

            # every id of the set, in parts: the same count one id a statement (12-18)
            with mock.patch.object(exclusion_leak, "SET_CHUNK", 1), conn.cursor() as cur:
                self.assertEqual(exclusion_leak.business_unmarked(cur), 4)

            # the lineage is read through its GIN indexes (``&&`` against a parameter array of
            # the set's ids), never a whole read that unnests every row (12-18: QueryCanceled
            # at the 10 min bound under load; the indexed read is 65 ms live)
            leak_sqls = [q for q, _ in proxy.calls if ".lineage l" in q]
            self.assertTrue(leak_sqls)
            for q in leak_sqls:
                self.assertIn("l.object_ids && %s::text[]", q)
                self.assertIn("l.read_ids && %s::text[]", q)
                self.assertNotIn("unnest(", q)
            conn.execute("CREATE INDEX IF NOT EXISTS lineage_object_ids ON biz.lineage USING gin "
                         "(object_ids)")
            conn.execute("CREATE INDEX IF NOT EXISTS lineage_read_ids ON biz.lineage USING gin "
                         "(read_ids)")
            with conn.transaction():
                conn.execute("SET LOCAL enable_seqscan = off")
                plan = "\n".join(r[0] for r in conn.execute(
                    "EXPLAIN SELECT DISTINCT l.view, l.handle FROM biz.lineage l WHERE "
                    "l.object_ids && %s::text[] OR l.read_ids && %s::text[]",
                    (["obj:exc1"], ["obj:exc1"])).fetchall())
            self.assertIn("lineage_object_ids", plan)
            self.assertIn("lineage_read_ids", plan)

            # 3. After door.exclude(), business_unmarked MUST drop to 0
            moved = door.exclude(conn, "biz")
            self.assertEqual(moved, 4)
            with conn.cursor() as cur:
                self.assertEqual(exclusion_leak.business_unmarked(cur), 0)

    def test_door_exclude_staged_unindexed_table_uses_exists_and_handles_col_objects(self) -> None:
        """``door.exclude(..., staged=(table_next, lineage_next))`` on unindexed staging tables
        uses indexed ``EXISTS`` (never ``array_agg``/``&&``), moves excluded rows to owner-only,
        nulls excluded ``col_objects`` cells, deletes rows with unknown excluded columns, and
        leaves the live table and ``door_state.excluded_at`` untouched."""
        with _scratch_door_db(nullable_lineage_arrays=True) as conn:
            conn.execute(
                "INSERT INTO ontology.people_excluded_objects (l1_handle, object_id, reason) VALUES "
                "('l1:1', 'obj:exc_row', 'own_unit'), "
                "('l1:2', 'obj:exc_read', 'participant'), "
                "('l1:3', 'obj:exc_col', 'own_unit')"
            )
            conn.execute(
                "CREATE TABLE biz.orders_next ("
                "handle text PRIMARY KEY, note text, "
                "access_class integer NOT NULL, col_class integer NOT NULL, "
                "ai_ok boolean NOT NULL DEFAULT true)"
            )
            # Unindexed staging lineage table (just like business_views' lineage_<view>_next!)
            conn.execute(
                "CREATE TABLE biz.lineage_orders_next ("
                "view text NOT NULL, handle text NOT NULL, "
                "object_ids text[], read_ids text[], "
                "col_objects jsonb NOT NULL DEFAULT '{}', "
                "cites jsonb NOT NULL DEFAULT '{}')"
            )
            conn.execute(
                "INSERT INTO biz.orders_next (handle, note, access_class, col_class) VALUES "
                "('h1', 'row_obj_hit', 1, 0), "
                "('h2', 'row_read_hit', 1, 0), "
                "('h3', 'col_hit_note', 1, 0), "
                "('h4', 'unknown_col_hit', 1, 0), "
                "('h5', 'clean_row', 1, 0), "
                "('h6', 'null_arrays', 1, 0), "
                "('h7', 'already_owner', 2, 0)"
            )
            conn.execute(
                "INSERT INTO biz.lineage_orders_next "
                "(view, handle, object_ids, read_ids, col_objects, cites) VALUES "
                "('orders', 'h1', ARRAY['obj:exc_row'], NULL, '{}', '{}'), "
                "('orders', 'h2', NULL, ARRAY['obj:exc_read'], '{}', '{}'), "
                "('orders', 'h3', ARRAY['obj:ok'], '{}', '{\"note\": [\"obj:exc_col\"]}', '{\"note\": \"c1\"}'), "
                "('orders', 'h4', ARRAY['obj:ok'], '{}', '{\"bogus_col\": [\"obj:exc_col\"]}', '{}'), "
                "('orders', 'h5', ARRAY['obj:ok'], ARRAY['obj:ok2'], '{}', '{}'), "
                "('orders', 'h6', NULL, NULL, '{}', '{}'), "
                "('orders', 'h7', ARRAY['obj:exc_row'], '{}', '{}', '{}')"
            )

            proxy = _SQLRecorderProxy(conn)
            gone = door.exclude(
                proxy, "biz", only="orders", record=False,
                staged=("biz.orders_next", "biz.lineage_orders_next"),
            )
            # 1 nulled cell (h3.note) + 1 deleted row (h4 unknown col) + 2 owner_only moves (h1, h2) = 4
            self.assertEqual(gone, 4)

            # Verify SQL never used array_agg or && on staging table and filtered col_objects <> '{}'
            lineage_sqls = [q for q, _ in proxy.calls if "lineage_orders_next" in q]
            self.assertTrue(lineage_sqls)
            for q in lineage_sqls:
                self.assertNotIn("array_agg", q)
                self.assertNotIn("&&", q)
            col_sqls = [q for q in lineage_sqls if "jsonb_each(l.col_objects)" in q]
            self.assertEqual(len(col_sqls), 1)
            self.assertIn("l.col_objects <> '{}'::jsonb", col_sqls[0])

            rows = {
                h: (note, cid) for h, note, cid in conn.execute(
                    "SELECT handle, note, access_class FROM biz.orders_next ORDER BY handle"
                ).fetchall()
            }
            # h4 deleted (unknown col fail-closed)
            self.assertNotIn("h4", rows)
            # h1, h2 moved to owner class (id=2); h7 stayed owner (id=2)
            self.assertEqual(rows["h1"][1], 2)
            self.assertEqual(rows["h2"][1], 2)
            self.assertEqual(rows["h7"][1], 2)
            # h3 stayed class 1, note nulled and col_objects/cites stripped
            self.assertEqual(rows["h3"], (None, 1))
            col_obj, cites = conn.execute(
                "SELECT col_objects, cites FROM biz.lineage_orders_next WHERE handle = 'h3'"
            ).fetchone()
            self.assertEqual(col_obj, {})
            self.assertEqual(cites, {})
            # h5, h6 untouched
            self.assertEqual(rows["h5"], ("clean_row", 1))
            self.assertEqual(rows["h6"], ("null_arrays", 1))
            # excluded_at not recorded for staged
            self.assertIsNone(
                conn.execute("SELECT excluded_at FROM biz.door_state").fetchone()[0]
            )

    def test_door_exclude_among_plan_selection_empty_small_and_large(self) -> None:
        """``door.exclude(..., among=...)``:
        - empty ``among=[]`` short-circuits with ZERO ``biz.lineage`` queries and records stamp;
        - small ``among`` with ``only=None`` (<= _GIN_AMONG_MAX) uses GIN ``&&``;
        - small ``among`` with ``only='orders'`` (<= _GIN_AMONG_VIEW_MAX) uses GIN ``&&``;
        - large ``among`` (> _GIN_AMONG_VIEW_MAX with ``only`` or > _GIN_AMONG_MAX without ``only``)
          switches to hashed ``EXISTS (... o.id = ANY(%(among)s::text[]))`` and produces identical
          results without O(N*M) linear array overlap."""
        with _scratch_door_db() as conn:
            conn.execute(
                "INSERT INTO biz.orders (handle, note, access_class, col_class) VALUES "
                "('o1', 'n1', 1, 0), ('o2', 'n2', 1, 0), ('o3', 'n3', 1, 0), ('o4', 'n4', 1, 0)"
            )
            conn.execute(
                "INSERT INTO biz.invoices (handle, note, access_class, col_class) VALUES "
                "('i1', 'n1', 1, 0), ('i2', 'n2', 1, 0)"
            )
            conn.execute(
                "INSERT INTO biz.lineage (view, handle, object_ids, read_ids) VALUES "
                "('orders', 'o1', ARRAY['obj:a1'], '{}'), "
                "('orders', 'o2', ARRAY['obj:ok'], ARRAY['obj:a2']), "
                "('orders', 'o3', ARRAY['obj:a3'], '{}'), "
                "('orders', 'o4', ARRAY['obj:a4'], '{}'), "
                "('invoices', 'i1', ARRAY['obj:a1'], '{}'), "
                "('invoices', 'i2', ARRAY['obj:a5'], '{}')"
            )

            # 1. Empty among=[] -> ZERO biz.lineage queries, stamp recorded
            proxy = _SQLRecorderProxy(conn)
            self.assertEqual(door.exclude(proxy, "biz", among=[]), 0)
            self.assertEqual(
                [q for q, _ in proxy.calls if "biz.lineage" in q],
                [],
                "Empty among must not scan biz.lineage",
            )
            self.assertEqual(
                conn.execute("SELECT excluded_at FROM biz.door_state").fetchone()[0],
                '["tag-v1", 42]',
            )

            # 2. Small among + only=None -> uses GIN && for Query 1 and view_hit, hits o1 + i1
            proxy.calls.clear()
            moved = door.exclude(proxy, "biz", among=["obj:a1"])
            self.assertEqual(moved, 2)
            sel_views = [
                q for q, _ in proxy.calls if "SELECT DISTINCT l.view FROM biz.lineage" in q
            ]
            self.assertEqual(len(sel_views), 1)
            self.assertIn("l.object_ids && %(among)s::text[]", sel_views[0])
            self.assertEqual(
                conn.execute("SELECT access_class FROM biz.orders WHERE handle = 'o1'").fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT access_class FROM biz.invoices WHERE handle = 'i1'").fetchone()[0],
                2,
            )

            # 3. Small among + only='orders' (<= _GIN_AMONG_VIEW_MAX) -> uses GIN &&, hits o2
            proxy.calls.clear()
            moved = door.exclude(proxy, "biz", only="orders", record=False, among=["obj:a2"])
            self.assertEqual(moved, 1)
            sel_views = [
                q for q, _ in proxy.calls if "SELECT DISTINCT l.view FROM biz.lineage" in q
            ]
            self.assertEqual(len(sel_views), 1)
            self.assertIn("l.object_ids && %(among)s::text[]", sel_views[0])
            self.assertEqual(
                conn.execute("SELECT access_class FROM biz.orders WHERE handle = 'o2'").fetchone()[0],
                2,
            )

            # 4. Large among (> _GIN_AMONG_VIEW_MAX) + only='orders' -> uses hashed EXISTS = ANY
            big_view_among = ["obj:a3"] + [f"obj:pad:{i}" for i in range(door._GIN_AMONG_VIEW_MAX + 10)]
            proxy.calls.clear()
            moved = door.exclude(proxy, "biz", only="orders", record=False, among=big_view_among)
            self.assertEqual(moved, 1)
            sel_views = [
                q for q, _ in proxy.calls if "SELECT DISTINCT l.view FROM biz.lineage" in q
            ]
            self.assertEqual(len(sel_views), 1)
            self.assertIn("EXISTS (SELECT 1 FROM unnest(", sel_views[0])
            self.assertIn("o.id = ANY(%(among)s::text[])", sel_views[0])
            self.assertNotIn("&&", sel_views[0])
            self.assertEqual(
                conn.execute("SELECT access_class FROM biz.orders WHERE handle = 'o3'").fetchone()[0],
                2,
            )

            # 5. Large among (> _GIN_AMONG_MAX) + only=None -> uses hashed EXISTS = ANY, hits o4 + i2
            big_all_among = ["obj:a4", "obj:a5"] + [f"obj:pad:{i}" for i in range(door._GIN_AMONG_MAX + 10)]
            proxy.calls.clear()
            moved = door.exclude(proxy, "biz", among=big_all_among)
            self.assertEqual(moved, 2)
            sel_views = [
                q for q, _ in proxy.calls if "SELECT DISTINCT l.view FROM biz.lineage" in q
            ]
            self.assertEqual(len(sel_views), 1)
            self.assertIn("EXISTS (SELECT 1 FROM unnest(", sel_views[0])
            self.assertNotIn("&&", sel_views[0])
            self.assertEqual(
                conn.execute("SELECT access_class FROM biz.orders WHERE handle = 'o4'").fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT access_class FROM biz.invoices WHERE handle = 'i2'").fetchone()[0],
                2,
            )

    def test_door_exclude_whole_set_small_uses_index_large_keeps_probe(self) -> None:
        """The whole set (``among=None``) of at most ``_GIN_AMONG_MAX`` objects is tested by
        the lineage's object-id indexes (``&&``), a larger one by the per-row probe; both
        decide the same rows (12-18: 12 objects in the live set, the probe read every lineage
        row of the view to find none)."""
        from unittest import mock
        for limit, indexed in ((door._GIN_AMONG_MAX, True), (1, False)):
            with self.subTest(limit=limit), _scratch_door_db() as conn:
                conn.execute(
                    "INSERT INTO ontology.people_excluded_objects (l1_handle, object_id, reason) "
                    "VALUES ('l1:1', 'obj:a1', 'own_unit'), ('l1:2', 'obj:a2', 'participant')")
                conn.execute(
                    "INSERT INTO biz.orders (handle, note, access_class, col_class) VALUES "
                    "('o1', 'n1', 1, 0), ('o2', 'n2', 1, 0), ('o3', 'n3', 1, 0)")
                conn.execute(
                    "INSERT INTO biz.lineage (view, handle, object_ids, read_ids, col_objects) "
                    "VALUES ('orders', 'o1', ARRAY['obj:a1'], '{}', '{}'), "
                    "('orders', 'o2', ARRAY['obj:ok'], ARRAY['obj:a2'], '{}'), "
                    "('orders', 'o3', ARRAY['obj:ok'], '{}', '{\"note\": [\"obj:a1\"]}')")
                proxy = _SQLRecorderProxy(conn)
                with mock.patch.object(door, "_GIN_AMONG_MAX", limit):
                    moved = door.exclude(proxy, "biz")
                self.assertEqual(moved, 3)   # o1, o2 the owner's; o3's note emptied
                got = dict(conn.execute(
                    "SELECT handle, (access_class, note)::text FROM biz.orders").fetchall())
                self.assertEqual(got, {"o1": "(2,n1)", "o2": "(2,n2)", "o3": "(1,)"})
                sel = [q for q, _ in proxy.calls if "SELECT DISTINCT l.view FROM biz.lineage" in q]
                self.assertEqual(len(sel), 1)
                self.assertEqual("&&" in sel[0], indexed)
                self.assertEqual("JOIN ontology.people_excluded_objects" in sel[0], not indexed)
                self.assertEqual(
                    conn.execute("SELECT excluded_at FROM biz.door_state").fetchone()[0],
                    '["tag-v1", 42]')

    def test_door_exclude_staged_on_served_lineage_reads_and_decides_stage_rows_only(self) -> None:
        """``staged=(stage, '<schema>.lineage')`` (``page_items.apply``): only the stage's rows'
        lineage is read and decided; the served lineage's other rows of the view are not read
        (every apply used to read the whole view's lineage three times) and not changed."""
        with _scratch_door_db() as conn:
            conn.execute(
                "INSERT INTO ontology.people_excluded_objects (l1_handle, object_id, reason) "
                "VALUES ('l1:1', 'obj:x', 'own_unit')")
            conn.execute("CREATE UNLOGGED TABLE biz.orders_stage (LIKE biz.orders INCLUDING DEFAULTS)")
            conn.execute(
                "INSERT INTO biz.orders_stage (handle, note, access_class, col_class) VALUES "
                "('s1', 'n1', 1, 0), ('s2', 'n2', 1, 0), ('s3', 'n3', 1, 0)")
            conn.execute(
                "INSERT INTO biz.lineage (view, handle, object_ids, read_ids, col_objects) VALUES "
                "('orders', 's1', ARRAY['obj:x'], '{}', '{}'), "
                "('orders', 's2', ARRAY['obj:ok'], '{}', '{\"note\": [\"obj:x\"]}'), "
                "('orders', 's3', ARRAY['obj:ok'], '{}', '{}'), "
                "('orders', 'other', ARRAY['obj:x'], '{}', '{\"note\": [\"obj:x\"]}')")
            proxy = _SQLRecorderProxy(conn)
            gone = door.exclude(proxy, "biz", only="orders", record=False,
                                staged=("biz.orders_stage", "biz.lineage"))
            self.assertEqual(gone, 2)   # s1 the owner's, s2's note emptied
            got = dict(conn.execute(
                "SELECT handle, (access_class, note)::text FROM biz.orders_stage").fetchall())
            self.assertEqual(got, {"s1": "(2,n1)", "s2": "(1,)", "s3": "(1,n3)"})
            # the served row outside the stage: its lineage untouched
            self.assertEqual(conn.execute(
                "SELECT col_objects FROM biz.lineage WHERE handle = 'other'").fetchone()[0],
                {"note": ["obj:x"]})
            reads = [q for q, _ in proxy.calls if "FROM biz.lineage l" in q]
            self.assertEqual(len(reads), 3)   # the views, the cells, the owner's rows
            for q in reads:
                self.assertIn("l.handle IN (SELECT st.handle FROM biz.orders_stage st)", q)


if __name__ == "__main__":
    unittest.main()
