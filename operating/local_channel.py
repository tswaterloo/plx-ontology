"""The session's own app tools, reachable from the Ask workspace's shell (owner 12-08: the
notebook from the shell, with the same rules as the session tool).

An Ask session's app tools (``agent_session.LocalTool``: ``plx.notes``, bound by the app to
the session's reader) are answered by the tool gate in the app's process; the workspace's
broker lives in the session host, another process (``operating.ask_shell``). The gate opens
one ``LocalChannel`` per session for the tools of ``SHELL_TOOLS`` the session has: a Unix
socket in a private directory (0700, the socket 0600; never bound into the sandbox) whose path
it tells its primary host once the client has the tool list (``host_peers.LOCAL_METHOD``; a
client's message of that method is never forwarded). The host's broker sends one request per
call (``call``): the tool's name, its arguments and the session's own reads the workspace made
(``reads``: the plx.sql results its broker produced, as tool-call events), and the gate answers
it with the tool itself, ``call(arguments, seen)`` for a tool that ``sees_results`` (the
session's host reads so far plus those reads), exactly as the model's own call is answered:
the same reader, the same evidence rule, the same refusals. Any other tool name is refused by
name (fail closed). The channel is removed with the gate."""
from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

_LOG = logging.getLogger("operating.local_channel")

# the session's app tools a workspace may call (one definition: the gate opens a channel for
# these, the broker brokers these); anything else stays the model's own call only
SHELL_TOOLS = ("plx.notes", "plx.give_files", "plx.file")
# the files a workspace command gave the person (``plx-give``), kept by the app for them
# (``operator_api.file_build.give``): a tool only the session's host calls (the sandbox's
# broker never brokers it, ``ask_shell.BROKERED``; the model is never shown it,
# ``agent_session.LocalTool.shell_only``)
GIVE_TOOL = "plx.give_files"
# a file the person may read, its bytes for the workspace (``plx-file``:
# ``operator_api.file_build.fetch``, through their own door): brokered for the sandbox,
# never shown to the model (``agent_session.LocalTool.shell_only``)
FILE_TOOL = "plx.file"
# one request line (a note's text and evidence): memory protection of the app process
REQUEST_BYTES = 1 << 20


class LocalChannel:
    """One session's channel (see the module docstring). ``tools``: the session's local
    tools by name (only those of ``SHELL_TOOLS`` are served); ``seen``: the session's host
    reads so far, as the gate keeps them for a tool that ``sees_results``."""

    def __init__(self, tools: Mapping[str, Any], seen: Callable[[], Sequence[Any]]) -> None:
        self.tools = {n: t for n, t in tools.items() if n in SHELL_TOOLS}
        self._seen = seen
        self._dir = Path(tempfile.mkdtemp(prefix="plx-local-"))  # tmp-lint: AF_UNIX socket path limit, 0700 private dir removed in close()
        os.chmod(self._dir, 0o700)
        self.path = self._dir / "local.sock"
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self._sock.listen(16)
        self._closed = False
        threading.Thread(target=self._serve, name="plx-local-channel", daemon=True).start()

    @classmethod
    def for_session(cls, tools: Mapping[str, Any], seen: Callable[[], Sequence[Any]]
                    ) -> Optional["LocalChannel"]:
        """A channel when the session has any of ``SHELL_TOOLS``, else None; one that
        cannot be opened is logged and None (the shell then says the tool is not here)."""
        if not any(n in SHELL_TOOLS for n in tools):
            return None
        try:
            return cls(tools, seen)
        except OSError as exc:
            _LOG.warning(json.dumps({"local_channel_unopened": type(exc).__name__}))
            return None

    def notice(self) -> dict[str, Any]:
        from operating import host_peers
        return {"jsonrpc": "2.0", "method": host_peers.LOCAL_METHOD,
                "params": {"socket": str(self.path), "tools": sorted(self.tools)}}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass   # already closed with the gate
        shutil.rmtree(self._dir, ignore_errors=True)

    def _serve(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True,
                             name="plx-local-request").start()

    def _one(self, conn: socket.socket) -> None:
        with conn:
            buf = bytearray()
            while b"\n" not in buf:
                chunk = conn.recv(1 << 16)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > REQUEST_BYTES:
                    _send(conn, {"ok": False, "error": "request_too_large",
                                 "detail": f"one request is at most {REQUEST_BYTES} bytes"})
                    return
            try:
                request = json.loads(bytes(buf).split(b"\n", 1)[0])
            except ValueError:
                _send(conn, {"ok": False, "error": "unreadable_request"})
                return
            _send(conn, self.answer(request))

    def answer(self, request: Any) -> dict[str, Any]:
        """The reply to one request (``call``'s): the tool's own value, or a refusal said."""
        if not isinstance(request, dict):
            return {"ok": False, "error": "unreadable_request"}
        name, args, reads = request.get("tool"), request.get("arguments"), request.get("reads")
        tool = self.tools.get(name) if isinstance(name, str) else None
        if tool is None:
            return {"ok": False, "error": "unknown_tool",
                    "detail": "the workspace reaches " + ", ".join(sorted(self.tools))
                    + " of this session's own tools"}
        if not isinstance(args, dict):
            return {"ok": False, "error": "unreadable_request", "detail": "arguments: object"}
        if not isinstance(reads, list) or not all(isinstance(r, Mapping) for r in reads):
            return {"ok": False, "error": "unreadable_request", "detail": "reads: events"}
        try:
            if getattr(tool, "sees_results", False):
                value = tool.call(dict(args), [*self._seen(), *reads])
            else:
                value = tool.call(dict(args))
        except Exception as exc:  # noqa: BLE001 - said by type, as the gate says a local tool's
            _LOG.warning(json.dumps({"local_channel_tool_failed": name,
                                     "kind": type(exc).__name__}))
            return {"ok": False, "error": "local_tool_failed", "detail": type(exc).__name__}
        return {"ok": True, "result": value}


def _send(conn: socket.socket, reply: Mapping[str, Any]) -> None:
    try:
        conn.sendall(json.dumps(reply, ensure_ascii=False, default=str).encode("utf-8") + b"\n")
    except OSError:
        pass   # the host's broker went away before the reply: nothing waits for it


def call(path: str, name: str, arguments: Mapping[str, Any],
         reads: Sequence[Mapping[str, Any]] = ()) -> Any:
    """One call through the session's channel at ``path`` (the host's side); the tool's
    value, or ``RuntimeError`` saying why it was not answered."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(path)
        s.sendall(json.dumps({"tool": name, "arguments": dict(arguments),
                              "reads": list(reads)}, ensure_ascii=False,
                             default=str).encode("utf-8") + b"\n")
        buf = bytearray()
        while not buf.endswith(b"\n"):
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            buf += chunk
    if not buf:
        raise RuntimeError("local_channel_closed: the session's app did not answer")
    reply = json.loads(bytes(buf))
    if not reply.get("ok"):
        raise RuntimeError(f"{reply.get('error')}: {reply.get('detail') or ''}".rstrip(": "))
    return reply.get("result")


__all__ = ["FILE_TOOL", "GIVE_TOOL", "LocalChannel", "SHELL_TOOLS", "call"]
