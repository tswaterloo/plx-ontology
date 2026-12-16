"""The Ask workspace's runner (``operating/ask_shell.py``): the sandbox's first process.

It reads one JSON line per command from the host (fd 0), runs it as ``bash -c`` in /work (its
own process group, every process of it ended when bash ends), and answers one JSON line (fd 1):
exit code, the first ``PLX_SHOWN_BYTES`` of each stream, each stream's whole size, and where it
is kept. A stream is kept whole under /work/.plx/out up to ``PLX_OUT_BYTES``; past that it is
counted, not kept, and the answer says so. /work is the session's size-capped tmpfs: a full
workspace stops the write that filled it (ENOSPC), said in the answer. The pictures the command
asked to show the model (``plx-show`` / ``plx-look``: ``SHOW``) go with the answer, each read
whole, or why not. The files the command gave the person (``plx-give``: ``GIVE``) and the
pages it asked to look at (``plx-look`` of a page: ``look``) are listed
with the answer (``give``: path, name and size, or why not); the host then reads each one in
pieces (a ``{"read": path, "offset": n}`` line, answered ``READ_BYTES`` at a time), only a
file the last command gave. The host writes back only what it drew of a page the command
asked to look at (a ``{"write": path, "data": ..., "offset": n}`` line, under ``LOOK_DIR``),
so the screenshot is a file of the workspace like any page ``plx-look`` draws. Standard
library only."""
from __future__ import annotations

import base64
import errno
import json
import os
import selectors
import signal
import subprocess
import sys
import time

OUT_DIR = "/work/.plx/out"
SHOW = "/work/.plx/show.jsonl"   # written by plx_look.show
SHOW_BYTES = 64 << 20             # one picture sent to the host (the protocol's memory)
GIVE = "/work/.plx/give.jsonl"   # written by plx_give
READ_BYTES = 8 << 20              # one piece of a given file sent to the host (protocol memory)
_GIVEN: set = set()               # the files the last command gave (the only ones read out)
LOOK_DIR = "/work/.plx/look"      # what plx-look drew (a page's screenshot written back here)
GRACE_SECONDS = 2.0   # after bash ends: what its ended processes already wrote is read


def _stream(fd: int, path: str, shown: int, cap: int) -> dict:
    return {"fd": fd, "path": path, "head": bytearray(), "bytes": 0, "kept": 0, "shown": shown,
            "cap": cap, "file": None, "full": None}


def _take(s: dict, chunk: bytes) -> None:
    s["bytes"] += len(chunk)
    room = s["shown"] - len(s["head"])
    if room > 0:
        s["head"] += chunk[:room]
    if s["full"] is not None:
        return
    keep = chunk[:max(0, s["cap"] - s["kept"])]
    if not keep:
        return
    try:
        if s["file"] is None:
            s["file"] = open(s["path"], "wb", buffering=0)   # nothing held back to fail later
        view = memoryview(keep)
        while view:
            wrote = s["file"].write(view)
            s["kept"] += wrote
            view = view[wrote:]
    except OSError as exc:
        s["full"] = ("the workspace is full" if exc.errno in (errno.ENOSPC, errno.EFBIG)
                     else f"could not keep it: {exc.strerror}")


def pictures() -> list:
    """The pictures this command asked to show (``SHOW``): path, parts and the bytes
    (base64), or why not."""
    try:
        with open(SHOW, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            want = json.loads(line)
            path = os.path.realpath(str(want["path"]))
            parts = [int(p) for p in want.get("parts") or []]
        except (ValueError, KeyError, TypeError):
            out.append({"path": None, "why": "an unreadable show request"})
            continue
        item = {"path": path, "parts": parts}
        if not path.startswith("/work/"):
            item["why"] = "only a picture in /work is shown"
        else:
            try:
                size = os.path.getsize(path)
                if size > SHOW_BYTES:
                    item["why"] = f"{size} bytes: larger than {SHOW_BYTES} bytes; draw it smaller"
                else:
                    with open(path, "rb") as fh:
                        item["data"] = base64.b64encode(fh.read()).decode("ascii")
            except OSError as exc:
                item["why"] = f"could not be read: {exc.strerror}"
        out.append(item)
    return out


def given() -> list:
    """The files this command gave the person (``GIVE``), each once: path, name and size,
    or why it is not given."""
    _GIVEN.clear()
    try:
        with open(GIVE, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return []
    out, seen = [], set()
    for line in lines:
        try:
            asked = json.loads(line)
            path = os.path.realpath(str(asked["path"]))
            look = asked.get("look") is True   # a page to run and show, never kept (plx_look)
        except (ValueError, KeyError, TypeError, AttributeError):
            out.append({"path": None, "why": "an unreadable give request"})
            continue
        older = asked.get("version_of")
        if (path, look) in seen:
            continue
        seen.add((path, look))
        if not path.startswith("/work/") or (path.startswith("/work/.plx/")
                                             and not path.startswith(LOOK_DIR + "/")):
            out.append({"path": path, "why": "only a file made in /work is given"})
        elif not os.path.isfile(path):
            out.append({"path": path, "why": "no such file (now)"})
        else:
            _GIVEN.add(path)
            out.append({"path": path, "name": os.path.basename(path),
                        "size": os.path.getsize(path), **({"look": True} if look else {}),
                        **({"version_of": older} if isinstance(older, str) else {})})
    return out


def write(path: object, data: object, offset: object) -> dict:
    """One piece of what the host drew of a page the command looked at, written at
    ``offset`` of ``path`` (0: a new file); only under ``LOOK_DIR``."""
    if not isinstance(path, str) or os.path.realpath(path) != path \
            or not path.startswith(LOOK_DIR + "/"):
        return {"write": path, "why": f"only a picture drawn under {LOOK_DIR} is written"}
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 \
            or not isinstance(data, str):
        return {"write": path, "why": "offset: a whole number from 0; data: base64"}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "r+b" if offset else "wb") as fh:
            fh.seek(offset)
            fh.write(base64.b64decode(data))
    except (OSError, ValueError) as exc:
        return {"write": path, "why": f"could not be written: {exc}"}
    return {"write": path, "offset": offset}


def read(path: object, offset: object) -> dict:
    """One piece of a file the last command gave (``READ_BYTES`` from ``offset``)."""
    if not isinstance(path, str) or path not in _GIVEN:
        return {"read": path, "why": "not a file the last command gave"}
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return {"read": path, "why": "offset: a whole number from 0"}
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(READ_BYTES)
            more = bool(fh.read(1))
    except OSError as exc:
        return {"read": path, "why": f"could not be read: {exc.strerror}"}
    return {"read": path, "offset": offset, "data": base64.b64encode(data).decode("ascii"),
            "eof": not more}


def run(n: int, command: str, shown: int, cap: int) -> dict:
    _GIVEN.clear()
    for done in (SHOW, GIVE):
        try:
            os.makedirs(OUT_DIR, exist_ok=True)
            os.unlink(done)
        except OSError:
            pass   # none asked yet, or a full workspace: each stream says it could not be kept
    child = subprocess.Popen(["/usr/bin/bash", "-c", command], cwd="/work",
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True)
    streams = {"stdout": _stream(child.stdout.fileno(), f"{OUT_DIR}/{n}.stdout", shown, cap),
               "stderr": _stream(child.stderr.fileno(), f"{OUT_DIR}/{n}.stderr", shown, cap)}
    sel = selectors.DefaultSelector()
    for name, s in streams.items():
        sel.register(s["fd"], selectors.EVENT_READ, name)
    ended_at = None
    while sel.get_map():
        if ended_at is None and child.poll() is not None:
            ended_at = time.monotonic()
            _end_group(child.pid)
        if ended_at is not None and time.monotonic() - ended_at > GRACE_SECONDS:
            break   # a process that left the group still holds the pipe: not waited for
        for key, _ in sel.select(0.2):
            chunk = os.read(key.fd, 1 << 16)
            if not chunk:
                sel.unregister(key.fd)
                continue
            _take(streams[key.data], chunk)
    code = child.wait()
    _end_group(child.pid)
    out: dict = {"n": n, "exit_code": code}
    for name, s in streams.items():
        if s["file"] is not None:
            try:
                s["file"].close()
            except OSError as exc:
                s["full"] = s["full"] or f"could not keep it: {exc.strerror}"
        out[name] = {"head": s["head"].decode("utf-8", "replace"), "bytes": s["bytes"],
                     "kept_bytes": s["kept"], "file": s["path"] if s["kept"] else None,
                     **({"not_kept": s["full"]} if s["full"] else {})}
    asked = pictures()
    if asked:
        out["show"] = asked
    gave = given()
    if gave:
        out["give"] = gave
    return out


def _end_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass   # the group has already ended


def main() -> int:
    shown = int(os.environ.get("PLX_SHOWN_BYTES", "480000"))
    cap = int(os.environ.get("PLX_OUT_BYTES", str(50 << 20)))
    # the protocol's two pipes stay with the runner, never with a command
    proto_in = os.fdopen(os.dup(0), "rb")
    proto_out = os.fdopen(os.dup(1), "wb")
    null = os.open("/dev/null", os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    for line in proto_in:
        try:
            req = json.loads(line)
            reply = (read(req["read"], req.get("offset")) if "read" in req
                     else write(req["write"], req.get("data"), req.get("offset"))
                     if "write" in req
                     else run(int(req["n"]), str(req["command"]), shown, cap))
        except Exception as exc:  # noqa: BLE001 - said to the host, which says it to the model
            reply = {"n": None, "runner_error": f"{type(exc).__name__}: {exc}"}
        proto_out.write(json.dumps(reply).encode("utf-8") + b"\n")
        proto_out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
