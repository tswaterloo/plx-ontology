"""The refresh's per-view isolation and freshness (master plan P2 + P6, contract C6):
a view that fails never stops the others, is recorded with its reason and class in
``biz.view_state``, is held after two identical failures until its backoff ends or its code
changes, and the run still ends normally; the watchdog stops a step past its deadline."""
from __future__ import annotations

import dataclasses
import datetime as dt
import os
import unittest
from unittest import mock

from operating.pg import business_views as bv
from operating.pg import view_state as vs
from operating.tests import test_business_views as tbv

_ONE_PROCESS = mock.patch.dict(os.environ, {"PLX_BIZ_MIN_FREE_GB": "0",
                                            "PLX_BIZ_VIEW_WORKERS": "1"})


def setUpModule():
    _ONE_PROCESS.start()


def tearDownModule():
    _ONE_PROCESS.stop()


class RefreshIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tbv.BusinessViews.setUpClass.__func__(cls)
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute((MIGRATIONS_DIR / "0060_view_state.sql").read_text())
            c.execute((MIGRATIONS_DIR / "0079_column_health_facts.sql").read_text())

    def state(self):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            return {r["view"]: r for r in vs.read(c, "biz")}

    def notes_day(self):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            return dict(c.execute("SELECT view, notes->>'as_of' FROM biz.state").fetchall())

    def test_a_planted_failing_view_never_stops_the_others_and_is_held_then_released(self):
        calls = []

        def boom(reader, as_of):
            calls.append(as_of)
            raise ValueError("planted failure in products (row 17)")
        original = bv.VIEWS["products"]
        broken = dataclasses.replace(original, build=boom)
        day1 = tbv.AS_OF + dt.timedelta(days=1)
        with mock.patch.dict(bv.VIEWS, {"products": broken}):
            out = bv.refresh(self.dsn, schema=tbv.SCHEMA, as_of=day1)
            # every other view was rebuilt for the new day; products kept its table; the run
            # ends normally (exit 0: not every view failed)
            days = self.notes_day()
            others = [n for n in bv.VIEWS if n != "products"]
            plain = [n for n in others if bv.VIEWS[n].fill is None]   # comms: in place
            self.assertEqual({n: days[n] for n in plain}, {n: day1.isoformat() for n in plain})
            self.assertEqual(days["products"], tbv.AS_OF.isoformat())
            self.assertEqual(set(out["failed"]), {"products"})
            self.assertFalse(out["all_failed"])
            got = out["failed"]["products"]
            self.assertEqual((got["class"], got["count"], got["until"]), ("code", 1, None))
            self.assertIn("planted failure", got["reason"])
            st = self.state()
            self.assertEqual((st["products"]["fail_class"], st["products"]["fail_count"]),
                             ("code", 1))
            self.assertIsNotNone(st["products"]["failing_since"])
            self.assertIsNone(st["products"]["last_ok_at"])
            for n in others:
                self.assertIsNotNone(st[n]["last_ok_at"], n)
                self.assertIsNone(st[n]["failing_since"], n)
                self.assertEqual(st[n]["behind_minutes"], 0.0, n)
            since = st["products"]["failing_since"]
            # the same failure again: held for 2 h; failing_since is set once
            out = bv.refresh(self.dsn, schema=tbv.SCHEMA, as_of=day1)
            got = out["failed"]["products"]
            self.assertEqual(got["count"], 2)
            self.assertAlmostEqual((got["until"] - dt.datetime.now(dt.timezone.utc))
                                   .total_seconds(), vs.HOLD.total_seconds(), delta=120)
            self.assertEqual(self.state()["products"]["failing_since"], since)
            # held: the third cycle does not try it, says so, and the alarm names it
            tried = len(calls)
            out = bv.refresh(self.dsn, schema=tbv.SCHEMA, as_of=day1)
            self.assertEqual(len(calls), tried)
            self.assertIn("products", out["quarantined"])
            self.assertNotIn("failed", out)
            alarms = {c["name"]: c for c in vs.alarm_checks(self.dsn)}
            self.assertEqual(alarms["view_behind:products"]["state"], "breach")
            self.assertIn("held", alarms["view_behind:products"]["detail"])
            self.assertEqual(alarms["view_behind:customers"]["state"], "ok")
            # the hold's time passed and the view has not built since: failing, not "held"
            # (12-10 live: records said held a day after its hold ended)
            import psycopg
            with psycopg.connect(self.dsn, autocommit=True) as c:
                c.execute("UPDATE biz.view_state SET quarantined_until = now() - interval "
                          "'1 minute' WHERE view = 'products'")
            got = {c["name"]: c for c in vs.alarm_checks(self.dsn)}["view_behind:products"]
            self.assertEqual(got["state"], "breach")
            self.assertIn("failing since", got["detail"])
            self.assertNotIn("held", got["detail"])
        # a new release (the fix bumps the view's declared version, so its print moves):
        # released at once and built
        fixed = dataclasses.replace(original, version=original.version + 1)
        with mock.patch.dict(bv.VIEWS, {"products": fixed}):
            out = bv.refresh(self.dsn, schema=tbv.SCHEMA, as_of=day1)
        self.assertNotIn("failed", out)
        self.assertIn("products", [g["view"] for g in out["built"]])
        st = self.state()["products"]
        self.assertEqual((st["fail_count"], st["quarantined_until"], st["failing_since"],
                          st["fail_class"]), (0, None, None, None))
        self.assertIsNotNone(st["last_ok_at"])
        self.assertEqual(self.notes_day()["products"], day1.isoformat())

    def test_a_refresh_that_stops_running_shows_its_views_falling_behind(self):
        """12-01 live: the refresh was skipped under load from 10:39 AM to 1:07 PM ET and no
        alarm said so: a view's inputs' newest change was written only by a refresh, so a
        refresh that does not run left every view looking current. The alarm reads the
        change feed itself: a change 2 h after the views were last current breaches each
        view reading its type, and only those."""
        import psycopg
        from operating.pg import change_feed
        bv.refresh(self.dsn, schema=tbv.SCHEMA, as_of=tbv.AS_OF + dt.timedelta(days=7))
        before = {c["name"]: c["state"] for c in vs.alarm_checks(self.dsn)}
        current = [n for n in bv.VIEWS if before.get(f"view_behind:{n}") == "ok"]
        self.assertIn("batches", current)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(change_feed.DDL)
            try:
                c.execute("INSERT INTO ontology.change_cycles (name, source, applied_at) "
                          "VALUES ('t', 'delta', now() + interval '2 hours')")
                c.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, object_type, "
                          "kind) SELECT max(cycle_id), 'Batch:x:1', 'Batch', 'c' FROM "
                          "ontology.change_cycles")
                after = {c["name"]: c for c in vs.alarm_checks(self.dsn)}
            finally:
                c.execute("DROP TABLE IF EXISTS ontology.change_feed, ontology.change_cycles, "
                          "ontology.change_cursors")
        for name in current:
            got = after[f"view_behind:{name}"]
            if "Batch" in bv.VIEWS[name].reads:
                self.assertEqual(got["state"], "breach", name)
                self.assertIn("min behind its inputs", got["detail"])
            else:
                self.assertEqual(got["state"], "ok", name)

    def test_every_view_failing_is_the_one_run_that_exits_1(self):
        def boom(reader, as_of):
            raise ValueError("all down")
        day3 = tbv.AS_OF + dt.timedelta(days=3)
        plain = {n: dataclasses.replace(v, build=boom) for n, v in bv.VIEWS.items()
                 if v.fill is None}
        with mock.patch.dict(bv.VIEWS, plain), \
                mock.patch("operating.pg.business_comms.refresh_changed",
                           side_effect=ValueError("all down")), \
                mock.patch("operating.pg.business_views_parallel._each",
                           side_effect=lambda dsn, names, *a: ([], {n: "ValueError: all down"
                                                                    for n in names})):
            out = bv.refresh(self.dsn, schema=tbv.SCHEMA, as_of=day3)
        self.assertTrue(out["all_failed"], out.get("failed"))
        with mock.patch.object(bv, "refresh", return_value=out), \
                mock.patch.object(bv, "_heartbeat") as hb:
            self.assertEqual(bv.main(["refresh", "--dsn", self.dsn]), 1)
            hb.return_value.stop.assert_called_once()
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:   # leave the others clean
            for n in bv.VIEWS:
                vs.release(c, "biz", n)

    def test_a_disk_failure_waits_for_the_budget_not_the_clock(self):
        import psycopg
        text = "Refused: disk budget refused stock: needs 3.0 GB, 1.0 GB available"
        with psycopg.connect(self.dsn, autocommit=True) as c:
            vs.failed(c, "biz", "stock", text, version="v1")
            got = vs.failed(c, "biz", "stock", text, version="v1")
            self.assertEqual(got["class"], "disk")
            go, held = vs.runnable(c, "biz", ["stock", "customers"], {"stock": "v1"},
                                   available_gb=lambda: 0.0)
            self.assertEqual(go, ["customers"])
            self.assertIn("GB needed", held["stock"])
            go, held = vs.runnable(c, "biz", ["stock"], {"stock": "v1"},
                                   available_gb=lambda: 10_000.0)
            self.assertEqual((go, held), (["stock"], {}))
            vs.release(c, "biz", "stock")
            # a lock failure is never held
            for _ in range(3):
                got = vs.failed(c, "biz", "customers",
                                "LockNotAvailable: could not obtain lock on relation")
            self.assertEqual((got["class"], got["until"]), ("lock", None))
            vs.ok(c, "biz", ["customers", "stock"], watermark=None,
                  at=dt.datetime.now(dt.timezone.utc))

    def test_bookkeeping_statements_per_view_are_constant(self):
        import psycopg
        names = list(bv.VIEWS)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            per = []
            for n in (1, 10, len(names)):
                seen = []
                real = c.execute
                with mock.patch.object(c, "execute",
                                       side_effect=lambda q, *a, **k: seen.append(q) or
                                       real(q, *a, **k)):
                    vs.ok(c, "biz", names[:n], watermark=1,
                          at=dt.datetime.now(dt.timezone.utc))
                per.append((len(seen) - 1) / n)   # one insert of the missing rows per call
            self.assertEqual(len(set(per)), 1, per)

    def test_column_health_measures_each_view_in_one_statement_and_hides_marked_values(self):
        import psycopg
        import time
        from operating.pg import column_health as ch
        names = [n for n, v in bv.VIEWS.items() if v.fill is None]
        with psycopg.connect(self.dsn, autocommit=True) as c:
            got = ch.measure(c, "biz", names, [])
            self.assertTrue(all(got[n] > 0 for n in names), got)
            rows = ch.read(c, "biz")
            # the unit, link and zero readings (C4, C6, C5) and the copies counts (a row named
            # "(copies) <property>", from biz.state) are rows beside the columns
            by = {(r["view"], r["column"]): r for r in rows
                  if r["kind"] not in ("unit", "link", "zero", "copies")
                  and not r["column"].startswith("(copies) ")}
            # every column of every view, NULLs counted (fill a share)
            for n in names:
                cols = {r[0] for r in c.execute(
                    "SELECT column_name FROM information_schema.columns WHERE "
                    "table_schema = 'biz' AND table_name = %s", (n,))}
                self.assertEqual({k[1] for k in by if k[0] == n}, cols, n)
            self.assertTrue(all(r["fill"] is None or 0 <= r["fill"] <= 1 for r in rows))
            self.assertTrue(all(len(r["top_values"] or []) <= ch.TOP for r in rows))
            # a column some row carries a marking for keeps no values
            marked = {(n, k) for n in names for k in ch._marked(c, "biz", n, True)}
            self.assertTrue(marked, "the fixture marks a column (a price)")
            for key in marked:
                if key in by:
                    self.assertIsNone(by[key]["top_values"], key)
            # range facts (G8): a date or number column no marking hides has its smallest and
            # largest value and the commonest value's share (the exact SQL answer), a column a
            # marking hides has no min or max, a text column none
            checked = 0
            for (v, col), r in by.items():
                if v not in names:
                    continue
                kind = ch.kind_of(next(t for cn, t in ch._columns(c, "biz", v) if cn == col))
                if kind in ("date", "number") and (v, col) not in marked and r["fill"]:
                    lo, hi = c.execute(f'SELECT min("{col}")::text, max("{col}")::text FROM '
                                       f"biz.{v}").fetchone()
                    share = c.execute(
                        f'SELECT max(n)::float8 / sum(n) FROM (SELECT count(*) n FROM biz.{v} '
                        f'WHERE "{col}" IS NOT NULL GROUP BY "{col}") g').fetchone()[0]
                    self.assertEqual((r["kind"], r["min_value"], r["max_value"]),
                                     (kind, lo, hi), (v, col))
                    self.assertAlmostEqual(r["top_share"], share, places=9, msg=(v, col))
                    checked += 1
                elif kind == "text":
                    self.assertIsNone(r["min_value"], (v, col))
                if (v, col) in marked:
                    self.assertIsNone(r["min_value"], (v, col))
            self.assertTrue(checked, "no date or number column was checked")
            # a comms view: sampled, never values
            comms = [n for n, v in bv.VIEWS.items() if v.fill is not None][:1]
            ch.measure(c, "biz", comms, comms)
            self.assertTrue(all(r["top_values"] is None for r in ch.read(c, "biz", comms[0])))
            # one statement per view whatever the view count (1/10/all)
            seen = []
            real = c.execute

            def counting(sql, *a, **k):
                seen.append(sql)
                return real(sql, *a, **k)
            for n_views in (1, 10, len(names)):
                seen.clear()
                with mock.patch.object(c, "execute", side_effect=counting):
                    t0 = time.monotonic()
                    ch.measure(c, "biz", names[:n_views], [])
                    took = time.monotonic() - t0
                measuring = [q for q in seen if q.startswith("WITH s AS MATERIALIZED")]
                self.assertEqual(len(measuring), n_views)
                self.assertLess(took, 60)


class Units(unittest.TestCase):
    def test_classes_come_from_the_type_and_sqlstate(self):
        for text, want in (
                ("Refused: disk budget refused x: needs 3 GB", "disk"),
                ("RuntimeError: disk below the 40 GB floor, build stopped", "disk"),
                ("LockNotAvailable: could not obtain lock", "lock"),
                ("DeadlockDetected: deadlock detected", "lock"),
                ("OutOfMemory: out of memory", "memory"),
                ("MemoryError: ", "memory"),
                ("BrokenProcessPool: a child process terminated abruptly", "memory"),
                ("InvalidDatetimeFormat: invalid input syntax for type date", "data"),
                ("UniqueViolation: duplicate key value", "data"),
                ("KeyError: 'name'", "code"),
                ("QueryCanceled: canceling statement due to statement timeout", "code"),
                ("something without a type", "code")):
            self.assertEqual(vs.classify(*vs.split(text))[0], want, text)
        a = vs.classify(*vs.split("ValueError: bad row 17 of 200"))[1]
        b = vs.classify(*vs.split("ValueError: bad row 18 of 201"))[1]
        self.assertEqual(a, b)

    def test_heartbeat_beats_only_when_the_run_moved(self):
        sent, beats = [], []
        clock = [1]
        with mock.patch.object(vs, "notify", side_effect=lambda m, e=None: sent.append(m)
                               or True):
            hb = vs.Heartbeat(lambda: clock[0], lambda views, phase: beats.append(phase),
                              environ={"NOTIFY_SOCKET": "/run/x"}, every=3600)
            hb.start()
            hb.step("build stock", ["stock"])
            self.assertTrue(hb.tick())        # a step started: moved
            self.assertFalse(hb.tick())       # nothing since: no ping (systemd stops it)
            clock[0] = 2                      # a statement of the run started or ended
            self.assertTrue(hb.tick())
            hb.stop()
        self.assertEqual(sent, ["READY=1", "WATCHDOG=1", "WATCHDOG=1", "STOPPING=1"])
        self.assertEqual(beats, ["build stock", "build stock"])
        self.assertFalse(vs.notify("READY=1", {}))
        self.assertFalse(vs.notify("WATCHDOG=1", {"NOTIFY_SOCKET": "/nonexistent/plx-notify.sock"}))

    def test_notify_sends_direct_via_libsystemd_without_subprocess(self):
        import errno
        import os
        import socket
        import subprocess
        import tempfile

        # 1. Missing NOTIFY_SOCKET -> False without invoking libsystemd
        self.assertFalse(vs.notify("READY=1", {}))

        # 2. Real filesystem & abstract AF_UNIX SOCK_DGRAM via libsystemd.so.0 (zero fork)
        if vs._load_sd_notify() is not None:
            with tempfile.TemporaryDirectory() as tmp:
                sock_path = os.path.join(tmp, "notify.sock")
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as srv:
                    srv.bind(sock_path)
                    srv.settimeout(2.0)
                    with mock.patch.object(subprocess, "run", side_effect=AssertionError("must not fork")):
                        self.assertTrue(vs.notify("READY=1", {"NOTIFY_SOCKET": sock_path}))
                        self.assertEqual(srv.recv(1024), b"READY=1")
                        self.assertTrue(vs.notify("WATCHDOG=1", {"NOTIFY_SOCKET": sock_path}))
                        self.assertEqual(srv.recv(1024), b"WATCHDOG=1")

            abstract_name = f"plx-test-notify-{os.getpid()}"
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as srv:
                srv.bind("\0" + abstract_name)
                srv.settimeout(2.0)
                with mock.patch.object(subprocess, "run", side_effect=AssertionError("must not fork")):
                    self.assertTrue(vs.notify("STOPPING=1", {"NOTIFY_SOCKET": f"@{abstract_name}"}))
                    self.assertEqual(srv.recv(1024), b"STOPPING=1")

        # 3. Mocked libsystemd return codes: rc > 0 -> True, rc == 0 -> False, rc < 0 -> False
        seen = []
        with mock.patch.object(vs, "_load_sd_notify", return_value=lambda u, m: seen.append((u, m)) or 1):
            self.assertTrue(vs.notify("WATCHDOG=1", {"NOTIFY_SOCKET": "/run/x"}))
        self.assertEqual(seen, [(0, b"WATCHDOG=1")])

        with mock.patch.object(vs, "_load_sd_notify", return_value=lambda u, m: 0):
            self.assertFalse(vs.notify("WATCHDOG=1", {"NOTIFY_SOCKET": "/run/x"}))

        with mock.patch.object(vs, "_load_sd_notify", return_value=lambda u, m: -errno.ECONNREFUSED):
            self.assertFalse(vs.notify("WATCHDOG=1", {"NOTIFY_SOCKET": "/run/x"}))

        # 4. Missing libsystemd.so.0 falls back cleanly to False (never raises)
        with mock.patch.object(vs, "_load_sd_notify", return_value=None):
            self.assertFalse(vs.notify("WATCHDOG=1", {"NOTIFY_SOCKET": "/run/x"}))


if __name__ == "__main__":
    unittest.main()


class WatchdogProgress(unittest.TestCase):
    """``view_state.RunProgress`` on a real server and real processes: work that computes moves
    the run (the watchdog must not stop a long INSERT mid-way: its rollback was shipped WAL for
    nothing, 12-05; nor a view worker computing in Python between statements: nine runs in a
    row lost their views in progress, 12-09/10); a statement waiting on a lock or a sleep, a
    worker blocked, or nothing, does not (a stuck run is still stopped)."""

    def test_a_working_statement_moves_the_run_a_waiting_one_does_not(self):
        import threading
        import time
        from operating.tests import pg_testdb
        name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        import psycopg
        app = f"plx-bv-watchdog-{os.getpid()}"
        with psycopg.connect(dsn, autocommit=True) as probe, \
                psycopg.connect(dsn, autocommit=True, application_name=app) as run, \
                psycopg.connect(dsn, autocommit=True) as other:
            other.execute("CREATE TABLE t (a int)")
            moved = vs.RunProgress(lambda sql, params: probe.execute(sql, params).fetchone(),
                                   app)

            def sql_side():   # the statements and their server processes' CPU
                return moved()[:2]

            def two_reads():
                a = sql_side()
                time.sleep(1.2)
                return a, sql_side()

            run.execute("SELECT 1")
            a, b = two_reads()
            self.assertEqual(a, b)                 # idle: nothing moves

            work = threading.Thread(target=lambda: run.execute(
                "SELECT count(*) FROM generate_series(1, 80000000)"))
            work.start()
            time.sleep(0.5)
            a, b = two_reads()
            work.join()
            self.assertNotEqual(a, b)              # one statement, computing: it moves

            hung = threading.Thread(target=lambda: run.execute("SELECT pg_sleep(4)"))
            hung.start()
            time.sleep(0.5)
            a, b = two_reads()
            hung.join()
            self.assertEqual(a, b)                 # active but using no CPU: not moving

            with other.transaction():
                other.execute("LOCK TABLE t IN ACCESS EXCLUSIVE MODE")
                blocked = threading.Thread(target=lambda: run.execute("SELECT count(*) FROM t"))
                blocked.start()
                time.sleep(0.5)
                a, b = two_reads()
            blocked.join()
            self.assertEqual(a, b)                 # waiting on a lock: not moving, stopped

    def test_a_worker_process_computing_moves_the_run_a_blocked_one_does_not(self):
        import subprocess
        import sys
        import time
        # the run's process, and below it a worker that waits for a line then computes; the
        # run's own other thread burns CPU all along and must not count (only main threads:
        # a worker's parent watch and pool reaper poll forever)
        worker_code = "import sys\nsys.stdin.readline()\nwhile True:\n    pass\n"
        code = ("import subprocess, sys, threading\n"
                "def burn():\n"
                "    while True:\n"
                "        pass\n"
                "threading.Thread(target=burn, daemon=True).start()\n"
                f"w = subprocess.Popen([sys.executable, '-c', {worker_code!r}], "
                "stdin=subprocess.PIPE)\n"
                "print(w.pid, flush=True)\n"
                "sys.stdin.readline(); w.stdin.write(b'go\\n'); w.stdin.flush()\n"
                "sys.stdin.readline(); w.kill()\n")
        run = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
        self.addCleanup(run.stdin.close)
        self.addCleanup(run.stdout.close)
        self.addCleanup(run.kill)
        worker = int(run.stdout.readline())

        def end_worker():
            try:
                os.kill(worker, 9)
            except ProcessLookupError:
                pass
        self.addCleanup(end_worker)
        moved = vs.RunProgress(lambda sql, params: ("epoch", [], True), "none",
                               pid=run.pid, main_tid=run.pid)
        self.assertIn(worker, dict(moved()[2]))
        a = moved()
        time.sleep(1.2)
        self.assertEqual(a, moved())               # worker blocked, main asleep: no move
        run.stdin.write("go\n")
        run.stdin.flush()
        time.sleep(0.3)
        a = moved()
        time.sleep(1.2)
        self.assertNotEqual(a, moved())            # the worker computes: it moves
        run.stdin.write("end\n")
        run.stdin.flush()
        run.wait(10)
