"""``numbers_check`` (``operating.ops_alarms``, high): the numbers people are shown against the
database (``operating.numbers_check``, ``plx-numbers-check.timer``, nightly; each check in plain
words in ``docs/ops-alarms.md``).

Reads ``<state>/numbers-check/status.json``. A breach when any number differs from its
independent database query (the line names which, the first few), when the run left numbers it
could not read (said, never counted as matching), when the check could not run, or when its
last run is over ``AGE_HOURS`` old. A timer that is enabled and never ran is a breach; no timer
and no status is no check. A partial run (``--only``) never writes the status, so it cannot
clear an alarm.

The daily ops mail carries ``digest_line``: how many of the numbers matched last night.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional

from .ops_health import Check, _check, _parse

NAME = "numbers_check"
LABEL = "Numbers on screen match the database"
TIMER = "plx-numbers-check.timer"
AGE_HOURS = 30.0       # nightly, with the run's own time and a late start
NAMED = 6              # check ids named in the line; the count covers all


def _status(state: Path) -> Optional[Mapping[str, Any]]:
    try:
        value = json.loads((state / "numbers-check" / "status.json").read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _ids(status: Mapping[str, Any], which: str) -> list[str]:
    return [str(r.get("id")) for r in status.get("results") or () if r.get("status") == which]


def numbers_check(state: Path, now: datetime, installed: bool) -> Optional[Check]:
    status = _status(state)
    if status is None:
        if not installed:
            return None
        check = _check(NAME, None, 0, True, "numbers", "installed but has not run: nobody "
                       "checks the numbers people are shown against the database")
        check["level"] = "high"
        return check
    seen = _parse(status.get("checked_at"))
    age = (now - seen).total_seconds() / 3600 if seen else None
    total, bad, unread = (status.get(k) for k in ("total", "mismatch", "unreadable"))
    if age is None or age > AGE_HOURS:
        check = _check(NAME, None, 0, True, "numbers", "the number check last ran " + (
            "never" if age is None else f"{age:.0f} h ago") + f" (target {AGE_HOURS:g} h)")
    elif not status.get("ok") or not all(isinstance(v, int) for v in (total, bad, unread)) \
            or not total:
        check = _check(NAME, None, 0, True, "numbers",
                       f"the number check could not run: {status.get('error') or 'no results'}")
    else:
        wrong, cannot = _ids(status, "mismatch"), _ids(status, "unreadable")
        line = f"{total - bad - unread} of {total} numbers match the database"
        if wrong:
            line += f"; {bad} differ" + (f", the first {NAMED} named" if bad > NAMED else "") \
                + ": " + ", ".join(wrong[:NAMED])
        if cannot:
            line += f"; {unread} could not be read" + (f", the first {NAMED} named" if unread > NAMED else "") \
                + ": " + ", ".join(cannot[:NAMED])
        quality = status.get("record_quality")
        if isinstance(quality, dict) and quality.get("line"):
            line += f"; {quality['line']}"
        check = _check(NAME, bad + unread, 0, bad + unread > 0, "numbers", line)
    check["level"] = "high"
    return check


def digest_line(check: Mapping[str, Any]) -> str:
    """The summary line of the daily ops mail, from this check's own line."""
    return "Numbers: " + str(check.get("detail") or "no result") + "."
