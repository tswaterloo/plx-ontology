# Shared settings and checks of the Postgres-on-ZFS move.
# Sourced by the step scripts; run them as the deploy user (sudo for the privileged parts).
set -euo pipefail
POOL=plx
# The cluster and its paths (a rehearsal on a throwaway cluster sets these; the defaults are the
# served database's). REHEARSAL=1 leaves the boot wiring (plx-zfs-pool, the drop-in) alone.
CLUSTER=${PLX_ZFS_CLUSTER:-17-main}
PGPORT_ARG=${PLX_ZFS_PGPORT:+-p $PLX_ZFS_PGPORT}
DB=${PLX_ZFS_DB:-plx}
DS=${PLX_ZFS_DS:-$POOL/pg}                 # the data directory's dataset (recordsize 16K, zstd)
PGDATA=${PLX_ZFS_PGDATA:-/data/pg/17/main} # Postgres's data_directory (never changes)
PGWAL=${PLX_ZFS_PGWAL:-/data/pg/17/pg_wal} # WAL stays on /data's ext4 (moved here at the cutover)
EXT4_COPY=${PGDATA}.ext4                   # the ext4 data directory kept as the rollback
STAGE=${PLX_ZFS_STAGE:-/mnt/plx-pg}        # where the dataset is mounted before the cutover
REHEARSAL=${REHEARSAL:-0}
pq() { psql -X $PGPORT_ARG -d "$DB" "$@"; }
IMG2=/data2/zfs/plx.img                    # the temporary file vdev on /data2
IMG1=/data/zfs/plx.img                     # the file vdev on /data (step 6)
IMG_SIZE=450G
MOUNTPOINT_FILE=/etc/plx/zfs/pg-mountpoint # read by plx-zfs-pool.service at boot
ZPOOL=/usr/local/sbin/zpool; ZFS=/usr/local/sbin/zfs
LOG=/data/scratch/zfs-move.log
GiB=$((1024*1024*1024))

say() { echo "$(TZ=America/New_York date '+%m-%d %H:%M:%S ET') $*" | tee -a "$LOG"; }
die() { say "STOP: $*"; exit 1; }
avail_gib() { echo $(( $(df -B1 --output=avail "$1" | tail -1) / GiB )); }
need_free() {   # need_free <path> <GiB> <why>
  local have; have=$(avail_gib "$1")
  [ "$have" -ge "$2" ] || die "free space on $1 is ${have} GiB, need >= $2 GiB ($3)"
  say "free space on $1: ${have} GiB (>= $2: $3)"
}
loop_of() { losetup -j "$1" -O NAME --noheadings 2>/dev/null | head -1; }
pool_ok() {
  local h; h=$(sudo -n $ZPOOL list -H -o health $POOL 2>/dev/null || true)
  [ "$h" = ONLINE ] || die "pool $POOL health is '${h:-absent}'"
  local e; e=$(sudo -n $ZPOOL status -x $POOL)
  case "$e" in *"is healthy"*) ;; *) die "zpool status: $e";; esac
}
tools_ok() {
  [ -x $ZPOOL ] || die "$ZPOOL missing (deploy/ops/zfs/build_userland.sh)"
  local u k; u=$(sudo -n $ZFS version | head -1); k=$(cat /sys/module/zfs/version 2>/dev/null || true)
  case "$u" in zfs-2.4.1*) ;; *) die "userland is '$u', want zfs-2.4.1";; esac
  case "$k" in 2.4.1*) ;; *) die "kernel module is '$k', want 2.4.1";; esac
}
heavy_db_jobs() {   # prints any long maintenance / DDL running now
  pq -Atc "SELECT pid, application_name, left(query, 80) FROM pg_stat_activity
    WHERE state = 'active' AND pid <> pg_backend_pid() AND now() - query_start > interval '5 min'
      AND backend_type = 'client backend'
      AND (query ILIKE 'vacuum%' OR query ILIKE 'create index%' OR query ILIKE 'reindex%'
           OR query ILIKE 'cluster%' OR query ILIKE 'alter table%' OR query ILIKE '%repack%')"
}
standby_behind_mb() {   # how far the s7d3d standby's replay is behind this primary, in MB (-1 unknown)
  local p s
  [ "$REHEARSAL" = 1 ] && { echo 0; return; }
  p=$(psql -X -d plx -Atc "select pg_current_wal_lsn()" 2>/dev/null) || { echo -1; return; }
  s=$(timeout 60 ssh -F /data/plx-state/ts-petra/ssh_config s7d3d \
    "psql -X -h ~/plx-ai/standby-run -U plx_eval -d plx -Atc \"select pg_last_wal_replay_lsn()\"" 2>/dev/null) || { echo -1; return; }
  [ -n "$s" ] || { echo -1; return; }
  psql -X -d plx -Atc "select greatest(0, (pg_wal_lsn_diff('$p', '$s') / 1048576)::bigint)" 2>/dev/null || echo -1
}

copy_tree() {   # copy_tree <src> <dst> <bwlimit KiB/s, 0 none> <workers> <ionice args...>
  local src=$1 dst=$2 bw=$3 n=$4; shift 4
  local lists p c rc=0; lists=$(mktemp -d)
  # the big relation files in <workers> lists balanced by size, one rsync each (NVMe serves
  # parallel reads far better than one stream); then one pass over the whole tree (the rest,
  # and --delete) that skips what the workers copied
  sudo -n find "$src/base" -type f -size +64M -printf '%s %P\n' | sort -rn \
    | awk -v n="$n" -v d="$lists" '{print "base/" $2 > (d "/list" (NR % n))}'
  local pids=()
  for f in "$lists"/list*; do
    [ -f "$f" ] || continue
    sudo -n "$@" rsync -a --whole-file --inplace --bwlimit="$bw" --files-from="$f" "$src/" "$dst/" & pids+=($!)
  done
  for p in "${pids[@]}"; do wait "$p" || { c=$?; [ $c = 24 ] || [ $c = 23 ] || { rm -rf "$lists"; die "worker rsync exit $c"; }; }; done
  rm -rf "$lists"
  sudo -n "$@" rsync -a --delete --whole-file --inplace --bwlimit="$bw" \
    --exclude=/postmaster.pid --exclude=/postmaster.opts --exclude=/pg_wal/ \
    "$src/" "$dst/" || rc=$?
  # 24: files vanished while copying (a dropped table, a temp file): expected on a live cluster
  [ "$rc" = 0 ] || [ "$rc" = 24 ] || die "rsync exit $rc"
}

# The alarms' maintenance window (operating/ops_alarms_pauses.py, marker maintenance.json): set
# before any timer or unit stops, removed once they run again, so the stopped timers and units
# show as paused for maintenance, not as open problems; past its end it pages (never silent).
# Its keys: the default quiesce set plus the timer checks (timer_not_scheduled/skipped).
MAINT_KEYS=("unit:*" "proactive_*" "search_follow_*" "truth_*" "delta_apply_cost"
            "autopilot_reply_latency" "timer_not_scheduled:*" "timer_skipped:*")
maintenance() {   # maintenance <hours> [why]: 0 ends the window
  local args=() k
  for k in "${MAINT_KEYS[@]}"; do args+=(--key "$k"); done
  (cd "$(readlink -f /data/plx-releases/current)" && /data/venv/bin/python3 -m operating.ops_alarms \
    maintenance --state-dir /data/plx-state --hours "$1" --why "${2:-}" "${args[@]}") \
    >/dev/null || die "the maintenance marker could not be written (nothing is stopped without it)"
  if [ -n "${2:-}" ]; then say "maintenance window set for $1 h: $2"; else say "maintenance window ended"; fi
}

# A pool on one file vdev grown online by <GiB> (no stop). The file is extended preallocated,
# then trimmed back to holes (autotrim is on): since 12-19 the pools' files are sparse and a pool
# shares one budget with the file system under it (ops_alarms_slow.shared_free), so the added
# size costs nothing until used; it only moves the pool's own 20% line out of the way. The
# alarms' maintenance window covers the minute the loop device is resized.
grow_pool() {   # grow_pool <pool> <image file> <GiB>
  local pool=$1 img=$2 by=$3 L cur mnt h
  h=$(sudo -n $ZPOOL list -H -o health "$pool" 2>/dev/null || true)
  [ "$h" = ONLINE ] || die "pool $pool health is '${h:-absent}'"
  [ "$(sudo -n $ZPOOL get -H -o value autotrim "$pool")" = on ] || die "pool $pool has autotrim off: its file is not sparse"
  L=$(loop_of "$img"); [ -n "$L" ] || die "no loop device on $img"
  mnt=$(df --output=target "$img" | tail -1)
  need_free "$mnt" $(( by + 60 )) "the ${by} GiB preallocated before the trim plus a margin"
  maintenance 1 "grow of pool $pool by ${by} GiB (loop device resized online; nothing stopped)"
  cur=$(stat -c %s "$img")
  local left="the maintenance window stays set (1 h)"
  sudo -n fallocate -o "$cur" -l "${by}G" "$img" \
    || die "fallocate of $img failed at size $cur; $left"
  left="$img is extended by ${by} GiB, preallocated, and $left"
  sudo -n losetup -c "$L" || die "losetup -c $L failed: $left"
  sudo -n $ZPOOL online -e "$pool" "$L" || die "zpool online -e $pool $L failed: $left"
  sudo -n $ZPOOL trim "$pool" || die "zpool trim $pool failed: $left"
  sudo -n $ZPOOL wait -t trim "$pool" || die "zpool wait -t trim $pool failed: $left"
  h=$(sudo -n $ZPOOL list -H -o health "$pool"); [ "$h" = ONLINE ] || die "pool $pool health is '$h' after the grow; $left"
  sudo -n $ZPOOL status -x "$pool" | grep -q "is healthy" \
    || die "pool $pool reports errors after the grow (zpool status -x $pool); $left"
  maintenance 0
  say "pool $pool grown by ${by} GiB: $(sudo -n $ZPOOL list -H -o size,alloc,free,cap "$pool"); $mnt free $(avail_gib "$mnt") GiB"
}
