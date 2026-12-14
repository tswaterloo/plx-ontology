"""Converting existing rows to ciphertext: copy-and-swap, partitioned, parallel, resumable, with
a rollback, so that once a table is switched no plaintext row version of it is left in the
database files (the old table is dropped whole, never updated in place).

Why copy-and-swap and not UPDATE + VACUUM FULL: an UPDATE writes every row twice (the new
version and, until a rewrite, the old plaintext one) and VACUUM FULL then rewrites the table
again under an ACCESS EXCLUSIVE lock for its whole run (hours for search.chunks). Here the
ciphertext rows are written once, into a shadow table in the given tablespace (the /data2
headroom), while the source stays readable and writable; a trigger records every key changed
meanwhile; the swap is a short lock (final catch-up, renames, views, grants, policies,
sequences, triggers). The source then stays as ``<table>__plain`` until ``finish`` drops it,
so a rollback is a rename back (after the swap, with the rows written since copied back,
opened). Each step is bounded (``--max-minutes``, default 110: no step over 2 hours) and
resumable from ``crypto.convert_parts`` (a part is committed with its rows, so a stopped run
redoes at most the parts in flight).

A table's conversion is a spec (JSON), written by whoever owns the encrypted columns:

    {"table": "biz.emails", "key": "id",
     "columns": [{"source": "subject", "target": "subject_enc", "class": "comms",
                  "scope_sql": "mailbox_scope", "period_sql": "to_char(sent_at, 'YYYY-MM')",
                  "drop_source": true}],
     "tablespace": "plx_data2", "parts": 64, "workers": 8,
     "drop_indexes": ["emails_subject_trgm"], "views_sql": "path/to/views.sql",
     "keyring": "production", "label": {"access_class": "access_class", "handle": "handle"}}

``label`` (required) names the row's access label as the crypto service's door reads it (its
``access_class`` and ``handle`` SQL over the row, the same as the service's column config):
every value is sealed as a v2 envelope bound to it, so a row relabelled afterwards does not
open through the door until it is sealed again with its new label. ``"label": null`` says the
column is not served through the door (v1, unbound; the door refuses such values). A missing
``label`` fails closed: the spec must say which.

``scope_sql`` and ``period_sql`` are SQL expressions over the row (the scope an opaque id); a
row whose source value is not NULL but whose scope or period is NULL stops the run (never
sealed under a guessed scope). The AAD names the spec's table (stable across the swap), the
target column and the key value, so a ciphertext copied to another row does not open. Every
unknown spec field, class, missing column, FK-referenced table, or a dependent view without
``views_sql`` fails closed before anything is written.

Composite keys (``"key": ["src", "field"]``, value_cells): the row key in the AAD is each key
value's text, length-prefixed and concatenated (``row_key``: unambiguous for any text), the
change capture and the staging table carry the key columns typed, so every join and delete
uses the key's index; parts are ranges of the leading key column (a sample's percentiles on a
large table, so planning never sorts it).

Partitioned tables (``link_rows``): converted leaf by leaf, each leaf a copy-and-swap of its own
(parts under ``max_minutes``), the AAD naming the parent (a reader never needs the leaf). The
parent first gets the bytea targets (a catalog change) and ``constraints_sql`` restates every
CHECK that reads a sealed column; a leaf's sources stay as columns (a partition has its
parent's columns) and hold NULL where the value was sealed; the swap detaches the plain leaf
and attaches the converted one under the same bound (a CHECK of the bound, built with the empty
shadow, spares the validation scan). ``finish`` drops the plain leaves; once every leaf is
finished the parent drops the sources marked ``drop_source`` (no plaintext is left in them).

Rows selected by ``only_where`` (a column of mixed values): only those rows pass through this
process; the others are copied by the server as they are, so a table where 3% of the rows are
personal costs about a server-side copy plus 3% of the sealing.

Guards (BRIEF-COMMON WAL budget and disk floor): before each part the standby lag (the largest
``pg_stat_replication`` replay lag) must be under 8 GB, else the run pauses until it is under
2 GB; the tablespace's file system must keep ``min_free_gb`` (default 75) free after the part's
estimated size, else the run stops (resumable).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import dataclasses
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Callable, Iterable, Optional, Sequence

import psycopg
from psycopg import sql

from operating.crypto.classes import DataClass
from operating.crypto.envelope import AccessLabel, Envelope, Field
from operating.crypto.errors import CryptoError
from operating.crypto.keys import KeyRing

LAG_PAUSE_BYTES = 8 * 1024 ** 3
LAG_RESUME_BYTES = 2 * 1024 ** 3
DEFAULT_MIN_FREE_GB = 75.0
DEFAULT_MAX_MINUTES = 110.0
# above this many rows (the catalog's estimate) part bounds come from a sample's percentiles,
# never from sorting the whole table
EXACT_PARTS_MAX_ROWS = 5_000_000
SPEC_FIELDS = {"table", "key", "columns", "tablespace", "parts", "workers", "drop_indexes",
               "views_sql", "keyring", "batch_rows", "min_free_gb", "drop_columns",
               "constraints_sql", "label"}
LABEL_FIELDS = {"access_class", "handle"}
COLUMN_FIELDS = {"source", "target", "class", "scope_sql", "period_sql", "drop_source",
                 "only_where"}
_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
BOUND_CHECK = "plx_convert_bound"
STATE_DDL = """
CREATE SCHEMA IF NOT EXISTS crypto;
CREATE TABLE IF NOT EXISTS crypto.convert_parts (
  tbl text NOT NULL, part int NOT NULL, lo text, hi text,
  state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'done')),
  rows bigint, seconds real, done_at timestamptz, PRIMARY KEY (tbl, part));
ALTER TABLE crypto.convert_parts ADD COLUMN IF NOT EXISTS sealed bigint;
CREATE TABLE IF NOT EXISTS crypto.convert_state (
  tbl text PRIMARY KEY, step text NOT NULL, detail jsonb NOT NULL DEFAULT '{}',
  at timestamptz NOT NULL DEFAULT now());
"""


class ConvertError(CryptoError):
    """A conversion that may not start or continue; nothing half-done is reported as done."""


@dataclass(frozen=True)
class Column:
    source: str
    target: str
    data_class: DataClass
    scope_sql: str
    period_sql: str
    drop_source: bool
    only_where: Optional[str] = None   # seal only these rows (the rest keep their plaintext)


@dataclass(frozen=True)
class Label:
    """The SQL of a row's access label (``envelope.AccessLabel``): its class (an integer) and
    its handle (text, or None when the door reads no handle)."""
    access_class_sql: str
    handle_sql: Optional[str]


@dataclass
class Spec:
    schema: str
    name: str
    keys: tuple[str, ...]
    columns: list[Column]
    tablespace: Optional[str] = None
    parts: int = 16
    workers: int = 4
    batch_rows: int = 5000
    drop_indexes: list[str] = field(default_factory=list)
    views_sql: Optional[str] = None
    keyring: Optional[str] = None
    min_free_gb: float = DEFAULT_MIN_FREE_GB
    # derived copies that leave with the conversion (a word index, an embedding rebuilt
    # sealed elsewhere): not in the converted table, their indexes not rebuilt; a rollback
    # after the swap leaves them NULL on the rows written since (their owner rebuilds them)
    drop_columns: list[str] = field(default_factory=list)
    # partitioned tables: SQL run on the parent when it is prepared ({table} = the parent),
    # restating every CHECK that reads a sealed source (its rows then hold NULL there)
    constraints_sql: Optional[str] = None
    # a leaf of a partitioned table (``expand``): the parent's name (same schema), its bound,
    # the parent's sources marked drop_source (dropped from the parent once every leaf is done)
    parent: Optional[str] = None
    bound: Optional[str] = None
    parent_drops: tuple[str, ...] = ()
    # the row's access label every value is bound to (None: explicitly unbound, v1)
    label: Optional[Label] = None

    @property
    def key(self) -> str:
        """The leading key column (parts are ranges of it)."""
        return self.keys[0]

    @property
    def table(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def sealed_table(self) -> str:
        """The table the AAD names: the parent for a leaf (stable across swaps and leaves)."""
        return f"{self.schema}.{self.parent}" if self.parent else self.table

    def ident(self, suffix: str = "") -> sql.Composed:
        return sql.Identifier(self.schema, self.name + suffix)

    @property
    def shadow(self) -> str:
        return self.name + "__enc"

    @property
    def plain(self) -> str:
        return self.name + "__plain"

    @property
    def changes(self) -> str:
        return self.name + "__chg"

    @property
    def back(self) -> str:
        return self.name + "__chgback"


def row_key(values: Sequence[Any]) -> str:
    """The AAD row key of a row from its key values. One key: its text (``str``), as before.
    A composite key: each value's text, length-prefixed (``<length>:<text>``) and concatenated,
    so no two key tuples share a row key whatever their text holds."""
    texts = [v if isinstance(v, str) else str(v) for v in values]
    if len(texts) == 1:
        return texts[0]
    return "".join(f"{len(t)}:{t}" for t in texts)


def row_key_sql(keys: Sequence[str], alias: Optional[str] = None) -> str:
    """``row_key`` in SQL over the row alias (the one definition readers open with)."""
    return _row_key_sql(Spec("s", "t", tuple(keys), []), alias).as_string(None)


def _row_key_sql(spec: Spec, alias: Optional[str] = None) -> sql.Composable:
    cols = [sql.Identifier(alias, k) if alias else sql.Identifier(k) for k in spec.keys]
    if len(cols) == 1:
        return sql.SQL("{}::text").format(cols[0])
    return sql.SQL(" || ").join(
        sql.SQL("length({c}::text)::text || ':' || {c}::text").format(c=c) for c in cols)


def load_spec(data: dict | str | Path) -> Spec:
    if not isinstance(data, dict):
        data = json.loads(Path(data).read_text("utf-8"))
    extra = set(data) - SPEC_FIELDS
    if extra:
        raise ConvertError(f"unknown spec fields: {', '.join(sorted(extra))}")
    table = str(data.get("table") or "")
    if table.count(".") != 1 or not all(_IDENT.match(p) for p in table.split(".")):
        raise ConvertError("spec table must be schema.table (lower-case identifiers)")
    raw_key = data.get("key")
    keys = tuple(str(k) for k in raw_key) if isinstance(raw_key, list) else (str(raw_key or ""),)
    if not keys or len(keys) > 4 or not all(_IDENT.match(k) for k in keys) \
            or len(set(keys)) != len(keys):
        raise ConvertError("spec needs a key column (or a list of up to 4 distinct ones)")
    columns = []
    for raw in data.get("columns") or []:
        extra = set(raw) - COLUMN_FIELDS
        if extra:
            raise ConvertError(f"unknown column fields: {', '.join(sorted(extra))}")
        try:
            data_class = DataClass(raw.get("class"))
        except ValueError as error:
            raise ConvertError(f"unknown data class {raw.get('class')!r}") from error
        if data_class in (DataClass.SEARCH, DataClass.BACKUP):
            raise ConvertError(f"class {data_class.value} is not a column class")
        source, target = str(raw.get("source") or ""), str(raw.get("target") or "")
        if not (_IDENT.match(source) and _IDENT.match(target)) or source == target:
            raise ConvertError("a column needs distinct source and target identifiers")
        if source in keys or target in keys:
            raise ConvertError(f"{source}: a key column is never sealed")
        if not raw.get("scope_sql") or not raw.get("period_sql"):
            raise ConvertError(f"{source}: scope_sql and period_sql are required")
        columns.append(Column(source, target, data_class, str(raw["scope_sql"]),
                              str(raw["period_sql"]), bool(raw.get("drop_source", True)),
                              raw.get("only_where") or None))
        if columns[-1].only_where and columns[-1].drop_source:
            raise ConvertError(f"{source}: only_where keeps the source column (drop_source false)")
    if not columns:
        raise ConvertError("spec has no columns")
    if data.get("keyring") is not None and data.get("keyring") not in KEYRINGS:
        raise ConvertError(f"unknown keyring {data.get('keyring')!r}")
    drops = [str(c) for c in data.get("drop_columns") or []]
    if any(not _IDENT.match(c) for c in drops) or set(drops) & (
            {c.source for c in columns} | {c.target for c in columns} | set(keys)):
        raise ConvertError("drop_columns must be other columns than the key and the sealed ones")
    if "label" not in data:
        raise ConvertError("spec needs \"label\": the row's access label the values are bound "
                           "to ({\"access_class\": sql, \"handle\": sql or null}), or null "
                           "for values the crypto service's door never serves")
    raw_label, label = data["label"], None
    if raw_label is not None:
        if not isinstance(raw_label, dict) or set(raw_label) - LABEL_FIELDS \
                or not isinstance(raw_label.get("access_class"), str) \
                or not raw_label["access_class"].strip() \
                or not isinstance(raw_label.get("handle"), (str, type(None))) \
                or (isinstance(raw_label.get("handle"), str) and not raw_label["handle"].strip()):
            raise ConvertError("label is {\"access_class\": sql, \"handle\": sql or null}")
        label = Label(raw_label["access_class"], raw_label.get("handle"))
    schema, name = table.split(".")
    return Spec(schema, name, keys, columns, data.get("tablespace"),
                int(data.get("parts") or 16), int(data.get("workers") or 4),
                int(data.get("batch_rows") or 5000), list(data.get("drop_indexes") or []),
                data.get("views_sql"), data.get("keyring"),
                float(data.get("min_free_gb", DEFAULT_MIN_FREE_GB)), drops,
                data.get("constraints_sql"), label=label)


def rehearsal_keyring() -> KeyRing:
    """Spark rehearsals only: dev KEKs in ``PLX_CRYPTO_DEV_KEYFILE`` (made on first use, 0600;
    ``LocalDevProvider`` refuses without ``PLX_CRYPTO_LOCAL_DEV=1``), data keys in memory: what
    a rehearsal seals opens only inside its own process (it measures, it is not a backup)."""
    from operating.crypto.keys import MemoryKeyStore
    from operating.crypto.local import LocalDevProvider
    path = Path(os.environ.get("PLX_CRYPTO_DEV_KEYFILE") or "")
    if not str(path) or str(path) == ".":
        raise ConvertError("PLX_CRYPTO_DEV_KEYFILE is not set")
    if not path.exists():
        LocalDevProvider.create_key_file(path, ["dev-comms", "dev-identity"])
    return KeyRing(MemoryKeyStore(), LocalDevProvider(path),
                   {DataClass.COMMS: "dev-comms", DataClass.IDENTITY: "dev-identity"})


def _frag(text: str) -> sql.SQL:
    """A spec's SQL fragment in a statement executed with parameters ('%' doubled, so a
    modulo or a LIKE pattern is not read as a placeholder)."""
    return sql.SQL(text.replace("%", "%%"))


def production_keyring() -> KeyRing:
    """The crypto service's key table with an ENCRYPT-ONLY writer (``operating.crypto_service.
    capture.writer_keyring``, config ``PLX_CRYPTO_SERVICE_CONFIG``): the conversion seals with
    fresh per-run keys it can never unwrap, so no process but the crypto service ever holds a
    key that opens the converted rows. A spec's ``scope_sql`` must then be a capture-batch
    scope (``'all:capture-batch:<run>'``) and ``period_sql`` a month; anything else is refused
    by the key provider. ``rollback`` after a swap needs the rows opened: not possible here."""
    from operating.crypto_service.capture import writer_keyring
    path = os.environ.get("PLX_CRYPTO_SERVICE_CONFIG") or ""
    if not path:
        raise ConvertError("PLX_CRYPTO_SERVICE_CONFIG is not set")
    return writer_keyring(Path(path))


KEYRINGS: dict[str, Callable[[], KeyRing]] = {"rehearsal": rehearsal_keyring,
                                               "production": production_keyring}


def load_keyring(name: str) -> KeyRing:
    """The keyring a spec names (``rehearsal`` or ``production``): a fixed list, no import
    by name."""
    factory = KEYRINGS.get(name)
    if factory is None:
        raise ConvertError(f"unknown keyring {name!r} (one of {', '.join(KEYRINGS)})")
    return factory()


# -- catalog checks -----------------------------------------------------------------------

def _regclass(conn, schema: str, name: str) -> Optional[int]:
    row = conn.execute("SELECT to_regclass(%s)::oid", (f'"{schema}"."{name}"',)).fetchone()
    return row[0] if row else None


def _columns(conn, oid: int) -> list[tuple[str, str]]:
    return conn.execute(
        "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = %s "
        "AND attnum > 0 AND NOT attisdropped ORDER BY attnum", (oid,)).fetchall()


def _key_types(conn, spec: Spec, table: Optional[str] = None) -> list[str]:
    types = dict(_columns(conn, _regclass(conn, spec.schema, table or spec.name)))
    return [types[k] for k in spec.keys]


def _checks_reading(conn, oid: int, columns: Iterable[str]) -> list[tuple[str, set[str]]]:
    """The CHECK constraints of ``oid`` that read any of ``columns``: (name, every column
    each one reads)."""
    want = set(columns)
    out = []
    for name, cols in conn.execute(
            "SELECT k.conname, array(SELECT a.attname FROM pg_attribute a WHERE a.attrelid = "
            "k.conrelid AND a.attnum = ANY(k.conkey)) FROM pg_constraint k WHERE k.conrelid = %s "
            "AND k.contype = 'c'", (oid,)).fetchall():
        if want & set(cols):
            out.append((name, set(cols)))
    return out


def _constraint_problems(conn, oid: int, spec: Spec) -> list[str]:
    """Constraints that a conversion would break or silently lose: a CHECK that reads a
    dropped source (DROP COLUMN takes it with it), a CHECK that reads a kept source without
    its target, or NOT NULL on a kept source (its sealed rows hold NULL there)."""
    problems = []
    for name, cols in _checks_reading(conn, oid, [c.source for c in spec.columns]):
        for c in spec.columns:
            if c.source not in cols:
                continue
            if (c.drop_source and not spec.parent) or c.target not in cols:
                problems.append(f"{name} reads {c.source}")
    kept = [c.source for c in spec.columns if not c.drop_source or spec.parent]
    for (col,) in conn.execute("SELECT attname FROM pg_attribute WHERE attrelid = %s AND "
                               "attnotnull AND attname = ANY(%s)", (oid, kept)).fetchall():
        problems.append(f"NOT NULL on {col} (its sealed rows hold NULL there)")
    return sorted(set(problems))


def check(conn, spec: Spec, *, planning: bool = False) -> dict[str, Any]:
    """What would refuse the conversion (fail closed) and the table's dependents
    (``planning``: dependent views are reported, not refused). A partitioned table is checked
    through its leaves (``expand``)."""
    oid = _regclass(conn, spec.schema, spec.name)
    if oid is None:
        raise ConvertError(f"{spec.table} does not exist")
    kind, parent = conn.execute(
        "SELECT relkind, (SELECT inhparent FROM pg_inherits WHERE inhrelid = c.oid) "
        "FROM pg_class c WHERE oid = %s", (oid,)).fetchone()
    children = conn.execute("SELECT count(*) FROM pg_inherits WHERE inhparent = %s",
                            (oid,)).fetchone()[0]
    if kind == "p":
        raise ConvertError(f"{spec.table} is partitioned: convert it leaf by leaf (expand)")
    if spec.parent:
        if parent != _regclass(conn, spec.schema, spec.parent):
            raise ConvertError(f"{spec.table} is not a partition of {spec.schema}.{spec.parent}")
    elif kind != "r" or parent or children:
        raise ConvertError(f"{spec.table} is inherited or a partition: convert its parent")
    types = dict(_columns(conn, oid))
    missing = [c for c in list(spec.keys) + [c.source for c in spec.columns] + spec.drop_columns
               if c not in types]
    if missing:
        raise ConvertError(f"{spec.table} has no column(s) {', '.join(missing)}")
    if spec.parent:   # the parent gave every leaf the targets (prepare_parent)
        absent = [c.target for c in spec.columns if types.get(c.target) != "bytea"]
        if absent and not planning:
            raise ConvertError(f"{spec.table}: the parent has no bytea target(s) "
                               f"{', '.join(absent)} (prepare the parent first)")
    else:
        taken = [c.target for c in spec.columns if c.target in types]
        if taken:
            raise ConvertError(f"target column(s) already exist: {', '.join(taken)}")
    unique = [list(r[0]) for r in conn.execute(
        "SELECT array(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY u(n, o) "
        "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = u.n ORDER BY u.o) "
        "FROM pg_index i WHERE i.indrelid = %s AND i.indisunique AND i.indpred IS NULL "
        "AND i.indexprs IS NULL", (oid,)).fetchall()]
    if list(spec.keys) not in unique:
        raise ConvertError(f"key {', '.join(spec.keys)} has no unique index on {spec.table}")
    fks = conn.execute("SELECT conname FROM pg_constraint WHERE confrelid = %s", (oid,)).fetchall()
    if fks:
        raise ConvertError(f"{spec.table} is referenced by foreign keys: {[f[0] for f in fks]}")
    problems = _constraint_problems(conn, oid, spec)
    if problems and not planning:
        raise ConvertError(f"{spec.table}: CHECK constraints over sealed columns ({'; '.join(problems)})"
                           ": restate them (a partitioned table's constraints_sql), never dropped "
                           "silently")
    views = dependent_views(conn, oid)
    if views and not spec.views_sql and not planning:
        raise ConvertError(f"{spec.table} has dependent views {views}: the spec needs views_sql")
    return {"oid": oid, "views": views, "constraints_to_restate": problems}


def dependent_views(conn, oid: int) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT v.oid::regclass::text FROM pg_depend d JOIN pg_rewrite r ON r.oid = d.objid "
        "JOIN pg_class v ON v.oid = r.ev_class WHERE d.refobjid = %s AND v.oid <> %s "
        "ORDER BY 1", (oid, oid)).fetchall()]


# -- partitioned tables -------------------------------------------------------------------

def is_partitioned(conn, spec: Spec) -> bool:
    oid = _regclass(conn, spec.schema, spec.name)
    if oid is None:
        raise ConvertError(f"{spec.table} does not exist")
    return conn.execute("SELECT relkind FROM pg_class WHERE oid = %s", (oid,)).fetchone()[0] == "p"


def expand(conn, spec: Spec) -> list[Spec]:
    """The specs to convert: the table itself, or for a partitioned table one spec per leaf
    (its bound read from the catalog; the AAD names the parent; every source kept as a column
    of NULLs where sealed). Sub-partitioned tables and a sealed partition key are refused."""
    if spec.parent or not is_partitioned(conn, spec):
        return [spec]
    oid = _regclass(conn, spec.schema, spec.name)
    keycols = {r[0] for r in conn.execute(
        "SELECT a.attname FROM pg_partitioned_table p JOIN pg_attribute a ON a.attrelid = "
        "p.partrelid AND a.attnum = ANY(p.partattrs::int2[]) WHERE p.partrelid = %s", (oid,))}
    sealed = {c.source for c in spec.columns} | {c.target for c in spec.columns}
    if keycols & sealed or not keycols:
        raise ConvertError(f"{spec.table}: its partition key {sorted(keycols)} is sealed or "
                           "an expression")
    if spec.drop_columns:
        raise ConvertError(f"{spec.table}: a partition keeps its parent's columns (no drop_columns)")
    leaves = conn.execute(
        "SELECT c.relname, c.relkind, pg_get_expr(c.relpartbound, c.oid), n.nspname "
        "FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_namespace n ON "
        "n.oid = c.relnamespace WHERE i.inhparent = %s ORDER BY c.relname", (oid,)).fetchall()
    if not leaves:
        raise ConvertError(f"{spec.table} has no partitions")
    out = []
    for name, kind, bound, schema in leaves:
        if kind != "r" or schema != spec.schema or name.endswith(("__enc", "__plain")):
            raise ConvertError(f"{spec.table}: partition {schema}.{name} is not a plain leaf "
                               "of the same schema (sub-partitioned or a leftover)")
        out.append(dataclasses.replace(
            spec, name=name, parent=spec.name, bound=bound, constraints_sql=None, views_sql=None,
            parent_drops=tuple(c.source for c in spec.columns if c.drop_source),
            columns=[dataclasses.replace(c, drop_source=False) for c in spec.columns]))
    return out


def prepare_parent(conn, spec: Spec, *, lock_timeout: str = "10s") -> dict:
    """A partitioned table's own step before its leaves: the bytea targets on the parent
    (catalog only), then ``constraints_sql``; refused if a CHECK would still break. The
    constraints as they were are kept in the state for ``rollback_parent``."""
    conn.execute(STATE_DDL)
    if not is_partitioned(conn, spec):
        raise ConvertError(f"{spec.table} is not partitioned")
    expand(conn, spec)   # refuses what cannot be converted leaf by leaf
    step, _ = step_of(conn, spec)
    if step is not None:
        raise ConvertError(f"{spec.table} is already at step {step}")
    oid = _regclass(conn, spec.schema, spec.name)
    saved = conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                         "WHERE conrelid = %s AND contype = 'c'", (oid,)).fetchall()
    types = dict(_columns(conn, oid))
    conn.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(lock_timeout)))
    added = []
    for c in spec.columns:
        if c.target in types:
            raise ConvertError(f"{spec.table}: target {c.target} already exists")
        conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN {} bytea").format(
            spec.ident(), sql.Identifier(c.target)))
        added.append(c.target)
    if spec.constraints_sql:
        conn.execute(Path(spec.constraints_sql).read_text("utf-8").replace(
            "{table}", f"{spec.schema}.{spec.name}"))
    leaf_view = dataclasses.replace(spec, parent=spec.name,
                                    columns=[dataclasses.replace(c, drop_source=False)
                                             for c in spec.columns])
    problems = _constraint_problems(conn, oid, leaf_view)
    if problems:
        conn.rollback()
        raise ConvertError(f"{spec.table}: CHECK constraints over sealed columns after "
                           f"constraints_sql: {'; '.join(problems)}")
    _state(conn, spec, "parent_prepared", targets=added,
           constraints=[[n, d] for n, d in saved])
    conn.commit()
    return {"targets": added, "leaves": [s.name for s in expand(conn, spec)]}


def finish_parent(conn, spec: Spec) -> dict:
    """After every leaf is finished: ``views_sql`` (views over the parent that read a source
    about to go), then drop the parent's sources marked drop_source (their sealed rows hold
    NULL, so no plaintext goes with them; a catalog change). A view still reading one stops
    it (Postgres refuses the drop; nothing is dropped)."""
    step, _ = step_of(conn, spec)
    if step != "parent_prepared":
        raise ConvertError(f"{spec.table} is at step {step}, not parent_prepared")
    leaves = expand(conn, spec)
    left = [s.name for s in leaves if step_of(conn, s)[0] != "finished"]
    if left:
        raise ConvertError(f"{spec.table}: leaves not finished: {', '.join(left)}")
    dropped = []
    if spec.views_sql:   # views over the parent that read a source about to go
        conn.execute(Path(spec.views_sql).read_text("utf-8"))
    for c in spec.columns:
        if c.drop_source:
            conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                spec.ident(), sql.Identifier(c.source)))
            dropped.append(c.source)
    for s in leaves:
        conn.execute("DELETE FROM crypto.convert_state WHERE tbl = %s", (s.table,))
        conn.execute("DELETE FROM crypto.convert_parts WHERE tbl = %s", (s.table,))
    _state(conn, spec, "finished", dropped=dropped)
    conn.commit()
    return {"dropped": dropped}


def rollback_parent(conn, spec: Spec) -> str:
    """After every leaf is rolled back: the targets leave the parent (refused while any row
    holds a sealed value: a writer that already seals must be switched back first) and its
    CHECK constraints are as they were."""
    step, detail = step_of(conn, spec)
    if step != "parent_prepared":
        raise ConvertError(f"{spec.table} is at step {step}: only a prepared parent rolls back")
    leaves = expand(conn, spec)
    busy = [s.name for s in leaves if step_of(conn, s)[0] is not None]
    if busy:
        raise ConvertError(f"{spec.table}: roll back the leaves first: {', '.join(busy)}")
    for c in spec.columns:
        if conn.execute(sql.SQL("SELECT 1 FROM {} WHERE {} IS NOT NULL LIMIT 1").format(
                spec.ident(), sql.Identifier(c.target))).fetchone():
            raise ConvertError(f"{spec.table}.{c.target} holds sealed values: rows were "
                               "written sealed; switch the writer back and open them first")
    oid = _regclass(conn, spec.schema, spec.name)
    saved = {n: d for n, d in detail.get("constraints") or []}
    now = dict(conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                            "WHERE conrelid = %s AND contype = 'c'", (oid,)).fetchall())
    for name, definition in now.items():
        if saved.get(name) != definition:
            conn.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                spec.ident(), sql.Identifier(name)))
    for c in spec.columns:
        conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
            spec.ident(), sql.Identifier(c.target)))
    for name, definition in saved.items():
        if now.get(name) != definition:
            conn.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} {}").format(
                spec.ident(), sql.Identifier(name), sql.SQL(definition)))
    conn.execute("DELETE FROM crypto.convert_state WHERE tbl = %s", (spec.table,))
    conn.commit()
    return step


# -- guards -------------------------------------------------------------------------------

def standby_lag_bytes(conn) -> int:
    row = conn.execute("SELECT coalesce(max(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)), 0) "
                       "FROM pg_stat_replication").fetchone()
    return int(row[0] or 0)


def wait_for_lag(read_lag: Callable[[], int], sleep: Callable[[float], None] = time.sleep,
                 log: Callable[[str], None] = print) -> int:
    """Pause while the standby lag is over 8 GB, until it is under 2 GB; the pauses taken."""
    lag, pauses = read_lag(), 0
    if lag <= LAG_PAUSE_BYTES:
        return 0
    while lag > LAG_RESUME_BYTES:
        pauses += 1
        log(f"standby lag {lag / 1024 ** 3:.1f} GB: paused")
        sleep(30)
        lag = read_lag()
    return pauses


def tablespace_path(conn, spec: Spec) -> Path:
    if not spec.tablespace:
        return Path(conn.execute("SELECT current_setting('data_directory')").fetchone()[0])
    row = conn.execute("SELECT pg_tablespace_location(oid) FROM pg_tablespace WHERE spcname = %s",
                       (spec.tablespace,)).fetchone()
    if not row or not row[0]:
        raise ConvertError(f"tablespace {spec.tablespace} does not exist")
    return Path(row[0])


def disk_ok(path: Path, need_bytes: int, min_free_gb: float) -> bool:
    """Whether the file system keeps ``min_free_gb`` free after ``need_bytes`` (run on the
    database host: the path is the server's)."""
    try:
        free = shutil.disk_usage(path).free
    except OSError as error:
        raise ConvertError(f"cannot read free space of {path} (run on the database host)") from error
    return free - need_bytes >= min_free_gb * 1e9


# -- steps --------------------------------------------------------------------------------

def _state(conn, spec: Spec, step: str, **detail) -> None:
    conn.execute("INSERT INTO crypto.convert_state (tbl, step, detail) VALUES (%s, %s, %s) "
                 "ON CONFLICT (tbl) DO UPDATE SET step = excluded.step, "
                 "detail = crypto.convert_state.detail || excluded.detail, at = now()",
                 (spec.table, step, json.dumps(detail)))


def step_of(conn, spec: Spec) -> tuple[Optional[str], dict]:
    row = conn.execute("SELECT step, detail FROM crypto.convert_state WHERE tbl = %s",
                       (spec.table,)).fetchone()
    return (row[0], row[1]) if row else (None, {})


def _bounds(conn, spec: Spec, oid: int) -> list[Any]:
    """Part bounds over the leading key: an exact ntile on a small table, a sample's
    percentiles on a large one (no sort of the whole table); duplicates dropped."""
    k, t = sql.Identifier(spec.key), spec.ident()
    rows = conn.execute("SELECT greatest(reltuples, 0)::bigint FROM pg_class WHERE oid = %s",
                        (oid,)).fetchone()[0]
    if rows <= EXACT_PARTS_MAX_ROWS:
        got = conn.execute(sql.SQL(
            "SELECT min({k})::text FROM (SELECT {k}, ntile(%s) OVER (ORDER BY {k}) b FROM {t}) x "
            "GROUP BY b ORDER BY b").format(k=k, t=t), (spec.parts,)).fetchall()
        bounds = [r[0] for r in got]
    else:
        percent = min(100.0, max(0.001, 200_000 / rows * 100.0))
        fractions = [i / spec.parts for i in range(1, spec.parts)]
        got = conn.execute(sql.SQL(
            "SELECT unnest(percentile_disc(%s::float8[]) WITHIN GROUP (ORDER BY {k}))::text "
            "FROM {t} TABLESAMPLE SYSTEM ({pc})").format(k=k, t=t, pc=sql.Literal(percent)),
            (fractions,)).fetchall()
        bounds = [None] + [r[0] for r in got]
    out = []
    for b in bounds:
        if not out or b != out[-1]:
            out.append(b)
    return out


def prepare(conn, spec: Spec) -> dict[str, Any]:
    """The shadow table (same columns, defaults and constraints; sources marked drop_source
    removed, targets added as bytea; in the spec's tablespace; a leaf's shadow also carries
    its bound as a CHECK), the change-capture table and trigger (the key typed), and the parts
    (ranges of the leading key)."""
    conn.execute(STATE_DDL)
    info = check(conn, spec)
    step, _ = step_of(conn, spec)
    if step is not None:
        raise ConvertError(f"{spec.table} is already at step {step} (rollback first)")
    if spec.parent and step_of(conn, dataclasses.replace(spec, name=spec.parent, parent=None))[0] \
            != "parent_prepared":
        raise ConvertError(f"{spec.table}: prepare the parent {spec.parent} first")
    ts = sql.SQL(" TABLESPACE {}").format(sql.Identifier(spec.tablespace)) if spec.tablespace else sql.SQL("")
    conn.execute(sql.SQL("CREATE TABLE {} (LIKE {} INCLUDING DEFAULTS INCLUDING CONSTRAINTS "
                         "INCLUDING GENERATED INCLUDING IDENTITY INCLUDING STORAGE INCLUDING COMMENTS)")
                 .format(spec.ident("__enc"), spec.ident()) + ts)
    for name in spec.drop_columns:
        conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
            spec.ident("__enc"), sql.Identifier(name)))
    for col in spec.columns:
        if col.drop_source:
            conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                spec.ident("__enc"), sql.Identifier(col.source)))
        if not spec.parent:
            conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN {} bytea").format(
                spec.ident("__enc"), sql.Identifier(col.target)))
    if spec.parent:
        bound = conn.execute("SELECT pg_get_partition_constraintdef(%s)", (info["oid"],)).fetchone()[0]
        if bound:
            conn.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} CHECK ({})").format(
                spec.ident("__enc"), sql.Identifier(BOUND_CHECK), sql.SQL(bound)))
    types = _key_types(conn, spec)
    conn.execute(sql.SQL("CREATE TABLE {} ({})").format(spec.ident("__chg"), sql.SQL(", ").join(
        sql.SQL("k{} {} NOT NULL").format(sql.SQL(str(i)), sql.SQL(t)) for i, t in enumerate(types))))
    _capture_trigger(conn, spec, spec.name, spec.changes)
    bounds = _bounds(conn, spec, info["oid"])
    parts = [(i, None if i == 0 else bounds[i], bounds[i + 1] if i + 1 < len(bounds) else None)
             for i in range(len(bounds))] or [(0, None, None)]
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO crypto.convert_parts (tbl, part, lo, hi) VALUES (%s, %s, %s, %s)",
                        [(spec.table, i, lo, hi) for i, lo, hi in parts])
    _state(conn, spec, "prepared", views=info["views"], parts=len(parts))
    conn.commit()
    return {"parts": len(parts), "views": info["views"]}


def _capture_trigger(conn, spec: Spec, on: str, into: str) -> None:
    fn = sql.Identifier(spec.schema, f"{on}__cap")
    ks = sql.SQL(", ").join(sql.SQL("k{}").format(sql.SQL(str(i))) for i in range(len(spec.keys)))

    def vals(rec: str) -> sql.Composable:
        return sql.SQL(", ").join(sql.SQL(rec + ".{}").format(sql.Identifier(k)) for k in spec.keys)
    conn.execute(sql.SQL(
        "CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN "
        "IF TG_OP <> 'INSERT' THEN INSERT INTO {into} ({ks}) VALUES ({old}); END IF; "
        "IF TG_OP <> 'DELETE' THEN INSERT INTO {into} ({ks}) VALUES ({new}); END IF; "
        "RETURN NULL; END $f$").format(fn=fn, into=sql.Identifier(spec.schema, into), ks=ks,
                                       old=vals("OLD"), new=vals("NEW")))
    conn.execute(sql.SQL("CREATE TRIGGER plx_convert_capture AFTER INSERT OR UPDATE OR DELETE ON {t} "
                         "FOR EACH ROW EXECUTE FUNCTION {fn}()").format(
        t=sql.Identifier(spec.schema, on), fn=fn))


def _drop_capture(conn, spec: Spec, on: str) -> None:
    conn.execute(sql.SQL("DROP TRIGGER IF EXISTS plx_convert_capture ON {}").format(
        sql.Identifier(spec.schema, on)))
    conn.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(
        sql.Identifier(spec.schema, f"{on}__cap")))


def _copy_rows(conn, spec: Spec, envelope: Envelope, where: sql.Composable, params: Sequence,
               source: str, dest: str, direction: str = "seal") -> tuple[int, int]:
    """Copy the rows of ``source`` matching ``where`` into ``dest`` (both in spec.schema):
    every kept column server-side with its exact type; the spec's columns sealed (or opened,
    for the way back) in this process. Only rows that have something to seal or open pass
    through this process (with ``only_where`` on every column, the rows it selects; on the way
    back, the rows with a sealed value); the staging table holds the key typed, so the server
    joins it to the key's index. Returns (rows copied, values staged)."""
    cols = spec.columns
    n, nk = len(cols), len(spec.keys)
    src = sql.Identifier(spec.schema, source)
    src_types = dict(_columns(conn, _regclass(conn, spec.schema, source)))
    key_types = [src_types[k] for k in spec.keys]
    keys = [sql.Identifier(k) for k in spec.keys]
    # a value is sealed as its text form (bytea as its bytes), so any type opens back exactly
    read = [(sql.Identifier(c.source) if src_types[c.source] == "bytea"
             else sql.SQL("{}::text").format(sql.Identifier(c.source)))
            if direction == "seal" else sql.Identifier(c.target) for c in cols]
    # only_where: the other rows read as NULL here (no ciphertext) and keep their plaintext
    read = [sql.SQL("CASE WHEN ({}) THEN {} END").format(_frag(c.only_where), r)
            if c.only_where and direction == "seal" else r for c, r in zip(cols, read)]
    if direction == "seal":
        selective = all(c.only_where for c in cols)
        staged_only = sql.SQL(" OR ").join(sql.SQL("({})").format(_frag(c.only_where))
                                           for c in cols if c.only_where)
    else:
        selective = True
        staged_only = sql.SQL(" OR ").join(sql.SQL("{} IS NOT NULL").format(sql.Identifier(c.target))
                                           for c in cols)
    scopes = [sql.SQL("({})::text").format(_frag(c.scope_sql)) for c in cols]
    periods = [sql.SQL("({})::text").format(_frag(c.period_sql)) for c in cols]
    query = sql.SQL("SELECT {rk}, {k}, {cols}, {scopes}, {periods}, {label} FROM {src} "
                    "WHERE ({w}){only}").format(
        rk=_row_key_sql(spec), k=sql.SQL(", ").join(keys), cols=sql.SQL(", ").join(read),
        scopes=sql.SQL(", ").join(scopes), periods=sql.SQL(", ").join(periods),
        label=_label_sql(spec), src=src, w=where,
        only=sql.SQL(" AND ({})").format(staged_only) if selective else sql.SQL(""))
    staged = []
    with conn.cursor() as cur:
        cur.execute(query, params)
        for row in cur:
            k, kv = row[0], row[1:1 + nk]
            values = row[1 + nk:1 + nk + n]
            sc, pe = row[1 + nk + n:1 + nk + 2 * n], row[1 + nk + 2 * n:1 + nk + 3 * n]
            label = _label_of(spec, row[1 + nk + 3 * n:])
            out = []
            for col, value, scope, period in zip(cols, values, sc, pe):
                if value is None:
                    out.append(None)
                    continue
                if not scope or not period:
                    raise ConvertError(f"{spec.table} row {k}: {col.source} has a value but no "
                                       "scope or period (never sealed under a guess)")
                where_ = Field(col.data_class, spec.sealed_table, col.target, scope)
                if direction == "seal":
                    out.append(envelope.seal(where_, k, bytes(value) if isinstance(
                        value, (bytes, bytearray, memoryview)) else value, period, label))
                else:
                    out.append(envelope.open(where_, k, bytes(value), label))
            if any(v is not None for v in out):
                staged.append((*kv, *out))
    sig = hashlib.sha256(json.dumps([key_types, n]).encode()).hexdigest()[:12]
    tmp = sql.Identifier(f"plx_conv_{sig}")
    conn.execute(sql.SQL("CREATE TEMP TABLE IF NOT EXISTS {} ({}) ON COMMIT DELETE ROWS").format(
        tmp, sql.SQL(", ").join(
            [sql.SQL("_k{} {}").format(sql.SQL(str(i)), sql.SQL(t)) for i, t in enumerate(key_types)]
            + [sql.SQL("_v{} bytea").format(sql.SQL(str(i))) for i in range(n)])))
    conn.execute(sql.SQL("DELETE FROM {}").format(tmp))   # one call's rows only, even mid-transaction
    with conn.cursor() as cur:
        with cur.copy(sql.SQL("COPY {} FROM STDIN").format(tmp)) as copy:
            for row in staged:
                copy.write_row(row)
    if staged:
        conn.execute(sql.SQL("ANALYZE {}").format(tmp))
    kept_source = {c.source: i for i, c in enumerate(cols) if not c.drop_source}
    v = lambda i: sql.SQL("t._v{}").format(sql.SQL(str(i)))   # noqa: E731
    if direction == "seal":
        oid = _regclass(conn, spec.schema, dest)
        targets = [c.target for c in cols]
        kept = [c for c, _ in _columns(conn, oid) if c not in targets]
        in_source = set(src_types)
        # a sealed row's plaintext is not carried into the converted table
        kept_exprs = [sql.SQL("CASE WHEN {} IS NOT NULL THEN NULL ELSE s.{} END").format(
            v(kept_source[c]), sql.Identifier(c)) if c in kept_source
            else sql.SQL("s.{}").format(sql.Identifier(c)) for c in kept]
        # a leaf's source already has the targets (a writer may have sealed rows already)
        values = [sql.SQL("coalesce({}, s.{})").format(v(i), sql.Identifier(c.target))
                  if c.target in in_source else v(i) for i, c in enumerate(cols)]
    else:   # back into the plain table: its own columns, the sources from the opened values
        oid = _regclass(conn, spec.schema, dest)
        types = dict(_columns(conn, oid))
        sources = {c.source for c in cols}
        target_of = {c.target: i for i, c in enumerate(cols)}
        kept = [c for c in types if c not in sources and c not in spec.drop_columns]
        targets = [c.source for c in cols]
        values = [sql.SQL("convert_from({}, 'UTF8')::{}").format(v(i), sql.SQL(types[c.source]))
                  if types[c.source] != "bytea" else v(i) for i, c in enumerate(cols)]
        values = [sql.SQL("coalesce({}, s.{})").format(x, sql.Identifier(c.source))
                  if not c.drop_source else x for x, c in zip(values, cols)]
        # a leaf's plain table has the targets too: an opened value is not kept sealed there
        kept_exprs = [sql.SQL("CASE WHEN {} IS NOT NULL THEN NULL ELSE s.{} END").format(
            v(target_of[c]), sql.Identifier(c)) if c in target_of
            else sql.SQL("s.{}").format(sql.Identifier(c)) for c in kept]
    join = sql.SQL(" AND ").join(sql.SQL("t._k{} = s.{}").format(sql.SQL(str(i)), k)
                                 for i, k in enumerate(keys))
    with conn.cursor() as cur:
        cur.execute(sql.SQL("INSERT INTO {dst} ({cols}) SELECT {kept}, {vals} FROM {src} s "
                            "LEFT JOIN {tmp} t ON {join} WHERE ({w})").format(
            dst=sql.Identifier(spec.schema, dest),
            cols=sql.SQL(", ").join(sql.Identifier(c) for c in kept + targets),
            kept=sql.SQL(", ").join(kept_exprs), vals=sql.SQL(", ").join(values),
            src=src, tmp=tmp, join=join, w=where), params)
        copied = cur.rowcount
    return copied, len(staged)


def _label_sql(spec: Spec) -> sql.Composable:
    """The two label columns of a copy statement (NULLs when the spec is unbound)."""
    if spec.label is None:
        return sql.SQL("NULL::integer, NULL::text")
    handle = (sql.SQL("({})::text").format(_frag(spec.label.handle_sql))
              if spec.label.handle_sql else sql.SQL("NULL::text"))
    return sql.SQL("({})::integer, {}").format(_frag(spec.label.access_class_sql), handle)


def _label_of(spec: Spec, got: Sequence[Any]) -> Optional[AccessLabel]:
    return None if spec.label is None else AccessLabel(got[0], got[1])


def _part_where(spec: Spec, lo: Optional[str], hi: Optional[str], key_type: str) -> tuple:
    """A part: a range of the leading key (bare column names: the copy statement's only
    other table, the staging one, names its columns ``_k*`` and ``_v*``)."""
    k = sql.Identifier(spec.key)
    conds, params = [], []
    if lo is not None:
        conds.append(sql.SQL("{} >= %s::{}").format(k, sql.SQL(key_type)))
        params.append(lo)
    if hi is not None:
        conds.append(sql.SQL("{} < %s::{}").format(k, sql.SQL(key_type)))
        params.append(hi)
    return (sql.SQL(" AND ").join(conds) if conds else sql.SQL("true")), params


def _keys_in(spec: Spec, key_types: Sequence[str], tuples: Sequence[tuple]) -> tuple:
    """A condition: the key is one of ``tuples`` (typed arrays, so the key's index is used)."""
    arrays = [[t[i] for t in tuples] for i in range(len(spec.keys))]
    cols = [sql.Identifier(k) for k in spec.keys]
    if len(cols) == 1:
        return sql.SQL("{} = ANY(%s::{}[])").format(cols[0], sql.SQL(key_types[0])), arrays
    return sql.SQL("({}) IN (SELECT * FROM unnest({}))").format(
        sql.SQL(", ").join(cols),
        sql.SQL(", ").join(sql.SQL("%s::{}[]").format(sql.SQL(t)) for t in key_types)), arrays


def run(dsn: str, spec: Spec, keyring: KeyRing, *, max_minutes: float = DEFAULT_MAX_MINUTES,
        max_parts: Optional[int] = None, read_lag: Optional[Callable[[], int]] = None,
        log: Callable[[str], None] = print, clock: Callable[[], float] = time.monotonic) -> dict:
    """Copy every pending part into the shadow table, ``spec.workers`` at a time; each part is
    one transaction (rows and its ``done`` mark together). Stops taking new parts after
    ``max_minutes`` or ``max_parts`` (resumable), when the disk guard says no, never mid-part."""
    envelope = Envelope(keyring)
    with psycopg.connect(dsn) as conn:
        step, _ = step_of(conn, spec)
        if step != "prepared":
            raise ConvertError(f"{spec.table} is at step {step}, not prepared")
        pending = conn.execute("SELECT part, lo, hi FROM crypto.convert_parts WHERE tbl = %s AND "
                               "state = 'pending' ORDER BY part", (spec.table,)).fetchall()
        oid = _regclass(conn, spec.schema, spec.name)
        key_type = dict(_columns(conn, oid))[spec.key]
        size = conn.execute("SELECT pg_total_relation_size(%s)", (oid,)).fetchone()[0]
        where = tablespace_path(conn, spec)
        total = conn.execute("SELECT count(*) FROM crypto.convert_parts WHERE tbl = %s",
                             (spec.table,)).fetchone()[0]
    per_part = int(size / max(total, 1) * 1.2)
    deadline = clock() + max_minutes * 60
    lag_reader = read_lag
    done, rows, sealed, stopped = [], 0, 0, None
    lock = threading.Lock()
    queue = list(pending if max_parts is None else pending[:max_parts])

    def take():
        nonlocal stopped
        with lock:
            if stopped or not queue:
                return None
            if clock() >= deadline:
                stopped = "max_minutes"
                return None
            if not disk_ok(where, per_part, spec.min_free_gb):
                stopped = "disk_guard"
                return None
            return queue.pop(0)

    def worker():
        nonlocal rows, sealed
        with psycopg.connect(dsn) as conn:
            reader = lag_reader or (lambda: standby_lag_bytes(conn))
            while True:
                part = take()
                if part is None:
                    return
                wait_for_lag(reader, log=log)
                number, lo, hi = part
                t0 = time.monotonic()
                cond, params = _part_where(spec, lo, hi, key_type)
                n, s = _copy_rows(conn, spec, envelope, cond, params, spec.name, spec.shadow)
                conn.execute("UPDATE crypto.convert_parts SET state = 'done', rows = %s, "
                             "sealed = %s, seconds = %s, done_at = now() WHERE tbl = %s AND part = %s",
                             (n, s, time.monotonic() - t0, spec.table, number))
                conn.commit()
                with lock:
                    done.append(number)
                    rows += n
                    sealed += s
                log(f"{spec.table} part {number}: {n} rows, {s} sealed")

    with ThreadPoolExecutor(max_workers=max(1, spec.workers)) as pool:
        futures = [pool.submit(worker) for _ in range(max(1, spec.workers))]
        for f in futures:
            f.result()
    with psycopg.connect(dsn) as conn:
        left = conn.execute("SELECT count(*) FROM crypto.convert_parts WHERE tbl = %s AND "
                            "state = 'pending'", (spec.table,)).fetchone()[0]
    return {"parts_done": len(done), "rows": rows, "sealed": sealed, "parts_left": left,
            "stopped": stopped}


def build_indexes(conn, spec: Spec, *, max_minutes: float = DEFAULT_MAX_MINUTES,
                  clock: Callable[[], float] = time.monotonic) -> list[str]:
    """Each index of the source on the shadow (same definition, in the spec's tablespace),
    except ``drop_indexes`` and any index over a dropped source column, one committed index at
    a time: an index already built is kept, none is started after ``max_minutes`` (run the
    step again to go on). When all are built: ANALYZE and the step is ``indexed``. Returns the
    indexes the shadow has. A leaf's indexes match its parent's, so the attach adopts them."""
    step, _ = step_of(conn, spec)
    left = conn.execute("SELECT count(*) FROM crypto.convert_parts WHERE tbl = %s AND state = "
                        "'pending'", (spec.table,)).fetchone()[0]
    if step != "prepared" or left:
        raise ConvertError(f"{spec.table}: indexes come after every part is copied ({left} left)")
    oid = _regclass(conn, spec.schema, spec.name)
    dropped = {c.source for c in spec.columns if c.drop_source} | set(spec.drop_columns)
    deadline = clock() + max_minutes * 60
    made, pending = [], []
    for name, definition, cols, contype in conn.execute(
            "SELECT c.relname, pg_get_indexdef(i.indexrelid), array(SELECT a.attname FROM "
            "pg_attribute a WHERE a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)), "
            "(SELECT contype FROM pg_constraint k WHERE k.conindid = i.indexrelid "
            "AND k.conrelid = i.indrelid LIMIT 1) "
            "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = %s "
            "ORDER BY pg_relation_size(i.indexrelid)", (oid,)).fetchall():
        if name in spec.drop_indexes or dropped & set(cols) or (
                dropped and any(re.search(rf"\b{re.escape(d)}\b", definition) for d in dropped)):
            continue
        if _regclass(conn, spec.schema, name + "__enc") is not None:
            made.append(name)
            continue
        if clock() >= deadline:
            pending.append(name)
            continue
        on = f" ON {spec.schema}.{spec.name} "
        new = definition.replace(f"INDEX {name} ", f"INDEX {name}__enc ", 1).replace(
            on, f" ON {spec.schema}.{spec.shadow} ", 1)
        if spec.tablespace:
            new += f" TABLESPACE {spec.tablespace}"
        if on not in definition or new == definition:
            raise ConvertError(f"index {name}: definition not recognised, not recreated by text")
        conn.execute(new)
        if contype in ("p", "u"):   # the constraint too, on the index just built
            conn.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} {} USING INDEX {}").format(
                spec.ident("__enc"), sql.Identifier(name + "__enc"),
                sql.SQL("PRIMARY KEY" if contype == "p" else "UNIQUE"),
                sql.Identifier(name + "__enc")))
        conn.commit()
        made.append(name)
    if pending:
        _state(conn, spec, "prepared", indexes_pending=pending)
        conn.commit()
        return made
    conn.execute(sql.SQL("ANALYZE {}").format(spec.ident("__enc")))
    _state(conn, spec, "indexed", indexes=made, indexes_pending=[])
    conn.commit()
    return made


def catchup(conn, spec: Spec, envelope: Envelope, *, source: Optional[str] = None,
            dest: Optional[str] = None, changes: Optional[str] = None, direction: str = "seal",
            batch: int = 5000, until: int = 0) -> int:
    """Re-copy every key changed since the copy began (deleted keys stay deleted), batch by
    batch, until at most ``until`` changes are left. Returns the keys redone."""
    source, dest = source or spec.name, dest or spec.shadow
    changes = changes or spec.changes
    key_types = _key_types(conn, spec, source)
    ks = sql.SQL(", ").join(sql.SQL("k{}").format(sql.SQL(str(i))) for i in range(len(spec.keys)))
    redone = 0
    while True:
        got = conn.execute(sql.SQL(
            "DELETE FROM {c} WHERE ctid IN (SELECT ctid FROM {c} LIMIT %s) RETURNING {ks}").format(
            c=sql.Identifier(spec.schema, changes), ks=ks), (batch,)).fetchall()
        if got:
            redone += _redo(conn, spec, envelope, key_types, got, source, dest, direction)
        conn.commit()
        left = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
            sql.Identifier(spec.schema, changes))).fetchone()[0]
        if left <= until or not got:
            return redone


def _redo(conn, spec: Spec, envelope: Envelope, key_types: Sequence[str], got: Sequence[tuple],
          source: str, dest: str, direction: str) -> int:
    unique = sorted(set(tuple(r) for r in got))
    cond, params = _keys_in(spec, key_types, unique)
    conn.execute(sql.SQL("DELETE FROM {} WHERE {}").format(
        sql.Identifier(spec.schema, dest), cond), params)
    _copy_rows(conn, spec, envelope, cond, params, source, dest, direction)
    return len(unique)


def _copy_privileges(conn, spec: Spec, src: str, dst: str) -> None:
    s, d = sql.Identifier(spec.schema, src), sql.Identifier(spec.schema, dst)
    owner = conn.execute("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = %s",
                         (_regclass(conn, spec.schema, src),)).fetchone()[0]
    conn.execute(sql.SQL("ALTER TABLE {} OWNER TO {}").format(d, sql.Identifier(owner)))
    for grantee, priv in conn.execute(
            "SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END, "
            "a.privilege_type FROM pg_class c, aclexplode(c.relacl) a WHERE c.oid = %s",
            (_regclass(conn, spec.schema, src),)).fetchall():
        if grantee == owner:
            continue
        target = sql.SQL("PUBLIC") if grantee == "PUBLIC" else sql.Identifier(grantee)
        conn.execute(sql.SQL("GRANT {} ON {} TO {}").format(sql.SQL(priv), d, target))
    flags = conn.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = %s",
                         (_regclass(conn, spec.schema, src),)).fetchone()
    if flags[0]:
        conn.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(d))
    if flags[1]:
        conn.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(d))
    for name, permissive, roles, cmd, qual, check in conn.execute(
            "SELECT policyname, permissive, roles, cmd, qual, with_check FROM pg_policies "
            "WHERE schemaname = %s AND tablename = %s", (spec.schema, src)).fetchall():
        parts = [sql.SQL("CREATE POLICY {} ON {} AS {} FOR {} TO {}").format(
            sql.Identifier(name), d, sql.SQL(permissive), sql.SQL(cmd),
            sql.SQL(", ").join(sql.SQL("PUBLIC") if r == "public" else sql.Identifier(r) for r in roles))]
        if qual:
            parts.append(sql.SQL("USING ({})").format(sql.SQL(qual)))
        if check:
            parts.append(sql.SQL("WITH CHECK ({})").format(sql.SQL(check)))
        conn.execute(sql.SQL(" ").join(parts))
    # a partition's triggers cloned from its parent (tgparentid) come back with the attach
    for (definition,) in conn.execute(
            "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE tgrelid = %s AND NOT tgisinternal "
            "AND tgparentid = 0 AND tgname <> 'plx_convert_capture'",
            (_regclass(conn, spec.schema, src),)).fetchall():
        on = f" ON {spec.schema}.{src} "
        if on not in definition:
            raise ConvertError("a trigger definition was not recognised; not recreated by text")
        conn.execute(definition.replace(on, f" ON {spec.schema}.{dst} ", 1))
    for seq, col in conn.execute(
            "SELECT s.oid::regclass::text, a.attname FROM pg_depend d JOIN pg_class s ON s.oid = d.objid "
            "JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid "
            "WHERE d.refobjid = %s AND s.relkind = 'S' AND d.deptype IN ('a', 'i')",
            (_regclass(conn, spec.schema, src),)).fetchall():
        if col in {n for n, _ in _columns(conn, _regclass(conn, spec.schema, dst))}:
            conn.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY {}.{}").format(
                sql.SQL(seq), d, sql.Identifier(col)))


def _leaf_swap(conn, spec: Spec, out_name: str, in_name: str) -> None:
    """Under the leaf's lock: ``out_name`` leaves the parent, ``in_name`` takes its bound."""
    parent = sql.Identifier(spec.schema, spec.parent)
    conn.execute(sql.SQL("ALTER TABLE {} DETACH PARTITION {}").format(
        parent, sql.Identifier(spec.schema, out_name)))
    conn.execute(sql.SQL("ALTER TABLE {} ATTACH PARTITION {} {}").format(
        parent, sql.Identifier(spec.schema, in_name), sql.SQL(spec.bound)))


def swap(conn, spec: Spec, envelope: Envelope, *, lock_timeout: str = "10s") -> dict:
    """One short transaction: lock the source, final catch-up, ``t`` -> ``t__plain``,
    ``t__enc`` -> ``t``, owner, grants, row-level security and policies, triggers, owned
    sequences, then ``views_sql``; every view that read the source must read the new table,
    else the whole swap is rolled back. A leaf is detached and the converted copy attached
    under its bound (the bound's CHECK then leaves). A reverse capture on the new table keeps
    the way back."""
    step, detail = step_of(conn, spec)
    if step != "indexed":
        raise ConvertError(f"{spec.table} is at step {step}, not indexed")
    catchup(conn, spec, envelope, until=1000)
    oid = _regclass(conn, spec.schema, spec.name)
    views = dependent_views(conn, oid)
    saved = {v: {"def": conn.execute("SELECT pg_get_viewdef(%s::regclass, true)", (v,)).fetchone()[0],
                 "owner": conn.execute("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = "
                                       "%s::regclass", (v,)).fetchone()[0],
                 "acl": conn.execute(
                     "SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END, "
                     "a.privilege_type FROM pg_class c, aclexplode(c.relacl) a WHERE c.oid = %s::regclass",
                     (v,)).fetchall()}
             for v in views}
    try:
        conn.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(lock_timeout)))
        conn.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(spec.ident()))
        catchup_in_tx(conn, spec, envelope)
        _drop_capture(conn, spec, spec.name)
        if spec.parent:
            _leaf_swap(conn, spec, spec.name, spec.shadow)
        conn.execute(sql.SQL("ALTER TABLE {} RENAME TO {}").format(spec.ident(), sql.Identifier(spec.plain)))
        conn.execute(sql.SQL("ALTER TABLE {} RENAME TO {}").format(spec.ident("__enc"), sql.Identifier(spec.name)))
        if spec.parent:
            conn.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT IF EXISTS {}").format(
                spec.ident(), sql.Identifier(BOUND_CHECK)))
        _copy_privileges(conn, spec, spec.plain, spec.name)
        if spec.views_sql:
            conn.execute(Path(spec.views_sql).read_text("utf-8"))
        still = dependent_views(conn, _regclass(conn, spec.schema, spec.plain))
        if still:
            raise ConvertError(f"views still read the plain table after views_sql: {still}")
        types = _key_types(conn, spec)
        conn.execute(sql.SQL("CREATE TABLE {} ({})").format(spec.ident("__chgback"), sql.SQL(", ").join(
            sql.SQL("k{} {} NOT NULL").format(sql.SQL(str(i)), sql.SQL(t)) for i, t in enumerate(types))))
        _capture_trigger(conn, spec, spec.name, spec.back)
        _state(conn, spec, "swapped", saved_views=saved)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"views": views}


def catchup_in_tx(conn, spec: Spec, envelope: Envelope, source: Optional[str] = None,
                  dest: Optional[str] = None, changes: Optional[str] = None,
                  direction: str = "seal") -> int:
    """The final catch-up inside the caller's transaction (under its lock): no commit."""
    source, dest, changes = source or spec.name, dest or spec.shadow, changes or spec.changes
    ks = sql.SQL(", ").join(sql.SQL("k{}").format(sql.SQL(str(i))) for i in range(len(spec.keys)))
    got = conn.execute(sql.SQL("DELETE FROM {} RETURNING {}").format(
        sql.Identifier(spec.schema, changes), ks)).fetchall()
    if not got:
        return 0
    return _redo(conn, spec, envelope, _key_types(conn, spec, source), got, source, dest, direction)


def rollback(conn, spec: Spec, envelope: Envelope, *, lock_timeout: str = "10s") -> str:
    """Undo, whatever step: before the swap, drop the shadow and the capture (the source was
    never changed); after it, copy every row written to the new table since the swap back
    into ``t__plain`` (opened), rename back (a leaf: the plain leaf attached again, which
    validates its rows against the bound), restore the saved views and the sequences."""
    step, detail = step_of(conn, spec)
    if step is None:
        raise ConvertError(f"{spec.table}: nothing to roll back")
    if step in ("prepared", "indexed"):
        _drop_capture(conn, spec, spec.name)
        conn.execute(sql.SQL("DROP TABLE IF EXISTS {}, {}").format(spec.ident("__enc"), spec.ident("__chg")))
    elif step == "swapped":
        catchup(conn, spec, envelope, source=spec.name, dest=spec.plain, changes=spec.back,
                direction="open", until=1000)
        conn.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(lock_timeout)))
        conn.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(spec.ident()))
        catchup_in_tx(conn, spec, envelope, source=spec.name, dest=spec.plain, changes=spec.back,
                      direction="open")
        _drop_capture(conn, spec, spec.name)
        if spec.parent:
            _leaf_swap(conn, spec, spec.name, spec.plain)
        conn.execute(sql.SQL("ALTER TABLE {} RENAME TO {}").format(spec.ident(), sql.Identifier(spec.shadow)))
        conn.execute(sql.SQL("ALTER TABLE {} RENAME TO {}").format(spec.ident("__plain"), sql.Identifier(spec.name)))
        for seq, col in conn.execute(
                "SELECT s.oid::regclass::text, a.attname FROM pg_depend d JOIN pg_class s ON s.oid = d.objid "
                "JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid "
                "WHERE d.refobjid = %s AND s.relkind = 'S' AND d.deptype IN ('a', 'i')",
                (_regclass(conn, spec.schema, spec.shadow),)).fetchall():
            conn.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY {}.{}").format(
                sql.SQL(seq), spec.ident(), sql.Identifier(col)))
        for view, saved in (detail.get("saved_views") or {}).items():
            # replaced in place (views over it stay); a converted view whose columns changed
            # type cannot be replaced: dropped and made again as it was (a view over it then
            # stops the rollback), with its owner and grants
            body = sql.SQL(saved["def"].rstrip().rstrip(";"))
            try:
                with conn.transaction():
                    conn.execute(sql.SQL("CREATE OR REPLACE VIEW {} AS {}").format(sql.SQL(view), body))
            except psycopg.errors.InvalidTableDefinition:
                conn.execute(sql.SQL("DROP VIEW IF EXISTS {}").format(sql.SQL(view)))
                conn.execute(sql.SQL("CREATE VIEW {} AS {}").format(sql.SQL(view), body))
            conn.execute(sql.SQL("ALTER VIEW {} OWNER TO {}").format(sql.SQL(view),
                                                                     sql.Identifier(saved["owner"])))
            for grantee, priv in saved["acl"]:
                if grantee != saved["owner"]:
                    conn.execute(sql.SQL("GRANT {} ON {} TO {}").format(
                        sql.SQL(priv), sql.SQL(view),
                        sql.SQL("PUBLIC") if grantee == "PUBLIC" else sql.Identifier(grantee)))
        still = dependent_views(conn, _regclass(conn, spec.schema, spec.shadow))
        if still:
            raise ConvertError(f"views still read the converted table: {still}")
        conn.execute(sql.SQL("DROP TABLE {}, {}, {}").format(spec.ident("__enc"), spec.ident("__chg"),
                                                             spec.ident("__chgback")))
    else:
        raise ConvertError(f"{spec.table} is at step {step}: finished conversions roll back from a backup")
    conn.execute("DELETE FROM crypto.convert_parts WHERE tbl = %s", (spec.table,))
    conn.execute("DELETE FROM crypto.convert_state WHERE tbl = %s", (spec.table,))
    conn.commit()
    return step


KEY_TABLES = ("crypto_svc.data_keys",)   # the wrapped keys the sealed rows need to open
RESTORE_RECORD = "restore-test.json"     # deploy/backup/plx_backup.py record_restore_test


def restorable_backup(conn, spec: Spec, root: Optional[Path] = None) -> dict:
    """The restore test that makes dropping the plaintext safe, or ``ConvertError``: the last
    restore test (``plx-restore-test.service``: ``plx_backup.py restore-test`` restores the
    newest daily set into a throwaway database and records ``<PLX_BACKUP_DIR>/restore-test.json``)
    passed, restored this table and the key table, and its backup set was taken after the swap
    (so it holds the sealed rows and the keys they were sealed under). Missing, unreadable,
    failed, older or partial: refused."""
    base = root or Path(os.environ.get("PLX_BACKUP_DIR") or "/data/backups")
    try:
        record = json.loads((base / RESTORE_RECORD).read_text("utf-8"))
    except (OSError, ValueError) as error:
        raise ConvertError(f"no readable restore-test record in {base}: run the restore "
                           "test after the next backup first") from error
    if not isinstance(record, dict) or record.get("schema") != "plx-restore-test/v1" \
            or record.get("ok") is not True:
        raise ConvertError("the last restore test did not pass")
    restored = set(record.get("restored_tables") or ())
    missing = [t for t in (spec.table, *KEY_TABLES) if t not in restored]
    if missing:
        raise ConvertError(f"the last restore test did not restore {', '.join(missing)}")
    row = conn.execute("SELECT at FROM crypto.convert_state WHERE tbl = %s",
                       (spec.table,)).fetchone()
    try:
        import calendar
        taken = calendar.timegm(time.strptime(str(record.get("stamp")), "%Y%m%dT%H%M%SZ"))
    except ValueError as error:
        raise ConvertError("the restore-test record names no backup stamp") from error
    if row is None or taken <= row[0].timestamp():
        raise ConvertError("the last restored backup was taken before the swap")
    return record


def finish(conn, spec: Spec) -> dict:
    """Drop ``t__plain`` (the old plaintext row versions go with its files) and the capture
    tables."""
    step, _ = step_of(conn, spec)
    if step != "swapped":
        raise ConvertError(f"{spec.table} is at step {step}, not swapped")
    restorable_backup(conn, spec)
    size = conn.execute("SELECT pg_total_relation_size(%s)",
                        (_regclass(conn, spec.schema, spec.plain),)).fetchone()[0]
    _drop_capture(conn, spec, spec.name)
    conn.execute(sql.SQL("DROP TABLE {}, {}, {}").format(spec.ident("__plain"), spec.ident("__chg"),
                                                         spec.ident("__chgback")))
    _, detail = step_of(conn, spec)
    for name in detail.get("indexes") or []:   # the old names are free again
        conn.execute(sql.SQL("ALTER INDEX {} RENAME TO {}").format(
            sql.Identifier(spec.schema, name + "__enc"), sql.Identifier(name)))
    _state(conn, spec, "finished", plain_bytes_dropped=size)
    conn.commit()
    return {"plain_bytes_dropped": size}


def plan(conn, spec: Spec, keyring: KeyRing, sample: int = 2000) -> dict:
    """Space for each step, measured: the source's heap, TOAST and index bytes; the new row
    size from sealing a sample of real rows (ciphertext does not compress: TOAST compression
    of the plaintext is lost); the WAL the copy writes (about the shadow's size: every page is
    new) and the standby/archive bytes that follow it. Rows ``only_where`` leaves plain count
    as they are."""
    info = check(conn, spec, planning=True)
    oid = info["oid"]
    heap, total, rows = conn.execute(
        "SELECT pg_table_size(%s), pg_total_relation_size(%s), greatest(reltuples, 0)::bigint "
        "FROM pg_class WHERE oid = %s", (oid, oid, oid)).fetchone()
    envelope = Envelope(keyring)
    plain_bytes = sealed_bytes = n = selected = 0
    cols = spec.columns
    percent = min(100.0, max(0.01, sample / max(rows, 1) * 200.0))
    types = dict(_columns(conn, oid))
    vals = [sql.Identifier(c.source) if types[c.source] == "bytea"
            else sql.SQL("{}::text").format(sql.Identifier(c.source)) for c in cols]
    vals = [sql.SQL("CASE WHEN ({}) THEN {} END").format(_frag(c.only_where), v) if c.only_where else v
            for c, v in zip(cols, vals)]
    sizes = [sql.SQL("coalesce(pg_column_size({}), 0)").format(sql.Identifier(c.source)) for c in cols]
    sizes = [sql.SQL("CASE WHEN ({}) THEN {} ELSE 0 END").format(_frag(c.only_where), s) if c.only_where else s
             for c, s in zip(cols, sizes)]
    query = sql.SQL("SELECT {k}, {sz}, {vals}, {sc}, {pe} FROM {t} TABLESAMPLE SYSTEM ({pc}) LIMIT %s").format(
        pc=sql.Literal(percent), k=_row_key_sql(spec), sz=sql.SQL(" + ").join(sizes),
        vals=sql.SQL(", ").join(vals),
        sc=sql.SQL(", ").join(sql.SQL("({})::text").format(_frag(c.scope_sql)) for c in cols),
        pe=sql.SQL(", ").join(sql.SQL("({})::text").format(_frag(c.period_sql)) for c in cols), t=spec.ident())
    for row in conn.execute(query, (sample,)).fetchall():
        k, stored = row[0], row[1]
        vals_, scopes, periods = row[2:2 + len(cols)], row[2 + len(cols):2 + 2 * len(cols)], row[2 + 2 * len(cols):]
        plain_bytes += stored
        for col, v, s, p in zip(cols, vals_, scopes, periods):
            if v is None:
                continue
            if not s or not p:
                raise ConvertError(f"sample row {k}: {col.source} has no scope or period")
            selected += 1
            sealed_bytes += len(envelope.seal(Field(col.data_class, spec.sealed_table, col.target, s), k,
                                              bytes(v) if isinstance(v, memoryview) else v, p))
        n += 1
    conn.rollback()
    growth = (sealed_bytes - plain_bytes) / n if n else None
    new_heap = int(heap + growth * rows) if growth is not None else None
    indexes = total - heap
    return {"table": spec.table, "rows": rows, "heap_bytes": heap, "index_bytes": indexes,
            "sample_rows": n, "sample_values_sealed": selected,
            "sample_plain_bytes": plain_bytes, "sample_sealed_bytes": sealed_bytes,
            "shadow_heap_bytes_est": new_heap,
            "need_free_bytes_est": (new_heap + indexes) if new_heap is not None else None,
            "wal_bytes_est": (new_heap + indexes) if new_heap is not None else None,
            "dependent_views": info["views"], "tablespace": spec.tablespace,
            "constraints_to_restate": info["constraints_to_restate"]}


def status(conn, spec: Spec) -> dict:
    step, detail = step_of(conn, spec)
    parts = conn.execute("SELECT state, count(*), coalesce(sum(rows), 0), coalesce(sum(seconds), 0), "
                         "coalesce(max(seconds), 0) FROM crypto.convert_parts WHERE tbl = %s GROUP BY state",
                         (spec.table,)).fetchall()
    return {"table": spec.table, "step": step,
            "parts": {r[0]: {"n": r[1], "rows": int(r[2]), "seconds": round(float(r[3]), 1),
                             "slowest_seconds": round(float(r[4]), 1)} for r in parts},
            "views": detail.get("views"), "indexes": detail.get("indexes")}
