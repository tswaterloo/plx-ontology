#!/usr/bin/env bash
# run.sh <sha> [--set hard20] [--k 1] [--effort E] [--model M] [--host s7d3d] [--judge-host s7d3d]
#        [--judge reasoned|strict|facts|none] [--ids a,b] [--tag T]
# K runs of one Ask question set against <sha> on a Spark, then one judge call over all K, then the mean pass
# count with its spread, and seconds, cost and tokens per question. Ask settings are LIVE's (live_env.py);
# --effort / --model replace live's for this run only (said in each run's settings.txt). Nothing here writes to
# the release, the live API, the database or a service; the owner ticket mint is the operator's audited act.
#   Data: ASK_EVAL_DATA (default /data/plx-state/eval): sets/<set>/{items.json,...}, att/, owner-host/, rekey-cache/.
#   Results: $ASK_EVAL_DATA/runs/<set>/<sha>-<tag>-<stamp>/{r1..rK, jroot, grade/, run.log, settings}.
# Concurrency: CONC Ask sessions at once (default 3), JUDGE_CONC graders (default 3).
# --judge facts: no model; each item's facts (the set's facts.json) read from the standby at grading time
# (judge/judge_facts.py), printed as n of m items right with what was not checked.
# --judge none: answers only (a person grades them). One run moves HARD20 by about +/-3.6 items with no code
# change: quote a mean of k>=3 and compare releases or settings with compare.py A/grade/rg.json B/grade/rg.json.
# Exit: 0 scored (or answered, --judge none); 1 a run lost answers or the judge failed (no score is printed);
# 2 usage; 4 the bench cannot match live.
set -uo pipefail
here=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
repo=$(git -C "$here" rev-parse --show-toplevel)
DATA=${ASK_EVAL_DATA:-/data/plx-state/eval}
sha=${1:?usage: run.sh <sha> [--set S] [--k N] [--effort E] [--model M] [--host H] [--judge-host H] [--judge J] [--ids a,b]}; shift
set_name=hard20 k=1 effort="" model="" host=s7d3d jhost=s7d3d judge=reasoned ids="" tag=""
while [ $# -gt 0 ]; do case "$1" in
  --set) set_name=$2; shift 2;; --k) k=$2; shift 2;; --effort) effort=$2; shift 2;; --model) model=$2; shift 2;;
  --host) host=$2; shift 2;; --judge-host) jhost=$2; shift 2;; --judge) judge=$2; shift 2;; --ids) ids=$2; shift 2;;
  --tag) tag=$2; shift 2;; *) echo "run.sh: unknown option $1" >&2; exit 2;; esac; done
[[ "$k" =~ ^[1-9][0-9]?$ ]] || { echo "run.sh: --k is 1..99" >&2; exit 2; }
case "$judge" in reasoned|strict|facts|none) ;; *) echo "run.sh: --judge is reasoned, strict, facts or none" >&2; exit 2;; esac
[ -f "$DATA/sets/$set_name/items.json" ] || { echo "run.sh: no set $DATA/sets/$set_name/items.json" >&2; exit 2; }
sha=$(git -C "$repo" rev-parse --verify -q "$sha^{commit}") || { echo "run.sh: unknown commit (fetch it first)" >&2; exit 2; }
short=${sha:0:10}
for v in $(env | cut -d= -f1 | grep -E 'KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|DSN'); do unset "$v" || true; done
[ -n "$effort" ] && export PLX_ASK_EFFORT=$effort
[ -n "$model" ] && export PLX_ASK_MODEL=$model
tag=${tag:-$(echo "${model:-live}-${effort:-live}" | tr -c 'A-Za-z0-9.\n-' '_')}
name=$short-$tag-$(date +%m%d-%H%M%S)
final=$DATA/runs/$set_name/$name
# spark_run ships nothing from /data/plx-state or a checkout: the run works in a staging copy (code, data, out)
# and its results move to $final at the end. Losing the stage loses only a run in flight.
stage=${ASK_EVAL_STAGE:-/data/scratch/ask-eval-stage}/$name
mkdir -p -m 700 "$stage/code" "$stage/data/set" "$stage/out/jroot/runs" "$(dirname "$final")"
cp -r "$here"/. "$stage/code/"; find "$stage/code" -name __pycache__ -prune -exec rm -rf {} +
cp -r "$DATA/sets/$set_name"/. "$stage/data/set/"; cp -r "$DATA/owner-host" "$stage/data/owner-host"
[ -d "$DATA/att" ] && cp -r "$DATA/att" "$stage/data/att"
expected=$(python3 - "$stage/data/set/items.json" "$ids" <<'PY'
import json, sys
items = json.load(open(sys.argv[1]))["items"]; ids = [i for i in sys.argv[2].split(",") if i]
print(len([i for i in items if not ids or i["id"] in ids or i["id"][3:] in ids]))
PY
)
out=$stage/out
{
  echo "=== ask_eval $set_name $short k=$k effort=${effort:-live} model=${model:-live} items=$expected host=$host judge=$judge STARTED $(date -u +%FT%TZ) ==="
  cd "$repo"
  lost=0
  for i in $(seq 1 "$k"); do
    ionice -c 3 nice -n 10 bash "$stage/code/run_set.sh" "$stage" "$out/r$i" "$sha" "$host" "$ids"; rc=$?
    got=$(find "$out/r$i/root/runs/held" -maxdepth 1 -name '*.json' 2>/dev/null | wc -l)
    errs=$(python3 -c 'import glob,json,sys
n=0
for p in glob.glob(sys.argv[1]+"/*.json"):
    d=json.load(open(p)); n+=sum(1 for t in (d.get("turns") or [d]) if t.get("error"))
print(n)' "$out/r$i/root/runs/held" 2>/dev/null || echo "?")
    seen=$(python3 -c 'import collections,json,sys
c=collections.Counter()
for l in open(sys.argv[1]):
    d=json.loads(l); c[str(d.get("model"))+"/"+str(d.get("effort"))]+=1
print(" ".join(f"{k}x{v}" for k,v in c.items()) or "none")' "$out/r$i/traces/sessions.jsonl" 2>/dev/null || echo none)
    echo "run $i rc=$rc answers=$got/$expected turn-errors=$errs sessions(model/effort)=$seen at $(date -u +%FT%TZ)"
    [ "$rc" = 4 ] && { echo "the bench cannot match live: stopped"; lost=4; break; }
    [ "$got" = "$expected" ] || { echo "run $i LOST ANSWERS ($got of $expected): no score will be given"; lost=1; }
    if [ -d "$out/r$i/root/runs/held" ]; then
      cp -r "$out/r$i/root/runs/held" "$out/jroot/runs/r$i"
      # the repository on the path: a PDF is read by the product's own reader (read_pages)
      PYTHONPATH="$(cd "$here/../.." && pwd)" /data/venv/bin/python3 "$stage/code/files_text.py" "$out/r$i" "$out/jroot/runs/r$i"
    fi
  done
  jrc=$lost
  if [ "$lost" = 0 ] && [ "$judge" != none ]; then
    export JUDGE_CONC=${JUDGE_CONC:-3} SPARK_PG=standby
    [ "$k" -ge 3 ] && export GRADINGS=${GRADINGS:-1}
    mkdir -p "$out/grade" "$DATA/rekey-cache/$set_name"
    jsha=${JUDGE_SHA:-$(basename "$(readlink -f /data/plx-releases/current)" | cut -d- -f1)}   # the live release judges; JUDGE_SHA only before a judge change has landed
    if [ "$judge" = reasoned ]; then
      ionice -c 3 nice -n 10 /data/plx-releases/current/deploy/spark/spark_run.sh --host "$jhost" --pg standby --state none --sha "$jsha" \
        --name "ask-eval-judge-$name" --ship "$stage/code" --ship "$stage/data" --ship "$out/jroot" --out "$out/grade" \
        -- env PYTHONPATH=/data/OntologyProject JUDGE_CONC="$JUDGE_CONC" python3 "$stage/code/judge/judge_reasoned.py" "$out/jroot" "$set_name" "$stage/data/set" "$out/grade/rg.json"
      jrc=$?; v=$out/grade/rg.json
    elif [ "$judge" = facts ]; then
      ionice -c 3 nice -n 10 /data/plx-releases/current/deploy/spark/spark_run.sh --host "$jhost" --pg standby --state none --sha "$jsha" \
        --name "ask-eval-judge-$name" --ship "$stage/code" --ship "$stage/data" --ship "$out/jroot" --out "$out/grade" \
        -- env PYTHONPATH=/data/OntologyProject python3 "$stage/code/judge/judge_facts.py" "$out/jroot" "$set_name" "$stage/data/set" "$out/grade/facts.json"
      jrc=$?; v=$out/grade/facts.json
    else
      cache=$stage/rekey-cache; mkdir -p -m 700 "$cache"; cp -r "$DATA/rekey-cache/$set_name"/. "$cache/"
      ionice -c 3 nice -n 10 /data/plx-releases/current/deploy/spark/spark_run.sh --host "$jhost" --pg standby --state none --sha "$jsha" \
        --name "ask-eval-judge-$name" --ship "$stage/code" --ship "$stage/data" --ship "$out/jroot" --out "$out/grade" --out "$cache" \
        -- env PYTHONPATH=/data/OntologyProject JUDGE_CONC="$JUDGE_CONC" CHECKLIST_CACHE="$cache" GRADINGS="${GRADINGS:-2}" \
           python3 "$stage/code/judge/judge_v2.py" "$out/jroot" "$set_name" "$stage/data/set" "$out/grade/v.json"
      jrc=$?; v=$out/grade/v.json; cp -r "$cache"/. "$DATA/rekey-cache/$set_name/"
    fi
    if [ "$jrc" = 0 ] && [ -s "$v" ] && [ "$judge" = facts ]; then [ -s "$out/grade/score.txt" ] || jrc=1   # judge_facts writes its own score
    elif [ "$jrc" = 0 ] && [ -s "$v" ]; then python3 "$stage/code/score.py" "$v" --json "$out/grade/score.json" > "$out/grade/score.txt" || jrc=1
    else jrc=1; fi
  fi
  echo "=== ask_eval $set_name $short FINISHED $(date -u +%FT%TZ) rc=$jrc ==="
  echo "$jrc" > "$out/rc"
} > "$out/run.log" 2>&1
rc=$(cat "$out/rc" 2>/dev/null || echo 1)
mkdir -p "$final" && cp -r "$out"/. "$final/" && chmod -R go-rwx "$final" && rm -rf -- "$stage"
echo "--- set=$set_name sha=$short k=$k effort=${effort:-live} model=${model:-live} items=$expected"
grep -E '^run [0-9]+ ' "$final/run.log"
if [ "$judge" != none ] && [ "$rc" = 0 ]; then cat "$final/grade/score.txt"
elif [ "$judge" != none ]; then echo "NO SCORE (rc=$rc): see $final/run.log" >&2; fi
python3 "$here/cost_time.py" "$final" || true
echo "run dir: $final"
exit "$rc"
