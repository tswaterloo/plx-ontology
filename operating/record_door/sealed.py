"""Stored text sealed for the record door, and opened through it: the one codec every store
uses (Ask history, kept answers, notes, Assist summaries).

Switch ``PLX_RECORD_SEAL`` (read on every call; default off):

* unset, ``off`` or ``0``: ``seal`` returns the text it was given: byte for byte today, no
  key, no door, AS LONG AS NOTHING WAS EVER SEALED. A store holding sealed rows still opens
  them on read (``context.open_values``), which needs the door (``PLX_RECORD_DOOR_CONFIG``);
  so once anything is sealed, the step back from ``on`` is ``read``, never ``off``;
* ``read``: writers write plain; readers open what is sealed (rows written while ``on`` stay
  readable: the step back);
* ``on``: writers seal, readers open;
* anything else: ``RecordSealConfigError`` (fail closed).

Stored form: ``MARK`` (U+FDD1, a noncharacter no source text holds; the comms path uses
U+FDD0) + base64 of an envelope v2 bound to (table, column, row key, key scope) and to the
row's access label, so a value moved to another row, column or person does not open.

The box seals with an encrypt-only key ring (``local.writer``: keys wrapped to the door's
public key or by KMS GenerateDataKey under a role with no Decrypt): it cannot read back what it
wrote, beyond the current hour's key in its own memory (residual, stated).
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import os
import threading
import time
from typing import Any, Mapping, Optional

from operating.crypto.classes import DataClass
from operating.crypto.envelope import AccessLabel, Field, seal_with
from operating.crypto.errors import CryptoError
from operating.crypto_service.providers import CAPTURE_SCOPE

SWITCH = "PLX_RECORD_SEAL"
MARK = "﷑"
_OFF, _READ, _ON = ("", "off", "0"), ("read",), ("on", "1")


class RecordSealConfigError(CryptoError):
    """``PLX_RECORD_SEAL`` has a value that is not off, read or on."""


def mode(environ: Optional[Mapping[str, str]] = None) -> str:
    value = (environ if environ is not None else os.environ).get(SWITCH, "").strip().lower()
    if value in _OFF:
        return "off"
    if value in _READ:
        return "read"
    if value in _ON:
        return "on"
    raise RecordSealConfigError(f"{SWITCH} must be off, read or on")


def is_sealed(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(MARK)


def blob_of(value: str) -> bytes:
    try:
        return base64.b64decode(value[len(MARK):], validate=True)
    except (binascii.Error, ValueError) as error:
        raise CryptoError("a sealed value that is not base64") from error


class Sealer:
    """Seals text for one class under a batch key per (month, hour) of this process."""

    def __init__(self, ring: Any, data_class: DataClass = DataClass.CONFIDENTIAL,
                 clock: Any = time.time):
        self.ring, self.data_class, self.clock = ring, data_class, clock
        self._batch = os.urandom(8).hex()
        self._lock = threading.Lock()

    def _scope_month(self) -> tuple[str, str]:
        now = dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc)
        return f"{CAPTURE_SCOPE}{self._batch}-{now:%d%H}", f"{now:%Y-%m}"

    def seal(self, table: str, column: str, row: str, text: str, label: AccessLabel,
             environ: Optional[Mapping[str, str]] = None) -> str:
        """``text`` as stored: sealed when the switch is ``on``, else as given."""
        if mode(environ) != "on" or text is None or is_sealed(text):
            return text
        scope, month = self._scope_month()
        with self._lock:
            key = self.ring.write_key(self.data_class, scope, month)
        blob = seal_with(key, Field(self.data_class, table, column, scope), row,
                         str(text).encode("utf-8"), label)
        return MARK + base64.b64encode(blob).decode("ascii")
