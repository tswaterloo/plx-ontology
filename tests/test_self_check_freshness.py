"""The hourly self-check's capture-age reader (deploy/ops/guards/self_check.sh), read from the
freshness alarm's capture_newest checks: each source reads as its real age (a source the alarm
could not judge keeps its age, marked "?"), and a status it cannot read is an ERROR(...)
naming the cause."""
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "ops" / "guards" / "self_check.sh"


def reader_source() -> str:
    text = SCRIPT.read_text()
    return re.search(r"<<'PY'\n(.*?)\nPY\n", text, re.S).group(1)


class SelfCheckFreshness(unittest.TestCase):
    def run_reader(self, paths: dict[str, str]) -> str:
        src = reader_source()
        for old, new in paths.items():
            self.assertIn(old, src)
            src = src.replace(old, new)
        done = subprocess.run([sys.executable, "-I", "-"], input=src, text=True,
                              capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_alarm_count_uses_the_full_report_with_separate_private_histories(self):
        source = SCRIPT.read_text().split("alarms=$(/usr/bin/python3 -I -c '", 1)[1].split("')", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "state.json").write_text('{"incidents": {}}')
            (home / "status.json").write_text('{"open": [{}, {}], "paused": [{}]}')
            source = source.replace("/data/plx-state/ops-alarms", tmp)
            result = subprocess.run([sys.executable, "-I", "-"], input=source, text=True,
                                    capture_output=True, timeout=60, check=True)
            self.assertEqual(result.stdout.strip(), "3")

    def test_fresh_store_reads_its_age_and_an_unreadable_one_is_an_error(self):
        # since 29ba445df4 (12-15) the line is read from the freshness alarm's own checks
        # (capture_newest:<source> in the alarm status), not from each store
        import json
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        checks = [{"name": "capture_newest:bc", "state": "ok", "value": 7 / 60},
                  {"name": "capture_newest:mail", "state": "breach", "value": 30.0},
                  {"name": "capture_newest:teams", "state": "unknown", "value": 3.0},
                  {"name": "capture_newest:bc:unknown_too_long", "state": "ok", "value": 1},
                  {"name": "disk_free", "state": "ok", "value": 99}]
        with tempfile.TemporaryDirectory() as tmp:
            status = Path(tmp) / "status.json"
            status.write_text(json.dumps({"checked_at": stamp, "checks": checks}))
            out = self.run_reader({"/data/plx-state/ops-alarms/status.json": str(status)})
            # each source its real age; a stale one said; one not judged keeps its age
            self.assertTrue(out.startswith("bc 7m, mail 30.0h STALE, teams 3.0h?"), out)
            self.assertNotIn("disk", out)
            self.assertNotIn("ALARM STATUS", out)
            old = (now - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
            status.write_text(json.dumps({"checked_at": old, "checks": checks[:1]}))
            out = self.run_reader({"/data/plx-state/ops-alarms/status.json": str(status)})
            self.assertRegex(out, r"^bc 7m \(ALARM STATUS 4[01] min old\)$")
            # no capture check at all, or no status to read: an ERROR naming the cause
            status.write_text(json.dumps({"checked_at": stamp, "checks": checks[-1:]}))
            out = self.run_reader({"/data/plx-state/ops-alarms/status.json": str(status)})
            self.assertTrue(out.startswith("ERROR(no capture_newest check"), out)
            gone = str(Path(tmp) / "missing.json")
            out = self.run_reader({"/data/plx-state/ops-alarms/status.json": gone})
        self.assertTrue(out.startswith("ERROR(FileNotFoundError: "), out)


if __name__ == "__main__":
    unittest.main()
