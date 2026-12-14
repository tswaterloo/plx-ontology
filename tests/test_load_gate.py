"""The bounded load gate (``deploy/ops/guards/load_gate.py``): a timer's run is skipped
while the box is loaded, never longer than its bound (12-01: an unbounded gate skipped
``plx-business-views`` from 10:39 AM to 1:07 PM ET and Insights was hours old), and every
load gate in deploy/ is that one, bounded under the timer's own skip alarm."""
from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
import os
from pathlib import Path
import re
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "deploy" / "ops" / "guards" / "load_gate.py"
HOST = ROOT / "deploy" / "systemd" / "host"


def _gate():
    import importlib.util
    spec = importlib.util.spec_from_file_location("load_gate", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LoadGate(unittest.TestCase):
    def setUp(self):
        self.gate = _gate()
        self.dir = Path(tempfile.mkdtemp())
        self.load = self.dir / "loadavg"

    def run_gate(self, load, *extra, io_full=1.5):
        if load is None:
            self.load.write_text("garbage\n")
        else:
            self.load.write_text(f"{load} 1.0 1.0 2/300 999\n")
        psi = self.dir / "io"
        psi.write_text("garbage\n" if io_full is None else
                       f"some avg10=40.00 avg60=40.00 avg300=40.00 total=1\n"
                       f"full avg10=0.00 avg60={io_full:.2f} avg300=0.00 total=1\n")
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.gate.main(["--unit", "plx-business-views", "--max-load", "12",
                                   "--run-after", "45", "--state-dir", str(self.dir / "s"),
                                   "--loadavg", str(self.load), "--pressure", str(psi), *extra])
        return code, out.getvalue()

    def test_disk_pressure_is_load_under_the_same_bound(self):
        """12-01: /data2 at its IOPS cap, IO full avg60 23-36%, load only 13-14."""
        self.assertEqual(self.run_gate(3.0, io_full=31.0)[0], 0)    # nothing on record: runs
        code, said = self.run_gate(3.0, io_full=31.0)
        self.assertEqual(code, 1)
        self.assertIn("skipped: IO stalled 31% of the last minute > 10%; last run 0 min ago", said)
        code, said = self.run_gate(14.0, io_full=31.0)
        self.assertIn("load 14.0 > 12, IO stalled 31%", said)
        self.assertEqual(self.run_gate(3.0, "--max-io-full", "40", io_full=31.0)[0], 0)
        self.age(45)
        code, said = self.run_gate(3.0, io_full=31.0)               # the bound holds for IO too
        self.assertEqual(code, 0)
        self.assertIn("run anyway: IO stalled 31%", said)
        code, said = self.run_gate(3.0, io_full=None)               # unreadable: said, runs
        self.assertEqual(code, 0)
        self.assertIn("IO pressure unreadable", said)

    def age(self, minutes):
        stamp = self.dir / "s" / "plx-business-views"
        then = stamp.stat().st_mtime - minutes * 60
        os.utime(stamp, (then, then))

    def test_a_loaded_box_skips_only_until_the_bound_then_runs(self):
        code, said = self.run_gate(14.8)          # nothing on record: runs, stamps
        self.assertEqual(code, 0, said)
        self.assertIn("no run on record", said)
        code, said = self.run_gate(14.8)          # just ran: skipped, says until when
        self.assertEqual(code, 1)
        self.assertIn("skipped: load 14.8 > 12; last run 0 min ago; runs at the latest in 45",
                      said)
        self.age(44)
        self.assertEqual(self.run_gate(15.0)[0], 1)
        self.age(1)                               # 45 min: the bound
        code, said = self.run_gate(15.0)
        self.assertEqual(code, 0)
        self.assertIn("run anyway: load 15.0 > 12 but last run 45 min ago", said)
        self.assertEqual(self.run_gate(15.0)[0], 1)   # the run anyway restarted the bound
        code, said = self.run_gate(11.9)          # quiet box: always runs
        self.assertEqual((code, said.split(":")[0]), (0, "run"))

    def test_sub_minute_timer_jitter_at_bound_runs(self):
        self.assertEqual(self.run_gate(15.0)[0], 0)
        self.age(44.2)                            # 48 s left: still skips
        self.assertEqual(self.run_gate(15.0)[0], 1)
        self.age(0.6)                             # 44.8 min elapsed (12 s left, rounds to 0 min): runs
        code, said = self.run_gate(15.0)
        self.assertEqual(code, 0, said)
        self.assertIn("run anyway:", said)

    def started(self, every):
        """The clock moves ``every`` minutes to the timer's next start: both stamps age."""
        for name in ("plx-business-views", "plx-business-views.checked"):
            stamp = self.dir / "s" / name
            if stamp.exists():
                then = stamp.stat().st_mtime - every * 60
                os.utime(stamp, (then, then))

    def test_the_bound_holds_at_the_timers_own_starts(self):
        """12-13: a 30-min timer with a 45-min bound skipped at 30 min and ran at 60, saying
        "runs at the latest in 15 min"; the views it refreshes went past their 60-min alarm on
        every loaded hour. A skip now never carries the unit past the bound to its next start."""
        for every, runs in ((30, [True, True, True, True, True]),
                            (15, [True, False, False, True, False, False, True])):
            with self.subTest(every=every):
                for f in (self.dir / "s").glob("*"):
                    f.unlink()
                got = []
                for i in range(len(runs)):
                    if i:
                        self.started(every)
                    code, said = self.run_gate(15.0)
                    got.append(code == 0)
                    if i == 1 and every == 15:
                        self.assertIn("runs at the latest in 30 min (next start in about 15 min)",
                                      said)
                self.assertEqual(got, runs)
                if every == 30:
                    self.assertIn("next start is about 30 min away, past the bound of 45 min", said)

    def test_with_no_earlier_start_on_record_the_bound_alone_decides(self):
        self.assertEqual(self.run_gate(15.0)[0], 0)
        (self.dir / "s" / "plx-business-views.checked").unlink()
        self.age(30)
        code, said = self.run_gate(15.0)
        self.assertEqual(code, 1)
        self.assertIn("no earlier start on record, so at the bound", said)

    def test_what_it_cannot_read_or_write_runs_and_is_said(self):
        code, said = self.run_gate(None)
        self.assertEqual(code, 0)
        self.assertIn("load unreadable", said)
        blocked = self.dir / "blocked"
        blocked.write_text("a file where the stamp directory should be")
        out = io.StringIO()
        self.load.write_text("30.0 1 1 1/1 1\n")
        with redirect_stdout(out):
            code = self.gate.main(["--unit", "u", "--max-load", "12", "--run-after", "45",
                                   "--state-dir", str(blocked), "--loadavg", str(self.load)])
        self.assertEqual(code, 0)
        self.assertIn("stamp not written", out.getvalue())
        for bad in (["--unit", "../etc", "--max-load", "12", "--run-after", "45"],
                    ["--unit", "u", "--max-load", "12", "--run-after", "0"]):
            with redirect_stdout(io.StringIO()) as said:
                self.assertEqual(self.gate.main(bad + ["--loadavg", str(self.load)]), 0)
            self.assertIn("gate arguments refused", said.getvalue())


class EveryLoadGateIsBounded(unittest.TestCase):
    """Ratchet: no unbounded ``/proc/loadavg`` gate in deploy/; each bounded gate lets its
    unit run before the timer's skip alarm (``expected-intervals.json`` skip_h, else late_h)
    would fire."""

    def test_every_gate_is_the_bounded_one_under_its_timers_skip_alarm(self):
        intervals = json.loads((ROOT / "deploy/ops/expected-intervals.json").read_text())
        timers = {}
        for host in intervals["timers"].values():
            for scope in host.values():
                timers.update(scope)
        gates = 0
        for path in sorted((ROOT / "deploy").rglob("*")):
            if not path.is_file() or path.suffix not in (".conf", ".service"):
                continue
            for line in path.read_text().splitlines():
                if not line.startswith("ExecCondition="):
                    continue
                self.assertNotIn("/proc/loadavg", line, f"{path}: an unbounded load gate")
                m = re.search(r"load_gate\.py --unit %N --max-load ([0-9.]+) --run-after "
                              r"([0-9.]+)$", line)
                if "load_gate" not in line:
                    continue
                self.assertIsNotNone(m, f"{path}: {line}")
                unit = path.parent.name.removesuffix(".service.d")
                row = timers.get(unit + ".timer")
                self.assertIsNotNone(row, f"{unit}.timer has no expected-intervals row")
                bound_h = float(row.get("skip_h", row["late_h"]))
                self.assertLess(float(m.group(2)), bound_h * 60, f"{path}: {line}")
                gates += 1
        # 11: plx-alerts' gate left with the unit (rule alerts retired 12-09, 8a37c267ee); the
        # floor proves the scan found the gates, it is no count to keep up
        self.assertGreaterEqual(gates, 11)


if __name__ == "__main__":
    unittest.main()
