"""Long unknowns (12-15): a check that cannot judge neither opens nor closes an incident, so
a dead source could sit ``unknown`` for weeks unseen (``capture_newest:transcripts``: no
record in 42 days, unknown since). ``<check>:unknown_too_long`` (high) opens once a check has
been unknown longer than its bound: ``BOUNDS`` (first matching name prefix), else
``DEFAULT_HOURS``. ``unknown_since`` per check is held in the alarm state (``HELD_KEY``); it
is cleared when the check judges again and forgotten after ``FORGET_DAYS`` of absence.

A check that says when it can first judge (``judged_from``: the history its rule needs, e.g.
``capture_newest`` of a source captured for under two weeks) is unknown by design until
then: its bound counts from that time, and its line says so. A check unknown for any other
reason (a store that cannot be read, no record at all) says no such time and keeps the bound
from when it became unknown.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping, Optional, Sequence

from .ops_health import Check, _check

HELD_KEY = "unknown_since"
SUFFIX = ":unknown_too_long"
DEFAULT_HOURS = 24.0
FORGET_DAYS = 7
# name prefix -> (hours or None for never, why). None only for checks that are unknown by
# design (they report, never judge); everything else gets a bound.
BOUNDS: tuple[tuple[str, Optional[float], str], ...] = (
    ("capture_completeness", None,
     "says which sources give no count of their own; never a breach itself (row 19)"),
    ("delta_apply_cost", None,
     "has its own unknown clock: delta_apply_cost_unknown_days, raised as a warning there"),
    ("units_seen:", None,
     "a reading marker; what it covers alarms as units_unread / spark_unreachable"),
    ("disk_capacity:", 8 * 24.0,
     "needs 7 daily lows before it can judge: unknown for the first week by design"),
    ("ask_first_words", 72.0,
     "judges only with 8 questions in the window: a quiet weekend leaves it unknown"),
    ("api_route_speed", 72.0,
     "judges only with enough page reads in the window: a quiet weekend leaves it unknown"),
)


def bound(name: str) -> tuple[Optional[float], str]:
    for prefix, hours, why in BOUNDS:
        if name.startswith(prefix):
            return hours, why
    return DEFAULT_HOURS, "default"


def _parse(text: Any) -> Optional[datetime]:
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _track(held: dict[str, Any], checks: Sequence[Mapping[str, Any]], now: datetime
           ) -> dict[str, dict[str, str]]:
    since: dict[str, dict[str, str]] = held.setdefault(HELD_KEY, {})
    stamp = now.isoformat()
    for c in checks:
        name = c.get("name")
        if not isinstance(name, str) or name.endswith(SUFFIX):
            continue
        if c.get("state") == "unknown":
            entry = since.setdefault(name, {"since": stamp})
            entry["seen"] = stamp
        elif c.get("state") in ("ok", "breach"):
            since.pop(name, None)
    forget = now - timedelta(days=FORGET_DAYS)
    for name in [n for n, e in since.items() if (_parse(e.get("seen")) or now) < forget]:
        since.pop(name)
    return since


def long_unknowns(held: Optional[dict[str, Any]], checks: Sequence[Mapping[str, Any]],
                  now: datetime) -> list[Check]:
    """One ``<check>:unknown_too_long`` per check unknown this pass (a breach past its
    bound); updates ``held[HELD_KEY]`` in place."""
    since = _track(held if held is not None else {}, checks, now)
    present = {c.get("name") for c in checks if c.get("state") == "unknown"}
    out: list[Check] = []
    for name in sorted(n for n in since if n in present):
        hours, why = bound(name)
        if hours is None:
            continue
        began = _parse(since[name].get("since")) or now
        age = (now - began).total_seconds() / 3600
        check = next((c for c in checks if c.get("name") == name), {})
        detail = str(check.get("detail") or "")
        # unknown by design until the check's own ``judged_from``: the bound counts from then
        start = _parse(check.get("judged_from"))
        limit = hours + max(0.0, (start - began).total_seconds() / 3600) if start else hours
        found = _check(name + SUFFIX, round(age, 2), round(limit, 2), age > limit, "h",
                       f"{name} could not judge for {age:.1f} h (bound {hours:g} h"
                       + ("" if why == "default" else f": {why}")
                       + (f", counted from {check.get('judged_from')}, when its history is "
                          "long enough to judge" if start and start > began else "") + ")"
                       + (f"; last said: {detail[:200]}" if detail else ""))
        found["level"] = "high"
        out.append(found)
    return out


def pending_unknowns(held: Mapping[str, Any], checks: Sequence[Mapping[str, Any]],
                     now: datetime) -> list[tuple[str, float, float]]:
    """(name, hours unknown, bound) of every bounded unknown check (for the dry run)."""
    since = held.get(HELD_KEY) or {}
    out = []
    for c in checks:
        name = c.get("name")
        if c.get("state") != "unknown" or not isinstance(name, str):
            continue
        hours, _ = bound(name)
        if hours is None:
            continue
        began = _parse((since.get(name) or {}).get("since")) or now
        out.append((name, (now - began).total_seconds() / 3600, hours))
    return sorted(set(out))
