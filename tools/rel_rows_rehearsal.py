"""Rehearsal of ``operating.rel_rows`` (Rel* records and links read from the raw rows) against
the stored Rel* mirror rows, on a Spark's standby (read-only, ``plx_eval``; never the box).

Both arms read the same snapshot through the same door (``plx.sql``'s, as each role):
* baseline: the chain walker reading ``records`` / ``record_links`` (``RAW_ROWS = False``);
* raw: the walker as shipped (``rel_rows``).

  parity --shard I/N [--bucket B]  roots = every record of a Rel* type read from the raw rows,
        and of a business type a computed link ends at, whose ``hashtext(record_id)`` falls
        in bucket B of 10 (10%), this shard's share; per batch of roots: the links of the
        computed link types both arms read (from, link type, to, tier) and each Rel* root's
        record (label, date, handle, fields) compared
  speed --shard I/N --per-type K   K roots of bucket B per type: ``plx.sql {"chain": handle,
        "hops": 1}`` timed in both arms, alternating which goes first
  smoke                           a few roots, both arms, printed
  assist [--baseline] [--days N]  Assist's AR-entry stage reads, old (records) vs raw, per day

Aggregates only (counts, timings, up to 3 example ids per mismatch kind and link type) go to
``--out``; no field value leaves the Spark."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any, Iterable

ROLES = ("owner", "staff", "finance")
BATCH = 500


def connect() -> Any:
    """``plx_eval`` on a Spark's standby, or (``REL_REHEARSAL_COPY``: its port) on the
    writable full copy of it the rehearsal made (never the box: its host is a socket here)."""
    import psycopg
    host = os.environ.get("PGHOST", "/run/postgresql")
    if not host.startswith("/"):
        raise SystemExit("a socket folder only: the rehearsal never reads over the network")
    port = os.environ.get("REL_REHEARSAL_COPY") or os.environ.get("PGPORT", "5432")
    pg = psycopg.connect(host=host, port=port, user=os.environ.get("PGUSER", "plx_eval"),
                         dbname="plx", options="-c default_transaction_read_only=on "
                                               "-c max_parallel_workers_per_gather=0",
                         autocommit=True, application_name="rel-rows-rehearsal")
    standby = pg.execute("SELECT pg_is_in_recovery()").fetchone()[0]
    if not standby and not os.environ.get("REL_REHEARSAL_COPY"):
        raise SystemExit("not a standby: the rehearsal reads a Spark's standby or its copy")
    return pg


# Assist's AR-entry reads as they were (origin/main before this module: biz.records), the
# baseline the raw reads (operating.autopilot_changes) are compared with
OLD_ENTERED = (
    "SELECT trim(fields->>%(key)s), max(fields->>%(day)s) FROM biz.records "
    "WHERE type = %(type)s AND trim(fields->>%(key)s) = ANY(%(keys)s) "
    "AND (fields->>%(day)s < %(today)s OR (fields->>%(day)s = %(today)s "
    "AND fields->>%(clock)s ~ '^[0-9]+$' AND (fields->>%(clock)s)::bigint <= %(now)s)) "
    "GROUP BY 1")
OLD_HABIT = (
    "SELECT trim(r.fields->>%(who)s), count(*) FROM biz.records r "
    "JOIN biz.access_classes a ON a.id = r.access_class "
    "WHERE r.type = %(type)s AND r.ai_ok AND NOT a.blocked "
    "AND r.fields->>%(day)s >= %(lo)s AND r.fields->>%(day)s < %(hi)s GROUP BY 1")


def assist(pg: Any, args: Any) -> dict[str, Any]:
    """Assist's ar_invoice stage: who keys AR invoices (habit counts) for each of the last
    ``--days`` days, and which shipped orders' AR entries were keyed by each day's 7 AM look
    (every order number Sage's AR headers name), old reads vs the raw reads; exact equality."""
    import datetime as dt
    from operating import autopilot_changes as ch
    stage = next(s for s in ch.STAGES if s.name == "ar_invoice")
    entry, habit = stage.entry, stage.habit
    today = dt.datetime.now(dt.timezone.utc).date()
    from operating.pg import raw_sources
    with pg.transaction():   # every order number an AR header names (the source rows)
        raw_sources.service_read(pg, ["sage.ar_ibh"], owner=True)
        keys = sorted(r[0] for r in pg.execute(
            "SELECT DISTINCT trim(ordrnbr) FROM sage.ar_ibh WHERE coalesce(trim(ordrnbr), '') "
            "<> '' AND _missing_from_source_since IS NULL AND _deleted_in_source IS NULL"))
    out: dict[str, Any] = {"days": args.days, "keys": len(keys), "habit_same": 0,
                           "habit_diff": [], "entered_same": 0, "entered_diff": []}
    for n in range(args.days):
        at = dt.datetime.combine(today - dt.timedelta(days=n), dt.time(11, 0),
                                 tzinfo=dt.timezone.utc)
        new_h = sorted(ch._habit_counts(pg, stage, at))
        out.setdefault("habit_lists", {})[str(at.date())] = [list(r) for r in new_h]
        with pg.transaction():
            new_e = ch._entered(pg, entry, keys, at)
        out.setdefault("entered_digests", {})[str(at.date())] = hashlib.sha256(
            json.dumps(sorted(new_e.items())).encode()).hexdigest()[:16]
        end = ch._local_day(at)
        start = end - dt.timedelta(days=ch.HABIT_DAYS)
        if args.baseline:
            with pg.transaction():
                old_h = sorted(pg.execute(OLD_HABIT, {
                    "who": habit.who, "type": habit.entry, "day": habit.day,
                    "lo": start.strftime("%Y%m%d"), "hi": end.strftime("%Y%m%d")}).fetchall())
            if [tuple(r) for r in old_h] == [tuple(r) for r in new_h]:
                out["habit_same"] += 1
            else:
                out["habit_diff"].append({"day": str(at.date()), "old": [list(r) for r in old_h],
                                          "new": [list(r) for r in new_h]})
            day, clock = ch._sage_clock(at)
            old_e = {k: str(v or "") for k, v in pg.execute(OLD_ENTERED, {
                "key": entry.key, "type": entry.type, "keys": keys, "day": entry.day,
                "today": day, "clock": entry.clock, "now": clock}).fetchall()}
            if old_e == new_e:
                out["entered_same"] += 1
            else:
                out["entered_diff"].append({
                    "day": str(at.date()), "old": len(old_e), "new": len(new_e),
                    "differ": sorted(k for k in set(old_e) | set(new_e)
                                     if old_e.get(k) != new_e.get(k))[:5]})
    return {"mode": "assist", **out}


def walkers(pg: Any) -> dict[str, Any]:
    from ontology.types import Actor
    from operating.ontology_host import STAFF_MARKINGS
    from operating.ontology_tools_policy import ReadPolicy, reader_grants, store_ddl
    from operating.ontology_tools_sql import SqlTool
    conn = NS(postgres=True, _pg=pg, _lock=threading.RLock())
    keys_all = tuple(k for (k,) in pg.execute(
        "SELECT DISTINCT unnest(audience_keys) FROM biz.access_classes"))
    out = {}
    for label in ROLES:
        owner = label == "owner"
        actor = Actor("plx", frozenset([label]))
        held = store_ddl.MARKINGS if owner else list(STAFF_MARKINGS) + (
            ["finance"] if label == "finance" else [])
        policy = ReadPolicy("plx", {"api:*": {label}}, markings={k: {label} for k in held},
                            unrestricted=owner, owner=owner, staff=not owner)
        base = NS(policy=policy, item_gate=None, store=NS(conn=conn))
        keys, marks, sets, _ = reader_grants(base, policy, actor, keys_all)
        scope = NS(audience_keys=keys, held=marks, marking_sets=sets)
        out[label] = (SqlTool(base), conn, scope, actor)
    return out


def walk_obj(args: Any, raw: bool) -> Any:
    from operating import ontology_tools_chain as chain
    chain.RAW_ROWS = raw
    try:
        return chain._Walk(*args)
    finally:
        chain.RAW_ROWS = True


def roots(pg: Any, bucket: int, shard: int, shards: int, path: str = "") -> list[str]:
    """This shard's roots: every record of a Rel* type read raw or of a business type a
    computed link ends at, in hash bucket ``bucket`` of 10; read once into ``path`` (one
    scan of records for every shard), each shard taking those its md5 assigns it."""
    if path and Path(path).exists():
        every = Path(path).read_text().split("\n")
    else:
        from operating import rel_rows
        cat = rel_rows.catalog()
        types = sorted(cat.rel_types() | {r.frm.type for r in cat.rules if not r.frm.rel}
                       | {r.to.type for r in cat.rules if not r.to.rel})
        every = sorted(r[0] for r in pg.execute(
            "SELECT record_id FROM biz.records WHERE type = ANY(%s) AND "
            "abs(hashtext(record_id)) %% 10 = %s", (types, bucket)))
        if path:
            Path(path).write_text("\n".join(every))
    return [r for r in every if r and int(hashlib.md5(r.encode()).hexdigest(), 16) % shards
            == shard]


def _key(e: dict[str, Any]) -> tuple[str, str, str]:
    return (e["from_id"], e["link_type"], e["to_id"])


def _text(v: Any) -> Any:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return v
    if isinstance(v, dict):
        return {k: _text(x) for k, x in v.items()}
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def parity(pg: Any, args: Any) -> dict[str, Any]:
    from operating import rel_rows
    cat = rel_rows.catalog()
    computed = cat.link_types
    ids = roots(pg, args.bucket, args.shard, args.shards, args.roots_file)
    print(json.dumps({"roots": len(ids)}), flush=True)
    ws = walkers(pg)
    out: dict[str, Any] = {}
    for role in ROLES:
        if args.roles and role not in args.roles:
            continue
        links: Counter = Counter()
        by_type: dict[str, Counter] = defaultdict(Counter)
        examples: dict[str, list] = defaultdict(list)
        recs: Counter = Counter()
        field_diff: Counter = Counter()
        t_base = t_raw = 0.0
        digest = hashlib.sha256()     # the raw arm's links and records, in root order
        for i in range(0, len(ids), BATCH):
            chunk = ids[i:i + BATCH]
            base = walk_obj(ws[role], False)
            raw = walk_obj(ws[role], True)
            s = time.monotonic()
            got_b = [e for e in base.edges(chunk) if e["link_type"] in computed] \
                if not args.raw_only else []
            t_base += time.monotonic() - s
            s = time.monotonic()
            got_r = raw.raw.edges(chunk, raw.business)
            t_raw += time.monotonic() - s
            b = {_key(e): e for e in got_b}
            r = {_key(e): e for e in got_r}
            for k in sorted(r):
                digest.update(json.dumps([*k, r[k]["tier"]]).encode())
            for k in b.keys() | r.keys():
                lt = k[1]
                if k in b and k in r:
                    kind = "same" if b[k]["tier"] == r[k]["tier"] else "tier_differs"
                elif k in b:
                    kind = "missing"
                else:
                    kind = "extra"
                links[kind] += 1
                by_type[lt][kind] += 1
                if kind != "same" and len(examples[f"{kind}:{lt}"]) < 3:
                    examples[f"{kind}:{lt}"].append(
                        [k[0], k[2], b.get(k, {}).get("tier"), r.get(k, {}).get("tier")])
            rel_ids = [x for x in chunk if cat.ref(x) is not None]
            if rel_ids:
                db = base.details(rel_ids) if not args.raw_only else {}
                dr = raw.raw.records(rel_ids)
                for x in rel_ids:
                    digest.update(json.dumps([x, dr.get(x)], sort_keys=True,
                                             default=str).encode())
                for x in rel_ids:
                    if x in db and x in dr:
                        recs["both"] += 1
                        sb, sr = db[x], dr[x]
                        for col in ("label", "record_date", "system", "type"):
                            if (sb.get(col) or None) != (sr.get(col) or None):
                                field_diff[col] += 1
                                if (sb.get(col) or "").strip() == (sr.get(col) or "").strip():
                                    field_diff[col + "_padding_only"] += 1
                        if str(sb.get("handle") or "").split("@")[0] != sr.get("handle"):
                            field_diff["handle"] += 1
                        fb, fr = _text(sb.get("fields")) or {}, _text(sr.get("fields")) or {}
                        if fb != fr:
                            field_diff["fields_record"] += 1
                            for k2 in set(fb) | set(fr):
                                if _text(fb.get(k2)) != _text(fr.get(k2)):
                                    field_diff["fields_cell"] += 1
                                    if k2 not in fb:
                                        field_diff["fields_cell_only_raw"] += 1
                                    elif k2 not in fr:
                                        field_diff["fields_cell_only_records"] += 1
                    elif x in db:
                        recs["records_only"] += 1
                        if len(examples["records_only"]) < 3:
                            examples["records_only"].append(x)
                    elif x in dr:
                        recs["raw_only"] += 1
                        if len(examples["raw_only"]) < 3:
                            examples["raw_only"].append(x)
                    else:
                        recs["neither"] += 1
            if (i // BATCH) % 20 == 0:
                print(json.dumps({"role": role, "done": i + len(chunk), "links": links}),
                      flush=True)
        out[role] = {"raw_digest": digest.hexdigest(),
                     "links": dict(links), "records": dict(recs), "fields": dict(field_diff),
                     "seconds": {"baseline_edges": round(t_base, 1), "raw_edges": round(t_raw, 1)},
                     "by_link_type": {k: dict(v) for k, v in by_type.items()
                                      if set(v) - {"same"}},
                     "link_types_seen": len(by_type), "examples": dict(examples),
                     "withheld_views": raw.raw.withheld if ids else {}}
    return {"mode": "parity", "shard": f"{args.shard}/{args.shards}", "bucket": args.bucket,
            "roots": len(ids), "roles": out}


def speed(pg: Any, args: Any) -> dict[str, Any]:
    from operating import ontology_tools_chain as chain
    from operating import rel_rows
    cat = rel_rows.catalog()
    types = sorted(cat.rel_types() | {r.frm.type for r in cat.rules if not r.frm.rel}
                   | {r.to.type for r in cat.rules if not r.to.rel})
    picked: list[tuple[str, str]] = []
    if args.picks_file and Path(args.picks_file).exists():
        picked = [tuple(x) for x in json.loads(Path(args.picks_file).read_text())]
    else:
        for n, t in enumerate(types):
            if n % args.shards != args.shard:
                continue
            for (h,) in pg.execute(
                    "SELECT handle FROM biz.records WHERE type = %s AND abs(hashtext(record_id)) "
                    "%% 10 = %s ORDER BY md5(record_id) LIMIT %s", (t, args.bucket,
                                                                    args.per_type)):
                picked.append((t, h))
        if args.picks_file:
            Path(args.picks_file).write_text(json.dumps(picked))
    arms = {"both": (False, True), "baseline": (False,), "raw": (True,)}[args.arm]
    ws = walkers(pg)
    out: dict[str, Any] = {}
    for role in ROLES:
        if args.roles and role not in args.roles:
            continue
        times: dict[str, list[float]] = {"baseline": [], "raw": []}
        errors: Counter = Counter()
        rows: Counter = Counter()
        for n, (t, h) in enumerate(picked):
            order = arms if n % 2 == 0 else tuple(reversed(arms))
            for raw in order:
                chain.RAW_ROWS = raw
                s = time.monotonic()
                try:
                    got = chain.walk(*ws[role], {"chain": h, "hops": 1})
                    rows["raw" if raw else "baseline"] += len(got.get("rows") or ()) \
                        if isinstance(got.get("rows"), list) else got.get("chain", {}).get(
                            "records", 0)
                except Exception as exc:  # noqa: BLE001 - counted by kind, said in the output
                    errors[f"{'raw' if raw else 'baseline'}:{type(exc).__name__}:"
                           f"{getattr(exc, 'code', '')}"] += 1
                times["raw" if raw else "baseline"].append(
                    (time.monotonic() - s) * 1000)
                chain.RAW_ROWS = True

        def q(v: list[float], p: float) -> float:
            v = sorted(v)
            return round(v[min(len(v) - 1, int(p * len(v)))], 1) if v else 0.0
        out[role] = {"walks": len(picked), "errors": dict(errors), "records": dict(rows),
                     **{f"{a}_p{int(p * 100)}_ms": q(times[a], p)
                        for a in times for p in (0.5, 0.9, 0.99)},
                     "baseline_mean_ms": round(statistics.mean(times["baseline"]), 1)
                     if times["baseline"] else 0,
                     "raw_mean_ms": round(statistics.mean(times["raw"]), 1)
                     if times["raw"] else 0}
        print(json.dumps({"role": role, **out[role]}), flush=True)
    return {"mode": "speed", "shard": f"{args.shard}/{args.shards}", "types": len(types),
            "roles": out}


def smoke(pg: Any, args: Any) -> dict[str, Any]:
    """Each handle's one-hop chain in both arms as the owner, warm (each read twice, the
    second timed), with the time each read step took (``_Walk.read``'s step names)."""
    from operating import ontology_tools_chain as chain
    ws = walkers(pg)
    steps: Counter = Counter()
    counts: Counter = Counter()
    plain = chain._Walk.read

    def timed(self: Any, sql: str, step: str = "chain.read") -> Any:
        s = time.monotonic()
        try:
            return plain(self, sql, step)
        finally:
            steps[step] += (time.monotonic() - s) * 1000
            counts[step] += 1
    chain._Walk.read = timed
    out = {}
    try:
        for h in args.handle:
            for raw in (False, True):
                chain.RAW_ROWS = raw
                chain.walk(*ws["owner"], {"chain": h, "hops": 1})   # warm
                steps.clear()
                counts.clear()
                s = time.monotonic()
                got = chain.walk(*ws["owner"], {"chain": h, "hops": 1})
                chain.RAW_ROWS = True
                out[f"{h} {'raw' if raw else 'baseline'}"] = {
                    "ms": round((time.monotonic() - s) * 1000, 1),
                    "reached": (got.get("chain") or {}).get("reached"),
                    "steps": {k: [counts[k], round(v, 1)] for k, v in steps.items()},
                    "note": got.get("note")}
    finally:
        chain._Walk.read = plain
    return out


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["parity", "speed", "smoke", "assist"])
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--arm", choices=("both", "baseline", "raw"), default="both",
                    help="speed: the arms timed (one database each when apart)")
    ap.add_argument("--picks-file", default="",
                    help="speed: this shard's roots, picked once (made when missing)")
    ap.add_argument("--roots-file", default="",
                    help="parity: the bucket's roots, listed once (made when missing)")
    ap.add_argument("--raw-only", action="store_true",
                    help="parity: the raw arm alone (after the removal: its digest)")
    ap.add_argument("--baseline", action="store_true",
                    help="assist: compare with the old records reads (before removal)")
    ap.add_argument("--shard", default="0/1")
    ap.add_argument("--bucket", type=int, default=5)
    ap.add_argument("--per-type", type=int, default=8)
    ap.add_argument("--roles", action="append", default=[])
    ap.add_argument("--handle", action="append", default=[])
    ap.add_argument("--out", default="")
    args = ap.parse_args(list(argv) if argv is not None else None)
    args.shard, args.shards = (int(x) for x in args.shard.split("/"))
    pg = connect()
    pg.execute("SET statement_timeout = '120s'")
    started = time.monotonic()
    got = {"parity": parity, "speed": speed, "smoke": smoke,
           "assist": assist}[args.mode](pg, args)
    got["seconds"] = round(time.monotonic() - started, 1)
    text = json.dumps(got, indent=1, sort_keys=True, default=str)
    if args.out:
        Path(args.out).mkdir(parents=True, exist_ok=True)
        name = f"{args.mode}-{args.shard}of{args.shards}.json"
        (Path(args.out) / name).write_text(text)
    print(text[:20000])
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.exit(main())
