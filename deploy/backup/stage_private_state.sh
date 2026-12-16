#!/usr/bin/env bash
# Root pre-step of plx-backup.service (ExecStartPre=+): the made-file stores the API keeps
# private to its own user (instruct: files Ask wrote and the uploads; ask_docs: living docs;
# 0700 folders of 0600 files) are copied for this run into <ROOT_SECRETS_DIR>/private-state,
# owned by the backup user, so the backup carries them (plx_backup.py MADE_STORES). The
# backup user can already read every secret the backup holds (root_secrets.sh), so this
# widens nothing beyond the backup; the live folders keep their modes.
# The store names are fixed here (root-owned release), never read from the backup user's
# environment. The copy never follows a link: tar archives a symlink as a symlink and stays
# on one file system (--one-file-system), and the backup user unpacks it into a fresh
# directory root made under /run; that directory is then renamed into place with mv -T (a
# rename replaces a planted symlink, never follows it).
# Settings come only from the ROOT-owned /etc/plx/backup-root.conf (0600, root), as in
# root_secrets.sh: ROOT_SECRETS_DIR (default /run/plx-backup, the unit's RuntimeDirectory),
# ROOT_SECRETS_OWNER (backup user), ROOT_STATE_DIR (default /data/plx-state).
# A skip or a failure never stops the backup itself (exit 0, the reason on stderr): the backup
# then cannot read those stores and reports each as state_unreadable (exit 3, the alarm).
# Arguments (the unit passes none): the conf's directory (/etc/plx) and where the fresh
# directory is made (/run).
set -euo pipefail
umask 077
src="${1:-/etc/plx}"
run_dir="${2:-/run}"
stores=(instruct ask_docs)
conf=$src/backup-root.conf
[ -f "$conf" ] && [ ! -L "$conf" ] && [ "$(stat -c '%u %a' "$conf")" = "$(id -u) 600" ] \
  || { echo "stage_private_state: $conf missing or not 0600 of $(id -un), skipped" >&2; exit 0; }
get() { sed -n "s/^$1=//p" "$conf" | tail -1; }
out="$(get ROOT_SECRETS_DIR)"; out="${out:-/run/plx-backup}"
state="$(get ROOT_STATE_DIR)"; state="${state:-/data/plx-state}"
owner="$(get ROOT_SECRETS_OWNER)"
[ -d "$out" ] && [ ! -L "$out" ] || { echo "stage_private_state: $out is not a plain directory, skipped" >&2; exit 0; }
[ -n "$owner" ] && id -u "$owner" >/dev/null 2>&1 || { echo "stage_private_state: no owner, skipped" >&2; exit 0; }
have=()
for s in "${stores[@]}"; do
  if [ -d "$state/$s" ] && [ ! -L "$state/$s" ]; then have+=("$s"); fi
done
rm -rf -- "$out/private-state"
[ "${#have[@]}" -gt 0 ] || exit 0
stage="$(mktemp -d "$run_dir/plx-private-state.XXXXXX")"; trap 'rm -rf "$stage"' EXIT
chown --no-dereference "$owner" "$stage"
as_owner=(/usr/sbin/runuser -u "$owner" --)   # absolute: the unit's PATH has no sbin ("runuser: command not found" left nothing staged)
[ "$(id -u "$owner")" != "$(id -u)" ] || as_owner=()   # a hand run as the backup user
if ! tar -cf - --one-file-system --numeric-owner -C "$state" \
      --exclude='*.lock' --exclude='.*.tmp' -- "${have[@]}" \
    | "${as_owner[@]}" tar -xf - --no-same-owner --no-same-permissions -C "$stage"; then
  echo "stage_private_state: copying ${have[*]} failed, nothing staged" >&2
  exit 0
fi
mv -T "$stage" "$out/private-state"
trap - EXIT
