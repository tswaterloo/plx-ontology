#!/usr/bin/env python3
"""Where the box's WAL comes from, per relation: every WAL byte is shipped to the s7d3d
standby off AWS ($0.09/GB, standby_wal_ship.py), so a writer is judged by the bytes it logs.

Reads the WAL archive sb4ec keeps (``~/plx-backup/wal-1122``, the cascade from s7d3d), on
sb4ec: nothing is copied off the box for it. ``scan`` puts this file on the archive host,
runs ``remote`` there (pg_waldump over each archived segment of the window, in parallel,
niced; one JSON line per segment back: bytes per relation file node, full-page-image bytes,
per resource manager) and names each node on the box (``pg_filenode_relation``; a table
swapped or dropped since reads ``gone``). Measurement only: reads the archive and the box's
catalog, writes nothing but the result file.

    wal_by_relation.py scan --since 2026-12-05T11:00Z --until 2026-12-05T15:00Z [--out F]
    wal_by_relation.py report F [--top 40]        (again, from a saved scan)

Each segment is placed in time by its archive file's mtime (the cascade adds seconds). A
segment pg_waldump cannot read is counted under ``errors``, never dropped silently.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

HOST = os.environ.get("PLX_WAL_ARCHIVE_HOST", "sb4ec")
ARCHIVE = os.environ.get("PLX_WAL_ARCHIVE_DIR", "plx-backup/wal-1122")        # under its home
WALDUMP = os.environ.get("PLX_WAL_WALDUMP", "plx-ai/pg17/usr/lib/postgresql/17/bin/pg_waldump")
REMOTE = "plx-ai/run/wal_by_relation.py"
SSH_CONFIG = os.environ.get("PLX_SPARK_SSH_CONFIG", "/data/plx-state/ts-petra/ssh_config")
DSN = os.environ.get("PLX_PG_DSN", "dbname=plx")
SEGMENT = re.compile(r"^[0-9A-F]{24}\.lz4$")
RECORD = re.compile(r"^rmgr: (\S+)\s+len \(rec/tot\):\s*(\d+)/\s*(\d+),.*?desc: (\S+)(.*)$")
BLOCK = re.compile(r"blkref #\d+: rel (\d+)/(\d+)/(\d+)(?: fork (\w+))?")
SMALL = 65536   # per segment, relations under this are summed as "-small"


def tally(lines: Iterable[str]) -> dict[str, Any]:
    """pg_waldump's record lines -> bytes per relation key (``spc/db/node[/fork]``, the first
    block a record names; ``-<rmgr>`` for a record naming none), full-page-image bytes per
    key, bytes per resource manager, and bytes per relation and record kind (``kind``:
    ``<key> <rmgr>/<desc>``; 12-16 it showed 24% of the box's WAL was ``Heap/LOCK``: upserts
    locking rows they then left as they were). Lines that are not records are skipped."""
    rel: collections.Counter = collections.Counter()
    kind: collections.Counter = collections.Counter()
    fpi: collections.Counter = collections.Counter()
    rmgr: collections.Counter = collections.Counter()
    for line in lines:
        m = RECORD.match(line)
        if not m:
            continue
        rec, tot = int(m.group(2)), int(m.group(3))
        b = BLOCK.search(m.group(5))
        key = (f"{b.group(1)}/{b.group(2)}/{b.group(3)}" + (f"/{b.group(4)}" if b.group(4) else "")
               if b else f"-{m.group(1)}")
        rel[key] += tot
        kind[f"{key} {m.group(1)}/{m.group(4)}"] += tot
        rmgr[m.group(1)] += tot
        if "FPW" in m.group(5):
            fpi[key] += tot - rec
    small = sum(v for v in rel.values() if v < SMALL)
    out = {k: v for k, v in rel.items() if v >= SMALL}
    if small:
        out["-small"] = small
    kinds = {k: v for k, v in kind.items() if v >= SMALL}
    if len(kinds) < len(kind):
        kinds["-small -small"] = sum(v for v in kind.values() if v < SMALL)
    return {"rel": out, "fpi": {k: v for k, v in fpi.items() if v >= SMALL}, "rmgr": dict(rmgr),
            "kind": kinds}


def _one(item: tuple[str, float, str, str]) -> dict[str, Any]:
    name, mtime, archive, waldump = item
    seg = name[:24]
    with tempfile.TemporaryDirectory(prefix="walrel-") as d:
        raw = Path(d, seg)
        with open(raw, "wb") as f:
            unpacked = subprocess.run(["zstd", "-dcq", "--format=lz4", str(Path(archive, name))],
                                      stdout=f, stderr=subprocess.PIPE)
        if unpacked.returncode:
            return {"seg": seg, "mtime": mtime, "error": "unpack: " + unpacked.stderr.decode()[-200:]}
        proc = subprocess.Popen([waldump, "-p", d, seg, seg], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
        got = tally(proc.stdout or ())
        proc.wait()
    return {"seg": seg, "mtime": mtime, **got}


def remote(archive: str, since: float, until: float, workers: int, waldump: str) -> int:
    """On the archive host: one JSON line per segment archived in [since, until)."""
    from concurrent.futures import ProcessPoolExecutor
    archive, waldump = os.path.expanduser(archive), os.path.expanduser(waldump)
    items = sorted((n, os.path.getmtime(os.path.join(archive, n)), archive, waldump)
                   for n in os.listdir(archive) if SEGMENT.match(n))
    items = [i for i in items if since <= i[1] < until]
    print(json.dumps({"segments": len(items)}), flush=True)
    with ProcessPoolExecutor(max(1, workers)) as ex:  # parent-watch: runs alone on the archive Spark over ssh (no repo there); workers end with the with-block and the ssh session
        for res in ex.map(_one, items, chunksize=4):
            print(json.dumps(res), flush=True)
    return 0


def summarize(lines: Iterable[str]) -> dict[str, Any]:
    """Scan lines -> totals per key and per hour (UTC), segments read and errors."""
    rel: collections.Counter = collections.Counter()
    fpi: collections.Counter = collections.Counter()
    kind: collections.Counter = collections.Counter()
    hours: collections.Counter = collections.Counter()
    segs, errors, expected = 0, 0, None
    for line in lines:
        d = json.loads(line)
        if "segments" in d and "seg" not in d:
            expected = d["segments"]
            continue
        if "error" in d:
            errors += 1
            continue
        segs += 1
        rel.update(d["rel"])
        fpi.update(d["fpi"])
        kind.update(d.get("kind") or {})   # a scan saved before 12-16 has none
        hours[dt.datetime.fromtimestamp(d["mtime"], dt.timezone.utc).strftime("%m-%d %H")] += \
            sum(d["rel"].values())
    return {"expected": expected, "segments": segs, "errors": errors, "rel": rel, "fpi": fpi,
            "kind": kind,
            "hours": hours, "bytes": sum(rel.values()), "fpi_bytes": sum(fpi.values())}


def names(keys: Iterable[str], dsn: str = DSN) -> dict[str, str]:
    """Relation name of each ``spc/db/node`` key in the box's catalog (``gone``: swapped or
    dropped since; another database's node: ``db<oid>``)."""
    import psycopg
    out: dict[str, str] = {}
    with psycopg.connect(dsn, autocommit=True) as c:
        here = str(c.execute("SELECT oid FROM pg_database WHERE datname = current_database()")
                   .fetchone()[0])
        for k in keys:
            if k.startswith("-"):
                out[k] = k
                continue
            spc, db, node = k.split("/")[:3]
            if db != here:
                out[k] = f"db{db}"
                continue
            got = c.execute("SELECT pg_filenode_relation(%s, %s)::text",
                            (0 if spc == "1663" else int(spc), int(node))).fetchone()[0]
            out[k] = got or "gone"
    return out


def report(s: Mapping[str, Any], named: Mapping[str, str], top: int = 40) -> str:
    hrs = max(1, len(s["hours"]))
    lines = [f"{s['segments']} of {s['expected']} segments read ({s['errors']} unreadable), "
             f"{s['bytes'] / 1e9:.2f} GB of WAL over {hrs} h, {s['fpi_bytes'] / 1e9:.2f} GB of it "
             f"full-page images; per day at this rate {s['bytes'] / 1e9 * 24 / hrs:.1f} GB"]
    for k, v in s["rel"].most_common(top):
        lines.append(f"{v / 1e6:9.0f} MB  fpi {s['fpi'].get(k, 0) / 1e6:7.0f}  {named.get(k, k)}")
    if s.get("kind"):
        lines.append("by relation and record kind:")
        for k, v in s["kind"].most_common(top):
            key, _, what = k.partition(" ")
            lines.append(f"{v / 1e6:9.0f} MB  {what:28s} {named.get(key, key)}")
    lines.append("per hour (UTC): " + ", ".join(f"{h} {v / 1e9:.1f}" for h, v in
                                                 sorted(s["hours"].items())))
    return "\n".join(lines)


def _epoch(text: str) -> float:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("scan")
    sc.add_argument("--since", required=True)
    sc.add_argument("--until", required=True)
    sc.add_argument("--workers", type=int, default=8)
    sc.add_argument("--out", default=None)
    sc.add_argument("--top", type=int, default=40)
    rp = sub.add_parser("report")
    rp.add_argument("file")
    rp.add_argument("--top", type=int, default=40)
    rm = sub.add_parser("remote")
    rm.add_argument("archive")
    rm.add_argument("since", type=float)
    rm.add_argument("until", type=float)
    rm.add_argument("workers", type=int)
    rm.add_argument("waldump")
    a = ap.parse_args(argv)
    if a.cmd == "remote":
        return remote(a.archive, a.since, a.until, a.workers, a.waldump)
    if a.cmd == "report":
        lines = Path(a.file).read_text().splitlines()
    else:
        ssh = ["ssh", "-F", SSH_CONFIG, "-o", "BatchMode=yes", HOST]
        body = Path(__file__).read_bytes()
        put = subprocess.run(ssh + [f'mkdir -p "$(dirname ~/{REMOTE})" && cat > ~/{REMOTE}'],
                             input=body, capture_output=True, timeout=120)
        if put.returncode:
            print(f"wal_by_relation: cannot put the scanner on {HOST}: "
                  f"{put.stderr.decode()[-300:]}", file=sys.stderr)
            return 2
        cmd = " ".join(shlex.quote(x) for x in (
            "nice", "-n", "15", "python3", "-I", f"{REMOTE}", "remote", ARCHIVE,
            str(_epoch(a.since)), str(_epoch(a.until)), str(a.workers), WALDUMP))
        run = subprocess.run(ssh + [f"cd && {cmd}"], capture_output=True, text=True,
                             timeout=6 * 3600)
        if run.returncode:
            print(f"wal_by_relation: scan failed: {run.stderr[-400:]}", file=sys.stderr)
            return 1
        lines = run.stdout.splitlines()
        if a.out:
            Path(a.out).write_text(run.stdout)
    s = summarize(lines)
    keys = {k for k, _ in s["rel"].most_common(a.top)} | {
        k.partition(" ")[0] for k, _ in s["kind"].most_common(a.top)}
    print(report(s, names(sorted(keys)), a.top))
    return 1 if s["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
