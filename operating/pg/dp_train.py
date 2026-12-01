"""The data-protection train's in-database steps on the served database (runbook:
docs/data-protection-train.md). The comms tables themselves are built on a Spark copy and
shipped (``deploy/spark/train``); what is done here is small or in place:

    python3 -m operating.pg.dp_train plan                 read only: what each step would do
    python3 -m operating.pg.dp_train status               which steps are in
    python3 -m operating.pg.dp_train stamp-search         search.chunks write stamp + delete log
    python3 -m operating.pg.dp_train unstamp-search       its rollback

``stamp-search``: ``search.chunks`` gets ``written_xid`` (metadata only: no default, no rewrite;
a row written before it has none and was seen by any index built after it) and its trigger,
and the delete log ``search.chunks_gone`` (``write_stamp.gone_sql``), its partial stamp index
(concurrently), and ``value_cells``' log of sealed cells written or deleted
(``write_stamp.cells_log_sql``): the sealed search follower reads by them. Each statement in its own
short transaction under a lock timeout (``sql_views.short``: a reader waits at most that long).
The text tables' unit column is ``operating.pg.text_units``. Exit 1 on a failure.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from typing import Any, Sequence

from operating.pg import text_units, write_stamp

COMMS_VIEWS = ("emails", "attachments", "teams_messages", "sharepoint_files", "meetings",
               "meeting_transcripts")


def status(read: Any) -> dict[str, Any]:
    from operating.pg import business_views as bv
    out: dict[str, Any] = {
        "search_stamp": write_stamp.stamped(read, write_stamp.SEARCH_CHUNKS),
        "search_gone_log": read.execute("SELECT to_regclass(%s) IS NOT NULL",
                                        (write_stamp.GONE,)).fetchone()[0],
        "cells_log": read.execute("SELECT to_regclass(%s) IS NOT NULL",
                                       (write_stamp.CELLS_LOG,)).fetchone()[0],
        "comms_stamp": {v: write_stamp.stamped(read, f"{bv.SCHEMA}.{v}") for v in COMMS_VIEWS
                        if read.execute("SELECT to_regclass(%s)", (f"{bv.SCHEMA}.{v}",)
                                        ).fetchone()[0] is not None},
        "text_units": text_units.status(read)}
    return out


def plan(read: Any) -> dict[str, Any]:
    """Read only: the prints the deployed code would build against those the comms tables
    were built by, the sizes and disk each step needs, the standby lag and the switches."""
    from operating.pg import business_views as bv, business_views_code as code
    prints = {}
    for v in COMMS_VIEWS:
        row = read.execute("SELECT notes->>'code' FROM biz.state WHERE view = %s",
                           (v,)).fetchone()
        prints[v] = {"built": row[0] if row else None, "code": code.fingerprint(bv.VIEWS[v])}
    sizes = {t: read.execute("SELECT pg_total_relation_size(to_regclass(%s))", (t,)
                             ).fetchone()[0] for t in (*text_units.TABLES,
                                                        write_stamp.SEARCH_CHUNKS,
                                                        *(f"biz.{v}" for v in COMMS_VIEWS))}
    lag = read.execute("SELECT coalesce(max(pg_wal_lsn_diff(pg_current_wal_lsn(), "
                       "replay_lsn)), 0) FROM pg_stat_replication").fetchone()[0]
    disk = {p: round(shutil.disk_usage(p).free / 1024 ** 3, 1) for p in ("/data", "/data2")
            if os.path.isdir(p)}
    switches = {k: os.environ.get(k, "") for k in (
        "PLX_COMMS_CRYPTO", "PLX_AUDIENCE_TOKENS", "PLX_CELLS_CRYPTO", "PLX_SEALED_SEARCH")}
    return {"prints": prints, "bytes": sizes, "standby_lag_bytes": int(lag),
            "disk_free_gb": disk, "switches": switches, "status": status(read)}


def stamp_search(write: Any) -> dict[str, Any]:
    """``search.chunks``' stamp, its delete log and its partial stamp index (concurrently: the
    table is 100 GB and keeps being written), and ``value_cells``' log of sealed cells
    written or deleted (only where the cells sealing column exists; said otherwise): what
    the sealed search's follower reads its delta segments by."""
    from operating.pg.sql_views import short
    done = []
    for sql in (*write_stamp.write_stamp_sql(write_stamp.SEARCH_CHUNKS), *write_stamp.gone_sql()):
        short(write, lambda w, sql=sql: w.execute(sql), sql)
        done.append(sql.split(" (")[0])
    # no lock-timeout wrapper: CONCURRENTLY waits for running writers, never blocks them
    write.execute(write_stamp.stamp_index_sql(write_stamp.SEARCH_CHUNKS, partial=True,
                                              concurrently=True))
    done.append(f"index {write_stamp.stamp_index_name(write_stamp.SEARCH_CHUNKS)}")
    cells = bool(write.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = 'ontology' AND "
        "table_name = 'value_cells' AND column_name = 'value_enc'").fetchone())
    if cells:
        for sql in write_stamp.cells_log_sql():
            short(write, lambda w, sql=sql: w.execute(sql), sql)
            done.append(sql.split(" (")[0])
    return {"done": done, "stamped": write_stamp.stamped(write, write_stamp.SEARCH_CHUNKS),
            "cells_log": cells or "skipped: ontology.value_cells has no value_enc column"}


def unstamp_search(write: Any) -> dict[str, Any]:
    from operating.pg.sql_views import short
    write.execute(f"DROP INDEX CONCURRENTLY IF EXISTS "
                  f"search.{write_stamp.stamp_index_name(write_stamp.SEARCH_CHUNKS)}")
    for sql in (*write_stamp.undo_cells_log_sql(), *write_stamp.undo_gone_sql(),
                *write_stamp.undo_sql(write_stamp.SEARCH_CHUNKS)):
        short(write, lambda w, sql=sql: w.execute(sql), sql)
    return {"stamped": write_stamp.stamped(write, write_stamp.SEARCH_CHUNKS)}


def main(argv: Sequence[str] | None = None) -> int:
    import psycopg
    ap = argparse.ArgumentParser(prog="operating.pg.dp_train")
    ap.add_argument("command", choices=("plan", "status", "stamp-search", "unstamp-search"))
    ap.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "dbname=plx"))
    a = ap.parse_args(argv)
    try:
        with psycopg.connect(a.dsn, autocommit=True) as c:
            fn = {"plan": plan, "status": status, "stamp-search": stamp_search,
                  "unstamp-search": unstamp_search}[a.command]
            print(json.dumps(fn(c), indent=1, default=str))
        return 0
    except Exception as exc:  # noqa: BLE001 - one line, exit 1, never a silent skip
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
