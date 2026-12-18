#!/bin/bash
# plx-search-follow's runner: the search index delta-layer follower with chunking and bge-m3
# embedding on a Spark (against the Spark's own hot standby DB and Spark GPU/CPU), and only
# lightweight state prep + WAL-budgeted Postgres apply on the box. Usage:
#   search_follow.sh [STATE_DIR] [OUT_DIR]
set -uo pipefail
umask 077
here=$(dirname "$(readlink -f "$0")")
root=$(readlink -f "$here/../..")
cd "$root" || exit 2
export PYTHONPATH="$root${PYTHONPATH:+:$PYTHONPATH}"
state=${1:-/data/plx-state}
out=${2:-/data/scratch/plx-search-follow}
py=${SEARCH_FOLLOW_PYTHON:-/data/venv/bin/python3}
spark_run=${SEARCH_FOLLOW_SPARK_RUN:-$here/spark_run.sh}
if [ -n "${SEARCH_FOLLOW_SHA:-}" ]; then
  sha=$SEARCH_FOLLOW_SHA
else
  sha=$(python3 - "$root/RELEASE.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["sha"])
PY
  ) || { echo "search_follow: cannot read sha from $root/RELEASE.json" >&2; exit 2; }
fi
[ -n "$sha" ] || { echo "search_follow: empty sha" >&2; exit 2; }
host=${SPARK_HOST:-s7d3d}
# The Spark that runs it must hold a live, caught-up hot standby (else the run reads the box's
# primary through a tunnel, a long read on production). SPARK_HOST is the preferred one; when its
# standby guard fails (sb4ec's standby has been gone since 11-30) the other Spark's is tried,
# said on stderr; if neither passes the preferred one runs and spark_run says it reads the box.
ssh_cfg=${PLX_SPARK_SSH_CONFIG:-/data/plx-state/ts-petra/ssh_config}
# A Spark is also passed over when it has less memory available than the embedding worker
# needs (SEARCH_FOLLOW_MIN_FREE_GB, the floor operating.embed.follow_transport checks again
# before it starts the worker): 12-15 five runs died in CUDA set-up on a full s7d3d.
min_free_gb=${SEARCH_FOLLOW_MIN_FREE_GB_SPARK:-8}
# Both asks are jobs of the signed job protocol (docs/spark-protocol.md): standby_check (the repo's
# standby_guard.py on the Spark, its usual 600 s bound) and host_probe (its available memory).
# SEARCH_FOLLOW_JOB: a stand-in for the protocol's call, same arguments (tests).
proto="$here/spark_protocol.py"
J="ssh -F $ssh_cfg -o BatchMode=yes -o ConnectTimeout=8"
sjob() {
  if [ -n "${SEARCH_FOLLOW_JOB:-}" ]; then "$SEARCH_FOLLOW_JOB" "$@"
  else python3 "$proto" call "$1" "$2" "$3" --ssh "$J" "${@:4}"; fi
}
if [ -z "${SEARCH_FOLLOW_NO_HOST_PICK:-}" ] && { [ -f "$proto" ] || [ -n "${SEARCH_FOLLOW_JOB:-}" ]; }; then
  why=$(mktemp)
  other=s7d3d; [ "$host" = s7d3d ] && other=sb4ec
  picked=
  for cand in "$host" "$other"; do
    got=$(sjob "$cand" standby_check '{"max_lag_s": 600}' --get usable why 2>"$why")
    [ -z "$got" ] || echo "${got#* }" >> "$why"
    if [ "${got%% *}" = 1 ]; then
      kb=$(sjob "$cand" host_probe '{}' --get mem_avail_kb 2>/dev/null); free=
      [[ "$kb" =~ ^[0-9]+$ ]] && free=$(( kb / 1048576 ))
      if [ -n "$free" ] && [ "$free" -lt "$min_free_gb" ]; then
        echo "search_follow: $cand has ${free} GB available, under ${min_free_gb} GB" >&2
        [ -n "$picked" ] || picked=$cand
        continue
      fi
      [ "$cand" = "$host" ] || echo "search_follow: $host has no usable standby or memory, running on $cand ($(tail -1 "$why"))" >&2
      host=$cand; picked=; break
    fi
  done
  # no Spark with both: the first with a usable standby runs (its pass says memory_low)
  [ -n "$picked" ] && host=$picked
  rm -f "$why"
fi
ship="$out/ship"
back="$out/back"
mkdir -p -m 700 "$out"
cleanup() {
  rm -rf "$ship"
}
trap cleanup EXIT

common_args=(
  --mode layers
  --state "$state"
  --layer-seconds "${SEARCH_FOLLOW_LAYER_SECONDS:-600}"
  --embed-seconds "${SEARCH_FOLLOW_EMBED_SECONDS:-300}"
  --embed-batch "${SEARCH_FOLLOW_EMBED_BATCH:-64}"
  --embed-rows "${SEARCH_FOLLOW_EMBED_ROWS:-32}"
  --embed-write-mb-per-hour "${SEARCH_FOLLOW_EMBED_WRITE_MB_PER_HOUR:-3072}"
  --wait-seconds "${SEARCH_FOLLOW_WAIT_SECONDS:-300}"
  --min-free-gb "${SEARCH_FOLLOW_MIN_FREE_GB:-60}"
  --embed-first "${SEARCH_FOLLOW_EMBED_FIRST:-}"
)

# One pass: prep on the box, compute on the Spark, apply on the box. While a pass's apply
# stored vectors and left hashes pending without being stopped (WAL budget, standby lag,
# disk, apply window), the next pass starts at once, up to SEARCH_FOLLOW_RUN_SECONDS of
# passes a run (12-15: one pass per ~17 min, 2-14k hashes each, against ~85k a day arriving
# and 1.12M behind); the timer starts the next run after it.
# a pass takes at most ~25 min (layers 10, standby wait 5, encode 5, apply 5): one started
# before 30 min ends inside the unit's 1 h TimeoutStartSec
run_seconds=${SEARCH_FOLLOW_RUN_SECONDS:-1800}
started=$(date +%s)
passes=0
applied=0
# 12-16: a pass that did not run is no failure of the unit (it showed failed 12-15/16 on 12 of
# ~45 runs, every one a standby replay cancel or a standby too far behind): the Spark pass exits
# 75 when the standby's replay cancelled its reads (operating/embed/follow.py), and the pass runs
# again while the run's time lasts; spark_run's 94 (no usable standby) ends the run. A run that
# applied nothing exits 75 (SuccessExitStatus: counted as a skip, and the timer's skip alarm
# and search_follow_last_pass say so when it lasts); one that applied a pass exits 0.
not_run() {
  echo "search_follow: $1" >&2
  [ "$applied" -gt 0 ] && exit 0
  exit 75
}
while :; do
  passes=$((passes + 1))
  rm -rf "$ship" "$back"
  mkdir -p -m 700 "$ship" "$back"

  # Lightweight prep on the box: disk floor, window lock, people exclusion, tiny state + delta
  # manifest (no bge-m3 load, no heavy chunking). Exits cleanly without manifest.json when idle.
  "$py" -m operating.embed follow "${common_args[@]}" --prepare-dir "$ship"
  prep_rc=$?
  [ "$prep_rc" = 0 ] || exit "$prep_rc"
  [ -f "$ship/manifest.json" ] || exit 0

  # Heavy compute on the Spark: chunking + bge-m3 GPU/CPU embedding against the hot standby.
  SPARK_SKIP_LOGIN_CHECK=1 SPARK_MEM_CAP_GB=${SPARK_MEM_CAP_GB:-16} SPARK_CPU_WEIGHT=${SPARK_CPU_WEIGHT:-50} \
    "$spark_run" --cleanup-ship --host "$host" --sha "$sha" \
    --state copy --pg standby --name plx-search-follow --ship "$ship" --out "$back" -- \
    env PLX_ONTOLOGY_PG=only /data/venv/bin/python3 -m operating.embed follow \
    "${common_args[@]}" --chunk-workers "${SEARCH_FOLLOW_CHUNK_WORKERS:-4}" \
    --context-dir "$ship" --export-dir "$back"
  spark_rc=$?
  if [ "$spark_rc" = 94 ]; then
    rm -rf "$back"/*
    not_run "pass $passes not run: no usable standby on $host (spark_run 94; the standby's lag alarm says why)"
  fi
  if [ "$spark_rc" = 75 ] && [ ! -f "$back/export.json" ]; then
    rm -rf "$back"/*
    if [ $(( $(date +%s) - started )) -lt "$run_seconds" ]; then
      wait_s=${SEARCH_FOLLOW_CONFLICT_WAIT_S:-30}
      echo "search_follow: pass $passes: the standby's replay cancelled its reads; passing again in ${wait_s} s" >&2
      sleep "$wait_s"
      continue
    fi
    not_run "pass $passes: the standby's replay cancelled its reads; the run's ${run_seconds} s are spent"
  fi
  if [ "$spark_rc" != 0 ] && { [ "$spark_rc" != 1 ] || [ ! -f "$back/export.json" ]; }; then
    rm -rf "$back"/*
    exit "$spark_rc"
  fi
  [ -f "$back/export.json" ] || { echo "search_follow: the Spark pass wrote no export" >&2; exit 1; }

  # Lightweight write side on the box (SEARCH_FOLLOW_APPLY=0: rehearsal only, never writes DB).
  if [ "${SEARCH_FOLLOW_APPLY:-1}" = 0 ]; then
    echo "search_follow: SEARCH_FOLLOW_APPLY=0, payloads stay in $back for inspection" >&2
    exit 0
  fi
  report="$out/apply-report.json"
  "$py" -m operating.embed follow "${common_args[@]}" --apply-dir "$back" > "$report"
  apply_rc=$?
  cat "$report"
  [ "$spark_rc" = 0 ] || exit "$spark_rc"
  [ "$apply_rc" = 0 ] || exit "$apply_rc"
  applied=$((applied + 1))
  # another pass only for an apply that stored vectors and left some, unless the WAL
  # budget, the standby lag or the disk stopped it (its 5-minute window ending is no stop)
  again=$(python3 - "$report" <<'PY'
import json, sys
try:
    embed = json.load(open(sys.argv[1])).get("embed") or {}
except (OSError, ValueError):
    embed = {}
left = embed.get("pending_after")
print("yes" if (embed.get("texts_embedded") or 0) > 0
      and embed.get("stopped") in (None, "apply_window")
      and not embed.get("skipped") and isinstance(left, int) and left > 0 else "no")
PY
  )
  [ "$again" = yes ] || exit 0
  if [ $(( $(date +%s) - started )) -ge "$run_seconds" ]; then
    echo "search_follow: $passes passes in ${run_seconds} s, hashes still pending: the timer's next run goes on" >&2
    exit 0
  fi
done
