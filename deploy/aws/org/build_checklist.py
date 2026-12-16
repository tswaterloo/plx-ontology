#!/usr/bin/env python3
"""Vince's AWS/M365 checklist with every policy pasted in from ``policies/`` (one definition:
the JSON in the checklist is the JSON the tests check).

    python3 deploy/aws/org/build_checklist.py [--out PATH]

Names (roles, accounts, the region) come from ``names.json`` as ``{{name:<key>}}``; the
policies from ``policies/`` (``policies.py`` writes them from the same names). Writes
``VINCE-AWS-STEPS.md`` beside this file (and to ``--out`` when given). Refuses a
placeholder ``{{name}}`` whose file is missing, and a policy over its AWS size limit
(``LIMITS``: SCP/RCP 5,120 characters, key policy 32,768, inline role policy 10,240).
"""
from __future__ import annotations

import argparse
import os
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
POLICIES = HERE / "policies"
LIMITS = {"scp-": 5120, "rcp-": 5120, "kms-": 32768, "role-": 10240}


def size_limit(name: str) -> int:
    for prefix, limit in LIMITS.items():
        if name.startswith(prefix):
            return limit
    raise SystemExit(f"{name}: no size limit known for this kind of policy")


def render() -> str:
    text = (HERE / "VINCE-AWS-STEPS.template.md").read_text("utf-8")

    def paste(match: re.Match) -> str:
        name = match.group(1)
        doc = json.loads((POLICIES / name).read_text("utf-8"))
        compact = json.dumps(doc, separators=(",", ":"))
        if len(compact) > size_limit(name):
            raise SystemExit(f"{name}: {len(compact)} characters, over {size_limit(name)}")
        return json.dumps(doc, indent=1)
    names = json.loads((HERE / "names.json").read_text("utf-8"))

    def name(match: re.Match) -> str:
        if match.group(1) not in names:
            raise SystemExit(f"names.json has no {match.group(1)}")
        if match.group(1) == "workbench_role":
            return os.environ.get("PLX_SERVER_ROLE_RESOLVED") or "the Workbench server's current IAM role (EC2 → the instance → IAM role)"
        return str(names[match.group(1)])
    text = re.sub(r"\{\{name:([a-z0-9_]+)\}\}", name, text)
    text = re.sub(r"\{\{([a-z0-9\-]+\.json)\}\}", paste, text)
    resolved = os.environ.get("PLX_SERVER_ROLE_RESOLVED")
    return text.replace(names["workbench_role"], resolved) if resolved else text


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path)
    ap.add_argument("--resolve", action="store_true", help="fill the server role from instance metadata; refuses if unresolved")
    args = ap.parse_args(argv)
    if args.resolve:
        import server_role
        os.environ["PLX_SERVER_ROLE_RESOLVED"] = server_role.resolve()
        if not args.out:
            raise SystemExit("--resolve needs --out (the committed checklist keeps the placeholder)")
        repo = HERE.parents[2]
        o = args.out.resolve()
        if o == repo or repo in o.parents:
            raise SystemExit("--resolve --out must be outside the repo: the resolved role name is never committed")
    out = render()
    if not args.resolve:
        (HERE / "VINCE-AWS-STEPS.md").write_text(out, "utf-8")
    if args.out:
        args.out.write_text(out, "utf-8")
    print(f"{len(out.splitlines())} lines", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
