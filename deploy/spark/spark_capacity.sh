#!/bin/bash
# Runs ON a Spark (spark_test.sh ships it beside spark_test_remote.sh). The test runs' share of the host
# (spark-capacity-1210):
#   spark_capacity.sh probe
#       one line "cores load1 avail_gb user_scope headroom_gb". headroom_gb = the memory the host's other
#       bounded jobs (spark_run scopes, an app check) may still claim: the sum of min(memory.peak, memory.max) -
#       memory.current over every transient scope with a finite limit that is not test infrastructure (a test
#       run, main_ci, the test Postgres). spark_test.sh reserves it plus a small floor, instead of a fixed guess.
#       Each
#       stopped run's end file (~/plx-tests/out/<unit>.end) says "preempted by the lander", so its
#       spark_test.sh runs that share again once the lander is done. Prints one line: what it stopped.
#   spark_capacity.sh lander-busy
#       exit 0 while a lander run holds the host (a plx-test-lander-*.scope exists, or the lander claimed the
#       host under 180 s ago: the gap between its preempt and its scope), else exit 1.
# Nothing here touches a process outside this user's test scopes (no pkill; units by exact name).
# Test overrides: SPARK_SYSTEMCTL (the systemctl to call), SPARK_CGROUP_USER (the user manager's cgroup dir).
set -uo pipefail
T=$HOME/plx-tests; mkdir -p "$T/out"
sc=${SPARK_SYSTEMCTL:-systemctl}
U=${SPARK_CGROUP_USER:-/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service}
CLAIM_S=180

scopes() { ls -d "$U"/*.scope "$U"/*/*.scope 2>/dev/null; }
cmdlines() { local p; for p in $(cat "$1/cgroup.procs" 2>/dev/null); do { tr '\0' ' ' < "/proc/$p/cmdline"; } 2>/dev/null; echo; done; }
# a test run or the test Postgres (their memory is the test runs' own, sized by the worker count)
# 12-16: never "cmdlines | grep -q" under pipefail: grep -q leaves at the first match, the writer dies of SIGPIPE
# (141) and the pipeline fails, so the test Postgres (six processes, memory.peak 33 GB since it started) was read as
# another job's 32 GB of headroom on both Sparks: 1-5 test workers instead of 10-15, the nightly suite 2.6 h.
# The whole command list is read first, then matched.
is_test() {
  case "$(basename "$1")" in plx-test-*|plx-tests-pg-*) return 0 ;; esac
  local c; c=$(cmdlines "$1")
  [[ "$c" =~ plx-tests/pg/bin/postgres|tools/main_ci\.py|spark_test_remote ]]
}
lane_runs() {
  local d
  for d in $(scopes); do
    case "$(basename "$d")" in
      plx-test-lane-*.scope) echo "$d" ;;
      run-u*.scope) [ "$(cat "$d/cpu.weight" 2>/dev/null)" = 100 ] && [[ "$(cmdlines "$d")" == *spark_test_remote* ]] && echo "$d" ;;
    esac
  done
}

case "${1:-}" in
  probe)
    head=0
    # a job may come back to its own measured high-water mark (memory.peak), never past its limit; its limit alone
    # is a ceiling, not a need (12-10: four 8 GB plan jobs at 0.2-2.6 GB would have reserved 42 GB). A job that grows
    # past both meets the OOM order instead: test runs carry oom_score_adj 800 and their lander re-queues them.
    for d in $(scopes); do
      max=$(cat "$d/memory.max" 2>/dev/null) || continue; [[ "$max" =~ ^[0-9]+$ ]] || continue
      is_test "$d" && continue
      cur=$(cat "$d/memory.current" 2>/dev/null || echo 0); pk=$(cat "$d/memory.peak" 2>/dev/null || echo "$max")
      [[ "$pk" =~ ^[0-9]+$ ]] || pk=$max; [ "$pk" -le "$max" ] || pk=$max
      [ "$pk" -le "$cur" ] || head=$((head + pk - cur))
    done
    scope=0; systemd-run --user --scope -q -p CPUWeight=100 true >/dev/null 2>&1 && scope=1
    echo "$(nproc) $(cut -d' ' -f1 /proc/loadavg) $(awk '/MemAvailable/ {print int($2/1048576)}' /proc/meminfo) $scope $(( (head + 1073741823) / 1073741824 ))"
    ;;
  preempt)
    date +%s > "$T/lander.claim"
    n=0 gb=0
    for d in $(lane_runs); do u=$(basename "$d")
      m=$(cat "$d/memory.current" 2>/dev/null || echo 0)
      echo "preempted by the lander at $(date '+%F %T')" > "$T/out/$u.end"
      if "$sc" --user stop "$u" 2>/dev/null; then n=$((n + 1)); gb=$((gb + m / 1073741824)); else echo "preempt: could not stop $u" >&2; fi
    done
    echo "preempted $n lane test runs (~${gb} GB)"
    ;;
  lander-busy)
    for d in $(scopes); do case "$(basename "$d")" in plx-test-lander-*.scope) exit 0 ;; esac; done
    c=$(cat "$T/lander.claim" 2>/dev/null)
    [[ "$c" =~ ^[0-9]+$ ]] && [ $(( $(date +%s) - c )) -lt $CLAIM_S ] && exit 0
    exit 1
    ;;
  *) echo "usage: spark_capacity.sh probe|preempt|lander-busy" >&2; exit 2 ;;
esac
