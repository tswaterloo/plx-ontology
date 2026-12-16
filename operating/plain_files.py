"""Plain files: the only files the Workbench writes itself. Nothing in them is designed
(owner 12-14: no house style anywhere; a designed file is the model's own, made in Ask with
``plx.build_file`` and Anthropic's file skills).

* **Typed tables** (``workbook``): an Excel workbook whose every sheet is its header row and
  its rows, nothing else: no fill, border, font, width, frozen pane or title row. A cell
  is typed only by the form it arrived in: a JSON number is a number (its exact digits); a
  text that is a plain decimal (``-12.50``, no sign of a currency, no thousands commas, no
  leading zero, at most 15 digits, so Excel holds it exactly) is a number; ``YYYY-MM-DD``
  is a date (Excel's own short date format, the one style a date needs to read as a date);
  anything else is the text as written. A sheet holds every row given or the workbook is
  refused (Excel's own row and column limits), never cut.
* **What the app showed, exported** (``export``): the answer's words, each table and each
  chart's rows as sheets, and a ``Sources`` sheet: per table, chart and cited figure its
  row count (a preview says "12 of 40 rows shown"), as-of, its whole statement and what the
  chart says of its numbers (``chart_notes``). Every word passes ``mask_served`` and loses
  the chat's doubt marks.
* **Assist's documents** (``document``): the drafting engine Assist runs (deferred by the
  owner, 12-09) still asks for a .docx, .xlsx, .pptx, .pdf or .csv of the text it wrote; the
  file holds that text as written in the kind's plainest form (a paragraph per line, a
  Markdown table as a table, a slide per heading, the PDF in its library's default
  styles). Used by Assist only.

Evidence: isolated-fixture (``operating/tests/test_plain_files.py``)."""
from __future__ import annotations

import csv
import datetime as dt
import io
import math
import re
import zipfile
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Optional, Sequence
from xml.sax.saxutils import escape, quoteattr

from operating.card_text import mask_served, without_doubt_marks

XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_FIXED = (2026, 1, 1, 0, 0, 0)         # fixed zip times: the same content, the same bytes
EXCEL_ROWS, EXCEL_COLUMNS, EXCEL_CELL = 1_048_576, 16_384, 32_767   # Excel's own limits
_PLAIN_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?")
_ISO_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿\ud800-\udfff]")
_BAD_SHEET = re.compile(r"[\[\]:*?/\\]+")
_SHEET_NAME = 31                       # Excel's own limit on a sheet's name
_EPOCH = dt.date(1899, 12, 30)


class Refused(ValueError):
    """The file can't be made as asked: ``code`` and the reason in words."""

    def __init__(self, code: str, words: str) -> None:
        super().__init__(words)
        self.code = code


def clean(value: Any) -> str:
    """A text as a file may hold it: no card or secret (``mask_served``), no doubt mark."""
    return without_doubt_marks(mask_served(str(value if value is not None else "")))


# ---- typed cells and the workbook ---------------------------------------------------------

@dataclass
class Sheet:
    """One sheet: its name and rows; the rows numbered in ``text`` (its header: row 0) are
    text as written, every other cell typed."""
    name: str
    rows: list[list[Any]]
    text: frozenset[int] = frozenset({0})


def column(n: int) -> str:
    """Excel's letters of the 0-based column ``n``."""
    out = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def _digits_ok(text: str) -> bool:
    return len(text.replace("-", "").replace(".", "").lstrip("0")) <= 15


def _number(value: Any) -> Optional[str]:
    """The exact digits of a number value, or None (not a number Excel holds exactly)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, Decimal):
        if not value.is_finite():
            return None
        text = format(value, "f")
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        text = repr(value)
        if "e" in text or "E" in text:
            text = format(Decimal(text), "f")
    else:
        return None
    return text if _digits_ok(text) else None


def typed(value: Any, as_text: bool = False) -> tuple[str, str]:
    """A cell's (type, value): ``n`` a number (its digits), ``d`` a date (Excel's day
    number), ``b`` true/false, ``s`` text, ``""`` empty (module doc)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return "", ""
    if not as_text:
        if isinstance(value, bool):
            return "b", "1" if value else "0"
        num = _number(value)
        if num is not None:
            return "n", num
        if isinstance(value, str):
            raw = value.strip()
            if _PLAIN_NUMBER.fullmatch(raw) and _digits_ok(raw):
                return "n", raw
            m = _ISO_DAY.fullmatch(raw)
            if m:
                try:
                    day = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                except ValueError:
                    day = None
                if day is not None and day >= dt.date(1900, 3, 1):
                    return "d", str((day - _EPOCH).days)
    text = value if isinstance(value, str) else str(value)
    return "s", text


def _cell_xml(ref: str, value: Any, as_text: bool) -> str:
    kind, v = typed(value, as_text)
    if not kind:
        return ""
    if kind == "n":
        return f'<c r="{ref}"><v>{v}</v></c>'
    if kind == "d":
        return f'<c r="{ref}" s="1"><v>{v}</v></c>'
    if kind == "b":
        return f'<c r="{ref}" t="b"><v>{v}</v></c>'
    text = _NOT_XML.sub("", v)
    if len(text) > EXCEL_CELL:
        raise Refused("cell_size", f"A cell holds {len(text):,} characters; an Excel cell "
                      f"holds at most {EXCEL_CELL:,}, so nothing was made (never cut).")
    space = ' xml:space="preserve"' if text != text.strip() else ""
    return f'<c r="{ref}" t="inlineStr"><is><t{space}>{escape(text)}</t></is></c>'


def sheet_name(raw: Any, fallback: str, used: set[str]) -> str:
    """A valid name for a sheet, unique in its workbook (Excel: 31 characters, no []:*?/\\)."""
    cleaned = re.sub(r"\s+", " ", _BAD_SHEET.sub(" ", str(raw or ""))).strip(" '")
    base = cleaned[:_SHEET_NAME].strip() or fallback   # guard-ok: Excel's own sheet name limit
    name, n = base, 2
    while name.lower() in used:
        suffix = f" ({n})"
        name = base[:_SHEET_NAME - len(suffix)].strip() + suffix   # guard-ok: Excel's limit
        n += 1
    used.add(name.lower())
    return name


def _zip(parts: Mapping[str, Any]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in parts.items():
            info = zipfile.ZipInfo(name, _FIXED)
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, body if isinstance(body, bytes) else body.encode("utf-8"))
    return out.getvalue()


def _rels(items: Sequence[tuple[str, str, str]]) -> str:
    base = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
    return (f'{XML}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships">' + "".join(
                f'<Relationship Id="{i}" Type="{base}{t}" Target="{escape(target)}"/>'
                for i, t, target in items) + "</Relationships>")


def _types(overrides: Mapping[str, str], defaults: Mapping[str, str] = {}) -> str:
    known = {"rels": "application/vnd.openxmlformats-package.relationships+xml",
             "xml": "application/xml", **defaults}
    return (f'{XML}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            + "".join(f'<Default Extension="{e}" ContentType="{t}"/>' for e, t in known.items())
            + "".join(f'<Override PartName="{p}" ContentType="{t}"/>'
                      for p, t in overrides.items()) + "</Types>")


_SML = "application/vnd.openxmlformats-officedocument.spreadsheetml."
_STYLES = (f'{XML}<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
           '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
           '<fills count="2"><fill><patternFill patternType="none"/></fill><fill>'
           '<patternFill patternType="gray125"/></fill></fills><borders count="1"><border>'
           '<left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1">'
           '<xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
           '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
           '<xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" '
           'applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" '
           'xfId="0" builtinId="0"/></cellStyles></styleSheet>')


def workbook(sheets: Sequence[Sheet]) -> bytes:
    """The workbook of ``sheets`` (module doc); ``Refused`` past one of Excel's limits."""
    if not sheets:
        raise Refused("content_size", "There is nothing to put in the workbook.")
    parts: dict[str, Any] = {}
    overrides = {"/xl/workbook.xml": _SML + "sheet.main+xml",
                 "/xl/styles.xml": _SML + "styles+xml"}
    for n, sh in enumerate(sheets, 1):
        if len(sh.rows) > EXCEL_ROWS:
            raise Refused("table_size", f"{sh.name} has {len(sh.rows):,} rows; an Excel sheet "
                          f"holds {EXCEL_ROWS:,}, so nothing was made (never cut).")
        width = max((len(r) for r in sh.rows), default=0)
        if width > EXCEL_COLUMNS:
            raise Refused("table_size", f"{sh.name} has {width:,} columns; an Excel sheet "
                          f"holds {EXCEL_COLUMNS:,}, so nothing was made (never cut).")
        body = []
        for i, row in enumerate(sh.rows):
            cells = "".join(_cell_xml(f"{column(c)}{i + 1}", v, i in sh.text)
                            for c, v in enumerate(row))
            body.append(f'<row r="{i + 1}">{cells}</row>')
        parts[f"xl/worksheets/sheet{n}.xml"] = (
            f'{XML}<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(body)}</sheetData></worksheet>')
        overrides[f"/xl/worksheets/sheet{n}.xml"] = _SML + "worksheet+xml"
    names = "".join(f'<sheet name={quoteattr(_NOT_XML.sub("", sh.name))} sheetId="{n}" '
                    f'r:id="rId{n}"/>' for n, sh in enumerate(sheets, 1))
    parts.update({
        "_rels/.rels": _rels([("rId1", "officeDocument", "xl/workbook.xml")]),
        "xl/workbook.xml": (
            f'{XML}<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{names}</sheets></workbook>"),
        "xl/_rels/workbook.xml.rels": _rels(
            [(f"rId{n}", "worksheet", f"worksheets/sheet{n}.xml")
             for n in range(1, len(sheets) + 1)]
            + [(f"rId{len(sheets) + 1}", "styles", "styles.xml")]),
        "xl/styles.xml": _STYLES})
    return _zip({"[Content_Types].xml": _types(overrides), **parts})


# ---- a chart's rows and what it says of them ----------------------------------------------

def _seq(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def check_chart(chart: Any) -> None:
    """``ValueError`` when a chart's values do not line up with its labels (its rows could
    not be written as they were drawn)."""
    if not isinstance(chart, Mapping):
        raise ValueError("each chart must be an object")
    groups = [(chart.get("labels") or [], chart.get("series") or [])]
    panels = chart.get("panels")
    if panels is not None and not _seq(panels):
        raise ValueError("chart panels must be a list")
    for p in panels or ():
        if not isinstance(p, Mapping):
            raise ValueError("each chart panel must be an object")
        groups.append((p.get("labels") or [], p.get("series") or []))
    for labels, series in groups:
        if not _seq(labels) or not _seq(series):
            raise ValueError("chart labels and series must be lists")
        for s in series:
            if not isinstance(s, Mapping) or not _seq(s.get("values") or []) \
                    or len(s.get("values") or []) != len(labels):
                raise ValueError("That chart's values do not line up with its labels.")
    xs = chart.get("xs")
    if xs is not None and (not _seq(xs) or len(xs) != len(chart.get("labels") or [])):
        raise ValueError("That chart's values do not line up with its labels.")


def _value(v: Any) -> Any:
    return v if v is None or (isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)) \
        else clean(v)


def chart_table(chart: Mapping[str, Any]) -> list[list[Any]]:
    """A drawn chart's rows as one table, its header first: a label column (with the
    panel's name first for small multiples, the x value beside it for a scatter), then a
    column per series, each value as the chart holds it."""
    check_chart(chart)
    x = clean(chart.get("x") or "")
    panels = chart.get("panels") or ()
    if panels:
        names: list[str] = []
        for p in panels:
            for s in p.get("series") or ():
                if clean(s.get("name") or "") not in names:
                    names.append(clean(s.get("name") or ""))
        facet = clean((chart.get("spec") or {}).get("facet") or "")
        rows: list[list[Any]] = [[facet, x, *names]]
        for p in panels:
            by = {clean(s.get("name") or ""): s.get("values") or [] for s in p["series"]}
            for i, label in enumerate(p.get("labels") or ()):
                rows.append([clean(p.get("title") or ""), clean(label),
                             *[_value(by[n][i]) if n in by else None for n in names]])
        return rows
    series = list(chart.get("series") or ())
    labels = list(chart.get("labels") or ())
    if chart.get("kind") == "scatter" and chart.get("xs") is not None:
        name = clean((chart.get("spec") or {}).get("label") or "")
        return [[name, x, *[clean(s.get("name") or "") for s in series]]] + [
            [clean(label), _value(chart["xs"][i]), *[_value(s["values"][i]) for s in series]]
            for i, label in enumerate(labels)]
    return [[x, *[clean(s.get("name") or "") for s in series]]] + [
        [clean(label), *[_value(s["values"][i]) for s in series]]
        for i, label in enumerate(labels)]


def _measure_line(measure: Any) -> Optional[str]:
    if not isinstance(measure, Mapping):
        return None
    name = clean(measure.get("name") or measure.get("id") or "").strip()
    if not name:
        return None
    bits = [clean(measure.get(k)).strip() for k in ("owner", "version") if measure.get(k)]
    defn = clean(measure.get("definition") or "").strip()
    return f"Measure: {name}" + (f" ({', '.join(bits)})" if bits else "") \
        + (f": {defn}" if defn else ".")


def chart_notes(chart: Mapping[str, Any]) -> list[str]:
    """What a chart says of its numbers, in words: its rows and as-of, the rows it leaves
    out, its currency, a period not over, a fitted line, its measure (no statement: the
    statement is a column of its own). ``ValueError`` for a fitted line that is not one."""
    count = chart.get("rows") or len(chart.get("labels") or ())
    lines = [f"{count} {'record' if count == 1 else 'records'}"
             + (f", as of {clean(chart['as_of'])}" if chart.get("as_of") else "") + "."]
    if chart.get("partial"):
        lines.append("The query returned only its first rows: this is of those rows.")
    if chart.get("shown") and chart.get("rows") and chart["shown"] < chart["rows"]:
        lines.append(f"The chart shows {chart['shown']} of them.")
    if chart.get("omitted"):
        lines.append(f"{chart['omitted']} more series are not drawn.")
    if chart.get("currency"):
        lines.append(f"Amounts in {clean(chart['currency'])}.")
    if chart.get("open_period"):
        lines.append(f"{clean(chart['open_period'])} is not over yet: its figures are of "
                     "part of it.")
    if chart.get("first_period"):
        lines.append(f"{clean(chart['first_period'])} is only partly inside the window: its "
                     "figures are of part of it.")
    if chart.get("skipped"):
        lines.append(f"{chart['skipped']} " + ("row has no value and is not counted."
                     if chart["skipped"] == 1 else "rows have no value and are not counted."))
    if chart.get("kind") == "waterfall":
        lines.append("Each bar starts where the one before ended.")
    if chart.get("kind") == "funnel":
        lines.append("Each percentage is of the step before.")
    trend = chart.get("trend")
    if trend is not None:
        if not isinstance(trend, Mapping) or not all(
                isinstance(trend.get(k), (int, float)) and not isinstance(trend.get(k), bool)
                for k in ("slope", "intercept", "r", "n")):
            raise ValueError("chart trend must be its slope, intercept, r and n")
        lines.append(f"Fitted line y = {trend['slope']:.4g} x + {trend['intercept']:.4g}; "
                     f"r = {trend['r']:.2f} over {trend['n']} points (how closely they move "
                     "together, not that one causes the other).")
    line = _measure_line(chart.get("measure"))
    if line:
        lines.append(line)
    return lines


# ---- what the app showed, exported ---------------------------------------------------------

def _rows_said(shown: int, total: Optional[int], truncated: bool) -> str:
    if truncated or (total is not None and shown < total):
        return (f"{shown} of {total} rows shown (preview)" if total is not None
                else f"{shown} rows shown (preview; more not shown)")
    return str(shown)


def _count(raw: Any) -> Optional[int]:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else None


def export(*, title: str = "Export", summary: str = "",
           tables: Sequence[Mapping[str, Any]] = (),
           charts: Sequence[Mapping[str, Any]] = (),
           citations: Sequence[Mapping[str, Any]] = ()) -> bytes:
    """One workbook of what the app showed (module doc); ``ValueError`` when there is
    nothing to export or a chart does not line up."""
    for c in charts:
        check_chart(c)
    tables = [t for t in tables if isinstance(t, Mapping) and (t.get("columns") or t.get("rows"))]
    cites = [c for c in citations if isinstance(c, Mapping) and (c.get("sql") or c.get("as_of"))]
    words = [clean(ln).rstrip() for ln in str(summary or "").splitlines()]
    words = [ln for ln in words if ln.strip()]
    if not words and not tables and not charts:
        raise ValueError("nothing to export: provide a chart, a table or an answer")
    used: set[str] = set()
    sheets: list[Sheet] = []
    if words:
        sheets.append(Sheet(sheet_name("Answer", "Answer", used), [[w] for w in words],
                            frozenset(range(len(words)))))
    sources: list[list[Any]] = []
    for i, t in enumerate(tables, 1):
        name = clean(t.get("title") or "").strip() or f"Table {i}"
        sh = Sheet(sheet_name(name, f"Table {i}", used),
                   [[clean(c) for c in t.get("columns") or ()]]
                   + [[_value(v) for v in r] for r in t.get("rows") or ()])
        sheets.append(sh)
        total = _count(t.get("total_rows"))
        total = _count(t.get("records")) if total is None else total
        sources.append([name, sh.name, _rows_said(len(t.get("rows") or ()), total,
                                                  bool(t.get("truncated"))),
                        clean(t.get("as_of") or ""), " ".join(clean(t.get("sql") or "").split()),
                        ""])
    for i, c in enumerate(charts, 1):
        name = clean(c.get("title") or "").strip() or f"Chart {i}"
        sh = Sheet(sheet_name(name, f"Chart {i}", used), chart_table(c))
        sheets.append(sh)
        sources.append([name, sh.name, str(len(sh.rows) - 1), clean(c.get("as_of") or ""),
                        " ".join(clean(c.get("sql") or "").split()), " ".join(chart_notes(c))])
    for i, c in enumerate(cites, 1):
        count = _count(c.get("count"))
        sources.append([clean(c.get("label") or c.get("title") or f"Figure {i}"), "",
                        "" if count is None else str(count), clean(c.get("as_of") or ""),
                        " ".join(clean(c.get("sql") or "").split()),
                        _measure_line(c.get("measure")) or ""])
    if sources:
        sheets.append(Sheet(sheet_name("Sources", "Sources", used),
                            [["Item", "Sheet", "Rows", "As of", "Statement", "Notes"]]
                            + sources, frozenset(range(len(sources) + 1))))
    return workbook(sheets)


# ---- Assist's documents --------------------------------------------------------------------

_RULE_ROW = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_HEADING = re.compile(r"^\s*(#{1,6})\s+(.*\S)\s*$")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_NUMBER = re.compile(r"[+-]?\d+(?:[.,]\d+)*(?:\.\d+)?%?")
_BOLD = re.compile(r"\*\*(\S(?:.*?\S)?)\*\*")   # the writer's **bold** (never "____" blanks)


def _cells(line: str) -> list[str]:
    row = line.strip()
    if row.startswith("|") and row.endswith("|") and len(row) > 1:
        row = row[1:-1]
    return [c.strip() for c in row.split("|")]


def blocks(content: str) -> list[tuple[str, Any]]:
    """The text's blocks in order: ``("heading", (level, text))``, ``("table", rows)``
    (consecutive lines holding "|", its rule line dropped) and ``("line", text)``."""
    out: list[tuple[str, Any]] = []
    for line in content.split("\n"):
        if not line.strip():
            continue
        h = _HEADING.match(line)
        if h:
            out.append(("heading", (len(h.group(1)), h.group(2))))
        elif "|" in line:
            if _RULE_ROW.match(line):
                continue
            if out and out[-1][0] == "table":
                out[-1][1].append(_cells(line))
            else:
                out.append(("table", [_cells(line)]))
        else:
            out.append(("line", line.rstrip()))
    return out


def _csv(content: str) -> bytes:
    """One CSV row per line, cells split on "|" (a Markdown table's outer pipes and rule row
    dropped), UTF-8 with a byte-order mark and CRLF rows; a cell a spreadsheet would run as
    a formula is kept as text with a leading apostrophe."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    for line in content.split("\n"):
        if not line.strip() or _RULE_ROW.match(line):
            continue
        writer.writerow([f"'{c}" if c.startswith(_FORMULA_START) and not _NUMBER.fullmatch(c)
                         else c for c in _cells(line)])
    return ("﻿" + out.getvalue()).encode("utf-8")


def _xlsx(content: str) -> bytes:
    """A sheet per heading's part (named by the heading; untitled: "Table N" when it holds
    a table, else "Notes"); a line of words and a table's header row are text, every other
    cell typed."""
    used: set[str] = set()
    sheets: list[Sheet] = []
    name, rows, text, piped = "", [], set(), False

    def flush() -> None:
        nonlocal rows, text, piped
        if rows:
            fallback = f"Table {len(sheets) + 1}" if piped else "Notes"
            sheets.append(Sheet(sheet_name(name, fallback, used), rows, frozenset(text)))
        rows, text, piped = [], set(), False
    for kind, value in blocks(content):
        if kind == "heading":
            if rows or not name:
                flush()
            else:            # a heading with nothing under it: its words kept as a row
                rows, text = [[name]], {0}
                flush()
            name = value[1]
            continue
        if kind == "table":
            text.add(len(rows))
            rows.extend(value)
            piped = True
        else:
            text.add(len(rows))
            rows.append([value])
    if not rows and name:
        rows, text = [[name]], {0}
    flush()
    return workbook(sheets)


def _runs(text: str) -> list[tuple[str, bool]]:
    """``text`` as (words, bold) runs: the writer's own **bold** kept, nothing added."""
    out, at = [], 0
    for m in _BOLD.finditer(text):
        if m.start() > at:
            out.append((text[at:m.start()], False))
        out.append((m.group(1), True))
        at = m.end()
    if at < len(text):
        out.append((text[at:], False))
    return out or [("", False)]


def _w_runs(text: str, bold: bool = False) -> str:
    return "".join(
        f'<w:r>{"<w:rPr><w:b/></w:rPr>" if (b or bold) else ""}'
        f'<w:t xml:space="preserve">{escape(_NOT_XML.sub("", t))}</w:t></w:r>'
        for t, b in _runs(text))


def _docx(content: str) -> bytes:
    """A paragraph per line, a heading as a paragraph at its outline level, a table as a
    table: Word's own defaults for everything else."""
    body = []
    for kind, value in blocks(content):
        if kind == "heading":
            level, text = value
            body.append(f'<w:p><w:pPr><w:outlineLvl w:val="{min(level, 9) - 1}"/></w:pPr>'
                        f"{_w_runs(text, bold=True)}</w:p>")
        elif kind == "table":
            width = max(len(r) for r in value)
            grid = "".join("<w:gridCol/>" for _ in range(width))
            rows = "".join("<w:tr>" + "".join(
                f"<w:tc><w:p>{_w_runs(r[c] if c < len(r) else '')}</w:p></w:tc>"
                for c in range(width)) + "</w:tr>" for r in value)
            body.append(f'<w:tbl><w:tblPr><w:tblW w:w="0" w:type="auto"/></w:tblPr>'
                        f"<w:tblGrid>{grid}</w:tblGrid>{rows}</w:tbl><w:p/>")
        else:
            body.append(f"<w:p>{_w_runs(value)}</w:p>")
    doc = (f'{XML}<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/'
           f'2006/main"><w:body>{"".join(body) or "<w:p/>"}<w:sectPr/></w:body></w:document>')
    return _zip({
        "[Content_Types].xml": _types({"/word/document.xml": "application/vnd.openxmlformats-"
                                       "officedocument.wordprocessingml.document.main+xml"}),
        "_rels/.rels": _rels([("rId1", "officeDocument", "word/document.xml")]),
        "word/document.xml": doc})


_PML = "application/vnd.openxmlformats-officedocument.presentationml."
_NS_P = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
         'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
         'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"')
_TREE = ('<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
         '<p:grpSpPr/>')
_W, _H, _M = 12192000, 6858000, 457200          # a 16:9 slide and its margin
SLIDE_LINES, SLIDE_ROWS = 14, 12                 # lines or table rows one slide shows
# Office's own default theme (its colours and fonts), the one a theme part must name
_THEME = (f'{XML}<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
          'name="Office Theme"><a:themeElements><a:clrScheme name="Office"><a:dk1><a:sysClr '
          'val="windowText" lastClr="000000"/></a:dk1><a:lt1><a:sysClr val="window" '
          'lastClr="FFFFFF"/></a:lt1><a:dk2><a:srgbClr val="44546A"/></a:dk2><a:lt2>'
          '<a:srgbClr val="E7E6E6"/></a:lt2><a:accent1><a:srgbClr val="4472C4"/></a:accent1>'
          '<a:accent2><a:srgbClr val="ED7D31"/></a:accent2><a:accent3><a:srgbClr '
          'val="A5A5A5"/></a:accent3><a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
          '<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5><a:accent6><a:srgbClr '
          'val="70AD47"/></a:accent6><a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink>'
          '<a:srgbClr val="954F72"/></a:folHlink></a:clrScheme><a:fontScheme name="Office">'
          '<a:majorFont><a:latin typeface="Calibri Light"/><a:ea typeface=""/><a:cs '
          'typeface=""/></a:majorFont><a:minorFont><a:latin typeface="Calibri"/><a:ea '
          'typeface=""/><a:cs typeface=""/></a:minorFont></a:fontScheme><a:fmtScheme '
          'name="Office"><a:fillStyleLst>'
          + '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>' * 3
          + "</a:fillStyleLst><a:lnStyleLst>"
          + '<a:ln w="6350"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>' * 3
          + "</a:lnStyleLst><a:effectStyleLst>"
          + "<a:effectStyle><a:effectLst/></a:effectStyle>" * 3
          + "</a:effectStyleLst><a:bgFillStyleLst>"
          + '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>' * 3
          + "</a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>")
_CLR_MAP = ('<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" '
            'accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" '
            'accent6="accent6" hlink="hlink" folHlink="folHlink"/>')


def _a_runs(text: str, size: int = 0, bold: bool = False) -> str:
    sz = f' sz="{size}"' if size else ""
    return "".join(f'<a:r><a:rPr lang="en-US"{sz}{" b=\"1\"" if (b or bold) else ""}/>'
                   f"<a:t>{escape(_NOT_XML.sub('', t))}</a:t></a:r>" for t, b in _runs(text))


def _box(sid: int, y: int, h: int, paras: Sequence[str]) -> str:
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{sid}" name="Text {sid}"/><p:cNvSpPr txBox="1"/>'
            f'<p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="{_M}" y="{y}"/><a:ext '
            f'cx="{_W - 2 * _M}" cy="{h}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/>'
            '</a:prstGeom></p:spPr><p:txBody><a:bodyPr wrap="square"><a:normAutofit/>'
            '</a:bodyPr><a:lstStyle/>' + ("".join(paras) or "<a:p/>") + "</p:txBody></p:sp>")


def _table(sid: int, y: int, rows: Sequence[Sequence[str]]) -> str:
    width = max(len(r) for r in rows)
    col = (_W - 2 * _M) // max(width, 1)
    row_h = 370840
    grid = "".join(f'<a:gridCol w="{col}"/>' for _ in range(width))
    body = "".join(f'<a:tr h="{row_h}">' + "".join(
        f"<a:tc><a:txBody><a:bodyPr/><a:lstStyle/><a:p>{_a_runs(r[c] if c < len(r) else '', 1200)}"
        "</a:p></a:txBody><a:tcPr/></a:tc>" for c in range(width)) + "</a:tr>" for r in rows)
    return (f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{sid}" name="Table {sid}"/>'
            '<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr>'
            f'<p:nvPr/></p:nvGraphicFramePr><p:xfrm><a:off x="{_M}" y="{y}"/><a:ext '
            f'cx="{col * width}" cy="{row_h * len(rows)}"/></p:xfrm><a:graphic><a:graphicData '
            'uri="http://schemas.openxmlformats.org/drawingml/2006/table"><a:tbl><a:tblPr/>'
            f"<a:tblGrid>{grid}</a:tblGrid>{body}</a:tbl></a:graphicData></a:graphic>"
            "</p:graphicFrame>")


def _slides(content: str) -> list[dict[str, Any]]:
    """A slide per heading with its lines and tables; a part longer than a slide continues
    on the next under the same title (every line and row kept)."""
    slides: list[dict[str, Any]] = []

    def add(title: str, items: Sequence[tuple[str, Any]]) -> None:
        made: list[dict[str, Any]] = []
        lines: list[str] = []
        for kind, value in items:
            if kind == "line":
                lines.append(value)
                if len(lines) == SLIDE_LINES:
                    made.append({"title": title, "lines": lines})
                    lines = []
                continue
            if lines:
                made.append({"title": title, "lines": lines})
                lines = []
            head, body = value[0], value[1:]
            for at in range(0, max(len(body), 1), SLIDE_ROWS):
                made.append({"title": title, "lines": [],
                             "table": [head] + body[at:at + SLIDE_ROWS]})
        if lines or not made:
            made.append({"title": title, "lines": lines})
        slides.extend(made)
    title, items, started = "", [], False
    for kind, value in blocks(content):
        if kind == "heading":
            if started:
                add(title, items)
            title, items, started = value[1], [], True
        else:
            items.append((kind, value))
            started = True
    if started:
        add(title, items)
    return slides or [{"title": "", "lines": []}]


def _pptx(content: str) -> bytes:
    slides = _slides(content)
    parts: dict[str, Any] = {}
    overrides = {"/ppt/presentation.xml": _PML + "presentation.main+xml",
                 "/ppt/slideMasters/slideMaster1.xml": _PML + "slideMaster+xml",
                 "/ppt/slideLayouts/slideLayout1.xml": _PML + "slideLayout+xml",
                 "/ppt/theme/theme1.xml": "application/vnd.openxmlformats-officedocument."
                 "theme+xml"}
    for n, s in enumerate(slides, 1):
        tree = [_box(2, _M, 900000, [f"<a:p>{_a_runs(s['title'], 2800, True)}</a:p>"])]
        if s.get("lines"):
            tree.append(_box(3, 1500000, _H - 1500000 - _M,
                             [f"<a:p>{_a_runs(t, 1600)}</a:p>" for t in s["lines"]]))
        if s.get("table"):
            tree.append(_table(4, 1500000, s["table"]))
        parts[f"ppt/slides/slide{n}.xml"] = (
            f'{XML}<p:sld {_NS_P}><p:cSld><p:spTree>{_TREE}{"".join(tree)}</p:spTree>'
            '</p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>')
        parts[f"ppt/slides/_rels/slide{n}.xml.rels"] = _rels(
            [("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml")])
        overrides[f"/ppt/slides/slide{n}.xml"] = _PML + "slide+xml"
    ids = "".join(f'<p:sldId id="{255 + n}" r:id="rId{n + 2}"/>' for n in range(1, len(slides) + 1))
    parts.update({
        "_rels/.rels": _rels([("rId1", "officeDocument", "ppt/presentation.xml")]),
        "ppt/presentation.xml": (
            f'{XML}<p:presentation {_NS_P}><p:sldMasterIdLst><p:sldMasterId id="2147483648" '
            f'r:id="rId1"/></p:sldMasterIdLst><p:sldIdLst>{ids}</p:sldIdLst><p:sldSz '
            f'cx="{_W}" cy="{_H}"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>'),
        "ppt/_rels/presentation.xml.rels": _rels(
            [("rId1", "slideMaster", "slideMasters/slideMaster1.xml"),
             ("rId2", "theme", "theme/theme1.xml")]
            + [(f"rId{n + 2}", "slide", f"slides/slide{n}.xml")
               for n in range(1, len(slides) + 1)]),
        "ppt/slideMasters/slideMaster1.xml": (
            f'{XML}<p:sldMaster {_NS_P}><p:cSld><p:spTree>{_TREE}</p:spTree></p:cSld>'
            f'{_CLR_MAP}<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/>'
            "</p:sldLayoutIdLst></p:sldMaster>"),
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": _rels(
            [("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"),
             ("rId2", "theme", "../theme/theme1.xml")]),
        "ppt/slideLayouts/slideLayout1.xml": (
            f'{XML}<p:sldLayout {_NS_P} type="blank" preserve="1"><p:cSld name="Blank">'
            f"<p:spTree>{_TREE}</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/>"
            "</p:clrMapOvr></p:sldLayout>"),
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": _rels(
            [("rId1", "slideMaster", "../slideMasters/slideMaster1.xml")]),
        "ppt/theme/theme1.xml": _THEME})
    return _zip({"[Content_Types].xml": _types(overrides), **parts})


def _pdf(content: str) -> bytes:
    """The text in reportlab's own sample styles (a heading at its level, a paragraph per
    line, a table with its header repeated on each page); ``Refused`` without reportlab."""
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Table
    except ImportError:
        raise Refused("pdf_unavailable", "A PDF can't be made on this server.") from None
    styles = getSampleStyleSheet()

    def para(text: str, style: str) -> Any:
        marked = "".join(f"<b>{escape(t)}</b>" if b else escape(t)
                         for t, b in _runs(_NOT_XML.sub("", text)))
        return Paragraph(marked, styles[style])
    story: list[Any] = []
    for kind, value in blocks(content):
        if kind == "heading":
            story.append(para(value[1], f"Heading{min(value[0], 6)}"))
        elif kind == "table":
            width = max(len(r) for r in value)
            story.append(Table([[para(r[c] if c < len(r) else "", "BodyText")
                                 for c in range(width)] for r in value], repeatRows=1))
        else:
            story.append(para(value, "BodyText"))
    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=letter, invariant=1).build(story or [para("", "BodyText")])
    return out.getvalue()


def document(kind: str, content: str) -> bytes:
    """Assist's document of ``kind`` holding ``content`` as written (module doc)."""
    makers = {"csv": _csv, "xlsx": _xlsx, "docx": _docx, "pptx": _pptx, "pdf": _pdf}
    if kind not in makers:
        raise Refused("kind_unknown", f"{kind!r} is no kind of file made here.")
    return makers[kind](content)
