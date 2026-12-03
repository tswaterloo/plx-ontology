#!/bin/bash
# plx-system-activity's runner: compute the daily 13-week per-person, per-system activity
# snapshot on a Spark over its synced read-only state copy, ship back system-activity.json
# into a staging directory, and atomically install it into <state>/system-activity.json
# (0640). Falls back to the local box only when no Spark is reachable or Spark setup fails
# (exit 95-97).
# Usage: system_activity.sh [STATE_DIR] [TARGET_JSON] [WORK_DIR] [extra operating.system_activity args...]
set -uo pipefail
umask 077
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
state=${1:-/data/plx-state}
target=${2:-$state/system-activity.json}
work=${3:-/data/scratch/plx-system-activity}
shift $(( $# >= 3 ? 3 : $# ))
extra=("$@")
py=${SYSACT_PYTHON:-/data/venv/bin/python3}
spark_run=${SYSACT_SPARK_RUN:-$here/spark_run.sh}
host=${SPARK_HOST:-sb4ec}

sha=${SYSACT_SHA:-}
if [ -z "$sha" ] && [ -r "$root/RELEASE.json" ]; then
  sha=$(python3 - "$root/RELEASE.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["sha"])
PY
  ) || sha=""
fi

mkdir -p -m 700 "$work" "$(dirname "$target")"
staged="$work/system-activity.json"
rm -f "$staged"

if [ -n "$sha" ] && [ "${SYSACT_FORCE_LOCAL:-0}" != 1 ]; then
  SPARK_SKIP_LOGIN_CHECK=1 SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-10} \
    SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-30} \
    "$spark_run" --host "$host" --sha "$sha" --state copy --pg standby \
    --name plx-system-activity --out "$work" -- \
    /data/venv/bin/python3 -m operating.system_activity \
    --state-dir "$state" --out "$staged" \
    --aliases "$state/system-actors.json" "${extra[@]}"
  rc=$?
  if [ "$rc" = 0 ] && [ -s "$staged" ]; then
    install -m 640 "$staged" "$target.tmp.$$" && mv -f "$target.tmp.$$" "$target"
    exit $?
  fi
  if [ "$rc" -ne 95 ] && [ "$rc" -ne 96 ] && [ "$rc" -ne 97 ]; then
    exit "$rc"
  fi
  echo "system_activity: Spark $host unavailable (exit $rc); falling back to local box" >&2
fi

cd "$root" || exit 2
exec "$py" -m operating.system_activity \
  --state-dir "$state" --out "$target" \
  --aliases "$state/system-actors.json" "${extra[@]}"
