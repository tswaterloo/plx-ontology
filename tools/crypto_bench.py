#!/usr/bin/env python3
"""Microbenchmark of the data-protection library (operating/crypto), one core, no network.

Reports per-operation cost and single-core throughput for seal/open at 1/10/100 KB with a
cached DEK, the cold cost of a DEK unwrap (dev provider in-process, and the fake KMS over
loopback HTTP, which measures our client and signing, not AWS latency), blind-index tokens,
and two read shapes: a page (50 rows x 2 KB over 3 scopes) and an Ask read (500 rows x 10 KB
over 20 scopes and 2 months), warm and cold. Usage: python3 tools/crypto_bench.py [--json]
Run it on a Spark, never on the box.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from operating.tmp import mkdtemp  # noqa: E402
from operating.crypto import BlindIndexer, DataClass, DekCache, Envelope, Field, KeyRing, MemoryKeyStore  # noqa: E402
from operating.crypto import kms_sender  # noqa: E402
from operating.crypto.blind_index import NANP  # noqa: E402
from operating.crypto.kms import AwsKmsProvider, ImdsCredentials  # noqa: E402
from operating.crypto.local import LOCAL_DEV_FLAG, LocalDevProvider  # noqa: E402
from operating.crypto.vault import MemoryVaultStore, TokenVault  # noqa: E402

KEKS = {c: f"{c.value}-kek" for c in DataClass}


def timed(fn, repeat: int) -> float:
    """Median seconds per call over ``repeat`` calls (five rounds)."""
    rounds = []
    for _ in range(5):
        start = time.perf_counter()
        for _ in range(repeat):
            fn()
        rounds.append((time.perf_counter() - start) / repeat)
    return statistics.median(rounds)


def bench(fake_kms) -> dict:
    out: dict = {"python": sys.version.split()[0]}
    try:
        import cryptography
        out["cryptography"] = cryptography.__version__
    except ImportError:
        out["cryptography"] = "missing"
    tmp = Path(mkdtemp(prefix="plx-crypto-bench-"))
    keyfile = LocalDevProvider.create_key_file(tmp / "dev.json", KEKS.values())
    ring = KeyRing(MemoryKeyStore(), LocalDevProvider(keyfile), dict(KEKS), DekCache(ttl_seconds=3600))
    env = Envelope(ring)
    fld = Field(DataClass.COMMS, "biz.emails", "body", "mbx-1")

    sizes = {}
    for kb in (1, 10, 100):
        data = os.urandom(kb * 1024)
        blob = env.seal(fld, "r", data, "2026-11")
        n = {1: 20000, 10: 5000, 100: 500}[kb]
        seal = timed(lambda: env.seal(fld, "r", data, "2026-11"), n)
        opn = timed(lambda: env.open(fld, "r", blob), n)
        sizes[f"{kb}KB"] = {"seal_us": round(seal * 1e6, 2), "open_us": round(opn * 1e6, 2),
                            "seal_per_s": int(1 / seal), "open_per_s": int(1 / opn),
                            "open_MB_s": round(kb / 1024 / opn, 1)}
    out["cached_dek_one_core"] = sizes

    blob = env.seal(fld, "r", b"x" * 1024, "2026-11")
    def cold_local():
        ring.cache.clear()
        env.open(fld, "r", blob)
    out["cold_open_1KB_local_dev_us"] = round(timed(cold_local, 2000) * 1e6, 1)

    if fake_kms is not None:
        os.environ[kms_sender.FAKE_AWS_FLAG] = "1"
        provider = AwsKmsProvider("ca-central-1", ImdsCredentials(base_url=fake_kms.base + "latest/"),
                                  endpoint=fake_kms.base)
        kring = KeyRing(MemoryKeyStore(), provider, dict(KEKS), DekCache(ttl_seconds=3600))
        kenv = Envelope(kring)
        kblob = kenv.seal(fld, "r", b"x" * 1024, "2026-11")
        def cold_kms():
            kring.cache.clear()
            kenv.open(fld, "r", kblob)
        out["cold_open_1KB_fake_kms_loopback_us"] = round(timed(cold_kms, 200) * 1e6, 1)
    stats = ring.cache.stats
    out["cache_counters_after_runs"] = {"hits": stats.hits, "misses": stats.misses,
                                        "unwraps": stats.unwraps, "generated": stats.generated}

    idx = BlindIndexer(ring.index_root, NANP)
    idx.token(DataClass.IDENTITY, "s", "email", "a@b.com")
    tok = {}
    for kind, value in (("email", "Jane.Doe@Example.com"), ("phone", "+1 (519) 555-0123"),
                        ("person_name", "José O'Neil"), ("doc_number", "PO-100109")):
        tok[kind] = round(timed(lambda: idx.token(DataClass.IDENTITY, "s", kind, value), 20000) * 1e6, 2)
    counter = iter(range(10**9))
    tok["new_scope_hkdf_plus_token"] = round(timed(
        lambda: idx.token(DataClass.IDENTITY, f"scope-{next(counter)}", "email", "a@b.com"), 5000) * 1e6, 2)
    out["blind_token_us"] = tok

    def read_shape(provider_ring: KeyRing, rows: int, kb: int, scopes: int, months: int):
        e = Envelope(provider_ring)
        groups: dict[str, list] = {}
        body = os.urandom(kb * 1024)
        for i in range(rows):
            f = Field(DataClass.COMMS, "biz.emails", "body", f"mbx-{i % scopes}")
            groups.setdefault(f.scope, []).append(
                (f, f"m{i}", e.seal(f, f"m{i}", body, f"2026-{(i // scopes) % months + 1:02d}")))
        def read():
            for items in groups.values():
                e.open_many(items[0][0], [(k, b) for _, k, b in items])
        warm = timed(read, 20)
        def cold():
            provider_ring.cache.clear()
            read()
        return {"rows": rows, "row_KB": kb, "distinct_deks": len({b[2:18] for items in groups.values() for _, _, b in items}),
                "warm_ms": round(warm * 1e3, 3), "cold_ms": round(timed(cold, 5) * 1e3, 3)}

    shapes = {"page_50x2KB_3scopes": (50, 2, 3, 1), "ask_read_500x10KB_20scopes_2months": (500, 10, 20, 2)}
    out["read_shapes_local_dev"] = {k: read_shape(ring, *v) for k, v in shapes.items()}
    if fake_kms is not None:
        out["read_shapes_fake_kms"] = {k: read_shape(kring, *v) for k, v in shapes.items()}
        t0 = time.perf_counter()
        warmed = kring.warm()
        out["warm_all_deks_fake_kms"] = {"deks": warmed, "ms": round((time.perf_counter() - t0) * 1e3, 1)}

    vault = TokenVault(env, idx, MemoryVaultStore())
    toks = [vault.tokenize("email", f"person{i}@example.com", "org") for i in range(50)]
    class R:
        reader_id = "bench"
        scopes = ("org",)
    out["vault_detokenize_50_ms"] = round(timed(lambda: vault.detokenize_many(toks, R()), 200) * 1e3, 3)
    out["vault_tokenize_existing_us"] = round(timed(
        lambda: vault.tokenize("email", "person7@example.com", "org"), 5000) * 1e6, 2)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-fake-kms", action="store_true")
    args = parser.parse_args()
    os.environ[LOCAL_DEV_FLAG] = "1"
    if args.no_fake_kms:
        result = bench(None)
    else:
        from operating.tests.crypto_fake_aws import FakeAws
        with FakeAws(KEKS.values()) as fake:
            result = bench(fake)
    print(json.dumps(result, indent=None if args.json else 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
