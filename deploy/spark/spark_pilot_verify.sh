#!/bin/bash
# Run the 6-suite zero-LLM-cost real-data pilot verification harness on a Spark host
# against copied production state (--state copy) and the Spark's standby Postgres
# (--pg standby), never stressing the primary VM.
#
# Usage:
#   deploy/spark/spark_pilot_verify.sh [sha] [extra args for scripts/spark_pilot_verify.py...]
#
# Environment overrides:
#   SPARK_HOST          Primary Spark host (default: sb4ec; automatic fallback to s7d3d)
#   SPARK_FALLBACK_HOST Fallback Spark host when primary returns exit 96/97/98 (default: s7d3d)
#   SPARK_NO_FALLBACK   Set to 1 to disable host fallback
#   PILOT_ALLOW_PRIMARY Set to 1 to disable the --require-standby guard
#   PILOT_VERIFY_OUT    Output directory synced back from Spark (default: /data/scratch/pilot-verify)
#   SPARK_MEM_CAP_GB    Memory cap on the Spark scope (default: 8)
#   SPARK_CPU_WEIGHT    CPU weight on the Spark scope (default: 80)
#   SPARK_RUN_SH        Override path to spark_run.sh (default: /data/OntologyProject/deploy/spark/spark_run.sh)
set -uo pipefail
umask 077

here=$(dirname "$(readlink -f "$0")")
spark_run=${SPARK_RUN_SH:-/data/OntologyProject/deploy/spark/spark_run.sh}
[ -x "$spark_run" ] || spark_run="$here/spark_run.sh"
[ -x "$spark_run" ] || { echo "spark_pilot_verify: spark_run.sh not found at $spark_run" >&2; exit 2; }

sha="HEAD"
if [ $# -gt 0 ] && [[ "$1" != -* ]]; then
  sha=$1
  shift
fi

top=$(git rev-parse --show-toplevel 2>/dev/null || echo /data/OntologyProject)
resolved_sha=$(git -C "$top" rev-parse --verify -q "${sha}^{commit}" 2>/dev/null \
  || git -C /data/OntologyProject rev-parse --verify -q "${sha}^{commit}" 2>/dev/null) \
  || { echo "spark_pilot_verify: unknown commit $sha" >&2; exit 2; }

primary_host=${SPARK_HOST:-sb4ec}
fallback_host=${SPARK_FALLBACK_HOST:-s7d3d}
if [ "$primary_host" = "$fallback_host" ]; then
  fallback_host="sb4ec"
fi

out_dir=${PILOT_VERIFY_OUT:-/data/scratch/pilot-verify}
mkdir -p -m 700 "$out_dir"
json_out="$out_dir/pilot-verify-${resolved_sha:0:10}.json"

standby_args=()
if [ "${PILOT_ALLOW_PRIMARY:-0}" != "1" ]; then
  standby_args+=(--require-standby)
fi

run_on_host() {
  local host=$1
  shift
  echo "spark_pilot_verify: running ${resolved_sha:0:10} on $host (--state copy --pg standby)" >&2
  SPARK_SKIP_LOGIN_CHECK=1 \
  SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-8} \
  SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-80} \
    "$spark_run" \
      --host "$host" \
      --sha "$resolved_sha" \
      --state copy \
      --pg standby \
      --name plx-pilot-verify \
      --out "$out_dir" \
      -- \
      /data/venv/bin/python3 scripts/spark_pilot_verify.py \
        --state-dir /data/plx-state \
        --pg-dsn "dbname=plx" \
        --json-out "$json_out" \
        "${standby_args[@]+"${standby_args[@]}"}" \
        "$@"
}

run_on_host "$primary_host" "$@"
rc=$?

if { [ "$rc" -eq 96 ] || [ "$rc" -eq 97 ] || [ "$rc" -eq 98 ]; } && [ "${SPARK_NO_FALLBACK:-0}" != "1" ]; then
  echo "spark_pilot_verify: primary host $primary_host unavailable or standby unhealthy (exit $rc); falling back to $fallback_host" >&2
  run_on_host "$fallback_host" "$@"
  rc=$?
fi

if [ -s "$json_out" ]; then
  echo "spark_pilot_verify: JSON report saved at $json_out" >&2
fi
exit "$rc"
