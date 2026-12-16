"""The warm-up process runs at the lowest CPU priority (12-16: it ran at nice 0 and 75% of a
core for 90 min inside the API's own control group beside a page p90 of 1.7 s)."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class WarmUpPriority(unittest.TestCase):
    def test_the_warm_up_process_runs_at_nice_19_and_says_so(self):
        # a process of its own, as the API's spawned child is: never this test's process
        out = subprocess.run(
            [sys.executable, "-c",
             "import os; from operator_api import warm_process as w; "
             "line = w.lowest_priority(); print(os.nice(0)); print(line); "
             "print(w.lowest_priority())"],
            cwd=ROOT, capture_output=True, text=True, timeout=60, check=True).stdout.split("\n")
        self.assertEqual(out[0], "19")
        self.assertEqual(out[1], "warm-up process at nice 19")
        self.assertEqual(out[2], "warm-up process at nice 19")   # again: stays, no error

    def test_the_child_lowers_itself_before_its_runtime_starts(self):
        src = (ROOT / "operator_api" / "warm_process.py").read_text()
        body = src[src.index("\ndef child("):]
        self.assertLess(body.index("lowest_priority()"), body.index("standby_reads.choose"))


if __name__ == "__main__":
    unittest.main()
