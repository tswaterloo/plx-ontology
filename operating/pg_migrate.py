"""Leaf Postgres SQL migration runner (no dependency on ``operating.pg.pool`` or comms crypto).

Shared by ``operating.pg.migrate`` and ``operating.jobq.schema`` so the job queue schema
runner stays decoupled from the full Postgres pool / host graph.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
_PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
MAX_HALFVEC_INDEX_DIM = 4000
LEDGER = "plx_meta"
LOCK_KEY = 0x504C58_5047  # "PLXPG": one migrate at a time per database

_META_DDL = """
CREATE SCHEMA IF NOT EXISTS {schema};
CREATE TABLE IF NOT EXISTS {schema}.migrations (
    version    integer PRIMARY KEY,
    name       text NOT NULL,
    sha256     text NOT NULL,
    params     jsonb NOT NULL DEFAULT '{{}}',
    applied_at timestamptz NOT NULL DEFAULT now()
);
"""


def _meta_ddl(ledger: str) -> sql.Composed:
    return sql.SQL(_META_DDL).format(schema=sql.Identifier(ledger))


class MigrationError(RuntimeError):
    pass


def migration_files(directory: Path) -> list[tuple[int, str, Path]]:
    out, seen = [], set()
    for path in sorted(directory.iterdir()):
        if path.suffix != ".sql":
            continue
        match = _NAME.match(path.name)
        if not match:
            raise MigrationError(f"migration_name_invalid:{path.name}")
        version = int(match.group(1))
        if version in seen:
            raise MigrationError(f"migration_version_duplicate:{version}")
        seen.add(version)
        out.append((version, path.stem, path))
    return out


def render(template: str, values: dict[str, Any], *, max_dim: int = MAX_HALFVEC_INDEX_DIM) -> str:
    def sub(match: re.Match[str]) -> str:
        name = match.group(1)
        if name == "embed_dim":
            dim = values["embed_dim"]
            if not isinstance(dim, int) or isinstance(dim, bool) or not (1 <= dim <= max_dim):
                raise MigrationError(f"embed_dim_invalid:{dim!r}")
            return str(dim)
        if name == "embed_model":
            model = values["embed_model"]
            if not isinstance(model, str) or not model:
                raise MigrationError("embed_model_invalid")
            return "'" + model.replace("'", "''") + "'"
        raise MigrationError(f"migration_parameter_unknown:{name}")
    return _PLACEHOLDER.sub(sub, template)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def applied(conn: psycopg.Connection, ledger: str = LEDGER) -> dict[int, dict[str, Any]]:
    cur = conn.cursor(row_factory=tuple_row)
    row = cur.execute("SELECT to_regclass(%s)", (f'"{ledger}".migrations',)).fetchone()
    if row[0] is None:
        return {}
    return {v: {"name": n, "sha256": s, "params": p, "applied_at": a}
            for v, n, s, p, a in cur.execute(
                sql.SQL("SELECT version, name, sha256, params, applied_at FROM {}.migrations "
                        "ORDER BY version").format(sql.Identifier(ledger))).fetchall()}


def status(conn: psycopg.Connection, directory: Path, ledger: str = LEDGER) -> dict[str, Any]:
    with conn.transaction():  # read-only; leaves the connection as it found it
        done = applied(conn, ledger)
    files = migration_files(directory)
    drift = [name for version, name, path in files
             if version in done and done[version]["sha256"] != _sha(path.read_text("utf-8"))]
    known = {version for version, _, _ in files}
    return {
        "applied": [done[v]["name"] for v in sorted(done)],
        "pending": [name for version, name, _ in files if version not in done],
        "drift": drift,
        "unknown_applied": [done[v]["name"] for v in sorted(done) if v not in known],
    }


_AUTOCOMMIT_RE = re.compile(r"^--\s*pg_migrate:\s*autocommit\s*$", re.MULTILINE)
_REQUIRE_REL_RE = re.compile(
    r"^--\s*pg_migrate:\s*require-relation\s+([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)\s*$",
    re.MULTILINE,
)
_CONCURRENT_IDX_RE = re.compile(
    r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"([a-z_][a-z0-9_]*)\s+ON\s+(?:ONLY\s+)?([a-z_][a-z0-9_]*)\.[a-z_][a-z0-9_]*\b",
    re.IGNORECASE | re.DOTALL,
)


def _split_statements(sql_text: str) -> list[str]:
    """Split a simple autocommit migration into executable SQL statements (stripping
    full-line ``--`` comments so empty comment blocks are skipped)."""
    lines = [ln for ln in sql_text.splitlines() if not ln.lstrip().startswith("--")]
    body = "\n".join(lines)
    return [stmt.strip() for stmt in body.split(";") if stmt.strip()]


def _run_concurrent_stmt(cur: Any, stmt: str) -> None:
    """Execute one autocommit statement. For ``CREATE INDEX CONCURRENTLY``, drop any prior
    INVALID shell of the same index name first (e.g. from an interrupted build) and verify
    ``indisvalid = true`` afterwards so a half-built index is never recorded as applied."""
    match = _CONCURRENT_IDX_RE.match(stmt)
    if match:
        idx_name, schema_name = match.group(1), match.group(2)
        invalid = cur.execute(
            "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relname = %s AND NOT i.indisvalid",
            (schema_name, idx_name),
        ).fetchone()
        if invalid is not None:
            cur.execute(
                sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {}.{}").format(
                    sql.Identifier(schema_name), sql.Identifier(idx_name)
                )
            )
    cur.execute(stmt)
    if match:
        idx_name, schema_name = match.group(1), match.group(2)
        valid = cur.execute(
            "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relname = %s",
            (schema_name, idx_name),
        ).fetchone()
        if not valid or not valid[0]:
            raise MigrationError(f"concurrent_index_invalid:{schema_name}.{idx_name}")


def migrate(conn: psycopg.Connection, *, values: dict[str, Any], directory: Path,
            ledger: str = LEDGER, lock_key: int = LOCK_KEY,
            max_dim: int = MAX_HALFVEC_INDEX_DIM) -> list[str]:
    """Apply every pending migration in order; return the names applied (empty when current)."""
    ran: list[str] = []
    if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise MigrationError("migrate_needs_idle_connection")
    cur = conn.cursor(row_factory=tuple_row)   # whatever row factory the connection has
    for version, name, path in migration_files(directory):
        template = path.read_text("utf-8")
        digest = _sha(template)
        if _AUTOCOMMIT_RE.search(template):
            rendered = render(template, values, max_dim=max_dim)
            required_rels = _REQUIRE_REL_RE.findall(template)
            # Fast transactional check first (ensures ledger exists and catches drift/already applied)
            with conn.transaction():
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
                cur.execute(_meta_ddl(ledger))
                row = cur.execute(
                    sql.SQL("SELECT sha256 FROM {}.migrations WHERE version = %s")
                    .format(sql.Identifier(ledger)), (version,),
                ).fetchone()
                if row is not None:
                    if row[0] != digest:
                        raise MigrationError(f"migration_drift:{name}")
                    continue
            # Run CONCURRENTLY statements outside any transaction block under a session advisory lock
            prev_autocommit = conn.autocommit
            conn.autocommit = True
            locked = False
            try:
                cur.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
                locked = True
                row = cur.execute(
                    sql.SQL("SELECT sha256 FROM {}.migrations WHERE version = %s")
                    .format(sql.Identifier(ledger)), (version,),
                ).fetchone()
                if row is not None:
                    if row[0] != digest:
                        raise MigrationError(f"migration_drift:{name}")
                    continue
                rels_ready = all(
                    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (rel,)).fetchone()[0]
                    for rel in required_rels
                )
                if rels_ready:
                    for stmt in _split_statements(rendered):
                        _run_concurrent_stmt(cur, stmt)
                cur.execute(
                    sql.SQL("INSERT INTO {}.migrations (version, name, sha256, params) "
                            "VALUES (%s, %s, %s, %s)").format(sql.Identifier(ledger)),
                    (version, name, digest, json.dumps(values, sort_keys=True)),
                )
                ran.append(name)
            finally:
                if not conn.closed:
                    if locked:
                        try:
                            cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        conn.autocommit = prev_autocommit
                    except Exception:  # noqa: BLE001
                        pass
            continue
        with conn.transaction():
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
            cur.execute(_meta_ddl(ledger))
            row = cur.execute(sql.SQL("SELECT sha256 FROM {}.migrations WHERE version = %s")
                              .format(sql.Identifier(ledger)), (version,)).fetchone()
            if row is not None:
                if row[0] != digest:
                    raise MigrationError(f"migration_drift:{name}")
                continue
            cur.execute(render(template, values, max_dim=max_dim))
            cur.execute(
                sql.SQL("INSERT INTO {}.migrations (version, name, sha256, params) "
                        "VALUES (%s, %s, %s, %s)").format(sql.Identifier(ledger)),
                (version, name, digest, json.dumps(values, sort_keys=True)))
            ran.append(name)
    return ran
