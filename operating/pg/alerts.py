"""The ONE alerts table, ``<schema>.alerts`` (with its runs, ``alert_runs``), and its door.

What deserves an alert is the model's judgement (``operating.alert_judge``: what changed in
the business records, judged per person, written here as rule ``model_alert``). The
fixed-threshold SQL rules that used to fill this table (late, due, undated, price, margin,
demand, reply-owed ... with their day counts, shares and word patterns) are retired (owner
12-08/12-09: no hardcoded definitions; a rule decided what mattered). Their code, timer
(``plx-alerts``) and rows are gone; ``tests.test_no_hardcoded_cases`` keeps them from coming
back.

This module is plumbing only:

* ``ensure``: the tables (``_ddl``, migrations 0044/0045/0086/0122). The guarded page view of
  shared rule alerts had no reader left and is dropped (migration 0124).
* ``read``: the one named read of open (or resolved) alerts a reader may see: classes, held
  column classes, comms units, mailboxes and the reader's own identities are parameters,
  never spliced. Nothing given sees nothing.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, Sequence

from operating.pg import business_views as bv

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,60}$")


# --------------------------------------------------------------------------- the table
def _ddl(s: str) -> list[str]:
    """Migrations 0044_alerts, 0045_alerts_read_time, 0086 and 0122_alerts_judged, for schema
    ``s`` (a test holds them equal)."""
    return [
        f"CREATE TABLE IF NOT EXISTS {s}.alerts ("
        "rule text NOT NULL, kind text NOT NULL, record_table text NOT NULL, "
        "handle text NOT NULL, topic text NOT NULL DEFAULT '', concerns text NOT NULL DEFAULT '', "
        "private boolean NOT NULL DEFAULT false, mailbox text, why text NOT NULL, "
        "since timestamptz NOT NULL, first_seen timestamptz NOT NULL, "
        "last_seen timestamptz NOT NULL, "
        "state text NOT NULL CHECK (state IN ('open', 'resolved')), "
        "resolved_at timestamptz, access_class smallint, "
        "needs smallint[] NOT NULL, col_needs integer[] NOT NULL DEFAULT '{}', "
        "units integer[] NOT NULL DEFAULT '{}', "
        "ai_ok boolean NOT NULL, PRIMARY KEY (rule, handle, topic, concerns), "
        # computed from at least one guarded row: a business row's class or a message's unit
        "CHECK (access_class IS NOT NULL OR cardinality(units) > 0))",
        f"CREATE INDEX IF NOT EXISTS alerts_open ON {s}.alerts (state, kind, since)",
        f"CREATE INDEX IF NOT EXISTS alerts_record ON {s}.alerts (record_table, handle)",
        f"CREATE INDEX IF NOT EXISTS alerts_concerns ON {s}.alerts (concerns) WHERE concerns <> ''",
        f"CREATE TABLE IF NOT EXISTS {s}.alert_runs (rule text PRIMARY KEY, run_at timestamptz "
        "NOT NULL, status text NOT NULL, reason text, open integer, opened integer, "
        "resolved integer, seconds double precision)",
        f"ALTER TABLE {s}.alert_runs ADD COLUMN IF NOT EXISTS skipped jsonb",
        # the columns of ``source_table`` the sentence shows (each column class is tested
        # against the reader's allow-list of exactly those columns)
        f"ALTER TABLE {s}.alerts ADD COLUMN IF NOT EXISTS shows text[] NOT NULL DEFAULT '{{}}'",
        # 0045: what the page view re-checks at READ time: the record row's shown columns,
        # the source rows (table, handles) and every object their lineage names (own, read,
        # per column); the rule's last finished run
        f"ALTER TABLE {s}.alerts ADD COLUMN IF NOT EXISTS record_shows text[] NOT NULL "
        "DEFAULT '{}'",
        f"ALTER TABLE {s}.alerts ADD COLUMN IF NOT EXISTS source_table text",
        f"ALTER TABLE {s}.alerts ADD COLUMN IF NOT EXISTS sources text[]",
        f"ALTER TABLE {s}.alerts ADD COLUMN IF NOT EXISTS objects text[]",
        f"ALTER TABLE {s}.alert_runs ADD COLUMN IF NOT EXISTS ok_at timestamptz",
        f"DO $$ DECLARE v text; BEGIN "
        f"IF EXISTS (SELECT 1 FROM information_schema.columns "
        f"WHERE table_schema = '{s}' AND table_name = 'alerts' "
        f"AND ((column_name = 'access_class' AND udt_name <> 'int4') "
        f"OR (column_name = 'needs' AND udt_name <> '_int4'))) THEN "
        f"IF to_regclass('{s}_page.alerts') IS NOT NULL THEN "
        f"SELECT pg_get_viewdef('{s}_page.alerts'::regclass) INTO v; "
        f"DROP VIEW {s}_page.alerts; END IF; "
        f"ALTER TABLE {s}.alerts ALTER COLUMN access_class TYPE integer; "
        f"ALTER TABLE {s}.alerts ALTER COLUMN needs TYPE integer[]; "
        f"IF v IS NOT NULL THEN "
        f"EXECUTE 'CREATE VIEW {s}_page.alerts WITH (security_barrier = true) AS ' || v; "
        f"IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_page_reader') THEN "
        f"GRANT SELECT ON {s}_page.alerts TO plx_page_reader; END IF; END IF; "
        f"END IF; END $$",
        # 0122: the alert judge's when, title and quoted evidence (operating.needs_judgement)
        f"ALTER TABLE {s}.alerts ADD COLUMN IF NOT EXISTS judged jsonb",
    ]


def _schema(schema: str | None) -> str:
    s = schema or bv.SCHEMA
    if not _NAME.match(s):
        raise ValueError(f"not a schema name: {s!r}")
    return s


def _columns(conn: Any, s: str, table: str) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = %s "
        "AND table_name = %s", (s, table)).fetchall()}


# the columns a table made by an older ``_ddl`` gains (ADD COLUMN IF NOT EXISTS takes an
# ACCESS EXCLUSIVE lock even when the column is there: run only when one is missing)
_ADDED = {"alerts": (("shows", "text[] NOT NULL DEFAULT '{}'"),
                     ("record_shows", "text[] NOT NULL DEFAULT '{}'"),
                     ("source_table", "text"), ("sources", "text[]"), ("objects", "text[]")),
          "alert_runs": (("skipped", "jsonb"), ("ok_at", "timestamptz"))}


def ensure(conn: Any, schema: str | None = None) -> str:
    """The tables (``_ddl``), made when missing and brought up to the columns a table made by
    an older ``_ddl`` lacks. Never in a reader's way: a table or column already there is left
    alone (no lock)."""
    s = _schema(schema)
    with conn.transaction():
        if conn.execute("SELECT to_regclass(%s) IS NULL OR to_regclass(%s) IS NULL",
                        (f"{s}.alerts", f"{s}.alert_runs")).fetchone()[0]:
            for stmt in _ddl(s):
                conn.execute(stmt)
        for table, cols in _ADDED.items():
            have = _columns(conn, s, table)
            for name, decl in cols:
                if name not in have:
                    conn.execute(f"ALTER TABLE {s}.{table} ADD COLUMN IF NOT EXISTS {name} {decl}")
    return s


# --------------------------------------------------------------------------- the named read
def read_sql(schema: str | None = None) -> str:
    """The one read every page uses: open (or resolved) alerts a reader may see, newest first.
    Parameters (named): classes (int2[] the reader holds), units (int[] comms units held:
    ``comms_units`` whose audience key and marks the reader holds; none sees no mail alert),
    col_classes (int[] column classes held; none hides marked cells), mailboxes (text[] readable),
    me (text[] reader's identities: mailbox addresses, staff names), kinds (text[] or NULL),
    state, ai (true: AI reader), limit."""
    s = _schema(schema)
    return (f"SELECT rule, kind, record_table, handle, topic, concerns, why, since, state, "
            f"resolved_at FROM {s}.alerts a WHERE a.state = %(state)s "
            "AND (a.access_class IS NULL OR a.access_class = ANY(%(classes)s::integer[])) "
            "AND (a.access_class IS NOT NULL OR cardinality(a.units) > 0) "
            "AND a.units <@ %(units)s::integer[] "
            "AND a.needs <@ %(classes)s::integer[] "
            "AND a.col_needs <@ %(col_classes)s::integer[] "
            "AND (a.mailbox IS NULL OR a.mailbox = ANY(%(mailboxes)s::text[])) "
            "AND (NOT a.private OR a.concerns = ANY(%(me)s::text[])) "
            "AND (%(kinds)s::text[] IS NULL OR a.kind = ANY(%(kinds)s::text[])) "
            "AND (NOT %(ai)s OR a.ai_ok) "
            "ORDER BY a.since DESC, a.rule, a.handle LIMIT %(limit)s")


def read(conn: Any, *, classes: Sequence[int], units: Sequence[int] = (),
         col_classes: Sequence[int] = (),
         mailboxes: Sequence[str] = (), me: Sequence[str] = (),
         kinds: Sequence[str] | None = None, state: str = "open", ai: bool = False,
         limit: int = 500, schema: str | None = None) -> list[dict[str, Any]]:
    """``read_sql`` with its parameters checked: classes must be given (a full reader passes
    every class id; nothing given sees nothing), state open or resolved."""
    if classes is None or isinstance(classes, (str, bytes)):
        raise ValueError("classes: the reader's access class ids")
    if units is None or isinstance(units, (str, bytes)):
        raise ValueError("units: the reader's comms unit ids")
    if state not in ("open", "resolved"):
        raise ValueError(f"unknown state {state!r}")
    cur = conn.execute(read_sql(schema), {
        "classes": [int(c) for c in classes], "units": [int(u) for u in units],
        "col_classes": [int(c) for c in col_classes],
        "mailboxes": [m.lower() for m in mailboxes], "me": [m.lower() for m in me],
        "kinds": list(kinds) if kinds is not None else None, "state": state, "ai": bool(ai),
        "limit": int(limit)})
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def main(argv: Sequence[str] | None = None) -> int:
    """``ensure``: make (or bring up to date) the table and the guarded views; nothing else
    runs here (the alerts are the model's, ``operator_api.alert_judge_cli run``)."""
    ap = argparse.ArgumentParser(prog="operating.pg.alerts")
    ap.add_argument("command", choices=("ensure",))
    ap.add_argument("--dsn")
    args = ap.parse_args(argv)
    import psycopg
    from operating.pg import config
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as conn:
        print(json.dumps({"schema": ensure(conn)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
