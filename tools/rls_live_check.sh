#!/bin/bash
# The live check of an RLS step (security plan v3, step 3): run BEFORE and AFTER the step.
#   tools/rls_live_check.sh before|after <dir>
# 1. The same real reads, read-only, as the owner and one staff reader (tools/rls_compare.py
#    --as-is, 3 rounds each): their rows and times, kept in <dir>/<phase>.json (digests, counts
#    and ms only, never a value).
# 2. The API answers: /api/health and /api/ready on loopback.
# 3. after: rows identical per read and the time ratio (tools/rls_compare.py --diff).
# 4. RLS status (python3 -m operating.pg.rls status): no problem, no blind role.
set -uo pipefail
phase=${1:?before|after} dir=${2:?dir}
here=$(cd "$(dirname "$0")/.." && pwd)
mkdir -p -m 700 "$dir"
for v in $(env | cut -d= -f1 | grep -E 'KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL'); do unset "$v"; done
cd "$here"
python3 tools/rls_compare.py --dsn "postgresql:///plx" --as-is --rounds 3 --reader owner \
  --reader staff-1 --out "$dir/$phase.json" 2> "$dir/$phase.err" | tail -1
for path in /api/health /api/ready; do
  echo "$path $(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:8780$path")"
done
python3 -m operating.pg.rls status > "$dir/$phase-status.json"; echo "rls status rc=$? (0: no problem)"
python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print('switch', d['switch'], 'classes', d.get('classes_switch'), 'rls tables', sum(v['rls'] for v in d['tables'].values()), 'problems', d['problems'][:3])" "$dir/$phase-status.json"
if [ "$phase" = after ] && [ -f "$dir/before.json" ]; then
  python3 tools/rls_compare.py --diff "$dir/before.json" "$dir/after.json"
fi
