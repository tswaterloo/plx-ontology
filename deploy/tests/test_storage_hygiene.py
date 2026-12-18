"""Tests for ``deploy.ops.storage_hygiene``, transparent ``.jsonl.zst`` usage readers,
release retention cap, and systemd unit registration.

Evidence label: ``isolated-fixture`` (temporary directories and synthetic files only).
"""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from deploy.ops import storage_hygiene as sh
from operating import ops_alarms_spend, usage_report
from operating.declared_schema.source_mirror import _DDL

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 3, 9, 15, tzinfo=timezone.utc)
TODAY = NOW.date()


def _usage_line(ts: str, cost: float = 0.25, source: str = "plx-api") -> str:
    return json.dumps({
        "ts": ts,
        "rx": ts,
        "kind": "event",
        "name": "api_request",
        "res": {"plx.source": source, "plx.host": "box", "plx.caller": "test"},
        "attrs": {"model": "claude-sonnet", "input_tokens": 100, "output_tokens": 50,
                  "cache_read_tokens": 0, "cache_creation_tokens": 0, "cost_usd": cost},
    }, separators=(",", ":")) + "\n"


def _set_age(path: Path, days_ago: float) -> None:
    ts = (NOW - timedelta(days=days_ago)).timestamp()
    os.utime(path, (ts, ts))


class UsageHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.usage = self.root / "usage"
        self.usage.mkdir()
        self.backups = self.root / "backups"
        self.backups.mkdir()
        self.archive = self.backups / "usage-archive"

    def test_compress_archive_prune_and_transparent_zst_readers(self) -> None:
        today_file = self.usage / f"usage-{TODAY:%Y%m%d}.jsonl"
        yday = TODAY - timedelta(days=1)
        yday_file = self.usage / f"usage-{yday:%Y%m%d}.jsonl"
        old45 = TODAY - timedelta(days=45)
        old45_file = self.usage / f"usage-{old45:%Y%m%d}.jsonl"
        ancient = TODAY - timedelta(days=400)
        ancient_file = self.usage / f"usage-{ancient:%Y%m%d}.jsonl"

        today_content = _usage_line("2026-12-03T08:00:00Z", 1.25)
        yday_content = (
            _usage_line("2026-12-02T22:00:00Z", 2.0)
            + _usage_line("2026-12-02T23:30:00Z", 3.5)
        )
        old45_content = _usage_line("2026-10-19T12:00:00Z", 0.5) * 20
        ancient_content = _usage_line("2025-10-29T12:00:00Z", 0.1) * 5

        today_file.write_text(today_content, encoding="utf-8")
        yday_file.write_text(yday_content, encoding="utf-8")
        os.chmod(yday_file, 0o640)
        old45_file.write_text(old45_content, encoding="utf-8")
        ancient_file.write_text(ancient_content, encoding="utf-8")

        # Partial spend scan BEFORE compression (first line only -> simulate partial scan)
        state = self.root / "state"
        first_line_len = len(_usage_line("2026-12-02T22:00:00Z", 2.0).encode("utf-8"))
        spend_dir = state / "spend"
        spend_dir.mkdir(parents=True)
        (spend_dir / "hourly.json").write_text(json.dumps({
            "schema": ops_alarms_spend.SCHEMA,
            "files": {yday_file.name: first_line_len},
            "hours": {"2026-12-02T22": {"plx-api|test|claude-sonnet": [1, 2.0]}},
        }), encoding="utf-8")

        # Stale .*.tmp.* (>1d) should be cleaned; fresh .*.tmp.* (<1d) stays untouched
        stale_tmp = self.usage / ".usage-20261101.jsonl.zst.tmp.99999"
        stale_tmp.write_bytes(b"partial")
        _set_age(stale_tmp, 2.0)
        fresh_tmp = self.usage / ".usage-20261203.jsonl.zst.tmp.12345"
        fresh_tmp.write_bytes(b"active")
        _set_age(fresh_tmp, 0.1)

        # Dry-run touches nothing!
        dry = sh.hygiene_usage_logs(
            self.usage, archive_dir=self.archive, today=TODAY, now=NOW, dry_run=True)
        self.assertTrue(dry["dry_run"])
        # ancient_file (>365d) is pruned directly without compressing first -> 2 compressed, 1 pruned
        self.assertEqual(len(dry["compressed"]), 2)
        self.assertEqual(len(dry["pruned"]), 1)
        self.assertEqual(len(dry["stale_tmp_removed"]), 1)
        self.assertTrue(yday_file.exists())
        self.assertFalse(yday_file.with_suffix(".jsonl.zst").exists())
        self.assertTrue(ancient_file.exists())
        self.assertTrue(stale_tmp.exists())

        # Real run: compresses yday & old45 -> archives old45 -> prunes ancient directly
        res = sh.hygiene_usage_logs(
            self.usage, archive_dir=self.archive, today=TODAY, now=NOW, dry_run=False)
        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["compressed"]), 2)
        self.assertFalse(stale_tmp.exists())
        self.assertTrue(fresh_tmp.exists())
        # Today's log is untouched!
        self.assertTrue(today_file.exists())
        self.assertEqual(today_file.read_text(encoding="utf-8"), today_content)
        # Yesterday compressed atomically to .jsonl.zst and original removed
        yday_zst = yday_file.with_suffix(".jsonl.zst")
        self.assertFalse(yday_file.exists())
        self.assertTrue(yday_zst.is_file())
        self.assertGreater(yday_zst.stat().st_size, 0)
        self.assertEqual(yday_zst.stat().st_mode & 0o777, 0o640)
        # 45-day-old compressed log moved to archive
        self.assertFalse(old45_file.exists())
        self.assertFalse((self.usage / f"usage-{old45:%Y%m%d}.jsonl.zst").exists())
        self.assertTrue((self.archive / f"usage-{old45:%Y%m%d}.jsonl.zst").is_file())
        # 400-day-old log pruned (>365d)
        self.assertFalse(ancient_file.exists())
        self.assertFalse((self.usage / f"usage-{ancient:%Y%m%d}.jsonl.zst").exists())
        self.assertFalse((self.archive / f"usage-{ancient:%Y%m%d}.jsonl.zst").exists())

        # usage_report transparently reads yesterday's .jsonl.zst AND today's .jsonl!
        start = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
        rows = list(usage_report.read(str(self.usage), start, end))
        self.assertEqual(len(rows), 3)
        self.assertAlmostEqual(sum(r["attrs"]["cost_usd"] for r in rows), 6.75)

        # ops_alarms_spend transparently scans ONLY the unread tail of yesterday's .jsonl.zst
        # without double-counting the first line already scanned before compression!
        held = ops_alarms_spend.update(
            state, NOW, environ={ops_alarms_spend.USAGE_DIR_ENV: str(self.usage)})
        self.assertEqual(held["hours"]["2026-12-02T22"]["plx-api|test|claude-sonnet"], [1, 2.0])
        self.assertEqual(held["hours"]["2026-12-02T23"]["plx-api|test|claude-sonnet"], [1, 3.5])
        self.assertEqual(held["hours"]["2026-12-03T08"]["plx-api|test|claude-sonnet"], [1, 1.25])
        # Second pass skips re-decompressing yesterday's .zst and does not double-count.
        held2 = ops_alarms_spend.update(
            state, NOW, environ={ops_alarms_spend.USAGE_DIR_ENV: str(self.usage)})
        self.assertEqual(held2["hours"]["2026-12-02T23"]["plx-api|test|claude-sonnet"], [1, 3.5])

    def test_corrupt_zst_raises_oserror_and_is_not_marked_scanned(self) -> None:
        bad_day = TODAY - timedelta(days=1)
        corrupt = self.usage / f"usage-{bad_day:%Y%m%d}.jsonl.zst"
        corrupt.write_bytes(b"not valid zstd frame data at all")
        start = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
        with self.assertRaises(OSError):
            list(usage_report.read(str(self.usage), start, end))
        state = self.root / "corrupt-state"
        with self.assertRaises(OSError):
            ops_alarms_spend.update(
                state, NOW, environ={ops_alarms_spend.USAGE_DIR_ENV: str(self.usage)})
        self.assertFalse((state / "spend" / "hourly.json").exists())

    def test_archive_skipped_when_backup_parent_absent(self) -> None:
        old45 = TODAY - timedelta(days=45)
        f = self.usage / f"usage-{old45:%Y%m%d}.jsonl"
        f.write_text(_usage_line("2026-10-19T12:00:00Z"), encoding="utf-8")
        missing_archive = self.root / "nonexistent-disk" / "usage-archive"
        res = sh.hygiene_usage_logs(self.usage, archive_dir=missing_archive, today=TODAY)
        self.assertFalse(res["archive_enabled"])
        self.assertEqual(res["archived"], [])
        self.assertTrue((self.usage / f"usage-{old45:%Y%m%d}.jsonl.zst").is_file())


class ScratchHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.scratch = Path(self._tmp.name) / "scratch"
        self.scratch.mkdir()

    def test_prunes_only_old_runs_and_waves_and_never_touches_protected_or_fresh(self) -> None:
        # Protected dirs (even if made 90 days old!) MUST NEVER be touched.
        for name in ("wt", "cfg", "tools", "skills", "lander-node_modules", "ms-playwright"):
            d = self.scratch / name
            d.mkdir()
            f = d / "keep.txt"
            f.write_text("keep")
            _set_age(f, 90)
            _set_age(d, 90)

        # Unrelated top-level file/dir (not runs/, not wave*): untouched even if old.
        misc = self.scratch / "misc-old"
        misc.mkdir()
        _set_age(misc, 90)

        # Old run dir (>14d) -> pruned
        runs = self.scratch / "runs"
        runs.mkdir()
        old_run = runs / "spark-old"
        old_run.mkdir()
        old_log = old_run / "out.log"
        old_log.write_text("old log" * 100)
        _set_age(old_log, 20)
        _set_age(old_run, 20)

        # Fresh run dir (<14d) -> kept
        fresh_run = runs / "spark-fresh"
        fresh_run.mkdir()
        fresh_log = fresh_run / "out.log"
        fresh_log.write_text("fresh")
        _set_age(fresh_log, 2)
        _set_age(fresh_run, 20)  # dir mtime old, but child file is fresh -> MUST KEEP!

        # Old wave* dir (>14d) -> pruned
        old_wave = self.scratch / "wave12-old"
        old_wave.mkdir()
        wf = old_wave / "a.txt"
        wf.write_text("old wave")
        _set_age(wf, 30)
        _set_age(old_wave, 30)

        # Fresh wave* dir (<14d) -> kept
        fresh_wave = self.scratch / "wave21-active"
        fresh_wave.mkdir()
        _set_age(fresh_wave, 3)

        # Symlink named wave-link -> NEVER touched!
        target = self.scratch / "wt"
        wave_link = self.scratch / "wave-symlink"
        wave_link.symlink_to(target)

        # Unreadable subdir inside an old wave* dir fails safe (not pruned) when non-root.
        unreadable_wave = self.scratch / "wave11-unreadable"
        unreadable_wave.mkdir()
        locked = unreadable_wave / "locked"
        locked.mkdir()
        (locked / "secret.txt").write_text("x")
        _set_age(locked / "secret.txt", 30)
        _set_age(locked, 30)
        _set_age(unreadable_wave, 30)
        if os.geteuid() != 0:
            os.chmod(locked, 0o000)
            self.addCleanup(lambda: os.chmod(locked, 0o700) if locked.exists() else None)

        # Dry run touches nothing
        dry = sh.hygiene_scratch(self.scratch, keep_days=14, now=NOW, dry_run=True)
        self.assertEqual(len(dry["removed"]), 2 if os.geteuid() != 0 else 3)
        self.assertTrue(old_run.exists())
        self.assertTrue(old_wave.exists())

        # Real run
        res = sh.hygiene_scratch(self.scratch, keep_days=14, now=NOW, dry_run=False)
        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["removed"]), 2 if os.geteuid() != 0 else 3)
        self.assertFalse(old_run.exists())
        self.assertFalse(old_wave.exists())
        if os.geteuid() != 0:
            self.assertTrue(unreadable_wave.is_dir())
            self.assertTrue(any(s.get("reason") == "unreadable_subdir" for s in res["skipped"]))
        # Everything protected or fresh is intact
        for name in ("wt", "cfg", "tools", "skills", "lander-node_modules", "ms-playwright"):
            self.assertTrue((self.scratch / name / "keep.txt").is_file(), name)
        self.assertTrue(misc.is_dir())
        self.assertTrue(fresh_run.is_dir())
        self.assertTrue(fresh_wave.is_dir())
        self.assertTrue(wave_link.is_symlink())


class CliAndDeploymentWiringTests(unittest.TestCase):
    def test_cli_dry_run_emits_structured_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            usage = root / "usage"
            usage.mkdir()
            (usage / "usage-20261101.jsonl").write_text(_usage_line("2026-11-01T00:00:00Z"))
            scratch = root / "scratch"
            scratch.mkdir()
            db_path = root / "mirror.sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(_DDL)
            conn.close()

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = sh.main([
                    "--dry-run",
                    "--usage-dir", str(usage),
                    "--no-usage-archive",
                    "--mirror-db", str(db_path),
                    "--scratch-dir", str(scratch),
                    "--skip-offload",
                    "--skip-data-offload",
                ])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["schema"], sh.SCHEMA)
            self.assertTrue(out["ok"])
            self.assertTrue(out["dry_run"])
            self.assertEqual(len(out["usage"]["compressed"]), 1)
            self.assertEqual(out["source_mirror"]["rows_deleted"], 0)

    def test_systemd_units_install_registration_and_release_retention(self) -> None:
        svc = (ROOT / "deploy/systemd/plx-storage-hygiene.service").read_text()
        tmr = (ROOT / "deploy/systemd/plx-storage-hygiene.timer").read_text()
        for needle in ("Slice=plx-bg.slice", "Nice=19", "IOSchedulingClass=idle",
                       "deploy.ops.storage_hygiene"):
            self.assertIn(needle, svc)
        self.assertNotIn("EnvironmentFile=", svc)
        self.assertIn("OnCalendar=*-*-* 04:15:00 America/New_York", tmr)
        self.assertIn("Persistent=true", tmr)

        install_py = (ROOT / "deploy/ops/host/install.py").read_text()
        self.assertIn('"plx-storage-hygiene.timer"', install_py)

        intervals = json.loads((ROOT / "deploy/ops/expected-intervals.json").read_text())
        box_sys = intervals["timers"]["box"]["system"]
        self.assertIn("plx-storage-hygiene.timer", box_sys)
        self.assertEqual(box_sys["plx-storage-hygiene.timer"]["late_h"], 28)

        # every healthy restart prunes to current, previous and the newest 2 (plx-ship deploys through it)
        release = (ROOT / "deploy/release/plx-release").read_text()
        self.assertIn('prune --keep "${PLX_RELEASE_KEEP:-2}"', release)
        self.assertNotIn("prune --keep 8", release)


class OffloadTests(unittest.TestCase):
    """Step 4: cold closed entries of the growing home folders move to the other disk."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.home, self.dest, self.proc = root / "home", root / "d2" / "off", root / "proc"
        (root / "d2").mkdir()
        self.proj = self.home / ".claude/projects/-data-X"
        self.proj.mkdir(parents=True)
        self.proc.mkdir()

    def _entry(self, name: str, days_ago: float, *, folder: bool) -> Path:
        path = self.proj / name
        if folder:
            (path / "subagents").mkdir(parents=True)
            (path / "subagents" / "a.jsonl").write_bytes(os.urandom(4096))
            os.symlink("subagents/a.jsonl", path / "link")
            for p in (path / "subagents" / "a.jsonl", path / "subagents", path):
                _set_age(p, days_ago)
        else:
            path.write_bytes(os.urandom(2048))
            _set_age(path, days_ago)
        return path

    def _hold(self, path: Path) -> None:
        fd = self.proc / "4242" / "fd"
        fd.mkdir(parents=True)
        os.symlink(str(path), fd / "3")

    def _run(self, **kw: object) -> dict:
        kw.setdefault("require_other_disk", False)
        return sh.hygiene_offload(self.home, self.dest, proc_dir=self.proc, floor_gb=0,
                                  now=NOW, **kw)

    def test_moves_only_cold_closed_entries_behind_a_symlink(self) -> None:
        old_dir = self._entry("s1", 5, folder=True)
        before = (old_dir / "subagents" / "a.jsonl").read_bytes()
        old_file = self._entry("s1.jsonl", 5, folder=False)
        fresh = self._entry("s2.jsonl", 1, folder=False)
        held = self._entry("s3", 9, folder=True)
        self._hold(held / "subagents" / "a.jsonl")
        memory = self._entry("memory", 30, folder=True)
        old_project = self.home / ".claude/projects/-tmp-old"
        old_project.mkdir()
        (old_project / "x.jsonl").write_text("{}")
        for p in (old_project / "x.jsonl", old_project):
            _set_age(p, 10)

        out = self._run()

        self.assertEqual(out["errors"], [])
        self.assertEqual({Path(m["entry"]).name for m in out["moved"]},
                         {"s1", "s1.jsonl", "-tmp-old"})   # the cold project moves whole
        for path in (old_dir, old_file):
            self.assertTrue(path.is_symlink())
            target = self.dest / path.relative_to(self.home)
            self.assertEqual(Path(os.readlink(path)), target)
            self.assertFalse(target.is_symlink())
        self.assertEqual((old_dir / "subagents" / "a.jsonl").read_bytes(), before)
        self.assertTrue((old_dir / "link").is_symlink())       # inner symlink kept as one
        self.assertFalse(list(self.proj.glob("*.offloading")))
        for path in (fresh, held, memory):
            self.assertFalse(path.is_symlink(), path)
        self.assertIn({"entry": str(held), "why": "held open by a process"}, out["skipped"])
        # a second run finds nothing new and moves nothing twice
        again = self._run()
        self.assertEqual(again["moved"], [])
        self.assertEqual(again["errors"], [])

    def test_a_project_folder_holding_memory_never_moves_whole(self) -> None:
        # every file in the project is old, yet the folder holds the live auto-memory:
        # only its closed sessions move; memory/ and the folder itself stay on this disk
        session = self._entry("old-session.jsonl", 10, folder=False)
        memory = self._entry("memory", 10, folder=True)
        _set_age(self.proj, 10)

        out = self._run()

        self.assertEqual(out["errors"], [])
        self.assertEqual([Path(m["entry"]).name for m in out["moved"]], ["old-session.jsonl"])
        self.assertFalse(self.proj.is_symlink())
        self.assertFalse(memory.is_symlink())
        self.assertTrue(session.is_symlink())

    def test_refusals_are_reported_never_silent(self) -> None:
        cold = self._entry("s1.jsonl", 5, folder=False)
        same_disk = self._run(require_other_disk=True)
        self.assertEqual(same_disk["moved"], [])
        self.assertIn("own disk", same_disk["errors"][0]["error"])

        floor = sh.hygiene_offload(self.home, self.dest, proc_dir=self.proc, now=NOW,
                                   floor_gb=10 ** 9, require_other_disk=False)
        self.assertEqual(floor["moved"], [])
        self.assertIn("GB free", floor["skipped"][0]["why"])

        budget = self._run(max_seconds=-1)
        self.assertEqual(budget["moved"], [])
        self.assertEqual(budget["left"], 1)

        missing = sh.hygiene_offload(self.home, Path(self._tmp.name) / "nope" / "off",
                                     proc_dir=self.proc, now=NOW, require_other_disk=False)
        self.assertIn("missing", missing["errors"][0]["error"])
        self.assertFalse(cold.is_symlink())


class DataOffloadTests(unittest.TestCase):
    """Step 5 (owner 12-15: /data must last a year unattended): cold MC task copies, work
    worktrees and scratch folders move to /data2 behind a symlink; nothing host
    configuration names ever moves."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        t = Path(self._tmp.name)
        self.root, self.dest, self.proc, self.cfg = t / "data", t / "d2" / "cold", t / "proc", t / "cfg"
        for d in (self.root / "scratch" / "wt", self.root / "plx-state/mc-agents/threads",
                  t / "d2", self.proc, self.cfg):
            d.mkdir(parents=True)

    def _tree(self, rel: str, days_ago: float) -> Path:
        path = self.root / rel
        path.mkdir(parents=True)
        (path / "f.bin").write_bytes(os.urandom(1024))
        for p in (path / "f.bin", path):
            _set_age(p, days_ago)
        return path

    def _named(self, unit_text: str, script: tuple[str, str] | None = None
               ) -> tuple[set[str], list[str]]:
        (self.cfg / "plx-x.service").write_text(unit_text)
        if script:
            Path(script[0]).write_text(script[1])
            _set_age(Path(script[0]), 30)
        return sh.host_config_paths([str(self.cfg)], crontab="",
                                    roots=[str(self.root / "scratch"),
                                           str(self.root / "plx-state")])

    def _run(self, named: tuple[set[str], list[str]], **kw: object) -> dict:
        return sh.hygiene_data_offload(self.root, self.dest, config_paths=named,
                                       proc_dir=self.proc, floor_gb=0,
                                       require_other_disk=False, now=NOW, **kw)

    def test_cold_entries_move_named_and_fresh_ones_stay(self) -> None:
        task = self._tree("plx-state/mc-agents/threads/task-1", 4)
        fresh_task = self._tree("plx-state/mc-agents/threads/task-2", 1)
        tree_a = self._tree("scratch/wt/tree-a", 8)
        fresh_tree = self._tree("scratch/wt/tree-b", 3)
        old = self._tree("scratch/old-eval", 30)
        unit = self._tree("scratch/dispatcher-live", 30)     # a unit's script cd's into it
        infra = self._tree("scratch/wt/landtool", 60)        # DATA_OFFLOAD_NEVER
        cfg = self._tree("scratch/cfg", 60)                  # a protected scratch name
        run_sh = str(self.root / "scratch" / "run.sh")
        named = self._named(f"[Service]\nExecStart={run_sh}\n",
                            (run_sh, f"cd {unit}\nexec node x.mjs\n"))
        self.assertIn(str(unit), named[0])                   # found one level on

        out = self._run(named)

        self.assertEqual(out["errors"], [])
        self.assertEqual({m["entry"] for m in out["moved"]}, {str(task), str(tree_a), str(old)})
        for path in (task, tree_a, old):
            self.assertTrue(path.is_symlink(), path)
            self.assertEqual(Path(os.readlink(path)), self.dest / path.relative_to(self.root))
            self.assertEqual(len((path / "f.bin").read_bytes()), 1024)   # still opens
        for path in (fresh_task, fresh_tree, unit, cfg, infra, Path(run_sh)):
            self.assertFalse(path.is_symlink(), path)
        for path in (unit, cfg, infra):
            self.assertIn(str(path), out["protected"])
        # a second run moves nothing twice
        self.assertEqual(self._run(named)["moved"], [])

    def test_an_unreadable_config_source_moves_nothing(self) -> None:
        old = self._tree("scratch/old-eval", 30)
        out = self._run((set(), ["/etc/systemd/system"]))
        self.assertEqual(out["moved"], [])
        self.assertIn("host configuration unreadable", out["errors"][0]["error"])
        self.assertFalse(old.is_symlink())

    def test_an_unsearchable_entry_is_skipped_not_fatal(self) -> None:
        """12-15 dry run on the box: a scratch folder this user cannot search raised
        PermissionError out of the walk and ended the whole run."""
        if os.geteuid() == 0:
            self.skipTest("root searches every folder")
        locked = self._tree("scratch/locked", 30)
        inner = locked / "inner"
        inner.mkdir()
        (inner / "x").write_text("x")
        _set_age(inner / "x", 30)
        _set_age(inner, 30)
        _set_age(locked, 30)
        inner.chmod(0)
        self.addCleanup(inner.chmod, 0o755)
        old = self._tree("scratch/old-eval", 30)
        out = self._run(self._named(""))
        self.assertEqual(out["errors"], [])
        self.assertIn({"entry": str(locked), "why": "unreadable"}, out["skipped"])
        self.assertEqual([m["entry"] for m in out["moved"]], [str(old)])
        self.assertFalse(locked.is_symlink())

    def test_an_entry_holding_a_folder_this_user_cannot_write_stays_whole(self) -> None:
        """12-18 on the box: box-isolation-1210 held a root-owned folder; the copy and the
        symlink succeeded, removing the original failed, the original stayed beside the
        symlink as .offloading and the run failed. Such an entry is now skipped before any
        copy, said why; an original left by an earlier run is said every run."""
        if os.geteuid() == 0:
            self.skipTest("root writes every folder")
        held = self._tree("scratch/box-isolation", 30)
        devices = held / "devices"
        devices.mkdir()
        (devices / "nvme.json").write_text("{}")
        for p in (devices / "nvme.json", devices, held):
            _set_age(p, 30)
        devices.chmod(0o555)                          # readable, not this user's to write
        self.addCleanup(devices.chmod, 0o755)
        left = self._tree("scratch/old-run.offloading", 30)
        old = self._tree("scratch/old-eval", 30)
        out = self._run(self._named(""))
        self.assertEqual(out["errors"], [])
        self.assertEqual([m["entry"] for m in out["moved"]], [str(old)])
        self.assertFalse(held.is_symlink())
        self.assertFalse((self.dest / "scratch" / "box-isolation").exists())   # never copied
        why = {d["entry"]: d["why"] for d in out["skipped"]}
        self.assertIn(f"{devices} is not this user's to write", why[str(held)])
        self.assertIn("a person removes it", why[str(left)])
        self.assertTrue(left.is_dir())

    def test_a_run_writes_the_status_the_output_alarm_reads(self) -> None:
        status = Path(self._tmp.name) / "status"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = sh.main(["--skip-usage", "--skip-mirror", "--skip-offload",
                          "--scratch-dir", str(self.root / "scratch"),
                          "--data-offload-root", str(self.root),
                          "--data-offload-dest", str(Path(self._tmp.name) / "nowhere" / "x"),
                          "--status-dir", str(status)])
        last = json.loads((status / "last.json").read_text())
        # the destination is missing: an error, said in the status (ok false) and the exit
        self.assertEqual(rc, 1)
        self.assertFalse(last["ok"])
        self.assertIn("finished_at", last)
        rows = json.loads((ROOT / "deploy/ops/expected-outputs.json").read_text())["outputs"]
        row = next(r for r in rows if r.get("producer") == "storage_hygiene")
        self.assertEqual((row["target"], row["time_field"], row["expect"], row["late_h"]),
                         ("storage-hygiene/last.json", "finished_at", {"ok": True}, 28))


if __name__ == "__main__":
    unittest.main()
