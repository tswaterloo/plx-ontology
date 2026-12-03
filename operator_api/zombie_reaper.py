"""Safe background zombie-child reaper for ``plx-api``.

Child helpers (e.g. ``operating.host mcp`` children killed via ``_kill_group`` without
calling ``wait()``) can accumulate as ``<defunct>`` zombies under the long-lived API
process. Indiscriminately calling ``os.waitpid(-1, WNOHANG)`` would race with
``subprocess.Popen.wait()`` and ``multiprocessing.Process.join()`` (e.g. losing
``WarmProcess.RECYCLE_EXIT``).

Instead, ``ZombieReaper``:
1. Calls ``subprocess._cleanup()`` so any garbage-collected ``Popen`` is reaped via
   Python's own ``_internal_poll`` (preserving ``returncode``).
2. Scans ``/proc/<pid>/stat`` for direct children of this process in state ``Z``.
3. Only reaps a zombie PID after it has remained ``<defunct>`` for at least
   ``GRACE_SECONDS`` and is not in ``protected()`` (managed ``WarmProcess`` /
   ``SectionPool`` children), logging every reaped PID.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, Callable, Iterable, Optional

LOG = logging.getLogger("operator_api.zombie_reaper")
INTERVAL_SECONDS = 30.0
GRACE_SECONDS = 30.0


def zombie_children(parent_pid: Optional[int] = None,
                    proc_root: Path = Path("/proc")) -> set[int]:
    """Direct child PIDs of ``parent_pid`` (default ``os.getpid()``) currently in Linux
    zombie state (``Z``). Returns an empty set when ``/proc`` is unavailable."""
    target_ppid = os.getpid() if parent_pid is None else int(parent_pid)
    if not proc_root.is_dir():
        return set()
    found: set[int] = set()
    try:
        entries = os.scandir(proc_root)
    except OSError:
        return found
    with entries:
        for entry in entries:
            name = entry.name
            if not name.isdigit():
                continue
            try:
                text = (proc_root / name / "stat").read_text(encoding="ascii", errors="replace")
            except OSError:
                continue
            rparen = text.rfind(")")
            if rparen < 0:
                continue
            fields = text[rparen + 1:].split()
            if len(fields) < 2 or fields[0] != "Z":
                continue
            try:
                if int(fields[1]) == target_ppid:
                    found.add(int(name))
            except ValueError:
                continue
    return found


def backend_protected_pids(backend: Any) -> set[int]:
    """PIDs of actively managed multiprocessing children (``WarmProcess``, ``SectionPool``)
    whose exit codes are read by their own ``.join()`` loops."""
    out: set[int] = set()
    warm = getattr(backend, "warm_process", None)
    proc = getattr(warm, "process", None)
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        out.add(pid)
    sections = getattr(backend, "sections", None)
    for slot in getattr(sections, "slots", None) or ():
        sp = getattr(slot, "process", None)
        spid = getattr(sp, "pid", None)
        if isinstance(spid, int) and spid > 0:
            out.add(spid)
    return out


class ZombieReaper:
    """Periodic reaper for abandoned ``<defunct>`` child processes."""

    def __init__(self, *, protected: Callable[[], Iterable[int]] = lambda: (),
                 grace_seconds: float = GRACE_SECONDS,
                 interval_seconds: float = INTERVAL_SECONDS,
                 proc_root: Path = Path("/proc"),
                 clock: Callable[[], float] = time.monotonic,
                 waitpid: Callable[[int, int], tuple[int, int]] = os.waitpid) -> None:
        self._protected = protected
        self._grace = max(0.0, float(grace_seconds))
        self._interval = max(0.1, float(interval_seconds))
        self._proc_root = proc_root
        self._clock = clock
        self._waitpid = waitpid
        self._seen: dict[int, float] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def sweep(self) -> list[int]:
        """Run one reap pass; returns the PIDs reaped directly via ``waitpid``."""
        cleanup = getattr(subprocess, "_cleanup", None)
        if callable(cleanup):
            try:
                cleanup()
            except Exception:  # noqa: BLE001
                pass
        zombies = zombie_children(proc_root=self._proc_root)
        for stale in list(self._seen):
            if stale not in zombies:
                self._seen.pop(stale, None)
        if not zombies:
            return []
        try:
            keep = set(self._protected())
        except Exception:  # noqa: BLE001
            keep = set()
        now = self._clock()
        reaped: list[int] = []
        for zpid in sorted(zombies):
            if zpid in keep:
                self._seen.pop(zpid, None)
                continue
            first = self._seen.setdefault(zpid, now)
            if now - first < self._grace:
                continue
            try:
                got, _status = self._waitpid(zpid, os.WNOHANG)
            except ChildProcessError:
                self._seen.pop(zpid, None)
                continue
            except OSError:
                continue
            if got == zpid:
                self._seen.pop(zpid, None)
                reaped.append(zpid)
                LOG.warning(json.dumps({
                    "reaped_zombie_pid": zpid,
                    "age_s": round(now - first, 1),
                }))
        return reaped

    def start(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop.clear()

        def _loop() -> None:
            while not self._stop.wait(self._interval):
                try:
                    self.sweep()
                except Exception:  # noqa: BLE001 - never crash the API reaper thread
                    pass

        self._thread = threading.Thread(target=_loop, name="plx-zombie-reaper", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        self._stop.set()
