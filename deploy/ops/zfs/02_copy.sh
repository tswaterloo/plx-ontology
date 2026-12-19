#!/bin/bash
# Step 2: copies of the live data directory into the dataset while Postgres runs (inconsistent on
# purpose: the cutover's offline pass makes it exact). Idle-class IO (best-effort 7), nice 19 and a
# bandwidth limit keep the box responsive; one heavy job at a time (refused while a long
# maintenance or DDL statement runs). Run it twice: the second pass copies only what changed.
# pg_wal is not copied (it stays on /data's ext4); the lock file and the stats temp are skipped.
# Rollback: nothing live changed (01_pool.sh --undo removes the copy with the pool).
source "$(dirname "$0")/common.sh"
BW=${BW_KBPS:-200000}   # rsync's --bwlimit in KiB/s of file data (~200 MB/s)
tools_ok; pool_ok
mountpoint -q "$STAGE" || die "$STAGE is not mounted (step 1)"
need_free /data2 60 "pool file growth during the copy"
j=$(heavy_db_jobs); [ -z "$j" ] || die "a heavy database job is running: $j"
say "step 2 pass start (bwlimit ${BW} KiB/s)"
copy_tree "$PGDATA" "$STAGE" "$BW" "${WORKERS:-4}" ionice -c2 -n7 nice -n19
need_free /data2 30 "after the pass"
sudo -n $ZPOOL sync $POOL
say "step 2 pass done: $(sudo -n $ZFS list -H -o used,logicalused,compressratio $DS) (used, logical, ratio)"
