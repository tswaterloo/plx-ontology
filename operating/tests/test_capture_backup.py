"""deploy/backup/capture_backup.py on a small fixture state directory: a full copy restores
(every store passes quick_check, every shard its member count), an unchanged blob shard is
kept and a changed one rewritten, a piece that would break the disk floor is skipped and fails
the restore test, and a copy older than 36 hours fails it too."""
from __future__ import annotations

import contextlib
import datetime as dt
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "backup" / "capture_backup.py"


@unittest.skipUnless(shutil.which("zstd") and shutil.which("tar"), "needs zstd and tar")
class CaptureBackupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-capture-backup-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        state = self.tmp / "state"
        for rel in ("mail-capture/capture.db", "feedback/feedback.sqlite",
                    "teams-capture/hosted.sqlite"):
            (state / rel).parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(state / rel)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE t (x TEXT)")
            db.executemany("INSERT INTO t VALUES (?)", [(f"row{i}",) for i in range(5000)])
            db.commit()
            self.addCleanup(db.close)   # held open with a WAL while copied
        self.state = state
        self.blobs = state / "mail-capture" / "blobs.nvme" / "sha256"
        for name in ("aa01", "aa02", "bb01"):
            (self.blobs / name[:2]).mkdir(parents=True, exist_ok=True)
            (self.blobs / name[:2] / (name + ".z")).write_bytes(os.urandom(2000))
        (state / "mail-capture" / "blobs").symlink_to(state / "mail-capture" / "blobs.nvme")
        (state / "case-originals").mkdir()
        (state / "case-originals" / "f1").write_bytes(b"pdf")
        (state / "case-runtime").mkdir()
        (state / "case-runtime" / "source-mirror.sqlite").write_bytes(b"x" * 100)
        self.root = self.tmp / "backup"
        env = {"PLX_STATE_DIR": str(state), "XDG_STATE_HOME": str(self.tmp / "xdg"),
               "PLX_CAPTURE_BACKUP_DIR": str(self.root),
               "PLX_CAPTURE_BACKUP_STAGE": str(self.tmp / "stage"),
               "PLX_CAPTURE_BACKUP_MIN_FREE_GB": "0",
               "PLX_CAPTURE_BACKUP_MOUNT": ""}   # the fixture is not on a mounted volume
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        spec = importlib.util.spec_from_file_location("capture_backup", SCRIPT)
        self.cb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cb)
        free = shutil.disk_usage(self.tmp).free
        self.stage_free = mock.patch.object(self.cb.shutil, "disk_usage",
                                            side_effect=lambda p: mock.Mock(free=free + 10**12))

    def test_backup_restores_and_rewrites_only_changed_shards(self) -> None:
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]), (0, {}), out)
        self.assertEqual(sorted(p.relative_to(self.root).as_posix()
                                for p in self.root.rglob("*") if p.is_file()),
                         ["blobs/mail-aa.tar.zst", "blobs/mail-bb.tar.zst",
                          "db/feedback.sqlite.zst", "db/mail-capture.sqlite.zst",
                          "db/teams-hosted.sqlite.zst", "files.tar.zst", "lists/blobs_mail-aa.tar.zst.gz",
                          "lists/blobs_mail-bb.tar.zst.gz", "lists/files.tar.zst.gz",
                          "manifest.json"])
        self.assertEqual(oct(self.root.stat().st_mode & 0o777), "0o700")
        self.assertNotIn("source-mirror", json.dumps(
            json.loads((self.root / "manifest.json").read_text())["pieces"]))
        code, checked = self.cb.restore_test()
        # every piece opened, the Teams pictures store with them (12-15: not copied at first)
        self.assertEqual((code, checked["problems"], checked["checked"]), (0, [], 6), checked)
        # A new blob in one shard rewrites that shard only.
        (self.blobs / "bb" / "bb02.z").write_bytes(b"new")
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out["written"] - 4, out["kept"]), (0, 1, 1), out)
        manifest = json.loads((self.root / "manifest.json").read_text())
        self.assertEqual(manifest["pieces"]["blobs/mail-bb.tar.zst"]["members"], 2)
        self.assertEqual(self.cb.restore_test()[0], 0)
        # Older than 36 hours: the restore test fails.
        later = dt.datetime.fromisoformat(manifest["completed_at"]) + dt.timedelta(hours=37)
        code, checked = self.cb.restore_test(now=later)
        self.assertEqual((code, checked["problems"]), (1, ["set_too_old:37h"]))
        # A tampered piece fails it.
        with open(self.root / "files.tar.zst", "ab") as handle:
            handle.write(b"x")
        self.assertIn("digest:files.tar.zst", self.cb.restore_test()[1]["problems"])

    def assert_shard_order(self, names: list[str]) -> None:
        key = "blobs/mail-aa.tar.zst"
        piece = json.loads((self.root / "manifest.json").read_text())["pieces"][key]
        raw = gzip.decompress((self.root / "lists/blobs_mail-aa.tar.zst.gz").read_bytes())
        self.assertEqual(piece["listing"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(raw.decode().splitlines(), names)
        held = subprocess.check_output(["tar", "--zstd", "-tf", str(self.root / key)])
        self.assertEqual(held, raw)
        self.assertEqual(piece["members"], len(names))

    def test_legacy_sorted_blob_list_appends_new_names_and_drops_only_purged_names(self):
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        # The old writer's exact v1 format, a sorted list and its uncompressed digest.
        legacy = ["aa/aa01.z", "aa/aa02.z"]
        self.assert_shard_order(legacy)
        expected = legacy.copy()
        for name in ("aa/aa00.z", "aa/aa001.z"):
            (self.blobs / name).write_bytes(name.encode())
            expected.append(name)
            # The verified .gz lists suffice throughout backup, even for both loss checks.
            with self.stage_free, mock.patch.object(self.cb, "unzstd", side_effect=AssertionError):
                self.assertEqual(self.cb.backup()[0], 0)
            self.assert_shard_order(expected)
        with self.stage_free:
            self.assertEqual(self.cb.backup()[1]["kept"], 2)
        self.assert_shard_order(expected)
        (self.blobs / legacy[0]).unlink()
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        try:
            db.execute("CREATE TABLE blobs (sha256 TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO blobs VALUES (?)", [(Path(n).stem,) for n in expected[1:]])
            db.commit()
        finally:
            db.close()
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        self.assert_shard_order(expected[1:])
        self.assertEqual(self.cb.restore_test()[0], 0)
        # An emptied shard has a digest over the empty list, with no phantom newline.
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        try:
            db.execute("DELETE FROM blobs")
            db.commit()
        finally:
            db.close()
        for name in expected[1:]:
            (self.blobs / name).unlink()
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        self.assert_shard_order([])
        self.assertEqual(self.cb.restore_test()[0], 0)

    def test_legacy_empty_shard_requires_empty_archive_and_rewrites_before_new_additions(self):
        for name in ("aa01.z", "aa02.z"):
            (self.blobs / "aa" / name).unlink()
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        self.assert_shard_order([])
        key = "blobs/mail-aa.tar.zst"
        manifest = self.root / "manifest.json"
        legacy = json.loads(manifest.read_text())
        self.assertEqual(legacy["format"], "plx-capture-backup/v1")
        legacy["pieces"][key]["listing"] = hashlib.sha256(b"\n").hexdigest()
        manifest.write_text(json.dumps(legacy))
        cache = self.root / "lists/blobs_mail-aa.tar.zst.gz"
        held = (self.root / key).read_bytes()
        # Empty metadata alone never authorizes replacement on a failed archive read.
        with self.stage_free, mock.patch.object(self.cb, "unzstd", return_value=1):
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]), (3, {key: "held_blob_listing_unreadable"}))
        self.assertEqual((self.root / key).read_bytes(), held)
        for members, digest, listing in (
                (1, hashlib.sha256(b"\n").hexdigest(), b""),
                (0, hashlib.sha256(b"other").hexdigest(), b""),
                (0, hashlib.sha256(b"\n").hexdigest(), b"not-empty\n")):
            with self.subTest(members=members, listing=listing):
                altered = json.loads(json.dumps(legacy))
                altered["pieces"][key].update(members=members, listing=digest)
                manifest.write_text(json.dumps(altered))
                cache.write_bytes(gzip.compress(listing))
                run = self.cb.Run(self.root, self.tmp / "stage", 0)
                with self.assertRaises(self.cb.HeldListingUnavailable):
                    run.old_names(key)
        manifest.write_text(json.dumps(legacy))
        cache.write_bytes(gzip.compress(b""))
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out["kept"]), (0, 1))
        self.assert_shard_order([])
        with self.stage_free:
            self.assertEqual(self.cb.backup()[1]["kept"], 2)
        (self.blobs / "aa/aa00.z").write_bytes(b"new after empty")
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        self.assert_shard_order(["aa/aa00.z"])
        self.assertEqual(self.cb.restore_test()[0], 0)

    def test_unverified_list_cannot_inject_a_name_or_hide_a_loss(self):
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        held = (self.root / "blobs/mail-aa.tar.zst").read_bytes()
        cache = self.root / "lists/blobs_mail-aa.tar.zst.gz"
        original = cache.read_bytes()
        (self.blobs / "aa/aa01.z").unlink()
        (self.blobs / "aa/aa00.z").write_bytes(b"new")
        # Reordered cache, wrong digest and a missing member. The actual archive
        # remains authoritative for the loss check.
        cache.write_bytes(gzip.compress(b"aa/aa02.z\n../../not-a-blob\n"))
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]["blobs/mail-aa.tar.zst"]), (3, "source_missing:1"))
        self.assertEqual((self.root / "blobs/mail-aa.tar.zst").read_bytes(), held)
        external = self.tmp / "external.gz"
        external.write_bytes(original)
        cache.unlink()
        cache.symlink_to(external)
        run = self.cb.Run(self.root, self.tmp / "stage", 0)
        self.assertIsNone(run._blob_listing("blobs/mail-aa.tar.zst"))
        # Failure of both sources keeps the shard and reports it, while later shards run.
        (self.blobs / "bb/bb02.z").write_bytes(b"another shard")
        with self.stage_free, mock.patch.object(self.cb, "unzstd", return_value=1):
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]), (3, {"blobs/mail-aa.tar.zst": "held_blob_listing_unreadable"}))
        self.assertEqual((self.root / "blobs/mail-aa.tar.zst").read_bytes(), held)
        self.assertEqual(json.loads((self.root / "manifest.json").read_text())
                         ["pieces"]["blobs/mail-bb.tar.zst"]["members"], 2)

    def test_blob_addition_keeps_a_measurable_rsyncable_zstd_prefix(self):
        # A fixed, nearly incompressible shard spanning several zstd jobs. A sorted
        # rebuild would insert the addition ahead of all the old data.
        rng = random.Random(728)
        for i in range(32):
            (self.blobs / f"aa/aa1{i:02x}.z").write_bytes(rng.randbytes(1 << 20))
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        archive = self.root / "blobs/mail-aa.tar.zst"
        before = archive.read_bytes()
        (self.blobs / "aa/aa00.z").write_bytes(rng.randbytes(1 << 16))
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        after = archive.read_bytes()
        self.assertNotEqual(before, after)
        block = 1 << 16
        shared = 0
        while (shared + block <= min(len(before), len(after)) and
               before[shared:shared + block] == after[shared:shared + block]):
            shared += block
        print(f"blob shard retained at least {shared} of {len(before)} compressed prefix bytes")
        self.assertGreater(shared, len(before) // 2)
        self.assertEqual(self.cb.restore_test()[0], 0)

    def _open_hook(self, on_open):
        """``os.open`` as the backup sees it, ``on_open(relative name)`` called before a
        shard member under the fixture's blob store opens (the capture acting meanwhile)."""
        real = os.open
        blobs = str(self.blobs.resolve()) + "/"

        def hooked(path, flags, *a, **kw):
            text = str(path)
            if text.startswith(blobs) and "dir_fd" not in kw:
                on_open(text[len(blobs):])
            return real(path, flags, *a, **kw)
        return mock.patch.object(self.cb.os, "open", side_effect=hooked)

    def test_a_shard_the_capture_changes_while_it_is_read_is_archived_whole(self):
        # 12-19: the SharePoint capture dropped two read originals (.dropped written, bytes
        # unlinked) while their shards were tarred; tar read source_unreadable/source_changed
        # and no run completed for 28 h. Probed at 1, 10 and 60 blobs in a shard.
        held_db = sqlite3.connect(self.state / "mail-capture/capture.db")
        self.addCleanup(held_db.close)
        held_db.execute("CREATE TABLE blobs (sha256 TEXT)")
        for count in (1, 10, 60):
            with self.subTest(count=count):
                shard = self.blobs / "cc"
                shutil.rmtree(shard, ignore_errors=True)
                shard.mkdir()
                names = [f"cc{i:04d}" for i in range(count)]
                held_db.execute("DELETE FROM blobs")
                held_db.executemany("INSERT INTO blobs VALUES (?)", [(n,) for n in names])
                held_db.commit()
                for name in names:
                    (shard / name).write_bytes(name.encode() * 50)
                dropped = set(names[::7])   # dropped before their turn: successor archived

                def capture_acts(rel):
                    base = rel.split("/", 1)[1]
                    if base in dropped and (shard / base).exists():
                        (shard / (base + ".dropped")).write_bytes(b"readings " + base.encode())
                        (shard / base).unlink()
                    if base.endswith(".dropped") and count > 1 and (shard / names[1]).exists():
                        # compressed after tar read it (the old source_changed): kept as read
                        (shard / (names[1] + ".z")).write_bytes(b"compressed")
                        (shard / names[1]).unlink()

                with self.stage_free, self._open_hook(capture_acts):
                    code, out = self.cb.backup()
                self.assertEqual((code, out["skipped"]), (0, {}), out)
                key = "blobs/mail-cc.tar.zst"
                held = subprocess.check_output(["tar", "--zstd", "-tf", str(self.root / key)]
                                               ).decode().splitlines()
                want = [f"cc/{n}" for n in names if n not in dropped] + \
                    sorted(f"cc/{n}.dropped" for n in dropped)
                # every blob once, none lost, none twice (order: the earlier listing's)
                self.assertEqual((sorted(held), len(set(held))), (sorted(want), len(want)))
                code, checked = self.cb.restore_test()
                self.assertEqual((code, checked["problems"]), (0, []), checked)
                # the next run: the forms now on disk, nothing counted lost
                with self.stage_free:
                    code, out = self.cb.backup()
                self.assertEqual((code, out["skipped"]), (0, {}), out)
                self.assertEqual(self.cb.restore_test()[0], 0)

    def test_a_blob_gone_with_no_other_form_or_unreadable_keeps_the_old_shard_and_says_why(self):
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        key = "blobs/mail-aa.tar.zst"
        cache = self.root / "lists/blobs_mail-aa.tar.zst.gz"
        held = (self.root / key).read_bytes(), cache.read_bytes()
        before = json.loads((self.root / "manifest.json").read_text())["pieces"][key]
        (self.blobs / "aa/aa00.z").write_bytes(b"new")   # the shard changed: rewritten
        real = os.open
        target = str((self.blobs / "aa/aa01.z").resolve())

        def denied(path, flags, *a, **kw):
            if str(path) == target:
                raise PermissionError(13, "Permission denied")
            return real(path, flags, *a, **kw)

        def vanished(path, flags, *a, **kw):
            if str(path) == target:   # gone with no successor; the store cannot say why
                Path(target).rename(self.tmp / "aside")
            return real(path, flags, *a, **kw)

        for fault, opener, reason in (
                ("unreadable", denied, "source_unreadable:PermissionError:aa/aa01.z"),
                ("gone", vanished, "source_missing:1")):
            with self.subTest(fault=fault), self.stage_free, \
                    mock.patch.object(self.cb.os, "open", side_effect=opener):
                code, out = self.cb.backup()
            self.assertEqual((code, out["skipped"]), (3, {key: reason}))
            self.assertEqual(((self.root / key).read_bytes(), cache.read_bytes()), held)
            self.assertFalse((self.root / (key + ".tmp")).exists())
            self.assertEqual(json.loads((self.root / "manifest.json").read_text())
                             ["pieces"][key], before)
            # the restore test fails and names the reason on stderr
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.cb.main(["restore-test"]), 1)
            self.assertIn(f"skipped:{key}:{reason}", err.getvalue())
        (self.tmp / "aside").rename(target)
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        self.assertEqual(self.cb.restore_test()[0], 0)

    def test_the_restore_test_checks_the_names_the_backup_listed_not_only_their_count(self):
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        key = "blobs/mail-aa.tar.zst"
        work = self.tmp / "other"
        (work / "aa").mkdir(parents=True)
        for name in ("aa/zz01.z", "aa/zz02.z"):   # as many members, other names
            (work / name).write_bytes(b"x")
        subprocess.run(["tar", "--zstd", "-C", str(work), "-cf", str(self.root / key),
                        "aa/zz01.z", "aa/zz02.z"], check=True)
        manifest = json.loads((self.root / "manifest.json").read_text())
        manifest["pieces"][key]["sha256"] = hashlib.sha256(
            (self.root / key).read_bytes()).hexdigest()
        (self.root / "manifest.json").write_text(json.dumps(manifest))
        code, out = self.cb.restore_test()
        self.assertEqual((code, out["problems"]), (1, [f"names:{key}"]))

    def test_loose_log_still_accepts_tar_exit_one(self):
        start = subprocess.Popen
        seen = []

        def inject(args, *a, **kw):
            proc = start(args, *a, **kw)
            if args[0] == "tar" and "-T" in args and args[args.index("-C") + 1] == "/":
                self.assertIn("--ignore-failed-read", args)
                seen.append(True)
                wait = proc.wait
                proc.wait = lambda *a, **kw: wait(*a, **kw) or 1
            return proc

        with self.stage_free, mock.patch.object(subprocess, "Popen", side_effect=inject):
            self.assertEqual(self.cb.backup()[0], 0)
        self.assertEqual(seen, [True])
        self.assertEqual(self.cb.restore_test()[0], 0)

    def test_truncated_missing_and_symlinked_shards_rebuild_and_digest_catches_same_size(self):
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        key = "blobs/mail-aa.tar.zst"
        archive = self.root / key
        good = archive.read_bytes()
        target = self.tmp / "outside"
        target.write_bytes(b"x" * len(good))
        for fault in ("truncated", "missing", "symlink"):
            with self.subTest(fault=fault):
                archive.unlink()
                if fault == "truncated":
                    archive.write_bytes(good[:-1])
                if fault == "symlink":
                    archive.symlink_to(target)
                with self.stage_free:
                    code, out = self.cb.backup()
                self.assertEqual((code, out["kept"]), (0, 1))
                self.assertFalse(archive.is_symlink())
                self.assertEqual(target.read_bytes(), b"x" * len(good))
                self.assert_shard_order(["aa/aa01.z", "aa/aa02.z"])
                self.assertEqual(self.cb.restore_test()[0], 0)
        damaged = bytearray(archive.read_bytes())
        damaged[-1] ^= 1
        archive.write_bytes(damaged)
        code, out = self.cb.restore_test()
        self.assertEqual(code, 1)
        self.assertIn(f"digest:{key}", out["problems"])

    def test_truncated_archive_still_uses_verified_names_for_loss_protection(self):
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        key = "blobs/mail-aa.tar.zst"
        archive = self.root / key
        archive.write_bytes(b"cut")
        (self.blobs / "aa/aa01.z").unlink()
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]), (3, {key: "source_missing:1"}))
        self.assertEqual(archive.read_bytes(), b"cut")

    def test_sealed_shard_uses_held_archive_on_cache_loss_and_rejects_read_error(self):
        from operating.crypto import filestream
        os.environ["PLX_CRYPTO_LOCAL_DEV"] = "1"
        recipient = filestream.dev_keygen(self.tmp / "keys")
        os.environ.update({"PLX_CAPTURE_BACKUP_ENCRYPT": "on",
                           "PLX_CAPTURE_BACKUP_RECIPIENT": str(recipient)})
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        key = "blobs/mail-aa.tar.zst"
        archive = self.root / key
        cache = self.root / "lists/blobs_mail-aa.tar.zst.gz"
        cache.unlink()
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out["kept"]), (0, 1))
        self.assertTrue(cache.is_file())
        self.assertEqual(self.cb.restore_test()[0], 0)
        held = archive.read_bytes()
        cache.unlink()
        with self.stage_free, mock.patch.object(filestream, "open_stream", side_effect=OSError):
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]), (3, {key: "held_blob_listing_unreadable"}))
        self.assertEqual(archive.read_bytes(), held)
        # A failure before the sealed stream opens must not strand the reader.
        import select
        with self.assertRaises(FileNotFoundError):
            with self.cb.plain_stream(self.tmp / "absent", key, True) as stream:
                self.assertTrue(select.select([stream], [], [], 5)[0])
                self.assertEqual(stream.read(1), b"")

    def test_sealing_on_reseals_every_piece_and_the_restore_test_opens_them(self) -> None:
        """PLX_CAPTURE_BACKUP_ENCRYPT=on: every piece (stores, blob shards, files) is written
        sealed, held plain shards included; the restore test opens and checks each; a sealed
        piece under another piece's name, or no recipient, fails it; a bad switch writes
        nothing."""
        from operating.crypto import filestream
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        os.environ["PLX_CRYPTO_LOCAL_DEV"] = "1"
        recipient = filestream.dev_keygen(self.tmp / "keys")
        before = json.loads((self.root / "manifest.json").read_text())
        os.environ.update({"PLX_CAPTURE_BACKUP_ENCRYPT": "maybe",
                           "PLX_CAPTURE_BACKUP_RECIPIENT": str(recipient)})
        code, out = self.cb.backup()
        self.assertEqual(code, 4)
        self.assertTrue(out["refused"].startswith("seal_config:"))
        self.assertEqual(json.loads((self.root / "manifest.json").read_text()), before)
        os.environ["PLX_CAPTURE_BACKUP_ENCRYPT"] = "on"
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out["kept"], out["written"]), (0, 0, 6), out)
        manifest = json.loads((self.root / "manifest.json").read_text())
        self.assertTrue(all(p.get("sealed") for p in manifest["pieces"].values()))
        for key in manifest["pieces"]:
            data = (self.root / key).read_bytes()
            self.assertTrue(data.startswith(b"PLXF"), key)
            self.assertNotIn(b"\x28\xb5\x2f\xfd", data[:200])   # no bare zstd frame header
        code, checked = self.cb.restore_test()
        self.assertEqual((code, checked["problems"], checked["checked"]), (0, [], 6), checked)
        with self.stage_free:   # sealed and unchanged: the shards are kept as they are
            self.assertEqual(self.cb.backup()[1]["kept"], 2)
        del os.environ["PLX_CAPTURE_BACKUP_RECIPIENT"]
        self.assertEqual(self.cb.restore_test()[1]["problems"], ["sealed_no_recipient"])
        os.environ["PLX_CAPTURE_BACKUP_RECIPIENT"] = str(recipient)
        manifest = json.loads((self.root / "manifest.json").read_text())
        mail, feedback = "db/mail-capture.sqlite.zst", "db/feedback.sqlite.zst"
        shutil.copy(self.root / mail, self.root / feedback)   # one sealed piece under another's name
        manifest["pieces"][feedback]["sha256"] = self.cb._sha256(self.root / feedback)
        (self.root / "manifest.json").write_text(json.dumps(manifest))
        self.assertIn(f"unreadable:{feedback}", self.cb.restore_test()[1]["problems"])

    def test_a_piece_that_would_break_the_floor_is_skipped_and_fails_the_test(self) -> None:
        os.environ["PLX_CAPTURE_BACKUP_MIN_FREE_GB"] = "10"
        (self.blobs / "bb" / "bb03.z").write_bytes(os.urandom(300_000))   # over the margin
        real = shutil.disk_usage

        def usage(path):   # the backup disk has 10 GB + 100 KB free; the stage plenty
            if Path(path) == self.root:
                return mock.Mock(free=10 * 10**9 + 100_000)
            return mock.Mock(free=real(path).free + 10**12)
        with mock.patch.object(self.cb.shutil, "disk_usage", side_effect=usage):
            code, out = self.cb.backup()
        self.assertEqual(code, 3)
        # Small pieces fit in priority order; a raw estimate over the margin is skipped.
        self.assertIn("db/feedback.sqlite.zst", json.loads(
            (self.root / "manifest.json").read_text())["pieces"])
        self.assertEqual(out["skipped"], {"blobs/mail-bb.tar.zst": "disk_guard"})
        self.assertFalse((self.root / "blobs" / "mail-bb.tar.zst").exists())
        code, checked = self.cb.restore_test()
        self.assertEqual(code, 1)
        self.assertTrue(any(p.startswith("skipped:") for p in checked["problems"]))

    def test_a_database_is_guarded_at_its_compressed_size_not_a_raw_guess(self) -> None:
        # 11-17: the 27 GB mail store (~3 GB compressed) was skipped on a raw/4 guess with
        # 16 GB free over a 10 GB floor; the guard must weigh what is actually written.
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        db.executemany("INSERT INTO t VALUES (?)", [("same text " * 50,) for _ in range(8000)])
        db.commit()
        db.close()
        os.environ["PLX_CAPTURE_BACKUP_MIN_FREE_GB"] = "10"
        real = shutil.disk_usage
        key = "db/mail-capture.sqlite.zst"

        def run(margin: int):
            def usage(path):   # the backup disk sits `margin` bytes over its floor
                if Path(path) == self.root:
                    return mock.Mock(free=10 * 10**9 + margin)
                return mock.Mock(free=real(path).free + 10**12)
            with mock.patch.object(self.cb.shutil, "disk_usage", side_effect=usage):
                return self.cb.backup()
        raw = (self.state / "mail-capture" / "capture.db").stat().st_size
        held = json.loads((self.root / "manifest.json").read_text())["pieces"][key]
        # under the margin compressed, over it as raw/4: written
        self.assertGreater(raw // 4, 400_000)
        code, out = run(400_000)
        self.assertEqual((code, out["skipped"]), (0, {}), out)
        piece = json.loads((self.root / "manifest.json").read_text())["pieces"][key]
        self.assertEqual(piece["raw_bytes"], raw)
        self.assertNotEqual(piece["sha256"], held["sha256"])
        self.assertEqual(self.cb.restore_test()[0], 0)
        # over the margin even compressed: skipped, the held copy intact, no leftover anywhere
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        db.executemany("INSERT INTO t VALUES (?)", [(os.urandom(64).hex(),) for _ in range(500)])
        db.commit()
        db.close()
        code, out = run(1_000)
        self.assertEqual((code, out["skipped"].get(key)), (3, "disk_guard"), out)
        self.assertEqual(self.cb._sha256(self.root / key), piece["sha256"])
        self.assertEqual([p.name for p in (self.root / "db").iterdir() if p.suffix == ".tmp"], [])
        self.assertFalse((self.tmp / "stage" / "mail-capture.sqlite.zst").exists())
        self.assertFalse((self.tmp / "stage" / "mail-capture.sqlite").exists())

    def test_a_store_is_copied_with_no_room_to_stage_it_and_restore_checks_without_room(self):
        # 11-18: the 27 GB mail store was staged as a plain copy on the data volume and skipped
        # for want of ~51 GB there; the copy is now streamed, so a stage with no room is fine.
        key = "db/mail-capture.sqlite.zst"
        real = shutil.disk_usage

        def usage(stage_free: int):
            def fn(path):
                if Path(path) == self.tmp / "stage":
                    return mock.Mock(free=stage_free)
                return mock.Mock(free=real(path).free + 10**12)
            return mock.patch.object(self.cb.shutil, "disk_usage", side_effect=fn)
        with usage(0):
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]), (0, {}), out)
        self.assertEqual(len(json.loads((self.root / "manifest.json").read_text())
                             ["pieces"][key]["raw_sha256"]), 64)
        self.assertEqual(list((self.tmp / "stage").iterdir()), [])   # nothing left staged
        with usage(10**13):
            self.assertEqual(self.cb.restore_test()[1]["digest_only"], [])   # room: unpacked
        # no room to unpack beside the live stores: the unpacked bytes are checked against
        # the digest of the snapshot that passed integrity_check
        with usage(0):
            code, checked = self.cb.restore_test()
        self.assertEqual((code, checked["problems"]), (0, []), checked)
        self.assertIn(key, checked["digest_only"])
        manifest = json.loads((self.root / "manifest.json").read_text())
        manifest["pieces"][key]["raw_sha256"] = "0" * 64
        (self.root / "manifest.json").write_text(json.dumps(manifest))
        with usage(0):
            self.assertIn(f"unreadable:{key}", self.cb.restore_test()[1]["problems"])

    def test_an_unchanged_store_keeps_its_copy_when_there_is_no_room_for_another(self):
        """11-18: the 6.5 GB mail blob pack, unchanged for days, could not be rewritten beside
        its held copy on a 15 GB root disk; an unchanged store is confirmed current instead
        (by its image digest; a copy from before the digest was recorded is unpacked once)."""
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        key = "db/mail-capture.sqlite.zst"
        manifest = json.loads((self.root / "manifest.json").read_text())
        del manifest["pieces"][key]["raw_sha256"]   # a copy of the previous release
        (self.root / "manifest.json").write_text(json.dumps(manifest))
        held = (self.root / key).read_bytes()
        os.environ["PLX_CAPTURE_BACKUP_MIN_FREE_GB"] = "10"
        real = shutil.disk_usage

        def tight(path):   # the backup disk has under one held copy over its floor
            if Path(path) == self.root:
                return mock.Mock(free=10 * 10**9 + len(held) // 2)
            return mock.Mock(free=real(path).free + 10**12)
        with mock.patch.object(self.cb.shutil, "disk_usage", side_effect=tight):
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]), (0, {}), out)
        self.assertEqual((self.root / key).read_bytes(), held)
        piece = json.loads((self.root / "manifest.json").read_text())["pieces"][key]
        self.assertEqual(len(piece["raw_sha256"]), 64)
        self.assertEqual(piece["written_at"], manifest["pieces"][key]["written_at"])
        self.assertGreaterEqual(piece["current_at"], piece["written_at"])
        self.assertGreaterEqual(out["kept"], 1)
        # changed: there is no room for its copy, the held one stays and the run says so
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        db.executemany("INSERT INTO t VALUES (?)", [(os.urandom(64).hex(),) for _ in range(500)])
        db.commit()
        db.close()
        with mock.patch.object(self.cb.shutil, "disk_usage", side_effect=tight):
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"].get(key)), (3, "disk_guard"), out)
        self.assertEqual((self.root / key).read_bytes(), held)

    def test_the_blob_pack_is_copied_and_its_writer_is_not_held_off_during_the_shards(self):
        """The pack keeps a rollback journal: a snapshot held through the blob phase would stop
        its writer. Its keys are taken under the snapshot and its lock let go at once."""
        pack = self.state / "mail-capture" / "blobs" / "pack.sqlite"
        db = sqlite3.connect(pack)
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("CREATE TABLE packed (id INTEGER PRIMARY KEY, name TEXT, data BLOB)")
        db.execute("INSERT INTO packed VALUES (1, 'x.z', x'00')")
        db.commit()
        db.close()
        wrote = []
        real_blobs = self.cb.Run.blobs

        def blobs(run, store, rel):   # the packer writes while the shards are copied
            w = sqlite3.connect(pack, timeout=0.5)
            try:
                w.execute("INSERT INTO packed VALUES (?, 'y.z', x'01')", (len(wrote) + 2,))
                w.commit()
                wrote.append(store)
            finally:
                w.close()
            self.assertEqual(run.packed("mail", {"0" * 64}), set())   # keys readable
            return real_blobs(run, store, rel)
        with self.stage_free, mock.patch.object(self.cb.Run, "blobs", blobs):
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]), (0, {}), out)
        self.assertIn("db/mail-blob-pack.sqlite.zst",
                      json.loads((self.root / "manifest.json").read_text())["pieces"])
        self.assertEqual(wrote, ["sharepoint", "mail"])
        self.assertEqual(list((self.tmp / "stage").iterdir()), [])

    def test_a_store_swapped_in_by_a_rename_while_held_is_never_read(self):
        """The mail capture's vacuum renames a new file over the store: the snapshot's file
        and the path must still be one, else the piece is skipped and the copy kept."""
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        key = "db/mail-capture.sqlite.zst"
        held = (self.root / key).read_bytes()
        source = (self.state / "mail-capture" / "capture.db").resolve()
        real_stat = os.stat

        def swapped(path, *a, **kw):   # the path now names another file
            got = real_stat(path, *a, **kw)
            if str(path) == str(source):
                return os.stat_result((got.st_mode, got.st_ino + 1) + tuple(got)[2:])
            return got
        with self.stage_free, mock.patch.object(self.cb.os, "stat", side_effect=swapped):
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]),
                         (3, {key: "snapshot_failed:store_replaced"}), out)
        self.assertEqual((self.root / key).read_bytes(), held)

    def test_off_runs_the_script_alone_with_nothing_else_installed(self) -> None:
        """The unit runs the installed script alone (python3 -I, only its own folder on the
        path). Switch unset: backup and restore-test work and import no sealing code."""
        import subprocess
        import sys
        alone = self.tmp / "installed"
        alone.mkdir()
        shutil.copy(SCRIPT, alone / "capture_backup.py")
        env = {k: v for k, v in os.environ.items() if not k.startswith("PLX_CAPTURE_BACKUP_ENCRYPT")
               and not k.startswith("PLX_CAPTURE_BACKUP_RECIPIENT")}
        env.pop("PYTHONPATH", None)
        for command in ("backup", "restore-test"):
            run = subprocess.run([sys.executable, "-I", str(alone / "capture_backup.py"), command],
                                 env=env, cwd=self.tmp, capture_output=True, text=True, timeout=300)
            self.assertNotIn("ModuleNotFoundError", run.stderr)
            self.assertNotIn("filestream", run.stderr + run.stdout)
            self.assertEqual(run.returncode, 0, (command, run.stdout[-600:], run.stderr[-600:]))
        self.assertIsNone(self.cb.configure_seal())   # and a bad value is still refused
        with mock.patch.dict(os.environ, {"PLX_CAPTURE_BACKUP_ENCRYPT": "maybe"}):
            with self.assertRaises(ValueError):
                self.cb.configure_seal()

    WRITER = """
import os, sqlite3, sys, time
w = sqlite3.connect(sys.argv[1], timeout=0.05)
w.execute("PRAGMA journal_size_limit=65536")
started = time.time()
i = 0
while time.time() - started < float(sys.argv[2]):
    try:
        w.execute("INSERT INTO t (v) VALUES (?)", (os.urandom(300).hex(),))
        w.execute("INSERT INTO t (v) VALUES (?)", (str(i) * 50,))
        w.execute("UPDATE n SET c = c + 1")
        w.commit()
        if i % 5 == 0:   # what the capture does after each run: never waits for a reader
            w.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    except sqlite3.OperationalError:
        w.rollback()   # rollback journal: blocked while the snapshot is held
    i += 1
    time.sleep(0.002)
"""

    def test_the_streamed_image_is_the_held_snapshot_while_another_process_writes(self):
        """The image is read from the file with the WAL laid over it while a writer in another
        process keeps committing and checkpointing (TRUNCATE, a 64 KB WAL size limit): it must
        equal the snapshot the read transaction holds (no torn transaction, every invariant
        kept) and pass integrity_check once restored. In another process because POSIX locks
        are per process: 11-18 a probe that opened and closed the -shm dropped the snapshot's
        read lock, the writer restarted the WAL under it, and only a writer outside the
        process could show it."""
        import subprocess
        import sys
        import time

        for mode in ("wal", "delete"):
            with self.subTest(journal=mode):
                path = self.tmp / f"live-{mode}.db"
                w = sqlite3.connect(path)
                w.execute(f"PRAGMA journal_mode={mode}")
                w.execute("PRAGMA wal_autocheckpoint=0")
                w.execute("CREATE TABLE t (k INTEGER PRIMARY KEY, v TEXT)")
                w.execute("CREATE TABLE n (c INTEGER)")
                w.execute("INSERT INTO n VALUES (0)")
                w.commit()
                for i in range(300):   # committed frames the overlay must carry
                    w.execute("INSERT INTO t (v) VALUES (?)", (os.urandom(300).hex(),))
                    w.execute("INSERT INTO t (v) VALUES (?)", (str(i) * 50,))
                    w.execute("UPDATE n SET c = c + 1")
                    w.commit()
                w.close()
                writer = subprocess.Popen([sys.executable, "-c", self.WRITER, str(path), "6"])
                image = bytearray()

                def slow(block: bytes) -> None:
                    image.extend(block)
                    time.sleep(0.004)
                try:
                    time.sleep(0.5)   # the writer is committing
                    with mock.patch.object(self.cb, "READ_BYTES", 4096), \
                            self.cb.snapshot(path, self.tmp) as (conn, reader, raw):
                        held = (conn.execute("SELECT count(*) FROM t").fetchone()[0],
                                conn.execute("SELECT c FROM n").fetchone()[0])
                        size, sha = reader(slow)
                        time.sleep(0.5)   # checkpoints keep trying under the held snapshot
                        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0],
                                         "ok")
                        again = conn.execute("SELECT count(*) FROM t").fetchone()[0]
                finally:
                    writer.wait(timeout=60)
                self.assertEqual((size, len(image)), (raw, raw))
                self.assertEqual(held[0], again)
                restored = self.tmp / f"restored-{mode}.db"
                restored.write_bytes(bytes(image))
                r = sqlite3.connect(restored)
                try:
                    self.assertEqual(r.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    got = (r.execute("SELECT count(*) FROM t").fetchone()[0],
                           r.execute("SELECT c FROM n").fetchone()[0])
                finally:
                    r.close()
                self.assertEqual(got, held)          # exactly the held snapshot
                self.assertEqual(got[0], 2 * got[1])  # no torn transaction
                after = sqlite3.connect(path)
                try:
                    final = after.execute("SELECT c FROM n").fetchone()[0]
                finally:
                    after.close()
                self.assertGreater(final, got[1] + 10)   # the writer kept committing

    def test_the_copy_stays_within_its_root_disk_budget_and_prunes_what_no_piece_names(self):
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out["pruned"]), (0, 0))
        held = json.loads((self.root / "manifest.json").read_text())["pieces"]
        stray = [self.root / "db" / "retired-store.sqlite.zst",
                 self.root / "blobs" / "mail-zz.tar.zst", self.root / "lists" / "db_old.gz"]
        for path in stray:
            path.write_bytes(b"x" * 100)
        (self.blobs / "cc").mkdir()
        (self.blobs / "cc" / "cc01.z").write_bytes(os.urandom(50_000))   # a new shard
        os.environ["PLX_CAPTURE_BACKUP_BUDGET_GB"] = str(   # room for what is held, not it
            (sum(p["bytes"] for p in held.values()) + 10_000) / 1e9)
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual(code, 3)                         # over budget: skipped, never removed
        self.assertEqual(out["skipped"], {"blobs/mail-cc.tar.zst": "budget"})
        self.assertEqual(out["pruned"], 0)                # a run that skipped prunes nothing
        self.assertTrue(all(p.exists() for p in stray))
        del os.environ["PLX_CAPTURE_BACKUP_BUDGET_GB"]
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out["pruned"], out["pruned_bytes"]), (0, 3, 300))
        self.assertFalse(any(p.exists() for p in stray))
        for key in json.loads((self.root / "manifest.json").read_text())["pieces"]:
            self.assertTrue((self.root / key).is_file(), key)
        self.assertEqual(self.cb.restore_test()[0], 0)

    def test_an_unreadable_manifest_never_lets_a_run_prune_a_held_copy(self):
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        held = self.root / "db" / "feedback.sqlite.zst"
        self.assertTrue(held.is_file())
        (self.state / "feedback" / "feedback.sqlite").unlink()     # the source is lost
        for broken in ("", "{not json"):
            (self.root / "manifest.json").write_text(broken)       # and the manifest unread
            with self.stage_free:
                code, out = self.cb.backup()
            self.assertEqual((out["pruned"], out["prune_skipped"]), (0, "no_prior_manifest"))
            self.assertEqual(code, 3)                     # adopted: the restore test fails once
            self.assertIn("db/feedback.sqlite.zst", out["skipped"])   # adopted, its source lost
            self.assertTrue(json.loads((self.root / "manifest.json").read_text())
                            ["pieces"]["db/feedback.sqlite.zst"]["adopted"])
            self.assertEqual(self.cb.restore_test()[0], 1)
            for _ in range(2):        # no later run prunes it; its lost source keeps failing
                with self.stage_free:
                    code, out = self.cb.backup()
                self.assertEqual((code, out["pruned"]), (3, 0))
                self.assertEqual(out["skipped"], {"db/feedback.sqlite.zst": "source_missing"})
                self.assertTrue(held.is_file(), broken)
            self.assertEqual(self.cb.restore_test()[0], 1)

    def test_the_root_floor_is_the_one_in_ops_health(self):
        from operating import ops_health
        self.assertEqual(self.cb.ROOT_FLOOR_GB, ops_health.DISK_FLOOR_GB["/"])

    def pieces(self) -> dict:
        return {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file() and "lists" not in p.parts
                and p.name != "manifest.json"}

    def test_a_wiped_or_unmounted_volume_never_replaces_the_copy(self) -> None:
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        held = self.pieces()
        # the data volume came back empty (instance store after a stop/start)
        shutil.rmtree(self.state)
        self.state.mkdir()
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual((code, out), (4, {"refused": "sentinel_missing:mail-capture/capture.db"}))
        # not on the mounted volume (an empty mountpoint directory): refused too
        os.environ["PLX_CAPTURE_BACKUP_MOUNT"] = str(self.tmp)
        with self.stage_free:
            self.assertEqual(self.cb.backup()[1], {"refused": "state_not_on_mounted_volume"})
        self.assertEqual(self.pieces(), held)
        self.assertEqual(self.cb.restore_test()[1]["problems"], [])

    def test_a_lost_source_keeps_its_copy_and_fails_the_restore_test(self) -> None:
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        held = self.pieces()
        (self.state / "feedback" / "feedback.sqlite").unlink()          # a store gone
        (self.state / "case-originals" / "f1").unlink()                  # a file gone
        (self.blobs / "aa" / "aa01.z").unlink()                          # a blob gone
        (self.blobs / "bb" / "bb02.z").write_bytes(b"new")               # one more, kept going
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual(code, 3)
        self.assertEqual(out["skipped"], {"db/feedback.sqlite.zst": "source_missing",
                                          "files.tar.zst": "source_missing:1",
                                          "blobs/mail-aa.tar.zst": "source_missing:1"})
        now = self.pieces()
        for key in ("db/feedback.sqlite.zst", "files.tar.zst", "blobs/mail-aa.tar.zst"):
            self.assertEqual(now[key], held[key], key)
        self.assertNotEqual(now["blobs/mail-bb.tar.zst"], held["blobs/mail-bb.tar.zst"])
        code, checked = self.cb.restore_test()
        self.assertEqual(code, 1)
        self.assertIn("skipped:db/feedback.sqlite.zst:source_missing", checked["problems"])
        # Not lost: a blob in another stored form, or one its store deleted on purpose (no
        # longer in its blobs table, a people-exclusion purge): the shard is copied again.
        (self.blobs / "bb" / "bb01.z").rename(self.blobs / "bb" / "bb01.dropped")
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        db.execute("CREATE TABLE blobs (sha256 TEXT PRIMARY KEY)")
        db.execute("INSERT INTO blobs VALUES ('bb01'), ('bb02')")
        db.commit()
        db.close()
        with self.stage_free:
            out = self.cb.backup()[1]
        self.assertNotIn("blobs/mail-bb.tar.zst", out["skipped"])
        self.assertNotIn("blobs/mail-aa.tar.zst", out["skipped"])   # aa01: purged on purpose
        names = self.cb.Run(self.root, self.tmp / "stage", 0).old_names("blobs/mail-aa.tar.zst")
        self.assertEqual(names, {"aa/aa02.z"})

    def test_a_retired_cache_an_older_copy_held_is_never_counted_lost(self) -> None:
        # GA-F10: the SharePoint file facts moved into the shared lookup file; a copy made
        # while they were still a loose file must not hold every later files backup back.
        facts = self.state / "sharepoint-capture" / ".file-facts.json"
        facts.parent.mkdir(parents=True)
        facts.write_text("{}")
        with self.stage_free, mock.patch.object(
                self.cb, "FILES", (*self.cb.FILES, *self.cb.RETIRED_FILES)):
            self.assertEqual(self.cb.backup()[0], 0)
        self.assertIn(str(facts).lstrip("/"),
                      self.cb.Run(self.root, self.tmp / "stage", 0).old_names("files.tar.zst"))
        facts.unlink()
        (self.state / "case-originals" / "f2").write_bytes(b"new")
        with self.stage_free:
            code, out = self.cb.backup()
        self.assertEqual(code, 0, out)
        self.assertNotIn("files.tar.zst", out["skipped"])
        names = self.cb.Run(self.root, self.tmp / "stage", 0).old_names("files.tar.zst")
        self.assertIn(str(self.state / "case-originals" / "f2").lstrip("/"), names)
        self.assertNotIn(str(facts).lstrip("/"), names)
        # a file still listed that is gone is still lost
        (self.state / "case-originals" / "f1").unlink()
        with self.stage_free:
            out = self.cb.backup()[1]
        self.assertEqual(out["skipped"].get("files.tar.zst"), "source_missing:1")

    def test_a_copy_that_fails_its_integrity_check_never_replaces_the_good_one(self) -> None:
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        held = self.pieces()["db/mail-capture.sqlite.zst"]
        real = sqlite3.connect

        class Bad:   # the store's snapshot reads as damaged
            def __init__(self, conn):
                self.conn = conn

            def execute(self, sql, *a):
                if "integrity_check" in sql:
                    return mock.Mock(fetchone=lambda: ("*** page 3 is never used",))
                return self.conn.execute(sql, *a)

            def __getattr__(self, name):
                return getattr(self.conn, name)

        def connect(target, *a, **kw):
            conn = real(target, *a, **kw)
            return Bad(conn) if "mail-capture/capture.db?mode=ro" in str(target) else conn
        with self.stage_free, mock.patch.object(self.cb.sqlite3, "connect", side_effect=connect):
            code, out = self.cb.backup()
        self.assertEqual((code, out["skipped"]),
                         (3, {"db/mail-capture.sqlite.zst": "integrity_failed"}))
        self.assertEqual(self.pieces()["db/mail-capture.sqlite.zst"], held)

    def test_a_reprovisioned_volume_with_fresh_small_stores_never_replaces_the_copy(self) -> None:
        """11-12 review C: /data re-made and the captures re-created small stores before a
        restore: no database copy is replaced by a far smaller one, no old blob counts as
        purged (its database was held back), and another filesystem refuses the run."""
        with self.stage_free:
            self.assertEqual(self.cb.backup()[0], 0)
        held = self.pieces()
        recorded = json.loads((self.root / "manifest.json").read_text())["volume"]
        shutil.rmtree(self.state)
        for rel in ("mail-capture/capture.db", "feedback/feedback.sqlite"):
            (self.state / rel).parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.state / rel)
            db.execute("CREATE TABLE blobs (sha256 TEXT PRIMARY KEY)")   # schema only
            db.commit()
            db.close()
        (self.state / "mail-capture" / "blobs" / "sha256" / "aa").mkdir(parents=True)
        (self.state / "mail-capture" / "blobs" / "sha256" / "aa" / "aa09.z").write_bytes(b"n")
        # the same filesystem (or one the run cannot tell apart): the size guard holds
        with self.stage_free, mock.patch.object(self.cb, "volume_id", return_value=recorded):
            code, out = self.cb.backup()
        self.assertEqual(code, 3)
        self.assertEqual(out["skipped"]["db/mail-capture.sqlite.zst"], "shrunk")
        self.assertEqual(out["skipped"]["db/feedback.sqlite.zst"], "shrunk")
        self.assertEqual(out["skipped"]["blobs/mail-aa.tar.zst"], "source_missing:2")
        self.assertEqual(out["skipped"]["blobs/mail-bb.tar.zst"], "source_missing")
        self.assertEqual(self.pieces(), held)
        self.assertIn("skipped:db/mail-capture.sqlite.zst:shrunk",
                      self.cb.restore_test()[1]["problems"])
        # another filesystem: refused outright, nothing written, until a person adopts it
        for now in ("another-uuid", None):
            with self.subTest(volume=now), self.stage_free, \
                    mock.patch.object(self.cb, "volume_id", return_value=now):
                self.assertEqual(self.cb.backup(), (4, {"refused": "volume_changed" if now
                                                        else "volume_unknown"}))
        self.assertEqual(self.pieces(), held)
        # adopted (after a restore): the run goes on, the size guard still holds unless the
        # person also names the stores whose smaller copy is wanted
        os.environ["PLX_CAPTURE_BACKUP_ACCEPT_VOLUME"] = "another-uuid"
        os.environ["PLX_CAPTURE_BACKUP_ACCEPT_SHRINK"] = "feedback"
        with self.stage_free, mock.patch.object(self.cb, "volume_id",
                                                return_value="another-uuid"):
            code, out = self.cb.backup()
        self.assertEqual(out["skipped"]["db/mail-capture.sqlite.zst"], "shrunk")
        self.assertNotIn("db/feedback.sqlite.zst", out["skipped"])
        self.assertEqual(self.pieces()["db/mail-capture.sqlite.zst"],
                         held["db/mail-capture.sqlite.zst"])
        self.assertEqual(json.loads((self.root / "manifest.json").read_text())["volume"],
                         "another-uuid")


if __name__ == "__main__":
    unittest.main()
