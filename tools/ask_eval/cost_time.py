#!/usr/bin/env python3
"""cost_time.py RUN_DIR [--per]: seconds, cost and tokens per question across r1..rK of one run dir.

A question is one asked turn: a single-question item is one, a conversation item is one per turn. Cost is the
run's own cost_usd_estimate (the tokens priced by the Claude CLI). Input tokens count cache reads and writes.
--per: one line per question (run, id#turn, seconds, first words, cost, output tokens, error)."""
import glob
import json
import statistics as st
import sys


def rows(d):
    out = []
    for p in sorted(glob.glob(d + "/r*/root/runs/held/*.json")):
        run = p.split("/root/")[0].rsplit("/", 1)[1]
        j = json.load(open(p))
        iid = j.get("id") or p.rsplit("/", 1)[1][:-5]
        for n, t in enumerate(j.get("turns") or [j], 1):
            u = (t.get("run") or {}).get("usage") or {}
            out.append({"run": run, "q": f"{iid}#{t.get('turn', n)}" if j.get("turns") else iid,
                        "s": t.get("total_s") or 0, "first": t.get("first_words_s"),
                        "cost": u.get("cost_usd_estimate") or 0,
                        "tin": sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
                        "tout": u.get("output_tokens") or 0, "err": t.get("error")})
    return out


def main(argv):
    r = rows(argv[1])
    if not r:
        print("no answers found")
        return 1
    if "--per" in argv:
        for x in r:
            print(f"{x['run']} {x['q']:10s} {x['s']:7.1f}s first {x['first']}  ${x['cost']:.3f}  out {x['tout']}" + (f"  ERROR {x['err']}" if x["err"] else ""))
    n = len(r)
    print(f"questions {n}  errors {sum(bool(x['err']) for x in r)}")
    print(f"seconds/question: mean {st.mean(x['s'] for x in r):.1f}  median {st.median(x['s'] for x in r):.1f}  max {max(x['s'] for x in r):.1f}")
    print(f"cost/question USD: mean {st.mean(x['cost'] for x in r):.3f}  total {sum(x['cost'] for x in r):.2f}   "
          f"tokens/question in {st.mean(x['tin'] for x in r):.0f} out mean {st.mean(x['tout'] for x in r):.0f} median {st.median(x['tout'] for x in r):.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
