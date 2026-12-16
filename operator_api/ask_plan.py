"""Record labels safe to show the person (never a raw UUID, hash or JSON key). The Ask's
progress steps are the model's own words for each call (``agent_session.INTENT_ARG``);
the host's plan lines built from tool names and arguments were removed 12-15 (owner: canned)."""
from __future__ import annotations

import re
from typing import Any

_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_HEX_ID_RE = re.compile(r"\b[0-9a-f]{24,}\b", re.I)
_TYPED_OPAQUE_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*:[A-Za-z0-9_.-]+:\{[^}]*"
    r"(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{24,})[^}]*\}",
    re.I,
)
_QUOTED_UUID_RE = re.compile(
    r'["\u201c\']?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}["\u201d\']?',
    re.I,
)
_QUOTED_HEX_RE = re.compile(r'["\u201c\']?[0-9a-f]{24,}["\u201d\']?', re.I)

_TYPE_LABELS = {  # guard-ok: display labels for typed ontology object prefixes
    "PurchaseOrder": "that purchase order",
    "SalesOrder": "that sales order",
    "SalesInvoice": "that invoice",
    "PurchaseInvoice": "that invoice",
    "Customer": "that customer",
    "Supplier": "that supplier",
    "Vendor": "that supplier",
    "Product": "that product",
    "Item": "that item",
    "Batch": "that batch",
    "Lot": "that batch",
    "Task": "that task",
    "MCTask": "that task",
    "Document": "that document",
    "Email": "that message",
    "Person": "that person",
}


def is_opaque_id(value: str) -> bool:
    """True when ``value`` contains a raw UUID, long hex hash, or JSON key object rather than
    a human-readable record name."""
    text = str(value or "").strip()
    if not text:
        return False
    if _UUID_RE.search(text) or _HEX_ID_RE.search(text):
        return True
    if ("{" in text and "}" in text) or '":"' in text or '"id"' in text:
        return True
    return False


def safe_record_label(raw: Any, *, fallback: str = "that record") -> str:
    """Human-readable label for a record reference, never exposing raw UUIDs or JSON keys."""
    text = str(raw or "").strip()
    if not text or "://" in text:
        return ""
    prefix = text.split(":", 1)[0].strip() if ":" in text else ""
    if is_opaque_id(text):
        return _TYPE_LABELS.get(prefix, fallback)
    tail = text.split(":")[-1].strip().strip('"\'{} ')
    if not tail or is_opaque_id(tail):
        return _TYPE_LABELS.get(prefix, fallback)
    return tail


def scrub_uuids(text: str, replacement: str = "that record") -> str:
    """Replace any raw UUID, long hex hash, or typed JSON-UUID reference in a progress line."""
    raw = str(text or "")
    if not raw:
        return raw
    if not (_UUID_RE.search(raw) or _HEX_ID_RE.search(raw)):
        return raw
    out = _TYPED_OPAQUE_RE.sub(replacement, raw)
    out = _QUOTED_UUID_RE.sub(replacement, out)
    out = _QUOTED_HEX_RE.sub(replacement, out)
    return " ".join(out.split())
