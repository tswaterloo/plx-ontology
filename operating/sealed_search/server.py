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
Ops: ``dense``, ``bm25`` (the retrievers' arguments), ``status``. With ``--follow-dsn`` the
index is kept current by delta segments (``delta``): chunk answers come after a catch-up that
started after the request arrived, and say ``behind`` when that failed. A peer whose uid is not allowed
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

MCL_CURRENT, MCL_FUTURE, MCL_ONFAULT = 1, 2, 4
PR_SET_DUMPABLE = 4
MAX_REQUEST = 64 << 20


class HardeningError(RuntimeError):
    pass


def swap_forbidden(path: str = "/proc/self/cgroup") -> bool:
    """This process's cgroup may not swap at all (``memory.swap.max`` is 0: systemd's
    ``MemorySwapMax=0``): then no page of it can reach a swap device, locked or not."""
    try:
        with open(path) as f:
            rel = next(l.split(":", 2)[2].strip() for l in f if l.startswith("0::"))
        with open(f"/sys/fs/cgroup{rel}/memory.swap.max") as f:
            return f.read().strip() == "0"
    except (OSError, StopIteration, IndexError):
        return False


def harden(allow_unlocked: bool = False, defer_lock: bool = False) -> dict[str, Any]:
    """No core dumps, not dumpable, and memory locked (``mlockall``) before anything is
    opened. ``defer_lock``: only while the process's cgroup may not swap (``swap_forbidden``):
    locking is proven possible now and done after the load (``lock_all``), so the load's
    freed scratch can go back to the system (locked pages cannot be trimmed: 1 GB stayed held
    on the box, 2026-12-11)."""
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise HardeningError(f"prctl(PR_SET_DUMPABLE) failed: errno {ctypes.get_errno()}")
    # MCL_ONFAULT: what is resident is locked, what becomes resident is locked as it does; a
    # reserved, untouched page is not faulted in to lock it (that took 680 MB at start)
    locked = libc.mlockall(MCL_CURRENT | MCL_ONFAULT | (0 if defer_lock else MCL_FUTURE)) == 0
    if not locked:
        err = ctypes.get_errno()
        if not allow_unlocked:
            raise HardeningError(
                f"mlockall failed (errno {err}: {os.strerror(err)}); raise LimitMEMLOCK above the "
                "index size. Not starting: decrypted pages could reach swap")
    elif defer_lock:
        libc.munlockall()
    return {"memory_locked": locked and not defer_lock, "lock_after_load": defer_lock and locked,
            "core_dumps": False, "dumpable": False}


def lock_all(allow_unlocked: bool = False) -> bool:
    """``mlockall`` of every page now and later (after a deferred load)."""
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    # MCL_ONFAULT: every page that is or becomes resident is locked, but a reserved and never
    # touched one (thread stacks, malloc's heap reserve) is not faulted in to lock it (that
    # populated 1 GB more on the box, 2026-12-11)
    if libc.mlockall(MCL_CURRENT | MCL_FUTURE | MCL_ONFAULT) == 0:
        return True
    if not allow_unlocked:
        err = ctypes.get_errno()
        raise HardeningError(f"mlockall after the load failed (errno {err}: {os.strerror(err)})")
    return False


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


def _caught_up(follower: Any, arrived: float) -> Optional[dict[str, Any]]:
    """Catch up (``delta.Follower.ensure``) before answering; the ``behind`` note when that
    failed (the answer says so), None when current."""
    if follower is None:
        return None
    try:
        follower.ensure(arrived)
    except Exception:  # noqa: BLE001 - logged and kept by the follower; the answer says it
        return follower.behind() or {"reason": "catch-up failed"}
    return None


def answer(index: Any, request: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
    from contextlib import nullcontext
    from operating.sealed_search.index import IndexInputError
    arrived = time.monotonic()
    op = request.get("op")
    follower = getattr(index, "follower", None)
    rw = getattr(index, "rw", None)
    behind = None
    try:
        if op == "status":
            out = {"ok": True, **status}
            if follower is not None:
                out["delta"] = dict(follower.status)
                out["cutoff"] = getattr(index, "cutoff", None)
            return out
        if op in ("dense", "bm25", "fuzzy"):
            # no reader rechecks chunks past the cut-off: answered after a catch-up that
            # started after this request arrived (operating/sealed_search/delta.py)
            behind = _caught_up(follower, arrived)
        hold = rw.read() if rw is not None and op in ("dense", "bm25", "fuzzy") else nullcontext()
        if op == "dense":
            with hold:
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
            version = request.get("version")
            if version is not None and str(version) != words.as_of["version"]:
                # the reader reads another data version: catch up first (its statement is
                # exact either way; a current answer is the fast one)
                _caught_up(follower, arrived)
                words = getattr(index, "cell_words", words)
            return words.answer(request)
        elif op == "fuzzy":
            with hold:
                rows = index.fuzzy_terms(request["scope"], request["terms"], request["limit"])
        elif op == "bm25":
            with hold:
                rows = index.bm25(request["scope"], request["lexemes"], request["limit"])
        else:
            return {"ok": False, "error": "UnknownOp", "message": f"unknown op {op!r}"}
    except (IndexInputError, KeyError, TypeError, ValueError) as exc:
        return {"ok": False, "error": "IndexInputError", "message": str(exc)[:300]}
    out = {"ok": True, "rows": [[c, s] for c, s in rows]}
    if behind is not None:
        out["behind"] = behind
    return out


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
          aux: Optional[Path] = None, aux_keyring: Any = None,
          follow: Optional[Any] = None, pack: Optional[Any] = None,
          interval: Optional[float] = None, words_only: bool = False) -> None:
    """``follow``: a function giving a new connection to the database the index was built
    from: the delta segments (``delta.Follower``; ``pack`` the reader key pack for the cells'
    words) catch up once before the socket is bound, then every ``interval`` seconds and
    before each chunk request."""
    from operating.sealed_search.index import SealedIndex
    started = time.time()
    defer = swap_forbidden()
    hardening = harden(allow_unlocked, defer_lock=defer)
    index = SealedIndex.load(directory, keyring, words_only=words_only)
    if aux is not None:
        from operating.sealed_search import aux as aux_mod
        index.entity_index, index.candidate_index = aux_mod.load(aux, aux_keyring)
        index.cell_words = aux_mod.load_cell_words(aux, aux_keyring)
    if follow is not None:
        from operating.sealed_search import delta
        index.follower = delta.Follower(index, follow, pack=pack,
                                        interval=interval or delta.INTERVAL_S)
        index._docs_of([])   # the chunk ids' hash made now (about 160 MB), not on a request
        index.follower.ensure()   # current before any request (a failure stops the start)
        index.follower.start()
    import gc
    gc.collect()
    release_free_heap()
    if defer and hardening["lock_after_load"]:
        hardening["memory_locked"] = lock_all(allow_unlocked)
    status = {"index_id": index.index_id, "n_docs": index.n_docs, "loaded_at": time.time(),
              "words_only": bool(getattr(index, "words_only", False)),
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


def available_gb(path: Optional[str] = None, arcstats: Optional[str] = None
                 ) -> Optional[float]:
    """The host's available memory in GB, as ``operating.host_memory`` defines it (the one
    definition: ``MemAvailable`` plus the ZFS ARC above its floor, which the ARC gives back on
    demand); None when ``MemAvailable`` cannot be read (the guard then refuses or waits)."""
    from operating import host_memory
    try:
        got, _parts = host_memory.read(path or host_memory.MEMINFO,
                                       arcstats or host_memory.ARCSTATS)
    except (OSError, ValueError):
        return None
    return None if got is None else got / (1 << 30)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="the sealed search process")
    ap.add_argument("--dir", required=True)
    ap.add_argument("--socket", required=True)
    ap.add_argument("--allowed-uid", type=int, action="append", default=[])
    ap.add_argument("--allowed-user", action="append", default=[],
                    help="a user name allowed to query (besides --allowed-uid); unknown: refused")
    ap.add_argument("--aux", help="entity names + ILIKE candidates artifact (aux.py)")
    ap.add_argument("--dev-key-file", help="test provider (PLX_CRYPTO_LOCAL_DEV=1); KMS otherwise")
    ap.add_argument("--allow-unlocked", action="store_true",
                    help="tests only: start even when mlockall fails (reported in status)")
    ap.add_argument("--follow-dsn", help="keep current from this database (delta segments); "
                    "'default': the API's database (PLX_PG_DSN)")
    ap.add_argument("--static", action="store_true",
                    help="tests and copies nothing writes only: serve the build as it is "
                         "(a live database needs --follow-dsn: rows written after the build "
                         "would be missed)")
    ap.add_argument("--follow-every", type=float, help="seconds between catch-ups (60)")
    ap.add_argument("--min-available-gb", type=float,
                    help="refuse to load (exit 4) while the host's MemAvailable is under this: "
                         "the index is locked in memory and cannot be reclaimed")
    ap.add_argument("--wait-available", type=float, default=0.0,
                    help="seconds to wait for --min-available-gb before refusing (exit 4); "
                         "the start's timeout is extended while it waits (0: refuse at once)")
    ap.add_argument("--wait-poll", type=float, default=30.0,
                    help="seconds between two looks at MemAvailable while waiting")
    ap.add_argument("--meminfo", help="tests only: a meminfo file")
    ap.add_argument("--arcstats", help="tests only: a ZFS arcstats file")
    ap.add_argument("--words-only", action="store_true",
                    help="serve the word list alone: headers, sign bits and vectors not opened")
    args = ap.parse_args(argv)
    if args.min_available_gb is not None:
        # a start (a deploy, the nightly build, a host install) waits for the memory instead
        # of failing: 12-19 01:51 UTC its 3rd start in 3 h gave up for good (start-limit-hit)
        # and exact word search fell back to the database for 40 min
        have = available_gb(args.meminfo, args.arcstats)
        until = time.monotonic() + max(0.0, args.wait_available)
        while (have is None or have < args.min_available_gb) and time.monotonic() < until:
            print(f"sealed search: MemAvailable {have} GB is under --min-available-gb "
                  f"{args.min_available_gb}: waiting", file=sys.stderr, flush=True)
            sd_notify(f"EXTEND_TIMEOUT_USEC={int((args.wait_poll + 60) * 1e6)}\n"
                      f"STATUS=waiting for {args.min_available_gb:g} GB of memory (has {have})")
            time.sleep(args.wait_poll)
            have = available_gb(args.meminfo, args.arcstats)
        if have is None or have < args.min_available_gb:
            print(f"sealed search: MemAvailable {have} GB is under --min-available-gb "
                  f"{args.min_available_gb}: not loading (the index would be locked in a box "
                  "that cannot spare it)", file=sys.stderr, flush=True)
            return 4
    import pwd
    for name in args.allowed_user:
        try:
            args.allowed_uid.append(pwd.getpwnam(name).pw_uid)
        except KeyError:
            print(f"sealed search: --allowed-user {name!r} is no user on this host",
                  file=sys.stderr, flush=True)
            return 3
    follow = pack = None
    if not args.follow_dsn and not args.static:
        print("sealed search: no --follow-dsn: an index that does not follow its database "
              "misses every row written after its build (use --static only for a copy nothing "
              "writes)", file=sys.stderr, flush=True)
        return 3
    if args.follow_dsn:
        import psycopg
        # "default": the database the API reads (PLX_PG_DSN, operating.pg.config.dsn)
        if args.follow_dsn == "default":
            from operating.pg import config as pg_config
            dsn = pg_config.dsn()
        else:
            dsn = args.follow_dsn
        # a hung connect is the one bound (guardrail 1): the catch-up then fails, said
        follow = lambda: psycopg.connect(dsn, autocommit=True, connect_timeout=10,  # noqa: E731
                                         options="-c default_transaction_read_only=on")
        if args.aux:   # the cells' words are read opened: the reader key pack of every scope
            from operating.crypto import comms_keys
            pack = comms_keys.runtime().reader_pack   # asked again as scopes appear
    from operating.sealed_search.build import keyring_for
    keyring = keyring_for(Path(args.dir), args.dev_key_file)
    try:
        serve(Path(args.dir), Path(args.socket), keyring,
              allowed_uids=set(args.allowed_uid) or {os.getuid()},
              allow_unlocked=args.allow_unlocked,
              aux=Path(args.aux) if args.aux else None,
              aux_keyring=keyring_for(Path(args.aux), args.dev_key_file) if args.aux else None,
              follow=follow, pack=pack, interval=args.follow_every,
              words_only=args.words_only,
              ready=lambda s: print(json.dumps({"ready": True, **{k: s[k] for k in (
                  "index_id", "load_seconds", "memory_locked")}}), flush=True))
    except HardeningError as exc:
        print(f"sealed search: {exc}", file=sys.stderr, flush=True)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
