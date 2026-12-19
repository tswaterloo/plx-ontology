"""One disk floor per file system (stdlib only; the table is ``integrations.disk_line``'s,
re-exported here with the ZFS pool floors).

Job admission (``operating.jobq``), the test cluster guard (``tools/testslot.py``) and
``operating.ops_health`` (which re-exports these names) read this table; it is a leaf so a
test runner that reads the floor does not import the health checks and everything behind them.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Mapping

# One disk floor per file system (perm-box-1114; Fable audit 11-14 item 8): no job's
# declared peak may take a mount below it. Job admission (operating.jobq), the capture
# backup (a copy of this table in deploy/backup/capture_backup.py, which runs alone from
# /usr/local/lib/plx: a test keeps them equal), the test cluster guard (tools/testslot.py)
# and the captures' stores (integrations.capture_sharepoint) all read this one table, held
# in integrations.disk_line (the lowest layer that writes) and re-exported here.
from integrations.disk_line import (  # noqa: E402,F401
    DISK_FLOOR_GB, disk_floor_bytes, mount_floor_bytes, mount_of)

# A ZFS pool's floor is a share of the pool, not a fixed size: ZFS allocation slows sharply
# once a pool is ~80% full (the ZFS plan record, "ZFS needs 20%
# free"), and the pool grows when its vdev does (the plan's step 6 takes it from a 600 GB
# file to the whole /data disk), so a fixed number would be wrong after that step.
# ``PLX_DISK_FLOOR_GB_ZFS_<POOL>`` overrides one pool.
ZFS_FREE_SHARE = 0.20


def zfs_floor_bytes(pool: str, pool_size: int, environ: Mapping[str, str] = os.environ) -> int:
    """The floor of ZFS pool `pool` of `pool_size` bytes: ``ZFS_FREE_SHARE`` of it."""
    try:
        gb = float(environ.get(f"PLX_DISK_FLOOR_GB_ZFS_{pool.upper()}", ""))
    except ValueError:
        gb = -1.0
    if gb < 0 or not math.isfinite(gb * 1024 ** 3):
        return int(pool_size * ZFS_FREE_SHARE)
    return int(gb * 1024 ** 3)
