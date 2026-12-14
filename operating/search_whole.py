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

Nothing is cut silently: the gather has no page or row cap (owner 11-23) and shares one
outer wall-clock deadline (``_PAGED_DEADLINE`` / ``OUTER_TIMEOUT_SECONDS``), stopping
cleanly before ``GATHER_DEADLINE_HEADROOM`` or on any failed/timed-out page (a gap,
``complete`` false, and the unread cursor kept as ``completeness.next_cursor``, so the
repair asks for it again), and every hit stays reachable by its continuation. Meaning is
never guessed: a subject line is the hit's own title text, a sender its own address text.

A gathered list is held by the session's host for its continuations (``Gathered``, the
newest ``KEPT`` lists); a continuation of a list no longer held, or of one this host never
gave, fails closed (``invalid_input``) and says to run the search again."""
from __future__ import annotations

import collections
import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from operating import limits
from operating import open_refs
from operating import ontology_tools_search as search

PREFIX = "g1:"            # a continuation of a gathered list (``Gathered``)
GATHER_PAGE = 1000        # mail and Teams rows a gather statement reads at once (not a bound)
# Stop issuing continuation pages once fewer than this many seconds remain in the shared
# outer deadline (``ontology_tools_search._PAGED_DEADLINE`` / ``OUTER_TIMEOUT_SECONDS``),
# preserving all hits gathered so far and returning the next unread cursor as ``failed``.
GATHER_DEADLINE_HEADROOM = 1.5
MAX_SUBJECT_SENDERS = 2   # distinct newest senders shown inline per subject line before (+N)
MAX_AUTOMATED_SHOWN = 2   # representative hits kept in top-K documents per automated template
ROLLUP_BASIS = (
    "deduplicated unique messages matching the exact search filter "
    "(differs from raw mailbox-copy rows in SQL emails; participant filter matches "
    "direct participants only, not internal keyword mentions in Teams)"
)
_EMAIL_PARTICIPANT_SOURCES = ["graph_mail", "teams"]
_AUTO_AMOUNT_RX = re.compile(
    r"(?:(?:USD|CAD|EUR|GBP|AUD|MXN)\s*)?\$\s*\d[\d,]*(?:\.\d+)?|\b(?:USD|CAD|EUR|GBP)\s*\d[\d,]*(?:\.\d+)?",
    re.IGNORECASE,
)
_AUTO_DATE_RX = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{1,2},?\s+\d{4})\b",
    re.IGNORECASE,
)
_AUTO_REF_RX = re.compile(r"#\s*[A-Za-z0-9][A-Za-z0-9_-]{2,}")
_AUTO_PREFIX_RX = re.compile(
    r"^(?:accepted|declined|tentative|cancell?ed|updated invitation|invitation|"
    r"meeting forward notification|undeliverable|automatic reply|out of office|"
    r"delivery status notification|read|not read|reminder|auto-?reply)\s*:",
    re.IGNORECASE,
)
_AUTO_TEMPLATE_RX = re.compile(
    r"(?:\bsent you \$<amount>|\byou (?:received|sent) \$<amount>|"
    r"\b(?:interac e-?transfer|eft payment|direct deposit|wire transfer|remittance advice|"
    r"payment (?:received|sent|confirmation|notification|advice)|automatic payment|auto-?pay|"
    r"daily digest|weekly digest|automated notification|do not reply|no-?reply)\b)",
    re.IGNORECASE,
)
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
READ_ALL, READ_FAILED = search.READ_ALL, search.READ_FAILED


def whole(arguments: Any) -> bool:
    """Whether a ``plx.search`` call is read whole here: a first call over a period (it
    sends ``since``), the reads ``ask_legs.unfollowed`` sends back to their last page."""
    return (isinstance(arguments, Mapping) and bool(arguments.get("since"))
            and not arguments.get("cursor"))


def _text(value: Any) -> str:
    if isinstance(value, Mapping):
        value = value.get("untrusted_text")
    return " ".join(str(value).split()) if isinstance(value, str) else ""


def _effective_gather_args(
    arguments: Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """When ``participant`` is an email address or ``@domain`` and ``sources`` was not
    explicitly specified, skip ``sharepoint`` (run ``graph_mail`` + ``teams`` only) so
    mail-participant queries never stall behind SharePoint FTS."""
    eff = dict(arguments)
    notes: list[dict[str, str]] = []
    participant = str(eff.get("participant") or "").strip()
    raw_sources = eff.get("sources")
    if "@" in participant and not raw_sources:
        eff["sources"] = list(_EMAIL_PARTICIPANT_SOURCES)
        notes.append({"source": "sharepoint", "reason": "skipped_email_participant"})
    return eff, notes


def _automated_subject_pattern(hit: Mapping[str, Any]) -> Optional[str]:
    """Return a normalized subject template when ``hit`` is an automated notification email
    (calendar responses/updates, payment/transfer notices, delivery/OOO notices); else None."""
    if str(hit.get("kind") or "").lower() != "email":
        return None
    title = _text(hit.get("title"))
    if not title:
        return None
    # Strip repeated reply/forward prefixes for normalization, preserving calendar prefixes
    cleaned = re.sub(r"^(?:(?:re|fw|fwd)\s*:\s*)+", "", title, flags=re.IGNORECASE).strip()
    if not cleaned:
        return None
    norm = _AUTO_AMOUNT_RX.sub("$<amount>", cleaned)
    norm = _AUTO_DATE_RX.sub("<date>", norm)
    norm = _AUTO_REF_RX.sub("#<ref>", norm)
    norm = " ".join(norm.split())
    if _AUTO_PREFIX_RX.search(norm) or _AUTO_TEMPLATE_RX.search(norm):
        return norm[:300]
    return None


def _collapse_automated_hits(
    hits: Sequence[dict[str, Any]],
    *,
    max_shown: int = MAX_AUTOMATED_SHOWN,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """Keep up to ``max_shown`` representative hits per repetitive automated notification
    template (> ``max_shown`` hits) in the primary top-K list and defer the extra copies
    behind substantive threads so human threads are not crowded out of ``documents``.
    Every hit remains counted in ``rollup`` and reachable via ``more_hits``."""
    patterns: list[Optional[str]] = [_automated_subject_pattern(h) for h in hits]
    freq: collections.Counter[str] = collections.Counter(p for p in patterns if p is not None)
    collapsible = {p for p, c in freq.items() if c > max_shown}
    if not collapsible:
        return list(hits), len(hits), []
    seen_per_pat: collections.Counter[str] = collections.Counter()
    primary: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    for hit, pat in zip(hits, patterns):
        if pat is not None and pat in collapsible:
            seen_per_pat[pat] += 1
            if seen_per_pat[pat] <= max_shown:
                primary.append(hit)
            else:
                deferred.append(hit)
        else:
            primary.append(hit)
    collapsed = [
        {"pattern": {"untrusted_text": pat}, "count": freq[pat], "shown": max_shown}
        for pat in sorted(collapsible, key=lambda p: (-freq[p], p))
    ][:20]
    return primary + deferred, len(primary), collapsed


def gather(run: Callable[[dict[str, Any]], Any], arguments: Mapping[str, Any]
           ) -> dict[str, Any]:
    """Every hit of the period search ``arguments`` (``run``: one ``plx.search`` leg read,
    ``ontology_tools_search.run``), in the order the search lists them, each once: its first
    page, then each continuation (``continuations``) followed to its end within ONE shared
    ``OUTER_TIMEOUT_SECONDS`` wall-clock deadline (``_PAGED_DEADLINE``). Returns
    ``{"first": <the first page's result>, "hits": [...], "gaps": [...], "failed": cursor or
    None, "pages": n}``; an error on the first page is returned as it is (``{"error"}``)."""
    eff_args, source_notes = _effective_gather_args(arguments)
    own_deadline = time.monotonic() + search.OUTER_TIMEOUT_SECONDS
    parent_deadline = search._PAGED_DEADLINE.get()
    deadline = min(own_deadline, parent_deadline) if parent_deadline is not None else own_deadline
    token = search._PAGED_DEADLINE.set(deadline)
    try:
        # the first page as large as one leg's page may be (fewer statements to the end)
        first = run({**eff_args, "limit": search.MAX_HITS})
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
        partial = search.unread_source(first)
        timed_out = dict.fromkeys(first.get("timed_out_sources") or ())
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
            if deadline - time.monotonic() < GATHER_DEADLINE_HEADROOM:
                failed = todo.popleft()
                gaps.append({
                    "state": "inaccessible",
                    "reason": "timeout",
                    "subject": "search pages",
                    "detail": limits.cut(
                        "the period search reached the shared wall-clock deadline before "
                        "reading every continuation page; its cursor is "
                        "completeness.next_cursor",
                        GAP_DETAIL, say="the gap's detail",
                    ).text,
                })
                break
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
            page = run({**eff_args, "cursor": cursor,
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
            page_comp = page.get("completeness") if isinstance(page.get("completeness"), Mapping) else {}
            page_cont = search.continuations(page_comp)
            page_timed_out = (
                bool(page.get("timed_out_sources"))
                or str(page_comp.get("reason") or "") == "timeout"
            )
            keep(page)
            partial = partial or search.unread_source(page)
            timed_out.update(dict.fromkeys(page.get("timed_out_sources") or ()))
            for key in withheld:
                withheld[key] += int(page.get(key) or 0)
            gaps += [g for g in page.get("gaps") or () if g not in gaps]
            if page_timed_out and not page_cont:
                failed = cursor
                break
            todo.extend(page_cont)
            widened(page_comp)
        return {"first": first, "hits": hits, "gaps": folded(gaps), "failed": failed,
                "widened": others, "source_notes": source_notes,
                "timed_out_sources": list(timed_out), "partial": partial,
                "pages": pages, "rest": list(todo), **{k: v for k, v in withheld.items() if v}}
    finally:
        search._PAGED_DEADLINE.reset(token)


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
    if len(every) > GAPS_MOST:
        every.sort(key=lambda g: not search.unread_gap(g))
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


def _format_subject_senders(seen: Mapping[str, tuple[str, int]],
                            most: int = MAX_SUBJECT_SENDERS) -> str:
    """Format distinct senders of a subject line, newest (then most frequent) first,
    compactly capped to ``most`` addresses plus ``(+N)`` so the subject rollup stays tight
    while preventing misattribution of ``Accepted:`` / ``RE:`` subjects."""
    real = {k: v for k, v in seen.items() if k != NO_SENDER}
    source = real if real else seen
    ordered = [addr for addr, _meta in sorted(
        source.items(),
        key=lambda kv: (kv[1][0], kv[1][1], kv[0]),
        reverse=True,
    )]
    if not ordered:
        return NO_SENDER
    head = [addr.replace("|", "/") for addr in ordered[:most]]
    extra = len(ordered) - len(head)
    text = ", ".join(head)
    return f"{text} (+{extra})" if extra > 0 else text


def _email_copies(hit: Mapping[str, Any]) -> int:
    """Raw mailbox-copy count for email hits (0 for non-email hits without explicit ``copies``)
    so per-sender ``copies`` in ``tables()`` reconciles exactly with ``counts()['mailbox_copies']``."""
    raw = hit.get("copies")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return 1 if str(hit.get("kind") or "").lower() == "email" else 0


def tables(hits: Sequence[Mapping[str, Any]]) -> list[str]:
    """The rollup's table lines: one per sender, then one per subject line, each with its
    hit count, first and last date, and (for subjects) distinct newest sender(s) so a
    subject line never gets misattributed (the tables' heads are lines too)."""
    has_copies = any(
        isinstance(h.get("copies"), int) and not isinstance(h.get("copies"), bool) and h["copies"] >= 1
        for h in hits
    )
    senders: dict[str, list[Any]] = {}
    subjects: dict[str, list[Any]] = {}
    subject_senders: dict[str, dict[str, tuple[str, int]]] = {}
    for hit in hits:
        day = str(hit.get("date") or "")[:10]
        sender = hit.get("sender") if isinstance(hit.get("sender"), Mapping) else {}
        sender_addr = _text(sender.get("address")) or NO_SENDER
        subj_key = _text(hit.get("title")) or NO_TITLE
        copies = _email_copies(hit)
        srow = senders.setdefault(sender_addr, [0, day, day, 0])
        srow[0] += 1
        srow[3] += copies
        if day and (not srow[1] or day < srow[1]):
            srow[1] = day
        if day > srow[2]:
            srow[2] = day
        trow = subjects.setdefault(subj_key, [0, day, day])
        trow[0] += 1
        if day and (not trow[1] or day < trow[1]):
            trow[1] = day
        if day > trow[2]:
            trow[2] = day
        seen = subject_senders.setdefault(subj_key, {})
        prev_day, prev_n = seen.get(sender_addr, ("", 0))
        seen[sender_addr] = (day if day > prev_day else prev_day, prev_n + 1)
    if has_copies:
        out = [f"senders ({len(senders)}): hits | copies | first | last | sender"]
        out += [f"{n} | {cp} | {a or '-'} | {b or '-'} | {key}" for key, (n, a, b, cp) in
                sorted(senders.items(), key=lambda kv: (-kv[1][0], kv[1][2]), reverse=False)]
    else:
        out = [f"senders ({len(senders)}): hits | first | last | sender"]
        out += [f"{n} | {a or '-'} | {b or '-'} | {key}" for key, (n, a, b, _cp) in
                sorted(senders.items(), key=lambda kv: (-kv[1][0], kv[1][2]), reverse=False)]
    out.append(f"subjects ({len(subjects)}): hits | first | last | senders | subject")
    out += [f"{n} | {a or '-'} | {b or '-'} | "
            f"{_format_subject_senders(subject_senders.get(key, {}))} | {key}"
            for key, (n, a, b) in
            sorted(subjects.items(), key=lambda kv: kv[1][2], reverse=True)]
    return out


def counts(hits: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """How many hits in all, by kind, by month, (a participant's) by direction, explicit
    counting basis, and mailbox copy total when ``copies`` is present on email hits."""
    kinds: collections.Counter = collections.Counter()
    months: collections.Counter = collections.Counter()
    direction: collections.Counter = collections.Counter()
    has_copies = False
    mailbox_copies = 0
    for hit in hits:
        kind = str(hit.get("kind") or "unknown")
        kinds[kind] += 1
        # by the month the hit is shown dated in (New York: ``open_refs.local_time``)
        months[str(open_refs.local_time(hit.get("date")) or "")[:7] or "undated"] += 1
        if hit.get("direction"):
            direction[str(hit["direction"])] += 1
        raw_c = hit.get("copies")
        if isinstance(raw_c, int) and not isinstance(raw_c, bool) and raw_c >= 1:
            has_copies = True
        mailbox_copies += _email_copies(hit)
    out: dict[str, Any] = {
        "matched": len(hits),
        "basis": ROLLUP_BASIS,
        "kinds": dict(kinds),
        "months": dict(sorted(months.items(), reverse=True)),
    }
    if has_copies:
        out["mailbox_copies"] = mailbox_copies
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
        missed = failed or entry.get("partial")
        roll["read"] = READ_FAILED if missed else READ_ALL
        roll["pages_read"] = entry.get("pages", 1)
        if entry.get("source_notes"):
            roll["source_notes"] = [dict(n) for n in entry["source_notes"]]
        if entry.get("collapsed_automated"):
            roll["collapsed_automated"] = [
                {
                    "pattern": dict(c["pattern"]),
                    "count": c["count"],
                    "shown": c["shown"],
                }
                for c in entry["collapsed_automated"]
            ]
        if entry.get("widened"):
            roll["widened_more"] = [dict(w) for w in entry["widened"]]
        more = roll.get("next") or failed
        done: dict[str, Any] = {"complete": not more and not entry.get("partial"),
                                "truncated": bool(more), "returned": len(docs),
                                "total": len(hits)}
        if missed:
            done.pop("total")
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
        for key in ("egress_withheld", "unchecked", "timed_out_sources"):
            if entry.get(key):
                out[key] = entry[key]
        return out

    primary_count = entry.get("primary_count", len(hits))
    hit_ceiling = primary_count if hits_at == 0 else len(hits)
    want_hits = max(0, min(limit, search.MAX_HITS, hit_ceiling - hits_at))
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
    raw_hits = got["hits"]
    ordered_hits, primary_count, collapsed_automated = _collapse_automated_hits(raw_hits)
    partial = got.get("partial") or search.unread_source(got)
    if (not partial and not got["failed"] and not got["rest"]
            and not (first.get("completeness") or {}).get("complete", True)):
        # every list read to its end; what the first page said it could not read (a leg
        # not searched) is said again
        reason = str((first.get("completeness") or {}).get("reason") or "")
        partial = reason if reason not in ("page_cap", "meaning_continue",
                                           "attachments_continue", "") else None
    entry = {"first": first, "hits": ordered_hits, "primary_count": primary_count,
             "collapsed_automated": collapsed_automated,
             "source_notes": list(got.get("source_notes") or ()),
             "lines": tables(raw_hits), "counts": counts(raw_hits),
             "gaps": got["gaps"], "failed": got["failed"], "rest": got["rest"],
             "widened": got["widened"], "timed_out_sources": got["timed_out_sources"],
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
