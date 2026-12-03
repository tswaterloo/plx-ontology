#!/bin/bash
# plx-work-graph's runner: derive weekly role owners on a Spark against its hot standby DB
# and synced state copy (read-only), ship back roles-derived.json into a staging directory,
# and atomically install it into the box's work-graph path. Falls back to the box only when
# no Spark is reachable or Spark setup fails (exit 95-97). Usage:
#   work_graph.sh [TARGET_JSON] [WORK_DIR] [autopilot_roster args...]
set -uo pipefail
umask 077
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
target=${1:-/data/plx-state/work-graph/roles-derived.json}
work=${2:-/data/scratch/plx-work-graph}
if [ $# -ge 2 ]; then
  shift 2
else
  shift $#
fi
if [ $# -gt 0 ]; then
  roster_args=("$@")
else
  roster_args=(--store /data/plx-state/projection/ontology.sqlite --source postgres --role all --days 91)
fi
py=${WORK_GRAPH_PYTHON:-/data/venv/bin/python3}
spark_run=${WORK_GRAPH_SPARK_RUN:-$here/spark_run.sh}
host=${SPARK_HOST:-sb4ec}

sha=${WORK_GRAPH_SHA:-}
if [ -z "$sha" ] && [ -r "$root/RELEASE.json" ]; then
  sha=$(python3 - "$root/RELEASE.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["sha"])
PY
  ) || sha=""
fi

mkdir -p -m 700 "$work" "$(dirname "$target")"
staged="$work/roles-derived.json"
rm -f "$staged"

if [ -n "$sha" ] && [ "${WORK_GRAPH_FORCE_LOCAL:-0}" != 1 ]; then
  SPARK_SKIP_LOGIN_CHECK=1 SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-8} \
    SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-40} \
    "$spark_run" --host "$host" --sha "$sha" --state copy --pg standby \
    --name plx-work-graph --out "$work" -- \
    env PLX_ONTOLOGY_PG=only /data/venv/bin/python3 -m operating.autopilot_roster \
    "${roster_args[@]}" --out "$staged"
  rc=$?
  if [ "$rc" = 0 ] && [ -s "$staged" ]; then
    install -m 600 "$staged" "$target.tmp.$$" && mv -f "$target.tmp.$$" "$target"
    exit $?
  fi
  if [ "$rc" -ne 95 ] && [ "$rc" -ne 96 ] && [ "$rc" -ne 97 ]; then
    exit "$rc"
  fi
  echo "work_graph: Spark $host unavailable (exit $rc); falling back to local box" >&2
fi

cd "$root" || exit 2
exec env PLX_ONTOLOGY_PG=only "$py" -m operating.autopilot_roster "${roster_args[@]}" --out "$target"
