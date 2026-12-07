"""The link a built-in Insights tile declares to the measure it states (``insights_builtin.json``,
key ``measure``). Every built-in tile carries one of three explicit declarations (never silent
``null``):

* **Reconciled link**: ``{"id", "column", "per", "period"}`` for a tile one of whose columns,
  summed per ``per`` (a currency or unit column; empty: one total), equals that stored measure's
  figure for ``period`` (``now`` or ``this_month``). The nightly invariants set a linked tile's
  total against the measure's stored value (``operating.numbers_invariants.tiles``).
* **Catalogue reference** (unreconciled): ``{"id", "reconciles": false, "reason"}`` for a tile
  that uses an existing catalogue measure's definition (e.g. a reader-scoped comms measure not
  stored in ``biz.measure_values``, or a capped detail listing) and therefore cannot be summed
  against stored totals.
* **Named missing measure**: ``{"missing", "reason", "related"?}`` naming the snake_case
  measure id that does not yet exist in ``operating/measures.json``, with a full-sentence reason
  (and optional ``related`` existing catalogue measure).

A tile without a reconciled link says so in words (``unchecked_for``), naming its catalogue
reference or missing measure and never looking checked. Pure: no read, no entity named."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

from .time_window import BUSINESS_TZ

BUILTIN_FILE = Path(__file__).resolve().parent.parent / "operator_api" / "insights_builtin.json"
PERIODS = ("now", "this_month")
MIN_REASON = 20
_MISSING_ID = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
LINKED, REFERENCE, MISSING, NONE = "linked", "reference", "missing", "none"
UNCHECKED = {"status": "not_checked", "says": (
    "This tile lists rows its own statement reads and states no measure figure: its numbers are "
    "not set against a measure.")}


def link_of(raw: Any) -> dict[str, str]:
    """The declared reconciled link, or {} (reference, missing, null, absent or malformed)."""
    if not isinstance(raw, Mapping) or raw.get("reconciles") is False or "missing" in raw:
        return {}
    got = {k: str(raw.get(k) or "") for k in ("id", "column", "per", "period")}
    got["period"] = got["period"] or "now"
    return got if got["id"] and got["column"] and got["period"] in PERIODS else {}


def reference_of(raw: Any) -> dict[str, str]:
    """An unreconciled catalogue-measure reference ``{id, reason}``, or {}."""
    if not isinstance(raw, Mapping) or raw.get("reconciles") is not False:
        return {}
    mid = str(raw.get("id") or "").strip()
    reason = str(raw.get("reason") or "").strip()
    return {"id": mid, "reason": reason} if mid and len(reason) >= MIN_REASON else {}


def missing_of(raw: Any) -> dict[str, str]:
    """A named missing-measure declaration ``{missing, reason, related?}``, or {}."""
    if not isinstance(raw, Mapping) or "missing" not in raw:
        return {}
    name = str(raw.get("missing") or "").strip()
    reason = str(raw.get("reason") or "").strip()
    if not _MISSING_ID.match(name) or len(reason) < MIN_REASON:
        return {}
    out = {"missing": name, "reason": reason}
    rel = str(raw.get("related") or "").strip()
    if rel:
        out["related"] = rel
    return out


def declaration_of(raw: Any) -> tuple[str, dict[str, str]]:
    """Classify a built-in tile's ``measure`` field as ``LINKED``, ``REFERENCE``, ``MISSING``,
    or ``NONE``."""
    got = link_of(raw)
    if got:
        return LINKED, got
    ref = reference_of(raw)
    if ref:
        return REFERENCE, ref
    miss = missing_of(raw)
    if miss:
        return MISSING, miss
    return NONE, {}


def unchecked_for(raw: Any = None) -> dict[str, str]:
    """The ``checked`` line for a built-in tile that has no reconciled measure link."""
    kind, detail = declaration_of(raw)
    if kind == REFERENCE:
        return {"status": "not_checked", "says": (
            f"This tile states no measure figure reconciled against stored totals "
            f"(catalogue measure: {detail['id']} — {detail['reason']}): its numbers are not "
            f"set against a measure.")}
    if kind == MISSING:
        return {"status": "not_checked", "says": (
            f"This tile states no measure figure in the catalogue "
            f"(missing measure: {detail['missing']} — {detail['reason']}): its numbers are not "
            f"set against a measure.")}
    return dict(UNCHECKED)


def period_key(link: Mapping[str, str], now: Optional[datetime] = None) -> str:
    """The stored ``measure_values`` period the link names (``month:YYYY-MM`` in the company's
    time zone for ``this_month``)."""
    if link["period"] == "now":
        return "now"
    at = (now or datetime.now(ZoneInfo(BUSINESS_TZ))).astimezone(ZoneInfo(BUSINESS_TZ))
    return f"month:{at.year:04d}-{at.month:02d}"


def _raw_insights() -> list[dict[str, Any]]:
    return list(json.loads(BUILTIN_FILE.read_text(encoding="utf-8")).get("insights") or ())


def declared_links() -> dict[str, dict[str, str]]:
    """{built-in id: its reconciled link} for every built-in tile that declares one."""
    out = {}
    for e in _raw_insights():
        link = link_of(e.get("measure"))
        if link:
            out[str(e.get("id"))] = link
    return out


def declared_references() -> dict[str, dict[str, str]]:
    """{built-in id: {id, reason}} for built-in tiles tied to an unreconciled catalogue measure."""
    out = {}
    for e in _raw_insights():
        ref = reference_of(e.get("measure"))
        if ref:
            out[str(e.get("id"))] = ref
    return out


def missing_measures() -> dict[str, dict[str, str]]:
    """{built-in id: {missing, reason, related?}} for built-in tiles naming a missing measure."""
    out = {}
    for e in _raw_insights():
        miss = missing_of(e.get("measure"))
        if miss:
            out[str(e.get("id"))] = miss
    return out
