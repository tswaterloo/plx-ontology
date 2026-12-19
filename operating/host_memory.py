"""The host's available memory, defined once: the kernel's ``MemAvailable`` plus the ZFS ARC
above its floor.

Why (12-18): since Postgres moved onto ZFS (12-17/18) the ARC holds up to ``zfs_arc_max``
(12 GiB on the box) of file cache that the kernel counts as used, not as cache:
``MemAvailable`` leaves it out although the ARC gives it back on demand (its shrinker, with
``zfs_arc_shrinker_limit`` 0: no limit per call) down to ``c_min``. Measured 12-18 23:5x UTC:
MemAvailable 5.8 GB with the ARC at 12.4 GB of which 10.3 GB above c_min. Every reader of
``MemAvailable`` alone saw the ARC filling as memory lost: the warm switch refused ("3543 MB
available, a second API needs ~8511 MB", 5:20 PM ET) and memory_pressure alarmed.

Without ZFS (no arcstats, e.g. a Spark) it is ``MemAvailable`` as before. An unreadable
``MemAvailable`` is ``None``, never a guess; unreadable arcstats count no ARC (the kernel's own
figure, said in ``parts``).

Stdlib only; runnable as a file (``python3 -I operating/host_memory.py mb``) so the release
script reads the same definition.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

MEMINFO = "/proc/meminfo"
ARCSTATS = "/proc/spl/kstat/zfs/arcstats"


def _meminfo_available(text: str) -> Optional[int]:
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            try:
                return int(line.split()[1]) * 1024
            except (IndexError, ValueError):
                return None
    return None


def arc_reclaimable(text: str) -> Optional[int]:
    """Bytes the ARC holds above its floor (``size - c_min``); None when not stated."""
    got: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] in ("size", "c_min"):
            try:
                got[parts[0]] = int(parts[2])
            except ValueError:
                return None
    if "size" not in got or "c_min" not in got:
        return None
    return max(0, got["size"] - got["c_min"])


def available(meminfo: str, arcstats: Optional[str]) -> tuple[Optional[int], dict[str, object]]:
    """(bytes available, the parts): ``MemAvailable`` + the ARC above its floor."""
    base = _meminfo_available(meminfo)
    arc = arc_reclaimable(arcstats) if arcstats is not None else None
    parts: dict[str, object] = {"mem_available": base, "arc_reclaimable": arc,
                                "arc": "none" if arcstats is None else
                                ("read" if arc is not None else "unreadable")}
    if base is None:
        return None, parts
    return base + (arc or 0), parts


def read(meminfo_path: str = MEMINFO, arcstats_path: str = ARCSTATS
         ) -> tuple[Optional[int], dict[str, object]]:
    meminfo = Path(meminfo_path).read_text()
    try:
        arcstats: Optional[str] = Path(arcstats_path).read_text()
    except FileNotFoundError:
        arcstats = None              # no ZFS here
    except OSError:
        arcstats = ""                # ZFS but unreadable: no ARC counted, said in the parts
    return available(meminfo, arcstats)


def main(argv: list[str]) -> int:
    if not argv or argv[0] != "mb":
        print("usage: host_memory.py mb [MEMINFO [ARCSTATS]]", file=sys.stderr)
        return 2
    got, parts = read(*(argv[1:3] or ()))
    if got is None:
        print(f"host_memory: MemAvailable unreadable ({parts})", file=sys.stderr)
        return 1
    print(got // 1048576)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
