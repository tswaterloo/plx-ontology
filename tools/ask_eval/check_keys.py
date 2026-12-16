#!/usr/bin/env python3
"""check_keys.py SET [AT] : run every key query of a set as of AT (default now, New York) and say which
work. Prints ids, query labels, row counts and errors only (never row contents). Run on the box:
EVAL_PSQL_MODE=box python3 tools/ask_eval/check_keys.py private45   (sets from ASK_EVAL_DATA, default /data/plx-state/eval)"""
import concurrent.futures as cf, json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("ASK_EVAL_DATA", "/data/plx-state/eval")
sys.path.insert(0, os.path.join(HERE, "judge"))
import judge_v2 as j
pos = [a for a in sys.argv[1:] if not a.startswith("-")]
name = pos[0]; at = pos[1] if len(pos) > 1 else j.now_et()
S = (j.Hard20 if name == "hard20" else j.Private45)(os.path.join(DATA, "sets", name))
def one(iid):
    out = []
    for fid, _claim, q in S.queries(iid):
        t = time.time()
        try:
            rows, err = j.run_sql(j.render_sql(q, at))
        except Exception as e:
            rows, err = None, f"{type(e).__name__}: {e}"
        n = len(json.loads(rows)) if not err else None
        out.append((fid, n, err, round(time.time() - t, 1)))
    return iid, out
bad = 0; empty = 0; total = 0
with cf.ThreadPoolExecutor(4) as ex:
    for iid, out in ex.map(one, sorted(S.items)):
        for fid, n, err, s in out:
            total += 1; bad += bool(err); empty += (n == 0)
            if err or n == 0 or s > 30 or "-v" in sys.argv:
                print(f"{iid} [{fid}] " + (f"FAILED: {err[:140]}" if err else f"rows={n}") + f" ({s}s)")
print(f"{name} as of {at}: {total} key queries, {bad} failed, {empty} returned no rows")
