"""``PLX_SEARCH=hybrid``: the free-text paths of ``plx.find`` (``OntologyTools.
_text_matches``) and ``plx.documents`` (``EvidenceTools._query_documents``) ask
``search()`` first, ranked by meaning, OR-matched and typo tolerant, instead of only the
store's AND-matching word index.

The tools' own gates stay in force on every hit shown: a hit becomes a candidate only
when the projection store shows its object to this reader at the asked time
(``_visible_versions``: audience, markings, time and the item ACL), and its citation is
the store's version handle, never the search row's. Search runs only for "now" (an
``as_known_at`` in the past reads the word index alone: the search tables keep no
history). Any failure of the search path (no database, no schema, a timeout) falls back
to the word index, stated in the answer (``search_fallback`` gap). A page cursor is bound
to the ranking it pages (``Ranked.mode``): a change mid-pagination is an error.
"""
from __future__ import annotations

import concurrent.futures as cf
import dataclasses
import datetime as dt
import hashlib
import json
import os
import sys
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, Sequence

# Hits read per call: the tools page and cap after their own gates. The tool holds its
# store lock meanwhile, so the reranked top stays small.
FIND_K = 30
# Hits ranked before the item gate (``ranked`` gates them on use, best first, until
# FIND_K pass): the ranking runs beside the tool's own word-index search
# (``prefetch``), and the per-item gate runs in the tool call, as every gate does.
POOL_K = 2 * FIND_K
# The longest a tool call waits for the ranking it started (``prefetch``): the one safety
# ceiling (``operating.runaway``), so a hung ranking cannot hold the call; past it the word
# index answers alone and says so (``search_fallback``).
from operating.runaway import RUNAWAY_SECONDS as RANK_WAIT_S  # noqa: E402
# The search chunks kept per hit, best first (``chunk_handles``: the citations of the
# fields they were cut from): plx.find quotes a hit from those fields of its store text
# alone, never from every chunk of the object (AUD-11: 205 s a free-text find).
HIT_CHUNKS = 3
# Search threads per Ask host: a turn runs up to about 8 searches at once, each one meaning
# ranking (shared by its mail and file legs, ``comms_rank``) and at most one documents
# prefetch; the threads wait on the database and the model service, not this CPU (4 starved:
# 12-04, a ranking queued behind the others past its search's wait).
RANK_THREADS = 16
_POOL = cf.ThreadPoolExecutor(max_workers=RANK_THREADS, thread_name_prefix="plx-search")
# An as_known_at this close to now is "now" (a cursor pins the first page's time).
NOW_TOLERANCE = dt.timedelta(minutes=15)
# A ranking is reused for the same reader and query this long (a next page, a repeated
# search): its pages stay one order and the models do not run again. Its ids are gated
# again on every use, so a grant revoked meanwhile still hides them.
REUSE_SECONDS = 600.0
REUSE_MAX = 64


def enabled() -> bool:
    return (os.environ.get("PLX_SEARCH") or "").strip().lower() == "hybrid"


def warm_if_enabled() -> None:
    """At a session's start: when hybrid search is on, load its models in the background
    so the first searches are embedded and reranked, not ranked while the reranker loads.
    Never raises (a model that cannot load is stated per query, as before)."""
    if not enabled():
        return
    try:
        from operating.search.models import warm
        warm(wait=False)
    except Exception as exc:  # noqa: BLE001 - search still runs, stating what is off
        print(f"plx search warm-up failed: {type(exc).__name__}", file=sys.stderr)


def is_now(at: dt.datetime, now: dt.datetime | None = None) -> bool:
    """Whether a read at ``at`` asks about now (the tool's clock ``now``)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    return at >= now - NOW_TOLERANCE


@dataclass
class Ranked:
    """One hybrid ranking of a query: the hits naming a projection object, best first
    (one per object); ``mode`` what a page cursor binds (``index``: the word index alone;
    ``hybrid:<digest of the ordered object ids>``); ``problem`` why search did not run
    when it was asked to (shown to the reader as a ``search_fallback`` gap)."""
    hits: list[dict[str, Any]] = field(default_factory=list)
    mode: str = "index"
    problem: str | None = None
    # the ranked lists the ranking was made without (``SearchResult.failed``: a retriever
    # past its timeout, no question vector): shown as a ``search_partial`` gap
    failed: tuple[str, ...] = ()


_CALL: ContextVar[dict[str, Any] | None] = ContextVar("plx_search_call", default=None)


@contextmanager
def call_state() -> Iterator[dict[str, Any]]:
    """One tool call's search state: the rankings fetched before the store lock is
    taken (``prefetch``) and the mode and problem of the ranking the call used."""
    state: dict[str, Any] = {"mode": "index", "problem": None, "failed": (),
                             "prefetched": {}}
    token = _CALL.set(state)
    try:
        yield state
    finally:
        _CALL.reset(token)


def current() -> dict[str, Any] | None:
    return _CALL.get()


# key -> (made at, the policy it was made under (kept so its id is never reused while
# the entry lives), the ranking)
_RECENT: "OrderedDict[tuple, tuple[float, Any, Ranked]]" = OrderedDict()
_RECENT_LOCK = threading.Lock()


def _rank(policy: Any, actor: Any, query: str, *,
          kinds: Sequence[str] | None = None, k: int = POOL_K) -> Ranked:
    """The ranking of ``query`` for this reader before the item gate (``_gated``
    applies it on use): the one made in the last
    ``REUSE_SECONDS`` for the same policy, reader, query, kinds, k, database and
    weights, else a new one (kept only when search ran)."""
    try:
        key: tuple | None = (id(policy), actor, query, tuple(kinds or ()), k,
                             os.environ.get("PLX_PG_DSN"), os.environ.get("PLX_SEARCH_WEIGHTS"),
                             os.environ.get("PLX_RERANK"),
                             os.environ.get("PLX_SEARCH_BQ"),
                             os.environ.get("PLX_SEARCH_KINDS"))
        hash(key)
    except TypeError:
        key = None   # an unhashable reader is never reused
    now = time.monotonic()
    if key is not None:
        with _RECENT_LOCK:
            found = _RECENT.get(key)
            if found is not None and now - found[0] <= REUSE_SECONDS:
                _RECENT.move_to_end(key)
                return found[2]
    result = _ranked_now(policy, actor, query, kinds=kinds, k=k)
    # A ranking made without one of its lists is not reused: the next page or repeat
    # ranks again (its cursor then says the order moved) rather than keep the gap 10 min.
    if key is not None and result.problem is None and not result.failed:
        with _RECENT_LOCK:
            _RECENT[key] = (now, policy, result)
            _RECENT.move_to_end(key)
            while len(_RECENT) > REUSE_MAX:
                _RECENT.popitem(last=False)
    return result


def _deferred(_actor: Any, _handle: str) -> bool:
    """The item gate inside ``search``: every per-item decision is deferred to
    ``_gated``, made in the tool call (the read policy's units and markings still filter
    every row in SQL before anything is ranked)."""
    return True


def _ranked_now(policy: Any, actor: Any, query: str, *,
                kinds: Sequence[str] | None = None, k: int = POOL_K) -> Ranked:
    from operating.search.config import load_weights
    from operating.search.core import search
    try:
        weights = load_weights()
        weights = dataclasses.replace(weights, rerank_top=min(weights.rerank_top, FIND_K))
        # Logged (``search.query_log``, operator-only): the question, each shown hit's
        # signals and every failed list, so a list that silently stops ranking is seen.
        result = search(query, actor, k=k, kinds=kinds, policy=policy, item_gate=_deferred,
                        weights=weights, hidden=False, log=True)
    except Exception as exc:  # noqa: BLE001 - the word index answers, and says so
        return Ranked(problem="search_unavailable:" + type(exc).__name__)
    if "no_read_policy" in result.notes:
        return Ranked(problem="search_no_read_policy")
    out: list[dict[str, Any]] = []
    first: dict[str, dict[str, Any]] = {}
    for hit in result.hits:
        object_id = hit.get("object_id")
        if not isinstance(object_id, str) or not object_id:
            continue
        handle = hit.get("handle")
        if object_id not in first:
            # one hit per object; the handles of its best-ranked chunks ride on it (each
            # passed the search's own permission filter in SQL)
            first[object_id] = dict(hit, chunk_handles=[handle] if isinstance(handle, str)
                                    else [])
            out.append(first[object_id])
        elif isinstance(handle, str):
            held = first[object_id]["chunk_handles"]
            if handle not in held and len(held) < HIT_CHUNKS:
                held.append(handle)
    return Ranked(out, "hybrid", failed=tuple(result.failed))


def _gated(result: Ranked, policy: Any, actor: Any, item_gate: Any) -> Ranked:
    """``result`` as this reader may be shown it now: each hit through the item gate
    (``SearchReader.item_allowed``: the per-item ACL of a mail, file or Teams item),
    best first, until ``FIND_K`` pass; ``mode`` binds a cursor to that order."""
    from operating.search.reader import SearchReader
    if result.problem is not None:
        return result
    reader = SearchReader.from_policy(policy, actor, item_gate=item_gate)
    out: list[dict[str, Any]] = []
    for hit in result.hits:
        if len(out) >= FIND_K:
            break
        if reader.item_allowed(hit.get("handle")):
            # the hit's other chunks are quoted only from items this reader may open
            out.append(dict(hit, chunk_handles=[
                h for h in hit["chunk_handles"]
                if h == hit.get("handle") or reader.item_allowed(h)])
                if hit.get("chunk_handles") else hit)
    digest = hashlib.sha256(json.dumps([h["object_id"] for h in out]).encode()
                            ).hexdigest()[:16]
    return Ranked(out, "hybrid:" + digest, failed=result.failed)


def _prefetch_key(query: str, kinds: Sequence[str] | None) -> tuple[str, tuple[str, ...]]:
    return (query, tuple(kinds or ()))


def prefetch(policy: Any, actor: Any, item_gate: Any, query: str, *,
             kinds: Sequence[str] | None = None) -> None:
    """Start the ranking now, beside the caller's own search (it runs on a search
    thread: the database and the models, never the caller's store or gate), for the
    call's later ``ranked``; nothing when search is off or no call state is open."""
    state = _CALL.get()
    key = _prefetch_key(query, kinds)
    if state is not None and enabled() and key not in state["prefetched"]:
        state["prefetched"][key] = submit_rank(policy, actor, query, kinds=kinds)


# a ranking that waited this long for one of ``_POOL``'s threads is logged with its wait
QUEUE_LOG_MS = 100


def submit_rank(policy: Any, actor: Any, query: str, *,
                kinds: Sequence[str] | None = None, k: int = POOL_K) -> Any:
    """``_rank`` on a search thread (the documents leg's prefetch, the mail and Teams leg's
    meaning ranking): a Future. Its wait for a free thread (the pool is per Ask host, and
    a turn's parallel searches each start one or two rankings) is logged when it is
    ``QUEUE_LOG_MS`` or more, so the live log says whether rankings queue."""
    import logging
    submitted = time.monotonic()

    def run() -> Ranked:
        waited = round((time.monotonic() - submitted) * 1000)
        if waited >= QUEUE_LOG_MS:
            logging.getLogger(__name__).info("search_rank_queue %s", json.dumps(
                {"waited_ms": waited, "threads": _POOL._max_workers}))
        return _rank(policy, actor, query, kinds=kinds, k=k)
    return _POOL.submit(run)


# the chunk kinds each comms source's meaning ranking reads (``comms_rank``)
COMMS_KINDS = {"graph_mail": ("mail", "attachment"), "teams": ("teams",),
               "sharepoint": ("sharepoint", "sheet_row")}
# the objects a ranking shared by several comms legs names (``core.MAX_K``): each leg keeps
# its own kinds' share of it, near the POOL_K it ranked alone. Kept: the depth of a
# nearest-neighbour ranking (the model's own top-k), not a count of matches; every word
# match is read and paged by cursor beside it
SHARED_K = 100
# the remaining time of the search leg this thread serves (``ontology_tools_search._Leg``,
# a monotonic instant): what a meaning wait may use (``leg_remaining``)
_LEG_DEADLINE: ContextVar[float | None] = ContextVar("plx_search_leg_deadline", default=None)
# one search call's shared meaning rankings (``shared_rankings``)
_SHARED: ContextVar[dict[str, Any] | None] = ContextVar("plx_search_shared", default=None)


def comms_kinds(sources: Sequence[str]) -> list[str]:
    """The chunk kinds the meaning ranking of the comms ``sources`` reads, in one order."""
    return [k for src, ks in COMMS_KINDS.items() if src in sources for k in ks]


@contextmanager
def leg_deadline(at: float | None) -> Iterator[None]:
    """The search leg run inside this block ends by ``at`` (monotonic; None: unknown)."""
    token = _LEG_DEADLINE.set(at)
    try:
        yield
    finally:
        _LEG_DEADLINE.reset(token)


def leg_remaining() -> float | None:
    """Seconds left of this thread's search leg (``leg_deadline``); None outside a leg."""
    at = _LEG_DEADLINE.get()
    return None if at is None else at - time.monotonic()


@contextmanager
def shared_rankings(sources: Sequence[str]) -> Iterator[None]:
    """One search call over the comms ``sources``: the legs started inside this block (each
    on its own thread, this context copied) share ONE meaning ranking per reader and query
    (``comms_rank``), over every kind those sources read, instead of one each."""
    token = _SHARED.set({"kinds": tuple(comms_kinds(sources)), "lock": threading.Lock(),
                         "started": {}})
    try:
        yield
    finally:
        _SHARED.reset(token)


def only_kinds(result: Any, kinds: Sequence[str]) -> Any:
    """``result`` (a ``Ranked``) with only the hits of ``kinds`` (a hit naming no kind is
    kept), in its own order: one leg's part of a shared ranking."""
    hits = getattr(result, "hits", None)
    if not isinstance(result, Ranked) or not hits:
        return result
    wanted = set(kinds)
    return dataclasses.replace(result, hits=[
        h for h in hits if not isinstance(h, Mapping) or h.get("kind") is None
        or h.get("kind") in wanted])


class KindsOf:
    """A ranking's future seen by one leg (``only_kinds``). Never cancelled: another leg,
    a next page or a repeated search may still use the ranking (a queued one cancelled
    never ran)."""

    def __init__(self, future: Any, kinds: Sequence[str]) -> None:
        self.future, self.kinds = future, tuple(kinds)

    def result(self, timeout: float | None = None) -> Any:
        return only_kinds(self.future.result(timeout=timeout), self.kinds)

    def done(self) -> bool:
        return self.future.done()

    def cancel(self) -> bool:
        return False


def _recent_wider(policy: Any, actor: Any, query: str, kinds: Sequence[str]) -> Ranked | None:
    """The newest kept ranking (``_RECENT``) of this policy, reader and query over every
    kind of ``kinds`` and more (a shared one, ``comms_rank``), under the same settings;
    None when there is none."""
    env = (os.environ.get("PLX_PG_DSN"), os.environ.get("PLX_SEARCH_WEIGHTS"),
           os.environ.get("PLX_RERANK"), os.environ.get("PLX_SEARCH_BQ"),
           os.environ.get("PLX_SEARCH_KINDS"))
    wanted = set(kinds)
    now = time.monotonic()
    best: tuple[float, Ranked] | None = None
    with _RECENT_LOCK:
        for key, (made, _policy, ranking) in _RECENT.items():
            try:
                same = (key[0] == id(policy) and key[1] == actor and key[2] == query
                        and tuple(key[5:]) == env)
            # guard-ok: a kept key that cannot be compared with this reader is not its ranking
            except Exception:  # noqa: BLE001 - a reader that cannot be compared: not this one
                same = False
            if same and set(key[3]) > wanted and now - made <= REUSE_SECONDS \
                    and (best is None or made > best[0]):
                best = (made, ranking)
    return None if best is None else best[1]


def comms_rank(policy: Any, actor: Any, query: str, kinds: Sequence[str]) -> Any:
    """The meaning ranking of ``query`` over ``kinds`` for a comms leg: a Future-like.
    Inside ``shared_rankings`` the call's one ranking over every kind its legs read (started
    by the first leg to ask, ``SHARED_K`` objects when it covers more than one leg's kinds),
    seen through ``only_kinds``; elsewhere (a next page of a widened stream) the shared
    ranking a search kept (``_recent_wider``), so the page continues the order the first
    page showed; else this leg's own ranking (``submit_rank``)."""
    scope = _SHARED.get()
    try:
        hash(actor)
    except TypeError:
        scope = None   # an unhashable reader is never shared
    if scope is not None and set(kinds) <= set(scope["kinds"]):
        if set(kinds) == set(scope["kinds"]):
            key = (id(policy), actor, query, tuple(scope["kinds"]), POOL_K)
        else:
            key = (id(policy), actor, query, tuple(scope["kinds"]), SHARED_K)
        with scope["lock"]:
            future = scope["started"].get(key)
            if future is None:
                future = scope["started"][key] = submit_rank(
                    policy, actor, query, kinds=list(scope["kinds"]), k=key[4])
        return KindsOf(future, kinds) if key[4] == SHARED_K else future
    if scope is None:
        wider = _recent_wider(policy, actor, query, kinds)
        if wider is not None:
            done: cf.Future = cf.Future()
            done.set_result(wider)
            return KindsOf(done, kinds)
    return submit_rank(policy, actor, query, kinds=kinds)


def ranked(policy: Any, actor: Any, item_gate: Any, query: str, *,
           wait: float | None = None, kinds: Sequence[str] | None = None) -> Ranked:
    """The call's ranking of ``query`` (prefetched, else run now), gated for this
    reader (``_gated``) and recorded as the call's mode. Search off: an empty
    ``index`` ranking. ``wait``: the longest the call waits for a prefetched ranking
    (at most ``RANK_WAIT_S``; a call's own time budget), past it ``search_timeout``."""
    if not enabled():
        return Ranked()
    from operating.call_phases import phase
    state = _CALL.get()
    key = _prefetch_key(query, kinds)
    found = state["prefetched"].get(key) if state is not None else None
    with phase("documents.ranking"):
        if found is None:
            result = _rank(policy, actor, query, kinds=kinds)
        else:
            try:
                result = found.result(timeout=RANK_WAIT_S if wait is None
                                      else max(0.0, min(RANK_WAIT_S, wait)))
            except cf.TimeoutError:
                result = Ranked(problem="search_timeout")
            except Exception as exc:  # noqa: BLE001 - the word index answers, and says so
                result = Ranked(problem="search_unavailable:" + type(exc).__name__)
    with phase("documents.gate"):
        result = _gated(result, policy, actor, item_gate)
    if state is not None:
        state["mode"], state["problem"] = result.mode, result.problem
        state["failed"] = result.failed
    return result


def fallback_gap(subject: str) -> dict[str, Any] | None:
    """The gap a call states when hybrid search was asked for and could not run
    (``search_fallback``), or ran without some of its ranked lists (``search_partial``:
    e.g. the meaning list past its timeout, so the order is by words alone)."""
    state = _CALL.get()
    if state is None:
        return None
    if not state.get("problem"):
        failed = tuple(state.get("failed") or ())
        if not failed:
            return None
        if failed == ("older_mail",):
            # only the old-mail store's leg (``oldmail_leg``) is missing
            return {"state": "unknown", "reason": "search_partial", "subject": subject[:700],
                    "detail": "older mail wasn't searched (its search store did not answer "
                              "in time); matches only in older mail may be missing"}
        return {"state": "unknown", "reason": "search_partial", "subject": subject[:700],
                "detail": ("hybrid search ranked without its " + ", ".join(failed)
                           + " list" + ("s" if len(failed) > 1 else "") + " (failed or past "
                           "its time limit); matches only that list finds may be missing")}
    return {"state": "unknown", "reason": "search_fallback", "subject": subject[:700],
            "detail": ("hybrid search could not run (" + state["problem"][:80] + "); only "
                       "the word index answered: a document must hold every word of the "
                       "query, and the order is not by relevance")}


def check_cursor_mode(cursor_mode: str | None, mode: str) -> None:
    """A page cursor continues only the ranking it was written for: a mode or order
    change mid-pagination is an explicit error, never a short or "complete" page."""
    from operating.ontology_tools_identity import ToolError
    if (cursor_mode or "index") != mode:
        raise ToolError("invalid_cursor",
                        "the ranking this cursor pages has changed (hybrid search ran or "
                        "not, or its order moved); later pages cannot be listed",
                        "repeat the query without cursor")


def bindings(conn: Any, object_ids: Sequence[str]) -> Mapping[str, str]:
    """object_id -> binding id from the projection store (the caller passes readable
    objects only)."""
    if not object_ids:
        return {}
    return {row[0]: row[1] for row in conn.execute(
        "SELECT object_id, binding_id FROM objects WHERE object_id IN "
        "(SELECT value FROM json_each(?))", (json.dumps(list(object_ids)),))}


# Source families graph expansion follows (the audience-key prefixes of the projection).
GRAPH_FAMILIES = ("api", "bc", "mail", "sharepoint", "sharepoint-list", "teams", "mc",
                  "original", "brain")
GRAPH_WEIGHT = 0.8


def neighbours_for(evidence_tools: Any, actor: Any) -> Any:
    """``search(neighbours=)`` over a projection store: the objects linked to the
    question's resolved objects within two hops (a PO's emails, their attachments, its
    twin in another system), as this reader may see them at now: the same visible-link
    read and item gate ``plx.documents`` follows (``EvidenceTools._linked_documents``)."""
    def neighbours(resolved: Sequence[str], _candidates: Sequence[tuple[str, float]]
                   ) -> list[tuple[str, float]]:
        def body(gate: str) -> list[str]:
            scope = evidence_tools.traverse._scope(actor, {}, gate, None)
            visible = evidence_tools.traverse._visible_ids(scope, list(resolved))
            if not visible:
                return []
            linked, _cut = evidence_tools._linked_documents(scope, sorted(visible),
                                                            GRAPH_FAMILIES)
            return sorted(linked)
        try:
            ids = evidence_tools._with_gate(actor, body)
        except Exception as exc:  # noqa: BLE001 - no expansion, never a guess
            print(f"plx search graph expansion failed: {type(exc).__name__}",
                  file=sys.stderr)
            return []
        return [(object_id, GRAPH_WEIGHT) for object_id in ids]
    return neighbours
