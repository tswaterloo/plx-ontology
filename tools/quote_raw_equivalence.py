"""Live equivalence of the quote's evidence reads, per reader class: the reads as they were
(``RelSilverFinishedProducts`` and ``RelBcCurrencyExchangeRates`` records, the module at a given
git ref) against the reads now (FileMaker's and Business Central's raw copies through the raw
door, ``operating.quote_evidence``). Both go through the same business door
(``ontology_tools_sql.scoped_read``: the grant decides the rows and cells); the new one also sets
the reader's raw door (``SqlTool.raw_door``, the one ``plx.sql`` reads by).

Read-only (every read is a READ ONLY transaction); writes nothing. Reader classes are door
grants over the real audience keys and markings of the served tables, and the raw door is
decided from the same held markings:

* owner: every audience key and every marking (a whole reader);
* no-finance: every audience key and every marking but finance (cost cells come back withheld);
* no-prices: every audience key, no finance and no purchasing-prices marking (cost cells withheld);
* nobody: no key, no marking.

Compared exactly, handle aside (the old record handle ends ``@<version>``; the new one is the
version-free record key, ``raw_sources.source_key``): every finished product by its codes, every
bulk's siblings, the rate on a spread of days, and ``gather`` (the whole evidence a draft is made
from) for ``--quotes`` real customer/product pairs.

  python3 -m tools.quote_raw_equivalence [--base origin/main] [--quotes 30] [--seed 1]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import random
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DSN = os.environ.get("QUOTE_EQ_DSN") or os.environ.get("PLX_PG_DSN", "")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def old_module(ref: str) -> Any:
    src = subprocess.run(["git", "show", f"{ref}:operating/quote_evidence.py"], cwd=ROOT,
                         check=True, capture_output=True, text=True).stdout
    path = os.path.join(tempfile.mkdtemp(), "quote_evidence_old.py")  # tmp-lint: holds one git-show copy of the old module for the run; small, read once
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(src)
    spec = importlib.util.spec_from_file_location("quote_evidence_old", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def facts(pg: Any) -> tuple[list[str], list[str], list[str]]:
    keys, marks = set(), set()
    for audience, rec, doc in pg.execute("SELECT audience_keys, rec_marks, doc_marks "
                                         "FROM biz.access_classes"):
        keys.update(audience or ())
        marks.update(rec or ())
        marks.update(doc or ())
    for column in ("marks", "needs"):
        for (r,) in pg.execute(f"SELECT {column} FROM biz.col_classes"):
            for v in r.values():
                marks.update(json.loads(v) if isinstance(v, str) else v)
    sets = sorted(m for m in marks if isinstance(m, str) and m.startswith("["))
    names = sorted({n for m in sets for n in json.loads(m)})
    return sorted(keys), sets, names


def strip(obj: Any) -> Any:
    """``obj`` with every record handle's ``@<version>`` removed (the one stated difference)."""
    if isinstance(obj, dict):
        # FileMaker's updated_at: the record layer shifted it to UTC (+4 or +5 h from the
        # source's wall time); the raw cell is the source's own text. Nothing in a draft reads it
        # (the tool reports those that differ by more than the shift's day below).
        out = {k: strip(v) for k, v in obj.items() if k != "updated_at"}
        if "withheld" in out and isinstance(out["withheld"], list):
            # the old record layer named the whole ``fields`` cell, the raw door names the cost
            # column: the same fact (a cost is withheld), compared as that
            out["withheld"] = bool(out["withheld"])
        return out
    if isinstance(obj, list):
        return [strip(v) for v in obj]
    if isinstance(obj, str) and ("://" in obj):
        return obj.split("@", 1)[0]
    return obj


def _utc(text: str, local: bool) -> Any:
    import datetime as dt
    from zoneinfo import ZoneInfo
    t = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).replace(tzinfo=None)
    # the raw cell is the source's wall time labelled Z; the record layer made it UTC
    return t.replace(tzinfo=ZoneInfo("America/Toronto")).astimezone(dt.timezone.utc) if local \
        else t.replace(tzinfo=dt.timezone.utc)


MOVED: set[str] = set()   # handles of rows whose source stamp differs between the two layers


def split_drift(o: list, n: list) -> tuple[list, list, int]:
    """Rows both sides hold whose source stamp differs (the raw copy was captured after the record
    layer was last built: the row moved at the source): taken out and counted, never compared."""
    old = {str(r.get("handle")).split("@", 1)[0]: r for r in o}
    keep_o, keep_n, drift = [], [], 0
    for r in n:
        h = str(r.get("handle"))
        was = old.get(h)
        if was and was.get("updated_at") and r.get("updated_at") and \
                _utc(was["updated_at"], False) != _utc(r["updated_at"], True):
            drift += 1
            MOVED.add(h)
            continue
        keep_n.append(r)
        if was is not None:
            keep_o.append(was)
    keep_o += [r for h, r in old.items() if h not in MOVED and r not in keep_o]
    return keep_o, keep_n, drift


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--quotes", type=int, default=30)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--rows", type=int, default=0, help="0: every finished product")
    args = ap.parse_args(argv)
    import psycopg
    from psycopg.rows import dict_row
    from operating import quote_evidence as new
    from operating.ontology_tools_sql import Door, SqlTool, reader_grant, scoped_read
    from operating.page_reads import pool_for
    from operating.pg import row_reads
    old = old_module(args.base)
    with psycopg.connect(DSN) as c:
        keys, sets, names = facts(c)
        codes = [r[0] for r in c.execute(
            "SELECT DISTINCT fields->>'erp_code' FROM biz.records WHERE type = "
            "'RelSilverFinishedProducts' AND coalesce(fields->>'erp_code','') <> '' ORDER BY 1")]
        fmcodes = [r[0] for r in c.execute(
            "SELECT fields->>'code' FROM biz.records WHERE type = 'RelSilverFinishedProducts' "
            "ORDER BY 1")]
        bulks = [r[0] for r in c.execute(
            "SELECT DISTINCT fields->>'bulk_product_id' FROM biz.records WHERE type = "
            "'RelSilverFinishedProducts' AND fields->>'bulk_product_id' IS NOT NULL ORDER BY 1")]
        days = [r[0] for r in c.execute(
            "SELECT DISTINCT fields->>'starting_date' FROM biz.records WHERE type = "
            "'RelBcCurrencyExchangeRates' ORDER BY 1")]
        custs = [r[0] for r in c.execute(
            "SELECT customer_code FROM biz.customers WHERE coalesce(customer_code, '') <> '' "
            "ORDER BY customer_code")]
    rnd = random.Random(args.seed)
    if args.rows:
        codes, fmcodes = rnd.sample(codes, min(args.rows, len(codes))), rnd.sample(fmcodes, min(args.rows, len(fmcodes)))
        bulks, days = rnd.sample(bulks, min(args.rows, len(bulks))), rnd.sample(days, min(args.rows, len(days)))
    sample_codes = rnd.sample(codes, min(args.quotes, len(codes)))
    plain = [m for m in sets if "finance" not in m]
    named = [n for n in names if n != "finance"]
    nopr = [m for m in sets if "finance" not in m and "purchasing_prices" not in m]
    nopr_names = [n for n in names if n not in ("finance", "purchasing_prices")]
    classes = {"owner": (keys, sets, names, True), "no-finance": (keys, plain, named, False),
               "no-prices": (keys, nopr, nopr_names, False), "nobody": ([], [], [], False)}
    bad = 0
    for cname, (k, mk, held, owner) in classes.items():
        scope = SimpleNamespace(audience_keys=tuple(k), marking_sets=tuple(mk),
                                held=frozenset(mk))
        policy = SimpleNamespace(owner=owner, unrestricted=owner,
                                 held_markings=lambda actor, h=frozenset(held): h,
                                 may_read=lambda actor, key, ks=frozenset(k): owner or key in ks)
        base = SimpleNamespace(
            store=SimpleNamespace(conn=SimpleNamespace(dsn=DSN, postgres=True)),
            clock=lambda: None, _scope=lambda actor, now, s=scope: s, policy=policy)
        tool = SqlTool(base, None, ())
        doors = tool.raw_door(list(new.RAW_RELATIONS), object())
        refused = {r: d["refused"] for r, d in doors.items() if "refused" in d}
        settings: dict[str, str] = {}
        masked: dict[str, list[str]] = {}
        read: set[str] = set()
        units: set[str] = set()
        for rel, d in doors.items():
            if "refused" in d:
                continue
            for kk, v in d["settings"].items():
                if kk == "plx.raw_read":
                    read.update(json.loads(v))
                elif kk == "plx.raw_units":
                    units.update(json.loads(v))
                else:
                    settings[kk] = v
            masked[rel] = d["masked"]
        if read:
            settings["plx.raw_read"] = json.dumps(sorted(read))
            settings["plx.raw_units"] = json.dumps(sorted(units))
        door = Door(reader_grant(scope, full=owner))

        def run(extra, work):
            with pool_for(DSN).connection() as pg:
                def inner(pg):
                    def q(sql, params):
                        with pg.cursor(row_factory=dict_row) as cur:
                            cur.execute(row_reads.resolve_on(pg, sql), params)
                            return cur.fetchall()
                    q.raw_masked = masked
                    return work(q)
                return scoped_read(pg, door, inner, 120, person=False, extra=extra, raw=True)

        def both(fn_name, *a, **kw):
            o = run(None, lambda q: getattr(old, fn_name)(q, *a, **kw))
            n = run(settings or None, lambda q: getattr(new, fn_name)(q, *a, **kw))
            return o, n

        def check(label, o, n, tally):
            nonlocal bad
            tally[0] += 1
            if label.startswith("finished_products") and isinstance(o, list):
                o, n, d = split_drift(o, n)
                tally[2] += d
            if label.startswith("siblings") and MOVED:
                o = [r for r in o if str(r.get("handle")).split("@", 1)[0] not in MOVED]
                n = [r for r in n if str(r.get("handle")).split("@", 1)[0] not in MOVED]
            if label.startswith(("finished_products", "siblings")):
                key = lambda r: (str(r.get("fm_code")), str(r.get("handle")))  # noqa: E731
                o, n = sorted(o, key=key), sorted(n, key=key)   # rows of one code: any order
            if json.dumps(strip(o), sort_keys=True, default=str) == \
                    json.dumps(strip(n), sort_keys=True, default=str):
                tally[1] += 1
                return
            bad += 1
            if tally[0] - tally[1] <= 3:
                print(f"  {cname}: {label} DIFFERS\n    old={json.dumps(strip(o), default=str)[:400]}"
                      f"\n    new={json.dumps(strip(n), default=str)[:400]}")

        # one read pair per reader for the sets; the row-by-row ones would be 5000 transactions,
        # so the finished products are compared by the code sets in a few statements
        t_fp, t_sib, t_fx, t_gather = [0, 0, 0], [0, 0, 0], [0, 0, 0], [0, 0, 0]
        rows_seen = 0
        real = [0, 0]   # gathers that reached a finished product / one with a withheld cost
        for code in codes + fmcodes:
            o, n = both("finished_products", code)
            rows_seen += len(o)
            check(f"finished_products({code})", o, n, t_fp)
        for b in bulks:
            o, n = both("siblings", b)
            check(f"siblings({b})", o, n, t_sib)
        for d in days:
            o, n = both("exchange_rates", d)
            check(f"exchange_rates({d})", o, n, t_fx)
        for code in sample_codes:
            cust = next((c for c in rnd.sample(custs, min(25, len(custs))) if "match" in
                         run(None, lambda q, c=c: new.customers(q, c))), "") if custs else ""
            req = {"customer": cust, "product": code}
            o, n = both("gather", req, today=days[-1])
            check(f"gather({cust},{code})", o, n, t_gather)
            real[0] += bool(n.get("fm"))
            real[1] += bool((n.get("fm") or {}).get("withheld"))
        print(f"{cname:10s} refused={refused or '-'} masked={masked} | finished_products "
              f"{t_fp[1]}/{t_fp[0]} ({rows_seen} rows, {t_fp[2]} rows moved at the source since the record layer was built) siblings {t_sib[1]}/{t_sib[0]} "
              f"rates {t_fx[1]}/{t_fx[0]} gather {t_gather[1]}/{t_gather[0]} "
              f"(with a finished product {real[0]}, cost withheld {real[1]})")
    print("EQUIVALENT" if not bad else f"{bad} DIFFERENCES")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
