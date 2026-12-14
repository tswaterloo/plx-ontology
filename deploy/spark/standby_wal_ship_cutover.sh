#!/bin/bash
# Moves the s7d3d standby's feed from the ssh-zlib stream (plx-spark-standby-tunnel@) to zstd
# WAL batches (plx-standby-wal-ship@, deploy/spark/standby_wal_ship.py), and back.
#   standby_wal_ship_cutover.sh check   [spark]   what feeds the standby now (read-only)
#   standby_wal_ship_cutover.sh cutover [spark]   stream -> batches   (sudo)
#   standby_wal_ship_cutover.sh undo    [spark]   batches -> stream   (sudo)
# The standby keeps its slot (plx_<spark>), its data and its restore_command (which already
# reads ~/plx-ai/walarch/<segment>.lz4, where the batches land). Only one feed holds the slot
# at a time. Nothing is copied or rebuilt; either direction resumes from the slot.
set -euo pipefail
cmd=${1:-check}; spark=${2:-s7d3d}
[[ $spark =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "give a Spark host name" >&2; exit 2; }
cfg=${PLX_SPARK_SSH_CONFIG:-/data/plx-state/ts-petra/ssh_config}
rel=${PLX_CURRENT:-/data/plx-releases/current}
unit_src=$rel/deploy/spark/systemd/plx-standby-wal-ship@.service
conf='~/plx-ai/standby/postgresql.conf'
bak='~/plx-ai/standby/postgresql.conf.bak-walship'
on_spark() { ssh -F "$cfg" -o BatchMode=yes -o ConnectTimeout=20 "$spark" "$@"; }
box_sql() { psql -X -At -d postgres -c "$1"; }
hup_standby() { on_spark 'kill -HUP "$(head -1 ~/plx-ai/pgdata/postmaster.pid)"'; }

check() {
  echo "box: tunnel $(systemctl is-active plx-spark-standby-tunnel@$spark || true), batches $(systemctl is-active plx-standby-wal-ship@$spark || true)"
  echo "box: slot $(box_sql "select slot_name||' active='||active||' held_gb='||round(pg_wal_lsn_diff(pg_current_wal_lsn(),restart_lsn)/1e9,2) from pg_replication_slots where slot_name='plx_$spark'")"
  echo "box: replication $(box_sql "select application_name||' '||state||' replay_lag_mb='||round(pg_wal_lsn_diff(pg_current_wal_lsn(),replay_lsn)/1e6,1) from pg_stat_replication where application_name='plx_$spark'")"
  on_spark "grep -n '^primary_conninfo' $conf; psql -h ~/plx-ai/standby-run -U plx_eval -d plx -XAtc \"select 'standby: in recovery '||pg_is_in_recovery()||', replayed commit '||round(extract(epoch from now()-pg_last_xact_replay_timestamp()))||' s ago', 'restore_command: '||current_setting('restore_command')\""
  [ -f /data/plx-state/wal-ship/$spark/status.json ] && cat /data/plx-state/wal-ship/$spark/status.json || true
}

case $cmd in
  check) check ;;
  cutover)
    [ -f "$unit_src" ] || { echo "$unit_src missing: deploy the release that carries it first" >&2; exit 3; }
    rc=$(on_spark "psql -h ~/plx-ai/standby-run -U plx_eval -d plx -XAtc \"select current_setting('restore_command')\"")
    [[ $rc == *plx-ai/walarch/%f.lz4* ]] || { echo "standby restore_command does not read ~/plx-ai/walarch/%f.lz4: '$rc'" >&2; exit 3; }
    on_spark 'command -v zstd >/dev/null' || { echo "$spark has no zstd" >&2; exit 3; }
    sed -e "s/@PLX_USER@/$(id -un)/g" -e "s/@PLX_GROUP@/$(id -gn)/g" "$unit_src" \
      | sudo tee /etc/systemd/system/plx-standby-wal-ship@.service >/dev/null
    sudo systemctl daemon-reload
    # the meter reads its own copy of the budgets: the new unit must be listed there
    sudo install -m 644 "$rel/deploy/spark/egress_budget.json" /usr/local/lib/plx-ops/egress_budget.json
    # 1) the standby stops streaming (it keeps polling restore_command)
    on_spark "[ -f $bak ] || cp $conf $bak; sed -i \"s|^primary_conninfo = .*|primary_conninfo = ''   # fed by plx-standby-wal-ship@ (undo: $bak)|\" $conf"
    # replay now reads restore_command, bounded by max_standby_archive_delay (default 30 s): it
    # gets the streaming bound, or every Spark read meeting a vacuum record is cancelled
    on_spark "grep -q '^max_standby_archive_delay' $conf || echo \"max_standby_archive_delay = \$(sed -n 's/^max_standby_streaming_delay *= *\([^ #]*\).*/\1/p' $conf | head -1)\" >> $conf"
    hup_standby
    # 2) the stream's tunnel off, 3) the batches on (they conflict: systemd stops the other)
    sudo systemctl disable --now "plx-spark-standby-tunnel@$spark"
    sudo systemctl enable --now "plx-standby-wal-ship@$spark"
    echo "cut over; first batch within ~2-3 min. Then: $0 check $spark" ;;
  undo)
    # checked before anything stops: without the saved config the stream has no primary_conninfo
    on_spark "[ -f $bak ]" || { echo "$spark has no $bak: put primary_conninfo back by hand first (deploy/spark/standby/postgresql.conf)" >&2; exit 3; }
    sudo systemctl disable --now "plx-standby-wal-ship@$spark"
    on_spark "cp $bak $conf && rm $bak"
    hup_standby
    sudo systemctl enable --now "plx-spark-standby-tunnel@$spark"
    echo "back on the stream. Then: $0 check $spark" ;;
  *) echo "check | cutover | undo" >&2; exit 2 ;;
esac
