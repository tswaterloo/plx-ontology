#!/bin/bash
# The night Postgres runs on the slow /data2 volume (after 03_cutover.sh, until 05_06_onto_data.sh):
# the heavy box jobs that would crawl are paused; capture, delta and the backups keep running.
# Each pause is logged with its resume (jobs_resume.sh) and set as an ops-alarm pause that
# expires at 9 AM ET, so nothing stays off silently.
source "$(dirname "$0")/common.sh"
TIMERS=(plx-business-views.timer plx-bare-mentions.timer plx-link-marks.timer plx-raw-sources.timer)
SERVICES=(plx-history-pull.service plx-plan-pull.service
          $(systemctl list-units --no-legend --plain 'plx-history-resident@*' 'plx-plan-resident@*' | awk '{print $1}'))
printf '%s\n' "${SERVICES[@]}" | sudo -n tee /etc/plx/zfs/night-paused-services >/dev/null
for t in "${TIMERS[@]}"; do sudo -n systemctl stop "$t"; say "paused timer $t (a run in progress finishes)"; done
for s in "${SERVICES[@]}"; do sudo -n systemctl stop "$s"; say "stopped $s"; done
until_h=2
for k in "${TIMERS[@]}" "${SERVICES[@]}"; do
  (cd "$(readlink -f /data/plx-releases/current)" && /data/venv/bin/python3 -m operating.ops_alarms pause \
    --state-dir /data/plx-state --key "unit:$k" --hours "$until_h" \
    --why "ZFS move: Postgres on the slow /data2 volume overnight; jobs_resume.sh at ~7 AM ET") >/dev/null 2>&1 \
    || say "alarm pause for $k not set (said here)"
done
say "job pauses set for ${until_h} h; resume with jobs_resume.sh"
