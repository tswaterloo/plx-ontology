#!/bin/bash
# Box side of the Ask's standby reads (operating/standby_route.py, PLX_ASK_STANDBY_DSN):
# /run/plx-ask-standby-pg/.s.PGSQL.5432 is s7d3d's hot standby socket (~/plx-ai/standby-run),
# over the existing Petra tailnet ssh login (no new credential). The standby is read-only by
# itself (in recovery: every write fails there); the API logs in as plx_api and every model
# statement reads as plx_sql_reader through the same door as on the box.
# Bytes out of the box: query text and door settings only (results come back in); budgeted in
# deploy/spark/egress_budget.json (plx-ask-standby-tunnel.service).
set -euo pipefail
cfg=${PLX_SPARK_SSH_CONFIG:-/data/plx-state/ts-petra/ssh_config}
host=${PLX_ASK_STANDBY_HOST:-s7d3d}
remote_home=$(ssh -F "$cfg" -o BatchMode=yes -o ConnectTimeout=20 "$host" 'echo $HOME')
[[ $remote_home == /* ]] || { echo "ask_standby_tunnel: $host gave no home folder" >&2; exit 3; }
exec ssh -F "$cfg" -N -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 \
  -o ServerAliveCountMax=3 -o Compression=no -o StreamLocalBindUnlink=yes \
  -o StreamLocalBindMask=0117 \
  -L "/run/plx-ask-standby-pg/.s.PGSQL.5432:$remote_home/plx-ai/standby-run/.s.PGSQL.5432" "$host"
