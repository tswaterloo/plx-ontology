"""The Ask asks the person back, as Claude Code does: ``plx.ask_person`` is a tool the model
may call mid-answer with a question, 2-4 options (a short label, an optional one-line
description each) and room for the person's own answer. The model decides when; nothing
here decides it for it (no rule, threshold or forced clarifying step, owner 12-08).

How the run pauses and goes on: the call is answered in the gate's own thread
(``agent_session.LocalTool``), so it simply waits there while the Claude Code process, its
host and everything it read stay as they are. The question goes to the app on the run's
stream (``ask_person`` event, kept in the run's snapshot, so a page reload shows it again:
``ask_runs.AskRun``); the person's pick or own words come back through
``POST /api/ask/runs/{conversation_id}/answer`` (``PersonLine.answer``) and are the tool's
result. The same session then writes on, in the same turn and thread.

Where nobody is there to answer (a tile, a scheduled or scripted run, an Autopilot or
assistant session), nothing waits: those sessions never get the tool (it is bound only to
the person's own Ask sessions, ``simple_ask.ask`` and ``simple_ask.ready``), and an Ask
session whose current turn has no person attached (a machine ask on a warm session that has
the tool) is answered at once that no one is there (``NO_PERSON``), so the model goes on
with the reading it took and says it.

A question waits until it is answered, Stop (``stopped``), the session's own end (its
runaway ceiling, ``operating.runaway``; a restart), or ``PLX_ASK_PERSON_IDLE_S`` (default
30 minutes) without an answer: then the session is ended (``Halt``), freeing its Claude
process, and the run still writes its answer. A question still
unanswered when the session ended is never lost: the answer says so and carries it as the
question asked back (``clarify``), which the person can still answer, continuing the
conversation (``simple_ask.run``)."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
import secrets
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

from operating.agent_session import LocalTool
from .ask_blocks import MAX_OPTION, MAX_QUESTION

NAME = "plx.ask_person"

# How long a question waits with no answer before the run stops waiting (owner/lead 12-08):
# the Claude process is freed and the answer ends with the question asked back (an
# answerable clarify), so the person can still answer later. PLX_ASK_PERSON_IDLE_S
# (seconds); an unreadable or non-positive value is the default, said in the log.
IDLE_ENV = "PLX_ASK_PERSON_IDLE_S"
IDLE_DEFAULT_SECONDS = 1800.0


def idle_seconds(environ: Mapping[str, str] = os.environ) -> float:
    """How long a question waits for its answer (``IDLE_ENV``, else the default)."""
    raw = str(environ.get(IDLE_ENV, "") or "").strip()
    if not raw:
        return IDLE_DEFAULT_SECONDS
    try:
        got = float(raw)
    except ValueError:
        got = -1.0
    if not (got > 0 and got != float("inf")):
        logging.getLogger("operator_api.ask").warning(
            '{"ask_person_idle_env_unreadable": true, "default_s": %d}' % IDLE_DEFAULT_SECONDS)
        return IDLE_DEFAULT_SECONDS
    return got


# the person's own answer: as long as a clarify reply may be (``models.ClarifyReply.text``)
MAX_ANSWER = MAX_DESCRIPTION = 20000  # abuse guard: over it the text is refused, never cut
LEAST_OPTIONS, MOST_OPTIONS = 2, 4

# The capability, said once in the Ask's prompt (owner's words, 12-08): not a rule.
PROMPT_LINE = ("- You can ask the person a question with options when you need their "
               "choice to answer well (plx.ask_person); their answer comes back as its "
               "result and you go on from it. When a reasonable choice is yours to make "
               "(a scope, a period, what to include), make it, say which, and do the work; "
               "never end an answer on an offer to do work you could do now.")

SPEC = {
    "name": NAME,
    "description": (
        "Ask the person a question and wait for their answer: the question, 2-4 options "
        "(a short label each, with an optional one-line description), and whether they may "
        "answer in their own words instead (allow_other, default true). The result is "
        "their answer: answered true with the option's label or their own words, or "
        "answered false with why (no one is present to answer, or they stopped the "
        "question)."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["question", "options"],
        "properties": {
            "question": {"type": "string", "maxLength": MAX_QUESTION},
            "options": {
                "type": "array", "minItems": LEAST_OPTIONS, "maxItems": MOST_OPTIONS,
                "items": {"anyOf": [
                    {"type": "string", "maxLength": MAX_OPTION},
                    {"type": "object", "additionalProperties": False, "required": ["label"],
                     "properties": {
                         "label": {"type": "string", "maxLength": MAX_OPTION},
                         "description": {"type": "string", "maxLength": MAX_DESCRIPTION}}}]}},
            "allow_other": {"type": "boolean"}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}

# the tool's answer where no person is attached to the turn: at once, never a wait
NO_PERSON = {"answered": False, "why": "no_person",
             "detail": "No person is present in this run to answer; the answer goes on "
                       "without their choice (say the reading you took)."}


def _text(value: Any, most: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value if 0 < len(value) <= most else None


def parse(arguments: Any) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """(the question as asked, None) or (None, what is wrong with it, said to the model so
    it can ask again). Fail closed: an unknown key, a wrong type, a blank or too-long
    text, fewer than 2 or more than 4 options, or two options with the same label."""
    if not isinstance(arguments, Mapping):
        return None, "arguments must be an object"
    unknown = set(arguments) - {"question", "options", "allow_other"}
    if unknown:
        return None, "unknown keys: " + ", ".join(sorted(map(str, unknown)))
    question = _text(arguments.get("question"), MAX_QUESTION)
    if question is None:
        return None, f"question must be text of 1-{MAX_QUESTION} characters"
    raw = arguments.get("options")
    if not isinstance(raw, list) or not LEAST_OPTIONS <= len(raw) <= MOST_OPTIONS:
        return None, f"options must be a list of {LEAST_OPTIONS}-{MOST_OPTIONS}"
    options: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            if set(item) - {"label", "description"}:
                return None, "an option has only label and description"
            label = _text(item.get("label"), MAX_OPTION)
            described = item.get("description")
            description = None if described in (None, "") else _text(described,
                                                                      MAX_DESCRIPTION)
            if described not in (None, "") and description is None:
                return None, f"an option's description is text of at most {MAX_DESCRIPTION} characters"
        else:
            label, description = _text(item, MAX_OPTION), None
        if label is None:
            return None, f"each option's label is text of 1-{MAX_OPTION} characters"
        options.append({"label": label, "description": description})
    if len({o["label"] for o in options}) != len(options):
        return None, "two options have the same label"
    allow_other = arguments.get("allow_other", True)
    if not isinstance(allow_other, bool):
        return None, "allow_other must be true or false"
    return {"question": question, "options": options, "allow_other": allow_other}, None


class PersonLine:
    """One Ask run's line to its person: the questions the session asked them, in order,
    each pending until they answer, Stop, or the line is closed. ``publish(payload)`` sends
    a question (and, once answered, its answer) on the run's stream; ``cancel``: the run's
    Stop. Thread-safe: the session asks from the gate's threads, the person answers from a
    request's."""

    # how often a wait looks at Stop (an Event cannot wake the condition itself)
    POLL_SECONDS = 1.0

    def __init__(self, publish: Callable[[dict[str, Any]], None],
                 cancel: Optional[threading.Event] = None,
                 idle: Optional[float] = None) -> None:
        self._publish = publish
        self._cancel = cancel
        self.idle = idle_seconds() if idle is None else float(idle)
        # a question waited ``idle`` seconds unanswered: the session is ended (``halt``)
        self.idled = False
        self._cond = threading.Condition()
        self._asks: list[dict[str, Any]] = []
        self._closed: Optional[str] = None
        self.waited = 0.0   # seconds the session spent waiting for the person, all questions

    @staticmethod
    def shown(entry: Mapping[str, Any]) -> dict[str, Any]:
        """A question as the app shows it (``models.AskPersonEvent``)."""
        return {"question_id": entry["question_id"], "question": entry["question"],
                "options": [dict(o) for o in entry["options"]],
                "allow_other": entry["allow_other"], "answer": entry.get("answer"),
                "option": entry.get("option"), "state": entry["state"]}

    def ask(self, asked: Mapping[str, Any]) -> dict[str, Any]:
        """Show ``asked`` (``parse``'s) to the person and wait for the answer: the tool's
        result."""
        entry = {"question_id": secrets.token_hex(8), "question": asked["question"],
                 "options": [dict(o) for o in asked["options"]],
                 "allow_other": bool(asked["allow_other"]), "answer": None, "option": None,
                 "state": "pending"}
        with self._cond:
            if self._closed is not None:
                return {"answered": False, "why": self._closed}
            self._asks.append(entry)
        self._publish(self.shown(entry))
        began = time.monotonic()
        with self._cond:
            while entry["state"] == "pending":
                if self._cancel is not None and self._cancel.is_set():
                    entry["state"] = "stopped"
                    break
                if self._closed is not None:
                    entry["state"] = self._closed
                    break
                left = began + self.idle - time.monotonic()
                if left <= 0:
                    # nobody answered: the run stops waiting and ends, the question kept
                    # as one they can still answer (``simple_ask.run``)
                    entry["state"] = "ended"
                    self.idled = True
                    break
                self._cond.wait(min(self.POLL_SECONDS, left))
            self.waited += time.monotonic() - began
            state, answer, option = entry["state"], entry["answer"], entry["option"]
        if state != "answered":
            self._publish(self.shown(entry))
            return {"answered": False, "why": "idle" if self.idled else state}
        self._publish(self.shown(entry))
        out: dict[str, Any] = {"answered": True, "answer": answer}
        if option is not None:
            out["option"] = option   # the label the person picked (else: their own words)
        return out

    def answer(self, question_id: str, *, option: Optional[int] = None,
               text: Optional[str] = None) -> str:
        """The person's answer to one pending question: an option's index or their own
        words. ``answered``; ``unknown`` (no such question in this run); ``not_pending``
        (answered, stopped or ended already); ``bad_option`` (no such option); ``no_other``
        (this question takes only its options); ``empty`` (no words)."""
        with self._cond:
            entry = next((e for e in self._asks if e["question_id"] == question_id), None)
            if entry is None:
                return "unknown"
            if entry["state"] != "pending":
                return "not_pending"
            if option is not None:
                if not 0 <= option < len(entry["options"]):
                    return "bad_option"
                entry["answer"] = entry["option"] = entry["options"][option]["label"]
            else:
                if not entry["allow_other"]:
                    return "no_other"
                words = _text(text, MAX_ANSWER)
                if words is None:
                    if isinstance(text, str) and text.strip():
                        logging.getLogger("operator_api.ask").warning(
                            "a person's answer over the %d-character guard, refused", MAX_ANSWER)
                    return "empty"
                entry["answer"] = words
            entry["state"] = "answered"
            self._cond.notify_all()
        return "answered"

    def pending(self) -> bool:
        """Whether a question waits on the person now (the run is waiting, not stalled)."""
        with self._cond:
            return any(e["state"] == "pending" for e in self._asks)

    def close(self, why: str = "ended") -> None:
        """The session ended: a question still waiting stops waiting (said ``why``)."""
        with self._cond:
            if self._closed is None:
                self._closed = why
            self._cond.notify_all()

    def asks(self) -> list[dict[str, Any]]:
        """Every question asked so far, as shown, in order."""
        with self._cond:
            return [self.shown(e) for e in self._asks]

    def pending(self) -> list[dict[str, Any]]:
        """The questions still waiting (or that the session's end cut off unanswered)."""
        with self._cond:
            return [self.shown(e) for e in self._asks
                    if e["state"] in ("pending", "ended")]


def for_run(session: Any, publish: Callable[[dict[str, Any]], None],
            cancel: Optional[threading.Event] = None) -> Optional[PersonLine]:
    """The line to the person waiting on the Ask run executing on this thread, made and
    kept on the run (``ask_runs.AskRun.person``, which ``POST .../answer`` reaches); None
    where nobody waits to answer: no run in the registry (a service session's inline ask),
    a script's run (``machine``) or a service session (``canary``)."""
    from . import ask_runs
    run = ask_runs.current_run()
    if run is None or run.machine or getattr(session, "canary", False):
        return None
    line = PersonLine(publish, cancel if cancel is not None else run.cancel)
    run.person = line
    return line


class Halt:
    """The session's stop: the run's Stop, or its person's question left unanswered past
    ``PersonLine.idle`` (the session then ends and frees its process; the run's own Stop
    stays unset, so the answer is still written and sent)."""

    def __init__(self, cancel: Optional[threading.Event], line: Optional[PersonLine]) -> None:
        self.cancel, self.line = cancel, line

    def is_set(self) -> bool:
        return bool(self.cancel is not None and self.cancel.is_set()) or bool(
            self.line is not None and self.line.idled)


class _Slot:
    """Where a session's ``plx.ask_person`` finds the person of the turn under way: a warm
    session keeps its tools from its start, so the line is attached to it per turn
    (``attached``), and none is attached between turns."""

    def __init__(self) -> None:
        self.line: Optional[PersonLine] = None

    def call(self, arguments: Any, seen: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
        line = self.line
        if line is None:
            return dict(NO_PERSON)
        if isinstance(arguments, Mapping):
            # a reference in the question or an option is printed from the session's own
            # results, as in a write's arguments (``ask_refs.rendering``): the person reads
            # values, never {{...}}; one that does not resolve is refused, never shown
            from . import ask_refs
            printer = ask_refs.rendering(LocalTool(spec=SPEC, call=lambda p: {"printed": p}))
            got = printer.call(dict(arguments), seen)
            if not (isinstance(got, Mapping) and "printed" in got):
                return {"answered": False, "why": "invalid_question",
                        "detail": str((got or {}).get("message") or "references did not print"),
                        "references": list((got or {}).get("references") or [])}
            arguments = got["printed"]
        asked, wrong = parse(arguments)
        if asked is None:
            return {"answered": False, "why": "invalid_question", "detail": wrong}
        return line.ask(asked)


def tool() -> LocalTool:
    """A ``plx.ask_person`` for one session: answers ``NO_PERSON`` until a turn attaches
    its person (``attached``)."""
    return LocalTool(spec=SPEC, call=_Slot().call, sees_results=True)


def _slot_of(holder: Any) -> Optional[_Slot]:
    """The ``_Slot`` of the ``plx.ask_person`` bound to a session, an agent or a tool list."""
    agent = getattr(holder, "agent", holder)
    tools = getattr(agent, "local_tools", None)
    found = tools.get(NAME) if isinstance(tools, Mapping) else None
    owner = getattr(getattr(found, "call", None), "__self__", None)
    return owner if isinstance(owner, _Slot) else None


@contextmanager
def attached(holder: Any, line: Optional[PersonLine]) -> Iterator[bool]:
    """The turn run inside it reaches ``line`` through the session's ``plx.ask_person``
    (True when the session has the tool); detached after, so a later turn on the same
    warm session never reaches this person."""
    slot = _slot_of(holder) if line is not None else None
    if slot is not None:
        slot.line = line
    try:
        yield slot is not None
    finally:
        if slot is not None and slot.line is line:
            slot.line = None
