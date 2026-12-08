"""Read captured mail and Teams items whole, for the model: bodies and every attachment's text.

The capture stores (``<state>/mail-capture/capture.db``, ``<state>/teams-capture/capture.db``:
SQLite on the box, bodies and attachment readings in their blob files) hold what Postgres only
indexes: the full text. ``read`` returns it for a list of handles the model found (``plx.search``,
a ``plx.sql`` row's ``handle``), each through the gate every other reader of the capture uses,
never a second one:

* a ``graph-mail://`` message or attachment: ``CaseRuntime.mail_capture`` (the employee gate,
  the live mailbox audience, the case mail scope, the item ACL, the people exclusion: an
  excluded person's mail, or any while the guard cannot decide, reads for nobody); a message
  read brings its attachments, each read through that same gate again (``text=True``: the
  attachment's captured reading, as ``plx.read`` serves it);
* a ``teams-chat://`` / ``teams-channel://`` message: ``CaseRuntime.resolve_citation`` (the
  conversation's captured membership against the reader's own identities, the exclusion).

A handle the gate refuses and one the capture does not hold read alike (``withheld``): nothing
tells which. A handle of any other scheme is ``not_capture`` (fail closed, typed). An unreadable
store is ``unreadable`` for that handle with the error's type, logged: never an empty success.

Short reads only (12-06: a held read transaction pinned 42 GB of the mail store's WAL): the
gates read on the runtime's own read-only connection statement by statement, and the one read
this module makes itself (a message's attachment handles) is a single autocommit SELECT on a
connection opened read-only for it and closed at once. No transaction spans two statements.

Search is not here: the full text is searched where it is indexed and permission-filtered in
the statement (Postgres, on the standby: ``plx.search``'s comms leg over the message bodies,
``biz_sql.attachments`` by name, the document text index for attachment text); a scan of the
blob files per question would read tens of GB on the box. ``read`` takes those hits' handles.

    from operating import capture_reads
    capture_reads.read(runtime, actor, ["graph-mail://...", "teams-chat://..."])
    -> {"items": [{"handle", "kind", "status", "row"?, "attachments"?, "reason"?}], "counts"}
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

LOG = logging.getLogger("operating.capture_reads")
MAIL = "graph-mail://"
TEAMS = ("teams-chat://", "teams-channel://")
# the per-handle statuses ``read`` returns (one definition; the tool's output names them)
READ, WITHHELD, NOT_CAPTURE, UNREADABLE, INVALID = (
    "read", "withheld", "not_capture", "unreadable", "invalid")
STATUSES = (READ, WITHHELD, NOT_CAPTURE, UNREADABLE, INVALID)


def kind_of(handle: Any) -> str | None:
    """``mail``, ``teams`` or None (not a capture handle this module reads)."""
    if not isinstance(handle, str) or not handle:
        return None
    if handle.startswith(MAIL):
        return "mail"
    if handle.startswith(TEAMS):
        return "teams"
    return None


def _attachment_handles(store: Path, message_handle: str) -> list[str]:
    """The captured attachments' handles of one message version: one autocommit SELECT on a
    read-only connection opened for it and closed at once (no read transaction is kept)."""
    if not store.is_file():
        raise FileNotFoundError(str(store))
    conn = sqlite3.connect(store.as_uri() + "?mode=ro", uri=True, timeout=5.0,
                           isolation_level=None, check_same_thread=False)
    try:
        rows = conn.execute(
            "SELECT l1_handle FROM attachments WHERE message_handle = ? AND "
            "l1_handle IS NOT NULL ORDER BY l1_handle", (message_handle,)).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def _unresolvable() -> tuple[type, ...]:
    from operating.case_runtime import CitationUnresolvable
    return (CitationUnresolvable,)


def _gated_mail(runtime: Any, actor: Any, handle: str) -> dict[str, Any] | None:
    """``runtime.mail_capture(handle, actor, text=True)``: the capture's view for this reader,
    or None when the gate refuses it or the capture does not hold it (alike)."""
    try:
        found = runtime.mail_capture(handle, actor, text=True)
    except _unresolvable():
        return None
    return dict(found) if isinstance(found, Mapping) else None


def _one(runtime: Any, actor: Any, handle: Any, mail_store: Path,
         attachments: bool) -> dict[str, Any]:
    kind = kind_of(handle)
    if kind is None:
        return {"handle": handle if isinstance(handle, str) else repr(handle)[:200],
                "status": NOT_CAPTURE if isinstance(handle, str) and handle else INVALID}
    try:
        if kind == "teams":
            try:
                found = runtime.resolve_citation(handle, actor)
            except _unresolvable():
                found = None
            if not isinstance(found, Mapping):
                return {"handle": handle, "kind": kind, "status": WITHHELD}
            return {"handle": handle, "kind": kind, "status": READ,
                    "row": dict(found.get("row") or {}),
                    "recorded_at": found.get("recorded_at")}
        found = _gated_mail(runtime, actor, handle)
        if found is None:
            return {"handle": handle, "kind": kind, "status": WITHHELD}
        out: dict[str, Any] = {"handle": handle, "kind": kind, "status": READ,
                               "relation": found.get("relation"),
                               "row": dict(found.get("row") or {}),
                               "recorded_at": found.get("recorded_at")}
        if found.get("status") == "changed_since":
            out["changed_since"] = True
            out["current_citation"] = found.get("current_citation")
        if attachments and found.get("relation") == "graph-mail.message":
            atts, withheld = [], 0
            for att in _attachment_handles(mail_store, handle):
                got = _gated_mail(runtime, actor, att)
                if got is None:
                    withheld += 1   # the gate refused it: counted, nothing of it shown
                    continue
                atts.append({"handle": att, "row": dict(got.get("row") or {})})
            out["attachments"] = atts
            if withheld:
                out["attachments_withheld"] = withheld
        return out
    except (sqlite3.Error, OSError) as exc:
        LOG.warning("capture read failed for a %s handle: %s", kind, type(exc).__name__)
        return {"handle": handle, "kind": kind, "status": UNREADABLE,
                "reason": f"the capture store could not be read ({type(exc).__name__})"}


def read(runtime: Any, actor: Any, handles: Sequence[Any] | Iterable[Any], *,
         attachments: bool = True) -> dict[str, Any]:
    """Every handle's captured item for ``actor`` (``runtime``: the host's ``CaseRuntime``),
    in the order given, each once (a repeated handle is read once and listed once): a mail
    message with its body (``row.body_text``) and, with ``attachments``, every attachment the
    reader may read with its text (``row.content_text``); a Teams message with its body. Each
    item's ``status`` is one of ``STATUSES``; ``counts`` sums them. Every handle is read, however
    many (the caller pages the result to the model if it must)."""
    if isinstance(handles, (str, bytes)):
        handles = [handles]
    from integrations.capture_mail import DB_FILE, STORE_DIR
    mail_store = Path(runtime.mail_capture_dir).expanduser() / STORE_DIR / DB_FILE
    items, seen = [], set()
    for handle in handles:
        key = handle if isinstance(handle, str) else repr(handle)
        if key in seen:
            continue
        seen.add(key)
        items.append(_one(runtime, actor, handle, mail_store, attachments))
    counts = {s: 0 for s in STATUSES}
    for item in items:
        counts[item["status"]] += 1
    return {"items": items, "counts": counts}
