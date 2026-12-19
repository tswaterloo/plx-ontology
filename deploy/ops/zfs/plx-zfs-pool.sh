#!/bin/bash
# Boot and start of the Postgres pool (plx-zfs-pool.service): each file vdev listed in
# /etc/plx/zfs/vdev-files attached as a direct-IO loop device (no second page cache), the pool
# imported from those devices, the data directory's dataset mounted at the path in
# /etc/plx/zfs/pg-mountpoint. Idempotent. Any failure exits non-zero: postgresql@17-main
# requires this unit, so Postgres never starts on an empty or wrong directory.
set -euo pipefail
POOL=plx; DS=plx/pg; ZPOOL=/usr/local/sbin/zpool
modprobe zfs
while read -r img; do
  [ -n "$img" ] || continue
  [ -f "$img" ] || { echo "vdev file $img missing" >&2; exit 1; }
  losetup -j "$img" -O NAME --noheadings | grep -q . || losetup --direct-io=on --sector-size 4096 -f "$img"
done < /etc/plx/zfs/vdev-files
if ! $ZPOOL list -H $POOL >/dev/null 2>&1; then
  $ZPOOL import -d /dev -N $POOL
fi
h=$($ZPOOL list -H -o health $POOL)
[ "$h" = ONLINE ] || [ "$h" = DEGRADED ] || { echo "pool $POOL is $h" >&2; exit 1; }
mp=$(cat /etc/plx/zfs/pg-mountpoint)
if ! mountpoint -q "$mp"; then
  mkdir -p "$mp"; mount -t zfs $DS "$mp"
fi
[ -f "$mp/PG_VERSION" ] || [ "$mp" != /data/pg/17/main ] || { echo "no PG_VERSION under $mp" >&2; exit 1; }
# the state stores' datasets, then the blob binds that sit inside them (07_state_into_pool.sh)
if [ -f /etc/plx/zfs/state-mounts ]; then
  while read -r ds path; do
    [ -n "$ds" ] || continue
    mountpoint -q "$path" || { mkdir -p "$path"; mount -t zfs "$ds" "$path"; }
  done < /etc/plx/zfs/state-mounts
fi
if [ -f /etc/plx/zfs/state-binds ]; then
  while read -r src dst; do
    [ -n "$src" ] || continue
    mountpoint -q "$dst" || { mkdir -p "$dst"; mount --bind "$src" "$dst"; }
  done < /etc/plx/zfs/state-binds
fi
