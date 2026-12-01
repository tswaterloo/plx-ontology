"""Key hierarchy: KMS key (KEK) per data class -> data keys (DEKs) per (class, scope, period),
stored only wrapped -> an in-process cache of unwrapped DEKs.

``KeyProvider`` wraps and unwraps DEKs (``AwsKmsProvider`` in production, ``LocalDevProvider``
in tests). ``KeyStore`` is the key table (``MemoryKeyStore`` here; the Postgres store comes with
the wiring step, DDL in docs/data-protection.md). ``KeyRing`` is what callers use: the DEK to
write a (class, scope, period) under, and the DEK an envelope names, unwrapped at most once per
cache lifetime however many rows it opens.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
import os
import threading
import time
from typing import Callable, Iterable, Iterator, Mapping, Optional, Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from operating.crypto.classes import DataClass
from operating.crypto.errors import KeyNotFound, KeyStateError

DEK_ID_BYTES = 16
DEK_BYTES = 32  # AES-256
# NIST SP 800-38D 8.3: with random 96-bit nonces one key may seal at most 2**32 messages.
GCM_RANDOM_NONCE_BUDGET = 2 ** 32
KEY_STATES = ("active", "decrypt_only", "destroyed")


def wrap_context(data_class: DataClass, scope: str, period: str, dek_id: bytes) -> dict[str, str]:
    """The KMS encryption context a DEK is wrapped under. KMS refuses to unwrap it under any
    other context, so a wrapped DEK moved to another class, scope, period or key-table row is
    useless. CloudTrail logs this context in clear: scope must be an opaque id, never a name
    or an email address."""
    return {"plx:class": data_class.value, "plx:scope": scope, "plx:period": period,
            "plx:dek": dek_id.hex()}


@dataclass(frozen=True)
class KeyRecord:
    """One row of the key table: the DEK only in wrapped form."""
    dek_id: bytes
    data_class: DataClass
    scope: str
    period: str
    kek_id: str
    wrapped: bytes
    state: str = "active"
    created_at: float = 0.0

    @property
    def context(self) -> dict[str, str]:
        return wrap_context(self.data_class, self.scope, self.period, self.dek_id)


class DataKey:
    """An unwrapped DEK, held in process memory only. It refuses pickling and never shows its
    bytes in repr. Python cannot guarantee the bytes are wiped from memory after use; the
    cache TTL bounds how long they are referenced."""

    __slots__ = ("dek_id", "data_class", "scope", "period", "aead", "_raw", "_uses", "_budget",
                 "_lock")

    def __init__(self, record: KeyRecord, plaintext: bytes, budget: int = GCM_RANDOM_NONCE_BUDGET):
        if len(plaintext) != DEK_BYTES:
            raise KeyStateError("data key is not 256 bits")
        self.dek_id = record.dek_id
        self.data_class = record.data_class
        self.scope = record.scope
        self.period = record.period
        self.aead = AESGCM(plaintext)
        self._raw = bytes(plaintext)  # only for KeyRing.session_key_pack (in-database opening)
        self._uses = 0
        self._budget = budget
        self._lock = threading.Lock()

    def consume(self) -> None:
        """Count one encryption; refuse past the key's budget (rotate to a new DEK)."""
        with self._lock:
            if self._uses >= self._budget:
                raise KeyStateError(f"data key {self.dek_id.hex()} reached its encryption budget")
            self._uses += 1

    def __repr__(self) -> str:
        return f"DataKey({self.dek_id.hex()}, {self.data_class.value}, scope={self.scope!r})"

    def __reduce__(self):
        raise TypeError("a DataKey is never serialised")


class KeyProvider(Protocol):
    """Wraps DEKs under a KEK. ``context`` is bound to the wrapped blob (KMS EncryptionContext)."""

    def generate_data_key(self, kek_id: str, context: Mapping[str, str]) -> tuple[bytes, bytes]:
        """(plaintext DEK, wrapped DEK)."""

    def decrypt(self, kek_id: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        """The plaintext DEK; raises ProviderError for a wrong key or context."""

    def reencrypt(self, source_kek_id: str, wrapped: bytes, context: Mapping[str, str],
                  dest_kek_id: str) -> bytes:
        """The DEK wrapped under ``dest_kek_id``, without the plaintext leaving the provider."""


class KeyStore(Protocol):
    def get(self, dek_id: bytes) -> Optional[KeyRecord]: ...
    def active(self, data_class: DataClass, scope: str, period: str) -> Optional[KeyRecord]: ...
    def insert_active(self, record: KeyRecord) -> KeyRecord:
        """Insert unless an active key exists for (class, scope, period); return the one that
        is active afterwards (a concurrent writer's key wins and ours is dropped)."""
    def set_state(self, dek_id: bytes, state: str) -> None: ...
    def swap_wrapped(self, dek_id: bytes, old_wrapped: bytes, new_wrapped: bytes,
                     new_kek_id: str) -> bool:
        """Compare-and-set the wrapped form; False when another writer changed it first."""
    def records(self, data_class: Optional[DataClass] = None) -> Iterator[KeyRecord]: ...


class MemoryKeyStore:
    """The key table in memory, with the Postgres table's rules (one active key per
    (class, scope, period), compare-and-set rewrap). For tests and the benchmark."""

    def __init__(self) -> None:
        self._rows: dict[bytes, KeyRecord] = {}
        self._lock = threading.Lock()

    def get(self, dek_id: bytes) -> Optional[KeyRecord]:
        return self._rows.get(dek_id)

    def active(self, data_class: DataClass, scope: str, period: str) -> Optional[KeyRecord]:
        for row in self._rows.values():
            if (row.state == "active" and row.data_class == data_class and row.scope == scope
                    and row.period == period):
                return row
        return None

    def insert_active(self, record: KeyRecord) -> KeyRecord:
        with self._lock:
            existing = self.active(record.data_class, record.scope, record.period)
            if existing is not None:
                return existing
            self._rows[record.dek_id] = record
            return record

    def set_state(self, dek_id: bytes, state: str) -> None:
        if state not in KEY_STATES:
            raise KeyStateError(f"unknown key state {state!r}")
        with self._lock:
            row = self._rows.get(dek_id)
            if row is None:
                raise KeyNotFound(dek_id.hex())
            self._rows[dek_id] = replace(row, state=state)

    def swap_wrapped(self, dek_id: bytes, old_wrapped: bytes, new_wrapped: bytes,
                     new_kek_id: str) -> bool:
        with self._lock:
            row = self._rows.get(dek_id)
            if row is None or row.wrapped != old_wrapped:
                return False
            self._rows[dek_id] = replace(row, wrapped=new_wrapped, kek_id=new_kek_id)
            return True

    def records(self, data_class: Optional[DataClass] = None) -> Iterator[KeyRecord]:
        return iter([r for r in list(self._rows.values())
                     if data_class is None or r.data_class == data_class])


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0
    expired: int = 0
    evicted: int = 0
    unwraps: int = 0       # provider Decrypt calls (each is one KMS request in production)
    generated: int = 0     # provider GenerateDataKey calls


class DekCache:
    """Unwrapped DEKs in this process only (never on disk): LRU with a TTL and a maximum size.
    A miss costs one provider call; ``stats`` counts hits, misses, expiries and evictions."""

    def __init__(self, ttl_seconds: float = 300.0, max_entries: int = 10_000,
                 clock: Callable[[], float] = time.monotonic):
        if ttl_seconds <= 0 or max_entries <= 0:
            raise ValueError("DEK cache needs a positive TTL and size")
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._items: "OrderedDict[object, tuple[float, DataKey]]" = OrderedDict()
        self._lock = threading.Lock()
        self.stats = CacheStats()

    def get(self, key: object) -> Optional[DataKey]:
        with self._lock:
            item = self._items.get(key)
            if item is None:
                self.stats.misses += 1
                return None
            if self._clock() >= item[0]:
                del self._items[key]
                self.stats.expired += 1
                self.stats.misses += 1
                return None
            self._items.move_to_end(key)
            self.stats.hits += 1
            return item[1]

    def put(self, key: object, value: DataKey) -> None:
        with self._lock:
            self._items[key] = (self._clock() + self.ttl, value)
            self._items.move_to_end(key)
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)
                self.stats.evicted += 1

    def drop(self, key: object) -> None:
        with self._lock:
            self._items.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


@dataclass
class KeyRing:
    """The DEKs of every class and scope, through one store, one provider and one cache.

    ``keks`` maps each data class to its KMS key id (ARN or alias); a class without an entry
    cannot be written or read. KEK ids are not secrets; no key material is ever configured."""

    store: KeyStore
    provider: KeyProvider
    keks: Mapping[DataClass, str]
    cache: DekCache = field(default_factory=DekCache)
    budget: int = GCM_RANDOM_NONCE_BUDGET
    clock: Callable[[], float] = time.time
    unwrap_threads: int = 32  # concurrent KMS Decrypt calls on a cold batch (not a read bound)

    def kek_for(self, data_class: DataClass) -> str:
        kek = self.keks.get(data_class)
        if not kek:
            raise KeyStateError(f"no KMS key configured for class {data_class.value}")
        return kek

    def write_key(self, data_class: DataClass, scope: str, period: str) -> DataKey:
        """The active DEK for (class, scope, period), created on first use."""
        _check_scope(scope, period)
        slot = ("active", data_class, scope, period)
        key = self.cache.get(slot)
        if key is not None:
            return key
        record = self.store.active(data_class, scope, period)
        if record is None:
            dek_id = os.urandom(DEK_ID_BYTES)
            kek = self.kek_for(data_class)
            plaintext, wrapped = self.provider.generate_data_key(
                kek, wrap_context(data_class, scope, period, dek_id))
            self.cache.stats.generated += 1
            fresh = KeyRecord(dek_id, data_class, scope, period, kek, wrapped, "active", self.clock())
            record = self.store.insert_active(fresh)
            key = DataKey(record, plaintext, self.budget) if record is fresh else None
        if key is None:
            key = self._unwrap(record)
        self.cache.put(slot, key)
        self.cache.put(("dek", key.dek_id), key)
        return key

    def read_key(self, dek_id: bytes) -> DataKey:
        key = self.cache.get(("dek", dek_id))
        if key is not None:
            return key
        record = self.store.get(dek_id)
        if record is None:
            raise KeyNotFound(dek_id.hex())
        key = self._unwrap(record)
        self.cache.put(("dek", dek_id), key)
        return key

    def read_keys(self, dek_ids: Iterable[bytes]) -> dict[bytes, DataKey]:
        """Each distinct DEK once: a page or an Ask read of N rows costs one unwrap per distinct
        (class, scope, period) key not already cached, never one per row; the uncached ones are
        unwrapped concurrently (KMS round trips overlap instead of adding up)."""
        wanted = list(dict.fromkeys(dek_ids))
        found = {dek_id: self.cache.get(("dek", dek_id)) for dek_id in wanted}
        missing = []
        for dek_id in wanted:
            if found[dek_id] is None:
                record = self.store.get(dek_id)
                if record is None:
                    raise KeyNotFound(dek_id.hex())
                missing.append(record)
        if len(missing) == 1:
            found[missing[0].dek_id] = self._unwrap(missing[0])
        elif missing:
            with ThreadPoolExecutor(max_workers=min(len(missing), self.unwrap_threads)) as pool:
                for record, key in zip(missing, pool.map(self._unwrap, missing)):
                    found[record.dek_id] = key
        for record in missing:
            self.cache.put(("dek", record.dek_id), found[record.dek_id])
        return found  # type: ignore[return-value]

    def warm(self, data_class: Optional[DataClass] = None) -> int:
        """Unwrap every usable DEK (of one class, or all) into the cache, e.g. at API start and
        again before the TTL runs out, so no user read ever waits on KMS. Returns the count."""
        ids = [r.dek_id for r in self.store.records(data_class) if r.state != "destroyed"]
        for dek_id in ids:
            self.cache.drop(("dek", dek_id))
        return len(self.read_keys(ids))

    def session_key_pack(self, dek_ids: Iterable[bytes]) -> bytes:
        """(DEK id || DEK) for each distinct id, for a Postgres session that opens values in the
        database (``plx_crypto_set_keys``, docs/data-protection.md "In-database opening"). Send
        it only as a bind parameter over a Unix socket or TLS, never in statement text."""
        keys = self.read_keys(dek_ids)
        return b"".join(dek_id + key._raw for dek_id, key in keys.items())

    def rotate(self, data_class: DataClass, scope: str, period: str) -> DataKey:
        """Retire the active DEK of (class, scope, period) to decrypt-only and make a new one
        active. Existing ciphertexts stay readable; ``rotation.reencrypt`` moves them."""
        record = self.store.active(data_class, scope, period)
        if record is not None:
            self.store.set_state(record.dek_id, "decrypt_only")
        self.cache.drop(("active", data_class, scope, period))
        return self.write_key(data_class, scope, period)

    def destroy(self, dek_id: bytes) -> None:
        """Mark a DEK destroyed (after its data was re-encrypted): nothing under it opens again
        once this process's cache entry is gone, which this call does at once."""
        record = self.store.get(dek_id)
        if record is None:
            raise KeyNotFound(dek_id.hex())
        self.store.set_state(dek_id, "destroyed")
        self.cache.drop(("dek", dek_id))
        self.cache.drop(("active", record.data_class, record.scope, record.period))

    def index_root(self, name: str = "index-root", period: str = "v1") -> bytes:
        """The blind-index root key (class ``search``), created on first use. Returned as bytes
        because HKDF needs them; ``BlindIndexer`` keeps only the keys it derives."""
        record = self.store.active(DataClass.SEARCH, name, period)
        if record is None:
            dek_id = os.urandom(DEK_ID_BYTES)
            kek = self.kek_for(DataClass.SEARCH)
            plaintext, wrapped = self.provider.generate_data_key(
                kek, wrap_context(DataClass.SEARCH, name, period, dek_id))
            self.cache.stats.generated += 1
            fresh = KeyRecord(dek_id, DataClass.SEARCH, name, period, kek, wrapped, "active",
                              self.clock())
            record = self.store.insert_active(fresh)
            if record is fresh:
                return plaintext
        if record.state == "destroyed":
            raise KeyStateError("the index root key is destroyed")
        self.cache.stats.unwraps += 1
        return self.provider.decrypt(record.kek_id, record.wrapped, record.context)

    def _unwrap(self, record: KeyRecord) -> DataKey:
        if record.state == "destroyed":
            raise KeyStateError(f"data key {record.dek_id.hex()} is destroyed")
        plaintext = self.provider.decrypt(record.kek_id, record.wrapped, record.context)
        self.cache.stats.unwraps += 1
        return DataKey(record, plaintext, self.budget)


def _check_scope(scope: str, period: str) -> None:
    if not scope or not period:
        raise KeyStateError("a data key needs a scope and a period")
