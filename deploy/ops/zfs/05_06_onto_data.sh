#!/bin/bash
# Steps 5-6 (morning, after 04_verify.sh PASS; no downtime): the ext4 copy deleted, the pool
# mirrored onto a file on /data (the fast disk), the /data2 side detached and removed, the pool
# grown to its new size, the night pauses ended.
# The /data file is PREALLOCATED (fallocate), never sparse: a sparse file vdev on a filesystem
# that fills makes ZFS's writes fail and suspends the pool.
# Rollback: before step 5 nothing here ran (03_rollback.sh); after step 5 and before the detach,
# the /data2 side still holds the pool (detach the /data side instead); after the detach the
# fallback is the s7d3d standby and the physical backup.
source "$(dirname "$0")/common.sh"
# The pool already lives on /data (/data/zfs/plx.img since 12-17): this step's mirror-onto-/data
# is done. A later move of the pool onto the raw /data disk needs /data's ext4 gone, and the
# Postgres tablespace plx_fast (/data2/pgtmp/plx_fast -> /data/pg-fast on that ext4,
# docs/fast-tablespace.md) is a live part of the database there: it must be copied with
# Postgres stopped (or moved back first, operating.pg.fast_space back). Not scripted here.
[ "$(cat /etc/plx/zfs/vdev-files 2>/dev/null)" = "$IMG1" ] && die "the pool is already on $IMG1; the raw-disk move is a separate, unscripted step (plx_fast lives on /data's ext4)"
IMG1_SIZE=${IMG1_SIZE:-600G}
v=$(cat /etc/plx/zfs/verified-at 2>/dev/null || echo 0)
[ $(( $(date +%s) - v )) -lt 10800 ] || die "no 04_verify.sh PASS in the last 3 h"
tools_ok; pool_ok
findmnt -n -o FSTYPE "$PGDATA" | grep -q zfs || die "$PGDATA is not on the pool"
sudo -n $ZPOOL status $POOL | grep -q "resilver in progress" && die "a resilver is running"
L2=$(loop_of "$IMG2"); [ -n "$L2" ] || die "no loop device on $IMG2"

# step 5: the ext4 copy goes (the point of no simple return)
if sudo -n test -d "$EXT4_COPY"; then
  say "step 5: deleting $EXT4_COPY"
  sudo -n ionice -c2 -n7 rm -rf "$EXT4_COPY"
fi
need_free /data $(( ${IMG1_SIZE%G} + 60 )) "the ${IMG1_SIZE} preallocated vdev file plus the /data floor"

# step 6: mirror onto /data, wait, detach /data2
sudo -n mkdir -p "$(dirname "$IMG1")"
sudo -n fallocate -l "$IMG1_SIZE" "$IMG1"
L1=$(sudo -n losetup --direct-io=on --sector-size 4096 --show -f "$IMG1")
printf '%s\n%s\n' "$IMG2" "$IMG1" | sudo -n tee /etc/plx/zfs/vdev-files >/dev/null   # a reboot mid-way finds both
say "attaching $L1 ($IMG1) as a mirror of $L2 ($IMG2)"
sudo -n $ZPOOL attach $POOL "$L2" "$L1"
sudo -n $ZPOOL wait -t resilver $POOL
pool_ok
say "resilver done: $(sudo -n $ZPOOL status $POOL | grep -m1 'scan:')"
sudo -n $ZPOOL detach $POOL "$L2"
echo "$IMG1" | sudo -n tee /etc/plx/zfs/vdev-files >/dev/null
sudo -n losetup -d "$L2"; sudo -n rm -f "$IMG2"
sudo -n $ZPOOL online -e $POOL "$L1"
pool_ok
say "step 6 done: $(sudo -n $ZPOOL list -H -o name,size,alloc,free,cap,health $POOL); /data2 file removed"
# the integrity pass on the fast disk: every block read back against its checksum
sudo -n $ZPOOL scrub $POOL && sudo -n $ZPOOL wait -t scrub $POOL
sc=$(sudo -n $ZPOOL status $POOL | grep -m1 "scan:")
case "$sc" in *"repaired 0B"*"with 0 errors"*) say "scrub clean: $sc";; *) die "scrub: $sc";; esac
pool_ok
