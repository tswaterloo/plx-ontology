"""What the model is shown of a read tool's result (12-03: one Ask's context grew 28k ->
467k tokens over 17 turns, mostly plx.search hits and plx.sql mail bodies, and every later
turn re-read all of it: turns at 125k+ tokens took ~27 s each).

The session's tool gate (``agent_session.serve_gate``) passes every tool result through
``ModelView.shown`` just before it goes to the model's client. The model gets a compact
copy; the gate keeps the whole result under a short id, and the session's run gets it back
(``restore``), so every reader of the run (the answer's cited tables, its evidence, state
cards, the checks) reads the result exactly as the tool returned it: citations and chain
of custody are unchanged. Nothing is dropped from what the model can reach: every cut says
so in the result (``SHORTENED``) with the call that reads the whole, and a row or a hit is
never removed, only its long text shortened.

The rules are structural, never about meaning:

Only ``READ_ON``'s tools (``plx.sql``, ``plx.search``) are touched; every other tool's
result (the answer gate's, ``plx.open``, local tools) reaches the model as the host sent it.

* an ``untrusted_text`` envelope's ``origin`` that only repeats the handle of the item it
  sits in (a hit's own citation, a row's own handle) or names the tool itself
  (``workbench://<tool>``) is left out: the item already says it (a mail hit carried its
  160-character handle four times);
* a long text inside a list item, where a whole read exists (``READ_ON``: a ``plx.sql``
  cell reads whole with ``page``/``offset``/``column``; a ``plx.search`` hit with
  ``plx.open`` on its citation), is shown as its first ``EXCERPT_CHARS`` characters, its
  long links written as ``<scheme://host/…>``, with ``chars`` (its whole length);
* a ``plx.search`` hit this session's model was already shown with the same text is shown
  as its citation, ref, title and date with ``shown_before``.

A whole read (``plx.open``, ``plx.read_document``, a ``plx.sql`` cell read) is never cut:
it is the read these notes point to.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
from collections import OrderedDict
from typing import Any, Mapping, Optional

# what one long text in a list item shows the model (a hit's snippet, a row's text cell);
# the whole is one call away (``READ_ON``)
EXCERPT_CHARS = 400
# a link longer than this inside a shortened text is written as its scheme and host
LONG_LINK = 60
# whole results a session keeps for ``restore`` (the oldest go first); a result no longer
# kept is restored as the model saw it, said in the run (``RESTORE_MISSED``)
KEPT_MOST = 2000
SHORTENED = "shortened"   # the note a shortened result carries (its id, what, how)
RESTORE_MISSED = "model_view_not_restored"

# a shell command's reads come back to the run whole (``ask_shell.SQL_RESULTS_KEY``, their
# rows already in its output): the model is shown the command's result without them
SHELL_TOOL = "plx.shell"
SHELL_HOW = "its reads' results are kept for the answer's references and sources"
# the tools whose list items have a whole read, and the call that reads it
READ_ON: dict[str, str] = {
    "plx.sql": ('a cell shows its first {n} characters when longer ("chars" is its whole '
                'length): {{"page": "<result>", "offset": <row>, "column": "<column>"}} '
                'reads it whole'),
    "plx.search": ("a snippet shows its first {n} characters when longer (\"chars\" is its "
                   "whole length); plx.open on the hit's ref or citation reads it whole. A hit "
                   "marked shown_before was shown with the same text earlier in this session"),
}
# the list of items in each tool's result, and in each item, its texts that may be shortened
_ITEMS: dict[str, tuple[str, tuple[str, ...]]] = {
    "plx.sql": ("rows", ("cells",)),
    "plx.search": ("documents", ("snippet", "title")),
}
_HIT_KEEP = ("citation", "ref", "kind", "title", "date")   # a shown_before hit
_LINK = re.compile(r"\b([a-z][a-z0-9+.-]{1,20})://([^\s/<>\"')\]]+)[^\s<>\"')\]]*",
                   re.IGNORECASE)


def short_links(text: str) -> str:
    """``text`` with each link longer than ``LONG_LINK`` written as ``scheme://host/…``."""
    def one(m: "re.Match[str]") -> str:
        whole = m.group(0)
        return whole if len(whole) <= LONG_LINK else f"{m.group(1)}://{m.group(2)}/…"
    return _LINK.sub(one, text)


def excerpt(text: str, most: int = EXCERPT_CHARS) -> Optional[str]:
    """The excerpt of ``text`` shown in place of it (links shortened, then its first
    ``most`` characters, ended on a word when one ends near), or None when ``text`` is shown
    whole (it fits as it is)."""
    if len(text) <= most:
        return None
    shown = short_links(text)
    if len(shown) <= most:
        return shown
    cut = shown[:most]
    space = cut.rfind(" ")
    return cut[:space] if space >= most * 3 // 4 else cut


def _own_handles(item: Mapping[str, Any], tool: str) -> set[str]:
    own = {f"workbench://{tool}"}
    for key in ("citation", "handle", "cite"):
        value = item.get(key)
        if isinstance(value, Mapping):
            value = value.get("untrusted_text")
        if isinstance(value, str):
            own.add(value)
    return own


def _without_own_origin(value: Any, own: set[str]) -> Any:
    """``value`` with every envelope's ``origin`` naming only one of ``own`` left out."""
    if isinstance(value, list):
        return [_without_own_origin(v, own) for v in value]
    if not isinstance(value, dict):
        return value
    out = {k: _without_own_origin(v, own) for k, v in value.items()}
    origin = value.get("origin")
    if "untrusted_text" in value and isinstance(origin, Mapping) \
            and set(origin) == {"citation"} and origin.get("citation") in own:
        out.pop("origin", None)
    return out


def _cut_text(value: Any) -> tuple[Any, int]:
    """``value`` (an envelope, a list of cells, or anything else) with each long text
    envelope shortened (``excerpt``); and how many were."""
    if isinstance(value, list):
        got = [_cut_text(v) for v in value]
        return [g for g, _ in got], sum(n for _, n in got)
    if isinstance(value, dict) and isinstance(value.get("untrusted_text"), str):
        text = value["untrusted_text"]
        shown = excerpt(text)
        if shown is None:
            return value, 0
        whole = value.get("chars") if isinstance(value.get("chars"), int) else len(text)
        return {**value, "untrusted_text": shown, "truncated": True, "chars": whole}, 1
    return value, 0


def _seen_key(hit: Mapping[str, Any]) -> Optional[str]:
    cite = hit.get("citation")
    if not isinstance(cite, str) or not cite:
        return None
    body = json.dumps([hit.get("title"), hit.get("snippet")], sort_keys=True, default=str)
    return cite + "\n" + hashlib.sha256(body.encode("utf-8")).hexdigest()


class ModelView:
    """One session's model view: the whole results kept for ``restore`` and the hits its
    model was shown. Thread-safe (the gate answers calls at once)."""

    def __init__(self, most: int = KEPT_MOST) -> None:
        self._lock = threading.Lock()
        self.whole: "OrderedDict[str, Any]" = OrderedDict()
        self._seen: set[str] = set()
        self._n = 0
        self.most = most
        # every result the model was shown through ``result``: how many, how many shortened,
        # and their characters whole and as shown (the run's usage carries them: ``stats``)
        self.counts = {"results": 0, "shortened": 0, "whole_chars": 0, "shown_chars": 0}

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self.counts)

    def _count(self, whole: int, shown: int, changed: bool) -> None:
        with self._lock:
            self.counts["results"] += 1
            self.counts["shortened"] += int(changed)
            self.counts["whole_chars"] += whole
            self.counts["shown_chars"] += shown

    def value(self, tool: str, value: Any) -> Any:
        """``value`` (one result of ``tool``, as the host sent it) as the model is shown it;
        ``value`` itself when nothing in it is shortened."""
        if tool == SHELL_TOOL and isinstance(value, dict):
            return self._shell(value)
        if tool not in READ_ON or not isinstance(value, dict) or "error" in value \
                or value.get("ok") is False:
            return value   # only the read tools that have a whole read are ever touched
        items_key, texts = _ITEMS[tool]
        out = dict(value)
        cut = before = 0
        changed = False
        # every list of items: their envelopes lose an origin they repeat
        for key, items in value.items():
            if isinstance(items, list) and items and all(isinstance(i, dict) for i in items):
                slim = [_without_own_origin(i, _own_handles(i, tool)) for i in items]
                if slim != items:
                    out[key], changed = slim, True
        if isinstance(out.get("result"), dict) or isinstance(out.get("cite"), dict):
            slim_top = _without_own_origin(out, {f"workbench://{tool}"})
            if slim_top != out:
                out, changed = slim_top, True
        if items_key is not None and isinstance(out.get(items_key), list):
            shown = []
            for i, item in enumerate(out[items_key]):
                if not isinstance(item, dict):
                    shown.append(item)
                    continue
                if tool == "plx.search":
                    whole_item = value[items_key][i]
                    key = _seen_key(whole_item if isinstance(whole_item, dict) else item)
                    with self._lock:
                        again = key is not None and key in self._seen
                        if key is not None:
                            self._seen.add(key)
                    if again:
                        shown.append({**{k: item[k] for k in _HIT_KEEP if k in item},
                                      "shown_before": True})
                        before += 1
                        continue
                new = dict(item)
                for field in texts:
                    if field in new:
                        new[field], n = _cut_text(new[field])
                        cut += n
                shown.append(new)
            if cut or before:
                out[items_key], changed = shown, True
        if not changed:
            return value
        # ANY change (an origin left out too) is kept whole under the note's id, so the run
        # gets back exactly what the tool returned (``restore``): never a changed value
        # without a way back
        with self._lock:
            self._n += 1
            ident = f"v{self._n}"
            self.whole[ident] = value
            while len(self.whole) > self.most:
                self.whole.popitem(last=False)
        note: dict[str, Any] = {"id": ident, "how": READ_ON[tool].format(n=EXCERPT_CHARS)}
        if cut:
            note["texts"] = cut
        if before:
            note["shown_before"] = before
        out[SHORTENED] = note
        return out

    def _shell(self, value: dict) -> Any:
        """A plx.shell result without its reads' whole results (``ask_shell.
        SQL_RESULTS_KEY``: the rows its output already printed), kept whole for the run."""
        from operating.ask_shell import SQL_RESULTS_KEY
        if SQL_RESULTS_KEY not in value:
            return value
        out = {k: v for k, v in value.items() if k != SQL_RESULTS_KEY}
        with self._lock:
            self._n += 1
            ident = f"v{self._n}"
            self.whole[ident] = value
            while len(self.whole) > self.most:
                self.whole.popitem(last=False)
        out[SHORTENED] = {"id": ident, "how": SHELL_HOW}
        return out

    def result(self, tool: str, result: Any) -> Any:
        """One MCP ``tools/call`` result (``content`` text and ``structuredContent``) as the
        model is shown it; an error, or a result that is no JSON object, as it is."""
        if not isinstance(result, Mapping) or result.get("isError"):
            return result
        content = result.get("content")
        if not isinstance(content, list) or not content or not isinstance(content[0], Mapping) \
                or content[0].get("type") != "text":
            return result
        whole_text = str(content[0].get("text") or "")
        try:
            value = json.loads(whole_text)
        except ValueError:
            self._count(len(whole_text), len(whole_text), False)
            return result
        shown = self.value(tool, value)
        if shown is value:
            self._count(len(whole_text), len(whole_text), False)
            return result
        text = json.dumps(shown, ensure_ascii=False, separators=(",", ":"))
        self._count(len(whole_text), len(text), True)
        out = {**result, "content": [{**content[0], "text": text}, *content[1:]]}
        if "structuredContent" in result:
            out["structuredContent"] = shown
        return out


def restore(events: list[dict[str, Any]], whole: Mapping[str, Any],
            bounded: Any = None) -> int:
    """Each event's result the model was shown shortened, back as the tool returned it
    (``bounded``: the run's own bound of a kept result); returns how many were not kept
    any more (each then says so: ``RESTORE_MISSED``)."""
    missed = 0
    for event in events:
        result = event.get("result")
        note = result.get(SHORTENED) if isinstance(result, dict) else None
        if not isinstance(note, Mapping):
            continue
        got = whole.get(str(note.get("id")))
        if got is None:
            event[RESTORE_MISSED] = True
            missed += 1
            continue
        got = copy.deepcopy(got)
        event["result"] = bounded(got) if bounded is not None else got
    return missed
