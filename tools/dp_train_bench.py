#!/usr/bin/env python3
"""The data-protection train's write-path costs and its text rollback, rehearsed on a Spark copy
(never the box, never a served database). Prints counts and timings only, never a value::

    python3 tools/dp_train_bench.py trigger-cost --dsn <copy> [--rows 20000] [--rounds 5]
    python3 tools/dp_train_bench.py rollback --dsn <copy> [--workers 4]

``trigger-cost``: the rows a delta writes per second into each table the train gives a trigger,
with the trigger and without it, interleaved per round in rotating order, every statement in a
transaction that is rolled back (the copy keeps nothing): ``text_fields`` / ``text_chunks`` /
``chunk_words`` / ``comm_text`` (the unit row triggers), ``objects`` (the statement triggers that
move text units), ``value_cells`` inserts and deletes (the sealed cells log; its column added in
the same transaction where the copy lacks it). Rows are copies of the table's own rows under
new keys (as a delta copies a layer's rows).

``rollback``: ``biz.comm_text`` rebuilt (``text_units.rebuild``), then rolled back while a
writer inserts rows under the comm_text writers' lock again and again (every row written is
there after, none twice), then rebuilt and rolled back with no write (the kept table back),
then rebuilt once more (the copy left as it was: with its unit).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics
import sys
import threading
import time
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# (table, key column, how a copy's key is made from :off, triggers the arm turns off)
TABLES = (
    ("ontology.text_fields", "field_id", "field_id + %(off)s", ("text_unit",)),
    ("ontology.text_chunks", "chunk_id", "chunk_id + %(off)s", ("text_unit",)),
    ("ontology.chunk_words", "chunk_id", "chunk_id + %(off)s", ("text_unit",)),
    ("biz.comm_text", "handle", "handle || '#r' || %(off)s", ("comm_text_unit",)),
    ("ontology.objects", "object_id", "object_id || '#r' || %(off)s",
     ("text_units_new",)),
)


def _connect(dsn: str) -> Any:
    import psycopg
    return psycopg.connect(dsn, autocommit=True)


def _cols(c: Any, table: str) -> list[str]:
    schema, name = table.split(".")
    return [r[0] for r in c.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND "
        "table_name = %s ORDER BY ordinal_position", (schema, name))]


def _insert_rate(c: Any, table: str, key: str, make: str, rows: int, off: int,
                 disable: Sequence[str]) -> float:
    import psycopg
    cols = _cols(c, table)
    sel = ", ".join(make if col == key else f'"{col}"' for col in cols)
    with c.transaction() as tx:
        for t in disable:
            c.execute(f"ALTER TABLE {table} DISABLE TRIGGER {t}")
        c.execute(f"CREATE TEMP TABLE src ON COMMIT DROP AS SELECT * FROM {table} LIMIT %s",
                  (rows,))
        t0 = time.perf_counter()
        c.execute(f"INSERT INTO {table} SELECT {sel} FROM src", {"off": off})
        took = time.perf_counter() - t0
        raise psycopg.Rollback(tx)   # the copy keeps nothing
    return rows / took


def _cells_rates(c: Any, rows: int, logged: bool) -> tuple[float, float]:
    """(insert rows/s, delete rows/s) of value_cells with or without the sealed cells log."""
    import psycopg
    from operating.pg import write_stamp
    with c.transaction() as tx:
        from operating.crypto import cells   # the sealing target column (one definition)
        c.execute(f"ALTER TABLE {cells.TABLE} ADD COLUMN IF NOT EXISTS {cells.TARGET} bytea")
        if logged:
            for sql in write_stamp.cells_log_sql():
                c.execute(sql)
        cols = _cols(c, "ontology.value_cells")
        sel = ", ".join("src + %(off)s" if col == "src" else f'"{col}"' for col in cols)
        c.execute("CREATE TEMP TABLE src ON COMMIT DROP AS SELECT * FROM ontology.value_cells "
                  "LIMIT %s", (rows,))
        top = c.execute("SELECT max(src) FROM ontology.value_cells").fetchone()[0]
        # a sealed share as the store's (148,564 of 5.07M cells: about 3%)
        t0 = time.perf_counter()
        c.execute(f"INSERT INTO ontology.value_cells SELECT {sel} FROM src", {"off": top})
        ins = time.perf_counter() - t0
        c.execute("UPDATE ontology.value_cells SET value_enc = '\\x00'::bytea WHERE src > %s "
                  "AND src %% 33 = 0", (top,))
        t0 = time.perf_counter()
        c.execute("DELETE FROM ontology.value_cells WHERE src > %s", (top,))
        dele = time.perf_counter() - t0
        raise psycopg.Rollback(tx)
    return rows / ins, rows / dele


def trigger_cost(dsn: str, rows: int, rounds: int, install: bool = False) -> dict[str, Any]:
    """``install``: this tree's unit functions and triggers made on the copy first (the copy
    keeps those of the code that rebuilt it)."""
    out: dict[str, Any] = {"rows": rows, "rounds": rounds}
    with _connect(dsn) as c:
        c.execute("SET statement_timeout = 0")
        if install:
            from operating.pg import text_units
            for sql in text_units.triggers_sql(text_units.present(c)):
                c.execute(sql)
            out["installed"] = sorted(text_units.present(c))
        for table, key, make, triggers in TABLES:
            have = {r[0] for r in c.execute(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = %s::regclass AND NOT "
                "tgisinternal", (table,))}
            missing = [t for t in triggers if t not in have]
            if missing:
                out[table] = {"skipped": f"no trigger {missing} on this copy"}
                continue
            arms: dict[str, list[float]] = {"with": [], "without": []}
            for r in range(rounds):
                for arm in (("with", "without") if r % 2 == 0 else ("without", "with")):
                    rate = _insert_rate(c, table, key, make, rows, 10 ** 12 + r,
                                        () if arm == "with" else triggers)
                    arms[arm].append(rate)
            w, wo = statistics.median(arms["with"]), statistics.median(arms["without"])
            out[table] = {"rows_per_s_with": round(w), "rows_per_s_without": round(wo),
                          "cost_pct": round(100 * (wo - w) / wo, 1)}
            print(json.dumps({table: out[table]}), flush=True)
        cells: dict[str, list[tuple[float, float]]] = {"with": [], "without": []}
        for r in range(rounds):
            for arm in (("with", "without") if r % 2 == 0 else ("without", "with")):
                cells[arm].append(_cells_rates(c, rows, arm == "with"))
        med = {a: (statistics.median(x[0] for x in v), statistics.median(x[1] for x in v))
               for a, v in cells.items()}
        out["ontology.value_cells (cells log)"] = {
            "insert_rows_per_s_with": round(med["with"][0]),
            "insert_rows_per_s_without": round(med["without"][0]),
            "delete_rows_per_s_with": round(med["with"][1]),
            "delete_rows_per_s_without": round(med["without"][1])}
        print(json.dumps({"value_cells": out["ontology.value_cells (cells log)"]}), flush=True)
    return out


def rollback(dsn: str, workers: int) -> dict[str, Any]:
    from operating.pg import text_units as tu
    out: dict[str, Any] = {}
    quiet = lambda *a, **k: None   # noqa: E731
    with _connect(dsn) as c:
        before = c.execute("SELECT count(*) FROM biz.comm_text").fetchone()[0]
        if tu.has_unit(c, tu.COMM_TEXT):
            t0 = time.perf_counter()
            out["rollback_before"] = tu.rollback(dsn, tu.COMM_TEXT)
            out["rollback_before_s"] = round(time.perf_counter() - t0, 2)
            c.execute(f"DROP TABLE IF EXISTS {tu.COMM_TEXT}{tu.OLD}")
        t0 = time.perf_counter()
        tu.rebuild(dsn, tu.COMM_TEXT, workers=workers, log=quiet)
        out["rebuild_s"] = round(time.perf_counter() - t0, 1)
        # 1. writes while it rolls back
        written: list[str] = []
        stop = threading.Event()
        errors: list[str] = []

        def writer() -> None:
            w = _connect(dsn)
            try:
                n = 0
                while not stop.is_set() or n < 3:
                    with w.transaction():
                        w.execute(f"SELECT pg_advisory_xact_lock({tu.COMM_TEXT_LOCK})")
                        h = w.execute(
                            "INSERT INTO biz.comm_text SELECT handle || '#rehearsal' || %s, "
                            "view, at, field_id, tsv, part, whole FROM biz.comm_text WHERE "
                            "handle NOT LIKE '%%#rehearsal%%' LIMIT 1 RETURNING handle",
                            (n,)).fetchone()[0]
                    written.append(h)
                    n += 1
            except Exception as exc:  # noqa: BLE001 - reported, never silent
                errors.append(f"{type(exc).__name__}: {exc}"[:200])
            finally:
                w.close()
        th = threading.Thread(target=writer)
        th.start()
        while len(written) < 3 and th.is_alive():
            th.join(0.05)
        t0 = time.perf_counter()
        got = tu.rollback(dsn, tu.COMM_TEXT)
        out["rollback_with_writes_s"] = round(time.perf_counter() - t0, 2)
        stop.set()
        th.join()
        have = {r[0] for r in c.execute(
            "SELECT handle FROM biz.comm_text WHERE handle LIKE '%#rehearsal%'")}
        out["rollback_with_writes"] = {
            "mode": got["mode"], "written": len(written),
            "present": len(have & set(written)), "extra": len(have - set(written)),
            "unit_column": tu.has_unit(c, tu.COMM_TEXT), "writer_errors": errors}
        c.execute("DELETE FROM biz.comm_text WHERE handle LIKE '%#rehearsal%'")
        tu.finish(dsn, tu.COMM_TEXT)
        # 2. no write since the swap: the kept table back
        tu.rebuild(dsn, tu.COMM_TEXT, workers=workers, log=quiet)
        t0 = time.perf_counter()
        got = tu.rollback(dsn, tu.COMM_TEXT)
        out["rollback_no_writes"] = {"mode": got["mode"], "s": round(time.perf_counter() - t0, 2),
                                     "unit_column": tu.has_unit(c, tu.COMM_TEXT)}
        # 3. as it was: rebuilt with its unit (old kept table dropped)
        tu.rebuild(dsn, tu.COMM_TEXT, workers=workers, log=quiet)
        tu.finish(dsn, tu.COMM_TEXT)
        out["rows_before_after"] = [before, c.execute("SELECT count(*) FROM biz.comm_text"
                                                      ).fetchone()[0]]
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("trigger-cost")
    t.add_argument("--dsn", required=True)
    t.add_argument("--rows", type=int, default=20000)
    t.add_argument("--rounds", type=int, default=5)
    t.add_argument("--install", action="store_true",
                   help="make this tree's unit triggers on the copy first (a copy only)")
    r = sub.add_parser("rollback")
    r.add_argument("--dsn", required=True)
    r.add_argument("--workers", type=int, default=4)
    a = ap.parse_args(argv)
    got = (trigger_cost(a.dsn, a.rows, a.rounds, a.install) if a.cmd == "trigger-cost"
           else rollback(a.dsn, a.workers))
    print(json.dumps(got, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
