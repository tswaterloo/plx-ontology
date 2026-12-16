"""AUD-13 (audit B #2): the follow report fails when the embedded share of any kind is
below 95%. Expected to fail until DI-06 (the GPU backfill) has run."""
from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest import mock

from operating.embed import follow


class Conn:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=()):
        if sql == "SELECT to_regclass('search.vector_mode') IS NOT NULL":
            return mock.Mock(fetchone=lambda: (False,))
        assert "FROM search.chunks GROUP BY kind" in sql
        return mock.Mock(fetchall=lambda: self.rows)

    def close(self):
        pass


AUDIT = [("attachment", 186686, 93700), ("mail", 555189, 438600), ("record_text", 7511, 7496),
         ("sharepoint", 341015, 26300), ("teams", 199866, 12400), ("tiny", 3, 0)]


class Gate(unittest.TestCase):
    def test_kinds_below_95_percent_fail_and_the_report_names_them(self):
        out = follow.embedded_gate(Conn(AUDIT))
        self.assertEqual(out["status"], "fail")
        self.assertEqual(out["failing"], ["attachment", "mail", "sharepoint", "teams"])
        self.assertEqual(out["by_kind"]["mail"]["share"], round(438600 / 555189, 4))
        self.assertNotIn("tiny", out["failing"])   # three rows are not judged
        self.assertEqual(out["by_kind"]["record_text"]["share"], round(7496 / 7511, 4))

    def test_every_judged_kind_at_95_percent_passes_and_just_below_fails(self):
        self.assertEqual(follow.embedded_gate(Conn([("mail", 100, 95)]))["status"], "pass")
        self.assertEqual(follow.embedded_gate(Conn([("mail", 100, 94)]))["status"], "fail")
        self.assertEqual(follow.embedded_gate(Conn([]))["status"], "pass")   # nothing indexed
        out = follow.embedded_gate(Conn([("mail", 100, 99), ("record_words", 50000, 0)]))
        self.assertEqual(out["status"], "pass")
        self.assertEqual(out["overall_share"], 0.99)
        self.assertTrue(out["by_kind"]["record_words"]["lexical_only"])

    def test_an_unreadable_share_is_not_a_pass_and_the_state_says_unknown(self):
        with mock.patch.object(follow.st, "connect", side_effect=OSError("down")):
            out = follow._embedded_gate({})
        self.assertEqual((out["status"], out["error"]), ("unknown", "OSError"))
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with mock.patch.object(follow.st, "connect", return_value=Conn(AUDIT)):
                follow._embedded_gate({}, state)
            with mock.patch.object(follow.st, "connect", side_effect=OSError("down")):
                out = follow._embedded_gate({}, state, force=True)
            held = json.loads((state / follow.EMBEDDED_GATE_FILE).read_text())
        # the alarms read unknown, never the last fail left standing as current
        self.assertEqual((out["status"], held["status"], held["error"]),
                         ("unknown", "unknown", "OSError"))
        self.assertEqual(held["last_known"]["status"], "fail")


class StateFile(unittest.TestCase):
    """``<state>/search/embedded_gate.json``: the contract the alarms watch."""

    def test_the_recorded_gate_carries_status_time_basis_and_the_failing_kinds(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.assertTrue(follow.gate_due(state, now=lambda: 5000.0))
            gate = dict(follow.gate_from_counts(AUDIT), pending_hashes=7)
            follow.write_gate_state(state, gate, basis="standby_block_slices",
                                    now=lambda: 5000.0)
            held = json.loads((state / follow.EMBEDDED_GATE_FILE).read_text())
            self.assertEqual(
                {k: held[k] for k in ("version", "status", "checked_at", "basis",
                                      "failing", "pending_hashes")},
                {"version": 2, "status": "fail", "checked_at": 5000.0,
                 "basis": "standby_block_slices",
                 "failing": ["attachment", "mail", "sharepoint", "teams"],
                 "pending_hashes": 7})
            self.assertEqual(held["checked_at_iso"], "1970-01-01T01:23:20+00:00")
            self.assertEqual(held["pending_chunks"], sum(t - e for k, t, e in AUDIT))
            self.assertFalse(follow.gate_due(state, now=lambda: 5000.0 + 3599))
            self.assertTrue(follow.gate_due(state, now=lambda: 5000.0 + 3601))
            (state / follow.EMBEDDED_GATE_FILE).write_text("{not json")
            self.assertTrue(follow.gate_due(state, now=lambda: 5000.0))


class Eta(unittest.TestCase):
    """The shortfall's ETA comes from what the backlog did between the gate's own records."""

    def write(self, state, at, mail_embedded, mail_chunks=1000):
        return follow.write_gate_state(
            state, follow.gate_from_counts([("mail", mail_chunks, mail_embedded),
                                            ("teams", 100, 100)]),
            basis="t", now=lambda: float(at))

    def test_no_rate_falling_not_falling_and_at_the_bar(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            first = self.write(state, 0, 800)
            self.assertEqual(first["eta"]["short"], {"mail": 150})
            self.assertIn("no rate yet", first["eta"]["line"])
            self.assertIn("no rate yet", self.write(state, 1800, 830)["eta"]["line"])  # 30 min
            falling = self.write(state, 7200, 850)                   # 50 fewer in 2 h
            self.assertEqual(falling["eta"]["by_kind"]["mail"], {"short": 100, "per_h": 25.0,
                                                                 "hours": 4.0})
            self.assertIn("every kind at the 95% bar in about 4.0 h", falling["eta"]["line"])
            # new chunks arrived faster than vectors: the shortfall grew, no ETA, said
            grown = self.write(state, 10800, 860, mail_chunks=1200)
            self.assertIsNone(grown["eta"]["hours"])
            self.assertIn("not falling", grown["eta"]["line"])
            done = self.write(state, 14400, 960)
            self.assertEqual((done["status"], done["eta"]["line"]),
                             ("pass", "every judged kind is at the bar"))

    def test_the_history_keeps_one_day_whatever_the_number_of_runs(self):
        import tempfile
        from pathlib import Path
        for runs in (1, 10, 60):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                for n in range(runs):
                    held = self.write(state, n * 3600, min(940, 500 + n))
                self.assertEqual(len(held["history"]), min(runs, 25))
                self.assertEqual(held["history"][-1]["at"], (runs - 1) * 3600)
                if runs > 1:   # the rate is over the oldest record kept (at most a day back)
                    span = min(runs - 1, 24)
                    self.assertEqual(held["eta"]["by_kind"]["mail"]["per_h"], 1.0, span)

    def test_an_unknown_measure_keeps_the_history(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.write(state, 0, 800)
            held = follow.write_gate_state(state, {"status": "unknown", "error": "OSError"},
                                           basis="t", now=lambda: 3600.0)
            self.assertEqual(len(held["history"]), 1)
            self.assertNotIn("eta", held)
            self.assertIn("rate of the last 2.0 h", self.write(state, 7200, 900)["eta"]["line"])


@unittest.skipUnless(__import__("importlib.util").util.find_spec("psycopg"), "psycopg not installed")
class StandbyConflictExit(unittest.TestCase):
    """12-16: the Spark pass whose standby reads the WAL replay cancelled exits 75 with a
    said line (deploy/spark/search_follow.sh passes again); every other error still raises,
    and the same error off the Spark pass (the box's apply) is no conflict to excuse."""

    def test_only_the_spark_pass_turns_a_replay_cancel_into_a_said_not_run(self):
        import psycopg
        from operating.embed import follow_transport
        cancel = psycopg.errors.SerializationFailure(
            "canceling statement due to conflict with recovery")
        with mock.patch.object(follow_transport, "compute", side_effect=cancel):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = follow.main(["--state", "/nonexistent", "--mode", "layers",
                                    "--export-dir", "/nonexistent/out"])
        self.assertEqual(code, follow.STANDBY_CONFLICT_EXIT)
        said = json.loads(buf.getvalue())
        self.assertEqual(said["not_run"], "standby_conflict")
        self.assertIn("conflict with recovery", said["error"])
        for side, args in ((ValueError("bug"), ["--export-dir", "/nonexistent/out"]),
                           (cancel, ["--apply-dir", "/nonexistent/back"])):
            target = "compute" if "--export-dir" in args else "apply"
            with mock.patch.object(follow_transport, target, side_effect=side), \
                    self.assertRaises(type(side)):
                follow.main(["--state", "/nonexistent", "--mode", "layers", *args])


class Cached(unittest.TestCase):
    def test_the_scan_runs_at_most_once_an_hour_unless_forced(self):
        import tempfile
        from pathlib import Path
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(follow.st, "connect", side_effect=lambda dsn: Conn(AUDIT)) as c:
            state = Path(tmp)
            first = follow._embedded_gate({}, state, now=lambda: clock[0])
            clock[0] += 3599
            again = follow._embedded_gate({}, state, now=lambda: clock[0])
            self.assertEqual(c.call_count, 1)
            self.assertEqual((first.get("cached"), again["cached"], again["status"]),
                             (None, True, "fail"))
            clock[0] += 2
            follow._embedded_gate({}, state, now=lambda: clock[0])
            self.assertEqual(c.call_count, 2)
            follow._embedded_gate({}, state, force=True, now=lambda: clock[0])
            self.assertEqual(c.call_count, 3)


class InTheReport(unittest.TestCase):
    def run_main(self, rows, *extra, mode="layers"):
        with mock.patch.object(follow, "served", return_value={"generation": "g"}), \
                mock.patch.object(follow.config, "settings", return_value={}), \
                mock.patch.object(follow, "_exclusion",
                                  return_value=mock.Mock(unavailable=None)), \
                mock.patch.object(follow, "layers_follow"), \
                mock.patch.object(follow, "generation_follow"), \
                mock.patch.object(follow.st, "connect", return_value=Conn(rows)), \
                mock.patch("ontology.window_lock.skip_report", return_value=None):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = follow.main(["--state", "/nonexistent", "--mode", mode, *extra])
        return code, json.loads(buf.getvalue())

    def test_the_report_carries_the_gate_and_the_exit_stays_0_unless_strict(self):
        code, report = self.run_main(AUDIT)
        self.assertEqual((code, report["embedded_gate"]["status"]), (0, "fail"))
        code, report = self.run_main(AUDIT, "--embedded-gate-strict")
        self.assertEqual(code, 3)
        code, report = self.run_main([("mail", 100, 99)], "--embedded-gate-strict")
        self.assertEqual((code, report["embedded_gate"]["status"]), (0, "pass"))

    def test_a_generation_only_run_does_not_read_the_chunks(self):
        _code, report = self.run_main(AUDIT, mode="generation")
        self.assertNotIn("embedded_gate", report)


if __name__ == "__main__":
    unittest.main()
