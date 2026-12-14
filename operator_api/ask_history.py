"""Answer memory: ``plx.history`` finds earlier answers to questions like this one, so the
Ask can see what was said before, when, and from which queries (12-08: November revenue was
answered at CA$818k with no sign that the same question had been answered at a figure about
a quarter higher, nor that it had swung from "+9% on October" to "-37%").

It is a source the session reads when it wants to, like the data notebook: the prompt says
it exists (``PROMPT_LINE``); nothing here tells the model what to do with what it finds.

**Where earlier answers are.** The work log keeps every Ask answer a person was shown, with
its question, text, the figures the host worked out (``working``) and the query results it
read (``cited``) (``work_log.WorkLog.asks_matching``); a saved-question tile keeps its pinned
answer (``operating.saved_tiles.TileStore.pinned``). The answer cache holds no more than
these: the same runs, in memory for a day, without their question or date, so it is not
read here (a second copy of the same answers).

**Who reads what** (fail closed, conservative identity):

* a person reads their own earlier answers; the owner (full read, ``feedback.owner_open``)
  reads everyone's, each said with who asked it;
* every answer is decided for the reader now by the one decision a reopened chat turn uses
  (``ask_reopen.withheld_now``): a source it cites that is closed to them, a query result
  that reads differently under their access now, or anything undecidable withholds it, and
  the result counts what was withheld and says why, never silently;
* the people exclusion is applied to the log's rows (``asks_matching``) and to every text
  shown (``feedback.clean``); when it cannot be decided nothing is shown and that is said;
* a session that is not the person's own (viewing as someone, the Ask canary) reads none:
  those answers are another person's history.

**Matching.** Every earlier answer any word of ``query`` appears in (its question or its
answer), most words first, then newest; no query: every one. Nothing is left out for its
rank: the result is paged (``offset``; ``next_offset`` until the last page), so every match
can be read.

Evidence: isolated-fixture (``operator_api/tests/test_ask_history.py``).
"""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from operating.agent_session import LocalTool

from . import feedback as fb

LOG = logging.getLogger("operator_api.ask_history")

NAME = "plx.history"
# entries per page (every match is reachable through ``next_offset``)
PAGE = 8

PROMPT_LINE = ("plx.history finds earlier answers to questions like this one (the person's "
               "chats and saved tiles; the owner's: everyone's), each with when it was asked, "
               "what it said, the figures worked out and the queries behind them.")

# what an earlier answer is, said with every page of them (live 12-14: two late-orders runs
# opened "I'm re-running yesterday's check" and ran only that answer's query again): a
# dated finding of the reads it made, never the way to answer now
WHAT_THESE_ARE = ("Each earlier answer is what its own reads found when it was asked, from "
                  "the tables and files those queries read; it says nothing of what they did "
                  "not read, and the data may have changed since.")

SPEC = {
    "name": NAME,
    "description": (
        "Earlier answers to questions like this one: every earlier Ask answer and saved-tile "
        "answer this person may see now whose question or answer holds any word of query "
        "(no query: all), most words first, then newest. Each: its id, when it was asked and "
        "by whom, the question, the answer as shown, the queries it read with their as-of "
        "times, its own check if it made one, and how many figures the host worked out for "
        "it; {id} opens that one answer with every figure (expression = value, from what). "
        "Paged: pass next_offset as offset for more."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {"query": {"type": "string"},
                       "offset": {"type": "integer", "minimum": 0},
                       "id": {"type": "string"}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}


def not_own(reader: Any) -> bool:
    """A session that is not the person's own (viewing as someone, the Ask canary)."""
    session = getattr(reader, "session", None)
    return bool(getattr(session, "view_as", False) or getattr(session, "canary", False))


def _words(query: Any) -> list[str]:
    return list(dict.fromkeys(w for w in str(query or "").casefold().split() if w))


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, (int, float)) and math.isfinite(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z")
    return str(value) if value else None


def _candidates(backend: Any, reader: Any, whole: bool, words: Sequence[str],
                unread: list[str]) -> Optional[list[dict[str, Any]]]:
    """Every earlier answer of the reader's (everyone's when ``whole``) that a word matches,
    as {source, at, by, question, answer}; None when the people exclusion cannot decide.
    A store this server does not keep is named in ``unread`` (said, never silent)."""
    out: list[dict[str, Any]] = []
    key = getattr(reader, "key", None)
    log = getattr(backend, "work_log", None)
    if log is not None:
        rows = log.asks_matching(None if whole else key, words)
        if rows is None:
            return None
        for row in rows:
            try:
                answer = json.loads(row["detail"] or "null")
            except ValueError:
                LOG.warning(json.dumps({"ask_history_unreadable_row": True}))
                continue
            if not isinstance(answer, dict) or answer.get("_kept") == "none":
                continue
            out.append({"source": "chat", "at": row["at"],
                        "by": None if row["reader"] == key else (row["reader_name"]
                                                               or fb.COLLEAGUE),
                        "question": str(answer.get("question") or row["title"] or ""),
                        "answer": answer})
    else:
        unread.append("chats: this server keeps no work log")
    data_dir = getattr(backend, "data_dir", None)
    if data_dir is None:
        unread.append("saved tiles: this server keeps no tile store")
    else:
        from operating.saved_tiles import TileStore
        for row in TileStore(data_dir).pinned(None if whole else key):
            answer = row.get("answer")
            if not isinstance(answer, dict):
                continue
            # the door the tile was answered under, so it is decided as a kept chat turn is
            answer = {**answer, "_door_mark": row.get("door_mark")}
            out.append({"source": "tile", "at": _iso(row.get("asked_at")),
                        "by": None if row.get("reader") == key else fb.COLLEAGUE,
                        "question": str(row.get("question") or answer.get("question") or ""),
                        "answer": answer})
    return out


def _hits(entry: Mapping[str, Any], words: Sequence[str]) -> int:
    hay = (entry["question"] + " " + str(entry["answer"].get("direct_answer") or "")).casefold()
    return sum(1 for w in words if w in hay)


def _shown(entry: Mapping[str, Any], guard: Any, rechecked: bool, whole: bool = False
           ) -> dict[str, Any]:
    """One earlier answer as the session reads it: every text through the exclusion. The
    figures the host worked out for it can run to thousands of lines (every printed cell of a
    table, 12-08: up to 53k characters for one answer), so a page counts them and ``id``
    opens that one answer with all of them (``whole``)."""
    answer = entry["answer"]

    def said(text: Any) -> Optional[str]:
        return fb.clean(text, guard, 10 ** 9) if isinstance(text, str) else None
    queries = [{"about": said(c.get("about")), "query": said(c.get("query")),
                "rows": c.get("records"), "as_of": c.get("as_of")}
               for c in answer.get("cited") or () if isinstance(c, Mapping)]
    checked = answer.get("checked") if isinstance(answer.get("checked"), Mapping) else None
    figures = [said(w) for w in answer.get("working") or () if isinstance(w, str)]
    out = {"id": str(answer.get("answer_id") or ""), "source": entry["source"],
           "asked_at": entry["at"],
           "asked_by": "this person" if entry["by"] is None else said(entry["by"]),
           "question": said(entry["question"]) or "",
           "answer": said(answer.get("direct_answer")) or "",
           "outcome": answer.get("outcome"),
           "data_as_of": (answer.get("freshness") or {}).get("as_of")
           if isinstance(answer.get("freshness"), Mapping) else None,
           "queries": queries}
    if answer.get("_untrusted_by"):
        # the session that answered read outside text: reading it taints this one too
        from operating import taint
        out[taint.CARRIED] = [str(s) for s in answer["_untrusted_by"]]
    if whole:
        out["figures"] = figures
    else:
        out["figures_worked_out"] = len(figures)
    if checked:
        out["checked"] = {k: said(v) if isinstance(v, str) else v
                          for k, v in checked.items() if k != "before"}
    if rechecked:
        out["rechecked"] = "its query results were read again under this person's access now"
    return out


def earlier(backend: Any, reader: Any, query: Any = None, offset: Any = 0,
            answer_id: Any = None) -> dict[str, Any]:
    """The earlier answers ``reader`` may see now that match ``query``: one page of them
    (``PAGE``), how many matched, how many were withheld and why, and ``next_offset``.
    ``answer_id``: that one earlier answer whole, with every figure worked out for it."""
    if not_own(reader):
        return {"ok": False, "error": "not_own_session",
                "message": "this session reads as someone else; their earlier answers are "
                           "their own, so none are read here"}
    try:
        start = int(offset or 0)
    except (TypeError, ValueError):
        return {"ok": False, "error": "refused", "message": "offset: a whole number from 0"}
    if start < 0:
        return {"ok": False, "error": "refused", "message": "offset: a whole number from 0"}
    guard = fb.exclusion()
    if guard is None or getattr(guard, "unavailable", "absent"):
        return {"ok": False, "error": "undecided",
                "message": "who may be named cannot be decided just now, so no earlier "
                           "answer is shown"}
    words = [] if answer_id else _words(query)
    whole = fb.owner_open(getattr(reader, "session", None))
    unread: list[str] = []
    found = _candidates(backend, reader, whole, words, unread)
    if found is None:
        return {"ok": False, "error": "undecided",
                "message": "who may be named cannot be decided just now, so no earlier "
                           "answer is shown"}
    if answer_id:
        found = [e for e in found if str(e["answer"].get("answer_id") or "") == str(answer_id)]
    # newest first, then (a stable sort) most words first
    found.sort(key=lambda e: str(e["at"] or ""), reverse=True)
    if words:
        hits = {id(e): _hits(e, words) for e in found}
        found = sorted((e for e in found if hits[id(e)]), key=lambda e: -hits[id(e)])
    from . import ask_reopen
    budget = ask_reopen.Budget(math.inf)   # each re-read keeps its own per-read limit
    page: list[dict[str, Any]] = []
    withheld: dict[str, int] = {}
    shown = 0   # matches this reader may see, counted up to the end of this page
    at = 0
    while at < len(found) and len(page) < PAGE:
        entry = found[at]
        at += 1
        again: list[str] = []
        why = ask_reopen.withheld_now(backend, reader, entry["answer"], budget=budget,
                                      rechecked=again)
        if why:
            withheld[ask_reopen.reason(why)] = withheld.get(ask_reopen.reason(why), 0) + 1
            continue
        if shown >= start:
            page.append(_shown(entry, guard, bool(again), whole=bool(answer_id)))
        shown += 1
    more = at < len(found)
    return {"ok": True, "query": str(query or ""), "offset": start,
            "what_these_are": WHAT_THESE_ARE, "earlier": page, "matched": len(found),
            "withheld": [{"why": k, "count": v} for k, v in withheld.items()],
            "next_offset": shown if more else None,
            "not_read": unread,
            "note": None if page or not found else
            "earlier answers matched, none of them on this page may be shown to this person"}


def tool(backend: Any, reader: Any) -> LocalTool:
    """``plx.history`` bound to one reader (``simple_ask.ask_tools``)."""
    def call(args: Mapping[str, Any]) -> Any:
        args = args if isinstance(args, Mapping) else {}
        extra = sorted(set(args) - {"query", "offset", "id"})
        if extra:
            return {"ok": False, "error": "refused",
                    "message": "unknown argument(s): " + ", ".join(map(str, extra))}
        return earlier(backend, reader, args.get("query"), args.get("offset") or 0,
                       answer_id=args.get("id"))
    return LocalTool(spec=SPEC, call=call)


__all__ = ["NAME", "PAGE", "PROMPT_LINE", "SPEC", "earlier", "not_own", "tool"]
