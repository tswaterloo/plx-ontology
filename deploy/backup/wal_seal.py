"""The off-box WAL archive, sealed: pg_receivewal writes into a RAM spool, this seals each
finished file into the archive on disk and removes the plain one, so no WAL byte is ever
written to the archive host's disk in clear (data class ``backup``, operating/crypto/
filestream.py; the recipient's public key seals, only the backup KMS key opens).

    python3 wal_seal.py seal-loop --spool /dev/shm/plx-wal-spool --archive ~/plx-backup/wal-sealed \
        --recipient ~/.config/plx/backup-recipient.json [--once] [--interval 5]
    python3 wal_seal.py restore %f %p --archive DIR --recipient R   # restore_command
    python3 wal_seal.py status --spool DIR --archive DIR             # JSON; exit 1 on a gap/backlog
    python3 wal_seal.py prune-plan --sealed-archive DIR --plain PATH... # what may be deleted, never deletes

Runs on a Spark from an installed copy beside ``filestream.py`` (``python3 -I``: nothing of the
repo is imported), or from the repo. The unit pair is deploy/backup/spark/plx-wal-receive-sealed
.service (pg_receivewal into the spool) and plx-wal-seal.service (this loop).

What it seals: files pg_receivewal finishes in the spool: WAL segments (24 hex digits, plain or
``.lz4``/``.gz``/``.zst`` with --compress) and timeline history files (``<8 hex>.history``).
``.partial`` files are the segment being written and are left alone. Any other file is never
sealed, never deleted, and is reported (``unexpected``; the status exits 1): nothing in the spool
disappears on a guess. Each sealed file is labelled ``wal/<name>`` (it opens only as itself),
written beside as ``.sealing``, fsynced, renamed, the directory fsynced, and only then the
plain file is removed. A crash between the rename and the removal leaves both; the next pass
seals the plain file again over the same name (the same bytes), so a pass is idempotent.

A spool on tmpfs loses a finished-but-unsealed segment on a reboot. It is NOT fetched again:
pg_receivewal acknowledged the flush to the spool, so the slot (``plx_sb4ec_archive``) has
moved past it. The loss is a gap of at most the seal interval, and ``status`` detects it (gaps
in the segment sequence per timeline, exit 1). The plain archive stays until a sealed base plus
gap-free sealed WAL is proven.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Iterable, Optional

_HERE = Path(__file__).resolve().parent
if (_HERE / "filestream.py").is_file():   # installed copy: filestream.py beside this file
    sys.path.insert(0, str(_HERE))
    import filestream as fs  # type: ignore[no-redef]
else:                                      # in the repo (deploy/backup): the library itself
    sys.path.insert(0, str(_HERE.parents[1]))
    from operating.crypto import filestream as fs

SEGMENT = re.compile(r"^([0-9A-F]{8})([0-9A-F]{8})([0-9A-F]{8})(\.lz4|\.gz|\.zst)?$")
HISTORY = re.compile(r"^[0-9A-F]{8}\.history$")
SEALED_SUFFIX = ".plxf"
# restore_command exit codes: 1 = not in the archive (PostgreSQL ends recovery or waits);
# BROKEN = in the archive but does not open: above 125, so PostgreSQL aborts recovery instead of
# taking a changed or cut segment as the end of the archive (a silent short restore).
RESTORE_MISSING, RESTORE_BROKEN = 1, 200
SEGMENTS_PER_XLOGID = 0x100000000 // (16 * 1024 * 1024)   # 16 MB segments (the box's size)


def _label(name: str) -> str:
    return f"wal/{name}"


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def classify(names: Iterable[str]) -> tuple[list[str], list[str], list[str]]:
    """(finished files to seal, in WAL order; partial files; unexpected names)."""
    ready, partial, unexpected = [], [], []
    for name in names:
        if name.endswith(".partial"):
            partial.append(name)
        elif SEGMENT.match(name) or HISTORY.match(name):
            ready.append(name)
        elif name.endswith(".sealing") or name.startswith("."):
            continue   # our own temp files and pg_receivewal's hidden ones
        else:
            unexpected.append(name)
    return sorted(ready), sorted(partial), sorted(unexpected)


def seal_pass(spool: Path, archive: Path, recipient) -> dict:
    """Seal every finished file of the spool into the archive, oldest first; return counts.
    A file that fails to seal stays in the spool (raised after the pass reports it)."""
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    ready, partial, unexpected = classify(os.listdir(spool))
    sealed, failed = [], []
    for name in ready:
        src, dst = spool / name, archive / (name + SEALED_SUFFIX)
        try:
            fs.seal_file(src, dst, recipient, _label(name))
            _fsync_dir(archive)
            src.unlink()
            sealed.append(name)
        except (OSError, fs.SealedFileError) as exc:
            failed.append(f"{name}:{type(exc).__name__}")
            break   # keep WAL order: never seal a later file past one that failed
    return {"sealed": len(sealed), "last": sealed[-1] if sealed else None, "failed": failed,
            "partial": partial, "unexpected": unexpected}


def restore(name: str, dest: Path, archive: Path, recipient) -> int:
    """restore_command: 0 with ``dest`` holding the opened file; ``RESTORE_MISSING`` when the
    archive does not have it; ``RESTORE_BROKEN`` when it exists but does not open (the server
    aborts recovery: a failed restore, never a missing file)."""
    if not (SEGMENT.match(name) or HISTORY.match(name) or name.endswith(".partial")):
        return RESTORE_MISSING
    for stored in (name, name + ".lz4", name + ".zst", name + ".gz"):
        src = archive / (stored + SEALED_SUFFIX)
        if src.is_file():
            break
    else:
        return RESTORE_MISSING
    part = dest.with_name(dest.name + ".opening")
    try:
        with open(src, "rb") as handle, open(part, "wb") as out:
            fs.open_stream(handle, out.write, recipient, _label(stored))
        if stored == name:
            os.replace(part, dest)
        else:
            _decompress(part, dest, stored.rsplit(".", 1)[1])
    except (fs.SealedFileError, OSError, subprocess.CalledProcessError) as exc:
        print(f"wal_seal restore {name}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return RESTORE_BROKEN
    finally:
        part.unlink(missing_ok=True)
    return 0


def _decompress(src: Path, dest: Path, kind: str) -> None:
    tool = {"lz4": ["lz4", "-q", "-d", "-c"], "zst": ["zstd", "-q", "-d", "-c"],
            "gz": ["gzip", "-d", "-c"]}[kind]
    tmp = dest.with_name(dest.name + ".plain")
    with open(tmp, "wb") as out:
        subprocess.run([*tool, str(src)], stdout=out, check=True)
    os.replace(tmp, dest)


def _segno(name: str) -> Optional[tuple[int, int]]:
    m = SEGMENT.match(name[:-len(SEALED_SUFFIX)] if name.endswith(SEALED_SUFFIX) else name)
    if not m:
        return None
    tli, log, seg = (int(g, 16) for g in m.groups()[:3])
    return tli, log * SEGMENTS_PER_XLOGID + seg


def gaps(names: Iterable[str]) -> list[str]:
    """Missing segments between the first and last sealed segment of each timeline."""
    by_tli: dict[int, list[int]] = {}
    for name in names:
        got = _segno(name)
        if got:
            by_tli.setdefault(got[0], []).append(got[1])
    out = []
    for tli, numbers in sorted(by_tli.items()):
        numbers.sort()
        for a, b in zip(numbers, numbers[1:]):
            if b - a > 1:
                out.append(f"tli{tli}:{a + 1}..{b - 1}")
    return out


def status(spool: Path, archive: Path, max_backlog: int = 8) -> tuple[int, dict]:
    ready, partial, unexpected = classify(os.listdir(spool)) if spool.is_dir() else ([], [], [])
    sealed = sorted(n for n in os.listdir(archive) if n.endswith(SEALED_SUFFIX)) \
        if archive.is_dir() else []
    out = {"spool_ready": len(ready), "spool_partial": len(partial), "unexpected": unexpected,
           "sealed": len(sealed), "newest_sealed": sealed[-1] if sealed else None,
           "gaps": gaps(sealed)}
    bad = bool(unexpected or out["gaps"] or len(ready) > max_backlog)
    return (1 if bad else 0), out


def prune_plan(sealed_archive: Path, plain: list[Path], base_ok: Optional[Path]) -> dict:
    """What may be deleted once a sealed base backup exists whose restore test passed
    (``base_ok``: its ``.log`` with a ``done`` line and a ``restore_ok`` line), and the sealed
    archive holds every segment from that base on. Never deletes: prints the plan and the
    commands."""
    blockers = []
    if base_ok is None or not base_ok.is_dir():
        blockers.append("no_sealed_base_backup")
    else:
        log = base_ok.with_name(base_ok.name + ".log")
        lines = log.read_text().splitlines() if log.is_file() else []
        if "done" not in lines:
            blockers.append("sealed_base_not_done")
        if not any(line.startswith("restore_ok") for line in lines):
            blockers.append("sealed_base_restore_not_passed")
    names = os.listdir(sealed_archive) if sealed_archive.is_dir() else []
    if gaps(names):
        blockers.append("sealed_archive_has_gaps")
    items = []
    for path in plain:
        if not path.exists():
            continue
        size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.is_dir() \
            else path.stat().st_size
        items.append({"path": str(path), "bytes": size})
    return {"may_delete": not blockers, "blockers": blockers, "items": items,
            "bytes": sum(i["bytes"] for i in items),
            "commands": [f"rm -rf -- {i['path']}" for i in items] + ["sudo fstrim -v /"]}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="wal_seal")
    sub = parser.add_subparsers(dest="cmd", required=True)
    loop = sub.add_parser("seal-loop")
    loop.add_argument("--spool", required=True, type=Path)
    loop.add_argument("--archive", required=True, type=Path)
    loop.add_argument("--recipient", required=True)
    loop.add_argument("--once", action="store_true")
    loop.add_argument("--interval", type=float, default=5.0)
    rest = sub.add_parser("restore")
    rest.add_argument("name")
    rest.add_argument("dest", type=Path)
    rest.add_argument("--archive", required=True, type=Path)
    rest.add_argument("--recipient", required=True)
    stat = sub.add_parser("status")
    stat.add_argument("--spool", required=True, type=Path)
    stat.add_argument("--archive", required=True, type=Path)
    prune = sub.add_parser("prune-plan")
    prune.add_argument("--sealed-archive", required=True, type=Path)
    prune.add_argument("--sealed-base", type=Path)
    prune.add_argument("--plain", nargs="+", type=Path, default=[])
    args = parser.parse_args(argv)
    if args.cmd == "restore":
        try:
            recipient = fs.load_recipient(args.recipient)
        except (fs.SealedFileError, OSError) as exc:   # never "not found": the server must abort
            print(f"wal_seal restore {args.name}: recipient: {type(exc).__name__}: {exc}", file=sys.stderr)
            return RESTORE_BROKEN
        return restore(args.name, args.dest, args.archive, recipient)
    if args.cmd == "status":
        code, out = status(args.spool, args.archive)
        print(json.dumps(out, sort_keys=True))
        return code
    if args.cmd == "prune-plan":
        print(json.dumps(prune_plan(args.sealed_archive, args.plain, args.sealed_base),
                         indent=1, sort_keys=True))
        return 0
    recipient = fs.load_recipient(args.recipient)
    while True:
        out = seal_pass(args.spool, args.archive, recipient)
        if out["sealed"] or out["failed"] or out["unexpected"]:
            print(json.dumps(out, sort_keys=True), flush=True)
        if out["failed"]:
            return 1   # systemd restarts the loop and the alarm sees the failed unit
        if args.once:
            return 1 if out["unexpected"] else 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
