"""End-to-end read time for the first switch-on set (``reads.SEALED_COLUMNS``: identity columns
no Ask statement filters), crypto service off vs on, on a Spark copy.

    deploy/spark/spark_run.sh --sha <sha> --state none --ship <ask.json> --out <dir> -- \\
        python3 tools/crypto_service_identity_bench.py --questions <ask.json> --out <dir>

``biz.customers``, ``biz.sales_orders``, ``biz.staff`` and ``biz.suppliers`` are copied read-only
from the Spark's standby into a throwaway Postgres twice, with the standby's indexes: ``s_off``
as today, ``s_on`` with the sealed set as envelopes (encrypt-only writer, KMS emulator at
5-20 ms). The service runs as its own process with the TEMPORARY session identity.

Measured, 3 passes (first discarded), off/on interleaved in random order, as the owner:
* pages: the app's own page statements (``operating.page_reads.QUERIES``: ``customer_accounts``
  for 150 accounts, ``late_order_list``), on = the statement on ``s_on`` + the app's hook
  (``reads.open_page_reads``: one round trip a page);
* the real Ask statements given (single table, reading the sealed set), on = the statement
  with ``handle`` selected too (Ask SQL is not wired: this is the cost it would have) + the
  same hook. Results compared value by value.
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

from crypto_service_bench import pct, start_pg, TENANT, AUD, API_APP  # noqa: E402
from operating.crypto.classes import DataClass  # noqa: E402
from operating.crypto.envelope import AccessLabel, Envelope, Field  # noqa: E402
from operating.crypto_service import kms_emulator, providers, reads  # noqa: E402
from operating.crypto_service.keystore import EncryptOnlyKeyRing, PgKeyTable, writer_cache  # noqa: E402

TABLES = ("customers", "sales_orders", "staff", "suppliers")
SCOPE = "all:capture-batch:identity-bench"
OWNER = "oid-owner"


class Actor:
    class session:   # noqa: N801 - the shape reads.SessionIdentity reads
        email = "owner@example.test"

        class employee:   # noqa: N801
            object_id = OWNER


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--questions", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--standby", default="postgresql:///plx")
    ap.add_argument("--pg-bin", default=str(Path.home() / "plx-tests" / "pg" / "bin"))
    ap.add_argument("--latency", default="0.005,0.020")
    ap.add_argument("--passes", type=int, default=3)
    ap.add_argument("--accounts", type=int, default=150)
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(1210)
    questions = json.loads(Path(args.questions).read_text())
    report: dict = {"label": "isolated-fixture: Spark copy (standby), local KMS emulator; not live",
                    "sealed": sorted(f"{v}.{c}" for v, c in reads.SEALED_COLUMNS)}
    tmp = Path(tempfile.mkdtemp(prefix="crypto-id-"))  # tmp-lint: bench scratch, removed in the finally below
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
        env = Envelope(EncryptOnlyKeyRing(store, providers.ClassMonthContext(providers.kms_provider(
            {**prov, "credentials_file": creds["plx-capture"]})), {DataClass.IDENTITY: "k1"},
            writer_cache()))
        month = time.strftime("%Y-%m")
        classes: set[int] = set()
        t0 = time.monotonic()
        with psycopg.connect(args.standby) as sb, psycopg.connect(dsn, autocommit=True) as db:
            sb.execute("SET default_transaction_read_only = on")
            for ext in ("pg_trgm", "unaccent"):
                db.execute(f"CREATE EXTENSION IF NOT EXISTS {ext}")
            for schema in ("s_off", "s_on"):
                db.execute(f"CREATE SCHEMA {schema}")
            copied = {}
            for t in TABLES:
                cols = sb.execute(
                    "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                    "WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                    "ORDER BY a.attnum", (f"biz.{t}",)).fetchall()
                names = [c for c, _ in cols]
                sealed = [c for c in names if (t, c) in reads.SEALED_COLUMNS]
                db.execute(f"CREATE TABLE s_off.{t} (" + ", ".join(f"{c} {ty}" for c, ty in cols) + ")")
                db.execute(f"CREATE TABLE s_on.{t} (" + ", ".join(
                    f"{c} {'bytea' if c in sealed else ty}" for c, ty in cols) + ")")
                rows = sb.execute(f"SELECT {', '.join(c + '::text' for c in names)} FROM biz.{t}"
                                  ).fetchall()
                hpos, apos = names.index("handle"), names.index("access_class")
                with db.cursor().copy(f"COPY s_off.{t} FROM STDIN") as cp:
                    for r in rows:
                        cp.write_row(r)
                with db.cursor().copy(f"COPY s_on.{t} FROM STDIN") as cp:
                    for r in rows:
                        r = list(r)
                        if r[apos] is not None:
                            classes.add(int(r[apos]))
                        for c in sealed:
                            i = names.index(c)
                            if r[i] is not None and r[hpos] is not None:
                                r[i] = env.seal(Field(DataClass.IDENTITY, f"s_on.{t}", c, SCOPE),
                                                r[hpos], r[i], month, AccessLabel(
                                                    None if r[apos] is None else int(r[apos]),
                                                    None))   # the service reads no handle here
                        cp.write_row(r)
                for (d,) in sb.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = 'biz' "
                                       "AND tablename = %s", (t,)).fetchall():
                    body = d.split(" USING ", 1)[-1]
                    for schema in ("s_off", "s_on"):
                        if schema == "s_on" and any(re.search(rf"\b{c}\b", body) for c in sealed):
                            continue
                        try:
                            db.execute(re.sub(rf"INDEX (\S+) ON biz\.{t}\b",
                                              lambda m: f"INDEX {m.group(1)}_{schema} ON {schema}.{t}", d))
                        except psycopg.Error as error:
                            report.setdefault("index_errors", []).append(str(error)[:160])
                for schema in ("s_off", "s_on"):   # the guarded view's own column
                    db.execute(f"ALTER TABLE {schema}.{t} ADD COLUMN withheld text[]")
                db.execute(f"ANALYZE s_off.{t}")
                db.execute(f"ANALYZE s_on.{t}")
                copied[t] = {"rows": len(rows), "sealed_columns": sealed}
        report["copy"] = {"tables": copied, "seconds": round(time.monotonic() - t0, 1)}

        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nums = key.public_key().public_numbers()

        def b64i(i: int) -> str:
            return base64.urlsafe_b64encode(i.to_bytes((i.bit_length() + 7) // 8, "big")
                                            ).rstrip(b"=").decode()
        (tmp / "jwks.json").write_text(json.dumps({"keys": [
            {"kty": "RSA", "kid": "bench", "use": "sig", "n": b64i(nums.n), "e": b64i(nums.e)}]}))
        (tmp / "doors.json").write_text(json.dumps({OWNER: {"door": {"settings": {
            "plx.classes": "{" + ",".join(map(str, sorted(classes))) + "}"}}, "full": True}}))
        state = tmp / "state"
        state.mkdir()
        sock = str(tmp / "crypto.sock")
        cfg = {"socket": sock, "state_dir": str(state), "provider": prov,
               "keystore": {"kind": "pg", "dsn": dsn}, "rows": {"dsn": dsn},
               "entra": {"tenant": TENANT, "audience": AUD, "allowed_callers": [API_APP],
                         "required_scope": "Crypto.Read"},
               "jwks_file": str(tmp / "jwks.json"), "doors_file": str(tmp / "doors.json"),
               "interactive_uids": [os.getuid()], "identities": {}, "session_identity": True,
               "handover_file": str(tmp / "no-handover.json"), "require_mlock": False,
               "full_reader_alert": {"values": 10 ** 12, "window_seconds": 600},
               "columns": {f"{v}.{c}": {"table": f"s_on.{v}", "column": c, "class": "identity",
                                        "key": "handle", "handle": None}
                           for v, c in reads.SEALED_COLUMNS}}
        (tmp / "svc.json").write_text(json.dumps(cfg))
        proc = subprocess.Popen([sys.executable, "-m", "operating.crypto_service.server",
                                 "--config", str(tmp / "svc.json")], cwd=str(ROOT),
                                env=dict(os.environ, PYTHONPATH=str(ROOT)),
                                stdout=subprocess.DEVNULL, stderr=open(tmp / "svc.log", "w"))
        sealed_reads = reads.SealedReads(reads.SessionIdentity(), socket_path=sock)
        while True:
            try:
                sealed_reads.client.call({"op": "status"})
                break
            except Exception:  # noqa: BLE001 - not up yet
                if proc.poll() is not None:
                    raise SystemExit("service died: " + (tmp / "svc.log").read_text()[-2000:])
                time.sleep(0.01)
        environ = {reads.SWITCH: "on", reads.CLASSES_ENV: "identity"}
        api = psycopg.connect(dsn, autocommit=True)

        def read(schema: str, name: str, sql: str, params: dict, view: str) -> list:
            api.execute(f"SET search_path = {schema}")
            # never a prepared plan: the same text reads text off and bytea on
            cur = api.execute(sql, params or None, prepare=False)
            got = {name: {"columns": [d.name for d in cur.description],
                          "rows": [list(r) for r in cur.fetchall()]}}
            if schema == "s_on":
                held = reads.open_page_reads(got, {name: view}, Actor(), sealed_reads, environ)
                if held:
                    raise SystemExit(f"withheld for the owner: {held}")
            return got[name]["rows"]

        from operating import page_reads
        accounts = [r[0] for r in api.execute(
            "SELECT handle FROM s_off.customers ORDER BY random() LIMIT %s",
            (args.accounts,)).fetchall()]
        jobs = [("page:customer_accounts", page_reads.QUERIES["customer_accounts"],
                 {"handle": h, "chain": ""}) for h in accounts]
        lol = page_reads.QUERIES["late_order_list"]
        jobs += [("page:late_order_list", lol, {"limit": 100, "offset": off})
                 for off in range(0, 1000, 100)]
        for q in questions:
            sql = q["sql"]
            if not re.search(r"\bhandle\b", sql.split(" FROM ", 1)[0], re.I):
                sql = re.sub(r"^SELECT\s+", "SELECT handle, ", sql, count=1, flags=re.I)
            jobs.append((f"ask:{q['at']}", None, {"sql": sql, "view": q["view"]}))
        times: dict[str, dict[str, list[float]]] = {}
        mismatch, compared, failed = [], 0, {}
        for pas in range(args.passes):
            for name, q, params in jobs:
                order = ["s_off", "s_on"]
                rng.shuffle(order)
                got = {}
                for schema in order:
                    t = time.perf_counter()
                    try:
                        if q is None:
                            got[schema] = read(schema, name, params["sql"], {}, params["view"])
                        else:
                            got[schema] = read(schema, name, q.text(), params, q.view())
                    except psycopg.Error as error:
                        failed[name] = f"{type(error).__name__}: {str(error)[:120]}"
                        break
                    ms = (time.perf_counter() - t) * 1000
                    if pas:
                        times.setdefault(name, {}
                                         ).setdefault(schema, []).append(ms)
                if len(got) == 2:
                    compared += 1
                    if sorted(map(repr, got["s_off"])) != sorted(map(repr, got["s_on"])):
                        mismatch.append(name)
        report["identical"] = {"compared": compared, "mismatched": sorted(set(mismatch)),
                               "failed": failed}

        def stats(offs: list[float], ons: list[float]) -> dict:
            r = {"n": len(offs), "off_p50_ms": round(pct(offs, 50), 2),
                 "off_p90_ms": round(pct(offs, 90), 2), "on_p50_ms": round(pct(ons, 50), 2),
                 "on_p90_ms": round(pct(ons, 90), 2)}
            r["p50_ratio"] = round(r["on_p50_ms"] / r["off_p50_ms"], 2)
            r["p90_ratio"] = round(r["on_p90_ms"] / r["off_p90_ms"], 2)
            r["added_p50_ms"] = round(r["on_p50_ms"] - r["off_p50_ms"], 2)
            return r
        report["pages"] = {k: stats(v["s_off"], v["s_on"]) for k, v in times.items()
                           if k.startswith("page")}
        asks = {k: v for k, v in times.items() if k.startswith("ask:")}
        per_q_off = [pct(v["s_off"], 50) for v in asks.values()]
        per_q_on = [pct(v["s_on"], 50) for v in asks.values()]
        report["ask"] = stats(per_q_off, per_q_on) if asks else {}
        report["ask"]["questions"] = len(asks)
        report["kms_calls"] = emu.calls
        api.close()
        httpd.shutdown()
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
        subprocess.run([str(pg_bin / "pg_ctl"), "-D", str(tmp / "pg"), "-m", "immediate", "stop"],
                       capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)
    (out / "crypto_service_identity.json").write_text(json.dumps(report, indent=1, default=str))
    print(json.dumps(report, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
