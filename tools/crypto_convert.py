"""Convert one table's columns to ciphertext (operating/crypto/convert.py; runbook:
docs/data-protection-around-db.md section 2). The table's spec comes from the coverage
manifest (operating/crypto/coverage.json: its seal columns, scope, period, the derived columns
that leave with it), never from a hand-written file: copy-and-swap, never an in-place UPDATE.
Run on the database host (the disk guard reads the tablespace's file system); every step is
resumable and prints one JSON line.

    python3 tools/crypto_convert.py list                                     # the manifest's tables
    python3 tools/crypto_convert.py check    --table T --dsn D [--as S.T2] [--keyring rehearsal]
    python3 tools/crypto_convert.py plan     --table T --dsn D [--sample 2000]
    python3 tools/crypto_convert.py prepare  --table T --dsn D
    python3 tools/crypto_convert.py run      --table T --dsn D [--max-minutes 110] [--max-parts N]
    python3 tools/crypto_convert.py index    --table T --dsn D
    python3 tools/crypto_convert.py catchup  --table T --dsn D
    python3 tools/crypto_convert.py swap     --table T --dsn D
    python3 tools/crypto_convert.py status   --table T --dsn D
    python3 tools/crypto_convert.py rollback --table T --dsn D
    python3 tools/crypto_convert.py finish   --table T --dsn D --approved-by NAME   # drops the plain table

A partitioned table (link_rows) is converted leaf by leaf: ``prepare`` prepares the parent
(targets, constraints_sql) and then every leaf; every other step goes through the leaves in
order (``run`` shares one ``--max-minutes`` budget across them, ``swap`` is one short
transaction per leaf); ``rollback`` undoes the leaves and then the parent; ``finish`` finishes
the swapped leaves and, once all are, drops the parent's sealed sources.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg  # noqa: E402

from operating.crypto import convert, coverage  # noqa: E402
from operating.crypto.envelope import Envelope  # noqa: E402


# Tables whose sealed values only some readers and writers can handle: the census that must
# be empty before rows are sealed in production (a reader would read NULL, a writer drop the
# sealed value). A rehearsal on a copy (the in-memory keyring) may go ahead to measure.
SEALING_STEPS = ("prepare", "run", "catchup", "swap", "finish")


def _cells_census() -> list[str]:
    from operating.crypto import cells
    return cells.census()


CENSUS = {"ontology.value_cells": _cells_census}


def census_check(table: str, step: str, spec: convert.Spec) -> None:
    pending = CENSUS.get(table, lambda: [])()
    if step in SEALING_STEPS and spec.keyring != "rehearsal" and pending:
        raise convert.ConvertError(f"{table}: {len(pending)} readers or writers cannot handle "
                                   f"sealed rows yet ({'; '.join(pending)[:300]}): not sealed")


def partitioned(args: argparse.Namespace, spec: convert.Spec, keyring) -> dict:
    """One step over a partitioned table: the parent's own part, then each leaf."""
    log = lambda m: print(m, file=sys.stderr)   # noqa: E731
    envelope = Envelope(keyring) if keyring is not None else None
    out: dict = {"parent": spec.table, "leaves": {}}
    with psycopg.connect(args.dsn) as conn:
        conn.execute(convert.STATE_DDL)
        conn.commit()
        leaves = convert.expand(conn, spec)
        parent_step = convert.step_of(conn, spec)[0]
        if args.step == "prepare" and parent_step is None:
            out["parent_prepared"] = convert.prepare_parent(conn, spec)
        steps = {leaf.name: convert.step_of(conn, leaf)[0] for leaf in leaves}
    if args.step == "run":
        deadline = time.monotonic() + args.max_minutes * 60
        for leaf in leaves:
            left = (deadline - time.monotonic()) / 60
            if steps[leaf.name] != "prepared":
                continue
            if left <= 0:
                out["stopped"] = "max_minutes"
                break
            got = convert.run(args.dsn, leaf, keyring, max_minutes=left,
                              max_parts=args.max_parts, log=log)
            out["leaves"][leaf.name] = got
            if got["stopped"]:
                out["stopped"] = got["stopped"]
                break
        return out
    with psycopg.connect(args.dsn) as conn:
        order = list(reversed(leaves)) if args.step == "rollback" else leaves
        for leaf in order:
            step = steps[leaf.name]
            if args.step == "check":
                got = convert.check(conn, leaf, planning=parent_step is None)
            elif args.step == "plan":
                got = convert.plan(conn, leaf, keyring, args.sample)
            elif args.step == "prepare":
                got = convert.prepare(conn, leaf) if step is None else {"already": step}
            elif args.step == "index":
                got = ({"indexes": convert.build_indexes(conn, leaf, max_minutes=args.max_minutes)}
                       if step == "prepared" else {"skipped": step})
            elif args.step == "catchup":
                got = ({"redone": convert.catchup(conn, leaf, envelope)}
                       if step in ("prepared", "indexed") else {"skipped": step})
            elif args.step == "swap":
                got = convert.swap(conn, leaf, envelope) if step == "indexed" else {"skipped": step}
            elif args.step == "rollback":
                got = ({"rolled_back_from": convert.rollback(conn, leaf, envelope)}
                       if step is not None else {"skipped": None})
            elif args.step == "finish":
                got = convert.finish(conn, leaf) if step == "swapped" else {"skipped": step}
            else:
                got = convert.status(conn, leaf)
            out["leaves"][leaf.name] = got
        if args.step == "rollback" and convert.step_of(conn, spec)[0] is not None:
            out["parent_rolled_back_from"] = convert.rollback_parent(conn, spec)
        elif args.step == "finish":
            out["parent"] = convert.finish_parent(conn, spec)
            out["approved_by"] = args.approved_by
        elif args.step == "status":
            out["parent_step"] = convert.step_of(conn, spec)[0]
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="crypto_convert")
    parser.add_argument("step", choices=("list", "check", "plan", "prepare", "run", "index",
                                         "catchup", "swap", "status", "rollback", "finish"))
    parser.add_argument("--table", help="a table the coverage manifest converts")
    parser.add_argument("--as", dest="as_table",
                        help="convert a copy of the same shape under this name (rehearsal)")
    parser.add_argument("--keyring", choices=sorted(convert.KEYRINGS),
                        help="override the manifest's keyring (rehearsal on a Spark copy)")
    parser.add_argument("--dsn")
    parser.add_argument("--max-minutes", type=float, default=convert.DEFAULT_MAX_MINUTES)
    parser.add_argument("--max-parts", type=int)
    parser.add_argument("--sample", type=int, default=2000)
    parser.add_argument("--approved-by", default="")
    args = parser.parse_args(argv)
    try:
        manifest = coverage.load()
        if args.step == "list":
            print(json.dumps({"ok": True, "step": "list", "tables": manifest.convert_tables()}))
            return 0
        if not args.table or not args.dsn:
            raise convert.ConvertError("--table and --dsn are required")
        if args.step == "finish" and not args.approved_by.strip():
            raise convert.ConvertError("finish drops the plain table: --approved-by")
        raw = manifest.convert_spec(args.table, args.as_table)
        if args.keyring:
            raw["keyring"] = args.keyring
        spec = convert.load_spec(raw)
        census_check(args.table, args.step, spec)
        keyring = None
        if args.step in ("plan", "run", "catchup", "swap", "rollback"):
            if not spec.keyring:
                raise convert.ConvertError("the spec names no keyring")
            keyring = convert.load_keyring(spec.keyring)
        with psycopg.connect(args.dsn) as conn:
            parted = convert.is_partitioned(conn, spec)
        if parted:
            out = partitioned(args, spec, keyring)
        elif args.step == "run":
            out = convert.run(args.dsn, spec, keyring, max_minutes=args.max_minutes,
                              max_parts=args.max_parts, log=lambda m: print(m, file=sys.stderr))
        else:
            with psycopg.connect(args.dsn) as conn:
                if args.step != "check":
                    conn.execute(convert.STATE_DDL)
                    conn.commit()
                if args.step == "check":
                    out = convert.check(conn, spec)
                elif args.step == "plan":
                    out = convert.plan(conn, spec, keyring, args.sample)
                elif args.step == "prepare":
                    out = convert.prepare(conn, spec)
                elif args.step == "index":
                    out = {"indexes": convert.build_indexes(conn, spec, max_minutes=args.max_minutes)}
                elif args.step == "catchup":
                    out = {"redone": convert.catchup(conn, spec, Envelope(keyring))}
                elif args.step == "swap":
                    out = convert.swap(conn, spec, Envelope(keyring))
                elif args.step == "rollback":
                    out = {"rolled_back_from": convert.rollback(conn, spec, Envelope(keyring))}
                elif args.step == "finish":
                    if not args.approved_by.strip():
                        raise convert.ConvertError("finish drops the plain table: --approved-by")
                    out = convert.finish(conn, spec)
                    out["approved_by"] = args.approved_by
                else:
                    out = convert.status(conn, spec)
    except (convert.ConvertError, coverage.CoverageError, psycopg.Error) as error:
        print(json.dumps({"ok": False, "step": args.step, "error": str(error)}))
        return 2
    print(json.dumps({"ok": True, "step": args.step, **out}, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
