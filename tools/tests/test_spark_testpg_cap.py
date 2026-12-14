"""The Sparks' throwaway test Postgres starts under a memory cap (12-11: an uncapped test backend
grew to 33 GB on s7d3d beside the Ask's standby). Run with a stand-in systemd-run that records its
arguments: the cap is passed on every start, and without user systemd the start says it is uncapped."""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "spark" / "spark_test_remote.sh"


def pg_start_fn() -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    got = re.search(r"^pg_start\(\) \{\n.*?^\}\n", text, re.S | re.M)
    assert got, "pg_start() not found"
    return got.group(0)


class TestPgCap(unittest.TestCase):
    def run_start(self, systemd_ok: bool, env: dict) -> tuple[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            bin_ = Path(tmp) / "bin"
            bin_.mkdir()
            log = Path(tmp) / "calls"
            (bin_ / "systemd-run").write_text(
                "#!/bin/sh\n" + ("" if systemd_ok else "exit 1\n")
                + f'echo "systemd-run $*" >> {log}\n', encoding="utf-8")
            (bin_ / "pg_ctl").write_text(f'#!/bin/sh\necho "pg_ctl $*" >> {log}\n', encoding="utf-8")
            for f in bin_.iterdir():
                f.chmod(0o755)
            script = f'PG={bin_}; T={tmp}\n{pg_start_fn()}pg_start\n'
            got = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                 env={"PATH": f"{bin_}:/usr/bin:/bin", **env}, timeout=30)
            return (log.read_text() if log.exists() else ""), got.stderr

    def test_every_start_carries_the_memory_cap(self):
        calls, _ = self.run_start(True, {})
        start = [c for c in calls.splitlines() if "pg_ctl" in c and "start" in c and "systemd-run" in c]
        self.assertEqual(len(start), 1, calls)
        self.assertIn("-p MemoryHigh=12G", start[0])
        self.assertIn("-p MemoryMax=16G", start[0])
        calls, _ = self.run_start(True, {"SPARK_TESTPG_MEMORY_MAX": "20G"})
        self.assertIn("MemoryMax=20G", calls)

    def test_a_start_without_user_systemd_says_it_is_uncapped(self):
        calls, err = self.run_start(False, {})
        self.assertIn("pg_ctl", calls)
        self.assertIn("without its memory cap", err)


if __name__ == "__main__":
    unittest.main()
