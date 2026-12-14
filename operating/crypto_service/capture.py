"""Encrypt-only sealing for capture (FINAL-PLAN L2): capture keeps writing when the crypto
service is down, and it can never read back what it wrote.

Per batch and month a fresh data key comes from the capture principal's provider: KMS
GenerateDataKey under a principal with no kms:Decrypt (``aws-kms``/``kms-emulator``), or a key
wrapped to the service's X25519 public key (``interim``: ``providers.CaptureWrapProvider``).
The plaintext key lives only for the batch; its wrapped form goes into the key table as a
``decrypt_only`` key of scope ``all:capture-batch:<batch id>`` (context purpose
``capture-batch``). The service opens those values like any other (the header names the key);
re-sealing them under the month key later is ``operating.crypto.rotation.reencrypt``.
"""
from __future__ import annotations

import os
import time
from typing import Any, Iterable, Optional

from operating.crypto.classes import DataClass
from operating.crypto.envelope import AccessLabel, Field, seal_with
from operating.crypto.keys import DEK_ID_BYTES, DataKey, KeyRecord, wrap_context
from operating.crypto_service.providers import CAPTURE_SCOPE, ClassMonthContext, MONTH


class CaptureSealer:
    def __init__(self, store: Any, provider: Any, kek_id: str, data_class: DataClass):
        self.store = store
        self.provider = ClassMonthContext(provider)
        self.kek_id, self.data_class = kek_id, data_class

    def _batch_key(self, scope: str, month: str) -> DataKey:
        dek_id = os.urandom(DEK_ID_BYTES)
        plaintext, wrapped = self.provider.generate_data_key(
            self.kek_id, wrap_context(self.data_class, scope, month, dek_id))
        record = KeyRecord(dek_id, self.data_class, scope, month, self.kek_id, wrapped,
                           "active", time.time())
        if self.store.insert_active(record) is not record:
            raise RuntimeError("batch key scope collided")   # a fresh random batch id: never
        self.store.set_state(dek_id, "decrypt_only")
        return DataKey(record, plaintext)

    def seal_batch(self, table: str, column: str,
                   rows: Iterable[tuple[str, str, Any, AccessLabel]],
                   batch_id: Optional[str] = None) -> list[tuple[str, bytes]]:
        """[(row key, month YYYY-MM, value, the row's access label)] -> [(row key, envelope)],
        one key per month. Every value is sealed bound to its row's label (v2): what capture
        writes is opened only through the service's door, which checks it; a row without its
        label is refused, never sealed unbound."""
        batch = batch_id or os.urandom(8).hex()
        scope = CAPTURE_SCOPE + batch
        keys: dict[str, DataKey] = {}
        field = Field(self.data_class, table, column, scope)
        out = []
        for row in rows:
            if len(row) != 4 or not isinstance(row[3], AccessLabel):
                raise ValueError("a captured value needs its row's access label")
            row_key, month, value, label = row
            if not MONTH.match(month):
                raise ValueError("a captured value needs its month (YYYY-MM)")
            key = keys.get(month)
            if key is None:
                key = keys[month] = self._batch_key(scope, month)
            data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
            out.append((row_key, seal_with(key, field, row_key, data, label)))
        keys.clear()
        return out


def writer_provider(cfg: Any) -> tuple[Any, dict[DataClass, str]]:
    """The encrypt-only provider and KEK ids of the capture/conversion principal, from the
    service config: ``interim`` -> the service's capture public key (``capture_public_key``,
    hex: public, so the writer needs no credential); KMS -> GenerateDataKey signed as the
    capture principal (``capture_credentials_file`` for the emulator, the instance role on AWS),
    whose key policy has no Decrypt."""
    from operating.crypto_service import providers
    prov = cfg["provider"]
    if prov["provider"] == "interim":
        wrap = providers.CaptureWrapProvider(bytes.fromhex(cfg["capture_public_key"]))
        keks = {c: providers.CAPTURE_PREFIX + lv for c, lv in providers.LEVELS.items()
                if lv in ("K1", "K2")}
        return wrap, keks
    creds = None
    if prov["provider"] == "kms-emulator":
        from pathlib import Path
        creds = providers.StaticCredentials(Path(cfg["capture_credentials_file"]))
    keks = {c: prov["keks"][lv] for c, lv in providers.LEVELS.items() if lv in prov["keks"]}
    return providers.kms_provider(prov, creds), keks


def writer_keyring(config_path: Any, store: Any = None) -> Any:
    from pathlib import Path
    from operating.crypto_service.keystore import EncryptOnlyKeyRing, PgKeyTable, writer_cache
    from operating.crypto_service.providers import load_config
    cfg = load_config(Path(config_path))
    provider, keks = writer_provider(cfg)
    if store is None:
        import psycopg
        dsn = cfg["keystore"]["dsn"]
        store = PgKeyTable(lambda: psycopg.connect(dsn))
    return EncryptOnlyKeyRing(store, ClassMonthContext(provider), keks, writer_cache())

