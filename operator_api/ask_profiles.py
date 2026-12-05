"""Result-profile metadata for plx.sql and plx.search results (moved out of simple_ask.py)."""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence

_ISO_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})\b")


def _sql_profile(result: Mapping[str, Any], rows_shown: int, records: int,
                 views: Sequence[str]) -> dict[str, Any]:
    """Extract structured result profile metadata (GG2) from a ``plx.sql`` or Insight result."""
    prof = result.get("profile") if isinstance(result.get("profile"), Mapping) else {}
    rows_read = int(prof["rows"]) if isinstance(prof.get("rows"), int) else records
    exact = bool(prof.get("exact", not result.get("truncated")))
    consulted = [str(v) for v in views if str(v).strip()]
    if not consulted:
        consulted = [str(s) for s in result.get("sources") or () if str(s).strip()]

    # Earliest and latest dates across date columns in the host profile
    dates: list[str] = []
    raw_cols = prof.get("columns")
    col_infos = (
        raw_cols.values() if isinstance(raw_cols, Mapping)
        else raw_cols if isinstance(raw_cols, (list, tuple))
        else ()
    )
    for col_info in col_infos:
        if not isinstance(col_info, Mapping):
            continue
        for bound in ("min", "max"):
            val = col_info.get(bound)
            if isinstance(val, str):
                m = _ISO_DATE_PREFIX.match(val.strip())
                if m:
                    dates.append(m.group(1))
    time_range: Optional[str] = None
    if dates:
        lo, hi = min(dates), max(dates)
        time_range = lo if lo == hi else f"{lo} to {hi}"

    notes: list[str] = []
    if not exact:
        raw_note = str(prof.get("note") or "").replace("\u2014", ":").strip()
        notes.append(raw_note or "Only the first rows were profiled; full row count was not available.")
    elif result.get("truncated") or rows_shown < rows_read:
        notes.append(f"Showing {rows_shown:,} of {rows_read:,} rows.")

    return {
        "rows_read": max(rows_read, rows_shown),
        "rows_shown": rows_shown,
        "exact": exact,
        "time_range": time_range,
        "views": consulted,
        "coverage_note": " ".join(notes) if notes else None,
    }


def _search_profile(result: Mapping[str, Any], rows_shown: int) -> dict[str, Any]:
    """Extract structured result profile and coverage metadata (GG2) from a ``plx.search`` result."""
    cov = result.get("coverage") if isinstance(result.get("coverage"), Mapping) else {}
    done = result.get("completeness") if isinstance(result.get("completeness"), Mapping) else {}
    searched = result.get("searched") if isinstance(result.get("searched"), Mapping) else {}

    matched = cov.get("matched") if isinstance(cov.get("matched"), int) else None
    rows_read = matched if matched is not None else rows_shown
    exact = matched is not None and not done.get("truncated") and not done.get("next_cursor")

    raw_sources = cov.get("sources") or searched.get("sources") or ()
    consulted = [str(s) for s in raw_sources if str(s).strip()]

    since = str(cov.get("since") or searched.get("since") or "").strip()
    until = str(cov.get("until") or searched.get("until") or "").strip()
    if since and until:
        time_range: Optional[str] = f"{since} to {until}"
    elif since:
        time_range = f"since {since}"
    elif until:
        time_range = f"until {until}"
    else:
        time_range = None

    notes: list[str] = []
    if matched is None and (done.get("next_cursor") or done.get("truncated")):
        notes.append("More items matched than this page lists.")
    elif matched is not None and rows_shown < matched:
        notes.append(f"Showing {rows_shown:,} of {matched:,} matching items.")
    withheld = int(result.get("egress_withheld") or 0)
    if withheld > 0:
        notes.append(f"{withheld:,} {'item' if withheld == 1 else 'items'} withheld by access policy.")
    unchecked = int(result.get("unchecked") or 0)
    if unchecked > 0:
        notes.append(f"{unchecked:,} {'item' if unchecked == 1 else 'items'} not checked.")

    return {
        "rows_read": max(rows_read, rows_shown),
        "rows_shown": rows_shown,
        "exact": exact,
        "time_range": time_range,
        "views": consulted,
        "coverage_note": " ".join(notes) if notes else None,
    }
