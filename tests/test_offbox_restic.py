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

REAL_REPO = r.Repo


class FakeRepo:
    held_password = False
    sizes = [1000, 1000 + 5_000_000, 1000 + 5_000_000]
    prune_error = b""
    # nine older complete nights, each under its own dated paths (one restic group apiece)
    older = [{"id": f"{d:02d}" + "c"*62, "tags": ["complete", f"pg-202612{d:02d}T081713Z"],
              "hostname": "plx-box", "time": f"2026-12-{d:02d}T12:00:00.5+00:00",
              "paths": [f"input/data/backups/daily/plx-202612{d:02d}T081713Z.dump"]}
             for d in range(5, 14)]

    def __init__(self, cfg, host):
        self.cfg, self.host, self.calls = cfg, host, []
        FakeRepo.last = self
        self._sizes = list(self.sizes)

    def refuse_password_here(self):
        if self.held_password:
            raise r.Fail(f"restic_password_on_data_host:{self.host}")

    def size(self):
        return self._sizes.pop(0)

    timed_out = False

    code, late, fault, on_read = 0, False, "", None

    def backup(self, args, timeout, log=print, *, cwd=None, stall=None, on_progress=None):
        self.root = cwd
        self.calls.append(tuple(args))
        self.timeout = timeout
        self.listed = Path(args[args.index("--files-from-verbatim") + 1]).read_text().split()
        if self.on_read:
            self.on_read(cwd)
        if self.timed_out:
            return 143, {}, "", True, {"bytes_done": 2, "files_done": 0}
        return self.code, {"message_type": "summary", "snapshot_id": "a"*64, "data_added": 9,
                   "total_bytes_processed": sum((cwd / p).stat().st_size for p in self.listed),
                   "total_files_processed": 0 if self.fault == "count" else len(self.listed)}, "", self.late, {"bytes_done": 3}

    def restic(self, *args, **kw):
        self.calls.append(args)
        if args[0] == "tag" and self.fault == "tag":
            return CompletedProcess(args, 1, b"", b"")
        if args[0] == "snapshots":
            snaps = [{"original": "a"*64, "id": "b"*64, "tags": ["complete", "pg-20261218T102704Z"],
                      "hostname": "plx-box", "time": "2026-12-18T12:23:45.123456789+00:00",
                      "paths": ["input/data/backups/daily/plx-20261218T102704Z.dump"]}]
            n = {"missing": 0, "ambiguous": 2}.get(self.fault, 1)
            return CompletedProcess(args, 0, json.dumps(snaps*n + self.older).encode(), b"")
        if args[0] == "forget" and self.prune_error:
            return CompletedProcess(args, 1, b"", self.prune_error)
        return CompletedProcess(args, 0, b"", b"")


class Copy(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.d)
        self.d = self.d / "capture"
        self.d.mkdir()
        good, bad = self.d / "good.zst", self.d / "bad.zst"
        good.write_bytes(b"good")
        bad.write_bytes(b"tampered")
        self.items = [{"rel": "capture/good", "path": str(good), "sha256": hashlib.sha256(b"good").hexdigest()},
                      {"rel": "capture/bad", "path": str(bad), "sha256": hashlib.sha256(b"bad").hexdigest()}]
        pw = self.d / "pass"
        pw.write_text("x" * 44 + "\n")
        os.chmod(pw, 0o600)
        env = {"PLX_CAPTURE_BACKUP_DIR": str(self.d), "PLX_OFFBOX_RESTIC_PASS": str(pw), "PLX_OFFBOX_STATE": str(self.d / "state")}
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
        self.assertEqual(FakeRepo.last.listed, [self.items[0]["path"].lstrip("/")])
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertIn("digest_mismatch:capture/bad", out["problems"])
        self.assertEqual(out["sent_bytes"], 5_000_000)   # repository growth
        self.assertEqual((out["bytes_processed"], out["files_processed"]), (4, 1))
        backup = [c for c in FakeRepo.last.calls if c[0] == "backup"][0]
        self.assertIn("incomplete", backup)
        # a bad night never forgets: older complete snapshots cannot age out
        self.assertEqual([c for c in FakeRepo.last.calls if c[0] == "forget"], [])

    def test_replacement_during_transfer_preserves_old_bytes_and_promotes_exact_id(self):
        self.items.pop()
        self.items.append({**self.items[0], "sha256": None})
        source = Path(self.items[0]["path"])
        def rotate(repo, cwd):
            new = source.with_suffix(".new")
            new.write_bytes(b"new")
            os.replace(new, source)
            self.assertEqual(len(repo.listed), 1)
            self.assertEqual((cwd / repo.listed[0]).read_bytes(), b"good")
        with mock.patch.object(FakeRepo, "on_read", rotate):
            code, out = r.copy(r.Settings())
        self.assertEqual((code, out["snapshot"], out["files_selected"]), (0, "b"*64, 1))
        self.assertFalse(FakeRepo.last.root.exists())
        self.assertEqual(source.read_bytes(), b"new")
        calls = FakeRepo.last.calls
        self.assertIn("pending", next(c for c in calls if c[0] == "backup"))
        self.assertIn(("tag", "--remove", "pending", "--add", "complete", "a"*64), calls)

    def test_partial_or_changed_upload_is_never_published_or_pruned(self):
        self.items.pop()
        def mutate(repo, cwd):
            Path(self.items[0]["path"]).write_bytes(b"changed contents")
        for event in ("mutation", "exit3", "timeout"):
            with self.subTest(event=event):
                Path(self.items[0]["path"]).write_bytes(b"good")
                with mock.patch.object(FakeRepo, "code", 3 if event == "exit3" else 0), \
                        mock.patch.object(FakeRepo, "late", event == "timeout"), \
                        mock.patch.object(FakeRepo, "on_read", mutate if event == "mutation" else None):
                    code, out = r.copy(r.Settings())
                self.assertEqual((code, out["status"]), (1, "failed"))
                self.assertFalse({"tag", "forget"} & {c[0] for c in FakeRepo.last.calls})
                self.assertFalse(FakeRepo.last.root.exists())

    def test_publication_must_resolve_one_exact_id(self):
        self.items.pop()
        for event in ("tag", "missing", "ambiguous"):
            with self.subTest(event=event), mock.patch.object(FakeRepo, "fault", event):
                with self.assertRaises(r.Fail):
                    r.copy(r.Settings())
                self.assertNotIn("forget", [c[0] for c in FakeRepo.last.calls])
                self.assertFalse(FakeRepo.last.root.exists())

    def test_a_marker_replaced_during_read_cannot_certify_a_generation(self):
        manifest, marker = self.d / "manifest.json", self.d / "last-run.json"
        now = "2026-12-12T00:00:00+00:00"
        manifest.write_text(json.dumps({"completed_at": now, "complete": True}))
        marker.write_text(json.dumps({"code": 0, "finished_at": now}))
        original_load = json.load

        def replace(handle):
            old = original_load(handle)
            failed = marker.with_suffix(".new")
            failed.write_text(json.dumps({"code": 1, "finished_at": now}))
            os.replace(failed, marker)
            return old

        with mock.patch.object(r.json, "load", side_effect=replace) as read:
            self.assertFalse(r._capture_finished(self.d, manifest))
            read.assert_called_once()

    def test_a_summary_missing_a_file_is_not_published(self):
        self.items.pop()
        with mock.patch.object(FakeRepo, "fault", "count"):
            code, out = r.copy(r.Settings())
        self.assertEqual(code, 1)
        self.assertIn("snapshot_input_count_mismatch", out["problems"])
        self.assertFalse({"tag", "forget"} & {c[0] for c in FakeRepo.last.calls})

    def test_bad_listing_and_interrupted_generation_never_qualify(self):
        import gzip
        self.items.pop()
        manifest, marker, listing = (self.d / name for name in
                                      ("manifest.json", "last-run.json", "names.gz"))
        now = "2026-12-12T00:00:00+00:00"
        manifest.write_text(json.dumps({"completed_at": now, "complete": True}))
        marker.write_text(json.dumps({"code": 0, "finished_at": now}))
        self.items.append(dict(path=str(manifest), rel="manifest.json",
                               sha256=hashlib.sha256(manifest.read_bytes()).hexdigest()))
        self.items.append(dict(path=str(listing), rel="names.gz",
                               listing=hashlib.sha256(b"names\n").hexdigest()))
        listing.write_bytes(gzip.compress(b"names\n"))
        self.assertEqual(r.copy(r.Settings())[0], 0)
        os.utime(marker, (1, 1))
        self.assertIn("capture_generation_unfinished", r.copy(r.Settings())[1]["problems"])
        marker.write_text(json.dumps({"code": 1, "finished_at": now}))
        self.assertIn("capture_generation_unfinished", r.copy(r.Settings())[1]["problems"])
        marker.write_text(json.dumps({"code": 0, "finished_at": now}))
        for bad in (gzip.compress(b"wrong"), b"bad gzip"):
            listing.write_bytes(bad)
            self.assertIn("digest_mismatch:names.gz", r.copy(r.Settings())[1]["problems"])
            self.assertNotIn("tag", [c[0] for c in FakeRepo.last.calls])

    def test_orphan_low_space_and_unsafe_inputs_fail_closed(self):
        self.items.pop()
        cfg = r.Settings()
        with mock.patch.object(r.shutil, "disk_usage", return_value=mock.Mock(free=1)):
            with self.assertRaisesRegex(r.Fail, "space_low"):
                r.copy(cfg)
        source = Path(self.items[0]["path"])
        link = source.with_suffix(".link")
        link.symlink_to(source)
        for path in (link, source.parent / ".." / "other", source.with_name("bad\nline")):
            with self.subTest(path=path), self.assertRaises(r.Fail):
                self.items[0]["path"] = str(path)
                r.copy(cfg)
        orphan = cfg.capture_dir.parent / ".offbox-restic-input"
        orphan.mkdir()
        with self.assertRaisesRegex(r.Fail, "already_exists"):
            r.copy(cfg)
        self.assertTrue(orphan.is_dir())

    def test_upload_is_limited_by_default_and_the_limit_comes_from_the_egress_budget(self):
        code, out = r.copy(r.Settings())
        backup = [c for c in FakeRepo.last.calls if c[0] == "backup"][0]
        # $3.50/day / $0.09 per GB = 38.9 GB, which may arrive within the 6 h window: an
        # ordinary night's ~10 GB is sent in ~1.6 h, not 6.5 h (12-16: past 8 h, into the test)
        self.assertEqual(backup[backup.index("--limit-upload") + 1], "1758")
        self.assertEqual(out["limit_kib"], 1758)
        self.assertLessEqual(1758 * 1024 * r.COPY_WINDOW_HOURS * 3600 / 1e9, 38.9 + 0.1)
        self.assertLess(10e9 / (1758 * 1024) / 3600, 2.0)
        st = self.d / "egress.json"
        st.write_text(json.dumps({"price_usd_per_gb": 0.18}))
        with mock.patch.dict(os.environ, {"PLX_OFFBOX_EGRESS_STATUS": str(st)}):
            self.assertEqual(r.Settings().limit_kib, 879)   # double the price, half the rate
        with mock.patch.dict(os.environ, {"PLX_OFFBOX_LIMIT_KIB": "100"}):
            self.assertEqual(r.Settings().limit_kib, 100)
        with mock.patch.dict(os.environ, {"PLX_OFFBOX_LIMIT_KIB": "fast"}):
            with self.assertRaises(r.Fail):
                r.Settings()

    def test_time_limit_mid_seed_is_seeding_and_resumes_never_failed_or_silent(self):
        FakeRepo.timed_out = True
        self.addCleanup(setattr, FakeRepo, "timed_out", False)
        self.items.pop()
        code, out = r.copy(r.Settings())
        self.assertEqual((code, out["status"], out["problems"]), (0, "seeding", []))
        self.assertIsNone(out["estimated_remaining_hours"])
        self.assertIsNone(out["uploaded_bytes"])
        self.assertEqual((out["files_selected"], out["files_copied"]), (1, None))
        self.assertEqual((out["bytes_processed"], out["files_processed"]), (2, 0))
        self.assertEqual([c for c in FakeRepo.last.calls if c[0] == "forget"], [])
        self.assertEqual(json.loads((self.d / "state" / "status.json").read_text())["status"], "seeding")

    def test_time_limit_with_no_upload_growth_is_a_failure(self):
        FakeRepo.timed_out = True
        self.addCleanup(setattr, FakeRepo, "timed_out", False)
        self.addCleanup(setattr, FakeRepo, "sizes", FakeRepo.sizes)
        FakeRepo.sizes = [1000, 1000, 1000]
        self.items.pop()
        code, out = r.copy(r.Settings())
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertIn("seed_no_progress:time_limit_without_growth", out["problems"])

    def test_progress_never_implies_an_unknown_or_stale_total(self):
        self.assertEqual(r.progress_text({"bytes_done": 2000, "total_bytes": 100,
                                          "files_done": 2}), "2,000 bytes, 2 files processed")
        self.assertEqual(r.progress_text({}), "no progress counts reported")

    def test_real_backup_process_is_stopped_at_the_time_limit(self):
        fake = self.d / "restic"
        fake.write_text("#!/bin/sh\ntest -n \"$RESTIC_PROGRESS_FPS\" || exit 1\n"
                        "for arg do test \"$arg\" != --quiet || exit 1; done\n"
                        "trap 'exit 143' TERM\necho '{\"message_type\":\"status\",\"bytes_done\":1,\"total_bytes\":2}'\nwhile :; do sleep 0.1; done\n")
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PLX_OFFBOX_RESTIC_BIN": str(fake)}):
            repo = REAL_REPO.__new__(REAL_REPO)
            repo.cfg, repo.host, repo.url, repo.sftp = r.Settings(), "h", "sftp:h:x", "ssh"
        messages = []
        code, summary, _, timed_out, counts = repo.backup(
            ["backup", "--json"], timeout=0.5, log=messages.append)
        self.assertEqual(counts, {"bytes_done": 1, "total_bytes": 2})
        self.assertIn("1 of 2 bytes processed", messages[0])
        self.assertTrue(timed_out)
        self.assertEqual(summary, {})

    def test_a_run_stopped_at_its_backstop_is_judged_by_the_set_the_spark_holds(self):
        """'seeding' (the 4-day backstop ended a run mid-set) is not itself a failure: the
        line says the set is part-sent and resumes; the breach is the held set's age."""
        from datetime import datetime, timedelta, timezone
        from operating import ops_alarms_backup as ab
        now = datetime.now(timezone.utc)
        state = self.d / "offstate"
        state.mkdir()
        (state / "restore-status.json").write_text(json.dumps({
            "status": "green", "behind": False, "finished_at": now.isoformat()}))
        for held_h, expect_alarm in ((30, False), (60, True)):
            (state / "status.json").write_text(json.dumps({
                "status": "seeding", "estimated_remaining_hours": 30, "host": "sb4ec",
                "pg_set": "20261213T084247Z", "bytes_processed": 5 * 10**9,
                "source_bytes": 88 * 10**9, "finished_at": (now - timedelta(hours=2)).isoformat()}))
            (state / "held.json").write_text(json.dumps({
                "pg_set": (now - timedelta(hours=held_h)).strftime("%Y%m%dT%H%M%SZ")}))
            chk = ab.offbox_check(now, 30.0, {ab.OFFBOX_STATE_ENV: str(state)})[0]
            self.assertEqual(chk["state"], "breach" if expect_alarm else "ok", chk)
            self.assertIn("the next run resumes", chk["detail"])
            self.assertNotIn("remaining", chk["detail"])

    def test_password_on_the_data_host_and_escrow_mismatch_refuse(self):
        self.items.pop()
        self.assertEqual(r.copy(r.Settings())[1]["status"], "green")
        forget = [c for c in FakeRepo.last.calls if c[0] == "forget"][0]
        self.assertIn("unlimited", forget)                # never repack (repacking uploads)
        # only complete snapshots, named by ID: the newest 7 of 10 stay, the 3 oldest go
        self.assertEqual([a for a in forget if len(a) == 64],
                         [f"{d:02d}" + "c"*62 for d in (7, 6, 5)])
        with mock.patch.object(FakeRepo, "held_password", True), self.assertRaises(r.Fail):
            r.copy(r.Settings())
        with mock.patch.object(r, "escrow", lambda cfg, pw: ["escrow_password_differs:s7d3d"]):
            self.assertEqual(r.copy(r.Settings())[1]["status"], "failed")

    def test_a_stale_lock_is_cleared_before_the_prune_and_a_failed_prune_says_why(self):
        self.items.pop()
        self.assertEqual(r.copy(r.Settings())[1]["status"], "green")
        names = [c[0] for c in FakeRepo.last.calls]
        self.assertLess(names.index("unlock"), names.index("forget"))
        self.assertNotIn("--remove-all", FakeRepo.last.calls[names.index("unlock")])  # live locks stay
        err = b"unable to create lock in backend: repository is already locked by PID 362304"
        with mock.patch.object(FakeRepo, "prune_error", err):
            code, out = r.copy(r.Settings())
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertTrue(any(p.startswith("restic_prune_failed:1:") and "already locked" in p
                            for p in out["problems"]), out["problems"])


class RetentionAcrossDatedNights(unittest.TestCase):
    """Each night's set has dated file names, so restic's own keep-last (per host and paths)
    kept every night for good (12-18: 12 complete snapshots, 449 GB on sb4ec). The newest
    PLX_OFFBOX_KEEP of the host count over all paths; the restore-tested one always stays."""

    def snaps(self, days):
        return [{"id": f"{d:02d}" + "e"*62, "tags": ["complete", f"pg-d{d}"], "hostname": "plx-box",
                 "time": f"2026-12-{d:02d}T12:00:00.123456789+00:00",
                 "paths": [f"input/data/backups/daily/plx-202612{d:02d}.dump"]} for d in days]

    def test_the_newest_keep_stay_over_all_paths_and_the_tested_one_is_never_forgotten(self):
        snaps = self.snaps(range(1, 13))
        sid = {d: f"{d:02d}" + "e"*62 for d in range(1, 13)}
        self.assertEqual(r.forget_plan(snaps, 7, None), [sid[d] for d in (5, 4, 3, 2, 1)])
        # the last green restore test read night 2: it stays though 10 newer ones exist
        self.assertEqual(r.forget_plan(snaps, 7, sid[2]), [sid[d] for d in (5, 4, 3, 1)])
        # never below one, and other hosts or unfinished snapshots are never forgotten
        other = [{**snaps[0], "id": "f"*64, "hostname": "elsewhere"},
                 {**snaps[1], "id": "9"*64, "tags": ["incomplete"]}]
        self.assertEqual(r.forget_plan(snaps[:3] + other, 0, None), [sid[2], sid[1]])

    def test_a_listing_it_cannot_read_forgets_nothing(self):
        good = self.snaps([1, 2])
        for bad in ({"not": "a list"}, good + [{"id": "zz", "time": "2026-12-03T00:00:00Z"}],
                    good + [{**good[0], "id": "1"*64, "time": "2026-12-03T00:00:00"}],
                    good + [{**good[0], "id": "2"*64, "time": None}]):
            with self.assertRaises(ValueError):
                r.forget_plan(bad, 1, None)

        class Repo:
            calls = []

            def restic(self, *args, **kw):
                self.calls.append(args)
                return CompletedProcess(args, 0, b"[{]", b"")
        d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, d)
        cfg = mock.Mock(keep=1, state=d)
        repo = Repo()
        problems = r.retain(repo, cfg)
        self.assertTrue(problems and problems[0].startswith("restic_retention_unread:"), problems)
        self.assertNotIn("forget", [c[0] for c in repo.calls])
        # a green restore test's snapshot is read from its status; any other status names none
        (d / "restore-status.json").write_text(json.dumps({"status": "green", "snapshot_id": "3"*64}))
        self.assertEqual(r._tested_snapshot(cfg), "3"*64)
        (d / "restore-status.json").write_text(json.dumps({"status": "failed", "snapshot_id": "3"*64}))
        self.assertIsNone(r._tested_snapshot(cfg))


if __name__ == "__main__":
    unittest.main()


class RestoreTestHoldsAnOlderSet(unittest.TestCase):
    """The off-box restore test proves the copy restores against the digests of the set the
    copy holds (from that snapshot's own manifest); a copy one set behind is "waiting for the
    next copy", never a bare failure, and a damaged file in it still fails."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.d)
        self.daily = self.d / "daily"
        self.daily.mkdir()
        (self.d / "state").mkdir()
        space = mock.patch.object(r.shutil, "disk_usage", return_value=mock.Mock(free=128 * 1024**3))
        self.space = space.start()
        self.addCleanup(space.stop)
        pw = self.d / "pass"
        pw.write_text("x" * 44 + "\n")
        os.chmod(pw, 0o600)
        p = mock.patch.dict(os.environ, {"PLX_OFFBOX_RESTIC_PASS": str(pw),
                                         "PLX_BACKUP_DIR": str(self.d),
                                         "PLX_CAPTURE_BACKUP_DIR": str(self.d / "capture"),
                                         "PLX_OFFBOX_STATE": str(self.d / "state")})
        p.start()
        self.addCleanup(p.stop)

    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    S1 = (_dt.now(_tz.utc) - _td(hours=5)).strftime("%Y%m%dT%H%M%SZ")
    S0 = (_dt.now(_tz.utc) - _td(hours=29)).strftime("%Y%m%dT%H%M%SZ")

    def run_test(self, held: str, remote: dict[str, bytes], current: list[dict]):
        held = {"S0": self.S0, "S1": self.S1}.get(held, held)

        class Repo(FakeRepo):
            def restic(self, *args, **kw):
                self.calls.append(args)
                if args[0] == "snapshots":
                    out = json.dumps([{"time": "2026-12-10T03:42:10Z", "hostname": "plx-box",
                                       "short_id": "a" * 8, "id": "a" * 64,
                                       "tags": [f"pg-{held}", "complete"]}]).encode()
                    return CompletedProcess(args, 0, out, b"")
                if args[0] == "restore":
                    target = Path(args[args.index("--target") + 1])
                    wanted = [args[i + 1] for i, a in enumerate(args) if a == "--include"]
                    for path in wanted:
                        if path in remote:
                            dest = target / path.lstrip("/")
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(remote[path])
                return CompletedProcess(args, 0, b"", b"")
        with mock.patch.object(r, "Repo", Repo), \
                mock.patch.object(r, "escrow", lambda cfg, pw: []), \
                mock.patch.object(r.oc, "_healthy_set", lambda directory: (self.S1, current, [])):
            code, out = r.restore_test(r.Settings())
        from datetime import datetime, timezone
        from operating import ops_alarms_backup as ab
        state = self.d / "state"
        (state / "status.json").write_text(json.dumps(
            {"status": "green", "host": "sb4ec", "finished_at": datetime.now(timezone.utc).isoformat()}))
        line = ab.offbox_check(datetime.now(timezone.utc), 30.0,
                               {ab.OFFBOX_STATE_ENV: str(state)})[0]["detail"]
        return code, out, line

    def sets(self, dump0: bytes):
        d0, d1 = b"dump of S0", b"dump of S1"
        m0 = json.dumps({"files": {"plx-S0.dump": {"sha256": hashlib.sha256(d0).hexdigest(),
                                                   "bytes": len(d0)}}}).encode()
        current = [{"group": "pg", "rel": "daily/plx-S1.dump", "path": str(self.daily / "plx-S1.dump"),
                    "sha256": hashlib.sha256(d1).hexdigest()},
                   {"group": "pg", "rel": "daily/manifest-S1.json",
                    "path": str(self.daily / "manifest-S1.json"), "sha256": None}]
        remote = {str(self.daily / f"manifest-{self.S0}.json"): m0, str(self.daily / "plx-S0.dump"): dump0}
        remote[str(self.daily / f"manifest-{self.S1}.json")] = json.dumps({
            "files": {"plx-S1.dump": {"sha256": hashlib.sha256(d1).hexdigest(), "bytes": len(d1)}}}).encode()
        remote[str(self.d / "capture/manifest.json")] = b'{"complete":true}'
        return current, remote, d1

    def test_partial_config_files_are_never_selected_as_a_complete_copy(self):
        for stamp in (self.S0, self.S1):
            name = f"plx-{stamp}.dump"
            (self.daily / name).write_bytes(b"dump")
            manifest = {"files": {name: {"sha256": hashlib.sha256(b"dump").hexdigest(), "bytes": 4}}}
            path = self.daily / f"manifest-{stamp}.json"
            path.write_text(json.dumps(manifest))
        for config in ({"restore_files_missing": ["required.conf"]}, {"restore_files_missing": None}, "bad"):
            with self.subTest(config=config):
                path.write_text(json.dumps(dict(manifest, config=config)))
                self.assertEqual(r.oc._healthy_set(self.daily)[0], self.S0)
        (self.daily / f"manifest-{self.S0}.json").unlink()
        self.assertEqual(r.oc._healthy_set(self.daily), (None, [], ["pg_set_missing"]))

    def test_incomplete_or_malformed_artifacts_fall_back_without_reading_payloads(self):
        def make(stamp):
            parts = {}
            names = (f"plx-{stamp}.dump", f"state-{stamp}.tar.gz", f"config-{stamp}.tar.gz")
            for name in names:
                (self.daily / name).write_bytes(b"ok")
                parts[name] = {"sha256": hashlib.sha256(b"ok").hexdigest(), "bytes": 2}
            body = {"format": "plx-backup/v2", "stamp": stamp, "files": parts}
            target = self.daily / f"manifest-{stamp}.json"
            target.write_text(json.dumps(body))
            return target, body

        make(self.S0)
        target, body = make(self.S1)
        self.assertEqual(r.oc._healthy_set(self.daily)[0], self.S1)
        state = self.daily / f"state-{self.S1}.tar.gz"
        state.write_bytes(b"x")
        self.assertEqual(r.oc._healthy_set(self.daily)[0], self.S0)
        state.unlink()
        self.assertEqual(r.oc._healthy_set(self.daily)[0], self.S0)
        state.symlink_to(self.daily / f"state-{self.S0}.tar.gz")
        self.assertEqual(r.oc._healthy_set(self.daily)[0], self.S0)
        state.unlink()
        target, body = make(self.S1)
        for files in ([1], {}, {state.name: 1}, {k: v for k, v in body["files"].items() if k != state.name}):
            target.write_text(json.dumps(dict(body, files=files)))
            self.assertEqual(r.oc._healthy_set(self.daily)[0], self.S0)

    def test_held_v1_set_needs_both_historical_members_without_config(self):
        current, remote, _ = self.sets(b"dump of S0")
        path = str(self.daily / f"manifest-{self.S0}.json")
        body = {"stamp": self.S0, "format": "plx-backup/v1", "files": {}}
        for name in (f"plx-{self.S0}.dump", f"state-{self.S0}.tar.gz"):
            data = name.encode()
            body["files"][name] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            remote[str(self.daily / name)] = data
        remote[path] = json.dumps(body).encode()
        code, out, _ = self.run_test("S0", remote, current)
        self.assertEqual((code, out["checked"]), (0, 3), out)
        del body["files"][f"state-{self.S0}.tar.gz"]
        remote[path] = json.dumps(body).encode()
        code, out, _ = self.run_test("S0", remote, current)
        self.assertEqual((code, out["checked"]), (1, 0))
        self.assertIn("held_pg_digests_missing", out["problems"])

    def test_malformed_held_digests_never_verify_a_partial_set(self):
        current, remote, _ = self.sets(b"dump of S0")
        path = str(self.daily / f"manifest-{self.S0}.json")
        body = json.loads(remote[path])
        for files in ([1], {**body["files"], "state.tar.gz": {"bytes": 1}},
                      {**body["files"], "state.tar.gz": None}):
            remote[path] = json.dumps(dict(body, files=files)).encode()
            code, out, _ = self.run_test("S0", remote, current)
            self.assertEqual((code, out["checked"]), (1, 0))
            self.assertIn("held_pg_digests_missing", out["problems"])

    def test_encrypted_archive_selected_once_with_its_digest_or_legacy_fallback(self):
        name = f"secrets-{self.S1}.tar.gpg"
        (self.daily / name).write_bytes(b"archive")
        manifest = self.daily / f"manifest-{self.S1}.json"
        files = {"state.tar.gz": {"sha256": hashlib.sha256(b"").hexdigest(), "bytes": 0}}
        (self.daily / "state.tar.gz").touch()
        for digest in (None, hashlib.sha256(b"archive").hexdigest()):
            if digest:
                files[name] = {"sha256": digest, "bytes": 7}
            manifest.write_text(json.dumps({"files": files, "config": {"restore_files_missing": []}}))
            _, items, _ = r.oc._healthy_set(self.daily)
            self.assertEqual([it["sha256"] for it in items if it["rel"] == f"daily/{name}"], [digest])

    def test_partial_held_set_fails_even_when_every_digest_would_match(self):
        current, remote, _ = self.sets(b"dump of S0")
        path = str(self.daily / f"manifest-{self.S0}.json")
        body = json.loads(remote[path])
        for problem in ({"config": {"restore_files_missing": ["required.conf"]}},
                        {"state_problems": ["missing"]}, {"pg_problem": "no_dump"}):
            with self.subTest(problem=problem):
                remote[path] = json.dumps({**body, **problem}).encode()
                code, out, _ = self.run_test("S0", remote, current)
                self.assertEqual((code, out["checked"]), (1, 0))
                self.assertIn("held_pg_set_partial", out["problems"])
                self.assertNotIn("required.conf", json.dumps(out))

    def test_repeat_stamp_uses_exact_newest_snapshot_across_timezones(self):
        repo = mock.Mock()
        old = dict(id="a" * 64, short_id="a" * 8, time="2026-11-01T01:50:00-04:00",
                   hostname="plx-box", tags=["complete", f"pg-{self.S0}"])
        latest = dict(old, id="a" * 8 + "b" * 56, time="2026-11-01T01:10:00-05:00")

        def result(rows):
            repo.restic.return_value = CompletedProcess([], 0, json.dumps(rows).encode(), b"")
            return r._newest_complete(repo)
        self.assertEqual(result([old, latest]), (self.S0, latest["id"]))
        for change in ({"id": latest["short_id"]}, {"id": None}, {"hostname": "elsewhere"},
                       {"tags": latest["tags"] + ["pending"]}, {"tags": ["complete", "pg-invalid"]},
                       {"tags": latest["tags"] + ["incomplete"]}, {"tags": None},
                       {"tags": latest["tags"] + [f"pg-{self.S1}"]}, {"time": old["time"]},
                       {"time": "2026-11-01T06:10:00"}, {"time": None}):
            with self.subTest(change=change):
                self.assertEqual(result([old, dict(latest, **change)]), (None, None))

    def test_only_a_successful_sample_records_exact_private_restore_proof(self):
        current, remote, _ = self.sets(b"dump of S0")
        status = self.d / "state/restore-status.json"
        code, out, _ = self.run_test("S0", remote, current)
        self.assertEqual(code, 0)
        self.assertNotIn("snapshot_id", out)
        self.assertEqual(json.loads(status.read_text())["snapshot_id"], "a" * 64)
        reads = [args[1] for args in FakeRepo.last.calls if args[0] == "restore"]
        self.assertEqual(reads, ["a" * 64, "a" * 64])
        remote[str(self.daily / "plx-S0.dump")] = b"damaged"
        self.assertEqual(self.run_test("S0", remote, current)[0], 1)
        self.assertNotIn("snapshot_id", json.loads(status.read_text()))

    def test_held_nested_archive_always_checked_in_addition_to_random_sample(self):
        current, remote, _ = self.sets(b"dump of S0")
        manifest = str(self.daily / f"manifest-{self.S0}.json")
        body = json.loads(remote[manifest])
        name = f"secrets-{self.S0}.tar.gpg"
        artifact = str(self.daily / name)
        body["files"][name] = {"bytes": 6, "sha256": hashlib.sha256(b"sealed").hexdigest()}
        remote[manifest] = json.dumps(body).encode()
        with mock.patch.dict(os.environ, {"PLX_OFFBOX_RESTIC_SAMPLE": "1"}):
            remote[artifact] = b"sealed"
            code, out, _ = self.run_test("S0", remote, current)
            self.assertEqual((code, out["checked"]), (0, 3))
            for data in (b"broken", None):
                if data is None:
                    del remote[artifact]
                else:
                    remote[artifact] = data
                self.assertEqual(self.run_test("S0", remote, current)[0], 1)

    def test_historical_capture_layout_and_all_declared_sample_lengths(self):
        current, remote, _ = self.sets(b"dump of S0")
        cap = str(self.d / "capture/manifest.json")
        pg = str(self.daily / f"manifest-{self.S0}.json")
        pg_body = json.loads(remote[pg])
        secret = f"secrets-{self.S0}.tar.gpg"
        pg_body["files"][secret] = {"sha256": hashlib.sha256(b"secret").hexdigest(), "bytes": 6}
        remote[str(self.daily / secret)] = b"secret"
        pieces = {}
        for name in ("db/old.sqlite.zst", "blobs/old-00.tar.zst", "files.tar.zst"):
            pieces[name] = {"bytes": 5, "sha256": hashlib.sha256(b"piece").hexdigest()}
            remote[str(self.d / "capture" / name)] = b"piece"
        capture = {"format": "plx-capture-backup/v1", "pieces": pieces, "complete": True}

        def run():
            remote[cap] = json.dumps(capture).encode()
            remote[pg] = json.dumps(pg_body).encode()
            with mock.patch.dict(os.environ, {"PLX_OFFBOX_RESTIC_SAMPLE": "6"}):
                return self.run_test("S0", remote, current)
        code, out, _ = run()
        self.assertEqual((code, out["checked"]), (0, 6))
        self.assertEqual(out["checked_bytes"], len(remote[cap]) + len(b"dump of S0") + 6 + 15)
        for part in [*pieces.values(), *pg_body["files"].values()]:
            with mock.patch.dict(part, bytes=part["bytes"] + 1):
                code, out, _ = run()
                self.assertEqual((code, out["status"]), (1, "failed"))
                self.assertTrue(any(p.startswith("restored_digest_mismatch:") for p in out["problems"]))

    def test_capture_claims_fail_closed_before_restore_and_clear_stale_proof(self):
        current, remote, _ = self.sets(b"dump of S0")
        cap = str(self.d / "capture/manifest.json")
        # Unversioned historical receipt without a piece map.
        self.assertEqual(self.run_test("S0", remote, current)[0], 0)
        status = self.d / "state/restore-status.json"
        self.assertIn("snapshot_id", json.loads(status.read_text()))
        piece = {"bytes": 5, "sha256": hashlib.sha256(b"piece").hexdigest()}
        bodies = [None, [], {"complete": True, "pieces": None}, {"complete": True, "pieces": [1]},
                  {"complete": True, "format": "plx-capture-backup/v1", "pieces": {}},
                  {"complete": True, "format": "unknown"}, {"complete": True, "skipped": {"a": 1}}]
        for claim in (None, {}, {"bytes": 5}, {"sha256": piece["sha256"]},
                      dict(piece, bytes=True), dict(piece, bytes=-1), dict(piece, bytes="5"),
                      dict(piece, sha256="invalid")):
            bodies.append({"complete": True, "pieces": {"files.tar.zst": claim}})
        for name in ("db", "db/*.zst", "db/?.zst", "db/[abc].zst", "db/../files.tar.zst",
                     "/files.tar.zst", "manifest.json", "db//a.zst", "db/a\nz.zst"):
            bodies.append({"complete": True, "pieces": {name: piece}})
        for body in bodies:
            with self.subTest(body=body):
                remote[cap] = json.dumps(body).encode()
                code, out, _ = self.run_test("S0", remote, current)
                self.assertEqual((code, out["checked"]), (1, 0))
                self.assertNotIn("snapshot_id", json.loads(status.read_text()))
                self.assertEqual(sum(c[0] == "restore" for c in FakeRepo.last.calls), 1)

    def test_legacy_pg_patterns_and_aliases_cannot_expand_the_sample(self):
        current, remote, _ = self.sets(b"dump of S0")
        path = str(self.daily / f"manifest-{self.S0}.json")
        body = json.loads(remote[path])
        for name in ("*", "state?.tar.gz", "[abc]", Path(path).name):
            remote[path] = json.dumps({"files": {name: body["files"]["plx-S0.dump"]}}).encode()
            code, out, _ = self.run_test("S0", remote, current)
            self.assertEqual((code, out["problems"]), (1, ["held_manifest_path_invalid"]))
            self.assertEqual(sum(c[0] == "restore" for c in FakeRepo.last.calls), 1)

    def test_sample_refuses_linked_files_or_parents_and_read_failure(self):
        outside = self.d / "outside"
        outside.write_bytes(b"piece")
        root = self.d / "empty"
        root.mkdir()
        (root / "link").symlink_to(outside)
        (root / "dir").symlink_to(self.d, target_is_directory=True)
        for name in ("/link", "/dir/outside", "/dir", "/missing"):
            self.assertIsNone(r._restored_file(root, name))
        current, remote, _ = self.sets(b"dump of S0")
        with mock.patch.object(r.oc, "_sha256", side_effect=OSError("read failed")):
            code, out, _ = self.run_test("S0", remote, current)
        self.assertEqual((code, out["checked"]), (1, 0))
        self.assertIn("restored_file_unreadable", out["problems"])

    def test_sample_disk_guard_counts_blocks_and_fails_before_the_bulk_restore(self):
        from operating.disk_floor import DISK_FLOOR_GB
        current, remote, _ = self.sets(b"dump of S0")
        with mock.patch.object(r.os.path, "ismount", return_value=False), \
                mock.patch.object(r.os, "statvfs", return_value=mock.Mock(f_frsize=4096)), \
                mock.patch.dict(os.environ, {"PLX_DISK_FLOOR_GB_ROOT": ""}):
            # The dump and capture manifest each occupy one block.
            self.space.return_value.free = int(DISK_FLOOR_GB["/"] * 1024**3) + 8192
            self.assertEqual(self.run_test("S0", remote, current)[0], 0)
            self.space.return_value.free -= 1
            code, out, _ = self.run_test("S0", remote, current)
            self.assertEqual((code, out["checked"]), (1, 0))
            self.assertIn("restore_sample_space_unavailable", out["problems"])
            self.assertEqual(sum(c[0] == "restore" for c in FakeRepo.last.calls), 1)
            self.assertNotIn("snapshot_id", json.loads((self.d / "state/restore-status.json").read_text()))
            for value in ("nan", "-1", "bad", "12"):
                with mock.patch.dict(os.environ, {"PLX_DISK_FLOOR_GB_ROOT": value}):
                    self.assertFalse(r._sample_fits(self.d, [1]))
            self.space.side_effect = OSError("unreadable")
            self.assertFalse(r._sample_fits(self.d, [1]))

    def test_a_copy_one_set_behind_restores_and_waits_for_the_next_copy(self):
        current, remote, _ = self.sets(b"dump of S0")
        code, out, line = self.run_test("S0", remote, current)
        self.assertEqual((code, out["status"], out["behind"], out["holds"], out["newest"]),
                         (0, "green", True, self.S0, self.S1))
        self.assertEqual(out["checked"], 2)
        self.assertEqual(out["checked_bytes"], sum(map(len, (b"dump of S0", b'{"complete":true}'))))
        self.assertIn(f"the newest set {self.S1} is waiting for the next copy", line)

    def test_a_damaged_file_in_the_held_set_still_fails(self):
        current, remote, _ = self.sets(b"bit rot")
        code, out, line = self.run_test("S0", remote, current)
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertTrue(any(p.startswith("restored_digest_mismatch:") for p in out["problems"]))
        self.assertIn("restore test FAILED", line)

    def test_a_copy_of_the_newest_set_is_checked_against_the_current_digests(self):
        current, remote, d1 = self.sets(b"dump of S0")
        remote[str(self.daily / "plx-S1.dump")] = d1
        code, out, _ = self.run_test("S1", remote, current)
        self.assertEqual((code, out["status"], out["behind"]), (0, "green", False))


    def test_missing_manifest_never_launches_unfiltered_restore(self):
        current, remote, _ = self.sets(b"dump of S0")
        for key in (self.daily / f"manifest-{self.S0}.json", self.d / "capture/manifest.json"):
            with self.subTest(key=key):
                code, out, _ = self.run_test("S0", {p: v for p, v in remote.items() if p != str(key)}, current)
                self.assertEqual((code, out["checked"]), (1, 0))
                calls = [args for args in FakeRepo.last.calls if args[0] == "restore"]
                self.assertEqual(len(calls), 1)
                self.assertIn("--include", calls[0])

    def test_no_complete_snapshot_never_restores_latest(self):
        current, remote, _ = self.sets(b"dump of S0")
        with mock.patch.object(r, "_newest_complete", return_value=(None, None)):
            code, out, _ = self.run_test("S0", remote, current)
        self.assertEqual((code, out["checked"]), (1, 0))
        self.assertFalse(any(args[0] == "restore" for args in FakeRepo.last.calls))

    def test_same_pg_stamp_uses_held_capture_and_checks_local_pg_digest(self):
        current, remote, d1 = self.sets(b"dump of S0")
        remote[str(self.daily / "plx-S1.dump")] = d1
        capture = self.d / "capture"
        capture.mkdir()
        (capture / "manifest.json").write_text('{"complete":true,"new":true}')
        self.assertEqual(self.run_test("S1", remote, current)[0], 0)
        current[0]["sha256"] = hashlib.sha256(b"other").hexdigest()
        code, out, _ = self.run_test("S1", remote, current)
        self.assertEqual(code, 1)
        self.assertIn("held_pg_manifest_mismatch", out["problems"])


class OffboxVerdictStates(unittest.TestCase):
    """backup_offbox's STATE follows the off-box restore test: a failed test, no test, a result
    older than its bound, or a copy left behind past its bound breach; never only words."""

    def verdict(self, restore, copy_age_h=2.0):
        from datetime import datetime, timedelta, timezone
        from operating import ops_alarms_backup as ab
        now = datetime.now(timezone.utc)
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(d))
        # the copy's own last run: green, its set made ~20 h before it finished
        (d / "status.json").write_text(json.dumps({"status": "green", "host": "sb4ec",
            "pg_set": self.stamp(now, copy_age_h + 20),
            "finished_at": (now - timedelta(hours=copy_age_h)).isoformat()}))
        if restore is not None:
            (d / "restore-status.json").write_text(json.dumps(restore(now, timedelta)))
        return ab.offbox_check(now, 30.0, {ab.OFFBOX_STATE_ENV: str(d)})[0]

    @staticmethod
    def stamp(now, hours):
        from datetime import timedelta
        return (now - timedelta(hours=hours)).strftime("%Y%m%dT%H%M%SZ")

    def test_a_failed_restore_test_breaches_with_a_fresh_green_copy(self):
        chk = self.verdict(lambda now, td: {"status": "failed", "finished_at": now.isoformat(),
                                            "problems": ["restored_digest_mismatch:/x/plx.dump"]})
        self.assertEqual(chk["state"], "breach")
        self.assertIn("restore test FAILED", chk["detail"])

    def test_no_restore_test_recorded_breaches(self):
        self.assertEqual(self.verdict(None)["state"], "breach")

    def test_a_stale_green_but_behind_result_breaches(self):
        chk = self.verdict(lambda now, td: {"status": "green", "behind": True,
                                            "holds": self.stamp(now, 240 + 33),
                                            "newest": self.stamp(now, 240 + 9),
                                            "finished_at": (now - td(days=10)).isoformat()})
        self.assertEqual(chk["state"], "breach")
        self.assertIn("no off-box restore test for 240.0 h", chk["detail"])

    def test_a_22_hour_old_behind_result_is_still_waiting_not_a_breach(self):
        # the 12:30 PM test ran while the 6:53 AM copy was still running: the copy held the
        # previous night's set (33 h old then) and the newest set was 9 h old; 22 h later the
        # newest set is 31 h old, which says nothing new about the copy (review 12-11)
        chk = self.verdict(lambda now, td: {"status": "green", "behind": True,
                                            "holds": self.stamp(now, 22 + 33),
                                            "newest": self.stamp(now, 22 + 9),
                                            "finished_at": (now - td(hours=22)).isoformat()})
        self.assertEqual(chk["state"], "ok")
        self.assertIn("is waiting for the next copy", chk["detail"])

    def test_a_copy_that_stopped_carrying_sets_breaches(self):
        # tested just now, the copy still holds a set three nights old
        chk = self.verdict(lambda now, td: {"status": "green", "behind": True,
                                            "holds": self.stamp(now, 81),
                                            "newest": self.stamp(now, 9),
                                            "finished_at": now.isoformat()})
        self.assertEqual(chk["state"], "breach")
        self.assertIn("81.0 h old when tested (bound 48 h)", chk["detail"])

    def test_one_set_behind_inside_its_bound_is_waiting_not_a_breach(self):
        chk = self.verdict(lambda now, td: {"status": "green", "behind": True,
                                            "holds": self.stamp(now, 33),
                                            "newest": self.stamp(now, 9),
                                            "finished_at": now.isoformat()})
        self.assertEqual(chk["state"], "ok")
        self.assertIn("is waiting for the next copy", chk["detail"])

    def test_the_restore_unit_is_stated_by_backup_offbox_not_a_bare_unit_line(self):
        from operating import ops_alarms
        self.assertIn("plx-offbox-restore-test.service", ops_alarms.BACKUP_CHECKED_UNITS)

    def test_a_stopped_restore_test_records_a_failure(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(d))
        pw = d / "pass"
        pw.write_text("x" * 44 + "\n")
        os.chmod(pw, 0o600)
        with mock.patch.dict(os.environ, {"PLX_OFFBOX_RESTIC_PASS": str(pw),
                                          "PLX_OFFBOX_STATE": str(d / "state")}), \
                mock.patch.object(r, "restore_test", side_effect=SystemExit(143)), \
                self.assertRaises(SystemExit):
            r.main(["restore-test"])
        got = json.loads((d / "state" / "restore-status.json").read_text())
        self.assertEqual((got["status"], got["error"]), ("failed", "stopped (exit 143)"))


class CopyCarriesOneSetToCompletion(unittest.TestCase):
    """12-13: no complete set reached the Spark for 3 days. Every run stopped at a 20 h cap
    short of its set (SIGTERM, which restic 0.16 dies on holding its lock), the next run
    started over on a newer set, and the restore test, queued behind the copy, started
    seconds after it into the stale lock. A run now carries its set until done, stops only
    on a stall (or a 4-day backstop) by SIGINT, and the restore test runs beside it."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.d)
        pw = self.d / "pass"
        pw.write_text("x" * 44 + "\n")
        os.chmod(pw, 0o600)
        p = mock.patch.dict(os.environ, {"PLX_OFFBOX_RESTIC_PASS": str(pw),
                                         "PLX_OFFBOX_STATE": str(self.d / "state"),
                                         "PLX_CAPTURE_BACKUP_DIR": str(self.d / "capture")})
        p.start()
        self.addCleanup(p.stop)

    def real_repo(self, binary: str, url: str):
        repo = REAL_REPO.__new__(REAL_REPO)
        repo.cfg, repo.host, repo.url, repo.sftp = r.Settings(), "h", url, "ssh"
        repo.cfg.restic = binary
        return repo

    def test_no_cap_short_of_a_day_and_a_stall_or_bad_setting_is_explicit(self):
        cfg = r.Settings()
        self.assertGreaterEqual(cfg.max_seconds, 3 * 86400)   # a ~30 GB day is ~18.5 h
        self.assertEqual(cfg.stall_seconds, 2 * 3600)
        for bad in ("nan", "inf", "soon"):
            with mock.patch.dict(os.environ, {"PLX_OFFBOX_STALL_SECONDS": bad}), \
                    self.assertRaises(r.Fail):
                r.Settings()
        unit = (ROOT / "deploy/backup/plx-offbox-restic.service").read_text()
        from operating.ops_alarms import span_hours
        timeout = [l.split("=", 1)[1] for l in unit.splitlines() if l.startswith("TimeoutStartSec=")]
        self.assertGreater(span_hours(timeout[0]) * 3600, cfg.max_seconds)
        self.assertIn("KillMode=mixed", unit.splitlines())   # SIGTERM to python, SIGINT to restic
        test_unit = (ROOT / "deploy/backup/plx-offbox-restore-test.service").read_text()
        after = [l for l in test_unit.splitlines() if l.startswith("After=")]
        self.assertTrue(after and all("plx-offbox-restic" not in l for l in after), after)

    @unittest.skipUnless(__import__("shutil").which("restic"), "restic not installed")
    def test_a_stopped_real_restic_leaves_no_repository_lock(self):
        repo_dir, src = self.d / "repo", self.d / "src"
        src.mkdir()
        (src / "a").write_bytes(os.urandom(40_000_000))
        env = dict(os.environ, RESTIC_PASSWORD_FILE=os.environ["PLX_OFFBOX_RESTIC_PASS"])
        __import__("subprocess").run(["restic", "init", "-q", "-r", str(repo_dir)], env=env,
                                     check=True, capture_output=True)
        repo = self.real_repo("restic", str(repo_dir))
        code, summary, _, stopped, _ = repo.backup(
            ["backup", "--json", "--limit-upload", "200", str(src)], timeout=4, log=lambda m: None)
        self.assertEqual((stopped, summary.get("snapshot_id")), ("time_limit", None))
        self.assertEqual(code, 130)                       # restic's own interrupt exit
        self.assertEqual(list((repo_dir / "locks").iterdir()), [])

    def test_a_hung_transfer_is_stopped_as_stalled_and_fails_the_run(self):
        fake = self.d / "restic"
        sig = self.d / "signal"
        fake.write_text(f"#!/bin/sh\ntrap 'echo INT > {sig}; exit 130' INT\n"
                        f"trap 'echo TERM > {sig}; exit 143' TERM\n"
                        "echo '{\"message_type\":\"status\",\"bytes_done\":5,\"total_bytes\":9}'\n"
                        "while :; do sleep 0.05; done\n")
        fake.chmod(0o755)
        repo = self.real_repo(str(fake), "sftp:h:x")
        code, summary, _, stopped, counts = repo.backup(
            ["backup", "--json"], timeout=60, stall=0.5, log=lambda m: None)
        self.assertEqual((stopped, code, sig.read_text().strip()), ("stalled", 130, "INT"))
        self.assertEqual(counts, {"bytes_done": 5, "total_bytes": 9})

        class Stalled(FakeRepo):
            def backup(self, args, timeout, log=print, *, cwd=None, stall=None, on_progress=None):
                self.calls.append(tuple(args))
                return 130, {}, "", "stalled", {"bytes_done": 5, "total_bytes": 9}
        good = self.d / "capture" / "good.zst"
        good.parent.mkdir()
        good.write_bytes(b"good")
        items = [{"rel": "capture/good", "path": str(good), "sha256": hashlib.sha256(b"good").hexdigest()}]
        with mock.patch.object(r, "Repo", Stalled), mock.patch.object(r, "escrow", lambda c, p: []), \
                mock.patch.object(r, "_sources", lambda cfg: ("S1", {}, items, [])):
            code, out = r.copy(r.Settings())
        self.assertEqual((code, out["status"], out["stopped"]), (1, "failed", "stalled"))
        self.assertTrue(out["problems"][0].startswith("stalled:no_input_progress_for_2h"), out)
        self.assertFalse((self.d / "state" / "held.json").exists())

    def test_publish_records_the_held_set_and_prune_waits_for_a_restore_test(self):
        good = self.d / "capture" / "good.zst"
        good.parent.mkdir()
        good.write_bytes(b"good")
        items = [{"rel": "capture/good", "path": str(good), "sha256": hashlib.sha256(b"good").hexdigest()}]
        state = self.d / "state"
        seen = {}

        class Locked(FakeRepo):
            def backup(self, args, timeout, log=print, *, cwd=None, stall=None, on_progress=None):
                seen["stall"] = stall
                on_progress({"bytes_done": 2, "total_bytes": 4})
                seen["progress"] = json.loads((state / "progress.json").read_text())
                return super().backup(args, timeout, log, cwd=cwd)

            def size(self):
                if (state / "progress.json").exists():
                    seen.setdefault("phases", []).append(
                        json.loads((state / "progress.json").read_text())["status"])
                return super().size()

            def restic(self, *args, **kw):
                if args[0] in ("tag", "forget", "unlock"):
                    import fcntl
                    fd = os.open(state / "maintenance.lock", os.O_RDWR)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        seen[args[0]] = "unguarded"
                    except BlockingIOError:
                        seen[args[0]] = "guarded"
                    finally:
                        os.close(fd)
                return super().restic(*args, **kw)
        with mock.patch.object(r, "Repo", Locked), mock.patch.object(r, "escrow", lambda c, p: []), \
                mock.patch.object(r, "_sources", lambda cfg: ("20261213T084247Z", {"completed_at": "c"}, items, [])):
            code, out = r.copy(r.Settings())
        self.assertEqual((code, out["status"]), (0, "green"))
        self.assertEqual({k: seen[k] for k in ("tag", "unlock", "forget")},
                         {"tag": "guarded", "unlock": "guarded", "forget": "guarded"})
        self.assertEqual(seen["stall"], 2 * 3600)
        self.assertEqual((seen["progress"]["status"], seen["progress"]["pg_set"],
                          seen["progress"]["bytes_processed"], seen["progress"]["source_bytes"]),
                         ("running", "20261213T084247Z", 2, 4))
        self.assertEqual(seen["phases"][-1], "finishing")   # published, then the size read
        held = json.loads((state / "held.json").read_text())
        self.assertEqual((held["pg_set"], held["snapshot"]), ("20261213T084247Z", "b" * 64))

    def test_restore_test_never_runs_beside_a_copy_and_clears_only_stale_locks(self):
        """12-16: a restore test beside an 8 h+ copy was stopped at its 3 h limit (exit 143).
        While a copy runs the test leaves the last result standing (its age is the alarm's)
        and ends; the copy's unit starts it when the copy ends well."""
        import fcntl
        state = self.d / "state"
        state.mkdir()
        (state / "restore-status.json").write_text('{"status": "green", "finished_at": "x"}')
        copy_lock = os.open(state / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(copy_lock, fcntl.LOCK_EX)          # a copy is running
        ran = []
        with mock.patch.object(r, "restore_test", lambda cfg: (ran.append(1), (0, {"status": "green"}))[1]):
            self.assertEqual(r.main(["restore-test"]), 0)
            self.assertEqual(r.main(["copy"]), 1)        # a second copy still refuses
            self.assertEqual(ran, [])
            self.assertEqual(json.loads((state / "restore-status.json").read_text())["finished_at"], "x")
            os.close(copy_lock)                          # the copy ended
            self.assertEqual(r.main(["restore-test"]), 0)
        self.assertEqual(len(ran), 1)
        unit = (ROOT / "deploy/backup/plx-offbox-restic.service").read_text()
        self.assertIn("OnSuccess=plx-offbox-restore-test.service", unit)

        calls = []

        class Repo(FakeRepo):
            def restic(self, *args, **kw):
                calls.append(args)
                if args[0] == "snapshots":
                    return CompletedProcess(args, 0, b"[]", b"")
                return CompletedProcess(args, 0, b"", b"")
        with mock.patch.object(r, "Repo", Repo), mock.patch.object(r, "escrow", lambda c, p: []), \
                mock.patch.object(r.oc, "_healthy_set", lambda d: ("S1", [], [])):
            r.restore_test(r.Settings())
        names = [c[0] for c in calls]
        self.assertEqual(calls[0], ("unlock",))           # never --remove-all: live locks stay
        self.assertEqual(calls[1][:2], ("--no-lock", "check"))


class OffboxLineSaysWhatIsBehind(unittest.TestCase):
    """The alarm line names the set the Spark holds and since when, the newest local set, the
    copy running now and how far it is; the 12-13 state reproduced."""

    def setUp(self):
        from datetime import datetime, timezone
        self.now = datetime(2026, 12, 13, 20, 45, tzinfo=timezone.utc)
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.d)
        self.state, self.root = self.d / "state", self.d / "backups"
        self.state.mkdir()
        (self.root / "daily").mkdir(parents=True)
        (self.root / "daily" / "manifest-20261213T084247Z.json").write_text("{}")
        (self.state / "status.json").write_text(json.dumps({
            "status": "seeding", "pg_set": "20261212T081735Z", "bytes_processed": 51848751800,
            "source_bytes": 88870508932, "finished_at": "2026-12-13T08:08:25+00:00"}))
        (self.state / "restore-status.json").write_text(json.dumps({
            "status": "failed", "behind": True, "holds": "20261209T081724Z",
            "newest": "20261212T081735Z", "finished_at": "2026-12-13T08:08:57+00:00",
            "problems": ["restic_check_failed:unable to create lock in backend: repository is "
                         "already locked by PID 3980242"]}))

    def line(self, progress_updated_h: float):
        from datetime import timedelta
        from operating import ops_alarms_backup as ab
        (self.state / "progress.json").write_text(json.dumps({
            "status": "running", "pg_set": "20261213T084247Z", "started_at": "2026-12-13T11:52:00+00:00",
            "source_bytes": 88_870_000_000, "bytes_processed": 44_435_000_000,
            "updated_at": (self.now - timedelta(hours=progress_updated_h)).isoformat()}))
        return ab.offbox_check(self.now, 26.0, {ab.OFFBOX_STATE_ENV: str(self.state)}, self.root)[0]

    def test_the_12_13_state_names_the_held_set_its_age_and_the_running_copy(self):
        chk = self.line(0.1)
        self.assertEqual(chk["state"], "breach")
        self.assertEqual(chk["value"], 108.5)
        detail = chk["detail"]
        for part in ("BEHIND: the newest complete set off-box is 20261209T081724Z (made "
                     "12-09 3:17 AM ET, 108.5 h old, bound 48 h)",
                     "newest local set 20261213T084247Z (made 12-13 3:42 AM ET) is not off-box yet",
                     "copying set 20261213T084247Z since 12-13 6:52 AM ET: 44.4 GB of 88.9 GB read (50%)",
                     "restore test FAILED: restic_check_failed"):
            self.assertIn(part, detail)
        self.assertNotIn("stopped reporting", detail)

    def test_a_copy_that_stopped_reporting_is_said_and_a_fresh_held_set_alone_is_ok(self):
        self.assertIn("the copy stopped reporting progress 1.0 h ago", self.line(1.0)["detail"])
        # uploaded and publishing (may wait for a restore test): not stopped until 3.5 h
        progress = json.loads((self.state / "progress.json").read_text())
        (self.state / "progress.json").write_text(json.dumps(progress | {"status": "finishing"}))
        from operating import ops_alarms_backup as ab
        detail = ab.offbox_check(self.now, 26.0, {ab.OFFBOX_STATE_ENV: str(self.state)}, self.root)[0]["detail"]
        self.assertIn("uploaded, publishing", detail)
        self.assertNotIn("stopped reporting", detail)
        (self.state / "held.json").write_text(json.dumps({
            "pg_set": "20261213T084247Z", "completed_at": "2026-12-14T06:00:00+00:00"}))
        (self.state / "restore-status.json").write_text(json.dumps({
            "status": "green", "behind": False, "holds": "20261213T084247Z",
            "newest": "20261213T084247Z", "finished_at": self.now.isoformat()}))
        (self.state / "progress.json").unlink()
        (self.state / "status.json").write_text(json.dumps({
            "status": "green", "pg_set": "20261213T084247Z", "finished_at": self.now.isoformat()}))
        from operating import ops_alarms_backup as ab
        chk = ab.offbox_check(self.now, 26.0, {ab.OFFBOX_STATE_ENV: str(self.state)}, self.root)[0]
        self.assertEqual(chk["state"], "ok", chk)
        self.assertIn("off-box holds set 20261213T084247Z (12.0 h old)", chk["detail"])


class S3Target(unittest.TestCase):
    """PLX_OFFBOX_RESTIC_REPO: the off-box copy to an S3 bucket in the box's own region (no
    transfer charge) instead of a Spark ($0.09/GB). Unset keeps the Spark; anything not provably
    in the box's region is refused, never sent."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, ignore_errors=True))
        p = mock.patch.dict(os.environ, {"PLX_OFFBOX_STATE": str(self.d / "state"),
                                         "PLX_OFFBOX_RESTIC_REPO": "", "PLX_OFFBOX_SAME_REGION": ""})
        p.start()
        self.addCleanup(p.stop)

    def settings(self, url: str, region: str) -> "r.Settings":
        with mock.patch.dict(os.environ, {"PLX_OFFBOX_RESTIC_REPO": url,
                                          "PLX_OFFBOX_SAME_REGION": region}):
            return r.Settings()

    def test_unset_keeps_the_spark_and_only_a_same_region_bucket_is_taken(self):
        cfg = self.settings("", "")
        self.assertEqual(cfg.target, cfg.hosts[0])
        self.assertTrue(REAL_REPO(cfg, cfg.target).url.startswith("sftp:"))
        url = "s3:s3.us-east-1.amazonaws.com/plx-offbox-backup/restic"
        cfg = self.settings(url, "us-east-1")
        self.assertEqual(cfg.target, url)
        refused = {
            "s3:s3.us-west-2.amazonaws.com/plx-offbox-backup/restic": "us-east-1",  # other region
            "s3:s3.amazonaws.com/plx-offbox-backup": "us-east-1",                   # region unstated in URL
            "s3:minio.example.com/plx": "us-east-1",                                # not AWS S3
            "b2:bucket:path": "us-east-1",
            "sftp:sb4ec:plx-restic": "us-east-1",
            url: "",                                                                # box region unstated
        }
        for bad, region in refused.items():
            with self.assertRaises(r.Fail, msg=bad):
                self.settings(bad, region)

    def test_the_s3_repository_gets_its_region_and_never_an_sftp_command_or_password_probe(self):
        url = "s3:s3.us-east-1.amazonaws.com/plx-offbox-backup/restic"
        cfg = self.settings(url, "us-east-1")
        log = self.d / "argv"
        fake = self.d / "restic"
        fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {log}\n'
                        'echo \'{"total_size": 1234, "total_file_count": 2}\'\n')
        fake.chmod(0o755)
        cfg.restic = str(fake)
        repo = REAL_REPO(cfg, cfg.target)
        with mock.patch.object(REAL_REPO, "ssh", side_effect=AssertionError("no shell on S3")):
            repo.refuse_password_here()
            self.assertEqual(repo.size(), 1234)
        argv = log.read_text().splitlines()
        self.assertEqual(argv[:4], ["-r", url, "-o", "s3.region=us-east-1"])
        self.assertFalse(any("sftp" in a for a in argv))
        with self.assertRaises(r.Fail):   # a state file naming an S3 repository not set now
            REAL_REPO(cfg, "s3:s3.us-east-1.amazonaws.com/other-bucket")
