"""The deduplicated off-box copy (deploy/backup/offbox_restic.py): a piece that does not match
its manifest is never copied and fails the run; the password is refused on the data host; an
escrow copy that differs fails the run; sent_bytes is the repository's growth on the host."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "backup"))
import offbox_restic as r  # noqa: E402


class FakeRepo:
    held_password = False
    sizes = [1000, 1000 + 5_000_000, 1000 + 5_000_000]

    def __init__(self, cfg, host):
        self.cfg, self.host, self.calls = cfg, host, []
        FakeRepo.last = self
        self._sizes = list(self.sizes)

    def refuse_password_here(self):
        if self.held_password:
            raise r.Fail(f"restic_password_on_data_host:{self.host}")

    def size(self):
        return self._sizes.pop(0)

    def restic(self, *args, **kw):
        self.calls.append(args)
        if args[0] == "backup":
            self.listed = Path(args[args.index("--files-from-verbatim") + 1]).read_text().split()
            return CompletedProcess(args, 0, json.dumps(
                {"message_type": "summary", "snapshot_id": "abc", "data_added": 9}).encode(), b"")
        return CompletedProcess(args, 0, b"", b"")


class Copy(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d))
        good, bad = self.d / "good.zst", self.d / "bad.zst"
        good.write_bytes(b"good")
        bad.write_bytes(b"tampered")
        self.items = [{"rel": "capture/good", "path": str(good), "sha256": hashlib.sha256(b"good").hexdigest()},
                      {"rel": "capture/bad", "path": str(bad), "sha256": hashlib.sha256(b"bad").hexdigest()}]
        pw = self.d / "pass"
        pw.write_text("x" * 44 + "\n")
        os.chmod(pw, 0o600)
        env = {"PLX_OFFBOX_RESTIC_PASS": str(pw), "PLX_OFFBOX_STATE": str(self.d / "state")}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        for target, value in (("Repo", FakeRepo), ("escrow", lambda cfg, pw: []),
                              ("_sources", lambda cfg: ("S1", {}, self.items, []))):
            q = mock.patch.object(r, target, value)
            q.start()
            self.addCleanup(q.stop)

    def test_a_damaged_piece_is_not_copied_and_the_run_is_not_green(self):
        code, out = r.copy(r.Settings())
        self.assertEqual(FakeRepo.last.listed, [self.items[0]["path"]])
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertIn("digest_mismatch:capture/bad", out["problems"])
        self.assertEqual(out["sent_bytes"], 5_000_000)   # what crossed: the repo's growth
        backup = [c for c in FakeRepo.last.calls if c[0] == "backup"][0]
        self.assertIn("incomplete", backup)
        # a bad night never forgets: older complete snapshots cannot age out
        self.assertEqual([c for c in FakeRepo.last.calls if c[0] == "forget"], [])

    def test_password_on_the_data_host_and_escrow_mismatch_refuse(self):
        self.items.pop()
        self.assertEqual(r.copy(r.Settings())[1]["status"], "green")
        forget = [c for c in FakeRepo.last.calls if c[0] == "forget"][0]
        self.assertIn("unlimited", forget)                # never repack (repacking uploads)
        self.assertEqual(forget[forget.index("--tag") + 1], "complete")   # only complete ones count
        with mock.patch.object(FakeRepo, "held_password", True), self.assertRaises(r.Fail):
            r.copy(r.Settings())
        with mock.patch.object(r, "escrow", lambda cfg, pw: ["escrow_password_differs:s7d3d"]):
            self.assertEqual(r.copy(r.Settings())[1]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
