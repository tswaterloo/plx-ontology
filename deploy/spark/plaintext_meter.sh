#!/bin/bash
# plx-plaintext-meter's runner (FINAL-PLAN section 3: plaintext sensitive values, target 0). The
# count runs on a Spark against its own standby (spark_run.sh: read-only, never the box's
# Postgres; only the report, a few hundred KB, comes back); the box then checks the manifest's
# files on itself and, by one ssh call per Spark that tests each path and reads at most 4 bytes,
# on the Sparks, and publishes <state>/security/plaintext-meter.json for Admin -> Data health.
# A failed count is published as failed (the page says so), never left as the old number.
# Usage: plaintext_meter.sh [OUT_DIR]
set -uo pipefail
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
out=${1:-/data/scratch/plx-plaintext-meter}
state=${PLX_STATE_DIR:-/data/plx-state}
py=${METER_PYTHON:-/data/venv/bin/python3}
host=${SPARK_HOST:-s7d3d}
sha=${METER_SHA:-$("$py" -c 'import json, sys; print(json.load(open(sys.argv[1]))["sha"])' "$root/RELEASE.json")}
mkdir -p -m 700 "$out"
rm -f "$out/report.json"
cd "$root" || exit 1
SPARK_SKIP_LOGIN_CHECK=1 SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-4} SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-20} \
  "$here/spark_run.sh" --host "$host" --sha "$sha" --state none --pg standby --name plx-plaintext-meter --out "$out" -- \
  /data/venv/bin/python3 -m operating.crypto.plaintext_meter measure --dsn postgresql:///plx \
  --psql "${METER_PSQL:-psql}" --out "$out/report.json"
rc=$?
if [ "$rc" != 0 ] || [ ! -s "$out/report.json" ]; then
  "$py" -m operating.crypto.plaintext_meter publish --state-dir "$state" --failed "the count on $host exited $rc"
  exit 1
fi
exec "$py" -m operating.crypto.plaintext_meter publish --state-dir "$state" --report "$out/report.json" \
  --spark-host s7d3d --spark-host sb4ec
