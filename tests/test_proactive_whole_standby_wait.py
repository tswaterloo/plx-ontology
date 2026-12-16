"""deploy/spark/proactive_whole.sh waits out a Spark standby that is briefly behind (spark_run
exit 94) instead of failing the 4-hourly pass, within a stated bound taken from its own budget
(12-15 9:15 AM ET: the standby was 39 min behind, current again 2 min later; the unit failed)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

FAKE_SPARK_RUN = """#!/bin/bash
# counts calls; exits 94 (no usable standby) for the first $FAKE_STALE calls, then 0
n=$(( $(cat "$FAKE_DIR/calls" 2>/dev/null || echo 0) + 1 ))
echo $n > "$FAKE_DIR/calls"
echo "$*" >> "$FAKE_DIR/argv"
[ "$n" -le "$FAKE_STALE" ] && exit 94
exit 0
"""


class StandbyWaitTest(unittest.TestCase):
    def run_whole(self, stale: int, wait: int, refresh: int = 100
                  ) -> tuple[subprocess.CompletedProcess, list[str]]:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        spark = tmp / "deploy" / "spark"
        spark.mkdir(parents=True)
        shutil.copy(ROOT / "deploy/spark/proactive_whole.sh", spark / "proactive_whole.sh")
        (spark / "spark_run.sh").write_text(FAKE_SPARK_RUN)
        (spark / "spark_run.sh").chmod(0o755)
        (tmp / "cfg").mkdir()
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")}
        env.update(FAKE_DIR=str(tmp), FAKE_STALE=str(stale), WHOLE_SHA="0" * 40,
                   WHOLE_APPLY="0",                 # nothing writes an inbox
                   WHOLE_BUDGET_SECONDS="150",      # no time left for the vendor stage
                   WHOLE_REFRESH_SECONDS=str(refresh),
                   WHOLE_STANDBY_WAIT_SECONDS=str(wait), WHOLE_STANDBY_POLL_SECONDS="1")
        done = subprocess.run(["bash", str(spark / "proactive_whole.sh"), str(tmp / "state"),
                               str(tmp / "cfg" / "host.json"), str(tmp / "out")],
                              env=env, capture_output=True, text=True, timeout=60)
        argv = (tmp / "argv").read_text().splitlines() if (tmp / "argv").exists() else []
        return done, argv

    def test_a_standby_behind_for_a_moment_is_waited_out_and_the_pass_runs(self) -> None:
        done, argv = self.run_whole(stale=2, wait=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(argv), 3)
        self.assertIn("no usable standby on sb4ec; trying again in 1 s", done.stderr)
        # the wait is the pass's own time: its budget and refresh share shrink by it
        last = argv[-1].split()
        budget = int(last[last.index("--budget-seconds") + 1])
        refresh = int(last[last.index("--refresh-seconds") + 1])
        self.assertLess(budget, 150)
        self.assertEqual(150 - budget, 100 - refresh)

    def test_a_standby_that_stays_behind_fails_the_pass_said_after_the_bound(self) -> None:
        done, argv = self.run_whole(stale=1000, wait=2)
        self.assertEqual(done.returncode, 1)
        self.assertGreaterEqual(len(argv), 2)
        self.assertIn("the Spark pass did not run", done.stderr)

    def test_the_wait_never_takes_more_than_half_the_refresh_share(self) -> None:
        # a wait setting larger than the share is held to half of it (here 2 s, not 1000 s)
        done, argv = self.run_whole(stale=1000, wait=1000, refresh=4)
        self.assertEqual(done.returncode, 1)
        self.assertIn("of 2 s waited", done.stderr)
        self.assertLessEqual(len(argv), 4)


if __name__ == "__main__":
    unittest.main()
