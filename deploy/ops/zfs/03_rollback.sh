#!/bin/bash
# Rollback of the cutover while the ext4 copy exists (before step 5): DOWNTIME ~15-30 min.
# Postgres stopped on the pool; every file the pool's run changed copied back onto the ext4 copy
# (the WAL directory is the same on both sides, so the data files must follow it: never start the
# old files alone, the standby already has the newer WAL); the ext4 directory put back at the data
# directory's path; the boot wiring removed; Postgres started on ext4. The pool stays (01_pool.sh
# --undo removes it).
source "$(dirname "$0")/common.sh"
[ -d "$EXT4_COPY" ] || die "$EXT4_COPY is gone (step 5 ran): roll back from the standby or the physical backup instead"
findmnt -n -o FSTYPE "$PGDATA" | grep -q zfs || die "$PGDATA is not on the pool: nothing to roll back"
say "ROLLBACK DOWNTIME begins: stopping Postgres on the pool"
sudo -n systemctl stop postgresql@${CLUSTER}
sudo -n -u postgres /usr/lib/postgresql/17/bin/pg_controldata "$PGDATA" | grep -q "shut down$" || die "not shut down cleanly"
sudo -n rsync -a --delete --whole-file --inplace --exclude=/pg_wal --exclude=/postmaster.pid \
  --exclude=/postmaster.opts "$PGDATA/" "$EXT4_COPY/"
sudo -n umount "$PGDATA"; sudo -n rmdir "$PGDATA"
sudo -n mv "$EXT4_COPY" "$PGDATA"
sudo -n mv "$PGWAL" "$PGDATA/pg_wal"
if [ "$REHEARSAL" != 1 ]; then
  sudo -n rm -f /etc/systemd/system/postgresql@${CLUSTER}.service.d/zz-plx-zfs.conf
  echo "$STAGE" | sudo -n tee "$MOUNTPOINT_FILE" >/dev/null
  sudo -n systemctl daemon-reload
fi
sudo -n systemctl start postgresql@${CLUSTER}
for i in $(seq 1 60); do pq -Atc "select 1" >/dev/null 2>&1 && break; sleep 2; done
pq -Atc "select 1" >/dev/null || die "Postgres does not answer on ext4"
say "ROLLBACK done: Postgres on ext4 at $PGDATA; standby $(standby_behind_mb) MB behind"
