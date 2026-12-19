#!/bin/bash
# The Postgres tablespace plx_data2 (raw_store: the source systems' rows and the absence scans'
# tables, 42 GB on 12-18, growing ~1-2 GB/day) moved from /data2's ext4 into the cold pool plx2
# at the same path, so pg_tablespace, the standby (its own copy of the directory) and the
# backups see no change. Measured 12-18: zstd-3 4.8x at 16K on two of its largest files.
#   09_tablespace_into_cold.sh pre       dataset plx2/pg-data2 + online pre-copy (no downtime)
#   09_tablespace_into_cold.sh cutover   DOWNTIME (~5-10 min: Postgres stopped, so the API and
#                                        every job wait): clean stop, final offline pass, file
#                                        lists compared, swap, start, a read of every raw_store
#                                        relation's first page
#   09_tablespace_into_cold.sh cleanup   the ext4 copy deleted (after a day)
#   09_tablespace_into_cold.sh undo      before cleanup: Postgres stopped, the pool's files copied
#                                        back over the ext4 copy, the ext4 directory back, start
# Needs 08_cold_pool.sh pool (the pool) and plx-zfs-cold.service (it mounts the dataset at boot,
# and Postgres is ordered after it by postgresql-after-cold.conf).
source "$(dirname "$0")/common.sh"
POOL2=plx2
TS_DIR=/data2/pgtmp/plx_data2       # pg_tablespace_location('plx_data2')
DS3=$POOL2/pg-data2
STAGE3=/mnt/plx2-pg-data2
CONF=/etc/plx/zfs
TS_OLD=$TS_DIR.ext4old
HOLD_H=${HOLD_H:-24}   # the ext4 copy is kept at least this long after a good cutover
cmd=${1:?pre|cutover|cleanup|undo}

pool2_ok() {
  local h; h=$(sudo -n $ZPOOL list -H -o health $POOL2 2>/dev/null || true)
  [ "$h" = ONLINE ] || die "pool $POOL2 health is '${h:-absent}'"
}
# one rsync of the tablespace tree (common.sh's copy_tree splits a data directory's base/)
ts_copy() {   # ts_copy <src> <dst> <bwlimit KiB/s, 0 none> <ionice/nice args...>
  local src=$1 dst=$2 bw=$3 rc=0; shift 3
  # pgsql_tmp: the temporary files of running queries (Postgres empties it at start)
  # --modify-window=-1: times compared to the nanosecond (a same-second rewrite is never skipped)
  sudo -n "$@" rsync -a --delete --whole-file --inplace --modify-window=-1 --bwlimit="$bw" --exclude=pgsql_tmp/ \
    "$src/" "$dst/" || rc=$?
  [ "$rc" = 0 ] || [ "$rc" = 24 ] || die "rsync $src exit $rc"
}
filelist() { sudo -n find "$1" -path '*/pgsql_tmp' -prune -o -type f -printf '%P %s\n' | sort; }
start_pg() {
  sudo -n systemctl start postgresql@${CLUSTER}
  for i in $(seq 1 60); do pq -Atc "select 1" >/dev/null 2>&1 && return 0; sleep 2; done
  return 1
}
# every relation of the tablespace read once (its first block): a missing or unreadable file fails
read_all() {
  pq -q -v ON_ERROR_STOP=1 -Atc "
    DO \$\$ DECLARE r record; n bigint := 0; BEGIN
      FOR r IN SELECT c.oid::regclass AS rel FROM pg_class c JOIN pg_tablespace t ON t.oid = c.reltablespace
               WHERE t.spcname = 'plx_data2' AND c.relkind IN ('r','m') AND c.relpersistence = 'p' LOOP
        EXECUTE format('SELECT 1 FROM %s LIMIT 1', r.rel); n := n + 1;
      END LOOP;
      RAISE NOTICE 'read % relations', n;
    END \$\$;" 2>&1 | tail -1
}
loc=$(pq -Atc "select pg_tablespace_location(oid) from pg_tablespace where spcname = 'plx_data2'")
[ "$loc" = "$TS_DIR" ] || die "plx_data2 is at '$loc', not $TS_DIR"

case $cmd in
pre)
  tools_ok; pool2_ok
  sudo -n $ZFS list -H $DS3 >/dev/null 2>&1 || sudo -n $ZFS create -o recordsize=16K \
    -o primarycache=all -o logbias=throughput -o mountpoint=legacy $DS3
  sudo -n mkdir -p $STAGE3; mountpoint -q $STAGE3 || sudo -n mount -t zfs $DS3 $STAGE3
  sudo -n chown postgres:postgres $STAGE3; sudo -n chmod 0700 $STAGE3
  ts_copy "$TS_DIR" "$STAGE3" "${BWLIMIT:-30000}" ionice -c2 -n7
  say "pre-copy of $TS_DIR: $(sudo -n $ZFS list -H -o logicalused,used,compressratio $DS3)" ;;
cutover)
  tools_ok; pool2_ok
  mountpoint -q $STAGE3 || die "$STAGE3 not pre-copied (pre)"
  sudo -n test -e "$TS_OLD" && die "$TS_OLD exists"
  findmnt -n -o FSTYPE "$TS_DIR" 2>/dev/null | grep -q zfs && die "$TS_DIR is already on $POOL2"
  sudo -n test -f /etc/systemd/system/plx-zfs-cold.service || die "plx-zfs-cold.service not installed (08_cold_pool.sh cutover)"
  lag=$(standby_behind_mb); say "standby replay ${lag} MB behind"
  [ "$lag" -ge 0 ] && [ "$lag" -lt 4096 ] || die "standby ${lag} MB behind (want < 4096): the fallback must be current"
  j=$(heavy_db_jobs); [ -z "$j" ] || die "a heavy database job is running: $j"
  STARTED=0; SWAPPED=0
  undo_swap() {
    say "restoring the ext4 tablespace directory"
    sudo -n systemctl stop postgresql@${CLUSTER} || true
    if [ "$SWAPPED" = 1 ]; then
      mountpoint -q "$TS_DIR" && sudo -n umount "$TS_DIR"
      sudo -n chattr -i "$TS_DIR"; sudo -n rmdir "$TS_DIR"; sudo -n mv "$TS_OLD" "$TS_DIR"
      sudo -n sed -i "\#^$DS3 #d" $CONF/cold-mounts
    fi
    if start_pg; then say "Postgres started on the ext4 tablespace (cutover abandoned)"; maintenance 0; else say "STOP: Postgres does not start: act now (the maintenance window stays and pages at its end)"; fi
  }
  maintenance 1 "raw_store tablespace into the cold pool (09_tablespace_into_cold.sh cutover): Postgres stopped"
  # Automatic undo only while Postgres has not run on the pool: once it has started there, clients
  # may have written to the moved tablespace, and putting the old ext4 files back would lose
  # those writes and leave indexes not matching their tables. Past that point a failure stops
  # loudly (STOP in the log, the maintenance window stays and pages at its end); 09 undo copies
  # the pool's files back first.
  trap 'rc=$?; if [ $rc -ne 0 ] && [ "$STARTED" = 0 ]; then undo_swap; fi' EXIT
  say "DOWNTIME begins: stopping Postgres"
  lsn=$(pq -Atc "CHECKPOINT; SELECT pg_current_wal_lsn()" | tail -1)
  sudo -n systemctl stop postgresql@${CLUSTER}
  sudo -n -u postgres /usr/lib/postgresql/17/bin/pg_controldata "$PGDATA" | grep -q "shut down$" \
    || die "Postgres did not shut down cleanly"
  say "stopped cleanly; last LSN before stop ${lsn}"
  ts_copy "$TS_DIR" "$STAGE3" 0 nice -n0
  sudo -n $ZPOOL sync $POOL2
  diff <(filelist "$TS_DIR") <(filelist "$STAGE3") > /tmp/plx-zfs-ts-diff.txt \
    || die "file lists differ after the final pass (/tmp/plx-zfs-ts-diff.txt)"
  say "final pass done, file lists and sizes match: $(sudo -n $ZFS list -H -o logicalused,used,compressratio $DS3)"
  sudo -n umount $STAGE3
  sudo -n mv "$TS_DIR" "$TS_OLD"; SWAPPED=1
  sudo -n mkdir "$TS_DIR"; sudo -n chattr +i "$TS_DIR"
  sudo -n mount -t zfs $DS3 "$TS_DIR"; sudo -n chown postgres:postgres "$TS_DIR"; sudo -n chmod 0700 "$TS_DIR"
  grep -q "^$DS3 " $CONF/cold-mounts 2>/dev/null || echo "$DS3 $TS_DIR" | sudo -n tee -a $CONF/cold-mounts >/dev/null
  sudo -n mkdir -p /etc/systemd/system/postgresql@${CLUSTER}.service.d
  sudo -n install -m 0644 "$(dirname "$0")/postgresql-after-cold.conf" \
    /etc/systemd/system/postgresql@${CLUSTER}.service.d/zz-plx-zfs-cold.conf
  sudo -n systemctl daemon-reload
  sudo -n systemctl start postgresql@${CLUSTER} || die "Postgres did not start with the tablespace on $POOL2"
  STARTED=1   # from here never an automatic undo (see the trap)
  start_pg || die "Postgres runs on $POOL2 but does not answer: no automatic undo (clients may have written); act now"
  r=$(read_all) || die "a raw_store relation is unreadable on $POOL2: $r; no automatic undo (clients may have written); act now"
  date +%s | sudo -n tee $CONF/ts-verified-at >/dev/null
  say "Postgres runs with plx_data2 on $DS3 ($r); WAL $(pq -Atc 'select pg_current_wal_lsn()')"
  sleep 30
  lag=$(standby_behind_mb); say "standby replay ${lag} MB behind after the start"
  maintenance 0
  say "DOWNTIME ends. Undo before cleanup: 09_tablespace_into_cold.sh undo" ;;
cleanup)
  sudo -n test -d "$TS_OLD" || { say "no ext4 copy left"; exit 0; }
  findmnt -n -o FSTYPE "$TS_DIR" | grep -q zfs || die "$TS_DIR is not on $POOL2"
  v=$(cat $CONF/ts-verified-at 2>/dev/null || echo 0)
  [ "$v" -gt 0 ] || die "no passed cutover check recorded ($CONF/ts-verified-at)"
  [ $(( $(date +%s) - v )) -ge $(( HOLD_H * 3600 )) ] || die "the ext4 copy is kept ${HOLD_H} h after the cutover (checked $(date -d @$v))"
  sudo -n rm -rf "$TS_OLD" && say "deleted $TS_OLD; /data2 free $(avail_gib /data2) GiB" ;;
undo)
  sudo -n test -d "$TS_OLD" || die "$TS_OLD gone: undo is a copy back by hand"
  maintenance 1 "raw_store tablespace back to /data2 ext4 (09_tablespace_into_cold.sh undo): Postgres stopped"
  say "UNDO DOWNTIME: stopping Postgres"
  sudo -n systemctl stop postgresql@${CLUSTER}
  sudo -n -u postgres /usr/lib/postgresql/17/bin/pg_controldata "$PGDATA" | grep -q "shut down$" \
    || die "Postgres did not shut down cleanly"
  ts_copy "$TS_DIR" "$TS_OLD" 0 nice -n0
  sudo -n umount "$TS_DIR"; sudo -n chattr -i "$TS_DIR"; sudo -n rmdir "$TS_DIR"; sudo -n mv "$TS_OLD" "$TS_DIR"
  sudo -n sed -i "\#^$DS3 #d" $CONF/cold-mounts
  sudo -n rm -f /etc/systemd/system/postgresql@${CLUSTER}.service.d/zz-plx-zfs-cold.conf
  sudo -n systemctl daemon-reload
  start_pg || die "Postgres does not start after the undo: act now"
  maintenance 0
  say "undone: plx_data2 back on /data2's ext4" ;;
*) die "unknown step '$cmd' (pre|cutover|cleanup|undo)" ;;
esac
