"""The egress proxy (security plan v3 L4, step 3): the one way out of the host for the
services the egress firewall holds (``egress_nft.py``: their direct connections to anything
but loopback are dropped in ``enforce`` mode). Standard library only, one process, two
loopback listeners:

* ``services`` (default 127.0.0.1:3128, ``HTTPS_PROXY`` of the services): a CONNECT (or a
  plain-HTTP absolute request) is admitted only to a host on ``allowlist.json`` and port
  443/80. In ``log`` mode (``PLX_EGRESS_MODE=log``) a host off the list is let through and
  logged ``would_deny``; in ``enforce`` it is refused (403) and logged ``deny``.
* ``web`` (default 127.0.0.1:3129, ``PLX_WEB_PROXY``: ``plx.read_web_link`` only, which
  decides at the tool boundary what a session may open, ``operating.taint``): any public host
  on port 443/80; an address that is not public (loopback, private, link-local, CGNAT,
  metadata) is refused after this proxy resolves the name itself (no DNS rebinding past it).

Every connection is one JSON line on stdout (journald): listener, host, port, decision,
why. No request path, query or body is logged (they can carry data).

  python3 deploy/egress/egress_proxy.py [--services 127.0.0.1:3128] [--web 127.0.0.1:3129]
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ALLOWLIST = HERE / "allowlist.json"
PORTS = (443, 80)
HEAD_MOST = 65536
CONNECT_SECONDS = 15


def allowed_hosts(path: Path = ALLOWLIST) -> tuple[str, ...]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log({"event": "allowlist_unreadable", "why": type(exc).__name__})
        return ()   # nothing admitted: fail closed
    return tuple(str(h).lower() for h in data.get("hosts") or () if str(h).strip())


def host_allowed(host: str, hosts: tuple[str, ...]) -> bool:
    host = (host or "").lower().rstrip(".")
    for h in hosts:
        if (h.startswith(".") and (host.endswith(h) or host == h[1:])) or host == h:
            return True
    return False


def public(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if a.version == 4 and a in ipaddress.ip_network("100.64.0.0/10"):
        return False
    return a.is_global and not (a.is_private or a.is_loopback or a.is_link_local
                                or a.is_multicast or a.is_reserved)


def log(entry: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps({"at": round(time.time(), 3), **entry}) + "\n")
    sys.stdout.flush()


async def _pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await r.read(65536)
            if not chunk:
                break
            w.write(chunk)
            await w.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            w.close()
        except OSError:
            pass


class Proxy:
    def __init__(self, listener: str, mode: str, hosts: tuple[str, ...]):
        self.listener, self.mode, self.hosts = listener, mode, hosts

    def decide(self, host: str, port: int) -> tuple[str, str]:
        if port not in PORTS:
            return "deny", f"port {port}"
        if self.listener == "web":
            return "allow", "web reader (public addresses only)"
        if host_allowed(host, self.hosts):
            return "allow", "allowlisted"
        return ("would_deny" if self.mode == "log" else "deny"), "not on the allowlist"

    async def _resolve(self, host: str, port: int) -> list[str]:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return list(dict.fromkeys(i[4][0] for i in infos))

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        host, port, decision = "", 0, "deny"
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            writer.close()
            return
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = line.split(" ")
        method = parts[0] if parts else ""
        target = parts[1] if len(parts) > 1 else ""
        rest = b""
        if method == "CONNECT":
            host, _, p = target.rpartition(":")
            port = int(p) if p.isdigit() else 0
        elif target.startswith("http://"):
            from urllib.parse import urlsplit
            u = urlsplit(target)
            host, port = u.hostname or "", u.port or 80
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            rest = f"{method} {path} {parts[2] if len(parts) > 2 else 'HTTP/1.1'}".encode(
                "latin-1") + head[len(line):]
        else:
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            writer.close()
            return
        host = host.strip("[]")
        decision, why = self.decide(host, port)
        upstream = None
        if decision != "deny":
            try:
                ips = await self._resolve(host, port)
                if self.listener == "web" and not all(public(ip) for ip in ips):
                    decision, why = "deny", "not a public address"
                else:
                    upstream = await asyncio.wait_for(
                        asyncio.open_connection(ips[0], port), CONNECT_SECONDS)
            except (OSError, asyncio.TimeoutError, IndexError) as exc:
                decision, why = "failed", type(exc).__name__
        log({"listener": self.listener, "mode": self.mode, "host": host, "port": port,
             "method": method, "decision": decision, "why": why})
        if upstream is None:
            code = b"403 Forbidden" if decision == "deny" else b"502 Bad Gateway"
            body = json.dumps({"error": "egress_refused" if decision == "deny" else
                               "egress_failed", "host": host, "why": why}).encode()
            writer.write(b"HTTP/1.1 " + code + b"\r\nContent-Type: application/json\r\n"
                         b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                         b"Connection: close\r\n\r\n" + body)
            await writer.drain()
            writer.close()
            return
        ur, uw = upstream
        if method == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        else:
            uw.write(rest)
            await uw.drain()
        await asyncio.gather(_pipe(reader, uw), _pipe(ur, writer))


async def serve(services: str, web: str, mode: str) -> None:
    hosts = allowed_hosts()
    log({"event": "start", "mode": mode, "allowlist": len(hosts)})
    servers = []
    for name, addr in (("services", services), ("web", web)):
        h, _, p = addr.rpartition(":")
        proxy = Proxy(name, mode, hosts)
        servers.append(await asyncio.start_server(proxy.handle, h, int(p), limit=HEAD_MOST))
    await asyncio.gather(*(s.serve_forever() for s in servers))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--services", default="127.0.0.1:3128")
    ap.add_argument("--web", default="127.0.0.1:3129")
    a = ap.parse_args(argv)
    mode = os.environ.get("PLX_EGRESS_MODE", "enforce")
    if mode not in ("log", "enforce"):
        mode = "enforce"   # an unknown mode fails closed
    asyncio.run(serve(a.services, a.web, mode))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
