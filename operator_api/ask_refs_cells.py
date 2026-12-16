"""How one cell of a result is read as a value (split from ``ask_refs``): its kind (money,
currency, percent, a quantity with its unit of measure, a date, text as stored), what an
empty cell means in words, and the one unit of a quantity column. Everything here reads a
``Result`` through its attributes only (``columns``, ``profile``, ``rows``, ``stat``,
``col``, ``numeric``, ``held_all``...), so this module sits under ``ask_refs`` and never
imports it; ``ask_refs`` re-exports these names, and the errors a read raises are defined
here for that reason."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Mapping, Optional, Sequence

from .ask_refs_figures import _as_date, _number, _plain

if TYPE_CHECKING:
    from .ask_refs import Result


class RefError(ValueError):
    """A reference that does not resolve: why, in words for the writer, and its ``kind``
    (missing_column, unread_row, ambiguous_row, no_result, not_a_number, empty_cell,
    not_summed, partial_profile, currency, units, grammar, other) for the log line, which never carries the words: they may
    hold the data's values."""

    def __init__(self, message: str = "", kind: str = "other") -> None:
        super().__init__(message)
        self.kind = kind


class UnitsMixed(RefError):
    """A quantity column in several units: no one unit to print, but its parts can be."""

    def __init__(self, message: str = "", kind: str = "units") -> None:
        super().__init__(message, kind)


_ISO_CURRENCY_CODES = frozenset({"CAD", "USD", "EUR", "GBP", "AUD", "CHF"})
# the decimals of every currency the host knows (ISO 4217 minor units): an amount printed
# as money (``| money``) is printed to its cent
CURRENCY_PLACES = 2
_COL_CCY_RX = re.compile(r"(?:^|[^A-Za-z])(CAD|USD|EUR|GBP|AUD|CHF)(?:$|[^A-Za-z])", re.I)
_COL_PCT_RX = re.compile(r"(?:%|(?:^|[^A-Za-z])(?:pct|percent|percentage)(?:$|[^A-Za-z]))", re.I)
_NON_MONEY_COL_NAMES = frozenset({
    "count", "row_count", "rows", "unread_cells", "invoices", "orders", "customers",
    "suppliers", "lines", "items", "qty", "quantity", "open_qty", "received_qty",
    "ordered_qty", "days", "days_late", "days_overdue", "n", "parts",
    "parts_for_half", "unknown_parts", "accounts", "messages", "emails", "units",
})
_NON_MONEY_COL_RX = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:"
    r"count|cnt|qty|quantity|days|hours|hrs|weeks|months|years|"
    r"kg|g|mg|lb|lbs|oz|ml|litres?|liters?|units|pcs?|pieces?|"
    r"unread|num|number|rank|index|idx|age|lead[_ ]time|score|ratio|share|pct|percent|weight|volume|"
    r"total[_ ]+(?:orders|invoices|lines|items|customers|suppliers|accounts|messages|emails|batches|lots|parts|rows|pos|shipments|receipts)"
    r")(?:$|[^A-Za-z0-9])",
    re.I,
)
_MONEY_LIKE_COL_RX = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:"
    r"revenue|sales|total|subtotal|amount|value|price|cost|margin|"
    r"profit|loss|balance|owed|due|overdue|payable|payables|receivable|receivables|"
    r"spend|net|gross|freight|tax|discount|credit|debit|paid|unpaid|payment|"
    r"fee|charge|est|budget|extended|v"
    r")(?:$|[^A-Za-z0-9])",
    re.I,
)


def _unquote_col(name: str) -> str:
    s = str(name or "").strip()
    return s[1:-1] if len(s) >= 2 and s[0] == '"' and s[-1] == '"' else s


def _infer_col_currency(col_name: str) -> Optional[str]:
    clean = _unquote_col(col_name)
    found = {m.group(1).upper() for m in _COL_CCY_RX.finditer(clean)}
    return next(iter(found)) if len(found) == 1 else None


def _infer_col_unit(col_name: str) -> Optional[str]:
    clean = _unquote_col(col_name)
    return "pct" if _COL_PCT_RX.search(clean) else None


def _is_non_money_col(col_name: str) -> bool:
    clean = _unquote_col(col_name).strip().lower()
    if not clean:
        return True
    if _infer_col_unit(col_name) == "pct":
        return True
    return clean in _NON_MONEY_COL_NAMES or bool(_NON_MONEY_COL_RX.search(clean))


def _is_money_col(res: "Result", col_name: str) -> bool:
    """True when ``col_name`` is explicitly typed ``money`` in the result profile, or has a
    money-like name (excluding count/qty/duration/weight/pct columns)."""
    clean = _unquote_col(col_name).strip()
    try:
        stat = res.stat(clean)
    except RefError:
        stat = None
    if stat is not None and stat.get("kind") == "money":
        return True
    if _is_non_money_col(clean):
        return False
    return bool(_MONEY_LIKE_COL_RX.search(clean))


def _single_ccy_from_profile_entry(c: Mapping[str, Any]) -> Optional[str]:
    if (c.get("nulls") or 0) != 0:
        return None
    if c.get("distinct") != 1:
        return None
    vals = c.get("values")
    if not (isinstance(vals, list) and len(vals) == 1 and isinstance(vals[0], Mapping)):
        return None
    code = str(_plain(vals[0].get("cell")) or "").strip().upper()
    return code if code in _ISO_CURRENCY_CODES else None


def _profile_single_currency(res: "Result", col_name: str = "") -> Optional[str]:
    """If the result's profile records an unambiguous single ISO currency for ``col_name``
    (zero NULLs, ``distinct == 1``, and consistent across currency columns when generic),
    return that code; return None for non-money columns or ambiguous/multi-currency profiles."""
    cols = res.profile.get("columns")
    if not isinstance(cols, list):
        return None
    clean = _unquote_col(col_name).strip() if col_name else ""
    partner = f"{clean.lower()}_currency" if clean else ""
    ccy_entries: list[tuple[str, Mapping[str, Any]]] = []
    for c in cols:
        if not isinstance(c, Mapping):
            continue
        raw_name = _plain(c.get("column"))
        cname = ("" if raw_name is None else str(raw_name)).strip().lower()
        if cname in ("currency", "ccy") or cname.endswith("_currency"):
            ccy_entries.append((cname, c))
    if not ccy_entries:
        return None
    if partner:
        for cname, entry in ccy_entries:
            if cname == partner:
                return _single_ccy_from_profile_entry(entry)
    if clean and not _is_money_col(res, clean):
        return None
    found: set[str] = set()
    for _cname, entry in ccy_entries:
        code = _single_ccy_from_profile_entry(entry)
        if code is None:
            return None
        found.add(code)
    return next(iter(found)) if len(found) == 1 else None


def _cell_currency(res: "Result", row: Sequence[Any], col_name: str) -> Optional[str]:
    """Infer the ISO currency of the cell ``col_name`` of the row ``row`` (its cells) from
    an explicit column currency suffix (``revenue_cad``, ``Revenue (USD)``), an explicit
    partner column (``<col>_currency``), or a single generic row currency column for
    money-typed/money-like columns only (never inherited onto count/qty/duration/weight
    columns)."""
    clean = _unquote_col(col_name)
    named = _infer_col_currency(clean)
    if named is not None:
        return named
    if _infer_col_unit(clean) == "pct":
        return None
    col_low = clean.lower()
    # 1. Explicit partner column: <col>_currency (always authoritative for this column)
    partner = f"{col_low}_currency"
    for idx, c in enumerate(res.columns):
        if c.lower() == partner and idx < len(row):
            code = str(_plain(row[idx]) or "").strip().upper()
            if code in _ISO_CURRENCY_CODES:
                return code
    # 2. General row currency column ONLY for money-typed or money-like columns
    if not _is_money_col(res, clean):
        return None
    return row_currency(res, row)


def row_currency(res: "Result", row: Sequence[Any], col_name: str = "") -> Optional[str]:
    """The currency the row ``row`` states: the cell's own ``<col>_currency`` partner, else
    the result's one currency column (``currency``, ``ccy``, ``*_currency``), when it holds
    an ISO code in this row; None otherwise. Whether the cell is money is not decided here:
    a row that states a currency puts its untyped numbers in a money context
    (``money_unsaid``), and ``|money`` takes its currency from it."""
    if col_name:
        partner = f"{_unquote_col(col_name).lower()}_currency"
        for idx, c in enumerate(res.columns):
            if c.lower() == partner and idx < len(row):
                code = str(_plain(row[idx]) or "").strip().upper()
                if code in _ISO_CURRENCY_CODES:
                    return code
    ccy_cols = [
        idx for idx, c in enumerate(res.columns)
        if c.lower() in ("currency", "ccy", "revenue_currency", "value_currency",
                         "total_currency", "amount_currency")
        or c.lower().endswith("_currency")
    ]
    if len(ccy_cols) == 1 and ccy_cols[0] < len(row):
        code = str(_plain(row[ccy_cols[0]]) or "").strip().upper()
        if code in _ISO_CURRENCY_CODES:
            return code
    return None


def _iso(cell: Any) -> Optional[str]:
    code = str(_plain(cell) or "").strip().upper()
    return code if code in _ISO_CURRENCY_CODES else None


def code_columns(res: "Result") -> list[int]:
    """The result's columns whose every value read is an ISO 4217 code (Sage's
    ``codecurn``, a home-currency code beside it). Never a label for an amount (which
    currency an amount is in is stated only by its own ``<col>_currency`` partner or the
    writer): read only so a figure over rows holding different codes is refused, never one
    number (``ask_refs._text_figure``). Read once per result."""
    held = getattr(res, "_code_columns", None)
    if held is not None and held[0] == len(res.rows):
        return list(held[1])
    out = []
    for idx, c in enumerate(res.columns):
        try:
            stat = res.stat(c)
        except RefError:
            stat = {}
        if _holds_codes(res, idx, stat):
            out.append(idx)
    res._code_columns = (len(res.rows), tuple(out))
    return out


def partner_currency(res: "Result", row: Sequence[Any], col_name: str) -> Optional[str]:
    """The currency the row states for the cell ``col_name`` through its own partner column
    (``<col>_currency``: the pairing the business views declare), or None."""
    partner = f"{_unquote_col(col_name).lower()}_currency"
    for idx, c in enumerate(res.columns):
        if c.lower() == partner and idx < len(row):
            return _iso(row[idx])
    return None


def _holds_codes(res: "Result", idx: int, stat: Mapping[str, Any]) -> bool:
    """Whether every value of column ``idx`` read (each row shown and, when the profile
    lists them, every value of the whole result) is an ISO 4217 code, and one is read."""
    cells = [_plain(r[idx]) for r in res.rows.values() if idx < len(r)]
    present = [c for c in cells if c is not None and str(c).strip()]
    if not present or any(_iso(c) is None for c in present):
        return False
    listed = stat.get("values")
    if isinstance(listed, list):
        return all(isinstance(v, Mapping) and (_plain(v.get("cell")) is None
                                                or _iso(v.get("cell")) is not None)
                   for v in listed)
    return True


@dataclass
class Value:
    number: Optional[Decimal] = None
    date: Optional[dt.date] = None
    text: Optional[str] = None
    exact: bool = True    # read as stored (a cell, a count, a sum): printed at its own scale
    money: bool = False   # a column the views type money (profile ``kind``), or said money
    said: bool = False    # the writer said its format is money (``| money``): to the cent
    currency: Optional[str] = None  # ISO currency code when known (prevents CAD + USD mixing)
    unit: Optional[str] = None      # unit tag when known (e.g. "pct")
    literal: bool = False           # plain numeric literal in expression (e.g. 100)
    qty_unit: Optional[str] = None  # a quantity's unit of measure (its row's unit column)
    unit_note: Optional[str] = None  # a quantity whose unit is not known: why (printed)
    empty: bool = False             # an empty cell: ``text`` says what it means
    parts: tuple["Value", ...] = ()  # a sum over several currencies or units: its parts, each
                                     # a figure of its own (``figure_sums.split``), never one total
    # a number held in a text column (a code, or an amount a source stores as text: every
    # Sage view): printed as stored, and read as this figure (its digits, with the kind,
    # currency and unit a number cell of its column gets) when the writer gives it a
    # number's format (``| money``, ``| N``) or does arithmetic with it (``as_figure``)
    digits: Optional["Value"] = None


def as_figure(value: Value) -> Value:
    """``value`` as a figure: a number held in a text column read as the number its digits
    state (``Value.digits``), when the writer formats it as a number or computes with it;
    any other value as it is. The digits are the cell's own: nothing is read that the
    result does not hold."""
    if value.number is None and value.digits is not None:
        return value.digits
    return value


# What an empty cell means, in words (never a placeholder): a cell the reader's door withheld
# reads NULL (``plx.sql``: named in the result's ``withheld``), any other is not recorded at
# the source, and a column whose views define its empty or small values says that instead.
WITHHELD = "withheld at your access level"
NOT_RECORDED = "not recorded"
MAYBE_WITHHELD = "not recorded, or withheld at your access level"
# What a value of 0 or less means (``business_views`` ``days_late``: above 0 is late, 0 or
# less not yet due). An empty cell of a view's column says the view's own definition of it
# (``_VIEW_EMPTY``: "empty when the order is not open or has no required_date").
_SMALL_MEANS = {"days_late": "not late"}
# the start of a clause of a column's definition saying what its empty value is: at the
# start of the definition or of one of its clauses ("; empty when", ", empty when",
# "(empty: ...", ": NULL when", a new sentence ". Empty when"), never "why required_date is empty: ..." (another column's)
_VIEW_EMPTY = re.compile(r"(?:^|[;,(:]\s*|\.\s+)(?:empty|null)\b\s*(?P<lead>:\s*|(?=(?:when|for|if)\s))",
                         re.I)
# A quantity's unit: its own ``<col>_unit``/``<col>_uom`` column, else the row's one unit column.
_QTY_COL = re.compile(r"(?:^|_)(?:qty|quantity)(?:_|$)", re.I)
_UNIT_COLS = frozenset({"uom", "unit", "unit_of_measure", "units_of_measure", "quantity_unit",
                        "qty_unit"})
NO_UNIT_COLUMN = "(no unit in this result)"
UNIT_NOT_RECORDED = "(unit not recorded)"
UNIT_NOT_KNOWN = "(unit not known)"


def empty_words(res: "Result", col: str) -> str:
    """What the empty cell of ``col`` means for this reader (module doc)."""
    name = _unquote_col(col).casefold()
    if name in res.withheld:
        return WITHHELD
    meaning = view_empty(res, name) or NOT_RECORDED
    if res.partial and (res.view_columns is None or name not in res.view_columns):
        # a column of no view the result read (an alias, a computed one): whether its
        # cells were withheld is not known
        return MAYBE_WITHHELD if meaning == NOT_RECORDED else f"{meaning}, or withheld at " \
            "your access level"
    return meaning


def view_empty(res: "Result", name: str) -> Optional[str]:
    """What the one view the result read with column ``name`` says its empty value is
    ("empty when the order is not open or has no required_date"), or None (no such view,
    several, or a definition that does not say)."""
    docs = (res.view_columns or {}).get(name) or frozenset()
    if len(docs) != 1:
        return None
    doc = next(iter(docs))
    m = _VIEW_EMPTY.search(doc)
    if m is None:
        return None
    said = _clause(doc, m.end()).rstrip(" .,")
    if not said:
        return None
    return f"empty: {said}" if m.group("lead").startswith(":") else f"empty {said}"


def _clause(doc: str, at: int) -> str:
    """The clause of ``doc`` from ``at`` to its end: a ";" or the ")" closing a parenthesis
    it began inside, or the end of a sentence; its own parentheses kept whole."""
    depth, out = 0, []
    for i in range(at, len(doc)):
        ch = doc[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and (ch == ";" or (ch == "." and doc[i + 1:i + 2] in ("", " "))):
            break
        out.append(ch)
    said = " ".join("".join(out).split())
    # one sentence may state several cases ("Empty when A, and when B: why"): the cell says the first
    said = re.split(r",\s+and\s+(?:when|for|if)\b", said, maxsplit=1)[0]
    return said + ")" * depth   # a parenthesis the definition never closed


def unit_column(res: "Result", col: str) -> Optional[int]:
    """The index of the column that holds ``col``'s unit of measure, or None."""
    low = _unquote_col(col).casefold()
    names = [c.casefold() for c in res.columns]
    for own in (f"{low}_unit", f"{low}_uom"):
        if own in names:
            return names.index(own)
    generic = [i for i, n in enumerate(names) if n in _UNIT_COLS or n.endswith("_uom")]
    return generic[0] if len(generic) == 1 else None


def is_quantity(res: "Result", col: str) -> bool:
    """Whether ``col`` is a quantity: its name says qty or quantity, it is not money, and
    its profile sums it or does not describe it (a quantity is never left without its unit
    because the host did not profile the column)."""
    clean = _unquote_col(col)
    if not _QTY_COL.search(clean) or _money_col(res, clean):
        return False
    try:
        return "sum" in res.stat(col)
    except RefError:
        return True


def cell_value(res: "Result", cells: Sequence[Any], col: str) -> Value:
    """The cell ``col`` of the row ``cells`` as the answer prints it: a number with its
    kind (money, currency, percent, a quantity's unit), a date, text as stored, or what an
    empty one means (``empty_words``)."""
    idx = res.col(col)
    raw = cells[idx] if idx < len(cells) else None
    plain = _plain(raw)
    if plain is None or (isinstance(plain, str) and not plain.strip()):
        return Value(text=empty_words(res, col), empty=True)
    if isinstance(plain, bool):
        return Value(text="Yes" if plain else "No")
    got = _cell_value(raw)
    if got.number is not None and not res.numeric(col) and not is_quantity(res, col):
        # a number held in a text column (a PO or item number, or a Sage amount): printed
        # as stored; a number's format or arithmetic reads its digits (``as_figure``)
        return Value(text=str(plain), digits=_figure(res, cells, col, got))
    if got.number is None:
        return got
    name = _unquote_col(col).casefold()
    if name in _SMALL_MEANS and got.number <= 0:
        return Value(text=_SMALL_MEANS[name])
    return _figure(res, cells, col, got)


def _figure(res: "Result", cells: Sequence[Any], col: str, got: Value) -> Value:
    """The number ``got`` of the cell ``col`` of the row ``cells`` with its kind: money,
    its currency, a percent, a quantity's unit (``cell_value``)."""
    got = replace(got, money=_money_col(res, col),
                  currency=_cell_currency(res, cells, col), unit=_infer_col_unit(col))
    if is_quantity(res, col):
        at = unit_column(res, col)
        unit = _plain(cells[at]) if at is not None and at < len(cells) else None
        if at is None:
            got = replace(got, unit_note=NO_UNIT_COLUMN)
        elif unit is None or not str(unit).strip():
            got = replace(got, unit_note=UNIT_NOT_RECORDED)
        else:
            got = replace(got, qty_unit=str(unit).strip())
    return got


def _money_col(res: "Result", column: str) -> bool:
    """Whether the host's profile says the column is money (its source column's declared
    kind, ``result_profile.roles``): never guessed from a column name or from a value's
    digits (a share rounded to one decimal, 16.9, is no amount in cents)."""
    try:
        stat = res.stat(column)
    except RefError:
        return False
    return stat.get("kind") == "money"


def _profile_unit(res: "Result", col: str) -> tuple[Optional[str], Optional[str]]:
    """(the one unit of every row of the quantity ``col``, why none): read off the rows when
    every row was shown, else off the profile of its unit column; several is an error."""
    at = unit_column(res, col)
    if at is None:
        return None, NO_UNIT_COLUMN
    if res.held_all():
        cells = [_plain(r[at]) if at < len(r) else None for r in res.rows.values()]
        units = sorted({str(u).strip() for u in cells if u is not None and str(u).strip()})
        missing = any(u is None or not str(u).strip() for u in cells)
    else:
        try:
            stat = res.stat(res.columns[at])
        except RefError:
            return None, UNIT_NOT_KNOWN
        vals = stat.get("values")
        if not isinstance(vals, list):
            return None, UNIT_NOT_KNOWN
        units = sorted({str(_plain(v.get("cell"))).strip() for v in vals
                        if isinstance(v, Mapping) and _plain(v.get("cell")) is not None})
        if isinstance(stat.get("distinct"), int) and stat["distinct"] > len(units):
            units.append("more")
        missing = bool(stat.get("nulls"))
    if len(units) > 1:
        raise UnitsMixed(f"those quantities are in several units ({', '.join(units)}): read "
                         "each unit with a query or a key")
    if units and not missing:
        return units[0], None
    return None, UNIT_NOT_RECORDED


def _cell_value(cell: Any) -> Value:
    number = _number(cell)
    if number is not None:
        return Value(number=number)
    day = _as_date(cell)
    if day is not None:
        return Value(date=day)
    plain = _plain(cell)
    if isinstance(plain, list):
        return Value(text=", ".join(str(_plain(x)) for x in plain))
    if plain is None:   # a profile figure with no value (a cell's empties: ``cell_value``)
        return Value(text=NOT_RECORDED, empty=True)
    return Value(text=str(plain))
