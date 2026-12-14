"""Whom an autopilot's work may be offered to for an event, and what the model's pass
(autopilot_propose) is given to decide: the screens no model call passes (the people
exclusion, pay or HR), the business rules, the person's opt-in, a role's replay; and the plumbing
limits a cycle hit (autopilot_limits alarm). Permission and plumbing only: what an event
means and whether it deserves work is the model's (autopilot_propose). Split from
operating.autopilot (module size)."""
from __future__ import annotations

from datetime import datetime
import sqlite3
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import autopilot_handlers, autopilot_propose
from .autopilot_engine import item_roles, pay_or_hr
from .autopilot_handlers import deciders, mc_project
from .autopilot_memory import AGENT_EVENTS, agent_for, agent_mode, agent_people
from .autopilot_queue import Queue, pool_role
from .autopilot_records import _instant


def note_limits(queue: Queue, summary: dict[str, Any], taken: int, most: int,
                 stamp: str) -> None:
    """The plumbing limits this cycle hit, kept for the ``autopilot_limits`` alarm
    (``autopilot_propose.checks``): events left waiting by the hourly cap per person, a feed
    that filled the events-per-cycle limit, a cycle out of time."""
    capped = sum(n for k, n in summary["skipped"].items() if k.endswith(":rate_limited"))
    hit = {"per_owner_per_hour": capped, "max_events_per_cycle": int(taken >= most),
           "cycle_seconds": int(summary.get("status") == "partial")}
    with queue.conn:
        queue.set_meta(autopilot_propose.LIMITS_NOTE, {"at": stamp, "hit": hit})
    summary["limits_hit"] = {k: v for k, v in hit.items() if v}


def screen(event: Mapping[str, Any], people: Any) -> str | None:
    """Why an event is never prepared nor read by any model (the people exclusion over its
    participants; pay or HR matter), or None."""
    if event.get("event_type") == "message.received" and not event.get("cleared") or \
            autopilot_handlers.meeting_cleared(event, people):
        return "participants_not_cleared"
    if pay_or_hr(event):
        return "pay_or_hr"
    return None


def owners_for(st: Any, queue: Queue, ap: Mapping[str, Any], event: Mapping[str, Any], *,
                people: Any, directory: Mapping[str, str],
                addresses_of: Mapping[str, set[str]], roles: Mapping[str, list[str]],
                now: datetime, only_owners: set[str] | None,
                gate: Callable[..., bool] | None
                ) -> tuple[list[str], dict[str, list[str]], str | None, bool]:
    """(owners, pools, why, said): whom an autopilot may prepare an event for, by its owner
    rule, the people exclusion, the assistant's people, a role's replay and the person's
    opt-in (``gate``). ``why``: the counted reason there is nobody (``said``: also the
    event's reason); no owners and no ``why``: not this autopilot's event, said nowhere.
    Whether the event needs the person is the model's (``autopilot_propose``): a group
    message not addressed to them and mail they are only copied on are offered like any
    other (owner 12-09), within their permissions."""
    from . import autopilot as _ap, workflows as wf
    general = agent_mode()
    everyone = general and agent_people() is None
    mine = ap.get("draft") == "agent"
    if mine and not (general and ap["on"] in AGENT_EVENTS) or not mine and ap["on"] in \
            AGENT_EVENTS and everyone:
        # the assistant decides an event of its kinds (``AGENT_ENV`` on) in place of
        # every rule-matched autopilot of that kind; off: only the rules; on for listed
        # people only (``AGENT_PEOPLE_ENV``): each owner gets one or the other below
        return [], {}, None, False
    if ap.get("draft") in ("job", "agent") and queue.path.parent.name != "autopilot" \
            and not ap.get("standing"):
        return [], {}, None, False         # a replay never starts a job session
    role = ap.get("offered_to_role")
    if role and str(event.get("mailbox") or "") not in _ap._role_members(role, roles, directory):
        return [], {}, None, False          # a role's capability, offered to its mailboxes
    decided = None
    if ap["owner"] == "approvers":
        try:
            project = mc_project(str(event.get("audience") or ""))
            decided = deciders(st, directory, min(_instant(event.get("at")) or now, now),
                               project=project) if project else None
        except sqlite3.Error:
            decided = None
    owners, why = _ap.owners_of(ap["owner"], event, directory=directory,
                            addresses_of=addresses_of, roles=roles, decided=decided)
    if why:
        return [], {}, why, True
    # a pooled item's people are each cleared where it is read (``autopilot_reading``)
    pools = {o: sorted(m for m in _ap._role_members(pool_role(o) or "", roles, directory)
                       if people.identity_clear(m)) for o in owners if pool_role(o)}
    owners = [o for o in owners if (pools[o] if o in pools else people.identity_clear(o))]
    if not owners:
        return [], pools, "owner_not_cleared", False
    if general and not everyone and ap["on"] in AGENT_EVENTS:
        owners = [o for o in owners if agent_for(o, addresses_of) == mine]
        if not owners:
            return [], pools, None, False   # the assistant's people / the rules' people
    if only_owners is not None:
        owners = [o for o in owners if o in only_owners
                  or set(pools.get(o, ())) & set(only_owners)]
        if not owners:
            return [], pools, None, False   # another role's work (a role's replay)
    if gate is not None:
        workflow = wf.of_item(ap["id"], event)
        owners = [o for o in owners if any(gate(m, workflow, item_roles(ap))
                                           for m in pools.get(o, [o]))]
        if not owners:
            return [], pools, "workflow_not_passed", False
    return owners, pools, None, False


def candidates(st: Any, queue: Queue, events: Sequence[Mapping[str, Any]],
                registry: Mapping[str, Any], *, people: Any, directory: Mapping[str, str],
                addresses_of: Mapping[str, set[str]], roles: Mapping[str, list[str]],
                now: datetime, only_owners: set[str] | None,
                gate: Callable[..., bool] | None) -> list[Any]:
    """Every (event, person) the model's pass decides, with the capabilities offered: the
    events a screen does not stop (``_screen``: nothing it stops is read by a model), each
    autopilot that routes the event (``autopilot_propose.routes``) and the people
    ``_owners_for`` gives it."""
    out = []
    for event in events:
        if screen(event, people):
            continue
        offered: dict[str, list[str]] = {}
        for ap in registry["autopilots"]:
            if not autopilot_propose.routes(ap, event):
                continue
            owners, _pools, _why, _said = owners_for(
                st, queue, ap, event, people=people, directory=directory,
                addresses_of=addresses_of, roles=roles, now=now, only_owners=only_owners,
                gate=gate)
            for o in owners:
                offered.setdefault(o, []).append(ap["id"])
        out += [autopilot_propose.Candidate(event, o, caps) for o, caps in offered.items()]
    return out


def persons(owners: Iterable[str], addresses_of: Mapping[str, set[str]],
             roles: Mapping[str, list[str]], directory: Mapping[str, str]) -> dict[str, Any]:
    from . import autopilot as _ap
    out = {}
    for o in set(owners):
        role_of = pool_role(o)
        mine = sorted(addresses_of.get(o) or ())
        out[o] = autopilot_propose.Person(
            o, f"the {role_of} role's shared list" if role_of else (mine[0] if mine else o),
            tuple(mine),
            (role_of,) if role_of else tuple(sorted(
                r for r in roles if o in _ap._role_members(r, roles, directory))),
            None)
    return out


def context_reader(st: Any, queue: Queue, people: Any, addresses_of: Mapping[str, set[str]],
                   as_of: Any, domains: Sequence[str]
                   ) -> Callable[[Mapping[str, Any], str], dict[str, Any]]:
    """What both reads of the pass get beside a message (``autopilot_triage.earlier_for``: the
    conversation before it, its full words, its files, the orders it names), read for the
    message's own mailbox; other events: nothing more (their listing is whole)."""
    from .autopilot_triage import earlier_for
    read = earlier_for(st, queue, people, addresses_of, as_of, domains)

    def context(event: Mapping[str, Any], owner: str) -> dict[str, Any]:
        if event.get("event_type") != "message.received":
            return {}
        return read(event, str(event.get("mailbox") or owner))
    return context

