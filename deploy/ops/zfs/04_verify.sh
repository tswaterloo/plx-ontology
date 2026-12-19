#!/bin/bash
# Morning verification (~6 AM ET) of Postgres on the pool before 05_06_onto_data.sh deletes the ext4
# copy. Any failed check stops (exit 1) and the ext4 rollback stays available (03_rollback.sh).
# PASS writes /etc/plx/zfs/verified-at (05_06_onto_data.sh refuses without a fresh one).
source "$(dirname "$0")/common.sh"
CUT=$(grep -m1 "DOWNTIME begins" "$LOG" | cut -c1-17)   # the cutover's stamp in the move log
tools_ok; pool_ok
errs=$(sudo -n $ZPOOL status $POOL | awk '/NAME/{f=1;next} f&&NF>=5{print $3+$4+$5}' | paste -sd+ | bc)
[ "${errs:-0}" = 0 ] || die "pool read/write/checksum errors: $errs"
sc=$(sudo -n $ZPOOL status $POOL | grep -E "scan:" -A1 | tr '\n' ' ' || true)
# a scrub that found anything stops here; without one, 05_06_onto_data.sh's resilver reads and
# checksum-verifies every block and a full scrub on the fast disk follows it
case "$sc" in *"with 0 errors"*|*"none requested"*|"") say "scan: ${sc:-none}";; *"in progress"*) die "a scan is running: $sc";; *) die "scan reported: $sc";; esac
findmnt -n -o FSTYPE "$PGDATA" | grep -q zfs || die "$PGDATA is not on the pool"
psql -X -d plx -Atc "select 1" >/dev/null || die "Postgres does not answer"
bad=$(sudo -n journalctl -u postgresql@17-main --since "${CUT:-12 hours ago}" --no-pager 2>/dev/null \
  | grep -ciE "invalid page|could not read block|checksum|PANIC|could not open file" || true)
bad2=$(sudo -n grep -ciE "invalid page|could not read block|PANIC" /var/log/postgresql/postgresql-17-main.log 2>/dev/null || true)
[ "${bad:-0}" = 0 ] && [ "${bad2:-0}" = 0 ] || die "Postgres logged read errors ($bad journal, $bad2 log)"
# amcheck: the catalogs and the largest application btrees (compressed: a fifth of their size read)
psql -X -d plx -v ON_ERROR_STOP=1 -Atc "CREATE EXTENSION IF NOT EXISTS amcheck" >/dev/null
n=$(psql -X -d plx -v ON_ERROR_STOP=1 -Atc "SET statement_timeout = '45min';
  SELECT count(bt_index_check(c.oid)) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
  JOIN pg_am a ON a.oid = c.relam JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE a.amname = 'btree' AND i.indisvalid AND c.relpersistence = 'p'
    AND (n.nspname = 'pg_catalog' OR c.oid IN (
      SELECT c2.oid FROM pg_class c2 JOIN pg_am a2 ON a2.oid = c2.relam JOIN pg_index i2 ON i2.indexrelid = c2.oid
      WHERE a2.amname = 'btree' AND i2.indisvalid AND c2.relpersistence = 'p'
      ORDER BY pg_relation_size(c2.oid) DESC LIMIT 12))") || die "amcheck failed"
say "amcheck: ${n} btree indexes checked clean (catalogs + the 12 largest)"
# reads: the night's searches against the day before
psql -X -d plx -Atc "SELECT 'search total ms p50/p90 before: ' || coalesce(round(percentile_cont(0.5) within group (order by (timings->>'total')::float))::text,'-') || ' / ' || coalesce(round(percentile_cont(0.9) within group (order by (timings->>'total')::float))::text,'-') || ' (' || count(*) || ')' FROM search.query_log WHERE at BETWEEN now() - interval '48 hours' AND now() - interval '24 hours'" | tee -a "$LOG"
psql -X -d plx -Atc "SELECT 'search total ms p50/p90 since:  ' || coalesce(round(percentile_cont(0.5) within group (order by (timings->>'total')::float))::text,'-') || ' / ' || coalesce(round(percentile_cont(0.9) within group (order by (timings->>'total')::float))::text,'-') || ' (' || count(*) || ')' FROM search.query_log WHERE at > now() - interval '8 hours'" | tee -a "$LOG"
t0=$(date +%s%N); psql -X -d plx -Atc "SELECT count(*) FROM ontology.objects WHERE object_id LIKE 'a%'" >/dev/null; t1=$(date +%s%N)
say "probe read (objects range): $(( (t1 - t0) / 1000000 )) ms"
lag=$(standby_behind_mb); [ "$lag" -ge 0 ] && [ "$lag" -lt 4096 ] || die "standby ${lag} MB behind"
say "standby ${lag} MB behind"
for u in plx-backup plx-physical-guard plx-offbox-restic; do
  r=$(systemctl show $u -p Result --value); [ "$r" = success ] || die "$u result $r"
done
say "backups: plx-backup, plx-physical-guard, plx-offbox-restic last results success"
sudo -n mkdir -p /etc/plx/zfs; date +%s | sudo -n tee /etc/plx/zfs/verified-at >/dev/null
say "VERIFY PASS: 05_06_onto_data.sh may run"
