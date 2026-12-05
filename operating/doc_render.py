"""How a made document looks: the Markdown the model writes read into blocks once, and those
blocks laid out as a person would format the file by hand (``instruct_files.make`` calls
these; nothing here reads a source or writes anywhere).

* **Blocks** (``blocks``): ``#``/``##``/``###`` headings, paragraphs, ``-``/``*`` bullets,
  ``|`` tables (a rule row ``|---|`` under the header, or a line that starts with ``|``),
  a ``---`` line a divider, and the charts placed by ``[chart N]`` lines. Inline:
  ``**bold**``, ``*italic*``, ``~~struck~~`` and the CriticMarkup marks a redline uses,
  ``{++inserted++}`` and ``{--deleted--}``.
* **Numbers in tables** (``column_kinds``): a column whose cells are all numbers is right
  aligned, and when any of them has decimals every cell shows the same decimals with
  thousands separators (21.8 beside 9417.60 reads 21.80 and 9,417.60). Whole-number
  columns keep their digits as written (a PO number or a year never gets a comma).
* **Word** (``docx_parts``): a styles part (Calibri, real Heading 1-3 styles so Word's
  navigation and table of contents read them, a table style), letter pages with one inch
  margins, header rows shaded and repeated on each page, numbers right aligned; inserted
  and deleted marks are Word tracked changes the reader accepts or rejects.
* **Excel** (``xlsx_sheet``): numbers, money (``$1,234.56``, ``(2,500.00)``), percents and
  ISO dates written as real numbers and dates with their formats; the header row bold on a
  fill, frozen and filtered; column widths from the content; a ``**bold**`` cell bold.
* **PDF** (``pdf``, optional ``reportlab``): flowing paragraphs with word wrap, real tables
  (wrapped cells, shaded header repeated on each page, numbers right aligned), bullets,
  charts, and page numbers.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
import io
import re
from typing import Any, Mapping, Optional, Sequence
from xml.sax.saxutils import escape

CHART_AT = re.compile(r"^\s*\[chart\s+([1-9][0-9]?)\]\s*$", re.I)
TABLE_CITE_AT = re.compile(r"^\s*\[table-cite\s+([0-9]+)\]\s*$")
HEADING = re.compile(r"^(#{1,3})\s+(.*)$")
BULLET = re.compile(r"^(\s*)[-*\u2022]\s+(.*)$")
RULE_ROW = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
DIVIDER = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_INLINE = re.compile(
    r"(\{\+\+.*?\+\+\}|\{--.*?--\}|~~.+?~~|\*\*.+?\*\*|"
    r"(?<![\w_])__[^_\s][^_]*?__(?![\w_])|`[^`\n]+`|"
    r"(?<![\w*])\*(?!\s)[^*]+?\*(?![\w*]))",
    re.S,
)
_HEADING_PREFIX = re.compile(r"^\s*#{1,6}\s+")


# ------------------------------------------------------------------------------ blocks

def cells(line: str) -> list[str]:
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [c.strip() for c in row.split("|")]


def table_lines(lines: Sequence[str]) -> set[int]:
    """Which lines are rows of a Markdown table: a line starting with "|", or a run of
    lines with a "|" between cells whose header is followed by its rule row ("--- | ---")."""
    out = {i for i, line in enumerate(lines) if line.lstrip().startswith("|")}
    for i in range(len(lines) - 1):
        if "|" in lines[i] and RULE_ROW.match(lines[i + 1].strip()) and "|" in lines[i + 1]:
            j = i
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                out.add(j)
                j += 1
    return out


def blocks(content: str, charts: Sequence[Mapping[str, Any]] = ()) -> list[tuple]:
    """The content as blocks in order: ("heading", level, text), ("para", text),
    ("bullet", level, text), ("table", rows, has_header), ("divider",), ("chart", chart).
    A "[chart N]" line places chart N (a line naming no chart is dropped); the charts no
    line names follow at the end. Blank lines only separate blocks."""
    lines = content.split("\n")
    rows_at = table_lines(lines)
    out: list[tuple] = []
    used: set[int] = set()
    table: list[list[str]] = []
    header = False

    def flush() -> None:
        nonlocal table, header
        if table:
            out.append(("table", table, header))
        table, header = [], False

    for i, line in enumerate(lines):
        if i in rows_at:
            if RULE_ROW.match(line.strip()):
                header = header or len(table) == 1
            else:
                table.append(cells(line))
            continue
        flush()
        at = CHART_AT.match(line)
        if at:
            n = int(at.group(1)) - 1
            if n < len(charts) and n not in used:
                used.add(n)
                out.append(("chart", charts[n]))
            continue
        ct = TABLE_CITE_AT.match(line)
        if ct:
            out.append(("cite", int(ct.group(1))))
            continue
        if not line.strip():
            continue
        heading, bullet = HEADING.match(line.strip()), BULLET.match(line)
        if heading:
            out.append(("heading", len(heading.group(1)), heading.group(2).strip()))
        elif DIVIDER.match(line):
            out.append(("divider",))
        elif bullet:
            out.append(("bullet", min(len(bullet.group(1).expandtabs(4)) // 2, 2),
                        bullet.group(2)))
        else:
            out.append(("para", line.strip()))
    flush()
    out += [("chart", c) for n, c in enumerate(charts) if n not in used]
    return out


def runs(text: str) -> list[tuple[str, frozenset[str]]]:
    """``text`` as (text, marks) runs: b, i, strike, ins, del."""
    out: list[tuple[str, frozenset[str]]] = []
    for part in _INLINE.split(text):
        if not part:
            continue
        if part.startswith("{++") and part.endswith("++}"):
            out += [(t, m | {"ins"}) for t, m in runs(part[3:-3])]
        elif part.startswith("{--") and part.endswith("--}"):
            out += [(t, m | {"del"}) for t, m in runs(part[3:-3])]
        elif part.startswith("~~") and part.endswith("~~") and len(part) > 4:
            out += [(t, m | {"strike"}) for t, m in runs(part[2:-2])]
        elif part.startswith("**") and part.endswith("**") and len(part) > 4:
            out += [(t, m | {"b"}) for t, m in runs(part[2:-2])]
        elif part.startswith("__") and part.endswith("__") and len(part) > 4:
            out += [(t, m | {"b"}) for t, m in runs(part[2:-2])]
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            out.append((part[1:-1], frozenset()))
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            out += [(t, m | {"i"}) for t, m in runs(part[1:-1])]
        else:
            out.append((part, frozenset()))
    return out


def plain(text: str) -> str:
    return "".join(t for t, m in runs(text) if "del" not in m)


def strip_md(text: str) -> str:
    """Strip Markdown heading prefixes (``#``, ``##``, ``###``) and inline markers."""
    return plain(_HEADING_PREFIX.sub("", str(text or ""))).strip()


# the chat answer's mark of a figure it could not trace to a record (``ask_refs``: none since A2): it
# belongs in the answer, never in a file made or edited for the person
_DOUBT = re.compile(r"[ \t]*\((?:unverified|not verified)\)", re.I)


def without_doubt_marks(text: str) -> str:
    return _DOUBT.sub("", text)


# ------------------------------------------------------------------------------ numbers

_PLAIN_NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")
_MONEY = re.compile(r"^(?P<neg>-|\()?\s*(?P<cur>[$\u20ac\u00a3])?\s*(?P<num>\d{1,3}(?:,\d{3})+"
                    r"(?:\.\d+)?|\d+(?:\.\d+)?)\s*\)?$")
_PERCENT = re.compile(r"^(-?\d+(?:\.\d+)?)\s*%$")
_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def column_kinds(rows: Sequence[Sequence[str]], has_header: bool) -> list[Optional[int]]:
    """Per column: the decimals its numbers show (0 for whole numbers), or None when it is
    not a column of plain numbers (any cell text, a money sign or a date)."""
    body = rows[1:] if has_header else rows
    width = max((len(r) for r in rows), default=0)
    out: list[Optional[int]] = []
    for c in range(width):
        values = [plain(r[c]).strip() for r in body if c < len(r) and plain(r[c]).strip()]
        if not values or not all(_PLAIN_NUMBER.match(v) for v in values) \
                or any(len(v.lstrip("-").split(".")[0]) > 1 and v.lstrip("-").startswith("0")
                       for v in values):
            out.append(None)
            continue
        places = min(max(len(v.split(".")[1]) if "." in v else 0 for v in values), 4)
        out.append(2 if places == 1 else places)   # 21.8 beside 9417.60 reads 21.80
    return out


def shown(value: str, decimals: Optional[int]) -> str:
    """A plain number as its column shows it (``column_kinds``)."""
    if not decimals or not _PLAIN_NUMBER.match(value.strip()):
        return value
    try:
        return f"{Decimal(value.strip()):,.{decimals}f}"
    except InvalidOperation:
        return value


def _sig_decimals(raw_num: str) -> int:
    """Significant decimal places for display: normalizes trailing-zero SQL money strings
    like ``2902.650`` to 2 decimals while preserving real 3/4-decimal unit prices like ``0.125``."""
    if "." not in raw_num:
        return 0
    frac = raw_num.split(".", 1)[1]
    sig = frac.rstrip("0")
    if len(frac) > 2 and len(sig) <= 2:
        return 2
    return min(len(frac), 4)


def cell_value(text: str) -> tuple[str, Any, str]:
    """An Excel cell from its text: ("n", number, format) for a number, money or percent,
    ("d", serial, "date") for an ISO date, else ("s", text, "")."""
    raw = text.strip()
    if _PLAIN_NUMBER.match(raw) and not (len(raw.lstrip("-").split(".")[0]) > 1
                                         and raw.lstrip("-").startswith("0")):
        if len(raw.replace("-", "").replace(".", "")) > 15:
            return "s", text, ""
        decimals = _sig_decimals(raw)
        return "n", raw, f"dec{decimals}" if decimals else ""
    m = _MONEY.match(raw)
    if m and (m.group("cur") or "," in m.group("num") or m.group("neg") == "("):
        if (m.group("neg") == "(") != raw.endswith(")"):
            return "s", text, ""
        num = m.group("num").replace(",", "")
        decimals = _sig_decimals(num)
        value = ("-" if m.group("neg") else "") + num
        if m.group("cur") == "$":
            return "n", value, "money"
        if m.group("cur"):
            return "s", text, ""
        return "n", value, f"dec{decimals}" if decimals else "int"
    m = _PERCENT.match(raw)
    if m:
        return "n", str(Decimal(m.group(1)) / 100), "pct"
    m = _ISO_DATE.match(raw)
    if m:
        try:
            day = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return "s", text, ""
        return "d", str((day - dt.date(1899, 12, 30)).days), "date"
    return "s", text, ""


# ------------------------------------------------------------------------------ Word

W_NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
ACCENT, HEAD_FILL, RULE = "1F3864", "D9E2F3", "8EAADB"
# the house design every made file shares (``xlsx_house``): a navy header row with white
# type, thin grey rules between rows, dates as 16 Jul 2025
HOUSE_NAVY, HOUSE_RULE, HOUSE_INK = "1F3A5F", "D9DEE5", "111827"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def display(value: str) -> str:
    """A table cell's words as every made file shows them: an ISO date (the tool's form) as
    16 Jul 2025; anything else as written."""
    m = _ISO_DATE.match(value.strip())
    if not m:
        return value
    try:
        day = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return value
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"


def is_statement(line: str) -> bool:
    """A provenance line holding a whole SQL statement: it goes in the file's Sources at
    the end, never under the chart or table it describes."""
    return line.startswith("Statement: ")


def _style(sid: str, name: str, ppr: str = "", rpr: str = "", kind: str = "paragraph",
           based: str = "Normal", extra: str = "") -> str:
    return (f'<w:style w:type="{kind}" w:styleId="{sid}"><w:name w:val="{name}"/>'
            + (f'<w:basedOn w:val="{based}"/>' if based else "")
            + f'<w:qFormat/>{extra}<w:pPr>{ppr}</w:pPr><w:rPr>{rpr}</w:rPr></w:style>')


DOCX_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:styles {W_NS}><w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" '
    'w:hAnsi="Calibri" w:eastAsia="Calibri" w:cs="Calibri"/><w:sz w:val="22"/><w:szCs '
    'w:val="22"/><w:lang w:val="en-CA"/></w:rPr></w:rPrDefault><w:pPrDefault><w:pPr>'
    '<w:spacing w:after="120" w:line="264" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
    "</w:docDefaults>"
    + _style("Normal", "Normal", based="")
    + _style("Title", "Title", '<w:spacing w:after="200"/>',
             f'<w:b/><w:color w:val="{ACCENT}"/><w:sz w:val="40"/>')
    + _style("Heading1", "heading 1", '<w:keepNext/><w:spacing w:before="320" w:after="120"/>'
             '<w:outlineLvl w:val="0"/>', f'<w:b/><w:color w:val="{ACCENT}"/><w:sz w:val="32"/>')
    + _style("Heading2", "heading 2", '<w:keepNext/><w:spacing w:before="240" w:after="80"/>'
             '<w:outlineLvl w:val="1"/>', f'<w:b/><w:color w:val="{ACCENT}"/><w:sz w:val="26"/>')
    + _style("Heading3", "heading 3", '<w:keepNext/><w:spacing w:before="200" w:after="60"/>'
             '<w:outlineLvl w:val="2"/>', '<w:b/><w:sz w:val="23"/>')
    + _style("ListBullet", "List Bullet", '<w:spacing w:after="60"/>')
    + _style("TableText", "Table Text", '<w:spacing w:before="20" w:after="20" w:line="240" '
             'w:lineRule="auto"/>', '<w:sz w:val="20"/>')
    + '<w:style w:type="table" w:styleId="PlainTable"><w:name w:val="Plain Table"/>'
      '<w:tblPr><w:tblBorders>'
    + "".join(f'<w:{s} w:val="single" w:sz="4" w:space="0" w:color="{RULE}"/>'
              for s in ("top", "left", "bottom", "right", "insideH", "insideV"))
    + '</w:tblBorders><w:tblCellMar><w:left w:w="80" w:type="dxa"/><w:right w:w="80" '
      'w:type="dxa"/></w:tblCellMar></w:tblPr></w:style></w:styles>')

# a Word bullet list (numId 1), three levels
DOCX_NUMBERING = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:numbering {W_NS}><w:abstractNum w:abstractNumId="0"><w:multiLevelType '
    'w:val="hybridMultilevel"/>'
    + "".join(f'<w:lvl w:ilvl="{n}"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText '
              f'w:val="{ch}"/><w:lvlJc w:val="left"/><w:pPr><w:ind w:left="{360 + 360 * n}" '
              'w:hanging="270"/></w:pPr><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri"/>'
              "</w:rPr></w:lvl>" for n, ch in enumerate(("\u2022", "\u2013", "\u2022")))
    + '</w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num></w:numbering>')

# letter, one inch margins
DOCX_SECTION = ('<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1440" '
                'w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720" '
                'w:gutter="0"/></w:sectPr>')
TEXT_WIDTH = 9360   # twentieths of a point between the margins


class _Ids:
    def __init__(self) -> None:
        self.n = 0

    def next(self) -> int:
        self.n += 1
        return self.n


def docx_runs(text: str, ids: _Ids, *, bold: bool = False, size: int = 0,
              color: str = "") -> str:
    out = []
    for part, marks in runs(text):
        props = ("<w:b/>" if bold or "b" in marks else "") + ("<w:i/>" if "i" in marks else "") \
            + ("<w:strike/>" if "strike" in marks else "") \
            + (f'<w:color w:val="{color}"/>' if color else "") \
            + (f'<w:sz w:val="{size}"/>' if size else "")
        rpr = f"<w:rPr>{props}</w:rPr>" if props else ""
        if "del" in marks:
            out.append(f'<w:del w:id="{ids.next()}" w:author="Workbench"><w:r>{rpr}'
                       f'<w:delText xml:space="preserve">{escape(part)}</w:delText></w:r></w:del>')
            continue
        run = f'<w:r>{rpr}<w:t xml:space="preserve">{escape(part)}</w:t></w:r>'
        out.append(f'<w:ins w:id="{ids.next()}" w:author="Workbench">{run}</w:ins>'
                   if "ins" in marks else run)
    return "".join(out)


def _width(text: str) -> int:
    return max((len(w) for w in plain(text).split()), default=1) + len(plain(text)) // 3


def _min_twips(rows: list[list[str]], kinds: Sequence[Optional[int]], c: int,
               header: bool) -> int:
    """The narrowest a column can be without breaking a word (or a number or date at all):
    about 140 twips a character of 9-point bold type (a wide fallback face too), plus the cell's padding."""
    longest = 1
    for i, r in enumerate(rows):
        text = plain(r[c]) if header and i == 0 else display(shown(r[c], kinds[c]))
        whole = (kinds[c] is not None or _ISO_DATE.match(r[c].strip() or "x")) and \
            not (header and i == 0)
        longest = max(longest, len(text) if whole else
                      max((len(w) for w in text.split()), default=1))
    return 140 * longest + 260


def table_needs(rows: list[list[str]], has_header: bool) -> int:
    """The width (twips) a table needs so no word, number or date breaks."""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    header = has_header or (len(rows) > 1 and all(plain(c).strip() and column_kinds(
        [[c]], False)[0] is None for c in rows[0]))
    kinds = column_kinds(rows, header)
    return sum(_min_twips(rows, kinds, c, header) for c in range(width))


def docx_table(rows: list[list[str]], has_header: bool, ids: _Ids,
               text_width: int = TEXT_WIDTH) -> str:
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    header = has_header or (len(rows) > 1 and all(plain(c).strip() and column_kinds(
        [[c]], False)[0] is None for c in rows[0]))
    kinds = column_kinds(rows, header)
    weights = [max(3, min(40, max(_width(r[c]) for r in rows))) for c in range(width)]
    floors = [_min_twips(rows, kinds, c, header) for c in range(width)]
    spare = max(text_width - sum(floors), 0)
    # every column at least its narrowest unbroken width; the room left shared by weight
    grid = [f + spare * w // sum(weights) for f, w in zip(floors, weights)]
    out = [f'<w:tbl><w:tblPr><w:tblStyle w:val="PlainTable"/><w:tblW w:w="{sum(grid)}" '
           'w:type="dxa"/><w:tblLayout w:type="fixed"/></w:tblPr><w:tblGrid>'
           + "".join(f'<w:gridCol w:w="{g}"/>' for g in grid) + "</w:tblGrid>"]
    for i, row in enumerate(rows):
        head = header and i == 0
        trpr = "<w:trPr><w:tblHeader/><w:cantSplit/></w:trPr>" if head else \
            "<w:trPr><w:cantSplit/></w:trPr>"
        tcs = []
        for c, value in enumerate(row):
            right = kinds[c] is not None
            text = value if head else display(shown(value, kinds[c]))
            shade = f'<w:shd w:val="clear" w:color="auto" w:fill="{HOUSE_NAVY}"/>' if head else ""
            nowrap = "<w:noWrap/>" if right and not head else ""
            tcs.append(f'<w:tc><w:tcPr><w:tcW w:w="{grid[c]}" w:type="dxa"/>{shade}{nowrap}'
                       f'</w:tcPr><w:p><w:pPr><w:pStyle w:val="TableText"/>'
                       f'{"<w:jc w:val=\"right\"/>" if right else ""}</w:pPr>'
                       f"{docx_runs(text, ids, bold=head, color='FFFFFF' if head else '')}"
                       "</w:p></w:tc>")
        out.append(f"<w:tr>{trpr}{''.join(tcs)}</w:tr>")
    return "".join(out) + "</w:tbl><w:p/>"


def docx_block(block: tuple, ids: _Ids, text_width: int = TEXT_WIDTH) -> str:
    kind = block[0]
    if kind == "heading":
        return (f'<w:p><w:pPr><w:pStyle w:val="Heading{block[1]}"/></w:pPr>'
                f"{docx_runs(block[2], ids)}</w:p>")
    if kind == "bullet":
        return (f'<w:p><w:pPr><w:pStyle w:val="ListBullet"/><w:numPr><w:ilvl '
                f'w:val="{block[1]}"/><w:numId w:val="1"/></w:numPr></w:pPr>'
                f"{docx_runs(block[2], ids)}</w:p>")
    if kind == "divider":
        return (f'<w:p><w:pPr><w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" '
                f'w:color="{RULE}"/></w:pBdr></w:pPr></w:p>')
    if kind == "table":
        return docx_table(block[1], block[2], ids, text_width)
    return f"<w:p>{docx_runs(block[1], ids)}</w:p>"


# ------------------------------------------------------------------------------ Excel

# the chart workbook's five cell formats (``chart_ooxml.STYLES``: 0 plain, 1 bold, 2 note,
# 3 #,##0.00, 4 #,##0) first, so a sheet of text and the chart sheets share one styles part
XLSX_FORMATS = {
    "": 0, "bold": 1, "note": 2, "dec2": 3, "int": 4, "head": 5, "date": 6, "money": 7, "pct": 8,
    "title": 9, "dec1": 10, "dec3": 11, "dec4": 12,
    "bold dec2": 13, "bold money": 14, "bold int": 15,
    "wrap": 16, "zebra": 17, "zebra wrap": 18, "zebra dec2": 19,
    "zebra int": 20, "zebra date": 21, "zebra money": 22, "zebra pct": 23,
    "total": 24, "total dec2": 25, "total money": 26, "total int": 27,
}
XLSX_HEAD_NAVY = "1F4E78"
XLSX_ZEBRA_TINT = "F8FAFC"
XLSX_TOTAL_TINT = "F1F5F9"
XLSX_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="7"><numFmt numFmtId="164" formatCode="#,##0.00"/><numFmt numFmtId="165" '
    'formatCode="yyyy-mm-dd"/><numFmt numFmtId="166" formatCode="&quot;$&quot;#,##0.00;'
    '\\-&quot;$&quot;#,##0.00"/><numFmt numFmtId="167" formatCode="0.0%"/><numFmt '
    'numFmtId="168" formatCode="#,##0.0"/><numFmt numFmtId="169" formatCode="#,##0.000"/>'
    '<numFmt numFmtId="170" formatCode="#,##0.0000"/></numFmts>'
    '<fonts count="5">'
    '<font><sz val="10.5"/><color rgb="FF1F2937"/><name val="Calibri"/></font>'
    '<font><b/><sz val="10.5"/><color rgb="FF0F172A"/><name val="Calibri"/></font>'
    '<font><i/><sz val="9.5"/><color rgb="FF64748B"/><name val="Calibri"/></font>'
    '<font><b/><sz val="13"/><color rgb="FF0F172A"/><name val="Calibri"/></font>'
    '<font><b/><sz val="10.5"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
    '</fonts>'
    '<fills count="5">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    f'<fill><patternFill patternType="solid"><fgColor rgb="FF{XLSX_HEAD_NAVY}"/>'
    '<bgColor indexed="64"/></patternFill></fill>'
    f'<fill><patternFill patternType="solid"><fgColor rgb="FF{XLSX_ZEBRA_TINT}"/>'
    '<bgColor indexed="64"/></patternFill></fill>'
    f'<fill><patternFill patternType="solid"><fgColor rgb="FF{XLSX_TOTAL_TINT}"/>'
    '<bgColor indexed="64"/></patternFill></fill>'
    '</fills>'
    '<borders count="4">'
    '<border><left/><right/><top/><bottom/><diagonal/></border>'
    '<border><left/><right/><top/><bottom style="medium"><color rgb="FF0F172A"/></bottom>'
    '<diagonal/></border>'
    '<border><left/><right/><top/><bottom style="thin"><color rgb="FFE2E8F0"/></bottom>'
    '<diagonal/></border>'
    '<border><left/><right/><top style="thin"><color rgb="FF334155"/></top>'
    '<bottom style="double"><color rgb="FF0F172A"/></bottom><diagonal/></border>'
    '</borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="28">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="2" xfId="0" applyFont="1" applyBorder="1" '
    'applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="2" xfId="0" applyFont="1" applyBorder="1" '
    'applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1" '
    'applyAlignment="1"><alignment wrapText="1" vertical="top"/></xf>'
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="3" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="0" fontId="4" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" '
    'applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>'
    '<xf numFmtId="165" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>'
    '<xf numFmtId="166" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="167" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1" '
    'applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="168" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="169" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="170" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="164" fontId="1" fillId="0" borderId="3" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="166" fontId="1" fillId="0" borderId="3" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="3" fontId="1" fillId="0" borderId="3" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="2" xfId="0" applyFont="1" applyBorder="1" '
    'applyAlignment="1"><alignment wrapText="1" vertical="center"/></xf>'
    '<xf numFmtId="0" fontId="0" fillId="3" borderId="2" xfId="0" applyFont="1" applyFill="1" '
    'applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="0" fontId="0" fillId="3" borderId="2" xfId="0" applyFont="1" applyFill="1" '
    'applyBorder="1" applyAlignment="1"><alignment wrapText="1" vertical="center"/></xf>'
    '<xf numFmtId="164" fontId="0" fillId="3" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="3" fontId="0" fillId="3" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="165" fontId="0" fillId="3" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>'
    '<xf numFmtId="166" fontId="0" fillId="3" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="167" fontId="0" fillId="3" borderId="2" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="0" fontId="1" fillId="4" borderId="3" xfId="0" applyFont="1" applyFill="1" '
    'applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="164" fontId="1" fillId="4" borderId="3" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="166" fontId="1" fillId="4" borderId="3" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '<xf numFmtId="3" fontId="1" fillId="4" borderId="3" xfId="0" applyNumberFormat="1" '
    'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
    '</cellXfs></styleSheet>')


_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _xml_escape(text: str) -> str:
    return escape(_XML_ILLEGAL.sub("", text))


_MONEY_HEADER_TOKENS = frozenset({
    "amount", "total", "balance", "owing", "spend", "cost", "revenue",
    "subtotal", "tax", "freight", "credit", "debit", "value", "net",
    "gross", "payment", "price", "sales", "ar", "ap",
})
_NON_MONEY_HEADER_TOKENS = frozenset({
    "id", "no", "num", "number", "code", "ref", "date", "due",
    "currency", "curr", "ccy", "pct", "percent", "margin", "rate",
    "days", "day", "age", "qty", "quantity", "count", "status", "type",
    "year", "month", "sku", "lot", "po", "so", "inv", "invoice",
    "order", "units", "weight", "score",
})
_NON_SUMMABLE_TOKENS = frozenset({
    "unit", "price", "avg", "average", "mean", "median", "min", "max", "rate",
})
_SHORT_CODE_HEADERS = frozenset({
    "currency", "curr", "ccy", "paid", "uom", "unit", "status", "type", "flag",
})
_CURRENCY_HEADERS = frozenset({"currency", "curr", "ccy"})
_TOTAL_ROW_LABELS = frozenset({"total", "subtotal", "grand total", "sum", "net total", "net balance"})


def _header_tokens(label: str) -> set[str]:
    return set(re.findall(r"[a-z]+", label.lower()))


def _is_money_header(label: str) -> bool:
    if "%" in label:
        return False
    toks = _header_tokens(label)
    if not toks or not (toks & _MONEY_HEADER_TOKENS):
        return False
    if toks & _NON_MONEY_HEADER_TOKENS:
        return False
    return True


def _is_summable_money_header(label: str) -> bool:
    if not _is_money_header(label):
        return False
    return not (_header_tokens(label) & _NON_SUMMABLE_TOKENS)


def _is_short_code_header(label: str) -> bool:
    toks = _header_tokens(label)
    return bool(toks and toks <= (_SHORT_CODE_HEADERS | {"in", "status"}))


def _is_currency_header(label: str) -> bool:
    return bool(_header_tokens(label) & _CURRENCY_HEADERS)


def column(n: int) -> str:
    out = ""
    while True:
        n, r = divmod(n, 26)
        out = chr(65 + r) + out
        if n == 0:
            return out
        n -= 1


def xlsx_sheet(rows: Sequence[Sequence[str]], max_cols: Optional[int] = None, *,
               literal: bool = False, allow_formulas: bool = False,
               auto_totals: bool = False) -> str:
    """A worksheet of ``rows`` (each a list of cell texts) with typed cells, a styled and
    frozen header row, zebra striping, sensible column widths from table cells only, and
    optional live ``=SUM(...)`` totals when currency is uniform (module doc, **Excel**).
    ``literal`` keeps cell text verbatim without Markdown inline parsing.
    When ``allow_formulas`` is True (and ``literal`` is False), leading ``=...`` expressions
    are emitted as real ``<f>...</f>`` Excel formula cells."""
    import math

    def text_of(raw: str, *, strip_heading: bool = False) -> str:
        s = str(raw if raw is not None else "")
        if literal:
            return s
        return strip_md(s) if strip_heading else plain(s)

    rows = [list(r)[:max_cols] if max_cols is not None else list(r) for r in rows]
    header_at: Optional[int] = None
    for i, r in enumerate(rows[:15]):
        texts = [text_of(c).strip() for c in r]
        if len([t for t in texts if t]) >= 2 and all(cell_value(t)[0] == "s" for t in texts if t) \
                and i + 1 < len(rows) and len(rows[i + 1]) >= 2:
            header_at = i
            break

    # Identify the contiguous table block beneath header_at (for widths, formatting, totals, filter)
    table_width = len(rows[header_at]) if header_at is not None else 0
    first_data = (header_at + 1) if header_at is not None else len(rows)
    last_data = first_data - 1
    if header_at is not None:
        idx = first_data
        while idx < len(rows):
            row_cells = rows[idx]
            non_empty = [c for c in row_cells if str(c or "").strip()]
            if not non_empty:
                break
            if len(row_cells) == 1 and len(non_empty) == 1 and table_width >= 2:
                break
            last_data = idx
            idx += 1

    header_labels = [text_of(c).strip() for c in rows[header_at]] if header_at is not None else []
    decimals: dict[int, int] = {}
    col_kinds: dict[int, set[str]] = {}
    col_money_sym: set[int] = set()
    col_nonempty: dict[int, int] = {}
    for r_idx, row in enumerate(rows):
        in_body = header_at is not None and first_data <= r_idx <= last_data
        if header_at is not None and not in_body:
            continue
        for c, raw in enumerate(row):
            stripped = text_of(raw).strip()
            if not stripped:
                continue
            if allow_formulas and not literal and stripped.startswith("=") and len(stripped) > 1:
                continue
            kind, _v, fmt = cell_value(stripped)
            col_nonempty[c] = col_nonempty.get(c, 0) + 1
            col_kinds.setdefault(c, set()).add(fmt if fmt in ("pct", "money") else kind)
            if fmt == "money":
                col_money_sym.add(c)
            if kind == "n" and fmt.startswith("dec") and r_idx != header_at:
                decimals[c] = max(decimals.get(c, 0), int(fmt[3:]), 2)

    all_numeric_cols: set[int] = set()
    date_cols: set[int] = set()
    if header_at is not None:
        for c in range(table_width):
            kinds_c = col_kinds.get(c, set())
            if not kinds_c:
                continue
            if kinds_c == {"d"}:
                date_cols.add(c)
            elif kinds_c <= {"n", "money"}:
                all_numeric_cols.add(c)
                if c < len(header_labels) and _is_money_header(header_labels[c]) and c not in col_money_sym:
                    decimals[c] = max(decimals.get(c, 0), 2)

    # First pass: compute sensible table-only column widths (never polluted by title/subtitle prose)
    raw_widths: dict[int, int] = {}
    data_max_lens: dict[int, int] = {}
    has_multi_col = any(len(r) >= 2 for r in rows)
    for r_idx, row in enumerate(rows):
        single = len([c for c in row if str(c or "").strip()]) == 1 and len(row) == 1
        if header_at is not None and (r_idx < header_at or r_idx > last_data):
            continue
        if header_at is None and single and has_multi_col:
            continue
        for c, raw in enumerate(row):
            text = text_of(raw)
            stripped = text.strip()
            if not stripped:
                continue
            if allow_formulas and not literal and stripped.startswith("=") and len(stripped) > 1:
                shown_len = 12
            else:
                kind, _v, fmt = cell_value(stripped)
                if kind == "d":
                    shown_len = 12
                elif kind == "n":
                    shown_len = len(stripped) + 3
                else:
                    lines_in_cell = stripped.splitlines() or [""]
                    shown_len = max(len(part) for part in lines_in_cell)
            raw_widths[c] = max(raw_widths.get(c, 0), shown_len)
            if header_at is None or r_idx > header_at:
                data_max_lens[c] = max(data_max_lens.get(c, 0), shown_len)

    col_widths: dict[int, int] = {}
    wrap_cols: set[int] = set()
    for c, w in sorted(raw_widths.items()):
        h_label = header_labels[c] if c < len(header_labels) else ""
        if literal:
            cw = min(max(w + 2, 10), 60)
            if w > cw - 2:
                wrap_cols.add(c)
        elif c in date_cols:
            cw = min(max(w + 2, 12), 14)
        elif _is_short_code_header(h_label) and data_max_lens.get(c, 0) <= 8:
            cw = min(max(w + 3, 10), 14)
        elif c in all_numeric_cols:
            cw = min(max(w + 3, 11), 20)
        else:
            cw = min(max(w + 3, 10), 44)
            if w > 38:
                wrap_cols.add(c)
        col_widths[c] = cw

    # Determine whether to append a live =SUM(...) Totals row
    summable_cols: list[int] = []
    if auto_totals and not literal and header_at is not None and (last_data - first_data + 1) >= 2:
        last_first_cell = text_of(rows[last_data][0]).strip().lower() if rows[last_data] else ""
        already_totalled = any(lbl in last_first_cell for lbl in _TOTAL_ROW_LABELS)
        mixed_currency = False
        if not already_totalled:
            for c, h_label in enumerate(header_labels):
                if _is_currency_header(h_label):
                    cur_vals: set[str] = set()
                    missing_cur = False
                    for ri in range(first_data, last_data + 1):
                        if not any(text_of(cell).strip() for cell in rows[ri]):
                            continue
                        val_c = text_of(rows[ri][c]).strip().upper() if c < len(rows[ri]) else ""
                        if not val_c:
                            missing_cur = True
                            break
                        cur_vals.add(val_c)
                    if missing_cur or len(cur_vals) > 1:
                        mixed_currency = True
                        break
        if not already_totalled and not mixed_currency:
            for c, h_label in enumerate(header_labels):
                if c in all_numeric_cols and _is_summable_money_header(h_label):
                    summable_cols.append(c)

    # Render rows
    xml_rows = []
    seen_title = False
    for r_idx, row in enumerate(rows):
        r = r_idx + 1
        xml = []
        single = len([c for c in row if str(c or "").strip()]) == 1 and len(row) == 1
        is_header = header_at is not None and r_idx == header_at
        is_body = header_at is not None and first_data <= r_idx <= last_data
        is_zebra = is_body and ((r_idx - first_data) % 2 == 1)
        is_pre_header = header_at is not None and r_idx < header_at
        is_post_table = header_at is not None and r_idx > last_data
        max_lines = 1
        for c, raw in enumerate(row):
            raw_str = str(raw if raw is not None else "")
            strip_heading = (not literal) and (single or is_pre_header or is_post_table)
            text = text_of(raw_str, strip_heading=strip_heading)
            ref = f"{column(c)}{r}"
            stripped = text.strip()
            if not stripped:   # a blank the line holds (a form's "Label:|") stays a cell
                s_blank = f' s="{XLSX_FORMATS["zebra"]}"' if is_zebra else ""
                xml.append(f'<c r="{ref}"{s_blank} t="inlineStr"><is><t></t></is></c>')
                continue
            bold = False if literal else (
                any("b" in m for _, m in runs(raw_str))
                and all("b" in m for t, m in runs(raw_str) if t.strip())
            )
            if allow_formulas and not literal and stripped.startswith("=") and len(stripped) > 1 \
                    and not is_header:
                f_fmt = "bold dec2" if bold else "dec2"
                f_style = XLSX_FORMATS.get(f_fmt, XLSX_FORMATS["dec2"])
                xml.append(f'<c r="{ref}" s="{f_style}"><f>{_xml_escape(stripped[1:].strip())}</f></c>')
                col_widths[c] = max(col_widths.get(c, 10), 12)
                continue
            kind, value, fmt = cell_value(text)
            if kind == "n" and (fmt in ("", "int") or fmt.startswith("dec")):
                fmt = f"dec{decimals[c]}" if decimals.get(c) else fmt
            if is_header:
                kind, value, fmt = "s", stripped, "head"
            elif single and is_pre_header:
                if not seen_title:
                    fmt = "title"
                    seen_title = True
                else:
                    fmt = "note"
            elif single and is_post_table:
                fmt = "note"
            elif bold:
                fmt = "bold" if kind == "s" or not fmt else f"bold {fmt}" \
                    if f"bold {fmt}" in XLSX_FORMATS else fmt
            elif is_body:
                if kind == "s" and c in wrap_cols:
                    fmt = "zebra wrap" if is_zebra else "wrap"
                elif is_zebra:
                    z_key = f"zebra {fmt}".strip() if fmt else "zebra"
                    if z_key in XLSX_FORMATS:
                        fmt = z_key
            style = XLSX_FORMATS.get(fmt, 0)
            s = f' s="{style}"' if style else ""
            if kind in ("n", "d"):
                xml.append(f'<c r="{ref}"{s}><v>{value}</v></c>')
            else:
                xml.append(f'<c r="{ref}"{s} t="inlineStr"><is><t xml:space="preserve">'
                           f"{_xml_escape(stripped)}</t></is></c>")
                lines_in_cell = stripped.splitlines() or [""]
                if c in wrap_cols and is_body:
                    cw = max(col_widths.get(c, 40) - 2, 12)
                    est = sum(max(1, math.ceil(len(part) / cw)) for part in lines_in_cell)
                    max_lines = max(max_lines, est)
                else:
                    max_lines = max(max_lines, len(lines_in_cell))
        ht = f' ht="{min(120.0, 19.5 + (max_lines - 1) * 14.0):.1f}" customHeight="1"' \
            if max_lines > 1 else ""
        xml_rows.append(f'<row r="{r}"{ht}>' + "".join(xml) + "</row>")

        # Append live =SUM(...) Totals row right after last_data
        if summable_cols and r_idx == last_data:
            total_r = r + 1
            label_col = next((i for i in range(table_width) if i not in summable_cols), 0)
            first_excel = first_data + 1
            last_excel = last_data + 1
            t_xml = []
            for c in range(table_width):
                tref = f"{column(c)}{total_r}"
                if c in summable_cols:
                    col_letter = column(c)
                    if c in col_money_sym:
                        t_style = XLSX_FORMATS["total money"]
                    elif decimals.get(c, 0) == 0:
                        t_style = XLSX_FORMATS["total int"]
                    else:
                        t_style = XLSX_FORMATS["total dec2"]
                    t_xml.append(
                        f'<c r="{tref}" s="{t_style}"><f>SUM({col_letter}{first_excel}:'
                        f'{col_letter}{last_excel})</f></c>'
                    )
                    col_widths[c] = max(col_widths.get(c, 11), 13)
                elif c == label_col:
                    t_xml.append(
                        f'<c r="{tref}" s="{XLSX_FORMATS["total"]}" t="inlineStr">'
                        '<is><t xml:space="preserve">Total</t></is></c>'
                    )
                else:
                    t_xml.append(
                        f'<c r="{tref}" s="{XLSX_FORMATS["total"]}" t="inlineStr"><is><t></t></is></c>'
                    )
            xml_rows.append(f'<row r="{total_r}" ht="22.0" customHeight="1">' + "".join(t_xml) + "</row>")

    # Re-index trailing rows below the inserted Total row (anchored strictly to XML tags)
    if summable_cols and last_data + 1 < len(rows):
        shifted = []
        for idx_xml, row_xml in enumerate(xml_rows):
            if idx_xml > last_data + 1:
                old_r = idx_xml
                new_r = idx_xml + 1
                row_xml = re.sub(rf'<row r="{old_r}"', f'<row r="{new_r}"', row_xml, count=1)
                row_xml = re.sub(rf'<c r="([A-Z]+){old_r}"', rf'<c r="\g<1>{new_r}"', row_xml)
            shifted.append(row_xml)
        xml_rows = shifted

    cols = "".join(f'<col min="{c + 1}" max="{c + 1}" width="{cw}" customWidth="1"/>'
                   for c, cw in sorted(col_widths.items()))
    view = ""
    filt = ""
    if header_at is not None:
        top = f"A{header_at + 2}"
        view = (f'<sheetViews><sheetView workbookViewId="0"><pane ySplit="{header_at + 1}" '
                f'topLeftCell="{top}" activePane="bottomLeft" state="frozen"/></sheetView>'
                "</sheetViews>")
        if last_data >= first_data and table_width >= 1:
            filt = f'<autoFilter ref="A{header_at + 1}:{column(table_width - 1)}{last_data + 1}"/>'
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet {ns}>{view}'
            + (f"<cols>{cols}</cols>" if cols else "") + "<sheetData>" + "".join(xml_rows)
            + f"</sheetData>{filt}</worksheet>")


# ------------------------------------------------------------------------------ PDF

def _pdf_markup(text: str) -> str:
    out = []
    for part, marks in runs(text):
        t = escape(part)
        if "b" in marks:
            t = f"<b>{t}</b>"
        if "i" in marks:
            t = f"<i>{t}</i>"
        if "strike" in marks:
            t = f"<strike>{t}</strike>"
        if "del" in marks:
            t = f'<font color="#B91C1C"><strike>{t}</strike></font>'
        if "ins" in marks:
            t = f'<font color="#1D4ED8"><u>{t}</u></font>'
        out.append(t)
    return "".join(out)


def pdf(content: str, charts: Sequence[Mapping[str, Any]] = (), title: str = "",
        table_notes: Mapping[int, Sequence[str]] = (),
        citations: Sequence[Sequence[str]] = (), placed: Any = None) -> bytes:
    """The content as a laid-out PDF (module doc, **PDF**). ImportError without
    reportlab (the caller refuses the kind). ``placed`` (``file_measure.Placement``) is
    told each chart once it is drawn on its page."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import (Flowable, HRFlowable, KeepTogether, Paragraph,
                                    SimpleDocTemplate, Spacer, Table, TableStyle)
    from operating import chart_pdf

    ink, accent = colors.HexColor("#1F2937"), colors.HexColor("#" + ACCENT)
    body = ParagraphStyle("body", fontName="Helvetica", fontSize=10, leading=13.5,
                          textColor=ink, spaceAfter=5)
    heads = {1: ParagraphStyle("h1", parent=body, fontName="Helvetica-Bold", fontSize=16,
                               leading=20, textColor=accent, spaceBefore=10, spaceAfter=8),
             2: ParagraphStyle("h2", parent=body, fontName="Helvetica-Bold", fontSize=12.5,
                               leading=16, textColor=accent, spaceBefore=10, spaceAfter=5),
             3: ParagraphStyle("h3", parent=body, fontName="Helvetica-Bold", fontSize=11,
                               leading=14, spaceBefore=8, spaceAfter=4)}
    bullet = ParagraphStyle("bullet", parent=body, leftIndent=16, bulletIndent=4,
                            spaceAfter=3)
    # landscape when a table would break its words on a portrait page
    from reportlab.lib.pagesizes import landscape
    widest = max((table_needs(b[1], b[2]) / 20 for b in blocks(content, charts)
                  if b[0] == "table"), default=0)
    page = landscape(letter) if widest > letter[0] - 1.5 * inch else letter
    width = page[0] - 1.5 * inch

    asked = {id(c): n for n, c in enumerate(charts)}

    class ChartFlowable(Flowable):
        def __init__(self, chart: Mapping[str, Any]) -> None:
            super().__init__()
            self.chart = chart
            self.h = chart_pdf.HEIGHT + 40

        def wrap(self, *_: Any) -> tuple[float, float]:
            return width, self.h

        def draw(self) -> None:
            chart_pdf.draw(self.canv, self.chart, 0, self.h, width, with_notes=False)
            if placed is not None:   # on its page now (a heatmap, table or KPI as cells)
                from operating import chart_ooxml as ox
                placed.chart(asked.get(id(self.chart), -1), drawn=True,
                             as_table=self.chart.get("kind") in ox.TABLES)

    note = ParagraphStyle("note", parent=body, fontSize=chart_pdf.NOTE_SIZE,
                          leading=chart_pdf.NOTE_LEAD, textColor=colors.HexColor("#6B7280"),
                          spaceAfter=0)

    statements: list[list[str]] = []

    def chart_notes(chart: Mapping[str, Any]) -> list[Any]:
        # what the chart reads under it; its statement (whole, never cut) in the Sources
        from operating import chart_ooxml as ox
        lines = ox.provenance(chart)
        said = [ln for ln in lines if is_statement(ln)]
        if said:
            statements.append([str(chart.get("title") or "Chart") + ":", *said])
        return [Paragraph(escape(line), note) for line in lines if not is_statement(line)] + \
            ([Paragraph("Its statement is under Sources at the end.", note)] if said else [])

    def table(rows: list[list[str]], has_header: bool) -> Table:
        n = max(len(r) for r in rows)
        rows = [r + [""] * (n - len(r)) for r in rows]
        header = has_header or (len(rows) > 1 and all(
            plain(c).strip() and column_kinds([[c]], False)[0] is None for c in rows[0]))
        kinds = column_kinds(rows, header)
        size = 9 if n <= 6 else 8 if n <= 9 else 7 if n <= 12 else 6
        cell = ParagraphStyle("cell", parent=body, fontSize=size, leading=size + 2.5,
                              spaceAfter=0)
        num = ParagraphStyle("num", parent=cell, alignment=TA_RIGHT)
        head = ParagraphStyle("head", parent=cell, fontName="Helvetica-Bold",
                              textColor=colors.white)
        headnum = ParagraphStyle("headnum", parent=head, alignment=TA_RIGHT)
        data = []
        for i, r in enumerate(rows):
            line = []
            for c, value in enumerate(r):
                is_head = header and i == 0
                text = value if is_head else display(shown(value, kinds[c]))
                style = (headnum if kinds[c] is not None else head) if is_head else \
                    (num if kinds[c] is not None else cell)
                line.append(Paragraph(_pdf_markup(text), style))
            data.append(line)
        weights = [max(4, min(40, max(_width(r[c]) for r in rows))) for c in range(n)]
        # each column at least its longest word (a number or date whole) at this size
        floors = [_min_twips(rows, kinds, c, header) / 20 * size / 9 for c in range(n)]
        spare = max(width - sum(floors), 0)
        widths = [f + spare * w / sum(weights) for f, w in zip(floors, weights)]
        if sum(widths) > width:
            widths = [w * width / sum(widths) for w in widths]
        t = Table(data, colWidths=widths, repeatRows=1 if header else 0)
        rule = colors.HexColor("#" + HOUSE_RULE)
        style = [("LINEBELOW", (0, 0), (-1, -1), 0.4, rule),
                 ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
        if header:
            style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#" + HOUSE_NAVY)))
        t.setStyle(TableStyle(style))
        return t

    story: list[Any] = []
    for block in blocks(content, charts):
        kind = block[0]
        if kind == "heading":
            story.append(Paragraph(_pdf_markup(block[2]), heads[block[1]]))
        elif kind == "para":
            story.append(Paragraph(_pdf_markup(block[1]), body))
        elif kind == "bullet":
            story.append(Paragraph(_pdf_markup(block[2]), bullet, bulletText="\u2022"))
        elif kind == "divider":
            story.append(HRFlowable(width="100%", thickness=0.6,
                                    color=colors.HexColor("#" + RULE), spaceBefore=4,
                                    spaceAfter=6))
        elif kind == "table":
            story += [table(block[1], block[2]), Spacer(1, 8)]
        elif kind == "cite":
            lines = list(table_notes.get(block[1]) or ()) \
                if isinstance(table_notes, Mapping) else []
            said = [ln for ln in lines if is_statement(ln)]
            if said:
                statements.append([lines[0] if lines else "Table", *said])
            kept = [ln for ln in lines if not is_statement(ln)]
            if kept:
                story += [Paragraph(escape(ln), note) for ln in kept] + [Spacer(1, 6)]
        elif kind == "chart":
            notes = chart_notes(block[1])
            story.append(KeepTogether([ChartFlowable(block[1])] + notes[:2]))
            story += notes[2:] + [Spacer(1, 10)]
    if citations or statements:
        story.append(Paragraph("Sources and statements", heads[2]))
        for entry in [*statements, *citations]:
            story += [Paragraph(escape(ln), note) for ln in entry] + [Spacer(1, 4)]

    def footer(canvas: Any, doc: Any) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#6B7280"))
        canvas.drawRightString(page[0] - 0.75 * inch, 0.5 * inch, f"Page {doc.page}")
        canvas.restoreState()

    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=page, leftMargin=0.75 * inch,
                            rightMargin=0.75 * inch, topMargin=0.75 * inch,
                            bottomMargin=0.8 * inch, title=title, author="", creator="",
                            producer="", invariant=1)
    doc.build(story or [Spacer(1, 1)], onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()
