"""The answer's ledger: what the question asks for and what the session's own reads found
for each part, written by the Ask's session in its one turn, before its prose
(``PROMPT_LINE``), read by the host and never shown as written:

    ```ledger
    {"asked": [{"part": "open orders per supplier", "found": ["{{count(sql://ab12cd)}}"],
                "limits": ["the due date is empty on 125 of 142 orders"]},
               {"part": "who approved the change", "found": [],
                "not_found": "no approval in the mail read"}],
     "form": {"says": "short", "most_words": 120}}
    ```

``take`` removes every ledger block from the answer (a closed one, and one left open) and
returns what it holds; ``unshown`` does the same to the words streamed while the answer is
still being written, so the block never reaches the reader, the conversation fed back to a
model or memory (those read the answer's text, which no longer holds it).

``check`` then reads the final answer with no model call: each fact the ledger lists is
stated when the answer, its host-printed tables, the files and prepared messages it made
or its other blocks carry it (the same reference, the value as printed, or every figure,
code and word of it); so is each ``limits`` entry of a part (a gap the data has or the
basis a figure rests on, as the session will state it). A fact or limit listed but not stated, and a form the ledger recorded that the
answer does not keep (its own word count, table or file), is said in the "Needs review"
panel (``Coverage.payload``, merged into the answer's ``inspect``) and counted in the
answer's log line; nothing is sent back into the session. The host imposes no form of its
own: it measures only what the ledger recorded. An answer with no ledger, or one that could
not be read, goes out as written and the panel says coverage was not recorded.

The ledger may also record a ``decision`` (only when the person asks what to do or choose):
``{"basis": ["fact or {{ref}}"], "options": [{"option": "...", "tradeoff": "...", "figures":
["{{ref}}"]}]}``, in the session's own words; ``ask_extras`` prints it under the answer. A
``decision`` that cannot be read never makes the ledger unreadable: it is counted
(``Ledger.decision_unread``) and said in the panel.

Nothing here limits what the session reads or writes: no count of parts or facts, no length
and no kind of question is capped or ruled on; every part, fact and finding is kept."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import json
import logging
import re
from typing import Any, Mapping, Optional, Sequence

from . import ask_refs, ask_show
from .ask_inspect import _count
from .ask_refs_figures import _NUMBER

PROMPT_LINE = (
    "- Before the answer, write one ```ledger block (the host reads it; the person never "
    "sees it): {\"asked\":[{\"part\":\"...\",\"found\":[\"...\"],\"limits\":[\"...\"],"
    "\"not_found\":\"...\"}],"
    "\"form\":{\"says\":\"...\"}}. \"asked\": each thing the question asks for, in your "
    "words and in order: every part, and every entity or set it names. \"found\": the facts "
    "from your reads that answer it, each a {{...}} reference or the value as you will "
    "state it; when there are none, \"not_found\" says why. \"limits\": what the data could "
    "not tell or what a figure rests on, for that part, each as you will state it: empty "
    "fields its figures or verdicts depend on (the host's \"empty_cells\" line counts them), "
    "sources not captured or not searched, conclusions the records cannot support, and the "
    "basis (header or line total, currency, date basis, which records count). \"form\": only "
    "a form or length "
    "the person set: \"says\" in their words, and the measure you take it to mean "
    "(\"most_words\": a number, \"table\": true, \"file\": true). Then write the answer from "
    "the ledger: state each fact in it or say why you leave it out, state each limit in plain "
    "words where it matters, and keep the form it records. Only when the person asks what "
    "to do or choose, add \"decision\":{\"basis\":[\"fact or {{ref}}\"],\"options\":"
    "[{\"option\":\"...\",\"tradeoff\":\"...\",\"figures\":[\"{{ref}}\"]}]}; any "
    "number in it is a {{...}} reference, and each option is named as the answer will name "
    "it.")

RECORDED, NOT_RECORDED, UNREADABLE = "recorded", "not_recorded", "unreadable"
UNCHECKED = "unchecked"   # read, but the check itself broke (logged): said, never silent

# a ledger's opening fence at the start of a line (its JSON on the next lines or after it);
# any other fence's opening line; a closing fence alone on its line; the closing fence just
# after a ledger's JSON (only whitespace, "\r" too, between; never another block's opening)
_OPEN = re.compile(r"[ \t]*```[ \t]*ledger\b", re.I)
_FENCE = re.compile(r"[ \t]*```")
_CLOSE_LINE = re.compile(r"[ \t]*```[ \t]*\r?$")
_CLOSE_AFTER = re.compile(r"\s*```(?![`\w])[ \t]*(?:\r?\n)?")
_FENCE_START = "```ledger"
# what an unfinished JSON value may still be while it is being written
_UNFINISHED = ("true", "false", "null", "-")


@dataclass
class Part:
    part: str
    found: list[str] = field(default_factory=list)
    not_found: Optional[str] = None
    limits: list[str] = field(default_factory=list)


@dataclass
class Form:
    says: str = ""
    most_words: Optional[int] = None
    table: bool = False
    file: bool = False

    @property
    def measured(self) -> bool:
        return self.most_words is not None or self.table or self.file


@dataclass
class Option:
    option: str
    tradeoff: str = ""
    figures: list[str] = field(default_factory=list)


@dataclass
class Decision:
    """What a decision-shaped question rests on (``basis``) and the ways to go (``options``),
    each as the session worded it; the host prints them (``ask_extras``), never words them."""
    basis: list[str] = field(default_factory=list)
    options: list[Option] = field(default_factory=list)


@dataclass
class Ledger:
    status: str                       # recorded | not_recorded | unreadable
    parts: list[Part] = field(default_factory=list)
    form: Optional[Form] = None
    unread: int = 0                   # blocks written that could not be read
    decision: Optional[Decision] = None
    decision_unread: int = 0          # decisions written that could not be read


# ---------------------------------------------------------------------------- reading

def _fact(value: Any) -> Optional[str]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, str)):
        text = " ".join(str(value).split())
        return text or None
    return None


def _limits(raw: Any) -> list[str]:
    """The limits a part records (a gap or a basis, each as its own words); an entry that is
    no text is not one, and never makes the ledger unreadable (older ledgers have none)."""
    raw = [] if raw is None else [raw] if not isinstance(raw, list) else raw
    return [t for t in (_fact(x) for x in raw) if t]


def _part(raw: Any) -> Optional[Part]:
    if not isinstance(raw, Mapping):
        return None
    name = raw.get("part")
    if not isinstance(name, str) or not name.strip():
        return None
    found = raw.get("found")
    found = [] if found is None else [found] if not isinstance(found, list) else found
    facts = [_fact(f) for f in found]
    if any(f is None for f in facts):
        return None
    why = raw.get("not_found")
    why = " ".join(str(why).split()) if why not in (None, "", False) else None
    return Part(" ".join(name.split()), [f for f in facts if f], why, _limits(raw.get("limits")))


def _form(raw: Any) -> Optional[Form]:
    """The form as recorded; a key of the wrong type is not measured (never guessed)."""
    if isinstance(raw, str):
        return Form(says=" ".join(raw.split())) if raw.strip() else None
    if not isinstance(raw, Mapping):
        return None
    says = raw.get("says")
    most = raw.get("most_words")
    if isinstance(most, str) and most.strip().isdigit():
        most = int(most.strip())
    form = Form(says=" ".join(says.split()) if isinstance(says, str) else "",
                most_words=most if isinstance(most, int) and not isinstance(most, bool)
                and most > 0 else None,
                table=raw.get("table") is True, file=raw.get("file") is True)
    return form if form.says or form.measured else None


def _option(raw: Any) -> Optional[Option]:
    if not isinstance(raw, Mapping):
        return None
    name, why = _fact(raw.get("option")), raw.get("tradeoff")
    if not name or (why is not None and _fact(why) is None and why != ""):
        return None
    return Option(name, _fact(why) or "", _limits(raw.get("figures")))


def _decision(raw: Any) -> Optional[Decision]:
    """The decision as recorded (``None``: it does not read, or holds neither a basis nor an
    option). An entry of the wrong type makes the whole decision unread, never part of it."""
    if not isinstance(raw, Mapping):
        return None
    basis, options = raw.get("basis"), raw.get("options")
    basis = [] if basis is None else [basis] if not isinstance(basis, list) else basis
    options = [] if options is None else [options] if not isinstance(options, list) else options
    facts, opts = [_fact(b) for b in basis], [_option(o) for o in options]
    if any(f is None for f in facts) or any(o is None for o in opts):
        return None
    got = Decision([f for f in facts if f], [o for o in opts if o])
    return got if got.basis or got.options else None


def _read(body: str) -> Optional[tuple[list[Part], Optional[Form], Optional[Decision], bool]]:
    try:
        raw = json.loads(body.strip())
    except ValueError:
        return None
    asked = raw.get("asked") if isinstance(raw, Mapping) else raw
    if not isinstance(asked, list) or not asked:
        return None
    parts = [_part(p) for p in asked]
    if any(p is None for p in parts):
        return None
    if not isinstance(raw, Mapping):
        return [p for p in parts if p], None, None, False
    asked_for = raw.get("decision") not in (None, "", [], {})
    decision = _decision(raw.get("decision")) if asked_for else None
    return [p for p in parts if p], _form(raw.get("form")), decision, asked_for and decision is None


REMOVE, KEEP, HOLD = "remove", "keep", "hold"


def _ledger_at(text: str, at: int, final: bool) -> tuple[str, int, Optional[str]]:
    """The ledger whose fence ends at ``at``: (what to do, where what is removed ends, its
    JSON). Only JSON that reads is ever removed: ``raw_decode`` from the first character
    after the fence, the JSON exactly, and its closing fence only when nothing but
    whitespace sits between (``REMOVE``); words after it are prose and stay. JSON that does
    not read is left exactly as written (``KEEP``): a visible fragment, never a lost answer.
    While the answer is still being written (``final`` False), a ledger that may yet read
    is held from its fence to the end (``HOLD``); once it cannot, it is kept as written."""
    first = at + len(text[at:]) - len(text[at:].lstrip())
    if first == len(text):
        return (KEEP if final else HOLD), at, None
    if text[first] not in "{[":
        return KEEP, at, None
    try:
        obj, end = json.JSONDecoder().raw_decode(text, first)
    except json.JSONDecodeError as exc:
        if final:
            return KEEP, at, None
        tail = text[exc.pos:].rstrip()
        going = (("\n" not in text[exc.pos:]) if exc.msg.startswith("Unterminated string")
                 else not tail or any(w.startswith(tail) for w in _UNFINISHED))
        return (HOLD if going else KEEP), at, None
    if not isinstance(obj, (dict, list)):
        return KEEP, at, None
    close = _CLOSE_AFTER.match(text, end)
    rest = text[end:]
    if not final and (close is None or close.end() == len(text)) and (
            not rest.strip() or _FENCE_START.startswith(rest.strip())):
        return HOLD, at, text[first:end]   # its closing fence may yet come
    if close is not None:
        return REMOVE, close.end(), text[first:end]
    # the words after it on its line are prose: kept, without the space before them
    return REMOVE, end + len(rest) - len(rest.lstrip(" \t")), text[first:end]


def _cut(text: str, final: bool) -> tuple[str, list[Optional[str]]]:
    """(``text`` without each readable ledger, each ledger's JSON or None when it does not
    read). A ledger opens with its fence at the start of a line; one inside another fenced
    block is that block's text, and one that does not read stays as written (its fence
    then opens a block like any other). While the answer is still being written (``final``
    False), a ledger that may yet read is held from its fence to the end."""
    out: list[str] = []
    bodies: list[Optional[str]] = []
    other = False   # inside another fenced block
    at = 0
    while at < len(text):
        nl = text.find("\n", at)
        end = len(text) if nl < 0 else nl + 1
        line = text[at:end]
        if other:
            other = not _CLOSE_LINE.match(line.rstrip("\n"))
            out.append(line)
            at = end
            continue
        opened = _OPEN.match(line)
        if opened is not None:
            what, cut, body = _ledger_at(text, at + opened.end(), final)
            if what == HOLD:
                break
            bodies.append(body if what == REMOVE else None)
            if what == REMOVE:
                at = cut
                continue
        if _FENCE.match(line) and "```" not in line.strip()[3:]:
            other = True
        out.append(line)
        at = end
    return "".join(out), bodies


def take(text: str) -> tuple[str, Ledger]:
    """(``text`` without its readable ledgers, the ledger they hold), ``_cut``. A ledger that
    does not read stays in the text as written, is counted and logged; none read:
    ``unreadable``; none written: ``not_recorded``."""
    out, bodies = _cut(text or "", final=True)
    if not bodies:
        return (text or "").strip(), Ledger(NOT_RECORDED)
    parts: list[Part] = []
    form: Optional[Form] = None
    decision: Optional[Decision] = None
    decision_unread = 0
    unread = 0
    for body in bodies:
        got = _read(body) if body is not None else None
        if got is None:
            unread += 1
            continue
        parts += got[0]
        form = form or got[1]
        decision = decision or got[2]
        decision_unread += got[3]
    if unread:
        logging.getLogger("operator_api.ask").warning(json.dumps({"ask_ledger_unreadable": unread}))
    status = RECORDED if parts else UNREADABLE
    return out.strip(), Ledger(status, parts, form, unread, decision,
                               0 if decision else decision_unread)


def unshown(text: str, ended: bool = False) -> str:
    """``text`` as it may stream: what ``take`` removes is never shown; a ledger that may
    still become a readable one is held from its fence, and a last line that may yet become
    its fence; anything else shows as written. ``ended`` (the words are all written): as
    ``take`` leaves them."""
    if ended:
        return _cut(text or "", final=True)[0].strip()   # take's text, logged once there
    out = _cut(text or "", final=False)[0]
    tail = out.rsplit("\n", 1)[-1]
    start = re.sub(r"[ \t]+", "", tail).lower()
    if start.startswith("`") and _FENCE_START.startswith(start):
        out = out[:len(out) - len(tail)]
    return out.lstrip("\r\n")


# ---------------------------------------------------------------------------- checking

_WORD = re.compile(r"[^\W_]+(?:['\u2019./#-][^\W_]+)*")
_NUMERIC = re.compile(r"[0-9.,/#-]+")
_TABLE = re.compile(r"(?m)^[ \t]*\|.*\|[ \t]*\n[ \t]*\|?[ \t]*:?-{3,}")
_MADE_TOOLS = ("plx.make_document", "plx.edit_document", "plx.template", "plx.prepare_write")


def _norm(text: str) -> str:
    text = ask_refs.signs(str(text or "")).replace("\u200b", "")
    text = re.sub(r"[*`|\uff5c]", " ", text)
    return " ".join(text.split()).casefold()


def _word(token: str) -> str:
    token = re.sub(r"['\u2019]s$", "", token.casefold())
    return token[:-1] if len(token) > 3 and token.endswith("s") and not token.endswith("ss") \
        else token


def _tokens(text: str) -> tuple[set[Decimal], set[str]]:
    """(the figures, the words and codes) of normalised ``text``: a figure by its value, a
    word without case, possessive or plural; one or two letters alone are no token."""
    numbers: set[Decimal] = set()
    for m in _NUMBER.finditer(text):
        try:
            numbers.add(Decimal(m.group(0).replace(",", "")))
        except InvalidOperation:
            continue
    words = {_word(w) for w in _WORD.findall(text)
             if not _NUMERIC.fullmatch(w) and (len(w) > 2 or any(c.isdigit() for c in w))}
    return numbers, words


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _strings(v)]
    return []


def _made(events: Sequence[Mapping[str, Any]]) -> list[str]:
    """What the files and prepared messages the session made say (their arguments)."""
    out: list[str] = []
    for e in events:
        name = str(e.get("name") or "").split("__")[-1]
        name = "plx." + name[4:] if name.startswith("plx_") else name
        if e.get("type") == "tool_call" and not e.get("is_error") and name in _MADE_TOOLS:
            out += _strings(e.get("arguments"))
    return out


def _refs(text: str, events: Sequence[Mapping[str, Any]]) -> set[str]:
    """The references ``text`` makes, each the long way (``ask_refs.canonical``) and with no
    spacing, so one written twice with other spacing or a shorter id is the same."""
    return {"".join(m.split()) for m in ask_refs._REF.findall(ask_refs.canonical(text, events))}


def _words_of(answer: str) -> int:
    """The answer's own words: the host-printed tables and cards (``ask_show.regions``)
    are not counted."""
    return sum(len(_WORD.findall(part)) for caption, part in ask_show.regions(answer)
               if caption is None)


class Held:
    """What a body of text holds, for the one test of "stated" (the same for the answer and,
    in ``ask_extras``, for a listed fact against another): the fact's own references are all
    in ``refs``, or its value as printed stands in the text, or every figure, code and word
    of it does. No model call."""

    def __init__(self, produced: str, refs: set[str], events: Sequence[Mapping[str, Any]]):
        self.produced, self.refs, self.events = produced, refs, events
        self.numbers, self.words = _tokens(produced)

    def states(self, fact: str, shown: str, own: Optional[set[str]] = None) -> bool:
        """``own``: the fact's references (``_refs``), when the caller has them already."""
        own = _refs(fact, self.events) if own is None else own
        if own and own <= self.refs:
            return True
        want = _norm(shown.replace(ask_refs.UNRESOLVED, " "))
        if not want:
            return False
        # a figure keeps its sign: "500" in "-500" is not the fact "-500", nor the reverse
        if re.search(r"(?<![\w-])" + re.escape(want) + r"(?!\w)", self.produced):
            return True
        fnums, fwords = _tokens(want)
        if not fnums and not fwords:
            return False
        return fnums <= self.numbers and fwords <= self.words


@dataclass
class Coverage:
    status: str
    parts: int = 0
    facts: int = 0
    not_stated: list[str] = field(default_factory=list)
    limits: int = 0                                    # limits the ledger listed
    limits_not_stated: list[str] = field(default_factory=list)
    form: list[str] = field(default_factory=list)    # the recorded form not kept
    form_kept: Optional[bool] = None                   # None: no form measured
    unread: int = 0
    # each fact listed but not stated, as the ledger wrote it and as printed, in the order of
    # ``not_stated``; what the answer holds (``Held``); the host's own notes (``ask_extras``)
    unstated: list[tuple[str, str]] = field(default_factory=list)
    held: Optional[Held] = field(default=None, repr=False, compare=False)
    notes: list[str] = field(default_factory=list)
    # indexes of ``not_stated`` the host printed under the answer instead (``ask_extras``):
    # still counted in ``line``, not listed again in the panel
    printed: frozenset = frozenset()

    @property
    def line(self) -> str:
        if self.status == NOT_RECORDED:
            return "Coverage not recorded: the answer listed no parts of the question to check."
        if self.status == UNREADABLE:
            return ("Coverage not recorded: the answer's list of the question's parts could "
                    "not be read.")
        if self.status == UNCHECKED:
            return "Coverage not recorded: the check of what was asked could not run."
        asked = f"the {_count(self.parts, 'part')} asked"
        said = (f"{len(self.not_stated):,} of {_count(self.facts, 'fact')} found for {asked} "
                f"{'is' if len(self.not_stated) == 1 else 'are'} not stated"
                if self.not_stated else
                f"every fact found for {asked} is stated" if self.facts else
                f"no fact was found for {asked}")
        tail = "; the form asked for is not kept" if self.form_kept is False else \
            "; the form asked for is kept" if self.form_kept else ""
        unread = (f"; {_count(self.unread, 'other list')} of the question's parts could not "
                  "be read" if self.unread else "")
        return f"Coverage: {said}{tail}{unread}."

    def payload(self) -> dict[str, Any]:
        """The answer's ``inspect`` fields: the one coverage line and every finding."""
        left = [t for i, t in enumerate(self.not_stated) if i not in self.printed]
        return {"coverage": self.line,
                "not_stated": [*left, *self.limits_not_stated, *self.form, *self.notes]}

    def log(self) -> dict[str, Any]:
        """Counts and enums only, for the answer's log line (never a part or a value)."""
        return {"ledger": self.status, "ledger_parts": self.parts, "ledger_facts": self.facts,
                "ledger_not_stated": len(self.not_stated), "ledger_limits": self.limits,
                "ledger_limits_not_stated": len(self.limits_not_stated), "ledger_unread": self.unread,
                "ledger_form": None if self.form_kept is None else
                "kept" if self.form_kept else "not_kept"}


def check(ledger: Ledger, *, answer: str, said: str, events: Sequence[Mapping[str, Any]],
          blocks: Sequence[Mapping[str, Any]] = (), charts: Sequence[Any] = ()) -> Coverage:
    """``ledger`` against what the answer produced: ``answer`` (the final text as printed,
    host tables and cards in it), ``said`` (the session's reply without the ledger, its
    references unprinted, its other blocks in it), the files and prepared messages it made
    (``events``), the tables printed (``blocks``) and the charts drawn. No model call. The
    answer never waits on or breaks for it: a check that fails is logged and said
    (``UNCHECKED``)."""
    if ledger.status != RECORDED:
        return Coverage(ledger.status, unread=ledger.unread)
    try:
        return _check(ledger, answer, said, events, blocks, charts)
    except Exception:  # noqa: BLE001 - the answer goes out as written; the panel says so
        logging.getLogger("operator_api.ask").exception("ask: the coverage check did not run")
        return Coverage(UNCHECKED, parts=len(ledger.parts), unread=ledger.unread)


def _check(ledger: Ledger, answer: str, said: str, events: Sequence[Mapping[str, Any]],
           blocks: Sequence[Mapping[str, Any]], charts: Sequence[Any]) -> Coverage:
    found = ask_refs.results(events)

    def printed(text: str) -> str:
        return ask_refs.print_refs(text, events, found=found, answer=True, stream=True)[0]

    made = _made(events)
    refs = _refs("\n".join([said, *made]), events)
    produced = _norm("\n".join([answer, printed(said), *(printed(m) for m in made),
                                json.dumps(list(charts), ensure_ascii=False, default=str)]))
    held = Held(produced, refs, events)
    stated = held.states

    out = Coverage(RECORDED, parts=len(ledger.parts), unread=ledger.unread, held=held)
    for n, part in enumerate(ledger.parts, 1):
        name = " ".join(printed(part.part).split())
        for fact in part.found:
            out.facts += 1
            shown = " ".join(printed(fact).split())
            if not stated(fact, shown):
                out.not_stated.append(f"Found but not stated: {shown} (part {n}: {name}).")
                out.unstated.append((fact, shown))
        for limit in part.limits:
            out.limits += 1
            shown = " ".join(printed(limit).split())
            if not stated(limit, shown):
                out.limits_not_stated.append(
                    f"Limit found but not stated: {shown} (part {n}: {name}).")
    form = ledger.form
    if form is not None and form.measured:
        asked = f"Asked for \u201c{form.says}\u201d" if form.says else "Asked for"
        if form.most_words is not None:
            count = _words_of(answer)
            if count > form.most_words:
                out.form.append(f"{asked} (at most {_count(form.most_words, 'word')}): the "
                                f"answer is {_count(count, 'word')}.")
        if form.table and not (_TABLE.search(answer) or any(
                b.get("kind") == "table" for b in blocks if isinstance(b, Mapping))):
            out.form.append(f"{asked} (a table): the answer has none.")
        if form.file:
            from .assistant_tools import documents
            if not documents(events):
                out.form.append(f"{asked} (a file): no file was made.")
        out.form_kept = not out.form
    return out
