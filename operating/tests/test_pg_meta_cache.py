"""Tests for watermark-keyed, DB-isolated, fail-closed Postgres metadata caches
(``operating.pg.meta_cache`` and its 5 call-site integrations).

Evidence label: isolated-fixture (synthetic rows in throwaway scratch DBs, zero live data).
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from operating.pg import meta_cache

ROOT = Path(__file__).resolve().parents[2]


class _CountingConnProxy:
    """Thin proxy around a real ``psycopg.Connection`` that counts SQL executions."""

    def __init__(self, real: object) -> None:
        self._real = real
        self.queries: list[str] = []

    @property
    def info(self):
        return self._real.info  # type: ignore[attr-defined]

    def execute(self, sql: str, params=None):
        self.queries.append(str(sql))
        if params is None:
            return self._real.execute(sql)  # type: ignore[attr-defined]
        return self._real.execute(sql, params)  # type: ignore[attr-defined]

    def rollback(self):
        return self._real.rollback()  # type: ignore[attr-defined]

    def commit(self):
        return self._real.commit()  # type: ignore[attr-defined]

    def count_matching(self, needle: str) -> int:
        low = needle.lower()
        return sum(1 for q in self.queries if low in " ".join(q.lower().split()))


class UnitCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        meta_cache.clear_all()
        self.addCleanup(meta_cache.clear_all)

    def test_ttl_clamped_to_safety_bound_and_expires(self) -> None:
        c = meta_cache.WatermarkCache(max_entries=4, ttl_s=999.0)
        self.assertLessEqual(c._ttl_s, meta_cache.MAX_SAFETY_TTL_S)
        calls = 0

        def compute() -> int:
            nonlocal calls
            calls += 1
            return calls

        self.assertEqual(c.get_or_compute(("k", 1), compute, ttl_s=0.05), 1)
        self.assertEqual(c.get_or_compute(("k", 1), compute, ttl_s=0.05), 1)
        self.assertEqual(calls, 1)
        time.sleep(0.07)
        self.assertEqual(c.get_or_compute(("k", 1), compute, ttl_s=0.05), 2)
        self.assertEqual(calls, 2)

    def test_a_superseded_watermarks_copy_is_dropped_once_past_the_ttl(self) -> None:
        # Live 12-15: the door's class caches held 32 copies (~65 MB each), one per
        # watermark the door had moved through, none of them ever read again.
        c = meta_cache.WatermarkCache(max_entries=32)
        now = [1000.0]
        with mock.patch.object(meta_cache.time, "monotonic", lambda: now[0]):
            for wm in range(5):
                c.get_or_compute(("db", "biz", wm), lambda: object())
                now[0] += meta_cache.MAX_SAFETY_TTL_S + 1
            self.assertEqual(len(c), 1)          # only the newest watermark's copy is kept
            c.put(("db", "biz", 9), "fresh")
            self.assertEqual(c.get(("db", "biz", 9)), (True, "fresh"))
            now[0] += 1
            c.put(("db", "biz", 10), "fresher")  # inside the TTL: both still served
            self.assertEqual(c.get(("db", "biz", 9)), (True, "fresh"))
            self.assertEqual(len(c), 2)

    def test_single_flight_coalesces_concurrent_misses_and_propagates_errors(self) -> None:
        c = meta_cache.WatermarkCache(max_entries=8, ttl_s=10.0)
        calls = 0
        started = threading.Event()
        release = threading.Event()
        results: list[int] = []

        def compute() -> int:
            nonlocal calls
            calls += 1
            started.set()
            release.wait(timeout=5.0)
            return 42

        def worker() -> None:
            results.append(c.get_or_compute("same", compute))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        self.assertTrue(started.wait(timeout=5.0))
        time.sleep(0.02)
        release.set()
        for t in threads:
            t.join(timeout=5.0)
        self.assertEqual(calls, 1)
        self.assertEqual(results, [42] * 6)

        # Error propagates to followers and cleans up inflight
        err_calls = 0

        def boom() -> int:
            nonlocal err_calls
            err_calls += 1
            raise RuntimeError("pg_down")

        with self.assertRaises(RuntimeError):
            c.get_or_compute("err", boom)
        self.assertEqual(c.get_or_compute("err", lambda: 99), 99)
        self.assertEqual(err_calls, 1)

    def test_should_cache_false_returns_value_without_storing(self) -> None:
        c = meta_cache.WatermarkCache(max_entries=4, ttl_s=30.0)
        n = 0

        def compute() -> int:
            nonlocal n
            n += 1
            return n

        self.assertEqual(c.get_or_compute("k", compute, should_cache=lambda _: False), 1)
        self.assertEqual(c.get_or_compute("k", compute, should_cache=lambda _: False), 2)
        self.assertEqual(n, 2)

    def test_store_meta_skips_source_condition_unmet_and_loads_lazily(self) -> None:
        from operating.ontology_tools_reader import StoreReads

        queries: list[str] = []
        state = {"ver": 1, "unmet": '{"Order.total@bc": ["bc://1"]}'}

        class _FakePg:
            postgres = True
            dsn = "postgresql:///meta_lazy_unit"
            total_changes = 0
            row_factory = None

            def execute(self, sql: str, params=None):
                queries.append(sql)
                if "PRAGMA data_version" in sql:
                    return SimpleNamespace(fetchone=lambda: (state["ver"],))
                if "key = ?" in sql:
                    return SimpleNamespace(fetchone=lambda: (state["unmet"],))
                if "key <> 'source_condition_unmet'" in sql:
                    return [{"key": "content_digest", "value": f"dig-{state['ver']}"}]
                return [
                    {"key": "content_digest", "value": f"dig-{state['ver']}"},
                    {"key": "source_condition_unmet", "value": state["unmet"]},
                ]

        sr1 = StoreReads(_FakePg())
        sr2 = StoreReads(_FakePg())
        m1 = sr1.meta()
        m2 = sr2.meta()
        self.assertEqual(m1["content_digest"], "dig-1")
        self.assertEqual(m2["content_digest"], "dig-1")
        # Only 1 light query across both readers, and zero large-key fetches
        self.assertEqual(sum(1 for q in queries if "source_condition_unmet" in q), 1)
        self.assertEqual(sum(1 for q in queries if "key = ?" in q), 0)

        # Accessing source_condition_unmet lazily fetches it once across both readers
        self.assertEqual(m1.get("source_condition_unmet"), state["unmet"])
        self.assertEqual(m2["source_condition_unmet"], state["unmet"])
        self.assertEqual(sum(1 for q in queries if "key = ?" in q), 1)

        # Watermark bump immediately invalidates both light and lazy caches
        state["ver"] = 2
        state["unmet"] = '{"Order.total@bc": ["bc://2"]}'
        m3 = sr1.meta()
        self.assertEqual(m3["content_digest"], "dig-2")
        self.assertEqual(m3.get("source_condition_unmet"), state["unmet"])
        self.assertEqual(sum(1 for q in queries if "key = ?" in q), 2)

    def test_store_meta_isolates_distinct_dsns(self) -> None:
        from operating.ontology_tools_reader import StoreReads

        def _make(dsn: str, digest: str):
            class _Conn:
                postgres = True
                total_changes = 0
                row_factory = None

                def __init__(self):
                    self.dsn = dsn

                def execute(self, sql: str, params=None):
                    if "PRAGMA data_version" in sql:
                        return SimpleNamespace(fetchone=lambda: (1,))
                    return [{"key": "content_digest", "value": digest}]

            return StoreReads(_Conn())

        a = _make("postgresql:///db_alpha", "dig-alpha")
        b = _make("postgresql:///db_beta", "dig-beta")
        self.assertEqual(a.meta()["content_digest"], "dig-alpha")
        self.assertEqual(b.meta()["content_digest"], "dig-beta")


class RealPostgresMetaCacheTests(unittest.TestCase):
    """End-to-end verification on two isolated scratch Postgres databases."""

    @classmethod
    def setUpClass(cls) -> None:
        import psycopg
        from operating.tests import pg_testdb

        cls.pg_testdb = pg_testdb
        cls.db_a, cls.dsn_a = pg_testdb.create_db()
        cls.db_b, cls.dsn_b = pg_testdb.create_db()
        cls.conn_a = psycopg.connect(cls.dsn_a, autocommit=True)
        cls.conn_b = psycopg.connect(cls.dsn_b, autocommit=True)
        for conn, tag in ((cls.conn_a, "a"), (cls.conn_b, "b")):
            cls._init_db(conn, tag)

    @classmethod
    def tearDownClass(cls) -> None:
        for conn in (cls.conn_a, cls.conn_b):
            try:
                conn.close()
            except Exception:
                pass
        cls.pg_testdb.drop_db(cls.db_a)
        cls.pg_testdb.drop_db(cls.db_b)

    @staticmethod
    def _init_db(conn, tag: str) -> None:
        conn.execute("CREATE SCHEMA ontology")
        conn.execute("CREATE SCHEMA search")
        conn.execute("CREATE SCHEMA biz")

        # 1 + 3: ontology.store_meta, load_state, sq_data_version, objects
        conn.execute(
            "CREATE TABLE ontology.load_state ("
            "name text PRIMARY KEY, value jsonb, updated_at timestamptz NOT NULL DEFAULT now())"
        )
        conn.execute(
            "INSERT INTO ontology.load_state (name, value) VALUES ('generation', '{\"content_digest\":\"d1\"}')"
        )
        conn.execute(
            "CREATE OR REPLACE FUNCTION ontology.sq_data_version() RETURNS bigint "
            "LANGUAGE sql STABLE AS $$ "
            "SELECT coalesce((extract(epoch FROM max(updated_at)) * 1000)::bigint, 0) "
            "FROM ontology.load_state $$"
        )
        conn.execute("CREATE TABLE ontology.store_meta (key text PRIMARY KEY, value text NOT NULL)")
        conn.execute(
            "INSERT INTO ontology.store_meta VALUES "
            "('content_digest', %s), ('source_condition_unmet', %s)",
            (f"digest-{tag}", f'{{"T.p@b":["h://{tag}"]}}'),
        )
        conn.execute(
            "CREATE TABLE ontology.objects ("
            "row_no bigserial PRIMARY KEY, object_id text NOT NULL, audience_key text NOT NULL)"
        )
        conn.execute("CREATE INDEX objects_by_audience ON ontology.objects (audience_key)")
        conn.execute("CREATE INDEX objects_by_row_no ON ontology.objects (row_no)")
        conn.execute(
            "INSERT INTO ontology.objects (object_id, audience_key) VALUES "
            "(%s, %s), (%s, %s)",
            (f"Obj:{tag}:1", f"bc:{tag}:one", f"Obj:{tag}:2", f"mail:staff-{tag}@example.com"),
        )

        # 2: ontology.own_issued_documents
        conn.execute(
            (ROOT / "operating/pg/migrations/0038_own_issued_documents.sql").read_text(encoding="utf-8")
        )
        sha = ("a" if tag == "a" else "b") * 64
        conn.execute(
            "INSERT INTO ontology.own_issued_documents "
            "(object_id, object_type, content_sha256, evidence, detected_at) "
            "VALUES (%s, 'SupplierInvoice', %s, '{}', '2026-12-03T00:00:00Z')",
            (f"SupplierInvoice:{tag}:1", sha),
        )

        # 4: search.audience_units + write_generation triggers
        conn.execute("CREATE SEQUENCE search.write_generation")
        conn.execute(
            "CREATE OR REPLACE FUNCTION search.bump_write_generation() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN PERFORM nextval('search.write_generation'); RETURN NULL; END $$"
        )
        conn.execute(
            "CREATE TABLE search.audience_units ("
            "audience_key text PRIMARY KEY, sharing text NOT NULL, label text, "
            "people text[] NOT NULL DEFAULT '{}', updated_at timestamptz NOT NULL DEFAULT now())"
        )
        conn.execute(
            "CREATE TRIGGER audience_units_write_generation "
            "AFTER INSERT OR UPDATE OR DELETE ON search.audience_units "
            "FOR EACH STATEMENT EXECUTE FUNCTION search.bump_write_generation()"
        )
        conn.execute(
            "CREATE TRIGGER audience_units_truncate_generation "
            "AFTER TRUNCATE ON search.audience_units "
            "FOR EACH STATEMENT EXECUTE FUNCTION search.bump_write_generation()"
        )
        conn.execute(
            "INSERT INTO search.audience_units (audience_key, sharing, label, people) VALUES "
            "(%s, 'shared', %s, %s)",
            (f"sharepoint:site-{tag}", f"Site {tag}", [f"staff-{tag}@example.com"]),
        )

        # 5: biz.access_classes, col_classes, door_state, door_views, class_counts, lineage
        conn.execute(
            "CREATE TABLE biz.access_classes ("
            "id int4 PRIMARY KEY, audience_keys text[] NOT NULL, rec_marks text[] NOT NULL, "
            "doc_marks text[] NOT NULL DEFAULT '{}', blocked boolean NOT NULL DEFAULT false)"
        )
        conn.execute(
            "CREATE TABLE biz.col_classes ("
            "id int4 PRIMARY KEY, marks jsonb NOT NULL DEFAULT '{}', needs jsonb NOT NULL DEFAULT '{}')"
        )
        conn.execute(
            "CREATE TABLE biz.door_state ("
            "one boolean PRIMARY KEY DEFAULT true CHECK (one), stamp bigint NOT NULL, "
            "excluded_at text, revoked bigint NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "CREATE TABLE biz.door_views (view text PRIMARY KEY, masked text[] NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE biz.class_counts ("
            "view text NOT NULL, access_class int4 NOT NULL, col_class int4 NOT NULL, rows bigint NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE biz.lineage ("
            "view text NOT NULL, handle text NOT NULL, object_ids text[] NOT NULL, read_ids text[] NOT NULL)"
        )
        conn.execute("INSERT INTO biz.door_state (one, stamp, excluded_at, revoked) VALUES (true, 1, '[]', 0)")
        conn.execute(
            "INSERT INTO biz.access_classes (id, audience_keys, rec_marks, doc_marks, blocked) VALUES "
            "(1, %s, ARRAY['[]'], '{}', false), (2, %s, ARRAY['[]'], '{}', true)",
            ([f"bc:{tag}:one"], [f"bc:{tag}:blocked"]),
        )
        conn.execute("INSERT INTO biz.col_classes (id, marks, needs) VALUES (0, '{}', '{}')")

    def setUp(self) -> None:
        from operating.pg import own_issued

        meta_cache.clear_all()
        own_issued.forget()
        self.tmp = tempfile.TemporaryDirectory()
        self.env_patch = mock.patch.dict(os.environ, {"PLX_META_CACHE_DIR": self.tmp.name})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(meta_cache.clear_all)
        self.addCleanup(own_issued.forget)

    def test_access_classes_cache_hit_invalidation_db_isolation_and_dirty_tx(self) -> None:
        import psycopg
        from operating.pg import door

        pa = _CountingConnProxy(self.conn_a)
        pb = _CountingConnProxy(self.conn_b)

        # First call for reader 1 loads access_classes once
        s1 = door.reader_scope(
            pa, "biz", audience_keys=["bc:a:one"], marking_sets=["[]"], held=(), holds_every_doc=False
        )
        self.assertEqual(s1["settings"]["plx.classes"], "{1}")
        self.assertEqual(pa.count_matching("from biz.access_classes where not blocked"), 1)

        # Second call for a DIFFERENT reader on the same watermark hits cache (0 full scans!)
        s2 = door.reader_scope(
            pa, "biz", audience_keys=["bc:a:other"], marking_sets=["[]"], held=(), holds_every_doc=False
        )
        self.assertEqual(s2["settings"]["plx.classes"], "{}")
        self.assertEqual(pa.count_matching("from biz.access_classes where not blocked"), 1)

        # Separate scratch DB B never shares DB A's cached classes
        sb = door.reader_scope(
            pb, "biz", audience_keys=["bc:b:one"], marking_sets=["[]"], held=(), holds_every_doc=False
        )
        self.assertEqual(sb["settings"]["plx.classes"], "{1}")
        self.assertEqual(pb.count_matching("from biz.access_classes where not blocked"), 1)
        sb_wrong = door.reader_scope(
            pb, "biz", audience_keys=["bc:a:one"], marking_sets=["[]"], held=(), holds_every_doc=False
        )
        self.assertEqual(sb_wrong["settings"]["plx.classes"], "{}")

        # Mutation + revocation immediately invalidates cache (zero stale permissions!)
        self.conn_a.execute(
            "INSERT INTO biz.access_classes VALUES (3, ARRAY['bc:a:one'], ARRAY['[]'], '{}', false)"
        )
        self.addCleanup(self.conn_a.execute, "DELETE FROM biz.access_classes WHERE id = 3")
        s3 = door.reader_scope(
            pa, "biz", audience_keys=["bc:a:one"], marking_sets=["[]"], held=(), holds_every_doc=False
        )
        self.assertEqual(s3["settings"]["plx.classes"], "{1,3}")
        self.assertEqual(pa.count_matching("from biz.access_classes where not blocked"), 2)

        # Revocation via blocking class 3 + bumping door_state.revoked immediately revokes access
        self.conn_a.execute("UPDATE biz.access_classes SET blocked = true WHERE id = 3")
        self.conn_a.execute("UPDATE biz.door_state SET stamp = stamp + 1, revoked = revoked + 1")
        s4 = door.reader_scope(
            pa, "biz", audience_keys=["bc:a:one"], marking_sets=["[]"], held=(), holds_every_doc=False
        )
        self.assertEqual(s4["settings"]["plx.classes"], "{1}")
        self.assertEqual(pa.count_matching("from biz.access_classes where not blocked"), 3)

        # Uncommitted local write bypasses cache and never pollutes shared cache
        with psycopg.connect(self.dsn_a, autocommit=False) as tx:
            tx.execute("INSERT INTO biz.access_classes VALUES (99, ARRAY['bc:a:one'], ARRAY['[]'], '{}', false)")
            tx_scope = door.reader_scope(
                tx, "biz", audience_keys=["bc:a:one"], marking_sets=["[]"], held=(), holds_every_doc=False
            )
            self.assertEqual(tx_scope["settings"]["plx.classes"], "{1,99}")
            # Another connection still does NOT see uncommitted class 99
            other = door.reader_scope(
                pa, "biz", audience_keys=["bc:a:one"], marking_sets=["[]"], held=(), holds_every_doc=False
            )
            self.assertEqual(other["settings"]["plx.classes"], "{1}")
            tx.rollback()

    def test_access_classes_unreadable_watermark_fails_closed_to_live_query(self) -> None:
        from operating.pg import door

        pa = _CountingConnProxy(self.conn_a)
        with mock.patch.object(meta_cache, "door_classes_watermark", return_value=None):
            s1 = door.reader_scope(
                pa, "biz", audience_keys=["bc:a:one"], marking_sets=["[]"], held=(), holds_every_doc=False
            )
            s2 = door.reader_scope(
                pa, "biz", audience_keys=["bc:a:one"], marking_sets=["[]"], held=(), holds_every_doc=False
            )
        self.assertEqual(s1["settings"]["plx.classes"], "{1}")
        self.assertEqual(s2["settings"]["plx.classes"], "{1}")
        self.assertEqual(pa.count_matching("from biz.access_classes where not blocked"), 2)

    def test_audience_units_cache_hit_digest_promotion_revocation_and_db_isolation(self) -> None:
        from operating import staff_scope
        from operating.pg import permissions as pg_perm

        pa = _CountingConnProxy(self.conn_a)
        pb = _CountingConnProxy(self.conn_b)
        r1 = SimpleNamespace(lock=threading.RLock(), conn=SimpleNamespace(_lock=threading.RLock(), _pg=pa))
        r2 = SimpleNamespace(lock=threading.RLock(), conn=SimpleNamespace(_lock=threading.RLock(), _pg=pa))
        rb = SimpleNamespace(lock=threading.RLock(), conn=SimpleNamespace(_lock=threading.RLock(), _pg=pb))

        # Two DIFFERENT readers share the same watermark-keyed cache entry
        u1 = staff_scope.load_units(r1)
        u2 = staff_scope.load_units(r2)
        self.assertIs(u1, u2)
        self.assertEqual(u1["sharepoint:site-a"].sharing, "shared")
        self.assertEqual(pa.count_matching("select audience_key, sharing, people from search.audience_units"), 1)

        # DB B is strictly isolated
        ub = staff_scope.load_units(rb)
        self.assertIn("sharepoint:site-b", ub)
        self.assertNotIn("sharepoint:site-a", ub)

        # Chunk-only write_generation bump (no audience_units change): 1-row digest promotion,
        # ZERO full-table transfer, and exact object identity preserved!
        self.conn_a.execute("SELECT nextval('search.write_generation')")
        u3 = staff_scope.load_units(r1)
        self.assertIs(u3, u1)
        self.assertEqual(pa.count_matching("select audience_key, sharing, people from search.audience_units"), 1)

        # Real revocation (sharing -> personal, person removed) immediately invalidates!
        self.conn_a.execute(
            "UPDATE search.audience_units SET sharing = 'personal', people = '{}', updated_at = now() "
            "WHERE audience_key = 'sharepoint:site-a'"
        )
        self.addCleanup(
            self.conn_a.execute,
            "UPDATE search.audience_units SET sharing = 'shared', people = ARRAY['staff-a@example.com'], "
            "updated_at = now() WHERE audience_key = 'sharepoint:site-a'",
        )
        u4 = staff_scope.load_units(r2)
        self.assertIsNot(u4, u1)
        self.assertEqual(u4["sharepoint:site-a"].sharing, "personal")
        self.assertEqual(u4["sharepoint:site-a"].people, frozenset())
        self.assertEqual(pa.count_matching("select audience_key, sharing, people from search.audience_units"), 2)

        # permissions.units_in also caches by watermark and invalidates on mutation
        f1 = pg_perm.units_in(pa)
        f2 = pg_perm.units_in(pa)
        self.assertEqual(f1["sharepoint:site-a"].sharing, "personal")
        self.assertEqual(f2["sharepoint:site-a"].sharing, "personal")
        self.assertEqual(pa.count_matching("select audience_key, sharing, label, people from search.audience_units"), 1)

        # Unreadable watermark fails closed to live query
        with mock.patch.object(meta_cache, "_audience_units_generation", return_value=None):
            u_live = staff_scope.load_units(r1)
        self.assertEqual(u_live["sharepoint:site-a"].sharing, "personal")
        self.assertEqual(pa.count_matching("select audience_key, sharing, people from search.audience_units"), 3)

    def test_objects_audience_keys_cache_invalidation_and_db_isolation(self) -> None:
        from operating.ontology_tools_reader import StoreReads
        from operating.pg.sqlite_compat import PgCompatConnection

        c_a1 = PgCompatConnection(self.dsn_a)
        c_a2 = PgCompatConnection(self.dsn_a)
        c_b = PgCompatConnection(self.dsn_b)
        self.addCleanup(c_a1.close)
        self.addCleanup(c_a2.close)
        self.addCleanup(c_b.close)
        sr_a1 = StoreReads(c_a1)
        sr_a2 = StoreReads(c_a2)
        sr_b = StoreReads(c_b)

        orig_exec = c_a2.execute
        skip_scans = 0

        def counting_exec(sql: str, *args, **kwargs):
            nonlocal skip_scans
            if "WITH RECURSIVE k(a)" in sql:
                skip_scans += 1
            return orig_exec(sql, *args, **kwargs)

        c_a2.execute = counting_exec  # type: ignore[method-assign]

        k1 = sr_a1.audience_keys()
        self.assertEqual(k1, ["bc:a:one", "mail:staff-a@example.com"])
        # Second reader hits shared watermark cache -> 0 skip scans!
        k2 = sr_a2.audience_keys()
        self.assertEqual(k2, k1)
        self.assertEqual(skip_scans, 0)

        # DB B is strictly isolated
        kb = sr_b.audience_keys()
        self.assertEqual(kb, ["bc:b:one", "mail:staff-b@example.com"])

        # Raw insert into ontology.objects moves max(row_no) watermark -> immediate invalidation!
        self.conn_a.execute(
            "INSERT INTO ontology.objects (object_id, audience_key) VALUES ('Obj:a:3', 'teams:chat:z')"
        )
        self.addCleanup(self.conn_a.execute, "DELETE FROM ontology.objects WHERE object_id = 'Obj:a:3'")
        k3 = sr_a2.audience_keys()
        self.assertEqual(k3, ["bc:a:one", "mail:staff-a@example.com", "teams:chat:z"])
        self.assertEqual(skip_scans, 1)

        # Unreadable watermark fails closed to live skip-scan
        with mock.patch.object(meta_cache, "objects_audience_watermark", return_value=None):
            k4 = sr_a2.audience_keys()
        self.assertEqual(k4, k3)
        self.assertEqual(skip_scans, 2)

    def test_own_issued_watermark_disk_snapshot_invalidation_and_db_isolation(self) -> None:
        from operating.pg import own_issued

        with mock.patch.dict(os.environ, {"PLX_ONTOLOGY_PG": "only", "PLX_PG_DSN": self.dsn_a}):
            first = own_issued.hidden_ids()
            self.assertEqual(first, frozenset({"SupplierInvoice:a:1"}))

            # Fresh _Hidden instance (simulating a newly spawned worker/MCP host) validates
            # the live Postgres watermark and loads from disk snapshot with ZERO full scans!
            fresh = own_issued._Hidden()
            with mock.patch.object(
                meta_cache, "read_own_issued_disk", wraps=meta_cache.read_own_issued_disk
            ) as disk_spy:
                second = fresh.get()
            self.assertEqual(second, first)
            disk_spy.assert_called_once()

            # Mutating ontology.own_issued_documents changes live (count, bit_xor) watermark
            # and immediately invalidates both memory and disk snapshot!
            sha_new = "c" * 64
            self.conn_a.execute(
                "INSERT INTO ontology.own_issued_documents VALUES "
                "('SupplierInvoice:a:2', 'SupplierInvoice', %s, '{}', '2026-12-03T01:00:00Z')",
                (sha_new,),
            )
            self.addCleanup(
                self.conn_a.execute,
                "DELETE FROM ontology.own_issued_documents WHERE object_id = 'SupplierInvoice:a:2'",
            )
            updated = fresh._load(self.dsn_a)
            self.assertEqual(updated, frozenset({"SupplierInvoice:a:1", "SupplierInvoice:a:2"}))

        # Switching PLX_PG_DSN to scratch DB B is strictly isolated (memory + disk)
        with mock.patch.dict(os.environ, {"PLX_ONTOLOGY_PG": "only", "PLX_PG_DSN": self.dsn_b}):
            got_b = own_issued.hidden_ids()
            self.assertEqual(got_b, frozenset({"SupplierInvoice:b:1"}))


if __name__ == "__main__":
    unittest.main()
