"""The record door on the box, with the interim local key, until the Crypto account exists.

The SAME ``Door`` code as the Lambda (``handler``), built here with:

* the interim provider (``crypto_service.providers.InterimKekProvider``): the KEKs and the
  X25519 key that opens what the API sealed, as systemd credentials of the door's own user
  (``$CREDENTIALS_DIRECTORY``: ``kek-K1``, ``kek-K2``, ``capture-x25519``). Residual, stated:
  root on the box can read them;
* the SQLite state (``state.SqliteState``) and an append-only, hash-chained audit file;
* optionally a JWKS file and the Entra policy (tokens checked exactly as in Lambda); until the
  door's Entra app exists, ``trust_sessions`` lets the API's verified session name the person
  (``door.Door.trust_sessions``; refused in Lambda).

The writer (``writer``) is the API's encrypt-only side: data keys wrapped to the door's public
X25519 key (``capture_public_key``, public: the box needs no secret to seal), one per class,
month and hour of this process, kept in memory for that hour only. Moving to KMS later: point
``keks`` at the KMS key ARNs for new keys and run ``python3 -m operating.record_door.rewrap``
where the interim credentials are: every key-table row is rewrapped under KMS (same context
{class, month, purpose}); no stored value changes.

Config (JSON): ``{"policy": path, "budgets": path, "state_dir": dir, "credentials_dir": dir,
"caller": "local:api", "trust_sessions": true, "jwks_file": path?, "entra": {...}?,
"capture_public_key": hex, "key_table": path}``.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Optional

from operating.crypto.keys import DekCache
from operating.crypto_service import providers
from operating.crypto_service.audit import Alarms, AppendOnly
from operating.record_door.budgets import Budgets, Normals
from operating.record_door.client import DoorClient, InProcess
from operating.record_door.door import Door
from operating.record_door.keytable import KeyTable
from operating.record_door.policy import Policy
from operating.record_door.state import SqliteState

WRITER_KEY_SECONDS = 3600.0
# Where the box keeps the door (``deploy/record_door/local.example.json``): its state and
# key table in the state dir (backed up: ``deploy/backup/plx_backup.OPTIONAL_STATE_FILES``),
# its interim KEKs and X25519 key as files of the door's user under /etc/plx (the encrypted
# secrets archive of the same backup; a test holds both)
STATE_DIR = "/data/plx-state/record-door"
KEY_TABLE = STATE_DIR + "/keys.sqlite"
CREDENTIALS_DIR = "/etc/plx/record-door/credentials"


def load(path: Path) -> dict[str, Any]:
    cfg = json.loads(Path(path).read_text("utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError("record door config is not an object")
    return cfg


def build_door(cfg: Mapping[str, Any], *, jwks: Any = None) -> Door:
    state_dir = Path(cfg["state_dir"])
    state = SqliteState(state_dir / "state.sqlite")
    alarms = Alarms(state_dir / "alarms.jsonl")

    def alarm(name: str, **fields: Any) -> None:
        alarms.raise_(name, **fields)
    audit_log = AppendOnly(state_dir / "audit.jsonl")
    provider, _keks = providers.build({"provider": "interim"},
                                      interim_dir=Path(cfg["credentials_dir"]))
    validator = None
    policy_cfg = cfg.get("entra")
    if policy_cfg:
        from operating.crypto_service.tokens import Validator, policy_from
        from operating.record_door.jwks import AgedJwks, file_loader
        source = jwks or AgedJwks(file_loader(Path(cfg["jwks_file"])), state, alarm,
                                  min_age_seconds=float(cfg.get("jwks_min_age_seconds",
                                                                86400)))
        validator = Validator(policy_from(cfg), source)
    return Door(policy=Policy.load(Path(cfg["policy"])), validator=validator,
                provider=provider, state=state,
                budgets=Budgets(state, Normals.load(Path(cfg["budgets"])), alarm),
                audit=lambda event: audit_log.append(dict(event)),
                restricted_provider=lambda grant: provider,
                trust_sessions=cfg.get("trust_sessions") is True,
                keks=[providers.INTERIM_PREFIX + lv for lv in ("K1", "K2")]
                + [providers.CAPTURE_PREFIX + lv for lv in ("K1", "K2")])


def writer(cfg: Mapping[str, Any], keys: Optional[KeyTable] = None) -> Any:
    """The encrypt-only key ring of the API (it can seal, never open)."""
    from operating.crypto_service.keystore import EncryptOnlyKeyRing
    wrap = providers.CaptureWrapProvider(bytes.fromhex(cfg["capture_public_key"]))
    keks = {c: providers.CAPTURE_PREFIX + lv for c, lv in providers.LEVELS.items()
            if lv in ("K1", "K2")}
    return EncryptOnlyKeyRing(keys or KeyTable(Path(cfg["key_table"])),
                              providers.ClassMonthContext(wrap), keks,
                              DekCache(ttl_seconds=WRITER_KEY_SECONDS))


def client(cfg: Mapping[str, Any], door: Optional[Door] = None,
           keys: Optional[KeyTable] = None) -> DoorClient:
    return DoorClient(InProcess(door or build_door(cfg), str(cfg.get("caller") or "local:api")),
                      keys or KeyTable(Path(cfg["key_table"])))
