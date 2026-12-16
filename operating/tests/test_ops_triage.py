"""The reliability page shows broken jobs once each, quality scores apart, people's asks apart."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from operating import ops_alarms, ops_known, ops_triage

NOW = datetime(2026, 12, 13, 23, 0, tzinfo=timezone.utc)


def inc(key, level="high", opened="2026-12-13T10:00:00Z", line=None):
    return {"key": key, "level": level, "opened_at": opened, "line": line or key}


# the 12-13 live open list's shapes (lines shortened)
LIVE = [
    inc("unit:plx-suite.service", opened="2026-12-13T07:46:20Z"),
    inc("timer_late:box:system:plx-suite.timer", opened="2026-12-13T04:51:18Z"),
    inc("unit:user:plx-host-drift.service"),
    inc("timer_late:box:user:plx-host-drift.timer"),
    inc("unit_failed:sb4ec:system:uat-ops-digest-page.service"),
    inc("timer_late:sb4ec:system:uat-ops-digest-page.timer"),
    inc("timer_skipped:box:system:plx-business-views.timer", level="warning"),
    inc("view_behind:staff", level="warning"),
    inc("view_behind:mission_control_items", level="warning"),
    inc("disk_used:box:/boot", level="critical"),
    inc("numbers_check"),
    inc("source_coverage"),
    inc("unit:plx-source-coverage.service"),
    inc("capture_undecided_list", level="warning"),
    inc("some_new_check_nobody_classified"),
]


# the pass's checks behind the two scores: measured numbers below their targets
CHECKS = [{"name": "numbers_check", "state": "breach", "value": 15, "target": 0},
          {"name": "source_coverage", "state": "breach", "value": 7, "target": 0}]


class TriageTest(unittest.TestCase):
    def test_one_incident_per_failing_job_and_nothing_dropped(self):
        got = ops_triage.apply({"open": [dict(i) for i in LIVE], "checks": CHECKS})
        keys = [i["key"] for i in got["open"]]
        self.assertIn("unit:plx-suite.service", keys)
        self.assertNotIn("timer_late:box:system:plx-suite.timer", keys)
        suite = next(i for i in got["open"] if i["key"] == "unit:plx-suite.service")
        self.assertEqual(suite["opened_at"], "2026-12-13T04:51:18Z")     # the first sign
        self.assertEqual([a["key"] for a in suite["also"]], ["timer_late:box:system:plx-suite.timer"])
        self.assertEqual(suite["job"], {"host": "box", "scope": "system", "unit": "plx-suite"})
        # user scope and Spark hosts are their own jobs; a box job of the same name is not merged
        self.assertIn("unit:user:plx-host-drift.service", keys)
        self.assertIn("unit_failed:sb4ec:system:uat-ops-digest-page.service", keys)
        # a job's late output is the job: views behind ride with the skipped views timer
        views = next(i for i in got["open"] if i.get("job", {}).get("unit") == "plx-business-views")
        self.assertEqual(len(views["also"]), 2)
        # every incident is shown exactly once: in open (lead or also) or in quality
        shown = keys + [a["key"] for i in got["open"] for a in i.get("also", [])] + \
            [i["key"] for i in got["quality"]]
        self.assertEqual(sorted(shown), sorted(i["key"] for i in LIVE))
        self.assertEqual(len(shown), len(set(shown)))

    def test_quality_scores_are_apart_and_an_unknown_check_stays_broken(self):
        got = ops_triage.apply({"open": [dict(i) for i in LIVE], "checks": CHECKS})
        self.assertEqual({i["key"] for i in got["quality"]}, {"numbers_check", "source_coverage"})
        self.assertTrue(all(i["measures"] for i in got["quality"]))
        keys = {i["key"] for i in got["open"]}
        # the job that measures quality failing is broken; its score is not
        self.assertIn("unit:plx-source-coverage.service", keys)
        self.assertIn("some_new_check_nobody_classified", keys)
        self.assertIn("disk_used:box:/boot", keys)

    def test_a_score_check_that_could_not_run_is_broken_not_quality(self):
        """Review 12-13: numbers_check 'could not run' (value None) went to quality and the
        release gate never saw it. Only a measured value below target is a score; None, a
        check this pass did not report, or a non-breach state stays broken."""
        cases = {"could not run": {"name": "numbers_check", "state": "breach", "value": None},
                 "unknown": {"name": "numbers_check", "state": "unknown", "value": None},
                 "a bool is no measure": {"name": "numbers_check", "state": "breach", "value": True}}
        for label, check in cases.items():
            got = ops_triage.apply({"open": [inc("numbers_check", line="the number check could not run")],
                                    "checks": [check]})
            self.assertEqual([i["key"] for i in got["open"]], ["numbers_check"], label)
            self.assertEqual(got["quality"], [], label)
        got = ops_triage.apply({"open": [inc("numbers_check")]})          # no check reported
        self.assertEqual(len(got["open"]), 1)
        got = ops_triage.apply({"open": [inc("numbers_check")],
                                "checks": [{"name": "numbers_check", "state": "breach", "value": 15}]})
        self.assertEqual(([i["key"] for i in got["quality"]], got["open"]), (["numbers_check"], []))

    def test_the_worst_level_wins_when_a_timer_is_worse_than_its_service(self):
        got = ops_triage.apply({"open": [inc("unit:plx-x.service", "warning"),
                                         inc("timer_late:box:system:plx-x.timer", "critical")]})
        self.assertEqual(len(got["open"]), 1)
        self.assertEqual((got["open"][0]["key"], got["open"][0]["level"]),
                         ("unit:plx-x.service", "critical"))

    def test_malformed_keys_are_not_jobs(self):
        for key in ("timer_late:box:plx-x.timer", "unit:", "unit_failed:a:b:", "timer_late:a:b:c"):
            self.assertIsNone(ops_triage.job_of(key), key)

    def test_waiting_on_a_named_person_leaves_open_with_the_exact_ask(self):
        entry = {"key": "unit_failed:sb4ec:system:uat-ops-digest-page.service", "owner": "Vince",
                 "why": "his staging pager", "until": "2026-12-20T05:00:00Z",
                 "waiting_on": "Vince", "ask": "Check the pager on sb4ec."}
        with tempfile.TemporaryDirectory() as tmp:
            known = Path(tmp) / "known.json"
            known.write_text(json.dumps([entry, dict(entry, key="x", waiting_on=" ", ask="a")]))
            state = Path(tmp) / "state"
            (state / ops_alarms.ALARM_DIR).mkdir(parents=True)
            (state / ops_alarms.ALARM_DIR / ops_alarms.STATUS_FILE).write_text(json.dumps(
                {"schema": ops_alarms.STATUS_SCHEMA, "checked_at": "2026-12-13T22:58:00Z",
                 "open": [dict(i) for i in LIVE] + [inc("x")], "recovered": [], "checks": CHECKS}))
            with mock.patch.object(ops_known.apply, "__defaults__", (None, known)):
                shown = ops_alarms.read_status(state, NOW)
        waiting = shown["waiting"]
        self.assertEqual([w["key"] for w in waiting], [entry["key"]])
        self.assertEqual((waiting[0]["known"]["waiting_on"], waiting[0]["known"]["ask"]),
                         ("Vince", "Check the pager on sb4ec."))
        keys = {i["key"] for i in shown["open"]}
        # the whole job waits (its late timer rides along), nothing of it is shown as broken
        self.assertNotIn(entry["key"], keys)
        self.assertEqual([a["key"] for a in waiting[0]["also"]],
                         ["timer_late:sb4ec:system:uat-ops-digest-page.timer"])
        # quality scores stay apart even when nobody owns them
        self.assertEqual({i["key"] for i in shown["quality"]}, {"numbers_check", "source_coverage"})
        # a blank person is no route: that alarm stays where it was
        self.assertIn("x", {i["key"] for i in shown["open"] + shown["known"]})
        self.assertTrue(shown["running"])


if __name__ == "__main__":
    unittest.main()
