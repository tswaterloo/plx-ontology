"""Decoupled in-flight Ask runs: survive client disconnect/reload and support live reattach
and explicit Stop.

Each user Ask runs on a background thread owned by ``AskRunRegistry`` rather than by the
HTTP response generator. Closing the browser tab, reloading the page, or losing a proxy
connection only unsubscribes that HTTP reader; the run keeps going to completion and writes
its finished answer to the work log. Only an explicit Stop request sets ``run.cancel``.

A reconnecting client calls ``GET /api/ask/runs/{conversation_id}/stream`` to receive a
compact snapshot of the progress and streamed text so far, followed by live SSE events until
``answer`` or ``error``. While waiting for new events, every subscriber receives an SSE
keep-alive comment every ``KEEP_ALIVE_SECONDS`` so proxies never drop long multi-source runs.

A run never ends in silence: every run that ends without an answer ends with one ``error``
event (``models.AskRunEnded``: its ``run_id`` and ``reason``), which a reattach
replays. A runner that returns without a terminal event ends ``no_answer``; a run with no
progress (no event, no question waiting on its person) for ``stall_seconds`` ends
``stalled`` and is stopped; and when the API is told to stop (SIGTERM: a deploy's warm
switch) the runs still under way just before the server cuts their streams end
``restart`` (``AskRunRegistry.closing``), so the app says the answer was cut off and looks
for it in the work log, never a stream that just closes.

The runs themselves live in this process's memory. ``RunMarks`` keeps a small file per run
under way beside the API's state, removed when the run ends (answered, failed or stopped); a
mark left by a process that is gone is a run a restart cut off, which the chats list and the
thread read say ("interrupted", with the question) instead of nothing (pilot 12-04: an ask
vanished in a restart, no message).

A deploy's warm switch never cuts a run (12-15: two answers cut at 3:35 PM ET, their stream
and thread 404 on the new API). The process told to stop keeps running its runs to their end
(``server.drain_seconds``) while the other API serves, and every run under way is readable
from any API over the same state: the owner appends each frame it sends to the run's journal
(``RunJournal``, beside its mark), and an API asked for a run another live process owns
follows that journal (``RemoteRun``: the same snapshot, steps, text and terminal event, the
timer from the run's own start). A Stop or an answer to the run's question asked there is
handed to the owner through a file beside the mark (``RunMarks.send_stop`` /
``send_answer``), which the owner's control watch reads every ``CONTROL_POLL_SECONDS``. The
finished answer is kept in the work log (one store for every API), where the next process
serves it.
"""

from __future__ import annotations

import contextvars
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Optional

LOG = logging.getLogger("operator_api.ask_runs")

KEEP_ALIVE = ": keep-alive\n\n"
KEEP_ALIVE_SECONDS = 15.0
FINISHED_TTL_SECONDS = 300.0
# how long a Stop that came before its ask is kept for the ask to arrive (plumbing: an ask
# reaches the API within seconds of its Stop or not at all)
EARLY_STOP_SECONDS = 600.0
MAX_FINISHED_RUNS = 200
# Every progress step of a run is kept for a reattach (no cut: a long run's first steps,
# the mail and Teams searches, are what the person reads first; 12-15 the list dropped
# them). A run says a few hundred short lines at most, beside ``_frames`` (every frame).
# The response header that tells a reader how long the run has been going (milliseconds
# by the server's own clock), so the app's timer counts from the run's start whatever
# reconnects, reloads or re-renders happen on its side (12-15: "the timer keeps resetting").
RUN_ELAPSED_HEADER = "X-PLX-Run-Elapsed-Ms"
# an interrupted run's mark is said for this long, then removed when next read (a declared
# retention: the person asks again or it stops showing after a week)
INTERRUPTED_KEEP_SECONDS = 7 * 24 * 3600.0
# A run with no progress this long is stalled (``PLX_ASK_STALL_SECONDS``). Plumbing that
# never cuts healthy work: past the longest a single healthy read may run with no event
# (``operating.runaway.RUNAWAY_SECONDS``, every read's ceiling) by five minutes, so only a
# run whose reads are all past their own ceiling, or that hangs outside them, is called it.
STALL_ENV = "PLX_ASK_STALL_SECONDS"
STALL_MARGIN_SECONDS = 300.0
WATCH_SECONDS = 15.0
# How often a run another process owns is read from its journal (a reader sees its steps this
# late at most), and how often an owner reads the Stops and answers handed to it by another
# process. Plumbing over local files: never a limit on what the run reads or says.
FOLLOW_POLL_SECONDS = 0.2
OWNER_CHECK_SECONDS = 1.0
CONTROL_POLL_SECONDS = 0.5
# how long an answer to the run's question, handed to the process that runs it, waits for
# that process to say what became of it (it reads its controls every CONTROL_POLL_SECONDS):
# past it the person is told the Workbench is busy (TimeoutError), never a made-up outcome
ANSWER_WAIT_SECONDS = 10.0
# a journal or control file no live run owns is removed once it is this old (``sweep``)
SWEEP_SETTLE_SECONDS = 60.0
ANSWER_OUTCOMES = frozenset({"answered", "not_pending", "unknown", "bad_option", "no_other",
                             "empty", "no_person"})


def stall_seconds(environ: Any = os.environ) -> float:
    """``STALL_ENV`` when a positive number of seconds, else the runaway ceiling plus
    ``STALL_MARGIN_SECONDS`` (an unreadable value is logged, never removes the watch)."""
    from operating.runaway import RUNAWAY_SECONDS
    default = RUNAWAY_SECONDS + STALL_MARGIN_SECONDS
    raw = str(environ.get(STALL_ENV, "") or "").strip()
    if not raw:
        return default
    try:
        got = float(raw)
    except ValueError:
        got = -1.0
    if got > 0 and got != float("inf"):
        return got
    LOG.warning(json.dumps({"ask_stall_setting_unreadable": raw[:40], "used": default}))
    return default


def _plain_frame(event: str, payload: Any) -> str:
    """An SSE frame of ``payload`` (a model or a mapping): the registry's default; the app
    passes its own (``app.sse``, which also masks)."""
    data = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else payload
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _ended_words(reason: str, run_id: str, detail: str = "") -> str:
    why = {"restart": "the Workbench restarted while answering",
           "stalled": "the answer made no progress" + (f" for {detail}" if detail else ""),
           "no_answer": "the answer ended without a result"}.get(reason, reason)
    return f"This answer stopped: {why}. Ask again (incident {run_id[:12]})."

CURRENT_CANCEL: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar(
    "plx_ask_cancel", default=None
)
CURRENT_RUN: contextvars.ContextVar[Optional["AskRun"]] = contextvars.ContextVar(
    "plx_ask_run", default=None
)


def current_cancel() -> Optional[threading.Event]:
    """The explicit Stop cancel event for the Ask run executing on this thread, if any."""
    return CURRENT_CANCEL.get()


def current_run() -> Optional["AskRun"]:
    """The Ask run executing on this thread (its person can be asked back: ``ask_person``),
    if any."""
    return CURRENT_RUN.get()


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class AskRun:
    """One in-flight (or recently finished) Ask run for a single reader and conversation."""

    def __init__(self, reader_key: str, conversation_id: str, question: str, *,
                 machine: bool = False,
                 frame: Callable[[str, Any], str] = _plain_frame) -> None:
        self.run_id = secrets.token_hex(12)
        self._frame = frame
        # when the run last showed progress (an event); the stall watch reads it
        self.last_progress = time.monotonic()
        # ended by the API stopping under it (``AskRunRegistry.interrupt_all``)
        self.restarted = False
        # how the run ended before its answer, when it did: ``stopped`` (the person),
        # ``restart``, ``stalled`` (``end``); the work log keeps the turn so (``ask_stopped``)
        self.ended_reason: Optional[str] = None
        # the app's own id of the ask this run answers (``AskRequest.client_run``)
        self.client_run: Optional[str] = None
        self.reader_key = reader_key
        self.conversation_id = conversation_id
        self.question = question
        self.machine = bool(machine)
        self.started_at = _iso_now()
        # when it was asked, to the microsecond: the order of a chat's turns (``work_log.resume``)
        self.started_ts = time.time()
        self._started_mono = time.monotonic()
        self.cancel = threading.Event()
        self.done = False
        self.finished_at: Optional[float] = None

        self._cond = threading.Condition()
        self._frames: list[str] = []
        # Compact state for late-joining reattachers and active_run summaries.
        self._understanding_frame: Optional[str] = None
        self._status_frames: list[str] = []
        self._sources_frame: Optional[str] = None
        self._verdict_frame: Optional[str] = None
        self._charts_frame: Optional[str] = None
        self._documents_frame: Optional[str] = None
        self._token_frame: Optional[str] = None
        self._terminal_frame: Optional[str] = None
        self._steps: list[str] = []
        self._latest_status: Optional[str] = None
        self._streamed_text: str = ""
        self._simple: bool = False
        # the questions the session asked the person (``ask_person``), each one's latest
        # frame by id, in the order asked: a reattach shows them (pending or answered)
        self._ask_frames: dict[str, str] = {}
        # the run's line to its person (``ask_person.PersonLine``): set by the Ask when a
        # person is there to answer (never on a machine run)
        self.person: Any = None
        # where every frame sent is appended for the other APIs (``RunJournal``; none: a
        # machine run, or no state directory)
        self.journal: Optional["RunJournal"] = None

    def elapsed_ms(self) -> int:
        """How long the run has been going (to its end once finished), by this process's
        monotonic clock: the one start every reader's timer counts from."""
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return max(0, int(round((end - self._started_mono) * 1000)))

    def emit(self, event: str, payload: Any) -> None:
        """Publish one event of the run, formatted by the registry's ``frame``; an
        ``error`` carries the run's id and why it ended (``models.AskRunEnded``). A
        ``status`` carries its step's number in the run (``ordinal``, from 1; the same
        words said again keep their number), so a reader that reattaches and is sent the
        steps again places each one once."""
        if event == "error":
            payload = self._ended(payload)
        if event != "status":
            self.publish(event, payload, self._frame(event, payload))
            return
        with self._cond:   # an RLock: numbered and recorded in one step
            msg = payload.get("message") if isinstance(payload, dict) else getattr(payload, "message", None)
            ordinal = len(self._steps)
            if isinstance(msg, str) and msg and (not self._steps or self._steps[-1] != msg):
                ordinal += 1
            if ordinal > 0:
                if isinstance(payload, dict):
                    payload = {**payload, "ordinal": ordinal}
                elif hasattr(payload, "model_copy") and "ordinal" in type(payload).model_fields:
                    payload = payload.model_copy(update={"ordinal": ordinal})
            self.publish(event, payload, self._frame(event, payload))

    def _ended(self, payload: Any) -> Any:
        from . import models as m
        code = str(getattr(payload, "code", None) or "internal")
        message = str(getattr(payload, "message", None) or "")
        reason = getattr(payload, "reason", None) or (
            "stopped" if code == "stopped" else "failed")
        return m.AskRunEnded(code=code, message=message, run_id=self.run_id, reason=reason)

    def end(self, code: str, reason: str, detail: str = "") -> bool:
        """End the run without an answer, said: one ``error`` event (``code``, ``reason``: one
        of ``models.AskRunEnded``'s, else ValueError; this run's id) to every reader, and
        the run stopped. False when it had ended
        already (its answer or error was sent)."""
        from . import models as m
        payload = m.AskRunEnded(code=code, message=_ended_words(reason, self.run_id, detail),
                                run_id=self.run_id, reason=reason)
        if not self.publish("error", payload, self._frame("error", payload)):
            return False
        with self._cond:
            self.ended_reason = self.ended_reason or reason
        self.cancel.set()
        return True

    def said_end(self) -> bool:
        """Whether its answer or the error it ended with was sent (an answer is kept in the
        work log before it is sent: nothing of it is lost past this)."""
        with self._cond:
            return self._terminal_frame is not None

    def waiting_on_person(self) -> bool:
        line = self.person
        pending = getattr(line, "pending", None)
        return bool(callable(pending) and pending())

    def publish(self, event: str, payload: Any, sse_chunk: str) -> bool:
        """Record one formatted SSE frame and wake all attached subscribers. After the
        run's terminal event (its answer, or the error it ended with) nothing more is sent:
        a run ends once (False: not sent)."""
        with self._cond:
            if self._terminal_frame is not None:
                return False
            self.last_progress = time.monotonic()
            self._frames.append(sse_chunk)
            if event == "understanding":
                self._understanding_frame = sse_chunk
            elif event == "status":
                msg = payload.get("message") if isinstance(payload, dict) else getattr(payload, "message", None)
                if isinstance(msg, str) and msg:
                    self._latest_status = msg
                    if not self._steps or self._steps[-1] != msg:
                        self._steps.append(msg)
                self._status_frames.append(sse_chunk)
            elif event == "sources":
                self._sources_frame = sse_chunk
            elif event == "verdict":
                self._verdict_frame = sse_chunk
            elif event == "charts":
                self._charts_frame = sse_chunk
                self._simple = True
            elif event == "documents":   # the files kept so far (each event: all of them)
                self._documents_frame = sse_chunk
            elif event == "token":
                text = str(getattr(payload, "text", "") or "")
                whole = bool(getattr(payload, "whole", False))
                if whole:
                    self._streamed_text = text
                    self._simple = True
                    self._token_frame = sse_chunk
                else:
                    self._streamed_text += text
                    # Keep latest combined text for snapshot replay.
                    self._token_frame = sse_chunk
            elif event == "ask_person":
                qid = str(getattr(payload, "question_id", "") or "")
                if qid:
                    self._ask_frames[qid] = sse_chunk
            elif event in ("answer", "error"):
                self._terminal_frame = sse_chunk
            if self.journal is not None:   # in the order sent, under the same lock
                self.journal.write(event, payload, sse_chunk)
            self._cond.notify_all()
        return True

    def finish(self) -> None:
        with self._cond:
            self.done = True
            self.finished_at = time.monotonic()
            self._cond.notify_all()

    def stop(self) -> bool:
        """Signal explicit cancellation (Stop button). Returns True if still running."""
        with self._cond:
            if self.done:
                return False
            self.ended_reason = self.ended_reason or "stopped"
            self.cancel.set()
            self._cond.notify_all()
            return True

    def answer_person(self, question_id: str, *, option: Optional[int] = None,
                      text: Optional[str] = None) -> str:
        """The person's answer to a question this run asked them (``PersonLine.answer``'s
        outcome); ``no_person`` when the run has no line to its person, ``not_pending``
        when the run has ended."""
        line = self.person
        if line is None:
            return "no_person"
        if self.done:
            return "not_pending"
        return line.answer(question_id, option=option, text=text)

    def active_summary(self) -> dict[str, Any]:
        """Plain summary of an in-progress run for ``WorkLogResume.active_run``."""
        with self._cond:
            return {
                "run_id": self.run_id,
                "conversation_id": self.conversation_id,
                "question": self.question,
                "started_at": self.started_at,
                "status": self._latest_status,
                "steps": list(self._steps),
                "streamed": self._streamed_text,
                "simple": self._simple,
            }

    def subscribe(self, *, snapshot: bool = False,
                  every: float = KEEP_ALIVE_SECONDS,
                  make_token_frame: Optional[Callable[[str, bool], str]] = None
                  ) -> Iterator[str]:
        """Yield SSE frames for this run, plus keep-alives during quiet stretches.

        Closing this iterator (client disconnect) only stops reading; it never cancels
        the underlying run.
        """
        cursor = 0
        if snapshot:
            initial: list[str] = []
            already_done = False
            with self._cond:
                if self._understanding_frame:
                    initial.append(self._understanding_frame)
                initial.extend(self._status_frames)
                if self._sources_frame:
                    initial.append(self._sources_frame)
                if self._verdict_frame:
                    initial.append(self._verdict_frame)
                if self._charts_frame:
                    initial.append(self._charts_frame)
                if self._documents_frame:
                    initial.append(self._documents_frame)
                initial.extend(self._ask_frames.values())
                if self._streamed_text and not self._terminal_frame:
                    if make_token_frame is not None:
                        initial.append(make_token_frame(self._streamed_text, True))
                    elif self._token_frame:
                        initial.append(self._token_frame)
                if self._terminal_frame:
                    initial.append(self._terminal_frame)
                cursor = len(self._frames)
                already_done = self.done or self._terminal_frame is not None
            for chunk in initial:
                yield chunk
            if already_done:
                return

        while True:
            batch: list[str] = []
            finished = False
            with self._cond:
                if cursor < len(self._frames):
                    batch = self._frames[cursor:]
                    cursor = len(self._frames)
                elif self.done or self._terminal_frame is not None:
                    finished = True
                else:
                    self._cond.wait(timeout=every)
                    if cursor < len(self._frames):
                        batch = self._frames[cursor:]
                        cursor = len(self._frames)
                    elif self.done or self._terminal_frame is not None:
                        finished = True
            if batch:
                for chunk in batch:
                    yield chunk
                continue
            if finished:
                return
            yield KEEP_ALIVE


class RemoteRun(AskRun):
    """A run another live API process owns, as this one serves it: its journal followed into
    the same compact state (``publish``), so a reattach, the thread read and the chats list
    say exactly what the owner would. Its Stop and the answer to its question are handed to
    the owner (``RunMarks.send_stop`` / ``send_answer``). It ends with the owner's terminal
    event; when the owner is gone before one, it ends ``restart`` as the owner's cut would."""

    def __init__(self, mark: dict[str, Any], marks: "RunMarks", *,
                 frame: Callable[[str, Any], str] = _plain_frame) -> None:
        super().__init__(str(mark["reader_key"]), str(mark["conversation_id"]),
                         str(mark.get("question") or ""), frame=frame)
        self.run_id = str(mark["run_id"])
        self.client_run = mark.get("client_run") or None   # the app's id of the ask it runs
        self.started_at = str(mark.get("started_at") or self.started_at)
        at = mark.get("at")
        if isinstance(at, (int, float)):   # the timer counts from the run's own start
            self._started_mono = time.monotonic() - max(0.0, marks.clock() - float(at))
        self.mark = mark
        self._marks = marks
        # the journal ended without the run's terminal event and its owner removed it (the
        # run ended; its answer is in the work log): the registry forgets this follower
        self.unseen_end = False
        self._buf = b""   # a journal line not complete yet

    def stop(self) -> bool:
        with self._cond:
            if self.done:
                return False
        return self._marks.send_stop(self)

    def answer_person(self, question_id: str, *, option: Optional[int] = None,
                      text: Optional[str] = None) -> str:
        if self.done:
            return "not_pending"
        return self._marks.send_answer(self, question_id, option=option, text=text)

    def waiting_on_person(self) -> bool:
        return False   # its owner's stall watch decides

    def apply(self, line: bytes) -> None:
        """One journal line, published here as the owner published it."""
        try:
            got = json.loads(line)
        except ValueError:
            LOG.warning(json.dumps({"ask_run_journal_line_unreadable": self.run_id}))
            return
        if not isinstance(got, dict) or not isinstance(got.get("e"), str) \
                or not isinstance(got.get("c"), str):
            LOG.warning(json.dumps({"ask_run_journal_line_unreadable": self.run_id}))
            return
        fields = got.get("p") if isinstance(got.get("p"), dict) else {}
        self.publish(got["e"], SimpleNamespace(**{k: fields.get(k) for k in
                                                  _JOURNAL_FIELDS.get(got["e"], ())}), got["c"])

    def catch_up(self, journal: Any) -> None:
        """Every complete line the journal holds now, applied (the first read of a run
        followed here says what it said so far, not an empty run)."""
        while True:
            data = journal.read()
            if not data:
                return
            self._buf += data
            *lines, self._buf = self._buf.split(b"\n")
            for line in lines:
                if line.strip():
                    self.apply(line)

    def follow(self, journal: Any, *, poll: float = FOLLOW_POLL_SECONDS,
               check_every: float = OWNER_CHECK_SECONDS) -> None:
        """Read the journal to the run's terminal event (on this thread): when the owner
        removed it first, the rest is read and the run is over (``unseen_end`` without its
        terminal event); when the owner is gone first, the run ends ``restart``."""
        checked = time.monotonic()

        def read_all() -> None:
            self.catch_up(journal)

        try:
            while self._terminal_frame is None:
                read_all()
                if self._terminal_frame is not None:
                    break
                if time.monotonic() - checked >= check_every:
                    checked = time.monotonic()
                    path = self._marks._journal_path(self.reader_key, self.conversation_id,
                                                     self.run_id)
                    if not path.exists():
                        read_all()
                        if self._terminal_frame is None:
                            self.unseen_end = True
                            LOG.warning(json.dumps({"ask_remote_run_ended_unseen": self.run_id}))
                        break
                    if not owner_alive(self._marks.owner_of(self.mark)):
                        read_all()
                        if self._terminal_frame is None:
                            self.restarted = True
                            self.end("stream_interrupted", "restart")
                            LOG.warning(json.dumps({"ask_remote_run_owner_gone": self.run_id}))
                        break
                time.sleep(poll)
        except Exception:  # noqa: BLE001 - said in the log; the run ends for its readers
            LOG.exception("ask remote run follow failed")
            self.unseen_end = True
        finally:
            try:
                journal.close()
            except OSError:
                pass
            self.finish()


def _field(payload: Any, name: str) -> Any:
    return payload.get(name) if isinstance(payload, dict) else getattr(payload, name, None)


# what ``AskRun.publish`` reads of an event's payload (beside its frame), per event
_JOURNAL_FIELDS = {"status": ("message",), "token": ("text", "whole"),
                   "ask_person": ("question_id",)}


class RunJournal:
    """``<cid>.<run_id>.frames`` beside the run's mark (0600): one JSON line per frame the run
    sent, in order (``e`` the event, ``c`` the frame as its reader got it, ``p`` what
    ``publish`` reads of the payload), so another API serves the run exactly as this one
    does. Written by the owner only; removed when the run ends (``RunMarks.ended``). A write
    that fails is logged once and the journal stops (that run is then followed from the mark
    alone: its end is read from the work log)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: Optional[int] = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                                          | os.O_APPEND, 0o600)

    def write(self, event: str, payload: Any, chunk: str) -> None:
        fd = self._fd
        if fd is None:
            return
        fields = {k: _field(payload, k) for k in _JOURNAL_FIELDS.get(event, ())}
        line = json.dumps({"e": event, "c": chunk, "p": fields}, separators=(",", ":"),
                          default=str) + "\n"
        try:
            os.write(fd, line.encode("utf-8"))
        except OSError as error:
            LOG.warning(json.dumps({"ask_run_journal_not_written": type(error).__name__,
                                    "journal": self.path.name}))
            self.close()

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _host_boot() -> str:
    """This machine's boot id (Linux); "" where there is none."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _started_ticks(pid: int) -> Optional[str]:
    """When process ``pid`` started, in clock ticks since boot (field 22 of /proc/<pid>/stat);
    None when no such process (or no /proc)."""
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="ascii", errors="replace")
    except (OSError, ValueError):
        return None
    fields = raw.rsplit(")", 1)[-1].split()   # after "(comm)", which may hold spaces
    return fields[19] if len(fields) > 19 else None


def this_process() -> dict[str, Any]:
    """Who owns a mark written now: host boot, pid and the pid's start time (a reused pid is
    another process)."""
    pid = os.getpid()
    return {"host_boot": _host_boot(), "pid": pid, "pid_started": _started_ticks(pid)}


def owner_alive(owner: Any) -> bool:
    """Whether the process that wrote a mark still runs: same host boot, the pid exists and
    started when the mark says. A mark without an owner (an older mark) counts as gone."""
    if not isinstance(owner, dict) or not isinstance(owner.get("pid"), int):
        return False
    if owner.get("host_boot") != _host_boot():
        return False
    started = _started_ticks(owner["pid"])
    if started is None:
        return False
    return started == owner.get("pid_started")


class RunMarks:
    """``<state>/ask-runs/<reader digest>/<conversation id>.json``: one file per run under way
    (0600 in 0700 folders), written when it starts and removed when it ends. Each process has
    its own ``boot``; a mark of another boot that is still there is a run a restart cut off.
    A newer run in the same conversation replaces the mark; an ended run removes only its own
    (``run_id``). A mark is interrupted only when the process that wrote it is gone
    (``owner_alive``): during a warm switch the old process still finishes its runs, and
    workers sharing the state dir each run their own. Never raises into an Ask: a mark that
    cannot be written is logged."""

    def __init__(self, directory: Path, *, boot: Optional[str] = None,
                 clock: Callable[[], float] = time.time,
                 owner: Optional[dict[str, Any]] = None) -> None:
        self.directory = Path(directory)
        self.boot = boot or secrets.token_hex(8)
        self.clock = clock
        self.owner = owner if owner is not None else this_process()

    def _dir(self, reader_key: str) -> Path:
        digest = hashlib.sha256(str(reader_key).encode()).hexdigest()[:24]
        return self.directory / digest

    @staticmethod
    def _name(conversation_id: str) -> Optional[str]:
        cid = str(conversation_id or "")
        if not cid or len(cid) > 80 or not all(c.isalnum() or c in "_-" for c in cid):
            return None
        return f"{cid}.json"

    def started(self, run: "AskRun") -> None:
        name = self._name(run.conversation_id)
        if name is None:
            return
        from operating.file_modes import keep_private
        try:
            folder = self._dir(run.reader_key)
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            keep_private(self.directory, 0o700)
            keep_private(folder, 0o700)
            # the journal before the mark: a mark another API reads always has its journal
            try:
                run.journal = RunJournal(self._journal_path(run.reader_key, run.conversation_id,
                                                            run.run_id))
            except OSError as error:
                LOG.warning(json.dumps({"ask_run_journal_not_written": type(error).__name__,
                                        "run_id": run.run_id}))
            body = json.dumps({"run_id": run.run_id, "boot": self.boot, "owner": self.owner,
                               "reader_key": run.reader_key,
                               "conversation_id": run.conversation_id,
                               "question": run.question, "started_at": run.started_at,
                               "client_run": run.client_run, "at": self.clock()})
            tmp = folder / f".{name}.{run.run_id}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
            os.replace(tmp, folder / name)
        except OSError as error:
            LOG.warning(json.dumps({"ask_run_mark_not_written": type(error).__name__}))

    def _journal_path(self, reader_key: str, conversation_id: str, run_id: str) -> Path:
        return self._dir(reader_key) / f"{conversation_id}.{run_id}.frames"

    def _run_files(self, reader_key: str, conversation_id: str, run_id: str) -> list[Path]:
        """The journal and the control files of one run (``<cid>.<run_id>.*``)."""
        prefix = f"{conversation_id}.{run_id}."
        try:
            return [p for p in self._dir(reader_key).iterdir() if p.name.startswith(prefix)]
        except OSError:
            return []

    def ended(self, run: "AskRun") -> None:
        """The run ended (however): its journal and the Stops and answers not taken go (an
        API following it holds the journal open and reads it to the end); what it said of an
        answer it took stays for the API that waits for it (which removes it; ``sweep`` the
        rest); its mark is ``finished``'s."""
        journal = run.journal
        if journal is not None:
            journal.close()
        if self._name(run.conversation_id) is None:
            return
        said = f"{run.conversation_id}.{run.run_id}.said-"
        for path in self._run_files(run.reader_key, run.conversation_id, run.run_id):
            if path.name.startswith(said):
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as error:
                LOG.warning(json.dumps({"ask_run_file_not_removed": type(error).__name__,
                                        "run_id": run.run_id}))

    def live_elsewhere(self, reader_key: str, conversation_id: str) -> Optional[dict[str, Any]]:
        """The mark of ``reader_key``'s run in this conversation that another live process
        (another boot) runs now; None when there is none (or it is this process's)."""
        name = self._name(conversation_id)
        if name is None:
            return None
        return self._elsewhere(self._dir(reader_key) / name, reader_key)

    def live_elsewhere_for(self, reader_key: str) -> list[dict[str, Any]]:
        """Every run of ``reader_key`` another live process runs now."""
        try:
            names = sorted(p for p in self._dir(reader_key).iterdir()
                           if p.suffix == ".json" and not p.name.startswith("."))
        except OSError:
            return []
        out = [self._elsewhere(p, reader_key) for p in names]
        return [o for o in out if o is not None]

    def _elsewhere(self, path: Path, reader_key: str) -> Optional[dict[str, Any]]:
        got = self._read(path)
        if got is None or got.get("boot") == self.boot or got.get("reader_key") != reader_key:
            return None
        if not isinstance(got.get("run_id"), str) or not got["run_id"]:
            return None
        if self._name(str(got.get("conversation_id") or "")) != path.name:
            return None
        if not owner_alive(got.get("owner")):
            return None
        return got

    def open_journal(self, mark: dict[str, Any]) -> Optional[Any]:
        """The journal of ``mark``'s run, open for reading from its start; None when it is
        gone (the run ended meanwhile) or was never written."""
        run_id = str(mark.get("run_id") or "")
        if not run_id.isalnum():
            return None
        try:
            return open(self._journal_path(mark["reader_key"], mark["conversation_id"], run_id),
                        "rb")
        except OSError:
            return None

    def owner_of(self, mark: dict[str, Any]) -> Any:
        """The owner the run's mark names now (a newer run of the conversation: the one it
        was read with)."""
        name = self._name(str(mark.get("conversation_id") or ""))
        if name is None:
            return mark.get("owner")
        got = self._read(self._dir(mark["reader_key"]) / name)
        if got is not None and got.get("run_id") == mark.get("run_id"):
            return got.get("owner")
        return mark.get("owner")

    def _control(self, run: "AskRun", suffix: str) -> Path:
        return self._dir(run.reader_key) / f"{run.conversation_id}.{run.run_id}.{suffix}"

    def _write_private(self, path: Path, body: str) -> None:
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp, path)

    def send_stop(self, run: "AskRun") -> bool:
        """Hand a Stop of ``run`` (another process's) to its owner; False when it cannot be
        written (logged)."""
        try:
            self._write_private(self._control(run, "stop"), "{}")
        except OSError as error:
            LOG.warning(json.dumps({"ask_run_stop_not_handed": type(error).__name__,
                                    "run_id": run.run_id}))
            return False
        return True

    def send_answer(self, run: "AskRun", question_id: str, *, option: Optional[int],
                    text: Optional[str], wait: float = ANSWER_WAIT_SECONDS,
                    poll: float = 0.05) -> str:
        """Hand the person's answer to ``run``'s question to the process that runs it and
        return what became of it (``PersonLine.answer``'s outcome). TimeoutError when that
        process said nothing within ``wait`` (or the answer could not be handed over)."""
        nonce = secrets.token_hex(8)
        said = self._control(run, f"said-{nonce}")
        try:
            self._write_private(self._control(run, f"ask-{nonce}"), json.dumps(
                {"question_id": question_id, "option": option, "text": text}))
        except OSError as error:
            LOG.warning(json.dumps({"ask_run_answer_not_handed": type(error).__name__,
                                    "run_id": run.run_id}))
            raise TimeoutError("the answer could not be handed to the API that runs it")
        end = time.monotonic() + wait
        while True:
            got = self._read(said)
            if got is not None:
                try:
                    said.unlink()
                except OSError:
                    pass
                outcome = got.get("outcome")
                if outcome not in ANSWER_OUTCOMES:
                    raise ValueError(f"unknown answer outcome from the run's API: {outcome!r}")
                return str(outcome)
            if time.monotonic() >= end:
                for path in (self._control(run, f"ask-{nonce}"), said):
                    try:
                        path.unlink()
                    except OSError:
                        pass
                LOG.warning(json.dumps({"ask_run_answer_unanswered": run.run_id,
                                        "waited_s": wait}))
                raise TimeoutError("the API that runs this answer did not take the reply")
            time.sleep(poll)

    def take_controls(self, run: "AskRun") -> list[tuple[str, Any]]:
        """The Stops and answers another process handed to this process's ``run``, each
        taken once (its file removed): ("stop", None) or ("answer", (nonce, body))."""
        out: list[tuple[str, Any]] = []
        for path in sorted(self._run_files(run.reader_key, run.conversation_id, run.run_id)):
            rest = path.name[len(f"{run.conversation_id}.{run.run_id}."):]
            if rest == "stop":
                out.append(("stop", None))
            elif rest.startswith("ask-"):
                body = self._read(path)
                out.append(("answer", (rest[len("ask-"):], body if body is not None else {})))
            else:
                continue
            try:
                path.unlink()
            except OSError:
                pass
        return out

    def answer_said(self, run: "AskRun", nonce: str, outcome: str) -> None:
        if not nonce.isalnum():
            return
        try:
            self._write_private(self._control(run, f"said-{nonce}"),
                                json.dumps({"outcome": outcome}))
        except OSError as error:
            LOG.warning(json.dumps({"ask_run_answer_outcome_not_written":
                                    type(error).__name__, "run_id": run.run_id}))

    def sweep(self, *, settle: float = SWEEP_SETTLE_SECONDS) -> int:
        """Remove the journals and control files no live run owns (a process killed before
        its runs ended left them): a file is kept while its conversation's mark names its
        run and that run's process still runs, and while it is younger than ``settle``
        seconds (a run another process starts writes its journal just before its mark).
        The count removed."""
        removed = 0
        now = self.clock()
        try:
            folders = [d for d in self.directory.iterdir() if d.is_dir()]
        except OSError:
            return 0
        for folder in folders:
            try:
                files = [p for p in folder.iterdir() if p.suffix != ".json"
                         and not p.name.startswith(".")]
            except OSError:
                continue
            for path in files:
                cid, _, rest = path.name.partition(".")
                run_id = rest.partition(".")[0]
                mark = self._read(folder / f"{cid}.json")
                if (mark is not None and mark.get("run_id") == run_id
                        and owner_alive(mark.get("owner"))):
                    continue
                try:
                    if now - path.stat().st_mtime < settle:
                        continue
                except OSError:
                    continue
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        if removed:
            LOG.info(json.dumps({"ask_run_files_swept": removed}))
        return removed

    def finished(self, run: "AskRun") -> None:
        name = self._name(run.conversation_id)
        if name is None:
            return
        path = self._dir(run.reader_key) / name
        got = self._read(path)
        if got is None or got.get("run_id") != run.run_id:
            return   # a newer run of the conversation holds the mark now
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            LOG.warning(json.dumps({"ask_run_mark_not_removed": type(error).__name__}))

    @staticmethod
    def _read(path: Path) -> Optional[dict[str, Any]]:
        try:
            got = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return got if isinstance(got, dict) else None

    def _interrupted(self, path: Path, reader_key: str) -> Optional[dict[str, Any]]:
        got = self._read(path)
        if got is None or got.get("boot") == self.boot or got.get("reader_key") != reader_key:
            return None
        if owner_alive(got.get("owner")):
            return None   # its process still runs it (a warm switch's old process, another worker)
        at = got.get("at")
        if not isinstance(at, (int, float)) or self.clock() - at > INTERRUPTED_KEEP_SECONDS:
            try:
                path.unlink()
            except OSError:
                pass
            return None
        return {"run_id": str(got.get("run_id") or ""),
                "conversation_id": str(got.get("conversation_id") or ""),
                "question": str(got.get("question") or ""),
                "started_at": str(got.get("started_at") or "")}

    def elsewhere(self, reader_key: str, conversation_id: str) -> Optional[dict[str, Any]]:
        """The run of ``reader_key`` in this conversation that another process still runs
        (a warm switch's old process finishing it): its question, so a reload that reaches
        this process says so instead of "not found"."""
        name = self._name(conversation_id)
        if name is None:
            return None
        got = self._read(self._dir(reader_key) / name)
        if (got is None or got.get("boot") == self.boot or got.get("reader_key") != reader_key
                or not owner_alive(got.get("owner"))):
            return None
        return {"run_id": str(got.get("run_id") or ""),
                "conversation_id": str(got.get("conversation_id") or ""),
                "question": str(got.get("question") or ""),
                "started_at": str(got.get("started_at") or "")}

    def interrupted(self, reader_key: str, conversation_id: str) -> Optional[dict[str, Any]]:
        """The run of ``reader_key`` in this conversation an earlier process left under way."""
        name = self._name(conversation_id)
        if name is None:
            return None
        return self._interrupted(self._dir(reader_key) / name, reader_key)

    def interrupted_for(self, reader_key: str) -> list[dict[str, Any]]:
        """Every run of ``reader_key`` an earlier process left under way."""
        folder = self._dir(reader_key)
        try:
            names = sorted(p for p in folder.iterdir()
                           if p.suffix == ".json" and not p.name.startswith("."))
        except OSError:
            return []
        out = [self._interrupted(p, reader_key) for p in names]
        return [o for o in out if o is not None]

    def clear(self, reader_key: str, conversation_id: str) -> None:
        """Forget an interrupted run (its answer was logged after all, or it was asked again)."""
        name = self._name(conversation_id)
        if name is None:
            return
        path = self._dir(reader_key) / name
        got = self._read(path)
        if got is None or got.get("boot") == self.boot or owner_alive(got.get("owner")):
            return
        try:
            path.unlink()
        except OSError:
            pass


class AskRunRegistry:
    """Tracks in-flight and recently-completed Ask runs per ``(reader_key, conversation_id)``."""

    def __init__(self, *, finished_ttl: float = FINISHED_TTL_SECONDS,
                 marks: Optional[RunMarks] = None,
                 frame: Callable[[str, Any], str] = _plain_frame,
                 stall: Optional[float] = None,
                 watch_every: float = WATCH_SECONDS,
                 control_every: float = CONTROL_POLL_SECONDS,
                 on_remote_end: Optional[Callable[[RemoteRun], None]] = None) -> None:
        self._lock = threading.Lock()
        self._runs: dict[tuple[str, str], AskRun] = {}
        # runs other API processes own, followed from their journals (``RemoteRun``)
        self._remote: dict[tuple[str, str], RemoteRun] = {}
        self._finished_ttl = finished_ttl
        # durable marks of the runs under way (none: a fixture with no state dir)
        self.marks = marks
        self._frame = frame
        self.stall = stall_seconds() if stall is None else float(stall)
        self._watch_every = watch_every
        self._watching = False
        self._control_every = control_every
        self._controlling = False
        self._on_remote_end = on_remote_end
        self._closing: Optional[threading.Timer] = None
        if marks is not None:   # what a process killed under its runs left (off the start path)
            threading.Thread(target=marks.sweep, daemon=True, name="plx-ask-run-sweep").start()
        # Stops that came before their run was under way: (reader, client run id) -> when
        # said. A run that starts with that id is stopped at once (12-15: a Stop one second
        # in could reach the API before the ask itself; the run then went on to answer).
        self._early_stops: dict[tuple[str, str], float] = {}

    def live(self) -> list[AskRun]:
        """Every run under way here."""
        with self._lock:
            return [run for run in self._runs.values() if not run.done]

    def check_stalls(self, now: Optional[float] = None) -> list[AskRun]:
        """End each run with no progress for ``stall`` seconds (a question waiting on its
        person is not a stall); the runs it ended."""
        now = time.monotonic() if now is None else now
        ended = []
        for run in self.live():
            if run.waiting_on_person():
                run.last_progress = now
                continue
            silent = now - run.last_progress
            if silent < self.stall:
                continue
            if run.end("internal", "stalled", f"{int(silent // 60)} minutes"):
                LOG.warning(json.dumps({"ask_run_stalled": run.run_id,
                                        "silent_s": round(silent), "machine": run.machine}))
                ended.append(run)
        return ended

    def _watch(self) -> None:
        # runs while any run is under way; the next start starts it again
        while True:
            time.sleep(self._watch_every)
            try:
                self.check_stalls()
            except Exception:  # noqa: BLE001 - the watch goes on; said in the log
                LOG.exception("ask stall watch failed")
            with self._lock:
                if not any(not run.done for run in self._runs.values()):
                    self._watching = False
                    return

    def _start_watch(self) -> None:
        with self._lock:
            if self._watching:
                return
            self._watching = True
        threading.Thread(target=self._watch, daemon=True, name="plx-ask-stall-watch").start()

    def check_controls(self) -> int:
        """Apply the Stops and answers other API processes handed to the runs under way here
        (a reader the deploy's switch sent to the other API); how many were applied."""
        marks = self.marks
        if marks is None:
            return 0
        applied = 0
        for run in self.live():
            if run.machine:
                continue
            for kind, got in marks.take_controls(run):
                applied += 1
                if kind == "stop":
                    LOG.info(json.dumps({"ask_run_stopped_from_other_api": run.run_id}))
                    run.stop()
                    continue
                nonce, body = got
                outcome = run.answer_person(
                    str(body.get("question_id") or ""),
                    option=body.get("option") if isinstance(body.get("option"), int) else None,
                    text=body.get("text") if isinstance(body.get("text"), str) else None)
                marks.answer_said(run, nonce, outcome)
        return applied

    def _control_watch(self) -> None:
        while True:
            time.sleep(self._control_every)
            try:
                self.check_controls()
            except Exception:  # noqa: BLE001 - the watch goes on; said in the log
                LOG.exception("ask control watch failed")
            with self._lock:
                if not any(not run.done for run in self._runs.values()):
                    self._controlling = False
                    return

    def _start_control_watch(self) -> None:
        if self.marks is None:
            return
        with self._lock:
            if self._controlling:
                return
            self._controlling = True
        threading.Thread(target=self._control_watch, daemon=True,
                         name="plx-ask-control-watch").start()

    def interrupt_all(self) -> list[AskRun]:
        """The API is stopping: each run under way ends ``restart`` (said to its readers,
        its mark kept so the next process says it was cut off)."""
        ended = []
        for run in self.live():
            run.restarted = True
            if run.end("stream_interrupted", "restart"):
                ended.append(run)
        if ended:
            LOG.warning(json.dumps({"ask_runs_cut_by_restart": [r.run_id for r in ended]}))
        return ended

    def closing(self, after_seconds: float) -> None:
        """The API was told to stop: in ``after_seconds`` (just before the server cuts the
        streams still open) every run still under way ends ``restart``. Once; safe from a
        signal handler."""
        with self._lock:
            if self._closing is not None:
                return
            timer = threading.Timer(max(0.0, after_seconds), self.interrupt_all)
            timer.daemon = True
            self._closing = timer
        timer.start()

    def _prune_locked(self, now: float) -> None:
        expired = [
            key for key, run in self._runs.items()
            if run.done and run.finished_at is not None
            and now - run.finished_at > self._finished_ttl
        ]
        for key in expired:
            self._runs.pop(key, None)
        for key in [k for k, r in self._remote.items()
                    if r.done and (r.unseen_end or (r.finished_at is not None
                                                    and now - r.finished_at > self._finished_ttl))]:
            self._remote.pop(key, None)
        finished = [
            (run.finished_at or 0.0, key)
            for key, run in self._runs.items() if run.done
        ]
        if len(finished) > MAX_FINISHED_RUNS:
            finished.sort()
            for _ts, key in finished[:len(finished) - MAX_FINISHED_RUNS]:
                self._runs.pop(key, None)

    def start(self, reader_key: str, conversation_id: str, question: str,
              runner: Callable[[AskRun], None], *, machine: bool = False,
              client_run: Optional[str] = None) -> AskRun:
        run = AskRun(reader_key, conversation_id, question, machine=machine,
                     frame=self._frame)
        run.client_run = client_run
        key = (reader_key, conversation_id)
        with self._lock:
            self._prune_locked(time.monotonic())
            prev = self._runs.get(key)
            if prev is not None and not prev.done:
                prev.stop()
            self._runs[key] = run
            stopped_early = client_run is not None and \
                self._early_stops.pop((reader_key, client_run), None) is not None
        if stopped_early:
            run.stop()   # its Stop came first: it ends stopped, kept as such
        marks = self.marks if not machine else None
        if marks is not None:
            # a run of this conversation another API runs (asked again here): stopped, as a
            # run here would be
            other = self._remote_for(reader_key, conversation_id)
            if other is not None and not other.done:
                other.stop()
            marks.started(run)

        ctx = contextvars.copy_context()

        def entry() -> None:
            token = CURRENT_CANCEL.set(run.cancel)
            run_token = CURRENT_RUN.set(run)
            try:
                runner(run)
            except BaseException as error:  # noqa: BLE001 - said below, never silent
                LOG.warning(json.dumps({"ask_runner_raised": type(error).__name__,
                                        "run_id": run.run_id}))
            finally:
                CURRENT_RUN.reset(run_token)
                CURRENT_CANCEL.reset(token)
                if run.person is not None:
                    run.person.close("ended")
                # a runner that returned without its answer or error: said, never silence
                if run.end("internal", "no_answer"):
                    LOG.warning(json.dumps({"ask_run_no_answer": run.run_id}))
                run.finish()
                if marks is not None:
                    # a run the restart cut keeps its mark: the next process says so
                    if not getattr(run, "restarted", False):
                        marks.finished(run)
                    marks.ended(run)

        threading.Thread(
            target=ctx.run, args=(entry,), daemon=True,
            name=f"plx-ask-{conversation_id[:8]}",
        ).start()
        self._start_watch()
        if marks is not None:
            self._start_control_watch()
        return run

    def _remote_for(self, reader_key: str, conversation_id: str,
                    mark: Optional[dict[str, Any]] = None) -> Optional[RemoteRun]:
        """The run of ``reader_key`` in this conversation another live API process owns,
        followed here (one follower per run); else the one followed to its end lately."""
        if self.marks is None:
            return None
        key = (reader_key, conversation_id)
        if mark is None:
            mark = self.marks.live_elsewhere(reader_key, conversation_id)
        with self._lock:
            have = self._remote.get(key)
        if mark is None:   # none under way elsewhere: the one followed (to its end), if any
            return have if have is not None and not have.unseen_end else None
        if have is not None and have.run_id == mark.get("run_id"):
            return have
        journal = self.marks.open_journal(mark)
        if journal is None:   # it ended meanwhile: its answer is in the work log
            return None
        mirror = RemoteRun(mark, self.marks, frame=self._frame)
        try:
            mirror.catch_up(journal)
        except OSError as error:
            LOG.warning(json.dumps({"ask_run_journal_unreadable": type(error).__name__,
                                    "run_id": mirror.run_id}))
        with self._lock:
            have = self._remote.get(key)
            if have is not None and have.run_id == mirror.run_id:
                journal.close()
                return have
            self._remote[key] = mirror

        def follow() -> None:
            mirror.follow(journal)
            hook = self._on_remote_end
            if hook is not None:
                try:
                    hook(mirror)
                except Exception:  # noqa: BLE001 - said; the run ended for its readers
                    LOG.exception("ask remote run end hook failed")

        threading.Thread(target=follow, daemon=True,
                         name=f"plx-ask-follow-{conversation_id[:8]}").start()
        LOG.info(json.dumps({"ask_run_followed_from_other_api": mirror.run_id}))
        return mirror

    def get(self, reader_key: str, conversation_id: str) -> Optional[AskRun]:
        """The run of this conversation: under way here, else under way in another API
        process over the same state (followed: ``RemoteRun``), else the one that ended
        lately here or there."""
        with self._lock:
            self._prune_locked(time.monotonic())
            local = self._runs.get((reader_key, conversation_id))
        if local is not None and not local.done:
            return local
        remote = self._remote_for(reader_key, conversation_id)
        if remote is not None and (local is None or not remote.done):
            return remote
        return local

    def active_for(self, reader_key: str, *, include_machine: bool = False) -> list[AskRun]:
        """The runs of ``reader_key`` under way here and in the other API processes."""
        with self._lock:
            self._prune_locked(time.monotonic())
            out: list[AskRun] = [
                run for (rk, _cid), run in self._runs.items()
                if rk == reader_key and not run.done and (include_machine or not run.machine)
            ]
        here = {run.conversation_id for run in out}
        if self.marks is not None:
            for mark in self.marks.live_elsewhere_for(reader_key):
                cid = str(mark.get("conversation_id") or "")
                if cid in here:
                    continue
                remote = self._remote_for(reader_key, cid, mark)
                if remote is not None and not remote.done:
                    out.append(remote)
        return out

    def stop(self, reader_key: str, conversation_id: str,
             client_run: Optional[str] = None) -> bool:
        """Stop this conversation's run under way, here or in the process an update is
        replacing. ``client_run``: the app's id of the ask it stops; when no run of that id
        is under way yet (the ask has not reached the API), the stop is kept for it
        (``EARLY_STOP_SECONDS``) and the run stops as it starts."""
        run = self.get(reader_key, conversation_id)
        if client_run is not None and (
                run is None or run.done or getattr(run, "client_run", None) != client_run):
            with self._lock:
                now = time.monotonic()
                for k, at in list(self._early_stops.items()):
                    if now - at > EARLY_STOP_SECONDS:
                        del self._early_stops[k]
                self._early_stops[(reader_key, client_run)] = now
            return False
        return run.stop() if run is not None else False

    def interrupted(self, reader_key: str, conversation_id: str) -> Optional[dict[str, Any]]:
        """The run of this conversation a restart cut off (none while one runs here)."""
        if self.marks is None:
            return None
        if self._local(reader_key, conversation_id) is not None:
            return None
        return self.marks.interrupted(reader_key, conversation_id)

    def _local(self, reader_key: str, conversation_id: str) -> Optional[AskRun]:
        with self._lock:
            self._prune_locked(time.monotonic())
            return self._runs.get((reader_key, conversation_id))

    def elsewhere(self, reader_key: str, conversation_id: str) -> Optional[dict[str, Any]]:
        """The run of this conversation another process still runs (none while one runs
        here)."""
        if self.marks is None or self.get(reader_key, conversation_id) is not None:
            return None
        return self.marks.elsewhere(reader_key, conversation_id)

    def interrupted_for(self, reader_key: str) -> list[dict[str, Any]]:
        """Every run of ``reader_key`` a restart cut off, but for conversations running here."""
        if self.marks is None:
            return []
        return [i for i in self.marks.interrupted_for(reader_key)
                if self._local(reader_key, i["conversation_id"]) is None]
