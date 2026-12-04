"""Throwaway Postgres databases for the operating.pg tests (``operating.pg.scratch_db``).

Each test class creates its own database over the local socket and drops it afterwards;
the ``plx`` database is never written. Without psycopg or a reachable server the tests
skip, saying why.
"""
from __future__ import annotations

from pathlib import Path
import unittest

from operating.pg import scratch_db

scratch_db.use_test_cluster()   # the test cluster when one runs (bare runs too)

try:
    import psycopg
except ImportError:  # pragma: no cover - environment without psycopg
    psycopg = None

ADMIN_DSN = scratch_db.ADMIN_DSN


def _admin():
    if psycopg is None:
        raise unittest.SkipTest("psycopg not installed")
    try:
        return scratch_db.admin()
    except psycopg.OperationalError as exc:
        raise unittest.SkipTest(f"no Postgres server: {str(exc).splitlines()[0]}")


def create_db() -> tuple[str, str]:
    """(name, dsn) of a new empty database."""
    _admin().close()
    return scratch_db.create_db()


def drop_db(name: str) -> None:
    _admin().close()
    scratch_db.drop_db(name)


def schema_migrations(*, since: str = "0000") -> list[Path]:
    """Ordered SQL migrations from ``since`` onward suitable for a fresh schema-only test DB"""
    from operating import pg_migrate
    migrations_dir = Path(__file__).resolve().parents[1] / "pg" / "migrations"
    out: list[Path] = []
    for path in sorted(migrations_dir.glob("[0-9]*.sql")):
        if path.name < since:
            continue
        text = path.read_text(encoding="utf-8")
        if pg_migrate._AUTOCOMMIT_RE.search(text) or pg_migrate._REQUIRE_REL_RE.search(text):
            continue
        out.append(path)
    return out


def ontology_migrations() -> list[Path]:
    """Ordered ontology-only migrations (0006 onward) for ontology-store fixtures such as
    ``pg_store_mode``: applies every ``ontology.*`` migration (including 0105/0108) without
    creating unrelated ``biz.*`` / ``assist.*`` tables (such as ``biz.parties`` or
    ``assist.po_events``) or touching cluster-wide ``pg_authid`` roles before ``bv.build``."""
    import re
    other_ddl = re.compile(
        r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW|SCHEMA)\s+(?:IF\s+NOT\s+EXISTS\s+)?"
        r"(?:biz|assist|memory|templates)\b",
        re.IGNORECASE,
    )
    out: list[Path] = []
    for path in schema_migrations(since="0006"):
        text = path.read_text(encoding="utf-8")
        if "ontology." not in text:
            continue
        if other_ddl.search(text):
            continue
        out.append(path)
    return out


def apply_migrations(pg: object, migrations: list[Path]) -> None:
    """Apply ``migrations`` on ``pg``, skipping superuser-only migrations
    (e.g. ``0051_text_array_ops``) when connected as a non-superuser test role
    such as ``plx_test`` under ``tools/testslot.py``, and retrying cluster-wide
    ``pg_authid`` deadlocks when parallel test workers run role-granting DDL."""
    import random
    import time
    is_super = bool(pg.execute(
        "SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user"
    ).fetchone()[0])
    for migration in migrations:
        text = migration.read_text(encoding="utf-8")
        if not is_super and "needs a superuser" in text:
            continue
        for attempt in range(8):
            try:
                pg.execute(text)
                break
            except psycopg.errors.DeadlockDetected:
                if attempt == 7:
                    raise
                time.sleep(0.05 * (attempt + 1) + random.uniform(0, 0.05))
