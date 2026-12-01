"""The business database's objects for comms-content encryption (operating.crypto.comms): the
key table, the scope map, the key-lookup functions ``plx_aead`` calls, and the grants.

Not a migration (``operating/pg/migrations`` apply on every deploy): an ops step, run by hand
after ``deploy/pg/plx_aead/install.sh`` created the extension, and before the switch leaves
``off`` (docs/data-protection.md 13.6):

    python3 -m operating.crypto.comms_setup plan            # print the SQL
    python3 -m operating.crypto.comms_setup apply --dsn ... # run it (a superuser login)
    python3 -m operating.crypto.comms_setup check --dsn ... # what is there

Everything is additive (a new schema, new tables, new functions, grants on them): no business
table, view or row changes, nothing reads it while the switch is off.

Roles: readers (the API, the eval identity, the model's and the pages' reader roles) may
EXECUTE the opening functions and the key-lookup functions (which return only wrapped keys:
useless without the database-open key a session holds); the API and the build may also load
a session key, seal, and write keys and scopes. Nobody but the owner may UPDATE a key's
identity or DELETE one.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Sequence

READERS = ("plx_api", "plx_eval", "plx_sql_reader", "plx_page_reader", "plx_loader", "plx_owner")
SESSION_LOADERS = ("plx_api", "plx_eval", "plx_loader", "plx_owner")
WRITERS = ("plx_api", "plx_loader", "plx_owner")

DDL = """
CREATE SCHEMA IF NOT EXISTS crypto;
REVOKE ALL ON SCHEMA crypto FROM PUBLIC;

CREATE TABLE IF NOT EXISTS crypto.data_keys (
  dek_id       bytea PRIMARY KEY CHECK (length(dek_id) = 16),
  data_class   text  NOT NULL CHECK (data_class = 'comms'),
  scope        text  NOT NULL CHECK (scope <> ''),
  period       text  NOT NULL CHECK (period <> ''),
  kek_id       text  NOT NULL,
  wrapped      bytea NOT NULL,
  state        text  NOT NULL DEFAULT 'active'
               CHECK (state IN ('active', 'decrypt_only', 'destroyed')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  rewrapped_at timestamptz,
  dok_id       bytea CHECK (dok_id IS NULL OR length(dok_id) = 16),
  db_wrapped   bytea CHECK (db_wrapped IS NULL OR length(db_wrapped) = 60),
  CHECK ((dok_id IS NULL) = (db_wrapped IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS data_keys_one_active
  ON crypto.data_keys (data_class, scope, period) WHERE state = 'active';

CREATE TABLE IF NOT EXISTS crypto.comms_scopes (
  source     text PRIMARY KEY,
  scope      text NOT NULL UNIQUE CHECK (scope ~ '^c[0-9a-f]{24}$'),
  created_at timestamptz NOT NULL DEFAULT now()
);

-- the audiences of each copy set (operating.crypto.app_seal.copy_source: a value read from a
-- message kept in several mailboxes); a reader's key pack takes the copy sets of its audiences
CREATE TABLE IF NOT EXISTS crypto.comms_scope_members (
  source text NOT NULL,
  member text NOT NULL,
  PRIMARY KEY (source, member)
);
CREATE INDEX IF NOT EXISTS comms_scope_members_member ON crypto.comms_scope_members (member);

-- plx_aead's lookups (security definer: the readers hold no grant on the table itself)
CREATE OR REPLACE FUNCTION crypto.comms_dek(p_id bytea)
  RETURNS TABLE (scope text, period text, state text, dok_id bytea, db_wrapped bytea)
  LANGUAGE sql STABLE PARALLEL SAFE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS
  $$ SELECT k.scope, k.period, k.state, k.dok_id, k.db_wrapped FROM crypto.data_keys k
     WHERE k.dek_id = p_id AND k.db_wrapped IS NOT NULL $$;
CREATE OR REPLACE FUNCTION crypto.comms_deks()
  RETURNS TABLE (dek_id bytea, scope text, period text, state text, dok_id bytea,
                 db_wrapped bytea)
  LANGUAGE sql STABLE PARALLEL SAFE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS
  $$ SELECT k.dek_id, k.scope, k.period, k.state, k.dok_id, k.db_wrapped FROM crypto.data_keys k
     WHERE k.db_wrapped IS NOT NULL AND k.state <> 'destroyed' $$;
CREATE OR REPLACE FUNCTION crypto.comms_write_dek(p_scope text, p_period text)
  RETURNS TABLE (dek_id bytea)
  LANGUAGE sql STABLE PARALLEL SAFE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS
  $$ SELECT k.dek_id FROM crypto.data_keys k WHERE k.data_class = 'comms' AND k.scope = p_scope
     AND k.period = p_period AND k.state = 'active' AND k.db_wrapped IS NOT NULL $$;
CREATE OR REPLACE FUNCTION crypto.comms_scope(p_source text) RETURNS text
  LANGUAGE sql STABLE PARALLEL SAFE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS
  $$ SELECT s.scope FROM crypto.comms_scopes s WHERE s.source = p_source $$;
REVOKE ALL ON FUNCTION crypto.comms_dek(bytea), crypto.comms_deks(),
  crypto.comms_write_dek(text, text), crypto.comms_scope(text) FROM PUBLIC;
"""

def door_ddl() -> str:
    """The operator door's opened tables (tools/plx_door.py): one set-returning SQL function
    per comms table, ``plx_door.<table>()``, its row key and comms columns opened. Functions,
    not views: a function's body names its table at run time, so a build's table swap is never
    blocked by it. EXECUTE for nobody but the owner (the door connects as an operator login)."""
    from operating.crypto import comms
    tables: dict[str, list] = {}
    for col in comms.COLUMNS:
        tables.setdefault(col.table, []).append(col)
    out = ["SET LOCAL check_function_bodies = off;",   # a table not built yet is no error
           "CREATE SCHEMA IF NOT EXISTS plx_door;", "REVOKE ALL ON SCHEMA plx_door FROM PUBLIC;"]
    for table, cols in tables.items():
        name = table.split(".", 1)[1]
        key = "chunk_id bigint, field_id bigint, start integer" if cols[0].shape == "body" \
            else "handle text"
        keys = "t.chunk_id, t.field_id, t.start" if cols[0].shape == "body" else "t.handle"
        kinds = ", ".join(f"{c.column} {'bytea' if c.shape == 'body' else 'text'}" for c in cols)
        door_env = {comms.SWITCH: "read", comms.REHEARSAL_ENV: "1"}   # the door opens every column
        opened = ", ".join(comms.opened(f"t.{c.column}", c.table, c.column,
                                        c.row_key.format(t="t"), door_env)
                           for c in cols)
        out.append(f"CREATE OR REPLACE FUNCTION plx_door.{name}() RETURNS TABLE ({key}, {kinds}) "
                   f"LANGUAGE sql STABLE AS $$ SELECT {keys}, {opened} FROM {table} t $$;")
        out.append(f"REVOKE ALL ON FUNCTION plx_door.{name}() FROM PUBLIC;")
    return "\n".join(out)


EXT_OPEN = ("plx_open(bytea, text, text, text)", "plx_open_body(bytea, text, text, text)",
            "plx_open_text(text, text, text, text)", "plx_crypto_loaded()",
            "plx_open_cell(bytea, text, text, bigint, integer)")
EXT_SESSION = ("plx_crypto_set_session(bytea)", "plx_crypto_set_keys(bytea, text)",
               "plx_crypto_may_load()", "plx_crypto_clear()")
# Keys travel as bind parameters (never statement text): a role that loads them logs no bind
# parameter, slow or failed (plx_aead refuses to load a key in a session where either is not 0)
LOG_PINS = (("log_parameter_max_length", "0"), ("log_parameter_max_length_on_error", "0"))
EXT_SEAL = ("plx_seal_text(text, text, text, text, text, text)",
            "plx_seal(bytea, text, text, text, text, text)")


def _grant(role: str, what: str) -> str:
    return (f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN "
            f"EXECUTE 'GRANT {what} TO {role}'; END IF; END $$;")


def _pin(role: str, name: str, value: str) -> str:
    return (f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN "
            f"EXECUTE 'ALTER ROLE {role} SET {name} = {value}'; END IF; END $$;")


def grants() -> str:
    out = []
    for role in READERS:
        out.append(_grant(role, "USAGE ON SCHEMA crypto"))
        out.append(_grant(role, "EXECUTE ON FUNCTION crypto.comms_dek(bytea), "
                                "crypto.comms_deks(), crypto.comms_write_dek(text, text)"))
        out.append(_grant(role, "EXECUTE ON FUNCTION " + ", ".join(EXT_OPEN)))
    for role in SESSION_LOADERS:
        out.append(_grant(role, "EXECUTE ON FUNCTION " + ", ".join(EXT_SESSION)))
        out.extend(_pin(role, name, value) for name, value in LOG_PINS)
    for role in WRITERS:
        out.append(_grant(role, "SELECT, INSERT ON crypto.data_keys, crypto.comms_scopes, "
                                "crypto.comms_scope_members"))
        out.append(_grant(role, "UPDATE (state, wrapped, kek_id, rewrapped_at, dok_id, "
                                "db_wrapped) ON crypto.data_keys"))
        out.append(_grant(role, "EXECUTE ON FUNCTION crypto.comms_scope(text), "
                          + ", ".join(EXT_SEAL)))
    return "\n".join(out)


def plan() -> str:
    """The whole setup, in order: the extension must already exist (install.sh)."""
    return ("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'plx_aead') "
            "THEN RAISE EXCEPTION 'plx_aead is not installed (deploy/pg/plx_aead/install.sh)'; "
            "END IF; END $$;\n" + DDL + "\n" + grants() + "\n" + door_ddl() + "\n")


def apply(conn: Any) -> None:
    """Run ``plan`` on ``conn`` (a superuser login) in one transaction."""
    with conn.transaction():
        conn.execute(plan())


def check(conn: Any) -> dict[str, Any]:
    q = conn.execute
    return {
        "extension": q("SELECT extversion FROM pg_extension WHERE extname = 'plx_aead'"
                       ).fetchone(),
        "keys": q("SELECT count(*) FROM crypto.data_keys").fetchone()[0]
        if q("SELECT to_regclass('crypto.data_keys')").fetchone()[0] else None,
        "scopes": q("SELECT count(*) FROM crypto.comms_scopes").fetchone()[0]
        if q("SELECT to_regclass('crypto.comms_scopes')").fetchone()[0] else None,
        # the key loaders' log pins (role -> {setting: value}); a loader missing one is refused
        # its keys by plx_aead in every session that does not set it to 0 itself
        "log_pins": log_pins(conn),
    }


def log_pins(conn: Any) -> dict[str, dict[str, str]]:
    """Each existing key-loading role's pinned log settings (``LOG_PINS`` names only)."""
    names = [n for n, _ in LOG_PINS]
    out: dict[str, dict[str, str]] = {}
    for role, config in conn.execute(
            "SELECT r.rolname, s.setconfig FROM pg_roles r LEFT JOIN pg_db_role_setting s ON "
            "s.setrole = r.oid AND s.setdatabase = 0 WHERE r.rolname = ANY(%s) ORDER BY 1",
            (list(SESSION_LOADERS),)).fetchall():
        kv = dict(item.split("=", 1) for item in (config or ()))
        out[role] = {n: kv[n] for n in names if n in kv}
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.crypto.comms_setup")
    ap.add_argument("action", choices=("plan", "apply", "check"))
    ap.add_argument("--dsn", help="libpq conninfo of the business database (apply, check)")
    a = ap.parse_args(argv)
    if a.action == "plan":
        sys.stdout.write(plan())
        return 0
    if not a.dsn:
        ap.error("--dsn is required")
    import psycopg
    with psycopg.connect(a.dsn) as conn:
        if a.action == "apply":
            apply(conn)
        print(json.dumps(check(conn), default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
