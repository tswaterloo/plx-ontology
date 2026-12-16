"""The link slice kept in Postgres (migration 0028, CC-P-07): ``refresh``, ``fold_layer``,
``status``, ``start_rebuild`` and ``undo``.

``ontology.link_marks`` holds, per link type and markings, the latest end of its rows and of
each gated evidence handle they cite: the facts ``ontology_tools_traverse._slices("link")``
reads, which every host's first read of a data version otherwise read off the whole of
``ontology.link_rows`` (45M rows, 76 GB). No trigger keeps them: a reader takes them only
while ``ontology.link_marks_vouched`` holds (the state kept for its gated schemes at the
data version, generation and link_rows change counter Postgres has now: migration 0028),
and reads link_rows as before otherwise.

**Refresh** (one refresher at a time, a session advisory lock ``LOCK``): a shadow build the
delta layers keep running beside, then a swap that holds them off for seconds.

1. *Start*, under the delta layers' lock (``WRITERS_LOCK``, the one
   ``ontology_delta.apply_layer`` and the mail purge take), held for one short transaction:
   the change counter, data version and generation read into the build record
   (``ontology.link_marks_build``, migration 0032; made here when missing), an empty
   catch-up table (``link_marks_catchup``) and staging table (``link_marks_parts``, no
   index) made, the state set ``building``.
2. *Read*, no lock held: the slice of link_rows, one link-id range at a time on ``workers``
   connections, each range's rows grouped and appended to the staging table. No worker
   writes a key another may write (no unique index there; the 11-15 5:57 AM ET build died
   of ``DeadlockDetected`` between its own workers' ``INSERT ... ON CONFLICT``).
   Meanwhile each delta layer, in its own transaction (``layer_start``/``fold_layer``),
   appends the records it owns to the catch-up table and moves the build's counter and
   data version on to its own when the counter it found was the build's (the chain); a
   counter it did not find there (a train, the purge, any write outside a layer) breaks
   the build (``broken``), which stops reading at once.
3. *Merge*, no lock held: the staged rows grouped into ``link_marks_next`` and its key
   added; the catch-up records so far folded into it.
4. *Swap*, under ``WRITERS_LOCK`` (seconds): the catch-up records the last layers added
   folded in; when the build's chain is whole (the counter and data version Postgres has
   now are the ones the last layer left, the generation the start's), in one transaction
   the old table dropped, ``link_marks_next`` renamed in its place (its owner and grants
   the old one's) and the state set ``kept``. Readers see the old state (not ``kept``)
   or the new table kept, never a mix.

**Incremental** (migration 0109): Postgres logs the link types every statement on link_rows
changed (``ontology.link_marks_dirty``, statement triggers with transition tables; a write
to a partition itself or a TRUNCATE logs every type). At the start, under the writers'
lock, ``_incremental_plan`` reads that log: when the kept table is the last kept build's
(the same basis: this module's SQL, the reader's skeleton and odd-text SQL and the SQL
functions composing the facts; the same gated schemes, partitions and files) and every
logged row names a type, only those types are read (step 2 with ``link_type = ANY``, by
their partitions' type index; the same query, so a type's facts are the full build's),
then, still under no lock, only missing, changed and obsolete marks written, one key range
of a type per statement and transaction on ``workers`` connections (readers do not take it
while the state is ``building``; ``_merge_changed_types``) and the catch-up folded in; the
swap only moves the state. Else a full build, its reason on the build record
(``full_why``). A kept build takes the log rows it started from off; a delta layer whose
links the slice carried takes its own off (``fold_layer``); a build that failed after
counting layers in logs every type (``_drop_work``). ``refresh --full`` forces a full one.

A build that fails at any step (an error, a broken chain, a lock it could not get) stamps
``failed_at`` and ``why`` on the build record (columns, never text to parse) and drops its
tables; ``refresh_if_stale(retry_after=...)`` waits that long after it, and after the start
of a build no refresher still holds the lock for (killed).

**Fold** (``fold_layer``, in a delta layer's own transaction): when the facts were current
before the layer wrote anything, the links of the records it owns are added (raised, never
lowered) and the state moved to the layer's data version and the counter with its own
writes counted, so a delta keeps them current without a refresh.

**Who builds**: the first build is run on purpose (``python3 -m operating.pg.link_marks
refresh``; on the box ``/data/scratch/cfg/link_marks_build.sh``), never inside a delta
cycle. Once a build has kept it, a layer that finds it not current (a train, the purge)
starts one rebuild in a process of its own (``start_rebuild``: detached, at most once per
``RETRY_SECONDS`` after a failure) and goes on; trains' command lines refresh after they
apply (``after_apply``); an API start asks only when its role may write the rows.

Stdlib and psycopg. ``python3 -m operating.pg.link_marks status|refresh|adopt|undo
[--workers N] [--if-stale] [--retry-after S] [--full]``.
"""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_for
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Sequence

LOCK = "hashtext('ontology.link_marks')"
SETTLE_SECONDS = 11.0   # past PGSTAT_IDLE_INTERVAL (10 s): a commit's counts are flushed
# the delta layers' lock (``ontology_delta.apply_layer``, ``mail_exclusion_purge``): held by a
# refresh for its start and its swap only (seconds), never while it reads link_rows
WRITERS_LOCK = "hashtext('ontology_delta')"
WRITERS_WAIT_SECONDS = 600   # the longest a refresh waits for a layer under way to commit
SWAP_LOCK_TIMEOUT_MS = 3000  # the longest the swap waits for a reader of the old table
SWAP_TRIES = 10
LAYER_SETTLE_SECONDS = 2.0   # a layer's wait for the last commit's counts (no build: none)
RETRY_SECONDS = 3600         # a rebuild after one that failed: not sooner
# an active build record older than this is taken as dead even while its refresher's lock
# is held (a hung process); one whose lock nobody holds is dead at once (``_reset_dead``)
STALE_ACTIVE_SECONDS = 6 * 3600
DEAD = "build stopped without finishing (no refresher holds its lock)"
STALE = f"build still active after {STALE_ACTIVE_SECONDS} s: taken as stalled"
WORKERS = max(1, min(int(os.environ.get("PLX_LINK_MARKS_WORKERS", "4") or "4"), os.cpu_count() or 4))
BROKEN = "link_rows written outside a delta layer during the build"
FAILED = "link_rows or the data version changed during the refresh, or track_counts is off"

BUILD = "ontology.link_marks_build"
# the work tables' primary key (a train's undo capture refuses an ontology table without
# one): a generated id, never a natural key, so the workers' plain appends to the staging
# table still never wait on one another (one key from two ranges is two rows there)
WORK_ID = "id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY"
PARTS = "ontology.link_marks_parts"
PARTS_SQL = (f"CREATE UNLOGGED TABLE {PARTS} ({WORK_ID}, LIKE ontology.link_marks "
             "INCLUDING DEFAULTS)")
NEXT = "ontology.link_marks_next"
CATCHUP = "ontology.link_marks_catchup"
RANGES = "ontology.link_marks_ranges"
SKEL = "ontology.link_marks_skel"
# an incremental build's staging table keyed as the kept table is, so its merge reads both by
# key range (``_merge_changed_types``)
PARTS_KEY_SQL = f"CREATE INDEX link_marks_parts_key ON {PARTS} (link_type, markings, handle)"
# migration 0109: the link types each write changed, logged by Postgres (``_incremental_plan``)
DIRTY = "ontology.link_marks_dirty"

# the build record: migration 0032 makes it (0109 adds mode .. dirty_upto); this text only
# for a database without 0032 (``_ensure_build``), the same columns
BUILD_SQL = f"""
CREATE TABLE IF NOT EXISTS {BUILD} (
    one boolean PRIMARY KEY DEFAULT true CHECK (one),
    active boolean NOT NULL DEFAULT false,
    started_at timestamptz,
    counter text,
    data_version bigint,
    generation text,
    layers integer NOT NULL DEFAULT 0,
    broken text,
    failed_at timestamptz,
    why text,
    kept_at timestamptz,
    seconds double precision,
    mode text,
    touched integer,
    full_why text,
    dirty_upto bigint);
INSERT INTO {BUILD} (one) VALUES (true) ON CONFLICT DO NOTHING;
"""

UNDO_SQL = f"""
DO $undo$
DECLARE r record;
BEGIN
    FOR r IN SELECT t.tgname, t.tgrelid::regclass AS rel FROM pg_trigger t
             WHERE t.tgname LIKE 'link_marks_dirty%' AND NOT t.tgisinternal LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON %s', r.tgname, r.rel);
    END LOOP;
END
$undo$;
DROP FUNCTION IF EXISTS ontology.link_marks_ensure_dirty_triggers();
DROP FUNCTION IF EXISTS ontology.link_marks_carried();
DROP FUNCTION IF EXISTS ontology.link_marks_note_unattributed();
DROP FUNCTION IF EXISTS ontology.link_marks_note_all() CASCADE;
DROP FUNCTION IF EXISTS ontology.link_marks_note_types() CASCADE;
DROP TABLE IF EXISTS {DIRTY};
DROP TABLE IF EXISTS {SKEL};
DROP TABLE IF EXISTS {RANGES};
DROP TABLE IF EXISTS {PARTS};
DROP TABLE IF EXISTS {NEXT};
DROP TABLE IF EXISTS {CATCHUP};
DROP TABLE IF EXISTS {BUILD};
DROP FUNCTION IF EXISTS ontology.link_marks_vouched(text[]);
DROP FUNCTION IF EXISTS ontology.link_marks_stale(text);
DROP FUNCTION IF EXISTS ontology.link_marks_counter();
DROP FUNCTION IF EXISTS ontology.link_marks_generation();
DROP FUNCTION IF EXISTS ontology.link_marks_leaf_set();
DROP FUNCTION IF EXISTS ontology.link_marks_ensure_triggers();
DROP FUNCTION IF EXISTS ontology.link_marks_bump() CASCADE;
DROP TABLE IF EXISTS ontology.link_marks_write_slots;
DROP TABLE IF EXISTS ontology.link_marks_state;
DROP TABLE IF EXISTS ontology.link_marks;
"""

# one row's facts as the slice composes them: its markings, its gated handles, its end
_ROW_SLICE = ("SELECT l.link_type, l.markings, ontology.sq_l9_gated(%(schemes)s::text[], "
              "coalesce(l.evidence_handles, ontology.link_text(l.evidence_id, "
              "l.slots, 1, l.ek))), CASE WHEN l.superseded_at IS NULL OR "
              "ontology.sq_l9_time(l.superseded_at) IS NULL THEN '~' ELSE "
              "ontology.sq_l9_time(l.superseded_at) END FROM ontology.link_rows l ")

def _ends_slice(table: str) -> str:
    """``_ROW_SLICE`` of the links from or to the records in ``table`` (a keyed temp
    table): each record's links read by its ends' indexes (``link_rows_from``, then
    ``link_rows_to`` for a link from no such record), never one ``OR`` over both ends, which
    plans a sequential scan of every ``link_rows`` partition (82 GB served, 11-15) for a
    layer of any size; the lateral reads keep a large ``table`` on the indexes too (a join
    there plans whole-index merges or partition scans from the hub-skewed ``to_object``
    estimates; ``OFFSET 0`` keeps the planner from flattening them into that join). The
    "from no such record" test is an anti-join on the table's key, never ``NOT IN``
    (a large table outgrows hash_mem and ``NOT IN`` then scans it for every row). The
    grouped fold takes each group's greatest ``until``, so its rows are the
    ``OR``'s."""
    cols = _ROW_SLICE[:_ROW_SLICE.index(" FROM ontology.link_rows l ")]
    return (f"{cols} FROM {table} o CROSS JOIN LATERAL (SELECT * FROM ontology.link_rows l "
            f"WHERE l.from_object = o.object_id OFFSET 0) l UNION ALL {cols} FROM {table} o CROSS JOIN "
            f"LATERAL (SELECT * FROM ontology.link_rows l WHERE l.to_object = o.object_id AND "
            f"NOT EXISTS (SELECT 1 FROM {table} w WHERE w.object_id = l.from_object) OFFSET 0) l")


_GROUPED = ("SELECT r.name, r.markings, h.handle, max(r.until COLLATE \"C\") FROM ({slice}) "
            "r(name, markings, gated, until) CROSS JOIN LATERAL (SELECT ''::text AS handle "
            "UNION ALL SELECT json_array_elements_text(r.gated::json)) h GROUP BY 1, 2, 3")
# into a keyed table (one writer at a time: a layer's fold, the build's catch-up)
_ADD = ("INSERT INTO {table} AS k (link_type, markings, handle, until) SELECT g.* FROM ("
        + _GROUPED + ") g(link_type, markings, handle, until) "
        # only a moved end reaches the upsert: ON CONFLICT DO UPDATE locks every conflicting
        # row before its WHERE skips it, a WAL record per kept key (12-16: 0.8 GB of Heap
        # LOCK in 8 h on link_marks, shipped to the standby off AWS)
        "WHERE NOT EXISTS (SELECT 1 FROM {table} x WHERE x.link_type = g.link_type AND "
        "x.markings = g.markings AND x.handle = g.handle AND "
        "GREATEST(x.until, g.until) IS NOT DISTINCT FROM x.until)"
        " ON CONFLICT (link_type, markings, handle) DO UPDATE "
        "SET until = GREATEST(k.until, EXCLUDED.until) "
        # only a moved end is written: an unconditional DO UPDATE wrote a new version of
        # every kept row a layer touched (12-13: the table doubled to 13 GB between builds)
        "WHERE GREATEST(k.until, EXCLUDED.until) IS DISTINCT FROM k.until")
# into the staging table: plain appends, nothing for two workers to wait on
_STAGE = (f"INSERT INTO {PARTS} (link_type, markings, handle, until) " + _GROUPED)
_STAGE_DEFAULT = _STAGE


def _chunk_rows(cur: Any) -> int:
    """The rows of each side one merge statement may read (``_merge_changed_types``): as
    many as its hash table, grouped staged rows and materialized differences hold in the
    session's ``work_mem`` (the unit's), from the widest rows of the two tables now (a
    sample of each), so no merge statement writes a temporary file however many rows the
    logged types hold."""
    cur.execute("SELECT pg_size_bytes(current_setting('work_mem')), greatest("
                "(SELECT avg(pg_column_size(k.*)) FROM (SELECT link_type, markings, handle, "
                "until FROM ontology.link_marks LIMIT 1000) k), "
                f"(SELECT avg(pg_column_size(s.*)) FROM (SELECT link_type, markings, handle, "
                f"until FROM {PARTS} LIMIT 1000) s))")
    work_mem, width = cur.fetchone()
    # per row: the tuple, its hash entry and header (~64 bytes); both sides of a chunk may
    # sit in the materialized differences at once
    return max(1, int(work_mem) // (2 * (int(width or 0) + 64)))


def _key_range(alias: str, lo: bool, hi: bool) -> str:
    """The keys of one link type (``%(t)s``) from ``%(lo_m)s, %(lo_h)s`` (inclusive) up to
    ``%(hi_m)s, %(hi_h)s`` (exclusive), each end only when given: one range of the
    ``(link_type, markings, handle)`` index both tables have, never an ``OR`` that a plan
    could not take as index bounds."""
    out = [f"{alias}.link_type = %(t)s"]
    key = f"({alias}.link_type, {alias}.markings, {alias}.handle)"
    if lo:
        out.append(f"{key} >= (%(t)s, %(lo_m)s, %(lo_h)s)")
    if hi:
        out.append(f"{key} < (%(t)s, %(hi_m)s, %(hi_h)s)")
    return " AND ".join(out)


def _next_bound_sql(lo: bool) -> str:
    """The first key past ``%(n)s`` distinct keys of the type from ``lo`` in either table
    (no row: fewer are left), the next chunk's end, read off the two indexes in their
    order. A staged key may repeat (a full build's ranges): DISTINCT, so the end is always
    past ``lo`` and a chunk always moves on."""
    where = _key_range("x", lo, False)
    keys = "x.link_type, x.markings, x.handle"
    return ("SELECT markings, handle FROM ("
            f"(SELECT x.markings, x.handle FROM ontology.link_marks x WHERE {where} "
            f"ORDER BY {keys} OFFSET %(n)s LIMIT 1) UNION ALL "
            f"(SELECT x.markings, x.handle FROM (SELECT DISTINCT {keys} FROM {PARTS} x "
            f"WHERE {where}) x ORDER BY {keys} OFFSET %(n)s LIMIT 1)"
            ") b ORDER BY markings, handle LIMIT 1")


def _merge_chunk_sql(lo: bool, hi: bool) -> str:
    """One chunk of one type reconciled with its staged rows, written in its own
    transaction: the kept marks missing, changed or gone written, nothing else (an
    unchanged key is not even locked). Every read is the chunk's index range."""
    k = _key_range("x", lo, hi)
    return (
        f"WITH kept AS (SELECT x.markings, x.handle, x.until FROM ontology.link_marks x "
        f"WHERE {k}), "
        f"staged AS (SELECT x.markings, x.handle, max(x.until) AS until FROM {PARTS} x "
        f"WHERE {k} GROUP BY 1, 2), "
        "changes AS MATERIALIZED (SELECT markings, handle, staged.until, "
        "staged.markings IS NULL AS gone FROM kept FULL JOIN staged USING (markings, handle) "
        "WHERE kept.markings IS NULL OR staged.markings IS NULL "
        "OR kept.until IS DISTINCT FROM staged.until), "
        f"removed AS (DELETE FROM ontology.link_marks x USING changes c WHERE c.gone AND {k} "
        "AND x.markings = c.markings AND x.handle = c.handle RETURNING 1), "
        "written AS (INSERT INTO ontology.link_marks (link_type, markings, handle, until) "
        "SELECT %(t)s, markings, handle, until FROM changes WHERE NOT gone "
        "ON CONFLICT (link_type, markings, handle) DO UPDATE SET until = EXCLUDED.until "
        "RETURNING 1) "
        "SELECT (SELECT count(*) FROM removed), (SELECT count(*) FROM written)")


def _merge_changed_types(dsn: str, types: Sequence[str], workers: int = 1,
                         stop: threading.Event | None = None) -> tuple[int, int, int]:
    """Reconcile the logged types' kept marks with the full build's grouped result (the
    staging table, keyed by ``(link_type, markings, handle)`` in an incremental build):
    ``(deleted, inserted or updated, chunks)``.

    Bounded per chunk, never per change set: each type walked in key ranges of at most
    ``_chunk_rows`` keys of either table (each cut read off the two indexes, then that
    range reconciled by its own statement on the index range while its pages are still
    in memory), so no statement holds more than a chunk however many rows the types
    carry. 12-16 8:04 AM ET: one statement joined all 43 types (10.7M kept marks, 92% of
    the table) with a hash full join, then hashed the whole table again for its delete,
    past ``temp_file_limit`` (4 GB). The types run on ``workers`` connections, the
    largest first (the kept table's statistics: an order only); no two write the same
    key. Each chunk commits on its own: readers do not take the kept table while the
    state is ``building``, and a merge that stops part way leaves the types logged, so
    the next build reconciles them again (exactly: a chunk writes only differences).
    Unlike the additive layer fold, an exact refresh can shorten a mark's end."""
    import psycopg
    if not types:
        return 0, 0, 0
    stop = stop or threading.Event()
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(f"ANALYZE {PARTS}")
        n = _chunk_rows(cur)
        cur.execute("SELECT v, f FROM pg_stats s, unnest(s.most_common_vals::text::text[], "
                    "s.most_common_freqs) u(v, f) WHERE s.schemaname = 'ontology' "
                    "AND s.tablename = 'link_marks' AND s.attname = 'link_type'")
        share = dict(cur.fetchall())
    order = sorted(types, key=lambda t: -share.get(t, 0.0))

    def merge_type(link_type: str) -> tuple[int, int, int]:
        if stop.is_set():
            return 0, 0, 0
        removed = written = chunks = 0
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.prepare_threshold = None   # each chunk planned on its own bounds
                # the index ranges in their order, never a scan of the table or a hash of
                # a whole type for one chunk (a DISTINCT or GROUP BY streams off the index)
                conn.execute("SET enable_seqscan = off")
                conn.execute("SET enable_hashagg = off")
                lo = None
                while not stop.is_set():
                    params: dict[str, Any] = {"t": link_type, "n": n}
                    if lo is not None:
                        params.update(lo_m=lo[0], lo_h=lo[1])
                    hi = conn.execute(_next_bound_sql(lo is not None), params).fetchone()
                    if hi is not None:
                        params.update(hi_m=hi[0], hi_h=hi[1])
                    with conn.transaction():
                        r, w = conn.execute(_merge_chunk_sql(lo is not None, hi is not None),
                                            params).fetchone()
                    removed, written, chunks = removed + int(r), written + int(w), chunks + 1
                    if hi is None:
                        break
                    lo = hi
        except BaseException:
            stop.set()
            raise
        return removed, written, chunks

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(order)))) as pool:
        futures = [pool.submit(merge_type, t) for t in order]
        try:
            counts = [future.result() for future in futures]
        except BaseException:
            stop.set()
            raise
    if stop.is_set():
        raise _Failed("the merge stopped before every chunk was written")
    return tuple(sum(c[i] for c in counts) for i in range(3))  # type: ignore[return-value]


def _range_where(c: str) -> str:
    """The rows of one ``link_id`` range (``%(lo)s``..``%(hi)s``, None: open) of a full build."""
    return (f"WHERE (%(lo)s::text IS NULL OR l.link_id{c} >= %(lo)s) "
            f"AND (%(hi)s::text IS NULL OR l.link_id{c} < %(hi)s)")


# the rows of the link types an incremental build recomputes (``%(types)s``): the partitions
# holding them pruned, each read by its type index
_TYPES_WHERE = "WHERE l.link_type = ANY(%(types)s::text[])"


def _stage_range_sql(c: str, where: str | None = None) -> str:
    """Single-pass staging query over one ``link_id`` range (or the rows ``where`` selects:
    the same query, so a type's facts are the ones a full build makes) using the pre-parsed
    ``ontology.link_marks_skel`` table and ``c`` (``key_collate``) so Postgres uses
    ``link_rows_*_pkey`` instead of 4x full partition scans and 3x skeleton parses."""
    where = _range_where(c) if where is None else where
    return (
        f"INSERT INTO {PARTS} (link_type, markings, handle, until) "
        "WITH rows_u AS MATERIALIZED ("
        "SELECT l.link_type AS name, l.markings, "
        "CASE WHEN l.superseded_at IS NULL THEN '~' "
        "WHEN ontology.sq_l9_time(l.superseded_at) IS NULL THEN '~' "
        "ELSE ontology.sq_l9_time(l.superseded_at) END AS until, "
        "l.evidence_id, l.evidence_handles, l.slots, l.ek, l.link_id, k.lit AS k_lit, "
        "(l.evidence_id IS NOT NULL AND k.ok IS TRUE "
        "AND k.holes = cardinality(l.slots[1:l.ek]) "
        "AND NOT (l.link_id = ANY(%(odd)s::text[]))) AS plain_packed "
        f"FROM ontology.link_rows l LEFT JOIN {SKEL} k ON k.id = l.evidence_id "
        f"{where}) "
        "SELECT name, markings, handle, max(until COLLATE \"C\") FROM ("
        "SELECT name, markings, ''::text AS handle, max(until COLLATE \"C\") AS until "
        "FROM rows_u GROUP BY 1, 2 "
        "UNION ALL "
        "SELECT r.name, r.markings, h.handle, max(r.until COLLATE \"C\") "
        "FROM rows_u r CROSS JOIN LATERAL json_array_elements_text("
        "ontology.sq_l9_gated(%(schemes)s::text[], "
        "coalesce(r.evidence_handles, ontology.link_text(r.evidence_id, r.slots, 1, r.ek)))::json) h(handle) "
        "WHERE (r.evidence_id IS NOT NULL OR (r.evidence_handles IS NOT NULL "
        "AND (EXISTS (SELECT 1 FROM unnest(%(schemes)s::text[]) _sc(s) "
        "WHERE strpos(r.evidence_handles, _sc.s || '://') > 0) "
        "OR strpos(r.evidence_handles, chr(92)) > 0))) AND r.plain_packed IS NOT TRUE "
        "GROUP BY 1, 2, 3 "
        "UNION ALL "
        "SELECT r.name, r.markings, t.text, max(r.until COLLATE \"C\") "
        "FROM rows_u r CROSS JOIN LATERAL unnest(r.slots[1:r.ek]) u(id) "
        "JOIN ontology.link_texts t ON t.id = u.id AND strpos(t.text, '://') > 0 "
        "AND split_part(t.text, '://', 1) = ANY(%(schemes)s::text[]) "
        "WHERE r.plain_packed GROUP BY 1, 2, 3 "
        "UNION ALL "
        "SELECT r.name, r.markings, h.handle, max(r.until COLLATE \"C\") "
        "FROM rows_u r CROSS JOIN LATERAL json_array_elements_text(r.k_lit::json) h(handle) "
        "WHERE r.plain_packed AND r.k_lit IS NOT NULL GROUP BY 1, 2, 3) u GROUP BY 1, 2, 3"
    )


def present(cur: Any) -> bool:
    """Whether the store has migration 0028 (an older schema keeps none)."""
    cur.execute("SELECT to_regclass('ontology.link_marks_state') IS NOT NULL "
                "AND to_regprocedure('ontology.link_marks_vouched(text[])') IS NOT NULL")
    return bool(cur.fetchone()[0])


def _has_deterministic_counter(cur: Any) -> bool:
    """Whether migration 0108's deterministic sharded statement-trigger counter is installed."""
    cur.execute(
        "SELECT to_regprocedure('ontology.link_marks_ensure_triggers()') IS NOT NULL "
        "AND to_regclass('ontology.link_marks_write_slots') IS NOT NULL"
    )
    return bool(cur.fetchone()[0])


def _schemes() -> list[str]:
    from operating.ontology_tools_traverse import GATED_SCHEMES
    return sorted(GATED_SCHEMES)


def _resumable_progress(cur: Any) -> tuple[int, int]:
    """``(done, total)`` ranges recorded in ``RANGES`` while all work tables needed to
    resume (``PARTS``, ``CATCHUP``, ``RANGES``) exist; ``(0, 0)`` otherwise."""
    cur.execute(f"SELECT to_regclass('{PARTS}') IS NOT NULL "
                f"AND to_regclass('{CATCHUP}') IS NOT NULL "
                f"AND to_regclass('{RANGES}') IS NOT NULL")
    if not cur.fetchone()[0]:
        return 0, 0
    cur.execute(f"SELECT count(*) FILTER (WHERE done), count(*) FROM {RANGES}")
    done, total = cur.fetchone()
    return int(done or 0), int(total or 0)


def _build_row(cur: Any) -> dict[str, Any] | None:
    cur.execute(f"SELECT to_regclass('{BUILD}') IS NOT NULL")
    if not cur.fetchone()[0]:
        return None
    keys: tuple[str, ...] = ("active", "started_at", "failed_at", "why", "kept_at", "layers",
                             "broken", "seconds")
    cur.execute(f"SELECT count(*) = 3 FROM pg_attribute WHERE attrelid = '{BUILD}'::regclass "
                "AND attname IN ('mode', 'touched', 'full_why') AND NOT attisdropped")
    if cur.fetchone()[0]:   # migration 0109: which kind of build, and why a full one
        keys += ("mode", "touched", "full_why")
    cur.execute(f"SELECT {', '.join(keys)} FROM {BUILD}")
    row = cur.fetchone()
    if row is None:
        return None
    out = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in zip(keys, row)}
    done, total = _resumable_progress(cur)
    if total > 0:
        out["ranges_done"] = done
        out["ranges_total"] = total
    return out


def status(conn: Any) -> dict[str, Any]:
    """The kept slice's state: phase, why, rows, whether a reader would use it now for the
    reader's gated schemes, and the last build's record (``build``)."""
    with conn.cursor() as cur:
        if not present(cur):
            return {"phase": None, "why": "migration 0028 not applied", "rows": 0,
                    "readers_use_it": False}
        cur.execute("SELECT phase, why, built_at, data_version FROM ontology.link_marks_state")
        phase, why, built, version = cur.fetchone()
        cur.execute(
            "SELECT CASE "
            "WHEN c.reltuples >= 0 THEN c.reltuples::bigint "
            "WHEN EXISTS (SELECT 1 FROM ontology.link_marks LIMIT 1) THEN 1::bigint "
            "ELSE 0::bigint END "
            "FROM pg_class c WHERE c.oid = 'ontology.link_marks'::regclass"
        )
        rows = int(cur.fetchone()[0])
        cur.execute("SELECT ontology.link_marks_vouched(%s::text[])", (_schemes(),))
        usable = bool(cur.fetchone()[0])
        build = _build_row(cur)
    return {"phase": phase, "why": why, "built_at": built and built.isoformat(),
            "data_version": version, "rows": rows, "readers_use_it": usable, "build": build}


def _bounds(conn: Any, pieces: int) -> list[str | None]:
    from operating.ontology_tools_traverse import _pg_key_bounds
    with conn.cursor() as cur:
        return _pg_key_bounds(cur, "link", pieces)


class _Failed(Exception):
    """A build that cannot keep the slice: ``why`` goes on the build record."""


def _take_writers(cur: Any) -> None:
    import psycopg
    try:
        cur.execute(f"SET lock_timeout = '{int(WRITERS_WAIT_SECONDS * 1000)}ms'")
        cur.execute(f"SELECT pg_advisory_lock({WRITERS_LOCK})")
    except psycopg.errors.LockNotAvailable:
        raise _Failed("a delta layer held the writers' lock past "
                      f"{WRITERS_WAIT_SECONDS} s") from None
    finally:
        cur.execute("RESET lock_timeout")


def _has_dirty_log(cur: Any) -> bool:
    """Whether migration 0109's log of the link types each write changed is there."""
    cur.execute(f"SELECT to_regclass('{DIRTY}') IS NOT NULL AND "
                "to_regprocedure('ontology.link_marks_ensure_dirty_triggers()') IS NOT NULL")
    return bool(cur.fetchone()[0])


def _drop_work(cur: Any) -> None:
    """A build's work tables dropped. A build that counted delta layers into its catch-up
    (whose layers took their own rows off the dirty log, ``fold_layer``) and never kept:
    their link types are lost with the catch-up, so the log records every type (NULL) and
    the next refresh is a full one."""
    if _has_dirty_log(cur):
        cur.execute(f"SELECT to_regclass('{CATCHUP}') IS NOT NULL AND to_regclass('{BUILD}') "
                    "IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute(f"SELECT layers > 0 FROM {BUILD}")
            row = cur.fetchone()
            if row and row[0]:
                cur.execute("SELECT ontology.link_marks_note_unattributed()")
    cur.execute(f"DROP TABLE IF EXISTS {SKEL}")
    cur.execute(f"DROP TABLE IF EXISTS {RANGES}")
    cur.execute(f"DROP TABLE IF EXISTS {PARTS}")
    cur.execute(f"DROP TABLE IF EXISTS {NEXT}")
    cur.execute(f"DROP TABLE IF EXISTS {CATCHUP}")


def _catch_up(conn: Any, schemes: list[str], table: str = NEXT) -> int:
    """The records the delta layers appended to the catch-up table, taken off it and their
    links folded into ``table`` (``link_marks_next``; an incremental build: ``link_marks``
    itself), raised, never lowered, in one transaction."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS caught (object_id text PRIMARY KEY) "
                    "ON COMMIT DELETE ROWS")
        cur.execute(f"WITH taken AS (DELETE FROM {CATCHUP} RETURNING object_id) "
                    "INSERT INTO caught SELECT DISTINCT object_id FROM taken "
                    "ON CONFLICT DO NOTHING")
        if cur.rowcount == 0:
            return 0
        cur.execute("ANALYZE caught")
        cur.execute(_ADD.format(table=table, slice=_ends_slice("caught")),
                    {"schemes": schemes})
        return cur.rowcount


def _copy_owner_and_grants(cur: Any, table: str = NEXT) -> None:
    """``table`` owned and granted as ``link_marks`` is (the API's role reads it)."""
    from psycopg import sql
    target = sql.SQL(table)   # one of this module's constants, never input
    cur.execute("SELECT pg_get_userbyid(relowner), current_user FROM pg_class "
                "WHERE oid = 'ontology.link_marks'::regclass")
    owner, me = cur.fetchone()
    cur.execute("SELECT CASE WHEN a.grantee = 0 THEN NULL ELSE pg_get_userbyid(a.grantee) END, "
                "a.privilege_type FROM pg_class c, aclexplode(c.relacl) a "
                "WHERE c.oid = 'ontology.link_marks'::regclass AND a.grantee <> c.relowner")
    grants = cur.fetchall()
    if owner != me:
        cur.execute(sql.SQL("ALTER TABLE {} OWNER TO {}").format(target, sql.Identifier(owner)))
    for grantee, privilege in grants:
        cur.execute(sql.SQL("GRANT {} ON {} TO {}").format(
            sql.SQL(privilege), target, sql.SQL("PUBLIC") if grantee is None
            else sql.Identifier(grantee)))


def _ensure_build(cur: Any) -> None:
    """The build record there (migration 0032 makes it; a database without 0032 gets it
    here, owned and granted as ``link_marks``), with its one row. No DDL when it exists:
    ``CREATE TABLE IF NOT EXISTS`` still needs CREATE on the schema."""
    cur.execute(f"SELECT to_regclass('{BUILD}') IS NOT NULL")
    if not cur.fetchone()[0]:
        cur.execute(BUILD_SQL)
        _copy_owner_and_grants(cur, BUILD)
        return
    cur.execute(f"SELECT EXISTS (SELECT 1 FROM {BUILD})")
    if not cur.fetchone()[0]:
        cur.execute(f"INSERT INTO {BUILD} (one) VALUES (true) ON CONFLICT DO NOTHING")


def _reset_dead(cur: Any) -> str | None:
    """In a delta layer's transaction (the writers' lock held): an ``active`` build record
    no refresher can finish taken off. Dead when nobody holds the refresher's lock (killed
    without cleanup: a refresh holds it from before it marks the record active until after
    it clears it) or active past ``STALE_ACTIVE_SECONDS`` (hung). Marked failed (``why``,
    ``failed_at``: the usual back-off applies), so the delta starts a rebuild. When a dead
    build already persisted completed ranges in ``RANGES`` and is within
    ``STALE_ACTIVE_SECONDS``, its staging and catch-up tables are kept so the next refresh
    resumes only unfinished ranges instead of discarding hours of work; otherwise a dead
    one's work tables are dropped (a hung one's are its own: it drops them when it fails).
    The reason, or None when there was nothing to reset."""
    cur.execute(f"SELECT active, started_at < now() - make_interval(secs => %s) FROM {BUILD}",
                (STALE_ACTIVE_SECONDS,))
    row = cur.fetchone()
    if not row or not row[0]:
        return None
    cur.execute(f"SELECT pg_try_advisory_lock({LOCK})")
    free = bool(cur.fetchone()[0])
    if free:
        cur.execute(f"SELECT pg_advisory_unlock({LOCK})")
    elif not row[1]:
        return None   # its refresher is alive and within its time
    why = DEAD if free else STALE
    cur.execute(f"UPDATE {BUILD} SET active = false, failed_at = now(), why = %s", (why,))
    cur.execute("UPDATE ontology.link_marks_state SET why = %s WHERE phase <> 'kept'",
                (f"build failed: {why}",))
    if free:
        done, total = _resumable_progress(cur)
        if not (done > 0 and total > 0 and not row[1]):
            _drop_work(cur)
    return why


def refresh(dsn: str, *, workers: int = WORKERS, log: Any = None,
            settle: float | None = None, full: bool = False) -> dict[str, Any]:
    """Rebuild the kept link slice beside the delta layers and swap it in (module
    docstring); the final ``status``, with ``busy`` when another refresh holds the lock.
    Only the link types the dirty log names when it can (``_incremental_plan``), unless
    ``full``. ``settle``: how long the swap waits for the counts of the last layer's commit
    to reach the shared counters (under the writers' lock)."""
    import psycopg
    settle = SETTLE_SECONDS if settle is None else settle
    schemes = _schemes()
    say = (lambda text: print(text, file=log, flush=True)) if log is not None \
        else (lambda text: None)
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            if not present(cur):
                return status(conn)
            cur.execute(f"SELECT pg_try_advisory_lock({LOCK})")
            if not cur.fetchone()[0]:
                return {**status(conn), "busy": True}
        began = time.monotonic()
        try:
            try:
                _build(conn, dsn, schemes, max(1, workers), settle, say, full)
            except BaseException as error:   # any failure stamped: the back-off holds
                why = str(error) if isinstance(error, _Failed) else \
                    f"{type(error).__name__}: {(str(error).splitlines() or [''])[0][:300]}"
                keep_checkpoint = not (isinstance(error, _Failed) and why in (BROKEN, FAILED))
                _fail(dsn, why, time.monotonic() - began, keep_checkpoint=keep_checkpoint)
                say(f"failed: {why}")
                if not isinstance(error, Exception):
                    raise   # interrupted: stamped, then on its way
            out = status(conn)
        finally:
            with conn.cursor() as cur:
                cur.execute(f"SELECT pg_advisory_unlock({LOCK})")
    say(json.dumps(out, sort_keys=True, default=str))
    return out


def _fail(dsn: str, why: str, seconds: float, *, keep_checkpoint: bool = False) -> None:
    """The failure on the build record (its own connection: the builder's may be broken);
    the build's work tables are dropped unless ``keep_checkpoint`` holds and valid
    completed range progress exists with an unbroken chain."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        _ensure_build(cur)
        preserve = False
        with conn.transaction():
            cur.execute(f"UPDATE {BUILD} SET active = false, failed_at = now(), why = %s, "
                        "seconds = %s RETURNING broken IS NULL", (why, round(seconds, 1)))
            chain_ok = bool(cur.fetchone()[0])
            cur.execute("UPDATE ontology.link_marks_state SET why = %s "
                        "WHERE phase <> 'kept'", (f"build failed: {why}",))
            if keep_checkpoint and chain_ok:
                done, total = _resumable_progress(cur)
                preserve = done > 0 and total > 0
        if not preserve:
            _drop_work(cur)


# the SQL functions a link's facts are composed with (their text is part of the basis)
_BASIS_FUNCTIONS = ("sq_l9_gated", "sq_l9_time", "link_text")
_LEAVES_SQL = ("SELECT string_agg(concat_ws(':', l, c.relfilenode), ',' ORDER BY l) "
               "FROM ontology.link_marks_leaf_set() l JOIN pg_class c ON c.oid = l")


def _basis(cur: Any, c: str) -> str:
    """What the kept facts of a link type are a function of besides its rows and the gated
    schemes (kept on the state row): this module's and the reader's SQL that compose them
    and the SQL functions they call (their definitions as Postgres holds them). A refresh
    recomputes only the logged types while this is the one the kept facts were made with."""
    import hashlib
    from operating.pg.ontology_reader import LINK_ODD_CAP, LINK_ODD_ROWS_SQL, LINK_ODD_SQL, \
        _LINK_SKELETONS
    cur.execute("SELECT string_agg(md5(pg_get_functiondef(p.oid)), ',' ORDER BY "
                "p.oid::regprocedure::text) FROM pg_proc p JOIN pg_namespace n ON "
                "n.oid = p.pronamespace WHERE n.nspname = 'ontology' AND p.proname = ANY(%s)",
                (list(_BASIS_FUNCTIONS),))
    functions = cur.fetchone()[0] or ""
    parts = (_stage_range_sql(c, _TYPES_WHERE), _STAGE, _ROW_SLICE, _GROUPED, _LINK_SKELETONS,
             LINK_ODD_SQL, LINK_ODD_ROWS_SQL, str(LINK_ODD_CAP), functions)
    return "sha256:" + hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def _leaves(cur: Any) -> str | None:
    """The relations holding link_rows now and their files (a swap, a TRUNCATE, a rewrite
    or a new partition changes it)."""
    cur.execute(_LEAVES_SQL)
    return cur.fetchone()[0]


def _incremental_plan(cur: Any, schemes: list[str], basis: str) -> dict[str, Any]:
    """In the start's transaction, under the writers' lock: which link types this build
    recomputes. ``{"types": [...], "upto": seq}`` when the kept table is the last kept
    build's with every later change to link_rows in the dirty log (migration 0109): the
    types logged up to ``upto``; else ``{"why": ...}`` (a full build), ``upto`` still set
    when the log is there (the rows a full build takes off when it keeps). Never guessed:
    each condition is read from Postgres."""
    if not _has_dirty_log(cur):
        return {"why": "no dirty log (migration 0109 not applied)", "upto": None}
    cur.execute("SELECT ontology.link_marks_ensure_dirty_triggers()")
    installed = int(cur.fetchone()[0] or 0)
    cur.execute(f"SELECT coalesce(max(seq), 0) FROM {DIRTY}")
    upto = int(cur.fetchone()[0])
    out: dict[str, Any] = {"upto": upto}
    if installed:
        return {**out, "why": f"{installed} dirty-log triggers were missing (installed now)"}
    cur.execute("SELECT phase, schemes, basis, leaves FROM ontology.link_marks_state")
    row = cur.fetchone()
    if row is None:
        return {**out, "why": "no state row"}
    phase, kept_schemes, kept_basis, kept_leaves = row
    if phase not in ("kept", "building"):
        return {**out, "why": f"state {phase}"}
    if kept_basis is None:
        return {**out, "why": "no build kept with the dirty log yet"}
    if kept_basis != basis:
        return {**out, "why": "the code or SQL functions composing the facts changed"}
    if list(kept_schemes or []) != list(schemes):
        return {**out, "why": "gated schemes changed"}
    if kept_leaves is None or kept_leaves != _leaves(cur):
        return {**out, "why": "link_rows partitions or their files changed"}
    cur.execute(f"SELECT EXISTS (SELECT 1 FROM {DIRTY} WHERE seq <= %s AND link_type IS NULL)",
                (upto,))
    if cur.fetchone()[0]:
        return {**out, "why": "a write the log could not attribute to link types (a TRUNCATE, "
                              "a write to a partition, a failed build's catch-up, or the "
                              "log's start)"}
    cur.execute(f"SELECT DISTINCT link_type FROM {DIRTY} WHERE seq <= %s ORDER BY 1", (upto,))
    return {**out, "types": [r[0] for r in cur.fetchall()]}


def _build(conn: Any, dsn: str, schemes: list[str], workers: int, settle: float,
           say: Any, full: bool = False) -> None:
    import psycopg
    from ontology.pg_byte_order import key_collate
    from operating.pg.ontology_reader import LINK_ODD_CAP, LINK_ODD_ROWS_SQL, LINK_ODD_SQL, \
        _LINK_SKELETONS
    began = time.monotonic()
    resumed = False
    done_before = 0
    total_ranges = 0
    remaining: list[tuple[int, str | None, str | None]] = []
    c = key_collate(conn)
    plan: dict[str, Any] = {"why": "asked for a full build", "upto": None}
    # 1. start or resume: under the writers' lock for one short transaction
    with conn.cursor() as cur:
        _ensure_build(cur)
        basis = _basis(cur, c)
        dirty_log = _has_dirty_log(cur)
        done_cnt, total_cnt = _resumable_progress(cur)
        if done_cnt > 0 and total_cnt > 0:
            _take_writers(cur)
            try:
                with conn.transaction():
                    cur.execute(
                        f"SELECT broken IS NULL "
                        f"AND started_at >= now() - make_interval(secs => %s) "
                        f"AND counter IS NOT DISTINCT FROM ontology.link_marks_counter() "
                        f"AND counter IS NOT NULL "
                        f"AND data_version IS NOT DISTINCT FROM ontology.sq_data_version() "
                        f"AND generation IS NOT DISTINCT FROM ontology.link_marks_generation() "
                        f"FROM {BUILD} FOR UPDATE",
                        (STALE_ACTIVE_SECONDS,),
                    )
                    row = cur.fetchone()
                    if row and row[0]:
                        cur.execute(f"UPDATE {BUILD} SET active = true, failed_at = NULL, "
                                    "why = NULL, seconds = NULL")
                        cur.execute("UPDATE ontology.link_marks_state SET phase = 'building', "
                                    "why = NULL WHERE phase <> 'building'")
                        cur.execute(f"SELECT span_idx, lo, hi FROM {RANGES} "
                                    "WHERE NOT done ORDER BY span_idx")
                        remaining = [(int(i), lo, hi) for i, lo, hi in cur.fetchall()]
                        done_before = done_cnt
                        total_ranges = total_cnt
                        resumed = True
                        if dirty_log:   # the log rows the original start read
                            cur.execute(f"SELECT dirty_upto FROM {BUILD}")
                            plan = {"why": "resumed a full build", "upto": cur.fetchone()[0]}
            finally:
                cur.execute(f"SELECT pg_advisory_unlock({WRITERS_LOCK})")
        if not resumed:
            _drop_work(cur)   # a killed or invalidated build's leftovers
            cur.execute(PARTS_SQL)
            cur.execute(f"CREATE UNLOGGED TABLE {CATCHUP} ({WORK_ID}, object_id text NOT NULL)")
            cur.execute(f"CREATE UNLOGGED TABLE {RANGES} ("
                        "span_idx integer PRIMARY KEY, lo text, hi text, "
                        "done boolean NOT NULL DEFAULT false, "
                        "rows_staged bigint NOT NULL DEFAULT 0, done_at timestamptz)")
            _take_writers(cur)
            try:
                with conn.transaction():
                    if _has_deterministic_counter(cur):
                        cur.execute("SELECT ontology.link_marks_ensure_triggers()")
                    if dirty_log:
                        plan = _incremental_plan(cur, schemes, basis)
                        if full:
                            plan = {"why": "asked for a full build", "upto": plan["upto"]}
                    cur.execute(f"UPDATE {BUILD} SET active = true, started_at = now(), "
                                "counter = ontology.link_marks_counter(), "
                                "data_version = ontology.sq_data_version(), "
                                "generation = ontology.link_marks_generation(), layers = 0, "
                                "broken = NULL, failed_at = NULL, why = NULL, seconds = NULL "
                                "RETURNING counter")
                    if cur.fetchone()[0] is None:
                        raise _Failed(FAILED)
                    if dirty_log:
                        types = plan.get("types")
                        cur.execute(f"UPDATE {BUILD} SET mode = %s, touched = %s, "
                                    "full_why = %s, dirty_upto = %s",
                                    ("full" if types is None else "incremental",
                                     None if types is None else len(types), plan.get("why"),
                                     plan["upto"]))
                    cur.execute("UPDATE ontology.link_marks_state SET phase = 'building', "
                                "why = NULL WHERE phase <> 'building'")
            finally:
                cur.execute(f"SELECT pg_advisory_unlock({WRITERS_LOCK})")
    types: list[str] | None = plan.get("types")
    keep = {"basis": basis if dirty_log else None, "upto": plan["upto"]}
    if resumed:
        say(f"resume: {done_before}/{total_ranges} ranges already staged; "
            f"reading {len(remaining)} remaining")
    elif types is not None:
        say(f"start: incremental, {len(types)} link types logged as changed")
    else:
        say(f"start: full build beside the delta layers ({plan['why']})")
    # 2. read, no lock: each unfinished range (or changed link type) appended to the staging
    # table by one worker
    with conn.cursor() as cur:
        cur.execute(LINK_ODD_SQL, {"cap": LINK_ODD_CAP + 1})
        texts = cur.fetchone()[0] or []
        odd: list[str] | None = []
        if len(texts) > LINK_ODD_CAP:
            odd = None
        elif texts:
            cur.execute(LINK_ODD_ROWS_SQL, {"texts": texts})
            odd = list(cur.fetchone()[0] or [])
    if odd is None or len(odd) > LINK_ODD_CAP or _STAGE != _STAGE_DEFAULT:
        # too many odd evidence texts (or custom ``_STAGE`` override): compose via ``_STAGE``
        stage_sql = _STAGE.format(slice=_ROW_SLICE + (
            _range_where(c) if types is None else _TYPES_WHERE))
        use_skel = False
        odd = []
    else:
        stage_sql = _stage_range_sql(c, None if types is None else _TYPES_WHERE)
        use_skel = True
    if types is not None:
        remaining = [(idx, t, None) for idx, t in enumerate(types)]
        total_ranges = len(remaining)
        with conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {RANGES}")   # nothing to resume
            # the merge reads the staged rows by key range (``_merge_changed_types``): the
            # index grows with the appends (never a sort of them all afterwards)
            cur.execute(PARTS_KEY_SQL)
    elif not resumed:
        cuts = _bounds(conn, workers * 4)
        spans = list(zip(cuts, cuts[1:]))
        remaining = [(idx, lo, hi) for idx, (lo, hi) in enumerate(spans)]
        total_ranges = len(remaining)
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany(
                f"INSERT INTO {RANGES} (span_idx, lo, hi) VALUES (%s, %s, %s)",
                remaining,
            )
    if remaining and use_skel:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {SKEL}")
            cur.execute(f"CREATE UNLOGGED TABLE {SKEL} (id bigint PRIMARY KEY, "
                        "holes integer, ok boolean, lit text)")
            cur.execute(f"INSERT INTO {SKEL} (id, holes, ok, lit) {_LINK_SKELETONS}",
                        {"schemes": schemes})
            cur.execute(f"ANALYZE {SKEL}")
    stop = threading.Event()

    def add(item: tuple[int, str | None, str | None]) -> int:
        span_idx, lo, hi = item
        if stop.is_set():
            return 0
        try:
            with psycopg.connect(dsn, autocommit=True) as part:
                with part.transaction(), part.cursor() as cur:
                    if use_skel:
                        cur.execute("SET LOCAL work_mem = '256MB'")
                    else:
                        cur.execute("SET LOCAL enable_nestloop = off")
                        cur.execute("SET LOCAL enable_sort = off")
                    params = {"schemes": schemes, "odd": odd}
                    params.update({"types": [lo]} if types is not None else
                                  {"lo": lo, "hi": hi})
                    cur.execute(stage_sql, params)
                    staged = cur.rowcount
                    if types is None:
                        cur.execute(f"UPDATE {RANGES} SET done = true, rows_staged = %s, "
                                    "done_at = now() WHERE span_idx = %s", (staged, span_idx))
                    return staged
        except BaseException:
            stop.set()
            raise

    def broken() -> str | None:
        with conn.cursor() as cur:
            cur.execute(f"SELECT broken FROM {BUILD}")
            return cur.fetchone()[0]

    if remaining:
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            pending = {pool.submit(add, item) for item in remaining}
            done = 0
            while pending:
                finished, pending = wait_for(pending, timeout=30, return_when=FIRST_COMPLETED)
                for future in finished:
                    future.result()   # a worker's error fails the build
                    done += 1
                why = broken()
                if why:
                    raise _Failed(why)
                if finished:
                    say(f"read {done_before + done}/{total_ranges} "
                        f"{'ranges' if types is None else 'link types'}, "
                        f"{time.monotonic() - began:.0f} s")
        except BaseException:
            stop.set()
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
    if types is not None:
        # 3. Readers fall back to link_rows while building; the layers use the catch-up
        # table, so only this merge writes the kept marks, chunk by chunk
        removed, written, chunks = _merge_changed_types(dsn, types, workers)
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(f"DROP TABLE {PARTS}")
            cur.execute(f"DROP TABLE IF EXISTS {SKEL}")
        say(f"merged {len(types)} link types in {chunks} chunks ({removed} deleted, "
            f"{written} inserted or updated), {time.monotonic() - began:.0f} s")
        _catch_up(conn, schemes, "ontology.link_marks")
    else:
        # 3. merge, no lock: one keyed table, then the layers' records so far
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(f"CREATE TABLE {NEXT} (LIKE ontology.link_marks INCLUDING DEFAULTS)")
            cur.execute(f"SET LOCAL max_parallel_workers_per_gather = {min(workers, 8)}")
            cur.execute("SET LOCAL work_mem = '256MB'")
            cur.execute("SET LOCAL maintenance_work_mem = '1GB'")
            try:
                with conn.transaction():
                    cur.execute("SET LOCAL temp_file_limit = -1")
            except Exception:  # noqa: BLE001 - non-superuser roles keep host default
                pass
            cur.execute(f"INSERT INTO {NEXT} (link_type, markings, handle, until) "
                        f"SELECT link_type, markings, handle, max(until) FROM {PARTS} "
                        "GROUP BY 1, 2, 3")
            cur.execute(f"SET LOCAL max_parallel_maintenance_workers = {min(workers, 8)}")
            cur.execute(f"ALTER TABLE {NEXT} ADD CONSTRAINT link_marks_next_pkey "
                        "PRIMARY KEY (link_type, markings, handle)")
            cur.execute(f"ANALYZE {NEXT}")
            cur.execute(f"DROP TABLE {PARTS}")
            cur.execute(f"DROP TABLE IF EXISTS {RANGES}")
            cur.execute(f"DROP TABLE IF EXISTS {SKEL}")
            _copy_owner_and_grants(cur)
        say(f"merged, {time.monotonic() - began:.0f} s")
        _catch_up(conn, schemes)
    # 4. swap, under the writers' lock: the last layers' records, the chain checked
    for attempt in range(1, SWAP_TRIES + 1):
        if _swap(conn, schemes, settle, began, say, keep, in_place=types is not None):
            return
        if attempt == SWAP_TRIES:
            raise _Failed(f"readers held the old table through {SWAP_TRIES} swaps")
        say(f"swap {attempt}: a reader holds the old table; again")
        time.sleep(1)


def _swap(conn: Any, schemes: list[str], settle: float, began: float, say: Any,
          keep: dict[str, Any] | None = None, *, in_place: bool = False) -> bool:
    """The swap under the writers' lock (released on return); False: a reader held the
    old table past ``SWAP_LOCK_TIMEOUT_MS`` (nothing changed). ``in_place``: an incremental
    build already wrote ``link_marks`` (no table to swap; only the catch-up and the state).
    ``keep``: the basis the facts were made with and the dirty-log rows the build started
    from (taken off as it keeps)."""
    import psycopg
    keep = keep or {}
    with conn.cursor() as cur:
        _take_writers(cur)
    held = time.monotonic()
    try:
        caught = _catch_up(conn, schemes, "ontology.link_marks" if in_place else NEXT)
        with conn.cursor() as cur:
            deterministic = _has_deterministic_counter(cur)
            deadline = time.monotonic() + (0.0 if deterministic else settle)
            while True:
                cur.execute(f"SELECT broken, counter = ontology.link_marks_counter(), "
                            "data_version = ontology.sq_data_version(), "
                            "generation IS NOT DISTINCT FROM "
                            f"ontology.link_marks_generation(), layers FROM {BUILD}")
                why, same_counter, same_version, same_generation, layers = cur.fetchone()
                if why:
                    raise _Failed(why)
                if same_counter and same_version and same_generation:
                    break
                if deterministic or time.monotonic() >= deadline:
                    raise _Failed(FAILED)
                time.sleep(0.5)
        try:
            with conn.transaction(), conn.cursor() as cur:
                if not in_place:
                    cur.execute(f"SET LOCAL lock_timeout = '{SWAP_LOCK_TIMEOUT_MS}ms'")
                    cur.execute("DROP TABLE ontology.link_marks")
                    cur.execute(f"ALTER TABLE {NEXT} RENAME TO link_marks")
                    cur.execute("ALTER TABLE ontology.link_marks RENAME CONSTRAINT "
                                "link_marks_next_pkey TO link_marks_pkey")
                cur.execute("UPDATE ontology.link_marks_state SET phase = 'kept', "
                            "schemes = %s::text[], data_version = ontology.sq_data_version(), "
                            "generation = ontology.link_marks_generation(), "
                            "counter = ontology.link_marks_counter(), built_at = now(), "
                            "why = NULL", (schemes,))
                if keep.get("basis") is not None:
                    cur.execute(f"UPDATE ontology.link_marks_state SET basis = %s, "
                                f"leaves = ({_LEAVES_SQL})", (keep["basis"],))
                if keep.get("upto") is not None:
                    cur.execute(f"DELETE FROM {DIRTY} WHERE seq <= %s", (keep["upto"],))
                cur.execute(f"UPDATE {BUILD} SET active = false, kept_at = now(), "
                            "seconds = %s, why = NULL, failed_at = NULL",
                            (round(time.monotonic() - began, 1),))
                cur.execute(f"DROP TABLE {CATCHUP}")
        except psycopg.errors.LockNotAvailable:
            return False
        say(f"kept: {layers} layers caught up ({caught} rows at the swap), writers held "
            f"{time.monotonic() - held:.1f} s, {time.monotonic() - began:.0f} s in all")
        return True
    finally:
        with conn.cursor() as cur:
            cur.execute(f"SELECT pg_advisory_unlock({WRITERS_LOCK})")


def layer_start(cur: Any) -> dict[str, bool]:
    """In a delta layer's transaction (it holds the writers' lock), before it writes:
    whether the kept slice is current (``current``: ``fold_layer`` carries it) and whether
    a build under way may count this layer in its chain (``build``: the counter Postgres
    has now is the one the build or the last layer left; else the build is broken).

    With migration 0108's deterministic statement-trigger counter, both checks are
    synchronous and MVCC-exact with zero pgstat flush/settle delay."""
    out = {"current": vouched_now(cur), "build": False}
    if not present(cur):
        return out
    deterministic = _has_deterministic_counter(cur)
    if not deterministic:
        # legacy pre-0108 pgstat path: flush counts on commit
        cur.execute("SELECT pg_stat_force_next_flush()")
    cur.execute(f"SELECT to_regclass('{BUILD}') IS NOT NULL")
    if not cur.fetchone()[0]:
        return out
    reset_why = _reset_dead(cur)
    done, total = _resumable_progress(cur)
    resumable = done > 0 and total > 0
    if reset_why and not resumable:
        return out
    cur.execute(f"SELECT to_regclass('{CATCHUP}') IS NOT NULL")
    if not cur.fetchone()[0]:
        return out
    deadline = time.monotonic() + (0.0 if deterministic else LAYER_SETTLE_SECONDS)
    while True:
        cur.execute(
            f"SELECT (active OR (%s AND started_at >= now() - make_interval(secs => %s))) "
            f"AND broken IS NULL, active, counter IS NOT DISTINCT FROM "
            f"ontology.link_marks_counter() AND counter IS NOT NULL FROM {BUILD} "
            "FOR UPDATE",
            (resumable, STALE_ACTIVE_SECONDS),
        )
        row = cur.fetchone()
        if not row or not row[0]:
            return out
        if row[2]:
            out["build"] = True
            return out
        if deterministic or time.monotonic() >= deadline:
            # a write outside the layers: the build is lost
            cur.execute(f"UPDATE {BUILD} SET broken = %s", (BROKEN,))
            if not row[1]:
                _drop_work(cur)
            return out
        time.sleep(0.25)   # legacy pgstat path: wait for prior commit's counts


def vouched_now(cur: Any) -> bool:
    """Whether the kept slice is current before a layer writes (``fold_layer``)."""
    if not present(cur):
        return False
    cur.execute("SELECT ontology.link_marks_vouched(%s::text[])", (_schemes(),))
    return bool(cur.fetchone()[0])


def fold_layer(cur: Any, start: dict[str, bool] | bool,
               owned_table: str = "owned") -> int:
    """In a delta layer's transaction, after its writes and its data version moved: when
    the kept slice was current before the layer wrote (``start["current"]``), the links
    from or to the records in ``owned_table`` added to it and the state moved to the
    version and counter Postgres has now (this transaction's writes counted); else nothing
    (the state stays as it is and readers read link_rows). With a build under way that
    counted this layer (``start["build"]``), the records go to its catch-up table and its
    chain moves to this layer's counter and version. Rows added to the kept slice."""
    if isinstance(start, bool):
        start = {"current": start, "build": False}
    if (start.get("build") or start.get("current")) and _has_dirty_log(cur):
        # the links of this layer are carried (folded in below, or by the build's catch-up):
        # its own rows off the dirty log, so a refresh does not recompute their types for it
        cur.execute("SELECT ontology.link_marks_carried()")
    if start.get("build"):
        cur.execute(f"INSERT INTO {CATCHUP} (object_id) SELECT object_id FROM {owned_table}")
        cur.execute(f"UPDATE {BUILD} SET counter = ontology.link_marks_counter(), "
                    "data_version = ontology.sq_data_version(), layers = layers + 1")
    if not start.get("current"):
        return 0
    cur.execute(_ADD.format(table="ontology.link_marks", slice=_ends_slice(owned_table)),
                {"schemes": _schemes()})
    added = cur.rowcount
    cur.execute("UPDATE ontology.link_marks_state SET data_version = "
                "ontology.sq_data_version(), counter = ontology.link_marks_counter() "
                "WHERE phase = 'kept'")
    return added


def refresh_if_stale(dsn: str, *, retry_after: float | None = None,
                     **kw: Any) -> dict[str, Any]:
    """``refresh`` when a reader would not take the kept slice now; else its ``status``.
    Never by a role that may not write the kept rows (``"not_writable"``: the API's
    read-only role). ``retry_after``: not within that many seconds of a build that failed,
    or of the start of one no refresher holds any more (``"retry_later"``)."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        now = status(conn)
        if now["readers_use_it"] or now["phase"] is None:
            return now
        with conn.cursor() as cur:
            cur.execute("SELECT has_table_privilege('ontology.link_marks', 'DELETE') AND "
                        "has_table_privilege('ontology.link_marks_state', 'UPDATE') AND "
                        "has_schema_privilege('ontology', 'CREATE')")
            if not cur.fetchone()[0]:
                return {**now, "not_writable": True}
            if retry_after is not None and _backing_off(cur, retry_after):
                return {**now, "retry_later": True}
    return refresh(dsn, **kw)


def _backing_off(cur: Any, retry_after: float) -> bool:
    """A build failed (``failed_at``) or began without finishing (``started_at`` of an
    ``active`` record) less than ``retry_after`` seconds ago."""
    cur.execute(f"SELECT to_regclass('{BUILD}') IS NOT NULL")
    if not cur.fetchone()[0]:
        return False
    cur.execute(f"SELECT extract(epoch FROM now() - greatest(failed_at, CASE WHEN active "
                f"THEN started_at END)) FROM {BUILD}")
    row = cur.fetchone()
    return bool(row and row[0] is not None and float(row[0]) < retry_after)


def after_apply(dsn: str, what: str, **kw: Any) -> dict[str, Any] | None:
    """The kept slice brought current at the end of an apply that wrote link_rows or moved
    the data version (``what``: train, steps, link_apply, link_partitions), so readers take
    it again without waiting for an API start. Same switch as ``start_refresh_if_stale``;
    errors go to stderr, never raised (the apply already committed; readers read
    link_rows until a refresh)."""
    if _off():
        return None
    try:
        out = refresh_if_stale(dsn, **kw)
    except Exception as error:  # noqa: BLE001 - the slice is read from link_rows
        print(f"link_marks after {what}: refresh failed: {type(error).__name__}",
              file=sys.stderr)
        return None
    print(f"link_marks after {what}: {json.dumps(out, sort_keys=True, default=str)}",
          file=sys.stderr)
    return out


def _off() -> bool:
    return os.environ.get("PLX_LINK_MARKS_REFRESH", "").strip().lower() in ("off", "0", "no")


def _by_unit() -> bool:
    """``PLX_LINK_MARKS_REFRESH=unit``: rebuilds are the ``plx-link-marks`` unit's alone
    (``deploy/systemd/plx-link-marks.service``, on its timer). Started from a delta cycle
    (a oneshot unit) or an API, the build lived in that unit's control group and was killed
    when the cycle ended or the API was restarted: every rebuild from 11-21 05:26 to 14:45
    UTC died 1-7 minutes in ("build stopped without finishing"), so readers and the
    follower's whole facts reads scanned link_rows (25M rows) in full since 11-15."""
    return os.environ.get("PLX_LINK_MARKS_REFRESH", "").strip().lower() == "unit"


_last_start = 0.0


def start_rebuild(dsn: str, *, retry_after: float = RETRY_SECONDS) -> str:
    """From a delta layer that found the kept slice not current, after it committed: one
    rebuild started in a detached process of its own (``refresh --if-stale``), never in
    the delta cycle; only once a build has kept it (the first one is run on purpose), not
    while one runs, and not within ``retry_after`` seconds of a failed one. What it did."""
    global _last_start
    import psycopg
    if _off():
        return "off"
    if _by_unit():
        return "by_unit"
    if _last_start and time.monotonic() - _last_start < 60:
        return "started_lately"
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        if not present(cur):
            return "absent"
        build = _build_row(cur)
        if build is None or build["kept_at"] is None:
            return "never_built"
        if _backing_off(cur, retry_after):
            return "retry_later"
        cur.execute(f"SELECT pg_try_advisory_lock({LOCK})")
        if not cur.fetchone()[0]:
            return "busy"
        cur.execute(f"SELECT pg_advisory_unlock({LOCK})")
    log_path = os.environ.get("PLX_LINK_MARKS_LOG") or os.path.join(
        tempfile.gettempdir(), "plx-link-marks-refresh.log")
    with open(log_path, "a", encoding="utf-8") as log:
        subprocess.Popen(
            [sys.executable, "-m", "operating.pg.link_marks", "refresh", "--if-stale",
             "--retry-after", str(int(retry_after))],
            env={**os.environ, "PLX_PG_DSN": dsn}, stdin=subprocess.DEVNULL, stdout=log,
            stderr=log, start_new_session=True, close_fds=True,
            cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    _last_start = time.monotonic()
    return "started"


def start_refresh_if_stale(dsn: str | None = None) -> threading.Thread | None:
    """An API start's background ``refresh_if_stale`` (one per database: the lock), unless
    ``PLX_LINK_MARKS_REFRESH=off``. Errors are logged, never raised: readers read
    link_rows meanwhile."""
    if _off() or _by_unit():
        return None
    if dsn is None:
        from operating.pg import config
        dsn = config.dsn()

    def run() -> None:
        try:
            out = refresh_if_stale(dsn, retry_after=RETRY_SECONDS)
            print(f"link_marks: {json.dumps(out, sort_keys=True, default=str)}",
                  file=sys.stderr)
        except Exception as error:  # noqa: BLE001 - the slice is read from link_rows
            print(f"link_marks: refresh failed: {type(error).__name__}", file=sys.stderr)

    thread = threading.Thread(target=run, daemon=True, name="plx-link-marks")
    thread.start()
    return thread


def adopt(dsn: str) -> dict[str, Any]:
    """Once, after migration 0109 lands on a database whose kept slice readers take now:
    the kept table taken as the incremental builds' starting point (its basis and files
    recorded, the log's start row taken off), so the first refresh after the next write
    is an incremental one instead of a full one. Refused (``adopted`` False, ``why``)
    unless the log is there and the slice is current now, checked under the refresher's
    and the writers' locks: current means it is the last kept build's with every later
    write carried, the state any later incremental build starts from."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        if not present(cur) or not _has_dirty_log(cur):
            return {"adopted": False, "why": "migration 0028 or 0109 not applied"}
        cur.execute(f"SELECT pg_try_advisory_lock({LOCK})")
        if not cur.fetchone()[0]:
            return {"adopted": False, "why": "a refresh is running"}
        try:
            from ontology.pg_byte_order import key_collate
            basis = _basis(cur, key_collate(conn))
            _take_writers(cur)
            try:
                with conn.transaction():
                    if not vouched_now(cur):
                        return {"adopted": False, "why": "the kept slice is not current"}
                    cur.execute("SELECT ontology.link_marks_ensure_dirty_triggers()")
                    if cur.fetchone()[0]:
                        return {"adopted": False, "why": "dirty-log triggers were missing"}
                    cur.execute(f"SELECT coalesce(max(seq), 0) FROM {DIRTY}")
                    upto = int(cur.fetchone()[0])
                    cur.execute(f"UPDATE ontology.link_marks_state SET basis = %s, "
                                f"leaves = ({_LEAVES_SQL})", (basis,))
                    cur.execute(f"DELETE FROM {DIRTY} WHERE seq <= %s", (upto,))
                    return {"adopted": True, "log_rows_taken_off": cur.rowcount}
            finally:
                cur.execute(f"SELECT pg_advisory_unlock({WRITERS_LOCK})")
        finally:
            cur.execute(f"SELECT pg_advisory_unlock({LOCK})")


def undo(dsn: str) -> None:
    """Drop what migration 0028 and the builds made (``UNDO_SQL``): readers read link_rows
    as before."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.transaction():
            conn.execute(UNDO_SQL)


def main(argv: Sequence[str] | None = None) -> int:
    from operating.pg import config
    parser = argparse.ArgumentParser(prog="python3 -m operating.pg.link_marks")
    parser.add_argument("command", choices=("status", "refresh", "adopt", "undo"))
    parser.add_argument("--dsn", default=None)
    parser.add_argument("--workers", type=int, default=WORKERS)
    parser.add_argument("--if-stale", action="store_true",
                        help="refresh only when readers would not take it now")
    parser.add_argument("--retry-after", type=float, default=None,
                        help="with --if-stale: not within this many seconds of a failure")
    parser.add_argument("--full", action="store_true",
                        help="rebuild every link type, not only those the dirty log names")
    args = parser.parse_args(argv)
    dsn = args.dsn or config.dsn()
    if args.command == "undo":
        undo(dsn)
        print("link_marks: undone")
        return 0
    if args.command == "adopt":
        out = adopt(dsn)
        print(json.dumps(out, sort_keys=True))
        return 0 if out["adopted"] else 1
    if args.command == "status":
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as conn:
            print(json.dumps(status(conn), sort_keys=True, default=str))
        return 0
    if args.if_stale:
        out = refresh_if_stale(dsn, retry_after=args.retry_after, workers=args.workers,
                               log=sys.stderr, full=args.full)
    else:
        out = refresh(dsn, workers=args.workers, log=sys.stderr, full=args.full)
    print(json.dumps(out, sort_keys=True, default=str))
    return 0 if out["readers_use_it"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
