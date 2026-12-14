"""``search(understanding, actor, *, k=20, kinds=None) -> SearchResult`` (CONTRACT.md): hybrid retrieval over ``search.chunks`` for one reader.

1. The reader's scope: the audience units of the chunk table the reader's ReadPolicy
   grants and the markings they hold. No policy: nothing is searched (fail closed).
2. Retrievers in parallel, each with the permission predicate inside its SQL (exact ids,
   graph neighbours, dense kNN over the chunks embedded so far, BM25 with OR semantics,
   trigram typo match), plus the hidden count.
3. Fusion (RRF, or weighted sum), one candidate per source item (its best chunk) and per
   duplicate group, cross-encoder rerank of the top ``rerank_top`` (each passage cut to
   ``rerank_passage_chars``), then the intent's authority and recency weights and the
   document priors ``plx.documents`` orders by (``operating.search.authority``: use-case
   documents, originals and titles naming the question's identifier up, automated mail
   down), scaled by ``authority.hybrid_scale``.
4. The item gate on every hit about to be shown; a denied item is counted as hidden.
5. Hidden counts by owner or team (never a title, snippet, sender or handle) and every
   query logged to ``search.query_log`` with each shown hit's signal values.

Vectors find; records answer; the gate checks: nothing here supplies a value to an
answer. A hit's ``snippet`` is the search text (normalised, with its contextual header
stripped), not a quote: a quote is read through ``plx.read`` from the cited source.
"""
from __future__ import annotations

import concurrent.futures as cf
import contextlib
import datetime as dt
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import AbstractSet, Any, Callable, Mapping, Sequence

from operating.chunking.normalise import mask_private
from operating.search import authority as au
from operating.search import oldmail_leg
from operating.search import retrievers as rt
from operating.search.config import (Weights, dsn as default_dsn, load_owners,
                                     load_weights, owner_of)
from operating.search.fusion import authority_signal, final_score, fuse, recency_signal
from operating.search.reader import Query, SearchReader, as_query

MAX_K = 100
LEXICAL = ("exact_id", "bm25", "fuzzy")   # retrievers that match the question's words
SNIPPET_CHARS = 300
RERANK_PASSAGE_CHARS = 1200
RERANK_FLOOR = 0.1
STATEMENT_TIMEOUT_MS = 3000
# The dense list's own statement timeout. Its filtered HNSW walk reads index and heap pages
# at random; on a loaded host with the index out of cache it ran past the 3 s every other
# list keeps in 143 of 187 gold-card queries (2026-11-15), and each search then ranked by
# words alone. Warm, it takes 0.1-0.6 s; this bounds the cold case.
DENSE_TIMEOUT_MS = 8000
# One deadline for a search's question embedding, from the search's start: the dense list
# and the fused answer wait for it no longer, and the search ranks without vectors
# (lexical), saying so. And at most this many embeddings running or queued in a process:
# past it a search ranks without the dense list rather than wait in an unbounded queue.
EMBED_SECONDS = 10.0
EMBED_ADMITTED = 16
_UNSET: Any = object()

Neighbours = Callable[[Sequence[str], Sequence[tuple[str, float]]],
                      Sequence[tuple[str, float]]]


@dataclass
class SearchResult:
    hits: list[dict[str, Any]]
    hidden: dict[str, Any]
    timings: dict[str, float]
    notes: list[str] = field(default_factory=list)
    query_log_id: int | None = None

    @property
    def failed(self) -> list[str]:
        """The ranked lists this answer was made without (``failed``): each retriever
        that failed or was cut off (``<name>_failed:``, a statement timeout included) and
        ``dense`` when the question could not be embedded. Empty: every list ranked."""
        return failed_lists(self.notes)

    def to_dict(self) -> dict[str, Any]:
        return {"hits": self.hits, "hidden": self.hidden, "timings": self.timings,
                "notes": self.notes, "failed": self.failed,
                "query_log_id": self.query_log_id}


def failed_lists(notes: Sequence[str]) -> list[str]:
    """The retriever lists ``notes`` say did not rank (sorted, each once): a
    ``<name>_failed:<error>`` note, or ``dense_unavailable:<why>`` (no question vector).
    A failed hidden count is not a list (``hidden`` says ``unknown``)."""
    out: set[str] = set()
    for note in notes:
        head = str(note).partition(":")[0]
        if head.endswith("_failed") and head != "hidden_failed":
            out.add(head[:-len("_failed")])
        elif head == "dense_unavailable":
            out.add("dense")
    return sorted(out)


def connect(target: str | None = None) -> Any:
    """A connection that gives up on a dead server in 5 s and on any statement after
    ``STATEMENT_TIMEOUT_MS`` (the retrievers' own connections and the main one alike)."""
    import psycopg
    from operating.pg.pool import app_name
    return psycopg.connect(target or default_dsn(), autocommit=True, connect_timeout=5,
                           application_name=app_name("plx-search"),
                           options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS}")


# Each search read its scope on one new connection and ran each retriever (up to six) on
# another: seven connects per search. Connections are now kept per database and lent to
# one reader at a time; one comes back only idle and clean (``RESET ALL``: every session
# setting a job made is undone, the connection's own limits stay), else it is closed.
# An idle one is closed after ``pool.idle_keep_seconds`` (``_reap``): a host kept warm or
# spare holds no server slot for the connections its last search used.
POOL_IDLE_KEPT = 16
_IDLE: dict[str, list[tuple[Any, float]]] = {}   # target -> [(connection, idle since)]
_IDLE_LOCK = threading.Lock()
_REAPING: list[bool] = []


_INHERITED: list[Any] = []


def _forget_inherited() -> None:
    """A forked child never lends, closes or frees its parent's kept connections (each would
    end the parent's session: the socket is shared); they are held, unused, for its life."""
    global _IDLE_LOCK
    _INHERITED.extend(_IDLE.values())
    _IDLE.clear()
    _REAPING.clear()
    _IDLE_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_inherited)


def pool_idle_kept() -> int:
    from operating.pg import pool
    return pool.idle_kept_max()


def _reap(now: float) -> None:
    """Close every kept connection idle past ``pool.idle_keep_seconds``."""
    from operating.pg import pool
    gone: list[Any] = []
    with _IDLE_LOCK:
        for target, idle in list(_IDLE.items()):
            _IDLE[target], out = pool.expired(idle, now)
            gone += out
    pool.close_quietly(gone)


class _Borrowed:
    """``with _Borrowed(target) as conn``: a kept connection to ``target`` or a new one
    (``connect``), handed back to the pool when the block ends without an error."""

    def __init__(self, target: str) -> None:
        self.target, self.conn = target, None

    def __enter__(self) -> Any:
        with _IDLE_LOCK:
            idle = _IDLE.get(self.target) or []
            conn = idle.pop()[0] if idle else None
        if conn is not None and getattr(conn, "closed", True):
            conn = None
        self.conn = conn if conn is not None else connect(self.target)
        return self.conn

    def __exit__(self, kind: Any, error: Any, trace: Any) -> bool:
        conn, self.conn = self.conn, None
        if conn is None:
            return False
        if kind is None and _give_back(self.target, conn):
            return False
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - a broken connection closes as it can
            pass
        return False


def _give_back(target: str, conn: Any) -> bool:
    """Keep ``conn`` for the next search when it is open, outside any transaction and
    reset; False: the caller closes it."""
    try:
        import psycopg
        if conn.closed or conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            return False
        conn.execute("RESET ALL")
    except Exception:  # noqa: BLE001 - not reusable: closed instead
        return False
    with _IDLE_LOCK:
        idle = _IDLE.setdefault(target, [])
        if len(idle) >= min(POOL_IDLE_KEPT, pool_idle_kept()):
            return False
        idle.append((conn, time.monotonic()))
        start = not _REAPING
        _REAPING[:] = [True]
    if start:
        from operating.pg import pool
        pool.reap_idle(_reap)
    return True


class _Keys:
    """The chunk table's audience units, re-read at most once a minute per database."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, list[str]]] = {}

    def get(self, target: str, conn: Any) -> list[str]:
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(target)
            if hit is not None and now - hit[0] < 60:
                return hit[1]
        keys = rt.audience_keys(conn)
        with self._lock:
            self._cache[target] = (now, keys)
        return keys

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()


AUDIENCE_KEYS = _Keys()


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 1)


def _snippet(body: str, terms: Sequence[str]) -> str:
    # a card number or credential is masked over the whole text before it is cut (a row
    # indexed before chunks were masked, until ``operating.embed.card_purge`` has run)
    text = mask_private(" ".join((body or "").split()))
    at = -1
    for term in terms:
        found = re.search(r"(?<!\w)" + re.escape(term), text, re.IGNORECASE)
        if found:
            at = found.start()
            break
    start = max(0, at - SNIPPET_CHARS // 3) if at >= 0 else 0
    piece = text[start:start + SNIPPET_CHARS]
    return ("…" if start else "") + piece + ("…" if start + SNIPPET_CHARS < len(text) else "")


def _empty(notes: list[str], timings: dict[str, float]) -> SearchResult:
    return SearchResult([], {"any": False, "shared_units": [], "private": False},
                        timings, notes)


def search(understanding: Any, actor: Any, *, k: int = 20,
           kinds: Sequence[str] | None = None, question: str | None = None,
           policy: Any = None, item_gate: Callable[[Any, str], bool] | None = None,
           neighbours: Neighbours | None = None, dsn: str | None = None,
           embedder: Any = _UNSET, reranker: Any = _UNSET,
           weights: Weights | None = None, owners: Mapping[str, str] | None = None,
           log: bool = True, hidden: bool = True, now: dt.datetime | None = None
           ) -> SearchResult:
    """See the module docstring. ``actor``: a ``SearchReader``, or an ``Actor`` with its
    ``policy`` (``ReadPolicy``) and ``item_gate(actor, handle)``. ``neighbours(resolved,
    candidates)``: (object_id, weight) of objects linked to the question's objects as
    this reader may see them (the projection's links); None: only the ambiguous
    entities' candidates are expanded."""
    started = time.perf_counter()
    timings: dict[str, float] = {}
    notes: list[str] = []
    if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= MAX_K:
        raise ValueError("search_k_invalid")
    if kinds is not None and (isinstance(kinds, str) or not all(
            isinstance(x, str) and x for x in kinds)):
        raise ValueError("search_kinds_invalid")
    query = as_query(understanding, question)
    lane_a = None   # (policy, actor): the scope is the reader_scope
    if isinstance(actor, SearchReader):
        reader = actor
    elif policy is not None:
        reader = SearchReader.from_policy(policy, actor, item_gate=item_gate)
        lane_a = (policy, actor)
    else:
        return _empty(["no_read_policy"], {"total": _ms(started)})
    if not query.question:
        return _empty(["empty_question"], {"total": _ms(started)})
    weights = weights or load_weights()
    intent = weights.for_intent(query.intent)
    owners = load_owners() if owners is None else owners
    embedder = _default_embedder() if embedder is _UNSET else embedder
    reranker = _default_reranker() if reranker is _UNSET else reranker
    now = now or dt.datetime.now(dt.timezone.utc)
    target = dsn or default_dsn()
    # The question is embedded once, from the start, beside the scope read and the
    # lexical retrievers (none of which needs its vector): only the dense list waits.
    texts_now = (query.texts() if weights.query_texts == "rewrites" else [query.question])
    embedding = _start_embed(embedder, texts_now)
    embed_deadline = time.monotonic() + EMBED_SECONDS

    borrowed = _Borrowed(target)
    conn = borrowed.__enter__()
    failed = True   # until the answer is whole: a connection a failure left is closed
    try:
        t = time.perf_counter()
        pg_scope = _pg_scope(conn, target, reader, lane_a, owners)
        allowed = list(pg_scope.allowed_audience_keys)
        scope = {"allowed": allowed, "held": list(pg_scope.held_markings),
                 "kinds": list(kinds) if kinds is not None else None}
        timings["scope"] = _ms(t)

        # The rewrites of a rules understanding swap words for the entities they matched
        # ("use" read as a customer named USE ...): measured on the dev cards they cost
        # recall, so by default the retrievers read the question as asked.
        texts = texts_now
        model = getattr(embedder, "model", None)
        if embedder is None:
            notes.append("dense_unavailable:no_embedder")
        # Where the embedding's note goes once it is known: before every retriever's.
        embed_note_at = len(notes)

        resolved = query.resolved_ids()
        candidates = query.candidate_ids()
        # Each list reads at least k: a k past the per-retriever depth never loses rows.
        n = max(weights.candidates_per_retriever, k)
        jobs: dict[str, Callable[[Any], Any]] = {
            "exact_id": lambda c: rt.exact(c, scope, resolved, query.code_tokens(), n),
            "bm25": lambda c: rt.bm25(c, scope, texts, n),
            "fuzzy": lambda c: rt.fuzzy(c, scope, query.question, n),
        }
        if embedding is not None and model:
            def dense_job(c: Any) -> Any:
                vectors = _embedded(embedding, embed_deadline)
                if not vectors:
                    raise _NoVectors()
                return rt.dense(c, scope, vectors, model, n,
                                ef_search=weights.dense_ef_search,
                                timeout_ms=DENSE_TIMEOUT_MS,
                                # a connection of its own per partition walk, closed
                                # after it: never kept idle in this process's pool, so
                                # the walks hold at most their host-wide slots
                                # (``retrievers.WalkSlots``)
                                lend=lambda: contextlib.closing(connect(target)))
            jobs["dense"] = dense_job
        older: dict[str, Any] = {}
        if oldmail_leg.enabled():
            # mail the box's search tables do not hold, in the old-mail store, each
            # candidate admitted by the box before it ranks (``oldmail_leg``)
            def older_job(c: Any) -> Any:
                vectors = (_embedded(embedding, embed_deadline)
                           if embedding is not None and model else [])
                got = oldmail_leg.search(c, scope, vectors or [], model or "", texts, n,
                                         ef_search=weights.dense_ef_search)
                older["words"], older["info"] = got[1], got[2]
                return got[0]
            jobs["older_mail"] = older_job
        if resolved or candidates:
            def graph_job(c: Any) -> Any:
                linked: list[tuple[str, float]] = []
                if neighbours is not None and resolved:
                    linked = list(neighbours(resolved, candidates))
                # An ambiguous entity's candidates are leads at half their score.
                linked += [(oid, 0.5 * score) for oid, score in candidates]
                return rt.graph(c, scope, linked, n)
            jobs["graph"] = graph_job
        if hidden:
            jobs["hidden"] = lambda c: _hidden_count(c, pg_scope, query, kinds)
        if not allowed:
            # Nothing granted: no retriever can return a row; only the hidden count runs.
            jobs = {k: v for k, v in jobs.items() if k == "hidden"}
            notes.append("no_granted_unit")
        from operating import sealed_search
        fallbacks = sealed_search.fallback_count()
        behind = sealed_search.behind_count()
        lists, hidden_lists = _run(jobs, target, timings, notes)
        if sealed_search.fallback_count() != fallbacks:
            # process-wide count: a concurrent search's fallback may also be named here
            notes.append("sealed_search_fallback:sql")
        if sealed_search.behind_count() != behind:
            # the search process could not catch up (its delta segments): rows written since
            # its cut-off may be missing from these lists (same process-wide caveat)
            notes.append("sealed_search_behind")
        if embedding is not None:
            # As if embedded before the retrievers ran: its failure is a note ahead of
            # theirs, and without vectors no dense list was asked for.
            vectors, embed_ms, embed_error = _embed_result(embedding, embed_deadline)
            timings["embed"] = embed_ms
            if embed_error is not None:
                notes.insert(embed_note_at, "dense_unavailable:" + embed_error)
            if not vectors:
                lists.pop("dense", None)
                timings.pop("dense", None)
                if "dense_failed:_NoVectors" in notes:
                    notes.remove("dense_failed:_NoVectors")

        if "older_mail" in lists:
            # the older mail's lists join the box's own: meaning with meaning, words with
            # words, best first, the per-retriever depth kept
            for name, extra in (("dense", lists.pop("older_mail")),
                                ("bm25", older.get("words") or [])):
                if extra:
                    lists[name] = merged(lists.get(name) or [], extra, n)
        t = time.perf_counter()
        fused = fuse(lists, intent, weights.fusion, weights.rrf_k)
        timings["fuse"] = _ms(t)
        pool_size = max(weights.rerank_top, 3 * k)
        t = time.perf_counter()
        info = rt.details(conn, scope, [cid for cid, _ in fused[:pool_size * 3]])
        for cid, row in (older.get("info") or {}).items():
            info.setdefault(cid, row)
        timings["details"] = _ms(t)
        if weights.title_match > 0:
            fused = title_lifted(fused, info, query.question, weights.title_match)
        reps = _representatives(fused, info, pool_size)
        terms = rt.words([query.question])
        rerank_scores: dict[str, float] = {}
        if reranker is not None and reps and weights.rerank_top > 0:
            t = time.perf_counter()
            top = reps[:weights.rerank_top]
            passages = [_passage(info[cid], weights.rerank_passage_chars) for cid, _ in top]
            scores, problem = reranker.score(query.question, passages,
                                             weights.rerank_timeout_s)
            if scores is not None and 0 < len(scores) <= len(top):
                # all of them, or (past the time box) the best candidates that finished
                rerank_scores = {cid: min(max(float(s), 0.0), 1.0)
                                 for (cid, _), s in zip(top, scores)}
            if problem:
                notes.append(problem)
            timings["rerank"] = _ms(t)
        elif reranker is None:
            notes.append("rerank_off")
        priors = _priors(weights, reps, info, query.id_tokens(), lists)
        scored = rank(reps, info, lists, rerank_scores, intent, now, priors)

        t = time.perf_counter()
        hits: list[dict[str, Any]] = []
        denied: list[tuple[str, str, str]] = []   # (audience_key, duplicate key, body)
        taken: set[str] = set()              # source items shown
        for score, cid, signals in scored:
            if len(hits) >= k:
                break
            row = info[cid]
            if row["source_handle"] in taken:
                continue       # already shown (a copy stood in for another hit)
            if not reader.item_allowed(row["source_handle"]):
                denied.append((row["audience_key"], row["dup_group"] or row["source_handle"],
                               row["body"] or ""))
                # another copy of the same text the reader may open stands in for it
                row = _readable_copy(row, info, reader, taken)
                if row is None:
                    continue
                cid = row["chunk_id"]
            taken.add(row["source_handle"])
            hits.append({"handle": row["source_handle"], "object_id": row["object_id"],
                         "kind": row["kind"],
                         "title": mask_private(row["title"]) if row["title"] else row["title"],
                         "snippet": _snippet(row["body"], terms), "score": round(score, 6),
                         "signals": signals, "chunk_id": cid,
                         "occurred_at": (row["occurred_at"].isoformat()
                                         if row["occurred_at"] else None),
                         "authority": row["authority"], "dup_group": row["dup_group"],
                         "also_in": {"count": 0, "handles": []}})
        timings["gate"] = _ms(t)
        groups = [h["dup_group"] for h in hits if h["dup_group"]]
        if groups:
            t = time.perf_counter()
            # Every readable copy of the shown clusters (permission predicate in SQL,
            # then the item gate per copy); a hidden copy is never listed or located.
            from operating.search import copies as cp
            from operating.pg.permissions import units_in
            try:
                found = cp.lookup(conn, scope, groups)
                units = units_in(conn)
            except Exception as exc:  # noqa: BLE001 - copies unknown, stated
                notes.append("copies_unavailable:" + type(exc).__name__)
                found, units = {}, {}
            for hit in hits:
                if hit["dup_group"] in found:
                    # a copy is listed only when its text is the hit's (``same_text``):
                    # a stored cluster may be stale or a MinHash false match. also_in
                    # gates GATED copies at most, so no more than GATED + LIMIT are read.
                    body = info[hit["chunk_id"]]["body"] or ""
                    same: list[dict[str, Any]] = []
                    others = [c for c in found[hit["dup_group"]]
                              if c["handle"] != hit["handle"]]
                    for copy in others[:cp.GATED + cp.LIMIT]:
                        if _same_text(body, copy.get("body") or ""):
                            same.append(copy)
                            if len(same) >= cp.GATED:
                                break
                    hit["also_in"] = cp.also_in(hit, same, reader.item_allowed, units)
            timings["duplicates"] = _ms(t)
        # a denied match is told about unless a shown hit is its text: its own item
        # (a readable copy stood in) or the same text in its cluster (``same_text``),
        # never merely a member of a stored cluster, which may hold distinct texts
        shown_text: dict[str, list[str]] = {}
        for h in hits:
            shown_text.setdefault(h["dup_group"] or h["handle"], []).append(
                info[h["chunk_id"]]["body"] or "")
        told = [(audience, key) for audience, key, body in denied
                if not any(_same_text(body, b) for b in shown_text.get(key, ())[:k])]
        hidden_out = (_with_denied(hidden_lists, told, set(), pg_scope)
                      if hidden else {"asked": False})
        timings["total"] = _ms(started)
        result = SearchResult(hits, hidden_out, timings, notes)
        if log:
            t = time.perf_counter()
            result.query_log_id = _log(conn, reader.label, query, result)
            timings["log"] = _ms(t)
        failed = False
        return result
    finally:
        if failed:
            borrowed.__exit__(RuntimeError, None, None)   # closed, never lent again
        else:
            borrowed.__exit__(None, None, None)


# File-name words that say nothing about what a document is about.
_FILE_WORDS = frozenset("md pdf docx doc xlsx xls xlsm csv json html htm txt pptx ppt png jpg "
                        "jpeg eml msg zip gen inv rpt ctr stmt".split())


def _title_words(text: str | None) -> list[str]:
    """The letter words of a title or question (folded, stopwords and file-name words
    out, a plural's ``s`` dropped): digits, dates and version tags never count."""
    out: list[str] = []
    for word in re.findall(r"[^\W\d_]+", (text or "").casefold()):
        if len(word) < 2 or word in rt.STOPWORDS or word in _FILE_WORDS:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        if word not in out:
            out.append(word)
    return out


def title_share(title: str | None, question_words: AbstractSet[str]) -> float:
    """The share of a title's words the question names, when it names two or more of
    them ("the Screening Process Map" names all of "2026-10-14 Screening Process
    Map.html"); 0.0 otherwise (one shared word is chance)."""
    words = _title_words(title)
    named = sum(1 for word in words if word in question_words)
    return named / len(words) if named >= 2 else 0.0


def title_lifted(fused: Sequence[tuple[str, float]], info: Mapping[str, Mapping[str, Any]],
                 question: str, weight: float) -> list[tuple[str, float]]:
    """The fused list with each candidate whose title the question names lifted by
    ``weight`` x its ``title_share`` x the best fused score, re-sorted: a document the
    question names by its title reaches the pool even when its text matches weakly."""
    if not fused:
        return []
    words = set(_title_words(question))
    best = fused[0][1]
    out = []
    for cid, score in fused:
        row = info.get(cid)
        share = title_share(row.get("title"), words) if row is not None else 0.0
        out.append((cid, score + weight * best * share))
    out.sort(key=lambda kv: (-kv[1], kv[0]))
    return out


def _priors(weights: Weights, reps: Sequence[tuple[str, float]],
            info: Mapping[str, Mapping[str, Any]], id_tokens: Sequence[str],
            lists: Mapping[str, Sequence[tuple[str, float]]] | None = None
            ) -> dict[str, float]:
    """Each candidate's document prior (``authority.chunk_signals``), already scaled. A
    use-case document or original is lifted only when a lexical retriever (exact id,
    BM25, trigram) found it: a map that only reads alike stays where meaning puts it."""
    rule = weights.authority
    if rule is None or not rule.hybrid_scale:
        return {}
    catalog = au.catalog_keys()
    lexical = {cid for name in LEXICAL for cid, _ in (lists or {}).get(name, ())}
    out = {}
    for cid, _ in reps:
        signals = au.chunk_signals(rule, info[cid], catalog, id_tokens)
        if cid not in lexical:
            signals = [s for s in signals
                       if s not in ("use_case_document", "captured_original")]
        prior = rule.prior(signals)
        if prior:
            out[cid] = rule.hybrid_scale * prior
    return out


def rank(reps: Sequence[tuple[str, float]], info: Mapping[str, Mapping[str, Any]],
         lists: Mapping[str, Sequence[tuple[str, float]]], rerank_scores: Mapping[str, float],
         intent: Any, now: dt.datetime, priors: Mapping[str, float] | None = None
         ) -> list[tuple[float, str, dict[str, Any]]]:
    """(score, chunk_id, signals) best first: the reranked candidates, then (only when a
    k reaches past the reranked top) the rest by their unreranked score; a reranked and
    an unreranked score are never compared. The rerank relevance counts relative to the
    best reranked candidate, floored at ``RERANK_FLOOR``: when the cross-encoder finds
    every passage weak, it moves the order little. ``priors``: each candidate's scaled
    document prior (``_priors``), added to its score. Pure: the tuning harness re-ranks
    cached candidates with it (``operating/search/tune.py``)."""
    best = reps[0][1] if reps else 1.0
    top = max(max(rerank_scores.values(), default=0.0), RERANK_FLOOR)
    first, rest = [], []
    for cid, fused_score in reps:
        row = info[cid]
        reranked = rerank_scores.get(cid)
        authority = authority_signal(row["authority"])
        recency = recency_signal(row["occurred_at"], now, intent.half_life_days)
        fused_norm = fused_score / best if best else 0.0
        signals = {name: _signal(lists.get(name), cid)
                   for name in ("exact_id", "graph", "dense", "bm25", "fuzzy")}
        score = final_score(fused_norm, None if reranked is None else reranked / top,
                            authority, recency, intent, exact=signals["exact_id"],
                            reranked_query=bool(rerank_scores))
        prior = (priors or {}).get(cid, 0.0)
        score += prior
        signals.update(authority=round(authority, 4), prior=round(prior, 4),
                       recency=None if recency is None else round(recency, 4),
                       rerank=None if reranked is None else round(reranked, 4),
                       fused=round(fused_norm, 4))
        (rest if rerank_scores and reranked is None else first).append((score, cid, signals))
    first.sort(key=lambda s: (-s[0], s[1]))
    rest.sort(key=lambda s: (-s[0], s[1]))
    return first + rest


def _default_embedder() -> Any:
    from operating.search.models import default_embedder
    return default_embedder()


def _default_reranker() -> Any:
    from operating.search.models import default_reranker
    return default_reranker()


class _NoVectors(Exception):
    """The question has no embedding: the dense list is not asked for."""


# Embeds a question beside its scope read and lexical retrievers (``_start_embed``).
_EMBED_POOL = cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="plx-embed")
_EMBED_SLOTS = threading.BoundedSemaphore(EMBED_ADMITTED)


class _Busy(Exception):
    """No embedding slot was free (``EMBED_ADMITTED``): the dense list is not asked for."""


def _start_embed(embedder: Any, texts: Sequence[str]) -> "cf.Future | None":
    """The question's embedding, started now on its own thread: a future of (vectors,
    milliseconds, the failure's exception name or None); None without an embedder. With
    every slot taken the future is already done, failed ``_Busy`` (never queued)."""
    if embedder is None:
        return None
    if not _EMBED_SLOTS.acquire(blocking=False):
        busy: cf.Future = cf.Future()
        busy.set_result(([], 0.0, _Busy.__name__))
        return busy

    def embed() -> tuple[list[list[float]], float, str | None]:
        t = time.perf_counter()
        try:
            return embedder.embed(list(texts)), _ms(t), None
        except Exception as exc:  # noqa: BLE001 - dense is skipped, stated
            return [], _ms(t), type(exc).__name__
        finally:
            _EMBED_SLOTS.release()
    try:
        return _EMBED_POOL.submit(embed)
    except BaseException:
        _EMBED_SLOTS.release()
        raise


def _embed_result(embedding: "cf.Future", deadline: float
                  ) -> tuple[list[list[float]], float, str | None]:
    """The embedding's (vectors, ms, error), waited for until ``deadline``
    (``time.monotonic``); past it no vectors and the error ``EmbedTimeout``."""
    try:
        return embedding.result(timeout=max(0.0, deadline - time.monotonic()))
    except cf.TimeoutError:
        return [], round((EMBED_SECONDS) * 1000, 1), "EmbedTimeout"


def _embedded(embedding: "cf.Future", deadline: float) -> list[list[float]]:
    return _embed_result(embedding, deadline)[0]


def _run(jobs: Mapping[str, Callable[[Any], Any]], target: str,
         timings: dict[str, float], notes: list[str]
         ) -> tuple[dict[str, list[tuple[str, float]]], dict[str, Any]]:
    """Each job on its own connection, in parallel. A failing retriever is left out and
    named in ``notes``; a failing hidden count is a note too (never a guessed count)."""
    def run(name: str, job: Callable[[Any], Any]) -> tuple[str, Any, float, str | None]:
        t = time.perf_counter()
        try:
            with _Borrowed(target) as c:
                # A list that cannot finish in time (statement_timeout) is left out
                # (named in notes), never waited for: the others still rank.
                return name, job(c), _ms(t), None
        except Exception as exc:  # noqa: BLE001 - one retriever down: the rest rank
            return name, None, _ms(t), type(exc).__name__
    lists: dict[str, list[tuple[str, float]]] = {}
    hidden: dict[str, Any] = {}
    if not jobs:
        return lists, hidden
    with cf.ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="plx-search") as pool:
        for name, value, ms, error in pool.map(lambda kv: run(*kv), jobs.items()):
            timings[name] = ms
            if error is not None:
                notes.append(f"{name}_failed:{error}")
                if name == "hidden":
                    hidden = {"failed": True}
            elif name == "hidden":
                hidden = value
            else:
                lists[name] = value
    return lists, hidden


def merged(box: Sequence[tuple[str, float]], older: Sequence[tuple[str, float]],
           n: int) -> list[tuple[str, float]]:
    """One ranked list of the box's and the older mail's: one score per chunk id (a mail
    chunked on the box since the store was built is in both: its best), best first, ``n``."""
    best: dict[str, float] = {}
    for cid, score in list(box) + list(older):
        if cid not in best or score > best[cid]:
            best[cid] = score
    return sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:n]


def _signal(ranked: Sequence[tuple[str, float]] | None, cid: str) -> float | None:
    for chunk_id, score in ranked or ():
        if chunk_id == cid:
            return round(score, 6)
    return None


def _same_text(a: str, b: str) -> bool:
    from operating.chunking.dedup import same_text   # numpy: loaded on first use
    return same_text(a, b)


def _readable_copy(row: Mapping[str, Any], info: Mapping[str, Mapping[str, Any]],
                   reader: SearchReader, taken: set[str]) -> Mapping[str, Any] | None:
    """A copy of a denied representative's cluster among the candidates read (readable
    by the SQL predicate) that the item gate lets this reader open: highest tier, then
    earliest, then id (``chunking.dedup.representative``); None without one."""
    group = row["dup_group"]
    if not group:
        return None
    members = [r for r in info.values() if r["dup_group"] == group
               and r["source_handle"] != row["source_handle"]
               and r["source_handle"] not in taken
               and _same_text(row["body"] or "", r["body"] or "")]
    from operating.chunking.dedup import representative
    while members:
        best = representative([(r["chunk_id"], r["authority"] or 0,
                                r["occurred_at"].isoformat() if r["occurred_at"] else None)
                               for r in members])
        pick = next(r for r in members if r["chunk_id"] == best)
        if reader.item_allowed(pick["source_handle"]):
            return pick
        members = [r for r in members if r["source_handle"] != pick["source_handle"]]
    return None


def _representatives(fused: Sequence[tuple[str, float]], info: Mapping[str, dict],
                     limit: int) -> list[tuple[str, float]]:
    """One candidate per source item (its best chunk) and per duplicate group (its best
    copy), in fused order; a chunk the details read did not return (not readable) is
    dropped."""
    out: list[tuple[str, float]] = []
    seen: set[str] = set()
    kept: dict[str, list[str]] = {}     # dup_group -> the bodies already standing for it
    for cid, score in fused:
        row = info.get(cid)
        if row is None:
            continue
        handle = "h:" + row["source_handle"]
        if handle in seen:
            continue
        group, body = row["dup_group"], row["body"] or ""
        # one candidate per cluster only among the same text (``same_text``): a stale
        # cluster or a MinHash false match never hides a distinct document
        if group and any(_same_text(body, other) for other in kept.get(group, ())):
            continue
        seen.add(handle)
        if group:
            kept.setdefault(group, []).append(body)
        out.append((cid, score))
        if len(out) >= limit:
            break
    return out


def _passage(row: Mapping[str, Any], limit: int = RERANK_PASSAGE_CHARS) -> str:
    """The contextual header (source, title, date, ids, what it is about) and the body:
    the header is what lets the cross-encoder see that a bare reply is about the order
    asked (0.21 against 0.01 without it on the fixture's late-order mail)."""
    return ((row.get("header") or row.get("title") or "") + "\n"
            + (row.get("body") or ""))[:limit]


def _pg_scope(conn: Any, target: str, reader: SearchReader, lane_a: Any,
              owners: Mapping[str, str]) -> Any:
    """The reader's ``SearchScope``: the ``reader_scope`` (policy, people exclusion,
    owner labels) for a policy reader; for a bare ``SearchReader`` the same shape from its
    own decisions under the same people exclusion (an excluded person's unit is never
    searched nor counted), a shared unit named by the owner an operator mapped
    (``PLX_SEARCH_OWNERS``) or the label, a personal one unnamed."""
    from operating.pg.permissions import SearchScope, reader_scope
    if lane_a is not None:
        return reader_scope(conn, *lane_a)
    from operating.pg.permissions import (WITHHELD_EXCLUSION, _label, is_excluded,
                                          is_shared, load_exclusion, units_in)
    exclusion = load_exclusion()
    units = units_in(conn)
    keys = [k for k in AUDIENCE_KEYS.get(target, conn)
            if not is_excluded(k, units.get(k), exclusion)]
    allowed = reader.allowed_keys(keys)
    countable: dict[str, str | None] = {}
    for key in keys:
        mapped = owner_of(key, owners)
        countable[key] = (None if not is_shared(key, units.get(key)) else
                          mapped if mapped != "another team" else _label(key, units.get(key)))
    withheld = WITHHELD_EXCLUSION if exclusion.unavailable else None
    return SearchScope(tuple(allowed), tuple(sorted(reader.held)),
                       {} if withheld else countable, withheld)


def _hidden_count(conn: Any, pg_scope: Any, query: Query, kinds: Sequence[str] | None
                  ) -> dict[str, Any]:
    """the ``hidden_counts`` (counts by owner, never a title): rows naming the
    resolved objects when the question has any, else rows holding every content word of
    the question (an AND match: a count of what clearly matches, never inflated by one
    common word)."""
    from operating.pg.permissions import hidden_counts
    resolved = query.resolved_ids()
    if resolved:
        return hidden_counts(conn, pg_scope, linked_ids=resolved, kinds=kinds)
    terms = rt.words([query.question])
    if not terms:
        return {"count": 0, "by_owner": []}
    return hidden_counts(conn, pg_scope, text=" ".join(terms), kinds=kinds)


def _with_denied(hidden: Mapping[str, Any], denied: Sequence[tuple[str, str]],
                 shown: set[str], pg_scope: Any) -> dict[str, Any]:
    """What a reader may be told about matches they cannot open (decision 2026-10-29):
    the names of the shared units holding matching hidden rows, never how many, and one
    unnamed ``private`` flag for everything else; excluded people never appear.
    Shown candidates the item gate denied are
    added the same way. A failed or withheld count is ``unknown``, never "nothing"."""
    if not hidden or hidden.get("failed") or hidden.get("count") is None:
        return {"any": None, "shared_units": [], "private": None, "unknown": True}
    shared = {o["owner_or_team"] for o in hidden.get("by_owner", ())
              if o.get("named", True) and o.get("count")}
    private = any(not o.get("named", True) and o.get("count")
                  for o in hidden.get("by_owner", ()))
    for audience, group in denied:
        if group in shown or audience not in pg_scope.countable:
            continue
        label = pg_scope.countable.get(audience)
        if label is None:
            private = True
        else:
            shared.add(label)
    return {"any": bool(shared or private), "shared_units": sorted(shared),
            "private": private}


def _log(conn: Any, actor: str, query: Query, result: SearchResult) -> int | None:
    """One ``search.query_log`` row: the question, intent, entities, rewrites, every shown
    hit's signal values and the timings. A failing log never fails the search."""
    results = {"hits": [{"rank": i + 1, "handle": h["handle"], "chunk_id": h["chunk_id"],
                         "object_id": h["object_id"], "kind": h["kind"], "score": h["score"],
                         "signals": h["signals"]} for i, h in enumerate(result.hits)],
               "hidden": result.hidden, "notes": result.notes, "failed": result.failed}
    entities = [{"text": e.text, "resolved": e.resolved, "ambiguous": e.ambiguous,
                 "candidates": [list(c) for c in e.candidates[:5]]} for e in query.entities]
    try:
        row = conn.execute(
            """INSERT INTO search.query_log (actor, question, intent, entities, rewrites,
                                              results, timings)
               VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb) RETURNING id""",
            (actor, query.question, query.intent, json.dumps(entities),
             json.dumps(list(query.rewrites)), json.dumps(results, default=str),
             json.dumps(result.timings))).fetchone()
        _maybe_prune(conn)
        return int(row[0])
    except Exception as exc:  # noqa: BLE001 - logged to stderr, never fatal
        print(f"search.query_log write failed: {type(exc).__name__}", file=sys.stderr)
        return None


def retention_days() -> int:
    """How long ``search.query_log`` rows are kept (``PLX_SEARCH_LOG_RETENTION_DAYS``,
    default 30; an unreadable or non-positive value keeps the default)."""
    try:
        days = int(os.environ.get("PLX_SEARCH_LOG_RETENTION_DAYS") or 30)
    except ValueError:
        return 30
    return days if days > 0 else 30


def prune_query_log(conn: Any, days: int | None = None) -> int:
    """Delete query log rows older than the retention; the number deleted."""
    days = retention_days() if days is None else days
    return conn.execute("DELETE FROM search.query_log WHERE at < now() - make_interval("
                        "days => %s)", (int(days),)).rowcount


_PRUNED: dict[str, float] = {}


def _maybe_prune(conn: Any) -> None:
    """Prune on write, at most once an hour per database and process."""
    key = rt._db(conn)
    now = time.monotonic()
    if now - _PRUNED.get(key, -1e9) >= 3600:
        _PRUNED[key] = now
        prune_query_log(conn)
