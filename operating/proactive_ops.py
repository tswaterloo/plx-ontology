"""Operations alerts beyond orders and purchasing: work that has stalled (Mission Control
tasks and approvals, Planner tasks), receivables and payables ageing, late or damaged
production, and asks in Teams nobody answered. Set-based over the whole store, run by
``operating.proactive_engine`` beside its other rules (each in its own time window,
``DETECTOR_SECONDS``); every claim cites the values it rests on (a gap with an uncited part
is never raised); a word, a date or a figure that cannot be read leaves the record
``not_evaluated`` by reason, never a clean "nothing wrong". Thresholds are module constants;
no rule names a record, a person, a customer or an item.

* ``mc_task_stuck``: an MC task in one working stage (``ACTIVE_STAGES``; a backlog task is
  parked, never stuck) with no update for ``STUCK_DAYS`` or more (its own ``updated_at``:
  any edit, so a stage change too, moves it).
* ``mc_approval_pending``: an MC approval gate still ``pending`` with no decision recorded,
  requested ``APPROVAL_DAYS`` or more ago. The alert only says it waits: an approval is
  never defaulted, decided or cleared here.
* ``portal_approval_pending``: a served Portal ``PurchaseRequisition`` whose status is
  ``PENDING_APPROVAL`` with no approval date, aged from its ``requested_date`` for
  ``PORTAL_APPROVAL_BUSINESS_DAYS`` business days or more. The approver is not served, so the
  approvals queue shows it as channel ``portal`` waiting on "not recorded". Never decided here.
* ``planner_task_overdue``: a Planner task not completed (no completion time, under 100%)
  past its due time.
* ``aged_balance_worsening``: per BC aged receivable or payable record (one per customer or
  vendor), its latest aged snapshot against the one before (the record's captured versions,
  each its own ``aged_as_of_date``): the past-due amount (periods 1-3) grew by
  ``AGED_WORSEN`` or more and its share of the balance rose. One currency and one period
  length across both snapshots (``Decimal``, never converted); every figure ``finance``.
* ``production_late``: an assembly order or batch open by its own status past the day it is
  scheduled to be made, read from the dates the schema declares (``PRODUCTION_DUE``); none
  declared: ``blocked`` (``due_date_not_served``). Done when any copy of its identity cluster
  is realized or closed; otherwise judged on the copy of the system that keeps production
  (``PRODUCTION_DUE``'s keeper; none: ``status_source_absent``), and a record neither
  scheduled nor edited within ``active_population.ACTIVE_DAYS`` is a stale draft (``historic``).
  Raised only when later than its type usually takes: past the ``LAG_QUANTILE`` of the days
  its recently realized records took after their scheduled day (``LAG_MIN_HISTORY`` or
  more; fewer: ``PRODUCTION_HIGH_DAYS``).
* ``assembly_damage_spike``: per item (the assembly orders' ``makes`` item, its settled
  identity cluster) and unit, the damaged quantity of the last ``SPIKE_DAYS`` against the
  mean of the ``SPIKE_WINDOWS`` windows before, at ``SPIKE_FACTOR`` times or more and on at
  least ``SPIKE_MIN_RECORDS`` entries. A damage entry is dated by its own declared date
  (``DAMAGE_DATE``), else by its assembly order's creation (cited as such).
* ``teams_unanswered_ask``: a Teams chat or channel message that @mentions a person of ours
  and asks (``asks`` over the text the store projects: ``ASK_TEXT``; the body is cited, not
  projected) with no later message from that person in its conversation (a chat, or a
  channel thread) for ``ASK_BUSINESS_DAYS`` business days, sent within ``ASK_WINDOW_DAYS``.
  People first (``people``: ``operating.chunking.permissions.Exclusion``): a message in a unit
  the exclusion does not clear is dropped unread, a conversation where anyone not cleared
  wrote or is addressed is not judged (``not_judged``), and with the guard unavailable the rule is ``blocked``.
  An alert keeps ids and the subject clipped to ``SUBJECT_CHARS`` only, never text of the
  body; it rests on the absence of a reply, so it requires a grant on every audience of the
  conversation (``REQUIRES_GRANT``).

The MC and Planner rules clear the people a record links (``with_person``) and, for Planner,
its assignees, the same way: unavailable guard, ``blocked``; a person not cleared, the
record is not judged (counted only as ``not_judged``, no reason given).

Fixture runs are ``isolated-fixture``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import re
from typing import Any, Callable, Iterable, Mapping, Sequence

from ontology import store as ostore
from ontology.units import unit_token

from . import active_population as active
from .proactive_business import FINANCE, _day, _dec, _one, _text, _tick

MC_STUCK = "mc_task_stuck"
MC_APPROVAL = "mc_approval_pending"
PORTAL_APPROVAL = "portal_approval_pending"
PLANNER = "planner_task_overdue"
AGED = "aged_balance_worsening"
AGED_AR = "aged_receivable_worsening"
AGED_AP = "aged_payable_worsening"
PRODUCTION = "production_late"
DAMAGE = "assembly_damage_spike"
TEAMS = "teams_unanswered_ask"
RULES = (MC_STUCK, MC_APPROVAL, PORTAL_APPROVAL, PLANNER, AGED, PRODUCTION, DAMAGE, TEAMS)
KINDS = (MC_STUCK, MC_APPROVAL, PORTAL_APPROVAL, PLANNER, AGED_AR, AGED_AP, PRODUCTION, DAMAGE,
         TEAMS)

SUBJECT_CHARS = 60
# A record or conversation left unjudged because a person in it is not cleared by the
# people exclusion is counted under this generic reason only: a reason naming people would
# hint that an excluded person is there.
NOT_JUDGED = "not_judged"

# Mission Control (PLX_MC policy.ts: stages; approvals pending, approved or rejected)
MC_TASK = "MCTask"
MC_EVENT = "MCTaskEvent"   # a task's dated history (the latest 25 events each read)
MC_GATE = "MCApproval"
MC_TERMINAL = frozenset({"merged", "verified", "cancelled"})
ACTIVE_STAGES = frozenset({"specced", "approved", "planned", "progress", "qa", "review"})
PARKED_STAGES = frozenset({"backlog"})
STUCK_DAYS = 14
APPROVAL_DAYS = 3
PORTAL_APPROVAL_BUSINESS_DAYS = 3
PORTAL_REQUISITION = "PurchaseRequisition"
# the statuses the Portal's PRStatus enum declares besides the one that waits
REQUISITION_SETTLED = frozenset({"draft", "approved", "rejected", "converted_to_po",
                                 "cancelled", "converted_to_cmr"})
GATE_PENDING = frozenset({"pending"})
GATE_DECIDED = frozenset({"approved", "rejected"})

PLANNER_TASK = "PlannerTask"

AGED_TYPES = {"AgedReceivable": (AGED_AR, ("AgedReceivable.of_customer",
                                          "AgedReceivable.customer_record")),
              "AgedPayable": (AGED_AP, ("AgedPayable.of_supplier",
                                       "AgedPayable.supplier_record"))}
BUCKETS = ("period1_amount", "period2_amount", "period3_amount")
AGED_PROPS = ("balance_due", "current_amount", *BUCKETS, "aged_as_of_date", "period_length",
              "party_number")
AGED_WORSEN = Decimal("0.10")

# Where a production record's due date is read: (type, due property, done-date property or
# None, status property or None, the binding prefix of the copy that keeps its production
# status or None for any copy). Only what the loaded schema declares is read. The due day
# is the day the record is scheduled to be made (FM datescheduled / datesche) and done is
# the day it was realized. FileMaker keeps production: the Portal's app copies mirror its
# stages but lag it (on 2026-11-11, 13 of 15 sampled late alerts read a Portal copy whose
# FM record was realized, rescheduled or deleted; the Portal MO's realized day stops in
# August), so a cluster is judged on its FM copy's status and day, and a cluster with no FM
# copy is not judged (``status_source_absent``). A production task has no planned or due
# day in any source, so it is not judged.
PRODUCTION_DUE = (("AssemblyOrder", "scheduled_date", "realized_date", "status", "portal.fm_"),
                  ("Batch", "scheduled_date", "realized_date", "status", "portal.fm_"))
# FM's own stages (Generated -> Allocated -> Committed -> Realized, + Cancelled) and the
# Portal MO's open words. The MO's RELEASED is left unmapped (not evaluated): thousands of
# MOs scheduled years back hold it with nothing realized, so it does not say open.
PRODUCTION_OPEN = frozenset({"open", "planned", "scheduled", "pending", "in progress",
                             "in_progress", "in_production", "started", "waiting", "on hold",
                             "released to floor", "generated", "allocated", "committed"})
PRODUCTION_DONE = frozenset({"complete", "completed", "realized", "closed", "done",
                             "finished", "cancelled", "canceled", "shipped", "void"})
PRODUCTION_HIGH_DAYS = 7     # the allowed lag while too few records were realized to tell
LAG_QUANTILE = 0.9
LAG_MIN_HISTORY = 20
EDIT_STAMPS = active.EDIT_TIME_PROPS

# the people a task or approval links (cleared against the exclusion)
MC_TASK_PEOPLE = "MCTask.with_person"
MC_APPROVAL_PEOPLE = "MCApproval.with_person"
PLANNER_PEOPLE = "PlannerTask.with_person"

DAMAGE_TYPE = "AssemblyOrderDamage"
DAMAGE_OF = "AssemblyOrderDamage.damage_of"
AO_MAKES = "AssemblyOrder.makes"
DAMAGE_DATE = (("AssemblyOrderDamage", "date_entered"), ("AssemblyOrder", "fm_created_at"))
DAMAGE_VOID = frozenset({"void", "voided", "deleted", "cancelled", "canceled", "rejected"})
SPIKE_DAYS = 30
SPIKE_WINDOWS = 6
SPIKE_FACTOR = Decimal(2)
SPIKE_MIN_RECORDS = 3

TEAMS_TYPES = ("TeamsChatMessage", "TeamsChannelMessage")
ASK_TEXT = ("subject", "body_text", "body_preview")   # read only where declared
ASK_BUSINESS_DAYS = 2
ASK_WINDOW_DAYS = 30
# a question mark, or a request or question opening a sentence
_ASKS = re.compile(
    r"\?|(?:^|[.!\n]\s*)(?:can|could|would|will|do|does|did|is|are|have|has|when|what|"
    r"where|who|why|how|which|please|pls|any update|let me know)\b", re.IGNORECASE)


# --------------------------------------------------------------------------- shared

def _declared(object_type: str, props: Iterable[str | None]) -> tuple[str, ...]:
    """Of ``props``, those the loaded schema declares on ``object_type``."""
    from ontology.schema import load_schema

    spec = load_schema().object_types.get(object_type) or {}
    names = {p.get("name") for p in spec.get("properties", ())}
    return tuple(p for p in props if p and p in names)


def declared_sources() -> dict[str, Any]:
    """Every schema-dependent source these rules read, as the loaded schema declares it."""
    production = tuple(
        (t, due, done if done in _declared(t, [done]) else None,
         status if status in _declared(t, [status]) else None, keeper)
        for t, due, done, status, keeper in PRODUCTION_DUE if _declared(t, [due]))
    return {"production_due": production,
            "damage_date": tuple((t, p) for t, p in DAMAGE_DATE if _declared(t, [p])),
            "ask_text": {t: _declared(t, ASK_TEXT) for t in TEAMS_TYPES}}


def _instant(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        day = _day(text)
        return None if day is None else datetime(day.year, day.month, day.day,
                                                 tzinfo=timezone.utc)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _lag(found: Mapping[str, Any], kept: Sequence[str], due_prop: str,
         done_prop: str | None, as_of: date) -> int | None:
    """Days from the scheduled to the realized day on a record's keeper copy, when it was
    realized by ``as_of`` within the active window (a recent lag of its type)."""
    for record in kept:
        props = found[record]["props"]
        due_row = _one(props.get(due_prop))
        done_row = _one(props.get(done_prop)) if done_prop else None
        due = _day(due_row["value"]) if due_row else None
        done = _day(done_row["value"]) if done_row else None
        if due is not None and done is not None and done <= as_of \
                and (as_of - done).days <= active.ACTIVE_DAYS:
            return max((done - due).days, 0)
    return None


def _percentile(values: Sequence[int], q: float) -> int | None:
    """The ``q`` quantile of ``values`` (nearest rank), None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, -(-int(q * 100) * len(ordered) // 100) - 1))]


def _stated(rows: Sequence[Mapping[str, Any]] | None) -> bool:
    """Whether any of a property's rows holds a value."""
    return any(r.get("value") not in (None, "") for r in rows or ())


def _word(row: Mapping[str, Any] | None) -> str | None:
    text = str(row["value"]).strip().lower() if row and row.get("value") is not None else ""
    return text or None


def _clip(text: Any, n: int = SUBJECT_CHARS) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= n else flat[:n - 1].rstrip() + "…"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _blocked_people(people: Any, result: Callable) -> dict[str, Any] | None:
    if people is None or getattr(people, "unavailable", None):
        cause = getattr(people, "unavailable", None) or "exclusion_not_loaded"
        return result([], status="blocked", reasons=["people_exclusion_unavailable", cause])
    return None


def _person_ids(st: Any, link_types: Sequence[str], settled: Sequence[str] | None
                ) -> dict[str, list[str]]:
    """record -> the Entra object ids of the people it links (every tier: a lead link to an
    excluded person still keeps the record from being judged)."""
    ties = st.links(list(link_types))
    people = st.values(["Person"], ("object_id", "upn"),
                       objects=sorted({l["to_object"] for l in ties}))
    out: dict[str, list[str]] = defaultdict(list)
    for link in ties:
        props = (people.get(link["to_object"]) or {}).get("props") or {}
        row = _one(props.get("object_id")) or _one(props.get("upn"))
        # a person stated by no id is undecidable: "" never clears (``_cleared``)
        out[link["from_object"]].append(str(row["value"]) if row else "")
    return out


def _cleared(people: Any, ids: Iterable[str]) -> bool:
    for value in ids:
        if not value or not people.participant_clear(value):
            return False
    return True


def _audiences(st: Any, ids: Iterable[str]) -> dict[str, str]:
    wanted = sorted(set(ids))
    out: dict[str, str] = {}
    for start in range(0, len(wanted), 500):
        for oid, key in st.conn.execute(
                "SELECT object_id, audience_key FROM objects WHERE object_id IN "
                "(SELECT value FROM json_each(?))", (json.dumps(wanted[start:start + 500]),)):
            out[oid] = key
    return out


def _business_days(start: date, end: date) -> int:
    """Weekdays after ``start`` up to and including ``end``."""
    if end <= start:
        return 0
    days, step = 0, start
    while step < end:
        step += timedelta(days=1)
        days += step.weekday() < 5
    return days


# --------------------------------------------------------------------------- Mission Control

def mc_tasks(st: Any, as_of: date, *, gap: Callable, cites: Callable, result: Callable,
             skips: Callable, people: Any, settled: Sequence[str]) -> dict[str, dict[str, Any]]:
    """``mc_task_stuck``: the tasks in one read (MC tasks carry no due date)."""
    blocked = _blocked_people(people, result)
    if blocked is not None:
        return {MC_STUCK: blocked}
    found = st.values([MC_TASK], ("task_id", "title", "stage", "updated_at"))
    last_event = _last_events(st)
    linked = _person_ids(st, [MC_TASK_PEOPLE], settled)
    audience = _audiences(st, found)
    stuck_skips = skips()
    stuck = []
    counts: Counter = Counter()
    for oid, entry in sorted(found.items()):
        _tick(st)
        props = entry["props"]
        cause = [(oid, "[]")]
        if not people.unit_clear(audience.get(oid, "")) or not _cleared(people, linked[oid]):
            stuck_skips.note(NOT_JUDGED, [oid], cause)
            continue
        stage_row = _one(props.get("stage"))
        stage = _word(stage_row)
        if stage is None or stage not in MC_TERMINAL | ACTIVE_STAGES | PARKED_STAGES:
            stuck_skips.note("stage_missing" if stage is None else "stage_unmapped", [oid],
                             cause)
            continue
        if stage in MC_TERMINAL:
            counts["closed"] += 1
            continue
        counts["open"] += 1
        ident = str((_one(props.get("task_id")) or {}).get("value") or "").strip()
        title = _clip((_one(props.get("title")) or {}).get("value"))
        name = (ident + (f" ({title})" if title else "")) if ident else (title or "untitled")
        extra = cites([*props.get("task_id", ()), *props.get("title", ())])
        # stuck: a working stage with no update for STUCK_DAYS
        if stage in PARKED_STAGES:
            counts["parked"] += 1
            continue
        moved_row = _one(props.get("updated_at"))
        moved = _instant(moved_row["value"]) if moved_row else None
        if moved is None and not props.get("updated_at") and ident:
            # MC's task reads send no updatedAt (schema note, live 11-12): the task's own
            # history (its newest captured event, mc_get_task's latest 25) dates its last
            # change; an unreadable updatedAt stays unknown, never replaced
            event_row = last_event.get(ident)
            if event_row is not None:
                moved_row, moved = event_row, _instant(event_row["value"])
                cause = [*cause, (event_row.get("object_id") or oid, "[]")]
        if moved is None:
            stuck_skips.note("updated_at_unknown", [oid], cause)
            continue
        idle = (as_of - moved.date()).days
        if idle < STUCK_DAYS:
            continue
        counts["stuck"] += 1
        stage_label = str(stage).replace("_", " ").strip()
        stuck.append(gap(
            MC_STUCK, MC_STUCK, oid, MC_TASK, stage,
            summary=f"Mission Control task {name} has sat in stage {stage_label} with no update "
                    f"for {_plural(idle, 'day')} (last {moved.date().isoformat()})",
            missing="Is it blocked, waiting on someone, or no longer needed?",
            why=f"The task is in a working stage and its last update is {STUCK_DAYS} or more "
                "days old (stage and update time cited).",
            priority="high" if idle >= 2 * STUCK_DAYS else "medium",
            about=(MC_TASK, "stage"), groups=[cites([stage_row]), cites([moved_row])],
            extra=extra, event={"days": idle, "stage": stage}))
    stuck_out = result(stuck, not_evaluated=stuck_skips)
    stuck_out["checked"] = len(found)   # every task read was judged or left unjudged
    stuck_out["counts"] = {k: counts.get(k, 0) for k in ("open", "closed", "parked", "stuck")}
    return {MC_STUCK: stuck_out}


def _last_events(st: Any) -> dict[str, dict[str, Any]]:
    """task id -> the ``at`` row of its newest captured MC event (``MCTaskEvent``), for a
    task whose events all state one readable task id; a time that cannot be read is no
    event (never the newest)."""
    newest: dict[str, tuple[datetime, dict[str, Any]]] = {}
    for oid, entry in st.values([MC_EVENT], ("task_id", "at")).items():
        _tick(st)
        task_row = _one(entry["props"].get("task_id"))
        at_row = _one(entry["props"].get("at"))
        task = str((task_row or {}).get("value") or "").strip()
        moment = _instant(at_row["value"]) if at_row else None
        if not task or moment is None:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if task not in newest or moment > newest[task][0]:
            newest[task] = (moment, {**at_row, "object_id": at_row.get("object_id") or oid})
    return {task: row for task, (_m, row) in newest.items()}


def mc_approval_pending(st: Any, as_of: date, *, gap: Callable, cites: Callable,
                        result: Callable, skips: Callable, people: Any,
                        settled: Sequence[str]) -> dict[str, Any]:
    blocked = _blocked_people(people, result)
    if blocked is not None:
        return blocked
    found = st.values([MC_GATE], ("gate_id", "task_id", "status", "requested_at",
                                  "decided_at"))
    linked = _person_ids(st, [MC_APPROVAL_PEOPLE], settled)
    audience = _audiences(st, found)
    skipped = skips()
    gaps = []
    counts: Counter = Counter()
    for oid, entry in sorted(found.items()):
        _tick(st)
        props = entry["props"]
        cause = [(oid, "[]")]
        if not people.unit_clear(audience.get(oid, "")) or not _cleared(people, linked[oid]):
            skipped.note(NOT_JUDGED, [oid], cause)
            continue
        status_row = _one(props.get("status"))
        status = _word(status_row)
        if status in GATE_DECIDED:
            counts["decided"] += 1
            continue
        if status not in GATE_PENDING:
            skipped.note("status_missing" if status is None else "status_unmapped", [oid],
                         cause)
            continue
        if any(r.get("value") not in (None, "") for r in props.get("decided_at", ())):
            skipped.note("pending_but_decided", [oid], cause)   # sources disagree: unjudged
            continue
        asked_row = _one(props.get("requested_at"))
        asked = _instant(asked_row["value"]) if asked_row else None
        if asked is None:
            skipped.note("requested_at_unknown", [oid], cause)
            continue
        counts["pending"] += 1
        days = (as_of - asked.date()).days
        if days < APPROVAL_DAYS:
            continue
        counts["waiting"] += 1
        gate = str((_one(props.get("gate_id")) or {}).get("value") or "").strip()
        task = str((_one(props.get("task_id")) or {}).get("value") or "").strip()
        gaps.append(gap(
            MC_APPROVAL, MC_APPROVAL, oid, MC_GATE, "pending",
            summary=f"Approval {gate or 'gate'}" + (f" on task {task}" if task else "")
                    + f" has waited {_plural(days, 'day')} for a decision (requested "
                    f"{asked.date().isoformat()})",
            missing="Who decides this approval, and when? (it is never decided for them)",
            why=f"The gate's own status is pending, no decision is recorded, and it was "
                f"requested {APPROVAL_DAYS} or more days ago (status and request time cited).",
            priority="high" if days >= 2 * APPROVAL_DAYS else "medium",
            about=(MC_GATE, "status"), groups=[cites([status_row]), cites([asked_row])],
            extra=cites([*props.get("gate_id", ()), *props.get("task_id", ())]),
            event={"days": days}))
    out = result(gaps, not_evaluated=skipped)
    out["checked"] = len(found)   # every gate read was judged or left unjudged
    out["counts"] = {k: counts.get(k, 0) for k in ("pending", "waiting", "decided")}
    return out


def portal_approval_pending(st: Any, as_of: date, *, gap: Callable, cites: Callable,
                            result: Callable, skips: Callable, people: Any,
                            settled: Sequence[str]) -> dict[str, Any]:
    """Portal requisitions waiting for an approval, aged in business days from the date
    they were requested (module doc). The requisition's approver is not served."""
    blocked = _blocked_people(people, result)
    if blocked is not None:
        return blocked
    found = st.values([PORTAL_REQUISITION], ("pr_number", "status", "requested_date",
                                             "approved_date"))
    audience = _audiences(st, found)
    skipped = skips()
    gaps = []
    counts: Counter = Counter()
    for oid, entry in sorted(found.items()):
        _tick(st)
        props = entry["props"]
        cause = [(oid, "[]")]
        if not people.unit_clear(audience.get(oid, "")):
            skipped.note(NOT_JUDGED, [oid], cause)
            continue
        status_row = _one(props.get("status"))
        status = _word(status_row)
        if status in REQUISITION_SETTLED:
            counts["decided"] += 1
            continue
        if status != "pending_approval":
            skipped.note("status_missing" if status is None else "status_unmapped", [oid],
                         cause)
            continue
        if _stated(props.get("approved_date")):
            skipped.note("pending_but_decided", [oid], cause)   # sources disagree: unjudged
            continue
        asked_row = _one(props.get("requested_date"))
        asked = _day(asked_row["value"]) if asked_row else None
        if asked is None:
            skipped.note("requested_date_unknown", [oid], cause)
            continue
        counts["pending"] += 1
        days = _business_days(asked, as_of)
        if days < PORTAL_APPROVAL_BUSINESS_DAYS:
            continue
        counts["waiting"] += 1
        number = str((_one(props.get("pr_number")) or {}).get("value") or "").strip()
        gaps.append(gap(
            PORTAL_APPROVAL, PORTAL_APPROVAL, oid, PORTAL_REQUISITION, "pending",
            summary=f"Requisition {number or 'record'} has waited "
                    f"{_plural(days, 'business day')} for approval (requested "
                    f"{asked.isoformat()})",
            missing="Who approves this requisition, and when? (never approved for them; the "
                    "approver is not recorded)",
            why=f"The requisition's own status is pending approval, no approval date is "
                f"recorded, and it was requested {PORTAL_APPROVAL_BUSINESS_DAYS} or more "
                f"business days ago (status and request date cited).",
            priority="high" if days >= 2 * PORTAL_APPROVAL_BUSINESS_DAYS else "medium",
            about=(PORTAL_REQUISITION, "status"),
            groups=[cites([status_row]), cites([asked_row])],
            extra=cites(list(props.get("pr_number", ()))),
            event={"days": days, "channel": "portal", "waiting_on": [],
                   "family": "requisition", "asked_on": asked.isoformat()}))
    out = result(gaps, not_evaluated=skipped)
    out["checked"] = len(found)   # every requisition read was judged or left unjudged
    out["counts"] = {k: counts.get(k, 0) for k in ("pending", "waiting", "decided")}
    return out


# --------------------------------------------------------------------------- Planner

PLAN_ACTIVE_DAYS = 30   # a plan none of whose tasks was created or completed this long is dormant


def _active_plans(found: Mapping[str, Mapping[str, Any]], as_of: date) -> set[str]:
    """The plans a task of which was created or completed in the ``PLAN_ACTIVE_DAYS``
    before the run's day (dates after it unseen)."""
    since = as_of - timedelta(days=PLAN_ACTIVE_DAYS)
    out: set[str] = set()
    for entry in found.values():
        props = entry["props"]
        plan = (_one(props.get("plan_id")) or {}).get("value")
        if plan in (None, "") or plan in out:
            continue
        for prop in ("created_at", "completed_at"):
            moment = _instant((_one(props.get(prop)) or {}).get("value"))
            if moment is not None and since <= moment.date() <= as_of:
                out.add(plan)
                break
    return out


def _assignee_ids(raw: Any) -> list[str] | None:
    """The assignees' ids a Planner task states (a list or a map keyed by id); None when the
    value cannot be read (never cleared)."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [str(k) for k in value]
    if isinstance(value, list):
        out = []
        for item in value:
            ident = item.get("id") or item.get("user_id") if isinstance(item, Mapping) \
                else item
            if not isinstance(ident, str) or not ident:
                return None
            out.append(ident)
        return out
    return None


def planner_task_overdue(st: Any, as_of: date, *, gap: Callable, cites: Callable,
                         result: Callable, skips: Callable, people: Any,
                         settled: Sequence[str]) -> dict[str, Any]:
    blocked = _blocked_people(people, result)
    if blocked is not None:
        return blocked
    found = st.values([PLANNER_TASK], ("title", "plan_title", "due_at", "completed_at",
                                       "percent_complete", "assignees", "created_at",
                                       "plan_id"))
    active = _active_plans(found, as_of)
    linked = _person_ids(st, [PLANNER_PEOPLE], settled)
    audience = _audiences(st, found)
    skipped = skips()
    gaps = []
    counts: Counter = Counter()
    for oid, entry in sorted(found.items()):
        _tick(st)
        props = entry["props"]
        cause = [(oid, "[]")]
        assignees = [] if not props.get("assignees") else \
            _assignee_ids((_one(props["assignees"]) or {}).get("value", "\0"))
        if assignees is None or not people.unit_clear(audience.get(oid, "")) \
                or not _cleared(people, [*linked[oid], *assignees]):
            skipped.note(NOT_JUDGED, [oid], cause)
            continue
        # judged as the run's day saw it: a task created later did not exist, a completion
        # dated later had not happened (its progress, read now, is then not that day's)
        created = _instant((_one(props.get("created_at")) or {}).get("value"))
        if created is not None and created.date() > as_of:
            counts["not_yet_created"] += 1
            continue
        done = [r.get("value") for r in props.get("completed_at", ())
                if r.get("value") not in (None, "")]
        done_at = [_instant(v) for v in done]
        if done and not any(d is not None and d.date() > as_of for d in done_at):
            counts["completed"] += 1
            continue
        pct_row = None if done else _one(props.get("percent_complete"))
        pct = _dec(pct_row["value"]) if pct_row else None
        if not done and props.get("percent_complete") and pct is None:
            skipped.note("percent_unreadable", [oid], cause)
            continue
        if pct is not None and pct >= 100:
            counts["completed"] += 1
            continue
        if not any(str(r.get("value") or "").strip() for r in props.get("due_at", ())):
            counts["undated"] += 1      # no due date, or Planner's empty one (a null cell)
            continue
        due_row = _one(props.get("due_at"))
        if due_row is None:
            skipped.note("due_date_ambiguous", [oid], cause)
            continue
        due = _instant(due_row["value"])
        if due is None:
            skipped.note("due_date_unreadable", [oid], cause)
            continue
        counts["open"] += 1
        if due.date() >= as_of:
            continue
        days = (as_of - due.date()).days
        plan = (_one(props.get("plan_id")) or {}).get("value")
        if plan not in active:
            # nobody created or completed a task of its plan lately: a plan left behind,
            # whose open tasks no one works (1 of 270 such alerts was ever completed)
            counts["dormant_plan"] += 1
            continue
        counts["overdue"] += 1
        title = _clip((_one(props.get("title")) or {}).get("value")) or "untitled"
        plan = _clip((_one(props.get("plan_title")) or {}).get("value"), 40)
        gaps.append(gap(
            PLANNER, PLANNER, oid, PLANNER_TASK, "overdue",
            summary=f"Planner task {title}" + (f" in {plan}" if plan else "")
                    + f" is {_plural(days, 'day')} past due ({due.date().isoformat()})",
            missing="Is the task still needed, and when will it be done?",
            why="The task has no completion recorded and its due date has passed (due date "
                "and progress cited).",
            priority="high" if days >= 7 else "medium",
            about=(PLANNER_TASK, "due_at"),
            groups=[cites([due_row]), *([cites([pct_row])] if pct_row else [])],
            extra=cites([*props.get("title", ()), *props.get("plan_title", ())]),
            event={"days": days}))
    out = result(gaps, not_evaluated=skipped)
    out["checked"] = len(found)   # every task read was judged or left unjudged
    out["counts"] = {k: counts.get(k, 0) for k in ("open", "overdue", "completed", "undated",
                                                  "not_yet_created", "dormant_plan")}
    return out


# --------------------------------------------------------------------------- aged balances

def _all_versions(st: Any, ids: Sequence[str], props: Sequence[str]) -> list[dict]:
    """Every captured version's values (current and superseded) of ``props``."""
    out: list[dict] = []
    wanted = sorted(set(ids))
    for start in range(0, len(wanted), 500):
        for row in st.conn.execute(
                "SELECT object_id, property, value, l1_handle, markings, currency, "
                "recorded_at FROM object_values WHERE object_id IN (SELECT value FROM "
                "json_each(?)) AND property IN (SELECT value FROM json_each(?))",
                (json.dumps(wanted[start:start + 500]), json.dumps(list(props)))):
            out.append(dict(row))
    return out


def aged_balance_worsening(st: Any, as_of: date, *, gap: Callable, cites: Callable,
                           result: Callable, skips: Callable, settled: Sequence[str]
                           ) -> dict[str, Any]:
    from .proactive_engine_cards import currency_word

    skipped = skips()
    gaps = []
    counts: Counter = Counter()
    for object_type, (kind, party_links) in AGED_TYPES.items():
        _tick(st)
        ids = [r[0] for r in st.conn.execute(
            "SELECT o.object_id FROM objects o WHERE o.object_type = ? AND NOT "
            + ostore.removed_at_sql("o.object_id") + " ORDER BY o.object_id", (object_type,))]
        rows = _all_versions(st, ids, AGED_PROPS)
        party_type = "Customer" if object_type == "AgedReceivable" else "Supplier"
        ties: dict[str, dict] = {}
        for link in st.links(list(party_links), settled):
            ties.setdefault(link["from_object"], link)
        names = st.values([party_type], ("name",),
                          objects=sorted({l["to_object"] for l in ties.values()}))
        # object -> version handle -> property -> rows
        snaps: dict[str, dict[str, dict[str, list]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(list)))
        for row in rows:
            snaps[row["object_id"]][row["l1_handle"]][row["property"]].append(row)
        for oid in ids:
            _tick(st)
            cause = [(oid, FINANCE)]
            counts["records"] += 1
            # one snapshot per aged-as-of date; two versions of one date stating
            # different figures leave it undecided
            by_day: dict[date, tuple] = {}
            broken = None
            for handle, props in snaps.get(oid, {}).items():
                when = _one(props.get("aged_as_of_date"))
                day = _day(when["value"]) if when else None
                if day is None or day > as_of:
                    continue
                figures: dict[str, Decimal] = {}
                money_rows = []
                codes = set()
                for prop in ("balance_due", *BUCKETS):
                    row = _one(props.get(prop))
                    value = _dec(row["value"]) if row else None
                    if value is None:
                        broken = broken or "figure_unreadable"
                        break
                    figures[prop] = value
                    money_rows.append(row)
                    codes.add(currency_word(row["currency"]) if row.get("currency") else None)
                else:
                    if len(codes) != 1 or None in codes:
                        broken = broken or "currency_unknown"
                        continue
                    length = _word(_one(props.get("period_length")))
                    snap = (figures, codes.pop(), length, [*money_rows, when])
                    held = by_day.get(day)
                    if held is not None and held[0] != figures:
                        broken = broken or "snapshot_ambiguous"
                    by_day[day] = snap
            if broken:
                skipped.note(broken, [oid], cause)
                continue
            if len(by_day) < 2:
                counts["no_history"] += 1
                continue
            (prev_day, prev), (now_day, now) = sorted(by_day.items())[-2:]
            if prev[1] != now[1] or prev[2] != now[2]:
                skipped.note("currency_changed" if prev[1] != now[1] else "period_changed",
                             [oid], cause)
                continue
            counts["evaluated"] += 1
            due_then = sum((prev[0][b] for b in BUCKETS), Decimal(0))
            due_now = sum((now[0][b] for b in BUCKETS), Decimal(0))
            if due_now <= due_then or due_now <= 0:
                continue
            if due_then > 0 and (due_now - due_then) / due_then < AGED_WORSEN:
                continue

            def share(due: Decimal, snap: tuple) -> Decimal | None:
                total = snap[0]["balance_due"]
                return (due / total * 100).quantize(Decimal("1")) if total > 0 else None
            then_pct, now_pct = share(due_then, prev), share(due_now, now)
            if now_pct is None or (then_pct is not None and now_pct <= then_pct):
                continue   # more past due only because more is owed: not worsening
            counts["worsening"] += 1
            currency = now[1]
            tie = ties.get(oid)
            name_row = _one(((names.get(tie["to_object"]) or {}).get("props") or {})
                            .get("name")) if tie else None
            party_rows = [name_row] if name_row else list(
                (snaps[oid].get(now[3][0]["l1_handle"]) or {}).get("party_number", ()))
            who = _clip(name_row["value"] if name_row else
                        (_one(party_rows) or {}).get("value"), 60)
            side = "receivable" if kind == AGED_AR else "payable"
            oldest = now[0][BUCKETS[-1]]
            made = gap(
                kind, AGED, oid, object_type, "worsening",
                summary=f"Aged {side} worsening" + (f" ({who})" if who else "")
                        + f": {_text(due_now)} {currency} past due on {now_day.isoformat()}, "
                        f"{_text(due_then)} {currency} on {prev_day.isoformat()} "
                        f"({then_pct if then_pct is not None else 0}% to {now_pct}% of the "
                        f"balance; oldest bucket {_text(oldest)} {currency})",
                missing=("Why is more of this customer's balance overdue, and is a payment "
                         "or a dispute pending?") if kind == AGED_AR else
                        ("Why are more of this vendor's bills overdue, and is a payment run "
                         "or a dispute holding them?"),
                why=f"The past-due buckets of the latest aged snapshot exceed the previous "
                    f"one's by {int(AGED_WORSEN * 100)}% or more and their share of the "
                    "balance rose (both snapshots' figures cited, one currency).",
                priority="high" if then_pct is not None and now_pct - then_pct >= 20
                or oldest > prev[0][BUCKETS[-1]] else "medium",
                about=(object_type, "balance_due"),
                groups=[cites(now[3], FINANCE), cites(prev[3], FINANCE)],
                extra=cites(party_rows, *((tie["markings"],) if tie and name_row else ()),
                            FINANCE),
                event={"side": side, "past_due": _text(due_now),
                       "past_due_before": _text(due_then), "currency": currency,
                       "as_of": now_day.isoformat(), "before": prev_day.isoformat(),
                       "share_pct": str(now_pct)})
            gaps.append(made)
    out = result(gaps, not_evaluated=skipped)
    out["counts"] = {k: counts.get(k, 0) for k in ("records", "evaluated", "no_history",
                                                   "worsening")}
    return out


# --------------------------------------------------------------------------- production

BATCH_SLOT_LINKS = ("BatchSchedule.for_batch", "BatchSchedule.for_batch_record")
BATCH_SLOT_START = "BatchSchedule.starts"
BATCH_SLOT_VOID = frozenset({"cancelled", "canceled", "void", "voided", "deleted"})


def _batch_schedule_starts(st: Any, settled: Sequence[str],
                           root: Mapping[str, str]) -> dict[str, tuple[date, dict[str, Any]]]:
    """Batch cluster root -> (latest BatchSchedule.starts day, cite row) from non-cancelled
    BatchSchedule slots linked to any member of the batch cluster. Counts rescheduled
    batches from their latest schedule slot instead of their original due date."""
    try:
        slot_links = st.links(list(BATCH_SLOT_LINKS), settled)
    except Exception:  # noqa: BLE001 - minimal test store without schedule links
        return {}
    if not slot_links:
        return {}
    slot_ids = sorted({l["from_object"] for l in slot_links})
    slot_meta = st.values(["BatchSchedule"], ("status",), objects=slot_ids)
    active_slots = {
        sid for sid in slot_ids
        if _word(_one((slot_meta.get(sid) or {}).get("props", {}).get("status")))
        not in BATCH_SLOT_VOID
    }
    if not active_slots:
        return {}
    try:
        rows = st.conn.execute(
            "SELECT eo.object_id, e.time, e.l1_handle, e.markings FROM events e "
            "JOIN event_objects eo ON eo.event_id = e.event_id "
            "WHERE e.event_type = ? AND e.superseded_at IS NULL",
            (BATCH_SLOT_START,),
        )
    except Exception:  # noqa: BLE001 - store without events table
        return {}
    slot_day: dict[str, tuple[date, dict[str, Any]]] = {}
    for sid, tm, handle, marks in rows:
        if sid not in active_slots:
            continue
        d = _day(tm)
        if d is None:
            continue
        prev = slot_day.get(sid)
        if prev is None or d > prev[0]:
            slot_day[sid] = (d, {"value": d.isoformat(), "l1_handle": handle,
                                 "object_id": sid, "markings": str(marks or "[]")})
    starts: dict[str, tuple[date, dict[str, Any]]] = {}
    for link in slot_links:
        got = slot_day.get(link["from_object"])
        if got is None:
            continue
        top = root.get(link["to_object"], link["to_object"])
        prev = starts.get(top)
        if prev is None or got[0] > prev[0]:
            starts[top] = got
    return starts


def production_late(st: Any, as_of: date, *, gap: Callable, cites: Callable,
                    result: Callable, skips: Callable, settled: Sequence[str],
                    sources: Sequence[tuple] | None = None) -> dict[str, Any]:
    from . import po_status

    sources = tuple(declared_sources()["production_due"] if sources is None else sources)
    if not sources:
        return result([], status="blocked", reasons=["due_date_not_served"])
    skipped = skips()
    gaps = []
    counts: Counter = Counter()
    for object_type, due_prop, done_prop, status_prop, keeper in sources:
        _tick(st)
        props_wanted = [p for p in (due_prop, done_prop, status_prop, *EDIT_STAMPS) if p]
        found = st.values([object_type], props_wanted)
        pairs = [(l["from_object"], l["to_object"])
                 for l in st.links([f"{object_type}.same_record_as"], settled)
                 if l["from_object"] in found and l["to_object"] in found]
        root = po_status.clusters(pairs, found)
        members: dict[str, list[str]] = defaultdict(list)
        for oid in sorted(found):
            members[root.get(oid, oid)].append(oid)
        batch_slots = (_batch_schedule_starts(st, settled, root)
                       if object_type == "Batch" else {})
        late: list[tuple] = []
        lags: list[int] = []   # days from scheduled to realized, this type's recent records
        for _top, group in sorted(members.items()):
            _tick(st)
            kept = [m for m in group
                    if keeper is None or (po_status.binding_of(m) or "").startswith(keeper)]
            lag = _lag(found, kept, due_prop, done_prop, as_of)
            if lag is not None:
                lags.append(lag)
            # done when any copy says so: a lagging copy never reopens a realized record
            if any(_stated(found[m]["props"].get(done_prop)) for m in group if done_prop) \
                    or any(_word(r) in PRODUCTION_DONE for m in group if status_prop
                           for r in found[m]["props"].get(status_prop, ())):
                counts["done"] += 1
                continue
            if not kept:
                skipped.note("status_source_absent", [min(group)], [(min(group), "[]")])
                continue
            record = min(kept)
            props = found[record]["props"]
            cause = [(record, "[]")]
            due_row = _one(props.get(due_prop))
            due = _day(due_row["value"]) if due_row else None
            if due is None:
                if _stated(props.get(due_prop)):
                    skipped.note("due_date_unreadable", [record], cause)
                elif props.get(due_prop):
                    # the field is there and empty (FM: 97 assembly orders and 12 batches on
                    # 2026-11-17): no date set, which a person can enter, never "unreadable"
                    skipped.note("no_scheduled_date", [record], cause)
                else:
                    counts["undated"] += 1
                continue
            # If a Batch has a later BatchSchedule.starts slot, it was rescheduled: count
            # lateness from its latest schedule slot rather than its original due date.
            slot = batch_slots.get(_top)
            if slot is not None and slot[0] > due:
                due, due_row = slot
                counts["rescheduled"] += 1
            status_row = _one(props.get(status_prop)) if status_prop else None
            status = _word(status_row)
            if status_prop:
                if status not in PRODUCTION_OPEN:
                    skipped.note("status_missing" if status is None else "status_unmapped",
                                 [record], cause)
                    continue
            elif not done_prop:
                skipped.note("completion_not_served", [record], cause)
                continue
            counts["open"] += 1
            if due >= as_of:
                continue
            # the one active-population rule: open on paper but neither scheduled nor
            # edited within its window is a stale draft, counted, never current work
            edits = [active.day_of(r) for p in EDIT_STAMPS for r in props.get(p, ())]
            if active.inactive_reason("open", as_of=as_of, dates=[due, *edits]) \
                    == active.HISTORIC:
                counts["historic"] += 1
                continue
            late.append((record, due, status, due_row, status_row))
        # late means later than this type's records are usually realized after their
        # scheduled day: past the 90th percentile of its recent lags (on 2026-11-11 the
        # median assembly order was realized 5 days after its scheduled day, so a record
        # 2 days past it is on time); too few realized to tell: ``PRODUCTION_HIGH_DAYS``
        allowed = _percentile(lags, LAG_QUANTILE) if len(lags) >= LAG_MIN_HISTORY else None
        allowed = PRODUCTION_HIGH_DAYS if allowed is None else max(allowed, 1)
        type_words = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(object_type)).lower()
        type_title = type_words[:1].upper() + type_words[1:]
        for record, due, status, due_row, status_row in late:
            days = (as_of - due).days
            if days <= allowed:
                counts["within_usual_lag"] += 1
                continue
            counts["late"] += 1
            gaps.append(gap(
                PRODUCTION, PRODUCTION, record, object_type, due_prop,
                summary=f"{type_title} is {_plural(days, 'day')} past its due date "
                        f"{due.isoformat()}" + (f" (status {status})" if status else "")
                        + f"; {type_words} records are usually realized within "
                          f"{_plural(allowed, 'day')} of it",
                missing="When will it be finished, and which customer orders wait on it?",
                why="The record is open by its own status (or no completion is recorded) and "
                    "its due date passed longer ago than this kind of record usually takes "
                    "(due date and status cited).",
                priority="high" if days >= 2 * allowed else "medium",
                about=(object_type, due_prop),
                groups=[cites([due_row]), *([cites([status_row])] if status_row else [])],
                event={"days": days, "usual_lag_days": allowed}))
    out = result(gaps, not_evaluated=skipped)
    out["counts"] = {k: counts.get(k, 0) for k in ("open", "late", "done", "undated",
                                                      "historic", "within_usual_lag")}
    return out


def assembly_damage_spike(st: Any, as_of: date, *, gap: Callable, cites: Callable,
                          result: Callable, skips: Callable, settled: Sequence[str],
                          dates: Sequence[tuple[str, str]] | None = None) -> dict[str, Any]:
    from .proactive_business import _item_clusters

    dates = tuple(declared_sources()["damage_date"] if dates is None else dates)
    own = [p for t, p in dates if t == DAMAGE_TYPE]
    via = [p for t, p in dates if t == "AssemblyOrder"]
    if not dates:
        return result([], status="blocked", reasons=["damage_date_not_served"])
    skipped = skips()
    found = st.values([DAMAGE_TYPE], ("damaged_quantity", "status", *own))
    of_order = {l["from_object"]: l for l in st.links([DAMAGE_OF], settled)}
    orders = st.values(["AssemblyOrder"], via,
                       objects=sorted({l["to_object"] for l in of_order.values()})) \
        if via else {}
    makes = {l["from_object"]: l for l in st.links([AO_MAKES], settled)}
    item_root = _item_clusters(st, settled)
    start = as_of - timedelta(days=SPIKE_DAYS * (SPIKE_WINDOWS + 1))
    # (item, unit) -> window index (0: the recent one) -> [(qty, groups, damage id)]
    series: dict[tuple, dict[int, list]] = defaultdict(lambda: defaultdict(list))
    counts: Counter = Counter()
    for oid, entry in sorted(found.items()):
        _tick(st)
        props = entry["props"]
        cause = [(oid, "[]")]
        if _word(_one(props.get("status"))) in DAMAGE_VOID:
            counts["void"] += 1
            continue
        tie = of_order.get(oid)
        made = makes.get(tie["to_object"]) if tie else None
        if made is None:
            skipped.note("item_unknown", [oid], cause)
            continue
        when, basis = None, None
        for prop in own:
            when = _one(props.get(prop))
            if when is not None:
                basis = "damage"
                break
        if when is None:
            for prop in via:
                when = _one(((orders.get(tie["to_object"]) or {}).get("props") or {})
                            .get(prop))
                if when is not None:
                    basis = "assembly_order"
                    break
        moment = _instant(when["value"]) if when else None
        if moment is None:
            skipped.note("date_unknown", [oid], cause)
            continue
        day = moment.date()
        if day <= start or day > as_of:
            continue
        qty_row = _one(props.get("damaged_quantity"))
        qty = _dec(qty_row["value"]) if qty_row else None
        unit = unit_token(qty_row.get("unit")) if qty_row else None
        if qty is None or qty < 0:
            skipped.note("quantity_unknown", [oid], cause)
            continue
        if not unit:
            skipped.note("unit_not_stated", [oid], cause)
            continue
        counts["dated"] += 1
        window = (as_of - day).days // SPIKE_DAYS
        item = item_root.get(made["to_object"], made["to_object"])
        marks = (tie["markings"], made["markings"])
        series[(item, unit)][window].append(
            (qty, cites([qty_row, when], *marks), oid, basis))
    gaps = []
    for (item, unit), windows in sorted(series.items()):
        _tick(st)
        recent = windows.get(0, [])
        counts["series"] += 1
        trailing = [sum((q for q, *_ in windows.get(k, [])), Decimal(0))
                    for k in range(1, SPIKE_WINDOWS + 1)]
        mean = sum(trailing, Decimal(0)) / SPIKE_WINDOWS
        if mean <= 0:
            counts["no_history"] += 1
            continue
        now = sum((q for q, *_ in recent), Decimal(0))
        if len(recent) < SPIKE_MIN_RECORDS or now < SPIKE_FACTOR * mean:
            continue
        counts["spikes"] += 1
        ratio = (now / mean).quantize(Decimal("0.1"))
        bases = sorted({b for *_r, b in recent} | {b for k in range(1, SPIKE_WINDOWS + 1)
                                                    for *_r, b in windows.get(k, [])})
        gaps.append(gap(
            DAMAGE, DAMAGE, item, "Product", unit,
            summary=f"Assembly damage spike: {_text(now)} {unit} damaged in the last "
                    f"{SPIKE_DAYS} days on {len(recent)} entries"
                    f", {_text(ratio)}x the {SPIKE_DAYS}-day average of "
                    f"{_text(mean.quantize(Decimal('0.01')))} {unit} over the "
                    f"{SPIKE_WINDOWS} windows before",
            missing="What changed on the line, the components or the handling, and is one "
                    "supplier lot behind it?",
            why=f"The damaged quantity of the recent window is {_text(SPIKE_FACTOR)} times or "
                "more the mean of the earlier windows, in one unit (every entry and its date "
                "cited).",
            priority="high" if now >= 2 * SPIKE_FACTOR * mean else "medium",
            about=(DAMAGE_TYPE, "damaged_quantity"),
            groups=[entry[1] for k in range(0, SPIKE_WINDOWS + 1)
                    for entry in windows.get(k, [])],
            event={"recent": _text(now), "unit": unit, "ratio": str(ratio),
                   "entries": sorted(o for *_q, o, _b in recent), "dated_by": bases}))
    out = result(gaps, not_evaluated=skipped)
    out["counts"] = {k: counts.get(k, 0) for k in ("dated", "void", "series", "no_history",
                                                   "spikes")}
    return out


# --------------------------------------------------------------------------- Teams

def asks(text: str | None) -> bool:
    """A question or a request: a question mark, or a sentence opening with a question or
    request word (text heuristics only)."""
    return bool(text) and bool(_ASKS.search(text))


def _party_id(raw: Any) -> str | None:
    """The Entra id of a message's sender (``capture_teams._party``): None for an app or a
    device (no person); "" for a sender that cannot be read (never cleared)."""
    if raw in (None, ""):
        return ""
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ""
    if not isinstance(value, Mapping):
        return ""
    if value.get("kind") in ("application", "device"):
        return None
    ident = value.get("id")
    return ident.lower() if value.get("kind") == "user" and isinstance(ident, str) \
        and ident else ""


def _mentioned(raw: Any) -> list[str] | None:
    """The user ids a message mentions; None when the value cannot be read."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list):
        return None
    out = []
    for item in value:
        if not isinstance(item, Mapping):
            return None
        if item.get("kind") == "user" and isinstance(item.get("target_id"), str):
            out.append(item["target_id"].lower())
    return out


def teams_unanswered_ask(st: Any, as_of: date, *, gap: Callable, cites: Callable,
                         result: Callable, skips: Callable, people: Any,
                         text_props: Mapping[str, Sequence[str]] | None = None
                         ) -> dict[str, Any]:
    blocked = _blocked_people(people, result)
    if blocked is not None:
        return blocked
    text_props = declared_sources()["ask_text"] if text_props is None else text_props
    skipped = skips()
    # the messages of each type, cleared first: a message elsewhere is never read
    audience: dict[str, str] = {}
    clear: dict[str, bool] = {}
    for object_type in TEAMS_TYPES:
        for oid, key in st.conn.execute(
                "SELECT o.object_id, o.audience_key FROM objects o WHERE o.object_type = ? "
                "AND NOT " + ostore.removed_at_sql("o.object_id"), (object_type,)):
            if key not in clear:
                clear[key] = bool(people.unit_clear(key))
            if clear[key]:
                audience[oid] = key
    # conversation keys of every cleared message (one scan per property, like the mail)
    where: dict[str, dict[str, str]] = defaultdict(dict)
    for object_type in TEAMS_TYPES:
        for oid, prop, value in st.conn.execute(
                "SELECT object_id, property, value FROM object_values WHERE superseded_at IS "
                "NULL AND property IN ('chat_id', 'channel_id', 'reply_to_id', 'id', "
                "'mentions') AND object_id LIKE ?", (object_type + ":%",)):
            if oid in audience and value not in (None, ""):
                where[oid][prop] = str(value)

    def conversation(oid: str) -> str | None:
        row = where.get(oid, {})
        if row.get("chat_id"):
            return "chat:" + row["chat_id"]
        if row.get("channel_id"):
            return "channel:" + row["channel_id"] + ":" + (row.get("reply_to_id")
                                                            or row.get("id") or oid)
        return None
    talks: dict[str, list[str]] = defaultdict(list)
    for oid in where:
        key = conversation(oid)
        if key is not None:
            talks[key].append(oid)
    asked = {conversation(oid) for oid, row in where.items()
             if row.get("mentions") and (_mentioned(row["mentions"]) is None
                                         or _mentioned(row["mentions"]))}
    wanted = sorted(o for k in asked if k for o in talks.get(k, ()))
    props = ("created_at", "from", "message_type", "deleted_at", "mentions",
             *{p for ps in text_props.values() for p in ps})
    read = st.values(list(TEAMS_TYPES), props, objects=wanted) if wanted else {}
    since = as_of - timedelta(days=ASK_WINDOW_DAYS)
    gaps = []
    counts: Counter = Counter()
    for key in sorted(k for k in asked if k):
        _tick(st)
        members = [o for o in talks[key] if o in read]
        sender = {o: _party_id((_one(read[o]["props"].get("from")) or {}).get("value"))
                  for o in members}
        sent = {o: _instant((_one(read[o]["props"].get("created_at")) or {}).get("value"))
                for o in members}
        cause = [(o, "[]") for o in members]
        mentions = {o: _mentioned((_one(read[o]["props"].get("mentions")) or {})
                                  .get("value", "[]")) for o in members}
        everyone = {s for s in sender.values() if s is not None} | {
            m for ms in mentions.values() if ms for m in ms}
        if any(ms is None for ms in mentions.values()) or \
                not _cleared(people, everyone):
            skipped.note(NOT_JUDGED, members, cause)
            continue
        counts["conversations"] += 1
        needs = sorted({audience[o] for o in members})
        for oid in sorted(members):
            props_of = read[oid]["props"]
            ms = [m for m in mentions[oid] or () if m != sender[oid]]
            if not ms or sent[oid] is None:
                continue
            if _word(_one(props_of.get("message_type"))) not in (None, "message") or any(
                    r.get("value") not in (None, "") for r in props_of.get("deleted_at", ())):
                continue
            if sent[oid].date() < since or sent[oid].date() > as_of:
                continue
            own_text = text_props.get(read[oid]["type"], ())
            texts = [r for p in own_text for r in props_of.get(p, ())
                     if r.get("value") not in (None, "")]
            if not texts:
                skipped.note("no_question_text", [oid], [(oid, "[]")])
                continue
            if not any(asks(str(r["value"])) for r in texts):
                continue
            counts["asks"] += 1
            waited = _business_days(sent[oid].date(), as_of)
            for person in sorted(set(ms)):
                answered = any(sender[o] == person and sent[o] is not None
                               and sent[o] > sent[oid] for o in members)
                if answered or waited < ASK_BUSINESS_DAYS:
                    continue
                counts["unanswered"] += 1
                subject = _clip((_one(props_of.get("subject")) or {}).get("value"))
                made = gap(
                    TEAMS, TEAMS, oid, read[oid]["type"], person,
                    summary=f"A Teams ask to a person has had no reply from them for "
                            f"{_plural(waited, 'business day')} (sent "
                            f"{sent[oid].date().isoformat()})"
                            + (f": {subject}" if subject else ""),
                    missing="Has the person seen the question, or should someone else "
                            "answer it?",
                    why="The message mentions the person and asks a question (text "
                        "heuristics), and no later message in its conversation is from "
                        f"them after {ASK_BUSINESS_DAYS} or more business days (the "
                        "message, its mention and its time cited).",
                    priority="high" if waited >= 2 * ASK_BUSINESS_DAYS else "medium",
                    about=(read[oid]["type"], "mentions"),
                    groups=[cites(props_of.get("created_at", ())),
                            cites(props_of.get("mentions", ())), cites(texts)],
                    event={"days": waited, "conversation": key.split(":", 2)[0],
                           "addressee": person})
                if made is not None:
                    made["requires"] = needs
                gaps.append(made)
    out = result(gaps, not_evaluated=skipped)
    out["counts"] = {k: counts.get(k, 0) for k in ("conversations", "asks", "unanswered")}
    return out
