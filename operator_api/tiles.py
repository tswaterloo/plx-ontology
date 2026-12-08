"""Home and Insights tiles as saved questions (owner 12-08: no formulas as truth).

A tile is a question in plain words. Its answer is the Ask model's (``backend.ask``, the
same entry point the app's Ask box uses, unchanged), reasoned over what the reader may
read, with its working: the queries it ran, the sources it read, its figures and why.
The answer is pinned per reader with the data version it read (the watermark of every
view and store source the run read: ``ask_answer_cache.extract_sources`` and
``read_watermarks``, the stamps the views and records already carry) and the reader's
door mark. It is shown at once, and asked again in the background, off the request path,
only when:

* the reader saw it (``POST /api/tiles/seen``) and a source it read has moved since it
  was answered (``reason.why = "data"``, with the moved sources: what changed and why);
* the reader's access changed (the door mark differs: the pinned answer is withheld at
  once, never shown under the new access, and asked again: ``"access"``);
* the reader asks for it again (``"asked"``), or it was never answered (``"first"``).

The runner asks one question at a time in the primary API process (``start``), as the
reader whose answer it is: never a tile nobody looked at, never anyone else's door. A
pinned answer is the reader's own: a shared tile shares the question only, and the
colleague's answer is asked as them.

The default questions (``tile_questions.json``) replace the formula tiles on Home (the
measure cards, Pulse, late purchase orders, the Insights lists) and on Insights (the
built-in insights); everyone is offered all of them. Which questions a person starts with
is their own: the questions the people map suggests from what they do (``suggested``,
``operator_api.people_map``; a tile ``d-p_<digest>``), never a department's or a title's.
Someone with no notes yet starts with none, and the board says why. Evidence: isolated-fixture (``operator_api/tests/test_tiles.py``);
no live run has been made of the runner.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from fastapi import Body, Depends, Path as PathParam
from fastapi.responses import JSONResponse

from operating.saved_tiles import DEFAULT_PREFIX, TileRefused, TileStore, default_id

from . import ask_answer_cache as cache_mod
from . import models as m
from .auth import Reader
from .errors import UserFacing

LOG = logging.getLogger("operator_api.tiles")
CATALOGUE = Path(__file__).with_name("tile_questions.json")
TILE_ID = r"^(d-[a-z0-9_]{1,60}|t[0-9a-f]{16})$"
_TILE_ID = re.compile(TILE_ID)
TICK_SECONDS = 30.0
# a tile whose data moved is asked again at most once in this long (per reader); an access
# change, a reader's own "Ask again" and a first answer are never held
REASK_MIN_ENV = "PLX_TILE_REASK_MIN_S"
REASK_MIN_SECONDS = 7200.0
# the model and effort tile runs start with; unset: the Ask's own (simple_ask.settings)
MODEL_ENV = "PLX_TILE_MODEL"
EFFORT_ENV = "PLX_TILE_EFFORT"
_NOT_FOUND = "That tile is not on your boards."
_VIEWING_AS = "Answers are not shown while viewing as someone else: each is asked as its reader."
_DOOR_UNREAD = ("Your access could not be checked just now, so no answer is shown. It shows "
                "again once your access is read.")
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


def reask_min_seconds(environ: Mapping[str, str] = os.environ) -> float:
    raw = environ.get(REASK_MIN_ENV, "").strip()
    try:
        value = float(raw) if raw else REASK_MIN_SECONDS
    except ValueError:
        LOG.warning("tiles: %s=%r is not a number; using %s s", REASK_MIN_ENV, raw,
                    REASK_MIN_SECONDS)
        return REASK_MIN_SECONDS
    return max(0.0, value)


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


_NO_SUGGESTIONS = ("No questions are suggested for you yet: they come from what the Workbench "
                   "has noted about your work, and nothing is noted yet.")


def suggested(backend: Any, who: Reader) -> tuple[list[dict[str, Any]], Optional[str]]:
    """The questions suggested for ``who`` from the notes about them they may read
    (``notebook.about_person``), as tiles; second, why there are none (None when there are).
    A viewing-as or canary session names nobody of its own: none."""
    from . import notebook
    if _not_own(who):
        return [], None
    oid = notebook.reader_oid(who)
    if not oid:
        return [], _NO_SUGGESTIONS
    try:
        got = notebook.about_person(backend, who, oid)
    except Exception as error:  # noqa: BLE001 - said on the board, never a silent empty
        LOG.warning("tiles: suggested questions not read: %s", type(error).__name__)
        return [], "Your suggested questions could not be read just now."
    tiles = [{"id": default_id(q["id"]), "kind": "suggested", "question": q["question"],
              "group": None, "place": "both", "why": q.get("why")} for q in got["questions"]]
    return tiles, None if tiles else _NO_SUGGESTIONS


def visible(backend: Any, who: Reader, store: TileStore) -> tuple[dict[str, dict[str, Any]], bool]:
    """Every tile ``who`` has: the questions suggested for them and the defaults they did not
    take off, their own questions and those shared with them, by id. Second: whether shared
    tiles could be decided."""
    hidden = store.hidden(who.key)
    out: dict[str, dict[str, Any]] = {}
    for tile in suggested(backend, who)[0]:
        if tile["id"] not in hidden:
            out[tile["id"]] = tile
    for q in catalogue()["questions"]:
        tid = default_id(q["id"])
        if tid not in hidden:
            out[tid] = {"id": tid, "kind": "default", "question": q["question"],
                        "group": q["group"], "place": "both"}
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


def _door(backend: Any, who: Reader) -> Optional[str]:
    return cache_mod.resolve_door_mark(getattr(backend, "agent_ask", None), who.session,
                                       backend=backend, reader=who)


def _face(tile: Mapping[str, Any], held: Optional[Mapping[str, Any]], door: Optional[str],
          *, full: bool = False) -> dict[str, Any]:
    """A tile as the app shows it: its question and, when the pinned answer was answered
    under the reader's current access, the answer, its as-of and what changed."""
    out = dict(tile)
    out.update({"status": "new", "text": None, "charts": [], "as_of": None, "asked_at": None,
                "note": None, "changed": None, "checked": None})
    if held is None:
        return out
    out["status"] = held["status"]
    out["note"] = held.get("note") or None
    answer = held.get("answer")
    if answer is None:
        return out
    if door is None or held.get("door_mark") != door:
        out["status"] = "asking" if held["status"] in ("wanted", "asking") else "withheld"
        out["note"] = "Being worked out again for your current access."
        return out
    out.update({"text": answer.get("direct_answer") or "", "charts": answer.get("charts") or [],
                "as_of": held.get("as_of"), "asked_at": held.get("asked_at")})
    # the answer's own check as it ended (``ask_checking``): a tile is pinned finished, so it
    # never shows one still being checked
    checked = answer.get("checked")
    if isinstance(checked, dict) and checked.get("state"):
        out["checked"] = {k: checked.get(k) for k in ("state", "against", "why")}
    reason, before = held.get("reason") or {}, held.get("before")
    if reason.get("why") in ("data", "access", "asked") and before:
        out["changed"] = {"why": reason["why"],
                          "moved": [source_label(s) for s in reason.get("moved") or ()],
                          "before_text": before.get("text"), "before_as_of": before.get("as_of"),
                          "before_asked_at": before.get("asked_at")}
    if full:
        out["answer"] = answer
        out["working"] = working(answer, held.get("marks"))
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


def board(backend: Any, who: Reader) -> dict[str, Any]:
    store = store_of(backend)
    tiles, decided = visible(backend, who, store)
    own = not _not_own(who)
    door = _door(backend, who) if own else None
    held = store.answers(who.key, tiles) if own else {}
    note = None
    if not own:
        note = _VIEWING_AS
    elif door is None:
        note = _DOOR_UNREAD
    faces = [_face(t, held.get(tid), door) for tid, t in tiles.items()]
    if own and door is not None:
        for f in faces:   # a pinned answer under another access is asked again, never shown
            row = held.get(f["id"])
            if f["status"] == "withheld" and row is not None:
                store.want(who.key, f["id"], {"why": "access"})
                f["status"] = "asking"
    cat = catalogue()
    groups: list[str] = []
    for q in cat["questions"]:
        if q["group"] not in groups:
            groups.append(q["group"])
    _mine, why_none = suggested(backend, who)
    return {"tiles": faces, "groups": groups, "note": note, "suggested_note": why_none,
            "shared_decided": decided}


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


def _consume(events: Iterable[tuple[str, Any]]) -> Any:
    answer = None
    for event, payload in events:
        if event == "answer":
            answer = payload
    return answer


def ask_one(backend: Any, store: TileStore, reader: Reader, row: Mapping[str, Any]) -> str:
    """Ask one claimed tile as ``reader`` and pin the answer; returns what happened."""
    tile_id, question = row["tile_id"], row["question"]
    door = _door(backend, reader)
    if door is None:
        store.failed(reader.key, tile_id, "Your access could not be checked, so it was not "
                     "asked; it is asked again when you next look.")
        return "door_unread"
    reason = row.get("reason") or {}
    chosen = run_settings()
    recorder = TileCache(fresh=reason.get("why") in ("asked", "data", "access"),
                         own_model=chosen is not None)
    try:
        answer = _consume(backend.ask(reader, m.AskRequest(question=question),
                                      cache=recorder, quiet=True, run_settings=chosen))
    except UserFacing as refused:
        if refused.code in ("busy", "ask_busy"):
            store.waiting(reader.key, tile_id, "Waiting for a free assistant.")
            return "busy"
        store.failed(reader.key, tile_id, f"Not answered: {refused.message}",
                     marks=_store_mark(backend, reader))
        return "refused"
    except Exception as error:  # noqa: BLE001 - said on the tile; asked again when data moves
        LOG.warning("tiles: ask failed: %s", type(error).__name__)
        store.failed(reader.key, tile_id, "Not answered: the run failed.",
                     marks=_store_mark(backend, reader))
        return "failed"
    why = _not_a_tile_answer(answer)
    if why:
        store.failed(reader.key, tile_id, why, marks=_store_mark(backend, reader))
        return "not_an_answer"
    marks = recorder.marks
    if marks is None:   # the cache path did not run (switched off, a memory line): whole store
        marks = _store_mark(backend, reader)
    payload = answer.model_dump(mode="json", exclude_none=True)
    as_of = (payload.get("freshness") or {}).get("as_of")
    store.pin(reader.key, tile_id, answer=payload, marks=marks, door_mark=door, as_of=as_of,
              note="" if marks else "When its data changes could not be read: it is asked "
              "again each time you look.")
    return "pinned"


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
    """One pass: check every seen pinned answer against the data it read, then ask every
    wanted tile whose reader is signed in, one at a time."""
    if getattr(backend, "data_dir", None) is None:
        return {}
    store = TileStore(backend.data_dir)
    counts = {"checked": 0, "moved": 0, "asked": 0, "waiting": 0}
    checks, wanted = store.to_check(), store.wanted(now)
    if not checks and not wanted:
        return counts
    readers = _readers(backend)
    asker = getattr(backend, "agent_ask", None)
    now_s = time.time() if now is None else now
    hold = reask_min_seconds()
    counts["held"] = 0
    for row in checks:
        reader = readers.get(row["oid"])
        if reader is None or reader.key != row["reader"]:
            continue
        marks = row.get("marks") or {}
        if not marks:
            if now_s - float(row.get("asked_at") or row.get("checked_at") or 0) < hold:
                counts["held"] += 1
            else:
                store.want(reader.key, row["tile_id"], {"why": "data", "moved": []})
                counts["moved"] += 1
            continue
        current = cache_mod.read_watermarks(marks.keys(), asker=asker, backend=backend,
                                            reader=reader)
        if current is None:
            LOG.warning("tiles: data version unreadable; checked again next pass")
            continue
        moved = sorted(src for src, val in marks.items() if current.get(src) != val)
        counts["checked"] += 1
        if moved and now_s - float(row.get("asked_at") or row.get("checked_at") or 0) < hold:
            # moved, but answered less than PLX_TILE_REASK_MIN_S ago: left unchecked, so a
            # later pass asks it once the interval is over
            counts["held"] += 1
        elif moved:
            store.want(reader.key, row["tile_id"], {"why": "data", "moved": moved})
            counts["moved"] += 1
        else:
            store.checked(reader.key, row["tile_id"])
    for row in store.wanted(now):
        reader = readers.get(row["oid"])
        if reader is None or reader.key != row["reader"]:
            counts["waiting"] += 1
            continue
        tiles, _decided = visible(backend, reader, store)
        if row["tile_id"] not in tiles:
            store.hide(reader.key, row["tile_id"])   # removed or unshared: its answer goes
            continue
        if not store.claim(row, now):
            continue
        ask_one(backend, store, reader, row)
        counts["asked"] += 1
    return counts


def start(backend: Any) -> None:
    """The background runner (the primary process only, as the recurring runs)."""
    if getattr(backend, "_tiles_thread", None) is not None:
        return

    def loop() -> None:
        stopped = threading.Event()
        while not stopped.wait(TICK_SECONDS):
            try:
                run_due(backend)
            except Exception:  # noqa: BLE001 - the next pass tries again
                LOG.exception("tile runs failed")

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

    @app.get("/api/tiles/{tile_id}", tags=["tiles"], responses=errs)
    def tile_open(tile_id: str = PathParam(pattern=TILE_ID),
                  who: Reader = Depends(reader)) -> JSONResponse:
        """One tile with its whole answer and how it was worked out."""
        tile = _mine(who, tile_id)
        if _not_own(who):
            return JSONResponse({**_face(tile, None, None), "note": _VIEWING_AS}, headers=sent)
        held = store_of(backend).answer(who.key, tile_id)
        door = _door(backend, who)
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
        picked = [(i, tiles[i]["question"]) for i in dict.fromkeys(ids) if i in tiles]
        return JSONResponse({"wanted": store.seen(who.key, oid, picked)}, headers=sent)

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
        if oid:
            store.seen(who.key, oid, [(row["id"], row["question"])])
        tile = {"id": row["id"], "kind": "mine", "question": row["question"], "group": None,
                "place": row["place"], "created": row["created"]}
        return JSONResponse(_face(tile, store.answer(who.key, row["id"]), None), headers=sent)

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
        if store.answer(who.key, tile_id) is None and oid:
            store.seen(who.key, oid, [(tile_id, tile["question"])])
        else:
            store.want(who.key, tile_id, {"why": "asked"})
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
