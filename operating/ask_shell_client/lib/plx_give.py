"""``plx-give <file>...`` inside the Ask workspace (``operating/ask_shell.py``): give files
made here to the person. Each file is named in ``GIVE``; when the command ends the runner
reads it out of the sandbox for the session's host, which keeps it for the person only
(``operator_api.file_build.give``: the same keeping as plx.build_file) and shows it under the
answer to download. The command's result says what was kept (``kept``) or why not
(``not_kept``). A file outside /work, a folder, or the workspace's own /work/.plx is
refused here. Standard library only."""
from __future__ import annotations

import json
import os
import sys

GIVE = "/work/.plx/give.jsonl"   # read by the runner when the command ends
OWN = "/work/.plx"


def main(argv: list[str]) -> int:
    if not argv or any(a.startswith("-") for a in argv):
        sys.stderr.write("usage: plx-give <file>... (files you made in /work, given to the "
                         "person under your answer)\n")
        return 2
    bad = []
    for arg in argv:
        path = os.path.realpath(arg)
        if not path.startswith("/work/") or path == OWN or path.startswith(OWN + "/"):
            bad.append(f"{arg}: only a file you made in /work is given")
        elif not os.path.isfile(path):
            bad.append(f"{arg}: no such file")
    if bad:
        sys.stderr.write("ERROR: nothing was given: " + "; ".join(bad) + "\n")
        return 1
    os.makedirs(OWN, exist_ok=True)
    with open(GIVE, "a", encoding="utf-8") as fh:
        for arg in argv:
            fh.write(json.dumps({"path": os.path.realpath(arg)}) + "\n")
    print(f"{len(argv)} file(s) given when this command ends: the result says what was kept")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
