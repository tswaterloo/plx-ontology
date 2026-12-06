"""Home's unified Needs-you read: the reader's Assist matters of every age, every late purchase
order, alerts routed to them, and (for the owner only) new feedback and unresolved Ask/Genie
gap alerts, merged server-side into one ranked list.

Assist matters are placed by what the person actually does (``operating.needs_rank``, owner
12-02): what to act on now, ranked by the learned share of asks they act on; waits only once a
nudge is due; quiet, answered-on or handled items in ``older_items`` ("Older, maybe done");
recurring Planner series and app or bulk notices in ``recurring_items``; not-due-yet items in
``later_items``. Alerts fold by age and a late order by whether the data confirms it open
(``split_older``), as does any matter that could not be placed (said on the work part). Nothing is capped or dropped. Mission Control
approvals are excluded because they are decided in Mission Control itself.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as day_time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import quote, unquote
import weakref

from . import models as m
from .page_core import (
    clean_alert_label,
    clean_enum,
    clean_money_amount,
    clean_person,
    clean_subject,
    clean_text,
    clip_words,
    fix_po_prefix,
)
from .presentation import counted_words, stamps_in_words
from .serving import object_url

LOG = logging.getLogger(__name__)
PAGE = 100

# guard-ok: display labels for typed source values; no meaning is guessed from these words.
SOURCE_WORDS = {
    "work": "Open work",
    "mail": "Mail",
    "teams": "Teams",
    "mc": "Mission Control",
    "planner": "Planner",
    "alerts": "Alerts",
    "pos": "POs",
    "feedback": "Feedback",
    "gaps": "Gaps",
    "pricing": "Pricing to review",
    "system": "System",
    "projects": "Projects",
}
# guard-ok: display labels for typed kind values; no meaning is guessed from these words.
KIND_WORDS = {
    "reply": "Reply",
    "approve": "Approve",
    "question": "Question",
    "task": "Task",
    "waiting": "Waiting",
    "alert": "Alert",
    "late_po": "Late PO",
    "routine": "Routine",
    "feedback": "Feedback",
    "gap": "Gap",
}
# guard-ok: next_act is the matter store's typed action enum; this maps those typed values to the reply kind.
REPLY_ACTS = {"reply", "forward", "attach", "new_message"}
MC_APPROVAL_EVENT = "mc_approval_pending"
MC_APPROVAL_TYPE = "MCApproval"
LATE_PO_EVENT = "po_late"
OLDER_NEEDS_AFTER_DAYS = 90
from operating.time_window import business_day, business_today
from operating.briefs import STALE_ALERT_DAYS  # one definition: a late alert older than this is stale
STALE_MC_TASK_DAYS = 21
FRESH_ACTIVITY_DAYS = 14
STALE_DUE_BEFORE_OPENED_DAYS = 7
LEGACY_ZOMBIE_DAYS = 365
PRICING_EVENTS = frozenset({
    "price_below_cost",
    "price_below_typical",
    "negative_margin",
    "margin_erosion",
    "customer_price_drop",
})
FINANCIALS_EVENTS = frozenset({
    "price_below_cost",
    "customer_price_drop",
    "customer_demand_drop",
    "price_below_typical",
    "negative_margin",
    "margin_erosion",
})
HOLD_EVENTS = frozenset({"lot_on_hold", "quality_hold_aging", "qc_hold", "batch_hold", "order_hold"})
QC_HOLD_EVENTS = frozenset({"quality_hold", "qc_hold", "lot_on_hold", "batch_hold", "quality_hold_aging"})
PURCHASING_BROADCAST_EVENTS = frozenset({
    "po_late", "late_po", "po_due", "po_undated", "eta_slipped", "vendor_no_reply",
})
SALES_BROADCAST_EVENTS = frozenset({
    "customer_order_at_risk", "customer_order_late", "customer_order_open_long",
    "customer_order_slower_than_usual", "price_below_cost", "price_below_typical",
    "customer_demand_drop", "customer_price_drop", "negative_margin",
})
RECENT_OVERDUE_DAYS = 30
_QC_ROLE_RE = re.compile(r"\b(?:qa\s*/\s*qc|qa|qc|quality|lab(?:oratory)?|regulatory)\b", re.I)  # guard-ok: org-chart QA/QC/lab/regulatory department/title check for QC hold routing
_PURCHASING_ROLE_RE = re.compile(  # guard-ok: org-chart purchasing/supply-chain/operations department/title check for purchasing broadcast alerts
    r"\b(?:purchasing|procurement|supply\s+chain|sourcing|buyer|operations|ops|"
    r"warehouse|inventory|materials?|logistics|receiving|planning|scheduler)\b",
    re.I,
)
_SALES_FINANCE_ROLE_RE = re.compile(  # guard-ok: org-chart sales/finance/customer-service department/title check for sales/margin broadcast alerts
    r"\b(?:sales|account\s+manag(?:er|ement)|customer\s+service|client\s+service|csr|"
    r"finance|accounting|accountant|controller|billing|accounts?\s+receivable|"
    r"revenue|pricing|commercial|marketing)\b",
    re.I,
)
_AP_TITLE_RE = re.compile(  # guard-ok: org-chart accounts-payable job title check so AP clerks get supplier/PO scope rather than sales demand drops
    r"\b(?:accounts?\s+payable|ap\s+(?:clerk|specialist|coordinator|analyst|manager)|payables?)\b",
    re.I,
)
_AR_TITLE_RE = re.compile(  # guard-ok: org-chart accounts-receivable job title check
    r"\b(?:accounts?\s+receivable|ar\s+(?:clerk|specialist|coordinator|analyst|manager)|receivables?|collections?|billing)\b",
    re.I,
)
_PURCHASING_MANAGER_DEPT_RE = re.compile(  # guard-ok: operations/production/supply-chain departments where managers oversee POs
    r"\b(?:production|operations|ops|warehouse|manufacturing|supply\s+chain|purchasing|procurement|logistics|receiving|planning)\b",
    re.I,
)
_PLANNER_NOTICE_RE = re.compile(
    r"(?:^planner\s+notice\s+assign(?:s|ing)\b|\bplannertaskassigned-[^@\s]+@odspnotify\b|"
    r"\bdetails\s+withheld\s+as\s+hr-related\b|^automated\s+escalation\s*:)",
    re.IGNORECASE,
)
_NOREPLY_SENDER_RE = re.compile(  # guard-ok: RFC/operational automated no-reply mailbox addresses excluded from reply-owed items
    r"(?:^(?:no-?reply|do-?not-?reply|updates|newsletter|notifications?|microsoftstore|"
    r"mailer-daemon|postmaster|bounces?|digest|automated|account-security-noreply|security-noreply)@"
    r"|@(?:microsoftstore\.com|(?:email|e|mail|notifications)\.microsoft\.com)$)",
    re.IGNORECASE,
)
_CALENDAR_AUTO_RESPONSE_RE = re.compile(  # guard-ok: standard calendar RSVP auto-response subject prefixes excluded from reply-owed items
    r"^(?:(?:re|fw|fwd)\s*:\s*)*(?:accepted|declined|tentative|cancell?ed|invitation)\s*:",
    re.IGNORECASE,
)
_NULL_ORDER_NUMBER_RE = re.compile(
    r"(?:\border\s+with\s+no\s+order\s+number\b|^salesorder$|^purchaseorder$|^order$)",
    re.IGNORECASE,
)
_COS_SYSTEM_RE = re.compile(  # guard-ok: operational system monitoring subjects from cos@petrasoap.com excluded from human reply queue
    r"\b(?:health|sync|monitor(?:ing)?|digest|cron|pipeline|ci\s+red|merge[- ](?:class|gate)|relay|"
    r"stale\s+views?|unavailable|status\s+report|(?:on\s+)?staging|storage[- ]finalize|"
    r"gha(?:\s+dispatch)?|github\s+actions?|work[- ]routing|smoke|canary|automated)\b",
    re.IGNORECASE,
)
_HEX24_RE = re.compile(r"^[0-9a-f]{24}$")
# guard-ok: display badges for typed hold and financial event values; no meaning is guessed from these words.
HOLD_BADGES = {
    "qc_hold": "QC hold",
    "lot_on_hold": "Batch hold",
    "batch_hold": "Batch hold",
    "order_hold": "Order hold",
    "quality_hold_aging": "Quality hold",
}
FINANCIALS_BADGES = {
    "customer_price_drop": "Price drop",
    "price_below_cost": "Below cost",
    "customer_demand_drop": "Demand drop",
    "price_below_typical": "Below typical price",
    "negative_margin": "Negative margin",
    "margin_erosion": "Margin erosion",
}
DEMAND_DROP_MIN_BASELINE = Decimal("15000")   # annual baseline floor (matches operating.pg.alerts.DEMAND_MIN_BASELINE)
DEMAND_DROP_MIN_AMOUNT = Decimal("2500")      # 90-day shortfall floor (matches operating.pg.alerts.DEMAND_MIN_DROP)
_POSSESSIVE_SPACE_RE = re.compile(r"\s+(['\u2019]s)\b")
_MONEY_MENTION_RE = re.compile(
    r"(?:(?:\$|USD\s*\$?|CAD\s*\$?)\s*(\d[\d,]*(?:\.\d{1,2})?)(?:\s*([kKmM])\b)?|"
    r"\b(\d[\d,]*(?:\.\d{1,2})?)\s*(?:CAD|USD)\b)",
    re.IGNORECASE,
)
_DEMAND_RUN_RATE_RE = re.compile(
    r"(?:run-rate\s+of|down\s+from\s+a\s+usual|against\s+a\s+usual|vs\.?)\s+"
    r"(?:(CAD|USD)\s*)?\$?(\d[\d,]*(?:\.\d{1,2})?)\s*(CAD|USD)?",
    re.IGNORECASE,
)
_DEMAND_RECENT_RE = re.compile(
    r"(?:orders?\s+down\s+\d+%\s*:\s*|ordered\s+)"
    r"(?:(CAD|USD)\s*)?\$?(\d[\d,]*(?:\.\d{1,2})?)\s*(CAD|USD)?",
    re.IGNORECASE,
)


def _iso(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _moment(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, day_time.min, tzinfo=timezone.utc)
    try:
        text = str(value).replace("Z", "+00:00")
        got = datetime.fromisoformat(text)
        return got if got.tzinfo else got.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _et_now() -> tuple[datetime, date]:
    now = datetime.now(timezone.utc)
    return now, business_today(now)


def _part(source: str, status: str, *, total: Optional[int] = None, note: str = "",
          as_of: Any = None) -> m.HomeNeedPart:
    named = {
        "ok": "ok",
        "partial": "partial",
        "stale": "stale",
        "off": "off",
        "read": "ok",
        "not_connected": "failed",
        "refused": "failed",
    }.get(status, "failed")
    return m.HomeNeedPart(
        source=source,
        label=SOURCE_WORDS.get(source, source),
        status=named,
        note=stamps_in_words(note) or None,
        total=total,
        as_of=_iso(as_of),
    )


_OBJECT_HREF_RE = re.compile(r"^/object/([^/?#]+)/([^/?#]+)")
_ONE_SEG_OBJECT_HREF_RE = re.compile(r"^/object/([^/?#]+)/?$")
_STILL_OPEN_PREFIX_RE = re.compile(
    r"^Still open\?\s*Nothing has happened on it since it was due\s+[^.\n]+?\.\s*",
    re.IGNORECASE,
)
_BARE_DATE_HOLD_STUB_RE = re.compile(
    r"^(?:\d{1,2}\s+[A-Za-z]{3,9}(?:\s+\d{4})?\.\s*)?(?:QC hold or fail|Quality hold|QC hold|Batch hold|Order hold)\.?\s*$",
    re.IGNORECASE,
)
_MC_TASK_STUB_RE = re.compile(r"^Mission Control task\s+[A-Z0-9_-]+\.?\s*$", re.IGNORECASE)
_NO_REPLY_HISTORY_PAREN_RE = re.compile(
    r"\s*\((?:no typical reply time on record yet|nothing in your mail says how long[^)]*)\)",
    re.IGNORECASE,
)
_NO_REPLY_HISTORY_STANDALONE_RE = re.compile(
    r"^(?:no typical reply time on record yet|nothing in your mail says how long[^.\n]*)\.?$",
    re.IGNORECASE,
)
_SCOPE_OWNER_RE = re.compile(
    r"(?:^|\s+)(This is on [^.\n]+?'s list\s*,\s*not yours\.?(?:\s*Only you can see this\.?)?)",
    re.IGNORECASE,
)
_SCOPE_ONLY_YOU_RE = re.compile(r"(?:^|\s+)(Only you can see this\.?)", re.IGNORECASE)
_WAIT_TITLE_RE = re.compile(r"^(?:No answer yet from|Waiting\s+(?:for|on))\s+(.+)$", re.IGNORECASE)
_COMMITMENT_PREFIX_RE = re.compile(r"^You said\s*:\s*", re.IGNORECASE)
_BEFORE_DATE_TAIL_RE = re.compile(
    r"\s+(?:before|by)\s+(?:[A-Z][a-z]{2,8}\s+\d{1,2}(?:,?\s+\d{4})?|\d{1,2}\s+[A-Z][a-z]{2,8}(?:\s+\d{4})?|\d{4}-\d{2}-\d{2})\.?$",
    re.IGNORECASE,
)
_HOLD_TITLE_PREFIX_RE = re.compile(
    r"^(?:QC hold or fail|Quality hold|QC hold|Batch hold|Order hold)\s*:\s*",
    re.IGNORECASE,
)
_HOLD_LOT_STATUS_RE = re.compile(
    r"^(Lot\s+[A-Za-z0-9-]+)(?:\s*\(([^)]+)\))?\s+is\s+(rejected|failed|on[- ]hold)"
    r"(?:\s*;\s*(?:it\s+holds\s+up\s+)?(\d+)\s+open\s+orders?(?:\(s\))?(?:\s+affected)?)?\.?$",
    re.IGNORECASE,
)
_HOLD_ON_HOLD_ORDERS_RE = re.compile(
    r"\s+is\s+(rejected|failed|on[- ]hold)\s*;\s*(?:it\s+holds\s+up\s+)?(\d+)\s+open\s+orders?(?:\(s\))?(?:\s+affected)?\.?$",
    re.IGNORECASE,
)
_HOLD_ON_HOLD_END_RE = re.compile(r"\s+is\s+(rejected|failed|on[- ]hold)\.?$", re.IGNORECASE)
_HOLD_LEAD_SENTENCE_RE = re.compile(
    r"^Lot\s+\S+(?:\s*\([^)]+\))?\s+(?:is\s+)?(?:rejected|failed|on[- ]hold)"
    r"(?:\s*[;·]\s*(?:it\s+holds\s+up\s+)?\d+\s+open\s+orders?(?:\(s\))?(?:\s+affected)?)?\.?\s*",
    re.IGNORECASE,
)
_TITLE_LEAD_STRIP_RE = re.compile(
    r"^(?:(?:re|fw|fwd)\s*:\s*)+|^(?:you said|waiting on [^:]+|no answer yet from [^:]+|qc hold or fail|quality hold|qc hold|batch hold|order hold)\s*:\s*",
    re.IGNORECASE,
)
_NORM_WORD_RE = re.compile(r"[^a-z0-9]+")
_CODE_TOKEN_RE = re.compile(r"\b(?:[a-z]*\d+[a-z0-9-]*)\b")
# guard-ok: English grammatical stop words used only for Jaccard similarity deduplication, never for semantic routing.
_DEDUPE_STOPWORDS = frozenset({
    "the", "a", "an", "to", "for", "of", "on", "in", "is", "are", "was", "were",
    "and", "or", "with", "from", "by", "at", "it", "this", "that", "be", "has", "have",
})
# guard-ok: English pronouns and reporting verbs stripped only when comparing same-second promise/conversation duplicates.
_EVENT_DEDUPE_STOPWORDS = _DEDUPE_STOPWORDS | frozenset({
    "he", "she", "they", "him", "her", "his", "their", "them", "you", "your", "we", "our",
    "will", "would", "can", "could", "should", "may", "might", "had", "been", "being",
    "says", "said", "trying", "try", "going", "about", "into", "still", "also", "just",
})
_SPEAKER_LEAD_RE = re.compile(
    r"^(?:you\s+said\s*:\s*|"
    r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?\s+(?:says|said|has|will|committed\s+to|promised\s+to|is\s+trying\s+to)\s+"
    r"(?:(?:he|she|they)\s+(?:is|was|are|will)\s+)?(?:trying\s+to\s+)?)",
    re.IGNORECASE,
)
_SAME_EVENT_WINDOW_SECONDS = 120.0
_RECORD_LABELS = {
    "Batch": "Open lot",
    "Lot": "Open lot",
    "SalesOrder": "Open order",
    "PurchaseOrder": "Open PO",
    "Customer": "Open customer",
    "Supplier": "Open supplier",
    "MCTask": "Open task",
    "PlannerTask": "Open task",
    "Task": "Open task",
    "Product": "Open product",
    "Invoice": "Open invoice",
    "Shipment": "Open shipment",
}


def _parse_object_href(href: Any) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Extract ``(object_id, object_type, canonical_href)`` from an ``/object/...`` app URL."""
    text = str(href or "").strip()
    if not text.startswith("/object/"):
        return None, None, None
    two = _OBJECT_HREF_RE.match(text)
    if two:
        otype = unquote(two.group(1)).strip()
        oid = unquote(two.group(2)).strip()
        if otype and oid:
            return oid, otype, object_url(otype, oid)
    one = _ONE_SEG_OBJECT_HREF_RE.match(text)
    if one:
        oid = unquote(one.group(1)).strip()
        if ":" in oid and "://" not in oid:
            otype, rest = oid.split(":", 1)
            if otype and otype[0:1].isupper() and rest:
                return oid, otype, object_url(otype, oid)
    return None, None, None


def _record_ref(values: Iterable[Any]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """(object id, type, app path) of the first typed ontology object id in ``values``.
    Accepts both canonical (``Type:source:key``) and short (``Type:key``) ontology IDs
    as well as ``/object/<Type>/<id>`` links; rejects URI schemes and lowercase prefixes."""
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        if text.startswith("/object/"):
            oid, otype, url = _parse_object_href(text)
            if oid and otype and url:
                return oid, otype, url
            continue
        if "://" in text or text.startswith(("http:", "https:", "mail:", "teams:")):
            continue
        if ":" in text:
            otype, rest = text.split(":", 1)
            if otype and otype[0:1].isupper() and rest:
                return text, otype, object_url(otype, text)
    return None, None, None


def _object_type_of(value: Any) -> str:
    """The type prefix of a typed object id, whether canonical (``Type:source:key``) or short
    (``Type:key``); never a URI scheme."""
    text = str(value or "")
    if text.startswith(("http:", "https:", "mail:", "teams:")):
        return ""
    head, sep, rest = text.partition(":")
    return head if sep and rest else ""


_MC_APPROVAL_NAMES = frozenset({MC_APPROVAL_EVENT, "job_approval", "approval_request"})


def _mc_approval_matter(item: Mapping[str, Any]) -> bool:
    """True when typed facts identify a Mission Control approval. Mission Control approvals are
    decided in Mission Control and stay out of Workbench Home lists."""
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    refs = [detail.get("approval")]
    if item.get("kind_of_matter") == "approval":
        refs.extend(detail.get("records") or ())
    if any(_object_type_of(ref) == MC_APPROVAL_TYPE for ref in refs):
        return True
    candidates = (
        item.get("autopilot"),
        item.get("event_type"),
        item.get("alert_kind"),
        item.get("kind"),
        detail.get("event_type"),
        detail.get("alert_kind"),
        detail.get("autopilot"),
    )
    return any(str(c or "").strip().lower() in _MC_APPROVAL_NAMES for c in candidates)


def _mc_approval_alert(item: Any) -> bool:
    """The same typed exclusion for a briefing item."""
    return (
        str(getattr(item, "event_type", "") or "").strip().lower() in _MC_APPROVAL_NAMES
        or str(getattr(item, "alert_kind", "") or "").strip().lower() in _MC_APPROVAL_NAMES
        or str(getattr(item, "autopilot", "") or "").strip().lower() in _MC_APPROVAL_NAMES
        or str(getattr(item, "object_type", "")) == MC_APPROVAL_TYPE
        or _object_type_of(getattr(item, "object_id", "")) == MC_APPROVAL_TYPE
    )


def _late_po_matter(item: Mapping[str, Any]) -> bool:
    """True when a typed matter fact says this matter is itself the late purchase order."""
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    return (
        item.get("kind_of_matter") == "late_po"
        or item.get("event_type") == LATE_PO_EVENT
        or detail.get("event_type") == LATE_PO_EVENT
        or detail.get("alert_kind") == LATE_PO_EVENT
        or bool(detail.get("late_po"))
    )


def _matter_source(item: Mapping[str, Any]) -> str:
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    records = [str(r) for r in detail.get("records") or ()]
    if _late_po_matter(item):
        return "pos"
    if detail.get("approval") or detail.get("question") or item.get("kind_of_matter") == "approval":
        return "mc"
    typed = item.get("kind_of_matter") != "conversation"
    if typed and any(r.startswith("MC") for r in records):
        return "mc"
    if typed and any(r.startswith("Planner") for r in records):
        return "planner"
    if detail.get("alert"):
        return "alerts"
    if item.get("channel") in ("mail", "teams"):
        return str(item["channel"])
    return "system"


def _matter_kind(item: Mapping[str, Any]) -> str:
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    if _late_po_matter(item):
        return "late_po"
    if detail.get("question"):
        return "question"
    if item.get("kind_of_matter") == "approval":
        return "approve"
    if item.get("kind_of_matter") == "wait":
        return "waiting"
    if item.get("kind_of_matter") in ("task", "promise"):
        return "task"
    if item.get("kind_of_matter") == "routine":
        return "routine"
    if detail.get("alert"):
        return "alert"
    if isinstance(detail.get("check"), Mapping):
        # a record check (``operating.assist_record_checks``): its step is the check's own
        # (Prepare update, Chase, Forward it), never a reply to a thread it has none of
        return "task"
    if item.get("next_act") in REPLY_ACTS or item.get("body"):
        return "reply"
    return "task"


def _is_commitment_matter(item: Mapping[str, Any]) -> bool:
    if item.get("kind_of_matter") == "promise":
        return True
    head = str(item.get("subject") or item.get("summary") or "").strip().lower()
    return head.startswith("you said:")


def _matter_action(item: Mapping[str, Any], kind: str) -> tuple[str, str]:
    from operating import needs_rank as nr
    if _is_commitment_matter(item):
        return "do", "Commitment"
    if kind == "reply":
        return "reply", "Reply"
    if kind == "late_po":
        return "check", "Check"
    if kind == "approve":
        return "approve", "Approve"
    if kind == "question":
        return "answer", "Answer"
    if kind == "waiting":
        return "check", "Waiting"
    if kind == "alert":
        return "decide", "Decide"
    label = nr.concrete_step_label(
        "enter" if item.get("next_act") == "system_write" else "do",
        next_act=str(item.get("next_act") or ""),
        kind=kind,
        person=clean_person(item.get("counterpart") or item.get("sender")) or "",
        title=str(item.get("subject") or ""),
        line=str(item.get("summary") or item.get("note") or ""),
        ask=str(item.get("ask") or ""),
        object_type=str(item.get("object_type") or ""),
    )
    return "do", label


def _item_section_and_badge(
    *,
    event_type: Optional[str],
    alert_kind: Optional[str],
    explicit_section: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    if event_type in PRICING_EVENTS or alert_kind in ("margin_loss", "price_exception") or alert_kind in PRICING_EVENTS:
        return "pricing", FINANCIALS_BADGES.get(event_type or "") or FINANCIALS_BADGES.get(alert_kind or "")
    if explicit_section == "financials" or event_type in FINANCIALS_EVENTS:
        return "financials", FINANCIALS_BADGES.get(event_type or "")
    if alert_kind == "quality_hold" or event_type in HOLD_EVENTS or alert_kind in HOLD_EVENTS:
        badge = HOLD_BADGES.get(event_type or "") or HOLD_BADGES.get(alert_kind or "") or "Quality hold"
        return "holds", badge
    return explicit_section or None, None


def _clean_plain(text: Any) -> str:
    if text is None:
        return ""
    raw = str(text).replace("\u2014", " - ").replace("\u2013", " - ").strip()
    if not raw:
        return ""
    cleaned = clean_text(raw, strip_email_noise=True)
    out = str(counted_words(cleaned) or "").strip() if cleaned else ""
    if out:
        out = _POSSESSIVE_SPACE_RE.sub(r"\1", out)
    return out


def _clean_alert_line_against_title(title: str, line: str) -> str:
    """Strip a duplicated leading customer/record title (and any trailing possessive ``'s``)
    from an alert's body line and sentence-case the remainder so rows never split as
    ``A1 American / 's price...`` or ``EUROFINA / ordered USD...``."""
    clean_title = (title or "").strip()
    clean_line = (line or "").strip()
    if not clean_title or not clean_line:
        return clean_line
    low_title = clean_title.lower()
    low_line = clean_line.lower()
    if not low_line.startswith(low_title):
        return clean_line
    rest = clean_line[len(clean_title):]
    if not rest:
        return clean_line
    # Handle possessive lead-in: "A1 American's price for..." -> "Price for..."
    poss = re.match(r"^\s*['\u2019]s\s+(.+)$", rest)
    if poss:
        return _sentence_case(poss.group(1).strip())
    # Handle subject-verb lead-in: "EUROFINA ordered USD..." -> "Ordered USD..."
    # and "Exac Distribution has no orders..." -> "No orders..."
    if rest[0].isspace() or rest[0] in (":", "-", ","):
        trimmed = rest.lstrip(" \t:,-")
        if trimmed:
            if trimmed.lower().startswith("has no orders "):
                trimmed = "No orders " + trimmed[len("has no orders "):]
            return _sentence_case(trimmed)
    return clean_line


def _sentence_case(text: str) -> str:
    """Capitalize a lowercase-starting action phrase without touching acronyms or URLs."""
    if not text or not text[0].islower():
        return text
    if text.startswith(("http://", "https://")):
        return text
    first_word = text.split(" ", 1)[0]
    if "@" in first_word or "." in first_word:
        return text
    return text[0].upper() + text[1:]


def _extract_matter_enrichment(
    item: Mapping[str, Any],
    detail: Mapping[str, Any],
    queue_item: Optional[Mapping[str, Any]],
) -> tuple[
    Optional[str],
    Optional[str],
    Optional[str],
    list[str],
    list[m.HomeNeedLink],
    str,
    str,
    str,
    Optional[str],
]:
    """Pull canonical record ref, concrete facts, record links, and human-readable summary/note/
    quote/person from a matter's ``sources_detail`` and (when present) its originating autopilot
    queue item (e.g. ``qc_hold`` with lot/batch evidence and affected sales orders)."""
    from operating import autopilot_queue

    qbody = (queue_item.get("body") or {}) if isinstance(queue_item, Mapping) else {}
    prepared = qbody.get("prepared") if isinstance(qbody.get("prepared"), Mapping) else {}
    happened = qbody.get("happened") if isinstance(qbody.get("happened"), Mapping) else {}
    fields = happened.get("fields") if isinstance(happened.get("fields"), Mapping) else {}

    raw_affected = [
        a for a in (prepared.get("affected") or detail.get("affected") or ())
        if isinstance(a, Mapping)
    ]
    affected: list[Mapping[str, Any]] = []
    seen_orders: set[str] = set()
    for a in raw_affected:
        okey = autopilot_queue.order_key(a.get("order_number"))
        if okey and okey in seen_orders:
            continue
        if okey:
            seen_orders.add(okey)
        affected.append(a)

    raw_evidence = [
        e for e in (prepared.get("evidence") or detail.get("evidence") or ())
        if isinstance(e, Mapping)
    ]
    task_obj = prepared.get("task") if isinstance(prepared.get("task"), Mapping) else (
        detail.get("task") if isinstance(detail.get("task"), Mapping) else None
    )
    raw_links = [
        lnk for lnk in (*(prepared.get("links") or ()), *(detail.get("links") or ()))
        if isinstance(lnk, Mapping)
    ]

    # Collect candidate object IDs / object hrefs in priority order:
    # primary record (lot/batch/task/detail records) first, then affected orders.
    ref_candidates: list[Any] = []
    ref_candidates.extend(detail.get("records") or ())
    for k in ("object_id", "record", "lot_object_id", "batch_object_id", "order_object_id"):
        if detail.get(k):
            ref_candidates.append(detail[k])
    for e in raw_evidence:
        if e.get("object_id"):
            ref_candidates.append(e["object_id"])
    if task_obj and task_obj.get("object_id"):
        ref_candidates.append(task_obj["object_id"])
    if happened.get("object_id"):
        ref_candidates.append(happened["object_id"])
    for a in affected:
        if a.get("object_id"):
            ref_candidates.append(a["object_id"])
    for lnk in raw_links:
        if lnk.get("href"):
            ref_candidates.append(lnk["href"])

    object_id, object_type, record_url = _record_ref(ref_candidates)

    # Build deduplicated canonical record links.
    links: list[m.HomeNeedLink] = []
    seen_hrefs: set[str] = set()

    def add_link(label: str, href: Optional[str]) -> None:
        if not href or href in seen_hrefs:
            return
        seen_hrefs.add(href)
        links.append(m.HomeNeedLink(label=label, href=href))

    for lnk in raw_links:
        cand_href = str(lnk.get("canonical_href") or lnk.get("href") or "").strip()
        _oid, _otype, url = _parse_object_href(cand_href)
        if url:
            add_link(str(lnk.get("label") or _RECORD_LABELS.get(_otype or "", "Open record")), url)
        elif cand_href.startswith(("/order?", "/account?", "/source?")):
            add_link(str(lnk.get("label") or "Open record"), cand_href)

    order_names = {
        str(a.get("object_id")): str(a.get("order_number") or "").strip()
        for a in affected if a.get("object_id")
    }
    order_count = sum(1 for oid in order_names if oid.startswith("SalesOrder:"))

    for cand in ref_candidates:
        oid, otype, url = _record_ref([cand])
        if not (oid and otype and url):
            continue
        label = _RECORD_LABELS.get(otype, "Open record")
        if otype == "SalesOrder" and order_count > 1 and order_names.get(oid):
            label = f"Open order {order_names[oid]}"
        add_link(label, url)

    # Build concrete, plain-English facts.
    facts: list[str] = []
    lot_no = str(prepared.get("lot") or fields.get("lot") or fields.get("lot_number") or "").strip()
    product = str(
        prepared.get("product") or prepared.get("item") or fields.get("product")
        or fields.get("item_no") or fields.get("item_description") or ""
    ).strip()
    if lot_no and product:
        facts.append(_clean_plain(f"Lot {lot_no} ({product})"))
    elif lot_no:
        facts.append(_clean_plain(f"Lot {lot_no}"))
    elif product:
        facts.append(_clean_plain(f"Product: {product}"))

    affected_labels: list[str] = []
    first_customer: Optional[str] = None
    for a in affected:
        ord_no = str(a.get("order_number") or "").strip()
        cust = str(a.get("customer") or "").strip()
        if cust and not first_customer:
            first_customer = cust
        if ord_no and cust:
            part = f"{ord_no} ({cust})"
        else:
            part = ord_no or cust or "1 open order"
        affected_labels.append(part)
        facts.append(_clean_plain(f"Affected order: {part}"))

    rec = prepared.get("recommendation")
    if isinstance(rec, str) and rec.strip():
        facts.append(_clean_plain(f"Recommended: {rec.strip()}"))
    for reason in prepared.get("reasons") or detail.get("reasons") or ():
        if isinstance(reason, str) and reason.strip():
            facts.append(_clean_plain(reason))

    # Deduplicate facts preserving order (case-insensitive).
    dedup_facts: list[str] = []
    seen_facts: set[str] = set()
    for f in facts:
        if not f:
            continue
        fkey = f.lower()
        if fkey not in seen_facts:
            seen_facts.add(fkey)
            dedup_facts.append(f)
    facts = dedup_facts

    summary = _clean_plain(prepared.get("summary") or "")
    if summary and len(affected) < len(raw_affected):
        n = len(affected)
        said = "1 open order" if n == 1 else f"{n} open orders"
        summary = re.sub(r"holds up \d+ open orders?", "holds up " + said, summary)
        summary = re.sub(r"\d+ open order\(s\) affected", said + " affected", summary)

    action_obj = prepared.get("action") if isinstance(prepared.get("action"), Mapping) else {}
    prep_note = _clean_plain(prepared.get("note") or action_obj.get("note") or "")
    prep_quote = _clean_plain(prepared.get("context") or happened.get("snippet") or "")
    person_hint = clean_person(first_customer) or clean_person(happened.get("sender"))

    return object_id, object_type, record_url, facts, links, summary, prep_note, prep_quote, person_hint


def _split_scope_tail(text: str) -> tuple[str, str]:
    """Strip privacy/owner scope boilerplate notices (such as 'Only you can see this.' or
    'This is on X's list, not yours.') from any line of ``text`` and return ``(body, scope)``."""
    lines = [ln.strip() for ln in str(text or "").split("\n")]
    if not lines:
        return "", ""
    body_parts: list[str] = []
    scopes: list[str] = []
    for ln in lines:
        if not ln:
            continue
        cleaned = ln
        for rx in (_SCOPE_OWNER_RE, _SCOPE_ONLY_YOU_RE):
            while True:
                hit = rx.search(cleaned)
                if not hit:
                    break
                scopes.append(hit.group(1).strip())
                cleaned = (cleaned[:hit.start()] + " " + cleaned[hit.end():]).strip()
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if cleaned:
            body_parts.append(cleaned)
    dedup_scopes = list(dict.fromkeys(s if s.endswith(".") else f"{s}." for s in scopes if s))
    return " ".join(body_parts).strip(), "\n".join(dedup_scopes)


def _strip_boilerplate(text: str) -> str:
    """Strip repetitive waiting/history boilerplate, bare hold stubs, and 'Still open?' lead-ins."""
    s = _STILL_OPEN_PREFIX_RE.sub("", str(text or "").strip()).strip()
    s = _NO_REPLY_HISTORY_PAREN_RE.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip().rstrip(";, ")
    if not s or _NO_REPLY_HISTORY_STANDALONE_RE.fullmatch(s) or _BARE_DATE_HOLD_STUB_RE.fullmatch(s):
        return ""
    return s


def _strip_person_prefix(text: str, person: Optional[str]) -> str:
    """Remove redundant leading 'Ricardo:' (including bare 'Ricardo:') when 'Ricardo' is
    already the row's person."""
    if not text or not person:
        return text
    cleaned = text.strip()
    name = person.strip()
    if not name:
        return cleaned
    first = name.split()[0]
    candidates = (name, first) if first and first != name else (name,)
    for cand in candidates:
        rx = re.compile(rf"^{re.escape(cand)}\s*:\s*", re.IGNORECASE)
        if rx.match(cleaned):
            return rx.sub("", cleaned, count=1).strip()
    return cleaned


def _reader_self_tokens(reader: Any) -> set[str]:
    """Normalized names/addresses identifying the signed-in reader, used to prevent
    self-nudges on 'Waiting for ...' items."""
    if reader is None:
        return set()
    tokens: set[str] = set()

    def _add_name(raw: Any) -> None:
        s = str(raw or "").strip().lower()
        if not s or "@" in s:
            return
        tokens.add(s)
        parts = s.split()
        if len(parts) >= 2:
            tokens.add(f"{parts[0]} {parts[-1]}")
        if parts:
            tokens.add(parts[0])

    def _add_email(raw: Any) -> None:
        s = str(raw or "").strip().lower()
        if not s or "@" not in s:
            return
        tokens.add(s)
        local = s.partition("@")[0]
        if local:
            tokens.add(local)
            first_local = re.split(r"[._+-]", local, maxsplit=1)[0]
            if first_local and len(first_local) >= 2:
                tokens.add(first_local)
        human = clean_person(s)
        if human:
            _add_name(human)

    _add_name(getattr(reader, "display_name", None))
    _add_name(getattr(reader, "name", None))
    _add_email(getattr(reader, "email", None))
    session = getattr(reader, "session", None)
    if session is not None:
        _add_name(getattr(session, "display_name", None))
        _add_name(getattr(session, "name", None))
        _add_email(getattr(session, "email", None))
        _add_email(getattr(session, "principal", None))
        for ident in getattr(session, "identities", ()) or ():
            if isinstance(ident, str):
                if "@" in ident:
                    _add_email(ident)
                else:
                    _add_name(ident)
    return tokens


def _is_reader_self(candidate: Optional[str], reader_tokens: set[str]) -> bool:
    if not candidate or not reader_tokens:
        return False
    low = candidate.strip().lower()
    if low in reader_tokens:
        return True
    cleaned = clean_person(candidate)
    if not cleaned:
        return False
    clow = cleaned.strip().lower()
    if clow in reader_tokens:
        return True
    parts = clow.split()
    if len(parts) >= 2 and parts[0] in reader_tokens:
        known_full_same_first = [
            t for t in reader_tokens
            if " " in t and t.split()[0] == parts[0]
        ]
        if not known_full_same_first:
            return True
        if f"{parts[0]} {parts[-1]}" in known_full_same_first:
            return True
    return False


_WAIT_GENERIC_TARGETS = frozenset({
    "them", "you", "reply", "response", "answer", "answers", "update", "updates",
    "confirmation", "the recipients", "recipients", "someone", "owner",
})
_WAIT_POSSESSIVE_RE = re.compile(
    r"^([A-Z][A-Za-z.-]+(?:\s+(?:and|&|or)\s+[A-Z][A-Za-z.-]+|\s+[A-Z][A-Za-z.-]+){0,3})['\u2019]s\b"
)
_WAIT_TO_INF_RE = re.compile(
    r"^([A-Z][A-Za-z.-]+(?:\s+(?:and|&|or)\s+[A-Z][A-Za-z.-]+|\s+[A-Z][A-Za-z.-]+){0,3})\s+to\s+[a-z]+\b"
)
_WAIT_FROM_RE = re.compile(
    r"\bfrom\s+([A-Z][A-Za-z.-]+(?:\s+(?:and|&|or)\s+[A-Z][A-Za-z.-]+|\s+[A-Z][A-Za-z.-]+){0,4})\b"
)
_WAIT_SHORT_NAME_RE = re.compile(
    r"^[A-Z][A-Za-z.-]+(?:\s+(?:and|&|or)\s+[A-Z][A-Za-z.-]+|\s+[A-Z][A-Za-z.-]+){0,3}$"
)


def _extract_waiting_counterpart(raw: str) -> str:
    """Extract the actual person(s) being waited on from waiting text such as
    'Vince and Ricardo to provide the listed data...', 'Stephen's answers on key access...',
    'Ricardo: Portal endpoints', or '... from Vince Alton'. Returns '' when no plausible
    counterpart name can be isolated (never returns a full sentence)."""
    s = (raw or "").strip(" .:")
    if not s:
        return ""
    if ":" in s:
        head, _, _tail = s.partition(":")
        head = head.strip(" .:")
        if head and _WAIT_SHORT_NAME_RE.match(head) and head.lower() not in _WAIT_GENERIC_TARGETS:
            return head
    for rx in (_WAIT_POSSESSIVE_RE, _WAIT_TO_INF_RE):
        hit = rx.match(s)
        if hit:
            cand = hit.group(1).strip(" .:")
            if cand and cand.lower() not in _WAIT_GENERIC_TARGETS:
                return cand
    # Prefer trailing "from <Person>" (e.g. "Waiting for needed date from Vince Alton")
    from_hits = list(_WAIT_FROM_RE.finditer(s))
    if from_hits:
        cand = from_hits[-1].group(1).strip(" .:")
        if cand and cand.lower() not in _WAIT_GENERIC_TARGETS:
            return cand
    if _WAIT_SHORT_NAME_RE.match(s) and s.lower() not in _WAIT_GENERIC_TARGETS:
        return s
    return ""


def _norm_words(text: str) -> str:
    return _NORM_WORD_RE.sub(" ", (text or "").lower()).strip()


def _clean_hold_title_and_impact(title: str) -> tuple[str, Optional[str]]:
    """Turn verbose 'QC hold or fail: Lot BC-25295D (AA-NA650) is rejected; it holds up 1 open order.'
    into crisp headline 'Lot BC-25295D rejected (AA-NA650)' and concise impact '1 open order affected'."""
    t = _HOLD_TITLE_PREFIX_RE.sub("", (title or "").strip()).strip()
    impact: Optional[str] = None
    m_lot = _HOLD_LOT_STATUS_RE.match(t)
    if m_lot:
        lot_part = m_lot.group(1).strip()
        product_part = (m_lot.group(2) or "").strip()
        raw_status = m_lot.group(3).lower().replace("-", " ")
        status_word = "rejected" if raw_status in ("rejected", "failed") else "on hold"
        if m_lot.group(4):
            count = int(m_lot.group(4))
            impact = "1 open order affected" if count == 1 else f"{count} open orders affected"
        headline = f"{lot_part} {status_word} ({product_part})" if product_part else f"{lot_part} {status_word}"
        return re.sub(r"\s{2,}", " ", headline).strip(), impact
    m = _HOLD_ON_HOLD_ORDERS_RE.search(t)
    if m:
        raw_status = m.group(1).lower().replace("-", " ")
        status_word = "rejected" if raw_status in ("rejected", "failed") else "on hold"
        count = int(m.group(2))
        impact = "1 open order affected" if count == 1 else f"{count} open orders affected"
        t = f"{t[:m.start()].strip()} {status_word}"
    elif _HOLD_ON_HOLD_END_RE.search(t):
        m_end = _HOLD_ON_HOLD_END_RE.search(t)
        raw_status = m_end.group(1).lower().replace("-", " ") if m_end else "on hold"
        status_word = "rejected" if raw_status in ("rejected", "failed") else "on hold"
        t = f"{_HOLD_ON_HOLD_END_RE.sub('', t).strip()} {status_word}"
    return re.sub(r"\s{2,}", " ", t).strip(), impact


def _clean_waiting_title_and_line(
    title: str,
    body: str,
    person: Optional[str],
    *,
    reader_tokens: set[str] = set(),
) -> tuple[str, str, Optional[str], str]:
    """Promote the real topic out of generic 'No answer yet from Ricardo' / 'Waiting for X'
    into the headline and surface 'Waiting on Ricardo' in action_label. Never assigns the
    signed-in reader as ``person``."""
    if _is_reader_self(person, reader_tokens):
        person = None
    m = _WAIT_TITLE_RE.match((title or "").strip())
    if not m:
        # a title that is not a wait's own ("Waiting for X") is a mail subject, and so may the line
        # be: no person is read out of them ("Re: URGENT ..." read as a person "Re", 12-02); the
        # person is the wait's counterpart or recipient from the data, else none
        if _is_reader_self(person, reader_tokens):
            person = None
        who = person or ""
        return title, body, person, f"Waiting on {who}" if who else "Waiting on reply"
    who_raw = m.group(1).strip(" .:")
    # Handle "Waiting for Ricardo: Portal endpoints" -> who="Ricardo", inline_topic="Portal endpoints"
    inline_topic = ""
    if ":" in who_raw:
        head_who, _, tail_topic = who_raw.partition(":")
        if head_who.strip() and tail_topic.strip():
            inline_topic = tail_topic.strip()
            extracted_who = _extract_waiting_counterpart(head_who.strip(" .:"))
        else:
            extracted_who = _extract_waiting_counterpart(who_raw)
    else:
        extracted_who = _extract_waiting_counterpart(who_raw)
        if not extracted_who and body:
            extracted_who = _extract_waiting_counterpart(body)
    who_clean = (clean_person(extracted_who) or extracted_who) if extracted_who else ""
    if not who_clean or who_clean.lower() in _WAIT_GENERIC_TARGETS or _is_reader_self(who_clean, reader_tokens):
        who_display = person or ""
    else:
        who_display = who_clean
    if not person and who_display and not _is_reader_self(who_display, reader_tokens):
        person = clean_person(who_display) or who_display
    if _is_reader_self(person, reader_tokens):
        person = None
        who_display = ""
    wait_label = f"Waiting on {who_display}" if who_display else "Waiting on reply"
    topic_source = body or inline_topic or (who_raw if not _WAIT_SHORT_NAME_RE.match(who_raw) else "")
    topic = _strip_person_prefix(topic_source, person or who_display).rstrip(".").strip()
    if topic:
        clipped = _sentence_case(clip_words(topic, 120))
        new_body = "" if len(topic) <= 120 else topic
        return clipped, new_body, person, wait_label
    fallback_title = f"Follow up with {who_display}" if who_display else "Waiting on reply"
    return fallback_title, "", person, wait_label


def _clean_commitment_title(title: str, *, has_due: bool) -> str:
    """Turn 'You said: renew the workbench-host-vince Portal access before Dec 14, 2026'
    into crisp 'Renew workbench-host-vince Portal access' when due_at already shows the date."""
    t = _COMMITMENT_PREFIX_RE.sub("", (title or "").strip()).strip()
    if has_due:
        t = _BEFORE_DATE_TAIL_RE.sub("", t).strip()
    t = re.sub(r"^([A-Za-z]+)\s+the\s+(?=[a-z0-9]+-[a-z0-9-]+)", r"\1 ", t, flags=re.IGNORECASE)
    return _sentence_case(t.rstrip(".")) or title


def _dedupe_line_against_title(
    title: str,
    body: str,
    *,
    is_hold: bool = False,
    is_commitment: bool = False,
) -> str:
    """Drop subtitle text that simply echoes the title, preserving any additional concrete info."""
    text = (body or "").strip()
    if not text:
        return ""
    if is_hold:
        text = _HOLD_TITLE_PREFIX_RE.sub("", text).strip()
        text = _HOLD_LEAD_SENTENCE_RE.sub("", text).strip()
        if not text:
            return ""
    cmp_text = _BEFORE_DATE_TAIL_RE.sub("", text).strip() if is_commitment else text
    norm_title_full = _norm_words(title)
    norm_title_body = _norm_words(_TITLE_LEAD_STRIP_RE.sub("", title))
    norm_body = _norm_words(cmp_text)
    if (
        not norm_body
        or norm_body == norm_title_full
        or norm_body == norm_title_body
        or (len(norm_title_body) >= 12 and (norm_title_full.find(norm_body) != -1 or norm_body.find(norm_title_body) != -1))
    ):
        return ""
    tok_title = _topic_tokens(norm_title_body or norm_title_full)
    tok_body = _topic_tokens(norm_body)
    if tok_body and tok_title and len(tok_body - tok_title) == 0:
        return ""
    return text


def _is_stub_note(note: str, detail: Mapping[str, Any], queue_item: Optional[Mapping[str, Any]]) -> bool:
    """True when ``note`` is empty or just a bare workflow label stub (like ``QC hold or fail``)."""
    body, _scope = _split_scope_tail(note or "")
    stripped = _strip_boilerplate(body).strip().rstrip(".")
    if not stripped:
        return True
    qbody = (queue_item.get("body") or {}) if isinstance(queue_item, Mapping) else {}
    stubs = {
        str(detail.get("autopilot") or "").strip().lower(),
        str(qbody.get("label") or "").strip().lower(),
        "qc hold or fail",
        "quality hold",
        "qc hold",
        "batch hold",
        "order hold",
    }
    stubs.discard("")
    return stripped.lower() in stubs


def _matter_item(
    item: Mapping[str, Any],
    *,
    queue_item: Optional[Mapping[str, Any]] = None,
    reader: Any = None,
) -> m.HomeNeedItem:
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    (
        object_id,
        object_type,
        record_url,
        facts,
        links,
        prep_summary,
        prep_note,
        prep_quote,
        person_hint,
    ) = _extract_matter_enrichment(item, detail, queue_item)
    kind = _matter_kind(item)
    action, action_label = _matter_action(item, kind)
    matter_id = str(item.get("item_id") or "")
    source = _matter_source(item)
    title = clean_subject(
        item.get("subject") or item.get("summary") or "Open work",
        fallback="Open work",
        max_len=160,
    )
    raw_note_body, _scope_tail = _split_scope_tail(str(item.get("note") or "").strip())
    clean_note_body = _strip_boilerplate(_clean_plain(raw_note_body))
    raw_summary_body, _ = _split_scope_tail(str(item.get("summary") or "").strip())
    raw_summary = _strip_boilerplate(_clean_plain(raw_summary_body))
    clean_prep_summary = _strip_boilerplate(_split_scope_tail(prep_summary)[0])
    if item.get("ask"):
        body_line = _sentence_case(_strip_boilerplate(_clean_plain(_split_scope_tail(str(item["ask"]))[0])))
    elif _is_stub_note(raw_note_body, detail, queue_item):
        # Replace bare workflow label stubs (e.g. "QC hold or fail.") with concrete summary + facts.
        base = clean_prep_summary or raw_summary
        affected_facts = [f for f in facts if f.startswith("Affected order:")]
        extra_bits = [f for f in affected_facts if f.split(":", 1)[1].strip() not in base]
        if extra_bits:
            joined = "; ".join(b.replace("Affected order: ", "") for b in extra_bits[:3])  # guard-ok: all affected orders are listed in item.facts
            suffix = f"Affected orders: {joined}." if len(extra_bits) > 1 else f"Affected order: {joined}."
            body_line = f"{base} {suffix}".strip() if base else suffix
        else:
            body_line = base
    else:
        body_line = _sentence_case(clean_note_body or clean_prep_summary or raw_summary)
    href = record_url or (links[0].href if links else f"/assist?item={quote(matter_id)}")
    event_type = (
        str(item.get("event_type") or detail.get("event_type") or detail.get("autopilot") or "") or None
    )
    alert_kind = str(item.get("alert_kind") or detail.get("alert_kind") or "") or None
    if not alert_kind and event_type in HOLD_EVENTS:
        alert_kind = "quality_hold"
    section, badge = _item_section_and_badge(event_type=event_type, alert_kind=alert_kind)
    reader_tokens = _reader_self_tokens(reader)
    is_waiting_item = kind == "waiting" or bool(_WAIT_TITLE_RE.match(title))
    raw_person = clean_person(item.get("sender"))
    if is_waiting_item:
        # For 'wait' matters, item['sender'] is the outgoing asker (typically the signed-in reader
        # themselves). Prefer explicit counterpart / recipients / title extraction over sender so
        # we never tell a user to 'Nudge <themselves>'.
        counterpart_clean = clean_person(item.get("counterpart"))
        if _is_reader_self(counterpart_clean, reader_tokens):
            counterpart_clean = None
        to_person: Optional[str] = None
        for recip in item.get("to") or ():
            cand = clean_person(recip)
            if cand and not _is_reader_self(cand, reader_tokens):
                to_person = cand
                break
        hint_clean = person_hint if not _is_reader_self(person_hint, reader_tokens) else None
        # the person waited on comes from the wait's own title ("Waiting for X: ..."), never from a
        # mail subject shown as the title ("Re: URGENT ..." read as a person "Re", 12-02 measure)
        own_wait = next((t for t in (title, str(item.get("summary") or "")) if _WAIT_TITLE_RE.match(t)), "")
        title_who = _extract_waiting_counterpart(_WAIT_TITLE_RE.match(own_wait).group(1)) if own_wait else ""
        if _is_reader_self(title_who, reader_tokens):
            title_who = ""
        sender_fallback = (
            raw_person
            if (raw_person and not _is_reader_self(raw_person, reader_tokens)
                and not counterpart_clean and not to_person and not title_who)
            else None
        )
        person = counterpart_clean or to_person or (clean_person(title_who) if title_who else None) or hint_clean or sender_fallback or None
    else:
        person = raw_person or person_hint or None
        if _is_reader_self(person, reader_tokens):
            # who asked is never the reader on their own list (12-02)
            other = clean_person(item.get("counterpart")) or (
                person_hint if not _is_reader_self(person_hint, reader_tokens) else None)
            person = other or None

    is_hold = section == "holds" or bool(_HOLD_TITLE_PREFIX_RE.match(title))
    hold_impact: Optional[str] = None
    if is_hold:
        title, hold_impact = _clean_hold_title_and_impact(title)

    raw_due_at = item.get("due_at")
    effective_due_at = raw_due_at
    if raw_due_at:
        due_dt = _moment(raw_due_at)
        basis_dt = _moment(item.get("basis_at"))
        opened_dt = _moment(item.get("opened_at") or item.get("created_at"))
        ref_dt = max((t for t in (basis_dt, opened_dt) if t is not None), default=None)
        if due_dt is not None and ref_dt is not None:
            if item.get("kind_of_matter") != "task" and due_dt < ref_dt - timedelta(days=1):
                effective_due_at = None
            elif (
                (item.get("kind_of_matter") == "conversation" or kind in ("reply", "waiting"))
                and (due_dt.date() < ref_dt.date() or (ref_dt - due_dt) > timedelta(hours=12))
                and not (ref_dt - due_dt <= timedelta(days=1) and "overdue" in f"{title} {raw_summary}".lower())
            ):
                effective_due_at = None

    is_commitment = _is_commitment_matter(item)
    if is_commitment:
        title = _clean_commitment_title(title, has_due=bool(effective_due_at))

    quote_text = clean_text(item.get("message") or prep_quote or "", max_len=2400, strip_email_noise=True) or None

    # Strip person prefix first so a stub like "Ricardo:" is recognized as blank and falls
    # back to quote_text before waiting-headline promotion and title deduplication.
    body_line = _strip_person_prefix(body_line, person)
    if not body_line and quote_text:
        q_clean = _strip_person_prefix(_strip_boilerplate(_split_scope_tail(quote_text)[0]), person)
        if q_clean:
            body_line = q_clean

    if kind == "waiting" or _WAIT_TITLE_RE.match(title):
        title, body_line, person, action_label = _clean_waiting_title_and_line(
            title, body_line, person, reader_tokens=reader_tokens,
        )

    body_line = _strip_person_prefix(body_line, person)
    body_line = _dedupe_line_against_title(title, body_line, is_hold=is_hold, is_commitment=is_commitment)
    if _MC_TASK_STUB_RE.fullmatch(body_line):
        body_line = ""
    if is_hold and hold_impact:
        if body_line:
            if hold_impact.lower() not in body_line.lower():
                body_line = f"{hold_impact} · {body_line}"
        else:
            body_line = hold_impact

    ask_raw = _split_scope_tail(str(item.get("ask") or "") or prep_note)[0]
    ask = _sentence_case(_strip_boilerplate(_clean_plain(ask_raw))) or None

    if body_line:
        body_line = _sentence_case(body_line)

    # When a Decisions row's title explicitly frames ``person`` as the requester asking the
    # signed-in reader for an action (e.g. "Stefan asks Keenan for the K18 peptide CoA"),
    # avoid rendering "<Requester>: Send..." which makes it look like the requester owns the
    # todo; prefix the line with "Requested by <Requester>:" instead.
    if not is_waiting_item and person and body_line and title:
        first_tok = re.split(r"[\s,]+", person.strip())[0]
        if first_tok and len(first_tok) >= 2 and re.match(
            rf"^{re.escape(first_tok)}\b(?:\s+[A-Z][\w'.-]+)?\s+"
            r"(?:asks?|requested|requests|sends?|sent|mentions?|wants?|needs?)\b",
            title.strip(),
            re.IGNORECASE,
        ):
            if not body_line.lower().startswith("requested by "):
                body_line = f"Requested by {person}: {body_line}"
            person = None

    # Never let privacy/owner scope notices ("Only you can see this.") replace or pollute item.line.
    line = body_line

    if ask and (ask == body_line or _norm_words(ask) == _norm_words(title)):
        ask = None
    return m.HomeNeedItem(
        id=f"matter:{matter_id}",
        kind=kind,
        source=source,
        source_label=SOURCE_WORDS[source],
        title=title,
        line=line,
        person=person,
        basis_at=_iso(item.get("basis_at")),
        due_at=_iso(effective_due_at),
        state="unverified" if item.get("state") == "unverified" else "open",
        still_open=bool(item.get("still_open")),
        draft_ready=bool(item.get("body")),
        action=action,
        action_label=action_label,
        href=href,
        matter_id=matter_id,
        quote=quote_text,
        ask=ask,
        body=str(item.get("body") or "") or None,
        to=[str(x) for x in item.get("to") or ()],
        next_act=str(item.get("next_act") or "") or None,
        plan_status=str(item.get("plan_status") or "") or None,
        verified_at=_iso(item.get("verified_at")),
        object_id=object_id,
        object_type=object_type,
        event_type=event_type,
        alert_kind=alert_kind,
        section=section,
        badge=badge,
        facts=facts,
        links=links,
        rank=1,
    )


def _late_item(po: m.LatePo, *, uncertain: bool = False) -> m.HomeNeedItem:
    object_id, object_type, _url = _record_ref([po.object_id])
    person = clean_text(po.supplier) or None
    reason = _clean_plain(po.reason)
    line = reason or (
        "May already be closed or missed in the data; check it."
        if uncertain
        else "Check the late purchase order."
    )
    title = clean_text(fix_po_prefix("PO", po.label)) or "Late PO"
    return m.HomeNeedItem(
        id=f"late:{po.object_id}",
        kind="late_po",
        source="pos",
        source_label=SOURCE_WORDS["pos"],
        title=title,
        line=line,
        person=person,
        basis_at=po.due_date,
        due_at=po.due_date,
        state="uncertain" if uncertain else "open",
        action="check",
        action_label="Check",
        href=po.open_url or object_url(object_type or "PurchaseOrder", po.object_id),
        object_id=object_id or po.object_id,
        object_type=object_type or "PurchaseOrder",
        amount=None if uncertain or po.amount_suspect else po.amount,
        days_late=po.days_late,
        rank=1,
    )


def _alert_item(item: m.BriefingItem) -> m.HomeNeedItem:
    amount = (
        item.amount
        if item.amount is not None and not item.amount_suspect and not item.amount_disagree
        else None
    )
    if amount is not None:
        cleaned_amt = clean_money_amount(amount.amount)
        if cleaned_amt is not None and cleaned_amt != amount.amount:
            amount = m.Money(amount=cleaned_amt, currency=amount.currency)
    summary = _clean_plain(item.summary)
    if amount is None and str(item.event_type or "").strip().lower() == "customer_demand_drop":
        parsed_drop = _parse_demand_drop_shortfall(summary)
        if parsed_drop is not None and parsed_drop[0] > 0:
            amount = m.Money(
                amount=f"{parsed_drop[0].quantize(Decimal('0.01'))}",
                currency=parsed_drop[1],
            )
    next_action = _clean_plain(item.next_action.text)
    line = summary or next_action
    ask = next_action if (next_action and next_action != line) else None
    event_type = str(item.event_type or "") or None
    alert_kind = str(item.alert_kind or "") or None
    section, badge = _item_section_and_badge(
        event_type=event_type,
        alert_kind=alert_kind,
        explicit_section=str(item.section or "") or None,
    )
    state = "unverified" if item.carried else "open"
    alert_links: list[m.HomeNeedLink] = []
    if item.open_url:
        alert_links.append(
            m.HomeNeedLink(
                label=_RECORD_LABELS.get(str(item.object_type or ""), "Open record"),
                href=item.open_url,
            )
        )
    fallback_title = clean_alert_label(event_type, item.label, alert_kind)
    title = clean_subject(item.subject_label or fallback_title, fallback=fallback_title, max_len=160)
    if section == "holds" or _HOLD_TITLE_PREFIX_RE.match(title):
        title, hold_impact = _clean_hold_title_and_impact(title)
        line = _dedupe_line_against_title(title, line, is_hold=True)
        if hold_impact:
            if line and hold_impact.lower() not in line.lower():
                line = f"{hold_impact} · {line}"
            elif not line:
                line = hold_impact
    else:
        line = _clean_alert_line_against_title(title, line)
    since_raw = getattr(item, "since", None)
    since_dt = _moment(since_raw)
    first_dt = _moment(item.first_seen)
    basis_at = (
        _iso(since_raw)
        if since_dt is not None and (first_dt is None or since_dt < first_dt)
        else item.first_seen
    )
    # Expose the exact pricing event kind on HomeNeedItem.alert_kind so UI grouping
    # cleanly separates pricing/margin reviews from demand-drop ("Customers ordering less") alerts.
    item_alert_kind = event_type if event_type in PRICING_EVENTS else alert_kind
    if event_type in PRICING_EVENTS:
        alert_action_label = "Review pricing"
    elif event_type == "customer_demand_drop":
        alert_action_label = "Draft a check-in"
    else:
        alert_action_label = "Decide"
    return m.HomeNeedItem(
        id=f"alert:{item.id}",
        kind="alert",
        source="alerts",
        source_label=SOURCE_WORDS["alerts"],
        title=title,
        line=line,
        ask=ask,
        person=clean_person(item.counterpart),
        basis_at=basis_at,
        due_at=None,
        state=state,
        action="decide",
        action_label=alert_action_label,
        href=item.open_url,
        object_id=item.object_id,
        object_type=item.object_type,
        amount=amount,
        days_late=item.days if item.days and item.days > 0 else None,
        event_type=event_type,
        alert_kind=item_alert_kind,
        section=section,
        badge=badge,
        links=alert_links,
        rank=1,
    )


def _feedback_item(row: Mapping[str, Any]) -> m.HomeNeedItem:
    label = clean_subject(
        row.get("label") or row.get("question") or row.get("note") or "Feedback",
        fallback="Feedback",
        max_len=160,
    )
    note = _clean_plain(row.get("note") or row.get("expected") or row.get("verdict") or "")
    fid = str(row.get("id") or "")
    return m.HomeNeedItem(
        id=f"feedback:{fid}",
        kind="feedback",
        source="feedback",
        source_label=SOURCE_WORDS["feedback"],
        title=label,
        line=note or "Read the feedback and decide what to do.",
        person=clean_person(row.get("reader_name")),
        basis_at=_iso(row.get("at")),
        action="decide",
        action_label="Triage",
        href=f"/feedback#{fid}",
        object_id=row.get("object_id"),
        object_type=row.get("object_type"),
        rank=1,
    )


def _gap_item(row: Mapping[str, Any]) -> m.HomeNeedItem:
    kind = str(row.get("kind") or "measure")
    name = str(row.get("name") or "")
    asked = int(row.get("asked") or 0)
    times = "once" if asked == 1 else f"{asked} times"
    return m.HomeNeedItem(
        id=f"gap:{kind}:{name}",
        kind="gap",
        source="gaps",
        source_label=SOURCE_WORDS["gaps"],
        title=f"{name} ({kind})",
        line=f"Asked {times}, no definition.",
        basis_at=_iso(row.get("last")),
        action="decide",
        action_label="Define",
        href="/data-health#answers-gaps",
        rank=1,
    )


def _queue_items_for_matters(backend: Any, items: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Batch-read originating autopilot queue items referenced by matters (one SQLite open)."""
    qids: list[str] = []
    for item in items:
        detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
        qid = detail.get("queue_item")
        if isinstance(qid, str) and qid:
            qids.append(qid)
    if not qids:
        return {}
    path_fn = getattr(backend, "_ap_queue_path", None)
    path = path_fn() if callable(path_fn) else None
    if path is None or not path.exists():
        return {}
    try:
        from operating import autopilot as ap
        queue = ap.Queue(path)
        try:
            out: dict[str, dict[str, Any]] = {}
            for qid in dict.fromkeys(qids):
                found = queue.item(qid)
                if found is not None:
                    out[qid] = found
            return out
        finally:
            queue.close()
    except Exception:  # noqa: BLE001 - best-effort enrichment; never breaks Home
        LOG.debug("home needs: queue enrichment skipped", exc_info=True)
        return {}


LEGACY_ZOMBIE_TASK_DAYS = 180
LEGACY_ZOMBIE_PLANNER_PAST_DUE_DAYS = 90
LEGACY_ZOMBIE_WAIT_DAYS = 120


def _is_legacy_zombie_matter(item: Mapping[str, Any], *, now: Optional[datetime] = None) -> bool:
    """True for stale legacy Planner/unupdated task matters (>180d undated Planner,
    >90d past-due recurring/stale Planner task with no recent activity, or >365d unupdated
    task with no future due_at) and ancient undated waits/promises (>120d without an
    upcoming due_at)."""
    kind = str(item.get("kind_of_matter") or "").strip().lower()
    if kind not in ("task", "wait", "promise"):
        return False
    ref = now or _et_now()[0]
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    due = _moment(item.get("due_at"))
    if due is not None and due >= ref:
        return False
    basis = _moment(item.get("basis_at"))
    touched = _moment(item.get("touched_at"))
    last = max((t for t in (basis, touched) if t is not None), default=None)
    if last is None:
        return False
    if kind in ("wait", "promise"):
        if due is None and last < ref - timedelta(days=LEGACY_ZOMBIE_WAIT_DAYS):
            return True
        return False
    # task
    src = str(item.get("source") or item.get("channel") or "").lower()
    note = str(item.get("note") or item.get("detail") or "").lower()
    subj = str(item.get("subject") or "").lower()
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    recs = " ".join(str(r) for r in (detail.get("records") or ())).lower()
    is_planner = (
        "planner" in src
        or "planner" in note
        or subj.startswith("plannertask:")
        or "plannertask:" in recs
    )
    if is_planner and due is None and last < ref - timedelta(days=LEGACY_ZOMBIE_TASK_DAYS):
        return True
    if is_planner and due is not None:
        planner_cutoff = ref - timedelta(days=LEGACY_ZOMBIE_PLANNER_PAST_DUE_DAYS)
        if due < planner_cutoff and last < planner_cutoff:
            return True
    max_cutoff = ref - timedelta(days=LEGACY_ZOMBIE_DAYS)
    if last < max_cutoff and (due is None or due < max_cutoff):
        return True
    return False


def _is_planner_or_placeholder_matter(item: Mapping[str, Any]) -> bool:
    """True for automated Microsoft Planner assignment notification emails (``@odspnotify``),
    non-actionable HR-withheld placeholder cards, or automated escalations."""
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    readings = detail.get("readings") or ()
    for r in readings:
        if isinstance(r, (list, tuple)) and len(r) >= 2:
            if "@odspnotify" in str(r[1] or "").lower():
                return True
        elif "@odspnotify" in str(r or "").lower():
            return True
    for field in ("subject", "summary", "note", "detail", "message"):
        val = str(item.get(field) or "").strip()
        if val and _PLANNER_NOTICE_RE.search(val):
            return True
    return False


def _filtered_reply_matter(item: Mapping[str, Any], *, now: Optional[datetime] = None) -> bool:
    """True when a matter is a stale (>14 days) ``needs_my_reply`` / ``reply_owed`` alert,
    an automated Microsoft / Teams / Planner notification, an agent self-notification,
    an automated IT / system monitoring alert, an HR-withheld placeholder, or a stale legacy
    zombie task/wait."""
    from operating.assist_plan_hygiene import is_low_signal_fyi_or_casual_ping
    from operating.assist_readings import is_automated_system_alert, is_noop_model_summary
    from operating.assist_waits import is_agent_notification, is_ephemeral_promise
    from operating.pg.alerts import (
        REPLY_ALERT_NAMES,
        is_automated_reply_alert,
        is_stale_reply_alert,
    )
    if _is_planner_or_placeholder_matter(item):
        return True
    if is_low_signal_fyi_or_casual_ping(item):
        return True
    if is_automated_system_alert(
        sender=item.get("sender") or "",
        subject=item.get("subject") or "",
        summary=item.get("summary") or "",
        note=item.get("note") or "",
        message=item.get("message") or "",
    ):
        return True
    has_actionable = bool(item.get("body") or item.get("options") or item.get("jobs"))
    if not has_actionable:
        raw_title = str(item.get("subject") or item.get("summary") or "").strip()
        raw_note = str(item.get("note") or item.get("message") or "").strip()
        if raw_title.lower() in ("prepared for you:", "prepared for you") or (not raw_title and not raw_note):
            return True
        if is_noop_model_summary(item.get("summary")) or is_noop_model_summary(item.get("note")):
            return True
    if is_agent_notification(
        item.get("summary") or "",
        item.get("note") or "",
        item.get("message") or "",
        item.get("subject") or "",
    ):
        return True
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    # Non-actionable or ephemeral promise/remark (no concrete deliverable, or already in progress).
    if item.get("kind_of_matter") == "promise" and not has_actionable:
        if (
            str(item.get("next_act") or "").strip().lower() == "nothing"
            and not item.get("due_at")
            and not item.get("ask")
        ) or is_ephemeral_promise(item.get("subject") or item.get("summary") or item.get("note") or ""):
            return True
    # Stale po_chase record check whose PO is already shipped/received/invoiced or status unknown.
    chk = detail.get("check") if isinstance(detail.get("check"), Mapping) else None
    if chk and chk.get("finding") == "po_chase":
        reasons_txt = " ".join(str(r) for r in (detail.get("reasons") or ())).lower()
        if any(tok in reasons_txt for tok in (
            "unknown in ", "shipped (", "delivered (", "received (", "supplier invoice(s) in ap",
        )):
            return True
    alert_ref = str(detail.get("alert") or "")
    alert_rule = alert_ref.split("|", 1)[0].strip().lower() if alert_ref else ""
    markers = {
        str(item.get("event_type") or "").strip().lower(),
        str(item.get("alert_kind") or "").strip().lower(),
        str(item.get("kind") or "").strip().lower(),
        str(detail.get("event_type") or "").strip().lower(),
        str(detail.get("alert_kind") or "").strip().lower(),
        alert_rule,
    }
    is_reply_alert = bool(markers & REPLY_ALERT_NAMES)
    if is_reply_alert and is_stale_reply_alert(item.get("basis_at"), now=now):
        return True
    sender_raw = str(item.get("sender") or "").strip().lower()
    subject_raw = str(item.get("subject") or "").strip()
    summary_raw = str(item.get("summary") or "").strip()
    if sender_raw == "cos@petrasoap.com":
        cos_text = " ".join(str(x) for x in (subject_raw, summary_raw, item.get("note")) if x)
        if _COS_SYSTEM_RE.search(cos_text):
            return True
    if is_reply_alert or item.get("channel") in ("mail", "teams") or _matter_kind(item) in ("reply", "alert"):
        if sender_raw and _NOREPLY_SENDER_RE.search(sender_raw):
            return True
        if (subject_raw and _CALENDAR_AUTO_RESPONSE_RE.match(subject_raw)) or (
            summary_raw and _CALENDAR_AUTO_RESPONSE_RE.match(summary_raw)
        ):
            return True
        text = " ".join(
            str(x) for x in (item.get("summary"), item.get("note"), item.get("message")) if x
        )
        if is_automated_reply_alert(
            text,
            sender=item.get("sender") or "",
            subject=item.get("subject") or "",
        ):
            return True
    return False


def _reader_identities(reader: Any) -> set[str]:
    session = getattr(reader, "session", None)
    raw = [
        getattr(reader, "email", None),
        getattr(reader, "key", None),
        getattr(session, "subject_oid", None),
        *(getattr(session, "identities", ()) or ()),
    ]
    return {str(v).strip().lower() for v in raw if v and str(v).strip().lower() != "unknown"}


_STAFF_ROWS_CACHE_LOCK = threading.Lock()
_STAFF_ROWS_CACHE: weakref.WeakKeyDictionary[Any, tuple[int, str, float, list[dict[str, Any]]]] = weakref.WeakKeyDictionary()
_STAFF_ROWS_CACHE_EPOCH = 0
_STAFF_ROWS_ATTR = "_home_staff_rows_cache"
_STAFF_ROWS_CACHE_TTL_SECONDS = 60.0


def _clear_staff_rows_cache() -> None:
    global _STAFF_ROWS_CACHE_EPOCH
    with _STAFF_ROWS_CACHE_LOCK:
        _STAFF_ROWS_CACHE_EPOCH += 1
        _STAFF_ROWS_CACHE.clear()


def _load_staff_rows(backend: Any) -> list[dict[str, Any]]:
    from operating import autopilot_roster as roster
    pg_dsn = getattr(backend, "pg_dsn", None) if backend is not None else None
    dsn_key = str(pg_dsn) if pg_dsn else None
    if backend is not None and dsn_key is not None:
        now_m = time.monotonic()
        with _STAFF_ROWS_CACHE_LOCK:
            epoch = _STAFF_ROWS_CACHE_EPOCH
            cached = getattr(backend, _STAFF_ROWS_ATTR, None)
            if cached is None:
                try:
                    cached = _STAFF_ROWS_CACHE.get(backend)
                except TypeError:
                    cached = None
            if (
                isinstance(cached, tuple)
                and len(cached) == 4
                and cached[0] == epoch
                and cached[1] == dsn_key
                and (now_m - cached[2]) < _STAFF_ROWS_CACHE_TTL_SECONDS
            ):
                return list(cached[3])
    rows: list[dict[str, Any]] = []
    if backend is not None and dsn_key is not None and callable(getattr(backend, "pg", None)):
        try:
            with backend.pg().connection() as conn:
                if conn.execute("SELECT to_regclass('biz.staff') IS NOT NULL").fetchone()[0]:
                    for pid, name, email, dept, title, reports, manager in conn.execute(
                        "SELECT person_id, COALESCE(to_jsonb(s)->>'name', ''), email, "
                        "to_jsonb(s)->>'department', "
                        "to_jsonb(s)->>'title', "
                        "COALESCE((to_jsonb(s)->>'reports_count')::int, 0), "
                        "COALESCE(to_jsonb(s)->>'manager', '') "
                        "FROM biz.staff s WHERE person_id IS NOT NULL"
                    ).fetchall():
                        rows.append({
                            "person_id": str(pid or "").strip().lower(),
                            "name": str(name or "").strip(),
                            "email": str(email or "").strip().lower(),
                            "department": str(dept or "").strip(),
                            "title": str(title or "").strip(),
                            "reports_count": int(reports or 0),
                            "manager": str(manager or "").strip(),
                        })
        except Exception:  # guard-ok: best-effort staff lookup falls back to org capture
            rows = []
    result = rows or roster._load_staff_rows()
    if backend is not None and dsn_key is not None and rows:
        with _STAFF_ROWS_CACHE_LOCK:
            entry = (_STAFF_ROWS_CACHE_EPOCH, dsn_key, time.monotonic(), list(rows))
            try:
                setattr(backend, _STAFF_ROWS_ATTR, entry)
            except (AttributeError, TypeError):
                try:
                    _STAFF_ROWS_CACHE[backend] = entry
                except TypeError:
                    pass
    return result


ALL_BROADCAST_SCOPES = frozenset({"qc", "purchasing", "sales"})


def _is_company_wide_leader(dept: str, title: str, reports_count: int, manager: str = "") -> bool:
    """True for executives (``EXEC``/``Executive``) or top-level company/operations leaders
    (``reports_count >= 15`` such as the GM/CEO, or ``reports_count >= 5`` with no manager
    and no single-specialty department like QA/QC, Finance, Sales, or Marketing)."""
    if dept.lower() in ("exec", "executive"):
        return True
    if reports_count >= 15:
        return True
    if reports_count >= 5 and not manager.strip():
        combined = f"{dept} {title}".strip()
        if not (_QC_ROLE_RE.search(combined) or _SALES_FINANCE_ROLE_RE.search(combined)):
            return True
    return False


def _matched_staff_rows(backend: Any, reader: Any) -> list[dict[str, Any]]:
    idents = _reader_identities(reader)
    if not idents:
        return []
    staff = _load_staff_rows(backend)
    return [
        r for r in staff
        if (r.get("person_id") and str(r["person_id"]).strip().lower() in idents)
        or (r.get("email") and str(r["email"]).strip().lower() in idents)
    ]


def _snapshot_primary_role(backend: Any, reader: Any) -> Optional[str]:
    """Primary functional role from the team-activity snapshot's learned work roles (e.g. a
    Purchasing buyer listed under legacy AD dept Customer Service with no job title)."""
    team_file_fn = getattr(backend, "_team_file", None)
    my_oids_fn = getattr(backend, "_my_oids", None)
    if not callable(team_file_fn) or not callable(my_oids_fn):
        return None
    try:
        from . import team_view as tv
        people = (tv.snapshot(team_file_fn()) or {}).get("people") or {}
        mine = my_oids_fn(reader)
        roles = {str(r).strip().lower() for oid in mine for r in ((people.get(oid) or {}).get("roles") or ())}
    except Exception:  # noqa: BLE001  # guard-ok: best-effort role lookup from optional team snapshot
        return None
    if not roles:
        return None
    if "purchasing" in roles and "customer_service" not in roles:
        return "purchasing"
    if "quality" in roles:
        return "quality"
    if "payables" in roles and "receivables" not in roles and "finance" not in roles:
        return "finance_ap"
    if "finance" in roles or "receivables" in roles:
        return "finance"
    if "purchasing" in roles:
        return "purchasing"
    if "customer_service" in roles:
        return "customer_service"
    if "production" in roles or "production_planning" in roles:
        return "production"
    return None


def reader_primary_role(backend: Any, reader: Any) -> Optional[str]:
    """Primary department/functional role for tailoring default Insights tiles and Assist
    workflow templates: one of ``owner``, ``executive``, ``purchasing``, ``customer_service``,
    ``finance_ap``, ``finance``, ``quality``, ``production``, ``engineering``, or ``None``
    when the reader has no matching staff row."""
    from operating import autopilot_roster as roster
    from . import feedback as fb
    if fb.owner_open(getattr(reader, "session", None)):
        return "owner"
    if fb.has_full_read_access(getattr(reader, "session", None)):
        return "executive"
    matched = _matched_staff_rows(backend, reader)
    if not matched:
        return _snapshot_primary_role(backend, reader)
    for r in matched:
        dept = str(r.get("department") or "").strip()
        title = str(r.get("title") or "").strip()
        reports_count = int(r.get("reports_count") or 0)
        manager = str(r.get("manager") or "").strip()
        if _is_company_wide_leader(dept, title, reports_count, manager):
            return "executive"
        if roster.is_non_operational_staff(department=dept, title=title):
            return "engineering"
        # Explicit job title overrides legacy AD department groupings (e.g. Diane Matriz:
        # title="Sourcing and Procurement Coordinator" under AD dept="Customer Service",
        # or Urmela Ramkissoon: title="Accounts Payable Clerk" under dept="Finance").
        if title:
            if _QC_ROLE_RE.search(title):
                return "quality"
            if _PURCHASING_ROLE_RE.search(title) and not _SALES_FINANCE_ROLE_RE.search(title):
                return "purchasing"
            if _AP_TITLE_RE.search(title) and not _AR_TITLE_RE.search(title):
                return "finance_ap"
            if _AR_TITLE_RE.search(title):
                return "finance"
            if roster.staff_matches_role("customer_service", department="", title=title):
                return "customer_service"
            if roster.staff_matches_role("finance", department="", title=title):
                return "finance"
            if roster.staff_matches_role("production_planning", department="", title=title):
                return "production"
        # Learned work role from actual system activity overrides broad legacy AD department
        # when no explicit title narrowed it (e.g. Purchasing buyer under AD Customer Service).
        snap_role = _snapshot_primary_role(backend, reader)
        if snap_role:
            return snap_role
        if roster.staff_matches_role("quality", department=dept, title=title) or _QC_ROLE_RE.search(dept):
            return "quality"
        if roster.staff_matches_role("purchasing", department=dept, title=title):
            return "purchasing"
        if roster.staff_matches_role("finance", department=dept, title=title):
            return "finance"
        if roster.staff_matches_role("customer_service", department=dept, title=title):
            return "customer_service"
        if _PURCHASING_MANAGER_DEPT_RE.search(dept):
            return "production"
        if _SALES_FINANCE_ROLE_RE.search(dept):
            return "customer_service"
    return None


def _reader_broadcast_scopes(backend: Any, reader: Any) -> frozenset[str]:
    """Which company-wide broadcast alert scopes (``qc``, ``purchasing``, ``sales``) this
    reader should receive when an alert is not explicitly addressed to their own mailbox:
    - Company owner (``owner_open``), Executives (``EXEC``), or top-level org leaders
      (``reports_count >= 15``, or ``reports_count >= 5`` without a manager/single-specialty dept)
      receive all broadcast scopes.
    - Explicit specialist job titles take precedence over legacy AD department groupings
      (e.g. a Sourcing & Procurement Coordinator under AD dept Customer Service gets
      ``purchasing`` only; an Accounts Payable Clerk under Finance gets ``purchasing`` only;
      a QA/QC Manager with 8 direct reports gets ``qc`` only).
    - Purchasing / Supply Chain / Operations / Warehouse staff (and Production/Ops managers
      with direct reports) receive ``purchasing`` broadcasts; individual-contributor
      Software/IT/Production engineers do not.
    - Sales / Account Management / Customer Service / AR & general Finance staff receive
      ``sales`` broadcasts.
    - Quality / QA / QC / Lab / Regulatory staff receive ``qc`` broadcasts.
    - Unmatched fixture readers (no staff row) keep all scopes so isolated tests stay intact."""
    from operating import autopilot_roster as roster
    from . import feedback as fb
    if fb.owner_open(getattr(reader, "session", None)) or fb.has_full_read_access(getattr(reader, "session", None)):
        return ALL_BROADCAST_SCOPES
    idents = _reader_identities(reader)
    if not idents:
        return ALL_BROADCAST_SCOPES
    matched = _matched_staff_rows(backend, reader)
    if not matched:
        return ALL_BROADCAST_SCOPES
    scopes: set[str] = set()
    for r in matched:
        dept = str(r.get("department") or "").strip()
        title = str(r.get("title") or "").strip()
        reports_count = int(r.get("reports_count") or 0)
        manager = str(r.get("manager") or "").strip()
        if _is_company_wide_leader(dept, title, reports_count, manager):
            return ALL_BROADCAST_SCOPES
        if roster.is_non_operational_staff(department=dept, title=title):
            continue
        # Title-first specialist routing prevents legacy AD department labels from bleeding
        # wrong-department broadcasts (e.g. Sourcing Coordinator in Customer Service dept,
        # Accounts Payable Clerk in Finance dept, or QA/QC Manager with 8 QA reports).
        if title:
            if _QC_ROLE_RE.search(title):
                scopes.add("qc")
                continue
            if _PURCHASING_ROLE_RE.search(title) and not _SALES_FINANCE_ROLE_RE.search(title):
                scopes.add("purchasing")
                continue
            if _AP_TITLE_RE.search(title) and not _AR_TITLE_RE.search(title):
                scopes.add("purchasing")
                continue
        combined = f"{dept} {title}".strip()
        if roster.staff_matches_role("quality", department=dept, title=title) or _QC_ROLE_RE.search(combined):
            scopes.add("qc")
        if (
            (reports_count > 0 and _PURCHASING_MANAGER_DEPT_RE.search(combined))
            or roster.staff_matches_role("purchasing", department=dept, title=title)
            or roster.staff_matches_role("production_planning", department=dept, title=title)
            or _PURCHASING_ROLE_RE.search(combined)
        ):
            scopes.add("purchasing")
        if (
            roster.staff_matches_role("customer_service", department=dept, title=title)
            or roster.staff_matches_role("finance", department=dept, title=title)
            or roster.staff_matches_role("receivables", department=dept, title=title)
            or _SALES_FINANCE_ROLE_RE.search(combined)
        ):
            scopes.add("sales")
    return frozenset(scopes)


def _reader_receives_qc_holds(backend: Any, reader: Any) -> bool:
    """True when ``reader`` is the company owner/executive (``owner_open``, ``EXEC`` dept,
    or ``reports_count >= 5``) or explicit Quality/QA/QC/Lab/Regulatory staff. Non-owner
    IT/Production/Engineering/Admin/Sales/Finance staff never receive broadcast QC holds."""
    return "qc" in _reader_broadcast_scopes(backend, reader)


_STRICT_PURCHASING_DRAFT_RE = re.compile(  # guard-ok: org-chart purchasing/procurement/buyer department/title check for personal PO chase drafts
    r"\b(?:purchasing|procurement|supply\s+chain|sourcing|buyer)\b",
    re.I,
)
_FINANCE_MARGIN_ROLE_RE = re.compile(  # guard-ok: org-chart finance/accounting/pricing department/title check for margin review drafts
    r"\b(?:finance|accounting|accountant|controller|pricing|revenue|commercial|billing|accounts?\s+receivable)\b",
    re.I,
)
_SALES_ACCOUNT_ROLE_RE = re.compile(  # guard-ok: org-chart sales/account-management department/title check for margin/customer drafts
    r"\b(?:sales|account\s+manag(?:er|ement)|account\s+executive|commercial|business\s+development)\b",
    re.I,
)
_CS_ROLE_RE = re.compile(  # guard-ok: org-chart customer-service/sales department/title check for customer order update drafts
    r"\b(?:customer\s+service|client\s+service|csr|support|account\s+manag(?:er|ement)|account\s+executive|sales)\b",
    re.I,
)
_SUGGESTION_PO_RULES = frozenset({
    "po_late", "po_due", "eta_slipped", "vendor_no_reply", "po_undated",
})
_SUGGESTION_MARGIN_RULES = frozenset({"negative_margin"})
_SUGGESTION_CUSTOMER_RULES = frozenset({"customer_order_late", "customer_order_at_risk"})


def _staff_identity_tokens(
    name: str,
    email: str,
    *,
    include_initials: bool = True,
) -> frozenset[str]:
    """Derive normalized matching tokens (email local-part, full name, first name, optional
    initials and 4-char first-name code) for comparing ERP ``purchaser`` / ``salesperson``
    fields against a staff directory row."""
    tokens: set[str] = set()
    em = str(email or "").strip().lower()
    if "@" in em:
        local = em.split("@", 1)[0].strip()
        if local and (include_initials or len(local) >= 3):
            tokens.add(local)
            first_local = re.split(r"[._-]+", local)[0]
            if len(first_local) >= (2 if include_initials else 3):
                tokens.add(first_local)
    nm = " ".join(str(name or "").strip().lower().split())
    if nm:
        tokens.add(nm)
        parts = [re.sub(r"[^a-z]", "", p) for p in nm.split()]
        parts = [p for p in parts if p]
        if parts:
            if len(parts[0]) >= (2 if include_initials else 3):
                tokens.add(parts[0])
            if include_initials and len(parts[0]) >= 4:
                tokens.add(parts[0][:4])
            if len(parts) >= 2:
                if include_initials:
                    tokens.add(parts[0][0] + parts[-1][0])
                tokens.add(f"{parts[0]} {parts[-1]}")
    return frozenset(tokens)


def _empty_suggestion_ownership() -> dict[str, Any]:
    return {
        "purchasing": False,
        "finance_margin": False,
        "finance_all": False,
        "customer_sales": False,
        "sales_rep": False,
        "tokens": frozenset(),
        "po_tokens": frozenset(),
        "other_sales_tokens": frozenset(),
    }


def is_fixture_routing(routing: Any, reader: Any = None) -> bool:
    """True ONLY for isolated fixture or non-employee test/local sessions that carry no
    real employee identity (``basis == "fixture"``, or ``basis == "not_an_employee"`` with
    ``everything=True`` and no email/person_id on ``reader``)."""
    if routing is None:
        return False
    if isinstance(routing, Mapping):
        basis = str(routing.get("basis") or "").strip()
        everything = bool(routing.get("everything", False))
    else:
        basis = str(getattr(routing, "basis", None) or "").strip()
        everything = bool(getattr(routing, "everything", False))
    if basis == "fixture":
        return True
    if basis == "not_an_employee" and everything:
        session = getattr(reader, "session", None)
        has_real_identity = bool(
            getattr(reader, "email", None)
            or getattr(session, "subject_oid", None)
            or (getattr(session, "identities", ()) or ())
        )
        return not has_real_identity
    return False


def reader_suggestion_ownership(
    backend: Any,
    reader: Any,
    *,
    is_fixture: bool = False,
) -> Optional[dict[str, Any]]:
    """Personal operational draft ownership for ``/api/suggestions`` (Assist Ready drafts).
    Returns ``None`` ONLY for fixture readers (``is_fixture=True``) so isolated fixture
    tests stay intact. For any real non-fixture reader whose staff directory row cannot be
    matched (or when the directory is empty), fails closed by returning an empty-ownership
    dict so no unrelated company-wide drafts leak into their personal ``Needs you``.

    Crucially, read-access privileges (``owner_open``, ``has_full_read_access``, Portal
    ``ADMIN``/``SUPER_ADMIN``, or executive ``reports_count >= 15``) NEVER turn an admin,
    IT/Production engineer, or executive into the operational owner of Purchasing vendor
    chases or Sales/Finance margin reviews. Ownership comes strictly from the employee's
    functional role (department, job title, learned team role) and record-level owner
    assignment (``purchaser`` on POs, ``salesperson`` on SOs)."""
    from operating import autopilot_roster as roster
    if is_fixture:
        return None
    idents = _reader_identities(reader)
    if not idents:
        return _empty_suggestion_ownership()
    staff = _load_staff_rows(backend)
    if not staff:
        return _empty_suggestion_ownership()
    matched = [
        r for r in staff
        if (r.get("person_id") and str(r["person_id"]).strip().lower() in idents)
        or (r.get("email") and str(r["email"]).strip().lower() in idents)
    ]
    if not matched:
        return _empty_suggestion_ownership()

    purchasing = False
    finance_margin = False
    finance_all = False
    customer_sales = False
    sales_rep = False
    any_operational_row = False
    snap_role = _snapshot_primary_role(backend, reader)

    for r in matched:
        dept = str(r.get("department") or "").strip()
        title = str(r.get("title") or "").strip()
        if roster.is_non_operational_staff(department=dept, title=title):
            continue
        if title:
            if _QC_ROLE_RE.search(title):
                continue
            if _STRICT_PURCHASING_DRAFT_RE.search(title) and not _SALES_ACCOUNT_ROLE_RE.search(title):
                purchasing = True
                any_operational_row = True
                continue
            if _AP_TITLE_RE.search(title) and not _AR_TITLE_RE.search(title):
                continue
            if _FINANCE_MARGIN_ROLE_RE.search(title):
                finance_margin = True
                finance_all = True
                any_operational_row = True
                continue
            if _SALES_ACCOUNT_ROLE_RE.search(title):
                finance_margin = True
                customer_sales = True
                sales_rep = True
                any_operational_row = True
                continue
            if _CS_ROLE_RE.search(title):
                customer_sales = True
                any_operational_row = True
                continue
        if _STRICT_PURCHASING_DRAFT_RE.search(dept) or snap_role == "purchasing":
            purchasing = True
            any_operational_row = True
        if _FINANCE_MARGIN_ROLE_RE.search(dept) or snap_role == "finance":
            finance_margin = True
            finance_all = True
            any_operational_row = True
        if _SALES_ACCOUNT_ROLE_RE.search(dept):
            finance_margin = True
            customer_sales = True
            sales_rep = True
            any_operational_row = True
        elif _CS_ROLE_RE.search(dept) or snap_role == "customer_service":
            customer_sales = True
            any_operational_row = True

    # Populate identity tokens ONLY for operational staff (never for IT/Tech/QA/Production ICs
    # or executives without an operational title/dept) and NEVER allow 2-letter initials to match
    # ERP PO ``purchaser`` codes, preventing false-positive buyer collisions.
    my_tokens: set[str] = set()
    my_po_tokens: set[str] = set()
    if any_operational_row:
        for r in matched:
            r_name = str(r.get("name") or "")
            r_email = str(r.get("email") or "")
            my_tokens.update(_staff_identity_tokens(r_name, r_email, include_initials=True))
            my_po_tokens.update(_staff_identity_tokens(r_name, r_email, include_initials=False))
        d_name = str(getattr(reader, "display_name", "") or "")
        d_email = str(getattr(reader, "email", "") or "")
        my_tokens.update(_staff_identity_tokens(d_name, d_email, include_initials=True))
        my_po_tokens.update(_staff_identity_tokens(d_name, d_email, include_initials=False))

    my_ids = {str(r.get("person_id") or "").strip().lower() for r in matched if r.get("person_id")}
    my_emails = {str(r.get("email") or "").strip().lower() for r in matched if r.get("email")}
    other_sales_tokens: set[str] = set()
    for r in staff:
        pid = str(r.get("person_id") or "").strip().lower()
        em = str(r.get("email") or "").strip().lower()
        if (pid and pid in my_ids) or (em and em in my_emails):
            continue
        r_title = str(r.get("title") or "").strip()
        r_dept = str(r.get("department") or "").strip()
        if _SALES_ACCOUNT_ROLE_RE.search(r_title) or _SALES_ACCOUNT_ROLE_RE.search(r_dept):
            other_sales_tokens.update(_staff_identity_tokens(str(r.get("name") or ""), em, include_initials=True))
    other_sales_tokens -= my_tokens

    return {
        "purchasing": purchasing,
        "finance_margin": finance_margin,
        "finance_all": finance_all,
        "customer_sales": customer_sales,
        "sales_rep": sales_rep,
        "tokens": frozenset(my_tokens),
        "po_tokens": frozenset(my_po_tokens),
        "other_sales_tokens": frozenset(other_sales_tokens),
    }


def suggestion_row_owned_by_reader(
    rule: str,
    owner_code: str,
    ownership: Mapping[str, Any],
) -> bool:
    """Whether one suggestion alert row (given its rule and ERP record owner such as
    ``purchase_orders.purchaser`` or ``sales_orders.salesperson``) belongs in this
    reader's personal ``Needs you`` / ``Ready drafts`` queue."""
    ev = str(rule or "").strip().lower()
    owner_norm = " ".join(str(owner_code or "").strip().lower().split())
    tokens: frozenset[str] = ownership.get("tokens") or frozenset()
    po_tokens: frozenset[str] = ownership.get("po_tokens") if "po_tokens" in ownership else tokens
    if ev in _SUGGESTION_PO_RULES:
        if owner_norm:
            return owner_norm in po_tokens
        return bool(ownership.get("purchasing"))
    if ev in _SUGGESTION_MARGIN_RULES:
        if not ownership.get("finance_margin"):
            return False
        if ownership.get("finance_all"):
            return True
        if not owner_norm:
            return True
        if owner_norm in tokens:
            return True
        return False
    if ev in _SUGGESTION_CUSTOMER_RULES:
        if not ownership.get("customer_sales"):
            return False
        if ownership.get("sales_rep"):
            return (not owner_norm) or (owner_norm in tokens)
        if owner_norm and owner_norm in (ownership.get("other_sales_tokens") or frozenset()):
            return False
        return True
    return False


def _broadcast_scope_of_event(event_type: str, alert_kind: str = "") -> Optional[str]:
    ev = str(event_type or "").strip().lower()
    ak = str(alert_kind or "").strip().lower()
    if ev in QC_HOLD_EVENTS or ak in QC_HOLD_EVENTS:
        return "qc"
    if ev in PURCHASING_BROADCAST_EVENTS or ak in PURCHASING_BROADCAST_EVENTS:
        return "purchasing"
    if (
        ev in SALES_BROADCAST_EVENTS
        or ak in SALES_BROADCAST_EVENTS
        or ev in PRICING_EVENTS
        or ak in PRICING_EVENTS
        or ev.startswith(("customer_order_", "price_below_"))
        or ak.startswith(("customer_order_", "price_below_"))
    ):
        return "sales"
    return None


def _is_qc_hold_matter(item: Mapping[str, Any]) -> bool:
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    markers = {
        str(item.get("event_type") or "").strip().lower(),
        str(item.get("alert_kind") or "").strip().lower(),
        str(detail.get("event_type") or "").strip().lower(),
        str(detail.get("alert_kind") or "").strip().lower(),
        str(detail.get("autopilot") or "").strip().lower(),
    }
    return bool(markers & QC_HOLD_EVENTS)


def _matter_broadcast_scope(item: Mapping[str, Any]) -> Optional[str]:
    detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    for ev in (
        item.get("event_type"),
        item.get("alert_kind"),
        detail.get("event_type"),
        detail.get("alert_kind"),
        detail.get("autopilot"),
    ):
        scope = _broadcast_scope_of_event(str(ev or ""))
        if scope:
            return scope
    return None


def _is_qc_hold_alert(item: Any) -> bool:
    ev = str(getattr(item, "event_type", "") or "").strip().lower()
    ak = str(getattr(item, "alert_kind", "") or "").strip().lower()
    return ev in QC_HOLD_EVENTS or ak in QC_HOLD_EVENTS


def _alert_broadcast_scope(item: Any) -> Optional[str]:
    return _broadcast_scope_of_event(
        str(getattr(item, "event_type", "") or ""),
        str(getattr(item, "alert_kind", "") or ""),
    )


def _explicitly_addressed_to_reader(item: Any, reader: Any) -> bool:
    idents = _reader_identities(reader)
    if isinstance(item, Mapping):
        if item.get("handed") or item.get("followed"):
            return True
        detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
        vals = [
            item.get("mailbox"), item.get("concerns"),
            detail.get("mailbox"), detail.get("assigned_to"), detail.get("concerns"),
        ]
    else:
        if getattr(item, "followed", False):
            return True
        vals = [
            getattr(item, "mailbox", None),
            getattr(item, "concerns", None),
            getattr(item, "buyer", None),
            getattr(item, "owner", None),
        ]
    return any(str(v).strip().lower() in idents for v in vals if v)


def _is_null_order_number_item(row: m.HomeNeedItem) -> bool:
    """True for ERP order rows with no order number (e.g. 'Order with no order number')
    which should never hijack top urgent Home positions."""
    title = str(row.title or "").strip()
    line = str(row.line or "").strip()
    if _NULL_ORDER_NUMBER_RE.search(title) or "order with no order number" in line.lower():
        return True
    return False


def _matters(backend: Any, reader: Any) -> tuple[list[m.HomeNeedItem], m.HomeNeedPart]:
    from . import open_work_tool
    got = open_work_tool.store(backend, reader)
    now = _et_now()[0]
    scopes = _reader_broadcast_scopes(backend, reader)
    raw = []
    for i in got.get("items") or ():
        if _mc_approval_matter(i) or _filtered_reply_matter(i, now=now):
            continue
        scope = _matter_broadcast_scope(i)
        if scope and scope not in scopes and not _explicitly_addressed_to_reader(i, reader):
            continue
        raw.append(i)
    qmap = _queue_items_for_matters(backend, raw)
    rows = [
        _matter_item(
            i,
            queue_item=qmap.get(str((i.get("sources_detail") or {}).get("queue_item") or "")),
            reader=reader,
        )
        for i in raw
    ]
    raw_status = str(got.get("status") or "failed")
    raw_note = str(got.get("reason") or "")
    if raw_status == "not_connected" or "plx." in raw_note.lower():
        raw_note = "Open work is temporarily unavailable; please try again shortly."
    horizon = None
    if rows:
        rows, unplaced, horizon = _place_matters(backend, raw, rows)
        if unplaced:
            raw_status = "partial" if raw_status == "ok" else raw_status
            raw_note = "; ".join(x for x in (raw_note, unplaced) if x)
    cards, cards_note = _queue_card_rows(backend, reader, raw)
    rows = rows + cards
    if cards_note:
        raw_status = "partial" if raw_status == "ok" else raw_status
        raw_note = "; ".join(x for x in (raw_note, cards_note) if x)
    part = _part(
        "work",
        raw_status,
        total=len(rows),
        note=raw_note,
        as_of=got.get("as_of"),
    )
    if horizon is not None:
        part = part.model_copy(update={"horizon_days": horizon[0], "horizon_basis": horizon[1]})
    return rows, part


def _queue_card_rows(backend: Any, reader: Any, raw: list[Mapping[str, Any]]
                     ) -> tuple[list[m.HomeNeedItem], str]:
    """The reader's prepared cards that no Assist matter stands behind (a reply or decision the
    queue prepared for them, e.g. a Teams message). Assist lists them under "Needs you"; Home
    read only matters, so a real ask (12-02: a decision from Ricardo, a Teams ask from Rishi)
    was on Assist and missing here. The same read Assist uses (``autopilot_prepared_list``:
    already the reader's own, answered ones left out), kept to the kinds Assist counts as the
    reader's move. A read that fails is said on the part, never an empty list."""
    from . import assist_routes as routes
    read = getattr(backend, "autopilot_prepared_list", None)
    if not callable(read):
        return [], ""
    try:
        got = read(reader)
    except Exception as exc:  # noqa: BLE001 - said on the part; the matters stand
        LOG.warning("home needs: prepared cards unread (%s)", type(exc).__name__, exc_info=True)
        return [], "your prepared replies could not be read now"
    claimed: set[str] = set()
    for i in raw:
        claimed.add(str(i.get("item_id") or ""))
        detail = i.get("sources_detail") if isinstance(i.get("sources_detail"), Mapping) else {}
        claimed.add(str(detail.get("queue_item") or ""))
    from operating.assist_plan_hygiene import is_low_signal_fyi_or_casual_ping
    out: list[m.HomeNeedItem] = []
    for card in got.items:
        if card.item_id in claimed or card.kind not in ("reply", "your_call", "todo", "job"):
            continue
        if routes._is_mc_approval_spam(card) or routes._is_automated_bot_or_noop_matter(card):
            continue
        if routes.is_automation_notice(card) or is_low_signal_fyi_or_casual_ping(card):
            continue     # an automation notice or passive FYI/casual ping is not a real ask
        message = (card.message or "").strip()
        first_line = message.splitlines()[0] if message else ""
        head = (card.subject or card.summary or first_line).strip()
        asked = {
            "item_id": card.item_id, "sender": card.sender, "channel": card.channel,
            "subject": head, "summary": card.summary, "note": card.note, "message": message,
            "ask": card.ask, "body": card.body, "to": list(card.to), "basis_at": card.created_at,
            "opened_at": card.created_at, "state": card.state or "open",
            "kind_of_matter": "conversation", "sources_detail": {}, "plan_status": card.plan_status,
        }
        row = _matter_item(asked, reader=reader)
        if card.kind == "your_call":
            row = row.model_copy(update={"kind": "question", "action": "answer", "action_label": "Decide"})
        out.append(row.model_copy(update={"href": f"/assist?item={quote(card.item_id)}"}))
    return out, ""


def _place_matters(backend: Any, raw: list[Mapping[str, Any]], rows: list[m.HomeNeedItem]
                   ) -> tuple[list[m.HomeNeedItem], str, Optional[tuple[Optional[float], str]]]:
    """Each matter row placed by what its owner actually does, as the matters cycle placed it
    (``operating.needs_rank.store`` into ``assist.matter_places``: the API's role may not read
    the readings, actions and matters placement reads, 12-02 live: InsufficientPrivilege, every
    row fell back to age). A matter newer than the last placement is "now", said in its reason.
    When the placements cannot be read the rows come back unplaced and that is said (the age
    fold then applies, as a fallback, ``split_older``). No pool: the store read the rows came
    from needs the same pool, so live this is unreachable with rows; logged."""
    from operating import needs_rank as nr
    from . import assist_routes as routes
    pool = routes._pool(backend)
    if pool is None:
        LOG.info("home needs: no Assist pool; %d matter rows ordered by age", len(rows))
        return rows, "", None
    owner_of = {str(i.get("item_id") or ""): str(i.get("owner") or "").strip().lower() for i in raw}
    next_act_of = {str(i.get("item_id") or ""): str(i.get("next_act") or "") for i in raw}
    promise = {str(i.get("item_id") or "") for i in raw if _is_commitment_matter(i)}
    try:
        with pool.connection() as pg:
            places, horizons = nr.read_places(pg, [r.matter_id for r in rows if r.matter_id],
                                              sorted({o for o in owner_of.values() if o}))
    except Exception as exc:  # noqa: BLE001 - said on the part; the rows stand, ordered by age
        LOG.warning("home needs: matter placement unread (%s)", type(exc).__name__, exc_info=True)
        return rows, "the ranking by your history could not be read now; listed by age instead", None
    last = max((p.placed_at for p in places.values() if p.placed_at is not None), default=None)
    out: list[m.HomeNeedItem] = []
    missing = 0
    for row in rows:
        p = places.get(row.matter_id or "")
        if p is None:
            basis = _moment(row.basis_at)
            if last is None or basis is None or basis <= last:
                missing += 1                  # not placed and not new: ordered by age, said below
                out.append(row)
                continue
            # made since the cycle last placed: new, so in front, and said
            p = nr.StoredPlace("now", 0.0, "", ["new since the list was last ranked"], "", None)
        upd: dict[str, Any] = {"group": p.group, "score": round(p.score, 6), "rank_reasons": p.reasons}
        if not row.person and p.asker_name and row.kind != "waiting":
            # who asked, from the asking message itself (its sender as staff or party, by name)
            upd["person"] = clean_person(p.asker_name) or None
        if p.step == "chase":
            upd["action"], upd["action_label"] = "check", f"Chase {row.person}" if row.person else "Chase thread"
        elif p.step in nr.STEP_WORDS and (row.matter_id or "") not in promise:
            # concrete verb+object step label (never generic "Do it"); a promise keeps "Commitment"
            upd["action_label"] = nr.concrete_step_label(
                p.step,
                next_act=next_act_of.get(row.matter_id or "", ""),
                kind=row.kind,
                person=str(upd.get("person") or row.person or ""),
                title=row.title,
                line=row.line,
                ask=row.ask or "",
                object_type=row.object_type or "",
            )
        out.append(row.model_copy(update=upd))
    counts: dict[str, int] = {}
    for o in owner_of.values():
        if o in horizons:
            counts[o] = counts.get(o, 0) + 1
    main_owner = max(counts, key=lambda o: counts[o]) if counts else ""   # the reader's own list
    note = (f"{missing} of your items are not ranked by your history yet; listed by age" if missing else "")
    return out, note, horizons.get(main_owner)


def _late_all(backend: Any, reader: Any, *, stale: bool = False) -> list[m.LatePo]:
    """Every late row of one certainty group. The first page carries the server's total;
    the rest is then asked for in one read sized by that total, with keyset paging still
    covering a list that moved while it was read (nothing is cut)."""
    first = backend.late_list(reader, offset=0, limit=PAGE, stale=stale)
    if getattr(first, "reading", False) and getattr(backend, "doors", None) is not None:
        # Never mistake a cold ``reading=True`` stub for "no late POs": read the fast SQL
        # door directly (~40-120ms) so Home Needs-you always reflects real late POs.
        from . import page_sql
        pos = page_sql.alert_late_pos if page_sql.alerts_on() else page_sql.late_pos
        try:
            total, items, _as_of = pos(backend, reader, offset=0, limit=PAGE, stale=stale)
            out: list[m.LatePo] = list(items)
            offset = len(items)
            while offset < total:
                _, more_items, _ = pos(backend, reader, offset=offset, limit=max(total - offset, PAGE), stale=stale)
                if not more_items:
                    break
                out.extend(more_items)
                offset += len(more_items)
            return out
        except Exception:  # noqa: BLE001 - fall back to whatever first returned
            pass
    out = list(first.items)
    offset = int(first.next_offset or len(first.items))
    total = int(first.total or 0)
    more = bool(first.more)
    while more:
        page = backend.late_list(reader, offset=offset, limit=max(total - offset, PAGE), stale=stale)
        out.extend(page.items)
        if not page.items:
            break
        more = bool(page.more)
        offset = int(page.next_offset or offset + len(page.items))
    return out


def _is_legacy_zombie_po(po: m.LatePo, *, now: Optional[datetime] = None) -> bool:
    """True for ancient multi-year unclosed legacy ERP purchase orders (>365 days past due),
    which stay searchable in Records/Ask and Late POs stale rather than cluttering Home."""
    days = po.days_late
    due = _moment(po.due_date)
    ref = now or _et_now()[0]
    cutoff = ref - timedelta(days=LEGACY_ZOMBIE_DAYS)
    if days is not None and days > LEGACY_ZOMBIE_DAYS and (due is None or due < cutoff):
        return True
    if due is not None and due < cutoff and (days is None or days > LEGACY_ZOMBIE_DAYS):
        return True
    return False


def _late(backend: Any, reader: Any) -> tuple[list[m.HomeNeedItem], m.HomeNeedPart]:
    scopes = _reader_broadcast_scopes(backend, reader)
    if "purchasing" not in scopes:
        return [], _part("pos", "ok", total=0)
    now = _et_now()[0]
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="home-needs-late") as pool:
        current = pool.submit(_late_all, backend, reader)
        stale = pool.submit(_late_all, backend, reader, stale=True)
        rows = [_late_item(po) for po in current.result() if not _is_legacy_zombie_po(po, now=now)]
        seen = {r.object_id for r in rows}
        uncertain = []
        for po in stale.result():
            if po.object_id not in seen and not _is_legacy_zombie_po(po, now=now):
                uncertain.append(_late_item(po, uncertain=True))
    rows += uncertain
    return rows, _part("pos", "ok", total=len(rows))


def _filtered_reply_alert_item(item: Any, *, now: Optional[datetime] = None) -> bool:
    from operating.assist_readings import is_automated_system_alert
    from operating.pg.alerts import (
        REPLY_ALERT_NAMES,
        is_filtered_reply_alert,
        is_legacy_stale_order_alert,
    )
    sender = str(getattr(item, "counterpart", "") or "").strip()
    subject = str(getattr(item, "subject_label", "") or "").strip()
    summary = str(getattr(item, "summary", "") or getattr(item, "line", "") or "").strip()
    if is_automated_system_alert(
        sender=sender,
        subject=subject,
        summary=summary,
    ):
        return True
    if sender.lower() == "cos@petrasoap.com" or "cos@petrasoap.com" in summary.lower():
        return True
    if (subject and _CALENDAR_AUTO_RESPONSE_RE.match(subject)) or (
        summary and _CALENDAR_AUTO_RESPONSE_RE.match(summary)
    ):
        return True
    ev = str(getattr(item, "event_type", "") or "").strip().lower()
    ak = str(getattr(item, "alert_kind", "") or "").strip().lower()
    if ev in REPLY_ALERT_NAMES or ak in REPLY_ALERT_NAMES:
        return True
    if is_legacy_stale_order_alert(
        rule=ev,
        kind=ak,
        since=getattr(item, "first_seen", None) or getattr(item, "since", None),
        days=getattr(item, "days", None),
        text=summary,
        now=now,
    ):
        return True
    return is_filtered_reply_alert(
        rule=ev,
        kind=ak,
        since=getattr(item, "first_seen", None),
        days=getattr(item, "days", None),
        text=summary,
        subject=subject,
        now=now,
    )


def _parse_demand_drop_metrics(summary: str) -> Optional[tuple[Decimal, Decimal, str]]:
    """Extract ``(shortfall_90d, annual_baseline, currency)`` from a ``customer_demand_drop``
    summary sentence (whose ``usual`` / ``run-rate`` figure is the 90-day run-rate)."""
    if not summary:
        return None
    m_rate = _DEMAND_RUN_RATE_RE.search(summary)
    if m_rate:
        try:
            rate = Decimal(m_rate.group(2).replace(",", ""))
        except (InvalidOperation, ValueError):
            rate = None
        if rate is not None:
            cur = (m_rate.group(1) or m_rate.group(3) or "CAD").upper()
            recent = Decimal(0)
            m_rec = _DEMAND_RECENT_RE.search(summary)
            if m_rec:
                try:
                    recent = Decimal(m_rec.group(2).replace(",", ""))
                except (InvalidOperation, ValueError):
                    recent = Decimal(0)
            annual_baseline = rate * Decimal("365") / Decimal("90")
            return max(Decimal(0), rate - recent), annual_baseline, cur
    return None


def _parse_demand_drop_shortfall(summary: str) -> Optional[tuple[Decimal, str]]:
    """Extract the 90-day dollar drop (run-rate minus recent spend) and currency from a
    ``customer_demand_drop`` summary sentence when ``item.amount`` is absent."""
    parsed = _parse_demand_drop_metrics(summary)
    return (parsed[0], parsed[2]) if parsed is not None else None


def _demand_drop_below_floor(item: Any) -> bool:
    """True when a ``customer_demand_drop`` broadcast alert falls below the materiality
    floor (annual baseline < $15,000 or 90-day shortfall < $2,500), so tiny accounts do
    not drown out material priorities."""
    ev = str(getattr(item, "event_type", "") or "").strip().lower()
    if ev != "customer_demand_drop":
        return False
    summary = str(getattr(item, "summary", "") or getattr(item, "line", "") or "")
    parsed = _parse_demand_drop_metrics(summary)
    if parsed is not None:
        shortfall, annual_baseline, _cur = parsed
        if annual_baseline < DEMAND_DROP_MIN_BASELINE or shortfall < DEMAND_DROP_MIN_AMOUNT:
            return True
    amt_obj = getattr(item, "amount", None)
    if amt_obj is not None and getattr(amt_obj, "amount", None) not in (None, ""):
        try:
            return abs(Decimal(str(amt_obj.amount))) < DEMAND_DROP_MIN_AMOUNT
        except (InvalidOperation, ValueError):
            pass
    if parsed is not None:
        return False
    if not summary:
        return False
    found: list[Decimal] = []
    for m_amt in _MONEY_MENTION_RE.finditer(summary):
        raw_num = (m_amt.group(1) or m_amt.group(3) or "").replace(",", "")
        if not raw_num:
            continue
        try:
            val = Decimal(raw_num)
        except (InvalidOperation, ValueError):
            continue
        suffix = (m_amt.group(2) or "").lower()
        if suffix == "k":
            val *= Decimal("1000")
        elif suffix == "m":
            val *= Decimal("1000000")
        found.append(abs(val))
    return bool(found) and max(found) < DEMAND_DROP_MIN_AMOUNT


def _alerts(backend: Any, reader: Any) -> tuple[list[m.HomeNeedItem], m.HomeNeedPart]:
    brief = backend.briefing(reader, since_visit=False)
    if getattr(brief, "reading", False) and getattr(backend, "doors", None) is not None:
        from . import page_sql as _page_sql
        if _page_sql.alerts_on():
            try:
                brief = _page_sql.alert_briefing(backend, reader, since_visit=False)
            except Exception:  # noqa: BLE001 - fall back to whatever backend.briefing returned
                pass
    if brief.status == "not_configured":
        return [], _part("alerts", "off", total=0, note=getattr(brief, "note", "") or "alerts are not configured", as_of=brief.as_of)
    if brief.status != "read":
        return [], _part("alerts", "failed", total=0, note=getattr(brief, "note", "") or "alerts could not be read right now", as_of=brief.as_of)
    found: dict[str, m.BriefingItem] = {}
    failures: list[str] = []
    now = _et_now()[0]
    scopes = _reader_broadcast_scopes(backend, reader)
    # pricing findings are Insights alerts, not asks (owner 12-02): never part of Needs you
    SKIP_ALERT_EVENTS = frozenset({LATE_PO_EVENT, MC_APPROVAL_EVENT, "needs_my_reply", "reply_owed"}) | PRICING_EVENTS

    def _allowed_alert(item: Any) -> bool:
        explicit = _explicitly_addressed_to_reader(item, reader)
        if not explicit and _demand_drop_below_floor(item):
            return False
        if _item_section_and_badge(event_type=str(item.event_type or "") or None,
                                   alert_kind=str(item.alert_kind or "") or None,
                                   explicit_section=str(item.section or "") or None)[0] == "pricing":
            return False   # a pricing finding is an Insights alert, not an ask (owner 12-02)
        scope = _alert_broadcast_scope(item)
        if not scope or scope in scopes:
            return True
        return explicit

    for item in brief.items or ():
        if (
            item.event_type not in SKIP_ALERT_EVENTS
            and not _mc_approval_alert(item)
            and not _filtered_reply_alert_item(item, now=now)
            and _allowed_alert(item)
        ):
            found[item.id] = item
    groups_to_fetch = []
    for group in brief.groups or ():
        if str(group.event_type) in SKIP_ALERT_EVENTS:
            continue
        group_scope = _broadcast_scope_of_event(str(group.event_type or ""))
        if group_scope and group_scope not in scopes:
            # Skip fetching company-wide broadcast groups outside this reader's role scope;
            # any item explicitly addressed to the reader's own mailbox was already included
            # in brief.items above.
            continue
        if getattr(group, "unavailable", False):
            failures.append(clean_alert_label(group.event_type, group.label))
            continue
        if not getattr(group, "count", 0):
            continue
        groups_to_fetch.append(group)

    def _fetch_group(group: Any) -> tuple[list[Any], Optional[str]]:
        collected: list[Any] = []
        offset = 0
        while True:
            try:
                page = backend.briefing_items(reader, group.event_type, offset=offset, limit=PAGE)
            except Exception as exc:  # noqa: BLE001 - this one type is partial, the rest stand
                LOG.warning(
                    "home needs: alert type %s unreadable: %s",
                    group.event_type,
                    type(exc).__name__,
                )
                return collected, clean_alert_label(group.event_type, group.label)
            for item in page.items:
                if not _filtered_reply_alert_item(item, now=now) and _allowed_alert(item):
                    collected.append(item)
            if not page.more or not page.items:
                break
            offset += len(page.items)
        return collected, None

    from . import page_sql as _page_sql
    batched_done = False
    if (
        len(groups_to_fetch) > 1
        and _page_sql.alerts_on()
        and getattr(backend, "pg_dsn", None)
        and callable(getattr(backend, "pg", None))
    ):
        try:
            g_by_type = {str(g.event_type): g for g in groups_to_fetch}
            all_items, stale_types = _page_sql.alert_briefing_groups_items(
                backend, reader, list(g_by_type.keys())
            )
            for st in stale_types:
                g = g_by_type.get(st)
                failures.append(clean_alert_label(st, g.label if g else st))
            for item in all_items:
                if not _filtered_reply_alert_item(item, now=now) and _allowed_alert(item):
                    found.setdefault(item.id, item)
            batched_done = True
        except Exception as exc:  # noqa: BLE001 - fall back to per-group reads
            LOG.warning("home needs: batched alert read fell back: %s", type(exc).__name__)

    if not batched_done:
        if len(groups_to_fetch) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(groups_to_fetch)),
                                    thread_name_prefix="home-needs-alerts") as pool:
                group_results = list(pool.map(_fetch_group, groups_to_fetch))
        else:
            group_results = [_fetch_group(g) for g in groups_to_fetch]
        for collected, failed_label in group_results:
            if failed_label is not None:
                failures.append(failed_label)
            for item in collected:
                found.setdefault(item.id, item)
    from operating.governed_truth import has_fact_source_and_next_step
    rows: list[m.HomeNeedItem] = []
    for raw_alert in found.values():
        if _mc_approval_alert(raw_alert):
            continue
        item_row = _alert_item(raw_alert)
        probe = {
            "summary": item_row.line or getattr(raw_alert, "summary", "") or getattr(raw_alert, "label", ""),
            "facts": item_row.facts,
            "object_id": item_row.object_id,
            "href": item_row.href,
            "links": item_row.links,
            "ask": item_row.ask,
            "action_label": item_row.action_label,
        }
        if has_fact_source_and_next_step(probe):
            rows.append(item_row)
    stale = bool(brief.refreshing or getattr(brief, "reading", False))
    status = "partial" if failures else ("stale" if stale else "ok")
    note = "; ".join(
        (["some alert types could not be read: " + ", ".join(failures)] if failures else [])
        + ([brief.checked_on] if stale and brief.checked_on else [])
    )
    return rows, _part("alerts", status, total=len(rows), note=note, as_of=brief.as_of)


def _feedback(backend: Any, reader: Any, store: Any) -> tuple[list[m.HomeNeedItem], m.HomeNeedPart]:
    from . import feedback as fb
    if store is None or getattr(reader.session, "view_as", False) or not fb.owner_open(reader.session):
        return [], _part("feedback", "off", total=0, note="feedback triage is for the owner")
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        page, _total, _counts = store.list(reader=None, status="new", limit=200, offset=offset)
        rows.extend(page)
        if len(page) < 200:
            break
        offset += len(page)
    viewer = fb.Viewer(backend, reader, rows)
    return (
        [_feedback_item(viewer.entry(r)) for r in rows],
        _part("feedback", "ok", total=len(rows)),
    )


def _projects(backend: Any, reader: Any) -> tuple[list[m.HomeNeedItem], m.HomeNeedPart]:
    """Projects someone passed to this reader that they have not taken up (``/projects``)."""
    store = getattr(backend, "projects_store", None)
    if store is None:
        return [], _part("projects", "off", total=0, note="projects are not served here")
    rows = []
    for p in store.passed_to(backend, reader):
        last = (p.get("handoff_log") or [{}])[-1]
        rows.append(m.HomeNeedItem(
            id=f"project:{p['id']}", kind="task", source="projects", source_label=SOURCE_WORDS["projects"],
            title=p["title"], line=last.get("note") or "Passed to you: take it up or pass it on.",
            person=clean_person(last.get("actor")), basis_at=_iso(last.get("at")), action="do",
            action_label="Open project", href=f"/ask?find={quote(p['title'], safe='')}", rank=1))
    return rows, _part("projects", "ok", total=len(rows))


def _gaps(reader: Any) -> tuple[list[m.HomeNeedItem], m.HomeNeedPart]:
    """Unresolved Ask/Genie gap alerts ("Asked N times, no definition.") surfaced on the owner's
    Needs-you list; hidden from non-owners and view-as sessions."""
    from operating import gap_list
    from . import feedback as fb
    if getattr(reader.session, "view_as", False) or not fb.owner_open(reader.session):
        return [], _part("gaps", "off", total=0, note="gap alerts are for the owner")
    if gap_list.path() is None:
        return [], _part("gaps", "off", total=0, note="the gap list is not switched on")
    rows = [_gap_item(g) for g in gap_list.counts() if not gap_list.defined(g["kind"], g["name"])]
    return rows, _part("gaps", "ok", total=len(rows))


def _item_specific_href(row: m.HomeNeedItem) -> Optional[str]:
    href = (row.href or "").strip()
    if href.startswith(("/assist?item=", "/feedback#", "/source?")):
        return href
    return None


def _core_topic(row: m.HomeNeedItem) -> str:
    text = (row.title or "").strip()
    while True:
        stripped = _TITLE_LEAD_STRIP_RE.sub("", text).strip()
        if stripped == text:
            break
        text = stripped
    return _norm_words(text)


def _topic_tokens(core: str) -> frozenset[str]:
    return frozenset(w for w in core.split() if len(w) >= 2 and w not in _DEDUPE_STOPWORDS)


def _code_tokens(core: str) -> frozenset[str]:
    return frozenset(_CODE_TOKEN_RE.findall(core))


def _stem_token(word: str) -> str:
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _event_tokens(text: str) -> frozenset[str]:
    """Content tokens for same-event cross-kind deduplication after stripping lead-ins like
    'You said:', '<Name> says he is trying to', '<Name> has', and light plural normalization."""
    s = (text or "").strip()
    while True:
        stripped = _TITLE_LEAD_STRIP_RE.sub("", s).strip()
        stripped = _SPEAKER_LEAD_RE.sub("", stripped).strip()
        if stripped == s:
            break
        s = stripped
    words = _norm_words(s).split()
    return frozenset(
        _stem_token(w)
        for w in words
        if len(w) >= 2 and w not in _EVENT_DEDUPE_STOPWORDS
    )


def _same_event_overlap(text_a: str, text_b: str) -> bool:
    """True when two same-timestamp items describe the same underlying event (>= 0.35 Jaccard
    or >= 0.70 containment across >= 2 shared content tokens, with no conflicting numeric codes)."""
    norm_a = _norm_words(text_a)
    norm_b = _norm_words(text_b)
    if not norm_a or not norm_b:
        return False
    codes_a = _code_tokens(norm_a)
    codes_b = _code_tokens(norm_b)
    if codes_a and codes_b and codes_a.isdisjoint(codes_b):
        return False
    tok_a = _event_tokens(text_a)
    tok_b = _event_tokens(text_b)
    if len(tok_a) < 2 or len(tok_b) < 2:
        return False
    inter = tok_a & tok_b
    if len(inter) < 2:
        return False
    union = tok_a | tok_b
    jaccard = len(inter) / len(union) if union else 0.0
    containment = len(inter) / min(len(tok_a), len(tok_b))
    return jaccard >= 0.35 or containment >= 0.70


_WAIT_CONV_WINDOW_SECONDS = 7 * 86400.0


def are_same_event_raw_matters(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """True when two raw Assist matters (e.g. a 'promise'/'wait' and a 'conversation' created
    from the same message or thread) describe the same event."""
    owner_a = str(a.get("owner") or "").strip().lower()
    owner_b = str(b.get("owner") or "").strip().lower()
    if owner_a and owner_b and owner_a != owner_b:
        return False
    kind_a = str(a.get("kind_of_matter") or "").strip().lower()
    kind_b = str(b.get("kind_of_matter") or "").strip().lower()
    pair = {kind_a, kind_b}
    if pair not in ({"promise", "conversation"}, {"wait", "conversation"}, {"promise", "wait"}):
        return False
    # Exact thread/subject_key match collapses conversation + wait immediately
    skey_a = str(a.get("subject_key") or "").strip().lower()
    skey_b = str(b.get("subject_key") or "").strip().lower()
    if skey_a and skey_b and skey_a == skey_b:
        return True
    ts_a = _moment(a.get("basis_at"))
    ts_b = _moment(b.get("basis_at"))
    if ts_a is None or ts_b is None:
        return False
    max_window = _WAIT_CONV_WINDOW_SECONDS if "wait" in pair else _SAME_EVENT_WINDOW_SECONDS
    if abs((ts_a - ts_b).total_seconds()) > max_window:
        return False
    if "wait" in pair:
        sa = str(a.get("sender") or "").strip().lower()
        sb = str(b.get("sender") or "").strip().lower()
        if sa and sb and sa != sb and sa.split("@")[0] != sb.split("@")[0] and sa.split()[0] != sb.split()[0]:
            return False
    text_a = " ".join(str(x) for x in (a.get("subject"), a.get("summary"), a.get("note") if kind_a == "wait" else "") if x)
    text_b = " ".join(str(x) for x in (b.get("subject"), b.get("summary"), b.get("note") if kind_b == "wait" else "") if x)
    return _same_event_overlap(text_a, text_b)


def raw_matter_richness(item: Mapping[str, Any]) -> tuple[int, int, int, int, int, int]:
    """Preference score when collapsing duplicate raw matters: prefer draft_ready / planned
    conversation items over bare promise or wait items."""
    plan_status = str(item.get("plan_status") or "").strip().lower()
    kind = str(item.get("kind_of_matter") or "").strip().lower()
    return (
        1 if str(item.get("body") or "").strip() else 0,
        1 if plan_status in ("drafted", "planned") else 0,
        1 if kind not in ("promise", "wait") else 0,
        1 if item.get("facts") else 0,
        1 if str(item.get("ask") or "").strip() else 0,
        len(str(item.get("summary") or "")) + len(str(item.get("note") or "")),
    )


def _row_actionability_score(row: m.HomeNeedItem) -> tuple[int, int, int, int, int, int, float, int]:
    basis = _moment(row.basis_at) or datetime.min.replace(tzinfo=timezone.utc)
    plan_status = str(row.plan_status or "").strip().lower()
    return (
        1 if row.draft_ready else 0,
        1 if plan_status in ("drafted", "planned") else 0,
        1 if row.facts else 0,
        1 if row.ask else 0,
        1 if row.object_id else 0,
        1 if (row.action_label or "").lower() != "commitment" else 0,
        basis.timestamp(),
        len(row.line or "") + len(row.title or ""),
    )


def _is_cross_kind_same_event(a: m.HomeNeedItem, b: m.HomeNeedItem) -> bool:
    """True when a task/promise item and a reply/conversation item (or a commitment + sibling
    task) were created from the same event within 120 seconds with overlapping topic tokens."""
    if a.object_id and b.object_id and a.object_id != b.object_id:
        return False
    is_promise_conv_pair = {a.kind, b.kind} == {"task", "reply"} or (
        a.kind == "task"
        and b.kind == "task"
        and (
            (a.action_label or "").lower() == "commitment"
            or (b.action_label or "").lower() == "commitment"
        )
    )
    if not is_promise_conv_pair:
        return False
    ts_a = _moment(a.basis_at)
    ts_b = _moment(b.basis_at)
    if ts_a is None or ts_b is None:
        return False
    if abs((ts_a - ts_b).total_seconds()) > _SAME_EVENT_WINDOW_SECONDS:
        return False
    if _same_event_overlap(a.title or "", b.title or ""):
        return True
    text_a = f"{a.title or ''} {a.line or ''}".strip()
    text_b = f"{b.title or ''} {b.line or ''}".strip()
    return _same_event_overlap(text_a, text_b)


def _are_duplicate_needs(a: m.HomeNeedItem, b: m.HomeNeedItem) -> bool:
    """True when two Home items represent the same notification or overlapping duplicate."""
    if a.id == b.id:
        return True
    if a.matter_id and b.matter_id and a.matter_id == b.matter_id:
        return True
    href_a, href_b = _item_specific_href(a), _item_specific_href(b)
    if href_a and href_b and href_a == href_b:
        return True

    both_holds = a.section == "holds" and b.section == "holds"
    if a.kind == b.kind == "alert" and a.event_type and b.event_type and a.event_type != b.event_type:
        return False
    if a.object_id and b.object_id and a.object_id == b.object_id:
        if both_holds:
            return True
        if a.kind == b.kind and a.kind == "late_po":
            return True
        if a.kind == b.kind and a.kind == "alert" and (a.event_type or "") == (b.event_type or ""):
            return True

    # Never collapse two items that explicitly reference different typed records (e.g. BC vs Portal PO).
    if a.object_id and b.object_id and a.object_id != b.object_id:
        return False

    if _is_cross_kind_same_event(a, b):
        return True

    if a.kind != b.kind and not both_holds:
        return False

    cp_a = _norm_words(a.person or "")
    cp_b = _norm_words(b.person or "")
    if cp_a or cp_b:
        if cp_a != cp_b:
            return False
    elif a.source != b.source:
        return False

    core_a = _core_topic(a)
    core_b = _core_topic(b)
    if not core_a or not core_b:
        return False
    if core_a == core_b:
        return True

    codes_a = _code_tokens(core_a)
    codes_b = _code_tokens(core_b)
    if (codes_a or codes_b) and codes_a != codes_b:
        return False

    if len(core_a) >= 12 and len(core_b) >= 12 and core_a[:48] == core_b[:48]:  # guard-ok: 48-char fingerprint prefix for deduplication only
        return True

    tok_a = _topic_tokens(core_a)
    tok_b = _topic_tokens(core_b)
    if len(tok_a) >= 2 and len(tok_b) >= 2:
        union = tok_a | tok_b
        if union and (len(tok_a & tok_b) / len(union)) >= 0.65:
            return True
    return False


def _merge_duplicate_pair(existing: m.HomeNeedItem, incoming: m.HomeNeedItem) -> m.HomeNeedItem:
    winner, loser = (
        (incoming, existing)
        if _row_actionability_score(incoming) > _row_actionability_score(existing)
        else (existing, incoming)
    )
    updates: dict[str, Any] = {}
    if not winner.person and loser.person:
        updates["person"] = loser.person
    if not winner.due_at and loser.due_at:
        updates["due_at"] = loser.due_at
    if not winner.object_id and loser.object_id:
        updates["object_id"] = loser.object_id
        updates["object_type"] = winner.object_type or loser.object_type
    if loser.facts:
        seen_f = {f.lower() for f in (winner.facts or ())}
        extra = [f for f in loser.facts if f.lower() not in seen_f]
        if extra:
            updates["facts"] = [*(winner.facts or ()), *extra]
    return winner.model_copy(update=updates) if updates else winner


def _dedupe(rows: Iterable[m.HomeNeedItem]) -> list[m.HomeNeedItem]:
    """Keep every distinct matter and alert while collapsing duplicate notifications (exact id,
    matter_id, item href, duplicate hold/alert on same record, or overlapping same-counterparty
    topic fingerprint with Jaccard >= 0.65). Distinct replies on the same PO stay separate."""
    rows = list(rows)
    late = {
        row.object_id: row
        for row in rows
        if row.id.startswith("late:") and row.kind == "late_po" and row.object_id
    }
    late_matters = {
        row.object_id
        for row in rows
        if row.id.startswith("matter:") and row.kind == "late_po" and row.object_id in late
    }
    merged: list[m.HomeNeedItem] = []
    for row in rows:
        if row.id.startswith("late:") and row.object_id in late_matters:
            continue
        if row.id.startswith("matter:") and row.kind == "late_po" and row.object_id in late:
            po = late[row.object_id]
            row = row.model_copy(update={
                "person": po.person or row.person,
                "due_at": po.due_at or row.due_at,
                "amount": po.amount or row.amount,
                "days_late": po.days_late,
                "object_id": row.object_id or po.object_id,
                "object_type": row.object_type or po.object_type,
            })
        merged.append(row)

    clusters: list[list[Any]] = []
    for row in merged:
        matched_idx: Optional[int] = None
        for idx, cluster in enumerate(clusters):
            if _are_duplicate_needs(cluster[0], row):
                matched_idx = idx
                break
        if matched_idx is None:
            clusters.append([row, 0])
        else:
            clusters[matched_idx][0] = _merge_duplicate_pair(clusters[matched_idx][0], row)
            clusters[matched_idx][1] += 1

    out: list[m.HomeNeedItem] = []
    for winner, dup_count in clusters:
        if dup_count > 0:
            label = f"+{dup_count} {'update' if dup_count == 1 else 'updates'} collapsed"
            facts = [*(winner.facts or ())]
            if label not in facts:
                facts.append(label)
            winner = winner.model_copy(update={"facts": facts})
        out.append(winner)
    return out


def _impact(row: m.HomeNeedItem) -> Decimal:
    if row.amount is None:
        return Decimal(0)
    try:
        return abs(Decimal(str(row.amount.amount)))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def rank(rows: list[m.HomeNeedItem], *, now: Optional[datetime] = None) -> list[m.HomeNeedItem]:
    """Deterministic ordering by typed urgency: recent actionable overdue items (1-30 days,
    most recent first), then due today, then waiting/gone quiet, then newest current work,
    then stale overdue (>30 days), then demoted incomplete rows (such as orders with no
    order number); impact breaks ties within the same currency."""
    now = _et_now()[0] if now is None else now
    today = business_today(now)
    by_currency: dict[str, list[Decimal]] = {}
    for row in rows:
        if row.amount is not None:
            by_currency.setdefault(row.amount.currency, []).append(_impact(row))
    tops = {cur: max(values) for cur, values in by_currency.items() if values}

    def impact(row: m.HomeNeedItem) -> Decimal:
        if row.amount is None or not tops.get(row.amount.currency):
            return Decimal(0)
        return _impact(row) / tops[row.amount.currency]

    def key(row: m.HomeNeedItem) -> tuple:
        due = _moment(row.due_at)
        basis = _moment(row.basis_at) or datetime.min.replace(tzinfo=timezone.utc)
        if row.group in ("now", "waiting") and row.score is not None:
            # an Assist matter: by the learned weight of what its owner acts on (needs_rank.place)
            return (2, -row.score, 0.0, -basis.timestamp(), row.title.lower(), row.id)
        if _is_null_order_number_item(row):
            return (5, -basis.timestamp(), -float(impact(row)), -basis.timestamp(), row.title.lower(), row.id)
        due_day = business_day(row.due_at)
        overdue = due_day is not None and due_day < today
        overdue_days = (today - due_day).days if overdue and due_day is not None else 0
        recent_overdue = overdue and overdue_days <= RECENT_OVERDUE_DAYS
        stale_overdue = overdue and overdue_days > RECENT_OVERDUE_DAYS
        due_today = due_day == today
        quiet = bool(row.still_open or row.kind == "waiting") and not overdue and not due_today
        if recent_overdue:
            bucket, first = 0, -(due.timestamp() if due else 0.0)
        elif due_today:
            bucket, first = 1, due.timestamp() if due else 0.0
        elif quiet:
            bucket, first = 2, basis.timestamp()
        elif stale_overdue:
            bucket, first = 4, -(due.timestamp() if due else 0.0)
        elif row.event_type == "customer_demand_drop" or (
            row.section == "financials" and row.object_type == "Customer"
        ):
            # Customer demand/price alerts rank by largest dollar impact first, not detection time
            bucket, first = 3, -float(_impact(row))
        else:
            bucket, first = 3, -basis.timestamp()
        return (bucket, first, -float(impact(row)), -basis.timestamp(), row.title.lower(), row.id)

    def reasons(row: m.HomeNeedItem) -> list[str]:
        out: list[str] = []
        due_day = business_day(row.due_at)
        if due_day and due_day < today:
            days = (today - due_day).days
            out.append(f"overdue by {days} {'day' if days == 1 else 'days'}" if days > 0 else "overdue")
        elif due_day == today:
            out.append("due today")
        elif row.still_open or row.kind == "waiting":
            out.append("waiting on a follow-up")
        elif row.days_late and row.days_late > 0:
            out.append(f"{row.days_late} {'day' if row.days_late == 1 else 'days'} late")
        if row.amount is not None and impact(row):
            try:
                amt_fmt = f"{Decimal(str(row.amount.amount)):,.2f}"
            except (InvalidOperation, ValueError):
                amt_fmt = str(row.amount.amount)
            out.append(f"{amt_fmt} {row.amount.currency} involved")
        return out

    rows = sorted(rows, key=key)
    return [
        row.model_copy(update={"rank": n, "rank_reasons": row.rank_reasons if row.group else reasons(row)})
        for n, row in enumerate(rows, 1)
    ]


def _age_moment(row: m.HomeNeedItem) -> Optional[datetime]:
    """The timestamp an item is aged by: its due date when present, otherwise last activity."""
    return _moment(row.due_at) or _moment(row.basis_at)


def _is_active_qc_hold(row: m.HomeNeedItem) -> bool:
    """True for active QC/batch/lot hold items that must remain visible in active Needs-you
    regardless of how many days the hold has been open (never folded into ``older_items``)."""
    ev = str(row.event_type or "").strip().lower()
    ak = str(row.alert_kind or "").strip().lower()
    return (
        row.section == "holds"
        or ev in QC_HOLD_EVENTS
        or ak in QC_HOLD_EVENTS
        or ak == "quality_hold"
    )


def split_older(
    rows: list[m.HomeNeedItem],
    *,
    now: Optional[datetime] = None,
) -> tuple[list[m.HomeNeedItem], list[m.HomeNeedItem]]:
    """Split into ``(current, older)``: active QC/lot holds and open late POs always stay in
    ``current`` (a late PO the data cannot confirm open is ``older``); other items strictly older than ``OLDER_NEEDS_AFTER_DAYS``, plus stale non-hold
    alerts/replies/waits older than ``STALE_ALERT_DAYS`` and stale MC tasks older than
    ``STALE_MC_TASK_DAYS`` without fresh human activity, move to ``older``."""
    now = now or _et_now()[0]
    cutoff = now - timedelta(days=OLDER_NEEDS_AFTER_DAYS)
    alert_cutoff = now - timedelta(days=STALE_ALERT_DAYS)
    mc_cutoff = now - timedelta(days=STALE_MC_TASK_DAYS)
    fresh_cutoff = now - timedelta(days=FRESH_ACTIVITY_DAYS)
    current: list[m.HomeNeedItem] = []
    older: list[m.HomeNeedItem] = []
    for row in rows:
        if _is_active_qc_hold(row):
            current.append(row)
            continue
        if row.kind == "late_po":
            # a late order's state is its own data: open stays current however old
            (older if row.state == "uncertain" else current).append(row)
            continue
        at = _age_moment(row)
        basis = _moment(row.basis_at)
        due = _moment(row.due_at)
        is_old = (
            (at is not None and at < cutoff)
            or (at is None and row.days_late is not None and row.days_late > OLDER_NEEDS_AFTER_DAYS)
        )
        if not is_old and _is_null_order_number_item(row):
            is_old = True
        if not is_old and (row.kind == "alert" or row.source == "alerts"):
            is_old = (
                (row.days_late is not None and row.days_late > STALE_ALERT_DAYS)
                or (
                    row.kind == "alert"
                    and basis is not None
                    and basis < alert_cutoff
                    and (due is None or due < alert_cutoff)
                )
            )
        elif not is_old and row.kind == "task" and row.source == "mc":
            is_old = due is not None and due < mc_cutoff and (basis is None or basis < fresh_cutoff)
        elif not is_old and row.kind in ("reply", "waiting"):
            is_old = basis is not None and basis < alert_cutoff and (due is None or due < alert_cutoff)
        (older if is_old else current).append(row)
    return current, older


class HomeItemStateStore:
    """Persistent per-reader close/dismiss/snooze state for every Home Needs-you item."""

    def __init__(self, path: Optional[Path]) -> None:
        self.path = path
        self._lock = threading.RLock()
        if path is None:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        else:
            from operating.file_modes import keep_private
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            keep_private(path.parent, 0o700)
            self._conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False, isolation_level=None)
            self._conn.execute("PRAGMA journal_mode = WAL")
            keep_private(path, 0o600)
            for side in ("-wal", "-shm"):
                extra = path.with_name(path.name + side)
                if extra.exists():
                    keep_private(extra, 0o600)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS home_item_actions ("
            "reader_key TEXT NOT NULL, item_id TEXT NOT NULL, state TEXT NOT NULL, "
            "until TEXT, at TEXT NOT NULL, reason TEXT, PRIMARY KEY (reader_key, item_id))"
        )

    def set_state(
        self,
        reader_key: str,
        item_id: str,
        state: str,
        *,
        until: Optional[str] = None,
        reason: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        at_iso = ts.isoformat(timespec="seconds").replace("+00:00", "Z")
        until_iso: Optional[str] = None
        if state == "snoozed":
            parsed = _moment(until) if until else ts + timedelta(hours=24)
            if parsed is None or parsed <= ts or parsed > ts + timedelta(days=90):
                from .errors import UserFacing
                raise UserFacing("bad_request", "Snooze needs a time in the next 90 days.", 422)
            until_iso = parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self._lock:
            if state == "open":
                self._conn.execute(
                    "DELETE FROM home_item_actions WHERE reader_key = ? AND item_id = ?",
                    (reader_key, item_id),
                )
            else:
                self._conn.execute(
                    "INSERT INTO home_item_actions (reader_key, item_id, state, until, at, reason) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(reader_key, item_id) DO UPDATE SET "
                    "state = excluded.state, until = excluded.until, at = excluded.at, reason = excluded.reason",
                    (reader_key, item_id, state, until_iso, at_iso, (reason or "").strip() or None),
                )
        return {"item_id": item_id, "state": state, "until": until_iso, "at": at_iso}

    def hidden_ids(self, reader_key: str, *, now: Optional[datetime] = None) -> set[str]:
        ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            rows = self._conn.execute(
                "SELECT item_id, state, until FROM home_item_actions WHERE reader_key = ?",
                (reader_key,),
            ).fetchall()
        out: set[str] = set()
        for item_id, state, until in rows:
            if state == "closed":
                out.add(str(item_id))
            elif state == "snoozed":
                due = _moment(until)
                if due is None or due > ts:
                    out.add(str(item_id))
        return out


_STORE_LOCK = threading.Lock()


def item_state_store(backend: Any) -> HomeItemStateStore:
    with _STORE_LOCK:
        got = getattr(backend, "_home_item_actions_store", None)
        if got is not None:
            return got
        base = getattr(backend, "state_dir", None) or getattr(backend, "data_dir", None)
        path = Path(base) / "home-item-actions.sqlite" if base else None
        store = HomeItemStateStore(path)
        setattr(backend, "_home_item_actions_store", store)
        return store


def _propagate_item_state(
    backend: Any,
    reader: Any,
    req: m.HomeItemStateRequest,
    until: Optional[str],
    *,
    item_id: Optional[str] = None,
) -> bool:
    """Best-effort propagation to Assist/Autopilot/Watcher when the Home item backs one."""
    if req.state not in ("closed", "snoozed", "open"):
        return False
    clean_id = (item_id if item_id is not None else req.item_id).strip()
    matter_id = (req.matter_id or "").strip() or (clean_id[len("matter:"):] if clean_id.startswith("matter:") else "")
    if matter_id:
        if req.state == "open":
            if _HEX24_RE.fullmatch(matter_id):
                try:
                    from . import assist_routes
                    return bool(assist_routes.reopen_matter(backend, reader, matter_id, reason=req.reason))
                except Exception:  # guard-ok: universal home restore remains authoritative if matter store unavailable
                    return False
            reopen = getattr(backend, "autopilot_reopen", None)
            if callable(reopen):
                try:
                    return bool(reopen(reader, matter_id, reason=req.reason))
                except Exception:  # guard-ok: universal home restore remains authoritative if queue store unavailable
                    return False
            return False
        prop_until = until
        if req.state == "snoozed" and until:
            from .autopilot_area import SNOOZE_DAYS, _iso as _apa_iso
            parsed_until = _moment(until)
            max_until = datetime.now(timezone.utc) + timedelta(days=SNOOZE_DAYS) - timedelta(seconds=60)
            if parsed_until is not None and parsed_until > max_until:
                prop_until = _apa_iso(max_until)
        decision = "reject" if req.state == "closed" else "snooze"
        body = m.AutopilotDecisionRequest(decision=decision, until=prop_until, note=req.reason)
        if _HEX24_RE.fullmatch(matter_id):
            try:
                from . import assist_routes
                assist_routes.decide_matter(backend, reader, matter_id, body)
                return True
            except Exception:  # guard-ok: universal home close remains authoritative if matter store unavailable
                return False
        decide = getattr(backend, "autopilot_decide", None)
        if callable(decide):
            try:
                decide(reader, matter_id, body)
                return True
            except Exception:  # guard-ok: universal home close remains authoritative if queue item missing
                return False
    watcher_id = (
        clean_id[len("alert:"):]
        if clean_id.startswith("alert:watcher:")
        else (clean_id if clean_id.startswith("watcher:") else "")
    )
    if watcher_id:
        watcher_fn = getattr(backend, "watcher_item_state", None)
        if callable(watcher_fn):
            try:
                wstate = "dismissed" if req.state == "closed" else ("snoozed" if req.state == "snoozed" else "open")
                wuntil: Optional[str] = None
                if wstate == "snoozed" and until:
                    today_utc = datetime.now(timezone.utc).date()
                    cand = until[:10]
                    try:
                        cand_day = date.fromisoformat(cand)
                        if cand_day <= today_utc:
                            cand_day = today_utc + timedelta(days=1)
                        wuntil = cand_day.isoformat()
                    except ValueError:
                        wuntil = (today_utc + timedelta(days=1)).isoformat()
                watcher_fn(reader, watcher_id, m.WatcherItemStateRequest(state=wstate, until=wuntil, reason=req.reason))
                return True
            except Exception:  # guard-ok: universal home close remains authoritative if watcher unavailable
                return False
    return False


def set_home_item_state(backend: Any, reader: Any, req: m.HomeItemStateRequest) -> m.HomeItemStateResponse:
    """Persist a reader's close/snooze/restore action on any Home item and invalidate their
    cached ``home_needs`` screen immediately."""
    item_id = req.item_id.strip()
    store = item_state_store(backend)
    saved = store.set_state(reader.key, item_id, req.state, until=req.until, reason=req.reason)
    propagated = _propagate_item_state(backend, reader, req, saved["until"], item_id=item_id)
    drop = getattr(backend, "_drop_good", None)
    if callable(drop):
        mode = getattr(reader, "mode", None)
        drop((reader.key, mode, ("home_needs",)))
        drop((reader.key, mode, ("home",)))
        drop((reader.key, mode, ("home", "alerts")))
    wrote = getattr(backend, "reader_wrote", None)
    if callable(wrote):
        wrote(reader, ("home_needs", "home", "briefing", "briefing_items"))
    return m.HomeItemStateResponse(
        item_id=saved["item_id"],
        state=saved["state"],
        until=saved["until"],
        at=saved["at"],
        propagated=propagated,
    )


_PART_PREFIX = {
    "work": "matter:",
    "pos": "late:",
    "alerts": "alert:",
    "feedback": "feedback:",
    "gaps": "gap:",
    "projects": "project:",
}


def build(backend: Any, reader: Any, feedback_store: Any = None) -> m.HomeNeeds:
    """Read every source and merge into one payload. The stores are independent and the
    backend already serves concurrent requests, so they are read side by side; each
    source's failure is partial, the others stand, and the merged order stays the one below."""
    rows: list[m.HomeNeedItem] = []
    parts: list[m.HomeNeedPart] = []
    reads = (
        ("work", lambda: _matters(backend, reader)),
        ("pos", lambda: _late(backend, reader)),
        ("alerts", lambda: _alerts(backend, reader)),
        ("feedback", lambda: _feedback(backend, reader, feedback_store)),
        ("gaps", lambda: _gaps(reader)),
        ("projects", lambda: _projects(backend, reader)),
    )
    with ThreadPoolExecutor(max_workers=len(reads), thread_name_prefix="home-needs") as pool:
        running = {name: pool.submit(read) for name, read in reads}
        for name, _read in reads:
            try:
                got, part = running[name].result()
            except Exception as exc:  # noqa: BLE001 - one source failed; the rest stand
                if getattr(exc, "code", None) == "alerts_stale":
                    LOG.warning("home needs: %s unreadable: alerts_stale", name)
                else:
                    LOG.warning("home needs: %s unreadable: %s", name, type(exc).__name__, exc_info=True)
                got, part = [], _part(
                    name,
                    "failed",
                    note=f"{SOURCE_WORDS.get(name, name)} could not be read now",
                )
            rows.extend(got)
            parts.append(part)
    now = _et_now()[0]
    hidden = item_state_store(backend).hidden_ids(reader.key, now=now) if backend is not None else set()
    all_deduped = _dedupe(rows)
    if hidden:
        deduped: list[m.HomeNeedItem] = []
        hidden_by_part: dict[str, int] = {}
        for r in all_deduped:
            if r.id in hidden:
                for src, pref in _PART_PREFIX.items():
                    if r.id.startswith(pref):
                        hidden_by_part[src] = hidden_by_part.get(src, 0) + 1
                        break
            else:
                deduped.append(r)
        parts = [
            p.model_copy(update={"total": max(0, p.total - hidden_by_part.get(p.source, 0))})
            if p.total is not None and hidden_by_part.get(p.source, 0)
            else p
            for p in parts
        ]
    else:
        deduped = all_deduped
    # Assist matters are placed by what the person does (``_place_matters``); the rest (alerts,
    # late orders, pricing, and any matter that could not be placed, said on its part) by age
    placed = [r for r in deduped if r.group]
    current, older = split_older([r for r in deduped if not r.group], now=now)
    current += [r for r in placed if r.group in ("now", "waiting")]
    older += [r for r in placed if r.group == "older"]
    recurring = sorted((r for r in placed if r.group == "recurring"),
                       key=lambda r: (r.title.lower(), r.due_at or r.basis_at or ""))
    later = sorted((r for r in placed if r.group == "later"), key=lambda r: (r.due_at or "", r.id))
    rows, older_rows = rank(current, now=now), rank(older, now=now)
    work = next((p for p in parts if p.source == "work"), None)

    def facets(field: str, words: Mapping[str, str]) -> list[m.HomeNeedFacet]:
        counts: dict[str, int] = {}
        for row in rows:
            value = str(getattr(row, field) or "")
            counts[value] = counts.get(value, 0) + 1
        return [
            m.HomeNeedFacet(value=v, label=words.get(v, v), count=counts[v])
            for v in sorted(counts, key=lambda x: (-counts[x], words.get(x, x)))
        ]

    people_counts: dict[str, int] = {}
    for row in rows:
        if row.person:
            people_counts[row.person] = people_counts.get(row.person, 0) + 1
    people = [
        m.HomeNeedFacet(value=p, label=p, count=n)
        for p, n in sorted(people_counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    ]

    bad = [
        p
        for p in parts
        if p.status not in ("ok", "off") or (p.status == "off" and p.source == "work")
    ]
    if not rows and parts and all(p.status == "failed" for p in parts):
        status, why = "failed", "None of the needs-you sources could be read now."
    elif bad:
        status = "partial"
        why = "; ".join(
            f"{p.label}: {p.note or p.status}" for p in bad if p.note or p.status != "ok"
        )
    else:
        status, why = "ok", None
    as_of = sorted((p.as_of for p in parts if p.as_of)) or None
    return m.HomeNeeds(
        status=status,
        why=why or None,
        total=len(rows),
        items=rows,
        older_total=len(older_rows),
        older_items=older_rows,
        older_after_days=STALE_ALERT_DAYS,
        horizon_days=round(work.horizon_days, 2) if work and work.horizon_days is not None else None,
        horizon_basis=work.horizon_basis if work else None,
        recurring_total=len(recurring),
        recurring_items=recurring,
        later_total=len(later),
        later_items=later,
        sources=facets("source", SOURCE_WORDS),
        kinds=facets("kind", KIND_WORDS),
        people=people,
        parts=parts,
        as_of=as_of[0] if as_of else None,
    )


def reading() -> m.HomeNeeds:
    return m.HomeNeeds(
        status="unknown",
        why="Reading your needs-you list.",
        total=0,
        older_total=0,
        older_after_days=STALE_ALERT_DAYS,
        reading=True,
    )
