#!/usr/bin/env python3
"""The sealed value words reader when a delta has landed since the search process's build:
today against the old full check, the cells log path and the followed process (delta segments),
on a real slice. Prints counts and timings only, never a value. Run on a Spark at nice 10 against
throwaway databases of its test cluster (never the box, never a live database)::

    PLX_CRYPTO_LOCAL_DEV=1 python3 tools/cells_delta_bench.py slice --src <copy dsn> \\
        --admin <test cluster dsn> --work DIR
    PLX_CRYPTO_LOCAL_DEV=1 python3 tools/cells_delta_bench.py bench --admin ... --work DIR \\
        --questions-dsn <copy dsn> --rounds 7

``slice``: 1% of the copy's value cells (``src % 100 = 0``: the wordtok bench's slice) into
``cdb_plain`` and ``cdb_sealed`` (the declared cells sealed as the cells writer seals them:
``wordtok_bench.prepare(cells_only=True)``), with the cells log on the sealed one.

``bench``: two search processes built on the slice as it is (each a real process on its own
socket: ``static`` that never follows, ``follow`` with ``delta.Follower``), then a real delta
on both databases (sources replaced: their sealed cells deleted and written again under new
sources; cells rewritten in place under their own keys; new sources sealed; the data version
moved), then a third process built after it (``current``). Arms, interleaved in rotating order
per term over the value-word terms of 60 real questions (``wordtok_bench``'s rule):

* ``today``: the plain table and its GIN index (the switch off), and ``today_again`` (A/A);
* ``current``: the index built after the delta;
* ``behind_full``: the static process read by the old full check (every key on the live table,
  every cell past its ``after`` opened: what docs/data-protection-around-db.md 2c measured);
* ``behind_log``: the static process read through the cells log (``rows_part`` marks);
* ``followed``: the following process: the reader sends its data version, the process catches
  up once (timed apart: ``first``), then answers current.
Every arm's rows compared with ``today``'s, as sets, per term.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import wordtok_bench as wb  # noqa: E402  (tools/)

PLAIN, SEALED = "cdb_plain", "cdb_sealed"
DECLARED_SQL = "SELECT field FROM ontology.value_fields WHERE property = %s AND field_path = %s"
DDL = """
CREATE SCHEMA IF NOT EXISTS ontology;
CREATE TABLE ontology.objects (object_id text PRIMARY KEY, audience_key text, first_recorded_at text);
CREATE TABLE ontology.object_versions (ver bigint PRIMARY KEY, object_id text NOT NULL);
CREATE TABLE ontology.value_sources (src bigint PRIMARY KEY, ver bigint NOT NULL);
CREATE TABLE ontology.value_fields (field int PRIMARY KEY, property text, field_path text);
CREATE TABLE ontology.value_kinds (kind int PRIMARY KEY, value_type text);
CREATE TABLE ontology.packed_sources (src bigint PRIMARY KEY);
CREATE TABLE ontology.value_cells (src bigint NOT NULL, field integer NOT NULL, kind integer NOT NULL,
    value text, value_num numeric, currency text, currency_citation text, PRIMARY KEY (src, field));
CREATE TABLE ontology.chunk_words (chunk_id bigint PRIMARY KEY, words tsvector);
CREATE FUNCTION ontology.sq_data_version() RETURNS bigint LANGUAGE sql STABLE AS $$ SELECT 1 $$;
"""
COPIES = (
    ("ontology.value_cells", "SELECT src, field, kind, value, value_num, currency, "
     "currency_citation FROM ontology.value_cells WHERE src % 100 = 0"),
    ("ontology.value_sources", "SELECT src, ver FROM ontology.value_sources WHERE src % 100 = 0"),
    ("ontology.object_versions", "SELECT v.ver, v.object_id FROM ontology.object_versions v WHERE "
     "v.ver IN (SELECT ver FROM ontology.value_sources WHERE src % 100 = 0)"),
    ("ontology.objects", "SELECT o.object_id, o.audience_key, o.first_recorded_at FROM "
     "ontology.objects o WHERE o.object_id IN (SELECT v.object_id FROM ontology.object_versions v "
     "WHERE v.ver IN (SELECT ver FROM ontology.value_sources WHERE src % 100 = 0))"),
    ("ontology.value_fields", "SELECT field, property, field_path FROM ontology.value_fields"),
    ("ontology.value_kinds", "SELECT kind, value_type FROM ontology.value_kinds"),
    ("ontology.packed_sources", "SELECT src FROM ontology.packed_sources WHERE src % 100 = 0"),
)


def log(*a: Any) -> None:
    print(*a, file=sys.stderr, flush=True)


def dsn_for(admin: str, db: str) -> str:
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    info = conninfo_to_dict(admin)
    info["dbname"] = db
    return make_conninfo(**info)


def slice_(src: str, admin: str, work: Path) -> None:
    import psycopg
    from operating.pg import write_stamp
    from operating.tests.test_comms_crypto import build_extension, extension_sql
    work.mkdir(parents=True, exist_ok=True)
    with psycopg.connect(admin, autocommit=True) as a:
        for db in (PLAIN, SEALED):
            a.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        a.execute(f"CREATE DATABASE {PLAIN}")
    t = time.perf_counter()
    with psycopg.connect(src, autocommit=True, options="-c default_transaction_read_only=on") \
            as s, psycopg.connect(dsn_for(admin, PLAIN), autocommit=True) as d:
        d.execute(DDL)
        for table, sql in COPIES:
            n = 0
            with s.cursor().copy(f"COPY ({sql}) TO STDOUT") as out, \
                    d.cursor().copy(f"COPY {table} FROM STDIN") as into:
                for block in out:
                    into.write(block)
                    n += len(block)
            log(f"{table}: {n / 2 ** 20:.0f} MB")
        d.execute("ANALYZE")
    log(f"slice copied {time.perf_counter() - t:.0f} s")
    with psycopg.connect(admin, autocommit=True) as a:
        a.execute(f"CREATE DATABASE {SEALED} TEMPLATE {PLAIN}")
    # the plain database: today's GIN index and view (prepare's own definitions)
    with psycopg.connect(dsn_for(admin, PLAIN), autocommit=True) as d:
        d.execute(wb.SQ_WORDS.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"))
        d.execute(wb.ORDER_VIEW)
        d.execute("CREATE INDEX value_cells_words ON ontology.value_cells USING gin "
                  "(ontology.sq_words(value)) WHERE value_num IS NULL AND value IS NOT NULL")
        d.execute("VACUUM ANALYZE")
    so = build_extension(work)
    with psycopg.connect(dsn_for(admin, SEALED), autocommit=True) as d:
        d.execute(extension_sql(so))
    wb.prepare(dsn_for(admin, SEALED), work, with_tokens=False, cells_only=True)
    with psycopg.connect(dsn_for(admin, SEALED), autocommit=True) as d:
        d.execute("DROP TABLE IF EXISTS ontology.value_cells_p")
        # the reader's statistics read the served index name (``WordWindows.refresh``)
        d.execute("ALTER INDEX IF EXISTS ontology.value_cells_s_words RENAME TO "
                  "value_cells_words")
        for sql in write_stamp.cells_log_sql():
            d.execute(sql)
        n = d.execute("SELECT count(*) FILTER (WHERE value_enc IS NOT NULL), count(*) FROM "
                      "ontology.value_cells").fetchone()
    log(f"sealed {n[0]} of {n[1]} cells; log in place")
    (work / "pack0.bin").write_bytes((work / "pack.bin").read_bytes())
    with psycopg.connect(admin, autocommit=True) as a:   # pristine copies: a bench starts there
        for db in (PLAIN, SEALED):
            a.execute(f"DROP DATABASE IF EXISTS {db}_0 WITH (FORCE)")
            a.execute(f"CREATE DATABASE {db}_0 TEMPLATE {db}")


def key_host(c):
    c.execute("SELECT plx_crypto_loaded()")
    c.execute("SET plx_aead.key_host = on; SET log_parameter_max_length = 0; "
              "SET log_parameter_max_length_on_error = 0")
    return c


class Proc:
    """The search process's ``value_words`` op over its own socket (``server.answer``): its
    cell words built from the database as it is at start; ``follow``: a delta.Follower."""

    def __init__(self, dsn: str, pack: Path, follow: bool):
        import psycopg
        from operating.sealed_search import cell_words as cw, delta
        with key_host(psycopg.connect(dsn, autocommit=True)) as c:
            tag = cw.load_pack(c, pack.read_bytes())
            self.cell_words = cw.LiveCellWords(cw.CellWords.build_from(c, tag))
        if follow:   # the pack asked again (as the runtime's reader_pack): new scopes' keys
            self.follower = delta.Follower(
                self, lambda: key_host(psycopg.connect(dsn, autocommit=True)),
                pack=pack.read_bytes)


def serve(dsn: str, sock: str, pack: Path, follow: bool) -> None:
    from operating.sealed_search import server
    proc = Proc(dsn, pack, follow)
    if os.path.exists(sock):
        os.unlink(sock)
    srv = server.Server(sock, server._Handler)
    srv.index, srv.status, srv.allowed_uids = proc, {}, {os.getuid()}
    print("READY", flush=True)
    srv.serve_forever()


def terms(qdsn: str) -> list[str]:
    from operating.pg.records_search import terms as split
    from operating.pg.words import tsquery
    out = []
    for q in wb.questions(qdsn):
        try:
            ws = split(q)
        except Exception:  # noqa: BLE001 - a question the splitter refuses has no terms
            continue
        for w in ws:
            lw = w.lower()
            try:
                out.append(tsquery('"' + lw + '"' + ("" if any(c.isdigit() for c in lw)
                                                     else "*")))
            except Exception:  # noqa: BLE001 - as wordtok_bench.readers
                pass
    return sorted(set(out))


def apply_delta(admin: str, work: Path, share: int) -> dict[str, int]:
    """The same delta on both databases: every ``share``-th source with a sealed cell
    replaced (its cells deleted, written again under a new source: as ontology_delta does),
    every (``share``+1)-th sealed cell rewritten in place under its own key (a writer that keeps
    its source), the data version moved. Sealed with the slice's own keyring."""
    import psycopg
    from operating.crypto import cells
    from operating.crypto.classes import DataClass
    from operating.crypto.convert import row_key
    from operating.crypto.envelope import Envelope, Field
    ring, _ = wb.keyring(work)
    out: dict[str, int] = {}
    with psycopg.connect(dsn_for(admin, PLAIN), autocommit=True) as p, \
            psycopg.connect(dsn_for(admin, SEALED), autocommit=True) as s:
        srcs = [r[0] for r in s.execute(
            "SELECT DISTINCT src FROM ontology.value_cells WHERE value_enc IS NOT NULL "
            "ORDER BY src").fetchall()][::share]
        top = s.execute("SELECT max(src) FROM ontology.value_sources").fetchone()[0]
        moved = {old: top + 100 * (i + 1) for i, old in enumerate(srcs)}
        rows = p.execute("SELECT src, field, kind, value, value_num, currency, currency_citation "
                         "FROM ontology.value_cells WHERE src = ANY(%s)", (srcs,)).fetchall()
        rewrite = s.execute(
            "SELECT c.src, c.field FROM ontology.value_cells c WHERE c.value_enc IS NOT NULL "
            "AND NOT (c.src = ANY(%s)) ORDER BY c.src, c.field", (srcs,)).fetchall()[::share + 1]
        plain_vals = dict(((a, b), v) for a, b, v in p.execute(
            "SELECT src, field, value FROM ontology.value_cells WHERE (src, field) IN (SELECT * "
            "FROM unnest(%s::bigint[], %s::int[]))", ([r[0] for r in rewrite],
                                                      [r[1] for r in rewrite])).fetchall())
        scope = dict(s.execute(
            "SELECT s.src, crypto.comms_scope(o.audience_key) FROM ontology.value_sources s JOIN "
            "ontology.object_versions v ON v.ver = s.ver JOIN ontology.objects o ON o.object_id "
            "= v.object_id WHERE s.src = ANY(%s)", (srcs + [r[0] for r in rewrite],)).fetchall())
        sealed_fields = {r[0] for r in s.execute(
            "SELECT DISTINCT field FROM ontology.value_cells WHERE value_enc IS NOT NULL")}
        env = Envelope(ring)

        def seal(src: int, field: int, value: str, scope_src: int) -> bytes:
            return env.seal(Field(DataClass.COMMS, cells.TABLE, cells.TARGET, scope[scope_src]),
                            row_key([src, field]), value, "2026-12")
        for db, c in (("plain", p), ("sealed", s)):
            with c.transaction():
                c.execute("INSERT INTO ontology.value_sources SELECT x.new, s.ver FROM unnest("
                          "%s::bigint[], %s::bigint[]) x(old, new) JOIN ontology.value_sources s "
                          "ON s.src = x.old", (list(moved), list(moved.values())))
                c.execute("DELETE FROM ontology.value_cells WHERE src = ANY(%s)", (srcs,))
                c.execute("DELETE FROM ontology.value_sources WHERE src = ANY(%s)", (srcs,))
                if db == "plain":
                    with c.cursor().copy("COPY ontology.value_cells (src, field, kind, value, "
                                         "value_num, currency, currency_citation) FROM STDIN") \
                            as cp:
                        for r in rows:
                            cp.write_row((moved[r[0]], *r[1:]))
                    for (a, b), v in plain_vals.items():
                        c.execute("UPDATE ontology.value_cells SET value = %s WHERE src = %s AND "
                                  "field = %s", (f"{v} rewritten", a, b))
                else:
                    with c.cursor().copy("COPY ontology.value_cells (src, field, kind, value, "
                                         "value_num, currency, currency_citation, value_enc) "
                                         "FROM STDIN") as cp:
                        for r in rows:
                            sealed_row = r[1] in sealed_fields and r[3] is not None
                            cp.write_row((moved[r[0]], r[1], r[2], None if sealed_row else r[3],
                                          *r[4:], seal(moved[r[0]], r[1], r[3], r[0])
                                          if sealed_row else None))
                    for (a, b), v in plain_vals.items():
                        c.execute("UPDATE ontology.value_cells SET value_enc = %s WHERE src = %s "
                                  "AND field = %s", (seal(a, b, f"{v} rewritten", a), a, b))
                c.execute("CREATE OR REPLACE FUNCTION ontology.sq_data_version() RETURNS bigint "
                          "LANGUAGE sql STABLE AS $$ SELECT 2 $$")   # the delta's version
            c.execute("ANALYZE ontology.value_cells")
        # the keys the delta sealed with join the reader pack (as a new scope's would)
        recs = list(ring.store.records(DataClass.COMMS))
        got = ring.read_keys([r.dek_id for r in recs])
        with open(work / "pack.bin", "ab") as f:
            f.write(b"".join(r.dek_id + got[r.dek_id]._raw + r.scope.encode() for r in recs))
        out.update(sources_replaced=len(srcs), cells_rewritten=len(plain_vals),
                   cells_moved=len(rows),
                   log_rows=s.execute("SELECT count(*) FROM ontology.value_cells_log"
                                      ).fetchone()[0])
    return out


def bench(admin: str, work: Path, qdsn: str, rounds: int, share: int) -> dict:
    import threading
    import types
    from unittest import mock
    import psycopg
    from operating.pg.ontology_reader import WordWindows
    from operating.sealed_search import cell_words as cw
    from operating.sealed_search.client import SocketClient
    qs = terms(qdsn)
    with psycopg.connect(admin, autocommit=True) as a:   # from the pristine slice every time
        for db in (PLAIN, SEALED):
            a.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
            a.execute(f"CREATE DATABASE {db} TEMPLATE {db}_0")
    sealed_dsn = dsn_for(admin, SEALED)
    pack = work / "pack.bin"
    pack.write_bytes((work / "pack0.bin").read_bytes())   # the slice's keys; the delta adds its own

    def start(name: str, follow: bool) -> subprocess.Popen:
        sock = str(work / f"{name}.sock")
        p = subprocess.Popen([sys.executable, __file__, "serve", "--dsn", sealed_dsn, "--sock",
                              sock, "--pack", str(pack)] + (["--follow"] if follow else []),
                             stdout=subprocess.PIPE, text=True)
        assert p.stdout.readline().strip() == "READY"
        return p
    for db in (PLAIN, SEALED):   # both readable by the reader before anything is changed
        with psycopg.connect(dsn_for(admin, db), autocommit=True) as c:
            WordWindows(types.SimpleNamespace(_lock=threading.Lock(), _pg=c)).refresh()
    procs = {"static": start("static", False), "follow": start("follow", True)}
    out: dict[str, Any] = {"terms": len(qs), "delta": apply_delta(admin, work, share)}
    procs["current"] = start("current", False)
    plain_c = psycopg.connect(dsn_for(admin, PLAIN), autocommit=True)
    sealed_c = key_host(psycopg.connect(sealed_dsn, autocommit=True))
    for c in (plain_c, sealed_c):   # the production planner settings (wordtok_bench's)
        c.execute("SET max_parallel_workers_per_gather = 0; SET random_page_cost = 1.1")
    tag = cw.load_pack(sealed_c, pack.read_bytes(), "bench:reader")
    from operating.crypto import comms
    sealed_c.execute("SELECT set_config(%s, %s, false)", (comms.READER_SETTING, tag))
    on = {"PLX_CELLS_CRYPTO": "read", "PLX_SEALED_SEARCH": "1",
          "PLX_SEALED_SEARCH_REHEARSAL": "1"}
    off = {"PLX_CELLS_CRYPTO": "off"}
    clients = {n: SocketClient([str(work / f"{n}.sock")]) for n in procs}

    def reader(conn):
        return WordWindows(types.SimpleNamespace(_lock=threading.Lock(), _pg=conn))
    # (reader, env, client, how the cell words answer is read)
    arms = {"today": (reader(plain_c), off, None, None),
            "current": (reader(sealed_c), on, clients["current"], None),
            "behind_full": (reader(sealed_c), on, clients["static"], "full"),
            "behind_log": (reader(sealed_c), on, clients["static"], None),
            "followed": (reader(sealed_c), on, clients["follow"], None),
            "today_again": (reader(plain_c), off, None, None)}

    def run(arm: str, q: str) -> tuple[float, list]:
        ww, env, client, how = arms[arm]
        os.environ.update(env)
        ww.refresh()
        for k in ("kept", "estimates", "sealed"):   # every measured read pays its own work
            ww.facts.get(k, {}).clear()   # (the cut-off stays: one per data version, as served)
        patches = [mock.patch("operating.sealed_search.service", return_value=client)] \
            if client else []
        if how == "full":   # the old reader: the log not used (every key checked)
            real = cw.rows_part

            def old(query, matched, **kw):
                keys, kinds, as_of = matched
                as_of = {k: v for k, v in as_of.items() if k != "snapshot"}
                return real(query, (keys, kinds, as_of), **kw)
            patches.append(mock.patch.object(cw, "rows_part", old))
        for p_ in patches:
            p_.start()
        try:
            t = time.perf_counter()
            got = [p for w in ww.windows("value_text", q, 0) for p in w]
            return (time.perf_counter() - t) * 1000, sorted(got)
        finally:
            for p_ in patches:
                p_.stop()
    # the following process: its first answer after the delta catches up (timed apart)
    first, _ = run("followed", qs[0])
    out["followed_first_ms"] = round(first, 2)
    out["followed_catch_up"] = clients["follow"].status().get("delta", {}).get("last")
    times: dict[str, list[float]] = {a: [] for a in arms}
    same = {a: 0 for a in arms if a != "today"}
    nonempty = 0
    try:
        for q in qs:
            for a in arms:
                run(a, q)   # warm
            want = None
            for r in range(rounds):
                order = list(arms)
                order = order[r % len(order):] + order[:r % len(order)]
                got = {}
                for a in order:
                    ms, rows = run(a, q)
                    times[a].append(ms)
                    got[a] = rows
                if want is None:
                    want = got["today"]
                    nonempty += bool(want)
                    for a in same:
                        same[a] += got[a] == want
        out.update(nonempty=nonempty,
                   identical={a: f"{v} of {len(qs)}" for a, v in same.items()},
                   ms={a: {"p50": wb.pct(v, 50), "p90": wb.pct(v, 90)} for a, v in times.items()})
    finally:
        for p in procs.values():
            p.terminate()
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("slice")
    s.add_argument("--src", required=True)
    s.add_argument("--admin", required=True)
    s.add_argument("--work", required=True, type=Path)
    v = sub.add_parser("serve")
    v.add_argument("--dsn", required=True)
    v.add_argument("--sock", required=True)
    v.add_argument("--pack", required=True, type=Path)
    v.add_argument("--follow", action="store_true")
    b = sub.add_parser("bench")
    b.add_argument("--admin", required=True)
    b.add_argument("--work", required=True, type=Path)
    b.add_argument("--questions-dsn", required=True)
    b.add_argument("--rounds", type=int, default=7)
    b.add_argument("--share", type=int, default=200,
                   help="every n-th sealed source replaced, every (n+1)-th sealed cell rewritten")
    b.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "slice":
        slice_(a.src, a.admin, a.work)
    elif a.cmd == "serve":
        serve(a.dsn, a.sock, a.pack, a.follow)
    else:
        got = bench(a.admin, a.work, a.questions_dsn, a.rounds, a.share)
        text = json.dumps(got, indent=1)
        print(text)
        if a.out:
            a.out.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
