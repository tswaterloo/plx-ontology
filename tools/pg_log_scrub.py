"""Scrub query text and values out of existing PostgreSQL server logs (the ones written before
deploy/ops/host/postgres/zz-plx-log-privacy.conf; docs/data-protection-around-db.md section 4).

    python3 tools/pg_log_scrub.py FILE...            # dry run: counts of what would go, per file
    python3 tools/pg_log_scrub.py --apply FILE...    # rewrite each file (same owner and mode)

What goes, by the log's own severity tags (stderr format, any log_line_prefix ending in the
severity): ``duration: ... statement:|execute ...:`` keeps only the duration; ``DETAIL:``,
``STATEMENT:``, ``QUERY:``, ``CONTEXT:`` and ``HINT:`` lines and their tab-indented continuation
lines are dropped; every other line is kept as it is. A file that is not a regular file, or a
rewrite that fails, leaves the original untouched (written beside, fsynced, renamed). Compressed
rotations (.gz) are read and written compressed. Deleting plaintext blocks of the old files from
the disk needs fstrim afterwards (the runbook).
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
from pathlib import Path
import re
import sys

_DURATION = re.compile(r"^(?P<head>.*\b(?:LOG|ERROR|WARNING):  duration: [0-9.]+ ms)  "
                       r"(?:statement|execute [^:]*|bind [^:]*|parse [^:]*): .*$")
_DROP = re.compile(r"^.*\b(?:DETAIL|STATEMENT|QUERY|CONTEXT|HINT):  ")


def scrub_lines(lines):
    """Yield the kept lines; count what went."""
    stats = {"duration_text_cut": 0, "lines_dropped": 0, "lines_kept": 0}
    dropping = False
    out = []
    for line in lines:
        if line.startswith("\t"):            # a continuation of the previous message line
            if dropping:
                stats["lines_dropped"] += 1
                continue
            out.append(line)
            stats["lines_kept"] += 1
            continue
        m = _DURATION.match(line.rstrip("\n"))
        if m:
            out.append(m.group("head") + "  [statement removed]\n")
            stats["duration_text_cut"] += 1
            dropping = True                   # its multi-line statement text goes too
            continue
        if _DROP.match(line):
            stats["lines_dropped"] += 1
            dropping = True
            continue
        dropping = False
        out.append(line)
        stats["lines_kept"] += 1
    return out, stats


def scrub_file(path: Path, apply: bool) -> dict:
    if not path.is_file() or path.is_symlink():
        return {"file": str(path), "error": "not a regular file"}
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8", errors="surrogateescape") as handle:
        kept, stats = scrub_lines(handle)
    stats["file"] = str(path)
    if apply and (stats["duration_text_cut"] or stats["lines_dropped"]):
        st = path.stat()
        tmp = path.with_name(path.name + ".scrub")
        with opener(tmp, "wt", encoding="utf-8", errors="surrogateescape") as handle:
            handle.writelines(kept)
        with open(tmp, "rb") as handle:
            os.fsync(handle.fileno())
        os.chown(tmp, st.st_uid, st.st_gid)
        os.chmod(tmp, st.st_mode & 0o7777)
        os.replace(tmp, path)
        stats["rewritten"] = True
    return stats


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="pg_log_scrub")
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    for path in args.files:
        print(json.dumps(scrub_file(path, args.apply), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
