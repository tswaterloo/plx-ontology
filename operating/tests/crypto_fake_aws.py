"""A fake AWS KMS + IMDSv2 server on 127.0.0.1 for the crypto tests and benchmark. It checks
the SigV4 signature with the test credentials, enforces KeyId and EncryptionContext like KMS,
and can revoke a key (as removing a principal from a key policy would). Never a real AWS."""
from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import struct
import threading

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from operating.crypto.kms import Credentials, sigv4_headers

TEST_CREDS = Credentials("ASIATESTKEY", "test-secret-not-real", "test-session-token",
                         4102444800.0)  # 2100-01-01
REGION = "ca-central-1"
_IMDS_TOKEN = "fake-imds-session"
_ROLE = "plx-test-role"


class FakeAws:
    def __init__(self, kek_ids):
        self.keks = {k: AESGCM(os.urandom(32)) for k in kek_ids}
        self.revoked: set[str] = set()
        self.calls: dict[str, int] = {}
        self.imds_puts = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/"

    def __enter__(self) -> "FakeAws":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()

    def arn(self, kek_id: str) -> str:
        return f"arn:aws:kms:{REGION}:000000000000:key/{kek_id}"

    # -- KMS semantics
    @staticmethod
    def _aad(context) -> bytes:
        return json.dumps(context or {}, sort_keys=True).encode()

    def _seal(self, kek_id, plaintext, context) -> str:
        nonce = os.urandom(12)
        raw = kek_id.encode()
        blob = struct.pack(">H", len(raw)) + raw + nonce + self.keks[kek_id].encrypt(
            nonce, plaintext, self._aad(context))
        return base64.b64encode(blob).decode()

    def _open(self, blob_b64, context, expect_key):
        blob = base64.b64decode(blob_b64)
        (n,) = struct.unpack_from(">H", blob)
        kek_id = blob[2:2 + n].decode()
        if expect_key and expect_key.split("/")[-1] != kek_id:
            raise _KmsError("IncorrectKeyException", "wrong key")
        self._usable(kek_id)
        try:
            return kek_id, self.keks[kek_id].decrypt(blob[2 + n:14 + n], blob[14 + n:],
                                                     self._aad(context))
        except InvalidTag:
            raise _KmsError("InvalidCiphertextException", "context mismatch") from None

    def _usable(self, kek_id):
        if kek_id not in self.keks:
            raise _KmsError("NotFoundException", "no such key")
        if kek_id in self.revoked:
            raise _KmsError("AccessDeniedException", "not authorized by key policy")

    def kms(self, target, body):
        self.calls[target] = self.calls.get(target, 0) + 1
        if target == "GenerateDataKey":
            kek = body["KeyId"]
            self._usable(kek)
            plaintext = os.urandom(32)
            return {"KeyId": self.arn(kek), "Plaintext": base64.b64encode(plaintext).decode(),
                    "CiphertextBlob": self._seal(kek, plaintext, body.get("EncryptionContext"))}
        if target == "Decrypt":
            kek, plaintext = self._open(body["CiphertextBlob"], body.get("EncryptionContext"),
                                        body.get("KeyId"))
            return {"KeyId": self.arn(kek), "Plaintext": base64.b64encode(plaintext).decode()}
        if target == "ReEncrypt":
            src, plaintext = self._open(body["CiphertextBlob"], body.get("SourceEncryptionContext"),
                                        body.get("SourceKeyId"))
            dest = body["DestinationKeyId"]
            self._usable(dest)
            return {"KeyId": self.arn(dest), "SourceKeyId": self.arn(src),
                    "CiphertextBlob": self._seal(dest, plaintext,
                                                 body.get("DestinationEncryptionContext"))}
        raise _KmsError("UnsupportedOperationException", target)


class _KmsError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _handler(fake: FakeAws):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            return None

        def _reply(self, status, body: bytes, ctype="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self):
            if self.path == "/latest/api/token" and self.headers.get(
                    "X-aws-ec2-metadata-token-ttl-seconds"):
                fake.imds_puts += 1
                return self._reply(200, _IMDS_TOKEN.encode(), "text/plain")
            return self._reply(403, b"")

        def do_GET(self):
            if self.headers.get("X-aws-ec2-metadata-token") != _IMDS_TOKEN:
                return self._reply(401, b"")  # IMDSv2 only: no token, no answer
            base = "/latest/meta-data/iam/security-credentials/"
            if self.path == base:
                return self._reply(200, _ROLE.encode(), "text/plain")
            if self.path == base + _ROLE:
                return self._reply(200, json.dumps({
                    "Code": "Success", "AccessKeyId": TEST_CREDS.access_key_id,
                    "SecretAccessKey": TEST_CREDS.secret_access_key,
                    "Token": TEST_CREDS.session_token,
                    "Expiration": "2100-01-01T00:00:00Z"}).encode())
            return self._reply(404, b"")

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            given = self.headers.get("Authorization", "")
            want = sigv4_headers(
                "POST", self.headers["Host"], "/", "",
                {"content-type": self.headers.get("Content-Type", ""),
                 "x-amz-target": self.headers.get("X-Amz-Target", "")},
                body, TEST_CREDS if self.headers.get("X-Amz-Security-Token") else
                Credentials(TEST_CREDS.access_key_id, TEST_CREDS.secret_access_key),
                REGION, "kms", self.headers.get("X-Amz-Date", ""))["Authorization"]
            if given != want:
                return self._reply(400, json.dumps({"__type": "InvalidSignatureException",
                                                    "message": "signature mismatch"}).encode())
            target = self.headers.get("X-Amz-Target", "").rsplit(".", 1)[-1]
            try:
                out = fake.kms(target, json.loads(body))
            except _KmsError as error:
                return self._reply(400, json.dumps({"__type": f"com.amazonaws.kms#{error.code}",
                                                    "message": str(error)}).encode())
            return self._reply(200, json.dumps(out).encode(), "application/x-amz-json-1.1")

    return Handler
