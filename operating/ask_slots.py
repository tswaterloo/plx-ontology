"""Box-wide Ask slots: how many Ask sessions (a model CLI and its tool host) the box runs at
once, across every API process that serves Asks (plx-api and, during a warm switch,
plx-api@standby beside it), and the wait of the questions past them.

Plumbing, never a limit on an Ask: a question past the slots waits its turn, told where it
stands ("Waiting for a free assistant", ``operator_api.simple_ask``), and then runs with
every read and all the time it needs. The count is a host setting (``SLOTS_ENV``).

Measured 12-09 on the box (16 cores, 61 GB; scratchpad cap/r5.json, r20.json): 5 Asks at
once answered in 106-207 s; 20 at once saturated it (median 515 s, p90 ~1,260 s, swap
exhausted, load up to 46; the API's cgroup hit its 20 GB MemoryMax 23,479 times), with the
time going to the tools' reads (tool wall 285-840 s of a run), not the model. Each process
admitted 8 sessions on its own (``max(4, cores // 2)``), so a warm switch ran up to 16.
``SLOTS_DEFAULT`` keeps 8 for the whole box.

A slot is an exclusive ``flock`` on one of ``count`` files in ``<state>/ask-slots/``: held
while the session runs, let go when it ends, and by the kernel when its process dies (a
crash or SIGKILL never leaks one). Each process also writes what waits there
(``status-<pid>.json``); ``alarm_checks`` (the reliability alarms) breaches when a question
waited past ``WAIT_ALARM_ENV`` seconds within the last hour, so the owner sees when people
wait and can move Ask work or background jobs elsewhere.
"""
from __future__ import annotations

from datetime import datetime
import fcntl
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping, Optional

LOG = logging.getLogger("operating.ask_slots")

SLOTS_ENV = "PLX_ASK_SLOTS"
SLOTS_DEFAULT = 8
WAIT_ALARM_ENV = "PLX_ASK_WAIT_ALARM_SECONDS"
WAIT_ALARM_DEFAULT = 120.0
DIR_NAME = "ask-slots"
STATUS_SCHEMA = "plx.ask_slots_status.v1"
WINDOW_SECONDS = 3600.0          # the long waits a status keeps, and the alarm reads
STATUS_KEEP_SECONDS = 24 * 3600.0   # an older status of a gone process is removed


def _shared_like_parent(directory: Path) -> None:
    """In a shared-group parent (setgid, e.g. /data/plx-state) the slot folder is shared too:
    its setgid bit and the parent's group are put back when it lost them. ``keep_private``
    reads the folder's own setgid bit, so a folder made 0700 once (before 12-09) stayed
    unreadable to the alarms' user for good (alarm_check_error: PermissionError)."""
    import stat as _stat
    parent = os.stat(directory.parent)
    st = os.stat(directory)
    if not parent.st_mode & _stat.S_ISGID or st.st_uid != os.geteuid():
        return
    if st.st_gid != parent.st_gid:
        os.chown(directory, -1, parent.st_gid)
    if not st.st_mode & _stat.S_ISGID:
        os.chmod(directory, (st.st_mode & 0o7777) | _stat.S_ISGID)


def _positive(environ: Mapping[str, str], name: str, default: float) -> float:
    raw = str(environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        got = float(raw)
    except ValueError:
        got = -1.0
    if got > 0 and got != float("inf"):
        return got
    LOG.warning(json.dumps({"ask_slots_setting_unreadable": name, "used": default}))
    return default


def slot_count(environ: Mapping[str, str] = os.environ) -> int:
    """The box's Ask slots: ``PLX_ASK_SLOTS`` when a positive whole number, else
    ``SLOTS_DEFAULT`` (an unreadable value is logged, never zero slots)."""
    return max(1, int(_positive(environ, SLOTS_ENV, float(SLOTS_DEFAULT))))


def wait_alarm_seconds(environ: Mapping[str, str] = os.environ) -> float:
    """How long a question may wait for a slot before the wait is alarmed."""
    return _positive(environ, WAIT_ALARM_ENV, WAIT_ALARM_DEFAULT)


class BoxSlots:
    """``count`` slots shared by every process given the same ``directory``. ``take()`` holds
    a free one for the calling thread (False when all are held); ``give()`` lets the
    thread's go. A directory that cannot be used makes ``shared`` False: every take then
    succeeds and each process counts only its own sessions, logged and reported
    (``status``), never silent."""

    def __init__(self, directory: Path, count: int, *,
                 clock: Callable[[], float] = time.time) -> None:
        self.directory = Path(directory)
        self.count = max(1, int(count))
        self.clock = clock
        self.shared = True
        self.problem: Optional[str] = None
        self._held: dict[int, list[int]] = {}
        self._lock = threading.Lock()
        self._long_waits: list[tuple[float, float]] = []
        self._last_status: Optional[tuple[int, int, int]] = None
        try:
            # in the shared state directory the group (the alarms' user) reads it
            from .file_modes import keep_private
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            _shared_like_parent(self.directory)
            keep_private(self.directory, 0o700)
        except OSError as error:
            self._unshared(error)
        else:
            self._prune()

    @classmethod
    def for_state(cls, state_dir: Optional[Path],
                  count: Optional[int] = None) -> Optional["BoxSlots"]:
        """The box's slots under ``state_dir`` (None without one: a fixture)."""
        if state_dir is None:
            return None
        return cls(Path(state_dir) / DIR_NAME, slot_count() if count is None else count)

    def _unshared(self, error: OSError) -> None:
        if self.shared:
            self.shared = False
            self.problem = f"{type(error).__name__}: {error.strerror or error}"
            LOG.warning(json.dumps({"ask_slots_unshared": self.problem,
                                    "directory": str(self.directory)}))

    def take(self) -> bool:
        """A free slot for this thread, or False when every one is held."""
        if not self.shared:
            return True
        me = threading.get_ident()
        for index in range(self.count):
            try:
                fd = os.open(self.directory / f"slot-{index}.lock",
                             os.O_RDWR | os.O_CREAT, 0o600)
            except OSError as error:
                self._unshared(error)
                return True
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            except OSError as error:
                os.close(fd)
                self._unshared(error)
                return True
            with self._lock:
                self._held.setdefault(me, []).append(fd)
            return True
        return False

    def give(self) -> None:
        """Let go of the calling thread's slot (the oldest it holds)."""
        me = threading.get_ident()
        with self._lock:
            fds = self._held.get(me) or []
            fd = fds.pop(0) if fds else None
            if not fds:
                self._held.pop(me, None)
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def held_here(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._held.values())

    def waited(self, seconds: float) -> None:
        """A question was admitted after waiting ``seconds``: kept for the alarm when past
        its bound."""
        if seconds < wait_alarm_seconds():
            return
        now = self.clock()
        with self._lock:
            self._long_waits = [w for w in self._long_waits if now - w[0] < WINDOW_SECONDS]
            self._long_waits.append((now, round(seconds, 1)))
        self.status(waiting=None, longest=0.0, force=True)

    def status(self, *, waiting: Optional[int], longest: float, held: Optional[int] = None,
               force: bool = False) -> None:
        """Write this process's ``status-<pid>.json``: slots, sessions held here, questions
        waiting here and the longest current wait, and the long waits of the last hour.
        Written when the counts change (or ``force``); a failed write is logged."""
        held = self.held_here() if held is None else held
        key = (held, -1 if waiting is None else waiting, int(longest // 10))
        if not force and key == self._last_status:
            return
        self._last_status = key
        now = self.clock()
        with self._lock:
            waits = [list(w) for w in self._long_waits if now - w[0] < WINDOW_SECONDS]
        body = {"schema": STATUS_SCHEMA, "pid": os.getpid(), "at": now,
                "slots": self.count, "shared": self.shared, "problem": self.problem,
                "held": held, "waiting": waiting or 0, "longest_wait_s": round(longest, 1),
                "long_waits": waits}
        path = self.directory / f"status-{os.getpid()}.json"
        tmp = path.with_name(path.name + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(body))
            from .file_modes import keep_shared
            keep_shared(tmp, 0o600)
            os.replace(tmp, path)
        except OSError as error:
            LOG.warning(json.dumps({"ask_slots_status_not_written": type(error).__name__}))

    def _prune(self) -> None:
        now = time.time()
        try:
            names = list(self.directory.glob("status-*.json"))
        except OSError:
            return
        for path in names:
            try:
                if now - path.stat().st_mtime > STATUS_KEEP_SECONDS:
                    path.unlink()
            except OSError:
                continue


def read_statuses(state: Path, now: float) -> list[dict[str, Any]]:
    """Every process's slot status written within the last ``WINDOW_SECONDS``. No slot
    directory: none; one this user cannot read raises (the alarm says it could not check,
    never "no wait")."""
    folder = Path(state) / DIR_NAME
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(folder / n for n in names
                       if n.startswith("status-") and n.endswith(".json")):
        try:
            got = json.loads(path.read_text(encoding="utf-8")[:262144])
        except FileNotFoundError:
            continue   # replaced or pruned since the listing
        except ValueError:
            LOG.warning(json.dumps({"ask_slots_status_unreadable": path.name}))
            continue
        if not isinstance(got, dict) or got.get("schema") != STATUS_SCHEMA:
            continue
        at = got.get("at")
        if isinstance(at, (int, float)) and now - at < WINDOW_SECONDS:
            out.append(got)
    return out


def alarm_checks(state: Path, now: datetime,
                 environ: Mapping[str, str] = os.environ) -> list[dict[str, Any]]:
    """``ask_slot_wait`` (high): a question waited past ``WAIT_ALARM_ENV`` seconds for an
    Ask slot within the last hour, or waits past it now; and ``ask_slots_unshared``: an API
    could not use the shared slots (each process then counts only its own). Nothing while
    no API has written a status (Ask slots not in use here)."""
    from .ops_health import _check
    bound = wait_alarm_seconds(environ)
    statuses = read_statuses(state, now.timestamp())
    if not statuses:
        return []
    cutoff = now.timestamp() - WINDOW_SECONDS
    waits = [float(w[1]) for s in statuses for w in s.get("long_waits") or []
             if isinstance(w, list) and len(w) == 2 and float(w[0]) >= cutoff]
    current = [float(s.get("longest_wait_s") or 0) for s in statuses
               if int(s.get("waiting") or 0) > 0]
    over_now = [c for c in current if c >= bound]
    worst = max(waits + over_now, default=0.0)
    slots = max(int(s.get("slots") or 0) for s in statuses)
    breach = bool(waits or over_now)
    detail = (f"{len(waits)} question(s) waited over {int(bound)} s for one of the box's "
              f"{slots} Ask slots in the last hour"
              + (f", {len(over_now)} waiting that long now" if over_now else "")
              + f" (longest {int(worst)} s): more Asks at once than the slots"
              f" ({SLOTS_ENV}); the box is full" if breach
              else f"no question waited over {int(bound)} s for an Ask slot")
    wait = _check("ask_slot_wait", round(worst), bound, breach, "seconds", detail)
    wait["level"] = "high"
    checks = [wait]
    unshared = [s for s in statuses if s.get("shared") is False]
    checks.append(_check("ask_slots_unshared", len(unshared), 0, bool(unshared), "processes",
                         "; ".join(f"pid {s.get('pid')}: {s.get('problem')}"
                                   for s in unshared)[:300] if unshared
                         else "every API counts the box's slots"))
    return checks
