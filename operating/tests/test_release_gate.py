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


if __name__ == "__main__":
    unittest.main()
