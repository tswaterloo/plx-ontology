"""One disk floor per file system, and the room above it (stdlib only).

The lowest layer that writes to the host's disks holds the table, so the captures
(``integrations``: the SharePoint store, its downloads) and the runtime (``operating``:
``disk_budget``, ``disk_floor``, job admission, the test guard) read the same floors.
``operating.disk_floor`` and ``operating.disk_budget`` re-export these names.

/data's floor is the standby / WAL line (speed specs P3): below it the standby's WAL and
the served database are at risk; one number for every writer there. A mount not listed
has the root disk's floor. ``PLX_DISK_FLOOR_GB_<MOUNT>`` (``_DATA``, ``_ROOT``, ...)
overrides one mount for one host.
"""
from __future__ import annotations

import math
import os
import shutil
from pathlib import Path
from typing import Mapping

FLOOR_GB = 60.0          # /data: the standby / WAL line; the only floor there
GB = 1024 ** 3

# /boot (881 MiB on the box) holds the installed kernels: one kernel set measured 12-13
# (7.0.0-1018-aws: initrd 65.2 MB, vmlinuz 17.0 MB, System.map 10.3 MB, config 0.3 MB) is
# 92.8 MB, and a kernel update writes the new set before the old one is removed, so its floor
# is room for two sets (0.2 GiB). The root disk's 10 GiB would sit above the whole partition.
DISK_FLOOR_GB: dict[str, float] = {"/": 10.0, "/data": FLOOR_GB, "/boot": 0.2}


def floor_gb(environ: Mapping[str, str] = os.environ) -> float:
    """/data's floor in GB (``PLX_DISK_FLOOR_GB_DATA`` or ``FLOOR_GB``); a value that is
    not a finite, non-negative number raises (never a guessed floor)."""
    raw = (environ.get("PLX_DISK_FLOOR_GB_DATA") or "").strip()
    try:
        value = float(raw) if raw else FLOOR_GB
    except ValueError:
        raise RuntimeError(f"PLX_DISK_FLOOR_GB_DATA must be a number of GB, not {raw!r}")
    if not math.isfinite(value) or value < 0:
        raise RuntimeError("PLX_DISK_FLOOR_GB_DATA must be finite and non-negative")
    return value


def mount_of(path: "str | Path") -> str:
    """The mount point holding `path` (its nearest existing ancestor that is a mount)."""
    here = Path(os.path.abspath(path))
    while not here.exists() and here != here.parent:
        here = here.parent
    while not os.path.ismount(here) and here != here.parent:
        here = here.parent
    return str(here)


def mount_floor_bytes(mount: str, environ: Mapping[str, str] = os.environ) -> int:
    """The floor of mount point `mount` (``PLX_DISK_FLOOR_GB_<MOUNT>`` overrides it)."""
    name = "ROOT" if mount == "/" else mount.strip("/").replace("/", "_").upper()
    try:
        gb = float(environ.get(f"PLX_DISK_FLOOR_GB_{name}", ""))
    except ValueError:
        gb = -1.0
    if gb < 0 or not math.isfinite(gb * GB):
        gb = DISK_FLOOR_GB.get(mount, DISK_FLOOR_GB["/"])
    return int(gb * GB)


def disk_floor_bytes(path: "str | Path", environ: Mapping[str, str] = os.environ) -> int:
    """The floor of the file system holding `path`, in bytes."""
    return mount_floor_bytes(mount_of(path), environ)


def room_bytes(path: "str | Path", environ: Mapping[str, str] = os.environ) -> int:
    """Bytes that may still be written on `path`'s file system above its floor (negative
    when it is already under)."""
    where = Path(mount_of(path))
    return int(shutil.disk_usage(where).free - disk_floor_bytes(where, environ))
