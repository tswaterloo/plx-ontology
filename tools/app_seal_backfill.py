#!/usr/bin/env python3
"""Seal the old rows of the app-sealed tables, or open them back for a rollback, by
copy-and-swap (``operating/crypto/app_backfill.py``; never an in-place UPDATE). One JSON line
per table; no row value is printed. The switch must be on (``seal``) or read (``open``) in
this process, with the comms keys (KMS) of the database it runs on.

    PLX_APP_CRYPTO=on PLX_COMMS_CRYPTO=read python3 tools/app_seal_backfill.py seal --dsn D [--table T]...
    PLX_APP_CRYPTO=read PLX_COMMS_CRYPTO=read python3 tools/app_seal_backfill.py open --dsn D [--table T]...

Readers wait only for the swap (the reported ``readers_waited_s``); writers wait for the whole
table's copy (run with the Assist timers paused, as the runbook says).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from operating.crypto import app_backfill  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("direction", choices=("seal", "open"))
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--table", action="append", choices=app_backfill.TABLES)
    a = ap.parse_args(argv)
    import psycopg
    from operating.crypto import comms
    with psycopg.connect(a.dsn, autocommit=True) as pg:
        if not comms.attach(pg):
            print(json.dumps({"error": "refused: PLX_COMMS_CRYPTO is off (no keys in the session)"}))
            return 2
        rc = 0
        for table in a.table or app_backfill.TABLES:
            try:
                print(json.dumps(app_backfill.backfill(pg, table, direction=a.direction)), flush=True)
            except app_backfill.BackfillError as error:
                print(json.dumps({"table": table, "error": str(error)}), flush=True)
                rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
