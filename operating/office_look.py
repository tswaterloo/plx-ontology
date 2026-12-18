"""How an Office file draws what the document editor shows but does not edit as text: colours
(a theme's scheme colours and their changes), Word borders, cell shading and table-style
conditional formatting, a PowerPoint shape's fill, outline and outline shape, and a chart's
own cached data. Stdlib only; read by ``office_edit`` (``app/src/components/doc-editor`` draws
the result).

Everything here reads what the file says (its theme, its styles, its chart part's cache); what
a file names that this does not draw is said to the caller (``None`` or a ``kept`` entry), never
drawn as something else.
"""
from __future__ import annotations

import colorsys
import re
from typing import Any, Callable, Iterable, Mapping, Optional

HEX6 = re.compile(r"[0-9A-Fa-f]{6}")
EMU_PER_PT = 12700

# ------------------------------------------------------------------------- colours

# DrawingML's preset colour names a file may use (ECMA-376 20.1.10.48, ST_PresetColorVal): the
# common subset; a name not here is not drawn (``None``)
_PRESET = {"black": "000000", "white": "FFFFFF", "red": "FF0000", "green": "008000", "blue": "0000FF",
           "yellow": "FFFF00", "gray": "808080", "grey": "808080", "darkGray": "A9A9A9",
           "lightGray": "D3D3D3", "orange": "FFA500", "navy": "000080", "purple": "800080"}
# a slide master's colour map: which theme colour a text/background name means
_DEFAULT_MAP = {"bg1": "lt1", "tx1": "dk1", "bg2": "lt2", "tx2": "dk2"}


class Theme:
    """A package's theme colours (``a:clrScheme``) and the master's colour map."""

    def __init__(self, scheme: Mapping[str, str], cmap: Optional[Mapping[str, str]] = None) -> None:
        self.scheme = dict(scheme)
        self.cmap = dict(_DEFAULT_MAP)
        self.cmap.update(cmap or {})

    @classmethod
    def read(cls, root: Any) -> "Theme":
        """From a theme part's element tree (``office_edit.tree``) or nothing."""
        scheme: dict[str, str] = {}
        for n in (root.walk() if root is not None else []):
            if n.name != "a:clrScheme":
                continue
            for c in n.children:
                name = c.name.split(":", 1)[-1]
                got = None
                for v in c.children:
                    if v.name == "a:srgbClr" and HEX6.fullmatch(v.attrs.get("val", "")):
                        got = v.attrs["val"]
                    elif v.name == "a:sysClr" and HEX6.fullmatch(v.attrs.get("lastClr", "")):
                        got = v.attrs["lastClr"]
                if got:
                    scheme[name] = got.upper()
            break
        return cls(scheme)

    def scheme_hex(self, name: str) -> Optional[str]:
        return self.scheme.get(self.cmap.get(name, name))


def _apply_mods(hex6: str, mods: Iterable[Any]) -> str:
    r, g, b = (int(hex6[i:i + 2], 16) / 255 for i in (0, 2, 4))
    h, lum, s = colorsys.rgb_to_hls(r, g, b)
    for m in mods:
        v = m.attrs.get("val", "")
        if not v.lstrip("-").isdigit():
            continue
        f = int(v) / 100000
        name = m.name.split(":", 1)[-1]
        if name == "lumMod":
            lum *= f
        elif name == "lumOff":
            lum += f
        elif name == "tint":          # towards white
            r, g, b = colorsys.hls_to_rgb(h, lum, s)
            r, g, b = (c + (1 - c) * (1 - f) for c in (r, g, b))
            h, lum, s = colorsys.rgb_to_hls(r, g, b)
        elif name == "shade":         # towards black
            r, g, b = colorsys.hls_to_rgb(h, lum, s)
            r, g, b = (c * f for c in (r, g, b))
            h, lum, s = colorsys.rgb_to_hls(r, g, b)
    lum = min(1.0, max(0.0, lum))
    r, g, b = colorsys.hls_to_rgb(h, lum, s)
    return "".join(f"{round(c * 255):02X}" for c in (r, g, b))


def color(fill: Any, theme: Optional[Theme]) -> Optional[str]:
    """The colour a DrawingML colour holder says (``a:solidFill``, a line's fill, ``a:fgClr``)
    as ``#RRGGBB`` (with ``alpha``: ``rgba(...)``), or None when it names nothing this draws."""
    if fill is None:
        return None
    for c in fill.children:
        base = None
        if c.name == "a:srgbClr" and HEX6.fullmatch(c.attrs.get("val", "")):
            base = c.attrs["val"].upper()
        elif c.name == "a:schemeClr" and theme is not None:
            base = theme.scheme_hex(c.attrs.get("val", ""))
        elif c.name == "a:sysClr":
            base = c.attrs.get("lastClr") if HEX6.fullmatch(c.attrs.get("lastClr", "")) else None
        elif c.name == "a:prstClr":
            base = _PRESET.get(c.attrs.get("val", ""))
        if not base:
            continue
        mods = [m for m in c.children if m.name != "a:alpha"]
        out = _apply_mods(base, mods) if mods else base
        alpha = next((m for m in c.children if m.name == "a:alpha"), None)
        if alpha is not None and alpha.attrs.get("val", "").isdigit():
            a = int(alpha.attrs["val"]) / 100000
            rgb = ",".join(str(int(out[i:i + 2], 16)) for i in (0, 2, 4))
            return f"rgba({rgb},{a:g})"
        return "#" + out
    return None


# ------------------------------------------------------------------------- Word borders and tables

_W_LINE = {"single": "solid", "thick": "solid", "double": "double", "dotted": "dotted",
           "dashed": "dashed", "dotDash": "dashed", "dotDotDash": "dotted", "triple": "double",
           "dashSmallGap": "dashed", "inset": "inset", "outset": "outset",
           "threeDEmboss": "ridge", "threeDEngrave": "groove", "wave": "solid", "doubleWave": "double"}
NONE_BORDER = "none"


def w_border(node: Any) -> Optional[str]:
    """A Word border element (``w:top``, ``w:insideH`` ...) as a CSS border, ``"none"`` when it
    takes the border away, None when it says nothing this draws."""
    if node is None:
        return None
    val = node.attrs.get("w:val", "")
    if val in ("nil", "none"):
        return NONE_BORDER
    style = _W_LINE.get(val)
    if style is None:
        return None
    sz = node.attrs.get("w:sz", "")
    width = max(0.25, int(sz) / 8) if sz.isdigit() else 0.5
    if style == "double":
        width = max(width * 3, 1.5)
    col = node.attrs.get("w:color", "auto")
    css_col = "#" + col.upper() if HEX6.fullmatch(col) else "#000000"
    return f"{width:g}pt {style} {css_col}"


W_EDGES = ("top", "left", "bottom", "right", "insideH", "insideV")


def w_borders(holder: Any) -> dict[str, str]:
    """``w:tblBorders`` / ``w:tcBorders``: each edge it sets (``start``/``end`` read as left/right)."""
    out: dict[str, str] = {}
    if holder is None:
        return out
    for c in holder.children:
        edge = c.name.split(":", 1)[-1]
        edge = {"start": "left", "end": "right"}.get(edge, edge)
        if edge in W_EDGES:
            got = w_border(c)
            if got is not None:
                out[edge] = got
    return out


def w_shading(shd: Any) -> Optional[str]:
    """A ``w:shd``'s fill as a CSS colour (a solid pattern's colour when it is one)."""
    if shd is None:
        return None
    val = shd.attrs.get("w:val", "clear")
    if val == "solid":
        col = shd.attrs.get("w:color", "")
        return "#" + col.upper() if HEX6.fullmatch(col) else None
    fill = shd.attrs.get("w:fill", "")
    return "#" + fill.upper() if HEX6.fullmatch(fill) else None


# the table look's bits (ECMA-376 17.4.56 w:tblLook's w:val, the transitional form)
_LOOK_BITS = {"firstRow": 0x0020, "lastRow": 0x0040, "firstColumn": 0x0080, "lastColumn": 0x0100,
              "noHBand": 0x0200, "noVBand": 0x0400}


def table_look(look: Any) -> dict[str, bool]:
    """Which of a table style's conditional parts a table turns on (``w:tblLook``); a table
    that says nothing has every bit off (ECMA-376's default), its bands on."""
    out = {k: False for k in _LOOK_BITS}
    if look is None:
        return out
    v = look.attrs.get("w:val", "")
    if re.fullmatch(r"[0-9A-Fa-f]{1,4}", v):
        bits = int(v, 16)
        out = {k: bool(bits & b) for k, b in _LOOK_BITS.items()}
    for k in _LOOK_BITS:
        a = look.attrs.get(f"w:{k}")
        if a is not None:
            out[k] = a.lower() in ("1", "true", "on")
    return out


# the order Word applies a table style's conditional parts in, the later on top
COND_ORDER = ("wholeTable", "band1Vert", "band2Vert", "band1Horz", "band2Horz", "firstCol",
              "lastCol", "firstRow", "lastRow", "neCell", "nwCell", "seCell", "swCell")


def cell_conditions(row: int, col: int, rows: int, cols: int, look: Mapping[str, bool],
                    header_rows: int, row_band: int, col_band: int) -> list[str]:
    """The conditional parts of a table style that apply to the cell at (row, col), in the
    order they apply (``COND_ORDER``)."""
    on: set[str] = {"wholeTable"}
    first_row = look.get("firstRow") and row < max(1, header_rows)
    last_row = look.get("lastRow") and row == rows - 1
    first_col = look.get("firstColumn") and col == 0
    last_col = look.get("lastColumn") and col == cols - 1
    if first_row:
        on.add("firstRow")
    if last_row:
        on.add("lastRow")
    if first_col:
        on.add("firstCol")
    if last_col:
        on.add("lastCol")
    if not look.get("noHBand") and not first_row and not last_row:
        start = max(1, header_rows) if look.get("firstRow") else 0
        band = ((row - start) // max(1, row_band)) % 2
        on.add("band1Horz" if band == 0 else "band2Horz")
    if not look.get("noVBand") and not first_col and not last_col:
        start = 1 if look.get("firstColumn") else 0
        band = ((col - start) // max(1, col_band)) % 2
        on.add("band1Vert" if band == 0 else "band2Vert")
    if first_row and first_col:
        on.add("nwCell")
    if first_row and last_col:
        on.add("neCell")
    if last_row and first_col:
        on.add("swCell")
    if last_row and last_col:
        on.add("seCell")
    return [c for c in COND_ORDER if c in on]


# ------------------------------------------------------------------------- PowerPoint shapes

def _adj(geom: Any, name: str, default: float) -> float:
    for gd in geom.walk() if geom is not None else []:
        if gd.name == "a:gd" and gd.attrs.get("name") == name:
            m = re.fullmatch(r"val\s+(-?\d+)", gd.attrs.get("fmla", ""))
            if m:
                return int(m.group(1)) / 100000
    return default


def shape_outline_css(geom: Any, w_emu: int, h_emu: int) -> tuple[Optional[str], bool]:
    """(CSS for the outline shape, whether it is drawn as the file has it) of a preset
    geometry: rectangles, rounded rectangles and ellipses by border radius, the arrow and
    chevron family by a clip path. Any other preset is drawn as its bounding rectangle and
    said (False)."""
    prst = geom.attrs.get("prst", "rect") if geom is not None else "rect"
    short = max(1, min(w_emu, h_emu))
    if prst == "rect":
        return None, True
    if prst in ("roundRect", "snipRoundRect", "round2SameRect"):
        r = _adj(geom, "adj", 0.16667) * short
        return f"border-radius:{r / EMU_PER_PT:.2f}pt", True
    if prst in ("ellipse", "flowChartConnector"):
        return "border-radius:50%", True
    w, h = max(1, w_emu), max(1, h_emu)
    if prst in ("homePlate", "chevron"):
        a = min(_adj(geom, "adj", 0.5) * short / w, 1.0) * 100
        if prst == "homePlate":
            return f"clip-path:polygon(0 0,{100 - a:.2f}% 0,100% 50%,{100 - a:.2f}% 100%,0 100%)", True
        return (f"clip-path:polygon(0 0,{100 - a:.2f}% 0,100% 50%,{100 - a:.2f}% 100%,0 100%,"
                f"{a:.2f}% 50%)"), True
    if prst in ("rightArrow", "leftArrow", "downArrow", "upArrow"):
        stem = _adj(geom, "adj1", 0.5) * 100
        head = _adj(geom, "adj2", 0.5) * short
        lo, hi = (100 - stem) / 2, (100 + stem) / 2
        across = prst in ("rightArrow", "leftArrow")
        hp = min(head / (w if across else h), 1.0) * 100
        neck = 100 - hp
        if prst == "rightArrow":
            pts = [(0, lo), (neck, lo), (neck, 0), (100, 50), (neck, 100), (neck, hi), (0, hi)]
        elif prst == "leftArrow":
            pts = [(100, lo), (hp, lo), (hp, 0), (0, 50), (hp, 100), (hp, hi), (100, hi)]
        elif prst == "downArrow":
            pts = [(lo, 0), (hi, 0), (hi, neck), (100, neck), (50, 100), (0, neck), (lo, neck)]
        else:
            pts = [(lo, 100), (hi, 100), (hi, hp), (100, hp), (50, 0), (0, hp), (lo, hp)]
        return "clip-path:polygon(" + ",".join(f"{x:.2f}% {y:.2f}%" for x, y in pts) + ")", True
    if prst == "triangle":
        return "clip-path:polygon(50% 0,100% 100%,0 100%)", True
    if prst == "diamond":
        return "clip-path:polygon(50% 0,100% 50%,50% 100%,0 50%)", True
    if prst == "parallelogram":
        a = min(_adj(geom, "adj", 0.25) * short / w, 1.0) * 100
        return f"clip-path:polygon({a:.2f}% 0,100% 0,{100 - a:.2f}% 100%,0 100%)", True
    return None, False


def line_css(ln: Any, theme: Optional[Theme]) -> Optional[str]:
    """A DrawingML outline (``a:ln``) as a CSS border; ``"none"`` for no line."""
    if ln is None:
        return None
    if ln.kid("a:noFill") is not None:
        return "none"
    col = color(ln.kid("a:solidFill"), theme)
    if col is None:
        return None
    w = ln.attrs.get("w", "")
    width = int(w) / EMU_PER_PT if w.isdigit() else 0.75
    dash = ln.find("a:prstDash")
    style = "dashed" if dash is not None and "dash" in dash.attrs.get("val", "").lower() else \
        "dotted" if dash is not None and "dot" in dash.attrs.get("val", "").lower() else "solid"
    return f"{max(width, 0.25):g}pt {style} {col}"


# ------------------------------------------------------------------------- charts

_CHART_KINDS = {"c:barChart": "bar", "c:bar3DChart": "bar", "c:lineChart": "line",
                "c:line3DChart": "line", "c:pieChart": "pie", "c:pie3DChart": "pie",
                "c:doughnutChart": "doughnut", "c:areaChart": "area", "c:area3DChart": "area",
                "c:scatterChart": "scatter", "c:radarChart": "radar", "c:bubbleChart": "bubble",
                "c:stockChart": "stock", "c:surfaceChart": "surface", "c:ofPieChart": "pie"}
DRAWN_CHARTS = frozenset({"bar", "line", "pie", "doughnut", "area"})


def _cache(ref: Any, text_of: Callable[[Any], str]) -> list[Optional[str]]:
    """A chart reference's cached points (``c:strCache`` / ``c:numCache``) in index order."""
    if ref is None:
        return []
    cache = next((n for n in ref.walk() if n.name in ("c:strCache", "c:numCache", "c:strLit", "c:numLit")), None)
    if cache is None:
        return []
    count = cache.kid("c:ptCount")
    n = int(count.attrs.get("val", "0")) if count is not None and count.attrs.get("val", "").isdigit() else 0
    pts: dict[int, str] = {}
    for pt in cache.kids("c:pt"):
        idx = pt.attrs.get("idx", "")
        v = pt.kid("c:v")
        if idx.isdigit() and v is not None:
            pts[int(idx)] = text_of(v)
    n = max(n, max(pts) + 1 if pts else 0)
    return [pts.get(i) for i in range(n)]


def _rich_text(node: Any, text_of: Callable[[Any], str]) -> str:
    if node is None:
        return ""
    return " ".join("".join(text_of(t) for t in p.walk() if t.name == "a:t")
                    for p in node.walk() if p.name == "a:p").strip()


def read_chart(root: Any, text_of: Callable[[Any], str], theme: Optional[Theme]) -> dict[str, Any]:
    """A chart part (``c:chartSpace``) as the editor draws it, from the chart's own cached
    values: its kind, title, categories, every series (name, colour, values) and how its
    values are written. A kind the editor does not draw is still named (``drawn``: False)."""
    chart = root.find("c:chartSpace", "c:chart") if root is not None else None
    plot = chart.kid("c:plotArea") if chart is not None else None
    out: dict[str, Any] = {"kind": "unknown", "drawn": False, "title": "", "categories": [],
                           "series": [], "dir": "col", "grouping": "clustered", "labels": False,
                           "format": None, "legend": False, "axis": {}}
    if plot is None:
        return out
    group = next((c for c in plot.children if c.name in _CHART_KINDS), None)
    if group is None:
        return out
    kind = _CHART_KINDS[group.name]
    out["kind"] = kind
    out["drawn"] = kind in DRAWN_CHARTS
    title = chart.kid("c:title")
    if title is not None:
        out["title"] = _rich_text(title, text_of)
    deleted = chart.kid("c:autoTitleDeleted")
    if not out["title"] and deleted is not None and deleted.attrs.get("val") == "0" and len(group.kids("c:ser")) == 1:
        tx = group.kid("c:ser").find("c:tx") if group.kid("c:ser") is not None else None
        out["title"] = next((v for v in _cache(tx, text_of) if v), "") if tx is not None else ""
    bar_dir = group.kid("c:barDir")
    if bar_dir is not None:
        out["dir"] = bar_dir.attrs.get("val", "col")
    grouping = group.kid("c:grouping")
    if grouping is not None:
        out["grouping"] = grouping.attrs.get("val", "clustered")
    labels = group.kid("c:dLbls")
    if labels is not None:
        show = labels.kid("c:showVal")
        out["labels"] = show is not None and show.attrs.get("val", "1") in ("1", "true")
        fmt = labels.kid("c:numFmt")
        if fmt is not None:
            out["format"] = fmt.attrs.get("formatCode")
    out["legend"] = chart.kid("c:legend") is not None
    for ax in plot.children:
        if ax.name in ("c:catAx", "c:valAx", "c:dateAx"):
            scaling = ax.kid("c:scaling")
            entry: dict[str, Any] = {}
            if scaling is not None:
                orient = scaling.kid("c:orientation")
                if orient is not None:
                    entry["reverse"] = orient.attrs.get("val") == "maxMin"
                for k in ("min", "max"):
                    v = scaling.kid(f"c:{k}")
                    if v is not None:
                        try:
                            entry[k] = float(v.attrs.get("val", ""))
                        except ValueError:
                            pass
            deleted_ax = ax.kid("c:delete")
            entry["hidden"] = deleted_ax is not None and deleted_ax.attrs.get("val") in ("1", "true")
            out["axis"]["cat" if ax.name != "c:valAx" else "val"] = entry
    for n_ser, ser in enumerate(group.kids("c:ser")):
        name = next((v for v in _cache(ser.kid("c:tx"), text_of) if v), "")
        cats = _cache(ser.kid("c:cat"), text_of)
        raw = _cache(ser.kid("c:val"), text_of)
        values: list[Optional[float]] = []
        for v in raw:
            try:
                values.append(float(v) if v is not None else None)
            except ValueError:
                values.append(None)
        if cats and not out["categories"]:
            out["categories"] = [c or "" for c in cats]
        col = color(ser.find("c:spPr", "a:solidFill"), theme) or color(ser.find("c:spPr", "a:ln", "a:solidFill"), theme)
        if col is None and theme is not None:
            # a series with no colour of its own takes the theme's accents in turn (Office's rule)
            accent = theme.scheme_hex(f"accent{n_ser % 6 + 1}")
            col = "#" + accent if accent else None
        points = []
        for dpt in ser.kids("c:dPt"):
            i = dpt.find("c:idx")
            c = color(dpt.find("c:spPr", "a:solidFill"), theme)
            if i is not None and i.attrs.get("val", "").isdigit() and c:
                points.append({"i": int(i.attrs["val"]), "color": c})
        if out["format"] is None:
            cache = next((n for n in (ser.kid("c:val") or ser).walk() if n.name == "c:numCache"), None)
            fc = cache.kid("c:formatCode") if cache is not None else None
            if fc is not None and text_of(fc) and text_of(fc) != "General":
                out["format"] = text_of(fc)
        out["series"].append({"name": name, "color": col, "values": values, "points": points})
    if not out["categories"] and out["series"]:
        out["categories"] = [str(i + 1) for i in range(max(len(s["values"]) for s in out["series"]))]
    return out


__all__ = ["Theme", "color", "w_border", "w_borders", "w_shading", "table_look", "cell_conditions",
           "COND_ORDER", "shape_outline_css", "line_css", "read_chart", "DRAWN_CHARTS", "NONE_BORDER"]
