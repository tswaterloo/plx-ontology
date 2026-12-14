"""Key rotation.

* ``rewrap_deks``: move every DEK of a class under a new KMS key (KMS ReEncrypt; the DEK
  plaintext never leaves KMS). Data is not touched: envelopes name the DEK, not the KEK.
* ``reencrypt``: move data to the current DEK of its (class, scope, period), in batches, for
  a DEK that must go (suspected exposure, budget). Run ``KeyRing.rotate`` first, write each
  yielded batch back, then ``KeyRing.destroy`` the old DEK once no row names it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Iterator, Optional

from operating.crypto.classes import DataClass
from operating.crypto.envelope import Envelope, Field, parse_header, seal_with
from operating.crypto.keys import KeyRing


@dataclass
class RewrapBatch:
    rewrapped: list[bytes] = field(default_factory=list)   # DEK ids now under the new KEK
    changed_meanwhile: list[bytes] = field(default_factory=list)  # CAS lost; re-run picks them up
    already_current: int = 0
    destroyed_skipped: int = 0


def rewrap_deks(keyring: KeyRing, data_class: DataClass, new_kek_id: str,
                batch_size: int = 500) -> Iterator[RewrapBatch]:
    """Every DEK of ``data_class``, batch by batch; each DEK is accounted for in exactly one
    of the batch's lists or counters. Point ``keyring.keks[data_class]`` at ``new_kek_id``
    before starting so new DEKs are generated under it."""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    batch = RewrapBatch()
    seen = 0
    for record in keyring.store.records(data_class):
        if record.state == "destroyed":
            batch.destroyed_skipped += 1
        elif record.kek_id == new_kek_id:
            batch.already_current += 1
        else:
            wrapped = keyring.provider.reencrypt(record.kek_id, record.wrapped, record.context,
                                                 new_kek_id)
            if keyring.store.swap_wrapped(record.dek_id, record.wrapped, wrapped, new_kek_id):
                batch.rewrapped.append(record.dek_id)
            else:
                batch.changed_meanwhile.append(record.dek_id)
        seen += 1
        if seen % batch_size == 0:
            yield batch
            batch = RewrapBatch()
    if seen % batch_size or seen == 0:
        yield batch


@dataclass
class ReencryptBatch:
    rows: list[tuple[str, bytes]] = field(default_factory=list)  # (row key, new envelope)
    already_current: int = 0


def reencrypt(envelope: Envelope, fld: Field, items: Iterable[tuple[str, bytes, str]],
              batch_size: int = 500, only_dek_ids: Optional[set[bytes]] = None
              ) -> Iterator[ReencryptBatch]:
    """``items`` are (row key, envelope, period) or (row key, envelope, period, access label).
    Each row not already under the active DEK of its (class, scope, period) (and, with
    ``only_dek_ids``, sealed under one of those) is opened and sealed again, keeping its
    binding: a label-bound (v2) value opens and is sealed again with the row's current label,
    which it must be given (``envelope.binding`` refuses otherwise); a row that fails to open
    raises (never skipped silently)."""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    keyring = envelope.keyring
    pending: list[tuple] = []

    def flush() -> ReencryptBatch:
        out = ReencryptBatch()
        todo = []
        for item in pending:
            if len(item) not in (3, 4):
                raise ValueError("an item is (row key, envelope, period[, access label])")
            row_key, blob, period = item[:3]
            label = item[3] if len(item) == 4 else None
            dek_id = parse_header(blob).dek_id
            current = keyring.write_key(fld.data_class, fld.scope, period)
            if dek_id == current.dek_id or (only_dek_ids is not None and dek_id not in only_dek_ids):
                out.already_current += 1
            else:
                todo.append((row_key, blob, current, label))
        opened = envelope.open_many(fld, [(r, b) for r, b, _, _ in todo], strict=True,
                                    labels=[lb for _, _, _, lb in todo])
        for (row_key, _blob, current, label), plain in zip(todo, opened):
            out.rows.append((row_key, seal_with(current, fld, row_key, plain, label)))  # type: ignore[arg-type]
        pending.clear()
        return out

    for item in items:
        pending.append(item)
        if len(pending) >= batch_size:
            yield flush()
    if pending:
        yield flush()
