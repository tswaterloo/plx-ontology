"""What each source of an Ask answer backs, and where it was read (the answer's sources list).

For every source an answer lists (``evidence``: a record, an email, a file, a query result) the
app says three things: what it is (its own fields), why it was used, and its chain of custody.
This module gives the last two from what the answer itself kept, with no read and no model
call:

* ``backs``: the sentences of the answer the source backs, each with the figures and record
  numbers in it that the source holds. Which rows are the source: a query result is all of
  its rows; a search hit is the row carrying its citation; a record is every row that holds
  its number (the record number in its title). A sentence is backed when those rows hold one
  of its figures by the figure check's own test (``held_by``, the figure check's rule ``ask_inspect.sort_figures``: a value as read or
  rounded to the places printed, a column total, a row count of more than one row, a code as
  written), or, for a
  record, when the sentence names the record. A figure the rows hold only as the year of a
  date they hold does not, by itself, make a sentence backed (every dated row holds the
  year). A sentence several results or messages hold is given to those holding the most of
  its figures: one small number a result holds by chance (150 expired lots beside "59 of
  the 150 unmade batches") does not make it that sentence's source. A message backs a
  sentence only where it holds a record number the sentence names, and then only with
  figures no query result of the answer holds.
* ``facts``: the source's own cells the answer uses (``_facts``): each with its column, the
  value as the answer writes it, and whether it is a figure the answer quotes; the app writes
  the why line from them with the column's own label.
* ``read_in``: the positions in ``cited`` (the answer's results, each with its statement, its
  rows and when it was read) of the results whose rows are the source.

A source with neither is listed as read with nothing of the answer taken from it, never given a
reason it does not have. A figure no source holds is said by the figure check
(``inspect.not_found``), next to the figure list.
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional, Sequence

from operating.record_handles import record_key

LOG = logging.getLogger("operator_api.ask_backs")

_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
# a Markdown list item's own marker ("1.", "2)", "-"), which the sentence splitter gives as a
# span of its own: list syntax, never a sentence of the answer (12-09 walk: the marker "1."
# was backed by every source holding a 1, and the app marked it inside "the 1.25 rate")
_LIST_MARKER = re.compile(r"^\s*(?:\d+[.)]|[-*+])\s*$")


def figure_value(token: str) -> Optional[Decimal]:
    """The number a figure of an answer is (``12,040.5``, ``-640.6``); None for a code
    (``R-0433``) or a shorthand (``12K``), held only as written: ``ask_inspect.sort_figures``'s
    reading of a figure, which this module reads with and never changes."""
    from .ask_inspect import _PURE_NUM_RX
    t = str(token or "").strip()
    if not t or not _PURE_NUM_RX.match(t) or t[-1] in "KkMm":
        return None
    try:
        return Decimal(t.replace(",", ""))
    except InvalidOperation:
        return None


def held_by(token: str, back: Any, near: set[Decimal]) -> bool:
    """Whether rows read (``back``: ``ask_refs.Backing``; ``near``: its numbers as
    ``ask_inspect._build_rounded_back`` rounds them) hold the answer's figure ``token`` as
    the figure check holds it (``sort_figures``): a number as read or rounded to the places
    printed, a code as the rows write it."""
    t = str(token or "").strip()
    val = figure_value(t)
    if val is None:
        return t.lower() in (getattr(back, "codes", None) or set())
    return val in near or abs(val) in near


def _get(o: Any, k: str) -> Any:
    return o.get(k) if isinstance(o, Mapping) else getattr(o, k, None)


def _put(o: Any, k: str, v: Any) -> None:
    if isinstance(o, dict):
        o[k] = v
    else:
        setattr(o, k, v)


class _Rows:
    """One result: what each of its rows holds, and what all of them hold together."""

    def __init__(self, table: Any, *, sql: Optional[bool] = None) -> None:
        self.cols = [str(c) for c in _get(table, "columns") or []]
        self.rows = [list(r or []) for r in _get(table, "rows") or []]
        self.result = str(_get(table, "result") or "")
        self.view_cols = _view_columns(table)
        self.whole = self._read(self.rows, int(_get(table, "records") or len(self.rows)))
        self.each = [self._read([r], None) for r in self.rows]
        from . import ask_evidence
        names = [c.strip().lower() for c in self.cols]
        if self.result or _get(table, "query") or _get(table, "work") or _get(table, "measure"):
            sql = True
        # _cited unions all hit fields. A search hit has its own citation even
        # when another hit populated the handle column. SQL pages without
        # statements are identified by the answer's saved _sql_tables slots.
        self.search = sql is False and _get(table, "profile") is not None
        declared = ask_evidence._HANDLE_COLS | {"final_url", "url"}
        primary = "handle" if "handle" in names else None
        if not primary and declared.intersection(names) == {"record_handle"}:
            primary = "record_handle"
        self.keyed = not self.search and primary is not None
        fields = {primary} if self.keyed else declared
        self.identity = [(j, c) for j, c in enumerate(names) if c in fields]
        self.duplicate = len(self.identity) != len({c for _, c in self.identity})
        # A reference in a query (e.g. a related order) proves a read, not
        # ownership of the other columns. Legacy citation-only hits stay hits.
        legacy_hit = sql is None and [name for _, name in self.identity] == ["citation"]
        self.reference_only = not (self.keyed or self.search or legacy_hit)
        self.versions: dict[str, dict[str, list[int]]] = {}
        if self.identity:
            for i, row in enumerate(self.rows):
                for value in self.sources(row):
                    versions = self.versions.setdefault(record_key(value), {})
                    slots = versions.setdefault(value, [])
                    # A duplicate field cannot establish ownership. Its spelling
                    # must still prevent an older fallback from winning.
                    if not self.duplicate:
                        slots.append(i)

    def _read(self, rows: list[list[Any]], count: Any) -> Any:
        from . import ask_refs
        got: dict[str, Any] = {"columns": self.cols, "rows": rows}
        # a result's row count backs a figure that counts its rows; one row counts nothing
        # (it is the row itself), so its "1" never makes "1 kg" or "1%" that result's
        # (12-09 walk: a 1-row stock read backed every "1" in the answer)
        if count is not None and count != 1:
            got["row_count"] = count
        return ask_refs.backing([{"type": "tool_call", "name": ask_refs.SQL_TOOL,
                                  "result": got}], dated=False)

    def sources(self, row: list[Any]) -> list[str]:
        from . import ask_evidence
        values = [(name, row[j].strip()) for j, name in self.identity
                  if j < len(row) and isinstance(row[j], str) and row[j].strip()]
        if self.search:
            source = ask_evidence._mapping_handle(dict(values))
            return [source] if source else []
        return list(dict.fromkeys(value for _, value in values))

    def row(self, i: int) -> dict[str, Any]:
        return {c: (v if not isinstance(v, Mapping) else v.get("value")) for c, v in zip(self.cols, self.rows[i])}

    def naming(self, codes: set[str]) -> list[int]:
        return [i for i, back in enumerate(self.each) if back.codes & codes]


def _view_columns(table: Any) -> set[str]:
    """The columns of the business views a result reads (its ``work.views``, else its
    profile's): a result column not among them is a name the query made up (an alias)."""
    work = _get(table, "work")
    profile = _get(table, "profile")
    views = list(_get(work, "views") or []) or list(_get(profile, "views") or [])
    if not views:
        return set()
    try:
        from operating.pg import business_views as bv
    except Exception as error:  # noqa: BLE001 - every column then reads as the view's, logged
        LOG.warning("ask backs: view columns not read (%s)", type(error).__name__)
        return set()
    out: set[str] = set()
    for v in views:
        spec = bv.VIEWS.get(str(v).split(".")[-1].strip('"'))
        if spec is not None:
            out.update(c.name.lower() for c in spec.cols)
    return out


_CLAUSE_SPLIT = re.compile(r"\s*(?:[,;:·|]|\.\s|\s[—–]\s|\sand\s)\s*")
PHRASE_CHARS = 48


def _phrase(sentence: str, figure: str) -> Optional[str]:
    """The clause of ``sentence`` holding ``figure`` (its words name what the figure is, as
    the answer says it), when short; None when it is not short enough to stand alone."""
    from . import ask_refs
    plain = re.sub(r"\*\*|__|`", " ", ask_refs.signs(sentence))
    rx = re.compile(rf"(?<![\w.]){re.escape(ask_refs.signs(figure))}(?![\w]|[.,]\d)")
    for clause in _CLAUSE_SPLIT.split(plain):
        clause = re.sub(r"^(?:and|but|or)\s+", "", " ".join(clause.split()).strip(" ."), flags=re.I)
        if rx.search(clause) and len(clause) <= PHRASE_CHARS and re.search(r"[A-Za-z]{3}", clause):
            return clause
    return None


def _merged(backs: Sequence[Any]) -> Any:
    from . import ask_refs
    out = ask_refs.Backing()
    for b in backs:
        out.numbers |= b.numbers
        out.dates |= b.dates
        out.codes |= b.codes
    return out


def _shown(sentence: str) -> str:
    """A sentence of the answer as it reads: no emphasis marks; a table row as its cells."""
    s = sentence.strip()
    if s.startswith("|"):
        s = " · ".join(c.strip() for c in s.strip("|").split("|") if c.strip())
    s = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", s)
    return re.sub(r"\*\*|__|`", "", s).strip()


Sentence = tuple[str, list[str], Optional[list[str]], str, str]


def _sentences(text: str) -> list[Sentence]:
    """The answer's sentences holding a figure or code (the figure check's own tokenizer,
    ``typed``, against nothing held: every one, once, in order), each as (how it reads, its
    figures, a table row's cells, as written, where the app marks its sources: ``sentence``).

    The model's own sentence is marked where it ends; a table row the model wrote, after its
    first cell. A table or record card the host printed (``ask_show.regions``) is one unit:
    each of its rows backs as a row (its header holds the host's column names and its caption
    and note the host's counts, never the answer's figures), and the sources of all of them
    are marked once, at the model's sentence before it (the one that introduces it), else at
    the block's own caption line; with neither, the rows back with no mark in the text. A
    source is never marked on a cell of a host's table (12-05 walk: a mark on its header cell
    and on every row's label)."""
    from . import ask_refs, ask_show

    def one(raw: str, at: str) -> Optional[Sentence]:
        figs = ask_refs.typed(raw, ask_refs.Backing())
        if not figs:
            return None
        cells = ([c.strip() for c in raw.strip().strip("|").split("|") if c.strip()]
                 if raw.lstrip().startswith("|") else None)
        return (_shown(raw), figs, cells, raw.strip(), at)

    out: list[Sentence] = []
    before = ""   # the model's last sentence so far
    for caption, part in ask_show.regions(text):
        if caption is None:
            for a, b in ask_refs.sentence_spans(part):
                raw = part[a:b]
                if _TABLE_RULE.match(raw) or _LIST_MARKER.match(raw):
                    continue
                if not raw.lstrip().startswith("|"):
                    before = raw.strip()
                got = one(raw, raw.strip())
                if got is not None:
                    out.append(got)
            continue
        lines = part.split("\n")
        at = before or (lines[0].strip() if lines[0].strip().startswith(ask_show.HOST_MARK)
                        else "")
        for i, line in enumerate(lines):
            header = i + 1 < len(lines) and ask_refs.HOST_RULE.fullmatch(lines[i + 1].strip())
            if not line.lstrip().startswith("|") or _TABLE_RULE.match(line) or header:
                continue
            got = one(line, at)
            if got is not None:
                out.append(got)
    return out


def _quoted(sentence: Sentence, figs: Sequence[str]) -> str:
    """What of a sentence a source backs: a table row as its first cell (what the row is) and
    the cells holding the source's figures (the row's other cells are other sources'), any
    other sentence as written."""
    from . import ask_refs
    shown, _all, cells, _raw, _at = sentence
    if not cells:
        return shown
    want = [ask_refs.signs(f).lower() for f in figs]
    # the row's first cell says what the row is; then the cells holding the source's figures
    kept = [c for i, c in enumerate(cells)
            if i == 0 or any(w in ask_refs.signs(c).lower() for w in want)]
    return _shown("| " + " | ".join(kept) + " |")


def threads(backend: Any, reader: Any, answers: Sequence[Any]) -> None:
    """Each email source of ``answers`` with its ``thread`` (the conversation its message is
    in, ``emails.thread``; else the message id its copies share), read once for all of them
    as ``reader`` through their own door, so the list says one thread once. A message the
    reader's door does not return keeps no thread (listed on its own); a failed read is
    logged and every message stays listed on its own."""
    items = [it for a in answers for it in (_get(a, "evidence") or [])
             if str(_get(it, "handle") or "").startswith("graph-mail://")]
    handles = sorted({str(_get(it, "handle")) for it in items})
    if not handles:
        return
    from . import insights
    listed = ", ".join("'" + h.replace("'", "''") + "'" for h in handles)
    try:
        got = insights.read_sql(backend, reader, "SELECT handle, thread, message_id FROM emails "
                                                 f"WHERE handle IN ({listed})")
    except Exception as error:  # noqa: BLE001 - each message listed on its own, said in the log
        LOG.warning("ask backs: email threads not read (%s)", type(error).__name__)
        return
    cols = [str(c) for c in got.get("columns") or []]
    at = {c: i for i, c in enumerate(cols)}
    key: dict[str, str] = {}
    for row in got.get("rows") or ():
        cells = row.get("cells") if isinstance(row, Mapping) else row
        if not isinstance(cells, (list, tuple)) or "handle" not in at:
            continue

        def cell(name: str) -> str:
            v = cells[at[name]] if name in at and at[name] < len(cells) else None
            v = v.get("untrusted_text", v.get("value")) if isinstance(v, Mapping) else v
            return str(v or "").strip()
        k = cell("thread") or cell("message_id")
        if k:
            key[cell("handle")] = k
    for it in items:
        k = key.get(str(_get(it, "handle")))
        if k:
            _put(it, "thread", k)


def _citing(tables: Sequence[_Rows], handle: str) -> Optional[dict[int, list[int]]]:
    """All rows for one spelling across the answer. None means no identity was
    found. An empty dict means ambiguity, which must not fall back to a title."""
    if not handle or handle.startswith("sql://"):
        return None
    key = record_key(handle)
    versions: dict[str, dict[int, list[int]]] = {}
    for k, table in enumerate(tables):
        for value, rows in table.versions.get(key, {}).items():
            matches = versions.setdefault(value, {})
            if rows:
                matches[k] = rows
    if not versions:
        return None
    if handle in versions:
        return versions[handle]
    return next(iter(versions.values())) if len(versions) == 1 else {}


def _own_title(it: Any, tables: Sequence[_Rows], matched: dict[int, list[int]]) -> None:
    """A record titled by another record's number (a kept "Lot R-0433": its item's code)
    titled by its own (``ask_evidence.record_number``), as the row carrying its handle holds
    it: "Lot 14780-14781 · R-0433". Left as it is when no such row holds its own number."""
    from . import ask_evidence
    handle = str(_get(it, "handle") or "")
    title = str(_get(it, "title") or "")
    kind = str(_get(it, "kind") or "")
    if not handle or handle.startswith("sql://") or not kind:
        return
    for k, t in enumerate(tables):
        if not t.keyed:
            continue
        for i in matched.get(k, []):
            row = t.row(i)
            number, of = ask_evidence.record_number(kind, row)
            own = ask_evidence._own_number(kind, row)
            if not own and not (of and number is None):
                continue        # the row says nothing of its own number
            new = ask_evidence._title_for(handle, kind, row, number=number, of=of)
            if (own and own.lower() not in title.lower()) or (not own and new != title):
                _put(it, "title", new)
            return


def backs(answer: Any) -> None:
    """``answer`` (a payload or a kept turn's dict) with each evidence item's ``backs`` and
    ``read_in`` set, in place (module docstring). Logged and left without them when it
    cannot be worked out; nothing else of the answer changes."""
    items = _get(answer, "evidence") or []
    if not items:
        return
    try:
        _backs(answer, items)
    except Exception as error:  # noqa: BLE001 - the list shows the sources without a trail
        LOG.warning("ask backs: not worked out (%s)", type(error).__name__)


def _backs(answer: Any, items: Sequence[Any]) -> None:
    from . import ask_inspect, ask_queries, ask_refs, ask_refs_figures
    # Do not infer the source system from title wording. _own_title checks row identity.
    sentences = _sentences(str(_get(answer, "direct_answer") or ""))
    # A missing legacy provenance vector is different from an explicitly empty one.
    cited = _get(answer, "cited") or []
    slots = _get(answer, "_sql_tables")
    known = isinstance(slots, (tuple, list)) and all(
        type(i) is int and 0 <= i < len(cited) for i in slots)
    sql_slots = set(slots) if known else set()
    tables = [_Rows(t, sql=k in sql_slots if known else None) for k, t in enumerate(cited)]
    claims: list[tuple[Any, bool, dict[int, list[str]]]] = []
    reads: list[list[int]] = []
    uses: list[tuple[list[tuple[int, int]], set[str]]] = []
    for it in items:
        handle = str(_get(it, "handle") or "").strip()
        matched = _citing(tables, handle)
        if matched:
            _own_title(it, tables, matched)
        # a record's number is in its title (before " · ", where a title says what the record
        # is of: "Lot 14780-14781 · R-0433"); a query result's title names no record
        # read with the answer's own tokenizer, so "14780-14781" is the "14780" and "14781"
        # the answer's sentences hold
        own_part = str(_get(it, "title") or "").split(" \u00b7 ", 1)[0]
        codes = set() if handle.startswith("sql://") else (
            {c.lower() for c in ask_refs_figures._CODE.findall(own_part)}
            | {c.lower() for c in ask_refs.typed(own_part, ask_refs.Backing())})
        read_in: list[int] = []
        held_backs: list[Any] = []
        used: list[tuple[int, int]] = []
        record = False
        if handle.startswith("sql://"):
            saved = ask_queries.saved_row(handle)
            for k, t in enumerate(tables):
                if saved and t.result == saved[0] and saved[1] < len(t.each):
                    read_in.append(k)
                    held_backs.append(t.each[saved[1]])
                    used.append((k, saved[1]))
                elif t.result == handle:
                    read_in.append(k)
                    held_backs.append(t.whole)
                    used.extend((k, i) for i in range(len(t.rows)))
        else:
            # Only genuinely unkeyed results can support number-based attribution.
            # Conflicting versions or duplicate identity columns withhold that fallback.
            cited_rows = matched is not None
            own_rows = any(tables[k].keyed for k in matched or {})
            for k, t in enumerate(tables):
                rows = (matched or {}).get(k, [])
                if codes and not cited_rows and not t.identity and not t.search:
                    rows = t.naming(codes)
                    record = record or bool(rows)
                if rows:
                    read_in.append(k)
                    if matched and t.reference_only:
                        continue
                    held_backs.extend(t.each[i] for i in rows)
                    used.extend((k, i) for i in rows)
            record = record or own_rows or not cited_rows
        back = _merged(held_backs)
        near, _ = ask_inspect._build_rounded_back(back.numbers)
        dated = {Decimal(p) for (_m, d, y) in back.dates for p in (d, y) if p}
        found: dict[int, list[str]] = {}
        for n, (_shown_text, figs, _cells, _raw, _at) in enumerate(sentences):
            names = [f for f in figs if f.lower() in codes]
            # a day or year the rows hold only as part of a date is that date, not a figure
            held = [f for f in figs if f not in names and held_by(f, back, near)
                    and not (figure_value(f) is not None
                             and abs(figure_value(f) or 0) in dated)]
            if record:
                # a record backs the sentences that name it, with the numbers its rows hold
                # there (another record's number in the same row is that record's)
                if names:
                    found[n] = [f for f in figs if f in names or (
                        f in held and figure_value(f) is not None)]
            elif held and (handle.startswith("sql://") or any(
                    figure_value(f) is None for f in held)):
                # a query result by the figures its rows hold; a message only where it holds
                # a record number the sentence names (its text holds many small numbers)
                found[n] = held
        claims.append((it, record, found))
        reads.append(read_in)
        uses.append((used, codes))
    # a sentence held by several results or messages is theirs that hold the most of its
    # figures (a single small number one result holds by chance is not its source); a
    # record that names it keeps it
    # a message (free text) backs a sentence only with figures no query result of the
    # answer holds: a number a result holds is the result's, and a message's text holds
    # many small numbers that are not the figure
    by_result: dict[int, set[str]] = {}
    for it, record, found in claims:
        if str(_get(it, "handle") or "").startswith("sql://"):
            for n, figs in found.items():
                by_result.setdefault(n, set()).update(figs)
    for it, record, found in claims:
        if record or str(_get(it, "handle") or "").startswith("sql://"):
            continue
        for n in list(found):
            found[n] = [f for f in found[n] if f not in by_result.get(n, set())]
            if not found[n]:
                del found[n]
    best: dict[int, int] = {}
    for _it, record, found in claims:
        if not record:
            for n, figs in found.items():
                best[n] = max(best.get(n, 0), len(figs))
    for (it, record, found), read_in, (used, codes) in zip(claims, reads, uses):
        kept = [n for n in sorted(found) if record or len(found[n]) == best.get(n, 0)]
        got = [{"text": _quoted(sentences[n], found[n]), "figures": found[n],
                "sentence": sentences[n][4]} for n in kept]
        handle = str(_get(it, "handle") or "")
        rows: list[int] = []
        # never a fact the title already says (its number, and what it is of)
        said = str(_get(it, "title") or "")
        titled = codes | ({c.lower() for c in ask_refs.typed(said, ask_refs.Backing())}
                          if not handle.startswith("sql://") else set())
        facts = _facts(tables, used, [(sentences[n][3], found[n]) for n in kept], titled,
                       grouped=handle.startswith("sql://"), rows_out=rows)
        if ask_queries.rid_of(handle) and rows and _get(it, "open_url"):
            # a query result opens at the rows the answer's figures came from: their records
            from urllib.parse import quote
            _put(it, "open_url", "/source?handle=" + quote(
                f"{handle}#rows={','.join(str(r) for r in rows)}", safe=""))
        if not isinstance(it, dict):     # a payload's item: its own model, as sent
            from .models import EvidenceBack, EvidenceFact
            got = [EvidenceBack(**g) for g in got]
            facts = [EvidenceFact(**f) for f in facts]
        _put(it, "backs", got)
        _put(it, "facts", facts)
        _put(it, "read_in", read_in)


def _facts(tables: Sequence["_Rows"], used: Sequence[tuple[int, int]],
           backed: Sequence[tuple[str, list[str]]], own: set[str], *,
           grouped: bool = False, rows_out: Optional[list[int]] = None
           ) -> list[dict[str, Any]]:
    """The source's own facts the answer uses, from the rows that are the source: each cell
    holding a figure of a sentence it backs (shown as the answer writes the figure, with the
    unit the answer writes after it when the row holds that unit), then each cell whose text
    or date the sentence says (a status, a name, a day). By column, once each; never the
    source's own number (its title says it). ``label``: the row's first cell, for a result's
    rows that differ only by it (a grouped count), else empty."""
    from . import ask_refs, ask_refs_figures
    from .ask_inspect import _build_rounded_back
    if not backed:
        return []
    text = " ".join(s for s, _f in backed)
    plain = ask_refs.signs(text).lower()
    figs = list(dict.fromkeys(f for _s, fs in backed for f in fs if f.lower() not in own))
    days = ask_refs_figures._dates_in(text)
    out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    # a query result's rows that differ by their first cell (a grouped count) name their
    # figures by it; a record's rows never do
    multi = grouped and len({k for k, _i in used}) == 1 and len(used) > 1

    def add(col: str, value: str, figure: bool, label: str = "",
            phrase: Optional[str] = None) -> None:
        # once per column, once per value, and a grouped result's row once
        keys = {(label, col), ("v", label, value)} | ({("row", label)} if label else set())
        if keys & seen or (phrase and ("p", phrase) in seen):
            return
        seen.update(keys | ({("p", phrase)} if phrase else set()))
        out.append({"column": col, "value": value, "figure": figure, "label": label,
                    "phrase": phrase})
        if figure:
            rows_used.append(at_row)
    rows_used: list[int] = []
    at_row = -1
    for k, i in used:
        at_row = i
        t = tables[k]
        row = t.rows[i]
        texts = [ask_refs._plain(c) for c in row]
        first = str(texts[0]) if texts and texts[0] is not None else ""
        for j, cell in enumerate(texts):
            if cell is None or j >= len(t.cols):
                continue
            col = t.cols[j]
            value = str(cell).strip()
            if not value or value.lower() in own:
                continue
            one = ask_refs.Backing()
            one.read(value)
            n = ask_refs._number(value)
            if n is not None:
                one.numbers.update({n, abs(n)})
            near, _ = _build_rounded_back(one.numbers)
            # a number is the cell's whole value (a number inside a name or a note is not
            # the figure); a code may sit in a list of codes
            hit = next((f for f in figs if held_by(f, one, near)
                        and (figure_value(f) is None or n is not None)), None)
            if multi and j == 0:
                continue        # a grouped result's row key: the label of its figures
            label = first.replace("_", " ") if multi and first else ""
            if hit is not None:
                shown = hit
                at = plain.find(ask_refs.signs(hit).lower())
                after = plain[at + len(hit):at + len(hit) + 8] if at >= 0 else ""
                held_unit = next((str(u).strip().lower() for u in texts if u is not None
                                  and 0 < len(str(u).strip()) <= 4 and str(u).strip().isalpha()
                                  and after.lstrip().startswith(str(u).strip().lower())), "")
                # the unit as the answer writes it
                unit = after.lstrip()[:len(held_unit)] if held_unit else ""
                said_in = next((s_ for s_, fs in backed if hit in fs), text)
                alias = bool(t.view_cols) and col.lower() not in t.view_cols
                # a name the query made up says nothing: the answer's own clause names the
                # figure, or the fact is left out
                phrase = _phrase(said_in, hit) if alias else None
                if alias and phrase is None:
                    continue
                # a zero is a fact only where the answer says what is zero (its column's
                # words, or the answer's clause, next to it), never one of many zero cells
                if figure_value(hit) == 0:
                    words = [w for w in col.lower().split("_") if len(w) >= 3 and w.isalpha()]
                    near_zero = (phrase or "").lower() if phrase else plain
                    if not words or not all(w in near_zero for w in words):
                        continue
                add(col, f"{shown} {unit}".strip(), True, label, phrase)
                continue
            day = ask_refs._as_date(value)
            if day is not None:
                if (day.month, day.day, day.year) in days or (day.month, day.day, None) in days:
                    if not (t.view_cols and col.lower() not in t.view_cols):
                        add(col, f"{day.day} {ask_refs.MONTHS[day.month - 1]}", False, label)
                continue
            if n is None and len(value) >= 3 and any(ch.isalpha() for ch in value) \
                    and len(value) <= 40 and value.lower() in plain \
                    and not (t.view_cols and col.lower() not in t.view_cols):
                add(col, value, False, label)
    # the figures first, as the answer orders them; then the other fields
    order = {f: x for x, f in enumerate(figs)}
    if rows_out is not None:
        rows_out.extend(dict.fromkeys(rows_used))
    return sorted(out, key=lambda f: (not f["figure"],
                                      order.get(f["value"].split(" ")[0], len(order))))

