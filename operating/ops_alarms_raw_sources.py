"""``raw_sources_lag_wait`` (``operating.ops_alarms``): a source-systems copy
(``operating.pg.raw_sources``) waiting on the standby's lag reaches a person (A
wait that matters is never journal-only).

While a copy waits because a standby has replayed more than its line behind the primary
(``raw_sources.yield_to_box``), each waiting process keeps a status file
``<state>/raw-sources/lag-wait-<pid>.json`` (when it began, the lag, refreshed every poll) and
removes it when the copy goes on. The check breaches when a live file says a copy has waited
over ``WAIT_MINUTES``; a file not refreshed for ``STALE_MINUTES`` (its process ended) is not a
wait. No file: nothing waits, the check is clear. An unreadable file is a breach (said)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .ops_health import Check, _check

NAME = "raw_sources_lag_wait"
LABEL = "Source-systems copy waiting on the standby"
DIR = "raw-sources"
WAIT_MINUTES = 60.0
STALE_MINUTES = 5.0


def _when(text: str) -> datetime:
    got = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return got if got.tzinfo else got.replace(tzinfo=timezone.utc)


def lag_wait_check(state: Path, now: datetime) -> Optional[Check]:
    folder = Path(state) / DIR
    if not folder.is_dir():
        return None
    worst: Optional[tuple[float, float]] = None
    for path in folder.glob("lag-wait-*.json"):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            since, seen = _when(doc["since"]), _when(doc["seen"])
        except Exception as exc:  # noqa: BLE001 - unreadable: a breach, said
            return _check(NAME, None, WAIT_MINUTES, True, "minutes",
                          f"{path.name} cannot be read: {type(exc).__name__}: {exc}")
        if (now - seen).total_seconds() > STALE_MINUTES * 60:
            continue   # its process ended without clearing it: no copy waits on it
        minutes = (now - since).total_seconds() / 60
        if worst is None or minutes > worst[0]:
            worst = (minutes, float(doc.get("lag_mb") or 0))
    if worst is None:
        return _check(NAME, 0, WAIT_MINUTES, False, "minutes", "no copy is waiting")
    minutes, lag = worst
    if minutes <= WAIT_MINUTES:
        return _check(NAME, round(minutes, 1), WAIT_MINUTES, False, "minutes",
                      f"a copy waits on the standby ({lag:.0f} MB behind)")
    return _check(NAME, round(minutes, 1), WAIT_MINUTES, True, "minutes",
                  f"a source-systems copy has waited {minutes / 60:.1f} h on the standby, "
                  f"{lag:.0f} MB behind the primary: the WAL shipper is not keeping up and "
                  "the copy does not go on until it does")
