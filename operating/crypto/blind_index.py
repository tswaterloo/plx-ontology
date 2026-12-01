"""Blind index: exact-match search over encrypted values without storing or sending plaintext.

token = 0x01 || HMAC-SHA256(k, normalise(kind, value)), with
k = HKDF-SHA256(root, salt="plx-blind-index-v1", info=class|scope|kind).

The root index key is a DEK of class ``search`` (KMS-wrapped under the search KMS key, separate
from content and vault keys); per-(class, scope, kind) keys mean the same email address has
unrelated tokens in two mailboxes and as two kinds. A search over several scopes computes one
token per scope the reader may read (about a microsecond each).

Leakage (stated, see docs/data-protection.md and IACR ePrint 2017/024): within one scope and
kind, equal values have equal tokens, so someone holding the database learns which rows share a
value and how often each token occurs (frequency), and can confirm a guessed value only with
the index key. No order, no prefix, no substring is revealed; nothing in this library uses
order-preserving or deterministic content encryption.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import hmac
import re
import struct
import threading
import unicodedata
from typing import Callable, Iterable, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from operating.crypto.classes import DataClass
from operating.crypto.errors import NormalisationError

TOKEN_V1 = 1
_SALT = b"plx-blind-index-v1"
# guard-ok: phone-extension notation (ITU-T E.123 "ext."/"x"), syntax parsing, not meaning
_EXTENSION = re.compile(r"\s*(?:ext\.?|extension|x|#)\s*(\d{1,6})\s*$", re.IGNORECASE)
_PHONE_CHARS = re.compile(r"[0-9 ()./\-+]+")


@dataclass(frozen=True)
class PhonePlan:
    """How a number written without a country code is read: explicit configuration, never a
    guess from the number. North America: country code 1, trunk prefix 1, 10 national digits."""
    country_code: str
    trunk_prefix: str = ""
    national_length: Optional[int] = None


NANP = PhonePlan("1", "1", 10)


def normalise_email(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).strip()
    if text.lower().startswith("mailto:"):
        text = text[len("mailto:"):]
    text = text.strip().strip("<>").strip().lower()
    local, at, domain = text.rpartition("@")
    domain = domain.rstrip(".")
    if not at or not local or not domain or "@" in local or any(c.isspace() for c in text) \
            or "." not in domain:
        raise NormalisationError("not an email address")
    return f"{local}@{domain}"


def normalise_phone(value: str, plan: Optional[PhonePlan]) -> str:
    """E.164 digits with a leading +, and ``;ext=N`` when an extension is written."""
    text = unicodedata.normalize("NFKC", value).strip()
    ext = ""
    match = _EXTENSION.search(text)
    if match:
        ext, text = match.group(1), text[:match.start()]
    if not text or not _PHONE_CHARS.fullmatch(text):
        raise NormalisationError("not a phone number")
    international = text.lstrip().startswith(("+", "00"))
    digits = re.sub(r"\D", "", text)
    if text.lstrip().startswith("00"):
        digits = digits[2:]
    if not international:
        if plan is None:
            raise NormalisationError("phone number without a country code and no phone plan")
        if (plan.trunk_prefix and plan.national_length is not None
                and len(digits) == plan.national_length + len(plan.trunk_prefix)
                and digits.startswith(plan.trunk_prefix)):
            digits = digits[len(plan.trunk_prefix):]
        if plan.national_length is not None and len(digits) != plan.national_length:
            raise NormalisationError("phone number has the wrong length for its plan")
        digits = plan.country_code + digits
    if not 7 <= len(digits) <= 15:  # E.164: at most 15 digits
        raise NormalisationError("phone number has the wrong length")
    return "+" + digits + (f";ext={ext}" if ext else "")


def normalise_person_name(value: str) -> str:
    """Accents dropped, case folded, punctuation other than - and ' turned to spaces, spaces
    collapsed. Word order is kept: "Smith, John" and "John Smith" are different tokens."""
    text = unicodedata.normalize("NFKD", value)
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    text = "".join(c if c.isalnum() or c in "-'" else " " for c in text)
    text = " ".join(text.split())
    if not any(c.isalnum() for c in text):
        raise NormalisationError("empty name")
    return text


def normalise_doc_number(value: str) -> str:
    """Upper case with spaces, -, _, /, . and # removed: "po-100 109" == "PO100109"."""
    text = unicodedata.normalize("NFKC", value).upper()
    text = "".join(c for c in text if not c.isspace() and c not in "-_/.#")
    if not text or not text.isalnum():
        raise NormalisationError("not a document number")
    return text


def normalise_postal_address(value: str) -> str:
    """Accents kept, case folded, punctuation other than # - / turned to spaces, spaces
    collapsed: "12 King St., Unit 4" == "12 king st unit 4". Abbreviations are not expanded
    (St / Street stay different: no word list decides what a word means)."""
    text = unicodedata.normalize("NFKC", value).casefold()
    text = "".join(c if c.isalnum() or c in "#-/" else " " for c in text)
    text = " ".join(text.split())
    if not any(c.isalnum() for c in text):
        raise NormalisationError("empty address")
    return text


def normalise_exact(value: str) -> str:
    """The value exactly as written (the vault's per-form identity, so a revealed value is
    byte for byte what was stored); only an empty value is refused."""
    if not value:
        raise NormalisationError("empty value")
    return value


KINDS = ("email", "phone", "person_name", "doc_number", "postal_address")
EXACT = "exact"   # the vault's identity of one written form (not a search kind)


def normalise(kind: str, value: str, phone_plan: Optional[PhonePlan] = None) -> str:
    if not isinstance(value, str):
        raise NormalisationError("value is not text")
    if kind == "email":
        return normalise_email(value)
    if kind == "phone":
        return normalise_phone(value, phone_plan)
    if kind == "person_name":
        return normalise_person_name(value)
    if kind == "doc_number":
        return normalise_doc_number(value)
    if kind == "postal_address":
        return normalise_postal_address(value)
    if kind == EXACT:
        return normalise_exact(value)
    raise NormalisationError(f"unknown blind-index kind {kind!r}")


def _info(data_class: DataClass, scope: str, kind: str) -> bytes:
    parts = []
    for text in (data_class.value, scope, kind):
        raw = text.encode("utf-8")
        parts.append(struct.pack(">I", len(raw)) + raw)
    return b"".join(parts)


class BlindIndexer:
    """Tokens from a root index key. ``root`` is a callable so the key is fetched (unwrapped by
    KMS) only when first needed; see ``KeyRing.index_root``."""

    def __init__(self, root: Callable[[], bytes], phone_plan: Optional[PhonePlan] = None,
                 max_cached_keys: int = 100_000):
        self._root_source = root
        self._root: Optional[bytes] = None
        self.phone_plan = phone_plan
        self._keys: "OrderedDict[tuple, bytes]" = OrderedDict()
        self._max = max_cached_keys
        self._lock = threading.Lock()

    def _key(self, data_class: DataClass, scope: str, kind: str) -> bytes:
        slot = (data_class, scope, kind)
        with self._lock:
            key = self._keys.get(slot)
            if key is not None:
                self._keys.move_to_end(slot)
                return key
            if self._root is None:
                self._root = self._root_source()
            key = HKDF(hashes.SHA256(), 32, _SALT, _info(data_class, scope, kind)).derive(self._root)
            self._keys[slot] = key
            if len(self._keys) > self._max:
                self._keys.popitem(last=False)  # re-derived on next use; nothing is lost
            return key

    def token(self, data_class: DataClass, scope: str, kind: str, value: str) -> bytes:
        if not scope:
            raise NormalisationError("a blind index needs a scope")
        normal = normalise(kind, value, self.phone_plan)
        mac = hmac.new(self._key(data_class, scope, kind), normal.encode("utf-8"), hashlib.sha256)
        return bytes([TOKEN_V1]) + mac.digest()

    def tokens(self, data_class: DataClass, scopes: Iterable[str], kind: str,
               value: str) -> dict[str, bytes]:
        """The token of one value in each scope a reader may search."""
        return {scope: self.token(data_class, scope, kind, value) for scope in scopes}
