"""Postgres maintenance as chunked jobs (``operating.pg.chunked``): one slice per table or
block range, each checkpointed, resumable, stopped cleanly by the disk floor or a window
lock instead of being killed mid-way.

Replaces the ad-hoc scripts of 11-13/14 (DI-30 ``ops-1113d/repack.sh``, the post-F3
``VACUUM`` chain, ``f7_drop.py``, the GA-F13 rehearsal copy that ran as one 25-minute COPY):

    python3 -m operating.pg.chunked run operating.pg.maintenance:vacuum \\
        --opt tables=ontology.link_rows,ontology.value_cells [--opt run=1114]
    python3 -m operating.pg.chunked run operating.pg.maintenance:repack \\
        --disk-floor-gb 30 --disk-path /data [--opt tables=...] [--opt jobs=2]
    python3 -m operating.pg.chunked run operating.pg.maintenance:drop_indexes \\
        --opt indexes=ontology.link_rows_by_id
    python3 -m operating.pg.chunked run operating.pg.maintenance:reindex --workers 1 \\
        [--opt indexes=...] [--opt skip=schema.table,schema.prefix*] [--opt min_mb=256]
    python3 -m operating.pg.chunked run operating.pg.maintenance:copy_sample \\
        --dsn <scratch db> --opt source_dsn=<served> --opt table=ontology.value_cells \\
        --opt fraction=0.1 [--opt pages=2000]

``run`` names the pass (default: today's date, ET): a new name is a new pass over every
table; the same name resumes. A repack's slice declares the table's whole size as its
``disk_gb`` (pg_repack writes a full copy before it drops the old one), so with
``--disk-floor-gb 30`` a table starts only when free space stays above its size + 30 GiB;
the lightest go first, so space they free lets the bigger ones in.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
import shutil
import subprocess
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from operating import disk_budget
from operating.pg.chunked import DeferResumable, Job, Slice, SliceBlocked, block_ranges, ctid_where, window_free
from operating.pg import wal_budget

REPACK_TABLES = ("ontology.event_objects", "ontology.value_sources", "ontology.events",
                 "ontology.text_fields", "ontology.objects", "ontology.identifiers",
                 "ontology.object_versions")
VACUUM_TABLES = ("ontology.link_rows", "ontology.value_cells", "ontology.value_sources",
                 "ontology.object_versions", "ontology.identifiers", "ontology.events",
                 "ontology.event_objects")

# High-churn tables missing custom autovacuum reloptions: default 20% scale factor lets
# millions of dead tuples accumulate before autovacuum triggers.
AUTOVACUUM_TUNED_TABLES: tuple[str, ...] = (
    "biz.lineage",
    "biz.daily_changes_objects",
    "biz.record_links",
    "biz.records",
    "ontology.chunk_words",
    "search.chunks",
)
AUTOVACUUM_RELOPTIONS: dict[str, float | int] = {
    "autovacuum_vacuum_scale_factor": 0.01,
    "autovacuum_analyze_scale_factor": 0.01,
    "autovacuum_vacuum_cost_limit": 1000,
}
_ALLOWED_AUTOVACUUM_KEYS = frozenset({
    "autovacuum_vacuum_scale_factor",
    "autovacuum_analyze_scale_factor",
    "autovacuum_vacuum_cost_limit",
    "autovacuum_vacuum_threshold",
    "autovacuum_analyze_threshold",
    "autovacuum_vacuum_cost_delay",
})

# Automated bloat-threshold repack defaults: tables >=5 GiB total, >=2 GiB heap,
# >35% dead/bloat share, and >=1 GiB estimated reclaimable heap bytes.
BLOAT_REPACK_MIN_GIB = 5.0
BLOAT_REPACK_MIN_HEAP_GIB = 2.0
BLOAT_REPACK_MIN_RECLAIM_GIB = 1.0
BLOAT_REPACK_MIN_PCT = 35.0
BLOAT_REPACK_MAX_LOAD = 24.0
BLOAT_REPACK_LOAD_WAIT_S = 3600.0


def _run_name(run: str | None) -> str:
    return run or datetime.now(ZoneInfo("America/New_York")).strftime("%Y%m%d")


def _names(text: str | None, default: tuple[str, ...]) -> list[str]:
    names = [t.strip() for t in (text or "").split(",") if t.strip()] or list(default)
    for name in names:   # identifiers only: they are written into statements
        if not all(part.replace("_", "").isalnum() for part in name.split(".")):
            raise ValueError(f"maintenance_bad_name: {name!r}")
    return names


def _sizes(conn: Any, tables: list[str]) -> dict[str, int]:
    out = {}
    for table in tables:
        oid = conn.execute("SELECT to_regclass(%s)::oid", (table,)).fetchone()[0]
        if oid is None:   # gone (or never made here): nothing to do for it
            continue
        out[table] = int(conn.execute("SELECT pg_total_relation_size(%s::oid)",
                                      (oid,)).fetchone()[0])
    return out


def vacuum(conn: Any, tables: str | None = None, run: str | None = None,
           analyze: str = "1") -> Job:
    """``VACUUM (ANALYZE)`` per table, one non-transactional slice each (a VACUUM is one
    statement that cannot be cut: no statement budget, it blocks no reader or writer)."""
    sizes = _sizes(conn, _names(tables, VACUUM_TABLES))
    verb = "VACUUM (ANALYZE)" if analyze not in ("0", "", "false") else "VACUUM"
    return Job(name=f"vacuum-{_run_name(run)}", slices=[
        Slice(key=table, part=table, sql=((f"{verb} {table}", ()),), weight=size,
              transactional=False, statement_seconds=0)
        for table, size in sizes.items()])


def _repack_one(conn: Any, table: str, jobs: int, wait_timeout: int) -> dict:
    before = _sizes(conn, [table]).get(table)
    if before is None:
        return {"skipped": "table_gone"}
    info = conn.info
    env = {k: v for k, v in os.environ.items() if k != "PLX_WORKBENCH_API_KEY"}
    cmd = ["pg_repack", "-d", info.dbname, "-t", table, "-j", str(jobs),
           f"--wait-timeout={wait_timeout}", "--no-kill-backend"]
    if info.host:
        cmd += ["-h", info.host]
    if info.port:
        cmd += ["-p", str(info.port)]
    if info.user:
        cmd += ["-U", info.user]
    filenode = _filenode(conn, table)
    done = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if done.returncode != 0:
        # the error class only in the checkpointless failure (its text may name objects)
        raise RuntimeError(f"pg_repack_failed: rc={done.returncode} "
                           f"{(done.stderr or '').strip().splitlines()[-1:]!s:.200}")
    if _filenode(conn, table) == filenode:
        # 12-11: with --no-kill-backend, a reader holding the table past --wait-timeout makes
        # pg_repack say "Skipping repack <table> due to timeout" and exit 0; nothing was
        # rewritten. Recorded as done, the run never came back to it (freed_mb -1).
        raise SliceBlocked(f"pg_repack_not_rewritten: {table}: lock not taken within "
                           f"{wait_timeout} s; held by {_holders(conn, table)}")
    after = _sizes(conn, [table]).get(table, before)
    return {"bytes_before": before, "bytes_after": after, "freed_mb": (before - after) >> 20}


def _holders(conn: Any, relation: str) -> str:
    """The other sessions holding a lock on ``relation`` now, oldest transaction first:
    "<application> (pid N, transaction S s)"; "none left" when they are gone."""
    rows = conn.execute(
        "SELECT DISTINCT a.application_name, a.pid, "
        "round(extract(epoch FROM now() - a.xact_start)) AS age FROM pg_locks l "
        "JOIN pg_stat_activity a ON a.pid = l.pid WHERE l.relation = %s::regclass "
        "AND a.pid <> pg_backend_pid() ORDER BY age DESC NULLS LAST LIMIT 3",
        (relation,)).fetchall()
    return ", ".join(f"{app or 'a session'} (pid {pid}, transaction {age or 0:.0f} s)"
                     for app, pid, age in rows) or "none left"


def _filenode(conn: Any, table: str) -> Any:
    """The table's file: pg_repack swaps in a new one, so an unchanged one means no rewrite."""
    return conn.execute("SELECT pg_relation_filenode(%s::regclass)", (table,)).fetchone()[0]


def repack(conn: Any, tables: str | None = None, run: str | None = None, jobs: str = "2",
           wait_timeout: str = "60") -> Job:
    """pg_repack per table, lightest first, each slice declaring the table's size as the
    disk it takes (pair with ``--disk-floor-gb``)."""
    sizes = _sizes(conn, _names(tables, REPACK_TABLES))
    return Job(name=f"repack-{_run_name(run)}", order="lightest", slices=[
        Slice(key=table, part=table, fn=_repack_one, args=(table, int(jobs),
                                                           int(wait_timeout)),
              weight=size, disk_gb=size / 1024 ** 3, transactional=False, statement_seconds=0)
        for table, size in sizes.items()])


def _drop_one(conn: Any, index: str) -> dict:
    existed = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (index,)).fetchone()[0]
    conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index}")
    return {"dropped": bool(existed)}


def drop_indexes(conn: Any, indexes: str = "", run: str | None = None) -> Job:
    """``DROP INDEX CONCURRENTLY`` per index (non-transactional; the runner's lock timeout
    and retries stand in for a hand-made retry loop: a long reader makes it wait, never
    block others for long)."""
    names = _names(indexes, ())
    if not names:
        raise ValueError("maintenance_no_indexes: --opt indexes=schema.index,...")
    return Job(name=f"drop-indexes-{_run_name(run)}", slices=[
        Slice(key=name, part="index", fn=_drop_one, args=(name,), transactional=False)
        for name in names])


# --- reindex: btree indexes grown far past what their rows need --------------------------
# (12-01 disk headroom: ontology.reader_key_sets_pkey held 2.9 GB for 148k rows, ~100x its
# rows' size, after 297M inserts and deletes; nothing rebuilt it: weekly plx-pg-upkeep.timer)

REINDEX_MIN_MB = 256          # smaller indexes are not worth a rebuild's WAL
# 12-11 (/data at 62-75 GB free, jobs refused): pgstatindex over the 65 btrees >= 500 MB found
# ~19 GB a rebuild frees, most in indexes at 52-61% leaf density whose size is 1.6-2.0x the
# estimate (ontology.link_marks_pkey 6.7 GB at 52%, biz.daily_changes_objects_pkey 6.2 GB at
# 58%, biz.record_links_new_handle_key 4.0 GB at 59%): under the old 2.0x / 50% lines the
# twice-weekly upkeep never saw them. At 62% a rebuild frees at least a third of the index.
REINDEX_SHORTLIST_RATIO = 1.6  # size over the estimate from its rows (pg_stats widths)
REINDEX_MAX_DENSITY = 62.0    # measured used share (%) under which it is rebuilt; fresh ~90
REINDEX_LOCK_WAIT_S = 120     # each lock or older-transaction wait; the runner retries 3x
REINDEX_MAX_LOAD = 24.0       # off-peak load line on the 16-core host (~1.5x cores)
REINDEX_LOAD_WAIT_S = 3600

# btree indexes on plain columns (no expression, no predicate: the estimate holds), with the
# bytes their rows need at a fresh build: rows x (key widths + 16 B tuple header and item
# pointer) / 90% leaf fill
REINDEX_CANDIDATES_SQL = """
SELECT n.nspname || '.' || ic.relname, n.nspname || '.' || tc.relname,
       pg_relation_size(i.indexrelid),
       tc.reltuples * ((SELECT sum(coalesce(st.avg_width, 8))
                        FROM unnest(i.indkey) k
                        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k
                        LEFT JOIN pg_stats st ON st.schemaname = n.nspname
                             AND st.tablename = tc.relname AND st.attname = a.attname)
                       + 16) / 0.9
FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_class tc ON tc.oid = i.indrelid
JOIN pg_namespace n ON n.oid = tc.relnamespace
JOIN pg_am am ON am.oid = ic.relam
WHERE am.amname = 'btree' AND i.indisvalid AND i.indpred IS NULL AND i.indexprs IS NULL
  AND tc.relkind = 'r' AND tc.reltuples >= 0
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND pg_relation_size(i.indexrelid) >= %s
ORDER BY pg_relation_size(i.indexrelid) DESC"""


def default_skip() -> list[str]:
    """Tables the weekly rebuild never touches: the communications tables
    (``business_comms.SPECS``) with their text sidecar and party links, ``ontology.text_*``,
    ``ontology.chunk_words`` and ``search.chunks``. The data-protection trains rebuild and
    swap these under their own windows; a rebuild holding one of them for hours would queue
    a train's DDL, and every reader behind it."""
    from operating.pg import business_comms
    return ([f"biz.{name}" for name in business_comms.SPECS]
            + ["biz.comm_text", "biz.comm_party_links", "ontology.text_*",
               "ontology.chunk_words", "search.chunks"])


def _quoted(name: str) -> str:
    """``schema.name`` as two quoted identifiers (names here come from the catalog)."""
    schema, rel = name.split(".", 1)
    return ".".join('"' + part.replace('"', '""') + '"' for part in (schema, rel))


def _skipped(table: str, skip: list[str]) -> bool:
    return any(table == s or (s.endswith("*") and table.startswith(s[:-1])) for s in skip)


def _load() -> float:
    with open("/proc/loadavg") as f:
        return float(f.read().split()[0])


def _leftovers(conn: Any, index: str) -> list[str]:
    """Invalid ``<index>_ccnew*`` copies a stopped ``REINDEX CONCURRENTLY`` leaves, and the
    ``<index>_ccold*`` old index it leaves when stopped after the swap."""
    schema, name = index.split(".", 1)
    like = name.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")
    rows = conn.execute(
        "SELECT n.nspname || '.' || c.relname FROM pg_index i JOIN pg_class c "
        "ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE NOT i.indisvalid AND n.nspname = %s AND (c.relname LIKE %s OR c.relname LIKE %s)",
        (schema, like + "\\_ccnew%", like + "\\_ccold%")).fetchall()
    return [r[0] for r in rows]


def _density(conn: Any, index: str) -> float | None:
    """The share (%) of the index's pages its live entries fill: leaf pages times their
    average leaf density over every page (internal, empty and deleted ones too: 12-01
    reader_key_sets_pkey's leaves were 69% full but 356,858 of its 377k pages were deleted
    ones, 3.5% used). Measured with pgstatindex (reads the index once); None where
    pgstattuple is not installed (the shortlist's estimate then stands)."""
    try:
        row = conn.execute(
            "SELECT leaf_pages, internal_pages, empty_pages, deleted_pages, avg_leaf_density "
            "FROM pgstatindex(%s::regclass)", (index,)).fetchone()
    except Exception as error:  # noqa: BLE001 - only a missing pgstattuple is expected
        if type(error).__name__ != "UndefinedFunction":
            raise
        return None
    if row is None or row[4] is None:
        return None
    leaf, internal, empty, deleted, density = (float(x) for x in row)
    pages = leaf + internal + empty + deleted
    return 100.0 if pages == 0 or density != density else leaf * density / pages


def _old_snapshot(conn: Any, older_than_s: float) -> tuple[str, int, float] | None:
    """The oldest other session of this database holding a snapshot (or a transaction id)
    for more than ``older_than_s`` seconds: ``(application_name, pid, age_s)``, or None."""
    row = conn.execute(
        "SELECT application_name, pid, extract(epoch FROM now() - xact_start) FROM "
        "pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
        "AND (backend_xmin IS NOT NULL OR backend_xid IS NOT NULL) AND xact_start < now() - "
        "make_interval(secs => %s) ORDER BY xact_start LIMIT 1", (float(older_than_s),)
    ).fetchone()
    return None if row is None else (str(row[0] or ""), int(row[1]), float(row[2]))


def _reindex_one(conn: Any, index: str, max_density: float, lock_wait_s: int,
                 max_load: float, load_wait_s: float,
                 load: Any = None, sleep: Any = None, tablespace: str | None = None) -> dict:
    """One index: measured, then rebuilt with ``REINDEX INDEX CONCURRENTLY`` (readers and
    writers go on; it waits for older transactions) once the box's load is under
    ``max_load`` and the standby's WAL lag under the WAL budget. A failed rebuild's invalid
    copy is dropped before the error goes up, or, when the same old transaction blocks the
    drop, named in the error and dropped first by the next run (the slice fails: the run
    exits 1, its unit alarms). ``tablespace``: the copy is built there instead (a move,
    ``operating.pg.fast_space``): never measured for density (any access method), and an
    index already there is left."""
    import time as _time
    load, sleep = load or _load, sleep or _time.sleep
    if conn.execute("SELECT to_regclass(%s) IS NULL", (index,)).fetchone()[0]:
        return {"skipped": "index_gone"}
    conn.execute(f"SET lock_timeout = {int(lock_wait_s * 1000)}")
    # DROP CONCURRENTLY also waits for old snapshots. Defer a stale cleanup
    # before submitting any DDL. A blocked slice remains eligible on resume.
    if _leftovers(conn, index):
        if load() >= max_load:
            raise DeferResumable(f"reindex_load_high: cleanup of {index} deferred")
        old = _old_snapshot(conn, lock_wait_s / 2)
        if old:
            raise SliceBlocked(f"reindex_old_snapshot: {old[0] or 'a session'} (pid {old[1]}) "
                               f"holds a snapshot {old[2]:.0f} s old before cleanup of {index}")
        # Re-read the invalid names as close as possible to DROP.
        for left in _leftovers(conn, index):
            conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_quoted(left)}")
    before = int(conn.execute("SELECT pg_relation_size(%s::regclass)", (index,)).fetchone()[0])
    if tablespace is None:
        density = _density(conn, index)
        if density is not None and density >= max_density:
            return {"skipped": "dense", "density": round(density, 1), "bytes_before": before}
        statement = f"REINDEX INDEX CONCURRENTLY {_quoted(index)}"
    else:
        density = None
        if _tablespace_of(conn, index) == tablespace:
            return {"skipped": "in_place", "tablespace": tablespace, "bytes_before": before}
        statement = (f'REINDEX (TABLESPACE "{tablespace.replace(chr(34), chr(34) * 2)}") '
                     f"INDEX CONCURRENTLY {_quoted(index)}")
    waited = 0.0
    while load() >= max_load:
        if waited >= load_wait_s:
            raise DeferResumable(
                f"reindex_load_high: load {load():.1f} >= {max_load:g} for {waited:.0f} s")
        sleep(60)
        waited += 60
    # REINDEX CONCURRENTLY waits for every transaction in the database holding an older
    # snapshot, under the lock wait: started beside one (the backup's pg_dump, 25 min; the
    # views refresh's cursor streams, 20 min each, back to back) it timed out 4 times and
    # failed the whole upkeep (12-06, 12-09, 12-10). It starts only once no snapshot is
    # older than half its wait; a lock wait that still runs out (a snapshot opened after
    # that check) drops its invalid copy and waits again. Both waits share ``load_wait_s``,
    # then the slice stops resumable naming what held it.
    waited = 0.0

    def wait_a_minute(why: str) -> None:
        nonlocal waited
        if waited >= load_wait_s:   # this index only: the run goes on with the others
            old = _old_snapshot(conn, 0)
            holder = (f"; oldest snapshot {old[0] or 'a session'} (pid {old[1]}, "
                      f"{old[2]:.0f} s)") if old and "reindex_old_snapshot" not in why else ""
            raise SliceBlocked(f"{why}, still after {waited:.0f} s{holder}")
        sleep(60)
        waited += 60

    while True:
        while (old := _old_snapshot(conn, lock_wait_s / 2)) is not None:
            wait_a_minute(f"reindex_old_snapshot: {old[0] or 'a session'} (pid {old[1]}) "
                          f"holds a snapshot {old[2]:.0f} s old")
        wal_budget.Budget.for_conn(conn, job=f"reindex {index}").wait(
            max_seconds=wal_budget.max_wait_seconds())
        # WAL and snapshot waits can outlive either admission check.
        # Re-sample both before a rebuild, including after any lock retry.
        if load() >= max_load:
            raise DeferResumable(f"reindex_load_high: {index} deferred after WAL wait")
        old = _old_snapshot(conn, lock_wait_s / 2)
        if old:
            wait_a_minute(f"reindex_old_snapshot: {old[0] or 'a session'} (pid {old[1]}) "
                          f"holds a snapshot {old[2]:.0f} s old after WAL wait")
            continue
        conn.execute(f"SET lock_timeout = {int(lock_wait_s * 1000)}")
        try:
            conn.execute(statement)
            break
        except Exception as error:
            busy = type(error).__name__ == "LockNotAvailable"
            left = _leftovers(conn, index)
            try:
                for name in left:
                    conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_quoted(name)}")
            except Exception as drop_error:  # noqa: BLE001 - said in the error that goes up
                if busy and type(drop_error).__name__ == "LockNotAvailable":
                    # the same old snapshot holds the drop too: dropped once it ends
                    # (or first by the next run, said in the stop)
                    while _leftovers(conn, index):
                        wait_a_minute(f"reindex_lock_busy: {index}: invalid copy "
                                      f"{', '.join(left)} left, dropped first by the next run")
                        try:
                            for name in _leftovers(conn, index):
                                conn.execute(
                                    f"DROP INDEX CONCURRENTLY IF EXISTS {_quoted(name)}")
                        except Exception as again:  # noqa: BLE001 - only a lock wait waits
                            if type(again).__name__ != "LockNotAvailable":
                                raise
                else:
                    # the same old transaction blocks the drop: the copy stays invalid
                    # (writers keep it up to date) until the next run drops it first
                    raise RuntimeError(
                        f"reindex_stopped: {index}: {type(error).__name__}; invalid copy "
                        f"{', '.join(left)} left ({type(drop_error).__name__}), dropped "
                        "first by the next run") from error
            if not busy:
                raise
            wait_a_minute(f"reindex_lock_busy: {index}: its lock wait ran out "
                          f"({lock_wait_s} s)")
    after = int(conn.execute("SELECT pg_relation_size(%s::regclass)", (index,)).fetchone()[0])
    out = {"bytes_before": before, "bytes_after": after, "freed_mb": (before - after) >> 20,
           "density": None if density is None else round(density, 1),
           "measured": "pgstatindex" if density is not None else "estimate"}
    if tablespace is not None:
        now = _tablespace_of(conn, index)
        if now != tablespace:   # REINDEX returned without the move: never reported as moved
            raise RuntimeError(f"reindex_not_moved: {index} is in {now}, not {tablespace}")
        out["tablespace"] = now
    return out


def _tablespace_of(conn: Any, relation: str) -> str:
    """The tablespace a relation's files are in (``pg_default`` for the database's own)."""
    return conn.execute(
        "SELECT coalesce(t.spcname, 'pg_default') FROM pg_class c LEFT JOIN pg_tablespace t "
        "ON t.oid = c.reltablespace WHERE c.oid = %s::regclass", (relation,)).fetchone()[0]


def reindex(conn: Any, indexes: str | None = None, skip: str | None = None,
            run: str | None = None, min_mb: str = str(REINDEX_MIN_MB),
            ratio: str = str(REINDEX_SHORTLIST_RATIO),
            max_density: str = str(REINDEX_MAX_DENSITY),
            lock_wait_s: str = str(REINDEX_LOCK_WAIT_S),
            max_load: str = str(REINDEX_MAX_LOAD)) -> Job:
    """``REINDEX INDEX CONCURRENTLY`` per bloated btree index, one at a time (pair with
    ``--workers 1``), lightest first. Named ``indexes``, or every plain btree index of at
    least ``min_mb`` whose size is ``ratio`` times what its rows need (the shortlist); each
    is measured (pgstatindex) before it is rebuilt. Never a table of ``default_skip()``;
    ``skip``: more tables (``schema.table`` or ``schema.prefix*``) never touched. Each slice declares the bytes of the copy it builds
    (estimate plus 20%, capped at the current size, or the current size if no
    estimate is available) in GiB."""
    skips = default_skip() + [x.strip() for x in (skip or "").split(",") if x.strip()]
    for x in skips:   # names only (a trailing * a prefix): they are compared, never run
        if not all(part.replace("_", "").isalnum()
                   for part in x.removesuffix("*").split(".")) or x.count(".") != 1:
            raise ValueError(f"maintenance_bad_name: {x!r}")
    floor = int(float(min_mb) * 1024 * 1024)
    named = _names(indexes, ()) if indexes else None
    found = conn.execute(REINDEX_CANDIDATES_SQL, (0 if named else floor,)).fetchall()
    picked = []
    for index, table, size, need in found:
        if _skipped(table, skips):
            continue
        if named is not None:
            if index in named:
                picked.append((index, int(size), float(need or 0)))
        elif need is not None and size >= float(ratio) * float(need):
            picked.append((index, int(size), float(need)))
    if named is not None:
        missing = sorted(set(named) - {i for i, _, _ in picked})
        if missing:   # gone, skipped, or not a plain valid btree index: said, never dropped
            raise ValueError(f"maintenance_not_reindexable: {', '.join(missing)}")
    args = (float(max_density), int(lock_wait_s), float(max_load), float(REINDEX_LOAD_WAIT_S))
    return Job(name=f"reindex-{_run_name(run)}", order="lightest", slices=[
        Slice(key=index, part=index.split(".", 1)[0], fn=_reindex_one, args=(index, *args),
              weight=size, disk_gb=(min(size, need * 1.2) if need > 0 else size) / 1024 ** 3,
              transactional=False, statement_seconds=0)
        for index, size, need in picked])


def _copy_range(conn: Any, source_dsn: str, table: str, target: str, first: int,
                last: int) -> dict:
    """Blocks [first, last) of ``table`` on the source copied into ``target`` here, in
    this slice's transaction (the checkpoint commits with the rows). The source read is
    one short autocommit statement: no long snapshot on the served database."""
    import psycopg
    rows = 0
    with psycopg.connect(source_dsn, autocommit=True) as src:
        src.execute("SET statement_timeout = '300s'")
        with src.cursor().copy(f"COPY (SELECT * FROM {table} WHERE "
                               f"{ctid_where(first, last)}) TO STDOUT") as out, \
                conn.cursor().copy(f"COPY {target} FROM STDIN") as into:
            for chunk in out:
                data = bytes(chunk)
                into.write(data)
                rows += data.count(b"\n")
    return {"rows": rows}


def copy_sample(conn: Any, source_dsn: str = "", table: str = "", fraction: str = "0.1",
                pages: str = "2000", target: str | None = None,
                run: str | None = None) -> Job:
    """A spread sample (``fraction`` of the heap, every n-th range of ``pages`` blocks) of
    ``table`` on ``source_dsn`` copied into the same-named table of the database the job
    runs on (it must exist with the same columns). Run on the scratch database; the served
    one is only read, in short range reads."""
    import psycopg
    if not source_dsn or not table:
        raise ValueError("maintenance_copy_needs: --opt source_dsn=... --opt table=...")
    (name,) = _names(table, ())
    (into,) = _names(target or name, ())
    share = float(fraction)
    if not 0 < share <= 1:
        raise ValueError("maintenance_fraction: in (0, 1]")
    with psycopg.connect(source_dsn, autocommit=True) as src:
        ranges = block_ranges(src, name, int(pages))
    every = max(1, round(1 / share))
    step = max(1, int(pages))
    # closed ranges of ``pages`` blocks (a sample needs no rows added since): a rerun after
    # the source grew plans the same ranges for the same blocks, so none is copied twice
    picked = [(a, a + step) for a, _b in ranges[::every]]
    return Job(name=f"copy-{name}-{_run_name(run)}", slices=[
        Slice(key=f"{a}", part=name, fn=_copy_range, args=(source_dsn, name, into, a, b),
              weight=b - a)
        for a, b in picked])


# --- autovacuum tuning: idempotent per-table reloptions for high-churn tables ------------


def _parse_reloptions(raw: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not raw:
        return out
    for item in raw:
        if isinstance(item, str) and "=" in item:
            k, v = item.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _reloption_matches(have: str | None, want: float | int) -> bool:
    if have is None:
        return False
    try:
        return abs(float(have) - float(want)) <= 1e-9
    except ValueError:
        return have == str(want)


def _validate_autovacuum_options(options: Mapping[str, float | int]) -> dict[str, float | int]:
    cleaned: dict[str, float | int] = {}
    for key, val in options.items():
        if key not in _ALLOWED_AUTOVACUUM_KEYS:
            raise ValueError(f"maintenance_bad_autovacuum_option: {key!r}")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
            raise ValueError(f"maintenance_bad_autovacuum_value: {key}={val!r}")
        cleaned[key] = val
    if not cleaned:
        raise ValueError("maintenance_no_autovacuum_options")
    return cleaned


def _tune_one_table(conn: Any, table: str, options: Mapping[str, float | int],
                    *, dry_run: bool = False) -> dict[str, Any]:
    opts = _validate_autovacuum_options(options)
    row = conn.execute(
        "SELECT c.oid, c.reloptions FROM pg_class c WHERE c.oid = to_regclass(%s)",
        (table,)).fetchone()
    if row is None or row[0] is None:
        return {"table": table, "status": "missing"}
    have = _parse_reloptions(row[1])
    diff = {k: v for k, v in opts.items() if not _reloption_matches(have.get(k), v)}
    if not diff:
        return {"table": table, "status": "unchanged", "reloptions": have}
    if dry_run:
        return {"table": table, "status": "would_update", "pending": diff, "current": have}
    assigns = ", ".join(f"{k} = {v}" for k, v in opts.items())
    conn.execute(f"ALTER TABLE {_quoted(table)} SET ({assigns})")
    return {"table": table, "status": "updated", "applied": dict(opts), "previous": have}


def ensure_autovacuum_tuning(
    conn: Any,
    tables: Sequence[str] | str | None = None,
    *,
    options: Mapping[str, float | int] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently apply custom autovacuum reloptions to high-churn tables.

    Tables that do not exist in the current database are reported as ``missing``; tables
    whose ``reloptions`` already match are reported as ``unchanged`` without issuing
    ``ALTER TABLE``.
    """
    if isinstance(tables, str) or tables is None:
        names = _names(tables, AUTOVACUUM_TUNED_TABLES)
    else:
        names = _names(",".join(tables), AUTOVACUUM_TUNED_TABLES)
    opts = _validate_autovacuum_options(
        AUTOVACUUM_RELOPTIONS if options is None else options)
    results: dict[str, dict[str, Any]] = {}
    counts = {"updated": 0, "would_update": 0, "unchanged": 0, "missing": 0}
    for table in names:
        res = _tune_one_table(conn, table, opts, dry_run=dry_run)
        results[table] = res
        counts[res["status"]] = counts.get(res["status"], 0) + 1
    return {
        "dry_run": bool(dry_run),
        "options": opts,
        "counts": counts,
        "tables": results,
    }


def autovacuum_tuning(conn: Any, tables: str | None = None, run: str | None = None,
                      dry_run: str = "0") -> Job:
    """Chunked job: apply :data:`AUTOVACUUM_RELOPTIONS` to :data:`AUTOVACUUM_TUNED_TABLES`."""
    names = _names(tables, AUTOVACUUM_TUNED_TABLES)
    opts = dict(AUTOVACUUM_RELOPTIONS)
    is_dry = dry_run not in ("0", "", "false", "False")
    return Job(name=f"autovacuum-tuning-{_run_name(run)}", slices=[
        Slice(key=table, part=table.split(".", 1)[0], fn=_tune_one_table,
              args=(table, opts), transactional=False, statement_seconds=30)
        if not is_dry else
        Slice(key=table, part=table.split(".", 1)[0],
              fn=lambda c, t, o: _tune_one_table(c, t, o, dry_run=True),
              args=(table, opts), transactional=False, statement_seconds=30)
        for table in names])


# --- automated bloat-threshold repack ----------------------------------------------------

BLOAT_CANDIDATES_SQL = """
SELECT n.nspname || '.' || c.relname AS table_name,
       pg_total_relation_size(c.oid) AS total_bytes,
       pg_relation_size(c.oid) AS heap_bytes,
       COALESCE(st.n_live_tup, 0) AS n_live_tup,
       COALESCE(st.n_dead_tup, 0) AS n_dead_tup
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_stat_user_tables st ON st.relid = c.oid
WHERE c.relkind = 'r'
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND pg_total_relation_size(c.oid) >= %s
  AND pg_relation_size(c.oid) >= %s
  AND EXISTS (
      SELECT 1 FROM pg_index i
      WHERE i.indrelid = c.oid AND i.indisvalid
        AND (i.indisprimary OR (
            i.indisunique AND NOT EXISTS (
                SELECT 1 FROM unnest(i.indkey) k
                JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k
                WHERE NOT a.attnotnull
            )
        ))
  )
ORDER BY pg_total_relation_size(c.oid) ASC"""


def _table_bloat_pct(conn: Any, table: str, n_live: int, n_dead: int) -> tuple[float, str]:
    """Estimate dead/bloat share (%) for ``table``.

    Uses ``pgstattuple_approx`` when available and permitted (wrapped in a savepoint if
    inside a transaction so ``UndefinedFunction`` / ``InsufficientPrivilege`` never aborts
    an open transaction). Falls back cleanly to ``pg_stat_user_tables`` dead-tuple ratio
    (``n_dead_tup / (n_live_tup + n_dead_tup)``), never unadjusted ``pg_stats.avg_width``.
    """
    in_tx = not bool(getattr(conn, "autocommit", True))
    row = None
    try:
        if in_tx:
            conn.execute("SAVEPOINT _plx_bloat_probe")
        row = conn.execute(
            "SELECT dead_tuple_percent, approx_free_percent "
            "FROM pgstattuple_approx(%s::regclass)", (table,)).fetchone()
        if in_tx:
            conn.execute("RELEASE SAVEPOINT _plx_bloat_probe")
    except Exception as error:  # noqa: BLE001 - missing/unprivileged pgstattuple falls back cleanly
        if type(error).__name__ not in ("UndefinedFunction", "InsufficientPrivilege"):
            raise
        if in_tx:
            conn.execute("ROLLBACK TO SAVEPOINT _plx_bloat_probe")
            conn.execute("RELEASE SAVEPOINT _plx_bloat_probe")
        row = None
    if row is not None and row[0] is not None and row[1] is not None:
        return round(min(100.0, max(0.0, float(row[0]) + float(row[1]))), 1), "pgstattuple_approx"
    total_tup = max(0, int(n_live)) + max(0, int(n_dead))
    dead_pct = (100.0 * max(0, int(n_dead)) / total_tup) if total_tup > 0 else 0.0
    return round(min(100.0, dead_pct), 1), "pg_stat_dead_ratio"


def find_bloated_tables(
    conn: Any,
    *,
    min_gib: float = BLOAT_REPACK_MIN_GIB,
    min_heap_gib: float = BLOAT_REPACK_MIN_HEAP_GIB,
    min_reclaim_gib: float = BLOAT_REPACK_MIN_RECLAIM_GIB,
    min_bloat_pct: float = BLOAT_REPACK_MIN_PCT,
    skip: Sequence[str] | str | None = None,
    tables: str | None = None,
) -> list[dict[str, Any]]:
    """Return repack-eligible tables exceeding ``min_gib`` GiB total, ``min_heap_gib`` GiB
    heap, ``min_bloat_pct``% estimated dead/bloat share, and ``min_reclaim_gib`` GiB
    estimated reclaimable heap bytes, lightest first, honoring ``default_skip()``."""
    extra_skip = ([x.strip() for x in skip.split(",") if x.strip()]
                  if isinstance(skip, str) else list(skip or ()))
    skips = default_skip() + extra_skip
    for x in skips:
        if not all(part.replace("_", "").isalnum()
                   for part in x.removesuffix("*").split(".")) or x.count(".") != 1:
            raise ValueError(f"maintenance_bad_name: {x!r}")
    named = set(_names(tables, ())) if tables else None
    min_bytes = int(max(0.0, float(min_gib)) * 1024 ** 3)
    min_heap_bytes = int(max(0.0, float(min_heap_gib)) * 1024 ** 3)
    min_reclaim_bytes = int(max(0.0, float(min_reclaim_gib)) * 1024 ** 3)
    rows = conn.execute(
        BLOAT_CANDIDATES_SQL,
        (0 if named is not None else min_bytes, 0 if named is not None else min_heap_bytes),
    ).fetchall()
    picked: list[dict[str, Any]] = []
    for table, total_b, heap_b, n_live, n_dead in rows:
        if _skipped(table, skips):
            continue
        if named is not None and table not in named:
            continue
        total_b = int(total_b)
        heap_b = int(heap_b)
        if named is None and (total_b <= min_bytes or heap_b <= min_heap_bytes):
            continue
        bloat_pct, method = _table_bloat_pct(conn, table, int(n_live), int(n_dead))
        reclaim_bytes = int(heap_b * (bloat_pct / 100.0))
        if bloat_pct > float(min_bloat_pct) and (named is not None or reclaim_bytes >= min_reclaim_bytes):
            picked.append({
                "table": table,
                "total_bytes": total_b,
                "heap_bytes": heap_b,
                "reclaimable_bytes": reclaim_bytes,
                "bloat_pct": bloat_pct,
                "measured": method,
                "n_live_tup": int(n_live),
                "n_dead_tup": int(n_dead),
            })
    return picked


def _repack_bloated_one(
    conn: Any,
    table: str,
    jobs: int,
    wait_timeout: int,
    max_load: float,
    load_wait_s: float,
    disk_path: str = "/data",
    disk_floor_gb: float | None = None,
    dry_run: bool = False,
    *,
    load: Any = None,
    sleep: Any = None,
    free_gb: Any = None,
    window_check: Any = None,
    repack_fn: Any = None,
    budget_environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run ``pg_repack`` on one bloated table only when window locks are clear, peak space
    is reserved above ``disk_budget``'s 60 GB floor, box load is ``< max_load``, and
    standby WAL lag is within budget.

    Never returns a fake "skipped" dict for ``window_held`` or ``disk_floor`` (which would
    poison the chunked checkpoint for the day): raises so the slice is not marked done.
    """
    import time as _time
    load = load or _load
    sleep = sleep or _time.sleep
    env = os.environ if budget_environ is None else budget_environ

    before = _sizes(conn, [table]).get(table)
    if before is None:
        return {"skipped": "table_gone"}

    win_hook = window_check or window_free(job="pg-upkeep")
    win_reason = win_hook(Slice(key=table, part=table, disk_gb=before / 1024 ** 3), [])
    if win_reason:
        raise RuntimeError(f"bloat_repack_window_held: {win_reason}")

    need_gb = before / 1024 ** 3
    if free_gb is not None or disk_floor_gb is not None:
        floor = disk_budget.floor_gb(env) if disk_floor_gb is None else float(disk_floor_gb)
        avail_gb = float((free_gb or (lambda p: shutil.disk_usage(p).free / 1024 ** 3))(disk_path))
        if avail_gb - need_gb < floor:
            raise disk_budget.Refused(f"bloat-repack:{table}", need_gb, avail_gb - floor)
        reserved = False
    elif dry_run:
        st = disk_budget.status(path=disk_path, environ=env)
        if st["available_gb"] < need_gb:
            raise disk_budget.Refused(f"bloat-repack:{table}", need_gb, st["available_gb"])
        reserved = False
    else:
        disk_budget.reserve(f"bloat-repack:{table}", need_gb, ttl_s=7200,
                            path=disk_path, environ=env)
        reserved = True

    try:
        waited = 0.0
        while load() >= max_load:
            if waited >= load_wait_s:
                raise DeferResumable(
                    f"bloat_repack_load_high: load {load():.1f} >= {max_load:g} for {waited:.0f} s")
            sleep(60)
            waited += 60

        if dry_run:
            return {"dry_run": True, "table": table, "bytes_before": before, "would_repack": True}

        wal_budget.Budget.for_conn(conn, job=f"repack {table}").wait(
            max_seconds=wal_budget.max_wait_seconds())
        runner = repack_fn or _repack_one
        return runner(conn, table, jobs, wait_timeout)
    finally:
        if reserved:
            disk_budget.release(f"bloat-repack:{table}", environ=env)


def bloat_repack(
    conn: Any,
    tables: str | None = None,
    skip: str | None = None,
    run: str | None = None,
    min_gib: str = str(BLOAT_REPACK_MIN_GIB),
    min_heap_gib: str = str(BLOAT_REPACK_MIN_HEAP_GIB),
    min_reclaim_gib: str = str(BLOAT_REPACK_MIN_RECLAIM_GIB),
    min_bloat_pct: str = str(BLOAT_REPACK_MIN_PCT),
    jobs: str = "2",
    wait_timeout: str = "60",
    max_load: str = str(BLOAT_REPACK_MAX_LOAD),
    disk_path: str = "/data",
    dry_run: str = "0",
) -> Job:
    """Chunked job: safe ``pg_repack`` for tables exceeding ``min_gib`` GiB total (default 5),
    ``min_heap_gib`` GiB heap (default 2), ``>min_bloat_pct``% (default 35%) estimated
    dead/bloat share, and ``min_reclaim_gib`` GiB reclaimable heap (default 1), lightest first.

    Respects ``disk_budget``'s 60 GB floor, load ``<12``, ``ontology.window_lock``, and
    ``wal_budget``.
    """
    candidates = find_bloated_tables(
        conn, min_gib=float(min_gib), min_heap_gib=float(min_heap_gib),
        min_reclaim_gib=float(min_reclaim_gib), min_bloat_pct=float(min_bloat_pct),
        skip=skip, tables=tables)
    is_dry = dry_run not in ("0", "", "false", "False")
    args = (int(jobs), int(wait_timeout), float(max_load),
            float(BLOAT_REPACK_LOAD_WAIT_S), disk_path, None, is_dry)
    return Job(
        name=f"bloat-repack-{_run_name(run)}",
        order="lightest",
        info={"candidates": candidates, "min_gib": float(min_gib),
              "min_heap_gib": float(min_heap_gib),
              "min_reclaim_gib": float(min_reclaim_gib),
              "min_bloat_pct": float(min_bloat_pct)},
        slices=[
            Slice(key=item["table"], part=item["table"], fn=_repack_bloated_one,
                  args=(item["table"], *args), weight=item["total_bytes"],
                  disk_gb=item["total_bytes"] / 1024 ** 3,
                  transactional=False, statement_seconds=0)
            for item in candidates
        ],
    )


# --- ontology.applied_owned cursor-aware retention pruning -------------------------------
# ontology.applied_owned logs every object replaced by each applied delta layer (+0.9 GB/day,
# 4.8 GB / 11M rows live) and previously had no retention pruning. Active consumers advance
# integer ``{"through": <seq>}`` cursors in ``ontology.store_meta`` (whole_steps,
# whole_steps:with_people, whole_steps:people_directory, whole_steps:sender_parties) and
# ``catch_up_pg_facts`` reads recent delta layers from ``ontology.load_state``. We prune ONLY
# rows strictly below MIN(active cursors) minus a generous safety margin AND strictly older
# than the retention window, in small batched transactions so nothing unconsumed is ever
# deleted and locks/WAL stay minimal.

APPLIED_OWNED_SAFETY_MARGIN_ROWS = 500_000
APPLIED_OWNED_RETENTION_HOURS = 48.0
APPLIED_OWNED_BATCH_SIZE = 25_000
APPLIED_OWNED_MAX_DELETE_ROWS = 2_000_000
APPLIED_OWNED_LOCK_TIMEOUT_MS = 5000
APPLIED_OWNED_STATEMENT_TIMEOUT_MS = 30_000
APPLIED_OWNED_CORE_CURSORS: tuple[str, ...] = ("whole_steps",)


def _assert_batch_ready(conn: Any) -> None:
    """Require autocommit or an IDLE transaction so batched deletes commit independently
    instead of collapsing into one giant uncommitted SAVEPOINT transaction."""
    if getattr(conn, "autocommit", False):
        return
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None) if info is not None else None
    # psycopg pq.TransactionStatus.IDLE == 0
    if tx_status is None or int(tx_status) != 0:
        raise RuntimeError(
            "applied_owned_prune_open_tx: prune_applied_owned requires autocommit=True "
            "or an idle connection so each batch commits independently"
        )


def applied_owned_cursors(conn: Any) -> tuple[dict[str, int], list[str]]:
    """Discover all ``applied_owned`` seq cursors recorded in ``ontology.store_meta``.

    Filters in SQL so multi-megabyte non-cursor rows (such as ``source_condition_unmet``)
    are never fetched or JSON-parsed. Every ``whole_steps`` / ``whole_steps:*`` entry MUST
    carry a valid non-negative integer ``through`` watermark; any other small JSON object
    entry carrying a ``through`` key is also discovered so future consumers are automatically
    respected. Returns ``(cursors, invalid)``; a non-empty ``invalid`` list causes pruning to
    fail closed.
    """
    rows = conn.execute(
        "SELECT key, value FROM ontology.store_meta "
        "WHERE key = 'whole_steps' "
        "   OR key LIKE 'whole_steps:%' "
        "   OR (length(value) <= 65536 AND left(ltrim(value), 1) = '{') "
        "ORDER BY key"
    ).fetchall()
    cursors: dict[str, int] = {}
    invalid: list[str] = []
    for key, raw in rows:
        is_step_key = key == "whole_steps" or key.startswith("whole_steps:")
        if not is_step_key and not (isinstance(raw, str) and raw.lstrip().startswith("{")):
            continue
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            if is_step_key:
                invalid.append(str(key))
            continue
        if not isinstance(parsed, dict):
            if is_step_key:
                invalid.append(str(key))
            continue
        if "through" not in parsed:
            if is_step_key:
                invalid.append(str(key))
            continue
        through = parsed["through"]
        if isinstance(through, bool) or not isinstance(through, int) or through < 0:
            invalid.append(str(key))
            continue
        cursors[str(key)] = int(through)
    return cursors, invalid


def applied_owned_cutoff(
    conn: Any,
    *,
    safety_margin_rows: int = APPLIED_OWNED_SAFETY_MARGIN_ROWS,
    retention_hours: float = APPLIED_OWNED_RETENTION_HOURS,
    lock_timeout_ms: int = APPLIED_OWNED_LOCK_TIMEOUT_MS,
    statement_timeout_ms: int = APPLIED_OWNED_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Compute the strict fail-closed pruning cutoff for ``ontology.applied_owned``.

    Fails closed when:
      * ``ontology.applied_owned`` or ``ontology.store_meta`` is missing;
      * ``ontology.store_meta`` holds ``migration_in_progress``;
      * any cursor is malformed or missing, or core cursor ``whole_steps`` is absent;
      * ``retention_hours > 0`` and ``ontology.load_state`` is missing.

    Never returns a cutoff at or above any active cursor, at or above ``max(seq)`` (preserving
    ``max(seq)`` watermarks for ``migrate_chunks`` / ``ontology_migrate``), or inside the
    ``retention_hours`` window of recent ``delta:*`` layers in ``ontology.load_state``.
    """
    if isinstance(safety_margin_rows, bool) or int(safety_margin_rows) < 0:
        raise ValueError(f"applied_owned_bad_margin: {safety_margin_rows!r}")
    if isinstance(retention_hours, bool) or float(retention_hours) < 0:
        raise ValueError(f"applied_owned_bad_retention_hours: {retention_hours!r}")

    with conn.transaction():
        conn.execute(f"SET LOCAL lock_timeout = '{max(0, int(lock_timeout_ms))}ms'")
        conn.execute(f"SET LOCAL statement_timeout = '{max(0, int(statement_timeout_ms))}ms'")
        has_tables = conn.execute(
            "SELECT to_regclass('ontology.applied_owned') IS NOT NULL "
            "AND to_regclass('ontology.store_meta') IS NOT NULL"
        ).fetchone()[0]
        if not has_tables:
            return {"status": "missing", "cutoff_seq": 0}

        in_progress = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM ontology.store_meta WHERE key = 'migration_in_progress')"
        ).fetchone()[0]
        if in_progress:
            return {"status": "migration_in_progress", "cutoff_seq": 0}

        cursors, invalid = applied_owned_cursors(conn)
        if invalid:
            return {
                "status": "invalid_cursor",
                "invalid_cursors": invalid,
                "cursors": cursors,
                "cutoff_seq": 0,
            }
        if not cursors:
            return {"status": "no_cursors", "cursors": {}, "cutoff_seq": 0}
        missing_core = [k for k in APPLIED_OWNED_CORE_CURSORS if k not in cursors]
        if missing_core:
            return {
                "status": "missing_core_cursors",
                "missing_core_cursors": missing_core,
                "cursors": cursors,
                "cutoff_seq": 0,
            }

        min_seq, max_seq = conn.execute(
            "SELECT min(seq), max(seq) FROM ontology.applied_owned"
        ).fetchone()
        if min_seq is None or max_seq is None:
            return {
                "status": "empty",
                "cursors": cursors,
                "min_cursor_seq": min(cursors.values()),
                "cutoff_seq": 0,
            }
        min_seq, max_seq = int(min_seq), int(max_seq)
        min_cursor_seq = min(cursors.values())

        recent_min_seq: int | None = None
        if float(retention_hours) > 0:
            has_load_state = conn.execute(
                "SELECT to_regclass('ontology.load_state') IS NOT NULL"
            ).fetchone()[0]
            if not has_load_state:
                return {
                    "status": "missing_load_state",
                    "cursors": cursors,
                    "min_cursor_seq": min_cursor_seq,
                    "cutoff_seq": 0,
                }
            row = conn.execute(
                "WITH recent AS ("
                "  SELECT substr(name, 7) AS layer FROM ontology.load_state "
                "  WHERE name LIKE 'delta:%%' "
                "    AND updated_at >= now() - make_interval(secs => %s)"
                ") "
                "SELECT min(a.seq) FROM ontology.applied_owned a "
                "JOIN recent r ON r.layer = a.layer",
                (float(retention_hours) * 3600.0,),
            ).fetchone()
            if row and row[0] is not None:
                recent_min_seq = int(row[0])

    # Always keep at least 1 row below min_cursor_seq and max_seq even when safety_margin_rows=0
    margin = max(1, int(safety_margin_rows))
    bounds = [min_cursor_seq - margin, max_seq - margin]
    if recent_min_seq is not None:
        bounds.append(recent_min_seq - 1)
    cutoff_seq = min(bounds)

    base = {
        "cursors": cursors,
        "min_cursor_seq": min_cursor_seq,
        "min_seq": min_seq,
        "max_seq": max_seq,
        "recent_min_seq": recent_min_seq,
        "safety_margin_rows": int(safety_margin_rows),
        "retention_hours": float(retention_hours),
        "cutoff_seq": max(0, cutoff_seq),
    }
    if cutoff_seq <= 0 or cutoff_seq < min_seq:
        return {**base, "status": "nothing_to_prune"}
    return {**base, "status": "ready"}


def prune_applied_owned(
    conn: Any,
    *,
    safety_margin_rows: int = APPLIED_OWNED_SAFETY_MARGIN_ROWS,
    retention_hours: float = APPLIED_OWNED_RETENTION_HOURS,
    batch_size: int = APPLIED_OWNED_BATCH_SIZE,
    max_delete_rows: int = APPLIED_OWNED_MAX_DELETE_ROWS,
    lock_timeout_ms: int = APPLIED_OWNED_LOCK_TIMEOUT_MS,
    statement_timeout_ms: int = APPLIED_OWNED_STATEMENT_TIMEOUT_MS,
    dry_run: bool = False,
    check_wal_budget: bool = True,
    vacuum: bool = False,
) -> dict[str, Any]:
    """Delete safely-consumed rows from ``ontology.applied_owned`` in small independently
    committed batched transactions. Never deletes any row at or above
    ``MIN(active_cursor_seq)``, never deletes ``max(seq)``, and preserves all delta layers
    applied within ``retention_hours``."""
    batch = int(batch_size)
    cap = int(max_delete_rows)
    if batch < 1:
        raise ValueError(f"applied_owned_bad_batch_size: {batch_size!r}")
    if cap < 1:
        raise ValueError(f"applied_owned_bad_max_delete: {max_delete_rows!r}")

    if not dry_run:
        _assert_batch_ready(conn)

    plan = applied_owned_cutoff(
        conn,
        safety_margin_rows=safety_margin_rows,
        retention_hours=retention_hours,
        lock_timeout_ms=lock_timeout_ms,
        statement_timeout_ms=statement_timeout_ms,
    )
    if plan["status"] != "ready":
        return {**plan, "dry_run": bool(dry_run), "deleted": 0, "batches": 0, "capped": False}

    cutoff = int(plan["cutoff_seq"])
    if dry_run:
        with conn.transaction():
            conn.execute(f"SET LOCAL lock_timeout = '{max(0, int(lock_timeout_ms))}ms'")
            conn.execute(f"SET LOCAL statement_timeout = '{max(0, int(statement_timeout_ms))}ms'")
            eligible = int(conn.execute(
                "SELECT count(*) FROM ontology.applied_owned WHERE seq <= %s", (cutoff,)
            ).fetchone()[0])
        return {
            **plan,
            "status": "dry_run",
            "dry_run": True,
            "eligible": eligible,
            "deleted": 0,
            "batches": 0,
            "capped": eligible > cap,
        }

    deleted = 0
    batches = 0
    capped = False
    while deleted < cap:
        _assert_batch_ready(conn)
        take = min(batch, cap - deleted)
        if check_wal_budget:
            wal_budget.Budget.for_conn(conn, job="prune applied_owned").wait(
                max_seconds=wal_budget.max_wait_seconds()
            )
        with conn.transaction():
            conn.execute(f"SET LOCAL lock_timeout = '{max(0, int(lock_timeout_ms))}ms'")
            conn.execute(f"SET LOCAL statement_timeout = '{max(0, int(statement_timeout_ms))}ms'")
            cur = conn.execute(
                "DELETE FROM ontology.applied_owned "
                "WHERE seq IN ("
                "  SELECT seq FROM ontology.applied_owned "
                "  WHERE seq <= %s ORDER BY seq ASC LIMIT %s"
                ")",
                (cutoff, take),
            )
            n = int(cur.rowcount or 0)
        deleted += n
        if n > 0:
            batches += 1
        if n < take:
            break
    else:
        with conn.transaction():
            conn.execute(f"SET LOCAL lock_timeout = '{max(0, int(lock_timeout_ms))}ms'")
            conn.execute(f"SET LOCAL statement_timeout = '{max(0, int(statement_timeout_ms))}ms'")
            still_left = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM ontology.applied_owned WHERE seq <= %s)",
                (cutoff,),
            ).fetchone()[0]
        capped = bool(still_left)

    vacuumed = False
    if vacuum and deleted > 0 and getattr(conn, "autocommit", False):
        conn.execute("VACUUM (ANALYZE) ontology.applied_owned")
        vacuumed = True

    return {
        **plan,
        "status": "pruned" if deleted > 0 else "nothing_to_prune",
        "dry_run": False,
        "deleted": deleted,
        "batches": batches,
        "capped": capped,
        "vacuumed": vacuumed,
    }


def applied_owned_prune(
    conn: Any,
    run: str | None = None,
    safety_margin_rows: str = str(APPLIED_OWNED_SAFETY_MARGIN_ROWS),
    retention_hours: str = str(APPLIED_OWNED_RETENTION_HOURS),
    batch_size: str = str(APPLIED_OWNED_BATCH_SIZE),
    max_delete_rows: str = str(APPLIED_OWNED_MAX_DELETE_ROWS),
    dry_run: str = "0",
    vacuum: str = "0",
) -> Job:
    """Chunked job: safe batched cursor-aware retention pruning for ``ontology.applied_owned``."""
    is_dry = dry_run not in ("0", "", "false", "False")
    do_vac = vacuum not in ("0", "", "false", "False")
    args = (
        int(safety_margin_rows),
        float(retention_hours),
        int(batch_size),
        int(max_delete_rows),
        is_dry,
        do_vac,
    )

    def _run_prune(c: Any, margin: int, hours: float, bsize: int, cap: int,
                   dry: bool, vac: bool) -> dict[str, Any]:
        return prune_applied_owned(
            c,
            safety_margin_rows=margin,
            retention_hours=hours,
            batch_size=bsize,
            max_delete_rows=cap,
            dry_run=dry,
            vacuum=vac,
        )

    return Job(
        name=f"applied-owned-prune-{_run_name(run)}",
        slices=[
            Slice(
                key="ontology.applied_owned",
                part="ontology",
                fn=_run_prune,
                args=args,
                transactional=False,
                statement_seconds=30,
            )
        ],
    )
