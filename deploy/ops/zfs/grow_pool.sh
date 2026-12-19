#!/bin/bash
# grow_pool.sh <pool> <GiB>: a ZFS pool on one file vdev grown online (common.sh grow_pool).
# The Postgres pool plx (/data/zfs/plx.img) and the cold pool plx2 (/data2/zfs/plx2.img).
source "$(dirname "$0")/common.sh"
pool=${1:?grow_pool.sh <pool> <GiB>}; by=${2:?grow_pool.sh <pool> <GiB>}
tools_ok
L=$(sudo -n $ZPOOL list -v -H -P "$pool" | awk 'NR > 1 && $1 ~ /^\/dev\/loop/ {print $1}')
[ "$(echo "$L" | grep -c .)" = 1 ] || die "pool $pool must have exactly one loop-device vdev (found: ${L:-none})"
img=$(cat /sys/block/${L#/dev/}/loop/backing_file)
grow_pool "$pool" "$img" "$by"
