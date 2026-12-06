"""Answers by reference (Ask plan 4.3, A2): the host prints the figures, rows and records.

The model writes a figure it takes from a ``plx.sql`` result as a reference in double
braces, and the host replaces it with the value from that result, so no count, total,
share, date, code or record fact is ever typed by the model. The grammar:

- a result: ``sql://<id>`` (or ``doc://<id>``), the 20-hex id or a unique prefix of it of
  at least 6 (no per-process counter: a cold follow-up is a new MCP process);
- a row of it: ``#row=3`` (its row number in the whole result) or by key,
  ``[po_number=PO1]``, ``[po_number=PO1, line=2]``, ``[po_number=PO1, system=bc]``: every
  pair must match (case and spacing ignored; as numbers only in a column of numbers, so a
  text code "0100" is never 100; a list cell matches when one of its items does); a value
  holding ``, [ ] & = "`` is quoted (``[customer="A, B & C"]``, ``\\"`` inside). Zero or
  several matching rows among the rows shown is an error, never a guess; so is a key of a
  result not every row of which was shown unless its profile proves the key names one row
  (a column of it with as many distinct values as rows);
- ``{{sql://<id>[po_number=PO1].days_late}}``, ``{{sql://<id>#row=3.total}}``: one cell (any
  column, by its name). A quantity prints with its unit column (``uom``, ``<col>_unit``...)
  or says the result holds none; an empty cell prints what it means in words
  (``empty_words``: withheld at the reader's access, the view's own definition of an empty
  value, else not recorded), never a placeholder; ``days_late`` of 0 or less: not late.
  A number read as stored prints its own digits (up to 4 decimals), never padded (``stored``).
  Every value printed into the answer is ``inert`` (as stored, on one line, with no table
  cell boundary, markup, link, fence, block mark or reference), and is put in after the
  model's own words were polished, so no later pass over the answer rewrites it;
- ``{{count(sql://<id>)}}``: the result's exact row count (the host's profile);
- ``{{sum(sql://<id>.total, CAD)}}``, ``min``, ``max``, ``avg``,
  ``{{distinct(sql://<id>.supplier)}}``, ``{{nulls(sql://<id>.purchaser)}}``: from the
  profile of the WHOLE result (a money sum names its currency when it holds several);
- filtered: ``{{count(sql://<id>[status=open])}}``, ``{{sum(sql://<id>[customer=X].total)}}``,
  ``min``/``max``/``avg``: over the matching rows, only when every row of the result was
  shown (else an error: count with a query);
- arithmetic over those (``+ - * /``, parentheses, plain numbers) with ``| N`` for N
  decimal places: ``{{sum(sql://a.v, CAD) / sum(sql://b.v, CAD) * 100 | 1}}`` is a share
  of unrounded totals; ``{{days(sql://<id>#row=0.requested_date, today)}}`` the days
  between two dates;
- blocks the host prints whole (``ask_show``): ``{{table(sql://<id>; col, col)}}`` (every
  row; ``table(sql://<id>[status=open]; ...)`` the matching ones) and
  ``{{record(sql://<id>[po_number=PO1])}}`` (the record's card, ``record_summary``). A
  stream flush prints a short placeholder for them (``STREAM_HOLD``); only the final
  render, given a block printer, prints them, after the paragraph when referenced inside
  a sentence (``print_refs``).

``render`` resolves every reference against the results the session got (its events) and
lists what it could not: a reference to a result, row or column that is not there, and
each figure, date or record number typed outside a reference that no result and none of
the person's own words hold (``ask_refs_figures``). Those are said in one line under the
answer (the payload's ``untraced``); in the text an unresolved reference reads
``UNRESOLVED``."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Collection, Iterable, Mapping, Optional, Sequence

from operating import display_numbers, figure_sums

from .ask_dates import dated
from .presentation import SPACED_PERCENT, counted_words, shown_words
from .ask_refs_figures import (  # noqa: F401 - re-exported: the reference API is one module
    EVIDENCE_TOOLS, MONTHS, TZ, Backing, _NUMBER, _SKIP_BLOCKS, _as_date, _number, _numbers_in,
    _parsed, _plain, backing, signs, typed)

_SENT_END = re.compile(
    r"(?:(?<=[.!?])|(?<=[.!?]\*\*)|(?<=[.!?][\"')\]])|(?<=[.!?]\*\*[\"')\]]))\s+(?=[A-Z0-9*{\"'(\[])"
)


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


SQL_TOOL = "plx.sql"
DOC_TOOL = "plx.read_document"   # a table:true read is a result too (doc://<id>)

_REF = re.compile(r"\{\{(.*?)\}\}", re.S)
_FENCE = re.compile(r"(```+.*?(?:```+|$))", re.S)
_OPEN_TAIL = re.compile(r"\{\{(?:(?!\}\}).)*$", re.S)
# a result: its whole 20-hex id or a unique prefix of 6 or more (``resolve``)
_RID = r"(?:sql|doc)://[0-9a-f]{6,20}(?![0-9a-f])"
_COL = r'(?:"[^"]{1,120}"|[A-Za-z0-9_?][A-Za-z0-9_?]{0,62})'
# a row named by key: [col=value, col="quoted, value"] (``selector``)
_SEL = r'\[(?:"(?:[^"\\\n]|\\.)*"|[^\]"\n])*\]'
# one reference to a result, a row of it (by number or key) and a column
_REF_TOKEN = (rf"(?P<rid>{_RID})(?:#row=(?P<row>[0-9]{{1,5}})|(?P<sel>{_SEL}))?"
              rf"(?:\.(?P<col>{_COL}))?")
_REF_TOKEN_RX = re.compile(_REF_TOKEN)
_UNQUOTED_COL_PREFIX = re.compile(rf"(?P<rid>{_RID})(?:#row=[0-9]{{1,5}}|{_SEL})?\.(?!\")")
_COL_DELIM = frozenset(" \t\r\n),|+-*/")
_SIMPLE_COL = re.compile(r"^[A-Za-z0-9_?]+$")
# what an unresolved reference reads in the answer (it is listed under it, ``untraced``)
UNRESOLVED = "(not traced)"
# what a stream flush prints for a block the final render prints whole (``ask_show``)
STREAM_HOLD = {"table": "[table]", "record": "[record card]"}
# what the words read where a block was referenced inside a sentence: the block itself is
# printed after that paragraph, which stays whole (``print_refs``)
BLOCK_POINTER = {"table": "the table below", "record": "the record card below"}

# The marks of a block the host prints whole (``ask_show``): its caption line, the line of
# notes under it, and the rule row of every table it prints (``HOST_RULE``: ``|:--|:--|``,
# which the app reads as a plain table rule and never shows; a rule row of the model's own
# words never takes that form, ``print_refs``); ``ask_show.placeholders`` reads an earlier
# answer's blocks by them.
HOST_MARK = "Printed from the records:"
NOTE_MARK = "About these rows:"
HOST_RULE_CELL = ":--"
HOST_RULE = re.compile(r"\|(?:%s\|)+" % re.escape(HOST_RULE_CELL))
def not_host_rule(words: str) -> str:
    """The model's words with any line that reads as the host's table rule (the test
    ``ask_show.regions`` uses: the line stripped, then ``HOST_RULE`` whole) made an ordinary
    rule, so no model table passes for a host block, whatever whitespace or line ending."""
    return "\n".join(line.replace(HOST_RULE_CELL, "---") if HOST_RULE.fullmatch(line.strip())
                     else line for line in words.split("\n"))
# What a value printed into an answer must never carry (``inert``): a line break; the
# app's table cell boundary; and, broken by a zero-width space so the value still reads and
# copies as stored, a run the app reads as more than text (``app/src/lib/markdown.ts``,
# which makes no link and no HTML: **bold** and __bold__, a ``` fence (a diagram's too), a
# "<br>" in a table cell), a reference's braces, or a block's mark. Inside a link or an
# email address (``_ADDRESS``) only a reference's braces are broken: the address copies and
# opens as stored, and its "__" or "**" can at most set some of it in bold.
_ZWSP = "\u200b"
_LINE_BREAK = re.compile(r"[\x00-\x08\x0a-\x1f\x7f\u0085\u2028\u2029]+")
_ACTIVE = re.compile(r"<(?=br\s*/?>)|\{\{+|\}\}+|`{3,}|\*\*+|__+|"
                     + "|".join(re.escape(m) for m in (HOST_MARK, NOTE_MARK)), re.I)
_BRACES = re.compile(r"\{\{+|\}\}+")
_ADDRESS = re.compile(r"\b(?:(?:https?|ftp)://|www\.|mailto:)\S+"
                      r"|\b[A-Za-z0-9][\w.+-]*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", re.I)


def _broken(m: re.Match) -> str:
    run = m.group(0)
    if len(run) > 1 and len(set(run)) == 1:   # "**", "```", "{{": no two side by side
        return _ZWSP.join(run)
    return run[0] + _ZWSP + run[1:]           # "<br>", a block's mark


def inert(value: Any) -> str:
    """``value`` (text a record holds) as it is printed into an answer: on one line, with no
    table cell boundary ("|" reads as its full-width form, the app splitting cells on every
    "|" with no escape), and no run the app reads as markup, a reference or a block's mark
    (``_ACTIVE``: a zero-width space inside it; in a link or email address only a
    reference's braces). Everything else, figures, codes, emails and links included, prints
    exactly as stored. No later pass rewrites it: the answer's own words are polished before
    the host's values are put in (``print_refs`` ``answer``)."""
    text = _LINE_BREAK.sub(" ", str(value)).replace("\t", " ").replace("|", "\uff5c")
    out: list[str] = []
    at = 0
    for m in _ADDRESS.finditer(text):
        out += [_ACTIVE.sub(_broken, text[at:m.start()]), _BRACES.sub(_broken, m.group(0))]
        at = m.end()
    return "".join(out) + _ACTIVE.sub(_broken, text[at:])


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
        res = lookup(m.group("rid"), found)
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
    rf"\s*(?:(?P<ref>{_REF_TOKEN})"
    r"|(?P<num>[0-9]+(?:\.[0-9]+)?)|(?P<name>[A-Za-z_]+)|(?P<op>[-+*/(),]))")
FUNCS = frozenset({"count", "sum", "min", "max", "avg", "distinct", "nulls", "days",
                   "excluded"})


class RefError(ValueError):
    pass


class UnitsMixed(RefError):
    """A quantity column in several units: no one unit to print, but its parts can be."""


# ----------------------------------------------------------------------------- results

@dataclass
class Result:
    columns: list[str]
    rows: dict[int, list[Any]] = field(default_factory=dict)
    profile: dict[str, Any] = field(default_factory=dict)
    excluded: list[dict[str, Any]] = field(default_factory=list)
    # one row by construction (a measure read with no breakdown, a statement of aggregates
    # with no GROUP BY): its row count is 1 whatever it counts (``one_aggregate_row``)
    aggregate: bool = False
    rid: str = ""
    # the statement the rows came from (a query's own, or a measure's as the catalogue made
    # it): a table of rows not all shown is read again from it (``ask_show``)
    sql: Optional[str] = None
    # the columns (case-folded) the reader's door withheld cells of, per the result's
    # ``withheld``; ``partial``: it withheld any; ``view_columns``: the columns of the views
    # it read with each one's definitions there (None: not known), so an empty cell of
    # another column (an alias, a computed one) of a partial result is never said to be
    # simply not recorded, and an empty cell of a view's column says what the view says
    withheld: frozenset[str] = frozenset()
    partial: bool = False
    view_columns: Optional[Mapping[str, frozenset[str]]] = None

    @property
    def total(self) -> Optional[int]:
        """The result's exact row count (its profile's), or None when it is not known."""
        rows = self.profile.get("rows")
        if isinstance(rows, int) and not isinstance(rows, bool) \
                and self.profile.get("exact") is not False:
            return rows
        return None

    def held_all(self) -> bool:
        """Whether every row of the result was shown (so the rows held are all of it)."""
        total = self.total
        return total is not None and len(self.rows) >= total \
            and all(n in self.rows for n in range(total))

    def matching(self, sel: "Selector", rid: str, *, whole: bool = False) -> list[int]:
        """The numbers of the rows shown whose cells match every pair of ``sel``;
        ``whole``: only when every row of the result was shown (a figure over them)."""
        if whole and not self.held_all():
            total = self.total
            raise RefError(f"only {len(self.rows)} of {total if total is not None else 'more'}"
                           f" rows of {rid} were shown to you: count or sum them with a query "
                           "(WHERE, GROUP BY)")
        keys = self.keys(sel)
        return [n for n, cells in sorted(self.rows.items()) if row_matches(cells, keys)]

    def keys(self, sel: "Selector") -> list[tuple[int, str, bool]]:
        """(column index, value, compared as a number) of each pair of ``sel``: as a number
        only in a column of numbers (its profile sums it), so ``item_no=100`` never names
        the text code "0100"."""
        return [(self.col(k), v, self._summed(k)) for k, v in sel]

    def _summed(self, name: str) -> bool:
        try:
            return "sum" in self.stat(name)
        except RefError:
            return False

    def one(self, sel: "Selector", rid: str) -> int:
        """The one row shown that ``sel`` names: none or several is an error, never a guess."""
        hits = self.matching(sel, rid)
        said = ", ".join(f"{_unquote_col(k)}={v}" for k, v in sel)
        if not hits:
            more = "" if self.held_all() else (
                f" (you were shown {len(self.rows)} of its "
                f"{self.total if self.total is not None else 'more'} rows: page it or name the "
                "row another way)")
            raise RefError(f"no row of {rid} has {said}{more}")
        if len(hits) > 1:
            raise RefError(f"{len(hits)} rows of {rid} have {said}: add a key that tells them "
                           "apart (a line, system or source column)")
        if not self.held_all() and not self._unique(sel, self.rows[hits[0]]):
            raise RefError(
                f"{said} names row {hits[0]} of the {len(self.rows)} rows of {rid} shown to "
                f"you, but whether another of its "
                f"{self.total if self.total is not None else 'other'} rows has it too is not "
                f"known: write {rid}#row={hits[0]} or name it by a column whose values all "
                "differ")
        return hits[0]

    def _unique(self, sel: "Selector", cells: Sequence[Any]) -> bool:
        """Whether ``sel``, matching the shown row ``cells``, can name no other row of the
        WHOLE result: one of its columns holds a different value in every row (the exact
        profile: distinct = rows, no empty), compared the way that count compares them: as
        numbers in a column of numbers, else only when the key is the cell exactly (the
        count tells "PO1" from "po1"; a key folded to match one says nothing of the other)."""
        total = self.total
        if total is None or self.profile.get("exact") is False:
            return False
        for k, want in sel:
            try:
                stat = self.stat(k)
                at = self.col(k)
            except RefError:
                continue
            if stat.get("distinct") != total or stat.get("nulls"):
                continue
            cell = _plain(cells[at]) if at < len(cells) else None
            if "sum" in stat or (isinstance(cell, str) and cell == want):
                return True
        return False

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


Selector = tuple[tuple[str, str], ...]
_SEL_PAIR = re.compile(rf'\s*(?P<key>{_COL})\s*=\s*(?:"(?P<q>(?:[^"\\]|\\.)*)"'
                       r'|(?P<bare>[^,\]\["&=]*))\s*(?:,|$)')


def selector(text: str) -> Selector:
    """``[col=value, col="a, b"]`` as its (column, value) pairs (module doc)."""
    inner = text[1:-1] if text.startswith("[") and text.endswith("]") else text
    out: list[tuple[str, str]] = []
    pos = 0
    while pos < len(inner):
        if not inner[pos:].strip():
            break
        m = _SEL_PAIR.match(inner, pos)
        if m is None or m.end() == pos:
            raise RefError("a row is named [<column>=<value>, ...]; a value holding , [ ] & = "
                           'or " is quoted ([<column>="a, b"])')
        value = re.sub(r"\\(.)", r"\1", m.group("q")) if m.group("q") is not None \
            else m.group("bare").strip()
        if not value.strip():
            raise RefError(f"{_unquote_col(m.group('key'))}= names no value")
        out.append((m.group("key"), value))
        pos = m.end()
    if not out:
        raise RefError("a row is named [<column>=<value>, ...]")
    return tuple(out)


def _norm(text: str) -> str:
    """Text as a key compares: compatibility forms folded (a full-width "｜" or "［" an
    answer printed reads as "|" or "["), zero-width spaces (``inert``) dropped, spacing
    and case ignored."""
    text = unicodedata.normalize("NFKC", text).replace(_ZWSP, "")
    return " ".join(text.split()).casefold()


def _cell_matches(cell: Any, want: str, numbers: bool = False) -> bool:
    """Whether ``cell`` holds ``want``: case and spacing ignored; as numbers when the
    column is one of numbers (``numbers``) or the cell is a number, else as text."""
    plain = _plain(cell)
    if plain is None:
        return False
    if isinstance(plain, list):
        return any(_cell_matches(x, want, numbers) for x in plain)
    if isinstance(plain, bool):
        return _norm(want) in (("true", "yes", "t") if plain else ("false", "no", "f"))
    if numbers or isinstance(plain, (int, float, Decimal)):
        a, b = _number(plain), _number(want)
        if a is not None and b is not None:
            return a == b
    return _norm(str(plain)) == _norm(want)


def row_matches(cells: Sequence[Any], keys: Sequence[tuple[int, str, bool]]) -> bool:
    """Whether a row's ``cells`` hold every (column index, value, as a number) of ``keys``
    (``Result.keys``)."""
    return all(i < len(cells) and _cell_matches(cells[i], v, n) for i, v, n in keys)


def resolve(rid: str, found: Mapping[str, "Result"]) -> str:
    """The whole id of the result ``rid`` names (itself, or the one result its prefix
    starts): none or several is an error."""
    if rid in found:
        return rid
    hits = [k for k in found if k.startswith(rid)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise RefError(f"{rid} is not a result you got in this answer")
    raise RefError(f"{len(hits)} results start with {rid}: write more of its id")


def lookup(rid: str, found: Mapping[str, "Result"]) -> Optional["Result"]:
    try:
        return found[resolve(rid, found)]
    except RefError:
        return None


def _view_columns(views: Iterable[str]) -> Optional[dict[str, frozenset[str]]]:
    """The columns of the business views ``views`` (case-folded), each with its definitions
    in them (``Col.doc``); None when one is not a declared view or the catalogue cannot be
    read."""
    try:
        from operating.pg import business_views as bv
    except ImportError:   # not known here: the cautious wording (MAYBE_WITHHELD) is used
        logging.getLogger("operator_api.ask").warning("ask: business view catalogue unreadable")
        return None
    out: dict[str, set[str]] = {}
    for v in views:
        got = bv.VIEWS.get(v)
        if got is None:
            return None
        for c in got.cols:
            name, doc = (c.name, c.doc) if hasattr(c, "name") else (c[0], c[-1])
            out.setdefault(str(name).casefold(), set()).add(str(doc or ""))
    return {k: frozenset(v) for k, v in out.items()}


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
        args = _event_args(event)
        kept.aggregate = kept.aggregate or one_aggregate_row(got, args)
        kept.rid = rid
        if kept.sql is None and str(event.get("name")) == SQL_TOOL:
            measure = got.get("measure") if isinstance(got.get("measure"), Mapping) else {}
            said = _plain(measure.get("sql")) if measure else args.get("sql")
            if isinstance(said, str) and said.strip():
                kept.sql = said
        withheld = got.get("withheld")
        if isinstance(withheld, Mapping):
            kept.withheld = kept.withheld | frozenset(
                str(c).casefold() for cols in withheld.values() if isinstance(cols, Mapping)
                for c in cols)
        kept.partial = kept.partial or bool(got.get("partial")) or bool(kept.withheld) \
            or bool(kept.profile.get("nulls_include_withheld"))
        views = [str(v) for v in got.get("views") or () if isinstance(v, str)]
        if views and kept.view_columns is None:
            kept.view_columns = _view_columns(views)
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


def _cell_currency(res: Result, row: Sequence[Any], col_name: str) -> Optional[str]:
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
    qty_unit: Optional[str] = None  # a quantity's unit of measure (its row's unit column)
    unit_note: Optional[str] = None  # a quantity whose unit is not known: why (printed)
    empty: bool = False             # an empty cell: ``text`` says what it means
    parts: tuple["Value", ...] = ()  # a sum over several currencies or units: its parts, each
                                     # a figure of its own (``figure_sums.split``), never one total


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
# "(empty: ...", ": NULL when"), never "why required_date is empty: ..." (another column's)
_VIEW_EMPTY = re.compile(r"(?:^|[;,(:]\s*)(?:empty|null)\b\s*(?P<lead>:\s*|(?=(?:when|for|if)\s))",
                         re.I)
# A quantity's unit: its own ``<col>_unit``/``<col>_uom`` column, else the row's one unit column.
_QTY_COL = re.compile(r"(?:^|_)(?:qty|quantity)(?:_|$)", re.I)
_UNIT_COLS = frozenset({"uom", "unit", "unit_of_measure", "units_of_measure", "quantity_unit",
                        "qty_unit"})
NO_UNIT_COLUMN = "(no unit in this result)"
UNIT_NOT_RECORDED = "(unit not recorded)"
UNIT_NOT_KNOWN = "(unit not known)"


def empty_words(res: Result, col: str) -> str:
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


def view_empty(res: Result, name: str) -> Optional[str]:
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
    return said + ")" * depth   # a parenthesis the definition never closed


def unit_column(res: Result, col: str) -> Optional[int]:
    """The index of the column that holds ``col``'s unit of measure, or None."""
    low = _unquote_col(col).casefold()
    names = [c.casefold() for c in res.columns]
    for own in (f"{low}_unit", f"{low}_uom"):
        if own in names:
            return names.index(own)
    generic = [i for i, n in enumerate(names) if n in _UNIT_COLS or n.endswith("_uom")]
    return generic[0] if len(generic) == 1 else None


def is_quantity(res: Result, col: str) -> bool:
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


def cell_value(res: Result, cells: Sequence[Any], col: str) -> Value:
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
        # a number held in a text column (a PO or item number): printed as stored
        return Value(text=str(plain))
    if got.number is None:
        return got
    name = _unquote_col(col).casefold()
    if name in _SMALL_MEANS and got.number <= 0:
        return Value(text=_SMALL_MEANS[name])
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


def _money_col(res: Result, column: str) -> bool:
    """Whether the host's profile says the column is money (its source column's declared
    kind, ``result_profile.roles``): never guessed from a column name or from a value's
    digits (a share rounded to one decimal, 16.9, is no amount in cents)."""
    try:
        stat = res.stat(column)
    except RefError:
        return False
    return stat.get("kind") == "money"


def _profile_unit(res: Result, col: str) -> tuple[Optional[str], Optional[str]]:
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
            kind = next(k for k in ("ref", "num", "name", "op") if m.group(k))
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

    def ref(self, m: Any) -> tuple[str, Result, Optional[int], Optional[Selector], Optional[str]]:
        """(the whole result id, the result, a row number, a key selector, a column) of a
        reference token."""
        rid = resolve(m.group("rid"), self.found)
        return (rid, self.found[rid], int(m.group("row")) if m.group("row") else None,
                selector(m.group("sel")) if m.group("sel") else None, m.group("col"))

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
            return replace(v, exact=False)
        if kind == "ref":
            rid, res, row, sel, col = self.ref(m)
            if col is None:
                raise RefError(f"cannot read {m.group(0).strip()!r}: a result or row is no "
                               "figure (name a column)")
            if row is None and sel is None:
                raise RefError(f"{m.group(0).strip()} is a whole column: name its row "
                               f"({rid}[<key>=<value>].<column> or #row=N) or use sum, min, max")
            if sel is not None:
                row = res.one(sel, rid)
            elif row not in res.rows:
                raise RefError(f"row {row} of {rid} was not shown to you (page it first)")
            return cell_value(res, res.rows[row], col)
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
        if kind != "ref":
            raise RefError(f"{name}() takes a result: {name}(sql://<id>...)")
        rid, res, row, sel, col = self.ref(m)
        if row is not None:
            raise RefError(f"{name}() reads a result or the rows a key names, never #row=N")
        if name == "excluded":
            if sel is not None or col is not None:
                raise RefError("excluded() takes a measure's result and a parameter: "
                               "excluded(sql://<id>, <parameter>)")
            self.take(",")
            pkind, pm = self.take()
            self.take(")")
            got = next((x for x in res.excluded
                        if pm is not None and x.get("parameter") == pm.group(0).strip()), None)
            # the number of records the parameter leaves out (S2: excluded n)
            if got is None or not isinstance(got.get("n"), int) or isinstance(got.get("n"), bool):
                raise RefError("that result states no count for that exclusion")
            return Value(number=Decimal(got["n"]), unit="count")
        currency = None
        if self.peek()[0] == "op" and self.peek()[1].group("op") == ",":
            self.i += 1
            ckind, cm = self.take()
            if ckind != "name":
                raise RefError("the currency is a code: sum(sql://<id>.total, CAD)")
            currency = cm.group("name")
        self.take(")")
        if name == "count":
            if col is not None or currency is not None:
                raise RefError("count() takes a result: count(sql://<id>) or "
                               "count(sql://<id>[<column>=<value>])")
            if sel is not None:
                return Value(number=Decimal(len(self._rows(res, rid, sel))), unit="count")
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
        if col is None:
            raise RefError(f"{name}() takes a column: {name}(sql://<id>.<column>)")
        if sel is not None:
            if name in ("distinct", "nulls"):
                raise RefError(f"{name}() reads the whole result: no key")
            return self._over_rows(name, res, rid, sel, col, currency)
        try:
            return self._profiled(name, res, col, currency)
        except UnitsMixed:
            if name != "sum" or not res.held_all():
                raise
            # every row is shown: the sum per unit, each part its own figure
            return self._figure(name, [cell_value(res, row, col) for row in res.rows.values()],
                                col, currency)

    def _rows(self, res: Result, rid: str, sel: Selector) -> list[int]:
        rows = res.matching(sel, rid, whole=True)
        if not rows:
            raise RefError(f"no row of {rid} has " + ", ".join(
                f"{_unquote_col(k)}={v}" for k, v in sel))
        return rows

    def _over_rows(self, name: str, res: Result, rid: str, sel: Selector, col: str,
                   currency: Optional[str]) -> Value:
        """sum/min/max/avg of ``col`` over the rows ``sel`` names (every row shown)."""
        return self._figure(name, [cell_value(res, res.rows[n], col)
                                   for n in self._rows(res, rid, sel)], col, currency)

    def _figure(self, name: str, cells: Sequence[Value], col: str,
                currency: Optional[str]) -> Value:
        """sum/min/max/avg of the cells of ``col`` of rows every one of which was shown: a
        sum over several currencies or units is its parts (``_split_sum``), any other figure
        across them is refused with why."""
        vals = [v for v in cells if not v.empty]
        if not vals:
            raise RefError(f"every {_unquote_col(col)} of those rows is empty")
        if name in ("min", "max") and all(v.date is not None for v in vals):
            pick = min if name == "min" else max
            return Value(date=pick(v.date for v in vals))
        if any(v.number is None for v in vals):
            raise RefError(f"{name}() takes a number column")
        if currency is not None:
            vals = [v for v in vals if v.currency == currency]
            if not vals:
                raise RefError(f"no {currency} amounts in those rows")
        # one rule for every renderer (operating.figure_sums): rows in several currencies or
        # units, or with a currency or unit beside rows without one, are never one number
        quantities = any(v.qty_unit or v.unit_note for v in vals)
        split = figure_sums.split((v.number, v.currency, v.qty_unit) for v in vals)
        why = figure_sums.refusal(split, "quantities" if quantities else "amounts")
        if why is not None:
            if name != "sum":   # a smallest, largest or mean across currencies or units has no split
                raise RefError(why + (": name one with a key" if quantities else
                                      ": name one, sum(sql://<id>[...].<column>, CAD)"))
            return _split_sum(vals, split, quantities)
        units = sorted({v.qty_unit for v in vals if v.qty_unit})
        nums = [v.number for v in vals]
        total = sum(nums, Decimal(0))
        number = {"sum": total, "min": min(nums), "max": max(nums),
                  "avg": total / len(nums)}[name]
        first = vals[0]
        return Value(number=number, exact=name != "avg", money=any(v.money for v in vals),
                     currency=first.currency, unit=first.unit,
                     qty_unit=units[0] if units else None,
                     unit_note=None if units else next((v.unit_note for v in vals
                                                        if v.unit_note), None))

    def _profiled(self, name: str, res: Result, col_name: str, currency: Optional[str]) -> Value:
        """sum/min/max/avg/distinct/nulls of ``col_name`` from the profile of the WHOLE result."""
        if res.profile.get("exact") is False:
            # the profile covers only the rows the host held (its whole-result statement
            # failed): never printed as a figure of the whole result
            raise RefError("this result's column figures cover only part of it ("
                           + str(_plain(res.profile.get("note")) or "the whole could not be "
                                 "counted") + "): read the figure with a query (COUNT, SUM, "
                           "GROUP BY)")
        stat = res.stat(col_name)
        if name == "nulls" and res.profile.get("nulls_include_withheld"):
            raise RefError("this result's NULLs include cells withheld from this reader: "
                           "say the answer is partial instead of a count of empty cells")
        if name in ("distinct", "nulls"):
            got = stat.get(name)
            if not isinstance(got, int) or isinstance(got, bool):
                raise RefError(f"no {name} count for that column")
            return Value(number=Decimal(got), unit="count")
        raw = stat.get("sum" if name == "avg" else name)
        picked_ccy: Optional[str] = None
        if name in ("sum", "avg"):
            if raw is None:
                raise RefError(str(_plain(stat.get("note")) or "that column is not summed"))
            if isinstance(raw, list):
                by = {str(_plain(x.get("currency"))): x.get("sum") for x in raw
                      if isinstance(x, Mapping)}
                if currency is None:
                    if len(by) > 1 and name == "sum":
                        # the whole result's sum per currency, each part its own figure
                        return Value(parts=tuple(
                            replace(_cell_value(v), money=_money_col(res, col_name), currency=ccy)
                            for ccy, v in sorted(by.items())))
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
                if name == "avg" and len(by) != 1:
                    raise RefError("an average over several currencies is no figure: read it "
                                   "per currency with a query")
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
        if cell.number is None:
            if name == "avg":
                raise RefError("avg() takes a number column")
            return cell
        if name == "avg":
            rows, nulls = res.profile.get("rows"), stat.get("nulls")
            if not isinstance(rows, int) or not isinstance(nulls, int) or rows - nulls <= 0:
                raise RefError("this result's row count is not known: average with a query")
            cell = replace(cell, number=cell.number / (rows - nulls), exact=False)
        qty_unit = unit_note = None
        if is_quantity(res, col_name):
            qty_unit, unit_note = _profile_unit(res, col_name)
        return replace(cell, money=_money_col(res, col_name), currency=picked_ccy,
                       unit=_infer_col_unit(col_name), qty_unit=qty_unit, unit_note=unit_note)


def _split_sum(vals: Sequence[Value], split: Mapping[figure_sums.Key, Decimal],
               quantities: bool) -> Value:
    """A sum over several currencies or units as its parts, each stated with its own currency
    or unit and the rows with none stated as a part of their own: the reader gets every number
    and never one false total (``figure_sums``; ``show`` prints "12,400 CAD + 3,100 USD")."""
    parts = []
    for (currency, unit), total in sorted(
            split.items(), key=lambda kv: (kv[0][0] is None, kv[0][1] is None, kv[0])):
        group = [v for v in vals if ((v.currency or "").strip().upper() or None) == currency
                 and ((v.qty_unit or "").strip() or None) == unit]
        parts.append(Value(number=total, money=any(v.money for v in group), currency=currency,
                           qty_unit=unit, unit_note=None if (unit or currency) else
                           ("with no unit recorded" if quantities else "with no currency recorded")))
    return Value(parts=tuple(parts))


def _is_scalar_factor(v: Value) -> bool:
    """True when ``v`` is a dimensionless scalar or count that can scale a currency figure
    (e.g. ``qty * unit_price_cad`` or ``unit_price_cad / qty``)."""
    return v.currency is None and v.unit in (None, "count")


def _arith(a: Value, b: Value, op: str) -> Value:
    if a.parts or b.parts:
        raise RefError("that sum is in several currencies or units, printed by its parts: "
                       "no arithmetic on it")
    if a.number is None or b.number is None:
        empty = next((v for v in (a, b) if v.empty), None)
        if empty is not None:
            raise RefError(f"that cell is empty ({empty.text}): no arithmetic on it")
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
        if a.qty_unit and b.qty_unit and _norm(a.qty_unit) != _norm(b.qty_unit):
            raise RefError(f"cannot combine {a.qty_unit} and {b.qty_unit}")
        n = a.number + b.number if op == "+" else a.number - b.number
        qty_unit = a.qty_unit or b.qty_unit
        return Value(
            number=n,
            exact=False,
            money=(a.money or b.money),
            currency=a.currency or b.currency,
            unit=a.unit or b.unit,
            literal=a.literal and b.literal,
            qty_unit=qty_unit,
            unit_note=None if qty_unit else (a.unit_note or b.unit_note),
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
        # a quantity scaled by a plain number keeps its unit; times a price it is the price's
        kept = a if b.literal else (b if a.literal else None)
        return Value(number=n, exact=False, currency=ccy, unit=unit, literal=a.literal and b.literal,
                     qty_unit=kept.qty_unit if kept else None,
                     unit_note=kept.unit_note if kept else None)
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
    return Value(number=n, exact=False, currency=ccy, unit=unit, literal=a.literal and b.literal,
                 qty_unit=a.qty_unit if b.literal else None,
                 unit_note=a.unit_note if b.literal else None)


def _grouped(number: Decimal) -> str:
    sign = "-" if number < 0 else ""
    text = format(abs(number), "f")
    whole, _, frac = text.partition(".")
    whole = f"{int(whole):,}"
    return sign + whole + (("." + frac) if frac else "")


def _without_zeros(n: Decimal, keep: int) -> Decimal:
    """``n`` with no trailing zero of its fraction past ``keep`` decimals and no fraction
    of zeros only; its other digits as they are (no context rounding)."""
    sign, digits, exp = n.as_tuple()
    if not isinstance(exp, int) or exp >= 0:
        return n
    kept = list(digits)
    if not any(kept[exp:]):                      # 26.0000000000000000 is 26
        return Decimal((sign, tuple(kept[:exp]) or (0,), 0))
    while exp < -keep and kept[-1] == 0:
        kept.pop()
        exp += 1
    return Decimal((sign, tuple(kept), exp))


def stored(n: Decimal, money: bool = False) -> Decimal:
    """A number read as stored (a cell, a count, a profile's sum, min or max) as printed:
    its own digits up to 4 decimals, never padded (16.9 is 16.9, 1168912.90 keeps its
    .90), but for a binary float's artefact, printed as the figure it stands for
    (``display_numbers``: 116.25000000000001 is 116.25); trailing zeros past the second
    decimal, a numeric's scale rather than a figure's (avg()'s 26.0000000000000000 is 26,
    12.500 is 12.50); and a longer fraction rounded to 4 decimals, its trailing zeros
    stripped (114.21044689095 is 114.2104), which claims no digit the record lacks. A
    column the profile declares money (``money``) is kept in cents by its source: one with
    fewer decimals is printed in cents (80 is 80.00)."""
    if not n.is_finite():
        return n
    cleaned = display_numbers.display_number(n)
    if cleaned is not None and Decimal(cleaned) != n:   # an artefact: the figure's own digits
        n = _without_zeros(Decimal(cleaned), 0)
    else:
        n = _without_zeros(n, 2)
    exp = n.as_tuple().exponent
    if isinstance(exp, int) and exp < -4:   # a long fraction: 4 decimals at most
        n = _without_zeros(n.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), 0)
        exp = n.as_tuple().exponent
    if money and isinstance(exp, int) and exp > -2:
        n = n.quantize(Decimal("0.01"))
    return n


def show(value: Value, places: Optional[int]) -> str:
    """A value as the answer prints it: a number with thousands separators, as stored when
    it is read as stored (``stored``), rounded to ``places`` when the reference asks, else,
    computed, to 2 decimals (money, or not whole); a quantity followed by its unit (or why
    it has none); a date as the app writes it; text as stored (an empty cell: what it
    means). A sum over several currencies or units prints its parts joined by " + "."""
    if value.parts:
        return " + ".join(show(p, places) + (f" {p.currency}" if p.currency else "")
                          for p in value.parts)
    if value.number is not None:
        n = value.number
        if places is not None:
            n = n.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        elif value.exact:
            n = stored(n, value.money)
        elif value.money or n != n.to_integral_value():
            n = n.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            n = n.to_integral_value()
        unit = value.qty_unit or value.unit_note
        return _grouped(n) + (f" {unit}" if unit else "")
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
    return evaluated(body, found, today)[0]


def evaluated(body: str, found: Mapping[str, Result], today: dt.date, *,
              bare: bool = False) -> tuple[str, Optional[str]]:
    """(one reference printed, the unit of measure printed after its quantity or None);
    ``bare``: a quantity without its unit (the words beside it print the unit already:
    ``unit_beside``). A source mark prints nothing."""
    if source_mark(body) is not None:
        return "", None
    value, places = value_of(body, found, today)
    unit = value.qty_unit if value.number is not None else None
    if bare and unit:
        value = replace(value, qty_unit=None)
    try:
        return show(value, places), (None if bare else unit)
    except InvalidOperation:
        raise RefError("that figure is too large to print at those decimals") from None


_SIMPLE_CELL = re.compile(rf'^\s*(?P<rid>{_RID})#row=(?P<row>[0-9]{{1,5}})\.(?P<col>{_COL})\s*$')


def unit_beside(bodies: Sequence[str], found: Mapping[str, Result]) -> set[str]:
    """Of the references in one line of a page (a table row's cells: ``bodies``), each
    quantity cell whose own row's unit column is referenced there too (``{{..#row=0.qty}}``
    beside ``{{..#row=0.uom}}``): printed bare, so the unit is said once, by its own cell
    (live 12-06: "2 CSE" under Qty beside "CSE" under Unit). Read from the result's own
    columns (``is_quantity``, ``unit_column``), never from the words."""
    cells = []
    for body in bodies:
        m = _SIMPLE_CELL.match(body)
        res = lookup(m.group("rid"), found) if m is not None else None
        if m is not None and res is not None:
            cells.append((body, res, int(m.group("row")), _unquote_col(m.group("col"))))
    out: set[str] = set()
    for body, res, row, col in cells:
        if not is_quantity(res, col):
            continue
        at = unit_column(res, col)
        if at is None:
            continue
        unit = res.columns[at].casefold()
        if any(r is res and n == row and c.casefold() == unit for _, r, n, c in cells):
            out.add(" ".join(body.split()))
    return out


def _unit_follows(after: str, unit: str, found: Mapping[str, Result], today: dt.date) -> bool:
    """Whether the words right after a printed quantity say its unit already (the model's
    own word, or a reference printing it): "{{qty}} {{uom}}" or "{{qty}} CSE"."""
    m = re.match(r"[ \t]*\{\{(.*?)\}\}", after, re.S)
    if m is not None:
        try:
            got, _ = value_of(m.group(1), found, today)
        except RefError:
            return False
        return got.text is not None and _norm(got.text) == _norm(unit)
    return re.match(r"[ \t]+" + re.escape(unit) + r"(?![\w])", after, re.I) is not None


def value_of(body: str, found: Mapping[str, Result], today: dt.date
             ) -> tuple[Value, Optional[int]]:
    """One reference's value as the host computes it (a number with its currency and
    whether it is money, a date or text) and the decimal places it asks for (``| N``),
    unprinted: ``evaluate`` prints it into words, a made report places it (``report_layout``)."""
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
    return value, places


def results_named(body: str) -> list[str]:
    """The results (``sql://<id>``, ``doc://<id>``) a reference reads, in order, once each."""
    return list(dict.fromkeys(re.findall(_RID, str(body or ""))))


# A block the host prints whole (``ask_show``): every row of a result (or the rows a key
# names) as a table, or one row's record card.
_BLOCK_START = re.compile(r"^\s*(?:table|record)\s*\(")
_BLOCK = re.compile(rf"^\s*(?P<kind>table|record)\s*\(\s*{_REF_TOKEN}\s*(?:;(?P<cols>.*))?\)\s*$",
                    re.S)
_COL_ITEM = re.compile(rf"\s*(?P<c>{_COL})\s*(?:,|$)")
BLOCK_FORMS = ("a table is {{table(sql://<id>; <column>, <column>)}} and a record "
               "{{record(sql://<id>[<key>=<value>])}}")


@dataclass(frozen=True)
class BlockRef:
    kind: str                     # "table" or "record"
    rid: str                      # the result's whole id
    res: Result
    row: Optional[int]            # a record's row (resolved)
    sel: Optional[Selector]       # a table's filter (the rows a key names)
    columns: tuple[str, ...]      # a table's columns, as the result names them (none: all)

    @property
    def key(self) -> tuple:
        return (self.kind, self.rid, self.row, self.sel, self.columns)


def block(body: str, found: Mapping[str, Result]) -> Optional[BlockRef]:
    """The block a reference body asks for (None: it is no block form); one that does not
    resolve (no such result, column or row; a record named by no one row) is an error."""
    if not _BLOCK_START.match(body):
        return None
    m = _BLOCK.match(body)
    if m is None or m.group("col"):
        raise RefError(BLOCK_FORMS)
    rid = resolve(m.group("rid"), found)
    res = found[rid]
    sel = selector(m.group("sel")) if m.group("sel") else None
    row = int(m.group("row")) if m.group("row") else None
    if m.group("kind") == "record":
        if m.group("cols") is not None:
            raise RefError(BLOCK_FORMS)
        if sel is not None:
            row = res.one(sel, rid)
        elif row is None:
            raise RefError("a record card names its row: record(sql://<id>[<key>=<value>])")
        elif row not in res.rows:
            raise RefError(f"row {row} of {rid} was not shown to you (page it first)")
        return BlockRef("record", rid, res, row, None, ())
    if row is not None:
        raise RefError("a table prints a result or the rows a key names, never #row=N")
    if sel is not None:
        for k, _v in sel:
            res.col(k)
    cols: list[str] = []
    text = (m.group("cols") or "").strip()
    pos = 0
    while pos < len(text):
        c = _COL_ITEM.match(text, pos)
        if c is None or c.end() == pos:
            raise RefError(f"cannot read the columns {text!r}: name each as the result does, "
                           "separated by commas")
        name = res.columns[res.col(c.group("c"))]
        if name not in cols:
            cols.append(name)
        pos = c.end()
    return BlockRef("table", rid, res, None, sel, tuple(cols))


def canonical(text: str, events: Sequence[Mapping[str, Any]]) -> str:
    """``text`` (the answer as the model wrote it) with every reference to a result written
    the long way: its whole id, and a row named by key as the ``#row=N`` it names, so a
    reader of references by row (``ask_evidence``) finds the rows the answer stands on."""
    found = results(events)
    if not found or "{{" not in text:
        return text

    def one_ref(t: Any) -> str:
        try:
            rid = resolve(t.group("rid"), found)
        except RefError:
            return t.group(0)
        row = t.group("row")
        if t.group("sel"):
            try:
                row = str(found[rid].one(selector(t.group("sel")), rid))
            except RefError:
                return rid + t.group("sel") + (f".{t.group('col')}" if t.group("col") else "")
        return rid + (f"#row={row}" if row else "") + (f".{t.group('col')}" if t.group("col")
                                                        else "")

    return _REF.sub(lambda m: "{{" + _REF_TOKEN_RX.sub(one_ref, m.group(1)) + "}}", text)


# ----------------------------------------------------------------------------- render

@dataclass
class Rendered:
    text: str
    bad: list[str]       # references that did not resolve, with why
    untraced: list[str]  # typed figures no result or the person's words hold
    working: list[str] = field(default_factory=list)   # each printed figure and where it came from
    blocks: list[dict[str, Any]] = field(default_factory=list)   # the tables and cards printed


def render(text: str, events: Sequence[Mapping[str, Any]], asked: Sequence[str] = (),
           files: Sequence[str] = (), today: Optional[dt.date] = None, *,
           partial: bool = False, back: Optional[Backing] = None,
           blocks: Optional[Any] = None, stream: bool = False) -> Rendered:
    """``text`` (the Ask's answer) with every reference printed by the host, each value
    ``inert``. ``partial`` (a stream still being written): an unclosed reference at the end
    is held back, never shown half. ``blocks``: the printer of tables and record cards
    (``ask_show.Blocks``), given at the final render; a ``stream`` flush prints each one's
    short ``STREAM_HOLD`` instead."""
    today = today or dt.datetime.now(TZ).date()
    sums: list[str] = []
    shown: list[dict[str, Any]] = []
    printed, bad = print_refs(text, events, today, partial=partial, working=sums,
                              blocks=blocks, shown_blocks=shown, stream=stream, answer=True)
    # typed figures are read on the text outside the references (what the host printed
    # is the results' own)
    outside = _REF.sub(" ", text)
    back = back or backing(events, asked, files, today)
    return Rendered(printed, bad, typed(outside, back), sums, shown)


def source_of(body: str, found: Mapping[str, "Result"], events: Sequence[Mapping[str, Any]]
              ) -> str:
    """What the results a reference reads are: a document table by its document and sheet
    (``plx.read_document`` table:true), a statement result by its first statement words."""
    out = []
    for said in dict.fromkeys(re.findall(_RID, body)):
        rid = resolve(said, found) if lookup(said, found) is not None else said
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


def print_refs(text: str, events: Sequence[Mapping[str, Any]],
               today: Optional[dt.date] = None, *, partial: bool = False,
               results_only: bool = False,
               found: Optional[Mapping[str, "Result"]] = None,
               working: Optional[list[str]] = None,
               blocks: Optional[Any] = None,
               shown_blocks: Optional[list[dict[str, Any]]] = None,
               stream: bool = False, answer: bool = False,
               polish: bool = False,
               bare: Collection[str] = ()) -> tuple[str, list[str]]:
    """(``text`` with every reference printed from the session's results, the references
    that did not resolve with why): the one renderer of every session given the Ask's
    prompt (the Ask, autopilot drafts, jobs and the assistant, made documents).
    ``results_only``: only references to a result (``sql://``) are printed; any other
    double-brace text is left as written (a template's ``{{po_number}}`` field), and a table
    or record card does not resolve (it is printed in the answer, never into a file or a
    change). ``working`` (a list the caller keeps): each printed reference as "expression =
    value, from <what the result is>", so a figure the host computed can be checked by hand
    (``source_of``), once per distinct expression. ``blocks`` (``ask_show.Blocks``): prints
    each table and record card on lines of its own, its payload added to ``shown_blocks``;
    without it a ``stream`` flush prints each block's ``STREAM_HOLD`` (the final render
    prints it) and any other text lists it as a reference that does not resolve, never a
    hole. A block referenced inside a sentence (the words after it on its line carry the
    sentence on, ``_in_sentence``) never splits it: the words read ``BLOCK_POINTER`` there
    and the block is printed after the paragraph, several in the order referenced; one
    referenced at a sentence's or a line's end stands where it is. ``answer`` (the Ask's
    answer: markdown the app renders and the next turn reads back): the model's own words are polished first, piece by piece (``own``: the app's
    date style, ``presentation.shown_words``), and only then are the host's values put
    between them, each ``inert``: no pass over the whole answer ever runs after a value is
    in it, so no value, alone or with the words around it, is rewritten or decoded into
    markup, a table cell, a link or a reference. ``polish`` (a tool argument a person reads:
    ``_printed_args``): the model's words polished the same way, piece by piece
    (``shown_words``, no date restyling), and each value put in exactly as stored (a file
    or a message is no markdown of the app's: nothing ``inert`` would break); double-brace
    text that is no result's reference stays exactly as written."""
    today = today or dt.datetime.now(TZ).date()
    found = results(events) if found is None else found   # ``found``: read once by the caller
    if partial:
        text = _OPEN_TAIL.sub("", text)
    bad: list[str] = []
    pieces: list[str] = []
    after_block = False
    value: Optional[str] = None   # the value printed just before the words that follow
    pending: list[str] = []       # blocks referenced inside a sentence: after its paragraph

    def own(words: str, fenced: bool = False) -> str:
        """The model's own words as printed (an answer's or a ``polish`` argument's:
        polished before any value, the number-aware passes reading the value just before
        them, ``_after_value``; an answer's also in the app's date style)."""
        nonlocal value
        before, value = value, None
        if fenced:
            return shown_words(words) if answer else words
        words = display_numbers.display_text(words)
        if not (answer or polish):
            return words
        words = _after_value(before, words) if before else words
        if answer:   # a table rule of the model's is never the host's block mark
            words = not_host_rule(words)
        return shown_words(dated(words) if answer else words)

    def put(chunk: str) -> None:
        """Add printed text; the first words after a block start a paragraph of their own."""
        nonlocal after_block
        if after_block:
            rest = chunk.lstrip(" \t\n")
            if not rest:
                return
            chunk, after_block = "\n\n" + rest, False
        pieces.append(chunk)

    def place(*shown: str) -> None:
        """Blocks on lines of their own after what is printed so far, the blocks waiting
        for their paragraph's end (``pending``) first."""
        nonlocal after_block
        for one in (*pending, *shown):
            before = "".join(pieces).rstrip(" \t")
            gap = "" if not before or before.endswith("\n\n") else (
                "\n" if before.endswith("\n") else "\n\n")
            pieces[:] = [before + gap, one]
            after_block = True
        pending.clear()

    def words(chunk: str) -> None:
        """The model's words printed; a paragraph's end in them first prints the blocks
        referenced inside its sentences."""
        end = _PARAGRAPH_END.search(chunk) if pending else None
        if end is not None:
            put(own(chunk[:end.start()]))
            place()
            chunk = chunk[end.start():]
        put(own(chunk))

    for n, part in enumerate(_FENCE.split(text)):
        if n % 2:   # a fenced block (a chart's spec): left as written
            put(own(part, fenced=True))
            continue
        last = 0
        for m in _REF.finditer(part):
            words(part[last:m.start()])
            last = m.end()
            if results_only and not re.search(r"(?:sql|doc)://", m.group(1)):
                put(m.group(0))   # a template's own field: left as written, never polished
                continue
            if source_mark(m.group(1)) is not None:
                # nothing printed, and no space left before the punctuation that follows
                if pieces and part[m.end():m.end() + 1] in (".", ",", ";", ":", ")", "!", "?", "",
                                                            " ", "\t", "\n"):
                    pieces[-1] = pieces[-1].rstrip(" \t")
                continue
            try:
                held = block(m.group(1), found)
                if held is not None:
                    if results_only:
                        raise RefError("a table or record card is printed in the answer, "
                                       "never into a file or a change")
                    if blocks is None:
                        if not stream:
                            raise RefError("a table or record card is printed only in an "
                                           "Ask answer: write the rows or the record's facts "
                                           "as cell references")
                        put(STREAM_HOLD[held.kind])
                        continue
                    shown, payload = blocks.render(held)
                    if _in_sentence(part[m.end():]):
                        put(BLOCK_POINTER[held.kind])
                        pending.append(shown)
                    else:   # a block stands on lines of its own
                        place(shown)
                    if shown_blocks is not None:
                        shown_blocks.append(payload)
                    if working is not None:
                        line = (f"{' '.join(m.group(1).split())} = {payload.get('caption')}, "
                                f"from {source_of(m.group(1), found, events)}")
                        if line not in working:
                            working.append(line)
                    continue
                body = " ".join(m.group(1).split())
                shown, unit = evaluated(m.group(1), found, today, bare=body in bare)
                if unit and _unit_follows(part[m.end():], unit, found, today):
                    # the unit said once: the words beside it print it (live 12-06:
                    # "2 CSE CSE" from "{{qty}} {{quantity_unit}}")
                    shown = evaluated(m.group(1), found, today, bare=True)[0]
                if answer:
                    shown = inert(shown)
                put(shown)
                value = shown
                if working is not None:
                    line = f"{' '.join(m.group(1).split())} = {shown}, from " \
                           + source_of(m.group(1), found, events)
                    if line not in working:
                        working.append(line)
            except RefError as exc:
                bad.append(f"{{{{{m.group(1).strip()}}}}}: {exc}")
                put(UNRESOLVED)
        words(part[last:])
        place()   # the text's end (or a fence) ends the paragraph
    if after_block:
        pieces.append("\n")
    return "".join(pieces), bad


_PARAGRAPH_END = re.compile(r"\n[ \t]*\n")
# what carries a sentence on right after a reference on its line: closing or joining
# punctuation, a table cell's boundary, emphasis closing, or a word in lower case
_CARRIES_ON = re.compile(r"[ \t]*(?:[)\],;:.!?|*_\u2013\u2014-]|[a-z])")
_LEADING_REF = re.compile(r"[ \t]*\{\{(.*?)\}\}", re.S)


def _in_sentence(after: str) -> bool:
    """Whether the words right after a block's reference (``after``: the model's text from
    its end) carry its sentence on, on the same line, a source mark between them skipped:
    "(see {{table(...)}}): 63 are late". At a line's end, or before a new sentence, it is
    not."""
    m = _LEADING_REF.match(after)
    while m is not None and source_mark(m.group(1)) is not None:
        after = after[m.end():]
        m = _LEADING_REF.match(after)
    return bool(_CARRIES_ON.match(after))


def _after_value(value: str, words: str) -> str:
    """``words`` (the model's, right after a printed ``value``) with the polish's
    number-aware passes read as if the value stood before them: "{{n}} order(s)" is
    "1 order" or "2 orders", "{{p}} % done" is "5% done". The value itself is never
    rewritten: when a pass would change it, the words stay for the plain polish."""
    joined = SPACED_PERCENT.sub(r"\1%", counted_words(value + words))
    return joined[len(value):] if joined.startswith(value) else words


def _check(body: str, found: Mapping[str, Result], today: dt.date) -> None:
    """Raise when the reference ``body`` does not resolve (a block: checked, not printed)."""
    if source_mark(body) is not None:
        return
    if block(body, found) is None:
        evaluate(body, found, today)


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
                _check(m.group(1), found, today)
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
# the key under which ``rendering`` hands a document tool the session's own results (never
# taken from the model's arguments: it is replaced or removed on every call)
SESSION_RESULTS = "_plx_session_results"
REPORT_ARGS = ("layout", "page", "slides")   # filled by the document tool itself


# The tool arguments a person reads as prose (a message's subject and body, a change's
# title, reason or note, a made document's content, titles, summary, next steps and figure
# labels and notes, an edit's replacement text): the model's words in them are polished as
# an answer's are, piece by piece around the host's values (``print_refs`` ``polish``).
# Every other argument is an input a system matches or acts on exactly (an id, a handle,
# an address, a find text, a cell or field value, a status code, a statement, a filter,
# the person's own words to remember): rewriting one would change what the call does, so
# it gets its references printed and nothing else.
PROSE_ARGS = frozenset({"subject", "body", "title", "subtitle", "reason", "note", "notes",
                        "content", "summary", "next_steps", "label", "replace"})


def _printed_args(value: Any, found: Mapping[str, "Result"], bad: list[str],
                  prose: bool = False) -> Any:
    """``value`` (a tool's arguments) with every reference printed from ``found``, and the
    model's words polished in the arguments a person reads (``PROSE_ARGS``, by the key a
    text or a list of texts is under); each reference that does not resolve added to
    ``bad``."""
    if isinstance(value, str):
        if not prose and "{{" not in value:
            return value
        text, wrong = print_refs(value, (), results_only=True, found=found, polish=prose)
        bad += wrong
        return text
    if isinstance(value, list):
        return [_printed_args(v, found, bad, prose) for v in value]
    if isinstance(value, Mapping):
        return {k: _printed_args(v, found, bad, k in PROSE_ARGS) for k, v in value.items()}
    return value


def rendering(tool: Any) -> Any:
    """``tool`` (a session's ``LocalTool``: a write, a document, a proposal) with the
    references in its arguments printed from what the session's reads returned before the
    call is made (A2a): the file or change holds the host's figures, never ``{{...}}``, and
    the model's words polished where a person reads them (``PROSE_ARGS``), so what the
    answer shows of the file or change is what it holds. A reference that does not resolve
    refuses the call with each one named and why (no file or change with a hole); the tool
    itself is never called then."""
    from operating.agent_session import LocalTool

    def call(arguments: dict[str, Any], seen: Sequence[Mapping[str, Any]] = ()) -> Any:
        bad: list[str] = []
        found = results(seen)   # the results read once
        if isinstance(arguments, Mapping) and any(k in arguments for k in REPORT_ARGS):
            # a report's layout or designed page is filled by the tool from the same
            # results, its words and figures kept as references until then
            # (``report_layout``, ``report_page``); the session's results go with it under a
            # key only the host sets
            rest = {k: v for k, v in arguments.items()
                    if k not in (*REPORT_ARGS, SESSION_RESULTS)}
            printed = {**_printed_args(rest, found, bad),
                       **{k: arguments[k] for k in REPORT_ARGS if k in arguments},
                       SESSION_RESULTS: list(seen)}
        else:
            printed = _printed_args(arguments, found, bad)
            if isinstance(printed, dict):
                printed.pop(SESSION_RESULTS, None)
                if str((getattr(tool, "spec", None) or {}).get("name") or "") == "plx.make_document":
                    printed[SESSION_RESULTS] = list(seen)   # the document tool knows it is Ask's
        if bad:
            return {"ok": False, "error": REF_REFUSED, "references": bad,
                    "message": "these references do not resolve: write each from a result "
                               "of this session (run plx.sql first) and call again"}
        return tool.call(printed)
    return LocalTool(spec=tool.spec, call=call, sees_results=True)
