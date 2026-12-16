#!/bin/bash
# Run an eval, bench, replay or any read-only job ON A SPARK instead of the box (the box keeps
# Postgres, capture and the app; the job's Python, its tool hosts and its Claude sessions use the
# Spark's 20 cores).
#   spark_run.sh [--host s7d3d|sb4ec] [--sha <commit>] [--ship <path>]... [--out <dir>]...
#                [--env NAME]... [--state copy|none] [--state-stale-ok] [--pg standby] [--pg-sessions N] [--name <label>] [--spark-out <dir>]...
#                [--mem-high-percent 85|90] [--cleanup-ship] -- <command> [args...]
# Postgres: the hot standby this Spark reads (its own; sb4ec: s7d3d's over the LAN), as plx_eval,
#   a FULL reader, read-only by being a standby, once standby_guard.py passes (in recovery, a
#   commit replayed within 10 min). SPARK RUNS NEVER READ THE BOX'S POSTGRES: every byte back
#   is AWS egress ($0.09/GB; the old relay cost ~$50-140/day). No usable standby: exit 94, the
#   job does not run. A job that must write uses the Spark's scratch Postgres (~/plx-tests,
#   PGPORT=5433), never the box. --pg standby is the only value (kept for old callers).
# --pg-sessions N (default $SPARK_PG_SESSIONS, else spark_run_remote.PG_SESSIONS_DEFAULT = 32; 1..128): at most N of the run's Postgres sessions
#   open at once, over all its processes (the reader role's limit is shared by every run on both Sparks);
#   a login past it waits up to 120 s for one to close, then gets "too many connections" (53300).
# The sandbox is read-only except the --out folders, a /tmp of the run's own, the Claude
#   homes (Claude writes its session files there) and the Spark's state copy (never copied back).
# Inside the job the box's paths hold (deploy/spark/spark_run_remote.py builds the sandbox):
#   /data/OntologyProject and the caller's checkout path = <commit> (default: HEAD of the
#   checkout you run from); /data/venv = the Spark's Python; /data/plx-state = the Spark's copy
#   of the box's stores (spark_state_sync.py, kept by plx-spark-state-sync.timer; a capture
#   copy older than 30 h refuses the run unless --state-stale-ok; --state none: empty); postgresql:///plx = the
#   Spark's standby as plx_eval (above); `claude` and the Workbench/autopilot Claude homes with the current access
#   token (spark_cred_sync.sh); `sudo -n -u X cmd` runs cmd.
# --ship <path>: a file or folder (scripts, host configs, question sets) copied to the Spark at the
#   same path before the run. --out <dir>: shipped too, and copied BACK to the box after the run
#   (only these come back). Paths under /data/plx-state, /etc, /var/lib or a home's .ssh/.claude
#   are refused (use --state).
# --spark-out <dir>: a folder that LIVES on the Spark (~/plx-run/files<dir>), bound writable in the sandbox and
#   never shipped from the box or copied back (a long-lived runner's own output: the box fetches it, as
#   operating/pg/plan_sections_pull.py does); created there when missing.
# --env NAME: pass that variable's value (it travels on ssh's stdin, never a command line or a
#   file on the Spark). Without --env only TZ/LANG and PLX_* variables that do not look like
#   secrets pass; a secret (KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|DSN in the name) only by --env.
# Sandbox: auto (default) = bwrap where it starts. On a Spark where it cannot (sb4ec: AppArmor blocks
#   user namespaces) the job runs with NO SANDBOX: deploy/spark/pathmap.c (LD_PRELOAD, built on the
#   Spark) maps the same binds, refuses writes under read-only ones, TMPDIR is the run's own tmp, and
#   Postgres is the same standby as plx_eval.
#   --no-sandbox forces that mode; --sandbox fails instead of running without one.
# --fallback-host H (or SPARK_FALLBACK_HOST): a job that may run on either Spark runs on H when --host cannot
#   be reached (after spark_ssh.sh's tries); without it the run ends 96.
# Output streams back; exit code = the job's (94 = no usable standby, 96 = no Spark reachable, 97 = setup failed).
# Example (an Ask bench as the owner, 4 workers):
#   deploy/spark/spark_run.sh --sha HEAD --ship /data/scratch/my-job/bench.py --out /data/scratch/my-job/out \
#     --env PLX_WORKBENCH_SESSION_SECRET --env PLX_EVAL_READER -- python3 /data/scratch/my-job/bench.py ...
set -uo pipefail
here=$(dirname "$(readlink -f "$0")")
ssh_cfg=${PLX_SPARK_SSH_CONFIG:-/data/plx-state/ts-petra/ssh_config}
host=${SPARK_HOST:-s7d3d} fallback=${SPARK_FALLBACK_HOST:-} sha="" state=copy stale_ok=0 pg=${SPARK_PG:-standby} name="" sandbox=auto cleanup_ship=0 ships=() outs=() envs=() sparkouts=() pg_sessions=${SPARK_PG_SESSIONS:-}
mem_high_percent=85
mem_cap=${SPARK_MEM_CAP_GB:-} cpu_weight=${SPARK_CPU_WEIGHT:-100} swap_max=${SPARK_SWAP_MAX:-512M}
while [ $# -gt 0 ]; do case "$1" in
  --host) host=$2; shift 2 ;; --fallback-host) fallback=$2; shift 2 ;; --sha) sha=$2; shift 2 ;; --ship) ships+=("$2"); shift 2 ;;
  --out) outs+=("$2"); shift 2 ;; --env) envs+=("$2"); shift 2 ;; --state) state=$2; shift 2 ;;
  --pg) pg=$2; shift 2 ;; --pg-sessions) pg_sessions=$2; shift 2 ;; --spark-out) sparkouts+=("$2"); shift 2 ;;
  --mem-cap) mem_cap=$2; shift 2 ;; --cpu-weight) cpu_weight=$2; shift 2 ;;
  --mem-high-percent) mem_high_percent=${2-}; [ $# -ge 2 ] || exit 2; shift 2 ;;
  --name) name=$2; shift 2 ;; --no-sandbox) sandbox=never; shift ;; --sandbox) sandbox=always; shift ;;
  --cleanup-ship) cleanup_ship=1; shift ;; --state-stale-ok) stale_ok=1; shift ;; --) shift; break ;; -h|--help) sed -n 2,40p "$0"; exit 2 ;;
  *) echo "spark_run: unknown option $1 (the command goes after --)" >&2; exit 2 ;; esac; done
[ $# -gt 0 ] || { echo "usage: spark_run.sh [options] -- <command> [args...]" >&2; exit 2; }
case "$host" in s7d3d|sb4ec) ;; *) echo "spark_run: --host is s7d3d or sb4ec" >&2; exit 2 ;; esac
case "$fallback" in ""|s7d3d|sb4ec) ;; *) echo "spark_run: --fallback-host is s7d3d or sb4ec" >&2; exit 2 ;; esac
case "$state" in copy|none) ;; *) echo "spark_run: --state is copy or none" >&2; exit 2 ;; esac
[ -z "$pg_sessions" ] || { [[ "$pg_sessions" =~ ^[1-9][0-9]{0,2}$ ]] && [ "$pg_sessions" -le 128 ]; } || { echo "spark_run: --pg-sessions must be an integer 1..128" >&2; exit 2; }
case "$pg" in standby) ;; *) echo "spark_run: --pg is standby only: Spark runs never read the box's Postgres (AWS egress)" >&2; exit 2 ;; esac
[ -z "$mem_cap" ] || [[ "$mem_cap" =~ ^[1-9][0-9]*$ ]] || { echo "spark_run: --mem-cap must be a positive integer GB" >&2; exit 2; }
case "$mem_high_percent" in 85|90) ;; *) echo "spark_run: --mem-high-percent must be 85 or 90" >&2; exit 2 ;; esac
[[ "$cpu_weight" =~ ^[1-9][0-9]{0,3}$ ]] || { echo "spark_run: --cpu-weight must be 1..9999" >&2; exit 2; }
[[ "$swap_max" =~ ^[0-9]+[KMG]?$ ]] || swap_max=512M
# the memory a run leaves the Spark's own services (one definition: the host chosen, and
# its fallback when that one is reached instead)
mem_reserve_of() {
  if [ -n "${SPARK_MEM_RESERVE_GB:-}" ] && [[ "$SPARK_MEM_RESERVE_GB" =~ ^[0-9]+$ ]]; then
    echo "$SPARK_MEM_RESERVE_GB"
  elif [ "$1" = sb4ec ]; then
    echo 24   # sb4ec: protect unified GPU LLM + standby PG + WAL archive + oldmail-store
  else
    echo 20   # s7d3d: protect unified GPU LLM + standby PG
  fi
}
mem_reserve=$(mem_reserve_of "$host")
top=$(git rev-parse --show-toplevel 2>/dev/null || echo /data/OntologyProject)
sha=$(git -C "$top" rev-parse --verify -q "${sha:-HEAD}^{commit}") || { echo "spark_run: unknown commit ${sha:-HEAD}" >&2; exit 2; }
[[ "$PWD" == "$top" || "$PWD" == "$top"/* ]] && cwd=$PWD || cwd=$top
refuse() { echo "spark_run: refused $1: $2" >&2; exit 2; }
norm() { realpath -m -- "$1"; }
paths=() ship_paths=() out_paths=()
for p in "${ships[@]+"${ships[@]}"}" "${outs[@]+"${outs[@]}"}" "${sparkouts[@]+"${sparkouts[@]}"}"; do
  r=$(norm "$p"); [[ "$r" =~ ^/[A-Za-z0-9._/@+-]+$ ]] || refuse "$p" "path characters"
  case "$r" in /|/data|/data/plx-state|/data/plx-state/*|/etc|/etc/*|/var/lib/*|/root*|*/.ssh|*/.ssh/*|*/.claude|*/.claude/*|*/.config/plx/*.env|/data/OntologyProject|/data/OntologyProject/*)
    refuse "$p" "not shippable (state comes from --state; code from --sha)" ;; esac
done
for p in "${ships[@]+"${ships[@]}"}" "${outs[@]+"${outs[@]}"}"; do paths+=("$(norm "$p")"); done
for p in "${ships[@]+"${ships[@]}"}"; do ship_paths+=("$(norm "$p")"); done
for p in "${outs[@]+"${outs[@]}"}"; do out_paths+=("$(norm "$p")"); done
spark_out_paths=(); for p in "${sparkouts[@]+"${sparkouts[@]}"}"; do spark_out_paths+=("$(norm "$p")"); done
for o in "${outs[@]+"${outs[@]}"}"; do mkdir -p "$(norm "$o")"; done
for p in "${ships[@]+"${ships[@]}"}"; do [ -e "$p" ] || refuse "$p" "does not exist"; done
# one shared connection for the whole run, tried again with backoff (spark_ssh.sh); the job's
# own other Spark (--fallback-host / SPARK_FALLBACK_HOST, a job that may run on either) when it
# cannot be reached
. "$here/spark_ssh.sh"
trap spark_ssh_close EXIT   # (the run's own cleanup below takes over, and ends it too)
if ! spark_ssh_open "$host"; then
  if [ -n "$fallback" ] && [ "$fallback" != "$host" ] && spark_ssh_open "$fallback"; then
    echo "spark_run: $host unreachable: running on $fallback (its fallback)" >&2
    host=$fallback
  else
    spark_ssh_close; echo "spark_run: $host unreachable (exit 96)" >&2; exit 96
  fi
fi
mem_reserve=$(mem_reserve_of "$host")   # again for the host the run lands on (its fallback)
R="ssh -F $ssh_cfg -o BatchMode=yes -o ConnectTimeout=15 $spark_ssh_mux $host"
# The Spark's Claude login (spark_cred_sync.sh's copy) must be present and not about to run
# out, else every Claude call of the job answers "Not logged in": stop here, loudly, instead of
# producing those results. SPARK_SKIP_LOGIN_CHECK=1 for a job that makes no Claude call.
# An app job (a box unit given the app's model accounts: owner 12-10/12-13, UAT first, COS while
# UAT is over its limit; operating/model_account.py) calls Claude on the account chosen now:
# its token goes in CLAUDE_CODE_OAUTH_TOKEN on ssh stdin (--env), never a file on the Spark, a
# command line or a log, and the synced login files (a person's login) are not used at all.
oauth_passed=0
if [ "${SPARK_SKIP_LOGIN_CHECK:-0}" != 1 ] && [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}${PLX_AI_FALLBACK_OAUTH_TOKEN:-}" ]; then
  acct_root=$(readlink -f "$here/../..")
  acct_var=$(cd "$acct_root" && python3 -m operating.model_account var 2>/dev/null)
  case "$acct_var" in
    CLAUDE_CODE_OAUTH_TOKEN|PLX_AI_FALLBACK_OAUTH_TOKEN)
      CLAUDE_CODE_OAUTH_TOKEN=${!acct_var}; export CLAUDE_CODE_OAUTH_TOKEN
      echo "spark_run: model account $(cd "$acct_root" && python3 -m operating.model_account active 2>/dev/null)" >&2
      have=0; for e in "${envs[@]+"${envs[@]}"}"; do [ "$e" = CLAUDE_CODE_OAUTH_TOKEN ] && have=1; done
      [ "$have" = 1 ] || envs+=(CLAUDE_CODE_OAUTH_TOKEN) ;;
    *) echo "spark_run: no usable app model account token; the job falls back to the login check" >&2 ;;
  esac
fi
# an app job (PLX_MODEL_ACCOUNT_REQUIRED=1, the plx- units) with no token is refused: it never
# falls back to a login file on the Spark (a person's)
if [ "${SPARK_SKIP_LOGIN_CHECK:-0}" != 1 ] && [ "${PLX_MODEL_ACCOUNT_REQUIRED:-}" = 1 ] \
   && [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
  echo "spark_run: an app job with no app model account token: refused (exit 95)" >&2; exit 95
fi
for e in "${envs[@]+"${envs[@]}"}"; do
  [ "$e" = CLAUDE_CODE_OAUTH_TOKEN ] && [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && oauth_passed=1
done
if [ "${SPARK_SKIP_LOGIN_CHECK:-0}" != 1 ] && [ "$oauth_passed" != 1 ]; then
  profile=${SPARK_LOGIN_PROFILE:-both}
  case "$profile" in
    both|autopilot|plx-workbench) ;;
    *) echo "spark_run: unknown login profile" >&2; exit 2 ;;
  esac
  login_msg=$($R python3 - "$profile" 2>&1 <<'PY'
import json, os, sys, time
bad = []
profiles = ("plx-workbench", "autopilot") if sys.argv[1] == "both" else (sys.argv[1],)
for d in profiles:
    p = os.path.expanduser("~/plx-ai/home/%s/.claude/.credentials.json" % d)
    try:
        left = json.load(open(p))["claudeAiOauth"]["expiresAt"] / 1000 - time.time()
    except Exception as e:
        bad.append("%s: unreadable (%s)" % (d, type(e).__name__))
        continue
    if left < 120:
        bad.append("%s: login expired or expiring (%d s left)" % (d, left))
print("; ".join(bad))
sys.exit(1 if bad else 0)
PY
  ) || { echo "spark_run: the Claude login on $host is not valid ($login_msg); run the login sync (systemctl start plx-spark-cred-sync) or set SPARK_SKIP_LOGIN_CHECK=1 for a job without Claude calls (exit 95)" >&2; exit 95; }
fi
# the commit's objects only (as spark_test.sh): no data, no secrets
GIT_SSH_COMMAND="ssh -F $ssh_cfg $spark_ssh_mux" git -C "$top" push -q "$host:plx-tests/repo.git" "$sha:refs/plx/$sha" \
  || { echo "spark_run: push to $host failed" >&2; exit 97; }
rh=$(cat "$here/spark_run_remote.py" "$here/standby_guard.py" "$here/pathmap.c" | sha256sum | cut -c1-12)
$R "test -s ~/plx-run/r-$rh/spark_run_remote.py" 2>/dev/null || {
  $R "mkdir -p ~/plx-run/r-$rh" && scp -q -F "$ssh_cfg" $spark_ssh_mux "$here/standby_guard.py" "$host:plx-run/r-$rh/.guard.$$" \
    && scp -q -F "$ssh_cfg" $spark_ssh_mux "$here/pathmap.c" "$host:plx-run/r-$rh/.pathmap.$$" \
    && scp -q -F "$ssh_cfg" $spark_ssh_mux "$here/spark_run_remote.py" "$host:plx-run/r-$rh/.remote.$$" \
    && $R "mv -f ~/plx-run/r-$rh/.pathmap.$$ ~/plx-run/r-$rh/pathmap.c && mv -f ~/plx-run/r-$rh/.guard.$$ ~/plx-run/r-$rh/standby_guard.py && mv -f ~/plx-run/r-$rh/.remote.$$ ~/plx-run/r-$rh/spark_run_remote.py"; } || { echo "spark_run: copy to $host failed" >&2; exit 97; }
shipped_clean=()
errlog=""
# The run's scope on the Spark is named, and a caller ended before the run returns (its unit's
# timeout, a kill) stops it there: 12-14 a plx-document-readings run timed out at 8 h on the box
# while its export on sb4ec ran on for 14 h, reading (and paying for) the same documents as the
# next run beside it, its readings never brought back.
scope="plx-run-$(printf '%s' "${name:-run}" | tr -c 'A-Za-z0-9_-' '-' | cut -c1-40)-$$-$(date +%s)"
remote_running=0
cleanup() {
  if [ "$remote_running" = 1 ]; then
    timeout 30 $R "systemctl --user stop $scope.scope" >/dev/null 2>&1 \
      && echo "spark_run: stopped $scope on $host (the caller ended first)" >&2 \
      || echo "spark_run: could not stop $scope on $host" >&2
  fi
  [ -n "$errlog" ] && rm -f "$errlog"
  if [ "$cleanup_ship" = 1 ] && [ "${#shipped_clean[@]}" -gt 0 ]; then
    local q="" r
    for r in "${shipped_clean[@]}"; do
      q="$q ~/plx-run/files$r"
    done
    $R "rm -rf --$q" 2>/dev/null || true
  fi
  spark_ssh_close
}
trap cleanup EXIT
trap 'exit 143' TERM INT HUP
for r in "${paths[@]+"${paths[@]}"}"; do
  [ -e "$r" ] || continue
  if [ "$cleanup_ship" = 1 ]; then
    for s in "${ship_paths[@]+"${ship_paths[@]}"}"; do
      if [ "$s" = "$r" ]; then shipped_clean+=("$r"); break; fi
    done
  fi
  $R "mkdir -p -m 700 ~/plx-run/files$(dirname "$r")" && \
  rsync -a --delete -e "ssh -F $ssh_cfg -o BatchMode=yes $spark_ssh_mux" "$r" "$host:plx-run/files$(dirname "$r")/" \
    || { echo "spark_run: shipping $r failed" >&2; exit 97; }
done
for r in "${spark_out_paths[@]+"${spark_out_paths[@]}"}"; do
  $R "mkdir -p -m 700 ~/plx-run/files$r" || { echo "spark_run: creating $r on $host failed" >&2; exit 97; }
done
# the run description, one JSON line on stdin (variable values never on a command line)
spec=$(SPEC_SHA=$sha SPEC_TREE=$top SPEC_CWD=$cwd SPEC_STATE=$state SPEC_STALE_OK=$stale_ok SPEC_PG=$pg SPEC_PG_SESSIONS=$pg_sessions SPEC_NAME=${name:-$(basename "$top")} SPEC_SANDBOX=$sandbox \
  python3 "$here/spark_run_spec.py" "${#ship_paths[@]}" "${ship_paths[@]+"${ship_paths[@]}"}" \
  "$(( ${#out_paths[@]} + ${#spark_out_paths[@]} ))" "${out_paths[@]+"${out_paths[@]}"}" "${spark_out_paths[@]+"${spark_out_paths[@]}"}" "${#envs[@]}" "${envs[@]+"${envs[@]}"}" "$@") || exit 2
# memory guard (as spark_test.sh): the run's scope holds MemoryMax = min(MemAvailable - reserve,
# mem_cap). Use 85% unless the caller requested 90% and the full requested cap fits.
# Keep MemorySwapMax bounded so Sparks never thrash swap, and
# the run is the kernel's first choice under memory pressure (oom_score_adj 800: 11-22 an eval
# beside the s7d3d standby got the standby OOM-killed; a user scope cannot protect the standby
# itself, so the runs volunteer first)
started=$(date +%s)
errlog=$(mktemp)
remote_running=1
printf '%s\n' "$spec" | $R "mem=\$(awk '/MemAvailable/ {print int(\$2/1048576)}' /proc/meminfo); cap=\$((mem-${mem_reserve}));
  [ -z '${mem_cap}' ] || [ \$cap -le ${mem_cap:-9999} ] || cap=${mem_cap:-9999};
  [ \$cap -ge 4 ] || cap=4;
  pct=85; if [ \"\$cap\" = '${mem_cap}' ]; then pct=$mem_high_percent; fi;
  high=\$((cap * pct / 100)); [ \$high -ge 3 ] || high=3;
  exec systemd-run --user --scope -q --unit=$scope -p CPUWeight=${cpu_weight} -p MemoryHigh=\${high}G -p MemoryMax=\${cap}G -p MemorySwapMax=${swap_max} -- choom -n 800 -- python3 ~/plx-run/r-$rh/spark_run_remote.py" \
  2> >(tee "$errlog" >&2)
rc=$?
remote_running=0
# a broken standby.json on the Spark (its guard says so on stderr) raises one ops alarm per change
sleep 0.3
python3 "$here/standby_settings_alarm.py" "$host" "$errlog" --asked || true
rm -f "$errlog"
errlog=""
for o in "${outs[@]+"${outs[@]}"}"; do
  r=$(norm "$o")
  mkdir -p "$r" && rsync -a -e "ssh -F $ssh_cfg -o BatchMode=yes $spark_ssh_mux" "$host:plx-run/files$r/" "$r/" || { echo "spark_run: copying $r back failed" >&2; [ $rc != 0 ] || rc=97; }
done
echo "spark_run ${sha:0:10} on $host exit $rc ($(( $(date +%s) - started )) s)" >&2
exit $rc
