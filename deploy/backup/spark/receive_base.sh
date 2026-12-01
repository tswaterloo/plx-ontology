#!/bin/bash
# sb4ec forced command for the s7d3d backup key (authorized_keys: from=s7d3d LAN, restrict):
#   put base-<ts>/<file>     write one file (refuses an existing one)
#   sha base-<ts>/<file>     its sha256
#   done base-<ts>           mark the base complete (<dir>.log "done")
# <file>: base.tar.zst, <tablespace oid>.tar.zst or backup_manifest, each optionally sealed
# (.plxf, deploy/backup/spark/standby_base_sealed.sh). A sealed base is complete with its
# sealed base.tar.zst.plxf, a streamed plain base (deploy/backup/spark/standby_base.sh) with its
# base.tar.zst: a streamed base carries its manifest inside the tar. `done` only says the
# transfer finished; deploy/backup/spark/phys_remote.py verify checks every file against the
# manifest before the lifecycle counts the base (deploy/backup/physical_backup.py).
set -euo pipefail
c="${SSH_ORIGINAL_COMMAND:-}"; B=$HOME/plx-backup
re='^(put|sha) (base-[0-9]{8}T[0-9]{4}Z)/((base|[0-9]{1,10})\.tar\.zst(\.plxf)?|backup_manifest)$'
if [[ "$c" =~ $re ]]; then
  d=$B/${BASH_REMATCH[2]}; f=$d/${BASH_REMATCH[3]}
  if [ "${BASH_REMATCH[1]}" = put ]; then
    mkdir -p -m 700 "$d"; [ -e "$f" ] && { echo exists >&2; exit 3; }
    umask 077; cat > "$f.part"; mv "$f.part" "$f"
  else sha256sum "$f" | cut -d' ' -f1; fi
elif [[ "$c" =~ ^done\ (base-[0-9]{8}T[0-9]{4}Z)$ ]]; then
  d=$B/${BASH_REMATCH[1]}
  [ -f "$d/base.tar.zst" ] || [ -f "$d/base.tar.zst.plxf" ] \
    || { echo incomplete >&2; exit 4; }
  echo "pushed from s7d3d standby $(date -u +%FT%TZ)" > "$d.log"; echo done >> "$d.log"
else echo refused >&2; exit 2; fi
