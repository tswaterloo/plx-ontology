"""The alert judge's command line (``operating.alert_judge``).

    python3 -m operator_api.alert_judge_cli run [--state-dir DIR] [--dsn DSN]
    python3 -m operator_api.alert_judge_cli measure --hours 24 [--call]
    python3 -m operator_api.alert_judge_cli review --all [--no-write [--call]] [--max-usd 5] [--sample N]

``measure`` and ``review --no-write`` open a read-only session: nothing is written, the memo
and the position are not kept; ``--call`` (measure) asks the model and reports the cost.
``review --all`` reads every open alert again under the record-by-record design (the clean-up
of the per-person rows); ``--max-usd`` is its own ceiling (default the run ceiling).

Read-only commands write no model-ledger line either (``PLX_MODEL_LEDGER`` is dropped for the
process; their cost is in their own output). The writing commands (``run``, ``review``) hold
one lock (``<state>/alert_judge/run.lock``): the timer's run that finds it held does nothing
and says so (the next run comes in 15 minutes); a hand-run review waits for the timer's run
to end. A review also refuses while a window holds delta (``ontology.window_lock``), the same
hold the timer's ExecCondition checks.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from typing import Any, Optional, Sequence

from operating import alert_judge as aj


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="operator_api.alert_judge_cli")
    ap.add_argument("command", choices=("run", "measure", "review"))
    ap.add_argument("--state-dir", default=os.environ.get("PLX_WORKBENCH_STATE_DIR")
                    or "/var/lib/plx-workbench/state")
    ap.add_argument("--dsn")
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--call", action="store_true", help="measure, review --no-write: ask the "
                    "model (costs); without it the sizes only")
    ap.add_argument("--all", action="store_true", help="review: every open alert")
    ap.add_argument("--no-write", action="store_true", help="review: read-only, report only")
    ap.add_argument("--sample", type=int, help="measuring only: the first N records")
    ap.add_argument("--max-usd", help="review: this run's ceiling (USD)")
    args = ap.parse_args(argv)
    import psycopg
    from operating.pg import config
    state = Path(args.state_dir)
    read_only = args.command == "measure" or (args.command == "review" and args.no_write)
    if read_only:
        from operating import model_ledger
        os.environ.pop(model_ledger.LEDGER_ENV, None)
        return _go(args, state, read_only, psycopg, config)
    if args.command == "review":
        from ontology import window_lock
        try:
            held = window_lock.refusal("delta")
        except OSError as exc:      # the lock's own rule: infrastructure errors fail open, said
            print(f"alert judge: the window holds could not be read ({exc}); going on",
                  file=sys.stderr)
            held = None
        if held:
            print(json.dumps({"status": "refused", "said": f"delta is {held}: run it after"}))
            return 75
    with aj.run_lock(state, wait=args.command == "review") as got_lock:
        if not got_lock:
            print(json.dumps({"status": "busy", "said": "another judge run or review holds "
                              "the lock: nothing done, the next run takes it"}))
            return 0
        return _go(args, state, read_only, psycopg, config)


def _go(args: argparse.Namespace, state: Path, read_only: bool, psycopg: Any,
        config: Any) -> int:
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as conn:
        if read_only:
            conn.execute("SET default_transaction_read_only = on")
        if args.command == "measure":
            got = aj.measure(conn, state, os.environ, args.hours, ask=args.call)
        elif args.command == "review":
            got = aj.review(conn, state, os.environ, everything=args.all,
                            write=not args.no_write, sample=args.sample,
                            ask=args.call or not args.no_write,
                            max_usd=Decimal(args.max_usd) if args.max_usd else None)
        else:
            got = aj.run(conn, state, os.environ)
    print(json.dumps(got, indent=1, default=str))
    return 1 if got.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
