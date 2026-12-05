"""The house style every workbook Ask makes is written in (``report_model`` -> .xlsx),
standard library only. Styling is never the model's job: the model gives typed columns and
rows (or a statement whose rows are read), this module lays them out.

Every workbook:

* opens on a **Read Me** tab: its title and subtitle, the as-of date of its data, the key
  figures (typed: money with its currency, counts as whole numbers), a contents list that
  links to each tab with what it holds and its row count, the notes, and where the numbers
  come from;
* gives each table its own tab: a title, a one-line note, a styled header row (wrapped,
  frozen), an autofilter, every row, a total row only where a column is actually totalled
  (money in one currency, or a column its writer asked to total), and columns as wide as
  what they show (long text wraps at a readable width);
* formats each cell from its column's type, never from its text: money ``#,##0.00`` with
  the currency in the header, whole numbers grouped, decimals as they were given, percent,
  dates as 16 Jul 2025, ids and codes as text (never summed, never 5.1E+06), a link to an
  original as a hyperlink; a blank is a blank cell, not an empty string;
* puts each chart on its own tab named for it, beside its data: a native Excel chart with
  its title and axis names, every category label shown (turned when there are many), the
  rows with no value left out of a category chart and said so; the statement it was read
  with is on the Sources tab, not over the chart;
* ends with a **Sources** tab (each table, chart and cited figure: rows, as of, measure,
  the statement in full);
* prints landscape with the header row repeated on every page, one page wide only when the
  table fits a page at a readable size.

No tab is empty: a table with no rows is listed on the Read Me as having none and gets no
tab. Evidence: isolated-fixture.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any, Mapping, Optional, Sequence
from xml.sax.saxutils import escape, quoteattr

from operating import chart_ooxml as ox
from operating import report_model as rm

NAVY = "1F3A5F"
INK, BODY, MUTED, RULE, ZEBRA, TOTAL_FILL, LINK = (
    "111827", "1F2937", "6B7280", "D9DEE5", "F6F8FA", "EEF1F5", "1F5FAD")
FONT = "Calibri"
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_BAD_SHEET = re.compile(r"[\[\]:*?/\\]+")
WRAP_AT = 42          # a text column wider than this wraps at this width
PAGE_CHARS = 175      # a page of landscape columns at a readable size (width units)
CHART_COLS, CHART_ROWS = 11, 24
MAX_ROW_LINES = 3     # a wrapped row is at most this many lines tall


def _x(text: Any) -> str:
    return escape(_XML_ILLEGAL.sub("", str(text)))


def col_letter(n: int) -> str:
    return ox.column(n)


# ------------------------------------------------------------------------------ styles

class Styles:
    """Cell formats registered as they are used; ``xml()`` writes the styles part."""

    FONTS = {"body": (False, False, 10.5, BODY, False), "bold": (True, False, 10.5, INK, False),
             "note": (False, True, 9.5, MUTED, False), "title": (True, False, 15, INK, False),
             "head": (True, False, 10.5, "FFFFFF", False), "link": (False, False, 10.5, LINK, True),
             "label": (False, False, 10.5, MUTED, False), "h2": (True, False, 12, INK, False),
             "figure": (True, False, 12, INK, False)}
    FILLS = {"none": None, "head": NAVY, "zebra": ZEBRA, "total": TOTAL_FILL}
    BORDERS = {"none": "", "row": f'<bottom style="thin"><color rgb="FF{RULE}"/></bottom>',
               "head": f'<bottom style="medium"><color rgb="FF{INK}"/></bottom>',
               "total": (f'<top style="thin"><color rgb="FF{MUTED}"/></top>'
                         f'<bottom style="double"><color rgb="FF{INK}"/></bottom>')}
    BUILTIN = {"general": 0, "int": 3, "text": 49}
    CUSTOM = {"dec1": "#,##0.0", "dec2": "#,##0.00", "dec3": "#,##0.000",
              "dec4": "#,##0.0000", "money": "#,##0.00;-#,##0.00",
              "money$": '"$"#,##0.00;-"$"#,##0.00', "pct": "0.0%", "date": "d mmm yyyy"}

    def __init__(self) -> None:
        self.xfs: list[tuple] = []
        self.at: dict[tuple, int] = {}
        self.get()   # 0: the body text every unstyled cell has

    def get(self, font: str = "body", fill: str = "none", border: str = "none",
            fmt: str = "general", wrap: bool = False, h: str = "", v: str = "center",
            indent: int = 0) -> int:
        key = (font, fill, border, fmt, wrap, h, v, indent)
        if key not in self.at:
            self.at[key] = len(self.xfs)
            self.xfs.append(key)
        return self.at[key]

    def xml(self) -> str:
        fonts = list(self.FONTS)
        fills = list(self.FILLS)
        borders = list(self.BORDERS)
        custom = list(self.CUSTOM)
        font_xml = "".join(
            f'<font>{"<b/>" if b else ""}{"<i/>" if i else ""}{"<u/>" if u else ""}'
            f'<sz val="{sz}"/><color rgb="FF{c}"/><name val="{FONT}"/><family val="2"/></font>'
            for b, i, sz, c, u in (self.FONTS[f] for f in fonts))
        fill_xml = ('<fill><patternFill patternType="none"/></fill>'
                    '<fill><patternFill patternType="gray125"/></fill>' + "".join(
                        f'<fill><patternFill patternType="solid"><fgColor rgb="FF{self.FILLS[f]}"/>'
                        '<bgColor indexed="64"/></patternFill></fill>'
                        for f in fills if self.FILLS[f]))
        fill_id = {f: (0 if not self.FILLS[f] else 2 + [g for g in fills if self.FILLS[g]]
                       .index(f)) for f in fills}
        border_xml = "".join(
            f"<border><left/><right/>{self._top(self.BORDERS[b])}{self._bottom(self.BORDERS[b])}"
            "<diagonal/></border>" for b in borders)
        nf_id = {**self.BUILTIN, **{k: 164 + i for i, k in enumerate(custom)}}
        nf_xml = "".join(f'<numFmt numFmtId="{164 + i}" formatCode={quoteattr(self.CUSTOM[k])}/>'
                         for i, k in enumerate(custom))
        xf_xml = []
        for font, fill, border, fmt, wrap, h, v, indent in self.xfs:
            align = (f'<alignment{f" horizontal={quoteattr(h)}" if h else ""} '
                     f'vertical="{v}"{" wrapText=\"1\"" if wrap else ""}'
                     f'{f" indent={quoteattr(str(indent))}" if indent else ""}/>')
            xf_xml.append(
                f'<xf numFmtId="{nf_id[fmt]}" fontId="{fonts.index(font)}" '
                f'fillId="{fill_id[fill]}" borderId="{borders.index(border)}" xfId="0" '
                'applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" '
                f'applyAlignment="1">{align}</xf>')
        return (f'{XML}<styleSheet xmlns="{NS}"><numFmts count="{len(custom)}">{nf_xml}'
                f'</numFmts><fonts count="{len(fonts)}">{font_xml}</fonts>'
                f'<fills count="{2 + sum(1 for f in fills if self.FILLS[f])}">{fill_xml}</fills>'
                f'<borders count="{len(borders)}">{border_xml}</borders>'
                '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
                f'</cellStyleXfs><cellXfs count="{len(self.xfs)}">{"".join(xf_xml)}</cellXfs>'
                '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/>'
                "</cellStyles></styleSheet>")

    @staticmethod
    def _top(spec: str) -> str:
        m = re.search(r"<top[^>]*>.*?</top>", spec)
        return m.group(0) if m else "<top/>"

    @staticmethod
    def _bottom(spec: str) -> str:
        m = re.search(r"<bottom[^>]*>.*?</bottom>", spec)
        return m.group(0) if m else "<bottom/>"


# ------------------------------------------------------------------------------ sheets

class Sheet:
    """One worksheet being written: rows of cells, widths, merges, links, freeze, filter."""

    def __init__(self, name: str, styles: Styles, *, grid: bool = True) -> None:
        self.name = name
        self.st = styles
        self.grid = grid
        self.rows: dict[int, list[str]] = {}
        self.heights: dict[int, float] = {}
        self.widths: dict[int, float] = {}
        self.merges: list[str] = []
        self.links: list[tuple[str, Optional[str], Optional[str]]] = []  # ref, url, location
        self.freeze: Optional[tuple[int, int]] = None   # (rows, cols) above/left frozen
        self.filter: Optional[str] = None
        self.print_rows: Optional[tuple[int, int]] = None
        self.fit_width = True
        self.pages_wide = 1
        self.drawing: Optional[str] = None
        self.document = False   # declared in the file: laid out as text, not as a table

    def text(self, r: int, c: int, value: Any, style: int = 0) -> None:
        s = f' s="{style}"' if style else ""
        self.rows.setdefault(r, []).append(
            f'<c r="{col_letter(c)}{r}"{s} t="inlineStr"><is><t xml:space="preserve">'
            f"{_x(value)}</t></is></c>")

    def number(self, r: int, c: int, value: str, style: int = 0) -> None:
        s = f' s="{style}"' if style else ""
        self.rows.setdefault(r, []).append(f'<c r="{col_letter(c)}{r}"{s}><v>{value}</v></c>')

    def formula(self, r: int, c: int, formula: str, cached: Optional[str], style: int) -> None:
        v = f"<v>{cached}</v>" if cached is not None else ""
        self.rows.setdefault(r, []).append(
            f'<c r="{col_letter(c)}{r}" s="{style}"><f>{_x(formula)}</f>{v}</c>')

    def blank(self, r: int, c: int, style: int) -> None:
        if style:
            self.rows.setdefault(r, []).append(f'<c r="{col_letter(c)}{r}" s="{style}"/>')

    def width(self, c: int, chars: float) -> None:
        self.widths[c] = max(self.widths.get(c, 0), chars)

    def xml(self, rels_id_of_link: Mapping[int, str]) -> str:
        views = f'<sheetView workbookViewId="0"{"" if self.grid else " showGridLines=\"0\""}'
        if self.freeze and (self.freeze[0] or self.freeze[1]):
            fr, fc = self.freeze
            top = f"{col_letter(fc)}{fr + 1}"
            pane = "bottomRight" if fr and fc else "bottomLeft" if fr else "topRight"
            split = (f' xSplit="{fc}"' if fc else "") + (f' ySplit="{fr}"' if fr else "")
            views += (f'><pane{split} topLeftCell="{top}" activePane="{pane}" state="frozen"/>'
                      f'<selection pane="{pane}" activeCell="{top}" sqref="{top}"/></sheetView>')
        else:
            views += "/>"
        fit = '<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>' if self.fit_width else ""
        cols = "".join(f'<col min="{c + 1}" max="{c + 1}" width="{w:.1f}" customWidth="1"/>'
                       for c, w in sorted(self.widths.items()))
        body = []
        for r in sorted(self.rows):
            ht = f' ht="{self.heights[r]:.1f}" customHeight="1"' if r in self.heights else ""
            cells = sorted(self.rows[r], key=lambda x: _col_index(x))
            body.append(f'<row r="{r}"{ht}>{"".join(cells)}</row>')
        for r in sorted(set(self.heights) - set(self.rows)):
            body.append(f'<row r="{r}" ht="{self.heights[r]:.1f}" customHeight="1"/>')
        body.sort(key=lambda x: int(re.match(r'<row r="(\d+)"', x).group(1)))  # type: ignore[union-attr]
        merges = (f'<mergeCells count="{len(self.merges)}">'
                  + "".join(f'<mergeCell ref="{m}"/>' for m in self.merges) + "</mergeCells>"
                  if self.merges else "")
        links = ""
        if self.links:
            items = []
            for i, (ref, url, loc) in enumerate(self.links):
                if url is not None:
                    items.append(f'<hyperlink ref="{ref}" r:id="{rels_id_of_link[i]}"/>')
                else:
                    items.append(f'<hyperlink ref="{ref}" location={quoteattr(loc or "")}/>')
            links = f"<hyperlinks>{''.join(items)}</hyperlinks>"
        filt = f'<autoFilter ref="{self.filter}"/>' if self.filter else ""
        page = ('<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" '
                'footer="0.3"/><pageSetup orientation="landscape" pageOrder="overThenDown"'
                + (f' fitToWidth="{self.pages_wide}" fitToHeight="0"' if self.fit_width
                   else "") + "/>"
                f'<headerFooter><oddFooter>&amp;L&amp;8{_x(self.name.replace("&", "&&"))}&amp;R&amp;8Page &amp;P of '
                "&amp;N</oddFooter></headerFooter>")
        drawing = '<drawing r:id="rIdD"/>' if self.drawing else ""
        return (f'{XML}<worksheet xmlns="{NS}" xmlns:r="{NS_R}">{fit}<sheetViews>{views}'
                f'</sheetViews><sheetFormatPr defaultRowHeight="15"/>'
                + (f"<cols>{cols}</cols>" if cols else "")
                + f"<sheetData>{''.join(body)}</sheetData>{filt}{merges}{links}{page}{drawing}"
                "</worksheet>")


def _col_index(cell_xml: str) -> int:
    m = re.match(r'<c r="([A-Z]+)', cell_xml)
    n = 0
    for ch in m.group(1) if m else "A":
        n = n * 26 + ord(ch) - 64
    return n


def _lines(text: str, width: float) -> int:
    """Lines ``text`` takes wrapped in a column ``width`` characters wide (Calibri 10.5
    fits about 1.15 of its characters per width unit)."""
    per = max(int(width * 1.15) - 1, 8)
    return sum(max(1, math.ceil(len(part) / per)) for part in (text.splitlines() or [""]))


# ------------------------------------------------------------------------------ cells

def _number_fmt(col: Mapping[str, Any], rows: Sequence[Sequence[Any]], c: int) -> str:
    t = col.get("type")
    if t == "money":
        return "money$" if col.get("symbol") == "$" and not col.get("currency") else "money"
    if t == "percent":
        return "pct"
    if t == "integer":
        return "int"
    places = 0
    for r in rows:
        cell = r[c] if c < len(r) else None
        if rm.is_number_cell(cell) and "." in cell:
            frac = cell.split(".", 1)[1]
            places = max(places, len(frac.rstrip("0")) if len(frac) > 2 else len(frac))
    places = min(places, 4)
    return "int" if places == 0 else "dec2" if places <= 2 else f"dec{places}"


def header_text(col: Mapping[str, Any]) -> str:
    name = str(col.get("name") or "")
    cur = col.get("currency")
    if col.get("type") == "money" and cur and cur.lower() not in name.lower():
        return f"{name} ({cur})"
    return name


def _write_table(sh: Sheet, top: int, sec: Mapping[str, Any], *, zebra: bool = True
                 ) -> tuple[int, int]:
    """The section's header at row ``top``, its rows and its total row; returns
    (last row written, header row)."""
    st = sh.st
    cols = list(sec.get("columns") or ())
    rows = [list(r) for r in sec.get("rows") or ()]
    fmts = [_number_fmt(col, rows, c) if col.get("type") in rm.NUMERIC else "" for c, col
            in enumerate(cols)]
    widths: list[float] = []
    wrap: list[bool] = []
    for c, col in enumerate(cols):
        shown = [rm.shown(r[c] if c < len(r) else None, col) for r in rows]
        longest = max((max((len(p) for p in s.splitlines()), default=0) for s in shown),
                      default=0)
        head = header_text(col)
        head_word = max((len(w) for w in head.split()), default=0)
        t = col.get("type")
        if t in rm.NUMERIC:
            w = max(longest + 3, head_word + 2, 10)
        elif t == "date":
            w = max(13, head_word + 2)
        else:
            w = max(longest + 2, head_word + 2, 10)
        w = min(max(w, min(len(head) + 2, 18)), WRAP_AT + 2)
        widths.append(w)
        wrap.append(t in ("text", "link", "id") and longest > WRAP_AT)
        sh.width(c, w)
    # the header: wrapped, as tall as its longest name needs
    head_lines = max((_lines(header_text(col), widths[c]) for c, col in enumerate(cols)),
                     default=1)
    sh.heights[top] = 16.0 * head_lines + 8
    for c, col in enumerate(cols):
        h = "right" if col.get("type") in rm.NUMERIC else "left"
        sh.text(top, c, header_text(col), st.get("head", "head", "head", wrap=True, h=h,
                                                  indent=1))
    r = top
    for i, row in enumerate(rows):
        r = top + 1 + i
        fill = "zebra" if zebra and i % 2 == 1 else "none"
        tall = 1
        for c, col in enumerate(cols):
            cell = row[c] if c < len(row) else None
            t = col.get("type")
            if cell is None:
                sh.blank(r, c, st.get(fill=fill, border="row", v="top"))
                continue
            if isinstance(cell, Mapping):
                sh.text(r, c, cell.get("text") or cell.get("url"),
                        st.get("link", fill, "row", wrap=wrap[c], v="top"))
                sh.links.append((f"{col_letter(c)}{r}", str(cell.get("url")), None))
                tall = max(tall, _lines(str(cell.get("text") or ""), widths[c]) if wrap[c] else 1)
                continue
            if t in rm.NUMERIC and rm.is_number_cell(cell):
                sh.number(r, c, cell, st.get(fill=fill, border="row", fmt=fmts[c], v="top",
                                             h="right", indent=1))
            elif t == "date" and rm.iso_day(cell):
                day = dt.date.fromisoformat(rm.iso_day(cell))  # type: ignore[arg-type]
                sh.number(r, c, str((day - dt.date(1899, 12, 30)).days),
                          st.get(fill=fill, border="row", fmt="date", h="left", v="top",
                                 indent=1))
            else:
                text = str(cell)
                fmt = "text" if t == "id" else "general"
                sh.text(r, c, text, st.get(fill=fill, border="row", fmt=fmt, wrap=wrap[c],
                                           v="top", h="left", indent=1))
                if wrap[c]:
                    tall = max(tall, _lines(text, widths[c]))
        if tall > 1:
            # a long note shows its first lines and the row keeps a readable height; the
            # whole text is in the cell (the formula bar, or a taller row, shows all of it)
            sh.heights[r] = 15.0 * min(tall, MAX_ROW_LINES) + 4
    last = r
    totals = {int(k): v for k, v in (sec.get("totals") or {}).items()}
    if totals and rows:
        tr = last + 1
        label_col = next((c for c in range(len(cols)) if c not in totals), None)
        for c, col in enumerate(cols):
            if c in totals:
                ref = f"{col_letter(c)}{top + 1}:{col_letter(c)}{last}"
                sh.formula(tr, c, f"SUBTOTAL(109,{ref})", totals[c],
                           st.get("bold", "total", "total", fmt=fmts[c] or "dec2", h="right",
                                  indent=1))
            elif c == label_col:
                sh.text(tr, c, "Total", st.get("bold", "total", "total"))
            else:
                sh.blank(tr, c, st.get("bold", "total", "total"))
        sh.heights[tr] = 20.0
        last = tr
    return last, top


def _title_rows(sh: Sheet, title: str, note: str, span: int) -> int:
    """Title (row 1) and a wrapped note under it across the table's width; returns the
    next free row."""
    st = sh.st
    r = 1
    if title:
        sh.text(r, 0, title, st.get("title"))
        sh.heights[r] = 24.0
        r += 1
    if note:
        sh.text(r, 0, note, st.get("note", wrap=True, v="top"))
        width = sum(sh.widths.get(c, 10) for c in range(max(span, 1)))
        if span > 1:
            sh.merges.append(f"A{r}:{col_letter(span - 1)}{r}")
        sh.heights[r] = 14.0 * _lines(note, max(width, 30)) + 4
        r += 1
    return r


# ------------------------------------------------------------------------------ tabs

DOCUMENT_NAME = "PLX_Document"   # sheet-scoped defined name marking a document sheet


def _short_tab(text: str) -> str:
    """A tab name of at most 31 characters made of whole words: the first clause when the
    text has one (before a dash, colon, comma or bracket), else the words that fit, and a
    trailing ellipsis when words were left out (the full title is inside the sheet)."""
    clause = re.split(r"\s+[-\u2013\u2014]\s+|[:;,(\[]", text, maxsplit=1)[0].strip()
    if 8 <= len(clause) <= 31:
        return clause
    words, out = clause.split(), ""
    for w in words:
        nxt = f"{out} {w}".strip()
        if len(nxt) > 30:
            break
        out = nxt
    return (out or clause[:30]) + "\u2026"


def _tab_name(raw: str, fallback: str, used: set[str]) -> str:
    text = re.sub(r"\s+", " ", _BAD_SHEET.sub(" ", _XML_ILLEGAL.sub("", raw or ""))).strip(" '-")
    if text.lower() in ("history",):
        text += " Data"
    if len(text) > 31:
        text = _short_tab(text)
    base = text or fallback
    name, n = base, 2
    while name.lower() in used:
        suffix = f" ({n})"
        name = base[:31 - len(suffix)].rstrip(" ,;:-'") + suffix
        n += 1
    used.add(name.lower())
    return name


def _section_tab(sec: Mapping[str, Any], name: str, st: Styles) -> Sheet:
    sh = Sheet(name, st)
    cols = list(sec.get("columns") or ())
    # widths first (the note wraps across them), then the rows
    probe = Sheet(name, Styles())
    _write_table(probe, 1, sec)
    sh.widths = dict(probe.widths)
    note = str(sec.get("note") or "")
    if sec.get("totals_note"):
        note = (note + " " if note else "") + str(sec["totals_note"])
    top = _title_rows(sh, str(sec.get("title") or sec.get("name") or ""), note, len(cols))
    last, head = _write_table(sh, top, sec)
    n_rows = len(sec.get("rows") or ())
    key_col = 1 if len(cols) > 6 and cols and cols[0].get("type") in ("id", "text") else 0
    sh.freeze = (head, key_col)
    if n_rows:
        sh.filter = f"A{head}:{col_letter(max(len(cols) - 1, 0))}{head + n_rows}"
    sh.print_rows = (head, head)
    # printed: one page wide when it fits a page at a readable size, else as few pages
    # wide as keep it readable (header row repeated on each)
    sh.pages_wide = max(1, math.ceil(sum(sh.widths.values()) / PAGE_CHARS))
    return sh


CATEGORY_KINDS = frozenset({"bar", "pie", "donut", "funnel"})


def _chart_tab(chart: Mapping[str, Any], name: str, st: Styles, number: int
               ) -> tuple[Sheet, list[tuple[int, str]]]:
    """A chart beside its rows; returns the sheet and its native charts' XML (chart
    number, part)."""
    sh = Sheet(name, st, grid=False)
    blocks = ox.blocks(chart) if chart.get("kind") in ox.NATIVE else []
    count = chart.get("rows") or len(chart.get("labels") or ())
    bits = [f"{count} {'row' if count == 1 else 'rows'}"]
    if chart.get("as_of"):
        day = rm.iso_day(str(chart["as_of"])[:10])
        bits.append(f"as of {rm.shown(day, {'type': 'date'})}" if day else "")
    lead = ", ".join(b for b in bits if b)
    note = [lead[:1].upper() + lead[1:] + "."]
    if chart.get("currency"):
        note.append(f"Amounts in {chart['currency']}.")
    for line in ox.provenance(chart)[1:]:
        if not line.startswith(("Statement:", "Amounts in")):
            note.append(line)
    out: list[tuple[int, str]] = []
    if not blocks:   # a heatmap, coloured table or KPI tiles: its grid as a table
        header, grid, _ = ox.colour_grid(chart)
        sec = {"columns": [rm.column(h, "text" if i == 0 else "number")
                           for i, h in enumerate(header)],
               "rows": [[rm.typed_cell(v, "text" if i == 0 else "number")
                         for i, v in enumerate(row)] for row in grid], "totals": {}}
        probe = Sheet(name, Styles())
        _write_table(probe, 1, sec)
        sh.widths = dict(probe.widths)
        if chart.get("sql"):
            note.append("The statement it was read with is on the Sources tab.")
        top = _title_rows(sh, str(chart.get("title") or name), " ".join(note), len(header))
        _write_table(sh, top, sec)
        return sh, out
    kind = chart["kind"]
    r = 1
    placed: list[tuple[int, dict[str, Any]]] = []
    left_out = 0
    trimmed_blocks = []
    for block in blocks:
        block = dict(block)
        if kind in CATEGORY_KINDS and not block.get("helper"):
            keep = [row for row in block["rows"] if any(v is not None for v in row[1:])]
            left_out += len(block["rows"]) - len(keep)
            block["rows"] = keep
        trimmed_blocks.append(block)
    if left_out:
        note.append(f"{left_out} of {count} rows have no value and are left out of the "
                    "chart.")
    if chart.get("sql"):
        note.append("The statement it was read with is on the Sources tab.")
    width_cols = max(len(b["header"]) + len((b.get("helper") or ([], []))[0])
                     for b in trimmed_blocks)
    # the rows' columns: label then values
    for b in trimmed_blocks:
        header = list(b["header"]) + list((b.get("helper") or ([], []))[0])
        for c, h in enumerate(header):
            vals = [row[c] if c < len(row) else None for row in b["rows"]]
            longest = max((len(ox.fmt(v)) for v in vals), default=0)
            sh.width(c, min(max(longest + 3, len(str(h)) + 2, 10), 34 if c == 0 else 18))
    r = _title_rows(sh, str(chart.get("title") or name), " ".join(note),
                    width_cols + CHART_COLS)
    r += 1
    money = "money" if chart.get("currency") else ""
    for b in trimmed_blocks:
        if len(trimmed_blocks) > 1:
            sh.text(r, 0, b["title"], st.get("h2"))
            r += 1
        header = list(b["header"]) + list((b.get("helper") or ([], []))[0])
        for c, h in enumerate(header):
            sh.text(r, c, h, st.get("head", "head", "head", wrap=True,
                                    h="left" if c == 0 else "right"))
        sh.heights[r] = 16.0 * max(_lines(str(h), sh.widths.get(c, 10))
                                   for c, h in enumerate(header)) + 8
        placed.append((r, b))
        helper = (b.get("helper") or ([], []))[1]
        for i, row in enumerate(b["rows"]):
            rr = r + 1 + i
            cells = list(row) + (list(helper[i]) if helper and i < len(helper) else [])
            fill = "zebra" if i % 2 == 1 else "none"
            for c, v in enumerate(cells):
                if c == 0:
                    sh.text(rr, c, v if v is not None else "", st.get(fill=fill, border="row"))
                elif v is None:
                    sh.blank(rr, c, st.get(fill=fill, border="row"))
                else:
                    fmt = money or ("int" if float(v) == int(v) else "dec2")
                    sh.number(rr, c, repr(float(v)) if isinstance(v, float) else str(v),
                              st.get(fill=fill, border="row", fmt=fmt, h="right", indent=1))
        r += len(b["rows"]) + 3
    anchors = []
    below = 0
    for i, (top, block) in enumerate(placed):
        n = number + i
        out.append((n, _readable(ox.chart_xml(chart, block, sheet=name, top=top,
                                              title=block["title"] if len(placed) > 1
                                              else None), chart, block)))
        row0 = max(top - 1, below)
        below = row0 + CHART_ROWS + 1
        anchors.append((width_cols + 1, row0, i + 1))
    sh.drawing = _drawing(anchors)
    sh.fit_width = True
    return sh, out


def _readable(xml: str, chart: Mapping[str, Any], block: Mapping[str, Any]) -> str:
    """Every category label shown (Excel otherwise skips some), turned 45 degrees when
    there are many; a value axis with no name gets the chart's currency."""
    n = len(block.get("rows") or ())
    longest = max((len(str(r[0])) for r in block.get("rows") or ()), default=0)
    turn = n > 6 and n * max(longest, 4) > 60
    rot = ('<c:txPr><a:bodyPr rot="-2700000" vert="horz"/><a:lstStyle/><a:p><a:pPr>'
           f'<a:defRPr sz="900"><a:solidFill><a:srgbClr val="{ox.AXIS_TEXT}"/></a:solidFill>'
           '</a:defRPr></a:pPr><a:endParaRPr lang="en-US"/></a:p></c:txPr>')

    def fix(m: re.Match[str]) -> str:
        ax = m.group(0)
        if turn and "<c:delete val=\"0\"/>" in ax and '<c:axPos val="b"/>' in ax:
            ax = re.sub(r"<c:txPr>.*?</c:txPr>", rot, ax, count=1, flags=re.S)
        if "<c:tickLblSkip" not in ax:
            ax = ax.replace('<c:noMultiLvlLbl val="0"/>',
                            '<c:tickLblSkip val="1"/><c:noMultiLvlLbl val="0"/>')
        return ax
    xml = re.sub(r"<c:catAx>.*?</c:catAx>", fix, xml, flags=re.S)
    ys = (chart.get("spec") or {}).get("y") or []
    axis_name = f"Amount ({chart['currency']})" if chart.get("currency") else \
        (str(ys[0]) if len(ys) == 1 else "")
    if axis_name:   # one measure split into series (by formula, by month): name its axis
        def name_axis(m: re.Match[str]) -> str:
            ax = m.group(0)
            if "<c:title>" in ax or '<c:delete val="1"/>' in ax:
                return ax
            pos = re.search(r'<c:axPos val="(\w)"/>', ax)
            title = ox._ax_title(axis_name, pos.group(1) if pos else "l")
            return re.sub(r'(<c:axPos val="\w"/>(?:<c:majorGridlines>.*?</c:majorGridlines>)?)',
                          lambda mm: mm.group(1) + title, ax, count=1, flags=re.S)
        xml = re.sub(r"<c:valAx>.*?</c:valAx>", name_axis, xml, flags=re.S)
    return xml


def _drawing(anchors: Sequence[tuple[int, int, int]]) -> str:
    items = []
    for col0, row0, i in anchors:
        items.append(
            f'<xdr:twoCellAnchor editAs="oneCell"><xdr:from><xdr:col>{col0}</xdr:col>'
            f'<xdr:colOff>0</xdr:colOff><xdr:row>{row0}</xdr:row><xdr:rowOff>0</xdr:rowOff>'
            f'</xdr:from><xdr:to><xdr:col>{col0 + CHART_COLS}</xdr:col><xdr:colOff>0'
            f'</xdr:colOff><xdr:row>{row0 + CHART_ROWS}</xdr:row><xdr:rowOff>0</xdr:rowOff>'
            f'</xdr:to><xdr:graphicFrame macro=""><xdr:nvGraphicFramePr><xdr:cNvPr '
            f'id="{i + 1}" name="Chart {i}"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr>'
            '<xdr:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/></xdr:xfrm><a:graphic>'
            f'<a:graphicData uri="{ox.NS_C}"><c:chart xmlns:c="{ox.NS_C}" r:id="rIdC{i}"/>'
            "</a:graphicData></a:graphic></xdr:graphicFrame><xdr:clientData/>"
            "</xdr:twoCellAnchor>")
    return (f'{XML}<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/'
            f'spreadsheetDrawing" xmlns:a="{ox.NS_A}" xmlns:r="{NS_R}">{"".join(items)}'
            "</xdr:wsDr>")


def _readme(book: Mapping[str, Any], tabs: Sequence[tuple[str, str, Optional[int]]],
            empty: Sequence[str], st: Styles, has_sources: bool) -> Sheet:
    sh = Sheet("Read Me", st, grid=False)
    sh.document = True
    sh.widths = {0: 30.0, 1: 22.0, 2: 62.0}
    r = 1
    title = str(book.get("title") or "Workbook")
    sh.text(r, 0, title, st.get("title"))
    sh.heights[r] = 26.0
    r += 1
    sub = str(book.get("subtitle") or "")
    if sub:
        sh.text(r, 0, sub, st.get("note", wrap=True, v="top"))
        sh.merges.append(f"A{r}:C{r}")
        sh.heights[r] = 14.0 * _lines(sub, 110) + 4
        r += 1
    if book.get("as_of"):
        sh.text(r, 0, "Data as of " + rm.shown(book["as_of"], {"type": "date"}),
                st.get("label"))
        r += 1
    for line in book.get("summary") or ():   # what the workbook finds, in the writer's words
        r += 1 if line == (book.get("summary") or [""])[0] else 0
        sh.text(r, 0, line, st.get("h2" if line == book["summary"][0] else "body", wrap=True,
                                   v="top"))
        sh.merges.append(f"A{r}:C{r}")
        sh.heights[r] = 16.0 * _lines(line, 105) + 5
        r += 1
    figures = list(book.get("figures") or ())
    # figures this workbook's own tables hold (checked: where they come from beside them),
    # then those only the answer states, under their own heading
    for heading, group in (("Key figures", [f for f in figures if f.get("basis")]),
                           ("From the answer", [f for f in figures if not f.get("basis")])):
        if not group:
            continue
        r += 1
        sh.text(r, 0, heading, st.get("h2"))
        sh.heights[r] = 20.0
        r += 1
        for f in group:
            sh.text(r, 0, f["label"], st.get("label", border="row", wrap=True))
            v, t = f.get("value"), f.get("type")
            if t in rm.NUMERIC and rm.is_number_cell(v):
                fmt = _number_fmt({"type": t}, [[v]], 0)
                shown_fmt = "money" if t == "money" else fmt
                sh.number(r, 1, v, st.get("figure", border="row", fmt=shown_fmt, h="right",
                                          indent=1))
            elif t == "date" and rm.iso_day(v):
                day = dt.date.fromisoformat(rm.iso_day(v))  # type: ignore[arg-type]
                sh.number(r, 1, str((day - dt.date(1899, 12, 30)).days),
                          st.get("figure", border="row", fmt="date", h="right", indent=1))
            else:
                sh.text(r, 1, rm.text_of(v.get("text") if isinstance(v, Mapping) else v),
                        st.get("figure", border="row", h="right", indent=1))
            unit = f.get("currency") or ""
            basis = f"= {f['basis']}" if f.get("basis") else ""
            note = " ".join(x for x in (unit, basis or f.get("note") or "") if x)
            sh.text(r, 2, note, st.get("label", border="row", wrap=True, h="left", indent=1))
            sh.heights[r] = max(19.0, 14.0 * _lines(note, 62) + 5,
                                14.0 * _lines(f["label"], 30) + 5)
            r += 1
    r += 1
    sh.text(r, 0, "Contents", st.get("h2"))
    sh.heights[r] = 20.0
    r += 1
    for tab, what, n in tabs:
        sh.text(r, 0, tab, st.get("link", border="row"))
        sh.links.append((f"A{r}", None, f"'{tab}'!A1"))
        sh.text(r, 1, "" if n is None else f"{n:,} {'row' if n == 1 else 'rows'}",
                st.get("label", border="row", h="right"))
        sh.text(r, 2, what, st.get(border="row", wrap=True, h="left", indent=1))
        sh.heights[r] = max(19.0, 14.0 * _lines(what, 62) + 5)
        r += 1
    for name in empty:
        sh.text(r, 0, name, st.get("label", border="row"))
        sh.text(r, 1, "no rows", st.get("label", border="row", h="right", indent=1))
        sh.text(r, 2, "Nothing on record for this table, so it has no tab.",
                st.get("label", border="row", wrap=True))
        r += 1
    steps = list(book.get("next_steps") or ())
    if steps:
        r += 1
        sh.text(r, 0, "What to do next", st.get("h2"))
        sh.heights[r] = 20.0
        r += 1
        for t in steps:
            sh.text(r, 0, "\u2022 " + t, st.get(wrap=True, v="top"))
            sh.merges.append(f"A{r}:C{r}")
            sh.heights[r] = 15.0 * _lines(t, 112) + 4
            r += 1
    notes = list(book.get("notes") or ())
    if notes:
        r += 1
        sh.text(r, 0, "Notes", st.get("h2"))
        sh.heights[r] = 20.0
        r += 1
        for n in notes:
            text = str(n.get("text") or "")
            style = st.get("bold", wrap=True, v="top") if n.get("heading") else \
                st.get(wrap=True, v="top")
            sh.text(r, 0, text, style)
            sh.merges.append(f"A{r}:C{r}")
            sh.heights[r] = 15.0 * _lines(text, 112) + 4
            r += 1
    if has_sources:
        r += 1
        sh.text(r, 0, "Where the numbers come from: the Sources tab lists each table and chart "
                "with its row count, its as-of date and the statement it was read with.",
                st.get("note", wrap=True))
        sh.merges.append(f"A{r}:C{r}")
        sh.heights[r] = 30.0
    sh.fit_width = True
    return sh


def _sources_tab(sources: Sequence[Mapping[str, Any]], st: Styles) -> Sheet:
    sec = {"columns": [rm.column("Item"), rm.column("Rows", "integer"),
                       rm.column("As of", "date"), rm.column("Measure"),
                       rm.column("Statement")],
           "rows": [[rm.text_of(s.get("item")), rm.typed_cell(s.get("records"), "integer"),
                     rm.iso_day(str(s.get("as_of") or "")[:10]), rm.text_of(s.get("measure")) or None,  # guard-ok: ISO date prefix YYYY-MM-DD
                     rm.text_of(s.get("statement")) or None] for s in sources],
           "totals": {}}
    sh = Sheet("Sources", st)
    probe = Sheet("Sources", Styles())
    _write_table(probe, 1, sec)
    sh.widths = dict(probe.widths)
    sh.widths[4] = 100.0
    top = _title_rows(sh, "Sources", "Each table and chart in this workbook, read again as you "
                      "when it was made, and the statement it was read with.", 5)
    _write_table(sh, top, sec, zebra=False)
    sh.freeze = (top, 0)
    sh.fit_width = True
    return sh


# ------------------------------------------------------------------------------ the book

def workbook(book: Mapping[str, Any], placed: Any = None) -> bytes:
    """The house-style .xlsx of a ``report_model`` book; ``placed``
    (``file_measure.Placement``) is told each chart drawn, in the book's order: a native
    chart over its rows, else its rows as a coloured table."""
    st = Styles()
    used: set[str] = {"read me", "sources"}
    tabs: list[Sheet] = []
    listing: list[tuple[str, str, Optional[int]]] = []
    empty: list[str] = []
    for i, sec in enumerate(book.get("sections") or (), 1):
        label = str(sec.get("name") or sec.get("title") or f"Table {i}")
        if not sec.get("rows") and not sec.get("columns"):
            continue
        if not sec.get("rows"):
            empty.append(label)
            continue
        name = _tab_name(label, f"Table {i}", used)
        tabs.append(_section_tab(sec, name, st))
        what = str(sec.get("title") or "")
        if what.strip().lower() == name.lower():
            what = ""
        note = str(sec.get("note") or "")
        listing.append((name, what or note[:160], len(sec["rows"])))
    chart_parts: list[tuple[int, int, str]] = []   # (tab index, chart number, xml)
    number = 1
    for i, chart in enumerate(book.get("charts") or (), 1):
        title = str(chart.get("title") or f"Chart {i}")
        name = _tab_name(f"Chart - {title}", f"Chart {i}", used)
        sh, parts = _chart_tab(chart, name, st, number)
        if placed is not None:
            placed.chart(i - 1, drawn=True, as_table=not parts)
        for n, xml in parts:
            chart_parts.append((len(tabs), n, xml))
        number += len(parts)
        tabs.append(sh)
        listing.append((name, title, None))
    sources = list(book.get("sources") or ())
    readme = _readme(book, listing, empty, st, bool(sources))
    sheets = [readme, *tabs]
    if sources:
        sheets.append(_sources_tab(sources, st))
    return _package(sheets, chart_parts, st, str(book.get("title") or ""))


def _package(sheets: Sequence[Sheet], chart_parts: Sequence[tuple[int, int, str]],
             st: Styles, title: str) -> bytes:
    parts: dict[str, Any] = {}
    overrides = {"/xl/workbook.xml": "application/vnd.openxmlformats-officedocument."
                 "spreadsheetml.sheet.main+xml",
                 "/xl/styles.xml": "application/vnd.openxmlformats-officedocument."
                 "spreadsheetml.styles+xml",
                 "/docProps/core.xml": "application/vnd.openxmlformats-package.core-properties+xml"}
    defined = []
    for i, sh in enumerate(sheets, 1):
        rels: list[tuple[str, str, str]] = []
        rid_of: dict[int, str] = {}
        for k, (_ref, url, _loc) in enumerate(sh.links):
            if url is not None:
                rid_of[k] = f"rIdL{k}"
        if sh.drawing:
            parts[f"xl/drawings/drawing{i}.xml"] = sh.drawing
            overrides[f"/xl/drawings/drawing{i}.xml"] = ox.DRAWING_CT
            rels.append(("rIdD", "drawing", f"../drawings/drawing{i}.xml"))
            mine = [(n, xml) for tab, n, xml in chart_parts if tab + 2 == i]
            parts[f"xl/drawings/_rels/drawing{i}.xml.rels"] = ox.rels(
                [(f"rIdC{j}", "chart", f"../charts/chart{n}.xml") for j, (n, _) in
                 enumerate(mine, 1)])
            for n, xml in mine:
                parts[f"xl/charts/chart{n}.xml"] = xml
                overrides[f"/xl/charts/chart{n}.xml"] = ox.CT_CHART
        parts[f"xl/worksheets/sheet{i}.xml"] = sh.xml(rid_of)
        overrides[f"/xl/worksheets/sheet{i}.xml"] = ox.SHEET_CT
        link_rels = "".join(
            f'<Relationship Id="{rid_of[k]}" Type="{ox.REL}/hyperlink" '
            f'Target={quoteattr(str(sh.links[k][1]))} TargetMode="External"/>'
            for k in sorted(rid_of))
        if rels or link_rels:
            body = "".join(f'<Relationship Id="{a}" Type="{ox.REL}/{b}" Target="{c}"/>'
                           for a, b, c in rels)
            parts[f"xl/worksheets/_rels/sheet{i}.xml.rels"] = (
                f'{XML}<Relationships xmlns="{ox.PKG_REL}">{body}{link_rels}</Relationships>')
        if sh.print_rows:
            a, b = sh.print_rows
            q = _x(sh.name.replace("'", "''"))
            # the header row on every printed page, and the key column too when it is frozen
            key = f"'{q}'!$A:${col_letter(sh.freeze[1] - 1)}," if sh.freeze and sh.freeze[1] \
                else ""
            defined.append(f'<definedName name="_xlnm.Print_Titles" localSheetId="{i - 1}">'
                           f"{key}'{q}'!${a}:${b}</definedName>")
        if sh.document:   # the file says this sheet is text (``DOCUMENT_NAME``), not a table
            defined.append(f'<definedName name="{DOCUMENT_NAME}" localSheetId="{i - 1}">'
                           f"'{_x(sh.name.replace(chr(39), chr(39) * 2))}'!$A$1</definedName>")
        if sh.filter:
            q = sh.name.replace("'", "''")
            ref = re.sub(r"([A-Z]+)(\d+)", r"$\1$\2", sh.filter)
            defined.append(f'<definedName name="_xlnm._FilterDatabase" localSheetId="{i - 1}" '
                           f"hidden=\"1\">'{_x(q)}'!{ref}</definedName>")
    listed = "".join(f'<sheet name={quoteattr(_XML_ILLEGAL.sub("", sh.name)[:31])} '
                     f'sheetId="{i}" r:id="rId{i}"/>' for i, sh in enumerate(sheets, 1))
    has_formulas = any("<f>" in str(v) for k, v in parts.items() if k.startswith("xl/worksheets"))
    parts["xl/workbook.xml"] = (
        f'{XML}<workbook xmlns="{NS}" xmlns:r="{NS_R}"><bookViews><workbookView '
        f'activeTab="0"/></bookViews><sheets>{listed}</sheets>'
        + (f"<definedNames>{''.join(defined)}</definedNames>" if defined else "")
        + ('<calcPr calcId="191029" fullCalcOnLoad="1"/>' if has_formulas else "")
        + "</workbook>")
    parts["xl/_rels/workbook.xml.rels"] = ox.rels(
        [(f"rId{i}", "worksheet", f"worksheets/sheet{i}.xml") for i in range(1, len(sheets) + 1)]
        + [(f"rId{len(sheets) + 1}", "styles", "styles.xml")])
    parts["xl/styles.xml"] = st.xml()
    parts["docProps/core.xml"] = (
        f'{XML}<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/'
        'metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{_x(title)}</dc:title></cp:coreProperties>")
    parts["_rels/.rels"] = ox.rels([
        ("rId1", "officeDocument", "xl/workbook.xml"),
        ("rId2", "http://schemas.openxmlformats.org/package/2006/relationships/metadata/"
                 "core-properties", "docProps/core.xml")])
    return ox.zip_parts({"[Content_Types].xml": ox.content_types(ox.BASE_TYPES, overrides),
                         **parts})
