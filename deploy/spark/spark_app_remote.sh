#!/bin/bash
# Runs ON a Spark: the app's typecheck and vitest for <sha> (spark_test.sh <sha> --app).
# usage: spark_app_remote.sh <sha> [typecheck|test|both] [<vitest file>...]   (default both; files: only those, a re-run)
# node_modules is installed once per package-lock.json (npm ci) under ~/plx-tests/app-modules/<lock hash>
# and linked into the checkout, so a second run of the same lockfile installs nothing.
set -uo pipefail
# vitest_split: vitest's output (ANSI removed) on stdin -> "vitest fail: <name>" for every failing test or file of its
# failure summary ("FAIL  file > suite > test") and "vitest timeout: <name>" for each of them whose error is vitest's own
# "Test timed out in <n>ms" (plx-ship re-runs a timeout-only failure once on the other Spark; no timeout is widened)
vitest_split() {
  awk '/^ *FAIL  /{n=$0; sub(/^ *FAIL +/, "", n); sub(/ +$/, "", n); print "vitest fail: " n; cur=n; next}
       /Test timed out in [0-9]+ ?ms/{if (cur != "") print "vitest timeout: " cur; cur=""; next}
       /⎯/{cur=""}' | awk '!seen[$0]++'
}
tsc_errors() {  # tsc's output on stdin -> "typecheck error: <file>:<line>:<TS code>" per error (plx-ship compares them with main's)
  sed -nE 's/^(.+)\(([0-9]+),[0-9]+\): error (TS[0-9]+):.*/typecheck error: \1:\2:\3/p' | awk '!seen[$0]++'
}
[ "${PLX_APP_REMOTE_LIB:-0}" = 1 ] && return 0 2>/dev/null
sha=$1 what=${2:-both}; shift; [ $# -gt 0 ] && shift; files=("$@")
T=$HOME/plx-tests
wt=$T/wt/app-$sha
mkdir -p "$T/wt" "$T/app-modules"
if [ ! -d "$wt" ]; then git -C "$T/repo.git" worktree prune; git -C "$T/repo.git" worktree add -q --detach "$wt" "$sha" || { echo "checkout failed" >&2; exit 97; }; fi
ls -1dt "$T"/wt/app-*/ 2>/dev/null | tail -n +5 | while read -r d; do [ -n "$(find "$d" -maxdepth 0 -mmin +180)" ] || continue; git -C "$T/repo.git" worktree remove --force "$d" 2>/dev/null || rm -rf "$d"; done
for v in $(compgen -e | grep -E '(KEY|SECRET|TOKEN|PASSWORD|PASSWD|DSN|CREDENTIAL)'); do unset "$v"; done
cd "$wt/app" || exit 97
lock=$(sha256sum package-lock.json | cut -c1-16)
nm=$T/app-modules/$lock
if [ ! -d "$nm/node_modules" ]; then
  mkdir -p "$nm.tmp.$$" && cp package.json package-lock.json "$nm.tmp.$$/" && (cd "$nm.tmp.$$" && npm ci --no-audit --no-fund --silent) \
    || { rm -rf "$nm.tmp.$$"; echo "npm ci failed" >&2; exit 98; }
  mv -T "$nm.tmp.$$" "$nm" 2>/dev/null || rm -rf "$nm.tmp.$$"
fi
ln -sfn "$nm/node_modules" node_modules
rc=0; t0=$(date +%s)
if [ "$what" = typecheck ] || [ "$what" = both ]; then
  tout=$(mktemp); npm run -s typecheck > "$tout" 2>&1; trc=$?; cat "$tout"
  if [ "$trc" = 0 ]; then echo "typecheck: ok"; else echo "typecheck: FAIL"; tsc_errors < "$tout"; rc=1; fi
  rm -f "$tout"
fi
if [ "$what" = test ] || [ "$what" = both ]; then
  # the whole run is kept; the tail shows how it ended and every failing test is named (the lander logs these names)
  vout=$(mktemp); npm test --silent -- "${files[@]+"${files[@]}"}" > "$vout" 2>&1; vrc=$?
  tail -25 "$vout"
  if [ "$vrc" = 0 ]; then echo "vitest: ok"
  else
    echo "vitest: FAIL"; rc=1
    sed -E 's/\x1b\[[0-9;]*m//g' "$vout" | vitest_split
    # vitest's "FAIL  file > suite > test" lines (de-duplicated, ANSI colours removed); a run that died without one says so
    names=$(sed -E 's/\x1b\[[0-9;]*m//g' "$vout" | grep -aE '^ *(FAIL|×) ' | sed -E 's/^ +//; s/ +$//' | awk '!seen[$0]++' | head -40)
    if [ -n "$names" ]; then echo "vitest failing tests:"; echo "$names" | sed 's/^/  /'; else echo "vitest failing tests: none named (exit $vrc; see the tail above)"; fi
  fi
  rm -f "$vout"
fi
echo "app ${sha:0:10} $what exit $rc ($(( $(date +%s) - t0 )) s)"
exit $rc
