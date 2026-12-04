"""Wave 27D: Eliminate 32-minute ``door.reader_scope`` ``biz.lineage`` stampede on
dead or unscoped ``dclasses`` while preserving 100% fail-closed document ACL parity.

Evidence label: isolated-fixture (fake connections + throwaway scratch Postgres DB, zero live data).
"""
from __future__ import annotations

import unittest

from operating.pg import door, meta_cache


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeDoorPG:
    """Minimal recording DB double for ``door.reader_scope`` unit tests."""

    def __init__(
        self,
        *,
        access_classes,
        col_classes=((0, {}, {}),),
        class_counts=(),
        door_views=(),
        lineage_rows=(),
        revoked=0,
    ) -> None:
        self.access_classes = list(access_classes)
        self.col_classes = list(col_classes)
        self.class_counts = list(class_counts)
        self.door_views = list(door_views)
        self.lineage_rows = list(lineage_rows)
        self.revoked = revoked
        self.calls: list[tuple[str, object]] = []

    def execute(self, sql: str, params=None):
        norm = " ".join(sql.split())
        self.calls.append((norm, params))
        low = norm.lower()
        if f"from biz.{door.CLASSES}" in low:
            return _FakeResult([
                (cid, aks, rms, dms)
                for cid, aks, rms, dms, blocked in self.access_classes
                if not blocked
            ])
        if f"from biz.{door.COUNTS}" in low:
            return _FakeResult(self.class_counts)
        if f"from biz.{door.LINEAGE}" in low:
            views, hidden = params
            vset, hset = set(views), set(hidden)
            hits = sorted({
                handle
                for view, handle, obj_ids, read_ids in self.lineage_rows
                if view in vset and (set(obj_ids or ()) | set(read_ids or ())) & hset
            })
            return _FakeResult([(h,) for h in hits])
        if f"from biz.{door.COL_CLASSES}" in low:
            return _FakeResult(self.col_classes)
        if f"from biz.{door.VIEWS_TABLE}" in low:
            return _FakeResult(self.door_views)
        if "information_schema.columns" in low:
            return _FakeResult([(1,)])
        if f"select revoked from biz.{door.STATE}" in low:
            return _FakeResult([(self.revoked,)])
        raise AssertionError(f"Unexpected SQL in fake PG: {norm}")


class _CountingConnProxy:
    """Thin proxy around a real ``psycopg.Connection`` recording SQL + params."""

    def __init__(self, real) -> None:
        self._real = real
        self.calls: list[tuple[str, object]] = []

    @property
    def info(self):
        return self._real.info

    def execute(self, sql: str, params=None):
        self.calls.append((" ".join(str(sql).split()), params))
        if params is None:
            return self._real.execute(sql)
        return self._real.execute(sql, params)

    def lineage_calls(self) -> list[tuple[str, object]]:
        return [
            (q, p) for q, p in self.calls
            if "biz.lineage" in q.lower()
        ]

    def counts_calls(self) -> list[tuple[str, object]]:
        return [
            (q, p) for q, p in self.calls
            if "biz.class_counts" in q.lower()
        ]


class DoorDclassUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        meta_cache.clear_all()
        door._HAS_REVOKED.clear()
        self.addCleanup(meta_cache.clear_all)
        self.addCleanup(door._HAS_REVOKED.clear)

    def test_dead_zero_row_unreadable_classes_fail_closed_with_zero_lineage_queries(self) -> None:
        """Append-only ``UNREADABLE`` classes with 0 live rows (absent or rows=0 in
        ``class_counts``) must execute ZERO queries against ``biz.lineage`` AND be omitted
        from ``plx.dclasses`` / ``plx.dheld`` so any uncounted row fails closed."""
        pg = _FakeDoorPG(
            access_classes=[
                (1, ["k:open"], ["[]"], [], False),
                (2, ["k:open"], ["[]"], [door.UNREADABLE], False),  # absent from class_counts
                (3, ["k:open"], ["[]"], [door.UNREADABLE], False),  # explicit rows=0
            ],
            class_counts=[
                ("customers", 1, 0, 120),
                ("mission_control_items", 3, 0, 0),
            ],
            door_views=[("customers", []), ("mission_control_items", [])],
            lineage_rows=[
                ("mission_control_items", "mc:1", ["MCTask:1"], []),
                ("records", "rec:1", ["SharePointFile:secret"], []),
            ],
        )
        got = door.reader_scope(
            pg, "biz",
            audience_keys=["k:open"],
            marking_sets=["[]"],
            held=(),
            holds_every_doc=False,
            hidden_docs=["SharePointFile:secret", "MCTask:1"],
            docs_known=True,
        )
        lineage_sql = [q for q, _ in pg.calls if "biz.lineage" in q.lower()]
        counts_sql = [q for q, _ in pg.calls if "biz.class_counts" in q.lower()]
        self.assertEqual(lineage_sql, [], "0-row UNREADABLE classes must never query biz.lineage")
        self.assertEqual(len(counts_sql), 1, "class_counts must be queried only once")
        self.assertEqual(got["settings"]["plx.classes"], "{1}")
        self.assertEqual(got["settings"]["plx.dclasses"], "{}")
        self.assertEqual(got["settings"][door.DHELD], "{}")
        self.assertEqual(got["settings"]["plx.d_hidden"], "{}")

    def test_live_dclass_rows_scope_lineage_strictly_to_active_views_with_hashed_any(self) -> None:
        """When ``class_counts`` has ``rows > 0`` for held ``dclasses``, only those active
        ``dclasses`` enter ``plx.dclasses`` / ``plx.dheld``, ``biz.lineage`` is queried ONLY
        for ``active_dclass_views`` via ``LATERAL unnest`` + ``o.id = ANY(%s::text[])``, and
        ``plx.d_hidden`` receives exact handles from both ``object_ids`` and ``read_ids``."""
        pg = _FakeDoorPG(
            access_classes=[
                (1, ["k:open"], ["[]"], [], False),
                (9, ["k:open"], ["[]"], [door.UNREADABLE], False),   # dead 0-row dclass
                (10, ["k:open"], ["[]"], [door.UNREADABLE], False),  # live dclass
                (11, ["k:other"], ["[]"], [door.UNREADABLE], False), # not held by this reader
            ],
            class_counts=[
                ("records", 1, 0, 36_000_000),
                ("customers", 1, 0, 4_000),
                ("mission_control_items", 9, 0, 0),
                ("mission_control_items", 10, 0, 8_212),
                ("sales_orders", 11, 0, 50),  # dclass 11 is NOT held by this reader
            ],
            door_views=[
                ("records", []),
                ("customers", []),
                ("mission_control_items", []),
                ("sales_orders", []),
            ],
            lineage_rows=[
                ("mission_control_items", "mc:obj-hit", ["MCTask:secret-obj"], []),
                ("mission_control_items", "mc:read-hit", ["MCTask:ok"], ["Email:secret-read"]),
                ("mission_control_items", "mc:clean", ["MCTask:ok"], ["Email:ok"]),
                ("records", "rec:unrelated", ["MCTask:secret-obj"], ["Email:secret-read"]),
                ("sales_orders", "so:unheld-class", ["MCTask:secret-obj"], []),
            ],
        )
        got = door.reader_scope(
            pg, "biz",
            audience_keys=["k:open"],
            marking_sets=["[]"],
            held=(),
            holds_every_doc=False,
            hidden_docs=["MCTask:secret-obj", "Email:secret-read"],
            docs_known=True,
        )
        lineage_calls = [(q, p) for q, p in pg.calls if "biz.lineage" in q.lower()]
        self.assertEqual(len(lineage_calls), 1)
        sql, params = lineage_calls[0]
        self.assertIn("l.view = ANY(%s::text[])", sql)
        self.assertIn("LATERAL unnest(", sql)
        self.assertIn("o.id = ANY(%s::text[])", sql)
        self.assertNotIn("&&", sql, "Must avoid GIN BitmapOr / O(N*M) array overlap operator")
        self.assertEqual(params[0], ["mission_control_items"])
        self.assertEqual(params[1], ["Email:secret-read", "MCTask:secret-obj"])
        # Dead dclass 9 must NOT be admitted; only active dclass 10 is in plx.dclasses / DHELD
        self.assertEqual(got["settings"]["plx.dclasses"], "{10}")
        self.assertEqual(got["settings"][door.DHELD], "{[10,11)}")
        self.assertEqual(got["settings"]["plx.d_hidden"], '{"mc:obj-hit","mc:read-hit"}')

    def test_empty_hidden_docs_with_live_dclasses_executes_zero_lineage_queries(self) -> None:
        """When ``hidden_docs`` is empty (e.g. reader holds every doc marking and no
        own-issued documents are hidden), ``biz.lineage`` must NOT be queried even when
        ``active_dclasses`` has live rows."""
        pg = _FakeDoorPG(
            access_classes=[(10, ["k:open"], ["[]"], [door.UNREADABLE], False)],
            class_counts=[("mission_control_items", 10, 0, 8_212)],
            door_views=[("mission_control_items", [])],
            lineage_rows=[("mission_control_items", "mc:1", ["MCTask:1"], [])],
        )
        got = door.reader_scope(
            pg, "biz",
            audience_keys=["k:open"],
            marking_sets=["[]"],
            held=(),
            holds_every_doc=True,
            hidden_docs=[],
            docs_known=True,
        )
        self.assertEqual([q for q, _ in pg.calls if "biz.lineage" in q.lower()], [])
        self.assertEqual(got["settings"]["plx.dclasses"], "{10}")
        self.assertEqual(got["settings"][door.DHELD], "{[10,11)}")
        self.assertEqual(got["settings"]["plx.d_hidden"], "{}")

    def test_docs_known_false_fails_closed_without_querying_lineage(self) -> None:
        pg = _FakeDoorPG(
            access_classes=[(10, ["k:open"], ["[]"], [door.UNREADABLE], False)],
            class_counts=[("mission_control_items", 10, 0, 500)],
            door_views=[("mission_control_items", [])],
            lineage_rows=[("mission_control_items", "mc:1", ["MCTask:1"], [])],
        )
        got = door.reader_scope(
            pg, "biz",
            audience_keys=["k:open"],
            marking_sets=["[]"],
            held=(),
            holds_every_doc=False,
            hidden_docs=lambda: (["MCTask:1"], False),
        )
        self.assertEqual(got["settings"]["plx.dclasses"], "{}")
        self.assertEqual(got["settings"][door.DHELD], "{}")
        self.assertEqual(got["settings"]["plx.d_hidden"], "{}")
        self.assertTrue(got["docs"])
        self.assertEqual([q for q, _ in pg.calls if "biz.lineage" in q.lower()], [])

    def test_multiple_active_dclass_views_and_overlapping_empty_null_arrays(self) -> None:
        pg = _FakeDoorPG(
            access_classes=[
                (10, ["k:open"], ["[]"], [door.UNREADABLE], False),
                (12, ["k:open"], ["[]"], [door.UNREADABLE], False),
            ],
            class_counts=[
                ("mission_control_items", 10, 0, 10),
                ("sales_orders", 12, 0, 5),
                ("customers", 10, 0, 0),
            ],
            door_views=[
                ("mission_control_items", []),
                ("sales_orders", []),
                ("customers", []),
            ],
            lineage_rows=[
                ("mission_control_items", "shared:1", ["Email:bad"], ["Email:bad"]),
                ("sales_orders", "shared:1", None, ["Email:bad"]),
                ("sales_orders", "so:empty", [], []),
                ("sales_orders", "so:null-obj", None, ["SharePointFile:bad2"]),
                ("mission_control_items", "mc:null-read", ["SharePointFile:bad2"], None),
                ("customers", "cust:inactive", ["Email:bad"], ["SharePointFile:bad2"]),
            ],
        )
        got = door.reader_scope(
            pg, "biz",
            audience_keys=["k:open"],
            marking_sets=["[]"],
            held=(),
            holds_every_doc=False,
            hidden_docs=["Email:bad", "SharePointFile:bad2"],
            docs_known=True,
        )
        lineage_calls = [(q, p) for q, p in pg.calls if "biz.lineage" in q.lower()]
        self.assertEqual(len(lineage_calls), 1)
        self.assertEqual(lineage_calls[0][1][0], ["mission_control_items", "sales_orders"])
        self.assertEqual(got["settings"]["plx.dclasses"], "{10,12}")
        self.assertEqual(
            got["settings"]["plx.d_hidden"],
            '{"mc:null-read","shared:1","so:null-obj"}',
        )


class DoorDclassPostgresTests(unittest.TestCase):
    """Real Postgres verification of fail-closed ``active_dclasses``, PK-scoped ``biz.lineage``
    plan, 0-query skip on dead ``UNREADABLE`` classes / empty ``hidden_docs``, multi-view
    NULL/empty array handling, and exact ``held_class_sql`` ACL enforcement."""

    @classmethod
    def setUpClass(cls) -> None:
        import psycopg
        from operating.tests import pg_testdb

        cls.pg_testdb = pg_testdb
        cls.db, cls.dsn = pg_testdb.create_db()
        cls.conn = psycopg.connect(cls.dsn, autocommit=True)
        c = cls.conn
        c.execute("CREATE SCHEMA biz")
        c.execute(
            "CREATE TABLE biz.access_classes ("
            "id int4 PRIMARY KEY, audience_keys text[] NOT NULL, rec_marks text[] NOT NULL, "
            "doc_marks text[] NOT NULL DEFAULT '{}', blocked boolean NOT NULL DEFAULT false)"
        )
        c.execute(
            "CREATE TABLE biz.col_classes ("
            "id int4 PRIMARY KEY, marks jsonb NOT NULL DEFAULT '{}', needs jsonb NOT NULL DEFAULT '{}')"
        )
        c.execute("INSERT INTO biz.col_classes (id, marks, needs) VALUES (0, '{}', '{}')")
        c.execute(
            "CREATE TABLE biz.door_state ("
            "one boolean PRIMARY KEY DEFAULT true CHECK (one), stamp bigint NOT NULL, "
            "excluded_at text, revoked bigint NOT NULL DEFAULT 0)"
        )
        c.execute("INSERT INTO biz.door_state (one, stamp, excluded_at, revoked) VALUES (true, 1, '[]', 0)")
        c.execute("CREATE TABLE biz.door_views (view text PRIMARY KEY, masked text[] NOT NULL)")
        c.execute(
            "CREATE TABLE biz.class_counts ("
            "view text NOT NULL, access_class int4 NOT NULL, col_class int4 NOT NULL, "
            "rows bigint NOT NULL, PRIMARY KEY (view, access_class, col_class))"
        )
        c.execute(
            "CREATE TABLE biz.lineage ("
            "view text NOT NULL, handle text NOT NULL, "
            "object_ids text[], read_ids text[], "
            "PRIMARY KEY (view, handle))"
        )
        c.execute("CREATE INDEX lineage_object_ids ON biz.lineage USING gin (object_ids)")
        c.execute("CREATE INDEX lineage_read_ids ON biz.lineage USING gin (read_ids)")
        c.execute(
            "CREATE TABLE biz.mission_control_items ("
            "handle text PRIMARY KEY, title text NOT NULL, "
            "access_class int4 NOT NULL, col_class int4 NOT NULL DEFAULT 0, "
            "ai_ok boolean NOT NULL DEFAULT true)"
        )
        c.execute(
            f"CREATE VIEW biz.mc_guarded WITH (security_barrier) AS "
            f"SELECT t.handle, t.title FROM biz.mission_control_items t "
            f"WHERE {door.held_class_sql('t')}"
        )

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.conn.close()
        except Exception:
            pass
        cls.pg_testdb.drop_db(cls.db)

    def setUp(self) -> None:
        meta_cache.clear_all()
        door._HAS_REVOKED.clear()
        self.addCleanup(meta_cache.clear_all)
        self.addCleanup(door._HAS_REVOKED.clear)
        c = self.conn
        c.execute("TRUNCATE biz.access_classes, biz.class_counts, biz.lineage, biz.door_views, biz.mission_control_items")
        c.execute("UPDATE biz.door_state SET stamp = stamp + 1")

    def _query_guarded(self, settings: dict[str, str]) -> list[str]:
        with self.conn.transaction():
            for k, v in settings.items():
                self.conn.execute("SELECT set_config(%s, %s, true)", (k, v))
            return [r[0] for r in self.conn.execute(
                "SELECT handle FROM biz.mc_guarded ORDER BY handle"
            ).fetchall()]

    def test_pg_dead_dclass_fails_closed_and_live_dclass_enforces_exact_acl_and_pk_plan(self) -> None:
        c = self.conn
        c.execute(
            "INSERT INTO biz.access_classes (id, audience_keys, rec_marks, doc_marks, blocked) VALUES "
            "(1, ARRAY['k:open'], ARRAY['[]'], '{}', false), "
            "(2, ARRAY['k:open'], ARRAY['[]'], ARRAY[%s], false)",
            (door.UNREADABLE,),
        )
        c.execute("INSERT INTO biz.door_views VALUES ('mission_control_items', '{}'), ('records', '{}')")
        # Populate a large unrelated view ('records') + small 'mission_control_items' view
        c.execute(
            "INSERT INTO biz.lineage (view, handle, object_ids, read_ids) "
            "SELECT 'records', 'rec:' || g, ARRAY['SharePointFile:rec-' || g], '{}'::text[] "
            "FROM generate_series(1, 5000) g"
        )
        c.execute(
            "INSERT INTO biz.lineage (view, handle, object_ids, read_ids) VALUES "
            "('mission_control_items', 'mc:h1', ARRAY['MCTask:hidden-obj'], '{}'::text[]), "
            "('mission_control_items', 'mc:h2', ARRAY['MCTask:ok-2'], ARRAY['Email:hidden-read']), "
            "('mission_control_items', 'mc:h3', ARRAY['MCTask:ok-3'], ARRAY['Email:ok-3'])"
        )
        c.execute(
            "INSERT INTO biz.mission_control_items (handle, title, access_class) VALUES "
            "('mc:h1', 'Hidden via object_ids', 2), "
            "('mc:h2', 'Hidden via read_ids', 2), "
            "('mc:h3', 'Visible task', 2)"
        )
        c.execute("ANALYZE biz.lineage")

        hidden = [
            "MCTask:hidden-obj",
            "Email:hidden-read",
            "SharePointFile:rec-42",
            *(f"SharePointFile:synth-{i:05d}" for i in range(5000)),
        ]

        # Phase 1: class 2 has 0 live rows in class_counts -> ZERO biz.lineage queries
        # AND omitted from plx.dclasses/plx.dheld so even stale rows fail closed (visible == [])
        c.execute(
            "INSERT INTO biz.class_counts (view, access_class, col_class, rows) VALUES "
            "('records', 1, 0, 5000), ('mission_control_items', 2, 0, 0)"
        )
        proxy_dead = _CountingConnProxy(c)
        dead_scope = door.reader_scope(
            proxy_dead, "biz",
            audience_keys=["k:open"],
            marking_sets=["[]"],
            held=(),
            holds_every_doc=False,
            hidden_docs=hidden,
            docs_known=True,
        )
        self.assertEqual(proxy_dead.lineage_calls(), [])
        self.assertEqual(len(proxy_dead.counts_calls()), 1)
        self.assertEqual(dead_scope["settings"]["plx.dclasses"], "{}")
        self.assertEqual(dead_scope["settings"][door.DHELD], "{}")
        self.assertEqual(dead_scope["settings"]["plx.d_hidden"], "{}")
        self.assertEqual(self._query_guarded(dead_scope["settings"]), [])

        # Phase 2: class 2 now has live rows (rows=3) in mission_control_items
        c.execute(
            "UPDATE biz.class_counts SET rows = 3 "
            "WHERE view = 'mission_control_items' AND access_class = 2"
        )
        proxy_live = _CountingConnProxy(c)
        live_scope = door.reader_scope(
            proxy_live, "biz",
            audience_keys=["k:open"],
            marking_sets=["[]"],
            held=(),
            holds_every_doc=False,
            hidden_docs=hidden,
            docs_known=True,
        )
        lin_calls = proxy_live.lineage_calls()
        self.assertEqual(len(lin_calls), 1)
        lin_sql, lin_params = lin_calls[0]
        self.assertEqual(lin_params[0], ["mission_control_items"])
        self.assertEqual(live_scope["settings"]["plx.dclasses"], "{2}")
        self.assertEqual(live_scope["settings"][door.DHELD], "{[2,3)}")
        self.assertEqual(live_scope["settings"]["plx.d_hidden"], '{"mc:h1","mc:h2"}')

        # Verify Postgres planner uses PK (lineage_pkey), NEVER the GIN indexes!
        plan = "\n".join(
            r[0] for r in c.execute("EXPLAIN " + lin_sql, lin_params).fetchall()
        )
        self.assertIn("lineage_pkey", plan, f"Expected PK scan on biz.lineage, got:\n{plan}")
        self.assertNotIn("lineage_object_ids", plan, f"Must not scan GIN index, got:\n{plan}")
        self.assertNotIn("lineage_read_ids", plan, f"Must not scan GIN index, got:\n{plan}")

        # Verify exact guarded-view ACL semantics via door.held_class_sql
        self.assertEqual(self._query_guarded(live_scope["settings"]), ["mc:h3"])

        # Phase 3: empty hidden_docs with live dclasses -> ZERO biz.lineage queries, all 3 visible
        proxy_empty = _CountingConnProxy(c)
        empty_scope = door.reader_scope(
            proxy_empty, "biz",
            audience_keys=["k:open"],
            marking_sets=["[]"],
            held=(),
            holds_every_doc=True,
            hidden_docs=[],
            docs_known=True,
        )
        self.assertEqual(proxy_empty.lineage_calls(), [])
        self.assertEqual(empty_scope["settings"]["plx.dclasses"], "{2}")
        self.assertEqual(empty_scope["settings"]["plx.d_hidden"], "{}")
        self.assertEqual(self._query_guarded(empty_scope["settings"]), ["mc:h1", "mc:h2", "mc:h3"])

    def test_pg_multiple_active_dclass_views_with_overlapping_empty_and_null_arrays(self) -> None:
        c = self.conn
        c.execute(
            "INSERT INTO biz.access_classes (id, audience_keys, rec_marks, doc_marks, blocked) VALUES "
            "(2, ARRAY['k:open'], ARRAY['[]'], ARRAY[%s], false), "
            "(3, ARRAY['k:open'], ARRAY['[]'], ARRAY[%s], false)",
            (door.UNREADABLE, door.UNREADABLE),
        )
        c.execute(
            "INSERT INTO biz.door_views VALUES "
            "('mission_control_items', '{}'), ('sales_orders', '{}'), ('customers', '{}')"
        )
        c.execute(
            "INSERT INTO biz.class_counts (view, access_class, col_class, rows) VALUES "
            "('mission_control_items', 2, 0, 3), "
            "('sales_orders', 3, 0, 3), "
            "('customers', 2, 0, 0)"
        )
        c.execute(
            "INSERT INTO biz.lineage (view, handle, object_ids, read_ids) VALUES "
            "('mission_control_items', 'h:overlap', ARRAY['Email:bad', 'MCTask:ok'], ARRAY['Email:bad']), "
            "('mission_control_items', 'h:null-read', ARRAY['SharePointFile:bad2'], NULL), "
            "('mission_control_items', 'h:empty', '{}'::text[], '{}'::text[]), "
            "('sales_orders', 'h:overlap', NULL, ARRAY['Email:bad']), "
            "('sales_orders', 'h:null-obj', NULL, ARRAY['SharePointFile:bad2']), "
            "('sales_orders', 'h:both-null', NULL, NULL), "
            "('customers', 'h:inactive-view', ARRAY['Email:bad'], ARRAY['SharePointFile:bad2'])"
        )
        proxy = _CountingConnProxy(c)
        got = door.reader_scope(
            proxy, "biz",
            audience_keys=["k:open"],
            marking_sets=["[]"],
            held=(),
            holds_every_doc=False,
            hidden_docs=["Email:bad", "SharePointFile:bad2"],
            docs_known=True,
        )
        lin_calls = proxy.lineage_calls()
        self.assertEqual(len(lin_calls), 1)
        self.assertEqual(lin_calls[0][1][0], ["mission_control_items", "sales_orders"])
        self.assertEqual(got["settings"]["plx.dclasses"], "{2,3}")
        self.assertEqual(got["settings"][door.DHELD], "{[2,4)}")
        self.assertEqual(
            got["settings"]["plx.d_hidden"],
            '{"h:null-obj","h:null-read","h:overlap"}',
        )


if __name__ == "__main__":
    unittest.main()
