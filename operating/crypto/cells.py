"""The personal values of ``ontology.value_cells`` sealed at rest: the switch, the selection
(the coverage manifest's declared fields, one definition), sealing where the delta writes new
cells, and the one batched open for readers after the permission door.

Switch ``PLX_CELLS_CRYPTO`` (read on every call; default off):

* unset, ``off`` or ``0``: ``writer`` returns None before touching the database, nothing of
  the crypto library is imported, so the delta writes every cell exactly as without this
  module, and every reader runs today's SQL.
* ``read``: readers open ``value_enc`` (``open_cells``); writers write plaintext.
* ``on``: ``read``, and the delta seals the declared fields' new cells (``Writer``): the value
  goes to ``value_enc`` as an envelope, ``value`` is NULL.
* any other value: ``CellsConfigError`` (fail closed, never a guessed state).

``read`` and ``on`` are refused while a module still reads or rewrites ``value_cells.value`` as
plaintext (``PENDING_READERS`` / ``PENDING_WRITERS``: the census of 12-01): such a module would
see NULL where a sealed value is, a silent wrong answer.

The selection is the manifest's ``ontology.value_cells`` seal entry: declared (property,
field_path) pairs, resolved to this database's field ids through ``ontology.value_fields``
(ids differ per database), never a shape or name rule at run time. Business values (amounts in
``value_num``, dates, codes, statuses) are in other fields and stay as they are.

Envelope placement: class comms, the AAD's table ``ontology.value_cells``, column
``value_enc``, row key ``convert.row_key([src, field])``, scope the object's audience scope and
period its first month (the manifest's ``convert`` block: the same SQL as the backfill).
``open_cells`` reads each envelope's data key once per distinct key and opens under the scope
that key belongs to; the row key still binds each value to its cell, so a value copied to
another cell does not open.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any, Mapping, Optional, Sequence, Union

from operating.crypto.errors import CryptoError

SWITCH = "PLX_CELLS_CRYPTO"
KEYRING_ENV = "PLX_CELLS_KEYRING"      # a name in convert.KEYRINGS (production: not built yet)
TABLE = "ontology.value_cells"
SOURCE, TARGET = "value", "value_enc"
_OFF, _READ, _ON = ("", "off", "0"), ("read",), ("on", "1")

# Census of value_cells readers (12-01). Converted: every reader through the SQLite-compat
# layer (``sqlite_compat.translate`` reads a FROM/JOIN ``value_cells`` through ``relation``:
# ontology_tools*, proactive_*, document_tables, business_views*, peg_scope's routes), the
# readers of ``object_values_typed`` and the views over it (the swap's VIEWS_SQL), and the
# psycopg readers business_comms, generic_records, teams_members, people_scope,
# people_directory_scope and people_reindex (``relation``). Not readers of a declared value:
# briefs (a comment), etl_copies and f3_collapse (deletes), maintenance and migrate_chunks
# (vacuum), ontology_tools_traverse (a row range), date_index and document_names (their own
# date and file-name fields, by value index; none declared).
# The value word search (``value_cells_words``, the ``value_words`` view, ontology_reader's
# value word read) cannot see a sealed cell's words (its value is NULL): they are held by the
# sealed search process (``operating/sealed_search/cell_words.py``) and the two readers of the
# word index (``ontology_reader.WordWindows._read``, the compatibility layer's fenced word
# read) add its answer, rechecked on the live table; a word MATCH that is not fenced refuses.
# So ``read`` and ``on`` need that process (``WORD_SERVICE``): refused while it is off.
PENDING_READERS: tuple[str, ...] = ()
# Writers that copy or rewrite cells without value_enc or the declared fields' sealing (a
# sealed value would be dropped, or a new personal cell written plain).
PENDING_WRITERS: tuple[str, ...] = (
    "operating.pg.value_cells_compact (rewrites the table beside itself: value_enc not carried)",
    "operating.pg.ontology_migrate (copies a migration's cells: not sealed)",
    "operating.step_spark_runner (copies cells to a Spark build: value_enc and keys never go)",
    "operating.pg.identifier_reparse, operating.pg.timestamp_rezone (rewrite identifier and "
    "timestamp cells: none declared; to verify before on)",
    "operating.pg.ontology_load, operating.pg.ontology_swap (whole-table loads and swaps)",
)


class CellsConfigError(CryptoError):
    """The switch has an unknown value, or is on while modules are not ready for it, or has
    no keyring."""


class CellsWriteError(CryptoError):
    """A declared cell cannot be sealed as it is (no scope, or a numeric copy that would
    keep the value readable): the write stops, nothing is written half-sealed."""


def mode(environ: Optional[Mapping[str, str]] = None) -> str:
    """``off``, ``read`` or ``on``; raises for anything else. Read on every call."""
    value = (environ if environ is not None else os.environ).get(SWITCH, "").strip().lower()
    if value in _OFF:
        return "off"
    if value in _READ:
        return "read"
    if value in _ON:
        return "on"
    raise CellsConfigError(f"{SWITCH}={value!r}: expected off, read or on")


WORD_SERVICE = "PLX_SEALED_SEARCH"   # the sealed search process (operating/sealed_search)


def ready(environ: Optional[Mapping[str, str]] = None) -> str:
    """The mode, refused when it is not off and a census entry is still pending, or when the
    sealed cells' words have no reader (the sealed search process is off)."""
    got = mode(environ)
    env = environ if environ is not None else os.environ
    if got != "off" and (env.get(WORD_SERVICE) or "").strip() != "1":
        raise CellsConfigError(f"{SWITCH}={got}: the sealed cells' words are searched only "
                               f"through the sealed search process ({WORD_SERVICE}=1 with its "
                               "cell words; operating/sealed_search/cell_words.py), which is off")
    if got != "off":
        from operating import sealed_search
        if sealed_search.PENDING and (env.get(sealed_search.REHEARSAL) or "").strip() != "1":
            raise CellsConfigError(f"{SWITCH}={got}: the sealed search process may not serve "
                                   "live reads yet (sealed_search.PENDING)")
    if got != "off" and PENDING_READERS:
        raise CellsConfigError(f"{SWITCH}={got}: {len(PENDING_READERS)} readers of "
                               f"{TABLE}.{SOURCE} cannot open sealed cells yet "
                               f"(cells.PENDING_READERS)")
    if got == "on" and PENDING_WRITERS:
        raise CellsConfigError(f"{SWITCH}=on: {len(PENDING_WRITERS)} writers rewrite cells as "
                               "plaintext (cells.PENDING_WRITERS)")
    return got


def census() -> list[str]:
    """What still keeps the switch from on: the pending readers and writers."""
    return [*PENDING_READERS, *PENDING_WRITERS]


def declared() -> tuple[tuple[str, str, str], ...]:
    """The declared personal fields: (property, field_path, kind), from the manifest."""
    from operating.crypto import coverage
    entry = coverage.load().decision(TABLE, SOURCE)
    if entry is None or entry.treatment != "seal" or not entry.fields:
        raise CellsConfigError(f"the coverage manifest declares no fields for {TABLE}.{SOURCE}")
    return entry.fields


def field_ids(cur: Any) -> dict[int, str]:
    """This database's field ids of the declared fields, with their kinds (one query)."""
    fields = declared()
    kinds = {(p, f): k for p, f, k in fields}
    rows = cur.execute(
        "SELECT field, property, field_path FROM ontology.value_fields WHERE "
        "(property, field_path) IN (SELECT * FROM unnest(%s::text[], %s::text[]))",
        ([p for p, _, _ in fields], [f for _, f, _ in fields])).fetchall()
    return {int(r[0]): kinds[(r[1], r[2])] for r in rows}


def scopes(cur: Any, srcs: Sequence[int]) -> dict[int, tuple[Optional[str], Optional[str]]]:
    """Each source's (scope, period): the manifest's SQL, the same the backfill seals under."""
    from operating.crypto import coverage
    scope_sql, period_sql = coverage.load().scope_period(TABLE, "c")
    rows = cur.execute(f"SELECT c.src, {scope_sql}, {period_sql} FROM "
                       "unnest(%s::bigint[]) AS c(src)", (sorted(set(srcs)),)).fetchall()
    return {int(r[0]): (r[1], r[2]) for r in rows}


def _keyring(environ: Optional[Mapping[str, str]] = None) -> Any:
    from operating.crypto import convert
    name = (environ if environ is not None else os.environ).get(KEYRING_ENV, "").strip()
    if not name:
        raise CellsConfigError(f"{SWITCH} is on but {KEYRING_ENV} names no keyring")
    return convert.load_keyring(name)


class Writer:
    """Seals the declared fields' cells of one write (the delta's chunk of sources)."""

    def __init__(self, cur: Any, keyring: Any):
        from operating.crypto.envelope import Envelope
        self.cur = cur
        self.envelope = Envelope(keyring)
        self.ids = field_ids(cur)
        self.sealed = 0

    def columns(self, columns: Sequence[str]) -> tuple[str, ...]:
        if TARGET in columns or SOURCE not in columns:
            raise CellsWriteError(f"cannot seal a write of columns {list(columns)}")
        return (*columns, TARGET)

    def rows(self, columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[tuple]:
        """``rows`` with the declared cells' values moved into ``value_enc`` (sealed); every
        other row gets NULL there and keeps its value."""
        from operating.crypto.classes import DataClass
        from operating.crypto.convert import row_key
        from operating.crypto.envelope import Field
        at = {c: i for i, c in enumerate(columns)}
        src_i, field_i, value_i = at["src"], at["field"], at[SOURCE]
        num_i = at.get("value_num")
        picked = [r for r in rows if r[field_i] in self.ids and r[value_i] is not None]
        where = scopes(self.cur, [r[src_i] for r in picked]) if picked else {}
        out = []
        for row in rows:
            row = tuple(row)
            if row[field_i] not in self.ids or row[value_i] is None:
                out.append((*row, None))
                continue
            scope, period = where.get(row[src_i], (None, None))
            if not scope or not period:
                raise CellsWriteError(f"cell ({row[src_i]}, {row[field_i]}) has no scope or "
                                      "period (its object is not in the store): not sealed "
                                      "under a guess")
            if num_i is not None and row[num_i] is not None:
                raise CellsWriteError(f"cell ({row[src_i]}, {row[field_i]}) is declared personal "
                                      "but has a numeric copy: the declaration is wrong")
            blob = self.envelope.seal(Field(DataClass.COMMS, TABLE, TARGET, scope),
                                      row_key([row[src_i], row[field_i]]), str(row[value_i]),
                                      period)
            sealed = list(row)
            sealed[value_i] = None
            out.append((*sealed, blob))
            self.sealed += 1
        return out


def writer(cur: Any, environ: Optional[Mapping[str, str]] = None) -> Optional[Writer]:
    """The sealing writer when the switch is on, else None (off and read: no call at all)."""
    if ready(environ) != "on":
        return None
    return Writer(cur, _keyring(environ))


VIEWS_SQL = "operating/crypto/sql/value_cells_views.sql"   # the swap's views (manifest)


def opened(alias: str = "c", environ: Optional[Mapping[str, str]] = None, *,
           opened_now: bool = False) -> str:
    """SQL reading cell ``alias``'s value as plaintext in the session (plx_aead, the reader's
    key pack): ``<alias>.value`` itself while the switch is off (today's SQL exactly); else
    the stored value, or the sealed one opened (a session without its key raises). Read on
    every call; refused (``ready``) while the census is not empty. ``opened_now``: the caller
    already decided through ``ready`` (the compat translation, whose cache key holds it)."""
    if not opened_now and ready(environ) == "off":
        return f"{alias}.value"
    return (f"coalesce({alias}.value, plx_open_cell({alias}.{TARGET}, '{TABLE}', '{TARGET}', "
            f"{alias}.src, {alias}.field))")


CELL_COLUMNS = ("src", "field", "kind", "value", "value_num", "currency", "currency_citation")


def relation(name: str = TABLE, environ: Optional[Mapping[str, str]] = None, *,
             opened_now: bool = False) -> str:
    """A FROM item reading ``value_cells`` with the sealed values opened, for a reader's own
    SQL (followed by the site's alias): ``name`` itself while the switch is off (today's SQL
    exactly); else a subquery of the table's columns, ``value`` through ``opened``, which the
    planner folds into the statement (conditions on src and field keep using the key index).
    Read on every call (never at import); refused (``ready``) while the census is not empty."""
    if not opened_now and ready(environ) == "off":
        return name
    cols = ", ".join(opened("c_", environ, opened_now=True) + " AS value" if c == SOURCE else f"c_.{c}"
                     for c in CELL_COLUMNS)
    return f"(SELECT {cols} FROM {TABLE} c_)"


@dataclass(frozen=True)
class Opened:
    """The outcome of opening one cell: ``value`` or the typed ``error`` (never an empty
    value in place of a refusal)."""
    src: int
    field: int
    value: Optional[str]
    error: Optional[CryptoError] = None


def open_cells(keyring: Any, items: Sequence[tuple[int, int, Union[bytes, memoryview]]]
               ) -> list[Opened]:
    """Open a reader's sealed cells (after the permission door chose the rows): each distinct
    data key is read once, every envelope opened under its key's scope with its own cell's row
    key; a cell that does not open is an ``Opened`` with its typed error, in its place."""
    from operating.crypto.classes import DataClass
    from operating.crypto.convert import row_key
    from operating.crypto.envelope import Envelope, Field, Unreadable, parse_header
    from operating.crypto.errors import FormatError
    envelope = Envelope(keyring)
    out: list[Optional[Opened]] = [None] * len(items)
    groups: dict[str, list[int]] = {}
    for i, (src, field, blob) in enumerate(items):
        try:
            key = keyring.read_key(parse_header(bytes(blob)).dek_id)
        except (FormatError, CryptoError) as error:
            out[i] = Opened(src, field, None, error)
            continue
        groups.setdefault(key.scope, []).append(i)
    for scope, idx in groups.items():
        got = envelope.open_many(Field(DataClass.COMMS, TABLE, TARGET, scope),
                                 [(row_key([items[i][0], items[i][1]]), bytes(items[i][2]))
                                  for i in idx], strict=False)
        for i, value in zip(idx, got):
            src, field = items[i][0], items[i][1]
            out[i] = (Opened(src, field, None, value.error) if isinstance(value, Unreadable)
                      else Opened(src, field, value.decode("utf-8")))
    return [o for o in out if o is not None]
