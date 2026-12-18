"""Who may read a recorded meeting's content beyond full readers (owner 2026-12-16).

ONE switch governs it, read wherever the meeting door is decided (``mode``):
``PLX_MEETING_STAFF_ACCESS``

* ``off`` (the default; any other value too, said in the log): only full readers read
  meeting transcripts and the items read out of them. No attendee, no department, no
  pointer and no commitment for staff.
* ``attendees``: also the meeting's organizer and attendees.
* ``department``: also anyone in the same department as one of them, for a meeting of at
  least ``PLX_MEETING_DEPARTMENT_MIN_PEOPLE`` people (``min_people``, default 3: a one-on-one
  stays between its two people).

The department is the tenant directory's own field as the org chart capture keeps it
(``integrations.capture_org``; the same rows ``biz.staff`` lists), never a list kept here.
Only a person's account counts, as the one granting and as the one granted: an account the
directory gives no given name or surname (a shared or service account) or one the mail
capture's directory listing records as a shared mailbox (``mailbox_purpose``) is no person,
and a row captured before the name fields were read is none either (fail closed: the rule
grants nothing through it until the org chart is captured again).

This module is the ONE definition, read by every place the meeting door is decided:

* the guarded ``meeting_transcripts`` view (``operating.pg.business_comms``): a row's
  ``participants`` hold its people's ids only; the reader's ``plx.reader_self``
  (``reader_side``) carries, decided at read time from the live index, their own ids and,
  for the department rule, the ids of the persons in their departments, every person's ids
  and ``min_people``: a department move or a new minimum holds at the next read, in the
  view exactly as in the item gate;
* the item gate (``operating.case_runtime``: ``item_allows``, ``department_allows``);
* the follow-up store's ``Viewer`` (``operating.meeting_followup.visible``), the pointer
  (``ontology_tools_sql._meeting_notes``) and the memory commitments.

Surfacing is separate from access: nothing here pushes a meeting to anyone.

Stdlib only; read-only."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import threading
from typing import Any, Iterable, Mapping

PREFIX = "department:"
MODE_ENV = "PLX_MEETING_STAFF_ACCESS"
MIN_PEOPLE_ENV = "PLX_MEETING_DEPARTMENT_MIN_PEOPLE"
# The switch's settings, set in ONE place: ``@PLX_SETTINGS@/meetings.env`` (plain settings,
# no credential; /etc/plx/host/meetings.env on the box: the meeting names only), which the
# API and the learning job (memory commitments) read; the Ask's tool host
# (``operating.host mcp``) gets them from the API that starts it. Never the services'
# credential file (plx.env): a unit reading it holds the business systems' credentials
# (tests/test_deploy_release). 12-16: plx-learning read neither file nor value and
# logged staff_access_off every hour, and the tool host's allowlisted environment dropped
# the switch, so a flip reached only the API.
SETTINGS_ENV = (MODE_ENV, MIN_PEOPLE_ENV)
MODES = ("off", "attendees", "department")
DEFAULT_MIN_PEOPLE = 3

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple[int, int], "Index"]] = {}
_log = logging.getLogger("operating.meeting_audience")


def mode(environ: Mapping[str, str] | None = None) -> str:
    """The switch's value; unset or unknown: ``off`` (fail closed, an unknown one logged)."""
    raw = str((os.environ if environ is None else environ).get(MODE_ENV) or "").strip().lower()
    if raw in MODES:
        return raw
    if raw:
        _log.warning("%s=%r is not one of %s: read as off", MODE_ENV, raw, "/".join(MODES))
    return "off"


def attendees_read(environ: Mapping[str, str] | None = None) -> bool:
    return mode(environ) in ("attendees", "department")


def departments_read(environ: Mapping[str, str] | None = None) -> bool:
    return mode(environ) == "department"


def min_people(environ: Mapping[str, str] | None = None) -> int:
    """The fewest people a meeting needs for the department rule (default 3); a value that
    is no whole number of at least 1 reads as the default (logged)."""
    raw = str((os.environ if environ is None else environ).get(MIN_PEOPLE_ENV) or "").strip()
    if not raw:
        return DEFAULT_MIN_PEOPLE
    if raw.isdigit() and int(raw) >= 1:
        return int(raw)
    _log.warning("%s=%r is no whole number of at least 1: read as %d", MIN_PEOPLE_ENV, raw,
                 DEFAULT_MIN_PEOPLE)
    return DEFAULT_MIN_PEOPLE


def token(department: object) -> str | None:
    """The department's identity token (case and spacing folded), or None for none."""
    if not isinstance(department, str):
        return None
    name = " ".join(department.split()).casefold()
    return PREFIX + name if name else None


def is_token(value: object) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def org_db(state_dir: str | Path | None = None) -> Path:
    from integrations.capture_org import DB_FILE, STORE_DIR
    root = state_dir or os.environ.get("PLX_STATE_DIR") or "/data/plx-state"
    return Path(root) / STORE_DIR / DB_FILE


def mail_db(state_dir: str | Path | None = None) -> Path:
    root = state_dir or os.environ.get("PLX_STATE_DIR") or "/data/plx-state"
    return Path(root) / "mail-capture" / "capture.db"


class Index(dict):
    """identity (object id or UPN, lower-case) -> its department tokens, for person accounts
    only; ``person``: identity -> the one key of the person it names (their object id), for
    counting a meeting's people."""

    def __init__(self, depts: Mapping[str, frozenset[str]] = (),
                 person: Mapping[str, str] | None = None) -> None:
        super().__init__(depts)
        self.person = dict(person or {})


def is_person(row: Mapping[str, Any], shared: Iterable[str] = ()) -> bool:
    """A person's account: the directory gives it a given name or surname, and the mail
    capture does not list it as a shared mailbox (module doc)."""
    if not (row.get("given_name") or row.get("surname")):
        return False
    ids = {str(row.get(k) or "").strip().lower() for k in ("object_id", "upn")}
    return not (ids & {str(s).strip().lower() for s in shared})


def index_of(rows: Mapping[str, Mapping[str, Any]], shared: Iterable[str] = ()) -> Index:
    """The index (``Index``) of org chart capture rows (``capture_org.current_rows``),
    persons only; ``shared``: the shared mailboxes' ids and addresses."""
    shared = frozenset(str(s).strip().lower() for s in shared)
    depts: dict[str, set[str]] = {}
    person: dict[str, str] = {}
    for oid, row in rows.items():
        if not is_person(row, shared):
            continue
        key = str(oid).strip().lower()
        idents = [i.strip().lower() for i in (oid, row.get("object_id"), row.get("upn"))
                  if isinstance(i, str) and i.strip()]
        for ident in idents:
            person[ident] = key
        dept = token(row.get("department"))
        if dept is not None:
            for ident in idents:
                depts.setdefault(ident, set()).add(dept)
    return Index({k: frozenset(v) for k, v in depts.items()}, person)


def shared_accounts(path: Path) -> frozenset[str]:
    """The ids and addresses of every mailbox the mail capture's directory listing records
    as shared (``mailbox_purpose``); none when unreadable."""
    import json
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return frozenset()
    try:
        rows = conn.execute(
            "SELECT m.mailbox_id, m.upn, m.identities FROM mailboxes m JOIN mailbox_purpose "
            "p ON p.mailbox_id = lower(m.mailbox_id) WHERE p.purpose = 'shared'").fetchall()
    except sqlite3.Error:
        return frozenset()
    finally:
        conn.close()
    out: set[str] = set()
    for mailbox_id, upn, identities in rows:
        out |= {str(mailbox_id or "").lower(), str(upn or "").lower()}
        try:
            out |= {str(i).lower() for i in json.loads(identities or "[]")}
        except (TypeError, ValueError):
            pass
    return frozenset(o for o in out if o)


def index(state_dir: str | Path | None = None) -> Index:
    """This host's index (``index_of`` over the org chart capture, the mail capture's
    shared mailboxes left out), read again whenever either store changes; empty without a
    readable org chart (no department grants anything)."""
    from integrations.capture_org import current_rows
    org, mail = org_db(state_dir), mail_db(state_dir)

    def stamp(p: Path) -> int:
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return -1
    key = (stamp(org), stamp(mail))
    if key[0] < 0:
        return Index()
    with _LOCK:
        held = _CACHE.get(str(org))
        if held is not None and held[0] == key:
            return held[1]
    built = index_of(current_rows(org), shared_accounts(mail))
    with _LOCK:
        _CACHE[str(org)] = (key, built)
    return built


def departments_of(identities: Iterable[object],
                   idx: Mapping[str, frozenset[str]] | None = None) -> frozenset[str]:
    """The department tokens of the people these identities (object ids, addresses) name."""
    idx = index() if idx is None else idx
    out: set[str] = set()
    for ident in identities:
        if isinstance(ident, str) and ident.strip() and not is_token(ident):
            out |= idx.get(ident.strip().lower(), frozenset())
    return frozenset(out)


def people_count(identities: Iterable[object], idx: Index | None = None) -> int:
    """How many PERSONS these identities name: only accounts the index holds as a person
    count, an object id and an address of one person once; anything else (a room, a guest,
    a shared mailbox, an account with no name, an identity the org chart does not hold)
    counts 0."""
    idx = index() if idx is None else idx
    person = getattr(idx, "person", {})
    return len({person[i] for i in (str(x).strip().lower() for x in identities
                                    if isinstance(x, str)) if i in person})


def meeting_departments(identities: Iterable[object], idx: Index | None = None,
                        environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """The department tokens a meeting of these people grants: none below ``min_people``."""
    idx = index() if idx is None else idx
    identities = list(identities)
    if people_count(identities, idx) < min_people(environ):
        return frozenset()
    return departments_of(identities, idx)


def reader_side(own: Iterable[str], environ: Mapping[str, str] | None = None,
                idx: Index | None = None) -> dict[str, Any]:
    """The reader's side of the transcript door (``plx.reader_self`` beside ``full``),
    decided NOW from the live index (the item gate decides from the same index, the same
    way: ``department_allows``): ``ids`` their own identities (the attendee rule; none while
    ``off``); for the department rule (``department`` only) ``dept_ids`` every identity of
    the persons in the reader's departments, ``person`` every indexed person's identities
    (to count a meeting's persons) and ``min`` (``min_people``). The guarded view admits a
    row when its participants meet ``ids``, or meet ``dept_ids`` while they name at least
    ``min`` persons of ``person``."""
    own = sorted({str(i).strip().lower() for i in own if isinstance(i, str) and i.strip()})
    if not attendees_read(environ):
        return {"ids": []}
    if not departments_read(environ):
        return {"ids": own}
    idx = index() if idx is None else idx
    mine = departments_of(own, idx)
    peers = sorted(i for i, tokens in idx.items() if tokens & mine) if mine else []
    return {"ids": own, "dept_ids": peers, "person": dict(getattr(idx, "person", {})),
            "min": min_people(environ)}


def department_allows(people: Iterable[object], reader: Iterable[object],
                      idx: Index | None = None,
                      environ: Mapping[str, str] | None = None) -> bool:
    """The department rule: on (``department``), a meeting of at least ``min_people``, the
    reader a person in a department of one of its people."""
    if not departments_read(environ):
        return False
    idx = index() if idx is None else idx
    return bool(meeting_departments(people, idx, environ) & departments_of(reader, idx))


def shares_department(people: Iterable[object], reader: Iterable[object],
                      idx: Index | None = None,
                      environ: Mapping[str, str] | None = None) -> bool:
    return department_allows(people, reader, idx, environ)


def item_allows(entitlement: Any, source_acl: Any, statuses: Iterable[str]) -> bool:
    """The attendee rule of the item gate for a transcript original: the employee's own
    identity on its people list, only while the switch lets attendees read."""
    return attendees_read() and bool(entitlement.item_acl_allows(source_acl,
                                                                 statuses=statuses))


__all__ = ["DEFAULT_MIN_PEOPLE", "Index", "MIN_PEOPLE_ENV", "MODES", "MODE_ENV", "PREFIX",
           "attendees_read", "department_allows", "departments_of", "departments_read",
           "index", "index_of", "is_person", "is_token", "item_allows", "meeting_departments",
           "min_people", "mode", "org_db", "people_count", "reader_side", "shared_accounts",
           "shares_department", "token"]
