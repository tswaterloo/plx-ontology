#!/bin/bash
# Runs ON the Spark (~/plx-tests): checks out <sha> from repo.git, ensures the throwaway Postgres
# (socket only, no TCP, fsync off) is up, runs the land module list through tools/main_ci.py.
# usage: spark_test_remote.sh <sha> <workers> <module>...   (modules: the smoke set is added unless NOSMOKE=1)
# env: IDS=<file>  use these ready-made job ids verbatim (no smoke/extra expansion)
#      SHARD=i/n   run only share i (0-based) of n of the list (greedy by recorded timings)
#      SKIP=<file> ids that passed on this tree (tools/run_cache.py): not run, printed as "cached pass"
#                  by share 0 with a "cached: N" line (spark_test.sh counts them as passes)
#      SHARE_OUT=<file> this host's share after the split (its ids to run + the cached ids it reports): a share the
#                  lander preempts re-runs from it (IDS=<it>, SKIP=what passed since, no SHARD), so it never
#                  takes ids of the other host's share and never drops its own
# main_ci prints a "progress:" line per module as it ends (PLX_MAIN_CI_PROGRESS=1): the passes of a run cut short are kept
set -uo pipefail
sha=$1 workers=$2; shift 2
here=$(cd "$(dirname "$0")" && pwd)
T=$HOME/plx-tests; PG=$T/pg/bin
# spark-capacity-1210: the run's own scope. Every process
# left in it when the run ends is ended (a test's leftover server held ~1 GB each for up to 6 days); a watchdog ends
# the whole scope when the ssh session that started it is gone (the box side died or timed out) or when the run made
# no CPU progress for SPARK_STALL_MIN minutes (stuck in D state or on a lock: a slow run that progresses is never
# ended). Why it ended is written to ~/plx-tests/out/<scope>.end for spark_test.sh. Nothing outside this scope is touched.
# Only the run spark_test.sh started owns the scope (PLX_TEST_SCOPE names it); a run nested inside it (a test of these
# scripts) never does: the variable is cleared for everything this run starts.
cg=$(sed -n 's/^0:://p' /proc/self/cgroup 2>/dev/null); unit=${cg##*/}; own=""
case "$unit" in plx-test-*.scope) [ "${PLX_TEST_SCOPE:-}" = "$unit" ] && own=/sys/fs/cgroup$cg ;; esac
unset PLX_TEST_SCOPE
mkdir -p "$T/out"
reap() {  # every other process of this run's scope
  [ -n "$own" ] || return 0
  local p n=0; for p in $(cat "$own/cgroup.procs" 2>/dev/null); do [ "$p" = $$ ] && continue; kill -TERM "$p" 2>/dev/null && n=$((n+1)); done
  [ "$n" = 0 ] || echo "ended $n leftover processes of this run" >&2
}
if [ -n "$own" ]; then
  sess=""; p=$PPID; while [ -n "$p" ] && [ "$p" -gt 1 ] 2>/dev/null; do
    case "$(cat /proc/$p/comm 2>/dev/null)" in sshd*) sess=$p; break ;; esac; p=$(awk '{print $4}' /proc/$p/stat 2>/dev/null); done
  stall_s=$(( ${SPARK_STALL_MIN:-20} * 60 )); [ "$stall_s" -ge 300 ] 2>/dev/null || stall_s=1200
  ( exec >/dev/null 2>&1 </dev/null; trap 'kill $(jobs -p) 2>/dev/null' EXIT
    last=$(awk '/^usage_usec/ {print $2}' "$own/cpu.stat"); since=$(date +%s)
    while sleep 30; do
      why=""
      if [ -n "$sess" ] && [ ! -d "/proc/$sess" ]; then why="its ssh session is gone"; fi
      now=$(awk '/^usage_usec/ {print $2}' "$own/cpu.stat" 2>/dev/null)
      if [ -n "$now" ] && [ $(( now - last )) -ge 1000000 ]; then last=$now; since=$(date +%s)
      elif [ $(( $(date +%s) - since )) -ge "$stall_s" ]; then why="STALLED: under 1 CPU-second of progress in $(( stall_s / 60 )) min"; fi
      if [ -n "$why" ]; then echo "$why ($(date '+%F %T'))" > "$T/out/$unit.end"; "${SPARK_SYSTEMCTL:-systemctl}" --user stop "$unit"; exit 0; fi
    done ) &
  dog=$!
fi
wt=$T/wt/$sha
mkdir -p "$T/wt" "$T/out" || exit 97
# Serialize Git changes and the handoff to a shared directory lease. A second
# reader of the same commit can start as soon as the first finishes setup.
checkout() {
  local d
  flock -w 300 -x 202 || return 1
  [[ $sha =~ ^[0-9a-f]{40}$ && ! -L $wt ]] || return 1
  if [ ! -d "$wt" ]; then
    git -C "$T/repo.git" worktree prune || return 1
    git -C "$T/repo.git" worktree add -q --detach "$wt" "$sha" || return 1
  fi
  [ -f "$wt/.git" ] && [ "$(git -C "$wt" rev-parse HEAD)" = "$sha" ] || return 1
  exec 203<"$wt" || return 1
  flock -n -s 203 || return 1
  # Keep the newest four and everything under three hours old. Never wait
  # for a reader while holding the setup lock. Git alone removes worktrees.
  while IFS= read -r -d '' d; do
    [[ $d != "$wt" && ${d##*/} =~ ^[0-9a-f]{40}$ ]] || continue
    [ -n "$(find "$d" -maxdepth 0 -mmin +180 -print)" ] || continue
    (
      flock -n -x 204 || exit 0
      git -C "$T/repo.git" worktree remove --force "$d" 2>/dev/null ||
        echo "checkout cleanup skipped: Git declined removal" >&2
    ) 204<"$d"
  done < <(find "$T/wt" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\0' |
           sort -zrn | tail -z -n +5 | cut -z -d ' ' -f2-)
}
checkout 202<"$T/wt" || { echo "checkout failed" >&2; exit 97; }
# Bash keeps a close-on-exec copy of the lease for this group. Neither a
# long-lived Postgres nor a server spawned by a test may keep it alive.
{
# 12-11: the test venv holds requirements.txt (openpyxl and the rest): installed once per
# requirements.txt hash (a marker in the venv), under a lock so concurrent runs install once; a
# rebuilt venv gets it on its first run. A failed install is said and the run goes on (a test
# needing a missing package fails or skips by its own words, never silently passes).
if [ -f "$wt/requirements.txt" ] && [ -x "$T/venv/bin/pip" ]; then
  rq=$(sha256sum "$wt/requirements.txt" | cut -c1-16)
  if [ ! -f "$T/venv/.requirements-ok.$rq" ]; then
    (
      flock -w 600 -x 201 || { echo "requirements lock busy: not installed this run" >&2; exit 0; }
      [ -f "$T/venv/.requirements-ok.$rq" ] && exit 0
      if "$T/venv/bin/pip" install -q -r "$wt/requirements.txt" >"$T/venv/.requirements.log" 2>&1; then
        rm -f "$T/venv"/.requirements-ok.*; touch "$T/venv/.requirements-ok.$rq"
      else echo "requirements.txt install failed (see $T/venv/.requirements.log)" >&2; fi
    ) 201>"$T/venv.lock"
  fi
fi
# Ensure throwaway Postgres allows at least 500 connections (matching 18-20 parallel Spark
# workers) so runs never hit "FATAL: sorry, too many clients already". Serialized with flock
# so concurrent runs on the same Spark never race on postgresql.conf or pg_ctl restart.
# The Postgres is started OUTSIDE this run's scope (its own plx-tests-pg-* scope: a stop or reap of a run never
# takes it down) and never inherits pg.lock's descriptor (a server holding it blocked every later run). The lock is
# taken only when something must change (Postgres down, or max_connections < 500), for at most SPARK_PG_LOCK_WAIT
# seconds; a run that cannot get it names the holders and exits 98 instead of waiting for ever.
pg_ok() { "$PG/pg_ctl" -D "$T/data" status >/dev/null 2>&1 || return 1; local m; m=$("$PG/psql" -h "$T/run" -p 5433 -d postgres -Atc "SHOW max_connections" 2>/dev/null); [ "${m:-0}" -ge 500 ] 2>/dev/null; }
# The throwaway Postgres is held to SPARK_TESTPG_MEMORY_HIGH / _MAX (12-11: one test backend grew to
# 33 GB for 3 h on s7d3d, beside the Ask's standby: its page cache was evicted and the Ask's mail reads
# went 0.09 s -> 6.8 s; the box's test cluster has had the same cap since 12-11, test_pg_cluster.sh).
# Past MemoryMax the cgroup's own OOM ends the backend, never a process outside the scope.
pg_start() {
  local u=plx-tests-pg-$(date +%s)-$$
  if systemd-run --user --scope -q true >/dev/null 2>&1; then
    systemd-run --user --scope -q --unit="$u" -p MemoryHigh="${SPARK_TESTPG_MEMORY_HIGH:-12G}" \
      -p MemoryMax="${SPARK_TESTPG_MEMORY_MAX:-16G}" -- "$PG/pg_ctl" -D "$T/data" -l "$T/pg.log" -w start >/dev/null 200>&-
  else
    echo "spark_test_remote: no user systemd here: the test Postgres runs without its memory cap" >&2
    "$PG/pg_ctl" -D "$T/data" -l "$T/pg.log" -w start >/dev/null 200>&-; fi
}
if ! pg_ok; then
(
  if ! flock -w "${SPARK_PG_LOCK_WAIT:-300}" -x 200; then
    holders=$(for f in /proc/[0-9]*/fd/*; do [ "$(readlink "$f" 2>/dev/null)" = "$T/pg.lock" ] && { p=${f#/proc/}; p=${p%%/*}; echo "$p $(ps -o stat=,etime=,args= -p "$p" 2>/dev/null | cut -c1-80)"; }; done | sort -u | tr '\n' ';')
    echo "pg.lock held over ${SPARK_PG_LOCK_WAIT:-300} s by: ${holders:-unknown}" >&2; exit 98
  fi
  "$PG/pg_ctl" -D "$T/data" status >/dev/null 2>&1 || pg_start || { echo "postgres failed to start" >&2; exit 98; }
  cur_max=$("$PG/psql" -h "$T/run" -p 5433 -d postgres -Atc "SHOW max_connections" 2>/dev/null || echo 500)
  if [ "${cur_max:-500}" -lt 500 ] 2>/dev/null; then
    if [ -f "$T/data/postgresql.conf" ]; then
      tmp_conf="$T/data/.postgresql.conf.$$"
      if grep -Eq '^[[:space:]]*#?[[:space:]]*max_connections[[:space:]]*=' "$T/data/postgresql.conf"; then
        sed -E 's/^[[:space:]]*#?[[:space:]]*max_connections[[:space:]]*=.*/max_connections = 500/' "$T/data/postgresql.conf" > "$tmp_conf"
      else
        { cat "$T/data/postgresql.conf"; printf '\nmax_connections = 500\n'; } > "$tmp_conf"
      fi
      mv -f "$tmp_conf" "$T/data/postgresql.conf"
    fi
    "$PG/psql" -h "$T/run" -p 5433 -d postgres -Atqc "ALTER SYSTEM SET max_connections = 500" >/dev/null 2>&1 || true
    active=$("$PG/psql" -h "$T/run" -p 5433 -d postgres -Atc "SELECT count(*) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND backend_type = 'client backend'" 2>/dev/null || echo 1)
    if [ "$active" = "0" ]; then
      "$PG/pg_ctl" -D "$T/data" -w stop >/dev/null 2>&1 || true
      pg_start || { echo "postgres failed to restart" >&2; exit 98; }
    fi
  fi
) 200>"$T/pg.lock" || exit $?
fi
# drop leftover throwaway databases of dead runs
for d in $("$PG/psql" -h "$T/run" -p 5433 -d postgres -Atc "select datname from pg_database where datname like 'plx\_%'"); do
  pid=$(echo "$d" | sed -E 's/^plx_[a-z]+(_[a-z]+)?_([0-9]+)(_[0-9]+)?$/\2/'); [[ "$pid" =~ ^[0-9]+$ ]] && [ ! -d /proc/$pid ] && "$PG/psql" -h "$T/run" -p 5433 -d postgres -Atqc "drop database if exists \"$d\" with (force)" >/dev/null
done
# clean env: no credential-shaped variables; only the non-secret test env
IDS=${IDS:-} SHARD=${SHARD:-} SKIP=${SKIP:-} SHARE_OUT=${SHARE_OUT:-}
# 12-10: these are this run's alone: a test that starts a run of its own (test_run_cache) must not inherit share i/n
export -n IDS SHARD SKIP SHARE_OUT
for v in $(compgen -e | grep -E '(KEY|SECRET|TOKEN|PASSWORD|PASSWD|DSN|CREDENTIAL)'); do unset "$v"; done
[ -d "$HOME/plx-ocr/bin" ] && PATH="$HOME/plx-ocr/bin:$PATH"
# OCR for the tests: tesseract (a conda env in ~/plx-ocr) is linked into the test venv, inside
# sys.prefix, because the extraction sandbox (integrations/extract_sandbox.py) runs no tool under
# $HOME; a copy left in ~/plx-ocr made every sandboxed OCR read "ocr_unavailable" (11-17).
O=$HOME/plx-ocr/env
if [ -x "$O/bin/tesseract.real" ] && [ ! -x "$T/venv/bin/tesseract" ]; then
  if [ ! -d "$T/venv/ocr-env" ]; then   # hard links: no space; a temp name, then one rename
    cp -al "$O" "$T/venv/ocr-env.$$" && mv -T "$T/venv/ocr-env.$$" "$T/venv/ocr-env" 2>/dev/null; rm -rf "$T/venv/ocr-env.$$"
  fi
  printf '%s\n' '#!/bin/sh' "export TESSDATA_PREFIX=$T/venv/ocr-env/share/tessdata" \
    "exec $T/venv/ocr-env/bin/tesseract.real \"\$@\"" > "$T/venv/bin/.tesseract.$$" \
    && chmod 755 "$T/venv/bin/.tesseract.$$" && mv -f "$T/venv/bin/.tesseract.$$" "$T/venv/bin/tesseract"
fi
# the business-views disk floor is the served host's, not a test run's (tests of the guard set it themselves)
export PLX_BIZ_MIN_FREE_GB=0
export PATH="$T/venv/bin:$PG:$PATH" PGHOST="$T/run" PGPORT=5433 PYTHONDONTWRITEBYTECODE=1 TZ=${TZ:-America/New_York}
cd "$wt" || exit 97
mods=$T/out/$sha.$$.modules.txt   # per run: two runs of one commit on a host never share a list
cp -f "$T/land-timings.json" "$T/land-timings.work.json" 2>/dev/null || echo '{}' > "$T/land-timings.work.json"
if [ -n "$IDS" ] && [ -f "$IDS" ]; then cp -f "$IDS" "$mods"
else LAND_TIMINGS=$T/land-timings.work.json python3 "$here/land_shard.py" "$@" > "$mods" || { echo "module list failed" >&2; exit 99; }; fi
# drop the ids that passed on this tree, then take this host's share (cached ids weigh nothing)
cached=$T/out/$sha.cached.$$
python3 "$here/run_cache.py" split --mods "$mods" ${SKIP:+--skip "$SKIP"} ${SHARD:+--shard "$SHARD"} \
  --timings "$T/land-timings.work.json" --cached-out "$cached" || { echo "shard split failed" >&2; exit 99; }
if [ -n "$SHARE_OUT" ]; then cat "$mods" "$cached" > "$SHARE_OUT.tmp" && mv -f "$SHARE_OUT.tmp" "$SHARE_OUT" || { echo "share list failed" >&2; exit 99; }; fi
if [ -s "$cached" ]; then sed 's/^/cached pass    0.0s /' "$cached"; echo "cached: $(grep -c . "$cached")"; fi
rm -f "$cached"
[ -s "$mods" ] || { echo "0 modules: 0 pass, 0 known red, 0 FAIL; 0 s with $workers workers"; exit 0; }
rc=0; PLX_MAIN_CI_PROGRESS=1 python3 tools/main_ci.py --repo "$wt" --workers "$workers" --no-audit --timings "$T/land-timings.work.json" --modules @"$mods" || rc=$?
# the run's measured memory (spark-capacity-1210: the worker size spark_test.sh uses is checked against it)
[ -z "$own" ] || echo "run memory peak: $(( $(cat "$own/memory.peak" 2>/dev/null || echo 0) / 1048576 )) MB with $workers workers"
[ -z "${dog:-}" ] || kill "$dog" 2>/dev/null
reap
exit $rc
} 203<&-
