"""``numbers_check`` (``operating.ops_alarms``, high): the numbers people are shown against the
database (``operating.numbers_check``, ``plx-numbers-check.timer``, nightly; each check in plain
words in ``docs/ops-alarms.md``).

Reads ``<state>/numbers-check/status.json``. A breach when any number differs from its
independent database query (the line names which, the first few), when the run left numbers it
could not read (said, never counted as matching), when the check could not run, when its last
run is over ``AGE_HOURS`` old, or when the share of orders that state a total and lines that
disagree is higher than at the record-quality check's last run of an earlier day (a count that
rises with the table, a standing share, a fall and a first run are information in the line); the same
for each cause of a Sage item whose stock history does not add up to its on hand (``disagreements``,
which the numbers check counts and tracks). A timer that is
enabled and never ran is a breach; no timer and no status is no check. A partial run (``--only``) never writes the status, so it cannot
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
    """The last run's status; None only when no run wrote one. A file that exists but cannot
    be read is said as such (12-10: an unreadable file read as "has not run")."""
    try:
        value = json.loads((state / "numbers-check" / "status.json").read_text())
    except FileNotFoundError:
        return None
    except OSError as exc:
        return {"unreadable_status": type(exc).__name__}
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _ids(status: Mapping[str, Any], which: str) -> list[str]:
    return [str(r.get("id")) for r in status.get("results") or () if r.get("status") == which]


def disagreement_worse(quality: Any) -> int:
    """How many kinds have a higher share of orders that state a total and lines that disagree
    than at the last record-quality run of an earlier day (``record_quality``
    ``disagreements[kind].share_change``, in points). A real worsening, a breach like a
    differing number. A count that rises with the table is not one (said in the line), nor
    are a fall, a first run and a view not yet rebuilt (no change to read)."""
    found = (quality or {}).get("disagreements") if isinstance(quality, dict) else None
    return sum(1 for d in (found or {}).values() if isinstance(d, dict)
               and isinstance(d.get("share_change"), (int, float))
               and not isinstance(d["share_change"], bool) and d["share_change"] > 0)


def standing_line(status: Mapping[str, Any]) -> str:
    """The checks' standing disagreements in words, with each one's change since the last
    earlier day: information, said every night, a breach only when its share rose."""
    found = status.get("disagreements")
    return "; ".join(
        f"{d['count']} of {d['of']} {d.get('noun', 'record')}s: {d.get('says', kind)}" + (
            "" if d.get("share_change") is None else f" ({d['share_change']:+.1f} points)")
        for kind, d in sorted((found if isinstance(found, dict) else {}).items())
        if isinstance(d, dict) and d.get("count"))


def numbers_check(state: Path, now: datetime, installed: bool) -> Optional[Check]:
    status = _status(state)
    if status is None:
        if not installed:
            return None
        check = _check(NAME, None, 0, True, "numbers", "installed but has not run: nobody "
                       "checks the numbers people are shown against the database")
        check["level"] = "high"
        return check
    if status.get("unreadable_status"):
        check = _check(NAME, None, 0, True, "numbers", "the number check's status cannot be "
                       f"read here ({status['unreadable_status']}): its result is not known")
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
        # a retired check is said with its reason, never silently gone; a check's notes too
        for r in status.get("results") or ():
            if r.get("status") == "retired":
                line += f"; {r.get('id')} {r.get('detail')}"
        for note in status.get("notes") or ():
            line += f"; {note}"
        quality = status.get("record_quality")
        if isinstance(quality, dict) and quality.get("line"):
            line += f"; {quality['line']}"
        # the record pages' disagreeing orders and the checks' own standing disagreements (stock
        # history that does not add up, by cause): a rising share of either is a breach
        worse = disagreement_worse(quality) + disagreement_worse(status)
        said = standing_line(status)
        if said:
            line += f"; {said}"
        check = _check(NAME, bad + unread + worse, 0, bad + unread + worse > 0, "numbers", line)
    check["level"] = "high"
    return check


def digest_line(check: Mapping[str, Any]) -> str:
    """The summary line of the daily ops mail, from this check's own line."""
    return "Numbers: " + str(check.get("detail") or "no result") + "."
