"""The peak resident memory of a delta cycle's worker processes, by the stage that sized them.

A delta cycle sizes each of its pools by the memory one worker takes (``ontology.delta``
``fit_workers``). Measured as the largest child the cycle ever waited for
(``resource.getrusage(RUSAGE_CHILDREN)``), one pool's heavy worker sized every other pool:
12-15 the 2:23 PM ET cycle's 3.78 GB child cut the next cycle's projection to 2 workers,
whose own workers peaked at 0.6 GB (``VmHWM``), and its projection ran 30+ minutes on 2
of 16 cores. :class:`Watch` reads this process's children while each stage runs (every
``SAMPLE_SECONDS`` and once as it ends: ``VmHWM``, the most each has held resident) and
keeps the largest under the stage's name, so each stage is sized by its own workers.

Linux only (``/proc``); a child that cannot be read (gone, another OS) is not counted, and
a stage none of whose children could be read has no peak: it is then sized as before (the
cycle's largest child), never by a guess.

Stdlib only.
"""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path
from typing import Iterable, Iterator

SAMPLE_SECONDS = 1.0


def resident_peak(pid: int, proc: Path = Path("/proc")) -> int | None:
    """The most memory process ``pid`` has held resident (bytes, ``VmHWM``); None when it
    cannot be read."""
    try:
        for line in (proc / str(pid) / "status").read_text(encoding="ascii").splitlines():
            if line.startswith("VmHWM:"):
                parts = line.split()
                return int(parts[1]) * 1024 if len(parts) >= 3 and parts[2] == "kB" else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return None


def children(pid: int | None = None, proc: Path = Path("/proc")) -> list[int]:
    """The child processes of ``pid`` (this process) alive now (every thread's)."""
    found: set[int] = set()
    try:
        tasks = list((proc / str(pid or os.getpid()) / "task").iterdir())
    except OSError:
        return []
    for task in tasks:
        try:
            found.update(int(c) for c in (task / "children").read_text().split())
        except (OSError, ValueError):
            continue
    return sorted(found)


class Watch:
    """While :meth:`stage` is open, this process's children's resident peaks, kept by
    stage (``peaks``: stage -> the largest, bytes)."""

    def __init__(self, sample_seconds: float = SAMPLE_SECONDS,
                 proc: Path = Path("/proc")) -> None:
        self.peaks: dict[str, int] = {}
        self._sample, self._proc = sample_seconds, proc
        self._lock = threading.Lock()

    def note(self, stage: str, pids: Iterable[int]) -> None:
        peaks = [p for p in (resident_peak(pid, self._proc) for pid in pids) if p]
        if peaks:
            with self._lock:
                self.peaks[stage] = max(self.peaks.get(stage, 0), max(peaks))

    @contextlib.contextmanager
    def stage(self, name: str) -> Iterator[None]:
        stop = threading.Event()

        def run() -> None:
            while not stop.wait(self._sample):
                self.note(name, children(proc=self._proc))
        thread = threading.Thread(target=run, name=f"worker-peaks-{name}", daemon=True)
        thread.start()
        try:
            yield
        finally:
            self.note(name, children(proc=self._proc))   # a pool still open at its end
            stop.set()
            thread.join()
