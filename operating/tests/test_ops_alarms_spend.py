"""Model spend per job (``operating.ops_alarms_spend``) on a made-up usage directory.

Checked at the boundary: the dollars per job and hour equal what ``usage_report`` sums from the
same lines; a pass reads only what was added (a half-written line waits); a job's complete hour far
above its own usual breaches (the 2026-12-02 shape: $23.55 against about $0.60), a small job's
jump or a big job at its usual does not; unreadable lines are counted and said; no meter
directory is no check, an unreadable one is an ``unknown``; 1/10/60 jobs lose no row."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from operating import ops_alarms_spend as sp
from operating import usage_report

NOW = datetime(2026, 12, 2, 17, 20, tzinfo=timezone.utc)


def line(source: str, when: datetime, usd: float, caller: str = "operating.agent_session",
         model: str = "claude-opus-5-5") -> str:
    return json.dumps({"kind": "event", "name": "api_request", "ts": when.isoformat(),
                       "res": {"plx.source": source, "plx.caller": caller},
                       "attrs": {"model": model, "cost_usd": usd, "input_tokens": 1}}) + "\n"


def noise(when: datetime) -> str:      # the meter's other lines (metrics) are most of a day's file
    return json.dumps({"kind": "metric", "name": "t3_orchestration_effect_claims_total",
                       "rx": when.isoformat(), "res": {}, "attrs": {}}) + "\n"


class Spend(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.usage = self.root / "usage"
        self.usage.mkdir()
        self.state = self.root / "state"
        self.env = {sp.USAGE_DIR_ENV: str(self.usage)}

    def write(self, lines: list[str], day: datetime = NOW, mode: str = "w") -> Path:
        path = self.usage / f"usage-{day:%Y%m%d}.jsonl"
        with open(path, mode, encoding="utf-8") as fh:
            fh.write("".join(lines))
        return path

    def typical_day(self, source: str = "plx-autopilot-fast-serve", usd: float = 0.6,
                    hours: int = 12) -> list[str]:
        return [line(source, NOW.replace(minute=30) - timedelta(hours=h), usd)
                for h in range(2, 2 + hours)]

    def test_dollars_per_job_equal_what_the_usage_report_sums(self):
        lines = self.typical_day() + [noise(NOW), line("plx-api", NOW - timedelta(hours=3), 1.25,
                                                       "operator_api.ask_cover", "claude-sonnet-5-5")]
        self.write(lines)
        sp.update(self.state, NOW, self.env)
        got = sp.read(self.state, NOW)
        self.assertEqual(got["status"], "ok")
        report = usage_report.summarize(
            usage_report.read(str(self.usage), NOW - timedelta(hours=24)), [], False)["total"]["cost"]
        self.assertAlmostEqual(got["total_usd"], round(report, 2), places=2)
        by = {(j["source"], j["caller"], j["model"]): j for j in got["jobs"]}
        self.assertEqual(by[("plx-api", "operator_api.ask_cover", "claude-sonnet-5-5")]["usd"], 1.25)
        self.assertEqual(by[("plx-autopilot-fast-serve", "operating.agent_session",
                             "claude-opus-5-5")]["requests"], 12)
        self.assertEqual(got["jobs"][0]["source"], "plx-autopilot-fast-serve")     # dearest first

    def test_a_pass_reads_only_what_was_added_and_a_half_written_line_waits(self):
        path = self.write(self.typical_day(hours=3))
        sp.update(self.state, NOW, self.env)
        first = sp.read(self.state, NOW)["total_usd"]
        sp.update(self.state, NOW, self.env)                       # nothing new: nothing counted twice
        self.assertEqual(sp.read(self.state, NOW)["total_usd"], first)
        whole = line("plx-api", NOW - timedelta(minutes=70), 2.0)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(whole[: len(whole) // 2])                      # a line still being written
        sp.update(self.state, NOW, self.env)
        self.assertEqual(sp.read(self.state, NOW)["total_usd"], first)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(whole[len(whole) // 2:])
        sp.update(self.state, NOW, self.env)
        self.assertAlmostEqual(sp.read(self.state, NOW)["total_usd"], first + 2.0, places=2)

    def test_the_spike_of_12_02_breaches_and_the_usual_hour_does_not(self):
        spike = self.typical_day() + [line("plx-autopilot-fast-serve", NOW - timedelta(hours=1),
                                           23.55)]
        self.write(spike)
        found = sp.spend_checks(self.state, NOW, self.env)[0]
        self.assertEqual((found["name"], found["state"], found["level"]), (sp.NAME, "breach", "high"))
        self.assertIn("plx-autopilot-fast-serve $23.55", found["detail"])
        self.assertIn("usually $0.60", found["detail"])
        calm = self.root / "calm"
        calm.mkdir()
        (calm / f"usage-{NOW:%Y%m%d}.jsonl").write_text(
            "".join(self.typical_day() + [line("plx-autopilot-fast-serve",
                                               NOW - timedelta(hours=1), 0.7)]))
        ok = sp.spend_checks(self.root / "state2", NOW, {sp.USAGE_DIR_ENV: str(calm)})[0]
        self.assertEqual(ok["state"], "ok")

    def test_a_big_job_at_its_usual_hour_and_a_small_job_jumping_do_not_breach(self):
        lines = self.typical_day("login-user", 40.0) + [
            line("login-user", NOW - timedelta(hours=1), 45.0),                  # over the floor, near its usual
            *[line("plx-reply-drafts", NOW - timedelta(hours=2 + h), 0.2) for h in range(6)],
            line("plx-reply-drafts", NOW - timedelta(hours=1), 3.0)]            # 15x its usual, under the floor
        self.write(lines)
        self.assertEqual(sp.spend_checks(self.state, NOW, self.env)[0]["state"], "ok")

    def test_a_service_logins_asks_are_its_own_job_never_the_apis(self):
        # 12-15: the quality watch's Ask bank ($14 in an hour, 23 sessions) was metered as
        # plx-api (usually $0.43/h) and alarmed as a plx-api spike. A session run for a
        # service login is metered as <unit>/<service>; the unit's own hour stays its own.
        from operating.agent_environment import TELEMETRY, agent_environment

        def source_of(for_service):
            env = agent_environment({TELEMETRY: "1", "OTEL_RESOURCE_ATTRIBUTES":
                                     "plx.source=plx-api,plx.host=box"},
                                    for_service=for_service, require=False)
            attrs = dict(p.split("=", 1) for p in env["OTEL_RESOURCE_ATTRIBUTES"].split(","))
            return attrs["plx.source"], attrs.get("plx.via")
        self.assertEqual(source_of(None), ("plx-api", None))
        walk, via = source_of("ops_walk")
        self.assertEqual((walk, via), ("plx-api/ops_walk", "plx-api"))
        night = [line("plx-api", NOW - timedelta(hours=h, minutes=-30), 0.43) for h in range(1, 25)]
        lines = night + [line(walk, NOW - timedelta(hours=24, minutes=-30), 14.0),   # last night
                         line(walk, NOW - timedelta(hours=1, minutes=-30), 14.0)]    # tonight
        self.write(lines)
        found = sp.spend_checks(self.state, NOW, self.env)[0]
        self.assertEqual(found["state"], "ok", found["detail"])
        by = {j["source"]: j["usd"] for j in sp.read(self.state, NOW, hours=2)["jobs"]}
        self.assertEqual((by["plx-api"], by[walk]), (0.86, 14.0))
        # the same calls metered as the unit's own: the spike the owner saw
        merged = self.root / "merged"
        merged.mkdir()
        same = [ln.replace(f'"{walk}"', '"plx-api"') for ln in lines]
        (merged / f"usage-{NOW:%Y%m%d}.jsonl").write_text("".join(same))
        hot = sp.spend_checks(self.root / "state3", NOW, {sp.USAGE_DIR_ENV: str(merged)})[0]
        self.assertEqual(hot["state"], "breach")
        self.assertIn("plx-api $14.43", hot["detail"])

    def test_a_new_job_over_the_floor_breaches_on_the_floor_alone(self):
        self.write([line("plx-new-thing", NOW - timedelta(hours=1), 12.0)])
        found = sp.spend_checks(self.state, NOW, self.env)[0]
        self.assertEqual(found["state"], "breach")

    def test_unreadable_lines_are_counted_and_said_never_dropped_silently(self):
        self.write(self.typical_day(hours=2) + ["{\"name\": \"api_request\" not json\n",
                                                 json.dumps({"kind": "event", "name": "api_request",
                                                             "res": {}, "attrs": {}}) + "\n"])
        sp.update(self.state, NOW, self.env)
        self.assertEqual(sp.read(self.state, NOW)["unreadable_lines"], 2)

    def test_no_meter_is_no_check_and_an_unreadable_file_is_unknown(self):
        self.assertEqual(sp.spend_checks(self.state, NOW, {sp.USAGE_DIR_ENV: str(self.root / "none")}), [])
        self.write(self.typical_day(hours=2))
        with mock.patch.object(sp, "_scan", side_effect=PermissionError("denied")):
            found = sp.spend_checks(self.state, NOW, self.env)[0]
        self.assertEqual(found["state"], "unknown")
        self.assertIn("could not be read", found["detail"])
        nothing = sp.read(self.root / "never", NOW)
        self.assertEqual(nothing["status"], "unknown")

    def test_cardinality_no_job_row_is_lost_or_doubled(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.write([line(f"plx-job-{i}", NOW - timedelta(hours=2), 1.0 + i)
                            for i in range(n)])
                state = self.root / f"state{n}"
                sp.update(state, NOW, self.env)
                sp.update(state, NOW, self.env)
                got = sp.read(state, NOW)
                self.assertEqual(sorted(j["source"] for j in got["jobs"]),
                                 sorted(f"plx-job-{i}" for i in range(n)))
                self.assertAlmostEqual(got["total_usd"], sum(1.0 + i for i in range(n)), places=1)

    def test_the_status_pass_carries_the_check_and_a_label(self):
        from operating import ops_alarms
        self.assertEqual(ops_alarms.LABELS[sp.NAME], sp.LABEL)


if __name__ == "__main__":
    unittest.main()
