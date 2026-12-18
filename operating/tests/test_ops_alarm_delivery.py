"""Alarm delivery and coverage (12-01): flaps and storms never flood the owner's mailbox,
the host copy mails only what it built, template instances are one incident, the host
status keeps one line per unit, and scheduled jobs that stop succeeding (failed, skipped
by their start condition, or never run) raise an alarm on the box and the Sparks alike."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from operating import ops_alarms, ops_alarms_timers as timers, ops_notify as n
from operating.tests.test_ops_alarms import NOW, Fake, healthy_units, make_state, unit

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "deploy" / "ops" / "host"))
import unit_alarm  # noqa: E402

T0 = datetime(2030, 3, 4, 15, 0, tzinfo=timezone.utc)   # 10 AM ET, after the daily mail


class Box:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def __call__(self, mail):
        self.sent.append(dict(mail))


class NotifyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = dict(n.DEFAULTS, enabled=True, sender="ops@example.com",
                        owner_address="owner@example.com",
                        state_file=str(self.tmp / "notify.json"))
        self.box = Box()
        self.state = lambda: json.loads(Path(self.cfg["state_file"]).read_text())

    def run_at(self, minutes, incidents, **kw):
        return n.run_alarms(incidents, T0 + timedelta(minutes=minutes), cfg=self.cfg,
                            transport=self.box, heartbeat=False, **kw)

    def test_a_flapping_alarm_mails_its_first_open_and_recovery_then_only_the_daily_count(
            self) -> None:
        tunnel = {"unit:plx-spark-pg-tunnel@.service": {"line": "tunnels restarting"}}
        self.run_at(0, tunnel)
        self.run_at(5, {})
        for k in range(1, 11):        # ten more flaps within the 6 h window
            self.run_at(10 * k, tunnel)
            self.run_at(10 * k + 5, {})
        kinds = [m["subject"].split(" ")[2] for m in self.box.sent]
        self.assertEqual(kinds, ["OPEN", "RECOVERED"])
        daily = n.heartbeat_mail(self.state(), self.cfg, T0 + timedelta(hours=2), [], [])
        self.assertIn("unit:plx-spark-pg-tunnel@.service: 10 reopenings", daily["body"])
        # a flap that then stays open is mailed again at the resend interval
        self.run_at(200, tunnel)
        self.run_at(200 + 4 * 60 + 1, tunnel)
        self.assertEqual(self.box.sent[-1]["subject"].split(" ")[2], "STILL")
        # past the flap window a new opening is news again
        self.run_at(700, {})
        self.run_at(700 + 7 * 60, tunnel)
        self.assertEqual(self.box.sent[-1]["subject"].split(" ")[2], "OPEN")

    def test_the_hourly_limit_holds_a_storm_to_one_combined_mail_then_nothing(self) -> None:
        self.cfg.update(max_mails_per_hour=3, max_mails_per_pass=100)
        open_: dict = {}

        def add(minutes, names):
            open_.update({f"unit:plx-{x}.service": {"line": f"{x} failed"} for x in names})
            self.run_at(minutes, dict(open_))
        add(0, ["a"])
        add(1, ["b"])
        add(2, [f"u{i:02d}" for i in range(10)])   # a burst of 10 with one mail left
        for i in range(10, 58):                     # then one more each pass
            add(3 + i * 0.5, [f"u{i:02d}"])
        self.assertEqual(len(self.box.sent), 3)
        self.assertEqual(self.box.sent[2]["subject"],
                         "[PLX ops] 10 alarm mails in one (hourly limit of 3 reached)")
        for i in range(10):
            self.assertIn(f"u{i:02d} failed", self.box.sent[2]["body"])
        held = [m for m in self.state()["log"] if not m.get("sent")]
        self.assertEqual(len(held), 48)
        self.assertTrue(all("hourly limit" in m["why"] for m in held))
        self.assertEqual(self.state()["pending"], [])   # never drained into later hours
        # the daily mail is never held back and lists all sixty
        out = n.run_alarms(open_, T0 + timedelta(minutes=40), cfg=self.cfg,
                           transport=self.box)
        self.assertEqual([m["kind"] for m in out["mails"] if m["sent"]], ["heartbeat"])
        self.assertIn("60 open", self.box.sent[-1]["subject"])
        # an hour on, mail flows again
        add(130, ["late"])
        self.assertEqual(self.box.sent[-1]["subject"], "[PLX ops] OPEN high: late failed")

    def test_the_host_copy_sends_only_its_own_mails_and_leaves_the_rest_to_the_app(
            self) -> None:
        posts: list[tuple[str, bytes]] = []

        def post(url, headers, body):
            posts.append((url, body))
            return (200, b'{"access_token": "t"}') if "oauth2" in url else (202, b"")
        creds = self.tmp / "plx.env"
        creds.write_text("AZURE_TENANT_ID=00000000-0000-0000-0000-000000000000\n"
                         "AZURE_CLIENT_ID=c\nAZURE_CLIENT_SECRET=s\n")
        cfg = dict(self.cfg, credentials_file=str(creds))
        mail = n.GraphMail(cfg, post=post)
        with mock.patch.dict(sys.modules, {"operating.card_text": None}):
            with self.assertRaisesRegex(n.SendError, "left for the in-app pass"):
                mail({"subject": "s", "body": "b", "to": ["owner@example.com"]})
            self.assertEqual(posts, [])
            mail({"subject": "s", "body": "b", "to": ["owner@example.com"],
                  "origin": "host"})
        self.assertEqual(len(posts), 2)
        with self.assertRaisesRegex(n.SendError, "owner's mailbox only"):
            mail({"subject": "s", "body": "b", "to": ["staff@example.com"], "origin": "host"})
        # the host pass never retries the app's pending mails, and marks its own
        with n._Held(Path(cfg["state_file"])) as held:
            held["pending"] = [{"subject": "app", "body": "x", "kind": "open",
                                "first_at": n._iso(T0)}]
        n.run_host(None, T0, cfg=cfg, transport=self.box, notices={
            "unit:plx-x.service": {"line": "plx-x failed", "opened_at": n._iso(T0)}})
        self.assertEqual([(m["subject"][:16], m["origin"]) for m in self.box.sent],
                         [("[PLX ops] OPEN h", "host")])
        self.assertEqual([m["subject"] for m in self.state()["pending"]], ["app"])

    def test_a_key_dated_in_the_future_is_not_open_for_good(self) -> None:
        with n._Held(Path(self.cfg["state_file"])) as held:
            held["keys"] = {f"unit:plx-u{i:02d}.service": {
                "level": 3, "mailed_level": 0, "by": "host", "line": "x",
                "opened_at": "2099-01-02T12:00:00Z"} for i in range(60)}
        self.run_at(0, {})
        self.assertEqual(self.state()["keys"], {})
        self.assertEqual(self.box.sent, [])   # never mailed open: no recovery mail either


class UnitKeyTest(unittest.TestCase):
    def test_template_instances_are_one_incident_naming_every_instance(self) -> None:
        self.assertEqual(n.unit_key("plx-spark-pg-tunnel@s7d3d:13.service"),
                         "unit:plx-spark-pg-tunnel@.service")
        self.assertEqual(n.unit_key("plx-a.service", "user"), "unit:user:plx-a.service")
        for count in (1, 10, 60):
            with self.subTest(count=count):
                units = healthy_units() + [
                    unit(f"plx-spark-pg-tunnel@s7d3d:{i}.service", "activating",
                         "auto-restart", NRestarts=str(500 + i)) for i in range(count)]
                found = ops_alarms.unit_checks("system", units, NOW,
                                               ops_alarms.targets({}), frozenset())
                self.assertEqual([c["name"] for c in found],
                                 ["unit:plx-spark-pg-tunnel@.service"])
                for i in range(count):
                    self.assertIn(f"plx-spark-pg-tunnel@s7d3d:{i}.service: restarting again "
                                  f"and again ({500 + i} restarts)", found[0]["detail"])


class HostStatusTest(unittest.TestCase):
    def test_a_unit_failing_every_15_s_is_one_line_and_other_failures_stay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp)

            def run(argv):
                return 0, "Result=exit-code\nExecMainStatus=255\nNRestarts=5\n"
            probes = unit_alarm.Probes(run=run)
            unit_alarm.record_failure("plx-real.service", "system", ops=ops, probes=probes,
                                      now=T0 - timedelta(hours=30))
            for i in range(600):
                unit_alarm.record_failure("plx-spark-pg-tunnel@s7d3d:3.service", "system",
                                          ops=ops, probes=probes,
                                          now=T0 + timedelta(seconds=15 * i))
            held = json.loads((ops / "status.json").read_text())
            self.assertEqual([(f["unit"], f["count"]) for f in held["failures"]],
                             [("plx-spark-pg-tunnel@s7d3d:3.service", 600),
                              ("plx-real.service", 1)])
            self.assertEqual(len(held["failures"][0]["times"]), unit_alarm.KEEP_TIMES)
            self.assertEqual(held["failures"][0]["first_at"], unit_alarm.iso(T0))
            since = unit_alarm.iso(T0 - timedelta(hours=1))
            self.assertEqual(len(unit_alarm.failures_since(held, since)), unit_alarm.KEEP_TIMES)


def show(**props) -> str:
    return "\n".join(f"{k}={v}" for k, v in props.items()) + "\n\n"


def at(when: datetime) -> str:
    return f"@{int(when.timestamp())}"


TABLE = {"schema": timers.TABLE_SCHEMA, "timers": {
    "*": {"system": {"apt-daily.timer": {"watch": False, "why": "OS"}}},
    "box": {"system": {"plx-views.timer": {"late_h": 3, "skip_h": 1},
                       "plx-daily.timer": {"late_h": 28}}},
    "s7d3d": {"system": {"plx-spark-refresh.timer": {"late_h": 2}}}},
    "failed_not_watched": {"*": {"user": {"xdg-desktop-portal.service": "desktop"}}}}


def snapshot(system: str = "", user: str = "") -> str:
    return f"@scope system\n{system}@scope user\n{user}@end\n"


def timer(name: str, service: str) -> str:
    return show(Id=name, LoadState="loaded", ActiveState="active", Unit=service)


class TimerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.runs: dict = {}

    def checks(self, text: str, when: datetime, table=TABLE, host="box"):
        units = timers.parse_snapshot(text)
        found = timers.timer_checks(host, units, table, self.runs, when)
        return {c["name"].split(":", 1)[0] + ":" + c["name"].split(":")[-1]: c
                for c in found}

    def test_each_kind_of_last_run_is_read_for_what_it_is(self) -> None:
        end = T0 - timedelta(minutes=3)
        base = dict(Id="x.service", LoadState="loaded", ActiveState="inactive")
        cases = {
            "success": dict(base, Result="success", ExecMainStatus="0",
                            ExecMainExitTimestamp=at(end), InactiveEnterTimestamp=at(end)),
            "skipped": dict(base, Result="exec-condition", ConditionResult="no",
                            ConditionTimestamp=at(end), InactiveEnterTimestamp=at(end)),
            "own-skip": dict(base, Result="success", ExecMainStatus="75",
                             ExecMainExitTimestamp=at(end), InactiveEnterTimestamp=at(end)),
            "failed": dict(base, ActiveState="failed", Result="exit-code",
                           ExecMainStatus="1", InactiveEnterTimestamp=at(end))}
        got = {k: timers.last_run(v)[0] for k, v in cases.items()}
        self.assertEqual(got, {"success": "success", "skipped": "skipped",
                               "own-skip": "skipped", "failed": "failed"})
        self.assertIsNone(timers.last_run(dict(base, ActiveState="activating")))

    def test_a_job_skipped_by_load_warns_then_goes_late_naming_why(self) -> None:
        ok = T0 - timedelta(minutes=10)
        good = show(Id="plx-views.service", ActiveState="inactive", Result="success",
                    ExecMainStatus="0", ExecMainExitTimestamp=at(ok),
                    InactiveEnterTimestamp=at(ok))
        found = self.checks(snapshot(timer("plx-views.timer", "plx-views.service") + good),
                            T0)
        self.assertEqual(found["timer_late:plx-views.timer"]["state"], "ok")
        for minutes in range(5, 300, 5):   # skipped on every run from here on
            when = T0 + timedelta(minutes=minutes)
            skip = show(Id="plx-views.service", ActiveState="inactive",
                        Result="exec-condition", ConditionResult="no",
                        ConditionTimestamp=at(when - timedelta(seconds=30)),
                        InactiveEnterTimestamp=at(when - timedelta(seconds=30)),
                        ExecMainExitTimestamp=at(ok), ExecMainStatus="0")
            found = self.checks(snapshot(timer("plx-views.timer", "plx-views.service")
                                         + skip), when)
            if minutes == 90:   # over skip_h (1 h), under late_h (3 h)
                self.assertEqual(found["timer_skipped:plx-views.timer"]["state"], "breach")
                self.assertEqual(found["timer_late:plx-views.timer"]["state"], "ok")
        late = found["timer_late:plx-views.timer"]
        self.assertEqual(late["state"], "breach")
        self.assertEqual(late["level"], "high")
        self.assertIn("no successful run for 5.1 h (expected within 3.0 h)", late["detail"])
        self.assertIn("skipped by its ExecCondition (load or disk): 59 skips seen",
                      late["detail"])
        self.assertEqual(found["timer_skipped:plx-views.timer"]["state"], "ok")  # in late's line

    def test_a_success_whose_post_commands_take_time_is_a_success(self) -> None:
        # plx-search-words-build 12-15: main exit 0, then ExecStartPost restarted the search
        # service for 30 s before the unit went inactive; the alarm read "no successful run
        # seen" for 29 h. The same activation (start <= main start <= exit <= inactive) counts.
        start = T0 - timedelta(hours=1)
        ended = start + timedelta(minutes=33)
        run = show(Id="plx-daily.service", Type="oneshot", ActiveState="inactive",
                   Result="success", ExecMainStatus="0", ConditionResult="yes",
                   ConditionTimestamp=at(start), ExecMainStartTimestamp=at(start),
                   ExecMainExitTimestamp=at(ended),
                   InactiveEnterTimestamp=at(ended + timedelta(seconds=30)))
        text = snapshot(timer("plx-daily.timer", "plx-daily.service") + run)
        self.checks(text, T0 - timedelta(hours=28))   # watching began before the run
        late = self.checks(text, T0)["timer_late:plx-daily.timer"]
        self.assertEqual(late["state"], "ok")
        self.assertEqual(self.runs["box:system:plx-daily.timer"]["ok_at"], timers._iso(ended))
        # a main exit from an EARLIER activation (it started before this one's start) is not
        # this activation's success: not read as one
        stale = dict(ConditionTimestamp=at(ended + timedelta(minutes=5)),
                     ExecMainStartTimestamp=at(start), ExecMainExitTimestamp=at(ended),
                     InactiveEnterTimestamp=at(ended + timedelta(minutes=6)))
        self.assertIsNone(timers.last_run(dict(Id="x.service", ActiveState="inactive",
                                               Result="success", ExecMainStatus="0",
                                               ConditionResult="yes", **stale)))

    def test_a_timer_never_seen_succeeding_is_late_from_when_watching_began(self) -> None:
        text = snapshot(timer("plx-daily.timer", "plx-daily.service") + show(
            Id="plx-daily.service", ActiveState="failed", Result="exit-code",
            InactiveEnterTimestamp=at(T0 - timedelta(hours=1))))
        self.assertEqual(self.checks(text, T0)["timer_late:plx-daily.timer"]["state"], "ok")
        late = self.checks(text, T0 + timedelta(hours=29))["timer_late:plx-daily.timer"]
        self.assertEqual(late["state"], "breach")
        self.assertIn("no successful run seen since the alarms started watching it",
                      late["detail"])
        self.assertIn("last run failed (exit-code)", late["detail"])

    def test_unknown_timers_and_unreadable_input_fail_closed(self) -> None:
        text = snapshot(timer("plx-new.timer", "plx-new.service")
                        + timer("apt-daily.timer", "apt-daily.service"))
        found = self.checks(text, T0)
        self.assertEqual(list(found), ["timer_unlisted:plx-new.timer"])
        self.assertEqual(found["timer_unlisted:plx-new.timer"]["state"], "breach")
        with self.assertRaisesRegex(ValueError, "cut off"):
            timers.parse_snapshot("@scope system\n" + timer("a.timer", "a.service"))
        # a timer that fires once (one dated OnCalendar, nothing monotonic) has no interval to
        # list; a recurring calendar, a monotonic trigger or an older probe (no calendar read)
        # still needs its row
        once = "{ OnCalendar=2026-12-11 01:10:00 America/New_York ; next_elapse=Fri 2026-12-11 06:10:00 UTC }"
        text = snapshot(
            show(Id="plx-once.timer", LoadState="loaded", ActiveState="active", Unit="plx-once.service",
                 TimersCalendar=once)
            + show(Id="plx-every.timer", LoadState="loaded", ActiveState="active",
                   Unit="plx-every.service",
                   TimersCalendar="{ OnCalendar=*-*-* *:07/30:00 ; next_elapse=(null) }")
            + show(Id="plx-boot.timer", LoadState="loaded", ActiveState="active", Unit="plx-boot.service",
                   TimersCalendar=once, TimersMonotonic="{ OnBootUSec=15min ; next_elapse=0 }")
            + timer("plx-old-probe.timer", "plx-old-probe.service"))
        self.assertEqual(sorted(self.checks(text, T0)),
                         ["timer_unlisted:plx-boot.timer", "timer_unlisted:plx-every.timer",
                          "timer_unlisted:plx-old-probe.timer"])
        cut = timers.box_checks(lambda: "@scope system\n", TABLE, {}, T0)
        self.assertEqual([(c["name"], c["state"]) for c in cut], [("units_seen:box", "unknown")])
        # an incident of a host whose units were not read this pass does not recover
        self.assertFalse(timers.covered("timer_late:box:system:plx-views.timer",
                                        {c["name"]: c for c in cut}))
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "t.json"
            for table in ({"schema": "x"}, dict(TABLE, timers={"box": {"system": {
                    "plx-a.timer": {"late_h": 0}}}}), dict(TABLE, timers={"box": {"system": {
                    "plx-a.timer": {"watch": False}}}})):
                bad.write_text(json.dumps(table))
                found = timers.all_checks(Path(tmp), T0, {timers.TABLE_ENV: str(bad)},
                                          lambda: snapshot(), {}, lambda s, w: None)
                self.assertEqual(found[0]["name"], "timer_table")
                self.assertEqual(found[0]["state"], "breach")

    def test_the_repo_table_loads(self) -> None:
        table = timers.load_table({})
        self.assertIn("plx-suite.timer", table["timers"]["box"]["system"])

    def test_comm_text_stamp_keeps_a_later_skip_and_still_alarms_on_a_real_stall(self):
        unit = "plx-comm-text.service"
        name = "plx-comm-text.timer"
        table = timers.load_table({})
        skipped = T0 + timedelta(minutes=3)
        snap = snapshot(timer(name, unit) + show(
            Id=unit, ActiveState="inactive", Result="exec-condition", ConditionResult="no",
            ConditionTimestamp=at(skipped), InactiveEnterTimestamp=at(skipped),
            ExecMainExitTimestamp="", ExecMainStatus="0"))

        def poll(when):
            return {c["name"].split(":", 1)[0]: c["state"]
                    for c in timers.timer_checks("box", timers.parse_snapshot(snap),
                                                 table, self.runs, when, unit_ok={unit: T0})
                    if c["name"].endswith(":" + name)}

        fresh = poll(T0 + timedelta(minutes=5))
        self.assertEqual(fresh["timer_late"], "ok")
        self.assertEqual(fresh["timer_skipped"], "ok")
        seen = self.runs["box:system:" + name]
        self.assertEqual(seen["ok_at"], timers._iso(T0))
        self.assertEqual(seen["skip_since"], timers._iso(skipped))
        policy = table["timers"]["box"]["system"][name]
        self.assertEqual(poll(skipped + timedelta(hours=policy["skip_h"], minutes=1))
                         ["timer_skipped"], "breach")
        self.assertEqual(poll(skipped + timedelta(hours=policy["late_h"], minutes=1))
                         ["timer_late"], "breach")

    def test_unit_ok_stamp_recovers_success_wiped_by_immediate_exec_condition_skip(self) -> None:
        # Simulate systemd 255 wiping Result=success and ExecMainExitTimestamp when
        # ExecCondition skips 1 s after a real exit-0 completion (before the 5-min poll).
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            ran_ok = T0 - timedelta(minutes=2)
            skip_at = T0 - timedelta(minutes=1)
            timers.record_unit_ok(state, "plx-views.service", now=ran_ok)
            skip = show(Id="plx-views.service", ActiveState="inactive",
                        Result="exec-condition", ConditionResult="no",
                        ConditionTimestamp=at(skip_at),
                        InactiveEnterTimestamp=at(skip_at),
                        ExecMainExitTimestamp="", ExecMainStatus="0")
            snap = snapshot(timer("plx-views.timer", "plx-views.service") + skip)
            # First establish an older stale skip state, then poll with the unit-ok stamp.
            self.runs["box:system:plx-views.timer"] = {
                "seen_at": timers._iso(T0 - timedelta(hours=6)),
                "ok_at": timers._iso(T0 - timedelta(hours=5)),
                "skip_since": timers._iso(T0 - timedelta(hours=4)),
                "skips": 20, "skip_why": "skipped by its ExecCondition (load or disk)",
                "last_end": timers._iso(T0 - timedelta(minutes=10)),
            }
            found = {c["name"].split(":", 1)[0] + ":" + c["name"].split(":")[-1]: c
                     for c in timers.timer_checks("box", timers.parse_snapshot(snap),
                                                  TABLE, self.runs, T0,
                                                  unit_ok=timers.load_unit_ok(state))}
            self.assertEqual(found["timer_late:plx-views.timer"]["state"], "ok")
            self.assertEqual(found["timer_skipped:plx-views.timer"]["state"], "ok")
            # The skip AFTER ran_ok is still tracked (not erased), so a real stall still alarms.
            self.assertEqual(self.runs["box:system:plx-views.timer"]["skips"], 1)
            self.assertEqual(self.runs["box:system:plx-views.timer"]["ok_at"], timers._iso(ran_ok))

            # If the unit actually fails after ran_ok, the older unit-ok stamp must NOT clear it.
            failed = show(Id="plx-views.service", ActiveState="failed",
                          Result="exit-code", ExecMainStatus="1",
                          InactiveEnterTimestamp=at(T0 + timedelta(minutes=1)))
            snap_fail = snapshot(timer("plx-views.timer", "plx-views.service") + failed)
            runs_fail: dict = {}
            timers.timer_checks("box", timers.parse_snapshot(snap_fail), TABLE, runs_fail,
                                T0 + timedelta(minutes=2), unit_ok=timers.load_unit_ok(state))
            self.assertNotIn("ok_at", runs_fail["box:system:plx-views.timer"])
            self.assertIn("failed", runs_fail["box:system:plx-views.timer"]["failed"])


class FindingsTimerTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.state = Path(home.name)
        self.table = timers.load_table({})
        self.ended = T0 - timedelta(minutes=1)
        self.started = self.ended - timedelta(minutes=2)
        self.service = dict(LoadState="loaded", ActiveState="inactive", Type="oneshot",
                            Result="success", ConditionResult="yes", SuccessExitStatus="1",
                            ExecMainCode="1", ExecMainStatus="1", ExecMainStartTimestamp=at(self.started),
                            ExecMainExitTimestamp=at(self.ended), InactiveEnterTimestamp=at(self.ended))

    def report(self, name, **changes):
        doc = dict(schema=f"plx-{name}/v1", ok=True, checked_at=self.started.isoformat())
        if name == "numbers-check":
            doc.update(partial=False, total=2, match=0, mismatch=1, unreadable=1,
                       results=[{"status": "mismatch", "id": "a"}, {"status": "unreadable", "id": "b"}])
        else:
            doc.update(types=[{"type": "item"}], summary={"types": 1},
                       alarms=[{"kind": "new_unreachable", "type": "item"}])
        path = self.state / name / "status.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({**doc, **changes}))
        stamp = self.ended.timestamp() + 0.1
        os.utime(path, (stamp, stamp))
        return path

    def poll(self, name, runs=None, **props):
        runs = {} if runs is None else runs
        service = f"plx-{name}.service"
        key = f"plx-{name}.timer"
        text = snapshot(timer(key, service) + show(Id=service, **{**self.service, **props}))
        timers.box_checks(lambda: text, self.table, runs, T0, state=self.state)
        return runs[f"box:system:{key}"]

    def test_verified_exit_repairs_previous_skip_without_clearing_findings(self):
        from operating import ops_alarms_coverage, ops_alarms_numbers
        for name, check in (("numbers-check", ops_alarms_numbers.numbers_check),
                            ("source-coverage", ops_alarms_coverage.coverage_check)):
            runs = {}
            self.assertEqual(self.poll(name, runs)["skips"], 1)
            self.report(name)
            seen = self.poll(name, runs)
            self.assertEqual(seen["ok_at"], timers._iso(self.ended))
            self.assertEqual(seen["skips"], 0)
            self.assertEqual(check(self.state, T0, True)["state"], "breach")

    def test_only_a_completed_run_with_a_verified_report_counts(self):
        for name in ("numbers-check", "source-coverage"):
            for change in ({"ok": False}, {"partial": True}, {"schema": "wrong"},
                           {"failed": True}, {"skipped": True},
                           {"checked_at": (self.started - timedelta(seconds=1)).isoformat()},
                           {"checked_at": T0.isoformat()}, {"checked_at": "bad"}):
                with self.subTest(name=name, change=change):
                    self.report(name, **change)
                    self.assertNotIn("ok_at", self.poll(name))
            path = self.report(name)
            os.utime(path, (T0.timestamp(), T0.timestamp()))
            self.assertNotIn("ok_at", self.poll(name))
            path.write_text("{")
            self.assertNotIn("ok_at", self.poll(name))
            self.report(name)
            for props in (dict(SuccessExitStatus="11 75"), dict(ExecMainCode="2"),
                          dict(ExecMainStatus="75"), dict(ConditionResult="no"),
                          dict(Result="exec-condition"), dict(ActiveState="activating"),
                          dict(ActiveState="failed", Result="exit-code"), dict(ExecMainStartTimestamp="")):
                with self.subTest(name=name, props=props):
                    self.assertNotIn("ok_at", self.poll(name, **props))

    def test_empty_inconsistent_and_all_unreadable_results_do_not_count(self):
        for change in (dict(total=0, results=[]), dict(total=1), dict(mismatch=True),
                       dict(mismatch=0, unreadable=2, results=[{"status": "unreadable"}] * 2)):
            self.report("numbers-check", **change)
            self.assertNotIn("ok_at", self.poll("numbers-check"))
        for change in (dict(alarms=[]), dict(types=[]), dict(summary={"types": 2})):
            self.report("source-coverage", **change)
            self.assertNotIn("ok_at", self.poll("source-coverage"))

    def test_policy_must_be_explicit_and_match_the_service(self):
        self.report("numbers-check")
        runs = {}
        self.poll("numbers-check", runs)
        key = "box:system:plx-numbers-check.timer"
        # The same report cannot satisfy the next invocation.
        self.poll("numbers-check", runs, ExecMainStartTimestamp=at(self.ended),
                  ExecMainExitTimestamp=at(T0), InactiveEnterTimestamp=at(T0))
        self.assertEqual(runs[key]["ok_at"], timers._iso(self.ended))
        self.assertEqual(runs[key]["skips"], 1)
        row = self.table["timers"]["box"]["system"]["plx-numbers-check.timer"]
        del row["findings_report"]
        self.assertNotIn("ok_at", self.poll("numbers-check"))
        row["findings_report"] = "source-coverage"
        path = self.state / "intervals.json"
        path.write_text(json.dumps(self.table))
        with self.assertRaisesRegex(ValueError, "invalid findings_report"):
            timers.load_table({timers.TABLE_ENV: str(path)})

    def test_transient_hourly_timer_monitored_only_while_loaded(self):
        name = "plx-transient-hourly"   # a transient user timer with its own row
        self.table["timers"]["box"].setdefault("user", {})[name + ".timer"] = {
            "late_h": 3, "why": "hourly while the transient user timer is active"}
        units = timers.parse_snapshot(snapshot(user=timer(name + ".timer", name + ".service")))
        runs = {}
        timers.timer_checks("box", units, self.table, runs, T0)
        later = T0 + timedelta(hours=4)
        checks = timers.timer_checks("box", units, self.table, runs, later)
        self.assertEqual([c["name"] for c in checks if c["state"] == "breach"],
                         [f"timer_late:box:user:{name}.timer"])
        self.assertEqual(timers.timer_checks("box", {}, self.table, runs, later), [])


class SparkTest(unittest.TestCase):
    def test_sparks_raise_unreachable_and_failed_units_but_not_transient_or_desktop(
            self) -> None:
        failed = dict(LoadState="loaded", ActiveState="failed", Result="exit-code")
        text = snapshot(
            system=show(Id="plx-spark-standby.service", **failed),
            user="".join([show(Id=f"run-u{i}.scope", Transient="yes", **failed)
                          for i in range(30)]
                         + [show(Id="xdg-desktop-portal.service", **failed),
                            show(Id="cl1-pilot.service", **failed)]))
        health = {"hosts": {"s7d3d": {"reachable": True,
                                      "units": timers.parse_snapshot(text)},
                            "sb4ec": {"reachable": False,
                                      "problems": ["unreachable_or_unreadable"]}}}
        found = {c["name"]: c for c in timers.spark_checks(health, TABLE, {}, T0)}
        bad = sorted(k for k, c in found.items() if c["state"] == "breach")
        self.assertEqual(bad, ["spark_unreachable:sb4ec",
                               # the table expects it on s7d3d; this reading lists no timers
                               "timer_not_scheduled:s7d3d:system:plx-spark-refresh.timer",
                               "unit_failed:s7d3d:system:plx-spark-standby.service",
                               "unit_failed:s7d3d:user:cl1-pilot.service"])
        # no health file: nothing read, nothing recovers
        none = {c["name"]: c for c in timers.spark_checks(None, TABLE, {}, T0)}
        self.assertFalse(timers.covered("unit_failed:s7d3d:user:cl1-pilot.service", none))
        self.assertFalse(timers.covered("spark_unreachable:sb4ec", none))

    def test_the_alarm_pass_opens_them_and_the_spark_probe_feeds_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = make_state(Path(tmp), delta_built="2030-01-02T13:00:00Z",
                              capture="2030-01-02T11:58:00Z")
            fake = Fake(system=healthy_units())
            fake.snapshot = snapshot(system=show(Id="ops-unit-alarm@x.service.service",
                                                 LoadState="loaded", ActiveState="failed",
                                                 Result="timeout"))
            fake.spark = {"hosts": {"sb4ec": {"reachable": False, "problems": []}}}
            fake.standby = {"recovery": False, "missing": [], "pause": 8 * 1024 ** 3,
                            "cap": 40 * 1024 ** 3, "slots": [
                                {"slot": "plx_s7d3d", "active": True, "wal_status":
                                 "reserved", "behind": 35 * 1024 ** 3}]}
            status = ops_alarms.run_pass(root, now=NOW, environ={}, probes=fake.probes(),
                                         dsn="dbname=x")
            opened = {i["key"]: i["level"] for i in status["open"]}
            self.assertEqual(opened.get("unit_failed:box:system:ops-unit-alarm@.service"),
                             "high")
            self.assertEqual(opened.get("spark_unreachable:sb4ec"), "high")
            self.assertEqual(opened.get("standby:plx_s7d3d"), "critical")
        from operating import spark_worker
        jobs = []

        def job(host, job_type, inputs, timeout):
            jobs.append((job_type, inputs))
            if job_type == "units_probe":
                return {"status": "ok", "exit_code": 0, "result": {"snapshot": snapshot()}}
            return {"status": "ok", "exit_code": 0, "result": {
                "cpus": 20, "load1": 1, "mem_avail_kb": 60000000, "disk_free_kb": 900000000,
                "tests_ready": True, "gpus": 1, "gpu_free": []}}
        found = spark_worker.health(["s7d3d"], "cfg", job=job)
        self.assertEqual(found["hosts"]["s7d3d"]["units"], {"system": [], "user": []})
        self.assertIn(("units_probe", {"props": list(timers.PROPS)}), jobs)
        cut = spark_worker.read_units("s7d3d", lambda *a: {
            "status": "ok", "exit_code": 0, "result": {"snapshot": "@scope system\n"}})
        self.assertIn("cut off", cut["units_error"])


class SparkStandbyTest(unittest.TestCase):
    """``spark_standby:<host>``: a Spark whose runs would refuse to start (exit 94) pages once
    it has been so for two health readings; a short stall is unknown, never ok."""

    def checks(self, standby):
        health = {"hosts": {"s7d3d": {"reachable": True, "units": {"system": [], "user": []},
                                      **({"standby": standby} if standby is not None else {})},
                            "sb4ec": {"reachable": False, "problems": []}}}
        return {c["name"]: c for c in timers.spark_checks(health, TABLE, {}, T0)}

    def test_unusable_for_twenty_minutes_is_high_with_the_guards_reason(self):
        why = ('no usable standby: could not read the standby (StandbyUnreadable: psql exit 2: '
               'FATAL:  too many connections for role "plx_eval")')
        cases = (({"usable": True, "since": None, "why": "ok"}, "ok", None),
                 ({"usable": False, "since": (T0 - timedelta(minutes=10)).isoformat(), "why": why},
                  "unknown", None),
                 ({"usable": False, "since": (T0 - timedelta(minutes=25)).isoformat(), "why": why},
                  "breach", "high"),
                 ({"usable": False, "since": "not a time", "why": why}, "breach", "high"),
                 ({"usable": "yes"}, "unknown", None),
                 (None, "unknown", None))
        for standby, state, level in cases:
            found = self.checks(standby)
            got = found["spark_standby:s7d3d"]
            self.assertEqual((got["state"], got.get("level")), (state, level), standby)
            self.assertEqual(found["spark_standby:sb4ec"]["state"], "unknown")   # unreachable
        detail = self.checks(cases[2][0])["spark_standby:s7d3d"]["detail"]
        self.assertIn("exit 94", detail)
        self.assertIn('too many connections for role "plx_eval"', detail)
        self.assertIn("25 min", detail)
        # no health file: nothing read, an open one does not recover
        none = {c["name"]: c for c in timers.spark_checks(None, TABLE, {}, T0)}
        self.assertFalse(timers.covered("spark_standby:s7d3d", none))

    def test_a_refused_wal_retention_is_a_warning_with_its_reason(self):
        cases = (({"applied": True, "deleted": 3, "drop": 3}, "ok", None),
                 ({"skipped": "no standby here"}, "ok", None),
                 ({"refused": "base backup base-x: manifest unreadable"}, "breach", "warning"),
                 ({"error": "exit 1: KeyError"}, "breach", "warning"),
                 (None, "unknown", None))
        for walarch, state, level in cases:
            health = {"hosts": {"s7d3d": {"reachable": True, "units": {"system": [], "user": []},
                                          **({"walarch": walarch} if walarch else {})}}}
            got = {c["name"]: c for c in timers.spark_checks(health, TABLE, {}, T0)}["walarch_prune:s7d3d"]
            self.assertEqual((got["state"], got.get("level")), (state, level), walarch)
        self.assertIn("manifest unreadable", timers.walarch_check("s7d3d", cases[2][0])["detail"])

    def test_the_alarm_pass_opens_it_and_names_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = make_state(Path(tmp), delta_built="2030-01-02T13:00:00Z",
                              capture="2030-01-02T11:58:00Z")
            fake = Fake(system=healthy_units())
            fake.spark = {"hosts": {"s7d3d": {
                "reachable": True, "units": {"system": [], "user": []},
                "standby": {"usable": False, "since": "2030-01-02T11:00:00+00:00",
                            "why": "no usable standby: standby's last replayed commit 2339 s old"}}}}
            status = ops_alarms.run_pass(root, now=NOW, environ={}, probes=fake.probes(),
                                         dsn="dbname=x")
            opened = {i["key"]: i for i in status["open"]}
            self.assertEqual(opened["spark_standby:s7d3d"]["level"], "high")
            self.assertIn("2339 s old", json.dumps(opened["spark_standby:s7d3d"]))


class StandbyTest(unittest.TestCase):
    def test_each_slot_is_judged_on_the_wal_budget_lines(self) -> None:
        gb = 1024 ** 3
        found = {c["name"]: c for c in timers.standby_checks({
            "pause": 8 * gb, "cap": 40 * gb, "missing": ["plx_old"], "slots": [
                {"slot": "near", "active": True, "wal_status": "extended", "behind": 31 * gb},
                {"slot": "past", "active": True, "wal_status": "reserved", "behind": 9 * gb},
                {"slot": "away", "active": False, "wal_status": "reserved", "behind": gb},
                {"slot": "lost", "active": False, "wal_status": "lost", "behind": None},
                {"slot": "fine", "active": True, "wal_status": "reserved", "behind": 400}]})}
        levels = {k: (c["state"], c.get("level")) for k, c in found.items()}
        self.assertEqual(levels, {
            "standby": ("ok", None), "standby:near": ("breach", "critical"),
            "standby:past": ("breach", "high"), "standby:away": ("breach", "warning"),
            "standby:lost": ("breach", "critical"), "standby:fine": ("ok", None),
            "standby_missing:plx_old": ("breach", "critical")})
        self.assertIn("past the WAL budget's 8 GB pause line", found["standby:past"]["detail"])

    def test_expected_intervals_registers_assist_workflows_and_mail_links_timers(self) -> None:
        table = timers.load_table({})
        box_sys = table["timers"]["box"]["system"]
        for timer_name in ("plx-assist-workflows.timer", "plx-mail-links.timer"):
            self.assertIn(timer_name, box_sys)
            self.assertGreater(box_sys[timer_name]["late_h"], 0)
        svc_done = dict(LoadState="loaded", ActiveState="inactive", Result="success",
                        ExecMainStatus="0", ExecMainExitTimestamp=at(T0 - timedelta(minutes=5)),
                        InactiveEnterTimestamp=at(T0 - timedelta(minutes=5)))
        text = snapshot(system=(
            show(Id="plx-assist-workflows.timer", LoadState="loaded", ActiveState="active",
                 Unit="plx-assist-workflows.service")
            + show(Id="plx-assist-workflows.service", **svc_done)
            + show(Id="plx-mail-links.timer", LoadState="loaded", ActiveState="active",
                   Unit="plx-mail-links.service")
            + show(Id="plx-mail-links.service", **svc_done)
        ))
        found = timers.box_checks(lambda: text, table, {}, T0)
        unlisted = [c["name"] for c in found if c["name"].startswith("timer_unlisted:")]
        breaches = [c["name"] for c in found if c["state"] == "breach"
                    and ("plx-assist-workflows" in c["name"] or "plx-mail-links" in c["name"])]
        self.assertEqual(unlisted, [])
        self.assertEqual(breaches, [])
        # the table's other rows name timers this reading does not list: not scheduled
        self.assertIn("timer_not_scheduled:box:system:plx-backup.timer",
                      {c["name"] for c in found if c["state"] == "breach"})


if __name__ == "__main__":
    unittest.main()
