#!/usr/bin/env python3
"""Ask the model again, once, about the Needs-you items whose quotes it took from the JSON
form of a record's fields (before 12-14 the listing gave a record's fields as JSON, and a
person read fragments such as ``requested_by": "vince@...``).

    python3 tools/needs_rejudge.py [--queue PATH]            dry run: how many, nothing written
    python3 tools/needs_rejudge.py [--queue PATH] --apply    ask for the judgement again

``--apply`` writes one request on the Autopilot queue (``autopilot.REJUDGE_REQUEST``: the
event and owner pairs, with when it was asked). The next follow cycle of the Autopilot
service judges exactly those pairs again through its normal path
(``autopilot.rejudge_requested``) and clears the request; nothing stored is rewritten here and
no model is called by this script. Its result is in the cycle's summary (``needs_rejudge``) and
on the queue (``autopilot.REJUDGE_DONE``). Run it after the listing change is deployed.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from operating import autopilot  # noqa: E402
from operating.autopilot_queue import QUEUE_FILE  # noqa: E402


def default_queue() -> Path:
    state = os.environ.get("PLX_WORKBENCH_STATE_DIR") or "/data/plx-state"
    return Path(state) / "autopilot" / QUEUE_FILE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--queue", type=Path, default=None)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    path = args.queue or default_queue()
    if not path.is_file():
        print(json.dumps({"status": "failed", "reason": f"no Autopilot queue at {path}"}))
        return 2
    if args.apply:
        from operating.autopilot_queue import Queue
        queue = Queue(path)
    else:
        queue = SimpleNamespace(conn=sqlite3.connect(f"file:{path}?mode=ro", uri=True))
    try:
        pairs = autopilot.rejudge_pairs(queue)
        owners = Counter(o for os_ in pairs.values() for o in os_)
        out = {"status": "dry_run" if not args.apply else "requested",
               "needs": sum(owners.values()), "events": len(pairs), "people": len(owners)}
        if args.apply and pairs:
            pending = queue.meta(autopilot.REJUDGE_REQUEST)
            if pending:
                print(json.dumps({**out, "status": "already_requested",
                                  "requested_at": pending.get("requested_at")}))
                return 1
            at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with queue.conn:
                queue.set_meta(autopilot.REJUDGE_REQUEST, {
                    "requested_at": at, "pairs": pairs,
                    "reason": "quotes taken from the JSON form of a record's fields"})
            out["requested_at"] = at
        print(json.dumps(out, sort_keys=True))
        return 0
    finally:
        queue.conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
