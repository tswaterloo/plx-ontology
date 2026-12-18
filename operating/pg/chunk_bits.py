"""Each audience unit's own copy of the 1-bit text vectors (migration 0157): filled, read, switched.

``search.chunk_bits`` (kind, audience_key, content_sha, embed_model, bits): one row per
(kind, unit, text hash, model) of the narrow vector table (``operating.pg.chunk_vectors``),
the sign bits of the text's vector, its primary key in the reader's slice order with the bits
in the index. A reader whose rows of a kind are few against the kind's size is ranked over
those rows only (``operating.search.retrievers._slice_part``): read from the index alone in
Hamming order, the best re-checked with the full vector and the reader's predicate on the
chunk row. Kept current by the 0157 triggers on ``search.chunks`` and ``search.chunk_vectors``
and by ``sync`` after each vector write (``chunk_vectors.store``).

A kind is read from here only while ``search.chunk_bits_kinds`` says its fill finished for the
partition attached now (same oid) and the triggers are enabled (``ready_kinds``); anything
else (no table, a kind attached or rebuilt after its fill, a truncate) reads that kind as
before, by its walk.

  python3 -m operating.pg.chunk_bits status
  python3 -m operating.pg.chunk_bits fill [--kind K]...   each attached kind (the largest
      last), one transaction per ``--batch`` text hashes in hash order, under the WAL budget
      and the disk floor; resumes after the last hash done; vacuums the table (its pages
      marked all-visible, for the index-only slice read) and marks the kind ready at the end
  python3 -m operating.pg.chunk_bits switch off [--kind K]...   read every (or K) kind by its
      walk again; a fill marks it ready again

A kind name is a ``[a-z][a-z0-9_]*`` literal checked against the catalog (never anything else
inlined into SQL). Prints JSON lines of counts only.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from typing import Any, Sequence

from operating.pg import chunk_vectors

TABLE = "search.chunk_bits"
KINDS_TABLE = "search.chunk_bits_kinds"
TRIGGERS = {"search.chunks": ("chunk_bits_chunk_write", "chunk_bits_chunk_move",
                              "chunk_bits_chunk_drop", "chunk_bits_chunk_truncate"),
            "search.chunk_vectors": ("chunk_bits_vector_write", "chunk_bits_vector_truncate")}
# Text hashes per fill transaction (12-17 live: ~4,500 rows/s from the teams partition).
BATCH = 50000
STATE_SECONDS = 30.0
_PART = re.compile(r"^chunk_vectors_k_[a-z][a-z0-9_]{0,40}$")

_cache: dict[tuple[str, str], tuple[float, Any]] = {}
_lock = threading.Lock()


def _db(conn: Any) -> str:
    info = getattr(conn, "info", None)
    return (f"{getattr(info, 'host', '')}:{getattr(info, 'port', '')}/"
            f"{getattr(info, 'dbname', '')}")


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _cached(conn: Any, name: str, load: Any) -> Any:
    key, now = (_db(conn), name), time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < STATE_SECONDS:
            return hit[1]
    value = load()
    with _lock:
        _cache[key] = (now, value)
    return value


def _present(conn: Any) -> bool:
    return bool(conn.execute(f"SELECT to_regclass('{TABLE}') IS NOT NULL "
                             f"AND to_regclass('{KINDS_TABLE}') IS NOT NULL").fetchone()[0])


def triggers_enabled(conn: Any) -> bool:
    """Every 0157 trigger is there and enabled (a table rebuilt without them goes stale)."""
    for table, names in TRIGGERS.items():
        n = conn.execute(
            "SELECT count(*) FROM pg_trigger WHERE tgrelid = to_regclass(%s) "
            "AND tgname = ANY(%s) AND tgenabled IN ('O', 'A')", (table, list(names))).fetchone()[0]
        if int(n) != len(names):
            return False
    return True


def read_ready_kinds(conn: Any) -> frozenset[str]:
    """The kinds read from ``search.chunk_bits`` now: filled for the partition attached now
    (same oid), with every trigger enabled; empty without the tables."""
    if not _present(conn) or not triggers_enabled(conn):
        return frozenset()
    parts = chunk_vectors.attached(conn)
    rows = conn.execute(f"SELECT kind, part_oid FROM {KINDS_TABLE} WHERE ready").fetchall()
    out = set()
    for kind, oid in rows:
        name = parts.get(kind)
        if name is None or oid is None:
            continue
        now = conn.execute("SELECT to_regclass(%s)::oid", (f"search.{name}",)).fetchone()[0]
        if now is not None and int(now) == int(oid):
            out.add(kind)
    return frozenset(out)


def ready_kinds(conn: Any) -> frozenset[str]:
    """``read_ready_kinds``, kept ``STATE_SECONDS`` per database."""
    return _cached(conn, "ready_kinds", lambda: read_ready_kinds(conn))


def kind_sizes(conn: Any) -> dict[str, float]:
    """Per attached kind, the planner's row estimate of its vector partition (0 when never
    analysed), kept ``STATE_SECONDS`` per database."""
    def load() -> dict[str, float]:
        parts = chunk_vectors.attached(conn)
        if not parts:
            return {}
        rows = conn.execute(
            "SELECT c.relname, greatest(c.reltuples, 0) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'search' AND c.relname = ANY(%s)",
            (list(parts.values()),)).fetchall()
        by_name = {name: float(n) for name, n in rows}
        return {kind: by_name.get(name, 0.0) for kind, name in parts.items()}
    return _cached(conn, "kind_sizes", load)


def sync(conn: Any, shas: Sequence[str]) -> int:
    """The rows of every chunk now holding one of ``shas`` whose vector is stored, added when
    missing (a chunk written while its hash's vector was being written, each in a transaction
    the other's trigger could not see). Called by ``chunk_vectors.store`` after its commit;
    commits. A database without the table: 0."""
    if not shas or not _present(conn):
        return 0
    n = conn.execute(
        f"INSERT INTO {TABLE} (kind, audience_key, content_sha, embed_model, bits) "
        "SELECT v.kind, c.audience_key, v.content_sha, v.embed_model, "
        "binary_quantize(v.embedding) FROM search.chunk_vectors v "
        "JOIN LATERAL (SELECT DISTINCT c.audience_key FROM search.chunks c "
        "WHERE c.content_sha = v.content_sha AND c.kind = v.kind) c ON true "
        "WHERE v.content_sha = ANY(%s) ON CONFLICT DO NOTHING", (list(shas),)).rowcount or 0
    conn.commit()
    return int(n)


def _kinds(conn: Any, wanted: Sequence[str] | None) -> list[tuple[str, str]]:
    parts = chunk_vectors.attached(conn)
    if wanted:
        unknown = sorted(set(wanted) - set(parts))
        if unknown:
            raise ValueError(f"kind_not_attached:{','.join(unknown)}")
    todo = [(k, parts[k]) for k in sorted(parts) if not wanted or k in wanted]
    for kind, name in todo:
        if not chunk_vectors.KIND.match(kind) or not _PART.match(name):
            raise ValueError(f"kind_invalid:{kind!r}")
    sizes = kind_sizes(conn)
    return sorted(todo, key=lambda kn: (sizes.get(kn[0], 0.0), kn[0]))


def _vacuum(conn: Any, kind: str) -> float | None:
    """``VACUUM (ANALYZE)`` of the table (outside a transaction; it reads only the pages not
    yet marked); the share of its pages marked all-visible after it (below 1 while a
    transaction older than the rows written is still open: autovacuum marks them later,
    0158), None for an empty table. First a synchronous commit, which flushes the write-ahead
    log through every commit before it: a page is marked only once each row's commit is on
    disk (a session committing asynchronously, ``synchronous_commit = off``, leaves its rows
    unmarkable until the log writer's next flush)."""
    with conn.transaction():
        conn.execute("SET LOCAL synchronous_commit = on")
        conn.execute(f"UPDATE {KINDS_TABLE} SET changed_at = now() WHERE kind = %s", (kind,))
    conn.execute(f"VACUUM (ANALYZE) {TABLE}")
    pages, seen = conn.execute(
        f"SELECT relpages, relallvisible FROM pg_class WHERE oid = '{TABLE}'::regclass"
    ).fetchone()
    return round(int(seen) / int(pages), 4) if pages else None


def fill(dsn: str, *, kinds: Sequence[str] | None = None, batch: int = BATCH,
         budget: Any = None, min_free: int | None = None) -> dict[str, Any]:
    """Each kind's rows from its attached partition, ``batch`` text hashes per transaction in
    hash order after the last one done; the WAL budget is asked between batches (never
    inside one). A kind is marked ready, for the partition it was filled from, only when its
    last batch is done and the triggers are enabled (they keep it current from then on)."""
    import psycopg
    from operating.pg import business_comms, wal_budget
    t = time.monotonic()
    out: dict[str, Any] = {"kinds": {}}
    with psycopg.connect(dsn, autocommit=True) as conn:
        if not _present(conn):
            return {"refused": "chunk_bits_table_missing"}
        if not triggers_enabled(conn):
            return {"refused": "chunk_bits_triggers_disabled"}
        floor = wal_budget.min_free_bytes() if min_free is None else min_free
        budget = budget or wal_budget.Budget.for_conn(
            conn, job="chunk_bits:fill", free_path=business_comms.disk_path(conn),
            min_free=floor)
        longest = wal_budget.max_wait_seconds()
        for kind, name in _kinds(conn, kinds):
            oid = int(conn.execute("SELECT to_regclass(%s)::oid", (f"search.{name}",)
                                   ).fetchone()[0])
            row = conn.execute(f"SELECT part_oid, fill_after FROM {KINDS_TABLE} WHERE kind = %s",
                               (kind,)).fetchone()
            # a fill of another partition of this kind (rebuilt since) starts over
            after = row[1] if row and row[0] is not None and int(row[0]) == oid else None
            conn.execute(
                f"INSERT INTO {KINDS_TABLE} (kind, part_oid, ready, fill_after) "
                "VALUES (%s, %s, false, %s) ON CONFLICT (kind) DO UPDATE SET "
                "part_oid = excluded.part_oid, ready = false, fill_after = excluded.fill_after, "
                "filled_at = NULL, changed_at = now()", (kind, oid, after))
            rows = batches = 0
            while True:
                budget.wait(max_seconds=longest)
                upto = conn.execute(
                    f"SELECT max(content_sha) FROM (SELECT content_sha FROM search.{name} "
                    "WHERE content_sha > %s ORDER BY content_sha LIMIT %s) x",
                    (after or "", int(batch))).fetchone()[0]
                if upto is None:
                    break
                with conn.transaction():
                    rows += conn.execute(
                        f"INSERT INTO {TABLE} (kind, audience_key, content_sha, embed_model, bits) "
                        "SELECT v.kind, c.audience_key, v.content_sha, v.embed_model, "
                        f"binary_quantize(v.embedding) FROM search.{name} v "
                        "JOIN LATERAL (SELECT DISTINCT c.audience_key FROM search.chunks c "
                        "WHERE c.content_sha = v.content_sha AND c.kind = v.kind) c ON true "
                        "WHERE v.content_sha > %s AND v.content_sha <= %s "
                        "ON CONFLICT DO NOTHING", (after or "", upto)).rowcount or 0
                    conn.execute(f"UPDATE {KINDS_TABLE} SET fill_after = %s, changed_at = now() "
                                 "WHERE kind = %s", (upto, kind))
                after, batches = upto, batches + 1
            # the rows just written are read index-only only once their pages are marked
            # all-visible (12-18 live: a slice read before any vacuum fetched every one of
            # its 989,434 rows from the table, past the dense list's limit): marked before
            # the kind is read from here
            visible = _vacuum(conn, kind)
            with conn.transaction():
                # ready only for the partition filled, and only with the triggers on
                still = conn.execute("SELECT to_regclass(%s)::oid", (f"search.{name}",)
                                     ).fetchone()[0]
                ok = still is not None and int(still) == oid and triggers_enabled(conn)
                conn.execute(f"UPDATE {KINDS_TABLE} SET ready = %s, fill_after = NULL, "
                             "filled_at = CASE WHEN %s THEN now() END, changed_at = now() "
                             "WHERE kind = %s", (ok, ok, kind))
            out["kinds"][kind] = {"inserted": rows, "batches": batches, "ready": ok,
                                  "pages_all_visible": visible}
        clear_cache()
    out["seconds"] = round(time.monotonic() - t, 1)
    out.update(budget.report())
    return out


def switch_off(dsn: str, kinds: Sequence[str] | None = None) -> dict[str, Any]:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        if not _present(conn):
            return {"refused": "chunk_bits_table_missing"}
        n = conn.execute(f"UPDATE {KINDS_TABLE} SET ready = false, changed_at = now() "
                         "WHERE ready AND (%s::text[] IS NULL OR kind = ANY(%s::text[]))",
                         (list(kinds) if kinds else None,) * 2).rowcount
        clear_cache()
    return {"switched_off": int(n or 0)}


def status(dsn: str) -> dict[str, Any]:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        if not _present(conn):
            return {"present": False}
        ready = sorted(read_ready_kinds(conn))
        rows = conn.execute(f"SELECT kind, ready, fill_after IS NOT NULL, filled_at "
                            f"FROM {KINDS_TABLE} ORDER BY kind").fetchall()
        n = conn.execute("SELECT greatest(reltuples, 0)::bigint FROM pg_class "
                         f"WHERE oid = '{TABLE}'::regclass").fetchone()[0]
        triggers = triggers_enabled(conn)
    return {"present": True, "triggers": triggers, "read_now": ready,
            "kinds": {k: {"ready": r, "fill_in_progress": f,
                          "filled_at": None if at is None else at.isoformat()}
                      for k, r, f, at in rows},
            "rows_estimate": int(n)}


def main(argv: Sequence[str] | None = None) -> int:
    from operating.pg import config
    ap = argparse.ArgumentParser(prog="chunk_bits", description=__doc__.split("\n")[0])
    ap.add_argument("--dsn", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    f = sub.add_parser("fill")
    f.add_argument("--kind", action="append", default=None)
    f.add_argument("--batch", type=int, default=BATCH)
    s = sub.add_parser("switch")
    s.add_argument("to", choices=("off",))
    s.add_argument("--kind", action="append", default=None)
    args = ap.parse_args(argv)
    dsn = args.dsn or config.dsn()
    if args.cmd == "status":
        out = status(dsn)
    elif args.cmd == "fill":
        out = fill(dsn, kinds=args.kind, batch=args.batch)
    else:
        out = switch_off(dsn, args.kind)
    print(json.dumps(out))
    return 2 if "refused" in out else 0


if __name__ == "__main__":
    sys.exit(main())
