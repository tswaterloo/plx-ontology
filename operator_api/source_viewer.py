"""The in-app source viewer's reads beyond the cited item itself (``/source?handle=``).

``/api/source`` gives the cited item, opened with this reader's own permissions; this module
gives:

* ``_kept``: a mail attachment or SharePoint file as this reader's host opens it, kept a
  short while per reader; the file viewer (``file_pages``: its grid and pages, read and
  drawn in the build sandbox) opens files through it. A file is opened only through
  ``file_finder.original`` (the reader's host gate, as ``/api/files/original``).
* ``meeting_notes``: the invitation text an event's capture holds (Outlook's preview of
  its body: the capture reads no more).

The conversation read around a cited email or Teams message (``/api/source/conversation``)
was removed 12-15: no screen called it. Evidence: isolated-fixture.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional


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
