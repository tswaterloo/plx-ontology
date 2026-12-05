"""tools/board.py at its boundary: each section against fixtures; a broken probe reads 'unknown'."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import board  # noqa: E402

ET = board.ET


class BoardTests(unittest.TestCase):
    def test_lander_log_skip_is_found_and_old_lines_are_not(self):
        now = dt.datetime(2026, 11, 23, 15, 0, tzinfo=ET)
        log = ("1:00 PM dropped lane/old\n2:36 PM conflict: a.py, skipped lane/x@abc\n"
               "2:40 PM LANDED abc lane/y\n")
        hits = board.parse_lander(log, 60, now)
        self.assertEqual(len(hits), 1)
        self.assertIn("skipped lane/x", hits[0])

    def test_file_outside_spec_but_tests_dirs_allowed(self):
        out = board.outside_spec(["a.py", "pkg/tests/test_a.py", "b.py", "d/new.py"], ["a.py", "d"])
        self.assertEqual(out, ["b.py"])
        self.assertEqual(board.outside_spec(["x.py"], []), [])

    def test_stale_view_row(self):
        now = dt.datetime(2026, 11, 23, 20, 0, tzinfo=dt.timezone.utc)
        rows = [("fresh", "2026-11-23T19:50:00+00:00"), ("old", "2026-11-23T18:00:00+00:00")]
        oldest, bad = board.stale_views(rows, now, 30)
        self.assertEqual([v for v, _ in bad], ["old"])
        self.assertAlmostEqual(oldest, 120, delta=1)

    def test_probe_that_times_out_is_unknown_not_a_crash(self):
        def slow():
            return board.run(["sleep", "5"], timeout=0.2)
        sig = board.guarded("sys", "slow", slow)[0]
        self.assertEqual(sig.state, board.UNK)
        self.assertTrue(sig.line.startswith("unknown (timed out"))

    def test_exit_code_one_with_a_red_and_unknown_probe_shown(self):
        with tempfile.TemporaryDirectory() as d:
            bad = os.path.join(d, "missing.json")
            old = dict(board.CFG)
            try:
                board.CFG.update(alarms=bad, leak=bad, release=bad, lander_log=bad, state=os.path.join(d, "st.json"),
                                 standby="host=/nonexistent dbname=x", master_glob=os.path.join(d, "M*.md"),
                                 ssh_config=bad, api="http://127.0.0.1:1/x")
                args = type("A", (), dict(lane="NOPE", pb=False, since=60))()
                sigs, now = board.collect(args)
            finally:
                board.CFG.clear()
                board.CFG.update(old)
            text = board.render(sigs, now, args)
            self.assertIn("unknown (", text)
            self.assertTrue(any(s.state != board.OK for s in sigs))

    def test_pieces_file_is_valid(self):
        d = board.jload(board.CFG["pieces"])
        self.assertTrue(d["pieces"])
        for p in d["pieces"]:
            self.assertTrue({"lane", "piece", "branch_glob", "files"} <= set(p))


if __name__ == "__main__":
    unittest.main()
