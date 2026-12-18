"""Every source system's own rows in Postgres (owner 12-10: Ask answers from the raw source
rows of every system, the cleaned business views are not
offered to it). Migration ``0128_raw_sources`` makes the schemas; this module keeps them.

**What is copied.** Every relation of the source mirror (``<state>/case-runtime/
source-mirror.sqlite``: the Portal reporting API's Portal, FileMaker and Sage relations, as
``plx.source`` reads them) becomes one table ``raw_store.<schema>__<name>`` and one view
``<schema>.<name>``: ``public.*`` -> ``portal``, ``silver.*`` -> ``filemaker``, ``sage.*`` ->
``sage`` (``SYSTEMS``). Every row the mirror holds is copied, rows the source no longer
holds included (``_missing_from_source_since``, ``_deleted_in_source`` say so: the model
decides, nothing is dropped). Every column is text exactly as the API served it (a JSON
number, boolean, object or array as its JSON text; a NUL as ``\\u0000``, counted in the
catalog's ``nul_cells``); ``_key`` is the row's source key (canonical JSON), and
``_first_captured`` when the mirror first saw it.

**Who reads what.** The view keeps a row only where the reader's call set the relation
readable (``plx.raw_read``): ``ontology_tools_sql`` decides that per relation from
``operating.source_rows.Door.relation`` (the one definition ``plx.source`` reads by: classes,
audience keys, row markings). A cell reads NULL where the row's withheld set for the reader's
markings names it, and a row is withheld whole where its row markings are lacked: both
decided per row at copy time by ``ontology.raw_markings.withheld_columns`` (twins and
tripwires included) for every combination of the markings that decide anything of that
relation (``universe``), kept as ``hide_sets`` and chosen by the reader's held markings
(``plx.raw_held``); a full reader (``plx.raw_whole``) reads every cell. The people rule is read
by the view itself from ``ontology.people_excluded_objects`` for every reader but the owner
(``plx.raw_owner``). The markings a relation was marked with are kept (``marks_digest``); a
reader holding fewer than every marking is refused that relation while they differ from the
markings the code reads now (``current_digest``) until the next sync marks it again.

**Keeping it current.** ``sync`` copies a relation whole when it is new, its columns or its
markings changed; otherwise it merges the mirror's rows with the copy's by key (both read in
key order, the mirror in short keyset chunks: the WAL rule of ``source_rows``) and writes only
rows that changed, appeared or went (little WAL: the standby's stream is paid egress). A
relation whose mirror change counter did not move is not read. A copy whose cursor
(``relation_cursors``) stands on the mirror's key log (``key_log``: every key whose copied
row changed, in commit order) is merged by key instead: only the keys the log names since
the cursor are read, from the mirror and the copy (``_keys_part``); without a usable cursor,
or when the log names more than ``KEYS_SHARE`` of its rows, it is merged whole, the reason
said in the run's line (``_log_window``).

**Absence labels beside the copy.** ``_missing_from_source_since`` and ``_deleted_in_source``
are kept in a narrow table beside each copy (``raw_store.<table>__absent``: key, run and the
two labels, only for labelled rows), never in the copy's own wide row; the view reads them by
a left join, so its columns are as they were. A key scan that labels millions of rows writes
millions of narrow rows, not millions of whole wide rows again (12-16: 9.3M wide rows
rewritten for a label were 12.6 GB of the box's WAL in 3 h, ~1.3 KB a row). A copy's
``_digest`` covers its content only; a row written before the move keeps the digest it was
written with (its labels then), which is read as unchanged while its labels are
(``_same_row``). A copy made before the move is moved once by the first sync that reads it
(``_move_labels``: its labels copied out set-based in key pages, then the view switched and
the two wide columns dropped, which rewrites nothing). Run by
``plx-raw-sources.service`` (timer), at low priority; it waits while the box's I/O or memory
pressure is high (Postgres outranks it).

Evidence: isolated-fixture (``operating/tests/test_raw_sources.py``); the copy on the box's
store is measured by its own ``status``."""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import itertools
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence

LOG = logging.getLogger("operating.pg.raw_sources")

STORE = "raw_store"
# the mirror's schema -> the Postgres schema its relations are read in
SYSTEMS = {"public": "portal", "silver": "filemaker", "sage": "sage"}
# the capture stores whose current versions are copied the same way, one table per unit
# group (a Business Central entity set, a Mission Control collection): store -> schema
CAPTURES = {"bc-capture": "bc", "mc-capture": "mission_control"}
# how each store's rows are marked: the ontology source (None: no column markings) and the
# prefix of its rows' citations (the people rule)
CAPTURE_MARKS = {"bc-capture": ("bc", "bc://"), "mc-capture": (None, "mc://")}
VIEW_SCHEMAS = tuple(SYSTEMS.values()) + tuple(CAPTURES.values())


def source_key(relation: str, key: Optional[str]) -> Optional[str]:
    """The version-free record key (``operating.record_handles.record_key`` of its handle)
    of the source row ``key`` (its ``_key``) of the view ``relation`` (``<schema>.<table>``),
    the form the captures' ``records`` name it in, read with ``plx_ops.record_keys``. A mirror
    relation's is ``integrations.source_mirror.make_citation``'s handle without its version
    (``api://<mirror schema>.<table>/<the key JSON percent-encoded>``); a capture store
    group's is its scheme and ``_key``, the handle's path. None for any other schema, a name
    without a table or no key. Migration 0131's ``plx_ops.source_key`` is this rule in SQL
    (the Ask's joins run it); ``operating/tests/test_record_handles`` holds the two equal."""
    from urllib.parse import quote
    schema, dot, table = str(relation or "").partition(".")
    if not dot or not table or key is None:
        return None
    mirror = {view: source for source, view in SYSTEMS.items()}.get(schema)
    if mirror is not None:
        return f"api://{mirror}.{table}/{quote(key, safe='')}"
    prefix = {CAPTURES[store]: CAPTURE_MARKS[store][1] for store in CAPTURES}.get(schema)
    return prefix + key if prefix is not None else None


def relation_of_key(key: Any) -> Optional[str]:
    """The view relation (``<schema>.<table>``) a record key (``source_key``'s form, or a
    handle) names a row of; None for a key of no source table. The inverse of
    ``source_key``'s relation part: a mirror key's ``api://<mirror schema>.<table>/...``, a
    capture store key's ``<scheme>://<environment or live>/.../<group>/<id>`` (BC:
    ``bc://<env>/<company>/<entity set>/<id>``; Mission Control ``mc://live/<group>/<id>``)."""
    text = str(key or "")
    scheme, sep, rest = text.partition("://")
    if not sep:
        return None
    if scheme == "api":
        mirror, dot, table = rest.partition("/")[0].partition(".")
        view = SYSTEMS.get(mirror)
        return f"{view}.{table}" if view and dot and table else None
    for store, (_source, prefix) in CAPTURE_MARKS.items():
        if prefix == scheme + "://":
            parts = rest.split("/")
            if len(parts) >= 3 and parts[-2]:
                return f"{CAPTURES[store]}.{parts[-2]}"
    return None


# The documents linked to the mapped tables' rows (``linked_documents``): every capture
# that holds files, its ``records`` keys read whole (one pass each: no per-row lookup)
DOCUMENT_CAPTURES = ("attachments", "sharepoint_files")


def measure_linked_documents(pg: Any, schema: str = "biz") -> dict[str, dict[str, int]]:
    """{view relation: {"linked": rows with a linked file, "pdf": rows with a linked PDF}}:
    distinct row keys the files of ``DOCUMENT_CAPTURES`` name (``plx_ops.record_keys``),
    counted per source table (``relation_of_key``). Read as the store's own role, over every
    file: a measure of where documents live, of which the map keeps only the tables'
    names (``write_linked_documents``). Tables no file names are left out."""
    parts = " UNION ALL ".join(
        f"SELECT unnest(plx_ops.record_keys(records)) AS k, lower(name) LIKE '%%.pdf' AS pdf "
        f"FROM {schema}.{t} WHERE cardinality(records) > 0" for t in DOCUMENT_CAPTURES)
    out: dict[str, dict[str, int]] = {}
    for key, pdf in pg.execute(f"SELECT k, bool_or(pdf) FROM ({parts}) x GROUP BY k"):
        # a key with a fragment names a part of a row (``...#line1``), never the row
        relation = relation_of_key(key) if "#" not in str(key) else None
        if relation is None:
            continue
        got = out.setdefault(relation, {"linked": 0, "pdf": 0})
        got["linked"] += 1
        got["pdf"] += int(bool(pdf))
    return out


_LINKED: dict[Any, frozenset[str]] = {}


def linked_tables() -> frozenset[str]:
    """The mapped tables whose rows files name (the map file's ``linked_documents``: which
    tables, never how many rows: a count goes stale; read again when the file changes)."""
    stamp = MAP_FILE.stat().st_mtime_ns
    if stamp not in _LINKED:
        doc = json.loads(MAP_FILE.read_text(encoding="utf-8"))
        tables = doc.get("linked_documents") or []
        if not isinstance(tables, list) or not all(isinstance(t, str) for t in tables):
            raise ValueError("raw_sources_map: linked_documents is a list of table names")
        _LINKED.clear()
        _LINKED[stamp] = frozenset(tables)
    return _LINKED[stamp]


def linked_documents_line(relation: str, keyed: bool = True) -> Optional[str]:
    """What the map says of ``relation``'s documents (None when no file names its rows):
    that its rows can have files and how a row's are read. No count: what a reader may see
    of them is counted for the rows a read returns, through its door (``plx.sql``).
    ``keyed`` False: said beside a read's rows, which name no key of it."""
    if relation not in linked_tables():
        return None
    read = f"record_keys(records) && ARRAY[source_key('{relation}', _key)]"
    if keyed:
        return (f"linked documents: its rows can have files in attachments or "
                f"sharepoint_files (a row's: {read})")
    return (f"rows of {relation} can have files in attachments or sharepoint_files; which of "
            f"the rows read here do is counted when the read returns that table's _key alone "
            f"(a row's: {read})")


def write_linked_documents(pg: Any, path: Optional[Path] = None) -> int:
    """Measure (``measure_linked_documents``) which mapped tables have rows files name into
    the map file (the names only); how many there are."""
    path = MAP_FILE if path is None else path
    mapped = {name for rows in table_map().values() for name, _w, _j in rows}
    got = sorted(r for r, v in measure_linked_documents(pg).items()
                 if r in mapped and v["linked"])
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["linked_documents"] = got
    path.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(got)
# what each system is, in plain words (the prompt and describe say it; no recipe)
ABOUT = {
    "portal": ("The Customer Portal's own database (the operations app: manufacturing and "
               "assembly orders, batches, production, purchasing, suppliers, inventory, "
               "customers, quality), its tables as the Portal reporting API serves them "
               "(public.* there)."),
    "filemaker": ("FileMaker, the older operations database the Portal replaces, its tables "
                  "as the Portal reporting API serves them (silver.* there)."),
    "bc": ("Business Central, the ERP the company moved to, one table per entity set across "
           "its companies (_unit names the company and entity set), its records as the BC API "
           "serves them."),
    "mission_control": ("Mission Control, the work tracker (projects, tasks, approvals, task "
                        "events), its records as captured."),
    "sage": ("Sage 300, the accounting ERP, its own tables as the Portal reporting API serves "
             "them; the prefix is the Sage module (gl general ledger, ar receivables, ap "
             "payables, oe order entry, po purchase orders, ic inventory control, cs common "
             "services, ...)."),
}
ROWS_NOTE = ("Every column is text exactly as the source served it (Sage pads codes with "
             "spaces; numbers and dates are text). _key is the row's source key, "
             "_first_captured when it was first captured; rows the source no longer holds "
             "are kept with _missing_from_source_since or _deleted_in_source set. "
             "In plx.sql, data_as_of.as_of is database time (primary read or standby replay). "
             "For each table in data_as_of.source_times, captured_at is the source refresh "
             "recorded on the served copy (null if unknown) and copied_at is its database sync. "
             "Later source checks can leave a copy unchanged. Neither stamp dates a value change.")
# a map of each system's main business tables: what each holds and how they join, every join
# measured on the copies (``raw_sources_map.json``): told to the Ask beside the systems (owner
# 12-11: discovery across 967 relations cost the model time; a map, no rule)
MAP_FILE = Path(__file__).with_name("raw_sources_map.json")


def table_map() -> dict[str, list[tuple[str, str, str]]]:
    """{system: [(schema.table, what it holds, how it joins)]}; a malformed file fails loudly."""
    doc = json.loads(MAP_FILE.read_text(encoding="utf-8"))
    out: dict[str, list[tuple[str, str, str]]] = {}
    for system, rows in (doc.get("systems") or {}).items():
        if system not in VIEW_SCHEMAS:
            raise ValueError(f"raw_sources_map: {system!r} is no system")
        for row in rows:
            name, what, joins = row
            if not str(name).startswith(system + ".") or not what:
                raise ValueError(f"raw_sources_map: {name!r} is not a table of {system}")
            out.setdefault(system, []).append((str(name), str(what), str(joins)))
    return out


# one side of a map join: ``[schema.]table.column`` or ``[schema.]table (col, col)``; a
# trailing ``(NN%)`` is the measured match rate (said to the model, no key)
_SIDE_COLUMN = re.compile(r"^((?:[a-z_]+\.)?[A-Za-z0-9_]+)\.([A-Za-z0-9_]+)$")
_SIDE_COLUMNS = re.compile(r"^((?:[a-z_]+\.)?[A-Za-z0-9_]+)\s*\(\s*([A-Za-z0-9_]+(?:\s*,\s*"
                           r"[A-Za-z0-9_]+)*)\s*\)$")
_MATCH_RATE = re.compile(r"\s*\(\d+(?:\.\d+)?%\)$")


def join_keys() -> dict[str, list[tuple[str, ...]]]:
    """{schema.table: [its columns of each join the map declares, in the map's order]}: the
    keys the model is told to join by, which the copies index (``index_ddl``,
    ``ensure_join_indexes``). Read from the map's own words; a join that does not read as
    ``a.x = b.y`` or ``a (x, y) = b (x, y)`` fails loudly (never a guessed key)."""
    out: dict[str, list[tuple[str, ...]]] = {}
    for system, rows in table_map().items():
        for name, _what, joins in rows:
            for clause in (c.strip() for c in joins.split(";")):
                if not clause:
                    continue
                sides = _MATCH_RATE.sub("", clause).split("=")
                if len(sides) != 2:
                    raise ValueError(f"raw_sources_map: {name}: {clause!r} is not one join")
                got = []
                for side in (s.strip() for s in sides):
                    many = _SIDE_COLUMNS.match(side)
                    one = None if many else _SIDE_COLUMN.match(side)
                    if not many and not one:
                        raise ValueError(f"raw_sources_map: {name}: {side!r} names no "
                                         "table's column(s)")
                    table = (many or one).group(1)
                    cols = tuple(c.strip() for c in many.group(2).split(",")) if many \
                        else (one.group(2),)
                    table = table if "." in table else f"{system}.{table}"
                    if table.partition(".")[0] not in VIEW_SCHEMAS:
                        raise ValueError(f"raw_sources_map: {name}: {table!r} is no "
                                         "system's table")
                    got.append((table, cols))
                if len(got[0][1]) != len(got[1][1]):
                    raise ValueError(f"raw_sources_map: {name}: {clause!r} joins "
                                     "different numbers of columns")
                for table, cols in got:
                    keys = out.setdefault(table, [])
                    if cols not in keys:
                        keys.append(cols)
    return out


def map_lines(system: str, *, names: Optional[set[str]] = None,
              documents: bool = False) -> list[str]:
    """The map of one system as the prompt and describe say it; ``documents``: with each
    table's measured linked documents (``linked_documents_line``: the Ask's prompt and
    plx.sql's describe; Assist's prompt is left as it was)."""
    lines = []
    for name, what, joins in table_map().get(system, []):
        if names is not None and name not in names:
            continue
        docs = linked_documents_line(name) if documents else None
        lines.append(f"{name}: {what}" + (f" (joins: {joins})" if joins else "")
                     + (f" ({docs})" if docs else ""))
    return lines


SOURCE = "portal_api"   # the ontology source the mirror's relations are marked under
MIRROR = Path("case-runtime") / "source-mirror.sqlite"
# the row columns every view shows before the source's own (``_key`` first)
META = ("_key", "_first_captured", "_missing_from_source_since", "_deleted_in_source")
INTERNAL = ("_run", "_digest", "_hide")
# the absence labels: kept in the copy's narrow table beside it (``absent_table``), read by
# the view; never a column of the wide copy (module doc)
LABELS = ("_missing_from_source_since", "_deleted_in_source")
# the wide copy's own columns before the source's (a mirror relation's; a capture group's
# then ``CAPTURE_META``)
TABLE_HEAD = ("_key", *INTERNAL, "_first_captured")
ABSENT_SUFFIX = "__absent"
# rows one statement of a label move (``_move_labels``) reads of an old copy
MOVE_PAGE = 50_000
TABLESPACE_ENV = "PLX_RAW_TABLESPACE"
TABLESPACE_DEFAULT = "plx_data2"
# stored rows one mirror statement reads (one short autocommit read: the WAL rule)
CHUNK = 4000
# rows one COPY batch holds in memory
BATCH = 20000
# the marking algorithm's version: a change re-marks every relation
MARKS_VERSION = "raw-marks/1"
# the views' shape (``view_ddl``): a view made by an older shape is made again by the next sync
VIEW_VERSION = "raw-view/3"
IDENT_MAX = 63
LOCK_TIMEOUT_MS = 2000
# the advisory lock key space of a relation's sync (``sync_relation``)
LOCK_SPACE = 0x72617773
LOCK_TRIES = 60
# a full copy's new table beside the copy until it is swapped in: transient, never backed up
# (deploy/backup/plx_backup.py TRANSIENT_TABLE_SUFFIXES names it; a test keeps them equal)
NEXT_SUFFIX = "__next"


class SyncError(Exception):
    """A relation that cannot be copied as it stands (said, the run fails)."""


# ---------------------------------------------------------------------------- names

def pg_names(relation: str) -> tuple[str, str, str]:
    """(view schema, view name, store table) of a mirror relation; SyncError when the
    mirror's schema is not one of ``SYSTEMS`` or a name is past Postgres's limit."""
    if "/" in relation:
        store, _, rest = relation.partition("/")
        _kind, _, group = rest.partition("/")
        if store not in CAPTURES or not group:
            raise SyncError(f"{relation}: not a capture store group of {sorted(CAPTURES)}")
        target = CAPTURES[store]
        table = f"{target}__{group}"
        if len(group.encode()) > IDENT_MAX or len(table.encode()) > IDENT_MAX:
            raise SyncError(f"{relation}: its name is longer than Postgres's {IDENT_MAX} bytes")
        return target, group, table
    schema, _, name = relation.partition(".")
    if schema not in SYSTEMS or not name:
        raise SyncError(f"{relation}: not a mirror relation of {sorted(SYSTEMS)}")
    target = SYSTEMS[schema]
    table = f"{target}__{name}"
    if len(name.encode()) > IDENT_MAX or len(table.encode()) > IDENT_MAX:
        raise SyncError(f"{relation}: its name is longer than Postgres's {IDENT_MAX} bytes")
    return target, name, table


def _cut(name: str, size: int) -> str:
    """``name`` cut to at most ``size`` bytes (never inside a character)."""
    return name.encode()[:size].decode(errors="ignore")


def absent_table(table: str) -> str:
    """The narrow table of a copy's absence labels (``raw_store.<table>__absent``); a store
    table too long for the suffix keeps a digest of its whole name, so two names that share
    their first bytes never share one table."""
    name = table + ABSENT_SUFFIX
    if len(name.encode()) <= IDENT_MAX:
        return name
    return (_cut(table, 40) + "_" + hashlib.sha256(table.encode()).hexdigest()[:12]
            + ABSENT_SUFFIX)


def next_absent(table: str) -> str:
    """The absence table a whole copy fills beside its ``__next`` table (transient as it:
    the backup leaves every ``NEXT_SUFFIX`` table out)."""
    return _cut(absent_table(table), IDENT_MAX - len(NEXT_SUFFIX)) + NEXT_SUFFIX


def q(name: str) -> str:
    """A quoted identifier."""
    return '"' + str(name).replace('"', '""') + '"'


def lit(text: str) -> str:
    """A quoted literal (names and settings only: never a value read from a source)."""
    return "'" + str(text).replace("'", "''") + "'"


# ---------------------------------------------------------------------------- markings

@dataclass(frozen=True)
class Marks:
    """How one relation's rows are marked: the markings that decide anything of them
    (``universe``), every combination of those a reader may hold (``variants``), and the
    digest of the markings the code reads now (``digest``)."""

    relation: str
    columns: tuple[str, ...]
    universe: tuple[str, ...]
    variants: tuple[tuple[str, ...], ...]
    digest: str
    state_dirs: tuple[str, ...]
    source: Optional[str] = SOURCE
    marked_as: Optional[str] = None   # the relation the markings are read for (BC: entity set)

    def hide(self, row: Mapping[str, Any]) -> Optional[dict[str, tuple[bool, tuple[str, ...]]]]:
        """{variant key: (row withheld, withheld columns)} of ``row`` for every variant, or
        None when no variant withholds anything (``raw_markings.withheld_columns``)."""
        if not self.universe:
            return None
        from ontology import raw_markings
        out: dict[str, tuple[bool, tuple[str, ...]]] = {}
        anything = False
        for held in self.variants:
            got = raw_markings.withheld_columns(self.source, self.marked_as or self.relation,
                                                row, held, None, self.state_dirs)
            if got is None:
                out[",".join(held)] = (True, ())
                anything = True
            else:
                out[",".join(held)] = (False, tuple(sorted(got)))
                anything = anything or bool(got)
        return out if anything else None


def marking_of(relation: str) -> tuple[Optional[str], Optional[str]]:
    """(the ontology source, the relation name) ``relation``'s rows are marked under: a
    mirror relation by itself under the Portal source, a BC group by its entity set, a
    store without column markings (Mission Control) by none."""
    if "/" not in relation:
        return SOURCE, relation
    store = relation.partition("/")[0]
    source = CAPTURE_MARKS.get(store, (None, None))[0]
    return source, (relation.rsplit("/", 1)[-1] if source else None)


def marks_of(relation: str, columns: Sequence[str], state_dirs: Iterable[str]) -> Marks:
    """``relation``'s ``Marks`` as ``ontology.raw_markings`` decides them now (none for a
    store without column markings)."""
    from ontology import raw_markings
    dirs = tuple(sorted({str(d) for d in state_dirs if d}))
    source, marked = marking_of(relation)
    if source is None:
        digest = hashlib.sha256(json.dumps({"version": MARKS_VERSION, "unmarked": True}
                                           ).encode()).hexdigest()
        return Marks(relation, tuple(columns), (), ((),), digest, dirs, None, None)
    found = raw_markings.relation_markings(source, marked, None, dirs)
    per_column = {c: sorted(raw_markings._column_of(found, source, marked, c))
                  for c in columns}
    universe = set(found.row) | set(found.unknown) | {m for v in per_column.values() for m in v}
    if found.money:
        universe |= set(raw_markings.UNKNOWN_MONEY)
    ordered = tuple(sorted(universe))
    variants = tuple(tuple(c) for n in range(len(ordered) + 1)
                     for c in itertools.combinations(ordered, n))
    digest = hashlib.sha256(json.dumps({
        "version": MARKS_VERSION, "row": sorted(found.row), "columns": per_column,
        "unknown": sorted(found.unknown), "keys": sorted(found.keys),
        "sensitive": bool(found.sensitive), "tripwire": dict(sorted(found.tripwire.items())),
        "typed_by_row": dict(sorted(found.typed_by_row.items())),
        "unknown_money": sorted(raw_markings.UNKNOWN_MONEY)},
        sort_keys=True).encode()).hexdigest()
    return Marks(relation, tuple(columns), ordered, variants, digest, dirs, source,
                 marked if marked != relation else None)


def current_digest(relation: str, columns: Sequence[str], state_dirs: Iterable[str]) -> str:
    """The digest of ``relation``'s markings as the code reads them now (a reader compares
    it with the copy's ``marks_digest``)."""
    return marks_of(relation, columns, state_dirs).digest


def _int64(hexdigest: str) -> int:
    value = int(hexdigest[:16], 16)
    return value - (1 << 64) if value >= (1 << 63) else value


def hide_set(hidden: Mapping[str, tuple[bool, tuple[str, ...]]]) -> int:
    """The id of one row's withheld sets (the same sets: the same id, in any run)."""
    return _int64(hashlib.sha256(json.dumps(
        {k: [v[0], list(v[1])] for k, v in sorted(hidden.items())},
        separators=(",", ":")).encode()).hexdigest())


def _digest_of(record: Mapping[str, Any], missing: Any, deleted: Any) -> int:
    return _int64(hashlib.sha256("\x1f".join(str(v or "") for v in (
        record["row_digest"], record["first_seen_at"], missing, deleted)).encode()).hexdigest())


def row_digest(record: Mapping[str, Any]) -> int:
    """What decides whether a copied wide row changed: the mirror's own row digest and when
    the row was first seen (never its absence labels, kept beside it, nor the last-seen
    time, which moves every capture). Equal to the digest a row without labels was given
    before the labels moved (``_same_row``)."""
    return _digest_of(record, None, None)


def _same_row(held: int, record: Mapping[str, Any]) -> bool:
    """Whether a copy's row of digest ``held`` holds ``record``'s content: its digest now,
    or the one a row written before the labels moved was given (its labels counted in),
    while the mirror's labels are still those (one rewrite when they move, none before)."""
    return held == row_digest(record) or held == _digest_of(
        record, record["missing_from_source_since"], record["deleted_in_source"])


def _labels(record: Mapping[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """(missing from the source since, deleted in the source) of a mirror row."""
    return (record["missing_from_source_since"] or None, record["deleted_in_source"] or None)


# ---------------------------------------------------------------------------- rows

def cell(value: Any) -> tuple[Optional[str], int]:
    """(the value as text exactly as served, NUL characters written \\u0000: how many)."""
    if value is None:
        return None, 0
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if "\x00" in text:
        return text.replace("\x00", "\\u0000"), text.count("\x00")
    return text, 0


def _ts(value: Any) -> Optional[str]:
    return str(value) if value else None


def _range_sql(column: str, lo: Optional[str], hi: Optional[str]) -> tuple[str, list[str]]:
    """`` AND <column> >= lo AND <column> < hi`` for a part's key range (None: open)."""
    sql, args = "", []
    if lo is not None:
        sql, args = sql + f" AND {column} >= ?", args + [lo]
    if hi is not None:
        sql, args = sql + f" AND {column} < ?", args + [hi]
    return sql, args


def mirror_rows(conn: sqlite3.Connection, relation: str, chunk: int = CHUNK,
                lo: Optional[str] = None, hi: Optional[str] = None) -> Iterator[sqlite3.Row]:
    """Every row of ``relation`` (with a key from ``lo`` up to ``hi``) in key order, CHUNK
    rows per autocommit statement drained at once (no read transaction spans two statements:
    the mirror's WAL is never pinned)."""
    within, bounds = _range_sql("key_json", lo, hi)
    select = ("SELECT key_json, run_index, row_digest, first_seen_at, "
              "missing_from_source_since, deleted_in_source, row_json FROM row_current "
              "WHERE relation = ?" + within + " {after} ORDER BY key_json, run_index LIMIT ?")
    position: Optional[tuple[str, int]] = None
    while True:
        if position is None:
            got = conn.execute(select.format(after=""), (relation, *bounds, chunk)).fetchall()
        else:
            got = conn.execute(select.format(after="AND (key_json, run_index) > (?, ?)"),
                               (relation, *bounds, *position, chunk)).fetchall()
        yield from got
        if len(got) < chunk:
            return
        position = (got[-1]["key_json"], int(got[-1]["run_index"]))


def _connect_mirror(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise SyncError(f"{path} is not held on this host")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=60.0,
                           isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


@dataclass
class Source:
    """One mirror relation as its state row describes it."""

    relation: str
    columns: tuple[str, ...]
    key_columns: tuple[str, ...]
    since_column: Optional[str]
    change: Optional[int]
    refreshed_at: Optional[str]
    rows: int
    # a capture store group (``capture_sources``): its store file and units; None: the mirror
    store_path: Optional[str] = None
    kind: Optional[str] = None
    units: tuple[str, ...] = ()
    # the mirror's key log as read after the change counters (``sources``): None for a
    # capture group or a mirror without the log
    log: Optional["KeyLog"] = None
    # rows the mirror holds labelled absent (``relation_state.absent_count``): a whole merge
    # reads them beside the present ``rows``
    absent: int = 0

    @property
    def merge_rows(self) -> int:
        """The rows a whole merge reads from the mirror: present and absent (one definition,
        ``_mirror_count`` and ``_log_window`` both)."""
        return self.rows + self.absent

    @property
    def capture(self) -> bool:
        return self.store_path is not None


@dataclass(frozen=True)
class KeyLog:
    """The mirror's key log (``key_log``: every key whose copied row changed, in commit
    order; ``operating.declared_schema.source_mirror._KEY_LOG_DDL``) as one read saw it:
    the log's ``token``, its head ``seq`` and the ``floor`` it was pruned through, and the
    ``mark`` of the entry at the head (``log_mark``; None: no entry there)."""

    token: str
    seq: int
    floor: int
    mark: Optional[str] = None


def log_mark(conn: sqlite3.Connection, seq: int) -> Optional[str]:
    """What identifies the log entry at ``seq`` (its seq, relation, key and write time):
    a cursor keeps its head's, and holds only while the entry is still that one. A mirror
    restored from a backup or replaced keeps its token, and its next writes reuse the seqs
    past its own head; the entry a cursor names is then another (or none), never the same.
    None when no entry is at ``seq``."""
    row = conn.execute("SELECT relation, key_json, at FROM key_log WHERE seq = ?",
                       (seq,)).fetchone()
    if row is None:
        return None
    return hashlib.sha256("\x1f".join((str(seq), str(row[0]), str(row[1]), str(row[2])))
                          .encode()).hexdigest()[:32]


def key_log(conn: sqlite3.Connection) -> Optional[KeyLog]:
    """The mirror's key log now (None: the file has no log, or no token: a file older than
    the log, or one whose open has not made it yet)."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND "
                    "name = 'key_log_meta'").fetchone() is None:
        return None
    meta = dict(conn.execute("SELECT name, value FROM key_log_meta").fetchall())
    if not meta.get("token"):
        return None
    head = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'key_log'").fetchone()
    seq = int(head[0]) if head else 0
    return KeyLog(str(meta["token"]), seq, int(meta.get("pruned_through") or 0),
                  log_mark(conn, seq) if seq else None)


def sources(conn: sqlite3.Connection) -> list[Source]:
    """Every mirror relation (``relation_state``) with its change counter, and the key log's
    head read after the counters: every change a counter counts is in the log at or below
    it, so a copy made from rows read later reflects the log up to it."""
    changes = {r[0]: int(r[1]) for r in conn.execute("SELECT relation, n FROM relation_change")}
    log = key_log(conn)
    out = []
    for r in conn.execute("SELECT * FROM relation_state ORDER BY relation"):
        entry = json.loads(r["catalog_entry_json"] or "{}")
        since = (entry.get("since") or {}).get("column") if isinstance(entry, dict) else None
        out.append(Source(r["relation"], tuple(json.loads(r["columns_json"])),
                          tuple(json.loads(r["key_columns_json"])),
                          since if isinstance(since, str) else None,
                          changes.get(r["relation"]), r["last_refresh_at"],
                          int(r["row_count"]), log=log,
                          absent=int(r["absent_count"] or 0) if "absent_count" in r.keys()
                          else 0))
    return out


def _group(unit: str) -> str:
    return unit.rsplit("/", 1)[-1]


def capture_sources(state_dir: Path | str) -> list[Source]:
    """Every group of current versions of the capture stores of ``CAPTURES`` held here: one
    relation ``<store>/<kind>/<group>`` per group of units (a BC entity set across companies,
    a Mission Control collection), its columns every key its rows hold (in first-seen
    order), its change signature its versions' count and newest capture."""
    out: list[Source] = []
    for store in CAPTURES:
        path = Path(state_dir) / store / "capture.sqlite"
        if not path.is_file():
            continue
        conn = _connect_mirror(path)
        try:
            groups: dict[tuple[str, str], list[tuple[str, int, int]]] = {}
            for kind, unit, n, top in conn.execute(
                    "SELECT kind, unit, count(*), max(capture_id) FROM versions WHERE "
                    "superseded_at IS NULL GROUP BY kind, unit"):
                groups.setdefault((kind, _group(unit)), []).append((unit, int(n), int(top)))
            for (kind, group), units in sorted(groups.items()):
                columns: dict[str, None] = {}
                names = [u for u, _n, _t in units]
                for (payload,) in conn.execute(
                        "SELECT json_extract(payload, '$.row') FROM versions WHERE kind = ? AND "
                        f"unit IN ({', '.join('?' for _ in names)}) AND superseded_at IS NULL",
                        (kind, *names)):
                    row = json.loads(payload) if payload else None
                    for k in (row if isinstance(row, dict) else {"payload": None}):
                        columns.setdefault(str(k), None)
                signature = _int64(hashlib.sha256(json.dumps(sorted(units)).encode()
                                                  ).hexdigest())
                out.append(Source(f"{store}/{kind}/{group}", tuple(columns), (), None,
                                  signature, None, sum(n for _u, n, _t in units),
                                  str(path), kind, tuple(sorted(names))))
        finally:
            conn.close()
    return out


def capture_rows(conn: sqlite3.Connection, source: Source, chunk: int = CHUNK
                 ) -> Iterator[Mapping[str, Any]]:
    """A capture group's current versions in path order, as the mirror's rows read (``key_json``
    the path, ``row_json`` the payload's row: a payload without one is the column
    ``payload``), with each row's unit and citation; short keyset chunks (the WAL rule)."""
    marks = ", ".join("?" for _ in source.units)
    select = ("SELECT path, digest, recorded_at, missing_from_source_since, unit, payload "
              f"FROM versions WHERE kind = ? AND unit IN ({marks}) AND superseded_at IS NULL "
              "{after} ORDER BY path LIMIT ?")
    position: Optional[str] = None
    while True:
        args: list[Any] = [source.kind, *source.units]
        if position is None:
            got = conn.execute(select.format(after=""), (*args, chunk)).fetchall()
        else:
            got = conn.execute(select.format(after="AND path > ?"),
                               (*args, position, chunk)).fetchall()
        for r in got:
            payload = json.loads(r["payload"])
            row = payload.get("row") if isinstance(payload, dict) else None
            meta = payload.get("meta") if isinstance(payload, dict) else None
            if not isinstance(row, dict):
                row = {"payload": payload}
            yield {"key_json": r["path"], "run_index": 0, "row_digest": r["digest"],
                   "first_seen_at": r["recorded_at"],
                   "missing_from_source_since": r["missing_from_source_since"],
                   "deleted_in_source": None, "row_json": json.dumps(row),
                   "unit": r["unit"], "citation": (meta or {}).get("live_citation") or None}
        if len(got) < chunk:
            return
        position = got[-1]["path"]


# ---------------------------------------------------------------------------- DDL

CAPTURE_META = ("_unit", "_citation")


def table_ddl(table: str, columns: Sequence[str], tablespace: Optional[str],
              capture: bool = False) -> str:
    cols = ", ".join([f'_key text COLLATE "C" NOT NULL', "_run integer NOT NULL",
                      "_digest bigint NOT NULL", "_hide bigint",
                      "_first_captured timestamptz"]
                     + ([f"{m} text" for m in CAPTURE_META] if capture else [])
                     + [f"{q(c)} text" for c in columns])
    space = f" TABLESPACE {q(tablespace)}" if tablespace else ""
    return f"CREATE TABLE {STORE}.{q(table)} ({cols}){space}"


def absent_ddl(table: str, tablespace: Optional[str], keyed: bool = True) -> str:
    """The narrow table of a copy's absence labels (one row a labelled row of the copy);
    ``keyed`` False: without its key, added once it is filled (``absent_key_ddl``: one index
    build, not one index entry a row)."""
    space = f" TABLESPACE {q(tablespace)}" if tablespace else ""
    key = (", PRIMARY KEY (_key, _run)" + (f" USING INDEX TABLESPACE {q(tablespace)}"
                                           if tablespace else "")) if keyed else ""
    return (f"CREATE TABLE IF NOT EXISTS {STORE}.{q(table)} (_key text COLLATE \"C\" NOT NULL, "
            f"_run integer NOT NULL, {LABELS[0]} text, {LABELS[1]} text{key}){space}")


def absent_key_ddl(table: str, tablespace: Optional[str]) -> str:
    return (f"ALTER TABLE {STORE}.{q(table)} ADD PRIMARY KEY (_key, _run)"
            + (f" USING INDEX TABLESPACE {q(tablespace)}" if tablespace else ""))


def index_ddl(table: str, source: Source, tablespace: Optional[str], tag: str,
              masked: Iterable[str] = (), link_keys: bool = False) -> list[str]:
    """The copy's own key (unique), an index on each declared key column and the declared
    since column (the joins and date filters a source's own key and date serve), and one on
    each join the map tells the model to use (``join_indexes``) and, with ``link_keys`` (the
    database holds ``plx_ops.link_key``), on each link key a Rel* link is found by
    (``rel_rows.index_columns``). ``tag``: makes the names new for each whole copy (an index
    name is unique per schema and the copy being replaced still holds its own)."""
    space = f" TABLESPACE {q(tablespace)}" if tablespace else ""
    stem = f"{table[:40]}_{tag}"
    out = [f"ALTER TABLE {STORE}.{q(table)} ADD CONSTRAINT {q(stem + '_pk')} "
           f"PRIMARY KEY (_key, _run)" + (f" USING INDEX TABLESPACE {q(tablespace)}"
                                          if tablespace else "")]
    own = [c for c in dict.fromkeys([*source.key_columns,
                                     *([source.since_column] if source.since_column else [])])
           if c in source.columns]
    for n, column in enumerate(own):
        out.append(f"CREATE INDEX {q(f'{stem}_i{n}')} ON {STORE}.{q(table)} "
                   f"({q(column)}){space}")
    usable, _withheld = join_indexes(source.relation, source.columns, masked)
    for n, cols in enumerate(c for c in usable if c not in {(o,) for o in own}):
        out.append(f"CREATE INDEX {q(f'{stem}_j{n}')} ON {STORE}.{q(table)} "
                   f"({', '.join(q(c) for c in cols)}){space}")
    if link_keys and "/" not in source.relation:
        # the link keys the Rel* links are found by (``operating.rel_rows``, migration 0134),
        # on the database's own tablespace (the fast disk: read at random)
        from operating import rel_rows
        for cols in rel_rows.index_columns(source.relation, masked)[0]:
            if all(c in source.columns for c in cols):
                out.append(rel_rows.index_sql(table, cols, rel_rows.index_name(table, cols, tag)))
    return out


def join_indexes(relation: str, columns: Sequence[str], masked: Iterable[str]
                 ) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    """(the map's joins of ``relation`` an index on its copy serves, those it cannot): a
    join on a column some row withholds from some reader reads through the view's
    withholding expression, which no index on the stored column serves (said by
    ``ensure_join_indexes``, never built for nothing); a column the copy does not hold
    (the map names a column the source dropped) is said the same way."""
    schema, name, _table = pg_names(relation)
    hidden = set(masked)
    usable, other = [], []
    for cols in join_keys().get(f"{schema}.{name}", []):
        (usable if all(c in columns and c not in hidden for c in cols) else other).append(cols)
    return usable, other


def _meta(column: str) -> str:
    """A row column of the view: an absence label from the narrow table beside the copy
    (``a``), the rest from the copy's own row (``t``)."""
    return f"a.{q(column)}" if column in LABELS else f"t.{q(column)}"


def _absent_join(table: str) -> str:
    """The view's join of a copy's absence labels: at most one row a copy row (their key),
    so a read naming no label reads no row of it (the planner leaves the join out)."""
    return (f" LEFT JOIN {STORE}.{q(absent_table(table))} a ON a._key = t._key "
            "AND a._run = t._run")


def view_ddl(relation: str, columns: Sequence[str], universe: Sequence[str],
             masked: Iterable[str], key_columns: Sequence[str] = ()) -> str:
    if "/" in relation:
        return _capture_view_ddl(relation, columns, universe, masked)
    return _mirror_view_ddl(relation, columns, universe, masked, key_columns)


def _capture_view_ddl(relation: str, columns: Sequence[str], universe: Sequence[str],
                      masked: Iterable[str]) -> str:
    """A capture group's view: as a mirror relation's, and a row only for a reader who may
    read its unit (``plx.raw_units``; a full reader every one), the people rule by its
    citation."""
    schema, name, table = pg_names(relation)
    masked = set(masked)
    rel = lit(relation)
    prefix = CAPTURE_MARKS[relation.partition("/")[0]][1]
    hide = bool(universe)
    shown = []
    for c in columns:
        if hide and c in masked:
            shown.append(f"CASE WHEN (SELECT {STORE}.whole()) OR t._hide IS NULL OR "
                         f"{lit(c)} <> ALL (h.cols) THEN t.{q(c)} END AS {q(c)}")
        else:
            shown.append(f"t.{q(c)}")
    shown += [_meta(m) for m in (*META, *CAPTURE_META)]
    join = (f" LEFT JOIN {STORE}.hide_sets h ON h.relation = {rel} AND h.set_id = t._hide "
            f"AND h.variant = (SELECT {STORE}.variant(ARRAY[{', '.join(lit(u) for u in universe)}]::text[]))"
            if hide else "") + _absent_join(table)
    marks = (f" AND ((SELECT {STORE}.whole()) OR t._hide IS NULL OR "
             f"(h.set_id IS NOT NULL AND NOT h.row_hidden))" if hide else "")
    units = (f" AND ((SELECT {STORE}.whole()) OR t._unit = ANY (CAST((SELECT {STORE}.units()) "
             f"AS text[])))")
    people = (f" AND ((SELECT {STORE}.owner()) OR coalesce(split_part(t._citation, '@', 1), '')"
              f" NOT IN (SELECT split_part(e.l1_handle, '@', 1) FROM "
              f"ontology.people_excluded_objects e WHERE e.l1_handle >= {lit(prefix)} AND "
              f"e.l1_handle < {lit(prefix[:-1] + '0')}))")
    return (f"CREATE OR REPLACE VIEW {q(schema)}.{q(name)} WITH (security_barrier) AS "
            f"SELECT {', '.join(shown)} FROM {STORE}.{q(table)} t{join} "
            f"WHERE (SELECT {STORE}.reads({rel})){units}{marks}{people}")


def _mirror_view_ddl(relation: str, columns: Sequence[str], universe: Sequence[str],
                     masked: Iterable[str], key_columns: Sequence[str] = ()) -> str:
    """The reader's view of one copy (module doc): rows only for a reader whose call reads
    the relation, withheld rows and cells by the reader's markings, the people rule. A row's
    ``_key`` (its key columns' values) reads NULL wherever one of its key columns is
    withheld."""
    schema, name, table = pg_names(relation)
    masked = set(masked)
    rel = lit(relation)
    prefix = lit(f"api://{relation}/")
    hide = bool(universe)
    shown = []
    for c in columns:
        if hide and c in masked:
            shown.append(f"CASE WHEN (SELECT {STORE}.whole()) OR t._hide IS NULL OR "
                         f"{lit(c)} <> ALL (h.cols) THEN t.{q(c)} END AS {q(c)}")
        else:
            shown.append(f"t.{q(c)}")
    held_keys = [k for k in key_columns if k in masked] if hide else []
    for m in META:
        if m == "_key" and held_keys:
            shown.append(f"CASE WHEN (SELECT {STORE}.whole()) OR t._hide IS NULL OR NOT "
                         f"(h.cols && ARRAY[{', '.join(lit(k) for k in held_keys)}]::text[]) "
                         f"THEN t._key END AS _key")
        else:
            shown.append(_meta(m))
    join = (f" LEFT JOIN {STORE}.hide_sets h ON h.relation = {rel} AND h.set_id = t._hide "
            f"AND h.variant = (SELECT {STORE}.variant(ARRAY[{', '.join(lit(u) for u in universe)}]::text[]))"
            if hide else "") + _absent_join(table)
    marks = (f" AND ((SELECT {STORE}.whole()) OR t._hide IS NULL OR "
             f"(h.set_id IS NOT NULL AND NOT h.row_hidden))" if hide else "")
    people = (f" AND ((SELECT {STORE}.owner()) OR (SELECT NOT EXISTS (SELECT 1 FROM "
              f"ontology.people_excluded_objects e WHERE e.l1_handle >= {prefix} AND "
              f"e.l1_handle < {lit('api://' + relation + '0')})) OR t._key NOT IN (SELECT "
              f"{STORE}.citation_key(e.l1_handle, {prefix}) FROM "
              f"ontology.people_excluded_objects e WHERE e.l1_handle >= {prefix} AND "
              f"e.l1_handle < {lit('api://' + relation + '0')}))")
    return (f"CREATE OR REPLACE VIEW {q(schema)}.{q(name)} WITH (security_barrier) AS "
            f"SELECT {', '.join(shown)} FROM {STORE}.{q(table)} t{join} "
            f"WHERE (SELECT {STORE}.reads({rel})){marks}{people}")


# ---------------------------------------------------------------------------- sync

READER_ROLE = "plx_sql_reader"


def _tablespace(pg: Any) -> Optional[str]:
    wanted = os.environ.get(TABLESPACE_ENV, TABLESPACE_DEFAULT).strip()
    if not wanted:
        return None
    got = pg.execute("SELECT 1 FROM pg_tablespace WHERE spcname = %s", (wanted,)).fetchone()
    return wanted if got else None


# the state directory whose window locks this run reads (``yield_to_backup``): set by the
# run's entry points and each worker (``_settle``); None: the window lock's own default
_WINDOWS: dict[str, Optional[str]] = {"state": None}
BACKUP_POLL_SECONDS = 30.0


def yield_to_backup() -> float:
    """Wait while the nightly backup runs (``ontology.window_lock.wait_while_running``):
    every swap, drop and view rebuild of a copy goes through here, so none lands between
    the backup's snapshot and its table locks (12-14: a ``__next`` dropped and a swap
    behind the dump failed all three attempts of a night). The seconds waited."""
    from ontology import window_lock
    return window_lock.wait_while_running("backup", waiter="raw-sources",
                                          state_dir=_WINDOWS["state"],
                                          poll_seconds=BACKUP_POLL_SECONDS)


def _locked(pg: Any, work: Any) -> Any:
    """``work(pg)`` in one transaction under ``lock_timeout`` (a reader is never queued
    behind a swap for long), tried again while a reader holds the lock; each try first
    waits out a running backup (``yield_to_backup``)."""
    import psycopg
    for attempt in range(LOCK_TRIES):
        yield_to_backup()
        try:
            with pg.transaction():
                pg.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_MS}ms'")
                return work(pg)
        except psycopg.errors.LockNotAvailable:
            time.sleep(min(5.0, 0.5 * (attempt + 1)))
    raise SyncError("the copy's lock was not free after "
                    f"{LOCK_TRIES} tries (readers held it)")


@dataclass
class Result:
    relation: str
    mode: str            # full | merge | unchanged
    rows: int = 0
    written: int = 0
    deleted: int = 0
    nul_cells: int = 0
    labelled: int = 0    # rows whose absence labels were written (set or cleared)
    moved: int = 0       # labels a copy made before the move held, moved beside it
    seconds: float = 0.0
    error: Optional[str] = None
    note: Optional[str] = None   # what a run said of it (a join no index serves: why)


def _row_values(source: Source, marks: Marks, rec: sqlite3.Row, extra_cols: set[str]
                ) -> tuple[list[Any], Optional[dict[str, tuple[bool, tuple[str, ...]]]], int]:
    row = json.loads(rec["row_json"])
    if not isinstance(row, dict):
        raise SyncError(f"{source.relation}: a row is not an object")
    unknown = set(row) - set(source.columns)
    if unknown:
        extra_cols.update(unknown)
        raise SyncError(f"{source.relation}: rows hold columns the relation's state does not "
                        f"name ({', '.join(sorted(unknown))[:200]})")
    hidden = marks.hide(row)
    nul = 0
    values: list[Any] = [rec["key_json"], int(rec["run_index"]), row_digest(rec),
                         hide_set(hidden) if hidden else None, _ts(rec["first_seen_at"])]
    if source.capture:
        values += [rec["unit"], rec["citation"]]
    for c in source.columns:
        text, n = cell(row.get(c))
        values.append(text)
        nul += n
    return values, hidden, nul


def _columns_sql(source: Source) -> str:
    return ", ".join([*TABLE_HEAD, *(CAPTURE_META if source.capture else ()),
                      *(q(c) for c in source.columns)])


ABSENT_COLUMNS = f"_key, _run, {LABELS[0]}, {LABELS[1]}"


def _write_labels(cur: Any, table: str, rows: Sequence[tuple[Any, ...]]) -> None:
    """COPY (key, run, missing since, deleted) rows into ``table`` (one statement)."""
    if not rows:
        return
    with cur.copy(f"COPY {table} ({ABSENT_COLUMNS}) FROM STDIN") as copy:
        for row in rows:
            copy.write_row(row)


def _write_hide_sets(pg: Any, relation: str, sets: Mapping[int, Mapping[str, Any]]) -> None:
    if not sets:
        return
    with pg.cursor() as cur:
        cur.executemany(
            f"INSERT INTO {STORE}.hide_sets (relation, set_id, variant, row_hidden, cols) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            [(relation, sid, variant, hid, list(cols)) for sid, m in sets.items()
             for variant, (hid, cols) in m.items()])


def _masked(pg: Any, relation: str) -> list[str]:
    row = pg.execute(f"SELECT coalesce(array_agg(DISTINCT c ORDER BY c), '{{}}') FROM "
                     f"{STORE}.hide_sets, unnest(cols) c WHERE relation = %s",
                     (relation,)).fetchone()
    return list(row[0] or [])


def _install_view(pg: Any, source: Source, marks: Marks, masked: Sequence[str],
                  replace: bool) -> None:
    schema, name, _table = pg_names(source.relation)
    if replace:
        pg.execute(f"DROP VIEW IF EXISTS {q(schema)}.{q(name)}")
    pg.execute(view_ddl(source.relation, source.columns, marks.universe, masked,
                        source.key_columns))
    pg.execute(f"GRANT SELECT ON {q(schema)}.{q(name)} TO {READER_ROLE}")
    pg.execute(f"COMMENT ON VIEW {q(schema)}.{q(name)} IS {lit(_view_comment(source))}")


def _view_comment(source: Source) -> str:
    return f"{source.relation} as the Portal reporting API serves it ({VIEW_VERSION})"


# The key log cursor of every copy: the copy reflects every key the mirror's log (``KeyLog``)
# holds up to ``log_seq`` of the log ``log_token``. Written with the catalog row, in the
# transaction that makes the copy so; a copy without one is merged whole. Readable by the
# store's own role only (as the copies).
CURSORS = "relation_cursors"
_CURSORS_MADE: set[str] = set()


def _ensure_cursors(pg: Any, dsn: str = "") -> None:
    """The cursor table, made once when missing: under a lock, as a run's workers start
    together (two at once raced on its grant: 'tuple concurrently updated')."""
    if dsn and dsn in _CURSORS_MADE:
        return
    have = pg.execute("SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = "
                      "to_regclass(%s) AND attname = 'log_mark' AND NOT attisdropped)",
                      (f"{STORE}.{CURSORS}",)).fetchone()[0]
    if not have:
        with pg.transaction():
            pg.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
                       (LOCK_SPACE, CURSORS))
            pg.execute(f"CREATE TABLE IF NOT EXISTS {STORE}.{CURSORS} (relation text "
                       "PRIMARY KEY, log_token text NOT NULL, log_seq bigint NOT NULL, "
                       "set_at timestamptz NOT NULL DEFAULT now())")
            # a cursor kept before the mark holds none: merged whole once (``_log_window``)
            pg.execute(f"ALTER TABLE {STORE}.{CURSORS} ADD COLUMN IF NOT EXISTS log_mark text")
            pg.execute(f"REVOKE ALL ON {STORE}.{CURSORS} FROM PUBLIC")
    if dsn:
        _CURSORS_MADE.add(dsn)


def _set_cursor(pg: Any, relation: str, log: Optional[KeyLog]) -> None:
    """The copy of ``relation`` now reflects ``log`` up to its head (None: unknown, no
    cursor). Inside the transaction that made the copy so."""
    if log is None:
        pg.execute(f"DELETE FROM {STORE}.{CURSORS} WHERE relation = %s", (relation,))
        return
    pg.execute(f"INSERT INTO {STORE}.{CURSORS} (relation, log_token, log_seq, log_mark) "
               "VALUES (%s, %s, %s, %s) ON CONFLICT (relation) DO UPDATE SET log_token = "
               "EXCLUDED.log_token, log_seq = EXCLUDED.log_seq, log_mark = "
               "EXCLUDED.log_mark, set_at = now()", (relation, log.token, log.seq, log.mark))


def _catalog(pg: Any, source: Source, marks: Marks, masked: Sequence[str], rows: int,
             nul: int) -> None:
    schema, name, table = pg_names(source.relation)
    pg.execute(
        f"INSERT INTO {STORE}.relations (relation, pg_schema, pg_name, store_table, columns, "
        "key_columns, universe, marks_digest, masked, rows, synced_change, "
        "source_refreshed_at, synced_at, nul_cells) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, "
        "%s, %s, %s, %s, now(), %s) ON CONFLICT (relation) DO UPDATE SET pg_schema = "
        "EXCLUDED.pg_schema, pg_name = EXCLUDED.pg_name, store_table = EXCLUDED.store_table, "
        "columns = EXCLUDED.columns, key_columns = EXCLUDED.key_columns, universe = "
        "EXCLUDED.universe, marks_digest = EXCLUDED.marks_digest, masked = EXCLUDED.masked, "
        "rows = EXCLUDED.rows, synced_change = EXCLUDED.synced_change, source_refreshed_at = "
        "EXCLUDED.source_refreshed_at, synced_at = now(), nul_cells = EXCLUDED.nul_cells",
        (source.relation, schema, name, table, list(source.columns), list(source.key_columns),
         list(marks.universe), marks.digest, list(masked), rows, source.change,
         source.refreshed_at, nul))
    if source.capture:
        pg.execute(f"UPDATE {STORE}.relations SET units = %s WHERE relation = %s",
                   (list(source.units), source.relation))


# a relation of more rows than this is read in key ranges by several workers at once (a
# single reader of the mirror's 31.7M-row Portal table ran for hours: its reads wait on I/O)
SPLIT_ROWS = 1_000_000
# about this many rows a part (the ranges are cut in the key space, so parts differ in size)
PART_ROWS = 1_000_000
MAX_PARTS = 64


def _midpoint(a: str, b: str) -> str:
    """A string between ``a`` and ``b`` (a < b) in code point order, about halfway at their
    first difference."""
    i = 0
    while i < len(a) and i < len(b) and a[i] == b[i]:
        i += 1
    ca = ord(a[i]) if i < len(a) else 0
    cb = ord(b[i]) if i < len(b) else 0x10FFFF
    if cb - ca >= 2:
        return a[:i] + chr((ca + cb) // 2)
    nxt = ord(a[i + 1]) if i + 1 < len(a) else 0x20
    return a[:i + 1] + chr(min(0x10FFFF, (nxt + 0x7F) // 2 + 1))


def key_ranges(conn: sqlite3.Connection, relation: str, parts: int
               ) -> list[tuple[Optional[str], Optional[str]]]:
    """About ``parts`` consecutive key ranges covering every row of ``relation``: cut at
    real keys found by index seeks at midpoints of the key space (no count is read)."""
    first = conn.execute("SELECT key_json FROM row_current WHERE relation = ? ORDER BY "
                         "key_json LIMIT 1", (relation,)).fetchone()
    last = conn.execute("SELECT key_json FROM row_current WHERE relation = ? ORDER BY "
                        "key_json DESC LIMIT 1", (relation,)).fetchone()
    if first is None or parts <= 1 or first[0] == last[0]:
        return [(None, None)]
    cuts: set[str] = set()

    def seek(sql: str, at: str) -> Optional[str]:
        got = conn.execute("SELECT key_json FROM row_current WHERE relation = ? AND key_json "
                           + sql + " LIMIT 1", (relation, at)).fetchone()
        return got[0] if got is not None else None

    def split(a: str, b: str, n: int) -> None:
        if n <= 1:
            return
        mid = _midpoint(a, b)
        got = seek(">= ? ORDER BY key_json", mid)
        if got is not None and a < got < b and got not in cuts:
            cuts.add(got)
            split(a, got, n // 2)
            split(got, b, n - n // 2)
            return
        # the midpoint fell past every key below b (keys use few of the characters there,
        # as digits do): the last key under it bounds where the keys are, and the part above
        # it is small, so the whole budget goes below it
        got = seek("< ? ORDER BY key_json DESC", mid)
        if got is not None and a < got < b and got not in cuts:
            cuts.add(got)
            split(a, got, n)
    split(first[0], last[0], parts)
    edges = [None, *sorted(cuts), None]
    return list(zip(edges[:-1], edges[1:]))


@dataclass
class Part:
    """One worker's share of a relation: rows of keys ``lo`` <= key < ``hi``."""

    relation: str
    rows: int = 0
    written: int = 0
    deleted: int = 0
    nul_cells: int = 0
    labelled: int = 0    # rows whose absence labels were written (set or cleared)
    sets: dict = field(default_factory=dict)
    error: Optional[str] = None


def _batches(rows: Iterable[Any], size: Optional[int] = None) -> Iterator[list[Any]]:
    size = size or CHUNK
    batch: list[Any] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _wait(written: int, *connections: Any) -> None:
    """The copy's pause (WAL rate, standby lag, box pressure: ``yield_to_box``), taken only
    while none of ``connections`` holds a transaction open (a wait of hours inside one would
    pin the live database's xmin horizon: vacuum stalls behind it). An open one: refused,
    said (the code is wrong, never the database)."""
    import psycopg
    for conn in connections:
        if conn is not None and conn.info.transaction_status != \
                psycopg.pq.TransactionStatus.IDLE:
            raise SyncError("a copy would wait inside an open transaction")
    yield_to_box(written)


def _rows_of(mirror: sqlite3.Connection, source: Source, lo: Optional[str],
             hi: Optional[str]) -> Iterator[Any]:
    return capture_rows(mirror, source) if source.capture else \
        mirror_rows(mirror, source.relation, lo=lo, hi=hi)


def _copy_part(pg: Any, mirror: sqlite3.Connection, source: Source, marks: Marks,
               nxt: str, lo: Optional[str], hi: Optional[str], part: Part) -> None:
    """COPY the rows of one key range into the new table ``nxt`` (no reader sees it before
    the swap), one short transaction per batch of ``CHUNK`` rows; the copy pauses between
    batches only (``_wait``)."""
    extra: set[str] = set()
    _schema, _name, table = pg_names(source.relation)
    labels_into = f"{STORE}.{q(next_absent(table))}"
    for batch in _batches(_rows_of(mirror, source, lo, hi)):
        _wait(sum(len(r["row_json"] or "") for r in batch), pg)
        labelled: list[tuple[Any, ...]] = []
        with pg.transaction():
            with pg.cursor() as cur:
                with cur.copy(f"COPY {STORE}.{q(nxt)} ({_columns_sql(source)}) FROM STDIN"
                              ) as copy:
                    for rec in batch:
                        values, hidden, nul = _row_values(source, marks, rec, extra)
                        if hidden:
                            part.sets.setdefault(values[3], hidden)
                        copy.write_row(values)
                        part.rows += 1
                        part.nul_cells += nul
                        got = _labels(rec)
                        if got != (None, None):
                            labelled.append((values[0], values[1], *got))
                _write_labels(cur, labels_into, labelled)
                part.labelled += len(labelled)
    part.written = part.rows


def _new_table(pg: Any, source: Source) -> str:
    """A new empty table beside the copy (``<table>__next``), the old one dropped."""
    _schema, _name, table = pg_names(source.relation)
    nxt = table[:55] + NEXT_SUFFIX
    space = _tablespace(pg)
    with pg.transaction():
        pg.execute(f"DROP TABLE IF EXISTS {STORE}.{q(nxt)}")
        pg.execute(f"DROP TABLE IF EXISTS {STORE}.{q(next_absent(table))}")
        pg.execute(table_ddl(nxt, source.columns, space, source.capture))
        # its labels beside it, keyed once filled (``_swap_in``)
        pg.execute(absent_ddl(next_absent(table), space, keyed=False))
    return nxt


def _drop_next(pg: Any, source: Source, nxt: str) -> None:
    """A failed whole copy's new tables dropped."""
    _schema, _name, table = pg_names(source.relation)
    pg.execute(f"DROP TABLE IF EXISTS {STORE}.{q(nxt)}")
    pg.execute(f"DROP TABLE IF EXISTS {STORE}.{q(next_absent(table))}")


def _swap_in(pg: Any, source: Source, marks: Marks, nxt: str, sets: Mapping[int, Any],
             rows: int, nul: int) -> None:
    """The new table indexed, then swapped in with its view, hide sets and catalog row in
    one short transaction."""
    schema, name, table = pg_names(source.relation)
    space = _tablespace(pg)
    tag = format(time.time_ns() & 0xFFFFFFFF, "08x")
    # the columns some row of the new copy withholds (as ``_masked`` reads them once swapped)
    masked = {c for got in sets.values() for _hidden, cols in got.values() for c in cols}
    link_keys = pg.execute("SELECT to_regprocedure('plx_ops.link_key(text)') IS NOT NULL"
                           ).fetchone()[0]
    with pg.transaction():
        for ddl in index_ddl(nxt, source, space, tag, masked, link_keys=bool(link_keys)):
            pg.execute(ddl)
        pg.execute(absent_key_ddl(next_absent(table), space))

    def swap(pg: Any) -> None:
        pg.execute(f"DROP VIEW IF EXISTS {q(schema)}.{q(name)}")
        pg.execute(f"DROP TABLE IF EXISTS {STORE}.{q(table)}")
        pg.execute(f"DROP TABLE IF EXISTS {STORE}.{q(absent_table(table))}")
        pg.execute(f"ALTER TABLE {STORE}.{q(nxt)} RENAME TO {q(table)}")
        pg.execute(f"ALTER TABLE {STORE}.{q(next_absent(table))} RENAME TO "
                   f"{q(absent_table(table))}")
        pg.execute(f"DELETE FROM {STORE}.hide_sets WHERE relation = %s", (source.relation,))
        _write_hide_sets(pg, source.relation, sets)
        masked = _masked(pg, source.relation)
        _install_view(pg, source, marks, masked, replace=False)
        _catalog(pg, source, marks, masked, rows, nul)
        _set_cursor(pg, source.relation, source.log)
    _locked(pg, swap)
    pg.execute(f"ANALYZE {STORE}.{q(table)}")
    pg.execute(f"ANALYZE {STORE}.{q(absent_table(table))}")


DIGEST_PAGE = 20000


# a copy row as the merges compare it: its digest and its absence labels (beside it)
_HELD = (f"t._key, t._run, t._digest, a.{LABELS[0]}, a.{LABELS[1]}")


def _held_from(table: str) -> str:
    return (f"{STORE}.{q(table)} t LEFT JOIN {STORE}.{q(absent_table(table))} a ON "
            "a._key = t._key AND a._run = t._run")


def _pg_digests(dsn: str, table: str, lo: Optional[str] = None, hi: Optional[str] = None,
                opened: Optional[list] = None
                ) -> Iterator[tuple[str, int, int, Optional[str], Optional[str]]]:
    """The copy's (key, run, digest, missing since, deleted) of one key range in key order,
    read on its own autocommit connection a page at a time by keyset (no read spans two
    pages, so nothing is held open while the merge waits). ``opened`` receives the
    connection (``_wait``)."""
    from operating.pg import pool
    within = (" AND t._key >= %(lo)s" if lo is not None else "") + \
        (" AND t._key < %(hi)s" if hi is not None else "")
    conn = pool.connect(dsn, attach_keys=False, autocommit=True)
    if opened is not None:
        opened.append(conn)
    try:
        after: Optional[tuple[str, int]] = None
        while True:
            page = conn.execute(
                f"SELECT {_HELD} FROM {_held_from(table)} WHERE true{within}"
                + (" AND (t._key, t._run) > (%(k)s, %(r)s)" if after else "")
                + f" ORDER BY t._key, t._run LIMIT {DIGEST_PAGE}",
                {"lo": lo, "hi": hi, "k": after[0] if after else None,
                 "r": after[1] if after else None}).fetchall()
            for row in page:
                yield row[0], int(row[1]), int(row[2]), row[3], row[4]
            if len(page) < DIGEST_PAGE:
                return
            after = (page[-1][0], int(page[-1][1]))
    finally:
        if opened is not None:
            opened.remove(conn)
        conn.close()


class _Deferred(Exception):
    """An incremental pass cannot safely refresh this copy."""


def _mirror_count(mirror: sqlite3.Connection, source: Source) -> int:
    # One autocommit statement. row_current also holds rows marked absent.
    row = mirror.execute(
        "SELECT s.*, c.n AS counter FROM relation_state s LEFT JOIN relation_change c "
        "ON c.relation=s.relation WHERE s.relation=?", (source.relation,)).fetchone()
    if (row is None or row["counter"] is None or row["counter"] != source.change
            or row["last_refresh_at"] != source.refreshed_at or row["row_count"] != source.rows
            or tuple(json.loads(row["columns_json"])) != source.columns
            or tuple(json.loads(row["key_columns_json"])) != source.key_columns):
        raise _Deferred("mirror_changed")
    absent = int(row["absent_count"] or 0) if "absent_count" in row.keys() else 0
    return dataclasses.replace(source, absent=absent).merge_rows


@dataclass
class _Admission:
    """Per-copy share of a serial run. Charge the greater of the indexed copy and
    the input bytes. This is a work budget, not a bound on WAL or free space."""
    available: int
    charged: int = 0
    source_bytes: int = 0
    paced_bytes: int = 0

    def charge(self, size: int) -> None:
        if size > self.available:
            raise _Deferred("over_budget")
        self.charged = max(self.charged, size)

    def rows(self, stream: Iterable[sqlite3.Row]) -> Iterator[sqlite3.Row]:
        for row in stream:
            self.source_bytes += len(row["row_json"].encode()) + len(row["key_json"].encode())
            self.charge(self.source_bytes)
            yield row

    def wait(self, *connections: Any) -> None:
        _wait(self.source_bytes - self.paced_bytes, *connections)
        self.paced_bytes = self.source_bytes

    def check(self, pg: Any, source: Source, marks: Marks) -> None:
        schema, name, table = pg_names(source.relation)
        # Recheck under the sync lock, then in the apply transaction. The initial
        # scheduling sizes are hints only. Never fix a stale view in this path.
        row = pg.execute(
            f"SELECT r.synced_change, r.key_columns, r.universe, pg_total_relation_size(t.oid), "
            "obj_description(v.oid, 'pg_class'), "
            "ARRAY(SELECT a.attname::text FROM pg_attribute a WHERE a.attrelid=t.oid "
            "AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum) "
            f"FROM {STORE}.relations r JOIN pg_class t ON t.oid=to_regclass(%s) "
            "JOIN pg_class v ON v.oid=to_regclass(%s) WHERE r.relation=%s "
            "AND r.pg_schema=%s AND r.pg_name=%s AND r.store_table=%s "
            "AND t.relkind='r' AND v.relkind='v' AND 'security_barrier=true'=ANY(v.reloptions) "
            "AND r.columns=%s AND r.marks_digest=%s",
            (f"{STORE}.{q(table)}", f"{q(schema)}.{q(name)}", source.relation,
             schema, name, table, list(source.columns), marks.digest)).fetchone()
        if (not row or tuple(row[1]) != source.key_columns or tuple(row[2]) != marks.universe
                or row[3] is None or row[4] != _view_comment(source)
                or row[5] != [*TABLE_HEAD, *source.columns]):
            raise _Deferred("requires_sync")
        if row[0] is None or source.change is None or source.change <= row[0]:
            raise _Deferred("counter_not_advanced")
        self.charge(int(row[3]))


@contextmanager
def _incremental_rate(dsn: str, state: Path) -> Iterator[None]:
    """One serial run, including direct callers. No credit from a previous run."""
    rate = float(os.environ.get(WAL_MB_ENV, WAL_MB_DEFAULT))
    if not math.isfinite(rate) or rate <= 0:
        raise SyncError("merge-only needs a positive WAL rate")
    previous = _RATE.copy()
    try:
        _RATE.update(mbps=rate, since=0.0, bytes=0, dsn=dsn, state=str(state), pg=None,
                     incremental=True)
        yield
    finally:
        if _RATE["pg"] is not None:
            _RATE["pg"].close()
        _RATE.clear()
        _RATE.update(previous)


def merge_only(dsn: str, state_dir: Path | str, budget_bytes: int,
               only: Sequence[str] = ()) -> tuple[list[Result], int]:
    """Serial, mirror-only incremental maintenance. No full copy, retire or view repair.
    Returns every requested status and total admitted bytes, including aborted work."""
    if type(budget_bytes) is not int or budget_bytes <= 0:
        raise SyncError("budget_bytes must be a positive integer")
    state = Path(state_dir).resolve()
    _WINDOWS["state"] = str(state)
    results: list[Result] = []
    charged = 0
    with _incremental_rate(dsn, state), closing(_connect_mirror(state / MIRROR)) as mirror:
        listed = {s.relation: s for s in sources(mirror) if "/" not in s.relation}
        wanted = set(only) if only else set(listed)
        if wanted - listed.keys():
            raise SyncError("unknown mirror relation")
        with closing(_open(dsn)) as pg:
            sizes = {r: (counter, size) for r, counter, size in pg.execute(
                f"SELECT relation, synced_change, pg_total_relation_size(to_regclass("
                f"'{STORE}.' || quote_ident(store_table))) FROM {STORE}.relations "
                "WHERE relation=ANY(%s)", (sorted(wanted),))}
            todo = []
            for name in sorted(wanted):
                counter, size = sizes.get(name, (None, None))
                if size is None or counter is None or listed[name].change is None:
                    results.append(Result(name, "requires_sync"))
                elif counter == listed[name].change:
                    results.append(Result(name, "unchanged"))
                else:
                    todo.append((size, name))
            for _, name in sorted(todo):
                source = listed[name]
                admission = _Admission(budget_bytes - charged)
                started = time.monotonic()
                if not _locked_relation(pg, name):
                    results.append(Result(name, "busy"))
                    continue
                try:
                    _check(source)
                    _mirror_count(mirror, source)
                    marks = marks_of(name, source.columns, (str(state),))
                    plan = _plan(pg, source, marks, False)
                    if plan != "merge":
                        raise _Deferred("unchanged" if plan == "unchanged" else "requires_sync")
                    admission.check(pg, source, marks)
                    part = Part(name)
                    _merge_part(dsn, pg, mirror, source, marks, None, None, part,
                                admission=admission)
                    result = Result(name, "merge", part.rows, part.written, part.deleted,
                                    part.nul_cells, labelled=part.labelled)
                except _Deferred as exc:
                    result = Result(name, str(exc))
                except Exception as exc:  # never log source text from a failing COPY
                    result = Result(name, "failed", error=type(exc).__name__)
                finally:
                    pg.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", (LOCK_SPACE, name))
                charged += admission.charged
                result.seconds = round(time.monotonic() - started, 1)
                results.append(result)
                if result.error:
                    break
    return results, charged


def _merge_part(dsn: str, pg: Any, mirror: sqlite3.Connection, source: Source,
                marks: Marks, lo: Optional[str], hi: Optional[str], part: Part, *,
                admission: Optional[_Admission] = None) -> None:
    """Write only the rows of one key range of ``source`` that changed, appeared or went:
    the mirror and the copy are read side by side in key order (bytes order on both:
    Python's str order is the code point order, which is the UTF-8 byte order SQLite and the
    "C" collation sort by); changed and new rows stream into a session table, gone keys into
    another, and one short transaction applies both with the hide sets they name and, when
    those withhold a column no row withheld before, the view that masks it."""
    _schema, _name, table = pg_names(source.relation)
    cols = _columns_sql(source)
    extra: set[str] = set()
    _stage_tables(pg, table)
    opened: list = []
    held = _pg_digests(dsn, table, lo, hi, opened)
    nxt = next(held, None)
    deletes: list[tuple[str, int]] = []
    stream = mirror_rows(mirror, source.relation, lo=lo, hi=hi)
    for batch in _batches(admission.rows(stream) if admission else stream):
        # the pause between batches: nothing of this merge holds a transaction open here
        if admission:
            admission.wait(pg, *opened)
        else:
            _wait(sum(len(r["row_json"] or "") for r in batch), pg, *opened)
        changed: list[list[Any]] = []
        relabel: list[tuple[Any, ...]] = []
        for rec in batch:
            key = (rec["key_json"], int(rec["run_index"]))
            while nxt is not None and (nxt[0], nxt[1]) < key:
                deletes.append((nxt[0], nxt[1]))
                nxt = next(held, None)
            part.rows += 1
            had = None
            if nxt is not None and (nxt[0], nxt[1]) == key:
                had, nxt = nxt, next(held, None)
            _compare(source, marks, rec, had, part, extra, changed, relabel)
        # one autocommit COPY a batch into the session tables
        _stage(pg, cols, changed, relabel)
    while nxt is not None:
        deletes.append((nxt[0], nxt[1]))
        nxt = next(held, None)
    if deletes:
        if admission:
            _wait(sum(len(key.encode()) + 4 for key, _ in deletes), pg, *opened)
        with pg.cursor() as cur, cur.copy("COPY raw_del (_key, _run) FROM STDIN") as copy:
            for key, run in deletes:
                copy.write_row((key, run))
    part.deleted = len(deletes)

    def apply(pg: Any) -> None:
        if admission:
            admission.check(pg, source, marks)
            if _mirror_count(mirror, source) != part.rows:
                raise _Deferred("mirror_changed")
        _apply_staged(pg, source, marks, part, bool(deletes), refuse_view=bool(admission))
        if admission:
            if _mirror_count(mirror, source) != part.rows:
                raise _Deferred("mirror_changed")
            pg.execute(f"UPDATE {STORE}.relations SET rows=%s, synced_change=%s, "
                       "source_refreshed_at=%s, synced_at=now(), nul_cells=greatest(nul_cells,%s) "
                       "WHERE relation=%s", (part.rows, source.change, source.refreshed_at,
                                             part.nul_cells, source.relation))
    _locked(pg, apply)
    pg.execute("DROP TABLE IF EXISTS pg_temp.raw_up, pg_temp.raw_del, pg_temp.raw_lab")


def _stage_tables(pg: Any, table: str) -> None:
    """The session tables a merge stages into: changed and new wide rows (``raw_up``), gone
    keys (``raw_del``), and rows whose absence labels moved, with their labels now (both
    none: cleared) (``raw_lab``)."""
    pg.execute("DROP TABLE IF EXISTS pg_temp.raw_up, pg_temp.raw_del, pg_temp.raw_lab")
    pg.execute(f"CREATE TEMP TABLE raw_up (LIKE {STORE}.{q(table)})")
    pg.execute('CREATE TEMP TABLE raw_del (_key text COLLATE "C", _run integer)')
    pg.execute(f'CREATE TEMP TABLE raw_lab (_key text COLLATE "C", _run integer, '
               f'{LABELS[0]} text, {LABELS[1]} text)')


def _compare(source: Source, marks: Marks, rec: Any, had: Optional[Sequence[Any]],
             part: Part, extra: set[str], changed: list, relabel: list) -> bool:
    """One mirror row against the copy's (``had``: key, run, digest, labels; None: the copy
    holds none): its wide row staged when its content moved or it is new, its labels when
    they moved. Whether the copy held it."""
    if had is None or not _same_row(int(had[2]), rec):
        values, hidden, nul = _row_values(source, marks, rec, extra)
        if hidden:
            part.sets.setdefault(values[3], hidden)
        part.nul_cells += nul
        part.written += 1
        changed.append(values)
    labels = _labels(rec)
    if labels != ((had[3], had[4]) if had is not None else (None, None)):
        relabel.append((rec["key_json"], int(rec["run_index"]), *labels))
        part.labelled += 1
    return had is not None


def _stage(pg: Any, cols: str, changed: Sequence[Sequence[Any]],
           relabel: Sequence[tuple[Any, ...]]) -> None:
    with pg.cursor() as cur:
        if changed:
            with cur.copy(f"COPY raw_up ({cols}) FROM STDIN") as copy:
                for values in changed:
                    copy.write_row(values)
        _write_labels(cur, "raw_lab", relabel)


def _apply_staged(pg: Any, source: Source, marks: Marks, part: Part, deletes: bool, *,
                  refuse_view: bool = False) -> None:
    """Inside the copy's lock: the staged rows (``raw_up``) upserted, the staged gone keys
    (``raw_del``) deleted, and the hide sets they name written, with the view that masks a
    column no row withheld before (``refuse_view``: a pass that may not make it defers)."""
    _schema, _name, table = pg_names(source.relation)
    cols = _columns_sql(source)
    if part.written:
        assign = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols.split(", ")
                           if c not in ("_key", "_run"))
        pg.execute(f"INSERT INTO {STORE}.{q(table)} ({cols}) SELECT {cols} FROM raw_up "
                   f"ON CONFLICT (_key, _run) DO UPDATE SET {assign}")
    if deletes:
        pg.execute(f"DELETE FROM {STORE}.{q(table)} t USING raw_del d "
                   "WHERE t._key = d._key AND t._run = d._run")
    absent = f"{STORE}.{q(absent_table(table))}"
    if deletes:   # a gone row's labels go with it
        pg.execute(f"DELETE FROM {absent} t USING raw_del d "
                   "WHERE t._key = d._key AND t._run = d._run")
    if part.labelled:   # labels moved: cleared ones deleted, changed ones set, new added
        held = f"t._key = l._key AND t._run = l._run"
        some = f"(l.{LABELS[0]} IS NOT NULL OR l.{LABELS[1]} IS NOT NULL)"
        pg.execute(f"DELETE FROM {absent} t USING raw_lab l WHERE {held} AND NOT {some}")
        pg.execute(f"UPDATE {absent} t SET {LABELS[0]} = l.{LABELS[0]}, {LABELS[1]} = "
                   f"l.{LABELS[1]} FROM raw_lab l WHERE {held} AND {some}")
        # a plain insert (one WAL record a row and its key's): no other writer of this key
        # range holds the relation's sync lock, so no conflict to resolve (ON CONFLICT's
        # speculative insert wrote a third record a row: 381 B a label against ~1.3 KB)
        pg.execute(f"INSERT INTO {absent} ({ABSENT_COLUMNS}) SELECT {ABSENT_COLUMNS} FROM "
                   f"raw_lab l WHERE {some} AND NOT EXISTS (SELECT 1 FROM {absent} t "
                   f"WHERE {held})")
    if part.sets:
        _write_hide_sets(pg, source.relation, part.sets)
        # the catalog row read under its lock: another part may have masked more
        before = pg.execute(f"SELECT masked FROM {STORE}.relations WHERE relation = %s "
                            "FOR UPDATE", (source.relation,)).fetchone()
        masked = _masked(pg, source.relation)
        if before is None or sorted(before[0] or []) != masked:
            if refuse_view:
                raise _Deferred("requires_sync")
            _install_view(pg, source, marks, masked, replace=False)
            pg.execute(f"UPDATE {STORE}.relations SET masked = %s WHERE relation = %s",
                       (masked, source.relation))


# A copy whose log window names more keys than this share of the rows a whole merge reads
# (present and absent: ``Source.merge_rows``) is merged whole: one keyed read a key costs a
# few random page reads of the mirror and of the copy, where the whole merge reads both in
# order. 12-18: the share was taken of the
# present rows only, so public.app_production_task (24,594 present, 9.05M absent: the Portal
# ETL re-inserts every row under a fresh id) was merged whole every run, 9.08M rows in 4 h,
# and plx-raw-sources ran into its 6 h timeout three runs of four.
KEYS_SHARE = 0.1
# keys one read of the mirror and of the copy names
KEY_BATCH = 500


def _log_window(pg: Any, mirror: sqlite3.Connection, source: Source
                ) -> tuple[Optional[list[str]], str]:
    """(the keys of ``source`` its copy's log window names, sorted; why None): None when
    the copy has no usable cursor (no log, another log, a cursor past the head or below
    what the log still holds) or the window names more than ``KEYS_SHARE`` of its rows."""
    log = source.log
    if log is None or source.capture:
        return None, "no_key_log"
    row = pg.execute(f"SELECT log_token, log_seq, log_mark FROM {STORE}.{CURSORS} WHERE "
                     "relation = %s", (source.relation,)).fetchone()
    if row is None:
        return None, "no_cursor"
    if row[0] != log.token:
        return None, "other_key_log"
    since = int(row[1])
    if since > log.seq:
        return None, "cursor_past_head"
    # an entry pruned is no entry to verify the cursor by: the cursor at the floor too
    if since < log.floor or (since and since == log.floor):
        return None, "cursor_pruned"
    if since:
        # the log entry the cursor stood on, still that one: else the mirror was restored
        # or replaced under the same token and its later writes reused these seqs
        if row[2] is None:
            return None, "cursor_unverified"
        if log_mark(mirror, since) != row[2]:
            return None, "cursor_entry_changed"
    keys = [r[0] for r in mirror.execute(
        "SELECT DISTINCT key_json FROM key_log WHERE relation = ? AND seq > ? AND seq <= ? "
        "ORDER BY key_json", (source.relation, since, log.seq))]
    # read again after the window: a prune that passed the cursor meanwhile took entries
    floor = mirror.execute("SELECT value FROM key_log_meta WHERE name = 'pruned_through'"
                           ).fetchone()
    if floor is not None and since < int(floor[0]):
        return None, "cursor_pruned"
    if len(keys) > max(1, int(source.merge_rows * KEYS_SHARE)):
        return None, f"keys_over_share:{len(keys)}"
    return keys, f"keys:{len(keys)}"


def _keys_part(dsn: str, pg: Any, mirror: sqlite3.Connection, source: Source, marks: Marks,
               keys: Sequence[str], part: Part) -> None:
    """Bring the copy up to the mirror for ``keys`` only (the log window: ``_log_window``):
    each key's mirror rows and copy rows read by key, the rows that changed or appeared and
    the runs that went staged as a merge stages them, then applied in one short transaction
    with the catalog's row count, counter and the copy's cursor moved to the log head the
    window was read to. ``part.rows``: the copy's rows after."""
    _schema, _name, table = pg_names(source.relation)
    cols = _columns_sql(source)
    extra: set[str] = set()
    _stage_tables(pg, table)
    deletes: list[tuple[str, int]] = []
    added = 0
    select = ("SELECT key_json, run_index, row_digest, first_seen_at, "
              "missing_from_source_since, deleted_in_source, row_json FROM row_current "
              "WHERE relation = ? AND key_json IN ({}) ORDER BY key_json, run_index")
    for at in range(0, len(keys), KEY_BATCH):
        batch = list(keys[at:at + KEY_BATCH])
        rows = mirror.execute(select.format(", ".join("?" for _ in batch)),
                              (source.relation, *batch)).fetchall()
        held = {(r[0], int(r[1])): r for r in pg.execute(
            f"SELECT {_HELD} FROM {_held_from(table)} WHERE t._key = ANY(%s)",
            (batch,)).fetchall()}
        changed: list[list[Any]] = []
        relabel: list[tuple[Any, ...]] = []
        for rec in rows:
            key = (rec["key_json"], int(rec["run_index"]))
            added += not _compare(source, marks, rec, held.pop(key, None), part, extra,
                                  changed, relabel)
        deletes.extend(sorted(held))   # runs the copy holds that the mirror no longer does
        _stage(pg, cols, changed, relabel)
        # the pause between batches: nothing of this pass holds a transaction open here
        _wait(sum(len(r["row_json"] or "") for r in rows), pg)
    if deletes:
        with pg.cursor() as cur, cur.copy("COPY raw_del (_key, _run) FROM STDIN") as copy:
            for key, run in deletes:
                copy.write_row((key, run))
    part.deleted = len(deletes)

    def apply(pg: Any) -> None:
        before = pg.execute(f"SELECT rows, nul_cells, synced_change FROM {STORE}.relations "
                            "WHERE relation = %s FOR UPDATE", (source.relation,)).fetchone()
        if before is None:
            raise SyncError(f"{source.relation}: the copy has no catalog row")
        _apply_staged(pg, source, marks, part, bool(deletes))
        part.rows = int(before[0]) + added - len(deletes)
        pg.execute(f"UPDATE {STORE}.relations SET rows = %s, synced_change = %s, "
                   "source_refreshed_at = %s, synced_at = now(), nul_cells = "
                   "greatest(nul_cells, %s) WHERE relation = %s",
                   (part.rows, source.change, source.refreshed_at, part.nul_cells,
                    source.relation))
        _set_cursor(pg, source.relation, source.log)
    _locked(pg, apply)
    pg.execute("DROP TABLE IF EXISTS pg_temp.raw_up, pg_temp.raw_del, pg_temp.raw_lab")


def _legacy(pg: Any, table: str) -> bool:
    """Whether a copy was made before the labels moved (its wide rows still hold them)."""
    return bool(pg.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(%s) AND "
        "attname = %s AND NOT attisdropped)", (f"{STORE}.{q(table)}", LABELS[0])).fetchone()[0])


def _move_labels(pg: Any, source: Source, marks: Marks) -> int:
    """Move the labels of a copy made before they moved (module doc), under the relation's
    sync lock (no other writer of the copy): its labelled rows' labels copied into the
    narrow table beside it in key pages of ``MOVE_PAGE`` rows (each one autocommit
    statement, the copy's pause between them: WAL rate, standby lag, pressure), keyed once
    filled (one index build), then in one short locked transaction the view made to read
    them and the two wide columns dropped (the catalog only: no row is rewritten). Readers
    read the wide columns until that transaction, the narrow table after it. A move cut
    short leaves the copy as it was (made again whole by the next sync). The labels moved."""
    _schema, _name, table = pg_names(source.relation)
    wide = f"{STORE}.{q(table)}"
    absent = f"{STORE}.{q(absent_table(table))}"
    space = _tablespace(pg)
    # nobody reads the narrow table before the switch: one an earlier move left goes
    pg.execute(f"DROP TABLE IF EXISTS {absent}")
    pg.execute(absent_ddl(absent_table(table), space, keyed=False))
    labelled = f"({LABELS[0]} IS NOT NULL OR {LABELS[1]} IS NOT NULL)"
    moved = 0
    after: Optional[tuple[str, int]] = None
    while True:
        edge = pg.execute(f"SELECT _key, _run FROM {wide}"
                          + (" WHERE (_key, _run) > (%s, %s)" if after else "")
                          + f" ORDER BY _key, _run OFFSET {MOVE_PAGE - 1} LIMIT 1",
                          after or ()).fetchone()
        within, args = "", []
        if after is not None:
            within, args = within + " AND (_key, _run) > (%s, %s)", args + list(after)
        if edge is not None:
            within, args = within + " AND (_key, _run) <= (%s, %s)", args + [edge[0], edge[1]]
        got = pg.execute(f"INSERT INTO {absent} ({ABSENT_COLUMNS}) SELECT {ABSENT_COLUMNS} "
                         f"FROM {wide} WHERE {labelled}{within}", args).rowcount
        moved += max(0, got)
        if edge is None:
            break
        after = (edge[0], int(edge[1]))
        # paced by what it wrote: the narrow rows (key, run and two labels)
        _wait(max(0, got) * 96, pg)
    pg.execute(absent_key_ddl(absent_table(table), space))
    masked = _masked(pg, source.relation)

    def switch(pg: Any) -> None:
        _install_view(pg, source, marks, masked, replace=False)
        pg.execute(f"ALTER TABLE {wide} DROP COLUMN {LABELS[0]}, DROP COLUMN {LABELS[1]}")
    _locked(pg, switch)
    pg.execute(f"ANALYZE {absent}")
    LOG.info(json.dumps({"raw_sources_labels_moved": source.relation, "rows": moved}))
    return moved


def _open(dsn: str) -> Any:
    from operating.pg import pool
    pg = pool.connect(dsn, attach_keys=False, autocommit=True)
    pg.execute("SET maintenance_work_mem = '512MB'")
    pg.execute("SET statement_timeout = 0")
    return pg


def _plan(pg: Any, source: Source, marks: Marks, force: bool) -> str:
    """full (new, its columns or markings changed), merge (its counter moved, or
    ``force``) or unchanged."""
    _schema, _name, table = pg_names(source.relation)
    had = pg.execute(f"SELECT columns, marks_digest, synced_change FROM {STORE}.relations "
                     "WHERE relation = %s", (source.relation,)).fetchone()
    # a copy without its own key is no copy (it is never merged into: copied whole again)
    exists = pg.execute("SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = "
                        "to_regclass(%s) AND contype = 'p')",
                        (f"{STORE}.{q(table)}",)).fetchone()[0]
    if not exists or had is None or list(had[0]) != list(source.columns) \
            or had[1] != marks.digest:
        return "full"
    if force or had[2] is None or source.change is None or int(had[2]) != source.change:
        # a capture group is small and keyed by path: copied whole when it moved
        return "full" if source.capture else "merge"
    return "unchanged"


def _check(source: Source) -> None:
    pg_names(source.relation)
    clash = set(source.columns) & set(META + INTERNAL + (CAPTURE_META if source.capture
                                                          else ()))
    if clash:
        raise SyncError(f"{source.relation}: source columns {sorted(clash)} clash with the "
                        "copy's own columns")


def _locked_relation(pg: Any, relation: str) -> bool:
    """This session holds the relation's sync lock (one sync of a relation box-wide)."""
    return bool(pg.execute("SELECT pg_try_advisory_lock(%s, hashtext(%s))",
                           (LOCK_SPACE, relation)).fetchone()[0])


def _finish(pg: Any, source: Source, marks: Marks, mode: str, rows: int, nul: int,
            result: Result) -> None:
    """After a merge (or nothing to do, or a keyed pass that wrote its own catalog row): the
    catalog row's counts and counter, and the view made again when an older shape made it."""
    schema, name, _t = pg_names(source.relation)
    if mode == "merge":
        def done(pg: Any) -> None:
            before = pg.execute(f"SELECT masked, nul_cells FROM {STORE}.relations WHERE "
                                "relation = %s FOR UPDATE", (source.relation,)).fetchone()
            # NUL cells of the rows written now are counted; kept rows' were counted when
            # written (the larger is kept until the next whole copy recounts)
            _catalog(pg, source, marks, list(before[0] or []), rows,
                     max(int(before[1] or 0), nul))
            # every row was read after the log head ``source.log`` was
            _set_cursor(pg, source.relation, source.log)
        _locked(pg, done)
    said = pg.execute("SELECT obj_description(to_regclass(%s), 'pg_class')",
                      (f"{q(schema)}.{q(name)}",)).fetchone()[0]
    if said != _view_comment(source):
        masked = list(pg.execute(f"SELECT masked FROM {STORE}.relations WHERE relation = %s",
                                 (source.relation,)).fetchone()[0])
        _locked(pg, lambda pg: _install_view(pg, source, marks, masked, False))
        if result.mode == "unchanged":
            result.mode = "view"


def sync_relation(dsn: str, mirror_path: Path, source: Source, state_dirs: Sequence[str],
                  force: bool = False) -> Result:
    """Bring one relation's copy up to the mirror in this process (module doc)."""
    started = time.monotonic()
    result = Result(source.relation, "unchanged")
    try:
        _check(source)
        marks = marks_of(source.relation, source.columns, state_dirs)
        pg = _open(dsn)
        try:
            _ensure_cursors(pg, dsn)
            if not _locked_relation(pg, source.relation):
                result.mode = "busy"
                return result
            mirror = _connect_mirror(Path(source.store_path) if source.capture
                                     else mirror_path)
            try:
                result.mode = _plan(pg, source, marks, force)
                if result.mode != "full" and _legacy(pg, pg_names(source.relation)[2]):
                    result.moved = _move_labels(pg, source, marks)
                part = Part(source.relation)
                keys: Optional[list[str]] = None
                if result.mode == "merge" and not force:
                    # the keys the log names since the copy's cursor, or why the copy is
                    # merged whole (said in the run's line)
                    keys, result.note = _log_window(pg, mirror, source)
                if keys is not None:
                    result.mode = "keys"
                    _keys_part(dsn, pg, mirror, source, marks, keys, part)
                    _finish(pg, source, marks, "keys", part.rows, part.nul_cells, result)
                elif result.mode == "full":
                    nxt = _new_table(pg, source)
                    _copy_part(pg, mirror, source, marks, nxt, None, None, part)
                    _swap_in(pg, source, marks, nxt, part.sets, part.rows, part.nul_cells)
                elif result.mode == "merge":
                    _merge_part(dsn, pg, mirror, source, marks, None, None, part)
                    _finish(pg, source, marks, "merge", part.rows, part.nul_cells, result)
                else:
                    _finish(pg, source, marks, "unchanged", 0, 0, result)
                result.rows, result.written, result.deleted, result.nul_cells = (
                    part.rows, part.written, part.deleted, part.nul_cells)
                result.labelled += part.labelled
            finally:
                mirror.close()
        finally:
            pg.close()
    except Exception as exc:  # noqa: BLE001 - said per relation; the run fails at its end
        result.error = f"{type(exc).__name__}: {str(exc)[:400]}"
        LOG.warning(json.dumps({"raw_sources_sync_failed": source.relation,
                                "error": result.error}))
    finally:
        result.seconds = round(time.monotonic() - started, 1)
    return result


def _pressure_ok(limit: float) -> bool:
    """Whether the box's I/O and memory pressure (``some avg10``) are under ``limit`` %
    (Postgres outranks this copy: a sync waits while the box is pressed)."""
    for name in ("io", "memory"):
        try:
            text = Path(f"/proc/pressure/{name}").read_text()
        except OSError:
            continue
        for line in text.splitlines():
            if line.startswith("some"):
                fields = dict(f.split("=", 1) for f in line.split()[1:])
                if float(fields.get("avg10", 0)) > limit:
                    return False
    return True


# this process's pressure line (``yield_to_box``): 0 never waits
_PRESSURE = [0.0]
# one wait for the box to calm down lasts at most this long, then the copy goes on (said):
# a box that stays pressed is never a reason for the copy to stop for good
PRESSURE_WAIT_SECONDS = 600.0
# WAL (owner 12-11: the standby never falls GBs behind a copy; its stream is paid egress):
# a run writes at most ``WAL_MB_ENV`` MB/s of source rows (shared by its workers), and waits
# while a standby has replayed more than ``LAG_MB_ENV`` MB behind the primary (the WAL
# shipper's status files, ``WAL_STATUS_ENV``; none: the rate alone)
WAL_MB_ENV, WAL_MB_DEFAULT = "PLX_RAW_WAL_MB_PER_S", 3.0
LAG_MB_ENV, LAG_MB_DEFAULT = "PLX_RAW_MAX_STANDBY_LAG_MB", 1024.0
WAL_STATUS_ENV, WAL_STATUS_DEFAULT = "PLX_RAW_WAL_STATUS_GLOB", "/data/plx-state/wal-ship/*/status.json"
LAG_WAIT_SECONDS = 3600.0   # how often a long wait on the standby is logged as an error
_RATE: dict[str, Any] = {"mbps": 0.0, "since": 0.0, "bytes": 0, "dsn": None, "pg": None,
                         "state": None}


def _lsn(text: str) -> int:
    hi, _, lo = str(text).partition("/")
    return (int(hi, 16) << 32) | int(lo, 16)


def standby_lag_mb() -> Optional[float]:
    """How far (MB) the furthest standby the WAL shipper feeds has replayed behind this
    primary now; None when no shipper status is held here or it cannot be read (said by
    the caller as "the rate alone")."""
    import glob
    files = glob.glob(os.environ.get(WAL_STATUS_ENV, WAL_STATUS_DEFAULT))
    if not files or not _RATE["dsn"]:
        return None
    try:
        if _RATE["pg"] is None or _RATE["pg"].closed:
            from operating.pg import pool
            _RATE["pg"] = pool.connect(_RATE["dsn"], attach_keys=False, autocommit=True)
        now = _lsn(_RATE["pg"].execute("SELECT pg_current_wal_lsn()::text").fetchone()[0])
        replayed = [_lsn(json.loads(Path(f).read_text())["replay_lsn"]) for f in files]
    except Exception as exc:  # noqa: BLE001 - said; the rate limit still holds
        LOG.warning(json.dumps({"raw_sources_lag_unread": f"{type(exc).__name__}: {exc}"[:200]}))
        return None
    return max(0, now - min(replayed)) / (1 << 20)


def _wait_file() -> Optional[Path]:
    state = _RATE.get("state")
    return Path(state) / "raw-sources" / f"lag-wait-{os.getpid()}.json" if state else None


def _say_waiting(began: Optional[dt.datetime], lag: float) -> None:
    """This process's lag wait as the ops alarm reads it (``ops_alarms_raw_sources``): the
    file while it waits (refreshed every poll), none once it goes on. Unwritable: logged (the
    hourly error still says it)."""
    path = _wait_file()
    if path is None:
        return
    try:
        if began is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"since": began.isoformat(), "seen": now, "lag_mb": lag,
                                   "pid": os.getpid()}), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        LOG.warning(json.dumps({"raw_sources_wait_file": f"{type(exc).__name__}: {exc}"[:200]}))


def yield_to_box(written: int = 0, *, pressure_deadline: Optional[float] = None) -> None:
    """Between two chunks of a copy: keep this worker's share of the WAL rate, wait while a
    standby is too far behind, and wait while the box's I/O or memory pressure is over this
    process's line (Postgres and the app outrank the copy). A join-index preflight
    can expire under pressure. This never shortens WAL pacing or a standby wait."""
    if _RATE["mbps"] > 0 and written:
        if not _RATE["since"]:
            _RATE["since"] = time.monotonic()
        _RATE["bytes"] += written
        ahead = _RATE["bytes"] / (_RATE["mbps"] * (1 << 20)) - (time.monotonic() - _RATE["since"])
        if ahead > 0:
            # A serial incremental pass may have only one batch at a very low
            # rate. It cannot carry unpaid pacing time into a later batch.
            time.sleep(ahead if _RATE.get("incremental") else min(ahead, 60.0))
        lag_line = float(os.environ.get(LAG_MB_ENV, LAG_MB_DEFAULT))
        waited = 0.0
        # never copied through: the copy waits for as long as the standby is behind; each
        # hour of it is logged as an error, and a run held past the unit's own bound
        # (TimeoutStartSec) fails and alarms (ops-unit-alarm; the timer's late_h too)
        began = None
        try:
            while True:
                lag = standby_lag_mb()
                if lag is None or lag <= lag_line:
                    break
                began = began or dt.datetime.now(dt.timezone.utc)
                _say_waiting(began, lag)   # the ops alarm reads it (ops_alarms_raw_sources)
                time.sleep(15.0)
                waited += 15.0
                if waited % LAG_WAIT_SECONDS == 0:
                    LOG.error(json.dumps({"raw_sources_standby_behind": f"{lag:.0f} MB behind "
                                          f"(line {lag_line:.0f} MB) for {waited / 3600:.1f} "
                                          "h; the copy waits"}))
        finally:
            if began is not None:
                _say_waiting(None, 0.0)
    limit = _PRESSURE[0]
    if not limit:
        return
    waited = 0.0
    while not _pressure_ok(limit) and waited < PRESSURE_WAIT_SECONDS:
        delay = 5.0
        if pressure_deadline is not None:
            delay = min(delay, pressure_deadline - time.monotonic())
            if delay <= 0:
                raise TimeoutError("join index pressure wait exhausted")
        time.sleep(delay)
        waited += delay
    if waited >= PRESSURE_WAIT_SECONDS:
        LOG.warning(json.dumps({"raw_sources_pressed": f"the box stayed over {limit}% "
                                f"pressure for {PRESSURE_WAIT_SECONDS:.0f} s; copying on"}))


def _settle(pressure: Any, dsn: Optional[str] = None, wal_mbps: float = 0.0,
            state: Optional[str] = None) -> None:
    try:
        os.nice(19)
    except OSError:
        pass
    _PRESSURE[0] = float(pressure or 0)
    _RATE.update(mbps=float(wal_mbps or 0), dsn=dsn, state=state)
    if state:
        _WINDOWS["state"] = str(state)
    yield_to_box()


def _worker(args: tuple) -> Result:
    dsn, mirror_path, source, state_dirs, force, (pressure, wal_share) = args
    _settle(pressure, dsn, wal_share, state_dirs[0] if state_dirs else None)
    return sync_relation(dsn, Path(mirror_path), source, state_dirs, force)


def _part_worker(args: tuple) -> Part:
    """One key range of a large relation (``sync``): copied into its new table, or merged."""
    dsn, mirror_path, source, state_dirs, (pressure, wal_share), mode, nxt, lo, hi = args
    _settle(pressure, dsn, wal_share, state_dirs[0] if state_dirs else None)
    part = Part(source.relation)
    try:
        marks = marks_of(source.relation, source.columns, state_dirs)
        pg = _open(dsn)
        mirror = _connect_mirror(Path(mirror_path))
        try:
            if mode == "full":
                _copy_part(pg, mirror, source, marks, nxt, lo, hi, part)
            else:
                _merge_part(dsn, pg, mirror, source, marks, lo, hi, part)
        finally:
            mirror.close()
            pg.close()
    except Exception as exc:  # noqa: BLE001 - said; the relation fails and is synced again
        part.error = f"{type(exc).__name__}: {str(exc)[:400]}"
        LOG.warning(json.dumps({"raw_sources_part_failed": source.relation,
                                "error": part.error}))
    return part


@dataclass
class _Large:
    """A large relation being synced in parts by the pool (``sync``)."""

    source: Source
    marks: Marks
    mode: str
    pg: Any
    nxt: Optional[str]
    parts: list
    started: float
    left: int = 0
    ranges: list = field(default_factory=list)
    moved: int = 0


def _say(got: Result) -> None:
    print(json.dumps({"relation": got.relation, "mode": got.mode, "rows": got.rows,
                      "written": got.written, "deleted": got.deleted,
                      "labelled": got.labelled, "seconds": got.seconds,
                      **({"labels_moved": got.moved} if got.moved else {}),
                      **({"note": got.note} if got.note else {}),
                      **({"error": got.error} if got.error else {})}), flush=True)


def _close_large(dsn: str, large: _Large) -> Result:
    """All parts of a large relation are back: swap the new table in (full) or finish the
    merge; a failed part fails the relation (a full copy's new table is dropped; a merge's
    applied parts stand and the counter is not moved, so the next run merges again)."""
    source = large.source
    result = Result(source.relation, large.mode,
                    rows=sum(p.rows for p in large.parts),
                    written=sum(p.written for p in large.parts),
                    deleted=sum(p.deleted for p in large.parts),
                    nul_cells=sum(p.nul_cells for p in large.parts),
                    labelled=sum(p.labelled for p in large.parts), moved=large.moved)
    pg = large.pg
    try:
        errors = [p.error for p in large.parts if p.error]
        if errors:
            if large.mode == "full" and large.nxt:
                _drop_next(pg, source, large.nxt)
            raise SyncError(f"{len(errors)} of {len(large.parts)} parts failed: {errors[0]}")
        if large.mode == "full":
            sets: dict = {}
            for p in large.parts:
                sets.update(p.sets)
            _swap_in(pg, source, large.marks, large.nxt, sets, result.rows, result.nul_cells)
        else:
            _finish(pg, source, large.marks, "merge", result.rows, result.nul_cells, result)
    except Exception as exc:  # noqa: BLE001 - said per relation; the run fails at its end
        result.error = f"{type(exc).__name__}: {str(exc)[:400]}"
        LOG.warning(json.dumps({"raw_sources_sync_failed": source.relation,
                                "error": result.error}))
    finally:
        pg.close()
        result.seconds = round(time.monotonic() - large.started, 1)
    return result


def sync(dsn: str, state_dir: Path | str, only: Sequence[str] = (), workers: int = 4,
         force: bool = False, pressure: float = 25.0, split_rows: int = SPLIT_ROWS,
         part_rows: int = PART_ROWS, wal_mbps: Optional[float] = None) -> list[Result]:
    """Bring every relation's copy (or ``only`` those) up to the mirror. A relation of more
    than ``split_rows`` rows that must be copied or merged is read in key ranges of about
    ``part_rows`` rows by the pool's workers at once (this process holds its lock, makes its
    new table and swaps it in when every part is back); the rest one worker each, the
    largest first."""
    state = Path(state_dir)
    _WINDOWS["state"] = str(state)
    mirror_path = state / MIRROR
    conn = _connect_mirror(mirror_path)
    try:
        listed = sources(conn)
    finally:
        conn.close()
    listed += capture_sources(state)
    if only:
        wanted = set(only)
        unknown = wanted - {s.relation for s in listed}
        if unknown:
            raise SyncError("not mirror relations: " + ", ".join(sorted(unknown)))
        listed = [s for s in listed if s.relation in wanted]
    listed.sort(key=lambda s: -s.rows)
    dirs = (str(state),)
    from operating.pg import pool
    with closing(pool.connect(dsn, attach_keys=False, autocommit=True)) as pg:
        _ensure_cursors(pg, dsn)   # the pool's workers start from this process: made once
    rate = float(os.environ.get(WAL_MB_ENV, WAL_MB_DEFAULT)) if wal_mbps is None else wal_mbps
    # each worker writes its share of the run's WAL rate (and waits on the standby's lag)
    share = (pressure, rate / max(1, workers))
    results: list[Result] = []
    large: dict[str, _Large] = {}
    whole: list[Source] = []
    for source in listed:
        if source.rows <= split_rows:
            whole.append(source)
            continue
        started = time.monotonic()
        try:
            _check(source)
            marks = marks_of(source.relation, source.columns, dirs)
            pg = _open(dsn)
        except Exception as exc:  # noqa: BLE001 - said per relation
            results.append(Result(source.relation, "full", error=f"{type(exc).__name__}: "
                                                                 f"{str(exc)[:400]}"))
            _say(results[-1])
            continue
        if not _locked_relation(pg, source.relation):
            pg.close()
            results.append(Result(source.relation, "busy"))
            _say(results[-1])
            continue
        mode = _plan(pg, source, marks, force)
        moved = 0
        if mode != "full" and _legacy(pg, pg_names(source.relation)[2]):
            try:
                moved = _move_labels(pg, source, marks)
            except Exception as exc:  # noqa: BLE001 - said per relation
                pg.close()
                results.append(Result(source.relation, mode, error=f"{type(exc).__name__}: "
                                                                    f"{str(exc)[:400]}"))
                _say(results[-1])
                continue
        if mode == "unchanged":
            got = Result(source.relation, "unchanged", moved=moved)
            _finish(pg, source, marks, "unchanged", 0, 0, got)
            pg.close()
            results.append(got)
            _say(got)
            continue
        mirror = _connect_mirror(mirror_path)
        try:
            if mode == "merge" and not force and _log_window(pg, mirror, source)[0] is not None:
                # a keyed pass reads only the log's keys: one worker, which takes the lock
                pg.close()
                whole.append(source)
                continue
            ranges = key_ranges(mirror, source.relation,
                                min(MAX_PARTS, max(2, -(-source.rows // part_rows))))
        finally:
            mirror.close()
        nxt = _new_table(pg, source) if mode == "full" else None
        large[source.relation] = _Large(source, marks, mode, pg, nxt, [], started,
                                        left=len(ranges), ranges=ranges, moved=moved)
    from ontology import parent_watch
    # the workers die with this run (a killed sync leaves no copier behind)
    with cf.ProcessPoolExecutor(max_workers=max(1, workers),
                                **parent_watch.pool_init()) as pool_:
        futures: dict[Any, tuple[str, str]] = {}
        for name, big in large.items():
            for lo, hi in big.ranges:
                futures[pool_.submit(_part_worker, (dsn, str(mirror_path), big.source, dirs,
                                                    share, big.mode, big.nxt, lo, hi))] = \
                    ("part", name)
        for source in whole:
            futures[pool_.submit(_worker, (dsn, str(mirror_path), source, dirs, force,
                                           share))] = ("whole", source.relation)
        for done in cf.as_completed(futures):
            kind, name = futures[done]
            if kind == "whole":
                results.append(done.result())
                _say(results[-1])
                continue
            big = large[name]
            big.parts.append(done.result())
            big.left -= 1
            if big.left == 0:
                results.append(_close_large(dsn, big))
                _say(results[-1])
    _retire(dsn, {s.relation for s in listed} if not only else None)
    return results


def _indexed(pg: Any, table: str, usable: Sequence[tuple[str, ...]]
             ) -> tuple[set[tuple[str, ...]], list[str]]:
    """Valid index prefixes and only interrupted in-place builds of current join keys.

    Full-copy indexes end in _jN. Other indexes, including unique or partial indexes,
    are never ours to remove. A timed-out concurrent build may already be READY.
    """
    got: set[tuple[str, ...]] = set()
    broken: list[str] = []
    for name, valid, cols, plain in pg.execute(
            "SELECT c.relname, i.indisvalid, array(SELECT a.attname::text FROM "
            "unnest(i.indkey) WITH ORDINALITY k(n, o) JOIN pg_attribute a ON a.attrelid = "
            "i.indrelid AND a.attnum = k.n ORDER BY k.o), "
            "c.relkind = 'i' AND am.amname = 'btree' AND NOT i.indisunique AND "
            "NOT i.indisexclusion AND i.indpred IS NULL AND i.indexprs IS NULL AND "
            "i.indnkeyatts = i.indnatts FROM pg_index i JOIN pg_class c ON "
            "c.oid = i.indexrelid JOIN pg_am am ON am.oid = c.relam "
            "WHERE i.indrelid = to_regclass(%s)",
            (f"{STORE}.{q(table)}",)).fetchall():
        cols = tuple(cols or ())
        if not valid:
            if plain and cols in usable and re.fullmatch(
                    re.escape(table[:40]) + r"_[0-9a-f]{8}_j", name):
                broken.append(name)
            continue
        got.update(cols[:n] for n in range(1, len(cols) + 1))
    return got, broken


def _join_index_blocked(pg: Any, table: str, older_than_s: float) -> bool:
    """Observe only metadata. Concurrent builds wait for old database snapshots
    and target writers. An assigned XID by itself is neither. VACUUM on other
    tables does not hold up validation. A restricted role may see no start time
    for others' snapshots. Granted target locks are still visible in pg_locks.
    This hint does not replace the advisory lock or DDL's own lock timeout.
    """
    return bool(pg.execute(
        "SELECT EXISTS (SELECT FROM pg_stat_activity a WHERE a.datname = current_database() "
        "AND a.pid <> pg_backend_pid() AND a.backend_xmin IS NOT NULL "
        "AND a.xact_start < now() - make_interval(secs => %s) "
        "AND a.backend_type IS DISTINCT FROM 'autovacuum worker' "
        "AND NOT EXISTS (SELECT FROM pg_stat_progress_vacuum v WHERE v.pid = a.pid)) "
        "OR EXISTS (SELECT FROM pg_locks l WHERE l.locktype = 'relation' AND l.granted "
        "AND l.pid IS DISTINCT FROM pg_backend_pid() "
        "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
        "AND l.relation = to_regclass(%s) AND l.mode NOT IN ('AccessShareLock', 'RowShareLock'))",
        (older_than_s, f"{STORE}.{q(table)}")).fetchone()[0])


@dataclass
class _JoinWindow:
    """One elapsed wait allowance across all pending joins. Each candidate gets
    a pressure check and a probe even after the allowance runs out: a writer
    on one table need not delay the next. No transaction or copy lock spans a
    sleep. Existing builds and their WAL and standby pacing are separate.
    """
    remaining: float

    def ready(self, pg: Any, table: str) -> bool:
        deadline = time.monotonic() + self.remaining
        interval = LOCK_TIMEOUT_MS / 1000.0
        try:
            try:
                yield_to_box(pressure_deadline=deadline)
            except TimeoutError:
                return False
            while _join_index_blocked(pg, table, interval / 2):
                delay = min(interval, deadline - time.monotonic())
                if delay <= 0:
                    return False
                time.sleep(delay)
            return True
        finally:
            self.remaining = max(0.0, deadline - time.monotonic())


def _retry_join_index(pg: Any, relation: str, table: str, usable: Sequence[tuple[str, ...]],
                      cols: tuple[str, ...], space: Optional[str]) -> Optional[Result]:
    """Recheck under the copy lock so overlapping retries cannot drop a live build.
    Release the lock before any WAL or standby wait. A cleanup failure stops this table.
    """
    got = Result(relation, "index")
    yield_to_backup()   # a DROP INDEX CONCURRENTLY under the dump fails it as a swap does
    if not _locked_relation(pg, relation):
        got.error = "index cleanup deferred: relation busy"
        return got
    try:
        pg.execute(f"SET lock_timeout = {LOCK_TIMEOUT_MS}")
        have, broken = _indexed(pg, table, usable)
        for name in broken:
            pg.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {STORE}.{q(name)}")
        if cols in have:
            return None
        tag = format(time.time_ns() & 0xFFFFFFFF, "08x")
        name = f"{table[:40]}_{tag}_j"
        try:
            pg.execute(f"CREATE INDEX CONCURRENTLY {q(name)} ON {STORE}.{q(table)} "
                       f"({', '.join(q(c) for c in cols)})"
                       + (f" TABLESPACE {q(space)}" if space else ""))
        except Exception as exc:  # a late timeout can leave a fully written index
            got.error = f"index build failed: {type(exc).__name__}"
        size = pg.execute("SELECT pg_relation_size(to_regclass(%s))",
                          (f"{STORE}.{q(name)}",)).fetchone()[0]
    finally:
        pg.execute("RESET lock_timeout")
        pg.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", (LOCK_SPACE, relation))
    got.note = f"{', '.join(cols)}: {int(size or 0)} bytes"
    yield_to_box(int(size or 0))
    return got


def ensure_join_indexes(dsn: str, only: Sequence[str] = (), pressure: float = 0.0,
                        wal_mbps: float = 0.0, state: Optional[str] = None) -> list[Result]:
    """Every copy holds an index on each join the map tells the model to use
    (``join_indexes``): a copy made before the map named a join (or before the copies
    indexed joins) is indexed in place, CONCURRENTLY. Readers continue. Each build takes
    the same relation lock as a sync and releases it before waiting on WAL or standby lag.
    Only interrupted in-place indexes of current joins are cleaned up. Report one Result
    per index built or failed (mode index) and one per ineligible join (join_unindexed).
    A failed attempt fails the run and defers the remaining joins on that table.
    """
    from operating.pg import pool
    if pressure or wal_mbps:
        _settle(pressure, dsn, wal_mbps, state)   # this process waits as a copy's worker does
    pg = pool.connect(dsn, attach_keys=False, autocommit=True)
    out: list[Result] = []
    try:
        catalog_rows = pg.execute(f"SELECT relation, store_table, columns, masked FROM "
                                  f"{STORE}.relations ORDER BY relation").fetchall()
        space = _tablespace(pg)
        window = _JoinWindow(LOCK_TRIES * LOCK_TIMEOUT_MS / 1000.0)
        for relation, table, columns, masked in catalog_rows:
            if only and relation not in only:
                continue
            usable, other = join_indexes(relation, list(columns or ()), masked or ())
            for cols in other:
                why = ("withheld from some reader: the view reads it through its withholding"
                       if set(cols) & set(masked or ()) else "not a column of the copy")
                out.append(Result(relation, "join_unindexed", note=f"{', '.join(cols)}: {why}"))
                print(json.dumps({"relation": relation, "mode": "join_unindexed",
                                  "columns": list(cols), "why": why}), flush=True)
            if not usable:
                continue
            have, broken = _indexed(pg, table, usable)
            for cols in usable:
                if cols in have and not broken:
                    continue
                started = time.monotonic()
                try:
                    if window.ready(pg, table):
                        got = _retry_join_index(pg, relation, table, usable, cols, space)
                    else:
                        got = Result(relation, "index", error=(
                            "index deferred: pressure, old snapshot or target writer persisted"))
                except Exception as exc:  # cleanup or accounting failed, no more DDL here
                    got = Result(relation, "index", error=f"index retry failed: {type(exc).__name__}")
                broken = []
                if got is None:
                    continue
                if got.error:
                    LOG.warning(json.dumps({"raw_sources_index_failed": relation,
                                            "columns": list(cols), "error": got.error}))
                got.seconds = round(time.monotonic() - started, 1)
                print(json.dumps({"relation": relation, "mode": "index", "columns": list(cols),
                                  "note": got.note, "seconds": got.seconds,
                                  **({"error": got.error} if got.error else {})}), flush=True)
                out.append(got)
                if got.error:
                    break   # never retry a just-failed build in the same pass
    finally:
        pg.close()
    return out


def _retire(dsn: str, present: Optional[set[str]]) -> None:
    """Drop the copies of relations the mirror no longer holds (whole runs only)."""
    if present is None:
        return
    from operating.pg import pool
    pg = pool.connect(dsn, attach_keys=False, autocommit=True)
    try:
        gone = [r for r in pg.execute(f"SELECT relation, pg_schema, pg_name, store_table FROM "
                                      f"{STORE}.relations").fetchall() if r[0] not in present]
        for relation, schema, name, table in gone:
            def drop(pg: Any, relation=relation, schema=schema, name=name, table=table) -> None:
                pg.execute(f"DROP VIEW IF EXISTS {q(schema)}.{q(name)}")
                pg.execute(f"DROP TABLE IF EXISTS {STORE}.{q(table)}")
                pg.execute(f"DROP TABLE IF EXISTS {STORE}.{q(absent_table(table))}")
                pg.execute(f"DELETE FROM {STORE}.hide_sets WHERE relation = %s", (relation,))
                pg.execute(f"DELETE FROM {STORE}.relations WHERE relation = %s", (relation,))
                pg.execute(f"DELETE FROM {STORE}.{CURSORS} WHERE relation = %s", (relation,))
            _locked(pg, drop)
            print(json.dumps({"relation": relation, "mode": "retired"}), flush=True)
    finally:
        pg.close()


# ---------------------------------------------------------------------------- reading

def catalog(pg: Any) -> dict[str, dict[str, Any]]:
    """``schema.name`` -> its copy's catalog row (the store's own role reads it)."""
    try:
        # whole rows as JSON: a catalog made before its units column read as before
        rows = [(j["relation"], j["pg_schema"], j["pg_name"], j["columns"], j["universe"],
                 j["marks_digest"], j["masked"], j["rows"], j["source_refreshed_at"],
                 j["synced_at"], j.get("units") or [])
                for (j,) in pg.execute(f"SELECT to_jsonb(r) FROM {STORE}.relations r")]
    except Exception as exc:  # noqa: BLE001 - said by the caller (not_ready), never empty
        raise SyncError(f"the raw sources catalog cannot be read: {type(exc).__name__}: "
                        f"{str(exc).splitlines()[0][:200] if str(exc) else ''}") from None
    return {f"{r[1]}.{r[2]}": {"relation": r[0], "schema": r[1], "name": r[2],
                               "columns": list(r[3]), "universe": list(r[4]),
                               "marks_digest": r[5], "masked": list(r[6]), "rows": int(r[7]),
                               "captured_at": r[8], "synced_at": r[9], "units": list(r[10])}
            for r in rows}


def named_any(sql: Any) -> bool:
    """Whether a statement qualifies any name with a source system's schema (cheap: no
    catalog read for a statement that names none)."""
    from operating.ontology_tools_sql_check import qualified_schemas
    return isinstance(sql, str) and bool(qualified_schemas(sql, VIEW_SCHEMAS))


def named(sql: str, known: Mapping[str, Any], unknown: Optional[list] = None) -> list[str]:
    """The copies a statement names (``schema.relation`` of ``VIEW_SCHEMAS`` that the
    catalog holds), as the statement check reads its tokens; ``unknown`` collects the
    qualified names the catalog does not hold (a newer copy, or an alias's column)."""
    from operating.ontology_tools_sql_check import _tokens
    try:
        tokens = _tokens(sql)
    except Exception:  # noqa: BLE001 - the statement check refuses it by name
        return []
    out = []
    for i in range(len(tokens) - 2):
        kind, tok = tokens[i]
        if kind in ("word", "qident") and tok.lower() in VIEW_SCHEMAS \
                and tokens[i + 1] == ("punct", ".") and tokens[i + 2][0] in ("word", "qident"):
            name = f"{tok.lower()}.{tokens[i + 2][1].lower() if tokens[i + 2][0] == 'word' else tokens[i + 2][1]}"
            if name in known:
                out.append(name)
            elif unknown is not None:
                unknown.append(name)
    return sorted(set(out))


def reader_settings(door: Any, relations: Mapping[str, Mapping[str, Any]],
                    state_dirs: Sequence[str]) -> tuple[dict[str, str], dict[str, str]]:
    """(the transaction-local settings a call reading ``relations`` sets, {relation:
    why refused}) for a reader whose ``operating.source_rows.Door`` is ``door``: a relation
    is readable when ``door.relation`` opens it (whole or with withheld columns) and, for a
    reader who does not hold every marking, its copy was marked as the code marks it now."""
    from operating import source_rows
    readable: list[str] = []
    units: set[str] = set()
    refused: dict[str, str] = {}
    for name, entry in sorted(relations.items()):
        if "/" in entry["relation"]:
            # a capture store group: its store's class, its entity set's markings (BC: a
            # set no type binds is read by no one but the owner), and its units this
            # person may read (``source_rows.SourceRows._versions_rows``' decisions)
            store, _, rest = entry["relation"].partition("/")
            kind = rest.partition("/")[0]
            klass, why = door.kind_class(f"{store}/{kind}")
            gate = door.gate(klass, why)
            if gate:
                refused[name] = gate
                continue
            source, marked = marking_of(entry["relation"])
            if not door.owner and source is not None and not door.bound(source, marked):
                refused[name] = (f"no record type binds {marked}, so there are no markings "
                                 "to read its rows by (the owner's only)")
                continue
            mine = [u for u in entry.get("units") or () if door.full or door.owner
                    or door.may_read(u)]
            if not mine:
                refused[name] = ("this person's access does not include "
                                 + ", ".join(entry.get("units") or ["its units"]))
                continue
            units.update(mine)
        else:
            status, why = door.relation(source_rows.PORTAL, entry["relation"],
                                        f"api:{entry['relation']}", entry["columns"])
            if status == source_rows.REFUSED:
                refused[name] = why
                continue
        if not (door.owner or door.full) and entry["marks_digest"] != current_digest(
                entry["relation"], entry["columns"], state_dirs):
            refused[name] = ("its copy was marked under other markings than the code reads "
                             "now; the next sync marks it again")
            continue
        readable.append(entry["relation"])
    settings = {"plx.raw_read": json.dumps(sorted(readable)),
                "plx.raw_held": json.dumps(sorted(door.held)),
                "plx.raw_whole": "on" if (door.owner or door.full) else "off",
                "plx.raw_owner": "on" if door.owner else "off",
                "plx.raw_units": json.dumps(sorted(units)),
                # A guarded view is a security-barrier subquery: no join can look rows up in
                # it by key, so a nested loop re-reads the whole view once per outer row.
                # Its filters are opaque to the planner (a withheld cell's CASE, the guard),
                # which estimates an outer side of 1 row: 12-14 an Ask GL read planned so
                # re-read 1.24M journal lines per header row (about 2,000): 300 s, 1.6 s as
                # a hash join (s7d3d standby, as plx_sql_reader). A planner choice only:
                # every row is still read.
                "enable_nestloop": "off"}
    return settings, refused


def service_read(pg: Any, views: Sequence[str], *, owner: bool) -> None:
    """In the caller's transaction: what a service's own read of the views ``views``
    (``<schema>.<name>`` of a mirror system: ``SYSTEMS``; a capture group's view is refused)
    sets to read them as a full reader (every row and cell, as a read
    of the business tables themselves); ``owner``: the people rule's rows too (as a read of
    ``records``' own table, which holds them). A session whose role does not hold the views'
    grant reads them as ``READER_ROLE`` (a member's ``SET ROLE``; any other: the read fails,
    said by the caller)."""
    mirror = {view: source for source, view in SYSTEMS.items()}
    relations = []
    for v in views:   # the door names a copy by its mirror relation (public.x for portal.x)
        schema, dot, name = str(v).partition(".")
        if not dot or schema not in mirror or not name:
            raise ValueError(f"{v}: not a view of a mirror relation ({sorted(mirror)})")
        relations.append(f"{mirror[schema]}.{name}")
    for name, value in (("plx.raw_read", json.dumps(sorted(set(relations)))),
                        ("plx.raw_held", "[]"), ("plx.raw_whole", "on"),
                        ("plx.raw_owner", "on" if owner else "off"), ("plx.raw_units", "[]")):
        pg.execute("SELECT set_config(%s, %s, true)", (name, value))
    # a role without the schema's USAGE cannot even name the view (has_table_privilege raises)
    lacks = pg.execute(
        "SELECT bool_or(CASE WHEN has_schema_privilege(split_part(v, '.', 1), 'USAGE') THEN "
        "NOT has_table_privilege(v, 'SELECT') ELSE true END) FROM unnest(%s::text[]) v",
        (list(views),)).fetchone()[0]
    if lacks:
        pg.execute(f"SET LOCAL ROLE {READER_ROLE}")


def status(dsn: str) -> dict[str, Any]:
    from operating.pg import pool
    pg = pool.connect(dsn, attach_keys=False, autocommit=True)
    try:
        got = catalog(pg)
        size = pg.execute(f"SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0) FROM "
                          f"pg_class c WHERE c.relnamespace = '{STORE}'::regnamespace AND "
                          f"c.relkind = 'r'").fetchone()[0]
    finally:
        pg.close()
    by = {}
    for entry in got.values():
        s = by.setdefault(entry["schema"], {"relations": 0, "rows": 0})
        s["relations"] += 1
        s["rows"] += entry["rows"]
    return {"schemas": by, "bytes": int(size),
            "oldest_sync": min((e["synced_at"] for e in got.values() if e["synced_at"]),
                               default=None)}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m operating.pg.raw_sources")
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--state-dir", default=os.environ.get("PLX_STATE_DIR", "/data/plx-state"))
    s.add_argument("--workers", type=int, default=4)
    s.add_argument("--only", action="append", default=[])
    s.add_argument("--force", action="store_true", help="merge even when the counter did not move")
    s.add_argument("--wal-mb-per-s", type=float, default=None,
                   help=f"source rows written per second, the run's whole (default ${WAL_MB_ENV} "
                        f"or {WAL_MB_DEFAULT}; 0: no rate)")
    s.add_argument("--pressure", type=float, default=25.0,
                   help="wait while io/memory pressure some avg10 is over this %% (0: never)")
    m = sub.add_parser("merge-only", help="merge changed mirror copies without schema changes")
    m.add_argument("--state-dir", default=os.environ.get("PLX_STATE_DIR", "/data/plx-state"))
    m.add_argument("--only", action="append", default=[])
    m.add_argument("--budget-bytes", required=True, type=int,
                   help="positive cumulative budget for indexed copies or larger source inputs")
    sub.add_parser("status")
    sub.add_parser("linked-documents", help="measure the mapped tables' linked documents "
                   "into the map file (raw_sources_map.json), said beside the map")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    if getattr(args, "state_dir", None):
        _WINDOWS["state"] = str(args.state_dir)
    from operating.pg import config
    dsn = config.dsn()
    if args.cmd == "linked-documents":
        import psycopg
        from operating.pg import config
        with psycopg.connect(config.dsn()) as pg:
            print(f"linked documents measured for {write_linked_documents(pg)} mapped tables")
        return 0
    if args.cmd == "status":
        print(json.dumps(status(dsn), indent=1, default=str))
        return 0
    if args.cmd == "merge-only":
        if args.budget_bytes <= 0:
            parser.error("--budget-bytes must be positive")
        _settle(25.0)  # nice and pressure; merge_only scopes the rate to this run
        results, charged = merge_only(dsn, args.state_dir, args.budget_bytes, args.only)
        counts: dict[str, int] = {}
        for result in results:
            counts[result.mode] = counts.get(result.mode, 0) + 1
            if result.mode != "unchanged":
                _say(result)
        print(json.dumps({"counts": counts, "charged_bytes": charged,
                          "budget_bytes": args.budget_bytes}), flush=True)
        return int(any(r.error for r in results))
    results = sync(dsn, args.state_dir, args.only, args.workers, args.force, args.pressure,
                   wal_mbps=args.wal_mb_per_s)
    # then every copy's map joins indexed (copies made since included), at the run's pace
    rate = float(os.environ.get(WAL_MB_ENV, WAL_MB_DEFAULT)) if args.wal_mb_per_s is None \
        else args.wal_mb_per_s
    results += ensure_join_indexes(dsn, args.only, args.pressure, rate, args.state_dir)
    failed = [r for r in results if r.error]
    print(json.dumps({"relations": len({r.relation for r in results if r.mode not in (
                          "index", "join_unindexed")}), "failed": len(failed),
                      "full": sum(r.mode == "full" for r in results),
                      "merged": sum(r.mode == "merge" for r in results),
                      "keyed": sum(r.mode == "keys" for r in results),
                      "busy": sum(r.mode == "busy" for r in results),
                      "indexed": sum(r.mode == "index" and not r.error for r in results),
                      "joins_unindexed": sum(r.mode == "join_unindexed" for r in results),
                      "written": sum(r.written for r in results),
                      "deleted": sum(r.deleted for r in results),
                      "labelled": sum(r.labelled for r in results)}), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
