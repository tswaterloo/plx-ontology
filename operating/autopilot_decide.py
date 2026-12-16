"""Autopilot step 3: the model decides, per person, whether a new event leaves them work, what
kind of work it is (in its own words, from no fixed list) and what Autopilot should prepare
(owner 12-08: the model decides what data means and what deserves work; fixed rules only for
permissions, safety and plumbing). Switch ``PLX_AUTOPILOT_DECIDE``:

* ``off`` (default; any value not understood is ``off``, said in the cycle's summary and
  counted): step 2 alone (``autopilot_propose``: the model chooses among the registry's
  capabilities offered for the event).
* ``shadow``: step 2 still decides and prepares; this pass reads the same people's same events
  beside it and keeps each of its decisions next to step 2's in ``decide_shadow`` (nothing
  prepared, nothing on Needs you). ``report`` counts agree / model-only / production-only.
* ``on``: this pass decides. A decision's ``prepare`` names the tools (the handlers that do
  real system prep, each described by its own docstring) to run; a tool runs through the
  capability that has that handler and is offered to the person for the event (routing,
  business rule, opt-in: unchanged), so the item, its journal, undo and every write gate
  (``autopilot_write_rules.json``: confirm, no money, gated writes) stay as they are. Work
  with no tool that can run for it is kept on the person's Needs you with the model's kind
  and title (``TODO``); nothing is prepared for it.

What the model reads per person (one call per page; every event paged in full): who they are
(name, addresses, roles), the people map's notes about them (the org notebook's role card among
them), their remembered preferences, their recent work (their own sent mail of the last
``PLX_AUTOPILOT_DECIDE_RECENT_DAYS`` days, every one; their open Autopilot items and Needs-you
rows) and each event with what the step-2 pass reads beside a message (the conversation
before it, its full words, files, the orders it names). The tools are listed whole.

Cost plumbing (stated and alarmed, never meaning): the same cascade as step 2 (a small model
reads every event first and says whether it is sure; a middle model the unsure ones; the
strong model what is still unsure), its own spend (``decide_spend``) under its own ceilings
(``PLX_AUTOPILOT_DECIDE_RUN_USD`` per cycle, ``..._DAY_USD`` per US Eastern day; defaults those
of step 2); reached: the rest wait and the ``autopilot_decide`` alarm fires. An event decided
once is never asked again.

Refused and counted (plumbing and permission, never meaning): an unknown event key; a tool that
is not in the list; a tool whose handler cannot read this event (its record or event type);
a tool not offered to this person (business rule, role, opt-in). A refused tool never runs; the
decision's work still stands. Stated evidence not found in the listing is reported.

Evidence: isolated-fixture (``operating/tests/test_autopilot_decide.py``); the shadow comparison
on 12-08's real events is a measurement run on a Spark, not live-verified.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import inspect
import json
import logging
import os
import threading
from typing import Any, Callable, Mapping, Optional, Sequence

from . import autopilot_propose as pp
from . import needs_judgement
from . import org_raci

LOG = logging.getLogger("operating.autopilot_decide")

MODE_ENV = "PLX_AUTOPILOT_DECIDE"
MODES = ("off", "shadow", "on")
RUN_USD_ENV = "PLX_AUTOPILOT_DECIDE_RUN_USD"
DAY_USD_ENV = "PLX_AUTOPILOT_DECIDE_DAY_USD"
RECENT_DAYS_ENV = "PLX_AUTOPILOT_DECIDE_RECENT_DAYS"
DEFAULT_RECENT_DAYS = 7
FEATURE = "autopilot_decide"
NOTE = "decide_note"
SPEND = "decide_spend"
BACKOFF_PREFIX = "decide_backoff:"
TODO = "to_do"         # work the model named that no offered tool prepares: Needs you only
SHADOW_TABLE = "decide_shadow"


def mode(environ: Optional[Mapping[str, str]] = None) -> tuple[str, str]:
    """(mode, what was not understood): a value not in ``MODES`` is ``off`` (fail closed),
    said back so the cycle's summary shows it."""
    env = os.environ if environ is None else environ
    raw = str(env.get(MODE_ENV) or "off").strip().lower()
    if raw in MODES:
        return raw, ""
    LOG.warning("%s=%r is not one of %s: off", MODE_ENV, raw, "/".join(MODES))
    return "off", raw


# --------------------------------------------------------------------------- tools
@dataclass(frozen=True)
class Tool:
    name: str               # the handler's name (``autopilot_handlers.HANDLERS``)
    does: str               # its docstring's first paragraph: what it prepares
    reads: tuple[str, ...]  # the event and record types it can read (registry routing)


def describe(handler: str) -> str:
    """What a handler prepares: the first paragraph of its own docstring (the one
    definition); '' when it has none (then it is not offered as a tool, see ``tools``)."""
    from . import autopilot_handlers
    fn: Any = autopilot_handlers.HANDLERS.get(handler)
    resolve = getattr(fn, "resolve", None)   # a lazy handler: its own function's docstring
    if callable(resolve):
        fn = resolve()
    doc = inspect.getdoc(fn) if fn is not None else None
    return " ".join((doc or "").split("\n\n")[0].split())


def tools(registry: Mapping[str, Any]) -> tuple[dict[str, Tool], list[str]]:
    """(tool name -> Tool, handlers left out for having no description). A tool per handler
    of the registry's enabled capabilities; what it reads is the union of their routing."""
    reads: dict[str, list[str]] = {}
    for ap in registry.get("autopilots") or ():
        if ap.get("enabled") is False:
            continue
        types = (ap.get("when") or {}).get("object_type_in") or ()
        said = str(ap["on"]) + (f" on {', '.join(types)}" if types else "")
        reads.setdefault(str(ap["handler"]), [])
        if said not in reads[ap["handler"]]:
            reads[ap["handler"]].append(said)
    out, undescribed = {}, []
    for name, where in reads.items():
        does = describe(name)
        if not does:
            undescribed.append(name)
            continue
        out[name] = Tool(name, does, tuple(where))
    return out, undescribed


def runs_for(tool: str, cand: pp.Candidate, registry: Mapping[str, Any]
             ) -> tuple[Optional[str], str]:
    """(the capability that runs ``tool`` for this person's event, or None with why): one of
    the capabilities offered to them for it whose handler is the tool, the registry's order,
    a fallback last. Why none: ``tool_cannot_read_event`` (no enabled capability with that
    handler routes the event) or ``tool_not_offered`` (business rule, role, opt-in)."""
    aps = [a for a in registry.get("autopilots") or () if a.get("handler") == tool
           and a.get("enabled") is not False]
    if not any(pp.routes(a, cand.event) for a in aps):
        return None, "tool_cannot_read_event"
    mine = [a for a in aps if a["id"] in cand.offered]
    mine.sort(key=lambda a: bool(a.get("fallback")))
    return (mine[0]["id"], "") if mine else (None, "tool_not_offered")


# --------------------------------------------------------------------------- decision
@dataclass(frozen=True)
class OpenDecision:
    work: bool
    why: str
    kind: str = ""
    title: str = ""
    when: str = ""
    evidence: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()         # the tools the model asked for
    runs: tuple[str, ...] = ()          # the capabilities that run them for this person
    refused: tuple[str, ...] = ()       # "tool: why" for each tool that does not run
    model: str = ""
    sure: bool = True
    unfound: tuple[str, ...] = ()
    activity: str = ""                  # the RACI activity the work is (``org_raci``), if any

    @property
    def capability(self) -> str:
        """Step 2's shape: the first capability that runs, else ``TODO`` for work, else none."""
        if not self.work:
            return pp.NONE
        return self.runs[0] if self.runs else TODO

    def as_json(self) -> dict[str, Any]:
        return {"work": self.work, "why": self.why, "model": self.model,
                **({"kind": self.kind} if self.kind else {}),
                **({"title": self.title} if self.title else {}),
                **({"when": self.when} if self.when else {}),
                **({"evidence": list(self.evidence)} if self.evidence else {}),
                **({"tools": list(self.tools)} if self.tools else {}),
                **({"runs": list(self.runs)} if self.runs else {}),
                **({"refused": list(self.refused)} if self.refused else {}),
                **({"evidence_not_in_event": list(self.unfound)} if self.unfound else {}),
                **({"activity": self.activity} if self.activity else {})}

    def as_step2(self) -> pp.Decision:
        return pp.Decision(self.capability, self.why, self.evidence, self.model, True,
                           self.unfound, self.title, self.when, self.kind)


SYSTEM = """You read, for one person at a manufacturing company, each new event in their work \
and decide whether it leaves them work, what kind of work, and what Autopilot should get ready \
for them. Prepared work always waits for the person: nothing is sent, paid or written before \
they confirm it.

Read each event with who the person is (their role and notes), their recent work and \
preferences. There is work when something is asked of them, owed by them, waiting on them or \
theirs to decide or do, read from the event's own words and facts. There is none for what \
needs nothing from them (a notice, a newsletter, an automatic message, something meant for \
someone else, a thanks that needs no answer, something already done or that someone else will \
do). Never decide by a word alone: read what the event means for this person.

The company's RACI matrix lists its activities after the tools (who does each, decides it, is \
asked and is told), and the person's own part in it is with their notes. For each piece of work, \
look through the activities and name in "activity" the one the work is or touches (a count \
discrepancy, a batch to plan, a formula to adjust, a supplier to set up); the person is then \
shown who does it, who decides and who should know. The matrix never takes work away from the \
person: what an event asks of them, or leaves waiting on them, is theirs whatever the matrix \
says; it tells who else does, decides or should know, and what the person may hold that no one \
asked them directly.

For work, name its kind in your own words (a few plain words, as the person would say it), and \
list in "prepare" the tools below that would get it ready (none when no tool fits: the work \
then shows on their list with your title). Only tools from the list; a tool only for an event \
it can read.

Answer with JSON only:
{"decisions": [{"event": "<the event key>", "work": <true or false>, \
"why": "<one or two plain sentences, as you would tell the person>", \
"kind": "<for work: its kind, your own words>", \
"title": "<for work: what needs them, a few plain words>", \
"when": "<for work: now, today, soon or later>", \
ACTIVITY, \
"prepare": ["<tool name>", ...], \
"evidence": ["<exact words copied from that event's listing>", ...]SURE}]}
Every listed event gets one decision. Evidence is copied word for word from that event's \
listing (its text, subject or a field value) and is shown to the person with the work. For \
work, the kind, title, why and evidence are what the person sees, as you wrote them; WHEN"""
SYSTEM = SYSTEM.replace("WHEN", needs_judgement.WHEN_PROMPT).replace(
    "ACTIVITY", org_raci.ACTIVITY_REPLY)
FIRST = SYSTEM.replace("SURE", ', "sure": <true or false>') + """
"sure": true when what is listed lets you tell whether there is work for them and what it is; \
false only when it does not (a stronger model then reads the same listing)."""
SYSTEM = SYSTEM.replace("SURE", "")


def tool_block(tool_list: Mapping[str, str]) -> str:
    return "Tools Autopilot can run:\n" + "\n".join(
        f"- {k}: {v}" for k, v in sorted(tool_list.items()))


def prompt_of(person: pp.Person, tool_list: Mapping[str, str], recent: str,
              lines: Sequence[str], *, page_no: int, page_count: int, preferences: str,
              raci: str = "") -> str:
    who = person.name or person.owner
    head = [f"The person: {who}" + (f" ({', '.join(person.addresses)})" if person.addresses
                                    else "")]
    if person.roles:
        head.append("Their roles: " + ", ".join(person.roles))
    if person.notes is None:
        head.append("Notes about them: none could be read this time"
                    + (f" ({person.notes_said})" if person.notes_said else "") + ".")
    elif person.notes:
        head.append("Notes about them from the people map and the org notebook (their own "
                    "corrections first):\n" + "\n".join(f"- {n}" for n in person.notes))
    else:
        head.append("Notes about them: none kept yet.")
    if raci:
        head.append(raci)
    if preferences.strip():
        head.append(preferences.strip())
    head.append(recent.strip())
    if tool_list:
        head.append(tool_block(tool_list))
    if page_count > 1:
        head.append(f"Events part {page_no} of {page_count} (every part is asked).")
    return "\n\n".join(h for h in head if h) + "\n\nEvents:\n\n" + "\n\n".join(lines)


def parse(text: str, keyed: Mapping[str, tuple[pp.Candidate, str]], refused: Counter, *,
          registry: Mapping[str, Any], known: Mapping[str, Tool], model: str = "",
          first: bool = False, reported: Optional[Counter] = None,
          matrix: Optional[org_raci.Matrix] = None) -> dict[str, OpenDecision]:
    """key -> OpenDecision for the events of this page. An unknown key is refused; a tool not
    in ``known``, one that cannot read the event or is not offered to the person is refused
    for running (counted, kept on the decision as ``refused``) and the work stands. An event
    left out of the reply has no decision (it waits). An ``activity`` the matrix does not
    hold is reported (``activity_unknown``) and left off; the work stands."""
    said = reported if reported is not None else refused
    got: dict[str, OpenDecision] = {}
    raw = pp._json_of(text)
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
        work = row.get("work")
        if not isinstance(work, bool):
            # neither true nor false: no decision, the event waits (never read as either)
            refused["work_unstated"] += 1
            continue
        why = " ".join(str(row.get("why") or "").split())
        sure = row.get("sure") is True if first else True
        if not work:
            got[key] = OpenDecision(False, why, model=model, sure=sure)
            continue
        asked = [str(t).strip() for t in row.get("prepare") or () if str(t).strip()]
        runs, refusals = [], []
        for t in dict.fromkeys(asked):
            if t not in known:
                refused["unknown_tool"] += 1
                refusals.append(f"{t}: unknown_tool")
                continue
            cap, why_not = runs_for(t, cand, registry)
            if cap is None:
                refused[why_not] += 1
                refusals.append(f"{t}: {why_not}")
            elif cap not in runs:
                runs.append(cap)
        listing = pp._norm(line)
        stated = [str(x) for x in row.get("evidence") or () if isinstance(x, str) and pp._norm(x)]
        unfound = tuple(x for x in stated if pp._norm(x) not in listing)
        if unfound or not stated:
            said["evidence_not_in_event"] += 1
        when = str(row.get("when") or "").strip().lower()
        if needs_judgement.when_of(when) == needs_judgement.UNSTATED:
            said["when_unstated"] += 1
        kind = " ".join(str(row.get("kind") or "").split())
        if not kind:
            said["kind_unstated"] += 1
        activity, bad = org_raci.activity_of(row.get("activity"), matrix)
        if bad:
            said[bad] += 1
        got[key] = OpenDecision(True, why, kind, " ".join(str(row.get("title") or "").split()),
                                when, tuple(x for x in stated if x not in unfound),
                                tuple(dict.fromkeys(asked)), tuple(runs), tuple(refusals),
                                model, sure, unfound, activity)
    return got


# --------------------------------------------------------------------------- the pass
class OpenDecider(pp.Proposer):
    """Step 2's cascade, ceilings, paging and back-off (``autopilot_propose.Proposer``) with
    this module's prompt, listing and reading. ``shadow``: decisions are kept only in
    ``decide_shadow`` beside step 2's; else they are the cycle's decisions (step 2's shape,
    ``OpenDecision.as_step2``) and work goes on Needs you. ``recent``: the person's recent work
    (``RecentWork``). ``flags(events) -> {event_id: why}``: what the data itself marks as mail
    or chat no person wrote (``data_flags``); those pairs are decided "no work" by the data,
    said as such, and no model reads them.

    Cost (coordinator's ask; measured on 12-08: the whole week's sent mail made
    the middle model's calls 74% of the cost): every read gets the event as step 2 lists it
    (its words, the conversation before it, files, the orders it names), the person's notes
    and the ``COMPACT_SENT`` of their own sent mail nearest these events (said as such); the
    first read (a small model) gets each tool's first sentence, the closer reads the whole
    description. What the first read is not sure of goes to the middle model; the strong
    model reads only work that would prepare a system write
    (``autopilot_handlers.PREPARES_WRITES``), and what the middle model is still unsure of
    when no write is at stake stands as its reading (counted ``middle_unsure_stood``)."""

    system_first = FIRST
    system_strong = SYSTEM
    spend_key = SPEND
    note_key = NOTE
    backoff_prefix = BACKOFF_PREFIX
    feature = FEATURE

    def __init__(self, call: Any, *, shadow: bool = False, recent: Any = None,
                 flags: Optional[Callable[[Sequence[Mapping[str, Any]]], Mapping[str, str]]]
                 = None, raci: Optional[Callable[[], tuple[Any, str]]] = None,
                 **kw: Any) -> None:
        super().__init__(call, **kw)
        # the company's RACI matrix, read once per cycle (``org_raci.cached_matrix``)
        self.raci_reader = raci or org_raci.cached_matrix
        self.shadow = shadow
        self.recent = recent
        self.flags = flags
        self._registry: Mapping[str, Any] = {}
        self._raci: Optional[org_raci.Matrix] = None
        self._known: dict[str, Tool] = {}
        self._recent_said: dict[str, str] = {}
        self._lock = threading.Lock()
        self.undescribed: list[str] = []

    # ------------------------------------------------------------------ the data's own marks
    def decide(self, queue: Any, candidates: Sequence[pp.Candidate], registry: Mapping[str, Any],
               people: Mapping[str, pp.Person], now: datetime) -> pp.Pass:
        flagged: Mapping[str, str] = {}
        unreadable = ""
        if self.flags is not None and candidates:
            try:
                flagged = self.flags([c.event for c in candidates]) or {}
            except Exception as exc:  # noqa: BLE001 - every pair goes to the model, said
                LOG.warning("autopilot decide: the data's marks unreadable: %s", exc)
                unreadable = type(exc).__name__
        rest = [c for c in candidates if str(c.event.get("event_id")) not in flagged]
        out = super().decide(queue, rest, registry, people, now)
        mine: dict[str, dict[str, Any]] = {}
        for n, c in enumerate(candidates):
            eid = str(c.event.get("event_id"))
            if eid in flagged and c.owner not in self._done(queue, eid):
                mine.setdefault(c.owner, {})[f"D{n}"] = c
        for owner, cands in mine.items():
            self._keep(queue, owner, cands, {k: OpenDecision(False, flagged[str(
                c.event.get("event_id"))], model="data") for k, c in cands.items()}, now)
            out.decided += len(cands)
            out.reported["data_marked_no_person"] += len(cands)
        if unreadable:
            out.reported[f"data_marks_unreadable:{unreadable}"] += 1
        if mine or unreadable:
            with queue.conn:
                queue.set_meta(self.note_key, out.as_json(
                    now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
        return out

    # ------------------------------------------------------------------ hooks
    def _catalogue(self, registry: Mapping[str, Any]) -> dict[str, str]:
        self._registry = registry
        self._known, self.undescribed = tools(registry)
        if self.undescribed:
            LOG.warning("autopilot decide: handlers with no description are not offered: %s",
                        ", ".join(self.undescribed))
        self._recent_said = {}
        # the tools are the same for every person: they ride in the system prompt, the part
        # of each call the model's prompt cache keeps (the first and middle reads get each
        # tool's first sentence, the strong read the whole description)
        brief = {t.name: f"{first_sentence(t.does)} (reads: {'; '.join(t.reads)})"
                 for t in self._known.values()}
        whole = {t.name: f"{t.does} (reads: {'; '.join(t.reads)})"
                 for t in self._known.values()}
        # the company's RACI activities, the same for everyone (``org_raci``): in the cached
        # system prompt; each person's own part rides with their notes (``_prompt``)
        self._raci, raci_said = self.raci_reader()
        raci = org_raci.activity_block(self._raci, raci_said)
        self.system_first = FIRST + "\n\n" + tool_block(brief) + "\n\n" + raci
        self.system_strong = SYSTEM + "\n\n" + tool_block(whole) + "\n\n" + raci
        return whole

    def _offered(self, cands: Sequence[pp.Candidate], caps: Mapping[str, str]
                 ) -> dict[str, str]:
        return {}                            # the tools are in the system prompt

    def _listing(self, key: str, cand: pp.Candidate, extra: Mapping[str, Any]) -> str:
        return pp.line_of(key, cand, extra, head=f"[{key}]")

    def _to_strong(self, stands: dict[str, Any], unsure: dict[str, Any], mine: pp.Pass
                   ) -> tuple[dict[str, Any], dict[str, Any]]:
        if self.middle is not None and unsure:
            mine.reported["middle_unsure_stood"] += sum(
                1 for d in unsure.values() if not self._writes(d))
            stands = {**stands, **{k: d for k, d in unsure.items() if not self._writes(d)}}
            unsure = {k: d for k, d in unsure.items() if self._writes(d)}
        writes = {k: d for k, d in stands.items() if self._writes(d)}
        return ({k: d for k, d in stands.items() if k not in writes}, {**unsure, **writes})

    def _writes(self, d: Any) -> bool:
        from .autopilot_handlers import PREPARES_WRITES
        by_id = {a["id"]: a for a in self._registry.get("autopilots") or ()}
        return any(by_id.get(r, {}).get("handler") in PREPARES_WRITES
                   for r in getattr(d, "runs", ()))

    def _recent_of(self, owner: str) -> str:
        with self._lock:
            if owner in self._recent_said:
                return self._recent_said[owner]
        if self.recent is None:
            said = "Their recent work: not read in this process."
        else:
            try:
                said = self.recent(owner)
            except Exception as exc:  # noqa: BLE001 - said to the model, logged
                LOG.warning("autopilot decide: recent work of %s unreadable: %s", owner, exc)
                said = f"Their recent work could not be read ({type(exc).__name__})."
        with self._lock:
            self._recent_said[owner] = said
        return said

    def _prompt(self, person: pp.Person, offered: Mapping[str, str], lines: Sequence[str], *,
                page_no: int, page_count: int, preferences: str,
                events: Sequence[pp.Candidate] = (), compact: bool = False) -> str:
        if not hasattr(self.recent, "compact"):
            recent = self._recent_of(person.owner)       # a plain owner -> text reader
        else:
            try:
                recent = self.recent.compact(person.owner, [c.event for c in events])
            except Exception as exc:  # noqa: BLE001 - said to the model, logged
                LOG.warning("autopilot decide: recent work of %s unreadable: %s",
                            person.owner, exc)
                recent = f"Their recent work could not be read ({type(exc).__name__})."
        return prompt_of(person, offered, recent, lines,
                         page_no=page_no, page_count=page_count, preferences=preferences,
                         raci=org_raci.person_block(self._raci, person.owner))

    def _parse(self, text: str, keyed: Mapping[str, tuple[pp.Candidate, str]],
               refused: Counter, *, model: str, first: bool, reported: Counter
               ) -> dict[str, Any]:
        return parse(text, keyed, refused, registry=self._registry, known=self._known,
                     model=model, first=first, reported=reported, matrix=self._raci)

    def _done(self, queue: Any, event_id: str) -> Mapping[str, Any]:
        if self.shadow:
            ensure(queue.conn)
            return {r[0]: True for r in queue.conn.execute(
                f"SELECT owner FROM {SHADOW_TABLE} WHERE event_id = ?", (event_id,))}
        return pp.decided(queue, event_id)

    @staticmethod
    def _is_work(d: Any) -> bool:
        return bool(getattr(d, "work", False))

    def _keep(self, queue: Any, owner: str, cands: Mapping[str, pp.Candidate],
              got: Mapping[str, Any], now: datetime) -> None:
        stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.shadow:
            ensure(queue.conn)
            with queue.conn:
                for key, d in got.items():
                    event = cands[key].event
                    eid = str(event.get("event_id"))
                    prod = pp.decided(queue, eid).get(owner)
                    queue.conn.execute(
                        f"INSERT OR REPLACE INTO {SHADOW_TABLE} (owner, event_id, decided_at, "
                        "event_at, offered, production, open) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (owner, eid, stamp, str(event.get("at") or "") or None,
                         json.dumps(list(cands[key].offered)),
                         json.dumps(prod.as_json()) if prod is not None else None,
                         json.dumps(d.as_json(), ensure_ascii=False)))
            return
        with queue.conn:
            for key, d in got.items():
                event = cands[key].event
                eid = str(event.get("event_id"))
                step2 = d.as_step2()
                have = pp.decided_raw(queue, eid)
                have[owner] = {**step2.as_json(), "open": d.as_json()}
                queue.set_meta(pp.DECIDED_PREFIX + eid, have)
                if d.work:
                    needs_judgement.keep(queue.conn, owner, event,
                                         {**step2.as_json(), "open": d.as_json()}, now)


def first_sentence(text: str) -> str:
    """A tool's description up to its first full stop followed by a space (the whole text
    when it has none)."""
    cut = text.find(". ")
    return text if cut < 0 else text[:cut + 1]


# --------------------------------------------------------------------------- the data's marks
MAIL_MARK = ("the mail's own record marks it as sent by a mailing platform or an automated "
             "system, not written to them by a person (biz.emails.is_bulk)")
CHAT_MARK = ("the chat message's own record says an application sent it, not a person "
             "(biz.teams_messages.author_kind)")


def data_flags(connect: Optional[Callable[[], Any]] = None
               ) -> Callable[[Sequence[Mapping[str, Any]]], dict[str, str]]:
    """events -> {event_id: why} for the received messages the data itself marks as written
    by no person: mail whose ``biz.emails.is_bulk`` is true (its sender, its form or its
    sending platform, as the comms build decided once), a chat message whose
    ``biz.teams_messages.author_kind`` is ``application`` (the same reads as
    ``needs_rank``'s "notice"). A message with no row there is not marked (the model reads
    it). ``connect``: a Postgres connection (default ``operating.pg.pool.connect``)."""
    def flags(events: Sequence[Mapping[str, Any]]) -> dict[str, str]:
        mail: dict[str, str] = {}
        chat: dict[str, str] = {}
        for e in events:
            if e.get("event_type") != "message.received":
                continue
            into = chat if e.get("channel") == "teams" else mail
            for h in e.get("handles") or ():
                into[str(h)] = str(e.get("event_id"))
        if not mail and not chat:
            return {}
        if connect is None:
            from .pg import pool
            conn = pool.connect(attach_keys=False)
        else:
            conn = connect()
        out: dict[str, str] = {}
        try:
            if mail:
                for (h,) in conn.execute("SELECT handle FROM biz.emails WHERE handle = ANY(%s) "
                                         "AND is_bulk", (sorted(mail),)).fetchall():
                    out[mail[h]] = MAIL_MARK
            if chat:
                for (h,) in conn.execute("SELECT handle FROM biz.teams_messages WHERE handle = "
                                         "ANY(%s) AND author_kind = 'application'",
                                         (sorted(chat),)).fetchall():
                    out[chat[h]] = CHAT_MARK
        finally:
            conn.close()
        return out
    return flags


def ensure(conn: Any) -> None:
    conn.execute(f"CREATE TABLE IF NOT EXISTS {SHADOW_TABLE} (owner TEXT NOT NULL, "
                 "event_id TEXT NOT NULL, decided_at TEXT NOT NULL, event_at TEXT, "
                 "offered TEXT, production TEXT, open TEXT NOT NULL, "
                 "PRIMARY KEY (owner, event_id))")


# --------------------------------------------------------------------------- recent work
COMPACT_SENT = 10     # the first read's share of a person's own sent mail (said in the prompt)


class RecentWork:
    """A person's recent work as said to the model, read once per cycle when it is made (in
    the cycle's thread: the pass reads people in worker threads and the queue's connection is
    not shared with them). ``compact(owner, events)``: with the ``COMPACT_SENT`` of their sent mail
    nearest the events (same conversation, then to or from the same people, then the newest),
    said as a part with the count it was taken from."""

    def __init__(self, sent: Any, plate: Mapping[str, tuple[list[Any], list[str]]],
                 days: int) -> None:
        self.sent, self.plate, self.days = sent, plate, days

    def _parts(self, owner: str, mail: str) -> str:
        items, needs = self.plate[owner]
        return "Their recent work:\n" + "\n".join((
            mail, f"Their open Autopilot items ({len(items)}):"
            + "".join(f"\n- {a}: {t}" for a, t in items),
            f"On their Needs you list ({len(needs)}):" + "".join(f"\n- {n}" for n in needs)))

    def _said(self, owner: str) -> Optional[str]:
        if owner.startswith("pool:"):
            return "A role's shared list: no one person's recent work."
        if owner not in self.plate:
            return "Their recent work: not read for this person in this cycle."
        return None

    @staticmethod
    def _line(n: Mapping[str, Any]) -> str:
        return (f"\n- {n.get('at')} to {', '.join(n.get('to') or [])}: "
                f"{n.get('subject') or '(no subject)'}")

    def compact(self, owner: str, events: Sequence[Mapping[str, Any]]) -> str:
        said = self._said(owner)
        if said:
            return said
        if isinstance(self.sent, str):
            return self._parts(owner, f"Their sent mail could not be read ({self.sent}).")
        mine = list(self.sent.get(owner.lower(), ()))
        threads = {str(e.get("conversation_id")) for e in events if e.get("conversation_id")}
        people = {str(a).lower() for e in events
                  for a in [e.get("sender"), *(e.get("to") or ()), *(e.get("cc") or ())] if a}

        def near(n: Mapping[str, Any]) -> tuple[int, int, str]:
            return (int(str(n.get("conversation")) in threads),
                    int(bool(people & {str(a).lower() for a in n.get("to") or ()})),
                    str(n.get("at")))
        top = sorted(mine, key=near, reverse=True)[:COMPACT_SENT]
        top.sort(key=lambda n: str(n.get("at")))
        mail = (f"{len(top)} of their {len(mine)} own sent mails of the last {self.days} days "
                "(those in the same conversations or to the same people as these events "
                "first, then the newest; the others are not listed):"
                + "".join(self._line(n) for n in top))
        return self._parts(owner, mail)


def recent_reader(st: Any, queue: Any, addresses_of: Mapping[str, Any], now: datetime,
                  days: int) -> RecentWork:
    """The people of ``addresses_of`` (owner -> addresses): their own sent mail of the last
    ``days`` days from the captured mail (subject, to, conversation, time; every one), their
    open Autopilot items and their Needs-you rows from before ``now`` (never this cycle's own
    decisions: a shadow pass would otherwise read step 2's reading of the same events). A part
    that cannot be read is said as such and logged."""
    since = (now - timedelta(days=days)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    until = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    owners = [str(o) for o in addresses_of if not str(o).startswith("pool:")]
    sent: Any = {}
    if owners:
        from . import autopilot_records
        boxes = {o.lower(): {str(a).lower() for a in addresses_of[o] or ()} for o in owners}
        try:
            for n in autopilot_records.own_sent(st, boxes, since, until):
                sent.setdefault(str(n["owner"]).lower(), []).append(n)
        except Exception as exc:  # noqa: BLE001 - said to the model, logged
            LOG.warning("autopilot decide: sent mail unreadable: %s", exc)
            sent = type(exc).__name__
    plate: dict[str, tuple[list[Any], list[str]]] = {}
    for owner in owners:
        items = queue.conn.execute(
            "SELECT created_at, title FROM items WHERE owner = ? AND state = 'open' AND "
            "created_at < ? ORDER BY created_at", (owner, until)).fetchall()
        rows = []
        for at, body in queue.conn.execute(
                "SELECT at, body FROM needs WHERE owner = ? AND decided_at < ? ORDER BY at",
                (owner, until)).fetchall():
            try:
                d = json.loads(body).get("decision") or {}
            except ValueError:
                d = {"title": "(unreadable row)"}
            rows.append(f"{at}: {d.get('title') or d.get('why') or ''}")
        plate[owner] = ([tuple(r) for r in items], rows)
    return RecentWork(sent, plate, days)


# --------------------------------------------------------------------------- the cycle
def for_cycle(environ: Mapping[str, str], queue: Any, given: Optional[OpenDecider],
              summary: dict[str, Any]) -> tuple[str, Optional[OpenDecider]]:
    """(mode, the open decider for this cycle or None). Live queue only (a replay's copy
    never runs it unless one is ``given``). The mode is said in ``summary['decide']``."""
    got, unread = mode(environ)
    summary["decide"] = {"mode": got, **({"not_understood": unread} if unread else {})}
    if got == "off":
        return got, None
    if given is not None:
        given.shadow = got == "shadow"
        return got, given
    if queue.path.parent.name != "autopilot":
        return got, None
    return got, from_environ(environ, state_dir=queue.path.parent.parent,
                             shadow=got == "shadow")


def from_environ(environ: Optional[Mapping[str, str]] = None, *, state_dir: Any = None,
                 shadow: bool = False) -> OpenDecider:
    """The live open decider on step 2's models (``autopilot_propose.from_environ``) with this
    pass's own ceilings. No model set: a decider with no call (nothing decided, alarmed)."""
    env = os.environ if environ is None else environ
    base = pp.from_environ(env, state_dir=state_dir)
    run_usd = pp._usd(env, RUN_USD_ENV, str(env.get(pp.RUN_USD_ENV) or pp.DEFAULT_RUN_USD))
    day_usd = pp._usd(env, DAY_USD_ENV, str(env.get(pp.DAY_USD_ENV) or pp.DEFAULT_DAY_USD))
    if base is None:
        return OpenDecider(None, shadow=shadow, run_usd=run_usd, day_usd=day_usd)
    from . import alert_judge
    model = lambda name: alert_judge.claude_call(name, feature=FEATURE) if name else None  # noqa: E731
    return OpenDecider(model(base.model), shadow=shadow, flags=data_flags(), model=base.model,
                       strong=model(base.strong_model), strong_model=base.strong_model,
                       middle=model(base.middle_model) if base.middle else None,
                       middle_model=base.middle_model, run_usd=run_usd, day_usd=day_usd,
                       page_chars=base.page_chars, notes=base.notes,
                       preferences=base.preferences)


def recent_days(environ: Mapping[str, str]) -> int:
    try:
        n = int(environ.get(RECENT_DAYS_ENV) or DEFAULT_RECENT_DAYS)
    except ValueError:
        LOG.warning("%s is not a whole number: %s days", RECENT_DAYS_ENV, DEFAULT_RECENT_DAYS)
        n = DEFAULT_RECENT_DAYS
    return max(n, 1)


# --------------------------------------------------------------------------- report
def report(conn: Any, *, since: str = "", until: str = "~", examples: int = 10
           ) -> dict[str, Any]:
    """The shadow comparison over ``decide_shadow`` rows whose event happened in [since,
    until): per (person, event) both decided, ``agree`` (both work or both none; of the both-
    work, whether a tool the open pass ran is the production capability), ``model_only``
    (the open pass found work, production none), ``production_only`` (the reverse), and
    rows production never decided; ``examples`` of each kind."""
    ensure(conn)
    rows = conn.execute(f"SELECT owner, event_id, event_at, offered, production, open FROM "
                        f"{SHADOW_TABLE} WHERE COALESCE(event_at, '') >= ? AND "
                        "COALESCE(event_at, '') < ? ORDER BY event_at, event_id, owner",
                        (since, until)).fetchall()
    counts: Counter = Counter()
    kinds: Counter = Counter()
    tools_run: Counter = Counter()
    shown: dict[str, list[dict[str, Any]]] = {k: [] for k in (
        "agree_work", "agree_none", "model_only", "production_only", "production_undecided")}
    for owner, eid, at, offered, prod, opened in rows:
        o = json.loads(opened)
        p = json.loads(prod) if prod else None
        mine = bool(o.get("work"))
        if mine:
            kinds[str(o.get("kind") or "(none said)").lower()] += 1
            tools_run.update(o.get("runs") or ["(no tool)"])
        if p is None:
            cls = "production_undecided"
        else:
            theirs = str(p.get("capability") or pp.NONE) != pp.NONE
            cls = ("agree_work" if theirs else "model_only") if mine else \
                ("production_only" if theirs else "agree_none")
            if cls == "agree_work":
                counts["agree_work_same_tool"] += p.get("capability") in (o.get("runs") or ())
        counts[cls] += 1
        if len(shown[cls]) < examples:
            shown[cls].append({"owner": owner, "event_id": eid, "at": at,
                               "production": p, "open": o})
    decided = sum(counts[k] for k in ("agree_work", "agree_none", "model_only",
                                      "production_only"))
    return {"rows": len(rows), "both_decided": decided,
            "agree": counts["agree_work"] + counts["agree_none"],
            "agree_work": counts["agree_work"], "agree_none": counts["agree_none"],
            "agree_work_same_tool": counts["agree_work_same_tool"],
            "model_only": counts["model_only"], "production_only": counts["production_only"],
            "production_undecided": counts["production_undecided"],
            "open_kinds": dict(kinds.most_common()), "open_tools": dict(tools_run.most_common()),
            "examples": shown}


def checks(note: Any, now: datetime, check: Callable[..., Any]) -> list[Any]:
    """The ``autopilot_decide`` alarm from the last pass's note (a ceiling, failed calls or
    people waiting after one); a note older than a day: nothing."""
    if not isinstance(note, Mapping) or not pp._fresh(note.get("at"), now):
        return []
    failed = int(note.get("failed_count") or 0)
    waits = int(note.get("backed_off") or 0)
    bad = bool(note.get("ceiling")) or failed > 0 or waits > 0
    detail = "; ".join(x for x in (
        str(note.get("ceiling") or ""),
        f"{failed} model call(s) failed: {'; '.join(note.get('failed') or [])[:200]}"
        if failed else "",
        f"{waits} person(s) waiting after a failed call" if waits else "") if x) or \
        f"{note.get('decided')} decided, {note.get('proposed')} with work, " \
        f"${note.get('cost_usd')}"
    return [check(FEATURE, failed, 0, bad, "calls", detail)]

