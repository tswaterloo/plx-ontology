#!/usr/bin/env python3
"""Bounded retention for the WAL folder a Spark's standby restores from (``~/plx-ai/walarch``).

    walarch_prune.py [--apply] [--dir D] [--pgdata P] [--backups B]     (runs ON the Spark)

Prints one JSON line: what is kept, what may go (and, with ``--apply``, what went). Without
``--apply`` nothing is deleted. The health timer (operating.spark_worker) sends this file on
ssh's stdin with ``--apply`` every 10 minutes, so the folder cannot grow back.

Why (12-15): s7d3d's folder held 14,368 segments (164 GB, 0000000100000772..7AA, 11-27..11-30)
that nothing stored by the WAL receiver's ledger and nothing pruned, plus a folder with a
garbage name holding one empty file.

What a segment is kept for, and nothing else:

* the standby's own restart: a restart replays from the REDO point of its last restartpoint
  (``pg_controldata``: "Latest checkpoint's REDO WAL file"); every segment at or after it on
  that timeline is kept (the receiver prunes its own, ``standby_wal_ship.py receive --keep``);
* a restore from a base backup on this Spark (``--backups``/base-*/backup_manifest): recovery
  replays from the backup's Start-LSN without a gap, so when that start segment is here every
  segment from it on is kept; when it is not here this folder cannot serve that backup;
* anything that is not a segment file of the standby's timeline (history files, the
  receiver's ledger and work folders, other timelines) is never touched.

A folder whose files are all empty (no data to lose) and that is not the receiver's own work
folder is removed. Fails closed: no standby here (``standby.signal``), the standby not reading
this folder (its restore_command in ``postmaster.opts``), ``pg_controldata`` unreadable, or a
base backup whose manifest cannot be read: nothing is deleted, the reason is printed, exit 3.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
PG17 = HOME / "plx-ai/pg17/usr/lib/postgresql/17/bin"
LIBS = HOME / "plx-ai/pg17/usr/lib/aarch64-linux-gnu"
SEGMENT = re.compile(r"^([0-9A-F]{8})([0-9A-F]{8})([0-9A-F]{8})\.lz4$")
OWN_WORK = (".wal-ship-", ".plx-wal-ship-")   # standby_wal_ship.py receive's ledger and work folders


class Refused(RuntimeError):
    """Nothing may be deleted; the text says why."""


def seg_number(log: str, seg: str, seg_size: int) -> int:
    return int(log, 16) * (0x100000000 // seg_size) + int(seg, 16)


def lsn_segment(lsn: str, seg_size: int) -> int:
    hi, lo = lsn.split("/")
    return ((int(hi, 16) << 32) + int(lo, 16)) // seg_size


def control(pgdata: Path) -> tuple[int, int, int]:
    """(timeline, segment number, segment size) of the standby's REDO point."""
    env = dict(os.environ, LD_LIBRARY_PATH=str(LIBS), LC_ALL="C")
    try:
        out = subprocess.run([str(PG17 / "pg_controldata"), str(pgdata)], capture_output=True,
                             text=True, timeout=30, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(f"pg_controldata could not run ({type(exc).__name__})") from exc
    if out.returncode != 0:
        raise Refused(f"pg_controldata exit {out.returncode}: {out.stderr.strip()[:200]}")
    fields = dict(line.split(":", 1) for line in out.stdout.splitlines() if ":" in line)
    redo = fields.get("Latest checkpoint's REDO WAL file", "").strip()
    size = fields.get("Bytes per WAL segment", "").strip()
    m = re.fullmatch(r"([0-9A-F]{8})([0-9A-F]{8})([0-9A-F]{8})", redo)
    if not m or not size.isdigit() or int(size) <= 0:
        raise Refused(f"pg_controldata gave no REDO WAL file / segment size ({redo!r}, {size!r})")
    seg_size = int(size)
    return int(m.group(1), 16), seg_number(m.group(2), m.group(3), seg_size), seg_size


def base_starts(backups: Path, seg_size: int) -> list[tuple[str, int, int]]:
    """(backup, timeline, start segment) of every base backup here; an unreadable one refuses."""
    out = []
    if not backups.is_dir():
        return out
    for base in sorted(backups.glob("base-*")):
        if not base.is_dir():
            continue
        manifest = base / "backup_manifest"
        try:
            ranges = json.loads(manifest.read_text())["WAL-Ranges"]
            first = min(ranges, key=lambda r: lsn_segment(r["Start-LSN"], seg_size))
            out.append((base.name, int(first["Timeline"]), lsn_segment(first["Start-LSN"], seg_size)))
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            raise Refused(f"base backup {base.name}: manifest unreadable ({type(exc).__name__})") from exc
    return out


def plan(folder: Path, pgdata: Path, backups: Path) -> dict:
    if not (pgdata / "standby.signal").exists():
        raise Refused(f"no standby here ({pgdata}/standby.signal missing)")
    try:
        opts = (pgdata / "postmaster.opts").read_text()
    except OSError as exc:
        raise Refused(f"postmaster.opts unreadable ({type(exc).__name__})") from exc
    if str(folder) + "/%f" not in opts:
        raise Refused(f"the standby's restore_command does not read {folder}")
    timeline, redo, seg_size = control(pgdata)
    bases = base_starts(backups, seg_size)
    segments, junk, kept_other = {}, [], 0
    for entry in os.scandir(folder):
        m = SEGMENT.match(entry.name)
        if m and entry.is_file(follow_symlinks=False):
            if int(m.group(1), 16) == timeline:
                segments[seg_number(m.group(2), m.group(3), seg_size)] = entry
            else:
                kept_other += 1
        elif entry.is_dir(follow_symlinks=False) and not entry.name.startswith(OWN_WORK):
            inside = list(os.scandir(entry.path))
            if all(x.is_file(follow_symlinks=False) and x.stat(follow_symlinks=False).st_size == 0
                   for x in inside):
                junk.append(entry)
            else:
                kept_other += 1
        else:
            kept_other += 1
    keep_from = redo
    served = []
    for name, tl, start in bases:
        if tl == timeline and start in segments:
            keep_from = min(keep_from, start)
            served.append(name)
    drop = sorted(n for n in segments if n < keep_from)
    size = sum(segments[n].stat(follow_symlinks=False).st_size for n in drop)
    return {"folder": str(folder), "timeline": timeline, "redo_segment": redo,
            "keep_from_segment": keep_from, "bases_served": served,
            "bases_not_servable": [n for n, _, _ in bases if n not in served],
            "segments": len(segments), "drop": len(drop), "drop_bytes": size,
            "drop_first": segments[drop[0]].name if drop else None,
            "drop_last": segments[drop[-1]].name if drop else None,
            "kept_other": kept_other, "junk_folders": [ascii(j.name) for j in junk],
            "_drop": [segments[n].path for n in drop], "_junk": [j.path for j in junk]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dir", default=str(HOME / "plx-ai/walarch"))
    ap.add_argument("--pgdata", default=str(HOME / "plx-ai/pgdata"))
    ap.add_argument("--backups", default=str(HOME / "plx-backup"))
    a = ap.parse_args(argv)
    folder = Path(a.dir)
    if not folder.is_dir():
        print(json.dumps({"skipped": f"no folder {folder}"}))
        return 0
    try:
        found = plan(folder, Path(a.pgdata), Path(a.backups))
    except Refused as exc:
        if "no standby here" in str(exc):
            print(json.dumps({"skipped": str(exc)}))
            return 0
        print(json.dumps({"refused": str(exc)}))
        return 3
    drop, junk = found.pop("_drop"), found.pop("_junk")
    found["applied"] = bool(a.apply)
    if a.apply:
        gone = 0
        for path in drop:
            try:
                os.unlink(path)
                gone += 1
            except FileNotFoundError:
                pass
        for path in junk:
            shutil.rmtree(path)
        found["deleted"] = gone
    print(json.dumps(found, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
