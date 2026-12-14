"""Typed figures (split from ``ask_refs``): what backs a figure, date or record number the
model typed outside a reference, and the result-reading primitives both modules share.

``backing`` gathers what the session's results (``EVIDENCE_TOOLS``) and the person's own
words hold; ``typed`` lists each figure in a text that none of it holds. Which text is a
figure is read with one tokenizer (numbers, dates, codes holding digits); what a figure
means is the model's business, never decided here. ``ask_refs`` re-exports these names."""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from operating import display_numbers
from operating.claim_checks_grammar import ROUNDED_PLACES
from operating.claim_checks_parse import rounded_values

TZ = ZoneInfo("America/New_York")
# tools whose results back a typed figure (their text, cells and profiles)
EVIDENCE_TOOLS = ("plx.sql", "plx.search", "plx.open", "plx.read_document", "plx.read_web_link")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _parsed(result: Any) -> Any:
    """A tool result as the session got it (MCP content blocks, a JSON text or a value)."""
    if isinstance(result, list):
        text = "".join(str(b.get("text") or "") for b in result if isinstance(b, Mapping))
        try:
            return json.loads(text)
        except ValueError:
            return text
    if isinstance(result, str):
        try:
            return json.loads(result)
        except ValueError:
            return result
    if isinstance(result, Mapping) and isinstance(result.get("truncated_text"), str):
        try:
            return json.loads(result["truncated_text"])
        except ValueError:
            return result["truncated_text"]
    return result


def _plain(cell: Any) -> Any:
    """A cell as its value: an untrusted-text envelope's text, else the cell."""
    if isinstance(cell, Mapping) and "untrusted_text" in cell:
        return cell.get("untrusted_text")
    return cell


def _number(value: Any) -> Optional[Decimal]:
    value = _plain(value)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, Decimal)):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value.strip()):
        try:
            return Decimal(value.strip())
        except InvalidOperation:
            return None
    return None


def _as_date(raw: Any) -> Optional[dt.date]:
    raw = _plain(raw)
    if not isinstance(raw, str):
        return None
    try:
        if len(raw) == 10:
            return dt.date.fromisoformat(raw)
        stamp = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp.astimezone(TZ).date() if stamp.tzinfo else stamp.date()


# ----------------------------------------------------------------------------- typed figures

# the calendar's month names, read as dates (a tokenizer of dates, never a meaning)
_DATE_DM_RANGE = re.compile(  # guard-ok: month names of a date range
    r"(?<![\w-])(3[01]|[12][0-9]|0?[1-9])\s*[–—-]\s*(3[01]|[12][0-9]|0?[1-9])\s+"
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
    r"(?:,?\s+((?:19|20)[0-9]{2}))?(?![\w-])")
_DATE_MD_RANGE = re.compile(  # guard-ok: month names of a date range
    r"(?<![\w-])(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
    r"\s+(3[01]|[12][0-9]|0?[1-9])\s*[–—-]\s*(3[01]|[12][0-9]|0?[1-9])"
    r"(?:,?\s+((?:19|20)[0-9]{2}))?(?![\w:%])")
_DATE_DM = re.compile(  # guard-ok: month names of a date
    r"(?<![\w-])(3[01]|[12][0-9]|0?[1-9])\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|"
    r"Sep|Sept|Oct|Nov|Dec)[a-z]*\.?(?:,?\s+((?:19|20)[0-9]{2}))?(?![\w-])")
_DATE_MD = re.compile(  # guard-ok: month names of a date
    r"(?<![\w-])(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
    r"\s+(3[01]|[12][0-9]|0?[1-9])(?:st|nd|rd|th)?(?:,?\s+((?:19|20)[0-9]{2}))?"
    r"(?![\w:%])")
_DATE_ISO = re.compile(r"(?<![\w/.-])((?:19|20)[0-9]{2})-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
                       r"(?:[T ][0-9:.+Z-]{4,})?(?![\w/-])")
# A figure: a number standing alone. One joined to a "/" is a date's, a path's or a
# fraction's part (12/07, 3/4), never read; a decimal one is a figure whatever it is
# divided by or divides: "US$19.56/4 = 4.95" holds the typed figure 19.56.
_NUMBER = re.compile(r"(?<![\w.:#-])(?<![0-9],)"
                     r"(?:(?<!/)-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
                     r"(?![\w/:]|\.[0-9]|,[0-9]{3})"
                     r"|-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\.[0-9]+(?![\w:]|\.[0-9]|,[0-9]{3}))")
# a record number: letters and at least three digits in one token (PO100109, R-0098,
# OR1000153951); shorter mixes are labels (Q3, H1, B12), never checked as records
_CODE = re.compile(r"(?<![\w/.:#@-])(?=(?:[\w./#-]*?[0-9]){3})(?=[\w./#-]*[A-Za-z])[A-Za-z0-9]"
                   r"[\w./#-]*[A-Za-z0-9](?![\w/@-])")
_UNIT_NUMBER = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([A-Za-z]{1,3})$")   # 20L, 5ml, 25kg
# Unit-rate figures like "456.89/kg", "1,171.40/kg", "-999.99/kg" (must not be split by _CODE)
_RATE_NUMBER = re.compile(  # guard-ok: unit symbols ending a per-unit figure: where a number ends, never what a record is
    r"(?<![A-Za-z0-9_./#-])(-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)"
    r"\s*/\s*(?:kg|g|mg|lb|lbs|oz|l|ml|litre|liter|gal|ea|each|pc|pcs|unit|units|"
    r"case|cases|carton|cartons|bag|bags|box|boxes|drum|drums|pail|pails|bottle|bottles|"
    r"bar|bars|tube|tubes|jar|jars|pack|packs|pallet|pallets|roll|rolls|cap|caps|"
    r"pump|pumps|label|labels|m|cm|mm|ft|in|mo|month|yr|year|wk|week|day|hr)\b",
    re.I,
)
# Prefixed record identifiers ("PO#5529", "PO-371", "PO 5482", "PO100109") so formatting
# punctuation (#, -, space, none) between the prefix and exact digits never causes false
# untraced-code churn while fabricated digits remain 100% caught. English words "or"/"so"
# require uppercase ("OR 600", "SO 600") or an explicit non-space joiner ("or-600", "so#600").
_RECORD_PREFIX_CODE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"((?i:PO|INV|WO|MO|LOT|RFQ))(?:[#-]|\s+#?)?|"
    r"(SO|OR)(?:[#-]|\s+#?)?|"
    r"((?i:so|or))(?:#|-|(?=[0-9]))"
    r")([0-9]{3,})(?![A-Za-z0-9])"
)
# Product/packaging dimensions like "2x2x55", "4×6", "12.5x8x4" (or spaced "2 x 2 x 55")
_DIM_COMPACT = re.compile(
    r"(?<![A-Za-z0-9_./#-])([0-9]+(?:\.[0-9]+)?(?:[xX\u00d7][0-9]+(?:\.[0-9]+)?)+)(?![A-Za-z0-9_./#-])"
)
_DIM_SPACED = re.compile(
    r"(?<![A-Za-z0-9_./#-])([0-9]+(?:\.[0-9]+)?(?:\s+[xX\u00d7]\s+[0-9]+(?:\.[0-9]+)?)+)(?![A-Za-z0-9_./#-])"
)
# Attached currency code + number without whitespace (e.g. "USD12345.67", "CAD1234.50")
_ATTACHED_CCY_NUM = re.compile(  # guard-ok: ISO currency codes glued to an amount: where a number starts
    r"(?<![A-Za-z])(?:CAD|USD|EUR|GBP|AUD|CHF)"
    r"([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)(?![A-Za-z0-9])",
    re.I,
)
# Hash-prefixed document/invoice numbers ("#100009") and hyphen-joined ID lists ("#100001-100002-100003")
_HASH_NUM = re.compile(r"(?<![A-Za-z0-9])#([0-9]{3,})(?![A-Za-z0-9])")
_HYPHEN_ID_LIST = re.compile(r"(?<![A-Za-z0-9])#?([0-9]{4,}(?:-[0-9]{4,})+)(?![A-Za-z0-9])")
# Evidence-only date formats (never used by typed() so prose fractions are never misparsed):
_EV_DATE_DMY_DASH = re.compile(  # guard-ok: month names of a date
    r"(?<![\w-])(3[01]|[12][0-9]|0?[1-9])-"
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*-"
    r"((?:19|20)?[0-9]{2})(?![\w-])",
    re.I,
)
_EV_DATE_COMPACT = re.compile(
    r"(?<![0-9])((?:199|20[0-9])[0-9])(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])(?![0-9])"
)
_EV_DATE_SLASH3 = re.compile(
    r"(?<![0-9/])([0-9]{1,4})/([0-9]{1,2})/([0-9]{2,4})(?![0-9/])"
)
_EV_DATE_MD_CUED = re.compile(  # guard-ok: the words that set a date before an m/d figure in evidence (widens what backs a figure, decides nothing else)
    r"\b(?:on|by|due|deliver(?:y|ed)?|ship(?:s|ped|ping)?|etd|eta|sent|dated|"
    r"expected(?:\s+to\s+deliver)?(?:\s+on)?|before|after|since|until|from)"
    r"\s*[:=]?\s*(1[0-2]|0?[1-9])/(3[01]|[12][0-9]|0?[1-9])(?![0-9/])",
    re.I,
)
_SKIP_BLOCKS = re.compile(r"```+.*?(?:```+|$)|`[^`\n]*`|\]\([^)]*\)|https?://\S+", re.S)
_LIST_MARK = re.compile(r"(?m)^(\s*)[0-9]{1,3}[.)](?=\s)")
_MONTH_NO = {m.lower(): i + 1 for i, m in enumerate(MONTHS)}


def _month(word: str) -> int:
    return _MONTH_NO[word[:3].lower()]  # guard-ok: a month name's first three letters, not a cut


def _dates_in(text: str) -> set[tuple[int, int, Optional[int]]]:
    out: set[tuple[int, int, Optional[int]]] = set()
    for m in _DATE_DM_RANGE.finditer(text):
        mo = _month(m.group(3))
        y = int(m.group(4)) if m.group(4) else None
        out.add((mo, int(m.group(1)), y))
        out.add((mo, int(m.group(2)), y))
    for m in _DATE_MD_RANGE.finditer(text):
        mo = _month(m.group(1))
        y = int(m.group(4)) if m.group(4) else None
        out.add((mo, int(m.group(2)), y))
        out.add((mo, int(m.group(3)), y))
    for m in _DATE_DM.finditer(text):
        out.add((_month(m.group(2)), int(m.group(1)),
                 int(m.group(3)) if m.group(3) else None))
    for m in _DATE_MD.finditer(text):
        out.add((_month(m.group(1)), int(m.group(2)),
                 int(m.group(3)) if m.group(3) else None))
    for m in _DATE_ISO.finditer(text):
        out.add((int(m.group(2)), int(m.group(3)), int(m.group(1))))
        stamp = _as_date(m.group(0))   # a timestamp's day in the business time zone too
        if stamp is not None:
            out.add((stamp.month, stamp.day, stamp.year))
    return out


def _valid_ymd(y: int, mo: int, d: int) -> bool:
    if not (1900 <= y <= 2099 and 1 <= mo <= 12 and 1 <= d <= 31):
        return False
    try:
        dt.date(y, mo, d)
        return True
    except ValueError:
        return False


def _dates_in_evidence(text: str) -> set[tuple[int, int, Optional[int]]]:
    """Additional common date formats appearing in emails, logistics notices, and filenames
    (``18-Aug-2026``, ``20260818``, ``12/07/2026``, ``26/12/09``, cued ``on 12/7``).
    Called only by ``Backing.read`` — never by ``typed()``."""
    out: set[tuple[int, int, Optional[int]]] = set()
    for m in _EV_DATE_DMY_DASH.finditer(text):
        d = int(m.group(1))
        mo = _month(m.group(2))
        yr = int(m.group(3))
        y = (2000 + yr) if yr < 100 else yr
        if _valid_ymd(y, mo, d):
            out.add((mo, d, y))
    for m in _EV_DATE_COMPACT.finditer(text):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if _valid_ymd(y, mo, d):
            out.add((mo, d, y))
    for m in _EV_DATE_SLASH3.finditer(text):
        a, b, c = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if a >= 1900 and _valid_ymd(a, b, c):
            out.add((b, c, a))
        elif c >= 1900:
            if _valid_ymd(c, a, b):
                out.add((a, b, c))
            elif a > 12 and _valid_ymd(c, b, a):
                out.add((b, a, c))
        elif c < 100:
            # YY/MM/DD (e.g. 26/12/09) vs MM/DD/YY (e.g. 12/07/26) vs DD/MM/YY (e.g. 18/08/26)
            if 18 <= a <= 39 and 1 <= b <= 12 and _valid_ymd(2000 + a, b, c):
                out.add((b, c, 2000 + a))
            elif 1 <= a <= 12 and _valid_ymd(2000 + c, a, b):
                out.add((a, b, 2000 + c))
            elif a > 12 and 1 <= b <= 12 and _valid_ymd(2000 + c, b, a):
                out.add((b, a, 2000 + c))
    for m in _EV_DATE_MD_CUED.finditer(text):
        mo, d = int(m.group(1)), int(m.group(2))
        if _valid_ymd(2024, mo, d):
            out.add((mo, d, None))
    return out


# The minus sign (U+2212) and the hyphens a writer or a font puts in a figure or a code
# (U+2010, U+2011) read as the ASCII hyphen-minus: "\u2212640.6" is the figure -640.6 and
# "T\u20117866" the code T-7866. Dashes (U+2013, U+2014) stay: they join ranges ("29\u201333%").
_SIGNS = str.maketrans({"\u2212": "-", "\u2010": "-", "\u2011": "-"})
# A code a system writes with spaces round its hyphen ("T - 7866", "Ceteareth - 20"): also
# held as written without them, the way an answer quotes it.
_SPACED_JOINT = re.compile(r"(?<=[A-Za-z0-9])[ \t]+-[ \t]+(?=[A-Za-z0-9])")


def signs(text: str) -> str:
    """``text`` with its minus signs and hyphens as ASCII ``-`` (``_SIGNS``)."""
    return text.translate(_SIGNS)


def _numbers_in(text: str) -> set[Decimal]:
    out: set[Decimal] = set()
    for m in _NUMBER.finditer(text):
        raw = m.group(0).replace(",", "")
        try:
            d = Decimal(raw)
        except InvalidOperation:
            continue
        out.update({d, abs(d)})
        cleaned = display_numbers.display_number(raw)
        if cleaned is not None and cleaned != raw:
            try:
                cd = Decimal(cleaned)
                out.update({cd, abs(cd)})
            except InvalidOperation:
                pass
    return out


@dataclass
class Backing:
    """What a typed figure may rest on: every number, date and code the session's results
    and the person's own words hold."""
    numbers: set[Decimal] = field(default_factory=set)
    dates: set[tuple[int, int, Optional[int]]] = field(default_factory=set)
    codes: set[str] = field(default_factory=set)
    _rounded: dict[int, tuple[int, set[Decimal]]] = field(default_factory=dict, repr=False)

    def holds(self, figure: Decimal) -> bool:
        """Whether ``figure`` as typed traces to what was read: a number held as it is, or
        one held with more decimals that rounds half up to it at its own 2-4 places (the
        currency's cent or finer: ``claim_checks_parse.rounded_from``, the one rule). A
        typed 1,426,843.29 traces to a read 1426843.2894; 1,426,843 or 1.4 does not (a
        coarser figure is printed from its reference with ``| N``). The trace checks
        where a figure comes from; it never makes the answer copy a value's raw digits
        (owner 12-08)."""
        if figure in self.numbers or abs(figure) in self.numbers:
            return True
        places = -figure.as_tuple().exponent
        if not isinstance(places, int) or not ROUNDED_PLACES[0] <= places <= ROUNDED_PLACES[1]:
            return False
        kept = self._rounded.get(places)
        if kept is None or kept[0] != len(self.numbers):   # numbers only grow: re-read then
            kept = self._rounded[places] = (len(self.numbers),
                                            rounded_values(self.numbers, places))
        return abs(figure) in kept[1]

    def read(self, text: str) -> None:
        text = signs(text)
        self.numbers |= _numbers_in(text)
        for (mo, d, y) in _dates_in(text) | _dates_in_evidence(text):
            self.dates.add((mo, d, y))
            if y is not None:
                self.numbers.add(Decimal(y))
        self.codes |= {c.lower() for c in _CODE.findall(text)}
        joined = _SPACED_JOINT.sub("-", text)
        if joined != text:
            self.codes |= {c.lower() for c in _CODE.findall(joined)}
        # a code's own digits ("PO100109" quoted as "100109") and a number's unit
        for code in _CODE.findall(text):
            u = _UNIT_NUMBER.match(code)
            if u:
                self.numbers.add(Decimal(u.group(1)))
        for m in _ATTACHED_CCY_NUM.finditer(text):
            try:
                d = Decimal(m.group(1).replace(",", ""))
                self.numbers.update({d, abs(d)})
            except InvalidOperation:
                pass
        for m in _HASH_NUM.finditer(text):
            try:
                self.numbers.add(Decimal(m.group(1)))
            except InvalidOperation:
                pass
        for m in _HYPHEN_ID_LIST.finditer(text):
            for seg in m.group(1).split("-"):
                try:
                    self.numbers.add(Decimal(seg))
                except InvalidOperation:
                    pass
        for m in _RATE_NUMBER.finditer(text):
            try:
                d = Decimal(m.group(1).replace(",", ""))
                self.numbers.update({d, abs(d)})
            except InvalidOperation:
                pass
        for m in _RECORD_PREFIX_CODE.finditer(text):
            pref = (m.group(1) or m.group(2) or m.group(3) or "").lower()
            digits = m.group(4)
            self.codes.update({f"{pref}{digits}", f"{pref}-{digits}", f"{pref}#{digits}"})
            try:
                self.numbers.add(Decimal(digits))
            except InvalidOperation:
                pass
        # Dimension strings: compact "2x2x55" backs component numbers {2, 55} in spaced
        # prose ("2 x 2 x 55"), and spaced "2 x 2 x 55" backs compact "2x2x55" in prose.
        for dim in _DIM_COMPACT.findall(text):
            self.codes.add(dim.lower().replace("\u00d7", "x"))
            for part in re.split(r"[xX\u00d7]", dim):
                try:
                    self.numbers.add(Decimal(part))
                except InvalidOperation:
                    pass
        for dim in _DIM_SPACED.findall(text):
            compact = re.sub(r"\s*[xX\u00d7]\s*", "x", dim.lower())
            self.codes.add(compact)

    def holds_date(self, mo: int, d: int, y: Optional[int]) -> bool:
        return (mo, d, y) in self.dates or (y is None and any(
            (a, b) == (mo, d) for a, b, _ in self.dates)) or (mo, d, None) in self.dates


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if k not in ("cite", "result", "ref", "handle", "citation", "origin"):
                yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        yield format(Decimal(repr(value)) if isinstance(value, float) else Decimal(value), "f")


_BRAND_PRODUCT_NUMBER = re.compile(  # guard-ok: excludes fixed software/standard brand numerals (Sage 300, Microsoft 365, ISO 9001) from untraced-figure checks
    r"\b(?:Sage\s+300|(?:Microsoft|Office|Dynamics)\s+365|M365|ISO\s+\d{4,5})\b",
    re.I,
)


def _add_column_sums(back: Backing, got: Mapping[str, Any]) -> None:
    """Add exact overall and per-currency column sums of a tabular tool result into
    ``back.numbers`` so valid summed totals (e.g. per-currency measure sums across rows)
    are recognized as grounded in <1ms without relaxing fabricated-figure detection."""
    cols = got.get("columns")
    rows = got.get("rows")
    if not isinstance(cols, (list, tuple)) or not isinstance(rows, (list, tuple)) or len(rows) < 2:
        return
    col_names = [str(c or "").strip().lower() for c in cols]
    curr_idx = next(
        (i for i, name in enumerate(col_names) if name == "currency" or name.endswith("_currency")),
        None,
    )
    col_sums: dict[int, Decimal] = {}
    col_counts: dict[int, int] = {}
    curr_sums: dict[tuple[int, str], Decimal] = {}
    curr_counts: dict[tuple[int, str], int] = {}
    for row in rows:
        cells = row.get("cells") if isinstance(row, Mapping) else row
        if not isinstance(cells, (list, tuple)):
            continue
        curr = ""
        if curr_idx is not None and curr_idx < len(cells) and cells[curr_idx] is not None:
            curr = str(cells[curr_idx]).strip().upper()
        for i, cell in enumerate(cells):
            if i == curr_idx or isinstance(cell, bool) or cell is None:
                continue
            num: Optional[Decimal] = None
            if isinstance(cell, Decimal):
                num = cell
            elif isinstance(cell, int):
                num = Decimal(cell)
            elif isinstance(cell, float):
                num = Decimal(repr(cell))
            elif isinstance(cell, str):
                num = _number(cell)
            elif isinstance(cell, Mapping) and "value" in cell:
                v = cell.get("value")
                if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
                    num = Decimal(repr(v)) if isinstance(v, float) else Decimal(v)
                elif isinstance(v, str):
                    num = _number(v)
            if num is None or not num.is_finite():
                continue
            col_sums[i] = col_sums.get(i, Decimal(0)) + num
            col_counts[i] = col_counts.get(i, 0) + 1
            if curr:
                key = (i, curr)
                curr_sums[key] = curr_sums.get(key, Decimal(0)) + num
                curr_counts[key] = curr_counts.get(key, 0) + 1
    cent = Decimal("0.01")
    for total, cnt in (
        *((col_sums[i], col_counts[i]) for i in col_sums),
        *((curr_sums[k], curr_counts[k]) for k in curr_sums),
    ):
        if cnt < 2:
            continue
        back.numbers.update({total, abs(total)})
        try:
            q = total.quantize(cent, rounding=ROUND_HALF_UP)
        except InvalidOperation:
            pass
        else:
            back.numbers.update({q, abs(q)})


def backing(events: Sequence[Mapping[str, Any]], asked: Sequence[str] = (),
            files: Sequence[str] = (), today: Optional[dt.date] = None, *,
            dated: bool = True) -> Backing:
    """What the session's results (``events``), the person's words (``asked``) and their
    files hold. ``dated`` (default): today and yesterday count as held too (an answer may
    say the date it was asked); False for what one result alone holds."""
    back = Backing()
    for event in events:
        if event.get("type") != "tool_call" or event.get("is_error") \
                or str(event.get("name") or "") not in EVIDENCE_TOOLS:
            continue
        got = _parsed(event.get("result"))
        if isinstance(got, Mapping) and got.get("error"):
            continue
        if isinstance(got, Mapping):
            _add_column_sums(back, got)
        for text in _strings(got):
            back.read(text)
            number = _number(text)
            if number is not None:
                back.numbers.update({number, abs(number)})
            day = _as_date(text)
            if day is not None:
                back.dates.add((day.month, day.day, day.year))
    for said in [*asked, *files]:
        back.read(str(said or ""))
    if not dated:
        return back
    today = today or dt.datetime.now(TZ).date()
    for day in (today, today - dt.timedelta(days=1)):
        back.dates.add((day.month, day.day, day.year))
        back.numbers.add(Decimal(day.year))
    return back


def typed(text: str, back: Backing) -> list[str]:
    """The figures, dates and codes typed in ``text`` (references already printed or cut
    out) that ``back`` does not hold, each once, in order."""
    plain = signs(_SKIP_BLOCKS.sub(" ", text))
    plain = _LIST_MARK.sub(r"\1", plain)
    plain = re.sub(r"(?m)^\s*#{1,6}\s", "", plain)
    out: list[str] = []

    def miss(what: str) -> None:
        what = what.strip().rstrip(".,;:")
        if what not in out:
            out.append(what)
    spans: list[tuple[int, int]] = []

    def free(start: int, end: int) -> bool:
        return not any(a <= start < b or a < end <= b for a, b in spans)

    for rx, order in ((_DATE_DM_RANGE, "dmr"), (_DATE_MD_RANGE, "mdr")):
        for m in rx.finditer(plain):
            if not free(*m.span()):
                continue
            if order == "dmr":
                mo = _month(m.group(3))
                d1, d2 = int(m.group(1)), int(m.group(2))
                y = int(m.group(4)) if m.group(4) else None
            else:
                mo = _month(m.group(1))
                d1, d2 = int(m.group(2)), int(m.group(3))
                y = int(m.group(4)) if m.group(4) else None
            spans.append(m.span())
            if not (back.holds_date(mo, d1, y) and back.holds_date(mo, d2, y)):
                miss(m.group(0).strip())
    for rx, order in ((_DATE_DM, "dm"), (_DATE_MD, "md"), (_DATE_ISO, "iso")):
        for m in rx.finditer(plain):
            if not free(*m.span()):
                continue
            if order == "iso":
                mo, d, y = int(m.group(2)), int(m.group(3)), int(m.group(1))
            elif order == "dm":
                mo = _month(m.group(2))
                d, y = int(m.group(1)), int(m.group(3)) if m.group(3) else None
            else:
                mo = _month(m.group(1))
                d, y = int(m.group(2)), int(m.group(3)) if m.group(3) else None
            spans.append(m.span())
            if not back.holds_date(mo, d, y):
                miss(m.group(0).strip())
    for m in _BRAND_PRODUCT_NUMBER.finditer(plain):
        if free(*m.span()):
            spans.append(m.span())
    for m in _RATE_NUMBER.finditer(plain):
        if not free(*m.span()):
            continue
        try:
            d = Decimal(m.group(1).replace(",", ""))
        except InvalidOperation:
            continue
        if not back.holds(d):
            miss(m.group(0))
        spans.append(m.span())
    for m in _CODE.finditer(plain):
        if not free(*m.span()):
            continue
        u = _UNIT_NUMBER.match(m.group(0))
        if u:   # a number with its unit: the number is the figure
            if Decimal(u.group(1)) not in back.numbers:
                miss(m.group(0))
        elif m.group(0).lower() not in back.codes:
            miss(m.group(0))
        spans.append(m.span())
    for m in _NUMBER.finditer(plain):
        if not free(*m.span()):
            continue
        try:
            d = Decimal(m.group(0).replace(",", ""))
        except InvalidOperation:
            continue
        if not back.holds(d):
            miss(m.group(0))
    return out
