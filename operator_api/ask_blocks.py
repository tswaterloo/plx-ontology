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

A gap goes into the answer's ``not_found``, the model's own list of what it could not find;
it never decides the answer's outcome (owner 12-08: no classifier). The answer, as every
answer, is kept in the reader's work log, which is the gap log (``work_log.Notes.ask``): who
asked what that no record holds, readable per reader."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Mapping, Optional

MAX_QUESTION = MAX_OPTION = MAX_GAP = 20000  # abuse guard: over it the block is refused, never cut

_ITEMS = re.compile(r"```[ \t]*items\b[ \t]*\n?(.*?)\n?[ \t]*```[ \t]*\n?", re.S | re.I)
_BLOCK = re.compile(r"```[ \t]*(clarify|gap)\b[ \t]*\n?(.*?)\n?[ \t]*```[ \t]*\n?", re.S | re.I)

# the prompt offers the gap block only: a question back to the person is the tool
# ``plx.ask_person`` (``ask_person``: the run pauses and goes on from the answer); a clarify
# block a model still writes is read as before (``take``), never lost
PROMPT_LINE = (
    "- Something the records lack: one ```gap block per missing piece, ```gap "
    "{\"missing\":\"...\",\"would_live\":\"where it belongs or who can fill it in\"} ```. "
    "The person reads each, under one \"Not on record\" label, as your two phrases and "
    "nothing else: \"<missing>: <would_live>.\". Write each as a short plain phrase in their "
    "words that reads on its own, no brackets, codes or field names "
    "(e.g. missing \"the customer's billing address and contact\", would_live \"its "
    "Sage customer card; sales or AR can fill it in\").")


TOO_LONG_NOTE = "This part was too long to show"


def _over(value: Any, most: int) -> bool:
    """Whether ``value`` is text over the abuse guard (logged, so a refusal is never silent)."""
    over = isinstance(value, str) and len(" ".join(value.split())) > most
    if over:
        logging.getLogger("operator_api.ask").warning(
            "ask block text over the %d-character guard, not shown", most)
    return over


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
    where = _text(where, MAX_GAP) if where is not None else ""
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
    "```assumptions [\"...\", \"...\"] ``` block; the host shows them beside the answer. An "
    "assumption that changes a figure is also said in the answer's own words, in a short "
    "clause next to that figure. A judgment call that materially moves the result (a "
    "valuation basis, a threshold, a date window, which source wins, or any other choice a "
    "careful reader could make differently) is said up front, without being asked, as Claude "
    "flags a judgment call: the alternatives side by side with what each does to the result, "
    "worked out from the data, the one you recommend and why, and the answer on it; a file "
    "made from the answer carries the same alternatives and their effect where its reader "
    "sees them. A choice that changes nothing material is only listed.")
_ASSUMPTIONS = re.compile(r"```[ \t]*assumptions\b[ \t]*\n?(.*?)\n?[ \t]*```[ \t]*\n?",
                          re.S | re.I)

# why this is the answer (owner 12-09: sources, custody, assumptions and "why this answer" in one
# place beside the answer): the model's own short reasoning, one ```why block, a JSON list of
# plain sentences, printed into the answer's existing ``extras.why``
WHY_LINE = (
    "- Why: you can explain what evidence decided the answer in your own words. "
    'The host displays a ```why ["...", "..."] ``` block beside the answer.')
_WHY = re.compile(r"```[ \t]*why\b[ \t]*\n?(.*?)\n?[ \t]*```[ \t]*\n?", re.S | re.I)


_FENCE_LINE = re.compile(r"^[ \t]*```", re.M)


def unclosed_cut(text: str) -> str:
    """``text`` as a stream may show it: a fenced block still being written (its closing
    fence not yet come) held back from its opening fence on, so a reader never sees the raw
    ```items / ```chart / ```clarify JSON half-written (12-09 owner walk). A closed block is
    left as it is (the final render takes it); text with no open fence is unchanged."""
    marks = [m.start() for m in _FENCE_LINE.finditer(text)]
    if len(marks) % 2 == 0:
        return text
    return text[:marks[-1]].rstrip()


def _take_list(text: str, block: "re.Pattern[str]", key: str) -> tuple[str, list[str]]:
    """(``text`` without its readable ``block`` blocks, the sentences they list, in order,
    each once). A block that is not a JSON list of text (or {key: [...]}) stays in the text
    as written: never lost, never guessed at."""
    found: list[str] = []

    def one(match: "re.Match[str]") -> str:
        try:
            raw = json.loads(match.group(1))
        except ValueError:
            return match.group(0)
        if isinstance(raw, dict) and set(raw) == {key}:
            raw = raw[key]
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            return match.group(0)
        for x in raw:
            x = " ".join(x.split())
            if x and x not in found:
                found.append(x)
        return ""
    return block.sub(one, text or "").strip(), found


def take_assumptions(text: str) -> tuple[str, list[str]]:
    """(``text`` without its readable assumptions blocks, the assumptions they list)."""
    return _take_list(text, _ASSUMPTIONS, "assumptions")


def take_why(text: str) -> tuple[str, list[str]]:
    """(``text`` without its readable why blocks, the reasons they list)."""
    return _take_list(text, _WHY, "why")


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
        if isinstance(raw, dict) and any(_over(v, MAX_GAP) for v in raw.values()) \
                or isinstance(raw, dict) and any(
                    _over(o, MAX_GAP) for o in raw.get("options") or () if isinstance(o, str)):
            note = {"what": TOO_LONG_NOTE, "where_it_would_live": ""}
            if note not in gaps:
                gaps.append(note)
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


# ---------------------------------------------------------------- the email block

# an email the answer drafts (owner 12-09: "Draft email" sent the whole answer to the person
# themself under the question as its subject): the model writes the email it drafted as one
# block; the answer carries it in ``email_drafts`` only (never printed in the text again) and
# the app's card and Draft email open exactly that email for review before any send
EMAIL_LINE = (
    "- An email you drafted for the person to send: one ```email {\"to\":[\"name <address>\"],"
    "\"cc\":[],\"subject\":\"...\",\"body\":\"...\"} ``` per email, with the addresses as the "
    "records hold them (to may be empty when none is on record: say so). Any words you give "
    "the person to send (also when asked what to say to someone) go in this block, never as a "
    "quote in the text; the person opens it from the answer to review it before any send.")
_EMAIL = re.compile(r"```[ \t]*email\b[ \t]*\n?(.*?)\n?[ \t]*```[ \t]*\n?", re.S | re.I)
_EMAIL_KEYS = {"to", "cc", "subject", "body"}


def _recipients(raw: Any) -> Optional[list[str]]:
    """Each recipient's address ("Name <address>" or a bare address); None when any entry
    is not one address (the whole block is then not taken: no recipient dropped)."""
    from email.utils import parseaddr
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            return None
        _name, address = parseaddr(entry.strip())
        local, at, domain = address.partition("@")
        if not (local and at and "." in domain) or any(c.isspace() for c in address):
            return None
        if address.lower() not in (a.lower() for a in out):
            out.append(address)
    return out


def _email(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict) or set(raw) - _EMAIL_KEYS:
        return None
    to, cc = _recipients(raw.get("to")), _recipients(raw.get("cc"))
    subject = _line(raw.get("subject"))
    body = raw.get("body")
    if to is None or cc is None or subject is None or not isinstance(body, str) \
            or not body.strip():
        return None
    cc = [a for a in cc if a.lower() not in {t.lower() for t in to}]
    return {"to": to, "cc": cc, "subject": subject, "body": body.strip()}


def take_emails(text: str) -> tuple[str, list[dict[str, Any]]]:
    """(``text`` without its readable email blocks, the emails in order). The answer carries
    each email once, in its ``email_drafts`` (owner 12-09: one source of truth): the app shows
    it as a card under the answer's opening and Draft email opens it; the text does not print
    it again. A block that is not one JSON object of that shape (unknown keys, a recipient
    that is not one address, no subject or body) stays in the text as written: never lost,
    never guessed at."""
    found: list[dict[str, Any]] = []

    def one(match: "re.Match[str]") -> str:
        try:
            got = _email(json.loads(match.group(1)))
        except ValueError:
            return match.group(0)
        if got is None:
            return match.group(0)
        found.append(got)
        return "\n\n"

    out = _EMAIL.sub(one, text or "")
    return (re.sub(r"\n{3,}", "\n\n", out).strip() if found else (text or "").strip()), found
