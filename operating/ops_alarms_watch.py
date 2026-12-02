"""``quality_watch`` (``operating.ops_alarms``, high): the nightly quality watch (``evals.watch``,
``plx-quality-watch.timer``): the Ask's score on its rotating question bank and its held-out
slice, Needs-you precision and recall per pilot person, and the feature census.

Reads ``<state>/quality-watch/status.json``. A breach when a score fell past its night-to-night
limit (``regressions``: the metric, tonight, the baseline), when a part could not run (its
status and reason), or when the last run is over ``AGE_HOURS`` old. A timer that is enabled and
never ran is a breach; no timer and no status is no check.

The daily ops mail carries ``digest_line``: last night's scores and what the judging cost.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional

from .ops_health import Check, _check, _parse

NAME = "quality_watch"
LABEL = "Nightly quality watch (Ask bank, Needs you, feature census)"
TIMER = "plx-quality-watch.timer"
AGE_HOURS = 30.0
NAMED = 4


def _status(state: Path) -> Optional[Mapping[str, Any]]:
    try:
        value = json.loads((state / "quality-watch" / "status.json").read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def quality_check(state: Path, now: datetime, installed: bool) -> Optional[Check]:
    status = _status(state)
    if status is None:
        if not installed:
            return None
        check = _check(NAME, None, 0, True, "quality", "installed but has not run: nobody scores the Ask, "
                       "Needs you or the app's features at night")
        check["level"] = "high"
        return check
    seen = _parse(status.get("checked_at"))
    age = (now - seen).total_seconds() / 3600 if seen else None
    parts = status.get("parts") if isinstance(status.get("parts"), dict) else {}
    down = [f"{k}: {v.get('status')} ({v.get('reason') or 'no reason'})" for k, v in parts.items()
            if isinstance(v, dict) and v.get("status") not in ("ok", "skipped")]
    regs = [r for r in status.get("regressions") or () if isinstance(r, dict) and not r.get("unmeasured")]
    if age is None or age > AGE_HOURS:
        check = _check(NAME, None, 0, True, "quality", "the quality watch last ran " + (
            "never" if age is None else f"{age:.0f} h ago") + f" (target {AGE_HOURS:g} h)")
    elif not parts:
        check = _check(NAME, None, 0, True, "quality", f"the quality watch could not run: {status.get('error') or 'no parts'}")
    else:
        line = str(status.get("line") or "")
        if regs:
            from operating.prose_style import some_of
            fell = [f"{r['metric']} {r['tonight']} s (over {r['over']:g} s)" if "over" in r
                    else f"{r['metric']} {r['tonight']} (was {r['baseline']})" for r in regs]
            line += "; fell: " + some_of(fell, NAMED)
        if down:
            line += "; did not run: " + ", ".join(down[:NAMED])
        check = _check(NAME, len(regs) + len(down), 0, bool(regs or down), "quality", line or "ran")
    check["level"] = "high"
    return check


def digest_line(check: Mapping[str, Any]) -> str:
    return "Quality watch: " + str(check.get("detail") or "no result") + "."
