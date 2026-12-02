"""Assist's "do a whole job now" routes (ASSIST10; ``operating/assist_job.py`` is the worker).

* ``GET  /api/assist/jobs``: the reader's own jobs, newest first, each folded from ``assist.job_log``
  (progress, the plan, every prepared piece with the reads behind it). Nobody reads another person's job.
* ``POST /api/assist/jobs``: hand Assist a job: one ``requested`` row; the worker takes it from there.
* ``POST /api/assist/jobs/{id}/stop``: a ``stop`` row; the worker ends its sessions and logs ``stopped``.
* ``POST /api/assist/jobs/{id}/pieces/{n}/decision``: approved, dismissed or edited (the person's own
  words, or a message's body for a change). Recorded only: approving a piece sends nothing.
* ``POST /api/assist/jobs/{id}/pieces/{n}/changes/{i}/prepare``: one proposed change prepared through the
  prepared-writes desk as the reader (the record read from its system, before and after), then confirmed
  in two steps on ``/api/prepared/{id}``: the one confirm path, the one live-send rule (Vince only),
  card masking and money class. A reopen answers the same card.

The API role appends only what the person does (``requested``, ``stop``, ``decided``, ``prepared``;
a trigger enforces it); it never sends or writes to a business system from here."""
from __future__ import annotations

import ast
import copy
import json
import logging
import math
import re
from datetime import datetime
from typing import Any, Callable, Mapping, Optional

from fastapi import Depends
from pydantic import Field

from . import models as m
from .auth import Reader
from .errors import UserFacing

LOG = logging.getLogger(__name__)
_ERR = {401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
        422: {"model": m.ErrorResponse}, 428: {"model": m.ErrorResponse}}
ALLOWED_MESSAGE_EDIT_FIELDS = frozenset({"body", "subject", "to", "cc"})
ALLOWED_LINE_ARRAY_FIELDS = frozenset({"lines", "salesQuoteLines", "purchaseOrderLines", "salesOrderLines"})
ALLOWED_PRICING_EDIT_FIELDS = frozenset({"currencyCode", "fx_rate", "fx_source", "fx_date"})
ALLOWED_EDIT_FIELDS = ALLOWED_MESSAGE_EDIT_FIELDS | ALLOWED_LINE_ARRAY_FIELDS | ALLOWED_PRICING_EDIT_FIELDS
_ALLOWED_LINE_KEYS = frozenset({
    "item", "lineObjectNumber", "itemId", "description", "packaging_note",
    "quantity", "unit_cost_cad", "unit_price", "unitPrice", "directUnitCost",
    "currency", "unitOfMeasureCode", "discountPercent", "expectedReceiptDate",
    "shipmentDate", "lineType", "locationId",
})
_LINE_NUMERIC_KEYS = frozenset({"quantity", "unit_cost_cad", "unit_price", "unitPrice", "directUnitCost", "discountPercent"})
_RECIPIENT_FIELDS = frozenset({"to", "cc"})
_EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
_ANGLED_EMAIL_RE = re.compile(r"<\s*([^<>\s]+@[^<>\s]+\.[^<>\s]+)\s*>")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_BRACKET_JOB_META_RE = re.compile(r"\s*\[Prepare all required[^\]]*\]", re.IGNORECASE)


class AssistJobRequestBody(m.AssistJobRequest):
    """A whole job handed to Assist, optionally carrying structured ``options``."""
    options: Optional[dict[str, Any]] = Field(
        default=None,
        description="Optional structured job options (e.g. prepare_writes, tone, scope).",
    )


class AssistJobDecisionBody(m.AssistJobDecision):
    """Decision on one piece; edits allow message fields (``to``, ``cc``, ``subject``, ``body``)
    and structured Quote/PO/Sales Order draft line & FX fields."""
    edits: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Change index -> field -> the person's value (to, cc, subject, body, lines, fx_rate, fx_source, fx_date, currencyCode).",
    )

_URI_LABELS: dict[str, str] = {
    "teams-chat": "Teams chat",
    "teams-channel": "Teams channel",
    "graph-mail": "email",
    "mail": "email",
    "sharepoint-list": "SharePoint list",
    "sharepoint": "SharePoint file",
    "calendar-event": "calendar event",
    "planner-task": "Planner task",
    "meeting-transcript": "meeting transcript",
    "mc": "Mission Control record",
    "bc": "Business Central record",
    "api": "Portal record",
    "original": "record",
    "record": "record",
    "po": "purchase order",
}
_SCHEME_ALT = "|".join(sorted(_URI_LABELS, key=len, reverse=True))
_PAREN_INTERNAL_URI = re.compile(rf"\s*\(\s*(?:{_SCHEME_ALT})://[^\s)]+\s*\)", re.IGNORECASE)
_BARE_INTERNAL_URI = re.compile(rf"\b({_SCHEME_ALT})://[^\s),;\]]+", re.IGNORECASE)
_EXCEPTION_PAREN = re.compile(r"\s*\([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)\s*:[^)]*\)")
_RAW_EXCEPTION = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)\s*:")
_SNAKE_CODE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")
_WHY_LABELS: dict[str, str] = {
    "excluded_in_thread": "access rules",
    "plan_screened_redone_from_reads": "access rules",
    "not_cleared": "access rules",
    "pay_or_hr": "restricted pay or HR content",
    "freightcom": "restricted content",
    "outbound_check_unavailable": "outbound verification was unavailable",
    "no_check": "outbound verification was unavailable",
    "withheld": "access rules",
}
_CHECK_DROPPED_MESSAGE = (
    "Could not prepare a draft: there wasn't enough verified detail in the records or thread "
    "to back it up. Handle this one directly, or try again with more context."
)
_PIECE_CRASHED_MESSAGE = (
    "Something went wrong while preparing this piece. Handle this one directly, or try again."
)
_JOB_CRASHED_MESSAGE = (
    "Something went wrong while running this job. Nothing was sent or changed; try again."
)
_RANKING_FALLBACK_MESSAGE = (
    "Past cases were ordered by most recent rather than similarity; all past cases remain searchable."
)


def strip_internal_uris(text: Any) -> str:
    """Remove or humanize raw internal URI handles (teams-chat://, mail://, record://, ...) and
    em dashes in user-facing Assist job text while preserving readability and spacing."""
    s = str(text or "")
    if "\u2014" in s:
        s = re.sub(r"\s*\u2014\s*", " - ", s)
    if "://" in s:
        s = _PAREN_INTERNAL_URI.sub("", s)
        s = _BARE_INTERNAL_URI.sub(lambda match: _URI_LABELS.get(match.group(1).lower(), "record"), s)
        s = re.sub(r"[ \t]{2,}", " ", s)
        s = re.sub(r" +([.,;:!?])", r"\1", s)
    return s.strip()


def clean_fallback(text: Any) -> str:
    """Turn stored or live Assist job fallback notes into calm plain English without Python
    exception names or internal error codes."""
    s = str(text or "").strip()
    if not s:
        return ""
    if "Past cases ranked by newest" in s or "no_gpu_host" in s:
        return _RANKING_FALLBACK_MESSAGE
    s = _EXCEPTION_PAREN.sub("", s)
    if _RAW_EXCEPTION.search(s):
        return _RANKING_FALLBACK_MESSAGE
    return strip_internal_uris(s)


def humanize_why(why: Any, *, default: str = "access rules") -> str:
    """Map internal snake_case reason codes in unread_reads / held_back to calm plain English."""
    raw = str(why or "").strip()
    if not raw:
        return default
    low = raw.lower()
    if low in _WHY_LABELS:
        return _WHY_LABELS[low]
    if _RAW_EXCEPTION.search(raw):
        return default
    if _SNAKE_CODE.match(raw):
        return default if "screen" in low or "exclud" in low else raw.replace("_", " ")
    return strip_internal_uris(raw)


def _clean_unread_reads(items: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items or ():
        if isinstance(item, Mapping):
            copy_item = dict(item)
            copy_item["why"] = humanize_why(item.get("why"), default="access rules")
            out.append(copy_item)
    return out


def _clean_held_back(items: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items or ():
        if isinstance(item, Mapping):
            copy_item = dict(item)
            if "why" in copy_item:
                copy_item["why"] = humanize_why(copy_item.get("why"), default="outbound rules")
            out.append(copy_item)
    return out


def _clean_message(reason: Any, message: Any, *, piece: bool = False) -> str:
    why = str(reason or "").strip()
    msg = str(message or "").strip()
    if why == "check_dropped" or "nothing in it the records" in msg:
        return _CHECK_DROPPED_MESSAGE
    if why == "piece_crashed" or (piece and _RAW_EXCEPTION.search(msg)):
        return _PIECE_CRASHED_MESSAGE
    if why == "job_crashed" or (not piece and _RAW_EXCEPTION.search(msg)):
        return _JOB_CRASHED_MESSAGE
    return strip_internal_uris(msg)


def _clean_ask(ask: Any) -> Any:
    if not isinstance(ask, Mapping):
        return ask
    out = dict(ask)
    if "question" in out:
        out["question"] = strip_internal_uris(out["question"])
    if isinstance(out.get("options"), list):
        cleaned_opts = []
        for opt in out["options"]:
            if isinstance(opt, Mapping):
                o = dict(opt)
                if "label" in o:
                    o["label"] = strip_internal_uris(o["label"])
                if "reply" in o and isinstance(o["reply"], str):
                    o["reply"] = strip_internal_uris(o["reply"])
                cleaned_opts.append(o)
            else:
                cleaned_opts.append(opt)
        out["options"] = cleaned_opts
    return out


def _clean_todos(todos: Any) -> list[Any]:
    out = []
    for todo in todos or ():
        if isinstance(todo, Mapping):
            t = dict(todo)
            for field in ("what", "record"):
                if field in t and isinstance(t[field], str):
                    t[field] = strip_internal_uris(t[field])
            out.append(t)
        else:
            out.append(todo)
    return out


def _pool(backend: Any) -> Any:
    return getattr(getattr(backend, "memory", None), "pool", None)


def _person(backend: Any, reader: Reader) -> str:
    ids = sorted(set(backend._apa_me(reader)) - {"unknown"})
    if not ids:
        raise UserFacing("not_found", "Assist does not know who you are here.", 404)
    return ids[0]


def _iso(v: Any) -> str:
    return v.isoformat() if isinstance(v, datetime) else str(v or "")


_TEST_ARTIFACT_JOB_RE = re.compile(
    r"(?:\bnew\s+assist\s+screen\s+test\b|\bworkbench\s+execution\s+test\b|\bgate\s+2\s+assist\s+prototype\b)",
    re.IGNORECASE,
)


def is_test_artifact_job(job: Mapping[str, Any]) -> bool:
    """True for internal smoke/prototype test jobs (e.g. 'New Assist screen test',
    'Workbench execution test') that should not pollute the user's Assist inbox or badge."""
    text = str(job.get("text") or "")
    if _TEST_ARTIFACT_JOB_RE.search(text):
        return True
    for piece in job.get("pieces") or ():
        if isinstance(piece, Mapping):
            hay = f"{piece.get('title') or ''} {piece.get('summary') or ''} {piece.get('reply') or ''}"
            if _TEST_ARTIFACT_JOB_RE.search(hay):
                return True
    return False


def _is_missing_table(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == "42P01" or "does not exist" in str(exc).lower()


def strip_job_metadata(text: Any) -> str:
    """``[Prepare all required...]``) when deriving
    user-facing display titles or job summaries while leaving normal request wording intact."""
    s = str(text or "")
    if "[" in s:
        s = _BRACKET_JOB_META_RE.sub("", s)
    return " ".join(s.split())


def _parse_recipients(raw: Any, *, allow_empty: bool) -> list[str]:
    """Normalize ``to``/``cc`` recipient edits (comma/semicolon-separated string or list of strings)
    into a deduplicated list of validated email addresses."""
    if isinstance(raw, str):
        parts = [p.strip() for p in re.split(r"[,;\n]+", raw) if p.strip()]
    elif isinstance(raw, list):
        parts = []
        for item in raw:
            if not isinstance(item, str):
                raise UserFacing("invalid_request", "Recipients must be email addresses.", 422)
            for p in re.split(r"[,;\n]+", item):
                if p.strip():
                    parts.append(p.strip())
    else:
        raise UserFacing("invalid_request", "Recipients must be email addresses.", 422)

    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        angled = _ANGLED_EMAIL_RE.search(part)
        addr = angled.group(1).strip() if angled else part
        if not _EMAIL_RE.match(addr):
            raise UserFacing("invalid_request", "Enter valid email addresses for recipients.", 422)
        low = addr.lower()
        if low not in seen:
            seen.add(low)
            out.append(addr)
    if not out and not allow_empty:
        raise UserFacing("invalid_request", "Enter at least one valid email address for To.", 422)
    return out


def _normalize_line_items(raw: Any) -> list[dict[str, Any]]:
    """Validate and sanitize edited Quote/PO/Sales Order line items."""
    if not isinstance(raw, list) or len(raw) == 0 or len(raw) > 100:
        raise UserFacing("invalid_request", "Provide between 1 and 100 structured line items.", 422)
    out: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise UserFacing("invalid_request", "Each line item must be an object.", 422)
        if set(entry) - _ALLOWED_LINE_KEYS:
            raise UserFacing("invalid_request", "One or more line-item fields are not editable here.", 422)
        clean: dict[str, Any] = {}
        for k, v in entry.items():
            if v is None:
                continue
            if k in _LINE_NUMERIC_KEYS:
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise UserFacing("invalid_request", f"Line field {k} must be a number.", 422)
                num = float(v)
                if not math.isfinite(num) or num < 0:
                    raise UserFacing("invalid_request", f"Line field {k} must be a non-negative number.", 422)
                clean[k] = round(num, 6)
            else:
                if not isinstance(v, str):
                    raise UserFacing("invalid_request", f"Line field {k} must be text.", 422)
                clean[k] = v.strip()[:400]
        out.append(clean)
    return out


def _normalize_edit_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize one proposal's edited fields (message fields and structured
    Quote/PO/Sales Order line & FX fields)."""
    if set(fields) - ALLOWED_EDIT_FIELDS:
        raise UserFacing(
            "invalid_request",
            "Only message fields (to, cc, subject, body) or structured Quote/PO line and FX fields can be edited here.",
            422,
        )
    normalized: dict[str, Any] = {}
    for field, value in fields.items():
        if field in _RECIPIENT_FIELDS:
            normalized[field] = _parse_recipients(value, allow_empty=(field == "cc"))
        elif field in ALLOWED_LINE_ARRAY_FIELDS:
            normalized[field] = _normalize_line_items(value)
        elif field == "fx_rate":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise UserFacing("invalid_request", "FX rate must be a positive number.", 422)
            rate = float(value)
            if not math.isfinite(rate) or rate <= 0:
                raise UserFacing("invalid_request", "FX rate must be a positive number.", 422)
            normalized[field] = round(rate, 6)
        elif field == "currencyCode":
            if not isinstance(value, str) or not _CURRENCY_RE.match(value.strip().upper()):
                raise UserFacing("invalid_request", "Currency code must be a 3-letter ISO code (e.g. USD or CAD).", 422)
            normalized[field] = value.strip().upper()
        elif field in ("fx_source", "fx_date"):
            if not isinstance(value, str):
                raise UserFacing("invalid_request", f"{field} must be text.", 422)
            normalized[field] = value.strip()[:160]
        else:
            if not isinstance(value, str):
                raise UserFacing("invalid_request", f"A message's {field} must be text.", 422)
            normalized[field] = value
    return normalized


_BC_LINE_KEYS = frozenset({
    "lineType", "itemId", "lineObjectNumber", "description", "quantity",
    "unitPrice", "directUnitCost", "unitOfMeasureCode", "locationId",
    "expectedReceiptDate", "shipmentDate", "discountPercent",
})
_BC_DECIMAL_LINE_KEYS = frozenset({"quantity", "unitPrice", "directUnitCost", "discountPercent"})


def _fmt_bc_decimal(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        text = f"{value:.6f}".rstrip("0").rstrip(".")
        return text or "0"
    return str(value)


def _apply_edits_to_change(
    change: dict[str, Any],
    fields: Mapping[str, Any],
    *,
    bc_strict: bool = False,
    arguments: Optional[dict[str, Any]] = None,
) -> None:
    """Apply stored piece edits to a proposal's ``arguments.change`` dict, normalizing ``to``/``cc``
    to lists of addresses. When ``bc_strict=True`` (for Business Central write preparation), BC line
    items keep only BC-writable fields with exact decimal text and commercial FX/cost metadata is
    preserved under ``arguments['pricing_context']``."""
    pricing_ctx: dict[str, Any] = {}
    for field, value in fields.items():
        if field in _RECIPIENT_FIELDS and isinstance(value, str):
            parts = [p.strip() for p in re.split(r"[,;\n]+", value) if p.strip()]
            parsed = []
            for p in parts:
                angled = _ANGLED_EMAIL_RE.search(p)
                parsed.append(angled.group(1).strip() if angled else p)
            change[field] = parsed
        elif bc_strict and field in ("fx_rate", "fx_source", "fx_date"):
            pricing_ctx[field] = value
        elif bc_strict and field in ALLOWED_LINE_ARRAY_FIELDS and isinstance(value, list):
            bc_lines: list[dict[str, Any]] = []
            line_meta: list[dict[str, Any]] = []
            for raw_line in value:
                if not isinstance(raw_line, Mapping):
                    continue
                bc_line: dict[str, Any] = {}
                for k, v in raw_line.items():
                    if k not in _BC_LINE_KEYS or v in (None, ""):
                        continue
                    bc_line[k] = _fmt_bc_decimal(v) if k in _BC_DECIMAL_LINE_KEYS else v
                bc_lines.append(bc_line)
                meta = {k: raw_line[k] for k in ("packaging_note", "unit_cost_cad", "currency") if k in raw_line}
                if meta:
                    line_meta.append(meta)
            # BC write_intents._check_payload expects ``lines`` on create operations.
            target_key = "lines" if "lines" in change else next((k for k in ALLOWED_LINE_ARRAY_FIELDS if k in change), "lines")
            change[target_key] = bc_lines
            if line_meta:
                pricing_ctx["lines"] = line_meta
        else:
            change[field] = value
    if bc_strict and pricing_ctx and isinstance(arguments, dict):
        arguments.setdefault("pricing_context", {}).update(pricing_ctx)


def _mask_options(value: Any, mask: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, Mapping):
        return {str(k): _mask_options(v, mask) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_options(v, mask) for v in value]
    return value


def _shown_premise(said: Any) -> Optional[m.AssistPremise]:
    if not isinstance(said, Mapping):
        return None
    return m.AssistPremise(
        status=said.get("status", "unchecked"), checked_at=str(said.get("checked_at") or ""),
        reason=str(said.get("reason") or ""),
        changed=[m.AssistPremiseChange(
            record_id=str(c.get("record_id") or ""), type=str(c.get("type") or ""), label=str(c.get("label") or ""),
            changed_at=c.get("changed_at"),
            fields=[m.AssistPremiseField(name=str(f.get("name") or ""), before=f.get("before"), after=f.get("after"),
                                         shown=bool(f.get("shown"))) for f in c.get("fields") or []])
            for c in said.get("changed") or []])


_PREPARE_WRITE_HEAVY_FIELDS = frozenset({
    "body", "html", "content", "lines", "salesQuoteLines", "purchaseOrderLines", "salesOrderLines",
})


def _clean_reads(raw: Any) -> list[str]:
    """Normalize a piece's or plan's ``reads`` to compact URI handles.

    Older worker logs occasionally recorded full MCP tool output dicts (e.g.
    ``{'result': 'sql://...', 'rows': [...]}`` or ``{'searched': ...}``) into
    ``reads``. Extracting only their real handle URIs avoids shipping tens of KB
    of raw Python dict reprs on every ``GET /api/assist/jobs`` while keeping every
    opened/queried handle intact and deduplicated.
    """
    out: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if not isinstance(val, str):
            return
        s = val.strip()
        if not s or s in seen:
            return
        seen.add(s)
        out.append(s)

    for entry in raw or ():
        obj: Any = None
        if isinstance(entry, Mapping):
            obj = entry
        else:
            s = str(entry).strip()
            if not s:
                continue
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = ast.literal_eval(s)
                    if isinstance(parsed, Mapping):
                        obj = parsed
                except (ValueError, SyntaxError):
                    try:
                        parsed = json.loads(s)
                        if isinstance(parsed, Mapping):
                            obj = parsed
                    except ValueError:
                        obj = None
                if obj is None:
                    # Unparseable giant dict repr: never ship raw repr text as a handle.
                    continue
            else:
                _add(s)
                continue
        for key in ("result", "citation", "handle", "url"):
            val = obj.get(key)
            if isinstance(val, str) and "://" in val:
                _add(val)
        for list_key in ("opened", "documents", "records"):
            vals = obj.get(list_key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, Mapping):
                        for k in ("citation", "handle", "url"):
                            v = item.get(k)
                            if isinstance(v, str) and "://" in v:
                                _add(v)
                                break
                    elif isinstance(item, str) and "://" in item:
                        _add(item)
    return out


def _compact_tool_reads(raw: Any) -> list[Any]:
    """Keep tool lookup metadata while omitting duplicated full write bodies from
    ``plx.prepare_write`` calls (whose full payload is already present in ``proposals``)."""
    out: list[Any] = []
    for entry in raw or ():
        if not isinstance(entry, Mapping):
            out.append(entry)
            continue
        if entry.get("tool") == "plx.prepare_write" and isinstance(entry.get("arguments"), Mapping):
            args = dict(entry["arguments"])
            change = args.get("change")
            if isinstance(change, Mapping):
                compact_change: dict[str, Any] = {}
                for k, v in change.items():
                    if k in _PREPARE_WRITE_HEAVY_FIELDS:
                        continue
                    compact_change[k] = v
                args["change"] = compact_change
            out.append({**entry, "arguments": args})
        else:
            out.append(entry)
    return out


def shown(job: Mapping[str, Any], *, include_instruction: bool = True) -> m.AssistJob:
    """A folded job as the API's model. The person's edits are applied to the proposals they review, so the
    page shows what a prepare would use."""
    from operating import autopilot_jobs as ajobs
    pieces = []
    for p in job["pieces"]:
        props = copy.deepcopy(p.get("proposals") or [])
        for idx, fields in (p.get("edits") or {}).items():
            if idx.isdigit() and int(idx) < len(props):
                change = props[int(idx)].setdefault("arguments", {}).setdefault("change", {})
                if isinstance(change, dict) and isinstance(fields, Mapping):
                    _apply_edits_to_change(change, fields)
        over = max(0, len(props) - ajobs.MOST)
        pieces.append(m.AssistJobPiece(
            n=p["n"], title=strip_job_metadata(strip_internal_uris(p.get("title", ""))),
            instruction=p.get("instruction", "") if include_instruction else "",
            status=p.get("status", "failed"), why=p.get("why", ""),
            message=_clean_message(p.get("why", ""), p.get("message", ""), piece=True),
            summary=strip_internal_uris(p.get("summary", "")), reply=p.get("reply", ""),
            ask=_clean_ask(p.get("ask")), proposals=props,
            documents=[dict(d) for d in p.get("documents") or [] if isinstance(d, Mapping)],
            todos=_clean_todos(p.get("todos")),
            note=strip_internal_uris(p.get("note", "")), warning=strip_internal_uris(p.get("warning", "")),
            nothing=strip_internal_uris(p.get("nothing", "")), held_back=_clean_held_back(p.get("held_back")),
            reads=_clean_reads(p.get("reads")), tool_reads=_compact_tool_reads(p.get("tool_reads")),
            reads_traced=bool(p.get("reads_traced", True)),
            records_unread=[strip_internal_uris(x) for x in p.get("records_unread") or []],
            unread_reads=_clean_unread_reads(p.get("unread_reads")), planned_records=p.get("planned_records") or [],
            decision=p.get("decision", ""), edited_text=p.get("edited_text", ""),
            prepared_ids={str(k): v for k, v in (p.get("prepared_ids") or {}).items()},
            prepared_missing=[str(x) for x in p.get("prepared_missing") or []],
            changes_over_limit=over, usd=p.get("usd"),
            premise=_shown_premise(p.get("premise"))))
    fallbacks = [fb for fb in (clean_fallback(f) for f in job.get("fallbacks") or ()) if fb]
    checklist = [m.AssistJobChecklistItem(text=strip_internal_uris(c.get("text", "")), piece=c.get("piece"))
                 for c in job["checklist"]]
    return m.AssistJob(
        job_id=job["job_id"], text=strip_job_metadata(job["text"]), status=job["status"], reason=job["reason"],
        message=_clean_message(job.get("reason", ""), job.get("message", ""), piece=False),
        progress=job["progress"], requested_at=_iso(job["requested_at"]),
        summary=strip_internal_uris(job["summary"]), checklist=checklist,
        found=strip_internal_uris(job["found"]), not_found=strip_internal_uris(job["not_found"]),
        nothing=strip_internal_uris(job["nothing"]), planned=job["planned"], unread=job["unread"],
        fallbacks=fallbacks, unread_reads=_clean_unread_reads(job.get("unread_reads")),
        plan_reads=_clean_reads(job["plan_reads"]), pieces=pieces, usd=job["usd"],
        from_item=job.get("from_item"))


def _held(backend: Any, reader: Reader) -> Optional[frozenset[str]]:
    """The reader's markings (their grant), decided on the access worker; None when there is no grant."""
    def job(view: Any) -> Optional[frozenset[str]]:
        grant = getattr(getattr(view, "access", None), "grant", None)
        if grant is None:
            return None
        with view._request():
            return frozenset(grant()[1])
    # ahead of the queued page reads (``serving.access_run``): behind them the jobs list held
    # its Assist connection 60.3 s for this (12-02 11:11 AM ET)
    from .serving import access_run
    return access_run(backend, reader, job, timeout=60)


def recheck(backend: Any, reader: Reader, pg: Any, jobs: list[dict[str, Any]]) -> None:
    """Every prepared piece re-checked against the records it cites (``operating.premise``) each time it is
    listed or opened: a piece a cited record moved under is ``outdated`` (never Ready), with what changed; a
    check that could not run says so on the piece (``premise.status`` unchecked) and leaves it as it was."""
    from operating import premise
    from operating.assist_job import _extract_reads_from_trace
    items: dict[tuple[str, int], tuple[list[str], Any]] = {}
    for job in jobs:
        for p in job["pieces"]:
            if p.get("status") == "prepared":
                cited = premise.cited_records([
                    p.get("planned_records") or [], _extract_reads_from_trace(p.get("reads") or [], p.get("tool_reads") or []),
                    p.get("proposals") or [], p.get("todos") or [], p.get("ask") or {}])
                items[(job["job_id"], int(p["n"]))] = (cited, p.get("at"))
    if not items:
        return
    got = premise.check(pg, items, held=lambda: _held(backend, reader))
    for job in jobs:
        for p in job["pieces"]:
            said = got.get((job["job_id"], int(p["n"])))
            if said is not None:
                p["premise"] = said
                if said["status"] == "changed":
                    p["status"] = "outdated"


def prepared_known(backend: Any, reader: Reader, jobs: list[dict[str, Any]]) -> None:
    """Each piece's prepared changes as the desk holds them: an id the reader's desk does not hold (a
    prepare logged by another server's state, walk 12-01: a green "Prepared" badge and a 404 card) is
    taken off ``prepared_ids`` and named in ``prepared_missing``, so the change is prepared again on review.
    A desk that cannot be read leaves the pieces as they are (logged)."""
    ids = {pid for job in jobs for p in job["pieces"] for pid in (p.get("prepared_ids") or {}).values()}
    if not ids:
        return
    try:
        desk, person = backend._pw_desk(reader), backend._pw_person(reader)
        held = {c["prepared_id"] for c in desk.mine(person, open_only=False)}
    except Exception as exc:  # noqa: BLE001 - not known: the pieces keep their ids, said in the log
        LOG.warning("assist jobs: prepared changes not checked against the desk (%s)", type(exc).__name__)
        return
    for job in jobs:
        for p in job["pieces"]:
            gone = {i: pid for i, pid in (p.get("prepared_ids") or {}).items() if pid not in held}
            if gone:
                p["prepared_ids"] = {i: pid for i, pid in p["prepared_ids"].items() if i not in gone}
                p["prepared_missing"] = sorted(gone.values())


def _job(backend: Any, reader: Reader, job_id: str) -> dict[str, Any]:
    from operating import assist_job as aj
    pool = _pool(backend)
    if pool is None:
        raise UserFacing("action_refused", "Jobs are not available here.", 409)
    try:
        with pool.connection() as pg:
            rows = aj.rows_of(pg, job_id)
            if rows and rows[0]["person"] == _person(backend, reader):   # another person's job is not found
                job = aj.fold(rows)
                recheck(backend, reader, pg, [job])
                prepared_known(backend, reader, [job])
                return job
    except Exception as exc:  # noqa: BLE001 - missing 0082 migration surfaced cleanly
        if _is_missing_table(exc):
            LOG.info("assist jobs: assist.job_log missing (%s)", exc)
            raise UserFacing("action_refused", "Jobs are not ready on this server yet (migration 0082 pending).", 409) from None
        raise
    raise UserFacing("not_found", "That job is not on your list.", 404)   # none, or another person's


def _append(backend: Any, job_id: str, person: str, what: str, detail: Mapping[str, Any]) -> None:
    from operating import assist_job as aj
    if what not in aj.PERSON_WHATS:
        raise ValueError(what)
    try:
        with _pool(backend).connection() as pg:
            pg.execute(f"INSERT INTO {aj.TABLE} (job_id, person, what, detail) VALUES (%s, %s, %s, %s)",
                       (job_id, person, what, json.dumps(dict(detail), default=str)))
            pg.commit()        # the pool's hand-back rolls an open transaction back
    except Exception as exc:  # noqa: BLE001 - missing 0082 migration surfaced cleanly
        if _is_missing_table(exc):
            LOG.info("assist jobs: assist.job_log missing (%s)", exc)
            raise UserFacing("action_refused", "Jobs are not ready on this server yet (migration 0082 pending).", 409) from None
        raise


def _listed_card(backend: Any, reader: Reader, item_id: str) -> str:
    """The card a job is started from, only when it is on the reader's own list as the list shows it
    (else 404, as for a card that does not exist): a job never claims a card the reader cannot see."""
    from . import assist_routes
    if str(item_id).startswith("ap_"):
        if not any(i.item_id == item_id for i in backend._prepared_read(reader).items):
            raise UserFacing("not_found", "That item is not on your list.", 404)
        return item_id
    got = assist_routes.matters_list(backend, reader, all_ages=True, include_queue=False, matter_id=item_id)
    if not any(i.item_id == item_id for i in got.items):
        raise UserFacing("not_found", "That item is not on your list.", 404)
    return item_id


def request_job(backend: Any, reader: Reader, text: str, options: Optional[Mapping[str, Any]] = None,
                from_item: Optional[str] = None) -> str:
    """Log one job as ``reader`` (a ``requested`` row; the worker takes it from there) and return its
    id. The caller holds the reader's confirm (a job runs the model at a cost)."""
    from operating import assist_job as aj
    from operating.card_text import mask_served
    if _pool(backend) is None:
        raise UserFacing("action_refused", "Jobs are not available here.", 409)
    person = _person(backend, reader)
    job_id = aj.new_job_id()
    detail: dict[str, Any] = {"text": mask_served(" ".join(str(text or "").split()))}
    if options:
        detail["options"] = _mask_options(dict(options), mask_served)
    if from_item:
        detail["from_item"] = _listed_card(backend, reader, from_item)
    _append(backend, job_id, person, "requested", detail)
    return job_id


def install(app: Any, backend: Any, reader: Callable[..., Reader]) -> None:

    @app.get("/api/assist/jobs", response_model=m.AssistJobs, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def jobs_list(who: Reader = Depends(reader)) -> m.AssistJobs:
        """Your jobs, newest first, with their pieces."""
        from operating import assist_job as aj
        pool = _pool(backend)
        if pool is None:
            return m.AssistJobs(status="not_run", reason="the Assist store is not connected here")
        person = _person(backend, who)
        try:
            with pool.connection() as pg:
                folded = aj.jobs_of(pg, [person], recent=None)
                recheck(backend, who, pg, folded)
            prepared_known(backend, who, folded)
        except Exception as exc:  # noqa: BLE001 - missing 0082 migration returns not_run instead of 500
            if _is_missing_table(exc):
                LOG.info("assist jobs: assist.job_log missing (%s)", exc)
                return m.AssistJobs(status="not_run",
                                    reason="Jobs are not ready on this server yet (migration 0082 pending).")
            raise
        return m.AssistJobs(jobs=[shown(j, include_instruction=False) for j in folded if not is_test_artifact_job(j)])

    @app.post("/api/assist/jobs", response_model=m.AssistJob, tags=["actions"], responses=_ERR)
    def job_request(body: AssistJobRequestBody, who: Reader = Depends(reader)) -> m.AssistJob:
        """Hand Assist a whole job. It plans, reads and prepares every piece; nothing is sent or written."""
        pool = _pool(backend)
        if pool is None:
            raise UserFacing("action_refused", "Jobs are not available here.", 409)
        text = " ".join(body.text.split())
        if not text:
            raise UserFacing("invalid_request", "Say what the job is.", 422)
        if not body.confirmed:      # walk 12-01: "Review pricing" started a paid job with no confirm
            raise UserFacing("confirm_required", "Starting an Assist job runs the model at a cost. Confirm "
                             "to start it.", 428)
        job_id = request_job(backend, who, text, body.options, body.from_item)
        return shown(_job(backend, who, job_id))

    @app.get("/api/assist/jobs/{job_id}/pieces/{n}/evidence", response_model=m.CardEvidence, tags=["actions"],
             responses=_ERR)
    def piece_evidence(job_id: str, n: int, who: Reader = Depends(reader)) -> m.CardEvidence:
        """Why and evidence for one piece of your own job: each source it stands on, opened as you,
        with the line that bears on it and a link into the original (the card evidence of an item)."""
        from . import card_evidence
        return card_evidence.for_piece(backend, who, _job(backend, who, job_id), n)

    @app.post("/api/assist/jobs/{job_id}/stop", response_model=m.AssistJob, tags=["actions"], responses=_ERR)
    def job_stop(job_id: str, who: Reader = Depends(reader)) -> m.AssistJob:
        """Stop a job: no more sessions start; the pieces already prepared stay."""
        job = _job(backend, who, job_id)
        if job["status"] in ("stopped", "finished", "failed"):
            return shown(job)
        if not job["stop_asked"]:
            _append(backend, job_id, job["person"], "stop", {})
        return shown(_job(backend, who, job_id))

    def piece_of(job: Mapping[str, Any], n: int) -> Mapping[str, Any]:
        found = next((p for p in job["pieces"] if p["n"] == n), None)
        if found is None:
            raise UserFacing("not_found", "That piece is not on this job.", 404)
        return found

    @app.post("/api/assist/jobs/{job_id}/pieces/{n}/decision", response_model=m.AssistJob, tags=["actions"],
              responses=_ERR)
    def piece_decide(job_id: str, n: int, body: AssistJobDecisionBody, who: Reader = Depends(reader)) -> m.AssistJob:
        """Approve, dismiss or edit one piece. Recorded only: nothing is sent or written."""
        job = _job(backend, who, job_id)
        piece = piece_of(job, n)
        if body.decision == "edited" and not (body.text.strip() or body.edits):
            raise UserFacing("invalid_request", "Say what to change.", 422)
        normalized_edits: dict[str, dict[str, Any]] = {}
        props = piece.get("proposals") or []
        for idx, fields in body.edits.items():
            if not idx.isdigit() or int(idx) >= len(props):
                raise UserFacing("invalid_request", "That change is not on this piece.", 422)
            normalized_edits[idx] = _normalize_edit_fields(fields)
        _append(backend, job_id, job["person"], "decided",
                {"piece": n, "decision": body.decision, "text": body.text, "edits": normalized_edits})
        return shown(_job(backend, who, job_id))

    @app.post("/api/assist/jobs/{job_id}/pieces/{n}/changes/{index}/prepare", response_model=m.PreparedWrite,
              tags=["actions"], responses=_ERR)
    def piece_prepare(job_id: str, n: int, index: int, who: Reader = Depends(reader)) -> m.PreparedWrite:
        """Review one proposed change of a piece: prepared through the desk as you (nothing written); confirm it
        in two steps on ``/api/prepared/{id}``. A change reviewed before answers the card it became."""
        from operating import autopilot_jobs as ajobs
        from operating import prepared_writes as pw
        job = _job(backend, who, job_id)
        piece = piece_of(job, n)
        if piece.get("status") == "outdated" and not (piece.get("prepared_ids") or {}).get(index):
            moved = ", ".join(c.get("label") or c.get("record_id") or "a record"
                              for c in (piece.get("premise") or {}).get("changed") or [])
            raise UserFacing("action_refused", f"The records this change rests on changed after it was prepared "
                             f"({moved}). Run the job again to prepare it from what they say now.", 409)
        raw_proposals = list(piece.get("proposals") or ())
        proposals = ajobs.kept(raw_proposals)
        if index >= ajobs.MOST and index < len(raw_proposals):
            raise UserFacing(
                "action_refused",
                f"The desk prepares at most {ajobs.MOST} changes per piece; this piece holds {len(raw_proposals)}.",
                409,
            )
        if not 0 <= index < len(proposals):
            raise UserFacing("not_found", "That change is not on this piece.", 404)
        made = (piece.get("prepared_ids") or {}).get(index)
        desk, person = backend._pw_desk(who), backend._pw_person(who)
        if made:
            try:
                card = desk.card(person, made)
            except pw.Refused:
                card = None
            if backend._apa_job_stage(card) != "again":
                return backend._pw_card(card)
        proposal = copy.deepcopy(proposals[index])
        piece_edits = (piece.get("edits") or {}).get(str(index)) or {}
        if isinstance(piece_edits, Mapping) and piece_edits:
            is_bc = str(proposal.get("arguments", {}).get("system") or "").strip().lower() == "bc"
            _apply_edits_to_change(
                proposal["arguments"].setdefault("change", {}),
                piece_edits,
                bc_strict=is_bc,
                arguments=proposal["arguments"],
            )
        pid = backend.prepare_proposal(who, proposal, origin="assist_job", citations=[
            r for r in (piece.get("reads") or []) if isinstance(r, str)])
        _append(backend, job_id, job["person"], "prepared", {"piece": n, "index": index, "prepared_id": pid})
        return backend._pw_card(backend._pw_do(lambda: desk.card(person, pid)))
