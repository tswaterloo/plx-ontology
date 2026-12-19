#!/bin/bash
# Step 3, the cutover (DOWNTIME ~15-25 min: Postgres stopped, so the API, capture's database
# writes and every job wait). Bash 03_cutover.sh
# Order: checks -> clean stop -> final offline copy -> WAL to its ext4 path -> ext4 data directory
# kept as main.ext4 -> dataset mounted at the same path -> boot wiring -> start -> checks.
# Any failure before Postgres runs on the pool puts the ext4 layout back (restore_ext4) and starts
# Postgres there: the downtime ends either way. After the start on the pool, roll back with
# 03_rollback.sh (it copies the pool's changes back first: never start the old files alone).
source "$(dirname "$0")/common.sh"
STARTED_ON_POOL=0
restore_ext4() {
  say "restoring the ext4 layout"
  if mountpoint -q "$PGDATA"; then sudo -n umount "$PGDATA"; fi
  if [ -d "$EXT4_COPY" ]; then
    [ -d "$PGDATA" ] && sudo -n rmdir "$PGDATA" 2>/dev/null || true
    sudo -n mv "$EXT4_COPY" "$PGDATA"
  fi
  if [ -d "$PGWAL" ] && [ ! -e "$PGDATA/pg_wal" ]; then sudo -n mv "$PGWAL" "$PGDATA/pg_wal"; fi
  if [ "$REHEARSAL" != 1 ]; then
    sudo -n rm -f /etc/systemd/system/postgresql@${CLUSTER}.service.d/zz-plx-zfs.conf
    echo "$STAGE" | sudo -n tee "$MOUNTPOINT_FILE" >/dev/null
    sudo -n systemctl daemon-reload
  fi
  sudo -n systemctl start postgresql@${CLUSTER}
  say "Postgres started on the ext4 data directory (cutover abandoned)"
  [ "$REHEARSAL" = 1 ] || bash "$(dirname "$0")/jobs_resume.sh"
}
trap 'rc=$?; if [ $rc -ne 0 ] && [ $STARTED_ON_POOL = 0 ]; then restore_ext4; fi' EXIT

# 0. checks before any stop
tools_ok; pool_ok
mountpoint -q "$STAGE" || die "$STAGE not mounted (step 1)"
sudo -n test -f "$STAGE/PG_VERSION" || die "no copy in $STAGE (step 2)"
need_free /data2 40 "the last pass and the first night's writes"
need_free /data 60 "the /data floor"
cap=$(sudo -n $ZPOOL list -H -o capacity $POOL | tr -d %); [ "$cap" -lt 70 ] || die "pool ${cap}% full"
lag=$(standby_behind_mb); say "standby replay ${lag} MB behind"
[ "$lag" -ge 0 ] && [ "$lag" -lt 4096 ] || die "standby ${lag} MB behind (want < 4096): the fallback must be current"
j=$(heavy_db_jobs); [ -z "$j" ] || die "a heavy database job is running: $j"
[ -e "$EXT4_COPY" ] && die "$EXT4_COPY already exists"
[ -e "$PGWAL" ] && die "$PGWAL already exists"
sudo -n test -d "$PGDATA/pg_wal" -a ! -L "$PGDATA/pg_wal" || die "$PGDATA/pg_wal is not a plain directory"

# the heavy jobs paused for the window (jobs_pause.sh; resumed at the end, and by restore_ext4)
[ "$REHEARSAL" = 1 ] || bash "$(dirname "$0")/jobs_pause.sh"
# 1. clean stop (fast: sessions ended, a shutdown checkpoint written)
say "DOWNTIME begins: stopping Postgres"
lsn=$(pq -Atc "CHECKPOINT; SELECT pg_current_wal_lsn()" | tail -1)
sudo -n systemctl stop postgresql@${CLUSTER}
sudo -n -u postgres /usr/lib/postgresql/17/bin/pg_controldata "$PGDATA" | grep -q "shut down$" \
  || die "Postgres did not shut down cleanly"
say "stopped cleanly; last LSN before stop ${lsn}"

# 2. final offline pass: everything but pg_wal, files changed since step 2 (size and time)
copy_tree "$PGDATA" "$STAGE" 0 "${WORKERS:-4}" nice -n0
sudo -n $ZPOOL sync $POOL
say "final pass done: $(sudo -n $ZFS list -H -o used,logicalused,compressratio $DS)"
# the two trees must name the same files with the same sizes
diff <(sudo -n find "$PGDATA" -path "$PGDATA/pg_wal" -prune -o -type f -printf '%P %s\n' | grep -v '^postmaster\.' | sort) \
     <(sudo -n find "$STAGE" -type f -printf '%P %s\n' | sort) >/tmp/plx-zfs-diff.txt \
  || die "file lists differ after the final pass (/tmp/plx-zfs-diff.txt)"
say "file lists and sizes match"

# 3. WAL to its own ext4 path; the pool's copy points at it
sudo -n mv "$PGDATA/pg_wal" "$PGWAL"
sudo -n ln -s "$PGWAL" "$STAGE/pg_wal"; sudo -n chown -h postgres:postgres "$STAGE/pg_wal"
# 4. the ext4 directory kept as the rollback; the dataset at the data directory's path
sudo -n mv "$PGDATA" "$EXT4_COPY"
sudo -n umount "$STAGE"
sudo -n mkdir -p "$PGDATA"; sudo -n mount -t zfs $DS "$PGDATA"
sudo -n chown postgres:postgres "$PGDATA"; sudo -n chmod 0700 "$PGDATA"
# 5. boot wiring: the pool mounts the data directory; Postgres waits for it
if [ "$REHEARSAL" != 1 ]; then
  echo "$PGDATA" | sudo -n tee "$MOUNTPOINT_FILE" >/dev/null
  sudo -n mkdir -p /etc/systemd/system/postgresql@${CLUSTER}.service.d
  sudo -n install -m 0644 "$(dirname "$0")/postgresql-needs-zfs.conf" \
    /etc/systemd/system/postgresql@${CLUSTER}.service.d/zz-plx-zfs.conf
  sudo -n systemctl daemon-reload
fi

# 6. start on the pool
sudo -n systemctl start postgresql@${CLUSTER}
STARTED_ON_POOL=1
for i in $(seq 1 60); do pq -Atc "select 1" >/dev/null 2>&1 && break; sleep 2; done
pq -Atc "select 1" >/dev/null || die "Postgres does not answer on the pool (03_rollback.sh)"
dd=$(pq -Atc "show data_directory"); [ "$dd" = "$PGDATA" ] || die "data_directory is $dd"
findmnt -n -o FSTYPE "$PGDATA" | grep -q zfs || die "$PGDATA is not the ZFS dataset"
pq -Atc "CREATE TEMP TABLE plx_zfs_probe AS SELECT 1 AS x; SELECT count(*) FROM pg_class" >/dev/null \
  || die "a write on the pool failed (03_rollback.sh)"
say "Postgres runs on the pool; WAL $(pq -Atc 'select pg_current_wal_lsn()')"
sleep 60
lag=$(standby_behind_mb); say "standby replay ${lag} MB behind after the start (the stream continues)"
[ "$REHEARSAL" = 1 ] || bash "$(dirname "$0")/jobs_resume.sh"
say "DOWNTIME ends. Rollback from here: 03_rollback.sh. Next: 04_verify.sh, then 05_06_onto_data.sh"
