"""What a Teams chat draft reads of the chat besides its one message (2026-11-18 ceiling
test: a Claude session given the chat's earlier messages and the person's own recent
replies wrote 4/27 sendable replies on the fresh set where the drafter, given the one
message alone, wrote 0/27; the drafter said so itself: "the earlier part of the chat,
which I couldn't read").

* ``chat_thread``: the chat's messages before this one (oldest first, at most ``THREAD``),
  the person's own marked as theirs. The chat is the event's own audience
  (``conversation_id`` is ``teams:chat:<id>``, the capture store's unit): nothing a reader
  of the message may not read. Kept on the item as the message is.
* ``reply_examples``: the person's own replies of the ``EXAMPLE_DAYS`` before the message,
  each with the message it answered, from chats the people exclusion clears and the
  thread screen passes (a pair it refuses is left out, never the whole draft). Style only:
  the writer screens them with the prompt but never takes a figure from them and never
  keeps them on an item (``autopilot_drafter.Material.examples``).

Read-only over ``<state>/teams-capture/capture.db`` (the capture's own store, indexed by
unit); anything unreadable gives nothing (the draft is written from the message alone).
Evidence: isolated-fixture (``operating/tests/test_autopilot_chat.py``); live dry run
2026-11-18 on a copy of the live queue."""
from __future__ import annotations

import html
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

THREAD = 30            # earlier messages of the chat (more: said so, ``shown_list``)
THREAD_CHARS = 3000    # of each (a cut is said in the text, ``shown``)
EXAMPLES = 30          # the person's own replies
EXAMPLE_DAYS = 30
EXAMPLE_CHARS = (250, 300)   # the message answered, the reply
CACHE_SECONDS = 3600   # the person's replies, read once an hour per person

_SQL_UNIT = ("SELECT payload FROM versions WHERE kind = 'teams_chat' AND unit = ? "
             "AND superseded_at IS NULL")
_SQL_SINCE = ("SELECT unit, payload FROM versions WHERE kind = 'teams_chat' "
              "AND superseded_at IS NULL AND json_extract(payload, '$.row.created_at') >= ? "
              "AND instr(payload, ?) > 0")


def _open(state: Path) -> Optional[sqlite3.Connection]:
    path = Path(state) / "teams-capture" / "capture.db"
    if not path.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None


_ANCHOR = re.compile(r'<a\b[^>]*?\bhref="([^"]+)"[^>]*>(.*?)</a>', re.I | re.S)
_TAGS = re.compile(r"<[^>]+>")


def _with_links(row: Mapping[str, Any], text: str) -> str:
    """The message's words with what it carries: every link its HTML holds (the text drops the
    address: a shared page showed as its title, cut at ~100 characters with "…") and every
    attachment it names (its file name and address). 12-02: a run of three shared pages and
    "Kindly go through these" read as one line, and the draft asked to have them resent."""
    carried: list[str] = []
    body = str(row.get("body_content") or "") if row.get("body_content_type") == "html" else ""
    for href, shown in _ANCHOR.findall(body):
        href = html.unescape(href).strip()
        label = " ".join(html.unescape(_TAGS.sub("", shown)).split())
        if not href or href in text:
            continue
        if label and not label.startswith(href[:60]) and not label.endswith("…") and label in text:
            text = text.replace(label, f"{label} <{href}>", 1)     # the page's title, now with its address
        elif label.startswith(href[:60]) or label.endswith("…"):
            text = text.replace(label, f"<{href}>", 1) if label in text else text
            if f"<{href}>" not in text:
                carried.append(f"<{href}>")
        else:
            carried.append(f"{label} <{href}>" if label else f"<{href}>")
    for att in row.get("attachments") or ():
        if isinstance(att, Mapping):
            name = " ".join(str(att.get("name") or "").split())
            url = str(att.get("content_url") or "").strip()
            if name or url:
                carried.append(f"attachment {name} <{url}>".replace(" <>", "").strip())
    return " ".join([text, *carried]) if carried else text


def _message(payload: str) -> Optional[dict[str, str]]:
    """A chat or channel message's time, sender id, name and text; None for anything else
    (a system event, a deleted message, an empty one)."""
    try:
        row = (json.loads(payload) or {}).get("row") or {}
    except (TypeError, ValueError):
        return None
    if row.get("kind") not in ("chat_message", "channel_message") or row.get("deleted_at") or \
            (row.get("message_type") or "message") != "message":
        return None
    text = str(row.get("body_text") or "").strip()
    text = _with_links(row, text) if text else ""
    at = str(row.get("created_at") or "")
    if not text or not at:
        return None
    who = row.get("from")
    if isinstance(who, str) and who.startswith("{"):
        try:
            who = json.loads(who)
        except ValueError:
            who = {}
    who = who.get("user", who) if isinstance(who, Mapping) else {}
    who = who if isinstance(who, Mapping) else {}
    return {"at": at, "sender": str(who.get("id") or "").lower(),
            "name": str(who.get("display_name") or ""), "text": text, "id": str(row.get("id") or "")}


def _chat(conn: sqlite3.Connection, unit: str) -> list[dict[str, str]]:
    out = [m for (p,) in conn.execute(_SQL_UNIT, (unit,)) if (m := _message(p))]
    out.sort(key=lambda m: (m["at"], m["id"]))
    return out


def chat_thread(state: Path, event: Mapping[str, Any], owner: str, reader: str = "",
                most: int = THREAD) -> list[str]:
    """The chat's last ``most`` messages before the event's (module doc), after a line
    saying how many earlier ones are not shown; [] for a channel post, mail, or anything
    unreadable."""
    unit = str(event.get("conversation_id") or "")
    at = str(event.get("at") or "")
    if event.get("channel") != "teams" or not unit.startswith("teams:chat:") or not at:
        return []
    conn = _open(state)
    if conn is None:
        return []
    try:
        msgs = _chat(conn, unit)
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    me = str(owner).lower()
    earlier = [m for m in msgs if m["at"] < at]
    before = earlier[-most:]
    def who(m: Mapping[str, str]) -> str:
        if m["sender"] == me:
            return f"{reader or m['name'] or 'them'} (their own)"
        return m["name"] or "someone"
    from .autopilot_records import shown
    lines = [f"[{m['at'][:16].replace('T', ' ')}] {who(m)}: {shown(m['text'], THREAD_CHARS)}"
             for m in before]
    if len(earlier) > len(before):
        lines.insert(0, f"[{len(earlier) - len(before)} earlier messages not shown]")
    return lines


def _instant(text: str) -> Optional[datetime]:
    try:
        got = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return got if got.tzinfo else got.replace(tzinfo=timezone.utc)


def reply_examples(state: Path, event: Mapping[str, Any], owner: str, people: Any,
                   held: Optional[dict[str, Any]] = None) -> list[str]:
    """The person's own recent chat replies with what each answered (module doc), newest
    last; [] when unreadable. ``held``: a dict kept across calls (the cache)."""
    from .autopilot_drafter import thread_screen
    at = _instant(str(event.get("at") or ""))
    me = str(owner).lower()
    if at is None or not me:
        return []
    since = (at - timedelta(days=EXAMPLE_DAYS)).isoformat()
    cache = held.setdefault("reply_examples", {}) if held is not None else {}
    key = (me, since[:13])
    got = cache.get(key)
    if got is None or time.monotonic() - got[0] > CACHE_SECONDS:
        conn = _open(state)
        if conn is None:
            return []
        try:
            units = sorted({u for u, _p in conn.execute(_SQL_SINCE, (since[:10], me))})
            chats = {u: _chat(conn, u) for u in units}
        except sqlite3.Error:
            return []
        finally:
            conn.close()
        pairs: list[tuple[str, str, str, str]] = []
        for unit, msgs in chats.items():
            if not unit.startswith("teams:chat:") or people is None or \
                    not people.unit_clear(unit):
                continue
            for i, m in enumerate(msgs):
                if m["sender"] != me or i == 0 or msgs[i - 1]["sender"] == me:
                    continue
                pairs.append((m["at"], msgs[i - 1]["name"] or "someone",
                              msgs[i - 1]["text"][:EXAMPLE_CHARS[0]], m["text"][:EXAMPLE_CHARS[1]]))
        pairs.sort()
        got = (time.monotonic(), pairs)
        cache[key] = got
    out = []
    cut = at.isoformat()
    for when, name, asked, said in got[1]:
        if not since <= when < cut:
            continue          # never the reply itself or anything after the message
        line = f"{name} wrote: {asked}\n  -> {said}"
        if thread_screen(people, line):
            continue
        out.append(line)
    return out[-EXAMPLES:]


def message_text(state: Path, event: Mapping[str, Any]) -> str:
    """A chat message's own text from the capture store, for an event typed before the
    store's text index held it (the fast feed takes a message seconds after its capture:
    11-18 live, 6 of 6 of Vince's chat events reached the writer with no text and were
    answered nothing_useful). Same chat (the event's audience), same message id; "" when
    it is not a chat message or cannot be read."""
    unit = str(event.get("conversation_id") or "")
    if event.get("channel") != "teams" or not unit.startswith("teams:chat:"):
        return ""
    try:
        key = json.loads(str(event.get("object_id") or "").split(":", 2)[2])
        mid = str(key.get("id") or "")
    except (IndexError, ValueError, AttributeError):
        return ""
    if not mid:
        return ""
    conn = _open(state)
    if conn is None:
        return ""
    try:
        return next((m["text"] for m in _chat(conn, unit) if m["id"] == mid), "")
    except sqlite3.Error:
        return ""
    finally:
        conn.close()


def _located(state: Path, event: Mapping[str, Any], cache: Optional[dict] = None
             ) -> tuple[list[dict[str, str]], Optional[int]]:
    """The event's chat (its messages, oldest first) and the index of the event's own message in it."""
    unit = str(event.get("conversation_id") or "")
    if event.get("channel") != "teams" or not unit.startswith("teams:chat:"):
        return [], None
    try:
        mid = str(json.loads(str(event.get("object_id") or "").split(":", 2)[2]).get("id") or "")
    except (IndexError, ValueError, AttributeError):
        return [], None
    msgs = cache.get(unit) if cache is not None else None
    if msgs is None:
        conn = _open(state)
        if conn is None:
            return [], None
        try:
            msgs = _chat(conn, unit)
        except sqlite3.Error:
            return [], None
        finally:
            conn.close()
        if cache is not None:
            cache[unit] = msgs
    return msgs, next((i for i, m in enumerate(msgs) if m["id"] == mid), None)


RUN_FALLBACK_SECONDS = 15 * 60   # a chat with too few gaps to learn the sender's rhythm from
RUN_BREAK_RATIO = 3.0            # a jump this big between sorted gaps separates "one go" from "another time"


def _instant_of(at: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return None


def run_gap_limit(msgs: Sequence[Mapping[str, str]]) -> float:
    """How long a gap, in seconds, still keeps two messages of one sender in one go, learned from
    this chat: the gaps between its consecutive messages of one sender fall in two groups (the
    seconds between pages shared one after another, the hours or days between separate times they
    wrote), and the limit is midway (geometrically) at the biggest jump between them. Fewer than
    three such gaps, or no jump of ``RUN_BREAK_RATIO``: ``RUN_FALLBACK_SECONDS``."""
    gaps = []
    for a, b in zip(msgs, msgs[1:]):
        ta, tb = _instant_of(a["at"]), _instant_of(b["at"])
        if a["sender"] == b["sender"] and ta and tb:
            gaps.append(max((tb - ta).total_seconds(), 1.0))
    gaps.sort()
    if len(gaps) < 3:
        return float(RUN_FALLBACK_SECONDS)
    jump = max(range(len(gaps) - 1), key=lambda i: gaps[i + 1] / gaps[i])
    if gaps[jump + 1] / gaps[jump] < RUN_BREAK_RATIO:
        return float(RUN_FALLBACK_SECONDS)
    return (gaps[jump] * gaps[jump + 1]) ** 0.5


def chat_run(state: Path, event: Mapping[str, Any], cache: Optional[dict] = None) -> list[str]:
    """What the sender wrote just before this message, in one go: the messages before it of the
    same sender in the same chat with no one else writing in between and no gap longer than the
    chat's own rhythm (``run_gap_limit``), oldest first, links and attachments included. A person
    shares pages one message at a time and then says "Kindly go through these": the ask is that
    run, not its last line and never what they wrote days before. [] for a message that starts a
    run, a channel post, or anything unreadable. ``cache``: a list's chats read once each."""
    msgs, at = _located(state, event, cache)
    if at is None:
        return []
    limit = run_gap_limit(msgs)
    run: list[str] = []
    later = _instant_of(msgs[at]["at"])
    for m in reversed(msgs[:at]):
        t = _instant_of(m["at"])
        if m["sender"] != msgs[at]["sender"] or t is None or later is None \
                or (later - t).total_seconds() > limit:
            break
        run.append(m["text"])
        later = t
    return list(reversed(run))


def message_with_run(state: Path, event: Mapping[str, Any], text: str,
                     cache: Optional[dict] = None) -> tuple[str, list[str], str]:
    """(what the sender wrote: their run, then the message with its own links and attachments,
    one line each; the run's lines; the message's own text alone). The one rule the draft, the
    card and the stale check share; the card is titled by the own text, never by the run."""
    msgs, at = _located(state, event, cache)
    if at is None:
        return text, [], text
    run = chat_run(state, event, cache)
    own = msgs[at]["text"] or text      # the capture's own words, links included, whatever text was kept
    return "\n".join([*run, own]), run, own
