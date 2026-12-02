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
``--disk-floor-gb 30`` a table starts only when free space stays above its size + 30 GB;
the lightest go first, so space they free lets the bigger ones in.
"""
from __future__ import annotations

from datetime import datetime
import os
import subprocess
from typing import Any
from zoneinfo import ZoneInfo

from operating.pg.chunked import Job, Slice, block_ranges, ctid_where
from operating.pg import wal_budget

REPACK_TABLES = ("ontology.event_objects", "ontology.value_sources", "ontology.events",
                 "ontology.text_fields", "ontology.objects", "ontology.identifiers",
                 "ontology.object_versions")
VACUUM_TABLES = ("ontology.link_rows", "ontology.value_cells", "ontology.value_sources",
                 "ontology.object_versions", "ontology.identifiers", "ontology.events",
                 "ontology.event_objects")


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
    done = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if done.returncode != 0:
        # the error class only in the checkpointless failure (its text may name objects)
        raise RuntimeError(f"pg_repack_failed: rc={done.returncode} "
                           f"{(done.stderr or '').strip().splitlines()[-1:]!s:.200}")
    after = _sizes(conn, [table]).get(table, before)
    return {"bytes_before": before, "bytes_after": after, "freed_mb": (before - after) >> 20}


def repack(conn: Any, tables: str | None = None, run: str | None = None, jobs: str = "2",
           wait_timeout: str = "60") -> Job:
    """pg_repack per table, lightest first, each slice declaring the table's size as the
    disk it takes (pair with ``--disk-floor-gb``)."""
    sizes = _sizes(conn, _names(tables, REPACK_TABLES))
    return Job(name=f"repack-{_run_name(run)}", order="lightest", slices=[
        Slice(key=table, part=table, fn=_repack_one, args=(table, int(jobs),
                                                           int(wait_timeout)),
              weight=size, disk_gb=size / 1e9, transactional=False, statement_seconds=0)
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
REINDEX_SHORTLIST_RATIO = 2.0  # size over the estimate from its rows (pg_stats widths)
REINDEX_MAX_DENSITY = 50.0    # measured used share (%) under which it is rebuilt; fresh ~90
REINDEX_LOCK_WAIT_S = 120     # each lock or older-transaction wait; the runner retries 3x
REINDEX_MAX_LOAD = 12.0       # the box's background-load line (zzz-box-protect ExecCondition)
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


def _reindex_one(conn: Any, index: str, max_density: float, lock_wait_s: int,
                 max_load: float, load_wait_s: float,
                 load: Any = None, sleep: Any = None) -> dict:
    """One index: measured, then rebuilt with ``REINDEX INDEX CONCURRENTLY`` (readers and
    writers go on; it waits for older transactions) once the box's load is under
    ``max_load`` and the standby's WAL lag under the WAL budget. A failed rebuild's invalid
    copy is dropped before the error goes up, or, when the same old transaction blocks the
    drop, named in the error and dropped first by the next run (the slice fails: the run
    exits 1, its unit alarms)."""
    import time as _time
    load, sleep = load or _load, sleep or _time.sleep
    if conn.execute("SELECT to_regclass(%s) IS NULL", (index,)).fetchone()[0]:
        return {"skipped": "index_gone"}
    conn.execute(f"SET lock_timeout = {int(lock_wait_s * 1000)}")
    for left in _leftovers(conn, index):   # an earlier run's, its drop then refused
        conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_quoted(left)}")
    before = int(conn.execute("SELECT pg_relation_size(%s::regclass)", (index,)).fetchone()[0])
    density = _density(conn, index)
    if density is not None and density >= max_density:
        return {"skipped": "dense", "density": round(density, 1), "bytes_before": before}
    waited = 0.0
    while load() >= max_load:
        if waited >= load_wait_s:
            raise RuntimeError(f"reindex_load_high: load {load():.1f} >= {max_load:g} for "
                               f"{waited:.0f} s")
        sleep(60)
        waited += 60
    wal_budget.Budget.for_conn(conn, job=f"reindex {index}").wait(
        max_seconds=wal_budget.max_wait_seconds())
    conn.execute(f"SET lock_timeout = {int(lock_wait_s * 1000)}")
    try:
        conn.execute(f"REINDEX INDEX CONCURRENTLY {_quoted(index)}")
    except Exception as error:
        left = _leftovers(conn, index)
        try:
            for name in left:
                conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_quoted(name)}")
        except Exception as drop_error:  # noqa: BLE001 - said in the error that goes up
            # the same old transaction blocks the drop: the copy stays invalid (writers
            # keep it up to date) until the next run drops it first
            raise RuntimeError(
                f"reindex_stopped: {index}: {type(error).__name__}; invalid copy "
                f"{', '.join(left)} left ({type(drop_error).__name__}), dropped first by "
                "the next run") from error
        raise
    after = int(conn.execute("SELECT pg_relation_size(%s::regclass)", (index,)).fetchone()[0])
    return {"bytes_before": before, "bytes_after": after, "freed_mb": (before - after) >> 20,
            "density": None if density is None else round(density, 1),
            "measured": "pgstatindex" if density is not None else "estimate"}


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
    (the estimate, at most the index's size) as its disk."""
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
              weight=size, disk_gb=min(size, max(need, 1.0) * 1.2) / 1e9,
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
