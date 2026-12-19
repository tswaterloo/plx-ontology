"""Reliability alarms over a made-up state dir and injected probes (no systemctl, Postgres
or mail): every stop is an incident shown in the app until it recovers, nothing is paged
or mailed whatever the environment says, and only the ops readers (the owner and the Team
readers) read it. Evidence: isolated-fixture; nothing is ever sent."""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from operating import ops_alarms, ops_health
from operating.tests.test_ops_health import NOW, make_state

STAMP = int(NOW.timestamp())
GB = 1024 ** 3


def unit(uid, active="inactive", sub="dead", result="success", **extra):
    return {"Id": uid, "LoadState": "loaded", "ActiveState": active, "SubState": sub,
            "Result": result, "UnitFileState": "static", **extra}


def healthy_units():
    return [unit("plx-backup.service", ExecMainExitTimestamp=f"@{STAMP - 9 * 3600}"),
            unit("plx-restore-test.service", ExecMainExitTimestamp=f"@{STAMP - 8 * 3600}"),
            unit("plx-delta.timer", "active", "running", UnitFileState="enabled",
                 Unit="plx-delta.service", NextElapseUSecMonotonic="infinity"),
            # an interval timer has no next run while its service runs: not a stop
            unit("plx-delta.service", "activating", "start",
                 StateChangeTimestamp=f"@{STAMP - 600}"),
            # a timer switched off on purpose (disabled) is not a stop
            unit("plx-paused.timer", UnitFileState="disabled", Unit="plx-paused.service",
                 NextElapseUSecMonotonic="infinity")]


class Fake:
    """Probes that record what they were asked; never any I/O."""

    def __init__(self, system=None, user=None, pg=None, mem_gb=10.0, disk_gb=200.0):
        self.units = {"system": system if system is not None else healthy_units(),
                      "user": user or []}
        self.pg_value = pg if pg is not None else {
            "max": 200, "clients": 40, "idle": 30, "idle_in_transaction": 0,
            "longest_idle_in_transaction_minutes": None}
        self.mem_gb, self.disk_gb = mem_gb, disk_gb
        self.load = 3.0   # the 1-minute load average on a 16-core host
        self.notes: list = []   # search.query_log notes, newest first
        self.journal_text: dict = {}
        self.snapshot = "@scope system\n\n@scope user\n\n@end\n"   # no timers, none failed
        self.spark = None                                          # no Spark health file
        self.standby = {"recovery": False, "slots": [], "missing": []}

    def systemctl(self, scope, args):
        if self.units[scope] is None:
            raise OSError("no bus")
        if args[0] == "list-units":
            return "".join(f"{u['Id']} loaded x y desc\n" for u in self.units[scope])
        return "\n".join("\n".join(f"{k}={v}" for k, v in u.items()) + "\n"
                         for u in self.units[scope])

    def pg(self, dsn, idle):
        if isinstance(self.pg_value, Exception):
            raise self.pg_value
        return self.pg_value

    def journal(self, scope, uid):
        return self.journal_text.get((scope, uid), "")

    def probes(self):
        return ops_alarms.Probes(
            systemctl=self.systemctl, journal=self.journal, pg=self.pg,
            meminfo=lambda: f"MemTotal: 1 kB\nMemAvailable: {int(self.mem_gb * 1024 ** 2)} kB\n",
            arcstats=lambda: getattr(self, "arcstats", None),
            disk_free=lambda path: int(self.disk_gb * GB), pg_follow=False,
            consumers=self.consumers, loadavg=lambda: (self.load, self.load, self.load),
            cpus=lambda: 16, search_notes=lambda dsn: list(self.notes),
            unit_snapshot=lambda: self.snapshot, spark_health=lambda s, n: self.spark,
            standby=lambda dsn: self.standby)

    def consumers(self):
        self.consumer_reads = getattr(self, "consumer_reads", 0) + 1
        return {"cgroups": [{"name": "postgresql@17-main.service", "gb": 12.48},
                            {"name": "tmux-spawn-1.scope", "gb": 9.5}],
                "processes": [{"pid": 4242, "name": "python3 -m operating.proactive",
                               "cgroup": "plx-proactive.service", "gb": 16.2}]}



def own_interval_table(test: unittest.TestCase) -> None:
    """The pass under test reads an expected-interval table of its own (no timer rows): the
    Fake's units list no timers, so the repo's table would make every row it expects
    ``timer_not_scheduled`` and every expected outcome check due. Those are tested in
    tests/test_ops_alarms_outputs.py."""
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    path = Path(folder.name) / "intervals.json"
    path.write_text(json.dumps({"schema": "plx-expected-intervals/v1", "timers": {}}))
    patcher = mock.patch("operating.ops_alarms_timers.TABLE_PATH", path)
    patcher.start()
    test.addCleanup(patcher.stop)


def no_send():
    """The mail send path, made to fail the test if anything builds it."""
    def refuse(*a, **k):
        raise AssertionError("alarms show in the app only: nothing may be sent")
    return mock.patch("integrations.graph_send.ActionSender", refuse)


class CheckWordsTest(unittest.TestCase):
    """12-15 owner: the Reliability page showed raw check strings as titles and one canned
    advice line per area. Each check says its own short title (its label, a unit's own
    Description) and what it measured now; the line is the two joined (one source)."""

    def test_title_and_now_come_from_the_check(self):
        unit = {"name": "unit:plx-suite.service", "state": "breach", "value": 2.0, "unit": "h",
                "detail": "failed: it ended with an error",
                "_about": "PLX nightly full test suite at 01:30 ET"}
        self.assertEqual(ops_alarms.words(unit), ("nightly full test suite at 01:30 ET",
                                                  "plx-suite.service: failed: it ended with an error"))
        bare = dict(unit, _about="")
        self.assertEqual(ops_alarms.words(bare), ("plx-suite.service (system)",
                                                  "failed: it ended with an error"))
        self.assertEqual(ops_alarms.line(bare), "plx-suite.service (system): failed: it ended with an error")
        sp = {"name": "capture_current:sharepoint", "state": "breach", "value": 22, "unit": "",
              "detail": "sharepoint: 208 of 230 libraries current within 6 h; 18 behind"}
        title, now = ops_alarms.words(sp)
        self.assertNotIn("capture_current", title)
        self.assertIn("208 of 230", now)
        self.assertEqual(ops_alarms.line(sp), f"{title}: {now}")
        late = {"name": "delta_last_cycle", "state": "breach", "value": 16, "unit": "min",
                "target": 15, "detail": ""}
        title, now = ops_alarms.words(late)
        self.assertEqual(ops_alarms.line(late), f"{title} {now}")
        self.assertIn("target", now)


class AlarmPassTest(unittest.TestCase):
    def setUp(self) -> None:
        own_interval_table(self)
        self.tmp = tempfile.TemporaryDirectory()
        # the delta's last cycle stays fresh however far the passes below run
        # mail captured 2 min before NOW: fresh past the last pass (+25 min) under the
        # 30-minute mail bound (7909fdfa28), so only what a test breaks opens
        self.root = make_state(Path(self.tmp.name), delta_built="2030-01-02T13:00:00Z",
                               capture="2030-01-02T11:58:00Z")
        (self.root / "search").mkdir()
        (self.root / "search" / "follow.json").write_text(
            json.dumps({"updated_at": "2030-01-02T11:58:00+00:00"}))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_at(self, fake, minutes=0, environ=None):
        with no_send():
            return ops_alarms.run_pass(self.root, now=NOW + timedelta(minutes=minutes),
                                       environ=environ or {}, probes=fake.probes(),
                                       dsn="dbname=x")

    def test_an_autopilot_restart_for_a_new_release_is_not_a_failure(self) -> None:
        """``release_moved`` ends the fast feed on purpose so its restart runs the new
        release; every other restart reason, and a journal that cannot say, still alarms."""
        uid = "plx-autopilot-fast-serve.service"
        system = healthy_units() + [unit(uid, "activating", "auto-restart", NRestarts="42")]
        fake = Fake(system=system)
        key = "unit:" + uid
        fake.journal_text[("system", uid)] = json.dumps(
            {"schema": "plx-autopilot-feed/v1", "feed": "fast", "status": "restart",
             "reason": "release_moved"})
        self.assertNotIn(key, {i["key"] for i in self.run_at(fake)["open"]})
        for text in (json.dumps({"status": "restart", "reason": "env_changed"}),
                     "systemd message only", ""):
            fake.journal_text[("system", uid)] = text
            lines = {i["key"]: i["line"] for i in self.run_at(fake, 5)["open"]}
            self.assertIn("restarting again and again (42 restarts)", lines.get(key, ""), text)

    def test_each_kind_of_stop_opens_an_incident(self) -> None:
        stale = make_state(Path(self.tmp.name) / "stale", delta_built="2030-01-01T20:00:00Z",
                           proactive="2030-01-01T12:00:00Z", capture="2030-01-02T11:58:00Z")
        self.root = stale
        system = healthy_units()
        system[0] = unit("plx-backup.service", "failed", "failed", "exit-code",
                         ExecMainExitTimestamp=f"@{STAMP - 3600}")
        system += [unit("plx-proactive.service", "failed", "failed", "oom-kill",
                        StateChangeTimestamp=f"@{STAMP - 7200}"),
                   unit("plx-proactive.timer", "active", "waiting", UnitFileState="enabled",
                        Unit="plx-proactive.service", NextElapseUSecMonotonic="infinity"),
                   unit("plx-compact.timer", UnitFileState="enabled",
                        Unit="plx-compact.service", NextElapseUSecMonotonic="infinity"),
                   unit("plx-stuck.service", "activating", "start",
                        StateChangeTimestamp=f"@{STAMP - 7 * 3600}"),
                   unit("plx-ignored.service", "failed", "failed", "exit-code")]
        user = [unit("plx-pg-follow.service", "activating", "auto-restart", NRestarts="9")]
        fake = Fake(system=system, user=user, disk_gb=40, pg={
            "max": 200, "clients": 164, "idle": 150, "idle_in_transaction": 2,
            "longest_idle_in_transaction_minutes": 42.0})
        status = self.run_at(fake, environ={"PLX_OPS_IGNORE_UNITS": "plx-ignored.service"})
        opened = {i["key"] for i in status["open"]}
        self.assertEqual(opened, {
            "delta_last_cycle", "proactive_last_pass", "unit:plx-proactive.service",
            "unit:plx-proactive.timer", "unit:plx-compact.timer", "unit:plx-stuck.service",
            "unit:user:plx-pg-follow.service", "backup", "pg_connections",
            "pg_idle_in_transaction", "disk_free"})
        lines = {i["key"]: i["line"] for i in status["open"]}
        self.assertIn("killed: out of memory", lines["unit:plx-proactive.service"])
        self.assertIn("164 of 200", lines["pg_connections"])
        # systemd's result word is said plainly, never "exit-code"
        self.assertIn("last run failed (it ended with an error)", lines["backup"])
        self.assertNotIn("exit-code", lines["backup"])
        self.assertIn("Data refresh (delta) last finished 16 h ago", lines["delta_last_cycle"])
        for i in status["open"]:
            self.assertNotIn("page", i)
        self.assertNotIn("paging", status)
        written = (stale / "ops-alarms" / "status.json").read_text()
        self.assertEqual(json.loads(written)["open"], status["open"])
        # what the owner reads now
        read = ops_alarms.read_status(stale, now=NOW + timedelta(minutes=3))
        self.assertTrue(read["running"])
        self.assertFalse(ops_alarms.read_status(stale, now=NOW + timedelta(minutes=16))
                         ["running"])

    def test_an_incident_shows_until_two_passing_runs_and_nothing_is_paged(self) -> None:
        env = {"PLX_OPS_PAGE_TO": "owner@example.test"}   # an old setting: ignored
        fake = Fake(system=healthy_units() + [
            unit("plx-proactive.service", "failed", "failed", "oom-kill")])
        status = self.run_at(fake, 0, env)
        self.assertEqual([i["key"] for i in status["open"]], ["unit:plx-proactive.service"])
        self.assertIn("out of memory", status["open"][0]["line"])
        self.assertNotIn("owner@example.test", json.dumps(status))
        for minutes in (5, 10):                         # still broken: the same incident
            status = self.run_at(fake, minutes, env)
        self.assertEqual(status["open"][0]["opened_at"], "2030-01-02T12:00:00Z")
        self.assertEqual(status["open"][0]["last_seen_at"], "2030-01-02T12:10:00Z")
        fake.units["system"] = healthy_units()
        status = self.run_at(fake, 15, env)
        self.assertEqual(len(status["open"]), 1)        # one passing run is not recovery
        status = self.run_at(fake, 20, env)
        self.assertEqual(status["open"], [])
        self.assertEqual(status["recovered"][0]["closed_at"], "2030-01-02T12:20:00Z")
        self.assertEqual(set(status["recovered"][0]), {"key", "line", "title", "now", "opened_at",
                                                       "last_seen_at", "closed_at", "level"})
        # breaks again: a new incident
        fake.units["system"] = healthy_units() + [
            unit("plx-proactive.service", "failed", "failed", "exit-code")]
        status = self.run_at(fake, 25, env)
        self.assertEqual(status["open"][0]["opened_at"], "2030-01-02T12:25:00Z")

    def test_a_state_written_while_paging_existed_reads_without_its_pages(self) -> None:
        home = self.root / "ops-alarms"
        home.mkdir()
        (home / "state.json").write_text(json.dumps({"incidents": {"backup": {
            "key": "backup", "line": "Nightly backup: failed", "opened_at":
            "2030-01-02T11:00:00Z", "last_seen_at": "2030-01-02T11:00:00Z", "ok_runs": 0,
            "page": {"status": "dry_run", "missing": ["PLX_OPS_PAGE_TO not set"]}}},
            "recovered": []}))
        status = self.run_at(Fake(), 0)
        self.assertNotIn("PLX_OPS_PAGE_TO", json.dumps(status))
        self.assertEqual(status["open"], [{"key": "backup", "line": "Nightly backup: failed",
                                           "opened_at": "2030-01-02T11:00:00Z",
                                           "last_seen_at": "2030-01-02T11:00:00Z"}])

    def test_unknown_neither_opens_nor_closes(self) -> None:
        fake = Fake(user=[unit("plx-pg-follow.service", "failed", "failed", "exit-code")])
        self.run_at(fake, 0)
        fake.units["user"] = None                        # the user manager cannot answer
        fake.pg_value = ImportError("psycopg")
        for minutes in (5, 10):
            status = self.run_at(fake, minutes)
            self.assertEqual([i["key"] for i in status["open"]],
                             ["unit:user:plx-pg-follow.service"])
        checks = {c["name"]: c["state"] for c in status["checks"]}
        self.assertEqual((checks["units:user"], checks["pg_connections"]),
                         ("unknown", "unknown"))
        # a server refusing the check's connection (too many clients) is itself a breach
        fake.pg_value = RuntimeError("too many clients")
        status = self.run_at(fake, 25)
        self.assertIn("pg_connections", [i["key"] for i in status["open"]])

    def test_failed_postgres_probe_keeps_an_open_idle_incident_open(self) -> None:
        fake = Fake()
        fake.pg_value = {"clients": 5, "max": 100, "idle": 1, "idle_in_transaction": 2,
                         "longest_idle_in_transaction_minutes": 30.0}
        status = self.run_at(fake, 0)
        self.assertIn("pg_idle_in_transaction", [i["key"] for i in status["open"]])
        fake.pg_value = RuntimeError("too many clients")      # two failed probes
        for minutes in (5, 10, 15):
            status = self.run_at(fake, minutes)
        keys = [i["key"] for i in status["open"]]
        self.assertIn("pg_idle_in_transaction", keys)
        self.assertIn("pg_connections", keys)
        # measured healthy twice: both close
        fake.pg_value = {"clients": 5, "max": 100, "idle": 1, "idle_in_transaction": 0}
        for minutes in (20, 25, 30):
            status = self.run_at(fake, minutes)
        self.assertNotIn("pg_idle_in_transaction", [i["key"] for i in status["open"]])

    def test_connections_alarm_at_160_of_200_and_name_who_holds_them(self) -> None:
        """Owner 11-18: the alarm is at 160 (the box reached 187 and 200 of 200 that day)."""
        def pg(clients, holders=None):
            got = {"max": 200, "clients": clients, "idle": clients - 5, "idle_in_transaction": 0,
                   "longest_idle_in_transaction_minutes": None}
            if holders is not None:
                got["holders"] = holders
            return Fake(pg=got)
        self.assertNotIn("pg_connections", {i["key"] for i in self.run_at(pg(159))["open"]})
        status = self.run_at(pg(160, [("plx-search", 90), ("plx-workbench", 40), ("plx-api", 9)]),
                             minutes=5)
        line = {i["key"]: i["line"] for i in status["open"]}["pg_connections"]
        self.assertEqual(line, "Postgres: 160 of 200 connections (155 idle; most: plx-search 90, "
                               "plx-workbench 40, plx-api 9)")

    def test_memory_opens_only_when_low_for_five_minutes(self) -> None:
        fake = Fake(mem_gb=4.0)
        status = self.run_at(fake, 0)
        self.assertNotIn("memory_available", [i["key"] for i in status["open"]])
        fake.mem_gb = 7.0                                # a dip that recovered
        self.run_at(fake, 5)
        fake.mem_gb = 4.0
        status = self.run_at(fake, 10)
        self.assertNotIn("memory_available", [i["key"] for i in status["open"]])
        status = self.run_at(fake, 15)
        self.assertIn("memory_available", [i["key"] for i in status["open"]])

    def test_load_over_twice_the_cores_opens_only_after_ten_minutes(self) -> None:
        # AUDIT3-18 (11-14: load 130-216 on 16 cores, nothing said so): over 32 on every
        # pass for 10 min opens it, high; a dip back under starts the count again.
        fake = Fake()
        fake.load = 40.0
        for minute in (0, 5):
            status = self.run_at(fake, minute)
            self.assertNotIn("load_high", [i["key"] for i in status["open"]])
        fake.load = 20.0                                 # a dip
        self.run_at(fake, 10)
        fake.load = 40.0
        for minute in (15, 20):
            status = self.run_at(fake, minute)
            self.assertNotIn("load_high", [i["key"] for i in status["open"]])
        status = self.run_at(fake, 25)
        (opened,) = [i for i in status["open"] if i["key"] == "load_high"]
        self.assertEqual(opened["line"],
                         "Host overload: load 40/40/40 on 16 cores, over 32 for 10 min")
        from operating import ops_notify
        self.assertEqual(ops_notify.level_for("load_high"), ops_notify.LEVELS["high"])

    def test_memory_under_eight_gb_warns_at_once_naming_the_top_consumers(self) -> None:
        fake = Fake(mem_gb=9.0)
        status = self.run_at(fake, 0)
        self.assertEqual(status["open"], [])
        self.assertEqual(getattr(fake, "consumer_reads", 0), 0)   # read only when short
        fake.mem_gb = 7.5
        status = self.run_at(fake, 5)
        self.assertEqual([i["key"] for i in status["open"]], ["memory_pressure"])
        self.assertEqual(status["open"][0]["line"],
                         "Memory pressure (early warning): 7.5 GB available (warning under "
                         "8 GB); top cgroups: postgresql@17-main.service 12.48 GB, "
                         "tmux-spawn-1.scope 9.5 GB; top processes: python3 -m "
                         "operating.proactive (pid 4242, plx-proactive.service) 16.2 GB")
        # lower for five minutes: the second incident, also naming them
        fake.mem_gb = 4.0
        self.run_at(fake, 10)
        status = self.run_at(fake, 15)
        self.assertEqual(sorted(i["key"] for i in status["open"]),
                         ["memory_available", "memory_pressure"])
        low = next(i for i in status["open"] if i["key"] == "memory_available")
        self.assertIn("under 6 GB for 5 min; top cgroups", low["line"])
        # two runs above 8 GB close both
        fake.mem_gb = 20.0
        self.run_at(fake, 20)
        status = self.run_at(fake, 25)
        self.assertEqual(status["open"], [])
        self.assertEqual(sorted(i["key"] for i in status["recovered"][:2]),
                         ["memory_available", "memory_pressure"])

    def test_the_zfs_arc_above_its_floor_counts_as_available(self) -> None:
        # 12-18: MemAvailable 5.8 GB while the ARC held 12.4 GB (10.3 above c_min); the ARC
        # gives it back on demand, so it is no memory pressure (operating.host_memory)
        fake = Fake(mem_gb=5.0)
        fake.arcstats = ("13 1 0\nname type data\nc_min 4 2147483648\n"
                         "size 4 12884901888\n")
        status = self.run_at(fake, 0)
        self.assertEqual(status["open"], [])
        fake.arcstats = "c_min 4 2147483648\nsize 4 2147483648\n"   # at its floor: nothing more
        status = self.run_at(fake, 5)
        self.assertEqual([i["key"] for i in status["open"]], ["memory_pressure"])
        self.assertIn("5 GB available", status["open"][0]["line"])
        fake.arcstats = "size 4 nonsense\n"                          # unreadable: none counted
        self.assertEqual(ops_alarms._available_gb("MemAvailable: 1048576 kB\n", fake.arcstats), 1.0)

    def test_memory_warning_holds_when_the_consumers_or_meminfo_cannot_be_read(self) -> None:
        fake = Fake(mem_gb=7.0)
        probes = fake.probes()
        probes.consumers = lambda: (_ for _ in ()).throw(PermissionError("cgroup"))
        status = ops_alarms.run_pass(self.root, now=NOW, environ={}, probes=probes,
                                     dsn=None)
        self.assertEqual([i["key"] for i in status["open"]], ["memory_pressure"])
        self.assertIn("top consumers unreadable (PermissionError)", status["open"][0]["line"])
        # meminfo unreadable or without MemAvailable: unknown, neither opens nor closes
        for text in (OSError("proc"), "MemTotal: 1 kB\n"):
            def broken(text=text):
                if isinstance(text, Exception):
                    raise text
                return text
            probes.meminfo = broken
            for minutes in (5, 10):
                status = ops_alarms.run_pass(self.root, now=NOW + timedelta(minutes=minutes),
                                             environ={}, probes=probes, dsn=None)
            got = {c["name"]: c["state"] for c in status["checks"]}
            self.assertEqual((got["memory_pressure"], got["memory_available"]),
                             ("unknown", "unknown"))
            self.assertEqual([i["key"] for i in status["open"]], ["memory_pressure"])

    def test_the_minute_memory_pass_touches_only_memory_incidents(self) -> None:
        env = {}
        fake = Fake(mem_gb=7.0)
        # before any full pass: incidents kept, the status left to the full pass
        early = ops_alarms.run_pass(self.root, now=NOW, environ=env, probes=fake.probes(),
                                    memory_only=True)
        self.assertEqual([i["key"] for i in early["open"]], ["memory_pressure"])
        self.assertFalse((self.root / "ops-alarms" / "status.json").exists())
        fake.units["system"] = healthy_units() + [
            unit("plx-proactive.service", "failed", "failed", "oom-kill")]
        full = self.run_at(fake, 1, env)
        self.assertEqual(sorted(i["key"] for i in full["open"]),
                         ["memory_pressure", "unit:plx-proactive.service"])
        fake.units["system"] = healthy_units()   # fixed, but only a full pass may say so
        fake.mem_gb = 30.0
        for minute in (2, 3, 4):
            ops_alarms.run_pass(self.root, now=NOW + timedelta(minutes=minute), environ=env,
                                probes=fake.probes(), memory_only=True)
        status = ops_alarms.read_status(self.root, now=NOW + timedelta(minutes=4))
        self.assertEqual([i["key"] for i in status["open"]], ["unit:plx-proactive.service"])
        self.assertEqual(status["checked_at"], "2030-01-02T12:01:00Z")   # the full pass's
        self.assertEqual(status["memory_checked_at"], "2030-01-02T12:04:00Z")
        names = [c["name"] for c in status["checks"]]
        self.assertEqual(names.count("memory_pressure"), 1)
        self.assertIn("units:system", names)
        self.assertEqual([i["key"] for i in status["recovered"]], ["memory_pressure"])
        # the full checks stopped: Home still says so whatever the memory pass does
        status = ops_alarms.read_status(self.root, now=NOW + timedelta(minutes=30))
        self.assertFalse(status["running"])
        out = io.StringIO()
        probes = fake.probes()
        with mock.patch.object(ops_alarms, "Probes", lambda: probes), no_send(), \
                redirect_stdout(out):
            code = ops_alarms.main(["memory", "--state-dir", str(self.root)])
        self.assertEqual(code, 0)
        self.assertIn("1 open", out.getvalue())

    def test_sixty_failed_units_are_sixty_incidents(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(n=n):
                fake = Fake(system=healthy_units() + [
                    unit(f"plx-u{i:02d}.service", "failed", "failed", "exit-code")
                    for i in range(n)])
                (self.root / "ops-alarms" / "state.json").unlink(missing_ok=True)
                status = self.run_at(fake, 0)
                keys = [i["key"] for i in status["open"]]
                self.assertEqual(len(keys), n)
                self.assertEqual(len(set(keys)), n)
                self.assertEqual(sorted(keys), [f"unit:plx-u{i:02d}.service"
                                                for i in range(n)])

    def test_a_service_that_exited_cleanly_and_a_long_delta_cycle_are_stops(self) -> None:
        """An enabled long-running service that is not running stopped (exit 0 never
        restarts under Restart=on-failure); an enabled oneshot that is idle did not. The
        delta's cycle is read from systemd against its own, shorter bound."""
        system = healthy_units()[:3] + [
            unit("plx-caddy.service", UnitFileState="enabled", Type="simple",
                 StateChangeTimestamp=f"@{STAMP - 5 * 3600}"),
            unit("plx-web.service", UnitFileState="enabled", Type="simple",
                 StateChangeTimestamp=f"@{STAMP - 120}"),
            unit("plx-api.service", "active", "running", UnitFileState="enabled",
                 Type="simple"),
            unit("plx-suite.service", UnitFileState="enabled", Type="oneshot"),
            unit("plx-quiet.service", UnitFileState="disabled", Type="simple"),
            unit("plx-delta.service", "activating", "start", Type="oneshot",
                 StateChangeTimestamp=f"@{STAMP - 3 * 3600}"),
            unit("plx-search-follow.service", "activating", "start", Type="oneshot",
                 StateChangeTimestamp=f"@{STAMP - 3 * 3600}")]
        status = self.run_at(Fake(system=system))
        lines = {i["key"]: i["line"] for i in status["open"]}
        self.assertEqual(set(lines), {"unit:plx-caddy.service", "unit:plx-web.service",
                                      "unit:plx-delta.service"})
        self.assertIn("switched on but not running for 5 h (it ended normally",
                      lines["unit:plx-caddy.service"])
        # minutes, not "for 0 h"
        self.assertIn("switched on but not running for under an hour (it ended normally",
                      lines["unit:plx-web.service"])
        self.assertIn("still starting after 3 h", lines["unit:plx-delta.service"])

    def test_a_job_within_its_own_start_timeout_is_not_still_starting(self) -> None:
        """12-11: the rate-limited off-box copy (TimeoutStartSec 22 h, 439 KiB/s) read "still
        starting after 7 h" while it uploaded the day's dump. A unit is starting too long
        past its own longer start timeout only; one without a longer one keeps the generic
        bound."""
        system = healthy_units()[:3] + [
            unit("plx-offbox-restic.service", "activating", "start", Type="oneshot",
                 TimeoutStartUSec="22h", StateChangeTimestamp=f"@{STAMP - 7 * 3600}"),
            unit("plx-copy-late.service", "activating", "start", Type="oneshot",
                 TimeoutStartUSec="22h", StateChangeTimestamp=f"@{STAMP - 23 * 3600}"),
            unit("plx-plain.service", "activating", "start", Type="oneshot",
                 TimeoutStartUSec="45min", StateChangeTimestamp=f"@{STAMP - 7 * 3600}"),
            unit("plx-unbounded.service", "activating", "start", Type="oneshot",
                 TimeoutStartUSec="infinity", StateChangeTimestamp=f"@{STAMP - 7 * 3600}")]
        lines = {i["key"]: i["line"] for i in self.run_at(Fake(system=system))["open"]}
        self.assertNotIn("unit:plx-offbox-restic.service", lines)
        self.assertIn("still starting after 23 h", lines["unit:plx-copy-late.service"])
        self.assertIn("still starting after 7 h", lines["unit:plx-plain.service"])
        self.assertIn("still starting after 7 h", lines["unit:plx-unbounded.service"])

    def test_the_capture_service_says_it_stopped_and_why(self) -> None:
        """Capture ended on low disk (exit 0): one incident naming the reason, the free
        space and who restarts it, never a second one for its unit; switched off on
        purpose: still an incident, naming who, why and until when; started again: it
        recovers. The Home line says the same."""
        health = self.root / "host" / "serve-health.json"
        off = self.root / "host" / ops_health.CAPTURE_OFF_FILE
        health.write_text(json.dumps({"schema": "plx-serve-health/v1",
                                      "started_at": "2030-01-02T08:00:00Z", "failures": [],
                                      "stop": {"at": "2030-01-02T10:00:00Z",
                                               "reason": "low_disk",
                                               "free_bytes": 3 * GB}}))
        system = healthy_units() + [unit("plx-ingest.service", UnitFileState="enabled",
                                         Type="simple")]
        status = self.run_at(Fake(system=system))
        lines = {i["key"]: i["line"] for i in status["open"]}
        self.assertNotIn("unit:plx-ingest.service", lines)
        self.assertEqual(lines["ingest_service"],
                         "Capture service: stopped on low disk at 2030-01-02T10:00:00Z, "
                         "3 GB free; the ingest keeper restarts it once the disk has room "
                         "again (2 h ago)")
        home = ops_health.capture_alarm(ops_health.collect(self.root, now=NOW, environ={},
                                                            include_api=False))
        # the Home line every reader sees says capture is not running, never why or who
        self.assertEqual(home["line"], "capture service not running")
        off.write_text(json.dumps({"since": "2030-01-02T10:30:00Z", "by": "operator",
                                   "reason": "held for the delta catch-up",
                                   "until": "2030-01-02T18:00:00Z"}))
        lines = {i["key"]: i["line"] for i in self.run_at(Fake(system=system), 5)["open"]}
        home = ops_health.capture_alarm(ops_health.collect(self.root, now=NOW, environ={},
                                                            include_api=False))
        self.assertNotIn("operator", home["line"])
        self.assertNotIn("catch-up", home["line"])
        self.assertIn("off on purpose since 2030-01-02T10:30:00Z (operator): held for "
                      "the delta catch-up; until 2030-01-02T18:00:00Z",
                      lines["ingest_service"])
        # an unreadable off record is no record: the stop still shows with its reason
        off.write_text("{not json")
        lines = {i["key"]: i["line"] for i in self.run_at(Fake(system=system), 10)["open"]}
        self.assertIn("stopped on low disk", lines["ingest_service"])
        # a stop that is not low disk: nothing restarts it, and it says so
        held = json.loads(health.read_text())
        held["stop"]["reason"] = "stopped"
        health.write_text(json.dumps(held))
        lines = {i["key"]: i["line"] for i in self.run_at(Fake(system=system), 15)["open"]}
        self.assertIn("(stopped), 3 GB free; nothing restarts it", lines["ingest_service"])
        # started after the stop: recovers after two passing runs
        off.unlink()
        held["started_at"] = "2030-01-02T12:10:00Z"
        health.write_text(json.dumps(held))
        running = healthy_units() + [unit("plx-ingest.service", "active", "running",
                                          UnitFileState="enabled", Type="simple")]
        self.run_at(Fake(system=running), 20)
        status = self.run_at(Fake(system=running), 25)
        self.assertNotIn("ingest_service", {i["key"] for i in status["open"]})
        self.assertIn("ingest_service", {i["key"] for i in status["recovered"]})
        # the service ended with no stop record (killed): its unit names it
        held.pop("stop")
        health.write_text(json.dumps(held))
        status = self.run_at(Fake(system=system), 30)
        self.assertIn("unit:plx-ingest.service", {i["key"] for i in status["open"]})

    def test_backups_too_old_or_never_run(self) -> None:
        t = ops_health.targets({})
        units = [unit("plx-backup.service", ExecMainExitTimestamp=f"@{STAMP - 40 * 3600}"),
                 unit("plx-restore-test.service")]
        found = {c["name"]: c for c in ops_alarms.backup_checks(units, NOW, t)}
        self.assertEqual(found["backup"]["state"], "breach")
        self.assertEqual(found["restore_test"]["state"], "unknown")   # none since boot
        self.assertEqual(ops_alarms.backup_checks([], NOW, t)[0]["detail"], "not installed")

    def test_model_spend_is_read_only_from_the_usage_directory_the_probes_name(self) -> None:
        """12-11: every fixture pass read the host's live usage meter (the default directory,
        a 3.6 GB day file) and a live spend spike opened ``model_spend`` in a fixture test.
        A pass reads model spend from ``Probes.usage_dir`` alone; ``main`` names the meter's."""
        from operating import usage_report
        from operating.tests.test_ops_alarms_spend import line
        usage = Path(self.tmp.name) / "usage"
        usage.mkdir()
        (usage / f"usage-{NOW:%Y%m%d}.jsonl").write_text(
            line("plx-new-thing", NOW - timedelta(minutes=30), 23.55))
        fake = Fake()
        with mock.patch.object(usage_report, "DEFAULT_DIR", str(usage)):   # the "host" meter
            status = self.run_at(fake)
            self.assertNotIn("model_spend", [c["name"] for c in status["checks"]])
            probes = fake.probes()
            probes.usage_dir = usage
            with no_send():
                status = ops_alarms.run_pass(self.root, now=NOW, environ={}, probes=probes,
                                             dsn="dbname=x")
            spend = [c for c in status["checks"] if c["name"] == "model_spend"]
            self.assertEqual([c["state"] for c in spend], ["breach"])
            self.assertIn("model_spend", [i["key"] for i in status["open"]])
            for env, want in (({}, usage), ({"PLX_USAGE_DIR": "/elsewhere"}, Path("/elsewhere"))):
                probes = fake.probes()
                with mock.patch.object(ops_alarms, "Probes", lambda: probes), \
                        mock.patch.object(ops_alarms, "run_pass", return_value={"skipped": "x"}), \
                        mock.patch.dict(os.environ, env), redirect_stdout(io.StringIO()):
                    if not env:
                        os.environ.pop("PLX_USAGE_DIR", None)
                    self.assertEqual(ops_alarms.main(["run", "--state-dir", str(self.root)]), 0)
                self.assertEqual(probes.usage_dir, want)

    def test_the_command_exits_zero_on_a_breach_and_two_without_a_state_dir(self) -> None:
        fake = Fake(system=healthy_units() + [
            unit("plx-proactive.service", "failed", "failed", "oom-kill")])
        out = io.StringIO()
        probes = fake.probes()
        with mock.patch.object(ops_alarms, "Probes", lambda: probes), no_send(), \
                mock.patch.dict(os.environ, {"PLX_OPS_PAGE_TO": "owner@example.test"}), \
                redirect_stdout(out):
            code = ops_alarms.main(["run", "--state-dir", str(self.root), "--pg-dsn", ""])
        self.assertEqual(code, 0)   # the banner and /ops are the alarm, not the unit
        self.assertIn("OPEN    plx-proactive.service (system): killed: out of memory\n",
                      out.getvalue())
        self.assertEqual(ops_alarms.main(["run", "--state-dir", str(self.root / "no")]), 2)


class DeltaCycleAlarmsTest(unittest.TestCase):
    """``delta_apply_cost`` and ``delta_backlog`` from the delta's ``cycles.jsonl`` (11-15:
    the apply ran 24-32 ms per record against 2-7 ms on 11-12, and a 500k backlog sat for
    hours, both unnoticed)."""

    setUp, tearDown, run_at = AlarmPassTest.setUp, AlarmPassTest.tearDown, AlarmPassTest.run_at

    def cycles(self, *records, junk=False):
        path = self.root / "projection" / "delta" / "cycles.jsonl"
        lines = [json.dumps(r) for r in records]
        if junk:
            lines[1:1] = ["{torn", json.dumps(["not", "a", "record"]),
                          json.dumps({"command": "compact", "owned": 1})]
        path.write_text("\n".join(lines) + "\n")

    @staticmethod
    def run_record(hours_before, owned, seconds, deferred=None, applied=True, rows=None,
                   beside=(), side=0.0, lock_wait=0.0):
        """A cycle line as ``ontology.delta`` writes it: ``seconds`` the apply's row parts
        (``apply_measure``'s ``row_seconds``) over ``rows`` compared (default 1,000 a
        record, so its ms per 1,000 rows reads as ms per record); ``side`` the per-cycle
        work after the layers (whole-store steps, bare mentions), never per row."""
        at = (NOW - timedelta(hours=hours_before)).strftime("%Y-%m-%dT%H:%M:%SZ")
        number = isinstance(seconds, (int, float)) and isinstance(owned, int)
        rows = (owned * 1000 if number else owned) if rows is None else rows
        parts = {"keyed": seconds / 4, "values": seconds / 2, "links": seconds / 4,
                 "text": 0.0, "lock_wait": lock_wait, "facts": 3.0} if number else seconds
        measure = {"measured": True, "rows": rows, "row_seconds": seconds,
                   "lock_wait": lock_wait, "beside": list(beside), "seconds": parts}
        record = {"command": "run", "started_at": at, "owned": owned,
                  "seconds": {"postgres": seconds + side + lock_wait if number else seconds,
                              "bare_mentions": side},
                  "postgres": {"applied": applied, "apply": measure,
                               "whole_steps": {"seconds": side}}}
        if deferred is not None:
            record["deferred"] = deferred
        return record

    def opened(self, fake, minutes=0):
        status = self.run_at(fake, minutes)
        return {i["key"]: i["line"] for i in status["open"]}

    def test_two_cycles_over_twice_the_best_open_it_and_one_does_not(self) -> None:
        r = self.run_record
        best = [r(30, 700_000, 1400.0, {}), r(20, 100_000, 300.0, {})]   # 2 ms, 3 ms
        small = r(6, 5_000, 4000.0, {})        # fixed costs: never counted
        old = r(24 * 20, 900_000, 90.0, {})    # 0.1 ms, out of the window
        failed = r(5, 80_000, 9000.0, {}, applied=False)
        self.cycles(old, *best, small, failed, r(4, 75_000, 2400.0, {}), junk=True)
        self.assertNotIn("delta_apply_cost", self.opened(Fake()), "one slow cycle only")
        self.cycles(old, *best, small, failed, r(4, 75_000, 2400.0, {}),
                    r(2, 780_000, 25_000.0, {}), junk=True)
        lines = self.opened(Fake(), 5)
        self.assertIn("delta_apply_cost", lines)
        self.assertIn("32.0 then 32.1 ms per 1,000 rows", lines["delta_apply_cost"])
        self.assertIn("best 2.0 of 14 days", lines["delta_apply_cost"])
        # where the time went, said: the rows, the biggest parts, the lock wait
        self.assertIn("780,000,000 rows; values 12500 s, keyed 6250 s, links 6250 s",
                      lines["delta_apply_cost"])
        self.assertIn("lock wait 0 s", lines["delta_apply_cost"])
        # back under twice the best: closes after two passing runs
        self.cycles(old, *best, r(1, 700_000, 2100.0, {}), r(0.5, 700_000, 2000.0, {}))
        self.run_at(Fake(), 10)
        status = self.run_at(Fake(), 15)
        self.assertNotIn("delta_apply_cost", {i["key"] for i in status["open"]})

    def test_waiting_records_past_their_bound_open_an_incident_through_the_pass(self) -> None:
        # the delta's cycle line carries ``awaited`` (ontology.delta keeps it, 12-01)
        from operating import ops_alarms_delta as od
        record = self.run_record(1, 10, 5.0, {})
        record["awaited"] = {"records": od.AWAITED_RECORDS_MAX + 1, "targets": 9,
                             "checked": 9, "arrived": 0,
                             "oldest": (NOW - timedelta(hours=3)).isoformat(),
                             "expired": {"records": 4, "waits": 4, "by_type": {"Product": 4}}}
        self.cycles(record)
        lines = self.opened(Fake())
        self.assertIn("delta_awaited:records", lines)
        self.assertIn("Records waiting on a missing object", lines["delta_awaited:records"])
        self.assertNotIn("delta_awaited:oldest", lines)

    def test_the_cost_is_per_row_compared_never_per_record_of_another_mix(self) -> None:
        # 12-15 live: a Teams cycle (53 rows a record, 8.8 ms a record) was the "best"; two
        # Portal/BC catch-ups (448 and 428 rows a record) read 64.4 and 67.1 ms a record,
        # "over 2x", at 0.09-0.18 ms a row like the Teams ones. Per row they are alike.
        r = self.run_record
        teams = [r(30, 20_444, 179.3 - 33, rows=1_077_722),
                 r(20, 20_355, 183.1 - 53, rows=743_984)]
        portal = [r(4, 12_130, 748.0 - 259, rows=5_435_418),
                  r(2, 10_246, 642.0 - 44, rows=4_391_106)]
        self.cycles(*teams, *portal)
        self.assertNotIn("delta_apply_cost", self.opened(Fake()))
        found = {c["name"]: c for c in ops_alarms.delta_cycle_checks(
            self.root, NOW, ops_health.targets({}))}
        self.assertEqual(found["delta_apply_cost"]["state"], "ok")
        self.assertEqual(found["delta_apply_cost"]["unit"], "ms per 1,000 rows")

    def test_per_cycle_work_and_lock_waits_are_said_never_counted_per_row(self) -> None:
        # the whole-store steps, the bare mentions refresh and a wait for the follower's or a
        # fold's lock do not grow with the rows; a slow apply's line says them and who ran
        # beside it (12-14/15: both slow catch-ups ran inside plx-business-views runs)
        r = self.run_record
        best = [r(30, 700_000, 1400.0), r(20, 100_000, 300.0)]           # 2, 3 ms
        busy = [r(4, 100_000, 300.0, side=900.0, lock_wait=600.0),
                r(2, 100_000, 300.0, side=900.0, lock_wait=600.0)]        # still 3 ms
        self.cycles(*best, *busy)
        self.assertNotIn("delta_apply_cost", self.opened(Fake()))
        slow = [r(4, 100_000, 900.0, beside=["plx-business-views", "plx-api"], lock_wait=12.0),
                r(2, 100_000, 800.0, beside=["plx-business-views"], lock_wait=7.0)]
        self.cycles(*best, *slow)
        line = self.opened(Fake(), 5)["delta_apply_cost"]
        self.assertIn("9.0 then 8.0 ms per 1,000 rows", line)
        self.assertIn("lock wait 7 s; beside plx-business-views", line)

    def test_a_cycle_whose_apply_measured_nothing_is_never_compared(self) -> None:
        # cycles of the code before the apply timed its parts (no ``apply``), a failed or
        # yielded apply, or a measure that is not numbers: not comparable, never a pass
        r = self.run_record
        older = [r(30, 700_000, 1400.0), r(20, 100_000, 300.0), r(10, 100_000, 300.0)]
        for record in older:
            del record["postgres"]["apply"]
        odd = r(2, 100_000, 300.0)
        odd["postgres"]["apply"].update(rows="many")
        unmeasured = r(1, 100_000, 300.0)
        unmeasured["postgres"]["apply"]["measured"] = False
        self.cycles(*older, odd, unmeasured)
        found = {c["name"]: c for c in ops_alarms.delta_cycle_checks(
            self.root, NOW, ops_health.targets({}))}
        self.assertEqual(found["delta_apply_cost"]["state"], "unknown")
        self.assertIn("0 applied cycles of 10,000+ records in the window measured per row",
                      found["delta_apply_cost"]["detail"])

    def test_unknown_for_days_while_large_cycles_apply_opens_a_warning(self) -> None:
        # nothing goes stale silently: large cycles of the measuring code keep applying, yet
        # fewer than three measured their apply per row (measured nothing, or too few)
        r = self.run_record
        empty = [r(h, 100_000, 300.0) for h in (24 * 4, 24 * 2, 5)]
        for record in empty:
            record["postgres"]["apply"]["measured"] = False
        two = [r(24 * 4, 100_000, 300.0), r(5, 100_000, 300.0)]
        for case in (empty, two):
            self.cycles(*case)
            found = {c["name"]: c for c in ops_alarms.delta_cycle_checks(
                self.root, NOW, ops_health.targets({}))}["delta_apply_cost"]
            self.assertEqual((found["state"], found.get("level")), ("breach", "warning"))
            self.assertIn("unknown for over 3 days", found["detail"])
            self.assertIn(f"{len(case)} large cycles applied since", found["detail"])
        status = self.run_at(Fake())
        opened = {i["key"]: i for i in status["open"]}
        self.assertIn("unknown for over 3 days", opened["delta_apply_cost"]["line"])
        # under three days, or only cycles of the code before the apply measured itself (no
        # ``apply``: the day it lands): unknown, no warning
        older = [r(h, 100_000, 300.0) for h in (24 * 10, 24 * 6, 24 * 4)]
        for record in older:
            del record["postgres"]["apply"]
        for case in ([r(24 * 2, 100_000, 300.0), r(5, 100_000, 300.0)], older):
            self.cycles(*case)
            found = {c["name"]: c for c in ops_alarms.delta_cycle_checks(
                self.root, NOW, ops_health.targets({}))}["delta_apply_cost"]
            self.assertEqual(found["state"], "unknown")
            self.assertNotIn("level", found)

    def test_a_reading_older_than_a_day_is_unknown_never_the_apply_now(self) -> None:
        # 11-17 live: two catch-up cycles of 11-16 (7.9 then 40.2 ms) kept it in breach a
        # day on, no cycle of 10,000+ records having run since
        r = self.run_record
        best = [r(60, 700_000, 1400.0, {}), r(50, 100_000, 300.0, {})]   # 2 ms, 3 ms
        slow = [r(30, 146_215, 1155.0, {}), r(25, 18_701, 752.0, {})]    # 7.9, 40.2 ms
        small = [r(1, 150, 40.0, {}), r(0.5, 20, 21.0, {})]   # fixed costs: never counted
        self.cycles(*best, *slow, *small)
        found = {c["name"]: c for c in ops_alarms.delta_cycle_checks(
            self.root, NOW, ops_health.targets({}))}
        self.assertEqual(found["delta_apply_cost"]["state"], "unknown")
        self.assertIn("then 7.9 and 40.2 ms per 1,000 rows", found["delta_apply_cost"]["detail"])
        self.assertIn("no applied cycle of 10,000+ records since",
                      found["delta_apply_cost"]["detail"])
        self.assertNotIn("delta_apply_cost", self.opened(Fake()))
        # the same two inside the day still breach
        self.cycles(*best, r(5, 146_215, 1155.0, {}), r(1, 18_701, 752.0, {}), *small)
        self.assertIn("7.9 then 40.2 ms per 1,000 rows",
                      self.opened(Fake(), 5)["delta_apply_cost"])

    def test_too_few_cycles_say_nothing_and_unknown_inputs_never_pass(self) -> None:
        checks = ops_alarms.delta_cycle_checks(self.root, NOW, ops_health.targets({}))
        self.assertEqual(checks, [], "no cycle file: no delta here")
        self.cycles(self.run_record(2, 50_000, "slow", {"mail": "many"}),
                    {"command": "run", "started_at": "garbage", "owned": True,
                     "seconds": [], "postgres": "yes", "deferred": []})
        found = {c["name"]: c for c in ops_alarms.delta_cycle_checks(
            self.root, NOW, ops_health.targets({}))}
        self.assertEqual(found["delta_apply_cost"]["state"], "unknown")
        self.assertEqual(found["delta_backlog"]["state"], "unknown", "no count deferred")

    def test_a_backlog_carried_past_an_hour_opens_until_a_cycle_clears_it(self) -> None:
        r = self.run_record
        self.cycles(r(3, 20_000, 100.0, {}), r(0.9, 20_000, 100.0, {"graph_mail": 10}),
                    r(0.5, 0, 0, None), r(0.2, 20_000, 100.0, {"graph_mail": 4, "bc": 1}))
        self.assertNotIn("delta_backlog", self.opened(Fake()), "54 minutes")
        lines = self.opened(Fake(), 10)
        self.assertIn("delta_backlog", lines)
        self.assertIn("5 records deferred", lines["delta_backlog"])
        self.cycles(r(3, 20_000, 100.0, {}), r(0.9, 20_000, 100.0, {"graph_mail": 10}),
                    r(0.1, 20_000, 100.0, {"graph_mail": 0}))
        self.run_at(Fake(), 15)
        status = self.run_at(Fake(), 20)
        self.assertNotIn("delta_backlog", {i["key"] for i in status["open"]})

    def test_a_cycle_that_followed_everything_writes_null_deferred_and_clears_it(self) -> None:
        # the delta's real record shape (ontology.delta: ``deferred`` only when the cap cut
        # the cycle, null otherwise); 11-16: 670 deferred at 12:35 AM, all followed at
        # 2:46 AM, still paged "waiting since 25 h" at 1 PM
        def cycle(hours_before, followed, deferred, **extra):
            record = self.run_record(hours_before, 20_000, 100.0)
            record.update(followed=followed, deferred=deferred, **extra)
            return record
        backlog = [cycle(26, {"sharepoint": 31_009}, {"sharepoint": 27_400}),
                   cycle(13, {"sharepoint": 31_009}, {"sharepoint": 670})]
        refused = {"command": "run", "started_at": "2030-01-02T11:00:00Z",
                   "status": "postgres_behind", "followed": None, "deferred": None}
        errored = {"started_at": "2030-01-02T11:10:00Z", "error": "Boom: x"}
        skipped = {"command": "run", "skipped": "already_running",
                   "started_at": "2030-01-02T11:20:00Z"}
        self.cycles(*backlog, refused, skipped)
        lines = self.opened(Fake())
        self.assertIn("670 records deferred", lines["delta_backlog"],
                      "a refused or skipped cycle says nothing: the backlog stays")
        # a cycle under the cap whose counts are no numbers says nothing either
        self.cycles(*backlog, cycle(11, {"sharepoint": "lots"}, None), errored)
        self.assertIn("delta_backlog", self.opened(Fake(), 5))
        self.cycles(*backlog, cycle(11, {"sharepoint": 5_251, "bc": 0}, None), refused)
        self.run_at(Fake(), 10)
        status = self.run_at(Fake(), 15)
        self.assertNotIn("delta_backlog", {i["key"] for i in status["open"]})
        check = {c["name"]: c for c in ops_alarms.delta_cycle_checks(
            self.root, NOW, ops_health.targets({}))}["delta_backlog"]
        self.assertEqual((check["state"], check["value"]), ("ok", 0))

    def test_a_whole_store_step_failing_after_the_layers_opens_a_high_incident(self) -> None:
        """11-18: the person links, whole steps and people
        directory runs after the layers report ``{"error": ...}`` and the cycle stays
        green; until one succeeds new mail gets no person links. Each failure opens a high
        incident naming the step, held while it keeps failing, recovered by a success."""
        def cycle(hours, **steps):
            record = self.run_record(hours, 10, 1.0, {})
            record["postgres"].update(steps)
            return record
        bad = {"error": "Refused: exclusion_unavailable"}
        good = {"mode": "incremental", "links": {"added": 3}}
        self.cycles(cycle(5, person_links={"pending": False}, whole_steps={"pending": False}))
        self.assertFalse([k for k in self.opened(Fake()) if k.startswith("delta_step_failed")])
        self.cycles(cycle(5, person_links=good), cycle(4, person_links=bad),
                    cycle(3, person_links=bad, whole_steps={"pending": False},
                          people_directory=bad), {"command": "run", "error": "torn cycle"})
        status = self.run_at(Fake(), 5)
        opened = {i["key"]: i for i in status["open"]}
        self.assertEqual(opened["delta_step_failed:person_links"]["level"], "high")
        self.assertIn("2 cycle(s) in a row", opened["delta_step_failed:person_links"]["line"])
        self.assertIn("exclusion_unavailable", opened["delta_step_failed:person_links"]["line"])
        self.assertIn("delta_step_failed:people_directory", opened)
        self.assertNotIn("delta_step_failed:whole_steps", opened)
        self.cycles(cycle(4, person_links=bad), cycle(2, person_links=good,
                                                      people_directory={"pending": False}))
        self.run_at(Fake(), 10)
        status = self.run_at(Fake(), 15)
        self.assertFalse([i["key"] for i in status["open"]
                          if i["key"].startswith("delta_step_failed")], status["open"])


class MemoryConsumersTest(unittest.TestCase):
    """The top consumers read from a made-up /proc and cgroup tree."""

    def build(self, root: Path, n: int) -> tuple[Path, Path]:
        cg, proc = root / "cg", root / "proc"
        mib = 1024 ** 2

        def group(rel, anon, shmem=0, file=0):
            d = cg / rel
            d.mkdir(parents=True, exist_ok=True)
            (d / "memory.stat").write_text(
                f"anon {anon * mib}\nfile {file * mib}\nshmem {shmem * mib}\n")
        group("system.slice", 9000, file=40000)   # a parent: never ranked itself
        group("system.slice/postgresql@17-main.service", 100, shmem=3000, file=30000)
        group("system.slice/plx-cache.service", 10, file=50000)   # page cache: given back
        group("user.slice/u/tmux-spawn-1.scope", 5000)
        (cg / "user.slice" / "u" / "tmux-spawn-1.scope" / "memory.stat").chmod(0)
        for i in range(n):
            d = proc / str(1000 + i)
            d.mkdir(parents=True)
            (d / "status").write_text(f"Name:\tx\nVmRSS:\t{(i + 1) * 2048} kB\n"
                                      f"RssAnon:\t{(i + 1) * 1024} kB\n")
            (d / "comm").write_text("python3\n")
            argv = ["python3", "-m", "operating.proactive", "--password", "s3cret"]
            (d / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
            (d / "cgroup").write_text("0::/system.slice/plx-proactive.service\n")
        (proc / "self").mkdir(parents=True, exist_ok=True)
        (proc / "999").mkdir()                    # vanished mid-read: skipped
        return proc, cg

    def test_leaf_groups_and_processes_by_memory_reclaim_cannot_free(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(n=n), tempfile.TemporaryDirectory() as tmp:
                proc, cg = self.build(Path(tmp), n)
                found = ops_alarms.memory_consumers(proc, cg)
                text = ops_alarms.consumers_text(found)
                names = [g["name"] for g in found["cgroups"]]
                if os.geteuid() != 0:   # root reads a mode-0 file
                    self.assertEqual(names, ["postgresql@17-main.service",
                                             "plx-cache.service"])
                else:   # so the unreadable 5000 MiB scope ranks first
                    self.assertEqual(names, ["tmux-spawn-1.scope", "postgresql@17-main.service",
                                             "plx-cache.service"])
                self.assertNotIn("system.slice", names)
                pg = names.index("postgresql@17-main.service")
                self.assertEqual(found["cgroups"][pg]["gb"], round(3100 / 1024, 2))
                pids = [p["pid"] for p in found["processes"]]
                self.assertEqual(pids, [999 + n - k for k in range(min(n, 3))])
                self.assertEqual(found["processes"][0]["gb"], round(n / 1024, 2))
                self.assertEqual(found["processes"][0]["cgroup"], "plx-proactive.service")
                self.assertIn("python3 -m operating.proactive (pid", text)
                self.assertNotIn("s3cret", text)
                self.assertNotIn("password", text)

    def test_nothing_readable_is_said_so(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            found = ops_alarms.memory_consumers(Path(tmp) / "none", Path(tmp) / "none")
        self.assertEqual(found, {"cgroups": [], "processes": []})
        self.assertEqual(ops_alarms.consumers_text(found), "top consumers unreadable")


class CarriedSourcesTest(unittest.TestCase):
    """Sage and FileMaker (Portal mirror lineages) and calendar and Planner (meetings run
    kinds) each have their own age, bounded by their carrier's."""

    def test_each_carried_source_breaches_on_its_own(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = make_state(Path(tmp))
            conn = sqlite3.connect(root / "host" / "host.sqlite")
            conn.executemany("INSERT INTO source_state VALUES (?, ?, NULL, 1)",
                             [("portal", "2030-01-02T11:00:00Z"),
                              ("meetings", "2030-01-02T11:00:00Z")])
            conn.commit()
            conn.close()
            mirror = root / ops_health.MIRROR_PATH
            mirror.parent.mkdir(parents=True)
            conn = sqlite3.connect(mirror)
            conn.execute("CREATE TABLE relation_state (relation TEXT, last_refresh_at TEXT)")
            conn.executemany("INSERT INTO relation_state VALUES (?, ?)", [
                ("sage.oe_order_header", "2030-01-02T11:30:00Z"),
                ("public.order_entry", "2030-01-01T00:00:00Z"),        # FileMaker bronze
                ("public.app_sales_order", "2030-01-02T11:59:00Z")])   # the Portal's own
            conn.commit()
            conn.close()
            meetings = root / "meetings-capture" / "capture.db"
            meetings.parent.mkdir()
            conn = sqlite3.connect(meetings)
            conn.execute("CREATE TABLE runs (kind TEXT, state TEXT, finished_at TEXT)")
            conn.executemany("INSERT INTO runs VALUES (?, ?, ?)", [
                ("calendar_event", "complete", "2030-01-02T11:50:00Z"),
                ("planner_task", "complete", "2029-12-30T00:00:00Z"),
                ("planner_task", "in_progress", None)])
            conn.commit()
            conn.close()
            report = ops_health.collect(root, now=NOW, environ={}, include_api=False)
            got = {c["name"]: c["state"] for c in report["checks"]}
            self.assertEqual({k: got[k] for k in ("capture:sage", "capture:filemaker",
                                                  "capture:calendar", "capture:planner")},
                             {"capture:sage": "ok", "capture:filemaker": "breach",
                              "capture:calendar": "ok", "capture:planner": "breach"})
            alarm = ops_health.capture_alarm(report)
            self.assertIn("filemaker", alarm["stalled"])


class OpsStatusRouteTest(unittest.TestCase):
    def test_the_owner_and_the_team_readers_read_the_alarms_and_no_one_else(self) -> None:
        own_interval_table(self)
        from fastapi.testclient import TestClient
        from operating.session_identity import CHANNEL_CONSOLE, fixture_session
        from operator_api.app import create_app
        from operator_api.auth import DevAuth
        from operator_api.mock import MockBackend

        class Owned(MockBackend):
            owner = False

            def _is_owner(self, reader):
                return self.owner

        def client_for(backend, email):
            session = fixture_session("plx", ["staff:demo"], channel=CHANNEL_CONSOLE,
                                      subject_email=email)
            client = TestClient(create_app(backend, DevAuth(lambda: session, mode="mock"),
                                           secure_cookie=False))
            self.assertEqual(client.get("/api/ops/status").status_code, 401)
            client.post("/api/auth/dev-login", json={})
            return client

        with tempfile.TemporaryDirectory() as tmp:
            root = make_state(Path(tmp))
            fake = Fake(system=healthy_units() + [
                unit("plx-proactive.service", "failed", "failed", "oom-kill")])
            with no_send():
                ops_alarms.run_pass(root, environ={}, probes=fake.probes(), dsn=None)
            from operating.jobq import status as jobq_status
            jobq_status.write_snapshot(root, {
                "depth": {"tests": 2}, "queued": 2, "last_hour": {"refused": 3},
                "memory": {"available_mb": 9000, "promised_mb": 4000, "floor_mb": 4096,
                           "headroom_mb": 904}, "cpu_budget": 32,
                "running": [{"id": 7, "class": "search-follow", "unit": "plx-search-follow.service",
                             "state": "running", "mem_mb": 8192, "command": "secret argv"}],
                "waiting": [{"id": 8, "class": "tests", "refusals": 3,
                             "last_refusal": "memory: ...", "env": "PLX_X=1"}],
                "dead": [], "recent": [], "unmanaged": []})
            cases = [  # backend, owner?, PLX_TEAM_VIEW_READERS, reads?
                (MockBackend, False, "", False),           # no Refused
                (Owned, False, "", False),
                (Owned, False, "someone@example.test", False),
                (MockBackend, False, " Vince@Example.test ,x@example.test", True),
                (Owned, False, "vince@example.test", True),
                (Owned, True, "", True)]
            for backend_type, owner, named, reads in cases:
                with self.subTest(backend=backend_type.__name__, owner=owner, named=named), \
                        mock.patch.dict(os.environ, {"PLX_TEAM_VIEW_READERS": named}):
                    backend = backend_type()
                    backend.state_dir, backend.owner = root, owner
                    client = client_for(backend, "vince@example.test")
                    found = client.get("/api/ops/status", headers={"X-Owner": "1"})
                    self.assertEqual(client.get("/api/me").json()["ops_reader"], reads)
                    if not reads:
                        self.assertEqual(found.status_code, 403)
                        self.assertNotIn("plx-proactive", found.text)
                        self.assertNotIn("search-follow", found.text)
                        continue
                    body = found.json()
                    self.assertTrue(body["running"])
                    self.assertEqual([i["key"] for i in body["open"]],
                                     ["unit:plx-proactive.service"])
                    self.assertNotIn("paging", body)
                    queue = body["queue"]
                    self.assertTrue(queue["fresh"])
                    self.assertEqual([j["class"] for j in queue["running"]], ["search-follow"])
                    self.assertEqual(queue["waiting"][0]["refusals"], 3)
                    self.assertNotIn("secret argv", found.text)   # fields kept by name only
                    self.assertNotIn("PLX_X", found.text)


class JobQueueAlarmTest(unittest.TestCase):
    def test_a_stale_worker_and_a_long_blocked_head_each_open_their_alarm(self) -> None:
        from operating.jobq import status as jobq_status
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(ops_alarms.jobq_checks(root, NOW), [])    # queue not switched on
            body = {"depth": {}, "queued": 1, "last_hour": {}, "memory": {}, "cpu_budget": 32,
                    "running": [], "dead": [], "recent": [], "unmanaged": [],
                    "waiting": [{"id": 3, "class": "delta", "waiting_s": 21 * 60,
                                 "not_before_s": 0, "refusals": 9,
                                 "last_refusal": "memory: 9000 MB available"}]}
            jobq_status.write_snapshot(root, body, now=NOW)
            by = {c["name"]: c for c in ops_alarms.jobq_checks(root, NOW + timedelta(seconds=30))}
            self.assertEqual(by["jobq_worker"]["state"], "ok")
            self.assertEqual(by["jobq_head_wait"]["state"], "breach")
            self.assertIn("delta job has waited 21 min", ops_alarms.line(by["jobq_head_wait"]))
            body["waiting"][0]["waiting_s"] = 19 * 60
            jobq_status.write_snapshot(root, body, now=NOW)
            by = {c["name"]: c for c in ops_alarms.jobq_checks(root, NOW)}
            self.assertEqual(by["jobq_head_wait"]["state"], "ok")
            later = ops_alarms.jobq_checks(root, NOW + timedelta(minutes=10))
            self.assertEqual([(c["name"], c["state"]) for c in later], [("jobq_worker", "breach")])
            self.assertIn("stopped reporting 10 min ago", ops_alarms.line(later[0]))
            (root / jobq_status.SNAPSHOT_DIR / jobq_status.SNAPSHOT_FILE).write_text("{")
            self.assertEqual(ops_alarms.jobq_checks(root, NOW)[0]["state"], "breach")



class InvoiceLinesAlarmTest(unittest.TestCase):
    """``invoice_lines_reconcile``: an invoice whose lines do not sum to its subtotal (the
    11-25 November revenue gap) opens a high incident once it outlasts a delta cycle."""

    def row(self, number, subtotal, revenue, lines=1, currency="CAD", pilot=False):
        from decimal import Decimal
        return {"handle": f"h-{number}", "invoice_number": number, "pilot": pilot,
                "subtotal": Decimal(subtotal), "currency": currency, "lines": lines,
                "priced": lines, "currencies": 1 if lines else None,
                "revenue": None if revenue is None else Decimal(revenue),
                "lines_currency": currency if lines else None}

    def test_a_short_invoice_alarms_after_the_grace_and_unreadable_is_never_ok(self):
        from operating import ops_alarms_invoices as inv
        t = ops_health.targets({})
        short = [self.row("IN1", "155314.74", None, lines=0),
                 self.row("IN2", "8541.00", "2340.00", currency="USD"),
                 self.row("IN3", "2175.00", "1875.00")]
        held: dict = {}
        first = inv.invoice_line_checks("x", NOW, t, held, reader=lambda _d: (100, short))[0]
        self.assertEqual((first["state"], first["value"]), ("ok", 0))
        self.assertIn("within the 30-minute grace period (3)", first["detail"])
        later = inv.invoice_line_checks("x", NOW + timedelta(minutes=31), t, held,
                                        reader=lambda _d: (100, short))[0]
        self.assertEqual((later["state"], later["value"], later["level"]),
                         ("breach", 3, "high"))
        # the gap per currency, to the cent: CAD 155,314.74 + 300.00, USD 6,201.00
        self.assertIn("CAD 155,614.74, USD 6,201.00). Examples include IN1, IN2, IN3",
                      later["detail"])
        self.assertIn("line total below subtotal (2), no lines (1)", later["detail"])
        # through the pass: the persisted state keeps when each was first seen
        self.assertTrue(ops_alarms.line(later).startswith("3 invoices need review: "))
        self.assertIn(inv.HELD_KEY, ops_alarms.SLOW_KEYS)
        fixed = inv.invoice_line_checks("x", NOW + timedelta(minutes=40), t, held,
                                        reader=lambda _d: (100, []))[0]
        self.assertEqual(fixed["state"], "ok")
        self.assertEqual(held[inv.HELD_KEY], {})
        for reader, said in ((lambda _d: (0, []), "no invoice readable"),
                             (lambda _d: 1 / 0, "not checked: ZeroDivisionError")):
            got = inv.invoice_line_checks("x", NOW, t, held, reader=reader)[0]
            self.assertEqual(got["state"], "unknown")
            self.assertIn(said, got["detail"])


    def test_missing_header_currency_observes_grace_and_clears_on_recovery(self):
        from operating import ops_alarms_invoices as inv
        rows = [dict(self.row("A", "10", "10"), currency=None)]
        held = {}
        for minutes, state in ((0, "ok"), (30, "ok"), (31, "breach")):
            got = inv.invoice_line_checks(None, NOW + timedelta(minutes=minutes),
                                          ops_health.targets({}), held,
                                          reader=lambda _: (1, rows))[0]
            self.assertEqual(got["state"], state)
        self.assertIn("unknown invoice currency", got["detail"])
        self.assertIn("No reliable difference can be calculated", got["detail"])
        self.assertNotIn("CAD", got["detail"])
        recovered = inv.invoice_line_checks(None, NOW + timedelta(minutes=32),
                                            ops_health.targets({}), held,
                                            reader=lambda _: (1, []))[0]
        self.assertEqual(recovered["state"], "ok")
        self.assertEqual(held[inv.HELD_KEY], {})

    def test_no_comparable_subtotals_is_unknown(self):
        from operating import ops_alarms_invoices as inv
        rows = [dict(self.row("U", "0", "0"), subtotal=None)]
        held = {}
        got = inv.invoice_line_checks(None, NOW, ops_health.targets({}), held,
                                      reader=lambda _: (1, rows))[0]
        self.assertEqual((got["state"], got["value"]), ("unknown", None))
        self.assertNotIn("all 0", got["detail"])
        self.assertTrue(ops_alarms.line(got).startswith("Invoice totals could not be checked: "))
        self.assertEqual(held[inv.HELD_KEY], {})

    def test_incomplete_amounts_still_breach_without_fabricating_gaps(self):
        from operating import ops_alarms_invoices as inv
        rows = [dict(self.row("A", "100", "10", lines=2), priced=1),
                dict(self.row("B", "200", "150"), lines_currency="USD"),
                dict(self.row("C", "300", "240", lines=2), currencies=2),
                dict(self.row("D", "400", "400"), lines_currency=None),
                self.row("E", "-12", "-10")]
        held = {}
        for minutes, state in ((0, "ok"), (31, "breach")):
            got = inv.invoice_line_checks(None, NOW + timedelta(minutes=minutes),
                                          ops_health.targets({}), held,
                                          reader=lambda _: (len(rows), rows))[0]
            self.assertEqual(got["state"], state)
        self.assertEqual(got["value"], len(rows))
        self.assertIn("Subtotal minus line total for 1 of 5 affected invoices (CAD -2.00)", got["detail"])
        self.assertIn("unknown line currency", got["detail"])

    def test_an_invoice_of_unknown_subtotal_is_said_not_compared_never_alarmed(self):
        # a BC invoice can carry no subtotal (NULL): its lines have nothing to agree with
        from operating import ops_alarms_invoices as inv
        t = ops_health.targets({})
        unknown = dict(self.row("BC-7", "0", "120.00", pilot=True), subtotal=None)
        held: dict = {}
        rows = [unknown, self.row("IN3", "2175.00", "1875.00")]
        inv.invoice_line_checks("x", NOW, t, held, reader=lambda _d: (100, rows))
        got = inv.invoice_line_checks("x", NOW + timedelta(minutes=31), t, held,
                                      reader=lambda _d: (100, rows))[0]
        self.assertEqual((got["state"], got["value"]), ("breach", 1))   # IN3 only
        self.assertIn("Skipped 1 without a subtotal, including BC-7 (BC)", got["detail"])
        self.assertTrue(ops_alarms.line(got).startswith("1 invoice needs review: "))
        self.assertNotIn("h-BC-7", held[inv.HELD_KEY])
        alone = inv.invoice_line_checks("x", NOW + timedelta(minutes=40), t, held,
                                        reader=lambda _d: (100, [unknown]))[0]
        self.assertEqual(alone["state"], "ok")
        self.assertIn("Line totals matched the subtotals on 99 of 100 invoices", alone["detail"])


class DeltaAwaitedAlarmTest(unittest.TestCase):
    """``delta_awaited``: the delta's waiting records past their bound or not expiring
    alarm, from the newest cycle that reported them; none reported is unknown."""

    def test_records_and_oldest_past_their_bounds(self):
        from operating import ops_alarms_delta as od
        from ontology.delta_awaited import AWAIT_DAYS
        quiet = {"records": 3, "targets": 4, "checked": 4, "arrived": 0,
                 "oldest": (NOW - timedelta(hours=2)).isoformat(),
                 "expired": {"records": 2, "waits": 2, "by_type": {"Product": 2}}}
        got = {c["name"]: c for c in od.awaited_checks(
            [{"awaited": {"records": 99}}, {"other": 1}, {"awaited": quiet}], NOW)}
        self.assertEqual({n: c["state"] for n, c in got.items()},
                         {"delta_awaited:records": "ok", "delta_awaited:oldest": "ok"})
        self.assertIn("expired this cycle: 2 records {'Product': 2}",
                      got["delta_awaited:records"]["detail"])
        stuck = dict(quiet, records=od.AWAITED_RECORDS_MAX + 1, oldest=(
            NOW - timedelta(days=AWAIT_DAYS, hours=od.AWAITED_GRACE_HOURS + 1)).isoformat())
        got = {c["name"]: c for c in od.awaited_checks([{"awaited": stuck}], NOW)}
        self.assertEqual({n: c["state"] for n, c in got.items()},
                         {"delta_awaited:records": "breach", "delta_awaited:oldest": "breach"})
        none = od.awaited_checks([{"command": "run"}], NOW)
        self.assertEqual([c["state"] for c in none], ["unknown"])
        odd = {c["name"]: c for c in od.awaited_checks(
            [{"awaited": dict(quiet, oldest="yesterday")}], NOW)}
        self.assertEqual(odd["delta_awaited:oldest"]["state"], "unknown")


class CredentialExpiryTest(unittest.TestCase):
    NOW = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)

    def checks(self, items, checked="2030-01-02T06:00:00Z", write=True):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "ops-alarms").mkdir()
        if write:
            (tmp / "ops-alarms" / "expiry.json").write_text(
                json.dumps({"checked_at": checked, "items": items}))
        return ops_alarms.expiry_checks(tmp, self.NOW, ops_health.targets({}))

    def check(self, items, **kw):
        return self.checks(items, **kw)[0]

    def test_each_credential_inside_fourteen_days_is_its_own_incident_by_tier(self):
        got = {c["name"]: c for c in self.checks(
            [{"name": "Claude login", "days_left": 22.5},
             {"name": "AZURE_CLIENT_SECRET", "days_left": 9.0},
             {"name": "Portal snapshot", "days_left": 6.5},
             {"name": "BC secret", "days_left": 1.5},
             {"name": "Portal key", "days_left": None},
             {"name": "TLS", "days_left": 80.0},
             {"name": "access token", "days_left": 0.1, "renews_itself": True}])}
        self.assertEqual(got["credential_expiry"]["state"], "ok")   # the list was read
        self.assertEqual(set(got) - {"credential_expiry"},
                         {"credential_expiry:AZURE_CLIENT_SECRET",
                          "credential_expiry:Portal snapshot", "credential_expiry:BC secret"})
        levels = {k: (c["state"], c["level"]) for k, c in got.items() if "level" in c}
        self.assertEqual(levels, {"credential_expiry:AZURE_CLIENT_SECRET": ("breach", "warning"),
                                  "credential_expiry:Portal snapshot": ("breach", "high"),
                                  "credential_expiry:BC secret": ("breach", "critical")})
        self.assertEqual(got["credential_expiry:AZURE_CLIENT_SECRET"]["detail"],
                         "AZURE_CLIENT_SECRET expires in 9 days")

    def test_nothing_soon_is_ok_expired_breaches_and_a_missing_or_stale_list_is_unknown(self):
        self.assertEqual([c["state"] for c in self.checks([{"name": "TLS", "days_left": 80.0}])],
                         ["ok"])
        self.assertIn("expired 2 days ago",
                      self.checks([{"name": "k", "days_left": -2.0}])[1]["detail"])
        self.assertEqual(self.check([], write=False)["state"], "unknown")
        self.assertEqual(len(self.checks([{"name": "k", "days_left": 1}],
                                         checked="2029-12-20T00:00:00Z")), 1)
        self.assertEqual(self.check([{"name": "k", "days_left": 1}],
                                    checked="2029-12-20T00:00:00Z")["state"], "unknown")
        self.assertEqual(len(self.checks([{"name": "k", "days_left": True}])), 1)

    def test_a_tier_step_escalates_and_an_unread_list_keeps_the_incident_open(self):
        held = {}
        for days, level in ((13.0, "warning"), (6.0, "high"), (1.0, "critical")):
            held = ops_alarms.advance(held, self.checks([{"name": "k", "days_left": days}]),
                                      self.NOW)
            self.assertEqual(held["incidents"]["credential_expiry:k"]["level"], level)
        for _ in range(3):   # the list is stale: not read, so not recovered
            held = ops_alarms.advance(held, self.checks(
                [], checked="2029-12-20T00:00:00Z"), self.NOW)
        self.assertIn("credential_expiry:k", held["incidents"])
        for _ in range(2):   # renewed
            held = ops_alarms.advance(held, self.checks([{"name": "k", "days_left": 90}]),
                                      self.NOW)
        self.assertEqual(held["incidents"], {})


if __name__ == "__main__":
    unittest.main()


class EntryHoldsNoteTest(unittest.TestCase):
    """The held-entry note lives in the API user's folder; the alarm pass runs as the jobs'
    user. A note it cannot open is one ``unknown`` check, and every other check of the
    pass is still there (11-15 review: a PermissionError silenced every alarm)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = make_state(Path(self.tmp.name), delta_built="2030-01-02T13:00:00Z",
                               capture="2030-01-02T11:58:00Z")

    def collect(self):
        checks, _samples = ops_alarms.collect(self.root, NOW, {}, Fake().probes(),
                                              "dbname=x", [])
        return checks

    def test_a_note_this_user_cannot_open_leaves_every_other_check(self) -> None:
        from operating import entry_confirm as ecf
        base = self.collect()
        names = sorted(c["name"] for c in base)
        self.assertGreater(len(names), 5)
        self.assertNotIn("entry_holds_unreadable", names)
        entry = self.root / "entry"
        entry.mkdir()
        (entry / ecf.UNREADABLE_FILE).mkdir()     # opening it fails, even as root
        cases = ["not a file"]
        if os.geteuid() != 0:
            cases.append("folder 0700 of another user")
        for case in cases:
            if case.startswith("folder"):
                (entry / ecf.UNREADABLE_FILE).rmdir()
                (entry / ecf.UNREADABLE_FILE).write_text("{}", "utf-8")
                entry.chmod(0)
                self.addCleanup(entry.chmod, 0o700)
            checks = self.collect()
            self.assertEqual(sorted(c["name"] for c in checks if
                                    c["name"] != "entry_holds_unreadable"), names, case)
            (note,) = [c for c in checks if c["name"] == "entry_holds_unreadable"]
            self.assertEqual(note["state"], "unknown", case)
            self.assertIn("cannot be opened", note["detail"], case)

    def test_any_failure_of_the_entry_check_is_unknown_never_a_crash(self) -> None:
        with mock.patch("operating.entry_confirm.unreadable", side_effect=RuntimeError):
            checks = self.collect()
        (note,) = [c for c in checks if c["name"] == "entry_holds_unreadable"]
        self.assertEqual(note["state"], "unknown")
        self.assertTrue(all(isinstance(c, dict) and "state" in c for c in checks))
