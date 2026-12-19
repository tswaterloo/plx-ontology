"""The reliability alarms' slow checks (``operating.ops_alarms``, split out for size): the
disk and database growth forecast, Postgres health and dependency drift. Re-exported by
``ops_alarms``."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any, Callable, Mapping, Optional, Sequence

from . import ops_health
from .ops_health import Check, _check, _minutes
from operating.prose_style import some_of

if TYPE_CHECKING:
    from .ops_alarms import Probes  # noqa: F401


# ---- slow checks: growth forecast, Postgres health, dependency drift ---------------------
# Sampled at most every ``*_EVERY_MINUTES`` (their result is kept in the alarm state and
# re-reported each pass in between), small reads only.

# The days-left alarm (owner 12-15): a disk's days left at the rate of its last
# ``GROWTH_WINDOW_DAYS`` (3) days of samples; the same window names the growers. A week's
# rate hid a disk losing 20-34 GB a day behind the cleanups of the days before.
GROWTH_EVERY_MINUTES, GROWTH_KEEP_DAYS, GROWTH_WINDOW_DAYS = 55, 14, 3
GROWTH_MIN_SAMPLES, GROWTH_MIN_SPAN_HOURS = 6, 12
PG_HEALTH_EVERY_MINUTES = 60
DRIFT_EVERY_DAYS = 7
PG_DATA_ENV = "PLX_OPS_PG_DATA_DIR"
DISK_ENV = "PLX_OPS_DISK_PATH"   # the disk the growth forecast and free-space check read
FORECAST_TIERS = ((3, "critical"), (7, "high"))   # days left -> level; else warning
# The capacity plan (owner 12-13: the disks must last a year untouched): one point per UTC
# day and disk, the day's lowest free space (builds and copies swing a day by tens of GB;
# the lows are what is left), kept ``CAPACITY_KEEP_DAYS``; the rate is the slope of the
# completed days' lows over ``CAPACITY_WINDOW_DAYS`` and over ``CAPACITY_RECENT_DAYS``.
CAPACITY_KEEP_DAYS, CAPACITY_WINDOW_DAYS, CAPACITY_RECENT_DAYS = 400, 28, 7
CAPACITY_MIN_DAYS = 7
# "postgres": the disk of the data directory (``pg_disk``; the ZFS pool since 12-17)
CAPACITY_DISKS = ("/", "/data", "/data2", "postgres")
# Every other ZFS pool on the box is a disk of its own, "zfs:<pool>": its file vdev is
# preallocated, so the file system under it never sees what grows inside (12-18: the source
# mirror moved into the cold pool plx2 on /data2). Its floor is ``disk_floor.zfs_floor_bytes``.
ZFS_TARGET = "zfs:"


def targets_of(growth: Mapping[str, Any]) -> tuple[str, ...]:
    """The forecast and capacity targets: the fixed disks, then each pool kept in ``growth``."""
    return CAPACITY_DISKS + tuple(sorted(k for k in growth if k.startswith(ZFS_TARGET)))


def disk_usage(path: str) -> tuple[int, int]:
    """(used, free) bytes of the filesystem holding ``path``."""
    found = shutil.disk_usage(path)
    return found.used, found.free


# The Postgres forecast reads the disk its data directory is on, in bytes on that disk.
# 12-18: it read pg_database_size (logical bytes, counting the plx_data2 tablespace on /data2
# and every byte ZFS compresses ~2.3x away) against the free space of /data, while the data
# directory is the ZFS dataset plx/pg mounted below /data/pg (a directory only postgres may
# enter): "about 11 GB/day, 5 days left" while the pool had 311 GB available and grew
# ~1.3 GB/day on disk.
PG_DATA_DIR_SQL = "SELECT current_setting('data_directory')"
MOUNTINFO = "/proc/self/mountinfo"
# the unit's PATH has no sbin; the ZFS userland is installed to /usr/local/sbin
ZFS_PATH = "/usr/local/sbin:/usr/sbin:/sbin"


def mount_entry(path: str, mountinfo: str) -> tuple[str, str, str]:
    """(mount point, file system type, source) of the mount holding `path`, from the text
    of /proc/self/mountinfo: the longest mount point that is `path` or one of its parents.
    No stat of `path` (the data directory is readable by postgres only); the last mount
    over a point wins, as the kernel's does."""
    if not os.path.isabs(path):
        raise LookupError(f"not an absolute path: {path!r}")
    best: Optional[tuple[str, str, str]] = None
    target = os.path.normpath(path)
    for line in mountinfo.splitlines():
        head, sep, tail = line.partition(" - ")
        fields, rest = head.split(), tail.split()
        if not sep or len(fields) < 5 or len(rest) < 2:
            continue
        point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
        inside = point == "/" or target == point or target.startswith(point.rstrip("/") + "/")
        if inside and (best is None or len(point) >= len(best[0])):
            best = (point, rest[0], rest[1])
    if best is None:
        raise LookupError(f"no mount holds {path}")
    return best


def _zfs(argv: Sequence[str], run: Optional[Callable[[Sequence[str]], str]]) -> list[int]:
    """The numbers of one ``zfs``/``zpool ... -Hp -o`` line (exact bytes)."""
    if run is None:
        tool = shutil.which(argv[0], path=os.environ.get("PATH", "") + ":" + ZFS_PATH)
        if tool is None:
            raise FileNotFoundError(f"{argv[0]} not found")
        run = lambda a: subprocess.run([tool, *a[1:]], capture_output=True, text=True,  # noqa: E731
                                       timeout=20, check=True).stdout
    return [int(x) for x in run(argv).split()]


def pg_disk(dsn: str, environ: Mapping[str, str],
            run: Optional[Callable[[Sequence[str]], str]] = None,
            mountinfo: Optional[str] = None) -> dict[str, Any]:
    """{used, free, floor, where} in bytes on the disk that holds the Postgres data directory
    (``PLX_OPS_PG_DATA_DIR``, else the server's own ``data_directory``). On ZFS: ``used`` is
    the pool's allocated bytes (every dataset of the pool spends the same free space),
    ``free`` the dataset's available bytes, ``floor`` the pool's
    (``disk_floor.zfs_floor_bytes``); elsewhere the mount's own figures and floor. Raises
    when any of it cannot be read: a guessed disk is never sampled."""
    from operating.disk_floor import mount_floor_bytes, zfs_floor_bytes
    data_dir = environ.get(PG_DATA_ENV)
    if not data_dir:
        import psycopg  # optional
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            data_dir = str(conn.execute(PG_DATA_DIR_SQL).fetchone()[0])
    if mountinfo is None:
        mountinfo = Path(MOUNTINFO).read_text()
    point, fstype, source = mount_entry(data_dir, mountinfo)
    if fstype == "zfs":
        pool = source.split("/")[0]
        (free,) = _zfs(["zfs", "list", "-Hp", "-o", "available", source], run)
        size, alloc = _zfs(["zpool", "list", "-Hp", "-o", "size,allocated", pool], run)
        floor = zfs_floor_bytes(pool, size, environ)
        # one budget with the file system under a trimmed file vdev: the pool's own room above
        # its floor never counts more than that file system has above its floor
        capped, why = shared_free(free - floor, pool_backing_mounts(pool, run), environ)
        out = {"used": alloc, "free": capped + floor, "floor": floor,
               "where": f"ZFS {source} (pool {pool})", "pool": pool}
        if why:
            out["where"] += f"; {why}"
        return out
    found = shutil.disk_usage(point)
    return {"used": found.used, "free": found.free,
            "floor": mount_floor_bytes(point, environ), "where": point}


def pool_backing_mounts(pool: str, run: Optional[Callable[[Sequence[str]], str]] = None,
                        sys_block: str = "/sys/block") -> list[str]:
    """The mount points holding the files behind `pool`'s loop-device vdevs ([] for vdevs that
    are disks). Since 12-19 the pools' file vdevs are trimmed (``zpool trim``, autotrim): the
    space a pool does not use is a hole in its file, free on that file system, so the pool and
    the file system spend one budget."""
    if run is None:
        tool = shutil.which("zpool", path=os.environ.get("PATH", "") + ":" + ZFS_PATH)
        if tool is None:
            return []
        run = lambda a: subprocess.run([tool, *a[1:]], capture_output=True, text=True,  # noqa: E731
                                       timeout=20, check=True).stdout
    mounts: list[str] = []
    for line in run(["zpool", "list", "-v", "-H", "-P", pool]).splitlines():
        # `-H` output puts each vdev on a tab-indented line: the first field after whitespace
        fields = line.split()
        dev = fields[0] if fields else ""
        if not dev.startswith("/dev/loop"):
            continue
        try:
            backing = Path(sys_block, dev.rsplit("/", 1)[1], "loop", "backing_file").read_text().strip()
        except OSError:
            continue
        point = mount_entry(backing, Path(MOUNTINFO).read_text())[0]
        if point not in mounts:
            mounts.append(point)
    return mounts


def shared_free(free: int, mounts: Sequence[str], environ: Mapping[str, str],
                usage: Callable[[str], tuple[int, int]] = lambda m: disk_usage(m)) -> tuple[int, str]:
    """A pool's free bytes capped by what each file system holding its vdev files has above
    its own floor (the one floor table, ``disk_floor``): a trimmed file vdev grows into that
    file system, which other files fill too. Returns (free, what capped it or "")."""
    from operating.disk_floor import mount_floor_bytes
    best, why = free, ""
    for point in mounts:
        room = usage(point)[1] - mount_floor_bytes(point, environ)
        if room < best:
            best, why = max(room, 0), f"shares {point}: {room / 1024 ** 3:,.0f} GB above its floor"
    return best, why


def zfs_pools(run: Optional[Callable[[Sequence[str]], str]] = None) -> dict[str, tuple[int, int, int]]:
    """{pool: (size, allocated, free)} in bytes of every imported ZFS pool; {} on a host
    without the ZFS userland. A failing ``zpool`` raises (said in the pool forecasts)."""
    if run is None:
        tool = shutil.which("zpool", path=os.environ.get("PATH", "") + ":" + ZFS_PATH)
        if tool is None:
            return {}
        run = lambda a: subprocess.run([tool, *a[1:]], capture_output=True, text=True,  # noqa: E731
                                       timeout=20, check=True).stdout
    out: dict[str, tuple[int, int, int]] = {}
    for line in run(["zpool", "list", "-Hp", "-o", "name,size,allocated,free"]).splitlines():
        name, *numbers = line.split("\t")
        if name and len(numbers) == 3:
            size, alloc, free = (int(x) for x in numbers)
            out[name] = (size, alloc, free)
    return out


TABLES_EVERY_HOURS, TABLES_TOP, GROWERS_SHOWN = 6, 60, 3
# the largest tables and materialized views by their whole size (heap, indexes, TOAST): a
# catalog read, no table scanned
# only the tables stored in the data directory (pg_default): the Postgres forecast is that
# disk's, and a table in another tablespace (raw_store on /data2) grows another disk
PG_TABLES_SQL = """SELECT n.nspname || '.' || c.relname, pg_total_relation_size(c.oid)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND coalesce(nullif(c.reltablespace, 0),
               (SELECT dattablespace FROM pg_database WHERE datname = current_database()))
      = (SELECT oid FROM pg_tablespace WHERE spcname = 'pg_default')
ORDER BY 2 DESC LIMIT %s"""


def pg_table_sizes(dsn: str) -> dict[str, int]:
    import psycopg  # optional
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute("SET statement_timeout = '30s'")
        return {r[0]: int(r[1]) for r in conn.execute(PG_TABLES_SQL, (TABLES_TOP,))}


PG_HEALTH_SQL = {
    "xid_age": "SELECT max(age(datfrozenxid))::bigint FROM pg_database",
    # live rows as autovacuum counts them: the planner's reltuples, never below the
    # statistics' n_live_tup. Statistics are reset by a crash (12-10), after which
    # n_live_tup counts only rows written since and last_autovacuum is empty: 12-13
    # ontology.value_cells (745M rows) read as 1.46M dead of 2.0M live, "never vacuumed",
    # 0.2% dead and far under its own autovacuum threshold.
    "dead": """SELECT s.schemaname || '.' || s.relname, s.n_dead_tup,
                      greatest(s.n_live_tup, c.reltuples::bigint),
                      extract(epoch FROM now() - greatest(s.last_autovacuum, s.last_vacuum))
               FROM pg_stat_user_tables s JOIN pg_class c ON c.oid = s.relid
               WHERE s.n_dead_tup > 1000000
               ORDER BY s.n_dead_tup DESC LIMIT 5""",
    "long_vacuum": """SELECT count(*) FROM pg_stat_activity
                      WHERE backend_type = 'autovacuum worker'
                        AND now() - xact_start > interval '6 hours'""",
}


def pg_health_probe(dsn: str) -> dict[str, Any]:
    """Wraparound age, the tables with the most dead rows (names and counts), autovacuum
    workers running over 6 h: three small reads of the statistics views."""
    import psycopg  # optional
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute("SET statement_timeout = '10s'")
        xid = conn.execute(PG_HEALTH_SQL["xid_age"]).fetchone()[0]
        dead = conn.execute(PG_HEALTH_SQL["dead"]).fetchall()
        long_vacuum = conn.execute(PG_HEALTH_SQL["long_vacuum"]).fetchone()[0]
    return {"xid_age": int(xid or 0), "long_vacuum": int(long_vacuum or 0),
            "dead": [{"table": r[0], "dead": int(r[1]), "live": int(r[2]),
                      "vacuum_age_hours": None if r[3] is None else round(float(r[3]) / 3600,
                                                                          1)}
                     for r in dead]}


DIRS_EVERY_HOURS, DIR_DEPTH, DIR_WALK_SECONDS = 6, 2, 150
DIR_ROOT = "/data"
# which directory under /data grew: the bytes (allocated blocks) under every directory
# ``DIR_DEPTH`` levels below /data (``/data/plx-state/usage``), one walk, no content read.
# /data/pg is unreadable here (its tables are named by ``pg_table_sizes``); a walk that
# does not finish in ``DIR_WALK_SECONDS`` is an unreadable read, said, never a short total.


def dir_sizes(root: str = DIR_ROOT, depth: int = DIR_DEPTH,
              seconds: float = DIR_WALK_SECONDS) -> dict[str, int]:
    """Allocated file blocks on this filesystem, charging shared files once.

    Worktrees share dependency files by hard link. Walk directories in a stable
    order so the same directory gets credit while the link set is unchanged.
    Never follow a bind mount into the backup or capture volume.
    """
    deadline = time.monotonic() + seconds
    totals: dict[str, int] = {}
    seen: set[tuple[int, int]] = set()
    device = os.stat(root).st_dev
    base = len(Path(root).parts)
    for here, dirs, files in os.walk(root, onerror=lambda _e: None):
        if time.monotonic() > deadline:
            raise TimeoutError(f"walk of {root} over {seconds:g} s")
        parts = Path(here).parts
        key = str(Path(*parts[:base + depth])) if len(parts) >= base + depth else None
        if key is None:
            key = here   # files directly in a shallower directory count under it
        for i, name in enumerate(files):
            if i % 1024 == 0 and time.monotonic() > deadline:
                raise TimeoutError(f"walk of {root} over {seconds:g} s")
            try:
                st = os.lstat(os.path.join(here, name))
            except OSError:
                continue
            if st.st_dev != device or not stat.S_ISREG(st.st_mode):
                continue
            if st.st_nlink > 1:
                identity = st.st_dev, st.st_ino
                if identity in seen:
                    continue
                seen.add(identity)
            totals[key] = totals.get(key, 0) + st.st_blocks * 512
        dirs[:] = sorted(d for d in dirs if not os.path.ismount(os.path.join(here, d)))
    return totals


def dir_sample(held: dict[str, Any], now: datetime, read: Callable[[], dict[str, int]]
               ) -> tuple[list[list[Any]], Optional[str]]:
    """``table_sample`` for directories: one ``[epoch, {dir: bytes}]`` sample every
    ``DIRS_EVERY_HOURS``; the biggest 60 kept."""
    series = [list(x) for x in held.get("dir_sizes") or ()]
    stamp = now.timestamp()
    error = None
    if not series or stamp - series[-1][0] >= DIRS_EVERY_HOURS * 3600:
        try:
            top = sorted(dict(read()).items(), key=lambda kv: -kv[1])[:TABLES_TOP]
            series.append([stamp, dict(top)])
        except Exception as exc:  # noqa: BLE001 - a failed walk adds no sample, said
            error = f"directory sizes unreadable ({type(exc).__name__})"
    keep = stamp - GROWTH_KEEP_DAYS * 86400
    return [x for x in series if x[0] >= keep], error


def _slope_per_day(points: Sequence[tuple[float, float]]) -> float:
    n = len(points)
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    var = sum((p[0] - mx) ** 2 for p in points)
    return 0.0 if var == 0 else sum((p[0] - mx) * (p[1] - my) for p in points) / var * 86400


def _typical_step_per_day(points: Sequence[tuple[float, float]]) -> float:
    """The median of the per-interval rates between consecutive samples (bytes a day): the
    disk's typical growth, which a one-off free inside the window (a cleanup, a repack) does
    not cancel. 12-15 live: /data's 3-day least-squares rate read 'not growing' after the
    12-13/14 cleanups freed ~110 GB, while it was adding ~24 GB a day."""
    import statistics
    rates = [(b[1] - a[1]) / (b[0] - a[0]) * 86400 for a, b in zip(points, points[1:])
             if b[0] > a[0]]
    return statistics.median(rates) if rates else 0.0


def growth_rate(points: Sequence[tuple[float, float]]) -> tuple[float, float, float]:
    """(rate, net, typical) bytes a day of a disk's used space over ``points``: ``net`` the
    least-squares slope, ``typical`` the median step (``_typical_step_per_day``); ``rate``
    the larger, so neither a one-off free nor a one-off copy that came and went hides
    growth. The one definition the days-left alarm uses."""
    net = _slope_per_day(points)
    typical = _typical_step_per_day(points)
    return max(net, typical), net, typical


def growth_floors(environ: Mapping[str, str],
                  pg_disk_: Optional[Mapping[str, Any]] = None,
                  pools: Optional[Mapping[str, Any]] = None) -> dict[str, float]:
    """The floor (bytes) of each forecast target's file system: the one table in
    ``operating.disk_floor`` (``/data``'s is the disk budget's); Postgres's is the one its
    last disk reading found (``pg_disk``), absent until there is one; each other pool's
    (``held["zfs_pools"]``) its share of the pool's size."""
    from operating.disk_floor import disk_floor_bytes, mount_floor_bytes
    from operating.disk_floor import zfs_floor_bytes
    out = {"/data": float(disk_floor_bytes(environ.get(DISK_ENV) or "/data", environ)),
           "/data2": float(mount_floor_bytes("/data2", environ)),
           "/": float(disk_floor_bytes("/", environ))}
    if pg_disk_ and pg_disk_.get("floor") is not None:
        out["postgres"] = float(pg_disk_["floor"])
    for pool, size in ((pools or {}).get("sizes") or {}).items():
        out[ZFS_TARGET + pool] = float(zfs_floor_bytes(pool, int(size), environ))
    return out


def growth_sample(held: dict[str, Any], now: datetime, probes: "Probes",
                  environ: Mapping[str, str], dsn: Optional[str]) -> dict[str, Any]:
    """Adds one sample per target (data, mounted cold volume, root, Postgres) when the last
    is ``GROWTH_EVERY_MINUTES`` old; keeps ``GROWTH_KEEP_DAYS``. A sample is
    ``[epoch, used, free]`` in bytes on that disk; Postgres's is ``pg_disk``'s (the disk
    of its data directory), kept in ``held["pg_disk"]`` with where it was read and its
    floor. When that place changes (a move to another disk or pool) the Postgres series
    and its daily lows start again: two disks' bytes are never one trend. An unreadable
    target adds nothing; Postgres's says why in ``held["pg_disk"]["error"]``."""
    growth: dict[str, list[list[float]]] = {k: list(v) for k, v in
                                            (held.get("growth") or {}).items()}
    stamp = now.timestamp()
    data = environ.get(DISK_ENV) or "/data"
    targets_ = {"/data": lambda: probes.disk_usage(data), "/": lambda: probes.disk_usage("/")}
    # A directory on the root disk when the cold mount is missing must never
    # contribute a root sample to this series. mount_check reports missing mounts.
    if os.path.ismount("/data2"):
        targets_["/data2"] = lambda: probes.disk_usage("/data2")
    if dsn:
        targets_["postgres"] = lambda: _pg_disk_sample(held, probes, environ, dsn, growth)
    for name, read in targets_.items():
        series = growth.setdefault(name, [])
        if series and stamp - series[-1][0] < GROWTH_EVERY_MINUTES * 60:
            continue
        try:
            used, free = read()
        except Exception:  # noqa: BLE001 - a probe that cannot answer adds no sample
            continue
        growth[name].append([stamp, float(used), float(free)])
    _pool_samples(held, probes, growth, stamp)
    keep = stamp - GROWTH_KEEP_DAYS * 86400
    return {k: [p for p in v if p[0] >= keep] for k, v in growth.items()}


def _pool_samples(held: dict[str, Any], probes: "Probes", growth: dict[str, list[list[float]]],
                  stamp: float) -> None:
    """One ``zfs:<pool>`` sample ``[epoch, allocated, free]`` per pool other than the one
    holding Postgres (that one is the ``postgres`` target), each ``GROWTH_EVERY_MINUTES``;
    sizes and a failed read are kept in ``held["zfs_pools"]`` (the floors; said in the check)."""
    due = [k for k in growth if k.startswith(ZFS_TARGET)]
    if due and all(growth[k] and stamp - growth[k][-1][0] < GROWTH_EVERY_MINUTES * 60
                   for k in due) and not (held.get("zfs_pools") or {}).get("error"):
        return
    before = held.get("zfs_pools") or {}
    try:
        found = probes.zfs_pools()
    except Exception as exc:  # noqa: BLE001 - said in each pool's forecast, no sample added
        held["zfs_pools"] = {**before, "error": f"{type(exc).__name__}: {exc}"[:200]}
        return
    pg_pool = (held.get("pg_disk") or {}).get("pool")
    sizes = {}
    from operating.disk_floor import zfs_floor_bytes
    cap_error = ""
    for pool, (size, alloc, free) in sorted(found.items()):
        if pool == pg_pool:
            continue
        sizes[pool] = size
        floor = zfs_floor_bytes(pool, size, os.environ)
        try:
            free = shared_free(free - floor, probes.pool_mounts(pool), os.environ)[0] + floor
        except Exception as exc:  # noqa: BLE001 - said in the pool's forecast; uncapped sample
            cap_error = f"its file system share unreadable ({type(exc).__name__}: {exc})"[:200]
        series = growth.setdefault(ZFS_TARGET + pool, [])
        if not series or stamp - series[-1][0] >= GROWTH_EVERY_MINUTES * 60:
            series.append([stamp, float(alloc), float(free)])
    held["zfs_pools"] = {"sizes": sizes, **({"error": cap_error} if cap_error else {})}


def _pg_disk_sample(held: dict[str, Any], probes: "Probes", environ: Mapping[str, str],
                    dsn: str, growth: dict[str, list[list[float]]]) -> tuple[int, int]:
    before = held.get("pg_disk") or {}
    try:
        found = dict(probes.pg_disk(dsn, environ))
    except Exception as exc:  # noqa: BLE001 - said in the forecast, no sample added
        held["pg_disk"] = {**before, "error": f"{type(exc).__name__}: {exc}"[:200]}
        raise
    if found.get("where") != before.get("where"):
        growth["postgres"] = []
        lows = held.get("capacity_lows")
        if isinstance(lows, dict):
            lows.pop("postgres", None)
    held["pg_disk"] = {"where": found["where"], "floor": found["floor"],
                       **({"pool": found["pool"]} if found.get("pool") else {})}
    return found["used"], found["free"]


def table_sample(held: dict[str, Any], now: datetime, read: Callable[[], dict[str, int]]
                 ) -> tuple[list[list[Any]], Optional[str]]:
    """Adds one ``[epoch, {table: bytes}]`` sample of the largest tables when the last is
    ``TABLES_EVERY_HOURS`` old; keeps ``GROWTH_KEEP_DAYS``. Returns (series, why the read
    failed or None): a failed read adds no sample and is said in the Postgres forecast."""
    series = [list(x) for x in held.get("table_sizes") or ()]
    stamp = now.timestamp()
    error = None
    if not series or stamp - series[-1][0] >= TABLES_EVERY_HOURS * 3600:
        try:
            series.append([stamp, dict(read())])
        except Exception as exc:  # noqa: BLE001 - ImportError, psycopg errors: said
            error = f"table sizes unreadable ({type(exc).__name__})"
    keep = stamp - GROWTH_KEEP_DAYS * 86400
    return [x for x in series if x[0] >= keep], error


def top_growers(series: Sequence[Sequence[Any]], now: datetime) -> list[tuple[str, float]]:
    """(table or folder, bytes a day) of those that grew most from their first sample in the
    window to the newest (at least a day apart), largest first; [] with less than a day.
    One that arrived inside the window is measured from its first sample, never from 0: its
    arrival is a step, not a rate (12-18: the Postgres pool's 600 GB file, written once on
    12-17 and the same size since, read as "/data/zfs +218.1 GB/day")."""
    since = now.timestamp() - GROWTH_WINDOW_DAYS * 86400
    points = [x for x in series if x[0] >= since]
    if len(points) < 2 or points[-1][0] - points[0][0] < 86400:
        return []
    end, last = points[-1][0], points[-1][1]
    grown = []
    for name, size in last.items():
        start = next(x for x in points if name in x[1])
        if end - start[0] < 86400:
            continue    # arrived under a day ago: no rate yet
        grown.append((name, (size - start[1][name]) / ((end - start[0]) / 86400)))
    return sorted([g for g in grown if g[1] > 0], key=lambda g: -g[1])[:GROWERS_SHOWN]


def _gb(value: float) -> str:
    return f"{value / 1024 ** 3:,.0f} GB"


def forecast_checks(growth: Mapping[str, Sequence[Sequence[float]]], now: datetime,
                    t: Mapping[str, float],
                    floors: Optional[Mapping[str, float]] = None,
                    growers: Sequence[tuple[str, Optional[float]]] = (),
                    dir_growers: Sequence[tuple[str, Optional[float]]] = (),
                    pg_disk_: Optional[Mapping[str, Any]] = None,
                    pools: Optional[Mapping[str, Any]] = None) -> list[Check]:
    """``disk_forecast:<target>``: the box's disk alarm (owner 12-15: it replaced the
    percentage-used warning): the days left until its free space reaches the floor of its
    file system (``floors``: target -> bytes, ``operating.disk_floor``, the line under which
    the jobs that write there are refused or stopped; 0 when not given) at the last
    ``GROWTH_WINDOW_DAYS`` (3) days' rate (``growth_rate``: the larger of the least-squares
    slope and the median step, so a cleanup inside the window never reads as no growth); a
    breach under ``disk_forecast_days`` (10; high under 7, critical under 3; already under
    the floor is 0 days). Above the floor, unknown while there are fewer than ``GROWTH_MIN_SAMPLES``
    samples over ``GROWTH_MIN_SPAN_HOURS``. ``growers`` (``top_growers``) are named in the
    Postgres forecast: the tables to look at first. ``pg_disk_`` (``held["pg_disk"]``) names
    the disk the Postgres forecast read; a failed read is said, unknown, never skipped."""
    bound = t["disk_forecast_days"]
    out = []
    since = now.timestamp() - GROWTH_WINDOW_DAYS * 86400
    pools_kept = tuple(k for k in targets_of(growth) if k.startswith(ZFS_TARGET))
    for name in ("/data", "/", "postgres", "/data2") + pools_kept:
        if (name == "/data2" or name.startswith(ZFS_TARGET)) and not growth.get(name):
            continue
        points = [p for p in growth.get(name) or () if p[0] >= since]
        key = f"disk_forecast:{name}"
        floor = float((floors or {}).get(name) or 0.0)
        # A measured floor breach needs no trend history.
        failed = ((pg_disk_ or {}).get("error") if name == "postgres" else
                  (pools or {}).get("error") if name.startswith(ZFS_TARGET) else None)
        if not points or (points[-1][2] > floor and (
                len(points) < GROWTH_MIN_SAMPLES or
                points[-1][0] - points[0][0] < GROWTH_MIN_SPAN_HOURS * 3600)):
            if failed:
                out.append(_check(key, None, bound, None, "days",
                                  f"the Postgres data directory's disk is unreadable ({failed})"
                                  if name == "postgres" else
                                  f"the ZFS pools are unreadable ({failed})"))
            elif name != "postgres" or points:
                out.append(_check(key, None, bound, None, "days", "collecting samples"))
            continue
        rate, net, typical = growth_rate([(p[0], p[1]) for p in points])
        free = points[-1][2]
        # said when the typical growth is what counts (it differs from the net rate at the
        # precision shown): the net rate was lowered by a free
        gb_net, gb_typical = round(net / 1024 ** 3, 1), round(typical / 1024 ** 3, 1)
        basis = (f"typical hourly growth; net {gb_net:+,.1f} GB/day after frees"
                 if gb_typical > gb_net else "")
        where = (pg_disk_ or {}).get("where") if name == "postgres" else None
        what = (f"the Postgres database's disk ({where})" if where else
                "the Postgres database's disk" if name == "postgres" else
                f"ZFS pool {name[len(ZFS_TARGET):]}" if name.startswith(ZFS_TARGET) else name)
        line = f"its {_gb(floor)} floor" if floor else "full"
        note = _swing_note(points) if name == "/data" else ""
        if free <= floor:
            horizon = days = 0.0
            detail = (f"{what} is already under {line} ({_gb(free)} free): jobs that write "
                      "there are refused or stopped" if floor else f"{what} is full")
        elif rate <= 0:
            detail = (f"{what}: not growing over the last {GROWTH_WINDOW_DAYS:g} days "
                      f"({_gb(free)} free)")
            if note:
                detail += "; " + note
            if failed:
                detail += f"; its newest reading failed ({failed})"
            if name == "/data" and dir_growers:
                detail += "; growing most: " + ", ".join(
                    d if r is None else f"{d} +{r / 1024 ** 3:.1f} GB/day"
                    for d, r in dir_growers)
            out.append(_check(key, None, bound, False, "days", detail))
            continue
        else:
            horizon = (free - floor) / rate
            days = round(horizon, 1)
            reach = f"until {line}" if floor else "until full"
            detail = (f"{what}: about {days:g} days left {reach} at {_gb(rate)}/day over "
                      f"the last {GROWTH_WINDOW_DAYS:g} days ({_gb(free)} free"
                      + (f"; full in about {round(free / rate, 1):g} days" if floor else "")
                      + (f"; {basis}" if basis else "") + ")")
        if note:
            detail += "; " + note
        if failed:
            detail += f"; its newest reading failed ({failed})"
        if name in ("/data", "postgres"):
            named = growers if name == "postgres" else dir_growers
            if named:
                detail += "; growing most: " + ", ".join(
                    table if rate_ is None else f"{table} +{rate_ / 1024 ** 3:.1f} GB/day"
                    for table, rate_ in named)
        check = _check(key, days, bound, horizon < bound, "days", detail)
        if horizon < bound:
            check["level"] = next((lv for limit, lv in FORECAST_TIERS if horizon < limit),
                                  "warning")
        out.append(check)
    return out


def capacity_lows(held: Mapping[str, Any], growth: Mapping[str, Sequence[Sequence[float]]]
                  ) -> dict[str, list[list[float]]]:
    """``{disk: [[utc_day_epoch, lowest_free_bytes], ...]}``: the held daily lows with the
    growth samples folded in (a day's low only ever goes down), ``CAPACITY_KEEP_DAYS``
    kept. The growth series keeps two weeks; these keep the year the plan is about."""
    lows: dict[str, list[list[float]]] = {}
    for disk in targets_of({**(held.get("capacity_lows") or {}), **growth}):
        days = {int(p[0]): float(p[1]) for p in (held.get("capacity_lows") or {}).get(disk)
                or ()}
        for point in growth.get(disk) or ():
            day = int(point[0] // 86400 * 86400)
            days[day] = min(days.get(day, float(point[2])), float(point[2]))
        if days:
            newest = max(days)
            lows[disk] = [[d, days[d]] for d in sorted(days)
                          if d > newest - CAPACITY_KEEP_DAYS * 86400]
    return lows


def capacity_checks(lows: Mapping[str, Sequence[Sequence[float]]], now: datetime,
                    t: Mapping[str, float], floors: Optional[Mapping[str, float]] = None
                    ) -> list[Check]:
    """``disk_capacity:<disk>``: days until the disk's daily low reaches its floor at the
    faster of its last ``CAPACITY_WINDOW_DAYS``' and last ``CAPACITY_RECENT_DAYS``' rates
    (least squares over completed UTC days); a breach (warning) under
    ``disk_capacity_days`` (365), so both slow growth that would fill it within the year and
    a new grower show within a week. The detail says both rates and the most a day may grow
    for the disk to last the target. Unknown under ``CAPACITY_MIN_DAYS`` completed days."""
    target = t["disk_capacity_days"]
    today = now.timestamp() // 86400 * 86400
    out = []
    for disk in targets_of(lows):
        done = [(p[0], p[1]) for p in lows.get(disk) or () if p[0] < today]
        key = f"disk_capacity:{disk}"
        window = [p for p in done if p[0] >= today - CAPACITY_WINDOW_DAYS * 86400]
        if len(window) < CAPACITY_MIN_DAYS:
            if (disk != "/data2" and not disk.startswith(ZFS_TARGET)) or window:
                out.append(_check(key, None, target, None, "days",
                                  f"collecting daily lows ({len(window)} of "
                                  f"{CAPACITY_MIN_DAYS} days)"))
            continue
        recent = [p for p in window if p[0] >= today - CAPACITY_RECENT_DAYS * 86400]
        # free space falling is growth: the rate is the negated slope of the lows
        long_rate = -_slope_per_day(window)
        short_rate = -_slope_per_day(recent) if len(recent) >= 3 else long_rate
        rate = max(long_rate, short_rate)
        floor = float((floors or {}).get(disk) or 0.0)
        free = window[-1][1]
        room = free - floor
        budget = max(room, 0.0) / target
        said = (f"{disk}: daily low {_gb(free)} free ({_gb(max(room, 0))} above its "
                f"{_gb(floor)} floor); growth {_rate(long_rate)} over {len(window)} days, "
                f"{_rate(short_rate)} over the last {len(recent)}; "
                f"{target:g} days allow {_rate(budget)}")
        if room <= 0:
            out.append(dict(_check(key, 0.0, target, True, "days",
                                   said + "; already at its floor"), level="warning"))
            continue
        if rate <= 0:
            out.append(_check(key, None, target, False, "days", said + "; not growing"))
            continue
        days = room / rate
        check = _check(key, round(days, 1), target, days < target, "days",
                       said + f"; reaches the floor in about {days:,.0f} days")
        if days < target:
            check["level"] = "warning"
        out.append(check)
    return out


def _rate(per_day: float) -> str:
    return f"{'+' if per_day >= 0 else '-'}{abs(per_day) / 1024 ** 3:.2f} GB/day"


def _swing_note(points: Sequence[Sequence[float]]) -> str:
    """What the raw slope hides: builds, copies and cleanups move /data's used space by tens
    of GB inside a day, so the least-squares rate swings with them. The daily lows' growth
    (UTC days, at least three) and the widest one-day swing are said beside it."""
    days: dict[int, list[float]] = {}
    for p in points:
        days.setdefault(int(p[0] // 86400), []).append(p[1])
    if len(days) < 3:
        return ""
    lows = sorted((d, min(v)) for d, v in days.items())
    low_rate = _slope_per_day([(d * 86400.0, v) for d, v in lows])
    swing = max(max(v) - min(v) for v in days.values())
    return (f"daily lows {'+' if low_rate >= 0 else '-'}{abs(low_rate) / 1024 ** 3:.1f} GB/day, "
            f"widest swing in a day {_gb(swing)}")


FSTAB = "/etc/fstab"


def mount_check(fstab_text: Optional[str], is_mount: Callable[[str], bool] = os.path.ismount
                ) -> Check:
    """``mounts``: every file system and bind mount /etc/fstab names (not swap, not
    ``noauto``) is mounted. A ``nofail`` entry that did not mount leaves its path a plain
    directory of the disk below (12-01: the cold capture blob stores are bind mounts from
    /data2 over /data paths: unmounted, captures would write new blobs to /data and every
    reader would miss the old ones, silently). Critical; unknown when fstab is unreadable."""
    if fstab_text is None:
        return _check("mounts", None, 0, None, "mounts", "fstab unreadable")
    missing = []
    for line in fstab_text.splitlines():
        fields = line.split("#", 1)[0].split()
        if len(fields) < 4 or fields[2] == "swap" or not fields[1].startswith("/"):
            continue
        if "noauto" in fields[3].split(","):
            continue
        if not is_mount(fields[1]):
            missing.append(fields[1])
    check = _check("mounts", len(missing), 0, bool(missing), "mounts",
                   ("not mounted: " + some_of(missing, 5, sep=", ")) if missing else "")
    if missing:
        check["level"] = "critical"
    return check


def read_fstab(path: str = FSTAB) -> Optional[str]:
    try:
        return Path(path).read_text()
    except OSError:
        return None


def pg_health_checks(found: Optional[Mapping[str, Any]], t: Mapping[str, float]
                     ) -> list[Check]:
    """``pg_wraparound``: the oldest unfrozen transaction age over ``pg_xid_age``
    (autovacuum is not keeping up; critical at 1.5x). ``pg_vacuum``: tables whose dead rows
    are over ``pg_dead_share`` of their live ones and not vacuumed in 24 h, or an
    autovacuum worker running over 6 h. Unknown when not read."""
    xid_bound, share = t["pg_xid_age"], t["pg_dead_share"]
    if not isinstance(found, Mapping) or "xid_age" not in found:
        why = (found or {}).get("error") if isinstance(found, Mapping) else None
        return [_check("pg_wraparound", None, xid_bound, None, "xids", why or "not read"),
                _check("pg_vacuum", None, share, None, "tables", why or "not read")]
    xid = found["xid_age"]
    wrap = _check("pg_wraparound", xid, xid_bound, xid > xid_bound, "xids",
                  f"oldest unfrozen transaction is {xid:,} old (vacuum is not freezing)"
                  if xid > xid_bound else "")
    if xid > 1.5 * xid_bound:
        wrap["level"] = "critical"
    behind = [d for d in found.get("dead") or ()
              if d["dead"] > share * max(d["live"], 1)
              and (d["vacuum_age_hours"] is None or d["vacuum_age_hours"] > 24)]
    words = [f"{d['table']} {d['dead']:,} dead rows ("
             + ("never vacuumed" if d["vacuum_age_hours"] is None
                else f"vacuumed {d['vacuum_age_hours']:g} h ago") + ")" for d in behind[:3]]
    if found.get("long_vacuum"):
        words.append(f"{found['long_vacuum']} autovacuum worker(s) running over 6 h")
    vac = _check("pg_vacuum", len(behind), share, bool(words), "tables", "; ".join(words))
    return [wrap, vac]


_PIN = re.compile(r"^\s*([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*==\s*([^\s;#]+)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def drift_findings(repo: Path, *, installed: Optional[Mapping[str, str]] = None,
                   run: Optional[Callable[[Sequence[str]], str]] = None,
                   venv_base: Optional[str] = None) -> list[str]:
    """What the host runs that the release does not pin: each ``requirements.txt`` pin
    not installed at that version in this interpreter; each ``app/package.json``
    dependency whose installed version is not the lockfile's; the system python3's
    major.minor not the one the venv was built on, or the venv's base interpreter gone."""
    if installed is None:
        from importlib import metadata
        installed = {}
        for dist in metadata.distributions():
            name = dist.metadata.get("Name")
            if name:
                installed[_norm(name)] = dist.version
    out = []
    try:
        pins = (repo / "requirements.txt").read_text().splitlines()
    except OSError:
        pins = []
        out.append("requirements.txt unreadable")
    for row in pins:
        m = _PIN.match(row)
        if not m:
            continue
        have = installed.get(_norm(m.group(1)))
        if have is None:
            out.append(f"{m.group(1)} not installed (pinned {m.group(2)})")
        elif have != m.group(2):
            out.append(f"{m.group(1)} {have} installed, pinned {m.group(2)}")
    app = repo / "app"
    try:
        package = json.loads((app / "package.json").read_text())
        lock = json.loads((app / "package-lock.json").read_text()).get("packages") or {}
    except (OSError, ValueError):
        package, lock = None, {}
    if package is not None:
        names = sorted({*(package.get("dependencies") or {}),
                        *(package.get("devDependencies") or {})})
        if not (app / "node_modules").is_dir():
            out.append("app/node_modules missing")
            names = []
        for name in names:
            want = (lock.get(f"node_modules/{name}") or {}).get("version")
            try:
                have = json.loads((app / "node_modules" / name / "package.json")
                                  .read_text()).get("version")
            except (OSError, ValueError):
                have = None
            if want and have != want:
                out.append(f"node {name} {have or 'missing'} installed, lockfile {want}")
    base = venv_base if venv_base is not None else getattr(sys, "_base_executable", "")
    if base and not Path(base).exists():
        out.append(f"the venv's interpreter {base} is gone")
    run = run or (lambda argv: subprocess.run(list(argv), capture_output=True, text=True,
                                              timeout=20).stdout)
    try:
        system = run(["/usr/bin/python3", "-c",
                      "import sys; print('%d.%d' % sys.version_info[:2])"]).strip()
    except (OSError, subprocess.SubprocessError):
        system = ""
    mine = "%d.%d" % sys.version_info[:2]
    if system and system != mine:
        out.append(f"system python3 is {system}, the venv runs {mine}")
    return out


def drift_check(found: Optional[Mapping[str, Any]], t: Mapping[str, float]) -> Check:
    if not isinstance(found, Mapping) or not isinstance(found.get("findings"), list):
        return _check("dependency_drift", None, 0, None, "items", "not checked yet")
    items = found["findings"]
    return _check("dependency_drift", len(items), 0, bool(items), "items",
                  some_of(items, 3, sep="; "))


def slow_checks(held: dict[str, Any], now: datetime, t: Mapping[str, float],
                probes: "Probes", environ: Mapping[str, str], dsn: Optional[str]
                ) -> list[Check]:
    """The forecast, Postgres health and drift checks; refreshes their kept readings in
    ``held`` when due."""
    held["growth"] = growth_sample(held, now, probes, environ, dsn)
    stamp = now.isoformat().replace("+00:00", "Z")
    pg = held.get("pg_health")
    age = _minutes(now, ops_health._parse((pg or {}).get("checked_at")))
    if dsn and (age is None or age >= PG_HEALTH_EVERY_MINUTES):
        try:
            pg = dict(probes.pg_health(dsn), checked_at=stamp)
        except Exception as exc:  # noqa: BLE001 - ImportError, psycopg errors
            pg = {"checked_at": stamp, "error": f"unreadable ({type(exc).__name__})"}
        held["pg_health"] = pg
    drift = held.get("drift")
    age = _minutes(now, ops_health._parse((drift or {}).get("checked_at")))
    if age is None or age >= DRIFT_EVERY_DAYS * 1440:
        try:
            drift = {"checked_at": stamp, "findings": probes.drift()}
        except Exception as exc:  # noqa: BLE001 - never stops the pass
            drift = {"checked_at": stamp, "error": type(exc).__name__}
        held["drift"] = drift
    unread = None
    if dsn:
        held["table_sizes"], unread = table_sample(held, now, lambda: probes.pg_tables(dsn))
    growers: list[Any] = top_growers(held.get("table_sizes") or (), now)
    if unread:
        growers.append((unread, None))
    held["dir_sizes"], dir_unread = dir_sample(held, now, probes.dir_sizes)
    dir_growers: list[Any] = top_growers(held.get("dir_sizes") or (), now)
    if dir_unread:
        dir_growers.append((dir_unread, None))
    held["capacity_lows"] = capacity_lows(held, held["growth"])
    floors = growth_floors(environ, held.get("pg_disk"), held.get("zfs_pools"))
    return (forecast_checks(held["growth"], now, t, floors, growers, dir_growers,
                            held.get("pg_disk"), held.get("zfs_pools"))
            + capacity_checks(held["capacity_lows"], now, t, floors)
            + [mount_check(read_fstab(environ.get("PLX_OPS_FSTAB") or FSTAB))]
            + (pg_health_checks(pg, t) if dsn else []) + [drift_check(drift, t)])


