"""``AwsKmsProvider``: DEKs wrapped by AWS KMS (GenerateDataKey / Decrypt / ReEncrypt with an
EncryptionContext), signed with SigV4 in the standard library, credentials from the instance
role through IMDSv2. No boto3: three JSON calls and one signer are ~200 lines, and the network
goes through the one pinned sender (``operating.crypto.kms_sender``).

Credentials are never read from environment variables or files: only the instance role (or an
injected ``CredentialSource`` in tests). They and the plaintext DEKs are never logged.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import datetime as dt
import hashlib
import hmac
import json
import threading
import time
from typing import Callable, Mapping, Optional, Protocol

from operating.crypto import kms_sender
from operating.crypto.errors import ProviderError

Sender = Callable[[str, str, Mapping[str, str], Optional[bytes], float], tuple[int, bytes]]
IMDS_BASE = kms_sender.IMDS_URL_BASE
_REFRESH_BEFORE_EXPIRY = 300.0


@dataclass(frozen=True)
class Credentials:
    access_key_id: str
    secret_access_key: str
    session_token: Optional[str] = None
    expires_at: Optional[float] = None  # epoch seconds

    def __repr__(self) -> str:
        return "Credentials(hidden)"


class CredentialSource(Protocol):
    def credentials(self) -> Credentials: ...


class ImdsCredentials:
    """The EC2 instance role's temporary credentials through IMDSv2 (a PUT session token, then
    GETs with it), cached until five minutes before they expire."""

    def __init__(self, sender: Sender = kms_sender.send_aws, base_url: str = IMDS_BASE,
                 timeout: float = 2.0, clock: Callable[[], float] = time.time):
        self._send, self._base, self._timeout, self._clock = sender, base_url, timeout, clock
        self._cached: Optional[Credentials] = None
        self._lock = threading.Lock()

    def credentials(self) -> Credentials:
        with self._lock:
            cached = self._cached
            if cached is None or (cached.expires_at is not None
                                  and self._clock() >= cached.expires_at - _REFRESH_BEFORE_EXPIRY):
                self._cached = cached = self._fetch()
            return cached

    def _fetch(self) -> Credentials:
        status, token = self._send("PUT", self._base + "api/token",
                                   {"X-aws-ec2-metadata-token-ttl-seconds": "21600"}, None,
                                   self._timeout)
        if status != 200:
            raise ProviderError("ImdsTokenRefused", f"IMDSv2 token request returned {status}")
        head = {"X-aws-ec2-metadata-token": token.decode("ascii").strip()}
        path = self._base + "meta-data/iam/security-credentials/"
        status, body = self._send("GET", path, head, None, self._timeout)
        roles = body.decode("utf-8").split() if status == 200 else []
        if len(roles) != 1:
            raise ProviderError("NoInstanceRole",
                                f"instance metadata lists {len(roles)} roles (status {status})")
        status, body = self._send("GET", path + roles[0], head, None, self._timeout)
        if status != 200:
            raise ProviderError("ImdsCredentialsRefused", f"role credentials returned {status}")
        data = json.loads(body)
        if data.get("Code") != "Success":
            raise ProviderError("ImdsCredentialsRefused", str(data.get("Code")))
        expires = dt.datetime.fromisoformat(data["Expiration"].replace("Z", "+00:00")).timestamp()
        return Credentials(data["AccessKeyId"], data["SecretAccessKey"], data.get("Token"), expires)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def sigv4_headers(method: str, host: str, path: str, query: str, headers: Mapping[str, str],
                  body: bytes, creds: Credentials, region: str, service: str,
                  amz_date: str) -> dict[str, str]:
    """``headers`` plus x-amz-date, the session token and Authorization (AWS Signature V4).
    ``query`` must already be canonical (sorted, encoded); KMS uses none."""
    out = {k: v for k, v in headers.items()}
    out["host"] = host
    out["x-amz-date"] = amz_date
    if creds.session_token:
        out["x-amz-security-token"] = creds.session_token
    canon = {k.lower(): " ".join(str(v).split()) for k, v in out.items()}
    signed = ";".join(sorted(canon))
    canonical_request = "\n".join([
        method, path, query, "".join(f"{k}:{canon[k]}\n" for k in sorted(canon)), signed,
        _sha256_hex(body)])
    day = amz_date[:8]  # guard-ok: the YYYYMMDD of an ISO basic timestamp, by definition
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         _sha256_hex(canonical_request.encode("utf-8"))])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + creds.secret_access_key).encode("utf-8"), day),
                            region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    out["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={creds.access_key_id}/{scope}, "
                            f"SignedHeaders={signed}, Signature={signature}")
    return out


class AwsKmsProvider:
    """KEKs are KMS keys (one per data class); DEKs are GenerateDataKey AES_256 results whose
    wrapped form is the KMS CiphertextBlob. Every call passes the EncryptionContext (class,
    scope, period, DEK id) and the expected KeyId, so KMS itself refuses a blob under another
    key or context, and the key policy decides which principals may unwrap at all."""

    def __init__(self, region: str, credentials: Optional[CredentialSource] = None,
                 sender: Sender = kms_sender.send_aws, endpoint: Optional[str] = None,
                 timeout: float = 5.0, clock: Callable[[], float] = time.time):
        self.region = region
        self.endpoint = endpoint or (kms_sender.KMS_URL_PREFIX + region + ".amazonaws.com/")
        self._creds = credentials or ImdsCredentials(sender=sender)
        self._send, self._timeout, self._clock = sender, timeout, clock
        self.calls = 0

    def _call(self, operation: str, payload: Mapping[str, object]) -> dict:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        host = self.endpoint.split("://", 1)[1].split("/", 1)[0]
        amz_date = dt.datetime.fromtimestamp(self._clock(), dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        headers = sigv4_headers("POST", host, "/", "", {
            "content-type": "application/x-amz-json-1.1",
            "x-amz-target": f"TrentService.{operation}"}, body, self._creds.credentials(),
            self.region, "kms", amz_date)
        self.calls += 1
        status, reply = self._send("POST", self.endpoint, headers, body, self._timeout)
        try:
            data = json.loads(reply) if reply else {}
        except ValueError as error:
            raise ProviderError("KmsBadReply", f"{operation} returned {status}, not JSON") from error
        if status != 200:
            code = str(data.get("__type", f"HTTP{status}")).rsplit("#", 1)[-1]
            raise ProviderError(code, str(data.get("message") or data.get("Message") or ""))
        return data

    def _expect_key(self, data: Mapping[str, object], kek_id: str, field: str = "KeyId") -> None:
        got = str(data.get(field) or "")
        # KMS answers with the key ARN; a configured alias or bare key id must match its tail.
        if not (got == kek_id or got.endswith("/" + kek_id.split("/")[-1])
                or kek_id.startswith("alias/")):
            raise ProviderError("KmsKeyMismatch", f"{field} in the reply is not the requested key")

    def generate_data_key(self, kek_id: str, context: Mapping[str, str]) -> tuple[bytes, bytes]:
        data = self._call("GenerateDataKey", {"KeyId": kek_id, "KeySpec": "AES_256",
                                              "EncryptionContext": dict(context)})
        self._expect_key(data, kek_id)
        return base64.b64decode(data["Plaintext"]), base64.b64decode(data["CiphertextBlob"])

    def decrypt(self, kek_id: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        data = self._call("Decrypt", {"KeyId": kek_id,
                                      "CiphertextBlob": base64.b64encode(wrapped).decode("ascii"),
                                      "EncryptionContext": dict(context)})
        self._expect_key(data, kek_id)
        return base64.b64decode(data["Plaintext"])

    def encrypt(self, kek_id: str, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        """``plaintext`` (a data key moving from another provider) wrapped under ``kek_id``."""
        data = self._call("Encrypt", {"KeyId": kek_id,
                                      "Plaintext": base64.b64encode(plaintext).decode("ascii"),
                                      "EncryptionContext": dict(context)})
        self._expect_key(data, kek_id)
        return base64.b64decode(data["CiphertextBlob"])

    def reencrypt(self, source_kek_id: str, wrapped: bytes, context: Mapping[str, str],
                  dest_kek_id: str) -> bytes:
        data = self._call("ReEncrypt", {
            "CiphertextBlob": base64.b64encode(wrapped).decode("ascii"),
            "SourceKeyId": source_kek_id, "SourceEncryptionContext": dict(context),
            "DestinationKeyId": dest_kek_id, "DestinationEncryptionContext": dict(context)})
        self._expect_key(data, dest_kek_id)
        return base64.b64decode(data["CiphertextBlob"])
