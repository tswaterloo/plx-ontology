"""The alarms keep working with nobody watching: backup ages from the backups themselves
(timers stopped or not), pauses that end by themselves, the mail of a pass, the disk
forecast, Postgres health, dependency drift, finished chains, the exclusion alarm."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from operating import ops_alarms, ops_health, ops_notify
from operating.tests.test_ops_alarms import Fake, healthy_units, unit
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
            p.pg_size = lambda dsn: int((500 + n / 4 * 6) * gb)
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
        self.assertIn("growing most: biz.records +4.0 GB/day", checks["disk_forecast:postgres"]["detail"])
        data = checks["disk_forecast:/data"]["detail"]
        self.assertIn("growing most: /data/plx-state/usage +2.0 GB/day", data)
        self.assertIn("daily lows", data)
        self.assertNotIn("case-runtime", data)       # not growing: not named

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
        self.assertIn("/data fills in about", data["detail"])
        self.assertTrue(ops_alarms.line(data).startswith("Disk forecast: /data fills in about"))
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
        self.assertIn("reaches its 60 GB floor in about 4.2 days", data["detail"])
        self.assertIn("full in about 16.2 days", data["detail"])
        root = got["disk_forecast:/"]           # (38.75 - 10) / 3 = 9.6 days: under 14
        self.assertEqual((root["state"], root["value"]), ("breach", 9.6))
        pg = got["disk_forecast:postgres"]      # 59 GB free under the 60 GB floor: now
        self.assertEqual((pg["state"], pg["value"], pg["level"]), ("breach", 0.0, "critical"))
        self.assertIn("already under its 60 GB floor", pg["detail"])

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
        self.assertEqual(floors["postgres"], disk_floor.disk_floor_bytes("/data/pg", env))

    def test_samples_are_added_hourly_and_kept_two_weeks(self):
        class P:
            def disk_usage(self, path):
                return (10, 90)

            def pg_size(self, dsn):
                return 5
        held = {"growth": {"/data": [[NOW.timestamp() - 20 * 86400, 1, 1],
                                     [NOW.timestamp() - 600, 1, 1]]}}
        grown = ops_alarms.growth_sample(held, NOW, P(), {}, "dbname=x")
        self.assertEqual(len(grown["/data"]), 1)          # old one dropped, none added
        self.assertEqual(grown["/"], [[NOW.timestamp(), 10.0, 90.0]])
        self.assertEqual(grown["postgres"], [[NOW.timestamp(), 5.0, 90.0]])


class DirSizesTest(unittest.TestCase):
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
