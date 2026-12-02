"""Unit and regression tests for R6-2 backend speed optimizations and P0 timeout fixes."""
from __future__ import annotations

import datetime as dt
import inspect
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psycopg


class _FakeResult:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = list(rows)

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class TestProcessFactsAndEventTypeMaps(unittest.TestCase):
    def setUp(self) -> None:
        from operating import ontology_tools_traverse as ott

        self.ott = ott
        ott._PG_FACTS_CACHE.clear()

    def tearDown(self) -> None:
        self.ott._PG_FACTS_CACHE.clear()

    def _dummy_tools(self, store: object, schema: object = None) -> SimpleNamespace:
        return SimpleNamespace(
            store=store,
            schema=schema,
            contracts={"limits": {}},
            sets=None,
            policy=None,
        )

    def test_process_facts_cache_single_flight_and_error_recovery(self) -> None:
        cache = self.ott._ProcessFactsCache(max_entries=4)
        calls = 0
        lock = threading.Lock()
        barrier = threading.Barrier(6)

        def compute_ok() -> dict[str, int]:
            nonlocal calls
            with lock:
                calls += 1
            time.sleep(0.03)
            return {"a": 1}

        results: list[dict[str, int]] = []

        def worker() -> None:
            barrier.wait()
            results.append(
                cache.get_or_compute(("k", "v1"), compute_ok, ttl=60.0, copy_value=dict)
            )

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(calls, 1)
        self.assertEqual(results, [{"a": 1}] * 6)
        results[0]["a"] = 99
        fresh = cache.get_or_compute(("k", "v1"), compute_ok, ttl=60.0, copy_value=dict)
        self.assertEqual(fresh, {"a": 1})
        self.assertEqual(calls, 1)

        bypass = cache.get_or_compute(("k", "v1"), compute_ok, ttl=0.0, copy_value=dict)
        self.assertEqual(bypass, {"a": 1})
        self.assertEqual(calls, 2)

        def fail_once() -> int:
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            cache.get_or_compute(("k", "err"), fail_once, ttl=60.0)
        recovered = cache.get_or_compute(("k", "err"), lambda: 42, ttl=60.0)
        self.assertEqual(recovered, 42)

    def test_compute_pg_event_type_maps_uses_schema_fallback_and_recursive_skip_scan(self) -> None:
        queries: list[str] = []

        class FakePgConn:
            def execute(self, sql: str, params: object = None) -> _FakeResult:
                queries.append(sql)
                if "pg_database" in sql:
                    return _FakeResult([("C.UTF-8",)])
                if "WITH RECURSIVE t(event_type)" in sql:
                    return _FakeResult([("email.received",), ("custom.unmapped",)])
                if "WITH RECURSIVE t(ot)" in sql:
                    return _FakeResult([("PurchaseOrder",), ("Customer",)])
                if "SELECT DISTINCT o.object_type, e.event_type FROM events e" in sql:
                    return _FakeResult([("Customer", "custom.unmapped")])
                return _FakeResult([])

            def create_function(self, *a: object, **kw: object) -> None:
                return None

        fake_store = SimpleNamespace(conn=FakePgConn(), lock=threading.RLock())
        tt = self.ott.TraverseTools(self._dummy_tools(fake_store, schema=None))

        fake_schema = SimpleNamespace(event_types={"email.received": {"object_type": "PurchaseOrder"}})
        with mock.patch("operating.ontology_tools.shared_schema", return_value=fake_schema):
            by_obj, all_ev = tt._compute_pg_event_type_maps(large=True)

        self.assertEqual(by_obj["PurchaseOrder"], {"email.received"})
        self.assertEqual(by_obj["Customer"], {"custom.unmapped"})
        self.assertEqual(all_ev["email.received"], {"PurchaseOrder"})
        self.assertEqual(all_ev["custom.unmapped"], {"Customer"})
        rec_sql = [q for q in queries if "WITH RECURSIVE t(event_type)" in q][0]
        self.assertNotIn('COLLATE "C"', rec_sql)
        join_sqls = [q for q in queries if "SELECT DISTINCT o.object_type, e.event_type FROM events e" in q]
        self.assertEqual(len(join_sqls), 1)
        self.assertIn("WHERE e.event_type IN", join_sqls[0])

    def test_pg_grouped_slices_fast_runs_gated_check_first_and_detects_over_cap(self) -> None:
        executed: list[str] = []

        class FakePgConn:
            def execute(self, sql: str, params: object = None) -> _FakeResult:
                executed.append(sql)
                if "LIMIT 20" in sql:
                    return _FakeResult([(1,)])
                if "OFFSET" in sql and "LIMIT 1" in sql:
                    return _FakeResult([(1,)])
                if "SELECT COUNT(*) FROM" in sql:
                    return _FakeResult([(self.cap_count,)])
                if "GROUP BY 1, 2" in sql:
                    return _FakeResult([("email.received", "mark:a", "~"), ("email.received", "mark:b", "~")])
                return _FakeResult([])

            cap_count = 5001

            def create_function(self, *a: object, **kw: object) -> None:
                return None

        fake_store = SimpleNamespace(conn=FakePgConn(), lock=threading.RLock())
        tt = self.ott.TraverseTools(self._dummy_tools(fake_store))
        with mock.patch.object(self.ott, "GATED_SCHEMES", ("graph-mail",)):
            slices = tt._pg_grouped_slices_fast("event", "email.received")

        # past the cap the probe stops the scan: no GROUP BY read, every marking set bounds the
        # type and its kept handles are unknown (None)
        self.assertEqual(len(executed), 3)
        self.assertIn("LIMIT 20", executed[0])
        self.assertIn("OFFSET", executed[1])
        self.assertIn("SELECT COUNT(*) FROM", executed[2])
        self.assertFalse(any("GROUP BY" in sql for sql in executed))
        self.assertEqual(slices, {"email.received": (
            {m: self.ott._OPEN for m in self.ott.store_ddl.MARKING_SETS}, None)})

    def test_event_type_maps_and_slices_of_use_wait_false_on_postgres(self) -> None:
        wait_args: list[bool] = []

        class FakePgConn:
            postgres = True
            total_changes = 0

            def execute(self, sql: str, params: object = None) -> _FakeResult:
                return _FakeResult([(1,)])

            def create_function(self, *a: object, **kw: object) -> None:
                return None

        fake_pg_store = SimpleNamespace(
            conn=FakePgConn(),
            lock=threading.RLock(),
            data_version=lambda: 1,
        )
        tt = self.ott.TraverseTools(self._dummy_tools(fake_pg_store))

        def fake_current_facts(key: object, *, wait: bool = True):
            wait_args.append(wait)
            if key == "event_types":
                return {"event_types": ({"PurchaseOrder": {"email.received"}}, {"email.received": {"PurchaseOrder"}})}
            if isinstance(key, tuple) and key[0] == "slices":
                return {("slices", "event"): {"email.received": ({"m1": "~"}, None)}}
            return {}

        tt._current_facts = fake_current_facts  # type: ignore[method-assign]
        with mock.patch.object(self.ott, "_pg_table_has_at_least", return_value=False):
            tt._event_type_maps()
            tt._slices_of("event", ["email.received"])

        self.assertEqual(wait_args, [False, False])


class TestPgOntologyReaderFastPaths(unittest.TestCase):
    def setUp(self) -> None:
        from operating.pg import ontology_reader as pg_or

        self.pg_or = pg_or
        pg_or._FALLBACK_SLICE_CACHE.clear()

    def tearDown(self) -> None:
        self.pg_or._FALLBACK_SLICE_CACHE.clear()

    def _make_fake_reader(self, stamp_seq: list[tuple], link_odd_calls: list[int], slice_calls: list[int]):
        from operating.pg import ontology_reader as pg_or

        class FakeCur:
            def __init__(self, idx_ref: list[int]) -> None:
                self._one: tuple | None = None
                self._many: list[tuple] = []
                self._idx_ref = idx_ref

            def __enter__(self) -> "FakeCur":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, sql: str, params: object = None) -> None:
                if "to_regprocedure('ontology.link_marks_generation()')" in sql:
                    st = stamp_seq[min(self._idx_ref[0], len(stamp_seq) - 1)]
                    self._idx_ref[0] += 1
                    self._one = (st[0], st[1] is not None, st[2] is not None)
                    self._pending_st = st
                elif "ontology.link_marks_generation()" in sql or "ontology.link_marks_counter()" in sql:
                    st = getattr(self, "_pending_st", stamp_seq[-1])
                    self._one = (st[1], st[2])
                elif "SELECT array_agg" in sql or "LINK_ODD" in sql:
                    link_odd_calls[0] += 1
                    time.sleep(0.02)
                    self._one = ([],)
                elif "FROM ontology.link_rows" in sql and "OFFSET" in sql:
                    self._one = None
                elif "pg_input_is_valid" in sql and "COUNT(*)" in sql:
                    self._one = (1,)
                elif "FROM ontology.link_rows" in sql:
                    slice_calls[0] += 1
                    time.sleep(0.02)
                    self._many = [("T.x", "mark:a", None, "~")]
                else:
                    self._one = None
                    self._many = []

            def fetchone(self) -> tuple | None:
                return self._one

            def fetchall(self) -> list[tuple]:
                return list(self._many)

        idx_ref = [0]

        class FakePg:
            def cursor(self) -> FakeCur:
                return FakeCur(idx_ref)

            def transaction(self):
                class Tx:
                    def __enter__(self_tx): return None
                    def __exit__(self_tx, *a): return None
                return Tx()

        conn = SimpleNamespace(dsn="postgresql:///fake", _lock=threading.RLock(), _pg=FakePg())
        reader = object.__new__(pg_or.PgStoreReader)
        reader.conn = conn
        reader.text_reader = None
        return reader

    def test_fallback_slice_cache_coalesces_concurrent_link_odd_and_invalidates_on_stamp(self) -> None:
        stamp_seq = [(10, "gen1", "c1")] * 20
        odd_calls = [0]
        slice_calls = [0]
        reader = self._make_fake_reader(stamp_seq, odd_calls, slice_calls)

        barrier = threading.Barrier(6)
        outs: list[list[str] | None] = []

        def run_one() -> None:
            barrier.wait()
            outs.append(reader.link_odd())

        threads = [threading.Thread(target=run_one) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(outs, [[]] * 6)
        self.assertEqual(odd_calls[0], 1)

        stamp_seq[:] = [(11, "gen1", "c1")] * 10
        reader.link_odd()
        self.assertEqual(odd_calls[0], 2)

        stamp_seq[:] = [(11, "gen1", None)] * 10
        reader.link_odd()
        reader.link_odd()
        self.assertEqual(odd_calls[0], 4)

    def test_link_fallback_stamp_handles_pre_0028_schema_without_undefined_function(self) -> None:
        queries: list[str] = []

        class Pre0028Cur:
            def execute(self, sql: str, params: object = None) -> None:
                queries.append(sql)

            def fetchone(self) -> tuple:
                return (42, False, False)

        reader = object.__new__(self.pg_or.PgStoreReader)
        stamp = reader._link_fallback_stamp(Pre0028Cur())
        self.assertEqual(stamp, (42, None, None))
        self.assertEqual(len(queries), 1)
        self.assertIn("to_regprocedure('ontology.link_marks_generation()')", queries[0])

    def test_link_marks_fast_offset_5000_cutoff(self) -> None:
        queries: list[str] = []

        class MarksCur:
            def __init__(self) -> None:
                self._one: tuple | None = None
                self._many: list[tuple] = []

            def __enter__(self) -> "MarksCur":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, sql: str, params: object = None) -> None:
                queries.append(sql)
                if "to_regprocedure('ontology.link_marks_generation()')" in sql:
                    self._one = (99, True, True)
                elif "ontology.link_marks_generation()" in sql or "ontology.link_marks_counter()" in sql:
                    self._one = ("gen99", "cnt99")
                elif "SELECT built_at FROM ontology.link_marks_state" in sql:
                    self._one = (dt.datetime(2026, 11, 29, tzinfo=dt.timezone.utc),)
                elif "pg_database" in sql:
                    self._one = ("C.UTF-8",)
                elif "WITH RECURSIVE m(markings)" in sql:
                    self._many = [("mark:a",), ("mark:b",)]
                elif "OFFSET 5000 LIMIT 1" in sql:
                    self._one = (1,)
                elif "AND until = '~' LIMIT 1" in sql:
                    self._one = (1,) if params["mk"] == "mark:a" else None
                elif "SELECT MAX(until)" in sql:
                    self._one = ("2026-11-28T00:00:00Z",)
                else:
                    self._one = (True,)

            def fetchone(self) -> tuple | None:
                return self._one

            def fetchall(self) -> list[tuple]:
                return list(self._many)

        class FakePg:
            def cursor(self) -> MarksCur:
                return MarksCur()

        reader = object.__new__(self.pg_or.PgStoreReader)
        reader.conn = SimpleNamespace(dsn="postgresql:///marks", _lock=threading.RLock(), _pg=FakePg())
        reader.text_reader = None

        with mock.patch("operating.pg.link_marks.present", return_value=True):
            rows = reader.link_marks(["graph-mail", "bc"], name="Email.mentions_purchase_order")

        self.assertEqual(
            rows,
            [
                ("Email.mentions_purchase_order", "mark:a", None, "~"),
                ("Email.mentions_purchase_order", "mark:b", None, "2026-11-28T00:00:00Z"),
            ],
        )
        self.assertTrue(any("OFFSET 5000 LIMIT 1" in q for q in queries))

        q_before = len(queries)
        with mock.patch("operating.pg.link_marks.present", return_value=True):
            rows2 = reader.link_marks(["graph-mail", "bc"], name="Email.mentions_purchase_order")
        self.assertEqual(rows2, rows)
        self.assertFalse(any("OFFSET 5000 LIMIT 1" in q for q in queries[q_before:]))

    def test_link_slice_sql_includes_evidence_guards(self) -> None:
        sql = self.pg_or.link_slice_sql(ranged=False, owned=False, typed=True)
        self.assertIn("evidence_id IS NOT NULL", sql)
        self.assertIn("evidence_handles IS NOT NULL", sql)

    def test_owned_link_slice_reads_only_its_links_skeletons(self) -> None:
        """12-01: a delta layer's objects' link summary merge-joined every skeleton (500
        objects 25-28 s live); the owned read joins only the skeletons its links name. The
        whole-table slice (the kept facts' digest input) is unchanged."""
        only = "FROM ontology.link_skeletons WHERE id IN (SELECT evidence_id FROM lr)"
        owned = self.pg_or.link_slice_sql(owned=True)
        self.assertEqual(owned.count(only), 3)
        self.assertNotIn("FROM ontology.link_skeletons)", owned)
        for other in (self.pg_or.LINK_SLICE_SQL, self.pg_or.link_slice_sql(ranged=True),
                      self.pg_or.link_slice_sql(typed=True)):
            self.assertNotIn(only, other)
            self.assertEqual(other.count("FROM ontology.link_skeletons)"), 3)

    def test_migrate_chunks_refreshes_and_stales_link_marks(self) -> None:
        from operating.pg import change_feed, migrate_chunks

        cur_calls: list[str] = []

        class FinalCur:
            def execute(self, sql: str, params: object = None):
                cur_calls.append(sql)
                if "to_regproc('ontology.link_marks_stale')" in sql:
                    return SimpleNamespace(fetchone=lambda: (True,))
                return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

            def fetchall(self):
                return []

            def fetchone(self):
                return None

        fake_cur = FinalCur()
        with (
            mock.patch.object(migrate_chunks.om, "reparse_pending", return_value=[]),
            mock.patch.object(migrate_chunks.om, "rezone_pending", return_value=[]),
            mock.patch.object(migrate_chunks, "_flag", return_value={}),
            mock.patch.object(change_feed, "present", return_value=False),
        ):
            migrate_chunks._final(fake_cur, None, None, "testkey")

        self.assertTrue(any("link_marks_stale" in q for q in cur_calls))
        src = inspect.getsource(migrate_chunks.apply_chunked)
        self.assertIn("link_marks.after_apply", src)


class TestProactiveEngineFastPaths(unittest.TestCase):
    def setUp(self) -> None:
        from operating import proactive_engine as pe

        self.pe = pe
        pe._KEPT_COUNTS.clear()

    def tearDown(self) -> None:
        self.pe._KEPT_COUNTS.clear()

    def test_kept_coalesces_concurrent_threads(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "inbox.sqlite"
            s = Path(td) / "store.sqlite"
            p.write_bytes(b"inbox")
            s.write_bytes(b"store")
            calls = 0
            lock = threading.Lock()
            barrier = threading.Barrier(6)
            outs: list[dict[str, int]] = []

            def compute() -> dict[str, int]:
                nonlocal calls
                with lock:
                    calls += 1
                time.sleep(0.03)
                return {"late_delivery": 3}

            def worker() -> None:
                barrier.wait()
                outs.append(self.pe._kept("counts", p, s, ["late_delivery"], compute))

            with mock.patch("operating.pg.ontology_reader.serves", return_value=False):
                ts = [threading.Thread(target=worker) for _ in range(6)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()

            self.assertEqual(calls, 1)
            self.assertEqual(outs, [{"late_delivery": 3}] * 6)

    def test_open_counts_pg_reads_gaps_directly_and_fails_closed(self) -> None:
        from ontology import store as ostore

        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td) / "inbox.sqlite"
            conn = sqlite3.connect(inbox)
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("CREATE TABLE gaps (kind TEXT, state TEXT, detector TEXT, last_seen TEXT)")
            conn.execute("INSERT INTO meta VALUES ('schema', ?)", (self.pe.INBOX_SCHEMA,))
            conn.execute("INSERT INTO gaps VALUES ('late_delivery', 'open', 'det1', '1')")
            conn.execute("INSERT INTO gaps VALUES ('late_delivery', 'closed', 'det1', '1')")
            conn.execute("INSERT INTO gaps VALUES ('margin_erosion', 'open', 'det1', '1')")
            conn.commit()
            conn.close()

            with (
                mock.patch("operating.pg.ontology_reader.pg_only", return_value=True),
                mock.patch("operating.pg.ontology_reader.whole", return_value=None),
                mock.patch("operating.pg.ontology_reader.store_meta", return_value={"format": ostore.FORMAT}),
                mock.patch("operating.pg.ontology_reader.change_stamp", return_value="100"),
                mock.patch("operating.alert_kinds.off_gap_kinds", return_value=frozenset()),
                mock.patch.object(self.pe, "_current_since", return_value=({"det1": None}, set())),
                mock.patch.object(self.pe, "_attach", side_effect=AssertionError("must not call _attach")),
            ):
                counts = self.pe._open_counts(inbox, Path(td) / "store.sqlite", ["late_delivery", "margin_erosion"])
            self.assertEqual(counts, {"late_delivery": 1, "margin_erosion": 1})

            with (
                mock.patch("operating.pg.ontology_reader.pg_only", return_value=True),
                mock.patch("operating.pg.ontology_reader.whole", return_value="incomplete_copy"),
            ):
                with self.assertRaises(ostore.StoreError):
                    self.pe._open_counts_pg(inbox, ["late_delivery"])

            with (
                mock.patch("operating.pg.ontology_reader.pg_only", return_value=True),
                mock.patch("operating.pg.ontology_reader.whole", return_value=None),
                mock.patch("operating.pg.ontology_reader.store_meta", return_value={"format": "wrong"}),
            ):
                with self.assertRaises(ostore.StoreError):
                    self.pe._open_counts_pg(inbox, ["late_delivery"])

    def test_engine_code_honors_plx_state_dir(self) -> None:
        from operating import proactive_engine_inbox as pe_in

        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.dict(os.environ, {"PLX_STATE_DIR": td}),
                mock.patch("operating.derived_status.version", return_value="abc123") as ver_mock,
            ):
                code = pe_in.engine_code()
            self.assertEqual(code, "abc123")
            ver_mock.assert_called_once()
            self.assertEqual(Path(ver_mock.call_args.kwargs["state_dir"]), Path(td))


class TestOntologyToolsReaderMetaCache(unittest.TestCase):
    def setUp(self) -> None:
        from operating import ontology_tools_reader as otr

        self.otr = otr
        otr._PG_META_CACHE.clear()

    def tearDown(self) -> None:
        self.otr._PG_META_CACHE.clear()

    def test_pg_meta_cache_reuses_metadata_for_same_pg_store(self) -> None:
        calls = 0

        class FakePgConn:
            postgres = True
            dsn = "postgresql:///meta_unit"
            total_changes = 0
            row_factory = None

            def execute(self, sql: str):
                nonlocal calls
                if "PRAGMA data_version" in sql:
                    return SimpleNamespace(fetchone=lambda: (7,))
                if "store_meta" in sql:
                    calls += 1
                    return [{"key": "schema_digest", "value": "d1"}, {"key": "format", "value": "v2"}]
                return SimpleNamespace(fetchall=lambda: [])

        conn = FakePgConn()
        sr1 = self.otr.StoreReads(conn)
        sr2 = self.otr.StoreReads(conn)
        m1 = sr1.meta()
        m2 = sr2.meta()
        self.assertEqual(m1, {"schema_digest": "d1", "format": "v2"})
        self.assertEqual(m2, {"schema_digest": "d1", "format": "v2"})
        self.assertEqual(calls, 1)


class TestAssistAndOpenWorkP0Fixes(unittest.TestCase):
    def setUp(self) -> None:
        from operating import assist_matters as am
        from operator_api import assist_routes, open_work_tool

        self.am = am
        self.assist_routes = assist_routes
        self.open_work = open_work_tool
        am._PG_STAFF_CACHE.clear()
        assist_routes._MATTERS_CACHE.clear()
        open_work_tool._OPEN_WORK_CACHE.clear()

    def tearDown(self) -> None:
        self.am._PG_STAFF_CACHE.clear()
        self.assist_routes._MATTERS_CACHE.clear()
        self.open_work._OPEN_WORK_CACHE.clear()

    def test_staff_cache_scopes_to_real_dsn_only_and_coalesces(self) -> None:
        fake_calls = 0

        class FakeNoDsnPg:
            def execute(self, sql: str, params: object = None):
                nonlocal fake_calls
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (True,))
                fake_calls += 1
                return SimpleNamespace(fetchall=lambda: [("p1", "a@b.com", "Alice")])

        no_dsn_pg = FakeNoDsnPg()
        expected_staff = {"p1": "Alice", "a@b.com": "Alice"}
        self.assertEqual(self.am._staff_names(no_dsn_pg), expected_staff)
        self.assertEqual(self.am._staff_names(no_dsn_pg), expected_staff)
        self.assertEqual(fake_calls, 2)

        dsn_calls = 0
        lock = threading.Lock()
        barrier = threading.Barrier(5)

        class FakeDsnPg:
            info = SimpleNamespace(dsn="postgresql:///unit_test_staff")

            def execute(self, sql: str, params: object = None):
                nonlocal dsn_calls
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (True,))
                if "pg_class" in sql:   # the staff table's catalog stamp the cache keys on
                    return SimpleNamespace(fetchone=lambda: (16385, 3))
                with lock:
                    dsn_calls += 1
                time.sleep(0.02)
                return SimpleNamespace(fetchall=lambda: [("p1", "a@b.com", "Alice")])

        dsn_pg = FakeDsnPg()
        outs: list[dict[str, str]] = []

        def worker() -> None:
            barrier.wait()
            outs.append(self.am._staff_names(dsn_pg))

        ts = [threading.Thread(target=worker) for _ in range(5)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()

        self.assertEqual(dsn_calls, 1)
        self.assertEqual(outs, [expected_staff] * 5)
        outs[0]["p1"] = "Mutated"
        self.assertEqual(self.am._staff_names(dsn_pg), expected_staff)

    def test_has_open_matters_uses_indexed_owner_person_without_lower(self) -> None:
        seen_sql: list[tuple[str, object]] = []

        class FakePg:
            def execute(self, sql: str, params: object = None):
                seen_sql.append((sql, params))
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (True,))
                if "assist.matter_items" in sql:
                    return SimpleNamespace(fetchone=lambda: (True,))
                return SimpleNamespace(fetchone=lambda: None)

        res = self.assist_routes._has_open_matters(FakePg(), {"Person:Alice", "staff:Bob"})
        self.assertTrue(res)
        matter_queries = [q for q in seen_sql if "assist.matter_items" in q[0] and "EXISTS" in q[0]]
        self.assertEqual(len(matter_queries), 1)
        sql, params = matter_queries[0]
        self.assertIn("owner_person = ANY", sql)
        self.assertNotIn("lower(owner_person)", sql)
        owner_variants = params[0]
        self.assertIn("Person:Alice", owner_variants)
        self.assertIn("person:alice", owner_variants)

    def test_already_replied_adds_sender_domain_and_received_at_predicates(self) -> None:
        executed: list[tuple[str, object]] = []

        class StrictFakePg:
            def execute(self, sql: str, params: object = None):
                executed.append((sql, params))
                if "to_regclass('biz.emails')" in sql:
                    return SimpleNamespace(fetchone=lambda: (True,))
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (False,))
                return SimpleNamespace(fetchall=lambda: [])

        items = [
            {
                "item_id": "m1",
                "kind_of_matter": "conversation",
                "channel": "mail",
                "basis_at": "2026-11-20T00:00:00Z",
                "subject": "Re: PO 123",
            }
        ]
        self.assist_routes._already_replied_matter_ids(
            StrictFakePg(), {"p1"}, {"Alice@PacificCoastComposites.com"}, items
        )
        email_sqls = [q for q in executed if "FROM biz.emails" in q[0]]
        self.assertEqual(len(email_sqls), 1)
        sql, params = email_sqls[0]
        self.assertIn("sender_domain = ANY", sql)
        self.assertIn("received_at >=", sql)
        self.assertIn("pacificcoastcomposites.com", params[0])

    def test_door_prefers_access_worker_before_reads(self) -> None:
        calls: list[str] = []

        class FakeWorker:
            stopped = threading.Event()

            def run(self, reader, job, *, timeout=None, priority=0):
                calls.append(f"access_worker(timeout={timeout},priority={priority})")
                return {"m1"}

        class FakeReads:
            def run(self, *a, **kw):
                raise AssertionError("must prefer access_worker over reads.run")

        fake_backend = SimpleNamespace(
            access_worker=FakeWorker(),
            reads=FakeReads(),
        )
        door = self.assist_routes._door(fake_backend, SimpleNamespace(key="r1"))
        allowed = door([{"item_id": "m1", "audiences": [], "markings": [], "citations": ["erp://po/1"]}])
        self.assertEqual(allowed, {"m1"})
        self.assertEqual(calls, ["access_worker(timeout=15.0,priority=-1)"])

    def _make_assist_backend(self, pool, door_mark_fn):
        return SimpleNamespace(
            _assist_drafts_ver=0,
            doors=SimpleNamespace(access_mark=door_mark_fn),
            memory=SimpleNamespace(pool=pool),
            autopilot_prepared_list=lambda r: SimpleNamespace(items=[]),
            _prepared_read=lambda r: SimpleNamespace(items=[]),
            _apa_is_owner=lambda r: False,
            _apa_is_everyone=lambda r: False,
            _apa_me=lambda r: [r.key],
            _apa_pools=lambda r: (),
            _apa_state=lambda: Path("/tmp/nonexistent-state"),
            _apa_rows=lambda st: [],
            _apa_never=lambda st, ids: frozenset(),
            _apa_held_kinds=lambda r: (),
            _apa_names_of=lambda r: {},
            _apa_staff_people=lambda: (),
            reads=SimpleNamespace(run=lambda fn, **kw: fn(None)),
            access=lambda r, handles: set(handles),
        )

    def _make_pool_conn(self, exc: Exception | None = None):
        class FakeConn:
            def cursor(self): return self
            def execute(self, *a, **kw):
                if exc is not None:
                    raise exc
                return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

        class Ctx:
            def __enter__(self): return FakeConn()
            def __exit__(self, *a): return None

        return SimpleNamespace(connection=lambda: Ctx())

    def test_matters_list_handles_query_canceled_gracefully_and_isolates_reader_door_marks(self) -> None:
        r_a = SimpleNamespace(key="user:a", session=SimpleNamespace(view_as=False))
        r_b = SimpleNamespace(key="user:b", session=SimpleNamespace(view_as=False))

        marks = {"user:a": "dm-a", "user:b": "dm-b"}
        backend = self._make_assist_backend(
            self._make_pool_conn(), lambda r: marks.get(r.key),
        )
        sample_a = {
            "items": [{
                "item_id": "mA", "queue_card": False, "sender": "vendor@example.com",
                "channel": "mail", "subject": "PO 1", "message": "Checking status",
                "kind": "reply", "kind_of_matter": "conversation",
                "summary": "Checking PO 1", "note": "Follow up on delivery",
                "body": "Hi, checking on PO 1.", "to": ["vendor@example.com"],
                "basis_at": "2026-11-28T00:00:00Z", "touched_at": "2026-11-28T00:00:00Z",
                "state": "open", "verified_at": None, "plan_status": "ready",
                "plan_reason": "", "owner": "user:a",
            }],
            "total": 1, "next": None, "older": 0, "status": "ok", "as_of": None, "reason": "",
        }
        sample_b = {**sample_a, "items": [{**sample_a["items"][0], "item_id": "mB", "owner": "user:b"}]}

        as_items_calls = 0

        def fake_as_items(pg, owners, **kw):
            nonlocal as_items_calls
            as_items_calls += 1
            return sample_a if "user:a" in owners else sample_b

        with (
            mock.patch.object(self.assist_routes, "_has_open_matters", return_value=True),
            mock.patch.object(self.assist_routes, "_already_replied_matter_ids", return_value=set()),
            mock.patch("operating.assist_matters.as_items", side_effect=fake_as_items),
            mock.patch("operating.assist_matters.shown_to", return_value=False),
            mock.patch("operating.autopilot_engine.load_draft", return_value=()),
        ):
            res_a1 = self.assist_routes.matters_list(backend, r_a, include_queue=False)
            res_a2 = self.assist_routes.matters_list(backend, r_a, include_queue=False)
            res_b = self.assist_routes.matters_list(backend, r_b, include_queue=False)

        self.assertEqual([i.item_id for i in res_a1.items], ["mA"])
        self.assertEqual([i.item_id for i in res_a2.items], ["mA"])
        self.assertEqual([i.item_id for i in res_b.items], ["mB"])
        self.assertEqual(as_items_calls, 2)

        with (
            mock.patch.object(self.assist_routes, "_MATTERS_TTL_S", 0.0),
            mock.patch.object(self.assist_routes, "_has_open_matters", side_effect=psycopg.errors.QueryCanceled("timeout")),
            mock.patch("operating.assist_matters.shown_to", return_value=False),
            mock.patch("operating.autopilot_engine.load_draft", return_value=()),
        ):
            stale_res = self.assist_routes.matters_list(backend, r_a, include_queue=False)
        self.assertEqual(stale_res.status, "stale")
        self.assertEqual([i.item_id for i in stale_res.items], ["mA"])

        self.assist_routes._MATTERS_CACHE.clear()
        with (
            mock.patch.object(self.assist_routes, "_has_open_matters", side_effect=psycopg.errors.QueryCanceled("timeout")),
            mock.patch("operating.assist_matters.shown_to", return_value=False),
            mock.patch("operating.autopilot_engine.load_draft", return_value=()),
        ):
            empty_res = self.assist_routes.matters_list(backend, r_a, include_queue=False)
        self.assertEqual(empty_res.status, "stale")
        self.assertEqual(empty_res.items, [])

    def test_a_failed_open_matters_check_is_unreadable_never_not_opted_in(self) -> None:
        """12-02: the check timed out under load and was answered False, so four pilot users
        who had not opted in but held hundreds of open matters were told "not_opted_in" and
        saw no asks on Home. A failed read is raised and said as unreadable."""
        import psycopg
        backend = self._make_assist_backend(self._make_pool_conn(psycopg.errors.QueryCanceled("timeout")),
                                            lambda r: "")
        reader = SimpleNamespace(key="employee:x", session=SimpleNamespace(view_as=True))
        with self.assertRaises(psycopg.errors.QueryCanceled):
            self.assist_routes._has_open_matters(self._make_pool_conn(psycopg.errors.QueryCanceled("t")).connection().__enter__(), {"x"})
        with (
            mock.patch("operating.assist_matters.shown_to", return_value=False),
            mock.patch("operating.autopilot_engine.load_draft", return_value=()),
        ):
            out = self.open_work.store(backend, reader)
        self.assertEqual(out["status"], "unreadable")
        self.assertNotEqual(out.get("reason"), "not_opted_in")
        # any database error (not only a timeout) is said, never a 500
        backend = self._make_assist_backend(
            self._make_pool_conn(psycopg.errors.InsufficientPrivilege("no")), lambda r: "")
        with (
            mock.patch("operating.assist_matters.shown_to", return_value=False),
            mock.patch("operating.autopilot_engine.load_draft", return_value=()),
        ):
            self.assertEqual(self.open_work.store(backend, reader)["status"], "unreadable")

    def test_a_second_reader_of_a_list_being_read_waits_a_bounded_time(self) -> None:
        """A slow list read (up to LIST_STATEMENT_TIMEOUT) never holds the other requests for
        the same list: they wait FOLLOWER_WAIT_S, then are told it is still being read."""
        import threading
        reader = SimpleNamespace(key="employee:x", session=SimpleNamespace(view_as=False))
        backend = self._make_assist_backend(self._make_pool_conn(), lambda r: "dm-x")
        started, release = threading.Event(), threading.Event()

        def slow_as_items(pg, owners, **kw):
            started.set()
            release.wait(5)
            return {"status": "ok", "items": [], "total": 0, "next": None, "older": 0}
        with (
            mock.patch.object(self.assist_routes, "FOLLOWER_WAIT_S", 0.05),
            mock.patch("operating.assist_matters.as_items", side_effect=slow_as_items),
            mock.patch("operating.assist_matters.shown_to", return_value=True),
            mock.patch("operating.autopilot_engine.load_draft", return_value=()),
        ):
            self.open_work._OPEN_WORK_CACHE.clear()
            leader = threading.Thread(target=self.open_work.store, args=(backend, reader))
            leader.start()
            self.assertTrue(started.wait(5))
            t0 = time.monotonic()
            out = self.open_work.store(backend, reader)
            waited = time.monotonic() - t0
            release.set()
            leader.join(5)
        self.assertEqual(out["status"], "unreadable")
        self.assertIn("still being read", out["reason"])
        self.assertLess(waited, 2.0)

    def test_open_work_store_handles_query_canceled_and_never_caches_empty_door_mark(self) -> None:
        r_a = SimpleNamespace(key="user:a", session=SimpleNamespace(view_as=False))
        cur_mark = [""]
        backend = self._make_assist_backend(self._make_pool_conn(), lambda r: cur_mark[0])

        calls = 0

        def fake_as_items(pg, owners, **kw):
            nonlocal calls
            calls += 1
            return {"status": "ok", "items": [], "total": 0, "next": None, "older": 0}

        with (
            mock.patch.object(self.assist_routes, "_has_open_matters", return_value=False),
            mock.patch("operating.assist_matters.as_items", side_effect=fake_as_items),
            mock.patch("operating.assist_matters.shown_to", return_value=True),
            mock.patch("operating.autopilot_engine.load_draft", return_value=()),
        ):
            self.open_work.store(backend, r_a)
            self.open_work.store(backend, r_a)
        self.assertEqual(calls, 2)

        cur_mark[0] = "dm-a"
        with (
            mock.patch("operating.assist_matters.as_items", side_effect=psycopg.errors.QueryCanceled("stmt timeout")),
            mock.patch("operating.assist_matters.shown_to", return_value=True),
            mock.patch("operating.autopilot_engine.load_draft", return_value=()),
        ):
            out = self.open_work.store(backend, r_a)
        self.assertEqual(out["status"], "unreadable")
        self.assertEqual(out["items"], [])


class TestSimpleAskFastAndCover(unittest.TestCase):
    def test_needs_sync_check_allows_single_direct_complete_read(self) -> None:
        from operator_api import ask_cover

        for tool_name in ("plx.open", "plx.my_open_work", "plx.my_work", "plx.read_document"):
            ok, why = ask_cover.needs_sync_check(
                "PO was ordered on Nov 10.",
                [{"type": "tool_call", "name": tool_name, "arguments": {}, "result": {"ok": True}}],
            )
            self.assertFalse(ok, msg=f"{tool_name} -> {(ok, why)}")
            self.assertEqual(why, "low_risk_reads_complete")

        sync_multi, why_m = ask_cover.needs_sync_check(
            "All 2 items confirmed.",
            [
                {"type": "tool_call", "name": "plx.open", "arguments": {}, "result": {"ok": True}},
                {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1 WHERE 1=1"}, "result": {"rows": [[1]]}},
            ],
        )
        self.assertTrue(sync_multi)
        self.assertEqual(why_m, "scoped_universal_or_aggregate")

        sync_trunc, why_t = ask_cover.needs_sync_check(
            "Truncated result.",
            [{"type": "tool_call", "name": "plx.open", "arguments": {}, "result": {"truncated": True}}],
        )
        self.assertTrue(sync_trunc)
        self.assertEqual(why_t, "direct_read_truncated")

    def test_checking_fast_mode_skips_blocking_sync_cover(self) -> None:
        from operator_api import ask_cover, simple_ask

        asker = SimpleNamespace(_ask_cover_mode="auto")
        emitted: list[tuple[str, dict]] = []
        checker = simple_ask.Checking(
            asker, "What is the purchase order status?",
            lambda e, d: emitted.append((e, dict(d))), fast=True,
        )
        with (
            mock.patch.object(ask_cover, "cover_mode", return_value="smart"),
            mock.patch.object(ask_cover, "needs_sync_check", return_value=(True, "multi_step_synthesis")),
            mock.patch.object(ask_cover, "meta_framing", return_value=False),
            mock.patch("operator_api.ask_refs.render", return_value=SimpleNamespace(untraced=[], bad=[])),
            mock.patch("operator_api.simple_ask.threading.Thread") as th_cls,
        ):
            ran = SimpleNamespace(
                events=[
                    {"type": "tool_call", "name": "plx.open", "arguments": {}, "result": {"ok": True}},
                    {"type": "tool_call", "name": "plx.sql", "arguments": {}, "result": {"rows": []}},
                ],
                untraced=(),
            )
            out = checker._cover(ran, "The purchase order is open.", "The purchase order is open.", send=True)
        self.assertIsNone(out)
        th_cls.assert_called_once()


class TestRouteSpeedCachingAndQueries(unittest.TestCase):
    def test_hot_read_cache_ttls(self) -> None:
        from operator_api.app import _HotReadCache

        self.assertEqual(_HotReadCache.ttl_for("/api/records/list"), 30.0)
        self.assertEqual(_HotReadCache.ttl_for("/api/sharepoint/folders"), 300.0)
        self.assertEqual(_HotReadCache.ttl_for("/api/biz/page"), 20.0)
        self.assertEqual(_HotReadCache.ttl_for("/api/records/views"), 120.0)
        self.assertEqual(_HotReadCache.ttl_for("/api/insights"), 30.0)

    def test_sharepoint_folders_single_flight_and_stale_while_revalidate(self) -> None:
        from operator_api.instruct_api import InstructMixin

        calls = 0
        lock = threading.Lock()
        barrier = threading.Barrier(5)

        class FakeInstruct(InstructMixin):
            def __init__(self) -> None:
                self._sp_folders_lock = threading.Lock()
                self._sp_folders_flight = None
                self._sp_folders_bg_running = False
                self._sp_folders_cache = None

            def _compute_sharepoint_folders(self) -> list[dict]:
                nonlocal calls
                with lock:
                    calls += 1
                time.sleep(0.02)
                return [{"id": f"f{calls}", "name": "Ops", "path": "/Ops"}]

        obj = FakeInstruct()
        reader = SimpleNamespace(key="u:1")
        outs: list[list[dict]] = []

        def worker() -> None:
            barrier.wait()
            outs.append(obj.sharepoint_folders(reader, limit=10))

        ts = [threading.Thread(target=worker) for _ in range(5)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()

        self.assertEqual(calls, 1)
        self.assertEqual(len(outs), 5)

        with obj._sp_folders_lock:
            obj._sp_folders_cache = (time.monotonic() - 700.0, [{"id": "f1", "name": "Ops", "path": "/Ops"}])
        with mock.patch("threading.Thread") as bg_thread:
            stale_hit = obj.sharepoint_folders(reader, limit=10)
        self.assertEqual(stale_hit[0]["id"], "f1")
        bg_thread.assert_called_once()

    def test_page_sql_handle_sets_isolate_by_backend_and_cache(self) -> None:
        from operator_api import page_sql

        page_sql._HANDLE_SET_CACHE.clear()
        page_sql._CHOICES_CACHE.clear()
        try:
            queries = 0

            class FakePgConn:
                def execute(self, sql: str, params: object = None):
                    nonlocal queries
                    queries += 1
                    return SimpleNamespace(fetchall=lambda: [(f"so:{queries}",)])

            class FakePool:
                def connection(self):
                    class Ctx:
                        def __enter__(self_ctx): return FakePgConn()
                        def __exit__(self_ctx, *a): return None
                    return Ctx()

            b1 = SimpleNamespace(pg_dsn="postgresql:///p", pg=lambda: FakePool())
            b2 = SimpleNamespace(pg_dsn="postgresql:///p", pg=lambda: FakePool())

            s1a = page_sql._sales_order_non_live_handles(b1, ["so:1"])
            s1b = page_sql._sales_order_non_live_handles(b1, ["so:1"])
            s2 = page_sql._sales_order_non_live_handles(b2, ["so:1"])
            self.assertEqual(s1a, s1b)
            self.assertNotEqual(s1a, s2)
            self.assertEqual(queries, 2)
        finally:
            page_sql._HANDLE_SET_CACHE.clear()
            page_sql._CHOICES_CACHE.clear()

    def test_briefs_attach_open_items_calls_followups_all_once(self) -> None:
        from operator_api import briefs

        all_calls = 0

        class FakeFollowUps:
            def all(self):
                nonlocal all_calls
                all_calls += 1
                return []

        raw = [
            {"id": "e1", "series_id": "s1", "title": "Weekly A"},
            {"id": "e2", "series_id": "s2", "title": "Weekly B"},
            {"id": "e3", "series_id": "s3", "title": "Weekly C"},
        ]
        with (
            mock.patch.object(briefs, "_follow_ups", return_value=FakeFollowUps()),
            mock.patch("operating.meeting_followup.carried_items", return_value=[]),
        ):
            out = briefs._attach_open_items(raw, SimpleNamespace(key="u:1"), frozenset({"e1", "e2", "e3"}), "/tmp")
        self.assertEqual(len(out), 3)
        self.assertEqual(all_calls, 1)

    def test_insights_list_uses_single_connection_list_and_layout(self) -> None:
        from operator_api.insights import InsightsMixin

        called = {"single": 0, "list": 0, "layout": 0}

        class FakeStore:
            def list_and_layout(self, owner: str):
                called["single"] += 1
                return [], ([], [])

            def list(self, owner: str):
                called["list"] += 1
                return []

            def layout(self, owner: str):
                called["layout"] += 1
                return [], []

        class FakeHost(InsightsMixin):
            def _insight_scope(self, reader):
                return (False, "u:1", frozenset(), frozenset())

            def _builtin_for(self, reader, everyone):
                return []

            def insight_store(self):
                return FakeStore()

            def _insight_keeper(self):
                return SimpleNamespace(ahead=lambda *a, **kw: None)

        host = FakeHost()
        reader = SimpleNamespace(key="u:1")
        out = host.insights_list(reader)
        self.assertEqual(out.scope, "self")
        self.assertEqual(called["single"], 1)
        self.assertEqual(called["list"], 0)
        self.assertEqual(called["layout"], 0)


if __name__ == "__main__":
    unittest.main()
