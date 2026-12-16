"""The panels' declarations and what a pinned panel answer says, with no web or app imports.

The store-level half of ``operator_api.panel_answers`` (which re-imports every name here): the
declared panels (``operator_api/panel_questions.json``), and the pure reading of a panel's face
(rows, status, the late-PO count). It lives in ``operating`` so the nightly numbers check
(``operating.numbers_checks``) reads a face the way Home and the sidebar do without reaching up
into ``operator_api``."""

from __future__ import annotations

import datetime as dt
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping, NamedTuple, Optional

QUESTIONS = Path(__file__).resolve().parents[1] / "operator_api" / "panel_questions.json"
PREFIX = "d-panel_"
PANEL_ID = r"^[a-z][a-z0-9_]{0,40}$"
_PANEL_ID = re.compile(PANEL_ID)
# where a screen reads a panel (``serves``) and the page a row opens (``opens``)
SERVES = frozenset({"home.late", "home.list", "team.output", "team.support"})
OPENS = frozenset({"po"})
_FRIENDLY = re.compile(r"^[^:/\\\x00-\x1f\x7f]{1,100}$")   # what /po/<name> takes
_NOT_ASKED = "Not asked yet. Press Ask to have it worked out from the data."
_VIEWING_AS = "Not shown while viewing as someone else: each panel is worked out as its reader."
_NO_STORE = "Panels are not worked out on this server."
_TILE_NOT_ASKED = "Not asked yet. Press Ask again to have it worked out."   # operator_api.tiles._NOT_ASKED
_UNLISTED = ("The answer is not a list this panel can show. Open it to read the whole answer, "
             "or press Ask again.")


class PanelRefused(ValueError):
    """A panel declaration this module does not serve."""


def _check(raw: Mapping[str, Any]) -> dict[str, Any]:
    pid = raw.get("id")
    if not isinstance(pid, str) or not _PANEL_ID.match(pid):
        raise PanelRefused(f"panel id {pid!r}")
    if raw.get("serves") not in SERVES:
        raise PanelRefused(f"panel {pid}: serves {raw.get('serves')!r}")
    if raw.get("opens") is not None and raw.get("opens") not in OPENS:
        raise PanelRefused(f"panel {pid}: opens {raw.get('opens')!r}")
    for key in ("title", "question"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise PanelRefused(f"panel {pid}: no {key}")
    return {"id": pid, "serves": raw["serves"], "opens": raw.get("opens"),
            "title": raw["title"].strip(), "question": " ".join(raw["question"].split())}


@lru_cache(maxsize=1)
def panels() -> dict[str, dict[str, Any]]:
    """The declared panels by id. A declaration this module does not serve fails the load
    whole (fail closed: a screen never reads a half-understood list)."""
    raw = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    out: dict[str, dict[str, Any]] = {}
    for entry in raw.get("panels") or ():
        got = _check(entry)
        if got["id"] in out:
            raise PanelRefused(f"panel {got['id']} declared twice")
        out[got["id"]] = got
    return out


def is_panel(pid: Any) -> bool:
    return isinstance(pid, str) and pid in panels()


def tile_id(pid: str) -> str:
    return PREFIX + pid


def is_panel_tile(tid: Any) -> bool:
    """A tile-store row that is a panel's answer (the runner asks it as its reader's own)."""
    return isinstance(tid, str) and tid.startswith(PREFIX) and is_panel(tid[len(PREFIX):])


def serving(where: str) -> list[dict[str, Any]]:
    return [p for p in panels().values() if p["serves"] == where]


def _iso(ts: Any) -> Optional[str]:
    if isinstance(ts, (int, float)) and ts > 0:
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()
    return str(ts) if isinstance(ts, str) and ts else None


def rows_of(got: Mapping[str, Any]) -> Optional[tuple[list[str], list[list[Optional[str]]]]]:
    """The rows the model's card lists (``list`` or ``table``, every row of its result), or
    None when its card is not a list."""
    card = got.get("presentation")
    if not isinstance(card, Mapping) or card.get("refused") or card.get("show") not in (
            "list", "table") or not isinstance(card.get("table"), Mapping):
        return None
    table = card["table"]
    columns = [str(c) for c in table.get("columns") or ()]
    rows = [[None if c is None else str(c) for c in row] for row in table.get("rows") or ()]
    return columns, rows


def status_of(got: Mapping[str, Any]) -> tuple[str, Optional[str]]:
    """``(status, note)`` of a face: what the panel says."""
    if got.get("viewing_as"):
        return "failed", _VIEWING_AS
    if got.get("no_store"):
        return "failed", _NO_STORE
    if got.get("status") in ("wanted", "asking"):
        # the person asked (again): being worked out; a pinned answer stays shown meanwhile
        return "asking", ("Being worked out again from the data; the answer below is from "
                          "before." if got.get("text") is not None else
                          "Being worked out from the data. It shows here when it is done.")
    if got.get("text") is not None:
        if rows_of(got) is None:
            return "unlisted", _UNLISTED
        return "ready", None
    if not got.get("held"):
        return "not_asked", _NOT_ASKED
    note = got.get("note") or _TILE_NOT_ASKED
    return "failed", str(note)


class LateCount(NamedTuple):
    """What the model's pinned late-PO answer says to a screen that shows only a count
    (Home's card, the sidebar): ``status`` "read" (an answer is pinned; ``total`` is its rows),
    "not_asked" (no answer: no count, never 0) or "unavailable" (not a list, failed, or the
    first one still being worked out: no count). ``suppliers``: each row's supplier cell as the
    model wrote it (the list's own second cell, ``late_list``), counted exactly, most first."""
    status: str
    total: Optional[int]
    suppliers: list[tuple[str, int]]
    as_of: Optional[str]
    asked_at: Optional[str]
    asking: bool


def late_count_of(got: Mapping[str, Any]) -> LateCount:
    """``late_count`` of one face of the late-PO panel: the one reading of it Home's card, the
    sidebar and the nightly numbers check (``operating.numbers_checks``, over the owner's
    pinned answer read from the store) share."""
    status, _note = status_of(got)
    asked_at, as_of = _iso(got.get("asked_at")), got.get("as_of")
    listed = rows_of(got) if got.get("text") is not None else None
    if listed is None:
        return LateCount("not_asked" if status == "not_asked" else "unavailable", None, [],
                         as_of, asked_at, status == "asking")
    by: dict[str, int] = {}
    for row in listed[1]:
        name = (str(row[1]).strip() if len(row) > 1 and row[1] is not None else "")
        if name:
            by[name] = by.get(name, 0) + 1
    ranked = sorted(by.items(), key=lambda kv: (-kv[1], kv[0]))
    return LateCount("read", len(listed[1]), ranked, as_of, asked_at, status == "asking")
