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
                 machine: bool = False) -> None:
        self.run_id = secrets.token_hex(12)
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

    def publish(self, event: str, payload: Any, sse_chunk: str) -> None:
        """Record one formatted SSE frame and wake all attached subscribers."""
        with self._cond:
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
                already_done = self.done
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
                elif self.done:
                    finished = True
                else:
                    self._cond.wait(timeout=every)
                    if cursor < len(self._frames):
                        batch = self._frames[cursor:]
                        cursor = len(self._frames)
                    elif self.done:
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
                 marks: Optional[RunMarks] = None) -> None:
        self._lock = threading.Lock()
        self._runs: dict[tuple[str, str], AskRun] = {}
        self._finished_ttl = finished_ttl
        # durable marks of the runs under way (none: a fixture with no state dir)
        self.marks = marks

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
        run = AskRun(reader_key, conversation_id, question, machine=machine)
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
            finally:
                CURRENT_RUN.reset(run_token)
                CURRENT_CANCEL.reset(token)
                if run.person is not None:
                    run.person.close("ended")
                run.finish()
                if marks is not None:
                    marks.finished(run)

        threading.Thread(
            target=ctx.run, args=(entry,), daemon=True,
            name=f"plx-ask-{conversation_id[:8]}",
        ).start()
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
