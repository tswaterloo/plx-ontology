"""One structured model of what a made document holds, read by every way of showing it: the
house-style Excel workbook (``xlsx_house``) and the report page in the app
(``GET /api/instruct/files/{id}/report``). It is built once from what ``plx.make_document``
was given, so the workbook and the page never disagree.

The model (JSON-safe)::

    {"version": 1, "title", "subtitle", "as_of",
     "figures":  [{"label", "value", "type", "currency", "note"}],
     "notes":    [{"text", "heading": bool}],
     "sections": [{"name", "title", "note", "columns": [Column], "rows": [[cell]],
                   "totals": {column index: "decimal"}, "totals_note", "source"}],
     "charts":   [the drawn charts, ``models.AskChart`` dicts],
     "sources":  [{"item", "records", "as_of", "measure", "statement"}]}

A Column is ``{"name", "type", "currency"}``; ``type`` is one of ``TYPES``. Where a column's
type comes from:

* a table read from a statement (``tables``): the database's own types, from the result's
  profile (a column it sums is a number, one it dates a date; ``kind: money`` a money
  column the business views declare) and the cell's JSON type, never its text;
* a structured sheet with ``columns``: the type its writer declared;
* text alone (a Markdown table, or a structured sheet with bare ``headers``): the cell's
  own typed form as the tool states it (``doc_render.cell_value``: plain and $-signed
  amounts, ISO dates) and, for totals, the older header rules of ``doc_render``
  (``_is_summable_money_header``). That path is kept for drafts written before columns
  could be typed; a typed column never goes through it.

A cell is ``None`` (blank), a string (text, an id, an ISO date, or a number as its exact
decimal text: money is never a float) or ``{"text", "url"}`` for a link to an original
(http or https only). Nothing is cut: every row given is in the model (the caller's file
limits are checked before, by ``instruct_files.make``).
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from operating import figure_sums

TYPES = ("text", "id", "integer", "number", "money", "percent", "date", "link")
NUMERIC = frozenset({"integer", "number", "money", "percent"})
VERSION = 1
_ISO_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ][0-9:.]+(?:Z|[+-]\d{2}:?\d{2})?)?$")
_CURRENCY_CODE = re.compile(r"^[A-Z]{3}$")
_URL = re.compile(r"^https?://[^\s\"<>]+$", re.I)
_AMOUNT_TEXT = re.compile(r"^\(?-?\s*(?:[$€£]|[A-Z]{3}\s)?\s*-?[\d,]*\.?\d+\)?$")


# ------------------------------------------------------------------------------ cells

def decimal_text(value: Any) -> Optional[str]:
    """``value`` as exact decimal text ("2775.00"), or None when it is no number. JSON
    numbers, Decimals and amount text a writer typed into a declared number column
    ("2,775.00", "$1,200", "(45.10)", "USD 12.5") read; anything else does not."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, Decimal)):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return repr(value) if value != int(value) or abs(value) >= 1e16 else str(int(value))
    text = str(value).strip()
    if not text or not _AMOUNT_TEXT.match(text):
        return None
    neg = text.startswith("(") and text.endswith(")")
    core = re.sub(r"[^\d.\-]", "", text)
    try:
        d = Decimal(core)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    return str(-d if neg else d)


def iso_day(value: Any) -> Optional[str]:
    """``value`` as an ISO day ("2025-07-16"), or None. A date, a datetime, or text in
    ISO form (the tool's stated form for dates, with or without its time)."""
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if not isinstance(value, str):
        return None
    m = _ISO_DAY.match(value.strip())
    if not m:
        return None
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def text_of(value: Any) -> str:
    """A cell's words: a whole float without its ".0", booleans as Yes/No."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float) and value == int(value) and abs(value) < 1e16:
        return str(int(value))
    return str(value)


def typed_cell(value: Any, ctype: str) -> Any:
    """One cell as the model holds it for a column of ``ctype``. A value its column's
    type cannot read stays as its own text (shown as written, never dropped or zeroed)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if ctype == "link":
        if isinstance(value, Mapping):
            text, url = text_of(value.get("text")).strip(), str(value.get("url") or "").strip()
        else:
            text = url = text_of(value).strip()
        if url and _URL.match(url):
            return {"text": text or url, "url": url}
        return text or None
    if ctype == "percent":
        # written as percentage points (12.5 or "12.5%" is 12.5 %); held as the fraction
        raw = value.strip().rstrip("%").strip() if isinstance(value, str) else value
        d = decimal_text(raw)
        return str(Decimal(d) / 100) if d is not None else text_of(value)
    if ctype in NUMERIC:
        d = decimal_text(value)
        return d if d is not None else text_of(value)
    if ctype == "date":
        return iso_day(value) or text_of(value)
    return text_of(value)


def is_number_cell(cell: Any) -> bool:
    return isinstance(cell, str) and decimal_text(cell) == cell


def column(name: Any, ctype: Any = "text", currency: Any = None) -> dict[str, Any]:
    ctype = ctype if ctype in TYPES else "text"
    out: dict[str, Any] = {"name": text_of(name).strip(), "type": ctype}
    cur = str(currency or "").strip().upper()
    if ctype == "money" and _CURRENCY_CODE.match(cur):
        out["currency"] = cur
    return out


# ------------------------------------------------------------------------------ totals

def _money_totals(columns: Sequence[Mapping[str, Any]], rows: Sequence[Sequence[Any]],
                  wanted: Iterable[int], currency_col: Mapping[int, int]
                  ) -> tuple[dict[int, str], list[str]]:
    """Exact sums of the ``wanted`` columns over ``rows``; a money column in more than one
    currency (its own or its row's currency column) is not summed and says why."""
    sums: dict[int, str] = {}
    why: list[str] = []
    if sum(1 for r in rows if any(v is not None for v in r)) < 2:
        return sums, why   # a total of one row repeats it
    for c in wanted:
        col = columns[c]
        amounts: list[tuple[Decimal, str, None]] = []
        if c in currency_col:
            for r in rows:
                cur = r[currency_col[c]] if currency_col[c] < len(r) else None
                if c < len(r) and r[c] is not None:
                    cell = r[c]
                    if is_number_cell(cell):   # a cell that is no number adds nothing to a part
                        amounts.append((Decimal(cell), str(cur or "").strip().upper(), None))
        split = figure_sums.split(amounts)
        stated = {cur for cur, _ in split if cur}
        if figure_sums.refusal(split) is not None:   # the one rule: never one total over several currencies
            parts = " + ".join(f"{total:,.2f} {cur or '(no currency stated)'}"
                               for (cur, _), total in sorted(
                                   split.items(), key=lambda kv: (kv[0][0] is None, kv[0][0] or "")))
            name = str(col["name"])
            why.append(f"{name[:1].upper()}{name[1:]} is not totalled: its rows are in more than one "
                       f"currency; by currency: {parts}.")
            continue
        total = Decimal(0)
        n = 0
        for r in rows:
            cell = r[c] if c < len(r) else None
            if is_number_cell(cell):
                total += Decimal(cell)
                n += 1
        if n:
            sums[c] = str(total)
        if len(stated) == 1 and "currency" not in col:
            col["currency"] = next(iter(stated))   # type: ignore[index]
    return sums, why


# ------------------------------------------------------------------------------ sections

def section_from_declared(sheet: Mapping[str, Any], clean: Callable[[str], str]
                          ) -> dict[str, Any]:
    """A structured sheet whose writer typed its columns (``columns``)."""
    cols_in = [c for c in sheet.get("columns") or () if isinstance(c, Mapping)]
    columns = [column(clean(text_of(c.get("name"))), c.get("type"), c.get("currency"))
               for c in cols_in]
    for c, raw in zip(columns, cols_in):
        if raw.get("total") is not None:
            c["total"] = bool(raw.get("total"))
    by_name = {c["name"]: i for i, c in enumerate(columns)}
    currency_col: dict[int, int] = {}
    for i, raw in enumerate(cols_in):
        ref = clean(text_of(raw.get("currency_column")))
        if columns[i]["type"] == "money" and ref in by_name:
            currency_col[i] = by_name[ref]
    rows = []
    for r in sheet.get("rows") or ():
        if not isinstance(r, (list, tuple)):
            continue
        cells = [typed_cell(_clean_cell(v, clean), columns[i]["type"] if i < len(columns)
                            else "text") for i, v in enumerate(list(r)[:len(columns) or None])]
        rows.append(cells + [None] * (len(columns) - len(cells)))
    wanted = [i for i, c in enumerate(columns)
              if c.get("total") is True or (c.get("total") is None and c["type"] == "money")]
    sums, why = _money_totals(columns, rows, wanted, currency_col)
    return {"name": clean(text_of(sheet.get("name"))), "title": clean(text_of(sheet.get("title"))),
            "note": clean(text_of(sheet.get("subtitle") or sheet.get("note"))),
            "columns": columns, "rows": rows, "totals": {str(k): v for k, v in sums.items()},
            "totals_note": " ".join(why)}


def _clean_cell(value: Any, clean: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, Mapping):
        return {k: (clean(v) if isinstance(v, str) else v) for k, v in value.items()}
    return value


def section_from_text(name: str, title: str, note: str, header: Sequence[Any],
                      body: Sequence[Sequence[Any]], *, totals: bool) -> dict[str, Any]:
    """A table known only as cells (a Markdown table, or a sheet with bare ``headers``):
    each column typed from the cells' own typed forms (``doc_render.cell_value``: the
    tool's stated forms for amounts and dates) and totalled by the older header rules."""
    from operating import doc_render as dr
    width = max([len(header)] + [len(r) for r in body]) if (header or body) else 0
    names = [text_of(h).strip() for h in header] + [""] * (width - len(header))
    columns: list[dict[str, Any]] = []
    money_sign: set[int] = set()
    for c in range(width):
        kinds: set[str] = set()
        for r in body:
            v = r[c] if c < len(r) else None
            if v is None or (isinstance(v, str) and not v.strip()):
                continue
            if isinstance(v, bool):
                kinds.add("s")
            elif isinstance(v, (int, float, Decimal)):
                kinds.add("n")
            else:
                k, _, fmt = dr.cell_value(dr.plain(str(v)))
                kinds.add("money" if fmt == "money" else "pct" if fmt == "pct" else k)
                if fmt == "money":
                    money_sign.add(c)
        if kinds and kinds <= {"n", "money"}:
            ctype = "money" if (c in money_sign or dr._is_money_header(names[c])) else "number"
        elif kinds == {"pct"}:
            ctype = "percent"
        elif kinds == {"d"}:
            ctype = "date"
        else:
            ctype = "text"
        col = column(names[c], ctype)
        if c in money_sign:
            col["symbol"] = "$"
        columns.append(col)
    rows: list[list[Any]] = []
    for r in body:
        cells: list[Any] = []
        for c in range(width):
            v = r[c] if c < len(r) else None
            if isinstance(v, str):
                v = dr.plain(v).strip()
            ctype = columns[c]["type"]
            if ctype == "percent" and isinstance(v, str):
                k, val, fmt = dr.cell_value(v)
                cells.append(str(val) if fmt == "pct" else typed_cell(v, "text"))
            elif ctype in NUMERIC and isinstance(v, str):
                k, val, _ = dr.cell_value(v)
                cells.append(str(val) if k == "n" else typed_cell(v, "text"))
            else:
                cells.append(typed_cell(v, ctype))
        rows.append(cells)
    sums: dict[int, str] = {}
    why: list[str] = []
    if totals and len(rows) >= 2 and not _has_total_row(rows):
        currency_cols = [c for c, n in enumerate(names) if dr._is_currency_header(n)]
        mixed = False
        for cc in currency_cols:
            seen = {str(r[cc] or "").strip().upper() for r in rows if any(x is not None for x in r)}
            if "" in seen or len(seen) > 1:
                mixed = True
                why.append("Not totalled: the rows are in more than one currency, or one "
                           "states none.")
                break
            if len(seen) == 1:
                for col in columns:
                    if col["type"] == "money" and "symbol" not in col:
                        col["currency"] = next(iter(seen))
        if not mixed:
            wanted = [c for c, col in enumerate(columns) if col["type"] in ("money", "number")
                      and dr._is_summable_money_header(names[c])]
            sums, more = _money_totals(columns, rows, wanted, {})
            why += more
    return {"name": name, "title": title, "note": note, "columns": columns, "rows": rows,
            "totals": {str(k): v for k, v in sums.items()}, "totals_note": " ".join(why)}


def _has_total_row(rows: Sequence[Sequence[Any]]) -> bool:
    from operating.doc_render import _TOTAL_ROW_LABELS
    last = rows[-1] if rows else []
    first = next((text_of(c).strip().lower() for c in last if c is not None and
                  not is_number_cell(c)), "")
    return any(lbl in first for lbl in _TOTAL_ROW_LABELS)


def section_from_statement(table: Mapping[str, Any]) -> dict[str, Any]:
    """A table read from a statement: its columns typed by the database (the result's
    profile and the cells' JSON types), money totalled per single currency."""
    names = [text_of(c) for c in table.get("columns") or ()]
    rows_in = [list(r) for r in table.get("rows") or ()]
    profile = {str(e.get("column")): e for e in (table.get("profile") or {}).get("columns") or ()
               if isinstance(e, Mapping)}
    columns: list[dict[str, Any]] = []
    for c, name in enumerate(names):
        entry = profile.get(name) or {}
        values = [r[c] for r in rows_in if c < len(r) and r[c] not in (None, "")]
        if entry.get("kind") == "money":
            ctype = "money"
        elif "sum" in entry:   # the database summed it: a number column
            ctype = "integer" if all(isinstance(v, int) or (decimal_text(v) or ".").find(".") < 0
                                     for v in values) else "number"
        elif "min" in entry and values and all(iso_day(v) for v in values):
            ctype = "date"
        elif values and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                            for v in values):
            ctype = "integer" if all(isinstance(v, int) or float(v) == int(v) for v in values) \
                else "number"
        else:
            ctype = "text"
        columns.append(column(name, ctype))
    rows = [[typed_cell(r[c] if c < len(r) else None, columns[c]["type"])
             for c in range(len(names))] for r in rows_in]
    currency_col: dict[int, int] = {}
    for c, col in enumerate(columns):
        if col["type"] == "money":
            mate = next((j for j, n in enumerate(names) if n.lower() in (
                f"{col['name'].lower()}_currency", f"{col['name'].lower()} currency")), None)
            if mate is None:
                cur_cols = [j for j, n in enumerate(names) if n.lower() in ("currency",
                                                                            "currency_code")]
                mate = cur_cols[0] if len(cur_cols) == 1 else None
            if mate is not None:
                currency_col[c] = mate
    wanted = [c for c, col in enumerate(columns) if col["type"] == "money"]
    sums, why = _money_totals(columns, rows, wanted, currency_col)
    return {"name": "", "title": text_of(table.get("title")), "note": "", "columns": columns,
            "rows": rows, "totals": {str(k): v for k, v in sums.items()},
            "totals_note": " ".join(why)}


# ------------------------------------------------------------------------------ the model

def _figure(raw: Mapping[str, Any], clean: Callable[[str], str]) -> Optional[dict[str, Any]]:
    label = clean(text_of(raw.get("label"))).strip()
    if not label:
        return None
    ftype = raw.get("type") if raw.get("type") in TYPES else None
    value = raw.get("value")
    if ftype is None:
        ftype = "number" if isinstance(value, (int, float, Decimal)) and \
            not isinstance(value, bool) else "text"
    out = {"label": label, "type": ftype,
           "value": typed_cell(_clean_cell(value, clean), ftype)}
    cur = str(raw.get("currency") or "").strip().upper()
    if ftype == "money" and _CURRENCY_CODE.match(cur):
        out["currency"] = cur
    note = clean(text_of(raw.get("note"))).strip()
    if note:
        out["note"] = note
    if isinstance(raw.get("of"), Mapping):   # where its writer says the file's tables hold it
        out["of"] = {k: clean(text_of(v)) for k, v in raw["of"].items()
                     if k in ("table", "column", "how")}
    return out


def build(*, title: str = "", content_sections: Sequence[Mapping[str, Any]] = (),
          notes: Sequence[Mapping[str, Any]] = (), sheets: Sequence[Mapping[str, Any]] = (),
          figures: Sequence[Mapping[str, Any]] = (), charts: Sequence[Mapping[str, Any]] = (),
          sources: Sequence[Mapping[str, Any]] = (), subtitle: str = "",
          summary: Sequence[Any] = (), next_steps: Sequence[Any] = (),
          clean: Callable[[str], str] = lambda s: s) -> dict[str, Any]:
    """The model from already-split parts (``instruct_files`` does the splitting of its
    Markdown and tables): ``content_sections`` and ``sheets`` in order, then ``charts``."""
    sections: list[dict[str, Any]] = []
    for sec in content_sections:
        sections.append(dict(sec))
    for sh in sheets:
        if not isinstance(sh, Mapping):
            continue
        if sh.get("columns"):
            sections.append(section_from_declared(sh, clean))
        else:
            header = [clean(text_of(h)) for h in sh.get("headers") or ()]
            body = [[_clean_cell(v, clean) for v in r] for r in sh.get("rows") or ()
                    if isinstance(r, (list, tuple))]
            sections.append(section_from_text(
                clean(text_of(sh.get("name"))), clean(text_of(sh.get("title"))),
                clean(text_of(sh.get("subtitle"))), header, body,
                totals=bool(sh.get("totals", True))))
    sections = [_masked_section(reading_order(sec)) for sec in sections]
    as_of = max((str(s.get("as_of"))[:10] for s in sources if s.get("as_of")),  # guard-ok: ISO date prefix YYYY-MM-DD
                default=None)
    figs = [f for f in (_figure(x, clean) for x in figures if isinstance(x, Mapping)) if f]
    for f in figs:
        f["value"] = masked_cell(f.get("value"))
        f["basis"] = basis_of(f, sections)
    return {"version": VERSION, "title": clean(title).strip(), "subtitle": clean(subtitle).strip(),
            "as_of": as_of,
            "figures": figs,
            "notes": [dict(n) for n in notes if n.get("text")],
            # the writer's own lines: what the document finds (at most 3, the first its
            # message) and what to do next; never made up here
            "summary": [t for t in (clean(text_of(x)).strip() for x in summary) if t][:3],
            "next_steps": [t for t in (clean(text_of(x)).strip() for x in next_steps) if t],
            "sections": sections, "charts": [dict(c) for c in charts],
            "sources": [dict(s) for s in sources]}


def shown(cell: Any, col: Mapping[str, Any]) -> str:
    """A cell as a reader sees it (the report page and the widths of the workbook's
    columns use the same words): money and numbers grouped, dates as 16 Jul 2025."""
    if cell is None:
        return ""
    if isinstance(cell, Mapping):
        return text_of(cell.get("text"))
    ctype = col.get("type")
    if ctype in NUMERIC and is_number_cell(cell):
        d = Decimal(cell)
        if ctype == "percent":
            return f"{d * 100:.1f}%"
        if ctype == "integer" or (ctype == "number" and d == d.to_integral_value()):
            return f"{d:,.0f}"
        if ctype == "money":   # to the cent, or to its own places up to 4 (a unit cost)
            own = -d.normalize().as_tuple().exponent  # type: ignore[operator]
            return f"{d:,.{min(max(own, 2), 4)}f}"
        places = min(max(-d.normalize().as_tuple().exponent, 0), 4)  # type: ignore[operator]
        return f"{d:,.{places}f}"
    if ctype == "date":
        day = iso_day(cell)
        if day:
            y, m, dd = (int(x) for x in day.split("-"))
            return f"{dd} {dt.date(y, m, dd).strftime('%b')} {y}"
    return text_of(cell)


LONG_TEXT = 60   # a column whose cells average more words than this reads as notes


def reading_order(section: Mapping[str, Any]) -> dict[str, Any]:
    """The section with its long free-text columns (notes, comments) moved after the short
    ones, in their order: the figures a reader scans stay together at the left and a long
    note never sits between them. Rows and totals move with their columns; nothing is
    dropped."""
    cols = list(section.get("columns") or ())
    rows = [list(r) for r in section.get("rows") or ()]

    def long(c: int) -> bool:
        if cols[c].get("type") not in ("text", "link"):
            return False
        texts = [shown(r[c], cols[c]) for r in rows if c < len(r) and r[c] is not None]
        return bool(texts) and sum(len(t) for t in texts) / len(texts) > LONG_TEXT
    order = [c for c in range(len(cols)) if not long(c)] + [c for c in range(len(cols)) if long(c)]
    if order == list(range(len(cols))):
        return dict(section)
    where = {old: new for new, old in enumerate(order)}
    return {**section, "columns": [cols[c] for c in order],
            "rows": [[r[c] if c < len(r) else None for c in order] for r in rows],
            "totals": {str(where[int(k)]): v for k, v in (section.get("totals") or {}).items()}}


def masked_cell(cell: Any) -> Any:
    """A cell as a made file may hold it: the text form of EVERY cell (a number too: a card
    number typed as a number) through ``mask_served``; a cell it changes is held as the
    masked words, never the number."""
    from operating.card_text import mask_served
    if cell is None:
        return None
    if isinstance(cell, Mapping):
        return {k: (mask_served(v) if isinstance(v, str) else v) for k, v in cell.items()}
    text = text_of(cell)
    masked = mask_served(text)
    if masked != text:
        return masked
    return cell


def _masked_section(sec: Mapping[str, Any]) -> dict[str, Any]:
    """The section with every cell and total masked (``masked_cell``); a total over a
    column a mask turned into words is dropped and the file says why."""
    cols = list(sec.get("columns") or ())
    rows = [[masked_cell(c) for c in r] for r in sec.get("rows") or ()]
    totals, why = {}, [str(sec.get("totals_note") or "")]
    for k, v in (sec.get("totals") or {}).items():
        c = int(k)
        hit = any(c < len(r) and r[c] is not None and not is_number_cell(r[c])
                  and is_number_cell(sr[c] if c < len(sr) else None)
                  for r, sr in zip(rows, sec.get("rows") or ()))
        if hit:
            why.append(f"{cols[c].get('name') if c < len(cols) else 'A column'} is not "
                       "totalled: a cell in it is masked.")
        else:
            totals[k] = v
    return {**sec, "rows": rows, "totals": totals, "totals_note": " ".join(w for w in why if w)}


def basis_of(fig: Mapping[str, Any], sections: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Where a key figure stands in the file's own tables, when its writer said where
    (``of``: {table, column, how}: sum, count, smallest or largest) and the table computes
    to the stated value to its last decimal, in the column's currency: then the figure is
    checked. A value that only happens to equal some column is never taken as its source
    (19 batches is not the sum of a gravity column); no ``of``, a missing table or column,
    or a different value: None, and the file shows it as the answer states it."""
    of = fig.get("of") if isinstance(fig.get("of"), Mapping) else None
    value = fig.get("value")
    if not of or fig.get("type") not in NUMERIC or not is_number_cell(value):
        return None
    how = str(of.get("how") or "").lower()
    want = Decimal(value)
    exp = want.as_tuple().exponent
    q = Decimal(1).scaleb(exp if isinstance(exp, int) and exp < 0 else 0)
    table = str(of.get("table") or "").strip().lower()
    sec = next((x for x in sections if table and table in (
        str(x.get("name") or "").strip().lower(), str(x.get("title") or "").strip().lower())),
        None)
    if sec is None:
        return None
    name = str(sec.get("title") or sec.get("name"))
    rows = list(sec.get("rows") or ())
    if how == "count":
        return f"rows of {name}" if Decimal(len(rows)).quantize(q) == want.quantize(q) else None
    cols = list(sec.get("columns") or ())
    c = next((i for i, col in enumerate(cols)
              if str(col.get("name") or "").strip().lower() == str(of.get("column") or "")
              .strip().lower()), None)
    if c is None or cols[c].get("type") not in NUMERIC:
        return None
    if fig.get("currency") and cols[c].get("currency") and fig["currency"] != cols[c]["currency"]:
        return None
    nums = [Decimal(r[c]) for r in rows if c < len(r) and is_number_cell(r[c])]
    got = {"sum": sum(nums, Decimal(0)) if nums else None, "smallest": min(nums, default=None),
           "largest": max(nums, default=None)}.get(how)
    if got is None or got.quantize(q) != want.quantize(q):
        return None
    return f"{how} of {cols[c].get('name')} in {name}"
