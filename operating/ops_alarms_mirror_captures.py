"""``mirror_capture_stalled`` (``operating.ops_alarms``, high): a Portal mirror capture held in
progress too long and no longer advancing.

The delta's scan cursor never passes a capture still in progress (``ontology.delta
.portal_changes``: a capture takes its id when it starts and writes its rows when it ends,
so a later one can end first). A capture that never ends (a crash with nothing to resume
it, a relation that left the catalog) pins the cursor at it: every later scan starts there
and re-reads more rows each cycle, silently. This check says so.

A capture is stalled when it has been in progress (``capture_state``) longer than
``AGE_HOURS`` AND wrote no page for ``IDLE_HOURS`` (its ``finished_at`` moves with every
page it writes). ``AGE_HOURS`` is above the longest capture measured on the box: over the
60,000 captures up to 12-15, the longest took 10.3 h (sage.ap_tcr, 12-12, a full traversal);
3.5 h is a usual long one. ``IDLE_HOURS`` is a stated bound, not a measured one: the mirror
keeps only each capture's last page time, so the longest gap between two pages is not on
record; a capture merging its batches at the end writes no page meanwhile, which is why
the age must be past too.

Reads the mirror file read-only; never writes it. A mirror without capture state (an older
file) has nothing to check: ok, said. An unreadable mirror is unknown, said.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from .ops_health import MIRROR_PATH, Check, _check, _parse, _ro

NAME = "mirror_capture_stalled"
LABEL = "Mirror capture stuck in progress"
AGE_HOURS = 12.0    # above the longest measured capture (10.3 h, sage.ap_tcr, 12-12)
IDLE_HOURS = 2.0    # no page written for this long (stated, see the module doc)
NAMED = 5


def stalled_checks(state: Path, now: datetime, mirror: Optional[Path] = None) -> list[Check]:
    path = mirror or state / MIRROR_PATH
    if not path.is_file():
        return []   # no mirror on this host: nothing to check
    try:
        with _ro(path) as conn:
            has = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND "
                               "name = 'capture_state'").fetchone()
            rows = [] if has is None else conn.execute(
                "SELECT c.capture_id, c.relation, c.started_at, c.finished_at, c.page_count "
                "FROM capture_state s JOIN capture c USING (capture_id) "
                "WHERE s.state = 'in_progress' ORDER BY c.capture_id").fetchall()
    except Exception as exc:  # noqa: BLE001 - said as unknown with the error type, never ok
        check = _check(NAME, None, 0, None, "captures",
                       f"the mirror's captures could not be read ({type(exc).__name__})")
        check["level"] = "high"
        return [check]
    stuck: list[tuple[Any, ...]] = []
    for capture_id, relation, started, last_page, pages in rows:
        began, moved = _parse(started), _parse(last_page)
        if began is None or moved is None:
            stuck.append((capture_id, relation, None, None, pages))   # undatable: said
            continue
        age, idle = now - began, now - moved
        if age > timedelta(hours=AGE_HOURS) and idle > timedelta(hours=IDLE_HOURS):
            stuck.append((capture_id, relation, age, idle, pages))
    if stuck:
        named = "; ".join(
            f"capture {c} {r}" + (f" in progress {a.total_seconds() / 3600:.1f} h, no page for "
                                  f"{i.total_seconds() / 3600:.1f} h ({p} pages)" if a is not None
                                  else " with no readable start or page time")
            for c, r, a, i, p in stuck[:NAMED])
        more = f" (the first {NAMED} of {len(stuck)})" if len(stuck) > NAMED else ""
        detail = (f"{len(stuck)} mirror capture(s) in progress over {AGE_HOURS:g} h and not "
                  f"advancing{more}: {named}. Each holds the data refresh's scan cursor back "
                  "(every scan re-reads from it). See docs/ops-alarms.md: mirror_capture_stalled")
    else:
        detail = (f"{len(rows)} capture(s) in progress, none over {AGE_HOURS:g} h and idle "
                  f"{IDLE_HOURS:g} h")
    check = _check(NAME, len(stuck), 0, bool(stuck), "captures", detail)
    check["level"] = "high"
    return [check]
