"""The standby's WAL batches (deploy/spark/standby_wal_ship.py): a batch arrives whole and
byte-identical or not at all, the spool keeps whole segments, and the receiver prunes only
what it stored. The replication client itself was rehearsed against a real primary (12-05:
throwaway primary + standby + cascade on sb4ec, kill -9 mid-batch, resumed without a gap)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "spark"))
import standby_wal_ship as w  # noqa: E402

SEG = 64 * 1024  # small segments: the code takes the size as given


def store_copy(raw: Path, final: Path) -> None:
    shutil.copyfile(raw, final.with_name(final.name + ".seg"))


@unittest.skipUnless(shutil.which("zstd"), "zstd not installed")
class Batches(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.src = self.tmp / "src"
        self.src.mkdir()
        self.segs = []
        for i in range(3):
            p = self.src / w.seg_name(1, 0x904 * (0x100000000 // SEG) + i, SEG)
            p.write_bytes(os.urandom(SEG // 2) + bytes(SEG // 2))
            self.segs.append(p)

    def receive(self, batch: Path, replay=lambda: None):
        with open(batch, "rb") as f:
            return w.receive(f, self.tmp / "arch", SEG, store_copy, replay, 0)

    def test_round_trip_is_byte_identical_and_smaller(self):
        m = w.pack(self.tmp / "b.zst", self.segs, level=3, threads=1)
        self.assertLess(m["packed_bytes"], m["raw_bytes"])
        out = self.receive(self.tmp / "b.zst")
        self.assertEqual((out["ok"], out["stored"], out["last"]), (True, 3, self.segs[-1].name))
        for p in self.segs:
            self.assertEqual((self.tmp / "arch" / (p.name + ".seg")).read_bytes(), p.read_bytes())
        self.assertEqual([x for x in (self.tmp / "arch").iterdir() if x.name.startswith(".")], [])

    def test_lz4_store_is_what_restore_command_reads(self):
        probe = subprocess.run(["zstd", "--format=lz4", "-q", "-c"], input=b"x",
                               capture_output=True)
        if probe.returncode != 0:
            self.skipTest("this host's zstd cannot write lz4 (the Spark uses ~/plx-ai/bin/lz4)")
        out_dir = self.tmp / "lz"
        out_dir.mkdir()
        w.store_lz4(["zstd", "--format=lz4"])(self.segs[0], out_dir / self.segs[0].name)
        got = subprocess.run(["zstd", "-q", "-d", "--format=lz4", "-c",
                              str(out_dir / (self.segs[0].name + ".lz4"))],
                             capture_output=True, check=True).stdout
        self.assertEqual(got, self.segs[0].read_bytes())

    def test_failing_compressor_is_refused_and_leaves_nothing(self):
        out_dir = self.tmp / "lz"
        out_dir.mkdir()
        with self.assertRaisesRegex(w.ShipError, "exited 1"):
            w.store_lz4(["false"])(self.segs[0], out_dir / self.segs[0].name)
        self.assertEqual(list(out_dir.iterdir()), [])

    def _tar(self, manifest: dict, members: list[tuple[str, bytes]]) -> Path:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, body in [("MANIFEST.json", json.dumps(manifest).encode()), *members]:
                info = tarfile.TarInfo(name)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        out = self.tmp / "forged.zst"
        out.write_bytes(subprocess.run(["zstd", "-q", "-c"], input=buf.getvalue(),
                                       capture_output=True, check=True).stdout)
        return out

    def _spec(self, p: Path, body: bytes | None = None) -> dict:
        body = p.read_bytes() if body is None else body
        return {"name": p.name, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}

    def test_changed_segment_is_refused_and_not_stored(self):
        good = self.segs[0].read_bytes()
        bad = bytes([good[0] ^ 1]) + good[1:]
        batch = self._tar({"segments": [self._spec(self.segs[0])]}, [(self.segs[0].name, bad)])
        with self.assertRaisesRegex(w.ShipError, "sha256"):
            self.receive(batch)
        self.assertFalse((self.tmp / "arch" / (self.segs[0].name + ".seg")).exists())

    def test_short_batch_is_refused(self):
        batch = self._tar({"segments": [self._spec(p) for p in self.segs[:2]]},
                          [(self.segs[0].name, self.segs[0].read_bytes())])
        with self.assertRaisesRegex(w.ShipError, "ended early"):
            self.receive(batch)

    def test_member_out_of_manifest_order_is_refused(self):
        batch = self._tar({"segments": [self._spec(p) for p in self.segs[:2]]},
                          [(self.segs[1].name, self.segs[1].read_bytes())])
        with self.assertRaisesRegex(w.ShipError, "not the next"):
            self.receive(batch)

    def test_wrong_size_or_name_is_refused(self):
        body = self.segs[0].read_bytes()[:-1]
        batch = self._tar({"segments": [self._spec(self.segs[0], body)]},
                          [(self.segs[0].name, body)])
        with self.assertRaisesRegex(w.ShipError, "a segment is"):
            self.receive(batch)
        batch = self._tar({"segments": [{"name": "../x", "size": SEG, "sha256": ""}]},
                          [("../x", bytes(SEG))])
        with self.assertRaisesRegex(w.ShipError, "not a WAL segment name"):
            self.receive(batch)

    def test_no_manifest_is_refused(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(self.segs[0].name)
            info.size = SEG
            tar.addfile(info, io.BytesIO(self.segs[0].read_bytes()))
        batch = self.tmp / "nomani.zst"
        batch.write_bytes(subprocess.run(["zstd", "-q", "-c"], input=buf.getvalue(),
                                         capture_output=True, check=True).stdout)
        with self.assertRaisesRegex(w.ShipError, "manifest"):
            self.receive(batch)

    def test_waits_for_replay_and_reports_it(self):
        m = w.pack(self.tmp / "b.zst", self.segs, level=3, threads=1)
        end = (w.seg_of(self.segs[-1].name, SEG)[1] + 1) * SEG
        seen = iter([end - 10, end])
        with open(self.tmp / "b.zst", "rb") as f:
            out = w.receive(f, self.tmp / "arch", SEG, store_copy, lambda: next(seen), 5)
        self.assertEqual(out["replay_lsn"], w.lsn_out(end))
        self.assertEqual(m["raw_bytes"], 3 * SEG)

    def test_replay_stalled_inside_the_last_segment_ends_the_wait(self):
        """A record spanning into the next, unshipped segment holds replay short of the
        batch's end: the receiver answers once replay sits in the last segment and stops
        moving, not after the whole wait."""
        w.pack(self.tmp / "b.zst", self.segs, level=3, threads=1)
        end = (w.seg_of(self.segs[-1].name, SEG)[1] + 1) * SEG
        seen = iter([end - SEG - 50, end - 100, end - 100])
        naps = []
        t0 = time.monotonic()
        with open(self.tmp / "b.zst", "rb") as f:
            out = w.receive(f, self.tmp / "arch", SEG, store_copy, lambda: next(seen), 60,
                            sleep=naps.append)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(len(naps), 2)
        self.assertEqual(out["replay_lsn"], w.lsn_out(end - 100))

    def test_replay_at_the_last_segments_start_keeps_waiting(self):
        """Exactly the start of the last segment: the standby has not opened the new file
        yet (it polls restore_command), so the wait goes on until replay moves into it."""
        w.pack(self.tmp / "b.zst", self.segs, level=3, threads=1)
        end = (w.seg_of(self.segs[-1].name, SEG)[1] + 1) * SEG
        seen = iter([end - SEG, end - SEG, end - SEG, end - 7, end - 7])
        with open(self.tmp / "b.zst", "rb") as f:
            out = w.receive(f, self.tmp / "arch", SEG, store_copy, lambda: next(seen), 60,
                            sleep=lambda s: None)
        self.assertEqual(out["replay_lsn"], w.lsn_out(end - 7))

    def test_replay_stalled_before_the_last_segment_keeps_waiting(self):
        w.pack(self.tmp / "b.zst", self.segs, level=3, threads=1)
        end = (w.seg_of(self.segs[-1].name, SEG)[1] + 1) * SEG
        t0 = time.monotonic()
        with open(self.tmp / "b.zst", "rb") as f:
            out = w.receive(f, self.tmp / "arch", SEG, store_copy, lambda: end - SEG - 50, 1.5,
                            sleep=lambda s: time.sleep(0.1))
        self.assertGreaterEqual(time.monotonic() - t0, 1.5)
        self.assertEqual(out["replay_lsn"], w.lsn_out(end - SEG - 50))


class Switch(unittest.TestCase):
    """Quiet hours: WAL left in an unfinished segment for ``after`` seconds closes it."""

    def test_switches_only_after_wal_sat_long_enough(self):
        self.assertFalse(w.should_switch(1000, None, None, 180))       # segment empty
        self.assertFalse(w.should_switch(1000, 900, None, 180))        # 100 s: wait
        self.assertTrue(w.should_switch(1000, 820, None, 180))         # 180 s: switch
        self.assertFalse(w.should_switch(1000, 700, 900, 180))         # asked 100 s ago
        self.assertTrue(w.should_switch(1100, 700, 900, 180))
        self.assertFalse(w.should_switch(10 ** 6, 0, None, 0))         # 0: never


class SpoolAndPrune(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_spool_completes_whole_segments_across_a_chunk_boundary(self):
        s = w.Spool(self.tmp / "spool", 1, SEG)
        start = 7 * SEG
        done = s.write(start, b"a" * (SEG - 10))
        self.assertEqual(done, [])
        done = s.write(start + SEG - 10, b"b" * 30)      # crosses into the next segment
        self.assertEqual(done, [w.seg_name(1, 7, SEG)])
        self.assertEqual(s.ready(), [w.seg_name(1, 7, SEG)])
        body = (self.tmp / "spool" / w.seg_name(1, 7, SEG)).read_bytes()
        self.assertEqual(body, b"a" * (SEG - 10) + b"b" * 10)

    def test_stream_starting_mid_segment_is_refused(self):
        s = w.Spool(self.tmp / "spool", 1, SEG)
        with self.assertRaisesRegex(w.ShipError, "mid-segment"):
            s.write(7 * SEG + 5, b"x")

    def test_prune_removes_only_replayed_segments_it_stored(self):
        d = self.tmp / "arch"
        d.mkdir()
        names = [w.seg_name(1, n, SEG) for n in range(10, 20)]
        foreign = w.seg_name(1, 3, SEG)                  # an older file it did not store
        for n in names + [foreign]:
            (d / (n + ".lz4")).write_bytes(b"x")
        (d / ".ledger").write_text("\n".join(names) + "\n")
        gone = w.prune(d, ".ledger", 18 * SEG, SEG, keep=4)   # cut: segments < 14
        self.assertEqual(gone, 4)
        left = sorted(p.name[:-4] for p in d.glob("*.lz4"))
        self.assertEqual(left, sorted([foreign] + names[4:]))
        self.assertEqual((d / ".ledger").read_text().split(), names[4:])
        self.assertEqual(w.prune(d, ".ledger", None, SEG, keep=4), 0)   # replay unknown: none

    def test_lsn_and_names(self):
        self.assertEqual(w.lsn_out(w.lsn_in("904/401C2B00")), "904/401C2B00")
        seg16 = 16 * 1024 ** 2
        self.assertEqual(w.seg_name(1, w.lsn_in("904/401C2B00") // seg16, seg16),
                         "000000010000090400000040")
        self.assertEqual(w.seg_of("000000010000090400000040", seg16)[1] * seg16,
                         w.lsn_in("904/40000000"))
        self.assertEqual(w.parse_size("16MB"), seg16)
        with self.assertRaises(w.ShipError):
            w.parse_size("sixteen")


if __name__ == "__main__":
    unittest.main()
