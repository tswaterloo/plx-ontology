#!/bin/bash
# On s7d3d: a SEALED base backup of the running standby (never stopped), server-side zstd, no
# WAL (the sealed archive on sb4ec carries it), pushed to sb4ec with sha256 checks. Sealed for
# the backup recipient (public key only; deploy/backup/wal_seal.py, operating/crypto/filestream.py
# installed in ~/plx-backup/tools). Replaces standby_base.sh once PLX switches backups to sealed.
#   - one tablespace: pg_basebackup -D - streams the tar straight into the sealer: no plain
#     copy of the base on any disk;
#   - more tablespaces (the conversion's /data2 tablespace): pg_basebackup -D dir writes one tar
#     per tablespace next to the (plain) standby data directory on this host; each tar is sealed
#     and its plain copy removed before anything is pushed, then fstrim.
# Resumable by step; prints nothing secret. Usage: standby_base_sealed.sh base-<YYYYmmddTHHMMZ>
set -uo pipefail
TS=${1:?base-<ts> name}; [[ "$TS" =~ ^base-[0-9]{8}T[0-9]{4}Z$ ]] || exit 2
BIN=$HOME/plx-ai/pg17/usr/lib/postgresql/17/bin; export LD_LIBRARY_PATH=$HOME/plx-ai/pg17/usr/lib/aarch64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
R=${PLX_BACKUP_RECIPIENT:-$HOME/.config/plx/backup-recipient.json}
FS="/usr/bin/python3 -I $HOME/plx-backup/tools/filestream.py"
L=$HOME/plx-backup/$TS.log; D=$HOME/plx-backup/$TS; mkdir -p -m 700 $HOME/plx-backup
K="ssh -i $HOME/.ssh/plx_backup_push -o BatchMode=yes -o IdentitiesOnly=yes 192.168.100.11"
PSQL="$BIN/psql -X -h $HOME/plx-ai/standby-run -U plx_standby -d postgres -Atc"
log() { echo "$(date -u +%FT%TZ) $*" >> $L; }
[ -f "$R" ] || { log FAILED_no_recipient; exit 3; }
umask 077
if ! grep -q "^local_done" $L 2>/dev/null; then
  rm -rf $D; mkdir -m 700 $D; log start; t=$(date +%s)
  spc=$($PSQL "select count(*) from pg_tablespace where spcname not in ('pg_default','pg_global')" 2>>$L) \
    || { log FAILED_tablespace_count; exit 1; }
  if [ "$spc" = 0 ]; then
    # the manifest goes to a side file; the tar streams into the sealer
    # client-side zstd: with -D - the server cannot compress ("cannot inject manifest into a
    # compressed tar file", checked 1 Dec 2026 on PG 17); the client compresses at nice 19
    nice -n 19 ionice -c 3 $BIN/pg_basebackup -h $HOME/plx-ai/standby-run -U plx_standby -D - -Ft -X none \
        --manifest-checksums=SHA256 --compress=client-zstd:level=3,workers=4 --max-rate=150M -c fast 2>>$L </dev/null \
      | $FS seal --recipient "$R" --label "$TS/base.tar.zst" --out $D/base.tar.zst.plxf 2>>$L
    rc=("${PIPESTATUS[@]}")
    [ "${rc[0]}" = 0 ] && [ "${rc[1]}" = 0 ] || { rm -f $D/base.tar.zst.plxf; log "FAILED_base ${rc[*]}"; exit 1; }
    # with -D - the backup manifest travels inside the tar (pg_verifybackup finds it there)
  else
    $BIN/pg_basebackup -h $HOME/plx-ai/standby-run -U plx_standby -D $D/plain -Ft -X none \
        --compress=server-zstd:level=3,workers=4 --max-rate=150M -c fast >> $L 2>&1 || { log FAILED_base; exit 1; }
    for f in $D/plain/*.tar.zst; do
      n=$(basename $f)
      $FS seal --recipient "$R" --label "$TS/$n" --in $f --out $D/$n.plxf 2>>$L || { log FAILED_seal_$n; exit 1; }
      rm -f -- $f
    done
    mv $D/plain/backup_manifest $D/backup_manifest; rmdir $D/plain
    sudo -n fstrim -v / >> $L 2>&1 || log fstrim_not_run
  fi
  echo "local_done $(( $(date +%s)-t ))s $(du -sb $D | cut -f1)B" >> $L
fi
for p in $D/*.plxf $D/backup_manifest; do
  [ -f "$p" ] || continue
  f=$(basename $p); want=$(sha256sum $p | cut -d' ' -f1)
  have=$($K "sha $TS/$f" 2>/dev/null </dev/null || true)
  [ "$have" = "$want" ] && continue
  t=$(date +%s); $K "put $TS/$f" < $p || { log FAILED_push_$f; exit 1; }
  have=$($K "sha $TS/$f" </dev/null); [ "$have" = "$want" ] || { log FAILED_sha_$f; exit 1; }
  log "pushed $f $(( $(date +%s)-t ))s"
done
$K "done $TS" </dev/null && log done && rm -rf $D
