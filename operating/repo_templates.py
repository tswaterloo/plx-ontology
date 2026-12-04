"""Repo-pinned structured quote, costing, and purchasing templates.

Loads versioned templates from ``templates/petra/`` alongside mined ``doc-style``
templates so Ask and Assist can discover authoritative blueprints and render
genuinely formatted multi-tab ``.xlsx`` workbooks (with live Excel formulas,
dual USD/CAD columns, explicit FX cell references, and frozen headers) or
structured Markdown drafts.

All ``.xlsx`` workbooks are generated directly as standards-compliant OpenXML
(ECMA-376 SpreadsheetML) using the Python standard library alone, producing
deterministic bytes readable by Excel, LibreOffice, ``openpyxl``, and
``operating.doc_read``.

Evidence label: ``isolated-fixture`` (``operating/tests/test_purchasing_loop_and_currency.py``).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import io
import json
from pathlib import Path
import re
from typing import Any, Mapping, Optional, Sequence
from xml.sax.saxutils import escape
import zipfile

from operating.currency_audit import (
    format_currency_audit_badge,
    normalize_iso_date,
    quantize_money,
    resolve_erp_functional_currency,
    to_decimal,
)

REPO_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates" / "petra"
_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")

# Style indices matching _XLSX_STYLES below.
_S_BODY = 0
_S_BOLD = 1
_S_NOTE = 2
_S_BANNER = 3
_S_HEADER = 4
_S_USD = 5
_S_CAD = 6
_S_PCT = 7
_S_INT = 8
_S_FX = 9
_S_DEC4 = 10
_S_DATE = 11
_S_TOT_LBL = 12
_S_TOT_USD = 13
_S_TOT_CAD = 14
_S_TOT_PCT = 15
_S_TOT_INT = 16
_S_SUBHEAD = 17

_XLSX_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="6">'
    '<numFmt numFmtId="164" formatCode="&quot;$&quot;#,##0.00;\\-&quot;$&quot;#,##0.00"/>'
    '<numFmt numFmtId="165" formatCode="&quot;CA$&quot;#,##0.00;\\-&quot;CA$&quot;#,##0.00"/>'
    '<numFmt numFmtId="166" formatCode="0.0%"/>'
    '<numFmt numFmtId="167" formatCode="0.0000"/>'
    '<numFmt numFmtId="168" formatCode="#,##0.0000"/>'
    '<numFmt numFmtId="169" formatCode="yyyy-mm-dd"/>'
    '</numFmts>'
    '<fonts count="5">'
    '<font><sz val="10.5"/><color rgb="FF1F2937"/><name val="Calibri"/></font>'
    '<font><b/><sz val="10.5"/><color rgb="FF0F172A"/><name val="Calibri"/></font>'
    '<font><i/><sz val="9.5"/><color rgb="FF64748B"/><name val="Calibri"/></font>'
    '<font><b/><sz val="13"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><color rgb="FF1E293B"/><name val="Calibri"/></font>'
    '</fonts>'
    '<fills count="6">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FF1E293B"/><bgColor indexed="64"/></patternFill></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFE2E8F0"/><bgColor indexed="64"/></patternFill></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFEFF6FF"/><bgColor indexed="64"/></patternFill></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFF1F5F9"/><bgColor indexed="64"/></patternFill></fill>'
    '</fills>'
    '<borders count="4">'
    '<border><left/><right/><top/><bottom/><diagonal/></border>'
    '<border><left/><right/><top/><bottom style="thin"><color rgb="FFE2E8F0"/></bottom><diagonal/></border>'
    '<border><left/><right/><top style="thin"><color rgb="FFCBD5E1"/></top>'
    '<bottom style="medium"><color rgb="FF64748B"/></bottom><diagonal/></border>'
    '<border><left/><right/><top style="thin"><color rgb="FF94A3B8"/></top>'
    '<bottom style="double"><color rgb="FF334155"/></bottom><diagonal/></border>'
    '</borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="18">'
    # 0: body text
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="left" vertical="center"/></xf>'
    # 1: bold label
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="left" vertical="center"/></xf>'
    # 2: muted italic note
    '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1">'
    '<alignment horizontal="left" vertical="center" wrapText="1"/></xf>'
    # 3: banner title
    '<xf numFmtId="0" fontId="3" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1">'
    '<alignment horizontal="left" vertical="center"/></xf>'
    # 4: table header
    '<xf numFmtId="0" fontId="1" fillId="3" borderId="2" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="center" vertical="center" wrapText="1"/></xf>'
    # 5: USD money
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 6: CAD money
    '<xf numFmtId="165" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 7: percent
    '<xf numFmtId="166" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 8: integer
    '<xf numFmtId="3" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 9: FX rate highlight
    '<xf numFmtId="167" fontId="1" fillId="4" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 10: decimal 4-place
    '<xf numFmtId="168" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 11: ISO date
    '<xf numFmtId="169" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="left" vertical="center"/></xf>'
    # 12: total label
    '<xf numFmtId="0" fontId="1" fillId="5" borderId="3" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="left" vertical="center"/></xf>'
    # 13: total USD
    '<xf numFmtId="164" fontId="1" fillId="5" borderId="3" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 14: total CAD
    '<xf numFmtId="165" fontId="1" fillId="5" borderId="3" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 15: total percent
    '<xf numFmtId="166" fontId="1" fillId="5" borderId="3" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 16: total integer
    '<xf numFmtId="3" fontId="1" fillId="5" borderId="3" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="right" vertical="center"/></xf>'
    # 17: section subheader
    '<xf numFmtId="0" fontId="4" fillId="0" borderId="2" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="left" vertical="center"/></xf>'
    '</cellXfs></styleSheet>'
)


class TemplateNotFoundError(KeyError):
    """Raised when a requested repo template id does not exist."""


@dataclass(frozen=True)
class _Cell:
    col: int
    style: int
    kind: str  # str | num | formula
    value: Any
    formula: Optional[str] = None


def _col_letter(col_idx: int) -> str:
    if col_idx < 1:
        raise ValueError(f"Column index must be >= 1, got {col_idx}")
    letters: list[str] = []
    n = col_idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def _cell_ref(col_idx: int, row_idx: int) -> str:
    return f"{_col_letter(col_idx)}{row_idx}"


def _clean_xml_text(raw: Any) -> str:
    text = str(raw if raw is not None else "")
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", text)


def _render_cell_xml(row_idx: int, cell: _Cell) -> str:
    ref = _cell_ref(cell.col, row_idx)
    if cell.kind == "formula":
        formula_xml = escape(str(cell.formula or "").lstrip("="))
        val_xml = f"<v>{escape(str(cell.value))}</v>" if cell.value is not None else ""
        return f'<c r="{ref}" s="{cell.style}"><f>{formula_xml}</f>{val_xml}</c>'
    if cell.kind == "num":
        return f'<c r="{ref}" s="{cell.style}"><v>{escape(str(cell.value))}</v></c>'
    txt = _clean_xml_text(cell.value)
    preserve = ' xml:space="preserve"' if (txt.startswith(" ") or txt.endswith(" ")) else ""
    return f'<c r="{ref}" s="{cell.style}" t="inlineStr"><is><t{preserve}>{escape(txt)}</t></is></c>'


def _build_sheet_xml(
    rows: Mapping[int, Sequence[_Cell]],
    *,
    col_widths: Sequence[float],
    freeze_rows: int = 0,
    selected: bool = False,
) -> str:
    if freeze_rows > 0:
        pane = (
            f'<pane ySplit="{freeze_rows}" topLeftCell="A{freeze_rows + 1}" '
            'activePane="bottomLeft" state="frozen"/>'
        )
    else:
        pane = ""
    tab_sel = "1" if selected else "0"
    sheet_views = f'<sheetViews><sheetView tabSelected="{tab_sel}" workbookViewId="0">{pane}</sheetView></sheetViews>'

    cols_xml = ""
    if col_widths:
        col_parts = [
            f'<col min="{i}" max="{i}" width="{w:.1f}" customWidth="1"/>'
            for i, w in enumerate(col_widths, start=1)
        ]
        cols_xml = "<cols>" + "".join(col_parts) + "</cols>"

    row_parts: list[str] = []
    for row_idx in sorted(rows):
        cells = sorted(rows[row_idx], key=lambda c: c.col)
        height_attr = ""
        if any(c.style == _S_BANNER for c in cells):
            height_attr = ' ht="28" customHeight="1"'
        elif any(c.style == _S_HEADER for c in cells):
            height_attr = ' ht="26" customHeight="1"'
        cell_xml = "".join(_render_cell_xml(row_idx, c) for c in cells)
        row_parts.append(f'<row r="{row_idx}"{height_attr}>{cell_xml}</row>')

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"{sheet_views}"
        '<sheetFormatPr defaultRowHeight="20"/>'
        f"{cols_xml}"
        f"<sheetData>{''.join(row_parts)}</sheetData>"
        "</worksheet>"
    )


def _pack_xlsx(sheets: Sequence[tuple[str, str]]) -> bytes:
    content_types_sheets = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(sheets) + 1)
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        f"{content_types_sheets}"
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    attr_esc = {'"': "&quot;"}
    wb_sheets = "".join(
        f'<sheet name="{escape(name, attr_esc)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (name, _xml) in enumerate(sheets, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets}</sheets>"
        "</workbook>"
    )
    wb_rels_items = "".join(
        f'<Relationship Id="rId{i}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheets) + 1)
    )
    style_rid = len(sheets) + 1
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{wb_rels_items}"
        f'<Relationship Id="rId{style_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
        "</Relationships>"
    )

    parts: dict[str, str] = {
        "[Content_Types].xml": content_types,
        "_rels/.rels": root_rels,
        "xl/workbook.xml": workbook_xml,
        "xl/_rels/workbook.xml.rels": wb_rels,
        "xl/styles.xml": _XLSX_STYLES,
    }
    for i, (_name, xml_body) in enumerate(sheets, start=1):
        parts[f"xl/worksheets/sheet{i}.xml"] = xml_body

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for part_name, xml_text in parts.items():
            info = zipfile.ZipInfo(part_name, _FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, xml_text.encode("utf-8"))
    return buf.getvalue()


def _parse_markdown_template(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    meta: dict[str, Any] = {}
    body = raw
    if raw.startswith("---\n"):
        end_idx = raw.find("\n---\n", 4)
        if end_idx != -1:
            header_block = raw[4:end_idx]
            body = raw[end_idx + 5:]
            for line in header_block.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                key = k.strip()
                val = v.strip()
                if key == "tags":
                    meta[key] = [t.strip() for t in val.split(",") if t.strip()]
                else:
                    meta[key] = val
    template_id = str(meta.get("template_id") or path.stem)
    return {
        "template_id": template_id,
        "version": str(meta.get("version") or "1.0.0"),
        "doc_type": str(meta.get("doc_type") or "markdown"),
        "output_format": str(meta.get("output_format") or "markdown"),
        "title": str(meta.get("title") or template_id),
        "description": str(meta.get("description") or ""),
        "tags": list(meta.get("tags") or []),
        "path": str(path),
        "sha256": digest,
        "body": body,
        "placeholders": sorted(set(_PLACEHOLDER_RE.findall(body))),
    }


def _load_template_file(path: Path) -> dict[str, Any]:
    if path.suffix.lower() == ".json":
        raw = path.read_text(encoding="utf-8")
        spec = json.loads(raw)
        if not isinstance(spec, dict):
            raise ValueError(f"Template JSON must be an object: {path}")
        template_id = str(spec.get("template_id") or path.stem)
        return {
            "template_id": template_id,
            "version": str(spec.get("version") or "1.0.0"),
            "doc_type": str(spec.get("doc_type") or "quote"),
            "output_format": str(spec.get("output_format") or "xlsx"),
            "title": str(spec.get("title") or template_id),
            "description": str(spec.get("description") or ""),
            "tags": list(spec.get("tags") or []),
            "path": str(path),
            "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "spec": spec,
        }
    if path.suffix.lower() == ".md":
        return _parse_markdown_template(path)
    raise ValueError(f"Unsupported template file format: {path.suffix}")


def _load_all_templates(templates_dir: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    root = REPO_TEMPLATES_DIR if templates_dir is None else Path(templates_dir)
    if not root.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for entry in sorted(root.iterdir()):
        if not entry.is_file() or entry.suffix.lower() not in (".json", ".md"):
            continue
        loaded = _load_template_file(entry)
        out[loaded["template_id"]] = loaded
    return out


def list_repo_templates(
    doc_type: Optional[str] = None,
    query: Optional[str] = None,
    *,
    templates_dir: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """List repo-pinned templates filtered by optional ``doc_type`` and ``query``."""
    all_tpls = _load_all_templates(templates_dir)
    want_type = doc_type.strip().lower() if doc_type and doc_type.strip() else None
    terms = [t.lower() for t in (query or "").split() if t.strip()]

    results: list[dict[str, Any]] = []
    for tid in sorted(all_tpls):
        tpl = all_tpls[tid]
        if want_type and tpl["doc_type"].lower() != want_type:
            continue
        if terms:
            haystack = " ".join(
                [
                    tpl["template_id"],
                    tpl["title"],
                    tpl["description"],
                    tpl["doc_type"],
                    tpl["output_format"],
                    " ".join(tpl.get("tags") or ()),
                ]
            ).lower()
            if not all(term in haystack for term in terms):
                continue
        results.append(
            {
                "template_id": tpl["template_id"],
                "version": tpl["version"],
                "doc_type": tpl["doc_type"],
                "output_format": tpl["output_format"],
                "title": tpl["title"],
                "description": tpl["description"],
                "tags": list(tpl.get("tags") or []),
                "sha256": tpl["sha256"],
            }
        )
    return results


def get_repo_template(
    template_id: str,
    *,
    templates_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Return the full pinned template definition for ``template_id``."""
    all_tpls = _load_all_templates(templates_dir)
    key = str(template_id or "").strip()
    if key not in all_tpls:
        raise TemplateNotFoundError(f"Unknown repo template: {template_id!r}")
    return dict(all_tpls[key])


def render_markdown_template(
    template_id: str,
    variables: Mapping[str, Any],
    *,
    templates_dir: Optional[Path] = None,
) -> str:
    """Render a pinned Markdown template with explicit placeholders for missing fields."""
    tpl = get_repo_template(template_id, templates_dir=templates_dir)
    if tpl.get("output_format") != "markdown":
        raise ValueError(f"Template {template_id!r} is not a markdown template")
    body = str(tpl.get("body") or "")

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        val = variables.get(name)
        if val is None or (isinstance(val, str) and not val.strip()):
            return f"[TBD - confirm {name}]"
        return str(val)

    return _PLACEHOLDER_RE.sub(_replace, body)


def _dec_str(val: Decimal, places: int = 4) -> str:
    q = quantize_money(val, places)
    return format(q, "f")


def render_quote_workbook_bytes(
    template_id: str,
    quote_data: Mapping[str, Any],
    *,
    templates_dir: Optional[Path] = None,
) -> bytes:
    """Render a formatted multi-tab ``.xlsx`` workbook with live Excel formulas and dual USD/CAD columns.

    Tabs produced:
    1. ``Summary`` (quote metadata, ERP functional currency, dedicated FX cell ``Summary!$B$10``,
       live KPI formulas, and commercial terms)
    2. ``Tier Pricing`` (quantity tier breaks, dual USD & CAD unit cost/price/gross profit/margin %/extended revenue)
    3. ``Formula Costing`` (ingredient/packaging/labor BOM rollup in CAD & USD with ``=SUM(...)``)
    4. ``Batch & Stock`` (available lots, QC status, warehouse, and ``=SUM(...)`` total stock)
    """
    tpl = get_repo_template(template_id, templates_dir=templates_dir)
    if tpl.get("output_format") != "xlsx":
        raise ValueError(f"Template {template_id!r} does not produce an xlsx workbook")
    spec = tpl.get("spec") or {}

    # Validate FX attribution fail-closed: never fabricate an exchange rate.
    fx_rate = to_decimal(quote_data.get("fx_rate"), field_name="fx_rate")
    if fx_rate <= Decimal("0"):
        raise ValueError("fx_rate must be positive")
    fx_source = str(quote_data.get("fx_source") or "").strip()
    fx_date = normalize_iso_date(quote_data.get("fx_date"))
    if not fx_source or not fx_date:
        raise ValueError("fx_source and ISO fx_date (YYYY-MM-DD) are required for quote workbooks")

    erp_system = str(quote_data.get("erp_system") or spec.get("currency_policy", {}).get("default_erp_system") or "bc")
    func_override = quote_data.get("functional_currency")
    canon_erp, func_curr, erp_label = resolve_erp_functional_currency(erp_system, func_override)
    erp_badge = format_currency_audit_badge(canon_erp, func_curr)

    quote_number = str(quote_data.get("quote_number") or "QT-DRAFT")
    quote_date = normalize_iso_date(quote_data.get("quote_date")) or date.today().isoformat()
    customer_name = str(quote_data.get("customer_name") or "[TBD - confirm customer]")
    item_code = str(quote_data.get("item_code") or "[TBD - confirm SKU]")
    item_name = str(quote_data.get("item_name") or "[TBD - confirm item]")
    units_per_case = int(to_decimal(quote_data.get("units_per_case") or spec.get("default_units_per_case") or 4,
                                    field_name="units_per_case"))
    cases_per_pallet = int(to_decimal(quote_data.get("cases_per_pallet") or spec.get("default_cases_per_pallet") or 36,
                                      field_name="cases_per_pallet"))

    # --- 1. Formula Costing tab -----------------------------------------------------------
    raw_components = list(quote_data.get("formula_components") or [])
    if not raw_components:
        base_unit_cost = to_decimal(quote_data.get("unit_cost_cad", quote_data.get("unit_cost", "0")),
                                    field_name="unit_cost")
        pkg_cost = to_decimal(quote_data.get("packaging_cost_cad", quote_data.get("packaging_cost", "0")),
                              field_name="packaging_cost")
        base_curr = str(quote_data.get("unit_cost_currency") or "CAD").strip().upper()
        raw_components = [
            {
                "code": f"{item_code}-BULK",
                "name": f"{item_name} Bulk Formula",
                "category": "Raw Material",
                "qty_per_unit": Decimal("1"),
                "unit_rate_cad": base_unit_cost if base_curr == "CAD" else None,
                "cost_usd": base_unit_cost if base_curr == "USD" else None,
                "erp_source": f"{erp_label} ({func_curr})",
            },
            {
                "code": f"{item_code}-PKG",
                "name": "Primary Container, Cap & Fill",
                "category": "Packaging",
                "qty_per_unit": Decimal("1"),
                "unit_rate_cad": pkg_cost if base_curr == "CAD" else None,
                "cost_usd": pkg_cost if base_curr == "USD" else None,
                "erp_source": f"{erp_label} ({func_curr})",
            },
        ]

    fc_rows: dict[int, list[_Cell]] = {
        1: [_Cell(1, _S_BANNER, "str", f"Formula Costing - {item_code} ({item_name})")],
        2: [_Cell(1, _S_NOTE, "str",
                  f"Quote {quote_number} | {erp_badge} | FX: {fx_rate:.4f} CAD/USD ({fx_source} {fx_date}) via Summary!$B$10")],
        4: [
            _Cell(1, _S_HEADER, "str", "Component Code"),
            _Cell(2, _S_HEADER, "str", "Component Name"),
            _Cell(3, _S_HEADER, "str", "Category"),
            _Cell(4, _S_HEADER, "str", "Qty / Unit"),
            _Cell(5, _S_HEADER, "str", "Cost / Unit (CAD)"),
            _Cell(6, _S_HEADER, "str", "Unit Rate (CAD)"),
            _Cell(7, _S_HEADER, "str", "Cost / Unit (USD)"),
            _Cell(8, _S_HEADER, "str", "ERP Source"),
        ],
    }

    fc_start = 5
    fc_total_cad_exact = Decimal("0")
    fc_total_usd_exact = Decimal("0")
    for idx, comp in enumerate(raw_components):
        r = fc_start + idx
        c_code = str(comp.get("code") or f"COMP-{idx + 1}")
        c_name = str(comp.get("name") or "Component")
        c_cat = str(comp.get("category") or "Raw Material")
        qty = to_decimal(comp.get("qty_per_unit", "1"), field_name="qty_per_unit")
        c_erp = str(comp.get("erp_source") or f"{erp_label} ({func_curr})")

        if comp.get("unit_rate_cad") is not None:
            rate_cad = to_decimal(comp["unit_rate_cad"], field_name="unit_rate_cad")
            cost_cad = qty * rate_cad
            cost_usd = cost_cad / fx_rate
            cad_cell = _Cell(5, _S_CAD, "formula", _dec_str(cost_cad, 4), f"D{r}*F{r}")
            rate_cell = _Cell(6, _S_CAD, "num", _dec_str(rate_cad, 4))
            usd_cell = _Cell(7, _S_USD, "formula", _dec_str(cost_usd, 4), f"E{r}/Summary!$B$10")
        elif comp.get("cost_usd") is not None:
            cost_usd = to_decimal(comp["cost_usd"], field_name="cost_usd")
            cost_cad = cost_usd * fx_rate
            rate_cad = cost_cad / qty if qty > 0 else cost_cad
            cad_cell = _Cell(5, _S_CAD, "formula", _dec_str(cost_cad, 4), f"G{r}*Summary!$B$10")
            rate_cell = _Cell(6, _S_CAD, "formula", _dec_str(rate_cad, 4),
                              f"E{r}/D{r}" if qty > 0 else f"E{r}")
            usd_cell = _Cell(7, _S_USD, "num", _dec_str(cost_usd, 4))
        else:
            cost_cad = to_decimal(comp.get("cost_cad", "0"), field_name="cost_cad")
            cost_usd = cost_cad / fx_rate
            rate_cad = cost_cad / qty if qty > 0 else cost_cad
            cad_cell = _Cell(5, _S_CAD, "num", _dec_str(cost_cad, 4))
            rate_cell = _Cell(6, _S_CAD, "formula", _dec_str(rate_cad, 4),
                              f"E{r}/D{r}" if qty > 0 else f"E{r}")
            usd_cell = _Cell(7, _S_USD, "formula", _dec_str(cost_usd, 4), f"E{r}/Summary!$B$10")

        fc_total_cad_exact += cost_cad
        fc_total_usd_exact += cost_usd
        fc_rows[r] = [
            _Cell(1, _S_BODY, "str", c_code),
            _Cell(2, _S_BODY, "str", c_name),
            _Cell(3, _S_BODY, "str", c_cat),
            _Cell(4, _S_DEC4, "num", _dec_str(qty, 4)),
            cad_cell,
            rate_cell,
            usd_cell,
            _Cell(8, _S_BODY, "str", c_erp),
        ]

    fc_last = fc_start + len(raw_components) - 1
    fc_total_row = fc_last + 1
    fc_rows[fc_total_row] = [
        _Cell(1, _S_TOT_LBL, "str", "Total Formula + Packaging Cost"),
        _Cell(2, _S_TOT_LBL, "str", ""),
        _Cell(3, _S_TOT_LBL, "str", ""),
        _Cell(4, _S_TOT_LBL, "str", ""),
        _Cell(5, _S_TOT_CAD, "formula", _dec_str(fc_total_cad_exact, 4), f"SUM(E{fc_start}:E{fc_last})"),
        _Cell(6, _S_TOT_LBL, "str", ""),
        _Cell(7, _S_TOT_USD, "formula", _dec_str(fc_total_usd_exact, 4), f"SUM(G{fc_start}:G{fc_last})"),
        _Cell(8, _S_TOT_LBL, "str", erp_badge),
    ]

    # --- 2. Tier Pricing tab --------------------------------------------------------------
    raw_tiers = list(quote_data.get("tiers") or [])
    if not raw_tiers:
        # Derive default target-margin tiers when caller uses formula_cost_sheet without explicit tiers.
        default_margins = spec.get("default_margin_targets_pct") or [25.0, 30.0, 35.0, 40.0]
        default_breaks = spec.get("default_tier_breaks") or [250, 500, 1000, 2500]
        for i, margin_pct in enumerate(default_margins):
            min_qty = default_breaks[i] if i < len(default_breaks) else (default_breaks[-1] * (i + 1))
            raw_tiers.append({"min_qty": min_qty, "target_margin_pct": margin_pct})

    tp_rows: dict[int, list[_Cell]] = {
        1: [_Cell(1, _S_BANNER, "str", f"Dual-Currency Tier Pricing - {item_code} ({item_name})")],
        2: [_Cell(1, _S_NOTE, "str",
                  f"Customer: {customer_name} | Quote {quote_number} | All FX conversions reference Summary!$B$10 ({fx_rate:.4f} {fx_source} {fx_date})")],
        4: [
            _Cell(1, _S_HEADER, "str", "Min Qty"),
            _Cell(2, _S_HEADER, "str", "Units / Case"),
            _Cell(3, _S_HEADER, "str", "Unit Cost (CAD)"),
            _Cell(4, _S_HEADER, "str", "Unit Cost (USD)"),
            _Cell(5, _S_HEADER, "str", "Quote Price (USD)"),
            _Cell(6, _S_HEADER, "str", "Quote Price (CAD)"),
            _Cell(7, _S_HEADER, "str", "GP / Unit (USD)"),
            _Cell(8, _S_HEADER, "str", "GP / Unit (CAD)"),
            _Cell(9, _S_HEADER, "str", "Gross Margin %"),
            _Cell(10, _S_HEADER, "str", "GP / Case (USD)"),
            _Cell(11, _S_HEADER, "str", "GP / Case (CAD)"),
            _Cell(12, _S_HEADER, "str", "Ext. Revenue (USD)"),
            _Cell(13, _S_HEADER, "str", "Ext. Revenue (CAD)"),
        ],
    }

    tp_start = 5
    first_tier_price_usd = Decimal("0")
    first_tier_price_cad = Decimal("0")
    first_tier_margin_frac = Decimal("0")
    sum_ext_usd = Decimal("0")
    sum_ext_cad = Decimal("0")
    sum_margin_frac = Decimal("0")

    for idx, tier in enumerate(raw_tiers):
        r = tp_start + idx
        min_qty = int(to_decimal(tier.get("min_qty", 1), field_name="min_qty"))
        t_upc = int(to_decimal(tier.get("units_per_case", units_per_case), field_name="units_per_case"))

        if tier.get("cost_cad") is not None:
            t_cost_cad = to_decimal(tier["cost_cad"], field_name="tier.cost_cad")
            cost_cad_cell = _Cell(3, _S_CAD, "num", _dec_str(t_cost_cad, 4))
        else:
            t_cost_cad = fc_total_cad_exact
            cost_cad_cell = _Cell(3, _S_CAD, "formula", _dec_str(t_cost_cad, 4),
                                  f"'Formula Costing'!$E${fc_total_row}")

        t_cost_usd = t_cost_cad / fx_rate
        cost_usd_cell = _Cell(4, _S_USD, "formula", _dec_str(t_cost_usd, 4), f"C{r}/Summary!$B$10")

        if tier.get("price_usd") is not None:
            t_price_usd = to_decimal(tier["price_usd"], field_name="tier.price_usd")
            t_price_cad = t_price_usd * fx_rate
            price_usd_cell = _Cell(5, _S_USD, "num", _dec_str(t_price_usd, 4))
            price_cad_cell = _Cell(6, _S_CAD, "formula", _dec_str(t_price_cad, 4), f"E{r}*Summary!$B$10")
        elif tier.get("price_cad") is not None:
            t_price_cad = to_decimal(tier["price_cad"], field_name="tier.price_cad")
            t_price_usd = t_price_cad / fx_rate
            price_usd_cell = _Cell(5, _S_USD, "formula", _dec_str(t_price_usd, 4), f"F{r}/Summary!$B$10")
            price_cad_cell = _Cell(6, _S_CAD, "num", _dec_str(t_price_cad, 4))
        elif tier.get("target_margin_pct") is not None:
            m_pct = to_decimal(tier["target_margin_pct"], field_name="target_margin_pct")
            m_frac = m_pct / Decimal("100")
            if m_frac >= Decimal("1"):
                raise ValueError("target_margin_pct must be < 100")
            t_price_usd = t_cost_usd / (Decimal("1") - m_frac)
            t_price_cad = t_price_usd * fx_rate
            price_usd_cell = _Cell(5, _S_USD, "formula", _dec_str(t_price_usd, 4),
                                   f"D{r}/(1-{_dec_str(m_frac, 4)})")
            price_cad_cell = _Cell(6, _S_CAD, "formula", _dec_str(t_price_cad, 4), f"E{r}*Summary!$B$10")
        else:
            raise ValueError(f"Tier {idx} must specify price_usd, price_cad, or target_margin_pct")

        gp_unit_usd = t_price_usd - t_cost_usd
        gp_unit_cad = t_price_cad - t_cost_cad
        margin_frac = (gp_unit_usd / t_price_usd) if t_price_usd > 0 else Decimal("0")
        gp_case_usd = gp_unit_usd * Decimal(t_upc)
        gp_case_cad = gp_unit_cad * Decimal(t_upc)
        ext_usd = Decimal(min_qty) * t_price_usd
        ext_cad = Decimal(min_qty) * t_price_cad

        if idx == 0:
            first_tier_price_usd = t_price_usd
            first_tier_price_cad = t_price_cad
            first_tier_margin_frac = margin_frac
        sum_ext_usd += ext_usd
        sum_ext_cad += ext_cad
        sum_margin_frac += margin_frac

        tp_rows[r] = [
            _Cell(1, _S_INT, "num", str(min_qty)),
            _Cell(2, _S_INT, "num", str(t_upc)),
            cost_cad_cell,
            cost_usd_cell,
            price_usd_cell,
            price_cad_cell,
            _Cell(7, _S_USD, "formula", _dec_str(gp_unit_usd, 4), f"E{r}-D{r}"),
            _Cell(8, _S_CAD, "formula", _dec_str(gp_unit_cad, 4), f"F{r}-C{r}"),
            _Cell(9, _S_PCT, "formula", _dec_str(margin_frac, 6), f"(E{r}-D{r})/E{r}"),
            _Cell(10, _S_USD, "formula", _dec_str(gp_case_usd, 4), f"G{r}*B{r}"),
            _Cell(11, _S_CAD, "formula", _dec_str(gp_case_cad, 4), f"H{r}*B{r}"),
            _Cell(12, _S_USD, "formula", _dec_str(ext_usd, 2), f"A{r}*E{r}"),
            _Cell(13, _S_CAD, "formula", _dec_str(ext_cad, 2), f"A{r}*F{r}"),
        ]

    tp_last = tp_start + len(raw_tiers) - 1
    tp_total_row = tp_last + 1
    avg_margin_frac = sum_margin_frac / Decimal(len(raw_tiers)) if raw_tiers else Decimal("0")
    tp_rows[tp_total_row] = [
        _Cell(1, _S_TOT_LBL, "str", "Totals / Average"),
        _Cell(2, _S_TOT_LBL, "str", ""),
        _Cell(3, _S_TOT_LBL, "str", ""),
        _Cell(4, _S_TOT_LBL, "str", ""),
        _Cell(5, _S_TOT_LBL, "str", ""),
        _Cell(6, _S_TOT_LBL, "str", ""),
        _Cell(7, _S_TOT_LBL, "str", ""),
        _Cell(8, _S_TOT_LBL, "str", ""),
        _Cell(9, _S_TOT_PCT, "formula", _dec_str(avg_margin_frac, 6), f"AVERAGE(I{tp_start}:I{tp_last})"),
        _Cell(10, _S_TOT_LBL, "str", ""),
        _Cell(11, _S_TOT_LBL, "str", ""),
        _Cell(12, _S_TOT_USD, "formula", _dec_str(sum_ext_usd, 2), f"SUM(L{tp_start}:L{tp_last})"),
        _Cell(13, _S_TOT_CAD, "formula", _dec_str(sum_ext_cad, 2), f"SUM(M{tp_start}:M{tp_last})"),
    ]

    # --- 3. Batch & Stock tab -------------------------------------------------------------
    raw_batches = list(quote_data.get("batches") or [])
    if not raw_batches:
        raw_batches = [
            {
                "batch_number": "[TBD - confirm in BC]",
                "item_code": item_code,
                "qc_status": "Pending Verification",
                "qty_on_hand": 0,
                "uom": str(quote_data.get("uom") or "GAL"),
                "location": "[TBD]",
                "release_date": "",
                "notes": "No stock lots passed in quote payload.",
            }
        ]

    bs_rows: dict[int, list[_Cell]] = {
        1: [_Cell(1, _S_BANNER, "str", f"Batch & Stock Snapshot - {item_code} ({item_name})")],
        2: [_Cell(1, _S_NOTE, "str", f"Quote {quote_number} | Available finished & bulk inventory lots as of {quote_date}")],
        4: [
            _Cell(1, _S_HEADER, "str", "Batch / Lot #"),
            _Cell(2, _S_HEADER, "str", "Item Code"),
            _Cell(3, _S_HEADER, "str", "QC Status"),
            _Cell(4, _S_HEADER, "str", "Qty On Hand"),
            _Cell(5, _S_HEADER, "str", "UOM"),
            _Cell(6, _S_HEADER, "str", "Warehouse / Location"),
            _Cell(7, _S_HEADER, "str", "Release / Expiry Date"),
            _Cell(8, _S_HEADER, "str", "Notes"),
        ],
    }

    bs_start = 5
    bs_total_qty = Decimal("0")
    for idx, b in enumerate(raw_batches):
        r = bs_start + idx
        b_qty = to_decimal(b.get("qty_on_hand", 0), field_name="qty_on_hand")
        bs_total_qty += b_qty
        bs_rows[r] = [
            _Cell(1, _S_BODY, "str", str(b.get("batch_number") or b.get("lot_number") or f"LOT-{idx + 1}")),
            _Cell(2, _S_BODY, "str", str(b.get("item_code") or item_code)),
            _Cell(3, _S_BODY, "str", str(b.get("qc_status") or "Released")),
            _Cell(4, _S_INT, "num", str(b_qty.quantize(Decimal("1"), rounding=ROUND_HALF_UP))),
            _Cell(5, _S_BODY, "str", str(b.get("uom") or "GAL")),
            _Cell(6, _S_BODY, "str", str(b.get("location") or "MAIN")),
            _Cell(7, _S_DATE, "str", str(b.get("release_date") or b.get("expiry_date") or "")),
            _Cell(8, _S_BODY, "str", str(b.get("notes") or "")),
        ]

    bs_last = bs_start + len(raw_batches) - 1
    bs_total_row = bs_last + 1
    bs_rows[bs_total_row] = [
        _Cell(1, _S_TOT_LBL, "str", "Total Available Stock"),
        _Cell(2, _S_TOT_LBL, "str", ""),
        _Cell(3, _S_TOT_LBL, "str", ""),
        _Cell(4, _S_TOT_INT, "formula", str(bs_total_qty.quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
              f"SUM(D{bs_start}:D{bs_last})"),
        _Cell(5, _S_TOT_LBL, "str", str(raw_batches[0].get("uom") or "GAL")),
        _Cell(6, _S_TOT_LBL, "str", ""),
        _Cell(7, _S_TOT_LBL, "str", ""),
        _Cell(8, _S_TOT_LBL, "str", ""),
    ]

    # --- 4. Summary tab -------------------------------------------------------------------
    # Dedicated FX rate cell at Summary!B10 referenced across all tabs.
    summary_rows: dict[int, list[_Cell]] = {
        1: [_Cell(1, _S_BANNER, "str", f"{tpl['title']} - {quote_number}")],
        2: [_Cell(1, _S_NOTE, "str", f"Pinned Repo Template: {tpl['template_id']} v{tpl['version']} | Dual-Currency Audited Workbook")],
        3: [_Cell(1, _S_SUBHEAD, "str", "Quote, ERP & FX Attribution")],
        4: [_Cell(1, _S_BOLD, "str", "Quote Number"), _Cell(2, _S_BODY, "str", quote_number)],
        5: [_Cell(1, _S_BOLD, "str", "Quote Date"), _Cell(2, _S_DATE, "str", quote_date)],
        6: [_Cell(1, _S_BOLD, "str", "Customer"), _Cell(2, _S_BODY, "str", customer_name)],
        7: [_Cell(1, _S_BOLD, "str", "Item Code"), _Cell(2, _S_BODY, "str", item_code)],
        8: [_Cell(1, _S_BOLD, "str", "Item Name"), _Cell(2, _S_BODY, "str", item_name)],
        9: [_Cell(1, _S_BOLD, "str", "ERP Functional Currency"), _Cell(2, _S_BODY, "str", erp_badge)],
        10: [
            _Cell(1, _S_BOLD, "str", "FX Rate (CAD per 1 USD)"),
            _Cell(2, _S_FX, "num", _dec_str(fx_rate, 4)),
            _Cell(3, _S_NOTE, "str", "Authoritative FX cell referenced across all tabs (Summary!$B$10)"),
        ],
        11: [_Cell(1, _S_BOLD, "str", "FX Source"), _Cell(2, _S_BODY, "str", fx_source)],
        12: [_Cell(1, _S_BOLD, "str", "FX Effective Date"), _Cell(2, _S_DATE, "str", fx_date)],
        13: [
            _Cell(1, _S_BOLD, "str", "Units / Case"),
            _Cell(2, _S_INT, "num", str(units_per_case)),
            _Cell(3, _S_BOLD, "str", "Cases / Pallet"),
            _Cell(4, _S_INT, "num", str(cases_per_pallet)),
        ],
        14: [_Cell(1, _S_SUBHEAD, "str", "Rolled-Up Dual-Currency Economics")],
        15: [
            _Cell(1, _S_BOLD, "str", "Rolled-Up Unit Cost (CAD)"),
            _Cell(2, _S_CAD, "formula", _dec_str(fc_total_cad_exact, 4), f"'Formula Costing'!E{fc_total_row}"),
        ],
        16: [
            _Cell(1, _S_BOLD, "str", "Rolled-Up Unit Cost (USD)"),
            _Cell(2, _S_USD, "formula", _dec_str(fc_total_usd_exact, 4), "B15/$B$10"),
        ],
        17: [
            _Cell(1, _S_BOLD, "str", "Entry Tier Quote Price (USD)"),
            _Cell(2, _S_USD, "formula", _dec_str(first_tier_price_usd, 4), "'Tier Pricing'!E5"),
        ],
        18: [
            _Cell(1, _S_BOLD, "str", "Entry Tier Quote Price (CAD)"),
            _Cell(2, _S_CAD, "formula", _dec_str(first_tier_price_cad, 4), "B17*$B$10"),
        ],
        19: [
            _Cell(1, _S_BOLD, "str", "Entry Tier Gross Margin %"),
            _Cell(2, _S_PCT, "formula", _dec_str(first_tier_margin_frac, 6), "(B17-B16)/B17"),
        ],
        20: [
            _Cell(1, _S_BOLD, "str", "Total Stock On Hand"),
            _Cell(2, _S_INT, "formula", str(bs_total_qty.quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
                  f"'Batch & Stock'!D{bs_total_row}"),
        ],
        22: [_Cell(1, _S_SUBHEAD, "str", "Commercial Terms & Audit Notes")],
    }

    terms = list(quote_data.get("terms") or spec.get("standard_terms") or [])
    for idx, term in enumerate(terms, start=1):
        summary_rows[22 + idx] = [
            _Cell(1, _S_NOTE, "str", f"{idx}. {term}"),
        ]

    # Build the 4 worksheets in order: Summary, Tier Pricing, Formula Costing, Batch & Stock.
    summary_xml = _build_sheet_xml(
        summary_rows,
        col_widths=(32.0, 26.0, 24.0, 16.0),
        freeze_rows=0,
        selected=True,
    )
    tier_xml = _build_sheet_xml(
        tp_rows,
        col_widths=(14.0, 13.0, 16.0, 16.0, 17.0, 17.0, 16.0, 16.0, 15.0, 16.0, 16.0, 19.0, 19.0),
        freeze_rows=4,
        selected=False,
    )
    formula_xml = _build_sheet_xml(
        fc_rows,
        col_widths=(18.0, 32.0, 16.0, 13.0, 18.0, 16.0, 18.0, 22.0),
        freeze_rows=4,
        selected=False,
    )
    batch_xml = _build_sheet_xml(
        bs_rows,
        col_widths=(20.0, 16.0, 18.0, 14.0, 10.0, 20.0, 20.0, 32.0),
        freeze_rows=4,
        selected=False,
    )

    return _pack_xlsx(
        [
            ("Summary", summary_xml),
            ("Tier Pricing", tier_xml),
            ("Formula Costing", formula_xml),
            ("Batch & Stock", batch_xml),
        ]
    )
