#!/usr/bin/env python3
"""Measured normals for the record door's budgets (``operating/record_door/budgets.json``).

    seed     before the door has counts of its own: from the stores it will guard, per person,
             how many values one person's reads would open in a window if every Ask they asked
             in it re-read ALL of their own kept history (Ask answers in the work log plus
             notes): normal = (their most Asks in that window) x (their kept values). A
             pessimistic proxy, said as such in each entry's ``source``.
    measure  after it runs: from the door's own audit lines (local ``audit.jsonl`` or the
             CloudWatch export as JSON lines), the most values each principal opened in any
             window; the plan recomputes the budgets from these after two weeks.

Prints the JSON for ``budgets.json`` (people: ``default`` = the most any measured person
reached, so an unmeasured person is held to the busiest measured one; jobs from ``measure``).
Counts only: no text, no names (readers are their store keys' SHA-256).

    deploy/spark/spark_run.sh --host sb4ec --state copy -- python3 tools/record_door_budgets.py \\
        seed --work-log /data/plx-state/work-log/work-log.sqlite \\
             --notebook /data/plx-state/notebook/notebook.sqlite
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

WINDOWS = {"10m": 600, "day": 86400}


def _ts(text: str) -> float:
    return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()


def _most_per_window(times: list[float]) -> dict[str, int]:
    out = {}
    for name, seconds in WINDOWS.items():
        c = collections.Counter(int(t // seconds) for t in times)
        out[name] = max(c.values()) if c else 0
    return out


def seed(work_log: Path, notebook: Path | None) -> dict:
    conn = sqlite3.connect(f"file:{work_log}?mode=ro", uri=True)
    asks: dict[str, list[float]] = collections.defaultdict(list)
    for reader, at in conn.execute("SELECT reader, at FROM event WHERE kind = 'ask'"):
        asks[reader].append(_ts(at))
    kept = {r: len(t) for r, t in asks.items()}
    notes = collections.Counter()
    if notebook is not None and notebook.exists():
        nb = sqlite3.connect(f"file:{notebook}?mode=ro", uri=True)
        cols = [r[1] for r in nb.execute("PRAGMA table_info(note)")]
        who = next((c for c in ("author", "reader", "owner", "by") if c in cols), None)
        if who:
            for (reader,) in nb.execute(f"SELECT {who} FROM note"):
                notes[str(reader)] += 1
    people = {}
    for reader, times in asks.items():
        most = _most_per_window(times)
        values = kept[reader] + notes.get(reader, 0)
        people[hashlib.sha256(reader.encode()).hexdigest()[:12]] = {
            w: max(1, most[w] * values) for w in WINDOWS}
    if not people:
        raise SystemExit("no Ask events in the work log: nothing to measure")
    default = {w: max(p[w] for p in people.values()) for w in WINDOWS}
    day_total = collections.Counter()
    for reader, times in asks.items():
        values = kept[reader] + notes.get(reader, 0)
        for t in times:
            day_total[int(t // 86400)] += values
    n_asks = sum(len(t) for t in asks.values())
    src = (f"seed {dt.date.today()}: work log {work_log.name} ({n_asks} Asks, {len(asks)} "
           f"readers) + notebook ({sum(notes.values())} notes); per window the reader's most "
           f"Asks x their kept values (every Ask re-reading all of their history)")
    return {"people": {"default": {**default, "source": src + "; default = the busiest"}},
            "jobs": {},
            "global": {"day": max(day_total.values()),
                       "source": src + "; global = the busiest day, all readers"},
            "measured_people": len(people)}


def measure(audit: Path) -> dict:
    by: dict[str, list[tuple[float, int]]] = collections.defaultdict(list)
    kinds: dict[str, str] = {}
    for line in audit.read_text("utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        ev = row.get("audit", row)
        if ev.get("event") not in ("open", "open_restricted"):
            continue
        at = float(row.get("at") or _ts(ev.get("at")))
        by[ev["who"]].append((at, sum((ev.get("opened") or {}).values())))
        kinds[ev["who"]] = ev.get("kind", "person")
    out: dict = {"people": {}, "jobs": {}}
    for who, rows in by.items():
        per = {}
        for name, seconds in WINDOWS.items():
            c = collections.Counter()
            for at, n in rows:
                c[int(at // seconds)] += n
            per[name] = max(1, max(c.values()))
        per["source"] = f"door audit {audit.name}: {len(rows)} opens"
        out["jobs" if kinds[who] == "job" else "people"][who] = per
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed")
    s.add_argument("--work-log", type=Path, required=True)
    s.add_argument("--notebook", type=Path)
    m = sub.add_parser("measure")
    m.add_argument("--audit", type=Path, required=True)
    args = ap.parse_args(argv)
    got = seed(args.work_log, args.notebook) if args.cmd == "seed" else measure(args.audit)
    json.dump(got, sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
