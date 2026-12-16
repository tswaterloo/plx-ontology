#!/bin/bash
# plx-proactive-whole's runner: evaluate the whole-store proactive rules on a Spark, return
# only their fold payloads, apply them to the box's gap inbox, then use any time left for
# the vendor stage on the box. The Spark pass reads its state copy and hot standby; the
# shared inbox and the change feed are written only here. Usage:
#   proactive_whole.sh STATE_DIR HOST_CONFIG [OUT_DIR]
set -uo pipefail
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
state=${1:?state dir} config=${2:?host config} out=${3:-/data/scratch/plx-proactive-whole}
budget=${WHOLE_BUDGET_SECONDS:-6300} refresh=${WHOLE_REFRESH_SECONDS:-5400} bound=${WHOLE_BOUND:-400}
sha=${WHOLE_SHA:-$(python3 - "$root/RELEASE.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["sha"])
PY
)}
folds="$out/folds"
mkdir -p -m 700 "$folds"
started=$(date +%s)
host=${SPARK_HOST:-sb4ec}
rules=()
[ -z "${WHOLE_RULES:-}" ] || rules=(--whole-rules "$WHOLE_RULES")
# No usable standby (spark_run exit 94: the Spark's standby replayed no commit for over 10 min)
# is waited out, said each minute, for at most WHOLE_STANDBY_WAIT_SECONDS: 12-15 9:15 AM ET the
# pass found it 39 min behind (replay held by Spark reads' recovery conflicts, 5 min each) and
# failed, though it was current again 2 min later. The wait comes out of the Spark pass's own
# budget and refresh share, so the unit's timeout margin is unchanged.
wait_max=${WHOLE_STANDBY_WAIT_SECONDS:-900} poll=${WHOLE_STANDBY_POLL_SECONDS:-60} waited=0
[ "$wait_max" -le $((refresh / 2)) ] || wait_max=$((refresh / 2))   # the pass keeps most of its share
while :; do
  SPARK_SKIP_LOGIN_CHECK=1 SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-20} SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-40} \
    "$here/spark_run.sh" --host "$host" --sha "$sha" --state copy --pg standby \
    --name plx-proactive-whole --ship "$(dirname "$config")" --out "$folds" -- \
    env PLX_ONTOLOGY_PG=only /data/venv/bin/python3 -m operating.vendor_watch \
    --state-dir "$state" --config "$config" --refresh whole --refresh-seconds "$((refresh - waited))" \
    --budget-seconds "$((budget - waited))" --bound "$bound" --whole-export-dir "$folds" --stop-after-refresh \
    "${rules[@]}"
  spark_rc=$?
  [ "$spark_rc" = 94 ] && [ "$waited" -lt "$wait_max" ] || break
  echo "proactive_whole: no usable standby on $host; trying again in $poll s ($waited of $wait_max s waited)" >&2
  sleep "$poll"
  waited=$(( $(date +%s) - started ))
done
[ "$spark_rc" != 94 ] || echo "proactive_whole: no usable standby on $host after $waited s; the Spark pass did not run" >&2
if [ "${WHOLE_APPLY:-1}" = 1 ]; then
  /data/venv/bin/python3 -m operating.vendor_watch --state-dir "$state" --config "$config" \
    --apply-folds "$folds"
  apply_rc=$?
else
  apply_rc=0   # a rehearsal of the Spark pass only: nothing writes the live inbox
fi
now=$(date +%s)
left=$((budget - (now - started) - 60))   # the vendor stage's share, with a minute to end
if [ "$left" -gt 120 ]; then
  /data/venv/bin/python3 -m operating.vendor_watch --state-dir "$state" --config "$config" \
    --refresh never --budget-seconds "$left" --bound "$bound"
  vendor_rc=$?
else
  vendor_rc=0
fi
if [ "$spark_rc" = 0 ] && [ "$apply_rc" = 0 ] && [ "$vendor_rc" = 0 ]; then
  if [ "${WHOLE_APPLY:-1}" = 1 ]; then
    /data/venv/bin/python3 -m operating.ops_alarms_timers record-ok --state-dir "$state" --unit plx-proactive-whole.service || true
  fi
  exit 0
fi
exit 1
