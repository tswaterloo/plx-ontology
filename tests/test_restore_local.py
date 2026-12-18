"""The nightly restore test on the box (12-16, egress): ``spark_restore.restore_on("local", ...)``
sends nothing off the box (no ssh in any command), restores into a fresh throwaway cluster of its
own (socket only, never the live cluster's port or socket, no fsync, minimal WAL), at idle IO
priority, and removes that cluster whole afterwards, also when the restore fails. A restore
directory that is not a ``plx-restore`` folder is refused before anything runs (it is removed
with ``rm -rf``). Streaming the dump to sb4ec sent 8-11 GB a night out of AWS."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "backup"))
import spark_restore as sr  # noqa: E402


class FakeBox:
    """A runner that records every command and answers the restore's few reads."""

    def __init__(self, fail_on: str = ""):
        self.calls: list[list[str]] = []
        self.timeouts: list = []
        self.fail_on = fail_on

    def __call__(self, cmd, stdin=None, capture_output=True, text=True, timeout=None):
        self.calls.append(list(cmd))
        self.timeouts.append(timeout)
        script = cmd[-1]
        out = ""
        code = 0
        if "df -BG" in script:
            out = "  400G\n"
        elif "pg_available_extensions" in script:
            out = "plpgsql\nvector\n"
        elif "count(*)" in script:
            out = "a.t|3\n"
        if self.fail_on and self.fail_on in script:
            code = 1
        return subprocess.CompletedProcess(cmd, code, out, "pg_restore: error: boom" if code else "")


class LocalRestore(unittest.TestCase):
    def setUp(self):
        self.home = "/data2/plx-restore"
        self.env = mock.patch.dict(os.environ, {"PLX_RESTORE_LOCAL_HOME": self.home})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.dump = Path(__file__)   # any readable file: the fake runner never reads it

    def test_a_local_restore_sends_nothing_off_the_box_and_removes_its_cluster(self):
        box = FakeBox()
        got = sr.restore_on(sr.LOCAL, self.dump, {"a.t": 3, "b.u": None}, "plx_restore_test_1",
                            toc="1; 2 3 EXTENSION - pg_repack\n4; 5 6 TABLE a t\n", runner=box,
                            roles=["plx_rls_reader"])
        self.assertEqual(got, {"a.t": 3})
        for cmd in box.calls:
            self.assertNotIn("ssh", cmd[0])
            self.assertEqual(cmd[:6], ["ionice", "-c", "3", "nice", "-n", "15"])
        scripts = [c[-1] for c in box.calls]
        start = next(s for s in scripts if "initdb" in s)
        # a fresh throwaway cluster of its own: the old one removed first, socket only in its
        # own folder, never durable, minimal WAL (nothing for a standby)
        self.assertLess(start.index(f"rm -rf {self.home}/data"), start.index("initdb"))
        for setting in ("listen_addresses=", "fsync=off", "full_page_writes=off",
                        "wal_level=minimal", f"-k {self.home}/run"):
            self.assertIn(setting, start)
        self.assertTrue(all(f"PGHOST={self.home}/run" in s for s in scripts))
        self.assertFalse(any("/var/run/postgresql" in s or "PGPORT=5432" in s for s in scripts))
        self.assertTrue(any("df -BG --output=avail /data2 " in s for s in scripts))
        self.assertIn(f"-L {self.home}/plx_restore_test_1.list", next(
            s for s in scripts if "pg_restore" in s))
        self.assertIn(f"rm -rf {self.home}/data", scripts[-1])
        self.assertIn("dropdb --if-exists --force plx_restore_test_1", scripts[-1])

    def test_the_restore_and_count_run_to_the_unit_bound_and_the_rest_stay_bounded(self):
        # 12-17: a 2 h bound on the pg_restore step killed the nightly test while it built its
        # last indexes on a loaded box (the unit allows 4 h); the restore and the count are
        # bounded by the unit alone, every other step (start, roles, listing, cleanup) by
        # STEP_SECONDS (a hung step)
        box = FakeBox()
        sr.restore_on(sr.LOCAL, self.dump, {"a.t": 3}, "plx_restore_test_3",
                      toc="4; 5 6 TABLE a t\n", runner=box)
        by_step = list(zip((c[-1] for c in box.calls), box.timeouts))
        unbounded = [s for s, t in by_step if t is None]
        self.assertEqual(len(unbounded), 2, unbounded)
        self.assertIn("pg_restore --exit-on-error", unbounded[0])
        self.assertIn("count(*)", unbounded[1])
        self.assertTrue(all(t == sr.STEP_SECONDS or t == 600 for s, t in by_step
                            if s not in unbounded), by_step)

    def test_a_failed_restore_still_stops_and_removes_the_cluster(self):
        box = FakeBox(fail_on="pg_restore")
        with self.assertRaises(sr.SparkRestoreError):
            sr.restore_on(sr.LOCAL, self.dump, {"a.t": 3}, "plx_restore_test_2", runner=box)
        self.assertIn("-m fast stop", box.calls[-1][-1])
        self.assertIn(f"rm -rf {self.home}/data", box.calls[-1][-1])

    def test_the_disk_guard_runs_before_any_cluster_is_made(self):
        box = FakeBox()
        box_low = lambda *a, **k: (subprocess.CompletedProcess(a[0], 0, " 20G\n", "")  # noqa: E731
                                   if "df -BG" in a[0][-1] else box(*a, **k))
        with self.assertRaisesRegex(sr.SparkRestoreError, "disk_guard"):
            sr.restore_on(sr.LOCAL, self.dump, {"a.t": 3}, "plx_restore_test_3", runner=box_low)
        self.assertFalse(any("initdb" in c[-1] for c in box.calls))

    def test_a_restore_folder_that_is_not_plx_restore_is_refused_before_anything_runs(self):
        for bad in ("/", "/data2", "/data2/plx-restore/..", "relative/plx-restore",
                    "/data2/x;rm -rf ~/plx-restore", "/data2/plx-restore-old"):
            box = FakeBox()
            with mock.patch.dict(os.environ, {"PLX_RESTORE_LOCAL_HOME": bad}):
                with self.assertRaisesRegex(sr.SparkRestoreError, "PLX_RESTORE_LOCAL_HOME"):
                    sr.restore_on(sr.LOCAL, self.dump, {"a.t": 3}, "plx_restore_test_4",
                                  runner=box)
            self.assertEqual(box.calls, [], bad)

    def test_a_spark_restore_is_as_before(self):
        box = FakeBox()
        sr.restore_on("sb4ec", self.dump, {"a.t": 3}, "plx_restore_test_5", runner=box)
        self.assertTrue(all(c[0] == "ssh" and "sb4ec" in c for c in box.calls))
        start = next(c[-1] for c in box.calls if "initdb" in c[-1])
        self.assertNotIn("fsync=off", start)
        self.assertNotIn("rm -rf", start)

    def test_the_restore_test_unit_restores_on_the_box(self):
        unit = (ROOT / "deploy/backup/plx-restore-test.service").read_text()
        exec_line = next(ln for ln in unit.splitlines() if ln.startswith("ExecStart="))
        self.assertIn("PLX_RESTORE_REMOTE_HOST=local", exec_line)
        self.assertIn("IOSchedulingClass=idle", unit)


if __name__ == "__main__":
    unittest.main()
