#!/usr/bin/env python3
"""PROTOTYPE: open operating/crypto envelopes inside Postgres (plx_aead.c) and compare with a
plaintext column and with pgcrypto encrypt-then-MAC, on a throwaway cluster (initdb in --work,
Unix socket only, removed afterwards). Run on a Spark only, never against a live database.

  python3 tools/crypto_pg_proto/run_proto.py --pg ~/plx-tests/pg --work /path/scratch --rows 100000

Prints one JSON object: counts per query (they must agree), median ms of 3 warm runs, and the
fail-closed checks (no key, tampered value, value moved to another row).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402
from cryptography.hazmat.primitives import padding  # noqa: E402
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402

from operating.crypto import DataClass, DekCache, Envelope, Field, KeyRing, MemoryKeyStore  # noqa: E402
from operating.crypto.local import LOCAL_DEV_FLAG, LocalDevProvider  # noqa: E402

PORT = 55491
WORDS = ("order shipment invoice pallet supplier quote freight customs drum lot "
         "please confirm thanks regards tomorrow delayed received attached").split()


def build(pg: Path, work: Path) -> Path:
    so = work / "plx_aead.so"
    inc = subprocess.check_output([str(pg / "bin/pg_config"), "--includedir-server"], text=True).strip()
    subprocess.check_call(["gcc", "-O2", "-fPIC", "-shared", "-Wall", "-I", inc, "-I", str(pg / "include"),
                           str(Path(__file__).with_name("plx_aead.c")), "-L", str(pg / "lib"),
                           f"-Wl,-rpath,{pg / 'lib'}", "-lcrypto", "-o", str(so)])
    return so


def timed(cur, sql, params=None, runs=3):
    cur.execute(sql, params)
    first = cur.fetchall()
    times = []
    for _ in range(runs):
        t = time.perf_counter()
        cur.execute(sql, params)
        cur.fetchall()
        times.append((time.perf_counter() - t) * 1e3)
    return first, round(statistics.median(times), 1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pg", type=Path, required=True)
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--rows", type=int, default=100_000)
    ap.add_argument("--kb", type=int, default=4)
    ap.add_argument("--scopes", type=int, default=40)
    a = ap.parse_args()
    os.environ[LOCAL_DEV_FLAG] = "1"
    work = a.work
    work.mkdir(parents=True, exist_ok=False)
    out: dict = {"rows": a.rows, "row_KB": a.kb, "scopes": a.scopes}
    try:
        so = build(a.pg, work)
        data = work / "data"
        subprocess.check_call([str(a.pg / "bin/initdb"), "-D", str(data), "-A", "trust", "-U", "proto",
                               "--no-sync", "-E", "UTF8"], stdout=subprocess.DEVNULL)
        subprocess.check_call([str(a.pg / "bin/pg_ctl"), "-D", str(data), "-l", str(work / "pg.log"), "-w",
                               "-o", f"-p {PORT} -k {work} -c listen_addresses='' -c shared_buffers=2GB "
                               "-c log_parameter_max_length=0 -c log_parameter_max_length_on_error=0",
                               "start"], stdout=subprocess.DEVNULL)
        keyfile = LocalDevProvider.create_key_file(work / "dev.json", ["comms-kek", "search-kek"])
        ring = KeyRing(MemoryKeyStore(), LocalDevProvider(keyfile),
                       {DataClass.COMMS: "comms-kek", DataClass.SEARCH: "search-kek"}, DekCache())
        env = Envelope(ring)
        rng = random.Random(7)
        k_enc, k_mac = os.urandom(32), os.urandom(32)
        rows, needles = [], 0
        for i in range(a.rows):
            words = [rng.choice(WORDS) for _ in range(a.kb * 1024 // 7)]
            if i % 100 == 0:
                words[rng.randrange(len(words))] = "Needle-PO100"
                needles += 1
            body = " ".join(words)
            scope = f"mbx-{i % a.scopes:04d}"
            fld = Field(DataClass.COMMS, "biz.emails", "body", scope)
            enc = env.seal(fld, str(i), body, f"2026-{(i // a.scopes) % 2 + 10}")
            iv = os.urandom(16)
            padder = padding.PKCS7(128).padder()
            ct = Cipher(algorithms.AES(k_enc), modes.CBC(iv)).encryptor()
            cbc = ct.update(padder.update(body.encode()) + padder.finalize()) + ct.finalize()
            mac = hmac.new(k_mac, iv + cbc, hashlib.sha256).digest()
            rows.append((i, scope, body, enc, iv, cbc, mac))
        out["needles"] = needles
        with psycopg.connect(host=str(work), port=PORT, user="proto", dbname="postgres", autocommit=True) as c:
            cur = c.cursor()
            cur.execute("CREATE EXTENSION pgcrypto")
            for fn, args, ret in (("plx_crypto_set_keys", "bytea", "int"), ("plx_crypto_clear_keys", "", "void"),
                                  ("plx_open", "bytea, text, text, text, text", "bytea")):
                cur.execute(f"CREATE FUNCTION {fn}({args}) RETURNS {ret} AS '{so}', '{fn}' "
                            f"LANGUAGE C {'STRICT STABLE' if fn == 'plx_open' else 'VOLATILE'} PARALLEL RESTRICTED")
            cur.execute("""CREATE FUNCTION etm_open(ct bytea, iv bytea, mac bytea, ke bytea, km bytea)
                RETURNS bytea LANGUAGE plpgsql STRICT IMMUTABLE AS $$
                BEGIN IF hmac(iv || ct, km, 'sha256') <> mac THEN RAISE EXCEPTION 'etm: mac mismatch'; END IF;
                RETURN decrypt_iv(ct, ke, iv, 'aes-cbc/pad:pkcs'); END $$""")
            cur.execute("CREATE TABLE t (id bigint primary key, scope text, body_plain text, body_enc bytea,"
                        " iv bytea, body_cbc bytea, mac bytea, body_plain_raw text)")
            # body_plain is compressed by TOAST like today's text columns; body_plain_raw is stored
            # uncompressed, like ciphertext (incompressible), so decrypt cost is compared fairly.
            cur.execute("ALTER TABLE t ALTER body_plain_raw SET STORAGE EXTERNAL")
            with cur.copy("COPY t FROM STDIN") as cp:
                for r in rows:
                    cp.write_row((*r, r[2]))
            cur.execute("VACUUM ANALYZE t")
            cur.execute("""CREATE VIEW v AS SELECT id, scope,
                convert_from(plx_open(body_enc, 'biz.emails', 'body', id::text, scope), 'UTF8') AS body FROM t""")
            pack = ring.session_key_pack({r[3][2:18] for r in rows})
            out["session_keys"] = len(pack) // 48
            try:
                cur.execute("SELECT count(*) FROM v WHERE body ILIKE '%needle-po100%'")
                out["no_keys"] = "OPENED (bad)"
            except psycopg.Error as e:
                out["no_keys"] = "refused: " + str(e).splitlines()[0]
            t = time.perf_counter()
            cur.execute("SELECT plx_crypto_set_keys(%s)", (pack,))
            out["set_keys_ms"] = round((time.perf_counter() - t) * 1e3, 2)
            q = {}
            for name, sql, params in (
                ("plaintext_ilike", "SELECT count(*) FROM t WHERE body_plain ILIKE '%needle-po100%'", None),
                ("plaintext_uncompressed_ilike", "SELECT count(*) FROM t WHERE body_plain_raw ILIKE '%needle-po100%'", None),
                ("gcm_ext_ilike", "SELECT count(*) FROM v WHERE body ILIKE '%needle-po100%'", None),
                ("pgcrypto_etm_ilike", "SELECT count(*) FROM t WHERE convert_from(etm_open(body_cbc, iv, mac, %s, %s),"
                 " 'UTF8') ILIKE '%%needle-po100%%'", (k_enc, k_mac)),
                ("plaintext_page50", "SELECT id, body_plain FROM t WHERE id BETWEEN 5000 AND 5049", None),
                ("gcm_ext_page50", "SELECT id, body FROM v WHERE id BETWEEN 5000 AND 5049", None),
                ("gcm_ext_group_by_scope", "SELECT scope, count(*) FROM v WHERE body ILIKE '%delayed%' GROUP BY scope", None),
                ("plaintext_group_by_scope", "SELECT scope, count(*) FROM t WHERE body_plain ILIKE '%delayed%' GROUP BY scope", None),
            ):
                res, ms = timed(cur, sql, params)
                q[name] = {"ms": ms, "result_rows": len(res), "first": res[0][0] if res and name.endswith("ilike") else None}
            cur.execute("SET max_parallel_workers_per_gather = 0")
            _, q["plaintext_ilike_one_core"] = timed(cur, "SELECT count(*) FROM t WHERE body_plain ILIKE '%needle-po100%'")
            out["queries"] = q
            same = cur.execute("SELECT count(*) FROM v JOIN t USING (id) WHERE v.body <> t.body_plain").fetchone()[0]
            out["decrypted_differs_from_plaintext_rows"] = same
            cur.execute("UPDATE t SET body_enc = (SELECT body_enc FROM t WHERE id = 2) WHERE id = 3")
            try:
                cur.execute("SELECT body FROM v WHERE id = 3")
                out["moved_value"] = "OPENED (bad)"
            except psycopg.Error as e:
                out["moved_value"] = "refused: " + str(e).splitlines()[0]
            cur.execute("UPDATE t SET body_enc = overlay(body_enc placing '\\x00'::bytea from 40 for 1) WHERE id = 4")
            try:
                cur.execute("SELECT body FROM v WHERE id = 4")
                out["tampered_value"] = "OPENED (bad)"
            except psycopg.Error as e:
                out["tampered_value"] = "refused: " + str(e).splitlines()[0]
            cur.execute("SELECT plx_crypto_clear_keys()")
            try:
                cur.execute("SELECT body FROM v WHERE id = 10")
                out["after_clear"] = "OPENED (bad)"
            except psycopg.Error as e:
                out["after_clear"] = "refused: " + str(e).splitlines()[0]
        log = (work / "pg.log").read_text(errors="replace")
        out["pg_log_mentions_key_bytes"] = pack[16:48].hex() in log
    finally:
        if (work / "data").exists():
            subprocess.run([str(a.pg / "bin/pg_ctl"), "-D", str(work / "data"), "-m", "fast", "stop"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(work, ignore_errors=True)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
