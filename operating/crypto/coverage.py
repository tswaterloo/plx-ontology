"""The at-rest coverage manifest (one definition) and its live check.

``coverage.json`` (beside this file) says, for every place that holds personal data or message
text, what happens to it once data protection is switched on:

* ``seal``: AES-GCM envelope (``envelope``), opened in the API after the permission door;
* ``tokenise``: a vault token (``identity``; real value only in the vault);
* ``blind_index``: a keyed HMAC token (``blind_index``) for exact match, the source goes;
* ``drop_rebuild_sealed``: the copy leaves Postgres (or the disk) and is rebuilt sealed
  elsewhere (the sealed search index), or is a leftover that is simply deleted;
* ``keep_plaintext``: stays readable, with the reason (ids, codes, amounts, markings ...).

Tables list every column that can hold text (text, varchar, bytea, json, jsonb, tsvector,
vectors, arrays of them); a column the catalog has and the manifest does not is a finding, so a
new table or column of comms text cannot appear unclassified (the live check), and a
schema-qualified DDL statement in the repository cannot add one either (the ratchet test,
``operating/tests/test_crypto_coverage.py``).

Mechanism lists stay where they are built and are checked against this file, not copied:
``identity.COLUMNS`` (the vault's identity columns, their kinds and writers) must each be a
``tokenise`` entry here. The conversion tool (``convert.py`` / ``tools/crypto_convert.py``)
takes its table specs from here (``convert_spec``): copy-and-swap, never an in-place UPDATE.

Live check (counts only, never a value):

    python3 -m operating.crypto.coverage check --dsn D [--database plx] [--sample 200] [--full]
                                               [--host box --files]
    python3 -m operating.crypto.coverage totals
    python3 -m operating.crypto.coverage convert-list

``check`` reads the catalog, then per table one sampled query (``TABLESAMPLE SYSTEM`` sized to
about ``--sample`` rows; ``--full`` reads every row) that counts, per manifest column, the
values that are not in their treated form: a seal column whose value is not an envelope of
its class, a tokenise column whose value is not a vault token, a blind-index source that still
holds values, a drop column or table that still exists; plus every content column the
manifest does not classify, the indexes over a column that still holds plaintext, and the
Postgres log settings against the privacy conf. Exit 0 = no finding; 1 = findings; 2 = the
check could not run (never a pass). The sample size is printed with every count: a sampled
check that finds nothing says "sampled", only ``--full`` covers every row.
"""
from __future__ import annotations

import argparse
import dataclasses
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from operating.crypto.classes import DataClass
from operating.crypto.errors import CryptoError
from operating.vault_token import TOKEN_LENGTH, TOKEN_PREFIX

MANIFEST_PATH = Path(__file__).with_name("coverage.json")
REPO = Path(__file__).resolve().parents[2]
TREATMENTS = ("seal", "tokenise", "blind_index", "drop_rebuild_sealed", "keep_plaintext")
VIAS = ("convert", "builder", "writer", "search_service", "ops", "none")
# Content-capable column types (format_type base names): anything that can hold a name, an
# address or message text, including word indexes and embeddings (invertible: vec2text).
CONTENT_TYPES = ("text", "character varying", "character", "citext", "bytea", "json", "jsonb",
                 "xml", "tsvector", "halfvec", "vector", "sparsevec", "name")
# Envelope v1 (operating.crypto.envelope): version byte 1, class code, 16-byte key id, nonce,
# ciphertext + tag: at least 46 bytes.
ENVELOPE_MIN_BYTES = 46
# A sealed TEXT value (operating/crypto/comms.py TEXT_MARK): U+FDD0 then the
# standard base64 of an envelope (guard-ok: syntax of our own ciphertext, never meaning).
SEALED_TEXT_MARK = "﷐"
BLIND_TOKEN_BYTES = 33          # blind_index.TOKEN_V1 byte + HMAC-SHA256
SCOPE_FN = "crypto.comms_scope"   # the opaque scope of an audience
_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_TABLE = re.compile(r"^[a-z_][a-z0-9_]*\.([a-z_][a-z0-9_]*|\*)$")
TABLE_FIELDS = {"db", "what", "via", "by", "built", "class", "convert", "seal", "tokenise",
                "blind_index", "drop", "keep", "drop_table", "same_as", "rebuild"}
CONVERT_FIELDS = {"key", "scope", "period", "parts", "workers", "tablespace", "views_sql",
                  "keyring", "batch_rows", "min_free_gb", "constraints_sql", "label"}
SEAL_FIELDS = {"class", "only_where", "target", "fields", "built", "by", "keys"}   # built/by: per column
# ``keys`` (a jsonb column sealed in place): only the string values under these keys are sealed,
# the rest of the object (join keys, ids) stays plain (operating/crypto/app_seal.py json_keys)
# A mixed column's personal values chosen by declared (property, field_path) pairs of
# ontology.value_fields (ids differ per database: always resolved there), each with the kind
# of value it holds. Declared, reviewed, measured (docs/data-protection-around-db.md): never
# a shape or name rule at run time.
FIELD_KINDS = ("email", "phone", "person_name", "address", "text")
VALUE_FIELDS_TABLE = "ontology.value_fields"
TOKEN_FIELDS = {"kind", "shape", "keys", "by"}
SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")


def key_class(treatment: str, data_class: Optional[str] = None) -> DataClass:
    """The class whose key will protect a value of this treatment (``classes.py``): a sealed
    value its declared class (comms when none, as ``envelope_sql``); a tokenised one the
    identity vault's; a blind-index source and a drop-and-rebuild copy (word indexes,
    embeddings, derived and leftover copies) the search class's, whose service rebuilds them."""
    if treatment == "seal":
        return DataClass(data_class or DataClass.COMMS.value)
    if treatment == "tokenise":
        return DataClass.IDENTITY
    if treatment in ("blind_index", "drop_rebuild_sealed"):
        return DataClass.SEARCH
    raise CoverageError(f"treatment {treatment!r} has no key class")


class CoverageError(CryptoError):
    """The manifest is malformed, or the check could not run: never reported as a pass."""


@dataclass(frozen=True)
class Entry:
    """One manifest decision for one column (``column`` None: the whole table)."""
    db: str
    table: str
    column: Optional[str]
    treatment: str
    via: str
    by: str
    built: bool
    reason: str = ""
    data_class: Optional[str] = None
    kind: Optional[str] = None
    shape: Optional[str] = None
    keys: tuple[str, ...] = ()
    only_where: Optional[str] = None
    target: Optional[str] = None
    fields: tuple[tuple[str, str, str], ...] = ()

    @property
    def where(self) -> str:
        return f"{self.table}.{self.column}" if self.column else self.table


@dataclass
class Manifest:
    raw: dict
    entries: list[Entry] = field(default_factory=list)
    tables: dict[str, dict] = field(default_factory=dict)

    # -- lookup ----------------------------------------------------------------------------
    def table_spec(self, table: str) -> Optional[dict]:
        spec = self.tables.get(table)
        if spec is None:
            spec = self.tables.get(table.split(".")[0] + ".*")
        return spec

    def entries_of(self, table: str, db: str = "plx") -> list[Entry]:
        name = table
        spec = self.tables.get(table)
        if spec and spec.get("same_as"):
            name = spec["same_as"]
        found = [e for e in self.entries if e.table == name and _db_matches(self, e.db, db)]
        if not found:
            wild = table.split(".")[0] + ".*"
            found = [e for e in self.entries if e.table == wild and _db_matches(self, e.db, db)]
        return found

    def decision(self, table: str, column: str, db: str = "plx") -> Optional[Entry]:
        for e in self.entries_of(table, db):
            if e.column is None or e.column == column:
                return e
        return None

    def decision_any(self, table: str, column: str) -> Optional[Entry]:
        """The decision for ``table.column`` in whichever database holds the table (the
        repository's DDL does not say which)."""
        for db in self.raw.get("databases", {}):
            found = self.decision(table, column, db)
            if found is not None:
                return found
        return None

    # -- the conversion tool's list --------------------------------------------------------
    def convert_tables(self) -> list[str]:
        return [t for t, s in self.tables.items() if s.get("convert")]

    def convert_spec(self, table: str, as_table: Optional[str] = None) -> dict:
        """The ``convert.load_spec`` dict for ``table``: its ``seal`` columns (class, scope,
        period, only_where; the target ``<col>_enc``), its ``drop`` columns (left out of the
        converted copy), from this manifest only. ``as_table`` converts a rehearsal copy of
        the same shape under another name (the AAD then names the copy)."""
        spec = self.tables.get(table)
        if not spec or not spec.get("convert"):
            raise CoverageError(f"{table} is not converted by the conversion tool "
                                f"(manifest via: {spec.get('via') if spec else 'absent'})")
        conv = spec["convert"]
        name = as_table or table
        if not _TABLE.match(name) or name.endswith("*"):
            raise CoverageError(f"bad table name {name!r}")
        alias = name.split(".")[1]
        scope_sql, period_sql = self.scope_period(table, alias)
        cols = []
        for e in self.entries_of(table):
            if e.treatment != "seal" or e.column is None:
                continue
            cols.append({"source": e.column, "target": e.target or f"{e.column}_enc",
                         "class": e.data_class or "comms", "scope_sql": scope_sql,
                         "period_sql": period_sql, "drop_source": not e.only_where,
                         **({"only_where": e.only_where.format(t=alias)} if e.only_where else {})})
        if not cols:
            raise CoverageError(f"{table}: no seal columns")
        drops = [e.column for e in self.entries_of(table)
                 if e.treatment == "drop_rebuild_sealed" and e.column]
        out = {"table": name, "key": conv["key"], "columns": cols,
               "keyring": conv.get("keyring", "production"), "label": conv["label"]}
        if drops:
            out["drop_columns"] = drops
        for k in ("parts", "workers", "tablespace", "views_sql", "batch_rows", "min_free_gb",
                  "constraints_sql"):
            if conv.get(k) is not None:
                out[k] = conv[k]
        for k in ("views_sql", "constraints_sql"):   # repository paths, wherever the tool runs
            if out.get(k) and not Path(out[k]).is_absolute():
                out[k] = str(REPO / out[k])
        return out

    def scope_period(self, table: str, alias: str) -> tuple[str, str]:
        """SQL of a row's key scope (an opaque id of its audience) and period ('YYYY-MM'),
        over the row alias ``alias``: the one definition the conversion and the writers use."""
        conv = (self.tables.get(table) or {}).get("convert") or {}
        scope, period = conv.get("scope"), conv.get("period")
        if not scope or not period:
            raise CoverageError(f"{table}: the manifest gives no scope or period (never sealed "
                                "under a guess)")
        return (f"{SCOPE_FN}(({scope.format(t=alias)})::text)",
                month_sql(period.format(t=alias)))

    # -- totals ----------------------------------------------------------------------------
    def totals(self) -> dict:
        """Counts by treatment: columns (and whole tables), settings, files and stores; with
        how many are built (a mechanism exists on main, switched off) and how many are not."""
        out: dict[str, dict] = {t: {"columns": 0, "tables": 0, "settings": 0, "files": 0,
                                    "databases": 0, "built": 0, "not_built": 0}
                                for t in TREATMENTS}
        for e in self.entries:
            row = out[e.treatment]
            row["columns" if e.column else "tables"] += 1
            row["built" if e.built else "not_built"] += 1
        for s in self.settings():
            out[s["treatment"]]["settings"] += 1
            out[s["treatment"]]["built" if s.get("built") else "not_built"] += 1
        for f in self.raw.get("files", []):
            out[f["treatment"]]["files"] += 1
            out[f["treatment"]]["built" if f.get("built") else "not_built"] += 1
        for db, d in self.raw.get("databases", {}).items():
            if d.get("treatment"):
                out[d["treatment"]]["databases"] += 1
                out[d["treatment"]]["built" if d.get("built") else "not_built"] += 1
        return out

    def settings(self) -> list[dict]:
        """The Postgres settings entries: every setting of the privacy conf (its file is the
        one definition of the expected values) plus the manifest's own."""
        raw = self.raw.get("settings", {})
        out = []
        conf = raw.get("conf")
        if conf:
            for name, value in read_conf(REPO / conf).items():
                out.append({"name": name, "expect": value, "treatment": "drop_rebuild_sealed",
                            "what": f"server log: {conf}", "built": True, "by": conf})
        for name, s in (raw.get("extra") or {}).items():
            out.append({"name": name, **s})
        return out


def _db_matches(manifest: Manifest, entry_db: str, db: str) -> bool:
    if entry_db == db:
        return True
    sub = manifest.raw.get("databases", {}).get(db, {}).get("subset_of")
    return sub == entry_db


def month_sql(ts: str) -> str:
    """'YYYY-MM' (UTC) of a timestamp-or-text expression; the current month when NULL."""
    return (f"coalesce(to_char((({ts})::timestamptz) AT TIME ZONE 'UTC', 'YYYY-MM'), "
            "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM'))")


def read_conf(path: Path) -> dict[str, str]:
    """``name = value`` lines of a postgresql.conf fragment (comments dropped)."""
    out = {}
    for line in path.read_text("utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, eq, value = line.partition("=")
        if not eq:
            raise CoverageError(f"{path}: not a setting line: {line!r}")
        out[name.strip().lower()] = value.strip().strip("'")
    return out


# ------------------------------------------------------------------------------ loading

def _identity_columns() -> dict[tuple[str, str], list]:
    from operating.crypto import identity
    out: dict[tuple[str, str], list] = {}
    for col in identity.COLUMNS:
        out.setdefault((col.table, col.column), []).append(col)
    return out


def _sql_text(text: str) -> str:
    return "'" + text.replace("'", "''").replace("{", "{{").replace("}", "}}") + "'"


def _declared_fields(table: str, col: str, raw: Any) -> tuple[tuple[str, str, str], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw:
        raise CoverageError(f"{table}.{col}: fields is a non-empty list")
    out = []
    for item in raw:
        if not (isinstance(item, list) and len(item) == 3 and all(isinstance(x, str) and x
                                                                  for x in item)):
            raise CoverageError(f"{table}.{col}: a field is [property, field_path, kind]")
        if item[2] not in FIELD_KINDS:
            raise CoverageError(f"{table}.{col}: unknown field kind {item[2]!r}")
        out.append(tuple(item))
    if len({(p, f) for p, f, _ in out}) != len(out):
        raise CoverageError(f"{table}.{col}: a field is listed twice")
    return tuple(out)


def fields_where(fields: Sequence[tuple[str, str, str]]) -> str:
    """The rows of the declared fields: SQL over the row alias ``{t}`` (a template, braces
    of the literals doubled)."""
    pairs = ", ".join(f"({_sql_text(p)}, {_sql_text(f)})" for p, f, _ in fields)
    return (f"{{t}}.field IN (SELECT f_.field FROM {VALUE_FIELDS_TABLE} f_ WHERE "
            f"(f_.property, f_.field_path) IN (VALUES {pairs}))")


def load(path: Path = MANIFEST_PATH) -> Manifest:
    """Read and validate the manifest; anything unknown fails closed (CoverageError)."""
    raw = json.loads(Path(path).read_text("utf-8"))
    reasons = raw.get("reasons") or {}
    dbs = raw.get("databases") or {}
    if "plx" not in dbs:
        raise CoverageError("manifest: databases must name plx")
    ident = _identity_columns()
    m = Manifest(raw)
    for table, spec in (raw.get("tables") or {}).items():
        if not _TABLE.match(table):
            raise CoverageError(f"manifest: bad table name {table!r}")
        extra = set(spec) - TABLE_FIELDS
        if extra:
            raise CoverageError(f"{table}: unknown fields {sorted(extra)}")
        m.tables[table] = spec
        db_list = spec.get("db", "plx")
        db_list = [db_list] if isinstance(db_list, str) else list(db_list)
        for db in db_list:
            if db not in dbs:
                raise CoverageError(f"{table}: unknown database {db!r}")
        before = len(m.entries)
        db = db_list[0]
        if spec.get("same_as"):
            if set(spec) - {"same_as", "what", "db"}:
                raise CoverageError(f"{table}: same_as takes nothing else")
            continue
        via = spec.get("via", "none")
        if via not in VIAS:
            raise CoverageError(f"{table}: unknown via {via!r}")
        by, built = str(spec.get("by") or ""), bool(spec.get("built", False))
        if spec.get("convert"):
            conv = spec["convert"]
            key = conv.get("key")
            keys = key if isinstance(key, list) else [key]
            if set(conv) - CONVERT_FIELDS or not keys or \
                    not all(_IDENT.match(str(k or "")) for k in keys):
                raise CoverageError(f"{table}: convert needs a key and known fields")
            if "label" not in conv:   # convert.load_spec: bound to the row's label, or null
                raise CoverageError(f"{table}: convert needs \"label\" (the row's access "
                                    "label the values are bound to, or null)")
            if via != "convert":
                raise CoverageError(f"{table}: a convert block needs via convert")
        if spec.get("drop_table"):
            m.entries.append(Entry(db, table, None, "drop_rebuild_sealed", via, by, built,
                                   reason=str(spec["drop_table"])))
            if set(spec) & {"seal", "tokenise", "blind_index", "drop", "keep"}:
                raise CoverageError(f"{table}: drop_table takes no column lists")
            continue
        seen: set[str] = set()

        def add(col: str, entry: Entry) -> None:
            if not _IDENT.match(col):
                raise CoverageError(f"{table}: bad column name {col!r}")
            if col in seen:
                raise CoverageError(f"{table}.{col}: listed twice")
            seen.add(col)
            m.entries.append(entry)

        cls = spec.get("class", "comms")
        for col, opt in (spec.get("seal") or {}).items():
            opt = opt or {}
            if set(opt) - SEAL_FIELDS:
                raise CoverageError(f"{table}.{col}: unknown seal fields")
            data_class = opt.get("class", cls)
            if data_class not in (DataClass.COMMS.value, DataClass.IDENTITY.value):
                raise CoverageError(f"{table}.{col}: seal class must be comms or identity")
            fields = _declared_fields(table, col, opt.get("fields"))
            if fields and opt.get("only_where"):
                raise CoverageError(f"{table}.{col}: fields or only_where, not both")
            keys = opt.get("keys") or ()
            if keys and (not isinstance(keys, list) or not all(_IDENT.match(str(k)) for k in keys)
                         or opt.get("target") or fields):
                raise CoverageError(f"{table}.{col}: seal keys is a list of key names, in place")
            add(col, Entry(db, table, col, "seal", via, str(opt.get("by", by)),
                           bool(opt.get("built", built)), data_class=data_class,
                           only_where=fields_where(fields) if fields else opt.get("only_where"),
                           target=opt.get("target"), fields=fields, keys=tuple(keys)))
        for col, opt in (spec.get("tokenise") or {}).items():
            opt = opt or {}
            if set(opt) - TOKEN_FIELDS:
                raise CoverageError(f"{table}.{col}: unknown tokenise fields")
            vault = ident.get((table, col))
            if vault:   # the vault's own definition: kind, shape and keys come from there
                if set(opt) - {"by"}:
                    raise CoverageError(f"{table}.{col}: kind and shape come from identity.COLUMNS")
                kinds = sorted({c.kind for c in vault})
                add(col, Entry(db, table, col, "tokenise", "writer", vault[0].writer, True,
                               kind="/".join(kinds), shape=vault[0].shape,
                               keys=tuple(k for c in vault for k in c.keys)))
                continue
            if not opt.get("kind") or not opt.get("by"):
                raise CoverageError(f"{table}.{col}: a tokenise column outside identity.COLUMNS "
                                    "needs its kind and who builds it (by)")
            shape = opt.get("shape", "text")
            if shape not in ("text", "text[]", "json"):
                raise CoverageError(f"{table}.{col}: unknown shape {shape!r}")
            if shape == "json" and not opt.get("keys"):
                raise CoverageError(f"{table}.{col}: a json tokenise column names its keys")
            add(col, Entry(db, table, col, "tokenise", via, str(opt["by"]), False,
                           kind=opt["kind"], shape=shape, keys=tuple(opt.get("keys") or ())))
        for col, opt in (spec.get("blind_index") or {}).items():
            if not (opt or {}).get("kind"):
                raise CoverageError(f"{table}.{col}: blind_index needs a kind")
            add(col, Entry(db, table, col, "blind_index", via, str(opt.get("by", by)),
                           bool(opt.get("built", built)), kind=opt["kind"],
                           target=opt.get("target")))
        for col, why in (spec.get("drop") or {}).items():
            if not why:
                raise CoverageError(f"{table}.{col}: drop says where it is rebuilt")
            add(col, Entry(db, table, col, "drop_rebuild_sealed", via, by, built, reason=str(why)))
        for reason, cols in (spec.get("keep") or {}).items():
            if reason not in reasons:
                raise CoverageError(f"{table}: unknown keep reason {reason!r}")
            for col in cols:
                add(col, Entry(db, table, col, "keep_plaintext", "none", "", True,
                               reason=reasons[reason]))
        for other in db_list[1:]:   # one decision, several databases holding the table
            m.entries.extend(dataclasses.replace(e, db=other) for e in m.entries[before:]
                             if e.db == db)
    for table, spec in m.tables.items():
        target = spec.get("same_as")
        if target and target not in m.tables:
            raise CoverageError(f"{table}: same_as {target} is not in the manifest")
    for f in raw.get("files", []):
        if f.get("treatment") not in TREATMENTS or not f.get("path") or not f.get("host"):
            raise CoverageError(f"file entry needs path, host and a treatment: {f}")
        if f["treatment"] == "keep_plaintext" and not f.get("why"):
            raise CoverageError(f"{f['path']}: keep needs a reason")
    for name, s in (raw.get("settings", {}).get("extra") or {}).items():
        if s.get("treatment") not in TREATMENTS or "check" not in s:
            raise CoverageError(f"setting {name}: needs a treatment and a check")
    for db, d in dbs.items():
        if d.get("treatment") and d["treatment"] not in TREATMENTS:
            raise CoverageError(f"database {db}: unknown treatment")
    return m


# ------------------------------------------------------------------------------ catalog

class Db:
    """``psql`` over a DSN (stdlib only: the Sparks have no psycopg); rows as lists of text.
    Every statement is a catalog read or a count; a failure raises CoverageError."""

    def __init__(self, dsn: str, psql: str = "psql") -> None:
        self.dsn, self.psql = dsn, psql

    def rows(self, query: str) -> list[list[str]]:
        """The rows of ``query``; a statement a hot standby's WAL replay cancelled is run
        again (``standby_route.survive``: one statement, its own session each time), still
        cancelled after the tries or any other failure: CoverageError."""
        from operating.standby_route import survive
        return survive(lambda: self._rows_once(query), what="plaintext coverage: a count")

    def _rows_once(self, query: str) -> list[list[str]]:
        env = dict(os.environ, PGOPTIONS="-c statement_timeout=600s -c default_transaction_read_only=on")
        done = subprocess.run([self.psql, "-X", "-d", self.dsn, "-v", "ON_ERROR_STOP=1", "-At",
                               "-F", "\x1f", "-c", query], capture_output=True, text=True, env=env)
        if done.returncode != 0:
            lines = done.stderr.strip().splitlines() or ["?"]
            # the server's own ERROR/FATAL line (its DETAIL follows it): what failed and why
            said = next((ln for ln in lines if ln.startswith(("ERROR:", "FATAL:", "psql: error:"))),
                        lines[-1])
            raise CoverageError(f"psql failed: {said[:300]}")
        return [line.split("\x1f") for line in done.stdout.splitlines() if line != ""]


def catalog(db: Db) -> dict[str, dict]:
    """Every stored relation (tables, partitioned parents, materialized views) outside the
    system and temp schemas: kind, rows estimate, bytes, and its columns with their types."""
    rows = db.rows(
        "SELECT n.nspname || '.' || c.relname, c.relkind, greatest(c.reltuples, -1)::bigint, "
        "pg_total_relation_size(c.oid), a.attname, format_type(a.atttypid, a.atttypmod) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
        "WHERE c.relkind IN ('r', 'p', 'm') AND NOT c.relispartition "
        f"AND n.nspname NOT IN ({', '.join(repr(s) for s in SYSTEM_SCHEMAS)}) "
        "AND n.nspname NOT LIKE 'pg_temp%' AND n.nspname NOT LIKE 'pg_toast_temp%' "
        "ORDER BY 1, a.attnum")
    out: dict[str, dict] = {}
    for name, kind, tuples, size, col, typ in rows:
        t = out.setdefault(name, {"kind": kind, "rows": int(tuples), "bytes": int(size), "columns": {}})
        t["columns"][col] = typ
    return out


def is_content(typ: str) -> bool:
    base = typ.split("(")[0].replace("[]", "").strip()
    return base in CONTENT_TYPES


def indexes_by_column(db: Db) -> dict[tuple[str, str], list[tuple[str, int]]]:
    """(table, column) -> [(index, bytes)] for every index that reads the column (keys,
    expressions and predicates, from pg_depend)."""
    out: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for table, col, index, size in db.rows(
            "SELECT DISTINCT n.nspname || '.' || t.relname, a.attname, i.relname, "
            "pg_relation_size(i.oid) FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid "
            "JOIN pg_class t ON t.oid = x.indrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
            "JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND (a.attnum = ANY(x.indkey) "
            "OR EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass "
            "AND d.objid = i.oid AND d.refobjid = t.oid AND d.refobjsubid = a.attnum)) "
            f"WHERE n.nspname NOT IN ({', '.join(repr(s) for s in SYSTEM_SCHEMAS)}) "
            "AND n.nspname NOT LIKE 'pg_temp%' AND NOT t.relispartition"):
        out.setdefault((table, col), []).append((index, int(size)))
    return out


# ------------------------------------------------------------------------------ predicates

def _q(col: str) -> str:
    return '"' + col.replace('"', '""') + '"'


TOKEN_SQL_RE = f"^{TOKEN_PREFIX}[a-z2-7]{{{TOKEN_LENGTH - len(TOKEN_PREFIX)}}}$"
_B64 = "([A-Za-z0-9+/]{4})*([A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?"


def envelope_sql(v: str, data_class: str) -> str:
    """SQL: bytea ``v`` is an envelope v1 of ``data_class`` (header bytes only)."""
    code = DataClass(data_class).code
    return (f"(octet_length({v}) >= {ENVELOPE_MIN_BYTES} AND get_byte({v}, 0) = 1 "
            f"AND get_byte({v}, 1) = {code})")


def filled_sql(v: str, typ: str) -> str:
    """SQL: ``v`` holds something to judge (not NULL, not an empty string, array or object)."""
    base = typ.split("(")[0]
    if typ.endswith("[]"):
        return f"(coalesce(cardinality({v}), 0) > 0)"
    if base in ("json", "jsonb"):
        return f"({v} IS NOT NULL AND ({v})::jsonb NOT IN ('{{}}'::jsonb, '[]'::jsonb, 'null'::jsonb, '\"\"'::jsonb))"
    if base == "bytea":
        return f"(coalesce(octet_length({v}), 0) > 0)"
    if base in ("text", "character varying", "character", "citext", "name", "xml"):
        return f"(coalesce({v}::text, '') <> '')"
    return f"({v} IS NOT NULL)"


def _json_strings(v: str, keys: Sequence[str]) -> str:
    """SQL FROM item with column ``x``: the string values of ``keys`` at any depth of JSON
    ``v`` (``*``: every string value)."""
    paths = (['lax $.** ? (@.type() == "string")'] if tuple(keys) == ("*",)
             else [f'lax $.**."{k}" ? (@.type() == "string")' for k in keys])
    return "(" + " UNION ALL ".join(
        f"SELECT jsonb_path_query(({v})::jsonb, '{p}') AS x" for p in paths) + ")"


def sealed_text_sql(v: str, code: int) -> str:
    """SQL: text ``v`` is a sealed text (SEALED_TEXT_MARK + base64 envelope v1 of class
    ``code``)."""
    text = f"substr({v}, 2)"
    # CASE: decode() runs only on a value that is base64 (AND does not fix the order)
    return (f"(CASE WHEN left({v}, 1) = U&'\\FDD0' AND {text} ~ '^{_B64}$' AND "
            f"length({text}) >= 64 THEN get_byte(decode({text}, 'base64'), 0) = 1 AND "
            f"get_byte(decode({text}, 'base64'), 1) = {code} ELSE false END)")


def plain_predicate(entry: Entry, col: str, typ: str) -> Optional[str]:
    """SQL over the sample row ``s``: the value of ``col`` is NOT in its treated form (and
    holds something). None: the treatment has no per-value test (keep)."""
    v = f"s.{_q(col)}"
    base = typ.replace("[]", "")
    is_array = typ.endswith("[]")
    if entry.treatment == "seal":
        if typ == "bytea":
            return f"({v} IS NOT NULL AND NOT {envelope_sql(v, entry.data_class or 'comms')})"
        code = DataClass(entry.data_class or "comms").code
        if base in ("text", "character varying", "citext") and not is_array:
            return f"({v} IS NOT NULL AND {v} <> '' AND NOT {sealed_text_sql(v, code)})"
        if base in ("json", "jsonb") and not is_array and entry.keys:
            # sealed in place under its keys only: every non-empty string there is sealed text
            return (f"EXISTS (SELECT 1 FROM {_json_strings(v, entry.keys)} s_ WHERE "
                    f"s_.x #>> '{{}}' <> '' AND NOT {sealed_text_sql(chr(40) + 's_.x #>> ' + chr(39) + '{}' + chr(39) + chr(41), code)})")
        if base in ("json", "jsonb") and not is_array:
            # sealed in place (operating/crypto/app_seal.py): the JSON string of a sealed text
            j = f"({v})::jsonb"
            return (f"({v} IS NOT NULL AND NOT (jsonb_typeof({j}) = 'string' AND "
                    f"{sealed_text_sql(f'({j} #>> {chr(39)}{{}}{chr(39)})', code)}))")
        return f"({v} IS NOT NULL)"   # arrays, tsvector: sealed only as a bytea target
    if entry.treatment == "tokenise":
        if entry.shape == "json":   # every string under the keys, at any depth
            return (f"EXISTS (SELECT 1 FROM {_json_strings(v, entry.keys)} s_ WHERE "
                    f"s_.x #>> '{{}}' <> '' AND s_.x #>> '{{}}' !~ '{TOKEN_SQL_RE}')")
        if is_array:
            return (f"EXISTS (SELECT 1 FROM unnest({v}) x WHERE x IS NOT NULL AND x <> '' "
                    f"AND x !~ '{TOKEN_SQL_RE}')")
        if base in ("text", "character varying", "citext"):
            return f"({v} IS NOT NULL AND {v} <> '' AND {v} !~ '{TOKEN_SQL_RE}')"
        return f"({v} IS NOT NULL)"
    if entry.treatment == "blind_index":
        if typ == "bytea":
            return (f"({v} IS NOT NULL AND NOT (octet_length({v}) = {BLIND_TOKEN_BYTES} "
                    f"AND get_byte({v}, 0) = 1))")
        if is_array:
            return f"({v} IS NOT NULL AND cardinality({v}) > 0)"
        return f"({v} IS NOT NULL AND ({v})::text <> '')"
    if entry.treatment == "drop_rebuild_sealed":
        return f"({v} IS NOT NULL)"
    return None


# ------------------------------------------------------------------------------ the check

UNSIZED_WHOLE_BYTES = 64 * 2**20


def _sample_from(table: str, info: dict, sample: int, full: bool,
                 full_below: int = 0) -> tuple[str, str]:
    name = ".".join(_q(p) for p in table.split("."))
    rows = info["rows"]
    # never analyzed (no row estimate): read whole when its size is that of a small table
    unsized_small = rows < 0 and full_below > 0 and info.get("bytes", 0) <= UNSIZED_WHOLE_BYTES
    if full or 0 <= rows <= full_below or unsized_small:
        return name, "every row"
    if rows < 0 or rows <= sample * 20:
        return f"(SELECT * FROM {name} LIMIT {int(sample)})", f"first {sample} rows"
    pct = min(100.0, max(0.0001, sample * 3.0 / rows * 100.0))
    return (f"(SELECT * FROM {name} TABLESAMPLE SYSTEM ({pct:.6f}) LIMIT {int(sample)})",
            f"about {sample} sampled rows of ~{rows}")


def check(db: Db, manifest: Manifest, *, database: str = "plx", sample: int = 200,
          full: bool = False, full_below: int = 0) -> dict:
    """The live check over one database (see the module text). Counts only. ``full_below``:
    a table the catalog estimates at no more rows than that is read whole (exact counts)."""
    cat = catalog(db)
    idx = indexes_by_column(db)
    subset = bool(manifest.raw.get("databases", {}).get(database, {}).get("subset_of"))
    findings: list[dict] = []
    # ok = values read and all treated; empty = nothing to judge in what was read
    summary = {t: {"checked": 0, "ok": 0, "empty": 0, "findings": 0} for t in TREATMENTS}
    # the plaintext meter per data class (counts of values read, never a value)
    by_class: dict[str, dict[str, int]] = {}
    absent: list[str] = []
    read: dict[str, str] = {}
    treated: list[str] = []   # columns whose values read were all in their treated form
    unclassified_tables, unclassified_columns = [], 0
    # 1. every content column of the catalog has a decision
    for table, info in cat.items():
        content = [c for c, t in info["columns"].items() if is_content(t)]
        if not content:
            continue
        missing = [c for c in content if manifest.decision(table, c, database) is None]
        if missing:
            unclassified_columns += len(missing)
            unclassified_tables.append(table)
            findings.append({"where": table, "found": "unclassified",
                             "columns": missing, "bytes": info["bytes"]})
    # 2. per manifest table present here: sampled counts of untreated values
    tables = {e.table for e in manifest.entries if _db_matches(manifest, e.db, database)}
    tables |= {t for t, s in manifest.tables.items() if s.get("same_as")}
    for table in sorted(tables):
        if table.endswith(".*"):
            schema = table[:-2]
            present = [t for t in cat if t.startswith(schema + ".")]
            for t in present:
                summary["drop_rebuild_sealed"]["checked"] += 1
                summary["drop_rebuild_sealed"]["findings"] += 1
                findings.append({"where": t, "treatment": "drop_rebuild_sealed",
                                 "found": "table still exists", "bytes": cat[t]["bytes"],
                                 "table_rows": cat[t]["rows"],
                                 "class": key_class("drop_rebuild_sealed").value})
            continue
        info = cat.get(table)
        entries = manifest.entries_of(table, database)
        if info is None:
            if not subset:
                absent.append(table)
            continue
        whole = [e for e in entries if e.column is None]
        if whole:
            e = whole[0]
            summary[e.treatment]["checked"] += 1
            summary[e.treatment]["findings"] += 1
            findings.append({"where": table, "treatment": e.treatment, "found": "table still exists",
                             "bytes": info["bytes"], "why": e.reason, "table_rows": info["rows"],
                             "class": key_class(e.treatment, e.data_class).value})
            continue
        tests = []
        for e in entries:
            if e.treatment == "keep_plaintext" or e.column is None:
                continue
            col = e.column
            typ = info["columns"].get(col)
            if e.treatment in ("seal", "blind_index"):
                target = e.target or f"{col}_{'enc' if e.treatment == 'seal' else 'bidx'}"
                ttyp = info["columns"].get(target)
                if ttyp is not None:
                    tests.append((e, target, ttyp, "target"))
                if target == col:   # the treated value lives in the column itself
                    continue
            if typ is None:
                continue
            tests.append((e, col, typ, "source"))
        if not tests:
            continue
        source, how = _sample_from(table, info, sample, full, full_below)
        read[table] = how
        exprs = []
        for e, col, typ, role in tests:
            if role == "target":   # a converted column: must hold envelopes / tokens only
                pred = (f"(s.{_q(col)} IS NOT NULL AND NOT "
                        f"{envelope_sql('s.' + _q(col), e.data_class or 'comms')})"
                        if e.treatment == "seal" else plain_predicate(e, col, "bytea"))
            else:
                pred = plain_predicate(e, col, typ)
            scope = f"({e.only_where.format(t='s')})" if e.only_where else "true"
            filled = filled_sql("s." + _q(col), "bytea" if role == "target" else typ)
            if role == "source" and e.keys and (e.treatment == "seal" or (
                    e.treatment == "tokenise" and e.shape == "json")):
                # something to judge = a string under the keys (an object without them holds
                # no identity of this kind)
                filled = (f"EXISTS (SELECT 1 FROM {_json_strings('s.' + _q(col), e.keys)} s_ "
                          "WHERE s_.x #>> '{}' <> '')")
            exprs.append(f"count(*) FILTER (WHERE {scope} AND {filled})")
            exprs.append(f"count(*) FILTER (WHERE {scope} AND {filled} AND {pred})")
        try:
            row = db.rows(f"SELECT count(*), {', '.join(exprs)} FROM {source} s")[0]
        except CoverageError as error:   # this table unread (a role without SELECT): a finding
            findings.append({"where": table, "found": "could not be read", "error": str(error),
                             "columns": [f"{e.treatment}:{col}" for e, col, _, _ in tests]})
            continue
        n = int(row[0])
        for i, (e, col, typ, role) in enumerate(tests):
            filled, plain = int(row[1 + 2 * i]), int(row[2 + 2 * i])
            summary[e.treatment]["checked"] += 1
            cls = by_class.setdefault(e.data_class or "unset", {
                "columns": 0, "columns_with_plaintext": 0, "values_read": 0,
                "plaintext_values": 0})
            cls["columns"] += 1
            cls["values_read"] += filled
            cls["plaintext_values"] += plain if e.treatment != "drop_rebuild_sealed" else filled
            cls["columns_with_plaintext"] += int(bool(plain) or e.treatment == "drop_rebuild_sealed")
            found = None
            if e.treatment == "drop_rebuild_sealed":
                found = "column still exists"
            elif plain:
                found = {"seal": "plaintext where sealed", "tokenise": "values not tokenised",
                         "blind_index": "source values still present"}[e.treatment]
                if role == "target":
                    found = "converted column holds values not in the sealed form"
            if found:
                summary[e.treatment]["findings"] += 1
                copies = [{"index": i_, "bytes": b} for i_, b in idx.get((table, col), [])]
                findings.append({"where": f"{table}.{col}", "treatment": e.treatment,
                                 "found": found, "rows_read": n, "read": how, "filled": filled,
                                 "untreated": plain, "by": e.by, "built": e.built,
                                 "table_rows": info["rows"], "every_row": how == "every row",
                                 "class": key_class(e.treatment, e.data_class).value,
                                 **({"indexes": copies} if copies else {})})
            else:
                summary[e.treatment]["ok" if filled else "empty"] += 1
                if filled:
                    treated.append(f"{table}.{col}")
    # 3. settings
    settings = []
    if not subset:
        names = [s["name"] for s in manifest.settings()]
        have = {r[0]: r[1] for r in db.rows(
            "SELECT name, setting FROM pg_settings WHERE name IN (" +
            ", ".join("'" + n.replace("'", "''") + "'" for n in names) + ")")}
        for s in manifest.settings():
            got = have.get(s["name"])
            ok = _setting_ok(s, got)
            settings.append({"name": s["name"], "ok": ok, "now": got,
                             **({"expect": s["expect"]} if "expect" in s else {"check": s["check"]})})
            if not ok:
                findings.append({"where": f"setting {s['name']}", "treatment": s["treatment"],
                                 "found": "setting not as the manifest says", "now": got,
                                 "by": s.get("by", "")})
    return {"ok": not findings, "database": database, "sample": "full" if full else sample,
            "tables_in_catalog": len(cat), "unclassified": {"tables": len(unclassified_tables),
                                                           "columns": unclassified_columns},
            "by_treatment": summary, "by_class": by_class, "absent_manifest_tables": len(absent), "read": read,
            "treated": treated,
            "settings": settings, "findings": findings}


_BOOL = {"on": "on", "true": "on", "yes": "on", "1": "on", "off": "off", "false": "off",
         "no": "off", "0": "off"}


def _setting_ok(s: dict, got: Optional[str]) -> bool:
    if got is None:
        return False
    if "expect" in s:
        a, b = str(s["expect"]).strip().lower(), got.strip().lower()
        return a == b or (a in _BOOL and b in _BOOL and _BOOL[a] == _BOOL[b])
    if s["check"] == "non_empty":
        return bool(got.strip())
    raise CoverageError(f"setting {s['name']}: unknown check {s['check']!r}")


UNREADABLE = b"\x00unreadable"   # a path this user may not look at: a finding, never "absent"


def local_probe(path: str) -> Optional[bytes]:
    """What ``check_files`` needs of one path on this host: None when it does not exist, b""
    for anything but a regular file, else the file's first bytes."""
    from operating.crypto.filestream import MAGIC
    p = Path(os.path.expanduser(path))
    try:
        if not (p.exists() or p.is_symlink()):
            return None
        if not p.is_file():
            return b""
        with open(p, "rb") as handle:
            return handle.read(len(MAGIC))
    except PermissionError:
        return UNREADABLE


def check_files(manifest: Manifest, host: str,
                probe: Optional[Callable[[Sequence[str]], Mapping[str, Optional[bytes]]]] = None
                ) -> dict:
    """The file entries of ``host``: a drop entry whose path exists, a seal entry whose file is
    not a sealed file (``filestream`` magic) or whose seal is not checkable from the file
    (per-row sealing inside a store): findings. Reads at most each file's first 4 bytes.
    ``probe`` answers ``local_probe`` for every path at once (another host's, over ssh)."""
    from operating.crypto.filestream import MAGIC
    entries = [f for f in manifest.raw.get("files", []) if f["host"] == host]
    looked = (probe([f["path"] for f in entries]) if probe is not None
              else {f["path"]: local_probe(f["path"]) for f in entries})
    findings = []
    for f in entries:
        if f["path"] not in looked:
            raise CoverageError(f"{host}: the probe did not answer for {f['path']}")
        head = looked[f["path"]]
        if f["treatment"] == "keep_plaintext" or head is None:
            continue
        if head == UNREADABLE:
            findings.append({"where": f["path"], "treatment": f["treatment"],
                             "found": "could not be checked (no permission)", "by": f.get("by", "")})
            continue
        if f["treatment"] == "drop_rebuild_sealed":
            findings.append({"where": f["path"], "treatment": f["treatment"],
                             "found": "still exists", "by": f.get("by", "")})
            continue
        if head and f.get("form", "file") == "file":
            if head[:len(MAGIC)] == MAGIC:
                continue
            findings.append({"where": f["path"], "treatment": f["treatment"],
                             "found": "not a sealed file", "by": f.get("by", "")})
        else:
            findings.append({"where": f["path"], "treatment": f["treatment"],
                             "found": "plaintext store (sealing not verifiable from the file)",
                             "by": f.get("by", "")})
    return {"host": host, "files_checked": len(entries), "findings": findings}


# ------------------------------------------------------------------------------ static DDL

_SCHEMAS = ("biz", "ontology", "search", "assist", "memory", "insights", "templates", "picture",
            "delta_stage", "crypto", "jobq", "plx_meta", "vault")
# guard-ok: SQL syntax of our own DDL statements (table and column definitions), never meaning
_CREATE = re.compile(r"CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
                     r"(" + "|".join(_SCHEMAS) + r")\.([a-z_0-9{}]+)\s*(\()?", re.I)
_ALTER = re.compile(r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(" + "|".join(_SCHEMAS) +
                    r")\.([a-z_0-9{}]+)\s+(.*?)(?=;|$)", re.I | re.S)
_ADD = re.compile(r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?([a-z_][a-z0-9_]*)\"?\s+([a-z][a-z ]*(?:\([0-9, ]+\))?(?:\[\])?)", re.I)
_NOT_COLUMN = ("primary", "unique", "constraint", "check", "foreign", "exclude", "like")
STATIC_ROOTS = ("operating", "operator_api", "integrations", "tools", "scripts", "deploy", "ontology")


def _strings(path: Path) -> Iterable[str]:
    import ast
    text = path.read_text("utf-8", errors="replace")
    if path.suffix == ".sql":
        yield text
        return
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            yield "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str)
                          else "{}" for v in node.values)


def _split_top(body: str) -> list[str]:
    parts, depth, cur = [], 0, []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def static_ddl(root: Path = REPO) -> list[dict]:
    """Every schema-qualified CREATE TABLE and ALTER TABLE ... ADD COLUMN in the repository's
    code and migrations (tests excluded): the table, and for an explicit column list or an
    added column its name and type. A table name built at run time (``{}``) is reported as
    dynamic (the live check's catalog census covers those)."""
    out = []
    files = [p for r in STATIC_ROOTS for p in (root / r).rglob("*")
             if p.suffix in (".py", ".sql") and p.is_file()
             and "tests" not in p.relative_to(root).parts]
    for path in sorted(files):
        rel = str(path.relative_to(root))
        for s in _strings(path):
            for m in _CREATE.finditer(s):
                table = f"{m.group(1).lower()}.{m.group(2)}"
                if "{" in table:
                    out.append({"table": table, "dynamic": True, "path": rel})
                    continue
                cols = []
                if m.group(3):
                    for part in _split_top(s[m.end():]):
                        words = part.strip().split(None, 1)
                        if len(words) < 2 or words[0].lower() in _NOT_COLUMN:
                            continue
                        name = words[0].strip('"').lower()
                        if not _IDENT.match(name):
                            continue
                        typ = words[1].strip().lower()
                        cols.append((name, typ))
                out.append({"table": table, "columns": cols, "path": rel})
            for m in _ALTER.finditer(s):
                table = f"{m.group(1).lower()}.{m.group(2)}"
                if "{" in table:
                    continue
                cols = [(a.group(1).lower(), a.group(2).strip().lower())
                        for a in _ADD.finditer(m.group(3))]
                if cols:
                    out.append({"table": table, "columns": cols, "path": rel, "alter": True})
    return out


def static_type_is_content(typ: str) -> bool:
    """A DDL type text (``text NOT NULL DEFAULT ''``, ``jsonb``, ``halfvec(1024)``, ``text[]``)
    can hold content."""
    words = typ.replace("[]", " ").replace("(", " ").split()
    if not words:
        return False
    first = words[0]
    if first in ("character", "char") and len(words) > 1 and words[1] == "varying":
        return True
    return first in ("text", "varchar", "char", "character", "citext", "bytea", "json", "jsonb",
                     "xml", "tsvector", "halfvec", "vector", "sparsevec", "bpchar")


def unclassified_static(manifest: Manifest, root: Path = REPO) -> list[str]:
    """Statically created tables and content columns with no manifest decision."""
    missing = []
    for d in static_ddl(root):
        if d.get("dynamic"):
            continue
        table = d["table"]
        if manifest.table_spec(table) is None:
            missing.append(f"{table} (table, {d['path']})")
            continue
        for col, typ in d.get("columns", []):
            if static_type_is_content(typ) and manifest.decision_any(table, col) is None:
                missing.append(f"{table}.{col} ({d['path']})")
    return sorted(set(missing))


# ------------------------------------------------------------------------------ CLI

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m operating.crypto.coverage")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--dsn", required=True)
    c.add_argument("--database", default="plx")
    c.add_argument("--sample", type=int, default=200)
    c.add_argument("--full", action="store_true")
    c.add_argument("--host", help="also check this host's file entries (box, s7d3d, sb4ec)")
    c.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    c.add_argument("--psql", default="psql")
    t = sub.add_parser("totals")
    t.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    v = sub.add_parser("convert-list")
    v.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    args = parser.parse_args(argv)
    try:
        manifest = load(args.manifest)
        if args.cmd == "totals":
            print(json.dumps(manifest.totals(), sort_keys=True))
            return 0
        if args.cmd == "convert-list":
            print(json.dumps({t: manifest.convert_spec(t) for t in manifest.convert_tables()},
                             sort_keys=True))
            return 0
        if args.sample < 1:
            raise CoverageError("--sample must be at least 1")
        report = check(Db(args.dsn, args.psql), manifest, database=args.database,
                       sample=args.sample, full=args.full)
        if args.host:
            files = check_files(manifest, args.host)
            report["files"] = files
            report["findings"] += files["findings"]
            report["ok"] = not report["findings"]
        else:
            report["files"] = "not checked (no --host)"
    except CoverageError as error:
        print(json.dumps({"ok": False, "status": "failed", "error": str(error)}))
        return 2
    print(json.dumps(report, sort_keys=True, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
