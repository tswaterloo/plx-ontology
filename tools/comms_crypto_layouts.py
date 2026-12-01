#!/usr/bin/env python3
"""Sealed message text in its side layout, measured against today on a Spark copy (never a live
database; it writes only its own schemas, dropped at the end). The same rows in two arms:

* ``off``: today. Rows as stored, today's guarded view, and today's production indexes
  (``operating.pg.comms_indexes``: trigram on subject, file names and paths; btrees).
* ``cand``: the comms columns NULL in the scanned table and their sealed values in a side table
  (primary key and a hash index on handle); the guarded view's door over the narrow table, and
  over it a view that LEFT JOINs the side table and opens the text with the door row's handle
  as the row key (so a text condition is applied after the door and the statement's other
  conditions, never to every side row). A statement that names no text column never reads the
  side table (the planner removes the join). The narrow table keeps the degree of parallelism
  of its rows with their text (``parallel_workers``) and an expression index on
  plx_handle_id(handle). The plx_aead planner hook asks the candidate index about each text
  condition while planning (docs/sealed-candidates-api.md): only the candidates (and rows past
  its watermark) are fetched, opened and rechecked. An
  index already serving.

Reads: the real plx.sql statements (``--queries``), the record page's comms section
(``served.comms_sql``), under the planner settings of the servers plx.sql reads
(``--planner``), arms interleaved ``--runs`` rounds. Output: JSON, per arm p50/p90, identical n
of m, and each differing answer checked against the rows as stored under other plans (a tie
pick or not); no row value.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import comms_crypto_compare as cc  # noqa: E402

ARMS = ("off", "cand")
# the standby's planner settings (deploy/spark/standby/postgresql.conf: where plx.sql reads);
# the copy's own differ (random_page_cost 4, a 4 GB cache, 8 workers a gather)
PLANNER = ("random_page_cost = 1.1; effective_cache_size = '40GB'; work_mem = '64MB'; "
           "max_parallel_workers_per_gather = 4; effective_io_concurrency = 200")


def degree(pages: int, min_pages: int, cap: int) -> int:
    """Postgres's parallel degree for a scan of ``pages`` (compute_parallel_worker)."""
    if pages < min_pages:
        return 0
    workers, threshold = 1, min_pages * 3
    while pages >= threshold:
        workers += 1
        threshold *= 3
    return min(workers, cap)


def side_layout(conn, so: Path, arm: str, table: str) -> None:
    """What the side layout needs beside its two tables: the expression index the candidate
    sets drive (plx_handle_id(handle)); a hash index on the side table's handle (a row's text
    is fetched by it: 1.1 us a lookup against 2.9 us through the primary key's btree, whose
    every step compares ~160-byte handles under the database collation; the key stays for
    uniqueness, which lets the planner drop the join when no text is named); and the degree
    of parallelism the table had with its text in it (the narrow table is smaller, so Postgres
    would give its scans fewer workers for the same rows: the sealed arm keeps today's degree,
    from the pages of both tables)."""
    conn.execute(f"CREATE INDEX ON cmp_{arm}.{table} (cmp_ext.plx_handle_id(handle))")
    conn.execute(f"CREATE INDEX ON cmp_{arm}.{table}_text USING hash (handle)")
    pages = cc.q(conn, f"SELECT (pg_relation_size('cmp_{arm}.{table}') + "
                       f"pg_relation_size('cmp_{arm}.{table}_text')) / "
                       "current_setting('block_size')::int")[0][0]
    min_pages = cc.q(conn, "SELECT setting::int FROM pg_settings WHERE name = "
                           "'min_parallel_table_scan_size'")[0][0]
    cap = cc.q(conn, "SELECT current_setting('max_parallel_workers_per_gather')::int")[0][0]
    conn.execute(f"ALTER TABLE cmp_{arm}.{table} SET (parallel_workers = "
                 f"{degree(int(pages), min_pages, cap)})")


def setup(conn, so: Path, keys) -> dict:
    from operating.crypto import comms, comms_setup
    from operating.pg import comms_indexes
    ext = (ROOT / "deploy/pg/plx_aead/plx_aead--1.0.sql").read_text()
    ext = "\n".join(line for line in ext.splitlines() if not line.startswith("\\echo"))
    conn.execute("CREATE SCHEMA cmp_ext")
    conn.execute("SET search_path = cmp_ext, public")
    conn.execute(ext.replace("MODULE_PATHNAME", str(so)))
    conn.execute(comms_setup.DDL)
    conn.commit()
    cc.key_session(conn)
    comms.attach(conn, cc.WRITER)
    rehearse = {comms.SWITCH: "on", comms.REHEARSAL_ENV: "1"}
    made = {}
    for arm in ARMS:
        conn.execute(f"CREATE SCHEMA cmp_{arm}; CREATE SCHEMA cmp_{arm}_v; "
                     f"CREATE SCHEMA cmp_{arm}_r")
    for table, (where, indexes) in cc.TABLES.items():
        cols = [r[0] for r in cc.q(conn, "SELECT column_name FROM information_schema.columns "
                                   "WHERE table_schema = 'biz' AND table_name = %s ORDER BY "
                                   "ordinal_position", (table,))]
        sealed = [c for c in cols if f"biz.{table}.{c}" in comms.BY_NAME]
        first = comms.column(f"biz.{table}", sealed[0])
        keys.prepare(cc.q(conn, f"SELECT DISTINCT {first.source.format(t='t')}, "
                                f"{first.period.format(t='t')} FROM biz.{table} t WHERE {where}"))
        conn.execute(f"CREATE TABLE cmp_off.{table} AS SELECT * FROM biz.{table} t WHERE {where}")
        narrow = ", ".join(f'NULL::text AS "{c}"' if c in sealed else f't."{c}"' for c in cols)
        sides = ", ".join(comms.sealed(f't."{c}"', f"biz.{table}", c, "t", rehearse)
                          + f' AS "{c}"' for c in sealed)
        prod = [(m, k) for m, k in comms_indexes.for_table(table)]
        for arm in ARMS[1:]:
            conn.execute(f"CREATE TABLE cmp_{arm}.{table} AS SELECT {narrow} FROM "
                         f"cmp_off.{table} t")
            conn.execute(f"CREATE TABLE cmp_{arm}.{table}_text AS SELECT t.handle, {sides} "
                         f"FROM cmp_off.{table} t")
            conn.execute(f"ALTER TABLE cmp_{arm}.{table}_text ADD PRIMARY KEY (handle)")
        for arm in ARMS:
            for ix in indexes:
                conn.execute(f"CREATE INDEX ON cmp_{arm}.{table} "
                             + (ix if ix.startswith("USING") else f"({ix})"))
            for method, key in prod:   # today's production indexes; text ones on today only
                if "gin_trgm_ops" in key and arm != "off":
                    continue
                conn.execute(f"CREATE INDEX ON cmp_{arm}.{table} USING {method} ({key})")
            if arm != "off":
                side_layout(conn, so, arm, table)
        names = [r[0] for r in cc.q(conn, "SELECT column_name FROM information_schema.columns "
                                    "WHERE table_schema = 'biz_sql' AND table_name = %s ORDER BY "
                                    "ordinal_position", (table,))
                 if r[0] not in ("handle", "systems", "copies", "withheld")]
        for arm in ARMS:
            stored = ", ".join(f't."{n}"' for n in names)
            door = (f"SELECT {stored}, t.handle, t.systems, t.copies, '{{}}'::text[] AS withheld "
                    f"FROM cmp_{arm}.{table} t WHERE true")
            if arm == "off":
                conn.execute(f"CREATE VIEW cmp_off_v.{table} WITH (security_barrier) AS {door}")
            else:
                fn = "plx_open_text"
                conn.execute(f"CREATE VIEW cmp_{arm}_r.{table} WITH (security_barrier) AS {door}")
                shown = ", ".join(f"{fn}(x.\"{n}\", 'biz.{table}', '{n}', r.handle) AS \"{n}\""
                                  if n in sealed else f'r."{n}"' for n in names)
                conn.execute(f"CREATE VIEW cmp_{arm}_v.{table} AS SELECT {shown}, r.handle, "
                             f"r.systems, r.copies, r.withheld FROM cmp_{arm}_r.{table} r LEFT "
                             f"JOIN cmp_{arm}.{table}_text x ON x.handle = r.handle")
            conn.execute(f"ANALYZE cmp_{arm}.{table}")
            if arm != "off":
                conn.execute(f"ANALYZE cmp_{arm}.{table}_text")
        made[table] = {"rows": cc.q(conn, f"SELECT count(*) FROM cmp_{ARMS[0]}.{table}")[0][0],
                       "sealed_columns": sealed,
                       "size_mb": {arm: round(cc.q(conn, f"SELECT pg_relation_size('cmp_{arm}."
                                                       f"{table}') / 1e6")[0][0], 1)
                                   for arm in ARMS}}
        conn.commit()
    for arm in ARMS:
        for v in ("record_comms", "customers", "suppliers"):
            conn.execute(f"CREATE VIEW cmp_{arm}_v.{v} AS SELECT * FROM biz.{v}")
    conn.commit()
    return made


def start_stub(code: str, dsn: str):
    """(Socket, process), once ready."""
    import subprocess
    from operating.tmp import mkdtemp
    sock = str(Path(mkdtemp(prefix="plx-cand-")) / "cand.sock")
    t = time.perf_counter()
    proc = subprocess.Popen([sys.executable, str(ROOT / "tools/sealed_candidates_stub.py"),
                             "--socket", sock, "--copy-dsn", dsn, "--their-code", code,
                             "--schema", "cmp_off", "--i-am-a-copy"],
                            stderr=subprocess.PIPE, text=True)
    for line in proc.stderr:
        if line.strip() == "ready":
            break
    else:
        raise SystemExit(f"the candidate index did not start (exit {proc.wait()})")
    import threading   # keep reading its stderr, so a full pipe never stalls it
    threading.Thread(target=lambda: [sys.stderr.write(x) for x in proc.stderr],
                     daemon=True).start()
    proc.built_s = round(time.perf_counter() - t, 1)
    return sock, proc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--i-am-a-copy", action="store_true", required=True)
    ap.add_argument("--so", type=Path, required=True)
    ap.add_argument("--queries", type=Path, required=True)
    ap.add_argument("--records", type=int, default=20)
    ap.add_argument("--sql-budget", type=float, default=3600.0)
    ap.add_argument("--runs", type=int, default=5, help="timed rounds per statement (arms "
                    "interleaved, the order turned each round)")
    ap.add_argument("--planner", default=PLANNER, help="planner settings of the servers plx.sql "
                    "reads (deploy/spark/standby/postgresql.conf), for both arms; '' keeps the "
                    "copy's own")
    ap.add_argument("--candidate-socket",
                    help="the sealed candidate index's socket (the search lane's process)")
    ap.add_argument("--their-code", help="a checkout of lane/search-enc-1130: its "
                    "CandidateIndex is built over the measured rows (cmp_off) and served by "
                    "tools/sealed_candidates_stub.py in its own process for the run")
    a = ap.parse_args()
    import psycopg
    from operating.crypto import comms_keys
    from operating.crypto.classes import DataClass
    from operating.crypto.keys import DekCache, KeyRing
    from operating.crypto.local import LOCAL_DEV_FLAG, LocalDevProvider
    from operating.tmp import mkdtemp
    os.environ[LOCAL_DEV_FLAG] = "1"
    cc.ARMS = ARMS
    keyfile = LocalDevProvider.create_key_file(Path(mkdtemp(prefix="plx-comms-lay-")) / "dev.json",
                                               ["comms-kek"])
    schemas = [f"cmp_{arm}{s}" for arm in ARMS for s in ("", "_v", "_r")] + [
        "cmp_ext", "crypto"]
    if not (a.candidate_socket or a.their_code):
        raise SystemExit("--candidate-socket or --their-code")
    report: dict = {}
    stub = None
    with psycopg.connect(a.dsn) as conn:
        name = cc.q(conn, "SELECT current_setting('data_directory')")[0][0]
        if "buildcopy" not in name and "copy" not in name:
            raise SystemExit(f"refusing: {name} does not look like a copy")
        store = comms_keys.PgCommsKeyStore(lambda: psycopg.connect(a.dsn))
        keys = comms_keys.CommsKeys(KeyRing(store, LocalDevProvider(keyfile),
                                            {DataClass.COMMS: "comms-kek"}, DekCache()),
                                    store, refresh=0)
        comms_keys.set_runtime(keys)
        try:
            t = time.perf_counter()
            report["tables"] = setup(conn, a.so, keys)
            report["setup_s"] = round(time.perf_counter() - t, 1)
            # only the cand arm's views open text, so only its statements are narrowed
            sock = a.candidate_socket
            if a.their_code:
                sock, stub = start_stub(a.their_code, a.dsn)
                report["index_build_s"] = stub.built_s
            conn.execute(f"SET plx_aead.candidate_socket = '{sock}'")
            # the reads hold a reader's key pack, not the database-open key (design review C1):
            # the owner's, every comms key of the copy (the most a reader holds)
            from operating.crypto import comms
            conn.execute("SELECT plx_crypto_clear()")
            conn.commit()
            t = time.perf_counter()
            pack = keys.reader_pack()
            built = time.perf_counter() - t
            t = time.perf_counter()
            cc.reader_session(conn, pack)
            report["reader_pack"] = {"keys": len(pack) // 73, "bytes": len(pack),
                                     "build_ms": round(built * 1e3, 1),
                                     "load_ms": round((time.perf_counter() - t) * 1e3, 2)}
            t = time.perf_counter()
            comms.attach_reader(conn, "owner", lambda: pack, cc.WRITER)
            report["reader_pack"]["again_ms"] = round((time.perf_counter() - t) * 1e3, 3)
            for setting in filter(None, (x.strip() for x in a.planner.split(";"))):
                conn.execute(f"SET {setting}")
            conn.commit()
            cc.RUNS = a.runs
            report["planner"] = a.planner
            report["pages"] = cc.compare_pages(conn, a.records)
            report["ask_sql"] = cc.compare_sql(conn, json.loads(a.queries.read_text()),
                                               a.sql_budget)
        finally:
            if stub is not None:
                stub.terminate()
                stub.wait()
            conn.rollback()
            conn.execute("DROP SCHEMA IF EXISTS " + ", ".join(schemas) + " CASCADE")
            conn.commit()
    print(json.dumps(report, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
