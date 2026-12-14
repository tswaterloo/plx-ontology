"""How a tile's answer is shown on Home: the model's own choice, bound to its own results.

A tile (``operator_api.tiles``) is a question asked by the Ask model as its reader. On a
tile run only, the model is told (``PROMPT_LINES``) that its answer is shown as a card and
writes one fenced block after the answer choosing how:

    ```tile
    {"show": "figure", "title": "Revenue invoiced",
     "figure": "{{sql://r1#row=0.revenue}}", "period": "November",
     "compare": "{{sql://r1#row=0.change_pct}}% vs October", "direction": "down",
     "chart": {"type": "line", "result": "sql://r2", "x": "month", "y": ["revenue"]}}
    ```

``show`` is one of ``figure`` (a big figure, its period, a comparison and its trend),
``series`` (a chart), ``list`` (rows: a name, a line under it, a value, a short note),
``table`` (rows and columns) or ``status`` (a short line). Nothing in this module picks the
presentation or reads meaning from the answer: the model chose it, and the host only binds
it to what the run read, the same way the answer itself is bound:

* every words field is printed by the host's reference printer (``ask_refs.render``): a
  ``{{sql://...}}`` reference prints the value the result holds; a typed figure no result
  holds makes the field untraced;
* the chart is drawn by the one chart spec of the Workbench (``charts.draw_one``) from the
  result it names, never from numbers the model wrote;
* the rows are a table the host prints from a result (``{{table(sql://id; col, ...)}}``,
  ``ask_show.Blocks``): every row, as printed in answers.

Fail closed, and say so: a block that is not one JSON object of this shape (an unknown
``show``, a wrong type) is refused whole; a key no card shows is left off and named; a required field that is untraced or does not
resolve refuses the block (``refused`` says why, the app shows the answer's words); an
optional field that is untraced is left off and named in ``left_off``. A refusal is logged
(``tile_presentation_refused``: the reason's kind only, never a value).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
from collections import OrderedDict
from typing import Any, Callable, Mapping, Optional, Sequence

LOG = logging.getLogger("operator_api.tiles")

SHOWS = ("figure", "series", "list", "table", "status")
DIRECTIONS = ("up", "down", "flat")
TONES = ("good", "warn", "bad", "neutral")
# the part of the business the card is about: its colour on Home, as the measure cards had
AREAS = ("finance", "sales", "purchasing", "quality", "production", "team", "insights")
WORDS = ("title", "figure", "period", "compare", "detail", "status", "note")
KEYS = frozenset({"show", "chart", "table", "direction", "tone", "area", *WORDS})
# what each presentation needs (a missing or unbound one refuses the block)
REQUIRED = {"figure": ("title", "figure"), "series": ("title", "chart"),
            "list": ("title", "table"), "table": ("title", "table"),
            "status": ("title", "status")}
MAX_TITLE = 80
# The card look a pinned tile answer was made for (``tiles.ask_one`` stamps it as
# ``tile_look`` on the answer it pins). Raise it whenever what a tile run is told
# (``PROMPT_LINES``) or how its card is bound changes. It is a record only: since 12-09 an
# answer made for another look is not asked again by it (only the person asks, owner); its
# next Ask again gets the new look. 1: answers pinned before the mark existed (no
# ``tile_look``); 2: the 12-08 cards (home-look-1208); 3: the person's preference that the
# card holds only what the answer is sure of (12-09, ``PREFERENCE_LINE``).
LOOK = 3
MAX_WORDS = 300

# The person's preference for how their cards read (the owner, 12-09): a presentation
# choice the person made, never a rule about what the data means (the model decides that).
PREFERENCE_LINE = (
    "How the person wants their cards (their preference): the card shows only what your "
    "answer is sure of, the number or the list itself. What you are unsure of, the edge "
    "cases you found and the assumptions the figure rests on go in your whole answer (its "
    "assumptions), which the card opens to, not on the card or in its note.")

# the block as the prompt shows it (``PROMPT_LINES``: one line, ```tile {...} ```) or with its
# object on lines of its own; 12-09: the owner's revenue tile wrote the one-line form the prompt
# shows, the fenced-lines-only pattern missed it and the card was never bound
_BLOCK = re.compile(r"```[ \t]*tile\b[ \t]*\n?(.*?)\n?[ \t]*```[ \t]*\n?", re.S | re.I)

PROMPT_LINES = [
    "This question is a tile on the person's Home: your answer is kept and shown as a card, "
    "and asked again when its data changes. Answer it as you would in Ask, then end with "
    "one ```tile block choosing how the card shows it. The card is read at a glance, beside "
    "others, and opens to your whole answer: choose what a person glancing at it most needs "
    "(one headline amount or count is a figure, with what it compares to; other currencies "
    "or parts go in its detail line, as references; a list's notes are a few words), "
    "whichever fits the answer best. A card on Home is read like a dashboard measure: when "
    "the question is about an amount or a count, read how it moved over the past months as "
    "part of answering, so the card carries that trend (its chart).",
    '```tile {"show":"figure|series|list|table|status","title":"<a short card title>", ...} ```',
    '- figure: one headline figure. "figure":"{{sql://<id>#row=<n>.<col>}}" (a reference, '
    'never a typed number); optional "period" (what it covers, a few words: "November"), '
    '"compare" (a few words with references, e.g. against the period before), "direction":"up|down|flat" (of '
    'that comparison), "detail" (one small line), and "chart" (a chart spec as in a '
    "```chart block, its trend over time).",
    '- series: "chart": a chart spec as in a ```chart block.',
    '- list: "table":"{{table(sql://<id>; <name col>, <line under it>, <value>, <short '
    'note>)}}" (the columns in that order; the last two optional): a list of records, its '
    'header saying how many there are (the table\'s rows); each value and note is read '
    'alone, without its column name, so the statement makes the cell say what it is (an '
    'amount with its currency, "12 days" rather than 12); optional "tone":"warn|bad" '
    'colours the short notes.',
    '- table: "table":"{{table(sql://<id>; <col>, ...)}}": rows and columns.',
    '- status: "status": one short line (references for any figure); optional '
    '"tone":"good|warn|bad|neutral".',
    'Any card may name "area" (what part of the business it is about, its colour): '
    '"finance|sales|purchasing|quality|production|team|insights".',
    "Every card is a visual: a figure, a series, a list, a table or a status, never a "
    "paragraph. What else the person should know is one short line, \"note\" (words, "
    "references for any figure), shown under the visual.",
    "The rows a list or table shows are one result's rows, every row of it: when the rows "
    "you mean are some of a result, or joined from several, run one more statement that "
    "returns exactly them with the columns the card shows, and name that result.",
    PREFERENCE_LINE,
    "Every figure in the block is a reference to a result you read; the card shows only "
    "what the block names, and the whole answer opens from it. \"show\" is one of the five "
    "above; the block holds only these keys: " + ", ".join(sorted(KEYS)) + ".",
]


def take(text: str) -> tuple[str, Optional[str]]:
    """``text`` without its tile blocks, and the first block's body (None: none written)."""
    first: list[str] = []

    def cut(match: "re.Match[str]") -> str:
        if not first:
            first.append(match.group(1))
        return ""
    return _BLOCK.sub(cut, text), (first[0] if first else None)


_KEY_NAME = re.compile(r"[a-z_]{1,30}")


def _refuse(why: str, kind: str, keys: Sequence[str] = ()) -> dict[str, Any]:
    LOG.warning(json.dumps({"tile_presentation_refused": kind, **({"keys": list(keys)}
                                                                 if keys else {})}))
    return {"refused": why}


_ONE_REF = re.compile(r"^\{\{([^{}]*)\}\}$")


def bind(body: Optional[str], *, render: Callable[[str], Any],
         draw: Callable[[Mapping[str, Any]], tuple[Optional[dict[str, Any]], Optional[str]]],
         value: Optional[Callable[[str], Any]] = None) -> Optional[dict[str, Any]]:
    """The presentation the block ``body`` names, bound to the run's results; None when no
    block was written (the app shows the answer's words, as before). ``render``: the
    host's printer of one string (``ask_refs.render`` with the run's results, asked words
    and table printer): a ``Rendered``. ``draw``: one chart spec drawn from the run's
    results: ``(chart, why not)``. ``value``: one reference's value as the host computes
    it (``ask_refs.value_of``): a figure that is exactly one reference to a number also
    carries that number and its currency (``figure_value``), so the card formats it as the
    measure cards did, never by reading the printed words back."""
    if body is None:
        return None
    try:
        raw = json.loads(body)
    except ValueError:
        return _refuse("The card's choice was not one JSON object.", "not_json")
    if not isinstance(raw, dict):
        return _refuse("The card's choice was not one JSON object.", "not_object")
    # a key no card shows is left off and named (``left_off``, the log): it carries nothing
    # the card would show, so the rest still binds (12-08 dev: the late purchase orders card
    # was refused whole for "figure_label" and "filter")
    unknown = sorted(k if _KEY_NAME.fullmatch(str(k)) else "?" for k in set(raw) - KEYS)
    if unknown:
        LOG.warning(json.dumps({"tile_presentation_left_off": "unknown_key", "keys": unknown}))
    raw = {k: v for k, v in raw.items() if k in KEYS}
    show = raw.get("show")
    if show not in SHOWS:
        named = [show if isinstance(show, str) and _KEY_NAME.fullmatch(show) else "?"]
        return _refuse("The card's choice named no presentation a card has.", "unknown_show",
                       named)
    for key in WORDS + ("table",):
        if key in raw and not isinstance(raw[key], str):
            return _refuse("A field of the card's choice was not words.", "wrong_type")
    if "chart" in raw and not isinstance(raw["chart"], dict):
        return _refuse("The card's chart was not a chart spec.", "wrong_type")
    for key, allowed in (("direction", DIRECTIONS), ("tone", TONES), ("area", AREAS)):
        if key in raw and raw[key] not in allowed:
            return _refuse("A field of the card's choice was not one it may hold.", "wrong_value")
    need = REQUIRED[show]
    if any(not raw.get(k) for k in need):
        return _refuse("The card's choice left out what its presentation needs.", "missing")
    out: dict[str, Any] = {"show": show, "left_off": [f"unknown: {k}" for k in unknown]}
    for key in ("direction", "tone", "area"):
        if key in raw:
            out[key] = raw[key]
    for key in WORDS:
        said = " ".join(str(raw.get(key) or "").split())
        if not said:
            continue
        most = MAX_TITLE if key == "title" else MAX_WORDS
        got = render(said)
        text = " ".join(str(got.text or "").split())
        if got.bad or got.untraced or not text or len(text) > most:
            if key in need:
                why = ("its figure is not one a result it read holds" if key == "figure"
                       else f"its {key} holds a figure no result it read holds"
                       if got.untraced or got.bad else f"its {key} is empty or too long")
                return _refuse(f"The card could not be shown as chosen: {why}.",
                               f"unbound_{key}")
            out["left_off"].append(key)
            continue
        out[key] = text
    one = _ONE_REF.match(str(raw.get("figure") or "").strip())
    if "figure" in out and one and value is not None:
        try:
            got_value = value(one.group(1))
        except Exception as error:  # noqa: BLE001 - the printed figure stands; said in the log
            LOG.warning(json.dumps({"tile_figure_value_unread": type(error).__name__}))
            got_value = None
        number = getattr(got_value, "number", None)
        if number is not None and not getattr(got_value, "parts", ()):
            out["figure_value"] = {"number": str(number),
                                   "currency": getattr(got_value, "currency", None),
                                   "money": bool(getattr(got_value, "money", False)),
                                   "unit": getattr(got_value, "unit", None)}
    if "chart" in raw:
        chart, why = draw(raw["chart"])
        if chart is None:
            if "chart" in need:
                return _refuse(f"The card's chart could not be drawn: {why or 'no chart'}",
                               "chart_not_drawn")
            out["left_off"].append("chart")
        else:
            out["chart"] = chart
    if "table" in raw:
        got = render(raw["table"])
        tables = [b for b in (getattr(got, "blocks", None) or ()) if b.get("kind") == "table"]
        if got.bad or len(tables) != 1:
            # the host's own words on the reference (``ask_refs``: why it did not resolve),
            # never a cell
            said = f" ({str(got.bad[0])[:200]})" if got.bad else ""
            return _refuse("The card's rows are not one table printed from a result it "
                           f"read{said}.", "table_not_printed")
        table = tables[0]
        if show == "list" and not 1 <= len(table["columns"]) <= 4:
            return _refuse("A list names one to four columns.", "list_columns")
        out["table"] = {k: table.get(k) for k in ("columns", "rows", "total", "complete",
                                                   "caption", "notes", "result")}
    return out


def rebound(answer: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The card of a pinned tile answer that holds none (``presentation``) although its
    model wrote a ```tile block: bound now, the one way a run binds it (``bind``), from what
    the answer keeps of its run (``tile_refresh.KEY``: the model's words, the day and every
    ``plx.sql`` result as the session got it). No query is run and no model is asked, so no
    number moves. Tables are not printed here (their printer reads again as the reader), so a
    list or table card is refused as unprinted. None: no kept run, no block, or the answer
    already has its card (refused or not)."""
    if not isinstance(answer, Mapping) or "presentation" in answer:
        return None
    aid = str(answer.get("answer_id") or "")
    with _REBOUND_LOCK:
        if aid and aid in _REBOUND:
            _REBOUND.move_to_end(aid)
            return _REBOUND[aid]
    got = _rebind(answer)
    if aid:
        with _REBOUND_LOCK:
            _REBOUND[aid] = got
            while len(_REBOUND) > _REBOUND_KEPT:
                _REBOUND.popitem(last=False)
    return got


# a pinned answer never changes under its id, so its card is bound once per process
_REBOUND: "OrderedDict[str, Optional[dict[str, Any]]]" = OrderedDict()
_REBOUND_LOCK = threading.Lock()
_REBOUND_KEPT = 512


def _rebind(answer: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    from . import ask_refs
    from .charts import draw_one
    from .tile_refresh import KEY
    kept = answer.get(KEY)
    if not isinstance(kept, Mapping) or not isinstance(kept.get("text"), str):
        return None
    _words, body = take(kept["text"])
    if body is None:
        return None
    try:
        today = dt.date.fromisoformat(str(kept.get("today") or ""))
    except ValueError:
        return _refuse("The card's run kept no day to print it on.", "rebound_no_day")
    events = [{"type": "tool_call", "name": "plx.sql",
               "arguments": json.dumps(call.get("arguments") or {}),
               "result": json.dumps(call.get("result") or {})}
              for call in kept.get("calls") or () if isinstance(call, Mapping)]
    asked = [str(answer.get("question") or "")]
    return bind(body,
                render=lambda words: ask_refs.render(words, events, asked, today=today),
                draw=lambda spec: draw_one(spec, events),
                value=lambda ref: ask_refs.value_of(ref, ask_refs.results(events), today)[0])
