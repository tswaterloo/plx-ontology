"""The stores' side of the record door: who is reading now, and one call that seals or opens
a store's text values (``sealed``'s codec, ``client``'s batched door call).

The API names the reader for the length of a request: its middleware calls ``begin_request``
and its reader dependency ``note_session`` with the verified session (``door_identity``:
``{"session": {"oid", "roles", "name"}}`` in local mode; ``{"token": ...}`` once the door's
Entra app exists). ``reading_as`` does the same for code outside a request (tests, a job
acting for a person); a background job reads as ``{}`` and is the transport's identity. A store never asks who
is reading: it calls ``open_values`` and gets, per value, the text, or a typed ``NotOpened``
(withheld by the door, unreadable, or no reader set) that it shows as such, never as empty.

The door itself: ``PLX_RECORD_DOOR_CONFIG`` (a ``local`` config file) builds the local door
with the interim key; nothing is built while ``PLX_RECORD_SEAL`` is off.
"""
from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass
import os
import threading
from typing import Any, Iterator, Mapping, Optional, Sequence

from operating.record_door import sealed
from operating.crypto.envelope import AccessLabel
from operating.record_door.policy import person_label

_READER: contextvars.ContextVar[Optional[Mapping[str, Any]]] = contextvars.ContextVar(
    "record_door_reader", default=None)
# the API's per-request holder (``begin_request`` in its middleware, ``note_session`` in its
# reader dependency): a dependency runs on another thread with a copy of the context, so it
# fills this shared dict instead of setting a context variable (as the identity vault does)
_REQUEST: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "record_door_request", default=None)
FULL_ROLE, STAFF_ROLE = "Door.FullReader", "Door.Staff"
CONFIG = "PLX_RECORD_DOOR_CONFIG"


@dataclass(frozen=True)
class NotOpened:
    """A sealed value this read could not show: ``why`` is ``withheld`` (the door decided the
    reader may not open it), ``no_reader`` (nobody is reading: a background path that does not
    need the text), ``refused:<code>`` (the whole call was refused: frozen, stopped, ...) or
    ``unreadable:<reason>``."""
    why: str


@contextlib.contextmanager
def reading_as(who: Mapping[str, Any]) -> Iterator[None]:
    token = _READER.set(dict(who))
    try:
        yield
    finally:
        _READER.reset(token)


def read_for_task(who: Optional[Mapping[str, Any]]) -> None:
    """``who`` reads for the rest of the current task (a websocket's own task: each socket
    runs in its own context, and the threads it hands work to copy it). None: nobody."""
    _READER.set(dict(who) if who is not None else None)


def begin_request() -> Optional[dict]:
    """A fresh per-request holder (the API middleware); None while sealing is off."""
    if sealed.mode() == "off":
        return None
    holder: dict = {"who": None}
    _REQUEST.set(holder)
    return holder


def door_identity(session: Any) -> Optional[dict[str, Any]]:
    """Who the door is told is reading, from the API's verified session (LOCAL MODE: the
    door trusts the API's session until its Entra app exists; ``door.Door.trust_sessions``):
    the employee's directory id, and the roles the door policy names: ``Door.Staff`` for an
    employee, ``Door.FullReader`` too for one holding the full-read grant.
    None for anything that is not an employee's own session (a link, a service, a view-as,
    the canary): it opens nothing."""
    if session is None or getattr(session, "service", None) or getattr(session, "view_as", False) \
            or getattr(session, "canary", False):
        return None
    oid = getattr(session, "subject_oid", None)
    employee = getattr(session, "employee", None)
    principal = getattr(employee, "principal", None) if employee is not None else None
    if not oid and isinstance(principal, str) and principal.startswith("employee:"):
        oid = principal[len("employee:"):]
    if not isinstance(oid, str) or not oid.strip() or employee is None:
        return None
    roles = [STAFF_ROLE] + ([FULL_ROLE] if getattr(session, "access", None) else [])
    return {"session": {"oid": oid, "roles": roles, "name": str(getattr(session, "email", "")
                                                                 or "")}}


def note_session(session: Any) -> None:
    """The request's reader for the door, once the API resolved its session (fills the
    request's holder; a no-op while sealing is off or outside a request)."""
    holder = _REQUEST.get()
    if holder is not None:
        holder["who"] = door_identity(session)


def current_reader() -> Optional[Mapping[str, Any]]:
    """``reading_as``'s reader, else the API request's."""
    who = _READER.get()
    if who is not None:
        return who
    holder = _REQUEST.get()
    return holder.get("who") if holder is not None else None


class _Door:
    _lock = threading.Lock()
    _built: Optional[tuple[Any, Any]] = None

    @classmethod
    def get(cls) -> tuple[Any, Any]:
        """(sealer, client) from ``PLX_RECORD_DOOR_CONFIG``; built once per process."""
        with cls._lock:
            if cls._built is None:
                from pathlib import Path
                from operating.record_door import local
                path = os.environ.get(CONFIG)
                if not path:
                    raise sealed.RecordSealConfigError(
                        f"{sealed.SWITCH} is not off but {CONFIG} is not set")
                cfg = local.load(Path(path))
                cls._built = (sealed.Sealer(local.writer(cfg)), local.client(cfg))
            return cls._built

    @classmethod
    def use(cls, sealer: Any, client: Any) -> None:
        """Tests and the benchmark: this sealer and client instead of the config's."""
        with cls._lock:
            cls._built = (sealer, client)

    @classmethod
    def reset(cls) -> None:
        with cls._lock:
            cls._built = None


use_door, reset_door = _Door.use, _Door.reset


def _label(owner: Any) -> AccessLabel:
    return owner if isinstance(owner, AccessLabel) else person_label(owner)


def seal_value(table: str, column: str, row: str, owner_oid: Any, text: Optional[str]
               ) -> Optional[str]:
    """``text`` as a store writes it: sealed for its owner (a person's oid, or the row's
    ``AccessLabel``) when ``PLX_RECORD_SEAL`` is on,
    else as given. A row with no owner id is written plain only when sealing is off: with it
    on, a row nobody owns is refused (``ValueError``), never written unbound."""
    if text is None or sealed.mode() != "on":
        return text
    sealer, _client = _Door.get()
    return sealer.seal(table, column, row, text, _label(owner_oid))


def open_values(table: str, column: str, rows: Sequence[tuple[str, str, Any]], *,
                purpose: str) -> list[Any]:
    """[(row key, owner oid or the row's ``AccessLabel``, stored value)] -> the values as the reader may see them: a plain
    value as it is, each sealed one opened in ONE door call for all of them, or a ``NotOpened``.
    Raises nothing for a refusal: each sealed value says why it is not shown."""
    out: list[Any] = [v for _, _, v in rows]
    todo = [i for i, (_, _, v) in enumerate(rows) if sealed.is_sealed(v)]
    if not todo:
        return out
    who = current_reader()
    if who is None:
        for i in todo:
            out[i] = NotOpened("no_reader")
        return out
    from operating.crypto.errors import CryptoError
    from operating.record_door.client import Cell, DoorRefused, Unreadable, WITHHELD
    cells, at = [], {}
    for i in todo:
        row, oid, value = rows[i]
        try:
            blob = sealed.blob_of(value)
        except CryptoError:
            out[i] = NotOpened("unreadable:not_base64")
            continue
        ref = str(i)
        at[ref] = i
        cells.append(Cell(ref, table, column, row, _label(oid) if oid else
                          person_label("?"), blob))
    if not cells:
        return out
    _sealer, client = _Door.get()
    try:
        got = client.open(who, cells, purpose=purpose)
    except DoorRefused as error:
        for i in at.values():
            out[i] = NotOpened(f"refused:{error.code}")
        return out
    for ref, value in got.items():
        i = at[ref]
        if value is WITHHELD:
            out[i] = NotOpened("withheld")
        elif isinstance(value, Unreadable):
            out[i] = NotOpened(f"unreadable:{value.reason}")
        else:
            out[i] = value
    return out
