"""A period search read whole on the host, in one ``plx.search`` call (12-03).

HARD20 r7: the answer repair (``ask_legs.unfollowed``) sends a session back to read every
page of a search over a period, and each page was one model turn over a 150-300k token
context: h04, h05, h11 and h17 paged 6-39 times and cost $32 of the run's $54, and a page
(50 hits, ~37,000 characters) told the model little it needed. The pages are now read here,
by the host, before the call answers:

* every continuation the search says goes on and the repair would demand
  (``ontology_tools_search.continuations``: the word, records and documents lists; never the
  widened meaning or attachment-only streams, which the repair never demanded either) is
  followed to its end, the mail and Teams list in pages of ``GATHER_PAGE``;
* the answer holds a ``rollup`` of every hit read: how many in all, by kind, month and
  direction, and one table line per sender and per subject (count, first and last date),
  written in full; a table too long for one response continues by ``rollup.next``
  (``completeness.next_cursor``: a page the repair still demands, as before);
* ``documents`` holds the first hits that fit beside it, as the search ranks them, and
  ``rollup.more_hits`` continues them from the host's own copy (no read again); those pages
  are there to read, never demanded: every hit is already counted in the rollup.

Nothing is cut: the gather has no page, row or time bound (owner 11-23), a leg that fails
part way says so (a gap, ``complete`` false, and the cursor that failed as
``completeness.next_cursor``, so the repair asks for it again), and every hit stays
reachable by its continuation. Meaning is never guessed: a subject line is the hit's own
title text, a sender its own address text.

A gathered list is held by the session's host for its continuations (``Gathered``, the
newest ``KEPT`` lists); a continuation of a list no longer held, or of one this host never
gave, fails closed (``invalid_input``) and says to run the search again."""
from __future__ import annotations

import collections
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from operating import limits
from operating import ontology_tools_search as search

PREFIX = "g1:"            # a continuation of a gathered list (``Gathered``)
GATHER_PAGE = 1000        # mail and Teams rows a gather statement reads at once (not a bound)
# a list's id is a result set's handle (``set:``, ``agent_session._SET_HANDLE``): the
# session's gate sends a continuation to the host that read the list (a helper host's lists
# are its own)
SET = "set:"
KEPT = 64                 # gathered lists a session's host keeps for their continuations
MAX_BYTES = 32_000_000    # approximate JSON byte cap across held lists per host
TTL_SECONDS = 1800.0      # idle TTL (seconds) before an unused held list expires
NO_TITLE = "(no subject)"
_CONTRACTS = json.loads(Path(search.__file__).with_name("ontology_tool_contracts.json")
                        .read_text(encoding="utf-8"))
# what one untrusted text holds (``$defs/untrusted_text`` maxLength: the output boundary
# wraps each table text in one), one response's gaps and a gap's detail (the contracts')
TEXT_CHARS: int = _CONTRACTS["$defs"]["untrusted_text"]["properties"]["untrusted_text"][
    "maxLength"]
GAPS_MOST: int = _CONTRACTS["tools"][search.TOOL_NAME]["output"]["oneOf"][0]["properties"][
    "gaps"]["maxItems"]
GAP_DETAIL: int = _CONTRACTS["$defs"]["gap"]["properties"]["detail"]["maxLength"]
NO_SENDER = "(no sender)"
# what the rollup says of its read: all of it, or what came before a page failed
READ_ALL, READ_FAILED = _CONTRACTS["tools"][search.TOOL_NAME]["output"]["oneOf"][0][
    "properties"]["rollup"]["properties"]["read"]["enum"]


def whole(arguments: Any) -> bool:
    """Whether a ``plx.search`` call is read whole here: a first call over a period (it
    sends ``since``), the reads ``ask_legs.unfollowed`` sends back to their last page."""
    return (isinstance(arguments, Mapping) and bool(arguments.get("since"))
            and not arguments.get("cursor"))


def _text(value: Any) -> str:
    if isinstance(value, Mapping):
        value = value.get("untrusted_text")
    return " ".join(str(value).split()) if isinstance(value, str) else ""


def gather(run: Callable[[dict[str, Any]], Any], arguments: Mapping[str, Any]
           ) -> dict[str, Any]:
    """Every hit of the period search ``arguments`` (``run``: one ``plx.search`` leg read,
    ``ontology_tools_search.run``), in the order the search lists them, each once: its first
    page, then each continuation (``continuations``) followed to its end. Returns
    ``{"first": <the first page's result>, "hits": [...], "gaps": [...], "failed": cursor or
    None, "pages": n}``; an error on the first page is returned as it is (``{"error"}``)."""
    # the first page as large as one leg's page may be (fewer statements to the end)
    first = run({**arguments, "limit": search.MAX_HITS})
    if not isinstance(first, Mapping) or "error" in first:
        return first if isinstance(first, Mapping) else search._error(
            "search_failed", "the search gave no result")
    hits: list[dict[str, Any]] = []
    held: set[str] = set()

    def keep(result: Mapping[str, Any]) -> None:
        for hit in result.get("documents") or ():
            cite = hit.get("citation") if isinstance(hit, Mapping) else None
            if isinstance(cite, str) and cite in held:
                continue      # a list's pages never overlap; a hit two legs share is one hit
            if isinstance(cite, str):
                held.add(cite)
            hits.append(dict(hit))
    keep(first)
    others: list[dict[str, str]] = []

    def widened(comp: Any) -> None:
        # the widened streams a list names and the gather does not follow (the repair never
        # demanded them): kept, so they can still be read on
        comp = comp if isinstance(comp, Mapping) else {}
        mine = set(search.continuations(comp))
        listed = [c for c in comp.get("continue") or () if isinstance(c, Mapping)] or [
            {"cursor": comp.get("next_cursor"), "reason": comp.get("reason")}]
        for c in listed:
            cursor = c.get("cursor")
            if cursor and cursor not in mine and all(o["cursor"] != cursor for o in others):
                others.append({"cursor": str(cursor),
                               "reason": str(c.get("reason") or comp.get("reason") or "widened")})
    widened(first.get("completeness"))
    gaps = list(first.get("gaps") or [])
    withheld = {k: int(first.get(k) or 0) for k in ("egress_withheld", "unchecked")}
    todo = collections.deque(search.continuations(first.get("completeness")))
    followed: set[str] = set()
    pages, failed = 1, None
    while todo:
        cursor = todo.popleft()
        if cursor in followed:
            # a list that hands back a cursor it already gave would be read forever: said
            # as a failed page (its cursor kept), never skipped unsaid
            gaps.append({"state": "unknown", "reason": "cursor_repeated",
                         "subject": "search pages", "detail": "a page of this search gave "
                         "back a cursor already read; its cursor is completeness.next_cursor"})
            failed = cursor
            break
        followed.add(cursor)
        page = run({**arguments, "cursor": cursor,
                    "limit": GATHER_PAGE if cursor.startswith("c1:") else search.MAX_HITS})
        pages += 1
        if not isinstance(page, Mapping) or "error" in page:
            error = page.get("error") if isinstance(page, Mapping) else None
            error = error if isinstance(error, Mapping) else {}
            gaps.append({"state": "inaccessible",
                         "reason": str(error.get("code") or "search_failed"),
                         "subject": "search pages",
                         "detail": limits.cut("a page of this search could not be read; "
                                              "its cursor is completeness.next_cursor: "
                                              + str(error.get("message") or "no result"),
                                              GAP_DETAIL, say="the gap's detail").text})
            failed = cursor
            break
        keep(page)
        for key in withheld:
            withheld[key] += int(page.get(key) or 0)
        gaps += [g for g in page.get("gaps") or () if g not in gaps]
        todo.extend(search.continuations(page.get("completeness")))
        widened(page.get("completeness"))
    return {"first": first, "hits": hits, "gaps": folded(gaps), "failed": failed,
            "widened": others,
            "pages": pages, "rest": list(todo), **{k: v for k, v in withheld.items() if v}}


def folded(gaps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """``gaps`` within the contract's ``GAPS_MOST``: gaps of one state, reason and subject
    (the same leg failing on several pages) as one with their ``count``; past that, the last
    place says how many more there were and of which reasons (``limits.cut_list``)."""
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for gap in gaps:
        key = (str(gap.get("state")), str(gap.get("reason")), str(gap.get("subject")))
        if key in groups:
            groups[key]["count"] = int(groups[key].get("count") or 1) + int(gap.get("count") or 1)
        else:
            groups[key] = dict(gap)
    every = list(groups.values())
    kept = limits.cut_list(every, GAPS_MOST - 1 if len(every) > GAPS_MOST else GAPS_MOST,
                           say="one response's gaps", noun="gaps")
    if not kept.cut:
        return kept.items
    rest = every[len(kept.items):]
    return kept.items + [{"state": "unknown", "reason": "more_gaps", "subject": "search pages",
                          "count": max(2, len(rest)),
                          "detail": limits.cut(kept.note + ": reasons " + ", ".join(sorted(
                              {str(g.get("reason")) for g in rest})), GAP_DETAIL,
                              say="the gap's detail").text}]


def tables(hits: Sequence[Mapping[str, Any]]) -> list[str]:
    """The rollup's table lines: one per sender, then one per subject line, each with its
    hit count and first and last date (the tables' heads are lines too)."""
    senders: dict[str, list[Any]] = {}
    subjects: dict[str, list[Any]] = {}
    for hit in hits:
        day = str(hit.get("date") or "")[:10]
        sender = hit.get("sender") if isinstance(hit.get("sender"), Mapping) else {}
        for book, key in ((senders, _text(sender.get("address")) or NO_SENDER),
                          (subjects, _text(hit.get("title")) or NO_TITLE)):
            row = book.setdefault(key, [0, day, day])
            row[0] += 1
            if day and (not row[1] or day < row[1]):
                row[1] = day
            if day > row[2]:
                row[2] = day
    out = [f"senders ({len(senders)}): hits | first | last | sender"]
    out += [f"{n} | {a or '-'} | {b or '-'} | {key}" for key, (n, a, b) in
            sorted(senders.items(), key=lambda kv: (-kv[1][0], kv[1][2]), reverse=False)]
    out.append(f"subjects ({len(subjects)}): hits | first | last | subject")
    out += [f"{n} | {a or '-'} | {b or '-'} | {key}" for key, (n, a, b) in
            sorted(subjects.items(), key=lambda kv: kv[1][2], reverse=True)]
    return out


def counts(hits: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """How many hits in all, by kind, by month and (a participant's) by direction."""
    kinds: collections.Counter = collections.Counter()
    months: collections.Counter = collections.Counter()
    direction: collections.Counter = collections.Counter()
    for hit in hits:
        kinds[str(hit.get("kind") or "unknown")] += 1
        months[str(hit.get("date") or "")[:7] or "undated"] += 1
        if hit.get("direction"):
            direction[str(hit["direction"])] += 1
    out: dict[str, Any] = {"matched": len(hits), "kinds": dict(kinds),
                           "months": dict(sorted(months.items(), reverse=True))}
    if direction:
        out["direction"] = dict(direction)
    loose = sum(1 for hit in hits if hit.get("match"))
    if loose:
        # added because few held every word (each hit's own ``match``): within matched
        out["loosely_matched"] = loose
    return out


class Gathered:
    """One host's gathered lists, for their continuations (thread-safe).

    Bounded by count (``most``), approximate JSON bytes (``max_bytes``), and idle TTL
    (``ttl_seconds``) so long-running workers do not accumulate unbounded RAM."""

    def __init__(self, most: int = KEPT, *, max_bytes: int = MAX_BYTES,
                 ttl_seconds: float = TTL_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._lists: "collections.OrderedDict[str, tuple[dict[str, Any], int, float]]" = (
            collections.OrderedDict())
        self._total_bytes = 0
        self.most = most
        self.max_bytes = max_bytes
        self.ttl_seconds = ttl_seconds
        self._clock = clock

    def _prune_expired(self, now: float) -> None:
        if self.ttl_seconds <= 0:
            return
        cutoff = now - self.ttl_seconds
        expired = [k for k, (_e, _sz, ts) in self._lists.items() if ts < cutoff]
        for k in expired:
            _e, sz, _ts = self._lists.pop(k)
            self._total_bytes -= sz

    def keep(self, entry: dict[str, Any]) -> str:
        ident = SET + uuid.uuid4().hex
        size = len(json.dumps(entry, default=str).encode("utf-8"))
        now = self._clock()
        with self._lock:
            self._prune_expired(now)
            self._lists[ident] = (entry, size, now)
            self._total_bytes += size
            while (len(self._lists) > self.most
                   or (len(self._lists) > 1 and self.max_bytes > 0
                       and self._total_bytes > self.max_bytes)):
                _old, (_e, sz, _ts) = self._lists.popitem(last=False)
                self._total_bytes -= sz
        return ident

    def get(self, ident: str) -> Optional[dict[str, Any]]:
        now = self._clock()
        with self._lock:
            self._prune_expired(now)
            got = self._lists.get(ident)
            if got is None:
                return None
            entry, size, _ts = got
            self._lists[ident] = (entry, size, now)
            self._lists.move_to_end(ident)
            return entry


def _cursor(ident: str, what: str, at: int) -> str:
    return f"{PREFIX}{ident}:{what}{at}"


def read_cursor(text: str) -> tuple[str, str, int]:
    """``(list id, "h" hits or "t" table lines, offset)`` of a gathered list's cursor, or
    ValueError."""
    try:
        ident, place = text[len(PREFIX):].rsplit(":", 1)
        what, at = place[0], int(place[1:])
    except (ValueError, IndexError):
        raise ValueError("not a cursor of a gathered list") from None
    if not text.startswith(PREFIX) or what not in "ht" or at < 0 \
            or not ident.startswith(SET) or len(ident) <= len(SET):
        raise ValueError("not a cursor of a gathered list")
    return ident, what, at


def _chunks(lines: Sequence[str]) -> list[str]:
    """``lines`` as texts of whole lines, each within one envelope's ``TEXT_CHARS`` (a line
    longer than that alone is its own text, cut by the envelope's own rule)."""
    out: list[str] = []
    for line in lines:
        if out and len(out[-1]) + 1 + len(line) <= TEXT_CHARS:
            out[-1] += "\n" + line
        else:
            out.append(line)
    return out


def _most(fits: Callable[[int], bool], high: int) -> int:
    """The largest ``n`` in 0..``high`` with ``fits(n)`` (``fits`` holds below the first
    failure); 0 when none above 0 fits."""
    low = 0
    while low < high:
        mid = (low + high + 1) // 2
        if fits(mid):
            low = mid
        else:
            high = mid - 1
    return low


def page(entry: Mapping[str, Any], ident: str, *, hits_at: int, lines_at: Optional[int],
         limit: int, fits: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """One response of a gathered list: the rollup (its counts always; its table lines from
    ``lines_at``, None: none) and hits from ``hits_at``, as many of each as fit, the table
    first. Every hit and line not shown continues by its cursor."""
    hits, lines = entry["hits"], entry["lines"]
    first = entry["first"]
    failed = entry.get("failed")

    def build(n_lines: int, n_hits: int) -> dict[str, Any]:
        roll: dict[str, Any] = dict(entry["counts"])
        if lines_at is not None:
            shown = lines[lines_at:lines_at + n_lines]
            # source text (subjects, addresses): the output boundary wraps each one
            # (``injection_guard``), as it wraps every text of a result
            roll["table"] = [{"untrusted_text": text} for text in _chunks(shown)]
            roll["lines"] = {"from": lines_at + 1 if shown else lines_at,
                             "to": lines_at + len(shown), "of": len(lines)}
            if lines_at + len(shown) < len(lines):
                roll["next"] = _cursor(ident, "t", lines_at + len(shown))
        docs = hits[hits_at:hits_at + n_hits]
        if hits_at + len(docs) < len(hits):
            roll["more_hits"] = {"shown": f"{hits_at + 1 if docs else hits_at}-"
                                 f"{hits_at + len(docs)} of {len(hits)}",
                                 "cursor": _cursor(ident, "h", hits_at + len(docs))}
        roll["read"] = READ_ALL if not failed else READ_FAILED
        roll["pages_read"] = entry.get("pages", 1)
        if entry.get("widened"):
            roll["widened_more"] = [dict(w) for w in entry["widened"]]
        more = roll.get("next") or failed
        done: dict[str, Any] = {"complete": not more and not entry.get("partial"),
                                "truncated": bool(more), "returned": len(docs),
                                "total": len(hits)}
        if more:
            done["next_cursor"] = roll.get("next") or failed
            done["reason"] = "rollup_continues" if roll.get("next") else "page_failed"
            pending = [c for c in [roll.get("next"), failed, *(entry.get("rest") or ())] if c]
            if len(pending) > 1:
                # every list not read to its end, each by its own cursor
                done["continue"] = [{"cursor": c} for c in pending]
        elif entry.get("partial"):
            done["reason"] = entry["partial"]
        out = {"documents": [dict(d) for d in docs],
               "searched": dict(first.get("searched") or {"sources": ["graph_mail"]}),
               "gaps": list(entry.get("gaps") or []), "completeness": done, "rollup": roll}
        for key in ("egress_withheld", "unchecked"):
            if entry.get(key):
                out[key] = entry[key]
        return out

    want_hits = max(0, min(limit, search.MAX_HITS, len(hits) - hits_at))
    n_lines = 0
    if lines_at is not None:
        left = len(lines) - lines_at
        # the table first: as many lines as fit with the first hits beside them
        few = min(want_hits, 5)
        n_lines = _most(lambda n: fits(build(n, few)), left)
        if n_lines == 0 and left:
            n_lines = 1     # a line too long for a response alone is still shown, never lost
    n_hits = _most(lambda n: fits(build(n_lines, n)), want_hits)
    return build(n_lines, n_hits)


def answer(run: Callable[[dict[str, Any]], Any], arguments: Mapping[str, Any],
           held: Gathered, fits: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """A period search read whole (``whole``): its first response (``page``)."""
    got = gather(run, arguments)
    if "error" in got:
        return got
    first = got["first"]
    hits = got["hits"]
    partial = None
    if not got["failed"] and not (first.get("completeness") or {}).get("complete", True) \
            and not got["rest"]:
        # every list read to its end; what the first page said it could not read (a leg
        # not searched) is said again
        reason = str((first.get("completeness") or {}).get("reason") or "")
        partial = reason if reason not in ("page_cap", "meaning_continue",
                                           "attachments_continue", "") else None
    entry = {"first": first, "hits": hits, "lines": tables(hits), "counts": counts(hits),
             "gaps": got["gaps"], "failed": got["failed"], "rest": got["rest"],
             "widened": got["widened"],
             "partial": partial, "pages": got["pages"],
             **{k: got[k] for k in ("egress_withheld", "unchecked") if got.get(k)}}
    ident = held.keep(entry)
    limit = arguments.get("limit") if isinstance(arguments.get("limit"), int) \
        else search.DEFAULT_LIMIT
    return page(entry, ident, hits_at=0, lines_at=0, limit=limit, fits=fits)


def continued(arguments: Mapping[str, Any], held: Gathered,
              fits: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """A gathered list's continuation (its ``g1:`` cursor): the next table lines with the
    counts, or the next hits; fails closed for a list this host does not hold."""
    try:
        ident, what, at = read_cursor(str(arguments.get("cursor") or ""))
    except ValueError as exc:
        return search._error("invalid_input", str(exc))
    entry = held.get(ident)
    if entry is None:
        return search._error("invalid_input", "this list is no longer held (or another "
                             "session's): run the search again without the cursor")
    limit = arguments.get("limit") if isinstance(arguments.get("limit"), int) \
        else search.DEFAULT_LIMIT
    if what == "t":
        if at > len(entry["lines"]):
            return search._error("invalid_input", "the cursor is past the list's end")
        return page(entry, ident, hits_at=len(entry["hits"]), lines_at=at, limit=0, fits=fits)
    if at > len(entry["hits"]):
        return search._error("invalid_input", "the cursor is past the list's end")
    return page(entry, ident, hits_at=at, lines_at=None, limit=limit, fits=fits)


__all__ = ["GATHER_PAGE", "Gathered", "KEPT", "PREFIX", "answer", "continued", "counts",
           "gather", "page", "read_cursor", "tables", "whole"]
