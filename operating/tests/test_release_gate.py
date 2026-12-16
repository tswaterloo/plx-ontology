"""The release stability gate: a broken alarm opened within an hour of a deploy holds landings."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from operating import ops_alarms, release_gate

SWITCH = datetime(2026, 12, 13, 22, 57, tzinfo=timezone.utc)


def at(minutes):
    return (SWITCH + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def status(*incidents, running=True):
    return {"running": running, "open": list(incidents)}


class JudgeTest(unittest.TestCase):
    def judge(self, st, acks=(), now=None):
        return release_gate.judge(st, "22bc2e56f4a7", SWITCH, list(acks), now or SWITCH + timedelta(minutes=90))

    def test_new_broken_alarm_in_the_hour_blocks_older_and_later_ones_do_not(self):
        v = self.judge(status({"key": "unit:plx-a.service", "level": "high", "opened_at": at(20), "line": "a"},
                              {"key": "unit:plx-old.service", "level": "high", "opened_at": at(-300)},
                              {"key": "unit:plx-late.service", "level": "high", "opened_at": at(61)}))
        self.assertTrue(v["blocked"])
        self.assertEqual([r["key"] for r in v["new"]], ["unit:plx-a.service"])
        self.assertIn("release 22bc2e56f4a7", v["why"])

    def test_a_job_grouped_under_an_old_alarm_counts_when_one_of_its_alarms_is_new(self):
        inc = {"key": "unit:plx-x.service", "opened_at": at(-600),
               "also": [{"key": "timer_late:box:system:plx-x.timer", "opened_at": at(30)}]}
        v = self.judge(status(inc))
        self.assertTrue(v["blocked"])
        self.assertEqual(v["new"][0]["opened_at"], at(30))

    def test_fixed_acknowledged_or_unrouted_lists_do_not_block(self):
        self.assertFalse(self.judge(status())["blocked"])        # closed = no longer open
        inc = {"key": "unit:plx-a.service", "opened_at": at(5)}
        acked = self.judge(status(inc), acks=[{"key": "unit:plx-a.service", "release": "22bc2e56f4a7",
                                               "why": "Spark reboot, not the release", "by": "operations"}])
        self.assertFalse(acked["blocked"])
        self.assertEqual(len(acked["acked"]), 1)
        # an acknowledgement for another release, or with no reason, is no acknowledgement
        for a in ({"key": "unit:plx-a.service", "release": "other", "why": "x"},
                  {"key": "unit:plx-a.service", "release": "22bc2e56f4a7", "why": ""}):
            self.assertTrue(self.judge(status(inc), acks=[a])["blocked"])

    def test_checks_not_running_or_unreadable_release_fail_closed(self):
        v = self.judge(status(running=False))
        self.assertTrue(v["blocked"])
        self.assertIn("not running", v["why"])
        v = release_gate.judge(status(), None, None, [], SWITCH)
        self.assertTrue(v["blocked"])


def ep(open_min, close_min, level="high"):
    return {"opened_at": at(open_min), "closed_at": at(close_min), "level": level}


def history(since_min=-48 * 60, **episodes):
    return {"since": at(since_min), "episodes": {k.replace("__", ":"): v for k, v in episodes.items()}}


class RecurrenceTest(unittest.TestCase):
    """12-15: only an alarm whose check was quiet before the switch counts against a release
    (replayed on that day's 106 holds: the slow delta, api_route_speed and plx-search-follow
    recurred; link_coverage after the 1:10 PM ET release had been quiet 14 h, and held)."""

    def judge(self, hist, *incidents):
        st = {"running": True, "open": list(incidents), "history": hist}
        return release_gate.judge(st, "22bc2e56f4a7", SWITCH, [], SWITCH + timedelta(minutes=90))

    def test_an_alarm_open_shortly_before_the_switch_is_recurring_not_held(self):
        inc = {"key": "delta_last_cycle", "level": "high", "opened_at": at(12), "line": "slow"}
        v = self.judge(history(delta_last_cycle=[ep(-60, -4)]), inc)
        self.assertFalse(v["blocked"])
        self.assertEqual([r["key"] for r in v["recurring"]], ["delta_last_cycle"])
        self.assertIn("open until 4 min before the release went live", v["recurring"][0]["why"])

    def test_one_that_came_and_went_twice_in_the_day_before_is_recurring(self):
        inc = {"key": "unit:plx-search-follow.service", "level": "high", "opened_at": at(30)}
        v = self.judge(history(unit__plx_search_follow=[]), inc)   # (other key) no episodes
        self.assertTrue(v["blocked"])
        hist = history(**{"unit__plx-search-follow.service": [ep(-20 * 60, -19 * 60),
                                                              ep(-10 * 60, -9 * 60)]})
        v = self.judge(hist, inc)
        self.assertFalse(v["blocked"])
        self.assertIn("came and went 2 times in the 24 h before", v["recurring"][0]["why"])

    def test_a_check_quiet_for_hours_with_one_old_episode_still_holds(self):
        # link_coverage 12-15: one episode closed 14 h before the 1:10 PM ET switch
        inc = {"key": "link_coverage", "level": "warning", "opened_at": at(10)}
        v = self.judge(history(link_coverage=[ep(-15 * 60, -14 * 60, "warning")]), inc)
        self.assertTrue(v["blocked"])
        self.assertEqual([r["key"] for r in v["new"]], ["link_coverage"])
        # and episodes older than the 24 h look-back do not count as flapping
        v = self.judge(history(link_coverage=[ep(-40 * 60, -39 * 60), ep(-30 * 60, -29 * 60)]),
                       inc)
        self.assertTrue(v["blocked"])

    def test_worse_than_every_earlier_episode_holds(self):
        inc = {"key": "capture:mail", "level": "critical", "opened_at": at(10)}
        v = self.judge(history(**{"capture__mail": [ep(-60, -10, "high")]}), inc)
        self.assertTrue(v["blocked"])

    def test_a_short_or_missing_history_cannot_tell_and_holds(self):
        inc = {"key": "delta_last_cycle", "level": "high", "opened_at": at(12)}
        self.assertTrue(self.judge(None, inc)["blocked"])
        short = history(since_min=-60, delta_last_cycle=[ep(-50, -4)])   # reaches 1 h back
        self.assertTrue(self.judge(short, inc)["blocked"])

    def test_a_grouped_incident_holds_when_any_member_new_to_the_release_was_quiet(self):
        inc = {"key": "unit:plx-x.service", "level": "high", "opened_at": at(5),
               "also": [{"key": "timer_late:box:system:plx-x.timer", "level": "high",
                         "opened_at": at(30)}]}
        hist = history(**{"unit__plx-x.service": [ep(-30, -2)]})
        v = self.judge(hist, inc)
        self.assertTrue(v["blocked"])          # the timer was quiet: new
        hist["episodes"]["timer_late:box:system:plx-x.timer"] = [ep(-90, -40)]
        self.assertFalse(self.judge(hist, inc)["blocked"])


class HistoryTest(unittest.TestCase):
    def test_every_closed_incident_is_kept_once_and_pruned_by_age(self):
        from operating import ops_alarms_history as h
        now = SWITCH
        for n in (1, 10, 60):
            rec = [{"key": f"k{i % 7}", "opened_at": at(-i * 10 - 5), "closed_at": at(-i * 10),
                    "level": "high"} for i in range(n)]
            got = h.update(None, {"recovered": rec}, now)
            got = h.update(got, {"recovered": rec}, now)        # the same list next pass: once
            self.assertEqual(sum(len(v) for v in got["episodes"].values()), n)
            self.assertEqual(got["since"], now.isoformat())
        old = h.update(got, {"recovered": []}, now + timedelta(hours=h.KEEP_HOURS + 1))
        self.assertEqual(old["episodes"], {})
        self.assertEqual(old["since"], now.isoformat())         # how far back it reaches stays

    def test_the_alarm_pass_publishes_its_history_in_the_status(self):
        from operating.tests.test_ops_alarms import Fake, healthy_units, no_send, unit
        from operating.tests.test_ops_health import NOW, make_state
        with tempfile.TemporaryDirectory() as tmp:
            root = make_state(Path(tmp), delta_built="2030-01-02T13:00:00Z",
                              capture="2030-01-02T11:58:00Z")
            fake = Fake(user=[unit("plx-pg-follow.service", "failed", "failed", "exit-code")])
            with no_send():
                for minutes in (0, 5, 10, 15):
                    if minutes == 5:
                        fake.units["user"] = []
                    ops_alarms.run_pass(root, now=NOW + timedelta(minutes=minutes), environ={},
                                        probes=fake.probes(), dsn=None)
            st = ops_alarms.read_status(root, NOW + timedelta(minutes=15))
            eps = st["history"]["episodes"]["unit:user:plx-pg-follow.service"]
            self.assertEqual(len(eps), 1)
            self.assertEqual(eps[0]["level"], "high")


class CouldNotRunTest(unittest.TestCase):
    def test_a_score_check_that_could_not_run_after_the_deploy_blocks(self):
        """Review 12-13: a numbers_check that could not run (value None) is broken, so the gate
        sees it; the same check measuring a low score does not block."""
        from operating import ops_triage
        inc = {"key": "numbers_check", "level": "high", "opened_at": at(10)}
        for value, blocked in ((None, True), (15, False)):
            st = ops_triage.apply({"running": True, "open": [dict(inc)],
                                   "checks": [{"name": "numbers_check", "state": "breach", "value": value}]})
            v = release_gate.judge(st, "22bc2e56f4a7", SWITCH, [], SWITCH + timedelta(minutes=30))
            self.assertEqual(v["blocked"], blocked, value)


class CheckTest(unittest.TestCase):
    def test_check_reads_the_triaged_page_list_and_records_its_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = root / "releases" / "22bc2e56f4a7-o0"
            rel.mkdir(parents=True)
            cur = root / "releases" / "current"
            cur.symlink_to(rel.name)
            switched = datetime.fromtimestamp(os.lstat(cur).st_mtime, timezone.utc)
            state = root / "state"
            (state / ops_alarms.ALARM_DIR).mkdir(parents=True)
            opened = (switched + timedelta(minutes=10)).isoformat()
            (state / ops_alarms.ALARM_DIR / ops_alarms.STATUS_FILE).write_text(json.dumps(
                {"schema": ops_alarms.STATUS_SCHEMA, "checked_at": (switched + timedelta(minutes=12)).isoformat(),
                 "open": [{"key": "numbers_check", "level": "high", "opened_at": opened},   # a quality score
                          {"key": "unit:plx-new.service", "level": "high", "opened_at": opened}],
                 "recovered": [], "checks": [{"name": "numbers_check", "state": "breach", "value": 15}]}))
            v = release_gate.check(state, now=switched + timedelta(minutes=13), current=cur)
            self.assertEqual(v["release"], "22bc2e56f4a7-o0")
            self.assertEqual([r["key"] for r in v["new"]], ["unit:plx-new.service"])   # not the score
            saved = json.loads((state / "release-gate" / "status.json").read_text())
            self.assertTrue(saved["blocked"])
            release_gate.ack(state, "unit:plx-new.service", "22bc2e56f4a7-o0", "Spark rebooted")
            with self.assertRaises(ValueError):
                release_gate.ack(state, "k", "r", " ")
            import getpass
            recorded = json.loads((state / "release-gate" / "acks.json").read_text())
            self.assertEqual(recorded[0]["by"], f"{getpass.getuser()} (uid {os.getuid()})")
            self.assertFalse(release_gate.check(state, now=switched + timedelta(minutes=13),
                                                current=cur)["blocked"])

class PickTest(unittest.TestCase):
    """12-16: a change reviewed as the fix for a blocking alarm is let through; others stay held."""

    def verdict(self, *incidents, running=True):
        return release_gate.judge(status(*incidents, running=running), "22bc2e56f4a7", SWITCH, [],
                                  SWITCH + timedelta(minutes=90))

    def test_only_a_reviewed_fix_of_a_blocking_alarm_is_let_through(self):
        v = self.verdict({"key": "unit:plx-x.service", "opened_at": at(-600),
                          "also": [{"key": "timer_late:box:system:plx-x.timer", "opened_at": at(30)}]},
                         {"key": "unit:plx-old.service", "opened_at": at(-300)})
        self.assertTrue(v["blocked"])
        fixes = {"aaa1111": {"timer_late:box:system:plx-x.timer"},   # a member of the incident
                 "bbb2222": {"unit:plx-old.service"},                # open, but not holding landings
                 "ccc3333": set(), "ddd4444": {"unit:plx-x.service", "other"}}

        def fixes_of(sha):
            if sha == "eee5555":
                raise ValueError("unreadable review")
            return fixes[sha]

        lines = ["lane/a|aaa1111|m|a", "lane/b|bbb2222|m|b", "lane/c|ccc3333|m|c",
                 "lane/d|ddd4444|m|d", "lane/e|eee5555|m|e", "junk", "lane/f||m|f"]
        got = release_gate.pick(v, lines, fixes_of)
        self.assertEqual([(line.split("|")[0], met) for line, met in got],
                         [("lane/a", ["timer_late:box:system:plx-x.timer"]),
                          ("lane/d", ["unit:plx-x.service"])])

    def test_nothing_is_picked_when_open_or_held_for_a_reason_no_lane_fixes(self):
        everything = lambda sha: {"unit:plx-x.service", "timer_late:box:system:plx-x.timer"}
        open_ = self.verdict({"key": "unit:plx-x.service", "opened_at": at(-600)})
        self.assertFalse(open_["blocked"])
        self.assertEqual(release_gate.pick(open_, ["lane/a|aaa1111|m|a"], everything), [])
        down = self.verdict(running=False)
        self.assertTrue(down["blocked"])
        self.assertEqual(release_gate.pick(down, ["lane/a|aaa1111|m|a"], everything), [])


if __name__ == "__main__":
    unittest.main()
