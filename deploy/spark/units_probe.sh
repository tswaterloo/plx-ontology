#!/bin/bash
# Every timer, the service it starts and every failed unit, per scope; `systemctl show` blocks
# after a `@scope` line, `@end` last. Read-only; the same probe on the box
# (operating/ops_alarms_timers.local_snapshot) and on a Spark (the units_probe job).
#   units_probe.sh <property,property,...>   (operating.ops_alarms_timers.PROPS)
[[ "${1:-}" =~ ^[A-Za-z]+(,[A-Za-z]+)*$ ]] || { echo "usage: units_probe.sh <properties>" >&2; exit 2; }
for s in system user; do f=; [ "$s" = user ] && f=--user; echo "@scope $s"
  t=$(systemctl $f list-units --all --type=timer --plain --no-legend 2>/dev/null | awk '{print $1}')
  x=$(systemctl $f list-units --all --state=failed --plain --no-legend 2>/dev/null | awk '{print $1}')
  v=; [ -n "$t" ] && v=$(systemctl $f show -p Unit --value $t 2>/dev/null)
  [ -n "$t$x" ] && systemctl $f --no-pager show --timestamp=unix -p "$1" $t $v $x 2>/dev/null; echo
done; echo @end
