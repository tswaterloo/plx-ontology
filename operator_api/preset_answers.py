"""The weekly review and the meeting prep brief as Ask answers (owner 12-09: no templates).

Each is one question the person's Ask answers as them, with everything an Ask has (raw rows,
every schema, capture, documents, live sources, the shell, the notebook; only the door
differs by person). The question is the only fixed thing (``weekly_question``,
``brief_question``): which sections the review or brief has, what matters and what to raise
are the model's, from the evidence, with its stated assumptions. Who decides: the MODEL
(content and shape), the PERSON (which week, which meeting, when it is asked again and how
fresh: ``saved_tiles.FRESHNESS``), a fixed rule only for plumbing (the ids below) and access
(the run is as the person, finance only for finance holders, by their door).

Each answer is kept per person as a pinned tile answer (``operator_api.tiles``: the one
store, runner and refresh), under a preset id the person owns by being its reader:

* ``d-weekly_<yyyy_mm_dd>``: the review of the week starting that Monday;
* ``d-brief_<digest>``: the brief of one calendar event, meeting, customer or supplier.

They are asked as tiles are, only when the person asks (owner 12-09): opening one that has
no answer to show asks it; one answered is shown with its as-of and asked again by nothing
(no data move, access change or freshness). Nothing is prepared ahead (business rule for
meetings): a review or brief is wanted only when the person opens it: the GET the page makes (``GET /api/brief/weekly``,
``GET /api/brief/{type}/{id}``, the frozen screens' own routes and ``m.Brief`` payload). A
read-ahead (the app's hover, header ``X-PLX-Ahead``) never asks: it is answered only from a
kept answer, else 425 (the app seeds nothing from an error). A preset answer is never shared between readers (``my``
review means the person; ``tiles._offer`` and ``from_shared`` skip presets). It is shown
through the frozen screens' ``Brief``: one section per heading the model wrote, its lines
as rows, each with the sources (the Ask's evidence) the line names.

Evidence: isolated-fixture (``operator_api/tests/test_preset_answers.py``); no live run.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta, timezone
import threading
import time
from typing import Any, Callable, Optional

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse

from operating.briefs import MEETING_TYPES, PARTY_TYPES, type_of

from . import models as m
from .auth import Reader
from .errors import UserFacing
from .serving import object_url

WEEKLY_PREFIX = "d-weekly_"
BRIEF_PREFIX = "d-brief_"
_WEEKLY_ID = re.compile(r"^d-weekly_(\d{4})_(\d{2})_(\d{2})$")
_BRIEF_ID = re.compile(r"^d-brief_[0-9a-f]{24}$")
# the record a brief's question is about, as the question carries it (``brief_question``)
_RECORD_TAIL = re.compile(r"\(record: (.+)\)$")
# the records a brief is prepared for (the app's meeting and party pages:
# ``operating.briefs.MEETING_TYPES`` and ``PARTY_TYPES``), each its question
_ASKS = {
    "CalendarEvent": "Prepare me for this meeting: who is in it, what is open with them, "
                     "and what I should raise.",
    "Meeting": "Prepare me for this meeting: who is in it, what is open with them, and "
               "what I should raise.",
    "Customer": "Prepare me for my next conversation with this customer: who they are to "
                "us, what is open with them, and what I should raise.",
    "Supplier": "Prepare me for my next conversation with this supplier: who they are to "
                "us, what is open with them, and what I should raise.",
}
_VIEWING_AS = ("Not shown while viewing as someone else: each review and brief is worked "
               "out as its own reader.")
_NOT_A_RECORD = "A brief is prepared for a calendar event, a meeting, a customer or a supplier."


class Refused(ValueError):
    """A preset id, week or record this module does not ask (fail closed)."""


# ---------------------------------------------------------------------------- the questions

def week_start(week: Optional[date], today: date) -> date:
    """The Monday of the week asked for (any day of it); none: last week. A week that has
    not started is refused."""
    day = week if week is not None else today - timedelta(days=7)
    monday = day - timedelta(days=day.weekday())
    if monday > today:
        raise Refused("That week has not started yet.")
    return monday


def weekly_id(monday: date) -> str:
    return f"{WEEKLY_PREFIX}{monday:%Y_%m_%d}"


def weekly_question(monday: date) -> str:
    sunday = monday + timedelta(days=6)
    return (f"Write my weekly operations review for the week of Monday "
            f"{monday.isoformat()} to Sunday {sunday.isoformat()}.")


def brief_id(object_id: str) -> str:
    return BRIEF_PREFIX + hashlib.sha256(object_id.encode("utf-8")).hexdigest()[:24]


def brief_question(object_type: str, object_id: str) -> str:
    if object_type not in _ASKS or type_of(object_id) != object_type:
        raise Refused(_NOT_A_RECORD)
    return f"{_ASKS[object_type]} (record: {object_id})"


def is_preset(tile_id: Any) -> bool:
    return isinstance(tile_id, str) and (tile_id.startswith(WEEKLY_PREFIX)
                                         or tile_id.startswith(BRIEF_PREFIX))


def request(tile_id: str, question: str) -> m.AskRequest:
    """The Ask request a preset row is asked with: the question, and for a brief the record
    it is about (``object_id``: the Ask reads "this" as that record). The row's words must
    be the ones this module makes for its id; anything else is refused (never asked)."""
    got = _WEEKLY_ID.fullmatch(tile_id)
    if got:
        try:
            monday = date(int(got[1]), int(got[2]), int(got[3]))
        except ValueError:
            raise Refused("not a week") from None
        if question != weekly_question(monday):
            raise Refused("weekly words")
        return m.AskRequest(question=question)
    if _BRIEF_ID.fullmatch(tile_id):
        tail = _RECORD_TAIL.search(question)
        record = tail[1] if tail else ""
        if not record or brief_id(record) != tile_id \
                or question != brief_question(type_of(record), record):
            raise Refused("brief words")
        return m.AskRequest(question=question, object_id=record)
    raise Refused("not a preset")


# ---------------------------------------------------------------------------- serving

def _tile(tile_id: str, question: str, kind: str) -> dict[str, Any]:
    return {"id": tile_id, "kind": kind, "question": question, "group": None,
            "place": "preset"}


def face(backend: Any, who: Reader, tile_id: str, question: str, kind: str, *,
         opened: bool = False) -> dict[str, Any]:
    """The person's own review or brief as the app shows it (``tiles._face``, with the
    whole answer and how it was worked out). ``opened``: the person opened it now, which is
    their asking for it (owner 12-09: only the person asks): one with no answer to show (never
    asked, its run gave none, or a re-read positively showed they lost what it cites) is
    asked; one with an answer is shown as it is, with its as-of, and asked again by nothing.
    A view-as or canary session asks nothing and sees nothing."""
    from . import tiles
    tile = _tile(tile_id, question, kind)
    if tiles._not_own(who):
        return {**tiles._face(tile, None, None), "note": _VIEWING_AS}
    store = tiles.store_of(backend)
    oid = ""
    if opened:
        oid = tiles._oid(who)
        if not oid:
            raise UserFacing("invalid_request",
                             "This is worked out as you; this sign-in names no one.", 422)
        held = store.answer(who.key, tile_id)
        if held is not None and held.get("question") != question:
            store.hide(who.key, tile_id)   # words of an older form: asked afresh
            store.unhide(who.key, tile_id)
        store.seen(who.key, oid, [(tile_id, question)])
    held = store.answer(who.key, tile_id)
    door = tiles._door(backend, who)
    if held is not None:
        tiles.recheck(backend, who, store, {tile_id: held}, door)
        if held.get("question") != question:
            held = None
    out = tiles._face(tile, held, door, full=True)
    if opened and out.get("text") is None and not tiles.in_flight(held):
        store.ask(who.key, oid, tile_id, question, "first")
        out = tiles._face(tile, store.answer(who.key, tile_id), door, full=True)
    if door is None:
        out["note"] = tiles._DOOR_UNREAD
    return out


# ---------------------------------------------------------------------------- the Brief payload

_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_RULE = re.compile(r"^\s*(?:[-*_]{3,}|\|?[\s:|-]+\|[\s:|-]*)\s*$")
_MARKUP = re.compile(r"(\*\*|__|`|\*(?=\S)|(?<=\S)\*)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_WAITING = ("wanted", "asking")


_CITE = re.compile(r"\s*\{\{[^{}]*\}\}")
_SEPARATOR = re.compile(r"^\s*\|?(?:\s*:?-{1,}:?\s*\|)+\s*(?::?-{1,}:?\s*)?$")


def _plain(text: str) -> str:
    return _MARKUP.sub("", _LINK.sub(r"\1", _CITE.sub("", text))).strip()


def _cells(raw: str) -> list[str]:
    return [_plain(c) for c in raw.strip().strip("|").split("|")]


def _table_rows(table: list[str]) -> list[tuple[str, str]]:
    """A markdown table as (label, detail) rows read from its own header: the first cell
    is the label, every other cell reads "<its column header>: <value>". The header and
    separator lines are dropped; a table with no separator line has no header, its other
    cells are joined as they are."""
    header: list[str] = []
    body = table
    if len(table) > 1 and _SEPARATOR.match(table[1]):
        header, body = _cells(table[0]), table[2:]
    out = []
    for raw in body:
        cells = _cells(raw)
        parts = [f"{header[i]}: {c}" if i < len(header) and header[i] else c
                 for i, c in enumerate(cells) if i and c]
        out.append((cells[0], ", ".join(parts)))
    return [r for r in out if r[0] or r[1]]


def _blocks(text: str) -> list[tuple[str, list[Any]]]:
    """The model's markdown as (heading, lines): a line is a bullet, a table row or a
    paragraph; text before the first heading is its own section."""
    out: list[tuple[str, list[Any]]] = [("", [])]
    paragraph: list[str] = []
    table: list[str] = []

    def close() -> None:
        if table:
            out[-1][1].extend(_table_rows(table))
            table.clear()
        if paragraph:
            out[-1][1].append(" ".join(paragraph))
            paragraph.clear()
    for raw in (text or "").splitlines():
        head = _HEADING.match(raw)
        if head:
            close()
            out.append((_plain(head[1]), []))
        elif not raw.strip():
            close()
        elif raw.lstrip().startswith("|"):
            if paragraph:
                close()
            table.append(raw)
        elif _RULE.match(raw):
            close()
        elif _BULLET.match(raw):
            close()
            out[-1][1].append(_plain(_BULLET.match(raw)[1]))
        else:
            if table:
                close()
            paragraph.append(_plain(raw))
    close()
    return [(h, lines) for h, lines in out if h or lines]


def _source(item: dict[str, Any]) -> Optional[m.Source]:
    try:
        return m.Source(system=item["system"], handle=item["handle"],
                        label=str(item.get("title") or item["handle"])[:300],
                        quote=item.get("excerpt") or None, open_url=item.get("open_url"),
                        as_of=item.get("when"))
    except Exception:  # noqa: BLE001 - an evidence item that is not a Source is left out, said below
        return None


def _names(item: dict[str, Any], line: str) -> bool:
    title = str(item.get("title") or "").strip().lower()
    low = line.lower()
    return str(item.get("handle") or "") in line or (len(title) >= 4 and title in low)


def _subject(kind: str, tile_id: str, question: str) -> Optional[m.ObjectRef]:
    if kind != "meeting":
        return None
    record = _RECORD_TAIL.search(question)
    if not record:
        return None
    otype = type_of(record[1])
    return m.ObjectRef(object_id=record[1], type=otype, label=_LABEL.get(otype, otype),
                       open_url=object_url(otype, record[1]))


_LABEL = {"CalendarEvent": "Calendar event", "Meeting": "Meeting", "Customer": "Customer",
          "Supplier": "Supplier"}


def brief_of(face_: dict[str, Any], kind: str, tile_id: str, question: str,
             monday: Optional[date] = None) -> m.Brief:
    """The frozen screens' ``Brief`` of the person's kept answer (``face``): the model's own
    sections, rows and sources; while it is being worked out ``reading`` and no section."""
    status = face_.get("status")
    title = "Weekly review" if kind == "weekly" else "Meeting brief"
    base: dict[str, Any] = {"kind": kind, "title": title, "subject": _subject(kind, tile_id, question),
                            "as_of": face_.get("as_of") or "", "summary_question": question,
                            "basis": "Written by Ask from what you may read."}
    if face_.get("text") is None or status != "ready":
        if status in _WAITING and face_.get("text") is None:
            return m.Brief(sections=[], reading=True, **base)
        # ``unread`` with the reason: the frozen weekly screen lists such a section with its
        # note; ``not_available`` it counts as quiet ("Nothing this week on weekly review",
        # 12-09 owner walk), which says a failed or withheld review had nothing to say
        note = face_.get("note") or "This has no answer yet."
        return m.Brief(sections=[m.BriefSection(key="not-available", title=title,
                                                state="unread", note=note)],
                       **base)
    answer = face_.get("answer") or {}
    evidence = [e for e in (answer.get("evidence") or []) if isinstance(e, dict)]
    used: set[int] = set()
    sections: list[m.BriefSection] = []
    for n, (heading, lines) in enumerate(_blocks(str(face_["text"]))):
        rows = []
        for line in lines:
            label, detail = line if isinstance(line, tuple) else (line, "")
            named = [i for i, e in enumerate(evidence) if _names(e, f"{label} {detail}")]
            used.update(named)
            rows.append(m.BriefRow(label=label, detail=detail or None, sources=[x for x in (_source(evidence[i])
                                                                    for i in named) if x]))
        sections.append(m.BriefSection(key=f"s{n + 1}", title=heading or title, state="shown",
                                       rows=rows))
    left = [e for i, e in enumerate(evidence) if i not in used]
    if left:
        sections.append(m.BriefSection(
            key="sources-read", title="Also read", state="shown",
            note="Read for this answer; the words above do not name them.",
            rows=[m.BriefRow(label=str(e.get("title") or e.get("handle")),
                             sources=[x for x in [_source(e)] if x]) for e in left]))
    assumed = [a for a in (face_.get("assumptions") or []) if isinstance(a, str) and a.strip()]
    if assumed:
        base["basis"] = " ".join(assumed)
    base["stored_at"] = _iso(face_.get("asked_at"))
    base["as_of"] = _iso(face_.get("as_of")) or base["as_of"]
    return m.Brief(sections=sections, **base)


def _iso(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    return str(value)


# ---------------------------------------------------------------------------- the routes

WAIT_SECONDS = 25.0      # inside the app's 30 s route budget (``/api/brief/``)
_AHEAD = "x-plx-ahead"
_sleep = time.sleep


def _wait(backend: Any, who: Reader, tile_id: str, seconds: float) -> None:
    """Hold the meeting page's read until its answer is in (the page reads once): the runner
    is nudged now, not at its next tick, and the answer is looked for each second."""
    from . import tiles
    if getattr(backend, "_tiles_thread", None) is not None:
        threading.Thread(target=tiles.run_due, args=(backend,), name="preset-run",
                         daemon=True).start()
    store = tiles.store_of(backend)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        held = store.answer(who.key, tile_id)
        if held is None or held.get("status") not in ("wanted", "asking"):
            return
        _sleep(1.0)


def install(app: Any, backend: Any, reader: Callable[..., Reader],
            today: Callable[[], date] = date.today, wait_seconds: Optional[float] = None) -> None:
    errs = {401: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}}
    sent = {"Cache-Control": "no-store"}
    patience = WAIT_SECONDS if wait_seconds is None else wait_seconds

    def serve(request: Request, who: Reader, tile_id: str, question: str, kind: str,
              wait: bool) -> JSONResponse:
        if request.headers.get(_AHEAD):
            # a read-ahead (hover) is never an open: no ask, no check; the kept answer or 425
            out = face(backend, who, tile_id, question, kind)
            if out.get("text") is None:
                raise UserFacing("brief_not_opened", "Not opened yet: a review or brief is "
                                 "worked out when you open it.", 425)
        else:
            out = face(backend, who, tile_id, question, kind, opened=True)
            if wait and out.get("status") in ("wanted", "asking"):
                _wait(backend, who, tile_id, patience)
                out = face(backend, who, tile_id, question, kind)
        brief = brief_of(out, kind, tile_id, question)
        return JSONResponse(brief.model_dump(mode="json", exclude_none=True), headers=sent)

    # The two routes keep the frozen app's contract (descriptions, parameters, schema) exactly
    # as ``openapi.json`` has them: the screens' generated types are not touched. Opening asks
    # (a GET is the person opening the page); a read-ahead (``X-PLX-Ahead``) never does.
    @app.get("/api/brief/weekly", tags=["briefs"], response_model=m.Brief,
             response_model_exclude_none=True, responses=errs, description='The weekly ops review: orders booked, shipped and invoiced, on-time shipping, late\npurchase orders, top alerts, cash position and margin (finance), quality holds, each\nweekly figure against the week before. Generated from the records you may read, no\nmodel call; every figure cites its sources and nothing hidden is counted.')
    def weekly_review(request: Request,
                      week: Optional[date] = Query(None, description="Any day of the week "
                                                   "(Monday to Sunday); default: last week"),
                      who: Reader = Depends(reader)) -> JSONResponse:
        try:
            monday = week_start(week, today())
        except Refused as refused:
            raise UserFacing("invalid_request", str(refused), 422) from None
        return serve(request, who, weekly_id(monday), weekly_question(monday), "weekly", False)

    @app.get("/api/brief/{object_type}/{object_id:path}", tags=["briefs"],
             response_model=m.Brief, response_model_exclude_none=True,
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}},
             description="The meeting prep brief for a calendar event or meeting (its customers and\nsuppliers matched by the attendee links) or for a customer or supplier itself: open\norders and purchase orders, late items and alerts, recent mail and Teams subjects\nand dates, payments and balance (finance), open promises, quality issues and the\nlast meeting's notes when captured. Cited, bounded, no model call. Not found reads\nthe same as a record you cannot see.")
    def meeting_brief(request: Request, object_type: str, object_id: str,
                      who: Reader = Depends(reader)) -> JSONResponse:
        if object_type not in MEETING_TYPES + PARTY_TYPES:
            raise UserFacing("not_found", _NOT_A_RECORD, 404)
        if not object_id or len(object_id) > 700:
            raise UserFacing("invalid_request", _NOT_A_RECORD, 422)
        try:
            question = brief_question(object_type, object_id)
        except Refused as refused:
            raise UserFacing("invalid_request", str(refused), 422) from None
        return serve(request, who, brief_id(object_id), question, "meeting", True)
