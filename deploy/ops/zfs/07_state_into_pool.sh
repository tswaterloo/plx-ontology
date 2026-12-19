#!/bin/bash
# The SQLite state stores on /data's ext4 moved into compressed datasets of the fast pool (plx),
# at the same paths: mail-capture, sharepoint-capture, attach-fetch, search-words, autopilot.
# Their blob folders stay where they are (bind mounts from /data2, re-mounted on top).
#   07_state_into_pool.sh pre       datasets + online pre-copy (no downtime)
#   07_state_into_pool.sh cutover   DOWNTIME (~10-20 min): every plx timer stopped and its jobs
#                                   finished, ingest/autopilot/search-words stopped, final copy,
#                                   swap, mounts, boot wiring, restart (plx-release), timers back
#   07_state_into_pool.sh cleanup   the ext4 copies (*.ext4old) deleted (after verifying)
#   07_state_into_pool.sh undo      before cleanup: back to the ext4 folders (DOWNTIME)
source "$(dirname "$0")/common.sh"
STORES=(mail-capture:16K sharepoint-capture:16K attach-fetch:16K autopilot:16K)
BINDS=("/data2/plx-offload/mail-capture-blobs /data/plx-state/mail-capture/blobs.nvme"
       "/data2/plx-offload/sharepoint-capture-blobs /data/plx-state/sharepoint-capture/blobs"
       "/data2/plx-offload/attach-fetch-blobs /data/plx-state/attach-fetch/blobs")
HOLD_UNITS=(plx-ingest.service plx-autopilot-fast-serve.service)
ST=/data/plx-state; PRE=/mnt/plx-state
cmd=${1:?pre|cutover|cleanup|undo}
copy() {   # copy <src> <dst>: this filesystem only (the nested blob mounts are not followed)
  sudo -n ionice -c2 -n4 rsync -aHx --delete --whole-file --inplace "$1/" "$2/" || { c=$?; [ $c = 24 ] || die "rsync $1 exit $c"; }
}
case $cmd in
pre)
  tools_ok; pool_ok
  [ -z "$(pgrep -f '^[^ ]*python[^ ]* .*-m operating[.]pg[.]chunk_bits' || true)" ] || die "the chunk_bits fill runs: one heavy job at a time"
  cap=$(sudo -n $ZPOOL list -H -o capacity $POOL | tr -d %); [ "$cap" -lt 60 ] || die "pool ${cap}% full"
  sudo -n $ZFS list -H $POOL/state >/dev/null 2>&1 || sudo -n $ZFS create -o canmount=off -o mountpoint=none $POOL/state
  for s in "${STORES[@]}"; do d=${s%%:*}; rs=${s##*:}
    sudo -n $ZFS list -H $POOL/state/$d >/dev/null 2>&1 || sudo -n $ZFS create -o recordsize=$rs -o mountpoint=legacy $POOL/state/$d
    sudo -n mkdir -p $PRE/$d; mountpoint -q $PRE/$d || sudo -n mount -t zfs $POOL/state/$d $PRE/$d
    copy $ST/$d $PRE/$d; say "pre-copy $d: $(sudo -n $ZFS list -H -o logicalused,used,compressratio $POOL/state/$d)"
  done ;;
cutover)
  tools_ok; pool_ok
  [ -z "$(pgrep -f '^[^ ]*python[^ ]* .*-m operating[.]pg[.]chunk_bits' || true)" ] || die "the chunk_bits fill runs: one heavy job at a time"
  for s in "${STORES[@]}"; do d=${s%%:*}; mountpoint -q $PRE/$d || die "$PRE/$d not pre-copied"; [ -e $ST/$d.ext4old ] && die "$ST/$d.ext4old exists"; done
  # an exit before the swap (a check, a signal, a failed copy) puts every timer and held unit back
  SWAPPED=0
  trap 'if [ "$SWAPPED" = 0 ]; then xargs -a /etc/plx/zfs/state-move-timers -r sudo -n systemctl start; for u in "${HOLD_UNITS[@]}"; do sudo -n systemctl start "$u"; done; sudo -n rm -f /etc/plx/zfs/state-move-timers; say "cutover stopped before the swap: timers and units started again"; fi' EXIT
  say "DOWNTIME begins: timers and holders stopped"
  # the timers stopped for the window (kept from an interrupted run: never overwritten by an empty list)
  [ -s /etc/plx/zfs/state-move-timers ] || systemctl list-units --type=timer --state=active --no-legend --plain 'plx-*' | awk '{print $1}' | sudo -n tee /etc/plx/zfs/state-move-timers >/dev/null
  xargs -a /etc/plx/zfs/state-move-timers -r sudo -n systemctl stop
  for u in "${HOLD_UNITS[@]}"; do sudo -n systemctl stop "$u"; done
  # until no process but the API (it reads, and plx-release restarts it after the swap) holds a
  # file of a moving store: the jobs a timer had started finish (at most 20 min), none is killed
  for i in $(seq 1 240); do
    busy=""
    for s in "${STORES[@]}"; do d=${s%%:*}
      for p in $(sudo -n lsof +D $ST/$d -x -t 2>/dev/null | sort -u); do
        a=$(ps -o args= -p $p 2>/dev/null || true)
        case "$a" in *"operator_api serve"*|*"multiprocessing.spawn"*|*"operating.host mcp"*|du\ *|"") ;; *) busy="$busy $p:$(echo $a | cut -c1-60)";; esac
      done
    done
    [ -z "$busy" ] && break; [ $((i % 12)) = 1 ] && say "waiting for holders:$busy"; sleep 5
  done
  [ -z "$busy" ] || { xargs -a /etc/plx/zfs/state-move-timers -r sudo -n systemctl start; for u in "${HOLD_UNITS[@]}"; do sudo -n systemctl start "$u"; done; die "still held after 20 min:$busy"; }
  for s in "${STORES[@]}"; do d=${s%%:*}; copy $ST/$d $PRE/$d; done
  say "final copies done"
  SWAPPED=1   # from here the trap no longer restarts: the steps below finish or undo applies
  for b in "${BINDS[@]}"; do dst=${b#* }; mountpoint -q "$dst" && sudo -n umount "$dst"; done
  for s in "${STORES[@]}"; do d=${s%%:*}
    own=$(stat -c '%u:%g' $ST/$d); mode=$(stat -c '%a' $ST/$d)
    sudo -n umount $PRE/$d; sudo -n mv $ST/$d $ST/$d.ext4old; sudo -n mkdir $ST/$d
    # the empty ext4 mountpoint is immutable: if the pool is ever not mounted there, nothing can
    # create a fresh empty store in it (a capture would otherwise start a new capture.db)
    sudo -n chattr +i $ST/$d
    sudo -n mount -t zfs $POOL/state/$d $ST/$d; sudo -n chown "$own" $ST/$d; sudo -n chmod "$mode" $ST/$d
  done
  for b in "${BINDS[@]}"; do src=${b% *}; dst=${b#* }; sudo -n mkdir -p "$dst"; sudo -n mount --bind "$src" "$dst"; done
  # boot: the pool unit mounts the datasets then the blob binds (removed from fstab: they must
  # come after the datasets they sit in)
  for s in "${STORES[@]}"; do d=${s%%:*}; echo "$POOL/state/$d $ST/$d"; done | sudo -n tee /etc/plx/zfs/state-mounts >/dev/null
  printf '%s\n' "${BINDS[@]}" | sudo -n tee /etc/plx/zfs/state-binds >/dev/null
  sudo -n cp /etc/fstab /etc/fstab.pre-zfs-state
  for b in "${BINDS[@]}"; do src=${b% *}; sudo -n sed -i "\#^$src #d" /etc/fstab; done
  sudo -n install -m 0755 "$(dirname "$0")/plx-zfs-pool.sh" /usr/local/lib/plx-zfs/plx-zfs-pool.sh
  sudo -n install -m 0644 "$(dirname "$0")/../../systemd/plx-zfs-pool.service" /etc/systemd/system/plx-zfs-pool.service
  sudo -n systemctl daemon-reload
  for u in "${HOLD_UNITS[@]}"; do sudo -n systemctl start "$u"; done
  (cd "$(readlink -f /data/plx-releases/current)" && PLX_RELEASE_NO_ROLLBACK=1 ./deploy/release/plx-release restart) 2>&1 | tail -3 | tee -a "$LOG"
  xargs -a /etc/plx/zfs/state-move-timers -r sudo -n systemctl start
  # every process holding a store's files holds the pool's copy
  stale=$(sudo -n lsof -nP 2>/dev/null | awk '$NF ~ /\/data\/plx-state\/[a-z-]+\.ext4old\//' | awk '{print $1"("$2")"}' | sort -u | tr '\n' ' ')
  [ -z "$stale" ] || say "WARNING still holding ext4 copies: $stale (restart those)"
  sudo -n rm -f /etc/plx/zfs/state-move-timers
  say "DOWNTIME ends: $(for s in "${STORES[@]}"; do d=${s%%:*}; findmnt -n -o SOURCE $ST/$d; done | tr '\n' ' ')" ;;
cleanup)
  stale=$(sudo -n lsof -nP 2>/dev/null | awk '$NF ~ /\.ext4old\//' | head -3)
  [ -z "$stale" ] || die "something still holds the ext4 copies: $stale"
  for s in "${STORES[@]}"; do d=${s%%:*}; findmnt -n -o FSTYPE $ST/$d | grep -q zfs || die "$ST/$d not on the pool"; done
  for s in "${STORES[@]}"; do d=${s%%:*}; [ -d $ST/$d.ext4old ] && sudo -n rm -rf $ST/$d.ext4old && say "deleted $ST/$d.ext4old"; done
  need_free /data 60 "after cleanup" ;;
undo)
  for s in "${STORES[@]}"; do d=${s%%:*}; [ -d $ST/$d.ext4old ] || die "$ST/$d.ext4old gone: undo is a copy back"; done
  say "UNDO DOWNTIME: holders stopped"
  for u in "${HOLD_UNITS[@]}"; do sudo -n systemctl stop "$u"; done
  for b in "${BINDS[@]}"; do dst=${b#* }; mountpoint -q "$dst" && sudo -n umount "$dst"; done
  for s in "${STORES[@]}"; do d=${s%%:*}; copy $ST/$d $ST/$d.ext4old; sudo -n umount $ST/$d; sudo -n chattr -i $ST/$d; sudo -n rmdir $ST/$d; sudo -n mv $ST/$d.ext4old $ST/$d; done
  sudo -n cp /etc/fstab.pre-zfs-state /etc/fstab; sudo -n rm -f /etc/plx/zfs/state-mounts /etc/plx/zfs/state-binds
  sudo -n systemctl daemon-reload; sudo -n mount -a
  for u in "${HOLD_UNITS[@]}"; do sudo -n systemctl start "$u"; done
  (cd "$(readlink -f /data/plx-releases/current)" && PLX_RELEASE_NO_ROLLBACK=1 ./deploy/release/plx-release restart) 2>&1 | tail -2
  say "undone: stores back on ext4" ;;
esac
