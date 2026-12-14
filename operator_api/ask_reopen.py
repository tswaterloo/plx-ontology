"""A kept Ask answer's query results (``sql://``) checked against the reader's access NOW,
when the answer is opened again (``kept_turns``, an Ask draft's card).

The answer was read through the reader's permission door; its digest (``door_mark``) is kept
with the answer (``_door_mark``) and with each result it cites (the query store,
``ask_queries``). The digest moves with every rebuild that adds access classes, with the
revocation epoch, the hidden documents and the people-exclusion stamp (the owner's door had
19 marks in 3 days, 2026-12-03), so a mark that differs says only "something may have
changed", never what. Withholding on that alone withheld every saved chat (12-03 walk). Here,
a result whose kept mark differs from the reader's live one is decided again:

0. the mark's parts were kept with the answer and access has only widened since (new
   classes, new Teams chats: ``ask_reopen_door.widened``), or the reader is a full reader
   now (the owner's door, nothing kept out: ``ask_reopen_door.full_reader``): it opens
   as it is, nothing read again; else
1. when the reader's door keeps nothing out of the curated business views the statement
   reads (``keeps_out`` below), it opens without a read; else its statement is read again as the reader, through the door they have now
   (``insights.read_sql``: plx.sql, every row). Refused there: the turn is withheld
   (``REFUSED``); not readable for another reason: withheld, said so (``UNREAD``);
2. every row the answer kept for it is still returned to them (same columns, same values):
   the turn opens, marked re-checked (``RECHECKED``);
3. some kept row is not returned now: the data moved (a balance paid, days overdue grew)
   or the reader's access narrowed; with the door keeping something out (or a table whose
   own settings this cannot see: communications, generic) it is withheld (``MOVED`` /
   ``UNDECIDED``). ``keeps_out`` is False only when the door holds every class with rows
   in the views read, hides no document-resolved row, masks no cell and refuses no view.

A statement naming a view refused to every reader now (its rows carry a mark its masks do
not cover yet: a views rebuild, ``door.reader_scope``) is not read and not opened: the turn
says it is updating (``UPDATING``), never that a source is closed to the reader, and is
asked again after ``FAILED_KEPT_SECONDS``.

A row the answer read without its record's handle (``record://<view>/<number>``,
``row_identity``) is a row of one of its query results, shown as the result read it: it is
decided as that result. Every cited table whose statement names the row's view is
re-checked with the rest (above); a row no cited statement names withholds the turn
(``NOT_KEPT``). (12-05: these rows went to the record read policy, which knows no such
handle, and every turn citing one said "A source of this answer is no longer open to you":
33 of the owner's 536 kept turns and a staff reader's.)

Answers kept before the store (2026-12-02) name no result on their cited tables: their
``sql://`` handles are re-checked through every table of the answer that names none (the
answer lists every result it read, ``cited_more`` 0). A result kept for another reader, or
one no store row or table can stand for (unless the reader is a full reader now),
withholds the turn (``NOT_KEPT``). Every reason
is one plain line; the app offers to ask the question again.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import threading
import time
from collections import Counter, OrderedDict
from typing import Any, Mapping, Optional, Sequence

from . import ask_queries as aq
from .ask_reopen_door import (door_of, full_reader, kept_out, kept_parts, moved, parts_now,
                               widened)

LOG = logging.getLogger("operator_api.ask_reopen")

RECHECKED = "Re-checked against your access now."
REOPEN_SECONDS = 4.0        # a page request's time for all re-checks (``Budget``)
CHECK_SECONDS = 2.0         # one re-read or host re-open at most
FAILED_KEPT_SECONDS = 300   # an unread or undecided re-check is remembered this long
SOURCE_CLOSED = "A source of this answer is no longer open to you."
UNDECIDED = ("Whether this answer's sources are still open to you could not be checked just "
             "now.")
NOT_KEPT = ("A result this answer read was not kept with it, so it cannot be checked against "
            "your access now.")
REFUSED = "A result this answer read can no longer be read with your access."
UNREAD = ("A result this answer read could not be read again just now, so it could not be "
          "checked against your access.")
MOVED = ("A result this answer read comes back differently for you now, and your access "
         "keeps some of what it reads from you, so it is not shown.")
UPDATING = ("A table this answer read is being updated just now, so it cannot be checked "
            "against your access yet. Open it again in a few minutes.")
REASONS = frozenset({SOURCE_CLOSED, UNDECIDED, NOT_KEPT, REFUSED, UNREAD, MOVED, UPDATING})
# what a re-read must POSITIVELY show to withhold a person's OWN kept answer (tiles, 12-09; a
# reopened own chat, ``withheld_own``): a cited source closed to them, a result refused to
# them, a result that reads differently under access that keeps rows from them. Slow, unread,
# undecided, not kept, a table being rebuilt: shown.
LOST = frozenset({SOURCE_CLOSED, REFUSED, MOVED})


def not_rechecked(at: Any) -> str:
    """The quiet note on an own answer shown without a fresh access check (``withheld_own``)."""
    when = f" as of {str(at)[:16].replace('T', ' ')}" if at else ""
    return f"Shown as it was answered{when}; not re-checked against your access just now."


def reason(held: Any) -> str:
    """The one line a withheld turn says: the decision's own reason, or (a decision that
    gave no sentence of ours) that a source is no longer open."""
    return held if isinstance(held, str) and held in REASONS else SOURCE_CLOSED


def _own_table(answer: Mapping[str, Any], handle: str) -> Optional[Mapping[str, Any]]:
    for t in answer.get("cited") or ():
        if isinstance(t, Mapping) and t.get("result") == handle:
            return t
    return None


def saved_result(backend: Any, reader: Any, handle: str, answer: Mapping[str, Any], *,
                 shared_owner_key: Optional[str] = None, snapshots: Sequence[str] = ()
                 ) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """(what the answer read for ``handle``, None) : its statement, the rows it kept (the
    store's and the answer's own cited table's) and the door mark it was read under (the
    store's for that result, else the answer's; ALWAYS ``None`` when ``shared_owner_key``
    is set so an owner's door mark can never bypass the recipient's own access check).
    (None, a reason) when it was kept for another reader (``NOT_KEPT``) or the store
    cannot be read (``UNDECIDED``); (None, None) when neither the store nor the answer's
    tables name it (``check`` decides)."""
    rid = aq.rid_of(handle)
    if rid is None:
        return None, None
    kept = None
    try:
        store = aq.store_for(backend)
        kept = store.get(rid) if store is not None else None
    except (OSError, sqlite3.Error) as error:
        LOG.error("ask reopen: the query store could not be read (%s: %s)",
                  type(error).__name__, error)
        return None, UNDECIDED
    expected_reader = shared_owner_key or getattr(reader, "key", None)
    if kept is not None and kept.get("reader") != expected_reader:
        return None, NOT_KEPT
    own = _own_table(answer, handle)
    if shared_owner_key is not None and own is not None and kept is not None:
        # The recipient sees the answer's own table. A conflicting stored
        # statement cannot authorize it, even for a full view reader.
        if own.get("query") is not None and own.get("query") != kept["statement"]:
            return None, NOT_KEPT
    if snapshots:
        if (kept is None or own is None or not kept.get("door_mark")
                or own.get("query") != kept["statement"]
                or own.get("columns") != kept["columns"]
                or own.get("rows") != kept["rows"]
                or own.get("as_of") != kept.get("as_of")):
            return None, NOT_KEPT
        for snapshot in snapshots:
            row = aq.saved_row(snapshot)
            if (not row or row[0] != handle
                    or aq._row_handle(kept, row[1], row[2]) != snapshot):
                return None, NOT_KEPT
    statement = kept["statement"] if kept is not None else (own or {}).get("query")
    if not isinstance(statement, str) or not statement.strip():
        return None, None
    tables = [_table(t) for t in (kept, own) if isinstance(t, Mapping)]
    # On a shared thread, never trust the owner's door_mark: force re-check under recipient's door.
    mark = None if shared_owner_key else ((kept or {}).get("door_mark") or answer.get("_door_mark"))
    return {"statement": statement, "tables": tables,
            "door_mark": mark if isinstance(mark, str) and mark else None}, None


def _table(t: Mapping[str, Any]) -> tuple[list[Any], list[Any], int]:
    """(columns, the rows kept, how many rows the result had: ``records``, the whole
    result's count, where the answer kept only the page it showed)."""
    rows = list(t.get("rows") or [])
    try:
        records = int(t.get("records") or 0)
    except (TypeError, ValueError):
        records = 0
    return list(t.get("columns") or []), rows, max(records, len(rows))


def _unnamed_tables(answer: Mapping[str, Any]) -> Optional[list[dict[str, Any]]]:
    """Every result the answer read whose table does not name its result (answers kept
    before tables carried ``result``: the evidence cites ``sql://`` handles no table
    names), as saved results; None when the answer did not list every result it read
    (``cited_more``) or a table without a result has no statement."""
    if answer.get("cited_more"):
        return None
    out = []
    for t in answer.get("cited") or ():
        if not isinstance(t, Mapping) or t.get("result"):
            continue
        if not isinstance(t.get("query"), str) or not t["query"].strip():
            return None
        mark = answer.get("_door_mark")
        out.append({"statement": t["query"],
                    "tables": [_table(t)],
                    "door_mark": mark if isinstance(mark, str) and mark else None})
    return out


def _same_record(cell: Any) -> Any:
    """A cell as compared by ``_contained``: a record handle (``scheme://...``) as the record
    it names, anything else as it is."""
    if isinstance(cell, str) and "://" in cell and " " not in cell:
        from operating.record_handles import record_key
        return record_key(cell)
    return cell


def _contained(columns: Sequence[Any], rows: Sequence[Any], now_columns: Sequence[str],
               now_rows: Sequence[Sequence[Optional[str]]], *, exact: bool = False) -> bool:
    """Every kept row is among the rows read now (each once, by column name). A cell that is
    a record handle is compared as the record it names (``record_handles.record_key``):
    a load that moves the data version (the 12-05 Portal load moved every Portal handle's;
    418 of 1,042 kept results hold such handles) is not a row gone."""
    if exact:
        # A raw join can project two columns with the same label. Check each
        # by position and compare the actual values, including versions.
        if list(columns) != list(now_columns) or any(len(r) != len(columns) for r in now_rows):
            return False
        have = Counter(tuple(r) for r in now_rows)
    else:
        at = {c: i for i, c in enumerate(now_columns)}
        if any(str(c) not in at for c in columns):
            return False
        pick = [at[str(c)] for c in columns]
        have = Counter(tuple(_same_record(r[i] if i < len(r) else None) for i in pick)
                       for r in now_rows)
    for row in rows:
        cells = row.get("cells") if isinstance(row, Mapping) else row
        if not isinstance(cells, (list, tuple)) or len(cells) != len(columns):
            return False
        key = tuple(aq._cell(c) if exact else _same_record(aq._cell(c)) for c in cells)
        if have[key] <= 0:
            return False
        have[key] -= 1
    return True


def keeps_out(backend: Any, reader: Any, statement: str) -> Optional[bool]:
    """Whether the reader's door now keeps anything out of what ``statement`` reads: True
    (some row or cell, a refused view), False (nothing: every relation of plx.sql's schema
    it names is a curated business view, and the door holds every class with rows in them,
    hides no document-resolved row and masks no cell), None (not decidable: no decided
    door, a communications or generic table, nothing named, the store not readable).

    The relations are the guarded schema's own (``sql_views.guarded_schema``: the only
    thing plx.sql's role can read), named as plx.sql names the views it read (a whole
    word), so a name used as an alias only counts it too (the safe side)."""
    got = door_of(backend, reader)
    if got is None:
        return None
    decided, dsn, _comms = got
    from operating.page_reads import pool_for
    try:
        with pool_for(dsn).connection() as pg:
            with pg.transaction():
                pg.execute("SET TRANSACTION READ ONLY")
                named = _curated(_relations(pg), statement)
                if named is None:
                    return None
                return kept_out(pg, decided, named)
    except Exception as error:  # noqa: BLE001 - not decidable: said by None, logged
        LOG.warning("ask reopen: what the door keeps out was not read (%s: %s)",
                    type(error).__name__, error)
        return None


def _relations(pg: Any) -> set[str]:
    """Every relation and function of plx.sql's guarded schema (all its role can read)."""
    from operating.pg import sql_views
    return {n for (n,) in pg.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace s ON s.oid = "
        "c.relnamespace WHERE s.nspname = %s UNION SELECT p.proname FROM pg_proc "
        "p JOIN pg_namespace s ON s.oid = p.pronamespace WHERE s.nspname = %s",
        (sql_views.guarded_schema(), sql_views.guarded_schema())).fetchall()}


def _curated(names: set[str], statement: str) -> Optional[list[str]]:
    """The relations of ``names`` that ``statement`` names (a whole word, so an alias that
    is a view's name counts too: the safe side), when each is a curated business view
    whose rows the door decides by access class alone (no communications or generic table:
    ``business_views.VIEWS``, no ``fill``); None otherwise (nothing named included)."""
    from operating.pg import business_views as bv
    named = sorted(n for n in names if re.search(rf"\b{re.escape(n)}\b", statement, re.I))
    if not named or any(n not in bv.VIEWS or bv.VIEWS[n].fill for n in named):
        return None
    return named


def curated_only(backend: Any, reader: Any, statements: Sequence[str]) -> bool:
    """Whether every one of ``statements`` reads only curated business views (``_curated``),
    whose rows and cells two readers see alike exactly when their doors' access marks are
    alike (``door.access_mark``: the classes, column allow-lists, hidden documents and
    revocation epoch). False on any doubt (no door, the store unread, none given)."""
    got = door_of(backend, reader)
    if got is None or not statements:
        return False
    from operating.page_reads import pool_for
    try:
        with pool_for(got[1]).connection() as pg:
            with pg.transaction():
                pg.execute("SET TRANSACTION READ ONLY")
                names = _relations(pg)
    except Exception as error:  # noqa: BLE001 - not decidable: False, logged
        LOG.warning("ask reopen: the guarded schema was not read (%s: %s)",
                    type(error).__name__, error)
        return False
    return all(_curated(names, str(s)) is not None for s in statements)


def recheck(backend: Any, reader: Any, saved: Mapping[str, Any],
            seconds: float = CHECK_SECONDS, *, shared_raw: bool = False) -> Optional[str]:
    """None when the result opens to the reader now (module docstring, steps 1-3); else
    the reason it does not. ``seconds``: the re-read's time (a page is waiting on it); past
    it the result was not read (``UNREAD``).

    The answer's words may count or total the WHOLE result (``records`` rows) where it kept
    only the page it showed: then the re-read must return as many rows as it had, beside
    every kept row (a narrowed reader who still gets the shown page would otherwise reopen
    an answer shaped by rows they can no longer read)."""
    from . import insights
    from .errors import UserFacing
    got = door_of(backend, reader)
    if got is not None and names_any(saved["statement"], got[0].get("refused") or ()):
        return UPDATING      # refused to every reader now: a rebuild, not their access
    # Curated view grants cannot establish access to raw rows in a mixed query.
    keeps = None if shared_raw else keeps_out(backend, reader, saved["statement"])
    if keeps is False:
        return None          # every row of what it reads is theirs now: nothing to read
    try:
        again = insights.read_sql(backend, reader, saved["statement"], seconds=seconds)
    except UserFacing as error:
        LOG.info("ask reopen: a kept result was not read again (%s)", error.code)
        return REFUSED if error.code == "insight_withheld" else UNREAD
    columns = [str(c) for c in again.get("columns") or []]
    if shared_raw:
        from .simple_ask import _column_names
        columns = _column_names(again.get("columns") or [])
    rows = aq._rows_of(again)
    if all(_contained(c, r, columns, rows, exact=shared_raw)
           and (records <= len(r) or len(rows) == records)
           for c, r, records in saved["tables"]):
        return None
    return MOVED if keeps else UNDECIDED


def names_any(statement: str, views: Any) -> bool:
    """Whether ``statement`` names any of ``views`` (a whole word, as ``keeps_out`` names
    the relations a statement reads: an alias of the same name counts too, the safe side)."""
    return any(re.search(rf"\b{re.escape(str(v))}\b", statement, re.I) for v in views or ())


_VIEW_NAME = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def reads_view(statement: str, view: str) -> bool:
    """Whether ``statement`` reads ``view`` as a relation: named right after FROM or JOIN
    (schema-qualified or quoted alike). Stricter than ``names_any`` on purpose: a row is
    stood for by the results that read its view, never by one that only names a column
    of that name (a view listed later in a comma join is missed: withheld, the safe side)."""
    return re.search(rf'\b(?:from|join)\s+(?:"?[a-z_][a-z0-9_]*"?\.)?"?{re.escape(view)}"?'
                     r"(?![a-z0-9_])", statement, re.I) is not None


def _rows_results(answer: Mapping[str, Any], rows: Sequence[str]
                  ) -> Optional[tuple[list[str], bool, list[tuple[str, str]]]]:
    """For the ``record://<view>/<number>`` rows the answer cites: (the result handles of
    the cited tables whose statement names a row's view, whether a table naming no result
    names one, each (row's view, its handle)); None when a row is not of that form."""
    from .row_identity import _row_parts
    views: list[tuple[str, str]] = []
    for handle in dict.fromkeys(rows):
        got = _row_parts(handle)
        if got is None or not _VIEW_NAME.match(got[0]):
            return None
        views.append((got[0], handle))
    handles: list[str] = []
    unnamed = False
    for t in answer.get("cited") or ():
        if not isinstance(t, Mapping) or not isinstance(t.get("query"), str):
            continue
        if not any(reads_view(t["query"], v) for v, _h in views):
            continue
        if isinstance(t.get("result"), str) and t["result"].startswith("sql://"):
            handles.append(t["result"])
        else:
            unnamed = True
    return handles, unnamed, views


def check(backend: Any, reader: Any, answer: Mapping[str, Any], handles: Sequence[str],
          door_now: Optional[str], budget: Optional["Budget"] = None, *,
          shared_owner_key: Optional[str] = None, rows: Sequence[str] = ()
          ) -> tuple[Optional[str], list[str]]:
    """(why the answer is withheld, or None; the results re-checked) for the ``sql://``
    ``handles`` it cites (a row of one, ``#row=n``, is its result): a result read under the
    reader's live door mark opens as it is, any other is re-checked (``recheck``). A handle
    neither the store nor a table names: every table of the answer that names no result is
    re-checked instead (all it can show is in them); none such, or not all listed:
    ``NOT_KEPT``. When ``shared_owner_key`` is provided (verified shared thread), saved
    queries belonging to that owner are looked up and ALWAYS re-checked under ``reader``'s
    own door (never trusting the owner's door mark).

    ``rows``: the ``record://<view>/<number>`` rows the answer cites (module docstring):
    each cited table whose statement names a row's view is checked with ``handles``; a row
    whose view no statement checked here names withholds the turn (``NOT_KEPT``)."""
    rechecked: list[str] = []
    todo: list[tuple[str, dict[str, Any]]] = []
    unnamed = False
    row_views: list[tuple[str, str]] = []
    if rows:
        got_rows = _rows_results(answer, rows)
        if got_rows is None or answer.get("cited_more"):
            # not a row of the known form, or not every result is listed with the answer
            # (the row's own result may be one not listed): nothing decides it
            LOG.info("ask reopen: a cited row's result cannot be told; withheld")
            return NOT_KEPT, rechecked
        extra, unnamed, row_views = got_rows
        handles = [*handles, *extra]
    snapshots: dict[str, list[str]] = {}
    named: dict[str, Mapping[str, Any]] = {}
    unlabelled: list[dict[str, Any]] = []
    if shared_owner_key is not None:
        if not shared_owner_key:
            return NOT_KEPT, rechecked
        for h in handles:
            if "#saved" in h:
                if aq.saved_row(h) is None:
                    return NOT_KEPT, rechecked
                snapshots.setdefault(h.partition("#")[0], []).append(h)
        # The source list carries the cards the answer mentions. The shared
        # projection also sends every cited table, including unmentioned reads.
        tables = answer.get("cited") or ()
        # A standalone SQL page or an over-query missing its parent can
        # otherwise look like a search table. A missing table cannot be
        # checked. Results with a stored ID still go through saved_result.
        sql_tables = answer.get("_sql_tables", [])
        if not isinstance(sql_tables, list) or any(
                type(i) is not int or not 0 <= i < len(tables) for i in sql_tables):
            return NOT_KEPT, rechecked
        for i, table in enumerate(tables):
            if not isinstance(table, Mapping):
                return NOT_KEPT, rechecked
            result, query = table.get("result"), table.get("query")
            if result:
                if (not isinstance(result, str) or not aq.rid_of(result)
                        or named.setdefault(result, table) != table):
                    return NOT_KEPT, rechecked
            elif isinstance(query, str) and query.strip():
                # A historical query table may predate result IDs. Recheck
                # its own rows. Ordinary search tables carry no statement.
                unlabelled.append({"statement": query, "tables": [_table(table)],
                                   "door_mark": None})
            elif (i in sql_tables or query is not None
                  or table.get("work") or table.get("measure")):
                return NOT_KEPT, rechecked
        handles = [*handles, *named]
    for handle in dict.fromkeys(h.split("#", 1)[0] for h in handles):
        saved, why = saved_result(backend, reader, handle, answer,
                                  shared_owner_key=shared_owner_key,
                                  snapshots=snapshots.get(handle, ()))
        if why:
            return why, rechecked
        if saved is None:
            if handle in named or handle in snapshots:
                return NOT_KEPT, rechecked
            unnamed = True
        else:
            todo.append((handle, saved))
    full: Any = None
    if unnamed:
        loose = _unnamed_tables(answer)
        if not loose and row_views:
            # a row's statement is a table naming no result that cannot stand for it
            # (one without its statement): nothing decides it
            LOG.info("ask reopen: a cited row's result is not kept; withheld")
            return NOT_KEPT, rechecked
        if not loose:
            # nothing stands for it: only a full reader opens it (every table the answer
            # shows was read through their own door, which keeps nothing out now)
            got = full_reader(backend, reader)
            if got is None:
                return NOT_KEPT, rechecked
            full = got
        else:
            if shared_owner_key:
                loose = [{**item, "door_mark": None} for item in loose]
            todo += [(f"cited:{i}", saved) for i, saved in enumerate(loose)]
            unlabelled = []  # these historical tables have already been included
    todo += [(f"cited:{i}", saved) for i, saved in enumerate(unlabelled)]
    if row_views:
        statements = [saved["statement"] for _label, saved in todo]
        lost = [h for v, h in row_views if not any(reads_view(s, v) for s in statements)]
        if lost:
            LOG.info("ask reopen: %d cited row(s) name a view no kept result read; withheld",
                     len(lost))
            return NOT_KEPT, rechecked
    parts: dict[str, Any] = {}
    for label, saved in todo:
        mark = saved["door_mark"]
        if mark and door_now and hmac.compare_digest(mark, door_now):
            continue
        if mark and _same_access(backend, reader, mark, parts):
            if names_any(saved["statement"], (parts.get("now") or {}).get("refused")):
                LOG.info("ask reopen: a kept result reads a view being rebuilt; updating")
                return UPDATING, rechecked
            continue
        from operating.pg import raw_sources
        if shared_owner_key and raw_sources.named_any(saved["statement"]):
            # A shared recipient's raw row markings may change independently
            # of the view grant digest. Reuse the normal guarded read and page
            # budget, never a previous decision made under that digest.
            seconds = (budget or Budget()).take()
            why = (UNDECIDED if seconds is None else
                   recheck(backend, reader, saved, seconds, shared_raw=True))
        else:
            if full is None:
                got = full_reader(backend, reader)
                full = False if got is None else got      # the views refused to everyone
            if full is not False:
                if not names_any(saved["statement"], full):
                    continue
                LOG.info("ask reopen: a kept result reads a view being rebuilt; updating")
                return UPDATING, rechecked
            why = _decided(backend, reader, saved, door_now, budget or Budget())
        if why:
            LOG.info("ask reopen: a kept result withheld: %s", why)
            return why, rechecked
        rechecked.append(label)
    return None, rechecked


def _same_access(backend: Any, reader: Any, mark: str, parts: dict[str, Any]) -> bool:
    """Whether the door ``mark`` was read under had parts kept (``ask_reopen_door``) and
    access has only widened since; ``parts`` holds the parts now and per-mark verdicts, read
    once per check."""
    cache_key = ("same", mark)
    if cache_key in parts:
        return bool(parts[cache_key])
    then = kept_parts(backend, mark, str(getattr(reader, "key", "")))
    if then is None:
        parts[cache_key] = False
        return False
    if "now" not in parts:
        parts["now"] = parts_now(backend, reader)
    same = widened(then, parts["now"])
    parts[cache_key] = same
    LOG.info("ask reopen: door mark moved; parts moved: %s; access %s",
             ",".join(moved(then, parts["now"])) or "none",
             "only widened" if same else "may have narrowed")
    return same


DECIDED_KEPT = 4096   # re-checks remembered (memory only); the oldest is forgotten first
_DECIDED: "OrderedDict[tuple[str, str, str], tuple[Optional[str], Optional[float]]]" = \
    OrderedDict()
_DECIDED_LOCK = threading.Lock()


def _decided(backend: Any, reader: Any, saved: Mapping[str, Any], door_now: Optional[str],
             budget: "Budget") -> Optional[str]:
    """``recheck``'s answer, remembered per (reader, live door mark, statement and kept
    rows) so a thread opened again is not read again (a re-check of a heavy statement took
    17-30 s, 12-03 proof). A decision that opens it, or ``MOVED`` / ``REFUSED``, holds for
    that door mark (a door that moves is a new key; no live mark is never remembered as
    open); an unread or undecided one is remembered ``FAILED_KEPT_SECONDS`` (asked again
    after). With the request's ``budget`` spent the result is not read: ``UNDECIDED``,
    not remembered."""
    body = json.dumps([saved["statement"], saved["tables"]], sort_keys=True, default=str)
    key = (str(getattr(reader, "key", "")), door_now or "",
           hashlib.sha256(body.encode()).hexdigest())
    now = time.monotonic()
    with _DECIDED_LOCK:
        if key in _DECIDED:
            why, until = _DECIDED[key]
            if until is None or until > now:
                _DECIDED.move_to_end(key)
                return why
            del _DECIDED[key]
    seconds = budget.take()
    if seconds is None:
        return UNDECIDED
    why = recheck(backend, reader, saved, seconds)
    failed = why in (UNREAD, UNDECIDED, UPDATING)
    if door_now or why is not None:
        with _DECIDED_LOCK:
            _DECIDED[key] = (why, now + FAILED_KEPT_SECONDS if failed or not door_now
                             else None)
            while len(_DECIDED) > DECIDED_KEPT:
                _DECIDED.popitem(last=False)
    return why


_HOSTS = None
_HOST_WORKERS = 8
# Bounded per-reopen concurrency matching ``serving.ORIGINAL_READS_PER_READER`` (2) so
# multi-handle reopens never self-contend on the per-reader semaphore or starve ``_HOSTS``.
_HOST_INFLIGHT = 2


def _host_cache(backend: Any) -> OrderedDict:
    opened_kept = getattr(backend, "_reopen_opened", None)
    if not isinstance(opened_kept, OrderedDict):
        opened_kept = OrderedDict()
        setattr(backend, "_reopen_opened", opened_kept)
    return opened_kept


def _host_pool():
    global _HOSTS
    from concurrent.futures import ThreadPoolExecutor
    with _DECIDED_LOCK:
        if _HOSTS is None:
            _HOSTS = ThreadPoolExecutor(max_workers=_HOST_WORKERS,
                                        thread_name_prefix="ask-reopen-host")
        return _HOSTS


def _host_check(backend: Any, reader: Any, handle: str, key: tuple[str, str],
                opened_kept: OrderedDict) -> bool:
    ok = bool(backend._host_opens(reader, handle))
    if not ok:
        with _DECIDED_LOCK:
            opened_kept[key] = (False, time.monotonic() + FAILED_KEPT_SECONDS)
            while len(opened_kept) > DECIDED_KEPT:
                opened_kept.popitem(last=False)
    return ok


def host_opens(backend: Any, reader: Any, handle: str, budget: "Budget") -> Optional[bool]:
    """Whether the reader's own host opens ``handle`` now (``_host_opens``), within the
    request's ``budget`` (at most ``CHECK_SECONDS``); None when the budget is spent or the
    host did not answer in time (the read carries on). Only a NO is remembered
    (``FAILED_KEPT_SECONDS``): a yes is asked again on every reopen, so a mailbox, group or
    exclusion revoked meanwhile is seen at once."""
    key = (str(getattr(reader, "key", "")), handle)
    now = time.monotonic()
    with _DECIDED_LOCK:
        # remembered on the backend itself (one per process; a test's own per backend)
        opened_kept = _host_cache(backend)
        got = opened_kept.get(key)
        if got is not None and got[1] > now:
            return got[0]
    seconds = budget.take()
    if seconds is None:
        return None
    from concurrent.futures import TimeoutError as Late
    pool = _host_pool()
    try:
        return pool.submit(_host_check, backend, reader, handle, key,
                           opened_kept).result(timeout=seconds)
    except Late:
        LOG.info("ask reopen: a host source was not re-opened in %.1f s", seconds)
        return None


def hosts_open(backend: Any, reader: Any, handles: Sequence[str],
               budget: "Budget") -> Optional[bool]:
    """Whether the reader's own host opens every handle in ``handles`` now, checked
    concurrently in ``_HOSTS`` within ``budget``. True when every handle opens, False when
    any handle is refused (short-circuiting and remembering the NO), None when the budget
    is spent or any check times out. Never remembers a yes (revocations stay immediate)."""
    uniq = list(dict.fromkeys(handles))
    if not uniq:
        return True
    if len(uniq) == 1:
        return host_opens(backend, reader, uniq[0], budget)
    rkey = str(getattr(reader, "key", ""))
    now = time.monotonic()
    with _DECIDED_LOCK:
        opened_kept = _host_cache(backend)
        for handle in uniq:
            got = opened_kept.get((rkey, handle))
            if got is not None and got[1] > now and not got[0]:
                return False
    if budget.take() is None:
        return None
    from concurrent.futures import FIRST_COMPLETED, wait
    pool = _host_pool()
    it = iter(uniq)
    pending: dict[Any, str] = {}

    def _fill() -> None:
        while len(pending) < _HOST_INFLIGHT:
            try:
                nxt = next(it)
            except StopIteration:
                break
            pending[pool.submit(_host_check, backend, reader, nxt, (rkey, nxt), opened_kept)] = nxt

    _fill()
    last_progress = time.monotonic()
    while pending:
        now = time.monotonic()
        wait_for = min(budget.until - now, (last_progress + CHECK_SECONDS) - now)
        if wait_for <= 0.0:
            for fut in pending:
                fut.cancel()
            LOG.info("ask reopen: %d host source(s) were not re-opened within budget", len(pending))
            return None
        done, _still = wait(pending, timeout=wait_for, return_when=FIRST_COMPLETED)
        if not done:
            for fut in pending:
                fut.cancel()
            LOG.info("ask reopen: %d host source(s) timed out after %.1f s",
                     len(pending), CHECK_SECONDS)
            return None
        last_progress = time.monotonic()
        for fut in done:
            pending.pop(fut, None)
            try:
                ok = bool(fut.result())
            except Exception:  # noqa: BLE001 - failed check is refused (fail closed)
                ok = False
            if not ok:
                for other in pending:
                    other.cancel()
                return False
        _fill()
    return True


def withheld_now(backend: Any, reader: Any, answer: Mapping[str, Any], *, budget: Any = None,
                 rechecked: Optional[list[str]] = None,
                 shared_owner_key: Optional[str] = None) -> Optional[str]:
    """Why a kept Ask answer is not shown to ``reader`` now (one of ``REASONS``), or None:
    the one decision for every place a kept answer is shown again (a reopened chat turn,
    ``plx.history``). Its cited sources and query results (``backend.ask_withheld``), an
    instruction's meetings (``backend.instruction_withheld``) and a data notebook note it used
    (``notebook.closed``); anything undecidable withholds it (``UNDECIDED``, logged).
    ``shared_owner_key``: a shared thread's owner, whose door is never the reader's."""
    from . import notebook
    from .ask_drafts import cited_handles
    try:
        handles = cited_handles(answer)
        if shared_owner_key is not None:
            # A failure inside the recipient check must not fall back to an
            # own-turn check. The outer handler withholds any undecidable turn.
            held = backend.ask_withheld(reader, handles, answer=answer, rechecked=rechecked,
                                        budget=budget, shared_owner_key=shared_owner_key)
        else:
            held = backend.ask_withheld(reader, handles, answer=answer, rechecked=rechecked,
                                        budget=budget)
        again = getattr(backend, "instruction_withheld", None)
        held = held or (again(reader, answer) if again else None)
        # a data notebook note the answer used is a source too
        held = held or (SOURCE_CLOSED if notebook.closed(backend, reader, answer) else None)
    except Exception as error:  # noqa: BLE001 - undecidable: withheld, said so
        LOG.warning("kept answer not decided: %s", type(error).__name__)
        held = UNDECIDED
    return held or None


def withheld_own(backend: Any, reader: Any, answer: Mapping[str, Any], *, budget: Any = None,
                 rechecked: Optional[list[str]] = None, unsettled: Optional[list[str]] = None
                 ) -> Optional[str]:
    """``withheld_now`` for a person's OWN kept answer reopened (12-09: "A result this answer
    read could not be read again just now" hid the owner's old chats): withheld only on a
    PROVEN loss (``LOST``: a cited record the reader's door now refuses, finance-marked
    included, a source closed, a result refused, a result that moved under narrowed access).
    A slow, failed or undecided re-read shows the answer: why it was not settled is added to
    ``unsettled`` (the caller's quiet as-of note). One unsettled result never hides another
    cited source's loss: every other source and result is still decided. Never starts a
    model run. A shared answer or a view-as session does not come here (``withheld_now``)."""
    from . import notebook
    from .ask_drafts import cited_handles
    note = unsettled if unsettled is not None else []
    held = withheld_now(backend, reader, answer, budget=budget, rechecked=rechecked)
    # a withholding decision that is none of ours (``reason``: no sentence of ours means a
    # source is no longer open) is a loss, never "unsettled" and shown
    if held is None or reason(held) in LOST:
        return None if held is None else reason(held)
    note.append(held)
    try:
        handles = cited_handles(answer)
        results = [h for h in handles if h.startswith("sql://")]
        rows = [h for h in handles if h.startswith("record://")]
        others = [h for h in handles if not h.startswith(("sql://", "record://"))]
        door = backend._ask_door_mark(reader) if hasattr(backend, "_ask_door_mark") else None
        for handle in results:
            why, _again = check(backend, reader, answer, [handle], door, budget, rows=rows)
            if why and reason(why) in LOST:
                return reason(why)
        if others:
            why = backend.ask_withheld(reader, others, answer=answer, budget=budget)
            if why and reason(why) in LOST:
                return reason(why)
        again = getattr(backend, "instruction_withheld", None)
        if again is not None and again(reader, answer):
            return SOURCE_CLOSED
        if notebook.closed(backend, reader, answer):
            return SOURCE_CLOSED
    except Exception as error:  # noqa: BLE001 - undecided: shown, said so
        LOG.warning("own kept answer: a source was not decided: %s", type(error).__name__)
    return None


class Budget:
    """One page request's time for re-reading kept results and re-opening host sources:
    ``REOPEN_SECONDS`` in all, at most ``CHECK_SECONDS`` per read. A page must not hang on a
    reopen: what is left undecided when it is spent is withheld,
    said so, with Ask it again; the owner's full-reader path reads nothing and spends none."""

    def __init__(self, seconds: float = REOPEN_SECONDS) -> None:
        self.until = time.monotonic() + seconds

    def left(self) -> float:
        """Remaining seconds on this budget (may be <= 0 when spent)."""
        return self.until - time.monotonic()

    def take(self) -> Optional[float]:
        """The time the next read may take, or None when the budget is spent."""
        left = self.until - time.monotonic()
        return None if left <= 0.05 else min(CHECK_SECONDS, left)


__all__ = ["Budget", "MOVED", "host_opens", "hosts_open", "NOT_KEPT", "REASONS", "RECHECKED",
           "REFUSED", "SOURCE_CLOSED", "UNDECIDED", "UNREAD", "UPDATING", "LOST", "check", "not_rechecked", "keeps_out",
           "names_any", "reads_view", "reason", "recheck", "saved_result", "withheld_now", "withheld_own"]
