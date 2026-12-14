"""Data-level protection for personal data and communications content (library only; nothing
is wired into a live table, capture, API route or migration yet). Full design, DDL, leakage and
measured costs: docs/data-protection.md.

Goal: someone holding the Postgres database, a dump, a backup or a replica (and an AI to read
it) learns no names, email addresses, phone numbers or message/attachment text; one stolen key
exposes one class, one owner scope and one month, not the rest.

Design
1. Envelope (``envelope``): AES-256-GCM (``cryptography``), fresh 96-bit nonce from os.urandom
   per value, AAD = header (version, class, DEK id, nonce) + table, column, row key, scope, so a
   value copied elsewhere or a changed key reference fails. 46 bytes overhead, bytea-friendly.
   Version 2 also binds the row's access label (``AccessLabel``: access_class, handle), so a
   row relabelled in the database does not open through the crypto service's door.
2. Keys (``keys``): one KMS key (KEK) per data class (``classes``: comms, identity, search,
   backup); data keys (DEKs) per (class, owner scope, period), stored only KMS-wrapped in a key
   table, wrapped under an encryption context of (class, scope, period, DEK id). One active DEK
   per (class, scope, period); at most 2**32 seals per DEK per process (GCM random-nonce bound).
3. Providers: ``kms.AwsKmsProvider`` (stdlib SigV4, IMDSv2 instance-role credentials, the one
   pinned sender ``kms_sender``); ``local.LocalDevProvider`` for tests only (explicit flag).
   No key material in env vars, code or config: config holds KMS key ids only.
4. ``keys.DekCache``: unwrapped DEKs in process memory only, LRU + TTL, hit/miss counters.
   ``Envelope.open_many`` opens a page or an Ask read with one unwrap per distinct DEK, never
   one KMS call per row.
5. Blind index (``blind_index``): HMAC-SHA256 tokens, keys HKDF-derived per (class, scope, kind)
   from a root index key that is a separate KMS-wrapped ``search`` DEK; normalisers for email,
   phone, person name, document number; unknown kinds and unparseable values fail closed.
   Leaks equality and frequency within one scope and kind; nothing order-preserving anywhere.
6. Vault (``vault``): one random token per written form (exact blind index) with a match index
   of the kind's normal form; values sealed under the identity class; every detokenize recorded
   in the same statement that returns the sealed values (``vault_pg``, its own database).
   ``identity``: the switch (``PLX_IDENTITY_VAULT``, off), the identity columns, tokenising where
   rows are written and the one reveal at the edge (docs/identity-vault.md); ``reveal``: the
   operator CLI through the audited door.
7. Rotation (``rotation``): rewrap DEKs under a new KEK without touching data; re-encrypt data
   to a new DEK in batches (iterator).
8. Business rules (11-30): (a) nothing the app does gets weaker or slower: encryption is
   transparent, the app's service identity decrypts for every reader its permission door
   allows, batch opening keeps reads at one unwrap per key; (b) ``operator_door``: developers
   and coding agents read plaintext through the app's keys with an audit record per read,
   revoked by one switch (policy file, or the operator principal out of the KMS key policy).
9. In-database opening for Ask's model-written SQL: the same envelope opens inside Postgres
   through a small C extension holding session-loaded keys (``KeyRing.session_key_pack``;
   prototype in tools/crypto_pg_proto/, adviser decision D1).
"""
from __future__ import annotations

from operating.crypto.blind_index import BlindIndexer, PhonePlan, normalise
from operating.crypto.classes import DataClass
from operating.crypto.envelope import AccessLabel, Envelope, Field, Unreadable
from operating.crypto.errors import (AccessDenied, AuditError, CryptoError, DecryptError,
                                     FormatError, KeyNotFound, KeyStateError, LabelError,
                                     NormalisationError, ProviderDisabled, ProviderError)
from operating.crypto.keys import DekCache, KeyRing, MemoryKeyStore

__all__ = [
    "AccessDenied", "AccessLabel", "AuditError", "BlindIndexer", "CryptoError", "DataClass", "DecryptError",
    "DekCache", "Envelope", "Field", "FormatError", "KeyNotFound", "KeyRing", "KeyStateError",
    "LabelError", "MemoryKeyStore", "NormalisationError", "PhonePlan", "ProviderDisabled", "ProviderError",
    "Unreadable", "normalise",
]
