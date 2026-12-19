"""deploy/ops/runbook/live_pg_window.sh: the window that stops the delta timers writes the
alarms' maintenance marker before they stop and removes its own when they are back; another
window's marker is never touched (12-18: a quiesce without the marker opened 82 alarms)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/ops/runbook/live_pg_window.sh"


class LivePgWindowMarker(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = self.tmp / "state"
        (self.state / "ops-alarms").mkdir(parents=True)
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        calls = self.tmp / "calls"
        # sudo/systemctl stand-ins: record each stop/start and the marker seen at that moment
        (bin_ / "sudo").write_text('#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n')
        (bin_ / "systemctl").write_text(
            "#!/bin/sh\n"
            f'case "$1" in show) echo inactive ;; *) m=none; [ -e "{self.state}/ops-alarms/'
            f'maintenance.json" ] && m=marker; echo "$1 $m" >> "{calls}" ;; esac\n')
        for f in ("sudo", "systemctl"):
            (bin_ / f).chmod(0o755)
        self.calls = calls
        self.env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}",
                    "PLX_STATE_DIR": str(self.state), "LPW_DIR": str(self.tmp),
                    "LPW_LOG": str(self.tmp / "log"), "PYTHONPATH": str(ROOT)}

    def run_window(self, *cmd):
        return subprocess.run(["bash", str(SCRIPT), "t1", *cmd], env=self.env,
                              capture_output=True, text=True, timeout=120)

    def test_marker_covers_the_stop_and_goes_with_the_window(self):
        mark = self.state / "ops-alarms/maintenance.json"
        seen = self.tmp / "seen.json"
        got = self.run_window("cp", str(mark), str(seen))
        self.assertEqual(got.returncode, 0, (self.tmp / "log").read_text())
        held = json.loads(seen.read_text())
        self.assertIn("live_pg_window t1", held["reason"])
        self.assertIn("timer_not_scheduled:box:system:plx-delta.timer", held["keys"])
        self.assertIn("plx-ontology-pg-follow.service", held["units"])
        self.assertEqual(self.calls.read_text().split("\n")[:2], ["stop marker", "start marker"])
        self.assertFalse(mark.exists())          # its own marker removed at the end

    def test_another_windows_marker_is_kept(self):
        mark = self.state / "ops-alarms/maintenance.json"
        other = {"reason": "cold pool move", "set_at": "2026-12-18T22:45:18Z",
                 "until": "2026-12-19T00:45:18Z"}
        mark.write_text(json.dumps(other))
        got = self.run_window("true")
        self.assertEqual(got.returncode, 0)
        self.assertEqual(json.loads(mark.read_text()), other)


if __name__ == "__main__":
    unittest.main()
