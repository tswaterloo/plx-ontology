"""A caller's side of the crypto service: a pool of persistent Unix-socket connections, each
carrying many requests; values come back in the binary form (``server.pack_values``). A refusal
is ``ServiceRefused`` with the service's code; no socket answering is ``ServiceUnavailable``
(reads fail closed: nothing is shown in place of a value)."""
from __future__ import annotations

import json
import queue
import socket
from typing import Any, Mapping, Optional, Sequence

from operating.crypto_service.server import read_frame, send_frame, unpack_values

SOCKET_TIMEOUT_S = 60.0   # a hung socket is the one bound a read may have (guardrail 1)


class ServiceUnavailable(RuntimeError):
    pass


class ServiceRefused(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


class CryptoClient:
    def __init__(self, path: str, timeout: float = SOCKET_TIMEOUT_S):
        self.path, self.timeout = path, timeout
        self._idle: "queue.LifoQueue[socket.socket]" = queue.LifoQueue()

    def _connect(self) -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.path)
        return s

    def _exchange(self, request: Mapping[str, Any], binary: bool
                  ) -> tuple[dict[str, Any], Optional[bytes]]:
        for attempt in (0, 1):   # a pooled connection the service closed: one fresh retry
            try:
                s = self._idle.get_nowait()
                fresh = False
            except queue.Empty:
                s, fresh = None, True
            try:
                if s is None:
                    s = self._connect()
                send_frame(s, request)
                got = json.loads(read_frame(s))
                payload = read_frame(s) if binary and got.get("ok") and "layout" in got else None
            except (OSError, ConnectionError, ValueError) as error:
                if s is not None:
                    s.close()
                if fresh or attempt:
                    raise ServiceUnavailable(f"crypto service: {type(error).__name__}") from None
                continue
            self._idle.put(s)
            return got, payload
        raise ServiceUnavailable("crypto service: no connection")

    def call(self, request: Mapping[str, Any]) -> dict[str, Any]:
        got, _ = self._exchange(request, False)
        if not got.get("ok"):
            raise ServiceRefused(str(got.get("error")), str(got.get("message") or ""))
        return got

    def call_binary(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """The answer with ``values`` as bytes (one column: {key: bytes}; several: {column:
        {key: bytes}})."""
        got, payload = self._exchange({**request, "binary": True}, True)
        if not got.get("ok"):
            raise ServiceRefused(str(got.get("error")), str(got.get("message") or ""))
        got["values"] = unpack_values(got, payload or b"") if "layout" in got else {}
        return got

    def open_batch(self, who: Any, groups: Sequence[Mapping[str, Any]], purpose: str,
                   why: str) -> dict[str, Any]:
        """Every sealed field of a page or an Ask read in one round trip. ``who``: an Entra
        token (str), or {"token": ...} / {"session": {"oid", "name"}} (``reads``)."""
        ident = {"token": who} if isinstance(who, str) else dict(who)
        return self.call_binary({"op": "open_batch", **ident, "groups": list(groups),
                                 "purpose": purpose, "why": why})

    def close(self) -> None:
        while True:
            try:
                self._idle.get_nowait().close()
            except queue.Empty:
                return
