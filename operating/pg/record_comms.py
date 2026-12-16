"""``<biz>.record_comms``: the content-free index of which messages name which record (speed specs
8.2, SV3 rev 2). One row per (page key, comms view, message): the message's handle, its time (order
only) and the source record handle that matched (``via``). No subject, sender or text, so nothing
here is a comms fingerprint input and nothing is revealed by the table itself: a read always joins it
to the guarded ``<biz>_person.<view>``, whose own predicate drops what the reader may not see.

The link is ``<view>.records`` (the source record handles a message names), joined to
``<biz>.records.handle`` (not unique: a handle can be several records) and spread over every member
record of the same purchase order (``record_pages.members``), because record pages are keyed per member
record today. ``build`` diff-applies in one transaction: rows gone are deleted, new ones inserted, a
changed time or ``via`` updated; nothing else is written.

It stays current as a follower of the business views (``follow``, called by
``business_views.refresh`` like the record pages): after the first deliberate ``build`` (a
heavy write: run by hand, ``--dry-run`` first), every refresh in which a view it reads was
rebuilt applies the difference; its ``state`` row (``record_comms``) keeps what it was built
from. Until then readers get an empty index (12-15: 0 rows, the build never ran: the
record pages' linked mail and files were blank and nothing said why).

  python3 -m operating.pg.record_comms build [--dry-run] [--schema S] [--dsn DSN]
  python3 -m operating.pg.record_comms undo [--schema S] [--dsn DSN]   # empty it again
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from typing import Any, Sequence

from operating.pg import business_views as bv

TABLE = "record_comms"
MIGRATION = Path(__file__).with_name("migrations") / "0068_record_comms.sql"
# (comms view, the column that orders it): the four views a record's messages live in
VIEWS = (("emails", "received_at"), ("attachments", "seen_at"),
         ("teams_messages", "created_at"), ("sharepoint_files", "modified_at"))
COLUMNS = ("record_id", "comm_view", "comm_handle", "at", "via")


def ensure(pg: Any, schema: str | None = None) -> None:
    from operating.pg import business_comms as bc
    from operating.pg import sql_views
    s = schema or bv.SCHEMA
    pg.execute(MIGRATION.read_text(encoding="utf-8").replace("biz_person", f"{s}_person")
               .replace("biz.", f"{s}."))
    # the count-only view of the messages the reader's scope holds back, made from the comms
    # views' own conditions (``business_comms.hidden_ddl``); only over the tables built here
    person = sql_views.person_schema(s)
    built = [bv.VIEWS[n] for n, _ in VIEWS if n in bv.VIEWS and pg.execute(
        "SELECT to_regclass(%s)", (f"{s}.{n}",)).fetchone()[0] is not None]
    if built:
        bc.ensure_unit_op(pg)   # the operator the unit rule reads
        sql_views.put(pg, f"{person}.record_comms_hidden", bc.hidden_ddl(s, person, built))
        sql_views._grant(pg, sql_views.PERSON_READERS, f"SELECT ON {person}.record_comms_hidden")


STATE = TABLE   # its row in ``<biz>.state``
# what the index is built from: the views it joins (their build stamps in ``<biz>.state``)
SOURCES = tuple(v for v, _ in VIEWS) + ("purchase_orders", "purchase_order_lines")


def _stamps(pg: Any, s: str) -> dict[str, str]:
    return {v: b for v, b in pg.execute(f"SELECT view, built_at FROM {s}.state WHERE view = "
                                        "ANY(%s)", (list(SOURCES),))}


def follow(dsn: str, schema: str | None = None) -> dict[str, Any]:
    """After the business views' refresh: apply the difference when a view it reads was
    rebuilt since its last build. Nothing before a first deliberate ``build``."""
    import psycopg
    s = schema or bv.SCHEMA
    with psycopg.connect(dsn, autocommit=True) as pg:
        held = pg.execute(f"SELECT notes FROM {s}.state WHERE view = %s", (STATE,)).fetchone()
        if held is None or (held[0] or {}).get("from") == _stamps(pg, s):
            return {}
    return {"record_comms": build(dsn, schema)}


def build(dsn: str, schema: str | None = None, *, dry_run: bool = False) -> dict[str, Any]:
    """Stage every (page key, message) pair and make the table equal it, in place. Returns the
    counts per view and the handles of ``records`` that matched no record (listed by prefix:
    ``unmatched``, never dropped silently). ``dry_run``: everything staged and counted, then
    rolled back (nothing written)."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as pg:
        return apply(pg, schema, dry_run=dry_run)


def undo(dsn: str, schema: str | None = None) -> dict[str, Any]:
    """Empty the index again and forget its build (readers then get no linked messages, as
    before the first build; ``follow`` does nothing until the next deliberate ``build``)."""
    import psycopg
    s = schema or bv.SCHEMA
    with psycopg.connect(dsn) as pg:
        n = pg.execute(f"SELECT count(*) FROM {s}.{TABLE}").fetchone()[0]
        pg.execute(f"TRUNCATE {s}.{TABLE}")
        pg.execute(f"DELETE FROM {s}.state WHERE view = %s", (STATE,))
        pg.commit()
    return {"emptied": int(n)}


def apply(pg: Any, schema: str | None = None, *, dry_run: bool = False) -> dict[str, Any]:
    """``build`` on the caller's autocommit connection (its statement count is the same for any
    number of messages: every step is set-based). ``dry_run``: staged into temporary tables
    and compared, the counts of what a build would insert, update and delete; nothing of the
    table or its state is written."""
    from operating.pg import page_items, record_pages
    s = schema or bv.SCHEMA
    started = time.monotonic()
    for needed in ("records", "purchase_orders", "lineage"):
        if pg.execute("SELECT to_regclass(%s)", (f"{s}.{needed}",)).fetchone()[0] is None:
            raise RuntimeError(f"{s}.{needed} is not built: no record comms")
    with page_items.room(pg, 0.5, "record_comms.build"):   # the WAL budget and the one disk budget
        if not dry_run:
            ensure(pg, s)
        pg.execute("SET statement_timeout = '900s'")
        with pg.transaction():
            record_pages.members(pg, s)
            pg.execute("DROP TABLE IF EXISTS pg_temp.rc_stage, pg_temp.rc_unmatched, pg_temp.rc_pages")
            pg.execute("CREATE TEMP TABLE rc_stage (record_id text, comm_view text, "
                       "comm_handle text, at timestamptz, via text)")
            pg.execute("CREATE TEMP TABLE rc_unmatched (comm_view text, via text)")
            # a record's member records (itself included) for every page key
            pg.execute("CREATE TEMP TABLE rc_pages AS SELECT DISTINCT a.record_id AS src, "
                       "b.record_id AS page FROM rp_map a JOIN rp_map b USING (hdr)")
            pg.execute("CREATE INDEX ON rc_pages (src)")
            for view, at in VIEWS:
                if pg.execute("SELECT to_regclass(%s)", (f"{s}.{view}",)).fetchone()[0] is None:
                    continue
                pg.execute(
                    "INSERT INTO rc_stage SELECT DISTINCT ON (page, e.handle) page, %s, e.handle, "
                    f"e.{at}, h FROM (SELECT e.handle, e.{at}, h FROM {s}.{view} e CROSS JOIN "
                    "LATERAL unnest(e.records) h WHERE e.records <> '{}') e "
                    f"JOIN {s}.records r ON r.handle = e.h "
                    "CROSS JOIN LATERAL (SELECT src, page FROM rc_pages WHERE src = r.record_id "
                    "UNION SELECT r.record_id, r.record_id) p(src, page) "
                    "ORDER BY page, e.handle, e.h", (view,))
                pg.execute(
                    "INSERT INTO rc_unmatched SELECT DISTINCT %s, h FROM (SELECT unnest(records) "
                    f"h FROM {s}.{view} WHERE records <> '{{}}') x WHERE NOT EXISTS (SELECT 1 "
                    f"FROM {s}.records r WHERE r.handle = x.h)", (view,))
            per_view = dict(pg.execute("SELECT comm_view, count(*) FROM rc_stage GROUP BY 1"
                                       ).fetchall())
            lost = pg.execute("SELECT comm_view, split_part(via, '/', 3), count(*) FROM "
                              "rc_unmatched GROUP BY 1, 2 ORDER BY 3 DESC").fetchall()
            gone_sql = (f"FROM {s}.{TABLE} t WHERE NOT EXISTS (SELECT 1 FROM rc_stage st WHERE "
                        "st.record_id = t.record_id AND st.comm_view = t.comm_view AND "
                        "st.comm_handle = t.comm_handle)")
            if dry_run:
                inserted, updated = pg.execute(
                    "SELECT count(*) FILTER (WHERE t.record_id IS NULL), count(*) FILTER "
                    "(WHERE t.record_id IS NOT NULL AND (t.at, t.via) IS DISTINCT FROM "
                    f"(st.at, st.via)) FROM rc_stage st LEFT JOIN {s}.{TABLE} t USING "
                    "(record_id, comm_view, comm_handle)").fetchone()
                gone = pg.execute("SELECT count(*) " + gone_sql).fetchone()[0]
            else:
                gone = pg.execute("DELETE " + gone_sql).rowcount
                # only new or moved pairs reach the upsert: ON CONFLICT DO UPDATE locks every
                # conflicting row before its WHERE skips it, and each lock is a WAL record that
                # dirties the page (12-16: 10.3 GB of Heap LOCK in 8 h, the whole 1.3 GB table
                # imaged after each checkpoint, all of it shipped to the standby off AWS)
                made = pg.execute(
                    f"INSERT INTO {s}.{TABLE} AS t SELECT st.* FROM rc_stage st WHERE NOT EXISTS "
                    f"(SELECT 1 FROM {s}.{TABLE} k WHERE k.record_id = st.record_id AND "
                    "k.comm_view = st.comm_view AND k.comm_handle = st.comm_handle AND "
                    "(k.at, k.via) IS NOT DISTINCT FROM (st.at, st.via)) ON CONFLICT (record_id, "
                    "comm_view, comm_handle) DO UPDATE SET at = EXCLUDED.at, via = EXCLUDED.via "
                    "WHERE (t.at, t.via) IS DISTINCT FROM (EXCLUDED.at, EXCLUDED.via) RETURNING "
                    "(xmax = 0)").fetchall()
                inserted = sum(1 for x in made if x[0])
                updated = len(made) - inserted
            report = {"rows": per_view, "inserted": int(inserted), "updated": int(updated),
                      "deleted": int(gone), "unmatched": [list(x) for x in lost],
                      "seconds": round(time.monotonic() - started, 1),
                      **({"dry_run": True} if dry_run else {})}
            if not dry_run:   # what it was built from (``follow``)
                pg.execute(
                    f"INSERT INTO {s}.state (view, built_at, rows, seconds, notes) VALUES (%s, "
                    "%s, %s, %s, %s) ON CONFLICT (view) DO UPDATE SET built_at = "
                    "EXCLUDED.built_at, rows = EXCLUDED.rows, seconds = EXCLUDED.seconds, "
                    "notes = EXCLUDED.notes",
                    (STATE, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     sum(per_view.values()), report["seconds"],
                     json.dumps({"from": _stamps(pg, s)})))
        return report


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.pg.record_comms")
    ap.add_argument("command", choices=("build", "undo"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--schema")
    ap.add_argument("--dsn")
    args = ap.parse_args(argv)
    from operating.pg import config
    dsn = args.dsn or config.dsn()
    print(json.dumps(undo(dsn, args.schema) if args.command == "undo"
                     else build(dsn, args.schema, dry_run=args.dry_run)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
