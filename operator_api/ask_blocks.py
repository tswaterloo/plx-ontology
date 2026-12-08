"""An answer's question back and its declared gap (Genie plan v2 item 3): the Ask's model
asks the person to pick a reading when the question can be read two ways that give
different answers, and says plainly when nothing it can read holds what was asked. Both
are the model's own judgement over the dictionary and the values it read (no word lists,
no per-question rules); the app only reads the two fenced blocks it was told to write:

    ```clarify
    {"question": "Which Croda account?", "options": ["Croda Inc (US)", "Croda Canada"]}
    ```

    ```gap
    {"missing": "freight cost per shipment", "would_live": "carrier invoices"}
    ```

``take`` removes every such block from the answer's text and returns what they hold. A
block that is not one JSON object of that shape (unknown keys, wrong types, too long, fewer
than 2 or more than 4 options) is removed and nothing is taken from it (fail closed: no
question asked back, no gap claimed on words the app could not read). Only the first
clarify block is used (one question at a time); every distinct gap is kept (no count of
its own, owner 12-08).

A third block lists what the person has to act on (or any list of messages and records found),
grouped by what is asked of them, each item with where it comes from and a link:

    ```items
    {"groups": [{"title": "Reply", "items": [{"source": "Mail", "who": "Dana Reyes",
      "when": "24 Nov, 9:12 AM", "ref": "graph-mail://r.abcdefghij", "text": "Asks for the
      revised ship date on PO100412."}]}]}
    ```

``take_items`` removes each such block and returns the groups; ``link_items`` gives every
item's ``ref`` (a short ref or a handle a result of this conversation showed) its source
label and the link that opens it (``/source?handle=``); a ref no result showed is never
linked (the item stays, with no link). A block that is not that JSON shape stays in the
text unchanged, so nothing is lost; no count or length is limited.

A gap goes into the answer's ``not_found`` (its outcome ``not_found`` when nothing else was
answered); the answer, as every answer, is kept in the reader's work log, which is the gap
log (``work_log.Notes.ask``): who asked what that no record holds, readable per reader."""
from __future__ import annotations

import json
import re
from typing import Any, Optional

MAX_QUESTION = 300
MAX_OPTION = 120
MAX_GAP = 300

_ITEMS = re.compile(r"```[ \t]*items[ \t]*\n(.*?)\n[ \t]*```[ \t]*\n?", re.S | re.I)
_BLOCK = re.compile(r"```[ \t]*(clarify|gap)[ \t]*\n(.*?)\n[ \t]*```[ \t]*\n?", re.S | re.I)

# the prompt offers the gap block only: a question back to the person is the tool
# ``plx.ask_person`` (``ask_person``: the run pauses and goes on from the answer); a clarify
# block a model still writes is read as before (``take``), never lost
PROMPT_LINE = (
    "- Something the records lack: one ```gap block per missing piece, ```gap "
    "{\"missing\":\"...\",\"would_live\":\"where it belongs or who can fill it in\"} ```.")


def _text(value: Any, most: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value if 0 < len(value) <= most else None


def _clarify(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict) or set(raw) - {"question", "options"}:
        return None
    question = _text(raw.get("question"), MAX_QUESTION)
    options = raw.get("options")
    if question is None or not isinstance(options, list) or not 2 <= len(options) <= 4:
        return None
    labels = [_text(o, MAX_OPTION) for o in options]
    if any(lab is None for lab in labels) or len(set(labels)) != len(labels):
        return None
    return {"question": question, "options": labels}


def _gap(raw: Any) -> Optional[dict[str, str]]:
    if not isinstance(raw, dict) or set(raw) - {"missing", "would_live"}:
        return None
    missing = _text(raw.get("missing"), MAX_GAP)
    where = raw.get("would_live")
    where = _text(where, MAX_GAP) if where is not None else "a source the Workbench does not read"
    if missing is None or where is None:
        return None
    return {"what": missing, "where_it_would_live": where}


# the choices an answer rests on (owner 12-08: with no fixed definitions the model makes its
# own, and the person needs to see them): one ```assumptions block, a JSON list of plain
# sentences, shown under the answer and with each chart's working
ASSUMPTIONS_LINE = (
    "- Assumptions: with no fixed definitions, the person needs to see the choices your "
    "answer rests on, in plain words: what a term was taken to mean and why, the period and "
    "time zone, what was included or left out, how currencies were handled, which source "
    "was trusted where sources disagreed, and what could not be verified. Write them as one "
    "```assumptions [\"...\", \"...\"] ``` block; the host shows them under the answer.")
_ASSUMPTIONS = re.compile(r"```[ \t]*assumptions[ \t]*\n(.*?)\n?[ \t]*```[ \t]*\n?",
                          re.S | re.I)


def take_assumptions(text: str) -> tuple[str, list[str]]:
    """(``text`` without its readable assumptions blocks, the assumptions they list, in
    order, each once). A block that is not a JSON list of text (or {"assumptions": [...]})
    stays in the text as written: never lost, never guessed at."""
    found: list[str] = []

    def one(match: "re.Match[str]") -> str:
        try:
            raw = json.loads(match.group(1))
        except ValueError:
            return match.group(0)
        if isinstance(raw, dict) and set(raw) == {"assumptions"}:
            raw = raw["assumptions"]
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            return match.group(0)
        for x in raw:
            x = " ".join(x.split())
            if x and x not in found:
                found.append(x)
        return ""
    return _ASSUMPTIONS.sub(one, text or "").strip(), found


def take(text: str) -> tuple[str, Optional[dict[str, Any]], list[dict[str, str]]]:
    """(``text`` without its clarify and gap blocks, the question asked back or None, the
    gaps declared)."""
    asked: Optional[dict[str, Any]] = None
    gaps: list[dict[str, str]] = []
    for match in _BLOCK.finditer(text or ""):
        try:
            raw = json.loads(match.group(2))
        except ValueError:
            continue
        if match.group(1).lower() == "clarify":
            asked = asked or _clarify(raw)
        else:
            got = _gap(raw)
            if got and got not in gaps:
                gaps.append(got)
    return _BLOCK.sub("", text or "").strip(), asked, gaps


# ---------------------------------------------------------------- the items block

ITEMS_LINE = (
    "- A list of things to act on: ```items {\"groups\":[{\"title\":\"...\",\"items\":"
    "[{\"source\":\"Mail\",\"who\":\"name\",\"when\":\"24 Nov, 9:12 AM\",\"ref\":\"<ref/handle>\","
    "\"text\":\"...\"}]}]} ``` (titles Decide, Reply, Follow up, Heads up).")

SOURCE_LABELS = {"graph-mail": "Mail", "teams-chat": "Teams", "teams-channel": "Teams",
                 "calendar-event": "Calendar", "meeting-transcript": "Meeting",
                 "sharepoint": "SharePoint", "sharepoint-list": "SharePoint list",
                 "original": "File"}


def _line(value: Any) -> Optional[str]:
    return " ".join(value.split()) if isinstance(value, str) and value.strip() else None


# Where an items block stood in the answer's text: the app prints the block's groups there
# (live 12-08: "These need you first:" followed by nothing, the items printed under the whole
# answer). No digits, so no figure check ever reads it.
ITEMS_MARK = "[[items]]"


def take_items(text: str) -> tuple[str, list[dict[str, Any]]]:
    """(``text`` with each readable items block replaced by ``ITEMS_MARK`` on a line of its
    own, their groups in order, each with ``at``: the number of the mark it stands at). A
    block that is not JSON of the shape stays in the text."""
    groups: list[dict[str, Any]] = []
    marks = [0]

    def one(match: "re.Match[str]") -> str:
        try:
            raw = json.loads(match.group(1))
        except ValueError:
            return match.group(0)
        got = raw.get("groups") if isinstance(raw, dict) else None
        if not isinstance(got, list) or not got:
            return match.group(0)
        out = []
        for g in got:
            items = g.get("items") if isinstance(g, dict) else None
            if not isinstance(items, list):
                return match.group(0)
            rows = []
            for i in items:
                what = _line(i.get("text")) if isinstance(i, dict) else None
                if what is None:
                    return match.group(0)
                rows.append({k: _line(i.get(k)) for k in ("source", "who", "when", "ref")}
                            | {"text": what})
            out.append({"title": _line(g.get("title")) or "", "items": rows,
                        "at": marks[0]})
        groups.extend(out)
        marks[0] += 1
        return "\n\n" + ITEMS_MARK + "\n\n"

    out = _ITEMS.sub(one, text or "")
    if marks[0]:   # the mark on a line of its own, one blank line either side
        out = re.sub(r"\s*\n" + re.escape(ITEMS_MARK) + r"\n\s*", "\n\n" + ITEMS_MARK + "\n\n",
                     "\n" + out + "\n")
    return out.strip(), groups


def link_items(groups: list[dict[str, Any]], events: Any) -> list[dict[str, Any]]:
    """``groups`` with each item's ``open_url`` and source label, from the handles the
    conversation's own results showed (a short ref is the handle its result showed it
    for). Nothing is guessed: a ref no result showed gets no link, and the item keeps the
    source the answer named."""
    from urllib.parse import quote
    from operating import open_refs
    text = " ".join(json.dumps(e.get("result"), default=str) for e in events
                    if isinstance(e, dict) and e.get("type") == "tool_call"
                    and not e.get("is_error"))
    refs: dict[str, str] = {}
    open_refs.learn(text, refs)
    shown = set(open_refs._IN_TEXT.findall(text))
    out = []
    for g in groups:
        rows = []
        for i in g["items"]:
            ref = i.get("ref")
            handle = refs.get(ref) if ref in refs else ref if ref in shown else None
            row = {k: v for k, v in i.items() if k != "ref" and v}
            if handle:
                row["open_url"] = f"/source?handle={quote(handle, safe='')}"
                label = SOURCE_LABELS.get(handle.split("://", 1)[0])
                if label:
                    row["source"] = label
            rows.append(row)
        out.append({"title": g["title"], "items": rows,
                    **({"at": g["at"]} if isinstance(g.get("at"), int) else {})})
    return out
