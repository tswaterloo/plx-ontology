"""Canonical ERP precedence, FX validation, document role classification, and anti-punt rules.

Pure, zero-schema-impact helper shared across Ask and Assist so every surface applies the
same deterministic business-truth rules without silent ERP flips, unattributed FX guesses,
misrouted documents, or lazy attachment punts:

1. **ERP precedence** (``ERP_PRECEDENCE``): Business Central (``bc``) > Portal (``portal``)
   > Sage (``sage``) > FileMaker (``filemaker``). Picks one deterministic canonical metric
   per item/transaction (never order-dependent) and explicitly records any legacy ERP
   variance exceeding ``DEFAULT_VARIANCE_THRESHOLD`` (5%).
2. **FX validation**: extracts explicit currency pair rates and requires explicit source +
   as-of date attribution, flagging unattributed assumptions and stale rates.
3. **Document role classification**: deterministic routing across ``pricing_tier_sheet``,
   ``sds_ingredient``, ``broker_freight_invoice``, ``bol_pod``, ``coa``, and
   ``quote_template``.
4. **Anti-punt detection**: deterministic pattern set catching drafts or answers that
   confess they skipped captured attachments/PDFs/workbooks or ask the user to re-send
   captured files.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Mapping, Optional, Sequence

ERP_PRECEDENCE: tuple[str, ...] = ("bc", "portal", "sage", "filemaker")
_ERP_RANK: dict[str, int] = {name: idx for idx, name in enumerate(ERP_PRECEDENCE)}
DEFAULT_VARIANCE_THRESHOLD: float = 0.05
DEFAULT_FX_MAX_AGE_DAYS: int = 30

DOCUMENT_ROLES: tuple[str, ...] = (
    "pricing_tier_sheet",
    "sds_ingredient",
    "broker_freight_invoice",
    "bol_pod",
    "coa",
    "quote_template",
)

# ----------------------------------------------------------------------------- ERP precedence

_ERP_ALIASES: dict[str, str] = {
    "bc": "bc",
    "business central": "bc",
    "business_central": "bc",
    "business-central": "bc",
    "dynamics365": "bc",
    "d365": "bc",
    "portal": "portal",
    "customer portal": "portal",
    "plx portal": "portal",
    "sage": "sage",
    "sage300": "sage",
    "sage 300": "sage",
    "sage_300": "sage",
    "accpac": "sage",
    "filemaker": "filemaker",
    "file maker": "filemaker",
    "fm": "filemaker",
}

_HANDLE_SYSTEM_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:^|:|//|\.)bc(?::|//|\.|$|_)", re.I), "bc"),
    (re.compile(r"(?:^|:|//|\.)portal(?::|//|\.|$|_)", re.I), "portal"),
    (re.compile(r"(?:^|:|//|\.)sage(?:300)?(?::|//|\.|$|_)", re.I), "sage"),
    (re.compile(r"(?:^|:|//|\.)(?:filemaker|fm)(?::|//|\.|$|_)", re.I), "filemaker"),
)


def normalize_erp(system: Any) -> str:
    """Normalize a raw ERP label, binding id, or handle prefix to a canonical key."""
    if system is None:
        return ""
    if isinstance(system, (list, tuple, set, frozenset)):
        # Pick the highest-precedence known ERP present in an array such as source_systems.
        ranked = [normalize_erp(s) for s in system]
        ranked = [s for s in ranked if s]
        if not ranked:
            return ""
        ranked.sort(key=lambda s: (erp_rank(s), s))
        return ranked[0]
    raw = str(system).strip().lower()
    if not raw:
        return ""
    if raw in _ERP_ALIASES:
        return _ERP_ALIASES[raw]
    # Handle comma/slash lists like "bc, filemaker".
    if "," in raw or "/" in raw:
        parts = [p.strip() for p in re.split(r"[,/]", raw) if p.strip()]
        if len(parts) > 1:
            return normalize_erp(parts)
    for pat, canonical in _HANDLE_SYSTEM_PATTERNS:
        if pat.search(raw):
            return canonical
    return raw


def erp_rank(system: Any) -> int:
    """Lower rank wins: bc=0, portal=1, sage=2, filemaker=3, unknown=99."""
    key = normalize_erp(system)
    return _ERP_RANK.get(key, 99)


def source_system_of(record: Mapping[str, Any]) -> str:
    """Infer canonical source system from a record mapping."""
    for key in ("source_system", "erp_system", "system", "source", "source_systems"):
        if key in record and record.get(key):
            norm = normalize_erp(record.get(key))
            if norm:
                return norm
    for key in ("binding_id", "object_id", "handle", "citation"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            norm = normalize_erp(val)
            if norm in _ERP_RANK:
                return norm
    return ""


def _to_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, (int, float)):
        try:
            d = Decimal(str(value))
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    text = str(value).strip()
    if not text:
        return None
    cleaned = re.sub(r"^(?:US\$|C\$|CA\$|CAD|USD|EUR|GBP|\$)\s*", "", text, flags=re.I)
    cleaned = re.sub(r"\s*(?:CAD|USD|EUR|GBP)$", "", cleaned, flags=re.I)
    cleaned = cleaned.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        d = Decimal(cleaned)
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def _sort_date_key(record: Mapping[str, Any]) -> str:
    for key in ("updated_at", "modified_at", "as_of", "date", "invoice_date", "order_date", "quote_date"):
        val = record.get(key)
        if val:
            return str(val).strip()
    return ""


def _tie_id_key(record: Mapping[str, Any]) -> str:
    for key in ("handle", "object_id", "id", "sku", "item_code", "name"):
        val = record.get(key)
        if val:
            return str(val).strip().lower()
    return ""


@dataclass(frozen=True)
class LegacyVariance:
    """Material difference between a legacy ERP value and the canonical ERP value."""
    source_system: str
    value: Decimal
    delta_pct: Optional[float]
    note: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_system": self.source_system,
            "value": str(self.value),
            "delta_pct": round(self.delta_pct, 2) if self.delta_pct is not None else None,
            "note": self.note,
        }


@dataclass(frozen=True)
class CanonicalMetric:
    """Deterministic ERP selection result for one numeric metric."""
    metric: str
    value: Optional[Decimal]
    source_system: str
    currency: str = ""
    is_legacy_fallback: bool = False
    variances: tuple[LegacyVariance, ...] = ()
    record: Optional[Mapping[str, Any]] = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "value": str(self.value) if self.value is not None else None,
            "source_system": self.source_system,
            "currency": self.currency,
            "is_legacy_fallback": self.is_legacy_fallback,
            "variances": [v.as_dict() for v in self.variances],
        }


def pick_canonical_metric(
    records: Sequence[Mapping[str, Any]],
    metric: str,
    *,
    variance_threshold: float = DEFAULT_VARIANCE_THRESHOLD,
) -> CanonicalMetric:
    """Select one canonical numeric metric across multi-ERP records deterministically.

    Ordering:
    1. Strict ERP precedence: ``bc`` > ``portal`` > ``sage`` > ``filemaker`` > other.
    2. Latest timestamp (``updated_at`` / ``date`` / ``as_of``) descending.
    3. Deterministic tie-breaker by handle/id and numeric value so repeated runs never flip.

    Any lower-precedence ERP record whose value diverges by more than ``variance_threshold``
    (default 5%) is returned in ``variances``.
    """
    candidates: list[tuple[int, str, Decimal, str, str, Mapping[str, Any]]] = []
    for rec in records or ():
        if not isinstance(rec, Mapping):
            continue
        val = _to_decimal(rec.get(metric))
        if val is None:
            continue
        sys_name = source_system_of(rec) or "unknown"
        rank = erp_rank(sys_name)
        date_k = _sort_date_key(rec)
        id_k = _tie_id_key(rec)
        candidates.append((rank, sys_name, val, date_k, id_k, rec))

    if not candidates:
        return CanonicalMetric(metric=metric, value=None, source_system="")

    # Sort deterministically: lowest ERP rank first, then newest date, then stable id + value.
    candidates.sort(key=lambda item: (item[0], _invert_str(item[3]), item[4], str(item[2])))
    best_rank, best_sys, best_val, _best_dt, _best_id, best_rec = candidates[0]
    currency = str(
        best_rec.get(f"{metric}_currency")
        or best_rec.get("currency")
        or ""
    ).strip().upper()

    # Track the highest-priority observation per distinct lower-precedence ERP system.
    seen_legacy: dict[str, tuple[Decimal, Mapping[str, Any]]] = {}
    for rank, sys_name, val, _dt, _idk, rec in candidates[1:]:
        if sys_name == best_sys or rank < best_rank:
            continue
        if sys_name not in seen_legacy:
            seen_legacy[sys_name] = (val, rec)

    variances: list[LegacyVariance] = []
    for sys_name, (legacy_val, _rec) in sorted(seen_legacy.items(), key=lambda kv: (erp_rank(kv[0]), kv[0])):
        if best_val == 0:
            if legacy_val != 0:
                variances.append(LegacyVariance(
                    source_system=sys_name,
                    value=legacy_val,
                    delta_pct=None,
                    note=f"{sys_name} reports {metric}={legacy_val} vs canonical {best_sys}=0",
                ))
            continue
        rel = float(abs(legacy_val - best_val) / abs(best_val))
        if rel > variance_threshold:
            pct = rel * 100.0
            variances.append(LegacyVariance(
                source_system=sys_name,
                value=legacy_val,
                delta_pct=pct,
                note=f"{sys_name} reports {metric}={legacy_val} ({pct:.1f}% variance vs {best_sys}={best_val})",
            ))

    return CanonicalMetric(
        metric=metric,
        value=best_val,
        source_system=best_sys,
        currency=currency,
        is_legacy_fallback=(best_sys in ("sage", "filemaker")),
        variances=tuple(variances),
        record=best_rec,
    )


def _invert_str(s: str) -> tuple[int, ...]:
    """Invert ASCII/Unicode ordering so larger ISO date strings sort first in ascending sort."""
    if not s:
        return (1,)
    return (0, *(-ord(ch) for ch in s))


def reconcile_product_records(
    records: Sequence[Mapping[str, Any]],
    *,
    variance_threshold: float = DEFAULT_VARIANCE_THRESHOLD,
) -> list[dict[str, Any]]:
    """Collapse multi-ERP product/item rows into one canonical record per item.

    Preserves non-overlapping rows as-is, applies BC-first precedence for ``unit_cost``,
    ``unit_price``, ``on_hand`` (and ``system_qty``), and attaches ``canonical_source``,
    ``legacy_variances``, and a plain-English ``erp_note`` whenever a legacy ERP diverges
    above ``variance_threshold``.
    """
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    order: list[str] = []
    for idx, rec in enumerate(records or ()):
        if not isinstance(rec, Mapping):
            continue
        sku = str(rec.get("sku") or rec.get("item_code") or rec.get("item_no") or "").strip().upper()
        name = str(rec.get("item") or rec.get("name") or rec.get("description") or "").strip().lower()
        key = f"sku:{sku}" if sku else (f"name:{name}" if name else f"row:{idx}")
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(rec)

    out: list[dict[str, Any]] = []
    for key in order:
        group = grouped[key]
        sorted_group = sorted(
            group,
            key=lambda r: (erp_rank(source_system_of(r)), _invert_str(_sort_date_key(r)), _tie_id_key(r)),
        )
        merged = dict(sorted_group[0])
        # Fill missing descriptive fields from lower-ranked records without overwriting canonical ones.
        for fallback in sorted_group[1:]:
            for k, v in fallback.items():
                if k in ("unit_cost", "unit_price", "on_hand", "system_qty", "source_system", "source_systems"):
                    continue
                if merged.get(k) in (None, "") and v not in (None, ""):
                    merged[k] = v

        canon_sys = source_system_of(sorted_group[0])
        all_variances: list[dict[str, Any]] = []
        notes: list[str] = []
        for metric in ("unit_cost", "unit_price", "on_hand", "system_qty"):
            picked = pick_canonical_metric(group, metric, variance_threshold=variance_threshold)
            if picked.value is not None:
                merged[metric] = str(picked.value)
                if not canon_sys and picked.source_system:
                    canon_sys = picked.source_system
                if picked.currency and not merged.get("currency"):
                    merged["currency"] = picked.currency
                for var in picked.variances:
                    all_variances.append({"metric": metric, **var.as_dict()})
                    notes.append(var.note)

        if canon_sys:
            merged["canonical_source"] = canon_sys
        if all_variances:
            merged["legacy_variances"] = all_variances
            merged["erp_note"] = "; ".join(notes)
            existing_notes = str(merged.get("notes") or "").strip()
            merged["notes"] = f"{existing_notes}; {merged['erp_note']}".strip("; ") if existing_notes else merged["erp_note"]
        out.append(merged)
    return out


# ----------------------------------------------------------------------------- FX validation

_CURRENCY_CODES = r"CAD|USD|EUR|GBP|MXN|AUD|CNY|JPY"
_FX_PAIR_EQ_RE = re.compile(
    rf"\b1\s*(?P<from>{_CURRENCY_CODES})\s*(?:=|to|->)\s*(?P<rate>\d+(?:\.\d{{1,6}})?)\s*(?P<to>{_CURRENCY_CODES})\b",
    re.I,
)
_FX_SLASH_RE = re.compile(
    rf"\b(?P<from>{_CURRENCY_CODES})\s*/\s*(?P<to>{_CURRENCY_CODES})\s*(?:rate|fx|@|=|:|at)?\s*(?P<rate>\d+(?:\.\d{{1,6}})?)\b",
    re.I,
)
_FX_RATE_PAIR_RE = re.compile(
    rf"\b(?:fx|exchange)\s+rate\s*(?:of|:|=|at)?\s*(?P<rate>\d+(?:\.\d{{1,6}})?)\s*(?P<to>{_CURRENCY_CODES})\s*(?:/|per)\s*(?P<from>{_CURRENCY_CODES})\b",
    re.I,
)
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_SOURCE_ATTR_RE = re.compile(
    r"\b(?:from|per|via|source|according\s+to)\s+([A-Za-z][A-Za-z0-9 ._-]{1,48}?)(?=[.,;)\n]|$)",
    re.I,
)
_ASSUMED_FX_RE = re.compile(
    r"\b(?:assum(?:e|ing|ed)|using\s+(?:a\s+|an\s+)?(?:rough|approx(?:imate)?|standard|typical|default|estimated)|"
    r"approx(?:imately)?|roughly|~)\s*(?:an?\s+)?(?:fx\s+rate\s+(?:of\s+)?|exchange\s+rate\s+(?:of\s+)?)?"
    r"(?:1\s*(?:USD|CAD|EUR)\s*=\s*)?(?:~?\d+\.\d{2,4})\s*(?:CAD|USD|EUR|CAD/USD|USD/CAD)?",
    re.I,
)


@dataclass(frozen=True)
class FxRate:
    """Explicit FX rate extracted from a document, ERP record, or text."""
    from_currency: str
    to_currency: str
    rate: Decimal
    source: str = ""
    as_of_date: Optional[dt.date] = None
    excerpt: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "from_currency": self.from_currency,
            "to_currency": self.to_currency,
            "rate": str(self.rate),
            "source": self.source,
            "as_of_date": self.as_of_date.isoformat() if self.as_of_date else None,
        }


@dataclass(frozen=True)
class FxValidation:
    """Validation result for an FX rate assumption."""
    valid: bool
    issues: tuple[str, ...] = ()
    age_days: Optional[int] = None

    @property
    def unattributed(self) -> bool:
        return "missing_source" in self.issues or "missing_date" in self.issues

    @property
    def stale(self) -> bool:
        return "stale_rate" in self.issues


def _parse_date(raw: Any) -> Optional[dt.date]:
    if raw is None:
        return None
    if isinstance(raw, dt.datetime):
        return raw.date()
    if isinstance(raw, dt.date):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    m = _ISO_DATE_RE.search(text)
    if m:
        try:
            return dt.date.fromisoformat(m.group(1))
        except ValueError:
            return None
    return None


def extract_fx_rates(
    text: str,
    *,
    default_source: str = "",
    default_date: Any = None,
) -> list[FxRate]:
    """Extract explicit FX rates (with nearby source and ISO date when present)."""
    if not text:
        return []
    fallback_date = _parse_date(default_date)
    found: list[FxRate] = []
    seen: set[tuple[str, str, str]] = set()
    for pat in (_FX_PAIR_EQ_RE, _FX_SLASH_RE, _FX_RATE_PAIR_RE):
        for match in pat.finditer(text):
            frm = match.group("from").upper()
            to = match.group("to").upper()
            rate = _to_decimal(match.group("rate"))
            if not rate or rate <= 0 or frm == to:
                continue
            key = (frm, to, str(rate))
            if key in seen:
                continue
            seen.add(key)
            window = text[max(0, match.start() - 80): min(len(text), match.end() + 100)]
            as_of = _parse_date(window) or fallback_date
            src_m = _SOURCE_ATTR_RE.search(window)
            src = (src_m.group(1).strip() if src_m else "") or default_source.strip()
            found.append(FxRate(
                from_currency=frm,
                to_currency=to,
                rate=rate,
                source=src,
                as_of_date=as_of,
                excerpt=match.group(0).strip(),
            ))
    return found


def validate_fx_assumption(
    rate: Any,
    *,
    from_currency: str,
    to_currency: str,
    source: str = "",
    as_of_date: Any = None,
    reference_date: Any = None,
    max_age_days: int = DEFAULT_FX_MAX_AGE_DAYS,
) -> FxValidation:
    """Validate that an FX conversion rate is positive, attributed to a source and date, and fresh."""
    issues: list[str] = []
    dec = _to_decimal(rate)
    frm = str(from_currency or "").strip().upper()
    to = str(to_currency or "").strip().upper()
    if dec is None or dec <= 0:
        issues.append("invalid_rate")
    if not frm or not to or frm == to:
        issues.append("invalid_currency_pair")
    if not str(source or "").strip():
        issues.append("missing_source")
    parsed_date = _parse_date(as_of_date)
    if parsed_date is None:
        issues.append("missing_date")
    age_days: Optional[int] = None
    ref_date = _parse_date(reference_date)
    if parsed_date is not None and ref_date is not None:
        age_days = (ref_date - parsed_date).days
        if age_days > max_age_days:
            issues.append("stale_rate")
        elif age_days < -1:
            issues.append("future_rate_date")
    return FxValidation(valid=not issues, issues=tuple(issues), age_days=age_days)


def find_unattributed_fx_assumptions(text: str) -> list[str]:
    """Return phrases where prose assumes an FX rate without an explicit ERP/invoice/date basis."""
    if not text:
        return []
    hits: list[str] = []
    for match in _ASSUMED_FX_RE.finditer(text):
        window = text[max(0, match.start() - 40): min(len(text), match.end() + 80)]
        has_date = bool(_ISO_DATE_RE.search(window))
        has_source = bool(re.search(r"\b(?:bc|business\s+central|invoice|erp|bank\s+of\s+canada|pricing\s+sheet|po|sage)\b", window, re.I))
        if not (has_date and has_source):
            hits.append(match.group(0).strip())
    return hits


# ----------------------------------------------------------------------------- Document roles

@dataclass(frozen=True)
class DocumentClassification:
    """Deterministic business document role classification."""
    role: str
    confidence: str
    routing_hint: str
    signals: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "confidence": self.confidence,
            "routing_hint": self.routing_hint,
            "signals": list(self.signals),
        }


_ROLE_RULES: tuple[tuple[str, str, tuple[tuple[str, re.Pattern[str], int], ...]], ...] = (
    (
        "pricing_tier_sheet",
        "read_document_table",
        (
            ("name_pricing_tier", re.compile(r"\b(?:price\s*list|pricing\s*(?:sheet|tier|matrix|table)|cost\s*sheet|order\s*size\s*&?\s*pricing|margin\s*sheet|tier\s*pricing)\b", re.I), 4),
            ("text_tier_headers", re.compile(r"\b(?:tier\s*[1-9]|moq|min(?:imum)?\s*order|unit\s*price|bulk\s*cost|landed\s*cost)\b", re.I), 2),
            ("spreadsheet_ext", re.compile(r"\.(?:xlsx|xlsm|xls|csv)$", re.I), 1),
        ),
    ),
    (
        "sds_ingredient",
        "extract_ingredients_and_hazards",
        (
            ("name_sds", re.compile(r"(?:\bsds\b|\bmsds\b|safety\s+data\s+sheet|inci\s+list|ingredient\s+(?:list|breakdown|disclosure)|formulation\s+sheet)", re.I), 4),
            ("text_sds_sections", re.compile(r"\b(?:section\s*3|composition\s*/\s*information\s+on\s+ingredients|cas\s*(?:no|number|#)|ghs|hazard\s+identification|inci)\b", re.I), 3),
        ),
    ),
    (
        "broker_freight_invoice",
        "open_and_extract_charges",
        (
            ("name_broker_freight", re.compile(r"\b(?:broker(?:age)?|customs\s+(?:invoice|entry|duty|broker)|freight\s+(?:bill|invoice)|duty\s+invoice|air\s*waybill|waybill)\b", re.I), 4),
            ("text_broker_charges", re.compile(r"\b(?:customs\s+brokerage|duty|duties|hs\s*code|tariff|freight\s+charges|fuel\s+surcharge|entry\s+number|waybill|awb)\b", re.I), 2),
        ),
    ),
    (
        "bol_pod",
        "open_and_extract_shipment",
        (
            ("name_bol_pod", re.compile(r"(?:\bbol\b|\bb/l\b|\bpod\b|bill\s+of\s+lading|proof\s+of\s+delivery|packing\s+slip|delivery\s+receipt)", re.I), 4),
            ("text_bol_fields", re.compile(r"\b(?:shipper|consignee|pro\s*number|carrier|pallets?|gross\s+weight|received\s+in\s+good\s+order|signature\s+of\s+receiver)\b", re.I), 2),
        ),
    ),
    (
        "coa",
        "open_and_extract_qc",
        (
            ("name_coa", re.compile(r"(?:\bcoa\b|c\s+of\s+a|certificate\s+of\s+analysis|quality\s+certificate)", re.I), 4),
            ("text_coa_fields", re.compile(r"\b(?:lot\s*(?:no|number|#)|batch\s*(?:no|number|#)|specification|test\s+method|microbial|viscosity|specific\s+gravity|appearance|ph\b)", re.I), 2),
        ),
    ),
    (
        "quote_template",
        "doc_style_template",
        (
            ("name_quote_template", re.compile(r"\b(?:quote\s*template|quotation\s*template|proposal\s*template|quote\s*form|customer\s*quote|sales\s*quote|quotation)\b", re.I), 4),
            ("text_quote_terms", re.compile(r"\b(?:valid\s+until|quotation\s+number|quote\s*(?:no|#)|f\.?o\.?b|ex\s*works|lead\s+time|payment\s+terms)\b", re.I), 2),
        ),
    ),
)


def classify_document_role(
    name: str = "",
    *,
    path: str = "",
    text: str = "",
    content_type: str = "",
) -> DocumentClassification:
    """Deterministically classify a business document into one canonical role."""
    header = f"{name or ''} {path or ''}".strip()
    body = str(text or "")[:12000]
    ctype = str(content_type or "").lower()
    best_role = "other"
    best_hint = "open_and_read"
    best_score = 0
    best_signals: list[str] = []

    for role, hint, rules in _ROLE_RULES:
        score = 0
        signals: list[str] = []
        for label, pat, weight in rules:
            if label.startswith("name_"):
                if header and pat.search(header):
                    score += weight
                    signals.append(label)
            elif label == "spreadsheet_ext":
                if (header and pat.search(header)) or "spreadsheet" in ctype or "excel" in ctype or "csv" in ctype:
                    score += weight
                    signals.append(label)
            else:
                if body and pat.search(body):
                    score += weight
                    signals.append(label)
                elif header and pat.search(header):
                    score += max(1, weight - 1)
                    signals.append(f"{label}_header")
        if score > best_score:
            best_score = score
            best_role = role
            best_hint = hint
            best_signals = signals

    if best_score < 2:
        return DocumentClassification(role="other", confidence="low", routing_hint="open_and_read", signals=())
    confidence = "high" if best_score >= 4 else "medium"
    return DocumentClassification(
        role=best_role,
        confidence=confidence,
        routing_hint=best_hint,
        signals=tuple(best_signals),
    )


# ----------------------------------------------------------------------------- Anti-punt gate

# Deterministic anti-punt check shared by Ask and Assist: catch answers/drafts that confess
# they skipped captured files/attachments or ask the user to send a file already in capture.
PUNT_PATTERNS = re.compile(
    r"(?:"
    r"(?:which|that)\s+I\s+(?:didn['\u2019]t|did\s+not|haven['\u2019]t|have\s+not)\s+open(?:ed)?\b|"
    r"attachment(?:s)?\s+I\s+(?:didn['\u2019]t|did\s+not|haven['\u2019]t|have\s+not)\s+open(?:ed)?\b|"
    r"\bI\s+(?:didn['\u2019]t|did\s+not|haven['\u2019]t|have\s+not)\s+open(?:ed)?\s+(?:the\s+|any\s+|those\s+|these\s+|their\s+)?(?:attached\s+)?(?:pdf|pdfs|file|files|attachment|attachments|invoice|invoices|workbook|sheet|spreadsheet|bol|bols|bill|bills|image|images|photo|photos)\b|"
    r"(?:alternatively,?\s+)?\bI\s+can\s+open\s+(?:the\s+|those\s+|these\s+)?(?:attached\s+)?(?:pdf|pdfs|file|files|attachment|attachments|invoice|invoices|workbook|sheet|spreadsheet|bol|bols)\b|"
    r"(?:please\s+)?send\s+(?:me|over)\s+(?:that|the|those)\s+(?:workbook|file|pdf|pdfs|spreadsheet|sheet|attachment|attachments)\b|"
    r"\bonly\s+titles\s+and\s+links\s+are\s+in\s+the\s+records\b|"
    r"\bwithout\s+opening\s+(?:the\s+|those\s+)?(?:attached\s+)?(?:pdf|pdfs|file|files|attachment|attachments|workbook|spreadsheet)\b"
    r")",
    re.I,
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def find_punt_phrases(text: str) -> list[str]:
    """Return every distinct sentence/line in ``text`` that punts on captured attachments/files."""
    if not text or not PUNT_PATTERNS.search(text):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in _SENTENCE_SPLIT_RE.split(str(text)):
        sent = part.strip()
        if not sent or sent in seen:
            continue
        if PUNT_PATTERNS.search(sent):
            seen.add(sent)
            out.append(sent)
    return out
