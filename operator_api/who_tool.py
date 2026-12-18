"""Who does what, for the Ask and the app: ``plx.who`` (the Ask's tool) and the Team page's
"Who does what" view and edits, both over the one store (``operating.org_raci``).

* ``plx.who``: the company's RACI matrix (each activity with who does it, decides it, is asked
  and is told, the people matched to each role cell and how, its status and source) and the
  org chart's notes (role cards, open seats, the chart's framing; and the access workbook's
  notes the reader may read, under the notebook's own rules: ``notebook.readable``, their
  markings kept). The Ask's prompt holds no index of it (owner 12-17);
  the model reads it here when it decides to. ``plx.notes`` no longer returns these
  notes: it counts them and points here (``notebook.tool``), so a question about revenue is
  not handed the org chart because a word matched.
* ``view``: the matrix by area with people, status, source, the edits and the open questions
  (Open rows, cells marked "?", R or A not stated) for the matrix's author; ``edit`` keeps one
  person's edit with their name and the source they give (``org_raci.edit``).

Who reads: the matrix is company knowledge (the org chart's role cards are unmarked notes);
the Team view opens to the Team page's readers and the editors; full readers and the people
``PLX_RACI_EDITORS`` names edit (``team_access.may_edit_raci``), and an edit is kept under the
signed-in person's own name. A session that is not the person's own (viewing as, the
canary) reads and never edits.

Evidence: isolated-fixture (``operator_api/tests/test_who_tool.py``).
"""
from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Optional

from operating import org_raci

from . import models as m
from .auth import Reader

LOG = logging.getLogger("operator_api.who_tool")
TOOL = "plx.who"
# an answer's source that is an activity of the matrix (``ask_evidence._who_items``): company
# knowledge plx.who reads for every Ask reader, so a kept answer citing it is decided open
# (``open_to``), never left undecided by a door that keeps no such record
HANDLE_SCHEME = "raci://"


def open_to(_reader: Any, handle: str) -> bool:
    """Whether ``handle`` is a matrix activity (open to every reader plx.who serves)."""
    return isinstance(handle, str) and handle.startswith(HANDLE_SCHEME)

SPEC = {
    "name": TOOL,
    "description": (
        "Who does what at this company: its RACI matrix (each activity, by area, screen and "
        "action, with who does it (R), answers for it and decides (A), is asked before (C) "
        "and is told after (I); the people each role cell was matched to and why; the row's "
        "status, Stated, Confirmed, Proposed or Open, and its source) and the org chart's "
        "notes (each person's role card: title, reports to, purpose, duties; open seats). "
        "A cell that is Open or marked ? names nobody: it is unknown. "
        "{query}: the activities and notes any of whose words match (no query: all); "
        "{area}: one area's activities; {offset}: the next page a read gave."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {"query": {"type": "string"}, "area": {"type": "string"},
                       "offset": {"type": "integer", "minimum": 0}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}


@contextmanager
def connection(backend: Any) -> Iterator[Any]:
    """A Postgres connection: the backend's pool when it has one, else ``PLX_PG_DSN``."""
    pool = backend.pg() if callable(getattr(backend, "pg", None)) else None
    if pool is not None:
        with pool.connection() as conn:
            yield conn
        return
    dsn = os.environ.get("PLX_PG_DSN")
    if not dsn:
        raise LookupError("no database is configured")
    import psycopg
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        yield conn


def matrix(backend: Any) -> tuple[Optional[org_raci.Matrix], str]:
    """The current matrix, or None with why (not loaded, the store unreadable: said)."""
    try:
        with connection(backend) as conn:
            got = org_raci.current(conn)
    except Exception as exc:  # noqa: BLE001 - said to the caller, logged
        LOG.warning("who: the RACI store could not be read: %s", type(exc).__name__)
        return None, f"the RACI matrix could not be read now ({type(exc).__name__})"
    return got, "" if got else "no RACI matrix is loaded"


def _words(row: org_raci.Row) -> str:
    cells = " ".join(row.cells[f].text + " " + " ".join(h.name for h in row.cells[f].people)
                     for f in org_raci.ROLES)
    return " ".join([row.area, row.screen, row.action, row.status, row.source, row.notes,
                     cells]).casefold()


def whole(backend: Any, reader: Any) -> bool:
    """Whether ``reader`` reads the whole matrix (leadership and the matrix's editors) or its
    staff summary (``summary``, owner 12-17): the one rule for the Team page and plx.who."""
    from . import team_access
    return team_access.is_leader(backend, reader) or team_access.may_edit_raci(backend, reader)


def _summary_words(row: Mapping[str, Any]) -> str:
    """What a summary row is matched on: only what the summary shows (a word that is only in
    a cell it leaves out never finds the row)."""
    cells = " ".join(str(row[f].get("text") or "") + " "
                     + " ".join(str(h.get("name") or "") for h in row[f].get("people") or ())
                     for f in ("R", "A"))
    return " ".join([row["area"], row["screen"], row["action"], row["status"], cells]).casefold()


def _read_summary(backend: Any, reader: Any, query: str, found: Optional[org_raci.Matrix],
                  said: str, area: str, words: list[str], args: Mapping[str, Any]
                  ) -> dict[str, Any]:
    """``plx.who`` for a staff reader: the matching activities of the matrix's staff summary
    (``summary``: who does it, who decides, its status), never C or I, sources, notes, the
    matcher's reasons or anyone's status; the org chart's notes as the notebook's own rules
    give them to this reader (the same notes the notebook page shows them)."""
    from . import notebook
    brief = summary(view_of(found, said))
    out: dict[str, Any] = {"level": "summary"}
    if brief.get("state") != "ready":
        out["matrix"] = {"unavailable": brief.get("said") or said}
        items: list[dict[str, Any]] = []
    else:
        scored = []
        n = 0
        for a in brief["areas"]:
            for row in a["rows"]:
                n += 1
                if area and row["area"].casefold() != area:
                    continue
                hay = _summary_words(row)
                hits = sum(1 for w in words if w in hay) if words else 0
                if words and not hits:
                    continue
                scored.append((-hits, n, row))
        items = [{"kind": "activity", "key": r["key"], "area": r["area"], "screen": r["screen"],
                  "action": r["action"], "status": r["status"], "R": r["R"], "A": r["A"],
                  "document": brief.get("document"), "version": brief.get("version"),
                  "as_of": brief.get("as_of")}
                 for _, _, r in sorted(scored, key=lambda t: (t[0], t[1]))]
        out["matrix"] = {"document": brief.get("document"), "as_of": brief.get("as_of"),
                         "version": brief.get("version"), "meaning": brief.get("meaning"),
                         "level": "summary",
                         "left_out": "who is asked and told, sources, notes and how each "
                                     "person was matched are for leadership"}
    if not area:
        items += [{"kind": "org_note", **n} for n in notebook.readable(
            backend, reader, query or None, ask_read=True, org=True)]
    page = notebook._page(items, args.get("offset"))
    out["items"] = page.pop("notes")
    out.update(page)
    if out.get("next"):
        out["next"].pop("action", None)
    return out


def read(backend: Any, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """``plx.who``: the matching activities (most words first, then the matrix's order) and
    the matching org-document notes the reader may read, as one paged list. A staff reader
    (not ``whole``) reads the staff summary only (``_read_summary``), as on the Team page."""
    from . import notebook
    query = str(args.get("query") or "")
    area = str(args.get("area") or "").strip().casefold()
    words = [w for w in query.casefold().split() if w]
    found, said = matrix(backend)
    if not whole(backend, reader):
        return _read_summary(backend, reader, query, found, said, area, words, args)
    items: list[dict[str, Any]] = []
    out: dict[str, Any] = {}
    if found is not None:
        scored = []
        for n, row in enumerate(found.rows):
            if area and row.area.casefold() != area:
                continue
            hay = _words(row)
            hits = sum(1 for w in words if w in hay) if words else 0
            if words and not hits:
                continue
            scored.append((-hits, n, row))
        items += [{"kind": "activity", **(found.who(r.row_key) or {})}
                  for _, _, r in sorted(scored, key=lambda t: (t[0], t[1]))]
        out["matrix"] = {"document": found.name, "as_of": found.as_of,
                         "version": found.ordinal, "activities": len(found.rows),
                         "meaning": {org_raci.LETTER[f]: org_raci.MEANING[f]
                                     for f in org_raci.ROLES}}
    else:
        out["matrix"] = {"unavailable": said}
    if not area:
        notes = notebook.readable(backend, reader, query or None, ask_read=True, org=True)
        items += [{"kind": "org_note", **n} for n in notes]
    page = notebook._page(items, args.get("offset"))
    out["items"] = page.pop("notes")
    out.update(page)
    if out.get("next"):
        out["next"].pop("action", None)
    return out


def tool(backend: Any, reader: Any) -> Any:
    from operating.agent_session import LocalTool
    return LocalTool(spec=SPEC, call=lambda a: read(backend, reader, a or {}))


# --------------------------------------------------------------------------- the Team view
def view(backend: Any) -> dict[str, Any]:
    """The Team page's "Who does what": the matrix by area, the open questions, the edits."""
    found, said = matrix(backend)
    return view_of(found, said)


def view_of(found: Optional[org_raci.Matrix], said: str = "") -> dict[str, Any]:
    """``view`` of a matrix already read (``matrix``)."""
    if found is None:
        return {"state": "not_loaded" if said == "no RACI matrix is loaded" else "unavailable",
                "said": said}
    areas: dict[str, list[dict[str, Any]]] = {}
    for row in found.rows:
        areas.setdefault(row.area or "(no area)", []).append(row.as_json())
    return {"state": "ready", "document": found.name, "as_of": found.as_of,
            "version": found.ordinal, "loaded_at": found.loaded_at,
            "loaded_by": found.loaded_by, "edits": found.edits,
            "meaning": {org_raci.LETTER[f]: org_raci.MEANING[f] for f in org_raci.ROLES},
            "areas": [{"area": a, "rows": rows} for a, rows in areas.items()],
            "questions": found.questions()}


def summary(full: Mapping[str, Any]) -> dict[str, Any]:
    """The Team page's "Who does what" as every staff member reads it (owner 12-17: the whole
    company sees who does what, "not too detailed"): each activity of each area with who does
    it (R) and who decides (A), by name, and its status. Who is asked (C) and told (I), the
    sources, notes, how each person was matched, the edit history and the open questions stay
    with leadership and the matrix's editors (``view``, ``level`` full)."""
    if full.get("state") != "ready":
        return {**full, "level": "summary"}

    def cell(c: Mapping[str, Any]) -> dict[str, Any]:
        # why nobody holds it is the matching's reasoning (it can name a person and their
        # status): only the matrix's own "open" or "?" is said here
        return {"text": c.get("text") or "",
                "unknown": c.get("unknown") if c.get("unsettled") else None,
                "unsettled": bool(c.get("unsettled")),
                "people": [{"name": h.get("name") or "", "basis": h.get("basis") or "model",
                            "why": ""} for h in c.get("people") or ()]}
    blank = {"text": "", "people": []}
    return {"state": "ready", "level": "summary", "document": full.get("document"),
            "as_of": full.get("as_of"), "version": full.get("version"),
            "meaning": {k: v for k, v in (full.get("meaning") or {}).items() if k in ("R", "A")},
            "areas": [{"area": a["area"], "rows": [
                {"key": r["key"], "row_no": r["row_no"], "area": r["area"], "screen": r["screen"],
                 "action": r["action"], "status": r["status"], "source": "", "notes": "",
                 "R": cell(r["R"]), "A": cell(r["A"]), "C": dict(blank), "I": dict(blank),
                 "edits": []} for r in a["rows"]]} for a in full.get("areas") or ()]}


def edit(backend: Any, reader: Any, body: Mapping[str, Any]) -> dict[str, Any]:
    """One edit under the signed-in person's own name (``org_raci.edit``); refused with why
    (``org_raci.Refused``) when nothing is kept."""
    from . import notebook
    if notebook.read_only(reader):
        raise org_raci.Refused("this session reads and edits nothing in the person's name")
    author = str(getattr(reader, "key", "") or "")
    if not author:
        raise org_raci.Refused("no signed-in person to keep the edit under")
    name = str(getattr(reader, "name", "") or getattr(reader, "display_name", "") or author)
    with connection(backend) as conn:
        got = org_raci.edit(conn, author=author, author_name=name,
                            source=str(body.get("source") or ""),
                            row_key=body.get("row_key"), field=body.get("field"),
                            cell=body.get("cell"), value=body.get("value"),
                            people=body.get("people"))
        conn.commit()
    return got


def person_summary(backend: Any, person_ids: Any) -> dict[str, str]:
    """person id -> the areas where the matrix has them doing (R) and deciding (A), for a
    picker that suggests who should own shared work; nobody when nothing is loaded."""
    found, _ = matrix(backend)
    if found is None:
        return {}
    out = {}
    for pid in person_ids:
        line = found.person_summary(str(pid or ""))
        if line:
            out[str(pid).lower()] = line
    return out


# --------------------------------------------------------------------------- routes
def install(app: Any, backend: Any, reader: Any) -> None:
    """``GET /api/team/who-does-what`` (the whole view: the Team page's readers and the
    editors; every other staff reader its summary, owner 12-17) and
    ``POST /api/team/who-does-what/edits`` (one edit: ``team_access.may_edit_raci``, owner call
    12-15: full readers, Luis and Vince); 403 otherwise."""
    from fastapi import Depends
    from . import team_access
    from .errors import UserFacing
    errors = {401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
              422: {"model": m.ErrorResponse}}

    def editor(who: Reader) -> None:
        if not team_access.may_edit_raci(backend, who):
            raise UserFacing("who_edit_not_allowed", "Full readers and the people the owner "
                             "named edit the RACI matrix; you can read it.", 403)

    @app.get("/api/team/who-does-what", response_model=m.WhoDoesWhat, tags=["actions"],
             responses=errors)
    def who_does_what(who: Reader = Depends(reader)) -> m.WhoDoesWhat:
        """The company's RACI matrix by area. Leadership and the matrix's editors (``level``
        full): who does, decides, is asked and is told for each activity (the people each role
        cell names and how), its status and source, the edits people made, and what the matrix
        leaves open (questions for its author). Every other staff reader (``level`` summary,
        owner 12-17): who does and who decides each activity, by name, and its status."""
        got = view(backend)
        if not whole(backend, who):
            return m.WhoDoesWhat(**summary(got), can_edit=False)
        return m.WhoDoesWhat(**got, level="full",
                             can_edit=team_access.may_edit_raci(backend, who))

    @app.post("/api/team/who-does-what/edits", response_model=m.WhoEditDone, tags=["actions"],
              responses=errors)
    def who_does_what_edit(body: m.WhoEditRequest, who: Reader = Depends(reader)
                           ) -> m.WhoEditDone:
        """Keep one edit under your name with its source: a row's R, A, C, I, status or
        notes, or who holds a role cell. Nothing is overwritten: every edit is kept. Full
        readers and the people ``PLX_RACI_EDITORS`` names edit; anyone else 403."""
        editor(who)
        try:
            return m.WhoEditDone(**edit(backend, who, body.model_dump()))
        except org_raci.Refused as refused:
            raise UserFacing("who_edit_refused", str(refused), 422) from None
