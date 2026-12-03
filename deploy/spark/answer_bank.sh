#!/bin/bash
# plx-answer-bank's runner: build the company questionnaire answer bank on a Spark against
# its hot standby DB (read-only), ship back bank.json into a staging directory, and
# atomically install it into <state>/answer-bank/bank.json (0640). Skips cleanly when the
# kept bank is already current for the served data stamp; falls back to the local box only
# when no Spark is reachable or Spark setup fails (exit 95-97).
# Usage: answer_bank.sh [STATE_DIR] [WORK_DIR]
set -uo pipefail
umask 027
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
state=${1:-/data/plx-state}
work=${2:-/data/scratch/plx-answer-bank}
py=${ANSWER_BANK_PYTHON:-/data/venv/bin/python3}
spark_run=${ANSWER_BANK_SPARK_RUN:-$here/spark_run.sh}
host=${SPARK_HOST:-sb4ec}
target="$state/answer-bank/bank.json"

# Fast local staleness check (a few ms): skip Spark entirely when the bank is already current.
if "$py" - "$target" <<'PY'
import json, sys, time
from pathlib import Path
from operating import answer_bank_store as ab
p = Path(sys.argv[1])
stamp = ab._data_stamp()
if stamp is not None and p.is_file():
    try:
        kept = json.loads(p.read_text(encoding="utf-8"))
        if (kept.get("data_stamp") == stamp and kept.get("version") == ab.VERSION
                and time.time() - float(kept.get("built_epoch") or 0) < ab.MAX_AGE_SECONDS / 2):
            sys.exit(0)
    except (OSError, ValueError, TypeError):
        pass
sys.exit(1)
PY
then
  echo "answer_bank_store: current" >&2
  exit 0
fi

sha=${ANSWER_BANK_SHA:-}
if [ -z "$sha" ] && [ -r "$root/RELEASE.json" ]; then
  sha=$(python3 - "$root/RELEASE.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["sha"])
PY
  ) || sha=""
fi

mkdir -p -m 750 "$work" "$(dirname "$target")"
staged="$work/bank.json"
rm -f "$staged"

if [ -n "$sha" ] && [ "${ANSWER_BANK_FORCE_LOCAL:-0}" != 1 ]; then
  SPARK_SKIP_LOGIN_CHECK=1 SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-8} \
    SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-30} \
    "$spark_run" --host "$host" --sha "$sha" --state copy --pg standby \
    --name plx-answer-bank --out "$work" -- \
    env PLX_ONTOLOGY_PG=only /data/venv/bin/python3 -m operating.answer_bank_store \
    build --state-dir "$state" --out "$staged"
  rc=$?
  if [ "$rc" = 0 ] && [ -s "$staged" ]; then
    install -m 640 "$staged" "$target.tmp.$$" && mv -f "$target.tmp.$$" "$target"
    exit $?
  fi
  if [ "$rc" -ne 95 ] && [ "$rc" -ne 96 ] && [ "$rc" -ne 97 ]; then
    exit "$rc"
  fi
  echo "answer_bank: Spark $host unavailable (exit $rc); falling back to local box" >&2
fi

cd "$root" || exit 2
exec "$py" -m operating.answer_bank_store build --state-dir "$state" --if-stale
