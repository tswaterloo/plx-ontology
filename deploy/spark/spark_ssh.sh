# Sourced by spark_run.sh and spark_test.sh: ONE ssh connection per Spark for a whole run,
# opened with retries, that every later ssh, scp, rsync and git push of the run rides
# (OpenSSH connection sharing, -o ControlPath).
#
# Why (12-16): every run opened 6-12 fresh connections (a reach check, the push, the copies, the
# run, the copy back), each through the Petra tailnet's SOCKS proxy and, for sb4ec, a jump through
# s7d3d. Between 12:30 and 3:30 PM ET ~35 of them timed out in the SSH banner exchange (the
# proxy accepts at once, so ssh's ConnectTimeout runs out waiting for the banner); a run whose
# check had passed then failed on its push seconds later (plx-comm-text, plx-document-readings:
# exit 97; plx-suite: exit 96 with both Sparks "unreachable" from one failed check each). The same
# probe minutes later answers in 0.04 s. Now the first connection is tried again with backoff
# (2, 4, 8, 16, 32 s: ~2.5 min at most), and once up nothing else in the run needs a handshake.
#
#   spark_ssh_open HOST   -> 0 when HOST's shared connection is up, else 1 (each failed try said
#                            on stderr with ssh's own words)
#   $spark_ssh_mux        -> "-o ControlPath=<dir>/%n": add to every ssh/scp/rsync -e/GIT_SSH_COMMAND
#   spark_ssh_close       -> ends the shared connections and removes their folder
# A command given $spark_ssh_mux when the shared connection is gone (the master ended) connects on
# its own, as before: sharing never makes a call fail that would have worked.
# The master ends by itself 10 min after its last client (ControlPersist), so a run killed before
# its cleanup leaves nothing behind for long.
spark_ssh_dir=$(mktemp -d "${TMPDIR:-/tmp}/plx-ssh.XXXXXX") || { echo "spark_ssh: no temp folder" >&2; exit 97; }
spark_ssh_mux="-o ControlPath=$spark_ssh_dir/%n"
SPARK_SSH_TRIES=${SPARK_SSH_TRIES:-6}
[[ "$SPARK_SSH_TRIES" =~ ^[1-9][0-9]?$ ]] || SPARK_SSH_TRIES=6

spark_ssh_open() {
  local h=$1 wait=2 try err
  [ -S "$spark_ssh_dir/$h" ] && ssh -o "ControlPath=$spark_ssh_dir/$h" -O check "$h" 2>/dev/null && return 0
  err="$spark_ssh_dir/.$h.err"
  for (( try = 1; try <= SPARK_SSH_TRIES; try++ )); do
    if ssh -F "$ssh_cfg" -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 \
         -o ServerAliveCountMax=4 -o ControlMaster=yes -o ControlPersist=600 \
         -o "ControlPath=$spark_ssh_dir/%n" -N -f "$h" 2>"$err"; then
      [ "$try" = 1 ] || echo "spark_ssh: $h reached on try $try" >&2
      return 0
    fi
    if [ "$try" -lt "$SPARK_SSH_TRIES" ]; then
      echo "spark_ssh: $h not reached (try $try of $SPARK_SSH_TRIES: $(tr '\n' ' ' < "$err" | tail -c 200)); again in $wait s" >&2
      sleep "$wait"; wait=$(( wait * 2 ))
    else
      echo "spark_ssh: $h not reached after $SPARK_SSH_TRIES tries: $(tr '\n' ' ' < "$err" | tail -c 200)" >&2
    fi
  done
  return 1
}

spark_ssh_close() {
  local s
  for s in "$spark_ssh_dir"/*; do
    [ -S "$s" ] && ssh -o "ControlPath=$s" -O exit "$(basename "$s")" >/dev/null 2>&1
  done
  rm -rf "$spark_ssh_dir"
}
