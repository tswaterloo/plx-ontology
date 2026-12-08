"""The Ask workspace's runner (``operating/ask_shell.py``): the sandbox's first process.

It reads one JSON line per command from the host (fd 0), runs it as ``bash -c`` in /work (its
own process group, every process of it ended when bash ends), and answers one JSON line (fd 1):
exit code, the first ``PLX_SHOWN_BYTES`` of each stream, each stream's whole size, and where it
is kept. A stream is kept whole under /work/.plx/out up to ``PLX_OUT_BYTES``; past that it is
counted, not kept, and the answer says so. /work is the session's size-capped tmpfs: a full
workspace stops the write that filled it (ENOSPC), said in the answer. Standard library only."""
from __future__ import annotations

import errno
import json
import os
import selectors
import signal
import subprocess
import sys
import time

OUT_DIR = "/work/.plx/out"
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


def run(n: int, command: str, shown: int, cap: int) -> dict:
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
    except OSError:
        pass   # a full workspace: each stream says it could not be kept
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
            reply = run(int(req["n"]), str(req["command"]), shown, cap)
        except Exception as exc:  # noqa: BLE001 - said to the host, which says it to the model
            reply = {"n": None, "runner_error": f"{type(exc).__name__}: {exc}"}
        proto_out.write(json.dumps(reply).encode("utf-8") + b"\n")
        proto_out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
