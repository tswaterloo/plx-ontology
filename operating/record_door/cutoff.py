"""The key cutoff (security plan v4 section 2.6, "independent of the door's code"): a function
in the Security Tooling account that DISABLES K1/K2 within a minute of unusual KMS activity,
without waiting for a person. It acts after the fact; the door's budgets act before.

CloudTrail records every KMS call on the Crypto account's keys; an EventBridge rule there
forwards them to Security Tooling's bus, which invokes ``handler``. ``decide`` is the one rule
(who decides: a fixed SAFETY rule):

* a decrypt (``Decrypt``, ``ReEncrypt*``) by any principal that is not one of the door's roles
  (``door_roles``): disable. The RCP and key policy should already have refused it; an attempt
  means someone holds a path we did not expect;
* a key-policy, grant, deletion, import or rotation-off call (``GUARDED``) by anyone but the
  two-person ``PLX-CryptoChange`` role, refused or not: disable;
* more decrypts in ``burst_window_seconds`` than ``TRIP_FACTOR`` (10) times the measured normal
  (``burst_normal``): disable. With no measured normal the burst rule is NOT armed and the
  answer says so (``burst: unarmed``); it is measured from the door's first two weeks.

Every decision (disable or not) is one JSON log line; a disable also goes to the owner's alarm
topic (the template's metric filter on ``"cutoff":"disable"``). Re-enabling a key is a
PLX-CryptoChange action (two people): the cutoff never enables.
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Callable, Mapping, Optional

from operating.session_breaker import TRIP_FACTOR

DECRYPTS = {"Decrypt", "ReEncrypt", "ReEncryptFrom", "ReEncryptTo"}
GUARDED = {"PutKeyPolicy", "CreateGrant", "RetireGrant", "RevokeGrant", "ScheduleKeyDeletion",
           "CancelKeyDeletion", "DisableKeyRotation", "ImportKeyMaterial",
           "DeleteImportedKeyMaterial", "ReplicateKey", "UpdatePrimaryRegion", "EnableKey",
           "CreateAlias", "UpdateAlias", "DeleteAlias"}
CRYPTO_CHANGE = "AWSReservedSSO_PLX-CryptoChange_"


def _principal(detail: Mapping[str, Any]) -> str:
    ident = detail.get("userIdentity") or {}
    issuer = ((ident.get("sessionContext") or {}).get("sessionIssuer") or {}).get("arn")
    return str(issuer or ident.get("arn") or ident.get("type") or "")


def _keys(detail: Mapping[str, Any]) -> list[str]:
    return [str(r.get("ARN")) for r in detail.get("resources") or [] if r.get("ARN")]


def decide(event: Mapping[str, Any], cfg: Mapping[str, Any], burst_count: Optional[int]
           ) -> dict[str, Any]:
    """{"action": "disable" | "none", "reason", "keys", "burst"} for one CloudTrail event.
    ``burst_count``: decrypts counted in the current window including this one (None: not
    counted)."""
    detail = event.get("detail") or {}
    name = str(detail.get("eventName") or "")
    who = _principal(detail)
    ours = set(cfg.get("keys") or ())
    keys = [k for k in _keys(detail) if k in ours]
    normal = cfg.get("burst_normal")
    burst = "unarmed" if not normal else "armed"
    out = {"action": "none", "reason": "", "keys": keys, "event": name, "burst": burst}
    if not keys:
        return {**out, "reason": "not one of our keys"}
    if name in DECRYPTS and who not in set(cfg.get("door_roles") or ()):
        return {**out, "action": "disable", "reason": "decrypt by a principal not the door"}
    if name in GUARDED and CRYPTO_CHANGE not in who:
        return {**out, "action": "disable", "reason": f"{name} outside PLX-CryptoChange"}
    if name in DECRYPTS and normal and burst_count is not None \
            and burst_count > TRIP_FACTOR * int(normal):
        return {**out, "action": "disable", "reason": "decrypt burst past 10x normal"}
    return out


def handler(event: Mapping[str, Any], context: Any = None, *, cfg: Optional[Mapping] = None,
            counter: Optional[Callable[[], int]] = None,
            disable: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    cfg = cfg if cfg is not None else json.loads(os.environ["PLX_CUTOFF"])
    region = cfg.get("region") or os.environ.get("AWS_REGION", "us-east-1")
    if counter is None or disable is None:
        from operating.record_door.aws import DynamoDb, LambdaCredentials, kms_disable_key
        from operating.record_door.state import Counter, DynamoState
        creds = LambdaCredentials()
        state = DynamoState(cfg["state_table"], DynamoDb(region, creds))
        window = int(cfg.get("burst_window_seconds", 300))

        def counter() -> int:
            bucket = int(time.time() // window)
            key = f"decrypts#{bucket}"
            state.debit([Counter(key, 1, 1 << 60, (bucket + 2) * window)], [])
            return int((state.get(key) or {}).get("n", 0))

        def disable(key: str) -> None:
            kms_disable_key(key, region, creds)
    detail = event.get("detail") or {}
    count = counter() if str(detail.get("eventName")) in DECRYPTS else None
    got = decide(event, cfg, count)
    if got["action"] == "disable":
        for key in got["keys"]:
            disable(key)
    sys.stdout.write(json.dumps({"cutoff": got["action"], **got}) + "\n")
    return got
