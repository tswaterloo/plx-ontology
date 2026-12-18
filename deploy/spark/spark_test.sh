#!/bin/bash
# Run a commit's test modules on the Sparks, mirroring land-fast.sh.
#   spark_test.sh <sha> [-t <module>|@<file>]... [--affected <base>] [--ids <file>] [--no-wait]
#   spark_test.sh --status        the slot queue: held/free slots, what runs, who waits (no wait)
#   --affected <base>: also the modules tools/affected_tests.py selects for <sha> against <base>, computed
#     once per (tree, base) for every caller (tools/run_cache.py affected; "ALL" runs every test module).
#   --app [typecheck|test|both]: run the app's `npm run typecheck` and vitest for <sha> on one Spark (SPARK_HOST, default
#     sb4ec; SPARK_HOST=auto: the reachable Spark with the lower 1-min load per core, said in an "app host:" line),
#     node_modules cached per package-lock.json (spark_app_remote.sh); exit 0 green, 1 a failure, 96-98 setup.
#     --app-files <file>: with --app test, only these vitest files (one per line, relative to app/): a re-run.
#   --ids <file>: ready-made job ids (one per line) run verbatim (the lander's list, smoke included).
#   --no-wait (or SPARK_NO_WAIT=1): no slot free -> print the queue and exit 75 instead of waiting.
#   The lander runs it on every landing.
#     SPARK_CACHE=0 runs every module even when it passed on this tree (tools/run_cache.py).
#     Both at most (MemAvailable - reserve) / SPARK_WORKER_GB 2, and the run's
#     scope holds MemoryMax = MemAvailable - reserve. Reserve (12-10) = SPARK_MEM_FLOOR_GB 6 + the headroom the host's
#     other bounded jobs may still claim (spark_capacity.sh probe); SPARK_MEM_RESERVE_GB overrides it. SPARK_JOBS sets
#     the count (still memory-bounded).
#     On the Spark a watchdog ends it when its ssh session is gone
#     or it made no CPU progress for SPARK_STALL_MIN 20 (exit 95).
#     A preempted share re-runs only what has not passed yet, as often as it is preempted, within SPARK_RUN_BOUND_MIN
#     (240) from the run's start; a run that ends without a verdict says "incomplete: N of M modules ran, X failed".
# Pushes only the git objects of <sha> (no secrets, no .env, no data) to ~/plx-tests/repo.git over ssh,
# plus origin/main as refs/remotes/origin/main (tests that diff against main, e.g. tools/tests/test_timing_policy,
# otherwise fall back to a dated baseline), and
# runs in a fresh detached checkout against a throwaway socket-only Postgres 17 (+pgvector).
# A test id that passed on this commit's tree (same tree = same code and data) on a Spark within 24 h
# is not run again: the host reports it as "cached pass" and counts it as a pass. Every complete result
# is recorded for the next run of that tree (the reviewer, the lander, "red on base too":
# python3 tools/run_cache.py base-known --base origin/main <module>...).
# SPARK_HOST=both splits the list across both hosts (greedy by recorded timings); an unreachable host is
# left out, none reachable = exit 96. Prints the log path and one combined "N modules: ..." summary;
# exit code = main_ci's (0 green; 1 = a module FAILed), 95 = a run stalled or was preempted (no verdict on the code),
# 96-99 = setup failures (caller may fall back local).
set -uo pipefail
here=$(dirname "$(readlink -f "$0")")
cache_py="$here/../../tools/run_cache.py"
[ -f "$cache_py" ] || { echo "spark_test.sh runs from a repository checkout or release (no tools/run_cache.py beside it)" >&2; exit 2; }
slot_dir=${SPARK_SLOT_DIR:-/data/scratch}
sha="" extra=() ids="" affected="" nowait=${SPARK_NO_WAIT:-0} app="" appwhat=both appfiles=""
while [ $# -gt 0 ]; do case "$1" in
  --app) app=1; if [ "${2:-}" = typecheck ] || [ "${2:-}" = test ] || [ "${2:-}" = both ]; then appwhat=$2; shift; fi; shift ;;
  --app-files) appfiles=$2; shift 2 ;;
  -t) extra+=("$2"); shift 2 ;; --ids) ids=$2; shift 2 ;; --affected) affected=$2; shift 2 ;; --no-wait) nowait=1; shift ;;
  --status) exec python3 "$cache_py" slots ;;
  -h|--help) sed -n 2,30p "$0"; exit 2 ;; *) if [ -z "$sha" ]; then sha=$1; else extra+=("$1"); fi; shift ;; esac; done  # 11-14: bare names after <sha> = -t
[ -n "$sha" ] || { echo "usage: $0 <sha> [-t module|@file]... [--affected base] [--ids file] | --status" >&2; exit 2; }
for m in "${extra[@]+"${extra[@]}"}"; do [[ "$m" =~ ^@?[A-Za-z0-9_./-]+$ ]] || { echo "not a module name: $m" >&2; exit 2; }; [[ "$m" == @* || "$m" == *.* ]] || { echo "module must be a full dotted path (e.g. operating.tests.test_x): $m" >&2; exit 2; }; done
[ -z "$ids" ] || [ -f "$ids" ] || { echo "no ids file $ids" >&2; exit 2; }
[ -z "$ids" ] || SPARK_LANDER=${SPARK_LANDER:-1}   # --ids is the lander's form (land-fast.sh, a suite fill)
repo=${LAND_REPO:-/data/OntologyProject}
logs=${SPARK_LOGS:-/data/scratch/runs/spark}; mkdir -p "$logs"
sha=$(git -C "$repo" rev-parse --verify -q "$sha^{commit}") || { echo "unknown commit $sha" >&2; exit 2; }
tree=$(git -C "$repo" rev-parse --verify -q "$sha^{tree}")
log="$logs/${sha:0:10}-$(date +%Y%m%d-%H%M%S).log"
ssh_cfg=${PLX_SPARK_SSH_CONFIG:-/data/plx-state/ts-petra/ssh_config}
# spark-capacity-1210: every ssh/scp/git push to a Spark has a connect timeout and a keepalive (a dead link ends the
# call in ~1 min with exit 255; 12-10 a hung ssh to sb4ec with neither held a landing for hours)
# 12-16: one shared connection per Spark for the whole run, opened with backoff (spark_ssh.sh): single
# checks and pushes timed out in the banner exchange (plx-suite exit 96 with both Sparks up minutes later)
. "$here/spark_ssh.sh"
trap spark_ssh_close EXIT
ssh_o="-F $ssh_cfg -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 $spark_ssh_mux"
# Every job on a Spark (the tests, the app checks, capacity probes, preemption, scope stops) goes through the signed
# job protocol (docs/spark-protocol.md): spark_protocol.py stages the handler bundle, signs each envelope and checks
# each result. Only data moves outside it: the commit's git objects, the timings and the ids/skip lists (the test
# job names each list with its sha256, checked on the Spark before the run).
proto="$here/spark_protocol.py"
J="ssh $ssh_o"
job() { python3 "$proto" call "$1" "$2" "$3" --ssh "$J" "${@:4}"; }   # <host> <type> <inputs> [--get f...]
if [ -n "$app" ]; then   # the app's typecheck + vitest on a Spark: nothing runs on this box
  h=${SPARK_HOST:-sb4ec}; [ "$h" != both ] || h=sb4ec
  if [ "$h" = auto ]; then   # the calmer Spark: lowest 1-min load per core among those that answer
    said="" ranks=""
    for c in sb4ec s7d3d; do
      lc=$(timeout 30 python3 "$proto" call "$c" host_probe '{}' --ssh "$J" --get load1 cpus 2>/dev/null) || { said="$said $c unreachable;"; continue; }
      said="$said $c load ${lc% *} on ${lc#* } cores;"
      ranks="$ranks$(echo "$lc" | awk -v c=$c '$2>0 {print $1/$2, c}')"$'\n'
    done
    best=$(printf '%s' "$ranks" | sed '/^$/d' | sort -g | head -1 | cut -d' ' -f2)
    [ -n "$best" ] || { echo "spark_test --app ${sha:0:10} exit 96: no Spark answered ($said)"; exit 96; }
    h=$best; echo "app host: $h (${said# })"
  fi
  [[ "$h" == s7d3d || "$h" == sb4ec ]] || { echo "SPARK_HOST must be s7d3d|sb4ec|auto" >&2; exit 2; }
  files=()
  if [ -n "$appfiles" ]; then
    [ "$appwhat" = test ] || { echo "--app-files needs --app test" >&2; exit 2; }
    while IFS= read -r l; do [ -n "$l" ] || continue
      [[ "$l" =~ ^[A-Za-z0-9_./()@+-]+$ && "$l" != *..* ]] || { echo "not an app test file: $l" >&2; exit 2; }
      files+=("$l"); done < "$appfiles"
  fi
  R="ssh $ssh_o $h"
  spark_ssh_open "$h" || { echo "spark_test --app ${sha:0:10} exit 96: $h unreachable"; exit 96; }
  GIT_SSH_COMMAND="ssh $ssh_o" git -C "$repo" push -q -f $h:plx-tests/repo.git "$sha:refs/plx/$sha" || { echo "push to $h failed" >&2; exit 96; }
  # the app_test job: a scope (CPU weight 100, memory 6/8 GB, oom_score_adj 800) when the Spark can make one
  python3 -c 'import json, sys; print(json.dumps({"sha": sys.argv[1], "what": sys.argv[2], "files": sys.argv[3:]}))' \
      "$sha" "$appwhat" "${files[@]+"${files[@]}"}" \
    | python3 "$proto" stream "$h" app_test - --ssh "$J" 2>&1 | tee "$log"
  rc=${PIPESTATUS[1]}; [ "$rc" != 93 ] || rc=96   # the Spark refused the job: setup, not the code
  exit "$rc"
fi
tmpd=$(mktemp -d); run_file=""
# spark-capacity-1210: a run cut short here (timeout, kill) stops its scopes on the Sparks too (the Spark's watchdog
# also ends a scope whose ssh session is gone); units are named per run, stopped by exact name
stop_remote() { local f h u; for f in "$tmpd"/unit.*; do [ -f "$f" ] || continue; read -r h u < "$f"
  timeout 30 python3 "$proto" call "$h" scope_stop "{\"unit\": \"$u\", \"forget_end\": false}" --ssh "$J" >/dev/null 2>&1; done; }
trap 'stop_remote; spark_ssh_close; rm -rf "$tmpd"; [ -z "$run_file" ] || rm -f "$run_file"' EXIT
trap 'exit 143' TERM INT HUP
if [ -n "$affected" ]; then
  python3 "$cache_py" affected --repo "$repo" --sha "$sha" --base "$affected" > "$tmpd/affected.txt" 2> "$tmpd/affected.err" \
    || { tail -5 "$tmpd/affected.err" >&2; echo "affected selection failed" >&2; exit 2; }
  extra+=("@$tmpd/affected.txt"); echo "affected against $affected: $(grep -c . "$tmpd/affected.txt") modules" >&2
fi
# @file module lists are read here and sent as plain names ("ALL" is expanded on the host)
mods=(); for m in "${extra[@]+"${extra[@]}"}"; do
  if [[ "$m" == @* ]]; then while read -r l; do l=${l%%#*}; l=${l// /}; [ -n "$l" ] && mods+=("$l"); done < "${m#@}"; else mods+=("$m"); fi; done
nids=${#mods[@]}; [ -z "$ids" ] || nids=$(grep -c . "$ids")
# The run's status record (spark_test.sh --status): waiting, then running on a slot.
status() {  # <state> [slot]
  [ -n "$run_file" ] || { mkdir -p "$slot_dir/spark-runs" 2>/dev/null && run_file="$slot_dir/spark-runs/$$.json"; } || return 0
  printf '{"pid": %s, "sha": "%s", "ids": %s, "state": "%s", "slot": "%s", "since": %s, "who": "%s"}\n' \
    $$ "$sha" "$nids" "$1" "${2:-}" "$(date +%s)" "$(basename "$PWD" | tr -cd 'A-Za-z0-9._-')" > "$run_file.tmp" && mv -f "$run_file.tmp" "$run_file"
}
# 11-18 owner: no slot pins its CPUs any more (workers come from the host's free cores).
if [ "${SPARK_LANDER:-0}" != 1 ] && [ -z "${SPARK_SLOT_HELD:-}" ]; then
  status waiting
  for _i in $(seq 1 7200); do for _s in 1 2 3 4; do exec {SPARK_SLOT_FD}>"$slot_dir/spark-slot.$_s.lock"; flock -n $SPARK_SLOT_FD && { export SPARK_SLOT_HELD=$_s; break 2; }; exec {SPARK_SLOT_FD}>&-; done
    if [ "$nowait" = 1 ]; then python3 "$cache_py" slots >&2; echo "spark_test ${sha:0:10}: no Spark slot free (exit 75; --status shows the queue)" >&2; exit 75; fi
    sleep 2; done
  [ -n "${SPARK_SLOT_HELD:-}" ] || { echo "spark_test ${sha:0:10}: no Spark slot in 4 h" >&2; exit 75; }
fi
status running "${SPARK_SLOT_HELD:-}"
# The lander
# keeps the whole budget. A slot another run holds is one whose lock cannot be taken here.
lanes=1
if [ "${SPARK_LANDER:-0}" != 1 ]; then lanes=0
  for _s in 1 2 3 4; do if [ "$_s" = "${SPARK_SLOT_HELD:-}" ]; then lanes=$((lanes+1)); continue; fi
    exec {_probe_fd}>"$slot_dir/spark-slot.$_s.lock"; flock -n $_probe_fd || lanes=$((lanes+1)); exec {_probe_fd}>&-; done
  [ "$lanes" -ge 1 ] || lanes=1
fi
started=$(date +%s)
# The run's time bound (12-15): no try starts, and a running one is ended, once SPARK_RUN_BOUND_MIN (default 240) have
# passed since its start; what ran by then is kept and the run ends "incomplete: N of M modules ran, X failed" (exit 95).
bound_min=${SPARK_RUN_BOUND_MIN:-240}; [[ "$bound_min" =~ ^[1-9][0-9]*$ ]] || bound_min=240
deadline=$(( started + bound_min * 60 )) bound_txt="$bound_min min"
# SPARK_RUN_BOUND_S: the bound in seconds instead (tests of the bound)
if [[ "${SPARK_RUN_BOUND_S:-}" =~ ^[1-9][0-9]*$ ]]; then deadline=$(( started + SPARK_RUN_BOUND_S )) bound_txt="$SPARK_RUN_BOUND_S s"; fi
SPARK_HOST=${SPARK_HOST:-both}  # both Sparks (s7d3d unified memory: tests starve its GPU when it embeds)
case "$SPARK_HOST" in both) hosts=(s7d3d sb4ec) ;; s7d3d|sb4ec) hosts=("$SPARK_HOST") ;; *) echo "SPARK_HOST must be s7d3d|sb4ec|both" >&2; exit 2 ;; esac
# ids that already passed on this tree (tools/run_cache.py): the hosts skip them
skip="$tmpd/passed.txt"; : > "$skip"
if [ "${SPARK_CACHE:-1}" != 0 ]; then python3 "$cache_py" passed --tree "$tree" --env spark > "$skip" 2>/dev/null || : > "$skip"; fi
# keep only reachable hosts
up=(); for h in "${hosts[@]}"; do spark_ssh_open "$h" 2>> "$log" && up+=("$h") || echo "host $h unreachable" >> "$log"; done
[ ${#up[@]} -gt 0 ] || { echo "spark_test ${sha:0:10} exit 96: no spark reachable; log $log"; exit 96; }
# A host's test workers from its capacity probe (spark_capacity.sh probe): sets cores load mem scope rsv budget memw
# w cw in the caller (run_host's locals; the split's speed pass below).
size_host() {  # <host> <probe line>
  local probe=$2 headroom keep busy
  read -r cores load mem scope headroom _ <<< "$probe"
  if ! [[ "$cores" =~ ^[1-9][0-9]*$ && "$load" =~ ^[0-9]+(\.[0-9]+)?$ && "$mem" =~ ^[0-9]+$ && "$scope" =~ ^[01]$ ]]; then
    echo "host $1: unreadable resources '${probe//$'\n'/ }': 4 workers, no CPU weight or memory cap" >&2
    cores=4 load=0 mem=0 scope=0; memw=4; rsv="unknown"
  else
    if [[ "${SPARK_MEM_RESERVE_GB:-}" =~ ^[0-9]+$ ]]; then keep=$SPARK_MEM_RESERVE_GB; rsv="reserve $keep GB (set)"
    elif [[ "$headroom" =~ ^[0-9]+$ ]]; then keep=$(( floor + headroom )); rsv="reserve $keep GB = floor $floor + jobs' headroom $headroom"
    else keep=$fixed; rsv="reserve $keep GB (jobs' headroom unreadable: the old fixed reserve)"; fi
    budget=$(( (mem - keep) / lanes ))   # a lane's share of the free memory (above)
    memw=$(( budget / per )); [ "$memw" -ge 1 ] || memw=1
  fi
  if [ $role = lander ]; then w=$cores cw=${SPARK_LANDER_WEIGHT:-1000}; [[ "$cw" =~ ^[1-9][0-9]{0,3}$ ]] || cw=1000
  else busy=$(awk -v l="$load" 'BEGIN { printf "%d", l + 0.5 }'); w=$(( cores - busy )); [ "$w" -ge 2 ] || w=2; cw=100; fi
  [[ ! "${SPARK_JOBS:-}" =~ ^[1-9][0-9]*$ ]] || w=$SPARK_JOBS
  [ "$w" -le "$memw" ] || w=$memw
}
n=${#up[@]}
# Each host's share is sized to its workers (run_cache.py split "i/n:w0,w1"): an equal split gave s7d3d, sized to 1
# worker on 12-14, half the nightly suite beside sb4ec's 5; its half never ended and the suite hit its 3 h limit.
split_speeds() {
  local h per floor fixed role cores load mem scope rsv budget memw w cw ws=()
  for h in "${up[@]}"; do
    per=${SPARK_WORKER_GB:-2} floor=${SPARK_MEM_FLOOR_GB:-6} fixed=20 role=lane
    [ "$h" != sb4ec ] || fixed=24; [ "${SPARK_LANDER:-0}" != 1 ] || role=lander
    [[ "$per" =~ ^[1-9][0-9]*$ ]] || per=2; [[ "$floor" =~ ^[0-9]+$ ]] || floor=6
    # the capacity probe job (an unreadable probe sizes the host as size_host's fail-closed 4)
    size_host "$h" "$(cap_probe "$h")" 2>/dev/null
    ws+=("$w")
  done
  echo "split by workers: ${up[*]} = ${ws[*]}" >> "$log"
  (IFS=,; echo ":${ws[*]}")
}
# Concurrent runs overwrote ~/plx-tests/spark_test_remote.sh mid-read (bash "unexpected EOF" -> a
#  host's half never ran). The scripts travel in the job protocol's bundle, staged whole under its content hash.
cap_probe() { job "$1" test_control '{"action": "probe"}' --get cores load mem_gb scope headroom_gb 2>/dev/null; }
# the test job's inputs: <workers> <unit|-> <cpu weight> <MemoryHigh MB> <MemoryMax GB> <nosmoke 0|1> <ids name|-> <its
# local copy|- (a list this Spark wrote)> <skip name|-> <its local copy|-> <shard|-> <share_out name|-> <module>...
test_inputs() {
  python3 - "$sha" "$@" <<'PY'
import hashlib, json, sys
sha, w, unit, cw, high, cap, nosmoke, idn, idf, skn, skf, shard, share, *mods = sys.argv[1:]
def ref(name, local):
    if name == "-":
        return None
    return {"name": name, "sha256": None if local == "-" else hashlib.sha256(open(local, "rb").read()).hexdigest()}
print(json.dumps({"sha": sha, "workers": int(w), "modules": mods, "unit": None if unit == "-" else unit,
                  "cpu_weight": int(cw), "mem_high_mb": int(high), "mem_max_gb": int(cap), "nosmoke": nosmoke == "1",
                  "ids": ref(idn, idf), "skip": ref(skn, skf), "shard": None if shard == "-" else shard,
                  "share_out": None if share == "-" else share}))
PY
}
speeds=""; [ "$n" -le 1 ] || speeds=$(split_speeds)
run_host() {  # <host> <shard index>
  local h=$1 i=$2 shard=-
  [ "$n" -gt 1 ] && shard="$i/$n$speeds"
  GIT_SSH_COMMAND="ssh $ssh_o" git -C "$repo" push -q -f $h:plx-tests/repo.git "$sha:refs/plx/$sha" \
    "$(git -C "$repo" rev-parse --verify -q refs/remotes/origin/main || echo "$sha"):refs/remotes/origin/main" \
    || { echo "push to $h failed" >&2; return 96; }
  { [ ! -f /data/scratch/land-timings.json ] || scp -q $ssh_o /data/scratch/land-timings.json $h:plx-tests/land-timings.json; } \
  && { [ -z "$ids" ] || scp -q $ssh_o "$ids" $h:plx-tests/ids-${sha:0:10}-$$.txt; } \
  && { [ ! -s "$skip" ] || scp -q $ssh_o "$skip" $h:plx-tests/skip-${sha:0:10}-$$.txt; } \
  || { echo "copy to $h failed" >&2; return 96; }
  # the lists the test job names (each with its sha256, checked on the Spark): <name> <local copy>, - for none
  local nosmoke=1 idn=- idf=- skn=- skf=-; [ "${SPARK_SMOKE:-0}" != 1 ] || nosmoke=0
  [ -z "$ids" ] || { idn=ids-${sha:0:10}-$$.txt; idf=$ids; }
  [ ! -s "$skip" ] || { skn=skip-${sha:0:10}-$$.txt; skf=$skip; }
  # 11-18 owner (NO THROTTLING): no nice, no taskset, no core cap.
  # The memory guard stays: workers bounded by free memory less a
  # reserve, the run's scope capped there (oom_score_adj 800: a test dies before the standby).
  # spark-capacity-1210: the reserve is MEASURED, not a fixed 20/24 GB guess: SPARK_MEM_FLOOR_GB (6: kernel, page
  # cache of the standby) + the headroom the host's other bounded jobs may still claim (spark_capacity.sh probe).
  # SPARK_MEM_RESERVE_GB still overrides the whole reserve.
  local probe cores load mem scope headroom w busy memw cap high cw budget per=${SPARK_WORKER_GB:-2} floor=${SPARK_MEM_FLOOR_GB:-6}
  local role=lane unit tries=0 why rc=0 waited=0 fixed=20 keep rsv left att="$tmpd/att.$h" res="$tmpd/res.$h" said
  # 12-15: a share the lander preempts re-runs only what it has not passed yet: the first try writes its share's ids
  # (SHARE_OUT), the passes of a try cut short are kept (main_ci progress lines -> run_cache.py record-partial), and the
  # next try runs that share (IDS) less what passed (SKIP), never a fresh split (an id could move to the other host's
  # share). It re-runs as often as the lander preempts it, until the run's time bound.
  local share="share-${sha:0:10}-$$-$i.txt" skip2="skip2-${sha:0:10}-$$-$i.txt" share_out
  share_out=$share
  [ "$h" != sb4ec ] || fixed=24
  [ "${SPARK_LANDER:-0}" != 1 ] || role=lander
  [[ "$per" =~ ^[1-9][0-9]*$ ]] || per=2; [[ "$floor" =~ ^[0-9]+$ ]] || floor=6
  while :; do
    why=""
    if [ $role = lander ]; then echo "host $h: $(job "$h" test_control '{"action": "preempt"}' --get said 2>&1 | tail -1)"
    else
      while [ "$(job "$h" test_control '{"action": "lander_busy"}' --get busy 2>/dev/null)" = 1 ]; do
        [ $waited = 0 ] && echo "host $h: the lander holds it; waiting"
        [ "$(date +%s)" -lt "$deadline" ] || { why="bound: the run's $bound_txt ran out waiting for the lander ($(date '+%F %T'))"; break; }
        waited=$((waited + 15)); [ $waited -lt $(( ${SPARK_LANDER_WAIT_MIN:-90} * 60 )) ] || { echo "host $h: lander still busy after ${SPARK_LANDER_WAIT_MIN:-90} min; running anyway"; break; }
        sleep 15
      done
    fi
    left=$(( deadline - $(date +%s) ))
    if [ -z "$why" ] && [ "$left" -le 0 ]; then why="bound: the run's $bound_txt ran out before this try ($(date '+%F %T'))"; fi
    if [ -z "$why" ]; then
      size_host "$h" "$(cap_probe "$h")"
      pin=""; unit=plx-test-$role-${sha:0:10}-$$-$i-$tries cap=1 high=1
      if [ "$scope" = 1 ]; then
        cap=$budget; [ "$cap" -ge "$per" ] || cap=$per
        # in MB: 12-14 a 2 GB cap gave MemoryHigh=1G (85% of 2, rounded down), half the worker's own size
        high=$(( cap * 1024 * 85 / 100 ))
        pin=$unit   # the job runs in this scope: CPU weight, MemoryHigh/Max, swap 512M, oom_score_adj 800
        echo "$h $unit.scope" > "$tmpd/unit.$h"
      fi
      echo "host $h: $cores cores, load $load, ${mem} GB free, $rsv -> $w workers${pin:+, CPU weight $cw, memory cap ${cap:-} GB}"
      rc=0; rm -f "$res"
      test_inputs "$w" "${pin:--}" "${cw:-100}" "$high" "$cap" "$nosmoke" "$idn" "$idf" "$skn" "$skf" "$shard" "$share_out" \
          ${mods[*]+"${mods[@]}"} \
        | timeout -k 60 "$left" python3 "$proto" stream "$h" test - --ssh "$J" --result-file "$res" 2>&1 | tee "$att"
      rc=${PIPESTATUS[1]}; [ "$rc" != 93 ] || rc=96   # the Spark refused the job: setup, not the code
      if [ "$rc" = 124 ] || [ "$rc" = 137 ]; then   # the bound, not the code: end the scope by its name, then say so
        [ -z "$pin" ] || timeout 30 python3 "$proto" call "$h" scope_stop "{\"unit\": \"$unit.scope\", \"forget_end\": true}" --ssh "$J" >/dev/null 2>&1
        why="bound: the run's $bound_txt ran out mid-run ($(date '+%F %T'))"
      elif [ -n "$pin" ] && [ -s "$res" ]; then   # why the scope ended early, if it did: in the job's checked result
        why=$(python3 -c 'import json, sys; print((json.load(open(sys.argv[1]))["result"] or {}).get("ended") or "")' "$res" 2>/dev/null)
      fi
      rm -f "$tmpd/unit.$h"
    fi
    [ -z "$why" ] || echo "host $h: run ended early: $why"
    # what passed before the cut is kept for every later run of this tree (this share's next try, the next suite)
    if [ -n "$why" ] && [ -s "$att" ]; then python3 "$cache_py" record-partial --tree "$tree" --env spark --source "$log" "$att" 2>&1 >> "$tmpd/kept.$h"; fi
    rm -f "$att"
    if [ $role = lane ] && [[ "$why" == preempted* ]] && [ "$(date +%s)" -lt "$deadline" ]; then
      tries=$((tries + 1)); waited=0
      if [ "$(job "$h" test_control "{\"action\": \"share_exists\", \"names\": [\"$share\"]}" --get exists 2>/dev/null)" = 1 ]; then
        shard=-; share_out=-; idn=$share; idf=-; skn=-; skf=-; nosmoke=1
        # what passed in this run's cut tries, and (unless SPARK_CACHE=0) on this tree before
        if { touch "$tmpd/kept.$h" && cat "$tmpd/kept.$h" && { [ "${SPARK_CACHE:-1}" = 0 ] \
               || python3 "$cache_py" passed --tree "$tree" --env spark; }; } 2>/dev/null | sort -u > "$tmpd/skip2.$h" \
            && scp -q $ssh_o "$tmpd/skip2.$h" "$h:plx-tests/$skip2"; then skn=$skip2; skf=$tmpd/skip2.$h
        else echo "host $h: what passed could not be read or shipped: its whole share runs again"; fi
      fi   # no share yet: it was preempted before its split, nothing of it ran; the same split again
      echo "host $h: re-running after the lander (try $tries): what its share has not passed yet"; continue
    fi
    [[ "$why" == STALLED* || "$why" == preempted* || "$why" == bound* ]] && rc=95   # no verdict on the code
    break
  done
  [ $role != lander ] || job "$h" test_control '{"action": "lander_release"}' >/dev/null 2>&1   # the lander is done here: lanes go on
  job "$h" test_control "{\"action\": \"forget\", \"names\": [\"ids-${sha:0:10}-$$.txt\", \"skip-${sha:0:10}-$$.txt\", \"$share\", \"$skip2\"]}" >/dev/null 2>&1
  rm -f "$res"; return $rc
}
pids=(); for i in "${!up[@]}"; do run_host "${up[$i]}" "$i" > "$log.${up[$i]}" 2>&1 & pids+=($!); done
# A red test on another host cannot turn an incomplete run into a verdict.
code=0
for i in "${!up[@]}"; do
  wait "${pids[$i]}"; c=$?
  if (( c >= 96 && c <= 99 )); then code=$c
  elif (( c > 1 && code <= 1 )); then code=$c
  elif (( c == 1 && code == 0 )); then code=1; fi
done
for h in "${up[@]}"; do echo "== $h"; cat "$log.$h"; done >> "$log"
# every complete host report is recorded for the next run of this tree (never the cached lines)
hl=(); for h in "${up[@]}"; do hl+=("$log.$h"); done
python3 "$cache_py" record --tree "$tree" --env spark --source "$log" "${hl[@]}" >> "$log" 2>&1 || true
# one combined summary line in main_ci's format; cached passes count as passes
tot=0 pass=0 kr=0 fail=0 cached=0
for h in "${up[@]}"; do l=$(grep -aE '^[0-9]+ modules:' "$log.$h" | tail -1)
  # main_ci always reports totals, even for a shard with no work. An
  # incomplete shard has no verdict (95), just like a stalled worker.
  if [[ "$l" =~ ^([0-9]+)\ modules:\ ([0-9]+)\ pass,\ ([0-9]+)\ known\ red,\ ([0-9]+)\ FAIL(\;|$) ]] &&
      (( 10#${BASH_REMATCH[1]} == 10#${BASH_REMATCH[2]} + 10#${BASH_REMATCH[3]} + 10#${BASH_REMATCH[4]} )); then
    tot=$((tot + 10#${BASH_REMATCH[1]}))
    pass=$((pass + 10#${BASH_REMATCH[2]}))
    kr=$((kr + 10#${BASH_REMATCH[3]}))
    fail=$((fail + 10#${BASH_REMATCH[4]}))
    if (( fail > 0 && code == 0 )); then code=1; fi
  else
    echo "HOST $h GAVE NO RESULT (missing or invalid totals)" >> "$log"
    if (( code <= 1 )); then code=95; fi
    continue
  fi
  # A module named on the command line that does not exist is a FAIL (a typo silently skipped tests and looked green)
  mm=$(grep -ao "skipped modules that do not exist in the tree: \[[^]]*\]" "$log.$h" | head -1 | sed "s/.*tree: //")
  if [ -n "$mm" ] && [ "$mm" != "[]" ]; then fail=$((fail+1)); echo "HOST $h: MODULES NOT FOUND $mm (counted as 1 FAIL)" >> "$log"; [ "$code" != 0 ] || code=1; fi
  ch=$(grep -aoE '^cached: [0-9]+' "$log.$h" | tail -1 | cut -d' ' -f2)
  cached=$((cached+${ch:-0}))
done
summary="no summary"
if (( code <= 1 )); then
  summary="$((tot+cached)) modules: $((pass+cached)) pass, $kr known red, $fail FAIL; $(( $(date +%s) - started )) s on ${up[*]}; $((tot)) run, $cached cached"
  echo "$summary" >> "$log"
elif (( code == 95 )); then
  # no verdict (preempted past the bound, stalled, a host gave no report): say how far it got, every try counted
  # (cached passes, the progress of tries cut short, the final reports); planned = the job count land_shard printed
  planned=""; [ -z "$ids" ] || planned="--planned $nids"
  summary=$(python3 "$cache_py" tally $planned "${hl[@]}" 2>>"$log") || summary="incomplete: the run's results could not be counted"
  echo "$summary" >> "$log"
fi
echo "spark_test ${sha:0:10} exit $code ($(( $(date +%s) - started )) s): ${summary:-no summary}; log $log"
exit $code
