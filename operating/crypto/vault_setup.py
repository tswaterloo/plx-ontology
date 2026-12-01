"""Create or upgrade the identity vault database (``plx_vault``). By hand only, never on deploy.

    python3 -m operating.crypto.vault_setup plan            # print every statement, run nothing
    python3 -m operating.crypto.vault_setup apply --dsn D   # create the objects in database D
                                                            # (a superuser or vault_owner login)
    python3 -m operating.crypto.vault_setup check --dsn D   # what exists and the app role's rights

``plan`` prints three parts: (1) cluster statements (roles, the database) to run once as a
superuser on the cluster that will hold the vault; (2) the schema (``vault_pg.DDL``, idempotent)
and the grants, run inside ``plx_vault``; (3) the pg_hba / pg_ident lines that give the API's OS
user (plx-workbench) the ``vault_app`` login over the local socket, peer-mapped, no password.

Order on a host (rehearse on a Spark copy first, see docs/identity-vault.md):
``plan`` -> review -> cluster part as postgres -> ``apply --dsn 'dbname=plx_vault'`` ->
pg_hba/pg_ident reload -> ``check``. Nothing here flips the switch (``PLX_IDENTITY_VAULT``).
"""
from __future__ import annotations

import argparse
import sys
from typing import Any, Sequence

from operating.crypto.vault_pg import (APP_ROLE, DATABASE, DDL, FULL_ROLE, OPERATOR_ROLE,
                                       OWNER_ROLE, grants, seed_sql)

CLUSTER_SQL = f"""
-- run once as a superuser on the cluster that will hold the vault (not the business database)
CREATE ROLE {OWNER_ROLE} NOLOGIN;
CREATE ROLE {APP_ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
-- every scope: only through this role, held by the operator door's own login (never the app)
CREATE ROLE {FULL_ROLE} NOLOGIN;
CREATE ROLE {OPERATOR_ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
GRANT {FULL_ROLE} TO {OPERATOR_ROLE};
CREATE DATABASE {DATABASE} OWNER {OWNER_ROLE};
REVOKE ALL ON DATABASE {DATABASE} FROM PUBLIC;
GRANT CONNECT ON DATABASE {DATABASE} TO {APP_ROLE}, {OPERATOR_ROLE};
"""

HBA = f"""
# pg_hba.conf (above the generic local line): only the mapped OS users reach plx_vault
local   {DATABASE}   {APP_ROLE}        peer map=plxvault
local   {DATABASE}   {OPERATOR_ROLE}   peer map=plxvaultop
local   {DATABASE}   all          reject
# pg_ident.conf (the operator door's OS user is the owner's choice: agents keep access for now)
plxvault     plx-workbench   {APP_ROLE}
plxvaultop   <operator OS user>   {OPERATOR_ROLE}
"""


def plan() -> str:
    return ("-- (1) cluster\n" + CLUSTER_SQL + "\n-- (2) inside " + DATABASE + "\n" + DDL
            + grants() + "\n-- (2b) the reader table's first rows (as the owner)\n" + seed_sql()
            + "\n-- (3) access\n" + HBA)


def apply(dsn: str, owner: str = OWNER_ROLE, app: str = APP_ROLE,
          full: str = FULL_ROLE, seed: bool = True) -> None:
    import psycopg
    with psycopg.connect(dsn, autocommit=False) as conn:
        conn.execute(DDL)
        conn.execute(grants(owner, app, full))
        if seed:
            conn.execute(seed_sql())
        conn.commit()


def check(dsn: str, app: str = APP_ROLE, full: str = FULL_ROLE) -> dict[str, Any]:
    """What a reviewer needs to see: the objects exist and the app role can neither read sealed
    values nor touch the access log directly."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        q = conn.execute
        return {
            "entries": q("SELECT count(*) FROM vault.entries").fetchone()[0],
            "access_log": q("SELECT count(*) FROM vault.access_log").fetchone()[0],
            "keys": q("SELECT count(*) FROM crypto.data_keys").fetchone()[0],
            "app_reads_sealed": q("SELECT has_column_privilege(%s, 'vault.entries', 'sealed', "
                                  "'SELECT')", (app,)).fetchone()[0],
            "app_reads_log": q("SELECT has_table_privilege(%s, 'vault.access_log', 'SELECT')",
                               (app,)).fetchone()[0],
            "app_writes_log": q("SELECT has_table_privilege(%s, 'vault.access_log', 'INSERT')",
                                (app,)).fetchone()[0],
            "app_reveal": q("SELECT has_function_privilege(%s, "
                            "'vault.reveal(text,text,text)', 'EXECUTE')",
                            (app,)).fetchone()[0],
            "app_reads_readers": q("SELECT has_table_privilege(%s, 'vault.reader_scopes', "
                                   "'SELECT')", (app,)).fetchone()[0],
            "app_writes_readers": q("SELECT has_table_privilege(%s, 'vault.reader_scopes', "
                                    "'INSERT') OR has_table_privilege(%s, 'vault.reader_scopes', "
                                    "'UPDATE') OR has_table_privilege(%s, 'vault.full_roles', "
                                    "'INSERT')", (app, app, app)).fetchone()[0],
            "app_reads_names": q("SELECT has_column_privilege(%s, 'vault.names', 'sealed', "
                                 "'SELECT')", (app,)).fetchone()[0],
            "app_full": q("SELECT pg_has_role(%s, %s, 'MEMBER')", (app, full)).fetchone()[0],
            "readers": q("SELECT count(*) FROM vault.reader_scopes").fetchone()[0],
        }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.crypto.vault_setup")
    ap.add_argument("action", choices=("plan", "apply", "check"))
    ap.add_argument("--dsn", help="libpq connection string of the vault database")
    a = ap.parse_args(argv)
    if a.action == "plan":
        print(plan())
        return 0
    if not a.dsn:
        ap.error(f"{a.action} needs --dsn")
    if a.action == "apply":
        apply(a.dsn)
        print("applied")
        return 0
    for key, value in check(a.dsn).items():
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
