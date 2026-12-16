"""A workbook as Excel lays it out on screen, read with the standard library: every sheet
(hidden ones said hidden), every row and column with its width and height, each cell's text
as its number format prints it, its font, fill, borders and alignment, merged cells, frozen
panes, the tab colour, gridlines on or off, and its charts (their type, title and the
values each series caches) and pictures where they are anchored.

``read(data, name)`` is the one reader (``/api/files/grid``, the app's grid view). Nothing
is cut: every cell of every sheet is in the result. What this view cannot draw (conditional
formatting, sparklines, a chart kind it does not know) is said in the sheet's ``notes``,
never dropped silently; the page view (``operator_api.file_pages``) prints the file as
LibreOffice does. The one bound is the archive's own size once unpacked (``MOST_BYTES``, a
memory bound against a packed bomb), said when it refuses.

A CSV file is one sheet of text cells, as Excel opens it.
"""
from __future__ import annotations

import base64
import colorsys
import csv
import datetime as dt
import io
import posixpath
import re
import zipfile
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional
from xml.etree import ElementTree as ET

MOST_BYTES = 1 << 30   # the archive unpacked: a memory bound (a packed bomb), said when hit
M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"
XDR = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
C = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
EMU_PX = 9525          # EMUs per CSS pixel
DIGIT_PX = 7           # Calibri 11's widest digit, the unit of a column's width

# the number formats Excel builds in (ECMA-376 18.8.30), by id
BUILTIN = {
    0: "General", 1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00",
    5: '"$"#,##0_);("$"#,##0)', 6: '"$"#,##0_);[Red]("$"#,##0)',
    7: '"$"#,##0.00_);("$"#,##0.00)', 8: '"$"#,##0.00_);[Red]("$"#,##0.00)',
    9: "0%", 10: "0.00%", 11: "0.00E+00", 12: "# ?/?", 13: "# ??/??",
    14: "m/d/yyyy", 15: "d-mmm-yy", 16: "d-mmm", 17: "mmm-yy", 18: "h:mm AM/PM",
    19: "h:mm:ss AM/PM", 20: "h:mm", 21: "h:mm:ss", 22: "m/d/yyyy h:mm",
    37: "#,##0 ;(#,##0)", 38: "#,##0 ;[Red](#,##0)", 39: "#,##0.00;(#,##0.00)",
    40: "#,##0.00;[Red](#,##0.00)",
    41: '_(* #,##0_);_(* \\(#,##0\\);_(* "-"_);_(@_)',
    42: '_("$"* #,##0_);_("$"* \\(#,##0\\);_("$"* "-"_);_(@_)',
    43: '_(* #,##0.00_);_(* \\(#,##0.00\\);_(* "-"??_);_(@_)',
    44: '_("$"* #,##0.00_);_("$"* \\(#,##0.00\\);_("$"* "-"??_);_(@_)',
    45: "mm:ss", 46: "[h]:mm:ss", 47: "mm:ss.0", 48: "##0.0E+0", 49: "@",
}
# the 64 indexed colours (ECMA-376 18.8.27), used when a workbook does not list its own
INDEXED = (
    "000000 FFFFFF FF0000 00FF00 0000FF FFFF00 FF00FF 00FFFF 000000 FFFFFF FF0000 00FF00 "
    "0000FF FFFF00 FF00FF 00FFFF 800000 008000 000080 808000 800080 008080 C0C0C0 808080 "
    "9999FF 993366 FFFFCC CCFFFF 660066 FF8080 0066CC CCCCFF 000080 FF00FF FFFF00 00FFFF "
    "800080 800000 008080 0000FF 00CCFF CCFFFF CCFFCC FFFF99 99CCFF FF99CC CC99FF FFCC99 "
    "3366FF 33CCCC 99CC00 FFCC00 FF9900 FF6600 666699 969696 003366 339966 003300 333300 "
    "993300 993366 333399 333333").split()
NAMED_COLOURS = {"black": "000000", "white": "FFFFFF", "red": "FF0000", "green": "008000",
                 "blue": "0000FF", "yellow": "FFFF00", "magenta": "FF00FF", "cyan": "00FFFF"}
# the theme's colour slots in the order a ``theme="n"`` index counts them
THEME_SLOTS = ("lt1", "dk1", "lt2", "dk2", "accent1", "accent2", "accent3", "accent4",
               "accent5", "accent6", "hlink", "folHlink")
CHART_KINDS = {"barChart": "bar", "bar3DChart": "bar", "lineChart": "line",
               "line3DChart": "line", "pieChart": "pie", "pie3DChart": "pie",
               "doughnutChart": "doughnut", "areaChart": "area", "area3DChart": "area",
               "scatterChart": "scatter", "radarChart": "radar", "bubbleChart": "scatter"}


class GridRefused(ValueError):
    """The workbook is not read: ``code`` and a sentence the person reads."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


# ---------------------------------------------------------------------- number formats

def _sections(code: str) -> list[str]:
    out, cur, quoted, bracket = [], "", False, False
    for ch in code:
        if ch == '"' and not bracket:
            quoted = not quoted
        elif ch == "[" and not quoted:
            bracket = True
        elif ch == "]" and not quoted:
            bracket = False
        if ch == ";" and not quoted and not bracket:
            out.append(cur)
            cur = ""
            continue
        cur += ch
    out.append(cur)
    return out


_COND = re.compile(r"\[(<=|>=|<>|<|>|=)(-?[0-9.]+)\]")
_COLOR = re.compile(r"\[(Black|White|Red|Green|Blue|Yellow|Magenta|Cyan|Color\s*\d+)\]", re.I)
_CURRENCY = re.compile(r"\[\$([^\]-]*)(?:-[0-9A-Fa-f]+)?\]")
_DATE_TOKEN = re.compile(r"(?i)(y+|m+|d+|h+|s+|am/pm|a/p)")


def _literal_parts(section: str) -> list[tuple[str, str]]:
    """A section as (kind, text) parts: "lit" literal text, "code" format characters."""
    parts: list[tuple[str, str]] = []
    i = 0
    while i < len(section):
        ch = section[i]
        if ch == '"':
            j = section.find('"', i + 1)
            j = len(section) if j < 0 else j
            parts.append(("lit", section[i + 1:j]))
            i = j + 1
        elif ch == "\\" and i + 1 < len(section):
            parts.append(("lit", section[i + 1]))
            i += 2
        elif ch == "_" and i + 1 < len(section):
            parts.append(("lit", " "))   # a space the width of the next character
            i += 2
        elif ch == "*" and i + 1 < len(section):
            i += 2                       # a fill to the cell's width: nothing on screen here
        elif ch == "[":
            j = section.find("]", i)
            j = len(section) if j < 0 else j
            body = section[i + 1:j]
            if body.lower() in ("h", "hh", "m", "mm", "s", "ss"):
                parts.append(("code", "[" + body + "]"))
            i = j + 1
        else:
            parts.append(("code", ch))
            i += 1
    return parts


def _is_date(parts: list[tuple[str, str]]) -> bool:
    code = "".join(t for k, t in parts if k == "code")
    return bool(re.search(r"(?i)[ydhs]|\[h|am/pm|a/p", code)) or (
        "m" in code.lower() and not re.search(r"[0#?]", code))


def _serial_datetime(value: Decimal, date1904: bool) -> Optional[dt.datetime]:
    try:
        days = float(value)
    except (OverflowError, ValueError):
        return None
    if date1904:
        base = dt.datetime(1904, 1, 1)
    else:
        if days < 0:
            return None
        base = dt.datetime(1899, 12, 31)
        if days >= 60:   # Excel counts a 29 Feb 1900 that never was
            days -= 1
    try:
        return base + dt.timedelta(days=days)
    except OverflowError:
        return None


MONTHS = ("January February March April May June July August September October November "
          "December").split()
DAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()


def _format_date(value: Decimal, parts: list[tuple[str, str]], date1904: bool) -> Optional[str]:
    when = _serial_datetime(value, date1904)
    if when is None:
        return None
    # round to the second the way Excel shows it (unless the format shows fractions)
    code = "".join(t if k == "code" else "\0" for k, t in parts)
    frac = re.search(r"s+\.(0+)", code, re.I)
    if not frac:
        when = (when + dt.timedelta(microseconds=500_000)).replace(microsecond=0)
    ampm = bool(re.search(r"(?i)am/pm|a/p", code))
    # consecutive format characters as runs
    runs: list[tuple[str, str]] = []
    for kind, text in parts:
        if runs and runs[-1][0] == kind == "code":
            runs[-1] = ("code", runs[-1][1] + text)
        else:
            runs.append((kind, text))
    out: list[str] = []
    elapsed = value
    last_was_hour = False
    flat: list[tuple[str, str]] = []
    for kind, text in runs:
        if kind == "lit":
            flat.append(("lit", text))
            continue
        for m in re.finditer(r"(?i)\[h+\]|\[m+\]|\[s+\]|am/pm|a/p|y+|m+|d+|h+|s+(?:\.0+)?|.",
                             text):
            flat.append(("tok", m.group(0)))
    for idx, (kind, tok) in enumerate(flat):
        if kind == "lit":
            out.append(tok)
            continue
        low = tok.lower()
        if low.startswith("[h"):
            out.append(str(int(elapsed * 24)).zfill(len(low) - 2))
            last_was_hour = True
        elif low.startswith("[m"):
            out.append(str(int(elapsed * 1440)).zfill(len(low) - 2))
        elif low.startswith("[s"):
            out.append(str(int(elapsed * 86400)).zfill(len(low) - 2))
        elif low.startswith("y"):
            out.append(str(when.year)[-2:] if len(low) <= 2 else str(when.year))
        elif low.startswith("m") and not low.startswith("am"):
            # minutes after an hour or before a second, else months
            ahead = next((t.lower() for k, t in flat[idx + 1:] if k == "tok"
                          and t.strip() and t.lower()[0] in "ydhs"), "")
            if (last_was_hour or ahead.startswith("s")) and len(low) <= 2:
                out.append(str(when.minute).zfill(len(low)))
            elif len(low) == 1:
                out.append(str(when.month))
            elif len(low) == 2:
                out.append(str(when.month).zfill(2))
            elif len(low) == 3:
                out.append(MONTHS[when.month - 1][:3])
            elif len(low) == 5:
                out.append(MONTHS[when.month - 1][0])
            else:
                out.append(MONTHS[when.month - 1])
            last_was_hour = False
            continue
        elif low.startswith("d"):
            if len(low) <= 2:
                out.append(str(when.day).zfill(len(low)))
            elif len(low) == 3:
                out.append(DAYS[when.weekday()][:3])
            else:
                out.append(DAYS[when.weekday()])
        elif low.startswith("h"):
            hour = when.hour % 12 or 12 if ampm else when.hour
            out.append(str(hour).zfill(len(low)))
            last_was_hour = True
            continue
        elif low.startswith("s"):
            sec, _, frac_digits = low.partition(".")
            out.append(str(when.second).zfill(len(sec)))
            if frac_digits:
                out.append("." + str(when.microsecond).zfill(6)[:len(frac_digits)])
        elif low == "am/pm":
            out.append("AM" if when.hour < 12 else "PM")
        elif low == "a/p":
            out.append("A" if when.hour < 12 else "P")
        else:
            out.append(tok)
        if tok[:1].isalpha():
            last_was_hour = False
    return "".join(out)


def _group(digits: str) -> str:
    out = []
    while len(digits) > 3:
        out.insert(0, digits[-3:])
        digits = digits[:-3]
    out.insert(0, digits)
    return ",".join(out)


def _format_number(value: Decimal, parts: list[tuple[str, str]]) -> str:
    code = "".join(t if k == "code" else "\0" for k, t in parts)
    first = re.search(r"[0#?.,]", code)
    if first is None:   # a section with no digits: its literals alone ("-" for a zero)
        return "".join(t for k, t in parts if k == "lit" or t not in "@")
    # the numeric pattern: from the first digit placeholder to the last one (with E+00)
    m = re.search(r"[0#?,.]+(?:[eE][+-][0#?]+)?", code)
    span = m.span() if m else (first.start(), first.start())
    frac_m = re.search(r"([#0?]*[ ]+)?([#0?]+)/([#0?]+|[0-9]+)", code)
    if frac_m:
        return _format_fraction(value, parts, code, frac_m)
    pattern = code[span[0]:span[1]]
    percent = code.count("%")
    value = value * (Decimal(100) ** percent)
    sci = re.search(r"[eE]([+-])([0#?]+)", pattern)
    mant = pattern[:sci.start()] if sci else pattern
    mant = mant.replace("%", "")
    scale = 0
    while mant.endswith(","):
        scale += 1
        mant = mant[:-1]
    value = value / (Decimal(1000) ** scale)
    int_part, _, dec_part = mant.partition(".")
    grouped = "," in int_part
    min_int = int_part.count("0")
    min_dec, max_dec = dec_part.count("0"), sum(dec_part.count(c) for c in "0#?")
    if sci:
        if value == 0:
            exp = 0
        else:
            exp = value.copy_abs().adjusted()
            width = max(1, len(int_part.replace(",", "")))
            if width > 1:   # engineering forms like ##0.0E+0
                exp -= exp % width
        mantissa = value.scaleb(-exp)
        body = _fixed(mantissa, min_int or 1, min_dec, max_dec, False)
        sign = "-" if exp < 0 else ("+" if sci.group(1) == "+" else "")
        body += "E" + sign + str(abs(exp)).zfill(sci.group(2).count("0"))
    else:
        body = _fixed(value, min_int, min_dec, max_dec, grouped)
    before = "".join(t for k, t in _between(parts, 0, span[0]))
    after = "".join(t for k, t in _between(parts, span[1], len(code)))
    return before + body + after


def _between(parts: list[tuple[str, str]], start: int, end: int) -> list[tuple[str, str]]:
    """The parts whose characters fall in ``code[start:end]`` (literals whole), with the
    format's own non-digit characters ($, spaces, brackets) kept as text."""
    out, pos = [], 0
    for kind, text in parts:
        width = 1 if kind == "lit" else len(text)
        if start <= pos < end:
            if kind == "lit" or text not in "0#?@":
                out.append((kind, text))
        pos += width
    return out


def _format_fraction(value: Decimal, parts: list[tuple[str, str]], code: str,
                     m: re.Match) -> str:
    """A number as a fraction (``# ?/?``: a whole part and a fraction of one-digit
    denominator; ``?/8``: in eighths)."""
    from fractions import Fraction
    whole_part = m.group(1) is not None
    denom = m.group(3)
    exact = Fraction(value.copy_abs())
    if denom.isdigit() and int(denom):
        top, bottom = round(exact * int(denom)), int(denom)
    else:
        frac = exact.limit_denominator(10 ** len(denom) - 1)
        top, bottom = frac.numerator, frac.denominator
    whole = 0
    if whole_part:
        whole, top = divmod(top, bottom)
    sign = "-" if value < 0 else ""
    if whole_part and top == 0:
        body = f"{sign}{whole}"
    elif whole_part and whole:
        body = f"{sign}{whole} {top}/{bottom}"
    else:
        body = f"{sign}{top}/{bottom}"
    before = "".join(t for k, t in _between(parts, 0, m.start()))
    after = "".join(t for k, t in _between(parts, m.end(), len(code)))
    return before + body + after


def _fixed(value: Decimal, min_int: int, min_dec: int, max_dec: int, grouped: bool) -> str:
    q = Decimal(1).scaleb(-max_dec)
    rounded = value.copy_abs().quantize(q, rounding=ROUND_HALF_UP)
    text = f"{rounded:f}"
    whole, _, frac = text.partition(".")
    frac = frac[:max_dec].rstrip("0")
    frac = frac + "0" * max(0, min_dec - len(frac))
    if whole == "0" and min_int == 0:
        whole = ""
    whole = whole.zfill(min_int) if min_int else whole
    if grouped and whole:
        whole = _group(whole)
    out = whole + ("." + frac if frac else "")
    negative = value < 0 and rounded != 0
    if not out and min_int == 0 and min_dec == 0:
        return ""   # a zero in a format of optional digits only (# or ?) shows nothing
    return ("-" if negative else "") + (out or "0")


def general(value: Decimal) -> str:
    """A number as the General format shows it: up to 11 characters of digits, else in
    scientific form."""
    if value == value.to_integral_value() and abs(value) < Decimal("1e11"):
        return f"{value.quantize(Decimal(1)):f}"
    if value != 0 and (abs(value) >= Decimal("1e11") or abs(value) < Decimal("1e-9")):
        exp = value.adjusted()
        mant = (value.scaleb(-exp)).quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)
        return f"{mant.normalize():f}E{'+' if exp >= 0 else '-'}{abs(exp):02d}"
    digits = max(0, 10 - max(0, value.copy_abs().adjusted()))
    text = f"{value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP):f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def format_value(raw: str, code: str, date1904: bool = False) -> tuple[str, Optional[str]]:
    """(the text a number shows in the format ``code``, the colour the format names, if any).
    A value or format this cannot read shows the stored value as General does."""
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return raw, None
    if not value.is_finite():
        return raw, None
    if not code or code.strip().lower() == "general":
        return general(value), None
    sections = _sections(code)
    section, absolute = sections[0], False
    conds = [_COND.search(s) for s in sections]
    if any(conds):
        chosen = None
        for s, c in zip(sections, conds):
            if c is None:
                chosen = chosen or s
                continue
            op, num = c.group(1), Decimal(c.group(2))
            if {"<": value < num, "<=": value <= num, ">": value > num, ">=": value >= num,
                    "=": value == num, "<>": value != num}[op]:
                chosen = s
                break
        section = chosen if chosen is not None else sections[-1]
        absolute = section is not sections[0] and value < 0
    elif value < 0 and len(sections) > 1 and sections[1].strip():
        section, absolute = sections[1], True
    elif value == 0 and len(sections) > 2:
        section = sections[2]
    color_m = _COLOR.search(section)
    color = None
    if color_m:
        name = color_m.group(1).lower().replace(" ", "")
        if name.startswith("color"):
            n = int(name[5:])
            color = INDEXED[n + 7] if 0 <= n + 7 < len(INDEXED) else None
        else:
            color = NAMED_COLOURS.get(name)
    section = _COND.sub("", _COLOR.sub("", section))
    section = _CURRENCY.sub(lambda mm: '"' + mm.group(1) + '"', section)
    if section.strip().lower() == "general":
        return general(-value if absolute else value), color
    parts = _literal_parts(section)
    shown = value.copy_abs() if absolute else value
    try:
        if _is_date(parts):
            text = _format_date(shown, parts, date1904)
            if text is None:
                return "#" * 8, color   # Excel's hashes for a date it cannot show
            return text, color
        return _format_number(shown, parts), color
    except (InvalidOperation, ValueError, OverflowError, IndexError):
        return general(value), color


# ---------------------------------------------------------------------- colours and styles

def _tinted(rgb: str, tint: float) -> str:
    r, g, b = (int(rgb[i:i + 2], 16) / 255 for i in (0, 2, 4))
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    l = l * (1 + tint) if tint < 0 else l * (1 - tint) + tint
    r, g, b = colorsys.hls_to_rgb(h, min(1.0, max(0.0, l)), s)
    return "".join(f"{round(x * 255):02X}" for x in (r, g, b))


class _Colours:
    def __init__(self, theme: list[str], indexed: list[str]) -> None:
        self.theme, self.indexed = theme, indexed

    def of(self, el: Optional[ET.Element]) -> Optional[str]:
        """An element's colour as RRGGBB, or None for automatic / none."""
        if el is None or el.get("auto") == "1":
            return None
        rgb = None
        if el.get("rgb"):
            rgb = el.get("rgb")[-6:].upper()
        elif el.get("theme") is not None:
            try:
                rgb = self.theme[int(el.get("theme"))]
            except (ValueError, IndexError):
                return None
        elif el.get("indexed") is not None:
            try:
                n = int(el.get("indexed"))
            except ValueError:
                return None
            if n in (64, 65):   # system foreground / background: automatic
                return None
            rgb = self.indexed[n] if n < len(self.indexed) else None
        if not rgb or not re.fullmatch(r"[0-9A-Fa-f]{6}", rgb):
            return None
        tint = el.get("tint")
        if tint:
            try:
                rgb = _tinted(rgb, float(tint))
            except ValueError:
                pass
        return rgb.upper()


def _theme(z: zipfile.ZipFile, names: set[str]) -> list[str]:
    path = next((n for n in names if re.fullmatch(r"xl/theme/theme\d*\.xml", n)), None)
    default = ["FFFFFF", "000000", "E7E6E6", "44546A", "4472C4", "ED7D31", "A5A5A5",
               "FFC000", "5B9BD5", "70AD47", "0563C1", "954F72"]
    if path is None:
        return default
    root = ET.fromstring(z.read(path))
    scheme = root.find(f".//{A}clrScheme")
    if scheme is None:
        return default
    got = {}
    for child in scheme:
        tag = child.tag.split("}")[-1]
        for c in child:
            val = c.get("lastClr") if c.tag == f"{A}sysClr" else c.get("val")
            if val:
                got[tag] = val.upper()
    return [got.get(slot, default[i]) for i, slot in enumerate(THEME_SLOTS)]


BORDER_CSS = {"thin": ("1px", "solid"), "hair": ("1px", "solid"), "dotted": ("1px", "dotted"),
              "dashed": ("1px", "dashed"), "dashDot": ("1px", "dashed"),
              "dashDotDot": ("1px", "dashed"), "medium": ("2px", "solid"),
              "mediumDashed": ("2px", "dashed"), "mediumDashDot": ("2px", "dashed"),
              "mediumDashDotDot": ("2px", "dashed"), "slantDashDot": ("2px", "dashed"),
              "thick": ("3px", "solid"), "double": ("3px", "double")}


def _styles(z: zipfile.ZipFile, names: set[str], colours: _Colours
            ) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """(each cellXfs entry as a style, each one's number format code, the default font)."""
    if "xl/styles.xml" not in names:
        return [{}], ["General"], {"name": "Calibri", "size": 11}
    root = ET.fromstring(z.read("xl/styles.xml"))
    custom = {int(n.get("numFmtId")): n.get("formatCode") or ""
              for n in root.iterfind(f"{M}numFmts/{M}numFmt") if n.get("numFmtId", "").isdigit()}
    fonts = []
    for f in root.iterfind(f"{M}fonts/{M}font"):
        def val(tag: str, attr: str = "val") -> Optional[str]:
            el = f.find(f"{M}{tag}")
            return None if el is None else el.get(attr, "1")
        font: dict[str, Any] = {}
        if val("b") not in (None, "0", "false"):
            font["b"] = True
        if val("i") not in (None, "0", "false"):
            font["i"] = True
        u = val("u")
        if u not in (None, "none"):
            font["u"] = "double" if u in ("double", "doubleAccounting") else "single"
        if val("strike") not in (None, "0", "false"):
            font["s"] = True
        try:
            font["sz"] = float(val("sz") or 11)
        except ValueError:
            font["sz"] = 11.0
        if val("name"):
            font["f"] = val("name")
        c = colours.of(f.find(f"{M}color"))
        if c:
            font["c"] = c
        va = val("vertAlign")
        if va in ("superscript", "subscript"):
            font["sup" if va == "superscript" else "sub"] = True
        fonts.append(font)
    fills = []
    for fl in root.iterfind(f"{M}fills/{M}fill"):
        pat = fl.find(f"{M}patternFill")
        grad = fl.find(f"{M}gradientFill")
        colour = None
        if pat is not None and pat.get("patternType") not in (None, "none", "gray125"):
            colour = colours.of(pat.find(f"{M}fgColor")) or colours.of(pat.find(f"{M}bgColor"))
        elif pat is not None and pat.get("patternType") is None \
                and pat.find(f"{M}fgColor") is not None:
            colour = colours.of(pat.find(f"{M}fgColor"))
        elif grad is not None:
            stop = grad.find(f"{M}stop/{M}color")
            colour = colours.of(stop)
        fills.append(colour)
    borders = []
    for b in root.iterfind(f"{M}borders/{M}border"):
        sides = {}
        for side, key in (("top", "bt"), ("bottom", "bb"), ("left", "bl"), ("right", "br")):
            el = b.find(f"{M}{side}")
            if el is None and side in ("left", "right"):
                el = b.find(f"{M}{'start' if side == 'left' else 'end'}")
            if el is None or not el.get("style") or el.get("style") == "none":
                continue
            width, line = BORDER_CSS.get(el.get("style"), ("1px", "solid"))
            sides[key] = f"{width} {line} #{colours.of(el.find(f'{M}color')) or '000000'}"
        borders.append(sides)
    styles, formats = [], []
    for xf in root.iterfind(f"{M}cellXfs/{M}xf"):
        style: dict[str, Any] = {}
        try:
            style.update(fonts[int(xf.get("fontId", "0"))])
        except (ValueError, IndexError):
            pass
        try:
            fill = fills[int(xf.get("fillId", "0"))]
            if fill:
                style["bg"] = fill
        except (ValueError, IndexError):
            pass
        try:
            style.update(borders[int(xf.get("borderId", "0"))])
        except (ValueError, IndexError):
            pass
        al = xf.find(f"{M}alignment")
        if al is not None:
            if al.get("horizontal") not in (None, "general"):
                style["ha"] = al.get("horizontal")
            if al.get("vertical"):
                style["va"] = al.get("vertical")
            if al.get("wrapText") in ("1", "true"):
                style["wrap"] = True
            if al.get("indent", "0").isdigit() and int(al.get("indent", "0")):
                style["ind"] = int(al.get("indent"))
            if al.get("textRotation", "0").isdigit() and int(al.get("textRotation", "0")):
                style["rot"] = int(al.get("textRotation"))
            if al.get("shrinkToFit") in ("1", "true"):
                style["shrink"] = True
        try:
            fid = int(xf.get("numFmtId", "0"))
        except ValueError:
            fid = 0
        formats.append(custom.get(fid) or BUILTIN.get(fid, "General"))
        styles.append(style)
    base = fonts[0] if fonts else {}
    default = {"name": base.get("f", "Calibri"), "size": base.get("sz", 11.0)}
    # a style's font equal to the default font is said once, on the workbook
    for s in styles:
        if s.get("f") == default["name"]:
            s.pop("f")
        if s.get("sz") == default["size"]:
            s.pop("sz")
    return styles or [{}], formats or ["General"], default


# ---------------------------------------------------------------------- the workbook

def _rels(z: zipfile.ZipFile, names: set[str], part: str) -> dict[str, tuple[str, str]]:
    """A part's relationships: id -> (target part path, type's last word)."""
    folder, _, leaf = part.rpartition("/")
    path = f"{folder}/_rels/{leaf}.rels"
    if path not in names:
        return {}
    out = {}
    for rel in ET.fromstring(z.read(path)).iterfind(f"{PR}Relationship"):
        target = rel.get("Target") or ""
        if rel.get("TargetMode") == "External":
            continue
        full = target.lstrip("/") if target.startswith("/") \
            else posixpath.normpath(posixpath.join(folder, target))
        out[rel.get("Id") or ""] = (full, (rel.get("Type") or "").rsplit("/", 1)[-1])
    return out


def _col_index(ref: str) -> tuple[int, int]:
    """(row, column), 0-based, of a cell reference like ``B12``."""
    m = re.fullmatch(r"\$?([A-Za-z]{1,3})\$?([0-9]+)", ref or "")
    if not m:
        raise ValueError(ref)
    col = 0
    for ch in m.group(1).upper():
        col = col * 26 + (ord(ch) - 64)
    return int(m.group(2)) - 1, col - 1


def _text_of(el: Optional[ET.Element]) -> str:
    if el is None:
        return ""
    t = el.find(f"{M}t")
    if t is not None and not el.findall(f"{M}r"):
        return t.text or ""
    return "".join(x.text or "" for x in el.iterfind(f"{M}r/{M}t"))


def _shared(z: zipfile.ZipFile, names: set[str]) -> list[str]:
    if "xl/sharedStrings.xml" not in names:
        return []
    out = []
    for _ev, el in ET.iterparse(io.BytesIO(z.read("xl/sharedStrings.xml"))):
        if el.tag == f"{M}si":
            out.append(_text_of(el))
            el.clear()
    return out


def _width_px(width: float) -> int:
    return max(0, int(round(width * DIGIT_PX + 5))) if width > 0 else 0


def _chart(z: zipfile.ZipFile, path: str, colours: _Colours) -> dict[str, Any]:
    root = ET.fromstring(z.read(path))
    chart = root.find(f"{C}chart")
    out: dict[str, Any] = {"title": "", "kind": "", "series": []}
    if chart is None:
        return out
    title = chart.find(f"{C}title")
    if title is not None:
        out["title"] = " ".join(t.text or "" for t in title.iter(f"{A}t")).strip() or \
            "".join(v.text or "" for v in title.iter(f"{C}v")).strip()
    plot = chart.find(f"{C}plotArea")
    kinds = []
    for child in list(plot) if plot is not None else []:
        tag = child.tag.split("}")[-1]
        if tag not in CHART_KINDS:
            continue
        kind = CHART_KINDS[tag]
        bar_dir = child.find(f"{C}barDir")
        if kind == "bar" and bar_dir is not None and bar_dir.get("val") == "col":
            kind = "column"
        grouping = child.find(f"{C}grouping")
        stacked = grouping is not None and grouping.get("val") in ("stacked", "percentStacked")
        kinds.append(kind)
        for ser in child.iterfind(f"{C}ser"):
            name = " ".join(v.text or "" for v in ser.iterfind(f"{C}tx//{C}v")).strip()

            def points(el: Optional[ET.Element]) -> list[str]:
                if el is None:
                    return []
                pts: dict[int, str] = {}
                for pt in el.iter(f"{C}pt"):
                    v = pt.find(f"{C}v")
                    if pt.get("idx", "").isdigit():
                        pts[int(pt.get("idx"))] = (v.text or "") if v is not None else ""
                return [pts.get(i, "") for i in range(max(pts) + 1)] if pts else []
            cats = points(ser.find(f"{C}cat")) or points(ser.find(f"{C}xVal"))
            vals = points(ser.find(f"{C}val")) or points(ser.find(f"{C}yVal"))
            colour = _drawing_colour(ser.find(f"{C}spPr/{A}solidFill"), colours) \
                or _drawing_colour(ser.find(f"{C}spPr/{A}ln/{A}solidFill"), colours)
            out["series"].append({"name": name, "categories": cats, "values": vals,
                                  "kind": kind, "stacked": stacked,
                                  **({"color": colour} if colour else {})})
    out["kind"] = kinds[0] if kinds else ""
    out.update(_chart_dress(chart, plot))
    return out


def _chart_dress(chart: ET.Element, plot: Optional[ET.Element]) -> dict[str, Any]:
    """How the chart's own XML says it is drawn, so the viewer draws it as Excel does: the
    category axis reversed (``maxMin``: the first category on top of a bar chart), each
    axis shown or deleted, the value axis's number format (its own, else the first
    series' cached one), value labels on the points, and the legend's place (none: no
    legend)."""
    def flag(el: Optional[ET.Element]) -> bool:
        return el is not None and el.get("val", "1") in ("1", "true")
    cat = next((a for tag in ("catAx", "dateAx") for a in
                (plot.iterfind(f"{C}{tag}") if plot is not None else ())), None)
    val = plot.find(f"{C}valAx") if plot is not None else None
    fmt = val.find(f"{C}numFmt") if val is not None else None
    code = fmt.get("formatCode", "") if fmt is not None else ""
    if not code or code == "General":
        cached = plot.find(f".//{C}val//{C}formatCode") if plot is not None else None
        code = (cached.text or "") if cached is not None else code
    legend = chart.find(f"{C}legend")
    pos = legend.find(f"{C}legendPos") if legend is not None else None
    return {
        "reverse": cat is not None and (cat.find(f"{C}scaling/{C}orientation") is not None)
        and cat.find(f"{C}scaling/{C}orientation").get("val") == "maxMin",
        "axes": {"category": cat is None or not flag(cat.find(f"{C}delete")),
                 "value": val is None or not flag(val.find(f"{C}delete"))},
        "value_format": "" if code == "General" else code,
        "data_labels": any(flag(d.find(f"{C}showVal")) for d in
                           (plot.iter(f"{C}dLbls") if plot is not None else ())),
        "legend": (pos.get("val", "r") if pos is not None else "r") if legend is not None
        else None,
    }


def _drawing_colour(fill: Optional[ET.Element], colours: _Colours) -> Optional[str]:
    if fill is None:
        return None
    rgb = fill.find(f"{A}srgbClr")
    if rgb is not None and re.fullmatch(r"[0-9A-Fa-f]{6}", rgb.get("val") or ""):
        return rgb.get("val").upper()
    scheme = fill.find(f"{A}schemeClr")
    if scheme is not None:
        slot = {"bg1": "lt1", "tx1": "dk1", "bg2": "lt2", "tx2": "dk2"}.get(
            scheme.get("val") or "", scheme.get("val") or "")
        if slot in THEME_SLOTS:
            return colours.theme[THEME_SLOTS.index(slot)]
    return None


def _anchor(el: ET.Element) -> Optional[dict[str, int]]:
    """Where a drawing sits: its top-left cell and offset (px), and its bottom-right cell
    and offset or its size (px)."""
    def cell(tag: str) -> Optional[tuple[int, int, int, int]]:
        at = el.find(f"{XDR}{tag}")
        if at is None:
            return None
        try:
            return (int(at.findtext(f"{XDR}row") or 0), int(at.findtext(f"{XDR}rowOff") or 0)
                    // EMU_PX, int(at.findtext(f"{XDR}col") or 0),
                    int(at.findtext(f"{XDR}colOff") or 0) // EMU_PX)
        except ValueError:
            return None
    start = cell("from")
    if start is None:
        return None
    out = {"row": start[0], "row_off": start[1], "col": start[2], "col_off": start[3]}
    end = cell("to")
    if end is not None:
        out.update({"to_row": end[0], "to_row_off": end[1], "to_col": end[2],
                    "to_col_off": end[3]})
    ext = el.find(f"{XDR}ext")
    if ext is not None:
        try:
            out.update({"width": int(ext.get("cx", "0")) // EMU_PX,
                        "height": int(ext.get("cy", "0")) // EMU_PX})
        except ValueError:
            pass
    return out


def _drawings(z: zipfile.ZipFile, names: set[str], path: str, colours: _Colours
              ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """(charts, pictures, what is not drawn) of one drawing part."""
    rels = _rels(z, names, path)
    root = ET.fromstring(z.read(path))
    charts, pictures, missed = [], [], []
    for anchor in root:
        if anchor.tag not in (f"{XDR}twoCellAnchor", f"{XDR}oneCellAnchor"):
            if anchor.tag == f"{XDR}absoluteAnchor":
                missed.append("a drawing placed by page position")
            continue
        at = _anchor(anchor)
        if at is None:
            continue
        ref = anchor.find(f".//{C}chart")
        blip = anchor.find(f".//{A}blip")
        if ref is not None:
            target = rels.get(ref.get(f"{R}id") or "")
            if target is None or target[0] not in names:
                missed.append("a chart whose part is missing")
                continue
            got = _chart(z, target[0], colours)
            if not got["series"]:
                missed.append(f"a chart{(' (' + got['title'] + ')') if got['title'] else ''}"
                              " of a kind this view does not draw")
                continue
            charts.append({**got, "at": at})
        elif blip is not None:
            target = rels.get(blip.get(f"{R}embed") or "")
            if target is None or target[0] not in names:
                missed.append("a picture whose file is missing")
                continue
            data = z.read(target[0])
            mime = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg",
                    b"GIF8": "image/gif"}
            kind = next((m for magic, m in mime.items() if data.startswith(magic)), None)
            if kind is None:
                missed.append("a picture in a format this view does not show")
                continue
            pictures.append({"at": at, "src": f"data:{kind};base64,"
                             + base64.b64encode(data).decode("ascii")})
        elif anchor.find(f".//{XDR}sp") is not None:
            missed.append("a shape or text box")
    return charts, pictures, missed


def _sheet(z: zipfile.ZipFile, names: set[str], path: str, shared: list[str],
           styles: list[dict[str, Any]], formats: list[str], colours: _Colours,
           date1904: bool, styled: dict[str, int], palette: list[dict[str, Any]]
           ) -> dict[str, Any]:
    out: dict[str, Any] = {"cols": [], "rows": [], "cells": [], "merges": [], "charts": [],
                           "pictures": [], "notes": [], "freeze": {"rows": 0, "cols": 0},
                           "gridlines": True, "default_col_px": 64, "default_row_px": 20,
                           "max_row": 0, "max_col": 0}
    max_row = max_col = -1
    cond = False
    drawing_ids: list[str] = []

    def palette_of(xf: int, color: Optional[str]) -> int:
        style = dict(styles[xf]) if 0 <= xf < len(styles) else {}
        if color:
            style["c"] = color
        key = repr(sorted(style.items()))
        if key not in styled:
            styled[key] = len(palette)
            palette.append(style)
        return styled[key]

    default_width = None
    base_width = 8.0
    for _ev, el in ET.iterparse(io.BytesIO(z.read(path)), events=("end",)):
        tag = el.tag
        if tag == f"{M}c":
            ref = el.get("r")
            if ref is None:
                el.clear()
                continue
            try:
                r, c = _col_index(ref)
            except ValueError:
                el.clear()
                continue
            t = el.get("t") or "n"
            try:
                xf = int(el.get("s", "0"))
            except ValueError:
                xf = 0
            v = el.findtext(f"{M}v")
            text, kind, colour = "", "", None
            if t == "s" and v is not None:
                try:
                    text = shared[int(v)]
                except (ValueError, IndexError):
                    text = ""
                kind = "s"
            elif t == "inlineStr":
                text, kind = _text_of(el.find(f"{M}is")), "s"
            elif t in ("str",):
                text, kind = v or "", "s"
            elif t == "b":
                text, kind = ("TRUE" if (v or "").strip() in ("1", "true") else "FALSE"), "b"
            elif t == "e":
                text, kind = v or "", "e"
            elif t == "d" and v:
                text, kind = v, "d"
            elif v is not None and v != "":
                code = formats[xf] if 0 <= xf < len(formats) else "General"
                text, colour = format_value(v, code, date1904)
                kind = "n"
            formula = el.findtext(f"{M}f") or ""
            if text or xf or formula:
                cell = [r, c, text, palette_of(xf, colour), kind]
                if formula:   # shown on hover, as Excel's formula bar shows it
                    cell.append("=" + formula)
                out["cells"].append(cell)
                max_row, max_col = max(max_row, r), max(max_col, c)
            el.clear()
        elif tag == f"{M}row":
            try:
                r = int(el.get("r", "0")) - 1
            except ValueError:
                r = -1
            row: dict[str, Any] = {}
            if r >= 0 and el.get("customHeight") in ("1", "true") or el.get("ht"):
                try:
                    row["px"] = round(float(el.get("ht")) * 4 / 3)
                except (TypeError, ValueError):
                    pass
            if el.get("hidden") in ("1", "true"):
                row["hidden"] = True
            if r >= 0 and row:
                out["rows"].append({"i": r, **row})
                max_row = max(max_row, r)
            el.clear()
        elif tag == f"{M}col":
            try:
                lo, hi = int(el.get("min", "1")) - 1, int(el.get("max", "1")) - 1
                width = float(el.get("width", "0"))
            except ValueError:
                continue
            col: dict[str, Any] = {"from": lo, "to": hi}
            if el.get("width") is not None:
                col["px"] = _width_px(width)
            if el.get("hidden") in ("1", "true"):
                col["hidden"] = True
            out["cols"].append(col)
        elif tag == f"{M}sheetFormatPr":
            try:
                if el.get("defaultColWidth"):
                    default_width = float(el.get("defaultColWidth"))
                if el.get("baseColWidth"):
                    base_width = float(el.get("baseColWidth"))
                if el.get("defaultRowHeight"):
                    out["default_row_px"] = round(float(el.get("defaultRowHeight")) * 4 / 3)
            except ValueError:
                pass
        elif tag == f"{M}pane":
            if el.get("state") in ("frozen", "frozenSplit"):
                try:
                    out["freeze"] = {"rows": int(float(el.get("ySplit", "0"))),
                                     "cols": int(float(el.get("xSplit", "0")))}
                except ValueError:
                    pass
        elif tag == f"{M}sheetView":
            if el.get("showGridLines") in ("0", "false"):
                out["gridlines"] = False
            if el.get("rightToLeft") in ("1", "true"):
                out["rtl"] = True
        elif tag == f"{M}tabColor":
            colour = colours.of(el)
            if colour:
                out["tab_color"] = colour
        elif tag == f"{M}mergeCell":
            a, _, b = (el.get("ref") or "").partition(":")
            try:
                (r1, c1), (r2, c2) = _col_index(a), _col_index(b or a)
                out["merges"].append([r1, c1, r2, c2])
                max_row, max_col = max(max_row, r2), max(max_col, c2)
            except ValueError:
                pass
        elif tag == f"{M}conditionalFormatting":
            cond = True
            el.clear()
        elif tag == f"{M}drawing":
            drawing_ids.append(el.get(f"{R}id") or "")
        elif tag == f"{M}sheetData":
            el.clear()
    out["default_col_px"] = _width_px(default_width) if default_width \
        else _width_px(base_width + 0.71)   # Excel pads the base width by its margins
    rels = _rels(z, names, path)
    missed: list[str] = []
    for rid in drawing_ids:
        target = rels.get(rid)
        if target is None or target[0] not in names:
            continue
        charts, pictures, miss = _drawings(z, names, target[0], colours)
        out["charts"] += charts
        out["pictures"] += pictures
        missed += miss
        for item in (*charts, *pictures):
            at = item["at"]
            max_row = max(max_row, at.get("to_row", at["row"]))
            max_col = max(max_col, at.get("to_col", at["col"]))
    if cond:
        out["notes"].append("Conditional formatting (colour scales, data bars, rules) is "
                            "not drawn in this view; the Pages view prints it.")
    if missed:
        counted: dict[str, int] = {}
        for m in missed:
            counted[m] = counted.get(m, 0) + 1
        out["notes"].append("Not drawn in this view: " + "; ".join(
            f"{m}{f' (x{n})' if n > 1 else ''}" for m, n in counted.items())
                            + ". The Pages view prints the sheet whole.")
    out["cells"].sort(key=lambda x: (x[0], x[1]))
    out["max_row"], out["max_col"] = max_row + 1, max_col + 1
    return out


def _csv(data: bytes, name: str) -> dict[str, Any]:
    text = data.decode("utf-8-sig", "replace")
    cells = []
    rows = cols = 0
    for r, row in enumerate(csv.reader(io.StringIO(text))):
        rows = r + 1
        for c, value in enumerate(row):
            if value != "":
                cells.append([r, c, value, 0, "s"])
            cols = max(cols, c + 1)
    sheet = {"name": posixpath.splitext(name)[0] or "Sheet1", "cols": [], "rows": [],
             "cells": cells, "merges": [], "charts": [], "pictures": [], "notes": [],
             "freeze": {"rows": 0, "cols": 0}, "gridlines": True, "default_col_px": 64,
             "default_row_px": 20, "max_row": rows, "max_col": cols, "hidden": False}
    return {"name": name, "active": 0, "font": {"name": "Calibri", "size": 11},
            "styles": [{}], "sheets": [sheet]}


def read(data: bytes, name: str) -> dict[str, Any]:
    """The workbook ``data`` (named ``name``) laid out as on screen (module doc), or
    GridRefused when it is not a workbook this reads."""
    if name.lower().endswith(".csv"):
        return _csv(data, name)
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise GridRefused("not_a_workbook", "That file is not an Excel workbook (.xlsx) this "
                          "view reads; download it to open it.") from None
    unpacked = sum(i.file_size for i in z.infolist())
    if unpacked > MOST_BYTES:
        raise GridRefused("too_large", f"That workbook unpacks to {unpacked >> 20} MiB, more "
                          f"than this view holds in memory ({MOST_BYTES >> 20} MiB); the "
                          "Pages view or the download shows it.")
    names = set(z.namelist())
    if "xl/workbook.xml" not in names:
        raise GridRefused("not_a_workbook", "That file is not an Excel workbook (.xlsx) this "
                          "view reads; download it to open it.")
    try:
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        indexed = list(INDEXED)
        if "xl/styles.xml" in names:
            listed = ET.fromstring(z.read("xl/styles.xml")).findall(
                f"{M}colors/{M}indexedColors/{M}rgbColor")
            if listed:
                indexed = [(c.get("rgb") or "000000")[-6:].upper() for c in listed]
        colours = _Colours(_theme(z, names), indexed)
        styles, formats, font = _styles(z, names, colours)
        shared = _shared(z, names)
        pr = wb.find(f"{M}workbookPr")
        date1904 = pr is not None and pr.get("date1904") in ("1", "true")
        view = wb.find(f"{M}bookViews/{M}workbookView")
        try:
            active = int(view.get("activeTab", "0")) if view is not None else 0
        except ValueError:
            active = 0
        rels = _rels(z, names, "xl/workbook.xml")
        palette: list[dict[str, Any]] = [{}]
        styled = {repr([]): 0}
        sheets = []
        for el in wb.iterfind(f"{M}sheets/{M}sheet"):
            target = rels.get(el.get(f"{R}id") or "")
            sheet_name = el.get("name") or f"Sheet{len(sheets) + 1}"
            hidden = el.get("state") in ("hidden", "veryHidden")
            if target is None or target[0] not in names \
                    or target[1] in ("chartsheet", "dialogsheet", "macrosheet"):
                kind = "chart sheet" if target and target[1] == "chartsheet" else "sheet"
                sheets.append({"name": sheet_name, "hidden": hidden, "cols": [], "rows": [],
                               "cells": [], "merges": [], "charts": [], "pictures": [],
                               "notes": [f"This {kind} is not drawn in this view; the Pages "
                                         "view prints it."],
                               "freeze": {"rows": 0, "cols": 0}, "gridlines": True,
                               "default_col_px": 64, "default_row_px": 20, "max_row": 0,
                               "max_col": 0})
                continue
            got = _sheet(z, names, target[0], shared, styles, formats, colours, date1904,
                         styled, palette)
            sheets.append({"name": sheet_name, "hidden": hidden, **got})
    except (ET.ParseError, KeyError, zipfile.BadZipFile, ValueError) as err:
        raise GridRefused("unreadable", f"That workbook could not be read here "
                          f"({type(err).__name__}); the Pages view or the download shows "
                          "it.") from None
    if not 0 <= active < len(sheets) or (sheets and sheets[active].get("hidden")):
        active = next((i for i, s in enumerate(sheets) if not s.get("hidden")), 0)
    return {"name": name, "active": active, "font": font, "styles": palette, "sheets": sheets}


def write(data: bytes, name: str, out: str) -> None:
    """The grid of ``data`` written to the folder ``out``: ``meta.json`` (the workbook with
    each sheet's cells out) and ``sheet<i>.jsonl``, one line per row that holds cells
    (``[row, [[col, text, style, kind], ...]]``, in row order), so a reader takes any rows
    of a sheet without loading the rest. A refusal is written as ``refused.json``."""
    import json
    import os
    try:
        got = read(data, name)
    except GridRefused as why:
        with open(os.path.join(out, "refused.json"), "w", encoding="utf-8") as fh:
            json.dump({"code": why.code, "message": why.message}, fh)
        return
    for i, sheet in enumerate(got["sheets"]):
        cells = sheet.pop("cells")
        sheet["filled_rows"] = 0
        with open(os.path.join(out, f"sheet{i}.jsonl"), "w", encoding="utf-8") as fh:
            row, line = None, []
            for r, c, text, style, kind, *formula in cells:   # sorted by row, then column
                if r != row and line:
                    fh.write(json.dumps([row, line]) + "\n")
                    sheet["filled_rows"] += 1
                    line = []
                row = r
                line.append([c, text, style, kind, *formula])
            if line:
                fh.write(json.dumps([row, line]) + "\n")
                sheet["filled_rows"] += 1
    with open(os.path.join(out, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(got, fh)


def uncached(data: bytes) -> bool:
    """Whether any formula of the workbook carries no stored value (a library such as
    openpyxl writes formulas without them: a reader that does not calculate shows blanks).
    Read sheet by sheet as a stream."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return False
    for name in z.namelist():
        if not re.fullmatch(r"xl/worksheets/[^/]+\.xml", name):
            continue
        with z.open(name) as fh:
            for _ev, el in ET.iterparse(fh):
                if el.tag == f"{M}c":
                    if el.find(f"{M}f") is not None and not (el.findtext(f"{M}v") or ""):
                        return True
                    el.clear()
    return False


if __name__ == "__main__":   # run in the build sandbox
    import sys
    if sys.argv[1] == "--uncached":   # python -I xlsx_grid.py --uncached <file>: exit 3 when so
        with open(sys.argv[2], "rb") as src:
            sys.exit(3 if uncached(src.read()) else 0)
    with open(sys.argv[1], "rb") as src:   # python -I xlsx_grid.py <file> <name> <out>
        write(src.read(), sys.argv[2], sys.argv[3])
