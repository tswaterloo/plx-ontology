"""The link a built-in Insights tile declares to the measure it states (``insights_builtin.json``,
key ``measure``): ``{"id", "column", "per", "period"}`` for a tile one of whose columns, summed
per ``per`` (a currency or unit column; empty: one total), is that measure's figure for
``period`` (``now`` or ``this_month``), or ``null`` for a tile that states no measure figure.
The nightly invariants set a linked tile's total against the measure's stored value
(``operating.numbers_invariants.tiles``); a tile that states none says so in words
(``UNCHECKED``), never looking checked. A tile with no declaration at all is the second kind.
Pure: no read, no entity named."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

from .time_window import BUSINESS_TZ

BUILTIN_FILE = Path(__file__).resolve().parent.parent / "operator_api" / "insights_builtin.json"
PERIODS = ("now", "this_month")
UNCHECKED = {"status": "not_checked", "says": (
    "This tile lists rows its own statement reads and states no measure figure: its numbers are "
    "not set against a measure.")}


def link_of(raw: Any) -> dict[str, str]:
    """The declared link, or {} (null, absent or malformed: it states no measure figure)."""
    if not isinstance(raw, Mapping):
        return {}
    got = {k: str(raw.get(k) or "") for k in ("id", "column", "per", "period")}
    got["period"] = got["period"] or "now"
    return got if got["id"] and got["column"] and got["period"] in PERIODS else {}


def period_key(link: Mapping[str, str], now: Optional[datetime] = None) -> str:
    """The stored ``measure_values`` period the link names (``month:YYYY-MM`` in the company's
    time zone for ``this_month``)."""
    if link["period"] == "now":
        return "now"
    at = (now or datetime.now(ZoneInfo(BUSINESS_TZ))).astimezone(ZoneInfo(BUSINESS_TZ))
    return f"month:{at.year:04d}-{at.month:02d}"


def declared_links() -> dict[str, dict[str, str]]:
    """{built-in id: its link} for every built-in tile that declares a measure it states
    (``insights_builtin.json``, the one file ``operator_api.insights`` loads)."""
    out = {}
    for e in json.loads(BUILTIN_FILE.read_text(encoding="utf-8")).get("insights") or ():
        link = link_of(e.get("measure"))
        if link:
            out[str(e.get("id"))] = link
    return out
