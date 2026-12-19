"""The chunked runner (``operating.pg.chunked``) and its maintenance jobs on a throwaway
Postgres: a stopped run resumes to what one full run leaves; a failed slice loses only
itself; a statement past the budget is cut and split (the split survives a rerun); the disk
floor, a window lock and the run budget stop it cleanly before a slice starts; a rehearsal
keeps nothing and projects the full run; one run of a job at a time."""
from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from operating.pg import chunked, maintenance
from operating.tests import pg_testdb


def insert(conn, n):
    conn.execute("INSERT INTO t (n) VALUES (%s)", (n,))
    return {"n": n}


def insert_then_fail(conn, n):
    conn.execute("INSERT INTO t (n) VALUES (%s)", (n,))
    raise ValueError("boom")


def slow(conn, n):
    conn.execute("SELECT pg_sleep(3)")
    conn.execute("INSERT INTO t (n) VALUES (%s)", (n,))


def held_unless_free(conn, n):
    """Slice 1 is held (a reader on its table, as on the box) until ``free`` has a row."""
    if n == 1 and not conn.execute("SELECT count(*) FROM free").fetchone()[0]:
        raise chunked.SliceBlocked("pg_repack_not_rewritten: public.t1: held by views-stream "
                                   "(pid 42, transaction 900 s)")
    conn.execute("INSERT INTO t (n) VALUES (%s) ON CONFLICT DO NOTHING", (n,))
    return {"n": n}


def make_job(n=10, parts=2, fn=insert, name="j"):
    return chunked.Job(name=name, slices=[
        chunked.Slice(key=f"{i:03d}", part=f"p{i % parts}", fn=fn, args=(i,), weight=1 + i)
        for i in range(n)])


class ReindexAdmissionTests(unittest.TestCase):
    def test_busy_stale_copy_cleanup_does_not_submit_ddl(self):
        for load, old, error in ((25, None, chunked.DeferResumable),
                                 (1, ("stream", 123, 75), chunked.SliceBlocked)):
            conn = Mock()
            conn.execute.return_value.fetchone.return_value = (False,)
            with self.subTest(load=load), patch.object(
                    maintenance, "_leftovers", return_value=["public.ks_pkey_ccnew"]), patch.object(
                    maintenance, "_old_snapshot", return_value=old), self.assertRaises(error):
                maintenance._reindex_one(conn, "public.ks_pkey", 62, 120, 24, 120, load=lambda: load)
            self.assertFalse(any(call.args[0].startswith(("DROP ", "REINDEX "))
                                 for call in conn.execute.call_args_list))

    def test_load_jump_during_wal_wait_defers_before_ddl(self):
        conn = Mock()
        conn.execute.return_value.fetchone.side_effect = [(False,), (100,)]
        with patch.object(maintenance, "_leftovers", return_value=[]), patch.object(
                maintenance, "_density", return_value=20), patch.object(
                maintenance, "_old_snapshot", return_value=None), patch.object(
                maintenance.wal_budget.Budget, "for_conn") as budget:
            with self.assertRaisesRegex(chunked.DeferResumable, "reindex_load_high"):
                maintenance._reindex_one(conn, "public.ks_pkey", 62, 120, 24, 60,
                                         load=Mock(side_effect=[1, 25]))
            budget.return_value.wait.assert_called_once()
        self.assertFalse(any(call.args[0].startswith(("DROP ", "REINDEX "))
                             for call in conn.execute.call_args_list))

    def test_snapshot_opened_during_wal_wait_must_clear_before_reindex(self):
        conn = Mock()
        conn.execute.return_value.fetchone.side_effect = [(False,), (100,), (75,)]
        events = []
        with patch.object(maintenance, "_leftovers", return_value=[]), patch.object(
                maintenance, "_density", return_value=50), patch.object(
                maintenance, "_old_snapshot", side_effect=[None, ("stream", 123, 75), None, None]), \
                patch.object(maintenance.wal_budget.Budget, "for_conn") as budget:
            budget.return_value.wait.side_effect = lambda **kw: events.append("wal")
            result = maintenance._reindex_one(conn, "public.ks_pkey", 62, 120, 24, 60,
                                               load=lambda: 1, sleep=events.append)
        self.assertEqual(events, ["wal", 60, "wal"])
        self.assertEqual(result["bytes_after"], 75)
        self.assertEqual(sum(call.args[0].startswith("REINDEX ")
                             for call in conn.execute.call_args_list), 1)


class _Quiet:
    def write(self, *_):
        pass

    def flush(self):
        pass


QUIET = _Quiet()


class DiskUnitTests(unittest.TestCase):
    def test_free_bytes_and_running_slices_use_the_same_gib_floor(self):
        hook = chunked.disk_floor("/scratch", 60)
        pending = chunked.Slice(key="pending", disk_gb=1.5)
        running = [chunked.Slice(key="running", disk_gb=0.5)]
        with patch.object(shutil, "disk_usage") as usage:
            usage.return_value.free = 62 * 1024 ** 3 - 1
            self.assertIsNotNone(hook(pending, running))
            usage.assert_called_once_with("/scratch")
            usage.return_value.free += 1
            self.assertIsNone(hook(pending, running))

    def test_plain_and_bloat_repack_declare_the_same_full_copy(self):
        size = 3 * 1024 ** 3 + 8192
        with patch.object(maintenance, "_sizes", return_value={"public.t": size}):
            plain, = maintenance.repack(None, tables="public.t").slices
        candidate = {"table": "public.t", "total_bytes": size}
        with patch.object(maintenance, "find_bloated_tables", return_value=[candidate]):
            bloated, = maintenance.bloat_repack(None).slices
        self.assertEqual(plain.disk_gb, size / 1024 ** 3)
        self.assertEqual(bloated.disk_gb, plain.disk_gb)

    def test_reindex_declares_padded_gib_and_falls_back_to_full_size(self):
        conn = Mock()
        gib = 1024 ** 3
        for estimate, expected in ((5 * gib, 6), (9 * gib, 10), (None, 10), (0, 10)):
            with self.subTest(estimate=estimate):
                conn.execute.return_value.fetchall.return_value = [
                    ("public.idx", "public.t", 10 * gib, estimate)]
                sl, = maintenance.reindex(conn, indexes="public.idx").slices
                self.assertEqual(sl.disk_gb, expected)


class ChunkedTests(unittest.TestCase):
    def setUp(self):
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE t (n int PRIMARY KEY)")

    def rows(self):
        with chunked._connect(self.dsn, autocommit=True) as conn:
            return sorted(r[0] for r in conn.execute("SELECT n FROM t"))

    def marks(self, job="j"):
        return chunked.status(self.dsn, job)["checkpoints"]

    def test_a_held_slice_is_skipped_the_rest_done_and_two_runs_alarm(self):
        from operating import ops_alarms
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE free (x int)")
        probes = ops_alarms.Probes()
        for night in ("n1", "n2"):
            out = chunked.run(self.dsn, make_job(n=3, fn=held_unless_free, name=f"up-{night}"),
                              workers=1, log=QUIET)
            # the slices behind the held one ran; the run says what it skipped, exit 3
            self.assertEqual((out["state"], out["exit"], out["done"]), ("stopped", 3, 2))
            self.assertEqual([b["key"] for b in out["blocked"]], ["001"])
            checks = ops_alarms.upkeep_blocked_checks(self.dsn, probes)
            if night == "n1":
                self.assertEqual(checks, [])                  # once is not an alarm
        self.assertEqual([c["name"] for c in checks], ["pg_upkeep_blocked:001"])
        self.assertEqual((checks[0]["state"], checks[0]["level"]), ("breach", "high"))
        self.assertIn("up-n1, up-n2", checks[0]["detail"])
        self.assertIn("views-stream (pid 42", checks[0]["detail"])   # the holder named
        said = ops_alarms.line(checks[0])                       # the mailed line
        self.assertIn("Postgres upkeep blocked on a table", said)
        self.assertIn("001", said)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("INSERT INTO free VALUES (1)")
        out = chunked.run(self.dsn, make_job(n=3, fn=held_unless_free, name="up-n3"),
                          workers=1, log=QUIET)
        self.assertEqual((out["state"], out["done"], out["blocked"]), ("done", 3, []))
        self.assertEqual(ops_alarms.upkeep_blocked_checks(self.dsn, probes), [])  # cleared
        self.assertEqual(self.rows(), [0, 1, 2])

    def test_checkpoints_never_move_the_data_version(self):
        # 12-18: each maintenance slice's checkpoint in ontology.load_state moved
        # ontology.sq_data_version(), and the traverse facts' fold then refused
        # (load_or_migration_since): plx-ontology-pg-follow re-read every link fact in one
        # 46-min snapshot. Checkpoints and blocked notes live in their own table.
        migration = (Path(chunked.__file__).parent / "migrations"
                     / "0160_chunked_checkpoints.sql").read_text()
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE free (x int)")
            conn.execute("CREATE SCHEMA ontology")
            conn.execute("CREATE TABLE ontology.load_state (name text PRIMARY KEY, value jsonb "
                         "NOT NULL, updated_at timestamptz NOT NULL DEFAULT now())")
            conn.execute("INSERT INTO ontology.load_state VALUES "
                         "('delta:a', '{}', '2026-12-18 10:00+00'), "
                         "('chunked:old:001', '{}', '2026-12-18 11:00+00'), "
                         "('chunked-blocked:x', '{}', '2026-12-18 09:00+00')")
            conn.execute(migration)
            # the rows written before move; the newest stays, so the version never steps back
            self.assertEqual(sorted(r[0] for r in conn.execute(
                "SELECT name FROM ontology.load_state")), ["chunked:old:001", "delta:a"])
            self.assertEqual(sorted(r[0] for r in conn.execute(
                "SELECT name FROM ontology.chunked_checkpoints")),
                ["chunked-blocked:x", "chunked:old:001"])
            before = conn.execute("SELECT name, value, updated_at FROM ontology.load_state "
                                  "ORDER BY name").fetchall()
        out = chunked.run(self.dsn, make_job(n=3, fn=held_unless_free, name="up"),
                          workers=1, log=QUIET)
        self.assertEqual((out["done"], [b["key"] for b in out["blocked"]]), (2, ["001"]))
        with chunked._connect(self.dsn, autocommit=True) as conn:
            after = conn.execute("SELECT name, value, updated_at FROM ontology.load_state "
                                 "ORDER BY name").fetchall()
        self.assertEqual(after, before)
        self.assertEqual(self.marks("up"), 2)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            # the note moved by 0160 and the one this run wrote, both in the new table
            self.assertEqual(sorted(chunked.blocked_notes(conn)), ["001", "x"])

    def test_stopped_run_resumes_to_full_run(self):
        started = []

        def admit(_sl):
            started.append(1)
            return None if len(started) <= 4 else "full"
        first = chunked.run(self.dsn, make_job(), workers=1, log=QUIET,
                            hooks=[chunked.admission(admit)])
        self.assertEqual((first["state"], first["exit"], first["done"]), ("stopped", 3, 4))
        self.assertEqual(first["stopped"], "full")
        self.assertEqual(len(self.rows()), 4)
        second = chunked.run(self.dsn, make_job(), workers=3, log=QUIET)
        self.assertEqual((second["state"], second["done_before"], second["done"]),
                         ("done", 4, 6))
        self.assertEqual(self.rows(), list(range(10)))
        self.assertEqual(self.marks(), 10)
        third = chunked.run(self.dsn, make_job(), workers=3, log=QUIET)
        self.assertEqual((third["done"], third["done_before"]), (0, 10))

    def test_heaviest_first_and_lightest_first(self):
        order = []
        job = make_job(5)
        chunked.run(self.dsn, job, workers=1, log=QUIET, hooks=[
            lambda sl, _r: order.append(sl.key)])
        self.assertEqual(order, ["004", "003", "002", "001", "000"])
        chunked.reset(self.dsn, "j")
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("TRUNCATE t")
        order.clear()
        job.order = "lightest"
        chunked.run(self.dsn, job, workers=1, log=QUIET, hooks=[
            lambda sl, _r: order.append(sl.key)])
        self.assertEqual(order, ["000", "001", "002", "003", "004"])

    def test_failed_slice_loses_only_itself(self):
        job = make_job(4)
        job.slices.append(chunked.Slice(key="bad", part="p0", fn=insert_then_fail,
                                        args=(99,), weight=0))
        out = chunked.run(self.dsn, job, workers=1, log=QUIET)
        self.assertEqual((out["state"], out["exit"]), ("failed", 1))
        self.assertEqual(out["failed"]["key"], "bad")
        self.assertNotIn(99, self.rows())          # its insert rolled back
        self.assertEqual(self.rows(), [0, 1, 2, 3])  # the others committed
        self.assertEqual(self.marks(), 4)

    def test_statement_budget_cuts_and_splits(self):
        job = chunked.Job(name="s", slices=[chunked.Slice(key="big", part="p", fn=slow,
                                                          args=(7,))])
        out = chunked.run(self.dsn, job, workers=1, statement_seconds=0.5, log=QUIET)
        self.assertEqual(out["failed"]["error"], "statement_budget")
        self.assertEqual(self.rows(), [])
        job.split = lambda sl: [chunked.Slice(key=f"{sl.key}/{i}", part=sl.part, fn=insert,
                                              args=(10 + i,)) for i in range(2)]
        out = chunked.run(self.dsn, job, workers=1, statement_seconds=0.5, log=QUIET)
        self.assertEqual((out["state"], out["split"], out["done"]), ("done", 1, 2))
        self.assertEqual(self.rows(), [10, 11])
        again = chunked.run(self.dsn, job, workers=1, statement_seconds=0.5, log=QUIET)
        self.assertEqual((again["split"], again["done_before"], again["done"]), (1, 2, 0))
        job.split = lambda sl: [chunked.Slice(key="other", part=sl.part, fn=insert,
                                              args=(1,))]
        changed = chunked.run(self.dsn, job, workers=1, log=QUIET)
        self.assertEqual(changed["failed"]["error"], "split_changed")

    def test_disk_floor_counts_running_slices(self):
        job = make_job(4, parts=1)
        job.slices = [chunked.Slice(key=s.key, part=s.part, fn=s.fn, args=s.args,
                                    weight=s.weight, disk_gb=10) for s in job.slices]
        hook = chunked.disk_floor("/x", 30, free_gb=lambda _p: 35)
        out = chunked.run(self.dsn, job, workers=2, log=QUIET, hooks=[hook])
        self.assertEqual(out["state"], "stopped")
        self.assertTrue(out["stopped"].startswith("disk_budget"))
        self.assertEqual(out["done"], 0)
        roomy = chunked.disk_floor("/x", 30, free_gb=lambda _p: 45)
        sl = job.slices[0]
        self.assertIsNone(roomy(sl, []))
        self.assertIsNotNone(roomy(sl, [sl]))   # a second one in flight would pass the floor

    def test_window_lock_and_budget_and_signal_stop(self):
        fake = types.ModuleType("ontology.window_lock")
        fake.JOB_UNITS = {"delta": ()}
        fake.refusal = lambda job, **_: "held by train (phase 1)" if job == "delta" else None
        live = [{"window": "mine", "expired": False, "reason": "repack"},
                {"window": "old", "expired": True},
                {"window": "train", "expired": False, "reason": "phase 2"}]
        fake.holds = lambda **_: list(live)
        sys.modules["ontology.window_lock"] = fake
        self.addCleanup(sys.modules.pop, "ontology.window_lock", None)
        out = chunked.run(self.dsn, make_job(), log=QUIET,
                          hooks=[chunked.window_free("delta")])
        self.assertEqual(out["stopped"], "window_held: held by train (phase 1)")
        # maintenance (a job the locks do not name) yields to any live hold but its own
        out = chunked.run(self.dsn, make_job(), log=QUIET,
                          hooks=[chunked.window_free(own="mine")])
        self.assertEqual(out["stopped"], "window_held: held by train (phase 2)")
        live.pop()
        hooks = [chunked.window_free(own="mine"), chunked.window_held("mine")]
        self.assertIsNone(hooks[0](make_job().slices[0], []))
        self.assertIsNone(hooks[1](make_job().slices[0], []))
        live[0]["expired"] = True   # the run's own lease ran out
        out = chunked.run(self.dsn, make_job(), log=QUIET, hooks=[chunked.window_held("mine")])
        self.assertEqual(out["stopped"], "lease_lost: window mine is no longer held")
        out = chunked.run(self.dsn, make_job(), log=QUIET, hooks=[chunked.window_held("w")])
        self.assertTrue(out["stopped"].startswith("lease_lost"))
        out = chunked.run(self.dsn, make_job(), log=QUIET, budget_minutes=0)
        self.assertEqual((out["stopped"], out["done"]), ("budget", 0))
        stop = chunked.Stop()
        stop.set("signal_SIGTERM")
        out = chunked.run(self.dsn, make_job(), log=QUIET, stop=stop)
        self.assertEqual((out["stopped"], out["exit"]), ("signal_SIGTERM", 3))
        self.assertEqual(self.rows(), [])

    def test_rehearsal_never_runs_untransactional_slices(self):
        job = make_job(4, parts=1)
        job.slices.append(chunked.Slice(key="vac", part="vacuum", fn=insert, args=(50,),
                                        transactional=False))
        out = chunked.run(self.dsn, job, rehearse=0.5, log=QUIET)
        self.assertEqual(out["unmeasured_parts"], ["vacuum"])
        self.assertFalse(out["fits_budget"])
        self.assertEqual(self.rows(), [])   # nothing ran that could not roll back
        out = chunked.run(self.dsn, job, rehearse=0.5, log=QUIET,
                          rehearse_untransactional=True)
        self.assertEqual(out["unmeasured_parts"], [])
        self.assertEqual(self.rows(), [50])   # on a scratch copy it runs, and is timed
        self.assertEqual(self.marks(), 0)

    def test_rehearsal_keeps_nothing_and_projects(self):
        out = chunked.run(self.dsn, make_job(20, parts=2), rehearse=0.1, log=QUIET,
                          budget_minutes=60)
        self.assertEqual(out["state"], "rehearsed")
        self.assertEqual(out["sampled"], 2)   # one of each part's ten
        self.assertEqual(sorted(out["projected_part_minutes"]), ["p0", "p1"])
        self.assertTrue(out["fits_budget"])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.marks(), 0)
        self.assertEqual(len(chunked.sample(make_job(20, parts=2).slices, 0.25)), 6)

    def test_one_run_of_a_job_at_a_time(self):
        held = chunked._job_lock(self.dsn, make_job())
        self.addCleanup(held.close)
        out = chunked.run(self.dsn, make_job(), log=QUIET)
        self.assertEqual((out["state"], out["exit"]), ("job_running", 75))
        self.assertEqual(self.rows(), [])


class MaintenanceTests(unittest.TestCase):
    def test_factories_resolve_by_registered_name_only(self):
        from operating.pg import maintenance
        self.assertIs(chunked._resolve("operating.pg.maintenance:repack"), maintenance.repack)
        self.assertIs(chunked._resolve(maintenance.vacuum), maintenance.vacuum)
        with self.assertRaises(ValueError):
            chunked._resolve("os:system")

    def setUp(self):
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE src (n int, pad text)")
            conn.execute("INSERT INTO src SELECT g, repeat('x', 200) FROM "
                         "generate_series(1, 20000) g")
            conn.execute("CREATE INDEX src_n ON src (n)")

    def test_vacuum_and_drop_index_jobs(self):
        with chunked._connect(self.dsn, autocommit=True) as conn:
            job = maintenance.vacuum(conn, tables="public.src,public.missing", run="t")
            self.assertEqual([s.key for s in job.slices], ["public.src"])
            drop = maintenance.drop_indexes(conn, indexes="public.src_n", run="t")
        self.assertEqual(chunked.run(self.dsn, job, log=QUIET)["state"], "done")
        out = chunked.run(self.dsn, drop, log=QUIET)
        self.assertEqual((out["state"], out["done"]), ("done", 1))
        with chunked._connect(self.dsn, autocommit=True) as conn:
            self.assertIsNone(conn.execute("SELECT to_regclass('public.src_n')").fetchone()[0])
            with self.assertRaises(ValueError):
                maintenance.vacuum(conn, tables="public.src; DROP TABLE src")

    def test_repack_declares_size_and_goes_lightest_first(self):
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE tiny (n int)")
            job = maintenance.repack(conn, tables="public.src,public.tiny", run="t")
        self.assertEqual(job.order, "lightest")
        sizes = {s.key: s.disk_gb for s in job.slices}
        self.assertGreater(sizes["public.src"], sizes["public.tiny"])
        hook = chunked.disk_floor("/x", 30, free_gb=lambda _p: 30 + sizes["public.src"] / 2)
        self.assertIsNone(hook(job.slices[1] if job.slices[1].key == "public.tiny"
                               else job.slices[0], []))

    def test_copy_sample_in_short_range_reads(self):
        name, target = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with chunked._connect(target, autocommit=True) as conn:
            conn.execute("CREATE TABLE src (n int, pad text)")
            job = maintenance.copy_sample(conn, source_dsn=self.dsn, table="public.src",
                                          fraction="0.25", pages="20", run="t")
        self.assertGreater(len(job.slices), 1)
        out = chunked.run(target, job, workers=2, log=QUIET)
        self.assertEqual(out["state"], "done")
        with chunked._connect(target, autocommit=True) as conn:
            copied = conn.execute("SELECT count(*) FROM src").fetchone()[0]
        self.assertTrue(3000 < copied < 8000, copied)   # about a quarter of 20,000
        again = chunked.run(target, job, workers=2, log=QUIET)
        self.assertEqual(again["done"], 0)              # resumed: nothing copied twice
        with chunked._connect(target, autocommit=True) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM src").fetchone()[0], copied)


@unittest.skipUnless(shutil.which("pg_repack"), "pg_repack client not installed")
class RepackOutcomeTests(unittest.TestCase):
    """``maintenance.repack``: pg_repack --no-kill-backend exits 0 when a reader holds the
    table past --wait-timeout ("Skipping repack ... due to timeout", 12-11 on the box): the
    slice must stay uncheckpointed (the run stops resumable) and the same run rewrites the
    table once the reader is gone."""

    def setUp(self):
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            if conn.execute("SELECT count(*) FROM pg_available_extensions "
                            "WHERE name = 'pg_repack'").fetchone()[0] == 0:
                self.skipTest("pg_repack extension not available on this cluster")
            if not conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                                ).fetchone()[0]:
                self.skipTest("pg_repack runs only as a superuser; this test role is not one")
            conn.execute("CREATE EXTENSION pg_repack")
            conn.execute("CREATE TABLE t (id int PRIMARY KEY, v text)")
            conn.execute("INSERT INTO t SELECT g, repeat('x', 100) FROM generate_series(1, 20000) g")
            conn.execute("DELETE FROM t WHERE id % 2 = 0")

    def filenode(self, conn):
        return conn.execute("SELECT pg_relation_filenode('public.t')").fetchone()[0]

    def test_a_skipped_repack_is_not_done_and_the_same_run_rewrites_it(self):
        with chunked._connect(self.dsn, autocommit=True) as conn, \
                chunked._connect(self.dsn) as reader:
            before = self.filenode(conn)
            reader.execute("SELECT count(*) FROM t").fetchone()   # holds its lock open
            job = maintenance.repack(conn, tables="public.t", run="r", jobs="1",
                                     wait_timeout="1")
            out = chunked.run(self.dsn, job, workers=1, log=QUIET)
            self.assertEqual((out["state"], out["done"]), ("stopped", 0))
            self.assertEqual(self.filenode(conn), before)
            (held,) = out["blocked"]                            # the holder is named
            self.assertEqual(held["key"], "public.t")
            self.assertIn(f"pid {reader.info.backend_pid}", held["why"])
            reader.rollback()
            again = chunked.run(self.dsn, maintenance.repack(
                conn, tables="public.t", run="r", jobs="1", wait_timeout="1"),
                workers=1, log=QUIET)
            self.assertEqual((again["state"], again["done"]), ("done", 1))
            self.assertNotEqual(self.filenode(conn), before)
            self.assertEqual(conn.execute("SELECT count(*) FROM t").fetchone()[0], 10000)


class ReindexTests(unittest.TestCase):
    """``maintenance.reindex``: a churned btree index (deletes and inserts, as
    ontology.reader_key_sets' 297M of each left its key 2.9 GB for 148k rows) is found by
    its size against its rows, rebuilt concurrently and shrinks; named, skipped and gone
    indexes, the load gate and a stopped rebuild's invalid copy."""

    def setUp(self):
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE ks (digest text, key text, PRIMARY KEY (digest, key))")
            conn.execute("CREATE TABLE calm (n int PRIMARY KEY)")
            conn.execute("INSERT INTO calm SELECT generate_series(1, 20000)")
            for round_ in range(8):   # each round: a new set in, the old one out
                conn.execute("INSERT INTO ks SELECT md5(%s || g), md5(g::text) || g FROM "
                             "generate_series(1, 5000) g", (str(round_),))
                conn.execute("DELETE FROM ks WHERE digest NOT IN (SELECT md5(%s || g) FROM "
                             "generate_series(1, 5000) g)", (str(round_),))
            conn.execute("ANALYZE ks")
            conn.execute("ANALYZE calm")

    def size(self, conn, index):
        return conn.execute("SELECT pg_relation_size(%s::regclass)", (index,)).fetchone()[0]

    def test_a_churned_index_is_found_rebuilt_and_shrinks(self):
        with chunked._connect(self.dsn, autocommit=True) as conn:
            before = self.size(conn, "public.ks_pkey")
            job = maintenance.reindex(conn, run="t", min_mb="0", max_load="1000")
            self.assertEqual([s.key for s in job.slices], ["public.ks_pkey"])  # calm is not
            self.assertLess(job.slices[0].disk_gb * 1024 ** 3, before)
            self.assertEqual(job.order, "lightest")
        out = chunked.run(self.dsn, job, workers=1, log=QUIET)
        self.assertEqual((out["state"], out["done"]), ("done", 1))
        with chunked._connect(self.dsn, autocommit=True) as conn:
            after = self.size(conn, "public.ks_pkey")
            self.assertLess(after * 3, before)
            self.assertEqual(conn.execute("SELECT count(*) FROM ks").fetchone()[0], 5000)
            self.assertTrue(conn.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = "
                                         "'public.ks_pkey'::regclass").fetchone()[0])
            again = maintenance.reindex(conn, run="t2", min_mb="0", max_load="1000")
            self.assertEqual(again.slices, [])          # nothing bloated is left

    def test_a_half_empty_index_is_rebuilt_and_a_fresh_one_is_not(self):
        # a quarter of the keys deleted and vacuumed: ~1.9x its estimate at ~52% leaf
        # density, the band the 12-11 measurement found ~19 GB in (the old 2.0x / 50% lines
        # left it); the fresh calm key is not touched
        with chunked._connect(self.dsn, autocommit=True) as conn:
            if not conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                                ).fetchone()[0]:
                self.skipTest("pgstattuple needs a superuser to install; this role is not one")
            conn.execute("CREATE EXTENSION IF NOT EXISTS pgstattuple")   # as on the box
            conn.execute("CREATE TABLE mid (g int NOT NULL, k text PRIMARY KEY)")
            conn.execute("INSERT INTO mid SELECT g, md5(g::text) FROM generate_series(1, 40000) g")
            conn.execute("DELETE FROM mid WHERE g % 4 = 0")
            conn.execute("VACUUM ANALYZE mid")
            before = self.size(conn, "public.mid_pkey")
            density = maintenance._density(conn, "public.mid_pkey")
            self.assertGreater(density, 50.0)
            self.assertLess(density, maintenance.REINDEX_MAX_DENSITY)
            job = maintenance.reindex(conn, run="t", min_mb="0", max_load="1000",
                                      skip="public.ks")
            self.assertEqual([s.key for s in job.slices], ["public.mid_pkey"])
        out = chunked.run(self.dsn, job, workers=1, log=QUIET)
        self.assertEqual((out["state"], out["done"]), ("done", 1))
        with chunked._connect(self.dsn, autocommit=True) as conn:
            self.assertLess(self.size(conn, "public.mid_pkey") * 10, before * 7)
            self.assertEqual(conn.execute("SELECT count(*) FROM mid").fetchone()[0], 30000)
            self.assertEqual(maintenance.reindex(conn, run="t2", min_mb="0", max_load="1000",
                                                 skip="public.ks").slices, [])

    def test_the_trains_tables_are_never_rebuilt(self):
        # a churned key on search.chunks (a table the data-protection trains swap): left
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA search")
            conn.execute("CREATE TABLE search.chunks AS SELECT * FROM ks")
            conn.execute("ALTER TABLE search.chunks ADD PRIMARY KEY (digest, key)")
            for round_ in range(8):
                conn.execute("INSERT INTO search.chunks SELECT md5('c' || %s || g), md5(g::text)"
                             " FROM generate_series(1, 5000) g", (str(round_),))
                conn.execute("DELETE FROM search.chunks WHERE digest NOT IN (SELECT md5('c' || "
                             "%s || g) FROM generate_series(1, 5000) g)", (str(round_),))
            conn.execute("ANALYZE search.chunks")
            job = maintenance.reindex(conn, run="t", min_mb="0", max_load="1000")
            self.assertEqual([s.key for s in job.slices], ["public.ks_pkey"])
            with self.assertRaises(ValueError):             # named: refused, not run
                maintenance.reindex(conn, indexes="search.chunks_pkey")
        skip = maintenance.default_skip()
        for table in ("biz.emails", "biz.attachments", "biz.meeting_transcripts",
                      "biz.comm_text", "ontology.text_fields", "ontology.text_chunks",
                      "ontology.chunk_words", "search.chunks"):
            self.assertTrue(maintenance._skipped(table, skip), table)
        self.assertFalse(maintenance._skipped("ontology.reader_key_sets", skip))
        self.assertEqual(maintenance._quoted('a.b"c'), '"a"."b""c"')

    def test_skips_names_and_bad_input(self):
        with chunked._connect(self.dsn, autocommit=True) as conn:
            self.assertEqual(maintenance.reindex(conn, min_mb="0", skip="public.ks").slices, [])
            self.assertEqual(maintenance.reindex(conn, min_mb="0", skip="public.k*").slices, [])
            named = maintenance.reindex(conn, indexes="public.calm_pkey")
            self.assertEqual([s.key for s in named.slices], ["public.calm_pkey"])
            for bad in ({"indexes": "public.no_such_index"},            # gone: said
                        {"indexes": "public.ks_pkey", "skip": "public.ks"},
                        {"skip": "public.ks; DROP TABLE ks"}, {"skip": "ks"},
                        {"indexes": "public.ks_pkey; DROP TABLE ks"}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    maintenance.reindex(conn, **bad)

    def test_a_dense_or_gone_index_is_left(self):
        with chunked._connect(self.dsn, autocommit=True) as conn:
            orig = maintenance._density
            maintenance._density = lambda _c, _i: 88.0
            try:
                got = maintenance._reindex_one(conn, "public.ks_pkey", 50.0, 10, 1000.0, 0)
            finally:
                maintenance._density = orig
            self.assertEqual(got["skipped"], "dense")
            self.assertEqual(maintenance._reindex_one(conn, "public.gone_idx", 50.0, 10,
                                                      1000.0, 0), {"skipped": "index_gone"})

    def test_high_load_waits_then_fails_closed(self):
        slept = []
        with chunked._connect(self.dsn, autocommit=True) as conn:
            loads = iter([15.0, 14.0, 9.0, 9.0])
            got = maintenance._reindex_one(conn, "public.ks_pkey", 101.0, 30, 12.0, 600,
                                           load=lambda: next(loads), sleep=slept.append)
            self.assertIn("bytes_after", got)
            self.assertEqual(len(slept), 2)
            with self.assertRaises(RuntimeError) as err:
                maintenance._reindex_one(conn, "public.calm_pkey", 101.0, 30, 12.0, 120,
                                         load=lambda: 20.0, sleep=slept.append)
            self.assertIn("reindex_load_high", str(err.exception))

    def test_an_older_snapshot_is_waited_for_then_named_when_it_stays(self):
        # 12-06/09/10: a pg_dump's or the views refresh's snapshot (20-25 min) made REINDEX
        # CONCURRENTLY time out and fail the whole upkeep; it now starts once none is older
        # than half its lock wait, or stops resumable naming the session
        slept = []
        with chunked._connect(self.dsn, autocommit=True) as conn, \
                chunked._connect(self.dsn, autocommit=False) as other:
            other.execute("SET application_name = 'views-stream'")
            # an open cursor holds its snapshot, as the views refresh's stream does
            other.execute("DECLARE stream NO SCROLL CURSOR FOR SELECT n FROM calm")
            other.execute("FETCH FORWARD 10 FROM stream").fetchall()
            conn.execute("SELECT pg_sleep(1.2)")
            with self.assertRaises(chunked.DeferResumable) as err:
                maintenance._reindex_one(conn, "public.ks_pkey", 101.0, 2, 1000.0, 120,
                                         sleep=slept.append)
            self.assertIn("reindex_old_snapshot: views-stream", str(err.exception))
            self.assertEqual(len(slept), 2)                         # waited, then stopped

            def end_it(_s):
                slept.append(_s)
                other.rollback()                                    # the stream ends
            got = maintenance._reindex_one(conn, "public.ks_pkey", 101.0, 2, 1000.0, 120,
                                           sleep=end_it)
            self.assertIn("bytes_after", got)
            self.assertFalse(conn.execute(
                "SELECT count(*) FROM pg_index WHERE NOT indisvalid").fetchone()[0])

    def test_a_stopped_rebuild_leaves_no_invalid_copy(self):
        import psycopg
        # an open writer of the table: CONCURRENTLY makes its copy's catalog entry, then
        # waits for the writer and hits the lock timeout
        held = psycopg.connect(self.dsn)
        self.addCleanup(held.close)
        held.execute("LOCK TABLE ks IN ROW EXCLUSIVE MODE")
        with chunked._connect(self.dsn, autocommit=True) as conn:
            # the writer blocks the drop too: no wait left, the slice stops resumable (exit
            # 3, not a real success for the timer alarm) naming the copy it leaves
            with self.assertRaises(chunked.DeferResumable) as err:
                maintenance._reindex_one(conn, "public.ks_pkey", 101.0, 1, 1000.0, 0)
            self.assertIn("reindex_lock_busy: public.ks_pkey", str(err.exception))
            self.assertIn("public.ks_pkey_ccnew", str(err.exception))
            self.assertEqual(maintenance._leftovers(conn, "public.ks_pkey"),
                             ["public.ks_pkey_ccnew"])
            held.rollback()                               # the old transaction ends
            got = maintenance._reindex_one(conn, "public.ks_pkey", 101.0, 30, 1000.0, 0)
            self.assertIn("bytes_after", got)             # the next run drops it first
            self.assertEqual(conn.execute("SELECT count(*) FROM pg_index WHERE NOT "
                                          "indisvalid").fetchone()[0], 0)

    def test_a_lock_wait_that_runs_out_waits_again_and_completes(self):
        import psycopg
        # a writer opened after the snapshot check: the rebuild's lock wait runs out, its
        # invalid copy is dropped once the writer ends, and the same slice completes
        held = psycopg.connect(self.dsn)
        self.addCleanup(held.close)
        held.execute("LOCK TABLE ks IN ROW EXCLUSIVE MODE")
        slept = []

        def writer_ends(_s):
            slept.append(_s)
            held.rollback()
        with chunked._connect(self.dsn, autocommit=True) as conn:
            got = maintenance._reindex_one(conn, "public.ks_pkey", 101.0, 1, 1000.0, 600,
                                           sleep=writer_ends)
            self.assertIn("bytes_after", got)
            self.assertGreaterEqual(len(slept), 1)
            self.assertEqual(maintenance._leftovers(conn, "public.ks_pkey"), [])
            self.assertEqual(conn.execute("SELECT count(*) FROM pg_index WHERE NOT "
                                          "indisvalid").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
