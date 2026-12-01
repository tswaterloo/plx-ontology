#!/usr/bin/env python3
"""Switch OFF vs ON on a Spark copy of the business database: the same reads over the same rows,
once stored as today (OFF) and once sealed (ON), must give identical outputs; their timings
are compared. Never run against a live database: it refuses a server that is not in recovery
and does not name itself a copy (``--i-am-a-copy``), and it writes only its own schemas
(``cmp_*``, ``crypto``), dropped at the end.

    python3 tools/comms_crypto_compare.py --dsn 'host=... port=... dbname=plx' --i-am-a-copy \\
        --so /path/plx_aead.so --queries /data/scratch/.../ask_sql_real.json --work DIR

Arms (each its own schema, the same rows):
* ``cmp_off``: rows as stored today; views made by the real view code with the switch off.
* ``cmp_on``: the same rows with every comms column sealed in the database (plx_seal_text,
  plx_seal under the row's audience scope and month: the builders' path); views made by the
  real view code with the switch on (``opened_layers``: the door's barrier view over the
  stored values, and over it the view that opens them).
Reads, each run in both arms on one connection holding the session key:
* Ask SQL: real model-written plx.sql statements (``--queries``: kept outside the repository,
  they quote real names) with the views first on the search path, as plx.sql runs them;
* page reads: the record page's comms section (``operator_api.served.comms_sql``, the real
  statement) for records with linked messages;
* Ask document reads: a document's text chunks read as the converted readers read them
  (``comms.body_col``), reassembled and inflated.
Output: one JSON object (counts, identical n of m, p50/p90 ms per arm, mismatches by index).
No row value is printed. Evidence label: Spark copy (s7d3d pi-fill-1123, 11-23 data).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import time
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TABLES = {   # table -> (sample WHERE over the copy's rows, indexes as the build makes them)
    "emails": ("received_at >= '2026-09-01'",
               ["handle", "received_at DESC", "received_date", "thread, mailbox",
                "USING gin (records)", "USING gin (customers)", "USING gin (suppliers)",
                "USING gin (domains)", "USING gin (addresses)"]),
    "teams_messages": ("true", ["handle", "created_at DESC", "created_date",
                                "USING gin (records)", "USING gin (customers)",
                                "USING gin (suppliers)"]),
    "sharepoint_files": ("true", ["handle", "modified_at DESC", "USING gin (records)"]),
    "meetings": ("true", ["handle", "start_at DESC", "USING gin (records)"]),
    "attachments": ("seen_at >= '2026-01-01'", ["handle", "seen_at DESC",
                                                "USING gin (records)"]),
}
ARMS = ("off", "on")


def q(conn, sql, args=None):
    return conn.execute(sql, args).fetchall()


def digest(rows) -> str:
    return hashlib.sha256(json.dumps(rows, default=str, sort_keys=True).encode()).hexdigest()


# the copy's setup seals as a writer does (the database-open key); reads hold a reader's pack
WRITER = {"PLX_COMMS_CRYPTO": "read", "PLX_COMMS_CRYPTO_REHEARSAL": "1", "PLX_COMMS_KEYS": "writer"}


def key_session(conn) -> None:
    """This copy's session as the primary's (a superuser on a copy, never the box): the
    extension's key host on, bind parameters unlogged (what plx_aead requires to load a key)."""
    conn.execute("SELECT plx_crypto_loaded()")
    conn.execute("SET plx_aead.key_host = on; SET log_parameter_max_length = 0; "
                 "SET log_parameter_max_length_on_error = 0")
    conn.commit()


def reader_session(conn, pack: bytes, reader: str = "owner") -> str:
    """Load ``reader``'s pack as the API's door does (``comms.attach_reader``) and open it for
    this session's statements (the door sets the tag per transaction)."""
    from operating.crypto import comms
    tag = comms.attach_reader(conn, reader, lambda: pack,
                              {"PLX_COMMS_CRYPTO": "read", "PLX_COMMS_CRYPTO_REHEARSAL": "1"})
    conn.execute("SELECT set_config(%s, %s, false)", (comms.READER_SETTING, tag))
    conn.commit()
    return tag


def setup(conn, so: Path, keys) -> dict:
    from operating.crypto import comms, comms_setup
    from operating.pg import business_comms as bc
    ext = (ROOT / "deploy/pg/plx_aead/plx_aead--1.0.sql").read_text()
    ext = "\n".join(line for line in ext.splitlines() if not line.startswith("\\echo"))
    conn.execute("CREATE SCHEMA cmp_ext")
    conn.execute("SET search_path = cmp_ext, public")
    conn.execute(ext.replace("MODULE_PATHNAME", str(so)))
    conn.execute(comms_setup.DDL)
    conn.commit()
    key_session(conn)
    comms.attach(conn, WRITER)
    made = {}
    rehearse = {comms.SWITCH: "on", comms.REHEARSAL_ENV: "1"}
    for arm in ARMS:
        conn.execute(f"CREATE SCHEMA cmp_{arm}; CREATE SCHEMA cmp_{arm}_v")
    for table, (where, indexes) in TABLES.items():
        cols = [r[0] for r in q(conn, "SELECT column_name FROM information_schema.columns WHERE "
                                "table_schema = 'biz' AND table_name = %s ORDER BY ordinal_position",
                                (table,))]
        sealed = [c for c in cols if f"biz.{table}.{c}" in comms.BY_NAME]
        first = comms.column(f"biz.{table}", sealed[0])
        pairs = q(conn, f"SELECT DISTINCT {first.source.format(t='t')}, "
                        f"{first.period.format(t='t')} FROM biz.{table} t WHERE {where}")
        keys.prepare(pairs)
        conn.execute(f"CREATE TABLE cmp_off.{table} AS SELECT * FROM biz.{table} t WHERE {where}")
        sel = ", ".join(comms.sealed(f't."{c}"', f"biz.{table}", c, "t", rehearse) + f' AS "{c}"'
                        if c in sealed else f't."{c}"' for c in cols)
        conn.execute(f"CREATE TABLE cmp_on.{table} AS SELECT {sel} FROM cmp_off.{table} t")
        for arm in ARMS:
            for ix in indexes:
                conn.execute(f"CREATE INDEX ON cmp_{arm}.{table} "
                             + (ix if ix.startswith("USING") else f"({ix})"))
            conn.execute(f"ANALYZE cmp_{arm}.{table}")
            # the guarded view as the build makes it (``business_comms.opened_layers``); its
            # door is the owner's (every row): the same in both arms
            env = {comms.SWITCH: "off"} if arm == "off" else \
                {comms.SWITCH: "read", comms.REHEARSAL_ENV: "1"}
            names = [r[0] for r in q(conn, "SELECT column_name FROM information_schema."
                                     "columns WHERE table_schema = 'biz_sql' AND table_name "
                                     "= %s ORDER BY ordinal_position", (table,))
                     if r[0] not in ("handle", "systems", "copies", "withheld")]
            from unittest import mock
            with mock.patch.dict(os.environ, env):
                conn.execute(bc.opened_layers(table, f"cmp_{arm}_v", names,
                                              "t.handle, t.systems, t.copies, '{}'::text[] AS "
                                              f"withheld FROM cmp_{arm}.{table} t WHERE true"))
        n_on = q(conn, f"SELECT count(*), count(*) FILTER (WHERE {sealed[0]} LIKE "
                       f"'{comms.TEXT_MARK}%%') FROM cmp_on.{table}")[0]
        made[table] = {"rows": n_on[0], "sealed_rows": n_on[1], "sealed_columns": sealed}
        conn.commit()
    for arm in ARMS:
        conn.execute(f"CREATE VIEW cmp_{arm}_v.record_comms AS SELECT * FROM biz.record_comms")
        conn.execute(f"CREATE VIEW cmp_{arm}_v.customers AS SELECT * FROM biz.customers")
        conn.execute(f"CREATE VIEW cmp_{arm}_v.suppliers AS SELECT * FROM biz.suppliers")
    conn.commit()
    return made


def chunks_setup(conn, keys, n_docs: int) -> list[int]:
    from operating.crypto import comms
    fields = [r[0] for r in q(conn, """
        SELECT fd.field_id FROM ontology.text_fields fd JOIN ontology.objects o
          ON o.object_id = fd.object_id
        WHERE o.object_type IN ('Email', 'TeamsChatMessage', 'TeamsChannelMessage',
                                'SharePointFile', 'EmailAttachment') AND fd.markings = '[]'
        ORDER BY hashtext(fd.field_id::text) LIMIT %s""", (n_docs,))]
    conn.execute("CREATE TABLE cmp_off.text_chunks AS SELECT c.*, coalesce(o.audience_key, '') "
                 "AS aud FROM ontology.text_chunks c JOIN ontology.text_fields fd ON fd.field_id "
                 "= c.field_id JOIN ontology.objects o ON o.object_id = fd.object_id WHERE "
                 "c.field_id = ANY(%s)", (fields,))
    period = comms.current_month()
    keys.prepare([(r[0], period) for r in q(conn, "SELECT DISTINCT aud FROM cmp_off.text_chunks")])
    conn.execute("CREATE TABLE cmp_on.text_chunks AS SELECT chunk_id, field_id, start, "
                 "plx_seal(body, 'ontology.text_chunks', 'body', chunk_id::text, "
                 f"crypto.comms_scope(aud), '{period}') AS body FROM cmp_off.text_chunks")
    conn.execute("ALTER TABLE cmp_off.text_chunks DROP COLUMN aud")
    for arm in ARMS:
        conn.execute(f"CREATE INDEX ON cmp_{arm}.text_chunks (field_id, start)")
        conn.execute(f"ANALYZE cmp_{arm}.text_chunks")
    conn.commit()
    return fields


def timed(conn, sql, args=None, runs=3):
    conn.execute(sql, args).fetchall()           # warm
    times, rows = [], None
    for _ in range(runs):
        t = time.perf_counter()
        rows = conn.execute(sql, args).fetchall()
        times.append((time.perf_counter() - t) * 1e3)
    return rows, statistics.median(times)


RUNS = 3   # timed runs per arm (--runs)


def interleaved(conn, runs_by_arm: dict, runs: int = 0) -> dict:
    """{arm: (rows, median ms)}: each arm run once to warm, then ``runs`` rounds that run
    every arm once, the order turned each round (a burst of other load on the host then falls
    on every arm alike, not on whichever ran second). A run that raises gives its exception."""
    import psycopg
    runs = runs or RUNS
    out, times, arms = {}, {}, list(runs_by_arm)
    for arm in arms:
        try:
            out[arm] = runs_by_arm[arm]()
            times[arm] = []
        except psycopg.Error as exc:
            conn.rollback()
            out[arm] = exc
    for r in range(runs):
        for arm in (arms if r % 2 == 0 else arms[::-1]):
            if isinstance(out[arm], Exception):
                continue
            t = time.perf_counter()
            try:
                out[arm] = runs_by_arm[arm]()
            except psycopg.Error as exc:
                conn.rollback()
                out[arm] = exc
                continue
            times[arm].append((time.perf_counter() - t) * 1e3)
    return {arm: out[arm] if isinstance(out[arm], Exception)
            else (out[arm], statistics.median(times[arm])) for arm in arms}


def pct(values, p):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))], 2) \
        if values else None


def summary(times: dict) -> dict:
    out = {}
    for arm in ARMS:
        out[arm] = {"p50_ms": pct(times[arm], 50), "p90_ms": pct(times[arm], 90),
                    "sum_ms": round(sum(times[arm]), 1)}
    for arm in ARMS[1:]:
        if times[ARMS[0]] and times[arm]:
            for p in (50, 90):
                out[f"{arm}_vs_{ARMS[0]}_p{p}"] = round(
                    pct(times[arm], p) / max(pct(times[ARMS[0]], p), 1e-6), 3)
    return out


PLAN_KNOBS = ("enable_seqscan", "enable_indexscan", "enable_bitmapscan", "enable_hashagg",
              "enable_nestloop", "enable_hashjoin", "enable_mergejoin", "enable_sort",
              "enable_incremental_sort", "enable_memoize", "enable_gathermerge")


def plain_gives(conn, sql, rows) -> bool:
    """Do the rows as stored give ``rows`` (as a multiset) under some plan: the default, one
    or two planner methods off, parallel or not?"""
    import itertools
    want = sorted(map(repr, rows))
    variants = [()] + [(k,) for k in PLAN_KNOBS] + list(itertools.combinations(PLAN_KNOBS[:3], 2))
    for workers in (None, 0):
        for v in variants:
            conn.execute("SET search_path = cmp_off_v, biz, cmp_ext, public")
            for k in v:
                conn.execute(f"SET {k} = off")
            if workers is not None:
                conn.execute(f"SET max_parallel_workers_per_gather = {workers}")
            got = sorted(map(repr, conn.execute(sql).fetchall()))
            conn.rollback()
            if got == want:
                return True
    return False


def compare_sql(conn, queries, budget_s: float) -> dict:
    import psycopg
    times = {a: [] for a in ARMS}
    same, same_set, differ, skipped, n, per = 0, [], [], {}, 0, []
    start = time.monotonic()
    for i, sql in enumerate(queries):
        if time.monotonic() - start > budget_s:
            skipped["budget"] = skipped.get("budget", 0) + len(queries) - i
            break
        def run(arm, sql=sql):
            conn.execute(f"SET search_path = cmp_{arm}_v, biz, cmp_ext, public")
            conn.execute("SET statement_timeout = '120s'")
            return conn.execute(sql).fetchall()
        got = interleaved(conn, {arm: (lambda arm=arm: run(arm)) for arm in ARMS})
        base = ARMS[0]
        if isinstance(got[base], Exception):   # the copy's schema (11-23) lacks what it names
            kind = type(got[base]).__name__
            skipped[kind] = skipped.get(kind, 0) + 1
            continue
        n += 1
        failed = [arm for arm in ARMS[1:] if isinstance(got[arm], Exception)]
        if failed:   # runs as stored, fails sealed: a difference
            differ.append([i, [type(got[arm]).__name__ for arm in failed]])
            continue
        a = got[base][0]
        others = [got[arm][0] for arm in ARMS[1:]]
        if all(b == a for b in others):
            same += 1
        elif all(sorted(map(repr, b)) == sorted(map(repr, a)) for b in others):
            same_set.append(i)      # the same rows; their order differs where it is not total
        else:
            b = next(b for b in others if sorted(map(repr, b)) != sorted(map(repr, a)))
            # rows differ: is the other arm's answer one the rows as stored also give under
            # another plan (a statement whose ORDER BY ... LIMIT or DISTINCT ON picks among
            # tied rows)? Then it is a tie pick, not a wrong answer.
            differ.append([i, len(a), len(b), "tie_pick" if plain_gives(conn, sql, b)
                           else "rows_differ"])
        for arm in ARMS:
            times[arm].append(got[arm][1])
        per.append([i, *(round(got[arm][1], 2) for arm in ARMS)])
    return {"statements": len(queries), "ran": n, "identical": same, "per": per,
            "same_rows_other_order": same_set, "differ": differ,
            "not_run": skipped, **summary(times)}


def compare_pages(conn, n_records: int, today_served: Path | None = None) -> dict:
    """``today``: the page statement as deployed before this change (``--today-served``, that
    commit's served.py) over the rows as stored: the baseline timing compared against."""
    from operator_api import served
    today = None
    if today_served is not None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("operator_api.served_today", today_served)
        today = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(today)
    recs = [r[0] for r in q(conn, """
        SELECT rc.record_id FROM biz.record_comms rc JOIN cmp_off.emails e
          ON e.handle = rc.comm_handle AND rc.comm_view = 'emails'
        GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT %s""", (n_records,))]
    times = {a: [] for a in ARMS}
    same, differ, today_same = 0, [], 0
    args = {"view": None, "after_at": None, "after_h": None, "lost": "[]", "off": "{}",
            "failed": "{}"}

    def page(arm, rec):
        conn.execute(f"SET search_path = cmp_{arm}_v, biz, cmp_ext, public")
        return conn.execute(served.comms_sql(f"cmp_{arm}_v", ["emails", "teams_messages",
                                                            "attachments"]),
                            {"key": rec, **args}).fetchall()
    for rec in recs:
        out = {}
        got = interleaved(conn, {arm: (lambda arm=arm: page(arm, rec)) for arm in ARMS})
        for arm in ARMS:
            if isinstance(got[arm], Exception):
                raise got[arm]
            out[arm] = got[arm][0][0][0]
            times[arm].append(got[arm][1])
        if today is not None:
            conn.execute("SET search_path = cmp_off_v, biz, cmp_ext, public")
            rows, ms = timed(conn, today.comms_sql("cmp_off_v", ["emails", "teams_messages",
                                                               "attachments"]),
                             {"key": rec, "view": None, "after_at": None, "after_h": None,
                              "lost": "[]", "off": "{}", "failed": "{}"})
            times.setdefault("today", []).append(ms)
            today_same += rows[0][0] == out[ARMS[0]]
        if all(out[arm] == out[ARMS[0]] for arm in ARMS[1:]):
            same += 1
        else:
            differ.append(recs.index(rec))
    got = {"records": len(recs), "identical": same, "differ": differ, **summary(times)}
    if today is not None:
        got["today"] = {"p50_ms": pct(times["today"], 50), "p90_ms": pct(times["today"], 90),
                        "same_as_today": today_same}
    return got


def micro(conn) -> dict:
    """Serial cost of opening: every subject and said of the sample, opened vs as stored."""
    conn.execute("SET search_path = cmp_ext, public; SET max_parallel_workers_per_gather = 0")
    n = q(conn, "SELECT count(*) FROM cmp_on.emails")[0][0]
    _, plain = timed(conn, "SELECT count(subject), count(said) FROM cmp_off.emails")
    _, opened = timed(conn, "SELECT count(plx_open_text(subject, 'biz.emails', 'subject', handle)), "
                            "count(plx_open_text(said, 'biz.emails', 'said', handle)) FROM cmp_on.emails")
    conn.execute("RESET max_parallel_workers_per_gather")
    return {"rows": n, "values": 2 * n, "plain_ms": round(plain, 1), "opened_ms": round(opened, 1),
            "us_per_open": round((opened - plain) * 1e3 / max(2 * n, 1), 2)}


def compare_docs(conn, fields) -> dict:
    from operating.crypto import comms
    times = {a: [] for a in ARMS}
    same, differ, chars = 0, [], 0
    env = {comms.SWITCH: "read", comms.REHEARSAL_ENV: "1"}
    for f in fields:
        text = {}
        for arm in ARMS:
            body = comms.body_col("k.body", "k.chunk_id", environ=env) if arm == "on" else "k.body"
            sql = f"SELECT k.start, {body} FROM cmp_{arm}.text_chunks k WHERE k.field_id = %s ORDER BY k.start"
            t = time.perf_counter()
            rows = conn.execute(sql, (f,)).fetchall()
            out = ""
            for start, b in rows:
                out = out[:start] + zlib.decompress(bytes(b)).decode("utf-8", "replace")
            times[arm].append((time.perf_counter() - t) * 1e3)
            text[arm] = out
        chars += len(text["off"])
        if text["off"] == text["on"]:
            same += 1
        else:
            differ.append(fields.index(f))
    return {"documents": len(fields), "identical": same, "differ": differ, "chars": chars,
            **summary(times)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--i-am-a-copy", action="store_true", required=True)
    ap.add_argument("--so", type=Path, required=True)
    ap.add_argument("--queries", type=Path, required=True)
    ap.add_argument("--records", type=int, default=20)
    ap.add_argument("--docs", type=int, default=500)
    ap.add_argument("--sql-budget", type=float, default=1800.0)
    ap.add_argument("--keep", action="store_true", help="leave the cmp_* schemas (debugging)")
    ap.add_argument("--today-served", type=Path, help="served.py as deployed today (pages)")
    ap.add_argument("--keyfile", type=Path, help="dev key file to make (mode 600) and keep, for --keep")
    a = ap.parse_args()
    import psycopg
    from operating.crypto import comms_keys
    from operating.crypto.classes import DataClass
    from operating.crypto.keys import DekCache, KeyRing
    from operating.crypto.local import LOCAL_DEV_FLAG, LocalDevProvider
    os.environ[LOCAL_DEV_FLAG] = "1"
    from operating.tmp import mkdtemp
    work = Path(mkdtemp(prefix="plx-comms-cmp-"))
    keyfile = LocalDevProvider.create_key_file(a.keyfile or work / "dev.json", ["comms-kek"])
    report: dict = {}
    with psycopg.connect(a.dsn) as conn:
        name = q(conn, "SELECT current_setting('data_directory')")[0][0]
        if "copy" not in name and "buildcopy" not in name and "pi-fill" not in name:
            raise SystemExit(f"refusing: {name} does not look like a copy")
        for s in ("cmp_off", "cmp_on", "cmp_off_v", "cmp_on_v", "cmp_on_v_sealed", "cmp_ext",
                  "crypto"):
            if q(conn, "SELECT to_regnamespace(%s)", (s,))[0][0] is not None:
                raise SystemExit(f"refusing: schema {s} exists (another run?)")
        store = comms_keys.PgCommsKeyStore(lambda: psycopg.connect(a.dsn))
        keys = comms_keys.CommsKeys(KeyRing(store, LocalDevProvider(keyfile),
                                            {DataClass.COMMS: "comms-kek"}, DekCache()),
                                    store, refresh=0)
        comms_keys.set_runtime(keys)
        try:
            t = time.perf_counter()
            report["tables"] = setup(conn, a.so, keys)
            fields = chunks_setup(conn, keys, a.docs)
            report["setup_s"] = round(time.perf_counter() - t, 1)
            report["keys"] = q(conn, "SELECT count(*) FROM crypto.data_keys")[0][0]
            # every read holds a reader's pack (the owner's: every key, the most a reader
            # holds), opened by the session's reader tag, as the API's door loads it
            t = time.perf_counter()
            pack = keys.reader_pack()
            built = time.perf_counter() - t
            t = time.perf_counter()
            reader_session(conn, pack)
            report["reader_pack"] = {"keys": len(pack) // 73, "build_ms": round(built * 1e3, 1),
                                     "load_ms": round((time.perf_counter() - t) * 1e3, 2)}
            report["micro"] = micro(conn)
            report["pages"] = compare_pages(conn, a.records, a.today_served)
            report["ask_documents"] = compare_docs(conn, fields)
            report["ask_sql"] = compare_sql(conn, json.loads(a.queries.read_text()), a.sql_budget)
        finally:
            conn.rollback()
            if not a.keep:
                conn.execute("DROP SCHEMA IF EXISTS cmp_off, cmp_on, cmp_off_v, cmp_on_v, "
                             "cmp_on_v_sealed, cmp_ext, crypto CASCADE")
                conn.commit()
    print(json.dumps(report, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
