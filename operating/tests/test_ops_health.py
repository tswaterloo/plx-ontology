"""Operator freshness targets over a made-up state dir: each stall is a breach, the check
command exits non-zero on one, and the API's public health carries them."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stdout

from operating import ops_health

NOW = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)


def _db(path: Path, ddl: str, rows: list[tuple], insert: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(ddl)
    conn.executemany(insert, rows)
    conn.commit()
    conn.close()


def make_state(root: Path, *, delta_built="2030-01-02T11:55:00Z", running=None,
               capture="2030-01-02T11:00:00Z", stale_since=None, proactive="2030-01-02T11:00:00Z",
               watcher="2030-01-02T11:30:00Z", claims=(100, 5)) -> Path:
    delta = root / "projection" / "delta"
    delta.mkdir(parents=True)
    (delta / "CURRENT.json").write_text(json.dumps({"built_at": delta_built, "layers": []}))
    if running:
        (delta / f"work-{running}").mkdir()
    _db(root / "host" / "host.sqlite", "CREATE TABLE source_state (source TEXT, captured_at "
        "TEXT, stale_since TEXT, configured INTEGER)",
        [("mail", capture, stale_since, 1), ("unused", None, None, 0)],
        "INSERT INTO source_state VALUES (?, ?, ?, ?)")
    _db(root / "projection" / "ontology.sqlite.gap-inbox.sqlite",
        "CREATE TABLE runs (run_id INTEGER PRIMARY KEY, run_at TEXT)", [(1, proactive)],
        "INSERT INTO runs VALUES (?, ?)")
    _db(root / "ai-watcher" / "watcher.sqlite",
        "CREATE TABLE runs (run_id INTEGER PRIMARY KEY, run_at TEXT)", [(1, watcher)],
        "INSERT INTO runs VALUES (?, ?)")
    (root / "truth-check").mkdir()
    (root / "truth-check" / "status.json").write_text(json.dumps(
        {"claims": claims[0], "contradicted": claims[1], "generated_at": "2030-01-02T10:00Z"}))
    return root


def states(report: dict) -> dict[str, str]:
    return {c["name"]: c["state"] for c in report["checks"]}


class OpsHealthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_fresh_state_has_no_breach(self) -> None:
        # fresh: mail captured 15 min ago (its own bound is 30 min)
        report = ops_health.collect(make_state(self.root, capture="2030-01-02T11:45:00Z"),
                                    now=NOW, environ={}, api_p95_ms=800)
        self.assertEqual(report["breaches"], [], report)
        self.assertEqual(states(report)["pg_follow"], "unknown")  # no DSN: not a breach
        self.assertNotIn("capture:unused", states(report))

    def test_every_stall_is_a_breach(self) -> None:
        state = make_state(self.root, delta_built="2030-01-02T11:00:00Z",
                           running="20300102T111500000000", capture="2030-01-02T03:00:00Z",
                           proactive="2030-01-01T12:00:00Z", watcher="2030-01-02T08:00:00Z",
                           claims=(100, 60))
        report = ops_health.collect(state, now=NOW, environ={}, api_p95_ms=9000)
        self.assertEqual(set(report["breaches"]), {
            "delta_last_cycle", "delta_cycle_runtime", "capture:mail", "proactive_last_pass",
            "truth_contradicted_share", "ai_watcher_last_run", "api_page_p95"})
        runtime = next(c for c in report["checks"] if c["name"] == "delta_cycle_runtime")
        self.assertEqual(runtime["value"], 45.0)

    def test_alerts_age_is_read_from_the_engine_the_app_shows(self) -> None:
        """With the SQL alerts on, the old engine's inbox is no longer written: its age is
        not the alerts' age (it put 'Alerts show the last check's findings' on every page
        while the SQL alerts ran every 15 min). The SQL runner's newest finished rule is."""
        from datetime import timedelta
        from unittest import mock
        state = make_state(self.root, proactive="2030-01-01T12:00:00Z")   # a day old
        ran = [NOW - timedelta(minutes=14)]

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                assert "alert_runs" in sql and params == ("model_alert",), (sql, params)
                return mock.Mock(fetchone=lambda: (ran[0],))

        sql_on = {"PLX_ALERTS_SQL": "1"}
        with mock.patch("psycopg.connect", lambda *a, **k: Conn()):
            fresh = ops_health.collect(state, now=NOW, environ=sql_on, pg_dsn="postgresql:///x")
            ran[0] = NOW - timedelta(hours=5)
            stale = ops_health.collect(state, now=NOW, environ=sql_on, pg_dsn="postgresql:///x")
        self.assertEqual(states(fresh)["proactive_last_pass"], "ok")
        self.assertEqual(states(stale)["proactive_last_pass"], "breach")
        unread = ops_health.collect(state, now=NOW, environ=sql_on)       # no DSN: unknown
        self.assertEqual(states(unread)["proactive_last_pass"], "unknown")
        old = ops_health.collect(state, now=NOW, environ={})              # old engine: inbox
        self.assertEqual(states(old)["proactive_last_pass"], "breach")

    def test_capture_progress_reads_each_store_against_its_own_bound(self) -> None:
        """Owner 11-13: mail and Teams page within 30 min of their capture stopping, Portal
        within 1 h, whatever the runs report (a run that captured and died in its closing
        report still made progress). Unreadable or missing: unknown, never fine."""
        state = make_state(self.root)
        _db(state / "mail-capture" / "capture.db",
            "CREATE TABLE folders (folder_key TEXT, last_run_at TEXT)",
            [("a", "2030-01-02T11:20:00Z"), ("b", "2030-01-02T11:31:00Z")],
            "INSERT INTO folders VALUES (?, ?)")
        _db(state / "case-runtime" / "source-mirror.sqlite",
            "CREATE TABLE capture (capture_id INTEGER PRIMARY KEY, finished_at TEXT)",
            [(1, "2030-01-02T10:00:00Z"), (2, "2030-01-02T10:40:00Z"), (3, None)],
            "INSERT INTO capture VALUES (?, ?)")
        report = ops_health.collect(state, now=NOW, environ={})
        got = {c["name"]: (c["state"], c["value"]) for c in report["checks"]
               if c["name"].endswith(":progress")}
        # mail walked a folder 29 min ago: within 30; Portal finished a relation 80 min ago
        self.assertEqual(got["capture:mail:progress"], ("ok", 29.0))
        self.assertEqual(got["capture:teams:progress"], ("unknown", None))
        self.assertEqual(got["capture:portal:progress"], ("breach", 80.0))
        self.assertIn("capture:portal:progress", report["breaches"])
        from operating import ops_alarms
        self.assertEqual(ops_alarms.line({"name": "capture:mail:progress", "value": 45.0,
                                          "target": 30, "unit": "min", "state": "breach",
                                          "detail": ""}).split(" (")[0],
                         "mail capture last made progress 45 min ago")

    def test_a_stale_since_source_is_a_breach_whatever_its_age(self) -> None:
        report = ops_health.collect(make_state(self.root, stale_since="2030-01-01T00:00Z"),
                                    now=NOW, environ={})
        self.assertEqual(states(report)["capture:mail"], "breach")

    def test_targets_are_overridable_from_a_file(self) -> None:
        override = self.root / "targets.json"
        override.write_text(json.dumps({"delta_last_cycle_minutes": 2, "bogus": 1}))
        report = ops_health.collect(make_state(self.root / "s"), now=NOW,
                                    environ={"PLX_OPS_TARGETS": str(override)})
        self.assertIn("delta_last_cycle", report["breaches"])

    def test_the_check_command_exits_nonzero_on_a_breach(self) -> None:
        make_state(self.root, delta_built="2000-01-01T00:00:00Z")
        out = io.StringIO()
        with redirect_stdout(out):
            code = ops_health.main(["check", "--state-dir", str(self.root), "--pg-dsn", ""])
        self.assertEqual(code, 1)
        self.assertIn("BREACH  delta_last_cycle", out.getvalue())
        self.assertEqual(ops_health.main(["check", "--state-dir", str(self.root / "no")]), 2)

    def test_the_latency_window_reports_p95_of_recent_requests_only(self) -> None:
        clock = [0.0]
        window = ops_health.LatencyWindow(seconds=60, clock=lambda: clock[0])
        window.add(99999)
        clock[0] = 100
        for ms in range(1, 101):
            window.add(ms)
        self.assertEqual(window.p95(), 96)


class SearchLagAndDetectorsTest(unittest.TestCase):
    """Audit sweep 11-14 (A-data 4, C-serving 2): the search index missing a served delta
    layer, and proactive detectors that stop completing, are breaches."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_state(Path(self.tmp.name))
        self.t = ops_health.targets({})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _layers(self, served: list, indexed: list, built: str) -> None:
        (self.root / "projection" / "delta" / "CURRENT.json").write_text(json.dumps(
            {"built_at": built, "layers": [{"store": s, "owned": 1} for s in served]}))
        (self.root / "search").mkdir(exist_ok=True)
        (self.root / "search" / "follow.json").write_text(json.dumps(
            {"layers": indexed, "updated_at": "2030-01-02T11:59:00Z"}))

    def test_a_served_layer_missing_from_the_index_past_the_bound_is_a_breach(self) -> None:
        self._layers(["/d/a.sqlite", "/d/b.sqlite"], ["/d/a.sqlite"], "2030-01-02T09:00:00Z")
        check = ops_health.search_follow_lag_check(self.root, NOW, self.t)
        self.assertEqual((check["state"], check["value"]), ("breach", 180.0))
        self.assertIn("1 of 2 delta layers", check["detail"])
        # the follower saved its cursor a minute ago: the last-pass check alone says ok
        self.assertEqual(ops_health.search_follow_check(self.root, NOW, self.t)["state"], "ok")
        self.assertIn("search_follow_lag",
                      ops_health.collect(self.root, now=NOW, environ={})["breaches"])

    def test_every_layer_indexed_is_ok_and_a_young_gap_is_not_yet_a_breach(self) -> None:
        self._layers(["/d/a.sqlite"], ["/d/a.sqlite"], "2030-01-02T09:00:00Z")
        check = ops_health.search_follow_lag_check(self.root, NOW, self.t)
        self.assertEqual((check["state"], check["value"]), ("ok", 0))
        self._layers(["/d/a.sqlite", "/d/b.sqlite"], ["/d/a.sqlite"], "2030-01-02T11:30:00Z")
        self.assertEqual(ops_health.search_follow_lag_check(self.root, NOW, self.t)["state"],
                         "ok")

    def test_no_search_index_is_unknown_never_fine(self) -> None:
        check = ops_health.search_follow_lag_check(self.root, NOW, self.t)
        self.assertEqual(check["state"], "unknown")

    def test_detectors_without_a_complete_run_in_24_h_are_named(self) -> None:
        """Registered detectors only: one the engine no longer runs keeps its last inbox
        row (11-17: ``mc_task_overdue``, removed from the registry, was named "84 h" for
        days and the incident could never close)."""
        from operating.proactive_engine_config import DETECTORS
        fresh, old, never, gap = DETECTORS[:4]
        retired = "mc_task_overdue"
        self.assertNotIn(retired, DETECTORS)
        inbox = self.root / "projection" / "ontology.sqlite.gap-inbox.sqlite"
        conn = sqlite3.connect(inbox)
        conn.execute("CREATE TABLE detector_runs (detector TEXT, status TEXT, run_at TEXT)")
        conn.execute("CREATE TABLE detector_history (detector TEXT, status TEXT, run_at TEXT)")
        conn.executemany("INSERT INTO detector_runs VALUES (?, ?, ?)", [
            (fresh, "complete", "2030-01-02T11:00:00+00:00"),
            (old, "truncated", "2030-01-02T11:00:00+00:00"),
            (never, "truncated", "2030-01-02T11:00:00+00:00"),
            (gap, "blocked", "2030-01-02T11:00:00+00:00"),
            (retired, "complete", "2029-12-28T11:00:00+00:00")])
        conn.executemany("INSERT INTO detector_history VALUES (?, ?, ?)", [
            (fresh, "complete", "2030-01-02T11:00:00+00:00"),
            (old, "complete", "2030-01-01T06:00:00+00:00"),
            (old, "truncated", "2030-01-02T11:00:00+00:00"),
            (never, "truncated", "2030-01-02T11:00:00+00:00"),
            (retired, "complete", "2029-12-28T11:00:00+00:00")])
        conn.commit()
        conn.close()
        check = ops_health.detectors_check(self.root, NOW, self.t)
        self.assertEqual((check["state"], check["value"]), ("breach", 2))
        self.assertIn("2 of 3 not complete", check["detail"])
        self.assertIn(f"{never} never completed", check["detail"])
        self.assertIn(f"{old} 30 h", check["detail"])
        self.assertNotIn(fresh, check["detail"])
        self.assertNotIn(retired, check["detail"])
        self.assertIn(f"blocked on unserved data (not paged): {gap}", check["detail"])
        from operating import ops_alarms
        self.assertTrue("proactive_detectors".startswith(ops_alarms.PAGED_HEALTH))

    def test_with_sql_alerts_the_rules_judged_are_the_sql_runners(self) -> None:
        """With the SQL alerts on, the old engine's detectors feed no page: a stale one of
        theirs must not say the alerts are behind (live: 'Alerts show the last check's
        findings' on every page from two old-engine detectors). The SQL rules are judged
        from ``alert_runs``; unreadable: unknown."""
        from datetime import timedelta
        from unittest import mock
        from operating.proactive_engine_config import DETECTORS
        inbox = self.root / "projection" / "ontology.sqlite.gap-inbox.sqlite"
        conn = sqlite3.connect(inbox)
        conn.execute("CREATE TABLE detector_runs (detector TEXT, status TEXT, run_at TEXT)")
        conn.execute("CREATE TABLE detector_history (detector TEXT, status TEXT, run_at TEXT)")
        conn.execute("INSERT INTO detector_runs VALUES (?, 'truncated', ?)",
                     (DETECTORS[0], "2030-01-02T11:00:00+00:00"))
        conn.commit()
        conn.close()
        self.assertEqual(ops_health.detectors_check(self.root, NOW, self.t)["state"], "breach")
        rules = [("model_alert", NOW - timedelta(minutes=10))]

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                # only the model judgement's run is judged (the rules are retired, 12-09)
                assert "alert_runs" in sql and params == ("model_alert",), (sql, params)
                return mock.Mock(fetchall=lambda: list(rules))
        sql_on = {"PLX_ALERTS_SQL": "1"}
        dsn = "postgresql:///x"
        with mock.patch("psycopg.connect", lambda *a, **k: Conn()):
            fresh = ops_health.detectors_check(self.root, NOW, self.t, sql_on, dsn)
            rules[:] = [("model_alert", NOW - timedelta(hours=30))]
            stale = ops_health.detectors_check(self.root, NOW, self.t, sql_on, dsn)
        self.assertEqual((fresh["state"], fresh["value"]), ("ok", 0))
        self.assertEqual((stale["state"], stale["value"]), ("breach", 1))
        self.assertIn("model_alert 30 h", stale["detail"])
        self.assertNotIn(DETECTORS[0], stale["detail"])
        self.assertEqual(ops_health.detectors_check(self.root, NOW, self.t, sql_on)["state"],
                         "unknown")
        rules.clear()   # no rule has run yet: unknown, never fine
        with mock.patch("psycopg.connect", lambda *a, **k: Conn()):
            empty = ops_health.detectors_check(self.root, NOW, self.t, sql_on, dsn)
        self.assertEqual((empty["state"], empty["value"]), ("unknown", None))

    def test_an_inbox_without_detector_tables_has_no_detector_check(self) -> None:
        self.assertIsNone(ops_health.detectors_check(self.root, NOW, self.t))


class HealthRouteTest(unittest.TestCase):
    def test_health_stays_ok_and_carries_the_checks(self) -> None:
        from fastapi.testclient import TestClient
        from operator_api.app import create_app
        from operator_api.auth import DevAuth, fixture_identity
        from operator_api.mock import MockBackend

        with tempfile.TemporaryDirectory() as tmp:
            backend = MockBackend()
            client = TestClient(create_app(backend, DevAuth(
                fixture_identity("plx", ["staff:demo"]), mode="mock")))
            self.assertEqual(client.get("/api/health").json(), {"status": "ok"})
            backend.state_dir = make_state(Path(tmp), delta_built="2000-01-01T00:00:00Z")
            client = TestClient(create_app(backend, DevAuth(
                fixture_identity("plx", ["staff:demo"]), mode="mock")))
            body = client.get("/api/health").json()
            self.assertEqual(body["status"], "ok")
            self.assertIn("delta_last_cycle", body["ops"]["breaches"])

    def test_a_poll_past_the_ttl_is_answered_at_once_while_one_refresh_runs(self) -> None:
        import threading
        now = [0.0]
        calls: list[int] = []
        release = threading.Event()

        def slow_collect(*_a, **_k):
            calls.append(1)
            if len(calls) > 1:
                release.wait(5)
            return {"n": len(calls)}

        window = ops_health.LatencyWindow()
        cached = ops_health.CachedHealth(Path("/nonexistent"), window, ttl=30, max_age=180,
                                         environ={}, clock=lambda: now[0])
        with mock.patch.object(ops_health, "collect", side_effect=slow_collect):
            self.assertEqual(cached.get(), {"n": 1})          # the first poll waits
            now[0] = 60                                       # stale: kept answer, at once
            self.assertEqual([cached.get() for _ in range(5)], [{"n": 1}] * 5)
            self.assertEqual(len(calls), 2)                   # one refresh, not five
            release.set()
            for _ in range(100):
                if cached.get() == {"n": 2}:
                    break
                threading.Event().wait(0.02)
            self.assertEqual(cached.get(), {"n": 2})
            now[0] = 60 + 181                                 # past max_age: never served
            self.assertEqual(cached.get(), {"n": 3})
            self.assertEqual(len(calls), 3)

    def test_a_failed_refresh_keeps_the_report_until_max_age_then_raises(self) -> None:
        now = [0.0]
        outcomes = [{"ok": 1}, OSError("pg down"), OSError("pg down")]

        def collect(*_a, **_k):
            out = outcomes.pop(0)
            if isinstance(out, Exception):
                raise out
            return out

        cached = ops_health.CachedHealth(Path("/nonexistent"), ops_health.LatencyWindow(),
                                         ttl=30, max_age=180, environ={},
                                         clock=lambda: now[0])
        with mock.patch.object(ops_health, "collect", side_effect=collect), \
                self.assertLogs(ops_health.__name__, "WARNING"):
            cached.get()
            now[0] = 100
            self.assertEqual(cached.get(), {"ok": 1})
            for _ in range(100):                              # the refresh has failed
                if not cached._refreshing:
                    break
                __import__("time").sleep(0.02)
            now[0] = 200                                      # too old: the poll raises
            with self.assertRaises(OSError):
                cached.get()



class StaleCaptureAlarmTest(unittest.TestCase):
    """A capture source that has not succeeded for twice its normal turn is a breach and
    the Home health line names it; within twice its turn it is fine."""

    def test_the_capture_line_names_sources_in_words_and_old_ages_in_days(self) -> None:
        report = {"checks": [
            {"name": "capture:portal", "state": "breach", "value": 600},
            {"name": "capture:sharepoint_lists", "state": "breach", "value": 302 * 60},
            {"name": "capture:new_thing", "state": "breach", "value": "n/a"},
            {"name": "capture:mail", "state": "ok", "value": 5}]}
        alarm = ops_health.capture_alarm(report)
        self.assertEqual(alarm["stalled"], ["portal", "sharepoint_lists", "new_thing"])
        self.assertEqual(alarm["line"], "captures not refreshed: Portal, SharePoint lists, "
                                        "new thing (oldest 13 days)")
        report["checks"][1]["value"] = 90
        self.assertTrue(ops_health.capture_alarm(report)["line"].endswith("(oldest 10 h)"))

    def test_twice_the_normal_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = make_state(Path(tmp), capture="2030-01-02T11:00:00Z")   # 60 min ago
            health = root / "host" / "serve-health.json"
            loose = mock.patch.dict(ops_health.DEFAULT_TARGETS, {"capture_mail_minutes": 1e6})
            loose.start()
            self.addCleanup(loose.stop)
            for turn, expected in ((1500, "breach"), (3600, "ok"), (True, "ok")):
                health.write_text(json.dumps({"turn_seconds": {"mail": turn}}))
                report = ops_health.collect(root, now=NOW, environ={}, include_api=False)
                self.assertEqual(states(report)["capture:mail"], expected, turn)
                alarm = ops_health.capture_alarm(report)
                if expected == "breach":
                    self.assertEqual(alarm["stalled"], ["mail"])
                    self.assertIn("captures not refreshed: mail", alarm["line"])
                else:
                    self.assertIsNone(alarm)
            # a corrupt record falls back to the fixed bound, never a crash
            health.write_text("{not json")
            report = ops_health.collect(root, now=NOW, environ={}, include_api=False)
            self.assertEqual(states(report)["capture:mail"], "ok")
            self.assertNotIn("ingest_start", states(report))
            # Mail keeps its own 30-minute bound whatever its turn (owner 11-14: mail
            # fresh within 15-30 min; a long turn once let it go 5 h unalarmed).
            loose.stop()
            health.write_text(json.dumps({"turn_seconds": {"mail": 3600}}))
            report = ops_health.collect(root, now=NOW, environ={}, include_api=False)
            self.assertEqual(states(report)["capture:mail"], "breach")
            fresh = make_state(Path(tmp) / "fresh", capture="2030-01-02T11:40:00Z")
            (fresh / "host" / "serve-health.json").write_text(
                json.dumps({"turn_seconds": {"mail": 3600}}))
            report = ops_health.collect(fresh, now=NOW, environ={}, include_api=False)
            self.assertEqual(states(report)["capture:mail"], "ok")


if __name__ == "__main__":
    unittest.main()


class UndecidedListAlarmTest(unittest.TestCase):
    """``capture_undecided_list``: an address the capture's purge could not decide (the
    pictures in mail naming it are not read); an address undecided for more than a day is a
    breach that pages (counts and times only, never the address)."""

    def test_an_address_undecided_past_a_day_is_a_breach(self) -> None:
        from operating import ops_alarms
        with tempfile.TemporaryDirectory() as tmp:
            root = make_state(Path(tmp))
            self.assertNotIn("capture_undecided_list",
                             states(ops_health.collect(root, now=NOW, environ={},
                                                       include_api=False)))   # no mail store
            store = root / "mail-capture" / "capture.db"
            _db(store, "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)", [],
                "INSERT INTO meta VALUES (?, ?)")
            report = ops_health.collect(root, now=NOW, environ={}, include_api=False)
            self.assertEqual(states(report)["capture_undecided_list"], "ok")   # none recorded
            conn = sqlite3.connect(store)
            conn.execute("CREATE TABLE undecided_addresses (address TEXT PRIMARY KEY, "
                         "since TEXT NOT NULL, checked_at TEXT NOT NULL)")
            conn.commit()
            for rows, expected, value in (
                    ([], "ok", 0),
                    ([("list-a@example-plx.com", "2030-01-02T06:00:00Z")], "ok", 6.0),
                    ([("list-a@example-plx.com", "2030-01-01T11:00:00Z"),
                      ("list-b@example-plx.com", "2030-01-02T11:00:00Z")], "breach", 25.0),
                    ([("list-a@example-plx.com", "not a time")], "breach", None)):
                conn.execute("DELETE FROM undecided_addresses")
                conn.executemany("INSERT INTO undecided_addresses VALUES (?, ?, ?)",
                                 [(a, s, s) for a, s in rows])
                conn.commit()
                report = ops_health.collect(root, now=NOW, environ={}, include_api=False)
                [check] = [c for c in report["checks"]
                           if c["name"] == "capture_undecided_list"]
                self.assertEqual((check["state"], check["value"]), (expected, value), rows)
                self.assertNotIn("example-plx.com", json.dumps(report))
                if rows:   # what it withholds, as it is since 12-08: never "every reader"
                    self.assertIn("pictures in mail naming them are not read", check["detail"])
                    self.assertNotIn("every reader", check["detail"])
                self.assertEqual("capture_undecided_list" in report["breaches"],
                                 expected == "breach")
            conn.close()
            self.assertTrue("capture_undecided_list".startswith(ops_alarms.PAGED_HEALTH))


class CarriedCalendarAndPortalNewestTest(unittest.TestCase):
    """Regression tests: ``capture:calendar`` must ignore ``no_calendar`` (HTTP 404) runs
    so broken active calendars breach, and ``newest_record(state, 'portal')`` must read the
    Portal mirror's ``capture`` table."""

    def test_calendar_ignores_no_calendar_and_portal_newest_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = make_state(Path(tmp))
            # Configure meetings and portal in host.sqlite
            host_db = root / "host" / "host.sqlite"
            conn = sqlite3.connect(host_db)
            conn.executemany(
                "INSERT OR REPLACE INTO source_state VALUES (?, ?, NULL, 1)",
                [("meetings", "2030-01-02T11:55:00Z"), ("portal", "2030-01-02T11:55:00Z")],
            )
            conn.commit()
            conn.close()
            # Meetings DB: active calendar last completed 7 days ago, while a calendar-less
            # mailbox finished 'complete' with reason='no_calendar' 5 minutes ago.
            _db(root / "meetings-capture" / "capture.db",
                "CREATE TABLE runs (run_id INTEGER PRIMARY KEY, kind TEXT, state TEXT, "
                "finished_at TEXT, reason TEXT)",
                [(1, "calendar_event", "complete", "2029-12-26T12:00:00Z", None),
                 (2, "calendar_event", "in_progress", None, "source_error:SourceUnavailable:http_400"),
                 (3, "calendar_event", "complete", "2030-01-02T11:55:00Z", "no_calendar"),
                 (4, "planner_task", "complete", "2030-01-02T11:55:00Z", None)],
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?)")
            # Portal mirror DB: capture table with a changed row at 11:30Z
            _db(root / "case-runtime" / "source-mirror.sqlite",
                "CREATE TABLE capture (capture_id INTEGER PRIMARY KEY, started_at TEXT, "
                "finished_at TEXT, keys_new INTEGER, keys_changed INTEGER)",
                [(1, "2030-01-02T11:29:00Z", "2030-01-02T11:30:00Z", 2, 1),
                 (2, "2030-01-02T11:50:00Z", "2030-01-02T11:51:00Z", 0, 0)],
                "INSERT INTO capture VALUES (?, ?, ?, ?, ?)")

            report = ops_health.collect(root, now=NOW, environ={}, include_api=False)
            by_name = {c["name"]: c for c in report["checks"]}
            self.assertEqual(by_name["capture:calendar"]["state"], "breach")
            self.assertEqual(by_name["capture:planner"]["state"], "ok")
            self.assertEqual(by_name["capture:portal"]["newest_record_at"],
                             "2030-01-02T11:30:00Z")
            self.assertEqual(ops_health.newest_record(root, "portal"),
                             datetime(2030, 1, 2, 11, 30, tzinfo=timezone.utc))


class LinkMarksHealthTest(unittest.TestCase):
    """Ops freshness alarm when ontology.link_marks_state.phase != 'kept' for > 2 hours."""

    def _run_with_rows(self, state_row, build_row=None, *, has_state=True):
        from operating import ops_alarms

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql):
                if "to_regclass('ontology.link_marks_state')" in sql:
                    return mock.Mock(fetchone=lambda: (has_state,))
                if "FROM ontology.link_marks_state" in sql:
                    return mock.Mock(fetchone=lambda: state_row)
                if "to_regclass('ontology.link_marks_build')" in sql:
                    return mock.Mock(fetchone=lambda: (build_row is not None,))
                if "FROM ontology.link_marks_build" in sql:
                    return mock.Mock(fetchone=lambda: build_row)
                raise AssertionError(f"unexpected sql: {sql}")

        t = ops_health.targets({})
        with mock.patch("psycopg.connect", lambda *a, **k: Conn()):
            chk = ops_health.link_marks_check(NOW, t, "postgresql:///x")
        self.assertTrue("link_marks".startswith(ops_alarms.PAGED_HEALTH))
        self.assertIn("link_marks", ops_alarms.LABELS)
        return chk

    def test_kept_and_fresh_building_are_ok_but_stuck_over_two_hours_breaches(self) -> None:
        from datetime import timedelta
        # No DSN -> unknown
        self.assertEqual(ops_health.link_marks_check(NOW, ops_health.targets({}), None)["state"],
                         "unknown")
        # Not migrated -> unknown
        self.assertEqual(self._run_with_rows(None, has_state=False)["state"], "unknown")
        # Kept -> ok
        ok = self._run_with_rows(("kept", None, NOW - timedelta(days=5)),
                                 (False, NOW - timedelta(days=5), None, None))
        self.assertEqual((ok["state"], ok["value"]), ("ok", 0.0))
        # Building for 30 min -> ok (within 2h target)
        building_ok = self._run_with_rows(("building", None, NOW - timedelta(days=5)),
                                          (True, NOW - timedelta(minutes=30), None, None))
        self.assertEqual((building_ok["state"], building_ok["value"]), ("ok", 0.5))
        # Stuck building for 5 hours -> breach
        stuck = self._run_with_rows(("building", "build failed: dead", NOW - timedelta(days=10)),
                                    (False, NOW - timedelta(hours=5), NOW - timedelta(hours=4),
                                     "dead"))
        self.assertEqual((stuck["state"], stuck["value"]), ("breach", 5.0))
        self.assertIn("phase=building", stuck["detail"])
        self.assertIn("inactive", stuck["detail"])
        # Stale and never built -> breach
        never = self._run_with_rows(("stale", "never built", None), None)
        self.assertEqual(never["state"], "breach")
        self.assertIn("never built", never["detail"])


class TraverseFactsHealthTest(unittest.TestCase):
    """Facts absent for the data version Postgres holds page a person past the bound, with
    the last keep's outcome (12-14: a refused fold and a failed follower read were one line
    in a cycle report); kept or fresh is ok, unreadable is unknown."""

    def test_absent_past_the_bound_breaches_with_the_last_keeps_reason(self) -> None:
        from operating import ops_alarms, ontology_tools_traverse as tt
        from operating.pg import facts_status
        t = ops_health.targets({})
        moved = int(NOW.timestamp() * 1000) - 45 * 60_000
        identity = {"postgres": "p", "data_version": str(moved), "generation": "g", "code": "c"}

        def check(kept, last=None, found=("marker", identity)):
            with mock.patch.object(tt, "_store_identity_of", return_value=found), \
                    mock.patch.object(tt, "_kept_identity", return_value=kept), \
                    mock.patch.object(facts_status, "read", return_value=last):
                return ops_health.pg_facts_check(NOW, t, "postgresql:///x")

        self.assertEqual(check(dict(identity))["state"], "ok")
        absent = check({**identity, "data_version": "1"},
                       {"by": "follower", "at": "t", "kept": False,
                        "error": "FactsNotKept: a fact read failed"})
        self.assertEqual((absent["state"], absent["value"]), ("breach", 45), absent)
        self.assertIn("FactsNotKept: a fact read failed", absent["detail"])
        fresh = {**identity, "data_version": str(moved + 30 * 60_000)}
        self.assertEqual(check(None, found=("marker", fresh))["state"], "ok")
        self.assertEqual(check(None, found=None)["state"], "unknown")
        self.assertTrue("pg_follow_facts".startswith(ops_alarms.PAGED_HEALTH))
        self.assertIn("pg_follow_facts", ops_alarms.LABELS)
        # the follower records each keep's outcome where the check reads it
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict("os.environ", {"PLX_PG_FACTS_DIR": folder}):
            facts_status.record({"facts_kept": False, "facts_error": "boom"}, whole=True)
            self.assertEqual({k: v for k, v in facts_status.read().items() if k != "at"},
                             {"by": "follower", "kept": False, "error": "boom",
                              "catch_up": None})
