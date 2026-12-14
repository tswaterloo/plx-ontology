"""The in-app source viewer's reads beyond the cited item itself (``/source?handle=``).

Every cited source opens in the Workbench as it looks in its own system, with this reader's
own permissions and no second sign-in. ``/api/source`` gives the item; this module gives
what sits around it:

* ``conversation``: an email's whole conversation, in order (every mailbox's copy of its
  messages, one per message, the reader's own copy first: ``mail_conversations.
  conversation_of``, the one definition of a conversation), or a Teams message's chat
  around it (the ``LEAD`` messages before it and ``PAGE`` after, then ``PAGE`` a page with
  ``earlier``/``later`` cursors that reach every message of the chat).
* ``_kept``: a mail attachment or SharePoint file as this reader's host opens it, kept a
  short while per reader; the file viewer (``file_pages``: its grid and pages, read and
  drawn in the build sandbox) opens files through it.
* ``meeting_notes``: the invitation text an event's capture holds (Outlook's preview of
  its body: the capture reads no more).

Permissions (the same as ``/api/source``): the cited item is opened first through
``backend.source`` (the door, the audience, the people exclusion and view-as all decide
it); not theirs reads as not found, and nothing else is read. What sits around it is read
only through the reader's own Postgres door (the person views ``biz_person.emails`` and
``teams_messages``, whose guarded statements apply the audience and the exclusion per row),
so a message the reader may not open is never listed. A file is opened only through
``file_finder.original`` (the reader's host gate, as ``/api/files/original``).

A read that fails is said (``ViewerUnread``, a typed 503), never shown as an empty
conversation. Evidence: isolated-fixture.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from . import models as m
from .errors import UserFacing

LOG = logging.getLogger(__name__)

PAGE = 40   # Teams messages per side per page (display paging: the cursors reach all)
LEAD = 5    # the messages just before a cited Teams message on the first page, as Teams opens it


class ViewerUnread(UserFacing):
    """What sits around a source could not be read just now (said, never empty)."""

    def __init__(self, what: str) -> None:
        super().__init__("viewer_unread", f"The rest of this {what} couldn't be read just now. "
                                          "Try again in a moment.", 503)


# ------------------------------------------------------------------------------ door


def _door(backend: Any, reader: Any) -> tuple[str, Mapping[str, str]]:
    """``(dsn, settings)`` of the reader's own comms door; ``ViewerUnread`` when the server
    holds none for them (never a read around the door)."""
    doors = getattr(backend, "doors", None)
    held = doors.get(reader) if doors is not None else None
    if held is None and doors is not None and callable(getattr(doors, "decide_now", None)):
        held = doors.decide_now(reader)
    if held is None or len(held) < 3 or not held[2]:
        LOG.warning("source viewer: no comms door for the reader")
        raise ViewerUnread("conversation")
    return held[1], held[2]


def _read(backend: Any, reader: Any, work: Callable[[Any, str], Any], what: str) -> Any:
    """``work(conn, person_schema)`` in one read-only snapshot through the reader's door."""
    from operating.ontology_tools_sql import scoped_read
    from operating.page_reads import pool_for
    from operating.pg import business_views as bv, sql_views
    from .serving import READ_TIMEOUT_SECONDS
    dsn, comms = _door(backend, reader)
    schema = sql_views.person_schema(bv.SCHEMA)
    try:
        with pool_for(dsn).connection() as pg:
            return scoped_read(pg, None, lambda conn: work(conn, schema),
                               float(READ_TIMEOUT_SECONDS), person=True, as_role=False,
                               extra=comms, lock_ms=200)
    except Exception:  # noqa: BLE001 - said to the reader as unread, logged here
        LOG.warning("source viewer: the %s could not be read", what, exc_info=True)
        raise ViewerUnread(what) from None


def _iso(v: Any) -> str:
    return v.isoformat() if hasattr(v, "isoformat") else str(v or "")


def _opened(backend: Any, reader: Any, handle: str) -> m.SourceView:
    """The cited source as ``/api/source`` opens it for this reader (its gates decide it);
    not theirs raises the same not-found."""
    return backend.source(reader, handle, 0)


# ------------------------------------------------------------------------------ conversation


def conversation(backend: Any, reader: Any, handle: str, cursor: str = "") -> m.SourceConversation:
    """The conversation a cited email or Teams message sits in, as this reader may read it.
    ``cursor`` (a Teams chat): ``earlier:<at>|<handle>`` or ``later:<at>|<handle>`` from a
    previous page. Anything else is refused (``ValueError``)."""
    if not isinstance(handle, str) or not handle.startswith(
            ("graph-mail://", "teams-chat://", "teams-channel://")) or "#" in handle:
        raise ValueError("unsupported")
    view = _opened(backend, reader, handle)
    if handle.startswith("graph-mail://"):
        if cursor:
            raise ValueError("unsupported")
        return _email_conversation(backend, reader, view.handle or handle)
    return _teams_conversation(backend, reader, handle, cursor)


def _own_mailboxes(backend: Any, reader: Any) -> list[str]:
    from .card_evidence import link_reader
    try:
        return sorted(link_reader(backend, reader).mailboxes)
    except Exception:  # noqa: BLE001 - the cited copy is preferred instead; logged
        LOG.warning("source viewer: the reader's mailboxes were not read", exc_info=True)
        return []


def _email_conversation(backend: Any, reader: Any, handle: str) -> m.SourceConversation:
    from operating.mail_conversations import conversation_of
    own = _own_mailboxes(backend, reader)

    def work(conn: Any, schema: str) -> list[tuple]:
        return conversation_of(conn, f"{schema}.emails", handle, own)

    rows = _read(backend, reader, work, "conversation")
    if not any(r[9] for r in rows):
        # the source opened but its door's view does not hold it (not yet in the views):
        # the message alone, said so, never another message in its place
        return m.SourceConversation(handle=handle, kind="email", messages=[], complete=False,
                                    note="The rest of this conversation is not in the records yet.")
    messages = [m.ConversationMessage(
        handle=str(r[0]), at=_iso(r[1]), sender=str(r[2] or ""),
        to=[str(x) for x in (r[3] or ())], cc=[str(x) for x in (r[4] or ())],
        subject=str(r[5] or ""), preview=str(r[6] or ""), attachments=int(r[7] or 0),
        mailbox=str(r[8] or ""), cited=bool(r[9])) for r in rows]
    return m.SourceConversation(handle=handle, kind="email", messages=messages, complete=True,
                                title=next((x.subject for x in messages if x.cited), None))


def _teams_sender(author: Any, sender: Any) -> str:
    if author:
        return str(author)
    if not sender:
        return ""
    try:
        got = json.loads(sender) if isinstance(sender, str) else sender
    except ValueError:
        return str(sender)
    if isinstance(got, Mapping):
        return str(got.get("display_name") or got.get("displayName") or got.get("name") or "")
    return str(sender)


def _cursor(raw: str) -> tuple[str, dt.datetime, str]:
    side, _, rest = raw.partition(":")
    at, _, h = rest.partition("|")
    if side not in ("earlier", "later") or not h:
        raise ValueError("unsupported")
    try:
        when = dt.datetime.fromisoformat(at)
    except ValueError:
        raise ValueError("unsupported") from None
    return side, when, h


def _teams_conversation(backend: Any, reader: Any, handle: str, cursor: str) -> m.SourceConversation:
    from .backend_screens import ScreensMixin
    where, params = ScreensMixin.teams_where(handle)
    side, when, after_h = _cursor(cursor) if cursor else ("", None, "")
    cols = ("handle, created_at, author, sender, said, message_type, chat_topic, chat_type, "
            "subject")

    def work(conn: Any, schema: str) -> dict[str, Any]:
        table = f"{schema}.teams_messages"
        cited = conn.execute(
            f"SELECT chat, created_at, handle FROM {table} WHERE {where} "
            "ORDER BY (handle = %(h)s OR handle = %(ch)s) DESC, created_at DESC NULLS LAST LIMIT 1",
            params).fetchone()
        if cited is None or not cited[0]:
            return {"cited": cited}
        chat = {"chat": cited[0]}
        if side:
            key = {**chat, "at": when, "k": after_h}
            if side == "earlier":
                rows = conn.execute(
                    f"SELECT {cols} FROM {table} WHERE chat = %(chat)s AND (created_at, handle) < "
                    "(%(at)s, %(k)s) ORDER BY created_at DESC, handle DESC LIMIT %(n)s",
                    {**key, "n": PAGE + 1}).fetchall()
                more = len(rows) > PAGE
                return {"cited": cited, "rows": list(reversed(rows[:PAGE])),
                        "earlier": more, "later": None}
            rows = conn.execute(
                f"SELECT {cols} FROM {table} WHERE chat = %(chat)s AND (created_at, handle) > "
                "(%(at)s, %(k)s) ORDER BY created_at, handle LIMIT %(n)s",
                {**key, "n": PAGE + 1}).fetchall()
            return {"cited": cited, "rows": rows[:PAGE], "earlier": None,
                    "later": len(rows) > PAGE}
        key = {**chat, "at": cited[1], "k": cited[2], "n": LEAD + 1}
        before = conn.execute(
            f"SELECT {cols} FROM {table} WHERE chat = %(chat)s AND (created_at, handle) < "
            "(%(at)s, %(k)s) ORDER BY created_at DESC, handle DESC LIMIT %(n)s", key).fetchall()
        after = conn.execute(
            f"SELECT {cols} FROM {table} WHERE chat = %(chat)s AND (created_at, handle) >= "
            "(%(at)s, %(k)s) ORDER BY created_at, handle LIMIT %(n2)s",
            {**key, "n2": PAGE + 2}).fetchall()
        return {"cited": cited, "rows": list(reversed(before[:LEAD])) + after[:PAGE + 1],
                "earlier": len(before) > LEAD, "later": len(after) > PAGE + 1}

    got = _read(backend, reader, work, "chat")
    cited = got.get("cited")
    if cited is None or "rows" not in got:
        return m.SourceConversation(handle=handle, kind="teams", messages=[], complete=False,
                                    note="The rest of this chat is not in the records yet.")
    rows = got["rows"]
    messages = [m.ConversationMessage(
        handle=str(r[0]), at=_iso(r[1]), sender=_teams_sender(r[2], r[3]),
        preview=str(r[4] or ""), kind=str(r[5] or "") or None, cited=str(r[0]) == str(cited[2]))
        for r in rows]

    def edge(rows_: list, first: bool) -> Optional[str]:
        r = rows_[0] if first else rows_[-1]
        return f"{'earlier' if first else 'later'}:{_iso(r[1])}|{r[0]}"
    earlier = edge(rows, True) if got.get("earlier") and rows else None
    later = edge(rows, False) if got.get("later") and rows else None
    head = rows[0] if rows else None
    title = (str(head[6] or head[8] or "") or None) if head is not None else None
    return m.SourceConversation(handle=handle, kind="teams", messages=messages, complete=True,
                                earlier=earlier, later=later, title=title,
                                chat_type=(str(head[7]) if head is not None and head[7] else None))


# ------------------------------------------------------------------------------ files


# a PDF's original, kept a short while for the reader who opened it so each page drawn for
# them is not a second read of the store (``_kept``: per reader, session and handle, never shared)
_KEPT: "OrderedDict[tuple[str, ...], tuple[float, Any]]" = OrderedDict()
_KEPT_LOCK = threading.Lock()
KEEP_SECONDS = 300.0
KEEP_FILES = 16


def _who(reader: Any) -> tuple[str, ...]:
    """Whose read a kept original is: the reader's principals, addresses, object id and
    session together (principals alone are shared: every fixture or role session with the
    same grant has the same ``Reader.key``, and Alice's file was served to Bob, 12-08)."""
    session = getattr(reader, "session", None)
    return (str(getattr(reader, "key", "")), str(getattr(reader, "email", "") or ""),
            str(getattr(session, "email", "") or ""), str(getattr(session, "subject_oid", "") or ""),
            str(getattr(session, "session_ref", "") or ""),
            ",".join(sorted(str(i) for i in (getattr(session, "identities", ()) or ()))))


def _keep(reader: Any, handle: str, got: Any) -> None:
    key = (*_who(reader), handle)
    with _KEPT_LOCK:
        _KEPT[key] = (time.monotonic(), got)
        _KEPT.move_to_end(key)
        while len(_KEPT) > KEEP_FILES:
            _KEPT.popitem(last=False)


def _kept(backend: Any, reader: Any, handle: str) -> Any:
    """The original as this reader's host opens it: the one kept for this very reader and
    session within ``KEEP_SECONDS``, else read again through ``file_finder.original`` (its
    gate)."""
    key = (*_who(reader), handle)
    with _KEPT_LOCK:
        hit = _KEPT.get(key)
        if hit is not None and time.monotonic() - hit[0] < KEEP_SECONDS:
            return hit[1]
    from . import file_finder
    got = file_finder.original(backend, reader, handle)
    _keep(reader, handle, got)
    return got


# ------------------------------------------------------------------------------ meetings


def meeting_notes(state_dir: Optional[Path], handle: str) -> Optional[str]:
    """The invitation text of a calendar event the reader's door already admitted, as the
    meetings capture holds it (Outlook's preview of the body), or None when none is held.
    An unreadable store raises (``sqlite3.Error``): the caller says the notes are unread."""
    if state_dir is None or not handle.startswith("calendar-event://"):
        return None
    from .source_links import _open_capture_store, _split_version
    from urllib.parse import quote, unquote
    _, raw = _split_version(handle, "calendar-event://")
    paths = [raw]
    if "/" in raw:
        box, ev = raw.split("/", 1)
        for cand in (f"{unquote(box)}/{unquote(ev)}",
                     f"{quote(unquote(box), safe='')}/{quote(unquote(ev), safe='')}"):
            if cand not in paths:
                paths.append(cand)
    conn = _open_capture_store(Path(state_dir), "meetings-capture")
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT json_extract(payload, '$.row.body_preview') FROM versions "
            f"WHERE kind = 'calendar_event' AND path IN ({','.join('?' for _ in paths)}) "
            "ORDER BY (superseded_at IS NOT NULL) ASC, capture_id DESC LIMIT 1", paths).fetchone()
    finally:
        conn.close()
    text = str(row[0]).strip() if row and isinstance(row[0], str) else ""
    return text or None
