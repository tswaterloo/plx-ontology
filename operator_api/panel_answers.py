"""The 12-08 screens' panels, answered by the Ask model when the person asks (owner 12-09).

Home's late purchase orders and lists and Team's standings were fixed formulas (the late-PO
list with its "check data" badges, the declared built-in insights read by id, the percentile
ranking of ``team_rank``). Each is now one question in plain words (``panel_questions.json``)
that the Ask model answers as its reader, reasoning over everything they may read, with its
working: what is really late, worth chasing, waiting or slow is the model's judgement, never
a rule here. The UI is frozen (owner 12-09), so this module is the thin shim that serves the
model's pinned answer in the shapes the 12-08 screens read (``LateList``, ``InsightResult``,
``TeamStanding``).

Asked ONLY when the person asks: ``POST /api/panels/{panel}/ask`` (the app calls it when they
add the panel and when they press Ask or Ask again). Every read serves the answer pinned for
them with its time, or says it was not asked; nothing is asked on a page load, a look, a data
move or an access change. The answer is kept in the one tile store and asked by the one tile
runner (``operator_api.tiles``) under ``d-panel_<id>``, a reader-owned id as a review or brief
is (``preset_answers``): the person owns it by being its reader, and it is shown only to them
(a view-as or canary session sees and asks nothing).

How a row is read is the model's own choice of card (``tile_presentation``): a ``list`` or
``table`` printed from the result it named, every row. The cells are taken in the order the
card's contract tells the model (name, the line under it, then a value and a short note); no
cell is parsed for a number or a meaning. An answer that is not a list says so on the panel
(``unlisted``) and opens whole on Insights. Team rows are placed on people by their name as
the page carries it, exactly and only when one person carries it; every other row is said
(``left_out``), never guessed.

Evidence: isolated-fixture (``operator_api/tests/test_panel_answers.py``).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Optional
from urllib.parse import quote

from fastapi import Depends, Path as PathParam
from fastapi.responses import JSONResponse

from . import models as m
from .auth import Reader
from .errors import UserFacing

LOG = logging.getLogger("operator_api.panel_answers")
QUESTIONS = Path(__file__).with_name("panel_questions.json")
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


# ---------------------------------------------------------------------------- one answer

def _tile(panel: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": panel["id"], "kind": "panel", "question": panel["question"], "group": None,
            "place": "panel", "title": panel["title"]}


def faces(backend: Any, who: Reader, pids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """The panels ``pids`` as the reader is shown them (``tiles._face``), each id the panel's
    own, read together: the store and the reader's door once, the answers under a moved door
    re-checked once (``tiles.recheck``). Nothing is asked here. An answer pinned to other
    words (the panel's question was reworded) is not this question's answer: not asked."""
    from . import tiles
    pids = list(dict.fromkeys(pids))
    if tiles._not_own(who):
        return {pid: {**tiles._face(_tile(panels()[pid]), None, None), "note": _VIEWING_AS,
                      "viewing_as": True} for pid in pids}
    if getattr(backend, "data_dir", None) is None:
        # no tile store on this server (the demo): said, never an empty list read as "none"
        return {pid: {**tiles._face(_tile(panels()[pid]), None, None), "note": _NO_STORE,
                      "no_store": True} for pid in pids}
    store = tiles.store_of(backend)
    held = store.answers(who.key, [tile_id(pid) for pid in pids])
    for pid in pids:
        row = held.get(tile_id(pid))
        if row is not None and row.get("question") != panels()[pid]["question"]:
            held.pop(tile_id(pid))
    door = tiles._door(backend, who)
    if held:
        tiles.recheck(backend, who, store, held, door)
    out = {}
    for pid in pids:
        row = held.get(tile_id(pid))
        got = tiles._face(_tile(panels()[pid]), row, door, full=False)
        got["held"] = row is not None
        got["door"] = door
        out[pid] = got
    return out


def face(backend: Any, who: Reader, pid: str) -> dict[str, Any]:
    """One panel as the reader is shown it (``faces``)."""
    return faces(backend, who, [pid])[pid]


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
    from . import tiles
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
    note = got.get("note") or tiles._NOT_ASKED
    return "failed", str(note)


def info(pid: str, got: Mapping[str, Any], left_out: Iterable[str] = ()) -> m.PanelAnswer:
    panel = panels()[pid]
    status, note = status_of(got)
    return m.PanelAnswer(panel=pid, title=panel["title"], question=panel["question"],
                         status=status, note=note,
                         asked_at=_iso(got.get("asked_at")),
                         as_of=got.get("as_of"),
                         left_out=list(left_out))


def ask(backend: Any, who: Reader, pid: str) -> m.PanelAnswer:
    """The person asked this panel (added it, Ask, Ask again): wanted for the runner as
    theirs, and the runner nudged now. A run already out for it is left to finish."""
    from . import tiles
    if not is_panel(pid):
        raise UserFacing("not_found", "No such panel.", 404)
    if tiles._not_own(who):
        raise UserFacing("invalid_request", _VIEWING_AS, 422)
    oid = tiles._oid(who)
    if not oid:
        raise UserFacing("invalid_request",
                         "Panels are worked out as you; this sign-in names no one.", 422)
    panel = panels()[pid]
    store = tiles.store_of(backend)
    store.ask(who.key, oid, tile_id(pid), panel["question"], "asked")
    if getattr(backend, "_tiles_thread", None) is not None:
        threading.Thread(target=tiles.run_due, args=(backend,), name="panel-run",
                         daemon=True).start()
    return info(pid, face(backend, who, pid))


# ---------------------------------------------------------------------------- Insights

def asked_faces(backend: Any, who: Reader) -> list[dict[str, Any]]:
    """The panels this reader asked (a row is held for them), as Insights lists their tiles:
    each opens there whole. None for a session that is nobody's own."""
    from . import tiles
    if tiles._not_own(who) or getattr(backend, "data_dir", None) is None:
        return []
    held = tiles.store_of(backend).answers(who.key, [tile_id(p) for p in panels()])
    asked = [pid for pid in panels() if tile_id(pid) in held]
    return [got for got in faces(backend, who, asked).values() if got.get("held")] \
        if asked else []


def result(backend: Any, who: Reader, pid: str) -> m.InsightResult:
    """A Home list panel as ``GET /api/insights/{id}`` serves it: the model's card in the
    rows the 12-08 list draws. Not asked: 409 ``panel_not_asked``; being worked out: 425."""
    from . import tile_insights
    from .insights import FILLING
    got = face(backend, who, pid)
    status, note = status_of(got)
    if status == "not_asked":
        raise UserFacing("panel_not_asked", note or _NOT_ASKED, 409)
    if status == "asking" and got.get("text") is None:
        raise FILLING
    if status == "failed":
        raise UserFacing("panel_not_answered", note or _NOT_ASKED, 409)
    out = tile_insights.result(got)
    return out.model_copy(update={"title": panels()[pid]["title"]})


def panel_list(backend: Any, who: Reader) -> list[m.PanelAnswer]:
    """Every declared panel with its state for this reader (Home's layout shim), read
    together (``faces``)."""
    try:
        got = faces(backend, who, panels())
    except UserFacing:
        raise
    except Exception:  # noqa: BLE001 - said as failed on each panel, logged
        LOG.exception("panels could not be read")
        return [m.PanelAnswer(panel=pid, title=p["title"], question=p["question"],
                              status="failed", note="This panel could not be read just now.")
                for pid, p in panels().items()]
    return [info(pid, got[pid]) for pid in panels()]


# ---------------------------------------------------------------------------- Home late POs

def _opens(panel: Mapping[str, Any], label: str) -> str:
    if panel.get("opens") == "po" and _FRIENDLY.match(label.strip()):
        return "/po/" + quote(label.strip(), safe="")
    return f"/insights?i={panel['id']}"


_FACTS = ("object_id", "due_date", "days_late", "open_lines", "date_basis", "amount",
          "amount_suspect", "open_url", "sources")
_FACTS_UNREAD = ("The orders' own records (dates, value, lines) could not be read just now: "
                 "the rows show the answer's words only.")


def _digits(label: Any) -> str:
    """A purchase order number's digits: the one key every system's number is matched on
    (``page_sql.po_digits``: "PO 5680", "PO-5680" and "5680" are one order)."""
    from .page_sql import po_digits
    return po_digits(label)


def _record_facts(backend: Any, who: Reader) -> Optional[dict[str, list[m.LatePo]]]:
    """The reader's late-order records (the orders past a stated date, ``backend.late_list``,
    every page), by their number's digits: each order's own facts (its record, dates past,
    value still to receive, lines, sources). Only facts are taken, never its reason,
    supplier-date state or quiet flag: which orders are really late and why is the model's.
    None when they could not be read (said)."""
    got: dict[str, list[m.LatePo]] = {}
    offset = 0
    try:
        while True:
            page = backend.late_list(who, offset=offset, limit=100)
            for po in page.items:
                key = _digits(po.label)
                if key:
                    got.setdefault(key, []).append(po)
            if not page.more or page.next_offset <= offset:
                break
            offset = page.next_offset
    except Exception as error:  # noqa: BLE001 - the rows stand on the answer's words; said
        LOG.warning(json.dumps({"panel_record_facts_unread": type(error).__name__}))
        return None
    return got


def _records_named(backend: Any, who: Reader, key: str) -> Optional[list[m.Suggestion]]:
    """The purchase orders the reader may open whose number has these digits, one per real
    order (records the reader's projection reads as one order, ``same_as``, count once),
    through the reader's own search (``backend.suggest``, kept per reader and query). None
    when it could not be read (logged)."""
    suggest = getattr(backend, "suggest", None)
    if not callable(suggest):
        return None
    try:
        hits = suggest(who, key, 25).suggestions
    except Exception as error:  # noqa: BLE001 - not linked, said on the row; logged
        LOG.warning(json.dumps({"panel_record_lookup_failed": type(error).__name__}))
        return None
    orders: list[m.Suggestion] = []
    for hit in hits:
        if hit.type != "PurchaseOrder" or _digits(hit.label) != key:
            continue
        if any(hit.object_id in o.same_as or o.object_id in hit.same_as
               or o.object_id == hit.object_id for o in orders):
            continue
        orders.append(hit)
    return orders


def late_list(backend: Any, who: Reader, *, offset: int = 0, limit: int = 25,
              stale: bool = False) -> m.LateList:
    """Home's late purchase orders: the rows of the model's pinned answer to the panel, in its
    order, a page at a time (every row reached by paging). Each row: the order (its first
    cell), the line under it (the second) and the model's words for the rest (how late, why
    it is worth chasing) as its reason; an order the reader's records name exactly once
    (by its label) carries that record's facts (its page, dates, value, lines, sources), so
    the late view opens and filters it; one that is not past a stated date links to the
    order itself, found by its number's digits. Unique only: a number more than one order
    carries is never linked (``answer.matched_many``), one no order matches is said
    (``answer.left_out``). No number is read out of the model's words. ``stale``: the
    model's list has no quiet group: none."""
    (panel,) = serving("home.late")
    pid = panel["id"]
    got = face(backend, who, pid)
    rows = (rows_of(got) or ([], []))[1] if got.get("text") is not None else []
    key = (who.key, got.get("door"), got.get("asked_at"), got.get("as_of"), len(rows))
    linked = _LINKED.get(key)
    if linked is None or time.monotonic() - linked[0] > LINKED_SECONDS:
        linked = (time.monotonic(), *_linked(backend, who, panel, pid, rows))
        if got.get("door") is not None:
            with _LINKED_LOCK:
                _LINKED[key] = linked
                while len(_LINKED) > _LINKED_KEPT:
                    _LINKED.popitem(last=False)
    _at, items, unplaced, many, facts_read = linked
    answer = info(pid, got, unplaced).model_copy(update={"matched_many": many})
    if not facts_read:
        answer = answer.model_copy(update={"note": " ".join(
            x for x in (answer.note, _FACTS_UNREAD) if x)})
    if stale:
        return m.LateList(total=0, offset=offset, items=[], more=False, next_offset=offset,
                          as_of=answer.as_of, reading=False, answer=answer)
    shown = items[offset:offset + limit]
    end = offset + len(shown)
    return m.LateList(total=len(items), offset=offset, items=shown, more=end < len(items),
                      next_offset=end, as_of=answer.as_of, reading=answer.status == "asking",
                      answer=answer)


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


def late_count(backend: Any, who: Reader) -> LateCount:
    """The pinned late-PO answer's count and its rows' suppliers (``LateCount``): the one
    number Home's card, the sidebar and ``GET /api/late`` state (all three are the model's
    rows; no rule decides lateness). Reads the pinned answer only: nothing is asked, searched
    or linked here."""
    (panel,) = serving("home.late")
    got = face(backend, who, panel["id"])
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


# an answer's rows matched to the reader's orders, kept per (reader, their door, the pinned
# answer): every page and poll of the same answer under the same access reuses them (12-09:
# each GET /api/late searched every row again, 2-5 s); a moved door or a new answer reads
# them again, and none is kept past ``LINKED_SECONDS`` (the orders' own facts move)
LINKED_SECONDS = 300.0
_LINKED_KEPT = 256
_LINKED: "OrderedDict[tuple, tuple]" = OrderedDict()
_LINKED_LOCK = threading.Lock()


def _linked(backend: Any, who: Reader, panel: Mapping[str, Any], pid: str,
            rows: list[list[Optional[str]]]) -> tuple[list[m.LatePo], list[str], list[str], bool]:
    """The answer's rows as late orders, each matched to the reader's orders (``late_list``):
    ``(items, not matched, matched more than one, whether the records were read)``."""
    facts = _record_facts(backend, who) if rows else {}
    items, unplaced, many = [], [], []
    for i, row in enumerate(rows):
        cells = [str(c).strip() if c is not None else "" for c in row]
        label = cells[0] if cells and cells[0] else "–"
        po = m.LatePo(object_id=f"{pid}:{i}", label=label,
                      supplier=(cells[1] or None) if len(cells) > 1 else None,
                      reason=" · ".join(c for c in cells[2:] if c),
                      open_url=_opens(panel, label))
        key = _digits(label)
        late = (facts or {}).get(key, []) if key else []
        if len(late) == 1:
            # one late-order record carries this number: its facts
            po = po.model_copy(update={k: getattr(late[0], k) for k in _FACTS})
        elif len(late) > 1:
            many.append(label)          # never linked to one of them by guess
        else:
            # not among the orders past a stated date: the order itself, by its number
            named = _records_named(backend, who, key) if key else []
            if named and len(named) == 1:
                po = po.model_copy(update={"object_id": named[0].object_id,
                                           "open_url": named[0].open_url})
            elif named:
                many.append(label)
            else:
                unplaced.append(label)
        items.append(po)
    return items, unplaced, many, facts is not None


# ---------------------------------------------------------------------------- Team standings

def _fold(name: Any) -> str:
    return " ".join(str(name or "").split()).casefold()


def _placed(got: Mapping[str, Any], people: Iterable[Any]
            ) -> tuple[dict[str, tuple[str, int, int, str]], list[str]]:
    """The model's list placed on people: ``{key: (role, place, of, why)}`` and the rows no
    single person carries the name of (said, never guessed). The place is the row's order
    among the rows of the same role, as the model listed them."""
    by_name: dict[str, list[str]] = {}
    for p in people:
        by_name.setdefault(_fold(getattr(p, "name", "")), []).append(p.key)
    listed = rows_of(got)
    if listed is None:
        return {}, []
    roles: dict[str, list[tuple[str, str]]] = {}
    left: list[str] = []
    for row in listed[1]:
        cells = [str(c).strip() if c is not None else "" for c in row]
        name = cells[0] if cells else ""
        keys = by_name.get(_fold(name), []) if name else []
        if len(keys) != 1:
            left.append(name or "(no name)")
            continue
        role = cells[1] if len(cells) > 1 and cells[1] else "No role given"
        why = " · ".join(c for c in cells[2:] if c)
        roles.setdefault(role, []).append((keys[0], why))
    out: dict[str, tuple[str, int, int, str]] = {}
    for role, placed in roles.items():
        for place, (key, why) in enumerate(placed, start=1):
            out.setdefault(key, (role, place, len(placed), why))
    return out, left


def standings(backend: Any, who: Reader, people: list[Any]
              ) -> tuple[dict[str, m.TeamStanding], list[m.PanelAnswer]]:
    """Team's Most output and Needs support: each person's place as the model listed them
    when the reader asked, and both panels' states."""
    (output,) = serving("team.output")
    (support,) = serving("team.support")
    both = faces(backend, who, [output["id"], support["id"]])
    got_out, got_need = both[output["id"]], both[support["id"]]
    placed_out, left_out = _placed(got_out, people)
    placed_need, left_need = _placed(got_need, people)
    if left_out or left_need:
        LOG.info(json.dumps({"panel_rows_left_out": len(left_out) + len(left_need)}))
    found: dict[str, m.TeamStanding] = {}
    for key in dict.fromkeys([*placed_out, *placed_need]):
        o, n = placed_out.get(key), placed_need.get(key)
        role = (o or n)[0]
        found[key] = m.TeamStanding(
            role=role, compared_with=role,
            of=o[2] if o else None, output_rank=o[1] if o else None, why=o[3] if o else "",
            need_rank=n[1] if n else None, need_of=n[2] if n else None,
            need_why=n[3] if n else None)
    return found, [info(output["id"], got_out, left_out), info(support["id"], got_need, left_need)]


# ---------------------------------------------------------------------------- routes

def install(app: Any, backend: Any, reader: Callable[..., Reader]) -> None:
    errs = {401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
            422: {"model": m.ErrorResponse}}

    @app.post("/api/panels/{panel}/ask", response_model=m.PanelAnswer, tags=["home"],
              responses=errs)
    def panel_ask(panel: str = PathParam(pattern=PANEL_ID),
                  who: Reader = Depends(reader)) -> JSONResponse:
        """Ask a panel now, as you (you added it, or pressed Ask or Ask again): the model
        works it out from the data in the background and its answer is pinned for you."""
        got = ask(backend, who, panel)
        return JSONResponse(got.model_dump(mode="json", exclude_none=True),
                            headers={"Cache-Control": "no-store"})
