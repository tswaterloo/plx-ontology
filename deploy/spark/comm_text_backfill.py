#!/usr/bin/env python3
"""Backfill ``biz.comm_text`` for older mail, the compute on the Sparks, the box writing in
throttled chunks (the pattern of ``comm_text.sh``, over a day range instead of the tail).

    python3 deploy/spark/comm_text_backfill.py --months FILE --from 2000-01-01 --to 2026-09-30 \
        [--hosts sb4ec,s7d3d] [--dry-run]

``FILE`` is ``YYYY-MM-01<TAB>count`` per month (``SELECT date_trunc('month', received_at),
count(*) FROM biz.emails GROUP BY 1`` read on a Spark's standby). Windows of at most
``--window-rows`` mails are cut newest first. Each is computed read-only on a Spark's hot
standby by ``comm_text compute --view emails --since --until`` (the module's own COMPUTE rows),
shipped back to ``--work`` (on /data2: a cold file, never hot search data), and applied on the
box by ``comm_text apply`` (the module's own upsert, no state move). Before every apply, one at
a time: box load, I/O pressure, business hours (stricter load) and /data's free space after
the window must pass, else it waits (never skips). A failed compute is retried; a failed apply
stops the run (exit 1). A journal lets a stopped run resume. ``seal`` is a separate, manual step:
it claims coverage only when every message of the span has a row."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent


def windows(months: list[tuple[dt.date, int]], lo: dt.date, hi: dt.date, cap: int
            ) -> list[tuple[dt.date, dt.date, int]]:
    """Newest-first ``(since, until, mails)`` spans over ``[lo, hi)``: a month over ``cap`` is
    cut into equal day pieces, small months are joined up to ``cap``. Every day of the span is
    in exactly one window."""
    out: list[tuple[dt.date, dt.date, int]] = []
    pend = None  # (since, until, n) being joined (newer end fixed at until)
    for first, n in sorted(months, reverse=True):
        nxt = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        a, b = max(first, lo), min(nxt, hi)
        if a >= b:
            continue
        n = n * (b - a).days // max(1, (nxt - first).days)
        pieces = max(1, math.ceil(n / cap))
        if pieces > 1:
            if pend:
                out.append(pend)
                pend = None
            days = (b - a).days
            step = math.ceil(days / pieces)
            end = b
            while end > a:
                start = max(a, end - dt.timedelta(days=step))
                out.append((start, end, n // pieces))
                end = start
        elif pend and pend[2] + n <= cap and pend[0] == b:
            pend = (a, pend[1], pend[2] + n)
        else:
            if pend:
                out.append(pend)
            pend = (a, b, n)
    if pend:
        out.append(pend)
    return out


def gate(args: argparse.Namespace, need_bytes: int, say) -> None:
    """Block until the box may take a chunk."""
    waited = False
    while True:
        load = float(open("/proc/loadavg").read().split()[0])
        psi = dict(kv.split("=") for kv in open("/proc/pressure/io").readline().split()[1:])
        full = dict(kv.split("=") for kv in open("/proc/pressure/io").readlines()[1].split()[1:])
        now = dt.datetime.now(ZoneInfo("America/New_York"))
        business = now.weekday() < 5 and 8 <= now.hour < 20 and not args.anytime
        limit = args.load_business if business else args.load_max
        st = os.statvfs("/data")
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        after = (free - need_bytes) / total
        why = []
        if load > limit:
            why.append(f"load {load:.1f} > {limit}")
        if float(psi["avg10"]) > args.psi_some or float(full["avg10"]) > args.psi_full:
            why.append(f"io some {psi['avg10']} full {full['avg10']}")
        if after < args.free_floor:   # waiting frees nothing: stop, said (never a silent skip)
            say(f"STOP: /data would fall to {after:.1%} free (floor {args.free_floor:.0%})")
            raise SystemExit(3)
        if not why:
            return
        if not waited:
            say("waiting: " + "; ".join(why))
            waited = True
        time.sleep(60)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", required=True)
    ap.add_argument("--from", dest="lo", required=True)
    ap.add_argument("--to", dest="hi", required=True)
    ap.add_argument("--hosts", default="sb4ec,s7d3d")
    ap.add_argument("--window-rows", type=int, default=30000)
    ap.add_argument("--work", default="/data2/scratch/comm-text-bf")
    ap.add_argument("--sha", default="HEAD")
    ap.add_argument("--load-max", type=float, default=18)
    ap.add_argument("--load-business", type=float, default=12)
    ap.add_argument("--psi-some", type=float, default=35)
    ap.add_argument("--psi-full", type=float, default=20)
    ap.add_argument("--free-floor", type=float, default=0.105, help="/data free fraction kept")
    ap.add_argument("--bytes-per-row", type=int, default=4100)
    ap.add_argument("--ahead", type=int, default=2, help="computed files waiting to be applied")
    ap.add_argument("--max-windows", type=int, default=0, help="stop after N windows (rehearsal)")
    ap.add_argument("--anytime", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    months = [(dt.date.fromisoformat(a), int(b)) for a, b in
              (ln.split("\t") for ln in Path(args.months).read_text().split("\n") if ln.strip())]
    plan = windows(months, dt.date.fromisoformat(args.lo), dt.date.fromisoformat(args.hi),
                   args.window_rows)
    if args.max_windows:
        plan = plan[:args.max_windows]
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    journal = work / "journal.jsonl"
    done = {tuple(json.loads(x)["w"]) for x in journal.read_text().split("\n") if x.strip()} \
        if journal.exists() else set()
    plan = [w for w in plan if (str(w[0]), str(w[1])) not in done]
    def say(msg: str) -> None:
        print(f"{dt.datetime.now():%m-%d %H:%M:%S} {msg}", flush=True)
    say(f"{len(plan)} windows, {sum(w[2] for w in plan)} mails")
    if args.dry_run:
        for w in plan:
            say(f"  {w[0]} {w[1]} ~{w[2]}")
        return 0
    sha = subprocess.run(["git", "-C", str(ROOT), "rev-parse", args.sha], capture_output=True,
                         text=True, check=True).stdout.strip()
    lock, ready, nxt, failed = threading.Condition(), {}, [0], []
    hosts = args.hosts.split(",")

    def compute(host: str) -> None:
        while True:
            with lock:
                while not (failed or nxt[0] >= len(plan) or
                           nxt[0] - len(applied) < args.ahead + len(hosts)):
                    lock.wait(timeout=30)   # computed files wait for the box, bounded
                if failed or nxt[0] >= len(plan):
                    return
                i = nxt[0]
                nxt[0] += 1
            since, until, _ = plan[i]
            out = work / f"w{i:04d}"
            shutil.rmtree(out, ignore_errors=True)
            out.mkdir()
            for attempt in range(3):
                env = {**os.environ, "SPARK_SKIP_LOGIN_CHECK": "1", "SPARK_MEM_CAP_GB": "6",
                       "SPARK_CPU_WEIGHT": "50"}
                r = subprocess.run(
                    [str(HERE / "spark_run.sh"), "--host", host, "--sha", sha, "--state", "none",
                     "--pg", "standby", "--name", "plx-comm-text-bf", "--out", str(out), "--",
                     "/data/venv/bin/python3", "-m", "operating.pg.comm_text", "compute",
                     "--file", str(out / "rows.jsonl.gz"), "--view", "emails",
                     "--since", str(since), "--until", str(until)],
                    env=env, capture_output=True, text=True)
                if r.returncode == 0 and (out / "rows.jsonl.gz").exists():
                    break
                say(f"compute {since}..{until} on {host} failed (attempt {attempt + 1}, "
                    f"exit {r.returncode}): {r.stderr[-200:].strip()}")
                time.sleep(30)
            else:
                with lock:
                    failed.append(i)
                    lock.notify_all()
                return
            with lock:
                ready[i] = out / "rows.jsonl.gz"
                lock.notify_all()

    applied: set[int] = set()
    threads = [threading.Thread(target=compute, args=(h,), daemon=True) for h in hosts]
    for t in threads:
        t.start()
    for i, (since, until, est) in enumerate(plan):
        with lock:
            while i not in ready and not failed:
                lock.wait(timeout=30)
            if i not in ready:
                say(f"STOP: compute of window {i} failed")
                return 1
            path = ready.pop(i)
        rows = int(est * 1.2)
        gate(args, rows * args.bytes_per_row, say)
        t0 = time.monotonic()
        r = subprocess.run(["/data/venv/bin/python3", "-m", "operating.pg.comm_text", "apply",
                            "--file", str(path)], cwd=ROOT, capture_output=True, text=True)
        if r.returncode != 0:
            say(f"STOP: apply {since}..{until} failed: {(r.stdout + r.stderr)[-300:]}")
            return 1
        with journal.open("a") as fh:
            fh.write(json.dumps({"w": [str(since), str(until)], "apply_s": round(time.monotonic() - t0, 1),
                                 "bytes": path.stat().st_size, "out": r.stdout.strip()[:200]}) + "\n")
        say(f"applied {since}..{until} in {time.monotonic() - t0:.0f}s {r.stdout.strip()[:120]}")
        shutil.rmtree(path.parent, ignore_errors=True)
        with lock:
            applied.add(i)
            lock.notify_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
