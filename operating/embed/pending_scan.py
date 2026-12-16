"""What the search index still has to embed, and how much of it dense search can see, read
on a hot standby in short block-range slices.

The follower's Spark pass used to read its pending hashes with one statement over every
chunk (``store.pending``: a full scan, an anti-join to the vectors, a sort) and count them
with a second (``remote.count_pending``). On the s7d3d standby, fed WAL in batches by
archive recovery, a statement that long is cancelled by the replay ("conflict with
recovery": 12-14/15, 20 failed runs in 24 h; ``hot_standby_feedback`` has no effect without
a streaming connection). Here the heap is read in ``ctid`` block ranges (a TID range scan
each, ~2 s warm for 1/32 of 12.4M rows), several side by side on their own connections, a
slice the replay cancels read again on a fresh connection. One pass yields both:

* the pending hashes, in the follower's ``recent`` order (``store.pending``: round-robin
  across kinds by each hash's best kind, newest and highest authority first; ``recent_order``
  is that order over the rows; a test holds the two equal), with their exact number;
* each kind's chunk count and vector count: the embedded-share gate's input
  (``follow.gate_from_counts``, the one definition of the gate).

Every slice is its own snapshot: a chunk rewritten while the slices run can be read twice
(its hash is kept once) or not at all (it is read on the next run). The pass says when it
ran and how many slices it read again; a slice that fails ``attempts`` times fails the pass
(``ScanFailed``), never a short list read as complete.
"""
from __future__ import annotations

import datetime as dt
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from . import store as st

# Heap blocks a slice reads (8 KiB each: ~512 MiB, ~2 s warm on the s7d3d standby).
SLICE_BLOCKS = 65_536
# Connections reading slices side by side. plx_eval may hold 80 connections on the
# standby across every Spark run; the chunking workers hold up to 4 more of them.
WORKERS = 6
# Reads of one slice before the pass fails (a recovery conflict, a dropped connection).
ATTEMPTS = 4


class ScanFailed(RuntimeError):
    """A slice could not be read in ``ATTEMPTS`` tries; the text says which and why."""


@dataclass
class Scan:
    """One pass: pending hashes in the follower's order, their number, each kind's counts."""
    pending: list[str]
    counts: dict[str, list[int]]          # kind -> [chunks, chunks with a vector]
    slices: int
    retried: int
    seconds: float
    as_of: str | None                     # the standby's last replayed commit, when read
    errors: list[str] = field(default_factory=list)

    def status(self) -> dict[str, Any]:
        return {"basis": "standby_block_slices", "slices": self.slices,
                "slices_read_again": self.retried, "seconds": round(self.seconds, 1),
                "pending": len(self.pending), "as_of": self.as_of,
                **({"errors": self.errors[-3:]} if self.errors else {})}


def _retryable(exc: BaseException) -> bool:
    import psycopg
    from psycopg.errors import QueryCanceled, SerializationFailure
    seen: set[int] = set()
    error: BaseException | None = exc
    while error is not None and id(error) not in seen:
        # a recovery conflict (40001), a cancel, or the session the replay terminated
        if isinstance(error, (SerializationFailure, QueryCanceled, psycopg.OperationalError)):
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


def _slice_sql(predicate: str) -> str:
    """Per slice: each kind's (chunks, vectors) and the pending rows of embedded kinds."""
    return (
        "WITH s AS MATERIALIZED (SELECT kind, content_sha, occurred_at, authority, "
        f"{predicate} AS pend FROM search.chunks "
        "WHERE ctid >= format('(%%s,0)', %s::bigint)::tid "
        "AND (%s::bigint IS NULL OR ctid < format('(%%s,0)', %s::bigint)::tid)) "
        "SELECT kind, NULL::text, NULL::timestamptz, NULL::int, count(*), "
        "count(*) FILTER (WHERE NOT pend) FROM s GROUP BY kind "
        "UNION ALL SELECT kind, content_sha, occurred_at, authority, NULL, NULL FROM s "
        "WHERE pend AND kind <> ALL(%s::text[])")


def recent_order(rows: Iterable[tuple[str, str, Any, Any]]) -> list[str]:
    """The pending hashes of ``rows`` (kind, content_sha, occurred_at, authority) in the
    order ``store.pending(order='recent')`` gives them: grouped by hash (its best kind by
    ``store.PRIORITY``, newest time, highest authority), numbered within its best kind
    newest first, then taken slot by slot across the kinds."""
    prio = {kind: i + 1 for i, kind in enumerate(st.PRIORITY)}
    by_sha: dict[str, list[Any]] = {}
    for kind, sha, at, auth in rows:
        rank = prio.get(kind, 99)
        key = f"{rank:02d}:{kind}"
        held = by_sha.get(sha)
        if held is None:
            by_sha[sha] = [key, rank, at, auth]
            continue
        if key < held[0]:
            held[0] = key
        if rank < held[1]:
            held[1] = rank
        if at is not None and (held[2] is None or at > held[2]):
            held[2] = at
        if auth is not None and (held[3] is None or auth > held[3]):
            held[3] = auth

    def newest_first(item: tuple[str, list[Any]]) -> tuple:
        sha, (_, _, at, auth) = item
        # time DESC NULLS LAST, authority DESC (Postgres puts NULL first there), hash ASC
        return (at is None, _neg_time(at), auth is not None, -(auth or 0), sha)

    slotted: list[tuple] = []
    groups: dict[str, list[tuple[str, list[Any]]]] = {}
    for item in by_sha.items():
        groups.setdefault(item[1][0], []).append(item)
    for members in groups.values():
        members.sort(key=newest_first)
        for slot, item in enumerate(members, 1):
            slotted.append((slot, item[1][1], *newest_first(item)[:4], item[0]))
    slotted.sort()
    return [entry[-1] for entry in slotted]


def first_then_newest(rows: Iterable[tuple[str, str, Any, Any]],
                      first: Sequence[str]) -> list[str]:
    """The pending hashes of ``rows`` for a backlog the operator orders: every hash held by
    a kind in ``first`` (the person's choice, e.g. ``mail,meeting``), newest first, then
    every other hash, newest first (undated last, highest authority, then hash)."""
    wanted = set(first)
    by_sha: dict[str, list[Any]] = {}
    for kind, sha, at, auth in rows:
        held = by_sha.setdefault(sha, [False, None, None])
        held[0] = held[0] or kind in wanted
        if at is not None and (held[1] is None or at > held[1]):
            held[1] = at
        if auth is not None and (held[2] is None or auth > held[2]):
            held[2] = auth
    return [sha for sha, _ in sorted(
        by_sha.items(), key=lambda item: (not item[1][0], item[1][1] is None,
                                          _neg_time(item[1][1]), -(item[1][2] or 0),
                                          item[0]))]


def _neg_time(at: Any) -> float:
    if at is None:
        return 0.0
    if isinstance(at, dt.datetime):
        if at.tzinfo is None:
            at = at.replace(tzinfo=dt.timezone.utc)
        return -at.timestamp()
    return -float(at)


def scan(dsn: str, model: str, *, slice_blocks: int = SLICE_BLOCKS, workers: int = WORKERS,
         attempts: int = ATTEMPTS, connect: Callable[[str], Any] | None = None,
         first: Sequence[str] = ()) -> Scan:
    """One sliced pass over ``search.chunks`` on the database at ``dsn`` (read-only).
    ``first``: kinds whose hashes go first, newest first (``first_then_newest``); none:
    the follower's ``recent`` order."""
    from operating.pg import chunk_vectors
    connect = connect or st.connect
    started = time.monotonic()
    head = connect(dsn)
    try:
        head.read_only = True
        # over the unaliased table, as the predicate names it (``search.chunks.kind``)
        predicate = chunk_vectors.pending_predicate(head)
        blocks = head.execute(
            "SELECT pg_relation_size('search.chunks') / current_setting('block_size')::int"
            ).fetchone()[0]
        as_of = head.execute(
            "SELECT CASE WHEN pg_is_in_recovery() THEN pg_last_xact_replay_timestamp() "
            "ELSE now() END").fetchone()[0]
        head.commit()
    finally:
        head.close()
    step = max(1, int(slice_blocks))
    starts = list(range(0, max(1, int(blocks)), step))
    # the last slice is open-ended: blocks the table grew by since the size was read
    bounds = [(lo, lo + step if i + 1 < len(starts) else None) for i, lo in enumerate(starts)]
    sql = _slice_sql(predicate)
    words_only = list(st.WORDS_ONLY_KINDS)
    errors: list[str] = []
    retried = 0

    def read(bound: tuple[int, int | None]) -> tuple[list[Any], int]:
        lo, hi = bound
        again = 0
        for attempt in range(max(1, attempts)):
            conn = None
            try:
                conn = connect(dsn)
                conn.read_only = True
                rows = conn.execute(sql, (model, lo, hi, hi, words_only)).fetchall()
                conn.commit()
                return rows, again
            except Exception as exc:  # noqa: BLE001 - retryable ones are read again, said
                if not _retryable(exc) or attempt + 1 >= max(1, attempts):
                    raise ScanFailed(
                        f"slice_{lo}:{type(exc).__name__}:{str(exc).splitlines()[0][:120]}"
                    ) from exc
                errors.append(f"slice_{lo}:{type(exc).__name__}")
                again += 1
                time.sleep(min(10.0, 1.0 * (attempt + 1)))
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001 - guard-ok: closing a dead session
                        pass
        raise ScanFailed(f"slice_{lo}:attempts_exhausted")   # not reached

    counts: dict[str, list[int]] = {}
    pending_rows: list[tuple[str, str, Any, Any]] = []
    with ThreadPoolExecutor(max(1, min(int(workers), len(bounds)))) as pool:
        for rows, again in pool.map(read, bounds):
            retried += again
            for kind, sha, at, auth, total, embedded in rows:
                if sha is None:
                    held = counts.setdefault(kind, [0, 0])
                    held[0] += int(total)
                    held[1] += int(embedded)
                else:
                    pending_rows.append((kind, sha, at, auth))
    ordered = first_then_newest(pending_rows, first) if first else recent_order(pending_rows)
    return Scan(pending=ordered, counts=counts, slices=len(bounds),
                retried=retried, seconds=time.monotonic() - started,
                as_of=None if as_of is None else str(as_of), errors=errors)


def counts_rows(counts: dict[str, Sequence[int]]) -> list[tuple[str, int, int]]:
    """``counts`` as the gate's (kind, chunks, embedded) rows, by kind."""
    return [(kind, int(v[0]), int(v[1])) for kind, v in sorted(counts.items())]
