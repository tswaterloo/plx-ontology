"""The tool gate's host processes (``agent_session.serve_gate``): how many helper hosts one
session runs, their memory cap, one host as the gate writes to it (``_Peer``) and the pool a
session's gate starts helpers from (``HostPool``). Split from ``agent_session`` (module size);
``agent_session`` re-exports every name."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
import subprocess
import threading
import time
from typing import Any, Callable, Mapping, Sequence

# The helper hosts one session may run beside its own (``operating.host_peers``).
HOST_HELPERS = 2
# ...and how many it may run at once when its calls wait for a free host: the first
# ``HOST_HELPERS`` come warm (``HostSpares``), the rest start only while calls are held and
# stop with the session (12-02: the Ask sends 6-16 reads a round; three hosts served them
# three at a time). ``HOST_HELPERS_MOST_ENV`` sets it (never below the session's warm ones).
HOST_HELPERS_MOST = 5
HOST_HELPERS_MOST_ENV = "PLX_HOST_HELPERS_MOST"
# How many helpers one session may start in all (one stopped is replaced, up to this).
HOST_HELPER_STARTS = HOST_HELPERS_MOST + 2


def host_helpers_most(warm: int, environ: Mapping[str, str] | None = None) -> int:
    """The helpers one session may run at once (``HOST_HELPERS_MOST``, or its env), never
    fewer than its ``warm`` ones; an unreadable value is said and the default kept."""
    environ = os.environ if environ is None else environ
    raw = environ.get(HOST_HELPERS_MOST_ENV)
    most = HOST_HELPERS_MOST
    if raw is not None and raw.strip():
        try:
            most = int(raw)
        except ValueError:
            logging.getLogger(__name__).warning(json.dumps(
                {"host_helpers_most_unread": HOST_HELPERS_MOST_ENV}))
    return max(warm, most)
# A host child (an idle helper, a spare not yet taken) whose resident memory is above this
# many MB is stopped instead of serving again (GA-F10): an idle helper is replaced by a
# fresh one (within ``HOST_HELPER_STARTS``), a spare is never taken (its session starts
# its own host). A host holds ~164 MB once the SharePoint index is shared per box (was
# ~981 MB with a copy in every host); one past this has grown in serving, not started big.
# ``HOST_RSS_CAP_ENV`` sets it (0: off). A session's primary is never stopped for it: it
# holds the session's state.
HOST_RSS_CAP_MB = 1024.0
HOST_RSS_CAP_ENV = "PLX_HOST_RSS_CAP_MB"


def host_rss_cap_mb(environ: Mapping[str, str] | None = None) -> float | None:
    """The RSS cap in MB (``HOST_RSS_CAP_ENV``, else ``HOST_RSS_CAP_MB``); None: off."""
    raw = (os.environ if environ is None else environ).get(HOST_RSS_CAP_ENV)
    try:
        cap = HOST_RSS_CAP_MB if raw is None or not raw.strip() else float(raw)
    except ValueError:
        cap = HOST_RSS_CAP_MB
    return cap if cap > 0 else None


def process_rss_mb(pid: int) -> float | None:
    """A process's resident memory in MB (``/proc/<pid>/status`` VmRSS); None when it
    cannot be read (gone, or no /proc)."""
    try:
        with open(f"/proc/{int(pid)}/status", encoding="ascii", errors="replace") as status:
            for line in status:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        return None
    return None


def over_rss_cap(pid: int, cap_mb: float | None,
                 rss: Callable[[int], float | None] = process_rss_mb) -> float | None:
    """The process's RSS in MB when it is above ``cap_mb``, else None."""
    if cap_mb is None:
        return None
    held = rss(pid)
    return held if held is not None and held > cap_mb else None


class _Peer:
    """One host process of a session as the gate writes to it: in a pooled session every
    line goes through one writer thread (a host busy in a long call never blocks the gate
    on a full pipe), else straight to its stdin as before; ``open``: its requests not yet
    answered (request key -> started (monotonic), tool name)."""

    def __init__(self, child: "subprocess.Popen", role: str, *, queued: bool) -> None:
        import queue
        import threading
        self.child, self.role = child, role
        self.lock = threading.Lock()
        self.open: dict[str, tuple[float, Any]] = {}
        self.dead = False
        self._queue: "queue.Queue[str | None] | None" = queue.Queue() if queued else None
        if self._queue is not None:
            threading.Thread(target=self._write, daemon=True).start()

    def _write(self) -> None:
        while True:
            line = self._queue.get()
            if line is None:
                return
            try:
                self.child.stdin.write(line)
                self.child.stdin.flush()
            except (OSError, ValueError):
                self.dead = True

    def send(self, message: Mapping[str, Any]) -> None:
        line = json.dumps(message) + "\n"
        if self._queue is not None:
            if self.dead:
                raise OSError("host_stopped")
            self._queue.put(line)
            return
        with self.lock:
            self.child.stdin.write(line)
            self.child.stdin.flush()

    def close(self) -> None:
        """End its input once every line sent before is written."""
        if self._queue is not None:
            self._queue.put(None)

    def alive(self) -> bool:
        return not self.dead and self.child.poll() is None


@dataclass
class HostPool:
    """The helper hosts a session's gate may start (``operating.host_peers``): ``start``
    starts one (the session's server command, a fresh ticket of the same reader, the
    helper role); ``pooled``: the read-only evidence tools a helper may serve; ``key``:
    the primary's import key; ``most``: helpers running at once; ``rss_cap_mb``: an idle
    helper above it is stopped and replaced (``HOST_RSS_CAP_MB``; None: off); ``rss``:
    reads a process's RSS in MB."""
    start: Callable[[], "subprocess.Popen"]
    pooled: frozenset
    key: str
    most: int = HOST_HELPERS
    rss_cap_mb: float | None = field(default_factory=host_rss_cap_mb)
    rss: Callable[[int], float | None] = process_rss_mb


def _read_key(name: str, arguments: Mapping[str, Any]) -> str:
    return json.dumps([name, dict(arguments)], sort_keys=True, default=str)


class PrereadJob:
    """In-flight background pre-reads for one turn (Ask spec 19 S2): started alongside
    the model's first turn so fast reads enter the prompt directly while slower reads
    continue concurrently and are joined by ``serve_gate`` if the model calls them."""

    def __init__(self, reads: Sequence[tuple[str, Mapping[str, Any]]],
                 cancel: Any = None) -> None:
        self._lock = threading.Lock()
        self._reads: list[tuple[str, dict[str, Any], str]] = [
            (name, dict(args), _read_key(name, args)) for name, args in reads]
        self._events: dict[str, dict[str, Any]] = {}
        self._raw: dict[str, dict[str, Any]] = {}
        self._failed: dict[str, str] = {}
        self._skipped: dict[str, str] = {}
        self._done_key: dict[str, threading.Event] = {
            key: threading.Event() for _, _, key in self._reads}
        self._done_all = threading.Event()
        self._cancel = cancel

    def record_ok(self, key: str, event: dict[str, Any], raw: Mapping[str, Any]) -> None:
        with self._lock:
            self._events[key] = event
            self._raw[key] = dict(raw)
        ev = self._done_key.get(key)
        if ev is not None:
            ev.set()

    def record_fail(self, key: str, why: str) -> None:
        with self._lock:
            self._failed[key] = why
        ev = self._done_key.get(key)
        if ev is not None:
            ev.set()

    def record_skip(self, key: str, why: str) -> None:
        with self._lock:
            self._skipped[key] = why
        ev = self._done_key.get(key)
        if ev is not None:
            ev.set()

    def finish(self) -> None:
        for ev in self._done_key.values():
            ev.set()
        self._done_all.set()

    def lookup(self, name: str, arguments: Any
               ) -> tuple[threading.Event, Callable[[], Any]] | None:
        key = _read_key(name, arguments if isinstance(arguments, Mapping) else {})
        ev = self._done_key.get(key)
        if ev is None:
            return None

        def _get() -> Any:
            with self._lock:
                return self._raw.get(key)
        return ev, _get

    def wait(self, seconds: float, cancel: Any = None) -> bool:
        """Wait up to ``seconds`` for all pre-reads to finish, waking immediately when
        ``cancel`` is set. Returns True if all finished."""
        stop = cancel or self._cancel
        if seconds <= 0:
            return self._done_all.is_set()
        ends = time.monotonic() + seconds
        while not self._done_all.is_set():
            if stop is not None and stop.is_set():
                return False
            left = ends - time.monotonic()
            if left <= 0:
                return False
            self._done_all.wait(min(0.02, left))
        return True

    def snapshot(self) -> tuple[list[dict[str, Any]],
                                list[tuple[str, dict[str, Any], str]],
                                list[tuple[str, dict[str, Any], str]]]:
        """(completed valid events, failed (name, args, why), skipped/in-flight (name, args, why))."""
        with self._lock:
            events: list[dict[str, Any]] = []
            failed: list[tuple[str, dict[str, Any], str]] = []
            skipped: list[tuple[str, dict[str, Any], str]] = []
            for name, args, key in self._reads:
                if key in self._events:
                    events.append(dict(self._events[key]))
                elif key in self._failed:
                    failed.append((name, dict(args), self._failed[key]))
                elif key in self._skipped:
                    skipped.append((name, dict(args), self._skipped[key]))
                else:
                    skipped.append((name, dict(args),
                                    "still running in background (call directly if needed; "
                                    "the host will reuse the in-flight read)"))
            return events, failed, skipped
