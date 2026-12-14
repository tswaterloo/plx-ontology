"""Blind-index beacons sized per column (FINAL-PLAN L3; AWS Database Encryption SDK "choosing a
beacon length", CipherSweet's planner): a beacon is the HMAC of the normalised value truncated
to ``bits``, so each bucket holds about ``population / 2**bits`` distinct values.

Rule: 2 <= expected collisions < sqrt(population), i.e. sqrt(N) < 2**bits <= N/2; the longest
such length is taken (fewest values to decrypt per lookup at the minimum privacy the rule
allows). A column whose population admits no length (N < 8) gets no beacon. A value much more
frequent than a bucket's expected row count (a hot value) is spread over ``partitions``
buckets: each write picks one at random, a lookup computes all of them.

The DB returns the rows of the lookup's buckets; the service decrypts them and keeps only the
exact matches the reader may see (``server`` op ``find_equal``). Residual, stated: whoever can
inject a record AND read the database learns which ~k-value bucket a value falls in.

Never on sender or recipient addresses: ``ADDRESS_KINDS`` are refused, and the vault's match
column is counted without its email rows (``only_where``).

    python3 -m operating.crypto_service.beacons plan --dsn D [--out table.json]

reads populations with read-only counts (one statement per column, on a standby) and prints the
table: per column population, rows, hottest value's rows, bits, expected bucket size,
partitions. A column whose count fails is listed with its error, never left out.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import hashlib
import hmac
import json
import math
import secrets
import struct
import sys
import time
from typing import Any, Iterable, Optional, Sequence

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ADDRESS_KINDS = ("email", "email_address", "sender", "recipient")
# Every lookup computes all of a column's partitions (one bucket each), so the partition count
# is how many buckets each lookup touches; the AWS Database Encryption SDK allows at most 255.
# A value hotter than that is still spread 255 ways and its residual frequency is reported.
MAX_PARTITIONS = 255
_SALT = b"plx-beacon-v1"


class BeaconRefused(ValueError):
    pass


@dataclass(frozen=True)
class Column:
    table: str
    column: str
    kind: str
    only_where: Optional[str] = None
    database: str = "plx"


@dataclass
class Plan:
    table: str
    column: str
    kind: str
    rows: Optional[int]
    population: Optional[int]
    top_rows: Optional[int]
    bits: Optional[int]
    expected_values_per_bucket: Optional[float]
    expected_rows_per_bucket: Optional[float]
    partitions: Optional[int]
    status: str
    seconds: Optional[float] = None


def bits_for(population: int) -> Optional[int]:
    """The longest length with 2 <= population / 2**bits < sqrt(population), or None."""
    if population < 1:
        return None
    for bits in range(max(0, int(math.log2(population))), 0, -1):
        expected = population / 2 ** bits
        if 2 <= expected < math.sqrt(population):
            return bits
        if expected >= math.sqrt(population):
            break
    return None


def size(col: Column, rows: int, population: int, top_rows: int) -> Plan:
    if col.kind in ADDRESS_KINDS:
        raise BeaconRefused(f"no beacon on addresses ({col.table}.{col.column})")
    bits = bits_for(population)
    if bits is None:
        return Plan(col.table, col.column, col.kind, rows, population, top_rows, None, None,
                    None, None, "no_beacon: population too small for the rule")
    per_bucket_rows = rows / 2 ** bits
    want = max(1, math.ceil(top_rows / per_bucket_rows)) if per_bucket_rows else 1
    partitions = min(want, MAX_PARTITIONS)
    status = "sized" if want <= MAX_PARTITIONS else (
        f"sized: hottest value spans {want} buckets' rows, spread over {MAX_PARTITIONS} "
        "(its frequency still shows)")
    return Plan(col.table, col.column, col.kind, rows, population, top_rows, bits,
                population / 2 ** bits, per_bucket_rows, partitions, status)


class Beacons:
    """Buckets of values under keys derived from the blind-index root (class ``search``)."""

    def __init__(self, root: bytes):
        self._root = root
        self._keys: dict[tuple[str, str], bytes] = {}

    def _key(self, table: str, column: str) -> bytes:
        slot = (table, column)
        key = self._keys.get(slot)
        if key is None:
            info = struct.pack(">I", len(table)) + table.encode() + column.encode()
            key = self._keys[slot] = HKDF(hashes.SHA256(), 32, _SALT, info).derive(self._root)
        return key

    def bucket(self, table: str, column: str, normal: str, bits: int, partition: int = 0) -> int:
        mac = hmac.new(self._key(table, column), normal.encode("utf-8") + b"\x00"
                       + struct.pack(">I", partition), hashlib.sha256).digest()
        return int.from_bytes(mac[:8], "big") >> (64 - bits)

    def write(self, plan: Plan, normal: str) -> int:
        """The bucket a new row is stored under (a random partition of the value's)."""
        if plan.bits is None:
            raise BeaconRefused("column has no beacon")
        return self.bucket(plan.table, plan.column, normal, plan.bits,
                           secrets.randbelow(plan.partitions or 1))

    def lookup(self, plan: Plan, normal: str) -> list[int]:
        if plan.bits is None:
            raise BeaconRefused("column has no beacon")
        return sorted({self.bucket(plan.table, plan.column, normal, plan.bits, p)
                       for p in range(plan.partitions or 1)})


def columns_from_manifest(manifest: Any) -> list[Column]:
    """Every ``blind_index`` column of the coverage manifest (``operating/crypto/coverage.json``).
    The vault's match column is counted without its email rows."""
    out = []
    for table, entry in sorted(manifest.get("tables", {}).items()):
        for column, spec in sorted((entry.get("blind_index") or {}).items()):
            only = (spec or {}).get("only_where")
            if table == "vault.entries" and column == "match":
                only = "{t}.kind <> 'email'"
            out.append(Column(table, column, str((spec or {}).get("kind") or ""),
                              only.replace("{t}", "t") if only else None,
                              entry.get("db", "plx")))
    return out


def measure(conn: Any, col: Column) -> tuple[int, int, int]:
    """(rows with a value, distinct values, rows of the most frequent value): read-only."""
    where = f"t.{col.column} IS NOT NULL" + (f" AND ({col.only_where})" if col.only_where else "")
    rows, population, top = conn.execute(
        f"SELECT coalesce(sum(n), 0), count(*), coalesce(max(n), 0) FROM ("
        f"SELECT count(*) AS n FROM {col.table} t WHERE {where} GROUP BY t.{col.column}) g"
    ).fetchone()
    return int(rows), int(population), int(top)


def plan_all(connect: Any, cols: Sequence[Column]) -> list[Plan]:
    out = []
    for col in cols:
        if col.kind in ADDRESS_KINDS:
            out.append(Plan(col.table, col.column, col.kind, None, None, None, None, None, None,
                            None, "refused: address column"))
            continue
        start = time.monotonic()
        try:
            conn = connect(col.database)
            rows, population, top = measure(conn, col)
            plan = size(col, rows, population, top)
        except Exception as error:  # noqa: BLE001 - listed with its error, never dropped
            plan = Plan(col.table, col.column, col.kind, None, None, None, None, None, None,
                        None, f"not_measured: {type(error).__name__}: {str(error)[:160]}")
        plan.seconds = round(time.monotonic() - start, 1)
        out.append(plan)
        print(json.dumps(asdict(plan)), file=sys.stderr, flush=True)
    return out


def main(argv: Optional[Iterable[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--dsn", required=True, help="database DSN; the db name is replaced per column")
    p.add_argument("--out")
    args = ap.parse_args(list(argv) if argv is not None else None)
    import psycopg
    from operating.crypto.coverage import MANIFEST_PATH
    manifest = json.loads(MANIFEST_PATH.read_text("utf-8"))
    conns: dict[str, Any] = {}

    def connect(db: str) -> Any:
        if db not in conns:
            conns[db] = psycopg.connect(args.dsn.replace("/plx", "/" + db) if db != "plx"
                                        else args.dsn, autocommit=True)
            conns[db].execute("SET default_transaction_read_only = on")
        return conns[db]
    plans = [asdict(p) for p in plan_all(connect, columns_from_manifest(manifest))]
    text = json.dumps({"rule": "2 <= population/2**bits < sqrt(population)", "columns": plans},
                      indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
