"""End-to-end purchasing lifecycle tracker: PO -> Sent -> ETA -> Shipped/BOL -> POD -> ERP Receipt.

Computes each open purchase order's exact 6-stage lifecycle position from reader-scoped
ERP records (purchase orders, receipts, supplier invoices) and linked communication
metadata (emails and attachments), extracts logistics signals (ETA dates, carrier,
tracking/BOL numbers, POD evidence, and receiving gaps), and emits actionable
exception items with Chain-of-Custody citations and malleable drafts ready for
operator review and two-step confirmation.

Security & access invariants:
* All Postgres reads go exclusively through the caller's reader-scoped guarded schema
  (``*_sql``, ``*_page``, or ``*_person`` from ``operating.pg.sql_views``). Unguarded
  schemas (``biz``, ``ontology``, ``public``, etc.) are rejected fail-closed.
* Never bypasses ACLs, doors, or people exclusion.

Evidence label: ``isolated-fixture`` (``operating/tests/test_purchasing_loop_and_currency.py``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
import re

LOG = logging.getLogger(__name__)
from typing import Any, Callable, Mapping, Optional, Sequence

from operating.measures import bc_pilot_sql, pilot_or_test_sql
from operating.pg import row_reads
from operating.po_status import business_today


def _email_domain(address: str) -> str:
    raw = str(address or "").strip().lower()
    return raw.rsplit("@", 1)[1] if "@" in raw else ""


def _env_internal_domains() -> frozenset[str]:
    """Internal company email domains configured in the environment (never hardcoded)."""
    out: set[str] = set()
    for key in ("PLX_ACTIONS_INTERNAL_DOMAINS", "PLX_ACTIONS_KNOWN_DOMAINS"):
        for part in str(os.environ.get(key) or "").split(","):
            dom = part.strip().lower().lstrip("@")
            if dom:
                out.add(dom)
    return frozenset(out)


PURCHASING_STAGE_SEQUENCE: tuple[str, ...] = (
    "created",
    "sent",
    "eta_confirmed",
    "shipped_bol",
    "pod_received",
    "receipt_posted",
)
_STAGE_INDEX: dict[str, int] = {stage: idx for idx, stage in enumerate(PURCHASING_STAGE_SEQUENCE)}

LOOP_EXCEPTION_NEXT_STEP: dict[str, str] = {
    "missing_eta": "follow_up_supplier_for_eta",
    "overdue_eta": "follow_up_supplier_for_eta",
    "shipped_no_pod": "request_pod",
    "pod_missing_erp_receipt": "post_erp_receipt",
    "receipt_missing_invoice": "match_supplier_invoice",
}

_SAFE_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_US_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")
_UPS_TRACKING_RE = re.compile(r"\b(1Z[A-Z0-9]{16})\b", re.I)
_TRACKING_TOKEN_RE = re.compile(r"[:#\s]+([A-Z0-9][A-Z0-9\-]{5,28})\b", re.I)
_MONTH_MAP: dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_MONTH_DAY_YEAR_RE = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b")
_DAY_MONTH_YEAR_RE = re.compile(r"\b(\d{1,2})-([A-Za-z]{3,9})-(20\d{2})\b")


@dataclass(frozen=True)
class EvidenceCitation:
    """Clickable Chain-of-Custody evidence reference."""

    kind: str  # purchase_order | email | attachment | receipt | supplier_invoice
    handle: str
    label: str
    date: Optional[str] = None
    snippet: Optional[str] = None
    system: Optional[str] = None
    values: Optional[dict[str, Any]] = None  # a receipt's/supplier invoice's stored values (number, quantity; amount, currency, amount_due, due_currency, paid, due_date, payment)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "handle": self.handle,
            "label": self.label,
            "date": self.date,
            "snippet": self.snippet,
            "system": self.system,
        }


@dataclass(frozen=True)
class ActionDraft:
    """Malleable draft payload ready for operator review (80% -> 100%) and two-step confirmation."""

    action_kind: str  # email_draft | erp_entry_sheet | ap_match_sheet
    recommended_step: str
    requires_confirmation: bool
    editable_fields: dict[str, Any]
    missing_fields: tuple[str, ...] = field(default_factory=tuple)
    template_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_kind": self.action_kind,
            "recommended_step": self.recommended_step,
            "requires_confirmation": self.requires_confirmation,
            "editable_fields": dict(self.editable_fields),
            "missing_fields": list(self.missing_fields),
            "template_id": self.template_id,
        }


@dataclass(frozen=True)
class PurchasingException:
    """Actionable gap detected along a PO's end-to-end purchasing lifecycle."""

    exception_kind: str
    severity: str  # high | medium | low
    po_number: str
    po_handle: str
    supplier: str
    stage: str
    why: str
    recommended_next_step: str
    citations: tuple[EvidenceCitation, ...]
    draft: ActionDraft

    def to_dict(self) -> dict[str, Any]:
        return {
            "exception_kind": self.exception_kind,
            "severity": self.severity,
            "po_number": self.po_number,
            "po_handle": self.po_handle,
            "supplier": self.supplier,
            "stage": self.stage,
            "why": self.why,
            "recommended_next_step": self.recommended_next_step,
            "citations": [c.to_dict() for c in self.citations],
            "draft": self.draft.to_dict(),
        }


@dataclass(frozen=True)
class PurchasingLoopItem:
    """Single purchase order's computed 6-stage lifecycle state and linked evidence."""

    po_number: str
    supplier_po_number: Optional[str]
    po_handle: str
    supplier: str
    supplier_handle: Optional[str]
    status: str
    stage: str
    stage_index: int
    stage_timestamps: dict[str, Optional[str]]
    order_date: Optional[date]
    requested_date: Optional[date]
    eta_date: Optional[date]
    eta_source: Optional[str]
    carrier: Optional[str]
    tracking_number: Optional[str]
    bol_number: Optional[str]
    receipt_numbers: tuple[str, ...]
    ordered_qty: Optional[Decimal]
    received_qty: Optional[Decimal]
    receipt_gap_qty: Optional[Decimal]
    invoice_numbers: tuple[str, ...]
    citations: tuple[EvidenceCitation, ...]
    exceptions: tuple[PurchasingException, ...]
    lifecycle: tuple["LifecycleStep", ...] = ()
    updates: tuple["PreparedUpdate", ...] = ()
    mailboxes: tuple[str, ...] = ()     # the reader's visible copies of the PO's read mail
    portal_po_number: Optional[str] = None
    pilot: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "po_number": self.po_number,
            "portal_po_number": self.portal_po_number,
            "supplier_po_number": self.supplier_po_number,
            "po_handle": self.po_handle,
            "supplier": self.supplier,
            "supplier_handle": self.supplier_handle,
            "status": self.status,
            "pilot": self.pilot,
            "stage": self.stage,
            "stage_index": self.stage_index,
            "stage_timestamps": dict(self.stage_timestamps),
            "order_date": self.order_date.isoformat() if self.order_date else None,
            "requested_date": self.requested_date.isoformat() if self.requested_date else None,
            "eta_date": self.eta_date.isoformat() if self.eta_date else None,
            "eta_source": self.eta_source,
            "carrier": self.carrier,
            "tracking_number": self.tracking_number,
            "bol_number": self.bol_number,
            "receipt_numbers": list(self.receipt_numbers),
            "ordered_qty": str(self.ordered_qty) if self.ordered_qty is not None else None,
            "received_qty": str(self.received_qty) if self.received_qty is not None else None,
            "receipt_gap_qty": str(self.receipt_gap_qty) if self.receipt_gap_qty is not None else None,
            "invoice_numbers": list(self.invoice_numbers),
            "citations": [c.to_dict() for c in self.citations],
            "exceptions": [e.to_dict() for e in self.exceptions],
            "lifecycle": [st.to_dict() for st in self.lifecycle],
            "updates": [u.to_dict() for u in self.updates],
        }


@dataclass(frozen=True)
class PurchasingLoopReport:
    """Aggregated purchasing loop state across all evaluated purchase orders."""

    as_of: date
    items: tuple[PurchasingLoopItem, ...]
    stage_counts: dict[str, int]
    exception_counts: dict[str, int]
    exceptions: tuple[PurchasingException, ...]
    total: int
    has_more: bool = False
    # whether the mail-read lifecycle steps were read: ok, or why not (never silently none)
    events_status: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "events_status": self.events_status,
            "total": self.total,
            "has_more": self.has_more,
            "stage_counts": dict(self.stage_counts),
            "exception_counts": dict(self.exception_counts),
            "items": [i.to_dict() for i in self.items],
            "exceptions": [e.to_dict() for e in self.exceptions],
        }


def _parse_date(raw: Any) -> Optional[date]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    m_iso = _ISO_DATE_RE.search(text)
    if m_iso:
        try:
            return date.fromisoformat(m_iso.group(1))
        except ValueError:
            return None
    m_us = _US_DATE_RE.search(text)
    if m_us:
        try:
            return date(int(m_us.group(3)), int(m_us.group(1)), int(m_us.group(2)))
        except ValueError:
            return None
    m_mdy = _MONTH_DAY_YEAR_RE.search(text)
    if m_mdy:
        month = _MONTH_MAP.get(m_mdy.group(1).lower())
        if month:
            try:
                return date(int(m_mdy.group(3)), month, int(m_mdy.group(2)))
            except ValueError:
                return None
    m_dmy = _DAY_MONTH_YEAR_RE.search(text)
    if m_dmy:
        month = _MONTH_MAP.get(m_dmy.group(2).lower())
        if month:
            try:
                return date(int(m_dmy.group(3)), month, int(m_dmy.group(1)))
            except ValueError:
                return None
    return None


def _parse_decimal(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw
    try:
        text = str(raw).strip().replace(",", "")
        return Decimal(text) if text else None
    except (InvalidOperation, ValueError):
        return None


def _norm_key(raw: Any) -> str:
    if raw is None:
        return ""
    return re.sub(r"[^a-z0-9]", "", str(raw).strip().lower())


def _norm_supplier(raw: Any) -> str:
    if raw is None:
        return ""
    return " ".join(str(raw).strip().lower().split())


def _clean_text(raw: Any) -> str:
    if raw is None:
        return ""
    return " ".join(str(raw).split()).strip()


def _record_matches_po(
    row: Mapping[str, Any],
    *,
    po_handle: str,
    po_tokens: set[str],
    supplier_norm: str,
    order_date: Optional[date] = None,
    pilot: bool = False,
    date_key: str = "",
    party: frozenset[str] = frozenset(),
    po_digits: frozenset[str] = frozenset(),
) -> bool:
    """Whether a receipt, invoice, mail or file row is this PO's, on exact identifiers only:
    its explicit record link (``po_handle`` / ``records``), else the whole PO number (never a
    part of a longer one, never words in a subject or a file name) of the same supplier. The
    same supplier: the same name, or (``party``: the PO supplier's party handles, its copies
    in every system joined by identity links) the row's supplier handle among them; the same
    number: its normalized form, or (``po_digits``) its digits, so Sage's "5433" is the
    Portal's "PO5433" (12-02: three of eleven AP invoices "not in AP" were, under the other
    system's spelling of the number and the supplier). A
    pilot (BC sandbox test) row is never a real PO's, and a receipt or invoice dated before
    the order was placed is not of this order (quality watch 12-02: a number shared with a
    BC test PO, and 2017/2019 files, were shown on 2026 orders)."""
    if bool(row.get("pilot")) and not pilot:
        return False
    if date_key and _before(row.get(date_key), order_date):
        return False
    row_po_handle = str(row.get("po_handle") or "").strip()
    if row_po_handle and po_handle:
        return row_po_handle == po_handle
    records = row.get("records")
    if isinstance(records, (list, tuple, set)) and po_handle and po_handle in records:
        return True
    if not _same_supplier(row, supplier_norm, party):
        return False
    return any(_norm_key(row.get(col)) in po_tokens or po_number_digits(row.get(col)) in po_digits
               for col in ("po_number", "portal_po_number", "supplier_po_number", "order_number")
               if _norm_key(row.get(col)))


def _same_supplier(row: Mapping[str, Any], supplier_norm: str, party: frozenset[str]) -> bool:
    """The row's supplier is the PO's: the same name, or its handle among the PO supplier's
    party handles."""
    row_supplier = _norm_supplier(row.get("supplier"))
    if row_supplier and supplier_norm and row_supplier == supplier_norm:
        return True
    return bool(party) and _clean_text(row.get("supplier_handle")) in party


def _before(raw: Any, order_date: Optional[date]) -> bool:
    """Dated before the order was placed (so not of this order)."""
    day = _parse_date(raw)
    return day is not None and order_date is not None and day < order_date


def po_number_digits(raw: Any) -> str:
    """A PO number's digits when they are enough to name one order (``purchasing_events.
    digits`` and ``MIN_DIGITS``), else '' (never matches)."""
    from operating.purchasing_events import MIN_DIGITS, digits
    got = digits(raw)
    return got if len(got) >= MIN_DIGITS else ""


def _dedupe_citations(citations: Sequence[EvidenceCitation]) -> tuple[EvidenceCitation, ...]:
    seen: set[tuple[str, str]] = set()
    out: list[EvidenceCitation] = []
    for c in citations:
        # one file kept in several mailboxes (or sent twice) is one file: its content digest
        same = re.search(r"sha256=([0-9a-f]{16,})", c.handle or "")
        keys = {(c.kind, c.handle)}
        if same:
            keys.add(("file", same.group(1)))
        elif c.kind == "attachment":
            keys.add(("file", f"{c.label}|{c.date}"))
        if keys & seen:
            continue
        seen.update(keys)
        out.append(c)
    return tuple(out)


def _fmt_po(po_number: str) -> str:
    cleaned = re.sub(r"^(?:PO[\s#-]*)+", "", str(po_number or "").strip(), flags=re.IGNORECASE)
    return f"PO {cleaned}" if cleaned else str(po_number or "").strip()


def _build_email_draft(
    *,
    recommended_step: str,
    po_number: str,
    supplier: str,
    supplier_email: Optional[str],
    order_date: Optional[date],
    requested_date: Optional[date],
    eta_date: Optional[date],
    carrier: Optional[str],
    tracking_number: Optional[str],
    bol_number: Optional[str],
    stage: str,
) -> ActionDraft:
    missing: list[str] = []
    if not supplier_email:
        missing.append("to")
    po_label = _fmt_po(po_number)

    if recommended_step == "request_pod":
        subject = f"POD Request - {po_label}"
        action_line = (
            f"Could you please send the signed Proof of Delivery (POD) for {po_label}"
            + (f" (BOL {bol_number})" if bol_number else "")
            + (f" via {carrier}" if carrier else "")
            + (f", tracking {tracking_number}" if tracking_number else "")
            + " so we can complete receiving?"
        )
    elif eta_date is not None:
        subject = f"Overdue ETA Follow-Up - {po_label}"
        action_line = (
            f"Our records show a confirmed ETA of {eta_date.isoformat()} for {po_label}, "
            "which has now passed without delivery confirmation. Please share an updated ETA, "
            "carrier/tracking details, or BOL."
        )
    else:
        subject = f"ETA Confirmation Request - {po_label}"
        action_line = (
            f"Could you please confirm the estimated delivery date (ETA) and ship schedule "
            f"for {po_label}"
            + (f" (requested by {requested_date.isoformat()})" if requested_date else "")
            + "?"
        )

    body = (
        f"Hello {supplier} Team,\n\n"
        f"{action_line}\n\n"
        f"PO Reference: {po_number}\n"
        f"Order Date: {order_date.isoformat() if order_date else '[TBD]'}\n"
        f"Requested Date: {requested_date.isoformat() if requested_date else '[TBD]'}\n\n"
        "Thank you,\nPurchasing Operations"
    )

    return ActionDraft(
        action_kind="email_draft",
        recommended_step=recommended_step,
        requires_confirmation=True,
        editable_fields={
            "to": supplier_email or "[TBD - confirm supplier email]",
            "cc": [],
            "subject": subject,
            "body": body,
            "po_number": po_number,
            "supplier": supplier,
            "current_stage": stage,
            "requested_date": requested_date.isoformat() if requested_date else None,
            "eta_date": eta_date.isoformat() if eta_date else None,
            "carrier": carrier,
            "tracking_number": tracking_number,
            "bol_number": bol_number,
        },
        missing_fields=tuple(missing),
        template_id="po_eta_followup",
    )


def _build_erp_receipt_draft(
    *,
    po_number: str,
    po_handle: str,
    supplier: str,
    pod_date: Optional[date],
    pod_handle: Optional[str],
    ordered_qty: Optional[Decimal],
    received_qty: Optional[Decimal],
    receipt_gap_qty: Optional[Decimal],
) -> ActionDraft:
    missing: list[str] = []
    qty_to_receive = receipt_gap_qty if receipt_gap_qty is not None else ordered_qty
    if qty_to_receive is None:
        missing.append("received_qty")
    if pod_date is None:
        missing.append("received_date")

    return ActionDraft(
        action_kind="erp_entry_sheet",
        recommended_step="post_erp_receipt",
        requires_confirmation=True,
        editable_fields={
            "erp_system": "bc",
            "operation": "post_purchase_receipt",
            "po_number": po_number,
            "po_handle": po_handle,
            "supplier": supplier,
            "received_date": pod_date.isoformat() if pod_date else None,
            "received_qty": str(qty_to_receive) if qty_to_receive is not None else None,
            "previously_received_qty": str(received_qty) if received_qty is not None else "0",
            "pod_handle": pod_handle,
        },
        missing_fields=tuple(missing),
    )


def _build_ap_match_draft(
    *,
    po_number: str,
    po_handle: str,
    supplier: str,
    receipt_numbers: Sequence[str],
    receipt_date: Optional[date],
    supplier_email: Optional[str],
) -> ActionDraft:
    missing: list[str] = ["supplier_invoice_number", "invoice_amount"]
    if not supplier_email:
        missing.append("supplier_ap_contact")
    return ActionDraft(
        action_kind="ap_match_sheet",
        recommended_step="match_supplier_invoice",
        requires_confirmation=True,
        editable_fields={
            "erp_system": "sage",
            "operation": "match_supplier_invoice",
            "po_number": po_number,
            "po_handle": po_handle,
            "supplier": supplier,
            "receipt_numbers": list(receipt_numbers),
            "receipt_date": receipt_date.isoformat() if receipt_date else None,
            "supplier_ap_contact": supplier_email or "[TBD - confirm AP contact]",
            "supplier_invoice_number": None,
            "invoice_amount": None,
        },
        missing_fields=tuple(missing),
    )


LIFECYCLE_STEPS: tuple[str, ...] = (
    "ordered", "sent", "acknowledged", "eta", "shipped", "delivered", "received", "invoiced")
# found: read from mail or a file by the model, with the exact words; recorded: a system
# record holds it; missing: neither (shown as missing, never filled in)
STEP_STATES: tuple[str, ...] = ("recorded", "found", "missing")
# days past the supplier's date before a PO counts as overdue (the loop's ETA exception and the
# Assist chase, ``assist_record_checks``): a date said "today, latest tomorrow morning" is not late
ETA_GRACE_DAYS = 2
PORTAL_PO_SCHEME = "api://public.app_purchase_order/"
BC_PO_PART = "/purchaseOrders/"
BC_COMMENT_CHARS = 100


@dataclass(frozen=True)
class LifecycleEvent:
    """One step a message states for a PO (``operating.purchasing_events``), as this reader
    sees it: the visible copy's handle is the citation."""

    kind: str
    date: Optional[date]        # the date the step states (None: the text gives none)
    said: datetime              # when the message was sent
    quote: str
    confidence: str
    citation: EvidenceCitation
    sender: str = ""
    supplier_ref: str = ""
    carrier: str = ""
    tracking: str = ""
    bol: str = ""
    invoice_number: str = ""
    amount: Optional[Decimal] = None
    currency: str = ""
    eta_means: str = ""

    @property
    def day(self) -> date:
        """The step's date, else the message's own (a sent or acknowledged step is the day
        it was said)."""
        return self.date or self.said.date()


@dataclass(frozen=True)
class LifecycleStep:
    """One step of a PO's lifecycle timeline: its state, date, what it says and its sources."""

    step: str
    state: str
    date: Optional[str]
    detail: str
    confidence: Optional[str]
    citations: tuple[EvidenceCitation, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"step": self.step, "state": self.state, "date": self.date,
                "detail": self.detail, "confidence": self.confidence,
                "citations": [c.to_dict() for c in self.citations]}


@dataclass(frozen=True)
class PreparedUpdate:
    """A fact found in mail that a system does not hold, as the change Ross confirms
    (``plx.prepare_write`` arguments: nothing is written until he confirms it on the
    prepared-writes desk) or, for receipts and AP, a flag a person acts on."""

    kind: str                   # portal_po_update | bc_po_comment | flag
    po_number: str
    po_handle: str
    supplier: str
    title: str
    reason: str
    confidence: str
    citations: tuple[EvidenceCitation, ...]
    proposal: Optional[dict[str, Any]] = None   # {"tool": "plx.prepare_write", "arguments"}
    flag: Optional[str] = None  # delivered_no_receipt | invoice_no_ap

    @property
    def key(self) -> str:
        raw = json.dumps([self.kind, self.po_handle, self.flag, (self.proposal or {}).get(
            "arguments", {}).get("change")], sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()[:20]

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "kind": self.kind, "po_number": self.po_number,
                "po_handle": self.po_handle, "supplier": self.supplier, "title": self.title,
                "reason": self.reason, "confidence": self.confidence,
                "citations": [c.to_dict() for c in self.citations],
                "proposal": self.proposal, "flag": self.flag}


def _address(sender: str) -> Optional[str]:
    m = re.search(r"[^\s<>\"']+@[^\s<>\"']+", sender or "")
    return m.group(0).lower() if m else None


def _mailbox_of(handle: str) -> str:
    return handle.split("://", 1)[-1].split("/", 1)[0] if handle.startswith("graph-mail://") \
        else ""


def lifecycle_events(rows: Sequence[Mapping[str, Any]], po_handle: str
                     ) -> list[LifecycleEvent]:
    """The events of one PO from the guarded view's rows (one per visible copy): each event
    once (``message_key``, ``n``), cited on the copy the reader sees, its attachment cited
    when that file is in the same mailbox, else the message holding it."""
    out: list[LifecycleEvent] = []
    seen: set[tuple[str, int]] = set()
    for r in rows:
        if str(r.get("po_handle") or "") != po_handle:
            continue
        key = (str(r.get("message_key") or ""), int(r.get("n") or 0))
        if key in seen:
            continue
        seen.add(key)
        said = r.get("said_at")
        if not isinstance(said, datetime):
            try:
                said = datetime.fromisoformat(str(said))
            except ValueError:
                continue
        handle = str(r.get("handle") or "")
        att = str(r.get("attachment_handle") or "")
        name = str(r.get("attachment") or "")
        in_file = r.get("cited_in") == "attachment"
        cite_file = in_file and att and _mailbox_of(att) == _mailbox_of(handle)
        label = (f"{name} (in: {r.get('subject') or 'email'})" if in_file and name
                 else str(r.get("subject") or "Email"))
        cite = EvidenceCitation(
            kind="attachment" if cite_file else "email", handle=att if cite_file else handle,
            label=label, date=said.date().isoformat(), snippet=str(r.get("quote") or ""),
            system="email")
        out.append(LifecycleEvent(
            kind=str(r.get("kind") or ""), date=_parse_date(r.get("event_date")), said=said,
            quote=str(r.get("quote") or ""), confidence=str(r.get("confidence") or "medium"),
            citation=cite, sender=str(r.get("sender") or ""),
            supplier_ref=str(r.get("supplier_ref") or ""), carrier=str(r.get("carrier") or ""),
            tracking=str(r.get("tracking") or ""), bol=str(r.get("bol") or ""),
            invoice_number=str(r.get("invoice_number") or ""),
            amount=_parse_decimal(r.get("amount")), currency=str(r.get("currency") or ""),
            eta_means=str(r.get("eta_means") or "")))
    out.sort(key=lambda e: (e.said, e.kind))
    return out


def _conf(events: Sequence[LifecycleEvent]) -> str:
    return "high" if any(e.confidence == "high" for e in events) else "medium"


ETA_WORDS = {"ship": "ships", "ready": "ready for pickup", "arrive": "arrives"}


def eta_said(e: LifecycleEvent) -> str:
    """The supplier's date with what it means (ship, ready or arrive, from the reading's
    ``eta_means``); a date whose meaning the mail does not state is said as such, never
    taken as an arrival."""
    day = e.date.isoformat() if e.date else ""
    word = ETA_WORDS.get(e.eta_means)
    return f"{word} {day}" if word else f"{day} (ship or arrival not stated)"


def lifecycle_steps(*, po_cite: EvidenceCitation, order_date: Optional[date], status: str,
                    systems: str, promised_date: Optional[date],
                    events: Sequence[LifecycleEvent], receipts: Sequence[EvidenceCitation],
                    invoices: Sequence[EvidenceCitation]) -> tuple[LifecycleStep, ...]:
    """The PO's timeline, one step per ``LIFECYCLE_STEPS``: recorded (a system holds it),
    found (its mail states it, quoted) or missing."""
    by: dict[str, list[LifecycleEvent]] = {}
    for e in events:
        by.setdefault(e.kind, []).append(e)
    steps: list[LifecycleStep] = []

    def iso(d: Optional[date]) -> Optional[str]:
        return d.isoformat() if d else None

    steps.append(LifecycleStep(
        "ordered", "recorded" if order_date else "missing", iso(order_date),
        f"{status.capitalize()} in {systems or 'the records'}", "record", (po_cite,)))
    found = by.get("sent", [])
    steps.append(LifecycleStep(
        "sent", "found" if found else "missing", iso(min((e.day for e in found), default=None)),
        "Sent to the supplier" if found else (
            "Still a draft" if status == "draft" else "No mail sending this order was found"),
        _conf(found) if found else None, tuple(e.citation for e in found)))
    found = by.get("acknowledged", [])
    refs = sorted({e.supplier_ref for e in found if e.supplier_ref})
    steps.append(LifecycleStep(
        "acknowledged", "found" if found else "missing",
        iso(min((e.day for e in found), default=None)),
        ("Supplier confirmed the order" + (f" (their ref {', '.join(refs)})" if refs else ""))
        if found else "No acknowledgement from the supplier was found",
        _conf(found) if found else None, tuple(e.citation for e in found)))
    found = sorted((e for e in by.get("eta", []) if e.date), key=lambda e: (e.said, e.date))
    if found:
        last = found[-1]
        moved = len({e.date for e in found}) - 1
        steps.append(LifecycleStep(
            "eta", "found", iso(last.date),
            ("Supplier says it " + ("is " if last.eta_means == "ready" else "")
             if last.eta_means in ETA_WORDS else "Supplier gives the date ") +
            eta_said(last) + (("; the date moved once" if moved == 1 else
                               f"; the date moved {moved} times") if moved else ""),
            last.confidence, tuple(e.citation for e in found)))
    elif promised_date:
        steps.append(LifecycleStep("eta", "recorded", iso(promised_date),
                                   "Promised date on the record", "record", (po_cite,)))
    else:
        steps.append(LifecycleStep("eta", "missing", None, "No date from the supplier was found",
                                   None, ()))
    found = by.get("shipped", [])
    if found:
        # one step per shipment (two partial shipments are two steps, never one carrying the
        # first's day and the last one's carrier), each with only its own mail's facts
        from operating.po_shipments import shipments
        for ship in shipments(found):
            group = ship.mentions
            bits = [f"{lbl} {v}" for lbl, v in (
                ("carrier", next((e.carrier for e in reversed(group) if e.carrier), "")),
                ("tracking", next((e.tracking for e in reversed(group) if e.tracking), "")),
                ("BOL", next((e.bol for e in reversed(group) if e.bol), ""))) if v]
            said = ("Shipped (shipment not identified)" if not ship.identified else
                    "Shipped" + (f": {', '.join(bits)}" if bits else ""))
            steps.append(LifecycleStep(
                "shipped", "found", iso(min(e.day for e in group)), said, _conf(group),
                tuple(e.citation for e in group)))
    else:
        steps.append(LifecycleStep("shipped", "missing", None, "No shipment was found", None, ()))
    found = by.get("delivered", [])
    steps.append(LifecycleStep(
        "delivered", "found" if found else "missing",
        iso(max((e.day for e in found), default=None)),
        "Delivered (proof of delivery)" if found else "No proof of delivery was found",
        _conf(found) if found else None, tuple(e.citation for e in found)))
    steps.append(LifecycleStep(
        "received", "recorded" if receipts else "missing",
        max((c.date for c in receipts if c.date), default=None),
        f"{len(receipts)} receipt(s) posted" if receipts else "No receipt is posted",
        "record" if receipts else None, tuple(receipts)))
    found = by.get("invoiced", [])
    if invoices:
        paid_tags = [str(c.snippet or "") for c in invoices if c.snippet]
        all_paid = len(paid_tags) == len(invoices) and all("paid in full" in t for t in paid_tags)
        any_open = any(("open," in t or "unpaid" in t) for t in paid_tags)
        pay_note = (
            " (paid in full)" if all_paid
            else (" (open balance due)" if any_open else "")
        )
        steps.append(LifecycleStep(
            "invoiced", "recorded", max((c.date for c in invoices if c.date), default=None),
            f"{len(invoices)} supplier invoice(s) in AP{pay_note}", "record", tuple(invoices)))
    elif found:
        nums = sorted({e.invoice_number for e in found if e.invoice_number})
        steps.append(LifecycleStep(
            "invoiced", "found", iso(max(e.day for e in found)),
            "Invoice in mail" + (f" ({', '.join(nums)})" if nums else "") +
            ", not linked in AP", _conf(found), tuple(e.citation for e in found)))
    elif by.get("proforma"):
        # a proforma invoice asks for payment before the goods ship: never the bill
        pf = by["proforma"]
        nums = sorted({e.invoice_number for e in pf if e.invoice_number})
        steps.append(LifecycleStep(
            "invoiced", "missing", None,
            "No invoice yet; a proforma invoice" + (f" ({', '.join(nums)})" if nums else "") +
            " asks for payment before shipping", _conf(pf), tuple(e.citation for e in pf)))
    else:
        steps.append(LifecycleStep("invoiced", "missing", None, "No supplier invoice was found",
                                   None, ()))
    return tuple(steps)


def _portal_id(handle: str) -> Optional[str]:
    """The Portal PO id a ``api://public.app_purchase_order/{"id": ...}`` handle names."""
    from urllib.parse import unquote
    if not handle.startswith(PORTAL_PO_SCHEME):
        return None
    raw = unquote(handle[len(PORTAL_PO_SCHEME):].split("@", 1)[0])
    try:
        got = json.loads(raw).get("id")
    except (ValueError, AttributeError):
        return None
    return str(got) if isinstance(got, str) and got else None


def _bc_target(handle: str) -> Optional[dict[str, str]]:
    """BC's company and document ids of a ``bc://<env>/<company>/purchaseOrders/<id>`` handle."""
    if not handle.startswith("bc://") or BC_PO_PART not in handle:
        return None
    head, _, tail = handle.split("@", 1)[0].partition(BC_PO_PART)
    parts = head.split("/")
    if len(parts) < 4 or not tail:
        return None
    return {"company_id": parts[3], "document_id": tail.split("/", 1)[0]}


def prepared_updates(*, po_number: str, po_handle: str, supplier: str, status: str,
                     pilot: bool, promised_date: Optional[date], requested_date: Optional[date],
                     events: Sequence[LifecycleEvent], has_receipt: bool,
                     has_ap_invoice: bool) -> tuple[PreparedUpdate, ...]:
    """What the mail says that no system holds, as changes Ross confirms (each one prepared
    only when he asks, then confirmed in two steps) and, for receipts and AP, flags: a
    receipt is the warehouse's to post and an AP invoice is money (never prepared here).

    * Portal ``purchase-order.update``: the tracking number and the ship date (shippedAt:
      the day at noon UTC, the text gives no time) of a found shipment. Never
      ``expectedDate``: it is a requested-by tier of PO lateness (``po_delivery_window``),
      so a supplier's date written there would hide the supplier's own slips. The supplier's
      date is shown in the lifecycle's ETA step and in the BC comment instead;
    * BC ``purchase_order_comment`` on a BC order that is not a pilot record: the supplier's
      reference, date (said with what it means: ships, ready or arrives) and shipment as one
      comment line (the requested receipt date is the lateness reference: a supplier's date
      never goes in its place);
    * flags: delivered per the mail with no receipt posted; an invoice in the mail with no
      AP invoice linked to the order."""
    if status not in ("open", "unknown"):
        return ()
    by: dict[str, list[LifecycleEvent]] = {}
    for e in events:
        by.setdefault(e.kind, []).append(e)
    etas = sorted((e for e in by.get("eta", []) if e.date), key=lambda e: (e.said, e.date))
    shipped = sorted(by.get("shipped", []), key=lambda e: e.said)
    acks = by.get("acknowledged", [])
    out: list[PreparedUpdate] = []
    po_label = _fmt_po(po_number)
    portal = _portal_id(po_handle)
    if portal:
        change: dict[str, Any] = {}
        said_parts: list[str] = []
        used: list[LifecycleEvent] = []
        tracking = next((e for e in reversed(shipped) if e.tracking), None)
        if tracking is not None:
            change["trackingNumber"] = tracking.tracking[:100]
            said_parts.append(f"tracking number {change['trackingNumber']}")
            used.append(tracking)
        dated = next((e for e in shipped if e.date), None)
        if dated is not None:
            ship_day = dated.date.isoformat()  # type: ignore[union-attr]
            change["shippedAt"] = f"{ship_day}T12:00:00.000Z"
            said_parts.append(f"shipped {ship_day}")
            used.append(dated)
        if change:
            said = "; ".join(said_parts)
            reason = (f"{po_label} ({supplier}): the supplier's mail states {said}; "
                      "no record holds it")
            out.append(PreparedUpdate(
                kind="portal_po_update", po_number=po_number, po_handle=po_handle,
                supplier=supplier, title=f"Update {po_label} in the Portal",
                reason=reason, confidence=_conf(used),
                citations=tuple(dict.fromkeys(e.citation for e in used)),
                proposal={"tool": "plx.prepare_write", "arguments": {
                    "system": "portal", "operation": "purchase-order.update",
                    "target": {"id": portal}, "change": change,
                    "title": f"Update {po_label} in the Portal", "reason": reason[:600],
                    "citations": [e.citation.handle for e in used]}}))
    bc = _bc_target(po_handle)
    if bc and not pilot and (acks or etas or shipped):
        bits = []
        ref = next((e.supplier_ref for e in reversed(acks) if e.supplier_ref), "")
        if ref:
            bits.append(f"Supplier ref {ref}")
        if etas:
            bits.append(f"Supplier date: {eta_said(etas[-1])}")
        if shipped:
            s0 = shipped[-1]
            bits.append("Shipped" + (f" {s0.day.isoformat()}" if s0.date else "") +
                        (f" trk {s0.tracking}" if s0.tracking else ""))
        if not bits:
            bits.append("Supplier confirmed the order")
        text = "; ".join(bits)[:BC_COMMENT_CHARS]
        used = [*acks[-1:], *etas[-1:], *shipped[-1:]]
        reason = f"{po_label} ({supplier}): {text} per the supplier's mail"
        out.append(PreparedUpdate(
            kind="bc_po_comment", po_number=po_number, po_handle=po_handle, supplier=supplier,
            title=f"Note on BC {po_label}", reason=reason, confidence=_conf(used),
            citations=tuple(dict.fromkeys(e.citation for e in used)),
            proposal={"tool": "plx.prepare_write", "arguments": {
                "system": "bc", "operation": "purchase_order_comment", "target": bc,
                "change": {"description": text}, "title": f"Note on BC {po_label}",
                "reason": reason[:600], "citations": [e.citation.handle for e in used]}}))
    delivered = by.get("delivered", [])
    if delivered and not has_receipt:
        out.append(PreparedUpdate(
            kind="flag", po_number=po_number, po_handle=po_handle, supplier=supplier,
            title=f"{po_label}: delivered per the mail, no receipt posted",
            reason=f"Delivered {max(e.day for e in delivered).isoformat()} per the mail; "
                   "receiving posts the receipt", confidence=_conf(delivered),
            citations=tuple(e.citation for e in delivered), flag="delivered_no_receipt"))
    invoiced = by.get("invoiced", [])
    if invoiced and not has_ap_invoice:
        nums = sorted({e.invoice_number for e in invoiced if e.invoice_number})
        out.append(PreparedUpdate(
            kind="flag", po_number=po_number, po_handle=po_handle, supplier=supplier,
            title=f"{po_label}: supplier invoice in the mail, none linked in AP",
            reason=("Invoice " + ", ".join(nums) + " " if nums else "An invoice ") +
                   "is in the mail; AP has none linked to this PO",
            confidence=_conf(invoiced), citations=tuple(e.citation for e in invoiced),
            flag="invoice_no_ap"))
    return tuple(out)


def evaluate_po_lifecycle(
    po: Mapping[str, Any],
    *,
    receipts: Sequence[Mapping[str, Any]] = (),
    emails: Sequence[Mapping[str, Any]] = (),
    attachments: Sequence[Mapping[str, Any]] = (),
    supplier_invoices: Sequence[Mapping[str, Any]] = (),
    events: Sequence[Mapping[str, Any]] = (),
    as_of: Optional[date] = None,
    eta_grace_days: int = ETA_GRACE_DAYS,
    pod_grace_days: int = 3,
    invoice_grace_days: int = 5,
) -> PurchasingLoopItem:
    """Compute a single purchase order's 6-stage lifecycle state and exceptions."""
    today = business_today() if as_of is None else as_of
    po_number = _clean_text(po.get("po_number") or po.get("supplier_po_number") or "UNKNOWN")
    portal_po = _clean_text(po.get("portal_po_number")) or None
    supplier_po = _clean_text(po.get("supplier_po_number")) or None
    po_handle = _clean_text(po.get("handle") or f"po:{po_number}")
    supplier = _clean_text(po.get("supplier") or "Unknown Supplier")
    supplier_handle = _clean_text(po.get("supplier_handle")) or None
    status = _clean_text(po.get("status") or "open").lower()
    order_date = _parse_date(po.get("order_date"))
    requested_date = _parse_date(po.get("requested_date"))
    ordered_qty = _parse_decimal(po.get("ordered_qty"))

    po_tokens = {t for t in (_norm_key(po_number), _norm_key(portal_po), _norm_key(supplier_po)) if t}
    supplier_norm = _norm_supplier(supplier)
    party = frozenset(str(h) for h in (po.get("supplier_party") or ()) if h) | (
        frozenset({supplier_handle}) if supplier_handle else frozenset())
    po_digits = frozenset(
        d for d in (po_number_digits(po_number), po_number_digits(portal_po), po_number_digits(supplier_po))
        if d
    )

    pilot = bool(po.get("pilot"))
    matched_receipts = [
        r for r in receipts
        if _record_matches_po(r, po_handle=po_handle, po_tokens=po_tokens, supplier_norm=supplier_norm,
                              order_date=order_date, pilot=pilot, date_key="received_date",
                              party=party, po_digits=po_digits)
    ]
    matched_emails = [
        e for e in emails
        if _record_matches_po(e, po_handle=po_handle, po_tokens=po_tokens, supplier_norm=supplier_norm,
                              order_date=None, pilot=pilot)
    ]
    matched_msg_refs: set[str] = set()
    for e in matched_emails:
        for key_col in ("message_id", "message_ref"):
            v = str(e.get(key_col) or "").strip()
            if v:
                matched_msg_refs.add(v)
        gref = _extract_graph_message_ref(e)
        if gref:
            matched_msg_refs.add(gref)
    matched_attachments = [
        a for a in attachments
        if _record_matches_po(a, po_handle=po_handle, po_tokens=po_tokens, supplier_norm=supplier_norm,
                              pilot=pilot)
        or (str(a.get("message_ref") or "").strip() in matched_msg_refs and bool(matched_msg_refs))
    ]
    read = lifecycle_events(events, po_handle)
    # an AP document carrying the invoice number this PO's mail states, of the same supplier,
    # is that invoice (two exact identifiers), whatever PO number AP filed it under
    mailed = {_norm_key(e.invoice_number) for e in read
              if e.kind == "invoiced" and _norm_key(e.invoice_number)}
    matched_invoices = [
        inv for inv in supplier_invoices
        if _record_matches_po(inv, po_handle=po_handle, po_tokens=po_tokens, supplier_norm=supplier_norm,
                              order_date=order_date, pilot=pilot, date_key="document_date",
                              party=party, po_digits=po_digits)
        or (_norm_key(inv.get("document_number")) in mailed
            and _same_supplier(inv, supplier_norm, party)
            and not (bool(inv.get("pilot")) and not pilot)
            and not _before(inv.get("document_date"), order_date))
    ]

    po_cite = EvidenceCitation(
        kind="purchase_order",
        handle=po_handle,
        label=f"{_fmt_po(po_number)} ({supplier})",
        date=order_date.isoformat() if order_date else None,
        snippet=f"status={status}" + (f", requested={requested_date.isoformat()}" if requested_date else ""),
        system=_clean_text(po.get("erp_system")) or None,
    )
    all_citations: list[EvidenceCitation] = [po_cite]

    eta_date: Optional[date] = _parse_date(po.get("promised_date"))
    eta_source: Optional[str] = "po_promised_date" if eta_date is not None else None
    eta_citations: list[EvidenceCitation] = [po_cite] if eta_date is not None else []

    # Linked mail and files are evidence the reader can open; what a message SAYS (sent,
    # acknowledged, an ETA, shipped, delivered, invoiced) comes only from its model reading
    # (``operating.purchasing_events``), never from its words' shape.
    for em in matched_emails:
        em_handle = _clean_text(em.get("handle") or em.get("message_id") or "")
        if not em_handle:
            continue
        em_day = (_parse_date(em.get("received_date")) or _parse_date(em.get("received_at"))
                  or _parse_date(em.get("sent_at")))
        all_citations.append(EvidenceCitation(
            kind="email", handle=em_handle, label=_clean_text(em.get("subject")) or "Email",
            date=em_day.isoformat() if em_day else None,
            snippet=_clean_text(em.get("said")) or None, system="email"))
    for att in matched_attachments:
        att_handle = _clean_text(att.get("handle") or "")
        if att_handle:
            att_day = _parse_date(att.get("seen_at"))
            all_citations.append(EvidenceCitation(
                kind="attachment", handle=att_handle,
                label=_clean_text(att.get("name")) or "Attachment",
                date=att_day.isoformat() if att_day else None, snippet=None,
                system="attachment"))

    by_kind: dict[str, list[LifecycleEvent]] = {}
    for ev in read:
        by_kind.setdefault(ev.kind, []).append(ev)
    sent_ev = by_kind.get("sent", [])
    sent_date: Optional[date] = min((e.day for e in sent_ev), default=None)
    # the latest promise governs (the supplier moved it, or confirmed it again)
    etas = sorted((e for e in by_kind.get("eta", []) if e.date is not None),
                  key=lambda e: (e.said, e.date))
    if etas:
        eta_date = etas[-1].date
        eta_source = "email"
        eta_citations = [e.citation for e in etas]
    shipped_ev = by_kind.get("shipped", [])
    shipped_date: Optional[date] = min((e.day for e in shipped_ev), default=None)
    bol_citations = [e.citation for e in shipped_ev]
    carrier: Optional[str] = _clean_text(po.get("carrier")) or None
    tracking_number: Optional[str] = _clean_text(po.get("tracking_number")) or None
    bol_number: Optional[str] = _clean_text(po.get("bol_number")) or None
    for e in sorted(shipped_ev, key=lambda e: e.said):
        carrier = e.carrier or carrier
        tracking_number = e.tracking or tracking_number
        bol_number = e.bol or bol_number
    pod_ev = by_kind.get("delivered", [])
    pod_date: Optional[date] = max((e.day for e in pod_ev), default=None)
    pod_citations = [e.citation for e in pod_ev]
    all_citations += [e.citation for e in read]
    supplier_contact_email: Optional[str] = _clean_text(po.get("supplier_email")) or None
    if not supplier_contact_email:
        internal = _env_internal_domains()
        for e in sorted(read, key=lambda e: e.said, reverse=True):
            if e.kind in ("acknowledged", "eta", "shipped", "invoiced") and "@" in e.sender:
                cand = _address(e.sender)
                if cand and _email_domain(cand) not in internal:
                    supplier_contact_email = cand
                    break

    # Receipts & receiving gap
    receipt_numbers: list[str] = []
    receipt_citations: list[EvidenceCitation] = []
    latest_receipt_date: Optional[date] = None
    summed_received: Optional[Decimal] = None
    for rec in matched_receipts:
        # a receipt without a number is named by its date, never by its record id
        rec_no = _clean_text(rec.get("receipt_number")) or (
            f"of {_clean_text(rec.get('received_date'))}" if rec.get("received_date") else "(no number)")
        rec_day = _parse_date(rec.get("received_date"))
        rec_qty = _parse_decimal(rec.get("total_received_qty"))
        receipt_numbers.append(rec_no)
        if rec_day is not None and (latest_receipt_date is None or rec_day > latest_receipt_date):
            latest_receipt_date = rec_day
        if rec_qty is not None:
            summed_received = (summed_received or Decimal("0")) + rec_qty
        rc = EvidenceCitation(
            kind="receipt",
            handle=_clean_text(rec.get("handle") or f"receipt:{rec_no}"),
            label=f"Receipt {rec_no}",
            date=rec_day.isoformat() if rec_day else None,
            snippet=f"qty={rec_qty}" if rec_qty is not None else None,
            system="bc" if rec.get("pilot") else "erp", values={"number": _clean_text(rec.get("receipt_number")) or None, "quantity": str(rec_qty) if rec_qty is not None else None},
        )
        receipt_citations.append(rc)
        all_citations.append(rc)

    receipt_gap_qty: Optional[Decimal] = None
    if ordered_qty is not None and summed_received is not None:
        diff = ordered_qty - summed_received
        if diff > Decimal("0"):
            receipt_gap_qty = diff

    # Supplier invoices
    invoice_numbers: list[str] = []
    invoice_citations: list[EvidenceCitation] = []
    for inv in matched_invoices:
        doc_type = _clean_text(inv.get("document_type") or "invoice").lower()
        if doc_type not in ("invoice", ""):
            continue
        inv_no = _clean_text(inv.get("document_number")) or (
            f"of {_clean_text(inv.get('document_date'))}" if inv.get("document_date") else "(no number)")
        inv_day = _parse_date(inv.get("document_date"))
        invoice_numbers.append(inv_no)
        orig_amt = inv.get("original_amount")
        orig_dec = _parse_decimal(orig_amt)
        orig_ccy = _clean_text(inv.get("original_amount_currency") or inv.get("amount_due_currency"))
        amt_due = _parse_decimal(inv.get("amount_due"))
        paid_flag = inv.get("paid")
        due_day = _parse_date(inv.get("due_date"))
        snip_parts: list[str] = []
        due_ccy = _clean_text(inv.get("amount_due_currency") or orig_ccy) or None
        if orig_amt is not None:
            snip_parts.append(f"amount={orig_amt}" + (f" {orig_ccy}" if orig_ccy else ""))
        if paid_flag is True or (
            paid_flag is not False
            and amt_due is not None and amt_due == Decimal("0")
            and orig_dec is not None and orig_dec > Decimal("0")
        ):
            payment = "paid"
            snip_parts.append("paid in full (amount_due=0)")
        elif orig_dec is not None and orig_dec < Decimal("0") and amt_due is not None and amt_due == Decimal("0"):
            payment = "credit_applied"
            snip_parts.append("credit applied (amount_due=0)")
        elif amt_due is not None and amt_due > Decimal("0"):
            payment = "open"
            snip_parts.append(f"open, {amt_due}" + (f" {due_ccy}" if due_ccy else "") + " due" + (f", due {due_day.isoformat()}" if due_day is not None else ""))
        elif amt_due is not None and amt_due < Decimal("0"):
            payment = "credit"
            snip_parts.append(f"credit, {amt_due}" + (f" {due_ccy}" if due_ccy else ""))
        else:
            payment = "unpaid" if paid_flag is False else ""
            snip_parts.extend(["unpaid"] if paid_flag is False else [])
        values = {"number": _clean_text(inv.get("document_number")) or None, "amount": str(orig_dec) if orig_dec is not None else None,
                   "currency": orig_ccy or None, "amount_due": str(amt_due) if amt_due is not None else None, "due_currency": due_ccy,
                   "paid": paid_flag if isinstance(paid_flag, bool) else None, "due_date": due_day.isoformat() if due_day else None, "payment": payment or None}
        ic = EvidenceCitation(
            kind="supplier_invoice",
            handle=_clean_text(inv.get("handle") or f"invoice:{inv_no}"),
            label=f"Supplier Invoice {inv_no}",
            date=inv_day.isoformat() if inv_day else None,
            snippet="; ".join(snip_parts) if snip_parts else None,
            system="bc" if inv.get("pilot") else "sage", values=values,
        )
        invoice_citations.append(ic)
        all_citations.append(ic)

    # Determine highest reached stage along the 6-stage purchasing loop.
    has_receipt = len(matched_receipts) > 0
    has_pod = len(pod_citations) > 0
    has_shipped = len(bol_citations) > 0
    has_eta = eta_date is not None or bool(by_kind.get("acknowledged"))
    has_sent = sent_date is not None or status in ("open", "closed")

    if has_receipt:
        stage = "receipt_posted"
    elif has_pod:
        stage = "pod_received"
    elif has_shipped:
        stage = "shipped_bol"
    elif has_eta:
        stage = "eta_confirmed"
    elif has_sent and status != "draft":
        stage = "sent"
    else:
        stage = "created"

    stage_timestamps: dict[str, Optional[str]] = {
        "created": order_date.isoformat() if order_date else None,
        "sent": sent_date.isoformat() if sent_date else None,
        "eta_confirmed": eta_date.isoformat() if eta_date else (
            min(e.day for e in by_kind["acknowledged"]).isoformat()
            if by_kind.get("acknowledged") else None),
        "shipped_bol": shipped_date.isoformat() if shipped_date else None,
        "pod_received": pod_date.isoformat() if pod_date else None,
        "receipt_posted": latest_receipt_date.isoformat() if latest_receipt_date else None,
    }

    # Evaluate concrete actionable exceptions.
    exceptions: list[PurchasingException] = []
    if status != "draft":
        # 1. missing_eta: PO sent with no ETA confirmed, not yet shipped/POD/received.
        if stage == "sent":
            age_anchor = sent_date or order_date
            past_grace = (
                age_anchor is None
                or (today - age_anchor) >= timedelta(days=eta_grace_days)
            )
            if past_grace:
                days_waiting = (today - age_anchor).days if age_anchor else None
                why = (
                    f"{_fmt_po(po_number)} ({supplier}) was sent"
                    + (f" on {age_anchor.isoformat()} ({days_waiting} days ago)" if age_anchor else "")
                    + " with no supplier ETA confirmation in ERP or linked emails."
                )
                exceptions.append(
                    PurchasingException(
                        exception_kind="missing_eta",
                        severity="medium" if (days_waiting is None or days_waiting < 7) else "high",
                        po_number=po_number,
                        po_handle=po_handle,
                        supplier=supplier,
                        stage=stage,
                        why=why,
                        recommended_next_step=LOOP_EXCEPTION_NEXT_STEP["missing_eta"],
                        citations=_dedupe_citations([po_cite, *all_citations]),
                        draft=_build_email_draft(
                            recommended_step=LOOP_EXCEPTION_NEXT_STEP["missing_eta"],
                            po_number=po_number,
                            supplier=supplier,
                            supplier_email=supplier_contact_email,
                            order_date=order_date,
                            requested_date=requested_date,
                            eta_date=None,
                            carrier=carrier,
                            tracking_number=tracking_number,
                            bol_number=bol_number,
                            stage=stage,
                        ),
                    )
                )

        # 2. overdue_eta: ETA has passed without POD or ERP receipt.
        if stage in ("eta_confirmed", "shipped_bol") and eta_date is not None and eta_date < today:
            days_overdue = (today - eta_date).days
            why = (
                f"{_fmt_po(po_number)} ({supplier}) has confirmed ETA {eta_date.isoformat()} "
                f"({days_overdue} day(s) overdue as of {today.isoformat()}) with no POD or ERP receipt."
            )
            exceptions.append(
                PurchasingException(
                    exception_kind="overdue_eta",
                    severity="high",
                    po_number=po_number,
                    po_handle=po_handle,
                    supplier=supplier,
                    stage=stage,
                    why=why,
                    recommended_next_step=LOOP_EXCEPTION_NEXT_STEP["overdue_eta"],
                    citations=_dedupe_citations([po_cite, *eta_citations, *bol_citations]),
                    draft=_build_email_draft(
                        recommended_step=LOOP_EXCEPTION_NEXT_STEP["overdue_eta"],
                        po_number=po_number,
                        supplier=supplier,
                        supplier_email=supplier_contact_email,
                        order_date=order_date,
                        requested_date=requested_date,
                        eta_date=eta_date,
                        carrier=carrier,
                        tracking_number=tracking_number,
                        bol_number=bol_number,
                        stage=stage,
                    ),
                )
            )

        # 3. shipped_no_pod: BOL/shipment exists without POD past ETA or pod_grace_days.
        if stage == "shipped_bol":
            eta_passed = eta_date is not None and eta_date <= today
            ship_aged = shipped_date is not None and (today - shipped_date) >= timedelta(days=pod_grace_days)
            if eta_passed or ship_aged:
                why = (
                    f"{_fmt_po(po_number)} ({supplier}) has shipment/BOL evidence"
                    + (f" ({bol_number})" if bol_number else "")
                    + (f" via {carrier}" if carrier else "")
                    + (f" shipped {shipped_date.isoformat()}" if shipped_date else "")
                    + " but no Proof of Delivery (POD) has been received."
                )
                exceptions.append(
                    PurchasingException(
                        exception_kind="shipped_no_pod",
                        severity="high" if eta_passed else "medium",
                        po_number=po_number,
                        po_handle=po_handle,
                        supplier=supplier,
                        stage=stage,
                        why=why,
                        recommended_next_step=LOOP_EXCEPTION_NEXT_STEP["shipped_no_pod"],
                        citations=_dedupe_citations([po_cite, *bol_citations, *eta_citations]),
                        draft=_build_email_draft(
                            recommended_step=LOOP_EXCEPTION_NEXT_STEP["shipped_no_pod"],
                            po_number=po_number,
                            supplier=supplier,
                            supplier_email=supplier_contact_email,
                            order_date=order_date,
                            requested_date=requested_date,
                            eta_date=eta_date,
                            carrier=carrier,
                            tracking_number=tracking_number,
                            bol_number=bol_number,
                            stage=stage,
                        ),
                    )
                )

        # 4. pod_missing_erp_receipt: POD received, yet ERP receipt missing or short-received.
        if has_pod and (not has_receipt or (receipt_gap_qty is not None and receipt_gap_qty > Decimal("0"))):
            pod_handle = pod_citations[0].handle if pod_citations else None
            gap_note = (
                f" (ordered {ordered_qty}, ERP received {summed_received}, gap {receipt_gap_qty})"
                if receipt_gap_qty is not None
                else " with zero ERP receipts posted"
            )
            why = (
                f"{_fmt_po(po_number)} ({supplier}) has POD evidence"
                + (f" dated {pod_date.isoformat()}" if pod_date else "")
                + f"{gap_note}; ERP receiving must be posted so inventory and AP stay reconciled."
            )
            exceptions.append(
                PurchasingException(
                    exception_kind="pod_missing_erp_receipt",
                    severity="high",
                    po_number=po_number,
                    po_handle=po_handle,
                    supplier=supplier,
                    stage=stage,
                    why=why,
                    recommended_next_step=LOOP_EXCEPTION_NEXT_STEP["pod_missing_erp_receipt"],
                    citations=_dedupe_citations([po_cite, *pod_citations, *receipt_citations]),
                    draft=_build_erp_receipt_draft(
                        po_number=po_number,
                        po_handle=po_handle,
                        supplier=supplier,
                        pod_date=pod_date,
                        pod_handle=pod_handle,
                        ordered_qty=ordered_qty,
                        received_qty=summed_received,
                        receipt_gap_qty=receipt_gap_qty,
                    ),
                )
            )

        # 5. receipt_missing_invoice: ERP receipt posted, yet no supplier invoice matched past grace days.
        if has_receipt and not invoice_numbers:
            rec_aged = (
                latest_receipt_date is None
                or (today - latest_receipt_date) >= timedelta(days=invoice_grace_days)
            )
            if rec_aged:
                days_since = (today - latest_receipt_date).days if latest_receipt_date else None
                why = (
                    f"{_fmt_po(po_number)} ({supplier}) has ERP receipt(s) {', '.join(receipt_numbers)}"
                    + (
                        f" posted {latest_receipt_date.isoformat()} ({days_since} day(s) ago)"
                        if latest_receipt_date
                        else ""
                    )
                    + " with no matched supplier invoice in AP."
                )
                exceptions.append(
                    PurchasingException(
                        exception_kind="receipt_missing_invoice",
                        severity="medium",
                        po_number=po_number,
                        po_handle=po_handle,
                        supplier=supplier,
                        stage=stage,
                        why=why,
                        recommended_next_step=LOOP_EXCEPTION_NEXT_STEP["receipt_missing_invoice"],
                        citations=_dedupe_citations([po_cite, *receipt_citations, *pod_citations]),
                        draft=_build_ap_match_draft(
                            po_number=po_number,
                            po_handle=po_handle,
                            supplier=supplier,
                            receipt_numbers=receipt_numbers,
                            receipt_date=latest_receipt_date,
                            supplier_email=supplier_contact_email,
                        ),
                    )
                )

    lifecycle = lifecycle_steps(
        po_cite=po_cite, order_date=order_date, status=status,
        systems=_clean_text(po.get("source_systems")), promised_date=_parse_date(
            po.get("promised_date")), events=read, receipts=receipt_citations,
        invoices=invoice_citations)
    updates = prepared_updates(
        po_number=po_number, po_handle=po_handle, supplier=supplier, status=status,
        pilot=bool(po.get("pilot")), promised_date=_parse_date(po.get("promised_date")),
        requested_date=requested_date, events=read, has_receipt=has_receipt,
        has_ap_invoice=bool(invoice_numbers))
    return PurchasingLoopItem(
        po_number=po_number,
        supplier_po_number=supplier_po,
        po_handle=po_handle,
        supplier=supplier,
        supplier_handle=supplier_handle,
        status=status,
        stage=stage,
        stage_index=_STAGE_INDEX[stage],
        stage_timestamps=stage_timestamps,
        order_date=order_date,
        requested_date=requested_date,
        eta_date=eta_date,
        eta_source=eta_source,
        carrier=carrier,
        tracking_number=tracking_number,
        bol_number=bol_number,
        receipt_numbers=tuple(receipt_numbers),
        ordered_qty=ordered_qty,
        received_qty=summed_received,
        receipt_gap_qty=receipt_gap_qty,
        invoice_numbers=tuple(invoice_numbers),
        citations=_dedupe_citations(all_citations),
        exceptions=tuple(exceptions),
        lifecycle=lifecycle,
        updates=updates,
        mailboxes=tuple(sorted({str(r.get("mailbox")) for r in events
                                if r.get("po_handle") == po_handle and r.get("mailbox")})),
        portal_po_number=portal_po,
        pilot=pilot,
    )


def _index_rows_for_pos(
    rows: Sequence[Mapping[str, Any]],
    *,
    allow_text_fallback: bool = False,
) -> tuple[
    dict[str, list[int]],
    dict[str, list[int]],
    list[int],
]:
    """Pre-index related rows by PO handle, normalized PO number, its digits (``d:``) and a
    document number (``doc:``) for O(N+M) matching (``evaluate_po_lifecycle`` decides)."""
    by_handle: dict[str, list[int]] = {}
    by_token: dict[str, list[int]] = {}
    unindexed: list[int] = []
    for idx, row in enumerate(rows):
        linked = False
        row_po_handle = str(row.get("po_handle") or "").strip()
        if row_po_handle:
            by_handle.setdefault(row_po_handle, []).append(idx)
            linked = True
        records = row.get("records")
        if isinstance(records, (list, tuple, set)):
            for rec_handle in records:
                rh = str(rec_handle or "").strip()
                if rh:
                    by_handle.setdefault(rh, []).append(idx)
                    linked = True
        for col in ("po_number", "portal_po_number", "supplier_po_number", "order_number"):
            tok = _norm_key(row.get(col))
            if tok:
                by_token.setdefault(tok, []).append(idx)
                linked = True
                d = po_number_digits(row.get(col))
                if d:
                    by_token.setdefault(f"d:{d}", []).append(idx)
        doc = _norm_key(row.get("document_number"))
        if doc:
            by_token.setdefault(f"doc:{doc}", []).append(idx)
        if allow_text_fallback and not linked:
            unindexed.append(idx)
    return by_handle, by_token, unindexed


def _collect_indexed_candidates(
    rows: Sequence[Mapping[str, Any]],
    by_handle: Mapping[str, list[int]],
    by_token: Mapping[str, list[int]],
    unindexed: Sequence[int],
    *,
    po_handle: str,
    po_tokens: set[str],
    extra_indices: Sequence[int] = (),
) -> list[Mapping[str, Any]]:
    if not rows:
        return []
    picked: set[int] = set()
    if po_handle and po_handle in by_handle:
        picked.update(by_handle[po_handle])
    for tok in po_tokens:
        if tok in by_token:
            picked.update(by_token[tok])
    if unindexed:
        picked.update(unindexed)
    if extra_indices:
        picked.update(extra_indices)
    if not picked:
        return []
    return [rows[i] for i in sorted(picked)]


def build_purchasing_loop(
    *,
    purchase_orders: Sequence[Mapping[str, Any]],
    receipts: Sequence[Mapping[str, Any]] = (),
    emails: Sequence[Mapping[str, Any]] = (),
    attachments: Sequence[Mapping[str, Any]] = (),
    supplier_invoices: Sequence[Mapping[str, Any]] = (),
    events: Sequence[Mapping[str, Any]] = (),
    as_of: Optional[date] = None,
    eta_grace_days: int = ETA_GRACE_DAYS,
    pod_grace_days: int = 3,
    invoice_grace_days: int = 5,
    total: Optional[int] = None,
    has_more: bool = False,
    events_status: str = "ok",
) -> PurchasingLoopReport:
    """Compute the end-to-end 6-stage purchasing loop report over reader-scoped rows."""
    today = business_today() if as_of is None else as_of
    items: list[PurchasingLoopItem] = []
    stage_counts: dict[str, int] = {stage: 0 for stage in PURCHASING_STAGE_SEQUENCE}
    exception_counts: dict[str, int] = {kind: 0 for kind in LOOP_EXCEPTION_NEXT_STEP}
    all_exceptions: list[PurchasingException] = []

    events_by_po: dict[str, list[Mapping[str, Any]]] = {}
    for ev in events:
        events_by_po.setdefault(str(ev.get("po_handle") or ""), []).append(ev)
    use_index = len(purchase_orders) > 1
    if use_index:
        rec_h, rec_t, rec_u = _index_rows_for_pos(receipts, allow_text_fallback=False)
        inv_h, inv_t, inv_u = _index_rows_for_pos(supplier_invoices, allow_text_fallback=False)
        em_h, em_t, em_u = _index_rows_for_pos(emails, allow_text_fallback=True)
        att_h, att_t, att_u = _index_rows_for_pos(attachments, allow_text_fallback=True)
        att_by_msg: dict[str, list[int]] = {}
        for idx, att in enumerate(attachments):
            mref = str(att.get("message_ref") or "").strip()
            if mref:
                att_by_msg.setdefault(mref, []).append(idx)

    for po in purchase_orders:
        if use_index:
            po_number = _clean_text(po.get("po_number") or po.get("supplier_po_number") or "UNKNOWN")
            portal_po = _clean_text(po.get("portal_po_number")) or None
            supplier_po = _clean_text(po.get("supplier_po_number")) or None
            po_handle = _clean_text(po.get("handle") or f"po:{po_number}")
            po_tokens = {t for t in (_norm_key(po_number), _norm_key(portal_po), _norm_key(supplier_po)) if t}
            # the same order under another system's spelling of its number, and the AP
            # document of an invoice number its mail states (``evaluate_po_lifecycle``)
            wider = po_tokens | {f"d:{d}" for d in (po_number_digits(po_number),
                                                    po_number_digits(portal_po),
                                                    po_number_digits(supplier_po)) if d} | {
                f"doc:{_norm_key(e.get('invoice_number'))}"
                for e in events_by_po.get(str(po.get("handle") or ""), ())
                if e.get("kind") == "invoiced" and _norm_key(e.get("invoice_number"))}

            cand_receipts = _collect_indexed_candidates(
                receipts, rec_h, rec_t, rec_u, po_handle=po_handle, po_tokens=wider
            )
            cand_invoices = _collect_indexed_candidates(
                supplier_invoices, inv_h, inv_t, inv_u, po_handle=po_handle, po_tokens=wider
            )
            cand_emails = _collect_indexed_candidates(
                emails, em_h, em_t, em_u, po_handle=po_handle, po_tokens=po_tokens
            )
            extra_att: list[int] = []
            for em in cand_emails:
                for key_col in ("message_id", "message_ref"):
                    mref = str(em.get(key_col) or "").strip()
                    if mref and mref in att_by_msg:
                        extra_att.extend(att_by_msg[mref])
                em_handle = str(em.get("handle") or "")
                if em_handle.startswith("graph-mail://"):
                    gref = em_handle.split("/", 3)[-1].split("@", 1)[0]
                    if gref and gref in att_by_msg:
                        extra_att.extend(att_by_msg[gref])
            cand_attachments = _collect_indexed_candidates(
                attachments,
                att_h,
                att_t,
                att_u,
                po_handle=po_handle,
                po_tokens=po_tokens,
                extra_indices=extra_att,
            )
        else:
            cand_receipts = receipts
            cand_invoices = supplier_invoices
            cand_emails = emails
            cand_attachments = attachments

        item = evaluate_po_lifecycle(
            po,
            receipts=cand_receipts,
            emails=cand_emails,
            attachments=cand_attachments,
            supplier_invoices=cand_invoices,
            events=events_by_po.get(str(po.get("handle") or ""), ()),
            as_of=today,
            eta_grace_days=eta_grace_days,
            pod_grace_days=pod_grace_days,
            invoice_grace_days=invoice_grace_days,
        )
        items.append(item)
        stage_counts[item.stage] += 1
        for exc in item.exceptions:
            exception_counts[exc.exception_kind] += 1
            all_exceptions.append(exc)

    return PurchasingLoopReport(
        as_of=today,
        items=tuple(items),
        stage_counts=stage_counts,
        exception_counts=exception_counts,
        exceptions=tuple(all_exceptions),
        total=len(items) if total is None else total,
        has_more=has_more,
        events_status=events_status,
    )


def validate_guarded_schema(guarded_schema: str) -> str:
    """Ensure SQL queries only target a reader-scoped guarded schema (``*_sql``, ``*_page``, ``*_person``)."""
    name = str(guarded_schema or "").strip()
    if not _SAFE_SCHEMA_RE.fullmatch(name):
        raise ValueError(f"Invalid SQL schema identifier: {guarded_schema!r}")
    if not (name.endswith("_sql") or name.endswith("_page") or name.endswith("_person")):
        raise ValueError(
            f"Refusing unguarded schema {name!r}: queries must target a reader-scoped "
            "guarded schema (*_sql, *_page, or *_person)"
        )
    return name


def _rows_as_dicts(cursor: Any) -> list[dict[str, Any]]:
    rows = cursor.fetchall()
    if not rows:
        return []
    if isinstance(rows[0], Mapping):
        return [dict(r) for r in rows]
    desc = getattr(cursor, "description", None) or ()
    cols = [d[0] for d in desc]
    return [dict(zip(cols, r)) for r in rows]


def _extract_graph_message_ref(email_row: Mapping[str, Any]) -> Optional[str]:
    """Extract Graph message_ref from a ``graph-mail://<mailbox>/<msg_id>@...`` handle."""
    handle = str(email_row.get("handle") or "").strip()
    if handle.startswith("graph-mail://"):
        parts = handle.split("/", 3)
        if len(parts) == 4:
            msg_ref = parts[3].split("@", 1)[0].strip()
            if msg_ref:
                return msg_ref
    return None


def _attach_supplier_emails(
    pg: Any,
    schema: str,
    po_rows: Sequence[dict[str, Any]],
) -> None:
    """Populate ``supplier_email`` on PO rows from the reader's guarded ``{schema}.suppliers``
    view (matched by ``supplier_handle`` first, then case-insensitive supplier name) so
    Draft Follow-Up prefills the real supplier contact without extra joins."""
    if not po_rows:
        return
    try:
        reg = pg.execute(f"SELECT to_regclass('{schema}.suppliers') IS NOT NULL").fetchone()
        if not reg or not (reg[0] if not isinstance(reg, Mapping) else next(iter(reg.values()))):
            return
    except Exception as exc:  # noqa: BLE001 - best-effort enrichment; fallback stays manual To
        LOG.warning("purchasing_loop: suppliers view check skipped (%s)", type(exc).__name__)
        return
    supp_handles = sorted({str(r.get("supplier_handle") or "").strip() for r in po_rows if r.get("supplier_handle")})
    supp_names = sorted({str(r.get("supplier") or "").strip().lower() for r in po_rows if r.get("supplier")})
    if not supp_handles and not supp_names:
        return
    try:
        rows = _rows_as_dicts(
            pg.execute(
                f"SELECT handle, name, email FROM {schema}.suppliers "
                "WHERE email IS NOT NULL AND btrim(email) <> '' "
                "AND (handle = ANY(%s) OR lower(btrim(name)) = ANY(%s))",
                (supp_handles or [""], supp_names or [""]),
            )
        )
    except Exception as exc:  # noqa: BLE001 - guarded view unavailable or denied
        LOG.warning("purchasing_loop: supplier email lookup skipped (%s)", type(exc).__name__)
        return
    by_handle: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for s in rows:
        email = _address(str(s.get("email") or ""))
        if not email:
            continue
        sh = str(s.get("handle") or "").strip()
        sn = str(s.get("name") or "").strip().lower()
        if sh and sh not in by_handle:
            by_handle[sh] = email
        if sn and sn not in by_name:
            by_name[sn] = email
    for po in po_rows:
        if _clean_text(po.get("supplier_email")):
            continue
        sh = str(po.get("supplier_handle") or "").strip()
        sn = str(po.get("supplier") or "").strip().lower()
        found = by_handle.get(sh) or by_name.get(sn)
        if found:
            po["supplier_email"] = found


def _attach_supplier_party(pg: Any, schema: str, po_rows: Sequence[dict[str, Any]]) -> None:
    """``supplier_party`` on each PO row: its supplier's handles in every system (``suppliers.
    party_handles``, joined by identity links), so an AP document or receipt filed under
    another system's copy of the supplier is still the same supplier's."""
    wanted = sorted({str(r.get("supplier_handle") or "").strip() for r in po_rows
                     if r.get("supplier_handle")})
    if not wanted:
        return
    got = {str(h): [str(x) for x in (p or ()) if x] for h, p in (
        (r.get("handle"), r.get("party_handles")) for r in _rows_as_dicts(pg.execute(
            f"SELECT handle, party_handles FROM {schema}.suppliers WHERE handle = ANY(%(h)s)",
            {"h": wanted})))}
    for r in po_rows:
        party = got.get(str(r.get("supplier_handle") or "").strip())
        if party:
            r["supplier_party"] = party


def load_purchasing_loop_from_pg(
    pg: Any,
    guarded_schema: str = "biz_sql",
    *,
    as_of: Optional[date] = None,
    include_closed_recent_days: int = 30,
    limit: int = 200,
    offset: int = 0,
    eta_grace_days: int = ETA_GRACE_DAYS,
    pod_grace_days: int = 3,
    invoice_grace_days: int = 5,
) -> PurchasingLoopReport:
    """Load the reader's POs (a page of them), every receipt and AP invoice of each and the
    steps its mail states, from the caller's guarded schema only (never raw ``biz`` /
    ``ontology``, never around the door). A BC pilot order is a real order (convention
    ``pilot``): listed and counted like any other, as ``open_purchase_orders`` counts it,
    and flagged on its row (``pilot``)."""
    schema = validate_guarded_schema(guarded_schema)
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if offset < 0:
        raise ValueError("offset must be >= 0")

    today = business_today() if as_of is None else as_of
    cutoff = today - timedelta(days=max(0, include_closed_recent_days))

    count_cur = pg.execute(
        f"SELECT count(*) AS total FROM {schema}.purchase_orders "
        "WHERE (status = 'open' OR (status = 'closed' AND order_date >= %s))",
        (cutoff,),
    )
    count_row = count_cur.fetchone()
    total_count = int(count_row["total"] if isinstance(count_row, Mapping) else count_row[0])

    # Select only columns needed for 6-stage evaluation (avoids unused col_class CASE checks).
    po_rows = _query_dicts_fallback(
        pg,
        f"SELECT handle, po_number, portal_po_number, supplier_po_number, supplier, supplier_handle, "
        f"order_date, requested_date, promised_date, status, source_systems, {bc_pilot_sql('purchase_orders')} AS pilot "
        f"FROM {schema}.purchase_orders "
        "WHERE (status = 'open' OR (status = 'closed' AND order_date >= %s)) "
        "ORDER BY requested_date NULLS LAST, order_date DESC NULLS LAST, handle "
        "LIMIT %s OFFSET %s",
        f"SELECT handle, po_number, supplier_po_number, supplier, supplier_handle, "
        f"order_date, requested_date, promised_date, status, source_systems, {bc_pilot_sql('purchase_orders')} AS pilot "
        f"FROM {schema}.purchase_orders "
        "WHERE (status = 'open' OR (status = 'closed' AND order_date >= %s)) "
        "ORDER BY requested_date NULLS LAST, order_date DESC NULLS LAST, handle "
        "LIMIT %s OFFSET %s",
        (cutoff, limit + 1, offset),
    )
    has_more = len(po_rows) > limit
    if has_more:
        po_rows = po_rows[:limit]

    if not po_rows:
        return build_purchasing_loop(
            purchase_orders=(),
            as_of=today,
            eta_grace_days=eta_grace_days,
            pod_grace_days=pod_grace_days,
            invoice_grace_days=invoice_grace_days,
            total=total_count,
            has_more=False,
        )

    _attach_supplier_emails(pg, schema, po_rows)
    po_handles = [str(r["handle"]) for r in po_rows if r.get("handle")]
    po_numbers = sorted(
        {
            str(v).strip()
            for r in po_rows
            for v in (r.get("po_number"), r.get("portal_po_number"), r.get("supplier_po_number"))
            if v and str(v).strip()
        }
    )
    # every receipt and AP invoice of these orders (no row cap: a cap dropped the right one);
    # the mail is read only as the steps its readings state (``read_events``), each quoting
    # its message: no mail is shown on a card because its subject carries a like number
    receipt_rows = _rows_as_dicts(pg.execute(row_reads.resolve_on(pg,
        f"SELECT handle, receipt_number, received_date, po_number, po_handle, supplier, "
        f"total_received_qty, {pilot_or_test_sql('receipts')} AS pilot FROM {schema}.receipts WHERE po_handle = ANY(%s) OR "
        "po_number = ANY(%s)"), (po_handles, po_numbers))) if po_handles else []
    invoice_rows = _rows_as_dicts(pg.execute(row_reads.resolve_on(pg,
        f"SELECT handle, supplier, document_number, document_type, document_date, "
        f"due_date, original_amount, original_amount_currency, amount_due, "
        f"amount_due_currency, paid, po_number, {pilot_or_test_sql('supplier_invoices')} AS pilot FROM {schema}.supplier_invoices WHERE "
        "po_number = ANY(%s)"), (po_numbers,))) if po_numbers else []
    event_rows, events_status = read_events(pg, schema, po_handles)
    return build_purchasing_loop(
        purchase_orders=po_rows,
        receipts=receipt_rows,
        supplier_invoices=invoice_rows,
        events=event_rows,
        events_status=events_status,
        as_of=today,
        eta_grace_days=eta_grace_days,
        pod_grace_days=pod_grace_days,
        invoice_grace_days=invoice_grace_days,
        total=total_count,
        has_more=has_more,
    )


LIFECYCLE_STATUSES: tuple[str, ...] = ("open", "unknown")   # issued and not settled, or a
# status no record decides (a Sage order not complete): both are still someone's to follow


def read_events(pg: Any, schema: str, po_handles: Sequence[str]
                ) -> tuple[list[dict[str, Any]], str]:
    """(the guarded view's event rows for these POs, status): ``ok``, or why none were read
    (the view is not built here yet): the caller shows it, never an empty timeline as if the
    mail said nothing."""
    from operating import purchasing_events as pe
    schema = validate_guarded_schema(schema)
    if not po_handles:
        return [], "ok"
    row = pg.execute(f"SELECT to_regclass('{schema}.{pe.VIEW}') IS NOT NULL AS there").fetchone()
    there = (row.get("there") if isinstance(row, Mapping) else row[0]) if row else False
    if not there:
        return [], "not_built: the steps read from mail are not built on this server yet"
    return _rows_as_dicts(pg.execute(pe.events_sql(schema), {"po": list(po_handles)})), "ok"


def _system_of_handle(handle: str, source_systems: Any = None) -> set[str]:
    out = {s.strip().lower() for s in str(source_systems or "").split(",") if s.strip()}
    h = str(handle or "").lower()
    for pat, name in (("bc://", "bc"), ("sage.", "sage"), ("generated_purchase_order", "filemaker"),
                      ("fm_", "filemaker"), ("app_purchase_order", "portal")):
        if pat in h:
            out.add(name)
    return out


def _matches_po_identity(row: Mapping[str, Any], *, handle: Optional[str] = None,
                         supplier: Optional[str] = None, system: Optional[str] = None) -> bool:
    h = str(row.get("handle") or row.get("po_handle") or "").strip()
    if handle and h != handle.strip():
        return False
    if supplier:
        sup, want = str(row.get("supplier") or "").strip().lower(), supplier.strip().lower()
        if not sup or (want not in sup and sup not in want):
            return False
    if system:
        want_sys = {s.strip().lower() for s in system.split(",") if s.strip()}
        if want_sys and not (_system_of_handle(h, row.get("source_systems")) & want_sys):
            return False
    return True


def _query_dicts_fallback(
    pg: Any,
    primary_sql: str,
    fallback_sql: str,
    params: Any = None,
) -> list[dict[str, Any]]:
    """Execute ``primary_sql`` and fall back to ``fallback_sql`` only on PostgreSQL
    ``UndefinedColumn`` (SQLSTATE 42703) so pre-27C schemas/fixtures still work."""
    if not hasattr(pg, "transaction"):
        cur = pg.execute(row_reads.resolve_on(pg, primary_sql), *(() if params is None else (params,)))
        return _rows_as_dicts(cur)
    try:
        with pg.transaction():
            cur = pg.execute(row_reads.resolve_on(pg, primary_sql), *(() if params is None else (params,)))
            return _rows_as_dicts(cur)
    except Exception as exc:
        if getattr(exc, "sqlstate", None) != "42703":
            raise
        with pg.transaction():
            cur = pg.execute(row_reads.resolve_on(pg, fallback_sql), *(() if params is None else (params,)))
            return _rows_as_dicts(cur)


def load_lifecycle_from_pg(
    pg: Any, guarded_schema: str = "biz_sql", *, as_of: Optional[date] = None,
    po_number: Optional[str] = None, handle: Optional[str] = None,
    supplier: Optional[str] = None, system: Optional[str] = None,
    include_pilot: bool = True,
) -> PurchasingLoopReport:
    """Lifecycle read through the reader's guarded schema; optional ``handle``/``supplier``/``system``
    narrow strictly to one canonical PO (fail closed)."""
    schema = validate_guarded_schema(guarded_schema)
    return _load_lifecycle(pg, schema, lambda handles: read_events(pg, schema, handles),
                           as_of=as_of, po_number=po_number, handle=handle,
                           supplier=supplier, system=system, include_pilot=include_pilot)


LIFECYCLE_GROUPS: tuple[str, ...] = (
    "past_eta", "awaiting_ack", "delivered_no_receipt", "invoice_no_receipt")


def lifecycle_groups(item: PurchasingLoopItem, as_of: date) -> list[str]:
    """The "my POs" groups one PO is in (the one definition each group has):

    * ``past_eta``: the supplier's date (found in mail, or the record's promised date) has
      passed and nothing says it was delivered or received;
    * ``awaiting_ack``: issued, and nothing from the supplier yet (no acknowledgement, date,
      shipment, delivery or receipt);
    * ``delivered_no_receipt``: delivered per the mail, no receipt posted;
    * ``invoice_no_receipt``: an invoice (AP or the mail) and no receipt posted."""
    st = {s.step: s.state for s in item.lifecycle}
    received = st.get("received") == "recorded"
    delivered = st.get("delivered") == "found"
    out: list[str] = []
    if item.eta_date is not None and item.eta_date < as_of and not received and not delivered:
        out.append("past_eta")
    if item.status != "draft" and all(st.get(k) == "missing" for k in (
            "acknowledged", "eta", "shipped", "delivered", "received")):
        out.append("awaiting_ack")
    if delivered and not received:
        out.append("delivered_no_receipt")
    if st.get("invoiced") in ("recorded", "found") and not received:
        out.append("invoice_no_receipt")
    return out


SYSTEM_SCHEMA = "biz"


def load_lifecycle_all(pg: Any, *, as_of: Optional[date] = None) -> PurchasingLoopReport:
    """Every PO still to follow, read as the SYSTEM (the store's own business tables and every
    captured copy of each PO's mail: ``purchasing_events.events_all_sql``), by the same
    evaluation a reader's lifecycle uses (``_load_lifecycle``). For the Assist matters cycle
    only (``operating.assist_record_checks``), which opens each PO's work for the person it
    belongs to; what it makes reaches a reader only through the door on every handle it
    cites. Never a reader's read: those go through ``load_lifecycle_from_pg``."""
    from operating import purchasing_events as pe

    def events(handles: Sequence[str]) -> tuple[list[dict[str, Any]], str]:
        if not handles:
            return [], "ok"
        row = pg.execute(f"SELECT to_regclass('{pe.SCHEMA}.{pe.TABLE}') IS NOT NULL").fetchone()
        there = (next(iter(row.values())) if isinstance(row, Mapping) else row[0]) if row else False
        if not there:
            return [], "not_built: the steps read from mail are not built on this server yet"
        return _rows_as_dicts(pg.execute(pe.events_all_sql(), {"po": list(handles)})), "ok"

    return _load_lifecycle(pg, SYSTEM_SCHEMA, events, as_of=as_of, po_number=None, include_pilot=False)


def _load_lifecycle(
    pg: Any,
    schema: str,
    events_of: Callable[[Sequence[str]], tuple[list[dict[str, Any]], str]],
    *,
    as_of: Optional[date],
    po_number: Optional[str],
    handle: Optional[str] = None,
    supplier: Optional[str] = None,
    system: Optional[str] = None,
    include_pilot: bool = True,
) -> PurchasingLoopReport:
    """The one lifecycle read over ``schema`` (validated by the caller), its events from
    ``events_of(po handles)``: the POs, their receipts, AP invoices and mail steps."""
    from operating.purchasing_events import digits
    today = business_today() if as_of is None else as_of
    cols = ("handle, po_number, portal_po_number, supplier_po_number, supplier, supplier_handle, "
            f"order_date, requested_date, promised_date, status, source_systems, {bc_pilot_sql('purchase_orders')} AS pilot")
    legacy_cols = ("handle, po_number, supplier_po_number, supplier, supplier_handle, order_date, "
                   f"requested_date, promised_date, status, source_systems, {bc_pilot_sql('purchase_orders')} AS pilot")
    pilot_clause = "" if include_pilot else f" AND NOT {bc_pilot_sql('purchase_orders')}"
    if handle:
        po_rows = _query_dicts_fallback(
            pg,
            f"SELECT {cols} FROM {schema}.purchase_orders WHERE handle = %(h)s{pilot_clause}",
            f"SELECT {legacy_cols} FROM {schema}.purchase_orders WHERE handle = %(h)s{pilot_clause}",
            {"h": handle.strip()},
        )
        po_rows = [r for r in po_rows if _matches_po_identity(
            r, handle=handle, supplier=supplier, system=system)]
    elif po_number is not None:
        want = digits(po_number)
        if len(want) < 1:
            return build_purchasing_loop(purchase_orders=(), as_of=today, total=0)
        # equality on the spellings the systems write a number in (as typed, bare digits,
        # "PO" + digits: every shape the records hold but the FileMaker "PO2-FM106" ones,
        # which match as typed), then the digits rule here: a pattern over the guarded view
        # is evaluated after its door on every row (14 s live, 12-02), equality is not
        typed = str(po_number).strip()
        spelled = sorted({typed, typed.upper(), want, f"PO{want}"})
        matched = _query_dicts_fallback(
            pg,
            f"SELECT {cols} FROM {schema}.purchase_orders WHERE (po_number = ANY(%(n)s) OR "
            f"portal_po_number = ANY(%(n)s) OR supplier_po_number = ANY(%(n)s)){pilot_clause} "
            "ORDER BY order_date DESC NULLS LAST, handle",
            f"SELECT {legacy_cols} FROM {schema}.purchase_orders WHERE (po_number = ANY(%(n)s) OR "
            f"supplier_po_number = ANY(%(n)s)){pilot_clause} ORDER BY order_date DESC "
            "NULLS LAST, handle",
            {"n": spelled},
        )
        po_rows = [
            r for r in matched
            if (want in (digits(r.get("po_number")), digits(r.get("portal_po_number")),
                         digits(r.get("supplier_po_number")))
                or typed.upper() in (str(r.get("po_number") or "").upper(),
                                     str(r.get("portal_po_number") or "").upper(),
                                     str(r.get("supplier_po_number") or "").upper()))
            and _matches_po_identity(r, supplier=supplier, system=system)
        ]
    else:
        po_rows = _query_dicts_fallback(
            pg,
            f"SELECT {cols} FROM {schema}.purchase_orders WHERE status = ANY(%(s)s){pilot_clause} "
            "ORDER BY order_date DESC NULLS LAST, handle",
            f"SELECT {legacy_cols} FROM {schema}.purchase_orders WHERE status = ANY(%(s)s){pilot_clause} "
            "ORDER BY order_date DESC NULLS LAST, handle",
            {"s": list(LIFECYCLE_STATUSES)},
        )
        if supplier or system:
            po_rows = [r for r in po_rows if _matches_po_identity(
                r, supplier=supplier, system=system)]
    _attach_supplier_emails(pg, schema, po_rows)
    _attach_supplier_party(pg, schema, po_rows)
    handles = [str(r["handle"]) for r in po_rows if r.get("handle")]
    numbers = sorted({str(v).strip() for r in po_rows
                      for v in (r.get("po_number"), r.get("portal_po_number"),
                                r.get("supplier_po_number")) if v})
    digit_keys = sorted({d for n in numbers if (d := po_number_digits(n))})
    events, status = events_of(handles)
    mailed = sorted({str(e.get("invoice_number") or "").strip() for e in events
                     if e.get("kind") == "invoiced" and str(e.get("invoice_number") or "").strip()})
    # equality reads only (the number columns' indexes; a pattern over the guarded view read
    # every row, 15 s: 12-02 live): the numbers as written, their bare digits (Sage writes
    # "5433" for the Portal's "PO5433") and the invoice numbers the mail states
    spelled = sorted(set(numbers) | set(digit_keys))
    receipts = _rows_as_dicts(pg.execute(
        f"SELECT handle, receipt_number, received_date, po_number, po_handle, supplier, "
        f"total_received_qty, {pilot_or_test_sql('receipts')} AS pilot FROM {schema}.receipts WHERE po_handle = ANY(%(h)s) OR "
        "po_number = ANY(%(n)s)", {"h": handles, "n": spelled})) if handles else []
    invoices = _rows_as_dicts(pg.execute(
        f"SELECT handle, supplier, supplier_handle, document_number, document_type, "
        f"document_date, due_date, original_amount, original_amount_currency, "
        f"amount_due, amount_due_currency, paid, po_number, {pilot_or_test_sql('supplier_invoices')} AS pilot FROM {schema}.supplier_invoices "
        "WHERE po_number = ANY(%(n)s) OR document_number = ANY(%(m)s)",
        {"n": spelled, "m": mailed})) if spelled or mailed else []
    return build_purchasing_loop(
        purchase_orders=po_rows, receipts=receipts, supplier_invoices=invoices,
        events=events, as_of=today, total=len(po_rows), events_status=status)
