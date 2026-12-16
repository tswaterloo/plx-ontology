#!/bin/bash
# plx-document-readings' runner: the documents no model reading covers yet are read on BOTH
# Sparks (operating/document_readings.py export --unread, shard 0/2 on s7d3d and 1/2 on
# sb4ec, each against its own standby: no box Postgres read, no blob shipped; the box sends
# only the commit's git objects), the readings come back (Spark to box: ingress, free) and
# the box loads them and attaches them to the objects holding each document (apply: one
# transaction, nothing withheld). A host that fails or is unreachable is said on stderr and
# makes the run fail (the unit's failure alarm) after the other host's readings are loaded,
# so one Spark down never stops the other's work.
# Usage: document_readings.sh [OUT_DIR]
# Env: DOC_READINGS_HOSTS (default "s7d3d sb4ec"), DOC_READINGS_ESCALATE (Claude model for the
#   reading and the mapping, default haiku), DOC_READINGS_LOCAL_URL_<HOST> / _MODEL_<HOST>
#   (a local OpenAI-compatible server already running on that Spark: read there first),
#   DOC_READINGS_TYPES (what to read, operating/document_readings.py --types: default
#   "records", the document record types, ~180k documents, new ones ~1-2k a day; "records,files"
#   adds every attachment and SharePoint file, ~1.15M documents, new ones ~10-15k a day
#   (measured 12-09 on the sb4ec standby): read those only with a local server, never on
#   Claude alone), DOC_READINGS_APPLY=0 (read and load, attach nothing),
#   DOC_READINGS_SECONDS (each host begins no new page of 1,000 documents after this many
#   seconds and hands back what it read; the next run reads the rest; unset: no bound).
set -uo pipefail
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
out=${1:-/data/scratch/plx-document-readings}
py=${DOC_READINGS_PYTHON:-/data/venv/bin/python3}
sha=${DOC_READINGS_SHA:-$(python3 - "$root/RELEASE.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["sha"])
PY
)}
read -r -a hosts <<< "${DOC_READINGS_HOSTS:-s7d3d sb4ec}"
n=${#hosts[@]}
[ "$n" -ge 1 ] || { echo "document_readings: no host" >&2; exit 2; }
# This runner always maps with Claude, even after a local reading. Match the
# client's configured home to the profile mounted by spark_run_remote.mounts.
home=${PLX_CHAT_ASK_CLAUDE_HOME:-/var/lib/plx-autopilot/claude-home}
case "${home%/}" in
  /var/lib/plx-autopilot/claude-home) profile=autopilot ;;
  /var/lib/plx-workbench) profile=plx-workbench ;;
  *) echo "document_readings: unmapped Claude home" >&2; exit 2 ;;
esac
# Model calls run on the app's model accounts (owner 12-10/12-13: UAT first, COS while UAT is
# over its limit; operating/model_account.py), never a person's login: spark_run gives each
# Spark the account chosen now on ssh stdin, never on disk there or in a log. Without any app
# token the run stops and says so. A Spark run the account refuses (rate_limit,
# authentication) marks that account; when that moves the choice the host is read once more on
# the next account. The model_account:* alarms (ops_alarms) go to a person when no account is
# usable or a login is refused.
if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}${PLX_AI_FALLBACK_OAUTH_TOKEN:-}" ]; then
  echo "document_readings: no app model account token (/etc/plx/ai-account-*.env): nothing read" >&2
  python3 "${PLX_UNIT_ALARM:-/usr/local/lib/plx-ops/unit_alarm.py}" raise model_account:document_readings \
    "Document readings have no app model account token (/etc/plx/ai-account-uat.env, ai-account-cos.env): nothing is read" \
    > /dev/null 2>&1 || echo "document_readings: could not raise the alarm" >&2
  exit 2
fi
account() { (cd "$root" && python3 -m operating.model_account "$@"); }
refused() {   # the account-refusal reason in a host's counts.json, or nothing
  python3 -c 'import json,sys
try:
    c = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    sys.exit(0)
r = c.get("reason") if c.get("status") == "blocked" else None
print(r if r in ("authentication", "rate_limit") else "")' "$1/counts.json"
}
read_host() {   # I HOST DIR: one Spark's share, again on the next account once if refused
  local i=$1 h=$2 d=$3 used why try
  up=$(echo "$h" | tr 'a-z' 'A-Z')
  url_var="DOC_READINGS_LOCAL_URL_$up" model_var="DOC_READINGS_LOCAL_MODEL_$up"
  local_args=()
  if [ -n "${!url_var:-}" ]; then
    local_args=(--local-url "${!url_var}" --local-model "${!model_var:-local}")
  fi
  type_args=(--types "${DOC_READINGS_TYPES:-records}")
  budget_args=()
  if [ -n "${DOC_READINGS_SECONDS:-}" ]; then
    [[ "$DOC_READINGS_SECONDS" =~ ^[1-9][0-9]*$ ]] || { echo "document_readings: DOC_READINGS_SECONDS is no whole number of seconds" >&2; return 2; }
    budget_args=(--seconds "$DOC_READINGS_SECONDS")
  fi
  for try in 1 2; do
    used=$(account active)
    SPARK_SKIP_LOGIN_CHECK=0 SPARK_LOGIN_PROFILE="$profile" SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-12} \
    SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-40} \
      "$here/spark_run.sh" --host "$h" --sha "$sha" --state none --pg standby \
      --name plx-document-readings --out "$d" \
      --env PLX_EXCLUDED_PEOPLE_OIDS --env PLX_EXCLUDED_PEOPLE_CLEAR -- \
      /data/venv/bin/python3 -m operating.document_readings export \
      --dsn postgresql:///plx --out "$d" --unread --shard "$i/$n" \
      --escalate "${DOC_READINGS_ESCALATE:-haiku}" "${local_args[@]}" "${type_args[@]}" \
      "${budget_args[@]}"
    rc=$?
    why=$(refused "$d")
    [ -n "$why" ] || return $rc
    account mark "$used" "$why" --source "document_readings:$h" > /dev/null
    echo "document_readings: $h: the $used account refused ($why); now $(account active)" >&2
    [ "$try" = 1 ] && [ "$(account active)" != "$used" ] || return $rc
  done
}
run="$out/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p -m 700 "$run"
pids=() dirs=()
for i in "${!hosts[@]}"; do
  h=${hosts[$i]}
  d="$run/$h"
  mkdir -p -m 700 "$d"
  read_host "$i" "$h" "$d" > "$d.log" 2>&1 &
  pids+=($!) dirs+=("$d")
done
failed=0
for k in "${!pids[@]}"; do
  wait "${pids[$k]}"; rc=$?
  d=${dirs[$k]}
  if [ "$rc" != 0 ]; then
    echo "document_readings: $(basename "$d") exited $rc (log $d.log)" >&2
    failed=1
  fi
  # whatever a host read is loaded, a failed host's too (each row stands alone)
  if [ -s "$d/readings.jsonl" ]; then
    if "$py" -m operating.document_readings load "$d/readings.jsonl"; then
      rm -f "$d/readings.jsonl"
    else
      echo "document_readings: load failed, retained $d/readings.jsonl" >&2
      failed=1
    fi
  fi
  [ -f "$d/counts.json" ] && echo "document_readings: $(basename "$d") $(tr -d '\n ' < "$d/counts.json")"
done
if [ "${DOC_READINGS_APPLY:-1}" != 0 ]; then
  "$py" -m operating.document_readings apply || failed=1
fi
exit "$failed"
