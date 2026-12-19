#!/bin/bash
# The cold pool plx2: a zstd ZFS pool on a preallocated file on /data2 (its own loop device; the
# Postgres pool plx and its loop device on /data are not touched) that holds the Portal/Sage
# source mirror (case-runtime: source-mirror.sqlite, 140 GB on 12-18, growing ~4 GB/day) at the
# same path. Measured 12-18 on 4 x 256 MB of the mirror: zstd-3 7.15x at 16K records (8.1x at
# 32K, 8.7x at 64K); 16K keeps the read-modify-write of SQLite's 4K pages small on the EBS volume.
# Runbook docs/runbooks/zfs-postgres.md.
#   08_cold_pool.sh pool        the pool and its dataset (no downtime)
#   08_cold_pool.sh cutover     DOWNTIME for the mirror's holders (~25-40 min): every plx timer
#                               stopped and its jobs finished, the copy, the swap, boot wiring,
#                               the API's warm switch (plx-release restart), timers back
#   08_cold_pool.sh verify      the copy's page count, schema and table ends against the ext4 copy
#   08_cold_pool.sh cleanup     the ext4 copy (*.ext4old) deleted (after verify and a day)
#   08_cold_pool.sh undo        before cleanup: back to the ext4 folder (DOWNTIME)
#   08_cold_pool.sh grow <GiB>  the file vdev grown online by <GiB> (no downtime)
# A failure of this pool never stops Postgres: it has its own boot unit (plx-zfs-cold.service),
# and the ext4 folder under the mount is immutable, so nothing can start an empty mirror there.
source "$(dirname "$0")/common.sh"
POOL2=plx2
IMG_COLD=/data2/zfs/plx2.img
COLD_SIZE=${COLD_SIZE:-300G}
DIR=/data2/plx-offload/case-runtime          # the mirror's folder (the path does not change)
BIND=/data/plx-state/case-runtime             # its bind under the state dir (fstab until the cutover)
DS2=$POOL2/case-runtime
STAGE2=/mnt/plx2-case-runtime
MIRROR=source-mirror.sqlite
CONF=/etc/plx/zfs
WAIT_MIN=${WAIT_MIN:-40}
HOLD_H=${HOLD_H:-24}   # the ext4 copy is kept at least this long after a passed verify
cmd=${1:?pool|cutover|verify|cleanup|undo|grow}

pool2_ok() {
  local h; h=$(sudo -n $ZPOOL list -H -o health $POOL2 2>/dev/null || true)
  [ "$h" = ONLINE ] || die "pool $POOL2 health is '${h:-absent}'"
}
# the numbers a copy must keep: pages, schema, each table's last rowid (one b-tree descent each)
fingerprint() {   # fingerprint <sqlite file>
  local f=$1 t
  sqlite3 -readonly "$f" "pragma page_count; select count(*) from sqlite_master;"
  for t in $(sqlite3 -readonly "$f" "select name from sqlite_master where type='table' and sql not like '%WITHOUT ROWID%' and name not like 'sqlite_%' order by name"); do
    echo "$t $(sqlite3 -readonly "$f" "select max(rowid) from \"$t\"")"
  done
}
holders() {   # the processes holding a file of the mirror's folder, other than the API's own
  # (plx-api and its warm standby read it, their tool hosts too; the warm switch restarts them)
  local p a u busy=""
  for p in $(sudo -n lsof +D "$1" -x -t 2>/dev/null | sort -u); do
    a=$(ps -o args= -p "$p" 2>/dev/null || true); u=$(ps -o unit= -p "$p" 2>/dev/null || true)
    case "$u" in plx-api.service|plx-api@*.service) continue ;; esac
    case "$a" in du\ *|"") ;; *) busy="$busy $p:$(echo "$a" | cut -c1-70)";; esac
  done
  echo "$busy"
}
# plx-ingest holds the mirror all the time: drained like plx-release's restart_ingest_drained
# (SIGTERM to its main process only; the host ends each capture at a safe point within its
# drain bound and exits 0; Restart=on-failure leaves it stopped), never killed mid-capture
drain_ingest() {
  systemctl is-active -q plx-ingest || return 0
  local bound t0
  bound=$(python3 -I -c 'import json,sys
try:
    v = json.load(open(sys.argv[1])).get("drain_seconds")
    print(int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 60)
except (OSError, ValueError):
    print(60)' /data/plx-state/host/serve-health.json 2>/dev/null || echo 60)
  t0=$(date +%s)
  sudo -n systemctl kill --kill-whom=main -s TERM plx-ingest
  until ! systemctl is-active -q plx-ingest || [ $(( $(date +%s) - t0 )) -gt $(( bound + 90 )) ]; do sleep 1; done
  systemctl is-active -q plx-ingest && sudo -n systemctl stop plx-ingest
  say "plx-ingest drained in $(( $(date +%s) - t0 )) s (bound $bound s)"
}
restart_api() {
  (cd "$(readlink -f /data/plx-releases/current)" && PLX_RELEASE_NO_ROLLBACK=1 ./deploy/release/plx-release restart) 2>&1 | tail -3 | tee -a "$LOG"
}

case $cmd in
pool)
  tools_ok
  sudo -n $ZPOOL list -H $POOL2 >/dev/null 2>&1 && { say "pool $POOL2 exists"; exit 0; }
  need_free /data2 $(( ${COLD_SIZE%G} + 150 )) "the ${COLD_SIZE} vdev file, the mirror's ext4 copy until cleanup and /data2's own growth"
  sudo -n mkdir -p "$(dirname "$IMG_COLD")"
  # preallocated, never sparse: a sparse file vdev on a filesystem that fills suspends the pool
  sudo -n fallocate -l "$COLD_SIZE" "$IMG_COLD"
  L=$(sudo -n losetup --direct-io=on --sector-size 4096 --show -f "$IMG_COLD")
  echo "$IMG_COLD" | sudo -n tee $CONF/cold-vdev-files >/dev/null
  sudo -n $ZPOOL create -o ashift=12 -O compression=zstd -O atime=off -O xattr=sa \
    -O canmount=off -O mountpoint=none $POOL2 "$L"
  # primarycache=all: /data2 runs at its IOPS cap (3,260 r/s, 98% util on 12-18) and ZFS does
  # not use the page cache, so the mirror's hot b-tree pages must stay in the ARC (compressed:
  # ~7x denser); its ~45 MB/s of reads add ~6 MB/s of compressed ARC inflow beside Postgres's
  # ~100 MB/s, so the Postgres pool's ARC share barely moves
  sudo -n $ZPOOL set autotrim=on $POOL2
  sudo -n $ZFS create -o recordsize=16K -o primarycache=all -o logbias=throughput \
    -o mountpoint=legacy $DS2
  pool2_ok
  say "pool $POOL2 on $L ($IMG_COLD): $(sudo -n $ZPOOL list -H -o size,alloc,free,health $POOL2)" ;;
cutover)
  tools_ok; pool2_ok
  [ -e "$DIR.ext4old" ] && die "$DIR.ext4old exists (an earlier cutover not cleaned up)"
  findmnt -n -o FSTYPE "$DIR" | grep -q zfs && die "$DIR is already on $POOL2"
  findmnt -n -o SOURCE "$BIND" | grep -q "/plx-offload/case-runtime" || die "$BIND is not the bind of $DIR"
  [ -z "$(heavy_db_jobs)" ] || say "note: a long maintenance statement runs (it does not read the mirror)"
  size=$(stat -c %s "$DIR/$MIRROR")
  need_free /data2 $(( 20 + size / GiB / 5 )) "the compressed copy inside the pool file is already allocated; margin for the WAL checkpoint"
  avail=$(sudo -n $ZFS list -Hp -o available $DS2)
  [ "$avail" -gt $(( size / 4 )) ] || die "$DS2 has $((avail / GiB)) GiB, the mirror is $((size / GiB)) GiB (needs a quarter at 7x)"
  SWAPPED=0; DONE=0
  trap 'if [ "$SWAPPED" = 0 ]; then xargs -a $CONF/cold-move-timers -r sudo -n systemctl start; [ -f $CONF/cold-move-ingest ] && sudo -n systemctl start plx-ingest; sudo -n rm -f $CONF/cold-move-ingest; sudo -n rm -f $CONF/cold-move-timers; mountpoint -q $STAGE2 && sudo -n umount $STAGE2; say "cutover stopped before the swap: timers started again"; maintenance 0; elif [ "$DONE" = 0 ]; then say "STOP: the cutover failed after the swap: timers and plx-ingest started again; check $DIR and $BIND by hand (08 undo before cleanup)"; xargs -a $CONF/cold-move-timers -r sudo -n systemctl start; [ -f $CONF/cold-move-ingest ] && sudo -n systemctl start plx-ingest; sudo -n rm -f $CONF/cold-move-ingest $CONF/cold-move-timers; maintenance 0; fi' EXIT
  maintenance $(( WAIT_MIN / 60 + 2 )) "cold pool move of the source mirror (08_cold_pool.sh cutover): plx timers stopped, plx-ingest drained"
  say "DOWNTIME begins (mirror holders): timers stopped, their jobs finish"
  [ -s $CONF/cold-move-timers ] || systemctl list-units --type=timer --state=active --no-legend --plain 'plx-*' | awk '{print $1}' | sudo -n tee $CONF/cold-move-timers >/dev/null
  xargs -a $CONF/cold-move-timers -r sudo -n systemctl stop
  systemctl is-active -q plx-ingest && sudo -n touch $CONF/cold-move-ingest
  drain_ingest
  busy=""
  for i in $(seq 1 $(( WAIT_MIN * 12 ))); do
    busy=$(holders "$DIR")
    [ -z "$busy" ] && break; [ $((i % 12)) = 1 ] && say "waiting for holders:$busy"; sleep 5
  done
  [ -z "$busy" ] || die "still held after $WAIT_MIN min:$busy"
  # the API only reads: it keeps the ext4 file open until its warm switch below
  sqlite3 "$DIR/$MIRROR" "pragma wal_checkpoint(TRUNCATE);" >/dev/null || die "WAL checkpoint failed"
  fingerprint "$DIR/$MIRROR" | sudo -n tee $CONF/cold-fingerprint.ext4 >/dev/null
  sudo -n mkdir -p $STAGE2; mountpoint -q $STAGE2 || sudo -n mount -t zfs $DS2 $STAGE2
  sudo -n touch $CONF/cold-copy-started
  say "copy of $DIR ($((size / GiB)) GiB) into $DS2"
  sudo -n rsync -aHx --delete --whole-file --modify-window=-1 "$DIR/" "$STAGE2/" || die "rsync exit $?"
  fingerprint "$STAGE2/$MIRROR" | sudo -n tee $CONF/cold-fingerprint.zfs >/dev/null
  cmp -s $CONF/cold-fingerprint.ext4 $CONF/cold-fingerprint.zfs || die "the copy's pages/rowids differ from the ext4 file"
  say "copy done and matched: $(sudo -n $ZFS list -H -o logicalused,used,compressratio $DS2)"
  SWAPPED=1   # from here the trap no longer restarts: the steps below finish or undo applies
  own=$(stat -c '%u:%g' "$DIR"); mode=$(stat -c '%a' "$DIR")
  sudo -n umount -l "$BIND"   # lazy: the API holds the mirror through it until its warm switch
  sudo -n umount $STAGE2
  sudo -n mv "$DIR" "$DIR.ext4old"; sudo -n mkdir "$DIR"; sudo -n chattr +i "$DIR"
  sudo -n mount -t zfs $DS2 "$DIR"; sudo -n chown "$own" "$DIR"; sudo -n chmod "$mode" "$DIR"
  sudo -n mount --bind "$DIR" "$BIND"
  # boot: plx-zfs-cold mounts the dataset, then the bind (out of fstab: it must come after it)
  grep -q "^$DS2 " $CONF/cold-mounts 2>/dev/null || echo "$DS2 $DIR" | sudo -n tee -a $CONF/cold-mounts >/dev/null
  grep -q "^$DIR " $CONF/cold-binds 2>/dev/null || echo "$DIR $BIND" | sudo -n tee -a $CONF/cold-binds >/dev/null
  sudo -n cp /etc/fstab /etc/fstab.pre-zfs-cold
  sudo -n sed -i "\#^$DIR #d" /etc/fstab
  sudo -n install -m 0755 "$(dirname "$0")/plx-zfs-cold.sh" /usr/local/lib/plx-zfs/plx-zfs-cold.sh
  sudo -n install -m 0644 "$(dirname "$0")/../../systemd/plx-zfs-cold.service" /etc/systemd/system/plx-zfs-cold.service
  sudo -n systemctl daemon-reload; sudo -n systemctl enable plx-zfs-cold.service
  sudo -n systemctl start plx-zfs-cold.service || say "WARNING plx-zfs-cold.service did not start (the mounts are made; see its journal)"
  [ -f $CONF/cold-move-ingest ] && sudo -n systemctl start plx-ingest; sudo -n rm -f $CONF/cold-move-ingest
  restart_api
  xargs -a $CONF/cold-move-timers -r sudo -n systemctl start
  stale=$(sudo -n lsof -nP 2>/dev/null | awk -v d="$DIR.ext4old/" 'index($NF, d) == 1 {print $1"("$2")"}' | sort -u | tr '\n' ' ')
  [ -z "$stale" ] || say "WARNING still holding the ext4 copy: $stale (restart those)"
  # the API was let hold the folder (it reads): a file it wrote after the copy began is said
  late=$(sudo -n find "$DIR.ext4old" -type f -newer $CONF/cold-copy-started ! -name '*-shm' | tr '\n' ' ')
  [ -z "$late" ] || say "WARNING written on ext4 after the copy began (copy by hand): $late"
  sudo -n rm -f $CONF/cold-move-timers
  maintenance 0; DONE=1
  say "DOWNTIME ends: $DIR on $(findmnt -n -o SOURCE "$DIR"), $BIND on $(findmnt -n -o SOURCE "$BIND")" ;;
verify)
  findmnt -n -o FSTYPE "$DIR" | grep -q zfs || die "$DIR is not on $POOL2"
  [ "$(findmnt -n -o SOURCE "$BIND")" = "$(findmnt -n -o SOURCE "$DIR")" ] || die "$BIND does not show $DS2"
  sqlite3 -readonly "$DIR/$MIRROR" "pragma quick_check(1);" | grep -qx ok || die "quick_check failed"
  date +%s | sudo -n tee $CONF/cold-verified-at >/dev/null
  say "verify: $DIR on $DS2 ($(sudo -n $ZFS list -H -o logicalused,used,compressratio $DS2)); quick_check ok" ;;
cleanup)
  [ -d "$DIR.ext4old" ] || { say "no ext4 copy left"; exit 0; }
  stale=$(sudo -n lsof -nP 2>/dev/null | awk -v d="$DIR.ext4old/" 'index($NF, d) == 1' | head -3)
  [ -z "$stale" ] || die "something still holds the ext4 copy: $stale"
  findmnt -n -o FSTYPE "$DIR" | grep -q zfs || die "$DIR is not on $POOL2"
  v=$(cat $CONF/cold-verified-at 2>/dev/null || echo 0)
  [ "$v" -gt 0 ] || die "no passed verify recorded ($CONF/cold-verified-at): run 08_cold_pool.sh verify"
  c=$(stat -c %Y $CONF/cold-copy-started 2>/dev/null || echo 0)
  [ $(( $(date +%s) - c )) -ge $(( HOLD_H * 3600 )) ] || die "the ext4 copy is kept ${HOLD_H} h after the copy (made $(date -d @$c))"
  sudo -n rm -rf "$DIR.ext4old" && say "deleted $DIR.ext4old; /data2 free $(avail_gib /data2) GiB" ;;
undo)
  [ -d "$DIR.ext4old" ] || die "$DIR.ext4old gone: undo is a copy back from $DS2 by hand"
  maintenance $(( WAIT_MIN / 60 + 2 )) "cold pool undo of the source mirror (08_cold_pool.sh undo): plx timers stopped, plx-ingest drained"
  say "UNDO DOWNTIME: timers stopped"
  systemctl list-units --type=timer --state=active --no-legend --plain 'plx-*' | awk '{print $1}' | sudo -n tee $CONF/cold-move-timers >/dev/null
  xargs -a $CONF/cold-move-timers -r sudo -n systemctl stop
  systemctl is-active -q plx-ingest && sudo -n touch $CONF/cold-move-ingest
  drain_ingest
  for i in $(seq 1 $(( WAIT_MIN * 12 ))); do busy=$(holders "$DIR"); [ -z "$busy" ] && break; sleep 5; done
  [ -z "$busy" ] || die "still held:$busy (timers stay stopped: $CONF/cold-move-timers; plx-ingest: $CONF/cold-move-ingest)"
  sudo -n rsync -aHx --delete --whole-file "$DIR/" "$DIR.ext4old/"
  sudo -n umount -l "$BIND"; sudo -n umount -l "$DIR"; sudo -n chattr -i "$DIR"; sudo -n rmdir "$DIR"
  sudo -n mv "$DIR.ext4old" "$DIR"
  sudo -n cp /etc/fstab.pre-zfs-cold /etc/fstab; sudo -n sed -i "\#^$DS2 #d" $CONF/cold-mounts; sudo -n sed -i "\#^$DIR #d" $CONF/cold-binds
  sudo -n systemctl daemon-reload; sudo -n mount "$BIND"
  [ -f $CONF/cold-move-ingest ] && sudo -n systemctl start plx-ingest; sudo -n rm -f $CONF/cold-move-ingest
  restart_api
  xargs -a $CONF/cold-move-timers -r sudo -n systemctl start; sudo -n rm -f $CONF/cold-move-timers
  maintenance 0
  say "undone: the mirror is back on /data2's ext4 ($(findmnt -n -o SOURCE "$BIND"))" ;;
grow)
  # one definition: common.sh grow_pool (also the Postgres pool's, grow_pool.sh)
  grow_pool $POOL2 "$IMG_COLD" "${2:?grow <GiB>}" ;;
*) die "unknown step '$cmd' (pool|cutover|verify|cleanup|undo|grow)" ;;
esac
