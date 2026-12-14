"""The decrypt log and the alarms.

``AuditLog``: append-only JSON lines (mode 600, ``O_APPEND``), each line written to the file
before the values leave (a crash of this process loses none) and fsynced by group commit at
most ``sync_seconds`` later (default 0.05 s; 0 = fsync per line before answering: ~3 ms a read,
measured 12-10). Residual of the default: a power loss or kernel crash can lose the last 50 ms
of lines. Each line carrying the SHA-256 of the line before it, so a removed, changed or reordered line
breaks the chain (``verify``). One line per decrypt request: who (a person's directory id and
name, or a named background identity), the kind (interactive, restricted, background), class,
table, column, how many values were opened and withheld, the purpose (the caller's declared
path) and ``why`` as a SHA-256 only (FINAL-PLAN L6: the reason can carry question text). If
the line cannot be written, nothing is opened (``AuditError``). Making the file immutable but
appendable (``chattr +a``) and shipping it off the host are deployment steps.

``Alarms``: every alarm is a log record at ERROR and a line in the alarms file (the host's
alarm routing reads it); never only a counter.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Mapping, Optional

from operating.crypto.errors import AuditError

LOG = logging.getLogger("plx.crypto_service")
GENESIS = "0" * 64


def why_digest(why: Any) -> str:
    return hashlib.sha256(str(why or "").encode("utf-8")).hexdigest()


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _last_hash(path: Path) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 65536))
            lines = handle.read().splitlines()
    except FileNotFoundError:
        return GENESIS
    for line in reversed(lines):
        if line.strip():
            return json.loads(line)["hash"]
    return GENESIS


class AppendOnly:
    """Hash-chained JSON lines in one file."""

    def __init__(self, path: Path, sync_seconds: float = 0.05):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._prev = _last_hash(self.path)
        self._fd: Optional[int] = None
        self.sync_seconds = sync_seconds
        self._dirty = threading.Event()
        if sync_seconds > 0:
            threading.Thread(target=self._flusher, daemon=True,
                             name=f"fsync-{self.path.name}").start()

    def _flusher(self) -> None:
        import time
        while True:
            self._dirty.wait()
            time.sleep(self.sync_seconds)
            self._dirty.clear()
            with self._lock:
                fd = self._fd
            try:
                if fd is not None:
                    os.fsync(fd)
            except OSError:
                LOG.error("crypto service: %s could not be fsynced", self.path.name)

    def append(self, event: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            body = dict(event)
            body["at"] = body.get("at") or _now()
            body["prev"] = self._prev
            raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
            body["hash"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            line = (json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n").encode()
            try:
                if self._fd is None:
                    self._fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                if os.write(self._fd, line) != len(line):
                    raise OSError("short write")
                if self.sync_seconds <= 0:
                    os.fsync(self._fd)
            except OSError as error:
                raise AuditError(f"{self.path.name} could not be written") from error
            self._prev = body["hash"]
        if self.sync_seconds > 0:
            self._dirty.set()
        return body


def verify(path: Path) -> dict[str, Any]:
    """{"ok", "lines", "broken_at"}: the chain checked from the first line."""
    prev, n = GENESIS, 0
    with open(path, "rb") as handle:
        for n, line in enumerate(handle, 1):
            body = json.loads(line)
            got = body.pop("hash", None)
            raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
            if body.get("prev") != prev or hashlib.sha256(raw.encode()).hexdigest() != got:
                return {"ok": False, "lines": n, "broken_at": n}
            prev = got
    return {"ok": True, "lines": n, "broken_at": None}


class AuditLog(AppendOnly):
    def decrypt(self, *, who: str, kind: str, data_class: str, table: str, column: str,
                opened: int, withheld: int, purpose: str, why: Any, name: str = "",
                grant: Optional[str] = None) -> None:
        self.append({"event": "decrypt", "who": who, "name": name, "kind": kind,
                     "class": data_class, "table": table, "column": column, "count": opened,
                     "withheld": withheld, "purpose": purpose, "why_sha256": why_digest(why),
                     "grant": grant})

    def refused(self, *, who: str, kind: str, reason: str, purpose: str = "") -> None:
        self.append({"event": "refused", "who": who, "kind": kind, "reason": reason,
                     "purpose": purpose})


class Alarms:
    def __init__(self, path: Path):
        self._log = AppendOnly(path)
        self.raised: list[dict[str, Any]] = []

    def raise_(self, kind: str, **detail: Any) -> None:
        LOG.error("crypto service alarm %s %s", kind, json.dumps(detail, sort_keys=True))
        self.raised.append({"alarm": kind, **detail})
        self._log.append({"alarm": kind, **detail})
