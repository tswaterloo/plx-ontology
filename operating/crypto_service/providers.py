"""Who wraps the class x month data keys, chosen by ONE setting (``provider`` in the service
config), with the same calls in every case (``generate_data_key``, ``decrypt``, ``encrypt``,
``reencrypt``; ``operating.crypto.keys.KeyProvider``):

* ``kms-emulator``: the loopback KMS of ``kms_emulator`` (development and the benchmark; needs
  ``PLX_CRYPTO_FAKE_AWS=1``, which the sender requires for a loopback URL);
* ``interim``: a 256-bit KEK per level held as a systemd credential of the crypto service's own
  user (``LoadCredential=``; read from ``$CREDENTIALS_DIRECTORY``), used until the KMS keys
  exist. Residual, stated: the KEK is on the box, so root on the box can read it;
* ``aws-kms``: AWS KMS through ``operating.crypto.kms`` (SigV4, the instance role, the one
  pinned sender).

Interim-wrapped keys move under KMS with ``operating.crypto.rotation.rewrap_deks`` through
``RoutingProvider`` (the data key is unwrapped by the interim KEK and wrapped by KMS Encrypt
under the same context): the key table changes, no envelope does.

Encryption context (FINAL-PLAN L1): exactly ``{class, month, purpose}``, never personal data.
``ClassMonthContext`` maps the key table's record to it and refuses anything else (a scope
other than the class-wide one, a period that is not a month), so a key of another class,
month or purpose never unwraps (KMS and the interim provider bind the context to the wrapped
blob).

Encrypt-only capture (L2): ``CaptureWrapProvider`` wraps a fresh batch key to the service's
X25519 public key (interim) or calls KMS GenerateDataKey under a principal without Decrypt
(``aws-kms``/``kms-emulator``); it has no way to unwrap what it wrapped.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from operating.crypto.classes import DataClass
from operating.crypto.errors import ProviderDisabled, ProviderError

MONTH = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")
CLASS_WIDE_SCOPE = "all"        # keys are per class x month, never per owner
PURPOSE_MONTH, PURPOSE_INDEX, PURPOSE_CAPTURE = "month-key", "index-root", "capture-batch"
PURPOSES = (PURPOSE_MONTH, PURPOSE_INDEX, PURPOSE_CAPTURE)
CAPTURE_SCOPE = CLASS_WIDE_SCOPE + ":" + PURPOSE_CAPTURE + ":"   # + the batch id
# KMS key per classification level (AWS guidance: at least one key per level, used by
# different principals): K1 Confidential, K2 Restricted, K3 Backup.
LEVELS = {DataClass.COMMS: "K1", DataClass.IDENTITY: "K1", DataClass.SEARCH: "K1",
          DataClass.RESTRICTED: "K2", DataClass.BACKUP: "K3", DataClass.CONFIDENTIAL: "K1"}
PROVIDERS = ("kms-emulator", "interim", "aws-kms")
INTERIM_PREFIX, CAPTURE_PREFIX = "interim:", "interim-capture:"
CAPTURE_CREDENTIAL = "capture-x25519"
_WRAP_V1, _CAPTURE_V1 = b"PLXI1", b"PLXC1"


class ConfigError(ProviderError):
    def __init__(self, message: str):
        super().__init__("ConfigError", message)


def canonical(context: Mapping[str, str]) -> bytes:
    return json.dumps(dict(context), sort_keys=True, separators=(",", ":")).encode("utf-8")


def service_context(context: Mapping[str, str]) -> dict[str, str]:
    """The key table's context (``keys.wrap_context``: class, scope, period, key id) as the
    service's KMS context {class, month, purpose}. Refuses any other shape."""
    try:
        data_class = DataClass(context["plx:class"])
        scope, period = context["plx:scope"], context["plx:period"]
    except (KeyError, ValueError) as error:
        raise ProviderError("ContextRefused", "not a key-table context") from error
    if scope == CLASS_WIDE_SCOPE and MONTH.match(period):
        purpose = PURPOSE_MONTH
    elif scope.startswith(CAPTURE_SCOPE) and len(scope) > len(CAPTURE_SCOPE) \
            and MONTH.match(period):
        purpose = PURPOSE_CAPTURE
    elif data_class == DataClass.SEARCH and scope.startswith("index-root"):
        purpose = PURPOSE_INDEX
    else:
        raise ProviderError("ContextRefused",
                            "a data key is per class x month (scope 'all', period YYYY-MM)")
    return {"class": data_class.value, "month": period, "purpose": purpose}


class ClassMonthContext:
    """A provider seen through the service's context rule (``service_context``)."""

    def __init__(self, inner: Any):
        self.inner = inner

    def generate_data_key(self, kek_id: str, context: Mapping[str, str]) -> tuple[bytes, bytes]:
        return self.inner.generate_data_key(kek_id, service_context(context))

    def decrypt(self, kek_id: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        return self.inner.decrypt(kek_id, wrapped, service_context(context))

    def encrypt(self, kek_id: str, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        return self.inner.encrypt(kek_id, plaintext, service_context(context))

    def reencrypt(self, source_kek_id: str, wrapped: bytes, context: Mapping[str, str],
                  dest_kek_id: str) -> bytes:
        return self.inner.reencrypt(source_kek_id, wrapped, service_context(context),
                                    dest_kek_id)


def _read_credential(directory: Path, name: str) -> bytes:
    path = directory / name
    try:
        info = path.stat()
    except FileNotFoundError as error:
        raise ConfigError(f"credential {name} is not loaded (LoadCredential=)") from error
    if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigError(f"credential {name} is readable by group or others")
    if info.st_uid != os.geteuid():
        raise ConfigError(f"credential {name} is not owned by this process's user")
    raw = path.read_bytes()
    if len(raw) != 32:   # else the hex form (64 digits, a newline allowed); raw bytes are never stripped
        try:
            raw = bytes.fromhex(raw.decode("ascii").strip())
        except ValueError as error:
            raise ConfigError(f"credential {name} is neither 32 bytes nor 64 hex digits") from error
    if len(raw) != 32:
        raise ConfigError(f"credential {name} is not 256 bits")
    return raw


class InterimKekProvider:
    """KEKs from systemd credentials (``$CREDENTIALS_DIRECTORY/<name>``, 32 bytes raw or 64
    hex), one per level: ``interim:K1`` reads credential ``kek-K1``. The wrapped form binds the
    KEK id and the context (AES-GCM AAD), as KMS does. It also holds the private half of the
    capture wrapping key (``capture-x25519``) so it can open capture batches."""

    def __init__(self, directory: Optional[Path] = None, levels: tuple[str, ...] = ("K1", "K2")):
        where = directory or os.environ.get("CREDENTIALS_DIRECTORY")
        if not where:
            raise ConfigError("CREDENTIALS_DIRECTORY is not set (run under systemd with "
                              "LoadCredential=)")
        self._dir = Path(where)
        self._keks = {INTERIM_PREFIX + lv: AESGCM(_read_credential(self._dir, f"kek-{lv}"))
                      for lv in levels}
        self._capture: Optional[X25519PrivateKey] = None
        if (self._dir / CAPTURE_CREDENTIAL).exists():
            self._capture = X25519PrivateKey.from_private_bytes(
                _read_credential(self._dir, CAPTURE_CREDENTIAL))

    def capture_public_key(self) -> bytes:
        if self._capture is None:
            raise ConfigError(f"credential {CAPTURE_CREDENTIAL} is not loaded")
        return self._capture.public_key().public_bytes(serialization.Encoding.Raw,
                                                       serialization.PublicFormat.Raw)

    def _kek(self, kek_id: str) -> AESGCM:
        kek = self._keks.get(kek_id)
        if kek is None:
            raise ProviderError("NotFoundException", f"no interim KEK {kek_id}")
        return kek

    def _aad(self, kek_id: str, context: Mapping[str, str]) -> bytes:
        return _WRAP_V1 + kek_id.encode("utf-8") + b"\x00" + canonical(context)

    def encrypt(self, kek_id: str, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        nonce = os.urandom(12)
        return _WRAP_V1 + nonce + self._kek(kek_id).encrypt(nonce, plaintext,
                                                             self._aad(kek_id, context))

    def generate_data_key(self, kek_id: str, context: Mapping[str, str]) -> tuple[bytes, bytes]:
        plaintext = os.urandom(32)
        return plaintext, self.encrypt(kek_id, plaintext, context)

    def decrypt(self, kek_id: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        if kek_id.startswith(CAPTURE_PREFIX):
            if self._capture is None:
                raise ConfigError(f"credential {CAPTURE_CREDENTIAL} is not loaded")
            return open_capture_wrap(self._capture, wrapped, context)
        if not wrapped.startswith(_WRAP_V1):
            raise ProviderError("InvalidCiphertextException", "not an interim-wrapped key")
        body = wrapped[len(_WRAP_V1):]
        try:
            return self._kek(kek_id).decrypt(body[:12], body[12:], self._aad(kek_id, context))
        except InvalidTag as error:
            raise ProviderError("InvalidCiphertextException", "wrong key or context") from error

    def reencrypt(self, source_kek_id: str, wrapped: bytes, context: Mapping[str, str],
                  dest_kek_id: str) -> bytes:
        return self.encrypt(dest_kek_id, self.decrypt(source_kek_id, wrapped, context), context)


def _capture_key(shared: bytes, ephemeral: bytes, context: Mapping[str, str]) -> bytes:
    return HKDF(hashes.SHA256(), 32, ephemeral, b"plx-capture-wrap-v1" + canonical(context)
                ).derive(shared)


def open_capture_wrap(private: X25519PrivateKey, wrapped: bytes,
                      context: Mapping[str, str]) -> bytes:
    if not wrapped.startswith(_CAPTURE_V1) or len(wrapped) < len(_CAPTURE_V1) + 32 + 12 + 16:
        raise ProviderError("InvalidCiphertextException", "not a capture-wrapped key")
    body = wrapped[len(_CAPTURE_V1):]
    ephemeral, nonce, sealed = body[:32], body[32:44], body[44:]
    shared = private.exchange(X25519PublicKey.from_public_bytes(ephemeral))
    try:
        return AESGCM(_capture_key(shared, ephemeral, context)).decrypt(
            nonce, sealed, canonical(context))
    except InvalidTag as error:
        raise ProviderError("InvalidCiphertextException", "wrong key or context") from error


class CaptureWrapProvider:
    """Encrypt-only (interim): batch keys wrapped to the service's X25519 public key. There is
    no private key here, so ``decrypt`` can only refuse."""

    def __init__(self, public_key: bytes):
        self._public = X25519PublicKey.from_public_bytes(public_key)

    def generate_data_key(self, kek_id: str, context: Mapping[str, str]) -> tuple[bytes, bytes]:
        if not kek_id.startswith(CAPTURE_PREFIX):
            raise ProviderError("AccessDeniedException", "capture wraps only to the capture key")
        dek = os.urandom(32)
        eph = X25519PrivateKey.generate()
        ephemeral = eph.public_key().public_bytes(serialization.Encoding.Raw,
                                                  serialization.PublicFormat.Raw)
        nonce = os.urandom(12)
        sealed = AESGCM(_capture_key(eph.exchange(self._public), ephemeral, context)).encrypt(
            nonce, dek, canonical(context))
        return dek, _CAPTURE_V1 + ephemeral + nonce + sealed

    def decrypt(self, kek_id: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        raise ProviderError("AccessDeniedException", "the capture principal has no Decrypt")

    def encrypt(self, *args: Any, **kwargs: Any) -> bytes:
        raise ProviderError("AccessDeniedException", "the capture principal only generates keys")

    reencrypt = encrypt


class RoutingProvider:
    """Interim and KMS side by side, chosen by the KEK id a key record names, so a key table
    holding both opens both and ``rotation.rewrap_deks`` moves interim keys under KMS."""

    def __init__(self, interim: Optional[Any], kms: Optional[Any]):
        self.interim, self.kms = interim, kms

    def _for(self, kek_id: str) -> Any:
        target = self.interim if kek_id.startswith((INTERIM_PREFIX, CAPTURE_PREFIX)) else self.kms
        if target is None:
            raise ProviderError("NotConfigured", f"no provider for key {kek_id}")
        return target

    def generate_data_key(self, kek_id: str, context: Mapping[str, str]) -> tuple[bytes, bytes]:
        return self._for(kek_id).generate_data_key(kek_id, context)

    def decrypt(self, kek_id: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        return self._for(kek_id).decrypt(kek_id, wrapped, context)

    def encrypt(self, kek_id: str, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        return self._for(kek_id).encrypt(kek_id, plaintext, context)

    def reencrypt(self, source_kek_id: str, wrapped: bytes, context: Mapping[str, str],
                  dest_kek_id: str) -> bytes:
        source, dest = self._for(source_kek_id), self._for(dest_kek_id)
        if source is dest:
            return source.reencrypt(source_kek_id, wrapped, context, dest_kek_id)
        return dest.encrypt(dest_kek_id, source.decrypt(source_kek_id, wrapped, context), context)


class StaticCredentials:
    """Credentials from a file of the service user (``{"access_key_id", "secret_access_key"}``,
    mode 600): the emulator's principals only. AWS uses the instance role (IMDS)."""

    def __init__(self, path: Path):
        from operating.crypto.kms import Credentials
        info = Path(path).stat()
        if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ConfigError(f"{path} is readable by group or others")
        data = json.loads(Path(path).read_text("utf-8"))
        self._creds = Credentials(data["access_key_id"], data["secret_access_key"],
                                  data.get("session_token"))

    def credentials(self):
        return self._creds


def kms_provider(cfg: Mapping[str, Any], credentials: Optional[Any] = None) -> Any:
    from operating.crypto.kms import AwsKmsProvider
    kind = cfg["provider"]
    if kind == "kms-emulator":
        if os.environ.get("PLX_CRYPTO_FAKE_AWS") != "1":
            raise ProviderDisabled("the KMS emulator needs PLX_CRYPTO_FAKE_AWS=1 (never deployed)")
        creds = credentials or StaticCredentials(Path(cfg["credentials_file"]))
        return AwsKmsProvider(cfg.get("region", "us-east-1"), creds,
                              endpoint=cfg["endpoint"], timeout=float(cfg.get("timeout", 5.0)))
    if kind == "aws-kms":
        return AwsKmsProvider(cfg["region"], credentials, timeout=float(cfg.get("timeout", 5.0)))
    raise ConfigError(f"not a KMS provider: {kind!r}")


def build(cfg: Mapping[str, Any], *, credentials: Optional[Any] = None,
          interim_dir: Optional[Path] = None) -> tuple[Any, dict[DataClass, str]]:
    """(the provider seen through the context rule, the KEK id per class) for ``cfg``:
    ``{"provider": one of PROVIDERS, "keks": {"K1": id, "K2": id}, ...}``. Interim keys already
    in the key table keep opening after the switch to KMS (``interim_dir`` still given)."""
    kind = cfg.get("provider")
    if kind not in PROVIDERS:
        raise ConfigError(f"provider must be one of {PROVIDERS}, not {kind!r}")
    keks_by_level = dict(cfg.get("keks") or {})
    if kind == "interim":
        keks_by_level = {lv: INTERIM_PREFIX + lv for lv in ("K1", "K2")}
        interim = InterimKekProvider(interim_dir)
        inner: Any = RoutingProvider(interim, None)
    else:
        interim = None
        if interim_dir is not None or cfg.get("interim_still_open"):
            interim = InterimKekProvider(interim_dir)
        inner = RoutingProvider(interim, kms_provider(cfg, credentials))
    keks = {c: keks_by_level[lv] for c, lv in LEVELS.items() if lv in keks_by_level}
    if DataClass.COMMS not in keks:
        raise ConfigError("no K1 key configured")
    return ClassMonthContext(inner), keks


def load_config(path: Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text("utf-8"))
    if not isinstance(data, dict):
        raise ConfigError("service config is not an object")
    return data

