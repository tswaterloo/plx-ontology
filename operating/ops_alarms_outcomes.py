"""The outcome checks of scheduled jobs (split from ``operating.ops_alarms`` for size, 12-15):
``ask_canary``, ``exclusion_leak``, and each one expected while its timer is enabled or the
expected-interval table watches it, so a disabled or missing timer never silences them (that
stop is ``timer_not_scheduled``)."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from . import ops_health
from . import ops_alarms_coverage as _coverage
from . import ops_alarms_egress as _egress
from . import ops_alarms_numbers as _numbers
from . import ops_alarms_timers as _timers
from .ops_alarms_holds import _span
from .ops_health import Check, _check, _minutes, targets


CANARY_TIMER = "plx-ask-canary.timer"
LEAK_TIMER = "plx-exclusion-leak.timer"


def _status_file(path: Path) -> Optional[dict[str, Any]]:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def canary_check(state: Path, now: datetime, t: Mapping[str, float], installed: bool
                 ) -> Optional[Check]:
    """``ask_canary``: the live Ask's answer to the host's known question
    (``operating.ask_canary``): a breach when its last two runs failed (wrong, missing,
    over ``ask_canary_seconds``, an error), when it has not run within
    ``ask_canary_age_minutes``, has no question configured, or is installed and never
    ran. None where it is not installed and never ran."""
    bound = t["ask_canary_age_minutes"]
    status = _status_file(state / "ask-canary" / "status.json")
    if status is None:
        if not installed:
            return None
        return _check("ask_canary", None, bound, True, "runs",
                      "installed but has not run: the live Ask is not being checked")
    runs = [r for r in status.get("runs") or () if isinstance(r, dict)]
    age = _minutes(now, ops_health._parse(status.get("checked_at")))
    if age is None or age > bound:
        return _check("ask_canary", None, bound, True, "runs",
                      "last ran " + ("never" if age is None else f"{_span(age)} ago")
                      + f" (every 20 min; target {_span(bound)})")
    if not status.get("configured"):
        return _check("ask_canary", None, bound, True, "runs",
                      "no canary question configured (/etc/plx/ask-canary.json)")
    last = runs[:3]
    failed = sum(1 for r in last if not r.get("ok"))
    newest = last[0] if last else {}
    if newest.get("skipped") or str(newest.get("verdict") or "").startswith("skipped:"):
        check = _check("ask_canary", 0, 2, False, "runs",
                       f"skipped in Entra SSO mode ({newest.get('verdict', 'skipped')}; "
                       "dev-login disabled)")
        check["level"] = "high"
        return check
    cost = (f"{newest.get('seconds')} s"
            + (", model answered" if newest.get("model") else ", no model step"))
    breach = len(last) >= 2 and not last[0].get("ok") and not last[1].get("ok")
    check = _check("ask_canary", failed, 2, breach, "runs",
                   f"last answer {newest.get('verdict', 'none')} ({cost}); "
                   f"{failed} of the last {len(last)} runs failed")
    check["level"] = "high"
    return check


LEAK_LABELS = (("business_rows_not_owners", "business rows of the people set not the owner's"),
               ("comms_rows_unflagged", "mail and chat rows of the people set unflagged"),
               ("mailbox_versions", "records of an excluded mailbox outside the people set"),
               ("calendar_versions", "records of an excluded person's own calendar "
                                     "outside the people set"))


def leak_check(state: Path, now: datetime, t: Mapping[str, float], installed: bool
               ) -> Optional[Check]:
    """``exclusion_leak`` (critical): anything of an excluded person's still served or in
    the search index (``operating.exclusion_leak``, hourly), counts only. A breach on
    more than 0, a scan that could not run (fails closed), one older than
    ``exclusion_leak_age_hours``, or one installed that never ran."""
    bound = t["exclusion_leak_age_hours"]
    status = _status_file(state / "exclusion-leak" / "status.json")
    if status is None:
        if not installed:
            return None
        check = _check("exclusion_leak", None, 0, True, "rows",
                       "installed but has not run: nobody checks the exclusion held")
    else:
        age = _minutes(now, ops_health._parse(status.get("checked_at")))
        served = status.get("served") or {}
        total = status.get("served_total")
        if age is None or age > bound * 60:
            check = _check("exclusion_leak", None, 0, True, "rows",
                           "the leak scan last ran "
                           + ("never" if age is None else f"{_span(age)} ago")
                           + f" (target {bound:g} h)")
        elif not status.get("ok") or not isinstance(total, int):
            check = _check("exclusion_leak", None, 0, True, "rows",
                           f"the leak scan could not run: {status.get('error') or 'no counts'}")
        else:
            parts = [f"{served[k]:,} {label}" for k, label in LEAK_LABELS
                     if isinstance(served.get(k), int) and served[k] > 0]
            check = _check("exclusion_leak", total, 0, total > 0, "rows",
                           "served to others: " + "; ".join(parts) if parts else
                           f"nothing of the {status.get('excluded_people', 0)} excluded "
                           "people served to anyone but the owner")
    check["level"] = "critical"
    return check


def _timer_enabled(units: Optional[Sequence[Mapping[str, str]]], name: str,
                   environ: Mapping[str, str] = os.environ) -> bool:
    """Its outcome is expected: the timer is enabled, or the box's expected-interval table
    watches it (a disabled or missing timer no longer silences its outcome check; that
    stop is ``timer_not_scheduled``). An unreadable table counts as expected."""
    return any(u.get("Id") == name and u.get("UnitFileState") == "enabled"
               for u in units or ()) or _timers.expected(name, environ)


def expected_outcome_checks(state: Path, now: datetime, environ: Mapping[str, str],
                            units: Optional[Sequence[Mapping[str, str]]],
                            t: Optional[Mapping[str, float]] = None) -> list[Check]:
    """The outcome checks of scheduled jobs, each expected while its timer is (above)."""
    t = t or targets(environ)
    on = lambda name: _timer_enabled(units, name, environ)  # noqa: E731
    found = (canary_check(state, now, t, on(CANARY_TIMER)), leak_check(state, now, t, on(LEAK_TIMER)),
             _coverage.coverage_check(state, now, on(_coverage.TIMER)),
             _numbers.numbers_check(state, now, on(_numbers.TIMER)),
             _egress.egress_check(state, now, on(_egress.TIMER)))
    return [c for c in found if c is not None]
