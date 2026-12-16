"""``plx-give [--version-of <file:id> <file>]... <file>...`` inside the Ask workspace
(``operating/ask_shell.py``): give files made here to the person. Each file is named in
``GIVE``; when the command ends the runner reads it out of the sandbox for the session's
host, which keeps it for the person only (``operator_api.file_build.give``: the same keeping
as plx.build_file) and shows it under the answer to download. A file is a new version of an
earlier one, never a second file, when it is: given again from the same path in this
workspace (the host knows what that path gave); the copy ``plx-file`` made of that file
(``FETCHED``); or named with ``--version-of``. The command's result says what was kept
(``kept``) or why not (``not_kept``). A file outside /work, a folder, or the workspace's own
/work/.plx (but the pictures ``plx-look`` drew there) is refused here. Standard library
only."""
from __future__ import annotations

import json
import os
import sys

GIVE = "/work/.plx/give.jsonl"        # read by the runner when the command ends
FETCHED = "/work/.plx/fetched.jsonl"  # the copies plx-file made: path and the file's handle
OWN = "/work/.plx"
DRAWN = "/work/.plx/look"             # what plx-look drew: pictures that may be given
USAGE = ("usage: plx-give [--version-of <file:id> <file>]... <file>... (files you made in "
         "/work, given to the person under your answer)\n")


def fetched() -> dict:
    """The copies plx-file made in this workspace: path -> the file's handle (the latest)."""
    out: dict = {}
    try:
        with open(FETCHED, encoding="utf-8") as fh:
            for line in fh:
                try:
                    got = json.loads(line)
                    out[str(got["path"])] = str(got["file"])
                except (ValueError, KeyError, TypeError):
                    continue
    except FileNotFoundError:
        pass
    return out


def main(argv: list[str]) -> int:
    files: list = []   # (path as given, the file it is a version of or None)
    i = 0
    while i < len(argv):
        if argv[i] == "--version-of" and i + 2 < len(argv):
            files.append((argv[i + 2], argv[i + 1]))
            i += 3
        elif argv[i].startswith("-"):
            sys.stderr.write(USAGE)
            return 2
        else:
            files.append((argv[i], None))
            i += 1
    if not files:
        sys.stderr.write(USAGE)
        return 2
    bad = []
    for arg, _older in files:
        path = os.path.realpath(arg)
        if not path.startswith("/work/") or path == OWN or (
                path.startswith(OWN + "/") and not path.startswith(DRAWN + "/")):
            bad.append(f"{arg}: only a file you made in /work is given")
        elif not os.path.isfile(path):
            bad.append(f"{arg}: no such file")
    if bad:
        sys.stderr.write("ERROR: nothing was given: " + "; ".join(bad) + "\n")
        return 1
    copies = fetched()
    os.makedirs(OWN, exist_ok=True)
    with open(GIVE, "a", encoding="utf-8") as fh:
        for arg, older in files:
            path = os.path.realpath(arg)
            older = older or copies.get(path)
            fh.write(json.dumps({"path": path, **({"version_of": older} if older else {})})
                     + "\n")
    print(f"{len(files)} file(s) given when this command ends: the result says what was kept")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
