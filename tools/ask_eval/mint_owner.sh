#!/bin/bash
# mint_owner.sh OUT_LINK [TTL_MINUTES]: a dev-login ticket for the OWNER eval reader (PLX_EVAL_READER, the
# owner host config) written to OUT_LINK (mode 600) as https://eval.invalid/#ticket=...; never printed.
# The mint is the operator's audited act on the live state (its row goes to the console-ticket audit, as for
# every owner link). Never the live ~/.config/plx/workbench-access-link. Recovered from intel-13w/mint-owner.sh.
set -euo pipefail
out=${1:?out link} ttl=${2:-240}
data=${ASK_EVAL_DATA:-/data/plx-state/eval}
for v in $(env | cut -d= -f1 | grep -E 'KEY|TOKEN|PASSWORD|CREDENTIAL|DSN'); do unset "$v"; done
umask 077
eval "$(grep -E '^(export )?(PLX_EVAL_READER|PLX_EXCLUDED_PEOPLE[A-Z_]*|PLX_WORKBENCH_STATE_DIR)=' ~/.config/plx/plx.env | sed 's/^export //; s/^/export /')"
eval "$(grep -hE '^(export )?PLX_WORKBENCH_SESSION_SECRET=' ~/.config/plx/workbench-session.env | tail -n 1 | sed 's/^export //; s/^/export /')"
unset PLX_EVAL_GUARD PLX_EVAL_GUARD_ROOTS PLX_EVAL_STATE_OUT_DIR PGUSER
cd "${MINT_CHECKOUT:-/data/plx-releases/current}"
tmp=$(mktemp -d "$(dirname "$out")/.ticket.XXXXXX"); url=$tmp/ticket.url   # the mint refuses an existing --out
trap 'rm -rf "$tmp"' EXIT
/data/venv/bin/python3 -m operator_api.workspace.console_ticket mint --state-dir /data/plx-state \
  --host-config "$data/owner-host/host.json" --reader-env PLX_EVAL_READER --ttl-minutes "$ttl" --out "$url" >/dev/null \
  || { rc=$?; echo "mint_owner: console_ticket mint failed (rc=$rc)" >&2; exit "$rc"; }
/data/venv/bin/python3 -I -c '
import os, sys
u = open(sys.argv[1]).read().strip().split("#access=", 1)[1]
fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, ("https://eval.invalid/#ticket=%s\n" % u).encode())' "$url" "$out"
