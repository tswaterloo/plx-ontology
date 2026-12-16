"""Who may open the Team page and every Team read (Leadership only,
"people like Vince"): the owner-open reader (``feedback.owner_open`` through the backend's
``_is_owner``: the owner-open grant, full read over every source and every mailbox; on 12-02
the readers it had admitted were the owner and Vince, ``team-owner-ids.json``) and the readers
``PLX_TEAM_LEADERS`` names (object ids or addresses, comma separated; e.g. the Operations
Director and the QC manager, added by config when the owner says so). Decided from the
signed-in session only: nothing in a request can claim it; a view-as session is never a leader
(it reads as the person viewed); a reader that cannot be decided is not one (fail closed).

Every Team route answers 403 ``team_leadership_only`` to anyone else; ``/api/me`` says
``team_leader`` so the app shows the page only to them (the server decides either way).
"""
from __future__ import annotations

import os
from typing import Any, Mapping, Optional

LEADERS_ENV = "PLX_TEAM_LEADERS"
# who may edit the company's RACI matrix beside the full readers (owner call 12-15: full readers,
# Luis and Vince): object ids or addresses, comma separated, set by config
RACI_EDITORS_ENV = "PLX_RACI_EDITORS"


def named_leaders(environ: Optional[Mapping[str, str]] = None) -> frozenset[str]:
    raw = (environ if environ is not None else os.environ).get(LEADERS_ENV) or ""
    return frozenset(v.strip().lower() for v in raw.split(",") if v.strip())


def held_ids(reader: Any) -> set[str]:
    session = getattr(reader, "session", None)
    held = {str(v).lower() for v in getattr(session, "identities", ()) or ()}
    employee = getattr(session, "employee", None)
    for attr in ("object_id", "email", "upn"):
        v = getattr(employee, attr, None)
        if v:
            held.add(str(v).lower())
    for attr in ("subject_oid", "subject_email"):
        v = getattr(session, attr, None)
        if v:
            held.add(str(v).lower())
    if getattr(reader, "email", None):
        held.add(str(reader.email).lower())
    return held


def is_leader(backend: Any, reader: Any, environ: Optional[Mapping[str, str]] = None) -> bool:
    session = getattr(reader, "session", None)
    if session is None or getattr(session, "view_as", False):
        return False
    decide = getattr(backend, "_is_owner", None)
    try:
        if callable(decide) and decide(reader):
            return True
    except Exception:  # noqa: BLE001 - an undecidable reader is not a leader
        return False
    from .feedback import has_full_read_access
    if has_full_read_access(session):
        return True
    named = named_leaders(environ)
    return bool(named and held_ids(reader) & named)


def may_edit_raci(backend: Any, reader: Any, environ: Optional[Mapping[str, str]] = None) -> bool:
    """Who may edit the RACI matrix (``operator_api.who_tool``): the owner-open reader, a full
    reader, or a reader ``PLX_RACI_EDITORS`` names. Decided from the signed-in session only; a
    view-as session never edits; undecidable: no (fail closed)."""
    session = getattr(reader, "session", None)
    if session is None or getattr(session, "view_as", False):
        return False
    decide = getattr(backend, "_is_owner", None)
    try:
        if callable(decide) and decide(reader):
            return True
    except Exception:  # noqa: BLE001 - an undecidable reader edits nothing
        return False
    from .feedback import has_full_read_access
    if has_full_read_access(session):
        return True
    raw = (environ if environ is not None else os.environ).get(RACI_EDITORS_ENV) or ""
    named = frozenset(v.strip().lower() for v in raw.split(",") if v.strip())
    return bool(named and held_ids(reader) & named)
