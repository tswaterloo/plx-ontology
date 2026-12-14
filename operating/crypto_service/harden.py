"""The service process's own walls (the unit file, ``deploy/crypto_service``, adds the OS ones:
its own user, no shell, ``IPAddressDeny=any`` with the KMS endpoint allowed, no core dumps).

* no core dump (``RLIMIT_CORE`` 0), not dumpable or ptrace-able by its user
  (``PR_SET_DUMPABLE`` 0), memory locked (``mlockall``) where the memlock limit allows, the
  result reported in ``status`` (never claimed when it failed);
* never as root;
* an audit hook (PEP 578) that refuses, inside this process, starting any program (subprocess,
  ``os.system``, exec, spawn, fork) and any network connection but Unix sockets and the KMS
  endpoint's addresses (``egress``: hosts resolved at start and on a miss; the loopback only
  for the emulator). A Python audit hook cannot be removed once added.
"""
from __future__ import annotations

import os
import socket
import sys
import threading
from typing import Any, Iterable

_SPAWN_EVENTS = ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn",
                 "os.fork", "os.forkpty", "pty.spawn", "os.startfile")


class Refused(RuntimeError):
    pass


class Egress:
    def __init__(self, hosts: Iterable[str], loopback: bool):
        self.hosts = {h for h in hosts if h}
        self.loopback = loopback
        self.ips: set[str] = set()
        self._lock = threading.Lock()
        self._resolving = threading.local()

    def resolve(self) -> None:
        found = set()
        self._resolving.on = True
        try:
            for host in self.hosts:
                for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP):
                    found.add(info[4][0])
        finally:
            self._resolving.on = False
        with self._lock:
            self.ips |= found

    def allows_host(self, host: Any) -> bool:
        return host in self.hosts or (self.loopback and host in ("127.0.0.1", "localhost"))

    def allows(self, address: Any) -> bool:
        ip = address[0] if isinstance(address, tuple) else None
        if ip is None:
            return False
        if self.loopback and ip == "127.0.0.1":
            return True
        with self._lock:
            if ip in self.ips:
                return True
        self.resolve()
        return ip in self.ips


def install_hook(egress: Egress) -> None:
    def hook(event: str, args: tuple) -> None:
        if event.startswith(_SPAWN_EVENTS):
            raise Refused(f"the crypto service starts no program ({event})")
        if event == "socket.connect":
            sock, address = args[0], args[1]
            if sock.family == socket.AF_UNIX:
                return
            if not egress.allows(address):
                raise Refused("the crypto service connects only to KMS")
        elif event == "socket.getaddrinfo":
            if not egress.allows_host(args[0]):
                raise Refused("the crypto service resolves only the KMS endpoint")
    sys.addaudithook(hook)


def harden(egress: Egress, *, require_locked: bool) -> dict[str, Any]:
    if os.geteuid() == 0:
        raise Refused("the crypto service never runs as root")
    from operating.sealed_search.server import harden as base
    state = base(allow_unlocked=not require_locked)
    if egress.hosts:
        egress.resolve()
    install_hook(egress)
    state["no_programs"] = True
    state["egress"] = sorted(egress.hosts) + (["127.0.0.1"] if egress.loopback else [])
    return state
