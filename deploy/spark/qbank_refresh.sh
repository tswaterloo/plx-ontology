#!/bin/bash
# plx-qbank-refresh's runner: refresh the Ask question bank's truth SQL on a Spark
# against its hot standby DB (read-only as plx_eval), copying back only QBANK_DIR
# (tune.jsonl + holdout/holdout.jsonl). Falls back to the box only when no Spark is
# reachable or Spark setup fails (exit 95-97). Usage:
#   qbank_refresh.sh [QBANK_DIR]
set -uo pipefail
umask 077
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
qdir=${1:-${QBANK_DIR:-/data/scratch/qbank}}
workers=${QBANK_WORKERS:-12}
conns=${QBANK_PG_CONNS:-6}
py=${QBANK_PYTHON:-/data/venv/bin/python3}
spark_run=${QBANK_SPARK_RUN:-$here/spark_run.sh}
host=${SPARK_HOST:-s7d3d}

sha=${QBANK_SHA:-}
if [ -z "$sha" ] && [ -r "$root/RELEASE.json" ]; then
  sha=$(python3 - "$root/RELEASE.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["sha"])
PY
  ) || sha=""
fi

mkdir -p -m 700 "$qdir"
if [ -n "$sha" ] && [ "${QBANK_FORCE_LOCAL:-0}" != 1 ]; then
  SPARK_SKIP_LOGIN_CHECK=1 SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-8} \
    SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-40} \
    "$spark_run" --host "$host" --sha "$sha" --state none --pg standby \
    --name plx-qbank-refresh --out "$qdir" -- \
    env QBANK_DIR="$qdir" QBANK_PG_CONNS="$conns" PLX_EVAL_HOME=/tmp/plx-eval-qbank \
    /data/venv/bin/python3 -m evals.qbank.bank refresh --workers "$workers"
  rc=$?
  if [ "$rc" -ne 95 ] && [ "$rc" -ne 96 ] && [ "$rc" -ne 97 ]; then
    exit "$rc"
  fi
  echo "qbank_refresh: Spark $host unavailable (exit $rc); falling back to local box" >&2
fi

cd "$root" || exit 2
exec env QBANK_DIR="$qdir" QBANK_PG_CONNS="$conns" \
  PLX_EVAL_HOME="${PLX_EVAL_HOME:-$HOME/.cache/plx-eval/evals.qbank.bank}" \
  "$py" -m evals.qbank.bank refresh --workers "$workers"
