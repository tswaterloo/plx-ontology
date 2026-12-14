"""A record page's core read: the record's own card, served before anything else.

The page's quick read walks the record's links, timeline and documents and checks a
customer's orders (tens of seconds cold, under load); its core read is the record's card
alone (one ``plx.object``), so the page shows the record's details at once while the
rest streams in. It is read as the reader, with the same resolution and visibility as the
page (``page_oid``: one the reader cannot see is not found), and kept per reader under
the page's own key (``page_key``: the reader's policy, the generation and the markings),
so no reader is ever served another's copy.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import html
import json
import re
from typing import Any, Iterable, Mapping, Optional

from . import models as m
from .errors import UserFacing

# ---- shared reader-facing text hygiene -----------------------------------------------------
# Deterministic cleanup applied at the API formatting boundary so raw HTML, reply headers,
# Teams JSON sender blobs, meeting join boilerplate, GUIDs, internal snake_case slugs,
# doubled prefixes, binary float noise, and em dashes never reach the screen.

_GUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
_BARE_GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
_AMAZON_RELAY_RE = re.compile(r"^[^@\s]+\+[^@\s]+@marketplace\.amazon\.[a-z.]+$", re.IGNORECASE)
_GOOGLE_GROUP_CAL_RE = re.compile(r"^[^@\s]+@group\.calendar\.google\.com$", re.IGNORECASE)
_XML_ESCAPE_RE = re.compile(r"(?:_x[0-9A-Fa-f]{4}_)+")
_STYLE_SCRIPT_RE = re.compile(r"<(?:style|script)\b[^>]*>.*?</(?:style|script)>", re.IGNORECASE | re.S)
_TEAMS_AT_RE = re.compile(r"<at\b[^>]*>(.*?)</at>", re.IGNORECASE | re.S)
_TEAMS_ATTACH_RE = re.compile(r"<attachment\b[^>]*/?>(?:</attachment>)?", re.IGNORECASE)
_CID_TAG_RE = re.compile(r"\[?\s*cid:[^\s\]<>]+\s*\]?", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9:-]*(?:\s+[^<>]{0,400})?/?>")
_ZENDESK_REPLY_RE = re.compile(r"##-\s*Please type your reply above this line\s*-##\s*", re.IGNORECASE)
_CAUTION_BANNER_RE = re.compile(
    r"(?:\[?\s*EXTERNAL(?:\s+EMAIL)?\s*\]?\s*:?\s*|"
    r"CAUTION:\s*This email originated from outside[^.\n]*\.?\s*|"
    r"Do not click links or open attachments unless you recognize the sender[^.\n]*\.?\s*)",
    re.IGNORECASE,
)
_REPLY_HEADER_RE = re.compile(
    r"(?:^|\s)(?:-{2,}\s*Original Message\s*-{2,}|_{8,}|"
    r"From:\s+[^\n]{2,120}\s+(?:Sent|Date):\s+[^\n]{2,120}(?:\s+To:\s+[^\n]{2,200})?"
    r"(?:\s+Subject:\s+[^\n]{0,200})?|"
    r"On\s+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun|[A-Z][a-z]{2,8}\s+\d{1,2})[^\n]{4,90}\s+wrote:\s*).*$",
    re.IGNORECASE | re.S,
)
_MEETING_BOILER_RE = re.compile(
    r"(?:_{6,}\s*)?"
    r"(?:Microsoft Teams(?:\s+Need help\?)?\s*(?:meeting)?\s*Join(?:\s+on your computer|\s+the meeting now)?\s*:?.*|"
    r"Join with Google Meet\b.*|"
    r"You have been invited by\s+.+?\s+to attend an event named\b.*|"
    r"Join Zoom Meeting\b.*|"
    r"Microsoft Viva Insights has scheduled\b.*|"
    r"Meeting ID:\s*[\d\s]+(?:Passcode:\s*\S+)?.*|"
    r"Dial-in\s+numbers?\b.*|"
    r"Get Outlook for (?:iOS|Android).*)",
    re.IGNORECASE | re.S,
)
_GITHUB_FOOTER_RE = re.compile(
    r"(?:\s*(?:-|\u2014|--)\s*)?Reply to this email directly,\s*view it on GitHub,\s*or unsubscribe.*$",
    re.IGNORECASE | re.S,
)
_BROWSER_VIEW_RE = re.compile(
    r"\bView (?:this email in your browser|as a webpage)\b\.?\s*", re.IGNORECASE
)
_LONG_URL_RE = re.compile(r"https?://\S{55,}", re.IGNORECASE)
_TEAMS_JOIN_URL_RE = re.compile(r"https?://teams\.microsoft\.com/\S+", re.IGNORECASE)
_MEET_URL_RE = re.compile(r"https?://meet\.google\.com/\S+", re.IGNORECASE)
_ZOOM_URL_RE = re.compile(r"https?://[\w.-]*zoom\.us/\S+", re.IGNORECASE)
_SYNCED_INVITE_RE = re.compile(
    r"^Synced invitation:\s*(.+?)(?:\s*@\s*\([A-Z]{2,5}\))?(?:\s*\([^()\s]+@[^()\s]+\))?\s*$",
    re.IGNORECASE,
)
_NOT_JUNK_GUID_RE = re.compile(
    r"Not junk:\s*[0-9a-f-]{36}\|[^|\s]+\|\((.*)\)?", re.IGNORECASE
)
_STACKED_PREFIX_RE = re.compile(
    r"^(?:(?:re|fw|fwd)\s*:\s*){2,}", re.IGNORECASE
)
_BARE_REPLY_PREFIX_RE = re.compile(r"^(?:re|fw|fwd)\s*:\s*$", re.IGNORECASE)
_EMPTY_QUOTED_PREFIX_RE = re.compile(r'wrote\s+"(?:re|fw|fwd)\s*:\s*"', re.IGNORECASE)
_DOUBLE_APPROVAL_RE = re.compile(
    r"^(?:Approval (?:requested|to decide):\s*)+Approval requested for\b", re.IGNORECASE
)
_DOUBLE_PO_RE = re.compile(r"\bPO\s+(PO[-#]?\s*[A-Za-z0-9])", re.IGNORECASE)
_DOUBLE_SO_RE = re.compile(r"\bSO\s+(SO[-#]?\s*[A-Za-z0-9])", re.IGNORECASE)
_RAW_OID_RE = re.compile(
    r"\b(?:PurchaseOrder|SalesOrder|Email|TeamsMessage|Customer|Supplier|MCApproval|MCTask|"
    r"PlannerTask|Batch|Lot|Product|Shipment|Receipt|SalesInvoice|SupplierInvoice|"
    r"CalendarEvent|CertificateOfAnalysis):(?:[a-z][a-z0-9_.]*):(?:\{[^}\s]{1,120}\}|[^\s,.;)]+)"
)
_RAW_URI_RE = re.compile(
    r"\b(?:graph-mail|teams-chat|teams-channel|sharepoint|sharepoint-list|api|bc|mc|original|"
    r"fm|repo)://[^\s,;)>\]]+"
)
_CAMEL_COUNT_RE = re.compile(
    r"\b(\d+)\s+(PurchaseOrder|SalesOrder|AssemblyOrder|SalesInvoice|SupplierInvoice|"
    r"PurchaseInvoice|Customer|Supplier|Batch|Lot|Product|Shipment|Receipt)\b"
)
_PLAIN_AMOUNT_CUR_RE = re.compile(
    r"(?<![\w,.])(\d{4,}\.\d{2})\s+(CAD|USD|EUR|GBP)\b"
)
_HYPHEN_RUN_RE = re.compile(r"[-_]{4,}")
_TRAILING_DANGLING_ON_RE = re.compile(r"\b(Mission Control question|question)\s+on\s*$", re.IGNORECASE)
_EMPTY_PARENS_RE = re.compile(r"\s*\(\s*\)")
_DOUBLE_SEP_RE = re.compile(r"(?:\s*·\s*){2,}")
_DOUBLE_COMMA_RE = re.compile(r"(?:,\s*){2,}")
_NONE_LITERALS = frozenset({"none", "null", "n/a", "undefined"})

_ENUM_LABELS: dict[str, dict[str, str]] = {
    "item_type": {
        "raw_material": "Raw material",
        "final_product": "Finished good",
        "packaging": "Packaging",
        "distribution": "Distribution",
        "bulk": "Bulk",
        "inventory": "Inventory",
    },
    "boolean": {
        "true": "Yes",
        "false": "No",
        "yes": "Yes",
        "no": "No",
        "1": "Yes",
        "0": "No",
    },
    "status": {
        "consumed": "Consumed", "expired": "Expired",
        "stated": "Stated", "negative": "Negative (as stated)",
        "mixed_units": "Mixed units", "not_stated": "Not stated",
        "open": "Open",
        "closed": "Closed",
        "draft": "Draft",
        "unknown": "Unknown",
        "active": "Active",
        "inactive": "Inactive",
        "cancelled": "Cancelled",
        "canceled": "Cancelled",
        "completed": "Completed",
        "released": "Released",
        "allocated": "Allocated",
        "committed": "Committed",
        "generated": "Generated",
        "realized": "Realized",
        "on-hold": "On hold",
        "on_hold": "On hold",
        "lead": "Lead",
        "pending": "Pending",
        "approved": "Approved",
        "rejected": "Rejected",
        "passed": "Passed",
        "failed": "Failed",
        "partial": "Partial",
        "none": "None",
    },
    "verdict": {
        "late": "Late",
        "late (not counted)": "Late (not counted)",
        "neither": "Neither",
        "on_time": "On time",
        "unknown": "Unknown",
    },
    "quote_kind": {
        "forwarder": "Forwarder",
        "supplier": "Supplier",
        "customer": "Customer",
        "freight": "Freight",
    },
    "aging_bucket_cell": {
        "current": "Not yet due",
        "not_due": "Not yet due",
        "0": "Not yet due",
        "1-30": "1-30 days",
        "31-60": "31-60 days",
        "61-90": "61-90 days",
        "over 90": "Over 90 days",
        "90+": "Over 90 days",
    },
    "document_type": {
        "invoice": "Invoice",
        "payment": "Payment",
        "prepayment": "Prepayment",
        "credit note": "Credit note",
        "credit_note": "Credit note",
        "debit note": "Debit note",
        "debit_note": "Debit note",
        "interest": "Interest",
    },
    "payee_class": {
        "tax_payroll": "Tax and payroll",
        "expense": "Expense",
        "trade": "Trade",
        "capital": "Capital",
        "finance": "Finance",
        "other": "Other",
        "unknown": "Unknown",
    },
    "routing_basis": {
        "owner_open": "all departments (owner)",
        "directory_department": "your department",
        "department": "your department",
        "role_map": "your role",
        "role": "your role",
        "all": "all departments",
        "unknown": "default",
    },
    "aging_bucket": {
        "current": "not yet due",
        "not_due": "not yet due",
        "0": "not yet due",
        "1-30": "1-30 days",
        "31-60": "31-60 days",
        "61-90": "61-90 days",
        "over 90": "over 90 days",
        "90+": "over 90 days",
    },
    "object_type": {
        "purchaseorder": "Purchase order",
        "salesorder": "Sales order",
        "assemblyorder": "Assembly order",
        "salesinvoice": "Sales invoice",
        "supplierinvoice": "Supplier invoice",
        "purchaseinvoice": "Purchase invoice",
        "salescreditmemo": "Credit note",
        "purchasecreditmemo": "Purchase credit note",
        "calendarevent": "Meeting",
        "teamsmessage": "Teams message",
        "certificateofanalysis": "Certificate of analysis",
        "mcapproval": "Mission Control approval",
        "mctask": "Mission Control task",
        "plannertask": "Planner task",
    },
}

_ALERT_CODE_LABELS: dict[str, str] = {
    "po_late": "Late purchase order",
    "po_due": "Purchase order due soon",
    "po_undated": "Purchase order missing due date",
    "unconfirmed_po": "Unconfirmed purchase order",
    "vendor_no_reply": "Vendor not replying",
    "eta_slipped": "Delivery date slipped",
    "customer_order_late": "Late customer order",
    "customer_order_at_risk": "Customer order at risk",
    "customer_order_open_long": "Customer order open longer than usual",
    "customer_order_slower_than_usual": "Customer order slower than usual",
    "customer_demand_drop": "Customer demand drop",
    "customer_price_drop": "Customer price drop",
    "price_below_cost": "Price below cost",
    "price_below_typical": "Price below typical",
    "negative_margin": "Negative margin",
    "open_quote_aging": "Aging open quote",
    "quote_accepted_no_order": "Accepted quote without order",
    "lot_on_hold": "Batch on quality hold",
    "lot_near_expiry": "Lot nearing expiry",
    "quality_hold_aging": "Aging quality hold",
    "qc_hold": "Quality hold",
    "batch_hold": "Batch hold",
    "order_hold": "Order hold",
    "needs_my_reply": "Needs your reply",
    "reply_owed": "Reply owed",
    "quantity_mismatch": "Quantity mismatch",
    "certificate_expiring": "Certificate expiring",
    "overdue_receivable": "Overdue receivable",
    "unit_cost_jump": "Unit cost jump",
    "stock_out_risk": "Stock-out risk",
    "reorder_soon": "Reorder soon",
}

_CAMEL_NOUNS: dict[str, tuple[str, str]] = {
    "PurchaseOrder": ("purchase order", "purchase orders"),
    "SalesOrder": ("sales order", "sales orders"),
    "AssemblyOrder": ("assembly order", "assembly orders"),
    "SalesInvoice": ("sales invoice", "sales invoices"),
    "SupplierInvoice": ("supplier invoice", "supplier invoices"),
    "PurchaseInvoice": ("purchase invoice", "purchase invoices"),
    "Customer": ("customer", "customers"),
    "Supplier": ("supplier", "suppliers"),
    "Batch": ("batch", "batches"),
    "Lot": ("lot", "lots"),
    "Product": ("product", "products"),
    "Shipment": ("shipment", "shipments"),
    "Receipt": ("receipt", "receipts"),
}

_SYSTEM_WORDS_INLINE = re.compile(
    r"\b(bc|fm|portal|sage)\s+says\b", re.IGNORECASE
)
_SYSTEM_NAMES = {"bc": "BC", "fm": "FileMaker", "portal": "Portal", "sage": "Sage"}


def _unescape_xml(match: re.Match) -> str:
    units = re.findall(r"_x([0-9A-Fa-f]{4})_", match.group(0))
    return b"".join(int(u, 16).to_bytes(2, "big") for u in units).decode(
        "utf-16-be", errors="replace"
    )


def clip_words(text: str, max_len: int) -> str:
    """Truncate ``text`` at a word boundary without leaving dangling punctuation."""
    if max_len <= 0 or len(text) <= max_len:
        return text
    cut = text[:max_len].rstrip()
    if max_len < len(text) and not text[max_len].isspace():
        space = cut.rfind(" ")
        if space >= max_len // 2:
            cut = cut[:space]
    cut = cut.rstrip(" ,;:-/(·")
    return f"{cut}..." if cut else text[:max_len].rstrip()


def fix_po_prefix(word: str, number: Any) -> str:
    """``fix_po_prefix('PO', 'PO100587')`` -> ``'PO100587'``; ``('PO', '106001')`` -> ``'PO 106001'``."""
    text = clean_text(number)
    if not text:
        return word
    if re.match(rf"^{re.escape(word)}(?:[\s#-]*[A-Za-z0-9]|\b)", text, re.IGNORECASE):
        return text
    return f"{word} {text}".strip()


_NAME_ANGLE_EMAIL_RE = re.compile(r'^\s*"?([^"<>]+?)"?\s*<[^<>@\s]+@[^<>@\s]+>\s*$')
_BARE_EMAIL_RE = re.compile(r"^([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})$")
_FUNCTIONAL_EMAIL_LOCAL_RE = re.compile(
    r"^(?:info|admin|administrator|support|help|helpdesk|sales|orders|order|"
    r"billing|accounting|accounts|ap|ar|invoices|invoice|shipping|ship|"
    r"warehouse|receiving|dispatch|purchasing|procurement|quality|qc|qa|lab|"
    r"production|operations|ops|office|reception|contact|hr|payroll|careers|"
    r"jobs|marketing|service|services|returns|claims|noreply|no-reply|"
    r"donotreply|do-not-reply|notifications?|mailer-daemon|postmaster|uat|test|"
    r"testing|label|labels|compounding|petralab|customercare|customer[._-]?service)$",
    re.IGNORECASE,
)
# Safe, unambiguous English given-name prefixes (len >= 5) used only when splitting a
# concatenated all-lowercase personal email handle with a >= 4-letter surname tail
# (e.g. "taylorvalton@gmail.com" -> "Taylor Valton").
_CONCAT_FIRST_NAMES = (
    "alexander", "alexandra", "amanda", "andrea", "andrew", "angela", "anthony",
    "ashley", "benjamin", "brandon", "brenda", "brian", "brittany", "cameron",
    "catherine", "charles", "charlotte", "christian", "christina", "christopher",
    "claire", "courtney", "crystal", "cynthia", "daniel", "danielle", "david",
    "deborah", "denise", "derek", "diana", "donald", "donna", "dorothy", "dylan",
    "edward", "elizabeth", "emily", "ethan", "evelyn", "frances", "frank", "gabriel",
    "george", "grace", "gregory", "hannah", "heather", "henry", "jacob", "james",
    "jason", "jeffrey", "jennifer", "jeremy", "jessica", "jonathan", "jordan",
    "joseph", "joshua", "julia", "justin", "karen", "katherine", "kathleen",
    "katie", "kayla", "keith", "kelly", "kenneth", "kevin", "kimberly", "kristen",
    "kristin", "laura", "lauren", "lawrence", "linda", "logan", "lucas", "madison",
    "margaret", "maria", "marie", "marilyn", "martha", "martin", "matthew", "megan",
    "melissa", "michael", "michelle", "morgan", "nancy", "natalie", "nathan",
    "nicholas", "nicole", "olivia", "pamela", "patricia", "patrick", "peter",
    "philip", "rachel", "raymond", "rebecca", "ricardo", "richard", "robert",
    "robin", "roger", "ronald", "russell", "samantha", "samuel", "sandra", "sarah",
    "scott", "sharon", "shirley", "sophia", "stephanie", "stephen", "steven",
    "susan", "taylor", "teresa", "thomas", "timothy", "tyler", "valerie",
    "victoria", "vincent", "virginia", "walter", "wayne", "william", "zachary",
)


def _humanize_email_handle(raw: str) -> str:
    """Turn a personal email handle like ``taylorvalton@gmail.com`` or ``john.doe@acme.com``
    into a clean display name (``Taylor Valton``, ``John Doe``); keep functional/shared
    mailboxes (``info@``, ``orders@``, etc.) as-is."""
    m_email = _BARE_EMAIL_RE.fullmatch(raw)
    if not m_email:
        return raw
    local = m_email.group(1).split("+", 1)[0].strip()
    if not local or _FUNCTIONAL_EMAIL_LOCAL_RE.match(local):
        return raw
    if re.search(r"[._-]", local):
        parts = [re.sub(r"\d+$", "", p) for p in re.split(r"[._-]+", local)]
        words = [p for p in parts if p and p.isalpha()]
        if words:
            return " ".join(w[0].upper() + w[1:].lower() for w in words)
        return raw
    stripped = re.sub(r"\d+$", "", local)
    if not stripped or not stripped.isalpha():
        return raw
    # Split camelCase (e.g. taylorValton -> Taylor Valton)
    camel = re.sub(r"([a-z])([A-Z])", r"\1 \2", stripped).split()
    if len(camel) >= 2:
        return " ".join(w[0].upper() + w[1:].lower() for w in camel)
    low = stripped.lower()
    if len(low) >= 9:
        for fn in _CONCAT_FIRST_NAMES:
            if low.startswith(fn) and len(low) - len(fn) >= 4:
                tail = low[len(fn):]
                return f"{fn.capitalize()} {tail.capitalize()}"
    return low.capitalize()


def clean_person(value: Any) -> Optional[str]:
    """Turn a raw sender/person field (Teams JSON blob, GUID, relay email, raw email handle,
    etc.) into a clean human name; None when empty or an opaque identifier."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw.lower() in _NONE_LITERALS:
        return None
    if raw.startswith("{") and raw.endswith("}"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            name = str(parsed.get("display_name") or parsed.get("name") or "").strip()
            if name and not _BARE_GUID_RE.fullmatch(name):
                return clean_person(name)
            return None
    if _BARE_GUID_RE.fullmatch(raw):
        return None
    if _GOOGLE_GROUP_CAL_RE.fullmatch(raw):
        return None
    if _AMAZON_RELAY_RE.fullmatch(raw):
        return "Amazon Marketplace"
    m_angle = _NAME_ANGLE_EMAIL_RE.fullmatch(raw)
    if m_angle:
        raw = m_angle.group(1).strip()
    if raw.startswith("@") and "." in raw and " " not in raw:
        raw = raw[1:]
    cleaned = clean_text(raw)
    if not cleaned or cleaned.lower() in _NONE_LITERALS:
        return None
    if _BARE_EMAIL_RE.fullmatch(cleaned):
        cleaned = _humanize_email_handle(cleaned)
    return cleaned


def clean_location(value: Any) -> Optional[str]:
    """Turn a calendar location holding raw Teams/Meet/Zoom URL query soup into a crisp label."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw.lower() in _NONE_LITERALS:
        return None
    provider = None
    if _TEAMS_JOIN_URL_RE.search(raw):
        provider = "Microsoft Teams"
        raw = _TEAMS_JOIN_URL_RE.sub("", raw)
    elif _MEET_URL_RE.search(raw):
        provider = "Google Meet"
        raw = _MEET_URL_RE.sub("", raw)
    elif _ZOOM_URL_RE.search(raw):
        provider = "Zoom"
        raw = _ZOOM_URL_RE.sub("", raw)
    raw = _LONG_URL_RE.sub("", raw)
    rest = clean_text(raw).strip(" ;,|-")
    if rest and provider and provider.lower() not in rest.lower():
        return f"{rest} ({provider})"
    return rest or provider


def clean_enum(value: Any, kind: str = "") -> Optional[str]:
    """Map an internal enum/status/code value to crisp human English."""
    if value is None:
        return None
    raw = clean_text(value)
    if not raw:
        return None
    low = raw.lower()
    table = _ENUM_LABELS.get(kind)
    if table and low in table:
        return table[low]
    if "_" in raw and re.fullmatch(r"[A-Za-z0-9_]+", raw):
        words = re.sub(r"_+", " ", raw).strip().lower()
        return words[:1].upper() + words[1:] if words else raw
    if raw.isupper() and len(raw) > 4 and raw.isalpha():
        return raw[:1] + raw[1:].lower()
    return raw


def clean_alert_label(rule: Any, label: Any = None, kind: Any = None) -> str:
    """Human-readable label for an alert rule/event type; never emits a raw snake_case code."""
    for candidate in (label,):
        if isinstance(candidate, str) and candidate.strip():
            txt = clean_text(candidate)
            if txt and not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+", txt):
                return txt
    for code in (rule, label, kind):
        if not isinstance(code, str) or not code.strip():
            continue
        key = code.strip().lower()
        if key in _ALERT_CODE_LABELS:
            return _ALERT_CODE_LABELS[key]
        if "_" in key:
            words = re.sub(r"_+", " ", key).strip()
            return words[:1].upper() + words[1:] if words else "Alert"
    return "Alert"


def clean_number_text(value: Any, *, max_decimals: int = 4) -> Optional[str]:
    """Clean a numeric string: strips binary float residue while keeping exact stated numbers."""
    if value is None or isinstance(value, bool):
        return None
    from . import presentation
    raw = format(value.normalize(), "f") if isinstance(value, Decimal) else str(value).strip()
    if not raw:
        return None
    raw = presentation.without_float_noise(raw)
    try:
        dec = Decimal(raw)
    except InvalidOperation:
        return raw
    if not dec.is_finite():
        return None
    text = format(dec, "f")
    if "." in text:
        whole, frac = text.split(".", 1)
        if len(frac) > max_decimals:
            trimmed = frac.rstrip("0")
            if len(trimmed) > max_decimals:
                dec = dec.quantize(Decimal(10) ** -max_decimals, rounding=ROUND_HALF_UP)
                text = format(dec, "f").rstrip("0").rstrip(".")
            else:
                text = f"{whole}.{trimmed}" if trimmed else whole
    return text


def clean_money_amount(value: Any, *, max_decimals: int = 2) -> Optional[str]:
    """Clean a monetary amount string: preserves exact figures up to 4 places (e.g. '100',
    '112.50', '0.4491'), strips binary float residue, and rounds noisy >4-decimal floats."""
    if value is None or isinstance(value, bool):
        return None
    from . import presentation
    raw = str(value).replace(",", "").strip()
    if not raw:
        return None
    raw = presentation.without_float_noise(raw)
    try:
        dec = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    text = format(dec, "f")
    if "." in text:
        whole, frac = text.split(".", 1)
        if len(frac) > max(4, max_decimals):
            trimmed = frac.rstrip("0")
            if len(trimmed) <= 2:
                text = f"{whole}.{(trimmed + '00')[:2]}"
            elif len(trimmed) <= max_decimals:
                text = f"{whole}.{trimmed}"
            else:
                quant = Decimal(10) ** -max_decimals
                q = dec.quantize(quant, rounding=ROUND_HALF_UP)
                text = format(q, "f")
        elif len(frac) > max_decimals and frac.endswith("0"):
            trimmed = frac.rstrip("0")
            keep = max(2, len(trimmed))
            text = f"{whole}.{(trimmed + '00')[:keep]}"
    return text


def clean_text(value: Any, *, max_len: Optional[int] = None, strip_email_noise: bool = False) -> str:
    """Clean user-facing prose: unescape HTML/XML, remove tags/boilerplate/em dashes/GUIDs/
    double prefixes/float residue, normalize whitespace, and optionally word-clip."""
    if value is None:
        return ""
    if isinstance(value, dict) and "untrusted_text" in value:
        value = value.get("untrusted_text")
        if value is None:
            return ""
    text = str(value)
    if not text.strip():
        return ""
    # Unescape XML _xHHHH_ and HTML entities.
    text = _XML_ESCAPE_RE.sub(_unescape_xml, text)
    if "&" in text:
        text = html.unescape(text)
    # Strip style/script blocks, Teams <at>/<attachment>, CID tags, and HTML tags.
    if "<" in text:
        text = _STYLE_SCRIPT_RE.sub(" ", text)
        text = _TEAMS_AT_RE.sub(r"\1", text)
        text = _TEAMS_ATTACH_RE.sub(" ", text)
        text = _HTML_TAG_RE.sub(" ", text)
    text = _CID_TAG_RE.sub(" ", text)
    # Zero em dashes; normalize control chars and non-breaking/zero-width spaces.
    text = text.replace("\u2014", " - ").replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"[\r\n\t]+", " ", text)
    if strip_email_noise:
        text = _ZENDESK_REPLY_RE.sub("", text)
        text = _CAUTION_BANNER_RE.sub("", text)
        text = _MEETING_BOILER_RE.sub("", text)
        text = _REPLY_HEADER_RE.sub("", text)
        text = _GITHUB_FOOTER_RE.sub("", text)
        text = _BROWSER_VIEW_RE.sub("", text)
        text = _LONG_URL_RE.sub("", text)
    # Clean raw Not-junk GUID wrapper, Teams GUID-as-sender, raw ontology IDs and handles.
    text = _NOT_JUNK_GUID_RE.sub(r"\1", text)
    text = re.sub(
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\s+is waiting on a reply\b",
        "Someone is waiting on a reply",
        text,
        flags=re.IGNORECASE,
    )
    text = _RAW_OID_RE.sub(
        lambda m_: _ENUM_LABELS["object_type"].get(m_.group(0).split(":", 1)[0].lower(), "record"),
        text,
    )
    text = _RAW_URI_RE.sub("", text)
    text = _DOUBLE_APPROVAL_RE.sub("Approval requested for", text)
    text = _DOUBLE_PO_RE.sub(r"\1", text)
    text = _DOUBLE_SO_RE.sub(r"\1", text)
    text = re.sub(r"\b(Sage|BC|Portal|FileMaker)\s+\1\b", r"\1", text, flags=re.IGNORECASE)
    text = re.sub(r"(?:^|(?<=[\n:;·•]\s))Bc\b", "BC", text)
    text = _EMPTY_QUOTED_PREFIX_RE.sub("wrote (no subject)", text)
    text = _CAMEL_COUNT_RE.sub(
        lambda m_: f"{m_.group(1)} {_CAMEL_NOUNS[m_.group(2)][0 if m_.group(1) == '1' else 1]}",
        text,
    )
    text = _SYSTEM_WORDS_INLINE.sub(
        lambda m_: f"{_SYSTEM_NAMES[m_.group(1).lower()]} says", text
    )
    text = _PLAIN_AMOUNT_CUR_RE.sub(
        lambda m_: f"{Decimal(m_.group(1)):,.2f} {m_.group(2)}", text
    )
    text = re.sub(r"\b1\s+days\b", "1 day", text)
    text = re.sub(r"\b1\s+orders\b", "1 order", text)
    text = _HYPHEN_RUN_RE.sub(" - ", text)
    text = _EMPTY_PARENS_RE.sub("", text)
    text = _DOUBLE_SEP_RE.sub(" · ", text)
    text = _DOUBLE_COMMA_RE.sub(", ", text)
    text = _TRAILING_DANGLING_ON_RE.sub(r"\1", text)
    from . import presentation
    text = presentation.without_float_noise(text)
    text = presentation.counted_words(text)
    text = presentation.SPACED_PERCENT.sub(r"\1%", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    text = re.sub(r"^(?:·\s*)+|(?:\s*·)+$", "", text).strip()
    if max_len is not None and len(text) > max_len:
        text = clip_words(text, max_len)
    return text


def clean_subject(value: Any, *, fallback: str = "", max_len: Optional[int] = 200) -> str:
    """Clean a title or email/meeting subject without stripping meaningful single Re:/Fw:."""
    if value is None:
        return fallback
    text = str(value).strip()
    synced = _SYNCED_INVITE_RE.match(text)
    if synced:
        text = synced.group(1).strip()
    text = clean_text(text, strip_email_noise=False)
    if text.endswith("}") and "{" not in text:
        text = text.rstrip("}").strip()
    if _STACKED_PREFIX_RE.match(text):
        first = text.split(":", 1)[0].strip().capitalize()
        rest = _STACKED_PREFIX_RE.sub("", text).strip()
        text = f"{first}: {rest}" if rest else ""
    if not text or _BARE_REPLY_PREFIX_RE.fullmatch(text) or text.lower() in _NONE_LITERALS:
        return fallback
    if max_len is not None and len(text) > max_len:
        text = clip_words(text, max_len)
    return text or fallback


def join_clean(parts: Iterable[Any], sep: str = " · ") -> str:
    """Join non-empty, cleaned parts without case-insensitive duplicates or trailing separators."""
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = clean_text(part)
        if not cleaned or cleaned.lower() in _NONE_LITERALS:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
    return sep.join(out)

# On the read worker's queue ahead of page and section reads: it is the first thing the
# reader sees and costs one card read.
CORE_PRIORITY = -1
# Home's enrichment reads over the old alert engine (suggestion cards, the replies list,
# the approvals queue: 35-75 s cold each, 11-18): queued after every other page read, so
# a screen a person waits on (Home's own list, My work, a record) is never behind them.
# Each is a long read too (``long=True``): it runs on all but one read worker at once.
ENRICH_PRIORITY = 1


def core_page(backend: Any, view: Any, object_type: str, object_id: str) -> m.ObjectPage:
    """The record's core page for this reader, kept (``read_core``); when this reader's
    whole page is already kept (every section merged), that page itself (``core`` false,
    ``complete`` as kept), so the app asks for no section. RecordNotFound when the route
    names nothing this reader may see."""
    from .backend import full_page, page_key, page_oid
    from .page_parts import page_handles

    with view._request():
        oid = page_oid(backend, view, object_type, object_id)
        whole = page_key(view, oid)
        if whole is not None and backend.page_cache.get(whole) is not None:
            return backend.page_cache.kept(view, whole, lambda: full_page(backend, view, oid),
                                           page_handles,
                                           copy=lambda model: model.model_copy(deep=True))
        key = page_key(view, ("core", oid))
    return backend.page_cache.kept(view, key, lambda: read_core(backend, view, oid),
                                   page_handles,
                                   copy=lambda model: model.model_copy(deep=True))


WITHHELD_WORDS = "Withheld (not shared with your account)"


def lot_enrich(
    backend: Any,
    view: Any,
    label: str,
    values: Any,
    facts: list[m.Fact],
    related: Optional[list[m.ObjectRef]] = None,
) -> list[m.Fact]:
    """Enrich Lot pages with human product name and received date from the reader-scoped
    ``lots`` business view (``biz_page.lots``), keeping exact source citations and failing
    closed when a lot number is ambiguous across different products."""
    from . import presentation
    from .backend import citation_handle, plain
    from .page_parts import plx_page_rows

    lot_number = ""
    handle = ""
    for v in values or ():
        if not isinstance(v, Mapping):
            continue
        prop = str(v.get("property") or "").lower()
        val = plain(v.get("value"))
        if not lot_number and val and prop in ("lot_number", "lot", "lot_no"):
            lot_number = str(val).strip()
        if not handle:
            h = citation_handle(v.get("citation"))
            if isinstance(h, str) and h:
                handle = h
    if not lot_number:
        lot_number = re.sub(r"^Lot\s*[:#\-\s]+", "", (label or "").strip(), flags=re.I).strip()
    if not handle:
        for f in facts:
            for src in f.sources or ():
                if getattr(src, "handle", None):
                    handle = str(src.handle)
                    break
            if handle:
                break
    if not handle and not lot_number:
        return list(facts)

    got = plx_page_rows(view, [{
        "name": "lot_by_handle_or_number",
        "params": {"handle": handle, "lot_number": lot_number},
    }])
    rows = (got[0].get("lot_by_handle_or_number") or []) if got is not None else []
    if not rows:
        return list(facts)

    row: Optional[Mapping[str, Any]] = None
    if handle:
        row = next((r for r in rows if str(r.get("handle") or "") == handle), None)
    if row is None and related:
        rel_codes = {
            (r.label or "").strip().lower()
            for r in related
            if r.type in ("Product", "Item", "FgItem") and (r.label or "").strip()
        }
        if rel_codes:
            matched = [r for r in rows if str(r.get("item_code") or "").strip().lower() in rel_codes]
            if len(matched) == 1:
                row = matched[0]
    if row is None and len(rows) == 1:
        row = rows[0]
    if row is None:
        return list(facts)

    rhandle = str(row.get("handle") or "")
    if not rhandle:
        return list(facts)

    out_facts = list(facts)
    have_heads = {(f.text or "").split(":", 1)[0].strip().lower() for f in out_facts}

    received_raw = row.get("received_date")
    if received_raw not in (None, "") and not any(
        k in have_heads for k in ("received date", "received", "receipt date", "date received")
    ):
        rd = presentation.date_words(str(received_raw))
        if rd:
            out_facts.insert(0, m.Fact(
                text=f"Received date: {rd}",
                sources=[backend._source(view, rhandle, fields={"received_date": rd})],
                check="read_from_record",
            ))
            have_heads.add("received date")

    from operating.unjudged_words import reason_words
    # a value the reader's door masks reads withheld, never "not stated" (as every list and
    # page cell does: ``page_sql._unstated``)
    held = row.get("withheld") or ()
    state = str(row.get("status") or "").strip()
    if "status" not in have_heads and (state or "status" in held):
        why = reason_words(row.get("status_reason"))
        words = (clean_enum(state, "status") + (f" ({why.rstrip('.')})" if why else "")
                 if state else WITHHELD_WORDS)
        out_facts.insert(0, m.Fact(
            text=f"Lot state: {words}",
            sources=[backend._source(view, rhandle, fields={"status": words})],
            check="read_from_record"))
    left, unit = row.get("remaining_quantity"), str(row.get("remaining_unit") or "").strip()
    if "remaining" not in have_heads:
        said_left = (f"{clean_number_text(left)}{' ' + unit if unit else ''}" if left is not None
                     else WITHHELD_WORDS if "remaining_quantity" in held else "Not stated")
        out_facts.insert(0, m.Fact(
            text=f"Remaining: {said_left}",
            sources=[backend._source(view, rhandle, fields={"remaining_quantity": said_left})],
            check="read_from_record"))

    prod_name = str(row.get("product") or "").strip()
    item_code = str(row.get("item_code") or "").strip()
    if prod_name:
        full_prod = (
            f"{prod_name} ({item_code})"
            if item_code and item_code.lower() not in prod_name.lower()
            else prod_name
        )
        has_prod = "product" in have_heads or any(
            prod_name.lower() in (f.text or "").lower() for f in out_facts
        )
        if not has_prod:
            out_facts.insert(0, m.Fact(
                text=f"Product: {full_prod}",
                sources=[backend._source(view, rhandle, fields={"product": full_prod})],
                check="read_from_record",
            ))
        if related is not None:
            for idx, ref in enumerate(related):
                if ref.type in ("Product", "Item", "FgItem") and prod_name.lower() not in (ref.label or "").lower():
                    related[idx] = ref.model_copy(update={"label": full_prod[:200]})

    return out_facts


def read_core(backend: Any, view: Any, oid: str) -> m.ObjectPage:
    """The card's title and facts, each citing a source this reader may open; nothing the
    walk decides (status, timeline, links, documents, what was not found, conflicts) is
    said: the status is "reading" until the quick read replaces the page."""
    from . import presentation
    from .backend import card_facts
    from .page_parts import page_handles, raw_type_label

    page = view.card(oid)   # its own request; RecordNotFound when not visible
    if page.get("status") != "card":
        # the card could not be read: no core page (the quick read says why)
        raise CoreUnread(oid)
    kind = str(((page.get("card") or {}).get("object") or {}).get("object_type") or "Object")
    with view._request():
        label, facts, values, _currency = card_facts(backend, view, page, core=True)
        if kind == "Lot":
            facts = lot_enrich(backend, view, label, values, facts)
        type_label = raw_type_label(kind)
        clean_lbl = clean_subject(label, fallback=type_label or clean_enum(kind, "object_type") or kind, max_len=200)
        model = m.ObjectPage(
            object_id=oid, type=kind, type_label=type_label, label=clean_lbl,
            summary=type_label or clean_enum(kind, "object_type") or kind,
            status=m.ObjectStatus(state="reading", text=""),
            facts=facts, complete=False, core=True,
            freshness=backend.freshness(page, handles=page_handles(facts)))
    return presentation.polished(model)


class CoreUnread(UserFacing):
    """The record's card returned an error: no core page; the page's quick read is the
    answer (the app keeps waiting for it)."""

    def __init__(self, oid: str) -> None:
        super().__init__("core_unread", "This record's details are still being read.", 503)


class CorePageMixin:
    """``WorkspaceBackend.object_core``."""

    def object_core(self, reader: Any, object_type: str, object_id: str) -> m.ObjectPage:
        """The record's core page (``core_page``) on the read worker, ahead of the page's
        other reads; one served under a full-read grant is labelled and journalled."""
        from .backend import PAGE_TIMEOUT_SECONDS
        from .errors import RecordAmbiguous
        try:
            page = self.reads.run(reader, lambda view: core_page(self, view, object_type,
                                                                 object_id),
                                  timeout=PAGE_TIMEOUT_SECONDS, priority=CORE_PRIORITY)
        except RecordAmbiguous as many:
            # a number several records hold: the records to choose from, as the page's own
            # read answers it (``object_page``), never not found (the app's first read is
            # this one: /customer/LIFE09 said "couldn't find that", 12-10)
            from . import page_sql
            page = page_sql.choices_page(self, reader, object_type, object_id, many.ids)
        return self._labelled(reader, page, "/api/object")
