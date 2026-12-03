"""Unattended 1-year storage & bloat hygiene for the Workbench host.

Runs daily in quiet hours (``plx-storage-hygiene.timer``, ``Slice=plx-bg.slice``,
``Nice=19``, ``IOSchedulingClass=idle``) to keep disk usage bounded without manual
intervention:

1. **Usage telemetry logs** (``/data/plx-state/usage/usage-YYYYMMDD.jsonl``):
   - Atomically compresses closed days strictly older than 1 UTC day
     (``YYYYMMDD < today_utc``) to ``.jsonl.zst`` (``zstd -9`` + integrity verify +
     non-empty check before unlinking the original).
   - Optionally archives compressed logs older than 30 days to
     ``/data2/backups/usage-archive/`` when ``/data2/backups`` exists (atomic copy +
     size verify before unlinking the source).
   - Prunes archived/compressed logs older than 365 days.
   - Never touches today's active log or any temp/partial file.

2. **Source-mirror version history** (``/data/plx-state/case-runtime/source-mirror.sqlite``):
   - Invokes :func:`integrations.source_mirror.prune_history` in bounded batches with a
     time budget so ``row_version`` stays bounded and ``PRAGMA incremental_vacuum``
     reclaims pages without locking out ``source_mirror`` syncs or ``delta``.

3. **Safe scratch hygiene** (``/data/scratch``):
   - Prunes only stale files/directories strictly inside ``<scratch>/runs/`` or
     top-level ``<scratch>/wave*`` whose entire subtree is older than 14 days.
   - Strictly NEVER touches ``wt``, ``cfg``, ``tools``, ``skills``,
     ``lander-node_modules``, ``ms-playwright``, ``qbank``, ``test-cache``, symlinks,
     anything ``<14`` days old, or ``/tmp/claude-1000``.

CLI::

    python3 -m deploy.ops.storage_hygiene [--dry-run] [--usage-dir DIR]
        [--usage-archive-dir DIR] [--mirror-db PATH] [--scratch-dir DIR]
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Sequence

SCHEMA = "plx-storage-hygiene/v1"
DEFAULT_USAGE_DIR = "/data/plx-state/usage"
DEFAULT_USAGE_ARCHIVE_DIR = "/data2/backups/usage-archive"
DEFAULT_MIRROR_DB = "/data/plx-state/case-runtime/source-mirror.sqlite"
DEFAULT_SCRATCH_DIR = "/data/scratch"

DEFAULT_USAGE_COMPRESS_DAYS = 1
DEFAULT_USAGE_ARCHIVE_DAYS = 30
DEFAULT_USAGE_RETAIN_DAYS = 365
DEFAULT_MIRROR_KEEP_DAYS = 90
DEFAULT_MIRROR_KEEP_PER_KEY = 5
DEFAULT_MIRROR_BATCH_SIZE = 2_000
DEFAULT_MIRROR_VACUUM_PAGES = 50_000
DEFAULT_MIRROR_VACUUM_MAX_SECONDS = 30.0
DEFAULT_MIRROR_MAX_SECONDS = 300.0
DEFAULT_SCRATCH_KEEP_DAYS = 14
DEFAULT_ZSTD_LEVEL = 9
STALE_TMP_AGE_SECONDS = 86_400

# Hardcoded top-level names under /data/scratch that hygiene must NEVER touch.
PROTECTED_SCRATCH_NAMES: frozenset[str] = frozenset({
    "wt",
    "cfg",
    "tools",
    "skills",
    "lander-node_modules",
    "ms-playwright",
    "qbank",
    "test-cache",
})

_USAGE_PLAIN_RE = re.compile(r"^usage-(\d{8})\.jsonl$")
_USAGE_COMP_RE = re.compile(r"^usage-(\d{8})\.jsonl\.(zst|gz)$")
_STALE_TMP_RE = re.compile(r"^\..+\.tmp\.\d+$")


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _parse_usage_date(yyyymmdd: str) -> date | None:
    try:
        return datetime.strptime(yyyymmdd, "%Y%m%d").date()
    except ValueError:
        return None


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _compress_zstd_atomic(src: Path, dst: Path, *, level: int = DEFAULT_ZSTD_LEVEL) -> int:
    """Atomically compress ``src`` -> ``dst`` (``.zst``), verify non-empty & valid,
    fsync file & parent dir, preserve file mode, then replace ``dst``. Never deletes
    ``src``; caller unlinks after verifying ``dst``."""
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}"
    try:
        if tmp.exists():
            tmp.unlink()
        zstd_bin = shutil.which("zstd")
        if not zstd_bin:
            raise RuntimeError("zstd binary not found on PATH")
        proc = subprocess.run(
            [zstd_bin, f"-{int(level)}", "--no-progress", "-q", "-f",
             "-o", str(tmp), "--", str(src)],
            capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                f"zstd compress failed (rc={proc.returncode}): "
                f"{(proc.stderr or '').strip()[:200]}")
        verify = subprocess.run(
            [zstd_bin, "-t", "-q", "--", str(tmp)],
            capture_output=True, text=True, check=False)
        if verify.returncode != 0:
            raise RuntimeError(
                f"zstd verify failed (rc={verify.returncode}): "
                f"{(verify.stderr or '').strip()[:200]}")
        if not tmp.is_file():
            raise RuntimeError("compressed temp file missing after compression")
        size = tmp.stat().st_size
        if size <= 0:
            raise RuntimeError("compressed temp file is empty")
        shutil.copymode(src, tmp)
        _fsync_file(tmp)
        os.replace(tmp, dst)
        _fsync_dir(dst.parent)
        final_size = dst.stat().st_size
        if final_size <= 0:
            raise RuntimeError("compressed target file is empty after rename")
        return final_size
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _copy_atomic_verify(src: Path, dst: Path) -> int:
    """Atomically copy ``src`` to ``dst`` (works across filesystems), fsyncing file and
    target directory and verifying exact non-empty byte count before replacing ``dst``."""
    expected = src.stat().st_size
    if expected <= 0:
        raise RuntimeError(f"refusing to archive empty file: {src.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}"
    try:
        if tmp.exists():
            tmp.unlink()
        shutil.copy2(src, tmp)
        copied = tmp.stat().st_size
        if copied != expected or copied <= 0:
            raise RuntimeError(
                f"archive copy size mismatch for {src.name}: expected {expected}, got {copied}")
        _fsync_file(tmp)
        os.replace(tmp, dst)
        _fsync_dir(dst.parent)
        if dst.stat().st_size != expected:
            raise RuntimeError(f"archive target size mismatch after rename for {src.name}")
        return copied
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _clean_stale_tmp_files(directory: Path, *, now_ts: float, dry_run: bool) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    removed: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    freed = 0
    if not directory.is_dir():
        return removed, freed, errors
    cutoff = now_ts - STALE_TMP_AGE_SECONDS
    for entry in sorted(directory.iterdir()):
        if entry.is_symlink() or not entry.is_file():
            continue
        if not _STALE_TMP_RE.match(entry.name):
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            continue
        if dry_run:
            removed.append({"file": str(entry), "bytes": st.st_size, "dry_run": True})
            continue
        try:
            entry.unlink()
            freed += st.st_size
            removed.append({"file": str(entry), "bytes": st.st_size})
        except OSError as exc:
            errors.append({"step": "clean_tmp", "file": str(entry),
                           "error": f"{type(exc).__name__}: {exc}"[:200]})
    return removed, freed, errors


def hygiene_usage_logs(
    usage_dir: str | Path,
    *,
    archive_dir: str | Path | None = DEFAULT_USAGE_ARCHIVE_DIR,
    compress_after_days: int = DEFAULT_USAGE_COMPRESS_DAYS,
    archive_after_days: int = DEFAULT_USAGE_ARCHIVE_DAYS,
    retain_days: int = DEFAULT_USAGE_RETAIN_DAYS,
    zstd_level: int = DEFAULT_ZSTD_LEVEL,
    today: date | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compress closed ``usage-YYYYMMDD.jsonl`` files to ``.jsonl.zst``, archive old
    compressed files to ``archive_dir`` (when its parent exists), prune logs older than
    ``retain_days`` (pruning expired plain logs directly without compressing first), and
    remove stale ``.*.tmp.*`` dotfiles older than 1 day. Never touches today's log
    (``day >= today``)."""
    if compress_after_days < 1:
        raise ValueError("compress_after_days must be >= 1 (never compress today's log)")
    if archive_after_days < compress_after_days:
        raise ValueError("archive_after_days must be >= compress_after_days")
    if retain_days < archive_after_days:
        raise ValueError("retain_days must be >= archive_after_days")

    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    today = today or moment.date()
    now_ts = (datetime(today.year, today.month, today.day, tzinfo=timezone.utc).timestamp()
              if now is None and today != datetime.now(timezone.utc).date()
              else moment.timestamp())
    udir = Path(usage_dir)
    adir = Path(archive_dir) if archive_dir else None
    archive_enabled = bool(adir is not None and (adir.is_dir() or adir.parent.is_dir()))

    report: dict[str, Any] = {
        "usage_dir": str(udir),
        "archive_dir": str(adir) if adir else None,
        "archive_enabled": archive_enabled,
        "today_utc": today.isoformat(),
        "dry_run": bool(dry_run),
        "compressed": [],
        "archived": [],
        "pruned": [],
        "stale_tmp_removed": [],
        "skipped": [],
        "errors": [],
        "bytes_freed": 0,
    }
    if not udir.is_dir():
        report["skipped"].append({"path": str(udir), "reason": "usage_dir_missing"})
        return report

    # Step 0: Clean up stale .*.tmp.* dotfiles (>1d) left by killed runs.
    for folder in ([udir] + ([adir] if adir is not None and adir.is_dir()
                             and adir.resolve() != udir.resolve() else [])):
        rem, freed_tmp, errs = _clean_stale_tmp_files(folder, now_ts=now_ts, dry_run=dry_run)
        report["stale_tmp_removed"].extend(rem)
        report["bytes_freed"] += freed_tmp
        report["errors"].extend(errs)

    # Step 1: Handle plain usage-YYYYMMDD.jsonl strictly older than compress_after_days
    # (default 1 => day < today). Files already > retain_days are pruned directly without
    # wasting CPU/IO compressing them first.
    for entry in sorted(udir.iterdir()):
        if entry.is_symlink() or not entry.is_file():
            continue
        match = _USAGE_PLAIN_RE.match(entry.name)
        if not match:
            continue
        day = _parse_usage_date(match.group(1))
        if day is None:
            continue
        age_days = (today - day).days
        if age_days < compress_after_days or day >= today:
            continue
        before = entry.stat().st_size
        if age_days > retain_days:
            if dry_run:
                report["pruned"].append({
                    "file": str(entry), "age_days": age_days, "bytes": before, "dry_run": True})
                continue
            try:
                entry.unlink()
                report["bytes_freed"] += before
                report["pruned"].append({
                    "file": str(entry), "age_days": age_days, "bytes": before})
            except OSError as exc:
                report["errors"].append({
                    "step": "prune", "file": str(entry),
                    "error": f"{type(exc).__name__}: {exc}"[:200]})
            continue
        dst = entry.with_suffix(".jsonl.zst")
        if dst.exists():
            report["skipped"].append({"file": entry.name, "reason": "zst_already_exists"})
            continue
        if before == 0:
            report["skipped"].append({"file": entry.name, "reason": "empty_source"})
            continue
        if dry_run:
            report["compressed"].append({
                "file": entry.name, "target": dst.name, "bytes_before": before,
                "bytes_after": None, "dry_run": True})
            continue
        try:
            after = _compress_zstd_atomic(entry, dst, level=zstd_level)
            if dst.is_file() and dst.stat().st_size > 0:
                entry.unlink()
            freed = max(0, before - after)
            report["bytes_freed"] += freed
            report["compressed"].append({
                "file": entry.name, "target": dst.name,
                "bytes_before": before, "bytes_after": after, "bytes_freed": freed})
        except Exception as exc:  # noqa: BLE001 - report per-file failure, keep running
            report["errors"].append({
                "step": "compress", "file": entry.name,
                "error": f"{type(exc).__name__}: {exc}"[:200]})

    # Step 2: Archive compressed logs > archive_after_days to archive_dir if available.
    if archive_enabled and adir is not None:
        for entry in sorted(udir.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            match = _USAGE_COMP_RE.match(entry.name)
            if not match:
                continue
            day = _parse_usage_date(match.group(1))
            if day is None:
                continue
            age_days = (today - day).days
            if age_days <= archive_after_days or age_days > retain_days:
                continue
            dst = adir / entry.name
            size = entry.stat().st_size
            if dry_run:
                report["archived"].append({
                    "file": entry.name, "target": str(dst), "bytes": size, "dry_run": True})
                continue
            try:
                _copy_atomic_verify(entry, dst)
                if dst.is_file() and dst.stat().st_size == size:
                    entry.unlink()
                report["bytes_freed"] += size
                report["archived"].append({
                    "file": entry.name, "target": str(dst), "bytes": size})
            except Exception as exc:  # noqa: BLE001
                report["errors"].append({
                    "step": "archive", "file": entry.name,
                    "error": f"{type(exc).__name__}: {exc}"[:200]})

    # Step 3: Prune compressed logs strictly older than retain_days (default 365) in
    # archive_dir (and in usage_dir if any >365d compressed files remain there).
    prune_dirs = [udir]
    if adir is not None and adir.is_dir() and adir.resolve() != udir.resolve():
        prune_dirs.append(adir)
    for folder in prune_dirs:
        for entry in sorted(folder.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            match = _USAGE_COMP_RE.match(entry.name)
            if not match:
                continue
            day = _parse_usage_date(match.group(1))
            if day is None:
                continue
            age_days = (today - day).days
            if age_days <= retain_days:
                continue
            size = entry.stat().st_size
            if dry_run:
                report["pruned"].append({
                    "file": str(entry), "age_days": age_days, "bytes": size, "dry_run": True})
                continue
            try:
                entry.unlink()
                report["bytes_freed"] += size
                report["pruned"].append({
                    "file": str(entry), "age_days": age_days, "bytes": size})
            except OSError as exc:
                report["errors"].append({
                    "step": "prune", "file": str(entry),
                    "error": f"{type(exc).__name__}: {exc}"[:200]})

    return report


def _subtree_stats(path: Path) -> tuple[float, int, bool, bool]:
    """Return ``(newest_mtime, total_bytes, has_symlink, unreadable)`` for ``path``
    without following symlinks. Any unreadable directory/file sets ``unreadable=True`` so
    callers fail safe and never prune partially-inspected trees."""
    st = os.lstat(path)
    if path.is_symlink():
        return st.st_mtime, 0, True, False
    if not path.is_dir():
        return st.st_mtime, st.st_size, False, False
    newest = st.st_mtime
    total = 0
    has_symlink = False
    unreadable = False

    def _on_walk_error(_exc: OSError) -> None:
        nonlocal unreadable
        unreadable = True

    for root, dirs, files in os.walk(path, followlinks=False, onerror=_on_walk_error):
        rpath = Path(root)
        try:
            rst = os.lstat(rpath)
            if rst.st_mtime > newest:
                newest = rst.st_mtime
        except OSError:
            unreadable = True
        for name in dirs:
            child = rpath / name
            if child.is_symlink():
                has_symlink = True
                continue
            try:
                cst = os.lstat(child)
                if cst.st_mtime > newest:
                    newest = cst.st_mtime
            except OSError:
                unreadable = True
        for name in files:
            child = rpath / name
            if child.is_symlink():
                has_symlink = True
                continue
            try:
                fst = os.lstat(child)
                if fst.st_mtime > newest:
                    newest = fst.st_mtime
                total += fst.st_size
            except OSError:
                unreadable = True
    return newest, total, has_symlink, unreadable


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def hygiene_scratch(
    scratch_dir: str | Path,
    *,
    keep_days: float = DEFAULT_SCRATCH_KEEP_DAYS,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prune stale files/dirs strictly under ``<scratch>/runs/`` or top-level
    ``<scratch>/wave*`` older than ``keep_days`` (default 14).

    Strictly protected (NEVER touched):
    - ``wt``, ``cfg``, ``tools``, ``skills``, ``lander-node_modules``, ``ms-playwright``,
      ``qbank``, ``test-cache``
    - Any symlink or directory containing symlinks
    - Anything with any file/subdir modified within ``keep_days``
    - Anything outside ``scratch_dir`` (e.g. ``/tmp/claude-1000`` is never scanned)
    """
    if keep_days < 1:
        raise ValueError("scratch keep_days must be >= 1")
    sdir = Path(scratch_dir)
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    cutoff_ts = (moment - timedelta(days=float(keep_days))).timestamp()

    report: dict[str, Any] = {
        "scratch_dir": str(sdir),
        "keep_days": keep_days,
        "cutoff": _iso_utc(moment - timedelta(days=float(keep_days))),
        "dry_run": bool(dry_run),
        "removed": [],
        "skipped": [],
        "errors": [],
        "bytes_freed": 0,
    }
    if not sdir.is_dir():
        report["skipped"].append({"path": str(sdir), "reason": "scratch_dir_missing"})
        return report

    candidates: list[Path] = []
    runs_dir = sdir / "runs"
    if runs_dir.is_dir() and not runs_dir.is_symlink():
        for entry in sorted(runs_dir.iterdir()):
            candidates.append(entry)
    for entry in sorted(sdir.iterdir()):
        if entry.name in PROTECTED_SCRATCH_NAMES:
            continue
        if entry.name.startswith("wave"):
            candidates.append(entry)

    sdir_resolved = sdir.resolve()
    for candidate in candidates:
        # Defense-in-depth: never touch protected top-level names or symlinks.
        try:
            rel_parts = candidate.relative_to(sdir).parts
        except ValueError:
            report["skipped"].append({"path": str(candidate), "reason": "outside_scratch"})
            continue
        if not rel_parts or rel_parts[0] in PROTECTED_SCRATCH_NAMES:
            report["skipped"].append({"path": str(candidate), "reason": "protected"})
            continue
        if candidate.is_symlink():
            report["skipped"].append({"path": str(candidate), "reason": "symlink"})
            continue
        if not _is_within(candidate, sdir_resolved):
            report["skipped"].append({"path": str(candidate), "reason": "resolves_outside"})
            continue
        try:
            newest_mtime, size_bytes, has_symlink, unreadable = _subtree_stats(candidate)
        except OSError as exc:
            report["errors"].append({
                "path": str(candidate), "error": f"{type(exc).__name__}: {exc}"[:200]})
            continue
        if unreadable:
            report["skipped"].append({"path": str(candidate), "reason": "unreadable_subdir"})
            continue
        if has_symlink:
            report["skipped"].append({"path": str(candidate), "reason": "contains_symlink"})
            continue
        if newest_mtime >= cutoff_ts:
            continue
        age_days = round((moment.timestamp() - newest_mtime) / 86400.0, 1)
        if dry_run:
            report["removed"].append({
                "path": str(candidate), "is_dir": candidate.is_dir(),
                "age_days": age_days, "bytes": size_bytes, "dry_run": True})
            continue
        try:
            was_dir = candidate.is_dir()
            if was_dir:
                shutil.rmtree(candidate)
            else:
                candidate.unlink()
            report["bytes_freed"] += size_bytes
            report["removed"].append({
                "path": str(candidate), "is_dir": was_dir,
                "age_days": age_days, "bytes": size_bytes})
        except OSError as exc:
            report["errors"].append({
                "path": str(candidate), "error": f"{type(exc).__name__}: {exc}"[:200]})

    return report


def hygiene_source_mirror(
    mirror_db: str | Path,
    *,
    keep_days: float = DEFAULT_MIRROR_KEEP_DAYS,
    keep_per_key: int = DEFAULT_MIRROR_KEEP_PER_KEY,
    batch_size: int = DEFAULT_MIRROR_BATCH_SIZE,
    vacuum_pages: int = DEFAULT_MIRROR_VACUUM_PAGES,
    vacuum_max_seconds: float = DEFAULT_MIRROR_VACUUM_MAX_SECONDS,
    max_seconds: float | None = DEFAULT_MIRROR_MAX_SECONDS,
    cursor_path: str | Path | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run bounded ``row_version`` pruning on ``source-mirror.sqlite`` with a persistent
    round-robin cursor so daily runs progress through all relations."""
    path = Path(mirror_db)
    if not path.is_file():
        return {"db_path": str(path), "skipped": "mirror_db_missing", "dry_run": bool(dry_run),
                "bytes_reclaimed": 0, "rows_deleted": 0}
    cpath = (Path(cursor_path) if cursor_path is not None
             else path.parent / ".source-mirror-prune-cursor.json")
    from integrations.source_mirror import prune_history
    return prune_history(
        path, keep_days=keep_days, keep_per_key=keep_per_key, batch_size=batch_size,
        vacuum_pages=vacuum_pages, vacuum_max_seconds=vacuum_max_seconds,
        max_seconds=max_seconds, cursor_path=cpath, dry_run=dry_run, now=now)


def run_all(
    *,
    usage_dir: str | Path | None = DEFAULT_USAGE_DIR,
    usage_archive_dir: str | Path | None = DEFAULT_USAGE_ARCHIVE_DIR,
    usage_compress_days: int = DEFAULT_USAGE_COMPRESS_DAYS,
    usage_archive_days: int = DEFAULT_USAGE_ARCHIVE_DAYS,
    usage_retain_days: int = DEFAULT_USAGE_RETAIN_DAYS,
    mirror_db: str | Path | None = DEFAULT_MIRROR_DB,
    mirror_keep_days: float = DEFAULT_MIRROR_KEEP_DAYS,
    mirror_keep_per_key: int = DEFAULT_MIRROR_KEEP_PER_KEY,
    mirror_batch_size: int = DEFAULT_MIRROR_BATCH_SIZE,
    mirror_vacuum_pages: int = DEFAULT_MIRROR_VACUUM_PAGES,
    mirror_vacuum_max_seconds: float = DEFAULT_MIRROR_VACUUM_MAX_SECONDS,
    mirror_max_seconds: float | None = DEFAULT_MIRROR_MAX_SECONDS,
    mirror_cursor_path: str | Path | None = None,
    scratch_dir: str | Path | None = DEFAULT_SCRATCH_DIR,
    scratch_keep_days: float = DEFAULT_SCRATCH_KEEP_DAYS,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run all unattended storage hygiene steps and return one structured JSON summary."""
    started = now or datetime.now(timezone.utc)
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    errors: list[dict[str, Any]] = []

    usage_res: dict[str, Any] | None = None
    if usage_dir is not None:
        try:
            usage_res = hygiene_usage_logs(
                usage_dir, archive_dir=usage_archive_dir,
                compress_after_days=usage_compress_days,
                archive_after_days=usage_archive_days,
                retain_days=usage_retain_days, today=started.date(), now=started,
                dry_run=dry_run)
            errors.extend(usage_res.get("errors") or [])
        except Exception as exc:  # noqa: BLE001
            err = {"section": "usage", "error": f"{type(exc).__name__}: {exc}"[:200]}
            usage_res = {"error": err["error"], "bytes_freed": 0}
            errors.append(err)

    mirror_res: dict[str, Any] | None = None
    if mirror_db is not None:
        try:
            mirror_res = hygiene_source_mirror(
                mirror_db, keep_days=mirror_keep_days, keep_per_key=mirror_keep_per_key,
                batch_size=mirror_batch_size, vacuum_pages=mirror_vacuum_pages,
                vacuum_max_seconds=mirror_vacuum_max_seconds,
                max_seconds=mirror_max_seconds, cursor_path=mirror_cursor_path,
                dry_run=dry_run, now=started)
        except Exception as exc:  # noqa: BLE001
            err = {"section": "source_mirror", "error": f"{type(exc).__name__}: {exc}"[:200]}
            mirror_res = {"error": err["error"], "bytes_reclaimed": 0}
            errors.append(err)

    scratch_res: dict[str, Any] | None = None
    if scratch_dir is not None:
        try:
            scratch_res = hygiene_scratch(
                scratch_dir, keep_days=scratch_keep_days, now=started, dry_run=dry_run)
            errors.extend(scratch_res.get("errors") or [])
        except Exception as exc:  # noqa: BLE001
            err = {"section": "scratch", "error": f"{type(exc).__name__}: {exc}"[:200]}
            scratch_res = {"error": err["error"], "bytes_freed": 0}
            errors.append(err)

    total_freed = (
        int((usage_res or {}).get("bytes_freed") or 0)
        + int((mirror_res or {}).get("bytes_reclaimed") or 0)
        + int((scratch_res or {}).get("bytes_freed") or 0)
    )
    finished = datetime.now(timezone.utc) if now is None else started
    return {
        "schema": SCHEMA,
        "dry_run": bool(dry_run),
        "started_at": _iso_utc(started),
        "finished_at": _iso_utc(finished),
        "total_bytes_freed": total_freed,
        "usage": usage_res,
        "source_mirror": mirror_res,
        "scratch": scratch_res,
        "errors": errors,
        "ok": len(errors) == 0,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m deploy.ops.storage_hygiene",
        description="Unattended storage & bloat hygiene (usage logs, source_mirror, scratch).")
    ap.add_argument("--dry-run", action="store_true", help="report actions without writing/deleting")
    ap.add_argument("--usage-dir", default=os.environ.get("PLX_USAGE_DIR") or DEFAULT_USAGE_DIR)
    ap.add_argument("--usage-archive-dir", default=DEFAULT_USAGE_ARCHIVE_DIR)
    ap.add_argument("--no-usage-archive", action="store_true")
    ap.add_argument("--usage-compress-days", type=int, default=DEFAULT_USAGE_COMPRESS_DAYS)
    ap.add_argument("--usage-archive-days", type=int, default=DEFAULT_USAGE_ARCHIVE_DAYS)
    ap.add_argument("--usage-retain-days", type=int, default=DEFAULT_USAGE_RETAIN_DAYS)
    ap.add_argument("--skip-usage", action="store_true")
    ap.add_argument("--mirror-db", default=DEFAULT_MIRROR_DB)
    ap.add_argument("--mirror-keep-days", type=float, default=DEFAULT_MIRROR_KEEP_DAYS)
    ap.add_argument("--mirror-keep-per-key", type=int, default=DEFAULT_MIRROR_KEEP_PER_KEY)
    ap.add_argument("--mirror-batch-size", type=int, default=DEFAULT_MIRROR_BATCH_SIZE)
    ap.add_argument("--mirror-vacuum-pages", type=int, default=DEFAULT_MIRROR_VACUUM_PAGES)
    ap.add_argument("--mirror-max-seconds", type=float, default=DEFAULT_MIRROR_MAX_SECONDS)
    ap.add_argument("--skip-mirror", action="store_true")
    ap.add_argument("--scratch-dir", default=DEFAULT_SCRATCH_DIR)
    ap.add_argument("--scratch-keep-days", type=float, default=DEFAULT_SCRATCH_KEEP_DAYS)
    ap.add_argument("--skip-scratch", action="store_true")
    args = ap.parse_args(argv)

    summary = run_all(
        usage_dir=None if args.skip_usage else args.usage_dir,
        usage_archive_dir=None if args.no_usage_archive else args.usage_archive_dir,
        usage_compress_days=args.usage_compress_days,
        usage_archive_days=args.usage_archive_days,
        usage_retain_days=args.usage_retain_days,
        mirror_db=None if args.skip_mirror else args.mirror_db,
        mirror_keep_days=args.mirror_keep_days,
        mirror_keep_per_key=args.mirror_keep_per_key,
        mirror_batch_size=args.mirror_batch_size,
        mirror_vacuum_pages=args.mirror_vacuum_pages,
        mirror_max_seconds=args.mirror_max_seconds,
        scratch_dir=None if args.skip_scratch else args.scratch_dir,
        scratch_keep_days=args.scratch_keep_days,
        dry_run=args.dry_run,
    )
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
