#!/usr/bin/env python3
"""Give every Postgres object the agent's role owns to a role the agent will not hold after
the handover (RUNBOOK.md, 'Database objects'; `plx-handover check` blocks while the role owns
anything).

    sudo python3 deploy/pg/handover_owners.py plan  [--role ROLE]
    sudo python3 deploy/pg/handover_owners.py apply [--role ROLE] [--lock-timeout 2s]

ROLE defaults to ``agent_role`` in /etc/plx/handover.json (the switch's own setting); with
neither, it refuses.
    sudo python3 deploy/pg/handover_owners.py undo  --record FILE

Who gets what. Today the role is a superuser, so its views, functions and event triggers run
with a superuser's rights. Each object goes to the superuser ``postgres``, so nothing anyone
can read or run changes:
  * a view runs as its owner: given to a role with fewer rights, every reader through it
    would start failing on the tables under it (11-13 8 PM: two views moved to plx_owner
    before their tables failed every reader);
  * SECURITY DEFINER functions and event triggers must stay a superuser's (event triggers
    cannot be owned by anyone else);
  * tables of the data schemas could go to ``plx_owner`` (ARCH T7), but that file's own
    note says the live database lacks its ``plx_no_code_expr`` guard, without which a table
    owner can plant a column default a superuser session then runs. That move stays T7's
    (deploy/pg/plx_loader_role.sql, its quiet window); this one changes no right.
What stays and why (printed by every run, never skipped silently): the role's default
privileges (``ALTER DEFAULT PRIVILEGES FOR ROLE``: the grants its new tables get while
services still log in as it; they go when the services have their own login), and the
temporary tables of its live sessions.

Each ALTER is its own transaction with a short lock wait (``--lock-timeout``), so a long
reader makes one statement fail, never a queue behind a held lock; re-run for what is left.
It refuses while the business-views refresh runs. Every change is recorded first
(``/var/lib/plx-svc-move/pg/owners-<stamp>.json``); ``undo --record`` gives each object back.
Extensions have no ``ALTER ... OWNER``: they move with ``REASSIGN OWNED`` once nothing else
of the role is left in that database (its lock wait applies the same way).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Optional

NEW_OWNER = "postgres"
HANDOVER = Path("/etc/plx/handover.json")
RECORDS = Path("/var/lib/plx-svc-move/pg")
REFRESH_UNITS = ("plx-business-views.service", "plx-generic-records.service")
PSQL = ["runuser", "-u", "postgres", "--", "psql", "-X", "-At", "-v", "ON_ERROR_STOP=1"]

# One row per object the role owns in the current database: (kind, identity, temp, note).
# kind is the ALTER keyword; identity is already quoted/qualified by Postgres itself.
OBJECTS_SQL = r"""
WITH r AS (SELECT oid FROM pg_roles WHERE rolname = :'role')
SELECT 'TABLE', c.oid::regclass::text, c.relpersistence = 't', c.relkind::text
  FROM pg_class c, r WHERE c.relowner = r.oid AND c.relkind IN ('r', 'p', 'f')
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                  AND d.objid = c.oid AND d.deptype = 'e')
UNION ALL
SELECT CASE c.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
                      ELSE 'SEQUENCE' END,
       c.oid::regclass::text, c.relpersistence = 't', c.relkind::text
  FROM pg_class c, r WHERE c.relowner = r.oid AND c.relkind IN ('v', 'm', 'S')
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                  AND d.objid = c.oid AND d.deptype = 'e')
  -- a sequence owned by a column moves with its table
  AND NOT (c.relkind = 'S' AND EXISTS (
      SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
      AND d.deptype IN ('a', 'i') AND d.refclassid = 'pg_class'::regclass))
UNION ALL
SELECT 'ROUTINE', p.oid::regprocedure::text, false, p.prokind::text
  FROM pg_proc p, r WHERE p.proowner = r.oid
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                  AND d.objid = p.oid AND d.deptype = 'e')
UNION ALL
SELECT 'SCHEMA', quote_ident(n.nspname), n.nspname LIKE 'pg\_temp%' OR n.nspname LIKE
       'pg\_toast\_temp%', ''
  FROM pg_namespace n, r WHERE n.nspowner = r.oid
UNION ALL
SELECT CASE t.typtype WHEN 'd' THEN 'DOMAIN' ELSE 'TYPE' END, t.oid::regtype::text, false,
       t.typtype::text
  FROM pg_type t, r WHERE t.typowner = r.oid
  -- an array type and a table's row type move with what they belong to
  AND NOT EXISTS (SELECT 1 FROM pg_type e WHERE e.typarray = t.oid)
  AND (t.typrelid = 0 OR (SELECT relkind FROM pg_class WHERE oid = t.typrelid) = 'c')
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_type'::regclass
                  AND d.objid = t.oid AND d.deptype = 'e')
UNION ALL
SELECT 'EVENT TRIGGER', quote_ident(e.evtname), false, ''
  FROM pg_event_trigger e, r WHERE e.evtowner = r.oid
UNION ALL
SELECT 'EXTENSION', quote_ident(x.extname), false, ''
  FROM pg_extension x, r WHERE x.extowner = r.oid
UNION ALL
SELECT 'DEFAULT PRIVILEGES', coalesce(a.defaclnamespace::regnamespace::text, '(all)') || ' '
       || a.defaclobjtype::text, false, ''
  FROM pg_default_acl a, r WHERE a.defaclrole = r.oid
ORDER BY 1, 2
"""
# what the role owns in this database but no row above names (extension members, ...)
LEFT_SQL = r"""
SELECT s.classid::regclass::text, count(*) FROM pg_shdepend s
WHERE s.deptype = 'o' AND s.refobjid = (SELECT oid FROM pg_roles WHERE rolname = :'role')
  AND s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
GROUP BY 1 ORDER BY 1
"""
SHARED_SQL = r"""
SELECT 'DATABASE', quote_ident(datname) FROM pg_database
 WHERE datdba = (SELECT oid FROM pg_roles WHERE rolname = :'role')
UNION ALL
SELECT 'TABLESPACE', quote_ident(spcname) FROM pg_tablespace
 WHERE spcowner = (SELECT oid FROM pg_roles WHERE rolname = :'role')
ORDER BY 1, 2
"""


class Refused(Exception):
    pass


def psql(db: str, sql: str, role: str = "", lock_timeout: str = "") -> subprocess.CompletedProcess:
    args = [*PSQL, "-d", db, "-v", f"role={role}"]
    pre = f"SET lock_timeout = '{lock_timeout}';\n" if lock_timeout else ""
    return subprocess.run(args, input=pre + sql, capture_output=True, text=True)


def rows(db: str, sql: str, role: str) -> list[list[str]]:
    done = psql(db, sql, role)
    if done.returncode != 0:
        raise Refused(f"{db}: {done.stderr.strip()[:300]}")
    return [line.split("|") for line in done.stdout.splitlines() if line]


def databases() -> list[str]:
    return [r[0] for r in rows("postgres", "SELECT datname FROM pg_database WHERE datallowconn "
                                            "AND NOT datistemplate ORDER BY 1", "")]


def inventory(role: str, only: Optional[list[str]] = None) -> dict:
    """{db: {"move": [(kind, ident)], "kept": [(kind, ident, why)], "other": {class: n}},
    "_shared": [(kind, ident)]}"""
    out: dict = {}
    for db in databases():
        if only and db not in only:
            continue
        move, kept = [], []
        for kind, ident, temp, _note in rows(db, OBJECTS_SQL, role):
            if temp == "t":
                kept.append((kind, ident, "a live session's temporary object"))
            elif kind == "DEFAULT PRIVILEGES":
                kept.append((kind, ident, "the grants the role's new tables get while services "
                                          "still log in as it (gone when they have their own)"))
            else:
                move.append((kind, ident))
        other = {cls: int(n) for cls, n in rows(db, LEFT_SQL, role)}
        out[db] = {"move": move, "kept": kept, "other": other}
    out["_shared"] = [(k, i) for k, i in rows("postgres", SHARED_SQL, role)
                      if not only or (k == "DATABASE" and i.strip('"') in only)]
    return out


def statement(kind: str, ident: str, owner: str) -> str:
    if kind == "EXTENSION":
        raise ValueError("extensions move with REASSIGN OWNED")
    return f'ALTER {kind} {ident} OWNER TO "{owner}"'


def refresh_running() -> list[str]:
    busy = []
    for unit in REFRESH_UNITS:
        state = subprocess.run(["systemctl", "is-active", unit], capture_output=True,
                               text=True).stdout.strip()
        if state in ("active", "activating", "reloading", "deactivating"):
            busy.append(f"{unit} is {state}")
    return busy


def show_plan(role: str, inv: dict) -> None:
    for db, item in inv.items():
        if db == "_shared":
            for kind, ident in item:
                print(f"{kind} {ident}: {role} -> {NEW_OWNER}")
            continue
        counts: dict = {}
        for kind, _ in item["move"]:
            counts[kind] = counts.get(kind, 0) + 1
        print(f"database {db}: move {sum(counts.values())} "
              f"({', '.join(f'{n} {k.lower()}' for k, n in sorted(counts.items()))}) to {NEW_OWNER}")
        for kind, ident, why in item["kept"]:
            print(f"  KEPT {kind} {ident}: {why}")
        print(f"  owned per pg_shdepend: {item['other']}")


def apply(role: str, lock_timeout: str, force_refresh: bool, stamp: str,
          only: Optional[list[str]] = None) -> int:
    if role in ("postgres", NEW_OWNER):
        raise Refused(f"refusing to move objects away from {role}")
    busy = refresh_running()
    if busy and not force_refresh:
        raise Refused("the business-views refresh is running (" + "; ".join(busy) +
                      "): try again after it ends")
    inv = inventory(role, only)
    RECORDS.mkdir(parents=True, exist_ok=True)
    os.chmod(RECORDS, 0o700)
    record_path = RECORDS / f"owners-{stamp}.json"
    record = {"role": role, "new_owner": NEW_OWNER, "at": stamp, "moved": []}

    def save():
        tmp = record_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, indent=1) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, record_path)
    save()
    failed = 0
    for db, item in inv.items():
        if db == "_shared":
            continue
        for kind, ident in item["move"]:
            if kind == "EXTENSION":
                continue
            if refresh_running() and not force_refresh:
                print("stopped: the business-views refresh started; re-run after it ends")
                save()
                return 3
            # recorded before it runs: an undo of a statement that failed is a no-op
            record["moved"].append({"db": db, "kind": kind, "ident": ident})
            save()
            done = psql(db, statement(kind, ident, NEW_OWNER) + ";", role, lock_timeout)
            if done.returncode != 0:
                failed += 1
                record["moved"][-1]["error"] = done.stderr.strip()[:200]
                print(f"FAILED {db} {kind} {ident}: {done.stderr.strip()[:200]}")
        save()
        left = [k for k, _ in inventory_db(db, role)["move"] if k != "EXTENSION"]
        exts = [i for k, i in inventory_db(db, role)["move"] if k == "EXTENSION"]
        if exts and not left:
            record["moved"].append({"db": db, "kind": "REASSIGN", "ident": ",".join(exts)})
            save()
            done = psql(db, f'REASSIGN OWNED BY "{role}" TO "{NEW_OWNER}";', role, lock_timeout)
            if done.returncode != 0:
                failed += 1
                record["moved"][-1]["error"] = done.stderr.strip()[:200]
                print(f"FAILED {db} REASSIGN OWNED ({', '.join(exts)}): "
                      f"{done.stderr.strip()[:200]}")
        elif exts:
            print(f"{db}: extensions {', '.join(exts)} wait for the {len(left)} object(s) left")
    for kind, ident in inv["_shared"]:
        record["moved"].append({"db": "postgres", "kind": kind, "ident": ident})
        save()
        done = psql("postgres", statement(kind, ident, NEW_OWNER) + ";", role, lock_timeout)
        if done.returncode != 0:
            failed += 1
            record["moved"][-1]["error"] = done.stderr.strip()[:200]
            print(f"FAILED {kind} {ident}: {done.stderr.strip()[:200]}")
    save()
    print(f"record: {record_path}")
    show_plan(role, inventory(role, only))
    return 1 if failed else 0


def inventory_db(db: str, role: str) -> dict:
    move = [(k, i) for k, i, temp, _ in rows(db, OBJECTS_SQL, role)
            if temp != "t" and k != "DEFAULT PRIVILEGES"]
    return {"move": move}


def undo(record_path: Path) -> int:
    record = json.loads(record_path.read_text())
    role, failed = record["role"], 0
    for item in reversed(record["moved"]):
        if item.get("error"):
            continue
        if item["kind"] == "REASSIGN":
            print(f"{item['db']}: extensions {item['ident']} -> {role}: "
                  f"REASSIGN OWNED BY {NEW_OWNER} would take every postgres object; give "
                  "them back by hand if needed (they behave the same under either superuser)")
            continue
        done = psql(item["db"], statement(item["kind"], item["ident"], role) + ";", role, "5s")
        if done.returncode != 0:
            failed += 1
            print(f"FAILED undo {item['db']} {item['kind']} {item['ident']}: "
                  f"{done.stderr.strip()[:200]}")
    return 1 if failed else 0


def agent_role(path: Path = HANDOVER) -> str:
    """The switch's agent role; refuses when it cannot be read (never a guessed name)."""
    try:
        role = json.loads(path.read_text()).get("agent_role")
    except (OSError, ValueError, AttributeError) as error:
        raise Refused(f"no --role and {path} unreadable ({type(error).__name__})") from None
    if not isinstance(role, str) or not role:
        raise Refused(f"no --role and no agent_role in {path}")
    return role


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("verb", choices=("plan", "apply", "undo"))
    ap.add_argument("--role", help=f"the agent's role (default: agent_role in {HANDOVER})")
    ap.add_argument("--lock-timeout", default="2s")
    ap.add_argument("--record", type=Path)
    ap.add_argument("--db", action="append", help="only this database (repeatable); of the "
                    "shared objects only these databases themselves (no tablespace)")
    ap.add_argument("--during-refresh", action="store_true",
                    help="run even while the business-views refresh runs (not advised)")
    args = ap.parse_args(argv)
    if os.geteuid() != 0:
        print("run through sudo (it runs psql as postgres)", file=sys.stderr)
        return 2
    try:
        if not args.role:
            args.role = agent_role()
        if args.verb == "plan":
            show_plan(args.role, inventory(args.role, args.db))
            return 0
        if args.verb == "undo":
            if not args.record:
                raise Refused("undo needs --record")
            return undo(args.record)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return apply(args.role, args.lock_timeout, args.during_refresh, stamp, args.db)
    except Refused as error:
        print(f"handover_owners: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
