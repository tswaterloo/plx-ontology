"""Home and Insights tiles as saved questions (owner 12-08: no formulas as truth).

A tile is a question in plain words. Its answer is the Ask model's (``backend.ask``, the
same entry point the app's Ask box uses, unchanged), reasoned over what the reader may
read, with its working: the queries it ran, the sources it read, its figures and why.
The answer is pinned per reader with the data version it read and the reader's door mark.

It is asked ONLY when the person asks (owner 12-09: "only recompute when the person asks"):
they add the tile (``"first"``), change its words, press Ask again (``"asked"``), or open
their review or brief (``preset_answers``). Each is stored ``by: person``
(``TileStore.ask``); the runner asks nothing else (``person_asked``): not on a look, a data
move, an access change, a card look or the person's freshness choice (kept as their
preference, it triggers nothing). A row wanted for another reason (left from before) goes
back to what it holds, unasked (``TileStore.unwant``). A board shows "being worked out" only
while a run the person asked for is out.

The person's own pinned answer is shown to them with its as-of time whatever their door mark
now. When the mark moved it is decided again the one way a kept Ask answer is shown again
(``ask_reopen.withheld_now``); it is withheld only when that re-read positively shows they
lost what it cites (``LOST``: a source closed, a result refused, a result that reads
differently under access that keeps rows from them). Slow, unread or undecided: shown (12-09
loop: a slow re-read withheld the owner's late-PO answer, the hide asked it again, the new
answer was hidden again, $1 each). A shared tile seen by its recipient keeps the strict
check: shown only under the mark it was answered under or once decided open.

The runner asks one question at a time in the primary API process (``start``), as the
reader whose answer it is: never a tile nobody asked for, never anyone else's door. A
pinned answer is the reader's own: a shared tile shares the question only, and the
colleague's answer is asked as them.

The default questions (``tile_questions.json``) replace the formula tiles on Home (the
measure cards, Pulse, late purchase orders, the Insights lists) and on Insights (the
built-in insights); everyone is offered all of them, as words, never asked. Nobody starts with a tile (owner
12-09): the questions suggested from what a person does (``suggested``: the people map and
``tile_suggestions``) are offered beside them the same way, and a tile is only what the
person added (``ASKED``: their own and those shared with them). Evidence: isolated-fixture (``operator_api/tests/test_tiles.py``);
no live run has been made of the runner.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import threading
from collections import OrderedDict
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from fastapi import Body, Depends, Path as PathParam
from fastapi.responses import JSONResponse

from operating.saved_tiles import DEFAULT_PREFIX, TileRefused, TileStore, default_id

from . import ask_answer_cache as cache_mod
from . import models as m
from . import preset_answers, tile_presentation, tile_refresh, tile_suggestions
from .auth import Reader
from .errors import UserFacing

LOG = logging.getLogger("operator_api.tiles")
CATALOGUE = Path(__file__).with_name("tile_questions.json")
TILE_ID = r"^(d-[a-z0-9_]{1,60}|t[0-9a-f]{16})$"
_TILE_ID = re.compile(TILE_ID)
TICK_SECONDS = 30.0
# the model and effort tile runs start with; unset: the Ask's own (simple_ask.settings)
MODEL_ENV = "PLX_TILE_MODEL"
EFFORT_ENV = "PLX_TILE_EFFORT"
_NOT_FOUND = "That tile is not on your boards."
_VIEWING_AS = "Answers are not shown while viewing as someone else: each is asked as its reader."
_OTHER_DOOR = ("This answer was worked out under access that has changed since, and whether "
               "it still opens to you could not be shown, so it is not shown. Press Ask again "
               "to have it worked out for your access now.")
_DOOR_UNREAD = ("Your access could not be checked just now: your own answers show as they were "
                "last worked out; shared ones show once it is read.")
_NOT_ASKED = "Not asked yet. Press Ask again to have it worked out."
_LOST_AGAIN = " Press Ask again to have it worked out for your access now."
# what each non-view source is, in the reader's words (a view's name is its own)
_SOURCE_WORDS = {
    cache_mod.STORE_SOURCE: "everything searched or opened (mail, documents and records)",
    cache_mod.MATTERS_SOURCE: "the open matters Assist follows",
    cache_mod.OPEN_WORK_STATE_SOURCE: "your notes and opt-ins",
    cache_mod.READINGS_SOURCE: "the readings of each message",
    cache_mod.FINDINGS_SOURCE: "the findings in mail and Teams",
    cache_mod.PO_EVENTS_SOURCE: "purchase order dates from mail",
    cache_mod.DAILY_CHANGES_SOURCE: "the day's changes",
    cache_mod.AR_SNAPSHOTS_SOURCE: "the daily receivables snapshots",
    cache_mod.PROJECTS_STATE_SOURCE: "projects",
    cache_mod.WORK_LOG_SOURCE: "your work log",
    cache_mod.WORK_LOG_NON_ASK_SOURCE: "what you did in the Workbench",
}


def run_settings(environ: Mapping[str, str] = os.environ) -> Optional[tuple[str, Optional[str]]]:
    """``(model, effort)`` a tile run starts with: ``PLX_TILE_MODEL`` / ``PLX_TILE_EFFORT``,
    each falling back to the Ask's setting; None when neither is set (the Ask's own path)."""
    from . import simple_ask
    model_raw = environ.get(MODEL_ENV, "").strip().lower()
    effort_raw = environ.get(EFFORT_ENV, "").strip().lower()
    if not model_raw and not effort_raw:
        return None
    model, level = simple_ask.settings(environ)
    if model_raw:
        if simple_ask._MODEL_NAME.fullmatch(model_raw):
            model = model_raw
        else:
            LOG.warning("tiles: %s=%r is not a model name; using %s", MODEL_ENV, model_raw, model)
    if effort_raw:
        if effort_raw in simple_ask.EFFORTS:
            level = effort_raw
        else:
            LOG.warning("tiles: %s=%r is not an effort; using %s", EFFORT_ENV, effort_raw, level)
    return model, level


@lru_cache(maxsize=1)
def catalogue() -> dict[str, Any]:
    """The default questions: ``questions`` (id, group, question), offered to everyone."""
    return json.loads(CATALOGUE.read_text(encoding="utf-8"))


def source_label(source: str) -> str:
    if source.startswith(cache_mod.VIEW_PREFIX):
        return source[len(cache_mod.VIEW_PREFIX):].replace("_", " ")
    return _SOURCE_WORDS.get(source, source)


def store_of(backend: Any) -> TileStore:
    data_dir = getattr(backend, "data_dir", None)
    if data_dir is None:
        raise UserFacing("busy", "Tiles are not kept on this server.", 503)
    return TileStore(data_dir)


def _oid(reader: Reader) -> str:
    return str(getattr(reader.session, "subject_oid", None) or "").strip().lower()


def _not_own(reader: Reader) -> bool:
    """A session that is nobody's own (view-as, a canary) neither sees nor asks answers."""
    return bool(getattr(reader.session, "view_as", False)
                or getattr(reader.session, "canary", False))


# ---------------------------------------------------------------------------- the data version

def data_version(ran: Any, *, asker: Any = None, backend: Any = None, reader: Any = None,
                 before_marks: Any = None) -> tuple[Optional[dict[str, str]], str]:
    """The watermark of every source a run read, as ``(marks, why)``. The answer cache's own
    reading of the run decides the sources (``extract_sources``); an answer it would not
    keep for its own reasons (a gap said, a question asked back, an untraced figure) is
    still a tile's answer, so those are set aside here. A run whose sources cannot be told
    (a write, a tool error) is tied to the whole store's mark: it is asked again when
    anything changed. A source that moved while the run read it keeps the mark from before
    the run, so the next check asks it again. ``(None, why)`` when no mark can be read."""
    relaxed = ran
    if dataclasses.is_dataclass(ran):
        relaxed = dataclasses.replace(ran, gaps=[], clarify=None, unverified=[], check=None)
    sources, why = cache_mod.extract_sources(relaxed)
    if sources is None:
        sources = frozenset({cache_mod.STORE_SOURCE})
    marks = cache_mod.read_watermarks(sources, asker=asker, backend=backend, reader=reader)
    if marks is None:
        return None, "watermarks_unreadable"
    if isinstance(before_marks, Mapping) and before_marks is not cache_mod._HOOK_NO_SNAPSHOT:
        for src, val in list(marks.items()):
            if before_marks.get(src) != val:
                marks[src] = str(before_marks.get(src) or "moved_during_run")
    return dict(marks), why


class TileCache:
    """The answer cache a tile's ask runs with (``backend.ask(cache=...)``): it reads and
    keeps to the shared cache as any Ask does, and records the data version the answer
    read. ``fresh``: never served from the shared cache (asked again on purpose)."""

    def __init__(self, fresh: bool, own_model: bool = False) -> None:
        self.fresh = fresh
        self.own_model = own_model   # a run on the tiles' own model never feeds the Ask's cache
        self.marks: Optional[dict[str, str]] = None
        self.why = "not_recorded"

    def get(self, key: str, **kw: Any) -> tuple[Any, str]:
        if self.fresh:
            return None, "fresh"
        entry, why = cache_mod.CACHE.get(key, **kw)
        if entry is not None:
            self.marks, self.why = dict(entry.watermarks), "cached"
        return entry, why

    def put(self, key: str, *, ran: Any, asker: Any = None, backend: Any = None,
            reader: Any = None, before_marks: Any = None, **kw: Any) -> tuple[bool, str]:
        kept = (False, "tile_model") if self.own_model else cache_mod.CACHE.put(
            key, ran=ran, asker=asker, backend=backend, reader=reader,
            before_marks=before_marks, **kw)
        self.marks, self.why = data_version(ran, asker=asker, backend=backend, reader=reader,
                                            before_marks=before_marks)
        return kept


# ---------------------------------------------------------------------------- the boards

def _shared(backend: Any, who: Reader, store: TileStore) -> tuple[list[dict[str, Any]], bool]:
    """Questions colleagues shared with ``who``; ``(rows, decided)``: nothing when who may
    receive cannot be decided now (fail closed)."""
    from . import ask_share_routes
    from . import work_log as wl
    from .insights_runs import owner_oid
    work = getattr(backend, "work_log", None)
    guard = work.guard() if work is not None and hasattr(work, "guard") else None
    if guard is None or getattr(guard, "unavailable", "absent"):
        return [], False
    keys, emails = ask_share_routes.recipient_identities(backend, who)
    out = []
    for row in store.shared_with(keys, emails):
        if row["owner"] == who.key:
            continue
        oid = owner_oid(row["owner"])
        if oid is None or wl.fb.person_excluded(guard, [oid]):
            continue
        out.append(row)
    return out, True


def suggested(backend: Any, who: Reader) -> tuple[list[dict[str, Any]], Optional[str]]:
    """The questions suggested for ``who``: those a model made from what they do
    (``tile_suggestions``, kept per person and made in the background, never here) and those
    the notes about them they may read suggest (``notebook.about_person``), as tiles; second,
    why they could not be read (None when they were, whether or not there are any: an empty
    board is said by the app as a place to type a question, owner 12-08, never a paragraph
    about notes). A viewing-as or canary session names nobody of its own: none."""
    import hashlib
    from . import notebook
    if _not_own(who):
        return [], None
    tiles: list[dict[str, Any]] = []
    problem: Optional[str] = None
    oid = notebook.reader_oid(who)
    if oid:
        try:
            got = notebook.about_person(backend, who, oid)
        except Exception as error:  # noqa: BLE001 - said on the board, never a silent empty
            LOG.warning("tiles: suggested questions not read: %s", type(error).__name__)
            problem = "Your suggested questions could not be read just now."
        else:
            tiles = [{"id": default_id(q["id"]), "kind": "suggested", "question": q["question"],
                      "group": None, "place": "both", "why": q.get("why")}
                     for q in got["questions"]]
    try:
        made = store_of(backend).suggestions(who.key)
    except Exception as error:  # noqa: BLE001
        LOG.warning("tiles: made suggestions not read: %s", type(error).__name__)
        made = None
        problem = problem or "Your suggested questions could not be read just now."
    have = {t["question"].strip().lower() for t in tiles}
    for q in (made or {}).get("questions") or ():
        key = q["question"].strip().lower()
        if key in have:
            continue
        have.add(key)
        digest = hashlib.sha256(f"{who.key}|{key}".encode()).hexdigest()[:12]
        tiles.append({"id": default_id("s_" + digest), "kind": "suggested",
                      "question": q["question"], "group": None, "place": "both",
                      "why": q.get("why")})
    return tiles, problem


def visible(backend: Any, who: Reader, store: TileStore) -> tuple[dict[str, dict[str, Any]], bool]:
    """Every tile ``who`` has: the questions suggested for them and the defaults they did not
    take off, their own questions and those shared with them, by id. Second: whether shared
    tiles could be decided."""
    hidden = store.hidden(who.key)
    out: dict[str, dict[str, Any]] = {}
    for tile in suggested(backend, who)[0]:
        if tile["id"] not in hidden:
            # a suggestion is only an offer (owner 12-09: nobody starts with defaults; a tile
            # is only what the person added): it is listed as an offered question, never
            # placed on a board or asked until the person adds it as their own (``ASKED``)
            out[tile["id"]] = {**tile, "kind": "default"}
    for q in catalogue()["questions"]:
        tid = default_id(q["id"])
        if tid not in hidden:
            out[tid] = {"id": tid, "kind": "default", "question": q["question"],
                        "group": q["group"], "place": "both"}
    asked, decided = _asked(backend, who, store, hidden)
    for tid, tile in asked.items():
        if tile["kind"] == "mine":
            out[tid] = tile
        else:
            out.setdefault(tid, tile)
    return out, decided


def _asked(backend: Any, who: Reader, store: TileStore, hidden: Iterable[str]
           ) -> tuple[dict[str, dict[str, Any]], bool]:
    """The tiles ``who`` asked (``ASKED``): their own questions, then those shared with them
    and not taken off (``hidden``), by id. Second: whether shared tiles could be decided."""
    hidden = set(hidden)
    out: dict[str, dict[str, Any]] = {}
    for row in store.owned(who.key):
        out[row["id"]] = {"id": row["id"], "kind": "mine", "question": row["question"],
                          "group": None, "place": row["place"], "created": row["created"]}
    shared, decided = _shared(backend, who, store)
    for row in shared:
        if row["id"] not in hidden:
            out.setdefault(row["id"], {"id": row["id"], "kind": "shared",
                                       "question": row["question"], "group": None,
                                       "place": row["place"], "shared_by": row["shared_by"]})
    return out, decided


# the kinds of tile that are asked and placed: the person's own and those shared with them
# (an offered question, ``default``, is words only until the person adds it)
ASKED = frozenset({"mine", "shared"})


def _door(backend: Any, who: Reader) -> Optional[str]:
    return cache_mod.resolve_door_mark(getattr(backend, "agent_ask", None), who.session,
                                       backend=backend, reader=who)


def _run_door(backend: Any, who: Reader) -> Optional[str]:
    """The door mark a background run asks under. The mark is read from the doors decided
    ahead (``doors.Doors.access_mark``), which never decides one: the runner's reader is not
    a request, so its door may not be held (not decided ahead yet, or its stamp moved since).
    Then it is decided on this thread once, as a GET that finds none does
    (``Doors.decide_now``), and read again; still None: the run fails closed (12-09: a tile
    failed "your access could not be checked" while its reader's Home read the door)."""
    door = _door(backend, who)
    if door is not None:
        return door
    decide = getattr(getattr(backend, "doors", None), "decide_now", None)
    if not callable(decide):
        return None
    try:
        decide(who)
    except Exception as error:  # noqa: BLE001 - fail closed: no door, the run is not made
        LOG.warning("tiles: door not decided for a run: %s", type(error).__name__)
        return None
    return _door(backend, who)


def person_asked(reason: Any) -> bool:
    """Whether a wanted row is one the person asked for (``TileStore.ask``: ``by: person``;
    ``"asked"``: their Ask again, kept by every version). Nothing else is ever asked."""
    return isinstance(reason, Mapping) and (reason.get("by") == "person"
                                            or reason.get("why") == "asked")


def in_flight(held: Optional[Mapping[str, Any]]) -> bool:
    """A run the person asked for is wanted or out for this row."""
    return held is not None and held.get("status") in ("wanted", "asking") \
        and person_asked(held.get("reason"))


def _face(tile: Mapping[str, Any], held: Optional[Mapping[str, Any]], door: Optional[str],
          *, full: bool = False) -> dict[str, Any]:
    """A tile as the app shows it: its question and the pinned answer with its as-of and
    what changed. The reader's own answer (``mine``, a review or brief) is shown whatever
    their door mark now unless ``recheck`` found a positive loss (``LOST``); a shared
    tile's answer only under the mark it was answered under (``recheck`` restamps one
    decided open). The app says "being worked out" for ``new``, ``wanted``, ``asking`` and
    ``withheld`` with no text: those are said only while a run the person asked for is out
    (``in_flight``); otherwise a card with no answer is ``failed`` with a note."""
    out = dict(tile)
    out.update({"status": "failed", "text": None, "charts": [], "as_of": None,
                "asked_at": None, "note": _NOT_ASKED, "changed": None, "checked": None,
                "presentation": None})
    if held is None:
        return out
    running = in_flight(held)
    out["status"] = held["status"] if running else "ready" if held["status"] in (
        "wanted", "asking") else held["status"]
    out["note"] = held.get("note") or None
    answer = held.get("answer")
    if answer is None:
        if not running:
            out["status"] = "failed"
            out["note"] = out["note"] or _NOT_ASKED
        return out
    lost = held.get(_LOST_KEY)
    strict = tile.get("kind") == "shared"
    if lost or (strict and (door is None or held.get("door_mark") != door)):
        out["status"] = held["status"] if running else "failed"
        out["note"] = ("Being worked out again for your current access." if running
                       else (str(lost) + _LOST_AGAIN) if lost else _OTHER_DOOR)
        return out
    out.update({"text": answer.get("direct_answer") or "", "charts": answer.get("charts") or [],
                "as_of": held.get("as_of"), "asked_at": held.get("asked_at"),
                # how the card shows it: the model's choice, bound to its results
                # (``tile_presentation``); an answer whose block was written but not taken
                # is bound from what it kept of its run (``rebound``); None: no block
                "presentation": answer.get("presentation")
                or tile_presentation.rebound(answer),
                # what the answer rests on (its stated choices: currencies, periods, what is
                # left out), so the card says what is in its figure
                "assumptions": [a for a in ((answer.get("extras") or {}).get("assumptions")
                                            or ()) if isinstance(a, str)]})
    # an answer that chose no card (or whose choice could not be bound) shows its own lead
    # words: no table is picked for it by position (12-09: the answer's last table, 37 POs
    # "late against an estimated lead time", read as the late POs the answer said were 7)
    # the answer's own check as it ended (``ask_checking``): a tile is pinned finished, so it
    # never shows one still being checked
    checked = answer.get("checked")
    if isinstance(checked, dict) and checked.get("state"):
        out["checked"] = {k: checked.get(k) for k in ("state", "against", "why")}
    reason, before = held.get("reason") or {}, held.get("before")
    if reason.get("why") in ("data", "access", "asked") and before:
        out["changed"] = {"why": reason["why"], "how": reason.get("how"),
                          "moved": [source_label(s) for s in reason.get("moved") or ()],
                          "before_text": before.get("text"), "before_as_of": before.get("as_of"),
                          "before_asked_at": before.get("asked_at")}
    if full:
        # as people see it (``ask_plain``): no statement text, no checker; the pinned answer
        # keeps both for its reads again
        from . import ask_plain
        shown = ask_plain.for_person({k: v for k, v in answer.items() if k != tile_refresh.KEY})
        out["answer"] = shown
        out["working"] = working(shown, held.get("marks"))
    return out


def working(answer: Mapping[str, Any], marks: Optional[Mapping[str, str]]) -> dict[str, Any]:
    """How the answer was worked out, from the answer itself: every query it ran with what
    it was about and how many rows came back, its figures (``expression = value, from
    what``), the facts its call rests on, what it could not trace, and every source it read
    with the version it read."""
    queries = [{"about": c.get("about"), "query": c.get("query"), "records": c.get("records"),
                "as_of": c.get("as_of")} for c in answer.get("cited") or ()
               if isinstance(c, Mapping)]
    extras = answer.get("extras") or {}
    return {
        "queries": queries,
        "queries_more": int(answer.get("cited_more") or 0),
        "figures": list(answer.get("working") or ()),
        "reasoning": list(extras.get("why") or ()) if isinstance(extras, Mapping) else [],
        "untraced": list(answer.get("untraced") or ()),
        "sources": [{"source": s, "label": source_label(s), "version": v}
                    for s, v in sorted((marks or {}).items())],
        "definitions": list(answer.get("definitions") or ()),
    }


# what a re-read under the reader's access now must POSITIVELY show to withhold their own
# pinned answer (``ask_reopen``): a cited source closed to them, a result refused to them, a
# result that reads differently while their access keeps rows of it from them. Anything
# else (slow, unread, undecided, not kept, a table being rebuilt) shows it (owner 12-09)
_LOST_KEY = "_lost"


def _lost_reasons() -> frozenset[str]:
    from . import ask_reopen
    return ask_reopen.LOST


# a pinned answer whose re-read under the reader's moved door neither opened nor showed a
# loss (slow, unread, undecided: shown, ``_face``) is not read again on every look for this
# long (12-09: four such answers were re-read on every Home and Insights read, ~2 s each);
# a door that moves again, or a new answer, is decided afresh
UNSETTLED_SECONDS = 600.0
_UNSETTLED_KEPT = 1024
_UNSETTLED: "OrderedDict[tuple, float]" = OrderedDict()
_UNSETTLED_LOCK = threading.Lock()
# how long a page waits for its re-checks (12-18 walk: Insights a skeleton for 23.5 s while
# four own tiles were re-read under a busy Postgres, all four "not settled", so shown anyway).
# What is not decided by then is shown as an unsettled one is (``_face``: the reader's own,
# shown; a shared tile's recipient, not shown) and decided in the background; the next look
# takes the decision (``_DECIDED``)
RECHECK_WAIT_SECONDS = 1.0
_DECIDED_KEPT = 1024
# each decided re-check: (reader, tile, answer, the mark it was pinned under, the live mark)
# -> (``"open"`` or ``"lost"``, the loss's reason)
_DECIDED: "OrderedDict[tuple, tuple[str, Optional[str]]]" = OrderedDict()
# the re-checks being read now, one run per reader and live mark: a page read twice at once
# (the list and the dashboard stream) waits on the same run
_RUNNING: dict[tuple, threading.Event] = {}


def _decide(backend: Any, who: Reader, store: TileStore,
            pending: list[tuple[str, Mapping[str, Any], str, tuple]], door: str,
            budget: Any) -> dict[str, int]:
    """Each pending re-check decided the one way a kept Ask answer is shown again; every
    outcome kept (``_DECIDED`` or ``_UNSETTLED``) and logged as one line."""
    from . import ask_reopen
    counts = {"rechecked": 0, "open": 0, "lost": 0, "unsettled": 0}
    lost_reasons = _lost_reasons()
    for tid, answer, was, memo in pending:
        counts["rechecked"] += 1
        why = ask_reopen.withheld_now(backend, who, answer, budget=budget)
        if why is None:
            try:
                store.restamp(who.key, tid, door_mark=door, was=was)
            except Exception:  # noqa: BLE001 - decided open all the same; said in the log
                LOG.exception("tiles: an open re-check could not be kept on its row")
            outcome: Optional[tuple[str, Optional[str]]] = ("open", None)
            counts["open"] += 1
        elif ask_reopen.reason(why) in lost_reasons:
            # a decision outside ask_reopen.REASONS is a closed source (``reason``), never
            # "unsettled" and shown
            outcome = ("lost", ask_reopen.reason(why))
            counts["lost"] += 1
        else:
            outcome = None
            counts["unsettled"] += 1
            with _UNSETTLED_LOCK:
                _UNSETTLED[memo] = time.monotonic()
                while len(_UNSETTLED) > _UNSETTLED_KEPT:
                    _UNSETTLED.popitem(last=False)
        if outcome is not None:
            with _UNSETTLED_LOCK:
                _DECIDED[memo] = outcome
                while len(_DECIDED) > _DECIDED_KEPT:
                    _DECIDED.popitem(last=False)
    if counts["rechecked"]:
        LOG.info("tiles: %d pinned answer(s) under a moved door re-checked: %d open, %d lost, "
                 "%d not settled", counts["rechecked"], counts["open"], counts["lost"],
                 counts["unsettled"])
    return counts


def recheck(backend: Any, who: Reader, store: TileStore, held: dict[str, dict[str, Any]],
            door: Optional[str], strict: Iterable[str] = (), budget: Any = None,
            wait: Optional[float] = None) -> dict[str, int]:
    """Pinned answers read under another door mark than the reader's live one, decided again
    the one way a kept Ask answer is shown again (``ask_reopen.withheld_now``: its sources
    and query results under the reader's access now; the owner's full door reads nothing).
    One that opens is held under the live mark from here (``restamp``). One whose re-read
    positively shows a loss (``LOST``) is marked on the row (``_LOST_KEY``) and not shown,
    and nothing is asked: the person's Ask again asks it. Any other outcome leaves the row as
    it is: shown to its own reader (``_face``), not to a shared tile's recipient (``strict``:
    those tile ids). Never wants a run (12-09: the withhold-and-re-ask loop).

    The page waits ``wait`` seconds at most (``RECHECK_WAIT_SECONDS``) for the re-reads, which
    run on (one run per reader and live mark) and are kept: a row not decided by then stays
    as it is, exactly as an unsettled one, and the next look takes the decision."""
    import contextvars
    counts = {"rechecked": 0, "open": 0, "lost": 0, "unsettled": 0, "deciding": 0}
    if door is None:
        return counts
    strict = set(strict)
    pending: list[tuple[str, Mapping[str, Any], str, tuple]] = []
    rows: dict[str, tuple] = {}
    now = time.monotonic()
    for tid, row in held.items():
        answer, was = row.get("answer"), row.get("door_mark")
        if answer is None or not was or was == door:
            continue
        memo = (who.key, tid, str(answer.get("answer_id") or ""), was, door)
        rows[tid] = memo
        with _UNSETTLED_LOCK:
            decided = _DECIDED.get(memo)
            at = _UNSETTLED.get(memo)
        if decided is None and not (at is not None and now - at < UNSETTLED_SECONDS):
            pending.append((tid, answer, was, memo))
    if pending:
        run = (who.key, door, tuple(sorted(p[3] for p in pending)))
        with _UNSETTLED_LOCK:
            done = _RUNNING.get(run)
            start = done is None
            if start:
                done = _RUNNING[run] = threading.Event()

        def work() -> None:
            try:
                _decide(backend, who, store, pending, door, budget)
            except Exception:  # noqa: BLE001 - every row stays as it is (unsettled); said
                LOG.exception("tiles: pinned answers under a moved door not re-checked")
            finally:
                with _UNSETTLED_LOCK:
                    _RUNNING.pop(run, None)
                done.set()
        if start:
            ctx = contextvars.copy_context()
            threading.Thread(target=ctx.run, args=(work,), name="tiles-recheck",
                             daemon=True).start()
        limit = RECHECK_WAIT_SECONDS if wait is None else wait
        if not done.wait(limit):
            LOG.info("tiles: %d re-check(s) not decided in %.1f s: shown as before, decided "
                     "in the background", len(pending), limit)
    for tid, memo in rows.items():
        with _UNSETTLED_LOCK:
            decided = _DECIDED.get(memo)
            at = _UNSETTLED.get(memo)
        row = held[tid]
        if decided is None:
            if at is not None:
                counts["unsettled"] += 1
            else:
                counts["deciding"] += 1
            continue
        counts["rechecked"] += 1
        if decided[0] == "open":
            row["door_mark"] = door
            counts["open"] += 1
        else:
            row[_LOST_KEY] = decided[1]
            counts["lost"] += 1
    if strict and counts["deciding"] + counts["unsettled"]:
        LOG.info("tiles: shared: %d not shown under a moved door until decided",
                 sum(1 for t in strict if t in held and held[t].get("door_mark") != door))
    return counts


def _faces(backend: Any, who: Reader, store: TileStore, tiles: Mapping[str, Mapping[str, Any]]
           ) -> tuple[list[dict[str, Any]], Optional[str]]:
    """``tiles`` as the app shows them to ``who`` (``_face``), each with the answer pinned
    for them (re-checked when their door moved, ``recheck``); second, the board's note (viewing
    as someone, or their access unread). Nobody's own session (view-as, canary) sees none."""
    own = not _not_own(who)
    door = _door(backend, who) if own else None
    held = store.answers(who.key, tiles) if own else {}
    if own:
        recheck(backend, who, store, held, door,
                strict=[t for t, f in tiles.items() if f["kind"] == "shared"])
    note = None
    if not own:
        note = _VIEWING_AS
    elif door is None:
        note = _DOOR_UNREAD
    return [_face(t, held.get(tid), door) for tid, t in tiles.items()], note


def asked_faces(backend: Any, who: Reader) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Only the tiles ``who`` asked (``ASKED``: their own, then those shared with them) as
    the app shows them, and the board's note: what Home's cards and Insights list (owner
    12-09: nothing preloaded, no catalogue). Nothing is asked here. A session that is nobody's
    own (view-as, canary) has none: each answer is its own reader's."""
    if _not_own(who):
        return [], _VIEWING_AS
    store = store_of(backend)
    tiles, _decided = _asked(backend, who, store, store.hidden(who.key))
    return _faces(backend, who, store, tiles)


def board(backend: Any, who: Reader) -> dict[str, Any]:
    store = store_of(backend)
    tiles, decided = visible(backend, who, store)
    faces, note = _faces(backend, who, store, tiles)
    cat = catalogue()
    groups: list[str] = []
    for q in cat["questions"]:
        if q["group"] not in groups:
            groups.append(q["group"])
    _mine, why_none = suggested(backend, who)
    return {"tiles": faces, "groups": groups, "note": note, "suggested_note": why_none,
            "shared_decided": decided,
            # how fresh this reader keeps their tiles: their stated preference, kept; it asks
            # nothing (owner 12-09: only the person asks)
            "freshness": None if _not_own(who) else store.freshness(who.key),
            "freshness_choices": list(tile_refresh.FRESHNESS)}


# ---------------------------------------------------------------------------- the runner

def _readers(backend: Any) -> dict[str, Reader]:
    """Signed-in employees by object id (as the recurring runner reads them)."""
    known = getattr(backend, "known_readers", None)
    identity_for = getattr(backend, "identity_for", None)
    if not callable(known) or not callable(identity_for):
        return {}
    out: dict[str, Reader] = {}
    for oid, held in known().items():
        try:
            if backend.revoked(str(held["ref"])):
                continue
            out[str(oid).lower()] = Reader(identity_for(oid, int(held["exp"])),
                                           backend.reader_mode, "", None)
        except Exception as error:  # noqa: BLE001 - that reader's tiles wait for the next tick
            LOG.warning("tiles: reader not resolved: %s", type(error).__name__)
    return out


def _consume(events: Iterable[tuple[str, Any]],
             moved: Optional[Callable[[], None]] = None) -> Any:
    answer = None
    for event, payload in events:
        if moved is not None:
            moved()
        if event == "answer":
            answer = payload
    return answer


class _Heartbeat:
    """Beats on a claimed row while its run is alive and its session still moves (an event
    within the Ask's stall window, ``ask_runs.stall_seconds``): such a run is never taken
    from it and asked a second time. A run whose session has not moved for the stall window
    stops beating (logged): after ``STALE_CLAIM_SECONDS`` more the row is asked again."""

    def __init__(self, store: TileStore, reader: str, tile_id: str,
                 every: Optional[float] = None, stall: Optional[float] = None) -> None:
        from operating.saved_tiles import HEARTBEAT_SECONDS
        from .ask_runs import stall_seconds
        self.store, self.reader, self.tile_id = store, reader, tile_id
        self.every = HEARTBEAT_SECONDS if every is None else every
        self.stall = stall_seconds() if stall is None else stall
        self.last = time.monotonic()
        self.beats = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="tile-heartbeat", daemon=True)

    def moved(self) -> None:
        self.last = time.monotonic()

    def _run(self) -> None:
        while not self._stop.wait(self.every):
            quiet = time.monotonic() - self.last
            if quiet > self.stall:
                LOG.warning(json.dumps({"tile_run_stalled": round(quiet), "beats": self.beats}))
                return
            try:
                if self.store.beat(self.reader, self.tile_id):
                    self.beats += 1
            except Exception as error:  # noqa: BLE001 - the next beat tries again; said
                LOG.warning(json.dumps({"tile_heartbeat_failed": type(error).__name__}))

    def __enter__(self) -> "_Heartbeat":
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


def ask_one(backend: Any, store: TileStore, reader: Reader, row: Mapping[str, Any]) -> str:
    """Ask one claimed tile as ``reader`` and pin the answer; returns what happened. Every
    write names the words it asked: a question changed while the run was out (``edit``)
    takes nothing from it (logged, never pinned to the new words)."""
    tile_id, question = row["tile_id"], row["question"]
    asked = {"question": question}
    started = time.monotonic()

    def kept(wrote: bool, what: str) -> str:
        if not wrote:
            LOG.info("tiles: a run's %s was not kept: the tile's question changed while it "
                     "ran", what)
            return "question_changed"
        return what
    reason = row.get("reason") or {}
    door = _run_door(backend, reader)
    if door is None:
        return kept(store.failed(reader.key, tile_id, "Your access could not be checked, so "
                                 "it was not asked. Press Ask again to try again.",
                                 reason=_failed(reason, "door_unread"), **asked),
                    "door_unread")
    preset = preset_answers.is_preset(tile_id)
    try:
        # a weekly review or meeting brief: its own question (and record); shown whole as an
        # Ask answer, so no card is asked for (``preset_answers``)
        asking = preset_answers.request(tile_id, question) if preset \
            else m.AskRequest(question=question)
    except preset_answers.Refused as refused:
        LOG.warning(json.dumps({"tile_refresh": "preset_refused", "why": str(refused)}))
        return kept(store.failed(reader.key, tile_id, "Not answered: this review or brief "
                                 "could not be asked.", reason=_failed(reason, "refused"),
                                 **asked), "refused")
    chosen = run_settings()
    recorder = TileCache(fresh=reason.get("why") == "asked",
                         own_model=chosen is not None)
    try:
        with _Heartbeat(store, reader.key, tile_id) as heart:
            answer = _consume(backend.ask(reader, asking, cache=recorder, quiet=True,
                                          run_settings=chosen,
                                          tile="answer" if preset else True), heart.moved)
    except UserFacing as refused:
        if refused.code in ("busy", "ask_busy"):
            return kept(store.waiting(reader.key, tile_id, "Waiting for a free assistant.",
                                      **asked), "busy")
        return kept(store.failed(reader.key, tile_id, f"Not answered: {refused.message}",
                                 marks=_store_mark(backend, reader),
                                 reason=_failed(reason, "refused"), **asked), "refused")
    except Exception as error:  # noqa: BLE001 - said on the tile; the person asks it again
        LOG.warning("tiles: ask failed: %s", type(error).__name__)
        return kept(store.failed(reader.key, tile_id, "Not answered: the run failed.",
                                 marks=_store_mark(backend, reader),
                                 reason=_failed(reason, "failed"), **asked), "failed")
    why = _not_a_tile_answer(answer)
    if why:
        # the model answered, with what a tile does not show: said on the tile
        return kept(store.failed(reader.key, tile_id, why, marks=_store_mark(backend, reader),
                                 **asked), "not_an_answer")
    marks = recorder.marks
    if marks is None:   # the cache path did not run (switched off, a memory line): whole store
        marks = _store_mark(backend, reader)
    payload = answer.model_dump(mode="json", exclude_none=True)
    payload["tile_look"] = tile_presentation.LOOK   # the card look it was made for
    replay = tile_refresh.take(payload.get("answer_id"))
    if replay is not None:
        payload[tile_refresh.KEY] = replay
    _asked_cost(payload.get("answer_id"), reason, started)
    as_of = (payload.get("freshness") or {}).get("as_of")
    pinned = store.pin(reader.key, tile_id, answer=payload, marks=marks, door_mark=door,
                       as_of=as_of, note="",
                       reason={**reason, "how": "asked"} if reason else None, **asked)
    if pinned and marks and not preset:
        _offer(backend, store, reader, question, payload, marks, as_of)
    return kept(pinned, "pinned")


def _failed(reason: Mapping[str, Any], code: str) -> dict[str, Any]:
    """The reason a failed run leaves on its row: why it was wanted, and ``failed`` (the
    code). Nothing asks it again but the person (Ask again)."""
    return {**{k: v for k, v in reason.items() if k not in ("failed", "how")},
            "why": reason.get("why") or "first", "failed": code}


def _asked_cost(answer_id: Any, reason: Mapping[str, Any], started: float) -> None:
    """The full run's cost line (``tile_refresh.cost_line``), as the run stated it."""
    from decimal import Decimal, InvalidOperation
    from . import answer_cost
    got = answer_cost.take(str(answer_id or "")) or {}
    try:
        spent = Decimal(str(got["cost_usd_estimate"])) if "cost_usd_estimate" in got else None
    except InvalidOperation:
        spent = None
    tile_refresh.cost_line("asked", str(reason.get("why") or "first"), spent,
                           time.monotonic() - started, model_why=reason.get("full"))


def _offer(backend: Any, store: TileStore, reader: Reader, question: str,
           payload: Mapping[str, Any], marks: Mapping[str, str], as_of: Optional[str]) -> None:
    """Keep a pinned answer for the readers alike (``tile_refresh.share_key``) when it may
    serve them (``tile_refresh.shareable``); a failure only means it is not shared (logged)."""
    try:
        key = tile_refresh.share_key(backend, reader, question)
        if key is not None and tile_refresh.shareable(backend, reader, payload):
            store.share_answer(key, question=question, answer=dict(payload), marks=dict(marks),
                        as_of=as_of)
    except Exception as error:  # noqa: BLE001 - not shared; said in the log
        LOG.warning(json.dumps({"tile_refresh": "not_shared", "why": type(error).__name__}))


def from_shared(backend: Any, store: TileStore, reader: Reader, row: Mapping[str, Any],
                door: str) -> bool:
    """Pin the answer a reader alike already has (``share_key``) when every source it read
    is, for this reader, at the version it was read at; True when pinned."""
    key = tile_refresh.share_key(backend, reader, row["question"])
    held = store.shared_answer(key) if key is not None else None
    if held is None or held.get("question") != row["question"] or not held.get("marks"):
        return False
    now = cache_mod.read_watermarks(held["marks"].keys(),
                                    asker=getattr(backend, "agent_ask", None),
                                    backend=backend, reader=reader)
    if now is None or any(now.get(s) != v for s, v in held["marks"].items()):
        return False
    reason = {**(row.get("reason") or {}), "how": "shared"}
    if store.pin(reader.key, row["tile_id"], answer=held["answer"], marks=held["marks"],
                 door_mark=door, as_of=held.get("as_of"), question=row["question"],
                 reason=reason):
        tile_refresh.cost_line("shared", str(reason.get("why") or "first"), None, 0.0)
        return True
    return False


def _store_mark(backend: Any, reader: Reader) -> Optional[dict[str, str]]:
    return cache_mod.read_watermarks([cache_mod.STORE_SOURCE],
                                     asker=getattr(backend, "agent_ask", None),
                                     backend=backend, reader=reader)


def _not_a_tile_answer(answer: Any) -> str:
    """Why an Ask result cannot be pinned as a tile's answer ('' when it can)."""
    if answer is None:
        return "Not answered: no answer came back."
    instruction = getattr(answer, "instruction", None)
    if (instruction is not None and getattr(instruction, "status", None) == "route") \
            or getattr(answer, "prepared", None) or getattr(answer, "drafts", None) \
            or getattr(answer, "documents", None):
        return ("This question asks for work to be done, which a tile does not do on its own. "
                "Ask it in Ask instead.")
    unavailable = getattr(answer, "assistant_unavailable", None)
    if unavailable:
        return f"Not answered: {unavailable}"
    if not str(getattr(answer, "direct_answer", "") or "").strip():
        return "Not answered: the answer came back empty."
    return ""


def run_due(backend: Any, now: Optional[float] = None) -> dict[str, int]:
    """One pass: ask every tile the person asked for (``person_asked``) whose reader is
    signed in, one at a time. Nothing else is asked or checked: a row wanted for any other
    reason goes back to what it holds, unasked (``TileStore.unwant``, counted)."""
    if getattr(backend, "data_dir", None) is None:
        return {}
    store = TileStore(backend.data_dir)
    counts = {"asked": 0, "waiting": 0}
    wanted = store.wanted(now)
    if not wanted:
        return counts
    readers: Optional[dict[str, Reader]] = None
    for row in wanted:
        if not person_asked(row.get("reason")):
            store.unwant(row["reader"], row["tile_id"], _NOT_ASKED)
            LOG.info(json.dumps({"tile_refresh": "not_asked",
                                 "why": str((row.get("reason") or {}).get("why") or "")}))
            counts["not_asked"] = counts.get("not_asked", 0) + 1
            continue
        if readers is None:
            readers = _readers(backend)
        reader = readers.get(row["oid"])
        if reader is None or reader.key != row["reader"]:
            counts["waiting"] += 1
            continue
        from . import panel_answers
        if not preset_answers.is_preset(row["tile_id"]) \
                and not panel_answers.is_panel_tile(row["tile_id"]):
            # a review or brief, or a screen's panel (``panel_answers``), is the reader's own
            # by being its reader; any other tile must still be on their boards
            tiles, _decided = visible(backend, reader, store)
            if row["tile_id"] not in tiles:
                store.hide(reader.key, row["tile_id"])   # removed or unshared: its answer goes
                continue
            if tiles[row["tile_id"]]["kind"] not in ASKED:
                # an offered question is words only until the person adds it: never asked
                store.unwant(reader.key, row["tile_id"], _NOT_ASKED)
                counts["offered"] = counts.get("offered", 0) + 1
                continue
        if not store.claim(row, now):
            continue
        how = _settled(backend, store, reader, row)
        if how:
            counts[how] = counts.get(how, 0) + 1
            continue
        ask_one(backend, store, reader, row)
        counts["asked"] += 1
    return counts


def _settled(backend: Any, store: TileStore, reader: Reader, row: dict[str, Any]) -> str:
    """A first answer to a tile the person added, taken at no cost from a reader alike when
    one is at the data version it read (``from_shared``); '' when it is to be asked in full.
    The person's own Ask again always asks in full."""
    reason = row.get("reason") or {}
    if reason.get("why") == "asked" or preset_answers.is_preset(row["tile_id"]):
        return ""
    door = _run_door(backend, reader)
    if door is None:
        return ""
    try:
        if from_shared(backend, store, reader, row, door):
            return "shared"
    except Exception as error:  # noqa: BLE001 - asked in full; said in the log
        LOG.warning(json.dumps({"tile_refresh": "failed", "why": type(error).__name__}))
    return ""


def start(backend: Any) -> None:
    """The background runner (the primary process only, as the recurring runs)."""
    if getattr(backend, "_tiles_thread", None) is not None:
        return
    if getattr(backend, "data_dir", None) is not None:
        try:
            freed = TileStore(backend.data_dir).release_claims()
        except Exception as error:  # noqa: BLE001 - the stale-claim rule still frees them
            LOG.warning("tiles: claims left by a stopped run not released: %s",
                        type(error).__name__)
        else:
            if freed:
                LOG.info("tiles: %d tile(s) a stopped run held are asked again", freed)

    def loop() -> None:
        stopped = threading.Event()
        while not stopped.wait(TICK_SECONDS):
            try:
                run_due(backend)
            except Exception:  # noqa: BLE001 - the next pass tries again
                LOG.exception("tile runs failed")
            try:
                tile_suggestions.refresh_due(backend, _readers(backend))
            except Exception:  # noqa: BLE001 - the next pass tries again
                LOG.exception("tile suggestions failed")

    backend._tiles_thread = threading.Thread(target=loop, name="tile-runs", daemon=True)
    backend._tiles_thread.start()


# ---------------------------------------------------------------------------- routes

def install(app: Any, backend: Any, reader: Callable[..., Reader]) -> None:
    errs = {401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
            422: {"model": m.ErrorResponse}}
    sent = {"Cache-Control": "no-store"}

    def _mine(who: Reader, tile_id: str) -> dict[str, Any]:
        tiles, _ = visible(backend, who, store_of(backend))
        if tile_id not in tiles:
            raise UserFacing("not_found", _NOT_FOUND, 404)
        return tiles[tile_id]

    @app.get("/api/tiles", tags=["tiles"], responses=errs)
    def tiles_board(who: Reader = Depends(reader)) -> JSONResponse:
        """Your tiles (the default questions, your own and those shared with you), each with
        its pinned answer when it was answered under your current access."""
        return JSONResponse(board(backend, who), headers=sent)

    @app.put("/api/tiles/freshness", tags=["tiles"], responses=errs)
    def tiles_freshness(freshness: str = Body(..., embed=True),
                        who: Reader = Depends(reader)) -> JSONResponse:
        """How fresh your tiles are kept: ``live`` (each time you look and the data moved),
        ``hourly`` or ``morning`` (once a day, your first look). Asked once, remembered."""
        # (the description is the frozen app's contract; since 12-09 the choice is kept as
        # the person's preference and asks nothing: only the person asks, ``run_due``)
        if _not_own(who):
            raise UserFacing("invalid_request", "Choose this as yourself, not while viewing "
                             "as someone else.", 422)
        try:
            store_of(backend).set_freshness(who.key, freshness)
        except TileRefused as refused:
            raise UserFacing("invalid_request", str(refused), 422) from None
        return JSONResponse({"freshness": freshness}, headers=sent)

    @app.get("/api/tiles/{tile_id}", tags=["tiles"], responses=errs)
    def tile_open(tile_id: str = PathParam(pattern=TILE_ID),
                  who: Reader = Depends(reader)) -> JSONResponse:
        """One tile with its whole answer and how it was worked out."""
        tile = _mine(who, tile_id)
        if _not_own(who):
            return JSONResponse({**_face(tile, None, None), "note": _VIEWING_AS}, headers=sent)
        store = store_of(backend)
        held = store.answer(who.key, tile_id)
        door = _door(backend, who)
        if held is not None:
            recheck(backend, who, store, {tile_id: held}, door,
                    strict=[tile_id] if tile["kind"] == "shared" else ())
        out = _face(tile, held, door, full=True)
        if door is None:
            out["note"] = _DOOR_UNREAD
        return JSONResponse(out, headers=sent)

    @app.post("/api/tiles/seen", tags=["tiles"], responses=errs)
    def tiles_seen(ids: list[str] = Body(..., embed=True),
                   who: Reader = Depends(reader)) -> JSONResponse:
        """The tiles now on your screen: one never answered is asked in the background; one
        answered is checked against the data it read."""
        if _not_own(who):
            return JSONResponse({"wanted": 0}, headers=sent)
        oid = _oid(who)
        if not oid:
            raise UserFacing("invalid_request",
                             "Tiles are asked as you; this sign-in names no one.", 422)
        store = store_of(backend)
        tiles, _ = visible(backend, who, store)
        picked = [(i, tiles[i]["question"]) for i in dict.fromkeys(ids)
                  if i in tiles and tiles[i]["kind"] in ASKED]
        # (the description is the frozen app's contract; since 12-09 a look only records
        # that it was seen and asks nothing: only the person asks, ``TileStore.ask``)
        store.seen(who.key, oid, picked)
        return JSONResponse({"wanted": 0}, headers=sent)

    @app.post("/api/tiles", tags=["tiles"], responses=errs)
    def tile_add(question: str = Body(..., embed=True), place: str = Body("home", embed=True),
                 who: Reader = Depends(reader)) -> JSONResponse:
        """Add a tile: a question of yours, answered in the background and pinned."""
        if _not_own(who):
            raise UserFacing("invalid_request", "Add tiles as yourself, not while viewing as "
                             "someone else.", 422)
        store = store_of(backend)
        try:
            row = store.add(who.key, question, place)
        except TileRefused as refused:
            raise UserFacing("invalid_request", str(refused), 422) from None
        oid = _oid(who)
        if oid:   # the person added it: asked once (``"first"``)
            store.ask(who.key, oid, row["id"], row["question"], "first")
        tile = {"id": row["id"], "kind": "mine", "question": row["question"], "group": None,
                "place": row["place"], "created": row["created"]}
        return JSONResponse(_face(tile, store.answer(who.key, row["id"]), None), headers=sent)

    @app.patch("/api/tiles/{tile_id}", tags=["tiles"], responses=errs)
    def tile_edit(tile_id: str = PathParam(pattern=TILE_ID),
                  question: str = Body(..., embed=True),
                  who: Reader = Depends(reader)) -> JSONResponse:
        """Change a tile's question. Your own is changed in place, and every answer to its
        old words goes (asked afresh as each reader); a suggested or shared one becomes your
        own question with the new words, on the same board, and the original is taken off."""
        if _not_own(who):
            raise UserFacing("invalid_request", "Change tiles as yourself, not while viewing "
                             "as someone else.", 422)
        tile = _mine(who, tile_id)
        store = store_of(backend)
        try:
            if tile["kind"] == "mine":
                row = store.edit(who.key, tile_id, question)
                if row is None:
                    raise UserFacing("not_found", _NOT_FOUND, 404)
            else:
                place = "insights" if tile.get("place") == "insights" else "home"
                row = store.add(who.key, question, place)
                store.hide(who.key, tile_id)
        except TileRefused as refused:
            raise UserFacing("invalid_request", str(refused), 422) from None
        oid = _oid(who)
        if oid:   # the person changed its words: asked once for them
            store.ask(who.key, oid, row["id"], row["question"], "first")
        face = {"id": row["id"], "kind": "mine", "question": row["question"], "group": None,
                "place": row["place"], "created": row["created"]}
        return JSONResponse(_face(face, store.answer(who.key, row["id"]), None), headers=sent)

    @app.delete("/api/tiles/{tile_id}", tags=["tiles"], responses=errs)
    def tile_remove(tile_id: str = PathParam(pattern=TILE_ID),
                    who: Reader = Depends(reader)) -> JSONResponse:
        """Take a tile off your boards: your own question is deleted with its shares; a
        default or shared one is hidden for you."""
        tile = _mine(who, tile_id)
        store = store_of(backend)
        if tile["kind"] == "mine":
            store.remove(who.key, tile_id)
        else:
            store.hide(who.key, tile_id)
        return JSONResponse({"removed": True}, headers=sent)

    @app.post("/api/tiles/{tile_id}/show", tags=["tiles"], responses=errs)
    def tile_show(tile_id: str = PathParam(pattern=TILE_ID),
                  who: Reader = Depends(reader)) -> JSONResponse:
        """Put back a default tile you took off."""
        if not tile_id.startswith(DEFAULT_PREFIX) or not (
                any(default_id(q["id"]) == tile_id for q in catalogue()["questions"])
                or any(t["id"] == tile_id for t in suggested(backend, who)[0])):
            raise UserFacing("not_found", _NOT_FOUND, 404)
        store_of(backend).unhide(who.key, tile_id)
        return JSONResponse({"shown": True}, headers=sent)

    @app.post("/api/tiles/{tile_id}/again", tags=["tiles"], responses=errs)
    def tile_again(tile_id: str = PathParam(pattern=TILE_ID),
                   who: Reader = Depends(reader)) -> JSONResponse:
        """Ask this tile again now (in the background), whether or not its data moved."""
        tile = _mine(who, tile_id)
        if _not_own(who):
            raise UserFacing("invalid_request", _VIEWING_AS, 422)
        store = store_of(backend)
        oid = _oid(who)
        if store.answer(who.key, tile_id) is None and not oid:
            raise UserFacing("invalid_request",
                             "Tiles are asked as you; this sign-in names no one.", 422)
        # the person asked: the one way a tile is asked again (owner 12-09)
        store.ask(who.key, oid, tile_id, tile["question"], "asked")
        return JSONResponse({"asking": True}, headers=sent)

    @app.get("/api/tiles/{tile_id}/shares", tags=["tiles"], responses=errs)
    def tile_shares(tile_id: str = PathParam(pattern=TILE_ID),
                    who: Reader = Depends(reader)) -> JSONResponse:
        """Who you shared one of your own tiles with."""
        tile = _mine(who, tile_id)
        if tile["kind"] != "mine":
            raise UserFacing("not_found", _NOT_FOUND, 404)
        rows = store_of(backend).shares_of(who.key, tile_id)
        return JSONResponse({"shares": [{"recipient_key": r["recipient_key"],
                                         "recipient_name": r["recipient_name"],
                                         "at": r["at"]} for r in rows]}, headers=sent)

    @app.post("/api/tiles/{tile_id}/share", tags=["tiles"], responses=errs)
    def tile_share(tile_id: str = PathParam(pattern=TILE_ID),
                   to: str = Body(..., embed=True), who: Reader = Depends(reader)) -> JSONResponse:
        """Share one of your own tiles' question with a colleague: their answer is asked as
        them, through their own access, never yours."""
        from . import ask_share_routes
        tile = _mine(who, tile_id)
        if tile["kind"] != "mine":
            raise UserFacing("not_found", _NOT_FOUND, 404)
        work = getattr(backend, "work_log", None)
        guard = work.guard() if work is not None and hasattr(work, "guard") else None
        if guard is None or getattr(guard, "unavailable", "absent"):
            raise UserFacing("share_paused", "Sharing is paused while access rules cannot "
                             "be verified.", 403)
        resolved = ask_share_routes._resolve_colleague(backend, who, to, guard)
        if resolved is None:
            raise UserFacing("share_colleague_unavailable", "That colleague cannot be found "
                             "among the people you can share with.", 404)
        col_key, col_email, col_name, col_oid = resolved
        store_of(backend).share(who.key, tile_id, recipient_key=col_key,
                                recipient_email=col_email, recipient_name=col_name,
                                recipient_oid=col_oid, owner_name=who.display_name or "")
        return tile_shares(tile_id, who)

    @app.delete("/api/tiles/{tile_id}/share/{recipient_key}", tags=["tiles"], responses=errs)
    def tile_unshare(recipient_key: str, tile_id: str = PathParam(pattern=TILE_ID),
                     who: Reader = Depends(reader)) -> JSONResponse:
        """Stop sharing one of your tiles with a colleague."""
        if not store_of(backend).unshare(who.key, tile_id, recipient_key):
            raise UserFacing("not_found", "That share was not found.", 404)
        return tile_shares(tile_id, who)
