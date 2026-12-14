"""Assist workflows (PLAN-1124 "Assist = always-on agent" (b)): a person's own repeatable jobs.

A person creates workflows in three ways:
1. Plain language ("every Monday 8 AM send me late POs by supplier", "when mail from croda.com arrives,
   draft a reply", "when a PO goes late, chase the supplier", "when an MC question arrives, prepare the answer").
2. From their mined routines (``assist.routines`` on the Routines tab).
3. From starter templates (``TEMPLATES``).

Triggers:
* ``schedule``: hourly, daily, weekdays, weekly (named weekday) or monthly (first working day or day 1-28),
  evaluated in US Eastern (``America/New_York``).
* ``event``: ``mail_from`` (new mail in the person's own mailbox), ``teams_from`` (new readable Teams message
  addressed to the person), ``po_late`` (a purchase order past its date by the late measure over
  ``biz.purchase_orders``: a fact), ``mc_question`` (new open Mission Control question matter for
  this person), ``qc_hold`` (a batch on hold whose quality status was recorded since),
  ``customer_change`` (the person's own model alert on a customer record: ``alert_judge``).
  Mission Control approvals stay in Mission Control itself and are not workflow triggers.
* ``manual``: on demand ("Run now"). Scheduled and event workflows can also be run on demand at any time.

Each fire appends a ``requested`` job to ``assist.job_log`` (migration 0082) so it runs through the exact
same ``operating.assist_job`` plan -> parallel pieces -> screens -> prepared-writes desk pipeline. Nothing is
sent or written without the person's two-step confirmation.

No caps on how many workflows, runs or pieces a person can have (business rule). To prevent a failing workflow
from spinning in a loop, consecutive failed runs back off exponentially (5 min up to 24 h) and auto-pause
after ``AUTO_PAUSE_FAILURES`` consecutive failures; resuming, editing or running on demand clears the streak.

Evidence: isolated-fixture (``operating/tests/test_assist_workflows.py``); live-unverified."""
from __future__ import annotations
from operating.crypto.comms import relation as _comms_rel

import argparse
from contextlib import contextmanager, nullcontext
import datetime as dt
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import uuid
from typing import Any, Iterator, Mapping, Optional, Sequence

from operating import assist_job as aj
from operating.assist_workflow_door import WorkflowDoor, _subtx, workflow_door
from operating.card_text import mask_served
from operating.recurring_instructions import EASTERN, WEEKDAYS
from operating.crypto import app_seal

LOG = logging.getLogger(__name__)
TABLE = "assist.workflow_log"
WHATS = ("created", "updated", "paused", "resumed", "stopped", "run_now",
         "fired", "run_succeeded", "run_failed", "auto_paused")
PERSON_WHATS = ("created", "updated", "paused", "resumed", "stopped", "run_now")
TRIGGER_KINDS = ("schedule", "event", "manual")
AUTONOMY_MODES = ("off", "confirm", "auto")
CADENCES = ("hourly", "daily", "weekdays", "weekly", "monthly", "custom_days")
EVENT_KINDS = (
    "mail_from",
    "teams_from",
    "po_late",
    "mc_question",
    "qc_hold",
    "sales_order_created",
    "shipment_posted",
    "supplier_invoice_received",
    "invoice_overdue",
    "receipt_posted",
    "batch_released",
    "customer_change",
    "sharepoint_updated",
    "metric_threshold",
    "custom",
)
SOURCE_KINDS = ("plain_language", "routine", "template")
LIVE_JOB_STATES = frozenset({"queued", "running", "stopping"})
BACKOFF_BASE_SECONDS = 300          # 5 minutes after 1st consecutive failure
BACKOFF_MAX_SECONDS = 86400         # capped at 24 hours between retries
AUTO_PAUSE_FAILURES = 5             # auto-pause after 5 consecutive failures so a loop never spins

_DAY_ALIASES = {
    "mon": "monday", "monday": "monday", "mondays": "monday",
    "tue": "tuesday", "tues": "tuesday", "tuesday": "tuesday", "tuesdays": "tuesday",
    "wed": "wednesday", "weds": "wednesday", "wednesday": "wednesday", "wednesdays": "wednesday",
    "thu": "thursday", "thur": "thursday", "thurs": "thursday", "thursday": "thursday", "thursdays": "thursday",
    "fri": "friday", "friday": "friday", "fridays": "friday",
    "sat": "saturday", "saturday": "saturday", "saturdays": "saturday",
    "sun": "sunday", "sunday": "sunday", "sundays": "sunday",
}
_SHORT_TO_WEEKDAY = {"Mon": "monday", "Tue": "tuesday", "Wed": "wednesday", "Thu": "thursday",
                     "Fri": "friday", "Sat": "saturday", "Sun": "sunday"}

TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "template_id": "late-pos-weekly",
        "name": "Weekly late POs by supplier",
        "description": "Every Monday at 8:00 AM, group overdue purchase orders by supplier and draft follow-up emails.",
        "trigger_kind": "schedule",
        "trigger": {"cadence": "weekly", "weekday": "monday", "hour": 8, "minute": 0},
        "instruction": "List every open late purchase order grouped by supplier and draft a supplier chase email for each supplier with overdue POs.",
    },
    {
        "template_id": "daily-morning-brief",
        "name": "Weekday morning open-work brief",
        "description": "Every weekday at 8:00 AM, pull together what is waiting on you across mail, Teams and open tasks.",
        "trigger_kind": "schedule",
        "trigger": {"cadence": "weekdays", "hour": 8, "minute": 0},
        "instruction": "Summarize everything waiting on me today across mail, Teams, Mission Control questions and overdue orders, and prepare replies or follow-up actions.",
    },
    {
        "template_id": "mail-from-sender",
        "name": "Prepare a reply when mail arrives from a sender",
        "description": "Whenever a new email arrives from a sender or domain you name, read related records and draft a reply.",
        "trigger_kind": "event",
        "trigger": {"event": "mail_from", "sender": "", "subject": ""},
        "instruction": "Read the new email, look up any orders, invoices or threads it names, and prepare a reply and follow-up actions for my review.",
    },
    {
        "template_id": "teams-from-sender",
        "name": "Prepare a reply when a Teams message arrives from someone",
        "description": "Whenever a new Teams message addressed to you arrives from a person you name, read related records and draft a reply.",
        "trigger_kind": "event",
        "trigger": {"event": "teams_from", "sender": "", "subject": ""},
        "instruction": "Read the new Teams message and its thread, look up any records it names, and prepare a reply for my review.",
    },
    {
        "template_id": "po-goes-late",
        "name": "Draft a supplier chase when a PO goes late",
        "description": "Whenever an open purchase order goes past its requested date, check recent supplier mail and draft a chase.",
        "trigger_kind": "event",
        "trigger": {"event": "po_late", "supplier": ""},
        "instruction": "Check the late purchase order, its lines and any recent mail from the supplier, and draft a follow-up email asking for a confirmed ship date.",
    },
    {
        "template_id": "mc-question-prep",
        "name": "Prepare an answer when a Mission Control question arrives",
        "description": "Whenever a Mission Control question is addressed to you, read the task and records and draft the answer.",
        "trigger_kind": "event",
        "trigger": {"event": "mc_question"},
        "instruction": "Read the Mission Control question, its task and related records, and prepare a clear answer with the facts behind it for my review.",
    },
    {
        "template_id": "qc-hold-impact",
        "name": "Check order impact when a batch goes on QC hold",
        "description": "Whenever a batch goes on quality hold, list affected open sales orders and draft customer or team follow-ups.",
        "trigger_kind": "event",
        "trigger": {"event": "qc_hold", "product": ""},
        "instruction": "Check the batch on quality hold, find every affected open order and shipment, and prepare follow-up messages and actions for my review.",
    },
    {
        "template_id": "reconcile-supplier-invoices",
        "name": "Reconcile supplier invoices against POs",
        "description": "Run whenever you want to compare open supplier invoices against purchase orders and receipts.",
        "trigger_kind": "manual",
        "trigger": {},
        "instruction": "Reconcile open supplier invoices against their purchase orders and receipts, list every quantity or price mismatch, and prepare follow-up messages.",
    },
    {
        "template_id": "uninvoiced-shipments-check",
        "name": "Check shipped orders not yet invoiced",
        "description": "Every weekday at 8:30 AM, find shipped orders with no invoice posted yet and draft billing follow-ups.",
        "trigger_kind": "schedule",
        "trigger": {"cadence": "weekdays", "hour": 8, "minute": 30},
        "instruction": "Find every shipped customer order that does not have a matching posted invoice yet, list the order number, customer, ship date and dollar value, and prepare follow-up messages or billing steps.",
    },
    {
        "template_id": "qa-coa-followup",
        "name": "Follow up on missing QA Certificates of Analysis",
        "description": "Every weekday at 9:00 AM, check open batches and shipments waiting on a COA and draft follow-up emails.",
        "trigger_kind": "schedule",
        "trigger": {"cadence": "weekdays", "hour": 9, "minute": 0},
        "instruction": "Check open production batches, incoming material lots and upcoming shipments waiting on a Certificate of Analysis or lab sign-off, and draft follow-up emails to the supplier or QA contact.",
    },
    {
        "template_id": "customer-order-status-digest",
        "name": "Customer order status and backorder digest",
        "description": "Every weekday at 8:30 AM, summarize open customer orders, backorders and upcoming ship dates with update drafts.",
        "trigger_kind": "schedule",
        "trigger": {"cadence": "weekdays", "hour": 8, "minute": 30},
        "instruction": "Summarize open customer orders, backorders and orders shipping in the next 5 business days with order numbers, promised dates and open balances, and draft customer status updates where dates moved.",
    },
    {
        "template_id": "ap-ar-overdue-review",
        "name": "Weekly AP and AR overdue review",
        "description": "Every Monday at 9:00 AM, review past-due receivables and overdue payables and prepare follow-up messages.",
        "trigger_kind": "schedule",
        "trigger": {"cadence": "weekly", "weekday": "monday", "hour": 9, "minute": 0},
        "instruction": "List overdue customer invoices and past-due supplier bills grouped by account with invoice numbers, due dates and balances, and prepare payment follow-up drafts for my review.",
    },
)


def new_workflow_id() -> str:
    return uuid.uuid4().hex[:24]


def is_missing_table(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == "42P01" or "does not exist" in str(exc).lower()


def template_by_id(template_id: str) -> Optional[dict[str, Any]]:
    for t in TEMPLATES:
        if t["template_id"] == template_id:
            return dict(t)
    return None


def backoff_seconds(consecutive_failures: int) -> int:
    if consecutive_failures <= 0:
        return 0
    return int(min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** (consecutive_failures - 1))))


# ----------------------------------------------------------------------------- plain-language parser

def normalize_autonomy_mode(value: Any, default: str = "confirm") -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return default
    if raw not in AUTONOMY_MODES:
        raise ValueError(f"Autonomy mode must be one of {', '.join(AUTONOMY_MODES)}.")
    return raw


def _normalize_days(raw_days: Any) -> list[str]:
    if not raw_days:
        return []
    if not isinstance(raw_days, (list, tuple, set)):
        raise ValueError("Days must be a list of weekdays.")
    seen: list[str] = []
    for item in raw_days:
        if isinstance(item, int) and not isinstance(item, bool):
            if not (0 <= item <= 6):
                raise ValueError("Day index must be between 0 (Mon) and 6 (Sun).")
            name = WEEKDAYS[item]
        else:
            key = str(item or "").strip().lower()
            name = _DAY_ALIASES.get(key) or (key if key in WEEKDAYS else "")
            if not name:
                raise ValueError(f"Unknown weekday {item!r}.")
        if name not in seen:
            seen.append(name)
    order = {d: i for i, d in enumerate(WEEKDAYS)}
    seen.sort(key=lambda d: order[d])
    return seen


def _parse_hhmm(raw: Any) -> tuple[int, int]:
    if isinstance(raw, int) and not isinstance(raw, bool):
        if not (0 <= raw <= 23):
            raise ValueError("Hour must be between 0 and 23.")
        return raw, 0
    s = str(raw or "").strip()
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?$", s)
    if not m:
        raise ValueError(f"Time {raw!r} must be HH:MM (24-hour ET).")
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise ValueError("Time hour must be 0-23 and minute 0-59.")
    return h, mi


def _validate_active_window(raw: Any) -> Optional[dict[str, Any]]:
    if raw is None or raw == {}:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("active_window must be an object with days and start/end hours.")
    days = _normalize_days(raw.get("days"))
    start_raw = raw.get("start") if raw.get("start") not in (None, "") else raw.get("start_hour")
    end_raw = raw.get("end") if raw.get("end") not in (None, "") else raw.get("end_hour")
    out: dict[str, Any] = {}
    if days:
        out["days"] = days
    if start_raw is not None or end_raw is not None:
        if start_raw is None or end_raw is None:
            raise ValueError("Active window needs both a start and end time.")
        sh, sm = _parse_hhmm(start_raw)
        eh, em = _parse_hhmm(end_raw)
        out["start"] = f"{sh:02d}:{sm:02d}"
        out["end"] = f"{eh:02d}:{em:02d}"
        out["start_hour"] = sh
        out["end_hour"] = eh
    return out or None


def _validate_cooldown(raw: Any) -> Optional[int]:
    if raw is None or raw == "":
        return None
    try:
        mins = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Cooldown must be a whole number of minutes.") from exc
    if mins < 0 or mins > 10080:
        raise ValueError("Cooldown must be between 0 and 10080 minutes.")
    return mins if mins > 0 else None


def _format_clock(hour: int, minute: int) -> str:
    h12 = hour % 12 or 12
    mer = "AM" if hour < 12 else "PM"
    return f"{h12}:{minute:02d} {mer}"


def _format_days_short(days: Sequence[str]) -> str:
    if not days:
        return ""
    norm = list(days)
    if norm == list(WEEKDAYS[:5]):
        return "Mon-Fri"
    if norm == list(WEEKDAYS):
        return "Daily"
    return ", ".join(d[:3].capitalize() for d in norm)


def _describe_active_window(aw_cfg: Mapping[str, Any]) -> str:
    parts: list[str] = []
    days = aw_cfg.get("days") or []
    if days:
        parts.append(_format_days_short(days))
    if aw_cfg.get("start") and aw_cfg.get("end"):
        sh, sm = _parse_hhmm(aw_cfg["start"])
        eh, em = _parse_hhmm(aw_cfg["end"])
        parts.append(f"{_format_clock(sh, sm)} to {_format_clock(eh, em)} ET")
    return " ".join(parts)


def in_active_window(trigger: Mapping[str, Any], at: dt.datetime) -> bool:
    """True when ``at`` falls inside ``trigger['active_window']`` (US Eastern), or when no window is set."""
    aw_cfg = trigger.get("active_window")
    if not isinstance(aw_cfg, Mapping) or not aw_cfg:
        return True
    local = _as_utc(at).astimezone(EASTERN)
    days = aw_cfg.get("days") or []
    if days and WEEKDAYS[local.weekday()] not in days:
        return False
    start_raw = aw_cfg.get("start") if aw_cfg.get("start") not in (None, "") else aw_cfg.get("start_hour")
    end_raw = aw_cfg.get("end") if aw_cfg.get("end") not in (None, "") else aw_cfg.get("end_hour")
    if start_raw is not None and end_raw is not None:
        sh, sm = _parse_hhmm(start_raw)
        eh, em = _parse_hhmm(end_raw)
        cur_mins = local.hour * 60 + local.minute
        start_mins = sh * 60 + sm
        end_mins = eh * 60 + em
        if start_mins <= end_mins:
            return start_mins <= cur_mins <= end_mins
        # Overnight window (e.g. 20:00 to 06:00)
        return cur_mins >= start_mins or cur_mins <= end_mins
    return True


def _parse_ampm_time(h_str: str, m_str: Optional[str], mer_str: Optional[str]) -> tuple[int, int]:
    h = int(h_str)
    m = int(m_str or 0)
    mer = (mer_str or "").lower().replace(".", "")
    if mer == "pm" and h < 12:
        h += 12
    elif mer == "am" and h == 12:
        h = 0
    return max(0, min(23, h)), max(0, min(59, m))


def _extract_active_window(text: str) -> tuple[str, Optional[dict[str, Any]]]:
    """Extract an optional active window like 'weekdays 8am-5pm' or 'between 8am and 5pm'."""
    m = re.search(
        r"(?:,?\s*(?:during|on|only\s+on)?\s*(weekdays?|mon(?:day)?\s*-\s*fri(?:day)?))?\s*"
        r"(?:(?:between|from)\s+)?"
        r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)\s*(?:-|to|and)\s*"
        r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)",
        text, re.I,
    )
    if not m:
        return text, None
    days_tok = (m.group(1) or "").strip().lower()
    sh, sm = _parse_ampm_time(m.group(2), m.group(3), m.group(4))
    eh, em = _parse_ampm_time(m.group(5), m.group(6), m.group(7))
    aw_cfg: dict[str, Any] = {
        "days": list(WEEKDAYS[:5]) if days_tok else [],
        "start": f"{sh:02d}:{sm:02d}",
        "end": f"{eh:02d}:{em:02d}",
        "start_hour": sh,
        "end_hour": eh,
    }
    stripped = (text[:m.start()] + " " + text[m.end():]).strip()
    stripped = re.sub(r"\s{2,}", " ", stripped).strip(" ,;:-")
    return stripped, aw_cfg


def _extract_cooldown(text: str) -> tuple[str, Optional[int]]:
    """Extract optional cooldown like 'max once per 4 hours' or 'at most once every 30 minutes'."""
    m = re.search(
        r",?\s*(?:at\s+most\s+once|max(?:imum)?\s+once|cooldown(?:\s+of)?)\s+(?:per|every)?\s*"
        r"(\d+)?\s*(hours?|hrs?|minutes?|mins?|days?)\b",
        text, re.I,
    )
    if not m:
        return text, None
    qty = max(1, int(m.group(1) or 1))
    unit = m.group(2).lower()
    mins = qty * 1440 if unit.startswith("d") else qty * 60 if unit.startswith("h") else qty
    mins = min(10080, mins)
    stripped = (text[:m.start()] + " " + text[m.end():]).strip()
    stripped = re.sub(r"\s{2,}", " ", stripped).strip(" ,;:-")
    return stripped, mins


def _parse_clock(text: str) -> tuple[int, int, str]:
    """Extract an optional leading clock time ('at 8 AM', 'morning at 8:30 AM', '8:30 pm',
    '14:00') from ``text``."""
    m = re.match(
        r"^\s*(?:(?:morning|afternoon|evening|night)\s+)?"
        r"(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?\b\s*[,;:-]?\s*",
        text, re.I,
    )
    if not m:
        # Handle bare "morning" / "afternoon" / "evening" right after "every weekday"
        m_tod = re.match(r"^\s*(morning|afternoon|evening)\b\s*[,;:-]?\s*", text, re.I)
        if m_tod:
            tod = m_tod.group(1).lower()
            default_h = 8 if tod == "morning" else 13 if tod == "afternoon" else 18
            return default_h, 0, text[m_tod.end():]
        return 8, 0, text
    raw_h, raw_m, mer = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower().replace(".", "")
    if not mer and not m.group(2) and not re.match(
        r"^\s*(?:(?:morning|afternoon|evening|night)\s+)?at\b", text, re.I
    ):
        return 8, 0, text        # bare number without 'at' or am/pm is probably part of the instruction
    if mer == "pm" and raw_h < 12:
        raw_h += 12
    elif mer == "am" and raw_h == 12:
        raw_h = 0
    if not (0 <= raw_h <= 23 and 0 <= raw_m <= 59):
        return 8, 0, text
    return raw_h, raw_m, text[m.end():]


def _clean_instruction(rest: str, fallback: str) -> str:
    cleaned = rest.lstrip(" ,;:-").strip()
    if not cleaned:
        return fallback.strip()
    return cleaned[0].upper() + cleaned[1:]


def _stitch_instruction(before: str, after: str, fallback: str) -> str:
    """Combine text before and after an extracted trigger phrase into a clean instruction."""
    left = re.sub(r"[\s,;:-]+$", "", before or "").strip()
    right = re.sub(r"^[\s,;:-]+", "", after or "").strip()
    if left and right:
        combined = f"{left} {right}"
    else:
        combined = left or right
    return _clean_instruction(combined, fallback)


_DAY_PAT = (
    r"mon(?:day)?s?|tue(?:s|sday)?s?|wed(?:s|nesday)?s?|"
    r"thu(?:r|rs|rsday)?s?|fri(?:day)?s?|sat(?:urday)?s?|sun(?:day)?s?"
)


def _extract_schedule(work: str) -> tuple[str, Optional[dict[str, Any]]]:
    """Extract an explicit schedule phrase (hourly, weekly, weekdays, daily, monthly,
    'every weekday morning at 8:30 AM', etc.) anywhere in ``work`` and return
    ``(remaining_text, schedule_trigger)``."""
    m_hr = re.search(r"\b(?:hourly|every\s+(?:(\d+)\s+)?hours?)\b", work, re.I)
    if m_hr:
        every_h = max(1, int(m_hr.group(1) or 1))
        rest = _stitch_instruction(work[:m_hr.start()], work[m_hr.end():], work)
        return rest, {"cadence": "hourly", "every_hours": every_h}

    # guard-ok: explicit user-typed schedule syntax, confirmed in UI form
    m_sched = re.search(
        r"\b(?:"
        r"weekly\s+on\s+(" + _DAY_PAT + r")|"
        r"every\s+(working\s+day|weekdays?|morning|day|week|month|" + _DAY_PAT + r")"
        r")\b",
        work, re.I,
    )
    if not m_sched:
        m_sched = re.search(r"\b(daily|weekdays|weekly|monthly)\b", work, re.I)
    if not m_sched:
        m_sched = re.search(
            r"\b(" + _DAY_PAT + r")(?=\s+(?:(?:morning|afternoon|evening)\s+)?(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)\b)",
            work, re.I,
        )
    if not m_sched:
        return work, None

    token = next((g for g in m_sched.groups() if g), "").lower().strip()
    before = work[:m_sched.start()]
    after = work[m_sched.end():]
    day = 1
    if token in ("month", "monthly"):
        m_dom = re.match(r"^\s*(?:on\s+(?:the\s+|day\s+)?)?(\d{1,2})(?:st|nd|rd|th)?\b(.*)$", after, re.I)
        if m_dom and 1 <= int(m_dom.group(1)) <= 28:
            day = int(m_dom.group(1))
            after = m_dom.group(2) or ""
    hour, minute, rest_after = _parse_clock(after)
    if rest_after == after and before:
        m_pre_clock = re.search(
            r"\s*\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?\s*$",
            before, re.I,
        )
        if m_pre_clock:
            ph, pm, _ = _parse_clock(m_pre_clock.group(0))
            hour, minute = ph, pm
            before = before[:m_pre_clock.start()]
    rest = _stitch_instruction(before, rest_after, work)
    if token in _DAY_ALIASES:
        trig: dict[str, Any] = {"cadence": "weekly", "weekday": _DAY_ALIASES[token], "hour": hour, "minute": minute}
    elif token in ("weekday", "weekdays", "working day"):
        trig = {"cadence": "weekdays", "hour": hour, "minute": minute}
    elif token in ("day", "daily", "morning"):
        trig = {"cadence": "daily", "hour": hour, "minute": minute}
    elif token in ("week", "weekly"):
        trig = {"cadence": "weekly", "weekday": "monday", "hour": hour, "minute": minute}
    else:
        trig = {"cadence": "monthly", "day": day, "hour": hour, "minute": minute}
    return rest, trig


def parse_plain_language(text: str) -> dict[str, Any]:
    """Parse a user's plain-language workflow description into a structured trigger, instruction and name.
    Matches schedule phrases and event triggers anywhere in the prompt (leading, mid-sentence, or
    trailing), and preserves BOTH when a prompt specifies a schedule plus a condition."""
    raw = " ".join(str(text or "").split())
    if not raw:
        raise ValueError("Say what the workflow should do.")

    work, active_window = _extract_active_window(raw)
    work, cooldown_minutes = _extract_cooldown(work)
    if not work:
        work = raw

    # Extract any schedule first so prompts with BOTH a schedule and an event condition
    # (e.g. "Alert me every weekday morning at 8:30 AM when any PO is > 3 days late")
    # preserve both the schedule and the condition cleanly.
    work_no_sched, sched_trig = _extract_schedule(work)
    event_work = work_no_sched if sched_trig is not None else work

    def _finish(name: str, trigger_kind: str, trigger: dict[str, Any], instruction: str) -> dict[str, Any]:
        trig = dict(trigger)
        if active_window:
            trig["active_window"] = active_window
        if cooldown_minutes:
            trig["cooldown_minutes"] = cooldown_minutes
        return {
            "name": name,
            "trigger_kind": trigger_kind,
            "trigger": trig,
            "instruction": instruction,
            "trigger_summary": describe_trigger(trigger_kind, trig),
            "autonomy_mode": "confirm",
        }

    def _finish_event(label: str, event_trig: dict[str, Any], instr: str) -> dict[str, Any]:
        if sched_trig is not None:
            combined = dict(sched_trig)
            combined["condition"] = dict(event_trig)
            clean_instr = _clean_instruction(work_no_sched, work)
            summary = describe_trigger("schedule", combined)
            return _finish(f"{summary}: {clean_instr}", "schedule", combined, clean_instr)
        return _finish(label, "event", event_trig, instr)

    # 1. Event: new Teams message from X [about Y], or "when X messages on Teams"
    # guard-ok: explicit user-typed workflow trigger syntax, confirmed in UI form
    m_teams = re.search(
        r"\b(?:when|whenever|if)\s+(?:a\s+)?(?:new\s+)?teams\s+(?:message\s+|chat\s+)?(?:arrives\s+)?from\s+"
        r"([^\s,;]+(?:\s+(?!about\b|with\s+subject\b|arrives\b|comes\s+in\b)[^\s,;]+)*)"
        r"(?:\s+(?:about|with\s+subject)\s+([^,;]+?))?"
        r"(?:\s+(?:arrives|comes\s+in))?(?=\s*[,;:-]|\s*$)",
        event_work, re.I,
    )
    if not m_teams:
        m_teams = re.search(
            r"\b(?:when|whenever|if)\s+([^\s,;]+(?:\s+(?!messages?\b|pings?\b|writes?\b|chats?\b)[^\s,;]+){0,2})\s+"
            r"(?:messages?|pings?|writes?|chats?)\s+(?:me\s+)?(?:on|in)\s+teams"
            r"(?:\s+(?:about|with\s+subject)\s+([^,;]+?))?(?=\s*[,;:-]|\s*$)",
            event_work, re.I,
        )
    if m_teams:
        sender = m_teams.group(1).strip().rstrip(".,;:")
        subject = (m_teams.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_teams.start()], event_work[m_teams.end():], event_work)
        trig: dict[str, Any] = {"event": "teams_from", "sender": sender}
        if subject:
            trig["subject"] = subject
        return _finish_event(f"When a Teams message arrives from {sender}", trig, instr)

    # 1b. Event: new mail from X [about Y], or "when Croda emails [about Y]"
    # guard-ok: explicit user-typed workflow trigger syntax, confirmed in UI form
    m_mail = re.search(
        r"\b(?:when|whenever|if)\s+(?:a\s+)?(?:new\s+)?(?:mail|email|message)\s+(?:arrives\s+)?from\s+"
        r"([^\s,;]+(?:\s+(?!about\b|with\s+subject\b|arrives\b|comes\s+in\b)[^\s,;]+)*)"
        r"(?:\s+(?:about|with\s+subject)\s+([^,;]+?))?"
        r"(?:\s+(?:arrives|comes\s+in))?(?=\s*[,;:-]|\s*$)",
        event_work, re.I,
    )
    if not m_mail:
        m_mail = re.search(
            r"\b(?:when|whenever|if)\s+([^\s,;]+(?:\s+(?!e-?mails?\b|sends?\b)[^\s,;]+){0,2})\s+"
            r"(?:e-?mails?(?:\s+me|\s+us)?|sends?\s+(?:an?\s+)?e-?mail)"
            r"(?:\s+(?:about|with\s+subject)\s+([^,;]+?))?(?=\s*[,;:-]|\s*$)",
            event_work, re.I,
        )
    if m_mail:
        sender = m_mail.group(1).strip().rstrip(".,;:")
        subject = (m_mail.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_mail.start()], event_work[m_mail.end():], event_work)
        trig = {"event": "mail_from", "sender": sender}
        if subject:
            trig["subject"] = subject
        return _finish_event(f"When mail arrives from {sender}", trig, instr)

    # 2. Event: PO goes late (including "any PO more than 3 days late" / "> 3 days late")
    # guard-ok: explicit user-typed workflow trigger syntax, confirmed in UI form
    m_po = re.search(
        r"\b(?:when|whenever|if)\s+(?:a|any)\s+(?:po|purchase\s+order)\s+(?:from\s+([^,;]+?)\s+)?"
        r"(?:goes|is|becomes)\s+(?:(?:more\s+than|over|>=?)\s*(\d+)\s+days?\s+)?(?:late|overdue|past\s+due)(?=\s*[,;:-]|\s*$)",
        event_work, re.I,
    )
    if m_po:
        supplier = (m_po.group(1) or "").strip()
        days_late = int(m_po.group(2)) if m_po.group(2) else None
        instr = _stitch_instruction(event_work[:m_po.start()], event_work[m_po.end():], event_work)
        trig = {"event": "po_late"}
        if supplier:
            trig["supplier"] = supplier
        if days_late and days_late > 0:
            trig["days_late"] = days_late
        label = f"When a PO from {supplier} goes late" if supplier else "When a PO goes late"
        return _finish_event(label, trig, instr)

    m_po_days = re.search(
        r"\b(?:any\s+|all\s+)?(?:po|pos|purchase\s+orders?)\s+(?:is\s+|are\s+)?(?:more\s+than|over|>=?)\s*(\d+)\s+days?\s+(?:late|overdue|past\s+due)\b",
        event_work, re.I,
    )
    if m_po_days:
        days_late = max(1, int(m_po_days.group(1)))
        trig = {"event": "po_late", "days_late": days_late}
        return _finish_event(f"Follow up on POs more than {days_late} days late", trig, _clean_instruction(event_work, event_work))

    # 3. Event: MC question arrives (anywhere in the prompt)
    # guard-ok: explicit user-typed workflow trigger syntax, confirmed in UI form
    m_mc = re.search(
        r"\b(?:when|whenever|if)\s+(?:an?\s+)?(?:mc|mission\s+control)\s+question\s+"
        r"(?:arrives|is\s+asked|comes\s+in)(?=\s*[,;:-]|\s*$)",
        event_work, re.I,
    )
    if m_mc:
        instr = _stitch_instruction(event_work[:m_mc.start()], event_work[m_mc.end():], event_work)
        trig = {"event": "mc_question"}
        return _finish_event("When a Mission Control question arrives", trig, instr)

    # 3b. Event: QC hold (anywhere in the prompt, including "watch Teams & mail for QC hold")
    # guard-ok: explicit user-typed workflow trigger syntax, confirmed in UI form
    m_qc = re.search(
        r"\b(?:when|whenever|if|watch(?:\s+[\w\s&/]{1,32})?\s+for|monitor(?:\s+[\w\s&/]{1,32})?\s+for|alert(?:\s+me)?\s+(?:on|for))\s+(?:a|any|new)?\s*"
        r"(?:(?:qc|quality)\s+holds?(?:\s+escalations?)?(?:\s+(?:on|for)\s+([^,;]+?))?(?:\s+(?:arrives?|happens?|occurs?|is\s+placed|is\s+opened))?|"
        r"(?:batch|lot)(?:\s+of\s+([^,;]+?))?\s+(?:goes|is\s+put)\s+on\s+(?:qc|quality)\s+hold)"
        r"(?=\s*(?:[,;:-]|\band\b|\bthen\b)|\s*$)",
        event_work, re.I,
    )
    if m_qc:
        product = (m_qc.group(1) or m_qc.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_qc.start()], event_work[m_qc.end():], event_work)
        trig = {"event": "qc_hold"}
        if product:
            trig["product"] = product
        label = f"When a QC hold occurs on {product}" if product else "When a batch goes on QC hold"
        return _finish_event(label, trig, instr)

    # 3c. Business record events: sales order created, shipment posted,
    #     supplier invoice received, invoice overdue, receipt posted, batch released,
    #     SharePoint document updated, metric / threshold alert.
    # guard-ok: explicit user-typed workflow trigger syntax, confirmed in UI form
    m_so = re.search(
        r"\b(?:when|whenever|if)\s+(?:a|any|new)?\s*(?:sales\s+order|so)\s+"
        r"(?:(?:for|from)\s+([^,;]+?)\s+)?(?:is\s+)?(?:created|booked|entered|placed)"
        r"(?:\s+(?:for|from)\s+([^,;]+?))?(?=\s*(?:[,;:-]|\band\b|\bthen\b)|\s*$)",
        event_work, re.I,
    )
    if m_so:
        customer = (m_so.group(1) or m_so.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_so.start()], event_work[m_so.end():], event_work)
        trig = {"event": "sales_order_created"}
        if customer:
            trig["customer"] = customer
        label = f"When a sales order is created for {customer}" if customer else "When a sales order is created"
        return _finish_event(label, trig, instr)

    m_ship = re.search(
        r"\b(?:when|whenever|if)\s+(?:a|any|new)?\s*shipment\s+"
        r"(?:(?:for|to)\s+([^,;]+?)\s+)?(?:is\s+)?(?:posted|shipped|dispatched)"
        r"(?:\s+(?:for|to)\s+([^,;]+?))?(?=\s*(?:[,;:-]|\band\b|\bthen\b)|\s*$)",
        event_work, re.I,
    )
    if m_ship:
        customer = (m_ship.group(1) or m_ship.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_ship.start()], event_work[m_ship.end():], event_work)
        trig = {"event": "shipment_posted"}
        if customer:
            trig["customer"] = customer
        label = f"When a shipment is posted for {customer}" if customer else "When a shipment is posted"
        return _finish_event(label, trig, instr)

    m_sinv = re.search(
        r"\b(?:when|whenever|if)\s+(?:a|any|new)?\s*(?:supplier|vendor|ap)\s+invoice\s+"
        r"(?:from\s+([^,;]+?)\s+)?(?:is\s+)?(?:received|arrives|posted)"
        r"(?:\s+from\s+([^,;]+?))?(?=\s*(?:[,;:-]|\band\b|\bthen\b)|\s*$)",
        event_work, re.I,
    )
    if m_sinv:
        supplier = (m_sinv.group(1) or m_sinv.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_sinv.start()], event_work[m_sinv.end():], event_work)
        trig = {"event": "supplier_invoice_received"}
        if supplier:
            trig["supplier"] = supplier
        label = f"When a supplier invoice arrives from {supplier}" if supplier else "When a supplier invoice is received"
        return _finish_event(label, trig, instr)

    m_inv_od = re.search(
        r"\b(?:when|whenever|if)\s+(?:a|an|any)?\s*(?:customer\s+)?invoice\s+"
        r"(?:(?:for|from)\s+([^,;]+?)\s+)?(?:goes|is|becomes)\s+(?:overdue|past\s+due|late)"
        r"(?:\s+(?:for|from)\s+([^,;]+?))?(?=\s*(?:[,;:-]|\band\b|\bthen\b)|\s*$)",
        event_work, re.I,
    )
    if m_inv_od:
        customer = (m_inv_od.group(1) or m_inv_od.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_inv_od.start()], event_work[m_inv_od.end():], event_work)
        trig = {"event": "invoice_overdue"}
        if customer:
            trig["customer"] = customer
        label = f"When an invoice goes overdue for {customer}" if customer else "When a customer invoice goes overdue"
        return _finish_event(label, trig, instr)

    m_rcpt = re.search(
        r"\b(?:when|whenever|if)\s+(?:a|any|new)?\s*(?:purchase\s+|po\s+)?receipt\s+"
        r"(?:from\s+([^,;]+?)\s+)?(?:is\s+)?(?:posted|received|recorded)"
        r"(?:\s+from\s+([^,;]+?))?(?=\s*(?:[,;:-]|\band\b|\bthen\b)|\s*$)",
        event_work, re.I,
    )
    if m_rcpt:
        supplier = (m_rcpt.group(1) or m_rcpt.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_rcpt.start()], event_work[m_rcpt.end():], event_work)
        trig = {"event": "receipt_posted"}
        if supplier:
            trig["supplier"] = supplier
        label = f"When a receipt is posted from {supplier}" if supplier else "When a purchase receipt is posted"
        return _finish_event(label, trig, instr)

    m_rel = re.search(
        r"\b(?:when|whenever|if)\s+(?:a|any|new)?\s*(?:batch|lot)\s+"
        r"(?:(?:of|for)\s+([^,;]+?)\s+)?(?:is\s+)?released(?:\s+(?:from\s+qc|by\s+qc))?"
        r"(?:\s+(?:of|for)\s+([^,;]+?))?(?=\s*(?:[,;:-]|\band\b|\bthen\b)|\s*$)",
        event_work, re.I,
    )
    if m_rel:
        product = (m_rel.group(1) or m_rel.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_rel.start()], event_work[m_rel.end():], event_work)
        trig = {"event": "batch_released"}
        if product:
            trig["product"] = product
        label = f"When a batch of {product} is released" if product else "When a batch is released from QC"
        return _finish_event(label, trig, instr)

    m_sp = re.search(
        r"\b(?:when|whenever|if)\s+(?:a|any|new)?\s*sharepoint\s+(?:doc(?:ument)?|file|folder)\s*"
        r"(?:(?:in|for|matching|about)\s+([^,;]+?)\s+)?(?:is\s+)?(?:updated|changed|uploaded|added)"
        r"(?:\s+(?:in|for|matching|about)\s+([^,;]+?))?(?=\s*(?:[,;:-]|\band\b|\bthen\b)|\s*$)",
        event_work, re.I,
    )
    if m_sp:
        kw = (m_sp.group(1) or m_sp.group(2) or "").strip()
        instr = _stitch_instruction(event_work[:m_sp.start()], event_work[m_sp.end():], event_work)
        trig = {"event": "sharepoint_updated"}
        if kw:
            trig["keyword"] = kw
        label = f"When SharePoint updates ({kw})" if kw else "When a SharePoint document updates"
        return _finish_event(label, trig, instr)

    m_metric = re.search(
        r"\b(?:alert(?:\s+me)?\s+)?(?:when|whenever|if)\s+(.+?)\s+"
        r"(drops?|falls?|rises?|increases?|exceeds?|goes\s+(?:over|above|below|under))\s+"
        r"(?:by\s+|over\s+|above\s+|below\s+|under\s+)?(\d+(?:\.\d+)?%?|\$[\d,]+(?:\.\d+)?)",
        event_work, re.I,
    )
    if m_metric:
        metric_desc = m_metric.group(1).strip()
        verb = m_metric.group(2).strip().lower()
        threshold = m_metric.group(3).strip()
        op = "lt" if any(w in verb for w in ("drop", "fall", "below", "under")) else "gt"
        trig = {"event": "metric_threshold", "metric": metric_desc, "operator": op, "threshold": threshold}
        return _finish_event(f"Metric alert: {metric_desc} ({threshold})", trig, _clean_instruction(event_work, event_work))

    # Generic custom condition ("when <anything>, <do something>" / "whenever <anything>, <do something>")
    # Mission Control approvals stay in Mission Control itself and are never workflow event triggers.
    m_custom = re.match(
        r"^\s*(?:when|whenever|if)\s+([^,;:\n]{6,220}?)\s*(?:,|;|\bthen\b)\s*(.+)$",
        event_work, re.I,
    )
    if m_custom and sched_trig is None:
        cond = m_custom.group(1).strip()
        instr = m_custom.group(2).strip()
        if cond and instr and not re.search(r"\bapproval\b", cond, re.I):
            trig = {"event": "custom", "condition": cond, "check_every_hours": 1}
            return _finish_event(f"When {cond}", trig, instr)

    # 4 & 5. Schedule only (no event condition)
    if sched_trig is not None:
        summary = describe_trigger("schedule", sched_trig)
        return _finish(f"{summary}: {work_no_sched}", "schedule", sched_trig, work_no_sched)

    # 6. On demand fallback (no schedule or event phrase recognized)
    return _finish(raw, "manual", {}, raw)


def describe_trigger(trigger_kind: str, trigger: Mapping[str, Any]) -> str:
    if trigger_kind == "manual":
        return "On demand"
    suffix_parts: list[str] = []
    aw_cfg = trigger.get("active_window")
    if isinstance(aw_cfg, Mapping) and aw_cfg:
        aw_desc = _describe_active_window(aw_cfg)
        if aw_desc:
            suffix_parts.append(aw_desc)
    cd = trigger.get("cooldown_minutes")
    if isinstance(cd, int) and cd > 0:
        if cd % 60 == 0:
            hrs = cd // 60
            suffix_parts.append(f"max once per {hrs}h")
        else:
            suffix_parts.append(f"max once per {cd}m")
    suffix = (" · " + " · ".join(suffix_parts)) if suffix_parts else ""

    if trigger_kind == "schedule":
        cond = trigger.get("condition")
        cond_suffix = ""
        if isinstance(cond, Mapping) and cond.get("event"):
            cond_desc = describe_trigger("event", cond)
            if cond_desc:
                cond_suffix = f" · {cond_desc}"
        cadence = str(trigger.get("cadence") or "daily")
        if cadence == "hourly":
            n = int(trigger.get("every_hours") or 1)
            base = "Every hour" if n == 1 else f"Every {n} hours"
            return base + cond_suffix + suffix
        hour = int(trigger.get("hour", 8))
        minute = int(trigger.get("minute", 0))
        h12 = hour % 12 or 12
        mer = "AM" if hour < 12 else "PM"
        clock = f"{h12}:{minute:02d} {mer} ET"
        if cadence == "weekly":
            wd = str(trigger.get("weekday") or "monday").capitalize()
            return f"Every {wd} at {clock}" + cond_suffix + suffix
        if cadence == "weekdays":
            return f"Every weekday at {clock}" + cond_suffix + suffix
        if cadence == "custom_days":
            days = _format_days_short(trigger.get("days") or [])
            return f"{days or 'Custom days'} at {clock}" + cond_suffix + suffix
        if cadence == "monthly":
            day = int(trigger.get("day") or 1)
            return f"Monthly (day {day}) at {clock}" + cond_suffix + suffix
        return f"Every day at {clock}" + cond_suffix + suffix
    if trigger_kind == "event":
        ev = str(trigger.get("event") or "")
        base = "Custom trigger"
        if ev == "mail_from":
            sender = str(trigger.get("sender") or "").strip()
            subj = str(trigger.get("subject") or "").strip()
            kw = str(trigger.get("keyword") or "").strip()
            parts = []
            if sender:
                parts.append(f"from {sender}")
            if subj or kw:
                parts.append(f'about "{subj or kw}"')
            base = "When mail arrives " + " ".join(parts) if parts else "When matching mail arrives"
        elif ev == "teams_from":
            sender = str(trigger.get("sender") or "").strip()
            subj = str(trigger.get("subject") or "").strip()
            kw = str(trigger.get("keyword") or "").strip()
            parts = []
            if sender:
                parts.append(f"from {sender}")
            if subj or kw:
                parts.append(f'about "{subj or kw}"')
            base = "When a Teams message arrives " + " ".join(parts) if parts else "When a matching Teams message arrives"
        elif ev == "po_late":
            sup = str(trigger.get("supplier") or "").strip()
            days_late = trigger.get("days_late")
            if sup and days_late:
                base = f"When a PO from {sup} is over {days_late}d late"
            elif sup:
                base = f"When a PO from {sup} goes late"
            elif days_late:
                base = f"When any PO is over {days_late}d late"
            else:
                base = "When any PO goes late"
        elif ev == "mc_question":
            base = "When a Mission Control question arrives"
        elif ev == "qc_hold":
            prod = str(trigger.get("product") or "").strip()
            base = f"When a batch of {prod} goes on QC hold" if prod else "When any batch goes on QC hold"
        elif ev == "sales_order_created":
            cust = str(trigger.get("customer") or "").strip()
            base = f"When a sales order for {cust} is created" if cust else "When any sales order is created"
        elif ev == "customer_change":
            cust = str(trigger.get("customer") or "").strip()
            base = f"When {cust} order activity changes" if cust else "When a customer or sales order changes"
        elif ev == "shipment_posted":
            cust = str(trigger.get("customer") or "").strip()
            base = f"When a shipment for {cust} is posted" if cust else "When any shipment is posted"
        elif ev == "supplier_invoice_received":
            sup = str(trigger.get("supplier") or "").strip()
            base = f"When an invoice from {sup} arrives" if sup else "When any supplier invoice arrives"
        elif ev == "invoice_overdue":
            cust = str(trigger.get("customer") or "").strip()
            base = f"When an invoice for {cust} goes overdue" if cust else "When any invoice goes overdue"
        elif ev == "receipt_posted":
            sup = str(trigger.get("supplier") or "").strip()
            base = f"When a receipt from {sup} is posted" if sup else "When any PO receipt is posted"
        elif ev == "batch_released":
            prod = str(trigger.get("product") or "").strip()
            base = f"When a batch of {prod} is released" if prod else "When any batch is released"
        elif ev == "sharepoint_updated":
            kw = str(trigger.get("keyword") or trigger.get("folder") or "").strip()
            base = f"When SharePoint updates ({kw})" if kw else "When a SharePoint document updates"
        elif ev == "metric_threshold":
            metric = str(trigger.get("metric") or trigger.get("keyword") or "").strip()
            thresh = str(trigger.get("threshold") or "").strip()
            if metric and thresh:
                base = f"When {metric} crosses {thresh}"
            elif metric:
                base = f"When {metric} crosses threshold"
            else:
                base = "When a metric crosses threshold"
        elif ev == "custom":
            cond = str(trigger.get("condition") or "").strip()
            every_h = int(trigger.get("check_every_hours") or 1)
            cad = "checked hourly" if every_h == 1 else f"checked every {every_h}h"
            base = f"When: {cond} ({cad})" if cond else f"Custom condition ({cad})"
        return base + suffix
    return "Custom trigger"


def _attach_common_trigger_opts(out: dict[str, Any], trigger: Mapping[str, Any]) -> dict[str, Any]:
    aw_cfg = _validate_active_window(trigger.get("active_window"))
    if aw_cfg:
        out["active_window"] = aw_cfg
    cd = _validate_cooldown(trigger.get("cooldown_minutes"))
    if cd:
        out["cooldown_minutes"] = cd
    filters = trigger.get("filters")
    if isinstance(filters, Mapping):
        clean_filters = {str(k).strip(): str(v).strip() for k, v in filters.items() if str(k).strip() and str(v or "").strip()}
        if clean_filters:
            out["filters"] = clean_filters
    cond = trigger.get("condition")
    if isinstance(cond, Mapping) and str(cond.get("event") or "").strip() in EVENT_KINDS:
        out["condition"] = dict(cond)
    return out


def validate_trigger(trigger_kind: str, trigger: Mapping[str, Any]) -> dict[str, Any]:
    if trigger_kind not in TRIGGER_KINDS:
        raise ValueError(f"Trigger kind must be one of {', '.join(TRIGGER_KINDS)}.")
    if trigger_kind == "manual":
        return _attach_common_trigger_opts({}, trigger)
    if trigger_kind == "schedule":
        cadence = str(trigger.get("cadence") or "").strip()
        if cadence not in CADENCES:
            raise ValueError(f"Schedule cadence must be one of {', '.join(CADENCES)}.")
        if cadence == "hourly":
            every_h = int(trigger.get("every_hours") or 1)
            if every_h < 1 or every_h > 168:
                raise ValueError("Hourly interval must be between 1 and 168 hours.")
            return _attach_common_trigger_opts({"cadence": "hourly", "every_hours": every_h}, trigger)
        hour = int(trigger.get("hour", 8))
        minute = int(trigger.get("minute", 0))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("Schedule hour must be 0-23 and minute 0-59.")
        out: dict[str, Any] = {"cadence": cadence, "hour": hour, "minute": minute}
        if cadence == "weekly":
            wd = str(trigger.get("weekday") or "").lower()
            if wd not in WEEKDAYS:
                raise ValueError("Weekly schedule needs a weekday (monday through sunday).")
            out["weekday"] = wd
        elif cadence == "custom_days":
            days = _normalize_days(trigger.get("days"))
            if not days:
                raise ValueError("Custom days schedule needs at least one weekday.")
            out["days"] = days
        elif cadence == "monthly":
            day = int(trigger.get("day") or 1)
            if not (1 <= day <= 28):
                raise ValueError("Monthly day must be between 1 and 28.")
            out["day"] = day
        return _attach_common_trigger_opts(out, trigger)
    # event
    ev = str(trigger.get("event") or "").strip()
    if ev not in EVENT_KINDS:
        raise ValueError(f"Event trigger must be one of {', '.join(EVENT_KINDS)}.")
    if ev in ("mail_from", "teams_from"):
        sender = str(trigger.get("sender") or "").strip()
        subject = str(trigger.get("subject") or "").strip()
        keyword = str(trigger.get("keyword") or "").strip()
        if not sender and not subject and not keyword:
            kind_name = "mail" if ev == "mail_from" else "Teams"
            raise ValueError(f"A {kind_name} event workflow must name a sender or subject filter.")
        out = {"event": ev, "sender": sender}
        if subject:
            out["subject"] = subject
        if keyword:
            out["keyword"] = keyword
        return _attach_common_trigger_opts(out, trigger)
    if ev == "po_late":
        supplier = str(trigger.get("supplier") or "").strip()
        out = {"event": "po_late"}
        if supplier:
            out["supplier"] = supplier
        if trigger.get("days_late") not in (None, ""):
            dl = int(trigger["days_late"])
            if dl < 0 or dl > 365:
                raise ValueError("days_late must be between 0 and 365.")
            if dl > 0:
                out["days_late"] = dl
        return _attach_common_trigger_opts(out, trigger)
    if ev == "qc_hold":
        product = str(trigger.get("product") or "").strip()
        out = {"event": "qc_hold"}
        if product:
            out["product"] = product
        return _attach_common_trigger_opts(out, trigger)
    if ev in ("sales_order_created", "shipment_posted", "invoice_overdue", "customer_change"):
        customer = str(trigger.get("customer") or "").strip()
        keyword = str(trigger.get("keyword") or "").strip()
        out = {"event": ev}
        if customer:
            out["customer"] = customer
        if keyword:
            out["keyword"] = keyword
        return _attach_common_trigger_opts(out, trigger)
    if ev in ("supplier_invoice_received", "receipt_posted"):
        supplier = str(trigger.get("supplier") or "").strip()
        out = {"event": ev}
        if supplier:
            out["supplier"] = supplier
        return _attach_common_trigger_opts(out, trigger)
    if ev == "batch_released":
        product = str(trigger.get("product") or "").strip()
        out = {"event": ev}
        if product:
            out["product"] = product
        return _attach_common_trigger_opts(out, trigger)
    if ev == "sharepoint_updated":
        out = {"event": ev}
        for k in ("keyword", "folder", "site"):
            v = str(trigger.get(k) or "").strip()
            if v:
                out[k] = v
        return _attach_common_trigger_opts(out, trigger)
    if ev == "metric_threshold":
        out = {"event": ev}
        for k in ("metric", "threshold", "operator", "op", "direction", "customer", "keyword"):
            v = str(trigger.get(k) or "").strip()
            if v:
                out[k] = v
        return _attach_common_trigger_opts(out, trigger)
    if ev == "custom":
        cond = str(trigger.get("condition") or "").strip()
        if not cond:
            raise ValueError("A custom event trigger must describe the condition to watch.")
        if len(cond) > 500:
            raise ValueError("Custom condition must be 500 characters or fewer.")
        try:
            every_h = int(trigger.get("check_every_hours") or 1)
        except (TypeError, ValueError) as exc:
            raise ValueError("check_every_hours must be a whole number between 1 and 168.") from exc
        if not (1 <= every_h <= 168):
            raise ValueError("check_every_hours must be between 1 and 168 hours.")
        out = {"event": "custom", "condition": cond, "check_every_hours": every_h}
        return _attach_common_trigger_opts(out, trigger)
    return _attach_common_trigger_opts({"event": ev}, trigger)


def _routine_event_trigger(trig_raw: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """Map a mined ``chain`` routine trigger to a valid ``EVENT_KINDS`` trigger when its event
    cleanly matches a supported workflow event; return None so the caller falls back to manual."""
    raw_ev = str(trig_raw.get("event") or "").strip().lower()
    if not raw_ev:
        return None
    tail = raw_ev.split(":", 1)[-1].strip()
    aliases = {
        "po_late": "po_late",
        "late_po": "po_late",
        "qc_hold": "qc_hold",
        "quality_hold": "qc_hold",
        "mail_from": "mail_from",
        "teams_from": "teams_from",
        "mc_question": "mc_question",
        "sales_order_created": "sales_order_created",
        "shipment_posted": "shipment_posted",
        "supplier_invoice_received": "supplier_invoice_received",
        "invoice_overdue": "invoice_overdue",
        "receipt_posted": "receipt_posted",
        "batch_released": "batch_released",
    }
    mapped = aliases.get(tail) or aliases.get(raw_ev)
    if not mapped:
        return None
    cand: dict[str, Any] = {"event": mapped}
    for key in ("sender", "subject", "supplier", "product", "customer"):
        val = str(trig_raw.get(key) or "").strip()
        if val:
            cand[key] = val
    try:
        return validate_trigger("event", cand)
    except ValueError:
        return None


def from_routine(row: Mapping[str, Any]) -> dict[str, Any]:
    """Build workflow fields from a mined ``assist.routines`` row."""
    from operating import assist_routines as ar
    kind = ar.routine_title_label(str(row.get("kind") or "routine"))
    trig_raw = row.get("trigger") or {}
    desc = str(row.get("description") or "").strip()
    relation = str(trig_raw.get("relation") or "")
    if relation == "clock" and trig_raw.get("weekday") in _SHORT_TO_WEEKDAY:
        wd = _SHORT_TO_WEEKDAY[str(trig_raw["weekday"])]
        trigger_kind = "schedule"
        trigger: dict[str, Any] = {"cadence": "weekly", "weekday": wd, "hour": 8, "minute": 0}
        name = f"Weekly {kind} ({wd.capitalize()})"
        instruction = desc or f"Prepare my regular {kind} work for this {wd.capitalize()}, reading open records and drafting any needed messages or entries."
    else:
        prior_raw = str(trig_raw.get("event") or "").split(":", 1)[-1]
        prior = ar.routine_title_label(prior_raw) if prior_raw else ""
        ev_trigger = _routine_event_trigger(trig_raw) if isinstance(trig_raw, Mapping) else None
        if ev_trigger is not None:
            trigger_kind = "event"
            trigger = ev_trigger
        else:
            trigger_kind = "manual"
            trigger = {}
        name = f"Routine: {kind}" + (f" after {prior}" if prior else "")
        instruction = desc or (f"Prepare my usual {kind} step after {prior}, checking the relevant records and drafting changes for my approval."
                               if prior else f"Prepare my usual {kind} work for my approval.")
    return {"name": name, "instruction": instruction, "trigger_kind": trigger_kind, "trigger": trigger,
            "source_kind": "routine", "source_ref": str(row.get("routine_id") or "")}


# ----------------------------------------------------------------------------- schedule math

def _as_utc(at: dt.datetime) -> dt.datetime:
    return at.astimezone(dt.timezone.utc) if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)


def _matches_day(trigger: Mapping[str, Any], day: dt.date) -> bool:
    cadence = trigger.get("cadence")
    if cadence == "daily":
        return True
    if cadence == "weekdays":
        return day.weekday() < 5
    if cadence == "weekly":
        return WEEKDAYS[day.weekday()] == trigger.get("weekday", "monday")
    if cadence == "custom_days":
        days = trigger.get("days") or []
        return WEEKDAYS[day.weekday()] in days
    if cadence == "monthly":
        target = int(trigger.get("day") or 1)
        if target == 1:
            first = day.replace(day=1)
            while first.weekday() >= 5:
                first += dt.timedelta(days=1)
            return day == first
        return day.day == target
    return False


def next_due(trigger_kind: str, trigger: Mapping[str, Any], after: dt.datetime) -> Optional[dt.datetime]:
    """First scheduled run strictly after ``after`` (UTC); None for non-schedule workflows.
    Every cadence (including ``hourly`` / ``every_hours``) aligns to US Eastern (``America/New_York``)."""
    if trigger_kind != "schedule":
        return None
    after_utc = _as_utc(after)
    cadence = trigger.get("cadence")
    if cadence == "hourly":
        every = max(1, int(trigger.get("every_hours") or 1))
        # Step hour-by-hour in UTC (monotonic across DST) and check local US Eastern hour
        cur = after_utc.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
        for _ in range(max(168, every * 2 + 24)):
            local_h = cur.astimezone(EASTERN).hour
            if local_h % every == 0 and in_active_window(trigger, cur):
                return cur
            cur += dt.timedelta(hours=1)
        return None
    hour, minute = int(trigger.get("hour", 8)), int(trigger.get("minute", 0))
    local = after_utc.astimezone(EASTERN)
    day = local.date()
    for _ in range(400):
        candidate = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=EASTERN)
        if candidate > local and _matches_day(trigger, day):
            cand_utc = candidate.astimezone(dt.timezone.utc)
            if in_active_window(trigger, cand_utc):
                return cand_utc
        day += dt.timedelta(days=1)
    return None


def due_slot(trigger: Mapping[str, Any], active_since: dt.datetime, now: dt.datetime) -> Optional[dt.datetime]:
    """Latest scheduled slot in ``(active_since, now]`` (UTC), aligned to US Eastern, or None."""
    since_utc, now_utc = _as_utc(active_since), _as_utc(now)
    if now_utc <= since_utc:
        return None
    cadence = trigger.get("cadence")
    if cadence == "hourly":
        every = max(1, int(trigger.get("every_hours") or 1))
        cur = now_utc.replace(minute=0, second=0, microsecond=0)
        while cur > since_utc:
            if cur <= now_utc and cur.astimezone(EASTERN).hour % every == 0 and in_active_window(trigger, cur):
                return cur
            cur -= dt.timedelta(hours=1)
        return None
    hour, minute = int(trigger.get("hour", 8)), int(trigger.get("minute", 0))
    local_now = now_utc.astimezone(EASTERN)
    local_since = since_utc.astimezone(EASTERN)
    day = local_now.date()
    earliest = local_since.date() - dt.timedelta(days=1)
    while day >= earliest:
        if _matches_day(trigger, day):
            slot = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=EASTERN)
            if local_since < slot <= local_now:
                slot_utc = slot.astimezone(dt.timezone.utc)
                if in_active_window(trigger, slot_utc):
                    return slot_utc
        day -= dt.timedelta(days=1)
    return None


# ----------------------------------------------------------------------------- append-only log & fold

def append(pg: Any, workflow_id: str, person: str, what: str, detail: Optional[Mapping[str, Any]] = None) -> None:
    if what not in WHATS:
        raise ValueError(f"unknown workflow log row {what!r}")
    pg.execute(
        f"INSERT INTO {TABLE} (workflow_id, person, what, detail) VALUES (%s, %s, %s, %s)",
        (workflow_id, person, what, json.dumps(dict(detail or {}), default=str)),
    )


def create(
    pg: Any,
    person: str,
    *,
    name: str,
    instruction: str,
    trigger_kind: str,
    trigger: Mapping[str, Any],
    source_kind: str = "plain_language",
    source_ref: str = "",
    autonomy_mode: str = "confirm",
) -> str:
    """Create a workflow (append one ``created`` row). No per-person count cap."""
    clean_name = mask_served(" ".join(str(name or "").split()))
    clean_instr = mask_served(" ".join(str(instruction or "").split()))
    if not clean_instr:
        raise ValueError("A workflow needs an instruction saying what Assist should prepare.")
    if len(clean_instr) > aj.TEXT_CHARS:
        raise ValueError(f"A workflow instruction is at most {aj.TEXT_CHARS} characters.")
    if not clean_name:
        clean_name = clean_instr
    if source_kind not in SOURCE_KINDS:
        raise ValueError(f"source_kind must be one of {', '.join(SOURCE_KINDS)}.")
    clean_autonomy = normalize_autonomy_mode(autonomy_mode)
    clean_trigger = validate_trigger(trigger_kind, trigger)
    wid = new_workflow_id()
    append(pg, wid, person, "created", {
        "name": clean_name, "instruction": clean_instr,
        "trigger_kind": trigger_kind, "trigger": clean_trigger,
        "source_kind": source_kind, "source_ref": str(source_ref or ""),
        "autonomy_mode": clean_autonomy,
    })
    return wid


def rows_of(pg: Any, workflow_id: str) -> list[dict[str, Any]]:
    cur = pg.execute(
        f"SELECT seq, workflow_id, person, at, what, detail FROM {TABLE} WHERE workflow_id = %s ORDER BY seq",
        (workflow_id,),
    )
    return [dict(zip(("seq", "workflow_id", "person", "at", "what", "detail"), r)) for r in cur.fetchall()]


def workflows_of(pg: Any, person_ids: Sequence[str], *, include_deleted: bool = False) -> list[dict[str, Any]]:
    """Every workflow of the given person(s), newest first. No cap. Excludes deleted workflows by default."""
    ids = [r[0] for r in pg.execute(
        f"SELECT workflow_id FROM {TABLE} WHERE what = 'created' AND person = ANY(%s) ORDER BY seq DESC",
        (list(person_ids),),
    ).fetchall()]
    if not ids:
        return []
    cur = pg.execute(
        f"SELECT seq, workflow_id, person, at, what, detail FROM {TABLE} WHERE workflow_id = ANY(%s) ORDER BY seq",
        (ids,),
    )
    by: dict[str, list[dict[str, Any]]] = {i: [] for i in ids}
    for r in cur.fetchall():
        by[r[1]].append(dict(zip(("seq", "workflow_id", "person", "at", "what", "detail"), r)))
    folded = [fold(by[i]) for i in ids if by[i]]
    return folded if include_deleted else [w for w in folded if not w.get("deleted")]


def _active_workflow_ids(pg: Any) -> list[str]:
    """Workflow IDs whose latest lifecycle event leaves them ``active`` (has a ``created``
    row, has never been ``stopped``, and latest lifecycle state is ``created`` or ``resumed``)."""
    rows = pg.execute(
        f"WITH latest AS ("
        f"  SELECT DISTINCT ON (workflow_id) workflow_id, what "
        f"  FROM {TABLE} "
        f"  WHERE what IN ('created', 'paused', 'auto_paused', 'resumed', 'stopped') "
        f"  ORDER BY workflow_id, seq DESC"
        f") "
        f"SELECT l.workflow_id FROM latest l "
        f"WHERE l.what IN ('created', 'resumed') "
        f"  AND EXISTS (SELECT 1 FROM {TABLE} c WHERE c.workflow_id = l.workflow_id AND c.what = 'created') "
        f"  AND NOT EXISTS (SELECT 1 FROM {TABLE} s WHERE s.workflow_id = l.workflow_id AND s.what = 'stopped') "
        f"ORDER BY l.workflow_id"
    ).fetchall()
    return [str(r[0]) for r in rows]


def active_workflows(pg: Any) -> list[dict[str, Any]]:
    """Load and fold ONLY currently active workflows (never touches stopped/paused/deleted
    workflows when evaluating ``tick()``)."""
    ids = _active_workflow_ids(pg)
    if not ids:
        return []
    cur = pg.execute(
        f"SELECT seq, workflow_id, person, at, what, detail FROM {TABLE} "
        f"WHERE workflow_id = ANY(%s) ORDER BY seq",
        (ids,),
    )
    by: dict[str, list[dict[str, Any]]] = {i: [] for i in ids}
    for r in cur.fetchall():
        by[str(r[1])].append(dict(zip(("seq", "workflow_id", "person", "at", "what", "detail"), r)))
    return [
        wf for i in ids
        if by[i] and any(x["what"] == "created" for x in by[i])
        for wf in (fold(by[i]),)
        if wf["status"] == "active"
    ]


def all_workflows(pg: Any) -> list[dict[str, Any]]:
    cur = pg.execute(f"SELECT seq, workflow_id, person, at, what, detail FROM {TABLE} ORDER BY seq")
    by: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for r in cur.fetchall():
        row = dict(zip(("seq", "workflow_id", "person", "at", "what", "detail"), r))
        wid = row["workflow_id"]
        if wid not in by:
            by[wid] = []
            order.append(wid)
        by[wid].append(row)
    return [fold(by[i]) for i in order if any(x["what"] == "created" for x in by[i])]


def _parse_ts(v: Any) -> Optional[dt.datetime]:
    if isinstance(v, dt.datetime):
        return _as_utc(v)
    if isinstance(v, str) and v:
        try:
            return _as_utc(dt.datetime.fromisoformat(v))
        except ValueError:
            return None
    return None


def fold(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Fold append-only ``assist.workflow_log`` rows into one workflow's current state."""
    first = next((r for r in rows if r["what"] == "created"), None)
    if first is None:
        raise ValueError("a workflow has no created row")
    d0 = first["detail"] or {}
    created_at = _parse_ts(first["at"]) or dt.datetime.now(dt.timezone.utc)
    out: dict[str, Any] = {
        "workflow_id": first["workflow_id"],
        "person": first["person"],
        "name": str(d0.get("name") or ""),
        "instruction": str(d0.get("instruction") or ""),
        "trigger_kind": str(d0.get("trigger_kind") or "manual"),
        "trigger": dict(d0.get("trigger") or {}),
        "source_kind": str(d0.get("source_kind") or "plain_language"),
        "source_ref": str(d0.get("source_ref") or ""),
        "status": "active",
        "autonomy_mode": normalize_autonomy_mode(d0.get("autonomy_mode") or "confirm"),
        "deleted": False,
        "pause_reason": "",
        "created_at": created_at,
        "updated_at": created_at,
        "active_since": created_at,
        "runs": [],
        "fired_keys": set(),
        "reconciled_jobs": set(),
        "consecutive_failures": 0,
        "backoff_until": None,
        "last_error": "",
        "last_fired_at": None,
    }
    for r in rows:
        w = r["what"]
        d = r["detail"] or {}
        at = _parse_ts(r["at"]) or created_at
        if w == "updated":
            for k in ("name", "instruction", "trigger_kind"):
                if k in d and d[k] is not None:
                    out[k] = str(d[k])
            if "trigger" in d and isinstance(d["trigger"], Mapping):
                out["trigger"] = dict(d["trigger"])
            if "autonomy_mode" in d and d["autonomy_mode"] is not None:
                out["autonomy_mode"] = normalize_autonomy_mode(d["autonomy_mode"], default=out["autonomy_mode"])
            out["updated_at"] = at
            out["active_since"] = at
            out["consecutive_failures"] = 0
            out["backoff_until"] = None
            out["last_error"] = ""
            if out["status"] == "paused" and out["pause_reason"] == "paused_after_failures":
                out["pause_reason"] = ""
        elif w == "paused":
            if out["status"] != "stopped":
                out["status"] = "paused"
                out["pause_reason"] = str(d.get("reason") or "paused_by_person")
                out["updated_at"] = at
        elif w == "auto_paused":
            if out["status"] == "active":
                out["status"] = "paused"
                out["pause_reason"] = str(d.get("reason") or "paused_after_failures")
                out["last_error"] = str(d.get("message") or out["last_error"])
                out["updated_at"] = at
        elif w == "resumed":
            if out["status"] != "stopped":
                out["status"] = "active"
                out["pause_reason"] = ""
                out["active_since"] = at
                out["updated_at"] = at
                out["consecutive_failures"] = 0
                out["backoff_until"] = None
                out["last_error"] = ""
        elif w == "stopped":
            out["status"] = "stopped"
            if d.get("deleted") is True:
                out["deleted"] = True
                out["pause_reason"] = "deleted_by_person"
            elif not out["deleted"]:
                out["pause_reason"] = "stopped_by_person"
            out["updated_at"] = at
        elif w in ("fired", "run_now"):
            jid = str(d.get("job_id") or "")
            dk = str(d.get("dedupe_key") or "")
            if dk:
                out["fired_keys"].add(dk)
            out["last_fired_at"] = at
            if w == "run_now":
                out["consecutive_failures"] = 0
                out["backoff_until"] = None
            if jid:
                out["runs"].append({"job_id": jid, "at": at, "kind": w,
                                    "trigger_note": str(d.get("trigger_note") or ""), "dedupe_key": dk})
        elif w == "run_succeeded":
            jid = str(d.get("job_id") or "")
            if jid:
                out["reconciled_jobs"].add(jid)
            out["consecutive_failures"] = 0
            out["backoff_until"] = None
            out["last_error"] = ""
        elif w == "run_failed":
            jid = str(d.get("job_id") or "")
            if jid:
                out["reconciled_jobs"].add(jid)
            out["consecutive_failures"] = int(d.get("consecutive_failures") or (out["consecutive_failures"] + 1))
            out["backoff_until"] = _parse_ts(d.get("backoff_until"))
            out["last_error"] = str(d.get("message") or d.get("reason") or "The last run failed.")
    out["runs"].reverse()          # newest first
    out["trigger_summary"] = describe_trigger(out["trigger_kind"], out["trigger"])
    return out


def routines_of(pg: Any, person_ids: Sequence[str]) -> list[dict[str, Any]]:
    """The person's mined routines from ``assist.routines`` (ordered by mined acts desc, no cap).
    Filters out low-signal blank clock-only messaging tautologies with zero validated acts and
    synthesizes concrete plain-English descriptions for validated routines with blank descriptions."""
    from operating import assist_routines as ar
    try:
        cur = pg.execute(
            "SELECT routine_id, scope, kind, trigger, description, mined, validated, status "
            "FROM assist.routines WHERE scope = ANY(%s) ORDER BY coalesce((mined->>'acts')::int, 0) DESC, routine_id",
            (list(person_ids),),
        )
    except Exception as exc:  # noqa: BLE001 - missing table or no grant: surface cleanly
        if is_missing_table(exc) or getattr(exc, "sqlstate", None) == "42501":
            LOG.info("assist workflows: assist.routines unavailable (%s)", exc)
            return []
        raise
    cols = ("routine_id", "scope", "kind", "trigger", "description", "mined", "validated", "status")
    out: list[dict[str, Any]] = []
    for r in cur.fetchall():
        row = dict(zip(cols, r))
        if ar.is_low_signal_routine(row):
            continue
        if not str(row.get("description") or "").strip():
            row["description"] = ar.synthesize_description(row)
        out.append(row)
    return out


@contextmanager
def _tx(pg: Any) -> Iterator[None]:
    """Wrap multi-statement workflow operations atomically without committing a caller's
    non-autocommit transaction: on autocommit connections this opens a transaction; on
    non-autocommit connections it ensures the caller's transaction is open and uses a
    savepoint so the caller retains full commit/rollback control."""
    tx = getattr(pg, "transaction", None)
    if not callable(tx):
        yield
        return
    if not getattr(pg, "autocommit", True):
        info = getattr(pg, "info", None)
        status = getattr(info, "transaction_status", None)
        if getattr(status, "name", None) == "IDLE" or status == 0:
            pg.execute("SELECT 1")
    with tx():
        yield


WF_LOCK_NS = 41051   # two-arg pg_advisory_xact_lock(ns, key) namespace (objsubid=2, disjoint from 1-arg locks)


def wf_lock_key(workflow_id: str) -> tuple[int, int]:
    """Two-arg advisory lock key ``(ns, key)`` disjoint from 1-arg ``assist_job.lock_key``."""
    return (WF_LOCK_NS, int(workflow_id, 16) & 0x7FFFFFFF)


def _lock_workflow(pg: Any, workflow_id: str) -> None:
    if callable(getattr(pg, "transaction", None)):
        pg.execute("SELECT pg_advisory_xact_lock(%s, %s)", wf_lock_key(workflow_id))


def _like_contains(value: str) -> str:
    """Escape LIKE wildcards (``\\``, ``%``, ``_``) before wrapping in ``%...%`` for ``ESCAPE '\\'``."""
    escaped = value.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _insert_wf(pg: Any, workflow_id: str, person: str, what: str, detail: Optional[Mapping[str, Any]] = None) -> None:
    if what not in WHATS:
        raise ValueError(f"unknown workflow log row {what!r}")
    pg.execute(
        f"INSERT INTO {TABLE} (workflow_id, person, what, detail) VALUES (%s, %s, %s, %s)",
        (workflow_id, person, what, json.dumps(dict(detail or {}), default=str)),
    )


def _insert_job(pg: Any, job_id: str, person: str, what: str, detail: Optional[Mapping[str, Any]] = None) -> None:
    """A workflow's own rows in the job log: a job it requests came from a workflow."""
    aj.insert_row(pg, job_id, person, what, detail, "workflow" if what == "requested" else None)


def update_workflow(
    pg: Any,
    wf: Mapping[str, Any],
    *,
    name: Optional[str] = None,
    instruction: Optional[str] = None,
    trigger_kind: Optional[str] = None,
    trigger: Optional[Mapping[str, Any]] = None,
    autonomy_mode: Optional[str] = None,
) -> None:
    """Atomically edit a non-stopped, non-deleted workflow under its advisory lock."""
    wid, person = str(wf["workflow_id"]), str(wf["person"])
    with _tx(pg):
        _lock_workflow(pg, wid)
        fresh = fold(rows_of(pg, wid))
        if fresh.get("deleted") or fresh["status"] == "stopped":
            raise ValueError("A stopped workflow cannot be edited.")
        clean_name = mask_served(" ".join((name if name is not None else fresh["name"]).split()))
        clean_instr = mask_served(" ".join((instruction if instruction is not None else fresh["instruction"]).split()))
        if not clean_instr:
            raise ValueError("A workflow needs an instruction.")
        if len(clean_instr) > aj.TEXT_CHARS:
            raise ValueError(f"A workflow instruction is at most {aj.TEXT_CHARS} characters.")
        t_kind = trigger_kind or fresh["trigger_kind"]
        t_val = trigger if trigger is not None else fresh["trigger"]
        clean_trig = validate_trigger(t_kind, t_val)
        clean_autonomy = normalize_autonomy_mode(
            autonomy_mode if autonomy_mode is not None else fresh.get("autonomy_mode", "confirm")
        )
        _insert_wf(pg, wid, person, "updated", {
            "name": clean_name or clean_instr,
            "instruction": clean_instr,
            "trigger_kind": t_kind,
            "trigger": clean_trig,
            "autonomy_mode": clean_autonomy,
        })


def stop_workflow(pg: Any, wf: Mapping[str, Any], *, deleted: bool = False) -> list[str]:
    """Stop the workflow permanently (and optionally mark it deleted so it leaves the list) and append
    ``stop`` to any live job belonging to it, serialized against concurrent ``tick`` fires in one transaction.
    Returns the live job ids asked to stop."""
    wid, person = str(wf["workflow_id"]), str(wf["person"])
    stopped_jobs: list[str] = []
    with _tx(pg):
        _lock_workflow(pg, wid)
        fresh = fold(rows_of(pg, wid))
        if deleted:
            if not fresh.get("deleted"):
                _insert_wf(pg, wid, person, "stopped", {"by": "person", "deleted": True})
        elif fresh["status"] != "stopped":
            _insert_wf(pg, wid, person, "stopped", {"by": "person"})
        for run in fresh.get("runs") or ():
            jid = run["job_id"]
            jrows = aj.rows_of(pg, jid)
            if not jrows:
                continue
            state = aj.fold(jrows)
            if state["status"] in ("queued", "running") and not state["stop_asked"]:
                _insert_job(pg, jid, person, "stop", {"by": "workflow_stop", "workflow_id": wid})
                stopped_jobs.append(jid)
    return stopped_jobs


def delete_workflow(pg: Any, wf: Mapping[str, Any]) -> list[str]:
    """Delete a workflow cleanly (append-only ``stopped`` with ``deleted: true``) and stop any live jobs."""
    return stop_workflow(pg, wf, deleted=True)


def trigger_run_now(pg: Any, wf: Mapping[str, Any]) -> str:
    """Run any non-stopped workflow immediately on demand: atomically creates one ``assist.job_log`` job
    and logs ``run_now``."""
    wid, person = str(wf["workflow_id"]), str(wf["person"])
    jid = aj.new_job_id()
    text = mask_served(str(wf["instruction"]))
    with _tx(pg):
        _lock_workflow(pg, wid)
        fresh = fold(rows_of(pg, wid))
        if fresh["status"] == "stopped":
            raise ValueError("This workflow was stopped. Create a new workflow to run it again.")
        _insert_job(pg, jid, person, "requested", {
            "text": text, "workflow_id": wid, "workflow_name": fresh["name"],
            "trigger_note": "Run on demand",
        })
        _insert_wf(pg, wid, person, "run_now", {"job_id": jid, "trigger_note": "Run on demand"})
    return jid


# ----------------------------------------------------------------------------- worker tick (triggers & backoff)

def _job_states(pg: Any, job_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    if not job_ids:
        return {}
    cur = pg.execute(
        f"SELECT seq, job_id, person, at, what, detail, origin FROM {aj.TABLE} WHERE job_id = ANY(%s) ORDER BY seq",
        (list(job_ids),),
    )
    by: dict[str, list[dict[str, Any]]] = {}
    for r in cur.fetchall():
        row = dict(zip(aj._COLS, r))
        by.setdefault(row["job_id"], []).append(row)
    return {jid: aj.fold(rows) for jid, rows in by.items() if any(x["what"] == "requested" for x in rows)}


def _reconcile_one(pg: Any, wf: dict[str, Any], states: Mapping[str, dict[str, Any]], now: dt.datetime) -> dict[str, Any]:
    """Reconcile finished/failed jobs back onto the workflow log so failure streaks back off and never spin."""
    wid, person = wf["workflow_id"], wf["person"]
    failures = int(wf["consecutive_failures"])
    changed = False
    for run in reversed(wf["runs"]):            # oldest to newest
        jid = run["job_id"]
        if jid in wf["reconciled_jobs"]:
            continue
        st = states.get(jid)
        if st is None or st["status"] in LIVE_JOB_STATES:
            continue
        if st["status"] in ("finished", "stopped"):
            append(pg, wid, person, "run_succeeded", {"job_id": jid, "job_status": st["status"]})
            failures = 0
            changed = True
        elif st["status"] == "failed":
            failures += 1
            delay = backoff_seconds(failures)
            until = now + dt.timedelta(seconds=delay)
            msg = st.get("message") or st.get("reason") or "The job failed."
            append(pg, wid, person, "run_failed", {
                "job_id": jid, "reason": st.get("reason") or "failed", "message": msg,
                "consecutive_failures": failures, "backoff_until": until.isoformat(),
            })
            changed = True
            if failures >= AUTO_PAUSE_FAILURES and wf["status"] == "active":
                append(pg, wid, person, "auto_paused", {
                    "reason": "paused_after_failures", "consecutive_failures": failures, "last_job_id": jid,
                    "message": f"Paused automatically after {failures} failed runs in a row. Resume or edit to try again.",
                })
    return fold(rows_of(pg, wid)) if changed else wf


def _person_mailboxes(pg: Any, person: str) -> list[str]:
    """The person's own mailbox addresses/keys for scoping ``mail_from`` events.
    Each optional table probe runs in a savepoint when inside a transaction so a permission denial
    (e.g. ``plx_api`` on ``biz.mailbox_owners``) never aborts the surrounding transaction."""
    found = {person.lower()}
    try:
        with _subtx(pg):
            rows = pg.execute("SELECT mailbox, addrs FROM biz.mailbox_owners WHERE lower(mailbox) = lower(%s)",
                              (person,)).fetchall()
        for mb, addrs in rows:
            if mb:
                found.add(str(mb).lower())
            for a in (addrs or ()):
                if a:
                    found.add(str(a).lower())
    except Exception as exc:  # noqa: BLE001 - mailbox_owners absent or restricted to plx_api
        if not is_missing_table(exc):
            LOG.debug("assist workflows: mailbox_owners read skipped (%s)", type(exc).__name__)
    try:
        with _subtx(pg):
            staff_rows = pg.execute(
                "SELECT person_id, email FROM biz.staff "
                "WHERE lower(coalesce(person_id, '')) = lower(%s) OR lower(coalesce(email, '')) = lower(%s)",
                (person, person),
            ).fetchall()
        for pid, email in staff_rows or ():
            if pid:
                found.add(str(pid).strip().lower())
            if email:
                found.add(str(email).strip().lower())
    except Exception:  # noqa: BLE001 - biz.staff optional in minimal fixtures
        pass
    return sorted(found)


_TEAMS_AUTHOR_SQL = (
    "coalesce(nullif(btrim(t.author), ''), "
    "CASE WHEN pg_input_is_valid(t.sender, 'json') AND left(btrim(t.sender), 1) = '{' "
    "THEN nullif(btrim((t.sender)::json->>'display_name'), '') END)"
)


def _load_teams_chat_acls(state_dir: Optional[str | Path]) -> Optional[dict[str, dict[str, Any]]]:
    """Read Teams chat ACLs (including ``history_start``) from the local capture store when available.
    Returns None when no Teams capture store exists at ``state_dir``; returns ``{}`` (fail closed) if a
    store exists on disk but cannot be read."""
    raw = state_dir or os.environ.get("PLX_STATE_DIR")
    if not raw:
        return None
    from integrations.capture_teams import CHAT_KIND, DB_FILE, STORE_DIR
    db_path = Path(raw) / STORE_DIR / DB_FILE
    if not db_path.is_file():
        return None
    out: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT unit, acl FROM unit_acl WHERE kind = ?", (CHAT_KIND.name,)
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - unreadable capture store fails closed for Teams chats
        LOG.warning("assist workflows: Teams chat ACL store unreadable (%s)", exc)
        return {}
    for unit, raw_acl in rows:
        if not isinstance(unit, str):
            continue
        try:
            parsed = json.loads(raw_acl)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, Mapping):
            out[unit] = dict(parsed)
    return out


def _teams_history_allows(
    chat_acls: Mapping[str, Mapping[str, Any]],
    audience_key: str,
    created_at: Any,
    identities: set[str],
) -> bool:
    """True only when the chat's captured ACL admits at least one of ``identities`` at ``created_at``."""
    acl = chat_acls.get(audience_key)
    if acl is None:
        return False
    from integrations.capture_teams import _history_acl
    ts = _as_utc(created_at).strftime("%Y-%m-%dT%H:%M:%S.%fZ") if isinstance(created_at, dt.datetime) else created_at
    shown = _history_acl(acl, {"created_at": ts})
    allowed = {str(i).strip().lower() for i in (shown.get("identities") or ()) if isinstance(i, str)}
    return bool(identities & allowed)


BUSINESS_EVENT_KINDS: frozenset[str] = frozenset({
    "po_late",
    "receipt_posted",
    "qc_hold",
    "batch_released",
    "supplier_invoice_received",
    "invoice_overdue",
    "customer_change",
    "metric_threshold",
    "sales_order_created",
    "shipment_posted",
})


def _door_for(pg: Any, person: str, *, state_dir: Optional[str | Path] = None) -> WorkflowDoor:
    """Resolve the person's real business-event access door (owner 11-17 rule + ``biz.access_classes``)."""
    return workflow_door(pg, person, mailboxes=_person_mailboxes(pg, person), state_dir=state_dir)


def _match_own_alerts(
    pg: Any,
    *,
    since: dt.datetime,
    filter_text: str,
    record_type: str,
    dk_prefix: str,
    note_prefix: str,
    instr: str,
    door: WorkflowDoor,
) -> list[tuple[str, str, str]]:
    """The workflow owner's own open model alerts (``alert_judge``, rule ``model_alert``:
    the model's judgement of what changed, private to them) raised since ``since`` on a
    record of ``record_type``, through their door. The fixed-threshold rules these triggers
    read before are retired (12-09)."""
    if not door.authorized:
        return []
    from operating import alert_judge
    cols = _table_columns(pg, "biz", "alerts")
    door_sql, door_params = door.alert_sql(cols, alias="a")
    me = sorted({str(i).strip().lower() for i in (door.identities or ()) if str(i or "").strip()}
                | ({str(door.person).strip().lower()} if door.person else set()))
    sql = (
        "SELECT a.handle, a.why, a.first_seen FROM biz.alerts a "
        "WHERE a.rule = %s AND a.state = 'open' AND a.private IS TRUE "
        "AND lower(a.concerns) = ANY(%s) AND a.first_seen >= %s "
        "AND EXISTS (SELECT 1 FROM biz.records r WHERE r.handle = a.handle AND r.type = %s) "
        "AND NOT EXISTS (SELECT 1 FROM unnest(coalesce(a.objects, '{}')) o(id) "
        "JOIN ontology.people_excluded_objects p ON p.object_id = o.id)"
        + door_sql
    )
    params: list[Any] = [alert_judge.RULE, me, since, record_type, *door_params]
    if filter_text:
        sql += " AND lower(a.why) LIKE %s ESCAPE '\\'"
        params.append(_like_contains(filter_text))
    sql += " ORDER BY a.first_seen ASC"
    out: list[tuple[str, str, str]] = []
    for handle, why, first_seen in pg.execute(sql, params).fetchall():
        day = _as_utc(first_seen).date().isoformat() if isinstance(first_seen, dt.datetime) else str(first_seen)
        dk = f"{dk_prefix}:{handle}:{day}"
        note = f"{note_prefix}: {why}"
        out.append((dk, note, f"{note} [record {handle}]. {instr}"))
    return out


def _match_late_pos(
    pg: Any, *, since: dt.datetime, filter_text: str, instr: str, door: WorkflowDoor,
) -> list[tuple[str, str, str]]:
    """Purchase orders past their date by the one late definition (the measure
    ``late_purchase_orders`` over ``biz.purchase_orders``: a fact, never a judgement) whose
    date passed on or after ``since``'s day, through the owner's door; ``filter_text`` narrows
    by supplier. One fire per order and date (``dk``)."""
    if not door.authorized:
        return []
    from operating.measures import where_sql
    cols = _table_columns(pg, "biz", "purchase_orders")
    door_sql, door_params = door.table_sql(cols, alias="p")
    sql = (
        "SELECT p.handle, coalesce(p.supplier_po_number, p.po_number, p.handle), "
        "coalesce(p.supplier, ''), p.days_late, (current_date - p.days_late)::text "
        "FROM biz.purchase_orders p WHERE " + where_sql("late_purchase_orders", alias="p")
        + " AND p.days_late IS NOT NULL AND current_date - p.days_late >= %s::date" + door_sql
    )
    params: list[Any] = [_as_utc(since).date(), *door_params]
    if "ai_ok" in cols:
        sql += " AND p.ai_ok IS TRUE"
    if filter_text:
        sql += " AND lower(coalesce(p.supplier, '')) LIKE %s ESCAPE '\\'"
        params.append(_like_contains(filter_text))
    sql += " ORDER BY p.days_late DESC, p.handle"
    out: list[tuple[str, str, str]] = []
    for handle, number, supplier, days, due in pg.execute(sql, params).fetchall():
        note = (f"PO {number} went late" + (f" ({supplier})" if supplier else "")
                + f": {days} days past its date {due}")
        out.append((f"po_late:{handle}:{due}", note, f"{note} [record {handle}]. {instr}"))
    return out


def _match_holds(
    pg: Any, *, since: dt.datetime, filter_text: str, instr: str, door: WorkflowDoor,
) -> list[tuple[str, str, str]]:
    """Batches on hold now (``biz.batches.on_hold``: a fact) whose current quality status was
    recorded on or after ``since`` (``ontology.object_values``: when the hold was recorded),
    through the owner's door; ``filter_text`` narrows by product. One fire per batch and
    recorded status (``dk``)."""
    if not door.authorized:
        return []
    cols = _table_columns(pg, "biz", "batches")
    door_sql, door_params = door.table_sql(cols, alias="b")
    sql = (
        "SELECT b.handle, coalesce(b.batch_code, b.lot_number, b.handle), "
        "coalesce(b.product, ''), max(v.recorded_at::timestamptz) FROM biz.batches b "
        "JOIN biz.lineage lg ON lg.view = 'batches' AND lg.handle = b.handle "
        "CROSS JOIN LATERAL unnest(lg.object_ids) x(oid) "
        "JOIN ontology.object_values v ON v.object_id = x.oid AND v.superseded_at IS NULL "
        "AND v.property = 'quality_status' "
        "WHERE b.on_hold IS TRUE AND v.recorded_at::timestamptz >= %s "
        "AND NOT EXISTS (SELECT 1 FROM ontology.people_excluded_objects px "
        "WHERE px.object_id = x.oid)" + door_sql
    )
    params: list[Any] = [since, *door_params]
    if "ai_ok" in cols:
        sql += " AND b.ai_ok IS TRUE"
    if filter_text:
        sql += " AND lower(coalesce(b.product, '')) LIKE %s ESCAPE '\\'"
        params.append(_like_contains(filter_text))
    sql += " GROUP BY 1, 2, 3 ORDER BY 4, 1"
    out: list[tuple[str, str, str]] = []
    for handle, number, product, at in pg.execute(sql, params).fetchall():
        day = _as_utc(at).date().isoformat() if isinstance(at, dt.datetime) else str(at)
        note = f"Batch {number} on QC hold" + (f" ({product})" if product else "")
        out.append((f"qc_hold:{handle}:{day}", note, f"{note} [record {handle}]. {instr}"))
    return out


def _table_columns(pg: Any, schema: str, table: str) -> set[str]:
    try:
        with _subtx(pg):
            rows = pg.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s",
                (schema, table),
            ).fetchall()
        return {str(r[0]) for r in rows}
    except Exception:  # noqa: BLE001 - non-pg fixture falls back to base columns
        return set()


def _resolve_measure_name(raw_metric: str) -> Optional[str]:
    """Resolve a user-configured metric name or label to a canonical ``operating.measures`` key."""
    cleaned = str(raw_metric or "").strip()
    if not cleaned:
        return None
    slug = re.sub(r"[^a-z0-9]+", "_", cleaned.lower()).strip("_")
    if not slug:
        return None
    try:
        from operating import measures as _measures
        catalog = _measures.measures()
    except Exception:  # noqa: BLE001 - fallback to normalized slug
        return slug
    if cleaned in catalog:
        return cleaned
    if slug in catalog:
        return slug
    low = cleaned.lower()
    for mid, meta in catalog.items():
        if str(mid).lower() == low:
            return str(mid)
        mname = str((meta or {}).get("name") or "").strip()
        if mname and (mname.lower() == low or re.sub(r"[^a-z0-9]+", "_", mname.lower()).strip("_") == slug):
            return str(mid)
    return slug


def _parse_threshold_value(raw: Any) -> tuple[Optional[float], bool]:
    """Parse numeric threshold (stripping ``$``, ``,``, whitespace, and trailing ``%``)."""
    if raw is None or isinstance(raw, bool):
        return None, False
    if isinstance(raw, (int, float)):
        return float(raw), False
    s = str(raw).strip()
    if not s:
        return None, False
    is_pct = s.endswith("%")
    num_str = s.rstrip("%").lstrip("$").replace(",", "").strip()
    try:
        return float(num_str), is_pct
    except ValueError:
        return None, False


def _normalize_metric_op(trig: Mapping[str, Any]) -> str:
    raw = str(trig.get("operator") or trig.get("op") or trig.get("direction") or "").strip().lower()
    if raw in ("lt", "<", "below", "under", "drop", "drops", "fall", "falls", "down"):
        return "lt"
    if raw in ("lte", "<=", "at_most", "max"):
        return "lte"
    if raw in ("gte", ">=", "at_least", "min"):
        return "gte"
    return "gt"


def _compare_threshold(value: float, op: str, threshold: float) -> bool:
    if op == "lt":
        return value < threshold
    if op == "lte":
        return value <= threshold
    if op == "gte":
        return value >= threshold
    return value > threshold


def _match_metric_threshold_events(
    pg: Any,
    *,
    trig: Mapping[str, Any],
    since: dt.datetime,
    instr: str,
    door: WorkflowDoor,
) -> list[tuple[str, str, str]]:
    """Evaluate a user-configured ``metric_threshold`` trigger against ``biz.measure_values``."""
    if not door.authorized:
        return []
    metric_raw = str(trig.get("metric") or "").strip()
    measure = _resolve_measure_name(metric_raw)
    thresh, is_pct = _parse_threshold_value(trig.get("threshold"))
    if not measure or thresh is None:
        return []
    cols = _table_columns(pg, "biz", "measure_values")
    if not {"measure", "period", "as_of"}.issubset(cols) or not ({"sum", "n"} & cols):
        return []
    op = _normalize_metric_op(trig)
    flt = str(trig.get("customer") or trig.get("keyword") or "").strip()
    val_expr = (
        "coalesce(sum(sum), sum(n)::numeric)" if {"sum", "n"}.issubset(cols)
        else ("sum(sum)" if "sum" in cols else "sum(n)::numeric")
    )
    dims_expr = "coalesce(dims, '{}'::jsonb)" if "dims" in cols else "'{}'::jsonb"
    door_sql, door_params = door.table_sql(cols)
    # as of the measure's last build (its stamp, migration 0110; a row's own as_of is
    # when its value last moved)
    stamped = bool(_table_columns(pg, "biz", "measure_stamps"))
    as_of = "coalesce(st.as_of, mv.as_of)" if stamped else "mv.as_of"
    sql = (
        f"SELECT measure, {dims_expr} AS d, period, {val_expr}, max({as_of}) AS last_as_of "
        f"FROM biz.measure_values mv "
        + ("LEFT JOIN biz.measure_stamps st USING (measure, version) " if stamped else "")
        + f"WHERE measure = %s AND {as_of} >= %s"
        + door_sql
    )
    params: list[Any] = [measure, since, *door_params]
    if flt and "dims" in cols:
        sql += " AND lower(coalesce(dims::text, '')) LIKE %s ESCAPE '\\'"
        params.append(_like_contains(flt))
    elif "dims" in cols:
        sql += " AND NOT EXISTS (SELECT 1 FROM jsonb_object_keys(coalesce(dims, '{}'::jsonb)) k WHERE k <> '_per')"
    sql += f" GROUP BY measure, {dims_expr}, period ORDER BY period DESC, max({as_of}) DESC LIMIT 25"
    out: list[tuple[str, str, str]] = []
    op_words = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
    thresh_label = str(trig.get("threshold") or thresh).strip()
    for m_name, dims, period, raw_val, _as_of in pg.execute(sql, params).fetchall():
        if raw_val is None:
            continue
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            continue
        cmp_val = val * 100.0 if (is_pct and abs(val) <= 1.0 and thresh > 1.0) else val
        if not _compare_threshold(cmp_val, op, thresh):
            continue
        dim_map = dims if isinstance(dims, Mapping) else {}
        dim_parts = [f"{k}={v}" for k, v in sorted(dim_map.items()) if v not in (None, "")]
        dim_key = ",".join(dim_parts) or "all"
        dk = f"metric_thresh:{m_name}:{period}:{dim_key}"
        val_str = f"{cmp_val:.2f}%" if is_pct else (f"{val:,.2f}" if val % 1 else f"{int(val):,}")
        scope_str = f" ({', '.join(dim_parts)})" if dim_parts else ""
        note = f"Metric threshold alert: {m_name}{scope_str} is {val_str} ({op_words[op]} {thresh_label}, period {period})"
        out.append((dk, note, f"{note}. {instr}"))
    return out


def _match_events(
    pg: Any,
    wf: Mapping[str, Any],
    *,
    chat_acls: Optional[Mapping[str, Mapping[str, Any]]] = None,
    state_dir: Optional[str | Path] = None,
    door: Optional[WorkflowDoor] = None,
) -> list[tuple[str, str, str]]:
    """Return ``[(dedupe_key, trigger_note, job_text), ...]`` for new events matching ``wf``."""
    trig = wf["trigger"]
    ev = str(trig.get("event") or "")
    person = str(wf["person"])
    needs_door = ev in BUSINESS_EVENT_KINDS or ev == "sharepoint_updated"
    resolved_door = (door or _door_for(pg, person, state_dir=state_dir)) if needs_door else door
    if needs_door and (resolved_door is None or not resolved_door.authorized):
        return []
    since = wf["active_since"]
    instr = str(wf["instruction"])
    out: list[tuple[str, str, str]] = []
    try:
        if ev == "mail_from":
            sender = str(trig.get("sender") or "").strip()
            subject = str(trig.get("subject") or trig.get("keyword") or "").strip()
            mailboxes = _person_mailboxes(pg, str(wf["person"]))
            cols = _table_columns(pg, "biz", "emails")
            sql = (
                f"SELECT e.handle, e.sender, coalesce(e.subject, ''), e.received_at FROM {_comms_rel('emails')} e "
                "WHERE lower(e.mailbox) = ANY(%s) AND e.received_at >= %s AND NOT coalesce(e.is_bulk, false)"
            )
            if "ai_ok" in cols:
                sql += " AND e.ai_ok IS TRUE"
            if "excluded" in cols:
                sql += " AND e.excluded IS FALSE"
            if "rec_marks" in cols:
                sql += (
                    " AND e.rec_marks IS NOT NULL "
                    "AND NOT EXISTS ("
                    "SELECT 1 FROM unnest(e.rec_marks) rm WHERE rm IS NULL OR btrim(rm) NOT IN ('', '[]')"
                    ")"
                )
            if "object_ids" in cols:
                sql += (
                    " AND e.object_ids IS NOT NULL AND cardinality(e.object_ids) > 0 "
                    "AND NOT EXISTS ("
                    "SELECT 1 FROM unnest(e.object_ids) o(id) "
                    "JOIN ontology.people_excluded_objects p ON p.object_id = o.id"
                    ")"
                )
            params: list[Any] = [mailboxes, since]
            if sender:
                sql += " AND lower(coalesce(e.sender, '')) LIKE %s ESCAPE '\\'"
                params.append(_like_contains(sender))
            if subject:
                sql += " AND lower(coalesce(e.subject, '')) LIKE %s ESCAPE '\\'"
                params.append(_like_contains(subject))
            sql += " ORDER BY e.received_at ASC"
            for handle, frm, subj, _at in pg.execute(sql, params).fetchall():
                dk = f"mail:{handle}"
                note = f"New email from {frm}" + (f" ({subj})" if subj else "")
                text = f"{note} [record {handle}]. {instr}"
                out.append((dk, note, text))
        elif ev == "teams_from":
            sender = str(trig.get("sender") or "").strip()
            subject = str(trig.get("subject") or trig.get("keyword") or "").strip()
            sql = (
                f"SELECT t.handle, coalesce({_TEAMS_AUTHOR_SQL}, ''), coalesce(t.subject, ''), "
                "r.said_at, t.created_at, t.audience_keys[1] "
                f"FROM assist.readings r JOIN {_comms_rel('teams_messages')} t ON t.handle = r.handles[1] "
                "WHERE r.source = 'teams_messages' AND r.status = 'ok' "
                "AND r.actor_person = %s AND r.said_at >= %s "
                "AND t.ai_ok IS TRUE AND t.excluded IS FALSE "
                "AND t.rec_marks IS NOT NULL "
                "AND NOT EXISTS ("
                "SELECT 1 FROM unnest(t.rec_marks) rm WHERE rm IS NULL OR btrim(rm) NOT IN ('', '[]')"
                ") "
                "AND t.object_ids IS NOT NULL AND cardinality(t.object_ids) > 0 "
                "AND NOT EXISTS ("
                "SELECT 1 FROM unnest(t.object_ids) o(id) "
                "JOIN ontology.people_excluded_objects p ON p.object_id = o.id"
                ") "
                "AND t.audience_keys IS NOT NULL AND cardinality(t.audience_keys) = 1 "
                "AND EXISTS ("
                "SELECT 1 FROM search.audience_units u "
                "WHERE u.audience_key = t.audience_keys[1] "
                "AND ((u.sharing = 'shared' AND u.audience_key LIKE 'teams:channel:%%') "
                "OR EXISTS (SELECT 1 FROM unnest(u.people) mp WHERE lower(mp) = lower(%s)))"
                ")"
            )
            params = [wf["person"], since, wf["person"]]
            if sender:
                sql += f" AND lower(coalesce({_TEAMS_AUTHOR_SQL}, '')) LIKE %s ESCAPE '\\'"
                params.append(_like_contains(sender))
            if subject:
                sql += " AND lower(coalesce(t.subject, '') || ' ' || coalesce(t.said, '')) LIKE %s ESCAPE '\\'"
                params.append(_like_contains(subject))
            sql += " ORDER BY r.said_at ASC"
            rows = pg.execute(sql, params).fetchall()
            identities = set(_person_mailboxes(pg, str(wf["person"]))) if chat_acls is not None and rows else set()
            for handle, frm, subj, _at, created_at, aud_key in rows:
                if chat_acls is not None and str(aud_key).startswith("teams:chat:"):
                    if not _teams_history_allows(chat_acls, str(aud_key), created_at, identities):
                        continue
                dk = f"teams:{handle}"
                note = (f"New Teams message from {frm}" if frm else "New Teams message") + (f" ({subj})" if subj else "")
                text = f"{note} [record {handle}]. {instr}"
                out.append((dk, note, text))
        elif ev == "po_late":
            assert resolved_door is not None
            supplier = str(trig.get("supplier") or "").strip()
            return _match_late_pos(pg, since=since, filter_text=supplier, instr=instr,
                                   door=resolved_door)
        elif ev == "mc_question":
            rows = pg.execute(
                "SELECT subject_key, title, basis_at FROM "
                f"{app_seal.relation('assist.matters', named=True)} "
                "WHERE owner_person = %s AND kind = 'task' AND subject_key LIKE 'mc-question:%%' "
                "AND state = 'open' AND basis_at >= %s ORDER BY basis_at ASC",
                (wf["person"], since),
            ).fetchall()
            for skey, title, _at in rows:
                dk = f"mc_q:{skey}"
                note = f"Mission Control question arrived: {title}"
                text = f"{note} [{skey}]. {instr}"
                out.append((dk, note, text))
        elif ev == "qc_hold":
            assert resolved_door is not None
            product = str(trig.get("product") or "").strip()
            return _match_holds(pg, since=since, filter_text=product, instr=instr,
                                door=resolved_door)
        elif ev == "sales_order_created":
            assert resolved_door is not None
            customer = str(trig.get("customer") or "").strip()
            cols = _table_columns(pg, "biz", "sales_orders")
            ts_col = "order_date" if "order_date" in cols else ("created_at" if "created_at" in cols else None)
            if ts_col:
                cust_col = "customer" if "customer" in cols else ("customer_name" if "customer_name" in cols else "''")
                num_col = "order_number" if "order_number" in cols else "handle"
                door_sql, door_params = resolved_door.table_sql(cols)
                sql = f"SELECT handle, coalesce({num_col}, handle), coalesce({cust_col}, ''), {ts_col} FROM biz.sales_orders WHERE {ts_col} >= %s" + door_sql
                if "ai_ok" in cols:
                    sql += " AND ai_ok IS TRUE"
                if "excluded" in cols:
                    sql += " AND NOT coalesce(excluded, false)"
                if "object_id" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM ontology.people_excluded_objects px WHERE px.object_id = biz.sales_orders.object_id)"
                if "object_ids" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM unnest(coalesce(object_ids, '{}')) o(id) JOIN ontology.people_excluded_objects px ON px.object_id = o.id)"
                params = [since.date() if ts_col == "order_date" else since, *door_params]
                if customer and cust_col != "''":
                    sql += f" AND lower(coalesce({cust_col}, '')) LIKE %s ESCAPE '\\'"
                    params.append(_like_contains(customer))
                sql += f" ORDER BY {ts_col} ASC LIMIT 25"
                for handle, num, cust, _ts in pg.execute(sql, params).fetchall():
                    dk = f"so_created:{handle}"
                    note = f"Sales order {num} created" + (f" for {cust}" if cust else "")
                    out.append((dk, note, f"{note} [record {handle}]. {instr}"))
        elif ev == "shipment_posted":
            assert resolved_door is not None
            customer = str(trig.get("customer") or "").strip()
            cols = _table_columns(pg, "biz", "shipments")
            ts_col = "ship_date" if "ship_date" in cols else ("posting_date" if "posting_date" in cols else None)
            if ts_col:
                cust_col = "customer" if "customer" in cols else ("customer_name" if "customer_name" in cols else "''")
                num_col = "shipment_number" if "shipment_number" in cols else "handle"
                door_sql, door_params = resolved_door.table_sql(cols)
                sql = f"SELECT handle, coalesce({num_col}, handle), coalesce({cust_col}, ''), {ts_col} FROM biz.shipments WHERE {ts_col} >= %s" + door_sql
                if "ai_ok" in cols:
                    sql += " AND ai_ok IS TRUE"
                if "excluded" in cols:
                    sql += " AND NOT coalesce(excluded, false)"
                if "object_id" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM ontology.people_excluded_objects px WHERE px.object_id = biz.shipments.object_id)"
                if "object_ids" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM unnest(coalesce(object_ids, '{}')) o(id) JOIN ontology.people_excluded_objects px ON px.object_id = o.id)"
                params = [since.date(), *door_params]
                if customer and cust_col != "''":
                    sql += f" AND lower(coalesce({cust_col}, '')) LIKE %s ESCAPE '\\'"
                    params.append(_like_contains(customer))
                sql += f" ORDER BY {ts_col} ASC LIMIT 25"
                for handle, num, cust, _ts in pg.execute(sql, params).fetchall():
                    dk = f"shipment:{handle}"
                    note = f"Shipment {num} posted" + (f" for {cust}" if cust else "")
                    out.append((dk, note, f"{note} [record {handle}]. {instr}"))
        elif ev == "supplier_invoice_received":
            assert resolved_door is not None
            supplier = str(trig.get("supplier") or "").strip()
            cols = _table_columns(pg, "biz", "supplier_invoices")
            ts_col = (
                "document_date" if "document_date" in cols
                else ("invoice_date" if "invoice_date" in cols
                      else ("posting_date" if "posting_date" in cols else None))
            )
            if ts_col:
                sup_col = "supplier" if "supplier" in cols else ("supplier_name" if "supplier_name" in cols else "''")
                num_col = (
                    "document_number" if "document_number" in cols
                    else ("invoice_number" if "invoice_number" in cols else "handle")
                )
                door_sql, door_params = resolved_door.table_sql(cols)
                sql = f"SELECT handle, coalesce({num_col}, handle), coalesce({sup_col}, ''), {ts_col} FROM biz.supplier_invoices WHERE {ts_col} >= %s" + door_sql
                if "ai_ok" in cols:
                    sql += " AND ai_ok IS TRUE"
                if "excluded" in cols:
                    sql += " AND NOT coalesce(excluded, false)"
                if "object_id" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM ontology.people_excluded_objects px WHERE px.object_id = biz.supplier_invoices.object_id)"
                if "object_ids" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM unnest(coalesce(object_ids, '{}')) o(id) JOIN ontology.people_excluded_objects px ON px.object_id = o.id)"
                params = [since.date(), *door_params]
                if supplier and sup_col != "''":
                    sql += f" AND lower(coalesce({sup_col}, '')) LIKE %s ESCAPE '\\'"
                    params.append(_like_contains(supplier))
                sql += f" ORDER BY {ts_col} ASC LIMIT 25"
                for handle, num, sup, _ts in pg.execute(sql, params).fetchall():
                    dk = f"sup_inv:{handle}"
                    note = f"Supplier invoice {num} received" + (f" from {sup}" if sup else "")
                    out.append((dk, note, f"{note} [record {handle}]. {instr}"))
        elif ev == "invoice_overdue":
            assert resolved_door is not None
            customer = str(trig.get("customer") or trig.get("keyword") or "").strip()
            cols = _table_columns(pg, "biz", "customer_balances")
            if "days_overdue" in cols and "amount_due" in cols:
                num_col = "document_number" if "document_number" in cols else "handle"
                cust_col = "customer" if "customer" in cols else "''"
                ccy_col = "amount_due_currency" if "amount_due_currency" in cols else "''"
                due_col = "due_date" if "due_date" in cols else "NULL"
                date_filter_col = "as_of" if "as_of" in cols else ("due_date" if "due_date" in cols else None)
                door_sql, door_params = resolved_door.table_sql(cols)
                sql = (
                    f"SELECT handle, coalesce({num_col}, handle), coalesce({cust_col}, ''), "
                    f"amount_due, coalesce({ccy_col}, ''), days_overdue, {due_col} "
                    f"FROM biz.customer_balances "
                    f"WHERE coalesce(days_overdue, 0) > 0 AND coalesce(amount_due, 0) > 0"
                    + door_sql
                )
                params: list[Any] = [*door_params]
                if date_filter_col:
                    if date_filter_col == "as_of" and "due_date" in cols:
                        sql += " AND coalesce(as_of, due_date) >= %s"
                    else:
                        sql += f" AND {date_filter_col} >= %s"
                    params.append(since.date())
                if "ai_ok" in cols:
                    sql += " AND ai_ok IS TRUE"
                if "excluded" in cols:
                    sql += " AND NOT coalesce(excluded, false)"
                if "object_id" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM ontology.people_excluded_objects px WHERE px.object_id = biz.customer_balances.object_id)"
                if "object_ids" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM unnest(coalesce(object_ids, '{}')) o(id) JOIN ontology.people_excluded_objects px ON px.object_id = o.id)"
                if customer and cust_col != "''":
                    sql += f" AND lower(coalesce({cust_col}, '')) LIKE %s ESCAPE '\\'"
                    params.append(_like_contains(customer))
                sql += " ORDER BY days_overdue DESC, handle ASC LIMIT 25"
                for handle, num, cust, amt, ccy, days_od, due_dt in pg.execute(sql, params).fetchall():
                    due_key = str(due_dt) if due_dt else "overdue"
                    dk = f"inv_overdue:{handle}:{due_key}"
                    amt_str = f"${float(amt):,.2f}" + (f" {ccy}" if ccy else "")
                    note = (
                        f"Invoice {num} overdue ({int(days_od)}d, {amt_str})"
                        + (f" for {cust}" if cust else "")
                    )
                    out.append((dk, note, f"{note} [record {handle}]. {instr}"))
        elif ev == "receipt_posted":
            assert resolved_door is not None
            supplier = str(trig.get("supplier") or "").strip()
            cols = _table_columns(pg, "biz", "receipts")
            ts_col = (
                "received_date" if "received_date" in cols
                else ("receipt_date" if "receipt_date" in cols
                      else ("posting_date" if "posting_date" in cols else None))
            )
            if ts_col:
                sup_col = "supplier" if "supplier" in cols else ("supplier_name" if "supplier_name" in cols else "''")
                num_col = "receipt_number" if "receipt_number" in cols else "handle"
                door_sql, door_params = resolved_door.table_sql(cols)
                sql = f"SELECT handle, coalesce({num_col}, handle), coalesce({sup_col}, ''), {ts_col} FROM biz.receipts WHERE {ts_col} >= %s" + door_sql
                if "ai_ok" in cols:
                    sql += " AND ai_ok IS TRUE"
                if "excluded" in cols:
                    sql += " AND NOT coalesce(excluded, false)"
                if "object_id" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM ontology.people_excluded_objects px WHERE px.object_id = biz.receipts.object_id)"
                if "object_ids" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM unnest(coalesce(object_ids, '{}')) o(id) JOIN ontology.people_excluded_objects px ON px.object_id = o.id)"
                params = [since.date(), *door_params]
                if supplier and sup_col != "''":
                    sql += f" AND lower(coalesce({sup_col}, '')) LIKE %s ESCAPE '\\'"
                    params.append(_like_contains(supplier))
                sql += f" ORDER BY {ts_col} ASC LIMIT 25"
                for handle, num, sup, _ts in pg.execute(sql, params).fetchall():
                    dk = f"receipt:{handle}"
                    note = f"Receipt {num} posted" + (f" from {sup}" if sup else "")
                    out.append((dk, note, f"{note} [record {handle}]. {instr}"))
        elif ev == "batch_released":
            assert resolved_door is not None
            product = str(trig.get("product") or "").strip()
            cols = _table_columns(pg, "biz", "batches")
            ts_col = (
                "released_date" if "released_date" in cols
                else ("released_at" if "released_at" in cols
                      else ("release_date" if "release_date" in cols else None))
            )
            if ts_col:
                prod_col = "product" if "product" in cols else ("product_name" if "product_name" in cols else "''")
                num_col = (
                    "batch_code" if "batch_code" in cols
                    else ("batch_number" if "batch_number" in cols else "handle")
                )
                door_sql, door_params = resolved_door.table_sql(cols)
                sql = f"SELECT handle, coalesce({num_col}, handle), coalesce({prod_col}, ''), {ts_col} FROM biz.batches WHERE {ts_col} >= %s" + door_sql
                if "ai_ok" in cols:
                    sql += " AND ai_ok IS TRUE"
                if "excluded" in cols:
                    sql += " AND NOT coalesce(excluded, false)"
                if "object_id" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM ontology.people_excluded_objects px WHERE px.object_id = biz.batches.object_id)"
                if "object_ids" in cols:
                    sql += " AND NOT EXISTS (SELECT 1 FROM unnest(coalesce(object_ids, '{}')) o(id) JOIN ontology.people_excluded_objects px ON px.object_id = o.id)"
                params = [since if ts_col.endswith("_at") else since.date(), *door_params]
                if product and prod_col != "''":
                    sql += f" AND lower(coalesce({prod_col}, '')) LIKE %s ESCAPE '\\'"
                    params.append(_like_contains(product))
                sql += f" ORDER BY {ts_col} ASC LIMIT 25"
                for handle, num, prod, _ts in pg.execute(sql, params).fetchall():
                    dk = f"batch_rel:{handle}"
                    note = f"Batch {num} released" + (f" ({prod})" if prod else "")
                    out.append((dk, note, f"{note} [record {handle}]. {instr}"))
        elif ev == "customer_change":
            assert resolved_door is not None
            customer = str(trig.get("customer") or trig.get("keyword") or "").strip()
            return _match_own_alerts(
                pg, since=since, filter_text=customer, record_type="Customer",
                dk_prefix="cust_change", note_prefix="Customer change", instr=instr,
                door=resolved_door,
            )
        elif ev == "metric_threshold":
            assert resolved_door is not None
            return _match_metric_threshold_events(pg, trig=trig, since=since, instr=instr, door=resolved_door)
        elif ev == "sharepoint_updated":
            assert resolved_door is not None
            kw = str(trig.get("keyword") or trig.get("folder") or "").strip()
            cols = _table_columns(pg, "biz", "sharepoint_files")
            ts_col = (
                "modified_at" if "modified_at" in cols
                else ("modified_date" if "modified_date" in cols
                      else ("updated_at" if "updated_at" in cols else None))
            )
            if ts_col:
                is_full = resolved_door.is_full
                identities = sorted(resolved_door.identities)
                if "audience_keys" not in cols and not is_full:
                    return []
                title_col = "name" if "name" in cols else ("title" if "title" in cols else "handle")
                path_col = "path" if "path" in cols else None
                sql = f"SELECT handle, coalesce({title_col}, handle), {ts_col} FROM {_comms_rel('sharepoint_files')} WHERE {ts_col} >= %s"
                params = [since.date() if ts_col.endswith("_date") else since]
                if "ai_ok" in cols:
                    sql += " AND ai_ok IS TRUE"
                if "excluded" in cols:
                    sql += " AND excluded IS FALSE"
                if "rec_marks" in cols:
                    sql += (
                        " AND rec_marks IS NOT NULL "
                        "AND NOT EXISTS ("
                        "SELECT 1 FROM unnest(rec_marks) rm WHERE rm IS NULL OR btrim(rm) NOT IN ('', '[]')"
                        ")"
                    )
                if "object_id" in cols:
                    sql += (
                        " AND (object_id IS NULL OR NOT EXISTS ("
                        "SELECT 1 FROM ontology.people_excluded_objects px "
                        "WHERE px.object_id = biz.sharepoint_files.object_id))"
                    )
                if "object_ids" in cols:
                    sql += (
                        " AND NOT EXISTS ("
                        "SELECT 1 FROM unnest(coalesce(object_ids, '{}')) o(id) "
                        "JOIN ontology.people_excluded_objects px ON px.object_id = o.id)"
                    )
                if "audience_keys" in cols:
                    sql += " AND audience_keys IS NOT NULL AND cardinality(audience_keys) > 0"
                    if not is_full:
                        sql += (
                            " AND EXISTS ("
                            "SELECT 1 FROM unnest(audience_keys) ak(k) "
                            "JOIN search.audience_units u ON u.audience_key = ak.k "
                            "WHERE u.sharing = 'shared' "
                            "OR EXISTS (SELECT 1 FROM unnest(u.people) mp WHERE lower(mp) = ANY(%s))"
                            ")"
                        )
                        params.append(identities)
                if not is_full and "security_class" in cols:
                    sql += (
                        " AND upper(coalesce(security_class, '')) "
                        "NOT IN ('FINANCE', 'BUSINESS_CENTRAL', 'SCRATCH', 'RESTRICTED')"
                    )
                if kw and (title_col != "handle" or path_col):
                    if path_col:
                        sql += f" AND lower(coalesce({title_col}, '') || ' ' || coalesce({path_col}, '')) LIKE %s ESCAPE '\\'"
                    else:
                        sql += f" AND lower(coalesce({title_col}, '')) LIKE %s ESCAPE '\\'"
                    params.append(_like_contains(kw))
                sql += f" ORDER BY {ts_col} ASC LIMIT 25"
                for handle, title, _ts in pg.execute(sql, params).fetchall():
                    dk = f"sp_doc:{handle}"
                    note = f"SharePoint document updated: {title}"
                    out.append((dk, note, f"{note} [record {handle}]. {instr}"))
        elif ev == "custom":
            cond = str(trig.get("condition") or "").strip()
            if cond:
                every_h = max(1, min(168, int(trig.get("check_every_hours") or 1)))
                now_utc = dt.datetime.now(dt.timezone.utc)
                bucket = int(now_utc.timestamp()) // (every_h * 3600)
                dk = f"custom:{wf['workflow_id']}:{bucket}"
                note = f"Custom condition check: {cond}"
                text = (
                    f"First verify whether this custom trigger condition currently holds on live records "
                    f"your account can read: {cond}. "
                    f"If the condition is NOT met right now, stop cleanly with a one-sentence status note "
                    f"and prepare no drafts, files, or system changes. "
                    f"If the condition IS met, carry out: {instr}"
                )
                out.append((dk, note, text))
    except Exception as exc:  # noqa: BLE001 - missing event source table is logged, never silent
        if is_missing_table(exc):
            LOG.warning("assist workflows: event source for %s unavailable (%s)", ev, exc)
            return []
        raise
    return out


def _fire_once(pg: Any, wf: Mapping[str, Any], dedupe_key: str, trigger_note: str, job_text: str) -> Optional[str]:
    """Atomically record a unique fire on ``assist.workflow_log`` and enqueue one ``assist.job_log`` job
    in ONE transaction under the workflow's advisory lock, re-checking that the workflow is still active
    so a concurrent Stop can never leave a newly fired job running."""
    jid = aj.new_job_id()
    wid, person = str(wf["workflow_id"]), str(wf["person"])
    detail = {"job_id": jid, "dedupe_key": dedupe_key, "trigger_note": trigger_note}
    with _tx(pg):
        _lock_workflow(pg, wid)
        fresh = fold(rows_of(pg, wid))
        if fresh["status"] != "active":
            return None
        row = pg.execute(
            f"INSERT INTO {TABLE} (workflow_id, person, what, detail) VALUES (%s, %s, 'fired', %s) "
            f"ON CONFLICT DO NOTHING RETURNING seq",
            (wid, person, json.dumps(detail, default=str)),
        ).fetchone()
        if row is None:
            return None
        _insert_job(pg, jid, person, "requested", {
            "text": mask_served(job_text), "workflow_id": wid, "workflow_name": fresh["name"],
            "trigger_note": trigger_note, "dedupe_key": dedupe_key,
        })
    return jid


def tick(
    pg: Any,
    now: Optional[dt.datetime] = None,
    *,
    state_dir: Optional[str | Path] = None,
) -> dict[str, int]:
    """Evaluate every active workflow once: reconcile completed runs (with backoff/auto-pause on failure),
    then enqueue one job per due schedule slot or new matching event. Safe to run repeatedly."""
    now_utc = _as_utc(now or dt.datetime.now(dt.timezone.utc))
    counts = {"checked": 0, "fired": 0, "skipped_backoff": 0, "skipped_running": 0, "auto_paused": 0,
              "held_by_access": 0}
    # Short-circuit immediately when there are 0 active workflows: avoid loading/folding
    # stopped/deleted workflows, querying assist.job_log, or opening teams-capture/capture.db.
    workflows = active_workflows(pg)
    if not workflows:
        return counts
    all_jids = [r["job_id"] for wf in workflows for r in wf["runs"]]
    states = _job_states(pg, all_jids) if all_jids else {}
    has_teams = any(
        wf["status"] == "active" and wf.get("autonomy_mode") != "off"
        and wf["trigger_kind"] == "event" and wf["trigger"].get("event") == "teams_from"
        for wf in workflows
    )
    chat_acls = _load_teams_chat_acls(state_dir) if has_teams else None
    doors: dict[str, WorkflowDoor] = {}
    for wf in workflows:
        counts["checked"] += 1
        was_active = wf["status"] == "active"
        wf = _reconcile_one(pg, wf, states, now_utc)
        if was_active and wf["status"] == "paused" and wf["pause_reason"] == "paused_after_failures":
            counts["auto_paused"] += 1
        if wf["status"] != "active" or wf.get("autonomy_mode") == "off":
            continue
        if wf["backoff_until"] is not None and now_utc < wf["backoff_until"]:
            counts["skipped_backoff"] += 1
            continue
        if any((states.get(r["job_id"]) or {}).get("status") in LIVE_JOB_STATES for r in wf["runs"]):
            counts["skipped_running"] += 1
            continue
        cd_mins = wf["trigger"].get("cooldown_minutes")
        if isinstance(cd_mins, int) and cd_mins > 0 and wf.get("last_fired_at") is not None:
            if (now_utc - _as_utc(wf["last_fired_at"])).total_seconds() < cd_mins * 60:
                continue
        if wf["trigger_kind"] == "schedule":
            slot = due_slot(wf["trigger"], wf["active_since"], now_utc)
            if slot is None:
                continue
            dk = f"sched:{slot.isoformat()}"
            if dk in wf["fired_keys"]:
                continue
            note = f"Scheduled ({wf['trigger_summary']})"
            if _fire_once(pg, wf, dk, note, wf["instruction"]):
                counts["fired"] += 1
        elif wf["trigger_kind"] == "event":
            if not in_active_window(wf["trigger"], now_utc):
                continue
            ev = str(wf["trigger"].get("event") or "")
            person = str(wf["person"])
            wf_door: Optional[WorkflowDoor] = None
            if ev in BUSINESS_EVENT_KINDS or ev == "sharepoint_updated":
                wf_door = doors.get(person)
                if wf_door is None:
                    wf_door = _door_for(pg, person, state_dir=state_dir)
                    doors[person] = wf_door
                if not wf_door.authorized:
                    counts["held_by_access"] += 1
                    LOG.warning("assist workflows: %s (%s) held by access door for %s (%s)",
                                wf["workflow_id"], person, ev, wf_door.deny_reason)
                    continue
            for dk, note, job_text in _match_events(pg, wf, chat_acls=chat_acls, state_dir=state_dir, door=wf_door):
                if dk in wf["fired_keys"]:
                    continue
                if _fire_once(pg, wf, dk, note, job_text):
                    counts["fired"] += 1
                    break     # one active run at a time per workflow; next tick picks up the next event
    return counts


def dry_run_workflow(
    pg: Any,
    person: str,
    *,
    name: str,
    instruction: str,
    trigger_kind: str,
    trigger: Mapping[str, Any],
    autonomy_mode: str = "confirm",
    now: Optional[dt.datetime] = None,
    state_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Read-only preview of what a workflow switch would catch or when it would run next."""
    now_utc = _as_utc(now or dt.datetime.now(dt.timezone.utc))
    clean_instr = mask_served(" ".join(str(instruction or "").split()))
    if not clean_instr:
        raise ValueError("A switch needs an instruction saying what Assist should prepare.")
    clean_autonomy = normalize_autonomy_mode(autonomy_mode)
    clean_trigger = validate_trigger(trigger_kind, trigger)
    summary_text = describe_trigger(trigger_kind, clean_trigger)
    in_win = in_active_window(clean_trigger, now_utc)
    nxt = next_due(trigger_kind, clean_trigger, now_utc) if trigger_kind == "schedule" else None
    matches: list[dict[str, str]] = []

    if trigger_kind == "event" and pg is not None:
        lookback = now_utc - dt.timedelta(days=14)
        fake_wf = {
            "workflow_id": "dry-run",
            "person": person,
            "name": name or clean_instr,
            "instruction": clean_instr,
            "trigger_kind": trigger_kind,
            "trigger": clean_trigger,
            "active_since": lookback,
        }
        chat_acls = (
            _load_teams_chat_acls(state_dir)
            if clean_trigger.get("event") == "teams_from"
            else None
        )
        try:
            raw_matches = _match_events(pg, fake_wf, chat_acls=chat_acls, state_dir=state_dir)
            for _dk, note, _text in raw_matches[:5]:
                matches.append({"note": note, "detail": clean_instr[:140]})
        except Exception as exc:  # noqa: BLE001 - dry-run never crashes on minimal/missing event store
            LOG.info("assist workflows: dry-run event lookup skipped (%s)", exc)

    mode_desc = {
        "off": "Switch is off, so nothing runs until turned on.",
        "confirm": "Prepared work waits in Assist for your confirmation.",
        "auto": "Runs automatically within your limits; money and unclear items still wait for confirmation.",
    }[clean_autonomy]

    if trigger_kind == "schedule":
        nxt_label = nxt.astimezone(EASTERN).strftime("%a %b %d at %I:%M %p ET").replace(" 0", " ") if nxt else "pending"
        preview_summary = f"Next scheduled run: {nxt_label}. {mode_desc}"
    elif trigger_kind == "event":
        win_note = "Inside active window right now." if in_win else "Outside active window right now; holds until window opens."
        if matches:
            noun = "matching item" if len(matches) == 1 else "matching items"
            preview_summary = f"Found {len(matches)} recent {noun} in the last 14 days. {win_note} {mode_desc}"
        else:
            preview_summary = f"No matching events in the last 14 days. Watching live. {win_note} {mode_desc}"
    else:
        preview_summary = f"Runs only when you click Run now. {mode_desc}"

    return {
        "ok": True,
        "trigger_kind": trigger_kind,
        "trigger": clean_trigger,
        "trigger_summary": summary_text,
        "autonomy_mode": clean_autonomy,
        "next_run_at": nxt.isoformat() if nxt else None,
        "in_active_window": in_win,
        "matched_count": len(matches),
        "matches": matches,
        "summary": preview_summary,
    }


MAIN_STATEMENT_TIMEOUT_MS = 30000
MAIN_LOCK_TIMEOUT_MS = 5000


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="assist-workflows")
    p.add_argument("command", choices=("tick",))
    p.add_argument("--state-dir", default=None)
    args = p.parse_args(argv)
    import psycopg
    from operating.pg import config
    logging.basicConfig(level=logging.INFO)
    with psycopg.connect(config.dsn(), autocommit=True) as pg:
        pg.execute(f"SET statement_timeout = {MAIN_STATEMENT_TIMEOUT_MS}")
        pg.execute(f"SET lock_timeout = {MAIN_LOCK_TIMEOUT_MS}")
        print(json.dumps(tick(pg, state_dir=args.state_dir), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
