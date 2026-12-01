"""Sealed files: streaming AES-256-GCM for backups, the WAL archive, base backups and capture
copies (data class ``backup``), with a fresh data key per file wrapped for one recipient.

Why a second format beside ``envelope`` (one value in one row): a backup is gigabytes read and
written as a stream (``pg_dump | seal``, ``open | pg_restore``) and must open without the
database (the key table may be what was lost), so the wrapped data key travels in the file's
own header. The construction is the one Tink calls AES-GCM-HKDF streaming:

    header   "PLXF" | version 1 | class code | recipient kind | log2(chunk) |
             u16 len + recipient key id | u16 len + wrapped data key |
             32-byte salt | u16 len + label
    key      HKDF-SHA256(data key, salt, info "plx-file-v1"), the data key fresh per file
    chunk i  AES-256-GCM(key, nonce = i as 11 bytes big-endian | last flag (0 or 1),
                         aad = the whole header), chunk plaintext = 2**log2 bytes except the
             last (0 .. 2**log2), each followed by its 16-byte tag

A flipped bit, a reordered, dropped or added chunk, a file cut at a chunk boundary (its last
chunk is not marked last), a header changed in any byte (recipient, label, salt) or a file
opened under another expected label fails with ``SealedFileError``; no partial plaintext is
ever given as a whole file (``open_stream`` raises after the last good chunk; a caller that
pipes the plaintext onwards, e.g. into pg_restore, must treat that exception as a failed
restore).

Recipient (the backup class's KMS key): an RSA key whose public half seals and whose
private half never leaves AWS KMS (an asymmetric KMS key, RSA_4096, ENCRYPT_DECRYPT): the data
key is wrapped with RSA-OAEP-SHA256 locally, so a backup job, a Spark sealing WAL segments or
a base backup needs no KMS access and no IAM role, and cannot open what it wrote; opening calls
KMS Decrypt (``RSAES_OAEP_SHA_256``) with the server's role. ``dev`` recipients (a private key
file, tests and rehearsals on a Spark only) need ``PLX_CRYPTO_LOCAL_DEV=1`` and a 0600 file.

Standalone: this file imports only the standard library and ``cryptography`` at module level,
so the units that run alone from /usr/local/lib/plx (capture_backup.py) and the Spark WAL
sealer install it beside themselves (``filestream.py``); the KMS opener imports
``operating.crypto.kms`` only when it is used (on the server, from the release).

    python3 -m operating.crypto.filestream seal --recipient R --label L < plain > sealed
    python3 -m operating.crypto.filestream open --recipient R --label L < sealed > plain
    python3 -m operating.crypto.filestream inspect FILE        # header only, no key needed
    PLX_CRYPTO_LOCAL_DEV=1 python3 -m operating.crypto.filestream dev-keygen DIR
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys
from dataclasses import dataclass
from typing import BinaryIO, Callable, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

try:  # in the repo: the library's typed failures; alone (installed copy): a local base
    from operating.crypto.errors import CryptoError as _Base
except ImportError:  # pragma: no cover - exercised by the standalone test in a subprocess
    _Base = Exception

MAGIC = b"PLXF"
VERSION = 1
# operating.crypto.classes.CLASS_CODES[DataClass.BACKUP]; copied because this file also runs
# alone (a test keeps the two equal). Sealed files are always the backup class.
BACKUP_CLASS_CODE = 4
KIND_RSA_OAEP_SHA256 = 1
DEFAULT_CHUNK_LOG2 = 20          # 1 MiB plaintext per chunk
CHUNK_LOG2_RANGE = (12, 24)
TAG_BYTES = 16
SALT_BYTES = 32
DEK_BYTES = 32
MIN_RSA_BITS = 3072
_INFO = b"plx-file-v1"
_FIXED = struct.Struct(">4sBBBB")
LOCAL_DEV_FLAG = "PLX_CRYPTO_LOCAL_DEV"
RECIPIENT_FORMAT = "plx-recipient/v1"
UNWRAP_KINDS = ("kms", "dev")


class SealedFileError(_Base):
    """A sealed file that is not one, does not open, was cut, reordered or changed, or a
    recipient that cannot be used. Never an empty or partial result in its place."""


@dataclass(frozen=True)
class Header:
    chunk_log2: int
    key_id: str
    wrapped: bytes
    salt: bytes
    label: str
    raw: bytes

    @property
    def chunk(self) -> int:
        return 1 << self.chunk_log2


@dataclass(frozen=True)
class StreamInfo:
    """What went through: plaintext size and sha256, sealed size, the label."""
    plain_bytes: int
    plain_sha256: str
    sealed_bytes: int
    label: str
    key_id: str

    def as_manifest(self) -> dict:
        return {"format": "plx-file/v1", "plain_bytes": self.plain_bytes,
                "plain_sha256": self.plain_sha256, "label": self.label, "key_id": self.key_id}


# -- recipients ---------------------------------------------------------------------------

class Recipient:
    """The public half that seals, and how to open (``unwrap``): ``kms`` (AWS KMS Decrypt with
    RSAES_OAEP_SHA_256 under ``key_id``, the server's instance role) or ``dev`` (a local
    private key file; tests and Spark rehearsals only)."""

    def __init__(self, key_id: str, public_key_pem: bytes, unwrap: str, *, region: str = "",
                 dev_private_key_file: str = ""):
        if not key_id or len(key_id.encode("utf-8")) > 2048:
            raise SealedFileError("recipient needs a key id")
        if unwrap not in UNWRAP_KINDS:
            raise SealedFileError(f"unknown unwrap {unwrap!r} (one of {', '.join(UNWRAP_KINDS)})")
        if unwrap == "kms" and not region:
            raise SealedFileError("a kms recipient needs its region")
        if unwrap == "dev" and not dev_private_key_file:
            raise SealedFileError("a dev recipient needs its private key file")
        try:
            key = serialization.load_pem_public_key(public_key_pem)
        except (ValueError, TypeError) as error:
            raise SealedFileError("recipient public key is not a PEM public key") from error
        if not isinstance(key, rsa.RSAPublicKey) or key.key_size < MIN_RSA_BITS:
            raise SealedFileError(f"recipient key must be RSA of at least {MIN_RSA_BITS} bits")
        self.key_id, self.public_key, self.unwrap = key_id, key, unwrap
        self.region, self.dev_private_key_file = region, dev_private_key_file
        self._private = None
        self._kms = None

    def wrap(self, dek: bytes) -> bytes:
        return self.public_key.encrypt(dek, _oaep())

    def unwrap_dek(self, key_id: str, wrapped: bytes) -> bytes:
        if key_id != self.key_id:
            raise SealedFileError("the file was sealed for another recipient key")
        if self.unwrap == "dev":
            if self._private is None:
                self._private = _load_dev_private(Path(self.dev_private_key_file))
            try:
                dek = self._private.decrypt(wrapped, _oaep())
            except ValueError as error:
                raise SealedFileError("data key does not unwrap under this recipient") from error
        else:
            dek = self._kms_unwrap(wrapped)
        if len(dek) != DEK_BYTES:
            raise SealedFileError("unwrapped data key has the wrong size")
        return dek

    def _kms_unwrap(self, wrapped: bytes) -> bytes:
        if self._kms is None:
            try:
                from operating.crypto.kms import AwsKmsProvider   # server only, from the release
            except ImportError as error:
                raise SealedFileError("opening through KMS needs the release on the path "
                                      "(operating.crypto.kms)") from error
            self._kms = AwsKmsProvider(self.region)
        return kms_rsa_decrypt(self._kms, self.key_id, wrapped)


def kms_rsa_decrypt(provider, key_id: str, wrapped: bytes) -> bytes:
    """KMS Decrypt of an RSA-OAEP-SHA256 wrapped data key (asymmetric KMS keys take no
    EncryptionContext; the chunk AAD binds the header instead). ``provider`` is an
    ``AwsKmsProvider`` (its signed call and its reply check)."""
    data = provider._call("Decrypt", {
        "KeyId": key_id, "EncryptionAlgorithm": "RSAES_OAEP_SHA_256",
        "CiphertextBlob": base64.b64encode(wrapped).decode("ascii")})
    provider._expect_key(data, key_id)
    return base64.b64decode(data["Plaintext"])


def _oaep() -> padding.OAEP:
    return padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(),
                        label=None)


def _load_dev_private(path: Path):
    if os.environ.get(LOCAL_DEV_FLAG) != "1":
        raise SealedFileError(f"a dev recipient opens only with {LOCAL_DEV_FLAG}=1 (tests, rehearsals)")
    try:
        mode = path.stat().st_mode
    except OSError as error:
        raise SealedFileError("dev private key file is missing") from error
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SealedFileError("dev private key file is readable by others (chmod 600)")
    return serialization.load_pem_private_key(path.read_bytes(), password=None)


def load_recipient(path: Path | str) -> Recipient:
    """A recipient file (JSON, ``format: plx-recipient/v1``): key_id, public_key_pem, unwrap
    (kms or dev), region (kms), dev_private_key_file (dev). Any other field, a missing one or
    an unknown value fails: a backup is never sealed for a guessed key."""
    try:
        data = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError) as error:
        raise SealedFileError(f"recipient file unreadable: {type(error).__name__}") from error
    allowed = {"format", "key_id", "public_key_pem", "unwrap", "region", "dev_private_key_file",
               "note"}
    if not isinstance(data, dict) or data.get("format") != RECIPIENT_FORMAT:
        raise SealedFileError(f"recipient file is not {RECIPIENT_FORMAT}")
    extra = sorted(set(data) - allowed)
    if extra:
        raise SealedFileError(f"recipient file has unknown fields: {', '.join(extra)}")
    return Recipient(str(data.get("key_id") or ""), str(data.get("public_key_pem") or "").encode(),
                     str(data.get("unwrap") or ""), region=str(data.get("region") or ""),
                     dev_private_key_file=str(data.get("dev_private_key_file") or ""))


def switch_recipient(switch: str, recipient_var: str, *, required: bool = False,
                     environ=None) -> Optional[Recipient]:
    """The one reading of a sealing switch (``<switch>`` = on|off, default off) and its
    recipient file (``<recipient_var>``): None while off (and not ``required``: a sealed set
    being read); a value other than on/off, on without a usable recipient, or required without
    one raises ``SealedFileError``: never a plain copy while sealing was asked."""
    env = os.environ if environ is None else environ
    mode = (env.get(switch) or "off").strip()
    if mode not in ("on", "off"):
        raise SealedFileError(f"{switch} must be on or off, not {mode!r}")
    if mode == "off" and not required:
        return None
    path = env.get(recipient_var)
    if not path:
        raise SealedFileError(f"{recipient_var} is not set" + ("" if mode == "on" else
                              " (what is read is sealed)"))
    return load_recipient(path)


def dev_keygen(directory: Path) -> Path:
    """A dev recipient (RSA 3072) in ``directory``: ``dev-private.pem`` (0600) and
    ``recipient.json``. Refuses without the dev flag; for tests and Spark rehearsals."""
    if os.environ.get(LOCAL_DEV_FLAG) != "1":
        raise SealedFileError(f"dev-keygen needs {LOCAL_DEV_FLAG}=1")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    private = directory / "dev-private.pem"
    fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(key.private_bytes(serialization.Encoding.PEM,
                                    serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()))
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo)
    fingerprint = hashlib.sha256(public).hexdigest()[:16]
    recipient = directory / "recipient.json"
    recipient.write_text(json.dumps({
        "format": RECIPIENT_FORMAT, "key_id": f"dev:{fingerprint}", "unwrap": "dev",
        "public_key_pem": public.decode(), "dev_private_key_file": str(private.resolve()),
        "note": "dev recipient: tests and Spark rehearsals only, never production"}, indent=1))
    os.chmod(recipient, 0o600)
    return recipient


# -- header -------------------------------------------------------------------------------

def _pack_str(raw: bytes) -> bytes:
    if len(raw) > 0xFFFF:
        raise SealedFileError("header field too long")
    return struct.pack(">H", len(raw)) + raw


def build_header(recipient: Recipient, label: str, chunk_log2: int = DEFAULT_CHUNK_LOG2
                 ) -> tuple[Header, bytes]:
    """A new header and the file's data key."""
    if not CHUNK_LOG2_RANGE[0] <= chunk_log2 <= CHUNK_LOG2_RANGE[1]:
        raise SealedFileError("chunk size out of range")
    if not label or len(label) > 1024:
        raise SealedFileError("a sealed file needs a label (what it is, never personal data)")
    dek = os.urandom(DEK_BYTES)
    salt = os.urandom(SALT_BYTES)
    wrapped = recipient.wrap(dek)
    raw = (_FIXED.pack(MAGIC, VERSION, BACKUP_CLASS_CODE, KIND_RSA_OAEP_SHA256, chunk_log2)
           + _pack_str(recipient.key_id.encode("utf-8")) + _pack_str(wrapped) + salt
           + _pack_str(label.encode("utf-8")))
    return Header(chunk_log2, recipient.key_id, wrapped, salt, label, raw), dek


def read_header(read: Callable[[int], bytes]) -> Header:
    def exact(n: int) -> bytes:
        data = _read_exact(read, n)
        if len(data) != n:
            raise SealedFileError("not a sealed file: header cut short")
        return data

    fixed = exact(_FIXED.size)
    magic, version, code, kind, log2 = _FIXED.unpack(fixed)
    if magic != MAGIC:
        raise SealedFileError("not a sealed file (no PLXF header)")
    if version != VERSION:
        raise SealedFileError(f"unknown sealed-file version {version}")
    if code != BACKUP_CLASS_CODE:
        raise SealedFileError(f"sealed file of unexpected data class code {code}")
    if kind != KIND_RSA_OAEP_SHA256:
        raise SealedFileError(f"unknown recipient kind {kind}")
    if not CHUNK_LOG2_RANGE[0] <= log2 <= CHUNK_LOG2_RANGE[1]:
        raise SealedFileError("chunk size out of range")
    parts = [fixed]

    def field() -> bytes:
        size = exact(2)
        value = exact(struct.unpack(">H", size)[0])
        parts.extend((size, value))
        return value

    key_id = field().decode("utf-8")
    wrapped = field()
    salt = exact(SALT_BYTES)
    parts.append(salt)
    label = field().decode("utf-8")
    return Header(log2, key_id, wrapped, salt, label, b"".join(parts))


def _chunk_key(dek: bytes, salt: bytes) -> AESGCM:
    return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=_INFO).derive(dek))


def _nonce(index: int, last: bool) -> bytes:
    return index.to_bytes(11, "big") + (b"\x01" if last else b"\x00")


def _read_exact(read: Callable[[int], bytes], n: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        piece = read(n - len(out))
        if not piece:
            break
        out += piece
    return bytes(out)


# -- streams ------------------------------------------------------------------------------

class SealWriter:
    """A writable file object: plaintext in, sealed bytes out to ``sink`` (a write callable).
    ``close()`` writes the last chunk and returns the ``StreamInfo``; a writer dropped without
    ``close()`` leaves a file that never opens (its last chunk is missing)."""

    def __init__(self, sink: Callable[[bytes], object], recipient: Recipient, label: str,
                 chunk_log2: int = DEFAULT_CHUNK_LOG2):
        self._sink = sink
        self.header, dek = build_header(recipient, label, chunk_log2)
        self._aead = _chunk_key(dek, self.header.salt)
        self._buf = bytearray()
        self._index = 0
        self._plain = 0
        self._sealed = 0
        self._sha = hashlib.sha256()
        self._closed = False
        self._emit(self.header.raw)

    def _emit(self, data: bytes) -> None:
        self._sink(data)
        self._sealed += len(data)

    def _chunk(self, data: bytes, last: bool) -> None:
        self._emit(self._aead.encrypt(_nonce(self._index, last), data, self.header.raw))
        self._index += 1

    def write(self, data) -> int:
        if self._closed:
            raise ValueError("write to a closed SealWriter")
        view = bytes(data)
        self._plain += len(view)
        self._sha.update(view)
        self._buf += view
        size = self.header.chunk
        # a full chunk is sealed only once more data follows it: the last chunk may be full
        while len(self._buf) > size:
            self._chunk(bytes(self._buf[:size]), False)
            del self._buf[:size]
        return len(view)

    def close(self) -> StreamInfo:
        if not self._closed:
            self._chunk(bytes(self._buf), True)
            self._buf.clear()
            self._closed = True
        return StreamInfo(self._plain, self._sha.hexdigest(), self._sealed, self.header.label,
                          self.header.key_id)

    def writable(self) -> bool:
        return True

    def flush(self) -> None:
        return None


class OpenReader:
    """A readable file object over a sealed stream: plaintext out, chunk by chunk, each
    authenticated before any of its bytes is returned. ``expect_label`` must equal the
    header's label. Reading past a bad chunk raises ``SealedFileError``. ``info`` is set
    once the last chunk was read."""

    def __init__(self, read: Callable[[int], bytes], recipient: Recipient, expect_label: str):
        self._read = read
        self.header = read_header(read)
        if self.header.label != expect_label:
            raise SealedFileError("sealed file label is not the expected one (another file)")
        self._aead = _chunk_key(recipient.unwrap_dek(self.header.key_id, self.header.wrapped),
                                self.header.salt)
        self._step = self.header.chunk + TAG_BYTES
        self._pending = _read_exact(read, self._step)
        self._index = 0
        self._out = b""
        self._done = False
        self._sha = hashlib.sha256()
        self._plain = 0
        self._sealed = len(self.header.raw) + len(self._pending)
        self.info: Optional[StreamInfo] = None

    def _next(self) -> None:
        current = self._pending
        if len(current) < TAG_BYTES:
            raise SealedFileError("sealed file is cut short (no last chunk)")
        following = _read_exact(self._read, self._step) if len(current) == self._step else b""
        last = not following
        try:
            plain = self._aead.decrypt(_nonce(self._index, last), current, self.header.raw)
        except InvalidTag as error:
            raise SealedFileError(
                f"chunk {self._index} does not open (changed, reordered or the file was cut)"
            ) from error
        self._index += 1
        self._sha.update(plain)
        self._plain += len(plain)
        self._sealed += len(following)
        self._pending = following
        self._out = plain
        if last:
            self._done = True
            self.info = StreamInfo(self._plain, self._sha.hexdigest(), self._sealed,
                                   self.header.label, self.header.key_id)

    def read(self, n: int = -1) -> bytes:
        parts = []
        want = n if n is not None and n >= 0 else None
        while want is None or want > 0:
            if not self._out:
                if self._done:
                    break
                self._next()
                continue
            take = self._out if want is None else self._out[:want]
            self._out = self._out[len(take):]
            parts.append(take)
            if want is not None:
                want -= len(take)
        return b"".join(parts)

    def readable(self) -> bool:
        return True


def seal_stream(source: BinaryIO, sink: Callable[[bytes], object], recipient: Recipient,
                label: str, chunk_log2: int = DEFAULT_CHUNK_LOG2) -> StreamInfo:
    writer = SealWriter(sink, recipient, label, chunk_log2)
    while True:
        data = source.read(1 << 20)
        if not data:
            break
        writer.write(data)
    return writer.close()


def open_stream(source: BinaryIO, sink: Callable[[bytes], object], recipient: Recipient,
                expect_label: str) -> StreamInfo:
    reader = OpenReader(source.read, recipient, expect_label)
    while True:
        data = reader.read(1 << 20)
        if not data:
            break
        sink(data)
    assert reader.info is not None
    return reader.info


def seal_file(src: Path, dst: Path, recipient: Recipient, label: str) -> StreamInfo:
    """Seal ``src`` into ``dst`` (0600, written beside and renamed: never a partial file
    under the final name)."""
    tmp = dst.with_name(dst.name + ".sealing")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as source:
            info = seal_stream(source, out.write, recipient, label)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return info


def is_sealed(path: Path) -> bool:
    """Whether a file starts with the sealed-file header (the manifest says which files are
    sealed; this only checks a file agrees with it)."""
    with open(path, "rb") as handle:
        return handle.read(len(MAGIC)) == MAGIC


def inspect(path: Path) -> dict:
    with open(path, "rb") as handle:
        header = read_header(handle.read)
    return {"format": "plx-file/v1", "label": header.label, "key_id": header.key_id,
            "chunk_bytes": header.chunk, "header_bytes": len(header.raw),
            "file_bytes": path.stat().st_size}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="filestream")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("seal", "open"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--recipient", required=True)
        cmd.add_argument("--label", required=True)
        cmd.add_argument("--in", dest="src")
        cmd.add_argument("--out", dest="dst")
    sub.add_parser("inspect").add_argument("path")
    sub.add_parser("dev-keygen").add_argument("directory")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "inspect":
            print(json.dumps(inspect(Path(args.path)), sort_keys=True))
            return 0
        if args.cmd == "dev-keygen":
            print(json.dumps({"recipient": str(dev_keygen(Path(args.directory)))}))
            return 0
        recipient = load_recipient(args.recipient)
        src = open(args.src, "rb") if args.src else sys.stdin.buffer
        part = Path(args.dst + ".part") if args.dst else None
        dst = os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") \
            if part else sys.stdout.buffer
        ok = False
        try:
            run = seal_stream if args.cmd == "seal" else open_stream
            info = run(src, dst.write, recipient, args.label)
            dst.flush()
            ok = True
        finally:
            if args.src:
                src.close()
            if part:
                dst.close()
                if ok:
                    os.replace(part, args.dst)    # never a partial file under the final name
                else:
                    part.unlink(missing_ok=True)
        print(json.dumps(info.as_manifest(), sort_keys=True), file=sys.stderr)
        return 0
    except SealedFileError as error:
        print(f"filestream: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
