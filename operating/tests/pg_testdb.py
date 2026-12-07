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


# the migration lists and their application live with the scratch databases (the migration
# proofs use them too); named here for the tests that import them from this module
schema_migrations = scratch_db.schema_migrations
ontology_migrations = scratch_db.ontology_migrations
apply_migrations = scratch_db.apply_migrations


def class_rows_from_pilot(conn, table: str, columns: set) -> None:
    """A fixture table of a business view whose rows state the ``pilot`` flag: the record class
    its builder gives them (pilot, else real) when a row names none, as an insert trigger."""
    if not {"pilot", "record_class"} <= columns:
        return
    conn.execute(f"CREATE OR REPLACE FUNCTION biz.plx_fixture_class_{table}() RETURNS trigger "
                 "LANGUAGE plpgsql AS $$ BEGIN NEW.record_class := coalesce(NEW.record_class, "
                 "CASE WHEN NEW.pilot THEN 'pilot' ELSE 'real' END); RETURN NEW; END $$")
    conn.execute(f"CREATE TRIGGER plx_fixture_class BEFORE INSERT ON biz.{table} "
                 f"FOR EACH ROW EXECUTE FUNCTION biz.plx_fixture_class_{table}()")
