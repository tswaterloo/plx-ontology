"""``delta_step_failed:<step>`` (``operating.ops_alarms``): a whole-store step the delta runs
after its layers in every cycle failed.

The delta's Postgres apply (``operating.pg.ontology_delta.apply_listed``) runs, after the
layers of a cycle, steps of the whole store whose failure leaves the layers applied and the
cycle green: the whole-store link steps (``whole_steps``), the person links
(``person_links``, ``operating.pg.people_scope``), the people directory
(``people_directory``, ``operating.pg.people_directory_scope``) and the sender-party links
(``sender_links``, ``operating.pg.sender_scope``). Each reports
``{"error": ...}`` and keeps its mark, so the next cycle tries again; until one succeeds,
new mail gets no person links (or no Person) and nothing else shows it. The cycle record
(``projection/delta/cycles.jsonl``, ``postgres``) carries each report.

One check per step a recent cycle ran: a breach (high) while the newest cycle that ran it
says it failed, its value the failed runs in a row; recovers when a run succeeds. A step no
cycle in the tail ran is not checked.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from .ops_health import Check, _check

STEPS = ("whole_steps", "person_links", "people_directory", "sender_links")
PREFIX = "delta_step_failed:"
LABEL = "Data refresh step failed"


def delta_step_checks(cycles: Optional[Sequence[Mapping[str, Any]]]) -> list[Check]:
    """The checks of the delta's cycle records (oldest first; None: no delta)."""
    out: list[Check] = []
    for step in STEPS:
        runs = [c["postgres"][step] for c in cycles or ()
                if isinstance(c.get("postgres"), Mapping)
                and isinstance(c["postgres"].get(step), Mapping)]
        if not runs:
            continue
        failed = 0
        for run in reversed(runs):
            if not run.get("error"):
                break
            failed += 1
        error = str(runs[-1].get("error") or "")
        check = _check(PREFIX + step, failed, 0, failed > 0, "runs",
                       f"{step} failed {failed} cycle(s) in a row: {error[:300]}"
                       if failed else "")
        check["level"] = "high"
        out.append(check)
    return out


# ---- records waiting on an object not held yet (``ontology.delta_awaited``) ----------------

AWAITED = "delta_awaited"
AWAITED_LABEL = "Records waiting on a missing object"
# More records than this waiting: a class of references whose objects never come (or a
# source whose objects stopped arriving) is filling the table; each cycle still checks only
# its share (``delta_awaited.CHECK_CAP``), so the alarm comes well before cost does.
AWAITED_RECORDS_MAX = 20_000
AWAITED_GRACE_HOURS = 24   # past the expiry window: waits are not expiring


def awaited_checks(cycles: Optional[Sequence[Mapping[str, Any]]], now: Any) -> list[Check]:
    """``delta_awaited:records`` (breach past ``AWAITED_RECORDS_MAX``) and
    ``delta_awaited:oldest`` (hours; breach when the oldest wait is older than the expiry
    window plus ``AWAITED_GRACE_HOURS``: expiry is not running) from the newest run cycle
    that reported them; the expired waits of that cycle are in the detail. Unknown when
    no cycle in the tail reported them (a delta from before 12-01, or none)."""
    from datetime import datetime
    from ontology.delta_awaited import AWAIT_DAYS
    got = next((c["awaited"] for c in reversed(cycles or ())
                if isinstance(c.get("awaited"), Mapping)), None)
    if got is None:
        return [_check(AWAITED + ":records", None, AWAITED_RECORDS_MAX, None, "records",
                       "no delta cycle in the tail reported its waiting records")]
    records = int(got.get("records") or 0)
    expired = got.get("expired") if isinstance(got.get("expired"), Mapping) else {}
    said = (f"{records} records wait on {got.get('targets')} objects not held yet; "
            f"{got.get('checked', '?')} checked this cycle; expired this cycle: "
            f"{expired.get('records', 0)} records {dict(expired.get('by_type') or {})}")
    out = [_check(AWAITED + ":records", records, AWAITED_RECORDS_MAX,
                  records > AWAITED_RECORDS_MAX, "records", said)]
    oldest, limit = got.get("oldest"), AWAIT_DAYS * 24 + AWAITED_GRACE_HOURS
    if not oldest:
        out.append(_check(AWAITED + ":oldest", 0, limit, False, "h", "nothing waits"))
        return out
    try:
        age = (now - datetime.fromisoformat(str(oldest).replace("Z", "+00:00"))
               ).total_seconds() / 3600
    except (TypeError, ValueError):
        out.append(_check(AWAITED + ":oldest", None, limit, None, "h",
                          f"oldest wait unreadable: {oldest!r}"))
        return out
    out.append(_check(AWAITED + ":oldest", round(age, 1), limit, age > limit, "h",
                      f"oldest wait since {oldest} ({AWAIT_DAYS} d expiry): {said}"))
    return out
