"""The alert registry (``alert_kinds.json``): which alert types are on by default, which
reach My work, and which presentation kind each merges into.

Detectors never read it: every type still runs. The briefing stamps each item with its
kind and whether it is on by default and on the home screen; the app shows only ``home``
items on My work and the rest in Watching and on record pages. A reader's own switch
(``reader_on``) can turn an off type on for that reader in Watching, never onto My work.
The rule the registry obeys is enforced by ``operating/tests/test_alert_kinds.py``.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping

PATH = Path(__file__).with_name("alert_kinds.json")
BAR = 0.90
MIN_CHECKED = 15


@lru_cache(maxsize=1)
def registry() -> dict[str, Any]:
    return json.loads(PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _types() -> dict[str, Mapping[str, Any]]:
    return {t["type"]: t for t in registry()["types"]}


@lru_cache(maxsize=1)
def _kinds() -> dict[str, Mapping[str, Any]]:
    return {k["kind"]: k for k in registry()["kinds"]}


def entry(event_type: str) -> Mapping[str, Any] | None:
    return _types().get(event_type)


def kind_of(event_type: str) -> str | None:
    found = entry(event_type)
    return found["kind"] if found else None


def retired(event_type: str) -> bool:
    """Retired junk, redundant or dead unbacked type: never on, never listed."""
    found = entry(event_type)
    return bool(found and found.get("retired") is True)


def default_on(event_type: str) -> bool:
    """On by default; an unknown or retired type is off (fail closed)."""
    found = entry(event_type)
    return bool(found and not found.get("retired") and found["default"] == "on")


def home(event_type: str) -> bool:
    """Reaches My work; an unknown or retired type never does."""
    found = entry(event_type)
    return bool(found and not found.get("retired") and found["default"] == "on" and found["home"])


def section(event_type: str) -> str | None:
    """The Home section a type is gathered into instead of "needs you" (a count and its
    biggest few, each opening the full list): None for one a person must act on one by
    one. Registry-stated (``section``), never decided where it is shown."""
    found = entry(event_type)
    named = found.get("section") if found else None
    return named if isinstance(named, str) and named else None


def kind_prepared_by(autopilot_id: str) -> str | None:
    """The alert kind whose items an autopilot's cards are the same holds as (registry
    ``prepared_by`` on the alert type): Home lists them in that kind's one section, the
    ones that block an order first. None for an autopilot no alert type names."""
    for found in _types().values():
        if autopilot_id in (found.get("prepared_by") or ()):
            return kind_of(found["type"])
    return None


def needs_you(event_type: str) -> bool:
    """On Home as an item a person must act on: ``home`` and not gathered into a section."""
    return home(event_type) and section(event_type) is None


def suggested(event_type: str) -> bool:
    """Shown on the suggestion cards to every reader the type is routed to, switched on or
    not: the kinds the old engine's suggestions always showed (no regression while their
    precision is measured). Watching and My work still follow ``default``/``home``."""
    found = entry(event_type)
    return bool(found and not found.get("retired") and found.get("suggested") is True)


def shown(event_type: str, reader_on: Iterable[str] = ()) -> bool:
    """Listed in Watching for this reader: on by default, or switched on by them.
    Retired types never show."""
    if retired(event_type):
        return False
    return default_on(event_type) or event_type in set(reader_on)


def kind_label(kind: str) -> str | None:
    found = _kinds().get(kind)
    return found["label"] if found else None


def surface(kind: str) -> str | None:
    found = _kinds().get(kind)
    return found["surface"] if found else None


def off_gap_kinds(enabled: Iterable[str] = ()) -> frozenset[str]:
    """The gap kinds of every type that is off in the registry and not switched on by the
    reader (``enabled``: type names): what no reader-facing read returns (briefing, digest,
    agent tools, alerts). A gap kind of no registered type is not here: an unnarrowed read
    drops it by ``registered_gap_kinds``."""
    from .briefing import EVENT_TYPES
    on = set(enabled)
    out: set[str] = set()
    for t in registry()["types"]:
        if not t.get("retired") and (t["default"] == "on" or t["type"] in on):
            continue
        spec = EVENT_TYPES.get(t["type"])
        out.update(spec["kinds"] if spec else (t["type"],))
    # a gap kind shared with an active on type stays readable
    for t in registry()["types"]:
        if not t.get("retired") and (t["default"] == "on" or t["type"] in on):
            spec = EVENT_TYPES.get(t["type"])
            out.difference_update(spec["kinds"] if spec else (t["type"],))
    return frozenset(out)


def registered_gap_kinds() -> frozenset[str]:
    """Every gap kind some registered type names, on or off. A kind outside it was never
    measured as an alert: an unnarrowed read (Home, plx.find's home mode, a workload) never
    returns it, as an off type's (``proactive_engine.read_inbox``); a page that names it
    (a record page's facts, the R&D or label lists) still reads it."""
    from .briefing import EVENT_TYPES
    out: set[str] = set()
    for t in registry()["types"]:
        spec = EVENT_TYPES.get(t["type"])
        out.update(spec["kinds"] if spec else (t["type"],))
    return frozenset(out)


def passes_bar(precision: Mapping[str, Any] | None) -> bool:
    """Standard bar (>= 0.90 on >= 15 hand-checked items) OR complete-population rare alert
    bar (1.00 precision with 0 false positives across all live hand-checked instances)."""
    if not precision:
        return False
    value = float(precision.get("value") or 0)
    checked = int(precision.get("checked") or 0)
    return (value >= BAR and checked >= MIN_CHECKED) or (value >= 1.0 and checked >= 1)


_PRECISION_KEYS = ("value", "checked", "correct", "on", "source", "commit", "note")


def _public_precision(precision: Any) -> dict[str, Any] | None:
    """Project internal precision metadata to the public AlertPrecision schema."""
    if not isinstance(precision, Mapping):
        return None
    return {k: precision[k] for k in _PRECISION_KEYS if k in precision}


def public() -> dict[str, Any]:
    """The active registry as the app reads it (Watching's per-kind list; retired excluded)."""
    return {"rule": registry()["rule"], "kinds": registry()["kinds"],
            "types": [{k: (_public_precision(t.get(k)) if k == "precision" else t.get(k))
                       for k in ("type", "kind", "label", "precision",
                                 "actionable", "default", "home", "roles")}
                      for t in registry()["types"] if not t.get("retired")]}
