"""The alarms keep working with nobody watching: backup ages from the backups themselves
(timers stopped or not), pauses that end by themselves, the mail of a pass, the disk
forecast, Postgres health, dependency drift, finished chains, the exclusion alarm."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from operating import ops_alarms, ops_health, ops_notify
from operating.tests.test_ops_alarms import Fake, healthy_units, own_interval_table, unit
from operating.tests.test_ops_health import NOW, make_state

T = ops_health.targets({})


def backup_dir(root: Path, hours_old: float, *, healthy=True) -> Path:
    daily = root / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    stamp = (NOW - timedelta(hours=hours_old)).strftime("%Y%m%dT%H%M%SZ")
    (daily / f"manifest-{stamp}.json").write_text(json.dumps(
        {"files": ["plx.dump"], "pg_problem": None if healthy else "dump failed"}))
    return root


class BackupAgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def by_name(self, units, root):
        return {c["name"]: c for c in ops_alarms.backup_checks(units, NOW, T, root)}

    def test_old_backups_breach_while_their_timers_are_stopped_and_after_a_reboot(self):
        root = backup_dir(self.tmp / "b", 50)
        (root / "restore-test.json").write_text(json.dumps(
            {"at": (NOW - timedelta(hours=40)).isoformat(), "ok": True}))
        # after a reboot: units loaded, never ran since boot; timers stopped
        units = [unit("plx-backup.service"), unit("plx-restore-test.service"),
                 unit("plx-backup.timer", UnitFileState="enabled"),
                 unit("plx-restore-test.timer", UnitFileState="enabled")]
        got = self.by_name(units, root)
        self.assertEqual(got["backup"]["state"], "breach")
        self.assertEqual(got["backup"]["detail"],
                         "newest complete backup is 50 h old (its timer is stopped)")
        self.assertEqual(got["restore_test"]["detail"],
                         "last restore test is 40 h old (its timer is stopped)")
        # the restore test running now, its last good test long past twice its bound (12-10
        # live: 131 h): its timer has no next time until the run ends, so not "stopped"
        (root / "restore-test.json").write_text(json.dumps(
            {"at": (NOW - timedelta(hours=200)).isoformat(), "ok": True}))
        running = [unit("plx-backup.service"),
                   unit("plx-restore-test.service", ActiveState="activating"),
                   unit("plx-backup.timer", UnitFileState="enabled"),
                   unit("plx-restore-test.timer", UnitFileState="enabled", ActiveState="active")]
        got = self.by_name(running, root)
        self.assertEqual(got["restore_test"]["state"], "breach")
        self.assertEqual(got["restore_test"]["detail"], "last restore test is 200 h old (running now)")
        # units unreadable: still read from the files
        got = self.by_name(None, root)
        self.assertEqual(got["backup"]["state"], "breach")

    def test_fresh_sets_are_ok_a_broken_set_does_not_count_a_failed_restore_breaches(self):
        root = backup_dir(self.tmp / "b", 6)
        backup_dir(root, 1, healthy=False)          # newer but incomplete
        (root / "restore-test.json").write_text(json.dumps(
            {"at": (NOW - timedelta(hours=3)).isoformat(), "ok": False}))
        got = self.by_name(healthy_units(), root)
        self.assertEqual((got["backup"]["state"], got["backup"]["value"]), ("ok", 6.0))
        self.assertEqual(got["restore_test"]["state"], "breach")
        self.assertIn("last restore test failed", got["restore_test"]["detail"])
        empty = self.tmp / "empty"
        (empty / "daily").mkdir(parents=True)
        got = self.by_name(healthy_units(), empty)
        self.assertEqual(got["backup"]["state"], "breach")
        self.assertIn("no complete backup set", got["backup"]["detail"])


class PassTest(unittest.TestCase):
    def setUp(self):
        own_interval_table(self)
        self.tmp = tempfile.TemporaryDirectory()
        # mail captured 2 min before NOW: fresh past the last pass under the 30-minute mail
        # bound (7909fdfa28), as test_ops_alarms' fixture, so only what a test breaks opens
        self.root = make_state(Path(self.tmp.name), delta_built="2030-01-02T13:00:00Z",
                               capture="2030-01-02T11:58:00Z")
        (self.root / "search").mkdir()
        (self.root / "search" / "follow.json").write_text(
            json.dumps({"updated_at": "2030-01-02T11:58:00+00:00"}))
        self.box = []
        self.cfg = Path(self.tmp.name) / "notify.json"
        self.cfg.write_text(json.dumps({
            "enabled": True, "sender": "ops@example.test",
            "owner_address": "owner@example.test",
            "state_file": str(Path(self.tmp.name) / "notify-state.json")}))

    def tearDown(self):
        self.tmp.cleanup()

    def run_at(self, fake, minutes=0, **kw):
        probes = fake.probes()
        probes.notify = self.box.append
        return ops_alarms.run_pass(self.root, now=NOW + timedelta(minutes=minutes),
                                   environ={}, probes=probes, dsn="dbname=x",
                                   notify_config=self.cfg, **kw)

    def stopped(self):
        return healthy_units() + [unit("plx-suite.timer", UnitFileState="enabled",
                                       Unit="plx-suite.service",
                                       NextElapseUSecMonotonic="infinity")]

    def test_a_pass_mails_an_opened_incident_once(self):
        fake = Fake(system=healthy_units() + [unit("plx-api.service", "failed",
                                                   result="exit-code")])
        status = self.run_at(fake)
        self.run_at(fake, 5)
        opened = [m for m in self.box if "OPEN" in m["subject"]]
        self.assertEqual([m["subject"] for m in opened],
                         ["[PLX ops] OPEN critical: plx-api.service (system): failed: "
                          "it ended with an error"])
        self.assertEqual(status["open"][0]["level"], "critical")
        self.assertTrue(status["notify"]["sending"])

    def test_the_forecasts_name_their_growers_through_whole_passes(self):
        """12-02: the Postgres forecast never named a table because ``table_sizes`` was not
        among the keys a pass carries to the next; /data's named no directory. Run real passes
        (state file written and read back each time), not one call with a hand-built dict."""
        gb = 1024 ** 3
        fake = Fake(system=healthy_units())
        step = {"n": 0}

        def probes():
            n = step["n"]
            p = fake.probes()
            p.notify = self.box.append
            p.slow = True
            # used space swings (a copy comes and goes) but the usage directory grows 2 GB/day
            p.disk_usage = lambda path: ((780 + (30 if n % 3 == 0 else 0)) * gb
                                         + n / 4 * 2 * gb, (100 - n / 4 * 2) * gb)
            p.pg_disk = lambda dsn, env: {"used": int((300 + n / 4 * 2) * gb),
                                          "free": int((400 - n / 4 * 2) * gb),
                                          "floor": 128 * gb, "where": "ZFS plx/pg (pool plx)"}
            p.pg_tables = lambda dsn: {"biz.records": int((25 + n / 4 * 4) * gb),
                                       "biz.small": gb}
            p.dir_sizes = lambda: {"/data/plx-state/usage": int((5 + n / 4 * 2) * gb),
                                   "/data/plx-state/case-runtime": 90 * gb}
            p.drift = lambda: []
            p.pg_health = lambda dsn: {"xid_age": 1, "long_vacuum": 0, "dead": []}
            return p
        status = {}
        for n in range(0, 36):                       # 9 days, a pass every 6 h
            step["n"] = n
            status = ops_alarms.run_pass(self.root, now=NOW + timedelta(hours=6 * n),
                                         environ={}, probes=probes(), dsn="dbname=x",
                                         notify_config=self.cfg)
        checks = {c["name"]: c for c in status["checks"]}
        pg = checks["disk_forecast:postgres"]["detail"]
        self.assertIn("growing most: biz.records +4.0 GB/day", pg)
        self.assertIn("the Postgres database's disk (ZFS plx/pg (pool plx))", pg)
        # the pool is in the year plan too: 2 GB/day with 272 GB above its floor
        self.assertIn("365 days allow", checks["disk_capacity:postgres"]["detail"])
        data = checks["disk_forecast:/data"]["detail"]
        self.assertIn("growing most: /data/plx-state/usage +2.0 GB/day", data)
        self.assertIn("daily lows", data)
        self.assertNotIn("case-runtime", data)       # not growing: not named
        # the year plan: daily lows carried pass to pass; 2 GB/day with ~80 GB left is
        # far under a year, said as a warning with the rate a year allows
        cap = checks["disk_capacity:/data"]
        self.assertEqual((cap["state"], cap["level"]), ("breach", "warning"))
        self.assertIn("growth +2.00 GB/day over 9 days", cap["detail"])
        self.assertIn("365 days allow", cap["detail"])
        home = self.root / ops_alarms.ALARM_DIR
        kept = home / "state-full.json"
        held = json.loads((kept if kept.exists() else home / ops_alarms.STATE_FILE).read_text())
        self.assertEqual(len(held["capacity_lows"]["/data"]), 10)   # 9 done days + today

    def test_a_pass_without_a_notify_config_sends_nothing(self):
        fake = Fake(system=healthy_units() + [unit("plx-api.service", "failed")])
        probes = fake.probes()
        probes.notify = self.box.append
        status = ops_alarms.run_pass(self.root, now=NOW, environ={}, probes=probes,
                                     dsn="dbname=x")
        self.assertEqual(self.box, [])
        self.assertEqual(status["notify"]["why_not"], "no notify config given")

    def test_a_pause_hides_and_silences_until_it_ends_and_never_covers_backups(self):
        ops_alarms.set_pause(self.root, ["unit:plx-suite*"], 2, "migration window",
                             now=NOW)
        status = self.run_at(Fake(system=self.stopped()))
        self.assertEqual([i["key"] for i in status["open"]], [])
        self.assertEqual([(i["key"], i["paused"]["why"]) for i in status["paused"]],
                         [("unit:plx-suite.timer", "migration window")])
        self.assertEqual([m for m in self.box if "plx-suite" in m["subject"]], [])
        status = self.run_at(Fake(system=self.stopped()), 125)   # the pause ended
        self.assertIn("unit:plx-suite.timer", [i["key"] for i in status["open"]])
        self.assertEqual(status["paused"], [])
        self.assertTrue(any("plx-suite.timer" in m["subject"] + m["body"]
                            for m in self.box))   # alone or in the pass's combined mail
        with self.assertRaisesRegex(ValueError, "never paused: backup"):
            ops_alarms.set_pause(self.root, ["backup"], 2, "x", now=NOW)
        held = ops_alarms.set_pause(self.root, ["unit:plx-x.timer"], 500, "x", now=NOW)
        self.assertEqual(held[-1]["until"],
                         (NOW + timedelta(hours=72)).isoformat().replace("+00:00", "Z"))
        # a hand-written pause with no cap, or of an unpausable key, is not honoured
        (self.root / "ops-alarms" / "paused.json").write_text(json.dumps({"entries": [
            {"key": "backup", "until": "2031-01-01T00:00:00Z"},
            {"key": "unit:plx-y.timer", "until": "2031-01-01T00:00:00Z",
             "set_at": "2030-01-02T12:00:00Z"}]}))
        self.assertEqual([p["key"] for p in ops_alarms.read_pauses(self.root, NOW)],
                         ["unit:plx-y.timer"])           # no set_at: not honoured
        pauses = ops_alarms.read_pauses(self.root, NOW + timedelta(hours=73))
        self.assertEqual(pauses, [])                     # capped at 72 h from set_at
        (self.root / "ops-alarms" / "paused.json").write_text(json.dumps({"entries": [
            {"key": "unit:plx-z.timer", "until": "2031-01-01T00:00:00Z"}]}))
        self.assertEqual(ops_alarms.read_pauses(self.root, NOW), [])

    def test_a_maintenance_window_pauses_what_it_stops_then_pages_when_overrun(self):
        """11-17: the live rebuild's quiesce (8 timers stopped, the search follower and the
        proactive pass idle) showed as 10 red problems. Its marker shows them as paused for
        maintenance until its end, mails none of them, and once the end has passed they
        open again and the overrun window itself pages (high)."""
        ops_alarms.set_maintenance(self.root, "live data rebuild", 2, now=NOW)
        status = self.run_at(Fake(system=self.stopped()))
        self.assertEqual([i["key"] for i in status["open"]], [])
        paused = {i["key"]: i["paused"] for i in status["paused"]}
        self.assertEqual(paused["unit:plx-suite.timer"]["why"], "maintenance: live data rebuild")
        self.assertTrue(paused["unit:plx-suite.timer"]["maintenance"])
        self.assertEqual(status["maintenance"]["state"], "in_window")
        self.assertEqual(status["maintenance"]["until"],
                         (NOW + timedelta(hours=2)).isoformat().replace("+00:00", "Z"))
        window = next(c for c in status["checks"] if c["name"] == "maintenance_window")
        self.assertIn("paused for maintenance until", window["line"])
        self.assertIn(" ET: live data rebuild", window["line"])
        self.assertEqual([m for m in self.box if "plx-suite" in m["subject"] + m["body"]], [])
        # overrun: the window's checks open again and the window pages until removed
        status = self.run_at(Fake(system=self.stopped()), 130)
        keys = [i["key"] for i in status["open"]]
        self.assertIn("unit:plx-suite.timer", keys)
        self.assertIn("maintenance_window", keys)
        self.assertEqual(status["paused"], [])
        self.assertEqual(status["maintenance"]["state"], "overrun")
        over = next(i for i in status["open"] if i["key"] == "maintenance_window")
        self.assertEqual(over["level"], "high")
        self.assertIn("past its planned end", over["line"])
        # ended by hand: the window's incident recovers like any other
        ops_alarms.set_maintenance(self.root, "", 0)
        self.run_at(Fake(system=self.stopped()), 135)
        status = self.run_at(Fake(system=self.stopped()), 140)
        self.assertNotIn("maintenance_window", [i["key"] for i in status["open"]])
        self.assertIsNone(status["maintenance"])
        # named units only: an unrelated failure still opens; unpausable keys never pause
        ops_alarms.set_maintenance(self.root, "rebuild", 2, units=["plx-other.timer"],
                                   now=NOW + timedelta(minutes=140))
        status = self.run_at(Fake(system=self.stopped()), 145)
        self.assertIn("unit:plx-suite.timer", [i["key"] for i in status["open"]])
        with self.assertRaisesRegex(ValueError, "never paused: backup"):
            ops_alarms.set_maintenance(self.root, "x", 1, keys=["backup"])
        with self.assertRaisesRegex(ValueError, "reason"):
            ops_alarms.set_maintenance(self.root, " ", 1)
        # an unreadable or uncapped marker pauses nothing and pages (fail closed)
        for bad in ("{not json", json.dumps({"reason": "x", "set_at": "2030-01-02T12:00:00Z",
                                             "until": "2031-01-01T00:00:00Z"}),
                    json.dumps({"reason": "x", "until": "2030-01-02T14:00:00Z"})):
            (self.root / "ops-alarms" / "maintenance.json").write_text(bad)
            pauses, check, shown = ops_alarms.read_maintenance(self.root, NOW)
            self.assertEqual((pauses, check["state"], shown), ([], "breach",
                                                               {"state": "unreadable"}))

    def test_a_finished_chain_is_not_a_stop_but_its_failure_is(self):
        chain = unit("plx-overnight-chain.service", UnitFileState="enabled", Type="exec")
        status = self.run_at(Fake(user=[chain]))
        self.assertEqual(status["open"], [])
        failed = dict(chain, ActiveState="failed", Result="exit-code")
        status = self.run_at(Fake(user=[failed]), 5)
        self.assertEqual([i["key"] for i in status["open"]],
                         ["unit:user:plx-overnight-chain.service"])


class ForecastTest(unittest.TestCase):
    def test_floor_needs_no_trend_but_above_floor_still_does(self):
        growth = {"/": [[NOW.timestamp(), 100, 10]],
                  "postgres": [[NOW.timestamp(), 100, 11]]}
        got = {c["name"]: c for c in ops_alarms.forecast_checks(
            growth, NOW, T, {"/": 10, "postgres": 10})}
        root = got["disk_forecast:/"]
        self.assertEqual((root["state"], root["level"], root["value"]),
                         ("breach", "critical", 0.0))
        self.assertEqual(got["disk_forecast:postgres"]["state"], "unknown")
        self.assertEqual(got["disk_forecast:/data"]["state"], "unknown")

    def test_capacity_names_a_new_grower_within_a_week_and_waits_for_days(self):
        gb = 1024 ** 3
        day0 = NOW.timestamp() // 86400 * 86400
        floors = {"/": 10 * gb, "/data": 60 * gb, "/data2": 50 * gb}
        flat = [[day0 - d * 86400, 300 * gb] for d in range(28, 0, -1)]
        # 21 flat days, then 3 GB/day: the 28-day slope is mild, the last week's is not
        jump = [[day0 - d * 86400, (300 - max(0, 7 - d) * 3) * gb] for d in range(28, 0, -1)]
        few = [[day0 - d * 86400, 300 * gb] for d in range(3, 0, -1)]
        got = {c["name"]: c for c in ops_alarms.capacity_checks(
            {"/": flat, "/data": jump, "/data2": few}, NOW, T, floors)}
        self.assertEqual(got["disk_capacity:/"]["state"], "ok")
        self.assertIn("not growing", got["disk_capacity:/"]["detail"])
        new = got["disk_capacity:/data"]
        self.assertEqual((new["state"], new["level"]), ("breach", "warning"))
        self.assertIn("+3.00 GB/day over the last 7", new["detail"])
        self.assertLess(new["value"], 120)           # by the week's rate, not the month's
        self.assertEqual(got["disk_capacity:/data2"]["state"], "unknown")
        self.assertIn("3 of 7 days", got["disk_capacity:/data2"]["detail"])
        # a day's low only goes down; today's partial day is never in the rate
        lows = ops_alarms.capacity_lows({"capacity_lows": {"/": [[day0, 50.0]]}},
                                        {"/": [[day0 + 60, 1.0, 70.0], [day0 + 120, 1.0, 40.0]]})
        self.assertEqual(lows["/"], [[day0, 40.0]])
        # the year's lows outlive the two-week growth series; past the keep they drop
        old = ops_alarms.capacity_lows(
            {"capacity_lows": {"/": [[day0 - 401 * 86400, 9.0], [day0 - 200 * 86400, 7.0]]}},
            {"/": [[day0 + 60, 1.0, 70.0]]})
        self.assertEqual(old["/"], [[day0 - 200 * 86400, 7.0], [day0, 70.0]])

    def test_forecast_rounds_only_for_display(self):
        for days, level in ((2.96, "critical"), (6.96, "high"), (13.96, "warning")):
            with self.subTest(days=days):
                points = [[NOW.timestamp() - h * 3600, 10000 - h, days * 24 + h]
                          for h in range(24, -1, -4)]
                got = {c["name"]: c for c in ops_alarms.forecast_checks(
                    {"/": points}, NOW, dict(T, disk_forecast_days=14))}
                root = got["disk_forecast:/"]
                self.assertEqual((root["state"], root["level"]), ("breach", level))

    def test_days_to_full_from_a_week_of_samples(self):
        day = 86400
        start = NOW.timestamp() - 3 * day
        growth = {"/data": [[start + h * 3600, 100e9 + h * 1e9, 100e9 - h * 1e9]
                            for h in range(0, 72, 6)],
                  "/": [[start + h * 3600, 10e9, 50e9] for h in range(0, 72, 6)],
                  "postgres": [[start, 1e9, 1e9]]}
        got = {c["name"]: c for c in ops_alarms.forecast_checks(growth, NOW, T)}
        data = got["disk_forecast:/data"]
        self.assertEqual(data["state"], "breach")
        self.assertEqual(data["level"], "critical")   # 24 GB/day, 34 GB free: 1.4 days
        self.assertIn("/data: about 1.4 days left until full at", data["detail"])
        self.assertTrue(ops_alarms.line(data).startswith("Disk forecast: /data: about 1.4 days left"))
        self.assertEqual(got["disk_forecast:/"]["state"], "ok")
        self.assertEqual(got["disk_forecast:postgres"]["state"], "unknown")

    def test_days_are_counted_to_the_floor_where_writers_stop(self):
        # 12-01: /data at 59 GB free under its 60 GB floor read "fills in 11.9 days" while
        # the records view and link marks were already held: the forecast counts to the floor
        day = 86400
        start = NOW.timestamp() - 3 * day
        gb = 1024 ** 3
        series = {"/data": [[start + h * 3600, 700 * gb + h / 24 * 5 * gb,
                             95 * gb - h / 24 * 5 * gb] for h in range(0, 72, 6)],
                  "/": [[start + h * 3600, 50 * gb + h / 24 * 3 * gb,
                         47 * gb - h / 24 * 3 * gb] for h in range(0, 72, 6)],
                  "postgres": [[start + h * 3600, 500 * gb + h / 24 * 5 * gb, 59 * gb]
                               for h in range(0, 72, 6)]}
        floors = {"/data": 60 * gb, "/": 10 * gb, "postgres": 60 * gb}
        got = {c["name"]: c for c in ops_alarms.forecast_checks(series, NOW, T, floors)}
        data = got["disk_forecast:/data"]       # 95 - 5 * 66 / 24 = 81.25 GB free, 5 GB/day
        self.assertEqual(data["state"], "breach")
        self.assertAlmostEqual(data["value"], round((81.25 - 60) / 5, 1))
        self.assertEqual(data["level"], "high")
        self.assertIn("about 4.2 days left until its 60 GB floor at 5 GB/day over the last 3 days",
                      data["detail"])
        self.assertIn("full in about 16.2 days", data["detail"])
        root = got["disk_forecast:/"]           # (38.75 - 10) / 3 = 9.6 days: under 10
        self.assertEqual((root["state"], root["value"]), ("breach", 9.6))
        pg = got["disk_forecast:postgres"]      # 59 GB free under the 60 GB floor: now
        self.assertEqual((pg["state"], pg["value"], pg["level"]), ("breach", 0.0, "critical"))
        self.assertIn("already under its 60 GB floor", pg["detail"])

    def test_days_left_are_at_the_last_three_days_rate_and_page_under_ten(self):
        """Owner 12-15: the box's disk alarm is the days left at the last 3 days' rate,
        paging under 10 days. A disk flat for six days that then loses 20 GB a day is read at
        20 GB/day, not diluted by the flat days before; the bound is the
        target's (10), the tiers critical under 3 and high under 7."""
        gb, hour = 1024 ** 3, 3600
        now = NOW.timestamp()

        def disk(free_now_gb: float, per_day_gb: float) -> list[list[float]]:
            # 9 days hourly: flat until 3 days ago, then per_day_gb a day
            out = []
            for h in range(9 * 24, -1, -1):
                lost = per_day_gb * max(0.0, 3 * 24 - h) / 24
                free = free_now_gb + per_day_gb * 3 - lost
                out.append([now - h * hour, (900 - free) * gb, free * gb])
            return out
        floors = {"/data": 60 * gb}
        for free_now, rate, state, level in ((154, 20, "breach", "high"),       # 4.7 days
                                             (259, 20, "breach", "warning"),    # 9.95 days
                                             (262, 20, "ok", None),             # 10.1 days
                                             (100, 20, "breach", "critical")):  # 2.0 days
            with self.subTest(free=free_now):
                got = {c["name"]: c for c in ops_alarms.forecast_checks(
                    {"/data": disk(free_now, rate)}, NOW, T, floors)}["disk_forecast:/data"]
                self.assertEqual((got["state"], got.get("level")), (state, level), got)
                self.assertAlmostEqual(got["value"], (free_now - 60) / rate, delta=0.06)
                self.assertIn("days left until its 60 GB floor at 20 GB/day over the last 3 "
                              "days", got["detail"])
        self.assertEqual(ops_alarms.GROWTH_WINDOW_DAYS, 3)

    def test_a_cleanup_inside_the_window_does_not_hide_the_growth(self):
        """12-15 live: /data lost ~24 GB a day while the 12-13/14 cleanups freed ~110 GB
        inside the 3 days; the least-squares rate read 'not growing' (net -39 GB/day) with
        about 4 days left. The typical (median) step counts; the net rate is said beside."""
        gb, hour = 1024 ** 3, 3600
        now = NOW.timestamp()
        pts = []
        for h in range(72, -1, -1):
            freed = 110 if h < 40 else 0
            used = 780 + (72 - h) / 24 * 24 - freed
            pts.append([now - h * hour, used * gb, (900 - used) * gb])
        got = {c["name"]: c for c in ops_alarms.forecast_checks(
            {"/data": pts}, NOW, T, {"/data": 60 * gb})}["disk_forecast:/data"]
        free = 900 - (780 + 72 - 110)                                   # 158 GB
        self.assertEqual((got["state"], got["level"]), ("breach", "high"), got)
        self.assertAlmostEqual(got["value"], (free - 60) / 24, delta=0.06)
        self.assertIn("at 24 GB/day over the last 3 days", got["detail"])
        self.assertIn("typical hourly growth; net -", got["detail"])
        rate, net, typical = ops_alarms.growth_rate([(p[0], p[1]) for p in pts])
        self.assertLess(net, 0)
        self.assertAlmostEqual(rate / gb, 24.0, places=3)

    def test_a_disk_that_shrank_over_three_days_has_no_days_left_alarm(self):
        """A cleanup inside the window: the net 3-day rate is not growth, said as such (with
        the free space), never a breach and never an invented rate."""
        gb, hour = 1024 ** 3, 3600
        now = NOW.timestamp()
        pts = [[now - h * hour, (700 + (40 if h > 36 else 0)) * gb,
                (160 - (40 if h > 36 else 0)) * gb] for h in range(72, -1, -1)]
        got = {c["name"]: c for c in ops_alarms.forecast_checks(
            {"/data": pts}, NOW, T, {"/data": 60 * gb})}["disk_forecast:/data"]
        self.assertEqual((got["state"], got["value"]), ("ok", None), got)
        self.assertIn("not growing over the last 3 days (160 GB free)", got["detail"])

    def test_the_postgres_forecast_names_the_tables_that_grow(self):
        day, gb = 86400, 1024 ** 3
        held: dict = {}
        sizes = {"biz.lineage": 34 * gb, "ontology.value_cells": 65 * gb, "biz.small": gb}
        for d in range(4):                 # four days, sampled every 6 h: 16 samples
            for h in range(0, 24, 6):
                at = NOW - timedelta(days=3 - d, hours=-h)
                now_sizes = {"biz.lineage": sizes["biz.lineage"] + (d * 24 + h) / 24 * 2 * gb,
                             "ontology.value_cells": sizes["ontology.value_cells"]
                             + (d * 24 + h) / 24 * 0.5 * gb,
                             "biz.small": gb - (d * 24 + h) * 1000}
                held["table_sizes"], err = ops_alarms.table_sample(held, at, lambda: now_sizes)
                self.assertIsNone(err)
        self.assertEqual(len(held["table_sizes"]), 16)
        last = held["table_sizes"][-1][0]
        got = ops_alarms.top_growers(held["table_sizes"], datetime.fromtimestamp(last,
                                                                                 timezone.utc))
        self.assertEqual([g[0] for g in got], ["biz.lineage", "ontology.value_cells"])
        self.assertAlmostEqual(got[0][1] / gb, 2.0, places=3)
        series = {"postgres": [[last - 3 * day + h * 3600, 500 * gb + h / 24 * 3 * gb, 100 * gb]
                               for h in range(0, 72, 6)]}
        pg = {c["name"]: c for c in ops_alarms.forecast_checks(
            series, datetime.fromtimestamp(last, timezone.utc), T, {"postgres": 60 * gb},
            got)}["disk_forecast:postgres"]
        self.assertIn("growing most: biz.lineage +2.0 GB/day, ontology.value_cells +0.5 GB/day",
                      pg["detail"])
        # under a day of samples: no growers named; a failed read is said, adds nothing
        self.assertEqual(ops_alarms.top_growers(held["table_sizes"][:3], NOW), [])
        # one that arrived whole inside the window and kept its size is no grower (12-18: the
        # Postgres pool's 600 GB file, written once, read as "/data/zfs +218.1 GB/day"); one
        # that arrived and grows is measured from its first sample, never from 0
        dirs = [[last - 3 * day + h * 3600, {"/data/plx-state/usage": 5 * gb + h / 24 * gb,
                                             **({"/data/zfs": 600 * gb,
                                                 "/data/new-fill": 10 * gb + (h - 24) / 24 * 3 * gb}
                                                if h >= 24 else {})}]
                for h in range(0, 72, 6)]
        got = dict(ops_alarms.top_growers(dirs, datetime.fromtimestamp(dirs[-1][0], timezone.utc)))
        self.assertNotIn("/data/zfs", got)
        self.assertAlmostEqual(got["/data/new-fill"] / gb, 3.0, places=3)
        self.assertAlmostEqual(got["/data/plx-state/usage"] / gb, 1.0, places=3)

        def broken():
            raise OSError("no database")
        later = datetime.fromtimestamp(last + 7 * 3600, timezone.utc)
        kept, err = ops_alarms.table_sample(held, later, broken)
        self.assertEqual((len(kept), err), (16, "table sizes unreadable (OSError)"))

    def test_the_floors_are_the_one_disk_floor_table(self):
        from operating import disk_floor, ops_alarms_slow
        env = {"PLX_DISK_FLOOR_GB_ROOT": "7"}
        floors = ops_alarms_slow.growth_floors(env)
        self.assertEqual(floors["/"], 7 * 1024 ** 3)
        self.assertEqual(floors["/data"], disk_floor.disk_floor_bytes("/data", env))
        self.assertNotIn("postgres", floors)        # no disk reading yet: no guessed floor
        floors = ops_alarms_slow.growth_floors(env, {"where": "ZFS plx/pg", "floor": 5})
        self.assertEqual(floors["postgres"], 5.0)

    def test_samples_are_added_hourly_and_kept_two_weeks(self):
        class P:
            def disk_usage(self, path):
                return (10, 90)

            def pg_disk(self, dsn, environ):
                return {"used": 5, "free": 80, "floor": 3, "where": "ZFS plx/pg (pool plx)"}
        held = {"growth": {"/data": [[NOW.timestamp() - 20 * 86400, 1, 1],
                                     [NOW.timestamp() - 600, 1, 1]]}}
        grown = ops_alarms.growth_sample(held, NOW, P(), {}, "dbname=x")
        self.assertEqual(len(grown["/data"]), 1)          # old one dropped, none added
        self.assertEqual(grown["/"], [[NOW.timestamp(), 10.0, 90.0]])
        self.assertEqual(grown["postgres"], [[NOW.timestamp(), 5.0, 80.0]])
        self.assertEqual(held["pg_disk"], {"where": "ZFS plx/pg (pool plx)", "floor": 3})

    def test_cold_forecast_uses_only_mounted_volume_samples_and_its_own_floor(self):
        from operating import ops_alarms_slow as slow
        gb = 1024 ** 3
        held = {}
        class Probe:
            def disk_usage(self, path):
                if path == "/data2":
                    return (i * gb, (40 - i) * gb)
                return (10 * gb, 110 * gb)
        with patch.object(slow.os.path, "ismount", return_value=True):
            for i in range(13):
                held["growth"] = slow.growth_sample(
                    held, NOW - timedelta(hours=12 - i), Probe(), {}, None)
        floors = slow.growth_floors({"PLX_DISK_FLOOR_GB_DATA2": "16"})
        checks = {c["name"]: c for c in slow.forecast_checks(held["growth"], NOW, T, floors)}
        self.assertEqual(checks["disk_forecast:/data2"]["value"], 0.5)
        self.assertEqual(checks["disk_forecast:/data2"]["level"], "critical")
        self.assertEqual(checks["disk_forecast:/data"]["state"], "ok")
        with patch.object(slow.os.path, "ismount", return_value=False):
            self.assertNotIn("/data2", slow.growth_sample({}, NOW, Probe(), {}, None))
            later = slow.growth_sample(held, NOW + timedelta(hours=2), Probe(), {}, None)
        self.assertEqual(later["/data2"], held["growth"]["/data2"])


# the box's mounts on 12-18: the data directory is a ZFS dataset mounted below /data/pg
MOUNTINFO = (
    "29 1 259:1 / / rw,relatime shared:1 - ext4 /dev/root rw\n"
    "95 29 259:6 / /data rw,relatime shared:50 - ext4 /dev/nvme2n1 rw\n"
    "96 29 259:5 / /data2 rw,relatime shared:51 - ext4 /dev/nvme1n1 rw\n"
    "812 95 0:61 / /data/pg/17/main rw,noatime shared:420 - zfs plx/pg rw,xattr\n"
    "813 95 0:62 / /data/plx\\040state rw,noatime shared:421 - zfs plx/state rw\n")


def zfs_run(avail, size, alloc):
    calls = []

    def run(argv):
        calls.append(list(argv))
        return f"{avail}\n" if argv[0] == "zfs" else f"{size}\t{alloc}\n"
    return run, calls


class PgDiskTest(unittest.TestCase):
    """12-18: the Postgres forecast read the logical database size against /data's free
    space ("11 GB/day, 5 days left") while the data directory was a ZFS dataset with 311 GB
    available, growing ~1.3 GB/day on disk."""
    gb = 1024 ** 3

    def test_the_data_directory_is_read_on_its_own_zfs_pool_not_on_data(self):
        from operating import ops_alarms_slow as slow
        self.assertEqual(slow.mount_entry("/data/pg/17/main", MOUNTINFO),
                         ("/data/pg/17/main", "zfs", "plx/pg"))
        self.assertEqual(slow.mount_entry("/data/pg/17/main/base/16384", MOUNTINFO)[2],
                         "plx/pg")
        self.assertEqual(slow.mount_entry("/data/pg", MOUNTINFO)[0], "/data")
        self.assertEqual(slow.mount_entry("/data/plx state/x", MOUNTINFO)[2], "plx/state")
        run, calls = zfs_run(311 * self.gb, 640 * self.gb, 286 * self.gb)
        env = {"PLX_OPS_PG_DATA_DIR": "/data/pg/17/main"}
        got = slow.pg_disk("dbname=x", env, run=run, mountinfo=MOUNTINFO)
        self.assertEqual(got, {"used": 286 * self.gb, "free": 311 * self.gb,
                               "floor": 128 * self.gb, "where": "ZFS plx/pg (pool plx)",
                               "pool": "plx"})
        self.assertEqual(calls, [["zfs", "list", "-Hp", "-o", "available", "plx/pg"],
                                 ["zpool", "list", "-Hp", "-o", "size,allocated", "plx"],
                                 ["zpool", "list", "-v", "-H", "-P", "plx"]])
        got = slow.pg_disk("dbname=x", dict(env, PLX_DISK_FLOOR_GB_ZFS_PLX="50"), run=run,
                           mountinfo=MOUNTINFO)
        self.assertEqual(got["floor"], 50 * self.gb)
        # not on ZFS: the mount's own figures and its floor from the one table
        got = slow.pg_disk("dbname=x", {"PLX_OPS_PG_DATA_DIR": "/srv/pg"}, run=run,
                           mountinfo=MOUNTINFO)
        self.assertEqual((got["where"], got["floor"]), ("/", 10 * self.gb))

    def test_the_vdev_files_mount_is_read_from_real_zpool_output(self):
        # `zpool list -v -H -P` puts each vdev on a tab-indented line (read on the box 12-19)
        from operating import ops_alarms_slow as slow
        out = ("plx\t596G\t253G\t343G\t-\t-\t25%\t42%\t1.00x\tONLINE\t-\n"
               "\t/dev/loop9\t600G\t253G\t343G\t-\t-\t25%\t42.5%\t-\tONLINE\t-\n")
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "loop9", "loop").mkdir(parents=True)
            Path(tmp, "loop9", "loop", "backing_file").write_text("/data/zfs/plx.img\n")
            info = Path(tmp, "mountinfo")
            info.write_text(MOUNTINFO)
            with patch.object(slow, "MOUNTINFO", str(info)):
                self.assertEqual(slow.pool_backing_mounts("plx", lambda a: out, sys_block=tmp),
                                 ["/data"])

    def test_a_reading_that_fails_is_said_and_adds_no_sample(self):
        from operating import ops_alarms_slow as slow
        with self.assertRaises(LookupError):
            slow.mount_entry("relative/dir", MOUNTINFO)
        with patch.object(slow.shutil, "which", return_value=None):
            with self.assertRaises(FileNotFoundError):
                slow.pg_disk("dbname=x", {"PLX_OPS_PG_DATA_DIR": "/data/pg/17/main"},
                             mountinfo=MOUNTINFO)

        class P:
            def disk_usage(self, path):
                return (10, 90)

            def pg_disk(self, dsn, environ):
                raise PermissionError("[Errno 13] Permission denied: '/data/pg'")
        held = {}
        held["growth"] = slow.growth_sample(held, NOW, P(), {}, "dbname=x")
        self.assertEqual(held["growth"]["postgres"], [])
        got = {c["name"]: c for c in slow.forecast_checks(
            held["growth"], NOW, T, slow.growth_floors({}, held["pg_disk"]), (), (),
            held["pg_disk"])}["disk_forecast:postgres"]
        self.assertEqual(got["state"], "unknown")
        self.assertIn("unreadable (PermissionError: [Errno 13] Permission denied",
                      got["detail"])

    def test_a_move_to_another_disk_starts_the_series_and_its_lows_again(self):
        from operating import ops_alarms_slow as slow
        gb, start = self.gb, NOW.timestamp() - 2 * 86400
        # held before this change: logical database size against /data's free space
        held = {"growth": {"postgres": [[start + h * 3600, (660 + h * 11 / 24) * gb, 117 * gb]
                                        for h in range(47)]},
                "capacity_lows": {"postgres": [[start // 86400 * 86400, 117 * gb]]}}
        where = {"now": "ZFS plx/pg (pool plx)"}

        class P:
            def disk_usage(self, path):
                return (10, 90)

            def pg_disk(self, dsn, environ):
                return {"used": 286 * gb, "free": 334 * gb, "floor": 128 * gb,
                        "where": where["now"]}
        held["growth"] = slow.growth_sample(held, NOW, P(), {}, "dbname=x")
        self.assertEqual(held["growth"]["postgres"], [[NOW.timestamp(), 286.0 * gb, 334.0 * gb]])
        self.assertNotIn("postgres", held["capacity_lows"])
        later = NOW + timedelta(hours=1)
        held["growth"] = slow.growth_sample(held, later, P(), {}, "dbname=x")
        self.assertEqual(len(held["growth"]["postgres"]), 2)      # same disk: kept
        where["now"] = "ZFS big/pg (pool big)"
        held["growth"] = slow.growth_sample(held, later + timedelta(hours=1), P(), {},
                                            "dbname=x")
        self.assertEqual(len(held["growth"]["postgres"]), 1)      # moved: starts again


class ColdPoolForecastTest(unittest.TestCase):
    """12-18: the source mirror moved into the cold pool plx2, a preallocated file on /data2.
    /data2's file system no longer sees it grow; the pool is forecast as a disk of its own,
    and the Postgres pool is counted once (as ``postgres``)."""
    gb = 1024 ** 3

    def probes(self, pools):
        gb = self.gb

        class P:
            def disk_usage(self, path):
                return (10 * gb, 90 * gb)

            def pg_disk(self, dsn, environ):
                return {"used": 286 * gb, "free": 311 * gb, "floor": 128 * gb,
                        "where": "ZFS plx/pg (pool plx)", "pool": "plx"}

            def zfs_pools(self):
                if isinstance(pools, Exception):
                    raise pools
                return pools(self)

            def pool_mounts(self, pool):
                return []
        return P()

    def test_each_other_pool_is_a_disk_with_its_share_floor_and_its_own_days(self):
        from operating import ops_alarms_slow as slow
        gb, held, start = self.gb, {}, NOW - timedelta(days=2)
        step = {"h": 0}
        # plx2: 300 GB, 2 GB/day allocated (one sample an hour); plx: the Postgres pool
        probes = self.probes(lambda p: {"plx": (640 * gb, 286 * gb, 354 * gb),
                                        "plx2": (300 * gb, (20 + step["h"] / 12) * gb,
                                                 (280 - step["h"] / 12) * gb)})
        for h in range(49):
            step["h"] = h
            held["growth"] = slow.growth_sample(held, start + timedelta(hours=h), probes, {},
                                                "dbname=x")
        self.assertNotIn("zfs:plx", held["growth"])          # the postgres target is that pool
        self.assertEqual(len(held["growth"]["zfs:plx2"]), 49)
        self.assertEqual(held["zfs_pools"], {"sizes": {"plx2": 300 * gb}})
        floors = slow.growth_floors({}, held["pg_disk"], held["zfs_pools"])
        self.assertEqual(floors["zfs:plx2"], 60 * gb)        # disk_floor.ZFS_FREE_SHARE
        got = {c["name"]: c for c in slow.forecast_checks(
            held["growth"], NOW, T, floors, (), (), held["pg_disk"], held["zfs_pools"])}
        cold = got["disk_forecast:zfs:plx2"]
        # (276 free - 60 floor) / 2 a day
        self.assertAlmostEqual(cold["value"], 108.0, delta=0.5)
        self.assertIn("ZFS pool plx2", cold["detail"])
        held["capacity_lows"] = slow.capacity_lows(held, held["growth"])
        self.assertIn("zfs:plx2", held["capacity_lows"])
        cap = {c["name"]: c for c in slow.capacity_checks(held["capacity_lows"], NOW, T, floors)}
        self.assertEqual(cap["disk_capacity:zfs:plx2"]["state"], "unknown")   # 7 days needed

    def test_a_failed_pool_read_is_said_never_dropped(self):
        from operating import ops_alarms_slow as slow
        gb = self.gb
        held = {"growth": {"zfs:plx2": [[NOW.timestamp() - 7200 - h * 3600, 20 * gb, 280 * gb]
                                        for h in range(30, -1, -1)]},
                "zfs_pools": {"sizes": {"plx2": 300 * gb}}}
        broken = self.probes(OSError("zpool: cannot open /dev/zfs"))
        held["growth"] = slow.growth_sample(held, NOW, broken, {}, "dbname=x")
        self.assertIn("cannot open /dev/zfs", held["zfs_pools"]["error"])
        self.assertEqual(held["zfs_pools"]["sizes"], {"plx2": 300 * gb})   # floors kept
        got = {c["name"]: c for c in slow.forecast_checks(
            held["growth"], NOW, T, slow.growth_floors({}, held["pg_disk"], held["zfs_pools"]),
            (), (), held["pg_disk"], held["zfs_pools"])}["disk_forecast:zfs:plx2"]
        self.assertIn("its newest reading failed (OSError: zpool: cannot open /dev/zfs)",
                      got["detail"])
        # a host without the ZFS userland has no pools: no target, nothing to say
        with patch.object(slow.shutil, "which", return_value=None):
            self.assertEqual(slow.zfs_pools(), {})


class SharedBudgetTest(unittest.TestCase):
    """12-19: the pools' file vdevs are trimmed, so the space a pool does not use is free on
    the file system holding its file. Pool and file system are one budget: a pool never counts
    more room than that file system has above its own floor."""
    gb = 1024 ** 3

    def test_a_trimmed_pool_counts_only_what_its_file_system_has_above_its_floor(self):
        from operating import ops_alarms_slow as slow
        gb = self.gb
        # /data: 95 GB free, floor 60 -> 35 GB of room; the pool alone says 262 GB above its floor
        usage = lambda m: (800 * gb, 95 * gb)  # noqa: E731
        free, why = slow.shared_free(262 * gb, ["/data"], {}, usage)
        self.assertEqual(free, 35 * gb)
        self.assertIn("shares /data: 35 GB above its floor", why)
        # a file system with more room than the pool leaves the pool's own figure
        self.assertEqual(slow.shared_free(20 * gb, ["/data"], {}, usage), (20 * gb, ""))
        # under its floor: no room, never negative
        self.assertEqual(slow.shared_free(262 * gb, ["/data"], {}, lambda m: (0, 50 * gb))[0], 0)

    def test_the_postgres_pool_and_each_other_pool_are_read_as_one_budget(self):
        from operating import ops_alarms_slow as slow
        gb = self.gb
        run, _ = zfs_run(311 * gb, 640 * gb, 286 * gb)
        with patch.object(slow, "pool_backing_mounts", return_value=["/data"]), \
                patch.object(slow, "disk_usage", return_value=(800 * gb, 95 * gb)):
            got = slow.pg_disk("dbname=x", {"PLX_OPS_PG_DATA_DIR": "/data/pg/17/main"},
                               run=run, mountinfo=MOUNTINFO)
        # floor 128 (20% of 640) + /data's 35 GB of room
        self.assertEqual((got["free"], got["floor"]), (163 * gb, 128 * gb))
        self.assertIn("shares /data", got["where"])

        class P:
            def disk_usage(self, path):
                return (10 * gb, 90 * gb)

            def zfs_pools(self):
                return {"plx2": (300 * gb, 60 * gb, 240 * gb)}

            def pool_mounts(self, pool):
                return ["/data2"]
        held = {}
        with patch.object(slow, "disk_usage", return_value=(500 * gb, 40 * gb)):
            held["growth"] = slow.growth_sample(held, NOW, P(), {}, None)
        # plx2 floor 60; /data2 has 40 - 10 (its floor) = 30 GB of room -> free 90, not 240
        self.assertEqual(held["growth"]["zfs:plx2"][-1][2], 90.0 * gb)


class DirSizesTest(unittest.TestCase):
    def test_hard_links_are_charged_once_and_mounted_and_linked_files_are_skipped(self):
        from operating import ops_alarms_slow as slow
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for d in ("z", "a", "cold"):
                (root / d).mkdir()
            file = root / "z" / "shared"
            file.write_bytes(b"x" * 8192)
            os.link(file, root / "a" / "copy")
            os.link(file, root / "z" / "other")
            (root / "cold" / "backup").write_bytes(b"y" * 8192)
            (root / "a" / "sym").symlink_to(file)
            (root / "linked").symlink_to(root / "cold", target_is_directory=True)
            with patch.object(slow.os.path, "ismount", side_effect=lambda p: Path(p).name == "cold"):
                got = slow.dir_sizes(tmp, depth=1)
            self.assertEqual(got, {str(root / "a"): file.stat().st_blocks * 512})

    def test_bytes_are_summed_per_directory_at_the_depth_and_a_slow_walk_fails_loudly(self):
        from operating import ops_alarms_slow
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state" / "usage" / "deep").mkdir(parents=True)
            (root / "state" / "usage" / "a.bin").write_bytes(b"x" * 50000)
            (root / "state" / "usage" / "deep" / "b.bin").write_bytes(b"x" * 50000)
            (root / "other").mkdir()
            (root / "other" / "c.bin").write_bytes(b"x" * 8000)
            (root / "loose.bin").write_bytes(b"x" * 8000)
            got = ops_alarms_slow.dir_sizes(str(root), 2)
            self.assertEqual(set(got), {str(root / "state" / "usage"), str(root / "other"),
                                        str(root)})
            self.assertGreaterEqual(got[str(root / "state" / "usage")], 100000)
            with self.assertRaises(TimeoutError):
                ops_alarms_slow.dir_sizes(str(root), 2, seconds=-1)
            held: dict = {}
            kept, err = ops_alarms_slow.dir_sample(
                held, NOW, lambda: (_ for _ in ()).throw(TimeoutError("slow")))
            self.assertEqual((kept, err), ([], "directory sizes unreadable (TimeoutError)"))


class MountTest(unittest.TestCase):
    FSTAB = """LABEL=cloudimg-rootfs / ext4 discard 0 1
UUID=1 /data ext4 defaults,nofail 0 2
/data2/swapfile none swap sw,nofail 0 0
UUID=2 /data2 ext4 defaults,nofail 0 2
/data2/plx-offload/mail-capture-blobs /data/plx-state/mail-capture/blobs.nvme none bind,nofail 0 0
/dev/sdz /mnt/spare ext4 noauto 0 0
# /data2/old /data/old none bind 0 0
"""

    def test_an_fstab_mount_that_did_not_mount_is_critical(self):
        mounted = {"/", "/data", "/data2", "/data/plx-state/mail-capture/blobs.nvme"}
        ok = ops_alarms.mount_check(self.FSTAB, lambda p: p in mounted)
        self.assertEqual((ok["state"], ok["value"]), ("ok", 0))
        mounted.discard("/data/plx-state/mail-capture/blobs.nvme")   # /data2 bind failed
        got = ops_alarms.mount_check(self.FSTAB, lambda p: p in mounted)
        self.assertEqual((got["state"], got["level"], got["value"]), ("breach", "critical", 1))
        self.assertEqual(got["detail"], "not mounted: /data/plx-state/mail-capture/blobs.nvme")
        self.assertTrue(ops_alarms.line(got).startswith("Disk mounts: "))
        unknown = ops_alarms.mount_check(None)
        self.assertEqual(unknown["state"], "unknown")


class PgHealthTest(unittest.TestCase):
    def test_wraparound_and_unvacuumed_dead_rows(self):
        got = {c["name"]: c for c in ops_alarms.pg_health_checks({
            "xid_age": 1_600_000_000, "long_vacuum": 1,
            "dead": [{"table": "ontology.objects", "dead": 5_000_000, "live": 10_000_000,
                      "vacuum_age_hours": 30.0},
                     {"table": "search.docs", "dead": 2_000_000, "live": 100_000_000,
                      "vacuum_age_hours": None}]}, T)}
        self.assertEqual((got["pg_wraparound"]["state"], got["pg_wraparound"]["level"]),
                         ("breach", "critical"))
        self.assertEqual(got["pg_vacuum"]["detail"],
                         "ontology.objects 5,000,000 dead rows (vacuumed 30 h ago); "
                         "1 autovacuum worker(s) running over 6 h")
        ok = {c["name"]: c["state"] for c in ops_alarms.pg_health_checks(
            {"xid_age": 300_000_000, "long_vacuum": 0, "dead": []}, T)}
        self.assertEqual(ok, {"pg_wraparound": "ok", "pg_vacuum": "ok"})
        unread = ops_alarms.pg_health_checks({"error": "unreadable (OperationalError)"}, T)
        self.assertEqual({c["state"] for c in unread}, {"unknown"})


class DriftTest(unittest.TestCase):
    def test_pins_lockfile_and_python(self):
        repo = Path(tempfile.mkdtemp())
        (repo / "requirements.txt").write_text(
            "# pins\nfastapi==0.162.0  # api\npsycopg[binary]==3.3.6\nnumpy==2.5.4\n")
        app = repo / "app"
        (app / "node_modules" / "next").mkdir(parents=True)
        (app / "package.json").write_text(json.dumps(
            {"dependencies": {"next": "^16", "react": "^19"}}))
        (app / "package-lock.json").write_text(json.dumps({"packages": {
            "node_modules/next": {"version": "16.1.0"},
            "node_modules/react": {"version": "19.2.0"}}}))
        (app / "node_modules" / "next" / "package.json").write_text(
            json.dumps({"version": "16.0.9"}))
        found = ops_alarms.drift_findings(
            repo, installed={"fastapi": "0.162.0", "psycopg": "3.3.7"},
            run=lambda argv: "3.13\n", venv_base=str(repo / "gone-python"))
        self.assertEqual(found, [
            "psycopg 3.3.7 installed, pinned 3.3.6",
            "numpy not installed (pinned 2.5.4)",
            "node next 16.0.9 installed, lockfile 16.1.0",
            "node react missing installed, lockfile 19.2.0",
            f"the venv's interpreter {repo / 'gone-python'} is gone",
            f"system python3 is 3.13, the venv runs "
            f"{'%d.%d' % __import__('sys').version_info[:2]}"])
        check = ops_alarms.drift_check({"findings": found}, T)
        self.assertEqual(check["state"], "breach")
        # the count first, then the first three by name: never "A, B and 3 more"
        self.assertEqual(check["detail"], "3 of 6: " + "; ".join(found[:3]))

    def test_drift_is_checked_weekly_and_kept_between(self):
        calls = []

        class P:
            def drift(self):
                calls.append(1)
                return []
            disk_usage = staticmethod(lambda p: (1, 1))
            dir_sizes = staticmethod(lambda: {})
        held = {}
        for days in (0, 3, 8):
            ops_alarms.slow_checks(held, NOW + timedelta(days=days), T, P(), {}, None)
        self.assertEqual(len(calls), 2)


class ExclusionAlarmTest(unittest.TestCase):
    def test_a_run_failed_closed_on_the_exclusion_breaches_at_once(self):
        root = make_state(Path(tempfile.mkdtemp()))
        (root / "host" / "source-runs.json").write_text(json.dumps({
            "schema": ops_health.RUNS_SCHEMA, "sources": {
                "mail": {"last_status": "blocked", "consecutive_failures": 1,
                         "failing_reason": "blocked:people_exclusion:excluded_people_oids_absent",
                         "reason_since": "2030-01-02T11:00:00Z"},
                "teams": {"last_status": "failed", "consecutive_failures": 3,
                          "failing_reason": "child_timeout"}}}))
        got = ops_health.exclusion_checks(root, NOW)
        self.assertEqual([c["name"] for c in got], ["exclusion_unavailable:mail"])
        self.assertEqual(got[0]["level"], "critical")
        self.assertIn("mail capture is failing closed", got[0]["detail"])
        self.assertTrue("exclusion_unavailable:mail".startswith(ops_alarms.PAGED_HEALTH))
        self.assertEqual(ops_notify.level_for("exclusion_unavailable:mail", got[0]), 4)


if __name__ == "__main__":
    unittest.main()
