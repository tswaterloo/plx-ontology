"""The data-protection library's one network sender (``operating.crypto.kms``,
``deploy/aws_secrets/plx_secrets.py``): AWS KMS, AWS Secrets Manager (read only: GetSecretValue) and
the EC2 instance metadata service, nothing else.

``send_aws`` refuses before any request anything but:

* ``POST`` to ``KMS_URL_PREFIX`` + ``<region>.amazonaws.com/`` (the KMS JSON API:
  GenerateDataKey, Decrypt, ReEncrypt; the caller signs it with SigV4);
* ``POST`` to ``SECRETS_URL_PREFIX`` + ``<region>.amazonaws.com/`` (the Secrets Manager JSON API;
  its caller sends only ``secretsmanager.GetSecretValue``, SigV4 signed);
* ``POST`` to ``STS_URL_PREFIX`` + ``<region>.amazonaws.com/`` with a body that is an STS
  ``AssumeRole`` call only (the crypto service assumes the Restricted role per grant, with the
  grant id as a session tag; ``operating.crypto_service.grants``);
* ``POST`` to ``DYNAMODB_URL_PREFIX`` + ``<region>.amazonaws.com/`` with an ``x-amz-target`` of
  ``DYNAMODB_TARGETS`` only, naming only the door's own tables (``names.json``
  ``state_table`` and ``cutoff_table``; ``operating.record_door.state``);
* ``GET`` or ``PUT`` of ``S3_URL_PREFIX`` + ``<region>.amazonaws.com/<jwks bucket>/<jwks object>``
  exactly, the bucket ``jwks_bucket_prefix`` + a 12-digit account id and the object from
  ``deploy/aws/org/names.json`` (path style: the hourly copy of Entra's public signing keys
  into the Crypto account, ``record_door.jwks_copy``, and the door reading it);
* ``GET`` of ``ENTRA_KEYS_URL_PREFIX`` + ``<tenant id>/discovery/v2.0/keys`` (Entra's public
  signing keys: no credential is sent);
* ``POST`` over https to the record door's function URL exactly (``names.json``
  ``door_function_url``; unset: none), host ``<32 letters or digits>.lambda-url.<region>.on.aws``,
  path ``/``
  (the API calling the record door, IAM auth);
* ``PUT`` of ``IMDS_URL_BASE`` + ``api/token`` (the IMDSv2 session token);
* ``GET`` of ``IMDS_URL_BASE`` + ``meta-data/iam/security-credentials/[<role>]`` (the instance
  role's temporary credentials);
* ``LOOPBACK_URL_PREFIX`` + ``<port>/...`` (GET, PUT or POST) only while ``PLX_CRYPTO_FAKE_AWS=1``
  is set: the fake KMS / metadata server of the tests and the benchmark. Never set in a
  deployment.

Redirects are refused and no proxy is used whatever the environment says (metadata and KMS
traffic must not leave through a proxy). It reaches no business system. Pinned by the
HTTP-egress gate (``scripts/check_http_egress.py``: ALLOWED and SENDER_URLS) to this function
and these base URLs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Mapping, Optional
import urllib.error
import urllib.parse
import urllib.request

KMS_URL_PREFIX = "https://kms."
SECRETS_URL_PREFIX = "https://secretsmanager."
SECRETS_READ_TARGET = "secretsmanager.GetSecretValue"
STS_URL_PREFIX = "https://sts."
DYNAMODB_URL_PREFIX = "https://dynamodb."
DYNAMODB_TARGETS = frozenset("DynamoDB_20120810." + op for op in (
    "GetItem", "PutItem", "DeleteItem", "TransactWriteItems", "Scan"))
S3_URL_PREFIX = "https://s3."
ENTRA_KEYS_URL_PREFIX = "https://login.microsoftonline.com/"
_ENTRA_KEYS_PATH = re.compile(r"/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/discovery/v2\.0/keys")
LAMBDA_URL_HOST = re.compile(r"[a-z0-9]{32}\.lambda-url\.([a-z]{2}(?:-gov)?-[a-z]+-[0-9]{1,2})"
                             r"\.on\.aws")
STS_ASSUME_BODY = b"Action=AssumeRole&"
IMDS_URL_BASE = "http://169.254.169.254/latest/"
LOOPBACK_URL_PREFIX = "http://127.0.0.1:"
FAKE_AWS_FLAG = "PLX_CRYPTO_FAKE_AWS"
_REGION = re.compile(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]{1,2}")
_IMDS_CREDS_PATH = "/latest/meta-data/iam/security-credentials/"


_NAMES_FILE = Path(__file__).resolve().parents[2] / "deploy" / "aws" / "org" / "names.json"
_NAMES: Optional[dict] = None


def aws_names() -> dict:
    """The AWS names the record door's calls may reach (``deploy/aws/org/names.json``, the
    one place they live): the JWKS bucket and object, the door's DynamoDB tables and its
    function URL. Unreadable: an empty dict, so every such call is refused (fail closed)."""
    global _NAMES
    if _NAMES is None:
        try:
            _NAMES = json.loads(_NAMES_FILE.read_text("utf-8"))
        except (OSError, ValueError):
            _NAMES = {}
    return _NAMES


def _jwks_path(path: str) -> bool:
    names = aws_names()
    prefix, obj = names.get("jwks_bucket_prefix"), names.get("jwks_object")
    return bool(prefix and obj) and re.fullmatch(
        "/" + re.escape(prefix) + r"[0-9]{12}/" + re.escape(obj), path) is not None


def _door_tables() -> set:
    names = aws_names()
    return {t for t in (names.get("state_table"), names.get("cutoff_table")) if t}


def _tables_in(body: Optional[bytes]) -> Optional[set]:
    """The DynamoDB tables a request body names (None: not a readable body)."""
    try:
        data = json.loads(body or b"")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    found = set()
    if "TableName" in data:
        found.add(data["TableName"])
    for item in data.get("TransactItems") or []:
        for part in (item or {}).values():
            if isinstance(part, dict) and "TableName" in part:
                found.add(part["TableName"])
    return found


class SenderRefused(Exception):
    """A request not made (an unlisted method or URL) or refused (a redirect)."""


def allowed(method: str, url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.query or parts.fragment or parts.username or parts.password:
        return False
    host = parts.hostname or ""
    if url.startswith(S3_URL_PREFIX):
        region = host[len("s3."):-len(".amazonaws.com")] if host.endswith(".amazonaws.com") else ""
        return (method in ("GET", "PUT") and parts.scheme == "https" and parts.port is None
                and host == f"s3.{region}.amazonaws.com" and bool(_REGION.fullmatch(region))
                and _jwks_path(parts.path))
    if url.startswith(ENTRA_KEYS_URL_PREFIX):
        return (method == "GET" and parts.port is None and host == "login.microsoftonline.com"
                and bool(_ENTRA_KEYS_PATH.fullmatch(parts.path)))
    if parts.scheme == "https" and LAMBDA_URL_HOST.fullmatch(host):
        door = aws_names().get("door_function_url") or ""
        return (method == "POST" and parts.port is None and parts.path == "/"
                and bool(door) and url == door)
    for prefix in (KMS_URL_PREFIX, SECRETS_URL_PREFIX, STS_URL_PREFIX, DYNAMODB_URL_PREFIX):
        if url.startswith(prefix):
            service = prefix.split("//", 1)[1]
            host = parts.hostname or ""
            region = host[len(service):-len(".amazonaws.com")] if host.endswith(".amazonaws.com") else ""
            return (method == "POST" and parts.scheme == "https" and parts.port is None
                    and host == f"{service}{region}.amazonaws.com" and bool(_REGION.fullmatch(region))
                    and parts.path == "/")
    if url.startswith(IMDS_URL_BASE):
        if parts.port is not None or parts.hostname != "169.254.169.254":
            return False
        if method == "PUT":
            return parts.path == "/latest/api/token"
        rest = parts.path[len(_IMDS_CREDS_PATH):] if parts.path.startswith(_IMDS_CREDS_PATH) else None
        return method == "GET" and rest is not None and "/" not in rest
    if url.startswith(LOOPBACK_URL_PREFIX):
        return (os.environ.get(FAKE_AWS_FLAG) == "1" and parts.hostname == "127.0.0.1"
                and parts.port is not None and method in ("GET", "PUT", "POST"))
    return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D102
        raise SenderRefused("redirect refused")


def send_aws(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes],
             timeout: float) -> tuple[int, bytes]:
    """One request to an allowed URL: (status, body). An HTTP error is its status and its body
    (KMS puts the error type in the body)."""
    if not allowed(method, url):
        raise SenderRefused(f"{method} not allowed to this URL")
    if url.startswith(SECRETS_URL_PREFIX) and {k.lower(): v for k, v in headers.items()}.get(
            "x-amz-target") != SECRETS_READ_TARGET:
        raise SenderRefused("Secrets Manager: only GetSecretValue is sent")
    if url.startswith(STS_URL_PREFIX) and not (body or b"").startswith(STS_ASSUME_BODY):
        raise SenderRefused("STS: only AssumeRole is sent")
    if url.startswith(DYNAMODB_URL_PREFIX):
        if {k.lower(): v for k, v in headers.items()}.get("x-amz-target") not in DYNAMODB_TARGETS:
            raise SenderRefused("DynamoDB: only the record door's item calls are sent")
        tables = _tables_in(body)
        if not tables or not tables <= _door_tables():
            raise SenderRefused("DynamoDB: only the record door's own tables")
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as reply:
            return reply.status, reply.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read()
