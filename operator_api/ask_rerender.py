"""A kept Ask answer printed again by the current host code when it is reopened.

An answer is kept (the work log's ``detail``) as it was printed when it was given: its
``direct_answer`` holds the host rendering of that day, defects included. Beside it is now
kept what that rendering was made from (``_raw``, a JSON text, so no reader of the answer's
parts walks into it): the answer's text before the host printed its references (``text``:
the model's reply with its ledger taken out by ``ask_ledger.take`` and its chart, clarify,
gap and items blocks taken out, as ``simple_ask.run`` renders it into the direct answer), the
day it was printed on (``today``: ``days(..., today)`` reads it), the ``plx.sql`` results its
references name as the session got them (``results``: only the parts ``ask_refs.results``
reads; the rows are the values the answer was given from) and which of the answer's printed
blocks (``AnswerPayload.blocks``) each table or record card reference printed (``blocks``).

Reopening (``reopened``, from ``kept_turns`` once the reopen path has opened the turn for the
reader) prints the text again with ``ask_refs.render``, the live answer's one renderer, from
those kept results: no query is run, so no number moves. A table of rows all held is printed
by the current ``ask_show.Blocks``; a table that was read again and a record card are printed
from the block the answer kept (``ask_show.markdown``), never read again. An answer kept
without ``_raw`` (every one kept before this) shows its old print; so does one whose
re-render raises or names a reference that does not resolve (logged, counts only).

Untrusted cell text reaches the raw text only through references, but the raw text is
internal all the same: it is never shown, given to a model, kept in memory or read as
history; only what ``ask_refs.render`` prints from it is, in ``direct_answer``, where the
placeholder discipline (``ask_show.placeholders``) reads it as it reads a live answer.

The record waits here by ``answer_id`` from where the answer is made
(``simple_ask.answer_payload``) to where it is kept (the ask route), as ``answer_cost``'s
figures do; it is kept only when printing it again gives the answer's ``direct_answer``
exactly (``checked``), so a reopen differs from the old print only where the host code did."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
from collections import OrderedDict
from typing import Any, Mapping, Optional, Sequence

from . import ask_refs, ask_show
from .ask_refs import RefError

LOG = logging.getLogger("operator_api.ask_rerender")

KEY = "_raw"                 # the kept answer's field holding the record (JSON text)
VERSION = 1
# records waiting for their route: taken within the answer's own request, so a few in flight;
# one past this is dropped oldest first (that answer reopens with its old print), logged
WAITING = 64
_held: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_lock = threading.Lock()

# what ``ask_refs.results`` reads of a ``plx.sql`` call: its arguments' statement and the
# measure arguments that decide a one-row aggregate (``one_aggregate_row``), and its result
_ARGS = ("sql", "by", "compare", "why", "unusual", "forecast")
_RESULT = ("result", "columns", "profile", "excluded", "withheld", "partial", "views", "rows")


def _key(key: Sequence[Any]) -> str:
    """A block reference's key (``ask_refs.BlockRef.key``) as text; a table's column formats
    (``| money``, ``| N``) only when it has some, so an answer kept before them keeps its key."""
    kind, rid, row, sel, columns, *rest = key
    formats = rest[0] if rest else ()
    return json.dumps([kind, rid, row, [list(p) for p in sel] if sel else None,
                       list(columns), *([[list(f) for f in formats]] if formats else [])],
                      ensure_ascii=False)


def raw(text: str, today: dt.date, shower: ask_show.Blocks,
        shown: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """What the live render of ``text`` on ``today`` was made from, but its results: each
    block reference's key and the index of the block it printed in ``shown`` (the render's
    ``blocks``; a block printed only in another render of the turn is not listed)."""
    at = {id(b): n for n, b in enumerate(shown)}
    blocks = {_key(key): at[id(payload)] for key, payload in shower.printed().items()
              if id(payload) in at}
    return {"v": VERSION, "text": text, "today": today.isoformat(), "blocks": blocks}


def record(made: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``made`` (``raw``) with the ``plx.sql`` results its text names (``results``): every
    result whose id starts with an ``sql://`` id or prefix of the text, so a prefix resolves
    against them as it did against all the session's; each call kept with only what
    ``ask_refs.results`` reads. A ``doc://`` table is not kept: a reference to one does not
    resolve on reopen, and the answer shows its old print."""
    named = [r for r in re.findall(ask_refs._RID, str(made.get("text") or ""))
             if r.startswith("sql://")]
    kept = []
    for event in events:
        if event.get("type") != "tool_call" or event.get("is_error") \
                or str(event.get("name") or "") != ask_refs.SQL_TOOL:
            continue
        got = ask_refs._parsed(event.get("result"))
        if not isinstance(got, Mapping) or not isinstance(got.get("result"), str) \
                or got.get("error") or not any(got["result"].startswith(n) for n in named):
            continue
        args = ask_refs._event_args(event)
        result = {k: got[k] for k in _RESULT if k in got}
        measure = got.get("measure")
        if isinstance(measure, Mapping):
            result["measure"] = {"sql": measure["sql"]} if "sql" in measure else {}
        kept.append({"type": "tool_call", "name": ask_refs.SQL_TOOL,
                     "arguments": {k: args[k] for k in _ARGS if k in args}, "result": result})
    return {**made, "results": kept}


class KeptBlocks(ask_show.Blocks):
    """The block printer of a kept answer's re-render: reads nothing (no backend, no reader:
    ``refusal`` always says why). A table of rows all held is printed by ``Blocks`` from the
    kept rows; any other block from the block the answer printed (``ask_show.markdown``); a
    block the answer did not print is a reference that does not resolve."""

    def __init__(self, at: Mapping[str, Any], blocks: Sequence[Any]) -> None:
        super().__init__()
        self._at, self._blocks = at, blocks

    def render(self, blk: ask_refs.BlockRef) -> tuple[str, dict[str, Any]]:
        if blk.kind == "table" and blk.res.held_all():
            return super().render(blk)
        n = self._at.get(_key(blk.key))
        if not isinstance(n, int) or not 0 <= n < len(self._blocks) \
                or not isinstance(self._blocks[n], Mapping):
            raise RefError("this block was not kept with the answer")
        payload = dict(self._blocks[n])
        if (payload.get("kind"), payload.get("result")) != (blk.kind, blk.rid):
            raise RefError("the block kept with the answer is another")
        return ask_show.markdown(payload), payload


def printed(kept: Mapping[str, Any], blocks: Sequence[Any]) -> tuple[str, list[str]]:
    """(the direct answer printed again from ``kept`` (``record``) and the answer's kept
    ``blocks``, the references that did not resolve): ``ask_refs.render`` as the live answer
    runs it, on the day it was printed, its text stripped as the payload's is."""
    if kept.get("v") != VERSION:
        raise ValueError("unknown record version")
    got = ask_refs.render(str(kept["text"]), list(kept.get("results") or ()),
                          today=dt.date.fromisoformat(str(kept["today"])),
                          blocks=KeptBlocks(kept.get("blocks") or {}, list(blocks or ())))
    return got.text.strip(), list(got.bad)


# ------------------------------------------------------------------ from answer to keeping

def note(answer_id: str, kept: Mapping[str, Any]) -> None:
    with _lock:
        _held[answer_id] = dict(kept)
        while len(_held) > WAITING:
            _held.popitem(last=False)
            LOG.warning(json.dumps({"ask_rerender": "dropped", "waiting": WAITING}))


def take(answer_id: Any) -> Optional[dict[str, Any]]:
    with _lock:
        return _held.pop(str(answer_id or ""), None)


def checked(kept: Optional[Mapping[str, Any]], answer: Any) -> Optional[str]:
    """``kept`` as the JSON text to keep with ``answer`` (the payload as it is kept), or None
    when there is none or it does not print the answer's ``direct_answer`` again exactly (a
    step after the render changed the text: it is not kept, so the answer reopens as printed)."""
    if not kept:
        return None
    try:
        text = json.dumps(kept, ensure_ascii=False)
        blocks = [b.model_dump(mode="json") if hasattr(b, "model_dump") else b
                  for b in getattr(answer, "blocks", None) or ()]
        again, bad = printed(json.loads(text), blocks)
    except Exception as error:  # noqa: BLE001 - not kept, logged; never fails the answer
        LOG.warning(json.dumps({"ask_rerender": "not_kept", "why": type(error).__name__}))
        return None
    if bad or again != str(getattr(answer, "direct_answer", "") or ""):
        LOG.info(json.dumps({"ask_rerender": "not_kept",
                             "why": "unresolved" if bad else "differs"}))
        return None
    return text


# ------------------------------------------------------------------ reopening

def reopened(answer: dict[str, Any]) -> None:
    """``answer`` (a kept turn the reopen path opened for its reader), in place: its
    ``direct_answer`` printed again from what it kept (``printed``) when it kept that; else,
    or when that raises or names a reference that does not resolve, as it was printed (logged).
    The kept record is taken out either way: it is never shown."""
    got = answer.pop(KEY, None)
    if not isinstance(got, str) or not got:
        return
    try:
        text, bad = printed(json.loads(got), answer.get("blocks") or ())
    except Exception as error:  # noqa: BLE001 - the old print stays; never fails the reopen
        LOG.warning(json.dumps({"ask_rerender": "fallback", "why": type(error).__name__}))
        return
    if bad or not text:
        LOG.warning(json.dumps({"ask_rerender": "fallback", "why": "unresolved",
                                "references": len(bad)}))
        return
    answer["direct_answer"] = text
