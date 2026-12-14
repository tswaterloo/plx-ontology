"""Typed failures of the data-protection library. Every failure raises one of these; nothing
returns an empty value in place of a refusal or a broken ciphertext."""
from __future__ import annotations


class CryptoError(Exception):
    """Base of every data-protection failure."""


class FormatError(CryptoError):
    """A blob is not an envelope this library writes (wrong version, short, bad header)."""


class DecryptError(CryptoError):
    """Authentication failed: tampered bytes, a wrong key, or a context (AAD) that does not
    match where the ciphertext claims to live (for example a value copied to another row)."""


class LabelError(DecryptError):
    """An envelope whose access-label binding does not match how it is opened: a label-bound
    (v2) value opened without its row's label, or an unbound (v1) value opened where the row's
    label must be checked (the crypto service's door). Refused, never opened."""


class KeyNotFound(CryptoError):
    """The envelope names a data key the key table does not hold."""


class KeyStateError(CryptoError):
    """A data key exists but may not be used this way (destroyed, or not active for writing),
    or a key's per-process use budget is spent."""


class ProviderError(CryptoError):
    """The key provider (AWS KMS, the dev provider) refused or failed. ``code`` is the
    provider's error type (for KMS the ``__type``), never key material."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class ProviderDisabled(CryptoError):
    """A provider that may not run here (the dev provider without its explicit flag)."""


class NormalisationError(CryptoError):
    """A value that cannot be normalised for a blind index (empty, not an email, not a phone
    number, an unknown kind). Never indexed under a guessed form."""


class AccessDenied(CryptoError):
    """A reader or principal the vault or the operator door does not allow; or the door is off."""


class AuditError(CryptoError):
    """The access record could not be written, so the read was not done (audit fails closed)."""
