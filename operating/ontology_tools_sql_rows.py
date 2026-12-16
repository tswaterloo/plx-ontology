"""plx.sql's rows as the model is shown them and the host's store of every result
(split from ``ontology_tools_sql``, re-exported there): the cell form the contract types,
the shown rows within the client's window, and the result store that paging and the
answer's references read (Ask plan A1)."""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import re
import threading
from collections import OrderedDict
from decimal import Decimal
from typing import Any, Mapping, Optional, Sequence

from operating import display_numbers
from operating import result_profile
from operating.pg import business_views as bv

# 12-04 (owner: no limits on what the Ask can see): 40,000 / 1,000 rows / 20,000 a cell were
# sized to the client's old 50,000-character result; it now shows 400,000
# (``mcp_server_evidence.CLIENT_SHOWN_CHARS``), sent twice in the envelope (text and
# structured) inside ASK_RESULT_BYTES
# 12-14 (owner: Ask as fast as Claude; context by reference, never by truncation): every turn
# re-reads the whole session, so a 340,000-byte page re-read on 50 turns was most of a file
# run's input (10.4M cached tokens on the 12-14 dashboard). The page in the session is now
# this size; the result stays whole under its id (``{"page": id, "offset": n}``, ``{"over":
# id}`` queries it further, the shell reads all of it with no session cost), and its scope
# and profile say what it holds. Nothing of a result is dropped.
MAX_BYTES = 48_000
# no row count of its own bounds a page: MAX_BYTES does (its smallest rows come to about
# 8,500); SHOWN_ROWS is above that, kept as the one name a test sets to page a small result
SHOWN_ROWS = 10_000
# one cell's text shown in a result's page (the contract's untrusted_text length): a longer
# cell is shown by its first CELL_PAGE characters, says ``chars`` (its whole length), and the
# rest is read in pieces with {"page": id, "offset": row, "column": n, "from": char}. Nothing
# of a cell is dropped: the store holds it whole.
CELL_PAGE = 150_000
RESULTS_KEPT = 512
RESULTS_BYTES = 48_000_000   # rows held in MEMORY across a host's results (the rest of a big result is on disk)


class _Results:
    """The results answered lately: id -> the rows the host holds (every fetched row), what
    paging and the answer's references read. Bounded by count and by the rows' size
    (RESULTS_BYTES, the host process's memory): the oldest go first, and a page of one no
    longer held is refused with the reason (``SqlTool._page``)."""

    def __init__(self, most: int = RESULTS_KEPT, size: int = 0) -> None:
        self.most, self._lock, self._got = most, threading.Lock(), OrderedDict()
        self.size = size or RESULTS_BYTES
        self._sizes: dict[str, int] = {}

    def put(self, rid: str, entry: dict[str, Any]) -> None:
        rows = entry.get("rows")
        # a result's rows past ``HELD_ROWS`` are on disk (``result_rows``): only the part in
        # memory counts against the host's memory
        grew = rows.memory_bytes() if hasattr(rows, "memory_bytes") \
            else len(json.dumps(rows or [], default=str))
        dropped = []
        with self._lock:
            self._got[rid] = entry
            self._got.move_to_end(rid)
            self._sizes[rid] = grew
            while len(self._got) > 1 and (len(self._got) > self.most
                                          or sum(self._sizes.values()) > self.size):
                old, gone = self._got.popitem(last=False)
                self._sizes.pop(old, None)
                dropped.append(gone)
        for gone in dropped:   # a dropped result's file goes with it
            close = getattr(gone.get("rows"), "close", None)
            if close is not None:
                close()

    def get(self, rid: str) -> dict[str, Any] | None:
        with self._lock:
            return self._got.get(rid)


RESULTS = _Results()


def _actor_key(actor: Any) -> str:
    return json.dumps([getattr(actor, "tenant", None),
                       sorted(getattr(actor, "principals", ()) or ())], default=str)


# A cell the contract types bare (``cells`` items, ontology_tool_contracts.json): a
# number, an ISO date or time, or one whitespace-free code (currency, status, document
# number, handle). Anything else (names, descriptions, notes) leaves as an envelope.
CELL_PATTERN = (  # guard-ok: the contract's cell grammar (what stays bare at the firewall), not a meaning
    r"-?[0-9]{1,30}(?:\.[0-9]{1,30})?"
    r"|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}"
    r"(?:\.[0-9]{1,9})?)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?)?"
    r"|[A-Za-z0-9][A-Za-z0-9_.:/@+=!,#%?&~-]{0,255}")
_CODE = re.compile(f"(?:{CELL_PATTERN})")


def _cell(value: Any) -> tuple[Any, bool]:
    """A result cell as the tools state it (number as Decimal text, date ISO, source text
    in an ``untrusted_text`` envelope; a code-like word bare) and whether it was cut."""
    if value is None or isinstance(value, bool):
        return value, False
    if isinstance(value, (int, Decimal)):
        return format(Decimal(value), "f"), False
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value), False
        fixed = format(Decimal(repr(value)), "f")
        return (display_numbers.display_number(fixed) or fixed), False
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat(), False
    if isinstance(value, (list, tuple)):
        got = [_cell(v) for v in value]
        if not any(c for _, c in got) and cell_chars(value) <= CELL_PAGE:
            return [g for g, _ in got], False
        # an array too long to show whole is shown as its JSON text, read on in pieces
        return _piece(cell_text(value), 0)
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    if _CODE.fullmatch(text):
        return text, False
    return _piece(text, 0)


def cell_text(value: Any) -> str:
    """The text of a cell that is read in pieces (an array: its JSON; else the text)."""
    if isinstance(value, (list, tuple)):
        return json.dumps([cell_text(v) if isinstance(v, (list, tuple)) else
                           (v if isinstance(v, str) else _plain(v)) for v in value],
                          ensure_ascii=False, default=str)
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _plain(value: Any) -> Any:
    if isinstance(value, (Decimal, int)) and not isinstance(value, bool):
        return format(Decimal(value), "f")
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        fixed = format(Decimal(repr(value)), "f")
        return display_numbers.display_number(fixed) or fixed
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def cell_chars(value: Any) -> int:
    return len(cell_text(value))


def _piece(text: str, start: int) -> tuple[Any, bool]:
    """The envelope of ``text`` from character ``start`` for CELL_PAGE characters; ``chars``
    (the whole length) and ``truncated`` when more follows or came before."""
    part = text[start:start + CELL_PAGE]
    env: dict[str, Any] = {"untrusted_text": part}
    cut = start > 0 or start + len(part) < len(text)
    if cut:
        env["truncated"] = True
        env["chars"] = len(text)
        if start:
            env["from"] = start
    return env, cut


def _shown(result: str, cols: Sequence[str], rows: Sequence[Sequence[Any]], start: int,
           profile: Optional[Mapping[str, Any]] = None
           ) -> tuple[list[dict[str, Any]], bool, int]:
    """The rows from ``start`` as the model is shown them (each cited by its row number in
    the whole result), until MAX_BYTES less what the profile takes (the client shows one
    result whole only up to ``CLIENT_SHOWN_CHARS``); whether the budget cut them, and how
    many cells were cut."""
    budget = max(MAX_BYTES // 5, MAX_BYTES - len(json.dumps(profile or {}, default=str)))
    shown: list[dict[str, Any]] = []
    size, cut_cells, truncated = 0, 0, False
    # the catalog's list column (``bv.SYSTEMS_COL``: "bc,portal", stored as one text so
    # a filter is a LIKE) is shown as the list it is: 'bc,portal' read as one value was
    # said "only in BC" (HARD20 h09, 11-23)
    lists = {i for i, c in enumerate(cols) if c == bv.SYSTEMS_COL}
    for n, raw in enumerate(rows[start:], start):
        # cells line up with ``columns``: under one contract-typed key (``cells``)
        # numbers, dates and codes stay bare at the output boundary; keyed by the
        # query's own column names every cell would leave as an envelope.
        cells: list[Any] = []
        for i, value in enumerate(raw):
            if i in lists and isinstance(value, str):
                value = [part.strip() for part in value.split(",") if part.strip()]
            cell, cut = _cell(value)
            cut_cells += cut
            cells.append(cell)
        entry = {"cite": f"{result}#row={n}", "cells": cells}
        grew = len(json.dumps(entry, default=str))
        if not shown and grew > budget:
            # a first row wider than the whole budget (several long texts) is shown
            # with its texts cut shorter, never dropped
            entry = _narrowed(entry, budget)
            grew, truncated = len(json.dumps(entry, default=str)), True
        size += grew
        if size > budget or len(shown) >= SHOWN_ROWS:
            truncated = True
            break
        shown.append(entry)
    return shown, truncated, cut_cells


def cut_row(entry: dict[str, Any], keep: int) -> dict[str, Any]:
    """``entry`` (one row's cite and cells) with every text cell, in arrays too, cut to
    ``keep`` characters (said ``truncated``; ``chars`` is its whole length, and the rest is
    read with {"page": id, "offset": row, "column": n, "from": char})."""
    def cut(value: Any) -> Any:
        if isinstance(value, list):
            return [cut(v) for v in value]
        if isinstance(value, dict) and isinstance(value.get("untrusted_text"), str) \
                and len(value["untrusted_text"]) > keep:
            return {**value, "untrusted_text": value["untrusted_text"][:keep],
                    "truncated": True, "chars": value.get("chars", len(value["untrusted_text"]))}
        return value
    return {**entry, "cells": [cut(c) for c in entry["cells"]]}


def _narrowed(entry: dict[str, Any], most: int) -> dict[str, Any]:
    """``entry`` with every text cell cut to one length (``cut_row``) so the row's JSON
    takes at most ``most`` bytes."""
    keep = CELL_PAGE
    while keep > 0:
        got = cut_row(entry, keep)
        if len(json.dumps(got, default=str)) <= most:
            return got
        keep //= 2
    return cut_row(entry, 0)


_ROW_CITE_RE = re.compile(r"#row=(\d+)$")


EMPTY_KEY = "empty_cells"


def _is_empty(cell: Any) -> bool:
    """A cell with nothing in it: NULL, or the empty string (bare, or as the text envelope
    of a source text)."""
    if cell is None or cell == "":
        return True
    return isinstance(cell, Mapping) and cell.get("untrusted_text") == "" \
        and not cell.get("truncated")


def _withheld_columns(out: Mapping[str, Any]) -> tuple[bool, set[str]]:
    """(whether the reader's door withheld cells of this result, the view column names its
    ``withheld`` map names). A withheld cell reads NULL, like an empty one."""
    prof = out.get("profile") if isinstance(out.get("profile"), Mapping) else {}
    held = out.get("withheld") if isinstance(out.get("withheld"), Mapping) else {}
    names = {str(c) for cols in held.values() if isinstance(cols, Mapping) for c in cols}
    return bool(held or out.get("partial") or prof.get("nulls_include_withheld")), names


def empties_line(out: Mapping[str, Any]) -> str | None:
    """One exact line on which of the returned columns hold empty cells (NULL or the empty
    string), counted over the rows ``out`` carries and no others: ``empty: requested_date
    125/142, purchaser 120/142``. A result that is a page or sample of a bigger set says
    the counts cover the returned rows only. None when nothing is to be said, or when the
    rows are not columns of cells. Pure counting: no column is read for what it means.

    A cell the reader may not read is NULL too, and is never called empty: a column the
    result's ``withheld`` map names (exact name) is left out, and where cells were withheld
    a NULL in any other column may be one of them (an alias is never matched by guess), so
    those counts are said to possibly include withheld cells. Only what the result already
    tells the model (``withheld``, ``profile.nulls_include_withheld``) is repeated."""
    cols, rows = out.get("columns"), out.get("rows")
    if not isinstance(cols, list) or not isinstance(rows, list) or not rows:
        return None
    nulls, blanks = [0] * len(cols), [0] * len(cols)
    for row in rows:
        cells = row.get("cells") if isinstance(row, Mapping) else None
        if not isinstance(cells, list) or len(cells) != len(cols):
            return None
        for i, cell in enumerate(cells):
            if cell is None:
                nulls[i] += 1
            elif _is_empty(cell):
                blanks[i] += 1
    n = len(rows)
    withheld, hidden = _withheld_columns(out)
    named, maybe = [], []
    for c, nu, bl in zip(cols, nulls, blanks):
        if not isinstance(c, str) or c in hidden:
            continue
        if not withheld:
            if nu + bl:
                named.append(f"{c} {nu + bl}/{n}")
            continue
        if bl:
            named.append(f"{c} {bl}/{n}")
        if nu:
            maybe.append(f"{c} {nu}/{n}")
    if not named and not maybe:
        return None
    prof = out.get("profile") if isinstance(out.get("profile"), Mapping) else {}
    whole = out.get("total_rows") if isinstance(out.get("total_rows"), int) else prof.get("rows")
    partial = bool(out.get("truncated")) or (isinstance(whole, int) and whole > n)
    head = (f"empty (counted over the {n} rows returned"
            + (f", not the {whole} of the whole result" if isinstance(whole, int) and whole > n
               else ", not the whole result") + ")") if partial else "empty"
    parts = []
    if named:
        parts.append(f"{head}: " + ", ".join(named))
    if maybe:
        parts.append(f"{head.replace('empty', 'NULL', 1) if not named else 'NULL'} (may include "
                     "cells withheld from the reader, see withheld): " + ", ".join(maybe))
    return "; ".join(parts)


def with_empties(out: Mapping[str, Any]) -> dict[str, Any]:
    """``out`` with its ``empty_cells`` line recomputed from the rows it now carries (and
    none when there is nothing empty). For the model's reading only: the rows, their cites
    and what is kept of the result are unchanged."""
    got = {k: v for k, v in out.items() if k != EMPTY_KEY}
    line = empties_line(got)
    if line:
        got[EMPTY_KEY] = line
    return got


def fit_sql_rows(
    out: Mapping[str, Any],
    fits: Any,
) -> dict[str, Any] | None:
    """``_fit_sql_rows`` with each candidate carrying its ``empty_cells`` line, counted over
    the rows it carries and measured with it."""
    got = _fit_sql_rows(out, lambda cand: fits(with_empties(cand)))
    return None if got is None else with_empties(got)


def _fit_sql_rows(
    out: Mapping[str, Any],
    fits: Any,
) -> dict[str, Any] | None:
    """Binary-search ``out['rows']`` down to ``k`` rows so ``fits(candidate)`` returns True.

    Keeps the full result intact in ``RESULTS`` (marking ``complete = False`` when trimmed)
    and updates ``shown_rows``, ``row_count``, ``total_rows``, ``rows_found``, ``truncated``,
    ``profile``, ``continue.next.offset``, and ``note`` so pagination continues cleanly from
    row ``start_offset + k``. Returns a fitted copy, or ``None`` if trimming ``rows`` cannot
    bring the payload within budget.
    """
    if fits(out):
        return dict(out)
    orig_rows = out.get("rows")
    if not isinstance(orig_rows, list) or not orig_rows:
        return None
    result_id = str(out.get("result") or "")
    rid = result_id.split("//", 1)[-1] if "//" in result_id else ""
    kept = RESULTS.get(rid) if rid else None

    start_offset = 0
    cont_in = out.get("continue")
    if isinstance(cont_in, Mapping) and isinstance(cont_in.get("from"), int):
        start_offset = int(cont_in["from"])
    elif isinstance(orig_rows[0], Mapping):
        m = _ROW_CITE_RE.search(str(orig_rows[0].get("cite") or ""))
        if m:
            start_offset = int(m.group(1))

    held_total = (
        len(kept["rows"])
        if kept is not None and kept.get("rows") is not None
        else (start_offset + len(orig_rows))
    )
    prof_in = out.get("profile") if isinstance(out.get("profile"), Mapping) else None
    found_val: Any = out.get("total_rows")
    if not isinstance(found_val, int):
        found_val = out.get("rows_found")
    if not isinstance(found_val, int) and prof_in is not None:
        found_val = prof_in.get("rows")
    if not isinstance(found_val, int):
        found_val = held_total
    found = max(int(found_val), held_total)

    def _build(
        rows_slice: list[Any],
        *,
        drop_meanings: bool = False,
        narrowed_cell: bool = False,
    ) -> dict[str, Any]:
        k = len(rows_slice)
        rows_were_trimmed = k < len(orig_rows) or narrowed_cell
        cand: dict[str, Any] = dict(out)
        if drop_meanings:
            cand.pop("meanings", None)
        if not rows_were_trimmed:
            # All original rows fit cleanly after dropping non-essential meanings: preserve
            # original truncated/pagination/complete state without a false truncation warning.
            return cand
        nxt = start_offset + k
        cand["rows"] = rows_slice
        cand["row_count"] = k
        cand["shown_rows"] = k
        cand["total_rows"] = found
        cand["rows_found"] = found
        cand["truncated"] = True
        if k == 0:
            # Never emit a self-looping continue cursor pointing back at start_offset.
            cand.pop("continue", None)
            if prof_in is not None:
                prof = dict(prof_in)
                prof["shown"] = 0
                if result_id and start_offset < held_total:
                    prof["page"] = (
                        f"row {start_offset} could not fit with response metadata: narrow the query "
                        f"or read individual cells with "
                        f'{{"page": "{result_id}", "offset": {start_offset}, "column": 0, "from": 0}}'
                    )
                else:
                    prof.pop("page", None)
                cand["profile"] = prof
            if "card" not in cand and "chain" not in cand:
                cell_hint = (
                    f' read individual cells with {{"page": "{result_id}", '
                    f'"offset": {start_offset}, "column": 0, "from": 0}} or'
                    if result_id and start_offset < held_total else ""
                )
                cand["note"] = (
                    f"WARNING: TRUNCATED RESULT — 0 of {found} rows could fit within the "
                    f"response size limit;{cell_hint} narrow your WHERE / SELECT / LIMIT."
                )
            return cand

        if prof_in is not None:
            prof = dict(prof_in)
            prof["shown"] = k
            if result_id and nxt < held_total:
                prof["page"] = (
                    f"rows {nxt} to {held_total - 1} are held: read them "
                    f'with {{"page": "{result_id}", "offset": {nxt}}}'
                )
            cand["profile"] = prof
        if result_id and nxt < held_total:
            cont: dict[str, Any] = {
                "shown": k,
                "rows_found": found,
                "next": {"page": result_id, "offset": nxt},
            }
            if start_offset:
                cont["from"] = start_offset
            cand["continue"] = cont
        if "card" not in cand and "chain" not in cand:
            omitted = found - k
            omitted_str = f" ({omitted} rows omitted)" if omitted > 0 else ""
            cand["note"] = (
                f"WARNING: TRUNCATED RESULT — only the first {k} of {found} rows "
                f"are shown{omitted_str}. Do NOT present this list or ranking as complete "
                f"without paging (profile.page) or narrowing your WHERE / ORDER BY / LIMIT; "
                f"the profile's counts and sums cover the whole result."
            )
        return cand

    def _search_rows(drop_meanings: bool) -> dict[str, Any] | None:
        max_k = len(orig_rows) if drop_meanings else len(orig_rows) - 1
        if max_k >= 1 and fits(_build(orig_rows[:1], drop_meanings=drop_meanings)):
            lo, hi, best = 1, max_k, 1
            while lo <= hi:
                mid = (lo + hi) // 2
                if fits(_build(orig_rows[:mid], drop_meanings=drop_meanings)):
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            return _build(orig_rows[:best], drop_meanings=drop_meanings)
        return None

    def _search_narrowed(drop_meanings: bool) -> dict[str, Any] | None:
        first = orig_rows[0]
        if isinstance(first, dict) and isinstance(first.get("cells"), list):
            for keep in (4000, 1000, 250, 64, 0):
                cand = _build([cut_row(first, keep)], drop_meanings=drop_meanings, narrowed_cell=True)
                if fits(cand):
                    return cand
        return None

    has_meanings = "meanings" in out
    # Priority order: (1) >=1 full rows with meanings, (2) up to all rows without meanings,
    # (3) narrowed row 0 (with then without meanings), (4) 0 rows (without self-loop cursor).
    fitted = _search_rows(drop_meanings=False)
    if fitted is None and has_meanings:
        fitted = _search_rows(drop_meanings=True)
    if fitted is None:
        fitted = _search_narrowed(drop_meanings=False)
    if fitted is None and has_meanings:
        fitted = _search_narrowed(drop_meanings=True)
    if fitted is None:
        empty_cand = _build([], drop_meanings=False)
        if fits(empty_cand):
            fitted = empty_cand
        elif has_meanings:
            empty_no_m = _build([], drop_meanings=True)
            if fits(empty_no_m):
                fitted = empty_no_m
    if fitted is not None and kept is not None and fitted.get("truncated"):
        kept["complete"] = False
    return fitted


def _why(exc: Exception) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def _profiled(pg: Any, sql: str, cols: list[str], rows: list[tuple], stopped: bool,
              cats: list[str], found: list[Any], max_rows: int) -> dict[str, Any]:
    """The whole result's profile: from the rows when they are all held, else from one
    aggregate statement (in a savepoint: its failure leaves the read intact and is said
    in the profile, with the counts of the rows held)."""
    if not stopped and len(rows) <= max_rows:
        return result_profile.from_rows(cols, rows, cats, found)
    agg, group = result_profile.aggregate_sql(sql, cols, cats, found)
    try:
        with pg.transaction():
            got = pg.execute(agg).fetchall()
        return result_profile.from_aggregate(cols, cats, found, got, group)
    except Exception as exc:  # noqa: BLE001 - said in the profile, never a silent part
        logging.getLogger("operating.ontology_tools_sql").warning(
            "plx.sql profile of a cut result failed: %s", _why(exc))
        held = result_profile.from_rows(cols, rows[:max_rows], cats, found)
        return {**held, "rows": None, "exact": False, "rows_held": len(rows[:max_rows]),
                "note": ("the exact count of this result could not be taken ("
                         f"{_why(exc)}); the counts below cover only the "
                         f"first {len(rows[:max_rows])} rows: count with a query")}
