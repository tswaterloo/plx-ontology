#!/bin/bash
# run_set.sh STAGE OUT SHA HOST [IDS]: one run of the staged set at SHA on a Spark (owner eval reader, in-process
# API, the Spark's standby as plx_eval, nothing sent). Called by run.sh, which stages STAGE/{code,data}.
# Ask settings are live's (live_env.py; any drift fails the run, exit 4); PLX_ASK_MODEL / PLX_ASK_EFFORT set by
# the caller replace live's and are written to OUT/settings.txt as differing from live.
# Answers: OUT/root/runs/held/<id>.json (answer, run.calls = the tool trace, run.usage with tokens and cost).
set -uo pipefail
stage=${1:?stage} OUT=${2:?out} sha=${3:?sha} host=${4:?host} ids=${5:-}
code=$stage/code data=$stage/data
mkdir -p -m 700 "$OUT/app-data/instruct" "$OUT/root" "$OUT/traces"
want_model=${PLX_ASK_MODEL:-} want_effort=${PLX_ASK_EFFORT:-}
for v in $(env | cut -d= -f1 | grep -E 'KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|DSN'); do unset "$v"; done
live=$(python3 "$code/live_env.py" "$data/owner-host/host.json") || { echo "run_set: the bench cannot match live (above); no run" >&2; exit 4; }
eval "$live"
{
  echo "sha=$sha host=$host workers=$ASK_WORKERS conc=${CONC:-3}"
  for n in PLX_ASK_MODEL PLX_ASK_EFFORT; do
    w=want_${n#PLX_ASK_}; w=${w,,}; w=${!w}
    if [ -n "$w" ] && [ "$w" != "${!n}" ]; then echo "$n=$w (live: ${!n}) DIFFERS FROM LIVE"; export "$n=$w"; else echo "$n=${!n} (live)"; fi
  done
  echo "PLX_ASK_CHECK=${PLX_ASK_CHECK:-} PLX_ASK_SIMPLE=${PLX_ASK_SIMPLE:-} PLX_SEARCH=${PLX_SEARCH:-} PLX_HUMANIZE=${PLX_HUMANIZE:-} (live)"
} > "$OUT/settings.txt"
eval "$(grep -E '^(export )?(PLX_EVAL_READER|PLX_EXCLUDED_PEOPLE[A-Z_]*|PLX_WORKBENCH_STATE_DIR)=' ~/.config/plx/plx.env | sed 's/^export //; s/^/export /')"
eval "$(grep -hE '^(export )?PLX_WORKBENCH_SESSION_SECRET=' ~/.config/plx/workbench-session.env | tail -n 1 | sed 's/^export //; s/^/export /')"
ASK_EVAL_DATA=$data bash "$code/mint_owner.sh" "$OUT/access-link" 300 || { echo "run_set: owner ticket mint failed" >&2; exit 3; }
API="--dev --dev-ticket-login --state-dir /data/plx-state --host-config $data/owner-host/host.json --ask --ask-workers $ASK_WORKERS --pg-dsn postgresql:///plx --app-data-dir $OUT/app-data --session-store $OUT/app-data/app-sessions.json --warm-hosts 0 --warm 0 --section-workers 0 --read-workers 1"
export PLX_ONTOLOGY_PG=${PLX_ONTOLOGY_PG:-only} PLX_PG_FACTS_DIR=$OUT/app-data/pg-facts PLX_PG_FACTS_KEEPER=0 PLX_I13_NOWHOLE=1 PLX_ASK_SPARES=${PLX_ASK_SPARES:-3}
export PLX_ACD_TRACE_DIR=$OUT/traces PLX_BENCH_UPLOAD_DIR=$OUT/app-data/instruct CONC=${CONC:-3} BENCH_ITEMS=$data/set/items.json BENCH_DATA=$data
export SPARK_PG=standby
${SPARK_RUN_SH:-/data/plx-releases/current/deploy/spark/spark_run.sh} --host "$host" --sha "$sha" --name "ask-eval-$(basename "$OUT")" \
  --ship "$code" --ship "$data" --out "$OUT" \
  --env PLX_WORKBENCH_SESSION_SECRET --env PLX_EVAL_READER --env CONC --env BENCH_ITEMS --env BENCH_DATA \
  -- env PYTHONPATH="$code/hook:/data/OntologyProject" PATH="$code/bin:/data/venv/bin:/usr/local/bin:/usr/bin:/bin" \
     python3 "$code/bench.py" "$API" "" "$OUT/access-link" "$OUT/root" "$ids" > "$OUT.bench.out" 2> "$OUT.bench.err"
rc=$?
# the logs live beside OUT while the job runs: spark_run copies OUT back from the Spark at the end
mv -f "$OUT.bench.out" "$OUT/bench.out"; mv -f "$OUT.bench.err" "$OUT/bench.err"
[ "$rc" = 0 ] || { echo "run_set: the bench exited $rc; last lines of its stderr:" >&2; tail -n 15 "$OUT/bench.err" >&2; }
rm -f "$OUT/access-link"
exit $rc
