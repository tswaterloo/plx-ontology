#!/bin/bash
# Undo jobs_pause.sh: the timers started again, the resident and pull services started again.
source "$(dirname "$0")/common.sh"
TIMERS=(plx-business-views.timer plx-bare-mentions.timer plx-link-marks.timer plx-raw-sources.timer)
for t in "${TIMERS[@]}"; do sudo -n systemctl start "$t"; say "resumed timer $t"; done
if [ -f /etc/plx/zfs/night-paused-services ]; then
  while read -r s; do [ -n "$s" ] && sudo -n systemctl start "$s" && say "started $s"; done < /etc/plx/zfs/night-paused-services
fi
say "job pauses ended"
