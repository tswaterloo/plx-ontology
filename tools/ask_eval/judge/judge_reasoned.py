#!/usr/bin/env python3
"""judge_reasoned.py JROOT SET SETDIR OUT.json : an Opus analyst (claude-opus-5-5, high effort) grades each answer with
read-only database access, re-derives the figures itself, judges the reasoning, flags a wrong key instead of failing the answer.
Writes OUT.json (per answer), OUT.keyflags.txt (flags on the key), prints the score lines. Run on a Spark by judge_reasoned.sh."""
import glob, json, os, sys, importlib.util, concurrent.futures as cf, subprocess
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("judge_v2", os.path.join(HERE, "judge_v2.py")); J = importlib.util.module_from_spec(spec); spec.loader.exec_module(J)
MODEL = os.environ.get("REASONED_MODEL", "claude-opus-5-5"); EFFORT = os.environ.get("REASONED_EFFORT", "high")
RUBRIC = open(os.path.join(HERE, "reasoned_rubric.txt")).read()

def claude(prompt):
    from operating.card_text import run_model
    cmd = ["claude", "-p", "--model", MODEL, "--effort", EFFORT, "--output-format", "json", "--strict-mcp-config", "--no-session-persistence",
           "--tools", "Bash", "--allowedTools", "Bash(psql:*)", "--max-turns", os.environ.get("REASONED_TURNS", "30")]
    try:
        r = run_model(cmd, input=prompt, capture_output=True, text=True, timeout=1500, env=J.env_clean(), cwd="/tmp")
        m = json.loads(r.stdout)
    except Exception as e:  # noqa: BLE001 - said in the verdict's why (undecidable), never a silent pass or fail
        return "", 0.0, f"{type(e).__name__}: {str(e)[:200]}"
    return m.get("result") or "", m.get("total_cost_usd") or 0.0, None

def grade(path, S):
    d = json.load(open(path)); iid = os.path.basename(path)[:-5]
    at, text, ev, charts, files, error, secs = S.answer(d)
    at = at or J.now_et(os.path.getmtime(path))
    it = S.items[iid]
    prompt = (f"{RUBRIC}\n\nANSWERED_AT: {at} (America/New_York)\nGRADED_AT: {J.now_et()} (America/New_York)\nQUESTION: {S.question(iid)}\n"
              f"REFERENCE NOTES (not a formula): {it.get('expected') or it.get('expect')}\nGRADING HINT: {(it.get('grading') or {}).get('must','')}\nMUST NOT: {(it.get('grading') or {}).get('must_not','')}\n"
              f"ERROR: {error}\n\nANSWER:\n{text}\n\nWHAT THE ASSISTANT READ (its tool trace, truncated):\n{J.cut(ev, 30000, 'TRACE')}")
    cost = 0.0; v = None; errs = []
    for a in range(2):
        txt, c, e = claude(prompt + ("" if a == 0 else "\n\nFinish with ONLY the JSON object on the last line."))
        cost += c; v = J.last_json(txt)
        if e: errs.append(e)
        if v and v.get("verdict"): break
    if not v or not v.get("verdict"):
        v = {"verdict": "undecidable", "why": "grader reply unreadable" + (" (" + "; ".join(errs) + ")" if errs else ""),
             "checks": [], "key_flag": "", "reasoning_holds": None}
    v.update(id=iid, grader_cost_usd=round(cost, 3), answer_seconds=secs, answer_cost_usd=sum(((t.get("run") or {}).get("usage") or {}).get("cost_usd_estimate") or 0 for t in (d.get("turns") or [d])))
    return v

if __name__ == "__main__":
    root, set_name, set_dir, out = sys.argv[1:5]
    S = J.Hard20(set_dir) if set_name == "hard20" else J.Private45(set_dir)
    extra = os.path.join(set_dir, "rubric_extra.txt")   # a set's own grading addendum (open1208: investigative items)
    if os.path.exists(extra):
        RUBRIC = RUBRIC + open(extra).read()
    paths = sorted(glob.glob(os.path.join(root, "runs", "r*", "*.json")))
    if not paths:
        sys.exit("judge_reasoned: no answers under " + root + "/runs/r*/ (the runs produced nothing): no score")
    with cf.ThreadPoolExecutor(int(os.environ.get("JUDGE_CONC", "5"))) as ex:
        res = list(ex.map(lambda p: (os.path.basename(os.path.dirname(p)) + "/" + os.path.basename(p)[:-5], grade(p, S)), paths))
    json.dump(dict(res), open(out, "w"), indent=1)
    flags = [f"{k}: {v['key_flag']}" for k, v in res if v.get("key_flag")]
    open(out[:-5] + ".keyflags.txt", "w").write("\n".join(flags) + ("\n" if flags else ""))
    n = len(res); p = sum(v["verdict"] == "pass" for _, v in res); u = sum(v["verdict"] == "undecidable" for _, v in res)
    ck = [c for _, v in res for c in v.get("checks") or []]; ok = sum(c.get("result") == "verified" for c in ck); bad = sum(c.get("result") == "wrong" for c in ck)
    lines = [f"REASONED GRADE ({MODEL}, {EFFORT}) answers {n}  pass {p}/{n} ({100*p//max(n,1)}%)  fail {sum(v['verdict']=='fail' for _,v in res)}  undecidable {u}  key-flagged {len(flags)}",
             f"checks verified {ok}/{len(ck)}  wrong {bad}  reasoning holds {sum(bool(v.get('reasoning_holds')) for _,v in res)}/{n}  grader cost ${sum(v['grader_cost_usd'] for _,v in res):.2f}"]
    for k, v in res: lines.append(f"  {k} {v['verdict']}: {str(v.get('why'))[:300]}")
    open(out[:-5] + ".score.txt", "w").write("\n".join(lines) + "\n"); print("\n".join(lines))
