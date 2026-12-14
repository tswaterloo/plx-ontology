"""What the model reads beside a message: the conversation just before it, the message's
full words, its files and the states of the orders it names (split from
``operating.autopilot``). The per-message triage batch and the reply-rule rechecks that used
to live here are gone (12-09): the per-person model pass (``autopilot_propose``) decides which
events get work; both its reads get this context (``earlier_for``). ``readings``: the
triage readings an older cycle kept (``chat_asks``), still read by the brief.

* ``earlier_of``: what the model reads beside the message, the conversation just before it
  (a mail's quoted message, a chat's last messages, the reader's own marked): on fresh days
  11-19..20 the triage read without it took answers to the reader's own asks ("99 gallons,
  in WH 11", "Those two are correct!") as owing nothing, while the reader acted on them in
  the thread next (customer service 81 -> 52 sends covered vs the rules alone). It is read as context only: it never adds work the message does not ask (held-out 11-18 with that ask: to-dos right 9 of 20).

Model screens (people exclusion, pay or HR, Freightcom) are ``chat_ask_model.screened``:
a screened message is never sent and keeps the rules' answer; the earlier part passes the
drafts' ``thread_screen`` and the Freightcom check first, or none of it is shown.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from .autopilot_queue import Queue

# what the model reads beside a message (every
# remaining cut is said in the text, ``autopilot_records.shown``)
EARLIER = 40              # messages before this one the model reads (a whole thread in practice)
EARLIER_CHARS = 12000     # of each
BODY_CHARS = 12000        # of a mail's own words (the preview is 255)
FILES = 30                # attachments read, each by name and its text
FILE_CHARS = 20000
RECORDS = 40              # the states of the orders a message names
# what the model reads beside a message (``earlier_for``), put on it for the call only
READ_WITH = ("earlier", "full_text", "attachments", "files_unread", "files_not_shown",
             "records")
_HEADER = re.compile(r"^\s*(sent|to|cc|bcc|date|subject|importance)\s*:", re.I)


def _reader_names(owner: str, addresses_of: Mapping[str, Any]) -> list[str]:
    from operating import autopilot      # late: autopilot imports this module
    return autopilot._reader_names(owner, addresses_of)


def earlier_of(st: Any, state: Optional[Path], event: Mapping[str, Any], reader: str,
               reader_names: Sequence[str], addresses_of: Mapping[str, Any], people: Any,
               ctx: Callable[[], Any]) -> list[str]:
    """The conversation just before ``event`` as its reader saw it (module doc), oldest
    first, at most ``EARLIER`` lines of ``EARLIER_CHARS``; [] when there is none, it cannot
    be read, or any of it fails the screens (an excluded person's words, pay or HR,
    Freightcom): the message is then read alone, as before."""
    from .autopilot_drafter import thread_screen
    try:
        if event.get("channel") == "teams":
            if state is None:
                return []
            from .autopilot_chat import chat_thread
            name = reader_names[0].capitalize() if reader_names else ""
            lines = chat_thread(state, event, reader, name, most=EARLIER)
            raw = "\n".join(lines)
        elif event.get("channel") == "mail":
            from .autopilot_work import body_text
            text = str(body_text(ctx(), event) or "")
            if "\nFrom:" not in text:
                return []
            quoted = text.split("\nFrom:", 1)[1].split("\nFrom:", 1)[0]
            raw = "From:" + quoted      # screened whole: its header names who wrote it
            head, _, rest = quoted.partition("\n")
            body = " ".join(ln.strip() for ln in rest.splitlines()
                            if ln.strip() and not _HEADER.match(ln))
            mine = {str(a).lower() for a in addresses_of.get(reader, ())} | {reader.lower()}
            own = any(a and a in head.lower() for a in mine) or any(
                n and len(n) > 2 and n.lower() in head.lower() for n in reader_names)
            who = "the reader (their own)" if own else head.split("<")[0].strip() or "someone"
            lines = [f"{who}: {body}"] if body else []
        else:
            return []
        from .autopilot_records import shown
        lines = [shown(" ".join(str(x).split()), EARLIER_CHARS) for x in lines if str(x).strip()]
        joined = "\n".join(lines)
        if not lines or any(thread_screen(people, t)
                            for t in (raw, joined)):
            return []
        return lines
    except Exception:  # noqa: BLE001 - unreadable: the message is read alone
        return []


def _unmarked(cell: Any) -> bool:
    """A cell that carries no marking (finance, pii, payroll, ...): an absent, empty or
    ``[]`` markings value; anything else, unreadable included, counts as marked."""
    raw = cell.get("markings") if isinstance(cell, Mapping) else None
    if raw in (None, "", [], ()):
        return True
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return False
    return isinstance(raw, (list, tuple)) and not raw


class Unmarked:
    """A handler context whose ``read`` keeps only the cells that carry no marking: the
    triage model reads an order's state for any reader of the message, before any item or
    reader check exists, so a finance (or any other) marked cell is never put in its
    prompt (fail closed; the item the reading leads to carries the records' markings and
    passes the reader's own check, ``autopilot_engine``)."""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ctx, name)

    def read(self, ids: Any, props: Any) -> dict[str, dict[str, Any]]:
        return {oid: {p: cell for p, cell in (row or {}).items() if _unmarked(cell)}
                for oid, row in self._ctx.read(ids, props).items()}


def content_of(event: Mapping[str, Any], people: Any, ctx: Callable[[], Any]
               ) -> dict[str, Any]:
    """What the model reads of a mail beyond its 255-character preview (content audit
    11-22): its own words in full (to ``BODY_CHARS``, the quoted thread cut), its
    attachments by name and the start of their text, and the state of the orders it names
    (an outside sender's own customer's orders only, ``autopilot_handlers.senders_own``),
    each piece screened like the earlier part (excluded people, pay or HR, Freightcom) and
    left out when it fails. ``files_unread``: attachments with no text to read, said so."""
    from .autopilot_drafter import thread_screen
    if event.get("channel") != "mail":
        return {}
    out: dict[str, Any] = {}

    def ok(text: str) -> bool:
        return bool(text.strip()) and not thread_screen(people, text)
    try:
        from . import autopilot_handlers as ah
        from .autopilot_work import _current, _status_lines, attachments, body_text
        c = ctx()
        own = str(body_text(c, event) or "").split("\nFrom:")[0]
        from .autopilot_records import shown
        own = shown(" ".join(own.split()), BODY_CHARS)
        if len(own) > len(str(event.get("text") or "")) and ok(own):
            out["full_text"] = own
        unread: list[dict[str, str]] = []
        found = attachments(c, event, unread=unread)
        files = [f for f in found[:FILES] if ok(f"{f['name']}\n{f['text'][:FILE_CHARS]}")]
        if len(found) > FILES:
            out["files_not_shown"] = len(found) - FILES
        if files:
            out["attachments"] = [f"{f['name']}: {shown(' '.join(f['text'].split()), FILE_CHARS)}"
                                  for f in files]
        if unread:
            out["files_unread"] = len(unread)
        named = ah._records_named(c, {"subject": event.get("subject") or "", "text": own,
                                      "records": event.get("records") or []})
        orders = _current(c, [o for o in named if o.startswith("SalesOrder:")])[:RECORDS]
        mine = ah.senders_own(c, {**event, "text": own}, orders) if orders else []
        # the order state from unmarked cells only (``Unmarked``): no reader door here
        lines = _status_lines(Unmarked(c), mine)[0] if mine else []
        if lines and ok("\n".join(lines)):
            out["records"] = lines
    except Exception:  # noqa: BLE001 - unreadable: the preview alone, as before
        return out
    return out


def earlier_for(st: Any, queue: Queue, people: Any, addresses_of: Mapping[str, Any],
                as_of: Any, domains: Sequence[str]
                ) -> Callable[[Mapping[str, Any], str], dict[str, Any]]:
    """``earlier_of`` for a cycle: the Teams capture of the store's state (a replay's
    ``--capture-state``: ``st.autopilot_state``; live: the queue's state directory)."""
    import time
    from .autopilot_handlers import Ctx
    state = getattr(st, "autopilot_state", None) or queue.path.parent.parent
    state = Path(state) if state else None

    def read(event: Mapping[str, Any], reader: str) -> dict[str, Any]:
        ctx = lambda: Ctx(st, as_of, time.monotonic() + 10, domains)  # noqa: E731
        lines = earlier_of(st, state, event, reader, _reader_names(reader, addresses_of),
                           addresses_of, people, ctx)
        return {**({"earlier": lines} if lines else {}), **content_of(event, people, ctx)}
    return read


def readings(queue_path: Any, readers: Sequence[str], records: Sequence[str]
             ) -> dict[str, str]:
    """``{record id: kind}``: the triage reading kept for each message record (its
    ``object_id``) for one of ``readers`` (the person's own mailbox ids), read-only from the
    autopilot queue at ``queue_path``; a record with no reading, or no readable queue, is
    absent (the caller keeps it)."""
    import sqlite3
    from pathlib import Path
    from .chat_ask_model import triage_of
    path = Path(queue_path) if queue_path else None
    wanted = sorted({str(r) for r in records if r})
    who = sorted({str(r) for r in readers if r})
    if path is None or not path.is_file() or not wanted or not who:
        return {}
    out: dict[str, str] = {}
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return {}
    try:
        for start in range(0, len(wanted), 400):
            chunk = wanted[start:start + 400]
            rows = conn.execute(
                f"SELECT message_id, reason FROM chat_asks WHERE message_id IN "
                f"({','.join('?' * len(chunk))}) AND reader IN ({','.join('?' * len(who))})",
                [*chunk, *who]).fetchall()
            for record, reason in rows:
                kind = triage_of(reason)[0]
                if kind:
                    out[str(record)] = kind
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return out


__all__ = ["earlier_for", "readings"]
