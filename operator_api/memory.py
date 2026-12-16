"""Each person's memory, in three tiers, the way an assistant remembers: a few key things
always at hand, the conversation in front of it (older turns folded into a summary), and
a full log it can search for anything it did or was asked.

**1. Core memory** (``memory.item``: ``fact``, ``preference``, ``instruction``,
``commitment``): a small profile in every turn's context (``CORE_CHARS``). Each item has
its source, time, the log rows it came from (``log_ids``), an ``importance`` and a
``confidence``. After every Ask turn a model reads what the person said (``distill``,
source ``chat``: who they are, what they work on, how they want things done, what they
said they will do; never a value the answer read from the data, the 11-17 lesson of
"Count: 361" kept as a fact) and keeps the conversation's summary; the other ``from_*``
and the learner (``operating.learning``) write through ``remember``. An item about the same
``subject`` *supersedes* the one before (``superseded_by``) instead of piling up beside
it, and the same text again refreshes its time and confidence. At the cap the items of
lowest importance x recency are left out of core (``core``); they stay searchable. A
person lists their items and deletes any (``items``, ``forget``; ``/api/memory``).

**2. Working context** (``working``): a conversation's turns, read from the log, go
verbatim until ``FOLD_AT`` of ``WORK_CHARS``; then the older turns fold into a running
summary (decisions made, open items, the records named, and the log ids each line came
from), kept as a ``summary`` item of subject ``conversation:<id>`` that each fold
supersedes, and the recent turns stay verbatim. A new conversation starts with core
memory and the summaries of the person's latest conversations (``recent_sessions``).

**3. The full log** (``memory.log``): append-only, never updated (a trigger refuses it)
and never deleted but by the people-exclusion purge (``purge_excluded``): every question,
answer, tool call, citation, clarify choice, draft and edit, decision, action and rating.
Indexed for full text (English and simple dictionaries), trigram word similarity (a name
or code written differently), time and record ids (the records an answer's sources are
versions of, ``_records_of``). Its ``embedding`` column is never filled: the log is
append-only (a trigger refuses any UPDATE), so recall is lexical, by record and by the
model's own queries (``plx.history`` over the work log). ``search`` reads it beside the items; ``turns`` returns exact log rows by id
(summaries cite them).

**Each turn** (``context``): the message and its record ids query core memory, the
distilled items and the log; core, the working context and the top results go in front of
the Ask agent under fixed budgets (``CONTEXT_MS`` in all: a stage that would pass it is
skipped), and ``plx.memory`` (``tool``, answered in this process by the session's gate,
``agent_session.LocalTool``) drills into the log.

**Who sees what.** Memory is per person and never shared: every read and write is
``reader = <the person's principals key>``; the owner reads their own only; a view-as
session writes nothing.

* **The people exclusion** keeps the excluded people's own data out:
  with the list unavailable nothing is
  written and nothing is read; nothing is written for an excluded actor, about an excluded
  person (``people``) or citing their mailbox or chat; every row is checked again on every
  read; ``purge_excluded`` deletes what a later exclusion covers. A text that merely names
  one (their address, id or name) is kept and shown like any other: a mention is not their
  data.
* **Pay and finance are never stored** (owner 11-24: except a person's own private note,
  below): a sentence carrying an amount of money, a
  finance or pay word or personal financial content (``operating.chunking.sensitive``)
  is dropped first (``finance_free``); an answer on such a topic keeps nothing;
  ``remember`` and ``log_event`` refuse a text that still carries one. The one exception
  is a note the person writes themselves (``write`` with ``personal=True``: the Memory
  screen, "Add context", POST /api/memory; source ``you``, private to them, read back for
  nobody else, never shared): "already paid PO123" is theirs to keep. Learned,
  distilled and every other source, and anything shared, keep the refusal.
* **Current access**: an item or log row whose citations the person can no longer open
  is withheld at read (``decide``: the read policy's decision; undecided: withheld).
  ``Decisions`` holds those decisions per person for ``DECIDE_SECONDS`` and asks for
  missing ones in the background, so a turn's read never waits on the policy.

    python3 -m operator_api.memory backfill --state-dir DIR [--dsn DSN]   # the work log's Asks
    python3 -m operator_api.memory purge [--dsn DSN]

Writes from the request paths go through one background worker: memory never slows or
fails what the person did. Evidence: isolated-fixture (``operator_api/tests/test_memory.py``
over a scratch Postgres; ``evals/memory_recall``).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from operating.limits import cut, cut_list
from . import feedback as fb
from . import work_log as wl

log = logging.getLogger("operator_api.memory")

ITEM_KINDS = ("fact", "preference", "instruction", "commitment", "summary")
CORE_KINDS = ("instruction", "preference", "commitment", "fact")
# the facts the Ask once kept from its answers' fields ("Count: 361"): not memory, never read
ANSWER_FACT = " AND NOT (kind = 'fact' AND source = 'ask')"
LOG_KINDS = ("question", "answer", "tool_call", "clarify", "draft", "edit", "decision",
             "action", "feedback", "note")
# Sources that learn the same subject again on their own: a subject the person deleted is
# never written again from them (``remember``).
RELEARNED = frozenset({"learn", "clarify", "chat"})
# ``chat``: what the person told the Ask about themselves, read from their chats by a model
# (``Memory.distill``); ``ask``: an instruction they asked it to keep (``Memory.state``)
# ``meeting``: an action item a recorded meeting gave the person (``operating.meeting_followup.
# commitments``: the model's reading of the transcript, its owner shown by the transcript)
SOURCES = frozenset({"ask", "clarify", "assist", "autopilot", "feedback", "action", "learn",
                     "working", "you", "chat", "meeting"})
# A kept Ask answer as a source (``ask://<answer_id>``): decided by the rule a reopened chat
# turn uses (``ask_reopen.withheld_own``, ``Backend._memory_decisions``), since what it cites
# beside host records (its query results ``sql://``, their rows ``record://``) is the
# reopen's to decide, never the record read policy's
ASK_SOURCE = "ask://"
REOPEN_ONLY = ("sql://", "record://")
# What a person may write or correct themselves on the Memory screen (``Memory.write``).
WRITE_KINDS = ("instruction", "preference", "commitment", "fact")
MAX_WRITE = max(1000, int(os.environ.get("PLX_MEMORY_MAX_WRITE") or 8000))
# Why a person's own write was not kept, in their words (``Memory.write``).
WRITE_REFUSED = {
    "view_as": "Viewing as someone changes nothing of theirs.",
    "unavailable": "Memory can't be changed right now: the list of people it must leave out "
                   "isn't loaded. Try again in a minute.",
    "finance": "Memory never keeps pay or finance. Keep that out and try again.",
    "excluded": "That names someone the Workbench leaves out, so it can't be kept.",
    "empty": "Write what the Workbench should remember.",
    "too_long": f"Keep it under {MAX_WRITE} characters.",
    "kind": "Choose an instruction, a preference, a commitment or a fact.",
    "not_found": "That item isn't in your memory any more.",
    "records": "That note names a record by something that is not a record id.",
}
MAX_TEXT = max(8000, int(os.environ.get("PLX_MEMORY_MAX_TEXT") or 32_000))
ANSWER_CHARS = max(3000, int(os.environ.get("PLX_MEMORY_ANSWER_CHARS") or 12_000))
MAX_CITATIONS = 200        # a summary carries its turns' citations
ANSWER_CITATIONS = 60
MAX_TOOL_CALLS = 120

CORE_CHARS = max(6000, int(os.environ.get("PLX_MEMORY_CORE_CHARS") or 24_000))
WORK_CHARS = max(8000, int(os.environ.get("PLX_MEMORY_WORK_CHARS") or 24_000))  # the conversation so far
FOLD_AT = 0.7              # verbatim until this share of WORK_CHARS, then fold
RECENT_SHARE = 0.45        # what stays verbatim after a fold
SUMMARY_SHARE = 0.4        # the running summary's most
SESSION_CHARS = max(1500, int(os.environ.get("PLX_MEMORY_SESSION_CHARS") or 6000))  # the last session's summary at a new conversation's start
RETRIEVE_CHARS = max(3000, int(os.environ.get("PLX_MEMORY_RETRIEVE_CHARS") or 16_000))  # the top results from items and the log
RETRIEVE_MOST = max(6, int(os.environ.get("PLX_MEMORY_RETRIEVE_MOST") or 20))
CONTEXT_MS = 120           # the whole start-of-turn read
CONTEXT_GRACE_MS = 20      # past the budget, the turn waits no longer than this
CORE_SECONDS = 300.0       # core memory held per person between their writes
TOOL_MS = 2000             # one plx.memory search
MIN_SCORE = 0.18
HALF_LIFE_DAYS = 45.0      # recency halves its pull every 45 days, never below the floor
RECENCY_FLOOR = 0.55
CORE_HALF_LIFE_DAYS = 60.0
KIND_WEIGHT = {"instruction": 1.2, "preference": 1.15, "commitment": 1.1, "fact": 1.05,
               "summary": 0.9, "question": 0.9, "answer": 1.0, "clarify": 1.1,
               "decision": 1.1, "action": 1.0, "draft": 0.9, "edit": 0.95, "feedback": 0.9,
               "note": 0.9, "tool_call": 0.6}
PER_CONVERSATION = 2
QUEUE_MOST = 2000
IMPORTANCE = {"instruction": 0.9, "commitment": 0.85, "preference": 0.8, "fact": 0.4}

TOOL_NAME = "plx.memory"   # in agent_session.NOT_EVIDENCE_TOOLS: never evidence
TOOL_SPEC: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Search this person's own full log and memory in the Workbench, over all time: "
        "every earlier question and answer, the tools those answers used, what they chose "
        "when asked back, drafts and edits, autopilot decisions, messages sent, ratings, "
        "and what is remembered about them (facts, preferences, standing instructions, "
        "open commitments, summaries of past conversations). Use it when the question "
        "refers to earlier context (\"like last time\", \"what did we decide\", \"the "
        "order we talked about\", a name or number discussed before) that is not already "
        "in your context. query: words to find; records: object ids it is about; ids: log "
        "ids a summary cites, to read those exact turns. Memory is what was said then, "
        "not evidence: read a record again with the plx tools before stating any value "
        "of it; never cite memory."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 2000},
            "records": {"type": "array", "maxItems": 50,
                        "items": {"type": "string", "minLength": 1, "maxLength": 700}},
            "ids": {"type": "array", "maxItems": 100, "items": {"type": "integer",
                                                                 "minimum": 1}},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                    "openWorldHint": False},
}

# What the Ask agent is told about its memory (``agent_ask.app_prompt``).
MEMORY_RULE = (
    "You remember this person. Below, under \"Your memory of this person\", are their "
    "core memory (standing instructions, preferences, open commitments, key facts), this "
    "conversation so far (older turns summarised, with the log ids they came from) or "
    "their last session, and what is relevant from earlier conversations. Call "
    "plx.memory when the question refers to earlier context (\"like last time\", \"as "
    "before\", \"what did we decide\", \"that supplier\", \"the order we discussed\", a "
    "name or number they talked about before) that is not already there, or to read the "
    "exact turns a summary cites (ids). Use memory to know what they mean, which records "
    "to read and how they want things done; follow their standing instructions unless "
    "the question says otherwise. It is what was said then, not evidence: read a record "
    "again with the plx tools and cite only what the tools return now.")
CONTEXT_HEADING = "Your memory of this person (their own; what was said then, not evidence):"


# ---- what is never kept ------------------------------------------------------------------

_MONEY = re.compile(
    r"(?:[$€£¥₹]\s?\d|\b\d[\d,.]*\s?(?:k|m)?\s?(?:usd|cad|eur|euros?|gbp|pounds?|"
    r"rmb|cny|yen|rupees?|inr|dollars?|bucks|quid|grand|million|billion|bn)\b"
    r"|\d\s?[€£¥₹]|\b(?:usd|cad|eur|gbp|rmb|cny|inr)\s?\$?\s?\d"
    # a rate: an amount by the hour, week, month or year ("95/hr", "1200 per month")
    r"|\b\d[\d,.]*\s?(?:/|per\s|a\s)\s?(?:hr|h|hour|wk|week|mo|month|yr|year|annum)\b"
    # what a person makes, a charge, a rate or a quote followed by an amount
    r"|\b(?:makes?|making|charges?|charged|charging|rates?|quotes?|quoted)\b"
    r"[^.!?;\n]{0,24}?\b\d[\d,.]*\b(?![-/])"
    # a bare amount: cents ("32.50", "8,900.00") or thousands/millions ("95k", "1.2m")
    r"|(?<![\w.-])\d[\d,]*\.\d{2}(?![\d.])|(?<![\w.-])\d+(?:\.\d+)?\s?[km]\b)", re.I)
_FINANCE = re.compile(
    r"\b(?:prices?|priced|pricing|costs?|costing|costed|margins?|profit\w*|revenue|"
    r"turnover|invoice (?:amount|total|value)s?|amount (?:due|owing|owed|paid)|balances?|"
    r"payments?|paid|unpaid|overpaid|pay|payroll|paycheq\w*|paycheck\w*|pay ?stubs?|"
    r"salar(?:y|ies)|wages?|bonus(?:es)?|compensation|commissions?|bank\w*|credit cards?|"
    r"credit limits?|account numbers?|sin|tax(?:es)?|budgets?|spend(?:ing)?|spent|"
    r"expenses?|receivables?|payables?|cash|discounts?|rebates?|net pay|gross pay|"
    r"dollars?|financ\w*|ebitda|p&l|write[- ]?offs?|deposits?|refunds?|credit notes?|"
    r"chargebacks?|fees?|tariffs?|duty|duties|valuation|worth|"
    # pay: what a person earns, by the hour or the year, raises and offers
    r"earn(?:s|ed|ing|ings)?|hourly|per hour|an hour|per year|per annum|a year|raises?|"
    r"offer letters?|overtime|stipend|severance|pension|benefits? package|owes?|owed|owing|"
    r"totals?|quoted at|per unit)\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")


def _personal(text: str) -> bool:
    try:
        from operating.chunking.sensitive import personal_financial
        return personal_financial(text) is not None
    except Exception:  # noqa: BLE001 - undecidable: treated as personal finance
        return True


def finance_text(text: Any) -> bool:
    """Whether ``text`` carries money, a finance or pay word, or personal financial
    content (never kept)."""
    text = str(text or "")
    return bool(_MONEY.search(text) or _FINANCE.search(text)) or (
        len(text) > 40 and _personal(text))


def finance_free(text: Any) -> str:
    """``text`` without any sentence that carries finance or pay (``finance_text``)."""
    return " ".join(s.strip() for s in _SENTENCE.split(str(text or ""))
                    if s.strip() and not finance_text(s))


# ---- words --------------------------------------------------------------------------------

_WORD = re.compile(r"[a-z0-9]+(?:[-/][a-z0-9]+)*")
_STOP = frozenset(
    "a an and are as at be but by can could did do does for from had has have how i in "
    "is it its me my of on or our please should so tell than that the their them then "
    "there these they this to us was we were what when where which who why will with "
    "would you your about any all also into just like last time again earlier before "
    "decide decided discussed talked said told ask asked show give get one same "
    "always never now going forward future remember prefer want use say says "
    "mention mentioned know".split())
_DIGIT = re.compile(r"\d")


def _terms(text: Any, most: int = 32) -> list[str]:
    out: list[str] = []
    for word in _WORD.findall(str(text or "").lower()):
        for part in [word] if _DIGIT.search(word) else re.split(r"[-/]", word):
            if len(part) >= 2 and part not in _STOP and part not in out:
                out.append(part)
    return cut_list(out, most).items


def _stem(word: str) -> str:
    return word if _DIGIT.search(word) else word[:5]  # guard-ok: a stem is a fixed-length prefix by design


def _weight(term: str) -> float:
    """A code or number of three characters or more (a lot, an order) says far more about
    what is meant than a common word."""
    return 3.0 if _DIGIT.search(term) and len(term) >= 3 else 1.0


def _coverage(terms: Sequence[str], text: str) -> float:
    """The weighted share of the question's words the text holds."""
    if not terms:
        return 0.0
    have = {_stem(w) for w in _terms(text, 600)}
    return sum(_weight(t) for t in terms if _stem(t) in have) / sum(map(_weight, terms))


def _key(text: Any, most: int = 4) -> str:
    """What a statement is about, without its numbers and dates: a subject key."""
    return " ".join([w for w in _terms(text, 40) if not _DIGIT.search(w)][:most])


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _first_sentence(text: str, most: int) -> str:
    first = _SENTENCE.split(text.strip(), 1)[0] if text.strip() else ""
    return first if len(first) <= most else first[:most - 3].rstrip() + "..."


def _recency(now: datetime, at: datetime, half_life: float) -> float:
    age = max(0.0, (now - at).total_seconds() / 86400)
    return RECENCY_FLOOR + (1 - RECENCY_FLOOR) * 0.5 ** (age / half_life)


# Standing instructions and commitments a person states in a question.
_INSTRUCTION = re.compile(
    r"^\s*(?:(?:please|can you|could you|would you|will you)[\s,]+)*(?:always|never|"
    r"from now on|going forward|in (?:the )?future|remember(?: that| to|:)|"
    r"don'?t ever|do not ever|don'?t forget(?: that)?|i(?:'d| would)? prefer|i like|"
    r"i want (?:you to|answers|it)|by default)(?:\b|(?<=:)|(?<=,))", re.I)
# openers that also lead into a question about the thing noted ("Note that PO 1234 is
# late, what is the new ETA?"): a standing instruction only when no question follows
_NOTE = re.compile(
    r"^\s*(?:(?:please|can you|could you|would you|will you)[\s,]+)*(?:"
    r"(?:please )?note(?: that|:)|keep in mind|make a note|for (?:the|your) record,)"
    r"(?:\b|(?<=:)|(?<=,))", re.I)
_ASKS = re.compile(r"\?|(?:^|[.;:,!]\s*|\b(?:and|so|but)\s+)(?:what|which|who|whom|whose|"
                   r"when|where|why|how|is|are|was|were|do|does|did|can|could|should|"
                   r"will|would|has|have|had)\b", re.I)


def _instruction(said: str) -> bool:
    if _INSTRUCTION.search(said):
        return True
    head = _NOTE.search(said)
    return bool(head) and not _ASKS.search(said[head.end():])
# where the words to keep end when a question follows them: a sentence boundary, or a
# comma before a question word ("Remember that X, what is the ETA?")
_KEEP_ENDS = re.compile(r"(?<=[.!?;])\s+|\n+|,\s*(?=(?:and |so |but )?(?:what|which|who|whom|"
                        r"whose|when|where|why|how)\b)", re.I)
_ASKS_FIRST = re.compile(r"\s*(?:and |so |but |also )?(?:what|which|who|whom|whose|when|where|why|"
                         r"how|is|are|was|were|do|does|did|can|could|should|will|would|has|"
                         r"have|had)\b", re.I)


def kept_words(said: Any) -> str:
    """The part of ``said`` kept as the instruction or commitment it states: up to a
    question that follows it ("Remember that Croda is PO100109. What is its status?"
    keeps "Remember that Croda is PO100109."); the whole of it when no question follows
    (or the question is the instruction's own sentence)."""
    text = str(said or "").strip()
    for end in _KEEP_ENDS.finditer(text):
        head, rest = text[:end.start()].rstrip(" ,;"), text[end.end():]
        if not head:
            continue
        first = _SENTENCE.split(rest.strip(), 1)[0]
        if _ASKS_FIRST.match(rest) or first.rstrip().endswith("?"):
            return head
    return text


_COMMITMENT = re.compile(
    r"\b(?:remind me|i(?:'ll| will| need to| have to| must) (?:follow up|send|call|check|"
    r"get back|chase|email|confirm|reply)|follow up (?:with|on)|don'?t let me forget)\b",
    re.I)


def stated_kind(said: Any) -> Optional[str]:
    """``instruction`` or ``commitment`` when the person's words state one (``_INSTRUCTION``,
    ``_COMMITMENT``), else None."""
    said = str(said or "")
    return "instruction" if _instruction(said) else \
        "commitment" if _COMMITMENT.search(said) else None


# the person asks to be reminded: a commitment they want kept, said back whether it was
_REMIND = re.compile(r"\b(?:remind me|don'?t let me forget)\b", re.I)
# scheduled time-bound calendar reminders ("remind me Monday at 9am to ...", "remind me
# tomorrow to ...", "remind me on 2026-12-07 ...", "remind me at 3pm ...", "remind me next
# week ...", or calendar/event reminders with a clock time / explicit calendar date): handled
# by calendar event_create rather than hijacked as standing memory commitments
_SCHEDULED_REMINDER_HEAD = re.compile(
    r"\bremind\s+me\s+(?:"
    r"(?:tomorrow|today|tonight|this\s+(?:morning|afternoon|evening|week|weekend|"
    r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?|"
    r"sat(?:urday)?|sun(?:day)?)|"
    r"next\s+(?:week|month|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|"
    r"thu(?:rs(?:day)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)|"
    r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?|"
    r"sat(?:urday)?|sun(?:day)?|\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2})\b|"
    r"(?:on|at|for)\s+(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?|tomorrow|today|tonight|this|next|"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
    r"\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}|\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)?)\b|"
    r"in\s+(?:\d+|an?|one|two|three|four|five|ten|fifteen|twenty|thirty)\s+"
    r"(?:min(?:ute)?s?|hours?|hrs?|days?|weeks?|months?)\b)",
    re.I,
)
_SCHEDULED_REMINDER_TIME_OR_CAL = re.compile(
    r"\b(?:\d{1,2}:\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?|"
    r"\d{1,2}\s*(?:a\.?m\.?|p\.?m\.?)|"
    r"at\s+\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?|et|est|edt|utc)?|"
    r"20\d{2}-\d{2}-\d{2}|"
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\s+\d{1,2}(?:st|nd|rd|th)?|"
    r"tomorrow|next\s+(?:week|month|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|"
    r"thu(?:rs(?:day)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)|"
    r"calendar|outlook|invite|meeting|event|block\s+(?:time|my\s+calendar)|"
    r"schedule\s+(?:a\s+)?(?:call|meeting|reminder|event|time|invite))\b",
    re.I,
)


def is_scheduled_calendar_reminder(said: Any) -> bool:
    """True when ``said`` is a time-bound calendar reminder rather than a standing memory note."""
    text = str(said or "")
    if not _REMIND.search(text):
        return False
    return bool(
        _SCHEDULED_REMINDER_HEAD.search(text)
        or _SCHEDULED_REMINDER_TIME_OR_CAL.search(text)
    )


def asked_to_keep(said: Any) -> Optional[str]:
    """``instruction`` or ``commitment`` when the person asks the assistant to keep
    something ("remember that ...", "from now on ...", "remind me to ..."), else None. A
    commitment merely mentioned ("follow up with Croda" in a task to create) is not asked
    to be kept: the answer's record keeps it (``from_answer``), nothing is said of it.
    Scheduled time-bound calendar reminders ("remind me Monday at 9am to ...") go to
    calendar event preparation instead of standing memory commitments."""
    said = str(said or "")
    if _instruction(said) or _steers_autopilot(said):
        return "instruction"
    if _REMIND.search(said) and not is_scheduled_calendar_reminder(said):
        return "commitment"
    return None


def _steers_autopilot(said: str) -> bool:
    """A line stating an Autopilot rule ("stop drafting replies to X", "always cc Y on
    internal emails": ``operating.learning.autopilot_rules``) is kept like 'remember that'."""
    try:
        from operating.learning import autopilot_rules
        return bool(autopilot_rules(said))
    except Exception:  # noqa: BLE001 - no rule read: not kept as one
        return False


@dataclass(frozen=True)
class Stated:
    """What became of an instruction or commitment the person stated in a question
    (``Memory.state``): ``item`` the kept item's id, or None with ``why`` it was not kept:
    ``unavailable`` (no memory store, or the people exclusion cannot be checked now, so
    nothing may be written), ``finance`` (finance and pay are never kept), ``not_theirs``
    (viewing as someone, the Ask canary), ``not_kept`` (it involves someone the exclusion
    keeps out, or the person deleted the same item before), ``error`` (the store failed)."""
    kind: str
    item: Optional[int] = None
    why: Optional[str] = None

    @property
    def saved(self) -> bool:
        return self.item is not None


ITEMS_MS = 2000


from .memory_due import due_of  # noqa: E402,F401 - read as memory.due_of


# ---- the person's current access to what memory cites -------------------------------------

DECIDE_SECONDS = 300.0     # a decision on a cited source is used this long, then asked again
DECIDE_MOST = 20000        # decisions held in all (oldest dropped first)
DECIDE_WAIT_SECONDS = 3.0  # bounded wait when coalescing onto an in-flight background decision


def _not_theirs(reader: Any) -> bool:
    """A session whose reads and writes are not the reader's own memory: the owner viewing
    as someone (``view_as``) or the Ask canary's service session (``canary``): nothing is
    remembered for it and nothing remembered is read for it."""
    session = getattr(reader, "session", None)
    return bool(getattr(session, "view_as", False) or getattr(session, "canary", False))


class Decisions:
    """The read policy's decisions on the sources memory cites, per person, held
    ``DECIDE_SECONDS`` so a turn's read never waits for the policy. ``ask(reader,
    handles)``: the policy now (``{handle: None | withheld marker}``; may take seconds).
    ``decider(reader, wait=False)``: what a read passes as ``decide``: the held decisions,
    with the rest asked for in the background and, until they arrive, missing (withheld:
    ``Memory._openable`` shows only what is decided openable); ``wait``: asked now (the
    tool and the review screen, coalescing onto any in-flight batch). ``warm``: ask ahead."""

    def __init__(self, ask: Callable[[Any, list[str]], Mapping[str, Any]], *,
                 seconds: float = DECIDE_SECONDS, most: int = DECIDE_MOST) -> None:
        self.ask, self.seconds, self.most = ask, seconds, most
        self._held: dict[tuple[str, str], tuple[float, Any]] = {}
        self._asking: set[tuple[str, str]] = set()
        self._inflight: dict[tuple[str, str], threading.Event] = {}
        self._lock = threading.Lock()

    def _fresh(self, key: str, handles: Iterable[str]) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            return {h: got[1] for h in handles
                    if (got := self._held.get((key, h))) and now - got[0] <= self.seconds}

    def _fill(self, reader: Any, handles: list[str],
              done: Optional[threading.Event] = None) -> dict[str, Any]:
        try:
            decided = dict(self.ask(reader, handles))
        except Exception as error:  # noqa: BLE001 - undecided: withheld, asked again later
            log.warning("memory decisions not read: %s", type(error).__name__)
            decided = {}
        now = time.monotonic()
        with self._lock:
            for handle in handles:
                k = (reader.key, handle)
                self._asking.discard(k)
                if done is not None and self._inflight.get(k) is done:
                    self._inflight.pop(k, None)
                if handle in decided:
                    self._held[k] = (now, decided[handle])
            while len(self._held) > self.most:
                self._held.pop(next(iter(self._held)))
        if done is not None:
            done.set()
        return {h: decided[h] for h in handles if h in decided}

    def warm(self, reader: Any, handles: Iterable[str]) -> None:
        """Ask for the decisions not held yet, in the background."""
        key = reader.key
        held = self._fresh(key, handles)
        done = threading.Event()
        with self._lock:
            missing = [h for h in dict.fromkeys(handles) if h not in held
                       and (key, h) not in self._asking]
            for h in missing:
                k = (key, h)
                self._asking.add(k)
                self._inflight[k] = done
        if missing:
            threading.Thread(target=self._fill, args=(reader, missing, done), daemon=True,
                             name="plx-memory-decide").start()

    def decider(self, reader: Any, *, wait: bool = False
                ) -> Callable[[list[str]], Mapping[str, Any]]:
        def decide(handles: list[str]) -> Mapping[str, Any]:
            held = self._fresh(reader.key, handles)
            missing = [h for h in dict.fromkeys(handles) if h not in held]
            if missing and wait:
                events: list[threading.Event] = []
                to_ask: list[str] = []
                mine = threading.Event()
                with self._lock:
                    for h in missing:
                        k = (reader.key, h)
                        existing = self._inflight.get(k)
                        if existing is not None:
                            if existing not in events:
                                events.append(existing)
                        else:
                            self._asking.add(k)
                            self._inflight[k] = mine
                            to_ask.append(h)
                if to_ask:
                    held.update(self._fill(reader, to_ask, mine))
                if events:
                    deadline = time.monotonic() + DECIDE_WAIT_SECONDS
                    for ev in events:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            break
                        ev.wait(timeout=left)
                    held.update(self._fresh(reader.key, missing))
            elif missing:
                self.warm(reader, missing)
            return held
        return decide


# ---- the store ------------------------------------------------------------------------------

@dataclass
class KeyReader:
    """A person known only by their principals key (the backfill, compaction): the
    exclusion reads the ids and addresses the key names."""
    key: str
    display_name: str = ""
    email: Optional[str] = None
    session: Any = field(default=None)

    def __post_init__(self) -> None:
        parts = [p.rsplit(":", 1)[-1] for p in self.key.split(",") if p]
        self.session = type("S", (), {"identities": tuple(parts), "subject_oid": None,
                                      "view_as": False})()
        self.email = next((p for p in parts if "@" in p), None)


def _row(columns: Sequence[str], values: Sequence[Any]) -> dict[str, Any]:
    return dict(zip(columns, values))


class Memory:
    """The memory store over one Postgres database (``connect``: a context manager giving a
    connection, e.g. ``operating.pg.pool.Pool.connection``). ``sync``: writes run inline
    (tests, the command line); else through one background worker."""

    def __init__(self, connect: Callable[[], Any], *, guard: Callable[[], Any] = fb.exclusion,
                 clock: Callable[[], datetime] = _now, sync: bool = False) -> None:
        self.connect, self.guard, self.clock = connect, guard, clock
        # told of every instruction or preference the person kept, corrected or forgot
        # (reader, item id, its text or None): their stated drafting rules
        # (``operating.learning.set_stated``); set by the app
        self.stated: Optional[Callable[[Any, int, Optional[str]], Any]] = None
        # told of a learned item the person deleted (reader, its subject): the learner
        # forgets that lesson (``operating.learning.unlearn``); set by the app
        self.unlearn: Optional[Callable[[Any, str], Any]] = None
        # the model that reads what a person told the Ask about themselves (``distill``):
        # a prompt in, its reply text out, None when it gave none; set by ``for_backend``
        self.distiller: Optional[Callable[[str], Optional[str]]] = None
        self._distills: Optional[Any] = None
        self._distill_waiting = 0
        self.sync = sync
        self._jobs: "queue.Queue[Callable[[], Any]]" = queue.Queue(maxsize=QUEUE_MOST)
        self._worker: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        # core memory as read last per person (``core_held``) and their last write
        self._cores: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._written: dict[str, float] = {}

    @classmethod
    def for_dsn(cls, dsn: str, **options: Any) -> "Memory":
        from operating.pg.pool import Pool
        pool = Pool(dsn, max_size=8, timeout=2.0, connect_timeout=2,
                    statement_timeout_ms=5000)
        store = cls(pool.connection, **options)
        store.pool = pool
        return store

    @classmethod
    def for_backend(cls, backend: Any) -> Optional["Memory"]:
        """The backend's memory over its Postgres (None: no Postgres configured, so
        nothing is remembered and nothing is offered)."""
        dsn = getattr(backend, "pg_dsn", None)
        if not dsn:
            return None
        opts: dict[str, Any] = {}
        if callable(getattr(backend, "people_guard", None)):
            opts["guard"] = lambda: backend.people_guard()
        store = cls.for_dsn(dsn, **opts)
        store.distiller = default_distiller()
        return store

    # -- background writes --

    def submit(self, job: Callable[[], Any]) -> None:
        """Run ``job`` (a write) off the request path; never raises."""
        if self.sync:
            self._run(job)
            return
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._drain, daemon=True,
                                                name="plx-memory")
                self._worker.start()
        try:
            self._jobs.put_nowait(job)
        except queue.Full:
            log.warning("memory write dropped: queue full")

    def _drain(self) -> None:
        while True:
            self._run(self._jobs.get())
            self._jobs.task_done()

    @staticmethod
    def _run(job: Callable[[], Any]) -> None:
        try:
            job()
        except Exception as error:  # noqa: BLE001 - memory never fails the person's action
            log.error("memory write failed: %s", type(error).__name__)

    def flush(self, seconds: float = 10.0) -> None:
        """Wait for the queued writes (tests, shutdown)."""
        ends = time.monotonic() + seconds
        while self._jobs.unfinished_tasks and time.monotonic() < ends:
            time.sleep(0.01)

    # -- the rules every write passes --

    def _guard(self) -> Any:
        """The people exclusion, or None: the list cannot be had, so nothing is written or
        read (fail closed)."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return None
        return guard

    def _cleared(self, reader: Any, text: Any, people: Iterable[str],
                 citations: Iterable[Mapping[str, Any]], subject: Any = None,
                 own_note: bool = False
                 ) -> Optional[tuple[str, Optional[str], list[str], list[dict[str, str]]]]:
        """(text, subject, people, citations) as kept, or None when nothing may be."""
        if _not_theirs(reader):
            return None
        guard = self._guard()
        if guard is None or wl._actor_excluded(guard, reader):
            return None
        people = sorted({str(p).strip().lower() for p in people if p and str(p).strip()})
        if any(wl._person_excluded(guard, p) for p in people):
            return None
        if not own_note and (finance_text(text) or (subject and finance_text(subject))):
            return None
        cleaned = fb.clean(text, guard, MAX_TEXT)
        subject = fb.clean(subject, guard, 300) if subject else None
        if not cleaned:
            return None
        cites = []
        for cite in list(citations)[:MAX_CITATIONS]:
            handle = fb.clean_handle(cite.get("handle"), guard)
            if handle is None:
                return None   # an excluded (or undecidable) person's mailbox or chat
            label = fb.clean(str(cite.get("label") or ""), guard, 200) or ""
            if finance_text(label):
                label = ""
            cites.append({"handle": handle, "label": label})
        return cleaned, subject, people, cites

    def log_event(self, reader: Any, *, kind: str, text: str,
                  conversation: Optional[str] = None, records: Iterable[str] = (),
                  citations: Iterable[Mapping[str, Any]] = (), people: Iterable[str] = (),
                  source_ref: Optional[str] = None, at: Optional[datetime] = None
                  ) -> Optional[int]:
        """Append one row to the person's full log; its id, or None when it may not be
        kept (module doc) or was written before (``source_ref``)."""
        if kind not in LOG_KINDS:
            raise ValueError("memory_log_kind_unknown")
        cleared = self._cleared(reader, text, people, citations)
        if cleared is None:
            return None
        text, _subject, people, cites = cleared
        recs = list(dict.fromkeys(str(r)[:700] for r in records if r))  # guard-ok: storage column width for a record reference
        with self.connect() as conn:
            row = conn.execute(
                "INSERT INTO memory.log (reader, conversation, at, kind, source_ref, text, "
                "records, citations, people) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (reader, kind, source_ref) WHERE source_ref IS NOT NULL DO "
                "NOTHING RETURNING id",
                (reader.key, (str(conversation)[:200] if conversation else None),  # guard-ok: storage column width for a key/reference, never near a real length
                 at or self.clock(), kind, (str(source_ref)[:400] if source_ref else None),  # guard-ok: storage column width for a key/reference, never near a real length
                 text, recs, json.dumps(cites), people)).fetchone()
            conn.commit()
        return int(row[0]) if row else None

    def remember(self, reader: Any, *, kind: str, text: str, source: str,
                 subject: Optional[str] = None, importance: Optional[float] = None,
                 confidence: float = 0.7, source_ref: Optional[str] = None,
                 conversation: Optional[str] = None, records: Iterable[str] = (),
                 citations: Iterable[Mapping[str, Any]] = (), people: Iterable[str] = (),
                 log_ids: Iterable[int] = (), at: Optional[datetime] = None,
                 own_note: bool = False) -> Optional[int]:
        """Keep one distilled item for ``reader``; its id, or None when it may not be kept
        (module doc). An item of the same kind and ``subject`` supersedes the person's
        earlier one; the same text again refreshes it. ``own_note`` (only with source ``you``,
        from ``write``): the person's own words skip the finance refusal. Unknown kind or source, or an
        importance or confidence outside (0, 1]: ValueError."""
        if kind not in ITEM_KINDS or source not in SOURCES:
            raise ValueError("memory_kind_or_source_unknown")
        if own_note and source != "you":
            raise ValueError("memory_own_note_needs_source_you")
        importance = IMPORTANCE.get(kind, 0.5) if importance is None else importance
        for value in (importance, confidence):
            if not isinstance(value, (int, float)) or isinstance(value, bool) \
                    or not 0 < value <= 1:
                raise ValueError("memory_score_invalid")
        cleared = self._cleared(reader, text, people, citations, subject, own_note)
        if cleared is None:
            return None
        text, subject, people, cites = cleared
        recs = list(dict.fromkeys(str(r)[:700] for r in records if r))  # guard-ok: storage column width for a record reference
        when = at or self.clock()
        ids = sorted({int(i) for i in log_ids})
        with self.connect() as conn:
            if subject and source in RELEARNED and conn.execute(
                    "SELECT 1 FROM memory.item WHERE reader = %s AND subject = %s AND ("
                    "(kind = %s AND source = %s AND deleted_at IS NOT NULL) OR (source = "
                    "'you' AND (deleted_at IS NOT NULL OR superseded_by IS NULL))) LIMIT 1",
                    (reader.key, subject, kind, source)).fetchone():
                conn.rollback()
                # the person deleted it, or corrected it in their own words (kept or
                # deleted since): never learned again unseen, never over their words
                return None
            if subject:
                same = conn.execute(
                    "SELECT id, text FROM memory.item WHERE reader = %s AND kind = %s AND "
                    "subject = %s AND superseded_by IS NULL AND deleted_at IS NULL "
                    "ORDER BY id DESC FOR UPDATE", (reader.key, kind, subject)).fetchall()
                if same and same[0][1] == text:
                    conn.execute(
                        "UPDATE memory.item SET at = greatest(at, %s), confidence = "
                        "least(1.0, confidence + 0.05), importance = greatest(importance, %s),"
                        " log_ids = ARRAY(SELECT DISTINCT i FROM unnest(log_ids || %s::bigint[]) i ORDER BY i) "
                        "WHERE id = %s", (when, float(importance), ids, same[0][0]))
                    conn.commit()
                    self._wrote(reader.key)
                    return int(same[0][0])
            row = conn.execute(
                "INSERT INTO memory.item (reader, kind, source, source_ref, conversation, at, "
                "subject, text, records, citations, people, log_ids, importance, confidence) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT "
                "(reader, kind, source, source_ref) WHERE source_ref IS NOT NULL DO NOTHING "
                "RETURNING id",
                # guard-ok: storage column width for a key/reference, never near a real length
                (reader.key, kind, source, (str(source_ref)[:400] if source_ref else None),
                 (str(conversation)[:200] if conversation else None), when, subject, text,  # guard-ok: storage column width for a key/reference
                 recs, json.dumps(cites), people, ids, float(importance),
                 float(confidence))).fetchone()
            if row is None:
                conn.commit()
                return None   # written before (a retried write)
            new = int(row[0])
            replaced = []
            if subject:
                replaced = [int(r[0]) for r in conn.execute(
                    "UPDATE memory.item SET superseded_by = %s WHERE reader = %s AND kind = %s "
                    "AND subject = %s AND id <> %s AND superseded_by IS NULL RETURNING id",
                    (new, reader.key, kind, subject, new)).fetchall()]
            conn.commit()
        self._wrote(reader.key)
        for old in replaced:   # a superseded item states no rule any more
            self._tell_stated(reader, old, None)
        return new

    # -- reads --

    def _reading(self, reader: Any) -> Any:
        """The exclusion for a read by ``reader``, or None: nothing may be read (the list
        cannot decide, the reader is excluded, or it is a view-as session: memory is the
        person's own, never shown to someone viewing as them)."""
        if _not_theirs(reader):
            return None
        guard = self._guard()
        if guard is None or wl._actor_excluded(guard, reader):
            return None
        return guard

    @staticmethod
    def _clear(guard: Any, row: Mapping[str, Any]) -> bool:
        """Whether a stored row is still clear of the exclusion as it is now: no person it
        involves and no citation of a mailbox or chat of someone excluded since it was
        written (their own data). A row whose text merely names one is clear."""
        if any(wl._person_excluded(guard, p) for p in row.get("people") or ()):
            return False
        return all(fb.clean_handle(c.get("handle"), guard) is not None
                   for c in row.get("citations") or ())

    @staticmethod
    def _budget(conn: Any, ms: Optional[float]) -> None:
        if ms is not None:
            conn.execute("SELECT set_config('statement_timeout', %s, true)",
                         (f"{max(1, int(ms))}ms",))

    @staticmethod
    def _openable(rows: list[dict[str, Any]],
                  decide: Optional[Callable[[list[str]], Mapping[str, Any]]]
                  ) -> list[dict[str, Any]]:
        """Rows whose every citation the person may open now (``decide``; undecidable:
        withheld)."""
        handles = sorted({h for r in rows for h in Memory._cited(r)})
        if not handles or decide is None:
            return rows
        try:
            decided = dict(decide(handles))
        except Exception as error:  # noqa: BLE001 - undecidable: every cited row withheld
            log.warning("memory decisions failed, cited rows withheld: %s",
                        type(error).__name__)
            decided = {}
        return [r for r in rows if all(h in decided and decided[h] is None
                                       for h in Memory._cited(r))]

    @staticmethod
    def _cited(row: Mapping[str, Any]) -> list[str]:
        """What decides whether the person may still see ``row``: its citations; an Ask
        answer logged without any (11-18 to 12-15 the engine's sources were not read into
        memory) is decided as its kept answer (``ASK_SOURCE``, from its ``source_ref``)."""
        handles = [c["handle"] for c in row.get("citations") or ()]
        ref = str(row.get("source_ref") or "")
        if not handles and row.get("kind") == "answer" and ref.startswith("a:") and ref[2:]:
            handles = [ASK_SOURCE + ref[2:]]
        return handles

    _ITEM_COLUMNS = ("id", "kind", "source", "conversation", "at", "subject", "text",
                     "records", "citations", "people", "log_ids", "importance", "confidence")

    def core(self, reader: Any, *, chars: int = CORE_CHARS, conn: Any = None,
             budget_ms: Optional[float] = None,
             decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None
             ) -> list[dict[str, Any]]:
        """Core memory: the person's standing items by importance x recency, as many as fit
        in ``chars`` (the rest are evicted from core, never from search)."""
        guard = self._reading(reader)
        if guard is None:
            return []
        rows = self._query(conn, budget_ms, (
            "SELECT " + ", ".join(self._ITEM_COLUMNS) + " FROM memory.item WHERE reader = %s "
            "AND kind = ANY(%s) AND superseded_by IS NULL AND deleted_at IS NULL" + ANSWER_FACT
            + " ORDER BY importance DESC, at DESC LIMIT 1000"), (reader.key, list(CORE_KINDS)))  # guard-ok: core profile read bounded at 1000 active items
        now = self.clock()
        items = [_row(self._ITEM_COLUMNS, r) for r in rows]
        items = [i for i in items if self._clear(guard, i)]
        for item in items:
            item["rank"] = float(item["importance"]) * _recency(
                now, item["at"], CORE_HALF_LIFE_DAYS) * (0.6 + 0.4 * float(item["confidence"]))
        items.sort(key=lambda i: (-i["rank"], -i["id"]))
        out, size = [], 0
        seen_learn: set[tuple[str, str]] = set()
        for item in self._openable(items, decide):
            pub = self._public(item)
            if not pub.get("text"):
                continue
            if pub.get("source") == "learn":
                dedupe_key = (str(pub.get("kind") or ""), str(pub["text"]).strip().lower())
                if dedupe_key in seen_learn:
                    continue
                seen_learn.add(dedupe_key)
            line = len(say(pub)) + 3
            if size + line > chars:
                continue
            out.append(pub)
            size += line
        return out

    def _query(self, conn: Any, budget_ms: Optional[float], sql: str, args: Sequence[Any]
               ) -> list[tuple]:
        if conn is not None:
            self._budget(conn, budget_ms)
            return conn.execute(sql, args).fetchall()
        with self.connect() as own:
            self._budget(own, budget_ms)
            rows = own.execute(sql, args).fetchall()
            own.rollback()
        return rows

    @staticmethod
    def _public(row: Mapping[str, Any]) -> dict[str, Any]:
        from operating.learning import clean_memory_item_text
        out = {k: v for k, v in row.items() if k not in ("people", "rank", "lex", "tri",
                                                          "rec")}
        if isinstance(out.get("at"), datetime):
            out["at"] = _iso(out["at"])
        for name in ("importance", "confidence", "score"):
            if out.get(name) is not None:
                out[name] = round(float(out[name]), 3)
        out["records"] = list(out.get("records") or ())
        out["citations"] = list(out.get("citations") or ())
        if "log_ids" in out:
            out["log_ids"] = [int(i) for i in out["log_ids"] or ()]
        if out.get("source") == "learn" and out.get("kind") == "preference":
            out["text"] = clean_memory_item_text(
                out.get("source"), out.get("kind"), out.get("subject"), out.get("text"),
            )
        return out

    def core_held(self, reader: Any, *, conn: Any = None, budget_ms: Optional[float] = None,
                  decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None
                  ) -> list[dict[str, Any]]:
        """``core`` as read last for this person (within ``CORE_SECONDS``, and before any
        write of theirs since), else read now; the exclusion and ``decide`` apply on every
        call (a held item someone is excluded from since, or closed to the person, drops)."""
        guard = self._reading(reader)
        if guard is None:
            return []
        now = time.monotonic()
        with self._lock:
            held = self._cores.get(reader.key)
        if held is None or now - held[0] > CORE_SECONDS:
            items = self.core(reader, conn=conn, budget_ms=budget_ms, chars=CORE_CHARS * 2)
            with self._lock:
                if self._written.get(reader.key, 0.0) <= now:
                    self._cores[reader.key] = (now, items)
        else:
            items = held[1]
        out, size = [], 0
        for item in self._openable([i for i in items if self._clear(guard, i)], decide):
            line = len(say(item)) + 3
            if size + line > CORE_CHARS:
                continue
            out.append(item)
            size += line
        return out

    def _wrote(self, reader_key: str) -> None:
        """A write for this person: their held core is read again."""
        with self._lock:
            self._cores.pop(reader_key, None)
            self._written[reader_key] = time.monotonic()

    _LOG_COLUMNS = ("id", "conversation", "at", "kind", "text", "records", "citations",
                    "people", "source_ref")

    def turns(self, reader: Any, ids: Sequence[int], *,
              decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None
              ) -> list[dict[str, Any]]:
        """The person's own log rows by id (never another's), oldest first."""
        guard = self._reading(reader)
        if guard is None or not ids:
            return []
        rows = [_row(self._LOG_COLUMNS, r) for r in self._query(None, None, (
            "SELECT " + ", ".join(self._LOG_COLUMNS) + " FROM memory.log WHERE reader = %s "
            "AND id = ANY(%s) ORDER BY id"), (reader.key, [int(i) for i in ids][:100]))]  # guard-ok: one tool call's read budget; the caller pages by id
        rows = [r for r in rows if self._clear(guard, r)]
        return [self._public(r) for r in self._openable(rows, decide)]

    def search(self, reader: Any, query: str, *, records: Sequence[str] = (),
               limit: int = 8, budget_ms: Optional[float] = None, conn: Any = None,
               skip_conversation: Optional[str] = None, skip_ids: Iterable[int] = (),
               decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None,
               keep_stale: bool = True) -> list[dict[str, Any]]:
        """The person's items and log rows most relevant to ``query`` and the ``records``
        it names, best first: full text, trigram word similarity and record ids find
        them; re-ranked by how much of the question each covers, its kind, importance or
        confidence and recency. [] while the exclusion cannot decide, for an excluded
        reader, or when the read does not fit ``budget_ms``."""
        guard = self._reading(reader)
        if guard is None:
            return []
        terms = _terms(query)
        records = [str(r) for r in records if r][:50]  # guard-ok: bounded retrieval probe; matches TOOL_SPEC maxItems
        if not terms and not records:
            return []
        # Candidates come from bounded probes, newest first, so a word in every row (the
        # person's usual supplier) never makes the read scan their whole history: all the
        # words; the codes and numbers alone (a lot, an order); the records named; any
        # word; a name written differently (trigram). Only those are scored.
        either = " | ".join(terms) or "x_no_term_x"
        params = {"reader": reader.key, "records": records, "every": " & ".join(terms)
                  or "x_no_term_x", "either": either,
                  "codes": " | ".join(t for t in terms if _DIGIT.search(t) and len(t) >= 3)
                  # guard-ok: bounded retrieval probe terms
                  or "x_no_term_x", "near": [t for t in terms if len(t) >= 5
                                             and not _DIGIT.search(t)][:8]}
        probes = (("tsv @@ (to_tsquery('english', %(every)s) || to_tsquery('simple', "
                   "%(every)s))", 100),
                  ("tsv @@ to_tsquery('simple', %(codes)s)", 100),
                  ("records && %(records)s::text[]", 100),
                  ("tsv @@ (to_tsquery('english', %(either)s) || to_tsquery('simple', "
                   "%(either)s))", 120),
                  ("text %%> ANY(%(near)s::text[])", 40))

        def sql(table: str, columns: Sequence[str], active: str) -> str:
            found = " UNION ".join(
                f"(SELECT id FROM {table} WHERE reader = %(reader)s{active} AND {probe} "
                f"ORDER BY at DESC LIMIT {most})" for probe, most in probes)
            return ("WITH found AS (" + found + "), query AS (SELECT to_tsquery('english', "
                    "%(either)s) || to_tsquery('simple', %(either)s) AS q) SELECT "
                    + ", ".join("t." + c for c in columns) + ", ts_rank_cd(t.tsv, query.q, 32), "
                    "coalesce((SELECT max(word_similarity(k, t.text)) FROM unnest("
                    "%(near)s::text[]) k), 0), cardinality(ARRAY(SELECT unnest(t.records) "
                    "INTERSECT SELECT unnest(%(records)s::text[]))) FROM " + table
                    + " t JOIN found USING (id), query")
        args = params
        started = time.monotonic()
        try:
            item_rows = self._query(conn, budget_ms, sql(
                "memory.item", self._ITEM_COLUMNS,
                " AND superseded_by IS NULL AND deleted_at IS NULL" + ANSWER_FACT), args)
            left = None if budget_ms is None else \
                budget_ms - (time.monotonic() - started) * 1000
            if left is not None and left <= 1:
                raise TimeoutError
            log_rows = self._query(conn, left, sql("memory.log", self._LOG_COLUMNS, ""), args)
        except Exception as error:  # noqa: BLE001 - over budget or unreachable: nothing
            log.warning("memory search skipped: %s", type(error).__name__)
            return []
        now, skip = self.clock(), set(skip_ids)
        # the answers a later fact superseded (its log rows): never offered as they stand
        try:
            stale = {int(r[0]) for r in self._query(conn, None, (
                "SELECT DISTINCT unnest(log_ids) FROM memory.item WHERE reader = %s AND "
                "superseded_by IS NOT NULL AND deleted_at IS NULL"), (reader.key,))}
        except Exception as error:  # noqa: BLE001 - unknown: no answer offered as current
            log.warning("memory stale rows unread: %s", type(error).__name__)
            stale = None
        found = []
        for where, columns, rows in (("core", self._ITEM_COLUMNS, item_rows),
                                     ("log", self._LOG_COLUMNS, log_rows)):
            for values in rows:
                row = _row(columns, values[:len(columns)])
                lex, near_score, rec = values[len(columns):]
                if not self._clear(guard, row):
                    continue
                if where == "log" and (row["id"] in skip or (
                        skip_conversation and row["conversation"] == skip_conversation)):
                    continue
                if where == "log" and row["kind"] in ("question", "answer") and (
                        stale is None or row["id"] in stale):
                    if not keep_stale:
                        continue
                    row["superseded"] = True   # said then; a later answer replaced it
                relevance = (0.45 * _coverage(terms, f"{row.get('subject') or ''} "
                                                     f"{row['text']}")
                             + 0.25 * min(1.0, 3 * float(lex)) + 0.2 * float(near_score or 0)
                             + 0.35 * min(1, int(rec)))
                weight = (0.6 + 0.4 * float(row["importance"])) * (
                    0.5 + 0.5 * float(row["confidence"])) if where == "core" else 0.85
                row["score"] = relevance * KIND_WEIGHT[row["kind"]] * weight * _recency(
                    now, row["at"], HALF_LIFE_DAYS)
                row["where"] = where
                found.append(row)
        found.sort(key=lambda r: (-r["score"], r["where"], -r["id"]))
        out, per = [], {}
        for row in found:
            conversation = row.get("conversation")
            if conversation and row["where"] == "log":
                if per.get(conversation, 0) >= PER_CONVERSATION:
                    continue
                per[conversation] = per.get(conversation, 0) + 1
            out.append(row)
            if len(out) >= limit * 2:
                break
        res: list[dict[str, Any]] = []
        seen_learn: set[tuple[str, str]] = set()
        for r in self._openable(out, decide):
            pub = self._public(r)
            if not pub.get("text"):
                continue
            if pub.get("source") == "learn" and pub.get("where") == "core":
                dedupe_key = (str(pub.get("kind") or ""), str(pub["text"]).strip().lower())
                if dedupe_key in seen_learn:
                    continue
                seen_learn.add(dedupe_key)
            res.append(pub)
            if len(res) >= limit:
                break
        return res

    # -- tier 2: the conversation --

    def _conversation_rows(self, reader: Any, conversation: str, conn: Any,
                           budget_ms: Optional[float], guard: Any,
                           decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None
                           ) -> list[dict[str, Any]]:
        rows = [_row(self._LOG_COLUMNS, r) for r in self._query(conn, budget_ms, (
            "SELECT " + ", ".join(self._LOG_COLUMNS) + " FROM memory.log WHERE reader = %s "
            "AND conversation = %s AND kind <> 'tool_call' ORDER BY id DESC LIMIT 1000"),
            (reader.key, conversation))]  # guard-ok: conversation working-window history read capped at 1000 turns
        rows.reverse()
        return self._openable([r for r in rows if self._clear(guard, r)], decide)

    @staticmethod
    def _turn_line(row: Mapping[str, Any]) -> str:
        who = {"question": "They asked", "answer": "Answer", "clarify": "They chose",
               "decision": "They decided", "action": "They did", "draft": "Draft",
               "edit": "They edited", "feedback": "They rated", "note": "They noted"}.get(
            row["kind"], row["kind"])
        return f"#{row['id']} {who}: {row['text']}"

    @staticmethod
    def fold(rows: Sequence[Mapping[str, Any]], chars: int) -> str:
        """The running summary of ``rows`` (older turns of a conversation) within
        ``chars``: decisions made, open items, the records named and, newest first as
        room allows, one line per turn; every line names the log ids it came from."""
        decisions = [f"#{r['id']} {r['text']}" for r in rows
                     if r["kind"] in ("clarify", "decision", "action", "edit")]
        open_items = [f"#{r['id']} {_first_sentence(r['text'], 500)}" for r in rows
                      if r["kind"] == "answer" and r["text"].startswith(OPEN_MARK)]
        entities: dict[str, list[int]] = {}
        for r in rows:
            for rec in r["records"] or ():
                entities.setdefault(rec, []).append(int(r["id"]))
        head = [f"Summary of {len(rows)} earlier entries (log ids "
                f"#{rows[0]['id']}-#{rows[-1]['id']}; plx.memory ids reads any in full)."]
        if decisions:
            head.append("Decisions: " + "; ".join(decisions[-25:]))
        if open_items:
            head.append("Open: " + "; ".join(open_items[-20:]))
        if entities:
            head.append("Records: " + ", ".join(
                f"{rec} (#{', #'.join(map(str, ids[-5:]))})"
                for rec, ids in list(entities.items())[-40:]))
        text = "\n".join(head)
        lines = []
        for r in reversed(rows):
            if r["kind"] not in ("question", "answer"):
                continue
            said = _first_sentence(r["text"], 400 if r["kind"] == "question" else 500)
            line = f"#{r['id']} {'asked' if r['kind'] == 'question' else 'answer'}: {said}"
            if len(text) + sum(len(x) + 1 for x in lines) + len(line) + 8 > chars:
                break
            lines.append(line)
        if lines:
            text += "\nTurns:\n" + "\n".join(reversed(lines))
        return cut(text, chars).text

    def working(self, reader: Any, conversation: str, *, chars: int = WORK_CHARS,
                conn: Any = None, budget_ms: Optional[float] = None,
                decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None,
                defer: bool = False) -> dict[str, Any]:
        """The conversation so far (module doc): ``summary`` (None while it fits
        verbatim), the ``turns`` kept verbatim, the log ids ``folded``. A fold is kept as
        the conversation's summary item, superseding the one before (off the request
        path; ``defer``: handed back as ``keep`` for the caller to submit after its
        reads)."""
        guard = self._reading(reader)
        if guard is None or not conversation:
            return {"summary": None, "turns": [], "folded": []}
        rows = self._conversation_rows(reader, conversation, conn, budget_ms, guard, decide)
        lines = [self._turn_line(r)[:ANSWER_CHARS] for r in rows]
        if sum(len(x) + 1 for x in lines) <= FOLD_AT * chars:
            return {"summary": None, "turns": lines, "folded": []}
        keep, size = 0, 0
        for line in reversed(lines):
            if keep >= 2 and size + len(line) > RECENT_SHARE * chars:
                break
            keep, size = keep + 1, size + len(line) + 1
        older = rows[:len(rows) - keep]
        summary = self.fold(older, int(SUMMARY_SHARE * chars)) if older else None
        folded = [int(r["id"]) for r in older]
        if summary:
            records = list(dict.fromkeys(rec for r in older for rec in r["records"] or ()))
            # the summary carries every citation of the turns it folds: withheld at read
            # when any of them is closed to the person
            cites = list({c["handle"]: c for r in older for c in r["citations"] or ()}.values())
            keep = (lambda: self.remember(
                reader, kind="summary", source="working", text=summary,
                subject=f"conversation:{conversation}", conversation=conversation,
                records=records, citations=cites, log_ids=folded, importance=0.5,
                confidence=0.9)) if len(cites) <= MAX_CITATIONS else None
            if keep is not None and not defer:
                self.submit(keep)
        return {"summary": summary, "turns": lines[len(older):], "folded": folded,
                **({"keep": keep} if summary and defer else {})}

    def last_session(self, reader: Any, conversation: Optional[str], *,
                     chars: int = SESSION_CHARS, conn: Any = None,
                     budget_ms: Optional[float] = None,
                     decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None
                     ) -> Optional[str]:
        """The person's most recent other conversation, summarised (open items first)."""
        guard = self._reading(reader)
        if guard is None:
            return None
        found = self._query(conn, budget_ms, (
            "SELECT conversation FROM memory.log WHERE reader = %s AND conversation IS NOT "
            "NULL AND conversation IS DISTINCT FROM %s ORDER BY id DESC LIMIT 1"),
            (reader.key, conversation))
        if not found:
            return None
        rows = self._conversation_rows(reader, found[0][0], conn, budget_ms, guard, decide)
        if not rows:
            return None
        return f"Last session ({_iso(rows[-1]['at'])[:10]}): " + self.fold(rows, chars)

    def recent_sessions(self, reader: Any, conversation: Optional[str], *,
                        chars: int = SESSION_CHARS, conn: Any = None,
                        budget_ms: Optional[float] = None,
                        decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None
                        ) -> Optional[str]:
        """The person's latest other conversations as their kept summaries (``distill``),
        newest first, as many as fit in ``chars`` (every one stays searchable: plx.history
        and the log); none kept yet: the last session folded from its turns
        (``last_session``), said to be that."""
        guard = self._reading(reader)
        if guard is None:
            return None
        rows = [_row(self._ITEM_COLUMNS, r) for r in self._query(conn, budget_ms, (
            "SELECT " + ", ".join(self._ITEM_COLUMNS) + " FROM memory.item WHERE reader = %s "
            "AND kind = 'summary' AND superseded_by IS NULL AND deleted_at IS NULL AND "
            "subject IS DISTINCT FROM %s ORDER BY at DESC, id DESC LIMIT 200"),  # guard-ok: newest summaries probe; every one stays searchable and the cut is said
            (reader.key, f"conversation:{conversation}" if conversation else None))]
        lines, size, left_out = [], 0, 0
        for r in self._openable([r for r in rows if self._clear(guard, r)], decide):
            line = f"- ({_iso(r['at'])[:10]}) {r['text']}"
            if size + len(line) > chars:
                left_out += 1
                continue
            lines.append(line)
            size += len(line) + 1
        if not lines:
            folded = self.last_session(reader, conversation, conn=conn, budget_ms=budget_ms,
                                       decide=decide)
            return folded and folded + " (folded from its turns: no summary kept yet)"
        more = (f"\n({left_out} older conversation summaries not shown here: plx.history "
                "finds them)") if left_out else ""
        return "Recent conversations (newest first):\n" + "\n".join(lines) + more

    # -- each turn --

    def context(self, reader: Any, question: str, *, conversation: Optional[str] = None,
                records: Sequence[str] = (),
                decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None,
                budget_ms: float = CONTEXT_MS) -> str:
        """What the Ask agent is told before its first turn: core memory (held per person,
        ``core_held``), the conversation so far (or the last session) and the top results
        for the question from items and the log, each under its size budget. The three
        reads run at once, each on its own connection with statements bounded by what is
        left of ``budget_ms``; past ``budget_ms`` plus ``CONTEXT_GRACE_MS`` the turn takes
        what has arrived and a read still running finishes on its own, so no stall (a busy
        database, a throttled process) holds up the Ask. ``""``: nothing remembered or
        nothing readable."""
        started = time.monotonic()
        got: dict[str, Any] = {}

        def left() -> float:
            return budget_ms - (time.monotonic() - started) * 1000

        def stage(name: str, read: Callable[[Any], Any]) -> None:
            try:
                if left() <= 5:
                    return
                with self.connect() as conn:
                    got[name] = read(conn)
                    conn.rollback()
            except Exception as error:  # noqa: BLE001 - never holds up the Ask
                log.warning("memory context stage %s skipped: %s", name, type(error).__name__)

        def conversation_so_far(conn: Any) -> Any:
            if conversation:
                here = self.working(reader, conversation, conn=conn, budget_ms=left(),
                                    decide=decide, defer=True)
                if here["turns"] or here["summary"]:
                    return here
            return None

        stages = {
            "core": lambda conn: self.core_held(reader, conn=conn, budget_ms=left(),
                                               decide=decide),
            "here": conversation_so_far,
            "sessions": lambda conn: self.recent_sessions(reader, conversation, conn=conn,
                                                          budget_ms=left(), decide=decide),
            "found": lambda conn: self.search(
                reader, question, records=records, limit=RETRIEVE_MOST + 6,
                budget_ms=left(), conn=conn, decide=decide, keep_stale=False)}
        threads = [threading.Thread(target=stage, args=(name, read), daemon=True,
                                    name=f"plx-memory-{name}")
                   for name, read in stages.items()]
        for thread in threads:
            thread.start()
        ends = started + (budget_ms + CONTEXT_GRACE_MS) / 1000
        for thread in threads:
            thread.join(max(0.0, ends - time.monotonic()))
        if any(thread.is_alive() for thread in threads):
            log.warning("memory context cut at its wall")
        got = dict(got)
        parts: list[str] = []
        core = got.get("core") or []
        if core:
            parts.append("Core memory:\n" + "\n".join("- " + say(i) for i in core))
        here, shown = got.get("here"), set()
        if isinstance(here, dict):
            parts.append("This conversation so far:\n" + "\n".join(
                ([here["summary"]] if here["summary"] else []) + here["turns"]))
            shown = {int(t.split(" ", 1)[0][1:]) for t in here["turns"] if t.startswith("#")}
            if here.get("keep") is not None:
                self.submit(here["keep"])   # the fold, kept off the turn
        if isinstance(got.get("sessions"), str):
            parts.append(got["sessions"])
        in_core = {c["id"] for c in core}
        lines, size = [], 0
        for r in got.get("found") or []:
            if r["score"] < MIN_SCORE or (r["where"] == "core" and r["id"] in in_core) \
                    or (r["where"] == "log" and r["id"] in shown):
                continue
            line = "- " + say(r)
            if size + len(line) > RETRIEVE_CHARS or len(lines) >= RETRIEVE_MOST:
                break
            lines.append(line)
            size += len(line)
        if lines:
            parts.append("Relevant from earlier conversations:\n" + "\n".join(lines))
        return CONTEXT_HEADING + "\n" + "\n\n".join(parts) if parts else ""

    def tool(self, reader: Any, decide: Optional[Callable[[list[str]], Mapping[str, Any]]]
             = None) -> Any:
        """The agent's ``plx.memory`` bound to ``reader`` (``agent_session.LocalTool``);
        an argument outside its schema is refused, never guessed."""
        from operating.agent_session import LocalTool

        def call(arguments: dict[str, Any]) -> dict[str, Any]:
            props = TOOL_SPEC["inputSchema"]["properties"]
            max_query = props["query"]["maxLength"]
            max_records = props["records"]["maxItems"]
            max_ids = props["ids"]["maxItems"]
            max_limit = props["limit"]["maximum"]
            query, ids = arguments.get("query"), arguments.get("ids") or []
            records, limit = arguments.get("records") or [], arguments.get("limit") or 20
            if set(arguments) - set(props) \
                    or (query is not None and (not isinstance(query, str)
                                               or not query.strip() or len(query) > max_query)) \
                    or (query is None and not ids) \
                    or not isinstance(records, list) or len(records) > max_records \
                    or not all(isinstance(r, str) for r in records) \
                    or not isinstance(ids, list) or len(ids) > max_ids \
                    or not all(type(i) is int and i > 0 for i in ids) \
                    or type(limit) is not int or not 1 <= limit <= max_limit:
                return {"ok": False, "error": "invalid_arguments"}
            # guard-ok: an ISO timestamp's first sixteen characters are its minute, not a cut
            out = [{"log_id": r["id"], "at": r["at"][:16], "kind": r["kind"],
                    "text": r["text"], "records": r["records"],
                    "sources": [c["label"] for c in r["citations"] if c.get("label")]}
                   for r in self.turns(reader, ids, decide=decide)]
            search_more = False
            if query:
                found = self.search(reader, query, records=records,
                                    limit=limit + 1, decide=decide,
                                    budget_ms=TOOL_MS)
                search_more = len(found) > limit
                # guard-ok: an ISO timestamp's first sixteen characters are its minute, not a cut
                out += [{("item_id" if r["where"] == "core" else "log_id"): r["id"],
                         "at": r["at"][:16], "kind": r["kind"], "text": r["text"],
                         "records": r["records"],
                         "sources": [c["label"] for c in r["citations"] if c.get("label")],
                         **({"from_log": r["log_ids"]} if r.get("log_ids") else {}),
                         **({"superseded": "a later answer replaced this"}
                            if r.get("superseded") else {})}
                        for r in found[:limit]]  # guard-ok: limit checked against TOOL_SPEC; search_more surfaces truncation
            return {"ok": True, "items": out, "returned": len(out),
                    "truncated": bool(search_more),
                    "note": "Memory is what was said then: read a record again before stating it."}
        return LocalTool(TOOL_SPEC, call)

    # -- the person's own review --

    def items(self, reader: Any, *, kinds: Sequence[str] = CORE_KINDS, limit: Optional[int] = 1000,
              decide: Optional[Callable[[list[str]], Mapping[str, Any]]] = None,
              about: Optional[Sequence[str]] = None) -> list[dict[str, Any]]:
        """The person's own items as they now stand (newest first). ``limit`` None: all of
        them. ``about``: only items that name one of these record ids."""
        if any(k not in ITEM_KINDS for k in kinds):
            raise ValueError("memory_kind_unknown")
        guard = self._reading(reader)
        if guard is None:
            return []
        args: list[Any] = [reader.key, list(kinds)]
        where = ""
        if about is not None:
            where = " AND records && %s::text[]"
            args.append([str(a) for a in about])
        tail = ""
        if limit is not None:
            tail = " LIMIT %s"
            args.append(int(limit))
        rows = [_row(self._ITEM_COLUMNS, r) for r in self._query(None, ITEMS_MS, (
            "SELECT " + ", ".join(self._ITEM_COLUMNS) + " FROM memory.item WHERE reader = %s "
            "AND kind = ANY(%s) AND deleted_at IS NULL AND superseded_by IS NULL" + ANSWER_FACT
            + where + " ORDER BY at DESC, id DESC" + tail), tuple(args))]
        out = []
        seen_learn: set[tuple[str, str]] = set()
        for r in self._openable(
            [r for r in rows if self._clear(guard, r)], decide
        ):
            pub = self._public(r)
            if not pub.get("text"):
                continue
            if pub.get("source") == "learn":
                dedupe_key = (str(pub.get("kind") or ""), str(pub["text"]).strip().lower())
                if dedupe_key in seen_learn:
                    continue
                seen_learn.add(dedupe_key)
            out.append(pub)
        return out

    def handles(self, reader: Any, most: int = 2000) -> list[str]:
        """The sources the person's standing items and recent log rows cite (what a turn
        may need decided: ``Decisions.warm``)."""
        if self._reading(reader) is None:
            return []
        # guard-ok: a cache-warming probe of the newest rows; a colder citation is decided on demand
        rows = self._query(None, 500, (
            "SELECT DISTINCT c->>'handle' FROM (SELECT citations FROM memory.item WHERE "  # guard-ok: newest-rows cache-warming probe; colder citations are decided on demand
            "reader = %s AND superseded_by IS NULL AND deleted_at IS NULL UNION ALL (SELECT "
            "citations FROM memory.log WHERE reader = %s ORDER BY id DESC LIMIT 400)) r, "  # guard-ok: a cache-warming probe of the newest rows; a colder citation is decided on demand
            "jsonb_array_elements(r.citations) c LIMIT %s"), (reader.key, reader.key, most))
        return [r[0] for r in rows if r[0]]

    def forgotten(self, reader: Any, source: Optional[str] = None) -> set[str]:
        """The subjects of the person's items they deleted (of ``source``): what a learner
        must not offer again."""
        if self._reading(reader) is None:
            return set()
        rows = self._query(None, None, (
            "SELECT DISTINCT subject FROM memory.item WHERE reader = %s AND deleted_at IS NOT "
            "NULL AND subject IS NOT NULL" + (" AND source = %s" if source else "")),
            (reader.key, source) if source else (reader.key,))
        return {r[0] for r in rows}

    def forget(self, reader: Any, item_id: int) -> bool:
        """Delete one of the person's own items (never another's): True when it was theirs
        and not deleted before. Kept as deleted, so it is not learned again unseen."""
        if _not_theirs(reader):
            return False
        with self.connect() as conn:
            gone = conn.execute(
                "UPDATE memory.item SET deleted_at = now() WHERE id = %s AND reader = %s AND "
                "deleted_at IS NULL RETURNING source, subject",
                (int(item_id), reader.key)).fetchall()
            conn.commit()
        self._wrote(reader.key)
        if gone:
            self._tell_stated(reader, int(item_id), None)
            source, subject = gone[0][0], gone[0][1]
            if source == "learn" and subject and self.unlearn is not None:
                try:
                    self.unlearn(reader, str(subject))
                except Exception as error:  # noqa: BLE001 - the delete itself stands
                    logging.getLogger("operator_api.memory").warning(
                        "lesson not forgotten: %s", type(error).__name__)
        return bool(gone)

    def write(self, reader: Any, *, kind: str, text: str, replaces: Optional[int] = None,
              records: Iterable[str] = (), personal: bool = True
              ) -> tuple[Optional[int], Optional[str]]:
        """The person's own words kept as one of their items (source ``you``), or one of
        their items corrected (``replaces``: the new text supersedes it and keeps its
        subject, so a learner never writes over the correction). ``personal``: the words are the
        person's own, typed by them (default), so a mention of pay or finance is kept private
        to them; False (words a model composed) keeps the finance refusal. (id, None), or (None, why)
        with ``why`` a ``WRITE_REFUSED`` key. Every check of ``remember`` applies: view-as
        writes nothing, the exclusion fails closed, pay and finance are never kept.
        ``records``: the object ids the note is about (a meeting, customer or supplier the
        person writes it from), kept with it so the brief of that record, the Ask and the
        Assist sessions read it back; a note is private to the person who wrote it."""
        text = " ".join(str(text or "").split())
        about = list(dict.fromkeys(str(r).strip() for r in records if str(r or "").strip()))
        if any(":" not in r or len(r) > 700 for r in about):   # refused, never clipped
            return None, "records"
        if _not_theirs(reader):
            return None, "view_as"
        if kind not in WRITE_KINDS:
            return None, "kind"
        if not text:
            return None, "empty"
        if len(text) > MAX_WRITE:
            return None, "too_long"
        if not personal and finance_text(text):
            return None, "finance"
        if self._guard() is None:
            return None, "unavailable"
        subject = None
        if replaces is not None:
            with self.connect() as conn:
                old = conn.execute(
                    "SELECT subject, records FROM memory.item WHERE id = %s AND reader = %s AND kind = "
                    "ANY(%s) AND deleted_at IS NULL AND superseded_by IS NULL",
                    (int(replaces), reader.key, list(WRITE_KINDS))).fetchone()
            if old is None:
                return None, "not_found"
            subject = old[0] or f"you | {int(replaces)}"
            about = about or list(old[1] or ())   # a correction keeps what the note was about
        else:
            with self.connect() as conn:
                same = conn.execute(
                    "SELECT id FROM memory.item WHERE reader = %s AND kind = %s AND text = %s "
                    "AND records = %s::text[] AND deleted_at IS NULL AND superseded_by IS NULL "
                    "LIMIT 1", (reader.key, kind, text, about)).fetchone()
            if same is not None:
                return int(same[0]), None
        new = self.remember(reader, kind=kind, text=text, source="you", subject=subject,
                            records=about, confidence=1.0, importance=max(IMPORTANCE.get(kind, 0.5), 0.85),
                            own_note=personal)
        if new is None:
            return None, ("unavailable" if self._guard() is None else "excluded")
        if replaces is not None and new != int(replaces):
            with self.connect() as conn:
                # the kind may have changed: the subject alone did not supersede it
                conn.execute("UPDATE memory.item SET superseded_by = %s WHERE id = %s AND "
                             "reader = %s AND superseded_by IS NULL",
                             (new, int(replaces), reader.key))
                conn.commit()
            self._wrote(reader.key)
        if replaces is not None and new != int(replaces):
            self._tell_stated(reader, int(replaces), None)
        if kind in ("instruction", "preference"):
            self._tell_stated(reader, new, text)
        return new, None

    def done(self, reader: Any, item_id: int) -> bool:
        """One of the person's own commitments done: no longer used or shown, and kept in
        their memory log as done (``action``). True when it was their open commitment."""
        if _not_theirs(reader):
            return False
        with self.connect() as conn:
            row = conn.execute(
                "UPDATE memory.item SET deleted_at = now() WHERE id = %s AND reader = %s AND "
                "kind = 'commitment' AND deleted_at IS NULL AND superseded_by IS NULL "
                "RETURNING text, records", (int(item_id), reader.key)).fetchone()
            conn.commit()
        if row is None:
            return False
        self._wrote(reader.key)
        self.log_event(reader, kind="action", text=f"Done: {row[0]}"[:MAX_TEXT],
                       records=list(row[1] or ()), source_ref=f"done:{int(item_id)}")
        return True

    def _tell_stated(self, reader: Any, item_id: int, text: Optional[str]) -> None:
        if self.stated is None:
            return
        try:
            self.stated(reader, int(item_id), text)
        except Exception as error:  # noqa: BLE001 - a rule not kept never fails the write
            logging.getLogger("operator_api.memory").warning(
                "stated rules not kept: %s", type(error).__name__)

    def purge_excluded(self) -> Optional[dict[str, int]]:
        """Delete every row of or about a person the exclusion now keeps out (their own
        memory, rows involving them or citing their mail or chats); None while the exclusion
        cannot decide (nothing done)."""
        guard = self._guard()
        if guard is None:
            return None
        counts = {"log": 0, "item": 0}
        with self.connect() as conn:
            conn.execute("SELECT set_config('plx.memory_purge', 'on', true)")
            for table, columns in (("log", self._LOG_COLUMNS), ("item", self._ITEM_COLUMNS)):
                readers = [r[0] for r in conn.execute(
                    f"SELECT DISTINCT reader FROM memory.{table}").fetchall()]
                gone = [k for k in readers if wl._actor_excluded(guard, KeyReader(k))]
                # every other row read once: one involving someone excluded goes too
                named = [row["id"] for row in (_row(columns, r) for r in conn.execute(
                    f"SELECT {', '.join(columns)} FROM memory.{table} WHERE NOT "
                    "(reader = ANY(%s))", (gone,)).fetchall()) if not self._clear(guard, row)]
                counts[table] = conn.execute(
                    f"DELETE FROM memory.{table} WHERE reader = ANY(%s) OR id = ANY(%s)",
                    (gone, named)).rowcount
            conn.commit()
        with self._lock:
            self._cores.clear()
        return counts

    # -- what the request paths remember (``work_log.Notes`` and the Ask call these) --

    # -- learned from the person's chats --

    def distill_later(self, reader: Any, conversation: str, log_ids: Sequence[int]) -> None:
        """``distill`` this turn off every path: its own worker, so a model read never
        holds up the memory writes queued behind it (inline when ``sync``)."""
        if self.sync:
            self._run(lambda: self.distill(reader, conversation, log_ids))
            return
        with self._lock:
            if self._distills is None:
                from concurrent.futures import ThreadPoolExecutor
                self._distills = ThreadPoolExecutor(max_workers=DISTILL_WORKERS,
                                                    thread_name_prefix="plx-memory-distill")
            if self._distill_waiting >= DISTILL_QUEUE:
                log.warning("memory distill: not distilled, %d reads already waiting",
                            self._distill_waiting)
                return
            self._distill_waiting += 1

        def job() -> None:
            try:
                self._run(lambda: self.distill(reader, conversation, log_ids))
            finally:
                with self._lock:
                    self._distill_waiting -= 1
        self._distills.submit(job)

    def distill(self, reader: Any, conversation: str, log_ids: Sequence[int]
                ) -> dict[str, Any]:
        """What this turn tells about the person, as the model reads it (who decides: the
        MODEL, from the person's own words; never a word list): facts about them and
        their work, preferences, standing instructions and commitments they stated, each
        kept as an item of source ``chat`` (one per subject; one it ``replaces`` is
        superseded; never over the person's own words, never one they deleted), and the
        conversation's summary so far (a ``summary`` item superseding the last, citing
        every source the conversation cited, so lost access withholds it). Every write
        goes through ``remember`` (the people exclusion, pay and finance refused). The
        typed outcome is returned and logged; a model that gives nothing keeps nothing."""
        guard = self._reading(reader)
        if guard is None:
            return {"status": "unavailable"}
        rows = self._conversation_rows(reader, conversation, None, None, guard)
        turn = [r for r in rows if int(r["id"]) in set(int(i) for i in log_ids)]
        if not turn:
            return {"status": "no_turn"}
        subject = f"conversation:{conversation}"
        before = [i for i in self.items(reader, kinds=("summary",), limit=None)
                  if i.get("subject") == subject]
        core = self.items(reader, kinds=CORE_KINDS, limit=None)
        given = {"summary_so_far": before[0]["text"] if before else None,
                 "this_turn": [{"kind": r["kind"], "text": r["text"]} for r in turn],
                 "remembered": [], "remembered_not_shown": 0}
        room = DISTILL_CHARS - len(json.dumps(given, ensure_ascii=False, default=str))
        for i in core:   # newest first (``items``)
            entry = {"id": i["id"], "kind": i["kind"], "text": i["text"],
                     "theirs": i.get("source") == "you"}
            size = len(json.dumps(entry, ensure_ascii=False, default=str)) + 2
            if size > room:
                given["remembered_not_shown"] += 1
                continue
            given["remembered"].append(entry)
            room -= size
        prompt = json.dumps(given, ensure_ascii=False, default=str)
        reply = self.distiller(prompt) if self.distiller is not None else None
        got = _distilled(reply)
        if got is None:
            log.warning("memory distill: %s", "no_reply" if reply is None else "unreadable")
            return {"status": "no_reply" if reply is None else "unreadable"}
        active = {int(i["id"]): i for i in core}
        kept, refused = [], 0
        for entry in got["remember"]:
            old = active.get(entry.get("replaces")) if isinstance(entry.get("replaces"),
                                                                  int) else None
            if old is not None and old.get("source") == "you":
                old = None   # the person's own words are corrected by them only
            # one item per statement: a changed one is superseded only by the id the model
            # says it replaces (a shared "about" such as "the person" would collapse them)
            about = _key(entry["text"], 8)
            item = self.remember(
                reader, kind=entry["kind"], source="chat", text=entry["text"],
                subject=(old["subject"] if old and old.get("subject")
                         and old["kind"] == entry["kind"] else
                         f"{entry['kind']} | {about}" if about else None),
                conversation=conversation, log_ids=[int(r["id"]) for r in turn],
                confidence=0.8)
            if item is None:
                refused += 1
                continue
            kept.append(item)
            if old is not None and int(old["id"]) != item:
                with self.connect() as conn:
                    gone = conn.execute(
                        "UPDATE memory.item SET superseded_by = %s WHERE id = %s AND "
                        "reader = %s AND superseded_by IS NULL", (item, int(old["id"]),
                                                                   reader.key)).rowcount
                    conn.commit()
                self._wrote(reader.key)
                if gone:   # a superseded item states no rule any more (as ``remember``)
                    self._tell_stated(reader, int(old["id"]), None)
            if entry["kind"] in ("instruction", "preference"):
                self._tell_stated(reader, item, entry["text"])
        summary = finance_free(got["summary"])
        summarised = None
        if summary:
            cites = list({c["handle"]: c for r in rows for c in r["citations"] or ()}.values())
            if len(cites) > MAX_CITATIONS:
                cites = [{"handle": ASK_SOURCE + str(r["source_ref"])[2:], "label": "Ask answer"}
                         for r in rows if str(r.get("source_ref") or "").startswith("a:")
                         ][-MAX_CITATIONS:]
            summarised = self.remember(
                reader, kind="summary", source="working", text=summary, subject=subject,
                conversation=conversation,
                records=list(dict.fromkeys(x for r in rows for x in r["records"] or ())),
                citations=cites, log_ids=[int(r["id"]) for r in rows], importance=0.5,
                confidence=0.9)
        outcome = {"status": "ok", "kept": len(kept), "refused": refused,
                   "summary": summarised is not None}
        log.info("memory distill: %s", json.dumps(outcome, sort_keys=True))
        return outcome

    def observe(self, what: str, reader: Any, *args: Any) -> None:
        """Remember what a request path did, off the request path. ``what``: answer,
        clarify, autopilot, feedback, note, action."""
        handler = {"answer": self.from_answer,
                   "clarify": self.from_clarify, "autopilot": self.from_autopilot,
                   "feedback": self.from_feedback, "note": self.from_note,
                   "action": self.from_action, "prepared": self.from_prepared}[what]
        if _not_theirs(reader):
            return
        self.submit(lambda: handler(reader, *args))

    def from_answer(self, reader: Any, answer: Mapping[str, Any]) -> list[int]:
        """An Ask turn as its reader saw it: the question and the answer in the log, the
        answer citing what it cites (``_answer_sources``) and naming the records it is about;
        then what the person told the Ask about themselves is learned by a model
        (``distill``, off the turn) and the conversation's summary kept. Nothing of a
        finance or pay answer. The values the answer stated are never kept as facts
        (``ANSWER_FACT``): they stay in the log, cited, read again before use."""
        question = str(answer.get("question") or "").strip()
        if not question or answer.get("profitability") or finance_text(question):
            return []
        conversation = answer.get("conversation_id")
        answer_id = answer.get("answer_id")
        cites, handles = self._answer_sources(answer)
        records = self._records_of(answer, handles)
        out: list[int] = []
        asked = self.log_event(reader, kind="question", text=question,
                               conversation=conversation, records=records,
                               source_ref=f"q:{answer_id}")
        if asked is None:
            return out
        out.append(asked)
        clarify = answer.get("clarify") or {}
        # the answer's own words with each host-printed table or card as its caption
        # (``ask_show.placeholders``, before any cut): memory is read back to a model, which
        # never gets a record's cells as if the assistant had said them
        from .ask_show import placeholders
        said = ("Asked back: " + finance_free(clarify.get("question"))) if clarify else \
            finance_free(placeholders(str(answer.get("direct_answer") or "")))[:ANSWER_CHARS]
        if answer.get("outcome") != "answered" and said and not clarify:
            said = OPEN_MARK + said
        gaps = [finance_free(f"{n.get('what')}") for n in answer.get("not_found") or ()
                if isinstance(n, Mapping)]
        if any(gaps):
            said += " Not found: " + "; ".join(g for g in gaps if g)[:1200]  # guard-ok: memory is a distilled recall layer, not the system of record
        if said.strip():
            if len(cites) > MAX_CITATIONS:
                # past the row's citation room the kept answer decides it whole
                cites = [{"handle": ASK_SOURCE + str(answer_id), "label": "Ask answer"}]
            replied = self.log_event(reader, kind="answer", text=said,
                                     conversation=conversation, records=records,
                                     citations=cites, source_ref=f"a:{answer_id}")
            out += [replied] if replied is not None else []
        # a service session (the canary, page measures) or a script asking through a
        # person's login (``work_log.MACHINE_ASK``) says nothing about the person
        if conversation and self.distiller is not None and not answer.get("service") \
                and not answer.get("_machine"):
            self.distill_later(reader, str(conversation), out)
        return out

    def _answer_sources(self, answer: Mapping[str, Any]
                        ) -> tuple[list[dict[str, str]], list[str]]:
        """(citations, every handle) of an answer: what it cites wherever it cites it
        (``ask_drafts.cited_handles``: the engine's ``evidence`` and the older ``facts``
        sources alike), each with its label; a query result or its row (``REOPEN_ONLY``) is
        the reopen's to decide, so the kept answer (``ASK_SOURCE``) stands for them. An
        answer whose parts cannot be decided is decided whole as its kept answer."""
        from .ask_drafts import cited_handles
        labels: dict[str, str] = {}
        for item in answer.get("evidence") or ():
            if isinstance(item, Mapping) and item.get("handle"):
                labels.setdefault(str(item["handle"]), str(item.get("title") or ""))
        for fact in answer.get("facts") or ():
            for src in (fact or {}).get("sources") or () if isinstance(fact, Mapping) else ():
                if isinstance(src, Mapping) and src.get("handle"):
                    labels.setdefault(str(src["handle"]), str(src.get("label") or ""))
        kept = ASK_SOURCE + str(answer.get("answer_id"))
        try:
            handles = cited_handles(answer)
        except ValueError:
            return [{"handle": kept, "label": "Ask answer"}], []
        cites = [{"handle": h, "label": labels.get(h, "")} for h in handles
                 if not h.startswith(REOPEN_ONLY)]
        if any(h.startswith(REOPEN_ONLY) for h in handles):
            cites.append({"handle": kept, "label": "Ask answer"})
        return cites, handles

    def _records_of(self, answer: Mapping[str, Any], handles: Sequence[str]) -> list[str]:
        """The records an answer is about, as record ids (what record pages, Assist and
        ``search(records=...)`` name): the record it was asked on (``_about``), its subjects
        (older answers), and the objects its cited sources are versions of
        (``ontology.object_versions.l1_handle``). Unreadable: the ids it names itself, said
        in the log."""
        out = [str(r) for r in answer.get("_about") or () if r]
        out += [str(s.get("object_id")) for s in answer.get("subjects") or ()
                if isinstance(s, Mapping) and s.get("object_id")]
        sources = [h for h in handles if not h.startswith(REOPEN_ONLY)]
        if sources:
            try:
                with self.connect() as conn:
                    out += [r[0] for r in conn.execute(
                        "SELECT DISTINCT object_id FROM ontology.object_versions WHERE "
                        "l1_handle = ANY(%s)", (sources,)).fetchall()]
                    conn.rollback()
            except Exception as error:  # noqa: BLE001 - the answer is still kept, said
                log.warning("memory: the records of an answer's %d sources were not read "
                            "(%s)", len(sources), type(error).__name__)
        return list(dict.fromkeys(out))

    def _keep_stated(self, reader: Any, kind: str, said: str, conversation: Optional[str],
                     log_ids: Sequence[int]) -> Optional[int]:
        """Keep the stated ``kind`` (one item per subject: the same words again refresh
        it and add the question's log row, ``remember``); the kept id or None."""
        said = kept_words(said)
        about = (_key(_NOTE.sub("", _INSTRUCTION.sub("", said)), 3) if kind == "instruction"
                 else _key(said, 6))
        subject = f"{kind} | {about}" if about else None
        kept = self.remember(reader, kind=kind, source="ask", text=said, subject=subject,
                             conversation=conversation,
                             source_ref=(f"{kind}:{log_ids[0]}" if log_ids else None),
                             log_ids=log_ids, confidence=0.8)
        if kept is not None and kind == "instruction":
            self._tell_stated(reader, kept, said)
        return kept

    def state(self, reader: Any, said: str, conversation: Optional[str] = None
              ) -> Optional[Stated]:
        """An instruction or commitment the person states in a question, kept NOW, before
        the Ask answers (so the answer can say truthfully whether it was saved, and a new
        conversation applies it); None when the words state none. The answer's own record
        (``from_answer``) later finds the same item and adds the question's log row to it.
        Never raises: why it was not kept is in the result (``Stated``)."""
        kind = asked_to_keep(said)
        if kind is None:
            return None
        if _not_theirs(reader):
            return Stated(kind, why="not_theirs")
        if finance_text(kept_words(said)):
            return Stated(kind, why="finance")
        try:
            if self._guard() is None:
                return Stated(kind, why="unavailable")
            kept = self._keep_stated(reader, kind, str(said).strip(), conversation, [])
        except Exception as error:  # noqa: BLE001 - told as not saved, never fails the Ask
            log.warning("stated %s not kept: %s", kind, type(error).__name__)
            return Stated(kind, why="error")
        return Stated(kind, item=kept, why=None if kept is not None else "not_kept")

    def from_clarify(self, reader: Any, question: str, asked: str, choice: str,
                     answer_id: str, conversation: Optional[str] = None) -> list[int]:
        """The person's answer to a question asked back: logged, and a preference of what
        they mean by it (a later choice for the same question supersedes it)."""
        if not choice or finance_text(question) or finance_text(choice):
            return []
        got = self.log_event(reader, kind="clarify", conversation=conversation,
                             text=f"For \"{question}\" ({asked}): {choice}",
                             source_ref=f"c:{answer_id}")
        if got is None:
            return []
        about = _key(asked or question, 6)
        pref = self.remember(
            reader, kind="preference", source="clarify", subject=f"clarify | {about}",
            text=f"When asking \"{question}\" ({asked}), they mean: {choice}",
            conversation=conversation, source_ref=f"c:{answer_id}", log_ids=[got],
            confidence=0.8) if about else None
        return [got] + ([pref] if pref is not None else [])

    def from_autopilot(self, reader: Any, item: Mapping[str, Any]) -> list[int]:
        """An autopilot decision (accept, edit, reject) and the edit's text."""
        decision = item.get("decision") or {}
        verb = {"accept": "accepted", "edit": "edited", "reject": "rejected"}.get(
            decision.get("decision"))
        if verb is None or finance_text(item.get("title")):
            return []
        happened = item.get("happened") or {}
        records = [happened["object_id"]] if happened.get("object_id") else []
        note = finance_free(decision.get("note"))
        text = (f"Autopilot item \"{item.get('title')}\": {verb}"
                + (f" ({str(decision['outcome']).replace('_', ' ')})"
                   if decision.get("outcome") else "") + (f". Note: {note}" if note else ""))
        out = [self.log_event(reader, kind="decision", text=text, records=records,
                              conversation=f"autopilot:{item.get('item_id')}",
                              source_ref=f"ap:{item.get('item_id')}:{verb}")]
        edited = finance_free(decision.get("text"))
        if verb in ("edited", "accepted") and edited:
            out.append(self.log_event(reader, kind="edit", text=edited[:ANSWER_CHARS],
                                      records=records,
                                      conversation=f"autopilot:{item.get('item_id')}",
                                      source_ref=f"ap:{item.get('item_id')}:{verb}:text"))
        return [i for i in out if i is not None]

    def from_prepared(self, reader: Any, item: Mapping[str, Any]) -> list[int]:
        """An autopilot item prepared for the person, when they first see it: its title
        and the record it is about, so a later turn can find what the autopilot did for
        them (the decision on it follows through ``from_autopilot``)."""
        title = str(item.get("title") or "").strip()
        if not title or finance_text(title) or not item.get("item_id"):
            return []
        happened = item.get("happened") or {}
        records = [happened["object_id"]] if happened.get("object_id") else []
        got = self.log_event(reader, kind="draft", text=f"Autopilot prepared \"{title}\"",
                             records=records, conversation=f"autopilot:{item['item_id']}",
                             source_ref=f"ap:{item['item_id']}:prepared")
        return [got] if got is not None else []

    def from_feedback(self, reader: Any, rating: Optional[int], note: Optional[str],
                      question: Optional[str], feedback_id: Optional[str],
                      conversation: Optional[str] = None) -> list[int]:
        if not question or finance_text(question):
            return []
        note = finance_free(note)
        got = self.log_event(
            reader, kind="feedback", conversation=conversation,
            text=f"Rated the answer to \"{question}\" "
                 + ("helpful" if (rating or 0) > 0 else "not helpful")
                 + (f": {note}" if note else ""),
            source_ref=f"f:{feedback_id}" if feedback_id else None)
        return [got] if got is not None else []

    def from_note(self, reader: Any, note: Optional[str], records: Sequence[str],
                  feedback_id: Optional[str]) -> list[int]:
        note = finance_free(note)
        got = self.log_event(reader, kind="note", text=note, records=records,
                             source_ref=f"n:{feedback_id}" if feedback_id else None) \
            if note else None
        return [got] if got is not None else []

    def from_action(self, reader: Any, kind: str, status: str, title: Optional[str],
                    to: Sequence[str], records: Sequence[str], ref: str) -> list[int]:
        """A message sent (or prepared) from a draft: whom it went to, about what."""
        title = finance_free(title)
        verb = "prepared (not sent)" if status == "dry_run" else {
            "send_email": "sent", "reply_in_thread": "replied", "forward": "forwarded",
            "teams_message": "messaged"}.get(kind)
        if not title or verb is None:
            return []
        got = self.log_event(reader, kind="action", records=records, people=to,
                             text=f"{verb.capitalize()} \"{title}\""
                                  + (f" to {', '.join(list(to)[:16])}" if to else ""),  # guard-ok: memory is a distilled recall layer, not the system of record
                             source_ref=f"act:{ref}")
        return [got] if got is not None else []


OPEN_MARK = "[not settled] "
_SAY_KIND = {"fact": "fact", "preference": "preference", "instruction": "standing instruction",
             "commitment": "open commitment", "summary": "earlier conversation",
             "question": "they asked", "answer": "answer", "clarify": "they chose",
             "decision": "they decided", "action": "they did", "edit": "their edit",
             "draft": "draft", "feedback": "their rating", "note": "their note",
             "tool_call": "tool used"}


def say(item: Mapping[str, Any]) -> str:
    """One remembered item as a line of the agent's context (its id, date and kind)."""
    at = item["at"] if isinstance(item["at"], str) else _iso(item["at"])
    text = " / ".join(part.strip() for part in str(item["text"]).splitlines() if part.strip())
    ref = f"#{item['id']}" if item.get("where", "log") == "log" and "log_ids" not in item \
        else f"item {item['id']}"
    tail = f" (records: {', '.join(list(item['records'])[:12])})" if item.get("records") else ""  # guard-ok: one context line's budget; the item itself is retrievable whole
    return f"[{ref}, {at[:10]}, {_SAY_KIND.get(item['kind'], item['kind'])}] {text[:2400]}{tail}"  # guard-ok: one context line's budget and ISO date prefix; the item itself is retrievable whole


# ---- the command line -----------------------------------------------------------------------

DISTILL_WORKERS = 2
DISTILL_SECONDS = 90.0
# the model's context bound of one distill read (characters of its JSON input): the turn
# and the summary go whole; the person's remembered items newest first as room allows, the
# rest counted in the prompt (``remembered_not_shown``)
DISTILL_CHARS = max(20_000, int(os.environ.get("PLX_MEMORY_DISTILL_CHARS") or 60_000))
# distill reads waiting at once (each a model call); past it a turn is not distilled, logged
DISTILL_QUEUE = 200
DISTILL_SYSTEM = (
    "You keep an assistant's memory of one person at a manufacturing company, the way a "
    "good human assistant would. You get the conversation's summary so far, the latest "
    "turn (what the person asked and what the assistant answered) and what is already "
    "remembered about them (with ids; 'theirs' marks items they wrote themselves).\n"
    "Return ONLY a JSON object: {\"summary\": string, \"remember\": [{\"kind\": "
    "\"fact\"|\"preference\"|\"instruction\"|\"commitment\", \"about\": string, "
    "\"text\": string, \"replaces\": id or null}]}.\n"
    "remembered_not_shown counts older remembered items left out of this read for size.\n"
    "summary: the whole conversation so far in a few sentences (what they wanted, what was "
    "found or decided, what is still open), dated by what they said, never a figure that "
    "is money.\n"
    "remember: only what THE PERSON said that will matter in later, unrelated chats: who "
    "they are and what they work on, how they want answers or drafts, standing "
    "instructions, things they said they will do. Write each in the third person, short, "
    "in their meaning. NEVER keep a value the assistant read from the data (a count, a "
    "status, a date of an order, an amount): those change and are read again. Never keep "
    "pay, prices, costs or any money. Nothing already remembered, unless it changed: then "
    "give the id it replaces. Most turns give nothing to remember: an empty list.")


def default_distiller() -> Optional[Callable[[str], Optional[str]]]:
    """The memory's model (``Memory.distill``): one Haiku turn, no tools, on the operator's
    login (``operating.humanize.rewriter``, masked, ledgered as ``memory_distill``)."""
    from operating import humanize
    return humanize.rewriter(model=os.environ.get("PLX_MEMORY_DISTILL_MODEL") or humanize.MODEL,
                             seconds=DISTILL_SECONDS, feature="memory_distill",
                             system_prompt=DISTILL_SYSTEM, caller="operator_api.memory")


def _distilled(reply: Optional[str]) -> Optional[dict[str, Any]]:
    """The model's reply as ``{"summary": str, "remember": [...]}``, every entry of a kind
    a person may keep with text; None when it is not that object (nothing is guessed)."""
    if not isinstance(reply, str):
        return None
    text = reply.strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        got = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(got, dict) or not isinstance(got.get("remember", []), list):
        return None
    entries = [e for e in got.get("remember") or () if isinstance(e, dict)
               and e.get("kind") in WRITE_KINDS and isinstance(e.get("text"), str)
               and e["text"].strip() and len(e["text"]) <= MAX_WRITE]
    for entry in entries:
        entry["text"] = entry["text"].strip()
    summary = got.get("summary")
    return {"summary": summary.strip() if isinstance(summary, str) else "",
            "remember": entries}


def backfill(store: Memory, work: Any, *, batch: int = 500) -> dict[str, int]:
    """Remember every Ask answer the work log kept (weeks of history from the first day),
    each through the same rules as a live answer; idempotent (``source_ref``)."""
    counts, last = {"answers": 0, "kept": 0}, 0
    clock = store.clock
    try:
        while True:
            with work._lock:
                rows = work._conn.execute(
                    "SELECT seq, reader, at, detail FROM event WHERE kind = 'ask' AND verb = "
                    "'asked' AND seq > ? ORDER BY seq LIMIT ?", (last, batch)).fetchall()
            if not rows:
                return counts
            for row in rows:
                last = row["seq"]
                try:
                    detail = json.loads(row["detail"] or "null")
                except ValueError:
                    continue
                if not isinstance(detail, dict) or detail.get("_kept") in ("partial", "none"):
                    continue
                counts["answers"] += 1
                at = datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00"))
                store.clock = lambda at=at: at
                counts["kept"] += len(store.from_answer(KeyReader(row["reader"]), detail))
    finally:
        store.clock = clock


def forget_answer_facts(store: Memory) -> int:
    """The facts the Ask kept from its answers' fields before it stopped (``ANSWER_FACT``),
    marked deleted for everyone (never read since); what a person wrote stays. The count."""
    with store.connect() as conn:
        n = conn.execute("UPDATE memory.item SET deleted_at = now() WHERE kind = 'fact' AND "
                         "source = 'ask' AND deleted_at IS NULL").rowcount
        conn.commit()
    with store._lock:
        store._cores.clear()
    return int(n or 0)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m operator_api.memory")
    sub = parser.add_subparsers(dest="command", required=True)
    fill = sub.add_parser("backfill", help="remember the work log's Ask answers")
    fill.add_argument("--state-dir", required=True)
    purge = sub.add_parser("purge", help="delete what the people exclusion now covers")
    tidy = sub.add_parser("forget-answer-facts",
                          help="mark deleted the facts once kept from Ask answers' fields")
    for command in (fill, purge, tidy):
        command.add_argument("--dsn", default=None)
    args = parser.parse_args(argv)
    from operating.pg import config
    if args.command == "forget-answer-facts":
        print(json.dumps({"forgotten": forget_answer_facts(
            Memory.for_dsn(args.dsn or config.dsn(), sync=True))}))
        return 0
    store = Memory.for_dsn(args.dsn or config.dsn(), sync=True)
    if args.command == "backfill":
        from pathlib import Path
        out: Any = backfill(store, wl.WorkLog(Path(args.state_dir) / "work-log"))
    else:
        out = store.purge_excluded()
        if out is not None:
            # each person's saved templates (``operator_api.templates``) under the same list
            from .templates import TemplateStore
            out["templates"] = TemplateStore(store.pool.connection, store).purge_excluded()
    print(json.dumps(out))   # counts only
    return 0 if out is not None else 1


if __name__ == "__main__":
    sys.exit(main())
