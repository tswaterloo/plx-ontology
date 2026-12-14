"""The alert judge's command line (``operating.alert_judge``): opens the API's notebook, where
the people map keeps its notes about each person, and passes it to the judge (the judge,
in ``operating``, reads no API module).

    python3 -m operator_api.alert_judge_cli run [--state-dir DIR] [--dsn DSN]
    python3 -m operator_api.alert_judge_cli measure --hours 24 --person EMAIL [--call]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Optional, Sequence

from operating import alert_judge as aj

LOG = logging.getLogger("operator_api.alert_judge_cli")


def notebook(state_dir: Path) -> tuple[Any, Optional[str]]:
    """(the notebook, what to say about it): None and why when it cannot be opened, or a
    note when it keeps no notes about people yet; every person is then judged without
    notes, and the run says so."""
    try:
        from . import notebook as nb
        store = nb.NotebookStore(Path(state_dir) / "notebook")
    except Exception as exc:  # noqa: BLE001 - said in the run's summary and the log
        LOG.warning("alert judge: notebook unavailable (%s)", type(exc).__name__)
        return None, f"unreadable: {type(exc).__name__}"
    if not callable(getattr(store, "about", None)):
        return store, "this notebook keeps no notes about people yet"
    return store, None


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="operator_api.alert_judge_cli")
    ap.add_argument("command", choices=("run", "measure"))
    ap.add_argument("--state-dir", default=os.environ.get("PLX_WORKBENCH_STATE_DIR")
                    or "/var/lib/plx-workbench/state")
    ap.add_argument("--dsn")
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--person", action="append", default=[])
    ap.add_argument("--call", action="store_true", help="measure: ask the model (costs)")
    ap.add_argument("--everyone", action="store_true")
    ap.add_argument("--dump", type=Path, help="measure: write what was kept and decided "
                    "(file mode 0600; it holds business data)")
    args = ap.parse_args(argv)
    import psycopg
    from operating.pg import config
    state = Path(args.state_dir)
    store, said = notebook(state)
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as conn:
        if args.command == "measure":
            conn.execute("SET default_transaction_read_only = on")
            model = str(os.environ.get(aj.MODEL_ENV) or aj.DEFAULT_MODEL)
            strong = str(os.environ.get(aj.STRONG_ENV) or aj.DEFAULT_STRONG)
            got = aj.measure(conn, state, args.hours, args.person,
                             call=aj.claude_call(model) if args.call else None,
                             everyone=args.everyone, dump=args.dump, notebook=store,
                             notes_said=said,
                             strong=aj.claude_call(strong) if args.call else None)
            got["model"] = model if args.call else None
            got["strong_model"] = strong if args.call else None
        else:
            got = aj.run(conn, state, os.environ, notebook=store, notes_said=said)
    print(json.dumps(got, indent=1, default=str))
    return 1 if got.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
