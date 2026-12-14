"""What the reliability page counts as broken: one incident per failing job, quality scores apart.

The alarm engine (``operating.ops_alarms``) keeps one incident per check, so one failing job
showed as two or three red lines (``unit:plx-suite.service`` and
``timer_late:box:system:plx-suite.timer``; on a Spark ``unit_failed:sb4ec:system:x.service``
and ``timer_late:sb4ec:system:x.timer``), and goal scores (Ask answers right 9 of 15, numbers
on screen 49 of 64) sat in the same list as broken jobs, so the list could never reach zero
(12-13: 30-85 open since 11-24). This reads the pass's
status and returns, for the page, the nav dot and the feeds:

* ``open``: only broken things. A job's incidents (its service, its timer, a check the job
  produces: ``JOB_CHECKS``) are one incident, the worst level, the first ``opened_at``,
  under the key of its service failure when there is one; the others ride along in
  ``also`` (key, level, line, opened_at), never dropped.
* ``quality``: open incidents of the checks in ``QUALITY_CHECKS`` whose last pass measured a
  value below target (``is_measured_score``; scores improve by product work, not by fixing a
  job): still listed with their line, value and target, not counted as broken. The same
  check reporting that it could not run, has not run or cannot be read stays broken.

An incident whose key this module does not know stays in ``open`` as it is: an unknown
check is broken until it is classified (fail closed). The engine's state, history and mail
are untouched; only what the readers are shown is grouped.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional

# Checks that score the product against a target (a goal, improved by product work), each
# with what it measures. A check is here only when its breach means "the score is below
# its target", never "a job stopped": a stopped producer shows as that job's unit alarm.
QUALITY_CHECKS: dict[str, str] = {
    "numbers_check": "numbers on screen that match the database",
    "quality_watch": "nightly Ask, Needs-you and page scores",
    "source_coverage": "each record kind's share of its usual count",
    "zero_defaults": "columns whose zeros have no decision",
    "invoice_lines_reconcile": "invoice lines that add up to their invoice",
    "autopilot_reply_latency": "time from a message to its prepared reply",
}

# A check produced by one job, keyed by prefix: (host, scope, job stem). Only checks whose
# breach is that job being behind (its output is late), so they are the same failure.
JOB_CHECKS: tuple[tuple[str, tuple[str, str, str]], ...] = (
    ("view_behind:", ("box", "system", "plx-business-views")),
)

LEVELS = ("info", "warning", "high", "critical")
_UNIT_SUFFIX = re.compile(r"\.(service|timer)$")
_SERVICE_FIRST = ("unit:", "unit_failed:")


def job_of(key: str) -> Optional[tuple[str, str, str]]:
    """(host, scope, unit stem) of a job incident key; None for any other key."""
    k = str(key or "")
    for prefix, job in JOB_CHECKS:
        if k.startswith(prefix):
            return job
    if k.startswith("unit:"):
        rest = k[len("unit:"):]
        scope, name = ("user", rest[len("user:"):]) if rest.startswith("user:") else ("system", rest)
        host = "box"
    elif k.startswith(("unit_failed:", "timer_late:", "timer_skipped:")):
        parts = k.split(":", 3)
        if len(parts) != 4:
            return None
        _, host, scope, name = parts
    else:
        return None
    if not name or not _UNIT_SUFFIX.search(name):
        return None
    return host, scope, _UNIT_SUFFIX.sub("", name)


def is_measured_score(key: Any, checks: Mapping[Any, Mapping[str, Any]]) -> bool:
    """A quality check whose last pass measured a number below its target. The same checks
    also say they could not run, have not run or cannot be read (their value is then None:
    ops_alarms_numbers / _watch / _coverage / _invoices): that is a broken job, never a score,
    and so is a check this pass did not report at all."""
    if key not in QUALITY_CHECKS:
        return False
    check = checks.get(key)
    if not check or check.get("state") != "breach":
        return False
    value = check.get("value")
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _rank(level: Any) -> int:
    return LEVELS.index(level) if level in LEVELS else -1


def apply(status: dict[str, Any]) -> dict[str, Any]:
    """``status`` with ``open`` reduced to broken things, one per job, and ``quality``."""
    incidents = list(status.get("open") or [])
    checks = {c.get("name"): c for c in status.get("checks") or [] if isinstance(c, Mapping)}
    quality = [i for i in incidents if is_measured_score(i.get("key"), checks)]
    for i in quality:
        i.setdefault("measures", QUALITY_CHECKS[i["key"]])
    scored = {id(i) for i in quality}
    rest = [i for i in incidents if id(i) not in scored]
    groups: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    order: list[Any] = []
    for i in rest:
        job = job_of(i.get("key", ""))
        if job is None:
            order.append(i)
            continue
        if job not in groups:
            groups[job] = []
            order.append(job)
        groups[job].append(i)
    out: list[dict[str, Any]] = []
    for item in order:
        if not isinstance(item, tuple):
            out.append(item)
            continue
        members = groups[item]
        if len(members) == 1:
            out.append(members[0])
            continue
        # the service's failure names the job; else the worst; ties keep the engine's order
        lead = max(members, key=lambda i: (str(i.get("key", "")).startswith(_SERVICE_FIRST),
                                           _rank(i.get("level"))))
        worst = max(members, key=lambda i: _rank(i.get("level")))
        merged = dict(lead)
        if _rank(worst.get("level")) > _rank(lead.get("level")):
            merged["level"] = worst.get("level")
        opened = [str(i.get("opened_at")) for i in members if i.get("opened_at")]
        if opened:
            merged["opened_at"] = min(opened)
        merged["job"] = {"host": item[0], "scope": item[1], "unit": item[2]}
        merged["also"] = [{k: i.get(k) for k in ("key", "level", "line", "opened_at")}
                          for i in members if i is not lead]
        out.append(merged)
    status["open"] = out
    status["quality"] = quality
    return status
