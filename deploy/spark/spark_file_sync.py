"""200GbE Spark-to-Spark TCP file sync with SHA-256 verification.

Lives under ``deploy/spark/`` (Spark-only infrastructure) so ``operating/`` keeps zero raw
socket imports under the HTTP egress gate (``tests.test_no_write_http_paths``).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import time
from pathlib import Path
from typing import Any, Sequence

TCP_BUF = 4 * 1024 * 1024


def send_file(path: Path, bind_host: str, port: int, *, timeout: float = 300.0) -> dict[str, Any]:
    """Listen on ``(bind_host, port)``, stream ``path`` to one connecting peer, and send its
    SHA-256 digest in a trailing header so the receiver verifies integrity."""
    size = path.stat().st_size
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((bind_host, port))
    srv.listen(1)
    srv.settimeout(timeout)
    actual_port = srv.getsockname()[1]
    print(json.dumps({"listening": bind_host, "port": actual_port, "bytes": size}), flush=True)
    started = time.monotonic()
    h = hashlib.sha256()
    sent = 0
    try:
        conn, addr = srv.accept()
        with conn:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, TCP_BUF)
            conn.sendall(f"{size}\n".encode("ascii"))
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(TCP_BUF)
                    if not chunk:
                        break
                    h.update(chunk)
                    conn.sendall(chunk)
                    sent += len(chunk)
            digest = h.hexdigest()
            conn.sendall(f"{digest}\n".encode("ascii"))
            ack = conn.recv(64).decode("ascii", "replace").strip()
            if ack != "OK":
                raise RuntimeError(f"sync_peer_nack:{ack!r}")
    finally:
        srv.close()
    secs = max(0.001, time.monotonic() - started)
    return {"bytes": sent, "sha256": digest, "seconds": round(secs, 2),
            "mb_s": round(sent / 1e6 / secs, 1), "peer": addr[0]}


def recv_file(host: str, port: int, out_path: Path, *, retries: int = 30) -> dict[str, Any]:
    """Connect to ``send_file`` at ``(host, port)``, stream into ``out_path`` atomically,
    and verify SHA-256."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.recv-{os.getpid()}")
    sock = None
    last_err: Exception | None = None
    for _ in range(retries):
        try:
            sock = socket.create_connection((host, port), timeout=30)
            break
        except OSError as exc:
            last_err = exc
            time.sleep(0.25)
    if sock is None:
        raise RuntimeError(f"sync_connect_failed:{host}:{port}:{last_err}")
    started = time.monotonic()
    h = hashlib.sha256()
    got = 0
    try:
        with sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, TCP_BUF)
            sock.settimeout(300)
            buf = bytearray()
            while b"\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise RuntimeError("sync_eof_header")
                buf.extend(chunk)
            nl = buf.index(b"\n")
            expected = int(buf[:nl].decode("ascii").strip())
            rem = bytes(buf[nl + 1:])
            with open(tmp, "wb") as fh:
                if rem:
                    take = rem[:expected]
                    fh.write(take)
                    h.update(take)
                    got += len(take)
                    tail = rem[len(take):]
                else:
                    tail = b""
                while got < expected:
                    need = min(TCP_BUF, expected - got)
                    chunk = sock.recv(need)
                    if not chunk:
                        raise RuntimeError(f"sync_eof_body:{got}/{expected}")
                    fh.write(chunk)
                    h.update(chunk)
                    got += len(chunk)
            tbuf = bytearray(tail)
            while b"\n" not in tbuf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                tbuf.extend(chunk)
            expected_sha = tbuf.split(b"\n", 1)[0].decode("ascii").strip()
            actual_sha = h.hexdigest()
            if actual_sha != expected_sha:
                sock.sendall(b"BAD_SHA\n")
                raise RuntimeError(f"sync_sha_mismatch:{actual_sha}!={expected_sha}")
            sock.sendall(b"OK\n")
        tmp.replace(out_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    secs = max(0.001, time.monotonic() - started)
    return {"bytes": got, "sha256": actual_sha, "seconds": round(secs, 2),
            "mb_s": round(got / 1e6 / secs, 1), "path": str(out_path)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m deploy.spark.spark_file_sync")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sf = sub.add_parser("send-file")
    sf.add_argument("--file", required=True)
    sf.add_argument("--bind", required=True)
    sf.add_argument("--port", type=int, default=0)
    rf = sub.add_parser("recv-file")
    rf.add_argument("--host", required=True)
    rf.add_argument("--port", type=int, required=True)
    rf.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "send-file":
        print(json.dumps(send_file(Path(args.file), args.bind, args.port)), flush=True)
    else:
        print(json.dumps(recv_file(args.host, args.port, Path(args.out))), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
