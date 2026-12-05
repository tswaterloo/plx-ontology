"""Answers by reference (Ask plan 4.3, A2): the host prints the figures.

The model writes a figure it takes from a ``plx.sql`` result as a reference in double
braces, and the host replaces it with the value from that result, so no count, total,
share or difference is ever typed by the model:

- ``{{sql://<id>#row=3.total}}``: one cell (any column, by its name);
- ``{{count(sql://<id>)}}``: the result's exact row count (the host's profile);
- ``{{sum(sql://<id>.total, CAD)}}``, ``{{min(...)}}``, ``{{max(...)}}``,
  ``{{distinct(sql://<id>.supplier)}}``, ``{{nulls(sql://<id>.purchaser)}}``: from the
  profile of the WHOLE result (a money sum names its currency when it holds several);
- arithmetic over those (``+ - * /``, parentheses, plain numbers) with ``| N`` for N
  decimal places: ``{{sum(sql://a.v, CAD) / sum(sql://b.v, CAD) * 100 | 1}}`` is a share
  of unrounded totals; ``{{days(sql://<id>#row=0.requested_date, today)}}`` the days
  between two dates.

``render`` resolves every reference against the results the session got (its events) and
lists what it could not: a reference to a result, row or column that is not there, and
each figure, date or record number typed outside a reference that no result and none of
the person's own words hold. The caller sends those back to the model once
(``repair_message``); a figure still untraced after that is said in one line under the
answer (the payload's ``untraced``), never tagged inside it. Which text is a figure is read with
one tokenizer (numbers, dates, codes holding digits); what a figure means is the model's
and the checker's business, never decided here."""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from operating import display_numbers

_SENT_END = re.compile(
    r"(?:(?<=[.!?])|(?<=[.!?]\*\*)|(?<=[.!?][\"')\]])|(?<=[.!?]\*\*[\"')\]]))\s+(?=[A-Z0-9*{\"'(\[])"
)
_LIST_PREFIX = re.compile(r"^([ \t]*(?:[-*+]|\d+[.)])\s+)")
_ATX_HEADING = re.compile(r"^[ \t]*(#{1,6})[ \t]+\S")
_BOLD_COLON_HEADING = re.compile(
    r"^[ \t]*\*\*[^*\n]{1,120}?\*\*:[ \t]*$|^[ \t]*\*\*[^*\n]{1,120}?:\*\*[ \t]*$"
)
_PLAIN_COLON_HEADING = re.compile(r"^[ \t]*[A-Z][^|\n]{1,100}:[ \t]*$")


@dataclass
class Patch:
    start: int
    end: int
    sentence: str
    why: str
    ask: str = ""
    kinds: tuple[str, ...] = ()


def sentence_spans(text: str) -> list[tuple[int, int]]:
    """Sentence (start, end) spans in ``text``; fenced blocks are skipped and table rows
    are kept whole."""
    out: list[tuple[int, int]] = []
    fenced = False
    pos = 0
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        start = pos
        pos += len(line)
        if body.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced or not body.strip():
            continue
        if body.lstrip().startswith("|"):
            out.append((start, start + len(body)))
            continue
        last = 0
        for m in _SENT_END.finditer(body):
            if body[last:m.start()].strip():
                out.append((start + last, start + m.start()))
            last = m.end()
        if body[last:].strip():
            out.append((start + last, start + len(body)))
    return out


def _sentence_with(text: str, needle: str, after: int = 0) -> Optional[tuple[int, int]]:
    at = text.find(needle, after)
    if at < 0:
        return None
    return next(((a, b) for a, b in sentence_spans(text) if a <= at < b), None)


def _heading_level(line: str) -> Optional[int]:
    stripped = line.strip()
    if not stripped or stripped.startswith("|") or _LIST_PREFIX.match(line):
        return None
    m = _ATX_HEADING.match(line)
    if m:
        return len(m.group(1))
    if _BOLD_COLON_HEADING.match(line):
        return 7
    if _PLAIN_COLON_HEADING.match(line) and ". " not in stripped[:-1]:
        return 7
    return None

TZ = ZoneInfo("America/New_York")
SQL_TOOL = "plx.sql"
DOC_TOOL = "plx.read_document"   # a table:true read is a result too (doc://<id>)
# tools whose results back a typed figure (their text, cells and profiles)
EVIDENCE_TOOLS = ("plx.sql", "plx.search", "plx.open", "plx.read_document", "plx.read_web_link", "plx.insight",
                  "plx.my_work", "plx.my_open_work", "plx.po_lifecycle", "plx.production", "plx.projects",
                  "plx.purchase_order_package", "plx.party_relationship_brief",
                  "plx.shipment_cost_package", "plx.pricing_catalog_brief")

_REF = re.compile(r"\{\{(.*?)\}\}", re.S)
_FENCE = re.compile(r"(```+.*?(?:```+|$))", re.S)
_OPEN_TAIL = re.compile(r"\{\{(?:(?!\}\}).)*$", re.S)
_RID = r"(?:sql|doc)://[0-9a-f]{20}"
_COL = r'(?:"[^"]{1,120}"|[A-Za-z0-9_?][A-Za-z0-9_?]{0,62})'
_UNQUOTED_COL_PREFIX = re.compile(rf"(?P<rid>{_RID})(?P<row>#row=[0-9]{{1,5}})?\.(?!\")")
_COL_DELIM = frozenset(" \t\r\n),|+-*/")
_SIMPLE_COL = re.compile(r"^[A-Za-z0-9_?]+$")


def _quote_known_columns(text: str, found: Mapping[str, "Result"]) -> str:
    """When an expression writes an unquoted column alias containing spaces or punctuation
    (e.g. ``sql://<id>#row=0.Total revenue``) that matches a real column of that result,
    wrap the column name in double quotes so the tokenizer reads it cleanly instead of
    triggering a false-positive reference repair turn."""
    if not found or "://" not in text:
        return text
    out: list[str] = []
    pos = 0
    for m in _UNQUOTED_COL_PREFIX.finditer(text):
        if m.start() < pos:
            continue
        res = found.get(m.group("rid"))
        if res is None:
            continue
        special = sorted(
            (c for c in res.columns if c and '"' not in c and not _SIMPLE_COL.fullmatch(c)),
            key=len,
            reverse=True,
        )
        if not special:
            continue
        tail = text[m.end():]
        matched = next(
            (c for c in special
             if tail.startswith(c)
             and (len(tail) == len(c) or tail[len(c)] in _COL_DELIM)),
            None,
        )
        if matched is None:
            continue
        out.append(text[pos:m.end()])
        out.append(f'"{matched}"')
        pos = m.end() + len(matched)
    if not out:
        return text
    out.append(text[pos:])
    return "".join(out)
_TOKEN = re.compile(
    rf"\s*(?:(?P<cell>{_RID}#row=(?P<row>[0-9]{{1,5}})\.(?P<ccol>{_COL}))"
    rf"|(?P<colref>{_RID}\.(?P<col>{_COL}))|(?P<rid>{_RID})"
    r"|(?P<num>[0-9]+(?:\.[0-9]+)?)|(?P<name>[A-Za-z_]+)|(?P<op>[-+*/(),]))")
FUNCS = frozenset({"count", "sum", "min", "max", "distinct", "nulls", "days", "excluded"})
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class RefError(ValueError):
    pass


# ----------------------------------------------------------------------------- results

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


@dataclass
class Result:
    columns: list[str]
    rows: dict[int, list[Any]] = field(default_factory=dict)
    profile: dict[str, Any] = field(default_factory=dict)
    excluded: list[dict[str, Any]] = field(default_factory=list)
    # one row by construction (a measure read with no breakdown, a statement of aggregates
    # with no GROUP BY): its row count is 1 whatever it counts (``one_aggregate_row``)
    aggregate: bool = False

    def col(self, name: str) -> int:
        name = name[1:-1] if name.startswith('"') else name
        if name in self.columns:
            return self.columns.index(name)
        low = name.casefold()
        for idx, col in enumerate(self.columns):
            if col.casefold() == low:
                return idx
        raise RefError(f"no column {name}")

    def numeric(self, name: str) -> bool:
        """Whether the column is a number column (its profile sums it, or says why not);
        unknown (no profile): a number."""
        try:
            got = self.stat(name)
        except RefError:
            return not self.profile
        return "sum" in got

    def stat(self, name: str) -> Mapping[str, Any]:
        cols = self.profile.get("columns")
        if not isinstance(cols, list):
            raise RefError("this result has no profile")
        name = name[1:-1] if name.startswith('"') else name

        def _col_text(c: Mapping[str, Any]) -> str:
            raw = _plain(c.get("column"))
            return "" if raw is None else str(raw)

        got = next((c for c in cols if isinstance(c, Mapping) and _col_text(c) == name), None)
        if got is None:
            low = name.casefold()
            got = next((c for c in cols if isinstance(c, Mapping)
                        and _col_text(c).casefold() == low), None)
        if got is None:
            raise RefError(f"no column {name}")
        return got


def results(events: Sequence[Mapping[str, Any]]) -> dict[str, Result]:
    """Every ``plx.sql`` result the session got, by id: its columns, the rows it showed
    (by their row number in the whole result; a page adds its rows) and its profile."""
    out: dict[str, Result] = {}
    for event in events:
        if event.get("type") != "tool_call" or event.get("is_error") \
                or str(event.get("name") or "") not in (SQL_TOOL, DOC_TOOL):
            continue
        got = _parsed(event.get("result"))
        if not isinstance(got, Mapping) or not isinstance(got.get("result"), str) \
                or got.get("error"):
            continue
        if str(event.get("name")) == DOC_TOOL and not got["result"].startswith("doc://"):
            continue
        rid = got["result"]
        # a column is its name as text: a document's header cell comes wrapped (its
        # ``untrusted_text``), a blank or numbered one as None or a number; every reader of
        # ``columns`` (a name match, a quoted-alias scan) reads text, never a TypeError
        kept = out.setdefault(rid, Result([
            "" if c is None else str(_plain(c)) if isinstance(_plain(c), (str, int, float))
            else json.dumps(_plain(c), default=str)
            for c in got.get("columns") or []]))
        if isinstance(got.get("profile"), Mapping):
            kept.profile = dict(got["profile"])
        if isinstance(got.get("excluded"), list):
            kept.excluded = [x for x in got["excluded"] if isinstance(x, Mapping)]
        kept.aggregate = kept.aggregate or one_aggregate_row(got, _event_args(event))
        for row in got.get("rows") or ():
            if not isinstance(row, Mapping):
                continue
            m = re.search(r"#row=([0-9]+)$", str(row.get("cite") or ""))
            if m and isinstance(row.get("cells"), list):
                kept.rows[int(m.group(1))] = row["cells"]
    return out


def _event_args(event: Mapping[str, Any]) -> Mapping[str, Any]:
    args = event.get("arguments") or event.get("input") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return {}
    return args if isinstance(args, Mapping) else {}


_AGGREGATES = frozenset({"count", "sum", "avg", "min", "max", "bool_and", "bool_or",
                         "every", "string_agg", "array_agg", "json_agg", "jsonb_agg",
                         "percentile_cont", "percentile_disc", "stddev", "variance"})


def one_aggregate_row(got: Mapping[str, Any], args: Mapping[str, Any]) -> bool:
    """Whether a plx.sql result is one row by construction: a measure read with no
    breakdown (``by``), or a statement whose top-level SELECT list is aggregate calls only,
    with no top-level GROUP BY (read by SQL grammar from ``sql_work.tokens``, never from
    words of the question). Unreadable: not one (count() stands as the row count)."""
    if isinstance(got.get("measure"), Mapping):
        return not any(args.get(k) for k in ("by", "compare", "why", "unusual", "forecast"))
    sql = args.get("sql")
    if not isinstance(sql, str):
        return False
    from operating import sql_work
    toks = sql_work.tokens(sql) or []
    depth, top, items, cur = 0, [], [], []
    for t in toks:
        if t.kind == "punct" and t.text == ")":
            depth -= 1
        if depth == 0:
            top.append(t)
        if t.kind == "punct" and t.text == "(":
            depth += 1
    words = [t.text.lower() for t in top if t.kind == "word"]
    if "select" not in words or "from" not in words or "union" in words \
            or ("group" in words and "by" in words[words.index("group"):][:2]):
        return False
    # the outermost SELECT's list: from the last top-level SELECT to its FROM
    start = max(i for i, t in enumerate(top) if t.kind == "word" and t.text.lower() == "select")
    end = next((i for i in range(start + 1, len(top))
                if top[i].kind == "word" and top[i].text.lower() == "from"), None)
    if end is None:
        return False
    for t in top[start + 1:end]:
        if t.kind == "punct" and t.text == ",":
            items.append(cur)
            cur = []
        else:
            cur.append(t)
    items.append(cur)
    return bool(items) and all(
        item and item[0].kind == "word" and item[0].text.lower() in _AGGREGATES
        and not any(t.kind == "word" and t.text.lower() == "over" for t in item)
        for item in items)


def returned(events: Sequence[Mapping[str, Any]]) -> int:
    """How many evidence calls returned a result (a refused or failed one did not)."""
    n = 0
    for event in events:
        if event.get("type") != "tool_call" or event.get("is_error") \
                or str(event.get("name") or "") not in EVIDENCE_TOOLS:
            continue
        got = _parsed(event.get("result"))
        if got is None or (isinstance(got, Mapping) and got.get("error")):
            continue
        n += 1
    return n


# ----------------------------------------------------------------------------- values

_ISO_CURRENCY_CODES = frozenset({"CAD", "USD", "EUR", "GBP", "AUD", "CHF"})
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


def _is_money_col(res: Result, col_name: str) -> bool:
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


def _profile_single_currency(res: Result, col_name: str = "") -> Optional[str]:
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


def _cell_currency(res: Result, row_idx: int, col_name: str) -> Optional[str]:
    """Infer the ISO currency of ``res.rows[row_idx][col_name]`` from an explicit column
    currency suffix (``revenue_cad``, ``Revenue (USD)``), an explicit partner column
    (``<col>_currency``), or a single generic row currency column for money-typed/money-like
    columns only (never inherited onto count/qty/duration/weight columns)."""
    clean = _unquote_col(col_name)
    named = _infer_col_currency(clean)
    if named is not None:
        return named
    if _infer_col_unit(clean) == "pct":
        return None
    row = res.rows.get(row_idx)
    if row is None:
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


@dataclass
class Value:
    number: Optional[Decimal] = None
    date: Optional[dt.date] = None
    text: Optional[str] = None
    exact: bool = True    # read as stored (a cell, a count, a sum): printed at its own scale
    money: bool = False   # a column the views type money (profile ``kind``): 2 decimals
    currency: Optional[str] = None  # ISO currency code when known (prevents CAD + USD mixing)
    unit: Optional[str] = None      # unit tag when known (e.g. "pct")
    literal: bool = False           # plain numeric literal in expression (e.g. 100)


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
    if plain is None:
        raise RefError("that cell is empty (NULL)")
    return Value(text=str(plain))


class _Parser:
    def __init__(self, text: str, found: Mapping[str, Result], today: dt.date) -> None:
        text = _quote_known_columns(text, found)
        self.toks: list[tuple[str, Any]] = []
        at = 0
        while at < len(text):
            m = _TOKEN.match(text, at)
            if m is None or m.end() == at:
                if text[at:].strip():
                    raise RefError(f"cannot read {text[at:at + 20]!r}")
                break
            at = m.end()
            kind = next(k for k in ("cell", "colref", "rid", "num", "name", "op") if m.group(k))
            self.toks.append((kind, m))
        self.i, self.found, self.today = 0, found, today

    def peek(self) -> tuple[Optional[str], Any]:
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self, op: Optional[str] = None) -> tuple[str, Any]:
        kind, m = self.peek()
        if kind is None or (op is not None and (kind != "op" or m.group("op") != op)):
            raise RefError(f"expected {op or 'more'}")
        self.i += 1
        return kind, m

    @staticmethod
    def _money(res: Result, column: str, number: Optional[Decimal] = None) -> bool:
        """Whether the host's profile says the column is money (its source column's declared
        kind, ``result_profile.roles``, or a currency-split computed fractional column whose
        significant precision is cents): never guessed from a column name."""
        try:
            stat = res.stat(column)
        except RefError:
            return False
        if stat.get("kind") == "money":
            return True
        if (number is not None and isinstance(stat.get("sum"), list)
                and number != number.to_integral_value()
                and number == number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)):
            return True
        return False

    def result(self, rid: str) -> Result:
        got = self.found.get(rid)
        if got is None:
            raise RefError(f"{rid} is not a result you got in this answer")
        return got

    def expr(self) -> Value:
        left = self.term()
        while True:
            kind, m = self.peek()
            if kind == "op" and m.group("op") in "+-":
                self.i += 1
                right = self.term()
                left = _arith(left, right, m.group("op"))
            else:
                return left

    def term(self) -> Value:
        left = self.unary()
        while True:
            kind, m = self.peek()
            if kind == "op" and m.group("op") in "*/":
                self.i += 1
                right = self.unary()
                left = _arith(left, right, m.group("op"))
            else:
                return left

    def unary(self) -> Value:
        kind, m = self.peek()
        if kind == "op" and m.group("op") == "-":
            self.i += 1
            v = self.unary()
            return _arith(Value(number=Decimal(0), literal=True), v, "-")
        if kind == "op" and m.group("op") == "+":
            self.i += 1
            return self.unary()
        return self.atom()

    def atom(self) -> Value:
        kind, m = self.take()
        if kind == "num":
            return Value(number=Decimal(m.group("num")), exact=False, literal=True)
        if kind == "op" and m.group("op") == "(":
            v = self.expr()
            self.take(")")
            return Value(number=v.number, date=v.date, text=v.text, exact=False,
                         money=v.money, currency=v.currency, unit=v.unit, literal=v.literal)
        if kind == "cell":
            res = self.result(m.group("cell").split("#", 1)[0])
            row = int(m.group("row"))
            if row not in res.rows:
                raise RefError(f"row {row} of {m.group('cell').split('#', 1)[0]} was not shown "
                               "to you (page it first)")
            ccol = m.group("ccol")
            got = _cell_value(res.rows[row][res.col(ccol)])
            if got.number is not None and not res.numeric(ccol):
                # a number held in a text column (a PO or item number): printed as stored
                return Value(text=_plain(res.rows[row][res.col(ccol)]))
            if got.number is not None:
                got = replace(
                    got,
                    money=self._money(res, ccol, got.number),
                    currency=_cell_currency(res, row, ccol),
                    unit=_infer_col_unit(ccol),
                )
            return got
        if kind == "name" and m.group("name") == "today":
            return Value(date=self.today)
        if kind == "name" and m.group("name") in FUNCS:
            return self.call(m.group("name"))
        raise RefError(f"cannot read {m.group(0).strip()!r}")

    def call(self, name: str) -> Value:
        self.take("(")
        if name == "days":
            a = self.expr()
            self.take(",")
            b = self.expr()
            self.take(")")
            if a.date is None or b.date is None:
                raise RefError("days() takes two dates (date cells or today)")
            return Value(number=Decimal((b.date - a.date).days), unit="days")
        kind, m = self.take()
        if name == "excluded":
            if kind != "rid":
                raise RefError("excluded() takes a measure's result and a parameter: "
                               "excluded(sql://<id>, <parameter>)")
            self.take(",")
            pkind, pm = self.take()
            self.take(")")
            got = next((x for x in self.result(m.group("rid")).excluded
                        if pm is not None and x.get("parameter") == pm.group(0).strip()), None)
            # the number of records the parameter leaves out (S2: excluded n)
            if got is None or not isinstance(got.get("n"), int) or isinstance(got.get("n"), bool):
                raise RefError("that result states no count for that exclusion")
            return Value(number=Decimal(got["n"]), unit="count")
        if name == "count":
            if kind != "rid":
                raise RefError("count() takes a result: count(sql://<id>)")
            self.take(")")
            res = self.result(m.group("rid"))
            if res.aggregate:
                # live 12-03: "1 open purchase orders are late" was count() of the late
                # measure's one row (value 4): the count is in a cell of that row
                raise RefError("this result is one row of aggregates, so count() of it is "
                               "always 1: cite the cell that holds the count "
                               "({{sql://<id>#row=0.<column>}})")
            rows = res.profile.get("rows")
            if not isinstance(rows, int) or isinstance(rows, bool):
                raise RefError("this result's exact row count is not known: count with a query")
            return Value(number=Decimal(rows), unit="count")
        if kind != "colref":
            raise RefError(f"{name}() takes a column: {name}(sql://<id>.<column>)")
        res = self.result(m.group("colref")[:len("sql://") + 20])
        if res.profile.get("exact") is False:
            # the profile covers only the rows the host held (its whole-result statement
            # failed): never printed as a figure of the whole result
            raise RefError("this result's column figures cover only part of it ("
                           + str(_plain(res.profile.get("note")) or "the whole could not be "
                                 "counted") + "): read the figure with a query (COUNT, SUM, "
                           "GROUP BY)")
        stat = res.stat(m.group("col"))
        currency = None
        if self.peek()[0] == "op" and self.peek()[1].group("op") == ",":
            self.i += 1
            ckind, cm = self.take()
            if ckind != "name":
                raise RefError("the currency is a code: sum(sql://<id>.total, CAD)")
            currency = cm.group("name")
        self.take(")")
        if name == "nulls" and res.profile.get("nulls_include_withheld"):
            raise RefError("this result's NULLs include cells withheld from this reader: "
                           "say the answer is partial instead of a count of empty cells")
        if name in ("distinct", "nulls"):
            got = stat.get(name)
            if not isinstance(got, int) or isinstance(got, bool):
                raise RefError(f"no {name} count for that column")
            return Value(number=Decimal(got), unit="count")
        raw = stat.get(name)
        col_name = m.group("col")
        picked_ccy: Optional[str] = None
        if name == "sum":
            if raw is None:
                raise RefError(str(_plain(stat.get("note")) or "that column is not summed"))
            if isinstance(raw, list):
                by = {str(_plain(x.get("currency"))): x.get("sum") for x in raw
                      if isinstance(x, Mapping)}
                if currency is None:
                    if len(by) != 1:
                        raise RefError("that sum is per currency (" + ", ".join(sorted(by))
                                       + "): name one, sum(sql://<id>.<column>, CAD)")
                    picked_ccy = next(iter(by.keys()))
                    raw = by[picked_ccy]
                elif currency not in by:
                    raise RefError(f"no {currency} sum in that column")
                else:
                    picked_ccy = currency
                    raw = by[currency]
            elif currency is not None:
                # Allow an explicit currency tag on a scalar sum ONLY when the column name
                # or a single-currency profile column unambiguously declares that exact currency
                # (e.g. ``sum(sql://id.change_usd, USD)`` from a USD-filtered query).
                col_ccy = _infer_col_currency(col_name)
                prof_ccy = _profile_single_currency(res, col_name)
                if col_ccy == currency or (col_ccy is None and prof_ccy == currency):
                    picked_ccy = currency
                else:
                    raise RefError("that sum is not per currency")
            else:
                picked_ccy = _infer_col_currency(col_name) or _profile_single_currency(res, col_name)
        else:
            picked_ccy = _infer_col_currency(col_name) or _profile_single_currency(res, col_name)
        if raw is None:
            raise RefError(f"no {name} for that column")
        cell = _cell_value(raw)
        if cell.number is not None:
            return replace(
                cell,
                money=self._money(res, col_name, cell.number),
                currency=picked_ccy,
                unit=_infer_col_unit(col_name),
            )
        return cell


def _is_scalar_factor(v: Value) -> bool:
    """True when ``v`` is a dimensionless scalar or count that can scale a currency figure
    (e.g. ``qty * unit_price_cad`` or ``unit_price_cad / qty``)."""
    return v.currency is None and v.unit in (None, "count")


def _arith(a: Value, b: Value, op: str) -> Value:
    if a.number is None or b.number is None:
        raise RefError("arithmetic takes numbers")
    if not a.number.is_finite() or not b.number.is_finite():
        raise RefError("arithmetic takes finite numbers")
    if op in ("+", "-"):
        # CRITICAL SAFETY GUARD: reject mixed currencies (e.g. CAD + USD) or mismatched units
        if a.currency and b.currency and a.currency != b.currency:
            raise RefError(f"cannot combine {a.currency} and {b.currency}")
        if not a.literal and not b.literal:
            if (a.currency is not None) != (b.currency is not None):
                raise RefError("cannot combine figures with different currencies or units")
            if (a.money and b.unit in ("count", "days", "pct")) or (b.money and a.unit in ("count", "days", "pct")):
                raise RefError("cannot combine money and non-money units")
            if a.unit != b.unit:
                # Allow combining explicit count() with an untyped non-money cell (e.g. row count)
                count_compat = (
                    (a.unit == "count" and b.unit is None and not b.money)
                    or (b.unit == "count" and a.unit is None and not a.money)
                )
                if not count_compat:
                    raise RefError("cannot combine figures with different units")
        n = a.number + b.number if op == "+" else a.number - b.number
        return Value(
            number=n,
            exact=False,
            money=(a.money or b.money),
            currency=a.currency or b.currency,
            unit=a.unit or b.unit,
            literal=a.literal and b.literal,
        )
    if op == "*":
        if a.currency and b.currency:
            raise RefError(f"cannot multiply {a.currency} by {b.currency}")
        n = a.number * b.number
        if a.currency and _is_scalar_factor(b):
            ccy = a.currency
        elif b.currency and _is_scalar_factor(a):
            ccy = b.currency
        else:
            ccy = None
        unit = a.unit if b.literal else (b.unit if a.literal else None)
        return Value(number=n, exact=False, currency=ccy, unit=unit, literal=a.literal and b.literal)
    if b.number == 0:
        raise RefError("division by zero")
    if a.currency and b.currency:
        if a.currency != b.currency:
            raise RefError(f"cannot divide {a.currency} by {b.currency}")
        ccy = None   # ratio of two same-currency figures (e.g. overdue / net) is dimensionless
    elif a.currency and _is_scalar_factor(b):
        ccy = a.currency
    else:
        ccy = None
    n = a.number / b.number
    unit = a.unit if b.literal else None
    return Value(number=n, exact=False, currency=ccy, unit=unit, literal=a.literal and b.literal)


def _grouped(number: Decimal) -> str:
    sign = "-" if number < 0 else ""
    text = format(abs(number), "f")
    whole, _, frac = text.partition(".")
    whole = f"{int(whole):,}"
    return sign + whole + (("." + frac) if frac else "")


def show(value: Value, places: Optional[int]) -> str:
    """A value as the answer prints it: a number with thousands separators at its own
    scale (a cell, a count, a sum) or rounded to ``places`` (computed: 2 by default when
    not whole); a date as the app writes it; text as stored."""
    if value.number is not None:
        n = value.number
        if places is not None:
            n = n.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        elif value.money:
            n = n.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)   # money: 2 decimals
        elif value.exact:
            # another stored number: clean binary float artefacts (e.g. 116.25000000000001 -> 116.25)
            # and print at most 4 decimals without trailing zeros (26.0000000000000000 -> 26)
            if n != n.to_integral_value():
                cleaned = display_numbers.display_number(n)
                if cleaned is not None and cleaned != str(n):
                    n = Decimal(cleaned)
                else:
                    n = n.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            n = n.normalize() if n != n.to_integral_value() else n.to_integral_value()
        elif not value.exact and n != n.to_integral_value():
            n = n.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        elif not value.exact:
            n = n.to_integral_value()
        return _grouped(n)
    if value.date is not None:
        return f"{value.date.day} {MONTHS[value.date.month - 1]} {value.date.year}"
    return display_numbers.display_text(str(value.text))


# A source mark: the refs of the messages, chats, meetings, files or rows a statement comes
# from, written by the session right after the statement ({{graph-mail://r.abcdefghij}},
# {{<ref>, <ref>}}, {{sql://<id>#row=3}}). The host prints nothing for it; the answer's
# evidence lists each one as the source of that statement (``ask_evidence``).
_MARK_ONE = (r"(?:(?:%s)://[A-Za-z0-9_.:/@+=!,%%~#-]{4,}?|%s#row=[0-9]{1,5})"
             % ("|".join(("graph-mail", "teams-chat", "teams-channel", "calendar-event",
                          "meeting-transcript", "sharepoint-list", "sharepoint", "original",
                          "planner-task", "mission-control", "mc", "bc", "api", "portal")), _RID))
_MARK = re.compile(rf"^\s*{_MARK_ONE}(?:\s*[,;]\s*{_MARK_ONE})*\s*$")
_MARK_ITEM = re.compile(rf"{_MARK_ONE}(?=\s*(?:[,;]|$))")


def source_mark(body: str) -> Optional[list[str]]:
    """The refs a reference body names when it is a source mark (else None)."""
    text = str(body or "").strip()
    if not _MARK.match(text):
        return None
    return [m.group(0) for m in _MARK_ITEM.finditer(text)]


def evaluate(body: str, found: Mapping[str, Result], today: dt.date) -> str:
    """One reference's text (between the braces) as the host prints it (a source mark:
    nothing)."""
    if source_mark(body) is not None:
        return ""
    expr, places = body, None
    # Markdown tables often escape the pipe inside ``{{expr \| 1}}``; accept both ``| N`` and ``\| N``.
    m = re.search(r"\\?\|\s*([0-9])\s*$", body)
    if m:
        expr, places = body[:m.start()], int(m.group(1))
    p = _Parser(expr, found, today)
    value = p.expr()
    if p.i != len(p.toks):
        raise RefError(f"cannot read {p.toks[p.i][1].group(0).strip()!r}")
    if value.text is not None and places is not None:
        raise RefError("decimal places go with a number")
    try:
        return show(value, places)
    except InvalidOperation:
        raise RefError("that figure is too large to print at those decimals") from None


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
_NUMBER = re.compile(r"(?<![\w./:#-])(?<![0-9],)-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
                     r"(?![\w/:]|\.[0-9]|,[0-9]{3})")
# a record number: letters and at least three digits in one token (PO100109, R-0098,
# OR1000153951); shorter mixes are labels (Q3, H1, B12), never checked as records
_CODE = re.compile(r"(?<![\w/.:#@-])(?=(?:[\w./#-]*?[0-9]){3})(?=[\w./#-]*[A-Za-z])[A-Za-z0-9]"
                   r"[\w./#-]*[A-Za-z0-9](?![\w/@-])")
_UNIT_NUMBER = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([A-Za-z]{1,3})$")   # 20L, 5ml, 25kg
# Unit-rate figures like "456.89/kg", "1,171.40/kg", "-999.99/kg" (must not be split by _CODE)
_RATE_NUMBER = re.compile(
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
_ATTACHED_CCY_NUM = re.compile(
    r"(?<![A-Za-z])(?:CAD|USD|EUR|GBP|AUD|CHF)"
    r"([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)(?![A-Za-z0-9])",
    re.I,
)
# Hash-prefixed document/invoice numbers ("#100009") and hyphen-joined ID lists ("#100001-100002-100003")
_HASH_NUM = re.compile(r"(?<![A-Za-z0-9])#([0-9]{3,})(?![A-Za-z0-9])")
_HYPHEN_ID_LIST = re.compile(r"(?<![A-Za-z0-9])#?([0-9]{4,}(?:-[0-9]{4,})+)(?![A-Za-z0-9])")
# Evidence-only date formats (never used by typed() so prose fractions are never misparsed):
_EV_DATE_DMY_DASH = re.compile(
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
_EV_DATE_MD_CUED = re.compile(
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
            files: Sequence[str] = (), today: Optional[dt.date] = None) -> Backing:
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
        if d not in back.numbers and abs(d) not in back.numbers:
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
        if d not in back.numbers and abs(d) not in back.numbers:
            miss(m.group(0))
    return out


# ----------------------------------------------------------------------------- render

@dataclass
class Rendered:
    text: str
    bad: list[str]       # references that did not resolve, with why
    untraced: list[str]  # typed figures no result or the person's words hold
    working: list[str] = field(default_factory=list)   # each printed figure and where it came from


def render(text: str, events: Sequence[Mapping[str, Any]], asked: Sequence[str] = (),
           files: Sequence[str] = (), today: Optional[dt.date] = None, *,
           partial: bool = False, back: Optional[Backing] = None) -> Rendered:
    """``text`` with every reference printed by the host. ``partial`` (a stream still
    being written): an unclosed reference at the end is held back, never shown half."""
    today = today or dt.datetime.now(TZ).date()
    sums: list[str] = []
    printed, bad = print_refs(text, events, today, partial=partial, working=sums)
    # typed figures are read on the text outside the references (what the host printed
    # is the results' own)
    outside = _REF.sub(" ", text)
    back = back or backing(events, asked, files, today)
    return Rendered(printed, bad, typed(outside, back), sums)


def source_of(body: str, found: Mapping[str, "Result"], events: Sequence[Mapping[str, Any]]
              ) -> str:
    """What the results a reference reads are: a document table by its document and sheet
    (``plx.read_document`` table:true), a statement result by its first statement words."""
    out = []
    for rid in dict.fromkeys(re.findall(_RID, body)):
        label = rid
        for event in events:
            if event.get("type") != "tool_call" or event.get("is_error"):
                continue
            got = _parsed(event.get("result"))
            if not isinstance(got, Mapping) or got.get("result") != rid:
                continue
            doc = got.get("document")
            if isinstance(doc, Mapping):
                args = event.get("arguments") if isinstance(event.get("arguments"), Mapping) \
                    else {}
                again = {k: v for k, v in args.items() if k in (
                    "citation", "member", "sheet", "header_row", "where")}
                label = (f"document {_plain(got.get('name')) or doc.get('citation')}, sheet "
                         f"{doc.get('sheet')} ({got.get('row_count')} rows; read again with "
                         f"plx.read_document table:true {json.dumps(again, default=str)})")
            else:
                args = event.get("arguments") if isinstance(event.get("arguments"), Mapping) \
                    else {}
                sql = " ".join(str(args.get("sql") or "").split())
                label = f"the statement {sql}" if sql else f"result {rid}"
            break
        out.append(label)
    return "; ".join(out) or "the numbers written in the expression"


_ONE_DECIMAL = re.compile(r"-?[0-9]+(?:,[0-9]{3})*\.[0-9]$")
_OVER_TWO_DECIMALS = re.compile(r"-?[0-9]+(?:,[0-9]{3})*\.[0-9]{3,}$")
_CURR_AFTER = re.compile(r"^[ \t]*(?:CAD|USD|EUR|GBP|AUD|CHF)\b")
_CURR_BEFORE = re.compile(r"(?:\$|(?:\b(?:CAD|USD|EUR|GBP|AUD|CHF))[ \t]+)$")
_UNIT_PRICE_AFTER = re.compile(
    r"^[ \t]*(?:(?:CAD|USD|EUR|GBP|AUD|CHF)[ \t]*)?"
    r"(?:"
    r"(?:/[ \t]*|per[ \t]+)"
    r"(?:1,?000|kg|g|mg|lb|lbs|oz|l|ml|litre|liter|gal|ea|each|unit|units|pc|pcs|piece|pieces|"
    r"case|cases|carton|cartons|bag|bags|box|boxes|drum|drums|pail|pails|bottle|bottles|"
    r"bar|bars|tube|tubes|jar|jars|pack|packs|pallet|pallets|roll|rolls|cap|caps|pump|pumps|"
    r"label|labels|m|cm|mm|ft|in)\b"
    r"|"
    r"[ \t]+(?:(?:1,?000|ea|each|pc|pcs|piece|pieces|unit|units|carton|cartons|bag|bags|"
    r"kg|lb|lbs|case|cases|box|boxes|drum|drums|pail|pails|bottle|bottles|bar|bars|"
    r"tube|tubes|jar|jars|pallet|pallets)\b|(?-i:M)\b)"
    r")",
    re.I,
)
_UNIT_PRICE_BEFORE = re.compile(
    r"\b(?:unit[ _-]?price|unit[ _-]?cost|price[ _-]?per|cost[ _-]?per|per[ _-]?unit|"
    r"per[ _-]?kg|per[ _-]?lb|per[ _-]?piece|per[ _-]?bottle|exchange[ _-]?rate|fx[ _-]?rate)\b",
    re.I,
)
_FX_BEFORE = re.compile(
    r"(?:\bFX\b[ \t]*:?|\b(?:CAD|USD|EUR|GBP|AUD|CHF)[ \t]*/[ \t]*(?:CAD|USD|EUR|GBP|AUD|CHF)\b"
    r"|\b1(?:\.0+)?[ \t]+(?:CAD|USD|EUR|GBP|AUD|CHF)[ \t]*=)[^.\n]{0,20}$",
    re.I,
)
_UNIT_PRICE_COL = re.compile(
    r"(?:unit_?price|unit_?cost|price_?per|cost_?per|fx_?rate|exchange_?rate)",
    re.I,
)
_UNIT_PRICE_HEADER = re.compile(
    r"(?<!\btotal )(?<!\bextended )(?<!\bext\. )"
    r"\b(?:unit[ _-]?price|unit[ _-]?cost|price|rate|fx)\b",
    re.I,
)
_TOTAL_CONTEXT_BODY = re.compile(
    r"(?:\bsum\s*\(|\btotal|balance|amount_?due|revenue|subtotal|owed|payable|receivable|spend)\b",
    re.I,
)
_TOTAL_CONTEXT_BEFORE = re.compile(
    r"\b(?:total|sum|balance|owed|due|subtotal|revenue|spend|payable|receivable|net|gross)\b[^.\n]{0,24}$",
    re.I,
)
_EXPLICIT_PRECISION = re.compile(r"\\?\|\s*[0-9]\s*$")
_TABLE_ROW_RX = re.compile(r"^[ \t]*\|.*\|[ \t]*$")


def _split_table_cells(line: str) -> list[str]:
    """Split a markdown table row into cell strings, ignoring ``|`` inside ``{{...}}`` or ``\\|``."""
    masked = _REF.sub(lambda m: m.group(0).replace("|", "\x00"), line)
    masked = masked.replace(r"\|", "\x01")
    stripped = masked.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [c.replace("\x00", "|").replace("\x01", r"\|").strip() for c in stripped.split("|")]


def _in_unit_price_table_cell(before: str) -> bool:
    """True when the current offset sits inside a markdown table column whose header names
    a unit price, unit cost, price, or FX/rate column."""
    lines = before.splitlines()
    if not lines or before.endswith("\n"):
        return False
    cur = lines[-1]
    if not cur.lstrip().startswith("|"):
        return False
    # Count unescaped table-cell separator pipes before the current offset.
    masked_cur = _REF.sub("", cur).replace(r"\|", "")
    col_idx = masked_cur.count("|") - 1
    if col_idx < 0:
        return False
    # Walk backwards to find the table's header row.
    header_idx = len(lines) - 1
    while header_idx > 0 and lines[header_idx - 1].lstrip().startswith("|"):
        header_idx -= 1
    if header_idx == len(lines) - 1:
        return False   # currently on the header row itself
    headers = _split_table_cells(lines[header_idx])
    if col_idx >= len(headers):
        return False
    h = headers[col_idx]
    if re.search(r"\b(?:total|extended|ext\.?)\s+price\b", h, re.I):
        return False
    return bool(_UNIT_PRICE_HEADER.search(h))


def _is_unit_price_context(body: str, before: str, after: str) -> bool:
    """True when a rendered currency figure is a unit price or FX rate that legitimately
    needs 3-4 decimal places (never rounded to 2 decimals)."""
    if body and _UNIT_PRICE_COL.search(body):
        return True
    if _UNIT_PRICE_AFTER.match(after):
        return True
    tail = before[-64:] if len(before) > 64 else before
    if _UNIT_PRICE_BEFORE.search(tail[-48:]) or _FX_BEFORE.search(tail):
        return True
    if _in_unit_price_table_cell(before):
        return True
    return False


def _pad_currency_cents(shown: str, body: str, before: str, after: str) -> str:
    """Format a currency-adjacent rendered amount to two decimal places:
    - pads 1-decimal amounts (e.g. '1,160,132.1' beside 'CAD' or '$') to '1,160,132.10';
    - rounds 3-4 decimal money totals (e.g. 'CA$67,898.7677' -> 'CA$67,898.77') unless
      the reference explicitly asked for ``| N``, sits in a unit-price / FX-rate context,
      or is a sub-dollar (< 1) figure without an explicit sum/total signal."""
    if _EXPLICIT_PRECISION.search(body):
        return shown
    if not (_CURR_AFTER.match(after) or _CURR_BEFORE.search(before)):
        return shown
    if _ONE_DECIMAL.fullmatch(shown):
        return shown + "0"
    if _OVER_TWO_DECIMALS.fullmatch(shown) and not _is_unit_price_context(body, before, after):
        try:
            val = Decimal(shown.replace(",", ""))
            if abs(val) < Decimal(1) and not (
                _TOTAL_CONTEXT_BODY.search(body)
                or _TOTAL_CONTEXT_BEFORE.search(before[-48:])
            ):
                return shown
            rounded = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            return _grouped(rounded)
        except InvalidOperation:
            return shown
    return shown


_OVERPRECISE_MONEY = re.compile(
    r"(?P<prefix>(?:CA|US|C|U)?\$[ \t]*|(?:CAD|USD|EUR|GBP|AUD|CHF)[ \t]+)?"
    r"(?P<num>-?[0-9]{1,3}(?:,[0-9]{3})*\.[0-9]{3,}|-?[0-9]+\.[0-9]{3,})"
    r"(?P<suffix>[ \t]*(?:CAD|USD|EUR|GBP|AUD|CHF)\b)?"
)
_ISO_CURRENCIES = re.compile(r"\b(CAD|USD|EUR|GBP|AUD|CHF)\b|(CA|US|C)\$")
_BARE_DOLLAR = re.compile(
    r"(?<![A-Za-z])\$([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?![ \t]*(?:CAD|USD|EUR|GBP|AUD|CHF)\b)"
)
_DOLLAR_CURR_PREFIX = re.compile(r"(?:\b(?:CAD|USD|EUR|GBP|AUD|CHF)[ \t]+-?)$")
_BOLD_STANDALONE_HEADING = re.compile(r"^[ \t]*\*\*[^*\n]{1,120}\*\*[ \t]*$")


def _named_currencies(text: str) -> set[str]:
    found: set[str] = set()
    for m in _ISO_CURRENCIES.finditer(text):
        code = m.group(1) or m.group(2)
        if code in ("CA", "C"):
            found.add("CAD")
        elif code == "US":
            found.add("USD")
        elif code:
            found.add(code)
    return found


def overprecise_currency_amounts(text: str) -> list[str]:
    """Return non-unit-price currency amounts printed with 3+ decimal places (e.g.
    ``CA$67,898.7677`` or ``12,345.6789 CAD``), ignoring fenced blocks, inline code,
    sub-dollar unit figures without a total context, table unit-price/rate columns, and
    unit-price/FX-rate contexts (``/kg``, ``ea``, ``per 1,000``, ``FX:``, ``1 USD = ...``)."""
    plain = _SKIP_BLOCKS.sub(" ", str(text or ""))
    out: list[str] = []
    for m in _OVERPRECISE_MONEY.finditer(plain):
        if not m.group("prefix") and not m.group("suffix"):
            continue
        before = plain[:m.start()]
        after = plain[m.end():]
        if _is_unit_price_context("", before, after):
            continue
        try:
            val = Decimal(m.group("num").replace(",", ""))
        except InvalidOperation:
            continue
        if abs(val) < Decimal(1) and not _TOTAL_CONTEXT_BEFORE.search(before[-48:]):
            continue
        tok = m.group(0).strip()
        if tok not in out:
            out.append(tok)
    return out


def _section_heading_level(line: str) -> Optional[int]:
    lvl = _heading_level(line)
    if lvl is not None:
        return lvl
    if _BOLD_STANDALONE_HEADING.match(line):
        inner = line.strip().strip("*").strip()
        if inner and inner[-1] not in ".!?":
            return 7
    return None


def mixed_currency_bare_dollars(text: str) -> list[str]:
    """When an answer mixes 2+ currencies (e.g. CAD and USD), return bare ambiguous ``$``
    amounts that lack a currency code (e.g. ``$12,500.00`` instead of ``CA$12,500.00``,
    ``CAD $12,500.00``, ``$12,500.00 CAD``, or ``US$12,500.00``). Skips fenced blocks,
    inline code, sentences naming a single unambiguous currency, lines/tables under a
    single-currency section heading (e.g. ``### CAD Receivables``), and markdown tables
    whose header declares a currency column or explicit currency code on the column."""
    raw = str(text or "")
    plain = _SKIP_BLOCKS.sub(" ", raw)
    if len(_named_currencies(plain)) < 2:
        return []
    # Track single-currency section headings and filter unambiguous table cells/rows.
    kept_lines: list[str] = []
    lines = plain.splitlines()
    section_curr: Optional[str] = None
    section_lvl: Optional[int] = None
    i = 0
    while i < len(lines):
        ln = lines[i]
        lvl = _section_heading_level(ln)
        if lvl is not None:
            h_currs = _named_currencies(ln)
            if len(h_currs) == 1:
                section_curr = next(iter(h_currs))
                section_lvl = lvl
            elif section_lvl is not None and lvl <= section_lvl:
                section_curr = None
                section_lvl = None
            kept_lines.append(ln)
            i += 1
            continue
        if _TABLE_ROW_RX.match(ln):
            header = ln
            header_cells = _split_table_cells(header)
            has_curr_col = bool(re.search(r"\b(?:curr(?:ency)?|ccy)\b", header, re.I))
            curr_cols = {idx for idx, h in enumerate(header_cells) if _named_currencies(h)}
            j = i
            while j < len(lines) and _TABLE_ROW_RX.match(lines[j]):
                if section_curr is None and not has_curr_col:
                    if j == i or not curr_cols:
                        kept_lines.append(lines[j])
                    else:
                        row_cells = _split_table_cells(lines[j])
                        ambig = [c for idx, c in enumerate(row_cells) if idx not in curr_cols]
                        if ambig:
                            kept_lines.append("| " + " | ".join(ambig) + " |")
                j += 1
            i = j
            continue
        if section_curr is None:
            kept_lines.append(ln)
        i += 1
    body = "\n".join(kept_lines)
    out: list[str] = []
    for a, b in sentence_spans(body):
        sent = body[a:b]
        # Skip sentences that name exactly one currency code (e.g. "All CAD balances: $500.00").
        sent_currs = _named_currencies(sent)
        if len(sent_currs) == 1:
            continue
        for m in _BARE_DOLLAR.finditer(sent):
            if _DOLLAR_CURR_PREFIX.search(sent[:m.start()]):
                continue
            tok = m.group(0)
            if tok not in out:
                out.append(tok)
    return out


def print_refs(text: str, events: Sequence[Mapping[str, Any]],
               today: Optional[dt.date] = None, *, partial: bool = False,
               results_only: bool = False,
               found: Optional[Mapping[str, "Result"]] = None,
               working: Optional[list[str]] = None) -> tuple[str, list[str]]:
    """(``text`` with every reference printed from the session's results, the references
    that did not resolve with why): the one renderer of every session given the Ask's
    prompt (the Ask, autopilot drafts, jobs and the assistant, made documents).
    ``results_only``: only references to a result (``sql://``) are printed; any other
    double-brace text is left as written (a template's ``{{po_number}}`` field).
    ``working`` (a list the caller keeps): each printed reference as "expression = value,
    from <what the result is>", so a figure the host computed can be checked by hand
    (``source_of``), once per distinct expression."""
    today = today or dt.datetime.now(TZ).date()
    found = results(events) if found is None else found   # ``found``: read once by the caller
    if partial:
        text = _OPEN_TAIL.sub("", text)
    bad: list[str] = []
    pieces: list[str] = []
    for n, part in enumerate(_FENCE.split(text)):
        if n % 2:   # a fenced block (a chart's spec): left as written
            pieces.append(part)
            continue
        last = 0
        for m in _REF.finditer(part):
            if results_only and not re.search(r"(?:sql|doc)://", m.group(1)):
                continue
            pieces.append(display_numbers.display_text(part[last:m.start()]))
            last = m.end()
            if source_mark(m.group(1)) is not None:
                # nothing printed, and no space left before the punctuation that follows
                if pieces and part[m.end():m.end() + 1] in (".", ",", ";", ":", ")", "!", "?", "",
                                                            " ", "\t", "\n"):
                    pieces[-1] = pieces[-1].rstrip(" \t")
                continue
            try:
                shown = evaluate(m.group(1), found, today)
                shown = _pad_currency_cents(shown, m.group(1), part[:m.start()], part[m.end():])
                pieces.append(shown)
                if working is not None:
                    line = f"{' '.join(m.group(1).split())} = {shown}, from " \
                           + source_of(m.group(1), found, events)
                    if line not in working:
                        working.append(line)
            except RefError as exc:
                bad.append(f"{{{{{m.group(1).strip()}}}}}: {exc}")
                pieces.append("[?]")
        pieces.append(display_numbers.display_text(part[last:]))
    return "".join(pieces), bad


def sanitize_unresolved_markers(text: str) -> str:
    """Replace any lingering literal ``[?]`` placeholders before final user delivery so
    raw ``[?]`` tokens never leak into rendered markdown tables or prose (table cells
    become ``—``, prose ``[?]`` becomes ``(not available)``). Fenced code blocks stay
    untouched."""
    raw = str(text or "")
    if "[?]" not in raw:
        return raw
    out_parts: list[str] = []
    for idx, chunk in enumerate(_FENCE.split(raw)):
        if idx % 2 == 1:
            out_parts.append(chunk)
            continue
        lines = []
        for line in chunk.splitlines(keepends=True):
            if "[?]" not in line:
                lines.append(line)
            elif line.lstrip().startswith("|"):
                lines.append(line.replace("[?]", "\u2014"))
            else:
                lines.append(line.replace("[?]", "(not available)"))
        out_parts.append("".join(lines))
    return "".join(out_parts)


def repair_message(rendered: Rendered) -> Optional[str]:
    """The one message that sends an answer back for repair (None: nothing to repair)."""
    if not rendered.bad and not rendered.untraced:
        return None
    lines = ["Your answer cannot be shown as written:"]
    if rendered.bad:
        lines.append("These references do not resolve:")
        lines += [f"- {b}" for b in rendered.bad]
    if rendered.untraced:
        lines.append("These figures, dates or record numbers are typed, and no result you "
                     "got (nor the person's own words) holds them exactly: "
                     + ", ".join(rendered.untraced) + ".")
    lines.append("Write the whole answer again as a standalone reply, as if answering the "
                 "question for the first time: never frame it as a revision, update, or diff, "
                 "and never narrate checks, search passes, cursors, filtering steps, or reading "
                 "mechanics. Give every count, total, share or difference "
                 "as a reference to the result it comes from ({{count(sql://<id>)}}, "
                 "{{sum(sql://<id>.<column>, CAD)}}, {{a / b * 100 | 1}}, "
                 "{{sql://<id>#row=N.<column>}}); run plx.sql first if no result holds it. "
                 "Quote a figure from a message or document exactly as it is written there. "
                 "Leave out what you cannot back.")
    return "\n".join(lines)


def patches(text: str, rendered: Rendered, events: Sequence[Mapping[str, Any]]
            ) -> list[Patch]:
    """The sentences of ``text`` (the answer as the session wrote it) that hold a reference
    that does not resolve or a typed figure no result holds, one span per sentence with
    every reason for it."""
    today = dt.datetime.now(TZ).date()
    found = results(events)
    reasons: dict[tuple[int, int], list[str]] = {}
    for n, part in enumerate(_FENCE.split(text)):
        if n % 2:
            continue
        base = text.find(part) if part else 0
        for m in _REF.finditer(part):
            try:
                evaluate(m.group(1), found, today)
            except RefError as exc:
                at = _sentence_with(text, m.group(0), max(base, 0))
                if at:
                    reasons.setdefault(at, []).append(
                        f"the reference {{{{{m.group(1).strip()}}}}} does not resolve: {exc}")
    outside = _REF.sub(" ", text)
    for fig in rendered.untraced:
        at = _sentence_with(text, fig)
        if at is None:
            at = _sentence_with(outside, fig)
        if at:
            reasons.setdefault(at, []).append(
                f"{fig} is typed and no result you got holds it exactly")
    return [Patch(a, b, text[a:b], "; ".join(r)) for (a, b), r in sorted(reasons.items())]


def unplaced(text: str, rendered: Rendered, patched: Sequence[Patch]) -> int:
    """How many of the rendering's problems no patch carries (a sentence not found)."""
    return max(0, len(rendered.bad) + len(rendered.untraced)
               - sum(p.why.count("; ") + 1 for p in patched))


UNTRACED = "Not traced to a record:"



# ----------------------------------------------------------------------------- tools

REF_REFUSED = "unresolved_reference"


def _printed_args(value: Any, found: Mapping[str, "Result"], bad: list[str]) -> Any:
    if isinstance(value, str):
        if "{{" not in value:
            return value
        text, wrong = print_refs(value, (), results_only=True, found=found)
        bad += wrong
        return text
    if isinstance(value, list):
        return [_printed_args(v, found, bad) for v in value]
    if isinstance(value, Mapping):
        return {k: _printed_args(v, found, bad) for k, v in value.items()}
    return value


def rendering(tool: Any) -> Any:
    """``tool`` (a session's ``LocalTool``: a write, a document, a proposal) with the
    references in its arguments printed from what the session's reads returned before the
    call is made (A2a): the file or change holds the host's figures, never ``{{...}}``. A
    reference that does not resolve refuses the call with each one named and why (no file
    or change with a hole); the tool itself is never called then."""
    from operating.agent_session import LocalTool

    def call(arguments: dict[str, Any], seen: Sequence[Mapping[str, Any]] = ()) -> Any:
        bad: list[str] = []
        printed = _printed_args(arguments, results(seen), bad)   # the results read once
        if bad:
            return {"ok": False, "error": REF_REFUSED, "references": bad,
                    "message": "these references do not resolve: write each from a result "
                               "of this session (run plx.sql first) and call again"}
        return tool.call(printed)
    return LocalTool(spec=tool.spec, call=call, sees_results=True)
