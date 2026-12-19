#!/bin/bash
# Boot and start of the cold pool plx2 (plx-zfs-cold.service; 08_cold_pool.sh): its file vdev on
# /data2 attached as a direct-IO loop device, the pool imported, its datasets mounted at the
# paths in /etc/plx/zfs/cold-mounts, then the binds in /etc/plx/zfs/cold-binds that sit on them.
# Idempotent. Separate from plx-zfs-pool.service: Postgres never waits on this pool. A failure
# exits non-zero (the unit's failure alarm); the folders under the mounts are immutable, so no
# job can start an empty store there meanwhile.
set -euo pipefail
POOL=plx2; ZPOOL=/usr/local/sbin/zpool; C=/etc/plx/zfs
modprobe zfs
while read -r img; do
  [ -n "$img" ] || continue
  [ -f "$img" ] || { echo "vdev file $img missing" >&2; exit 1; }
  losetup -j "$img" -O NAME --noheadings | grep -q . || losetup --direct-io=on --sector-size 4096 -f "$img"
done < $C/cold-vdev-files
if ! $ZPOOL list -H $POOL >/dev/null 2>&1; then
  $ZPOOL import -d /dev -N $POOL
fi
h=$($ZPOOL list -H -o health $POOL)
[ "$h" = ONLINE ] || [ "$h" = DEGRADED ] || { echo "pool $POOL is $h" >&2; exit 1; }
if [ -f $C/cold-mounts ]; then
  while read -r ds path; do
    [ -n "$ds" ] || continue
    mountpoint -q "$path" || mount -t zfs "$ds" "$path"
  done < $C/cold-mounts
fi
if [ -f $C/cold-binds ]; then
  while read -r src dst; do
    [ -n "$src" ] || continue
    mountpoint -q "$dst" || { mkdir -p "$dst"; mount --bind "$src" "$dst"; }
  done < $C/cold-binds
fi
