"""Saved AI session transcripts (Claude Code ``~/.claude/projects/*/*.jsonl``) under a home:
list them (counts, bytes, newest per project and per entrypoint; never their content) and,
with ``--apply``, delete them (docs/data-protection-around-db.md section 4).

    sudo python3 tools/transcript_sweep.py --home /var/lib/plx-workbench            # dry run
    sudo python3 tools/transcript_sweep.py --home /var/lib/plx-workbench --apply    # delete
    python3 tools/transcript_sweep.py --home ~ --older-than-days 14                 # coding agents

Found 11-30 (inventory section 2): 1,068 transcripts under the API user's home, all entrypoint
``sdk-cli``; since 11-25 the only new ones come from the hourly usage probe
(/data/scratch/cfg/usage_weekly.sh: ``claude -p "Reply OK" ... --output-format stream-json``
without ``--no-session-persistence``) and a few
probes like it; the eval graders of 11-20..11-22 wrote the ones quoting mail. The repo's own
callers pass the flag (tests/test_claude_no_session_persistence.py). A file still being
written (modified in the last 10 minutes) is never deleted. Deleting needs the owner's
approval (they are the only copy of what those sessions did).
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
import sys
import time


def scan(home: Path, older_than_days: float = 0.0, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    root = home / ".claude" / "projects"
    out = []
    for path in sorted(root.glob("*/*.jsonl")) if root.is_dir() else []:
        if path.is_symlink() or not path.is_file():
            continue
        st = path.stat()
        age_days = (now - st.st_mtime) / 86400
        entry = None
        try:
            with open(path, "rb") as handle:
                for _ in range(30):   # the first lines carry the session metadata
                    line = handle.readline()
                    if not line:
                        break
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict) and record.get("entrypoint"):
                        entry = str(record["entrypoint"])
                        break
        except OSError:
            entry = "unreadable"
        out.append({"path": path, "project": path.parent.name, "bytes": st.st_size,
                    "age_days": age_days, "entrypoint": entry or "unknown",
                    "eligible": age_days >= older_than_days and now - st.st_mtime > 600})
    return out


def summary(found: list[dict]) -> dict:
    by_project = collections.Counter(f["project"] for f in found)
    by_entry = collections.Counter(f["entrypoint"] for f in found)
    return {"files": len(found), "bytes": sum(f["bytes"] for f in found),
            "eligible": sum(1 for f in found if f["eligible"]),
            "by_entrypoint": dict(by_entry), "top_projects": by_project.most_common(10)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="transcript_sweep")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--older-than-days", type=float, default=0.0)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    found = scan(args.home, args.older_than_days)
    out = summary(found)
    if args.apply:
        removed = 0
        for f in found:
            if f["eligible"]:
                f["path"].unlink()
                removed += 1
        out["removed"] = removed
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
