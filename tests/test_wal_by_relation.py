"""deploy/spark/wal_by_relation.py: pg_waldump record lines are charged to the relation they
name, full-page images apart, and a segment that could not be read is counted, never dropped."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "spark"))
import wal_by_relation as w  # noqa: E402

DUMP = """\
rmgr: Heap        len (rec/tot):     79/ 70000, tx:   30883199, lsn: 904/8B000028, prev 904/8AFFFFB0, desc: INSERT off: 3, flags: 0x00, blkref #0: rel 1663/16385/305656270 blk 9 FPW
rmgr: Heap        len (rec/tot):     79/    79, tx:   30883199, lsn: 904/8B011198, prev 904/8B000028, desc: INSERT off: 4, flags: 0x00, blkref #0: rel 1663/16385/305656270 blk 9
rmgr: Btree       len (rec/tot):     64/    64, tx:   30883199, lsn: 904/8B0111E8, prev 904/8B011198, desc: INSERT_LEAF off: 2, blkref #0: rel 1663/16385/305656271 blk 1
rmgr: Transaction len (rec/tot):     34/    34, tx:   30883199, lsn: 904/8B011228, prev 904/8B0111E8, desc: ABORT 2026-12-05 12:06:56.690106 EST
pg_waldump: error: error in WAL record at 904/8B011228: invalid record length
"""


class Tally(unittest.TestCase):
    def test_records_are_charged_to_their_relation_with_images_apart(self):
        got = w.tally(DUMP.splitlines())
        self.assertEqual(got["rel"], {"1663/16385/305656270": 70079, "-small": 98})
        self.assertEqual(got["fpi"], {"1663/16385/305656270": 70000 - 79})
        self.assertEqual(got["rmgr"], {"Heap": 70079, "Btree": 64, "Transaction": 34})
        # 12-16: the record kind told the upserts' row locks (Heap/LOCK) from real writes
        self.assertEqual(got["kind"], {"1663/16385/305656270 Heap/INSERT": 70079,
                                       "-small -small": 98})

    def test_an_unreadable_segment_is_counted_not_dropped(self):
        lines = [json.dumps({"segments": 3}),
                 json.dumps({"seg": "A", "mtime": 1796457600, **w.tally(DUMP.splitlines())}),
                 json.dumps({"seg": "B", "mtime": 1796461200, "error": "unpack: bad frame"}),
                 json.dumps({"seg": "C", "mtime": 1796461300, "rel": {"-XLOG": 100}, "fpi": {},
                             "rmgr": {"XLOG": 100}})]
        s = w.summarize(lines)
        self.assertEqual((s["expected"], s["segments"], s["errors"]), (3, 2, 1))
        self.assertEqual(s["bytes"], 70177 + 100)
        text = w.report(s, {"1663/16385/305656270": "biz.records"})
        self.assertIn("2 of 3 segments read (1 unreadable)", text)
        self.assertIn("biz.records", text)
        self.assertRegex(text, r"Heap/INSERT\s+biz\.records")
        self.assertEqual(sorted(s["hours"]), ["12-05 08", "12-05 09"])


if __name__ == "__main__":
    unittest.main()
