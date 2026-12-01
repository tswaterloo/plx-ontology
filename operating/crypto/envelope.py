"""Field encryption: AES-256-GCM under a per-(class, scope, period) data key, bound to where the
value lives.

Envelope v1 (bytea-friendly, 46 bytes of overhead):

    offset  size  field
    0       1     format version (1)
    1       1     data class code (operating.crypto.classes)
    2       16    data key id (the key-table row that holds the wrapped DEK)
    18      12    nonce, fresh from os.urandom for every encryption
    30      n+16  AES-GCM ciphertext and 128-bit tag

Associated data = the 30 header bytes + length-prefixed (table, column, row key, scope). The
header carries the key id and class, so a changed key reference, a value copied to another
row, column, table or owner scope, or any flipped bit fails authentication.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import struct
from typing import Iterable, Optional, Sequence, Union

from cryptography.exceptions import InvalidTag

from operating.crypto.classes import DataClass
from operating.crypto.errors import CryptoError, DecryptError, FormatError
from operating.crypto.keys import DEK_ID_BYTES, DataKey, KeyRing

ENVELOPE_V1 = 1
NONCE_BYTES = 12
TAG_BYTES = 16
_HEADER = struct.Struct(f">BB{DEK_ID_BYTES}s{NONCE_BYTES}s")
HEADER_BYTES = _HEADER.size
OVERHEAD_BYTES = HEADER_BYTES + TAG_BYTES
_AAD_LABEL = b"plx-envelope-v1\x00"


@dataclass(frozen=True)
class Field:
    """Where a value lives: its class, table, column and owner scope (a mailbox, team or group
    id; an opaque id, never a name). The row key is given per value."""
    data_class: DataClass
    table: str
    column: str
    scope: str


@dataclass(frozen=True)
class Header:
    version: int
    data_class: DataClass
    dek_id: bytes
    nonce: bytes


@dataclass(frozen=True)
class Unreadable:
    """A value ``open_many(strict=False)`` could not open, with the typed reason: shown as
    unreadable to the caller, never as an empty value."""
    row_key: str
    error: CryptoError


def parse_header(blob: bytes) -> Header:
    if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) < OVERHEAD_BYTES:
        raise FormatError("not an envelope: too short")
    version, code, dek_id, nonce = _HEADER.unpack_from(blob)
    if version != ENVELOPE_V1:
        raise FormatError(f"unknown envelope version {version}")
    try:
        data_class = DataClass.from_code(code)
    except ValueError as error:
        raise FormatError(str(error)) from error
    return Header(version, data_class, bytes(dek_id), bytes(nonce))


def _lp(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">I", len(raw)) + raw


def associated_data(header_bytes: bytes, field: Field, row_key: str) -> bytes:
    return (_AAD_LABEL + bytes(header_bytes) + _lp(field.table) + _lp(field.column)
            + _lp(row_key) + _lp(field.scope))


class Envelope:
    """Seal and open field values through one ``KeyRing``."""

    def __init__(self, keyring: KeyRing):
        self.keyring = keyring

    def seal(self, field: Field, row_key: str, plaintext: Union[bytes, str], period: str) -> bytes:
        """Encrypt under the active DEK of (field class, field scope, period)."""
        data = plaintext.encode("utf-8") if isinstance(plaintext, str) else bytes(plaintext)
        key = self.keyring.write_key(field.data_class, field.scope, period)
        return seal_with(key, field, row_key, data)

    def open(self, field: Field, row_key: str, blob: bytes) -> bytes:
        header = parse_header(blob)
        return _open_with(self.keyring.read_key(header.dek_id), header, field, row_key, blob)

    def open_many(self, field: Field, items: Iterable[tuple[str, bytes]], strict: bool = True
                  ) -> list[Union[bytes, Unreadable]]:
        """Open a batch (a page, an Ask read): every header is parsed first and each distinct
        DEK is fetched once, so N rows cost at most one unwrap per distinct key, never one per
        row. ``strict`` raises the first failure; otherwise a failed row is an ``Unreadable``
        in its place and every other row is still returned."""
        rows = list(items)
        headers: list[Union[Header, CryptoError]] = []
        for _row_key, blob in rows:
            try:
                headers.append(parse_header(blob))
            except FormatError as error:
                if strict:
                    raise
                headers.append(error)
        keys = {}
        for dek_id in dict.fromkeys(h.dek_id for h in headers if isinstance(h, Header)):
            try:
                keys[dek_id] = self.keyring.read_key(dek_id)
            except CryptoError as error:
                if strict:
                    raise
                keys[dek_id] = error
        out: list[Union[bytes, Unreadable]] = []
        for (row_key, blob), header in zip(rows, headers):
            key = keys.get(header.dek_id) if isinstance(header, Header) else header
            try:
                if isinstance(key, CryptoError):
                    raise key
                out.append(_open_with(key, header, field, row_key, blob))
            except CryptoError as error:
                if strict:
                    raise
                out.append(Unreadable(row_key, error))
        return out


def open_rows(keyring: KeyRing, field: Field, row_keys: Sequence[str],
              blobs: Sequence[bytes]) -> list[bytes]:
    """``Envelope.open_many(strict=True)`` for many values of one field, with the per-value
    work cut to the AEAD call: the field's parts of the associated data are encoded once,
    each distinct header prefix (version, class, key id) is parsed and its key fetched once.
    Same format, same associated data (``associated_data``), same refusals: any value that
    fails raises."""
    if len(row_keys) != len(blobs):
        raise FormatError("as many row keys as values")
    mid = _lp(field.table) + _lp(field.column)
    tail = _lp(field.scope)
    keys: dict[bytes, object] = {}
    out = []
    for row_key, blob in zip(row_keys, blobs):
        if len(blob) < OVERHEAD_BYTES:
            raise FormatError("not an envelope: too short")
        prefix = bytes(blob[:18])
        aead = keys.get(prefix)
        if aead is None:
            header = parse_header(blob)
            key = keyring.read_key(header.dek_id)
            if header.data_class != field.data_class or key.data_class != field.data_class \
                    or key.scope != field.scope:
                raise DecryptError("envelope does not belong to this field's class and scope")
            aead = keys[prefix] = key.aead
        raw = row_key.encode("utf-8")
        aad = (_AAD_LABEL + blob[:HEADER_BYTES] + mid + struct.pack(">I", len(raw)) + raw
               + tail)
        try:
            out.append(aead.decrypt(blob[18:HEADER_BYTES], blob[HEADER_BYTES:], aad))
        except InvalidTag as error:
            raise DecryptError("authentication failed (tampered, wrong key or wrong place)"
                               ) from error
    return out


def seal_with(key: DataKey, field: Field, row_key: str, data: bytes) -> bytes:
    if key.data_class != field.data_class or key.scope != field.scope:
        raise CryptoError("data key does not belong to this field's class and scope")
    key.consume()
    nonce = os.urandom(NONCE_BYTES)
    header = _HEADER.pack(ENVELOPE_V1, field.data_class.code, key.dek_id, nonce)
    return header + key.aead.encrypt(nonce, data, associated_data(header, field, row_key))


def _open_with(key: Optional[DataKey], header: Header, field: Field, row_key: str,
               blob: bytes) -> bytes:
    if key is None:
        raise DecryptError("no data key for this envelope")
    if header.data_class != field.data_class or key.data_class != field.data_class \
            or key.scope != field.scope:
        raise DecryptError("envelope does not belong to this field's class and scope")
    view = memoryview(blob)
    try:
        return key.aead.decrypt(header.nonce, bytes(view[HEADER_BYTES:]),
                                associated_data(view[:HEADER_BYTES], field, row_key))
    except InvalidTag as error:
        raise DecryptError("authentication failed (tampered, wrong key or wrong place)") from error


def key_ids(blobs: Sequence[bytes]) -> set[bytes]:
    """The distinct data keys a set of envelopes needs (for prefetch and rotation planning)."""
    return {parse_header(b).dek_id for b in blobs}
