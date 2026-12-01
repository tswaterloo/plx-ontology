"""Row-level security off vs on (``operating.pg.rls``), on a writable COPY of the store: the
same real reads per reader, each run with RLS off and on, compared row for row and timed.

Never against the served database: it turns RLS on and off (``rls.enable`` / ``disable``)
and at the end removes it (``rls.drop``). It prints and writes only digests, row counts and
timings: no query word, address or row value.

Readers are modelled as scopes over the copy's real audience keys and markings (as
``tools/record_door_equivalence`` does): ``owner`` (every key, marking set and marking),
``staff-<n>`` (every key outside mail, Teams and meetings, ONE mailbox and a seeded tenth of the
Teams chats; no finance marking, except ``staff-2`` which holds finance). Their reads:

* ``comms_search`` / ``person_search`` (the Ask's and the person's mail and Teams search),
  ``comms_open`` on the handles found: the real ``SqlTool`` code, the transaction RLS changes
  (it reads the comms tables and the text index themselves);
* ``sql`` / ``page``: plx.sql-style and page statements through ``scoped_read`` (the guarded
  views, as plx_sql_reader / plx_page_reader);
* ``app``: plain reads as plx_api outside any reader transaction (workers, Assist, Insights);
* ``search``: ``retrievers.bm25`` / ``exact`` over search.chunks inside a reader transaction
  (the reader role with the reader's settings) vs as plx_api: the path a later step plumbs.

  python3 tools/rls_compare.py --dsn "host=... port=... dbname=plx" [--rounds 3] [--out f.json]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import random
import re
import statistics
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PERSONAL = ("mail:", "teams:", "meetings:")
_WORD = re.compile(r"[A-Za-z]{5,}")
_VOLATILE = re.compile(r"(^|_)(ms|took|seconds|elapsed|as_of|read_at|timing|profile|"
                       r"phases|read_from|note)$")


def digest(value: Any) -> str:
    def clean(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: clean(x) for k, x in sorted(v.items()) if not _VOLATILE.search(str(k))}
        if isinstance(v, (list, tuple)):
            return [clean(x) for x in v]
        return v
    text = json.dumps(clean(value), sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def rows_of(value: Any) -> int:
    if isinstance(value, dict):
        for k in ("documents", "rows", "results", "items", "hits"):
            if isinstance(value.get(k), list):
                return len(value[k])
        return int("error" not in value)
    if isinstance(value, (list, tuple)):
        return len(value)
    return 1


# --------------------------------------------------------------------------- readers


def readers(pg: Any, seed: int) -> dict[str, SimpleNamespace]:
    from ontology.store_ddl import MARKING_SETS
    from operating.pg.access_classes import OWNER_KEY
    rnd = random.Random(seed)
    unit_keys = {k for (k,) in pg.execute("SELECT DISTINCT audience_key FROM biz.comms_units")}
    obj_keys = {k for (k,) in pg.execute("SELECT DISTINCT audience_key FROM ontology.objects")}
    class_keys = {k for (ks,) in pg.execute("SELECT audience_keys FROM biz.access_classes")
                  for k in (ks or ())}
    every = sorted((unit_keys | obj_keys | class_keys) - {None})
    marks = set()
    for (m,) in pg.execute("SELECT DISTINCT unnest(markings) FROM search.chunks "
                           "TABLESAMPLE SYSTEM (1)"):
        marks.add(m)
    for s in MARKING_SETS:
        marks.update(json.loads(s))
    out = {"owner": SimpleNamespace(audience_keys=tuple(every + [OWNER_KEY]),
                                    marking_sets=tuple(MARKING_SETS), held=frozenset(marks),
                                    full=True)}
    boxes = [k for (k,) in pg.execute(
        "SELECT u.audience_key FROM biz.emails e JOIN biz.comms_units u ON u.unit = e.unit "
        "WHERE u.audience_key LIKE 'mail:%%' GROUP BY 1 ORDER BY count(*) DESC")]
    chats = sorted(k for k in unit_keys if k.startswith("teams:"))
    shared = [k for k in every if not k.startswith(PERSONAL)]
    picks = [boxes[0], boxes[len(boxes) // 2], boxes[-1]] if boxes else []
    for n, box in enumerate(picks, start=1):
        finance = n == 2
        held = {m for m in marks if finance or m != "finance"} - {"pii"} if not finance \
            else set(marks)
        sets = tuple(s for s in MARKING_SETS if set(json.loads(s)) <= held)
        mine = rnd.sample(chats, max(1, len(chats) // 10)) if chats else []
        out[f"staff-{n}"] = SimpleNamespace(audience_keys=tuple(sorted(set(shared) | {box}
                                                                       | set(mine))),
                                            marking_sets=sets, held=frozenset(held),
                                            full=False)
    return out


def probes(pg: Any, scope: Any, seed: int) -> dict[str, Any]:
    """Real query words and participants from rows this reader holds (never printed)."""
    rnd = random.Random(seed)
    got = pg.execute(
        "SELECT e.subject, e.sender FROM biz.emails e JOIN biz.comms_units u ON u.unit = e.unit "
        "WHERE u.audience_key = ANY(%s) AND e.subject IS NOT NULL ORDER BY e.received_at DESC "
        "LIMIT 400", (list(scope.audience_keys),)).fetchall()
    words = sorted({w.lower() for s, _ in got for w in _WORD.findall(s or "")})
    rnd.shuffle(words)
    senders = sorted({s for _, s in got if s and "@" in s})
    rnd.shuffle(senders)
    return {"words": words[:6], "senders": senders[:2]}


# --------------------------------------------------------------------------- the reads


class Store:
    """The ``SqlTool`` base's store: one connection, logged in as plx_api."""

    def __init__(self, pg: Any) -> None:
        self._pg, self._lock, self.dsn, self.postgres = pg, threading.Lock(), None, True


def tool_for(pg: Any, scope: Any, now: dt.datetime) -> Any:
    from operating import ontology_tools_sql as ts
    base = SimpleNamespace(store=SimpleNamespace(conn=Store(pg)), item_gate=None, policy=None,
                           clock=lambda: now, _scope=lambda actor, at: scope,
                           _item_allowed=lambda actor, h: False)
    return ts.SqlTool(base)


def app_connect(dsn: str) -> Any:
    import psycopg
    pg = psycopg.connect(dsn)
    pg.execute("SET SESSION AUTHORIZATION plx_api")
    pg.commit()
    return pg


def reads_for(name: str, scope: Any, probe: dict[str, Any]) -> list[tuple[str, Callable]]:
    """(label, fn(pg, tool) -> result) per read of this reader."""
    from operating import ontology_tools_sql as ts
    from operating.search import retrievers
    words, senders = probe["words"], probe["senders"]
    out: list[tuple[str, Callable]] = []
    for i, w in enumerate(words[:4]):
        out.append((f"comms_search:w{i}", lambda pg, t, w=w: t.comms_search(
            {"query": w, "limit": 20}, name)))
        out.append((f"person_search:w{i}", lambda pg, t, w=w: t.person_search(
            {"query": w, "limit": 20}, name)))
    if len(words) >= 2:
        out.append(("comms_search:two", lambda pg, t: t.comms_search(
            {"query": f"{words[0]} {words[1]}", "limit": 20}, name)))
    for i, s in enumerate(senders[:1]):
        out.append((f"comms_search:who{i}", lambda pg, t, s=s: t.comms_search(
            {"participant": s, "limit": 20}, name)))
        out.append((f"comms_search:who_since{i}", lambda pg, t, s=s: t.comms_search(
            {"participant": s, "since": "2026-09-01", "limit": 20}, name)))

    def opened(pg: Any, t: Any, k: int) -> Any:
        got = t.comms_search({"participant": senders[0], "limit": 5}, name) if senders else {}
        hits = [r for r in (got.get("documents") or []) if isinstance(r, dict)]
        cites = [r.get("citation") or r.get("handle") for r in hits]
        cites = [c for c in cites if isinstance(c, str)]
        return t.comms_open({"citation": cites[k]}, name) if len(cites) > k else {"none": 1}
    for k in range(2):
        out.append((f"comms_open:{k}", lambda pg, t, k=k: opened(pg, t, k)))

    grant = ts.reader_grant(scope, full=scope.full)
    w0 = words[0] if words else "invoice"
    sql = [("sql:domains", "SELECT sender_domain, count(*) FROM emails GROUP BY 1 "
                           "ORDER BY 2 DESC, 1 LIMIT 50"),
           ("sql:subject", f"SELECT handle FROM emails WHERE subject ILIKE '%{w0}%' "
                           "ORDER BY handle LIMIT 200"),
           ("sql:teams", "SELECT count(*), count(DISTINCT chat) FROM teams_messages"),
           ("sql:orders", "SELECT count(*), count(DISTINCT handle) FROM sales_order_lines"),
           ("sql:records", "SELECT handle FROM records ORDER BY handle LIMIT 500")]
    for label, stmt in sql:
        out.append((label, lambda pg, t, stmt=stmt: ts.scoped_read(
            pg, ts.Door(grant), lambda p: p.execute(stmt).fetchall(), 0)))
    page = [("page:orders", "SELECT handle FROM sales_orders ORDER BY handle LIMIT 300"),
            ("page:items", "SELECT count(*) FROM page_items")]
    for label, stmt in page:
        out.append((label, lambda pg, t, stmt=stmt: ts.scoped_read(
            pg, ts.Door(grant), lambda p: p.execute(stmt).fetchall(), 0, person=True)))

    def app(stmt: str, params: tuple) -> Callable:
        def run(pg: Any, t: Any) -> Any:
            try:
                return pg.execute(stmt, params).fetchall()
            finally:
                pg.rollback()
        return run
    out += [("app:subject", app("SELECT handle FROM biz.emails WHERE subject ILIKE %s "
                                "ORDER BY handle LIMIT 500", (f"%{w0}%",))),
            ("app:comm_text", app("SELECT count(*) FROM biz.comm_text WHERE tsv @@ "
                                  "plainto_tsquery('simple', %s)", (w0,))),
            ("app:mailbox", app("SELECT e.handle FROM biz.emails e JOIN biz.comms_units u ON "
                                "u.unit = e.unit WHERE u.audience_key = ANY(%s) ORDER BY "
                                "e.received_at DESC, e.handle LIMIT 300",
                                ([k for k in scope.audience_keys if k.startswith("mail:")][:1],)))]
    rscope = {"allowed": list(scope.audience_keys), "held": sorted(scope.held)}

    def bm25(pg: Any, t: Any, reader: bool) -> Any:
        from operating.pg import rls
        try:
            if reader and rls.active(pg):
                pg.execute("SELECT set_config('role', %s, true), set_config(%s, %s, true), "
                           "set_config(%s, %s, true)",
                           (rls.READER_ROLE, rls.AUDIENCE, json.dumps(rscope["allowed"]),
                            rls.HELD_SETTING, json.dumps(rscope["held"])))
            return retrievers.bm25(pg, dict(rscope, kinds=None), [w0], 20)
        finally:
            pg.rollback()
    out.append(("search:bm25_reader", lambda pg, t: bm25(pg, t, True)))
    out.append(("search:bm25_app", lambda pg, t: bm25(pg, t, False)))
    return out


# --------------------------------------------------------------------------- the run


def run(dsn: str, rounds: int, seed: int, only: list[str]) -> dict[str, Any]:
    import psycopg

    from operating import ontology_tools_sql as ts
    from operating.pg import rls
    admin = psycopg.connect(dsn, autocommit=True)
    tag = admin.execute("SELECT exclusion FROM ontology.people_excluded_state LIMIT 1"
                        ).fetchone()
    scopes = readers(admin, seed)
    if only:
        scopes = {k: v for k, v in scopes.items() if k in only}
    probe = {n: probes(admin, s, seed) for n, s in scopes.items()}
    now = dt.datetime.now(dt.timezone.utc)
    teams = {n: {k: "-infinity" for k in s.audience_keys if k.startswith("teams:chat:")}
             for n, s in scopes.items()}
    results: dict[tuple[str, str], dict[str, list]] = {}
    # a read that fails with RLS off in the warm-up (the copy's temp_file_limit on a common
    # word) measures nothing about RLS: left out of the rounds, listed
    failing_off: dict[tuple[str, str], str] = {}
    order = [("off", "on"), ("on", "off")] * rounds
    order = [("off",)] + order[:rounds]   # one warm-up pass, not counted
    for r, modes in enumerate(order):
        for mode in modes:
            (rls.enable if mode == "on" else rls.disable)(admin)
            conns: list[Any] = []

            def fresh() -> tuple[Any, Any]:
                """The direct reads' connection and the tool's own (it reads from threads)."""
                for c in conns:
                    c.close()
                conns[:] = [app_connect(dsn), app_connect(dsn)]
                for c in conns:
                    if rls.active(c) != (mode == "on"):
                        raise RuntimeError(f"session switch is not {mode}")
                    c.rollback()
                return conns[0], conns[1]
            pg, tpg = fresh()
            try:
                for name, scope in scopes.items():
                    tool = tool_for(tpg, scope, now)
                    with mock.patch.object(ts, "_people_tag", return_value=tag[0] if tag else ""), \
                            mock.patch.object(ts, "_teams_windows",
                                              return_value=teams[name]), \
                            mock.patch.object(ts, "_transcript_reader",
                                              return_value={"full": scope.full, "ids": []}):
                        for label, fn in reads_for(name, scope, probe[name]):
                            if (name, label) in failing_off:
                                continue
                            t0 = time.perf_counter()
                            exc_seen = None
                            try:
                                got = fn(pg, tool)
                                err = None
                            except Exception as exc:  # noqa: BLE001 - recorded, compared
                                exc_seen = exc
                                got, err = None, f"{type(exc).__name__}: {str(exc)[:120]}"
                                pg, tpg = fresh()   # whatever state the failure left
                                tool = tool_for(tpg, scope, now)
                            ms = (time.perf_counter() - t0) * 1000
                            sys.stderr.write(f"{r} {mode} {name} {label} {ms:.0f} "
                                             f"{err.split(':', 1)[0] if err else 'ok'}"
                                             f"{' ' + str(getattr(exc_seen, 'code', '')) if err else ''}\n")
                            sys.stderr.flush()
                            if r == 0:
                                if err:
                                    failing_off[(name, label)] = err.split(":", 1)[0] + (
                                        f" {getattr(exc_seen, 'code', '')}")
                                continue
                            cell = results.setdefault((name, label), {"off": [], "on": []})
                            cell[mode].append({"ms": ms, "digest": digest(got) if err is None
                                               else "error", "rows": rows_of(got),
                                               "error": err})
            finally:
                for c in conns:
                    c.close()
    rls.drop(admin)
    left = rls.status(admin)
    admin.close()
    out = summarize(results, left)
    out["left_out_failing_with_rls_off"] = [f"{n} {lbl}: {why}" for (n, lbl), why
                                            in sorted(failing_off.items())]
    return out


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, max(0, round(q * (len(xs) - 1))))] if xs else 0.0


def summarize(results: dict, left: dict) -> dict[str, Any]:
    per, same, n = [], 0, 0
    by_kind: dict[str, dict[str, list[float]]] = {}
    for (reader, label), cell in sorted(results.items()):
        offs, ons = cell["off"], cell["on"]
        digests = {x["digest"] for x in offs} | {x["digest"] for x in ons}
        stable_off = len({x["digest"] for x in offs}) == 1
        identical = len(digests) == 1 and "error" not in digests
        n += 1
        same += identical
        moff = statistics.median(x["ms"] for x in offs)
        mon = statistics.median(x["ms"] for x in ons)
        kind = label.split(":", 1)[0]
        k = by_kind.setdefault(kind, {"off": [], "on": []})
        k["off"] += [x["ms"] for x in offs]
        k["on"] += [x["ms"] for x in ons]
        per.append({"reader": reader, "read": label, "identical": identical,
                    "stable_off": stable_off, "rows_off": offs[0]["rows"],
                    "rows_on": ons[0]["rows"], "ms_off": round(moff, 1), "ms_on": round(mon, 1),
                    "errors": sorted({x["error"] for x in offs + ons if x["error"]})})
    all_off = [x["ms"] for c in results.values() for x in c["off"]]
    all_on = [x["ms"] for c in results.values() for x in c["on"]]
    return {"identical": f"{same} of {n}", "reads": per,
            "timing_ms": {"off": {"p50": round(_pct(all_off, .5), 1),
                                  "p90": round(_pct(all_off, .9), 1)},
                          "on": {"p50": round(_pct(all_on, .5), 1),
                                 "p90": round(_pct(all_on, .9), 1)}},
            "by_kind": {k: {"off_p50": round(_pct(v["off"], .5), 1),
                            "on_p50": round(_pct(v["on"], .5), 1),
                            "off_p90": round(_pct(v["off"], .9), 1),
                            "on_p90": round(_pct(v["on"], .9), 1), "n": len(v["off"])}
                        for k, v in sorted(by_kind.items())},
            "left_after_drop": {"switch": left["switch"],
                                "rls_tables": sum(v["rls"] for v in left["tables"].values()),
                                "policies": sum(v["policies"] for v in left["tables"].values())}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dsn", required=True, help="a superuser login to the COPY")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--reader", action="append", default=[])
    ap.add_argument("--out")
    args = ap.parse_args(argv)
    os.environ["PLX_PG_DSN"] = args.dsn
    got = run(args.dsn, args.rounds, args.seed, args.reader)
    text = json.dumps(got, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    sys.stdout.write(json.dumps({k: got[k] for k in ("identical", "timing_ms", "by_kind",
                                                     "left_after_drop",
                                                     "left_out_failing_with_rls_off")},
                                indent=1) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
