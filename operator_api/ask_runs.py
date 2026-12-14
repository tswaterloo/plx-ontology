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

The runs themselves live in this process's memory: an API restart ends every run under way.
``RunMarks`` keeps a small file per run under way beside the API's state, removed when the
run ends (answered, failed or stopped); a mark left by an earlier process is a run the
restart cut off, which the chats list and the thread read say ("interrupted", with the
question) instead of nothing (pilot 12-04: an ask vanished in a restart, no message).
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
from typing import Any, Callable, Iterator, Optional

LOG = logging.getLogger("operator_api.ask_runs")

KEEP_ALIVE = ": keep-alive\n\n"
KEEP_ALIVE_SECONDS = 15.0
FINISHED_TTL_SECONDS = 300.0
MAX_FINISHED_RUNS = 200
MAX_REPLAY_STEPS = 40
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
        self.reader_key = reader_key
        self.conversation_id = conversation_id
        self.question = question
        self.machine = bool(machine)
        self.started_at = _iso_now()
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

    def emit(self, event: str, payload: Any) -> None:
        """Publish one event of the run, formatted by the registry's ``frame``; an
        ``error`` carries the run's id and why it ended (``models.AskRunEnded``)."""
        if event == "error":
            payload = self._ended(payload)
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
        self.cancel.set()
        return True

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
                msg = getattr(payload, "message", None)
                if isinstance(msg, str) and msg:
                    self._latest_status = msg
                    if not self._steps or self._steps[-1] != msg:
                        self._steps.append(msg)
                        if len(self._steps) > MAX_REPLAY_STEPS:
                            self._steps = self._steps[-MAX_REPLAY_STEPS:]
                self._status_frames.append(sse_chunk)
                if len(self._status_frames) > MAX_REPLAY_STEPS:
                    self._status_frames = self._status_frames[-MAX_REPLAY_STEPS:]
            elif event == "sources":
                self._sources_frame = sse_chunk
            elif event == "verdict":
                self._verdict_frame = sse_chunk
            elif event == "charts":
                self._charts_frame = sse_chunk
                self._simple = True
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
                "steps": list(self._steps[-8:]),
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
            body = json.dumps({"run_id": run.run_id, "boot": self.boot, "owner": self.owner,
                               "reader_key": run.reader_key,
                               "conversation_id": run.conversation_id,
                               "question": run.question, "started_at": run.started_at,
                               "at": self.clock()})
            tmp = folder / f".{name}.{run.run_id}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
            os.replace(tmp, folder / name)
        except OSError as error:
            LOG.warning(json.dumps({"ask_run_mark_not_written": type(error).__name__}))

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
                 watch_every: float = WATCH_SECONDS) -> None:
        self._lock = threading.Lock()
        self._runs: dict[tuple[str, str], AskRun] = {}
        self._finished_ttl = finished_ttl
        # durable marks of the runs under way (none: a fixture with no state dir)
        self.marks = marks
        self._frame = frame
        self.stall = stall_seconds() if stall is None else float(stall)
        self._watch_every = watch_every
        self._watching = False
        self._closing: Optional[threading.Timer] = None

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
        finished = [
            (run.finished_at or 0.0, key)
            for key, run in self._runs.items() if run.done
        ]
        if len(finished) > MAX_FINISHED_RUNS:
            finished.sort()
            for _ts, key in finished[:len(finished) - MAX_FINISHED_RUNS]:
                self._runs.pop(key, None)

    def start(self, reader_key: str, conversation_id: str, question: str,
              runner: Callable[[AskRun], None], *, machine: bool = False) -> AskRun:
        run = AskRun(reader_key, conversation_id, question, machine=machine,
                     frame=self._frame)
        key = (reader_key, conversation_id)
        with self._lock:
            self._prune_locked(time.monotonic())
            prev = self._runs.get(key)
            if prev is not None and not prev.done:
                prev.stop()
            self._runs[key] = run
        marks = self.marks if not machine else None
        if marks is not None:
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
                # a run the restart cut keeps its mark: the next process says so
                if marks is not None and not getattr(run, "restarted", False):
                    marks.finished(run)

        threading.Thread(
            target=ctx.run, args=(entry,), daemon=True,
            name=f"plx-ask-{conversation_id[:8]}",
        ).start()
        self._start_watch()
        return run

    def get(self, reader_key: str, conversation_id: str) -> Optional[AskRun]:
        with self._lock:
            self._prune_locked(time.monotonic())
            return self._runs.get((reader_key, conversation_id))

    def active_for(self, reader_key: str, *, include_machine: bool = False) -> list[AskRun]:
        with self._lock:
            self._prune_locked(time.monotonic())
            return [
                run for (rk, _cid), run in self._runs.items()
                if rk == reader_key and not run.done and (include_machine or not run.machine)
            ]

    def stop(self, reader_key: str, conversation_id: str) -> bool:
        with self._lock:
            run = self._runs.get((reader_key, conversation_id))
        return run.stop() if run is not None else False

    def interrupted(self, reader_key: str, conversation_id: str) -> Optional[dict[str, Any]]:
        """The run of this conversation a restart cut off (none while one runs here)."""
        if self.marks is None:
            return None
        live = self.get(reader_key, conversation_id)
        if live is not None:
            return None
        return self.marks.interrupted(reader_key, conversation_id)

    def interrupted_for(self, reader_key: str) -> list[dict[str, Any]]:
        """Every run of ``reader_key`` a restart cut off, but for conversations running here."""
        if self.marks is None:
            return []
        return [i for i in self.marks.interrupted_for(reader_key)
                if self.get(reader_key, i["conversation_id"]) is None]
