#!/bin/bash
# Host set-up for the Ask workspace (plx.shell, operating/ask_shell.py). Run once as root on the
# box; idempotent. Until it has run, plx.shell is not offered (ask_shell.available() says why,
# logged as ask_shell_unavailable) and the Ask works as before.
#  1. bubblewrap (Ubuntu's own package, 0.9.0; the Sparks already have it)
#  2. the AppArmor grant of user namespaces to /usr/bin/bwrap only (plx-bwrap.apparmor)
#  3. the plx-api drop-in (zzzz-ask-shell.conf): the namespace types bubblewrap uses (user mnt pid
#     net ipc), TasksMax, and the workspaces' host directory on /run (PLX_ASK_SHELL_DIR)
# The API picks it up at its next warm switch (plx-release restart); never restart it directly.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 2; }
dpkg -s bubblewrap >/dev/null 2>&1 || DEBIAN_FRONTEND=noninteractive apt-get install -y bubblewrap
install -m 0644 "$here/plx-bwrap.apparmor" /etc/apparmor.d/plx-bwrap
apparmor_parser -r /etc/apparmor.d/plx-bwrap
install -d -m 0755 /etc/systemd/system/plx-api.service.d
install -m 0644 "$here/zzzz-ask-shell.conf" /etc/systemd/system/plx-api.service.d/zzzz-ask-shell.conf
systemctl daemon-reload
echo "done: switch the API with plx-release restart, then check ask_shell.available() in a session host"
