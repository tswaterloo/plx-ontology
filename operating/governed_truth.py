"""Unified governed data truth, cross-system record identity, and recommendation gate.

One shared pure module used across Home, Needs you, Alerts, Insights, Ask, Assist, and the
daily per-surface truth check so every surface enforces the exact same business definitions:

1. **One governed definition per business fact** (delegated directly to ``operating.measures``
   so there is never a second copy of a predicate or ``measure_exclusions`` rule):
   - ``late_po`` (``late_purchase_orders``: ``verdict = 'late'``; a BC pilot order is left
     out, as its ``bc_pilot`` parameter says),
   - ``open_order`` (``open_orders``: open, live, not quote, not copy_of_record, not FileMaker
     order-entry form),
   - ``late_order`` (``late_orders``: open, ``days_late > 0``, live, not quote, not FileMaker
     order-entry form),
   - ``overdue_invoice`` (``receivables_overdue_net``, each customer's overdue open invoices, for AR,
     ``payables_overdue`` for AP),
   - ``received`` (deterministic purchase-order receipt / delivery predicate),
   - ``waiting_on_someone`` (non-automated, non-bulk, unreplied, addressed message/thread).
2. **Canonical cross-system record identity** (``RecordIdentity``): every record carries
   ``(record_type, source_system, party, number, canonical_id)`` so two distinct records that
   share a bare number across ERP systems never collapse into one identity or link.
3. **Strict recommendations gate** (``has_fact_source_and_next_step``): any recommendation or
   suggestion card lacking a concrete backing fact, a real source, AND a concrete next step is
   hidden (never rendered to a user).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Collection, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote

from operating import canonical_truth as ct
from operating import measures as measures_mod

# Canonical mapping from business-fact names to the governed measure id in operating/measures.json.
FACT_TO_MEASURE: dict[str, str] = {
    "late_po": "late_purchase_orders",
    "late_purchase_orders": "late_purchase_orders",
    "open_order": "open_orders",
    "open_orders": "open_orders",
    "late_order": "late_orders",
    "late_orders": "late_orders",
    "overdue_invoice": "receivables_overdue_net",
    "overdue_invoice_ar": "receivables_overdue_net",
    "overdue_invoice_ar_gross": "receivables_overdue_net",
    "overdue_invoice_ap": "payables_overdue",
    "receivables_overdue_net": "receivables_overdue_net",
    "receivables_overdue_gross": "receivables_overdue_net",
    "payables_overdue": "payables_overdue",
    "revenue": "revenue",
}

# Columns qualified when aliasing a measure's where_sql() expression onto a table alias.
_ALIAS_COLS: dict[str, tuple[str, ...]] = {
    "purchase_orders": ("verdict", "status", "pilot", "days_late", "source_systems"),
    "sales_orders": ("status", "days_late", "order_type", "of_record", "source_systems"),
    "customer_balances": ("days_overdue", "document_type", "amount_due"),
    "supplier_balances": ("days_overdue", "document_type", "amount_due"),
    "sales_invoices": ("pilot", "status", "invoice_date", "document_kind"),
    "sales_invoice_lines": ("pilot", "line_type", "margin_basis", "revenue", "margin", "document_kind"),
}

_ALIAS_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def governed_where(fact_or_measure: str, alias: str = "") -> str:
    """Return the single governed SQL WHERE predicate from ``operating.measures.where_sql``,
    optionally qualified to table alias ``alias`` (e.g. ``"r"`` or ``"p"``)."""
    mid = FACT_TO_MEASURE.get(fact_or_measure, fact_or_measure)
    entry = measures_mod.measures().get(mid)
    if entry is None:
        raise KeyError(f"unknown governed fact/measure {fact_or_measure!r}")
    if not alias:
        return measures_mod.where_sql(mid)
    if not _ALIAS_RE.match(alias):
        raise ValueError(f"invalid SQL alias: {alias!r}")
    sql = measures_mod.where_sql(mid, alias=alias)
    view = str(entry.get("view") or "")
    for col in _ALIAS_COLS.get(view, ()):
        # Qualify standalone column references not already prefixed by alias/dot or inside quotes.
        sql = re.sub(
            rf"(?<![\w.'\"]){re.escape(col)}(?![\w'\"])",
            f"{alias}.{col}",
            sql,
        )
    return sql


def late_po_where(alias: str = "") -> str:
    """Governed SQL predicate for a late purchase order (``late_purchase_orders``)."""
    return governed_where("late_purchase_orders", alias=alias)


def open_order_where(alias: str = "") -> str:
    """Governed SQL predicate for a live open sales order (``open_orders``)."""
    return governed_where("open_orders", alias=alias)


def late_order_where(alias: str = "") -> str:
    """Governed SQL predicate for a live late sales order (``late_orders``)."""
    return governed_where("late_orders", alias=alias)


def overdue_receivable_where(alias: str = "") -> str:
    """Governed SQL predicate for overdue customer receivables: one definition, each
    customer's overdue open invoices, gross (``receivables_overdue_net``)."""
    return governed_where("receivables_overdue_net", alias=alias)


def overdue_payable_where(alias: str = "") -> str:
    """Governed SQL predicate for overdue supplier invoices (``payables_overdue``)."""
    return governed_where("payables_overdue", alias=alias)


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).strip())
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def is_po_received(row: Mapping[str, Any]) -> bool:
    """One deterministic definition of whether a purchase order is already received/delivered.

    True when the governed status is ``closed``/``received``, the governed verdict is
    ``received`` or ``delivered_no_receipt``, or positive ordered quantity is fully received.
    """
    status = str(row.get("status") or "").strip().lower()
    verdict = str(row.get("verdict") or "").strip().lower()
    reason = str(row.get("verdict_reason") or "").strip().lower()
    if status in ("closed", "received") or verdict == "received":
        return True
    if reason == "delivered_no_receipt":
        return True
    ordered = _dec(row.get("ordered_quantity"))
    received = _dec(row.get("received_quantity"))
    if ordered is not None and received is not None and ordered > 0 and received >= ordered:
        return True
    return False


# the measure parameter that leaves out (or flags) each record class (``record_class``)
_CLASS_PARAMS = {"test": "test_records", "pilot": "bc_pilot"}


def row_class(row: Mapping[str, Any]) -> str:
    """A view row's ``record_class`` (``operating.test_records``); a row read from a table
    built before the column reads its flags the same way (test first, then pilot)."""
    got = str(row.get("record_class") or "").strip().lower()
    if got:
        return got
    if str(row.get("is_test") or "").strip().lower() == "true":
        return "test"
    return "pilot" if str(row.get("pilot") or "").strip().lower() == "true" else "real"


def _class_counted(row: Mapping[str, Any], measure: str) -> bool:
    """Whether ``measure`` counts ``row``'s record class by default: a class its parameter
    leaves out by default (``test_records``, or ``bc_pilot`` where off) is not counted; the
    measure decides, no guard of this module's own."""
    param = _CLASS_PARAMS.get(row_class(row))
    if param is None:
        return True
    params = measures_mod.parameters_of(measures_mod.measures()[measure])
    return all(p.get("default", False) for p in params if p.get("id") == param)


def is_po_governed_late(row: Mapping[str, Any]) -> bool:
    """True when a purchase-order row satisfies the governed ``late_purchase_orders`` definition
    (``verdict = 'late'``, not received/closed), its record class counted as the measure says
    (a BC pilot order and a test order are both left out)."""
    if not _class_counted(row, "late_purchase_orders"):
        return False
    if is_po_received(row):
        return False
    return str(row.get("verdict") or "").strip().lower() == "late"


def is_order_governed_open(row: Mapping[str, Any]) -> bool:
    """True when a sales-order row satisfies the governed ``open_orders`` definition."""
    if str(row.get("status") or "").strip().lower() != "open":
        return False
    if str(row.get("order_type") or "").strip().lower() == "quote":
        return False
    if row.get("of_record") is None:
        return False
    if not _class_counted(row, "open_orders"):
        return False
    open_state = str(row.get("open_state") or "live").strip().lower()
    if open_state != "live":
        return False
    if str(row.get("source_systems") or "").strip().lower() == "filemaker":
        return False
    return True


def is_order_governed_late(row: Mapping[str, Any]) -> bool:
    """True when a sales-order row satisfies the governed ``late_orders`` definition."""
    if not is_order_governed_open(row):
        return False
    days = _dec(row.get("days_late"))
    return days is not None and days > 0


def is_invoice_governed_overdue(row: Mapping[str, Any], *, payable: bool = False) -> bool:
    """True when a balance row satisfies the governed overdue-invoice definition: an open
    invoice past its due date, receivable or payable alike (a credit, receipt or prepayment
    is never overdue debt)."""
    days = _dec(row.get("days_overdue"))
    if days is None or days <= 0:
        return False
    doc_type = str(row.get("document_type") or "").strip().lower()
    return doc_type == "invoice"


def is_waiting_on_someone_mail(
    row: Mapping[str, Any],
    *,
    owner_emails: Collection[str] = (),
) -> bool:
    """True when a mail row represents a live non-automated thread waiting on the recipient."""
    if bool(row.get("excluded")) or bool(row.get("is_bulk")) or bool(row.get("bulk_sender")):
        return False
    if row.get("owner_replied_at") not in (None, ""):
        return False
    role = str(row.get("owner_role") or "").strip().lower()
    if role and role != "to":
        return False
    sender = str(row.get("sender") or "").strip().lower()
    if not sender or "@" not in sender:
        return False
    owners = {str(e).strip().lower() for e in owner_emails if e}
    if sender in owners:
        return False
    from operating.pg.alerts import is_automated_reply_alert
    if is_automated_reply_alert(
        row.get("why") or "",
        sender=sender,
        subject=row.get("subject") or "",
    ):
        return False
    return True


# ----------------------------------------------------------------- Cross-system record identity


_SYSTEM_LABELS: dict[str, str] = {
    "bc": "BC",
    "portal": "Portal",
    "sage": "Sage",
    "filemaker": "FileMaker",
    "mail": "Outlook",
    "teams": "Teams",
    "sharepoint": "SharePoint",
    "mc": "Mission Control",
    "planner": "Planner",
}


def _infer_system_from_handle(handle: str) -> str:
    h = str(handle or "").strip().lower()
    if not h:
        return ""
    if h.startswith("bc://") or ":bc." in h:
        return "bc"
    if h.startswith("portal://") or ":portal." in h:
        return "portal"
    if h.startswith("api://sage.") or ":sage." in h or ":gen." in h:
        return "sage"
    if h.startswith("api://"):
        return "portal"
    if h.startswith("filemaker://") or ":filemaker." in h or ":fm." in h:
        return "filemaker"
    if h.startswith("graph-mail://"):
        return "mail"
    if h.startswith(("teams-chat://", "teams-channel://")):
        return "teams"
    if h.startswith("sharepoint://"):
        return "sharepoint"
    if h.startswith(("mc://", "mission-control://")):
        return "mc"
    if h.startswith("planner-task://"):
        return "planner"
    return ct.normalize_erp(h)


def _norm_token(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


@dataclass(frozen=True)
class RecordIdentity:
    """Canonical cross-system identity of a business record — never a bare number alone."""
    record_type: str
    source_system: str
    party: str
    number: str
    canonical_id: str

    @property
    def identity_key(self) -> tuple[str, str, str, str]:
        """Collision-free identity tuple ``(type, canonical_id_or_system, party, number)``."""
        rtype = self.record_type.strip().lower()
        cid = self.canonical_id.strip().lower()
        if cid:
            return (rtype, f"id:{cid}", "", "")
        return (
            rtype,
            f"sys:{self.source_system.strip().lower()}",
            _norm_token(self.party),
            _norm_token(self.number),
        )

    @property
    def system_label(self) -> str:
        return _SYSTEM_LABELS.get(self.source_system.lower(), self.source_system or "")

    def disambiguated_label(self, *, always_qualify: bool = False) -> str:
        """Human label qualified with system and party so colliding numbers stay distinct."""
        base = self.number.strip() or self.canonical_id.strip() or self.record_type
        parts = [base]
        if always_qualify or (self.system_label and self.party):
            if self.system_label:
                parts.append(self.system_label)
            if self.party.strip():
                parts.append(self.party.strip())
        return " · ".join(parts)

    def canonical_url(self) -> str:
        """Canonical unambiguous app URL keyed by handle/object_id, never a bare number."""
        cid = self.canonical_id.strip()
        rtype = self.record_type.strip()
        if not cid:
            return ""
        if "://" in cid:
            kind_map = {
                "PurchaseOrder": "purchase_order",
                "purchase_order": "purchase_order",
                "SalesOrder": "sales_order",
                "sales_order": "sales_order",
                "Customer": "customer",
                "customer": "customer",
                "Supplier": "supplier",
                "supplier": "supplier",
            }
            kind = kind_map.get(rtype)
            if kind in ("purchase_order", "sales_order"):
                return f"/order?kind={kind}&h={quote(cid, safe='')}"
            if kind in ("customer", "supplier"):
                return f"/account?kind={kind}&h={quote(cid, safe='')}"
            return f"/source?handle={quote(cid, safe='')}"
        if ":" in cid:
            otype = rtype or cid.split(":", 1)[0]
            return f"/object/{quote(otype, safe='')}/{quote(cid, safe='')}"
        return ""

    def as_dict(self) -> dict[str, str]:
        return {
            "record_type": self.record_type,
            "source_system": self.source_system,
            "party": self.party,
            "number": self.number,
            "canonical_id": self.canonical_id,
        }


def canonical_record_identity(
    *,
    record_type: str,
    number: Any = "",
    party: Any = "",
    source_system: Any = "",
    canonical_id: Any = "",
    handle: Any = "",
    object_id: Any = "",
    source_systems: Any = None,
) -> RecordIdentity:
    """Build a ``RecordIdentity`` carrying system + party + canonical handle/object_id."""
    cid = str(canonical_id or handle or object_id or "").strip()
    sys_name = ct.normalize_erp(source_system) or ct.normalize_erp(source_systems)
    if not sys_name:
        sys_name = _infer_system_from_handle(str(handle or object_id or cid))
    return RecordIdentity(
        record_type=str(record_type or "Record").strip(),
        source_system=sys_name,
        party=str(party or "").strip(),
        number=str(number or "").strip(),
        canonical_id=cid,
    )


def same_record_identity(a: RecordIdentity, b: RecordIdentity) -> bool:
    """True only when ``a`` and ``b`` identify the same cross-system record — never merely
    because two records share a bare document number across different systems or parties."""
    if a.record_type.strip().lower() != b.record_type.strip().lower():
        return False
    if a.canonical_id and b.canonical_id:
        return a.canonical_id.strip().lower() == b.canonical_id.strip().lower()
    if a.source_system and b.source_system and a.source_system.lower() != b.source_system.lower():
        return False
    if a.party and b.party and _norm_token(a.party) != _norm_token(b.party):
        return False
    return bool(a.number and b.number and _norm_token(a.number) == _norm_token(b.number))


# ----------------------------------------------------------------- Strict recommendations gate


_GENERIC_EMPTY_FACT_RE = re.compile(
    r"^(?:check\s+it|review(?:\s+this)?|needs?\s+attention|pending|tbd|n/a|none|no\s+facts?|"
    r"see\s+details?|follow\s+up|open\s+item|alert)\.?$",
    re.IGNORECASE,
)
_GENERIC_EMPTY_STEP_RE = re.compile(
    r"^(?:nothing|none|n/a|tbd|no\s+action(?:\s+needed)?|noop|no-op|ignore|done)\.?$",
    re.IGNORECASE,
)
_GENERIC_NON_SOURCE_HREFS = frozenset({
    "", "/", "/home", "/assist", "/ask", "/insights", "/team", "/records", "/late", "/watching",
})


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _meaningful_text(value: Any, *, pattern: re.Pattern[str]) -> bool:
    text = str(value or "").strip()
    if len(text) < 4:
        return False
    if pattern.fullmatch(text):
        return False
    return True


def _has_real_source(card: Any) -> bool:
    """True when ``card`` carries at least one resolvable source handle, citation, or record ref."""
    for key in ("citations", "sources", "evidence", "records"):
        val = _get_field(card, key)
        if isinstance(val, (list, tuple, set)):
            for entry in val:
                if isinstance(entry, str) and entry.strip():
                    return True
                if isinstance(entry, Mapping) and (
                    str(entry.get("handle") or "").strip()
                    or str(entry.get("citation") or "").strip()
                    or str(entry.get("open_url") or "").strip()
                    or str(entry.get("external_url") or "").strip()
                    or str(entry.get("object_id") or "").strip()
                ):
                    return True
                if hasattr(entry, "handle") and str(getattr(entry, "handle") or "").strip():
                    return True
                if hasattr(entry, "open_url") and str(getattr(entry, "open_url") or "").strip():
                    return True
    # Check reasoning[].source (proactive_suggestions cards)
    reasoning = _get_field(card, "reasoning")
    if isinstance(reasoning, (list, tuple)):
        for r in reasoning:
            src = _get_field(r, "source")
            if src and (
                (isinstance(src, str) and src.strip())
                or str(_get_field(src, "handle") or "").strip()
                or str(_get_field(src, "open_url") or "").strip()
            ):
                return True
    # Check draft.facts[].citation
    draft = _get_field(card, "draft")
    if draft is not None:
        dfacts = _get_field(draft, "facts")
        if isinstance(dfacts, (list, tuple)):
            for f in dfacts:
                if str(_get_field(f, "citation") or "").strip():
                    return True
    # Check subject.object_id / top-level object_id / handle / source_handle / matter_id
    subject = _get_field(card, "subject")
    if subject is not None and (
        str(_get_field(subject, "object_id") or "").strip()
        or str(_get_field(subject, "handle") or "").strip()
        or str(_get_field(subject, "open_url") or "").strip()
    ):
        return True
    for key in ("handle", "source_handle", "object_id", "matter_id", "external_url"):
        val = str(_get_field(card, key) or "").strip()
        if val:
            return True
    # Check links / href / open_url pointing to a concrete item (not generic nav routes)
    links = _get_field(card, "links")
    if isinstance(links, (list, tuple)):
        for lnk in links:
            href = str(_get_field(lnk, "href") or _get_field(lnk, "url") or "").strip()
            if href and href.split("?", 1)[0] not in _GENERIC_NON_SOURCE_HREFS:
                return True
            if href and "?" in href:
                return True
    for key in ("open_url", "href"):
        href = str(_get_field(card, key) or "").strip()
        if href and (href.split("?", 1)[0] not in _GENERIC_NON_SOURCE_HREFS or "?" in href):
            return True
    return False


def _has_backing_fact(card: Any) -> bool:
    """True when ``card`` states a concrete backing fact, reason, evidence quote, or summary."""
    # Reasoning list (proactive_suggestions)
    reasoning = _get_field(card, "reasoning")
    if isinstance(reasoning, (list, tuple)):
        for r in reasoning:
            txt = r if isinstance(r, str) else _get_field(r, "text")
            if _meaningful_text(txt, pattern=_GENERIC_EMPTY_FACT_RE):
                return True
    # Structured facts list (HomeNeedItem, AutopilotPrepared)
    facts = _get_field(card, "facts")
    if isinstance(facts, (list, tuple)):
        for f in facts:
            txt = f if isinstance(f, str) else (_get_field(f, "text") or _get_field(f, "value"))
            if _meaningful_text(txt, pattern=_GENERIC_EMPTY_FACT_RE):
                return True
    # Single-field factual basis
    for key in ("fact", "summary", "why", "reason", "line", "message", "quote", "headline", "detail"):
        val = _get_field(card, key)
        if _meaningful_text(val, pattern=_GENERIC_EMPTY_FACT_RE):
            return True
    # Draft cited facts
    draft = _get_field(card, "draft")
    if draft is not None:
        for f in (_get_field(draft, "facts") or ()):
            if _meaningful_text(_get_field(f, "value"), pattern=_GENERIC_EMPTY_FACT_RE):
                return True
    return False


def _has_concrete_next_step(card: Any) -> bool:
    """True when ``card`` carries a concrete actionable next step, draft, or decision option."""
    next_act = str(_get_field(card, "next_act") or "").strip().lower()
    if next_act == "nothing":
        # Explicitly marked no action needed unless a draft/option/ask overrides it.
        has_override = bool(
            _meaningful_text(_get_field(card, "body"), pattern=_GENERIC_EMPTY_STEP_RE)
            or _meaningful_text(_get_field(card, "ask"), pattern=_GENERIC_EMPTY_STEP_RE)
            or (_get_field(card, "options") or ())
            or (_get_field(card, "decisions") or ())
        )
        if not has_override:
            return False
    action = _get_field(card, "action")
    if isinstance(action, Mapping):
        if _meaningful_text(action.get("text"), pattern=_GENERIC_EMPTY_STEP_RE):
            return True
    elif hasattr(action, "text"):
        if _meaningful_text(getattr(action, "text"), pattern=_GENERIC_EMPTY_STEP_RE):
            return True
    for key in ("next_step", "recommendation", "ask", "body", "action_label"):
        val = _get_field(card, key)
        if _meaningful_text(val, pattern=_GENERIC_EMPTY_STEP_RE):
            return True
    # Draft body
    draft = _get_field(card, "draft")
    if draft is not None and _meaningful_text(_get_field(draft, "body"), pattern=_GENERIC_EMPTY_STEP_RE):
        return True
    # Decision options / choices / todos / jobs
    for key in ("options", "choices", "decisions", "todos", "jobs"):
        seq = _get_field(card, key)
        if isinstance(seq, (list, tuple)) and len(seq) > 0:
            for item in seq:
                if isinstance(item, str) and _meaningful_text(item, pattern=_GENERIC_EMPTY_STEP_RE):
                    return True
                if isinstance(item, Mapping) or hasattr(item, "label") or hasattr(item, "what"):
                    label = (
                        _get_field(item, "label")
                        or _get_field(item, "reply")
                        or _get_field(item, "what")
                        or _get_field(item, "question")
                        or _get_field(item, "title")
                    )
                    if _meaningful_text(label, pattern=_GENERIC_EMPTY_STEP_RE):
                        return True
    return False


@dataclass(frozen=True)
class RecommendationVerdict:
    """Result of evaluating one recommendation card against the fact+source+next-step gate."""
    ok: bool
    missing: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "missing": list(self.missing)}


def check_recommendation(card: Any) -> RecommendationVerdict:
    """Evaluate ``card`` for all three mandatory fields: backing fact, real source, next step."""
    if card is None:
        return RecommendationVerdict(ok=False, missing=("fact", "source", "next_step"))
    missing: list[str] = []
    if not _has_backing_fact(card):
        missing.append("fact")
    if not _has_real_source(card):
        missing.append("source")
    if not _has_concrete_next_step(card):
        missing.append("next_step")
    return RecommendationVerdict(ok=not missing, missing=tuple(missing))


def has_fact_source_and_next_step(card: Any) -> bool:
    """True only when ``card`` carries a concrete fact, a real source, AND a concrete next step."""
    return check_recommendation(card).ok


def filter_recommendations(cards: Iterable[Any]) -> tuple[list[Any], int]:
    """Keep only recommendations passing ``has_fact_source_and_next_step``; return ``(kept, hidden_count)``."""
    kept: list[Any] = []
    hidden = 0
    for card in cards:
        if has_fact_source_and_next_step(card):
            kept.append(card)
        else:
            hidden += 1
    return kept, hidden
