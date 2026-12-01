"""``LocalDevProvider``: KEKs in a local key file, for tests and the benchmark only.

It refuses to run unless ``PLX_CRYPTO_LOCAL_DEV=1`` is set, and refuses a key file that other
users can read. A key file next to the data protects nothing against a stolen disk, which is why
production uses ``AwsKmsProvider``. It mirrors KMS semantics: a wrapped DEK opens only under the
same KEK and the same encryption context.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
from typing import Iterable, Mapping

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from operating.crypto.errors import ProviderDisabled, ProviderError

LOCAL_DEV_FLAG = "PLX_CRYPTO_LOCAL_DEV"
_WRAP_NONCE = 12


def _require_flag() -> None:
    if os.environ.get(LOCAL_DEV_FLAG) != "1":
        raise ProviderDisabled(f"LocalDevProvider is for tests only; set {LOCAL_DEV_FLAG}=1")


def _aad(kek_id: str, context: Mapping[str, str]) -> bytes:
    return json.dumps({"kek": kek_id, "ctx": dict(context)}, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


class LocalDevProvider:
    def __init__(self, key_file: Path):
        _require_flag()
        path = Path(key_file)
        mode = path.stat().st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ProviderDisabled(f"dev key file {path} is readable by others (chmod 600)")
        data = json.loads(path.read_text("utf-8"))
        self._keks = {kek: AESGCM(bytes.fromhex(hexkey)) for kek, hexkey in data["keks"].items()}

    @staticmethod
    def create_key_file(path: Path, kek_ids: Iterable[str]) -> Path:
        """Write a new dev key file (mode 600) holding a random 256-bit KEK per id."""
        _require_flag()
        body = json.dumps({"keks": {k: os.urandom(32).hex() for k in kek_ids}}).encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
        return Path(path)

    def _kek(self, kek_id: str) -> AESGCM:
        kek = self._keks.get(kek_id)
        if kek is None:
            raise ProviderError("NotFoundException", f"no dev KEK {kek_id}")
        return kek

    def _wrap(self, kek_id: str, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        nonce = os.urandom(_WRAP_NONCE)
        return nonce + self._kek(kek_id).encrypt(nonce, plaintext, _aad(kek_id, context))

    def generate_data_key(self, kek_id: str, context: Mapping[str, str]) -> tuple[bytes, bytes]:
        plaintext = os.urandom(32)
        return plaintext, self._wrap(kek_id, plaintext, context)

    def decrypt(self, kek_id: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        kek = self._kek(kek_id)
        try:
            return kek.decrypt(wrapped[:_WRAP_NONCE], wrapped[_WRAP_NONCE:], _aad(kek_id, context))
        except InvalidTag as error:
            raise ProviderError("InvalidCiphertextException", "wrong key or context") from error

    def reencrypt(self, source_kek_id: str, wrapped: bytes, context: Mapping[str, str],
                  dest_kek_id: str) -> bytes:
        return self._wrap(dest_kek_id, self.decrypt(source_kek_id, wrapped, context), context)
