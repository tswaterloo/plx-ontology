"""When each source last confirmed what the served records say: ``<biz>.source_checked`` and
the Ask's ``<biz>_sql.source_checked`` view, one row per binding (``records.source``), so the
model can see how stale a record may be (12-09: 36 large Portal relations, 61.6M rows, had
no check for deleted rows since Oct 28-30, and nothing said so).

Per binding of the compiled schema:

* ``checked_at``: the last time the source confirmed which of the relation's records exist
  (a record deleted at the source before then is marked missing and leaves the served set);
  ``checked_by`` says how: the Portal mirror's ``full_traversal`` or ``key_scan``
  (``integrations.source_mirror.presence_confirmed``: the deletion rotation's key scans),
  another family's ``full_read`` (its capture's last whole read of the relation) or
  ``oldest_unit_read`` (the relation is read in units, mailboxes, calendars, companies: the
  oldest unit's last read), or ``not_stated`` (the capture states neither: ``checked_at``
  empty, never guessed);
* ``refreshed_at``: the last time its content was read (changes are current as of then;
  an incremental read sees changes, never deletions);
* ``check_in_progress_since``: a Portal key scan under way.

Read from the mirror's file (read-only, one short read of its ~1,000 relation rows) and the
served store's ``store_meta`` ``source_freshness`` (what the delta recorded of each capture).
No business value is in it: one row per binding, the same for every reader.

    python3 -m operating.pg.source_checked refresh [--state DIR]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any, Mapping

TABLE = VIEW = "source_checked"
PORTAL = "portal_api"
COLUMNS = (("source", "text PRIMARY KEY"), ("family", "text NOT NULL"),
           ("relation", "text NOT NULL"), ("checked_at", "timestamptz"),
           ("checked_by", "text NOT NULL"), ("refreshed_at", "timestamptz"),
           ("check_in_progress_since", "timestamptz"), ("read_at", "timestamptz NOT NULL"))
SHOWN = tuple(n for n, _ in COLUMNS)


def _ts(text: Any) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        moment = dt.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)).isoformat()


def family_checked(entry: Mapping[str, Any] | None) -> tuple[str | None, str, str | None]:
    """(checked_at, checked_by, refreshed_at) of one relation of a capture family from its
    ``source_freshness`` entry."""
    entry = entry if isinstance(entry, Mapping) else {}
    refreshed = _ts(entry.get("last_refresh_at"))
    full = _ts(entry.get("last_full_traversal_at"))
    if full:
        return full, "full_read", refreshed
    units = sorted(t for t in (_ts(u) for u in entry.get("unit_times") or ()) if t)
    if units:
        return units[0], "oldest_unit_read", refreshed
    return None, "not_stated", refreshed


def rows(schema: Any, freshness: Mapping[str, Any], mirror: sqlite3.Connection | None
         ) -> list[dict[str, Any]]:
    """One row per binding with a relation (module doc). ``mirror`` None: the Portal's
    bindings say ``not_stated`` (the mirror could not be read; never a guessed time)."""
    from integrations.source_mirror import presence_confirmed
    portal = presence_confirmed(mirror) if mirror is not None else {}
    out = []
    for _tid, spec in sorted(schema.object_types.items()):
        for b in spec.get("bindings") or ():
            family, relation = b.get("source"), b.get("relation")
            if not family or not relation:
                continue
            row = {"source": b["id"], "family": family, "relation": relation,
                   "check_in_progress_since": None}
            if family == PORTAL:
                held = portal.get(relation) or {}
                row.update(checked_at=_ts(held.get("at")),
                           checked_by=held.get("basis") if held.get("at") else "not_stated",
                           refreshed_at=_ts(held.get("last_refresh_at")),
                           check_in_progress_since=_ts(held.get("scan_in_progress_since")))
            else:
                at, by, refreshed = family_checked(
                    (freshness.get(family) or {}).get(relation))
                row.update(checked_at=at, checked_by=by, refreshed_at=refreshed)
            out.append(row)
    return out


def ddl(schema: str) -> str:
    return (f"CREATE TABLE IF NOT EXISTS {schema}.{TABLE} ("
            + ", ".join(f"{n} {t}" for n, t in COLUMNS) + ")")


def apply(write: Any, state_dir: Path, schema_name: str | None = None) -> dict[str, Any]:
    """Replace ``<schema>.source_checked`` in the caller's transaction."""
    from ontology.schema import load_schema
    from operating.pg import business_views as bv
    schema_name = schema_name or bv.SCHEMA
    got = write.execute("SELECT value FROM ontology.store_meta WHERE key = 'source_freshness'"
                        ).fetchone()
    freshness = json.loads(got[0]) if got and got[0] else {}
    path = Path(state_dir) / "case-runtime" / "source-mirror.sqlite"
    mirror, error = None, None
    try:
        if path.is_file():
            mirror = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
        else:
            error = "mirror_absent"
        found = rows(load_schema(), freshness, mirror)
    except sqlite3.Error as exc:
        error, found = f"mirror_unreadable: {type(exc).__name__}", rows(load_schema(),
                                                                         freshness, None)
    finally:
        if mirror is not None:
            mirror.close()
    write.execute(ddl(schema_name))
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    write.execute(f"DELETE FROM {schema_name}.{TABLE}")
    names = [n for n, _ in COLUMNS]
    with write.cursor().copy(f"COPY {schema_name}.{TABLE} ({', '.join(names)}) "
                             "FROM STDIN") as cp:
        for row in found:
            cp.write_row([now if n == "read_at" else row.get(n) for n in names])
    return {"written": len(found), "mirror_error": error,
            "not_stated": sum(r["checked_by"] == "not_stated" for r in found)}


def make_view(write: Any, schema: str | None = None) -> bool:
    """The Ask's view (every row: binding-level facts, no business value) and its grants;
    no table yet: no view."""
    from operating.pg import business_views as bv
    from operating.pg import sql_views
    src = schema or bv.SCHEMA
    dst = sql_views.guarded_schema(schema)
    if write.execute("SELECT to_regnamespace(%s) IS NULL OR to_regclass(%s) IS NULL",
                     (dst, f"{src}.{TABLE}")).fetchone()[0]:
        return False
    made = sql_views.put(write, f"{dst}.{VIEW}",
                         f"CREATE VIEW {dst}.{VIEW} AS SELECT {', '.join(SHOWN)} "
                         f"FROM {src}.{TABLE}")
    write.execute(f"REVOKE ALL ON {dst}.{VIEW} FROM PUBLIC")
    sql_views._grant(write, (sql_views.ROLE, *sql_views.COMMS_READERS),
                     f"SELECT ON {dst}.{VIEW}")
    return made


ASK_DOC = (
    "When each source last confirmed its records, ONE ROW PER SOURCE BINDING: join "
    "records.source = source_checked.source. checked_at: the last time the source confirmed "
    "which of these records exist (a record deleted there before then is gone from the "
    "data; one deleted after may still be here); checked_by: full_traversal or key_scan "
    "(Portal), full_read or oldest_unit_read (other systems), not_stated (unknown: say so). "
    "refreshed_at: content current as of then. Say how old the check is when it matters.", {
        "source": "text: the binding (records.source)",
        "family": "text: the system family (portal_api, bc, graph_mail, ...)",
        "relation": "text: the source table or collection",
        "checked_at": "timestamptz: last confirmation of which records exist (null: unknown)",
        "checked_by": "text: full_traversal, key_scan, full_read, oldest_unit_read, not_stated",
        "refreshed_at": "timestamptz: last read of changed content",
        "check_in_progress_since": "timestamptz: a Portal key scan under way since",
        "read_at": "timestamptz: when this table was written"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("refresh")
    p.add_argument("--state", default="/data/plx-state")
    p.add_argument("--dsn", default=None)
    args = parser.parse_args(argv)
    import psycopg
    from operating.pg import config
    with psycopg.connect(args.dsn or config.dsn()) as write:
        write.execute("SET statement_timeout = '120s'")
        report = apply(write, Path(args.state))
        report["view"] = make_view(write)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["mirror_error"] is None else 2


if __name__ == "__main__":
    sys.exit(main())
