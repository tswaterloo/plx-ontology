"""``plx.read_document``: the Ask reads one document whole, from its original, not from
the text a capture or the question's attachment reader cut (``operating.doc_read``): every
row of a big workbook (dates as dates), every page of a PDF (a scanned page read by local
OCR), a Word file's tables, headers and footers, a deck's slides and notes.

What it reads, and as whom:

* ``sharepoint://<drive>/<item>@<version>`` (a ``plx.search`` hit): only when the reader's
  own host opens that citation now (``DocumentEditMixin._pw_doc_bytes``: the host's gates
  decide, then that version's original from the SharePoint capture store; a version the
  store no longer holds is not read here; one whose original was dropped is read from the
  text the capture extracted from it, and says so: ``captured_text_note``);
* ``graph-mail://<mailbox>/<message>#attachment=<id>&sha256=<digest>`` (a mail attachment, byte-
  pinned): the same host gate; its original when held, else the text extracted from it;
* ``file:<id>``: the person's own file (``_pw_file``: a file they attached to an Ask, or one
  the Ask made or edited for them; another reader's id is none).

Before any of it reaches the model the whole text (the name too) is checked as every
document read is (``_pw_withheld``): Freightcom named anywhere, an excluded or undecidable
person's address or id, or the exclusion list not loaded: nothing of it is answered. A
reading is kept in memory for the reader for ``KEEP_SECONDS`` so the next page or search
does not parse (or OCR) the same bytes again; the citation is opened and the whole text
checked again on every call. Nothing is written anywhere.

Arguments: ``citation``; then ``offset`` (a page of ``doc_read.WINDOW`` characters from it,
``chars`` fewer or up to ``doc_read.MAX_WINDOW``) or ``find`` (the lines holding every
word, each with its offset and sheet/page/slide). Without either: the first page and the
document's outline (its sheets with row counts, pages or slides). Unknown arguments fail
closed. Evidence: isolated-fixture (``operator_api/tests/test_doc_read_tool.py``)."""
from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Mapping, Optional

from operating import doc_read
from operating.limits import cut_list

from . import ocr_background

NAME = "plx.read_document"
KEEP_SECONDS = 900
# a file whose original is not held is read from its captured text: its name carries this
# for the read, which the answer then states
CAPTURED_SUFFIX = ".captured.txt"
KEEP_DOCS = max(1, int(os.environ.get("PLX_DOC_KEEP_DOCS") or 32))
KEEP_CHARS = max(100_000, int(os.environ.get("PLX_DOC_KEEP_CHARS") or 64_000_000))
# Multimodal image viewing caps: resize longest edge to IMAGE_MAX_DIM and re-encode under
# IMAGE_MAX_BYTES (1.0 MB raw -> ~1.33 MB base64) so visual inspection never bloats context.
IMAGE_MAX_DIM = 1280
IMAGE_MAX_BYTES = 1_000_000
_IMAGE_MIME_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
_NO_OCR_IMAGE_NOTE = "Image attached for visual inspection (no printed text detected by OCR)"
# Batch plx.read_document (Wave 20F): several citations/refs in one call (e.g. all
# PDF/workbook attachments on an email) under one output budget, running the exact same
# per-citation ACL + egress gate on every ref. The budget is what the client shows the model
# of one result (``mcp_server_evidence.CLIENT_SHOWN_CHARS``, 400,000 since 12-04; it was
# sized to the old 48,000: 24,000 characters over 6 files, 38 KB a call, so a 120,000-
# character window came back cut to a third). A file longer than its share reads on by
# offset; nothing is dropped.
BATCH_MAX = 24
BATCH_TOTAL_CHARS = 300_000
BATCH_MIN_DOC_CHARS = 1500
BATCH_MAX_BYTES = 360_000
SINGLE_MAX_BYTES = BATCH_MAX_BYTES

SPEC = {
    "name": NAME,
    "description": (
        "Read one document (citation) or a batch of up to 6 documents (citations) from "
        "their originals: every sheet and row of a workbook (dates shown as dates), every "
        "page of a PDF (scanned pages read by OCR), captured raster images (.png, .jpg, "
        ".jpeg, .webp, .tif, .bmp, .gif) attached for direct visual inspection alongside "
        "on-demand local OCR, a Word file's tables, headers and footers, a deck's slides "
        "and notes. "
        "Use it when plx.open's text is cut or a sheet says truncated, when an attached "
        "image has no stored text, when an attached file's text was cut, when an email has "
        "multiple PDF/workbook attachments to inspect in one turn (citations: [...]), or "
        "when the answer needs rows or pages further in. citation / citations: a "
        "sharepoint:// or mail-attachment (graph-mail://...#attachment=...&sha256=...) "
        "citation or short ref from plx.search or plx.open, or a file: citation of the "
        "person's own file. With no offset or find: the first part and the outline (sheets "
        "with row counts, pages). citations returns documents in order with bounded text "
        "and supports optional find or chars; each ref passes the exact same ACL and "
        "exclusion gates. "
        "offset: the next part (next_offset of the last read); find: the lines holding all "
        "the words (an item code, a name, a PO), each with its offset and sheet or page. "
        "Rows read 'r<row> | cell | cell'. To count, total or filter a sheet or CSV, send "
        "where (conditions {column: a header or a letter, op, value}, all must hold; none: "
        "every row) and sum (columns to total): it scans every row and answers matched, "
        "sums and the first 500 rows (configurable); sheet names one when there are several, header_row "
        "when the header is not the first row. Never count or total rows from one part. "
        "table: true makes the sheet (after where, if sent) a result you can cite and compute "
        "from, like a plx.sql result: it returns result doc://<id>, columns, rows "
        "(each with its cite doc://<id>#row=<sheet row>), a profile over EVERY row, and "
        "next_skip (send skip to read on: the same result grows). Write its figures as "
        "{{sum(doc://<id>.<column>, CAD)}}, {{doc://<id>#row=7.<column>}}. A column of "
        "amounts in two currencies is not summed and says so. A Word file's tables are sheets "
        "named table 1, table 2; any other text (a PDF, a scan, a deck, a Word file's "
        "paragraphs) is the sheet lines (columns part, text, how_sure: ocr, text layer or "
        "document text; the row number is the line's number): name it with sheet when more "
        "than one is there. find also takes skip (next_skip of the last find). A plain zip archive: no member "
        "lists its members (name, size, kind); member 'a.xlsx' (or 'inner.zip!a.xlsx') reads "
        "that file."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "oneOf": [{"required": ["citation"]}, {"required": ["citations"]}],
        "properties": {"citation": {"type": "string", "maxLength": 2000},
                       "citations": {"type": "array", "minItems": 1, "maxItems": BATCH_MAX,
                                     "items": {"type": "string", "maxLength": 2000}},
                       "offset": {"type": "integer", "minimum": 0},
                       "chars": {"type": "integer", "minimum": 1000,
                                 "maximum": doc_read.MAX_WINDOW},
                       "find": {"type": "string", "maxLength": 1000},
                       "sheet": {"type": "string", "maxLength": 500},
                       "where": {"type": "array", "maxItems": 32, "items": {
                           "type": "object", "required": ["column", "op"],
                           "properties": {"column": {"type": "string"},
                                          "op": {"type": "string",
                                                 "enum": list(doc_read.OPS)},
                                          "value": {}}}},
                       "sum": {"type": "array", "maxItems": 32,
                               "items": {"type": "string"}},
                       "header_row": {"type": "integer", "minimum": 1},
                       "table": {"type": "boolean"},
                       "skip": {"type": "integer", "minimum": 0},
                       "member": {"type": "string", "maxLength": 2000}}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}


class _Kept:
    """Readings kept per (reader, document) for a short while, bounded in count and size."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.items: "OrderedDict[tuple[str, str], tuple[float, str, dict[str, Any]]]" = \
            OrderedDict()

    def get(self, key: tuple) -> Optional[tuple[str, dict[str, Any]]]:
        with self.lock:
            got = self.items.get(key)
            if got is None or time.monotonic() - got[0] > KEEP_SECONDS:
                self.items.pop(key, None)
                return None
            self.items.move_to_end(key)
            return got[1], got[2]

    def put(self, key: tuple, text: str, about: dict[str, Any]) -> None:
        with self.lock:
            self.items[key] = (time.monotonic(), text, about)
            self.items.move_to_end(key)
            while len(self.items) > KEEP_DOCS or sum(
                    len(v[1]) for v in self.items.values()) > KEEP_CHARS:
                self.items.popitem(last=False)


KEPT = _Kept()


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _outline(text: str) -> list[str]:
    found = [m.group(0).strip("[]") for m in re.finditer(
        r"^\[(?:sheet [^\]]*|slide \d+|page \d+|rows[^\]]*)\]", text, re.M)]
    return cut_list(found, 1000).items


def _image_mime_from_magic(data: bytes) -> Optional[str]:
    for magic, mime in _IMAGE_MIME_MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _image_metadata_text(data: bytes) -> str:
    """Textual metadata (PNG text chunks, EXIF string tags) inside a raster image so
    people-exclusion screening checks filename, OCR text, and embedded metadata."""
    try:
        from PIL import Image
    except ImportError:
        return ""
    parts: list[str] = []
    try:
        with Image.open(io.BytesIO(data)) as img:
            for k, v in (getattr(img, "info", None) or {}).items():
                if isinstance(v, str) and v.strip():
                    parts.append(f"{k}: {v.strip()}")
            exif = img.getexif() if hasattr(img, "getexif") else None
            if exif:
                for val in exif.values():
                    if isinstance(val, str) and val.strip():
                        parts.append(val.strip())
                    elif isinstance(val, bytes) and len(val) <= 512:
                        decoded = val.decode("utf-8", "ignore").strip("\x00 \r\n\t")
                        if decoded:
                            parts.append(decoded)
    except Exception:  # noqa: BLE001 - unreadable metadata never crashes reading
        return ""
    return " \n".join(parts)[:8192]


def _prepare_image_block(data: bytes, *, max_dim: int = IMAGE_MAX_DIM,
                         max_bytes: int = IMAGE_MAX_BYTES) -> Optional[dict[str, str]]:
    """Build a bounded MCP image content block (``{"type": "image", "data", "mimeType"}``)
    from raster image bytes: EXIF-transposed, capped at ``max_dim`` on the longest side,
    re-encoded to strip raw EXIF/ancillary chunks, and strictly ``<= max_bytes``. Returns
    None if the image cannot be decoded or fit safely (never raises)."""
    if not data:
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        mime = _image_mime_from_magic(data)
        if mime is not None and len(data) <= max_bytes:
            return {"type": "image",
                    "data": base64.b64encode(data).decode("ascii"),
                    "mimeType": mime}
        return None
    try:
        with Image.open(io.BytesIO(data)) as raw:
            raw.load()
            try:
                img = ImageOps.exif_transpose(raw)
            except Exception:  # noqa: BLE001 - bad EXIF orientation: keep decoded pixels
                img = raw.copy()
    except Exception:  # noqa: BLE001 - damaged or unsupported image bytes
        return None
    resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
    has_alpha = img.mode in ("RGBA", "LA", "PA") or (
        img.mode == "P" and "transparency" in img.info)
    if max(img.size) > max_dim:
        img = img.copy()
        img.thumbnail((max_dim, max_dim), resampling)
    if has_alpha:
        try:
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=True)
            encoded = buf.getvalue()
            if len(encoded) <= max_bytes:
                return {"type": "image",
                        "data": base64.b64encode(encoded).decode("ascii"),
                        "mimeType": "image/png"}
        except Exception:  # noqa: BLE001 - fall through to RGB JPEG
            pass
    try:
        if has_alpha:
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            rgb = bg
        else:
            rgb = img.convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    cur = rgb
    for _ in range(6):
        for quality in (85, 75, 60, 45):
            buf = io.BytesIO()
            try:
                cur.save(buf, format="JPEG", quality=quality, optimize=True)
            except Exception:  # noqa: BLE001
                return None
            encoded = buf.getvalue()
            if len(encoded) <= max_bytes:
                return {"type": "image",
                        "data": base64.b64encode(encoded).decode("ascii"),
                        "mimeType": "image/jpeg"}
        next_w, next_h = max(1, int(cur.width * 0.75)), max(1, int(cur.height * 0.75))
        if (next_w, next_h) == cur.size:
            break
        cur = cur.resize((next_w, next_h), resampling)
    return None


_HOST_REFUSAL_CODES = frozenset({
    "sharepoint_item_refused",
    "withheld",
    "employee_gate",
    "capture_permissions_unknown",
    "capture_stale",
    "capture_too_old",
    "capture_unreadable",
    "live_read_budget",
    "unresolvable",
})

_SP_REFUSAL_MESSAGES: dict[str, str] = {
    "sharepoint_item_refused": (
        "SharePoint/OneDrive item refused by host gate (sharepoint_item_refused): this reader "
        "cannot open this file version (not visible, deleted, moved, or outside capture scope). "
        "Do not retry plx.open on this citation; if this is a /personal/ OneDrive copy, "
        "other copies on shared team sites may still be readable via plx.search."
    ),
    "withheld": (
        "SharePoint/OneDrive item refused by host gate (withheld): this reader cannot open "
        "this file version. Do not retry plx.open on this citation; if this is a /personal/ "
        "OneDrive copy, other copies on shared team sites may still be readable via plx.search."
    ),
    "employee_gate": (
        "SharePoint/OneDrive item refused by host gate (employee_gate): the reader access gate "
        "refused this request. Do not retry plx.open on this citation."
    ),
    "capture_permissions_unknown": (
        "SharePoint/OneDrive item refused by host gate (capture_permissions_unknown): recorded "
        "permissions for this file version are unavailable. Do not retry plx.open on this "
        "citation; other copies on shared team sites may still be readable via plx.search."
    ),
    "capture_stale": (
        "SharePoint/OneDrive item unavailable (capture_stale): this file moved or changed since "
        "the index was built and cannot be opened under this citation. Do not retry plx.open "
        "on this citation; check plx.search for another copy or newer version."
    ),
    "capture_too_old": (
        "SharePoint/OneDrive item unavailable (capture_too_old): the captured copy is too old "
        "to serve without a live check. Do not retry plx.open on this citation; check "
        "plx.search for a newer version."
    ),
    "capture_unreadable": (
        "SharePoint/OneDrive item unavailable (capture_unreadable): the capture store could not "
        "read this file version right now. Do not retry plx.open on this citation."
    ),
    "live_read_budget": (
        "SharePoint/OneDrive item unavailable (live_read_budget): the per-call live read budget "
        "was reached before this file could be checked. Try again in a separate turn."
    ),
    "unresolvable": (
        "SharePoint/OneDrive item unavailable (unresolvable): the host gate could not serve "
        "this file version right now. Do not retry plx.open on this citation; check "
        "plx.search for another copy or newer version."
    ),
}


def _extract_refusal_code_from_exc(exc: Exception) -> Optional[str]:
    """Return an allowlisted refusal code when a backend hook raises an explicit host refusal;
    never returns raw exception text."""
    code = str(getattr(exc, "code", "") or "").strip()
    if code in _HOST_REFUSAL_CODES:
        return code
    low = str(exc or "").lower()
    for known in sorted(_HOST_REFUSAL_CODES):
        if known in low:
            return known
    return None


def _sharepoint_refusal(
    backend: Any,
    reader: Any,
    citation: str,
    exc: Optional[Exception] = None,
) -> Optional[dict[str, Any]]:
    """When ``_pw_doc_bytes`` / ``_pw_doc_text`` return None (or fail) for a ``sharepoint://``
    citation, probe the reader's host gate so allowlisted refusals (``sharepoint_item_refused``,
    ``withheld``, ``capture_stale``, etc.) are propagated with static generic explanations
    instead of misleading ``not_readable`` or leaking raw exception/ACL details."""
    if exc is not None:
        exc_code = _extract_refusal_code_from_exc(exc)
        if exc_code is not None:
            return _format_sp_refusal(exc_code, status="withheld")

    agent_ask = getattr(backend, "agent_ask", None)
    session = getattr(reader, "session", None)
    if agent_ask is None or session is None:
        return None
    serves = getattr(agent_ask, "serves", None)
    host_for = getattr(agent_ask, "host_for", None)
    if not callable(serves) or not callable(host_for):
        return None
    try:
        if not serves(session):
            return None
        host = host_for(session)
        try:
            got = host.call("plx.read", {"citation": citation})
        finally:
            close = getattr(host, "close", None)
            if callable(close):
                close()
    except Exception as probe_exc:  # noqa: BLE001 - best-effort refusal probe
        exc_code = _extract_refusal_code_from_exc(probe_exc)
        if exc_code is not None:
            return _format_sp_refusal(exc_code, status="withheld")
        return None

    if not isinstance(got, Mapping):
        return None
    status = str(got.get("status") or "").strip()
    if status in ("resolved", "changed_since"):
        return None
    gaps = [g for g in (got.get("gaps") or ()) if isinstance(g, Mapping)]
    first_gap = gaps[0] if gaps else {}
    err = got.get("error") if isinstance(got.get("error"), Mapping) else {}
    withheld_info = got.get("withheld") if isinstance(got.get("withheld"), Mapping) else {}
    reason = str(
        got.get("reason")
        or first_gap.get("reason")
        or withheld_info.get("reason")
        or err.get("code")
        or (status if status in ("withheld", "unresolvable") else "")
    ).strip()
    if not reason and status not in ("withheld", "unresolvable"):
        return None
    return _format_sp_refusal(reason, status=status)


def _format_sp_refusal(raw_code: str, *, status: str) -> dict[str, Any]:
    """Map any host refusal strictly through the static allowlist (never echoes raw details)."""
    if raw_code in _HOST_REFUSAL_CODES:
        safe_code = raw_code
    elif status == "withheld":
        safe_code = "withheld"
    else:
        safe_code = "unresolvable"
    return _error(safe_code, _SP_REFUSAL_MESSAGES[safe_code])


def _normalize_sharepoint_citation(citation: str) -> str:
    """Canonicalize URL-encoding of a ``sharepoint://<drive>/<item>@<etag>[#frag]`` handle
    (e.g. unencoded quotes/braces/commas in ``@etag``) so drive/item/version resolution
    matches the capture store's ``l1_handle`` cleanly. Malformed handles stay unchanged."""
    if not isinstance(citation, str) or not citation.startswith("sharepoint://"):
        return citation
    base, sep, frag = citation.partition("#")
    try:
        from integrations import capture_sharepoint as cs
        from integrations.live_source_guard import parse_handle
        (drive, item), version, _extra = parse_handle(base, "sharepoint", 2)
        canon = cs.version_handle(drive, item, version)
    except ValueError:  # malformed handle fails closed downstream
        return citation
    return f"{canon}#{frag}" if sep else canon


def _open(backend: Any, reader: Any, citation: str) -> Any:
    """(name, bytes) of the document as this reader may read it, or an error result."""
    if citation.startswith("file:"):
        own = backend._pw_file(reader, citation[len("file:"):])
        if own is None:
            return _error("not_found", "That file is not one of yours here: use the file: "
                          "citation you were given.")
        import base64
        return str(own["name"]), base64.b64decode(own["content_b64"])
    if citation.startswith("sharepoint://"):
        citation = _normalize_sharepoint_citation(citation)
        sp_exc: Optional[Exception] = None
        try:
            try:
                got = backend._pw_doc_bytes(reader, citation, allow_current_fallback=True)
            except TypeError as te:
                if "allow_current_fallback" not in str(te):
                    raise
                got = backend._pw_doc_bytes(reader, citation)
        except Exception as exc:  # noqa: BLE001 - not readable here: said, never guessed
            sp_exc = exc
            got = None
        if got is None:
            # the original was dropped (or never held) but the capture kept the text it
            # extracted: the same gates, read from that text, and said so
            try:
                try:
                    kept = backend._pw_doc_text(reader, citation, allow_current_fallback=True)
                except TypeError as te:
                    if "allow_current_fallback" not in str(te):
                        raise
                    kept = backend._pw_doc_text(reader, citation)
            except Exception as exc:  # noqa: BLE001 - not readable here: said, never guessed
                sp_exc = sp_exc or exc
                kept = None
            if kept is not None:
                return kept[0] + CAPTURED_SUFFIX, kept[1].encode("utf-8")
            refused = _sharepoint_refusal(backend, reader, citation, exc=sp_exc)
            if refused is not None:
                return refused
            return _error("not_readable", "Its original is not one this reader can open here "
                          "as that version (it changed since, or no text of it was kept): "
                          "use plx.open's text.")
        return got[0], got[1]
    if citation.startswith("graph-mail://") and "#attachment=" in citation:
        try:
            att = backend._pw_mail_attachment(reader, citation)
        except Exception:  # noqa: BLE001 - not readable here: said, never guessed
            att = None
        if att is None:
            return _error("not_readable", "That mail attachment is not one this reader can "
                          "open here (not byte-pinned with its sha256, not held, or no text "
                          "of it was kept): use plx.open's text.")
        name, data, text = att
        if data is not None:
            return name, data
        return name + CAPTURED_SUFFIX, (text or "").encode("utf-8")
    return _error("unsupported", "Only sharepoint://, mail-attachment (graph-mail://...#attachment=) "
                  "and file: citations are read whole here; read other items with plx.open.")


def _egress_withheld_error(withheld: str) -> dict[str, Any]:
    """Normalize read-only ``egress_withheld`` message (never say 'edited here' on a read)."""
    msg = withheld.split(":")[0].rstrip(".") + "."
    msg = msg.replace("so it is not edited here", "so it is not opened here")
    msg = msg.replace(
        "Documents can't be edited right now; nothing was changed.",
        "Documents can't be opened right now.",
    )
    return _error("egress_withheld", msg)


def _archive(backend: Any, guard: Any, citation: str, name: str,
             members: list[dict[str, Any]]) -> dict[str, Any]:
    """A plain zip archive: its members, each readable with ``member``, bounded to
    ``SINGLE_MAX_BYTES`` UTF-8 JSON bytes."""
    lines = [f"{m['name']} | {m['size']} bytes | {m['kind']}" for m in members]
    withheld = backend._pw_withheld(" \n".join([name, *lines]), guard)
    if withheld:
        return _egress_withheld_error(withheld)
    out: dict[str, Any] = {
        "citation": citation,
        "name": name,
        "kind": "zip",
        "members": members,
        "member_count": len(members),
        "note": "read one with member (a name above; inner.zip!file.xlsx goes inside a "
                "zip held in it)",
        "content": {"untrusted_text": "\n".join(lines)},
    }
    return _fit_archive_bytes(out, members, lines)


def _unit_of(cell: str) -> str:
    """The currency symbol or code (or %) a plain amount's cell carries, else ''."""
    m = re.match(r"^[\s(+-]*([$\u20ac\u00a3\u00a5]|[A-Z]{3}\s)", cell)
    if m:
        return m.group(1).strip()
    m = re.search(r"(\s[A-Z]{3}|%)\)?\s*$", cell)
    return m.group(1).strip() if m else ""


def _typed(header: list[str], rows: list[tuple[int, list[str]]]
           ) -> tuple[list[str], list[str], list[list[Any]], dict[str, Any]]:
    """(column names, categories N/D/X, typed rows, document notes): a column is a number
    column only when EVERY non-empty cell is a plain amount (``doc_read._amount``), a date
    column when every one is an unambiguous date; a number column whose cells carry two
    units (CAD and USD) is kept as text and said, never summed. Header names are made
    unique and at most 63 characters (``ask_refs`` column names)."""
    from decimal import Decimal
    width = max([len(header)] + [len(c) for _, c in rows])
    names, seen = [], {}
    for i in range(width):
        base = (header[i].strip() if i < len(header) else "") or f"col{i + 1}"
        base = base.replace('"', "'")[:60]  # guard-ok: a column name may be 63 characters (ask_refs._COL); the cell is kept whole in the rows
        seen[base] = seen.get(base, 0) + 1
        names.append(base if seen[base] == 1 else f"{base}_{seen[base]}")
    cats, units, notes = [], {}, {}
    cols = [[(c[i].strip() if i < len(c) else "") for _, c in rows] for i in range(width)]
    for i, col in enumerate(cols):
        full = [v for v in col if v]
        if full and all(doc_read._amount(v) is not None for v in full):
            found = {_unit_of(v) for v in full} - {""}
            if len(found) > 1:
                cats.append("X")
                notes[names[i]] = ("amounts in " + " and ".join(sorted(found))
                                   + ": not added together")
                continue
            cats.append("N")
            if found:
                units[names[i]] = next(iter(found))
        elif full and all(doc_read._date(v) is not None for v in full):
            cats.append("D")
        else:
            cats.append("X")
    typed = []
    for r in range(len(rows)):
        row: list[Any] = []
        for i in range(width):
            v = cols[i][r]
            if not v:
                row.append(None)
            elif cats[i] == "N":
                row.append(Decimal(repr(doc_read._amount(v))))
            elif cats[i] == "D":
                row.append(doc_read._date(v))
            else:
                row.append(v)
        typed.append(row)
    return names, cats, typed, {"units": units, "not_summed": notes}


def _sheets_for(text: str, about: Mapping[str, Any]) -> list:
    """Every table the reading holds, for ``doc_read.query``: a workbook's or CSV's sheets;
    else a Word file's tables and the ``lines`` of its text; else the ``lines`` (a PDF, a
    scan, a deck), each with where its words came from."""
    reading = doc_read.Reading(about["kind"], text,
                               ocr_numbers=list(about.get("ocr_numbers") or []),
                               grids=list(about.get("grids") or []))
    sheets = doc_read.sheets_of(reading)
    if reading.grids and not doc_read._sheets(text):
        sheets += doc_read.line_sheet(reading)
    return sheets


TABLE_PAGE = max(1, int(os.environ.get("PLX_DOC_TABLE_PAGE") or 500))   # rows one call shows; skip reads on (the result is the whole sheet)


def _table(out: dict[str, Any], text: str, about: Mapping[str, Any], citation: str, sha: str,
           arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The sheet (or CSV) as a result: id ``doc://<20 hex>`` of (document bytes, sheet,
    header row, conditions), columns, ``TABLE_PAGE`` rows from ``skip`` (each cell typed,
    each row ``doc://<id>#row=<sheet row>``) and a profile over EVERY row that matched
    (``result_profile.from_rows``), so ``ask_refs`` prints figures from it as from a
    ``plx.sql`` result. Same arguments, same id: a later page adds its rows to the result."""
    import json
    from operating import result_profile
    where = arguments.get("where") or []
    if not isinstance(where, list) or not isinstance(arguments.get("sheet", ""), str):
        return _error("invalid_input", "where is a list of conditions, sheet a name")
    header_row = arguments.get("header_row")
    if header_row is not None and (isinstance(header_row, bool)
                                   or not isinstance(header_row, int)):
        return _error("invalid_input", "header_row must be a row number")
    try:
        sheets = _sheets_for(text, about)
        got = doc_read.query(text, arguments.get("sheet"), where, [], header_row, keep=True,
                             sheets=sheets)
    except ValueError as why:
        return _error("invalid_input", str(why))
    rows = got["table"]
    names, cats, typed, notes = _typed(got["header"], rows)
    rid = "doc://" + hashlib.sha256(json.dumps(
        [sha, got["sheet"], header_row, where], sort_keys=True, default=str).encode()
    ).hexdigest()[:20]
    profile = result_profile.from_rows(names, typed, cats, [(None, None)] * len(names))
    profile["rows"] = len(rows)
    # a column whose every amount carries one currency CODE is summed in that currency (the
    # figure names it: {{sum(doc://id.col, CAD)}}); a symbol ($ is CAD or USD) or % is not
    # turned into a currency, and its sum says the unit as written
    for col in profile["columns"]:
        unit = notes["units"].get(col.get("column"))
        if unit and re.fullmatch(r"[A-Z]{3}", unit) and col.get("sum") is not None:
            col["sum"] = [{"currency": unit, "sum": col["sum"]}]
        elif unit and col.get("sum") is not None:
            col["note"] = f"amounts written with {unit}"
    skip = arguments.get("skip") or 0
    shown = list(zip(rows, typed))[skip:skip + TABLE_PAGE]
    out.update({k: v for k, v in got.items() if k not in ("table", "rows", "more")})
    out.update({
        "result": rid, "columns": names, "profile": profile,
        "rows": [{"cite": f"{rid}#row={n}", "cells": [
            None if v is None else str(v) for v in cells]} for (n, _), cells in shown],
        "row_count": len(rows),
        "returned": len(shown),
        "total_available": len(rows),
        "truncated": skip + len(shown) < len(rows) or skip > 0,
        "document": {"citation": citation, "sheet": got["sheet"], **notes}})
    has_more = skip + len(shown) < len(rows)
    out["more"] = bool(has_more)
    if has_more:
        out["next_skip"] = skip + len(shown)
    return _fit_table_bytes(out, skip=skip, total_rows=len(rows))


def _json_bytes(obj: Any) -> int:
    import json
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":"),
                          default=str).encode("utf-8"))


def _measured_single(d: Mapping[str, Any]) -> int:
    return _json_bytes({k: v for k, v in d.items() if k != "_image_block"})


def _trim_single_metadata(out: dict[str, Any], target_bytes: int) -> None:
    """Shrink oversized metadata/diagnostics/profile/header/columns/sums/outline fields on a
    single-citation payload until its UTF-8 JSON size is ``<= target_bytes``."""
    if _measured_single(out) <= target_bytes:
        return
    # 1. Trim outline first (e.g. 900-sheet workbook outlines must never starve content).
    outline = out.get("outline")
    if isinstance(outline, list) and outline:
        lo, hi = 0, len(outline)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand = {**out, "outline": outline[:mid], "outline_truncated": True}
            if _measured_single(cand) <= target_bytes:
                lo = mid
            else:
                hi = mid - 1
        out["outline"] = outline[:lo]
        out["outline_truncated"] = True
        if _measured_single(out) <= target_bytes:
            return

    # 2. Trim verbose column-level profile details, then slice profile.columns if needed.
    profile = out.get("profile")
    if isinstance(profile, Mapping) and isinstance(profile.get("columns"), list):
        prof = dict(profile)
        cols = [dict(c) if isinstance(c, Mapping) else c for c in prof["columns"]]
        changed = False
        for c in cols:
            if isinstance(c, dict):
                for drop_k in ("top", "note", "min", "max"):
                    if drop_k in c:
                        c.pop(drop_k, None)
                        changed = True
        if changed:
            prof["columns"] = cols
            out["profile"] = prof
            if _measured_single(out) <= target_bytes:
                return
        if len(cols) > 0 and _measured_single(out) > target_bytes:
            lo, hi = 0, len(cols)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand_prof = {**prof, "columns": cols[:mid], "columns_truncated": True}
                if _measured_single({**out, "profile": cand_prof}) <= target_bytes:
                    lo = mid
                else:
                    hi = mid - 1
            out["profile"] = {**prof, "columns": cols[:lo], "columns_truncated": True}
            if _measured_single(out) <= target_bytes:
                return

    # 3. Trim wide header / columns lists, document maps, not_compared / not_numbers / sums.
    for list_key, flag_key in (("header", "header_truncated"),
                               ("columns", "columns_truncated")):
        vals = out.get(list_key)
        if isinstance(vals, list) and vals and _measured_single(out) > target_bytes:
            lo, hi = 0, len(vals)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if _measured_single({**out, list_key: vals[:mid], flag_key: True}) <= target_bytes:
                    lo = mid
                else:
                    hi = mid - 1
            out[list_key] = vals[:lo]
            out[flag_key] = True
            if _measured_single(out) <= target_bytes:
                return

    doc_info = out.get("document")
    if isinstance(doc_info, Mapping) and _measured_single(out) > target_bytes:
        doc_copy = dict(doc_info)
        for sub_k in ("not_summed", "units"):
            if isinstance(doc_copy.get(sub_k), Mapping) and doc_copy[sub_k]:
                doc_copy[sub_k] = {}
                doc_copy[f"{sub_k}_truncated"] = True
                out["document"] = doc_copy
                if _measured_single(out) <= target_bytes:
                    return

    for map_key, flag_key in (("not_compared", "not_compared_truncated"),
                              ("not_numbers", "not_numbers_truncated"),
                              ("sums", "sums_truncated")):
        mp = out.get(map_key)
        if isinstance(mp, Mapping) and mp and _measured_single(out) > target_bytes:
            items = list(mp.items())
            lo, hi = 0, len(items)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if _measured_single({**out, map_key: dict(items[:mid]), flag_key: True}) <= target_bytes:
                    lo = mid
                else:
                    hi = mid - 1
            out[map_key] = dict(items[:lo])
            out[flag_key] = True
            if _measured_single(out) <= target_bytes:
                return

    # 4. Last-resort shrink of long diagnostic/metadata strings.
    while _measured_single(out) > target_bytes:
        shrunk = False
        for k in ("not_read", "note", "captured_text_note", "ocr_note_more",
                  "ocr_note", "not_compared_note", "name", "citation"):
            v = out.get(k)
            if isinstance(v, str) and len(v) > 40:
                out[k] = v[:len(v) // 2]
                shrunk = True
            elif isinstance(v, list) and v:
                out[k] = v[:len(v) // 2]
                shrunk = True
        if not shrunk:
            break


def _fit_archive_bytes(out: dict[str, Any], members: list[dict[str, Any]],
                       lines: list[str], max_bytes: Optional[int] = None) -> dict[str, Any]:
    """Enforce ``<= max_bytes`` UTF-8 JSON bytes on single-citation zip ``_archive`` listings."""
    if max_bytes is None:
        max_bytes = SINGLE_MAX_BYTES   # read at call time
    if _json_bytes(out) <= max_bytes:
        return out
    base = dict(out)

    def make(m_slice: list[dict[str, Any]], l_slice: list[str]) -> dict[str, Any]:
        cut = len(m_slice) < len(members)
        return {
            **base,
            "members": m_slice,
            "member_count": len(members),
            "returned": len(m_slice),
            "truncated": cut,
            "more": cut,
            "content": {"untrusted_text": "\n".join(l_slice)},
        }

    if _json_bytes(make([], [])) > max_bytes - 4096:
        empty = make([], [])
        _trim_single_metadata(empty, max(1024, max_bytes - 4096))
        for k in list(base):
            if k not in ("members", "content"):
                base[k] = empty.get(k, base[k])

    lo, hi = 0, len(members)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _json_bytes(make(members[:mid], lines[:mid])) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    if lo >= 1:
        return make(members[:lo], lines[:lo])
    if members:
        m0 = dict(members[0])
        l0 = lines[0]
        cand = make([m0], [l0])
        while _json_bytes(cand) > max_bytes and (len(str(m0.get("name") or "")) > 40 or len(l0) > 40):
            if len(str(m0.get("name") or "")) > 40:
                m0["name"] = str(m0["name"])[:len(str(m0["name"])) // 2]
            if len(l0) > 40:
                l0 = l0[:len(l0) // 2]
            cand = make([m0], [l0])
        if _json_bytes(cand) <= max_bytes:
            return cand
    cand = make([], [])
    _trim_single_metadata(cand, max_bytes)
    return cand


def _fit_table_bytes(out: dict[str, Any], *, skip: int, total_rows: int,
                     max_bytes: Optional[int] = None) -> dict[str, Any]:
    """Enforce ``<= max_bytes`` UTF-8 JSON bytes on single-citation ``table: true``
    responses by trimming oversized metadata if needed, slicing ``rows`` cleanly, and
    setting ``next_skip = skip + len(shown)`` and ``more = True`` (never emitting
    ``next_skip == skip``)."""
    if max_bytes is None:
        max_bytes = SINGLE_MAX_BYTES   # read at call time
    if _json_bytes(out) <= max_bytes:
        return out
    base = dict(out)
    all_rows = list(base.get("rows") or ())

    def make(rows_slice: list[dict[str, Any]], *, allow_more: bool = True) -> dict[str, Any]:
        remaining = max(0, total_rows - (skip + len(rows_slice)))
        has_more = allow_more and remaining > 0 and (len(rows_slice) > 0 or total_rows == 0)
        cand = {
            **base,
            "rows": rows_slice,
            "returned": len(rows_slice),
            "total_available": total_rows,
            "truncated": (remaining > 0) or skip > 0,
            "more": bool(has_more),
        }
        if has_more:
            cand["next_skip"] = skip + len(rows_slice)
        else:
            cand.pop("next_skip", None)
        return cand

    # Reserve at least 4 KB for row data when wide profiles/headers blow the budget first.
    if all_rows and _json_bytes(make([], allow_more=False)) > max_bytes - 4096:
        empty = make([], allow_more=False)
        _trim_single_metadata(empty, max(1024, max_bytes - 4096))
        for k in list(empty):
            if k not in ("rows", "returned", "truncated", "more", "next_skip"):
                base[k] = empty[k]

    if all_rows:
        lo, hi = 0, len(all_rows)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_bytes(make(all_rows[:mid])) <= max_bytes:
                lo = mid
            else:
                hi = mid - 1
        if lo >= 1:
            return make(all_rows[:lo])
        # Even 1 row exceeded budget (ultra-wide cell or 1,500+ columns): shrink long cell
        # strings first, then slice row0["cells"] so row 0 ALWAYS fits and next_skip advances!
        row0 = {**all_rows[0], "cells": list(all_rows[0].get("cells") or ())}
        cand = make([row0])
        while _json_bytes(cand) > max_bytes:
            longest_len = max(
                (len(c) for c in row0["cells"] if isinstance(c, str)),
                default=0,
            )
            if longest_len <= 128:
                break
            cutoff = max(128, longest_len // 2)
            row0["cells"] = [
                (c[:cutoff] if isinstance(c, str) and len(c) > cutoff else c)
                for c in row0["cells"]
            ]
            row0["truncated"] = True
            cand = make([row0])
        if _json_bytes(cand) > max_bytes and len(row0["cells"]) > 1:
            cells_all = list(row0["cells"])
            c_lo, c_hi = 0, len(cells_all)
            while c_lo < c_hi:
                c_mid = (c_lo + c_hi + 1) // 2
                trial = {**row0, "cells": cells_all[:c_mid], "truncated": True,
                         "cells_truncated": True}
                if _json_bytes(make([trial])) <= max_bytes:
                    c_lo = c_mid
                else:
                    c_hi = c_mid - 1
            row0["cells"] = cells_all[:c_lo]
            row0["truncated"] = True
            row0["cells_truncated"] = True
            cand = make([row0])
        if _json_bytes(cand) > max_bytes:
            _trim_single_metadata(cand, max_bytes)
        if _json_bytes(cand) <= max_bytes:
            return cand
        # Absolute fallback: never emit next_skip == skip or more=True with 0 rows returned.
        cand = make([], allow_more=False)
        _trim_single_metadata(cand, max_bytes)
        return cand
    _trim_single_metadata(base, max_bytes)
    return base


def _fit_query_bytes(out: dict[str, Any], row_lines: list[str], *, skip: int, matched: int,
                     max_bytes: Optional[int] = None) -> dict[str, Any]:
    """Enforce ``<= max_bytes`` UTF-8 JSON bytes on single-citation ``where``/``sum``
    responses by trimming oversized metadata if needed, slicing displayed row lines cleanly,
    and setting ``next_skip`` + ``more = bool(remaining > 0)`` (never ``next_skip == skip``)."""
    if max_bytes is None:
        max_bytes = SINGLE_MAX_BYTES   # read at call time
    base = dict(out)

    def make(lines: list[str], *, allow_more: bool = True) -> dict[str, Any]:
        remaining = max(0, matched - (skip + len(lines)))
        has_more = allow_more and remaining > 0 and (len(lines) > 0 or matched == 0)
        cand = {
            **base,
            "content": {"untrusted_text": "\n".join(lines)},
            "returned": len(lines),
            "total_available": matched,
            "truncated": bool(remaining) or skip > 0,
            "more": bool(has_more),
        }
        if has_more:
            cand["next_skip"] = skip + len(lines)
        else:
            cand.pop("next_skip", None)
        return cand

    full = make(row_lines)
    if _json_bytes(full) <= max_bytes:
        return full

    if row_lines and _json_bytes(make([], allow_more=False)) > max_bytes - 4096:
        empty = make([], allow_more=False)
        _trim_single_metadata(empty, max(1024, max_bytes - 4096))
        for k in list(empty):
            if k not in ("content", "returned", "truncated", "more", "next_skip"):
                base[k] = empty[k]

    if row_lines:
        lo, hi = 0, len(row_lines)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_bytes(make(row_lines[:mid])) <= max_bytes:
                lo = mid
            else:
                hi = mid - 1
        if lo >= 1:
            return make(row_lines[:lo])
        # Even 1 row line exceeded budget: shrink that 1 line so pagination still advances.
        line0 = row_lines[0]
        l_lo, l_hi = 0, len(line0)
        while l_lo < l_hi:
            l_mid = (l_lo + l_hi + 1) // 2
            if _json_bytes(make([line0[:l_mid]])) <= max_bytes:
                l_lo = l_mid
            else:
                l_hi = l_mid - 1
        cand = make([line0[:l_lo]])
        if _json_bytes(cand) > max_bytes:
            _trim_single_metadata(cand, max_bytes)
        if _json_bytes(cand) <= max_bytes and l_lo > 0:
            return cand
        cand = make([], allow_more=False)
        _trim_single_metadata(cand, max_bytes)
        return cand
    _trim_single_metadata(full, max_bytes)
    return full


def _fit_find_bytes(out: dict[str, Any], *, skip: int, matched_total: int,
                    max_bytes: Optional[int] = None) -> dict[str, Any]:
    """Enforce ``<= max_bytes`` UTF-8 JSON bytes on single-citation ``find`` responses,
    keeping ``matches`` and ``content.untrusted_text`` strictly in sync with ``next_skip``
    and ``more = bool(remaining > 0)`` (never emitting ``next_skip == skip``)."""
    if max_bytes is None:
        max_bytes = SINGLE_MAX_BYTES   # read at call time
    if _json_bytes(out) <= max_bytes:
        return out
    base = dict(out)
    all_matches = list(base.get("matches") or ())

    def make(matches_slice: list[dict[str, Any]], *, allow_more: bool = True) -> dict[str, Any]:
        remaining = max(0, matched_total - (skip + len(matches_slice)))
        has_more = allow_more and remaining > 0 and (len(matches_slice) > 0 or matched_total == 0)
        cand = {
            **base,
            "matches": matches_slice,
            "content": {"untrusted_text": _format_find_matches(matches_slice)},
            "returned": len(matches_slice),
            "total_available": matched_total,
            "truncated": bool(remaining) or skip > 0,
            "more": bool(has_more),
        }
        if has_more:
            cand["next_skip"] = skip + len(matches_slice)
        else:
            cand.pop("next_skip", None)
        return cand

    if all_matches and _json_bytes(make([], allow_more=False)) > max_bytes - 4096:
        empty = make([], allow_more=False)
        _trim_single_metadata(empty, max(1024, max_bytes - 4096))
        for k in list(empty):
            if k not in ("matches", "content", "returned", "truncated", "more", "next_skip"):
                base[k] = empty[k]

    if all_matches:
        lo, hi = 0, len(all_matches)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_bytes(make(all_matches[:mid])) <= max_bytes:
                lo = mid
            else:
                hi = mid - 1
        if lo >= 1:
            return make(all_matches[:lo])
        m0 = dict(all_matches[0])
        cand = make([m0])
        while _json_bytes(cand) > max_bytes and len(str(m0.get("line") or "")) > 32:
            m0["line"] = str(m0["line"])[:len(str(m0["line"])) // 2]
            m0["truncated"] = True
            cand = make([m0])
        if _json_bytes(cand) > max_bytes:
            _trim_single_metadata(cand, max_bytes)
        if _json_bytes(cand) <= max_bytes:
            return cand
        cand = make([], allow_more=False)
        _trim_single_metadata(cand, max_bytes)
        return cand
    _trim_single_metadata(base, max_bytes)
    return base


def _fit_window_bytes(out: dict[str, Any], max_bytes: Optional[int] = None) -> dict[str, Any]:
    """Enforce ``<= max_bytes`` UTF-8 JSON bytes on single-citation plain window reads
    (e.g. multi-byte UTF-8 or huge outlines), excluding any binary ``_image_block``.
    Trims oversized ``outline``/metadata FIRST so a huge outline never produces
    ``returned=0, next_offset=offset``."""
    if max_bytes is None:
        max_bytes = SINGLE_MAX_BYTES   # read at call time
    if _measured_single(out) <= max_bytes:
        return out
    out = dict(out)
    content = out.get("content")
    text = content.get("untrusted_text") if isinstance(content, Mapping) else None
    if isinstance(text, str) and text:
        # Trim outline & metadata first whenever they consume more than half the budget,
        # reserving at least half of max_bytes for document text so pagination always advances.
        empty = {**out, "content": {"untrusted_text": ""}}
        if _measured_single(empty) > max_bytes // 2:
            _trim_single_metadata(empty, max_bytes // 2)
            for k in list(empty):
                if k != "content":
                    out[k] = empty[k]
        if _measured_single(out) <= max_bytes:
            return out
        lo, hi = 0, len(text)
        offset = int(out.get("offset") or 0)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand = {
                **out,
                "content": {"untrusted_text": text[:mid]},
                "returned": mid,
                "next_offset": offset + mid,
                "truncated": True,
                "complete": False,
            }
            if _measured_single(cand) <= max_bytes:
                lo = mid
            else:
                hi = mid - 1
        # Snap back to a line boundary when possible so pagination never splits a line
        # in half (matches doc_read.window's line-aligned offset semantics).
        if lo < len(text):
            cut = text.rfind("\n", 0, lo)
            if cut > 0:
                lo = cut + 1
        out = {
            **out,
            "content": {"untrusted_text": text[:lo]},
            "returned": lo,
            "next_offset": offset + lo if lo > 0 else None,
            "truncated": True,
            "complete": False,
        }
    if _measured_single(out) > max_bytes:
        _trim_single_metadata(out, max_bytes)
    return out


_BATCH_FORBIDDEN = ("offset", "sheet", "where", "sum", "header_row", "table", "skip", "member")


def _call_batch(backend: Any, reader: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Read up to ``BATCH_MAX`` citations in one call, enforcing the exact same per-citation
    ACL and egress gates on every ref while keeping total output bounded."""
    if "citation" in arguments:
        return _error("invalid_input", "send citation (one) or citations (up to 6), not both")
    bad_args = [k for k in _BATCH_FORBIDDEN if k in arguments]
    if bad_args:
        return _error(
            "invalid_input",
            "citations supports plain read (optional chars) or find only; call with a single "
            f"citation for {', '.join(bad_args)}",
        )
    many = arguments.get("citations")
    if not isinstance(many, list) or not many or len(many) > BATCH_MAX:
        return _error("invalid_input", f"citations must be a list of 1 to {BATCH_MAX} citations")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in many:
        if not isinstance(item, str) or not item.strip():
            return _error("invalid_input", "each entry in citations must be a non-empty string")
        c = item.strip()
        if c in seen:
            return _error("invalid_input", "citations must not contain duplicates")
        seen.add(c)
        cleaned.append(c)
    chars = arguments.get("chars")
    if chars is not None and (isinstance(chars, bool) or not isinstance(chars, int)
                              or chars < 1000 or chars > doc_read.MAX_WINDOW):
        return _error("invalid_input", f"chars must be an integer between 1000 and {doc_read.MAX_WINDOW}")
    words = arguments.get("find")
    if words is not None and (not isinstance(words, str) or not words.strip()):
        return _error("invalid_input", "find must be words")
    per_doc = min(chars or doc_read.WINDOW, max(BATCH_MIN_DOC_CHARS, BATCH_TOTAL_CHARS // len(cleaned)))
    remaining = BATCH_TOTAL_CHARS
    documents: list[dict[str, Any]] = []
    for c in cleaned:
        single_args: dict[str, Any] = {"citation": c}
        if words is not None:
            single_args["find"] = words
        else:
            single_args["chars"] = min(per_doc, max(1000, remaining))
        got = _call_single(backend, reader, single_args, include_image=False)
        if "error" in got:
            documents.append({"citation": c, "error": got["error"]})
            continue
        if words is None:
            content = got.get("content")
            text = content.get("untrusted_text") if isinstance(content, Mapping) else None
            if isinstance(text, str):
                if len(text) > remaining:
                    cut = max(0, remaining)
                    got = dict(got)
                    got["content"] = {"untrusted_text": text[:cut]}
                    got["truncated"] = True
                    got["complete"] = False
                    if "offset" in got and isinstance(got.get("offset"), int):
                        got["returned"] = cut
                        got["next_offset"] = got["offset"] + cut
                    remaining = 0
                else:
                    remaining -= len(text)
        documents.append(got)
    succeeded = sum(1 for d in documents if "error" not in d)
    result: dict[str, Any] = {
        "documents": documents,
        "count": len(cleaned),
        "succeeded": succeeded,
        "failed": len(cleaned) - succeeded,
        "window_chars": per_doc,
    }
    return _fit_batch_bytes(result, BATCH_MAX_BYTES)


def _format_find_matches(matches: Sequence[Mapping[str, Any]]) -> str:
    return "\n".join(f"@{m['offset']} [{m['in'] or '-'}] {m['line']}" for m in matches)


def _fit_batch_bytes(result: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Guarantee a batch ``plx.read_document`` payload serializes to ``<= max_bytes``
    UTF-8 JSON bytes (so clients never truncate it to a disk stub) across ALL modes
    (plain read, ``find`` matches, multi-byte UTF-8, huge outlines, and oversized
    ``not_read`` / ``error`` strings) with no arbitrary iteration cap."""
    import json

    def encoded_len(obj: Any) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":"),
                              default=str).encode("utf-8"))

    if encoded_len(result) <= max_bytes:
        return result
    docs = [dict(d) for d in result["documents"]]
    out = {**result, "documents": docs}

    # First cap oversized error / not_read diagnostic strings so they cannot starve document data.
    for doc in docs:
        err = doc.get("error")
        if isinstance(err, Mapping):
            err_copy = dict(err)
            for k in ("message", "detail"):
                v = err_copy.get(k)
                if isinstance(v, str) and len(v) > 400:
                    err_copy[k] = v[:400]
            doc["error"] = err_copy
        nr = doc.get("not_read")
        if isinstance(nr, str) and len(nr) > 400:
            doc["not_read"] = nr[:400]

    while True:
        size = encoded_len(out)
        if size <= max_bytes:
            return out
        excess = size - max_bytes

        # 1. Trim find-mode matches (and keep content.untrusted_text strictly in sync).
        match_idx, match_bytes = -1, 0
        for idx, doc in enumerate(docs):
            matches = doc.get("matches")
            if isinstance(matches, list) and matches:
                mb = encoded_len(matches)
                if mb > match_bytes:
                    match_idx, match_bytes = idx, mb
        if match_idx >= 0:
            doc = docs[match_idx]
            matches = list(doc["matches"])
            if len(matches) > 1:
                # Drop tail proportionally (at least 1 item) so convergence is O(log N).
                keep_n = max(0, min(len(matches) - 1,
                                    len(matches) - max(1, (len(matches) * excess) // max(match_bytes * 2, 1),
                                                       len(matches) // 3)))
                matches = matches[:keep_n]
            else:
                line = str(matches[0].get("line") or "")
                if len(line) > 64:
                    m0 = dict(matches[0])
                    m0["line"] = line[:len(line) // 2]
                    m0["truncated"] = True
                    matches = [m0]
                else:
                    matches = []
            doc["matches"] = matches
            doc["content"] = {"untrusted_text": _format_find_matches(matches)}
            doc["returned"] = len(matches)
            total_matched = doc.get("matched_total")
            if isinstance(total_matched, int):
                doc["more"] = max(0, total_matched - len(matches))
            else:
                doc["more"] = int(doc.get("more") or 0) + 1
            doc["next_skip"] = len(matches)
            doc["truncated"] = True
            doc["complete"] = False
            continue

        # 2. Trim plain-read document content.untrusted_text (UTF-8 byte-aware).
        best_idx, best_bytes = -1, 0
        for idx, doc in enumerate(docs):
            content = doc.get("content")
            text = content.get("untrusted_text") if isinstance(content, Mapping) else None
            if isinstance(text, str) and text:
                tb = len(text.encode("utf-8"))
                if tb > best_bytes:
                    best_idx, best_bytes = idx, tb
        if best_idx >= 0:
            doc = docs[best_idx]
            text = doc["content"]["untrusted_text"]
            target_bytes = max(0, best_bytes - max(excess, best_bytes // 3, 256))
            keep = min(len(text) - 1, int(len(text) * target_bytes / max(best_bytes, 1)))
            keep = max(0, keep)
            doc["content"] = {"untrusted_text": text[:keep]}
            doc["truncated"] = True
            doc["complete"] = False
            if "offset" in doc and isinstance(doc.get("offset"), int):
                doc["returned"] = keep
                doc["next_offset"] = doc["offset"] + keep
            continue

        # 3. Trim outlines all the way down to 0 if needed.
        outline_idx, outline_len = -1, 0
        for idx, doc in enumerate(docs):
            outline = doc.get("outline")
            if isinstance(outline, list) and len(outline) > outline_len:
                outline_idx, outline_len = idx, len(outline)
        if outline_idx >= 0:
            doc = docs[outline_idx]
            doc["outline"] = doc["outline"][:outline_len // 2]
            doc["truncated"] = True
            doc["complete"] = False
            continue

        # 4. Last resort: trim long diagnostic/metadata strings on docs so max_bytes holds.
        shrunk = False
        for doc in docs:
            for k in ("not_read", "note", "captured_text_note", "ocr_note_more",
                      "ocr_note", "name", "citation"):
                v = doc.get(k)
                if isinstance(v, str) and len(v) > 40:
                    doc[k] = v[:len(v) // 2]
                    shrunk = True
            err = doc.get("error")
            if isinstance(err, Mapping):
                err_copy = dict(err)
                changed = False
                for k in ("message", "detail"):
                    v = err_copy.get(k)
                    if isinstance(v, str) and len(v) > 40:
                        err_copy[k] = v[:len(v) // 2]
                        changed = True
                if changed:
                    doc["error"] = err_copy
                    shrunk = True
        if not shrunk:
            return out


def call(backend: Any, reader: Any, arguments: Any) -> dict[str, Any]:
    """One ``plx.read_document`` call as ``reader`` (see the module doc)."""
    if not isinstance(arguments, Mapping):
        return _error("invalid_input", "arguments must be an object")
    unknown = sorted(set(arguments) - set(SPEC["inputSchema"]["properties"]))
    if unknown:
        return _error("invalid_input", "unknown arguments: " + ", ".join(unknown)[:200])
    if "citations" in arguments:
        return _call_batch(backend, reader, arguments)
    return _call_single(backend, reader, arguments, include_image=True)


def _call_single(backend: Any, reader: Any, arguments: Mapping[str, Any], *,
                 include_image: bool = True) -> dict[str, Any]:
    """Single-citation ``plx.read_document`` execution."""
    citation = arguments.get("citation")
    if not isinstance(citation, str) or not citation.strip():
        return _error("invalid_input", "send citation or citations")
    citation = citation.strip()
    offset, chars, words = arguments.get("offset"), arguments.get("chars"), arguments.get("find")
    for name, value in (("offset", offset), ("chars", chars)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or value < 0):
            return _error("invalid_input", f"{name} must be a whole number >= 0")
    if words is not None and (not isinstance(words, str) or not words.strip()):
        return _error("invalid_input", "find must be words")
    tabular = arguments.get("table") is True
    if "table" in arguments and not isinstance(arguments["table"], bool):
        return _error("invalid_input", "table is true or false")
    asked_rows = any(k in arguments for k in ("where", "sum", "sheet", "header_row")) \
        and not tabular
    if tabular and (offset is not None or words is not None or "sum" in arguments):
        return _error("invalid_input", "table goes with sheet, header_row, where and skip only")
    if "skip" in arguments and not tabular and words is None and not asked_rows:
        return _error("invalid_input", "skip goes with table, where/sum, or find")
    for name in ("skip",):
        value = arguments.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or value < 0):
            return _error("invalid_input", f"{name} must be a whole number >= 0")
    if sum(x is not None for x in (offset, words)) + asked_rows > 1:
        return _error("invalid_input", "send one of offset, find, or where/sum")
    try:
        guard = backend._instruct_guard()
    except Exception:  # noqa: BLE001 - undecidable: nothing read
        guard = None
    if guard is None or getattr(guard, "unavailable", "absent"):
        return _error("not_ready", "Documents can't be read right now: the list of people "
                      "whose data stays out is not loaded.")
    # opened and checked on every call (the reader's access and the exclusion as they are
    # now); only the reading of the same bytes is kept
    opened = _open(backend, reader, citation)
    if isinstance(opened, dict):
        return opened
    name, data = opened
    member = arguments.get("member")
    if member is not None and (not isinstance(member, str) or not member.strip()):
        return _error("invalid_input", "member is the path of a file inside the archive")
    try:
        if member is not None:
            name, data = doc_read.zip_member(data, member.strip())
        else:
            members = doc_read.zip_members(data)
            if members is not None:
                return _archive(backend, guard, citation, name, members)
    except ValueError as why:
        return _error("invalid_input", str(why))
    # a kept file's scanned pages the background reading has done (``ocr_background``)
    desk = getattr(backend, "_uploads", None)
    desk = desk() if citation.startswith("file:") and callable(desk) else None
    file_id = citation[len("file:"):]
    later = ocr_background.known(desk, file_id) if desk is not None else None
    key = (str(getattr(reader, "key", "")), hashlib.sha256(data).hexdigest(),
           "" if later is None else hashlib.sha256(
               repr(sorted(later.items())).encode()).hexdigest())
    is_raster = (not name.endswith(CAPTURED_SUFFIX)) and doc_read.kind_of(data) == "image"
    kept = KEPT.get(key)
    if kept is None:
        try:
            reading = doc_read.read(name, data, ocr_cap=doc_read.REQUEST_OCR_PAGES,
                                    ocr_known=later)
            text = reading.text
            about = {"kind": reading.kind, "parts": reading.parts,
                     "outline": _outline(text), "not_read": reading.unread,
                     "ocr_pages": reading.ocr_pages, "pending": len(reading.ocr_pending),
                     "grids": reading.grids, "ocr_numbers": reading.ocr_numbers,
                     "scans": reading.ocr_total}
            KEPT.put(key, text, about)
        except doc_read.Unread as why:
            if not is_raster:
                return _error("unreadable", str(why))
            # A product/packaging photo may hold zero OCR words (or OCR may be unavailable);
            # keep going so the ACL + exclusion gates still screen it and visual inspection
            # can still return the bounded MCP image block if the bytes decode cleanly.
            text = ""
            about = {"kind": "image", "parts": 1, "outline": [], "not_read": [],
                     "ocr_pages": 0, "pending": 0, "grids": [], "ocr_numbers": [],
                     "scans": 0, "ocr_unread": str(why)}
    else:
        text, about = kept
    if about.get("pending") and desk is not None:
        # more scanned pages than one request reads: the rest is read in the background
        about = dict(about, background=ocr_background.start(desk, file_id))
    # the whole text, image metadata (if any) and the name (including extension-stripped
    # stem so addresses glued to ".jpg"/".png" still match), before any of it reaches the model
    meta_text = _image_metadata_text(data) if is_raster else ""
    base_name = name[:-len(CAPTURED_SUFFIX)] if name.endswith(CAPTURED_SUFFIX) else name
    stem = os.path.splitext(base_name)[0]
    tokenized_stem = re.sub(r"[/\\|;,_]+", " ", stem)
    screen_parts = [name, stem, tokenized_stem, text]
    if meta_text:
        screen_parts.append(meta_text)
    withheld = backend._pw_withheld(" \n".join(screen_parts), guard)
    if withheld:
        return _egress_withheld_error(withheld)
    captured = name.endswith(CAPTURED_SUFFIX)
    about = dict(about, name=name[:-len(CAPTURED_SUFFIX)] if captured else name)
    out: dict[str, Any] = {"citation": citation, "name": about["name"], "kind": about["kind"],
                           "total_chars": len(text)}
    if captured:
        out["kind"] = "captured_text"
        out["captured_text_note"] = (
            "The original file is not held here; this is the text the capture extracted from "
            "it (a scanned page read by OCR is unconfirmed). Layout, images and any page the "
            "extraction left out are not in it.")
    if about["not_read"]:
        out["not_read"] = about["not_read"]
    if about.get("pending"):
        bg = about.get("background")
        out["ocr_pending_pages"] = about["pending"]
        out["ocr_note_more"] = (
            f"{about['ocr_pages']} of {about['scans']} scanned pages were read now; "
            + ("the other " + str(about["pending"]) + " are still being read in the "
               "background: read this file again in a few minutes for them."
               if bg in ("started", "running") else
               "the other " + str(about["pending"]) + " were not read (a request reads at "
               "most " + str(doc_read.REQUEST_OCR_PAGES) + " scanned pages; a file kept as "
               "yours is read on in the background)."))
    if about["ocr_pages"]:
        out["ocr_pages"] = about["ocr_pages"]
        out["ocr_note"] = "pages read by OCR: check odd figures or codes against the page"
    if tabular:
        return _table(out, text, about, citation, key[1], arguments)
    if asked_rows:
        where, sums = arguments.get("where") or [], arguments.get("sum") or []
        if not isinstance(where, list) or not isinstance(sums, list) or not all(
                isinstance(x, str) for x in sums) or not isinstance(
                arguments.get("sheet", ""), str):
            return _error("invalid_input", "where is a list of conditions, sum a list of "
                          "column names, sheet a name")
        header_row = arguments.get("header_row")
        if header_row is not None and (isinstance(header_row, bool)
                                       or not isinstance(header_row, int)):
            return _error("invalid_input", "header_row must be a row number")
        skip = arguments.get("skip") or 0
        try:
            got = doc_read.query(text, arguments.get("sheet"), where, sums, header_row,
                                 keep=(skip > 0), sheets=_sheets_for(text, about))
        except ValueError as why:
            return _error("invalid_input", str(why))
        if skip > 0:
            table_rows = got.pop("table", [])
            page_slice = table_rows[skip:skip + doc_read.MAX_QUERY_ROWS]
            row_lines = [f"r{num} | " + " | ".join(cells) for num, cells in page_slice]
        else:
            row_lines = list(got["rows"])
        out.update({k: v for k, v in got.items() if k not in ("rows", "table")})
        return _fit_query_bytes(out, row_lines, skip=skip, matched=int(got["matched"]))
    if words is not None:
        skip = arguments.get("skip") or 0
        got = doc_read.find(text, words, skip=skip,
                            max_line_chars=doc_read.FIND_LINE_CHARS)
        out.update(got)
        out["more"] = bool(got.get("more"))
        out["content"] = {"untrusted_text": _format_find_matches(got["matches"])}
        return _fit_find_bytes(out, skip=skip, matched_total=int(got["matched_total"]))
    page = doc_read.window(text, offset or 0, chars or doc_read.WINDOW)
    if offset is None:
        out["outline"] = about["outline"]
    out.update({"offset": page["offset"], "next_offset": page["next_offset"],
                "total_chars": page["total_chars"],
                "total_available": page["total_available"],
                "returned": page["returned"],
                "truncated": bool(page["next_offset"] is not None or page["offset"] > 0
                                  or about["not_read"]),
                "complete": page["next_offset"] is None and page["offset"] == 0
                and not about["not_read"],
                "content": {"untrusted_text": page["text"]}})
    if is_raster and (offset is None or offset == 0):
        if include_image:
            image_block = _prepare_image_block(data)
            if image_block is not None:
                out["_image_block"] = image_block
                out["note"] = (_NO_OCR_IMAGE_NOTE if not text.strip()
                               else "Image attached for visual inspection alongside OCR text.")
            elif about.get("ocr_unread"):
                return _error("unreadable", str(about["ocr_unread"]))
        else:
            out["note"] = (
                "Raster image; call plx.read_document with this single citation for direct "
                "visual inspection."
            )
    elif is_raster and about.get("ocr_unread") and not text.strip():
        return _error("unreadable", str(about["ocr_unread"]))
    return _fit_window_bytes(out)


def tool(backend: Any, reader: Any) -> Any:
    from operating.agent_session import LocalTool
    return LocalTool(spec=SPEC, call=lambda a: call(backend, reader, a))
