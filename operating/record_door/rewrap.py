"""Move the record door's data keys from the interim local key to KMS (once the Crypto
account's K1/K2 exist). Every key-table row wrapped by the interim key (``interim:`` or
``interim-capture:``) is unwrapped by the interim provider and wrapped again by KMS Encrypt
under the SAME context {class, month, purpose}, compare-and-swap per row
(``operating.crypto.rotation.rewrap_deks``). No stored value is re-encrypted; nothing is
deleted. Run where the interim credentials are, with a role allowed kms:Encrypt on K1/K2:

    python3 -m operating.record_door.rewrap --key-table <path> --credentials-dir <dir> \\
        --region ca-central-1 --k1 <K1 arn> --k2 <K2 arn> [--dry-run]

Prints counts per class (rewrapped, already under KMS, changed meanwhile, destroyed skipped).
A row that changed meanwhile is reported, and a second run picks it up.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Optional, Sequence

from operating.crypto.classes import DataClass
from operating.crypto.keys import DekCache, KeyRing
from operating.crypto.rotation import rewrap_deks
from operating.crypto_service import providers
from operating.record_door.keytable import KeyTable


def run(keys: Any, provider: Any, targets: dict[DataClass, str], dry_run: bool = False
        ) -> dict[str, dict[str, int]]:
    ring = KeyRing(keys, provider, dict(targets), DekCache(ttl_seconds=0.001))
    out: dict[str, dict[str, int]] = {}
    for data_class, kek in targets.items():
        if dry_run:
            recs = [r for r in keys.records(data_class) if r.state != "destroyed"]
            out[data_class.value] = {"would_rewrap": sum(r.kek_id != kek for r in recs)}
            continue
        total = {"rewrapped": 0, "already_current": 0, "changed_meanwhile": 0,
                 "destroyed_skipped": 0}
        for batch in rewrap_deks(ring, data_class, kek):
            total["rewrapped"] += len(batch.rewrapped)
            total["changed_meanwhile"] += len(batch.changed_meanwhile)
            total["already_current"] += batch.already_current
            total["destroyed_skipped"] += batch.destroyed_skipped
        out[data_class.value] = total
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-table", required=True)
    ap.add_argument("--credentials-dir", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--k1", required=True)
    ap.add_argument("--k2", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    from operating.crypto.kms import AwsKmsProvider
    interim = providers.InterimKekProvider(Path(args.credentials_dir))
    provider = providers.ClassMonthContext(providers.RoutingProvider(
        interim, AwsKmsProvider(args.region)))
    level = {"K1": args.k1, "K2": args.k2}
    targets = {c: level[lv] for c, lv in providers.LEVELS.items() if lv in level}
    print(json.dumps(run(KeyTable(Path(args.key_table)), provider, targets, args.dry_run),
                     indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
