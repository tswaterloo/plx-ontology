"""The delta's cycle record (``cycles.jsonl``) keeps where a cycle's time went.

12-17: discovery took 1,000-4,000 s of 1,300-6,300 s cycles (served_lag and delta_backlog
open all morning) and the record said only the total: the per-source scan seconds the
report had carried since 12-15 (``discover_seconds``) were dropped by the record's key
list. The boundary is the line ``main`` writes, which the alarms read."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from ontology import delta


class CycleRecordTest(unittest.TestCase):
    def test_the_record_keeps_each_discovery_step_and_subset_seconds(self):
        report = {"started_at": "2026-12-17T12:46:53Z", "owned": 23814,
                  "seconds": {"discover": 1365.88, "total": 2594.38},
                  "discover_seconds": {"portal_api": 1210.4, "graph_mail": 39.1,
                                       "sharepoint": 80.2, "reproject": 21.0,
                                       "awaited": 3.1, "held": 0.4},
                  "subsets": {"portal_api": {"seconds": 410.2}},
                  "followed": {"portal_api": 18234}, "deferred": {"portal_api": 3515}}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            env = dict(os.environ, SQLITE_TMPDIR=tmp, TMPDIR=tmp)
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(delta, "_window_skip", return_value=None), \
                    mock.patch.object(delta, "exclusion_journal", return_value=None), \
                    mock.patch.object(delta, "build_delta", return_value=report):
                self.assertEqual(delta.main(["run", "--state-dir", str(state),
                                             "--no-publish"]), 0)
            lines = (state / "projection" / "delta" / "cycles.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        line = json.loads(lines[0])
        self.assertEqual(line["discover_seconds"], report["discover_seconds"])
        self.assertEqual(line["subsets"], report["subsets"])
        # what the alarms already read is still there
        self.assertEqual(line["deferred"], {"portal_api": 3515})
        self.assertEqual(line["seconds"]["discover"], 1365.88)
        self.assertEqual(line["command"], "run")


if __name__ == "__main__":
    unittest.main()
