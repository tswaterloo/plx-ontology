"""Entra's signing keys as the door sees them (security plan v4 section 2.4, step 1).

The Crypto account has no internet: a Security Tooling function (``jwks_copy``) copies Entra's
public keys document into an S3 object of the Crypto account every hour. The door reads that
object (``S3Jwks``; locally a file, ``FileJwks``), and:

* remembers when it first saw each key id (``jwks#<kid>`` in the door's state, written once);
* alarms on every key id it sees for the first time (``record_door_new_signing_key``): a key
  nobody expected is how a forged-token attack would start;
* REFUSES a key it first saw less than ``min_age_seconds`` ago (default a day): Entra
  publishes a new signing key well before it signs with it, so a genuine key has aged by the
  time tokens carry it, while a key planted in the copy has not. A token signed with a refused
  key is ``unknown_key`` (the validator's own refusal).

The document is re-read at most every ``refresh_seconds`` (and once more, rate-limited, on a
token naming a key not in it). A document that cannot be read or parsed keeps the last good
keys and raises an alarm; never read: no key (every token refused, fail closed).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Optional

from operating.crypto_service.tokens import Jwks
from operating.record_door.state import StateStore

LOG = logging.getLogger("plx.record_door")
MIN_AGE_SECONDS = 86400.0


class AgedJwks:
    def __init__(self, load: Callable[[], bytes], state: StateStore, alarm: Callable[..., None],
                 *, min_age_seconds: float = MIN_AGE_SECONDS, refresh_seconds: float = 300.0,
                 clock: Callable[[], float] = time.time):
        self._load, self.state, self.alarm = load, state, alarm
        self.min_age, self.refresh, self.clock = float(min_age_seconds), refresh_seconds, clock
        self._keys = Jwks({})
        self._loaded_at = -1e18
        self._forced_at = -1e18
        self.young: list[str] = []

    def _read(self) -> None:
        try:
            doc = json.loads(self._load())
            if not isinstance(doc, Mapping):
                raise ValueError("not a JWKS document")
        except Exception as error:   # noqa: BLE001 - any read failure: alarm, keep last keys
            self.alarm("record_door_jwks_unreadable", error=type(error).__name__)
            return
        now = self.clock()
        usable, young = [], []
        for key in doc.get("keys") or []:
            kid = key.get("kid") if isinstance(key, Mapping) else None
            if not isinstance(kid, str) or not kid:
                continue
            if self.state.put(f"jwks#{kid}", {"kid": kid, "first_seen": now}, if_absent=True):
                self.alarm("record_door_new_signing_key", kid=kid)
                first = now
            else:
                seen = self.state.get(f"jwks#{kid}") or {}
                first = float(seen.get("first_seen", now))
            (usable if now - first >= self.min_age else young).append(key)
        self._keys = Jwks({"keys": usable})
        self.young = sorted(str(k.get("kid")) for k in young)

    def __call__(self) -> Jwks:
        if self.clock() - self._loaded_at >= self.refresh:
            self._loaded_at = self.clock()
            self._read()
        return self._keys

    def unknown_kid(self) -> Jwks:
        now = self.clock()
        if now - self._forced_at >= 60.0:
            self._forced_at = now
            self._loaded_at = now
            self._read()
        return self._keys


def file_loader(path: Path) -> Callable[[], bytes]:
    return lambda: Path(path).read_bytes()


def s3_loader(bucket: str, key: str, region: str, credentials: Any) -> Callable[[], bytes]:
    from operating.record_door.aws import s3_get
    return lambda: s3_get(bucket, key, region, credentials)
