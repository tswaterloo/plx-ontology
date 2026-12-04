"""Company Brand & Logo Kit, structured repo template catalog, and uploaded-file
template extraction routes for the Templates & Skills Studio.

* ``GET /api/brand-kit`` / ``PUT /api/brand-kit`` / ``DELETE /api/brand-kit/logo``:
  Workspace brand identity (company name, document header/footer, primary accent color,
  and strictly validated PNG/JPEG/WEBP/SVG company logo <= 512 KB). Stored privately
  (0600 inside 0700) under ``<state_dir>/brand-kit/brand_kit.json`` (in-memory fallback
  when no state directory is configured). Writes require owner or workspace admin access
  and are refused in View-As sessions (HTTP 403).
* ``GET /api/templates/repo``:
  Returns versioned repo-pinned structured blueprints (``templates/petra/*`` and
  ``templates/plx/customer_quote.json``) with tabs, required fields, currency policy,
  standard terms, and placeholders for visual browsing and 1-click Ask launch.
* ``POST /api/templates/extract-file``:
  Extracts clean text, section structure, and optional record-matched ``{{placeholders}}``
  from an uploaded ``.docx``, ``.xlsx``, ``.pptx``, ``.md``, ``.txt``, or ``.csv`` file
  (base64 JSON payload, <= 5 MB) so users can turn existing files into saved templates.

Evidence label: ``isolated-fixture`` (``operator_api/tests/test_brand_api.py``).
"""
from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable, Mapping, Optional
from xml.etree import ElementTree as ET

from fastapi import Depends, FastAPI, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from operating import doc_read as dr
from operating import repo_templates as rt
from operating.file_modes import keep_private

from . import feedback as fb
from . import memory as mem
from . import models as m
from . import templates as tp
from .auth import Reader
from .errors import RecordNotFound, UserFacing

MAX_LOGO_BYTES = 512 * 1024               # 512 KB raw decoded logo limit
MAX_LOGO_DATA_URL_CHARS = 760_000         # base64 envelope for 512 KB
MAX_EXTRACT_FILE_BYTES = 5 * 1024 * 1024  # 5 MB raw uploaded template file limit
MAX_EXTRACT_B64_CHARS = 7_500_000
MAX_EXTRACT_UNZIPPED_BYTES = 20 * 1024 * 1024  # 20 MB ZIP bomb ceiling

MAX_SVG_ELEMENTS = 2000
MAX_SVG_USE_ELEMENTS = 20
MAX_SVG_DEPTH = 32

ALLOWED_LOGO_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/svg+xml",
})
ALLOWED_EXTRACT_EXTENSIONS = frozenset({".docx", ".xlsx", ".pptx", ".md", ".txt", ".csv"})
_EXPECTED_EXTRACT_KIND: dict[str, str] = {
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pptx": "pptx",
    ".md": "text",
    ".txt": "text",
    ".csv": "text",
}

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_DATA_URL_RE = re.compile(
    r"^data:(image/(?:png|jpeg|webp|svg\+xml));base64,([A-Za-z0-9+/=\s]+)$"
)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9 ._()-]+")
_SAFE_FRAGMENT_REF_RE = re.compile(r"^#[A-Za-z_][A-Za-z0-9_.:-]{0,127}$")

_SVG_FORBIDDEN_TAGS = frozenset({
    "a",
    "animate",
    "animatecolor",
    "animatemotion",
    "animatetransform",
    "applet",
    "audio",
    "base",
    "button",
    "canvas",
    "discard",
    "embed",
    "feimage",
    "foreignobject",
    "form",
    "handler",
    "iframe",
    "input",
    "link",
    "listener",
    "math",
    "meta",
    "mpath",
    "object",
    "portal",
    "script",
    "set",
    "slot",
    "template",
    "textarea",
    "video",
})
_SVG_DANGEROUS_PREAMBLE_RE = re.compile(
    r"<!\s*(?:DOCTYPE|ENTITY)\b|<\?\s*xml-stylesheet\b",
    re.I,
)
_SVG_CSS_DANGER_RE = re.compile(
    r"\\|@import|expression\s*\(|image-set\s*\(|javascript\s*:|vbscript\s*:",
    re.I,
)
_SVG_URL_OPEN_RE = re.compile(r"url\s*\(", re.I)
_SVG_URL_CALL_RE = re.compile(r"url\s*\(([^)]*)\)", re.I)
_SVG_IMAGE_SET_RE = re.compile(r"image-set\s*\(", re.I)
_SVG_PAINT_ATTRS = frozenset({
    "style",
    "fill",
    "stroke",
    "filter",
    "clip-path",
    "mask",
    "cursor",
    "marker",
    "marker-start",
    "marker-mid",
    "marker-end",
})

_ERR = {
    401: {"model": m.ErrorResponse},
    403: {"model": m.ErrorResponse},
    422: {"model": m.ErrorResponse},
    503: {"model": m.ErrorResponse},
}

DEFAULT_ACCENT_COLOR = "#0f172a"


class BrandKitPayload(BaseModel):
    company_name: str = Field(default="", max_length=120)
    header_text: str = Field(default="", max_length=240)
    footer_text: str = Field(default="", max_length=240)
    accent_color: str = Field(default=DEFAULT_ACCENT_COLOR, max_length=16)
    logo_data_url: Optional[str] = Field(default=None, max_length=MAX_LOGO_DATA_URL_CHARS)
    logo_filename: Optional[str] = Field(default=None, max_length=120)


class BrandKitResponse(BaseModel):
    company_name: str = ""
    header_text: str = ""
    footer_text: str = ""
    accent_color: str = DEFAULT_ACCENT_COLOR
    logo_data_url: Optional[str] = None
    logo_filename: Optional[str] = None
    logo_mime: Optional[str] = None
    logo_size_bytes: int = 0
    updated_at: Optional[str] = None
    updated_by: Optional[str] = None
    can_edit: bool = False


class RepoTemplateTab(BaseModel):
    name: str
    purpose: str = ""


class RepoTemplateEntry(BaseModel):
    repo_id: str
    template_id: str
    title: str
    description: str = ""
    doc_type: str = "other"
    output_format: str = "xlsx"
    version: str = "1.0.0"
    tags: list[str] = Field(default_factory=list)
    required_fields: list[str] = Field(default_factory=list)
    placeholders: list[str] = Field(default_factory=list)
    tabs: list[RepoTemplateTab] = Field(default_factory=list)
    standard_terms: list[str] = Field(default_factory=list)
    currency_policy: Optional[dict[str, Any]] = None
    body_preview: str = ""
    ask_prompt: str = ""
    source: str = "repo"


class RepoTemplateListResponse(BaseModel):
    templates: list[RepoTemplateEntry] = Field(default_factory=list)


class ExtractTemplateFileRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    data: str = Field(min_length=1, max_length=MAX_EXTRACT_B64_CHARS)
    record: Optional[str] = Field(default=None, max_length=700)


class ExtractTemplateFileResponse(BaseModel):
    suggested_name: str
    suggested_doc_type: m.TemplateDocType
    detected_format: str
    body: str
    sections: list[str] = Field(default_factory=list)
    replaced: list[m.TemplateReplaced] = Field(default_factory=list)
    record: Optional[m.ObjectRef] = None
    truncated: bool = False


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def _sanitize_filename(name: Optional[str], fallback: str = "logo") -> str:
    base = Path(str(name or "").replace("\\", "/")).name
    clean = _SAFE_FILENAME_RE.sub("_", base).strip(" ._")
    return clean[:120] or fallback


def _is_brand_editor(backend: Any, reader: Reader) -> bool:
    """True only for a workspace owner or configured admin (never in view-as; fails closed)."""
    session = getattr(reader, "session", None)
    if session is None or getattr(session, "view_as", False):
        return False
    decide = getattr(backend, "_is_owner", None)
    try:
        if callable(decide):
            if bool(decide(reader)):
                return True
        elif fb.owner_open(session):
            return True
    except Exception:  # noqa: BLE001 - fail closed when owner check cannot decide
        return False
    try:
        named = {
            v.strip().lower()
            for v in (os.environ.get("PLX_FEEDBACK_ADMINS") or "").split(",")
            if v.strip()
        }
        if not named:
            return False
        held = {
            str(v).lower()
            for v in (
                *getattr(session, "identities", ()),
                *getattr(session, "principals", ()),
            )
        }
        if reader.email:
            held.add(reader.email.lower())
        return bool(named & held)
    except Exception:  # noqa: BLE001 - fail closed
        return False


def _actor_label(who: Reader) -> Optional[str]:
    """Human-readable editor label without exposing internal principal keys."""
    for candidate in (
        getattr(who, "display_name", None),
        getattr(who, "name", None),
        getattr(who, "email", None),
    ):
        text = str(candidate or "").strip()
        if text:
            return text[:120]
    return None


def _check_svg_url_references(raw_value: str) -> None:
    """Reject any non-fragment url(...), image-set(...), or CSS escape in an SVG attribute."""
    if _SVG_IMAGE_SET_RE.search(raw_value):
        raise UserFacing("invalid_logo", "SVG logo may not use image-set() references.", 422)
    opens = len(_SVG_URL_OPEN_RE.findall(raw_value))
    matches = list(_SVG_URL_CALL_RE.finditer(raw_value))
    if opens != len(matches):
        raise UserFacing(
            "invalid_logo",
            "SVG logo url() references may only point to local #id definitions.",
            422,
        )
    for match in matches:
        inner = match.group(1).strip().strip("\"'").strip()
        if "\\" in inner or not _SAFE_FRAGMENT_REF_RE.match(inner):
            raise UserFacing(
                "invalid_logo",
                "SVG logo url() references may only point to local #id definitions.",
                422,
            )


def _validate_svg(raw: bytes) -> bytes:
    """Strictly verify an uploaded SVG contains no scripting, external loads, or XML abuse,
    and return re-serialized UTF-8 XML bytes."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise UserFacing("invalid_logo", "SVG logo must be valid UTF-8 text.", 422) from None
    if _SVG_DANGEROUS_PREAMBLE_RE.search(text):
        raise UserFacing(
            "invalid_logo",
            "SVG logo contains disallowed DOCTYPE, ENTITY, or stylesheet directives.",
            422,
        )
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, RecursionError):
        raise UserFacing("invalid_logo", "SVG logo could not be parsed as valid XML.", 422) from None
    if _local_tag(root.tag) != "svg":
        raise UserFacing("invalid_logo", "SVG logo root element must be <svg>.", 422)

    elem_count = 0
    use_count = 0
    stack: list[tuple[ET.Element, int]] = [(root, 1)]

    while stack:
        elem, depth = stack.pop()
        if depth > MAX_SVG_DEPTH:
            raise UserFacing(
                "invalid_logo",
                "SVG logo exceeds maximum nesting depth.",
                422,
            )
        elem_count += 1
        if elem_count > MAX_SVG_ELEMENTS:
            raise UserFacing(
                "invalid_logo",
                "SVG logo exceeds maximum allowed element count.",
                422,
            )
        tag = _local_tag(elem.tag)
        if tag in _SVG_FORBIDDEN_TAGS:
            raise UserFacing(
                "invalid_logo",
                f"SVG logo contains disallowed <{tag}> element.",
                422,
            )
        if tag == "use":
            use_count += 1
            if use_count > MAX_SVG_USE_ELEMENTS:
                raise UserFacing(
                    "invalid_logo",
                    "SVG logo contains too many <use> references.",
                    422,
                )
        if tag == "style":
            css = "".join(elem.itertext())
            if _SVG_CSS_DANGER_RE.search(css):
                raise UserFacing("invalid_logo", "SVG logo stylesheet contains unsafe directives.", 422)
            _check_svg_url_references(css)

        for attr_key, attr_val in elem.attrib.items():
            attr_name = _local_tag(attr_key)
            val = str(attr_val or "").strip()
            if attr_name.startswith("on"):
                raise UserFacing(
                    "invalid_logo",
                    "SVG logo may not contain inline event handlers.",
                    422,
                )
            if attr_name in ("href", "src", "action", "formaction"):
                if val and not _SAFE_FRAGMENT_REF_RE.match(val):
                    raise UserFacing(
                        "invalid_logo",
                        "SVG logo may not reference external or script URIs.",
                        422,
                    )
            if attr_name in _SVG_PAINT_ATTRS:
                if _SVG_CSS_DANGER_RE.search(val):
                    raise UserFacing("invalid_logo", "SVG logo style attribute is unsafe.", 422)
            if val:
                _check_svg_url_references(val)

        for child in elem:
            stack.append((child, depth + 1))

    ET.register_namespace("", "http://www.w3.org/2000/svg")
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    serialized = ET.tostring(root, encoding="utf-8")
    if len(serialized) > MAX_LOGO_BYTES:
        raise UserFacing("invalid_logo", "Logo must be 512 KB or smaller.", 422)
    return serialized


def validate_logo_data_url(data_url: str) -> tuple[str, str, int]:
    """Validate a base64 image data URL and return ``(normalized_data_url, mime, byte_size)``."""
    trimmed = (data_url or "").strip()
    match = _DATA_URL_RE.match(trimmed)
    if not match:
        raise UserFacing(
            "invalid_logo",
            "Logo must be a PNG, JPEG, WEBP, or SVG image.",
            422,
        )
    mime = match.group(1).lower()
    if mime not in ALLOWED_LOGO_MIMES:
        raise UserFacing("invalid_logo", "Logo must be a PNG, JPEG, WEBP, or SVG image.", 422)
    b64_payload = re.sub(r"\s+", "", match.group(2))
    try:
        raw = base64.b64decode(b64_payload, validate=True)
    except (binascii.Error, ValueError):
        raise UserFacing("invalid_logo", "Logo image encoding is invalid.", 422) from None
    if not raw:
        raise UserFacing("invalid_logo", "Logo file is empty.", 422)
    if len(raw) > MAX_LOGO_BYTES:
        raise UserFacing(
            "invalid_logo",
            "Logo must be 512 KB or smaller.",
            422,
        )
    if mime == "image/png" and not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise UserFacing("invalid_logo", "File does not look like a valid PNG image.", 422)
    if mime == "image/jpeg" and not raw.startswith(b"\xff\xd8\xff"):
        raise UserFacing("invalid_logo", "File does not look like a valid JPEG image.", 422)
    if mime == "image/webp" and not (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"):
        raise UserFacing("invalid_logo", "File does not look like a valid WEBP image.", 422)
    if mime == "image/svg+xml":
        raw = _validate_svg(raw)
    normalized = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
    return normalized, mime, len(raw)


def _check_no_secrets(*texts: str) -> None:
    secret_check = getattr(mem, "looks_secret", None)
    if callable(secret_check):
        for text in texts:
            if text and secret_check(text):
                raise UserFacing(
                    "brand_refused",
                    "Brand fields cannot contain passwords, tokens, or secret keys.",
                    422,
                )


class BrandKitStore:
    """Private JSON persistence for company brand identity & logo."""

    def __init__(self, state_dir: Optional[Path] = None) -> None:
        self._dir = (Path(state_dir) / "brand-kit") if state_dir is not None else None
        self._path = (self._dir / "brand_kit.json") if self._dir is not None else None
        self._lock = threading.Lock()
        self._memory: dict[str, Any] = self._empty()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {
            "company_name": "",
            "header_text": "",
            "footer_text": "",
            "accent_color": DEFAULT_ACCENT_COLOR,
            "logo_data_url": None,
            "logo_filename": None,
            "logo_mime": None,
            "logo_size_bytes": 0,
            "updated_at": None,
            "updated_by": None,
        }

    def _read_unlocked(self) -> dict[str, Any]:
        if self._path is None:
            return dict(self._memory)
        if not self._path.exists():
            return self._empty()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return self._empty()
        except (OSError, ValueError):
            return self._empty()
        base = self._empty()
        base.update({k: raw[k] for k in base if k in raw})
        return base

    def _write_unlocked(self, data: Mapping[str, Any]) -> dict[str, Any]:
        clean = self._empty()
        clean.update({k: data[k] for k in clean if k in data})
        if self._path is None or self._dir is None:
            self._memory = clean
            return dict(clean)
        self._dir.mkdir(parents=True, exist_ok=True)
        keep_private(self._dir, 0o700)
        fd, tmp_name = tempfile.mkstemp(dir=str(self._dir), prefix=".brand_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(clean, fh, indent=2, sort_keys=True)
            keep_private(tmp_name, 0o600)
            os.replace(tmp_name, self._path)
            keep_private(self._path, 0o600)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return dict(clean)

    def read(self) -> dict[str, Any]:
        with self._lock:
            return self._read_unlocked()

    def write(self, data: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self._write_unlocked(data)

    def update(self, mutator: Callable[[dict[str, Any]], Mapping[str, Any]]) -> dict[str, Any]:
        """Atomically read, mutate, and persist under a single lock acquisition."""
        with self._lock:
            current = self._read_unlocked()
            updated = mutator(current)
            return self._write_unlocked(updated)


def _format_repo_entries(templates_dir: Optional[Path] = None) -> list[RepoTemplateEntry]:
    entries: list[RepoTemplateEntry] = []
    seen: set[str] = set()

    all_petra = rt._load_all_templates(templates_dir)
    for tid in sorted(all_petra):
        tpl = all_petra[tid]
        spec = tpl.get("spec") if isinstance(tpl.get("spec"), Mapping) else None
        raw_tabs = (spec.get("tabs") if spec else None) or []
        tabs = [
            RepoTemplateTab(name=str(t.get("name") or ""), purpose=str(t.get("purpose") or ""))
            for t in raw_tabs
            if isinstance(t, Mapping) and t.get("name")
        ]
        req_fields = [str(f) for f in ((spec.get("required_fields") if spec else None) or [])]
        std_terms = [str(t) for t in ((spec.get("standard_terms") if spec else None) or [])]
        placeholders = [str(p) for p in (tpl.get("placeholders") or [])]
        currency_policy = (
            dict(spec["currency_policy"])
            if spec and isinstance(spec.get("currency_policy"), Mapping)
            else None
        )
        body_preview = str(tpl.get("body") or "").strip()[:4000]
        fmt = str(tpl.get("output_format") or "xlsx").lower()
        title = str(tpl.get("title") or tid)
        ask_prompt = f"Use the {title} template (repo:{tid}) for "
        entries.append(
            RepoTemplateEntry(
                repo_id=f"repo:{tid}",
                template_id=tid,
                title=title,
                description=str(tpl.get("description") or ""),
                doc_type=str(tpl.get("doc_type") or "other"),
                output_format=fmt,
                version=str(tpl.get("version") or "1.0.0"),
                tags=[str(t) for t in (tpl.get("tags") or [])],
                required_fields=req_fields,
                placeholders=placeholders,
                tabs=tabs,
                standard_terms=std_terms,
                currency_policy=currency_policy,
                body_preview=body_preview,
                ask_prompt=ask_prompt,
            )
        )
        seen.add(tid)

    base_dir = Path(templates_dir).parent if templates_dir is not None else rt.REPO_TEMPLATES_DIR.parent
    plx_quote = base_dir / "plx" / "customer_quote.json"
    if plx_quote.is_file():
        try:
            spec = json.loads(plx_quote.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            spec = None
        if isinstance(spec, Mapping):
            tid = str(spec.get("template_id") or "plx_customer_quote")
            if tid not in seen:
                header_fields = [
                    str(pair[1])
                    for pair in (spec.get("header") or [])
                    if isinstance(pair, list) and len(pair) >= 2
                ]
                table_cols = list(((spec.get("table") or {}).get("item_columns") or []))
                tabs = [
                    RepoTemplateTab(
                        name="Quote Header",
                        purpose=", ".join(
                            str(p[0]).rstrip(":")
                            for p in (spec.get("header") or [])
                            if isinstance(p, list) and p
                        ),
                    ),
                    RepoTemplateTab(
                        name="Tier Price Table",
                        purpose=", ".join(str(c) for c in table_cols)
                        if table_cols
                        else "Item tiers and unit pricing",
                    ),
                    RepoTemplateTab(
                        name="Terms & Closing Email",
                        purpose="Standard payment/delivery terms and customer email draft",
                    ),
                ]
                entries.append(
                    RepoTemplateEntry(
                        repo_id=f"repo:{tid}",
                        template_id=tid,
                        title="Customer Tiered Quote (PDF & Email)",
                        description=str(
                            spec.get("chosen_because")
                            or "Standard branded customer quote layout with quantity tier pricing table, payment terms, and paired customer email."
                        ),
                        doc_type=str(spec.get("doc_type") or "quote"),
                        output_format=str(spec.get("output_format") or "pdf").lower(),
                        version=str(spec.get("version") or "1.0.0"),
                        tags=["quote", "pdf", "tiers", "email", "customer"],
                        required_fields=header_fields,
                        placeholders=header_fields,
                        tabs=tabs,
                        standard_terms=[str(t) for t in (spec.get("terms") or [])],
                        currency_policy=None,
                        body_preview="\n".join(
                            str(line) for line in ((spec.get("email") or {}).get("body") or [])
                        ),
                        ask_prompt="Build a customer quote in the standard PLX quote template for ",
                    )
                )
    return entries


def _infer_doc_type(filename: str, text: str) -> str:
    combined = f"{filename} {text[:1200]}".lower()
    if any(w in combined for w in ("certificate of analysis", "coa", "microbial", "assay")):
        return "coa"
    if any(w in combined for w in ("quote", "quotation", "tier pricing", "valid until")):
        return "quote"
    if any(w in combined for w in ("order confirmation", "sales order", "so-", "so ")):
        return "order_confirmation"
    if any(w in combined for w in ("price list", "pricing schedule", "rate card")):
        return "price_list"
    if any(w in combined for w in ("spec sheet", "specification", "technical data", "tds")):
        return "spec_sheet"
    if any(w in combined for w in ("proposal", "statement of work", "sow")):
        return "proposal"
    if any(w in combined for w in ("supplier", "vendor", "po ", "purchase order", "eta", "bol")):
        return "supplier_email"
    if any(w in combined for w in ("customer", "account", "dear ")):
        return "customer_email"
    if any(w in combined for w in ("form", "checklist", "inspection")):
        return "form"
    if any(w in combined for w in ("letter", "memo", "sincerely")):
        return "letter"
    return "other"


def _extract_sections(text: str) -> list[str]:
    sections: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        heading: Optional[str] = None
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
        elif line.startswith("=== ") and line.endswith(" ==="):
            heading = line.strip("= ").strip()
        elif line.startswith("--- ") and line.endswith(" ---"):
            heading = line.strip("- ").strip()
        elif len(line) <= 72 and line.endswith(":") and not line.startswith("|"):
            heading = line[:-1].strip()
        if heading:
            key = heading.lower()
            if key not in seen:
                seen.add(key)
                sections.append(heading[:80])
                if len(sections) >= 16:
                    break
    return sections


def _clean_stem_title(filename: str) -> str:
    stem = Path(filename.replace("\\", "/")).stem
    words = re.sub(r"[_-]+", " ", stem).strip()
    words = re.sub(r"\s+", " ", words)
    return words[:100] or "Uploaded template"


def _brand_store_for(backend: Any) -> BrandKitStore:
    store = getattr(backend, "_brand_kit_store", None)
    if isinstance(store, BrandKitStore):
        return store
    state_dir = getattr(backend, "state_dir", None)
    store = BrandKitStore(Path(state_dir) if state_dir is not None else None)
    try:
        setattr(backend, "_brand_kit_store", store)
    except Exception:
        pass
    return store


def install(app: FastAPI, backend: Any, reader: Callable[..., Any]) -> None:
    """Register Brand Kit, structured repo templates, and file-extract endpoints."""

    @app.get(
        "/api/templates/repo",
        response_model=RepoTemplateListResponse,
        tags=["templates"],
        responses={401: {"model": m.ErrorResponse}},
    )
    def templates_repo(who: Reader = Depends(reader)) -> Response:
        """Versioned structured blueprints pinned in the repository."""
        _ = who
        custom_dir = None
        fn = getattr(backend, "repo_templates_dir", None)
        if callable(fn):
            custom_dir = fn()
        entries = _format_repo_entries(custom_dir)
        payload = RepoTemplateListResponse(templates=entries).model_dump(mode="json")
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.post(
        "/api/templates/extract-file",
        response_model=ExtractTemplateFileResponse,
        tags=["templates"],
        responses=_ERR,
    )
    def templates_extract_file(
        body: ExtractTemplateFileRequest,
        who: Reader = Depends(reader),
    ) -> ExtractTemplateFileResponse:
        """Extract structured text and proposed placeholders from an uploaded template file."""
        clean_name = _sanitize_filename(body.name, fallback="template.txt")
        ext = Path(clean_name).suffix.lower()
        if ext not in ALLOWED_EXTRACT_EXTENSIONS:
            raise UserFacing(
                "extract_refused",
                "Upload a .docx, .xlsx, .pptx, .md, .txt, or .csv file.",
                422,
            )
        b64_payload = re.sub(r"\s+", "", body.data)
        try:
            raw = base64.b64decode(b64_payload, validate=True)
        except (binascii.Error, ValueError):
            raise UserFacing("extract_refused", "Uploaded file encoding is invalid.", 422) from None
        if not raw:
            raise UserFacing("extract_refused", "Uploaded file is empty.", 422)
        if len(raw) > MAX_EXTRACT_FILE_BYTES:
            raise UserFacing("extract_refused", "Uploaded file must be 5 MB or smaller.", 422)

        actual_kind = dr.kind_of(raw)
        expected_kind = _EXPECTED_EXTRACT_KIND.get(ext)
        if actual_kind != expected_kind:
            raise UserFacing(
                "extract_refused",
                f"File contents do not match the {ext} file extension.",
                422,
            )

        try:
            reading = dr.read(
                clean_name,
                raw,
                ocr=False,
                unzipped=MAX_EXTRACT_UNZIPPED_BYTES,
            )
        except (dr.Unread, RecursionError) as err:
            msg = str(err) if isinstance(err, dr.Unread) else "That file is too deeply nested to read."
            raise UserFacing("extract_refused", msg, 422) from None

        extracted = (reading.text or "").strip()
        if not extracted:
            raise UserFacing(
                "extract_refused",
                "No readable text was found in that file.",
                422,
            )
        truncated = len(extracted) > tp.MAX_BODY
        text_body = extracted[: tp.MAX_BODY]
        replaced: list[m.TemplateReplaced] = []
        ref: Optional[m.ObjectRef] = None

        if body.record and body.record.strip() and hasattr(backend, "template_propose"):
            try:
                proposal = backend.template_propose(
                    who,
                    m.TemplateProposeRequest(text=text_body, record=body.record.strip()),
                )
                text_body = proposal.body
                replaced = list(proposal.replaced or [])
                ref = proposal.record
            except (UserFacing, RecordNotFound):
                pass

        detected = ext.lstrip(".")
        if detected == "txt":
            detected = "md"
        doc_type = _infer_doc_type(clean_name, text_body)
        if doc_type not in tp.KINDS:
            doc_type = "other"

        return ExtractTemplateFileResponse(
            suggested_name=_clean_stem_title(clean_name),
            suggested_doc_type=doc_type,  # type: ignore[arg-type]
            detected_format=detected,
            body=text_body,
            sections=_extract_sections(text_body),
            replaced=replaced,
            record=ref,
            truncated=truncated,
        )

    @app.get(
        "/api/brand-kit",
        response_model=BrandKitResponse,
        tags=["templates"],
        responses={401: {"model": m.ErrorResponse}},
    )
    def brand_kit_get(who: Reader = Depends(reader)) -> Response:
        """Read the workspace Company Brand & Logo Kit."""
        store = _brand_store_for(backend)
        data = store.read()
        data["can_edit"] = _is_brand_editor(backend, who) and not getattr(
            getattr(who, "session", None), "view_as", False
        )
        return JSONResponse(
            BrandKitResponse(**data).model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    @app.put(
        "/api/brand-kit",
        response_model=BrandKitResponse,
        tags=["templates"],
        responses=_ERR,
    )
    def brand_kit_save(
        body: BrandKitPayload,
        who: Reader = Depends(reader),
    ) -> BrandKitResponse:
        """Update the workspace Company Brand & Logo Kit (owner/admin only)."""
        if getattr(getattr(who, "session", None), "view_as", False):
            raise UserFacing(
                "view_as_refused",
                "Brand settings cannot be changed while viewing as someone else.",
                403,
            )
        if not _is_brand_editor(backend, who):
            raise UserFacing(
                "forbidden",
                "Only workspace owners or admins can change company brand settings.",
                403,
            )
        company_name = body.company_name.strip()
        header_text = body.header_text.strip()
        footer_text = body.footer_text.strip()
        accent_color = (body.accent_color or DEFAULT_ACCENT_COLOR).strip()
        if not _HEX_COLOR_RE.match(accent_color):
            raise UserFacing(
                "invalid_accent",
                "Accent color must be a 6-digit hex color such as #1d4ed8.",
                422,
            )
        _check_no_secrets(company_name, header_text, footer_text)

        validated_logo: Optional[tuple[Optional[str], Optional[str], Optional[str], int]] = None
        if body.logo_data_url is not None:
            if body.logo_data_url.strip() == "":
                validated_logo = (None, None, None, 0)
            else:
                norm_url, mime, size_bytes = validate_logo_data_url(body.logo_data_url)
                validated_logo = (
                    norm_url,
                    _sanitize_filename(body.logo_filename, fallback="company-logo"),
                    mime,
                    size_bytes,
                )

        actor = _actor_label(who)
        store = _brand_store_for(backend)

        def _apply(existing: dict[str, Any]) -> dict[str, Any]:
            if validated_logo is not None:
                logo_url, logo_name, logo_mime, logo_size = validated_logo
            else:
                logo_url = existing.get("logo_data_url")
                logo_name = existing.get("logo_filename")
                logo_mime = existing.get("logo_mime")
                logo_size = int(existing.get("logo_size_bytes") or 0)
            return {
                "company_name": company_name,
                "header_text": header_text,
                "footer_text": footer_text,
                "accent_color": accent_color.lower(),
                "logo_data_url": logo_url,
                "logo_filename": logo_name,
                "logo_mime": logo_mime,
                "logo_size_bytes": logo_size,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "updated_by": actor,
            }

        saved = store.update(_apply)
        saved["can_edit"] = True
        return BrandKitResponse(**saved)

    @app.delete(
        "/api/brand-kit/logo",
        response_model=BrandKitResponse,
        tags=["templates"],
        responses=_ERR,
    )
    def brand_kit_delete_logo(who: Reader = Depends(reader)) -> BrandKitResponse:
        """Remove the uploaded company logo while keeping company text and accent color."""
        if getattr(getattr(who, "session", None), "view_as", False):
            raise UserFacing(
                "view_as_refused",
                "Brand settings cannot be changed while viewing as someone else.",
                403,
            )
        if not _is_brand_editor(backend, who):
            raise UserFacing(
                "forbidden",
                "Only workspace owners or admins can change company brand settings.",
                403,
            )
        actor = _actor_label(who)
        store = _brand_store_for(backend)
        saved = store.update(
            lambda existing: {
                **existing,
                "logo_data_url": None,
                "logo_filename": None,
                "logo_mime": None,
                "logo_size_bytes": 0,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "updated_by": actor,
            }
        )
        saved["can_edit"] = True
        return BrandKitResponse(**saved)


__all__ = [
    "ALLOWED_EXTRACT_EXTENSIONS",
    "ALLOWED_LOGO_MIMES",
    "BrandKitStore",
    "MAX_EXTRACT_FILE_BYTES",
    "MAX_EXTRACT_UNZIPPED_BYTES",
    "MAX_LOGO_BYTES",
    "MAX_SVG_DEPTH",
    "MAX_SVG_ELEMENTS",
    "MAX_SVG_USE_ELEMENTS",
    "install",
    "validate_logo_data_url",
]
