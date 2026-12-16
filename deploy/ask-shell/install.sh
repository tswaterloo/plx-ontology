#!/bin/bash
# Host set-up for the Ask workspace (plx.shell, operating/ask_shell.py). Run once as root on the
# box; idempotent. Until it has run, plx.shell is not offered (ask_shell.available() says why,
# logged as ask_shell_unavailable) and the Ask works as before.
#  1. bubblewrap (Ubuntu's own package, 0.9.0; the Sparks already have it)
#  2. the AppArmor grant of user namespaces to /usr/bin/bwrap only (plx-bwrap.apparmor)
#  3. the plx-api drop-ins (deploy/systemd/host/plx-api.service.d/zzzz-ask-shell.conf: the
#     namespace types bubblewrap uses (user mnt pid net ipc), TasksMax, and the workspaces' host
#     directory on /run (PLX_ASK_SHELL_DIR); zzzz-ask-shell-netlink.conf: NETLINK_ROUTE and the
#     fresh /proc). deploy/ops/host/install.py installs and checks the same files.
#  4. with --web only: the offline web toolchain (web_toolchain.py: Node.js, pnpm, a checked npm
#     snapshot) at /opt/plx-web, owned and filled by the API's user (the registry's scripts never
#     run as root); plx.shell binds it once it is there (no restart needed).
# The API picks it up at its next warm switch (plx-release restart); never restart it directly.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 2; }
dpkg -s bubblewrap >/dev/null 2>&1 || DEBIAN_FRONTEND=noninteractive apt-get install -y bubblewrap
install -m 0644 "$here/plx-bwrap.apparmor" /etc/apparmor.d/plx-bwrap
apparmor_parser -r /etc/apparmor.d/plx-bwrap
install -d -m 0755 /etc/systemd/system/plx-api.service.d
for conf in zzzz-ask-shell.conf zzzz-ask-shell-netlink.conf; do
  install -m 0644 "$here/../systemd/host/plx-api.service.d/$conf" "/etc/systemd/system/plx-api.service.d/$conf"
done
systemctl daemon-reload
if [ "${1:-}" = "--web" ]; then
  install -d -o plx-workbench -g plx-workbench -m 0755 /opt/plx-web
  runuser -u plx-workbench -- python3 "$here/web_toolchain.py" install --root /opt/plx-web \
    || echo "web toolchain NOT installed (said above); plx.shell works without it" >&2
else
  echo "web toolchain not installed (opt-in: run with --web)"
fi
echo "done: switch the API with plx-release restart, then check ask_shell.available() in a session host"
