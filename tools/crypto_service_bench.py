"""Benchmark of the crypto service v2 on a Spark (FINAL-PLAN section 3: before any switch-on).

    deploy/spark/spark_run.sh --sha <sha> --state none --out <dir> -- \\
        python3 tools/crypto_service_bench.py --out <dir> [--emails 300000] [--vectors 300000]

Real data shapes, read-only from the Spark's standby (``postgresql:///plx``): the newest
``--emails`` rows of ``biz.emails`` (subject, body text, sender, mailbox, thread, month, the
row's audience keys -> an access class per distinct pattern) and ``--vectors`` bge-m3 vectors
of ``search.chunks``. Nothing is written to the standby: the copies go into a throwaway Postgres
started here in the run's temp folder (``--pg-bin``), deleted at the end.

Two tables with the same rows and the same indexes: ``plain`` (text) and ``sealed`` (envelopes,
written by the encrypt-only conversion writer under the capture principal). The service runs as
its own process (``operating.crypto_service.server``), the KMS emulator answers with a
5-20 ms round trip, the key cache is the production one (TTL 300 s).

Measured, each query interleaved plain/sealed in random order, the first pass discarded:
* Ask reads: the newest 50 mails of a sender, of a mailbox (subject + body);
* record pages: every mail of one thread (subject + body);
  plain = one statement returning the text; sealed = the same statement returning the keys,
  then one ``open`` of both columns (the service reads the envelopes, checks the door, opens);
  results compared value by value with the plaintext (owner door: all; staff door: its classes);
* throughput (8 callers), cold start (spawn -> first answer, keys warmed), the service's RSS,
  storage (relation sizes and bytes per value), int8-quantised vectors' RSS per vector.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["PLX_CRYPTO_FAKE_AWS"] = "1"

import psycopg  # noqa: E402

from operating.crypto.classes import DataClass  # noqa: E402
from operating.crypto.envelope import AccessLabel, Envelope, Field  # noqa: E402
from operating.crypto_service import kms_emulator, providers  # noqa: E402
from operating.crypto_service.client import CryptoClient  # noqa: E402
from operating.crypto_service.keystore import (EncryptOnlyKeyRing, PgKeyTable,  # noqa: E402
                                               writer_cache)

TENANT, AUD, API_APP = "00000000-0000-0000-0000-00000000bench", "api://plx-crypto", "api-app"
OWNER, STAFF = "oid-owner", "oid-staff"
SCOPE = "all:capture-batch:bench"


def rss_kb(pid: int | str = "self") -> int:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    return -1


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def start_pg(pg_bin: Path, tmp: Path) -> str:
    data, sock = tmp / "pg", tmp / "sock"
    sock.mkdir()
    subprocess.run([str(pg_bin / "initdb"), "-D", str(data), "-A", "trust", "-U", "bench",
                    "--no-sync"], check=True, capture_output=True)
    subprocess.run([str(pg_bin / "pg_ctl"), "-D", str(data), "-l", str(tmp / "pg.log"), "-w",
                    "-o", f"-k {sock} -c listen_addresses='' -p 5499 -c shared_buffers=2GB "
                          "-c fsync=off -c synchronous_commit=off -c max_wal_size=8GB",
                    "start"], check=True, capture_output=True)
    return f"host={sock} port=5499 dbname=postgres user=bench"


def make_token(key) -> callable:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    def token(oid: str) -> str:
        now = int(time.time())
        head = b64(json.dumps({"alg": "RS256", "kid": "bench"}).encode())
        body = b64(json.dumps({"ver": "2.0", "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
                               "tid": TENANT, "aud": AUD, "azp": API_APP, "scp": "Crypto.Read",
                               "oid": oid, "iat": now, "nbf": now, "exp": now + 3500}).encode())
        sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{head}.{body}.{b64(sig)}"
    return token


def load_emails(standby: str, n: int) -> list[tuple]:
    with psycopg.connect(standby) as conn:
        conn.execute("SET default_transaction_read_only = on")
        return conn.execute(
            "SELECT handle, sender, mailbox, thread, sent_at, coalesce(subject, ''), "
            "coalesce(said, ''), coalesce(audience_keys, '{}') FROM biz.emails "
            "WHERE handle IS NOT NULL AND sent_at IS NOT NULL ORDER BY sent_at DESC LIMIT %s",
            (n,)).fetchall()


def build_tables(dsn: str, rows: list[tuple], ring: EncryptOnlyKeyRing) -> dict:
    classes: dict[tuple, int] = {}
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE SCHEMA bench")
        for name, body in (("plain", "subject text, said text"),
                           ("sealed", "subject_enc bytea, said_enc bytea")):
            conn.execute(f"CREATE TABLE bench.{name} (handle text PRIMARY KEY, sender text, "
                         f"mailbox text, thread text, sent_at timestamptz, {body}, "
                         "access_class int NOT NULL)")
        env = Envelope(ring)
        f_subject = Field(DataClass.COMMS, "bench.sealed", "subject_enc", SCOPE)
        f_said = Field(DataClass.COMMS, "bench.sealed", "said_enc", SCOPE)
        t0 = time.monotonic()
        sealed_rows, plain_rows = [], []
        plain_bytes = sealed_bytes = 0
        for handle, sender, mailbox, thread, sent_at, subject, said, keys in rows:
            ac = classes.setdefault(tuple(sorted(keys)), len(classes) + 1)
            month = sent_at.strftime("%Y-%m")
            s1 = env.seal(f_subject, handle, subject, month, AccessLabel(ac, None))
            s2 = env.seal(f_said, handle, said, month, AccessLabel(ac, None))   # config: no handle
            plain_bytes += len(subject.encode()) + len(said.encode())
            sealed_bytes += len(s1) + len(s2)
            plain_rows.append((handle, sender, mailbox, thread, sent_at, subject, said, ac))
            sealed_rows.append((handle, sender, mailbox, thread, sent_at, s1, s2, ac))
        seal_seconds = time.monotonic() - t0
        for name, data in (("plain", plain_rows), ("sealed", sealed_rows)):
            with conn.cursor().copy(f"COPY bench.{name} FROM STDIN") as copy:
                for r in data:
                    copy.write_row(r)
            for col in ("sender", "mailbox"):
                conn.execute(f"CREATE INDEX ON bench.{name} ({col}, sent_at DESC)")
            conn.execute(f"CREATE INDEX ON bench.{name} (thread, sent_at)")
            conn.execute(f"VACUUM ANALYZE bench.{name}")
        sizes = {n: conn.execute(f"SELECT pg_total_relation_size('bench.{n}')").fetchone()[0]
                 for n in ("plain", "sealed")}
        heap = {n: conn.execute(f"SELECT pg_relation_size('bench.{n}')").fetchone()[0]
                for n in ("plain", "sealed")}
        toast = {n: conn.execute(
            "SELECT coalesce(pg_total_relation_size(reltoastrelid), 0) FROM pg_class "
            f"WHERE oid = 'bench.{n}'::regclass").fetchone()[0] for n in ("plain", "sealed")}
    return {"classes": classes, "seal_values_per_s": round(2 * len(rows) / seal_seconds),
            "values": 2 * len(rows), "plain_value_bytes": plain_bytes,
            "sealed_value_bytes": sealed_bytes, "relation_bytes": sizes, "heap_bytes": heap,
            "toast_bytes": toast}


def query_set(dsn: str, n: int, rng: random.Random) -> list[tuple[str, str, tuple]]:
    with psycopg.connect(dsn) as conn:
        senders = [r[0] for r in conn.execute(
            "SELECT sender FROM bench.plain WHERE sender IS NOT NULL ORDER BY random() LIMIT %s",
            (n,)).fetchall()]
        mailboxes = [r[0] for r in conn.execute(
            "SELECT mailbox FROM bench.plain WHERE mailbox IS NOT NULL ORDER BY random() LIMIT %s",
            (n,)).fetchall()]
        threads = [r[0] for r in conn.execute(
            "SELECT thread FROM bench.plain WHERE thread IS NOT NULL ORDER BY random() LIMIT %s",
            (n,)).fetchall()]
    q = [("ask_sender", "sender = %s ORDER BY sent_at DESC, handle LIMIT 50", (s,)) for s in senders]
    q += [("ask_mailbox", "mailbox = %s ORDER BY sent_at DESC, handle LIMIT 50", (m,)) for m in mailboxes]
    q += [("record_page", "thread = %s ORDER BY sent_at, handle", (t,)) for t in threads]
    rng.shuffle(q)
    return q


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--emails", type=int, default=300000)
    ap.add_argument("--vectors", type=int, default=300000)
    ap.add_argument("--queries", type=int, default=150, help="per kind")
    ap.add_argument("--passes", type=int, default=3)
    ap.add_argument("--standby", default="postgresql:///plx")
    ap.add_argument("--pg-bin", default=str(Path.home() / "plx-tests" / "pg" / "bin"))
    ap.add_argument("--latency", default="0.005,0.020")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(1210)
    report: dict = {"label": "isolated-fixture benchmark on a Spark copy (standby rows, local KMS "
                             "emulator); not live", "args": vars(args)}
    tmp = Path(tempfile.mkdtemp(prefix="crypto-bench-"))  # tmp-lint: bench scratch, removed in the finally below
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

        t0 = time.monotonic()
        rows = load_emails(args.standby, args.emails)
        report["read_standby_seconds"] = round(time.monotonic() - t0, 1)
        capture = providers.kms_provider({**prov, "credentials_file": creds["plx-capture"]})
        writer = EncryptOnlyKeyRing(store, providers.ClassMonthContext(capture),
                                    {DataClass.COMMS: "k1"}, writer_cache())
        built = build_tables(dsn, rows, writer)
        classes = built.pop("classes")
        report["data"] = {"emails": len(rows), "access_classes": len(classes),
                          "months": len({r[4].strftime("%Y-%m") for r in rows})}
        report["storage"] = {**built, "overhead_bytes_per_value": round(
            (built["sealed_value_bytes"] - built["plain_value_bytes"]) / built["values"], 1),
            "relation_ratio": round(built["relation_bytes"]["sealed"]
                                    / built["relation_bytes"]["plain"], 3)}
        del rows

        # doors: the owner holds every class; a staff door holds a random 30% of them
        all_ids = sorted(classes.values())
        staff_ids = sorted(rng.sample(all_ids, max(1, len(all_ids) * 3 // 10)))

        def arr(xs):
            return "{" + ",".join(map(str, xs)) + "}"
        doors = {OWNER: {"door": {"settings": {"plx.classes": arr(all_ids)}}, "full": True},
                 STAFF: {"door": {"settings": {"plx.classes": arr(staff_ids)}}}}
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nums = key.public_key().public_numbers()

        def b64i(i: int) -> str:
            return base64.urlsafe_b64encode(i.to_bytes((i.bit_length() + 7) // 8, "big")
                                            ).rstrip(b"=").decode()
        (tmp / "jwks.json").write_text(json.dumps({"keys": [
            {"kty": "RSA", "kid": "bench", "use": "sig", "n": b64i(nums.n), "e": b64i(nums.e)}]}))
        (tmp / "doors.json").write_text(json.dumps(doors))
        state = tmp / "state"
        state.mkdir()
        sock = str(tmp / "crypto.sock")
        cfg = {"socket": sock, "state_dir": str(state), "provider": prov,
               "keystore": {"kind": "pg", "dsn": dsn}, "rows": {"dsn": dsn},
               "entra": {"tenant": TENANT, "audience": AUD, "allowed_callers": [API_APP],
                         "required_scope": "Crypto.Read"},
               "jwks_file": str(tmp / "jwks.json"), "doors_file": str(tmp / "doors.json"),
               "interactive_uids": [os.getuid()], "identities": {},
               "handover_file": str(tmp / "no-handover.json"),
               "require_mlock": False, "dek_ttl_seconds": 300,
               "full_reader_alert": {"values": 10 ** 9, "window_seconds": 600},
               "columns": {c: {"table": "bench.sealed", "column": f"{c}_enc", "class": "comms",
                               "key": "handle", "handle": None} for c in ("subject", "said")}}
        (tmp / "svc.json").write_text(json.dumps(cfg))
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        t0 = time.monotonic()
        proc = subprocess.Popen([sys.executable, "-m", "operating.crypto_service.server",
                                 "--config", str(tmp / "svc.json")], env=env, cwd=str(ROOT),
                                stdout=subprocess.DEVNULL, stderr=open(tmp / "svc.log", "w"))
        client = CryptoClient(sock)
        while True:
            try:
                status = client.call({"op": "status"})
                break
            except Exception:  # noqa: BLE001 - not up yet
                if proc.poll() is not None:
                    raise SystemExit("service died: " + (tmp / "svc.log").read_text()[-2000:])
                time.sleep(0.01)
        report["cold_start"] = {"seconds_to_first_answer": round(time.monotonic() - t0, 3),
                                "data_keys_warmed": status["cache"]["unwraps"],
                                "kms_latency_s": [lo, hi], "hardening": status["hardening"]}
        token = make_token(key)
        tok = {OWNER: token(OWNER), STAFF: token(STAFF)}

        queries = query_set(dsn, args.queries, rng)
        api = psycopg.connect(dsn, autocommit=True)
        times: dict[tuple[str, str, str], list[float]] = {}
        mismatches = 0
        checked = 0
        staff_set = set(staff_ids)
        for pas in range(args.passes):
            for kind, where, params in queries:
                for who in (OWNER, STAFF):
                    order = ["plain", "sealed"]
                    rng.shuffle(order)
                    got = {}
                    for path in order:
                        t = time.perf_counter()
                        if path == "plain":
                            res = api.execute("SELECT handle, subject, said, access_class FROM "
                                              f"bench.plain WHERE {where}", params).fetchall()
                            if who == STAFF:
                                res = [r for r in res if r[3] in staff_set]
                            val = {r[0]: (r[1], r[2]) for r in res}
                        else:
                            hs = [r[0] for r in api.execute(
                                f"SELECT handle FROM bench.sealed WHERE {where}", params).fetchall()]
                            val = {}
                            if hs:
                                ans = client.open_batch(tok[who], [{"columns": ["subject", "said"],
                                                                    "keys": hs}], "bench", "bench")
                                s, b = ans["values"]["subject"], ans["values"]["said"]
                                val = {h: (s[h].decode(), b[h].decode()) for h in s}
                        elapsed = time.perf_counter() - t
                        got[path] = val
                        if pas > 0:
                            times.setdefault((kind, who, path), []).append(elapsed * 1000)
                    checked += 1
                    mismatches += int(got["plain"] != got["sealed"])
        report["identical_results"] = {"compared": checked, "mismatched": mismatches}
        lat = {}
        for kind in ("ask_sender", "ask_mailbox", "record_page"):
            for who in (OWNER, STAFF):
                p, s = times[(kind, who, "plain")], times[(kind, who, "sealed")]
                row = {"n": len(p), "plain_p50_ms": round(pct(p, 50), 2),
                       "plain_p90_ms": round(pct(p, 90), 2), "sealed_p50_ms": round(pct(s, 50), 2),
                       "sealed_p90_ms": round(pct(s, 90), 2)}
                row["p50_ratio"] = round(row["sealed_p50_ms"] / row["plain_p50_ms"], 3)
                row["p90_ratio"] = round(row["sealed_p90_ms"] / row["plain_p90_ms"], 3)
                row["added_p50_ms"] = round(row["sealed_p50_ms"] - row["plain_p50_ms"], 2)
                lat[f"{kind}:{'owner' if who == OWNER else 'staff'}"] = row
        report["latency"] = lat
        worst50 = max(r["p50_ratio"] for r in lat.values())
        worst90 = max(r["p90_ratio"] for r in lat.values())
        report["bars"] = {
            "plan_p50_lt_1.10": worst50 < 1.10, "plan_p90_lt_1.25": worst90 < 1.25,
            "owner_no_slower_p50": worst50 <= 1.0, "owner_no_slower_p90": worst90 <= 1.0,
            "worst_p50_ratio": worst50, "worst_p90_ratio": worst90}

        # throughput: 8 callers, record pages as the owner, 15 s
        pages = [q for q in queries if q[0] == "record_page"]
        stop = time.monotonic() + 15
        done = [0, 0]
        lock = threading.Lock()

        def caller() -> None:
            conn = psycopg.connect(dsn, autocommit=True)
            r = random.Random(threading.get_ident())
            while time.monotonic() < stop:
                _k, where, params = r.choice(pages)
                hs = [x[0] for x in conn.execute(f"SELECT handle FROM bench.sealed WHERE {where}",
                                                 params).fetchall()]
                if hs:
                    ans = client.open_batch(tok[OWNER], [{"columns": ["subject", "said"],
                                                          "keys": hs}], "bench", "bench")
                    with lock:
                        done[0] += 1
                        done[1] += sum(len(v) for v in ans["values"].values())
        th = [threading.Thread(target=caller) for _ in range(8)]
        for t in th:
            t.start()
        for t in th:
            t.join()
        report["throughput_8_callers"] = {"requests_per_s": round(done[0] / 15, 1),
                                          "values_per_s": round(done[1] / 15, 1)}
        report["service_rss_mb"] = round(rss_kb(proc.pid) / 1024, 1)
        proc.terminate()
        proc.wait(timeout=30)
        api.close()

        # int8 vectors: RSS per vector in a fresh process (measured at --vectors, extrapolated)
        code = ("import sys,json,numpy as np,psycopg\n"
                "def rss():\n"
                " return int([l for l in open('/proc/self/status') if l.startswith('VmRSS')][0].split()[1])\n"
                "n=int(sys.argv[2]);c=psycopg.connect(sys.argv[1]);cur=c.cursor(name='v')\n"
                "cur.itersize=5000;cur.execute('SELECT embedding::text FROM search.chunks "
                "WHERE embedding IS NOT NULL LIMIT %s',(n,))\n"
                "base=rss();q=np.empty((n,1024),np.int8);sc=np.empty(n,np.float32);i=0\n"
                "for (t,) in cur:\n"
                " v=np.array(t[1:-1].split(','),dtype=np.float32);m=float(np.abs(v).max()) or 1.0\n"
                " q[i]=np.round(v/m*127).astype(np.int8);sc[i]=m/127;i+=1\n"
                "q=q[:i].copy();sc=sc[:i].copy();import gc;gc.collect();after=rss()\n"
                "tot=c.execute('SELECT reltuples::bigint FROM pg_class WHERE oid=%s::regclass',"
                "('search.chunks',)).fetchone()[0]\n"
                "print(json.dumps({'vectors':i,'array_bytes_per_vector':round((q.nbytes+sc.nbytes)/max(i,1),1),'rss_added_mb':round((after-base)/1024,1),"
                "'bytes_per_vector':round((after-base)*1024/max(i,1),1),'corpus_rows':tot,"
                "'extrapolated_corpus_gb_rss':round((after-base)*1024/max(i,1)*tot/1e9,2),'extrapolated_corpus_gb_arrays':round((q.nbytes+sc.nbytes)/max(i,1)*tot/1e9,2)}))\n")
        got = subprocess.run([sys.executable, "-c", code, args.standby, str(args.vectors)],
                             capture_output=True, text=True, timeout=3600)
        report["int8_vectors"] = (json.loads(got.stdout.strip().splitlines()[-1])
                                  if got.returncode == 0 else {"error": got.stderr[-800:]})
        report["kms_calls"] = emu.calls
        httpd.shutdown()
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
        subprocess.run([str(pg_bin / "pg_ctl"), "-D", str(tmp / "pg"), "-m", "immediate", "stop"],
                       capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)
    (out / "crypto_service_bench.json").write_text(json.dumps(report, indent=1, default=str))
    print(json.dumps(report, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
