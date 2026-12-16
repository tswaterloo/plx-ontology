"""A workbook opened for editing in the app's grid, and the grid's edits saved back into the
same .xlsx, stdlib only.

* ``editable(data, name)``: every sheet with each cell's own value (a number, text, true or
  false, an error), its formula (a shared formula written out for each cell it covers) and
  its cell format's index in the workbook (``xf``), every cell format as the grid draws it,
  and the sheet's layout and charts as ``xlsx_grid.read`` lays them out (the one reader of
  how a workbook looks), each chart series with the cell ranges it plots so the grid redraws
  it as cells change. Nothing is cut: every cell of every sheet is in it.
* ``save(data, name, edit)``: the file with the edits in it. The package is patched part by
  part, never rebuilt: a part no edit touches is copied byte for byte, so the workbook's
  own formatting, charts, pictures, macros and anything this module does not know stay as
  the file had them. A changed sheet's cells are written from the grid's final state, each
  keeping the cell format it carries (a cell copied, sorted or moved takes its format
  along); a cell whose value and formula did not change is copied as it was (rich text and
  array formulas kept). Rows and columns inserted or deleted (``ops``, in the order made,
  undo included) move everything that points at cells and that the grid does not hold:
  merged cells, conditional formats, validations, links, comments, tables, defined names,
  print areas, drawings' anchors and charts' ranges, on every sheet that names the changed
  one. Each chart's cached points are written from the new values so a preview that does
  not calculate shows them; Excel calculates the whole workbook on opening
  (``fullCalcOnLoad``) and rebuilds its calculation chain (removed).

What is refused is said (``EditRefused``: a code and a sentence the person reads): an
unknown edit, a sheet name Excel would not take, a cell past Excel's grid, a file this does
not open, an edit that changes nothing (``unchanged``: no version is made of it). What a save cannot carry (a cell's formatting changed in the grid) is said in the
result's ``notes``, never dropped silently.
"""
from __future__ import annotations

import io
import json
import math
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional
from xml.etree import ElementTree as ET

from operating import xlsx_grid as grid

M = grid.M
R = grid.R
PR = grid.PR
XDR = grid.XDR
C = grid.C
X = "{urn:schemas-microsoft-com:office:excel}"
XML_NS = "http://www.w3.org/XML/1998/namespace"
MAIN = M[1:-1]
REL_NS = R[1:-1]
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
WS_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
WS_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
MAX_ROWS, MAX_COLS = 1_048_576, 16_384
MAX_TEXT = 32_767          # Excel's longest cell text
MAX_FORMULA = 8_192        # Excel's longest formula
EDITABLE = frozenset({"xlsx", "xlsm"})
# CT_Worksheet's child order (ECMA-376 18.3.1.99): a part added goes in its place
SHEET_ORDER = ("sheetPr dimension sheetViews sheetFormatPr cols sheetData sheetCalcPr "
               "sheetProtection protectedRanges scenarios autoFilter sortState dataConsolidate "
               "customSheetViews mergeCells phoneticPr conditionalFormatting dataValidations "
               "hyperlinks printOptions pageMargins pageSetup headerFooter rowBreaks colBreaks "
               "customProperties cellWatches ignoredErrors smartTags drawing legacyDrawing "
               "legacyDrawingHF drawingHF picture oleObjects controls webPublishItems "
               "tableParts extLst").split()
_BAD_NAME = re.compile(r"[\[\]:*?/\\]")
_NEW_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ERRORS = frozenset("#NULL! #DIV/0! #VALUE! #REF! #NAME? #NUM! #N/A #GETTING_DATA #SPILL! "
                    "#CALC!".split())
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


class EditRefused(ValueError):
    """The edit is not saved: ``code`` and a sentence the person reads."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def kind(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


# ------------------------------------------------------------------- references

def col_name(c: int) -> str:
    out = ""
    c += 1
    while c:
        c, rem = divmod(c - 1, 26)
        out = chr(65 + rem) + out
    return out


def col_of(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + ord(ch) - 64
    return n - 1


def a1(r: int, c: int) -> str:
    return f"{col_name(c)}{r + 1}"


def parse_range(ref: str) -> tuple[int, int, int, int]:
    """(r1, c1, r2, c2), 0-based, of ``A1`` or ``A1:B9``."""
    a, _, b = ref.replace("$", "").partition(":")
    r1, c1 = grid._col_index(a)
    r2, c2 = grid._col_index(b or a)
    return min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)


def range_ref(r1: int, c1: int, r2: int, c2: int) -> str:
    return a1(r1, c1) if (r1, c1) == (r2, c2) else f"{a1(r1, c1)}:{a1(r2, c2)}"


def quote_sheet(name: str) -> str:
    plain = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name) and \
        not re.fullmatch(r"[A-Za-z]{1,3}[0-9]+", name) and name.upper() not in ("TRUE", "FALSE")
    return name if plain else "'" + name.replace("'", "''") + "'"


def unquote_sheet(text: str) -> str:
    return text[1:-1].replace("''", "'") if text.startswith("'") else text


# a reference in a formula: an optional sheet, then a cell, a cell range, a column range or
# a row range; never part of a longer word, a function's name or a sheet prefix
_REF = re.compile(
    r"(?<![\w.$'!\"])"
    r"(?:(?P<sheet>'(?:[^']|'')+'|[A-Za-z_À-￿][\w.À-￿]*)!)?"
    r"(?:(?P<c1>\$?[A-Za-z]{1,3})(?P<r1>\$?[0-9]+)(?::(?P<c2>\$?[A-Za-z]{1,3})(?P<r2>\$?[0-9]+))?"
    r"|(?P<cc1>\$?[A-Za-z]{1,3}):(?P<cc2>\$?[A-Za-z]{1,3})"
    r"|(?P<rr1>\$?[0-9]+):(?P<rr2>\$?[0-9]+))"
    r"(?![\w(!.])")


@dataclass
class Ref:
    """A reference found in a formula: its sheet (None: the formula's own) and its corners,
    0-based; a column range has rows None, a row range columns None. ``abs_*``: the ``$``."""
    sheet: Optional[str]
    r1: Optional[int]
    c1: Optional[int]
    r2: Optional[int]
    c2: Optional[int]
    absr: tuple[bool, bool] = (False, False)
    absc: tuple[bool, bool] = (False, False)
    single: bool = False

    def text(self, sheet: Optional[str]) -> str:
        pre = f"{quote_sheet(sheet)}!" if sheet is not None else ""

        def cell(r: int, c: int, ar: bool, ac: bool) -> str:
            return f"{'$' if ac else ''}{col_name(c)}{'$' if ar else ''}{r + 1}"
        if self.r1 is None:
            return (f"{pre}{'$' if self.absc[0] else ''}{col_name(self.c1)}:"
                    f"{'$' if self.absc[1] else ''}{col_name(self.c2)}")
        if self.c1 is None:
            return (f"{pre}{'$' if self.absr[0] else ''}{self.r1 + 1}:"
                    f"{'$' if self.absr[1] else ''}{self.r2 + 1}")
        first = cell(self.r1, self.c1, self.absr[0], self.absc[0])
        if self.single:
            return pre + first
        return f"{pre}{first}:{cell(self.r2, self.c2, self.absr[1], self.absc[1])}"


def _ref_of(m: re.Match) -> Optional[Ref]:
    sheet = unquote_sheet(m.group("sheet")) if m.group("sheet") else None
    try:
        if m.group("c1"):
            r1, c1 = int(m.group("r1").lstrip("$")) - 1, col_of(m.group("c1").lstrip("$"))
            single = m.group("c2") is None
            r2 = r1 if single else int(m.group("r2").lstrip("$")) - 1
            c2 = c1 if single else col_of(m.group("c2").lstrip("$"))
            if not (0 <= r1 < MAX_ROWS and 0 <= r2 < MAX_ROWS and 0 <= c1 < MAX_COLS
                    and 0 <= c2 < MAX_COLS):
                return None
            return Ref(sheet, r1, c1, r2, c2,
                       (m.group("r1").startswith("$"), (m.group("r2") or "").startswith("$")),
                       (m.group("c1").startswith("$"), (m.group("c2") or "").startswith("$")),
                       single)
        if m.group("cc1"):
            c1, c2 = col_of(m.group("cc1").lstrip("$")), col_of(m.group("cc2").lstrip("$"))
            if not (0 <= c1 < MAX_COLS and 0 <= c2 < MAX_COLS):
                return None
            return Ref(sheet, None, c1, None, c2, absc=(m.group("cc1").startswith("$"),
                                                        m.group("cc2").startswith("$")))
        r1, r2 = int(m.group("rr1").lstrip("$")) - 1, int(m.group("rr2").lstrip("$")) - 1
        if not (0 <= r1 < MAX_ROWS and 0 <= r2 < MAX_ROWS):
            return None
        return Ref(sheet, r1, None, r2, None, absr=(m.group("rr1").startswith("$"),
                                                    m.group("rr2").startswith("$")))
    except ValueError:
        return None


def rewrite_refs(formula: str, fn: Callable[[Ref, re.Match], Optional[str]]) -> str:
    """``formula`` with each reference outside its text literals replaced by ``fn(ref)``
    (None: left as it is)."""
    out, i = [], 0
    for lit in re.finditer(r'"(?:[^"]|"")*"', formula):
        out.append(_rewrite_part(formula[i:lit.start()], fn))
        out.append(lit.group(0))
        i = lit.end()
    out.append(_rewrite_part(formula[i:], fn))
    return "".join(out)


def _rewrite_part(text: str, fn: Callable[[Ref, re.Match], Optional[str]]) -> str:
    def one(m: re.Match) -> str:
        ref = _ref_of(m)
        if ref is None:
            return m.group(0)
        got = fn(ref, m)
        return m.group(0) if got is None else got
    return _REF.sub(one, text)


def shifted_formula(formula: str, dr: int, dc: int) -> str:
    """A shared formula as it reads ``dr`` rows and ``dc`` columns from its first cell: each
    relative part of each reference moved."""
    def move(ref: Ref, m: re.Match) -> Optional[str]:
        if ref.r1 is not None and dr:
            ref.r1 += 0 if ref.absr[0] else dr
            ref.r2 += 0 if ref.absr[1] or ref.single else dr
            if ref.single:
                ref.r2 = ref.r1
        if ref.c1 is not None and dc:
            ref.c1 += 0 if ref.absc[0] else dc
            ref.c2 += 0 if ref.absc[1] or ref.single else dc
            if ref.single:
                ref.c2 = ref.c1
        if min(x for x in (ref.r1, ref.r2, ref.c1, ref.c2) if x is not None) < 0:
            return "#REF!"
        return ref.text(unquote_sheet(m.group("sheet")) if m.group("sheet") else None)
    return rewrite_refs(formula, move)


# ------------------------------------------------------------------ rows and columns

@dataclass
class Axis:
    """Rows (or columns) inserted and deleted on one sheet, in the order made: ``("ins",
    at, n)`` or ``("del", at, n)``. Maps an index of the opened file to the saved one."""
    ops: list[tuple[str, int, int]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.ops)

    def map(self, i: int) -> Optional[int]:
        for op, at, n in self.ops:
            if op == "ins":
                i = i + n if i >= at else i
            elif at <= i < at + n:
                return None
            elif i >= at + n:
                i -= n
        return i

    def span(self, a: int, b: int) -> Optional[tuple[int, int]]:
        """A range's ends moved as Excel moves them (an insert inside it widens it, a delete
        shrinks it); None when every row of it is deleted."""
        for op, at, n in self.ops:
            if op == "ins":
                a, b = (a + n if a >= at else a), (b + n if b >= at else b)
            else:
                if at <= a and b < at + n:
                    return None
                a = a if a < at else (at if a < at + n else a - n)
                b = b if b < at else (at - 1 if b < at + n else b - n)
                if a > b:
                    return None
        return a, b

    def origin(self, j: int) -> Optional[int]:
        """The opened file's index of the saved file's ``j`` (None: inserted)."""
        for op, at, n in reversed(self.ops):
            if op == "ins":
                if at <= j < at + n:
                    return None
                if j >= at + n:
                    j -= n
            elif j >= at:
                j += n
        return j


@dataclass
class Moves:
    rows: Axis = field(default_factory=Axis)
    cols: Axis = field(default_factory=Axis)

    def __bool__(self) -> bool:
        return bool(self.rows) or bool(self.cols)

    def ref(self, ref: Ref) -> Optional[Ref]:
        """``ref`` moved; None when what it points at is deleted."""
        out = Ref(ref.sheet, ref.r1, ref.c1, ref.r2, ref.c2, ref.absr, ref.absc, ref.single)
        if ref.r1 is not None:
            got = self.rows.span(ref.r1, ref.r2)
            if got is None:
                return None
            out.r1, out.r2 = got
        if ref.c1 is not None:
            got = self.cols.span(ref.c1, ref.c2)
            if got is None:
                return None
            out.c1, out.c2 = got
        if ref.single and (out.r1, out.c1) != (out.r2, out.c2):
            out.single = False
        return out

    def area(self, text: str) -> Optional[str]:
        """An ``sqref`` (cell ranges separated by spaces) moved; None when all deleted."""
        kept = []
        for part in text.split():
            try:
                r1, c1, r2, c2 = parse_range(part)
            except ValueError:
                kept.append(part)
                continue
            rows, cols = self.rows.span(r1, r2), self.cols.span(c1, c2)
            if rows and cols:
                kept.append(range_ref(rows[0], cols[0], rows[1], cols[1]))
        return " ".join(kept) or None


# ------------------------------------------------------------------- XML out

def _prefixes(data: bytes) -> list[tuple[str, str]]:
    """The namespace declarations of a part, in order (prefix, uri)."""
    out: list[tuple[str, str]] = []
    for _ev, (prefix, uri) in ET.iterparse(io.BytesIO(data), events=("start-ns",)):
        if (prefix, uri) not in out:
            out.append((prefix, uri))
    return out


def _esc(text: str, attr: bool = False) -> str:
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if attr:
        text = text.replace('"', "&quot;").replace("\n", "&#10;").replace("\r", "&#13;") \
            .replace("\t", "&#9;")
    return text


def to_xml(root: ET.Element, decls: list[tuple[str, str]]) -> bytes:
    """``root`` written with the part's own prefixes (``decls``: every declaration the part
    had, kept on the root so ``mc:Ignorable`` still names declared prefixes)."""
    prefix_of: dict[str, str] = {}
    for p, uri in decls:
        prefix_of.setdefault(uri, p)
    prefix_of[XML_NS] = "xml"
    extra: list[tuple[str, str]] = []

    def qn(tag: str) -> str:
        if not tag.startswith("{"):
            return tag
        uri, local = tag[1:].split("}", 1)
        if uri not in prefix_of:
            p = f"ns{len(extra)}"
            prefix_of[uri] = p
            extra.append((p, uri))
        p = prefix_of[uri]
        return f"{p}:{local}" if p else local

    def attr_qn(name: str) -> str:
        if not name.startswith("{"):
            return name
        uri, local = name[1:].split("}", 1)
        if prefix_of.get(uri) == "":   # an attribute in the default namespace needs a prefix
            p = next((pp for pp, u in decls if u == uri and pp), None)
            if p is None:
                p = f"ns{len(extra)}"
                extra.append((p, uri))
            return f"{p}:{local}"
        return qn(name)

    parts: list[str] = []

    def walk(el: ET.Element, top: bool) -> None:
        tag = qn(el.tag)
        attrs = "".join(f' {attr_qn(k)}="{_esc(v, True)}"' for k, v in el.attrib.items())
        if top:
            parts.append(f"<{tag}\x00{attrs}")
        else:
            parts.append(f"<{tag}{attrs}")
        if len(el) or el.text:
            parts.append(">")
            if el.text:
                parts.append(_esc(el.text))
            for child in el:
                walk(child, False)
                if child.tail:
                    parts.append(_esc(child.tail))
            parts.append(f"</{tag}>")
        else:
            parts.append("/>")
    walk(root, True)
    body = "".join(parts)
    ns = "".join(f' xmlns{":" + p if p else ""}="{_esc(u, True)}"'
                 for p, u in [*decls, *extra] if u != XML_NS)
    body = body.replace("\x00", ns, 1)
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + body).encode("utf-8")


def _place(root: ET.Element, el: ET.Element, order: Iterable[str] = SHEET_ORDER) -> None:
    """``el`` put among ``root``'s children in the schema's order."""
    order = list(order)
    local = el.tag.split("}")[-1]
    at = order.index(local) if local in order else len(order)
    for i, child in enumerate(list(root)):
        name = child.tag.split("}")[-1]
        if name in order and order.index(name) > at:
            root.insert(i, el)
            return
    root.append(el)


# ------------------------------------------------------------------- reading

def _clean_text(text: str) -> str:
    """Excel's ``_xHHHH_`` escapes read as their characters."""
    return re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m.group(1), 16)), text)


@dataclass
class _Book:
    z: zipfile.ZipFile
    names: set[str]
    wb: ET.Element
    wb_rels: dict[str, tuple[str, str]]
    sheets: list[dict[str, Any]]          # {"id", "name", "path", "el", "hidden"}
    shared: list[str]
    formats: list[str]
    date1904: bool
    looks: list[dict[str, Any]] = field(default_factory=list)   # each xf as editable() gives it
    font: dict[str, Any] = field(default_factory=dict)          # the default font


def _open(data: bytes, name: str) -> _Book:
    if kind(name) not in EDITABLE:
        raise EditRefused("not_editable", "Only Excel workbooks (.xlsx, .xlsm) are edited "
                          "here; download it to change it.")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = set(z.namelist())
        if sum(i.file_size for i in z.infolist()) > grid.MOST_BYTES:
            raise EditRefused("too_large", "That workbook is larger unpacked than this grid "
                              f"holds ({grid.MOST_BYTES >> 20} MiB); download it to edit it.")
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = grid._rels(z, names, "xl/workbook.xml")
        colours = grid._Colours(grid._theme(z, names), list(grid.INDEXED))
        looks, formats, font = grid._styles(z, names, colours)
        pr = wb.find(f"{M}workbookPr")
        sheets = []
        for i, el in enumerate(wb.iterfind(f"{M}sheets/{M}sheet")):
            target = rels.get(el.get(f"{R}id") or "")
            path = target[0] if target and target[1] == "worksheet" and target[0] in names \
                else None
            sheets.append({"id": f"s{i}", "name": el.get("name") or f"Sheet{i + 1}",
                           "path": path, "el": el,
                           "hidden": el.get("state") in ("hidden", "veryHidden")})
        return _Book(z, names, wb, rels, sheets, grid._shared(z, names), formats,
                     pr is not None and pr.get("date1904") in ("1", "true"), looks, font)
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as err:
        raise EditRefused("unreadable", f"That workbook could not be opened for editing "
                          f"({type(err).__name__}); download it to open it.") from None


def _raw_cells(book: _Book, path: str) -> dict[tuple[int, int], dict[str, Any]]:
    """Every cell of a sheet as stored: ``t`` (n s b e or "" for an empty formatted cell),
    ``v``, ``f`` (the formula, a shared one written out for its cell), ``xf``, and ``el``
    (the element itself)."""
    root = ET.fromstring(book.z.read(path))
    masters: dict[str, tuple[int, int, str]] = {}
    cells: dict[tuple[int, int], dict[str, Any]] = {}
    pending: list[tuple[tuple[int, int], str]] = []
    for c in root.iter(f"{M}c"):
        try:
            r, col = grid._col_index(c.get("r") or "")
        except ValueError:
            continue
        t = c.get("t") or "n"
        v = c.findtext(f"{M}v")
        xf = int(c.get("s", "0")) if (c.get("s") or "0").isdigit() else 0
        cell: dict[str, Any] = {"t": "", "v": None, "f": None, "xf": xf, "el": c}
        if t == "s" and v is not None:
            try:
                cell.update(t="s", v=book.shared[int(v)])
            except (ValueError, IndexError):
                pass
        elif t == "inlineStr":
            cell.update(t="s", v=grid._text_of(c.find(f"{M}is")))
        elif t == "str":
            cell.update(t="s", v=v or "")
        elif t == "b":
            cell.update(t="b", v=(v or "").strip() in ("1", "true"))
        elif t == "e":
            cell.update(t="e", v=v or "#N/A")
        elif t == "d" and v:
            cell.update(t="s", v=v)
        elif v not in (None, ""):
            try:
                num = float(v)
                cell.update(t="n", v=int(num) if num.is_integer() and abs(num) < 2 ** 53
                            and "e" not in v.lower() and "." not in v else num)
            except ValueError:
                cell.update(t="s", v=v)
        if isinstance(cell["v"], str):
            cell["v"] = _clean_text(cell["v"])
        f = c.find(f"{M}f")
        if f is not None:
            if f.get("t") == "shared" and f.get("si") is not None:
                if (f.text or "").strip():
                    masters[f.get("si")] = (r, col, f.text)
                    cell["f"] = f.text
                else:
                    pending.append(((r, col), f.get("si")))
            elif f.text:
                cell["f"] = f.text
                if f.get("t") == "array":
                    cell["array"] = f.get("ref") or a1(r, col)
        cells[(r, col)] = cell
    for (r, col), si in pending:
        if si in masters:
            mr, mc, text = masters[si]
            cells[(r, col)]["f"] = shifted_formula(text, r - mr, col - mc)
    return cells


def _chart_refs(z: zipfile.ZipFile, names: set[str], drawing: str) -> list[list[dict]]:
    """For each chart of a drawing part (in ``xlsx_grid._drawings``' order and with its
    rule: a chart with no series it draws is not one), each series' ranges: its name's,
    categories' and values'."""
    rels = grid._rels(z, names, drawing)
    out = []
    for anchor in ET.fromstring(z.read(drawing)):
        if anchor.tag not in (f"{XDR}twoCellAnchor", f"{XDR}oneCellAnchor") \
                or grid._anchor(anchor) is None:
            continue
        ref = anchor.find(f".//{C}chart")
        if ref is None:
            continue
        target = rels.get(ref.get(f"{R}id") or "")
        if target is None or target[0] not in names:
            continue
        plot = ET.fromstring(z.read(target[0])).find(f"{C}chart/{C}plotArea")
        series = []
        for child in list(plot) if plot is not None else []:
            if child.tag.split("}")[-1] not in grid.CHART_KINDS:
                continue
            for ser in child.iterfind(f"{C}ser"):
                def f(path: str) -> str:
                    el = ser.find(path)
                    return (el.text or "") if el is not None else ""
                series.append({"name": f(f"{C}tx/{C}strRef/{C}f"),
                               "categories": f(f"{C}cat//{C}f") or f(f"{C}xVal//{C}f"),
                               "values": f(f"{C}val//{C}f") or f(f"{C}yVal//{C}f")})
        if series:
            out.append(series)
    return out


FILTER_OPERATORS = frozenset("equal lessThan lessThanOrEqual notEqual greaterThanOrEqual "
                             "greaterThan".split())


def _filter_columns(af: ET.Element) -> list[dict[str, Any]]:
    """An autofilter's criteria as the grid keeps them, each column counted from the filter's
    first (Excel's ``colId``): values kept (``filters``, with ``blank``) or one or two
    conditions (``customFilters``). A criterion of another kind (colours, top 10, dynamic) is
    not one the grid applies: said in ``unread``."""
    out = []
    for fc in af.iterfind(f"{M}filterColumn"):
        try:
            col = int(fc.get("colId", ""))
        except ValueError:
            continue
        item: dict[str, Any] = {"colId": col}
        flt = fc.find(f"{M}filters")
        custom = fc.find(f"{M}customFilters")
        if flt is not None:
            item["filters"] = {"filters": [f.get("val", "") for f in flt.iterfind(f"{M}filter")]}
            if flt.get("blank") in ("1", "true"):
                item["filters"]["blank"] = True
        elif custom is not None:
            conds = [{"operator": c.get("operator", "equal"), "val": c.get("val", "")}
                     for c in custom.iterfind(f"{M}customFilter")][:2]
            item["customFilters"] = {"customFilters": conds,
                                     **({"and": 1} if custom.get("and") in ("1", "true")
                                        else {})}
        else:
            item["unread"] = (list(fc)[0].tag.split("}")[-1] if len(fc) else "empty")
        out.append(item)
    return out


def _sheet_filter(z: zipfile.ZipFile, path: str) -> tuple[Optional[str], list[dict[str, Any]]]:
    af = ET.fromstring(z.read(path)).find(f"{M}autoFilter")
    return (af.get("ref"), _filter_columns(af)) if af is not None else (None, [])


def editable(data: bytes, name: str) -> dict[str, Any]:
    """The workbook opened for editing (module doc): ``{"name", "font", "styles" (by xf),
    "formats" (each xf's number format), "date1904", "active", "sheets": [{"id", "name",
    "hidden", "editable", "cells": [[r, c, t, v, f, xf]], and the layout of
    ``xlsx_grid.read`` (cols, rows, merges, freeze, charts with each series' ``refs``,
    pictures, notes, ...)}]}``."""
    book = _open(data, name)
    try:
        shown = grid.read(data, name)
    except grid.GridRefused as why:
        raise EditRefused(why.code, why.message) from None
    colours = grid._Colours(grid._theme(book.z, book.names), list(grid.INDEXED))
    styles, formats, font = grid._styles(book.z, book.names, colours)
    sheets = []
    for i, (meta, laid) in enumerate(zip(book.sheets, shown["sheets"])):
        laid = {k: v for k, v in laid.items() if k != "cells"}
        out: dict[str, Any] = {**laid, "id": meta["id"], "name": meta["name"],
                               "hidden": meta["hidden"], "editable": meta["path"] is not None,
                               "cells": [], "filter": None, "filter_columns": []}
        if meta["path"] is None:
            sheets.append(out)
            continue
        for (r, c), cell in sorted(_raw_cells(book, meta["path"]).items()):
            if cell["t"] or cell["f"] or cell["xf"]:
                out["cells"].append([r, c, cell["t"], cell["v"], cell["f"], cell["xf"]])
        out["filter"], out["filter_columns"] = _sheet_filter(book.z, meta["path"])
        unread = sorted({c["unread"] for c in out["filter_columns"] if "unread" in c})
        if unread:
            out["notes"] = [*out.get("notes", []), "This sheet's filter also has criteria the "
                            f"grid does not apply ({', '.join(unread)}); they are kept in the "
                            "file unless the filter is changed here."]
        drawings = []
        rels = grid._rels(book.z, book.names, meta["path"])
        root = ET.fromstring(book.z.read(meta["path"]))
        for d in root.iterfind(f"{M}drawing"):
            target = rels.get(d.get(f"{R}id") or "")
            if target and target[0] in book.names:
                drawings += _chart_refs(book.z, book.names, target[0])
        if len(drawings) == len(out.get("charts") or []):
            for chart, refs in zip(out["charts"], drawings):
                for s, ref in zip(chart.get("series") or [], refs):
                    s["refs"] = ref
        sheets.append(out)
    return {"name": name, "font": font, "styles": styles, "formats": formats,
            "date1904": book.date1904, "active": shown.get("active", 0), "sheets": sheets}


# ------------------------------------------------------------------- the edit

class _Formats:
    """The file's cell formats, with one added for a cell the grid gave a number format the
    file's own format lacks (a date or percent typed into a plain cell): a copy of the
    cell's format with that number format, added once per pair and written to
    ``xl/styles.xml`` only when one was added."""

    def __init__(self, book: "_Book") -> None:
        self.book = book
        self.raw = book.z.read("xl/styles.xml") if "xl/styles.xml" in book.names else None
        self.root = ET.fromstring(self.raw) if self.raw is not None else None
        self.added: dict[tuple[int, str], int] = {}
        self.looks_added: dict[tuple[int, str], int] = {}
        self.changed = False

    def with_format(self, xf: int, pattern: str) -> int:
        if (xf, pattern) in self.added:
            return self.added[(xf, pattern)]
        if self.book.formats[xf] == pattern:
            return xf
        if self.root is None:
            raise EditRefused("bad_edit", "This workbook keeps no cell formats to add one to.")
        num = self.root.find(f"{M}numFmts")
        builtin = {v: k for k, v in grid.BUILTIN.items()}
        if pattern in builtin:
            fid = builtin[pattern]
        else:
            existing = {n.get("formatCode"): int(n.get("numFmtId")) for n in
                        (num.iterfind(f"{M}numFmt") if num is not None else ())
                        if (n.get("numFmtId") or "").isdigit()}
            if pattern in existing:
                fid = existing[pattern]
            else:
                if num is None:
                    num = ET.Element(f"{M}numFmts")
                    self.root.insert(0, num)
                fid = max([163, *existing.values()]) + 1
                ET.SubElement(num, f"{M}numFmt", {"numFmtId": str(fid), "formatCode": pattern})
                num.set("count", str(len(num)))
        xfs = self.root.find(f"{M}cellXfs")
        if xfs is None:
            xfs = ET.SubElement(self.root, f"{M}cellXfs")
            ET.SubElement(xfs, f"{M}xf")
        base = list(xfs)[xf] if xf < len(xfs) else None
        el = _copy(base) if base is not None else ET.Element(f"{M}xf")
        el.set("numFmtId", str(fid))
        el.set("applyNumberFormat", "1")
        xfs.append(el)
        xfs.set("count", str(len(xfs)))
        new = len(xfs) - 1
        self.book.formats.append(pattern)
        # the looks stay one per cell format: the new one looks as the one it copies
        self.book.looks.append(dict(self.book.looks[xf]) if xf < len(self.book.looks) else {})
        self.added[(xf, pattern)] = new
        return new

    def with_look(self, xf: int, pattern: Optional[str], look: Mapping[str, Any]) -> int:
        """A cell format like ``xf`` (with number format ``pattern`` when given) that looks as
        ``look`` says (bold, italic, underline, strike, size, font, colour, fill, borders,
        alignment, in ``editable``'s words): only what differs from ``xf``'s own look is
        changed, the rest of ``xf`` (theme colours, font scheme, protection) copied as it is.
        Added once per (xf, pattern, look)."""
        want = _look(look, self.book)
        if pattern is not None:
            xf = self.with_format(xf, pattern)
        key = (xf, json.dumps(want, sort_keys=True))
        if key in self.looks_added:
            return self.looks_added[key]
        have = _norm_look(self.book.looks[xf] if xf < len(self.book.looks) else {}, self.book)
        if have == want:
            return xf
        if self.root is None:
            raise EditRefused("bad_edit", "This workbook keeps no cell formats to add one to.")
        xfs = self.root.find(f"{M}cellXfs")
        base = list(xfs)[xf] if xfs is not None and xf < len(xfs) else None
        el = _copy(base) if base is not None else ET.Element(f"{M}xf")
        font_keys = ("b", "i", "u", "s", "sz", "f", "c")
        if any(have.get(k) != want.get(k) for k in font_keys):
            el.set("fontId", str(self._font(int(el.get("fontId", "0") or 0), have, want)))
            el.set("applyFont", "1")
        if have.get("bg") != want.get("bg"):
            el.set("fillId", str(self._fill(want.get("bg"))))
            el.set("applyFill", "1")
        if any(have.get(k) != want.get(k) for k in _SIDES):
            el.set("borderId", str(self._border(int(el.get("borderId", "0") or 0), have, want)))
            el.set("applyBorder", "1")
        if any(have.get(k) != want.get(k) for k in ("ha", "va", "wrap", "ind", "rot")):
            al = el.find(f"{M}alignment")
            if al is None:
                al = ET.Element(f"{M}alignment")
                el.insert(0, al)
            for k, attr in (("ha", "horizontal"), ("va", "vertical"), ("wrap", "wrapText"),
                            ("ind", "indent"), ("rot", "textRotation")):
                v = want.get(k)
                if v in (None, False, 0):
                    al.attrib.pop(attr, None)
                else:
                    al.set(attr, "1" if v is True else str(v))
            el.set("applyAlignment", "1")
        xfs.append(el)
        xfs.set("count", str(len(xfs)))
        new = len(xfs) - 1
        self.book.formats.append(self.book.formats[xf])
        self.book.looks.append({**want})
        self.looks_added[key] = new
        self.changed = True
        return new

    def _list(self, tag: str, child: str) -> ET.Element:
        got = self.root.find(f"{M}{tag}")
        if got is None:
            got = ET.Element(f"{M}{tag}")
            ET.SubElement(got, f"{M}{child}")
            order = [f"{M}{t}" for t in ("numFmts", "fonts", "fills", "borders")]
            at = max([i + 1 for i, c in enumerate(self.root) if c.tag in order[:order.index(f"{M}{tag}")]] or [0])
            self.root.insert(at, got)
        return got

    def _add(self, parent: ET.Element, el: ET.Element) -> int:
        parent.append(el)
        parent.set("count", str(len(parent)))
        return len(parent) - 1

    def _font(self, font_id: int, have: Mapping[str, Any], want: Mapping[str, Any]) -> int:
        fonts = self._list("fonts", "font")
        base = list(fonts)[font_id] if font_id < len(fonts) else None
        el = _copy(base) if base is not None else ET.Element(f"{M}font")
        def put(tag: str, attrs: Optional[dict[str, str]]) -> None:
            for old in el.findall(f"{M}{tag}"):
                el.remove(old)
            if attrs is not None:
                el.append(ET.Element(f"{M}{tag}", attrs))
        put("b", {} if want.get("b") else None)
        put("i", {} if want.get("i") else None)
        put("strike", {} if want.get("s") else None)
        put("u", ({} if want["u"] == "single" else {"val": "double"}) if want.get("u") else None)
        put("sz", {"val": _num_text(want.get("sz") or self.book.font.get("size") or 11)})
        if want.get("c") != have.get("c"):
            put("color", {"rgb": f"FF{want['c']}"} if want.get("c") else None)
        name = want.get("f") or self.book.font.get("name") or "Calibri"
        el_name = el.find(f"{M}name")
        if el_name is None or el_name.get("val") != name:
            put("name", {"val": name})
            for tag in ("scheme", "family", "charset"):   # they name the old font
                put(tag, None)
        el[:] = sorted(el, key=lambda c: _FONT_ORDER.index(c.tag[len(M):])
                       if c.tag[len(M):] in _FONT_ORDER else len(_FONT_ORDER))
        return self._add(fonts, el)

    def _fill(self, colour: Optional[str]) -> int:
        if not colour:
            return 0
        fills = self._list("fills", "fill")
        el = ET.Element(f"{M}fill")
        pat = ET.SubElement(el, f"{M}patternFill", {"patternType": "solid"})
        ET.SubElement(pat, f"{M}fgColor", {"rgb": f"FF{colour}"})
        ET.SubElement(pat, f"{M}bgColor", {"indexed": "64"})
        return self._add(fills, el)

    def _border(self, border_id: int, have: Mapping[str, Any], want: Mapping[str, Any]) -> int:
        borders = self._list("borders", "border")
        base = list(borders)[border_id] if border_id < len(borders) else None
        el = _copy(base) if base is not None else ET.Element(f"{M}border")
        for key, side in _SIDES.items():
            if have.get(key) == want.get(key) and el.find(f"{M}{side}") is not None:
                continue
            for old in el.findall(f"{M}{side}"):
                el.remove(old)
            new = ET.Element(f"{M}{side}")
            if want.get(key):
                width, line, colour = want[key].split(" ")
                new.set("style", _BORDER_STYLE.get(f"{width} {line}", "thin"))
                ET.SubElement(new, f"{M}color", {"rgb": f"FF{colour[1:].upper()}"})
            el.append(new)
        el[:] = sorted(el, key=lambda c: _BORDER_ORDER.index(c.tag[len(M):])
                       if c.tag[len(M):] in _BORDER_ORDER else len(_BORDER_ORDER))
        return self._add(borders, el)

    def part(self) -> Optional[bytes]:
        return to_xml(self.root, _prefixes(self.raw)) if self.added or self.changed else None


_SIDES = {"bl": "left", "br": "right", "bt": "top", "bb": "bottom"}
_BORDER_ORDER = ("start", "left", "end", "right", "top", "bottom", "diagonal", "vertical",
                 "horizontal")
_FONT_ORDER = ("b", "i", "strike", "condense", "extend", "outline", "shadow", "u", "vertAlign",
               "sz", "color", "name", "family", "charset", "scheme")
_BORDER_STYLE = {"1px solid": "thin", "1px dotted": "dotted", "1px dashed": "dashed",
                 "2px solid": "medium", "2px dashed": "mediumDashed", "3px solid": "thick",
                 "3px double": "double"}
_HEX = re.compile(r"[0-9A-Fa-f]{6}")
_BORDER_CSS = re.compile(r"(1px|2px|3px) (solid|dotted|dashed|double) #[0-9A-Fa-f]{6}")
_H = {"left", "center", "right", "justify", "distributed", "fill", "centerContinuous"}
_V = {"top", "center", "bottom", "justify", "distributed"}


def _norm_look(look: Mapping[str, Any], book: "_Book") -> dict[str, Any]:
    """A look in one form: the font named and sized always, nothing false or empty, colours
    upper case (``editable`` leaves out the default font's name and size)."""
    out = {k: v for k, v in look.items() if v not in (None, False, 0, "")}
    out["f"] = look.get("f") or book.font.get("name") or "Calibri"
    out["sz"] = float(look.get("sz") or book.font.get("size") or 11)
    for k in ("c", "bg"):
        if k in out:
            out[k] = str(out[k]).upper()
    for k in _SIDES:
        if k in out:
            w, line, colour = str(out[k]).split(" ")
            out[k] = f"{w} {line} {colour.upper()}"
    for k in ("sup", "sub", "shrink"):
        out.pop(k, None)
    return out


def _look(look: Any, book: "_Book") -> dict[str, Any]:
    """The look a cell of the edit asks for, checked (``with_look``); refused when it is not
    one Excel keeps."""
    bad = EditRefused("bad_edit", "A cell's formatting is not one this saves.")
    if not isinstance(look, Mapping) or set(look) - {"b", "i", "u", "s", "sz", "f", "c", "bg",
                                                      "ha", "va", "wrap", "ind", "rot", *_SIDES}:
        raise bad
    for k in ("b", "i", "s", "wrap"):
        if k in look and not isinstance(look[k], bool):
            raise bad
    if look.get("u") not in (None, "single", "double"):
        raise bad
    sz = look.get("sz")
    if sz is not None and (isinstance(sz, bool) or not isinstance(sz, (int, float))
                           or not 1 <= sz <= 409):
        raise bad
    f = look.get("f")
    if f is not None and (not isinstance(f, str) or not f.strip() or len(f) > 31):
        raise bad
    for k in ("c", "bg"):
        if look.get(k) is not None and not (isinstance(look[k], str) and _HEX.fullmatch(look[k])):
            raise bad
    for k in _SIDES:
        if look.get(k) is not None and not (isinstance(look[k], str)
                                            and _BORDER_CSS.fullmatch(look[k])):
            raise bad
    if look.get("ha") is not None and look["ha"] not in _H:
        raise bad
    if look.get("va") is not None and look["va"] not in _V:
        raise bad
    for k, hi in (("ind", 250), ("rot", 180)):
        v = look.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= hi):
            raise bad
    return _norm_look(look, book)


@dataclass
class _Cell:
    t: str
    v: Any
    f: Optional[str]
    xf: int


@dataclass
class _SheetEdit:
    id: str
    name: str
    hidden: bool
    new: bool
    cells: Optional[dict[tuple[int, int], _Cell]]
    widths: dict[int, float]
    heights: dict[int, tuple[float, bool]]
    hidden_rows: Optional[set[int]]
    hidden_cols: Optional[set[int]]
    merges: Optional[list[tuple[int, int, int, int]]]
    freeze: Optional[tuple[int, int]]
    filter: Any                      # "A1:D9", None (no filter), or ... (not given)
    moves: Moves = field(default_factory=Moves)


@dataclass
class _Filter:
    ref: str
    columns: list[dict[str, Any]]
    hidden: set[int]


def _parse_filter(flt: Any) -> Optional[_Filter]:
    """A sheet's filter as the edit gives it: None (none), its range, or ``{"ref", "columns"
    (each counted from the filter's first column, as Excel's ``colId``), "hidden" (the rows
    its criteria hide)}``."""
    if flt is None:
        return None
    bad = EditRefused("bad_edit", "The edit's filter is not one this saves.")
    if isinstance(flt, str):
        flt = {"ref": flt}
    if not isinstance(flt, Mapping) or set(flt) - {"ref", "columns", "hidden"}:
        raise bad
    try:
        r1, c1, r2, c2 = parse_range(flt.get("ref") if isinstance(flt.get("ref"), str) else "")
    except ValueError:
        raise bad from None
    columns = []
    for col in flt.get("columns") or []:
        if not isinstance(col, Mapping) or set(col) - {"colId", "filters", "customFilters"}:
            raise bad
        cid = _int(col.get("colId"), 0, c2 - c1 + 1, "filter column")
        item: dict[str, Any] = {"colId": cid}
        values, custom = col.get("filters"), col.get("customFilters")
        if values is not None:
            got = values.get("filters") or [] if isinstance(values, Mapping) else None
            if not isinstance(got, list) or not all(isinstance(v, str) and len(v) <= MAX_TEXT
                                                     for v in got):
                raise bad
            item["filters"] = {"filters": got, **({"blank": True} if values.get("blank")
                                                  else {})}
        elif custom is not None:
            conds = custom.get("customFilters") if isinstance(custom, Mapping) else None
            if not isinstance(conds, list) or not 1 <= len(conds) <= 2 or not all(
                    isinstance(c, Mapping) and c.get("operator", "equal") in FILTER_OPERATORS
                    and isinstance(c.get("val"), (str, int, float))
                    and not isinstance(c.get("val"), bool) for c in conds):
                raise bad
            item["customFilters"] = {"customFilters": [
                {"operator": c.get("operator", "equal"), "val": c["val"]} for c in conds],
                **({"and": 1} if custom.get("and") else {})}
        else:
            raise bad
        columns.append(item)
    hidden = flt.get("hidden") or []
    if not isinstance(hidden, list):
        raise bad
    return _Filter(range_ref(r1, c1, r2, c2), columns,
                   {_int(x, r1 + 1, r2 + 1, "filtered row") for x in hidden})


def _int(v: Any, lo: int, hi: int, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v < hi:
        raise EditRefused("bad_edit", f"The edit names {what} {v!r}, outside the sheet.")
    return v


def _parse_edit(edit: Mapping[str, Any], book: _Book, formats: "_Formats"
                ) -> tuple[list[_SheetEdit], list[str]]:
    if not isinstance(edit, Mapping):
        raise EditRefused("bad_edit", "The edit is not one this saves.")
    unknown = set(edit) - {"sheets", "ops", "base", "active", "deleted"}
    if unknown:
        raise EditRefused("bad_edit", f"The edit carries what this does not save: "
                          f"{', '.join(sorted(unknown))}.")
    given = edit.get("sheets")
    if not isinstance(given, list) or not given:
        raise EditRefused("bad_edit", "A workbook keeps at least one sheet.")
    known = {s["id"]: s for s in book.sheets}
    notes: list[str] = []
    out: list[_SheetEdit] = []
    seen_ids, seen_names = set(), set()
    for s in given:
        if not isinstance(s, Mapping):
            raise EditRefused("bad_edit", "A sheet of the edit is not one this saves.")
        extra = set(s) - {"id", "name", "hidden", "new", "cells", "widths", "heights",
                          "hidden_rows", "hidden_cols", "merges", "freeze", "filter"}
        if extra:
            raise EditRefused("bad_edit", f"A sheet of the edit carries what this does not "
                              f"save: {', '.join(sorted(extra))}.")
        sid, name, new = s.get("id"), s.get("name"), bool(s.get("new"))
        if not isinstance(sid, str) or sid in seen_ids or \
                (not new and sid not in known) or (new and (sid in known or
                                                            not _NEW_ID.fullmatch(sid))):
            raise EditRefused("bad_edit", f"The edit names a sheet this workbook does not have "
                              f"({str(sid)[:40]!r}).")
        if not isinstance(name, str) or not name.strip() or len(name) > 31 \
                or _BAD_NAME.search(name) or name.startswith("'") or name.endswith("'") \
                or name.lower() in seen_names or name.lower() == "history":
            raise EditRefused("bad_sheet_name", f"Excel does not take {str(name)[:40]!r} as a "
                              "sheet name: up to 31 characters, none of [ ] : * ? / \\, "
                              "and each sheet named once.")
        if not new and known[sid]["path"] is None and s.get("cells") is not None:
            raise EditRefused("bad_edit", f"{name} is not a sheet of cells; it is kept as it "
                              "is.")
        seen_ids.add(sid)
        seen_names.add(name.lower())
        cells = None
        if s.get("cells") is not None or new:
            cells = {}
            for item in s.get("cells") or []:
                if not isinstance(item, list) or len(item) != 6:
                    raise EditRefused("bad_edit", "A cell of the edit is not one this saves.")
                r = _int(item[0], 0, MAX_ROWS, "row")
                c = _int(item[1], 0, MAX_COLS, "column")
                t, v, f, xf = item[2], item[3], item[4], item[5]
                if t not in ("n", "s", "b", "e", ""):
                    raise EditRefused("bad_edit", f"A cell's kind {str(t)[:8]!r} is not one "
                                      "this saves.")
                if t == "n" and (isinstance(v, bool) or not isinstance(v, (int, float))
                                 or not math.isfinite(v)):
                    raise EditRefused("bad_edit", f"Cell {a1(r, c)} holds no number.")
                if t == "s" and (not isinstance(v, str) or len(v) > MAX_TEXT):
                    raise EditRefused("bad_edit", f"Cell {a1(r, c)}'s text is not text Excel "
                                      f"keeps (up to {MAX_TEXT:,} characters).")
                if t == "b" and not isinstance(v, bool):
                    raise EditRefused("bad_edit", f"Cell {a1(r, c)} holds no true or false.")
                if t == "e" and v not in _ERRORS:
                    raise EditRefused("bad_edit", f"Cell {a1(r, c)}'s error is not one Excel "
                                      "has.")
                if f is not None and (not isinstance(f, str) or not f.strip()
                                      or len(f) > MAX_FORMULA):
                    raise EditRefused("bad_edit", f"Cell {a1(r, c)}'s formula is not one Excel "
                                      f"keeps (up to {MAX_FORMULA:,} characters).")
                pattern, look = None, None
                if isinstance(xf, list) and len(xf) == 3 and (
                        xf[1] is None or isinstance(xf[1], str) and 0 < len(xf[1]) <= 255):
                    xf, pattern, look = xf
                    if look is None:
                        raise EditRefused("bad_edit", f"Cell {a1(r, c)}'s formatting is not "
                                          "one this saves.")
                elif isinstance(xf, list) and len(xf) == 2 and isinstance(xf[1], str) \
                        and 0 < len(xf[1]) <= 255:
                    xf, pattern = xf
                if xf is not None and (isinstance(xf, bool) or not isinstance(xf, int)
                                       or not 0 <= xf < len(book.formats)):
                    raise EditRefused("bad_edit", f"Cell {a1(r, c)}'s format is not one of "
                                      "this workbook's.")
                if look is not None:
                    xf = formats.with_look(xf or 0, pattern, look)
                elif pattern is not None:
                    xf = formats.with_format(xf or 0, pattern)
                cells[(r, c)] = _Cell(t, v, f.lstrip("=") if f else None, xf or 0)
        widths = {}
        for k, px in (s.get("widths") or {}).items():
            col = _int(int(k) if str(k).isdigit() else -1, 0, MAX_COLS, "column")
            if not isinstance(px, (int, float)) or isinstance(px, bool) or not 0 <= px <= 4000:
                raise EditRefused("bad_edit", "A column width of the edit is not one Excel "
                                  "keeps.")
            widths[col] = float(px)
        heights = {}
        for k, val in (s.get("heights") or {}).items():
            row = _int(int(k) if str(k).isdigit() else -1, 0, MAX_ROWS, "row")
            px, custom = (val if isinstance(val, list) and len(val) == 2 else (None, None))
            if not isinstance(px, (int, float)) or isinstance(px, bool) or not 0 <= px <= 600:
                raise EditRefused("bad_edit", "A row height of the edit is not one Excel "
                                  "keeps.")
            heights[row] = (float(px), bool(custom))

        def index_set(key: str, hi: int) -> Optional[set[int]]:
            got = s.get(key)
            if got is None:
                return None
            if not isinstance(got, list):
                raise EditRefused("bad_edit", f"The edit's {key} is not a list.")
            return {_int(x, 0, hi, key.replace("hidden_", "")) for x in got}
        merges = None
        if s.get("merges") is not None:
            merges = []
            for mg in s.get("merges"):
                if not isinstance(mg, list) or len(mg) != 4:
                    raise EditRefused("bad_edit", "A merged cell of the edit is not one this "
                                      "saves.")
                r1, c1 = _int(mg[0], 0, MAX_ROWS, "row"), _int(mg[1], 0, MAX_COLS, "column")
                r2, c2 = _int(mg[2], r1, MAX_ROWS, "row"), _int(mg[3], c1, MAX_COLS, "column")
                merges.append((r1, c1, r2, c2))
        freeze = None
        if s.get("freeze") is not None:
            fz = s["freeze"]
            if not isinstance(fz, Mapping):
                raise EditRefused("bad_edit", "The edit's frozen panes are not ones this "
                                  "saves.")
            freeze = (_int(fz.get("rows", 0), 0, MAX_ROWS, "row"),
                      _int(fz.get("cols", 0), 0, MAX_COLS, "column"))
        flt: Any = ...
        if "filter" in s:
            flt = _parse_filter(s["filter"])
        out.append(_SheetEdit(sid, name, bool(s.get("hidden")), new, cells, widths, heights,
                              index_set("hidden_rows", MAX_ROWS),
                              index_set("hidden_cols", MAX_COLS), merges, freeze, flt))
    # a sheet of the file leaves it only when the edit says it was deleted: one the edit
    # does not name is refused, never dropped (a partial edit must not delete sheets)
    deleted = edit.get("deleted") or []
    if not isinstance(deleted, list) or any(d not in known or d in seen_ids for d in deleted):
        raise EditRefused("bad_edit", "The edit's deleted sheets are not sheets of this "
                          "workbook it no longer has.")
    missing = [known[k]["name"] for k in known if k not in seen_ids and k not in deleted]
    if missing:
        raise EditRefused("sheets_missing", "The edit does not say what became of "
                          f"{', '.join(missing)}: nothing was saved. Reopen the workbook and "
                          "save again.")
    if all(s.hidden for s in out):
        raise EditRefused("bad_edit", "A workbook keeps at least one sheet shown.")
    by_id = {s.id: s for s in out}
    for op in edit.get("ops") or []:
        if not isinstance(op, Mapping) or set(op) != {"op", "sheet", "at", "n"} \
                or op.get("op") not in ("insert_rows", "delete_rows", "insert_cols",
                                        "delete_cols"):
            raise EditRefused("bad_edit", "A change of the edit is not one this saves "
                              "(rows or columns inserted or deleted).")
        target = by_id.get(op["sheet"])
        if target is None:
            # a sheet deleted later in the edit: what moved on it goes with it
            if op["sheet"] in known or _NEW_ID.fullmatch(str(op["sheet"])):
                continue
            raise EditRefused("bad_edit", "A change of the edit names a sheet this workbook "
                              "does not have.")
        if target.cells is None:
            raise EditRefused("bad_edit", f"Rows or columns of {target.name} moved but its "
                              "cells were not given.")
        rows = op["op"].endswith("rows")
        hi = MAX_ROWS if rows else MAX_COLS
        at = _int(op["at"], 0, hi, "row" if rows else "column")
        n = _int(op["n"], 1, hi + 1, "count")
        if target.new:
            continue    # a sheet made in this edit: nothing of the file points into it
        axis = target.moves.rows if rows else target.moves.cols
        axis.ops.append(("ins" if op["op"].startswith("insert") else "del", at, n))
    return out, notes


# ------------------------------------------------------------------- the sheet

def _px_to_width(px: float) -> float:
    return max(0.0, math.trunc((px - 5) / grid.DIGIT_PX * 100 + 0.5) / 100)


def _num_text(v: Any) -> str:
    """A number as the file stores it: Excel keeps 15 significant digits, so a sum the grid
    computed (78489.54000000001) is stored as Excel would store it (78489.54)."""
    if isinstance(v, int):
        return str(v)
    text = repr(float(f"{float(v):.15g}"))
    return text[:-2] if text.endswith(".0") else text


def _xml_text(text: str) -> str:
    """Text Excel keeps: a character XML cannot hold written as Excel's ``_xHHHH_``."""
    return _CTRL.sub(lambda m: f"_x{ord(m.group(0)):04X}_", text)


def _same_value(cell: dict[str, Any], new: _Cell) -> bool:
    if (cell.get("t") or "") != new.t:
        return False
    if new.t == "n":
        try:
            return float(cell["v"]) == float(new.v)
        except (TypeError, ValueError):
            return False
    return cell.get("v") == new.v


def _cell_el(r: int, c: int, new: _Cell, old: Optional[dict[str, Any]],
             shared: dict[str, int]) -> Optional[ET.Element]:
    """The ``<c>`` of a saved cell: as it was when nothing about it changed (rich text, an
    array formula kept), else written from the grid."""
    ref = a1(r, c)
    if old is not None and old.get("f") == new.f and _same_value(old, new) \
            and not old.get("array") and not (new.f and old["el"].find(f"{M}f") is not None
                     and old["el"].find(f"{M}f").get("t") == "shared"):
        el = _copy(old["el"])
        el.set("r", ref)
        if new.xf:
            el.set("s", str(new.xf))
        else:
            el.attrib.pop("s", None)
        return el
    if not new.t and not new.f and not new.xf:
        return None
    el = ET.Element(f"{M}c", {"r": ref})
    if new.xf:
        el.set("s", str(new.xf))
    if new.f is not None:
        f = ET.SubElement(el, f"{M}f")
        f.text = _xml_text(new.f)
        array = old.get("array") if old is not None and old.get("f") == new.f else None
        if array:
            f.set("t", "array")
            f.set("ref", ref if ":" not in array else
                  range_ref(r, c, r + parse_range(array)[2] - parse_range(array)[0],
                            c + parse_range(array)[3] - parse_range(array)[1]))
        if new.t == "s":
            el.set("t", "str")
        elif new.t == "b":
            el.set("t", "b")
        elif new.t == "e":
            el.set("t", "e")
        if new.t:
            v = ET.SubElement(el, f"{M}v")
            v.text = _value_text(new)
        return el
    if new.t == "s":
        if new.v in shared:
            el.set("t", "s")
            ET.SubElement(el, f"{M}v").text = str(shared[new.v])
        else:
            el.set("t", "inlineStr")
            t = ET.SubElement(ET.SubElement(el, f"{M}is"), f"{M}t")
            t.text = _xml_text(new.v)
            if new.v != new.v.strip() or "\n" in new.v:
                t.set(f"{{{XML_NS}}}space", "preserve")
        return el
    if new.t in ("n", "b", "e"):
        if new.t != "n":
            el.set("t", new.t)
        ET.SubElement(el, f"{M}v").text = _value_text(new)
    return el


def _value_text(new: _Cell) -> str:
    if new.t == "n":
        return _num_text(new.v)
    if new.t == "b":
        return "1" if new.v else "0"
    return _xml_text(str(new.v))


def _copy(el: ET.Element) -> ET.Element:
    return ET.fromstring(ET.tostring(el))


def _rewrite_sheet_data(root: ET.Element, edit: _SheetEdit, old: dict[tuple[int, int], dict],
                        shared: dict[str, int], notes: list[str]) -> None:
    data = root.find(f"{M}sheetData")
    if data is None:
        data = ET.Element(f"{M}sheetData")
        _place(root, data)
    old_rows = {}
    for row in data.iterfind(f"{M}row"):
        try:
            old_rows[int(row.get("r", "0")) - 1] = row
        except ValueError:
            continue
    rows_attr: dict[int, dict[str, str]] = {}
    for r0, row in old_rows.items():
        r = edit.moves.rows.map(r0)
        if r is not None:
            rows_attr[r] = {k: v for k, v in row.attrib.items() if k not in ("r", "spans")}
    for r, (px, custom) in edit.heights.items():
        before = rows_attr.get(r, {})
        try:
            had = float(before["ht"]) * 4 / 3 if "ht" in before else None
        except ValueError:
            had = None
        if had is None or abs(had - px) >= 1:
            if custom or had is not None:
                attrs = rows_attr.setdefault(r, {})
                attrs["ht"] = _num_text(round(px * 0.75, 2))
                if custom:
                    attrs["customHeight"] = "1"
    hidden = None if edit.hidden_rows is None else set(edit.hidden_rows)
    if isinstance(edit.filter, _Filter):
        # the rows the filter's criteria hide are hidden in the file, as Excel saves them
        hidden = (hidden or set()) | edit.filter.hidden
    if hidden is not None:
        for r, attrs in list(rows_attr.items()):
            if r not in hidden:
                attrs.pop("hidden", None)
        for r in hidden:
            rows_attr.setdefault(r, {})["hidden"] = "1"
    by_row: dict[int, list[ET.Element]] = {}
    for (r, c), new in sorted(edit.cells.items()):
        o_r, o_c = edit.moves.rows.origin(r), edit.moves.cols.origin(c)
        prior = old.get((o_r, o_c)) if o_r is not None and o_c is not None else None
        el = _cell_el(r, c, new, prior, shared)
        if el is not None:
            by_row.setdefault(r, []).append(el)
    for child in list(data):
        data.remove(child)
    for r in sorted(set(by_row) | {r for r, a in rows_attr.items() if a}):
        row = ET.SubElement(data, f"{M}row", {"r": str(r + 1)})
        for k, v in rows_attr.get(r, {}).items():
            row.set(k, v)
        for el in by_row.get(r, []):
            row.append(el)


def _rewrite_cols(root: ET.Element, edit: _SheetEdit) -> None:
    cols = root.find(f"{M}cols")
    per: dict[int, dict[str, str]] = {}
    if cols is not None:
        for col in cols.iterfind(f"{M}col"):
            try:
                lo, hi = int(col.get("min", "1")) - 1, int(col.get("max", "1")) - 1
            except ValueError:
                continue
            attrs = {k: v for k, v in col.attrib.items() if k not in ("min", "max")}
            if hi - lo > 20_000:
                continue
            for c in range(lo, min(hi, MAX_COLS - 1) + 1):
                nc = edit.moves.cols.map(c)
                if nc is not None:
                    per[nc] = dict(attrs)
    for c, px in edit.widths.items():
        before = per.get(c, {})
        try:
            had = grid._width_px(float(before["width"])) if "width" in before else None
        except ValueError:
            had = None
        if had is None or abs(had - px) >= 1:
            attrs = per.setdefault(c, {})
            attrs["width"] = _num_text(_px_to_width(px))
            attrs["customWidth"] = "1"
    if edit.hidden_cols is not None:
        for c, attrs in per.items():
            if c not in edit.hidden_cols:
                attrs.pop("hidden", None)
        for c in edit.hidden_cols:
            per.setdefault(c, {"width": "8.43"})["hidden"] = "1"
    if not per:
        if cols is not None:
            root.remove(cols)
        return
    if cols is None:
        cols = ET.Element(f"{M}cols")
        _place(root, cols)
    for child in list(cols):
        cols.remove(child)
    run: Optional[list] = None
    for c in sorted(per):
        if run and run[1] == c - 1 and run[2] == per[c]:
            run[1] = c
            continue
        if run:
            ET.SubElement(cols, f"{M}col", {"min": str(run[0] + 1), "max": str(run[1] + 1),
                                            **run[2]})
        run = [c, c, per[c]]
    if run:
        ET.SubElement(cols, f"{M}col", {"min": str(run[0] + 1), "max": str(run[1] + 1),
                                        **run[2]})


def _rewrite_freeze(root: ET.Element, freeze: tuple[int, int]) -> None:
    views = root.find(f"{M}sheetViews")
    if views is None:
        views = ET.Element(f"{M}sheetViews")
        ET.SubElement(views, f"{M}sheetView", {"workbookViewId": "0"})
        _place(root, views)
    view = views.find(f"{M}sheetView")
    if view is None:
        view = ET.SubElement(views, f"{M}sheetView", {"workbookViewId": "0"})
    pane = view.find(f"{M}pane")
    rows, cols = freeze
    had = (0, 0)
    if pane is not None and pane.get("state") in ("frozen", "frozenSplit"):
        try:
            had = (int(float(pane.get("ySplit", "0"))), int(float(pane.get("xSplit", "0"))))
        except ValueError:
            had = (-1, -1)
    if had == (rows, cols):
        return
    for el in list(view):
        if el.tag in (f"{M}pane", f"{M}selection"):
            view.remove(el)
    if not rows and not cols:
        return
    active = "bottomRight" if rows and cols else ("bottomLeft" if rows else "topRight")
    pane = ET.Element(f"{M}pane", {**({"xSplit": str(cols)} if cols else {}),
                                   **({"ySplit": str(rows)} if rows else {}),
                                   "topLeftCell": a1(rows, cols), "activePane": active,
                                   "state": "frozen"})
    view.insert(0, pane)
    view.insert(1, ET.Element(f"{M}selection", {"pane": active}))


def _move_sheet_refs(root: ET.Element, moves: Moves, home: str,
                     formula_fn: Callable[[str], str]) -> None:
    """Everything of a sheet part that points at its cells, moved: merged cells,
    conditional formats, validations, links, selections, and the ranges ``sqref`` names in
    its extensions."""
    merges = root.find(f"{M}mergeCells")
    if merges is not None:
        for mc in list(merges):
            got = moves.area(mc.get("ref") or "")
            if got is None or ":" not in got:
                merges.remove(mc)
            else:
                mc.set("ref", got)
        merges.set("count", str(len(merges)))
        if not len(merges):
            root.remove(merges)
    for cf in list(root.iterfind(f"{M}conditionalFormatting")):
        got = moves.area(cf.get("sqref") or "")
        if got is None:
            root.remove(cf)
            continue
        cf.set("sqref", got)
        for f in cf.iter(f"{M}formula"):
            f.text = formula_fn(f.text or "")
    dvs = root.find(f"{M}dataValidations")
    if dvs is not None:
        for dv in list(dvs):
            got = moves.area(dv.get("sqref") or "")
            if got is None:
                dvs.remove(dv)
                continue
            dv.set("sqref", got)
            for tag in ("formula1", "formula2"):
                f = dv.find(f"{M}{tag}")
                if f is not None:
                    f.text = formula_fn(f.text or "")
        dvs.set("count", str(len(dvs)))
        if not len(dvs):
            root.remove(dvs)
    links = root.find(f"{M}hyperlinks")
    if links is not None:
        for h in list(links):
            got = moves.area(h.get("ref") or "")
            if got is None:
                links.remove(h)
            else:
                h.set("ref", got)
        if not len(links):
            root.remove(links)
    for sel in root.iter(f"{M}selection"):
        for key in ("activeCell", "sqref"):
            if sel.get(key):
                got = moves.area(sel.get(key))
                if got is None:
                    sel.attrib.pop(key)
                else:
                    sel.set(key, got.split()[0] if key == "activeCell" else got)
    ext = root.find(f"{M}extLst")
    if ext is not None:
        for el in ext.iter():
            if el.tag.split("}")[-1] == "sqref" and el.text:
                el.text = moves.area(el.text) or el.text
            elif el.tag.split("}")[-1] == "f" and el.text:
                el.text = formula_fn(el.text)


# ------------------------------------------------------------------- the workbook

@dataclass
class _Plan:
    """What the save does to names: each opened sheet's saved name (None: deleted) and its
    moves; a reference to a sheet is rewritten through these."""
    names: dict[str, Optional[str]]                 # opened name -> saved name
    moves: dict[str, Moves]                         # opened name -> its moves

    def formula(self, text: str, home: Optional[str]) -> str:
        """A formula of the file (a defined name, a chart's range, a format's rule) with
        each reference moved, renamed, or ``#REF!`` when what it pointed at is gone."""
        def fn(ref: Ref, m: re.Match) -> Optional[str]:
            sheet = ref.sheet if ref.sheet is not None else home
            if sheet is None:
                return None
            key = next((k for k in self.names if k.lower() == sheet.lower()), None)
            if key is None:
                return None
            saved = self.names[key]
            if saved is None:
                return "#REF!"
            moved = self.moves.get(key, Moves()).ref(ref)
            if moved is None:
                return "#REF!"
            return moved.text(saved if ref.sheet is not None else None)
        return rewrite_refs(text, fn)


def _sheet_values(book: _Book, path: Optional[str], edit: Optional[_SheetEdit]
                  ) -> dict[tuple[int, int], tuple[str, Any, int]]:
    if edit is not None and edit.cells is not None:
        return {k: (c.t, c.v, c.xf) for k, c in edit.cells.items()}
    if path is None:
        return {}
    return {k: (c["t"], c["v"], c["xf"]) for k, c in _raw_cells(book, path).items()}


def _rels_doc(z: zipfile.ZipFile, names: set[str], part: str) -> tuple[str, Optional[bytes]]:
    folder, _, leaf = part.rpartition("/")
    path = f"{folder}/_rels/{leaf}.rels"
    return path, (z.read(path) if path in names else None)


def _resolve(folder: str, target: str) -> str:
    return target.lstrip("/") if target.startswith("/") \
        else posixpath.normpath(posixpath.join(folder, target))


def _changes_nothing(edit: Mapping[str, Any], book: _Book) -> bool:
    """The edit names every sheet of the file, in its order, by its own name and visibility
    alone (how the grid sends a sheet nobody changed), deletes none and moves no row or
    column: saving it would only copy the file."""
    if edit.get("deleted") or edit.get("ops"):
        return False
    given = edit.get("sheets") or []
    if [s.get("id") for s in given] != [m["id"] for m in book.sheets]:
        return False
    return all(set(s) <= {"id", "name", "hidden"} and s.get("name") == m["name"]
               and bool(s.get("hidden")) == m["hidden"] for s, m in zip(given, book.sheets))


def save(data: bytes, name: str, edit: Mapping[str, Any]) -> tuple[bytes, list[str]]:
    """The workbook with the grid's edits saved into it, and what the person is told about
    the save (module doc). Every sheet of the file is either in ``edit["sheets"]`` (by its id,
    with ``cells`` when it changed) or named in ``edit["deleted"]``; anything else is
    refused."""
    book = _open(data, name)
    formats = _Formats(book)
    sheets, notes = _parse_edit(edit, book, formats)
    if _changes_nothing(edit, book):
        raise EditRefused("unchanged", "Nothing was changed, so no new version was saved.")
    known = {s["id"]: s for s in book.sheets}
    final_ids = [s.id for s in sheets]
    plan = _Plan({s["name"]: None for s in book.sheets}, {})
    for s in sheets:
        if not s.new:
            plan.names[known[s.id]["name"]] = s.name
            plan.moves[known[s.id]["name"]] = s.moves
    out: dict[str, bytes] = {}
    drop: set[str] = set()
    ct_root = ET.fromstring(book.z.read("[Content_Types].xml"))
    ct_decls = _prefixes(book.z.read("[Content_Types].xml"))
    wbrels_path = "xl/_rels/workbook.xml.rels"
    wbrels = ET.fromstring(book.z.read(wbrels_path))
    wbrels_decls = _prefixes(book.z.read(wbrels_path))
    shared = {}
    for i, text in enumerate(book.shared):
        shared.setdefault(text, i)
    final_values: dict[str, dict[tuple[int, int], tuple[str, Any, int]]] = {}

    # each opened sheet: deleted, or patched when the grid changed it
    for meta in book.sheets:
        edit_of = next((s for s in sheets if s.id == meta["id"]), None)
        path = meta["path"]
        if edit_of is None:
            rid = meta["el"].get(f"{R}id")
            for rel in list(wbrels):
                if rel.get("Id") == rid:
                    wbrels.remove(rel)
            if path:
                drop |= _owned_parts(book, path)
            continue
        final_values[edit_of.name] = _sheet_values(book, path, edit_of)
        if path is None or edit_of.cells is None:
            continue
        raw = book.z.read(path)
        root = ET.fromstring(raw)
        old = _raw_cells(book, path)
        home = meta["name"]
        if edit_of.cells is not None:
            _tables(book, path, edit_of, out, notes)
            _rewrite_sheet_data(root, edit_of, old, shared, notes)
            _rewrite_cols(root, edit_of)
        if edit_of.moves:
            _move_sheet_refs(root, edit_of.moves, home,
                             lambda f, h=home: plan.formula(f, h))
        if edit_of.merges is not None:
            _set_merges(root, edit_of.merges)
        if edit_of.freeze is not None:
            _rewrite_freeze(root, edit_of.freeze)
        if edit_of.filter is not ...:
            _set_filter(root, edit_of)
        if edit_of.cells is not None:
            _set_dimension(root, edit_of.cells)
        out[path] = to_xml(root, _prefixes(raw))
        if edit_of.moves:
            _move_sheet_parts(book, path, edit_of, plan, out, notes)

    # new sheets
    taken = {p for p in book.names}
    rel_ids = {rel.get("Id") for rel in wbrels}
    new_rid: dict[str, str] = {}
    for s in sheets:
        if not s.new:
            continue
        n = 1
        while f"xl/worksheets/sheet{n}.xml" in taken:
            n += 1
        path = f"xl/worksheets/sheet{n}.xml"
        taken.add(path)
        k = 1
        while f"rId{k}" in rel_ids:
            k += 1
        rid = f"rId{k}"
        rel_ids.add(rid)
        new_rid[s.id] = rid
        ET.SubElement(wbrels, f"{PR}Relationship", {"Id": rid, "Type": WS_TYPE,
                                                    "Target": f"worksheets/sheet{n}.xml"})
        ET.SubElement(ct_root, f"{{{CT_NS}}}Override", {"PartName": "/" + path,
                                                       "ContentType": WS_CT})
        root = ET.Element(f"{M}worksheet")
        ET.SubElement(ET.SubElement(root, f"{M}sheetViews"), f"{M}sheetView",
                      {"workbookViewId": "0"})
        ET.SubElement(root, f"{M}sheetFormatPr", {"defaultRowHeight": "15"})
        ET.SubElement(root, f"{M}sheetData")
        ET.SubElement(root, f"{M}pageMargins", {"left": "0.7", "right": "0.7", "top": "0.75",
                                                "bottom": "0.75", "header": "0.3",
                                                "footer": "0.3"})
        _rewrite_sheet_data(root, s, {}, shared, notes)
        _rewrite_cols(root, s)
        if s.merges:
            _set_merges(root, s.merges)
        if s.freeze:
            _rewrite_freeze(root, s.freeze)
        if isinstance(s.filter, _Filter):
            _set_filter(root, s)
        _set_dimension(root, s.cells or {})
        out[path] = to_xml(root, [("", MAIN), ("r", REL_NS)])
        final_values[s.name] = {k: (c.t, c.v, c.xf) for k, c in (s.cells or {}).items()}

    # the workbook part: sheets in their order, names, defined names, calculation
    wb_raw = book.z.read("xl/workbook.xml")
    wb = ET.fromstring(wb_raw)
    holder = wb.find(f"{M}sheets")
    old_els = {s["id"]: s["el"] for s in book.sheets}
    old_index = {s["id"]: i for i, s in enumerate(book.sheets)}
    for child in list(holder):
        holder.remove(child)
    used_ids = {int(el.get("sheetId")) for el in old_els.values()
                if (el.get("sheetId") or "").isdigit()}
    for s in sheets:
        if s.new:
            sid = max(used_ids | {0}) + 1
            used_ids.add(sid)
            el = ET.Element(f"{M}sheet", {"name": s.name, "sheetId": str(sid),
                                          f"{R}id": new_rid[s.id]})
        else:
            el = _copy(old_els[s.id])
            el.set("name", s.name)
        if s.hidden:
            if el.get("state") != "veryHidden":
                el.set("state", "hidden")
        else:
            el.attrib.pop("state", None)
        holder.append(el)
    new_pos = {sid: i for i, sid in enumerate(final_ids)}
    names_el = wb.find(f"{M}definedNames")
    if names_el is not None:
        for dn in list(names_el):
            local = dn.get("localSheetId")
            if local is not None:
                try:
                    old_id = book.sheets[int(local)]["id"]
                except (ValueError, IndexError):
                    old_id = None
                if old_id not in new_pos:
                    names_el.remove(dn)
                    continue
                dn.set("localSheetId", str(new_pos[old_id]))
            if dn.text:
                dn.text = plan.formula(dn.text, None)
        if not len(names_el):
            wb.remove(names_el)
    views = wb.find(f"{M}bookViews/{M}workbookView")
    if views is not None:
        active = edit.get("active")
        first_shown = next(i for i, s in enumerate(sheets) if not s.hidden)
        pick = active if isinstance(active, int) and not isinstance(active, bool) and \
            0 <= active < len(sheets) and not sheets[active].hidden else first_shown
        views.set("activeTab", str(pick))
        if "firstSheet" in views.attrib:
            views.set("firstSheet", "0")
    calc = wb.find(f"{M}calcPr")
    if calc is None:
        calc = ET.Element(f"{M}calcPr")
        order = ("fileVersion fileSharing workbookPr workbookProtection bookViews sheets "
                 "functionGroups externalReferences definedNames calcPr oleSize "
                 "customWorkbookViews pivotCaches smartTagPr smartTagTypes webPublishing "
                 "fileRecoveryPr webPublishObjects extLst").split()
        _place(wb, calc, order)
    calc.set("fullCalcOnLoad", "1")
    out["xl/workbook.xml"] = to_xml(wb, _prefixes(wb_raw))
    del old_index

    # the calculation chain is Excel's to rebuild
    if "xl/calcChain.xml" in book.names:
        drop.add("xl/calcChain.xml")
        for rel in list(wbrels):
            if (rel.get("Target") or "").endswith("calcChain.xml"):
                wbrels.remove(rel)
    for ov in list(ct_root):
        if ov.get("PartName", "").lstrip("/") in drop:
            ct_root.remove(ov)
    out[wbrels_path] = to_xml(wbrels, wbrels_decls)
    out["[Content_Types].xml"] = to_xml(ct_root, ct_decls)

    # charts: ranges moved and renamed, cached points from the saved values
    _charts(book, plan, final_values, out, drop)
    added = formats.part()
    if added is not None:
        out["xl/styles.xml"] = added

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        written = set()
        for info in book.z.infolist():
            if info.filename in drop:
                continue
            if info.filename in out:
                dst.writestr(_info_like(info), out[info.filename])
            else:
                dst.writestr(info, book.z.read(info.filename))
            written.add(info.filename)
        for path, body in out.items():
            if path not in written and path not in drop:
                dst.writestr(path, body)
    return buf.getvalue(), notes


def _info_like(info: zipfile.ZipInfo) -> zipfile.ZipInfo:
    new = zipfile.ZipInfo(info.filename, date_time=info.date_time)
    new.compress_type = zipfile.ZIP_DEFLATED
    new.external_attr = info.external_attr
    return new


def _owned_parts(book: _Book, path: str) -> set[str]:
    """A deleted sheet's part, its relationships and the drawings, charts, comments and
    tables only it uses."""
    owned = {path}
    rels_path, raw = _rels_doc(book.z, book.names, path)
    if raw is None:
        return owned
    owned.add(rels_path)
    for target, kind_ in grid._rels(book.z, book.names, path).values():
        if kind_ in ("drawing", "comments", "vmlDrawing", "table", "threadedComment"):
            owned.add(target)
            if kind_ == "drawing":
                inner_path, inner = _rels_doc(book.z, book.names, target)
                if inner is not None:
                    owned.add(inner_path)
                    for t2, k2 in grid._rels(book.z, book.names, target).values():
                        if k2 == "chart":
                            owned.add(t2)
                            cp, craw = _rels_doc(book.z, book.names, t2)
                            if craw is not None:
                                owned.add(cp)
    return owned & book.names


def _set_merges(root: ET.Element, merges: list[tuple[int, int, int, int]]) -> None:
    el = root.find(f"{M}mergeCells")
    real = [m for m in merges if (m[0], m[1]) != (m[2], m[3])]
    if el is not None:
        root.remove(el)
    if not real:
        return
    el = ET.Element(f"{M}mergeCells", {"count": str(len(real))})
    for r1, c1, r2, c2 in real:
        ET.SubElement(el, f"{M}mergeCell", {"ref": range_ref(r1, c1, r2, c2)})
    _place(root, el)


def _criteria_key(columns: list[dict[str, Any]]) -> str:
    """Filter criteria compared as the file writes them (a condition's value is text)."""
    def text(v: Any) -> str:
        return _num_text(v) if isinstance(v, (int, float)) and not isinstance(v, bool) \
            else str(v)
    return json.dumps([{**c, **({"customFilters": {**c["customFilters"], "customFilters": [
        {**x, "val": text(x["val"])} for x in c["customFilters"]["customFilters"]]}}
        if "customFilters" in c else {})} for c in columns], sort_keys=True)


def _set_filter(root: ET.Element, edit: _SheetEdit) -> None:
    """The sheet's autofilter as the grid left it: kept as the file had it when its range
    and criteria did not change, else written from the grid (its range, each column's
    values kept or conditions)."""
    af = root.find(f"{M}autoFilter")
    want: Optional[_Filter] = edit.filter
    if af is not None:
        had = af.get("ref")
        moved = edit.moves.area(had) if had else None
        same_criteria = want is not None and not edit.moves.cols and not any(
            "unread" in c for c in _filter_columns(af)) and \
            _criteria_key(_filter_columns(af)) == _criteria_key(want.columns)
        if want is not None and moved is not None and same_criteria and \
                parse_range(moved) == parse_range(want.ref):
            af.set("ref", moved)
            return
        root.remove(af)
    if want is None:
        return
    el = ET.Element(f"{M}autoFilter", {"ref": want.ref})
    for col in sorted(want.columns, key=lambda c: c["colId"]):
        fc = ET.SubElement(el, f"{M}filterColumn", {"colId": str(col["colId"])})
        if "filters" in col:
            box = ET.SubElement(fc, f"{M}filters",
                                {"blank": "1"} if col["filters"].get("blank") else {})
            for v in col["filters"]["filters"]:
                ET.SubElement(box, f"{M}filter", {"val": _xml_text(v)})
        else:
            custom = col["customFilters"]
            box = ET.SubElement(fc, f"{M}customFilters",
                                {"and": "1"} if custom.get("and") else {})
            for c in custom["customFilters"]:
                val = c["val"]
                ET.SubElement(box, f"{M}customFilter", {
                    "operator": c["operator"],
                    "val": _num_text(val) if isinstance(val, (int, float)) else _xml_text(val)})
    _place(root, el)


def _set_dimension(root: ET.Element, cells: Mapping[tuple[int, int], _Cell]) -> None:
    dim = root.find(f"{M}dimension")
    if not cells:
        ref = "A1"
    else:
        rows = [r for r, _c in cells]
        cols = [c for _r, c in cells]
        ref = range_ref(min(rows), min(cols), max(rows), max(cols))
    if dim is None:
        dim = ET.Element(f"{M}dimension")
        _place(root, dim)
    dim.set("ref", ref)


def _move_sheet_parts(book: _Book, path: str, edit: _SheetEdit, plan: _Plan,
                      out: dict[str, bytes], notes: list[str]) -> None:
    """The parts a sheet owns that point at its cells, moved with its rows and columns:
    drawing anchors, tables, comments and their boxes."""
    moves = edit.moves
    for target, kind_ in grid._rels(book.z, book.names, path).values():
        if target not in book.names:
            continue
        raw = out.get(target) or book.z.read(target)
        if kind_ == "drawing":
            root = ET.fromstring(raw)
            for anchor in root:
                frm, to = anchor.find(f"{XDR}from"), anchor.find(f"{XDR}to")
                if frm is None:
                    continue
                try:
                    r1, c1 = int(frm.findtext(f"{XDR}row") or 0), int(frm.findtext(f"{XDR}col")
                                                                       or 0)
                    r2 = int(to.findtext(f"{XDR}row") or r1) if to is not None else r1
                    c2 = int(to.findtext(f"{XDR}col") or c1) if to is not None else c1
                except ValueError:
                    continue
                rows = moves.rows.span(r1, r2) or (moves.rows.map(r1) or 0,) * 2
                cols = moves.cols.span(c1, c2) or (moves.cols.map(c1) or 0,) * 2
                frm.find(f"{XDR}row").text, frm.find(f"{XDR}col").text = \
                    str(rows[0]), str(cols[0])
                if to is not None and to.find(f"{XDR}row") is not None:
                    to.find(f"{XDR}row").text, to.find(f"{XDR}col").text = \
                        str(rows[1]), str(cols[1])
            out[target] = to_xml(root, _prefixes(raw))
        elif kind_ == "comments":
            root = ET.fromstring(raw)
            holder = root.find(f"{M}commentList")
            for cm in list(holder if holder is not None else []):
                got = moves.area(cm.get("ref") or "")
                if got is None:
                    holder.remove(cm)
                else:
                    cm.set("ref", got)
            out[target] = to_xml(root, _prefixes(raw))
        elif kind_ == "vmlDrawing":
            text = raw.decode("utf-8", "replace")

            def box(m: re.Match) -> str:
                r = moves.rows.map(int(m.group(2)))
                c = moves.cols.map(int(m.group(4)))
                if r is None or c is None:
                    return m.group(0)
                return f"{m.group(1)}{r}{m.group(3)}{c}{m.group(5)}"
            text = re.sub(r"(<x:Row>)(\d+)(</x:Row>\s*<x:Column>)(\d+)(</x:Column>)", box, text)
            out[target] = text.encode("utf-8")


def _tables(book: _Book, path: str, edit: _SheetEdit, out: dict[str, bytes],
            notes: list[str]) -> None:
    """The sheet's tables moved with its rows and columns, each column named as its header
    cell reads (Excel requires the two to agree; an empty header cell takes the column's
    name, as Excel fills it): a column kept keeps its own entry and formulas."""
    for target, kind_ in grid._rels(book.z, book.names, path).values():
        if kind_ != "table" or target not in book.names:
            continue
        raw = book.z.read(target)
        root = ET.fromstring(raw)
        try:
            _r1, oc1, _r2, _c2 = parse_range(root.get("ref") or "")
        except ValueError:
            continue
        got = edit.moves.area(root.get("ref") or "")
        if got is None:
            notes.append(f"A table on {edit.name} lost all its cells; Excel may offer to "
                         "repair the file.")
            continue
        root.set("ref", got)
        af = root.find(f"{M}autoFilter")
        if af is not None:
            af.set("ref", got)
            if edit.moves.cols:
                for fc in list(af.iterfind(f"{M}filterColumn")):
                    af.remove(fc)
        holder = root.find(f"{M}tableColumns")
        if holder is not None and edit.cells is not None:
            r1, c1, _r2, c2 = parse_range(got)
            old = list(holder)
            for el in old:
                holder.remove(el)
            used = {int(el.get("id")) for el in old if (el.get("id") or "").isdigit()}
            taken: set[str] = set()
            header = root.get("headerRowCount", "1") != "0"
            for k, c in enumerate(range(c1, c2 + 1)):
                origin = edit.moves.cols.origin(c)
                idx = origin - oc1 if origin is not None else -1
                el = old[idx] if 0 <= idx < len(old) else None
                if el is None:
                    nid = max(used | {0}) + 1
                    used.add(nid)
                    el = ET.Element(f"{M}tableColumn", {"id": str(nid)})
                cell = edit.cells.get((r1, c))
                text = str(cell.v) if header and cell is not None and cell.t and \
                    cell.v not in (None, "") else ""
                name = text or el.get("name") or f"Column{k + 1}"
                base, n = name, 2
                while name.lower() in taken:
                    name, n = f"{base}{n}", n + 1
                taken.add(name.lower())
                el.set("name", name)
                if header and name != text:
                    edit.cells[(r1, c)] = _Cell("s", name, None, cell.xf if cell else 0)
                holder.append(el)
            holder.set("count", str(len(holder)))
        out[target] = to_xml(root, _prefixes(raw))


def _charts(book: _Book, plan: _Plan, values: Mapping[str, Mapping], out: dict[str, bytes],
            drop: set[str]) -> None:
    """Every chart part kept: its ranges through ``plan`` and its cached points from the
    saved values of the cells they name."""
    for path in sorted(book.names):
        if not re.fullmatch(r"xl/charts/chart[^/]*\.xml", path) or path in drop:
            continue
        raw = book.z.read(path)
        root = ET.fromstring(raw)
        changed = False
        for f in root.iter(f"{C}f"):
            text = f.text or ""
            new = plan.formula(text, None)
            if new != text:
                f.text = new
                changed = True
        # categories given as numbers over cells of text (as openpyxl writes them) are text,
        # as Excel saves them on recalculating: their cache could hold none of the labels
        for axis in (*root.iter(f"{C}cat"), *root.iter(f"{C}xVal")):
            num = axis.find(f"{C}numRef")
            f = num.find(f"{C}f") if num is not None else None
            if f is None or not f.text or "#REF!" in f.text:
                continue
            got = _points(f.text, values, book, numeric=False, kinds=True)
            if got is not None and any(kind != "n" for kind in got[2]):
                axis.remove(num)
                ref = ET.SubElement(axis, f"{C}strRef")
                ET.SubElement(ref, f"{C}f").text = f.text
                changed = True
        for holder_tag, cache_tag in ((f"{C}numRef", f"{C}numCache"),
                                      (f"{C}strRef", f"{C}strCache")):
            for holder in root.iter(holder_tag):
                f = holder.find(f"{C}f")
                if f is None or not f.text or "#REF!" in f.text:
                    continue
                pts = _points(f.text, values, book, numeric=holder_tag.endswith("numRef"))
                if pts is None:
                    continue
                cache = holder.find(cache_tag)
                if cache is None:
                    cache = ET.SubElement(holder, cache_tag)
                fmt = cache.find(f"{C}formatCode")
                for child in list(cache):
                    if child.tag in (f"{C}pt", f"{C}ptCount"):
                        cache.remove(child)
                at = 1 if fmt is not None else 0
                cache.insert(at, ET.Element(f"{C}ptCount", {"val": str(pts[0])}))
                for i, (idx, text) in enumerate(pts[1]):
                    pt = ET.Element(f"{C}pt", {"idx": str(idx)})
                    ET.SubElement(pt, f"{C}v").text = text
                    cache.insert(at + 1 + i, pt)
                changed = True
        if changed:
            out[path] = to_xml(root, _prefixes(raw))


def _points(ref_text: str, values: Mapping[str, Mapping], book: _Book, numeric: bool,
            kinds: bool = False) -> Optional[tuple]:
    """(count, [(index, cached text)]) of a chart's range from the saved values; None when
    the range is not one sheet's cells (a name, a list of ranges)."""
    m = re.fullmatch(r"\(?((?:'(?:[^']|'')+'|[^!'()]+))!(\$?[A-Za-z]{1,3}\$?\d+"
                     r"(?::\$?[A-Za-z]{1,3}\$?\d+)?)\)?", ref_text.strip())
    if not m:
        return None
    sheet = unquote_sheet(m.group(1))
    key = next((k for k in values if k.lower() == sheet.lower()), None)
    if key is None:
        return None
    cells = values[key]
    try:
        r1, c1, r2, c2 = parse_range(m.group(2))
    except ValueError:
        return None
    coords = [(r, c) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]
    pts = []
    seen: list[str] = []
    for i, rc in enumerate(coords):
        got = cells.get(rc)
        if got is None or got[0] == "":
            continue
        t, v, xf = got
        seen.append(t)
        if numeric:
            if t == "n":
                pts.append((i, _num_text(v)))
        elif t == "n":
            code = book.formats[xf] if 0 <= xf < len(book.formats) else "General"
            pts.append((i, grid.format_value(_num_text(v), code, book.date1904)[0]))
        elif t == "b":
            pts.append((i, "TRUE" if v else "FALSE"))
        else:
            pts.append((i, str(v)))
    return (len(coords), pts, seen) if kinds else (len(coords), pts)


__all__ = ["EditRefused", "editable", "save", "Axis", "Moves", "shifted_formula",
           "rewrite_refs", "EDITABLE"]
