"""What the identity vault adds to a read: a 50-row page and a 500-row Ask read through the
served-text edge (``card_text.mask_served_in``) with the switch on vs off, the vault in memory and
in a Postgres database (one ``vault.reveal`` round trip), plus the tokenise rate the backfill
needs. Dev key provider, data keys warmed (as the API keeps them); synthetic people only.

    python3 tools/vault_bench.py [--pg] [--rounds 50]

``--pg`` makes a throwaway database on the test cluster (``operating.pg.scratch_db``) with the
vault's roles and DDL, connects as the app role, and drops it all afterwards. Prints JSON.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import statistics
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from operating.tmp import mkdtemp  # noqa: E402

from operating import card_text  # noqa: E402
from operating.crypto import identity  # noqa: E402
from operating.crypto.blind_index import NANP, BlindIndexer  # noqa: E402
from operating.crypto.classes import DataClass  # noqa: E402
from operating.crypto.envelope import Envelope  # noqa: E402
from operating.crypto.keys import KeyRing, MemoryKeyStore  # noqa: E402
from operating.crypto.local import LocalDevProvider  # noqa: E402
from operating.crypto.vault import MemoryVaultStore, TokenVault  # noqa: E402

NAMES = ["name", "email", "manager", "manager_email", "role", "note", "amount", "handle"]


def person_rows(n: int, people: int = 2000) -> list[tuple]:
    return [(f"Person {i % people} Lastname", f"person.{i % people}@example.com",
             f"Manager {i % 40}", f"manager{i % 40}@example.com", "buyer",
             f"order note {i} with some ordinary text of a typical length for a row", i * 1.5,
             f"staff:{i}") for i in range(n)]


def timed(fn, rounds: int) -> dict:
    out = []
    for _ in range(rounds):
        t0 = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t0) * 1000)
    out.sort()
    return {"median_ms": round(statistics.median(out), 3),
            "p95_ms": round(out[max(0, int(len(out) * 0.95) - 1)], 3)}


def bench(store, keystore, rounds: int) -> dict:
    tmp = mkdtemp(prefix="plx-vault-bench-")
    keys = Path(tmp) / "k.json"
    LocalDevProvider.create_key_file(keys, [f"{c.value}-kek" for c in DataClass])
    ring = KeyRing(keystore, LocalDevProvider(keys), {c: f"{c.value}-kek" for c in DataClass})
    vault = TokenVault(Envelope(ring), BlindIndexer(ring.index_root, NANP), store)
    identity.use_vault(vault)
    identity.PENDING_CONSUMERS = ()   # this process only: the bench measures the on path
    out: dict = {}
    os.environ[identity.SWITCH] = "on"
    t0 = time.perf_counter()
    rows = identity.tokenise_rows("biz.staff", NAMES, person_rows(500))
    out["tokenise_first_500_rows_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    fresh = person_rows(10000, people=10000)
    fresh = [(f"New {r[0]}", f"new.{r[1]}", *r[2:]) for r in fresh]
    t0 = time.perf_counter()
    identity.tokenise_rows("biz.staff", NAMES, fresh)
    s = time.perf_counter() - t0
    out["tokenise_10000_new_rows"] = {"s": round(s, 2), "new_values": 20000,
                                      "values_per_s": round(20000 / s)}
    ring.warm()
    plain_rows = person_rows(500)
    for label, n in (("page_50_rows", 50), ("ask_read_500_rows", 500)):
        # today (switch off): the same rows holding names; on: holding tokens
        shapes = {"rows_json": ({"rows": [list(r) for r in rows[:n]]},
                                {"rows": [list(r) for r in plain_rows[:n]]})}
        shapes["tool_result_text"] = tuple(
            {"content": [{"type": "text", "text": json.dumps(p)}]} for p in shapes["rows_json"])
        distinct = len({c for r in rows[:n] for c in (r[0], r[1], r[2], r[3])})
        out[label] = {"distinct_tokens": distinct}

        def on_request(value, cold):
            if cold:
                vault.values.clear()   # this process has opened none of them yet
                card_text._REMEMBERED.clear()
            holder = identity.begin_request()
            identity.note_reader("bench")
            out = card_text.mask_served_in(value)
            identity.end_request(holder)
            return out
        for shape, (tokenised, plain) in shapes.items():
            os.environ[identity.SWITCH] = "on"
            before = store.round_trips
            assert on_request(tokenised, True) == card_text._masked_in(plain)
            assert store.round_trips - before == 1
            cold = timed(lambda: on_request(tokenised, True), rounds)
            before = store.round_trips
            warm = timed(lambda: on_request(tokenised, False), rounds)
            warm["vault_calls"] = store.round_trips - before
            identity.flush_audit()
            os.environ[identity.SWITCH] = "off"
            off = timed(lambda: card_text.mask_served_in(plain), rounds)
            # interleaved rounds (same moment, same caches) for the p50/p90 comparison
            pairs = {"off": [], "on": []}
            for _ in range(rounds):
                for mode, value in (("off", plain), ("on", tokenised)):
                    os.environ[identity.SWITCH] = mode
                    t0 = time.perf_counter()
                    on_request(value, False) if mode == "on" else card_text.mask_served_in(value)
                    pairs[mode].append((time.perf_counter() - t0) * 1000)
            identity.flush_audit()
            for mode in pairs:
                xs = sorted(pairs[mode])
                pairs[mode] = {"p50_ms": round(xs[len(xs) // 2], 3),
                               "p90_ms": round(xs[int(len(xs) * 0.9) - 1], 3)}
            out[label][shape] = {
                "off_today": off, "on_cold": cold, "on_warm": warm, "interleaved": pairs,
                "added_median_ms_cold": round(cold["median_ms"] - off["median_ms"], 3),
                "added_median_ms_warm": round(warm["median_ms"] - off["median_ms"], 3)}
    out["store_round_trips"] = store.round_trips
    out["value_cache"] = {"hits": vault.values.hits, "misses": vault.values.misses}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pg", action="store_true")
    ap.add_argument("--rounds", type=int, default=50)
    a = ap.parse_args()
    os.environ["PLX_CRYPTO_LOCAL_DEV"] = "1"
    result = {"memory": bench(MemoryVaultStore(), MemoryKeyStore(), a.rounds)}
    if a.pg:
        import psycopg
        from operating.crypto import vault_setup
        from operating.crypto.vault_pg import PgKeyStore, PgVaultStore
        from operating.pg import scratch_db
        name, dsn = scratch_db.create_db()
        dsn = scratch_db.superuser_dsn(dsn)
        suffix = uuid.uuid4().hex[:8]
        owner, app = f"vault_owner_b{suffix}", f"vault_app_b{suffix}"
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute(f"CREATE ROLE {owner} NOLOGIN")
                conn.execute(f"CREATE ROLE {app} NOLOGIN")
            vault_setup.apply(dsn, owner, app)
            app_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-c role={app}")
            store, keystore = PgVaultStore(app_dsn), PgKeyStore(app_dsn)
            result["postgres"] = bench(store, keystore, a.rounds)
            store.pool.close()
            keystore.pool.close()
        finally:
            scratch_db.drop_db(name)
            with psycopg.connect(scratch_db.superuser_dsn(scratch_db.admin_dsn()),
                                 autocommit=True) as conn:
                for role in (app, owner):
                    conn.execute(f"DROP ROLE IF EXISTS {role}")
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
