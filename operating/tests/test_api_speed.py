"""The app-slowness alarms (``operating.api_speed``) at their boundary: what an API process
records reaches the alarm pass through its status file; a p90 past 2x its own week and its
floor is Broken only when it held for 15 min; a quiet hour, a week not yet measured or a
missing history is never a breach (said); Ask routes and probes never count; a script's Ask
never counts; the line names the slowest routes and the box's top consumers."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from operating import api_speed as sp

T0 = 1_800_000_000.0


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class ApiSpeed(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.clock = Clock(T0)
        self.rec = sp.Recorder(self.state / sp.DIR_NAME, clock=self.clock)
        self.usage = {"system.slice/plx-api.service": (0.0, 0.0),
                      "system.slice/plx-delta.service": (0.0, 0.0)}

    def cgroups(self):
        return dict(self.usage)

    def traffic(self, ms, n=30, route="/api/home", spread=280):
        for i in range(n):
            self.clock.t += spread / n
            self.rec.route(route, ms)
        self.rec.route("/api/health", 99999)         # probes never count
        self.rec.route("/api/ask", 99999)            # a streamed answer never counts
        self.rec.write()

    def check(self, name="api_route_speed"):
        got = {c["name"]: c for c in sp.alarm_checks(self.state, self.clock.t,
                                                     cgroups=self.cgroups)}
        return got[name]

    def week(self, ms):
        """A measured week: one judged pass every 5 min for 3.5 h."""
        for _ in range(42):
            self.traffic(ms)
            self.usage = {k: (c + 30, b + 1e6) for k, (c, b) in self.usage.items()}
            self.check()

    def test_slow_only_after_15_min_and_names_routes_and_consumers(self):
        self.week(200)
        self.traffic(3000, route="/api/po/{ref}")
        first = self.check()
        self.assertEqual(first["state"], "ok")       # one slow pass is not sustained...
        self.assertIn("over its line, not yet for 15 min", first["detail"])
        for _ in range(3):
            self.traffic(3000, route="/api/po/{ref}")
            self.usage["system.slice/plx-delta.service"] = (
                self.usage["system.slice/plx-delta.service"][0] + 900, 9e9)
            got = self.check()
        self.assertEqual(got["state"], "breach")     # ...three passes over 15 min are
        self.assertEqual(got["level"], "high")
        self.assertIn("7-day usual 200 ms", got["detail"])
        self.assertIn("/api/po/{ref} 3000 ms", got["detail"])
        self.assertIn("top CPU over the last 5 min: plx-delta.service", got["detail"])
        self.assertNotIn("/api/health", got["detail"])
        for _ in range(4):                           # 15 min of the usual speed again
            self.traffic(200)
        self.assertEqual(self.check()["state"], "ok")

    def test_fast_floor_and_quiet_hours_and_new_baselines_never_breach(self):
        self.week(100)
        for _ in range(4):
            self.traffic(900)                        # 9x the week but under 1 s
            got = self.check()
        self.assertEqual(got["state"], "ok")
        self.clock.t += 4000                         # an hour with 5 requests
        self.traffic(5000, n=5)
        got = self.check()
        self.assertEqual(got["state"], "unknown")
        self.assertIn("5 in the last 60 min, under the 20 judged", got["detail"])
        fresh = ApiSpeed("test_fast_floor_and_quiet_hours_and_new_baselines_never_breach")
        fresh.setUp()
        fresh.traffic(5000)
        got = fresh.check()
        self.assertEqual(got["state"], "unknown")
        self.assertIn("baseline still being built (0 of 36", got["detail"])

    def test_a_sparse_window_widens_and_says_so(self):
        self.traffic(150, n=20, spread=3000)         # 20 requests over 50 min
        got = self.check()
        self.assertIn("the newest 20 of the last 60 min", got["detail"])

    def test_ask_first_words_against_its_week(self):
        for _ in range(42):
            for _ in range(8):
                self.clock.t += 30
                self.rec.first_words(20000)
            self.traffic(100)
            self.check("ask_first_words")
        for _ in range(4):
            for _ in range(8):
                self.clock.t += 30
                self.rec.first_words(90000)
            self.traffic(100)
            got = self.check("ask_first_words")
        self.assertEqual(got["state"], "breach")
        self.assertIn("Ask first words p90 90 s", got["detail"])
        self.assertIn("7-day usual 20 s", got["detail"])

    def test_no_api_status_means_no_check_and_cardinality(self):
        self.assertEqual(sp.alarm_checks(self.state, T0, cgroups=self.cgroups), [])
        for n in (1, 10, 60):                        # each request counted once
            rec = sp.Recorder(Path(tempfile.mkdtemp()) / sp.DIR_NAME, clock=Clock(T0))
            for _ in range(n):
                rec.route("/api/me", 5)
            rec.write()
            body = json.loads(next(rec.directory.glob("status-*.json")).read_text())
            self.assertEqual(len(body["routes"]), n)


class FirstWordsOnlyForPeople(unittest.TestCase):
    def test_simple_ask_records_people_and_not_scripts(self):
        text = (Path(__file__).resolve().parents[2] / "operator_api" / "simple_ask.py").read_text()
        i = text.index("api_speed.first_words(")
        guard = text[text.rindex("if not work_log.MACHINE_ASK.get()", 0, i):i]
        self.assertIn('"service"', guard)


if __name__ == "__main__":
    unittest.main()
