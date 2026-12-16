"""What needs each person now: the one per-person judgement Home's "Needs you" shows (owner
12-09: "Needs you is so bad"; the model reasons, nothing is guessed from shapes).

Two model passes feed it, and nothing else does:

* **messages and events** (``autopilot_propose``): per person, the model decides which new
  events deserve work and which capability. Every event it chose work for is kept here
  (``keep``) with the model's own title, its reason, the exact words it quoted from the
  event and its ``when``;
* **changes in business records** (``alert_judge``): per person, the model decides which
  changes are worth their attention; its alert (``biz.alerts`` rule ``model_alert``,
  read through the reader's door by ``alert_judge.mine``) carries the same fields
  (``judged``).

``merge`` puts both in one list: items that cite the same record (an event's ``records``,
an alert's record and the records it was decided from) are one item with every reason
kept, never two rows ranked two ways. ``order`` is the model's ``when`` (``WHEN``, said to
both passes in the same words), newest first within it. Nothing here reads a title, a
subject or a word to decide anything.

What stays out of the main list is said, never dropped (``split``): what the person
dismissed or moved to later (their remembered choice, ``operator_api.home_needs``), and an
event they have written in the conversation since (``answered``: their own sent mail or chat,
the queue's ``sent`` digests): each goes to the older group with the reason.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import logging
from typing import Any, Iterable, Mapping, Optional, Sequence

LOG = logging.getLogger("operating.needs_judgement")

# The model's word for how soon the person is needed, the same for both passes (one
# definition). The order of this tuple is the list's order; the words are the model's.
WHEN: tuple[tuple[str, str], ...] = (
    ("now", "someone is waiting on them or it costs something every hour it waits"),
    ("today", "it needs them before the day ends"),
    ("soon", "it needs them in the next days"),
    ("later", "theirs to do, but it can wait"),
)
WHEN_WORDS = tuple(w for w, _ in WHEN)
UNSTATED = "unstated"       # a reply without a known ``when``: shown, after the stated ones

# How long a kept judgement stands before the model is asked about it again, with what came
# after the event (``autopilot.moved_pairs``): the span the model's own ``when`` names
# ("before the day ends", "in the next days" ...). Scheduling only: the model decides again
# whether it still needs the person; nothing is closed or hidden by this.
ASK_AGAIN_AFTER_HOURS: dict[str, int] = {"now": 24, "today": 24, "soon": 96, "later": 336,
                                          UNSTATED: 168}

WHEN_PROMPT = ("\"when\": how soon it needs them, one of " + "; ".join(
    f"\"{w}\" ({what})" for w, what in WHEN) + ".")


def when_of(raw: Any) -> str:
    """The model's ``when`` when it is one of ``WHEN_WORDS``; otherwise ``UNSTATED`` (the
    item is still shown, in the last group, and the reader counts it)."""
    word = str(raw or "").strip().lower()
    return word if word in WHEN_WORDS else UNSTATED


@dataclass(frozen=True)
class Need:
    """One thing that needs a person, in the model's words."""
    key: str                         # "event:<event id>" or "alert:<handle>"
    source: str                      # "message" (an event) or "record" (a change)
    title: str
    why: tuple[str, ...]             # every reason kept (a merged item has several)
    evidence: tuple[str, ...] = ()   # exact words the model quoted
    when: str = UNSTATED
    at: str = ""                     # when the event happened / the alert was first raised
    decided_at: str = ""
    model: str = ""
    capability: str = ""             # the work prepared for an event (registry id)
    sender: str = ""
    sender_name: str = ""
    channel: str = ""
    object_type: str = ""
    object_id: str = ""
    records: tuple[str, ...] = ()    # record handles it cites (the merge key)
    cited: tuple[Mapping[str, Any], ...] = ()   # a record alert's records the reader may open
    event_id: str = ""
    conversation: str = ""
    keys: tuple[str, ...] = ()       # every source key merged into it (dismissing one is all)
    owner: str = ""                  # the directory id it was judged for (an event)
    unfound: tuple[str, ...] = ()    # quoted words not found in the event (reported)
    activity: str = ""               # the RACI activity the model matched it to (``org_raci``)

    def as_json(self) -> dict[str, Any]:
        return {k: (list(v) if isinstance(v, tuple) else v)
                for k, v in self.__dict__.items()}


# --------------------------------------------------------------------------- messages/events
def keep(conn: Any, owner: str, event: Mapping[str, Any], decision: Mapping[str, Any],
         now: datetime) -> None:
    """Keep one event the model chose work for (the caller's transaction): the decision as
    the model gave it and the event's own facts the list shows (who, when, where it opens).
    A later decision for the same event and person replaces it."""
    facts = {k: event.get(k) for k in ("event_type", "at", "channel", "object_type",
                                         "object_id", "sender", "sender_name", "subject",
                                         "records", "conversation_id")
             if event.get(k) not in (None, "", [], {})}
    conn.execute(
        "INSERT INTO needs (owner, event_id, decided_at, at, body) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (owner, event_id) DO UPDATE SET decided_at = excluded.decided_at, "
        "at = excluded.at, body = excluded.body",
        (owner, str(event.get("event_id")),
         now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
         str(event.get("at") or "") or None,
         json.dumps({"decision": dict(decision), "event": facts}, sort_keys=True,
                    default=str, ensure_ascii=False)))


def forget(conn: Any, owner: str, event_id: str) -> int:
    """The person's need for an event dropped because the model, asked again, chose no work
    for it (``autopilot.rejudge_requested``): its later judgement, never a rule's. Returns the
    rows removed (the caller's transaction)."""
    return conn.execute("DELETE FROM needs WHERE owner = ? AND event_id = ?",
                        (str(owner), str(event_id))).rowcount


def _handles(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        return (raw,) if raw else ()
    out = []
    for r in raw or ():
        h = r.get("handle") if isinstance(r, Mapping) else r
        if h:
            out.append(str(h))
    return tuple(dict.fromkeys(out))


def read_events(conn: Any, owners: Iterable[str]) -> tuple[list[Need], int]:
    """Every event need kept for any of ``owners`` (no cut), and how many rows could not be
    read (counted and logged, never silently skipped)."""
    owners = sorted({str(o) for o in owners if o})
    if not owners:
        return [], 0
    marks = ",".join("?" * len(owners))
    rows = conn.execute(f"SELECT owner, event_id, decided_at, at, body FROM needs WHERE owner "
                        f"IN ({marks}) ORDER BY at DESC, event_id", owners).fetchall()
    out: list[Need] = []
    bad = 0
    for owner, event_id, decided_at, at, body in rows:
        try:
            got = json.loads(body)
            d, e = got["decision"], got.get("event") or {}
        except (ValueError, KeyError, TypeError):
            bad += 1
            LOG.warning("needs: an unreadable row for %s / %s", owner, event_id)
            continue
        key = f"event:{event_id}"
        out.append(Need(
            key=key, source="message", title=str(d.get("title") or "").strip(),
            why=tuple(x for x in (str(d.get("why") or "").strip(),) if x),
            evidence=tuple(str(x) for x in d.get("evidence") or ()),
            when=when_of(d.get("when")), at=str(at or e.get("at") or ""),
            decided_at=str(decided_at or ""), model=str(d.get("model") or ""),
            capability=str(d.get("capability") or ""), sender=str(e.get("sender") or ""),
            sender_name=str(e.get("sender_name") or ""), channel=str(e.get("channel") or ""),
            object_type=str(e.get("object_type") or ""), object_id=str(e.get("object_id") or ""),
            records=_handles(e.get("records")), event_id=str(event_id),
            conversation=str(e.get("conversation_id") or ""), keys=(key,), owner=str(owner),
            unfound=tuple(str(x) for x in d.get("evidence_not_in_event") or ()),
            activity=str(d.get("activity") or (d.get("open") or {}).get("activity") or "")))
    return out, bad


# --------------------------------------------------------------------------- record changes
def from_alert(row: Mapping[str, Any]) -> Need:
    """A model alert (``alert_judge.mine`` row) as a need: its reason is the model's, its
    ``judged`` the model's when, title and quoted evidence (NULL on alerts written before
    them: the reason alone, when unstated)."""
    judged = row.get("judged") if isinstance(row.get("judged"), Mapping) else {}
    handle = str(row.get("handle") or "")
    cited = tuple(c for c in row.get("cited") or () if isinstance(c, Mapping))
    key = f"alert:{handle}"
    return Need(
        key=key, source="record", title=str(judged.get("title") or "").strip(),
        why=tuple(x for x in (str(row.get("why") or "").strip(),) if x),
        evidence=tuple(str(x) for x in judged.get("evidence") or ()),
        when=when_of(judged.get("when")), at=str(row.get("since") or ""),
        decided_at=str(row.get("last_seen") or row.get("since") or ""),
        model=str(judged.get("model") or ""),
        object_type=str(cited[0].get("type") or "") if cited else "",
        object_id="", records=tuple(dict.fromkeys(
            [handle, *(str(c.get("handle")) for c in cited if c.get("handle"))])),
        cited=cited, keys=(key,), activity=str(judged.get("activity") or ""))


# --------------------------------------------------------------------------- one list
def _rank(n: Need) -> int:
    return WHEN_WORDS.index(n.when) if n.when in WHEN_WORDS else len(WHEN_WORDS)


def merge(needs: Sequence[Need]) -> list[Need]:
    """Items citing a common record are one item (identity, not meaning): the most urgent
    member leads (its title, its place); every reason, quote, record and source key is
    kept. Items citing no record stand alone."""
    parent = list(range(len(needs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    first: dict[str, int] = {}
    for i, n in enumerate(needs):
        for h in n.records:
            if h in first:
                parent[find(i)] = find(first[h])
            else:
                first[h] = i
    groups: dict[int, list[Need]] = {}
    for i, n in enumerate(needs):
        groups.setdefault(find(i), []).append(n)
    out = []
    for members in groups.values():
        if len(members) == 1:
            out.append(members[0])
            continue
        members = order(members)
        lead = members[0]
        out.append(replace(
            lead,
            title=lead.title or next((m.title for m in members if m.title), ""),
            why=tuple(dict.fromkeys(w for m in members for w in m.why)),
            evidence=tuple(dict.fromkeys(e for m in members for e in m.evidence)),
            at=max((m.at for m in members), key=_instant),
            records=tuple(dict.fromkeys(h for m in members for h in m.records)),
            cited=tuple({str(c.get("handle")): c for m in members for c in m.cited}.values()),
            keys=tuple(dict.fromkeys(k for m in members for k in m.keys)),
            capability=lead.capability or next((m.capability for m in members
                                                if m.capability), ""),
            event_id=lead.event_id or next((m.event_id for m in members if m.event_id), ""),
            conversation=lead.conversation or next((m.conversation for m in members
                                                    if m.conversation), ""),
            activity=lead.activity or next((m.activity for m in members if m.activity), "")))
    return out


def _instant(text: str) -> float:
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")          # no time stated: after every dated item of its when
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.timestamp()


def order(needs: Iterable[Need]) -> list[Need]:
    """The model's ``when`` first (``WHEN`` order, unstated last), newest first within it."""
    return sorted(needs, key=lambda n: (_rank(n), -_instant(n.at), n.key))


@dataclass
class Split:
    current: list[Need] = field(default_factory=list)
    older: list[tuple[Need, str]] = field(default_factory=list)   # (need, why it is there)


def split(needs: Sequence[Need], *, set_aside: Mapping[str, str],
          answered: Optional[Mapping[str, str]] = None) -> Split:
    """The main list and the older group. ``set_aside``: source key -> the person's own
    choice (dismissed, or later until a time) still in force; ``answered``: source key ->
    what the data says happened since (they wrote in the conversation). Nothing is dropped:
    every item is in one of the two, in ``order``."""
    out = Split()
    answered = answered or {}
    for n in order(needs):
        said = next((set_aside[k] for k in n.keys if k in set_aside), "") or \
            next((answered[k] for k in n.keys if k in answered), "")
        if said:
            out.older.append((n, said))
        else:
            out.current.append(n)
    return out
