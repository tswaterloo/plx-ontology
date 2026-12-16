"""The door's AWS calls besides KMS (``operating.crypto.kms``): DynamoDB (its state), S3 GET
(the copied JWKS), the door's function URL (the API's client) and KMS DisableKey (the cutoff),
each a SigV4-signed request through the one pinned AWS sender (``operating.crypto.kms_sender``,
which refuses any other method or URL). No boto3: the Lambda package stays the code we review.

Credentials: inside Lambda, the function role's temporary credentials are the environment
variables Lambda sets (``AWS_ACCESS_KEY_ID``, ``AWS_SECRET_ACCESS_KEY``, ``AWS_SESSION_TOKEN``);
``LambdaCredentials`` reads them only when ``AWS_LAMBDA_FUNCTION_NAME`` says it runs in Lambda
and refuses otherwise (on the box credentials come from the instance role, IMDSv2:
``operating.crypto.kms.ImdsCredentials``). They are never logged.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import time
import urllib.parse
from typing import Any, Callable, Mapping, Optional

from operating.crypto import kms_sender
from operating.crypto.errors import ProviderError
from operating.crypto.kms import Credentials, sigv4_headers

Sender = Callable[[str, str, Mapping[str, str], Optional[bytes], float], tuple]


class LambdaCredentials:
    """The function role's credentials, from Lambda's environment (only inside Lambda)."""

    def __init__(self, environ: Optional[Mapping[str, str]] = None):
        self._env = environ if environ is not None else os.environ

    def credentials(self) -> Credentials:
        env = self._env
        if not env.get("AWS_LAMBDA_FUNCTION_NAME"):
            raise ProviderError("NotInLambda", "environment credentials are read only in Lambda")
        key, secret = env.get("AWS_ACCESS_KEY_ID"), env.get("AWS_SECRET_ACCESS_KEY")
        if not key or not secret:
            raise ProviderError("NoCredentials", "the function role's credentials are not set")
        return Credentials(key, secret, env.get("AWS_SESSION_TOKEN"))


def _amz_date(clock: Callable[[], float]) -> str:
    return dt.datetime.fromtimestamp(clock(), dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


class DynamoDb:
    """DynamoDB's JSON API (``DynamoDB_20120810.<Op>``)."""

    def __init__(self, region: str, credentials: Any, *, sender: Sender = kms_sender.send_aws,
                 endpoint: Optional[str] = None, timeout: float = 3.0,
                 clock: Callable[[], float] = time.time):
        self.region, self._creds, self._send = region, credentials, sender
        self.endpoint = endpoint or (kms_sender.DYNAMODB_URL_PREFIX + region + ".amazonaws.com/")
        self.timeout, self._clock = timeout, clock

    def call(self, op: str, payload: Mapping[str, Any]) -> tuple[int, dict]:
        """(status, answer); a non-200 answer carries ``__type`` (the error), as DynamoDB
        sends it. Raises only when the answer is not JSON."""
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        host = self.endpoint.split("://", 1)[1].split("/", 1)[0]
        headers = sigv4_headers("POST", host, "/", "", {
            "content-type": "application/x-amz-json-1.0",
            "x-amz-target": f"DynamoDB_20120810.{op}"}, body, self._creds.credentials(),
            self.region, "dynamodb", _amz_date(self._clock))
        status, reply = self._send("POST", self.endpoint, headers, body, self.timeout)
        try:
            return status, (json.loads(reply) if reply else {})
        except ValueError as error:
            raise ProviderError("DynamoBadReply", f"{op} returned {status}, not JSON") from error


def error_type(answer: Mapping[str, Any]) -> str:
    return str(answer.get("__type", "")).rsplit("#", 1)[-1]


def s3_get(bucket: str, key: str, region: str, credentials: Any, *,
           sender: Sender = kms_sender.send_aws, timeout: float = 3.0,
           clock: Callable[[], float] = time.time) -> bytes:
    """One S3 object (path-style URL: the bucket is in the path, the host is pinned)."""
    path = "/" + urllib.parse.quote(bucket, safe="") + "/" + urllib.parse.quote(key, safe="/")
    url = kms_sender.S3_URL_PREFIX + region + ".amazonaws.com" + path
    host = url.split("://", 1)[1].split("/", 1)[0]
    empty = hashlib.sha256(b"").hexdigest()
    headers = sigv4_headers("GET", host, path, "", {"x-amz-content-sha256": empty}, b"",
                            credentials.credentials(), region, "s3", _amz_date(clock))
    status, reply = sender("GET", url, headers, None, timeout)
    if status != 200:
        raise ProviderError("S3GetFailed", f"GET {bucket}/{key} returned {status}")
    return reply


def function_url_post(url: str, body: bytes, region: str, credentials: Any, *,
                      sender: Sender = kms_sender.send_aws, timeout: float = 10.0,
                      clock: Callable[[], float] = time.time) -> tuple[int, bytes]:
    """POST to a Lambda function URL with IAM auth (SigV4, service ``lambda``)."""
    parts = urllib.parse.urlsplit(url)
    headers = sigv4_headers("POST", parts.netloc, parts.path or "/", "",
                            {"content-type": "application/json",
                             "x-amz-content-sha256": hashlib.sha256(body).hexdigest()},
                            body, credentials.credentials(), region, "lambda", _amz_date(clock))
    return sender("POST", url, headers, body, timeout)


def kms_disable_key(key_id: str, region: str, credentials: Any, *,
                    sender: Sender = kms_sender.send_aws, timeout: float = 5.0,
                    clock: Callable[[], float] = time.time) -> None:
    """KMS DisableKey (the cutoff function's only KMS call)."""
    endpoint = kms_sender.KMS_URL_PREFIX + region + ".amazonaws.com/"
    body = json.dumps({"KeyId": key_id}).encode("utf-8")
    host = endpoint.split("://", 1)[1].split("/", 1)[0]
    headers = sigv4_headers("POST", host, "/", "", {
        "content-type": "application/x-amz-json-1.1",
        "x-amz-target": "TrentService.DisableKey"}, body, credentials.credentials(), region,
        "kms", _amz_date(clock))
    status, reply = sender("POST", endpoint, headers, body, timeout)
    if status != 200:
        raise ProviderError("DisableKeyFailed", f"DisableKey returned {status}")
