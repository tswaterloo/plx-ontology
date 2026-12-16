"""``plx-file <handle>... [--to <dir>]`` inside the Ask workspace (``operating/ask_shell.py``):
copy a file the person may read into /work to read, run or edit it (one made earlier in this
chat or another, an upload, a SharePoint file, a mail attachment). Each piece comes through
the broker from the session's app (``plx.file``: ``operator_api.file_build.fetch``, the same
door as plx.look), written to ``<dir>/<its name>`` (``/work/files`` unless named) and noted
in ``FETCHED``, so ``plx-give`` of the edited copy keeps it as that file's next version.
Standard library only."""
from __future__ import annotations

import base64
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from plx import BrokerError, _ask  # noqa: E402

FETCHED = "/work/.plx/fetched.jsonl"   # read by plx_give: path -> the file's handle
USAGE = "usage: plx-file <file:id | sharepoint://... | handle>... [--to <dir in /work>]\n"


def _safe(name: str) -> str:
    base = "".join(c if c.isalnum() or c in " ._()-" else "_" for c in name.replace("/", "_"))
    return base.lstrip(". ") or "file"


def get(handle: str, folder: str = "/work/files") -> dict:
    """``handle`` copied whole into ``folder``: its path, name and size."""
    os.makedirs(folder, exist_ok=True)
    offset, path, out = 0, None, None
    try:
        while True:
            got = _ask({"op": "call", "tool": "plx.file",
                        "args": {"file": handle, "offset": offset}})["result"]
            if not isinstance(got, dict) or got.get("refused") or "data" not in got:
                said = got if isinstance(got, dict) else {}
                raise BrokerError(str(said.get("refused") or said.get("message")
                                      or said.get("error") or "no file came back"))
            if out is None:
                path = os.path.join(folder, _safe(str(got.get("name") or "file")))
                out = open(path, "wb")
            data = base64.b64decode(got["data"])
            out.write(data)
            offset += len(data)
            if got.get("eof") or not data:
                break
    finally:
        if out is not None:
            out.close()
    real = os.path.realpath(path)
    os.makedirs(os.path.dirname(FETCHED), exist_ok=True)
    with open(FETCHED, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"path": real, "file": handle}) + "\n")
    return {"file": handle, "path": real, "size": offset}


def main(argv: list[str]) -> int:
    folder = "/work/files"
    if "--to" in argv:
        i = argv.index("--to")
        if i + 1 >= len(argv):
            sys.stderr.write(USAGE)
            return 2
        folder, argv = argv[i + 1], argv[:i] + argv[i + 2:]
    if not argv or any(a.startswith("-") for a in argv) \
            or not os.path.realpath(folder).startswith("/work/"):
        sys.stderr.write(USAGE)
        return 2
    done, failed = [], []
    for handle in argv:
        try:
            done.append(get(handle, folder))
        except (BrokerError, OSError, ValueError) as exc:
            failed.append(f"{handle}: {exc}")
    print(json.dumps({"copied": done, **({"not_copied": failed} if failed else {}),
                      "note": "plx-give <path> keeps an edited copy as that file's next "
                              "version"}, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
