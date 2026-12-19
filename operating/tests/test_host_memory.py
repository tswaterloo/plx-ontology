"""operating/host_memory.py as the release script runs it (python3 -I <file> mb): the warm
switch's memory reading is the alarms' one (MemAvailable plus the ZFS ARC above its floor)."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "host_memory.py"


class HostMemoryScript(unittest.TestCase):
    def run_mb(self, meminfo: str, arcstats: str | None):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "m").write_text(meminfo)
        if arcstats is not None:
            (tmp / "a").write_text(arcstats)
        return subprocess.run([sys.executable, "-I", str(SCRIPT), "mb", str(tmp / "m"),
                               str(tmp / "a")], capture_output=True, text=True, timeout=30)

    def test_the_arc_above_its_floor_is_added(self):
        got = self.run_mb("MemAvailable: 3628032 kB\n",             # 3543 MB (12-18 5:20 PM)
                          "c_min 4 2072688768\nsize 4 12882710920\n")
        self.assertEqual((got.returncode, got.stdout.strip()), (0, "13852"))   # 3543 + 10309

    def test_without_zfs_it_is_memavailable(self):
        got = self.run_mb("MemAvailable: 3628032 kB\n", None)
        self.assertEqual((got.returncode, got.stdout.strip()), (0, "3543"))

    def test_no_memavailable_fails_loudly(self):
        got = self.run_mb("MemTotal: 1 kB\n", None)
        self.assertEqual((got.returncode, got.stdout), (1, ""))
        self.assertIn("MemAvailable unreadable", got.stderr)


if __name__ == "__main__":
    unittest.main()
