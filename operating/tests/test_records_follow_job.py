"""The records follower as its own job (``generic_records.follow_run``,
``plx-generic-records.service``), never inside the business views' refresh.

12-06..12-11 live: ``records``/``record_links`` followed at the end of every views refresh
under the refresh's lock; five days of changes took hours there and 42 views fell behind.
Evidence label: ``isolated-fixture``."""
from __future__ import annotations

import datetime as dt
import unittest
from unittest import mock

import psycopg

from operating.pg import business_views as bv
from operating.pg import generic_records as gr
from operating.pg import view_state as vs
from operating.pg.migrate import MIGRATIONS_DIR
from operating.tests import test_generic_views as tgv

DAY = dt.date(2026, 11, 21)


class _Beat:
    def __init__(self):
        self.calls: list[str] = []

    def ready(self):
        self.calls.append("ready")

    def start(self):
        self.calls.append("start")
        return self

    def step(self, phase, views):
        self.calls.append(f"step {phase}")

    def stop(self):
        self.calls.append("stop")


class RecordsFollowJob(tgv.Fixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            if not vs.ready(c, bv.SCHEMA):
                c.execute((MIGRATIONS_DIR / "0060_view_state.sql").read_text())

    def _state(self):
        with psycopg.connect(self.dsn) as c:
            return vs._rows(c, bv.SCHEMA).get("records")

    def _count(self):
        with psycopg.connect(self.dsn) as c:
            return c.execute("SELECT count(*), max(xmin::text::bigint) FROM biz.records"
                             ).fetchone()

    def test_catalog_days_follow_local_midnight_in_winter_and_summer(self):
        for month, hour in ((1, 5), (7, 4)):
            midnight = dt.datetime(2026, month, 12, hour, tzinfo=dt.timezone.utc)
            before = midnight - dt.timedelta(seconds=1)
            self.assertEqual(gr._catalog_day(before.isoformat()), dt.date(2026, month, 11))
            self.assertEqual(gr._catalog_day(midnight.isoformat()), dt.date(2026, month, 12))
        for stamp in (None, "", "bad", "2026-11-21", "2026-11-21T09:00:00"):
            self.assertIsNone(gr._catalog_day(stamp))

    def test_sweep_proof_commits_with_records_and_tracks_the_catalog(self):
        evening = "2026-11-22T01:15:00+00:00"  # Nov 21 in New York

        def stamp(value):
            with psycopg.connect(self.dsn) as c:
                c.execute("UPDATE biz.state SET built_at=%s WHERE view='record_types'", (value,))

        def proof():
            with psycopg.connect(self.dsn) as c:
                return c.execute("SELECT notes->>'swept_catalog' FROM biz.state "
                                 "WHERE view='records'").fetchone()[0]

        def catalog(*args):
            stamp(evening)
            return 1

        stamp("2026-11-20T14:00:00+00:00")
        with psycopg.connect(self.dsn) as c:
            c.execute("UPDATE biz.state SET notes=notes-'swept_catalog' WHERE view='records'")
        with mock.patch.object(gr.gv, "build_catalog", side_effect=catalog) as build, \
                mock.patch.object(gr, "_dead_links", wraps=gr._dead_links) as check:
            # Roll back after _state has written, while the catalog stays committed.
            with mock.patch.object(gr.gv, "mark_tables", side_effect=RuntimeError("rollback")):
                with self.assertRaisesRegex(RuntimeError, "rollback"):
                    gr.follow(self.dsn, DAY)
            self.assertIsNone(proof())
            gr.follow(self.dsn, DAY)
            self.assertEqual(proof(), evening)
            gr.follow(self.dsn, DAY)
            build.assert_called_once()
            later = "2026-11-22T02:30:00+00:00"
            stamp(later)
            gr.refresh(self.dsn, sweep=False, rebuild=False)
            self.assertEqual(proof(), evening)
            gr.follow(self.dsn, DAY)
            self.assertEqual(proof(), later)
            self.assertEqual([call.kwargs["sweep"] for call in check.call_args_list],
                             [True, True, False, False, True])

    def test_a_run_follows_under_its_own_lock_and_records_its_state(self):
        beat = _Beat()
        out = gr.follow_run(self.dsn, DAY, heartbeat=beat)
        self.assertIn("links_read", out["records"], out)
        self.assertEqual(beat.calls[0], "start")
        self.assertIn("step records", beat.calls)
        row = self._state()
        self.assertIsNotNone(row)
        self.assertIsNotNone(row["last_ok_at"])
        self.assertIsNone(row["failing_since"])
        with psycopg.connect(self.dsn, autocommit=True) as c:   # the lock is released
            self.assertTrue(c.execute("SELECT pg_try_advisory_lock(%s)",
                                      (gr.FOLLOW_LOCK,)).fetchone()[0])
            c.execute("SELECT pg_advisory_unlock(%s)", (gr.FOLLOW_LOCK,))

    def test_a_second_writer_is_refused_and_writes_nothing(self):
        before = self._count()
        with psycopg.connect(self.dsn, autocommit=True) as other:
            other.execute("SELECT pg_advisory_lock(%s)", (gr.FOLLOW_LOCK,))
            beat = _Beat()
            with mock.patch.object(gr, "follow", side_effect=AssertionError("ran")):
                out = gr.follow_run(self.dsn, DAY, heartbeat=beat)
                # a hand-run refresh or build waits for the job the same way
                self.assertIn("skipped", gr._locked(self.dsn, lambda: gr.refresh(self.dsn)))
            self.assertIn("skipped", out)
            self.assertEqual(beat.calls, ["ready"])   # systemd told, no watchdog thread
            other.execute("SELECT pg_advisory_unlock(%s)", (gr.FOLLOW_LOCK,))
        self.assertEqual(self._count(), before)

    def test_a_failure_is_recorded_under_records_and_raised(self):
        with mock.patch.object(gr, "follow", side_effect=RuntimeError("records: 1.0 GB free")):
            with self.assertRaises(RuntimeError):
                gr.follow_run(self.dsn, DAY, heartbeat=_Beat())
        row = self._state()
        self.assertIsNotNone(row["failing_since"])
        self.assertIn("1.0 GB free", row["reason"])
        gr.follow_run(self.dsn, DAY, heartbeat=_Beat())   # the next good run clears it
        self.assertIsNone(self._state()["failing_since"])

    def test_the_job_never_rewrites_the_tables_whole_and_says_its_wal(self):
        """12-11: the box's WAL is shipped off AWS by the byte (~152 GB/day while records
        caught up). Past ``REBUILD_SHARE`` a hand-run refresh builds beside and swaps (every
        row of both tables written again); the job applies in place all the same, and says
        the share and the box's WAL during the run."""
        with mock.patch.object(gr, "REBUILD_SHARE", 0.0), \
                mock.patch.object(gr, "build", side_effect=AssertionError("rebuilt whole")):
            out = gr.follow_run(self.dsn, DAY, heartbeat=_Beat())
        self.assertIn("in_place_over", out["records"], out)
        self.assertNotIn("rebuilt", out["records"])
        self.assertIsInstance(out["box_wal_gb_during_run"], float)
        self.assertGreaterEqual(out["box_wal_gb_during_run"], 0.0)

    def test_the_views_refresh_never_runs_the_records_follower(self):
        with mock.patch.object(gr, "follow", side_effect=AssertionError("views ran records")), \
                mock.patch.object(gr, "refresh", side_effect=AssertionError("views ran records")):
            out = bv.refresh(self.dsn, as_of=DAY)
        self.assertNotIn("generic", out)
        self.assertNotIn("records", (out.get("failed") or {}))


if __name__ == "__main__":
    unittest.main()
