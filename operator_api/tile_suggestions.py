"""The questions suggested to each person on Insights, made by a model from what the person
actually does (owner 12-09), never from keywords or a fixed list.

What the model reads for one person, all of it theirs to read: the questions they asked the
Workbench lately (``WorkLog.chats``), what they did in it (``WorkLog.events``, other than
asks), the questions on their own tiles, the notes about them they may read (the people map,
which summarise their mail, Teams and meetings: ``notebook.about_person``) and their name. It
returns questions in plain words, each with a short reason. They are kept per person
(``TileStore.suggestions``), made once, and made again only after ``REFRESH_DAYS`` (or when none
could be made, no sooner than ``RETRY_HOURS``), so viewing a page costs nothing: the
background runner (``refresh_due``, one person per pass) is the only caller of the model.
A suggestion is only an offered question (owner 12-09: nobody starts with defaults): it is
listed among the questions the person may add (``tiles.visible``, kind ``default``), never
placed on a board or asked until they add it, when it is their own tile asked as them.

What is cut and said: each list below is bounded for the prompt (``ASKS``, ``DID``, ``NOTES``);
the prompt states how many were left out.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from typing import Any, Callable, Optional

from operating.saved_tiles import TileStore

LOG = logging.getLogger("operator_api.tile_suggestions")
REFRESH_DAYS = 14
RETRY_HOURS = 6
WANT = 6                 # the questions asked for
KEEP = 8                 # at most this many kept from a reply
ASKS, DID, NOTES, OWN = 40, 30, 25, 20
MODEL_ENV = "PLX_TILE_SUGGEST_MODEL"
DEFAULT_MODEL = "sonnet"
SECONDS = 180.0

SYSTEM = (
    "You write the starting questions on one person's Insights page in a company workbench. "
    "Each question is asked later of an assistant that can read the company's mail, Teams, "
    "documents and business records the person may read, and answers it with figures and "
    "evidence. Read what this person actually does (their recent questions, what they did in "
    "the Workbench, notes about their work) and write questions they would want answered "
    "now: specific to their work, answerable from company data, in the first person where "
    "natural, plain words, no jargon. Do not repeat a question they already have. Never invent "
    "a customer, number or project that is not in what you were given. Reply with JSON only: "
    '{"questions": [{"question": "...", "why": "one short sentence on what in their work '
    'this comes from"}]}')


def _now() -> float:
    return time.time()


def context(backend: Any, who: Any, store: TileStore) -> Optional[dict[str, Any]]:
    """What the model reads for ``who`` (None when nothing about them can be read yet: no
    model call is made on nothing)."""
    from . import notebook
    left: dict[str, int] = {}
    asks: list[str] = []
    did: list[str] = []
    work = getattr(backend, "work_log", None)
    if work is not None:
        chats = work.chats(who.key, limit=ASKS) or []
        asks = [c["title"] for c in chats]
        events, total = work.events(reader=who.key, limit=DID * 3)
        for e in events:
            if e["kind"] != "ask" and e.get("title"):
                did.append(f'{e["kind"]} {e["verb"]}: {e["title"]}')
        left["did"] = max(0, (total or 0) - len(events)) + max(0, len(did) - DID)
        did = did[:DID]
    own = [r["question"] for r in store.owned(who.key)]
    notes: list[str] = []
    oid = notebook.reader_oid(who)
    if oid:
        try:
            got = notebook.about_person(backend, who, oid)
            notes = [n["text"] for n in got["notes"]
                     if not n.get("faded_at") and not n.get("retired_at")]
        except Exception as error:  # noqa: BLE001 - the model reads what could be read
            LOG.warning("tile suggestions: notes not read: %s", type(error).__name__)
    left["notes"] = max(0, len(notes) - NOTES)
    left["own_tiles"] = max(0, len(own) - OWN)
    if not (asks or did or own or notes):
        return None
    return {"person": who.display_name or who.email or "",
            "recent_questions": asks, "recent_work": did, "own_tiles": own[:OWN],
            "notes_about_their_work": notes[:NOTES], "left_out_of_this_list": left,
            "write": WANT}


def parse(text: Any, taken: set[str]) -> list[dict[str, Any]]:
    """The questions in a model reply: each a non-empty sentence, not one already held, once;
    anything else in the reply is ignored (a reply with none is a failed attempt)."""
    match = re.search(r"\{.*\}", str(text or ""), re.S)
    try:
        data = json.loads(match.group(0)) if match else None
    except ValueError:
        return []
    out: list[dict[str, Any]] = []
    seen = {t.lower() for t in taken}
    for q in (data or {}).get("questions") or ():
        if not isinstance(q, dict):
            continue
        text_q = " ".join(str(q.get("question") or "").split())
        if not text_q or len(text_q) > 300 or text_q.lower() in seen:
            continue
        seen.add(text_q.lower())
        why = " ".join(str(q.get("why") or "").split())[:300] or None
        out.append({"question": text_q, "why": why})
    return out[:KEEP]


def default_model() -> Callable[[str], Optional[str]]:
    from operating import humanize
    return humanize.rewriter(model=os.environ.get(MODEL_ENV) or DEFAULT_MODEL,
                             seconds=SECONDS, feature="tile_suggestions",
                             system_prompt=SYSTEM, caller="operator_api.tile_suggestions")


def due(held: Optional[dict[str, Any]], now: float) -> bool:
    if held is None:
        return True
    if held["made_at"] is not None and not held["note"]:
        return now - held["made_at"] >= REFRESH_DAYS * 86400
    return now - held["attempted_at"] >= RETRY_HOURS * 3600


def make_for(backend: Any, who: Any, store: TileStore, model: Callable[[str], Optional[str]],
             now: Optional[float] = None) -> str:
    """Make and keep one person's suggestions. Returns ``made``, ``nothing_to_read`` or
    ``failed`` (a failed attempt keeps the set held, and is said in the store's note)."""
    now = _now() if now is None else now
    ctx = context(backend, who, store)
    if ctx is None:
        store.set_suggestions(who.key, [], now=now, note="nothing about this person to read yet")
        return "nothing_to_read"
    reply = model(json.dumps(ctx, ensure_ascii=False))
    got = parse(reply, set(ctx["own_tiles"]))
    if not got:
        store.set_suggestions(who.key, [], now=now,
                              note="the model gave no usable questions" if reply
                              else "the model gave no reply")
        return "failed"
    store.set_suggestions(who.key, got, now=now)
    return "made"


def refresh_due(backend: Any, readers: dict[str, Any], model: Optional[Callable] = None,
                now: Optional[float] = None) -> dict[str, int]:
    """One person's turn per call at most per ``due`` reader, in the runner (never on a
    request). With no model given the default is used, except under unittest (no process is
    spawned by a test that did not ask for one)."""
    data_dir = getattr(backend, "data_dir", None)
    out = {"made": 0, "failed": 0, "nothing_to_read": 0}
    if data_dir is None or not readers:
        return out
    if model is None:
        model = getattr(backend, "tile_suggester", None)
    if model is None:
        if "unittest" in sys.modules:
            return out
        model = default_model()
    store = TileStore(data_dir)
    now = _now() if now is None else now
    for who in readers.values():
        if getattr(who.session, "view_as", False) or getattr(who.session, "canary", False):
            continue
        if not due(store.suggestions(who.key), now):
            continue
        try:
            out[make_for(backend, who, store, model, now)] += 1
        except Exception:  # noqa: BLE001 - kept as a failed attempt, tried again later
            LOG.exception("tile suggestions failed")
            store.set_suggestions(who.key, [], now=now, note="the attempt raised an error")
            out["failed"] += 1
        break   # one person per pass: the model is the cost, the pass stays short
    return out
