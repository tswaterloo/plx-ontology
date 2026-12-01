"""Sealed files (operating/crypto/filestream.py) at their boundary: what someone holding a
backup, a WAL segment or a base backup gets without the recipient's private key (nothing
readable), and that every way of changing, cutting, reordering, extending or relabelling a
sealed file fails closed instead of yielding partial plaintext."""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from operating.crypto import filestream as fs
from operating.crypto.classes import DataClass
from operating.crypto.errors import CryptoError

ROOT = Path(__file__).resolve().parents[2]
DEV = {"PLX_CRYPTO_LOCAL_DEV": "1"}


class FileStreamTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="plx-filestream-"))
        with mock.patch.dict(os.environ, DEV):
            cls.recipient_path = fs.dev_keygen(cls.tmp / "keys")
            cls.other_path = fs.dev_keygen(cls.tmp / "other")

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp)

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, DEV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.recipient = fs.load_recipient(self.recipient_path)

    def seal(self, data: bytes, label: str = "plx-x.dump", log2: int = 12) -> bytes:
        out = io.BytesIO()
        writer = fs.SealWriter(out.write, self.recipient, label, log2)
        # uneven writes: chunking must not depend on how the caller writes
        for i in range(0, len(data), 777):
            writer.write(data[i:i + 777])
        info = writer.close()
        self.assertEqual((info.plain_bytes, info.sealed_bytes), (len(data), len(out.getvalue())))
        return out.getvalue()

    def open(self, blob: bytes, label: str = "plx-x.dump", recipient=None) -> bytes:
        out = io.BytesIO()
        fs.open_stream(io.BytesIO(blob), out.write, recipient or self.recipient, label)
        return out.getvalue()

    def test_round_trip_at_every_chunk_edge(self):
        chunk = 1 << 12
        for size in (0, 1, chunk - 1, chunk, chunk + 1, 3 * chunk, 3 * chunk + 5):
            data = os.urandom(size)
            blob = self.seal(data)
            self.assertEqual(self.open(blob), data, size)
            # ciphertext is not the plaintext and carries no plaintext run
            if size >= 64:
                self.assertNotIn(data[:32], blob)

    def test_plaintext_never_appears_and_each_seal_differs(self):
        text = b"Subject: invoice 4471 from alice@example.com about the Croda order\n" * 500
        one, two = self.seal(text), self.seal(text)
        self.assertNotEqual(one, two)                      # fresh data key and salt per file
        for needle in (b"alice@example.com", b"Croda", b"invoice"):
            self.assertNotIn(needle, one)

    def test_every_change_fails_closed(self):
        data = os.urandom(5 * 4096 + 100)
        blob = self.seal(data)
        header = fs.read_header(io.BytesIO(blob).read)
        body = len(header.raw)
        step = 4096 + fs.TAG_BYTES
        cases = {
            "bit flip in a chunk": blob[:body + 10] + bytes([blob[body + 10] ^ 1]) + blob[body + 11:],
            "bit flip in the header salt": _flip(blob, body - 2 - len(header.label) - 5),
            "cut at a chunk boundary": blob[:body + 2 * step],
            "cut inside a chunk": blob[:-7],
            "last chunk dropped": blob[:body + 5 * step],
            "chunks swapped": blob[:body] + blob[body + step:body + 2 * step]
                + blob[body:body + step] + blob[body + 2 * step:],
            "a chunk appended": blob + blob[body:body + step],
            "header only": blob[:body],
        }
        for name, bad in cases.items():
            with self.assertRaises(fs.SealedFileError, msg=name):
                self.open(bad)

    def test_a_reader_never_gets_bytes_of_an_unauthenticated_chunk(self):
        data = os.urandom(3 * 4096)
        blob = bytearray(self.seal(data))
        blob[-20] ^= 1                                     # the last chunk is bad
        reader = fs.OpenReader(io.BytesIO(bytes(blob)).read, self.recipient, "plx-x.dump")
        got = bytearray()
        with self.assertRaises(fs.SealedFileError):
            while True:
                piece = reader.read(1000)
                if not piece:
                    break
                got += piece
        self.assertEqual(bytes(got), data[:len(got)])
        self.assertLessEqual(len(got), 2 * 4096)          # nothing of the bad chunk
        self.assertIsNone(reader.info)                     # never reported whole

    def test_label_binds_the_file_to_what_it_is(self):
        blob = self.seal(b"state archive", label="state-20261130T081956Z.tar.gz")
        with self.assertRaises(fs.SealedFileError):
            self.open(blob, label="state-20261129T081759Z.tar.gz")   # an older set's name
        self.assertEqual(self.open(blob, label="state-20261130T081956Z.tar.gz"), b"state archive")

    def test_another_recipient_or_no_dev_flag_opens_nothing(self):
        blob = self.seal(b"x" * 100)
        with self.assertRaises(fs.SealedFileError):
            self.open(blob, recipient=fs.load_recipient(self.other_path))
        with mock.patch.dict(os.environ, {"PLX_CRYPTO_LOCAL_DEV": ""}):
            fresh = fs.load_recipient(self.recipient_path)
            with self.assertRaises(fs.SealedFileError):
                self.open(blob, recipient=fresh)

    def test_unknown_or_weak_recipients_and_formats_fail_closed(self):
        good = json.loads(self.recipient_path.read_text())
        weak = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
        weak_pem = weak.public_bytes(serialization.Encoding.PEM,
                                     serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        bad = {"unknown unwrap": {**good, "unwrap": "env"},
               "unknown field": {**good, "secret": "x"},
               "wrong format": {**good, "format": "plx-recipient/v0"},
               "kms without region": {**good, "unwrap": "kms"},
               "2048-bit key": {**good, "public_key_pem": weak_pem},
               "no key id": {**good, "key_id": ""}}
        for name, body in bad.items():
            path = self.tmp / f"bad-{abs(hash(name))}.json"
            path.write_text(json.dumps(body))
            with self.assertRaises(fs.SealedFileError, msg=name):
                fs.load_recipient(path)
        with self.assertRaises(fs.SealedFileError):
            fs.read_header(io.BytesIO(b"PK\x03\x04" + b"\0" * 100).read)    # not ours
        blob = bytearray(self.seal(b"y"))
        blob[4] = 2                                          # a future version
        with self.assertRaises(fs.SealedFileError):
            self.open(bytes(blob))

    def test_private_key_file_readable_by_others_is_refused(self):
        key = Path(json.loads(self.recipient_path.read_text())["dev_private_key_file"])
        blob = self.seal(b"z")
        key.chmod(0o640)
        try:
            with self.assertRaises(fs.SealedFileError):
                self.open(blob, recipient=fs.load_recipient(self.recipient_path))
        finally:
            key.chmod(0o600)

    def test_kms_unwrap_asks_for_rsa_oaep_sha256_and_checks_the_key(self):
        private = serialization.load_pem_private_key(
            Path(json.loads(self.recipient_path.read_text())["dev_private_key_file"]).read_bytes(),
            password=None)
        arn = "arn:aws:kms:us-east-1:000000000000:key/backup-key"
        calls = []

        class FakeProvider:
            def _call(self, op, payload):
                calls.append((op, payload["EncryptionAlgorithm"], payload["KeyId"]))
                plain = private.decrypt(base64.b64decode(payload["CiphertextBlob"]), fs._oaep())
                return {"KeyId": arn, "Plaintext": base64.b64encode(plain).decode()}

            def _expect_key(self, data, kek_id):
                if data["KeyId"] != kek_id:
                    raise CryptoError("mismatch")

        good = json.loads(self.recipient_path.read_text())
        kms = fs.Recipient(arn, good["public_key_pem"].encode(), "kms", region="us-east-1")
        kms._kms = FakeProvider()
        out = io.BytesIO()
        writer = fs.SealWriter(out.write, kms, "wal/000000010000000000000001")
        writer.write(b"wal bytes")
        writer.close()
        self.assertEqual(self.open(out.getvalue(), "wal/000000010000000000000001", kms),
                         b"wal bytes")
        self.assertEqual(calls, [("Decrypt", "RSAES_OAEP_SHA_256", arn)])

    def test_backup_class_code_is_the_library_s(self):
        self.assertEqual(fs.BACKUP_CLASS_CODE, DataClass.BACKUP.code)
        self.assertTrue(issubclass(fs.SealedFileError, CryptoError))

    def test_cli_runs_alone_from_an_installed_copy(self):
        """capture_backup.py and the Spark WAL sealer run from /usr/local/lib/plx with
        ``python3 -I``: the module must seal and open with nothing of the repo importable."""
        alone = self.tmp / "installed"
        alone.mkdir(exist_ok=True)
        shutil.copy(ROOT / "operating" / "crypto" / "filestream.py", alone / "filestream.py")
        plain = self.tmp / "plain.bin"
        plain.write_bytes(os.urandom(70_000))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **DEV}
        run = lambda *a: subprocess.run([sys.executable, "-I", str(alone / "filestream.py"), *a],
                                        env=env, capture_output=True, timeout=60)
        sealed, back = self.tmp / "s.plxf", self.tmp / "back.bin"
        done = run("seal", "--recipient", str(self.recipient_path), "--label", "cap/mail.db",
                   "--in", str(plain), "--out", str(sealed))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(sealed.stat().st_mode & 0o077, 0)
        done = run("open", "--recipient", str(self.recipient_path), "--label", "cap/other.db",
                   "--in", str(sealed), "--out", str(back))
        self.assertEqual(done.returncode, 2)               # wrong label: nothing written
        self.assertFalse(back.exists() or Path(str(back) + ".part").exists())
        done = run("open", "--recipient", str(self.recipient_path), "--label", "cap/mail.db",
                   "--in", str(sealed), "--out", str(back))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(back.read_bytes(), plain.read_bytes())
        info = json.loads(run("inspect", str(sealed)).stdout)
        self.assertEqual((info["label"], info["chunk_bytes"]), ("cap/mail.db", 1 << 20))


def _flip(blob: bytes, at: int) -> bytes:
    return blob[:at] + bytes([blob[at] ^ 1]) + blob[at + 1:]


if __name__ == "__main__":
    unittest.main()
