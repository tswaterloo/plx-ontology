#!/bin/bash
# Run from a worktree of this repo; tools/box_isolation_probe.py measures the
# app meanwhile.
#
#   tools/box_isolation_load.sh SECONDS
#
# 1. "business-views style write": a transient unit in plx-bg.slice with the refresh's own unit
#   settings (Nice 15, idle IO class, CPU/IO weight 20/15, PGAPPNAME=plx-business-views so
#    pg_priority lowers its backend like the real one, work_mem 32MB) running, in a scratch
#    database of the main cluster (plx_isol_bench, created here, dropped at the end), a loop of
#    CREATE TABLE AS (~5 GB, logged: WAL and checkpoints like the real one) + CREATE INDEX (sort
#    spills to the temp tablespace on /data2 like the real one) + DROP, plus a whole read of the
#    real biz.records (cold pages, page cache churn).
# 2.
# 3. 12 CPU spinners and one fio sequential writer (1 MB blocks, fsync, 4 GB
#    file on /data/scratch) in the caller's session.
# Everything it starts ends with it (trap); the scratch database is dropped.
set -u
secs=${1:?SECONDS}
here=$(cd "$(dirname "$0")/.." && pwd)
out=${BOX_ISOLATION_OUT:-/data/scratch/box-isolation-1210}
mkdir -p "$out"
unit=box-isolation-bench-pg  # not plx-: the timed end is no unit failure alarm
pids=()
cleanup() {
  for p in "${pids[@]}"; do kill "$p" 2>/dev/null; done
  sudo systemctl stop "$unit" 2>/dev/null
  sudo systemctl reset-failed "$unit" 2>/dev/null   # its timed end (RuntimeMaxSec) is a "failure"
  sudo -u postgres psql -XAtq -c "DROP DATABASE IF EXISTS plx_isol_bench WITH (FORCE)" >/dev/null
  rm -f "$out/fio-writer.dat"
}
trap cleanup EXIT INT TERM

sudo systemctl reset-failed "$unit" 2>/dev/null   # a run before this one ended by its timer
sudo -u postgres psql -XAtq -c "DROP DATABASE IF EXISTS plx_isol_bench WITH (FORCE)" -c "CREATE DATABASE plx_isol_bench" || exit 1
sql="SET work_mem='32MB'; SET max_parallel_workers_per_gather=0;
DROP TABLE IF EXISTS w; CREATE TABLE w AS SELECT g, md5(g::text) a, repeat(md5(g::text), 6) b FROM generate_series(1, 18000000) g;
CREATE INDEX ON w (b); DROP TABLE w;"
read_sql="SELECT sum(length(r::text)) FROM biz.records r;"
sudo systemd-run --quiet --unit="$unit" --slice=plx-bg.slice --uid=postgres \
  -p Nice=15 -p IOSchedulingClass=idle -p CPUWeight=20 -p IOWeight=15 \
  -p RuntimeMaxSec="$secs" --setenv=PGAPPNAME=plx-business-views \
  /bin/bash -c "while :; do psql -XAtq -d plx_isol_bench -c \"$sql\" >/dev/null; done & while :; do psql -XAtq -d plx -c \"$read_sql\" >/dev/null; done & wait" || exit 1

for i in 1 2 3 4; do
  (cd "$here" && end=$((SECONDS + secs)); while [ $SECONDS -lt $end ]; do
     timeout $((end - SECONDS + 1)) python3 tools/testslot.py python3 -m unittest -q tests.test_no_hardcoded_cases >/dev/null 2>&1; done) &
  pids+=($!)
done
for i in $(seq 12); do timeout "$secs" python3 -c "while True: pass" & pids+=($!); done
timeout "$secs" fio --name=lanewriter --filename="$out/fio-writer.dat" --size=4G --bs=1M --rw=write \
  --fsync=16 --time_based --runtime="$secs" --output=/dev/null & pids+=($!)
echo "load on for ${secs}s: $unit in plx-bg.slice, 4 test runs, 12 spinners, 1 fio writer"
sleep "$secs"
