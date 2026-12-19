#!/bin/bash
# Step 1: the pool on a temporary file on /data2, a direct-IO loop device under it; the data
# directory's dataset plx/pg (recordsize 16K, zstd) mounted at the staging path. No downtime.
# Rollback: 01_pool.sh --undo (unmount, destroy the pool, detach the loop device, delete the file).
source "$(dirname "$0")/common.sh"
if [ "${1:-}" = --undo ]; then
  sudo -n umount "$STAGE" 2>/dev/null || true
  sudo -n $ZPOOL destroy $POOL 2>/dev/null || true
  l=$(loop_of "$IMG2"); [ -n "$l" ] && sudo -n losetup -d "$l"
  sudo -n rm -f "$IMG2"; say "step 1 undone: pool destroyed, $IMG2 removed"; exit 0
fi
tools_ok
sudo -n $ZPOOL list -H $POOL >/dev/null 2>&1 && die "pool $POOL already exists"
need_free /data2 300 "the pool file grows to ~200 GiB by the end of step 2, plus margin"
# ARC: at most 20 GiB (Postgres keeps shared_buffers 12 GB; the page cache serves the rest)
echo $((20*GiB)) | sudo -n tee /sys/module/zfs/parameters/zfs_arc_max >/dev/null
echo "options zfs zfs_arc_max=$((20*GiB))" | sudo -n tee /etc/modprobe.d/plx-zfs.conf >/dev/null
sudo -n mkdir -p "$(dirname "$IMG2")"
sudo -n truncate -s $IMG_SIZE "$IMG2"
LOOP=$(sudo -n losetup --direct-io=on --sector-size 4096 --show -f "$IMG2")
say "loop device $LOOP on $IMG2 ($IMG_SIZE sparse)"
sudo -n $ZPOOL create -o ashift=12 -o autoexpand=on -O compression=zstd -O atime=off \
  -O xattr=sa -O mountpoint=none -O canmount=off $POOL "$LOOP"
sudo -n $ZFS create -o recordsize=16K -o logbias=throughput -o mountpoint=legacy $DS
sudo -n mkdir -p "$STAGE"; sudo -n mount -t zfs $DS "$STAGE"
sudo -n chown postgres:postgres "$STAGE"; sudo -n chmod 0700 "$STAGE"
# boot: the vdev file and the staging mount (the cutover writes the data directory's path)
sudo -n mkdir -p /etc/plx/zfs /usr/local/lib/plx-zfs
echo "$IMG2" | sudo -n tee /etc/plx/zfs/vdev-files >/dev/null
echo "$STAGE" | sudo -n tee "$MOUNTPOINT_FILE" >/dev/null
sudo -n install -m 0755 "$(dirname "$0")/plx-zfs-pool.sh" /usr/local/lib/plx-zfs/plx-zfs-pool.sh
sudo -n install -m 0644 "$(dirname "$0")/../../systemd/plx-zfs-pool.service" /etc/systemd/system/plx-zfs-pool.service
sudo -n systemctl daemon-reload; sudo -n systemctl enable plx-zfs-pool.service >/dev/null 2>&1
pool_ok
say "step 1 done: $(sudo -n $ZPOOL list -H -o name,size,alloc,free,health $POOL)"
