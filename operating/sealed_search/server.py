"""The sealed search process: the one place the index is readable.

    python3 -m operating.sealed_search.server --dir <index> --socket <path> [--allowed-uid N]...

Order of start, so no user read ever waits on a half-loaded index:
1. harden the process: ``mlockall(MCL_CURRENT | MCL_FUTURE)`` (no decrypted page can reach swap;
   refused to start when the lock fails, unless ``--allow-unlocked``, a test-only flag that the
   status then reports), ``PR_SET_DUMPABLE 0`` and ``RLIMIT_CORE 0`` (no core dump, no ptrace by
   other processes of the same user);
2. unwrap the build's one data key (KMS in production) and open every sealed array in memory;
   the key lives only in this process (the key ring's cache, ``DataKey``), never on disk;
3. only then bind the socket (a client finds no socket, or the old process's, until the index is
   whole) and tell systemd READY (``NOTIFY_SOCKET``).

Protocol: one request per connection, 4-byte big-endian length + JSON, the same for the answer.
Ops: ``dense``, ``bm25`` (the retrievers' arguments), ``status``. A peer whose uid is not allowed
(``SO_PEERCRED``) is refused before reading. Errors are typed answers ({"ok": false, "error"}),
never an empty list.

Restarts without a gap: start the new process on the standby socket, wait for its READY, stop the
old one; clients try their sockets in order (``client.SocketClient``). An example unit is in
``plx-sealed-search.service.example`` (not installed by any deploy step).
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import os
from pathlib import Path
import resource
import socket
import socketserver
import struct
import sys
import time
from typing import Any, Optional

MCL_CURRENT, MCL_FUTURE = 1, 2
PR_SET_DUMPABLE = 4
MAX_REQUEST = 64 << 20


class HardeningError(RuntimeError):
    pass


def harden(allow_unlocked: bool = False) -> dict[str, Any]:
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise HardeningError(f"prctl(PR_SET_DUMPABLE) failed: errno {ctypes.get_errno()}")
    locked = libc.mlockall(MCL_CURRENT | MCL_FUTURE) == 0
    if not locked:
        err = ctypes.get_errno()
        if not allow_unlocked:
            raise HardeningError(
                f"mlockall failed (errno {err}: {os.strerror(err)}); raise LimitMEMLOCK above the "
                "index size. Not starting: decrypted pages could reach swap")
    return {"memory_locked": locked, "core_dumps": False, "dumpable": False}


def release_free_heap() -> None:
    """Give the heap that loading freed back to the system (glibc malloc_trim), so the process
    holds what the index holds and not the load's scratch."""
    libc = ctypes.CDLL(ctypes.util.find_library("c"))
    if hasattr(libc, "malloc_trim"):
        libc.malloc_trim(0)


def _read_frame(sock: socket.socket) -> bytes:
    head = _recv(sock, 4)
    (size,) = struct.unpack(">I", head)
    if size > MAX_REQUEST:
        raise ValueError("request too large")
    return _recv(sock, size)


def _recv(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        part = sock.recv(n - len(buf))
        if not part:
            raise ConnectionError("peer closed")
        buf += part
    return bytes(buf)


def send_frame(sock: socket.socket, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sock.sendall(struct.pack(">I", len(body)) + body)


def peer_uid(sock: socket.socket) -> int:
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def answer(index: Any, request: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
    from operating.sealed_search.index import IndexInputError
    op = request.get("op")
    try:
        if op == "status":
            return {"ok": True, **status}
        if op == "dense":
            rows = index.dense(request["scope"], request["vectors"], request["model"],
                               request["limit"])
        elif op == "candidates":
            cands = getattr(index, "candidate_index", None)
            if cands is None:
                return {"ok": False, "error": "NoCandidateIndex",
                        "message": "this process holds no candidate index"}
            got = cands.candidates(request["table"], request["column"], request["pattern"],
                                   request.get("escape", "\\"))
            return {"ok": True, **got}
        elif op == "value_words":
            words = getattr(index, "cell_words", None)
            if words is None:
                return {"ok": False, "error": "NoCellWords",
                        "message": "this process holds no sealed value cell words"}
            return words.answer(request)
        elif op == "fuzzy":
            rows = index.fuzzy_terms(request["scope"], request["terms"], request["limit"])
        elif op == "bm25":
            rows = index.bm25(request["scope"], request["lexemes"], request["limit"])
        else:
            return {"ok": False, "error": "UnknownOp", "message": f"unknown op {op!r}"}
    except (IndexInputError, KeyError, TypeError, ValueError) as exc:
        return {"ok": False, "error": "IndexInputError", "message": str(exc)[:300]}
    return {"ok": True, "rows": [[c, s] for c, s in rows]}


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        srv = self.server
        uid = peer_uid(self.request)
        if srv.allowed_uids and uid not in srv.allowed_uids:   # type: ignore[attr-defined]
            send_frame(self.request, {"ok": False, "error": "PeerRefused",
                                      "message": "this user may not query the search process"})
            return
        try:
            request = json.loads(_read_frame(self.request))
        except (ValueError, ConnectionError) as exc:
            send_frame(self.request, {"ok": False, "error": "BadRequest", "message": str(exc)})
            return
        send_frame(self.request, answer(srv.index, request, srv.status))   # type: ignore[attr-defined]


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def sd_notify(message: str) -> None:
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return
    addr = "\0" + path[1:] if path.startswith("@") else path
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.sendto(message.encode("ascii"), addr)


def serve(directory: Path, sock_path: Path, keyring: Any, *, allowed_uids: set[int],
          allow_unlocked: bool = False, ready: Optional[Any] = None,
          aux: Optional[Path] = None, aux_keyring: Any = None) -> None:
    from operating.sealed_search.index import SealedIndex
    started = time.time()
    hardening = harden(allow_unlocked)
    index = SealedIndex.load(directory, keyring)
    if aux is not None:
        from operating.sealed_search import aux as aux_mod
        index.entity_index, index.candidate_index = aux_mod.load(aux, aux_keyring)
        index.cell_words = aux_mod.load_cell_words(aux, aux_keyring)
    import gc
    gc.collect()
    release_free_heap()
    status = {"index_id": index.index_id, "n_docs": index.n_docs, "loaded_at": time.time(),
              "load_seconds": round(time.time() - started, 1), "memory": index.memory(),
              **hardening}
    if sock_path.exists():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.connect(str(sock_path))
            except OSError:
                sock_path.unlink()    # a stale socket of a dead process: nobody listens on it
            else:
                raise HardeningError(f"{sock_path} is served by a running process; use the "
                                     "other socket for a restart")
    old = os.umask(0o117)
    try:
        server = Server(str(sock_path), _Handler)
    finally:
        os.umask(old)
    server.index, server.status, server.allowed_uids = index, status, allowed_uids  # type: ignore[attr-defined]
    sd_notify("READY=1")
    if ready is not None:
        ready(status)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if sock_path.exists():
            sock_path.unlink()


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="the sealed search process")
    ap.add_argument("--dir", required=True)
    ap.add_argument("--socket", required=True)
    ap.add_argument("--allowed-uid", type=int, action="append", default=[])
    ap.add_argument("--aux", help="entity names + ILIKE candidates artifact (aux.py)")
    ap.add_argument("--dev-key-file", help="test provider (PLX_CRYPTO_LOCAL_DEV=1); KMS otherwise")
    ap.add_argument("--allow-unlocked", action="store_true",
                    help="tests only: start even when mlockall fails (reported in status)")
    args = ap.parse_args(argv)
    from operating.sealed_search.build import keyring_for
    keyring = keyring_for(Path(args.dir), args.dev_key_file)
    try:
        serve(Path(args.dir), Path(args.socket), keyring,
              allowed_uids=set(args.allowed_uid) or {os.getuid()},
              allow_unlocked=args.allow_unlocked,
              aux=Path(args.aux) if args.aux else None,
              aux_keyring=keyring_for(Path(args.aux), args.dev_key_file) if args.aux else None,
              ready=lambda s: print(json.dumps({"ready": True, **{k: s[k] for k in (
                  "index_id", "load_seconds", "memory_locked")}}), flush=True))
    except HardeningError as exc:
        print(f"sealed search: {exc}", file=sys.stderr, flush=True)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
