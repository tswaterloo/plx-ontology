#!/bin/bash
# plx-precedence-measure's runner: measure system-of-record agreement on a Spark against
# its hot standby DB (read-only), ship back measured.json into a staging directory, and
# atomically install it into the box's state path. Falls back to the box only when no
# Spark is reachable or Spark setup fails (exit 95-97). Usage:
#   precedence_measure.sh [TARGET_JSON] [WORK_DIR]
set -uo pipefail
umask 077
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
target=${1:-/data/plx-state/precedence/measured.json}
work=${2:-/data/scratch/plx-precedence}
py=${PRECEDENCE_PYTHON:-/data/venv/bin/python3}
spark_run=${PRECEDENCE_SPARK_RUN:-$here/spark_run.sh}
host=${SPARK_HOST:-s7d3d}

sha=${PRECEDENCE_SHA:-}
if [ -z "$sha" ] && [ -r "$root/RELEASE.json" ]; then
  sha=$(python3 - "$root/RELEASE.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["sha"])
PY
  ) || sha=""
fi

mkdir -p -m 700 "$work" "$(dirname "$target")"
staged="$work/measured.json"
rm -f "$staged"

if [ -n "$sha" ] && [ "${PRECEDENCE_FORCE_LOCAL:-0}" != 1 ]; then
  SPARK_SKIP_LOGIN_CHECK=1 SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-8} \
    SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-40} \
    "$spark_run" --host "$host" --sha "$sha" --state none --pg standby \
    --name plx-precedence-measure --out "$work" -- \
    /data/venv/bin/python3 -m operating.source_precedence --pg-dsn "dbname=plx" --out "$staged"
  rc=$?
  if [ "$rc" = 0 ] && [ -s "$staged" ]; then
    install -m 600 "$staged" "$target.tmp.$$" && mv -f "$target.tmp.$$" "$target"
    exit $?
  fi
  if [ "$rc" -ne 95 ] && [ "$rc" -ne 96 ] && [ "$rc" -ne 97 ]; then
    exit "$rc"
  fi
  echo "precedence_measure: Spark $host unavailable (exit $rc); falling back to local box" >&2
fi

cd "$root" || exit 2
exec "$py" -m operating.source_precedence --pg-dsn "dbname=plx" --out "$target"
