"""Canaries (FINAL-PLAN L2): synthetic records planted in every class.

(a) A canary row decrypted outside a named bulk path alarms. Canary rows carry an access class
    no reader holds (the door's blocked class), so no legitimate interactive read opens one;
    named bulk paths (index builds, the pipeline) do open them and only count them.
(b) Response-side tripwire: every value the service returns, and any text another process
    passes to ``scan`` (a tool output, an outbound request), is checked for a canary token. A
    canary token is our own grammar: 24 characters of ``[a-z0-9]`` standing alone (not part of a
    longer run of letters and digits), random, so it never occurs by chance. The tripwire holds
    only HMACs of the tokens, so a process that can scan cannot list the canaries.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any, Iterable, Optional

TOKEN_LEN = 24
_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_CANDIDATE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{24}(?![A-Za-z0-9])")


def new_token() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(TOKEN_LEN))


class Canaries:
    """``rows``: {(table, key)} of canary records; ``digests``: HMACs of canary tokens."""

    def __init__(self, hmac_key: bytes, digests: Iterable[str] = (),
                 rows: Iterable[tuple[str, str]] = ()):
        self._key = hmac_key
        self.digests = set(digests)
        self.rows = {(t, str(k)) for t, k in rows}

    def _digest(self, token: str) -> str:
        return hmac.new(self._key, token.lower().encode("ascii"), hashlib.sha256).hexdigest()

    def plant(self, table: str, key: Any) -> str:
        """A new token for the canary record ``(table, key)``: the caller writes it into the
        record (sealed like any other value); only its HMAC is kept."""
        token = new_token()
        self.digests.add(self._digest(token))
        self.rows.add((table, str(key)))
        return token

    def is_row(self, table: str, key: Any) -> bool:
        return (table, str(key)) in self.rows

    def hits(self, text: Optional[str]) -> int:
        if not text:
            return 0
        return sum(1 for m in _CANDIDATE.finditer(text) if self._digest(m.group(0)) in self.digests)

    def save(self, path: Path) -> None:
        body = json.dumps({"key": self._key.hex(), "digests": sorted(self.digests),
                           "rows": sorted([list(r) for r in self.rows])}).encode()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)

    @classmethod
    def load(cls, path: Path) -> "Canaries":
        if Path(path).stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PermissionError(f"{path} is readable by group or others")
        data = json.loads(Path(path).read_text("utf-8"))
        return cls(bytes.fromhex(data["key"]), data["digests"], [tuple(r) for r in data["rows"]])

    @classmethod
    def empty(cls) -> "Canaries":
        return cls(os.urandom(32))
