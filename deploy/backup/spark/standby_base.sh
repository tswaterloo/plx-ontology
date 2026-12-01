#!/bin/bash
# On the source Spark (s7d3d): a base backup OF the running standby (never stopped), streamed
# straight to the backup Spark (sb4ec) through its forced command (receive_base.sh): no copy on
# this host's disk. Sent by deploy/backup/physical_backup.py as `bash -s -- base-<ts>`; nothing
# to install here but the push key (~/.ssh/plx_backup_push) and the standby's socket.
#   - no WAL in the base (-X none): the WAL archive on sb4ec carries it;
#   - client-side zstd (the server cannot inject the manifest into a server-compressed tar on
#     stdout: "cannot inject manifest into a compressed tar file"), so the compression runs in
#     this process at nice 19 / ionice idle; --max-rate bounds the standby's reads;
#   - SHA256 manifest checksums (deploy/backup/spark/phys_remote.py verify streams them);
#   - the sha256 of the stream is compared with what sb4ec stored before `done`.
# Prints nothing secret. Exit 0 done, 1 failed (named on stderr), 2 usage. The last line on
# stdout is "BASE_DONE <name>": the caller requires it, so a script cut short (its rest read
# away from stdin by an inner command, as the first version's ssh calls did) never reads as done.
# Every command but the one `put` reads /dev/null: this script itself arrives on stdin.
set -uo pipefail
TS=${1:?base-<ts> name}; [[ "$TS" =~ ^base-[0-9]{8}T[0-9]{4}Z$ ]] || exit 2
BIN=${PLX_PG_BIN:-$HOME/plx-ai/pg17/usr/lib/postgresql/17/bin}
export LD_LIBRARY_PATH=${PLX_PG_LIB:-$HOME/plx-ai/pg17/usr/lib/aarch64-linux-gnu}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
SOCK=${PLX_STANDBY_SOCKET:-$HOME/plx-ai/standby-run}
TARGET=${PLX_BACKUP_TARGET:-192.168.100.11}
RATE=${PLX_BASE_MAX_RATE:-150M}
WORKERS=${PLX_BASE_ZSTD_WORKERS:-4}
K=(ssh -i "$HOME/.ssh/plx_backup_push" -o BatchMode=yes -o IdentitiesOnly=yes "$TARGET")
W=$(mktemp -d "${TMPDIR:-/tmp}/plx-base.XXXXXX") || exit 1
trap 'rm -rf "$W"' EXIT
t=$(date +%s)
echo "$(date -u +%FT%TZ) start $TS from $SOCK" >&2
# the standby must be a standby (in recovery), else this would copy some other server
rec=$("$BIN/psql" -X -h "$SOCK" -U plx_standby -d postgres -Atc 'select pg_is_in_recovery()' 2>&1 </dev/null)
[ "$rec" = t ] || { echo "FAILED not_a_standby: $rec" >&2; exit 1; }
nice -n 19 ionice -c 3 "$BIN/pg_basebackup" -h "$SOCK" -U plx_standby -D - -Ft -X none \
    --manifest-checksums=SHA256 --compress="client-zstd:level=3,workers=$WORKERS" \
    --max-rate="$RATE" -c fast 2> "$W/pgbb.err" </dev/null \
  | tee >(sha256sum | cut -d' ' -f1 > "$W/sha") \
  | "${K[@]}" "put $TS/base.tar.zst"
rc=("${PIPESTATUS[@]}")
sed 's/^/pg_basebackup: /' "$W/pgbb.err" >&2
[ "${rc[0]}" = 0 ] && [ "${rc[1]}" = 0 ] && [ "${rc[2]}" = 0 ] \
  || { echo "FAILED stream ${rc[*]}" >&2; exit 1; }
for i in $(seq 1 30); do [ -s "$W/sha" ] && break; sleep 1; done
want=$(cat "$W/sha"); have=$("${K[@]}" "sha $TS/base.tar.zst" 2>/dev/null </dev/null || true)
[ -n "$want" ] && [ "$have" = "$want" ] || { echo "FAILED sha sent=$want stored=$have" >&2; exit 1; }
"${K[@]}" "done $TS" </dev/null || { echo "FAILED done" >&2; exit 1; }
echo "$(date -u +%FT%TZ) done $TS $(( $(date +%s) - t ))s sha256=$want" >&2
echo "BASE_DONE $TS"
