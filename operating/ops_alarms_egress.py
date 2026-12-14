"""``egress_pace`` (``operating.ops_alarms``): the box's AWS egress in dollars a day.

Reads ``<state>/egress/status.json``, written every minute by the host's meter
(deploy/ops/egress/egress_meter.py, ``plx-egress-meter.timer``). A breach (high) when the
15-minute pace is over the meter's alarm line (``alarm``: $5/day by default,
deploy/spark/egress_budget.json); critical when the kill switch stopped something (the line
says what) in the last hour, or when the meter has not reported for ``AGE_MINUTES`` while
its timer is enabled (nobody is watching the bill). No timer and no status is no check.
The line names the top senders, each with its $/day.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional

from .ops_health import Check, _check

NAME = "egress_pace"
LABEL = "AWS egress cost"
TIMER = "plx-egress-meter.timer"
AGE_MINUTES = 20.0


def _status(state: Path) -> Optional[Mapping[str, Any]]:
    try:
        value = json.loads((state / "egress" / "status.json").read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def egress_check(state: Path, now: datetime, installed: bool) -> Optional[Check]:
    status = _status(state)
    if status is None:
        if not installed:
            return None
        check = _check(NAME, None, 0, True, "usd_day",
                       "the egress meter is installed but has not reported: nobody watches the AWS bill")
        check["level"] = "critical"
        return check
    at = status.get("checked_at")
    age = (now.timestamp() - float(at)) / 60 if isinstance(at, (int, float)) else None
    if age is None or age > AGE_MINUTES:
        check = _check(NAME, None, 0, True, "usd_day", "the egress meter last reported "
                       + ("never" if age is None else f"{age:.0f} min ago")
                       + f" (every minute; target {AGE_MINUTES:g} min)")
        check["level"] = "critical"
        return check
    # the pace the alarm judges: without the nightly jobs held to their own day budget
    # (``day_judged``; a meter before 12-10 reports only the whole pace)
    paced = "pace_15m_paced" in status
    pace = status.get("pace_15m_paced") if paced else status.get("pace_15m")
    top = ", ".join(f"{u.get('unit')} ${u.get('usd_day')}/day" for u in (status.get("units") or [])[:3])
    recent = [s for s in status.get("stopped_log") or ()
              if isinstance(s, dict) and now.timestamp() - float(s.get("at") or 0) < 3600]
    line = (f"box egress ${pace}/day over the last 15 min"
            + (f" without the nightly jobs held to their own day budget (${status.get('pace_15m')}/day"
               " with them)" if paced else "")
            + f" (${status.get('pace_60m')}/day over the hour); top: {top or 'none'}")
    judged = [j for j in status.get("day_judged") or () if isinstance(j, dict)]
    if judged:
        line += "; held to their day budget: " + "; ".join(
            f"{j.get('unit')} {j.get('gb_day')} of {j.get('budget_gb_day')} GB/day" for j in judged)
    if status.get("over_budget"):
        line += "; over budget or unlisted: " + "; ".join(status["over_budget"][:4])
    if recent:
        line += "; kill switch stopped: " + "; ".join("; ".join(s.get("what") or ()) for s in recent)
    check = _check(NAME, pace, float(status.get("alarm_usd_per_day") or 5.0), bool(status.get("alarm")) or bool(recent), "usd_day", line)
    check["level"] = "critical" if recent else "high"
    return check
