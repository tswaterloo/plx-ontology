"""Which new events deserve Autopilot work, decided by the model per person (owner 12-08: the
model decides what data means and what deserves work; the person chooses preferences; fixed
rules only for permissions, safety and plumbing).

The registry's autopilots are general capabilities (draft a reply, prepare a PO follow-up,
an approval recommendation, the assistant's session ...), each with its event type, the record
types its handler works on, its business rule and its due time. Nothing in the registry decides
whether an event gets work (the per-autopilot ``when`` conditions, intent regexes, sender
sides, answered shares, the per-message triage batch and the Cc/group-message visibility
rules were removed 12-09): for every person an event could be prepared for, the model reads
what changed in their work (their mail and chats, copied or not, group messages, tasks,
approvals and questions put to them, records that fell due, meetings) beside their
people-map notes and remembered preferences, and proposes per event the one capability
worth preparing, or none, with the reason and the evidence (exact words of the event). The
live cycles, the replay and the dry drafts all use this pass; with no model set nothing is
prepared and the alarm says so.

Plumbing that stays a fixed rule (no meaning in it):

* **Routing** (``routes``): a capability is offered for an event of its ``on`` type whose
  record type its handler reads (``when.object_type_in``) and whose state or due source it
  works on (``when.status_in``: a due source's tag, an approval's state). Business rules and the
  person's opt-in per workflow (``SwitchGate``) decide who it is offered to, as before.
* **Screens before the model** (``autopilot._screen``): pay or HR matter and anyone the people
  exclusion does not clear never reach a model call (the same screens ``_process`` applies).
* **Cost**: an event decided once is never asked again (its decision is kept in the queue,
  $0; the queue stores the same evidence once). A small model (``PLX_AUTOPILOT_PROPOSE_MODEL``,
  haiku) reads every person's events first and says per event whether it is sure; only what
  it is not sure of goes to the strong model (``PLX_AUTOPILOT_PROPOSE_STRONG_MODEL``, opus),
  whose reading stands. A role's shared list (``pool:<role>``) is decided once for everyone
  in the role. Between them a middle model (``PLX_AUTOPILOT_PROPOSE_MIDDLE_MODEL``, sonnet;
  ``off`` skips it) reads what the first read was not sure of and passes on only its own
  doubts. Every read gets the same listing: the event and what is read beside a message
  (the conversation before it, its full words, files, the orders it names). The pass's
  calls, models and cost per cycle are in ``NOTE``.
* **Ceilings** (settings): a ceiling per cycle (``PLX_AUTOPILOT_PROPOSE_RUN_USD``, $2) and per
  business day (``PLX_AUTOPILOT_PROPOSE_DAY_USD``, $20, US Eastern day). Reached: nothing more
  is asked, the undecided events wait (deferred, reason ``propose_waiting``) and the
  ``autopilot_propose`` alarm fires. A person whose call failed waits 5, 10, 20 ... min (at
  most 2 h) before the next try, also alarmed. Events too many for one model context are paged
  through in full (``PLX_AUTOPILOT_PROPOSE_PAGE_CHARS``), every page asked.
* **Hourly cap and events per cycle** (registry ``limits``): unchanged; when either is hit
  the cycle notes it (``LIMITS_NOTE``) and the ``autopilot_limits`` alarm fires.

Safety, unchanged: a decision only chooses among the capabilities offered to that person;
prepared work waits for the person's confirm (``card_actions``/``write_intents``); an
unattended send exists only where that person enabled Auto for that kind and never for money
(``autopilot_write``). A reply naming an event or a capability it was not given is refused
and counted (the capability is never prepared); stated evidence not found in the event is
reported on the decision and counted, never relabelled (the model's reading stands).

Volume (measured 12-09 on the live queue, read-only, 24 h): 3,498 of 4,566 events routed to
a capability, median 713 chars per event listing, a median 10-minute cycle 10 events for 6
people (max 398 events, 27 people). Cost measured 12-09 on the same 5 of 115 cycles of 12-08
(real calls, read-only, scratch queue): first read without the context, strong opus $0.166
per cycle (82 of 132 events to opus); with the context, opus strong $0.267; sonnet strong
$0.090; haiku, sonnet middle, opus strong $0.123 (37 events to sonnet, 11 to opus). The day
(115 cycles) is extrapolated, not measured. Evidence: isolated-fixture
(``operating/tests/test_autopilot_propose.py``); decision quality on real events and the
real cost per cycle are not measured yet: live-unverified until the live check (``meta``
``propose_note`` after a follow cycle: calls, strong calls, cost).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import logging
import os
import threading
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from . import needs_judgement

LOG = logging.getLogger("operating.autopilot_propose")

FEATURE = "autopilot_propose"                  # model ledger feature
MODEL_ENV = "PLX_AUTOPILOT_PROPOSE_MODEL"           # the first read: a small model
DEFAULT_MODEL = "haiku"
STRONG_ENV = "PLX_AUTOPILOT_PROPOSE_STRONG_MODEL"   # the events the first read was not sure of
DEFAULT_STRONG = "opus"
# between them (optional, "off" none): reads what the first read was not sure of, says itself
# whether it is sure, and only what it is not sure of goes on to the strong model
MIDDLE_ENV = "PLX_AUTOPILOT_PROPOSE_MIDDLE_MODEL"
DEFAULT_MIDDLE = "sonnet"
RUN_USD_ENV = "PLX_AUTOPILOT_PROPOSE_RUN_USD"
DAY_USD_ENV = "PLX_AUTOPILOT_PROPOSE_DAY_USD"
DEFAULT_RUN_USD = "2"
DEFAULT_DAY_USD = "20"
PAGE_CHARS_ENV = "PLX_AUTOPILOT_PROPOSE_PAGE_CHARS"
DEFAULT_PAGE_CHARS = 200_000
BACKOFF_MINUTES = 5
# people read at once: each is one ``claude -p`` process mostly waiting on the API (measured
# 12-09 on the live queue: median 6, max 27 people with new events per 10-minute cycle)
WORKERS = 16
BACKOFF_MAX_MINUTES = 120
NONE = "none"
ET = ZoneInfo("America/New_York")

# queue meta keys
DECIDED_PREFIX = "proposed:"      # + event id: {owner: decision}
NOTE = "propose_note"             # the last cycle's pass: calls, cost, refused, failures
SPEND = "propose_spend"           # {"day": ET date, "usd": "..."}
BACKOFF_PREFIX = "propose_backoff:"
LIMITS_NOTE = "limits_note"       # the last cycle's plumbing limits hit (``autopilot.run_cycle``)

# The event's facts the model reads. Left out on purpose: the cheap guesses the rules used
# (``intents`` regexes, ``asks``/``closing`` phrase tests, ``known_party``...): the model
# reads the words itself. ``triage`` is a cheaper model's first reading, said as such.
FACTS = ("event_type", "at", "channel", "object_type", "object_id", "sender", "sender_name",
         "side", "to", "cc", "to_me", "named_me", "addressed_other", "unaddressed", "subject",
         "records", "fields", "status", "quality", "assigned", "assignees", "open", "question",
         "addressee", "organizer", "attendees", "parties", "own", "sent_at", "changes")


@dataclass(frozen=True)
class Decision:
    capability: str            # an autopilot id offered for the event, or ``NONE``
    why: str
    evidence: tuple[str, ...] = ()
    model: str = ""            # the model whose reading this is
    sure: bool = True          # the first read's own word: False sends it to the strong model
    unfound: tuple[str, ...] = ()   # stated evidence not found in the listing (reported)
    title: str = ""            # what needs the person, in the model's words (Home's row)
    when: str = ""             # how soon (``needs_judgement.WHEN``), the model's word
    kind: str = ""             # the work's kind in the model's own words (step 3,
                               # ``autopilot_decide``): the item's label when set

    def as_json(self) -> dict[str, Any]:
        return {"capability": self.capability, "why": self.why,
                "evidence": list(self.evidence), "model": self.model,
                **({"title": self.title} if self.title else {}),
                **({"when": self.when} if self.when else {}),
                **({"kind": self.kind} if self.kind else {}),
                **({"evidence_not_in_event": list(self.unfound)} if self.unfound else {})}

    @staticmethod
    def of(raw: Any) -> Optional["Decision"]:
        if not isinstance(raw, Mapping) or not raw.get("capability"):
            return None
        return Decision(str(raw["capability"]), str(raw.get("why") or ""),
                        tuple(str(e) for e in raw.get("evidence") or ()),
                        str(raw.get("model") or ""), True,
                        tuple(str(e) for e in raw.get("evidence_not_in_event") or ()),
                        str(raw.get("title") or ""), str(raw.get("when") or ""),
                        str(raw.get("kind") or ""))


@dataclass
class Candidate:
    """One event one person could get work on, with the capabilities offered for it."""
    event: Mapping[str, Any]
    owner: str
    offered: list[str]


@dataclass
class Person:
    owner: str                 # directory id, or ``pool:<role>`` for a role's shared list
    name: str
    addresses: tuple[str, ...]
    roles: tuple[str, ...]
    notes: Optional[list[str]]     # None: no notes could be read (said to the model)
    notes_said: str = ""


@dataclass
class Pass:
    """What one cycle's pass did (written to the queue's meta as ``NOTE``)."""
    people: int = 0
    events: int = 0
    calls: int = 0
    strong_calls: int = 0
    strong_events: int = 0
    middle_events: int = 0          # events the middle read was asked (``Proposer.middle``)
    pages: int = 0
    chars: int = 0
    cost_usd: Decimal = Decimal("0")
    decided: int = 0
    proposed: int = 0
    refused: Counter = field(default_factory=Counter)
    reported: Counter = field(default_factory=Counter)   # said, the decisions stand
    failed: list[str] = field(default_factory=list)
    ceiling: str = ""
    backed_off: int = 0
    notes_unread: int = 0

    def merge(self, other: "Pass") -> None:
        """Add a worker's counts (one person's pass) to the cycle's."""
        for k in ("calls", "strong_calls", "strong_events", "middle_events", "pages", "chars"):
            setattr(self, k, getattr(self, k) + getattr(other, k))
        self.cost_usd += other.cost_usd
        self.refused.update(other.refused)
        self.reported.update(other.reported)
        self.ceiling = self.ceiling or other.ceiling

    def as_json(self, at: str) -> dict[str, Any]:
        return {"at": at, "people": self.people, "events": self.events, "calls": self.calls,
                "strong_calls": self.strong_calls, "strong_events": self.strong_events,
                "middle_events": self.middle_events, "pages": self.pages, "chars": self.chars, "cost_usd": str(self.cost_usd),
                "decided": self.decided, "proposed": self.proposed,
                "refused": dict(self.refused), "reported": dict(self.reported),
                "failed": self.failed[:20],
                "failed_count": len(self.failed), "ceiling": self.ceiling,
                "backed_off": self.backed_off, "notes_unread": self.notes_unread}


# --------------------------------------------------------------------------- routing
def routes(ap: Mapping[str, Any], event: Mapping[str, Any]) -> bool:
    """Whether a capability can work on an event at all (plumbing, never meaning): its event
    type; a due event's own source (``due_for``: the capability whose source made it); the
    record type its handler reads; the state or due tag it works on."""
    if ap.get("on") != event.get("event_type") or ap.get("enabled") is False:
        return False
    if event.get("due_for") and event.get("due_for") != ap.get("id"):
        return False                   # a due event is its source's capability's
    when = ap.get("when") or {}
    types = when.get("object_type_in")
    if types and event.get("object_type") not in types:
        return False
    tags = when.get("status_in")
    if tags and str(event.get("status") or "").lower() not in {str(t).lower() for t in tags}:
        return False                   # a due source's tag, an approval's state
    return True


def catalogue(registry: Mapping[str, Any]) -> dict[str, str]:
    """capability id -> what it prepares, from the registry (label and handler)."""
    return {ap["id"]: f"{ap.get('label') or ap['id']} (prepares: {ap.get('handler')}; "
                      f"done when {ap.get('done_when')})"
            for ap in registry.get("autopilots") or () if ap.get("enabled") is not False}


# --------------------------------------------------------------------------- the lines
def _norm(text: Any) -> str:
    return " ".join(str(text or "").split()).casefold()


def _in_words(v: Any) -> str:
    """A fact as people read it: a record's fields one ``name: value`` per line, a list of
    plain values comma-separated. Never the record serialized as JSON: the model quotes its
    evidence from this listing and a person reads those quotes (12-14: a Needs you sheet showed
    ``requested_by": "vince@...`` fragments of the JSON the model was given). Anything nested
    deeper stays as written."""
    if isinstance(v, Mapping):
        return "".join(f"\n  {k}: {_in_words(x) if not isinstance(x, Mapping) else json.dumps(x, sort_keys=True, default=str, ensure_ascii=False)}"
                       for k, x in sorted(v.items()) if x not in (None, "", [], {}))
    if isinstance(v, (list, tuple)):
        if all(isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in v):
            return ", ".join(str(x) for x in v)
        return json.dumps(list(v), sort_keys=True, default=str, ensure_ascii=False)
    return str(v)


def quoted_from_json(event: Mapping[str, Any], evidence: Sequence[Any]) -> list[str]:
    """The quotes of a kept decision the model took from the JSON form of the event's facts
    (how the listing gave a record's fields before 12-14): each one is in the facts as JSON
    and is not in them as they are listed now (``line_of``). These are the decisions worth
    asking again (``autopilot.rejudge_requested``), since a person reads those quotes."""
    old = _norm("\n".join(f"{k}: {json.dumps(v, sort_keys=True, default=str, ensure_ascii=False)}"
                           for k in FACTS for v in (event.get(k),)
                           if isinstance(v, (dict, list)) and v))
    now = _norm(line_of("", Candidate(event=event, owner="", offered=[]), head=""))
    return [str(q) for q in evidence or ()
            if _norm(q) and _norm(q) in old and _norm(q) not in now]


def line_of(key: str, cand: Candidate, extra: Optional[Mapping[str, Any]] = None, *,
            head: Optional[str] = None) -> str:
    """One event's listing for the model. ``extra``: what both reads get beside a
    message (``autopilot_offer.context_reader``: ``earlier``, ``full_text``,
    ``attachments``, ``records`` ...), each said as what it is. ``head``: the listing's first
    line (default: the key and the capabilities offered)."""
    e = cand.event
    parts = [head if head is not None else f"[{key}] offered: {', '.join(cand.offered)}"]
    for k in FACTS:
        v = e.get(k)
        if v in (None, "", [], {}):
            continue
        said = _in_words(v)
        parts.append(f"{k}:{said}" if said.startswith("\n") else f"{k}: {said}")
    if e.get("triage"):
        parts.append(f"a cheaper model's first reading: {e.get('triage')}"
                     + (f" ({e.get('triage_work')})" if e.get("triage_work") else ""))
    hist = e.get("sender_answered") or e.get("sender_history")
    if isinstance(hist, (list, tuple)) and len(hist) == 2:
        parts.append(f"history: the person answered {hist[1]} of this sender's last "
                     f"{hist[0]} messages" if isinstance(hist[1], int)
                     else f"history: {hist[0]} earlier messages from this sender, answered "
                          f"share {hist[1]}")
    text = str((extra or {}).get("full_text") or e.get("text") or "").strip()
    if text:
        parts.append("text:\n" + text)
    for k, v in sorted((extra or {}).items()):
        if k == "full_text" or v in (None, "", [], {}):
            continue
        body = "\n".join(str(x) for x in v) if isinstance(v, list) else \
            _in_words(v).lstrip("\n") if isinstance(v, dict) else str(v)
        parts.append(f"{k} (read beside the message):\n{body}")
    return "\n".join(parts)


def pages(lines: Sequence[str], page_chars: int) -> list[list[int]]:
    """Indexes of ``lines`` per page, every line on one page (one longer than a page is a
    page of its own, whole: never cut)."""
    out: list[list[int]] = []
    size = 0
    for i, ln in enumerate(lines):
        if out and size + len(ln) <= page_chars:
            out[-1].append(i)
            size += len(ln)
        else:
            out.append([i])
            size = len(ln)
    return out


SYSTEM = """You decide, for one person at a manufacturing company, which new events in their \
work deserve work that Autopilot prepares for them, and which kind. Prepared work always \
waits for the person: nothing is sent, paid or written before they confirm it.

Each event is listed once with the capabilities offered for it (their ids). Choose for each \
event exactly one offered capability, or "none". Prepare work only where this person would \
want it ready: something asked of them, owed by them, waiting on them or theirs to decide, \
read from the event's own words and facts, the person's notes and their preferences. \
Choose "none" for what needs nothing from them (a notice, a newsletter, an automatic message, \
mail meant for someone else, a thanks that needs no answer, something already done or that \
someone else will do). Never choose by a word alone: read what the event means.

Answer with JSON only:
{"decisions": [{"event": "<the event key>", "capability": "<an offered id or none>", \
"why": "<one or two plain sentences, as you would tell the person>", \
"evidence": ["<exact words copied from that event's listing>", ...], \
"title": "<for work chosen: what needs them, a few plain words of your own>", \
"when": "<for work chosen: now, today, soon or later>"SURE}]}
Every listed event gets one decision. Evidence is copied word for word from that event's \
listing (its text, subject or a field value) and is shown to the person with the work. \
For work chosen, the title, the why and the evidence are what the person sees on their \
"Needs you" list, as you wrote them; WHEN"""

SYSTEM = SYSTEM.replace("WHEN", needs_judgement.WHEN_PROMPT)
# the first read (a small model) says per event whether it is sure; what it is not sure of is
# read again by the strong model, whose answer stands (``Proposer.decide``)
FIRST = SYSTEM.replace("SURE", ', "sure": <true or false>') + """
"sure": false when the event needs a closer reading than yours (a stronger model then reads \
it); true when the reading is plain."""
SYSTEM = SYSTEM.replace("SURE", "")


def prompt_of(person: Person, offered: Mapping[str, str], lines: Sequence[str], *,
              page_no: int, page_count: int, preferences: str) -> str:
    who = person.name or person.owner
    head = [f"The person: {who}" + (f" ({', '.join(person.addresses)})" if person.addresses
                                    else "")]
    if person.roles:
        head.append("Their roles: " + ", ".join(person.roles))
    if person.notes is None:
        head.append("Notes about them: none could be read this time"
                    + (f" ({person.notes_said})" if person.notes_said else "") + ".")
    elif person.notes:
        head.append("Notes about them from the people map (their own corrections first):\n"
                    + "\n".join(f"- {n}" for n in person.notes))
    else:
        head.append("Notes about them: none kept yet.")
    if preferences.strip():
        head.append(preferences.strip())
    head.append("Capabilities:\n" + "\n".join(f"- {k}: {v}" for k, v in sorted(offered.items())))
    if page_count > 1:
        head.append(f"Events part {page_no} of {page_count} (every part is asked).")
    return "\n\n".join(head) + "\n\nEvents:\n\n" + "\n\n".join(lines)


def _json_of(text: str) -> Any:
    """The reply's first JSON object (prose or a second object after it is not read)."""
    text = (text or "").strip()
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in the reply")
    return json.JSONDecoder().raw_decode(text[start:])[0]


def parse(text: str, keyed: Mapping[str, tuple[Candidate, str]], refused: Counter, *,
          model: str = "", first: bool = False, reported: Optional[Counter] = None
          ) -> dict[str, Decision]:
    """key -> Decision for the events of this page. Refused (counted; permission and
    plumbing, never meaning): an unknown key, a capability not offered to that person. An
    event left out of the reply has no decision (it waits). Stated evidence not found word for
    word in the listing is reported (counted, kept on the decision as such), never relabelled:
    the model's reading stands. ``first``: the small model's read, whose ``sure`` is kept
    (anything but ``true`` is not sure)."""
    got: dict[str, Decision] = {}
    raw = _json_of(text)
    rows = raw.get("decisions") if isinstance(raw, Mapping) else None
    if not isinstance(rows, list):
        raise ValueError("no decisions list in the reply")
    for row in rows:
        if not isinstance(row, Mapping):
            refused["unreadable"] += 1
            continue
        key = str(row.get("event") or "").strip()
        if key not in keyed:
            refused["unknown_event"] += 1
            continue
        cand, line = keyed[key]
        cap = str(row.get("capability") or "").strip()
        why = " ".join(str(row.get("why") or "").split())
        sure = row.get("sure") is True if first else True
        if cap == NONE:
            got[key] = Decision(NONE, why, (), model, sure)
            continue
        if cap not in cand.offered:
            # not offered to this person (routing, business rule, opt-in): never prepared
            refused["capability_not_offered"] += 1
            got[key] = Decision(NONE, f"refused: {cap} is not offered for this event",
                                (), model, sure)
            continue
        listing = _norm(line)
        stated = [str(x) for x in row.get("evidence") or () if isinstance(x, str) and _norm(x)]
        unfound = tuple(x for x in stated if _norm(x) not in listing)
        if unfound or not stated:
            (refused if reported is None else reported)["evidence_not_in_event"] += 1
        when = str(row.get("when") or "").strip().lower()
        if needs_judgement.when_of(when) == needs_judgement.UNSTATED:
            # shown all the same, after the stated ones (``needs_judgement.order``), counted
            (refused if reported is None else reported)["when_unstated"] += 1
        got[key] = Decision(cap, why, tuple(x for x in stated if x not in unfound), model,
                            sure, unfound, " ".join(str(row.get("title") or "").split()), when)
    return got


# --------------------------------------------------------------------------- cost
def _usd(environ: Mapping[str, str], name: str, default: str) -> Decimal:
    try:
        v = Decimal(str(environ.get(name) or default))
    except (InvalidOperation, ValueError):
        LOG.warning("autopilot propose: %s is not a number; using %s", name, default)
        v = Decimal(default)
    return v


def et_day(now: datetime) -> str:
    return now.astimezone(ET).date().isoformat()


class Proposer:
    """The per-person model pass of one cycle. ``call(system, prompt)`` is the first read (a
    small model) and ``strong`` the reading of what the first read was not sure of; each
    returns the reply JSON (``alert_judge.claude_call`` shape: ``result``,
    ``total_cost_usd``). ``call`` None: no model, every event waits and the pass says so;
    ``strong`` None: the first read's decisions stand, counted (``strong_unavailable``).
    ``notes(owner) -> (list|None, said)`` and ``preferences(owner) -> str`` read the people
    map and the person's memory.

    The prompts, the listing, the reply's reading and where a decision is kept are methods
    (``_listing``, ``_prompt``, ``_parse``, ``_keep`` ...) so the open decider of step 3
    (``autopilot_decide.OpenDecider``) runs the same cascade, ceilings and back-off."""

    system_first = FIRST           # the first and middle reads (they say ``sure``)
    system_strong = SYSTEM         # the strong read (its reading stands)
    spend_key = SPEND
    note_key = NOTE
    backoff_prefix = BACKOFF_PREFIX
    feature = FEATURE

    def __init__(self, call: Optional[Callable[[str, str], Mapping[str, Any]]], *,
                 model: str = DEFAULT_MODEL,
                 strong: Optional[Callable[[str, str], Mapping[str, Any]]] = None,
                 strong_model: str = DEFAULT_STRONG,
                 middle: Optional[Callable[[str, str], Mapping[str, Any]]] = None,
                 middle_model: str = DEFAULT_MIDDLE,
                 run_usd: Decimal = Decimal(DEFAULT_RUN_USD),
                 day_usd: Decimal = Decimal(DEFAULT_DAY_USD),
                 page_chars: int = DEFAULT_PAGE_CHARS,
                 notes: Optional[Callable[[str], tuple[Optional[list[str]], str]]] = None,
                 preferences: Optional[Callable[[str], str]] = None,
                 context: Optional[Callable[[Mapping[str, Any], str],
                                            Mapping[str, Any]]] = None) -> None:
        self.call, self.model = call, model
        # what both reads get beside a message (``autopilot_offer.context_reader``; the
        # cycle sets it when None)
        self.context = context
        self.strong, self.strong_model = strong, strong_model
        self.middle, self.middle_model = middle, middle_model
        self.run_usd, self.day_usd, self.page_chars = run_usd, day_usd, page_chars
        self.notes = notes or (lambda owner: (None, "the people map is not connected here"))
        self.preferences = preferences or (lambda owner: "")

    # ------------------------------------------------------------------ decide
    def decide(self, queue: Any, candidates: Sequence[Candidate], registry: Mapping[str, Any],
               people: Mapping[str, Person], now: datetime) -> Pass:
        """Decide every candidate not decided before, per person: the first read over all
        their events (paged in full), then the strong model over the ones it was not sure
        of. The people are read in parallel (``WORKERS``; the model calls are the cycle's
        wait); a decision is kept in the queue's meta (``DECIDED_PREFIX`` + event id) once it
        stands, so an event once decided is never asked again ($0)."""
        out = Pass()
        stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        spend = queue.meta(self.spend_key) or {}
        day = et_day(now)
        try:
            day_spent = Decimal(str(spend.get("usd"))) if spend.get("day") == day \
                else Decimal("0")
        except (InvalidOperation, ValueError):
            day_spent = Decimal("0")
            out.refused["spend_note_unreadable"] += 1
        caps = self._catalogue(registry)
        by_owner: dict[str, list[Candidate]] = defaultdict(list)
        for c in candidates:
            done = self._done(queue, str(c.event.get("event_id")))
            if c.owner not in done:
                by_owner[c.owner].append(c)
        lock = threading.Lock()
        spent = [Decimal("0")]          # the cycle's cost so far, every worker's calls

        def ask(mine: Pass, call: Callable[[str, str], Mapping[str, Any]], system: str,
                model: str, person: Person, offered: Mapping[str, str], prefs: str,
                keyed: Mapping[str, tuple[Candidate, str]], keys: Sequence[str],
                first: bool, paid: bool = False, compact: bool = False
                ) -> Iterable[dict[str, Decision]]:
            """Each page's decisions as it is answered; a call that fails raises.
            ``compact``: the first read's own, smaller listing (``_compact``)."""
            paged = pages([keyed[k][1] for k in keys], self.page_chars)
            mine.pages += len(paged)
            for pno, idx in enumerate(paged, 1):
                with lock:
                    if spent[0] >= self.run_usd:
                        mine.ceiling = f"the cycle's ceiling (${self.run_usd}) is reached"
                        raise _Ceiling()
                    if day_spent + spent[0] >= self.day_usd:
                        mine.ceiling = f"the day's ceiling (${self.day_usd}) is reached"
                        raise _Ceiling()
                page_keys = [keys[i] for i in idx]
                prompt = self._prompt(person, offered, [keyed[k][1] for k in page_keys],
                                      page_no=pno, page_count=len(paged), preferences=prefs,
                                      events=[keyed[k][0] for k in page_keys],
                                      compact=compact)
                mine.chars += len(system) + len(prompt)
                try:
                    reply = call(system, prompt)
                    mine.calls += 1
                    mine.strong_calls += 1 if paid or not first else 0
                    cost = _cost(reply, mine)
                    mine.cost_usd += cost
                    with lock:
                        spent[0] += cost
                    got = self._parse(str(reply.get("result") or ""),
                                      {k: keyed[k] for k in page_keys}, mine.refused,
                                      model=model, first=first, reported=mine.reported)
                except Exception as exc:  # noqa: BLE001 - the person waits, alarmed
                    raise _Failed(f"{model} part {pno}: {type(exc).__name__}: "
                                  f"{str(exc)[:160]}") from None
                if len(page_keys) > len(got):
                    mine.refused["undecided"] += len(page_keys) - len(got)
                yield got

        def one(owner: str, person: Person, prefs: str,
                first_read: Callable[[str, str], Mapping[str, Any]]
                ) -> tuple[Pass, dict[str, Decision], dict[str, Candidate], str]:
            """One person's pass, run in a worker: (counts, key -> decision that stands,
            key -> candidate, the failure or ''). Writes nothing (the queue is the caller's)."""
            mine = Pass()
            cands = by_owner[owner]
            # both reads get the same listing: the event with what is read beside a message
            # (the conversation before it, its full words, files, the orders it names); the
            # first read without it marked most messages unsure (12-08 pilot: 82 of 132 to
            # the strong model)
            extras = {f"E{i + 1}": (c, self._context(c, owner, mine))
                      for i, c in enumerate(cands)}
            keyed = {k: (c, self._listing(k, c, x)) for k, (c, x) in extras.items()}
            # the first read's listing (``_compact``; step 2: the same as the others')
            brief = {k: (c, self._compact(k, c, x, keyed[k][1]))
                     for k, (c, x) in extras.items()}
            offered = self._offered(cands, caps)
            offered_brief = self._offered_compact(offered)
            stands: dict[str, Decision] = {}
            unsure: dict[str, Decision] = {}
            failed = ""
            try:
                for got in ask(mine, first_read, self.system_first, self.model, person,
                               offered_brief, prefs, brief, list(keyed), True,
                               compact=True):
                    stands.update({k: d for k, d in got.items() if d.sure})
                    unsure.update({k: d for k, d in got.items() if not d.sure})
                if unsure and self.middle is not None:
                    # the middle read: what it is sure of stands, the rest goes on
                    mine.middle_events += len(unsure)
                    still: dict[str, Decision] = {}
                    for got in ask(mine, self.middle, self.system_first, self.middle_model,
                                   person,
                                   offered, prefs, keyed, list(unsure), True, paid=True):
                        stands.update({k: d for k, d in got.items() if d.sure})
                        still.update({k: d for k, d in got.items() if not d.sure})
                    unsure = still
                # what the strong model reads (step 2: what is still unsure; the open
                # decider: work that would prepare a write, ``autopilot_decide``)
                stands, unsure = self._to_strong(stands, unsure, mine)
                strong = self.strong
                if unsure and strong is None:
                    mine.refused["strong_unavailable"] += len(unsure)
                    stands.update(unsure)            # the first read stands, counted
                elif unsure and strong is not None:
                    mine.strong_events += len(unsure)
                    for got in ask(mine, strong, self.system_strong, self.strong_model,
                                   person, offered,
                                   prefs, keyed, list(unsure), False):
                        stands.update(got)
            except _Failed as exc:
                failed = str(exc)
            except _Ceiling:
                pass
            return mine, stands, {k: v[0] for k, v in keyed.items()}, failed

        todo = []
        for owner in sorted(by_owner):
            out.people += 1
            out.events += len(by_owner[owner])
            first_read = self.call
            if first_read is None:
                out.failed.append(f"{owner}: the model pass is off ({MODEL_ENV} unset): nothing "
                                  "is prepared, the events wait")
                continue
            until = queue.meta(self.backoff_prefix + owner) or {}
            if until.get("until") and str(until["until"]) > stamp:
                out.backed_off += 1
                continue
            person = people.get(owner) or Person(owner, "", (), (), None, "unknown person")
            notes, said = self._notes(owner, out)
            person = Person(person.owner, person.name, person.addresses, person.roles,
                            notes, said)
            todo.append((owner, person, self._prefs(owner, out), first_read))
        if todo:
            with ThreadPoolExecutor(max_workers=min(WORKERS, len(todo)),
                                    thread_name_prefix="propose") as pool:
                done_all = list(pool.map(lambda job: (job[0], one(*job)), todo))
            for owner, (mine, stands, cands_of, failed) in done_all:
                out.merge(mine)
                self._keep(queue, owner, cands_of, stands, now)
                out.decided += len(stands)
                out.proposed += sum(1 for d in stands.values() if self._is_work(d))
                if failed:
                    out.failed.append(f"{owner}: {failed}")
                    self._back_off(queue, owner, now)
                elif not mine.ceiling:
                    with queue.conn:
                        queue.conn.execute("DELETE FROM meta WHERE key = ?",
                                           (self.backoff_prefix + owner,))
        with queue.conn:
            queue.set_meta(self.spend_key, {"day": day, "usd": str(day_spent + out.cost_usd)})
            queue.set_meta(self.note_key, out.as_json(stamp))
        if out.failed or out.ceiling:
            LOG.warning("%s: %s", self.feature, json.dumps(out.as_json(stamp), default=str))
        return out

    # ------------------------------------------------------------------ hooks (step 3)
    def _catalogue(self, registry: Mapping[str, Any]) -> dict[str, str]:
        return catalogue(registry)

    def _offered(self, cands: Sequence[Candidate], caps: Mapping[str, str]) -> dict[str, str]:
        return {cap: caps.get(cap, cap) for c in cands for cap in c.offered}

    def _listing(self, key: str, cand: Candidate, extra: Mapping[str, Any]) -> str:
        return line_of(key, cand, extra)

    def _compact(self, key: str, cand: Candidate, extra: Mapping[str, Any], full: str) -> str:
        return full

    def _offered_compact(self, offered: Mapping[str, str]) -> Mapping[str, str]:
        return offered

    def _to_strong(self, stands: dict[str, Any], unsure: dict[str, Any], mine: Pass
                   ) -> tuple[dict[str, Any], dict[str, Any]]:
        return stands, unsure

    def _prompt(self, person: Person, offered: Mapping[str, str], lines: Sequence[str], *,
                page_no: int, page_count: int, preferences: str,
                events: Sequence[Candidate] = (), compact: bool = False) -> str:
        return prompt_of(person, offered, lines, page_no=page_no, page_count=page_count,
                         preferences=preferences)

    def _parse(self, text: str, keyed: Mapping[str, tuple[Candidate, str]], refused: Counter,
               *, model: str, first: bool, reported: Counter) -> dict[str, Any]:
        return parse(text, keyed, refused, model=model, first=first, reported=reported)

    def _done(self, queue: Any, event_id: str) -> Mapping[str, Any]:
        return decided(queue, event_id)

    @staticmethod
    def _is_work(d: Any) -> bool:
        return d.capability != NONE

    def _context(self, cand: Candidate, owner: str, mine: Pass) -> Mapping[str, Any]:
        if self.context is None:
            return {}
        try:
            return self.context(cand.event, owner) or {}
        except Exception as exc:  # noqa: BLE001 - read alone, counted (never silent)
            mine.reported[f"context_unreadable:{type(exc).__name__}"] += 1
            return {}

    def _notes(self, owner: str, out: Pass) -> tuple[Optional[list[str]], str]:
        try:
            notes, said = self.notes(owner)
        except Exception as exc:  # noqa: BLE001 - said to the model and counted, never silent
            notes, said = None, f"unreadable: {type(exc).__name__}"
        if notes is None:
            out.notes_unread += 1
        return notes, said

    def _prefs(self, owner: str, out: Pass) -> str:
        try:
            return self.preferences(owner) or ""
        except Exception as exc:  # noqa: BLE001 - said to the model and counted
            out.refused["preferences_unreadable"] += 1
            return f"Their remembered preferences could not be read ({type(exc).__name__})."

    def _keep(self, queue: Any, owner: str, cands: Mapping[str, Candidate],
              got: Mapping[str, Decision], now: datetime) -> None:
        """The decision per event (the cycle's, until the event is processed), and every
        event the model chose work for as one of the person's needs
        (``needs_judgement.keep``: what Home's "Needs you" shows, kept after the event; a
        role's shared list's under the role, read by each member)."""
        with queue.conn:
            for key, d in got.items():
                event = cands[key].event
                eid = str(event.get("event_id"))
                have = decided_raw(queue, eid)
                have[owner] = d.as_json()
                queue.set_meta(DECIDED_PREFIX + eid, have)
                if d.capability != NONE:
                    # a role's shared list (``pool:<role>``) is kept once, for the role: each
                    # member reads it on their Needs you (``operator_api.needs_you``)
                    needs_judgement.keep(queue.conn, owner, event, d.as_json(), now)

    def _back_off(self, queue: Any, owner: str, now: datetime) -> None:
        prior = queue.meta(self.backoff_prefix + owner) or {}
        minutes = min(int(prior.get("minutes") or BACKOFF_MINUTES // 2) * 2,
                      BACKOFF_MAX_MINUTES)
        minutes = max(minutes, BACKOFF_MINUTES)
        until = (now + timedelta(minutes=minutes)).astimezone(timezone.utc)
        with queue.conn:
            queue.set_meta(self.backoff_prefix + owner, {
                "minutes": minutes, "until": until.strftime("%Y-%m-%dT%H:%M:%SZ")})


class _Ceiling(Exception):
    pass


class _Failed(Exception):
    pass


def _cost(reply: Mapping[str, Any], out: Pass) -> Decimal:
    raw = reply.get("total_cost_usd") if isinstance(reply, Mapping) else None
    try:
        if raw is None:
            raise InvalidOperation("no total_cost_usd")
        return Decimal(str(raw))
    except (InvalidOperation, ValueError):
        out.refused["cost_unstated"] += 1      # the pass's cost is then a floor, and says so
        return Decimal("0")


def decided_raw(queue: Any, event_id: str) -> dict[str, Any]:
    got = queue.meta(DECIDED_PREFIX + event_id)
    return dict(got) if isinstance(got, Mapping) else {}


def decided(queue: Any, event_id: str) -> dict[str, Decision]:
    """owner -> the model's decision kept for an event."""
    out = {}
    for owner, raw in decided_raw(queue, event_id).items():
        d = Decision.of(raw)
        if d is not None:
            out[owner] = d
    return out


def from_environ(environ: Optional[Mapping[str, str]] = None, *,
                 state_dir: Any = None) -> Optional[Proposer]:
    """The live proposer: ``claude -p`` on the Workbench config (``alert_judge.claude_call``,
    ledger feature ``autopilot_propose``), the people map's notes and the person's memory
    read from ``state_dir``. None when ``PLX_AUTOPILOT_PROPOSE_MODEL`` is unset or ``off``
    (a test's environment never calls a model; the autopilot units set it): the cycle then
    prepares nothing, every event waits, and the ``autopilot_propose`` alarm says the model
    pass is off (nothing else decides)."""
    from . import alert_judge
    env = os.environ if environ is None else environ
    model = str(env.get(MODEL_ENV) or "").strip()
    if not model or model.lower() in ("off", "none", "0"):
        return None
    try:
        page_chars = int(env.get(PAGE_CHARS_ENV) or DEFAULT_PAGE_CHARS)
    except ValueError:
        page_chars = DEFAULT_PAGE_CHARS
    strong = str(env.get(STRONG_ENV) or DEFAULT_STRONG).strip() or DEFAULT_STRONG
    middle = str(env.get(MIDDLE_ENV) or DEFAULT_MIDDLE).strip() or DEFAULT_MIDDLE
    middle_on = middle.lower() not in ("off", "none", "0")
    return Proposer(alert_judge.claude_call(model, feature=FEATURE), model=model,
                    strong=alert_judge.claude_call(strong, feature=FEATURE),
                    strong_model=strong,
                    middle=alert_judge.claude_call(middle, feature=FEATURE) if middle_on
                    else None, middle_model=middle if middle_on else "",
                    run_usd=_usd(env, RUN_USD_ENV, DEFAULT_RUN_USD),
                    day_usd=_usd(env, DAY_USD_ENV, DEFAULT_DAY_USD), page_chars=page_chars,
                    notes=live_notes(state_dir), preferences=live_preferences(state_dir))


# set by the process that opens the API's notebook (``operator_api.autopilot_context
# .register``, as ``operator_api.alert_judge_cli`` does for the alert judge): state dir ->
# owner -> (notes or None, what to say). ``operating`` never imports ``operator_api``.
NOTES_FACTORY: Optional[Callable[[Any], Callable[[str], tuple[Optional[list[str]], str]]]] = None


def live_notes(state_dir: Any) -> Callable[[str], tuple[Optional[list[str]], str]]:
    """The people map's live notes about a person, read by ``NOTES_FACTORY``; none set (a
    process that did not open the notebook): every person is read without notes, said to
    the model and counted (``notes_unread``)."""
    factory = NOTES_FACTORY
    if factory is None:
        return lambda owner: (None, "the people map is not open in this process")
    return factory(state_dir)


def live_preferences(state_dir: Any) -> Callable[[str], str]:
    """The person's remembered preferences (``autopilot_memory.memory_context_for_reader``:
    their own, their role's, the company's, in that order)."""
    from pathlib import Path

    def prefs(owner: str) -> str:
        if owner.startswith("pool:"):
            return ""
        from . import autopilot_memory as am
        held: dict[str, Any] = {}
        text = am.memory_context_for_reader(
            owner, state_dir=Path(state_dir) if state_dir is not None else None, held=held)
        return ("Their remembered preferences:\n" + text) if text.strip() else ""
    return prefs


# --------------------------------------------------------------------------- alarms
def checks(state_dir: Any, now: datetime) -> list[dict[str, Any]]:
    """``autopilot_propose``: the last pass hit a spend ceiling, a person's call failed or a
    person still waits after one (their events wait); ``autopilot_limits``: the last cycle hit the hourly cap per person or
    the events-per-cycle limit (the rest wait). A note older than a day: nothing (the cycle's
    own unit alarms cover a cycle that stopped)."""
    import contextlib
    import sqlite3
    from pathlib import Path
    from .autopilot_queue import QUEUE_FILE
    from .ops_health import _check, _ro
    path = Path(state_dir) / "autopilot" / QUEUE_FILE
    if not path.is_file():
        return []
    out = []
    try:
        with contextlib.closing(_ro(path)) as conn:
            rows = dict(conn.execute("SELECT key, value FROM meta WHERE key IN (?, ?, ?)",
                                     (NOTE, LIMITS_NOTE, "decide_note")).fetchall())
        notes = {k: json.loads(v) for k, v in rows.items()}
    except (sqlite3.Error, ValueError):
        return [_check("autopilot_propose", None, 0, None, "checks",
                       "the autopilot queue's proposal note is unreadable")]
    note = notes.get(NOTE)
    if isinstance(note, Mapping) and _fresh(note.get("at"), now):
        failed = int(note.get("failed_count") or 0)
        waits = int(note.get("backed_off") or 0)
        bad = bool(note.get("ceiling")) or failed > 0 or waits > 0
        detail = "; ".join(x for x in (
            str(note.get("ceiling") or ""),
            f"{failed} model call(s) failed: {'; '.join(note.get('failed') or [])[:200]}"
            if failed else "",
            f"{waits} person(s) waiting after a failed call" if waits else "") if x) or \
            f"{note.get('decided')} decided, {note.get('proposed')} proposed, " \
            f"${note.get('cost_usd')}"
        out.append(_check("autopilot_propose", failed, 0, bad, "calls", detail))
    lim = notes.get(LIMITS_NOTE)
    if isinstance(lim, Mapping) and _fresh(lim.get("at"), now):
        hit = {k: v for k, v in (lim.get("hit") or {}).items() if v}
        out.append(_check("autopilot_limits", sum(int(v) for v in hit.values()), 0,
                          bool(hit), "events",
                          ", ".join(f"{k} {v}" for k, v in sorted(hit.items()))
                          or "no limit hit"))
    from . import autopilot_decide      # step 3's pass, when its switch is not off
    out += autopilot_decide.checks(notes.get(autopilot_decide.NOTE), now, _check)
    return out


def _fresh(at: Any, now: datetime) -> bool:
    try:
        t = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return False
    return now - t <= timedelta(days=1)
