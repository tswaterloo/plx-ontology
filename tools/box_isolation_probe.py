#!/usr/bin/env python3
"""App latency on the box, as a person sees it, for the box-isolation proof.

    python3 tools/box_isolation_probe.py --label before-idle --rounds 15 [--ask] [--json OUT]

Three measures, all read-only:

* ``routes``: a fixed list of real GET routes of the API people use (``API``, loopback), each
  requested ``--rounds`` times one after another, signed in with the live page-measure service
  session (``sudo -n plx-mint-link --measure``: owner reader claims, GET screens only, writes and
  remembers nothing; the link file is that session's own, never the owner's link). p50/p90/max
  per route and over all requests. A non-200 answer is counted and named, never dropped.
* ``pg``: Postgres reads of the kind the app's pages and Ask search make, from this process
  (``PLX_PG_DSN`` or ``postgresql:///plx``): a purchase-order lookup by number and a
  nearest-neighbour search on the mail vectors (``search.chunk_vectors_k_mail``, the HNSW index on
  /data2), each over a fixed set of keys drawn once per run with a fixed seed.
* ``ask`` (``--ask``): one Ask through the live canary service session (``sudo -n plx-mint-link
  --canary``), the question from ``/etc/plx/ask-canary.json``; wall seconds to the answer event.
  One model call: it is dominated by the model, so it is reported, not used as the proof.

Every failure is in the output (``errors``), and the exit status is 1 when any request failed.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

API = "http://127.0.0.1:8780/api/"
MINT = "/usr/local/sbin/plx-mint-link"
MEASURE_LINK = Path.home() / ".config" / "plx" / "page-measure-access-link"
CANARY_LINK = Path.home() / ".config" / "plx" / "ask-canary-access-link"
OWNER_LINK = Path.home() / ".config" / "plx" / "workbench-access-link"
ASK_CONFIG = Path("/etc/plx/ask-canary.json")
# Real screens' GET reads (operator_api.route_budgets), each answered from Postgres or the
# served store; no parameters to guess.
ROUTES = ("me", "sidebar", "home", "records/views", "late", "team", "watch",
          "briefing", "memory/people", "meetings/action-items", "actions/state")
TIMEOUT = 120


def pct(values: list[float], q: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(q * (len(s) - 1))))], 1)


def summary(values: list[float]) -> dict[str, Any]:
    return {"n": len(values), "p50": pct(values, 0.5), "p90": pct(values, 0.9),
            "max": round(max(values), 1) if values else None,
            "mean": round(statistics.fmean(values), 1) if values else None}


def request(method: str, path: str, headers: dict[str, str], body: Optional[bytes] = None,
            timeout: float = TIMEOUT):
    req = urllib.request.Request(API + path, data=body, method=method, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        return resp.status, resp.headers, resp
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc


def sign_in(flag: str, link: Path) -> str:
    """A session cookie of the named service session; raises when there is none."""
    if link == OWNER_LINK:
        raise SystemExit("refused: the owner's link file is never used")
    subprocess.run(["sudo", "-n", MINT, flag, "60"], check=True, timeout=120,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    text = link.read_text().strip()
    if "#ticket=" not in text:
        raise SystemExit(f"sign-in failed: no ticket in {link}")
    status, headers, resp = request("POST", "auth/service-login",
                                    {"Content-Type": "application/json"},
                                    json.dumps({"ticket": text.split("#ticket=", 1)[1]}).encode(), 30)
    resp.read()
    found = re.match(r"\s*([^=;\s]+=[^;]*)", str(headers.get("set-cookie") or ""))
    if status != 200 or not found:
        raise SystemExit(f"sign-in failed: http {status}")
    return found.group(1)


def probe_routes(cookie: str, rounds: int, errors: list[str]) -> dict[str, Any]:
    per: dict[str, list[float]] = {r: [] for r in ROUTES}
    for _ in range(rounds):
        for route in ROUTES:
            t0 = time.perf_counter()
            try:
                status, _h, resp = request("GET", route, {"Cookie": cookie})
                resp.read()
            except Exception as exc:  # noqa: BLE001 - a failed request is a finding, counted
                status = type(exc).__name__
            ms = (time.perf_counter() - t0) * 1000
            if status != 200:
                errors.append(f"route {route}: {status}")
            per[route].append(ms)
    every = [v for vals in per.values() for v in vals]
    return {"all": summary(every), "per_route": {r: summary(v) for r, v in per.items()}}


def probe_pg(rounds: int, errors: list[str]) -> dict[str, Any]:
    import psycopg  # the venv's driver (optional dependency of the repo)
    out: dict[str, Any] = {}
    with psycopg.connect(os.environ.get("PLX_PG_DSN", "postgresql:///plx"),
                         application_name="box-isolation-probe", autocommit=True) as conn:
        rng = random.Random(1210)
        pos = [r[0] for r in conn.execute(
            "SELECT po_number FROM biz.purchase_orders WHERE po_number IS NOT NULL "
            "ORDER BY md5(po_number) LIMIT 400")]
        keys = rng.sample(pos, min(len(pos), rounds * 4))
        # query vectors: real mail chunks at fresh random points of the key order (an index
        # seek each), so a later run does not find the earlier run's search pages cached
        vrng = random.Random(time.time_ns())
        vecs = []
        for _ in range(rounds * 2):
            row = conn.execute(
                "SELECT embedding::text FROM search.chunk_vectors_k_mail WHERE content_sha >= %s "
                "ORDER BY kind, content_sha, embed_model LIMIT 1",
                (f"{vrng.getrandbits(64):016x}",)).fetchone()
            if row:
                vecs.append(row[0])
        tests = {
            "po_lookup": ("SELECT * FROM biz.purchase_orders WHERE po_number = %s", [(k,) for k in keys]),
            "mail_knn": ("SELECT content_sha FROM search.chunk_vectors_k_mail "
                         "ORDER BY embedding <=> %s::halfvec LIMIT 10", [(v,) for v in vecs]),
        }
        for name, (sql, params) in tests.items():
            times = []
            for p in params:
                t0 = time.perf_counter()
                try:
                    conn.execute(sql, p).fetchall()
                except Exception as exc:  # noqa: BLE001 - counted as a failure
                    errors.append(f"pg {name}: {type(exc).__name__}")
                times.append((time.perf_counter() - t0) * 1000)
            out[name] = summary(times)
    return out


def probe_ask(errors: list[str]) -> dict[str, Any]:
    cfg = json.loads(ASK_CONFIG.read_text())
    cookie = sign_in("--canary", CANARY_LINK)
    t0 = time.perf_counter()
    status, _h, resp = request("POST", "ask", {"Content-Type": "application/json", "Cookie": cookie,
                                               "Accept": "text/event-stream"},
                               json.dumps({"question": cfg["question"]}).encode(), 270)
    event, got = None, None
    if status == 200:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:") and event in ("answer", "error"):
                got = event
                break
    secs = round(time.perf_counter() - t0, 1)
    if got != "answer":
        errors.append(f"ask: http {status} event {got}")
    return {"seconds": secs, "result": got}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--label", required=True)
    ap.add_argument("--rounds", type=int, default=15)
    ap.add_argument("--ask", action="store_true")
    ap.add_argument("--json")
    args = ap.parse_args(argv)
    errors: list[str] = []
    started = time.time()
    with open("/proc/pressure/io") as f:
        io_before = f.read()
    result: dict[str, Any] = {"label": args.label, "at": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
                              "load1": os.getloadavg()[0]}
    result["routes"] = probe_routes(sign_in("--measure", MEASURE_LINK), args.rounds, errors)
    result["pg"] = probe_pg(args.rounds, errors)
    if args.ask:
        result["ask"] = probe_ask(errors)
    with open("/proc/pressure/io") as f:
        result["io_pressure_end"] = f.read().strip().splitlines()
    result["seconds"] = round(time.time() - started, 1)
    result["load1_end"] = os.getloadavg()[0]
    result["errors"] = errors
    text = json.dumps(result, indent=1)
    print(text)
    if args.json:
        Path(args.json).write_text(text)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
