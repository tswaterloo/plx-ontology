"""End-to-end read time, crypto service off vs on, on a Spark copy (what a person waits for).

    deploy/spark/spark_run.sh --sha <sha> --state none --ship <ask.json> --out <dir> -- \\
        python3 tools/crypto_service_e2e_bench.py --questions <ask.json> --out <dir>

The whole of ``biz.emails`` is copied read-only from the Spark's standby into a throwaway
Postgres twice, with the standby's own indexes: ``s_off.emails`` as it is today, ``s_on.emails``
with the comms text (``subject``, ``said``) and the identity columns (``sender``, ``to_addresses``,
``cc_addresses``, ``addresses``) sealed by the encrypt-only conversion writer and ``words`` (the
text's lexemes) dropped. Indexes on sealed columns are dropped with them.

Measured, each 3 passes (the first discarded), interleaved off/on in random order:
* the real Ask statements given (``--questions``: [{"sql"}], the newest single-table statements
  over ``emails`` from the Ask query store), as the owner;
* record pages (every mail of one thread: subject, sender, body) as the owner.

Off = the statement on ``s_off.emails``. On = what the database can still do plus the service:
1. the candidate rows: the statement's FROM/WHERE with every predicate on a sealed column
   replaced by TRUE (no ORDER BY / LIMIT / grouping), on ``s_on.emails`` -> keys;
2. one ``open_batch`` of the sealed columns of those keys (binary, pooled connection);
3. the statement itself over those rows with their opened values (a temporary table).
Step 3's temporary table stands in for filtering inside the service (not built): it is the
bench's choice of where the filter runs, not the design. Every on-result is compared with the
off-result; a statement whose rewrite is not a superset (a sealed predicate under NOT) shows up
as a mismatch, and a statement that does not run on the copy (a function the copy lacks) is
listed, never dropped.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
os.environ["PLX_CRYPTO_FAKE_AWS"] = "1"

import psycopg  # noqa: E402

from crypto_service_bench import pct, start_pg  # noqa: E402
from operating.crypto.classes import DataClass  # noqa: E402
from operating.crypto.envelope import AccessLabel, Envelope, Field  # noqa: E402
from operating.crypto_service import kms_emulator, providers  # noqa: E402
from operating.crypto_service.client import CryptoClient  # noqa: E402
from operating.crypto_service.keystore import EncryptOnlyKeyRing, PgKeyTable, writer_cache  # noqa: E402

SEALED = {"subject": DataClass.COMMS, "said": DataClass.COMMS, "sender": DataClass.IDENTITY,
          "to_addresses": DataClass.IDENTITY, "cc_addresses": DataClass.IDENTITY,
          "addresses": DataClass.IDENTITY}
DROPPED = ("words",)
SCOPE = "all:capture-batch:e2e"
OWNER = "oid-owner"
_COL = r"(?:\b[a-z]\.)?\b(?:" + "|".join(SEALED) + r")\b(?:::text)?"
_LIT = r"'(?:[^']|'')*'"
PRED = re.compile(
    rf"(?:{_COL}\s*(?:NOT\s+)?(?:I?LIKE|=|<>|~\*?)\s*(?:ANY\s*\(\s*ARRAY\[[^\]]*\]\s*\)|{_LIT})"
    rf"|{_LIT}\s*=\s*ANY\s*\(\s*{_COL}\s*\)"
    rf"|{_COL}\s*@>\s*ARRAY\[[^\]]*\](?:::text\[\])?"
    rf"|\bwords\s*@@\s*\w+\s*\([^)]*\))", re.I)
TAIL = re.compile(r"\b(GROUP\s+BY|ORDER\s+BY|LIMIT|HAVING|OFFSET)\b", re.I)


def candidate_sql(statement: str) -> str:
    """``SELECT handle FROM emails [alias] WHERE <sealed predicates -> TRUE>``."""
    m = re.search(r"\bFROM\s+emails(\s+(?!WHERE\b)[a-z]\b)?", statement, re.I)
    if not m:
        raise ValueError("not a single-table statement over emails")
    rest = statement[m.end():]
    where = re.search(r"\bWHERE\b", rest, re.I)
    cond = ""
    if where:
        body = rest[where.end():]
        cut = TAIL.search(body)
        cond = body[:cut.start()] if cut else body
        cond = " WHERE " + PRED.sub("TRUE", cond)
    alias = (m.group(1) or "").strip()
    key = f"{alias}.handle" if alias else "handle"
    return f"SELECT DISTINCT {key} FROM emails {alias}{cond}"


def column_ddl(conn) -> list[tuple[str, str]]:
    return conn.execute(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
        "WHERE a.attrelid = 'biz.emails'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
        "ORDER BY a.attnum").fetchall()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--questions", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--standby", default="postgresql:///plx")
    ap.add_argument("--pg-bin", default=str(Path.home() / "plx-tests" / "pg" / "bin"))
    ap.add_argument("--latency", default="0.005,0.020")
    ap.add_argument("--passes", type=int, default=3)
    ap.add_argument("--pages", type=int, default=100)
    ap.add_argument("--limit", type=int, default=0, help="rows to copy (0 = all)")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    questions = json.loads(Path(args.questions).read_text())
    rng = random.Random(1210)
    report: dict = {"label": "isolated-fixture: Spark copy of biz.emails (standby), local KMS "
                             "emulator; not live"}
    tmp = Path(tempfile.mkdtemp(prefix="crypto-e2e-"))  # tmp-lint: bench scratch, removed in the finally below
    pg_bin = Path(args.pg_bin)
    proc = None
    try:
        dsn = start_pg(pg_bin, tmp)
        lo, hi = (float(x) for x in args.latency.split(","))
        conf = kms_emulator.dev_config({"plx-crypto": "AKIACRYPTO", "plx-capture": "AKIACAPTURE"})
        emu = kms_emulator.Emulator(conf, (lo, hi), seed=7)
        httpd = kms_emulator.serve(emu)
        endpoint = f"http://127.0.0.1:{httpd.server_address[1]}/"
        creds = {}
        for access, who in conf["principals"].items():
            p = tmp / f"{who['principal']}.json"
            fd = os.open(p, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as h:
                json.dump({"access_key_id": access, "secret_access_key": who["secret"]}, h)
            creds[who["principal"]] = str(p)
        prov = {"provider": "kms-emulator", "endpoint": endpoint, "region": "us-east-1",
                "credentials_file": creds["plx-crypto"], "keks": {"K1": "k1", "K2": "k2"}}
        store = PgKeyTable(lambda: psycopg.connect(dsn))
        store.install()
        writer = EncryptOnlyKeyRing(store, providers.ClassMonthContext(providers.kms_provider(
            {**prov, "credentials_file": creds["plx-capture"]})),
            {DataClass.COMMS: "k1", DataClass.IDENTITY: "k1"}, writer_cache())
        env = Envelope(writer)

        # -- the two copies -----------------------------------------------------------------
        t0 = time.monotonic()
        with psycopg.connect(args.standby) as sb, psycopg.connect(dsn, autocommit=True) as db:
            sb.execute("SET default_transaction_read_only = on")
            cols = column_ddl(sb)
            idx = [r[0] for r in sb.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'biz' AND tablename = 'emails'")]
            names = [c for c, _ in cols]
            for ext in ("pg_trgm", "unaccent"):
                db.execute(f"CREATE EXTENSION IF NOT EXISTS {ext}")
            for schema in ("s_off", "s_on"):
                db.execute(f"CREATE SCHEMA {schema}")
            db.execute("CREATE TABLE s_off.emails (" + ", ".join(f"{c} {t}" for c, t in cols) + ")")
            on_cols = [(c, "bytea" if c in SEALED else t) for c, t in cols if c not in DROPPED]
            db.execute("CREATE TABLE s_on.emails (" + ", ".join(f"{c} {t}" for c, t in on_cols)
                       + ", access_class int NOT NULL)")
            classes: dict[str, int] = {}
            sealed_n = 0
            # keyset batches by handle (indexed): each statement is short, so the standby's
            # recovery never cancels it; a cancelled batch is read again
            def batches():
                last, left = "", args.limit or None
                while True:
                    n = 50000 if left is None else min(50000, left)
                    for attempt in range(5):
                        try:
                            got = sb.execute(
                                f"SELECT {', '.join(c + '::text' for c in names)} FROM biz.emails "
                                "WHERE handle > %s ORDER BY handle LIMIT %s", (last, n)).fetchall()
                            break
                        except psycopg.errors.SerializationFailure:
                            sb.rollback()
                            time.sleep(2)
                    else:
                        raise SystemExit("the standby cancelled one batch five times")
                    sb.rollback()
                    if not got:
                        return
                    yield from got
                    last = got[-1][pos["handle"]]
                    if left is not None:
                        left -= len(got)
                        if left <= 0:
                            return
            pos = {c: i for i, c in enumerate(names)}
            with db.cursor().copy("COPY s_off.emails FROM STDIN") as off_copy, \
                    psycopg.connect(dsn, autocommit=True) as db2, \
                    db2.cursor().copy("COPY s_on.emails FROM STDIN") as on_copy:
                for row in batches():
                    off_copy.write_row(row)
                    handle = row[pos["handle"]]
                    stamp = row[pos["received_at"]] or row[pos["sent_at"]]
                    month = stamp[:7] if stamp else "1970-01"
                    ac = classes.setdefault(row[pos["audience_keys"]] or "{}", len(classes) + 1)
                    vals = []
                    for c in names:
                        if c in DROPPED:
                            continue
                        v = row[pos[c]]
                        if c in SEALED and v is not None and handle is not None:
                            v = env.seal(Field(SEALED[c], "s_on.emails", c, SCOPE), handle, v,
                                         month, AccessLabel(ac, None))   # config: no handle
                            sealed_n += 1
                        elif c in SEALED:
                            v = None
                        vals.append(v)
                    on_copy.write_row(vals + [ac])
            copy_s = time.monotonic() - t0
            made = 0
            for d in idx:
                if any(re.search(rf"\b{c}\b", d.split(" USING ", 1)[-1]) for c in DROPPED):
                    continue
                for schema in ("s_off", "s_on"):
                    if schema == "s_on" and any(re.search(rf"\b{c}\b", d.split(" USING ", 1)[-1])
                                              for c in SEALED):
                        continue
                    d2 = re.sub(r"INDEX (\S+) ON biz\.emails", lambda m: f"INDEX {m.group(1)}_{schema} "
                                f"ON {schema}.emails", d)
                    try:
                        db.execute(d2)
                        made += 1
                    except psycopg.Error as error:
                        report.setdefault("index_errors", []).append(f"{schema}: {error}"[:200])
            db.execute("VACUUM ANALYZE s_off.emails")
            db.execute("VACUUM ANALYZE s_on.emails")
            rows = db.execute("SELECT count(*) FROM s_off.emails").fetchone()[0]
            sizes = {s: db.execute(f"SELECT pg_total_relation_size('{s}.emails')").fetchone()[0]
                     for s in ("s_off", "s_on")}
        report["copy"] = {"rows": rows, "sealed_values": sealed_n, "access_classes": len(classes),
                          "seconds": round(copy_s, 1), "indexes_made": made, "bytes": sizes,
                          "standby_indexes": len(idx)}

        # -- the service ------------------------------------------------------------------
        from cryptography.hazmat.primitives.asymmetric import rsa
        from crypto_service_bench import make_token, TENANT, AUD, API_APP
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nums = key.public_key().public_numbers()

        def b64i(i: int) -> str:
            return base64.urlsafe_b64encode(i.to_bytes((i.bit_length() + 7) // 8, "big")
                                            ).rstrip(b"=").decode()
        (tmp / "jwks.json").write_text(json.dumps({"keys": [
            {"kty": "RSA", "kid": "bench", "use": "sig", "n": b64i(nums.n), "e": b64i(nums.e)}]}))
        all_ids = "{" + ",".join(map(str, sorted(classes.values()))) + "}"
        (tmp / "doors.json").write_text(json.dumps(
            {OWNER: {"door": {"settings": {"plx.classes": all_ids}}, "full": True}}))
        state = tmp / "state"
        state.mkdir()
        sock = str(tmp / "crypto.sock")
        columns = {c: {"table": "s_on.emails", "column": c, "class": SEALED[c].value,
                       "key": "handle", "handle": None} for c in SEALED}
        cfg = {"socket": sock, "state_dir": str(state), "provider": prov,
               "keystore": {"kind": "pg", "dsn": dsn}, "rows": {"dsn": dsn},
               "entra": {"tenant": TENANT, "audience": AUD, "allowed_callers": [API_APP],
                         "required_scope": "Crypto.Read"},
               "jwks_file": str(tmp / "jwks.json"), "doors_file": str(tmp / "doors.json"),
               "interactive_uids": [os.getuid()], "identities": {},
               "handover_file": str(tmp / "no-handover.json"), "require_mlock": False,
               "full_reader_alert": {"values": 10 ** 12, "window_seconds": 600},
               "columns": columns}
        (tmp / "svc.json").write_text(json.dumps(cfg))
        proc = subprocess.Popen([sys.executable, "-m", "operating.crypto_service.server",
                                 "--config", str(tmp / "svc.json")], cwd=str(ROOT),
                                env=dict(os.environ, PYTHONPATH=str(ROOT)),
                                stdout=subprocess.DEVNULL, stderr=open(tmp / "svc.log", "w"))
        client = CryptoClient(sock)
        while True:
            try:
                client.call({"op": "status"})
                break
            except Exception:  # noqa: BLE001 - not up yet
                if proc.poll() is not None:
                    raise SystemExit("service died: " + (tmp / "svc.log").read_text()[-2000:])
                time.sleep(0.01)
        tok = make_token(key)(OWNER)
        api = psycopg.connect(dsn, autocommit=True)

        def run_off(sql: str) -> list:
            api.execute("SET search_path = s_off")
            return api.execute(sql).fetchall()

        def run_on(sql: str) -> tuple[list, dict]:
            parts = {}
            t = time.perf_counter()
            api.execute("SET search_path = s_on")
            keys = [r[0] for r in api.execute(candidate_sql(sql)).fetchall() if r[0] is not None]
            parts["candidates"] = len(keys)
            parts["candidate_ms"] = (time.perf_counter() - t) * 1000
            t = time.perf_counter()
            opened: dict = {c: {} for c in SEALED}
            for i in range(0, len(keys), 5000):
                got = client.open_batch(tok, [{"columns": list(SEALED), "keys": keys[i:i + 5000]}],
                                        "ask", "e2e bench")
                for c, vals in got["values"].items():
                    opened[c].update(vals)
            parts["open_ms"] = (time.perf_counter() - t) * 1000
            t = time.perf_counter()
            api.execute("BEGIN")
            api.execute("CREATE TEMP TABLE emails (LIKE s_off.emails) ON COMMIT DROP")
            if keys:
                other = [c for c in names if c not in SEALED and c not in DROPPED]
                rows_ = api.execute(f"SELECT {', '.join(c + '::text' for c in other)} FROM s_on.emails WHERE handle = "
                                    "ANY(%s)", (keys,)).fetchall()
                with api.cursor().copy(f"COPY emails ({', '.join(other + list(SEALED))}) "
                                       "FROM STDIN") as cp:
                    hpos = other.index("handle")
                    for r in rows_:
                        h = r[hpos]
                        extra = []
                        for c in SEALED:
                            v = opened[c].get(h)
                            extra.append(None if v is None else v.decode())
                        cp.write_row(list(r) + extra)
            api.execute("SET LOCAL search_path = pg_temp, s_off")
            res = api.execute(sql).fetchall()
            api.execute("COMMIT")
            parts["filter_ms"] = (time.perf_counter() - t) * 1000
            return res, parts

        results = []
        for q in questions:
            sql = q["sql"]
            entry = {"sql": sql[:300], "off_ms": [], "on_ms": [], "same": None}
            try:
                candidate_sql(sql)
                run_off(sql)
            except Exception as error:  # noqa: BLE001 - listed, never dropped
                api.execute("ROLLBACK") if api.info.transaction_status else None
                entry["not_runnable"] = f"{type(error).__name__}: {str(error)[:160]}"
                results.append(entry)
                continue
            for pas in range(args.passes):
                order = ["off", "on"]
                rng.shuffle(order)
                got = {}
                for mode in order:
                    t = time.perf_counter()
                    if mode == "off":
                        got["off"] = run_off(sql)
                    else:
                        got["on"], parts = run_on(sql)
                    ms = (time.perf_counter() - t) * 1000
                    if pas:
                        entry[f"{mode}_ms"].append(ms)
                if pas:
                    entry["parts"] = {k: round(v, 2) if isinstance(v, float) else v
                                      for k, v in parts.items()}
                # as multisets: ORDER BY with ties orders equal keys either way
                same = sorted(map(repr, got["off"])) == sorted(map(repr, got["on"]))
                entry["same"] = same if entry["same"] is None else (entry["same"] and same)
                entry["rows"] = len(got["off"])
            for mode in ("off", "on"):
                xs = entry.pop(f"{mode}_ms")
                entry[f"{mode}_p50_ms"] = round(pct(xs, 50), 2)
            entry["ratio_p50"] = round(entry["on_p50_ms"] / max(entry["off_p50_ms"], 0.001), 2)
            results.append(entry)
            print(json.dumps(entry), file=sys.stderr, flush=True)
        ran = [r for r in results if "not_runnable" not in r]
        report["ask"] = {"questions": len(results), "ran": len(ran),
                         "identical": sum(1 for r in ran if r["same"]),
                         "off_p50_ms": round(pct([r["off_p50_ms"] for r in ran], 50), 2),
                         "off_p90_ms": round(pct([r["off_p50_ms"] for r in ran], 90), 2),
                         "on_p50_ms": round(pct([r["on_p50_ms"] for r in ran], 50), 2),
                         "on_p90_ms": round(pct([r["on_p50_ms"] for r in ran], 90), 2),
                         "items": results}
        a = report["ask"]
        a["ratio_p50"] = round(a["on_p50_ms"] / a["off_p50_ms"], 2)
        a["ratio_p90"] = round(a["on_p90_ms"] / a["off_p90_ms"], 2)

        # -- record pages: one thread's mails --------------------------------------------
        threads = [r[0] for r in api.execute(
            "SELECT thread FROM s_off.emails WHERE thread IS NOT NULL ORDER BY random() LIMIT %s",
            (args.pages,)).fetchall()]
        page_off, page_on, same = [], [], 0
        for pas in range(args.passes):
            for th in threads:
                t = time.perf_counter()
                off = api.execute("SELECT handle, subject, sender, said FROM s_off.emails WHERE "
                                  "thread = %s ORDER BY received_at", (th,)).fetchall()
                a1 = (time.perf_counter() - t) * 1000
                t = time.perf_counter()
                hs = [r[0] for r in api.execute("SELECT handle FROM s_on.emails WHERE thread = %s "
                                                "ORDER BY received_at", (th,)).fetchall()]
                got = client.open_batch(tok, [{"columns": ["subject", "sender", "said"],
                                               "keys": hs}], "page", "e2e page") if hs else \
                    {"values": {}}
                v = got["values"]
                on = [(h, *(v.get(c, {}).get(h, b"").decode() or None
                            for c in ("subject", "sender", "said"))) for h in hs]
                a2 = (time.perf_counter() - t) * 1000
                if pas:
                    page_off.append(a1)
                    page_on.append(a2)
                    same += int([tuple(r) for r in off] == on)
        report["record_pages"] = {
            "n": len(page_off), "identical": same,
            "off_p50_ms": round(pct(page_off, 50), 3), "off_p90_ms": round(pct(page_off, 90), 3),
            "on_p50_ms": round(pct(page_on, 50), 3), "on_p90_ms": round(pct(page_on, 90), 3)}
        rp = report["record_pages"]
        rp["added_p50_ms"] = round(rp["on_p50_ms"] - rp["off_p50_ms"], 3)
        rp["ratio_p50"] = round(rp["on_p50_ms"] / rp["off_p50_ms"], 2)
        rp["ratio_p90"] = round(rp["on_p90_ms"] / rp["off_p90_ms"], 2)
        report["kms_calls"] = emu.calls
        api.close()
        httpd.shutdown()
    finally:
        if proc is not None:
            proc.terminate()
        subprocess.run([str(pg_bin / "pg_ctl"), "-D", str(tmp / "pg"), "-m", "immediate", "stop"],
                       capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)
    (out / "crypto_service_e2e.json").write_text(json.dumps(report, indent=1, default=str))
    print(json.dumps({k: v for k, v in report.items() if k != "ask"}, indent=1, default=str))
    print(json.dumps({k: v for k, v in report["ask"].items() if k != "items"}, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
