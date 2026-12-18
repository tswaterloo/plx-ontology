"""The retrievers over ``search.chunks`` (CONTRACT.md schema), each one SQL query that
carries the reader's permission predicate in its WHERE clause, before any rank or limit:

    audience_key = ANY(allowed) AND markings <@ held

so a row the reader may not read never takes a slot of a retriever's list.

* ``exact``: chunks of a resolved object, or naming one of its ids (``linked_ids``).
* ``graph``: chunks of objects linked to a resolved object (the caller's neighbours) and
  of the candidates of an ambiguous entity.
* ``dense``: pgvector HNSW kNN with iterative index scans (pgvector 0.8,
  ``hnsw.iterative_scan = relaxed_order``) so the permission filter keeps recall; with
  ``PLX_SEARCH_BQ=1`` the binary-quantized index's candidates re-ranked by exact cosine.
* ``bm25``: Okapi BM25 (k1 1.2, b 0.75) with OR semantics (a document need not hold every
  word; a lexeme in more than a quarter of the rows is left out while rarer ones remain):
  every readable row of each rare lexeme is a candidate, common lexemes come from the
  column statistics, and candidates are ranked before any cut (``bm25``).
* ``fuzzy``: trigram word similarity of the question's plain words (letters only) to the
  chunk header (title, ids, what it is about): typo tolerance.

Hidden matches are counted by the ``operating.pg.permissions.hidden_counts``.
"""
from __future__ import annotations

import math
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, Sequence

from operating.search import codes

PERM = ("c.audience_key = ANY(%(allowed)s::text[]) "
        "AND c.markings <@ %(held)s::text[]")
KINDS = "AND (%(kinds)s::text[] IS NULL OR c.kind = ANY(%(kinds)s::text[]))"

# Words the OR query leaves out (English stopwords plus question filler): an OR query
# keeping "why" or "the" matches every row.
STOPWORDS = frozenset("""
a about above after again against all am an and any are aren as at be because been before
being below between both but by can cannot could did do does doing don down during each
few for from further had has have having he her here hers herself him himself his how i if
in into is isn it its itself just let me more most my myself no nor not of off on once only
or other ought our ours ourselves out over own same she should so some such than that the
their theirs them themselves then there these they this those through to too under until up
very was we were what when where which while who whom why with would you your yours
yourself yourselves whats hows whos thats theres tell show give find get got know please
anything something thing things any guy guys stuff hey hi ok okay""".split())

_WORD = re.compile(r"[^\W_][\w'.\-/]*", re.UNICODE)
BM25_K1, BM25_B = 1.2, 0.75
BM25_POOL = 200
FUZZY_THRESHOLD = 0.5
FUZZY_POOL = 3000
COMMON_SHARE = 0.25
COMMON_MIN_ROWS = 1000
MAX_TERMS = 24
# Chunks one source item (a document without its page, a message, a map) may hold in
# one retriever's list, and how much deeper than its list a retriever reads to fill it:
# a 60-stage map or a workbook's rows would otherwise take every slot, leaving the
# fusion a handful of documents (8 from 100 chunks, measured), most of which the item
# gate may then refuse.
PER_ITEM = 2
DEEP = 4
_ITEM_KEY = r"regexp_replace(i.source_handle, '[#&]page=[0-9]+$', '')"


def _per_item(inner: str, limit_param: str = "limit") -> str:
    """``inner`` (``chunk_id, s`` best first, at most ``DEEP`` x limit rows) kept to
    ``PER_ITEM`` chunks per source item, best ``limit`` rows."""
    return f"""SELECT chunk_id, s FROM (
                   SELECT q.chunk_id, q.s, row_number() OVER (
                       PARTITION BY {_ITEM_KEY} ORDER BY q.s DESC, q.chunk_id) AS n
                   FROM ({inner}) q JOIN search.chunks i ON i.chunk_id = q.chunk_id) x
               WHERE n <= {PER_ITEM}
               ORDER BY s DESC, chunk_id
               LIMIT %({limit_param})s"""


def words(texts: Iterable[str], *, limit: int = MAX_TERMS) -> list[str]:
    """The content words of ``texts`` (lowercased, stopwords and 1-letter words out),
    in first-seen order, at most ``limit``."""
    out: list[str] = []
    for text in texts:
        for raw in _WORD.findall(text or ""):
            word = raw.strip("'.-/").lower()
            if len(word) < 2 or word in STOPWORDS or word in out:
                continue
            out.append(word)
            if len(out) >= limit:
                return out
    return out


def _params(scope: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return dict(scope, **extra)


# --------------------------------------------------------------------------- retrievers

def exact(conn: Any, scope: dict[str, Any], ids: Sequence[str], tokens: Sequence[str],
          limit: int) -> list[tuple[str, float]]:
    """Chunks of the resolved ``ids`` and of the codes the question names (``tokens``:
    ``reader.Query.code_tokens``), each code in every spelling and kind normal form a
    chunk's ``linked_ids`` may hold (``codes.linked_forms``: ``PO-106001``, ``PO 106001``
    and ``106001`` all read ``petra_po:PO106001``). A bare number under five digits (a
    year, a quantity) is not read here (``codes.exact_tokens``)."""
    tokens = codes.exact_tokens(tokens)
    if not ids and not tokens:
        return []
    forms = list(dict.fromkeys([*tokens, *(t.upper() for t in tokens),
                                *codes.linked_forms(tokens)]))
    rows = conn.execute(
        f"""SELECT c.chunk_id,
                   CASE WHEN c.object_id = ANY(%(ids)s::text[]) THEN 1.0
                        WHEN c.linked_ids && %(ids)s::text[] THEN 0.9 ELSE 0.7 END AS s
            FROM search.chunks c
            WHERE (c.object_id = ANY(%(ids)s::text[]) OR c.linked_ids && %(ids)s::text[]
                   OR c.linked_ids && %(forms)s::text[])
              AND {PERM} {KINDS}
            ORDER BY s DESC, c.authority DESC, c.occurred_at DESC NULLS LAST, c.chunk_id
            LIMIT %(limit)s""",
        _params(scope, ids=list(ids), forms=forms, limit=limit)).fetchall()
    return [(r[0], float(r[1])) for r in rows]


def graph(conn: Any, scope: dict[str, Any], neighbours: Sequence[tuple[str, float]],
          limit: int) -> list[tuple[str, float]]:
    """``neighbours``: (object_id, weight 0..1) of objects linked to the question's
    objects; a chunk scores its best neighbour's weight."""
    if not neighbours:
        return []
    ids = [n for n, _ in neighbours]
    weights = [float(w) for _, w in neighbours]
    rows = conn.execute(
        f"""WITH n(id, w) AS (SELECT * FROM unnest(%(ids)s::text[], %(w)s::float8[]))
            SELECT c.chunk_id, max(n.w) AS s
            FROM search.chunks c JOIN n ON c.object_id = n.id OR n.id = ANY(c.linked_ids)
            WHERE (c.object_id = ANY(%(ids)s::text[]) OR c.linked_ids && %(ids)s::text[])
              AND {PERM} {KINDS}
            GROUP BY c.chunk_id, c.authority, c.occurred_at
            ORDER BY s DESC, c.authority DESC, c.occurred_at DESC NULLS LAST, c.chunk_id
            LIMIT %(limit)s""",
        _params(scope, ids=ids, w=weights, limit=limit)).fetchall()
    return [(r[0], float(r[1])) for r in rows]


def _vector(values: Sequence[float], dim: int | None = None) -> str:
    """A halfvec literal; zero-padded to the column's ``dim``."""
    values = [float(v) for v in values]
    if dim is not None and len(values) < dim:
        values += [0.0] * (dim - len(values))
    return "[" + ",".join(repr(v) for v in values) + "]"


def column_dim(conn: Any) -> int | None:
    """The active chunk vector width, or None if unreadable."""
    from operating.pg import chunk_vectors
    try:
        return chunk_vectors.column_dim(conn)
    except Exception:  # noqa: BLE001 - unpadded; a mismatch fails the dense list only
        return None


# Index tuples one filtered HNSW walk may visit (pgvector ``hnsw.max_scan_tuples``): past
# it the walk returns what passed the reader's filter so far. Measured on the owner
# eval reader's scope (621k readable rows of 5.2M, 30 gold-card questions): 20,000 keeps
# 0.97 of the top 30 that 40,000 finds, at a fraction of the random reads when cold.
MAX_SCAN_TUPLES = 20000


def _kinds_shape(conn: Any, scope: dict[str, Any]) -> Any:
    """``PLX_SEARCH_KINDS``: "exact" for a reader whose units hold at most
    ``NARROW_ROWS`` chunks; else (kinds walked, kinds scanned exactly) when at least one
    kind has a valid index and the rest are small; else None (the whole-table index, as
    without the flag)."""
    from operating.pg import dense as pgd
    if pgd.narrow(conn, scope["allowed"]):
        return "exact"
    return pgd.kind_plan(conn, scope["kinds"])


def dense(conn: Any, scope: dict[str, Any], vectors: Sequence[Sequence[float]], model: str,
          limit: int, *, ef_search: int = 100, timeout_ms: int | None = None,
          lend: Callable[[], Any] | None = None) -> list[tuple[str, float]]:
    """kNN per query vector (the question and each rewrite), best cosine similarity per
    chunk. Only chunks embedded by ``model`` (the query's model) are compared.
    ``timeout_ms``: this list's own statement timeout (the connection's otherwise).
    ``lend``: a context manager factory lending another connection to the same database
    (``core._Borrowed``); given, the narrow table's kind partitions are walked at once, each
    on a connection of its own (``_narrow_walks``), instead of one after another in one
    statement."""
    if not vectors:
        return []
    from operating import sealed_search
    if sealed_search.enabled():   # switch OFF in production (docs/sealed-search.md)
        try:
            return sealed_search.service().dense(scope, vectors, model, limit)
        except sealed_search.SealedSearchUnavailable as exc:
            if not sealed_search.sql_fallback():
                raise
            sealed_search.note_fallback("dense", exc)
    from operating.pg import chunk_vectors
    from operating.pg import dense as pgd
    dim = column_dim(conn)
    deep = limit * DEEP
    if chunk_vectors.narrow(conn):
        # the narrow table: one HNSW per kind partition, walked together (the bit index
        # and the per-kind partials are search.chunks' own)
        if lend is not None:
            return _narrow_walks(conn, lend, scope, vectors, model, limit, dim, deep,
                                 ef_search, timeout_ms=timeout_ms)
        return _dense_run(conn, scope, vectors, model, limit, dim, deep,
                          dim is not None and pgd.bq_enabled(), "vectors", ef_search,
                          timeout_ms=timeout_ms)
    if dim is not None and _bits_reader(conn, scope):
        # a reader of only part of the audience units (operating.pg.reader_bits): their
        # own rows in Hamming order, the best re-checked with the full vector; bounded
        # per statement, past it the search runs on the whole-table index as before.
        try:
            return _dense_run(conn, scope, vectors, model, limit, dim, deep, False, "bits",
                              ef_search, timeout_ms=_bits_timeout(timeout_ms))
        except _query_canceled():
            pass
    bq = dim is not None and pgd.bq_enabled()
    shape = _kinds_shape(conn, scope) if pgd.kinds_enabled() else None
    if shape == "exact":
        # The narrow exact scan is bounded per statement (NARROW_TIMEOUT_MS); past it the
        # search runs again on the whole-table index, as without the flag.
        try:
            return _dense_run(conn, scope, vectors, model, limit, dim, deep, bq, shape,
                              ef_search, timeout_ms=pgd.NARROW_TIMEOUT_MS)
        except _query_canceled():
            shape = None
    return _dense_run(conn, scope, vectors, model, limit, dim, deep, bq, shape, ef_search,
                      timeout_ms=timeout_ms)


def _bits_reader(conn: Any, scope: dict[str, Any]) -> bool:
    """The 1-bit table is on and current, and this reader may read only part of the
    audience units (an older schema: False, the whole-table index)."""
    from operating.pg import reader_bits
    return reader_bits.ready(conn) and reader_bits.restricted(conn, scope["allowed"])


def _bits_timeout(timeout_ms: int | None) -> int:
    from operating.pg import reader_bits
    return reader_bits.TIMEOUT_MS if timeout_ms is None else min(int(timeout_ms),
                                                                 reader_bits.TIMEOUT_MS)


def _query_canceled() -> type[BaseException]:
    import psycopg
    return psycopg.errors.QueryCanceled


def _dense_run(conn: Any, scope: dict[str, Any], vectors: Sequence[Sequence[float]],
               model: str, limit: int, dim: int | None, deep: int, bq: bool, shape: Any,
               ef_search: int, *, timeout_ms: int | None = None) -> list[tuple[str, float]]:
    """One shape of ``dense``'s query, run per vector in one transaction (a cancelled
    statement rolls it back, settings included)."""
    from operating.pg import dense as pgd
    from operating.pg.dense import BQ_EF_CAP, bq_candidates, bq_order
    rest: list[str] = []
    if shape == "bits":
        # operating.pg.reader_bits: the reader's rows of the 1-bit table (the permission
        # predicate in the scan), the best RECHECK by Hamming distance read again from
        # search.chunks under the same predicate (a stale bits row never shows a row the
        # reader may not read) and ranked by the full vector's cosine
        from operating.pg import reader_bits
        cand = reader_bits.RECHECK
        inner = f"""SELECT x.chunk_id, x.s FROM (
                    SELECT c.chunk_id, 1 - (c.embedding <=> %(v)s::halfvec) AS s
                    FROM (SELECT c.chunk_id FROM search.reader_bits c
                          WHERE c.embed_model = %(model)s AND {PERM} {KINDS}
                          ORDER BY c.bits <~> binary_quantize(%(v)s::halfvec)::bit({int(dim or 0)})
                          LIMIT %(cand)s) b
                    JOIN search.chunks c ON c.chunk_id = b.chunk_id
                    WHERE c.embed_model = %(model)s AND {PERM} {KINDS}) x
                    ORDER BY x.s DESC, x.chunk_id LIMIT %(deep)s"""
        ef = min(max(int(ef_search), deep), 1000)
    elif shape == "vectors":
        # 'narrow' mode (operating.pg.chunk_vectors): the vectors' partitioned HNSW in
        # distance order, each joined to the chunks holding its text, the reader's
        # permission predicate on the chunk row (a vector alone names no chunk); the walk
        # goes on (iterative scan) until ``deep`` visible chunks or max_scan_tuples
        cand = pgd.narrow_bq_candidates(deep) if bq else 0
        inner = _narrow_inner(bq_dim=dim if bq else None)
        ef = _narrow_ef(ef_search, deep, cand)
    elif shape == "exact":
        # PLX_SEARCH_KINDS, a narrow reader: the exact nearest of the visible rows ("+ 0"
        # keeps the planner off the HNSW indexes; the audience btree finds the rows).
        cand = 0
        inner = f"""SELECT c.chunk_id, 1 - (c.embedding <=> %(v)s::halfvec) AS s
                    FROM search.chunks c
                    WHERE c.embed_model = %(model)s AND {PERM} {KINDS}
                    ORDER BY (c.embedding <=> %(v)s::halfvec) + 0, c.chunk_id
                    LIMIT %(deep)s"""
        ef = min(max(int(ef_search), deep), 1000)
    elif shape is not None:
        # PLX_SEARCH_KINDS: one walk per kind index (the literal predicate picks the
        # partial index), an exact scan of the kinds without one, the best of the union.
        walk, rest = shape
        parts = [f"""(SELECT c.chunk_id, c.embedding <=> %(v)s::halfvec AS d
                     FROM search.chunks c
                     WHERE c.kind = '{kind}' AND c.embed_model = %(model)s AND {PERM} {KINDS}
                     ORDER BY c.embedding <=> %(v)s::halfvec LIMIT %(deep)s)"""
                 for kind in walk]
        if rest:
            parts.append(f"""(SELECT c.chunk_id, (c.embedding <=> %(v)s::halfvec) + 0 AS d
                     FROM search.chunks c
                     WHERE c.kind = ANY(%(rest)s::text[]) AND c.embed_model = %(model)s
                       AND {PERM} {KINDS}
                     ORDER BY 2, c.chunk_id LIMIT %(deep)s)""")
        cand = 0
        inner = f"""SELECT u.chunk_id, 1 - u.d AS s FROM ({" UNION ALL ".join(parts)}) u
                    ORDER BY u.d, u.chunk_id LIMIT %(deep)s"""
        ef = min(max(int(ef_search), deep, pgd.KIND_EF_SEARCH), 1000)
    elif bq:
        # PLX_SEARCH_BQ: the bit index's Hamming order yields the candidates (permission
        # filter in the scan), the exact halfvec cosine re-ranks them.
        cand = bq_candidates(deep)
        inner = f"""SELECT b.chunk_id, b.s FROM (
                    SELECT c.chunk_id, 1 - (c.embedding <=> %(v)s::halfvec) AS s
                    FROM search.chunks c
                    WHERE c.embed_model = %(model)s AND {PERM} {KINDS}
                    ORDER BY {bq_order("c.embedding", "%(v)s", dim)}
                    LIMIT %(cand)s) b
                    ORDER BY b.s DESC, b.chunk_id LIMIT %(deep)s"""
        ef = min(max(int(ef_search), cand), BQ_EF_CAP)
    else:
        cand = 0
        inner = f"""SELECT c.chunk_id, 1 - (c.embedding <=> %(v)s::halfvec) AS s
                    FROM search.chunks c
                    WHERE c.embed_model = %(model)s AND {PERM} {KINDS}
                    ORDER BY c.embedding <=> %(v)s::halfvec
                    LIMIT %(deep)s"""
        ef = min(max(int(ef_search), deep), 1000)
    best: dict[str, float] = {}
    with conn.transaction():
        if timeout_ms is not None:
            # SET LOCAL inside a caller's transaction: this block is a savepoint whose
            # release would keep it, so the old value is put back after the list.
            before = conn.execute("SELECT current_setting('statement_timeout')").fetchone()[0]
            conn.execute(f"SET LOCAL statement_timeout = {max(int(timeout_ms), 1)}")
        # the narrow table's partitions merge their walks, which must come sorted
        conn.execute("SET LOCAL hnsw.iterative_scan = "
                     + ("strict_order" if shape == "vectors" else "relaxed_order"))
        conn.execute(f"SET LOCAL hnsw.ef_search = {ef}")
        conn.execute(f"SET LOCAL hnsw.max_scan_tuples = {MAX_SCAN_TUPLES}")
        if shape == "bits":
            from operating.pg import reader_bits
            conn.execute("SET LOCAL max_parallel_workers_per_gather = "
                         f"{int(reader_bits.WORKERS)}")
        for vector in vectors:
            rows = conn.execute(
                _per_item(inner),
                _params(scope, v=_vector(vector, dim), model=model, limit=limit,
                        deep=deep, cand=cand, rest=rest)).fetchall()
            for chunk_id, sim in rows:
                if sim is not None and float(sim) > best.get(chunk_id, -2.0):
                    best[chunk_id] = float(sim)
        if timeout_ms is not None:
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (before,))
    return sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]


def _narrow_inner(part: str = "", bq_dim: int | None = None) -> str:
    """The narrow table's nearest visible chunks (``chunk_id, s``, at most ``deep``, nearest
    first): the vectors' HNSW in distance order, each joined to the chunks holding its text,
    the reader's permission predicate on the chunk row (a vector alone names no chunk); the
    walk goes on (iterative scan) until ``deep`` visible chunks or max_scan_tuples. ``part``:
    a condition on ``v.kind`` naming the kind partitions walked (all of them when empty).

    ``bq_dim`` (``PLX_SEARCH_BQ``, ``operating.pg.dense``): the walk is the bit index's
    (Hamming order of the sign bits, ``%(cand)s`` visible candidates) and the stored halfvec's
    exact cosine orders them; the same predicate, the same rows (``narrow_bq_candidates``
    holds the measure: equal recall of the whole list, better at its top, 6-15x faster; the
    bit index 16% of the halfvec one's size)."""
    if bq_dim is not None:
        from operating.pg.dense import bq_order
        return f"""SELECT h.chunk_id, 1 - (h.embedding <=> %(v)s::halfvec) AS s
                FROM (SELECT c.chunk_id, v.embedding
                      FROM search.chunk_vectors v
                      JOIN search.chunks c ON c.kind = v.kind AND c.content_sha = v.content_sha
                      WHERE v.embed_model = %(model)s AND {PERM} {KINDS}
                        AND (%(kinds)s::text[] IS NULL OR v.kind = ANY(%(kinds)s::text[]))
                        {part}
                      ORDER BY {bq_order("v.embedding", "%(v)s", int(bq_dim))}
                      LIMIT %(cand)s) h
                ORDER BY h.embedding <=> %(v)s::halfvec, h.chunk_id
                LIMIT %(deep)s"""
    return f"""SELECT c.chunk_id, 1 - (v.embedding <=> %(v)s::halfvec) AS s
                FROM search.chunk_vectors v
                JOIN search.chunks c ON c.kind = v.kind AND c.content_sha = v.content_sha
                WHERE v.embed_model = %(model)s AND {PERM} {KINDS}
                  AND (%(kinds)s::text[] IS NULL OR v.kind = ANY(%(kinds)s::text[])) {part}
                ORDER BY v.embedding <=> %(v)s::halfvec
                LIMIT %(deep)s"""


# The index that finds a reader's rows of one kind (migration 0151): with it a kind partition
# whose rows the reader may not read is not walked, and one where they may read few is
# scanned exactly. 12-16 live: every staff search's dense list ran past its 8 s limit
# (QueryCanceled, 95 of 95 staff searches in 24 h) because the HNSW walk of a partition
# they hold no row of (mail, meetings: 0 rows for a staff reader with no captured mailbox)
# read max_scan_tuples candidates, each joined to its chunk, to find none: 12.5 s for
# mail, 6.6 s for meetings, and teams 7.2 s for 14 of their 2,016 rows.
KIND_AUDIENCE_INDEX = "chunks_kind_audience"


def _kind_reads(conn: Any, scope: dict[str, Any], kinds: Sequence[str], *,
                slices: Any = frozenset(), want: int = 0,
                lend: Callable[[], Any] | None = None,
                slots: "WalkSlots | None" = None,
                rows: dict[str, int] | None = None) -> dict[str, str]:
    """Per kind partition: "none" (no row of it is in the reader's audience units: none they
    may read), "slice" (a kind of ``slices``, ``chunk_bits.ready_kinds``, where the reader's
    rows are few against the kind: ranked over those rows only, ``_slice_part``; at most
    ``_slice_rows`` of them), "exact" (no slice; at most ``dense.NARROW_ROWS`` such rows: every
    one compared under the full permission predicate, ``_kind_exact``) or "walk" (the HNSW
    walk). Counted through ``KIND_AUDIENCE_INDEX`` (index only, stopped past the bound; the
    markings are left to the read, so the count is never below what the reader may read);
    without that index every partition is walked, as before. ``want``: the candidates one
    walk must find visible. ``lend``: each kind counted on a lent connection, all at once
    (holding one of the host-wide ``slots``), else one after another on ``conn``. ``rows``:
    given, each kind's count is put in it (at most the kind's bound plus one)."""
    from operating.pg import dense as pgd
    if not kinds or not _has_kind_audience_index(conn):
        return {}
    sizes = {}
    if slices:
        from operating.pg import chunk_bits
        sizes = chunk_bits.kind_sizes(conn)

    def bound(kind: str) -> int:
        if kind in slices:
            return max(pgd.NARROW_ROWS, _slice_rows(sizes.get(kind, 0.0), want))
        return pgd.NARROW_ROWS

    def count(c: Any, kind: str) -> str:
        most = bound(kind)
        n = int(c.execute(
            "SELECT count(*) FROM (SELECT 1 FROM search.chunks c WHERE c.kind = %(k)s "
            "AND c.audience_key = ANY(%(allowed)s::text[]) LIMIT %(n)s) x",
            {"k": kind, "allowed": list(scope["allowed"]), "n": most + 1}).fetchone()[0])
        if rows is not None:
            rows[kind] = n
        if n == 0:
            return "none"
        if n <= most:
            return "slice" if kind in slices else "exact"
        return "walk"

    if lend is None:
        return {kind: count(conn, kind) for kind in kinds}
    slots = WALK_SLOTS if slots is None else slots

    def lent(kind: str) -> str:
        with slots.hold(conn), lend() as c:
            return count(c, kind)
    pool = _walk_pool()
    futures = {kind: pool.submit(lent, kind) for kind in kinds}
    return {kind: future.result() for kind, future in futures.items()}


def _slice_rows(size: float, want: int) -> int:
    """The most rows of a kind a reader may hold for their slice to be read rather than the
    kind's walk (``size``: the kind's vectors; ``want``: the candidates the walk must find
    visible). The walk of a reader holding ``n`` of ``size`` visits about ``want * size / n``
    vectors (each a random read of its row, then the permission check); the slice reads
    ``n`` rows in index order: the slice is cheaper while ``n * n <= want * size *
    dense.SLICE_COST_RATIO``."""
    from operating.pg import dense as pgd
    if size <= 0 or want <= 0:
        return 0
    return int(math.sqrt(float(want) * float(size) * pgd.SLICE_COST_RATIO))


# A reader's slice of a kind is read in parts, each its own range of text hashes on a
# connection of its own, all at once; then the best candidates are checked again in groups,
# also at once (``_narrow_walks``). 12-18 live, EXPLAIN (ANALYZE, BUFFERS), box load ~47: one
# statement over a staff reader's 1,150,672 sharepoint rows took 7.2 s (the index read 5.3 s,
# ~220,000 rows a second, then 1,000 candidates checked one after another on the chunk and
# vector rows, 1.9 s: ~4.6 random reads each, the vector stored out of line), against the
# dense list's 8 s limit, beside three more kinds of ~1M rows read the same way. A part holds
# about ``SLICE_PART_ROWS`` of the reader's rows and a group ``RERANK_PART`` candidates, each
# about a second's read at those rates.
SLICE_PART_ROWS = 200_000
RERANK_PART = 250
# hex digits of the text hash prefixes that bound the parts
_HASH_DIGITS = 4


def _slice_bounds(rows: int) -> list[tuple[str | None, str | None]]:
    """The ranges of text hashes a slice of ``rows`` rows is read in, one per
    ``SLICE_PART_ROWS`` (low inclusive, high exclusive): the first open below and the last
    open above, so every hash is in exactly one whatever its form (hex hashes: even parts)."""
    parts = max(1, min(16 ** _HASH_DIGITS, math.ceil(max(int(rows), 0) / SLICE_PART_ROWS)))
    cuts = [format(i * 16 ** _HASH_DIGITS // parts, f"0{_HASH_DIGITS}x")
            for i in range(1, parts)]
    lows: list[str | None] = [None, *cuts]
    highs: list[str | None] = [*cuts, None]
    return list(zip(lows, highs))


def _slice_part(kind: str, dim: int, low: bool, high: bool) -> str:
    """One part of the reader's rows of one kind (``search.chunk_bits``, migration 0157: their
    audience units' rows, read from the index alone; ``low``/``high``: the part's text hash
    range is bounded below by ``%(lo)s``/above by ``%(hi)s``): its ``%(cand)s`` rows nearest
    in Hamming distance of the sign bits, ``content_sha, d`` in (d, content_sha) order.
    ``kind`` is one of the catalog's partitions (checked against ``chunk_vectors.KIND`` by the
    caller)."""
    bounds = (" AND b.content_sha >= %(lo)s" if low else "") + (
        " AND b.content_sha < %(hi)s" if high else "")
    near = f"b.bits <~> binary_quantize(%(v)s::halfvec)::bit({int(dim)})"
    return f"""SELECT b.content_sha, {near} AS d
                FROM search.chunk_bits b
                WHERE b.kind = '{kind}' AND b.audience_key = ANY(%(allowed)s::text[])
                  AND b.embed_model = %(model)s{bounds}
                ORDER BY {near}, b.content_sha
                LIMIT %(cand)s"""


def _slice_best(parts: Sequence[Sequence[tuple[str, Any]]], cand: int) -> list[str]:
    """The text hashes of the ``cand`` rows nearest in Hamming distance over every part (each
    part's own nearest ``cand``: the nearest of all are among them), each hash once: the
    candidates one statement over the whole slice takes."""
    merged = sorted((float(d), str(sha)) for rows in parts for sha, d in rows)[:cand]
    return list(dict.fromkeys(sha for _, sha in merged))


def _slice_rerank(kind: str) -> str:
    """The chunk rows holding the text hashes ``%(shas)s`` of one kind under the full
    permission predicate, ordered by the stored vector's exact cosine: the same ``chunk_id, s``
    nearest first as ``_narrow_inner``, at most ``%(deep)s``. ``kind`` is one of the
    catalog's partitions (checked against ``chunk_vectors.KIND`` by the caller)."""
    return f"""SELECT c.chunk_id, 1 - (v.embedding <=> %(v)s::halfvec) AS s
                FROM unnest(%(shas)s::text[]) AS b(content_sha)
                JOIN search.chunks c ON c.content_sha = b.content_sha AND c.kind = '{kind}'
                JOIN search.chunk_vectors v ON v.kind = '{kind}'
                     AND v.content_sha = b.content_sha AND v.embed_model = %(model)s
                WHERE {PERM} {KINDS}
                ORDER BY v.embedding <=> %(v)s::halfvec, c.chunk_id
                LIMIT %(deep)s"""


def _has_kind_audience_index(conn: Any) -> bool:
    """``KIND_AUDIENCE_INDEX`` is built and valid (cached a few minutes per database)."""
    key = (_db(conn), "kind_audience_index")
    now = time.monotonic()
    with _INDEX_LOCK:
        hit = _INDEX_SEEN.get(key)
        if hit is not None and now - hit[0] < 300:
            return hit[1]
    row = conn.execute(
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'search' "
        "AND c.relname = %s", (KIND_AUDIENCE_INDEX,)).fetchone()
    ok = bool(row and row[0])
    with _INDEX_LOCK:
        _INDEX_SEEN[key] = (now, ok)
    return ok


_INDEX_SEEN: dict[tuple, tuple[float, bool]] = {}
_INDEX_LOCK = threading.Lock()


def _kind_exact(kind: str) -> str:
    """The reader's rows of one kind, every one compared with the question (the same
    ``chunk_id, s`` nearest first as ``_narrow_inner``: the exact nearest instead of the
    walk's approximation); "+ 0" keeps the planner off the HNSW index, the reader's rows are
    found through ``KIND_AUDIENCE_INDEX``. ``kind`` is one of the catalog's partitions
    (checked against ``chunk_vectors.KIND`` by the caller)."""
    return f"""SELECT c.chunk_id, 1 - (v.embedding <=> %(v)s::halfvec) AS s
                FROM search.chunks c
                JOIN search.chunk_vectors v ON v.kind = c.kind AND v.content_sha = c.content_sha
                WHERE c.kind = '{kind}' AND v.kind = '{kind}' AND v.embed_model = %(model)s
                  AND {PERM} {KINDS}
                ORDER BY (v.embedding <=> %(v)s::halfvec) + 0, c.chunk_id
                LIMIT %(deep)s"""


def _narrow_ef(ef_search: int, deep: int, cand: int = 0) -> int:
    from operating.pg import dense as pgd
    return min(max(int(ef_search), deep, cand, pgd.NARROW_EF_SEARCH), 1000)


# Threads that run kind-partition walks in one process (each walk first takes a host-wide
# slot, ``WalkSlots``, which is what bounds the connections; these threads only wait).
NARROW_WALKS = 32
_WALKS = None
_WALKS_LOCK = threading.Lock()


def _walk_pool() -> Any:
    global _WALKS
    import concurrent.futures as cf
    with _WALKS_LOCK:
        if _WALKS is None:
            _WALKS = cf.ThreadPoolExecutor(max_workers=NARROW_WALKS,
                                           thread_name_prefix="plx-dense-walk")
        return _WALKS


# The share of the server's ``max_connections`` the partition walks of every process on this
# host may hold at once (200 on the box: 40). Each Ask session runs its tools in a process of
# its own (``operating.host mcp``), so a per-process bound would multiply by the sessions; the
# slots are files under one directory locked with ``flock`` (``WalkSlots``): host-wide, freed by
# the kernel when a holder dies. A walk past them waits for a slot (said in the log and the
# call's ``dense.slot_wait`` phase), never refused and never left out.
WALK_SHARE = 0.2
SLOTS_ENV = "PLX_PG_WALK_SLOTS_DIR"
SLOT_WAIT_SAID_SECONDS = 1.0


class WalkSlots:
    """``with WALK_SLOTS.hold(conn):`` one host-wide slot for a partition walk's connection.
    ``count``: ``max(1, int(max_connections * WALK_SHARE))`` of the server ``conn`` reads (read
    once per process), unless given."""

    def __init__(self, directory: str | None = None, count: int | None = None) -> None:
        self.directory, self.count = directory, count
        self._lock = threading.Lock()

    def _dir(self) -> str:
        import os
        import tempfile
        path = self.directory or os.environ.get(SLOTS_ENV) or os.path.join(
            "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir(),
            f"plx-pg-walk-slots-{os.getuid()}")
        os.makedirs(path, mode=0o700, exist_ok=True)
        return path

    def _count(self, conn: Any) -> int:
        with self._lock:
            if self.count is None:
                most = int(conn.execute("SHOW max_connections").fetchone()[0])
                self.count = max(1, int(most * WALK_SHARE))
            return self.count

    @contextmanager
    def hold(self, conn: Any) -> Iterator[None]:
        import fcntl
        import logging
        import os
        import random
        from operating.call_phases import phase
        count, path = self._count(conn), self._dir()
        started, said, fd = time.monotonic(), False, None
        with phase("dense.slot_wait"):
            while fd is None:
                for i in random.sample(range(count), count):
                    f = os.open(os.path.join(path, f"slot-{i}"), os.O_RDWR | os.O_CREAT, 0o600)
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        os.close(f)
                        continue
                    fd = f
                    break
                if fd is None:
                    if not said and time.monotonic() - started >= SLOT_WAIT_SAID_SECONDS:
                        said = True
                        logging.getLogger("operating.search").warning(
                            "dense walk waits for a connection slot: all %d host-wide slots "
                            "held (%s)", count, path)
                    time.sleep(0.02)
        waited = time.monotonic() - started
        if said:
            logging.getLogger("operating.search").warning(
                "dense walk had a connection slot after %.1f s", waited)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


WALK_SLOTS = WalkSlots()


def _narrow_walks(conn: Any, lend: Callable[[], Any], scope: dict[str, Any],
                  vectors: Sequence[Sequence[float]], model: str, limit: int,
                  dim: int | None, deep: int, ef_search: int, *,
                  timeout_ms: int | None = None,
                  slots: "WalkSlots | None" = None) -> list[tuple[str, float]]:
    """``_dense_run``'s "vectors" shape with each kind partition walked on its own lent
    connection, all at once (12-09: the one statement walked the 13 partitions' HNSW one
    after another, ~1 s of cold random reads each, and ran past the list's 8 s statement
    limit in 159 of 159 searches in 24 h, so every meaning ranking ran without it).

    The same rows: each partition's walk is the same walk the merged statement makes of it
    (strict order, the same ef_search and max_scan_tuples, the same predicate), read to its
    own ``deep`` nearest visible chunks; the merged statement's ``deep`` nearest are the
    ``deep`` nearest of those, which is what is kept per vector here; then the same
    ``_per_item`` cut on the main connection. A partition walk that fails (its statement
    limit included) fails the list, as the one statement did: never a list without it.
    Partitions are read from the catalog (``chunk_vectors.attached``), plus the default
    partition's rows (any kind none of them holds). Each walk holds one of the host-wide
    ``slots`` (``WalkSlots``) while its connection is open: past them it waits, never fails.

    A kind where the reader's rows are few against its size is read as their slice instead
    (``_kind_reads``, ``_slice_part``): the walk filters the reader's rows out of the whole
    kind after reading each candidate's vector row, ~``want / share`` random reads (12-17
    live, a staff reader: 23,574 attachment candidates read for 1,000 visible, 21.5 s), where
    the slice reads only the reader's rows, from one index: in parts of text hash ranges at
    once (``_slice_bounds``), the parts' nearest merged (``_slice_best``: the candidates one
    statement over the slice takes), those checked again in groups at once
    (``_slice_rerank``), within the list's limit together."""
    from operating.pg import chunk_vectors
    slots = WALK_SLOTS if slots is None else slots
    slots._count(conn)   # read here, on this thread's own connection
    parts = chunk_vectors.attached(conn)
    wanted = scope.get("kinds")
    kinds = sorted(k for k in parts if wanted is None or k in wanted)
    if not all(chunk_vectors.KIND.match(k) for k in parts):
        raise ValueError("kind_invalid")
    # each kind a literal, so the planner keeps one partition even in a generic plan (a
    # parameter list is pruned only in a custom one: 3.7 s of sequential reads measured)
    # how each kind partition is read for this reader (``_kind_reads``): not at all when
    # they may read none of its rows, their own rows (the slice, or an exact scan without
    # one) when those are few against the kind, else the HNSW walk
    from operating.pg import chunk_bits
    from operating.pg import dense as pgd
    bq_dim = dim if dim is not None and pgd.bq_enabled() else None
    cand = pgd.narrow_bq_candidates(deep) if bq_dim is not None else 0
    ef = _narrow_ef(ef_search, deep, cand)
    # a kind whose unit rows are filled (``chunk_bits``) may be read as the reader's slice
    slices = chunk_bits.ready_kinds(conn) if dim is not None else frozenset()
    counts: dict[str, int] = {}
    how = _kind_reads(conn, scope, kinds, slices=slices, want=cand or deep, lend=lend,
                      slots=slots, rows=counts)
    walks = [(f"AND v.kind = '{k}'", how.get(k, "walk"), k) for k in kinds
             if how.get(k, "walk") != "none"]
    # the default partition: every kind no partition is attached for
    walks.append(("AND v.kind <> ALL(ARRAY[" + ",".join(f"'{k}'" for k in sorted(parts))
                  + "]::text[])" if parts else "", "walk", None))
    slice_cand = pgd.narrow_bq_candidates(deep)
    sliced = [k for _c, mode, k in walks if mode == "slice" and k is not None and dim is not None]

    def run(sql: str, params: dict[str, Any], *, walking: bool,
            limit_ms: float | None) -> tuple[list[Any], float]:
        """``sql`` on a lent connection (holding a slot) under the list's settings: its rows
        and the seconds the statement took (the slot's wait not counted, as for the limit)."""
        with slots.hold(conn), lend() as c:
            with c.transaction():
                # the merged statement's settings, sent in one round trip
                c.execute("; ".join(filter(None, (
                    f"SET LOCAL statement_timeout = {max(int(limit_ms), 1)}"
                    if limit_ms is not None else "",
                    "SET LOCAL hnsw.iterative_scan = strict_order",
                    f"SET LOCAL hnsw.ef_search = {ef}",
                    f"SET LOCAL hnsw.max_scan_tuples = {MAX_SCAN_TUPLES}",
                    # a walk is the vector index's distance order: the reader's rows read
                    # whole and sorted is the exact read's (``_kind_exact``, for few rows),
                    # never a walk's. With the kind and audience index (0151) the planner
                    # took a restricted reader's audience list for a few rows and read every
                    # visible row of the kind by it, then sorted them (12-17 live, a staff
                    # reader's portal_text: 197,193 rows, 15.5 s, against 0.4 s walked)
                    "SET LOCAL enable_sort = off" if walking else ""))))
                began = time.monotonic()
                rows = c.execute(sql, params).fetchall()
                return rows, time.monotonic() - began

    def walk(part: tuple[str, str, str | None], vector: str) -> list[tuple[str, float]]:
        cond, mode, kind = part
        if mode == "exact" and kind is not None:
            sql = _kind_exact(kind)
        else:
            sql = _narrow_inner(cond, bq_dim)
        rows, _ = run(sql, _params(scope, v=vector, model=model, deep=deep, cand=cand),
                      walking=mode == "walk", limit_ms=timeout_ms)
        return [(str(cid), float(s)) for cid, s in rows if s is not None]

    def slice_part(kind: str, vector: str, low: str | None, high: str | None
                   ) -> tuple[list[Any], float]:
        return run(_slice_part(kind, dim, low is not None, high is not None),
                   _params(scope, v=vector, model=model, cand=slice_cand, lo=low, hi=high),
                   walking=False, limit_ms=timeout_ms)

    def slice_rerank(kind: str, vector: str, shas: list[str], spent: float
                     ) -> list[tuple[str, float]]:
        # the slice's statements together stay within the list's limit: its parts (read at
        # once) took ``spent`` of it
        rows, _ = run(_slice_rerank(kind),
                      _params(scope, v=vector, model=model, deep=deep, shas=shas),
                      walking=False,
                      limit_ms=None if timeout_ms is None else timeout_ms - spent * 1000)
        return [(str(cid), float(s)) for cid, s in rows if s is not None]

    pool = _walk_pool()
    literal = [_vector(v, dim) for v in vectors]
    futures = [[pool.submit(walk, part, vec) for part in walks
                if not (part[1] == "slice" and part[2] in sliced)] for vec in literal]
    # each slice: its parts at once (``_slice_bounds``), then its best candidates checked
    # again in groups of ``RERANK_PART``, at once; the parts' futures are waited for here,
    # never in a pool thread (a pool thread waiting on the pool can wait on itself)
    firsts = [(i, kind, [pool.submit(slice_part, kind, vec, low, high)
                         for low, high in _slice_bounds(counts.get(kind, 0))])
              for i, vec in enumerate(literal) for kind in sliced]
    error: BaseException | None = None
    for i, kind, pending in firsts:
        read: list[tuple[list[Any], float]] = []
        for future in pending:
            try:
                read.append(future.result())
            except BaseException as exc:  # noqa: BLE001 - the first failure fails the list
                error = error or exc
        if error is not None:
            continue
        shas = _slice_best([rows for rows, _ in read], slice_cand)
        spent = max((seconds for _, seconds in read), default=0.0)
        futures[i] += [pool.submit(slice_rerank, kind, literal[i],
                                   shas[j:j + RERANK_PART], spent)
                       for j in range(0, len(shas), RERANK_PART)]
    best: dict[str, float] = {}
    for per_vector in futures:
        found: list[tuple[str, float]] = []
        for future in per_vector:
            try:
                found += future.result()
            except BaseException as exc:  # noqa: BLE001 - the first failure fails the list
                error = error or exc
        if error is not None:
            continue
        found.sort(key=lambda kv: (-kv[1], kv[0]))
        found = found[:deep]
        if not found:
            continue
        rows = conn.execute(
            _per_item("SELECT u.chunk_id, u.s FROM unnest(%(ids)s::text[], "
                      "%(ss)s::float8[]) AS u(chunk_id, s)"),
            {"ids": [cid for cid, _ in found], "ss": [s for _, s in found],
             "limit": limit}).fetchall()
        for chunk_id, sim in rows:
            if sim is not None and float(sim) > best.get(chunk_id, -2.0):
                best[chunk_id] = float(sim)
    if error is not None:
        raise error
    return sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]


def _db(conn: Any) -> str:
    """Which database a connection reads (cache keys never cross databases)."""
    info = getattr(conn, "info", None)
    return f"{getattr(info, 'host', '')}:{getattr(info, 'port', '')}/{getattr(info, 'dbname', '')}"


STATS_SAMPLE_PERCENT = 0.1   # of search.chunks' blocks read for a scope's (N, avgdl)


class _Stats:
    """(row count, mean document length) of a reader's readable rows, kept 5 minutes
    per scope: the BM25 corpus is what the reader may read, so a hidden row's words
    never shift a visible row's score."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[tuple, tuple[float, int, float]] = {}

    def get(self, conn: Any, scope: dict[str, Any]) -> tuple[int, float]:
        key = (_db(conn), tuple(scope["allowed"]), tuple(scope["held"]),
               tuple(scope["kinds"] or ()))
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and now - hit[0] < 300:
                return hit[1], hit[2]
        # A block sample (scaled): a full count reads every row of a large table. Small
        # (STATS_SAMPLE_PERCENT): ``length(tsv)`` reads each sampled row's TOASTed tsv, and
        # 2 % of 9.6M rows was 530k buffers, ~20 s cold, past the list's 3 s statement
        # limit: every new session's first search ranked without bm25, and a cancelled
        # sample keeps nothing (live 11-18). 0.1 %: ~9.7k rows, ~0.9 s cold; N within
        # 1.5 % of the 2 % sample over all rows, 5-16 % per kind, avgdl within 1-5 %
        # (BM25 reads N only through log(N / df)); a small scope is counted exactly below.
        row = conn.execute(
            f"SELECT count(*), coalesce(avg(length(c.tsv)), 1) FROM search.chunks c "
            f"TABLESAMPLE SYSTEM ({STATS_SAMPLE_PERCENT}) REPEATABLE (7) "
            f"WHERE {PERM} {KINDS}", scope).fetchone()
        n, avgdl = int(row[0] * 100 / STATS_SAMPLE_PERCENT), float(row[1] or 1.0)
        if n < 5000:   # small: count exactly
            row = conn.execute(
                f"SELECT count(*), coalesce(avg(length(c.tsv)), 1) FROM search.chunks c "
                f"WHERE {PERM} {KINDS}", scope).fetchone()
            n, avgdl = int(row[0]), float(row[1] or 1.0)
        with self._lock:
            if len(self._cache) > 512:
                self._cache.clear()
            self._cache[key] = (now, n, avgdl)
        return n, avgdl


STATS = _Stats()


def _lexemes(conn: Any, terms: Sequence[str], spelled: Sequence[str] = ()) -> list[str]:
    """The index lexemes of the content words: English stems of every word, plus the
    words with a digit as typed (ids and codes, in the ``simple`` half of the tsv), plus
    the lexemes with a digit of every spelling of the question's codes (``spelled``:
    ``codes.lexeme_texts``; ``PO 106001`` also reads ``po106001`` and ``-106001``, the
    lexemes ``PO106001`` and ``PO-106001`` are indexed under)."""
    digits = [t for t in terms if any(ch.isdigit() for ch in t)]
    return [r[0] for r in conn.execute(
        """SELECT DISTINCT lexeme FROM (
               SELECT unnest(tsvector_to_array(to_tsvector('english', %(text)s))) AS lexeme
               UNION SELECT unnest(tsvector_to_array(to_tsvector('simple', %(codes)s)))
               UNION SELECT l FROM unnest(%(spelled)s::text[]) s,
                     unnest(tsvector_to_array(to_tsvector('simple', s))) l
                     WHERE l ~ '[0-9]') q
           ORDER BY lexeme""",
        {"text": " ".join(terms), "codes": " ".join(digits),
         "spelled": list(spelled)}).fetchall()]


# A lexeme in at most this many readable rows is "rare": all of its rows are candidates,
# read with its exact count and term frequencies in one index scan. Rarer than any word
# Postgres keeps column statistics for (``most_common_elems``, about 1% of rows and up).
RARE_CAP = 2000


class _Common:
    """The table's most common lexemes and their row shares, from Postgres's own column
    statistics of ``tsv`` (``pg_stats.most_common_elems``), kept 10 minutes: a common word
    is never scanned to be counted."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: dict[str, tuple[float, dict[str, float], float]] = {}

    def get(self, conn: Any) -> tuple[dict[str, float], float]:
        key = _db(conn)
        now = time.monotonic()
        with self._lock:
            hit = self._held.get(key)
            if hit is not None and now - hit[0] < 600:
                return hit[1], hit[2]
        row = conn.execute(
            "SELECT most_common_elems::text::text[], most_common_elem_freqs FROM pg_stats "
            "WHERE schemaname = 'search' AND tablename = 'chunks' AND attname = 'tsv'"
        ).fetchone()
        shares: dict[str, float] = {}
        floor = 1.0
        if row and row[0] and row[1]:
            elems, freqs = list(row[0]), list(row[1])
            shares = {e: float(f) for e, f in zip(elems, freqs[:len(elems)])}
            floor = min(shares.values(), default=1.0)
        with self._lock:
            self._held[key] = (now, shares, floor)
        return shares, floor


COMMON = _Common()

# Each lexeme's tsquery is made once, before the chunk scan (a MATERIALIZED row set): the
# scan's condition is then ``tsv @@ <a value>``, one leakproof operator, which row-level
# security lets run first on the word index. Written in the scan as
# ``tsv @@ quote_literal(l)::tsquery`` it holds a non-leakproof call over a column, so under
# the search policy the reader's scan filtered every readable row instead (BM25 5x slower
# for a reader; Spark copy 12-10). The rows and the plan without RLS are the same.
_LEXEMES = """WITH l AS MATERIALIZED (SELECT x AS lexeme, quote_literal(x)::tsquery AS q
                                         FROM unnest(%(scan)s::text[]) AS x)"""
_COUNT_OF = f"""{_LEXEMES}
               SELECT l.lexeme, (SELECT count(*) FROM (SELECT 1 FROM search.chunks c
                                WHERE c.tsv @@ l.q AND {PERM} {KINDS}
                                LIMIT %(cap)s) x)
                FROM l"""
_ROWS_OF = f"""{_LEXEMES}
               SELECT l.lexeme, c.chunk_id, length(c.tsv),
                   {_ITEM_KEY.replace("i.", "c.")},
                   ARRAY(SELECT u.lexeme || ' ' || coalesce(array_length(u.positions, 1), 1)
                         FROM unnest(c.tsv) u WHERE u.lexeme = ANY(%(lexemes)s::text[]))
               FROM l,
               LATERAL (SELECT c.chunk_id, c.tsv, c.source_handle FROM search.chunks c
                        WHERE c.tsv @@ l.q AND {PERM} {KINDS}
                        LIMIT %(cap)s) c"""


def bm25(conn: Any, scope: dict[str, Any], texts: Sequence[str], limit: int, *,
         box_index: bool = True) -> list[tuple[str, float]]:
    """Okapi BM25 over the rows this reader may read, ranked before anything is cut.

    With ``PLX_SEARCH_WORDS_PROCESS=1`` the list is the search process's (exact over every
    readable row, ``sealed_search.words_service``); ``box_index=False`` for a database the
    process does not index (the old-mail store), which is always read here. Otherwise:

    * a lexeme Postgres's column statistics hold as common (``COMMON``, 1% of the rows
      or more) is never scanned; its document frequency is its share of the readable
      rows (an aggregate of the column, never a hidden row's words);
    * every other lexeme's readable rows are read in one index scan each, up to
      ``RARE_CAP`` + 1: at most ``RARE_CAP`` is rare (its exact count over the readable
      rows and every one of its rows a candidate, so a rare decisive token is never lost
      to disk order), more is common (counted as between the cap and the statistics);
    * only when the rare lexemes give fewer candidates than the pool are rows holding
      every common lexeme added;
    * every candidate is scored over all query lexemes; at most ``PER_ITEM`` chunks of
      one source item are kept."""
    terms = words(texts)
    if not terms:
        return []
    lexemes = _lexemes(conn, terms, codes.lexeme_texts(texts))
    if not lexemes:
        return []
    from operating import sealed_search
    if box_index and sealed_search.words_routed():   # the process's exact list (bm25-exact-1210)
        try:
            return sealed_search.words_service().bm25(scope, lexemes, limit)
        except sealed_search.SealedSearchUnavailable as exc:
            # fail safe: the database's list below, logged and named in the search's notes
            sealed_search.note_fallback("bm25", exc)
    elif sealed_search.enabled():   # switch OFF in production (docs/sealed-search.md)
        try:
            return sealed_search.service().bm25(scope, lexemes, limit)
        except sealed_search.SealedSearchUnavailable as exc:
            if not sealed_search.sql_fallback():
                raise
            sealed_search.note_fallback("bm25", exc)
    n, avgdl = STATS.get(conn, scope)
    n = max(n, 1)
    shares, floor = COMMON.get(conn)
    total = max(_table_rows(conn), n)
    common = {l: max(1, int(shares[l] * n)) for l in lexemes if l in shares}
    scan = [l for l in lexemes if l not in common]
    df: dict[str, int] = dict(common)
    cand: dict[str, tuple[int, str, dict[str, int]]] = {}
    rare_scan: list[str] = []
    if scan:
        # first a capped count (the index and row visibility only), then the rows and term
        # frequencies of the rare lexemes alone
        counted = dict(conn.execute(_COUNT_OF, _params(scope, scan=scan, cap=RARE_CAP + 1)
                                    ).fetchall())
        rare_scan = [l for l in scan if 0 < int(counted.get(l) or 0) <= RARE_CAP]
        for lexeme in scan:
            got = int(counted.get(lexeme) or 0)
            # common, though rarer than the statistics hold: between the two
            df[lexeme] = got if got <= RARE_CAP else int(
                math.sqrt(RARE_CAP * max(floor * total, RARE_CAP)))
        if rare_scan:
            for _lexeme, chunk_id, length, item, tfs in conn.execute(
                    _ROWS_OF, _params(scope, lexemes=list(lexemes), scan=rare_scan,
                                      cap=RARE_CAP)).fetchall():
                cand[chunk_id] = (max(int(length), 1), item, {
                    t.rsplit(" ", 1)[0]: int(t.rsplit(" ", 1)[1]) for t in tfs or ()})
    pool = max(BM25_POOL, limit * DEEP)
    present = [l for l in lexemes if df.get(l)]
    if n >= COMMON_MIN_ROWS:
        heavy = [l for l in present if df[l] > COMMON_SHARE * n]
        if len(heavy) < len(present):
            present = [l for l in present if l not in heavy]
    # rare: the lexemes whose readable rows were all read above; every other one (common
    # by the statistics, even when its estimate over a small scope is under the cap) is
    # read by the bounded fallback below, never left out of both
    enumerated = set(rare_scan)
    rare = {l for l in present if l in enumerated}
    frequent = [l for l in present if l not in rare]
    if len(cand) < pool and frequent:
        both = " & ".join(f"'{l}'" for l in frequent)   # lexemes: no quote can occur
        for chunk_id, length, item, tfs in conn.execute(
                f"""SELECT c.chunk_id, length(c.tsv), {_ITEM_KEY.replace("i.", "c.")},
                       ARRAY(SELECT u.lexeme || ' ' || coalesce(array_length(u.positions, 1), 1)
                             FROM unnest(c.tsv) u WHERE u.lexeme = ANY(%(lexemes)s::text[]))
                    FROM search.chunks c
                    WHERE c.tsv @@ %(both)s::tsquery AND {PERM} {KINDS}
                    LIMIT %(cap)s""",
                _params(scope, lexemes=list(lexemes), both=both, cap=RARE_CAP)).fetchall():
            cand.setdefault(chunk_id, (max(int(length), 1), item, {
                t.rsplit(" ", 1)[0]: int(t.rsplit(" ", 1)[1]) for t in tfs or ()}))
    scored_lexemes = set(present)
    scores = []
    for chunk_id, (length, item, tfs) in cand.items():
        score = 0.0
        for lexeme, freq in tfs.items():
            if lexeme not in scored_lexemes:
                continue
            d = int(df.get(lexeme) or 0)
            idf = math.log(1 + (n - d + 0.5) / (d + 0.5))
            score += idf * freq * (BM25_K1 + 1) / (
                freq + BM25_K1 * (1 - BM25_B + BM25_B * length / avgdl))
        if score > 0:
            scores.append((chunk_id, score, item))
    scores.sort(key=lambda kv: (-kv[1], kv[0]))
    kept: list[tuple[str, float]] = []
    per_item: dict[str, int] = {}
    for chunk_id, score, item in scores:   # at most PER_ITEM chunks of one source item
        if per_item.get(item, 0) < PER_ITEM:
            per_item[item] = per_item.get(item, 0) + 1
            kept.append((chunk_id, score))
            if len(kept) >= limit:
                break
    return kept


def _table_rows(conn: Any) -> int:
    """The table's row estimate (``pg_class.reltuples``), for the statistics' shares."""
    row = conn.execute("SELECT reltuples FROM pg_class WHERE oid = 'search.chunks'::regclass"
                       ).fetchone()
    return max(int(row[0] or 0), 1) if row else 1


def fuzzy(conn: Any, scope: dict[str, Any], question: str, limit: int
          ) -> list[tuple[str, float]]:
    """Trigram word similarity of each content word (4+ letters) to the chunk header,
    summed: a misspelt name or subject word still finds its chunk."""
    # Plain words only: a typo is of a word, and a compound token ("lot-trace",
    # "map.md", "procure-to-gl") no row holds as typed is not one; its trigram scan of
    # every header ran past the statement timeout (3.2 s, measured) and found nothing.
    terms = [t for t in words([question]) if len(t) >= 4 and t.isalpha()][:8]
    if not terms:
        return []
    from operating import sealed_search
    if sealed_search.enabled():   # switch OFF in production (docs/sealed-search.md)
        try:
            return sealed_search.service().fuzzy_terms(scope, terms, limit)
        except sealed_search.SealedSearchUnavailable as exc:
            if not sealed_search.sql_fallback():
                raise
            sealed_search.note_fallback("fuzzy", exc)
    # Only the words no readable row holds as typed (a typo, a variant spelling): a word
    # that matches exactly is the BM25 list's, and would otherwise match every header.
    terms = [r[0] for r in conn.execute(
        f"""SELECT t FROM unnest(%(terms)s::text[]) WITH ORDINALITY AS u(t, i)
            WHERE NOT EXISTS (SELECT 1 FROM search.chunks c
                              WHERE c.tsv @@ plainto_tsquery('simple', t) AND {PERM} {KINDS})
            ORDER BY i""", _params(scope, terms=terms)).fetchall()]
    if not terms:
        return []
    # One OR arm per word, so the trigram index on header (chunks_header_trgm) serves
    # each arm. The matching rows are scored among at most FUZZY_POOL of them: a typo of
    # a common word ("recieved") matches tens of thousands of headers, and reading and
    # scoring all of them (5 s) is past the statement timeout; the first FUZZY_POOL read
    # in 0.3 s. Such a word tells few rows apart anyway (as BM25 drops common lexemes).
    arms = " OR ".join(f"%(t{i})s <%% c.header" for i in range(len(terms)))
    with conn.transaction():
        conn.execute(f"SET LOCAL pg_trgm.word_similarity_threshold = {FUZZY_THRESHOLD}")
        rows = conn.execute(
            _per_item(f"""SELECT c.chunk_id,
                       (SELECT sum(word_similarity(t, c.header)) FROM unnest(%(terms)s::text[]) t
                        WHERE t <%% c.header) AS s
                FROM (SELECT c.chunk_id, c.header FROM search.chunks c
                      WHERE ({arms}) AND {PERM} {KINDS}
                      LIMIT {FUZZY_POOL}) c
                ORDER BY s DESC NULLS LAST, c.chunk_id
                LIMIT %(deep)s"""),
            _params(scope, terms=terms, limit=limit, deep=limit * DEEP,
                    **{f"t{i}": t for i, t in enumerate(terms)})).fetchall()
    return [(r[0], float(r[1] or 0.0)) for r in rows if r[1]]


# --------------------------------------------------------------------------- details

DETAIL_COLUMNS = ("chunk_id", "source_handle", "object_id", "kind", "title", "author_role",
                  "occurred_at", "header", "body", "dup_group", "authority", "audience_key")


def groups_table(conn: Any) -> bool:
    """Whether the duplicate clusters live in ``search.chunk_groups`` (migration 0037,
    written by the streaming regroup); before it, ``search.chunks.dup_group``. Asked per
    call (one catalog lookup): a process may read databases on both sides of it."""
    return bool(conn.execute(
        "SELECT to_regclass('search.chunk_groups') IS NOT NULL").fetchone()[0])


# A cluster row counts only for the text it was computed from: a chunk rewritten (or
# deleted and re-added) since the regroup read it has no cluster until the next regroup,
# so a stale cluster never stands a document in for another text.
GROUP_JOIN = ("LEFT JOIN search.chunk_groups g ON g.chunk_id = c.chunk_id "
              "AND g.content_sha = c.content_sha")


def details(conn: Any, scope: dict[str, Any], chunk_ids: Sequence[str]) -> dict[str, dict]:
    """The shown fields of readable chunks (the permission predicate again: a row a
    retriever did not filter is never read here either). ``dup_group`` comes from
    ``search.chunk_groups`` when that table exists (never the chunk's stale column)."""
    if not chunk_ids:
        return {}
    grouped = groups_table(conn)
    cols = ", ".join("g.dup_group" if col == "dup_group" and grouped else "c." + col
                     for col in DETAIL_COLUMNS)
    rows = conn.execute(
        f"""SELECT {cols}
            FROM search.chunks c {GROUP_JOIN if grouped else ""}
            WHERE c.chunk_id = ANY(%(ids)s::text[]) AND {PERM}""",
        _params(scope, ids=list(chunk_ids))).fetchall()
    return {r[0]: dict(zip(DETAIL_COLUMNS, r)) for r in rows}


def audience_keys(conn: Any) -> list[str]:
    """Every audience unit the chunk table holds (a skip scan over its index)."""
    rows = conn.execute(
        """WITH RECURSIVE k(key) AS (
               (SELECT audience_key FROM search.chunks ORDER BY audience_key LIMIT 1)
               UNION ALL
               SELECT (SELECT audience_key FROM search.chunks WHERE audience_key > k.key
                       ORDER BY audience_key LIMIT 1) FROM k WHERE k.key IS NOT NULL)
           SELECT key FROM k WHERE key IS NOT NULL""").fetchall()
    return [r[0] for r in rows]
