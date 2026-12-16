"""No timer's unit skips its run because the box is busy (owner 12-15/16).

A skip-while-loaded gate (``load_gate.py``, removed 12-16) never ran on a box whose 1-minute
load sits at 15-17 on 16 cores: ``plx-autopilot-follow`` was skipped 11 times in a row and its
timer went late, ``plx-comm-text`` skipped at 14.8 > 11.5. A background unit yields through its
weights (``plx-bg.slice``, ``Nice``, ``CPUWeight``/``IOWeight``) and is held only by a real
floor: its memory caps and the one disk floor (``operating.disk_budget``). This ratchet fails a
start condition that reads the load or pressure again, and checks that every box-protect
drop-in that lost its gate kept the disk floor and its memory caps.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
LOAD_READ = re.compile(r"loadavg|/proc/pressure|load_gate|--max-load|\buptime\b|nproc")
DISK_FLOOR = "ExecCondition=/data/venv/bin/python3 -m operating.disk_budget check 0"


def _unit_files():
    for path in sorted(DEPLOY.rglob("*")):
        if path.is_file() and path.suffix in (".conf", ".service"):
            yield path


class NoLoadGates(unittest.TestCase):
    def test_no_start_condition_reads_the_load(self):
        seen = 0
        for path in _unit_files():
            for line in path.read_text().splitlines():
                if not line.startswith(("ExecCondition=", "ExecStartPre=")):
                    continue
                seen += 1
                self.assertIsNone(LOAD_READ.search(line), f"{path}: a load gate: {line}")
        self.assertGreater(seen, 10, "the scan found no start conditions: wrong root?")
        self.assertFalse((DEPLOY / "ops" / "guards" / "load_gate.py").exists())

    def test_every_box_protect_unit_keeps_its_floors(self):
        drop_ins = sorted((DEPLOY / "systemd" / "host").glob("*.service.d/zzz-box-protect-*.conf"))
        self.assertGreaterEqual(len(drop_ins), 11)
        for conf in drop_ins:
            unit = conf.parent.name.removesuffix(".d")
            base = DEPLOY / "systemd" / unit
            text = conf.read_text() + (base.read_text() if base.exists() else "")
            self.assertIn(DISK_FLOOR, text, f"{unit}: the disk floor is its only skip")
            self.assertRegex(text, r"(?m)^MemoryMax=\S+", f"{unit}: no memory cap")
            self.assertRegex(text, r"(?m)^Slice=plx-bg\.slice$", f"{unit}: not in plx-bg.slice")

    def test_background_slice_yields_to_postgres_and_the_agents(self):
        bg = (DEPLOY / "systemd" / "plx-bg.slice").read_text()
        weight = int(re.search(r"(?m)^CPUWeight=(\d+)$", bg).group(1))
        self.assertLess(weight, 100, "plx-bg.slice must weigh less than the default 100")
        self.assertRegex(bg, r"(?m)^MemoryMax=\S+")


if __name__ == "__main__":
    unittest.main()
