"""The dense walk's indexes on the raw NVMe: tablespace ``plx_fast`` (decision
the dense-full search record on branch fix/dense-full-1218, fast-tablespace option; owner call 12-18).

Why. Postgres lives on the ZFS pool ``plx``, whose one vdev is a file (``/data/zfs/plx.img``)
on a loop device over the /data NVMe. Under the day's background reads the loop device runs at
~95-98% and a cold 8 KB read costs 0.5-0.9 ms through it; the NVMe itself answers in ~0.08 ms.
A full reader's meaning search walks the bit-HNSW index of each big kind (~8.5k index pages
plus ~1.4k of ``chunks_sha_perm``, all cold), so it took 4-10 s a walk and missed its 8 s
limit. These indexes are moved to an ext4 directory on the same NVMe, outside ZFS and the
loop device: Postgres reads them through the page cache.

What moves (``walk_indexes``): every partition of the bit-HNSW index ``PARENT`` (the dense
list's candidate walk), ``chunks_sha_perm`` (its permission check) and ``chunk_bits_slice``
(a restricted reader's slice). Each moves by ``REINDEX (TABLESPACE ..) INDEX CONCURRENTLY``
(``maintenance._reindex_one``): readers and writers go on, the new copy is built beside the
old and swapped in, one index at a time, under the WAL budget and the /data disk floor. The
partitioned parent is then set to the tablespace, so a new kind's index is made there too.
``back`` is the undo: the same moves to ``pg_default``, then the tablespace dropped.

Where. ``LOCATION`` must be the same path on the box and on every hot standby that replays
the box's WAL (a ``CREATE TABLESPACE`` whose directory a standby lacks stops its replay).
The standby user cannot create /data on the Sparks, so the path is under /data2/pgtmp, which
the standby sees as its own (s7d3d: a private /data2/pgtmp, ``~/plx-ai/pgtmp-ns``, in its
namespace); on the box that path is a symlink to an ext4 directory on the /data NVMe
(``docs/fast-tablespace.md``: the one-time setup). ``create`` checks both before it runs:
the box's directory (Postgres-owned, 0700, on a disk other than the data directory's) and,
over ssh, the directory as the recovery process of the standby of every physical replication
slot (``plx_<host>``) sees it; an unknown slot or a check that cannot run refuses.

    python3 -m operating.pg.fast_space status
    python3 -m operating.pg.fast_space create
    python3 -m operating.pg.fast_space move [--min-mb 64] [--max-load 80] [--lock-wait-s 1800]
    python3 -m operating.pg.fast_space back      # the undo, then:
    python3 -m operating.pg.fast_space drop      # the empty tablespace
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import shlex
import subprocess
import sys
from typing import Any, Sequence

TABLESPACE = "plx_fast"
LOCATION = os.environ.get("PLX_PG_FAST_LOCATION", "/data2/pgtmp/plx_fast")
PARENT = "search.chunk_vectors_bq"
OTHERS = ("search.chunks_sha_perm", "search.chunk_bits_slice")
SSH_CONFIG = os.environ.get("PLX_SPARK_SSH_CONFIG", "/data/plx-state/ts-petra/ssh_config")
_SLOT = re.compile(r"plx_([a-z0-9][a-z0-9-]{0,30})")
_PATH = re.compile(r"/[A-Za-z0-9_./-]{1,200}")


def walk_indexes(conn: Any) -> list[tuple[str, int, str]]:
    """``(index, bytes, tablespace)`` of every index the dense walk reads, largest first.
    A missing parent or index refuses (the set is never silently smaller)."""
    from operating.pg.maintenance import _tablespace_of
    for name in (PARENT, *OTHERS):
        if conn.execute("SELECT to_regclass(%s) IS NULL", (name,)).fetchone()[0]:
            raise LookupError(f"fast_space_missing_index: {name}")
    parts = [r[0] for r in conn.execute(
        "WITH RECURSIVE p(oid) AS (SELECT %s::regclass::oid UNION ALL SELECT i.inhrelid "
        "FROM pg_inherits i JOIN p ON i.inhparent = p.oid) "
        "SELECT n.nspname || '.' || c.relname FROM p JOIN pg_class c ON c.oid = p.oid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind = 'i'",
        (PARENT,)).fetchall()]
    out = []
    for name in (*parts, *OTHERS):
        size = int(conn.execute("SELECT pg_relation_size(%s::regclass)", (name,)).fetchone()[0])
        out.append((name, size, _tablespace_of(conn, name)))
    return sorted(out, key=lambda x: -x[1])


def standby_hosts(conn: Any) -> list[str]:
    """The host of every physical replication slot (``plx_<host>``, the standbys' naming,
    ``deploy/spark/standby_wal_ship_cutover.sh``). A slot named otherwise refuses: its
    standby could not be checked."""
    hosts = []
    for (slot,) in conn.execute("SELECT slot_name FROM pg_replication_slots "
                                "WHERE slot_type = 'physical' ORDER BY 1").fetchall():
        m = _SLOT.fullmatch(slot)
        if not m:
            raise RuntimeError(f"fast_space_unknown_slot: {slot} (its standby's directory "
                               "cannot be checked)")
        hosts.append(m[1])
    return hosts


def _mount_of(path: str) -> tuple[str, str, str]:
    """``(mount point, filesystem type, source)`` of the mount ``path`` is on (the longest
    mount point that is a prefix of its real path), from /proc/self/mountinfo: no access
    to the path's own directory is needed (the data directory is postgres' alone)."""
    real = os.path.realpath(path)
    best = ("", "", "")
    with open("/proc/self/mountinfo", encoding="utf-8") as f:
        for line in f:
            left, _, right = line.partition(" - ")
            point = left.split()[4].replace("\\040", " ")
            fstype, source = (right.split() + ["", ""])[:2]
            if (real == point or real.startswith(point.rstrip("/") + "/")) \
                    and len(point) >= len(best[0]):
                best = (point, fstype, source)
    return best


def box_problem(location: str = LOCATION, data_dir: str | None = None) -> str | None:
    """Why the box's directory is not ready, or None: it must exist (through the symlink),
    be the ``postgres`` user's, 0700, and on another mount than the data directory (the
    point of the move)."""
    if not _PATH.fullmatch(location):
        return f"box_dir_bad_path: {location!r}"
    try:
        st = os.stat(location)
    except OSError as error:
        return f"box_dir_missing: {location}: {error.strerror}"
    if not os.path.isdir(location):
        return f"box_dir_not_a_directory: {location}"
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    if owner != "postgres" or (st.st_mode & 0o777) != 0o700:
        return f"box_dir_owner_or_mode: {location} is {owner} {oct(st.st_mode & 0o777)}"
    if data_dir is not None and _mount_of(location)[0] == _mount_of(data_dir)[0]:
        return f"box_dir_same_mount: {location} is on the data directory's mount"
    return None


def standby_probe(location: str) -> str:
    """The shell probe run on a standby's host: every recovery (``startup``) process of the
    user sees ``location`` as a directory it owns, through its OWN root (``/proc/<pid>/root``:
    s7d3d's standby runs in a namespace with a private /data2/pgtmp, ``~/plx-ai/bin/pg-ns.sh``;
    12-18 the host path existed, the namespace's did not, and replay stopped). Exit 0 all see
    it, 1 one does not, 3 no recovery process runs (nothing to check: refused)."""
    q = shlex.quote(location)
    return (f'n=0; for p in $(pgrep -u "$(id -u)" -f "^postgres: startup"); do n=$((n+1)); '
            f'test -d "/proc/$p/root"{q} -a -O "/proc/$p/root"{q} || exit 1; done; '
            '[ "$n" -gt 0 ] || exit 3')


def standby_problem(host: str, location: str = LOCATION) -> str | None:
    """Why ``host``'s standby cannot replay the tablespace's creation, or None (fail closed:
    a check that cannot run is a problem)."""
    try:
        run = subprocess.run(["ssh", "-F", SSH_CONFIG, "-o", "BatchMode=yes",
                              "-o", "ConnectTimeout=20", host, standby_probe(location)],
                             capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"standby_unchecked: {host}: {type(error).__name__}"
    if run.returncode == 0:
        return None
    if run.returncode == 1:
        return (f"standby_dir_missing: {host}:{location} as its recovery process sees it "
                "(make it there, as the standby's user, 0700)")
    if run.returncode == 3:
        return f"standby_unchecked: {host}: no recovery process runs"
    return f"standby_unchecked: {host}: ssh exit {run.returncode}: {run.stderr.strip()[-200:]}"


def status(conn: Any) -> dict[str, Any]:
    row = conn.execute("SELECT pg_tablespace_location(oid) FROM pg_tablespace "
                       "WHERE spcname = %s", (TABLESPACE,)).fetchone()
    return {"tablespace": TABLESPACE, "exists": row is not None,
            "location": row[0] if row else LOCATION,
            "indexes": [{"index": n, "mb": b >> 20, "tablespace": t}
                        for n, b, t in walk_indexes(conn)]}


def create(conn: Any) -> dict[str, Any]:
    """``CREATE TABLESPACE`` once the box's and every standby's directory is ready; an
    existing one at the same location is left (idempotent), at another refuses."""
    row = conn.execute("SELECT pg_tablespace_location(oid) FROM pg_tablespace "
                       "WHERE spcname = %s", (TABLESPACE,)).fetchone()
    if row is not None:
        if row[0] != LOCATION:
            raise RuntimeError(f"fast_space_elsewhere: {TABLESPACE} is at {row[0]}, "
                               f"not {LOCATION}")
        return {"created": False, "location": row[0]}
    data_dir = conn.execute("SHOW data_directory").fetchone()[0]
    problems = [p for p in [box_problem(LOCATION, data_dir)] if p]
    mount = _mount_of(LOCATION)
    hosts = standby_hosts(conn)
    problems += [p for p in (standby_problem(h) for h in hosts) if p]
    if problems:
        raise RuntimeError("fast_space_not_ready: " + "; ".join(problems))
    conn.execute(f"CREATE TABLESPACE {TABLESPACE} OWNER postgres LOCATION "
                 f"'{LOCATION}'")
    return {"created": True, "location": LOCATION, "real": os.path.realpath(LOCATION),
            "mount": {"point": mount[0], "type": mount[1], "source": mount[2]},
            "standbys_checked": hosts}


def drop(conn: Any) -> dict[str, Any]:
    """The tablespace dropped once nothing is in it (``back`` first)."""
    left = [n for n, _, t in walk_indexes(conn) if t == TABLESPACE]
    if left:
        raise RuntimeError(f"fast_space_not_empty: {', '.join(left)} (run back first)")
    conn.execute(f"ALTER INDEX {PARENT} SET TABLESPACE pg_default")
    conn.execute(f"DROP TABLESPACE IF EXISTS {TABLESPACE}")
    return {"dropped": TABLESPACE}


def moves(conn: Any, target: str = TABLESPACE, *, min_mb: float = 0.0,
          max_load: float = 24.0, lock_wait_s: int = 120, floor_gb: float = 60.0,
          disk_path: str = "/data", free_gb: Any = None, say: Any = None) -> dict[str, Any]:
    """Every walk index (``walk_indexes``) not yet in ``target`` moved there, the largest
    first, one at a time (``min_mb``: smaller ones stay; they live in shared_buffers anyway),
    then the partitioned parent set (metadata only: where a new kind's index is made).
    ``target`` ``pg_default`` is the undo (``back``). Each move is
    ``maintenance._reindex_one(tablespace=)``: it waits for older snapshots, the load line
    ``max_load`` and the WAL budget; a move to ``plx_fast`` starts only while ``disk_path``
    keeps ``floor_gb`` free after the copy. Refuses while another index or table rebuild runs.

    Not a chunked job on purpose: a chunked checkpoint is a row of ``ontology.load_state``,
    which the traverse facts' fold reads as a load since their version, so every checkpoint
    made the delta follower read every fact of link_rows in full (12-18: 50 min, one snapshot,
    after each index moved). An index already in place is skipped, so a rerun resumes."""
    from operating.pg import maintenance as mt
    say = say or (lambda row: print(json.dumps(row), flush=True))
    free_gb = free_gb or (lambda path: __import__("shutil").disk_usage(path).free / 1024 ** 3)
    if target != "pg_default" and conn.execute(
            "SELECT 1 FROM pg_tablespace WHERE spcname = %s", (target,)).fetchone() is None:
        raise LookupError(f"fast_space_no_tablespace: {target} (run create first)")
    busy = conn.execute(
        "SELECT pid, command FROM pg_stat_progress_create_index UNION ALL "
        "SELECT pid, command FROM pg_stat_progress_cluster").fetchall()
    if busy:   # one heavy index or table rebuild at a time
        raise RuntimeError("fast_space_busy: " + ", ".join(f"{c} (pid {p})" for p, c in busy))
    picked = [(n, b) for n, b, t in walk_indexes(conn)
              if t != target and b >= min_mb * 1024 * 1024]
    out: dict[str, Any] = {"target": target, "moved": [], "left": [n for n, _ in picked]}
    for index, size in picked:
        if target != "pg_default":
            free = free_gb(disk_path)
            if free - size / 1024 ** 3 < floor_gb:
                out["stopped"] = (f"disk_floor: {disk_path} {free:.1f} GiB free, {index} needs "
                                  f"{size / 1024 ** 3:.1f}, floor {floor_gb:g}")
                say(out)
                return out
        got = mt._reindex_one(conn, index, 101.0, int(lock_wait_s), float(max_load),
                              float(mt.REINDEX_LOAD_WAIT_S), tablespace=target)
        say({"index": index, **got})
        out["moved"].append(index)
        out["left"].remove(index)
    conn.execute(f"ALTER INDEX {PARENT} SET TABLESPACE {target}")
    out["parent"] = target
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.pg.fast_space")
    ap.add_argument("command", choices=("status", "create", "move", "back", "drop"))
    ap.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "dbname=plx"))
    ap.add_argument("--min-mb", type=float, default=0.0)
    ap.add_argument("--max-load", type=float, default=24.0)
    ap.add_argument("--lock-wait-s", type=int, default=120)
    ap.add_argument("--disk-floor-gb", type=float, default=60.0)
    ap.add_argument("--disk-path", default="/data")
    a = ap.parse_args(argv)
    import psycopg
    with psycopg.connect(a.dsn, autocommit=True, application_name="plx-fast-space") as conn:
        if a.command in ("move", "back"):
            out = moves(conn, TABLESPACE if a.command == "move" else "pg_default",
                        min_mb=a.min_mb, max_load=a.max_load, lock_wait_s=a.lock_wait_s,
                        floor_gb=a.disk_floor_gb, disk_path=a.disk_path)
        else:
            out = {"status": status, "create": create, "drop": drop}[a.command](conn)
    print(json.dumps(out, indent=1))
    return 1 if out.get("stopped") else 0


if __name__ == "__main__":
    sys.exit(main())
