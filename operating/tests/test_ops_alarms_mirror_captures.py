"""``mirror_capture_stalled``: a mirror capture in progress past the longest measured one and
no longer writing pages is a high alarm naming it (it pins the delta's scan cursor); a long
capture still writing pages, a short idle one and a finished one are not. Evidence:
isolated-fixture."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from operating import ops_alarms as oa
from operating import ops_alarms_mirror_captures as mc
from operating.ops_health import MIRROR_PATH

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def stamp(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")


class Stalled(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.mirror = self.state / MIRROR_PATH
        self.mirror.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.mirror)) as c, c:
            c.executescript(
                "CREATE TABLE capture (capture_id INTEGER PRIMARY KEY, relation TEXT, "
                "started_at TEXT, finished_at TEXT, page_count INTEGER);"
                "CREATE TABLE capture_state (capture_id INTEGER PRIMARY KEY, state TEXT);")

    def add(self, cid, relation, started_h, last_page_h, state="in_progress", pages=3):
        with closing(sqlite3.connect(self.mirror)) as c, c:
            c.execute("INSERT INTO capture VALUES (?, ?, ?, ?, ?)",
                      (cid, relation, stamp(started_h), stamp(last_page_h), pages))
            c.execute("INSERT INTO capture_state VALUES (?, ?)", (cid, state))

    def check(self):
        (got,) = mc.stalled_checks(self.state, NOW)
        return got

    def test_only_an_old_capture_that_stopped_writing_pages_alarms(self):
        self.add(1, "sage.ap_tcr", 11, 0.1)               # long, still writing pages
        self.add(2, "sage.oe_comm", 3, 2.5)               # idle but not old
        self.add(3, "public.gone", 30, 29, "complete")    # finished
        got = self.check()
        self.assertEqual((got["state"], got["value"], got["level"]), ("ok", 0, "high"))
        self.add(4, "public.dropped_relation", 13, 3)     # old and idle: stuck
        got = self.check()
        self.assertEqual((got["state"], got["value"]), ("breach", 1))
        self.assertIn("capture 4 public.dropped_relation in progress 13.0 h, no page for 3.0 h",
                      got["detail"])
        self.assertIn("docs/ops-alarms.md", got["detail"])
        self.assertNotIn("sage.ap_tcr", got["detail"])

    def test_every_stuck_capture_is_counted_and_the_cut_said(self):
        for i in range(7):
            self.add(10 + i, f"r{i}", 20, 5)
        got = self.check()
        self.assertEqual(got["value"], 7)
        self.assertIn("the first 5 of 7", got["detail"])

    def test_unreadable_mirror_is_unknown_and_no_capture_state_is_ok(self):
        self.mirror.write_bytes(b"not a database" * 100)
        got = self.check()
        self.assertEqual(got["state"], "unknown")
        self.mirror.unlink()
        with closing(sqlite3.connect(self.mirror)) as c, c:
            c.execute("CREATE TABLE capture (capture_id INTEGER PRIMARY KEY)")
        self.assertEqual(self.check()["state"], "ok")

    def test_the_alarm_is_wired_with_its_label(self):
        self.assertEqual(oa.LABELS[mc.NAME], mc.LABEL)
        self.assertIn("mirror_captures", Path(oa.__file__).read_text())


if __name__ == "__main__":
    unittest.main()
