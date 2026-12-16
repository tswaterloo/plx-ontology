"""``capture_current:sharepoint``: every SharePoint library brought current, read per library.

The source's newest record (``capture_newest:sharepoint``) cannot see one library stall: from
12-01 to 12-15 224 of 225 complete libraries followed no change feed while a few others (a
Mission Control library, first walks re-recording old files) stored versions every day, so the
newest record stayed hours old and nothing alarmed. This check reads each library's own
position (``capture_sharepoint.library_currency``, the one definition):

* a library that completed a full walk is behind when the moment up to which it holds every
  change its drive's feed listed is older than ``capture_current_sharepoint_hours`` (wall
  clock: the feed is read whatever the day), or unknown;
* a library whose refresh is open follows its feed only under the folders the refresh listed
  again: behind when the refresh has been open over ``capture_refresh_open_sharepoint_hours``;
* a library that never completed a full walk is behind when its first version (or its open
  walk) is older than ``capture_first_walk_sharepoint_hours``: it has no current copy at all;
* a library with a terminal reason (not visible, refused) is counted and named, never
  judged here (its own gap reports it).

The feed's own activity is not read (no Graph call from an alarm): a position older than the
bound means the capture did not look, which is a breach whether or not anything changed.
Unreadable store: unknown, said. Counts and library names only, never a path or a file.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

NAME = "capture_current:sharepoint"
LABEL = "SharePoint libraries brought current"


def _parse(stamp: Any) -> Optional[datetime]:
    try:
        got = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return got if got.tzinfo else got.replace(tzinfo=timezone.utc)


def _name(row: Mapping[str, Any]) -> str:
    if row.get("personal"):
        return "a OneDrive"
    if row.get("site") or row.get("library"):
        return f"{row.get('site') or '?'}/{row.get('library') or '?'}"
    return "a named folder"


def _age(now: datetime, stamp: Any) -> Optional[float]:
    when = _parse(stamp)
    return None if when is None else max(0.0, (now - when).total_seconds() / 3600)


def _span(hours: float) -> str:
    return f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} d"


def check(state: Path, now: datetime, t: Mapping[str, float]) -> dict[str, Any]:
    """The one check: value = libraries behind, target 0."""
    from integrations import capture_sharepoint as cs
    from .ops_health import _check
    current_h = float(t["capture_current_sharepoint_hours"])
    first_h = float(t["capture_first_walk_sharepoint_hours"])
    refresh_h = float(t["capture_refresh_open_sharepoint_hours"])
    rows = cs.library_currency(state)
    if rows is None:
        found = _check(NAME, None, 0, None, "libraries",
                       "sharepoint: the capture store is missing or unreadable")
        found["level"] = "high"
        return found
    behind: list[tuple[float, str]] = []
    never: list[tuple[float, str]] = []
    refreshing: list[tuple[float, str]] = []
    terminal = 0
    for row in rows:
        if row["terminal"]:
            terminal += 1
            continue
        if row["walked_at"] is not None and (row["open_walk"] or {}).get("refresh"):
            # its refresh is open: it follows its feed under the folders the refresh listed
            # again, the rest waits for the refresh to reach it
            age = _age(now, row["open_walk"]["started_at"])
            if age is None or age > refresh_h:
                refreshing.append((float("inf") if age is None else age, _name(row)))
        elif row["walked_at"] is not None:
            age = _age(now, row["current_at"])
            if age is None or age > current_h:
                behind.append((float("inf") if age is None else age, _name(row)))
        else:
            age = _age(now, row["first_seen"])
            if age is not None and age > first_h:
                never.append((age, _name(row)))
    parts = [f"{len(rows) - terminal - len(behind) - len(never) - len(refreshing)} of "
             f"{len(rows) - terminal} libraries current within {current_h:g} h"]
    if behind:
        behind.sort(reverse=True)
        oldest = behind[0]
        parts.append(f"{len(behind)} behind (oldest {oldest[1]}: "
                     + ("no feed position" if oldest[0] == float("inf")
                        else _span(oldest[0])) + ")")
    if never:
        never.sort(reverse=True)
        parts.append(f"{len(never)} never complete after {first_h:g} h "
                     f"(oldest {never[0][1]}: first seen {_span(never[0][0])} ago)")
    if refreshing:
        refreshing.sort(reverse=True)
        parts.append(f"{len(refreshing)} with a refresh open over {refresh_h:g} h (oldest "
                     f"{refreshing[0][1]}: {_span(refreshing[0][0])})")
    if terminal:
        parts.append(f"{terminal} not readable (their own gap)")
    bad = len(behind) + len(never) + len(refreshing)
    found = _check(NAME, bad, 0, bad > 0, "libraries", "sharepoint: " + "; ".join(parts))
    found["level"] = "high"
    return found
