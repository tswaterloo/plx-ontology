"""Autopilot: every new message, task, approval, QC result, meeting and record change becomes
a typed event, and each event an autopilot declares prepares the work, ready for one click.

* **Event feed** (``discover``): after each row-delta cycle (``ontology.delta``) the records
  the newest delta layer owns that this feed has not taken in (``layer_ids``), or for a
  replay the store's event index over a time window (``window_ids``), are read and typed by
  the registry's ``sources`` (``operating/autopilot_registry.json``): an inbound mail or
  one-to-one Teams message (``message.received``, with its classified ``intents`` and the
  sender's ``side``), a task assigned to someone (``task.assigned``), an order, PO,
  receipt, shipment or invoice new or changed (``record.changed``), a QC result
  (``qc.result``), an approval request (``approval.requested``) and a meeting that ended
  (``meeting.ended``). An event's id is the digest of its type, record and version
  (a message: its internet message id and mailbox), so a record taken in twice is one
  event; each event is processed once (``Queue``: insert-or-ignore, ``processed`` mark).
* **Registry** (``load_registry``): an autopilot is ``on`` (event type) + ``when``
  (conditions on the event's general fields) -> ``handler`` (one of ``HANDLERS``: general
  preparation, never per record) -> ``owner`` (``OWNER_RULES``) -> ``due_minutes``. An
  unknown event type, handler, business rule or condition refuses the whole registry
  (``RegistryInvalid``): nothing runs on a registry this code does not understand.
* **Prepared work** (``Queue`` items): what happened, the prepared work (answer, drafted
  reply, dry-run write intent spec, impacted records, recommendation), the evidence (cited
  handles), the audiences of every record read and the markings. The queue is per person:
  ``visible`` shows an item only to its owner and to a manager the owner granted the
  owner's team (``inbox_triage.WorkloadGrants``), and only when that reader may read every
  audience, holds every marking and may open every cited handle (fail closed). ``settle``
  marks items done from evidence (the owner replied in the conversation, the approval was
  decided, the task closed, the lot released). ``digest`` gives a person's daily digest and
  nudges for items past due.
* **Approve** never sends or writes here: an item's draft is a card (``card_of``) that
  ``operator_api`` routes through ``card_actions.ActionDesk`` (preview, the owner's confirm,
  the people exclusion, the live-send gate); a write spec becomes a
  ``write_intents.WriteDesk`` intent prepared by the autopilot (dry run until the owner's
  flags and Vince's write scopes exist, and approved by a person who did not prepare it).

Safety: the people exclusion is read first and fails closed (unavailable: the cycle is
``blocked``; a mailbox, owner or participant it does not clear: no item; an MC approval
any person of its gate or task is not cleared for is never an event, by the fast feed's
rule: ``approvals_cleared``); mail work is
prepared only for the mailbox's owner (and To, not Cc) or a role owner; per-owner hourly
rate limit (``limits.per_owner_per_hour``: the rest wait for the next cycle); every handler
runs under a deadline (``limits.handler_seconds``, SQLite progress handler); kill switch
(``KILL_ENV`` or the ``KILL_FILE`` beside the queue): nothing is read or prepared, nothing is
approved. Reads only the store and delta layers; writes only its own queue file.

Run::

    python3 -m operating.autopilot follow --store STORE --queue QUEUE
    python3 -m operating.autopilot fast --state-dir STATE    # operating.autopilot_fast
    python3 -m operating.autopilot replay --store STORE --queue QUEUE --days 7 [--layer L]
"""

from __future__ import annotations

import argparse
import contextlib
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from .citation_schemes import HANDLE_PREFIX
from operating import declared_schema as _schemas
from operating.declared_schema import autopilot_queue as _AUTOPILOT_QUEUE

from .autopilot_records import (
    OWN_POSTS_DAYS, _digest, _instant, _iso, _linked, _read, _v)
from .autopilot_queue import (
    CONDITIONS, DONE_RULES, EVENT_TYPES, HANDLER_TRIES, OWNER_RULES, POOL_PREFIX, QUEUE_FILE,
    Queue, ROLE_OWNER, RegistryInvalid, SCHEMA, SUMMARY_CHARS, killed, pool_role)
from .autopilot_events import (
    FEED_CONSUMER, FOLLOW_HORIZON, HORIZON_EVENTS, _people_maps, _value_window, handle_person)
from .autopilot_handlers import (
    HANDLERS, _meeting_extra, _roles, deciders, mc_project)
from .autopilot_engine import (
    DRAFT_CONTEXT_SECONDS, OrderedFeed, _happened, _learned_call, _prepare, _recipient_lessons,
    _recipients, _stated_cc, _with_context, discover, draft_owners, event_queue_on, gate_from,
    item_roles, load_draft, pay_or_hr, settle, with_draft, SwitchGate)
from .autopilot_reading import (
    _plain, _store, digest)
from . import (autopilot_agent_io, autopilot_decide, autopilot_engine, autopilot_handlers,
               autopilot_offer, autopilot_propose, needs_judgement, prepare_when)
from .autopilot_waits import cycle as _waits
from .autopilot_teams_names import (  # noqa: F401  (re-exported)
    OLD_LABELS, RETITLE_BATCH, TEAMS_NAME_BATCH, name_teams_items, retitle_old_labels)
from .autopilot_memory import (  # noqa: F401  (re-exported)
    AGENT_ENV, AGENT_EVENTS, AGENT_PEOPLE_ENV, CARD_EVENT, LEARNED_AT, MEMORY_LINES,
    _LiveQueue, _model_agent, _writing_style, agent_for, agent_mode, agent_people,
    aj_described, learned_style, ours_only, person_memory, prime_memory)

REGISTRY_FILE = Path(__file__).with_name("autopilot_registry.json")
REPLAY_CONFIG_FILE = Path(__file__).with_name("autopilot_replay.json")


# ----------------------------------------------------------------------------- registry

def load_registry(path: Path | str | None = None) -> dict[str, Any]:
    """The registry, validated whole (module doc); anything unknown refuses it."""
    raw = json.loads(Path(path or REGISTRY_FILE).read_text(encoding="utf-8"))
    return validate_registry(raw)


def _check_when(when: Any, name: str) -> None:
    """An autopilot's ``when``: plumbing only (``CONDITIONS``: the record types its handler
    reads, a due source's tag or a record's state), each a list of names; anything else is
    ``RegistryInvalid`` (fail closed): no condition decides what deserves work."""
    if not isinstance(when, Mapping) or set(when) - set(CONDITIONS) or not all(
            isinstance(v, list) and v and all(isinstance(x, str) for x in v)
            for v in when.values()):
        raise RegistryInvalid(f"registry_condition:{name}")


def validate_registry(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping) or raw.get("schema") != "plx-autopilot-registry/v1":
        raise RegistryInvalid("registry_schema")
    sources = raw.get("sources")
    if not isinstance(sources, Mapping) or not sources:
        raise RegistryInvalid("registry_sources")
    for otype, spec in sources.items():
        if not isinstance(spec, Mapping) or spec.get("event") not in EVENT_TYPES:
            raise RegistryInvalid(f"registry_source_event:{otype}")
    seen: set[str] = set()
    for ap in raw.get("autopilots") or ():
        if not isinstance(ap, Mapping) or not re.fullmatch(r"[a-z_]{2,40}", str(ap.get("id"))):
            raise RegistryInvalid("registry_autopilot_id")
        if ap["id"] in seen:
            raise RegistryInvalid(f"registry_autopilot_duplicate:{ap['id']}")
        seen.add(ap["id"])
        if ap.get("on") not in EVENT_TYPES:
            raise RegistryInvalid(f"registry_event:{ap['id']}")
        if ap.get("handler") not in HANDLERS:
            raise RegistryInvalid(f"registry_handler:{ap['id']}")
        owner = ap.get("owner")
        if owner not in OWNER_RULES and not ROLE_OWNER.match(str(owner)):
            raise RegistryInvalid(f"registry_owner:{ap['id']}")
        _check_when(ap.get("when") or {}, ap["id"])
        role = ap.get("offered_to_role")
        if role is not None and not (isinstance(role, str) and re.fullmatch(r"[a-z_]{2,40}", role)):
            raise RegistryInvalid(f"registry_offered_to_role:{ap['id']}")
        if ap.get("done_when") not in DONE_RULES:
            raise RegistryInvalid(f"registry_done:{ap['id']}")
        if not isinstance(ap.get("due_minutes"), int) or ap["due_minutes"] <= 0:
            raise RegistryInvalid(f"registry_due:{ap['id']}")
        for flag in ("enabled", "fallback"):
            if flag in ap and not isinstance(ap[flag], bool):
                raise RegistryInvalid(f"registry_{flag}:{ap['id']}")
        if "draft" in ap and not (
                (ap["draft"] == "model" and ap["on"] == "message.received")
                or (ap["draft"] in ("job", "agent") and ap["handler"] == "job")):
            raise RegistryInvalid(f"registry_draft:{ap['id']}")
        if ap["handler"] == "job" and ap.get("draft") not in ("job", "agent"):
            raise RegistryInvalid(f"registry_draft:{ap['id']}")
        if "standing" in ap and (ap.get("draft") != "job" or ap["standing"] == "job"
                                 or ap["standing"] not in HANDLERS):
            # a job's standing work: the rule-based handler whose work the item keeps when
            # the model proposes no change (``_prepare``, ``run_cycle``)
            raise RegistryInvalid(f"registry_standing:{ap['id']}")
        if ap["on"] == "record.due" and not isinstance(ap.get("params") or {}, Mapping):
            raise RegistryInvalid(f"registry_params:{ap['id']}")
        marks = ap.get("markings") or []
        if not isinstance(marks, list) or not all(isinstance(m, str) for m in marks):
            raise RegistryInvalid(f"registry_markings:{ap['id']}")
    limits = raw.get("limits") or {}
    for key in ("per_owner_per_hour", "handler_seconds", "cycle_seconds",
                "max_events_per_cycle"):
        if not isinstance(limits.get(key), (int, float)) or limits[key] <= 0:
            raise RegistryInvalid(f"registry_limit:{key}")
    return dict(raw)


def answer_window_hours() -> int | None:
    """The answer window the replay judges an item in (``autopilot_replay.json``
    ``horizon_hours``, working hours): the window ``answers_sender`` counts a person's
    past answers in, so a rule asks of the past what the gate asks of the item. Unreadable
    or out of range: None (``answers_sender`` then never passes: fail closed)."""
    try:
        raw = json.loads(REPLAY_CONFIG_FILE.read_text(encoding="utf-8"))
        hours = raw.get("horizon_hours")
    except (OSError, ValueError, AttributeError):
        return None
    if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 24 * 14:
        return None
    return hours


def window_ids(st: Any, registry: Mapping[str, Any], since: str, until: str) -> list[str]:
    """The records the store's event index names in [since, until) (a replay's feed)."""
    kinds = list(registry.get("store_events") or ())
    # the events first (CROSS JOIN keeps that order): the store has no time index, and the
    # planner's choice, every event-object pair by object, read about 7 times as much
    # (measured on the 2026-11 store: 165 s against 24 s for one day, the same records)
    rows = st.conn.execute(
        "SELECT DISTINCT eo.object_id FROM events e CROSS JOIN event_objects eo ON "
        "eo.event_id = e.event_id WHERE e.event_type IN (SELECT value FROM json_each(?)) AND "
        "e.time >= ? AND e.time < ?", (json.dumps(kinds), since, until)).fetchall()
    ids = {r[0] for r in rows}
    # a task event names its task: the task is the record the feed types
    tasks = [o for o in ids if o.startswith("MCTaskEvent:")]
    if tasks:
        for oid in tasks:
            ids.update(other for _t, other in _linked(st, oid) if other.startswith("MCTask:"))
    ids.update(_value_window(st, registry, since, until))
    return sorted(ids)


def layer_ids(store: Path, queue: Queue, stamp: str | None,
              cap: int | None = None) -> tuple[set[str], list[str], int]:
    """(the records the served delta layers own that this feed has not taken in yet, those
    layers, how many records of them were taken in unread). Only from a store that holds
    them: Postgres (``stamp`` its ``<digest>@<data version>``, the generation is the part
    before the ``@``), and there only the layers it has applied (a layer it has not is
    taken in by a later cycle). The SQLite generation file alone holds none of the layers'
    records: no layer is taken in, since one taken in unread would lose its events. A layer
    that would bring the records read past ``cap`` (by the size the pointer states) is
    taken in without being opened (the window feed covers it, ``follow_ids``); one whose
    size it does not state is read only as the cycle's first layer."""
    from . import delta_overlay
    from .proactive_incremental import _applied, generation_digest
    applied = _applied(store)
    if applied is None:
        return set(), [], 0
    digest = generation_digest(stamp)
    try:
        raw = json.loads(delta_overlay.pointer_path(store).read_text())
    except (OSError, ValueError):
        return set(), [], 0
    if not isinstance(raw, dict) or not digest or raw.get("base_digest") != digest:
        return set(), [], 0
    layers = [(str(x["store"]), x.get("owned")) for x in raw.get("layers") or ()
              if isinstance(x, dict) and x.get("store")]
    if not layers and raw.get("store"):
        layers = [(str(raw["store"]), None)]
    seen = {row[0] for row in queue.conn.execute(
        "SELECT layer FROM layers WHERE base_digest = ?", (digest,))}
    owned: set[str] = set()
    taken: list[str] = []
    unread = read = 0
    for layer, size in layers:
        if layer in seen or Path(layer).name not in applied:
            continue
        known = isinstance(size, int)
        if cap is not None and (read + size > cap if known else bool(taken)):
            taken.append(layer)
            unread += size if known else 0
            continue
        try:
            with contextlib.closing(sqlite3.connect(f"file:{layer}?mode=ro", uri=True)) as c:
                owned.update(r[0] for r in c.execute("SELECT object_id FROM delta_owned"))
        except sqlite3.Error:
            continue     # pruned or unreadable now: a later layer holds its records
        taken.append(layer)
        read += size if known else len(owned)
    return owned, taken, unread


# Live follow's feed (``follow_ids``). The served delta layers each own every record changed
# since the generation (2026-11-13: 0.66-0.8 M records a layer), so typing a layer's records
# every cycle is not a feed: above ``FOLLOW_LAYER_CAP`` a layer is taken in unopened and the
# feed is the store's event index over the last ``FOLLOW_HORIZON``, the very feed the replay
# gate scores (``window_ids``). A cycle reads the whole horizon whenever the store changed
# since the last one (its content stamp: Postgres's moves with every applied layer), so a
# record that lands up to the horizon after its own time is still seen (an event read twice
# is one event); a store unchanged holds nothing new and is not read again (a re-read of the
# horizon took 141 s of the cycle's 240 s handling budget on 2026-11-13, every 5 minutes).
# A message or meeting older than the horizon is not prepared (``run_cycle``
# ``horizon``): the replay judges an answer within ``REPLY_HOURS``, and a first cycle would
# otherwise prepare a week of answered mail.
FOLLOW_LAYER_CAP = 50_000


def feed_ids(store: Path, queue: Queue, stamp: str | None) -> tuple[Any, set[str],
                                                                    list[str], int] | None:
    """(the feed batch, its records, the applied layers it covers, how many records were
    left to the window) when the store read is Postgres and the feed reads ``ok``; None:
    the layers are read (``layer_ids``)."""
    from . import delta_overlay
    from .proactive_incremental import _applied, generation_digest
    from operating.pg import change_feed, ontology_reader
    applied = _applied(store)
    digest = generation_digest(stamp)
    if applied is None or not digest:
        return None
    batch = change_feed.read(ontology_reader.dsn(), FEED_CONSUMER, generation=digest,
                             limit=FOLLOW_LAYER_CAP)
    if batch is None:
        return None
    if not batch.ready:
        return batch, set(), [], 0
    try:
        raw = json.loads(delta_overlay.pointer_path(store).read_text())
    except (OSError, ValueError):
        raw = {}
    layers = [str(x["store"]) for x in (raw.get("layers") or ()) if isinstance(x, dict)
              and x.get("store")] if isinstance(raw, dict) \
        and raw.get("base_digest") == digest else []
    seen = {row[0] for row in queue.conn.execute(
        "SELECT layer FROM layers WHERE base_digest = ?", (digest,))}
    taken = [x for x in layers if x not in seen and Path(x).name in applied]
    if batch.overflow or batch.migrated:
        skipped = batch.skipped()
        return skipped, set(), taken, len(batch.changes)
    return batch, batch.ids(), taken, 0


def follow_ids(st: Any, store: Path, queue: Queue, registry: Mapping[str, Any],
               now: datetime) -> tuple[set[str], list[str], dict[str, Any], Any]:
    """(the records one live cycle types, the layers it takes in, what it read, the
    change feed batch to commit once they are taken in, or None)."""
    found = feed_ids(store, queue, st.digest)
    batch = found[0] if found is not None else None
    if batch is not None and batch.ready:
        _batch, ids, taken, unread = found
    else:
        ids, taken, unread = layer_ids(store, queue, st.digest, FOLLOW_LAYER_CAP)
    read: dict[str, Any] = {"layers": len(taken), "layer_records": len(ids),
                            "layer_records_unread": unread}
    if batch is not None:
        read["feed"] = batch.summary()
    if st.digest and queue.meta("follow_stamp") == st.digest:
        read["window"], read["window_records"] = None, 0     # the store is unchanged
        return set(ids), taken, read, batch
    since = now - FOLLOW_HORIZON
    window = window_ids(st, registry, _iso(since), _iso(now))
    read["window"], read["window_records"] = [_iso(since), _iso(now)], len(window)
    return set(ids) | set(window), taken, read, batch


def _role_members(role: str, roles: Mapping[str, list[str]],
                  directory: Mapping[str, str]) -> set[str]:
    """A role's people (the roles file); the owner role falls back to the approver roster."""
    return set(roles.get(role) or (_approvers(directory) if role == "owner" else ()))


def _approvers(directory: Mapping[str, str]) -> list[str]:
    path = Path(__file__).with_name("approver_roster.json")
    try:
        roster = json.loads(path.read_text(encoding="utf-8")).get("approvers") or {}
    except (OSError, ValueError):
        return []
    out = []
    for address, who in roster.items():
        oid = (who or {}).get("oid") or directory.get(str(address).lower())
        if oid:
            out.append(str(oid).lower())
    return sorted(set(out))


def owners_of(rule: str, event: Mapping[str, Any], *, directory: Mapping[str, str],
              addresses_of: Mapping[str, set[str]], roles: Mapping[str, list[str]],
              decided: set[str] | None = None) -> tuple[list[str], str | None]:
    """(owner oids, None) or ([], the reason no owner is known: no item). ``decided``: who
    decided approvals in the event's MC project in the 30 days before it (``deciders``):
    they get an approval; none: every approver."""
    if rule == "recipient":
        if event.get("event_type") not in ("message.received", "message.waiting"):
            return [], "owner_rule_mismatch"
        owner = str(event.get("mailbox") or "")
        if not owner or not (addresses_of.get(owner) or event.get("channel") == "teams"):
            return [], "owner_unknown"
        # copied (Cc/Bcc) or not addressed at all: offered too; whether it needs this
        # person is the model's to read (owner 12-09)
        return [owner], None
    if rule == "assignee":
        found = []
        for a in event.get("assignees") or ():
            oid = a if re.fullmatch(r"[0-9a-f-]{36}", a) else directory.get(a)
            if oid:
                found.append(oid)
        return (sorted(set(found)), None) if found else ([], "assignee_unknown")
    if rule == "approvers":
        found = sorted(decided) if decided else _approvers(directory)
        # a request goes to someone other than the person who asked for it whenever anyone
        # else can decide: the project's other recent deciders, else the other approvers
        # (3 of them in projects only he had decided in); the asker keeps it only
        # when no one else can decide. An asker the directory does not know changes nothing.
        asker = str(directory.get(str((event.get("fields") or {}).get("requested_by") or "")
                                  .strip().lower()) or "").lower()
        if asker and asker in {o.lower() for o in found}:
            others = [o for o in found if o.lower() != asker] or [
                o for o in _approvers(directory) if o.lower() != asker]
            found = others or found
        return (found, None) if found else ([], "approvers_unknown")
    if rule == "addressee":
        if event.get("event_type") != "question.asked":
            return [], "owner_rule_mismatch"
        owner = handle_person(str(event.get("addressee") or ""), directory,
                              event.get("addressee_domains") or ())
        if not owner:
            return [], "addressee_unknown"
        # and whoever usually answers the addressee's questions (``MCQuestions.answerers``),
        # each resolved the same way; one not resolved is left out, never guessed
        more = [handle_person(str(a), directory, event.get("addressee_domains") or ())
                for a in event.get("answerers") or ()]
        return list(dict.fromkeys([owner, *(m for m in more if m)])), None
    if rule == "organizer":
        # the organizer's own copy; a meeting someone outside the company organized is
        # followed up by the person whose calendar holds it (measured 11-06..21 on the
        # captured calendars: 19 of 20 meetings with an outside attendee were organized
        # outside; the calendar's person mailed attendees within 48 h after 14 of them)
        owner = str(event.get("mailbox") or "")
        organizer = str(event.get("organizer") or "").lower()
        if not owner or owner not in addresses_of:
            return [], "not_organizer_copy"
        ours = {str(a).rsplit("@", 1)[1].lower() for a in directory if "@" in str(a)}
        if directory.get(organizer) == owner or ours and "@" in organizer and \
                organizer.rsplit("@", 1)[1] not in ours:
            return [owner], None
        return [], "not_organizer_copy"
    if rule == "buyer":
        hint = str(event.get("owner_hint") or "")
        if hint and hint in addresses_of:
            return [hint], None                   # who sent the PO to the supplier
        # else one item the purchasing role holds, never a copy per person: on 11-06..11-21
        # the role's 9 people got 254 follow-ups for 28 POs and acted on 1
        found = roles.get("purchasing") or []
        return ([POOL_PREFIX + "purchasing"], None) if found else ([], "buyer_unknown")
    if rule == "hinted":
        # the person the records show doing this work for this party (``owner_hint``),
        # else nobody: never a whole role for one record
        hint = str(event.get("owner_hint") or "")
        return ([hint], None) if hint and hint in addresses_of else ([], "owner_unknown")
    if rule.startswith("role:"):
        name = rule[len("role:"):]
        if roles.get(name):
            # one item the role holds, never a copy per member (11-23 audit: each QC-hold
            # item existed twice, one per quality member)
            return [POOL_PREFIX + name], None
        if name == "owner":
            found = _approvers(directory)
            return (found, None) if found else ([], "role_unassigned")
        return [], "role_unassigned"
    return [], "owner_rule_unknown"


LOOK_HABITS = "look_habits"     # the queue's meta: whose step each stage is, kept for a day


def _looks(lookers: Sequence[str], now: datetime, people: Any, skipped: Any,
           queue: Optional[Queue] = None) -> list:
    """The assistant's looks due now (``autopilot_agent_io.look_events``), each carrying its
    computed change list (``autopilot_changes``) read on a Postgres connection of its own,
    closed before returning. A look the queue already holds is not computed again; whose
    step each stage is is read once a day and kept in the queue (``LOOK_HABITS``), so a
    cycle reads only the window's records. Postgres not reachable: the looks carry no list,
    so none runs a session (``look_changes_unreadable``); a stage that fails lists nothing."""
    from . import autopilot_agent_io as _io
    due = _io.look_events(lookers, now)
    if queue is not None:
        held = {r[0] for r in queue.conn.execute(
            "SELECT event_id FROM events WHERE event_type = ? AND at = ?",
            (_io.LOOK_EVENT, due[0]["at"]))} if due else set()
        due = [e for e in due if e["event_id"] not in held]
    if not due:
        return []
    lookers = [e["owner_hint"] for e in due]
    try:
        import psycopg
        from operating.pg import config as pg_config
        pg = psycopg.connect(pg_config.dsn(), autocommit=True)
    except Exception:  # noqa: BLE001 - no list: the looks run no session
        skipped["look_changes_unreadable"] += 1
        return due
    try:
        from . import autopilot_changes as _ch
        directory, _addresses, domains = _people_maps(people)
        kept = queue.meta(LOOK_HABITS) if queue is not None else None
        made = _ch.Changes(pg, directory, domains, _io.previous_look,
                           first_hour=_io.LOOK_HOURS[0], habits=kept)
        got = _io.look_events(lookers, now, changes=made)
        for stage, n in made.failed.items():
            skipped[f"look_changes_failed_{stage}"] += n
        fresh = made.habits_made()
        if queue is not None and fresh is not None:
            with queue.conn:
                queue.set_meta(LOOK_HABITS, fresh)
        return got
    finally:
        pg.close()


def backfill_needs(st: Any, queue: Queue, *, people: Any, registry: Mapping[str, Any],
                   gate: Callable[..., bool] | None, now: datetime,
                   environ: Mapping[str, str], proposer: Any) -> dict[str, Any]:
    """The model's judgement over the work items already open (owner 12-09: Home's list is
    the model's words and order, never leftovers of the rules before it). Every open item's
    event is put to the per-person pass for the item's owner, exactly as a new event is
    (``autopilot_offer.candidates``: the screens, routing, business rules and opt-in; the
    context read beside a message; the ceilings): what it chooses work for becomes one of
    their needs (``needs_judgement.keep``), what it says needs nothing does not. An event
    decided before is never asked again ($0), so a second run asks nothing. An open item
    whose event is gone from the queue, or is no longer offered to its owner, is counted and
    said (never judged by a guess)."""
    summary: dict[str, Any] = {"schema": SCHEMA, "feed": "needs-backfill", "status": "complete"}
    if proposer is None:
        return {**summary, "status": "blocked",
                "reason": f"the model pass is off ({autopilot_propose.MODEL_ENV} unset)"}
    if people is None or getattr(people, "unavailable", None):
        return {**summary, "status": "blocked", "reason": "people_exclusion_unavailable"}
    rows = queue.conn.execute(
        "SELECT i.event_id, i.owner, e.body FROM items i LEFT JOIN events e "
        "ON e.event_id = i.event_id WHERE i.state = 'open' ORDER BY i.created_at").fetchall()
    said: Counter = Counter()
    wanted: dict[str, set[str]] = defaultdict(set)
    events: dict[str, dict[str, Any]] = {}
    for event_id, owner, body in rows:
        if body is None:
            said["event_gone"] += 1
            continue
        try:
            event = json.loads(body)
        except ValueError:
            said["event_unreadable"] += 1
            continue
        event.setdefault("event_id", event_id)
        events[event_id] = event
        wanted[event_id].add(str(owner))
    directory, addresses_of, domains = _people_maps(people)
    roles = _roles(environ, queue.path.parent)
    owners = {o for v in wanted.values() for o in v}
    cands = [c for c in autopilot_offer.candidates(
        st, queue, list(events.values()), registry, people=people, directory=directory,
        addresses_of=addresses_of, roles=roles, now=now, only_owners=owners, gate=gate)
        if c.owner in wanted.get(str(c.event.get("event_id")), ())]
    offered = {(str(c.event.get("event_id")), c.owner) for c in cands}
    said["not_offered_now"] += sum(1 for e, os_ in wanted.items() for o in os_
                                   if (e, o) not in offered)
    persons = autopilot_offer.persons((c.owner for c in cands), addresses_of, roles, directory)
    proposer.context = proposer.context or autopilot_offer.context_reader(
        st, queue, people, addresses_of, now.date(), domains)
    summary.update({"open_items": len(rows), "candidates": len(cands),
                    "said": {k: v for k, v in said.items() if v}})
    summary["proposals"] = proposer.decide(queue, cands, registry, persons, now).as_json(
        _iso(now))
    if summary["proposals"].get("failed") or summary["proposals"].get("ceiling"):
        summary["status"] = "partial"
    return summary


BACKFILL_DONE = "needs_backfill_done"


def backfill_once(st: Any, queue: Queue, *, people: Any, registry: Mapping[str, Any],
                  gate: Callable[..., bool] | None, now: datetime,
                  environ: Mapping[str, str], proposer_of: Callable[[], Any]
                  ) -> dict[str, Any]:
    """``backfill_needs`` run by the follow cycle until one run judged every open item
    (``complete``: nothing failed, no ceiling reached); then remembered on the queue
    (``BACKFILL_DONE``) and never run again: new items are judged as they arrive. A
    blocked, partial or failed run is said in the cycle's summary and tried next cycle
    (an event already decided is never asked again, so a retry costs only the rest)."""
    done = queue.meta(BACKFILL_DONE)
    if done:
        return {"status": "done", "at": done.get("at") if isinstance(done, Mapping) else done}
    try:
        got = backfill_needs(st, queue, people=people, registry=registry, gate=gate, now=now,
                             environ=environ, proposer=proposer_of())
    except Exception as exc:  # noqa: BLE001 - said in the summary; the follow cycle stands
        print(f"autopilot: needs backfill failed: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}
    if got.get("status") == "complete":
        with queue.conn:
            queue.set_meta(BACKFILL_DONE, {"at": _iso(now),
                                           "open_items": got.get("open_items")})
    return got


REJUDGE_REQUEST = "needs_rejudge_request"
REJUDGE_DONE = "needs_rejudge_done"


def rejudge_pairs(queue: Queue) -> dict[str, list[str]]:
    """``{event id: [owner, ...]}``: the needs whose kept quotes the model took from the JSON
    form of the event's facts (``autopilot_propose.quoted_from_json``), every one."""
    out: dict[str, list[str]] = defaultdict(list)
    for owner, event_id, body, event_body in queue.conn.execute(
            "SELECT n.owner, n.event_id, n.body, e.body FROM needs n LEFT JOIN events e "
            "ON e.event_id = n.event_id ORDER BY n.event_id, n.owner").fetchall():
        try:
            evidence = (json.loads(body).get("decision") or {}).get("evidence") or ()
            event = json.loads(event_body) if event_body else None
        except (ValueError, AttributeError):
            print(f"autopilot: a need for {event_id} could not be read; not asked again",
                  file=sys.stderr)
            continue
        if event is not None and autopilot_propose.quoted_from_json(event, evidence):
            out[str(event_id)].append(str(owner))
    return dict(out)


REJUDGE_ASKED = "needs_rejudge_asked"     # {"<event id>|<owner>": when last asked again}
SINCE_KEY = "what came after it"


def _related_after(queue: Queue, events: Mapping[str, Mapping[str, Any]], since: str
                   ) -> dict[str, list[Mapping[str, Any]]]:
    """``{event id: [later event body, ...]}`` for each of ``events``: every event the queue
    holds that happened after it and is about the same thing as the person sees it: the same
    record (``object_id``), or, in the same mailbox or chat (``audience``), the same
    conversation or the same sender. One read of the events seen since ``since``."""
    out: dict[str, list[Mapping[str, Any]]] = {e: [] for e in events}
    if not events:
        return out
    by_obj: dict[str, list[str]] = defaultdict(list)
    by_conv: dict[tuple[str, str], list[str]] = defaultdict(list)
    by_sender: dict[tuple[str, str], list[str]] = defaultdict(list)
    for eid, e in events.items():
        if e.get("object_id") and e.get("event_type") != "message.received":
            by_obj[str(e["object_id"])].append(eid)
        aud = str(e.get("audience") or "")
        if aud and e.get("conversation_id"):
            by_conv[(aud, str(e["conversation_id"]))].append(eid)
        if aud and e.get("sender"):
            by_sender[(aud, str(e["sender"]).lower())].append(eid)
    for later_id, raw in queue.conn.execute(
            "SELECT event_id, body FROM events WHERE seen_at > ? OR at > ?", (since, since)):
        try:
            later = json.loads(raw)
        except ValueError:
            print(f"autopilot: event {later_id} unreadable; not read as what came after",
                  file=sys.stderr)
            continue
        if not isinstance(later, Mapping):
            continue
        aud = str(later.get("audience") or "")
        hits = set(by_obj.get(str(later.get("object_id") or ""), ()))
        hits.update(by_conv.get((aud, str(later.get("conversation_id") or "")), ()))
        hits.update(by_sender.get((aud, str(later.get("sender") or "").lower()), ()))
        for eid in hits:
            first = _instant(events[eid].get("at"))
            when = _instant(later.get("at"))
            if str(later_id) != eid and first is not None and when is not None and when > first:
                out[eid].append({**later, "event_id": str(later_id)})
    return out


def moved_pairs(queue: Queue, now: datetime) -> dict[str, list[str]]:
    """``{event id: [owner, ...]}``: the kept needs to put to the model again because their
    source moved since it last judged them (a later event on the same record, conversation
    or sender, seen after the judgement) or its own ``when`` has passed
    (``needs_judgement.ASK_AGAIN_AFTER_HOURS``). Needs whose prepared work is already closed
    (``Queue.work_closed``) are left out: Home says why they are done. Each pair is asked
    again at most once per move (``REJUDGE_ASKED``). Read only."""
    rows = queue.conn.execute(
        "SELECT n.owner, n.event_id, n.decided_at, n.body, e.body FROM needs n "
        "LEFT JOIN events e ON e.event_id = n.event_id").fetchall()
    if not rows:
        return {}
    closed = queue.work_closed({str(r[0]) for r in rows})
    asked = queue.meta(REJUDGE_ASKED) or {}
    basis: dict[tuple[str, str], datetime] = {}
    events: dict[str, Mapping[str, Any]] = {}
    when: dict[tuple[str, str], str] = {}
    for owner, eid, decided_at, body, event_body in rows:
        pair = (str(eid), str(owner))
        if pair in closed or not event_body:
            continue
        try:
            d = (json.loads(body).get("decision") or {})
            events[pair[0]] = json.loads(event_body)
        except (ValueError, AttributeError):
            print(f"autopilot: a need for {eid} could not be read; not asked again",
                  file=sys.stderr)
            continue
        stamps = [t for t in (_instant(decided_at), _instant(asked.get(f"{eid}|{owner}")))
                  if t is not None]
        if not stamps:
            continue
        basis[pair] = max(stamps)
        when[pair] = needs_judgement.when_of(d.get("when"))
    if not basis:
        return {}
    later = _related_after(queue, events, _iso(min(basis.values())))
    out: dict[str, list[str]] = defaultdict(list)
    for (eid, owner), at in sorted(basis.items()):
        hours = needs_judgement.ASK_AGAIN_AFTER_HOURS[when[(eid, owner)]]
        moved = any((_instant(x.get("seen_at")) or _instant(x.get("at")) or at) > at
                    for x in later.get(eid, ()))
        if moved or now - at >= timedelta(hours=hours):
            out[eid].append(owner)
    return dict(out)


def request_moved(queue: Queue, now: datetime) -> dict[str, Any]:
    """Ask the model again about every need whose source moved (``moved_pairs``), through the
    one re-judge path (``rejudge_requested``, next in the cycle). Nothing is asked while an
    earlier request is still open; each pair asked is stamped so a move is asked once."""
    if queue.meta(REJUDGE_REQUEST):
        return {"status": "pending"}
    pairs = moved_pairs(queue, now)
    if not pairs:
        return {"status": "none"}
    stamp = _iso(now)
    with queue.conn:
        asked = dict(queue.meta(REJUDGE_ASKED) or {})
        asked.update({f"{e}|{o}": stamp for e, os_ in pairs.items() for o in os_})
        queue.set_meta(REJUDGE_ASKED, asked)
        queue.set_meta(REJUDGE_REQUEST, {"requested_at": stamp, "pairs": pairs,
                                         "reason": "the source moved or its when passed"})
    return {"status": "requested", "needs": sum(len(v) for v in pairs.values()),
            "events": len(pairs)}


def since_context(queue: Queue, people: Any,
                  base: Callable[[Mapping[str, Any], str], Mapping[str, Any]]
                  ) -> Callable[[Mapping[str, Any], str], dict[str, Any]]:
    """``base`` plus, under ``SINCE_KEY``, every later event about the same thing the person
    may see (``_related_after``; the people exclusion's screen first: an event it stops is
    never read by a model) and how often the person wrote to the sender since (the queue's
    ``sent`` digests): what a person re-reading the item would know now."""
    def context(event: Mapping[str, Any], owner: str) -> dict[str, Any]:
        got = dict(base(event, owner) or {})
        eid = str(event.get("event_id") or "")
        first = str(event.get("at") or "")
        if not eid or not first:
            return got
        lines = []
        for x in sorted(_related_after(queue, {eid: event}, first).get(eid, ()),
                        key=lambda x: str(x.get("at") or "")):
            if autopilot_offer.screen(x, people):
                continue
            said = [str(x.get("at") or ""), str(x.get("event_type") or "")]
            if x.get("sender"):
                said.append(f"from {x['sender']}")
            if x.get("status"):
                said.append(f"status {x['status']}")
            if x.get("subject"):
                said.append(f"subject: {x['subject']}")
            lines.append(" ".join(s for s in said if s))
        sender = str(event.get("sender") or "").lower()
        if sender:
            n, last = queue.conn.execute(
                "SELECT count(*), max(at) FROM sent WHERE owner = ? AND counterpart = ? "
                "AND at > ?", (owner, _digest("party", sender), first)).fetchone()
            if n:
                lines.append(f"the person wrote to {sender} {n} time(s) since, last at {last}")
        got[SINCE_KEY] = lines or ["nothing has come since"]
        return got
    return context


def rejudge_requested(st: Any, queue: Queue, *, people: Any, registry: Mapping[str, Any],
                      gate: Callable[..., bool] | None, now: datetime,
                      environ: Mapping[str, str], proposer_of: Callable[[], Any]
                      ) -> dict[str, Any]:
    """A one-time judgement again, asked for by ``tools/needs_rejudge.py --apply``
    (``REJUDGE_REQUEST``: the event and owner pairs): each pair's kept decision is forgotten
    and its event put to the per-person pass exactly as a new event is (``backfill_needs``:
    the screens, routing, opt-in and context); the model's new decision replaces the kept one
    (``needs_judgement.keep``), and a need it now says needs nothing is dropped
    (``needs_judgement.forget``). Nothing stored is rewritten by a rule. A pair not offered to
    its owner now is said and left as it is. Done once: the request is cleared when every pair
    was decided; a partial run keeps it for the next cycle (pairs decided are not asked again)."""
    request = queue.meta(REJUDGE_REQUEST)
    if not isinstance(request, Mapping) or not request.get("pairs"):
        return {"status": "none"}
    proposer = proposer_of()
    if proposer is None:
        return {"status": "blocked",
                "reason": f"the model pass is off ({autopilot_propose.MODEL_ENV} unset)"}
    pairs = {str(e): {str(o) for o in os_} for e, os_ in request["pairs"].items()}
    stamp = request.get("requested_at")
    with queue.conn:   # forget each kept decision this request has not had asked again yet
        for eid, owners in pairs.items():
            have = autopilot_propose.decided_raw(queue, eid)
            for o in owners:
                if not (isinstance(have.get(o), Mapping) and have[o].get("rejudged") == stamp):
                    have.pop(o, None)
            queue.set_meta(autopilot_propose.DECIDED_PREFIX + eid, have)
    said: Counter = Counter()
    events: dict[str, dict[str, Any]] = {}
    for eid in pairs:
        row = queue.conn.execute("SELECT body FROM events WHERE event_id = ?", (eid,)).fetchone()
        if row is None:
            said["event_gone"] += 1
            continue
        events[eid] = {**json.loads(row[0]), "event_id": eid}
    directory, addresses_of, domains = _people_maps(people)
    roles = _roles(environ, queue.path.parent)
    owners = {o for v in pairs.values() for o in v}
    cands = [c for c in autopilot_offer.candidates(
        st, queue, list(events.values()), registry, people=people, directory=directory,
        addresses_of=addresses_of, roles=roles, now=now, only_owners=owners, gate=gate)
        if c.owner in pairs.get(str(c.event.get("event_id")), ())]
    offered = {(str(c.event.get("event_id")), c.owner) for c in cands}
    said["not_offered_now"] += sum(1 for e, os_ in pairs.items() for o in os_
                                   if (e, o) not in offered)
    persons = autopilot_offer.persons((c.owner for c in cands), addresses_of, roles, directory)
    # asked again, the model reads what came after the event too (``since_context``: a
    # recovery notice, the decision, the person's own replies), never only what came before
    proposer.context = since_context(queue, people, proposer.context or
                                     autopilot_offer.context_reader(
                                         st, queue, people, addresses_of, now.date(), domains))
    got = proposer.decide(queue, cands, registry, persons, now).as_json(_iso(now))
    dropped = 0
    left = 0
    with queue.conn:
        for eid, owner in sorted(offered):
            have = autopilot_propose.decided_raw(queue, eid)
            d = have.get(owner)
            if not isinstance(d, Mapping):
                left += 1                         # not decided this run: asked next cycle
                continue
            if d.get("rejudged") == stamp:
                continue                          # asked again by an earlier run
            have[owner] = {**d, "rejudged": stamp}
            queue.set_meta(autopilot_propose.DECIDED_PREFIX + eid, have)
            decision = autopilot_propose.Decision.of(d)
            if decision is not None and decision.capability == autopilot_propose.NONE:
                dropped += needs_judgement.forget(queue.conn, owner, eid)
    summary = {"status": "complete" if not left else "partial", "pairs": sum(
        len(v) for v in pairs.values()), "candidates": len(cands), "dropped": dropped,
        "undecided": left, "said": {k: v for k, v in said.items() if v}, "proposals": got}
    if not left:
        with queue.conn:
            queue.set_meta(REJUDGE_DONE, {**summary, "at": _iso(now),
                                          "requested_at": request.get("requested_at")})
            queue.conn.execute("DELETE FROM meta WHERE key = ?", (REJUDGE_REQUEST,))
    return summary


def run_cycle(st: Any, queue: Queue, ids: Iterable[str], *, people: Any,
              registry: Mapping[str, Any] | None = None, as_of: date | None = None,
              environ: Mapping[str, str] | None = None, now: datetime | None = None,
              landed_at: str | None = None, settle_items: bool = True,
              only_owners: Iterable[str] | None = None,
              gate: Callable[..., bool] | None = None,
              rate_by_event_hour: bool = False,
              feed_lag: Mapping[str, timedelta] | None = None,
              read_work_log: bool = False, event_queue: bool = False,
              horizon: datetime | None = None, discover_store: Any = None,
              due: bool = True,
              decided: Mapping[str, Mapping[str, Any]] | None = None,
              proposer: Any = None, decider: Any = None) -> dict[str, Any]:
    """One cycle: type the changed records, store each event once, prepare the work of each
    new event every matching autopilot declares, settle items their evidence closed.
    ``only_owners``: prepare only for these people (a replay of one role); ``gate(owner,
    workflow, roles)``: prepare only what passes it (the live cycle and a replay into a
    queue: the workflows a role's replay passed, in that role, ``gate_from``).
    ``rate_by_event_hour``: the hourly cap counts each event in the hour it happened (a
    replay runs one cycle per past day; live, a cycle's hour is the one it runs in).
    ``read_work_log``: skip a message the owner already answered from the Workbench
    (``Queue.answered_in_workbench``). Live only: the ``follow`` command alone passes it;
    every other caller (a replay, its catch-up ``_drain``, tests) never opens the log, so a
    replay never learns what the Workbench did after the day it judges.
    ``event_queue``: hand the events out through the ordered event queue when
    ``PLX_AUTOPILOT_EVQ`` is on (``OrderedFeed``). Live only: the ``follow`` command alone
    passes it, so a replay or its catch-up never touches the live queue's order.
    ``horizon``: a message or meeting before it (or with no time) is not stored as an event
    (live follow, ``FOLLOW_HORIZON``); a sender's history still counts it.
    ``discover_store``: the records ``ids`` are typed in this store instead (the fast feed's
    scratch store of just-captured messages, ``discover`` ``base``); handled over ``st``.
    ``due`` False: no due-date events this cycle (the fast feed; follow reads them).
    ``proposer``: an ``autopilot_propose.Proposer``: the model decides, per person, which of
    the cycle's events deserve which autopilot's work. None (the model setting unset): no
    event gets work; every one waits (``propose_waiting``) and the ``autopilot_propose``
    alarm says the model pass is off. Nothing else decides. The cycle notes the plumbing
    limits it hit (``LIMITS_NOTE``, the ``autopilot_limits`` alarm).
    ``decider``: step 3's open decider (``autopilot_decide``; ``PLX_AUTOPILOT_DECIDE``): off,
    nothing; shadow, it decides beside ``proposer`` and only keeps its decisions; on, it
    decides in place of ``proposer``. None: the live queue's from the settings."""
    environ = os.environ if environ is None else environ
    registry = registry or load_registry()
    now = now or datetime.now(timezone.utc)
    as_of = as_of or now.date()
    started = time.monotonic()
    summary: dict[str, Any] = {"schema": SCHEMA, "status": "complete", "events_new": 0,
                               "events_seen": 0, "prepared": Counter(), "skipped": Counter(),
                               "sent": 0, "writes": 0}
    if killed(queue, environ):
        summary["status"] = "off"
        return _plain(summary)
    if people is None or getattr(people, "unavailable", None):
        summary["status"] = "blocked"          # the people exclusion fails closed
        summary["reason"] = "people_exclusion_unavailable"
        return _plain(summary)
    limits = registry["limits"]
    outbound: list[dict[str, Any]] = []
    events, skipped = discover(discover_store or st, ids, registry, people,
                               landed_at=landed_at, outbound=outbound, now=now,
                               feed_lag=feed_lag,
                               base=st if discover_store is not None else None)
    seeded = _seed_sent(st, queue, events, people, now, only_owners)
    if seeded:
        summary["sent_seeded"] = seeded
    with queue.conn:
        summary["sent_noted"] = queue.note_sent(outbound)
        queue.note_routine(outbound)
        # a group message no one addressed to the owner is not a message to them: a
        # sender's answered share (``reply_history``) never counts it
        queue.note_inbound(e for e in events if e.get("event_type") == "message.received"
                           and not e.get("unaddressed"))
    try:   # a person's "whenever" instructions (``recurring_events``): the API runs each fire
        from . import recurring_events as rev
        rules = rev.read_rules(queue.path.parent)
        if rules:
            summary["recurring_fires"] = rev.Fires(queue.path.parent).note(rules, events)
    except Exception as error:  # noqa: BLE001 - never stalls the cycle; the next one retries
        summary["recurring_fires_error"] = type(error).__name__
    if any(e.get("unaddressed") for e in events):
        # only a member who wrote in the conversation in the turn rule's days can have a
        # turn there (``own_posts`` decides, from the messages before the event): the
        # others' copies are never stored
        oldest = min((_instant(e.get("at")) for e in events if e.get("unaddressed")
                      and _instant(e.get("at"))), default=now)
        wrote = queue.writers(_iso(oldest - timedelta(days=OWN_POSTS_DAYS)))
        events = [e for e in events if not e.get("unaddressed") or (
            str(e.get("mailbox") or ""), _digest("thread", e.get("conversation_id"))) in wrote]
    if horizon is not None:
        kept = []
        for e in events:
            at = _instant(e.get("at")) if e.get("event_type") in HORIZON_EVENTS else horizon
            if at is None or at < horizon:
                skipped["before_horizon"] += 1
            else:
                kept.append(e)
        events = kept
    discovered = time.monotonic()
    summary["skipped"].update(skipped)
    directory, addresses_of, domains = _people_maps(people)
    roles = _roles(environ, queue.path.parent)
    stamp = _iso(now)
    rd_day = collections_day = None
    if due:
        try:
            from . import autopilot_work as aw
            events += aw.po_due_events(st, registry, as_of, domains, directory, addresses_of,
                                       cleared=people.identity_clear)
            events += aw.invoice_due_events(st, registry, as_of, domains, directory)
            events += aw.routine_due_events(st, queue, registry, as_of, people)
            # a project's state is read as it stood at the day's start: once a day is enough
            # (its 90-day mail read is the slowest of these)
            if queue.meta("rd_due_day") != as_of.isoformat():
                events += aw.rd_due_events(st, registry, as_of, people)
                rd_day = as_of.isoformat()
            from . import autopilot_due_sources as dues
            events += dues.events(st, registry, as_of, people, summary["skipped"])
            # a person's recurring work no other autopilot prepares (``recurring_work``):
            # live only, for the people the prepare gate passes its workflow for
            spec = next((a for a in registry["autopilots"] if a["id"] == "job_recurring"
                         and a.get("enabled") is not False), None)
            if spec is not None and isinstance(gate, SwitchGate) and \
                    queue.path.parent.name == "autopilot":
                from . import recurring_work as rw
                from . import workflows as _wf
                flow = _wf.of_item("job_recurring", {})
                began = time.monotonic()
                try:
                    events += rw.due_events(queue.path.parent.parent, st,
                                            [o for o, f in gate.passed.items() if flow in f],
                                            now, failed=summary["skipped"])
                except Exception:  # noqa: BLE001 - one source's failure never stops the cycle
                    summary["skipped"]["recurring_unreadable"] += 1
                summary["recurring_seconds"] = round(time.monotonic() - began, 2)
            # the assistant's time-driven look (``autopilot_agent_io.look_events``): switch
            # on, live only, for the people the prepare gate passes its workflow for
            look = next((a for a in registry["autopilots"] if a["id"] == "assistant_look"
                         and a.get("enabled") is not False), None)
            if look is not None and agent_mode() and isinstance(gate, SwitchGate) and \
                    queue.path.parent.name == "autopilot":
                from . import autopilot_agent_io as _io
                from . import workflows as _wf
                flow = _wf.of_item("assistant_look", {})
                events += _looks([o for o, f in gate.passed.items() if flow in f
                                  and agent_for(o, addresses_of)], now,
                                 people, summary["skipped"], queue)
            # the customers' books and payment mail are read once a day (the slowest read
            # here after the R&D one); a customer's reminder is due at most once a week
            from . import autopilot_collections as ac
            if ac._spec(registry) is not None and \
                    queue.meta("collections_due_day") != as_of.isoformat():
                # off, it reads nothing and marks no day (switched on later that day, it runs)
                events += ac.collection_events(st, registry, as_of, people)
                collections_day = as_of.isoformat()
        except sqlite3.Error:
            summary["skipped"]["due_events_unreadable"] += 1
    events += _waits(queue, registry, outbound, people, addresses_of, domains, now, only_owners)
    with queue.conn:
        for e in events:
            summary["events_seen"] += 1
            summary["events_new"] += queue.add_event(e, stamp)
        if rd_day:
            queue.set_meta("rd_due_day", rd_day)
        if collections_day:
            queue.set_meta("collections_due_day", collections_day)
    named = name_teams_items(st, queue, directory, skipped=summary["skipped"])
    if named:
        summary["teams_items_named"] = named
    retitled = retitle_old_labels(queue, registry)
    if retitled:
        summary["items_retitled"] = retitled
    ordered = None
    if event_queue and event_queue_on(environ):
        try:
            ordered = OrderedFeed(queue, environ)
        except Exception as error:  # noqa: BLE001 - fail closed: the events wait, unordered never
            summary["status"] = "blocked"
            summary["reason"] = f"event_queue_unavailable:{type(error).__name__}"
            return _plain(summary)
    feed = ordered.events(int(limits["max_events_per_cycle"])) if ordered else \
        iter(queue.pending(int(limits["max_events_per_cycle"])))
    window = answer_window_hours()       # the sender's answered history, read by the model
    if proposer is None:
        # no decider: nothing is prepared, every event waits, and the alarm says why
        proposer = autopilot_propose.Proposer(None)
    # the live queue's model drafts run on the writer's pool (``autopilot_drafter.Writer``):
    # an event waiting on its draft is handed back once the draft is done, in this cycle
    drafting = queue.__dict__.setdefault("_draft_context", {})
    drafting["parallel"] = queue.path.parent.name == "autopilot"
    drafting["prepare_ahead"] = prepare_when.ahead(environ)
    drafts_waiting: list[dict[str, Any]] = []

    def handle(event: dict[str, Any]) -> None:
        state, reason = _process(st, queue, event, registry, people=people,
                                 directory=directory, addresses_of=addresses_of, roles=roles,
                                 domains=domains, as_of=as_of, now=now, summary=summary,
                                 only_owners=None if only_owners is None else set(only_owners),
                                 gate=gate, rate_by_event_hour=rate_by_event_hour,
                                 read_work_log=read_work_log, over=discover_store,
                                 proposed=autopilot_propose.decided(queue, event["event_id"]))
        if state == "pending":
            drafts_waiting.append(event)
            return
        with queue.conn:
            queue.mark(event["event_id"], state, reason, stamp)
        if ordered:
            ordered.settle(event["event_id"], state, reason)   # after the mark: a crash between redelivers

    taken = 0
    batch: list[dict[str, Any]] = []
    while True:
        if time.monotonic() - started > limits["cycle_seconds"]:
            summary["status"] = "partial"      # the rest stay new: the next cycle goes on
            break
        event = next(feed, None)
        if event is None:
            break
        taken += 1
        _meeting_extra(st, event, domains)
        _engage(queue, event, window)
        batch.append(event)                    # decided per person below, then handled
    # the model's pass over every person's events of this cycle (``autopilot_propose``);
    # every event taken is then handled, also after a partial cycle
    only = None if only_owners is None else set(only_owners)
    cands = autopilot_offer.candidates(
        st, queue, batch, registry, people=people, directory=directory,
        addresses_of=addresses_of, roles=roles, now=now, only_owners=only, gate=gate)
    persons = autopilot_offer.persons((c.owner for c in cands), addresses_of, roles, directory)
    proposer.context = proposer.context or autopilot_offer.context_reader(
        st, queue, people, addresses_of, as_of, domains)
    how, opened = autopilot_decide.for_cycle(environ, queue, decider, summary)
    if opened is not None:
        opened.context = opened.context or proposer.context
        opened.recent = opened.recent or autopilot_decide.recent_reader(
            st, queue, {o: addresses_of.get(o, ()) for o in persons}, now,
            autopilot_decide.recent_days(environ))
    summary["proposals"] = (opened if how == "on" and opened is not None else proposer).decide(
        queue, cands, registry, persons, now).as_json(stamp)
    if how == "shadow" and opened is not None:
        summary["decide_shadow"] = opened.decide(queue, cands, registry, persons,
                                                 now).as_json(stamp)
    for event in batch:
        handle(event)
    def defer(event: dict[str, Any]) -> None:
        with queue.conn:
            queue.mark(event["event_id"], "deferred", "draft_busy", stamp)
        if ordered:
            ordered.settle(event["event_id"], "deferred", "draft_busy")

    _drafts_done(drafting, drafts_waiting, handle, defer, started,
                 float(limits["cycle_seconds"]) + DRAFT_WAIT_SECONDS, summary)
    if ordered:
        if ordered.unknown:
            summary["skipped"]["unknown_event_type"] += ordered.unknown
        ordered.close()
    summary["discover_seconds"] = round(discovered - started, 2)
    autopilot_offer.note_limits(queue, summary, taken, int(limits["max_events_per_cycle"]), stamp)
    if settle_items:
        summary["settled"] = settle(st, queue, registry, people, now=now, decided=decided)
    summary["seconds"] = round(time.monotonic() - started, 2)
    return _plain(summary)


# the days of a person's own sent mail read from the capture the first time the queue meets
# their mailbox: ``Queue.engagement``'s contact window, so a person opted in today is a
# correspondent of whoever they wrote to before (their queue holds no history yet)
SENT_SEED_DAYS = 60


def _seed_sent(st: Any, queue: Queue, events: Sequence[Mapping[str, Any]], people: Any,
               now: datetime | None, only_owners: Iterable[str] | None) -> int:
    """Note in the queue each new mailbox owner's captured sent mail of the
    ``SENT_SEED_DAYS`` before ``now``, once per mailbox (meta ``sent_seeded:<mailbox>``);
    the mailboxes of this cycle's received mail (of ``only_owners`` when given). Returns
    how many notes were added."""
    if now is None:
        return 0
    allowed = {str(o).lower() for o in only_owners} if only_owners is not None else None
    boxes = sorted({str(e.get("mailbox") or "").lower() for e in events
                    if e.get("event_type") == "message.received" and e.get("channel") == "mail"
                    and e.get("mailbox")} - {""})
    boxes = [b for b in boxes if (allowed is None or b in allowed)
             and queue.meta(f"sent_seeded:{b}") is None]
    if not boxes:
        return 0
    _directory, addresses_of, _domains = _people_maps(people)
    lower = {str(k).lower(): v for k, v in addresses_of.items()}
    since = _iso(now - timedelta(days=SENT_SEED_DAYS))
    from . import autopilot_records
    notes = autopilot_records.own_sent(st, {b: lower.get(b, set()) for b in boxes}, since,
                                       _iso(now))
    with queue.conn:
        added = queue.note_sent(notes)
        for b in boxes:
            queue.set_meta(f"sent_seeded:{b}", {"days": SENT_SEED_DAYS, "until": _iso(now),
                                                "notes": sum(n["owner"] == b for n in notes)})
    return added


def _engage(queue: Queue, event: dict[str, Any], window: Any) -> None:
    """What the rules read about a message's reader beside the message itself (the queue's
    history up to the message's time): how engaged they are in the thread, how they answer
    the sender, their own posts in it; ``window``: the working-hours horizon of
    ``answers_sender`` (None: no rule reads it, not read)."""
    if not (event.get("event_type") == "message.received" and event.get("mailbox")
            and event.get("at")):
        return
    mailbox, sender, at = str(event["mailbox"]), str(event.get("sender") or ""), str(event["at"])
    event.update(queue.engagement(mailbox, event.get("conversation_id"), sender, at))
    event["sender_history"] = list(queue.reply_history(mailbox, sender, at))
    # read only when a rule asks for it (``answers_sender``): one more history read per
    # message otherwise spent on every mail
    event["sender_answered"] = list(queue.reply_history(
        mailbox, sender, at, horizon_hours=window, working=True)) if window else [0, 0]
    event["own_posts"] = list(queue.own_posts(mailbox, event.get("conversation_id"), at))
    if event.get("unaddressed"):
        # a group message no one addressed: whether this member is the one who answers
        # the sender there (``usual_answerer``)
        event["answerer"] = list(queue.usual_answerer(
            mailbox, sender, event.get("conversation_id"), at))


def _history_copy(queue_path: Path, into: Path) -> Optional[Queue]:
    """A private copy of the live queue (SQLite backup: consistent, the live file only read)
    for ``dry_drafts`` to read the history a live cycle reads; None when there is none."""
    path = Path(queue_path)
    if not path.is_file():
        return None
    src = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        copy = into / "history" / QUEUE_FILE
        copy.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(copy)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return Queue(copy)


def _reader_names(owner: str, addresses_of: Mapping[str, Any]) -> list[str]:
    """A person's first names as their mail addresses start (``jane.doe@`` -> ``jane``;
    an object id names no one)."""
    from .autopilot_events import _first_names
    return sorted(_first_names(a for a in (owner, *(addresses_of.get(owner) or ()))
                               if "@" in str(a)))


# workflow labels an item's title may still start with (the registry's earlier wording),
# by autopilot id: the open items are re-titled to the registry's label now


def _card_summary(work: Mapping[str, Any], event: Mapping[str, Any]) -> str:
    """Return a concise, non-empty summary for a prepared card (never blank when todos or
    event subject carry the actionable topic)."""
    summary = str(work.get("summary") or "").strip()
    if summary:
        return summary
    for todo in work.get("todos") or ():
        if isinstance(todo, Mapping):
            what = str(todo.get("what") or "").strip()
            if what:
                return what
    note = str(work.get("note") or "").strip()
    if note:
        return note
    return str(event.get("subject") or "").strip()


def _prepared_card_title(label: str, work: Mapping[str, Any], event: Mapping[str, Any]) -> str:
    """Format a prepared card title cleanly without ever emitting a trailing blank
    ``Prepared for you: ``."""
    clean_label = str(label or "Prepared for you").strip().rstrip(":")
    tail = _card_summary(work, event)[:SUMMARY_CHARS].strip()  # guard-ok: one-line queue-title label shape; full summary stays in body.prepared
    return f"{clean_label}: {tail}" if tail else clean_label


def _dead_or_noise_card_reason(work: Mapping[str, Any], event: Mapping[str, Any]) -> Optional[str]:
    """Refuse to queue a dead card: nothing actionable and no words of its own. What a message
    is (an automated notice, a "no reply needed") is the model's call in its reading and its
    prepared work, never a sender list or a regex over its text (audit 12-08 F4)."""
    has_actionable = bool(
        work.get("jobs")
        or work.get("also_jobs")
        or work.get("draft")
        or work.get("teams_draft")
        or work.get("your_call")
        or work.get("ask")
        or work.get("write")
        or work.get("writes")
    )
    if not has_actionable and not _card_summary(work, event):
        return "empty_card"
    return None


def _ahead(drafting: Mapping[str, Any]) -> bool:
    """Whether this cycle prepares with a model ahead of an open (``prepare_when``): the cycle's
    own environment when it set one, else the process's."""
    held = drafting.get("prepare_ahead")
    return prepare_when.ahead() if held is None else bool(held)


def _process(st: Any, queue: Queue, event: dict[str, Any], registry: Mapping[str, Any], *,
             people: Any, directory: Mapping[str, str], addresses_of: Mapping[str, set[str]],
             roles: Mapping[str, list[str]], domains: Sequence[str], as_of: date,
             now: datetime, summary: dict[str, Any], only_owners: set[str] | None = None,
             gate: Callable[..., bool] | None = None, rate_by_event_hour: bool = False,
             read_work_log: bool = False, over: Any = None,
             proposed: Mapping[str, Any]) -> tuple[str, str | None]:
    """``over``: the fast feed's scratch store, read first for an MC approval's closure.
    ``proposed``: owner -> the model's decision for this event (``autopilot_propose``): an
    autopilot prepares only for an owner the model chose it for, and an owner the model has
    not decided for yet leaves the event waiting (``propose_waiting``)."""
    limits = registry["limits"]
    drafting = queue.__dict__.setdefault("_draft_context", {})
    screened = autopilot_offer.screen(event, people)
    if screened:
        summary["skipped"][screened] += 1       # never prepared, never shown
        return "skipped", screened
    deferred = pending = undecided = False
    reasons = []
    failed: list[str] = []     # handler failures and timeouts: the event is tried again
    for ap in registry["autopilots"]:
        if not autopilot_propose.routes(ap, event):
            continue
        if ap.get("enabled") is False:
            continue                       # switched off in the registry (``off_reason``)
        owners, pools, why, said = autopilot_offer.owners_for(
            st, queue, ap, event, people=people, directory=directory,
            addresses_of=addresses_of, roles=roles, now=now, only_owners=only_owners,
            gate=gate)
        if why:
            summary["skipped"][f"{ap['id']}:{why}"] += 1
            if said:
                reasons.append(why)
            continue
        if not owners:
            continue
        if any(o not in proposed for o in owners):
            undecided = True               # the model has not decided for them yet: waits
        owners = [o for o in owners if o in proposed and proposed[o].capability == ap["id"]]
        if not owners:
            continue
        if ap.get("fallback"):
            if deferred or pending:     # another still prepares it: it comes back, theirs
                summary["skipped"][f"{ap['id']}:another_preparing"] += 1
                continue
            # only for an owner no other autopilot prepared this event for
            owners = [o for o in owners if not queue.conn.execute(
                "SELECT 1 FROM items WHERE event_id = ? AND owner = ? LIMIT 1",
                (event["event_id"], o)).fetchone()]
            if not owners:
                continue
        happened = _instant(event.get("at")) if rate_by_event_hour else None
        hour = (happened if happened and happened <= now else now).strftime("%Y-%m-%dT%H")
        prepared = None
        for owner in owners:
            item_id = "ap_" + _digest(ap["id"], event["event_id"], owner)[:24]  # guard-ok: fixed-length derived item identifier, not content
            if queue.item(item_id) is not None:
                continue
            if queue.thread_item_open(owner, ap["id"], event):
                summary["skipped"][f"{ap['id']}:thread_item_open"] += 1
                continue
            # live only, like the Workbench check below: a replay's cycles are coarser than
            # live ones, so its clock would see the answer it scores the item against
            answered = queue.answered_in_chat(owner, event, now,
                                              _reader_names(owner, addresses_of)) \
                if read_work_log and ap.get("done_when") == "owner_replied" else None
            if answered:
                summary["skipped"][f"{ap['id']}:{answered}"] += 1
                continue
            if read_work_log and queue.answered_in_workbench(
                    {owner, *addresses_of.get(owner, ())}, event, now):
                # live only (an explicit opt-in): a replay never reads the Workbench
                summary["skipped"][f"{ap['id']}:answered_in_workbench"] += 1
                continue
            if ap.get("draft") in ("model", "job", "agent") and not ap.get("standing") \
                    and queue.path.parent.name == "autopilot" and not _ahead(drafting):
                # a model's reply, plan or proposals are built when the person opens the item
                # (``operating.prepare_when``), never for a message nobody opened
                summary["skipped"][f"{ap['id']}:{prepare_when.SKIPPED}"] += 1
                reasons.append(prepare_when.SKIPPED)
                continue
            learned = _lessons(queue)
            drafting["learned"] = learned       # the model drafter's style (``_writing_style``)
            owner_roles = [r for r in roles if owner in _role_members(r, roles, directory)] \
                if learned else []
            # a Teams message names its sender by object id: the stated rules name addresses
            sender = str(event.get("sender") or "").lower()
            asked = event if "@" in sender else {
                **event, "sender_addresses": sorted(addresses_of.get(sender, ()))}
            left = _learned_call(learned.skip_reason, owner, owner_roles, ap["id"], asked,
                                 default=None) if learned else None
            if left:
                # A lesson with its
                # evidence (``operating.learning``), never a guess
                why = "stated_left" if str(left).startswith("stated_left") else "learned_left"
                summary["skipped"][f"{ap['id']}:{why}"] += 1
                reasons.append(why)
                continue
            # an event handed back with its draft written on the pool took its count when
            # the draft started (``_drafts_done``)
            # a job takes its own count once it proposed something (most events propose
            # nothing: they never spend the person's hourly budget of drafts)
            waited = (ap.get("draft") == "model" and _draft_running(drafting, event, owner)) \
                or ap.get("draft") in ("job", "agent")
            if not waited and not queue.rate_take(owner, hour,
                                                  int(limits["per_owner_per_hour"])):
                summary["skipped"][f"{ap['id']}:rate_limited"] += 1
                deferred = True
                continue
            if prepared is None:
                # the fast feed's approval reads its closure from the scratch store first
                # the work the model read for this person (its ``why``): what a handler
                # that prepares "the work a message leaves" (``triage_work``) works from
                read = {"triage_work": proposed[owner].why} if owner in proposed and \
                    not event.get("triage_work") else {}
                prepared = _prepare(st, ap, {**event, **read}, as_of, domains,
                                    float(limits["handler_seconds"]),
                                    over=over if event.get("object_type") == "MCApproval"
                                    else None)
            if prepared.get("skip"):
                summary["skipped"][f"{ap['id']}:{prepared['skip']}"] += 1
                reasons.append(prepared["skip"])
                break
            if prepared.get("error"):
                summary["skipped"][f"{ap['id']}:{prepared['error']}"] += 1
                reasons.append(prepared["error"])
                failed.append(prepared["error"])
                break
            work = _learned_call(learned.apply_draft, prepared["work"], owner, owner_roles,
                                 event=event, autopilot=ap["id"],
                                 default=prepared["work"]) \
                if learned else prepared["work"]
            if ap.get("draft") == "model" and queue.path.parent.name == "autopilot":
                # the live queue's reply drafts are the model's (``autopilot_drafter``):
                # none worth sending, no item (a replay scores the handler's work)
                work, why = _model_draft(queue, drafting, summary, event, owner, work,
                                         people, addresses_of)
                if why == "draft_pending":
                    # the model writes it on the writer's pool: the cycle hands the event
                    # back when it is done (``run_cycle``)
                    summary["skipped"][f"{ap['id']}:draft_pending"] += 1
                    pending = True
                    continue
                if why == "draft_busy":
                    summary["skipped"][f"{ap['id']}:draft_busy"] += 1
                    deferred = True
                    continue
                if why == "draft_failed":
                    summary["skipped"][f"{ap['id']}:draft_failed"] += 1
                    failed.append(why)
                    continue
                if why:
                    summary["skipped"][f"{ap['id']}:{why}"] += 1
                    reasons.append(why)
                    continue
            elif ap.get("draft") in ("job", "agent"):
                # the system work the model proposes (``autopilot_jobs``; live queue only);
                # no change proposed, no item. The assistant (``autopilot_agent``): the
                # reply, the question or the changes, all from one session
                if ap.get("standing") and (queue.path.parent.name != "autopilot"
                                           or not _ahead(drafting)):
                    # a replay never starts a job session, nor does the live feed ahead of
                    # an open (``prepare_when``): the standing work is the item
                    work, why = {k: v for k, v in work.items() if k != "material"}, None
                else:
                    work, why = (_model_agent if ap["draft"] == "agent" else _model_job)(
                        queue, drafting, summary, event, owner, work, people, addresses_of,
                        checks=lambda: autopilot_handlers.Ctx(st, as_of,
                                                              time.monotonic() + 30, domains))
                if why == "job_failed" and ap.get("standing") and work.get("kind") != "job" \
                        and queue.tries(event["event_id"]) + 1 >= HANDLER_TRIES:
                    # the session's last try failed too: the standing work is the item,
                    # so the event is never left without one
                    why = "no_system_work"
                if why in STANDING_WHEN and ap.get("standing") and work.get("kind") != "job":
                    # the event is work for the person whatever the model proposes (an
                    # approval to decide): the standing handler's work is the item
                    why = None
                if why == "job_model_off":
                    summary["skipped"][f"{ap['id']}:job_model_off"] += 1
                    continue
                if why is None and not queue.rate_take(f"job:{owner}", hour,
                                                       int(limits["per_owner_per_hour"])):
                    summary["skipped"][f"{ap['id']}:rate_limited"] += 1
                    deferred = True
                    continue
                if why == "job_pending":
                    summary["skipped"][f"{ap['id']}:job_pending"] += 1
                    pending = True
                    continue
                if why == "job_busy":
                    summary["skipped"][f"{ap['id']}:job_busy"] += 1
                    deferred = True
                    continue
                if why == "job_failed":
                    summary["skipped"][f"{ap['id']}:job_failed"] += 1
                    failed.append(why)
                    continue
                if why:
                    summary["skipped"][f"{ap['id']}:{why}"] += 1
                    reasons.append(why)
                    continue
            else:
                work = {k: v for k, v in work.items() if k != "material"}
            # who each email draft goes to, decided for this owner on the one recipient
            # path (``assist.resolve_reply``), never as the handler wrote it
            used = None
            if work.get("kind") != "job":      # a job holds no message to address or style
                # a pooled item's message is addressed under its role's first cleared person
                # (the exclusion and the own-address rules of a person: ``pools``)
                work = _recipients(work, event, (pools.get(owner) or [owner])[0], people,
                                   _recipient_lessons(learned, owner),
                                   _stated_cc(learned, owner, event))
                work, used = _with_context(_draft_context(queue, drafting), owner, ap["id"],
                                           work, event)
            # the preferences the model said it followed are recorded only as ``used``
            work = {k: v for k, v in work.items() if k != "memory_followed"}
            skip_why = _dead_or_noise_card_reason(work, event)
            if skip_why:
                summary["skipped"][f"{ap['id']}:{skip_why}"] += 1
                reasons.append(skip_why)
                continue
            card_summary = _card_summary(work, event)
            if card_summary and not str(work.get("summary") or "").strip():
                work = {**work, "summary": card_summary}
            # the model's own kind for the work (step 3, ``autopilot_decide``), else the label
            label = (proposed[owner].kind if owner in proposed else "") or ap["label"]
            card_title = _prepared_card_title(label, work, event)
            # the assistant's changes beside its reply or question: their own job item
            # (one card per kind of work: the queue shows a job's proposals on a job card)
            also = work.pop("also_jobs", None)
            due = now + timedelta(minutes=int(ap["due_minutes"]))
            landed = _instant(event.get("seen_at") or event.get("landed_at") or event.get("at"))
            if also:
                with queue.conn:
                    queue.add_item({
                        "item_id": "ap_" + _digest(ap["id"] + ":job", event["event_id"],
                                                   owner)[:24],  # guard-ok: fixed-length derived item identifier, not content
                        "event_id": event["event_id"], "autopilot": ap["id"], "owner": owner,
                        "title": card_title,
                        "body": {"happened": _happened(event),
                                 "prepared": {"kind": "job", "summary": work.get("summary"),
                                              "jobs": also, "drafted_by": "model"},
                                 "done_when": ap["done_when"], "label": label},
                        "audiences": prepared["audiences"],
                        "markings": sorted(set(ap.get("markings") or ())
                                           | prepared["markings"]),
                        "citations": prepared["citations"], "due_at": _iso(due),
                        "created_at": _iso(now), "prepare_ms": prepared["ms"],
                        "latency_s": round((now - landed).total_seconds(), 1)
                        if landed else None})
            with queue.conn:
                queue.add_item({
                    "item_id": item_id, "event_id": event["event_id"], "autopilot": ap["id"],
                    "owner": owner, "title": card_title,
                    "body": {"happened": _happened(event), "prepared": work,
                             "done_when": ap["done_when"], "label": label,
                             **({"context_used": used} if used else {}),
                             **({"proposed": proposed[owner].as_json()}
                                if proposed and owner in proposed else {})},
                    "audiences": prepared["audiences"],
                    "markings": sorted(set(ap.get("markings") or ()) | prepared["markings"]),
                    "citations": prepared["citations"], "due_at": _iso(due),
                    "created_at": _iso(now), "prepare_ms": prepared["ms"],
                    "latency_s": round((now - landed).total_seconds(), 1) if landed else None})
            summary["prepared"][ap["id"]] += 1
    if failed:
        # what was prepared stands (an item is made once per event and owner); the event
        # is tried again, up to HANDLER_TRIES, then left failed
        why = ",".join(sorted(set(failed)))
        with queue.conn:
            tries = queue.tried(event["event_id"])
        if tries >= HANDLER_TRIES:
            summary["skipped"]["handler_failed_for_good"] += 1
            return "failed", why
        return "deferred", why
    if pending:
        return "pending", "draft_pending"
    if deferred:
        return "deferred", "rate_limited"
    if undecided:
        return "deferred", PROPOSE_WAITING
    return "processed", ",".join(sorted(set(reasons))) or None


PROPOSE_WAITING = "propose_waiting"


# how long past the cycle's own time its started drafts are waited for before their events are
# deferred (``draft_busy``) and the cycle goes on. This is not a limit on a session: a draft has no
# deadline (only a stream silent for ``reply_drafts.HUNG_SECONDS`` ends it), and the process still
# lives until its sessions end (the units' TimeoutStartSec is 2 h, past HUNG_SECONDS)
DRAFT_WAIT_SECONDS = 160


def _drafts_done(drafting: Mapping[str, Any], waiting: list[dict[str, Any]],
                 handle: Callable[[dict[str, Any]], None],
                 defer: Callable[[dict[str, Any]], None], started: float, budget: float,
                 summary: dict[str, Any]) -> None:
    """Hand back the events whose drafts the pool writes as each is done, until the cycle's
    time is spent; an event whose draft is still running then is deferred (``defer``,
    ``draft_busy``): its call goes on, and the cycle that takes it again uses the result."""
    pools = [p for p in (drafting.get("writer"), drafting.get("jobber"),
                         drafting.get("assistant")) if p is not None]
    while waiting and pools:
        left = budget - (time.monotonic() - started)
        if left <= 0:
            break
        for pool in pools:
            pool.wait(min(left, 5.0) / len(pools))
        now_waiting = list(waiting)
        waiting.clear()
        for event in now_waiting:
            handle(event)           # done: prepared; still running: back in ``waiting``
    for event in waiting:
        summary["skipped"]["draft_busy"] += 1
        defer(event)
    waiting.clear()


# What a "your call" card keeps of its event: what the writer's screens read again when
# the person answers it (``autopilot_drafter.screened``: clearance, the people exclusion,
# pay or HR, Freightcom) and the reply's place.


def _draft_key(event: Mapping[str, Any], owner: str) -> str:
    return _digest("draft", event.get("event_id"), owner)


def _draft_running(held: Mapping[str, Any], event: Mapping[str, Any], owner: str) -> bool:
    writer = held.get("writer")
    return bool(held.get("parallel")) and writer is not None and \
        _draft_key(event, owner) in writer.pending()


# a job autopilot's ``standing`` work stands as the item when the model proposes no
# change: none is configured, or it found no system work to propose (or its session's
# last try, ``HANDLER_TRIES``, failed too)
STANDING_WHEN = frozenset({"job_model_off", "no_system_work"})


def _job_key(event: Mapping[str, Any], owner: str) -> str:
    return _digest("job", event.get("event_id"), owner)


def _job_running(held: Mapping[str, Any], event: Mapping[str, Any], owner: str) -> bool:
    jobber = held.get("jobber")
    return bool(held.get("parallel")) and jobber is not None and \
        _job_key(event, owner) in jobber.pending()


def _model_job(queue: Queue, held: dict[str, Any], summary: Mapping[str, Any],
               event: Mapping[str, Any], owner: str, work: Mapping[str, Any], people: Any,
               addresses_of: Mapping[str, Any], checks: Any = None
               ) -> tuple[dict[str, Any], Optional[str]]:
    """(``work`` with the proposed changes, None) or (work, why there is no item):
    ``job_model_off``, ``job_busy`` (this cycle's sessions are spent), ``job_pending`` (on
    the pool), ``job_failed`` (tried again), ``no_system_work`` or a screen. The session
    reads the records as ``owner`` whoever else is on the message: what it proposes is
    shown to ``owner`` only and written only on their confirm (``autopilot_jobs``); a
    proposed message to a reader outside the company is held back when it carries another
    party's business (``autopilot_outbound``: ``checks`` builds the store's ``Ctx``)."""
    from . import autopilot_jobs as aj
    material = work.get("material") if isinstance(work.get("material"), Mapping) else {}
    out = {k: v for k, v in work.items() if k != "material"}
    if held.get("job_cycle") is not summary:
        held["job_cycle"] = summary
        if "jobber" not in held:
            held["jobber"] = aj.from_environ(os.environ)
        if held["jobber"] is not None:
            held["jobber"].new_cycle()
    jobber = held.get("jobber")
    if jobber is None:
        return out, "job_model_off"
    key = _job_key(event, owner) if held.get("parallel") else None
    if jobber.busy and not (key and key in jobber.pending()):
        return out, "job_busy"
    text = str(material.get("text") or event.get("text") or "")
    if not text.strip() and event.get("channel") == "teams":
        from . import autopilot_chat as _chat_text
        text = _chat_text.message_text(queue.path.parent.parent, event)
    mine = sorted(addresses_of.get(owner) or ())
    sent_to = {str(a).lower() for a in [*(event.get("to") or ()), *(event.get("cc") or ())]}
    person = next((a for a in mine if a in sent_to), mine[0] if mine else owner)
    linked = [str(h) for h in material.get("linked") or () if isinstance(h, str)]
    got, why = jobber.run(event, owner, aj.described(event, text, linked), str(person),
                          people, key=key)
    if got is None:
        return out, why
    fields = event.get("fields") if isinstance(event.get("fields"), Mapping) else {}
    post_to = str(fields.get("post_to") or "")
    if post_to and got.brief and not got.proposals:
        # a scheduled Teams post (``recurring_work.POST_KINDS``): the brief is the post,
        # offered as a Teams draft into its chat, edited and sent only on the person's
        # confirm (the reply path's own send)
        out.update({"kind": "reply", "summary": got.summary or "Your Teams post is due",
                    "teams_draft": {"channel": "teams", "conversation": post_to,
                                    "reply_to": None, "body": got.brief, "post": False},
                    "drafted_by": "model"})
        return out, None
    from . import autopilot_agent_io as io
    proposals, back = io.outbound_proposals(got.proposals, event, addresses_of, owner, text,
                                            [], checks)
    if not proposals and not got.brief:
        return out, "outbound_held"
    if back:
        out["held_back"] = back
    out.update({"kind": "job", "summary": io.held_note(got.summary, back), "jobs": proposals,
                "drafted_by": "model"})
    if got.brief:
        out["brief"] = got.brief
    return out, None


# The assistant as the decision step (``operating.autopilot_agent``): "1" turns it on for
# the events of ``AGENT_EVENTS`` (the registry's ``draft: agent`` autopilot in place of the
# rule-matched ones of those kinds); anything else: the rules, as before.
# ``AGENT_PEOPLE_ENV`` (person ids or mail addresses, comma or space separated) narrows it to
# those people, whatever ``AGENT_ENV`` says: everyone else keeps the rules.


def _model_draft(queue: Queue, held: dict[str, Any], summary: Mapping[str, Any],
                 event: Mapping[str, Any], owner: str, work: Mapping[str, Any], people: Any,
                 addresses_of: Mapping[str, Any]) -> tuple[dict[str, Any], Optional[str]]:
    """(``work`` with the model's reply as its draft, None) or (work, why there is no
    item): ``draft_model_off`` (no model named), ``draft_busy`` (this cycle's calls are
    spent: the event waits), ``draft_failed`` (tried again), or the writer's skip
    (``nothing_useful``, ``figure_not_in_material``, a screen). Work that stands without
    a reply (a write to confirm, documents to attach) keeps its item without one."""
    from . import autopilot_drafter as ad
    from .autopilot_work import first_name
    material = work.get("material") if isinstance(work.get("material"), Mapping) else {}
    out = {k: v for k, v in work.items() if k != "material"}
    stands = bool(out.get("write") or out.get("attachments"))
    if held.get("cycle") is not summary:
        held["cycle"] = summary
        if "writer" not in held:
            held["writer"] = ad.from_environ(os.environ)
        if held["writer"] is not None:
            held["writer"].new_cycle()
    writer = held.get("writer")
    if writer is None:
        return out, None if stands else "draft_model_off"
    key = _draft_key(event, owner) if held.get("parallel") else None
    if writer.busy and not (key and key in writer.pending()):
        return out, "draft_busy"
    mine = sorted(addresses_of.get(owner) or ())
    text = str(material.get("text") or event.get("text") or "")
    if not text.strip():
        # a chat message the fast feed took before the store's text index held it: its
        # own text from the capture (``autopilot_chat.message_text``), screened as the rest
        from . import autopilot_chat as _chat_text
        text = _chat_text.message_text(queue.path.parent.parent, event)
    from . import autopilot_chat as _chat_run
    # the sender's unbroken run before this message is part of what they wrote (pages shared
    # one by one, then "Kindly go through these"), with each one's links and attachments: the
    # draft and the card both read it
    text, _run, _own = _chat_run.message_with_run(queue.path.parent.parent, event, text)
    found = [str(work[k]["body"]) for k in ("draft", "teams_draft")
             if isinstance(work.get(k), Mapping) and work[k].get("body")]
    sent_to = {str(a).lower() for a in [*(event.get("to") or ()), *(event.get("cc") or ())]}
    own = next((a for a in mine if a in sent_to), mine[0] if mine else "")
    from . import autopilot_chat
    reader = (ad.name_in(text, own) or first_name(own) or "") if own else ""
    m = ad.Material(
        reader=reader,
        address=own, relation=ad.relation_of(event),
        channel="teams" if event.get("channel") == "teams" else "mail",
        sender=autopilot_engine.sender_label(event.get("sender"), event.get("sender_name")),
        subject=str(event.get("subject") or ""), text=text,
        lines=[f"What our records state: {b}" for b in found],
        account=[str(a) for a in material.get("account") or ()],
        style=_writing_style(queue, held, owner, mine, event, out),
        # a chat's earlier messages and the person's own recent replies (the ceiling
        # test's two inputs the one message lacked: ``autopilot_chat``)
        thread=autopilot_chat.chat_thread(queue.path.parent.parent, event, owner, reader),
        examples=autopilot_chat.reply_examples(queue.path.parent.parent, event, owner,
                                               people, held)
        if event.get("channel") == "teams" else [])
    got, why = writer.write(m, event, people, owner, key=key,
                            tools=ours_only(event, addresses_of))
    if got is None:
        return out, None if stands and why not in ("draft_failed",) else why
    out["message"] = {"text": text[:ad.MESSAGE_CHARS]}
    if got.followed:
        out["memory_followed"] = list(got.followed)    # recorded as ``used`` (``_with_context``)
    if got.kind == "your_call":
        # the answer is the person's to give: no hedging draft, a card asking for their
        # line (``autopilot_drafter.from_line`` writes the reply from it); the material is
        # kept on their own item to write it from
        # the reply's envelope stays with an empty body, so the reply written from the
        # line is edited and confirmed on the usual path; the card keeps what the screens
        # read again then (``CARD_EVENT``)
        if m.channel == "teams":
            out.pop("draft", None)
            out["teams_draft"] = {"channel": "teams",
                                  "conversation": event.get("conversation_id"),
                                  "reply_to": event.get("object_id"), "body": "",
                                  "post": False}
        else:
            out.pop("teams_draft", None)
            base = out.get("draft") if isinstance(out.get("draft"), Mapping) else \
                autopilot_handlers._reply(event, [])
            out["draft"] = {**{k: v for k, v in base.items() if k != "copy_check"},
                            "body": ""}
        out["your_call"] = {"ask": got.ask, "facts": got.facts, "options": got.options,
                            "material": m.kept(),
                            "event": {k: event[k] for k in CARD_EVENT if k in event}}
        out["drafted_by"] = "model"
        return out, None
    reply = got.text
    if m.channel == "teams":
        out["teams_draft"] = {"channel": "teams", "conversation": event.get("conversation_id"),
                              "reply_to": event.get("object_id"), "body": reply, "post": False}
    else:
        base = out.get("draft") if isinstance(out.get("draft"), Mapping) else \
            autopilot_handlers._reply(event, [])
        out["draft"] = {**{k: v for k, v in base.items() if k != "copy_check"}, "body": reply}
    # what the reply can be written again from, from the person's one line ("Rewrite"):
    # the same material and screens' event a "your call" card keeps, never shown
    out["redo"] = {"material": m.kept(),
                   "event": {k: event[k] for k in CARD_EVENT if k in event}}
    out["drafted_by"] = "model"
    return out, None


class _DryQueue:
    """The live queue's place, never opened (``dry_drafts``): the writer reads the person's
    memory and learned style beside it, as a live cycle does, and nothing is written."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)


def dry_drafts(st: Any, registry: Mapping[str, Any], people: Any, ids: Sequence[str],
               queue_path: Path, *, owners: set[str] | None = None, force: str = "",
               environ: Mapping[str, str] | None = None,
               now: Optional[datetime] = None, proposer: Any = None) -> list[dict[str, Any]]:
    """The model's reply drafts for the records ``ids`` as the live cycle would write them
    (same events, owners, screens, the model's per-person pass deciding which get work
    (``proposer``; default ``autopilot_propose.from_environ``; none: no draft, said),
    handler, material, style and writer), for a person to
    grade: nothing is written to any queue, nothing is sent, no gate is consulted (a grade
    asks what the draft would be, not who switched it on). ``owners``: only these people
    (mailbox ids or addresses); ``force``: the autopilot that drafts an event the model
    chose no draft for (``matched: false``). ``now``: the moment the drafts are written at (a
    replay of a past event: its arrival; default now). One row per (event, owner): the
    draft or why not."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="plx-drafts-dry-") as tmp:
        history = _history_copy(Path(queue_path), Path(tmp))
        if history is None:
            history = Queue(Path(tmp) / "fresh" / QUEUE_FILE)   # the pass keeps its reading
        if proposer is None:
            proposer = autopilot_propose.from_environ(
                os.environ if environ is None else environ,
                state_dir=Path(queue_path).parent.parent)
        try:
            return _dry_drafts(st, registry, people, ids, queue_path, history, owners=owners,
                               force=force, environ=environ, now=now, proposer=proposer)
        finally:
            if history is not None:
                history.close()


def _dry_drafts(st: Any, registry: Mapping[str, Any], people: Any, ids: Sequence[str],
                queue_path: Path, history: Queue, *, owners: set[str] | None,
                force: str, environ: Mapping[str, str] | None,
                now: Optional[datetime] = None, proposer: Any = None) -> list[dict[str, Any]]:
    """``dry_drafts`` over ``history``, a private copy of the live queue: each event gets
    what a live cycle puts on it (``_engage``) and the model's pass decides it per person
    (``autopilot_propose``; its decisions kept only in the copy)."""
    from . import autopilot_drafter as ad
    environ = os.environ if environ is None else environ
    events, skipped = discover(st, ids, registry, people)
    directory, addresses_of, domains = _people_maps(people)
    roles = _roles(environ, Path(queue_path).parent)
    queue: Any = _DryQueue(Path(queue_path))
    held: dict[str, Any] = {"learned": _lessons(queue)}
    now = now or _utcnow()
    seen = {str(e.get("object_id")) for e in events}
    out: list[dict[str, Any]] = [
        {"object_id": oid, "why": "no_event", "skipped": dict(skipped)}
        for oid in ids if oid not in seen]
    for event in events:
        _engage(history, event, answer_window_hours())
    if proposer is not None:
        cands = autopilot_offer.candidates(
            st, history, events, registry, people=people, directory=directory,
            addresses_of=addresses_of, roles=roles, now=now, only_owners=None, gate=None)
        proposer.decide(history, cands, registry, autopilot_offer.persons(
            (c.owner for c in cands), addresses_of, roles, directory), now)
    for event in events:
        chosen = {o: d.capability for o, d in autopilot_propose.decided(
            history, str(event.get("event_id"))).items()}
        base = {"object_id": event.get("object_id"), "sender": event.get("sender"),
                "subject": event.get("subject"), "at": event.get("at")}
        if event.get("event_type") == "message.received" and not event.get("cleared"):
            out.append({**base, "why": "participants_not_cleared"})
            continue
        if pay_or_hr(event):
            out.append({**base, "why": "pay_or_hr"})
            continue
        done: set[str] = set()
        live = [ap for ap in registry["autopilots"]
                if ap.get("draft") == "model" and ap["id"] in chosen.values()
                and ap.get("enabled") is not False]
        if not live and force:
            # the model chose no draft (or no model is set): the grade still asks what the
            # draft would have been, marked ``matched: false``
            live = [ap for ap in registry["autopilots"] if ap["id"] == force]
            base["matched"] = False
        elif live:
            base["matched"] = True
        else:
            out.append({**base, "why": "no_workflow_matched" if proposer is not None
                        else "model_pass_off"})
            continue
        before = len(out)
        for ap in live:
            got, why = owners_of(ap["owner"], event, directory=directory,
                                 addresses_of=addresses_of, roles=roles, decided=None)
            got = [o for o in (got or ()) if people.identity_clear(o) and o not in done
                   and (not base["matched"] or chosen.get(o) == ap["id"])
                   and (owners is None or o in owners
                        or o.rsplit(":", 1)[-1].lower() in owners
                        or bool(set(addresses_of.get(o, ())) & owners))]
            if why or not got:
                continue
            prepared = _prepare(st, ap, event, now.date(), domains,
                                float(registry["limits"]["handler_seconds"]))
            for owner in got:
                done.add(owner)
                row = {**base, "owner": owner, "autopilot": ap["id"]}
                if prepared.get("skip") or prepared.get("error"):
                    out.append({**row, "why": prepared.get("skip") or prepared.get("error")})
                    continue
                summary = {"skipped": Counter()}      # a new cycle per draft: never busy
                work, why = _model_draft(queue, held, summary, event, owner,
                                         prepared["work"], people, addresses_of)
                used = None
                if not why:
                    # as the live cycle: the person's memory and template, and the
                    # preferences the model followed recorded as applied
                    work, used = _with_context(_draft_context(queue, held), owner, ap["id"],
                                               work, event)
                    work = {k: v for k, v in work.items() if k != "memory_followed"}
                body = (work.get("draft") or work.get("teams_draft") or {}).get("body") \
                    if not why else None
                card = work.get("your_call") if not why else None
                material = prepared["work"].get("material") or {}
                out.append({**row, "why": why or "", "draft": body, "used": used,
                            "kind": "your_call" if card else "reply" if body else "",
                            **({"ask": card["ask"], "facts": card["facts"],
                                "options": list(card.get("options") or ()),
                                "card": {"material": card["material"],
                                         "event": card["event"]}} if card else {}),
                            "message": str(material.get("text") or event.get("text") or ""),
                            "account": list(material.get("account") or ()),
                            "style": _writing_style(queue, held, owner,
                                                    sorted(addresses_of.get(owner) or ()),
                                                    event, work)})
        if len(out) == before:
            out.append({**base, "why": "no_owner"})
    return out


# The person's memory and matching template for each draft (``operator_api.
# autopilot_context`` registers it: ``operating`` never imports ``operator_api``): a callable
# making a provider with ``for_draft(owner, autopilot, work, event) -> (work, used)``; None:
# drafts take nothing from memory or templates and record nothing.
DRAFT_CONTEXT_FACTORY: Optional[Callable[[], Any]] = None


def _draft_context(queue: Queue, held: dict[str, Any]) -> Any:
    """The queue's draft-context provider, made once an hour (None: off, a replay's own queue, or
    it could not be made). A replay never reads anyone's memory (gate scores)."""
    if "provider" not in held or time.monotonic() - held["made"] > DRAFT_CONTEXT_SECONDS:
        held["provider"], held["made"] = None, time.monotonic()
        if DRAFT_CONTEXT_FACTORY is not None and queue.path.parent.name == "autopilot":
            try:
                held["provider"] = DRAFT_CONTEXT_FACTORY()
            except Exception as error:  # noqa: BLE001 - no context: drafts as before
                print(json.dumps({"autopilot_draft_context": "off",
                                  "reason": type(error).__name__}), file=sys.stderr)
    return held["provider"]


def taker_readdress(queue: Queue, item_id: str, owner: str, people: Any
                    ) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """For ``Queue.take``: a pooled item's message addressed again for the person taking it
    (``_recipients``: the people exclusion, their own addresses, their learned lessons and
    stated copies), as the cycle addresses a person's own item."""
    from .autopilot_engine import _event_body
    item = queue.item(item_id) or {}
    event = _event_body(queue, str(item.get("event_id") or ""))
    learned = _lessons(queue)

    def readdress(prepared: dict[str, Any]) -> dict[str, Any]:
        if prepared.get("kind") == "job":
            return prepared
        return _recipients(prepared, event, owner, people, _recipient_lessons(learned, owner),
                           _stated_cc(learned, owner, event))
    return readdress


def _lessons(queue: Queue) -> Any:
    """The learned lessons for the live queue's owners (``operating.learning``; the live
    queue is ``<state>/autopilot/autopilot.sqlite``, a replay's queue never takes any): the
    ledger in ``PLX_LEARNING_DIR``, else ``<state>/learning``; none when off, absent,
    unreadable or the people exclusion is unavailable."""
    from . import learning
    env = os.environ
    if queue.path.parent.name != "autopilot":
        return learning.Lessons(())     # a replay's own queue: never lessons (gate scores)
    if env.get(learning.DIR_ENV):
        return learning.Lessons.load(Path(env[learning.DIR_ENV]))
    try:
        return learning.Lessons.load(learning.ledger_dir(queue.path.parent.parent, env))
    except Exception:  # noqa: BLE001 - an unreadable ledger: no lessons, the cycle runs
        return learning.Lessons(())


def _drain(st: Any, queue: Queue, people: Any, registry: Mapping[str, Any],
           now: datetime, **scope: Any) -> dict[str, int]:
    """A replay's further cycles until no event waits (each cycle bounded in time); the
    rate limit's hour moves on with each cycle, as it would live. A cycle that moved no
    event on (the model off or failing: the rest wait) ends it, counted
    (``drain_stalled``: the waiting events)."""
    total: Counter = Counter()
    before = None
    for n in range(1, 500):
        left = queue.conn.execute("SELECT COUNT(*) FROM events WHERE state IN ('new', "
                                  "'deferred')").fetchone()[0]
        if not left:
            break
        if left == before:
            total["drain_stalled"] = left
            break
        before = left
        out = run_cycle(st, queue, [], people=people, registry=registry,
                        now=now + timedelta(hours=n), settle_items=False, **scope)
        total.update(out.get("prepared") or {})
        total.update({f"skipped:{k}": v for k, v in (out.get("skipped") or {}).items()})
        if out.get("status") not in ("complete", "partial"):
            break
    return dict(total)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m operating.autopilot")
    p.add_argument("command", choices=("follow", "fast", "replay", "drafts-dry", "assist-drafts",
                                          "supersede", "unsupersede", "needs-backfill"))
    p.add_argument("--state-dir", default=None,
                   help="the served generation's store and <state>/autopilot/ queue")
    p.add_argument("--store", default=None)
    p.add_argument("--queue", default=None)
    p.add_argument("--days", type=float, default=7.0)
    p.add_argument("--until", default=None, help="replay window end (ISO), default now")
    p.add_argument("--layer", default=None, help="replay: also the records this layer owns")
    p.add_argument("--registry", default=None)
    p.add_argument("--ids-file", default=None, help="drafts-dry: record ids, one per line")
    p.add_argument("--owner", action="append", default=None,
                   help="drafts-dry: only this person (mailbox id or address; repeatable)")
    p.add_argument("--force", default=None,
                   help="drafts-dry: the autopilot that drafts what no live rule matched")
    p.add_argument("--capture-state", default=None,
                   help="state dir whose mail capture holds attachment text (read-only)")
    p.add_argument("--apply", action="store_true",
                   help="supersede, unsupersede: change the queue (default: count only)")
    p.add_argument("--serve", action="store_true",
                   help="fast: run continuously (operating.autopilot_fast.serve)")
    a = p.parse_args(argv)
    if a.serve and a.command != "fast":
        p.error("--serve is for fast")
    store_given = a.store
    if a.state_dir:
        state = Path(a.state_dir)
        current = json.loads((state / "projection" / "CURRENT").read_text())
        a.store = a.store or str(state / "projection" / "generations"
                                 / str(current["generation"]) / "store.sqlite")
        a.queue = a.queue or str(state / "autopilot" / QUEUE_FILE)
    if not a.queue or (not a.store and a.command not in ("supersede", "unsupersede")):
        p.error("--state-dir, or --store and --queue, are required")
    if a.command == "fast" and not a.state_dir:
        p.error("fast reads the capture stores of --state-dir")
    if a.command in ("supersede", "unsupersede"):
        # only reply autopilots' notices: an approval, question, task, hold or meeting item
        # is information or a decision elsewhere, never set aside as empty
        replies = [x["id"] for x in load_registry(a.registry)["autopilots"]
                   if x.get("done_when") == "owner_replied"]
        queue = Queue(a.queue)
        try:
            out = queue.supersede_draftless(_iso(_utcnow()), a.apply, replies) \
                if a.command == "supersede" else {"applied": a.apply,
                                                  "items": queue.unsupersede(a.apply)}
        finally:
            queue.close()
        print(json.dumps(out, sort_keys=True))
        return 0
    registry = load_registry(a.registry)
    if a.command == "drafts-dry":
        return _drafts_dry(a, registry)
    if a.command == "assist-drafts":
        # the open-replies list's drafts, kept by message (``reply_drafts``)
        from . import reply_drafts
        return reply_drafts.cli(a, registry)
    if a.command == "fast":
        from . import autopilot_fast
        if a.serve:
            # a consumer that failed waits longer each time before it takes the stores (the
            # path and timer starts cover the wait); SIGTERM still ends it at once
            time.sleep(autopilot_fast.backoff_seconds(Path(a.queue).parent, _utcnow()))
        with autopilot_fast.consumer_lock(Path(a.queue).parent, wait=a.serve) as held:
            if not held:
                # the continuous consumer holds the stores (``fast --serve``): this path or
                # timer start is its backstop and has nothing to do
                print(json.dumps({"schema": SCHEMA, "feed": "fast", "status": "served"}))
                return 0
            if a.serve:
                return _serve_fast(a, registry, store_given)
            return _run(a, registry, Queue(a.queue))
    return _run(a, registry, Queue(a.queue))


def _with_captures(st: Any, a: argparse.Namespace) -> Any:
    """``st`` with the captures' attachment and message text and Mission Control questions
    (the capture stores of ``--capture-state``, else ``--state-dir``)."""
    capture_dir = a.capture_state or a.state_dir
    if capture_dir and (Path(capture_dir) / "mail-capture" / "capture.db").exists():
        from . import autopilot_work as aw
        st.autopilot_capture = aw.CaptureTexts(capture_dir)
    if capture_dir and (Path(capture_dir) / "mc-capture" / "capture.sqlite").exists():
        from . import autopilot_work as aw
        st.autopilot_mc = aw.MCQuestions(capture_dir)
    return st


def _close_captures(st: Any) -> None:
    """Close any capture readers attached to ``st`` so no SQLite FD or WAL read-mark leaks."""
    for attr in ("autopilot_capture", "autopilot_mc"):
        reader = getattr(st, attr, None)
        if reader is not None:
            with contextlib.suppress(Exception):
                reader.close()
            with contextlib.suppress(AttributeError):
                setattr(st, attr, None)


def _drafts_dry(a: argparse.Namespace, registry: Mapping[str, Any]) -> int:
    """``drafts-dry``: one JSON line per draft (``dry_drafts``) for the Email/Teams record
    ids in ``--ids-file`` (one per line); the queue is never opened."""
    from . import proactive_engine as pe
    if not a.ids_file:
        print(json.dumps({"error": "drafts-dry needs --ids-file"}), file=sys.stderr)
        return 2
    ids = [x.strip() for x in Path(a.ids_file).read_text().splitlines() if x.strip()]
    people = pe._people(Path(a.store))
    st = _with_captures(_store(a.store), a)
    try:
        rows = dry_drafts(st, registry, people, ids, Path(a.queue),
                          owners=set(a.owner) if a.owner else None, force=a.force or "")
    finally:
        _close_captures(st)
        st.close()
    for row in rows:
        print(json.dumps(row, ensure_ascii=False, default=str))
    return 0


def _open_run(a: argparse.Namespace, queue: "Queue") -> tuple[Any, Any, Any, Any, Any]:
    """What a start reads before it handles anything: the delta pointer, the people
    exclusion, the served store (with the captures' attachment text and Mission Control
    questions) and the replay gate with Draft; the caller closes the store."""
    from . import proactive_engine as pe
    store = Path(a.store)
    # the delta pointer sits beside the served projection (``host.projection_path``, as the
    # proactive pass reads it), not beside a generation's file
    if a.state_dir:
        from .host import projection_path
        layers_at = projection_path(Path(a.state_dir))
    else:
        layers_at = store
    people = pe._people(store)
    st = _with_captures(_store(a.store), a)
    try:
        if a.command in ("follow", "fast", "needs-backfill"):
            # live: prepared only for a person who switched the workflow's drafts on
            # themselves, or in Draft for them (the owner's own items): ``SwitchGate``.
            # The replay gate decides only what may be performed (``write_state``).
            drafted = draft_owners(load_draft(), _people_maps(people)[0], people)
            from .autopilot_write import AUDIT_FILE   # (imports this module)
            journal = (Path(a.state_dir) / "autopilot-write" / AUDIT_FILE) \
                if a.state_dir else None
            gate = SwitchGate(journal, drafted)
            passed = gate.passed
        else:
            # a replay scores the workflows a role's replay passed, in that role
            # (``gate_from``); a replay never drafts
            gate, passed = gate_from(os.environ, queue.path.parent)
    except BaseException:
        _close_captures(st)
        st.close()
        raise
    return layers_at, people, st, gate, passed


def _fast_off(passed: Mapping[str, Any]) -> dict[str, Any] | None:
    return None if passed else {"schema": SCHEMA, "status": "off",
                                "reason": "nobody_switched_drafts_on"}


class _FastStart:
    """What one ``fast`` start loads (``_open_run``), kept by ``fast --serve`` for many
    cycles until ``stale`` (a new generation is served) or its reload time."""

    def __init__(self, a: argparse.Namespace, registry: Mapping[str, Any], queue: "Queue",
                 generation: Any) -> None:
        self.a, self.registry, self.queue, self.generation = a, registry, queue, generation
        _layers, self.people, self.st, self.gate, self.passed = _open_run(a, queue)

    def stale(self) -> bool:
        if self.generation is None:
            return False
        try:
            return _served_generation(self.a) != self.generation
        except (OSError, ValueError, KeyError, TypeError):
            return False      # CURRENT caught mid-write: read again next cycle

    def run(self, clock: Callable[[], datetime]) -> dict[str, Any]:
        from . import autopilot_fast
        if isinstance(self.gate, SwitchGate):
            self.passed = self.gate.passed     # a switch takes effect without a reload
        off = _fast_off(self.passed)
        if off:
            return off
        summary = autopilot_fast.run(Path(self.a.state_dir), self.st, self.queue, self.people,
                                     self.registry, gate=self.gate, environ=os.environ,
                                     clock=clock)
        summary["workflows_on"] = {"owners": len(self.passed)}
        return summary

    def close(self) -> None:
        _close_captures(self.st)
        self.st.close()


def _served_generation(a: argparse.Namespace) -> Any:
    current = Path(a.state_dir) / "projection" / "CURRENT"
    return json.loads(current.read_text())["generation"]


def _serve_fast(a: argparse.Namespace, registry: Mapping[str, Any],
                store_given: str | None) -> int:
    """``fast --serve``: ``autopilot_fast.serve`` until SIGTERM, reading the served
    generation afresh on each load (unless ``--store`` named one)."""
    import signal
    from . import autopilot_fast
    stopping: list[int] = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopping.append(1))
    queue = Queue(a.queue)

    def load() -> _FastStart:
        b = argparse.Namespace(**vars(a))
        generation = None
        if not store_given:
            generation = _served_generation(a)
            b.store = str(Path(a.state_dir) / "projection" / "generations" / str(generation)
                          / "store.sqlite")
        return _FastStart(b, registry, queue, generation)

    def out(summary: Mapping[str, Any]) -> None:
        print(json.dumps(summary, sort_keys=True, default=str), flush=True)

    # its unit's proactive.env (people exclusion, PLX_AUTOPILOT_OFF) reaches this process only
    # at start: a change ends it before the next cycle and Restart=always reads it afresh
    from integrations.people_exclusion import ENV_FILE as EXCLUSION_FILE
    checks = [("release_moved", autopilot_fast.release_moved(os.environ)),
              ("env_changed", autopilot_fast.env_moved(autopilot_fast.env_file(os.environ)))]
    if os.environ.get(EXCLUSION_FILE):
        checks.append(("exclusion_changed",
                       autopilot_fast.env_moved(Path(os.environ[EXCLUSION_FILE]))))
    qdir = Path(a.queue).parent

    def stop() -> bool:
        if stopping:
            return True
        for reason, moved in checks:
            if moved():
                print(json.dumps({"schema": SCHEMA, "feed": "fast", "status": "restart",
                                  "reason": reason}), flush=True)
                return True
        return False

    def ran(summary: Mapping[str, Any]) -> None:
        autopilot_fast.serve_ok(qdir)
        out(summary)

    try:
        autopilot_fast.serve(Path(a.state_dir), queue, load, environ=os.environ,
                             clock=_utcnow, out=ran, stop=stop)
    except Exception as e:
        autopilot_fast.serve_failed(qdir, e, _utcnow())
        raise
    finally:
        queue.close()
    return 0


def _outcomes_line(a: argparse.Namespace, queue: "Queue", now: datetime) -> dict[str, Any]:
    """Each follow cycle logs what became of the prepared items (counts only,
    ``operating.autopilot_outcomes``); a failure to read them never fails the cycle."""
    from . import autopilot_outcomes as ao
    try:
        decisions = ao.read_decisions(Path(a.state_dir) / ao.DECISIONS_FILE) \
            if a.state_dir else {}
        got = ao.measure(ao.read_items(queue.path), decisions, now)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return {"status": "unreadable", "error": type(exc).__name__}
    got.pop("by_autopilot", None)
    return got


def _run(a: argparse.Namespace, registry: Mapping[str, Any], queue: "Queue") -> int:
    if a.command == "fast":
        from . import autopilot_fast
        state = autopilot_fast.idle(Path(a.state_dir), queue, os.environ)
        if state:
            # nothing stored since the last cycle (its timer's usual start): no store opened
            queue.close()
            print(json.dumps({"schema": SCHEMA, "feed": "fast", "status": state}))
            return 0
    try:
        layers_at, people, st, gate, passed = _open_run(a, queue)
    except BaseException:
        queue.close()
        raise
    try:
        if not passed:                # off until someone switched drafts on (``SwitchGate``)
            print(json.dumps({"schema": SCHEMA, "status": "off",
                              "reason": "nobody_switched_drafts_on" if a.command in
                              ("follow", "fast", "needs-backfill") else "no_workflow_passed_replay"}))
            return 0
        if a.command == "fast":
            from . import autopilot_fast
            summary = autopilot_fast.run(Path(a.state_dir), st, queue, people, registry,
                                         gate=gate, environ=os.environ, clock=_utcnow)
            summary["workflows_on"] = {"owners": len(passed)}
        elif a.command == "needs-backfill":
            summary = backfill_needs(st, queue, people=people, registry=registry, gate=gate,
                                     now=_utcnow(), environ=os.environ,
                                     proposer=autopilot_propose.from_environ(
                                         os.environ, state_dir=a.state_dir))
        elif a.command == "follow":
            now = _utcnow()
            ids, taken, read, batch = follow_ids(st, layers_at, queue, registry, now)
            from . import autopilot_outcomes as ao
            summary = run_cycle(st, queue, ids, people=people, registry=registry, gate=gate,
                                now=now, read_work_log=True, event_queue=True,
                                horizon=now - FOLLOW_HORIZON,
                                decided=ao.read_decisions(Path(a.state_dir) / ao.DECISIONS_FILE)
                                if a.state_dir else None,
                                proposer=autopilot_propose.from_environ(
                                    os.environ, state_dir=a.state_dir))
            summary["read"] = read
            summary["workflows_on"] = {"owners": len(passed),
                                       "workflows": sorted({w for v in passed.values()
                                                            for w in v})}
            if summary["status"] in ("complete", "partial"):
                from .proactive_incremental import generation_digest
                with queue.conn:
                    for layer in taken:   # kept by generation, as ``layer_ids`` reads them
                        queue.conn.execute("INSERT OR IGNORE INTO layers VALUES (?, ?)",
                                           (layer, generation_digest(st.digest)))
                    if read.get("window") is not None:
                        queue.set_meta("follow_stamp", st.digest)
                if batch is not None:   # after the layers are marked: the feed's cursor
                    from operating.pg import change_feed, ontology_reader
                    read["feed"]["committed"] = change_feed.commit_to(
                        ontology_reader.dsn(), batch)
            summary["layers_taken"] = len(taken)
            summary["outcomes"] = _outcomes_line(a, queue, now)
            # the one-time judgement of the items already open, in the service's own
            # environment (12-09: the hand-run command could not reach the store)
            summary["needs_backfill"] = backfill_once(
                st, queue, people=people, registry=registry, gate=gate, now=now,
                environ=os.environ, proposer_of=lambda: autopilot_propose.from_environ(
                    os.environ, state_dir=a.state_dir))
            if summary["needs_backfill"].get("status") == "failed" \
                    and summary["status"] == "complete":
                summary["status"] = "partial"
            # a judgement again asked for by hand (tools/needs_rejudge.py), once, or
            # because a need's source moved or its when passed (``request_moved``)
            try:
                summary["needs_moved"] = request_moved(queue, now)
                summary["needs_rejudge"] = rejudge_requested(
                    st, queue, people=people, registry=registry, gate=gate, now=now,
                    environ=os.environ, proposer_of=lambda: autopilot_propose.from_environ(
                        os.environ, state_dir=a.state_dir))
            except Exception as exc:  # noqa: BLE001 - said in the summary; the cycle stands
                print(f"autopilot: needs re-judge failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                summary["needs_rejudge"] = {"status": "failed",
                                            "error": f"{type(exc).__name__}: {exc}"[:300]}
                if summary["status"] == "complete":
                    summary["status"] = "partial"
        else:
            until = a.until or _iso(datetime.now(timezone.utc))
            since = _iso(_instant(until) - timedelta(days=a.days))
            ids = window_ids(st, registry, since, until)
            proposer = autopilot_propose.from_environ(os.environ, state_dir=a.state_dir)
            summary = run_cycle(st, queue, ids, people=people, registry=registry,
                                now=_instant(until), settle_items=False, gate=gate,
                                proposer=proposer)
            summary["drained"] = _drain(st, queue, people, registry, _instant(until),
                                        gate=gate, proposer=proposer)
            if a.layer:
                with contextlib.closing(sqlite3.connect(f"file:{a.layer}?mode=ro", uri=True)
                                        ) as conn:
                    owned = [r[0] for r in conn.execute("SELECT object_id FROM delta_owned")]
                lst = _store(a.layer)
                try:
                    summary["layer"] = run_cycle(lst, queue, owned, people=people,
                                                 registry=registry, now=_instant(until),
                                                 settle_items=False, gate=gate,
                                                 proposer=proposer)
                    summary["layer"]["drained"] = _drain(lst, queue, people, registry,
                                                         _instant(until), gate=gate,
                                                         proposer=proposer)
                finally:
                    lst.close()
            summary["window"] = [since, until]
        print(json.dumps(summary, indent=1, sort_keys=True, default=str))
    finally:
        _close_captures(st)
        st.close()
        queue.close()
    return 0 if summary.get("status") in ("complete", "partial", "off") else 1


if __name__ == "__main__":
    sys.exit(main())
