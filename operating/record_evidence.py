"""Which documents are evidence about a business record: one definition, read by
``plx.documents`` (so the record page, Ask and the file list all see the same verdict) and by
the nightly record-quality check (``operating.record_quality``).

A document reaches a record by a link. A link whose tier is firm (``TRUSTED``: a key the
systems state, a reviewed or a corroborated link) makes the document the record's evidence.
A ``lead`` link (a number found in the text) needs a SECOND matching fact first:

* **counterparty**: the document is from, to or about the record's counterparty (its mail's
  supplier or customer is the record's, one party across systems: ``biz.party_members``); or
* **date and a number no one else holds** (mail and its attachments: a message's day is
  when it was sent; a file's is only when it was last saved): the document's day falls within the record's
  life (from its first day less ``START_SLACK_DAYS`` to its last, or today while open, plus
  ``END_SLACK_DAYS``: the PO mention resolver's window, ``ontology.po_mention_resolve``) and
  the number it cites is held by this record alone (``operating.record_identity.holders``:
  never two counterparties' records).

A file is also the counterparty's when a folder of its path is named exactly as the
counterparty is (``/Suppliers/Actera Ingredients/...``). A lead without a second fact is ``possible``: shown apart as "possible related
(unconfirmed)", never as the record's history. Three kinds of document are never evidence:

* **pictures of a mail's layout**: a signature logo, a social icon, a banner: a mail
  attachment its sender's mail program put inline, whose bytes recur in other messages, that
  the reading model read as part of how a mail looks (``operating.mail_layout``,
  ``layout_pictures``). Left out and said why; the attachment itself still opens by its handle;

* **system files**: a file of a program kind (code, configuration, log) or one in a folder
  whose files are mostly of those kinds (a code workspace, a sync log folder, app output).
  The kind is the file's format, read from its name's extension (``KIND_OF``); the folder's
  kind is the commonest kind of its own files, measured in the data when asked
  (``folder_kinds``). No folder or file name is listed anywhere;
* **delivery reports and other mail the mail system sends** are never a conversation: a
  message whose sender is in our own domains (``biz.staff``'s) but is no person the store
  binds it to (no ``Email.sent_by_person`` link: Exchange's delivery reports, a system's
  no-reply) is ``system_mail``. It can still be evidence (an order confirmation Sage sent, a
  report that the PO mail bounced), by its link or second fact like any document, and is
  shown as the system's, never as someone's message.

``judge`` decides from facts (pure); ``read`` gathers the facts in one read-only pass over
Postgres. A document whose facts cannot be read is ``possible`` with that said, never
evidence by default.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import logging
import posixpath
import re
from typing import Any, Iterable, Mapping, Optional, Sequence

from operating.record_handles import record_key_sql, same_record_sql
from ontology.po_mention_resolve import END_SLACK_DAYS, START_SLACK_DAYS

from . import record_identity as ri

LOG = logging.getLogger(__name__)

TRUSTED = frozenset({"verified", "reviewed", "corroborated"})
EVIDENCE, POSSIBLE, LEFT_OUT = "evidence", "possible", "left_out"
TWIN_SUFFIXES = (".same_record_as", ".bc_posted_as")

# A file's kind by its format (the extension's family). Program, config, log, instrument and
# temp/binary artifact kinds are never business evidence; a folder is a system folder when its
# commonest kind is one of them.
_PROGRAM = ("js mjs cjs ts tsx jsx py pyc pyo sh bash zsh ps1 psm1 bat cmd vbs css scss less "
            "java kt go rb php cs c h cpp hpp rs swift lua pl sql map wasm tsbuildinfo")
_CONFIG = "json yaml yml toml lock ini env cfg conf xml"
_LOG = "log out trace"
_TEMP = ("tmp temp bak swp swo orig ds_store pid class o so dll exe msi dmg bin dat db "
         "sqlite sqlite3")
_DOCUMENT = ("pdf doc docx xls xlsx xlsm xlsb csv msg eml ppt pptx odt ods rtf tif tiff "
             "jpg jpeg png heic")
KIND_OF: dict[str, str] = {
    **{e: "program" for e in _PROGRAM.split()}, **{e: "config" for e in _CONFIG.split()},
    **{e: "log" for e in _LOG.split()}, **{e: "temp" for e in _TEMP.split()},
    **{e: "document" for e in _DOCUMENT.split()}}
SYSTEM_KINDS = frozenset({"program", "config", "log", "instrument", "temp"})

# Non-business path segments (build/tmp/sync logs/portal code repo/instrument telemetry) that
# never hold business documents even when an artifact inside carries a generic extension.
_SYSTEM_PATH_SEGMENTS = frozenset({
    "tmp", "sync_logs", "node_modules", ".git", "__pycache__", ".next", ".venv", "venv",
    "plx-customer-portal",
})
_PERSONAL_ROOTS = frozenset({"personal"})
_PERSONAL_EXPENSE_SEGMENTS = frozenset({
    "expenses", "expense_reports", "reimbursements", "personal_expenses", "receipts_personal",
})
_IMAGE_EXTS = frozenset({"png", "jpg", "jpeg", "gif", "bmp", "webp", "heic"})
_SCREENSHOT_NAME = re.compile(
    r"(?:^|[\s._-])(?:email|screenshot|screen[\s_-]?shot|snip|capture)(?:$|[\s._-])", re.I
)
_UUID_IMAGE_NAME = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)
_RECEIPT_NAME = re.compile(r"(?:^|[\s._-])receipt(?:$|[\s._-])", re.I)
_PERSONAL_RECEIPT_CUES = re.compile(
    r"(?:^|[\s._-])(?:uber|lyft|airbnb|starbucks|tim[\s_-]?hortons|parking|hotel|flight|"
    r"boarding[\s_-]?pass|meal|lunch|dinner|taxi|expense[\s_-]?report|reimbursement)(?:$|[\s._-])",
    re.I,
)
_PO_NAME_NUM = re.compile(
    r"\b(?:PO\s*[#-]?\s*|Purchase\s+Order\s*#?\s*)(?:PO\s*#?\s*)?(\d{2,})\b", re.I
)
_PO_FIELD_NUM = re.compile(r"(?:^|[^0-9])0*([0-9]{2,})(?=[^0-9]|$)")
_SO_NAME_NUM = re.compile(r"\b(?:OR[#-]?|SO\s*[#-]?\s*)0*(\d{4,})\b", re.I)

# Lead-tier document/mention link types pointing to a PurchaseOrder or SalesOrder whose
# own stated document number must not contradict the target record's numbers.
# Identity/crosswalk links (e.g. PurchaseOrder.same_record_as) are never filtered here.
PO_LEAD_LINK_TYPES = frozenset({
    "CustomerPoDocument.for_purchase_order",
    "ContainerMember.mentions_purchase_order",
    "PackingSlip.for_purchase_order",
    "CertificateOfAnalysis.for_purchase_order",
    "SupplierInvoice.for_purchase_order",
    "FreightBill.for_purchase_order",
    "SupplierConfirmation.confirms",
    "ExpenseReceipt.mentions_purchase_order",
    "MCTask.mentions_purchase_order",
    "SharePointListItem.mentions_purchase_order",
    "PlannerTask.mentions_purchase_order",
})
SO_LEAD_LINK_TYPES = frozenset({
    "ContainerMember.mentions_sales_order",
    "SupplierInvoice.for_sales_order",
    "PackingSlip.for_sales_order",
    "FreightBill.for_sales_order",
    "CustomerPoDocument.for_sales_order",
    "SupplierConfirmation.for_sales_order",
    "SharePointListItem.mentions_sales_order",
    "ExpenseReceipt.mentions_sales_order",
})
_PO_TARGET_COLS = (
    "po_number",
    "fm_po_number",
    "sage_po_number",
    "supplier_po_number",
    "bc_po_number",
    "portal_po_number",
)
_CONTAINER_SYSTEM_EXTS = tuple(sorted(
    {ext for ext, kind in KIND_OF.items() if kind in SYSTEM_KINDS} | {"md"}
))
_CONTAINER_SYSTEM_EXT_SQL = (
    "\\.(" + "|".join(re.escape(e) for e in _CONTAINER_SYSTEM_EXTS) + ")$"
)
_CONTAINER_SYSTEM_PATH_SQL = (
    "(^|/)(" + "|".join(re.escape(s) for s in sorted(_SYSTEM_PATH_SEGMENTS)) + ")(/|$)"
)


def file_kind(name: Optional[str]) -> str:
    """The kind of a file by its format: ``program``, ``config``, ``log``, ``instrument``,
    ``temp``, ``document`` or ``other``."""
    base = posixpath.basename(str(name or ""))
    ext = base.rsplit(".", 1)[-1].lower() if "." in base.strip(".") else ""
    if ext.isdigit():
        return "instrument"
    return KIND_OF.get(ext, "other")


# a folder a system keeps for itself: hidden (".x"), or one whole folder name that is a cache,
# its words split at case changes and marks ("WebPartCache", "PersonalCacheLibrary", "_cache");
# never a business folder whose name only holds the word or the letters ("Cache Creek
# Supplies", "Cachet")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _machine_folder(part: str) -> Optional[str]:
    """``"hidden"`` or ``"cache"`` when the folder name ``part`` is one a system keeps for
    itself, else None."""
    if part.startswith("."):
        return "hidden"
    if any(c.isspace() for c in part):
        return None
    words = re.split(r"[^a-z]+", _CAMEL.sub(" ", part).lower())
    return "cache" if "cache" in words else None


# The formats only a program reads (a database, a log, a temp file): never an answer's source.
# Business data formats (xml, json, yaml, csv, numbered extensions) are not here: a supplier's
# shipment notice is xml, a price list may be "Price list 2026.11".
MACHINE_FORMATS: dict[str, str] = {
    "sqlite": "database", "sqlite3": "database", "db": "database",
    "log": "log", "tmp": "temp", "temp": "temp",
}


def machine_file(name: Optional[str], folder: Optional[str] = None) -> Optional[str]:
    """Why the file named ``name`` (its file name, never a display title) in the folder path
    ``folder`` is one a system keeps for itself: ``"cache"`` or ``"hidden"`` (a folder),
    ``"database"``, ``"log"`` or ``"temp"`` (its format); None for any other file. A folder
    path that ends in the file's own name is read as its folder."""
    base = posixpath.basename(str(name or "").replace("\\", "/"))
    if folder:
        parts = [p for p in str(folder).replace("\\", "/").split("/") if p]
        if parts and base and parts[-1] == base:
            parts = parts[:-1]
        for part in parts:
            why = _machine_folder(part)
            if why:
                return why
    ext = base.rsplit(".", 1)[-1].lower() if "." in base.strip(".") else ""
    return MACHINE_FORMATS.get(ext)


def is_system_artifact(name: Optional[str], path: Optional[str] = None) -> bool:
    """True when ``name``/``path`` is a code, config, log, temp, build or instrument artifact,
    or a file in a folder a system keeps for itself (hidden, or a cache: SharePoint's
    ``WebPartCache``)."""
    if file_kind(name) in SYSTEM_KINDS:
        return True
    if path:
        raw_parts = [p for p in str(path).replace("\\", "/").split("/") if p]
        if any(_machine_folder(p) for p in raw_parts[:-1]):
            return True
        low = str(path).replace("\\", "/").lower()
        parts = [p for p in low.split("/") if p]
        if any(p in _SYSTEM_PATH_SEGMENTS for p in parts[:-1]):
            return True
        if "/bruker/opus" in low:
            return True
    return False


def is_non_business_artifact(name: Optional[str], path: Optional[str] = None) -> bool:
    """True for personal-folder files (``/Personal/...``), personal expense/travel receipt
    files (unless explicitly naming an order/PO number), email/screen capture images
    (e.g. ``Tina_Email.png``, ``Screenshot 2026-10-15.png``), and bare UUID-named inline
    images (e.g. ``ccd40fe4-5482-4a2b-9c1d-1234567890ab.png``) that are not business docs."""
    base = posixpath.basename(str(name or ""))
    stem = base.rsplit(".", 1)[0] if "." in base.strip(".") else base
    ext = base.rsplit(".", 1)[1].lower() if "." in base.strip(".") else ""
    has_order_in_name = bool(_PO_NAME_NUM.search(stem) or _SO_NAME_NUM.search(stem))
    if path:
        low = str(path).replace("\\", "/").lower()
        parts = [p for p in low.split("/") if p]
        if len(parts) >= 2 and parts[0] in _PERSONAL_ROOTS:
            return True
        if not has_order_in_name and any(p in _PERSONAL_EXPENSE_SEGMENTS for p in parts[:-1]):
            return True
    if not has_order_in_name and _RECEIPT_NAME.search(stem) and _PERSONAL_RECEIPT_CUES.search(stem):
        return True
    if ext in _IMAGE_EXTS and (
        _SCREENSHOT_NAME.search(stem) or _UUID_IMAGE_NAME.fullmatch(stem)
    ):
        return True
    return False


def _is_unnumbered_receipt_name(name: Optional[str]) -> bool:
    """True when ``name`` is a ``*Receipt*`` filename carrying no explicit PO or SO number."""
    if not name:
        return False
    base = posixpath.basename(str(name))
    stem = base.rsplit(".", 1)[0] if "." in base.strip(".") else base
    return bool(
        _RECEIPT_NAME.search(stem)
        and not _PO_NAME_NUM.search(stem)
        and not _SO_NAME_NUM.search(stem)
    )


def _alnum_key(raw: Any) -> Optional[str]:
    key = re.sub(r"[^a-z0-9]", "", str(raw or "").lower())
    return key or None


def contradictory_lead_record_link(
    link_type: Any,
    tier: Any,
    other_label: Any,
    record_label: Any,
    record_fields: Optional[Mapping[str, Any]] = None,
    *,
    other_type: Any = None,
    other_fields: Optional[Mapping[str, Any]] = None,
    record_type: Any = None,
) -> bool:
    """True when an uncorroborated ``lead`` document/record link clearly contradicts its
    target record or attaches a non-business system archive file:

    1. ``ContainerMember`` system/config/code/log/temp/markdown files (e.g. ERP schema
       ``AOM2016_r1/PO0620.xml`` or repo ``*.json``/``SKILL.md``) linked via ``lead``.
    2. PO-targeted document/mention ``lead`` links (``PO_LEAD_LINK_TYPES``) whose own
       explicit PO number(s) (from ``po_number``/``po_reference`` fields or ``PO #...``
       in label/name) contradict EVERY PO number/alias on the target ``PurchaseOrder``.
       Multi-PO documents (e.g. ``"PO4544 / PO4727"``) are preserved whenever any stated
       number matches any target PO alias.
    3. SO-targeted document/mention ``lead`` links (``SO_LEAD_LINK_TYPES``) whose own
       explicit ``OR``/``SO`` number(s) contradict the target ``SalesOrder``.
    4. ``CertificateOfAnalysis.for_receipt_line`` ``lead`` links whose stated ``lot``
       contradicts the target ``ReceiptLine``'s ``supplier_lot_number``.

    Never blocks ``verified``, ``reviewed``, or ``corroborated`` links.
    """
    if str(tier or "").strip().lower() != "lead":
        return False
    lt = str(link_type or "").strip()
    o_type = str(other_type or "").strip()
    if not o_type and "." in lt:
        o_type = lt.split(".", 1)[0]
    o_fields = other_fields if isinstance(other_fields, Mapping) else {}
    r_fields = record_fields if isinstance(record_fields, Mapping) else {}

    # 1. ContainerMember system/config/code/markdown artifacts
    if o_type == "ContainerMember":
        fname = str(o_fields.get("name") or "").strip() or str(other_label or "").strip()
        fpath = str(o_fields.get("path") or "").strip() or None
        if fname:
            base = posixpath.basename(fname)
            ext = base.rsplit(".", 1)[-1].lower() if "." in base.strip(".") else ""
            if ext in _CONTAINER_SYSTEM_EXTS or is_system_artifact(fname, fpath):
                return True
        elif fpath and is_system_artifact("", fpath):
            return True

    # 2. PO-targeted document/mention lead links
    if lt in PO_LEAD_LINK_TYPES:
        po_field_raw = (
            str(o_fields.get("po_number") or "").strip()
            or str(o_fields.get("po_reference") or "").strip()
        )
        if po_field_raw:
            doc_keys = {k for n in _PO_FIELD_NUM.findall(po_field_raw) for k in [_digits_key(n)] if k}
        else:
            name_text = f"{other_label or ''} {o_fields.get('name') or ''}"
            doc_keys = {k for n in _PO_NAME_NUM.findall(name_text) for k in [_digits_key(n)] if k}
        if doc_keys:
            candidates: list[Any] = [record_label]
            for col in _PO_TARGET_COLS:
                candidates.append(r_fields.get(col))
            po_keys = {k for raw in candidates for k in [_digits_key(raw)] if k}
            if po_keys and not (doc_keys & po_keys):
                return True

    # 3. SO-targeted document/mention lead links
    if lt in SO_LEAD_LINK_TYPES:
        so_field_raw = str(o_fields.get("order_number") or "").strip()
        name_text = f"{other_label or ''} {o_fields.get('name') or ''}"
        doc_so_keys = {
            k for n in _SO_NAME_NUM.findall(name_text) for k in [_digits_key(n)] if k
        }
        if so_field_raw:
            doc_so_keys |= {
                k for n in re.findall(r"0*([0-9]{4,})", so_field_raw) for k in [_digits_key(n)] if k
            }
        if doc_so_keys:
            so_candidates = [record_label, r_fields.get("order_number")]
            tgt_so_keys = {
                k for raw in so_candidates
                for n in re.findall(r"0*([0-9]{4,})", str(raw or ""))
                for k in [_digits_key(n)] if k
            }
            if tgt_so_keys and not (doc_so_keys & tgt_so_keys):
                return True

    # 4. COA-to-ReceiptLine lot contradiction
    if lt == "CertificateOfAnalysis.for_receipt_line":
        coa_lot = _alnum_key(o_fields.get("lot"))
        sup_lot = _alnum_key(r_fields.get("supplier_lot_number"))
        if coa_lot and sup_lot and coa_lot != sup_lot:
            return True

    return False


def contradictory_lead_po_link(
    link_type: Any,
    tier: Any,
    other_label: Any,
    record_label: Any,
    record_fields: Optional[Mapping[str, Any]] = None,
    *,
    other_type: Any = None,
    other_fields: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Backwards-compatible alias for :func:`contradictory_lead_record_link`."""
    return contradictory_lead_record_link(
        link_type,
        tier,
        other_label,
        record_label,
        record_fields,
        other_type=other_type,
        other_fields=other_fields,
    )


def contradictory_lead_link_sql(link_alias: str, from_alias: str, to_alias: str) -> str:
    """PostgreSQL boolean expression matching :func:`contradictory_lead_record_link` for
    ``generic_records._link_insert`` and ``record_pages._insert``. Never matches links
    outside ``tier = 'lead'`` and preserves multi-PO documents whenever ANY stated PO
    number matches ANY PO number/alias on the target record."""
    l, f, t = link_alias, from_alias, to_alias
    po_types = ", ".join(f"'{x}'" for x in sorted(PO_LEAD_LINK_TYPES))
    so_types = ", ".join(f"'{x}'" for x in sorted(SO_LEAD_LINK_TYPES))
    sys_ext_sql = _CONTAINER_SYSTEM_EXT_SQL.replace("'", "''")
    sys_path_sql = _CONTAINER_SYSTEM_PATH_SQL.replace("'", "''")

    sys_member = (
        f"({f}.type = 'ContainerMember' AND ("
        f"lower(COALESCE(NULLIF(btrim({f}.fields->>'name'), ''), {f}.label, '')) ~ '{sys_ext_sql}' "
        f"OR lower(COALESCE({f}.fields->>'path', '')) ~ '{sys_path_sql}'"
        f"))"
    )

    po_field = (
        f"COALESCE(NULLIF(btrim({f}.fields->>'po_number'), ''), "
        f"NULLIF(btrim({f}.fields->>'po_reference'), ''))"
    )
    po_name = f"(COALESCE({f}.label, '') || ' ' || COALESCE({f}.fields->>'name', ''))"
    po_doc_nums = (
        f"(CASE WHEN {po_field} IS NOT NULL THEN "
        f"ARRAY(SELECT m[1] FROM regexp_matches({po_field}, '(?:^|[^0-9])0*([0-9]{{2,}})(?=[^0-9]|$)', 'g') m) "
        f"ELSE "
        f"ARRAY(SELECT m[1] FROM regexp_matches({po_name}, '(?i)\\m(?:PO|Purchase\\s+Order)\\s*#?\\s*(?:PO\\s*#?\\s*)?0*([0-9]{{2,}})\\M', 'g') m) "
        f"END)"
    )
    po_tgt_nums = (
        "ARRAY_REMOVE(ARRAY["
        f"substring(COALESCE({t}.label, '') FROM '(?i)(?:PO\\s*#?\\s*)?0*([0-9]{{2,}})'), "
        f"substring(COALESCE({t}.fields->>'po_number', '') FROM '(?i)(?:PO\\s*#?\\s*)?0*([0-9]{{2,}})'), "
        f"substring(COALESCE({t}.fields->>'fm_po_number', '') FROM '(?i)(?:PO\\s*#?\\s*)?0*([0-9]{{2,}})'), "
        f"substring(COALESCE({t}.fields->>'sage_po_number', '') FROM '(?i)(?:PO\\s*#?\\s*)?0*([0-9]{{2,}})'), "
        f"substring(COALESCE({t}.fields->>'supplier_po_number', '') FROM '(?i)(?:PO\\s*#?\\s*)?0*([0-9]{{2,}})'), "
        f"substring(COALESCE({t}.fields->>'bc_po_number', '') FROM '(?i)(?:PO\\s*#?\\s*)?0*([0-9]{{2,}})'), "
        f"substring(COALESCE({t}.fields->>'portal_po_number', '') FROM '(?i)(?:PO\\s*#?\\s*)?0*([0-9]{{2,}})')"
        "], NULL)"
    )
    po_mismatch = (
        f"({l}.link_type IN ({po_types}) "
        f"AND cardinality({po_doc_nums}) > 0 "
        f"AND cardinality({po_tgt_nums}) > 0 "
        f"AND NOT ({po_doc_nums} && {po_tgt_nums}))"
    )

    so_doc_nums = (
        f"(ARRAY(SELECT m[1] FROM regexp_matches({po_name}, '(?i)\\m(?:OR[#-]?|SO\\s*[#-]?\\s*)0*([0-9]{{4,}})\\M', 'g') m) "
        f"|| ARRAY(SELECT m[1] FROM regexp_matches(COALESCE({f}.fields->>'order_number', ''), '0*([0-9]{{4,}})', 'g') m))"
    )
    so_tgt_nums = (
        "ARRAY_REMOVE(ARRAY["
        f"substring(COALESCE({t}.fields->>'order_number', '') FROM '(?i)0*([0-9]{{4,}})'), "
        f"substring(COALESCE({t}.label, '') FROM '(?i)0*([0-9]{{4,}})')"
        "], NULL)"
    )
    so_mismatch = (
        f"({l}.link_type IN ({so_types}) "
        f"AND cardinality({so_doc_nums}) > 0 "
        f"AND cardinality({so_tgt_nums}) > 0 "
        f"AND NOT ({so_doc_nums} && {so_tgt_nums}))"
    )

    coa_lot_mismatch = (
        f"({l}.link_type = 'CertificateOfAnalysis.for_receipt_line' "
        f"AND NULLIF(regexp_replace(COALESCE({f}.fields->>'lot', ''), '[^a-zA-Z0-9]', '', 'g'), '') IS NOT NULL "
        f"AND NULLIF(regexp_replace(COALESCE({t}.fields->>'supplier_lot_number', ''), '[^a-zA-Z0-9]', '', 'g'), '') IS NOT NULL "
        f"AND lower(regexp_replace({f}.fields->>'lot', '[^a-zA-Z0-9]', '', 'g')) "
        f"<> lower(regexp_replace({t}.fields->>'supplier_lot_number', '[^a-zA-Z0-9]', '', 'g')))"
    )

    return f"({l}.tier = 'lead' AND ({sys_member} OR {po_mismatch} OR {so_mismatch} OR {coa_lot_mismatch}))"


def _digits_key(raw: Any) -> Optional[str]:
    digits = re.sub(r"\D", "", str(raw or ""))
    return (digits.lstrip("0") or "0") if digits else None


def _filename_contradicts_root(root: "Root", doc: "Doc") -> Optional[str]:
    """When a document's own filename explicitly names a different purchase order or sales
    order number than ``root``, a text-mention ``lead`` link must never promote it to
    confirmed evidence (e.g. ``PO #PO30005587.PDF`` mentioning ``PO223``)."""
    if not doc.name or root.kind not in ("purchase_order", "sales_order"):
        return None
    base = posixpath.basename(str(doc.name))
    stem = base.rsplit(".", 1)[0] if "." in base.strip(".") else base
    if root.kind == "purchase_order":
        found = list(dict.fromkeys(_PO_NAME_NUM.findall(stem)))
        if not found:
            return None
        root_keys = {k for col in ("supplier_po_number", "po_number")
                     for k in [_digits_key(root.row.get(col))] if k}
        if not root_keys:
            return None
        if any(_digits_key(n) in root_keys for n in found):
            return None
        return f"filename names a different purchase order ({', '.join(found[:3])})"
    found = list(dict.fromkeys(_SO_NAME_NUM.findall(stem)))
    if not found:
        return None
    root_keys = {k for k in [_digits_key(root.row.get("order_number"))] if k}
    if not root_keys:
        return None
    if any(_digits_key(n) in root_keys for n in found):
        return None
    return f"filename names a different sales order ({', '.join(found[:3])})"


def folder_kind(counts: Mapping[str, int]) -> Optional[str]:
    """The folder's kind: the commonest kind of its own files (None on a tie or none)."""
    ranked = Counter(counts).most_common(2)
    if not ranked or (len(ranked) == 2 and ranked[0][1] == ranked[1][1]):
        return None
    return ranked[0][0]


@dataclass
class Root:
    """The record: its object ids (its settled twins too), its business row's kind,
    counterparty parties, life window and numbers."""
    oids: frozenset
    kind: Optional[str] = None
    row: Mapping[str, Any] = field(default_factory=dict)
    parties: frozenset = frozenset()
    counterparty: Optional[str] = None
    start: Optional[date] = None
    end: Optional[date] = None

    def within(self, day: Optional[date]) -> Optional[bool]:
        if day is None or self.start is None or self.end is None:
            return None
        return (self.start - timedelta(days=START_SLACK_DAYS) <= day
                <= self.end + timedelta(days=END_SLACK_DAYS))


@dataclass
class Doc:
    handle: str
    oid: Optional[str] = None
    kind: str = "document"          # email | attachment | file
    day: Optional[date] = None
    parties: frozenset = frozenset()
    message: Optional[str] = None   # an attachment's message object id
    name: Optional[str] = None
    folder: Optional[str] = None    # (drive, folder) said as one string
    system_mail: bool = False       # sent by the mail system or an app (``mail_senders``)
    found: bool = True
    sender: Optional[str] = None    # a mail's (an attachment's message's) sender


@dataclass(frozen=True)
class Link:
    tier: str
    numbers: tuple[str, ...] = ()   # the numbers a mention cites
    own: bool = True                # the document's own link (False: its message's)


@dataclass(frozen=True)
class Verdict:
    shown: str          # evidence | possible | left_out
    basis: str          # plain words: why
    tier: Optional[str] = None
    system_mail: bool = False   # never shown as a person's message

    def as_dict(self) -> dict[str, Any]:
        return {"shown": self.shown, "basis": self.basis, "tier": self.tier,
                "system_mail": self.system_mail}


def judge(root: Root, doc: Doc, links: Sequence[Link], *, system: bool,
          several: Mapping[str, Optional[bool]], layout: Optional[str] = None) -> Verdict:
    """The verdict on one document (module doc). ``links``: its links to the record (an
    attachment's own and its message's); ``system``: a system file; ``several``: per number
    cited, whether more than one record holds it; ``layout``: why a mail attachment is a
    picture of its mail's layout (``operating.mail_layout``: the model's reading of an inline
    picture whose bytes recur), never a document of the record."""
    if layout:
        return Verdict(LEFT_OUT, layout)
    if not doc.found:
        return Verdict(POSSIBLE, "its facts could not be read, so it is not shown as this "
                       "record's")
    if system:
        return Verdict(LEFT_OUT, "a system file (code, configuration, a log or app output), "
                       "not business evidence")
    got = _verdict(root, doc, links, several)
    return Verdict(got.shown, got.basis, got.tier, doc.system_mail) if doc.system_mail else got


def _verdict(root: Root, doc: Doc, links: Sequence[Link],
             several: Mapping[str, Optional[bool]]) -> Verdict:
    if doc.kind == "attachment" and links and not any(ln.own for ln in links):
        # reached only through the mail it came in, and its own file name names another
        # order: a file in the same email, never this record's (PO4344 listed a Sidia
        # "Commerical invoice PO-00212.pdf" sent beside its own documents)
        conflict = _filename_contradicts_root(root, doc)
        if conflict is not None:
            return Verdict(POSSIBLE, f"in the same email; its {conflict}",
                           next((t for t in ("verified", "reviewed", "corroborated")
                                 if t in {ln.tier for ln in links}), links[0].tier))
    tiers = [ln.tier for ln in links]
    best = next((t for t in ("verified", "reviewed", "corroborated") if t in tiers), None)
    if best is not None:
        return Verdict(EVIDENCE, "linked by the systems' own records", best)
    if not tiers or all(t == "contradicted" for t in tiers):
        return Verdict(POSSIBLE, "no link to this record of its own", None)
    tier = tiers[0]
    conflict = _filename_contradicts_root(root, doc)
    if conflict is not None:
        return Verdict(POSSIBLE, conflict, tier)
    if root.parties and doc.parties & root.parties:
        return Verdict(EVIDENCE, "cites this record's number and is from or to its "
                       "counterparty", tier)
    if (
        root.counterparty
        and doc.folder
        and not _is_unnumbered_receipt_name(doc.name)
        and _fold(root.counterparty) in {_fold(part) for part in doc.folder.split("/")}
    ):
        return Verdict(EVIDENCE, "cites this record's number and is filed under its "
                       "counterparty's name", tier)
    cited = sorted({n for ln in links for n in ln.numbers})
    inside = root.within(doc.day)
    # True: several records hold it; None: none found (unknown); either never confirms
    shared = [n for n in cited if several.get(n) is not False]
    substantial = any(len(re.sub(r"\D", "", n)) >= 3 for n in cited)
    if cited and inside and not shared and substantial and doc.kind != "file":
        return Verdict(EVIDENCE, f"cites {', '.join(cited)}, which no other record holds, "
                       "within this record's dates", tier)
    if any(several.get(n) for n in shared):
        why = f"cites {', '.join(shared)}, a number more than one record holds"
    elif shared:
        why = f"cites {', '.join(shared)}, a number no record here is known by"
    elif doc.kind == "file":
        why = ("a file that only cites the number; neither its folder nor its links name "
               "the counterparty")
    elif cited and not substantial:
        why = f"cites {', '.join(cited)}, a short number without counterparty confirmation"
    elif inside is False:
        why = "dated outside this record's life"
    elif cited:
        why = "only cites the number; no date or counterparty confirms it"
    else:
        why = "only mentions this record; no counterparty, date or number confirms it"
    return Verdict(POSSIBLE, why, tier)


# ---- reading the facts ------------------------------------------------------------------------

def _fold(text: str) -> str:
    return " ".join(str(text).lower().split())


def _day(raw: Any) -> Optional[date]:
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc).date() if raw.tzinfo else raw.date()
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw)[:10]) if raw not in (None, "") else None
    except ValueError:
        return None


def _numbers(reason: Any) -> tuple[str, ...]:
    """The numbers an identifier-mention link cites (its reason's ``normalized``)."""
    try:
        items = json.loads(reason) if isinstance(reason, str) else reason
    except ValueError:
        return ()
    out = []
    for item in items if isinstance(items, list) else ():
        if isinstance(item, Mapping) and item.get("feature") == "identifier_mention" \
                and isinstance(item.get("normalized"), str):
            out.append(item["normalized"])
    return tuple(dict.fromkeys(out))


ROOT_SQL = ("SELECT handle, object_ids FROM biz.lineage WHERE object_ids @> "
            "ARRAY[%(oid)s]::text[] AND view = %(view)s ORDER BY handle LIMIT 1")
TWINS_SQL = ("SELECT from_object, to_object FROM ontology.link_rows WHERE superseded_at IS NULL "
             "AND tier = ANY(%(firm)s) AND (from_object = %(oid)s OR to_object = %(oid)s) "
             "AND (link_type LIKE '%%.same_record_as' OR link_type LIKE '%%.bc_posted_as')")
DOCS_SQL = (
    "SELECT 'email', e.handle, e.object_ids[1], coalesce(e.sent_at, e.received_at), "
    "e.suppliers || e.customers, NULL::text, e.sender, NULL::text, NULL::text "
    "FROM biz.emails e WHERE e.handle = ANY(%(h)s) "
    "UNION ALL SELECT 'attachment', a.handle, a.object_ids[1], coalesce(m.sent_at, "
    "m.received_at), coalesce(m.suppliers, '{}') || coalesce(m.customers, '{}') || "
    "coalesce(a.suppliers, '{}') || coalesce(a.customers, '{}'), m.object_ids[1], m.sender, "
    "a.name, NULL::text FROM biz.attachments a LEFT JOIN biz.emails m "
    "ON m.handle = split_part(a.handle, '#attachment=', 1) WHERE a.handle = ANY(%(h)s) "
    "UNION ALL SELECT 'file', s.handle, s.object_ids[1], s.modified_at, s.suppliers || "
    "s.customers, NULL::text, NULL::text, s.name, "
    "split_part(s.handle, '/', 3) || ':' || s.path FROM biz.sharepoint_files s "
    "WHERE s.handle = ANY(%(h)s)")
LINKS_SQL = ("SELECT from_object, tier, reason FROM ontology.links WHERE from_object = ANY(%(d)s) "
             "AND to_object = ANY(%(r)s) AND superseded_at IS NULL")
# one party's handles in every system (the views' own crosswalk of a customer or supplier)
PARTIES_SQL = ("SELECT handle, party_handles FROM biz.suppliers WHERE handle = ANY(%(h)s) "
               "UNION ALL SELECT handle, party_handles FROM biz.customers "
               "WHERE handle = ANY(%(h)s)")
DOMAINS_SQL = ("SELECT DISTINCT lower(split_part(email, '@', 2)) FROM biz.staff "
               "WHERE email LIKE '%%@%%'")
SENT_BY_SQL = ("SELECT DISTINCT from_object FROM ontology.link_rows WHERE from_object = "
               "ANY(%(m)s) AND link_type = 'Email.sent_by_person' AND superseded_at IS NULL "
               "AND tier <> 'contradicted'")
# the kinds of the files directly in each folder (``s.path`` = folder || '/' || name)
FOLDER_SQL = (
    "SELECT d.key, s.name FROM unnest(%(keys)s::text[], %(drives)s::text[], %(pats)s::text[], "
    "%(dirs)s::text[]) d(key, drive, pat, dir) JOIN biz.sharepoint_files s ON s.path LIKE "
    "d.pat ESCAPE '\\' AND split_part(s.handle, '/', 3) = d.drive AND "
    "s.path = d.dir || '/' || s.name")


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"


def read_root(pg: Any, oid: str, today: date) -> Root:
    """The record ``oid``: its business row (``biz.lineage``), its members and settled
    twins, its counterparty's parties and its life."""
    oids = {oid}
    for a, b in pg.execute(TWINS_SQL, {"oid": oid, "firm": sorted(TRUSTED)}).fetchall():
        oids |= {a, b}
    kind = ri.kind_of(oid)
    got = pg.execute(ROOT_SQL, {"oid": oid, "view": ri.KINDS[kind].view}).fetchone() \
        if kind is not None else None
    if got is None:
        return Root(frozenset(oids))
    handle, members = got
    oids |= set(members or ())
    spec = ri.KINDS[kind]
    cur = pg.execute(f"SELECT * FROM biz.{spec.view} WHERE handle = %(h)s", {"h": handle})
    values = cur.fetchone()
    row = dict(zip([c.name for c in cur.description], values)) if values else {}
    parties: set[str] = set()
    cp_handle = row.get(spec.counterparty_handle) if spec.counterparty_handle else None
    if cp_handle:
        parties = {cp_handle} | {h for _h, hs in pg.execute(
            PARTIES_SQL, {"h": [cp_handle]}).fetchall() for h in hs or ()}
    days = [d for d in (_day(row.get(c)) for c in spec.dates) if d is not None]
    still_open = spec.status and str(row.get(spec.status) or "").lower() in spec.open_status
    end = max(days + ([today] if still_open else [])) if days else None
    return Root(frozenset(oids), kind, row, frozenset(parties),
                str(row.get(spec.counterparty) or "") or None if spec.counterparty else None,
                min(days) if days else None, end)


def read_docs(pg: Any, handles: Sequence[str]) -> dict[str, Doc]:
    out: dict[str, Doc] = {}
    rows = pg.execute(DOCS_SQL, {"h": list(handles)}).fetchall()
    for kind, handle, oid, at, cps, message, sender, name, place in rows:
        parties = set(cps or ())
        folder = place.rsplit("/", 1)[0] if place and "/" in place else None
        out[handle] = Doc(handle, oid, kind, _day(at), frozenset(parties), message, name,
                          folder, sender=sender)
    for h in handles:
        out.setdefault(h, Doc(h, found=False))
    return out


def mail_senders(pg: Any, docs: Iterable[Doc]) -> None:
    """Mark each mail (and each attachment, by its message) the mail system or an app sent:
    a sender in our own domains whom no ``Email.sent_by_person`` link binds to a person."""
    mail = [d for d in docs if d.kind in ("email", "attachment") and d.sender]
    if not mail:
        return
    ours = {r[0] for r in pg.execute(DOMAINS_SQL).fetchall() if r[0]}
    inside = [d for d in mail if str(d.sender).lower().rsplit("@", 1)[-1] in ours]
    msgs = sorted({m for d in inside for m in [d.oid if d.kind == "email" else d.message] if m})
    people = {r[0] for r in pg.execute(SENT_BY_SQL, {"m": msgs}).fetchall()} if msgs else set()
    for d in inside:
        message = d.oid if d.kind == "email" else d.message
        d.system_mail = message is not None and message not in people


def system_files(pg: Any, docs: Iterable[Doc]) -> set[str]:
    """The handles of the docs that are system or non-business files (module doc)."""
    files = [d for d in docs if d.kind in ("file", "attachment")]
    out: set[str] = set()
    for d in files:
        full_path = f"{d.folder.partition(':')[2]}/{d.name or ''}" if d.folder else None
        if is_system_artifact(d.name, full_path) or is_non_business_artifact(d.name, full_path):
            out.add(d.handle)
    folders = sorted({d.folder for d in files if d.kind == "file" and d.folder
                      and d.handle not in out})
    if folders:
        keys, drives, pats, dirs = [], [], [], []
        for key in folders:
            drive, _, path = key.partition(":")
            keys.append(key), drives.append(drive), pats.append(_like(path)), dirs.append(path)
        counts: dict[str, Counter] = {k: Counter() for k in keys}
        for key, name in pg.execute(FOLDER_SQL, {"keys": keys, "drives": drives, "pats": pats,
                                                 "dirs": dirs}).fetchall():
            counts[key][file_kind(name)] += 1
        system = {k for k, c in counts.items() if folder_kind(c) in SYSTEM_KINDS}
        out |= {d.handle for d in files if d.folder in system}
    return out


def layout_pictures(pg: Any, handles: Sequence[str]) -> dict[str, str]:
    """``{handle: why}`` for the mail attachments among ``handles`` that are pictures of their
    mail's layout (a signature logo, a social icon: ``operating.mail_layout``, the model's
    reading of an inline picture whose bytes recur, never a name)."""
    from operating import mail_layout
    return {h: mail_layout.basis_words(row)
            for h, row in mail_layout.layout_of(pg, handles).items()}


_CORE_ROW_VIEWS: tuple[str, ...] = tuple(sorted({s.view for s in ri.KINDS.values()}))
_OTHER_ROW_VIEWS: tuple[str, ...] = (
    "assembly_orders",
    "freight_bills",
    "quotes",
    "receipt_lines",
    "receipts",
    "receivable_documents",
    "records",
    "shipments",
    "staff",
    "stock",
)
# a row handle names its row at any data version (``record_handles``: a saved link or a link
# read before a reload still finds the row), by the (view, handle) key's range
ROW_ROOT_SQL = (
    "SELECT view, object_ids FROM biz.lineage "
    "WHERE view = ANY(%(views)s) AND "
    + same_record_sql("handle", record_key_sql("%(h)s::text")) + " ORDER BY view"
)
ROW_ROOT_OID_SQL = (
    "SELECT view, object_ids FROM biz.lineage "
    "WHERE view = ANY(%(views)s) AND object_ids @> ARRAY[%(h)s]::text[] ORDER BY view"
)


def _pick_root_member(rows: Sequence[tuple[Any, Any]]) -> Optional[str]:
    for view, members in rows:
        spec = next((s for s in ri.KINDS.values() if s.view == view), None)
        if spec is not None:
            own = next((o for o in members or () if o.split(":", 1)[0] in spec.types), None)
            if own is not None:
                return own
    return next((m for _v, members in rows for m in members or ()), None)


def root_of_row(pg: Any, handle: str) -> Optional[str]:
    """The record a business row (its view handle or object id) was read into: of a core
    view, its own type's member (the row's PO, not a line); of another view, its first
    record. None: no row by that handle or object id.

    Always scopes ``biz.lineage`` by ``view = ANY(...)`` so handle lookups hit the
    ``(view, handle)`` primary key instead of scanning the 4 GB index, and falls back to
    the ``lineage_object_ids`` GIN index when ``handle`` is an ``object_id``."""
    if not handle:
        return None
    if "://" in handle:
        rows = pg.execute(ROW_ROOT_SQL, {"h": handle, "views": list(_CORE_ROW_VIEWS)}).fetchall()
        if not rows:
            rows = pg.execute(
                ROW_ROOT_SQL, {"h": handle, "views": list(_OTHER_ROW_VIEWS)}
            ).fetchall()
        if not rows:
            rows = pg.execute(
                ROW_ROOT_OID_SQL, {"h": handle, "views": list(_CORE_ROW_VIEWS)}
            ).fetchall()
        return _pick_root_member(rows)
    rows = pg.execute(
        ROW_ROOT_OID_SQL, {"h": handle, "views": list(_CORE_ROW_VIEWS)}
    ).fetchall()
    if not rows:
        rows = pg.execute(
            ROW_ROOT_OID_SQL, {"h": handle, "views": list(_OTHER_ROW_VIEWS)}
        ).fetchall()
    if not rows:
        rows = pg.execute(
            ROW_ROOT_SQL, {"h": handle, "views": list(_CORE_ROW_VIEWS)}
        ).fetchall()
    return _pick_root_member(rows)


def assess(pg: Any, root_oid: str, docs: Sequence[Mapping[str, Any]], *,
           today: Optional[date] = None) -> dict[str, Verdict]:
    """``{citation: Verdict}`` for the documents ``plx.documents`` listed around
    ``root_oid`` (each with its ``citation`` and, when known, ``_object``)."""
    today = today or datetime.now(timezone.utc).date()
    handles = [str(d["citation"]) for d in docs if isinstance(d.get("citation"), str)]
    if not handles:
        return {}
    root = read_root(pg, root_oid, today)
    facts = read_docs(pg, handles)
    for d in docs:   # the tool's own object id where the handle's row was not found
        fact = facts.get(str(d.get("citation")))
        if fact is not None and fact.oid is None and isinstance(d.get("_object"), str):
            fact.oid = d["_object"]
    mail_senders(pg, facts.values())
    system = system_files(pg, facts.values())
    layout = layout_pictures(pg, handles)
    ids = sorted({x for f in facts.values() for x in (f.oid, f.message) if x})
    links: dict[str, list[Link]] = {}
    if ids:
        for frm, tier, reason in pg.execute(LINKS_SQL, {"d": ids, "r": sorted(root.oids)}
                                            ).fetchall():
            links.setdefault(frm, []).append(Link(tier, _numbers(reason)))
    several: dict[str, Optional[bool]] = {}
    if root.kind is not None:
        for n in sorted({n for ls in links.values() for ln in ls for n in ln.numbers}):
            # no holder found (a number spelled unlike any view's) is unknown: never "held
            # by this record alone", so the date rule cannot pass on it
            held = ri.holders(pg, root.kind, n)
            several[n] = None if not held else ri.shared(held)
    out = {}
    for h, fact in facts.items():
        mine = [*links.get(fact.oid or "", ()),
                *(Link(ln.tier, ln.numbers, own=False) for ln in links.get(fact.message or "", ()))]
        out[h] = judge(root, fact, mine, system=h in system, several=several,
                       layout=layout.get(h))
    # a message reached through its attachment (no link of its own) is as its attachment is:
    # the mail that carried this record's evidence
    carried = {facts[h].message: (h, v) for h, v in out.items()
               if facts[h].kind == "attachment" and v.shown == EVIDENCE and facts[h].message}
    for h, fact in facts.items():
        got = carried.get(fact.oid) if fact.kind == "email" else None
        if got is not None and out[h].shown == POSSIBLE and out[h].tier is None:
            out[h] = Verdict(EVIDENCE, "carries an attachment that is this record's evidence",
                             got[1].tier, fact.system_mail)
    return out
