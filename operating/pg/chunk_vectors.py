"""The chunk vectors' narrow table (migration 0052): built per kind, switched, followed.

``search.chunk_vectors`` (kind, content_sha, embed_model, embedding), LIST-partitioned by
kind, one HNSW per partition. ``search.vector_mode.mode`` says where vectors live:

* ``chunks`` (the default): writers UPDATE ``search.chunks.embedding``, readers read it;
* ``narrow``: writers append here (``store``), readers join here from ``search.chunks``
  on (kind, content_sha) under the reader's permission predicate on the chunk row
  (``operating.search.retrievers``, ``operating.pg.dense``), and what is pending is what
  has no row here (``pending_predicate``).

  python3 -m operating.pg.chunk_vectors status
  python3 -m operating.pg.chunk_vectors build [--kind K]...   each kind's partition: copied
      from search.chunks in content_sha ranges (one transaction each, under the WAL budget
      and the disk floor), its HNSW built once over the full table, then attached
  python3 -m operating.pg.chunk_vectors attach-default KIND
      --rehearsed-default-bytes BYTES --cutover-ms MS
      narrow-only schema: attach one new kind from DEFAULT, preserving all models.
      Supply the rehearsed DEFAULT size (pg_total_relation_size, including indexes)
      and a maintenance statement timeout. Rehearse the same kind and vector width.
  python3 -m operating.pg.chunk_vectors switch narrow|chunks  (narrow only once every
      embedded kind has its partition attached)
  python3 -m operating.pg.chunk_vectors catch-up              vectors written to
      search.chunks after a kind was copied (run after the switch)

A kind name is a ``[a-z][a-z0-9_]*`` literal (never anything else inlined into SQL).
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import json
import re
import sys
import threading
import time
from typing import Any, Sequence

KIND = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
PARENT = "search.chunk_vectors"
# one fill statement per content_sha range: 256 ranges by the hash's first two hex digits
RANGES = [f"{i:02x}" for i in range(256)]
HNSW_WITH = "WITH (m = 16, ef_construction = 64)"


def partition_vector_indexes(conn: Any, table: str, part: str) -> list[str]:
    """The vector indexes a new kind partition needs before ATTACH: one per HNSW index the
    parent declares (the halfvec one, or the bit one of migration 0153 once the halfvec one
    is dropped: ``PLX_SEARCH_BQ``), each the parent's own definition on ``table`` under
    ``<part>_<suffix>``, so ATTACH adopts it instead of building a second. The halfvec
    index when the parent declares none (a schema before 0052's parent index)."""
    import re
    rows = conn.execute(
        "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_am a ON a.oid = c.relam "
        "WHERE i.indrelid = %s::regclass AND a.amname = 'hnsw' ORDER BY c.relname",
        (PARENT,)).fetchall()
    out = []
    for name, definition in rows:
        suffix = "bq" if "bit_hamming_ops" in definition else "hnsw"
        body = re.sub(r"^CREATE INDEX \S+ ON (ONLY )?\S+ ", "", definition)
        out.append(f"CREATE INDEX IF NOT EXISTS {part}_{suffix} ON {table} {body}")
    return out or [f"CREATE INDEX IF NOT EXISTS {part}_hnsw ON {table} USING hnsw "
                   f"(embedding halfvec_cosine_ops) {HNSW_WITH}"]
MODE_SECONDS = 30.0
LOAD_KEY = 0x504C58_564C  # PLXVL, shared while a load spans multiple transactions
_load_mode: ContextVar[tuple[Any, str] | None] = ContextVar("vector_load_mode", default=None)
_mode_cache: dict[str, tuple[float, str]] = {}
_mode_lock = threading.Lock()


def _db(conn: Any) -> str:
    info = getattr(conn, "info", None)
    return (f"{getattr(info, 'host', '')}:{getattr(info, 'port', '')}/"
            f"{getattr(info, 'dbname', '')}")


def read_mode(conn: Any) -> str:
    """'narrow' or 'chunks' as the database says now ('chunks' before migration 0052)."""
    row = conn.execute("SELECT to_regclass('search.vector_mode') IS NOT NULL").fetchone()
    if not row[0]:
        return "chunks"
    row = conn.execute("SELECT mode FROM search.vector_mode WHERE singleton").fetchone()
    mode = row[0] if row else "chunks"
    if mode not in ("chunks", "narrow"):
        raise RuntimeError(f"vector_mode_unknown:{mode!r}")
    return mode


def mode(conn: Any) -> str:
    """``read_mode``, kept ``MODE_SECONDS`` per database (a switch reaches every process
    within that: a reader still on 'chunks' sees the vectors stored up to the switch)."""
    pinned = _load_mode.get()
    if pinned and pinned[0] is conn:
        return pinned[1]
    key, now = _db(conn), time.monotonic()
    with _mode_lock:
        hit = _mode_cache.get(key)
        if hit is not None and now - hit[0] < MODE_SECONDS:
            return hit[1]
    value = read_mode(conn)
    with _mode_lock:
        _mode_cache[key] = (now, value)
    return value


@contextmanager
def loading(conn: Any):
    """Use one current layout for selection, writes and index recovery across commits.

    A session lock lets each batch commit normally. A switch fails immediately while
    a load is running. Other loaders can share the lock.
    """
    from psycopg.pq import TransactionStatus
    conn.execute("SELECT pg_advisory_lock_shared(%s)", (LOAD_KEY,))
    try:
        token = _load_mode.set((conn, read_mode(conn)))
        try:
            yield
        finally:
            _load_mode.reset(token)
    finally:
        if not conn.closed:
            if conn.info.transaction_status == TransactionStatus.INERROR:
                conn.rollback()
            conn.execute("SELECT pg_advisory_unlock_shared(%s)", (LOAD_KEY,))


def clear_cache() -> None:
    with _mode_lock:
        _mode_cache.clear()


def narrow(conn: Any) -> bool:
    return mode(conn) == "narrow"


def writing_narrow(conn: Any) -> bool:
    """Select the write target until the batch commits, bypassing the reader cache.

    The main loader already owns a session lock across commits. Standalone
    workers use their own connections and need only protect this transaction.
    """
    pinned = _load_mode.get()
    if pinned and pinned[0] is conn:
        return pinned[1] == "narrow"
    if conn.autocommit:
        raise ValueError("vector_write_requires_transaction")
    conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (LOAD_KEY,))
    return read_mode(conn) == "narrow"


def column_dim(conn: Any, table: str | None = None, column: str = "embedding") -> int | None:
    """Read the vector width where this connection reads and writes the vectors.

    An explicit relation (for example, the entity name index) is independent of
    vector_mode. A missing active column must not fall back to the inactive copy.
    """
    if table is None:
        table = "chunk_vectors" if column == "embedding" and narrow(conn) else "chunks"
    row = conn.execute(
        "SELECT a.atttypmod FROM pg_attribute a "
        "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'search' AND c.relname = %s AND a.attname = %s AND NOT a.attisdropped",
        (table, column)).fetchone()
    return int(row[0]) if row and row[0] and row[0] > 0 else None


def pending_predicate(conn: Any) -> str:
    """The SQL predicate (over an unaliased ``search.chunks``, one ``%s`` = the model) of a
    chunk still without a vector of the model, in the database's mode."""
    if narrow(conn):
        return ("NOT EXISTS (SELECT 1 FROM search.chunk_vectors v WHERE v.kind = "
                "search.chunks.kind AND v.content_sha = search.chunks.content_sha AND "
                "v.embed_model = %s)")
    return "(embedding IS NULL OR embed_model IS DISTINCT FROM %s)"


def explain_wal(conn: Any, sql: str, params: Any) -> tuple[int, int]:
    """Run one write statement under ``EXPLAIN (ANALYZE, WAL)``: (rows its top node returned:
    a write's rows only with ``RETURNING``, WAL bytes this statement itself wrote, heap, TOAST and every index included). The WAL position
    diff around a batch counts every concurrent writer on the cluster too (12-15: a delta
    cycle's writes charged to 12 of 217 embedding batches were 42% of the budget spent);
    this is the statement's own. A plan without the counters raises (never read as 0)."""
    plan = conn.execute("EXPLAIN (ANALYZE, WAL, FORMAT JSON, TIMING OFF, COSTS OFF) " + sql,
                        params).fetchone()[0]
    if isinstance(plan, str):
        plan = json.loads(plan)
    top = plan[0]["Plan"]
    if "WAL Bytes" not in top:
        raise RuntimeError("explain_wal_counters_missing")
    return int(top.get("Actual Rows") or 0), int(top["WAL Bytes"])


_STORE_SQL = (f"INSERT INTO {PARENT} (kind, content_sha, embed_model, embedding) "
              "SELECT DISTINCT c.kind, u.sha, %s, u.vec::halfvec({dim}) "
              "FROM unnest(%s::text[], %s::text[]) AS u(sha, vec) "
              "JOIN search.chunks c ON c.content_sha = u.sha "
              "ON CONFLICT (kind, content_sha, embed_model) DO NOTHING")


def store(conn: Any, model: str, dim: int, shas: Sequence[str], texts: Sequence[str],
          *, wal: list[int] | None = None) -> int:
    """Append one vector per (kind, hash) of the chunks holding each hash (``texts``: the
    vectors as halfvec text); a vector already there is kept. Returns the chunk rows
    the vectors now serve (as the UPDATE's rowcount did). ``wal``: the WAL bytes the
    insert itself wrote are appended to it (``explain_wal``)."""
    sql = _STORE_SQL.format(dim=int(dim))
    params = (model, list(shas), list(texts))
    if wal is None:
        conn.execute(sql, params)
    else:
        wal.append(explain_wal(conn, sql, params)[1])
    n = conn.execute("SELECT count(*) FROM search.chunks WHERE content_sha = ANY(%s)",
                     (list(shas),)).fetchone()[0]
    conn.commit()
    # each unit's bit rows of these texts (migration 0157): the insert's trigger wrote those
    # of the chunks it could see; a chunk committed meanwhile by another writer is added here
    from operating.pg import chunk_bits
    chunk_bits.sync(conn, shas)
    return int(n)


# --- building ---------------------------------------------------------------------------

def _part(kind: str) -> str:
    if not KIND.fullmatch(kind):
        raise ValueError(f"kind_invalid:{kind!r}")
    return f"chunk_vectors_k_{kind}"


def attached(conn: Any) -> dict[str, str]:
    """kind -> partition name of every kind partition attached to the parent."""
    rows = conn.execute(
        "SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) FROM pg_inherits i "
        "JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = %s::regclass",
        (PARENT,)).fetchall()
    out = {}
    for name, bound in rows:
        m = re.match(r"^FOR VALUES IN \('([a-z][a-z0-9_]*)'\)$", bound or "")
        if m:
            out[m.group(1)] = name
    return out


class InlineVectorsUnavailable(ValueError):
    """This operation needs the physical inline copy, regardless of active mode."""


def has_inline_vectors(conn: Any) -> bool:
    """An inline source requires both columns. Do not consult the reader's mode cache."""
    return bool(conn.execute(
        "SELECT count(*) = 2 FROM pg_attribute WHERE attrelid = to_regclass('search.chunks') "
        "AND attnum > 0 AND NOT attisdropped AND attname IN ('embedding', 'embed_model')"
    ).fetchone()[0])


def _require_inline(conn: Any) -> None:
    if not has_inline_vectors(conn):
        raise InlineVectorsUnavailable("inline_chunk_vectors_unavailable")


def embedded_kinds(conn: Any) -> list[str]:
    """Kinds with at least one chunk holding a vector in search.chunks (a skip scan)."""
    from operating.pg import dense
    _require_inline(conn)
    return [k for k in dense.present_kinds(conn)
            if conn.execute("SELECT EXISTS (SELECT 1 FROM search.chunks WHERE kind = %s "
                            "AND embedding IS NOT NULL)", (k,)).fetchone()[0]]


def _fill_sql(kind: str, table: str, lo: str, hi: str | None) -> str:
    """One range of a kind's vectors from search.chunks (one row per hash and model)."""
    upper = f" AND c.content_sha < '{hi}'" if hi else ""
    return (f"INSERT INTO {table} (kind, content_sha, embed_model, embedding) "
            f"SELECT DISTINCT ON (c.content_sha, c.embed_model) c.kind, c.content_sha, "
            f"c.embed_model, c.embedding FROM search.chunks c WHERE c.kind = '{kind}' "
            f"AND c.embedding IS NOT NULL AND c.embed_model IS NOT NULL "
            f"AND c.content_sha >= '{lo}'{upper} "
            f"ORDER BY c.content_sha, c.embed_model "
            f"ON CONFLICT (kind, content_sha, embed_model) DO NOTHING")


def _ranges() -> list[tuple[str, str | None]]:
    edges = [""] + RANGES[1:]
    return [(edges[i], edges[i + 1] if i + 1 < len(edges) else None)
            for i in range(len(edges))]


def _fill(dsn: str, kind: str, table: str, budget: Any, longest: float,
          workers: int) -> int:
    """Every range of a kind into ``table``, ``workers`` connections at once (the copy is
    random heap reads by hash: one connection read ~700 rows/s on the full-size copy);
    each range its own transaction, each asks the WAL budget first; the first failure
    stops the rest."""
    import concurrent.futures as cf
    import psycopg
    ranges = _ranges()
    stop = threading.Event()

    def run(part: list[tuple[str, str | None]]) -> int:
        n = 0
        with psycopg.connect(dsn, autocommit=True) as conn:
            for lo, hi in part:
                if stop.is_set():
                    break
                budget.wait(max_seconds=longest, stop=stop)
                with conn.transaction():
                    n += conn.execute(_fill_sql(kind, table, lo, hi)).rowcount
        return n

    parts = [ranges[i::max(1, workers)] for i in range(max(1, workers))]
    total = 0
    with cf.ThreadPoolExecutor(max_workers=len(parts)) as pool:
        futures = [pool.submit(run, p) for p in parts]
        try:
            for f in cf.as_completed(futures):
                total += f.result()
        except BaseException:
            stop.set()
            raise
    return total


def build_kind(dsn: str, kind: str, *, budget: Any = None, min_free: int | None = None,
               maintenance_mem: str = "8GB", log: Any = None,
               workers: int = 8) -> dict[str, Any]:
    """Copy, index and attach one kind's partition; a kind already attached is skipped.
    The standalone table survives a stop (the next build resumes its ranges by
    ``ON CONFLICT DO NOTHING``); it is attached only after its HNSW is built."""
    import psycopg
    from operating.pg import wal_budget
    part = _part(kind)
    table = f"search.{part}"
    log = log or (lambda e: print(json.dumps(e), file=sys.stderr, flush=True))
    started = time.monotonic()
    with psycopg.connect(dsn, autocommit=True) as conn:
        if kind in attached(conn):
            return {"kind": kind, "skipped": "attached"}
        # Explicit --kind bypasses embedded_kinds. Refuse before creating any
        # detached build artifacts if there is no inline source to copy.
        _require_inline(conn)
        floor = wal_budget.min_free_bytes() if min_free is None else min_free
        from operating.pg import business_comms
        path = business_comms.disk_path(conn)
        budget = budget or wal_budget.Budget.for_conn(conn, job=f"chunk_vectors:{kind}",
                                                      free_path=path, min_free=floor)
        longest = wal_budget.max_wait_seconds()
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (LIKE {PARENT} INCLUDING DEFAULTS "
                     f"INCLUDING CONSTRAINTS)")
        # the bound as a constraint: ATTACH then skips its validating scan
        conn.execute(f"DO $$ BEGIN ALTER TABLE {table} ADD CONSTRAINT {part}_kind CHECK "
                     f"(kind IS NOT NULL AND kind = '{kind}'); EXCEPTION WHEN "
                     f"duplicate_object THEN NULL; END $$")
        # the key as a constraint: ATTACH adopts only a child index that backs one, so a plain
        # unique index stayed beside a second one ATTACH built (12-11: ~1.4 GB, both
        # maintained on every vector insert)
        conn.execute(f"DO $$ BEGIN ALTER TABLE {table} ADD CONSTRAINT {part}_pkey PRIMARY KEY "
                     f"(kind, content_sha, embed_model); EXCEPTION WHEN invalid_table_definition "
                     f"OR duplicate_table OR duplicate_object THEN NULL; END $$")
        rows = _fill(dsn, kind, table, budget, longest, workers)
        log({"kind": kind, "copied": rows, "seconds": round(time.monotonic() - started, 1)})
        budget.wait(max_seconds=longest)
        conn.execute(f"SET maintenance_work_mem = '{maintenance_mem}'")
        conn.execute("SET max_parallel_maintenance_workers = 7")
        for statement in partition_vector_indexes(conn, table, part):
            conn.execute(statement)
        indexed = round(time.monotonic() - started, 1)
        budget.wait(max_seconds=longest)
        with conn.transaction():
            conn.execute("SET LOCAL lock_timeout = '10s'")
            _attach(conn, kind)
        n = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return {"kind": kind, "rows": int(n), "copied": rows, "index_built_at_s": indexed,
            "seconds": round(time.monotonic() - started, 1), **budget.report()}


def _lock_default(conn: Any) -> bool:
    """Fence the partition map and take ATTACH's final DEFAULT lock up front.

    A reader that later writes must never deadlock with a lock upgrade. Yield
    to existing readers immediately, before copying rows or creating indexes.
    Recheck the name under lock: a detached table still has its old name.
    """
    conn.execute(f"LOCK TABLE ONLY {PARENT} IN SHARE UPDATE EXCLUSIVE MODE NOWAIT")
    conn.execute("LOCK TABLE ONLY search.chunk_vectors_other IN ACCESS EXCLUSIVE MODE NOWAIT")
    return bool(conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_partitioned_table p "
        "WHERE p.partrelid = 'search.chunk_vectors'::regclass "
        "AND p.partdefid = 'search.chunk_vectors_other'::regclass "
        "AND NOT row_security_active(p.partdefid))").fetchone()[0])


def _attach(conn: Any, kind: str) -> int:
    """Inside the cutover transaction. Roll back if the default and build disagree."""
    from psycopg.pq import TransactionStatus
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("vector_attach_requires_transaction")
    table = f"search.{_part(kind)}"
    # The narrow preflight already holds these locks through transaction end.
    if not _lock_default(conn):
        raise ValueError("vector_default_changed")
    conn.execute(f"LOCK TABLE ONLY {table} IN ACCESS EXCLUSIVE MODE NOWAIT")
    cols = "kind, content_sha, embed_model, embedding"
    conn.execute(f"INSERT INTO {table} ({cols}) SELECT {cols} "
                 "FROM search.chunk_vectors_other WHERE kind = %s ON CONFLICT DO NOTHING",
                 (kind,))
    # An interrupted inline build may already hold this key. Never throw away a
    # different value. ATTACH rejects any remaining DEFAULT row of this kind.
    moved = conn.execute(
        f"DELETE FROM search.chunk_vectors_other d USING {table} t "
        "WHERE d.kind = %s AND (d.kind, d.content_sha, d.embed_model) = "
        "(t.kind, t.content_sha, t.embed_model) "
        "AND halfvec_send(d.embedding) = halfvec_send(t.embedding)", (kind,)).rowcount
    if conn.execute("SELECT EXISTS (SELECT 1 FROM search.chunk_vectors_other WHERE kind = %s)",
                    (kind,)).fetchone()[0]:
        raise ValueError("default_vector_conflict")
    conn.execute(f"ALTER TABLE {PARENT} ATTACH PARTITION {table} FOR VALUES IN ('{kind}')")
    for role in ("plx_api", "plx_eval"):
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
            conn.execute(f"GRANT SELECT ON {table} TO {role}")
    return moved


def attach_default(dsn: str, kind: str, *, budget: Any = None,
                   rehearsed_default_bytes: int | None = None,
                   cutover_ms: int | None = None) -> dict[str, Any]:
    """Explicit only, for a new kind on a narrow-only schema. One cutover transaction.

    The parent supplies its key and HNSW on ATTACH. Use the database's configured
    placement, and never reuse or delete a table left by a different build.
    """
    import psycopg
    from operating.pg import bulk, business_comms, kind_indexes, migrate, wal_budget
    table = f"search.{_part(kind)}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        budget = budget or wal_budget.Budget.for_conn(
            conn, job=f"chunk_vectors:{kind}", free_path=business_comms.disk_path(conn),
            min_free=wal_budget.min_free_bytes())
        budget.wait(max_seconds=wal_budget.max_wait_seconds())
        with conn.transaction():
            conn.execute("SET LOCAL lock_timeout = '10s'")
            for key in (LOAD_KEY, migrate.LOCK_KEY, kind_indexes.BUILD_LOCK_KEY):
                if not conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,)).fetchone()[0]:
                    return {"refused": "vector_maintenance_running"}
            if read_mode(conn) != "narrow" or conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_attribute "
                    "WHERE attrelid = 'search.chunks'::regclass AND NOT attisdropped "
                    "AND attname IN ('embedding', 'embed_model')) OR EXISTS ("
                    "SELECT 1 FROM pg_trigger WHERE tgrelid = 'search.chunks'::regclass "
                    "AND tgname = 'reader_bits_sync' AND tgenabled <> 'D')").fetchone()[0]:
                return {"refused": "narrow_only_schema_required"}
            config = conn.execute("SELECT model, dim FROM search.embedding_config "
                                  "WHERE singleton FOR SHARE").fetchone()
            if (not config or not config[0] or config[1] != column_dim(conn, "chunk_vectors")
                    or not bulk.vector_index_present(conn) or not conn.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_partitioned_table p "
                        "JOIN pg_index i ON i.indrelid = p.partrelid "
                        "WHERE p.partrelid = 'search.chunk_vectors'::regclass "
                        "AND p.partdefid = to_regclass('search.chunk_vectors_other') "
                        "AND i.indisprimary AND i.indisvalid AND i.indisready "
                        "AND NOT row_security_active(p.partdefid))").fetchone()[0]):
                return {"refused": "narrow_layout_incomplete"}
            if kind in attached(conn):
                return {"kind": kind, "skipped": "attached"}
            if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None:
                return {"refused": "detached_vector_table_exists"}
            # ATTACH validates the entire DEFAULT and builds the new HNSW.
            # Refuse input larger than the operator rehearsed.
            if (type(rehearsed_default_bytes) is not int or rehearsed_default_bytes <= 0
                    or type(cutover_ms) is not int or cutover_ms <= 0):
                return {"refused": "vector_rehearsal_required"}
            # Never relax a shorter timeout imposed by the database.
            conn.execute(
                "SELECT set_config('statement_timeout', "
                "least(nullif(setting::int, 0), %s)::text, true) "
                "FROM pg_settings WHERE name = 'statement_timeout'", (cutover_ms,))
            try:
                with conn.transaction():
                    if not _lock_default(conn):
                        return {"refused": "vector_default_changed"}
            except psycopg.errors.LockNotAvailable:
                return {"refused": "vector_partition_busy"}
            size = conn.execute(
                "SELECT pg_total_relation_size('search.chunk_vectors_other')").fetchone()[0]
            if size > rehearsed_default_bytes:
                return {"refused": "default_exceeds_rehearsal", "default_bytes": size}
            conn.execute(f"CREATE TABLE {table} (LIKE {PARENT} INCLUDING DEFAULTS "
                         "INCLUDING CONSTRAINTS)")
            moved = _attach(conn, kind)
            if attached(conn).get(kind) != _part(kind) or not bulk.vector_index_present(conn):
                raise ValueError("narrow_partition_not_verified")
    return {"kind": kind, "moved": moved}


def build(dsn: str, kinds: Sequence[str] | None = None, **kw: Any) -> list[dict[str, Any]]:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        todo = list(kinds) if kinds else embedded_kinds(conn)
    for k in todo:
        _part(k)        # every name checked before any work
    return [build_kind(dsn, k, **kw) for k in todo]


def missing(conn: Any) -> dict[str, int]:
    """Per kind, the (hash, model) vectors search.chunks holds that this table does not."""
    _require_inline(conn)  # An unavailable source is not a zero-missing result.
    rows = conn.execute(
        "SELECT c.kind, count(*) FROM (SELECT DISTINCT kind, content_sha, embed_model FROM "
        "search.chunks WHERE embedding IS NOT NULL AND embed_model IS NOT NULL) c "
        "WHERE NOT EXISTS (SELECT 1 FROM search.chunk_vectors v WHERE v.kind = c.kind AND "
        "v.content_sha = c.content_sha AND v.embed_model = c.embed_model) "
        "GROUP BY c.kind ORDER BY c.kind").fetchall()
    return {k: int(n) for k, n in rows}


def switch(dsn: str, to: str) -> dict[str, Any]:
    """Set the mode. 'narrow' is refused while an embedded kind has no attached partition
    (its readers would lose every vector of it until a build)."""
    import psycopg
    if to not in ("chunks", "narrow"):
        raise ValueError(f"vector_mode_unknown:{to!r}")
    from . import kind_indexes, migrate
    with psycopg.connect(dsn) as conn:
        # Coordinate both one-transaction maintenance and concurrent kind builds.
        for key in (LOAD_KEY, migrate.LOCK_KEY, kind_indexes.BUILD_LOCK_KEY):
            if not conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,)).fetchone()[0]:
                return {"refused": "vector_maintenance_running"}
        # Both directions are legacy operations. Never point writers back at
        # missing columns, or infer coverage from an absent source.
        if not has_inline_vectors(conn):
            return {"refused": "inline_chunk_vectors_unavailable"}
        if to == "narrow":
            lacking = sorted(set(embedded_kinds(conn)) - set(attached(conn)))
            if lacking:
                return {"refused": "kinds_not_built", "kinds": lacking}
        changed = conn.execute("UPDATE search.vector_mode SET mode = %s, changed_at = now() "
                               "WHERE singleton", (to,))
        if changed.rowcount == 0:
            return {"refused": "vector_mode_missing"}
    clear_cache()
    return {"mode": to}


def catch_up(dsn: str, *, budget: Any = None) -> dict[str, int]:
    """Vectors search.chunks gained after their kind was copied, appended (each kind's
    ranges one transaction each, under the WAL budget)."""
    import psycopg
    from operating.pg import wal_budget
    out: dict[str, int] = {}
    with psycopg.connect(dsn, autocommit=True) as conn:
        _require_inline(conn)
        budget = budget or wal_budget.Budget.for_conn(conn, job="chunk_vectors:catch_up")
        longest = wal_budget.max_wait_seconds()
        for kind in sorted(attached(conn)):
            n = 0
            for lo, hi in _ranges():
                budget.wait(max_seconds=longest)
                with conn.transaction():
                    n += conn.execute(_fill_sql(kind, PARENT, lo, hi)).rowcount
            out[kind] = n
    return out


def status(dsn: str) -> dict[str, Any]:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        parts = attached(conn)
        sizes = {k: conn.execute("SELECT pg_total_relation_size(%s::regclass)",
                                 (f"search.{p}",)).fetchone()[0] for k, p in parts.items()}
        return {"mode": read_mode(conn), "attached": sorted(parts),
                "gb": {k: round(v / 1024 ** 3, 2) for k, v in sizes.items()}}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="chunk_vectors", description=__doc__.split("\n")[0])
    ap.add_argument("command", choices=("status", "build", "switch", "catch-up", "missing",
                                        "attach-default"))
    ap.add_argument("to", nargs="?")
    ap.add_argument("--kind", action="append")
    ap.add_argument("--dsn")
    ap.add_argument("--rehearsed-default-bytes", type=int)
    ap.add_argument("--cutover-ms", type=int)
    args = ap.parse_args(argv)
    from operating.pg import config
    dsn = args.dsn or config.dsn()
    try:
        if args.command == "status":
            out: Any = status(dsn)
        elif args.command == "attach-default":
            if not args.to or args.kind:
                ap.error("attach-default requires a single positional kind")
            out = attach_default(dsn, args.to, rehearsed_default_bytes=args.rehearsed_default_bytes,
                                 cutover_ms=args.cutover_ms)
        elif args.command == "build":
            out = build(dsn, args.kind)
        elif args.command == "switch":
            out = switch(dsn, args.to or "")
        elif args.command == "catch-up":
            out = catch_up(dsn)
        else:
            import psycopg
            with psycopg.connect(dsn, autocommit=True) as conn:
                out = missing(conn)
    except InlineVectorsUnavailable as exc:
        out = {"refused": str(exc)}
    print(json.dumps(out, default=str))
    return 1 if isinstance(out, dict) and out.get("refused") else 0


if __name__ == "__main__":
    sys.exit(main())
