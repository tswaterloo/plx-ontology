#!/usr/bin/env python3
"""score.py V.JSON [V.JSON ...] [--json OUT] [--ids] : the score of one release from one or more judged runs.

A single run of these sets moves by several items with no code change, so the score is the MEAN pass
count over the runs, with its spread; per-item pass rates show which items are stable and which flip.
Reads the reasoned judge's output (keys "<run>/<id>", field "verdict": pass, fail or undecidable),
judge_v2 output (field "pass") and v1 output (field "score" + "wrong_facts"). An undecidable verdict is
not a pass and is counted on its own line. A grading with no answers is an error (exit 2), never 0/0."""
import collections, json, math, sys

def passed(v):
    if "verdict" in v:
        return v["verdict"] == "pass"
    if "pass" in v:
        return bool(v["pass"])
    if "score" in v:
        return v.get("score") == 3 and not v.get("wrong_facts")
    raise ValueError("a grading entry with no verdict, pass or score field: " + ", ".join(sorted(v)))


def undecided(v):
    return v.get("verdict") == "undecidable"

def load(paths):
    runs = collections.defaultdict(dict)
    for n, p in enumerate(paths):
        for k, v in json.load(open(p)).items():
            run, iid = k.split("/", 1) if "/" in k else ("held", k)
            runs[f"{n}:{run}" if len(paths) > 1 else run][iid] = v
    if not runs:
        raise SystemExit("score: no graded answers in " + " ".join(paths) + " (a run or the judge produced nothing)")
    return runs

def summary(runs):
    ids = sorted({i for r in runs.values() for i in r})
    per_run = {r: sum(passed(v) for v in vs.values()) for r, vs in runs.items()}
    rate = {i: (sum(passed(vs[i]) for vs in runs.values() if i in vs), sum(1 for vs in runs.values() if i in vs)) for i in ids}
    k = len(runs); tot = list(per_run.values()); mean = sum(tot) / k
    sd = math.sqrt(sum((x - mean) ** 2 for x in tot) / (k - 1)) if k > 1 else None
    # spread a single run would have, from the per-item pass rates (binomial; a floor when k is small)
    model_sd = math.sqrt(sum((a / n) * (1 - a / n) for a, n in rate.values())) if k > 1 else None
    reasons = collections.Counter()
    for vs in runs.values():
        for v in vs.values():
            if "pass" in v and not v["pass"]:
                kinds = {("coverage" if r.startswith("must ") else "must_not" if r.startswith("must_not") else "form" if r.startswith("form")
                          else "data-gap guess" if r.startswith("guessed") else "wrong fact" if "wrong fact" in r else "judge/db") for r in v.get("fail_reasons") or ["judge/db"]}
                reasons.update(kinds)
    met = tot_req = 0
    for vs in runs.values():
        for v in vs.values():
            for r in v.get("requirements") or []:
                if r.get("part") == "must" and r.get("verdict") != "uncheckable":
                    tot_req += 1; met += r.get("verdict") == "met"
    undec = sum(undecided(v) for vs in runs.values() for v in vs.values())
    return {"undecidable": undec, "requirements_met": [met, tot_req], "items": len(ids), "runs": k, "per_run": per_run, "mean": round(mean, 2), "sd_between_runs": None if sd is None else round(sd, 2),
            "sd_single_run_model": None if model_sd is None else round(model_sd, 2), "se_of_mean": None if sd is None else round(sd / math.sqrt(k), 2),
            "always": sorted(i for i, (a, n) in rate.items() if a == n), "never": sorted(i for i, (a, n) in rate.items() if a == 0),
            "flipping": sorted(i for i, (a, n) in rate.items() if 0 < a < n), "rate": {i: f"{a}/{n}" for i, (a, n) in rate.items()},
            "fail_reasons": dict(reasons.most_common())}

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    out = sys.argv[sys.argv.index("--json") + 1] if "--json" in sys.argv else None
    if out in args: args.remove(out)
    s = summary(load(args))
    n = s["items"]
    print(f"runs {s['runs']}  items {n}  pass per run {list(s['per_run'].values())}")
    if s["se_of_mean"] is None:
        print(f"SCORE {s['mean']:.0f}/{n} ({100 * s['mean'] / n:.0f}%)  ONE RUN: no spread can be measured; on these sets a single run has moved by 3-4 items with no code change")
    else:
        print(f"MEAN {s['mean']}/{n} ({100 * s['mean'] / n:.0f}%)  +/- {1.96 * s['se_of_mean']:.1f} (95%)   "
              f"between-run sd {s['sd_between_runs']}  single-run sd from item rates {s['sd_single_run_model']}")
    if s["requirements_met"][1]:
        print(f"MUST requirements met: {s['requirements_met'][0]}/{s['requirements_met'][1]} ({100 * s['requirements_met'][0] / s['requirements_met'][1]:.0f}%)  (an answer passes only when all of its own are met, with no wrong fact)")
    if s["undecidable"]:
        print(f"UNDECIDABLE {s['undecidable']} answer(s): the grader gave no verdict; counted as not passed")
    print(f"always pass {len(s['always'])}  never pass {len(s['never'])}  flipping {len(s['flipping'])}")
    if s["fail_reasons"]:
        print("failed answers by reason (an answer can have several): " + ", ".join(f"{k} {v}" for k, v in s["fail_reasons"].items()))
    if "--ids" in sys.argv:
        print("always: " + " ".join(s["always"])); print("never:  " + " ".join(s["never"]))
        print("flip:   " + " ".join(f"{i}({s['rate'][i]})" for i in s["flipping"]))
    if out:
        json.dump(s, open(out, "w"), indent=1)
