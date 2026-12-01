"""The operator door: developers and coding agents read decrypted data through the app's key
access, and every read is recorded (who, when, why, which rows; never the values).

Business rule (11-30): the coding agents keep seeing everything while the protection is built,
yet dumps, backups and replicas stay useless without keys. The door is how: it decrypts only
through a ``KeyRing`` (KMS), so a copy of the database alone opens nothing.

Two switches revoke it, neither a redesign:

* soft, immediate: the policy file (``enabled: false`` or the principal removed); it is read
  on every call, so the next read is refused;
* hard, in AWS: remove the operator principal (the IAM role the door's ``KeyRing`` provider
  signs as) from the KMS key policies; KMS then refuses every unwrap the door asks for.

The door cannot prove who its caller is: ``principal`` is what the caller says (the agent
session, the developer). The hard guarantee is the KMS key policy over the credentials the
door's provider uses; see docs/data-protection.md "Operator door".
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import threading
from typing import Iterable, Optional, Protocol, Union

from operating.crypto.envelope import Envelope, Field, Unreadable
from operating.crypto.errors import AccessDenied, AuditError
from operating.crypto.vault import ALL_SCOPES, TokenVault


class AuditSink(Protocol):
    def record(self, event: dict) -> None:
        """Persist one access event; raise on failure (the read is then refused)."""


class FileAuditSink:
    """Append-only JSON lines (mode 600), each fsynced before the read proceeds."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def record(self, event: dict) -> None:
        line = (json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        with self._lock:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line)
                os.fsync(fd)
            finally:
                os.close(fd)


class OperatorDoor:
    def __init__(self, envelope: Envelope, policy_file: Path, audit: AuditSink,
                 vault: Optional[TokenVault] = None):
        self.envelope, self.policy_file, self.audit, self.vault = envelope, Path(policy_file), audit, vault

    def _allow(self, principal: str) -> None:
        try:
            policy = json.loads(self.policy_file.read_text("utf-8"))
        except FileNotFoundError as error:
            raise AccessDenied("operator door is off (no policy file)") from error
        except ValueError as error:
            raise AccessDenied("operator door is off (policy file unreadable)") from error
        if policy.get("enabled") is not True:
            raise AccessDenied("operator door is off")
        if principal not in (policy.get("principals") or []):
            raise AccessDenied(f"{principal!r} is not an operator door principal")

    def _record(self, principal: str, purpose: str, action: str, **what) -> None:
        if not purpose.strip():
            raise AccessDenied("an operator read needs a purpose")
        event = {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "principal": principal,
                 "purpose": purpose, "action": action, **what}
        try:
            self.audit.record(event)
        except Exception as error:
            raise AuditError("operator door audit write failed; nothing read") from error

    def read(self, principal: str, purpose: str, field: Field,
             items: Iterable[tuple[str, bytes]]) -> list[Union[bytes, Unreadable]]:
        """Open a batch of one field's values; a row that does not open is an ``Unreadable``
        with its reason, every other row is returned."""
        rows = list(items)
        self._allow(principal)
        self._record(principal, purpose, "read", table=field.table, column=field.column,
                     scope=field.scope, data_class=field.data_class.value,
                     rows=[r for r, _ in rows], n=len(rows))
        return self.envelope.open_many(field, rows, strict=False)

    def detokenize(self, principal: str, purpose: str, tokens: Iterable[str]
                   ) -> list[Union[str, Unreadable]]:
        if self.vault is None:
            raise AccessDenied("operator door has no vault")
        wanted = list(tokens)
        self._allow(principal)
        self._record(principal, purpose, "detokenize", tokens=wanted, n=len(wanted))
        return self.vault.detokenize_many(wanted, _Operator(principal), strict=False)


class _Operator:
    scopes = ALL_SCOPES   # the door's own policy and audit already ran; the vault records too

    def __init__(self, principal: str):
        self.reader_id = f"operator:{principal}"
