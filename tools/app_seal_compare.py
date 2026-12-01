#!/usr/bin/env python3
"""Switch OFF vs ON for the app-sealed Assist tables (``operating.crypto.app_seal``) on a Spark
copy of the business database with today's Assist rows from the Spark standby, measured
INTERLEAVED with an A/A arm: the same real rows, stored as today (arms A and A2) and sealed by
the copy-and-swap backfill (arm B, ``operating/crypto/app_backfill.py``), read through the real
readers with their real statements; outputs compared value for value and timings compared,
B against A and A2 against A (the A/A spread is the noise floor of the copy).

    python3 tools/app_seal_compare.py --dsn 'host=... dbname=plx' --i-am-a-copy \\
        --standby 'host=... dbname=plx user=plx_eval' --so /path/plx_aead.so [--rounds 5]

Never against a live database: the copy must not be in recovery and must be named a copy
(``--i-am-a-copy``); the standby is only read. Everything on the copy runs in ONE transaction
that is rolled back (the copy is left as it was, keys included). Statements are planned per
execution (no prepared plans), so every arm plans against its own rows.

Rows: the standby's ``assist.readings`` said before the copy's newest mail (their messages are
in the copy's ``biz`` tables), and every ``assist.matters``, ``assist.actions`` and
``assist.precedents`` row. Each round runs the three arms in a rotating order (A B A2, B A2 A,
A2 A B ...); an arm loads its rows fresh (TRUNCATE + insert + ANALYZE), reads every surface
once untimed (the same warm cache for every arm), then once timed:
* list: the Assist list (``as_items``) of every owner: the Assist page, Home's Assist part and
  Ask's open-work tool read it;
* card: the record-card / record-page readings of message handle sets with a quote, promise or
  wait (``ontology_tools_card.readings_sql``);
* ask: plx.sql statements over the guarded ``comms_findings`` view Ask reads (made by
  ``comms_findings.view_ddl`` over the copy's emails and Teams, with the arm's switch);
* waits: the waits and promises candidates (``assist_waits._candidates_sql``), background.
No row value is printed: digests and counts only. Keys: a dev KEK (``LocalDevProvider``) in this
process; the copy's own keys are set aside inside the transaction.
Evidence label: Spark copy (11-23 business tables) + standby Assist rows (today's).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import time
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from operating.tmp import mkdtemp   # noqa: E402
from operating.crypto import app_seal  # noqa: E402

# assist migrations after 0063, in order (operating/pg/migrations); applied in the transaction
# when the copy lacks them
MIGRATIONS = ("0065_assist_api.sql", "0067_write_classes_seed.sql", "0072_precedent_vectors.sql",
              "0073_assist_items_view_columns.sql", "0076_assist_activity.sql",
              "0080_po_closures.sql", "0082_assist_job_log.sql", "0083_assist_workflows.sql",
              "0085_card_readings_feed.sql", "0088_write_classes_sharepoint_studio.sql",
              "0092_findings_feed_key.sql")
TABLES = ("assist.readings", "assist.matters", "assist.actions", "assist.precedents")
# the measured session holds the database-open key as a writer's does (the API's reader sessions
# hold a reader pack instead: not wired for Assist reads yet, see the decision file)
SWITCH_ON = {app_seal.SWITCH: "on", "PLX_COMMS_CRYPTO": "read", "PLX_COMMS_KEYS": "writer"}
SWITCH_OFF = {app_seal.SWITCH: "", "PLX_COMMS_CRYPTO": ""}
# plx.sql statements over the findings view (the shapes Ask writes: counts by kind and topic,
# the newest of a kind, a word in the summaries); every row of each is read
ASK = (
    "SELECT kind, topic, count(*) FROM {v} GROUP BY 1, 2 ORDER BY 1, 2",
    "SELECT said_date, kind, summary, sender, handle FROM {v} WHERE kind = 'complaint' "
    "ORDER BY said_at DESC, handle",
    "SELECT said_date, summary, handle FROM {v} WHERE summary ILIKE '%%deliver%%' ORDER BY said_at, handle",
    "SELECT source, count(*), count(DISTINCT handle) FROM {v} WHERE said_at >= %(since)s GROUP BY 1",
)


class _Shared:
    """The copy's one transaction lent to the key store (it never commits or closes it)."""
    closed = broken = False
    autocommit = True

    def __init__(self, conn):
        self._c = conn

    def execute(self, *a, **kw):
        return self._c.execute(*a, **kw)


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()


def _ms(samples):
    s = sorted(samples)
    if not s:
        return {"n": 0}
    return {"n": len(s), "p50": round(statistics.median(s), 3),
            "p90": round(s[min(len(s) - 1, int(0.9 * len(s)))], 3)}


def _cols(pg, table):
    return [r[0] for r in pg.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 AND NOT "
        "attisdropped ORDER BY attnum", (table,)).fetchall()]


def _copy_from_standby(pg, sb, table, where="true", params=()):
    """The standby's rows of ``table`` (the columns both have) into the copy's table."""
    have = set(_cols(sb, table))
    cols = [c for c in _cols(pg, table) if c in have]
    pg.execute(f"TRUNCATE {table}")
    n = 0
    sel = ", ".join(f"'{c}', {c}" for c in cols)
    with sb.cursor(name=f"cmp_{table.replace('.', '_')}") as cur:
        cur.itersize = 2000
        cur.execute(f"SELECT jsonb_build_object({sel}) FROM {table} WHERE {where}", params)
        while True:
            chunk = cur.fetchmany(2000)
            if not chunk:
                break
            pg.execute(f"INSERT INTO {table} ({', '.join(cols)}) SELECT {', '.join(cols)} FROM "
                       f"jsonb_populate_recordset(NULL::{table}, %s::jsonb)",
                       (json.dumps([r[0] for r in chunk], default=str),))
            n += len(chunk)
    return n


def _load(pg, stage):
    for t in TABLES:
        pg.execute(f"TRUNCATE {t}")
        pg.execute(f"INSERT INTO {t} SELECT * FROM {stage}_{t.split('.')[1]}")
    for t in TABLES:
        pg.execute(f"ANALYZE {t}")


def _guarded(pg, schema, sources):
    from operating.pg import comms_findings as cf
    pg.execute(f"CREATE SCHEMA {schema}")
    for v in sources:
        pg.execute(f"CREATE VIEW {schema}.{v} AS SELECT * FROM biz.{v}")
    pg.execute(cf.view_ddl("biz", schema, sources))
    return f"{schema}.{cf.VIEW}"


ASK_REPS = 5     # each Ask statement this many times per arm and round


def _tied(rows):
    """The rows with each run of equal ORDER BY keys sorted: Postgres returns tied rows in the
    plan's order, which a different plan may change; the set and the order of keys stay."""
    return sorted(rows, key=repr)


def _surfaces(pg, now, handle_sets, view, timed):
    from operating import assist_matters as am
    from operating import assist_waits as aw
    from operating import ontology_tools_card as card
    out, ms = {}, {}

    def run(name, key, fn):
        t = time.perf_counter()
        got = fn()
        if timed:
            ms.setdefault(name, []).append((time.perf_counter() - t) * 1000)
        out.setdefault(name, {})[key] = _digest(got)
        return got
    owners = [r[0] for r in pg.execute(
        "SELECT DISTINCT owner_person FROM assist.matters ORDER BY 1").fetchall()]
    items = 0
    for o in owners:
        got = run("list", o, lambda: am.as_items(pg, [o], shown=True, all_ages=True, now=now,
                                                 door=lambda its: {i["item_id"] for i in its}))
        items += len(got["items"])
    sql = card.readings_sql(card.CARD_READINGS_VIEW)
    rows = 0
    for i, hs in enumerate(handle_sets):
        rows += len(run("card", i, lambda: pg.execute(sql, (list(hs),)).fetchall()))
    since = now - dt.timedelta(days=90)
    asked = 0
    for i, q in enumerate(ASK):
        for _ in range(ASK_REPS if timed else 1):
            # rows in the statement's order, ties sorted (their order is the plan's, not data)
            got = run(f"ask{i}", 0, lambda: _tied(pg.execute(q.format(v=view),
                                                                {"since": since}).fetchall()))
        asked += len(got)
    tz = am._tz()
    cand = run("waits", 0, lambda: pg.execute(aw._candidates_sql(), {"tz": tz}).fetchall())
    return out, ms, {"owners": len(owners), "items": items, "card_rows": rows, "ask_rows": asked,
                     "candidates": len(cand)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--standby", required=True, help="the standby to read today's Assist rows from")
    ap.add_argument("--i-am-a-copy", action="store_true")
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--cards", type=int, default=300)
    ap.add_argument("--so", type=Path, required=True, help="a built plx_aead.so on this host")
    a = ap.parse_args(argv)
    if not a.i_am_a_copy:
        print(json.dumps({"error": "refused: name the database a copy (--i-am-a-copy)"}))
        return 2
    import psycopg
    from operating.crypto import app_backfill, comms, comms_keys
    from operating.crypto.classes import DataClass
    from operating.crypto.keys import DekCache, KeyRing
    from operating.crypto.local import LOCAL_DEV_FLAG, LocalDevProvider
    from operating.pg.migrate import MIGRATIONS_DIR
    pg = psycopg.connect(a.dsn, autocommit=False)
    pg.prepare_threshold = None     # planned per execution: every arm plans on its own rows
    if pg.execute("SELECT pg_is_in_recovery()").fetchone()[0]:
        print(json.dumps({"error": "refused: a server in recovery is a standby, not a copy"}))
        return 2
    rep = {"rounds": a.rounds}
    try:
        t0 = time.perf_counter()
        applied = {}
        for name in MIGRATIONS:      # each in a savepoint: one the copy has already may fail
            try:
                with pg.transaction():
                    pg.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
                applied[name] = "applied"
            except psycopg.Error as error:
                applied[name] = f"not applied: {type(error).__name__}"
        cutoff = pg.execute("SELECT max(received_at) FROM biz.emails").fetchone()[0]
        with psycopg.connect(a.standby) as sb:
            loaded = {"assist.readings": _copy_from_standby(pg, sb, "assist.readings",
                                                            "said_at <= %s", (cutoff,))}
            for t in TABLES[1:]:
                loaded[t] = _copy_from_standby(pg, sb, t)
        rep.update({"loaded": loaded, "migrations_applied_in_tx": applied,
                    "load_s": round(time.perf_counter() - t0, 1)})
        fill = {}
        for c in app_seal.COLUMNS:
            if c.table in TABLES:
                f = (f"{c.column} IS NOT NULL AND {c.column}::text NOT IN ('', '[]', '{{}}', '\"\"')"
                     if c.shape != "json_keys" else f"{c.column} ? 'promise'")
                fill[c.name] = pg.execute(f"SELECT count(*) FROM {c.table} WHERE {f}").fetchone()[0]
        rep["filled"] = fill
        handle_sets = [r[0] for r in pg.execute(
            "SELECT handles FROM assist.readings WHERE status = 'ok' AND (quote <> '' OR "
            "promise <> '' OR waiting_on <> '') ORDER BY source, message_key LIMIT %s",
            (a.cards,)).fetchall()]
        for t in TABLES:
            pg.execute(f"CREATE TEMP TABLE plain_{t.split('.')[1]} AS SELECT * FROM {t}")
        # the extension in this transaction's own schema; keys for this run only
        ext = (ROOT / "deploy/pg/plx_aead/plx_aead--1.0.sql").read_text("utf-8")
        ext = "\n".join(x for x in ext.splitlines() if not x.startswith("\\echo"))
        pg.execute("CREATE SCHEMA cmp_app_ext")
        pg.execute("SET search_path = cmp_app_ext, public")
        pg.execute(ext.replace("MODULE_PATHNAME", str(a.so)))
        from operating.crypto import comms_setup
        pg.execute(comms_setup.DDL)        # IF NOT EXISTS: the copy's key tables, the members
        pg.execute("UPDATE crypto.data_keys SET state = 'decrypt_only' WHERE state = 'active'")
        os.environ[LOCAL_DEV_FLAG] = "1"
        keyfile = LocalDevProvider.create_key_file(
            Path(mkdtemp(prefix="plx-app-seal-")) / "dev.json", ["comms-kek"])
        store = comms_keys.PgCommsKeyStore(lambda: _Shared(pg))
        keys = comms_keys.CommsKeys(KeyRing(store, LocalDevProvider(keyfile),
                                            {DataClass.COMMS: "comms-kek"}, DekCache()),
                                    store, refresh=0)
        comms_keys.set_runtime(keys)
        with mock.patch.dict(os.environ, SWITCH_ON):
            pg.execute("SELECT plx_crypto_loaded()")     # this session as the key host's
            pg.execute("SET plx_aead.key_host = on; SET log_parameter_max_length = 0; "
                       "SET log_parameter_max_length_on_error = 0")
            comms.attach(pg)
            back = {}
            for t in TABLES:                 # the backfill itself, on real rows
                got = app_backfill.backfill(_Tx(pg), t)
                back[t] = {k: got[k] for k in ("rows", "untreated_after", "readers_waited_s",
                                               "seconds", "copy_set_members")}
            rep["backfill"] = back
            for t in TABLES:
                pg.execute(f"CREATE TEMP TABLE sealed_{t.split('.')[1]} AS SELECT * FROM {t}")
            sources = [v for v in ("emails", "teams_messages") if pg.execute(
                "SELECT to_regclass(%s)", (f"biz.{v}",)).fetchone()[0]]
            view_on = _guarded(pg, "cmp_g_on", sources)
        with mock.patch.dict(os.environ, SWITCH_OFF):
            view_off = _guarded(pg, "cmp_g_off", sources)
        arms = {"A": ("plain", SWITCH_OFF, view_off), "B": ("sealed", SWITCH_ON, view_on),
                "A2": ("plain", SWITCH_OFF, view_off)}
        order = ["A", "B", "A2"]
        now = cutoff + dt.timedelta(hours=1)
        digests = {k: [] for k in arms}
        times = {k: {} for k in arms}
        counts = {}
        for r in range(a.rounds):
            for arm in order[r % 3:] + order[:r % 3]:
                stage, env, view = arms[arm]
                with mock.patch.dict(os.environ, env):
                    _load(pg, stage)
                    _surfaces(pg, now, handle_sets, view, timed=False)      # warm
                    out, ms, n = _surfaces(pg, now, handle_sets, view, timed=True)
                digests[arm].append(out)
                counts[arm] = n
                for k, v in ms.items():
                    times[arm].setdefault(k, []).extend(v)
        surfaces = sorted(digests["A"][0])
        same = {}
        for s in surfaces:
            keys_ = sorted(digests["A"][0][s])
            same[s] = {"B": sum(1 for k in keys_ if all(d[s][k] == digests["A"][0][s][k]
                                                       for d in digests["B"])),
                       "A2": sum(1 for k in keys_ if all(d[s][k] == digests["A"][0][s][k]
                                                        for d in digests["A2"])),
                       "of": len(keys_)}
        rep.update({"counts": counts, "identical": same,
                    "ms": {arm: {s: _ms(v) for s, v in t.items()} for arm, t in times.items()}})
        print(json.dumps(rep, default=str))
        return 0
    finally:
        pg.rollback()   # the copy is left exactly as it was
        pg.close()


class _Tx:
    """The copy's one transaction as the backfill's connection: its own transaction blocks
    become savepoints of the outer one (psycopg nests them)."""

    def __init__(self, conn):
        self._c = conn

    def execute(self, *a, **kw):
        return self._c.execute(*a, **kw)

    def transaction(self):
        return self._c.transaction()


if __name__ == "__main__":
    raise SystemExit(main())
