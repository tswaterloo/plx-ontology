"""Home's metric cards and the Insights page served from the person's own tiles.

Owner 12-08/12-09: every number on Home and Insights is the model's, reasoned over the data
when the person asked; no fixed formula, no fixed rate, no preloaded catalogue. The 12-08
pages (kept exactly, ``app/``) read ``GET /api/insights`` (a list, ``InsightList``, whose
``home`` names the cards) and ``GET /api/insights/{id}`` (one tile's rows, ``InsightResult``).
This module is the thin shim that serves those shapes from what ``operator_api.tiles`` holds
for the reader: the tiles they asked (their own, and those shared with them), each with the
answer pinned for them and the card the model chose for it (``tile_presentation``).

Nothing here asks a question, reads the business tables or decides what a number means:

* a card on Home is a tile of the reader's own whose model chose a figure (``show``
  ``figure``); its headline is the model's figure (``figure_value``, the number the host
  printed from the result the model named), its period and comparison come from the model's
  own trend (its chart) only when that trend ends at the very figure, else none is drawn;
* the words under it on click (``about``) are the model's own: its period, comparison,
  detail and note as printed, then the assumptions its answer rests on;
* a tile with no answer yet says so in the tile's own words (``tiles._face``): being worked
  out (425, as a chart being prepared) or not asked (a typed refusal), never a blank figure.

A person with no tiles has no cards and an empty Insights list. Evidence: isolated-fixture
(``operator_api/tests/test_tile_insights.py``)."""
from __future__ import annotations

import datetime as dt
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional, Sequence

from . import models as m
from .errors import UserFacing

LOG = logging.getLogger("operator_api.tile_insights")

TILE_ID = re.compile(r"^t[0-9a-f]{16}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
# an Insights group: the part of the business the tile's model named (``tile_presentation``
# ``area``, the colour the 12-08 page gives a group), else whose tile it is
_SHARED_GROUP = "Shared with you"
_MINE_GROUP = "Mine"


def is_tile(iid: str) -> bool:
    """One of the reader's tiles or a screen panel they asked (``panel_answers``)."""
    from . import panel_answers
    return bool(TILE_ID.match(iid or "")) or panel_answers.is_panel(iid)


def faces(backend: Any, reader: Any) -> tuple[list[dict[str, Any]], Optional[str]]:
    """The tiles ``reader`` asked, as the app shows them (``tiles.asked_faces``), and the
    board's note (viewing as someone, access unread)."""
    from . import panel_answers, tiles
    listed, note = tiles.asked_faces(backend, reader)
    # the screens' panels they asked (``panel_answers``): each opens whole here
    return listed + panel_answers.asked_faces(backend, reader), note


def _card(face: Mapping[str, Any]) -> Mapping[str, Any]:
    got = face.get("presentation")
    return got if isinstance(got, Mapping) and not got.get("refused") else {}


def group_of(face: Mapping[str, Any]) -> str:
    if face.get("kind") == "shared":
        return _SHARED_GROUP
    area = _card(face).get("area")
    return str(area).capitalize() if isinstance(area, str) and area else _MINE_GROUP


def title_of(face: Mapping[str, Any]) -> str:
    return str(_card(face).get("title") or face.get("question") or "")[:200]


def info(face: Mapping[str, Any]) -> m.InsightInfo:
    """One tile as an Insights list item: its card title, the question it asks."""
    question = str(face.get("question") or "")
    return m.InsightInfo(id=str(face["id"]), title=title_of(face), about=question,
                         group=group_of(face), saved=False, asked=True,
                         question=question or None)


def is_card(face: Mapping[str, Any]) -> bool:
    """A card on Home: the reader's own tile, placed on Home, whose answer the model chose to
    show as one headline figure."""
    return (face.get("kind") == "mine" and face.get("place") in ("home", "both")
            and _card(face).get("show") == "figure" and bool(_card(face).get("figure")))


def home_ids(listed: Sequence[Mapping[str, Any]]) -> list[str]:
    return [str(f["id"]) for f in listed if is_card(f)]


def _number(text: Any) -> Optional[Decimal]:
    try:
        got = Decimal(str(text))
    except (InvalidOperation, ValueError):
        return None
    return got if got.is_finite() else None


def _trend(chart: Any, number: Decimal) -> Optional[tuple[str, list[str], str, list[float]]]:
    """The model's own trend that ends at its figure: ``(x, labels, series name, values)``
    of the one series (of a panel, when the chart has small multiples) whose last point is the
    figure as printed. None when no series of its chart ends there: then no trend is drawn
    (a trend that ends elsewhere would put a number on the card the model did not choose)."""
    if not isinstance(chart, Mapping):
        return None
    places = number.as_tuple().exponent
    sets = [chart, *(p for p in chart.get("panels") or () if isinstance(p, Mapping))]
    hits = []
    for part in sets:
        labels = [str(x) for x in part.get("labels") or ()]
        for series in part.get("series") or ():
            values = series.get("values") if isinstance(series, Mapping) else None
            if not labels or not values or len(values) != len(labels) or values[-1] is None:
                continue
            last = _number(values[-1])
            if last is None or not isinstance(places, int):
                continue
            if last.quantize(Decimal(1).scaleb(places)) == number:
                hits.append((str(chart.get("x") or ""), labels, str(series.get("name") or ""),
                             [float(v) if v is not None else None for v in values]))
    if len(hits) != 1:
        return None   # none, or more than one series ends at it: which one is not ours to pick
    return hits[0]


def _iso(ts: Any) -> Optional[str]:
    if isinstance(ts, (int, float)) and ts > 0:
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()
    return None


def _basis(face: Mapping[str, Any]) -> str:
    """What the model said with its card and what its answer rests on, in its own words."""
    card = _card(face)
    said = [str(card[k]) for k in ("period", "compare", "detail", "note", "status")
            if card.get(k)]
    lines = [" · ".join(said)] if said else []
    lines += [str(a) for a in face.get("assumptions") or () if a]
    return "\n".join(lines)


def result(face: Mapping[str, Any]) -> m.InsightResult:
    """One tile as ``GET /api/insights/{id}`` serves a chart: the card the model chose, in the
    rows and chart the 12-08 page draws. A tile with no answer to show raises: being worked
    out (``insights.FILLING``), else a refusal in the tile's own words."""
    from .insights import FILLING
    text = face.get("text")
    if text is None:
        if face.get("status") in ("new", "wanted", "asking"):
            raise FILLING
        raise UserFacing("tile_not_answered", str(face.get("note") or "Not asked yet."), 409)
    base = info(face).model_dump()
    card = _card(face)
    show = card.get("show")
    columns: list[str]
    rows: list[list[Optional[str]]]
    drawn: Optional[dict[str, Any]] = None
    if show == "figure":
        columns, rows = ["figure"], [[str(card.get("figure"))]]
        value = card.get("figure_value") if isinstance(card.get("figure_value"), Mapping) else {}
        number = _number(value.get("number")) if value else None
        if number is not None:
            currency = value.get("currency")
            currency = currency if isinstance(currency, str) and _CURRENCY.match(currency) else None
            trend = _trend(card.get("chart"), number)
            x, labels, name, values = trend or ("", [str(card.get("period") or "")],
                                                 title_of(face), [float(number)])
            drawn = {"kind": "kpi", "title": title_of(face), "x": x, "labels": labels,
                     "series": [{"name": name, "values": values}], "as_of": face.get("as_of"),
                     "currency": currency,
                     "assumptions": [str(a) for a in face.get("assumptions") or ()]}
    elif show in ("list", "table") and isinstance(card.get("table"), Mapping):
        table = card["table"]
        columns = [str(c) for c in table.get("columns") or ()]
        rows = [[None if c is None else str(c) for c in row] for row in table.get("rows") or ()]
    elif show == "series" and isinstance(card.get("chart"), Mapping):
        chart = card["chart"]
        labels = [str(x) for x in chart.get("labels") or ()]
        series = [s for s in chart.get("series") or () if isinstance(s, Mapping)]
        columns = [str(chart.get("x") or "label"), *(str(s.get("name") or "") for s in series)]

        def cell(s: Mapping[str, Any], i: int) -> Optional[str]:
            values = s.get("values") or ()
            return str(values[i]) if i < len(values) and values[i] is not None else None
        rows = [[label, *(cell(s, i) for s in series)] for i, label in enumerate(labels)]
        drawn = dict(chart)
    elif show == "status":
        columns, rows = ["status"], [[str(card.get("status"))]]
    else:
        # the model chose no card (or it could not be bound): its own words, whole
        columns, rows = ["answer"], [[str(text)]]
    base.update(about=_basis(face) or base["about"])
    # the period the model said its figure is for, as it said it (12-18 walk: a card whose
    # figure had no trend read "From your answer of Dec 9; ask again to update")
    said = card.get("period") if show == "figure" else None
    return m.InsightResult(
        **base, sql="", columns=columns, rows=rows, people=[None] * len(rows),
        row_count=len(rows), truncated=False, as_of=face.get("as_of"),
        read_at=_iso(face.get("asked_at")) or str(face.get("as_of") or ""),
        period=str(said)[:120] if isinstance(said, str) and said.strip() else None,
        drawn=m.AskChart(**drawn) if drawn else None)


def one(backend: Any, reader: Any, iid: str,
        listed: Optional[Sequence[Mapping[str, Any]]] = None) -> m.InsightResult:
    """The reader's tile ``iid`` (one they asked); not one of theirs: not found. ``listed``:
    their tiles already read (``faces``) for a whole dashboard, else read here."""
    from .insights import Refused
    if listed is None:
        listed = faces(backend, reader)[0]
    for face in listed:
        if face.get("id") == iid:
            return result(face)
    raise Refused("not_found")
