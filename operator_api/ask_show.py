"""Tables and record cards the host prints in an Ask answer from query results, never
transcribed by the model (``{{table(sql://<id>; col, col)}}``, ``{{record(sql://<id>[key=v])}}``;
the grammar is ``ask_refs``').

A block is kept twice: structurally in the answer payload (``AnswerPayload.blocks``: kind,
result, columns, rows or the record's summary, rows shown and the result's total, notes) and as
markdown at its place in the answer's text, so the app, which renders markdown tables, shows it
as it is. Every cell is printed whole and as stored through ``escape_cell`` (``ask_refs.inert``):
nothing a record holds can become markup, a link, a code fence, a table cell boundary, a
block's mark or a reference; no later pass over the answer touches it (the answer's own words
are polished before the host's values go in: ``ask_refs.print_refs``).

- A table prints every row of the result. When the session was shown them all they are the
  rows held; when that
  cannot be done (a document's table, another reader, a failed or too slow read) the rows held
  are printed and the caption says how many of how many. What the person should know of the
  rows (read again, their order, cells withheld or cut by the read) is said under the table.
- A record card is the record page's own summary (``record_summary.summary``: the record's
  governed view, read through the reader's door with person scoping), read once per handle.
- Both read as the reader the Ask read as, or not at all (``reader_refusal``): the Ask's reads
  run on the MCP host under ``agent_ask.ticket_claims(session)``, these on the API under
  ``backend.doors.get(reader)``; they must be the same signed-in employee, and never a view-as
  session (whose API door is the viewed person's view-as door, not the claims the host holds).

A table's header is its columns' names as words (``presentation.field_label``:
``avg_days_wk`` reads "Avg days wk"; a name the query already gave in words stays as
written); its cells are the values exactly.

Each block starts with a caption line beginning ``HOST_MARK`` (host words only: counts and
the record's kind, never a cell) and may end with a line beginning ``NOTE_MARK`` (host words).
A table that is the whole result, every row as the answer read it, has no caption line: the
reader is told nothing they need not know; it is known by its rule row (``|:--|``, the
host's only, ``ask_refs.HOST_RULE_CELL``), its caption read again from its rows.
``placeholders`` replaces each block in an earlier answer by its caption in brackets, so the
conversation fed back to the model (and the thread state read from it) holds the model's
own words and a mark of each block, never host-printed cell text presented as the
assistant's."""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import replace
from typing import Any, Mapping, Optional, Sequence

from . import ask_refs
from .ask_refs import BlockRef, RefError, Result
from .presentation import field_label

LOG = logging.getLogger("operator_api.ask")

# the marks of a block (``ask_refs``: a printed value never carries one)
HOST_MARK = ask_refs.HOST_MARK
NOTE_MARK = ask_refs.NOTE_MARK
# the time a table's rows are read again in: past it the rows held
# are printed and the caption says the rest could not be read again here
READ_AGAIN_SECONDS = 60.0

# one markdown table cell: one line, no cell boundary, nothing active (``ask_refs.inert``)
escape_cell = ask_refs.inert


# a column name that is a code (``avg_days_wk``, ``vendorName``) rather than words
_CODE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def md_table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """A markdown table of ``header`` and ``rows``, every cell escaped, with the host's own
    rule row (``ask_refs.HOST_RULE``)."""
    head = "| " + " | ".join(escape_cell(h) for h in header) + " |"
    rule = "|" + "|".join(ask_refs.HOST_RULE_CELL for _ in header) + "|"
    return "\n".join([head, rule, *("| " + " | ".join(escape_cell(c) for c in r) + " |"
                                    for r in rows)])


def label(column: str) -> str:
    """A table column's header: a name that is a code as words, the way a record page
    labels a field (``presentation.field_label``: ``booked_days_4w`` is "Booked days 4w",
    ``po_number`` "PO number"); a name the query gave in words ("Share of currency %")
    as written."""
    if _CODE_NAME.fullmatch(column) is None:
        return column
    return field_label(column)


def regions(text: str) -> list[tuple[Optional[str], str]]:
    """``text`` (an answer as the person saw it) in order as (caption, the block's lines) for
    each host-printed block (its ``HOST_MARK`` caption, or a whole result's table known by
    its rule row, its caption read from its rows; the table and its ``NOTE_MARK`` note) and
    (None, the lines) for the words between them: the one reading of where the host's
    blocks are (``placeholders``, ``simple_ask.told_stated``)."""
    if HOST_MARK not in text and ask_refs.HOST_RULE_CELL not in text:
        return [(None, text)]
    lines = text.split("\n")
    out: list[tuple[Optional[str], str]] = []
    words: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        captioned = line.strip().startswith(HOST_MARK)
        whole = not captioned and line.lstrip().startswith("|") and i + 1 < len(lines) \
            and ask_refs.HOST_RULE.fullmatch(lines[i + 1].strip()) is not None
        if captioned or whole:
            j = i + 1 if captioned else i
            while captioned and j < len(lines) and not lines[j].strip():
                j += 1
            k = j
            while k < len(lines) and lines[k].lstrip().startswith("|"):
                k += 1
            if whole:   # the caption it would have had (``Blocks.whole``)
                line = f"{HOST_MARK} " + Blocks.whole(k - j - 2)
            if k > j:
                # the host's note under the table is part of the block
                n = k
                while n < len(lines) and not lines[n].strip():
                    n += 1
                if n < len(lines) and lines[n].strip().startswith(NOTE_MARK):
                    k = n + 1
                if words:
                    out.append((None, "\n".join(words)))
                    words = []
                out.append((line.strip().rstrip("."), "\n".join(lines[i:k])))
                i = k
                continue
        words.append(line)
        i += 1
    if words:
        out.append((None, "\n".join(words)))
    return out


def placeholders(text: str) -> str:
    """``text`` (an earlier answer as the person saw it) with each host-printed block
    (``regions``) as ``[<caption>]``: the answer's text wherever it is given to a model again
    (the conversation, memory, a thread's title)."""
    return "\n".join(part if caption is None else f"[{caption}]"
                     for caption, part in regions(text))


def reader_refusal(backend: Any, reader: Any, session: Any) -> Optional[str]:
    """None when ``reader`` (whose door the API reads through) is the employee the Ask's
    session read as (``ticket_claims(session)``); else why the host reads nothing for it."""
    if backend is None or reader is None:
        return "there is no reader to read it as here"
    own = getattr(reader, "session", None)
    if getattr(own, "view_as", False) or getattr(session, "view_as", False):
        return "the answer is viewed as someone else"
    from .agent_ask import ReaderRefused, ticket_claims
    try:
        same = ticket_claims(own) == ticket_claims(session)
    except ReaderRefused as exc:   # not a signed-in employee's session: nothing is read
        return f"the reader is not a signed-in employee ({exc})"
    return None if same else "the reader is not the one the answer read as"


_NULL = "\x00plx-null\x00"   # Postgres text holds no NUL: never a value of a cell


def _kept_nulls(got: Any) -> Any:
    """A ``plx.sql`` result with every NULL cell (and every boolean) as text ``doc_tables``
    keeps (it reads NULL as ""), so the rows read again say empty as the held ones do."""
    if not isinstance(got, dict) or not isinstance(got.get("rows"), list):
        return got
    def cell(c: Any) -> Any:
        if c is None:
            return {"untrusted_text": _NULL}
        if isinstance(c, bool):
            return {"untrusted_text": "Yes" if c else "No"}
        return c
    return {**got, "rows": [{**r, "cells": [cell(c) for c in r.get("cells") or ()]}
                            if isinstance(r, dict) else r for r in got["rows"]]}


def markdown(block: Mapping[str, Any]) -> str:
    """A block as printed in the answer, from its payload (``AnswerBlock``, as made here or as
    kept with the answer): the live printer's and a kept answer's re-render's one markdown
    (``ask_rerender``). A table's caption is said above it unless the table is the whole
    result as the answer read it (``Blocks.whole``: nothing to tell the reader, and
    ``regions`` reads that caption again from its rows); its notes under it. A record card:
    its caption, its facts and, when it has lines, each line."""
    caption = str(block.get("caption") or "")
    rows = list(block.get("rows") or ())
    if block.get("kind") == "record":
        card = block.get("record") or {}
        md = f"{HOST_MARK} {caption}.\n\n" + md_table(list(block.get("columns") or ()), rows)
        lines = list(card.get("lines") or ())
        if lines:
            n = len(lines)
            md += (f"\n\n{HOST_MARK} its {n} line{'' if n == 1 else 's'}.\n\n"
                   + md_table(list(card.get("line_columns") or ()),
                              [[c or "" for c in line.get("cells") or ()] for line in lines]))
        return md
    said = caption != Blocks.whole(len(rows))
    md = (f"{HOST_MARK} {caption}.\n\n" if said else "") + md_table(
        list(block.get("columns") or ()), rows)
    notes = list(block.get("notes") or ())
    if notes:
        md += f"\n\n{NOTE_MARK} " + escape_cell("; ".join(notes)) + "."
    return md


class Blocks:
    """The block printer of one answer's final render (``ask_refs.render(blocks=...)``):
    each block printed once (the same table or card asked twice is read once)."""

    def __init__(self, *, backend: Any = None, reader: Any = None, session: Any = None) -> None:
        self.backend, self.reader, self.session = backend, reader, session
        self._done: dict[tuple, Any] = {}
        self._cards: dict[str, Any] = {}

    def refusal(self) -> Optional[str]:
        return reader_refusal(self.backend, self.reader, self.session)

    def printed(self) -> dict[tuple, dict[str, Any]]:
        """Each block reference's key (``BlockRef.key``) and the payload it printed; a
        block that could not be printed is not listed."""
        return {k: v[1] for k, v in self._done.items() if isinstance(v, tuple)}

    def render(self, blk: BlockRef) -> tuple[str, dict[str, Any]]:
        """(the block's markdown, its payload); a block that cannot be printed raises
        ``RefError`` (listed under the answer)."""
        if blk.key not in self._done:
            try:
                self._done[blk.key] = self._table(blk) if blk.kind == "table" \
                    else self._record(blk)
            except RefError as exc:
                self._done[blk.key] = exc
        got = self._done[blk.key]
        if isinstance(got, RefError):
            raise got
        return got

    # ------------------------------------------------------------------ tables

    def _reread(self, res: Result
                ) -> tuple[Optional[tuple[Result, list[list[Any]], str, int]], str]:
        """((the result with what this read withheld, every row of its statement read again
        as the reader, its order, how many cells the read cut), "") or (None, why not).
        Never fewer rows than all of them."""
        if not res.sql:
            return None, "it is no statement that can be read again"
        why = self.refusal()
        if why:
            return None, why
        from . import doc_tables
        from .insights import read_sql
        withheld: set[str] = set()
        partial = [False]
        until = time.monotonic() + READ_AGAIN_SECONDS

        def read(sql: str) -> Any:
            left = until - time.monotonic()
            if left <= 0:
                raise TimeoutError("past the time a table is read again in")
            got = read_sql(self.backend, self.reader, sql, seconds=left, ahead=True)
            held = got.get("withheld") if isinstance(got, dict) else None
            if isinstance(held, dict):
                withheld.update(str(c).casefold() for cols in held.values()
                                if isinstance(cols, dict) for c in cols)
            partial[0] = partial[0] or bool(isinstance(got, dict) and got.get("partial"))
            return _kept_nulls(got)
        slow = (f"reading them again took longer than {READ_AGAIN_SECONDS:.0f} seconds")
        try:
            got = doc_tables.read_all(read, res.sql)
        except TimeoutError:   # the time left ran out before a read
            LOG.warning(json.dumps({"ask_table_reread": "TimeoutError"}))
            return None, slow
        except Exception as exc:  # noqa: BLE001 - said in the caption, the held rows printed
            # a read the worker timed out (``insights.read_sql``: Refused insight_too_slow)
            code = getattr(exc, "code", None)
            LOG.warning(json.dumps({"ask_table_reread": type(exc).__name__, "code": code}))
            return None, slow if code == "insight_too_slow" else "it could not be read again"
        if [str(c) for c in got["columns"]] != list(res.columns):
            return None, "the rows read again do not match the answer's result"
        rows = [[None if c == _NULL else c for c in r] for r in got["rows"]]
        again = replace(res, withheld=res.withheld | frozenset(withheld),
                        partial=res.partial or partial[0] or bool(withheld))
        return (again, rows, str(got.get("ordered") or ""), int(got.get("cells_cut") or 0)), ""

    def _table(self, blk: BlockRef) -> tuple[str, dict[str, Any]]:
        res = blk.res
        cols = list(blk.columns) or list(res.columns)
        held = [res.rows[n] for n in sorted(res.rows)]
        rows, notes, total = held, [], res.total
        source, why = "held", ""
        # cells the read cut at plx.sql's cell limit (an envelope saying truncated)
        cut = sum(1 for r in held for c in r if isinstance(c, dict) and c.get("truncated") is True)
        if not res.held_all():
            got, why = self._reread(res)
            if got is not None:
                res, rows, ordered, cut = got
                source = "read again"
                if ordered and ordered != "as written":
                    notes.append(f"rows ordered {ordered}")
        whole = len(rows)
        if blk.sel is not None:
            keys = res.keys(blk.sel)
            rows = [r for r in rows if ask_refs.row_matches(r, keys)]
        complete = source == "read again" or res.held_all()
        caption = self._caption(len(rows), whole, total, filtered=blk.sel is not None,
                                source=source, complete=complete)
        if not complete:
            notes.append(f"the rows not shown to the answer were not printed: {why}")
        if source == "read again" and total is not None and whole != total:
            notes.append(f"read again just now: {whole} rows (the answer's read found {total})")
        header, printed = self._cells(res, cols, rows, dict(blk.formats))
        if cut:
            notes.append(f"the read cut {cut} long text cell{'' if cut == 1 else 's'} short")
        if res.partial:
            notes.append("some cells are withheld at your access level")
        payload = {"kind": "table", "result": blk.rid, "caption": caption,
                   "columns": header, "rows": printed, "shown": len(printed),
                   "total": total if blk.sel is None else whole, "complete": complete,
                   "notes": notes, "record": None}
        return markdown(payload), payload

    @classmethod
    def whole(cls, n: int) -> str:
        """The caption of a table of ``n`` rows that is the whole result, every row as the
        answer read it (held, unfiltered): the one caption never printed (``markdown``)."""
        return cls._caption(n, n, n, filtered=False, source="held", complete=True)

    @staticmethod
    def _caption(n: int, whole: int, total: Optional[int], *, filtered: bool, source: str,
                 complete: bool) -> str:
        if filtered:
            said = f"{n} of {whole} rows (the rows the answer names)"
        elif complete:
            said = "no rows" if n == 0 else "the 1 row" if n == 1 else f"all {n} rows"
        else:
            said = f"{n} of {total} rows" if total is not None else f"{n} rows; more were found"
        if source == "read again":
            said += ", read again just now"
        if not complete:
            said += "; the rest could not be read again here"
        return said

    @staticmethod
    def _cells(res: Result, cols: list[str], rows: Sequence[Sequence[Any]],
               formats: Optional[dict[str, Any]] = None) -> tuple[list[str], list[list[str]]]:
        """(the header: each column's name as words, ``label``; every row's cells as
        printed, whole). ``formats``: a column's format the writer said in the table's
        reference (``| money``: each amount to its currency's cent; ``| N``: N decimals);
        any other column's cells as stored."""
        formats = formats or {}
        names = {c.casefold() for c in cols}
        currency_shown = any(n in ("currency", "ccy") or n.endswith("_currency") for n in names)
        header, unit_shown = [], {}
        for c in cols:
            at = ask_refs.unit_column(res, c) if ask_refs.is_quantity(res, c) else None
            unit_shown[c] = at is not None and res.columns[at].casefold() in names
            no_unit = ask_refs.is_quantity(res, c) and at is None
            header.append(f"{label(c)} {ask_refs.NO_UNIT_COLUMN}" if no_unit else label(c))
        printed = []
        for r in rows:
            line = []
            for c in cols:
                v = ask_refs.cell_value(res, r, c)
                if formats.get(c) is not None:
                    # a column the writer formats as numbers: a number a text column holds
                    # is read as one (``as_figure``: a Sage amount to its cent)
                    v = ask_refs.as_figure(v)
                if v.number is not None:
                    v = replace(v, qty_unit=None if unit_shown[c] else v.qty_unit,
                                unit_note=None if v.unit_note == ask_refs.NO_UNIT_COLUMN
                                else v.unit_note)
                fmt = formats.get(c) if v.number is not None else None
                if fmt == "money":
                    v = replace(v, money=True, said=True)
                text = ask_refs.show(v, fmt if isinstance(fmt, int) else None)
                if v.number is not None and v.currency and not currency_shown:
                    text += f" {v.currency}"
                line.append(text)
            printed.append(line)
        return header, printed

    # ------------------------------------------------------------------ record cards

    def _record(self, blk: BlockRef) -> tuple[str, dict[str, Any]]:
        res = blk.res
        try:
            at = res.col("handle")
        except RefError:
            raise RefError("a record card needs the row's handle: select handle in the "
                           "query") from None
        cells = res.rows[blk.row]
        handle = ask_refs._plain(cells[at]) if at < len(cells) else None
        if not isinstance(handle, str) or not handle.strip():
            raise RefError("that row holds no handle")
        card = self._card(handle)
        from . import record_summary
        spec = record_summary.SPECS.get(card.view)
        caption = f"the {(spec.kind if spec else 'record').lower()}"
        rows = [[card.party_label, card.party]] if card.party_label and card.party else []
        rows += [[f.label, f.value] for f in card.facts]
        rows += [[f.label, f.value] for f in card.related]
        payload = {"kind": "record", "result": blk.rid, "caption": caption,
                   "columns": [card.kind, card.number or ""], "rows": rows,
                   "shown": len(rows), "total": len(rows), "complete": True, "notes": [],
                   "record": card.model_dump()}
        return markdown(payload), payload

    def _card(self, handle: str) -> Any:
        """The record page's summary of ``handle`` for the reader, read once per handle."""
        if handle not in self._cards:
            self._cards[handle] = self._read_card(handle)
        got = self._cards[handle]
        if isinstance(got, RefError):
            raise got
        return got

    def _read_card(self, handle: str) -> Any:
        why = self.refusal()
        if why:
            return RefError(f"no record card: {why}")
        from . import record_summary
        try:
            got = record_summary.summary(self.backend, self.reader, handle)
        except LookupError:
            return RefError("no record card: this reader's access is not decided yet")
        except Exception as exc:  # noqa: BLE001 - said under the answer, logged by kind
            LOG.warning(json.dumps({"ask_record_card": type(exc).__name__}))
            return RefError("no record card: it could not be read")
        if got is None:
            return RefError("no record card: no business view holds that record for you")
        return got
