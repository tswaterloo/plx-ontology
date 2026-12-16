"""The memory a job may still take before it starts more worker processes: one definition
for every job that sizes its workers to the memory left (the row delta's pools,
``ontology.delta.fit_workers``; the business views refresh,
``operating.pg.business_views_parallel.memory_budget_mb``).

At the job's own cgroup and every cgroup above it that has a bound (``bound`` "high":
memory.high where one is set, else memory.max; "max": memory.max), the room is that bound
less what the cgroup holds that reclaim cannot take without cost: its anonymous and shared
memory and its ACTIVE file pages (the pages its jobs are reading now: taking them back makes
those jobs read them again). Its inactive file cache is not held against the room: the
kernel reclaims it first, at no cost to the job that read it. The room is the least over
those levels and, when asked, the system's available memory (/proc/meminfo MemAvailable).

Why (measured 12-15 on the box, plx-bg.slice High 22G): the delta's cgroup sat at its 13G
High with 3-4 GB of it cold file cache it had read once; the views refresh counted all of it
(memory.current) as taken, saw 6.6 GB left and built its two largest views one after the
other (an 89-min run), while the kernel would have handed that cache over at once.

A level whose memory.stat cannot be read is held at its memory.current (said in ``where``):
every charge counted, never less than the job may take. Stdlib only.
"""
from __future__ import annotations

from pathlib import Path

CGROUP_ROOT = Path("/sys/fs/cgroup")


def _levels(cgroup_file: Path, root: Path) -> list[tuple[str, Path]]:
    """(relative path, directory) of the process's cgroup (v2) and each ancestor below the
    root, innermost first; none without a cgroup v2 entry."""
    try:
        line = next(ln for ln in cgroup_file.read_text().splitlines() if ln.startswith("0::"))
    except (OSError, StopIteration):
        return []
    parts = [p for p in line[3:].strip().split("/") if p]
    return [("/".join(parts[:depth]), root.joinpath(*parts[:depth]))
            for depth in range(len(parts), 0, -1)]


def held(level: Path) -> tuple[int | None, str]:
    """(bytes, basis) the cgroup ``level`` holds that reclaim cannot take for free: anon +
    shmem + active file pages ("held"); its memory.current when memory.stat cannot be read
    ("current"); (None, "") when neither can."""
    try:
        stat = {}
        for line in (level / "memory.stat").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] in ("anon", "shmem", "active_file"):
                stat[parts[0]] = int(parts[1])
        if "anon" in stat:
            return (stat["anon"] + stat.get("shmem", 0) + stat.get("active_file", 0), "held")
    except (OSError, ValueError):
        pass
    try:
        raw = (level / "memory.current").read_text().strip()
    except OSError:
        return None, ""
    return (int(raw), "current") if raw.isdecimal() else (None, "")


def available(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """The system's MemAvailable in bytes; None when /proc does not say."""
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def room(bound: str = "high", *, system: int | None = None,
         cgroup_file: Path = Path("/proc/self/cgroup"), root: Path = CGROUP_ROOT
         ) -> tuple[int | None, str]:
    """(bytes, where) this process may still take (module docstring): the least over its
    cgroup levels with a bound of bound less :func:`held`, and ``system`` (the caller's
    available memory, :func:`available`; None: not a bound). A level whose bound is set but
    whose usage cannot be read bounds at its whole bound. (None, why) when nothing bounds
    it."""
    best: tuple[int, str] | None = None
    if system is not None:
        best = (system, "MemAvailable")
    for rel, level in _levels(cgroup_file, root):
        knobs = ("memory.high", "memory.max") if bound == "high" else ("memory.max",)
        for knob in knobs:
            try:
                raw = (level / knob).read_text().strip()
            except OSError:
                continue
            if not raw.isdigit():
                continue
            amount, basis = held(level)
            left = int(raw) - (amount or 0)
            where = f"{rel}/{knob}" + {"held": " minus held (anon+shmem+active file)",
                                       "current": " minus memory.current"}.get(basis, "")
            if best is None or left < best[0]:
                best = (left, where)
            break   # a High below the max is the one that slows: the max is not needed
    if best is None:
        return None, "no memory.high or memory.max set and no system figure"
    return best
