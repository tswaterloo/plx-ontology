"""The search index's keys through the record door (security plan v4 sections 2.4 and 2.7).

``operating.sealed_search`` seals every file of an index build under one data key, and keeps
that key only wrapped (``<index>/keys.json``). Until now KMS wrapped it, so whoever could call
KMS Decrypt with the box's role could open the index. Here the record door wraps it instead:

* at build: ``DoorWrapProvider.generate_data_key`` makes the build's key and seals it (as hex)
  with the record door's encrypt-only writer, as a row of ``INDEX_TABLE`` labelled for no
  person (``JOB_LABEL``); the writer's batch key goes into the index's own key table
  (``<index>/door-keys.sqlite``), wrapped to the door, so the box or Spark that built the index
  cannot open it afterwards;
* at load: ``decrypt`` asks the door as the search service's JOB identity (policy ``jobs``:
  ``search-index``, its own budget); no person's token opens it (the label names no person and
  no class), not even a full reader's.

The index itself still opens in the search service's memory (residual, stated in the plan:
root on the box can read it there). Switch: ``PLX_SEALED_SEARCH_KEYS=door`` in
``sealed_search.build.keyring_for``; off by default (KMS as before).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

from operating.crypto.envelope import AccessLabel
from operating.crypto.errors import ProviderError
from operating.record_door import sealed

INDEX_TABLE = "sealed_search.index_keys"
COLUMN = "dek"
JOB_LABEL = AccessLabel(None, "job:search-index")
KEK = "door:K1"
SWITCH = "PLX_SEALED_SEARCH_KEYS"


class DoorWrapProvider:
    """A ``KeyProvider`` whose wrapping is the record door: ``sealer`` seals (encrypt-only),
    ``client`` opens as the job (the transport's identity)."""

    def __init__(self, sealer: Any = None, client: Any = None):
        self.sealer, self.client = sealer, client

    def generate_data_key(self, kek_id: str, context: Mapping[str, str]) -> tuple[bytes, bytes]:
        if self.sealer is None:
            raise ProviderError("NotConfigured", "no door writer: this process opens only")
        dek = os.urandom(32)
        text = self.sealer.seal(INDEX_TABLE, COLUMN, context["plx:dek"], dek.hex(), JOB_LABEL,
                                environ={sealed.SWITCH: "on"})
        return dek, text.encode("utf-8")

    def decrypt(self, kek_id: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        if self.client is None:
            raise ProviderError("NotConfigured", "no door client: this process seals only")
        from operating.record_door.client import Cell, Unreadable, WITHHELD
        value = wrapped.decode("utf-8")
        cell = Cell("k", INDEX_TABLE, COLUMN, context["plx:dek"], JOB_LABEL,
                    sealed.blob_of(value))
        got = self.client.open({}, [cell], purpose="search index load")["k"]
        if got is WITHHELD or isinstance(got, Unreadable):
            raise ProviderError("DoorRefused", f"the index key did not open: "
                                               f"{getattr(got, 'reason', 'withheld')}")
        return bytes.fromhex(got)

    def reencrypt(self, *args: Any, **kwargs: Any) -> bytes:
        raise ProviderError("NotSupported", "an index key is re-made with a new build")


def door_keyring(directory: Path, data_class: Any, store: Any, cfg: Mapping[str, Any],
                 job: str = "local:index") -> Any:
    """The sealed-search key ring of an index in ``directory`` wrapped by the door (local
    config ``cfg``): its writer's batch keys in ``<dir>/door-keys.sqlite``."""
    from operating.crypto.keys import KeyRing
    from operating.record_door import local
    from operating.record_door.client import DoorClient, InProcess
    keys = local.KeyTable(Path(directory) / "door-keys.sqlite")
    sealer = sealed.Sealer(local.writer(cfg, keys))
    client = DoorClient(InProcess(local.build_door(cfg), job), keys)
    return KeyRing(store, DoorWrapProvider(sealer, client), {data_class: KEK})
