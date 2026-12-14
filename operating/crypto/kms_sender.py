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

import os
import re
from typing import Mapping, Optional
import urllib.error
import urllib.parse
import urllib.request

KMS_URL_PREFIX = "https://kms."
SECRETS_URL_PREFIX = "https://secretsmanager."
SECRETS_READ_TARGET = "secretsmanager.GetSecretValue"
STS_URL_PREFIX = "https://sts."
STS_ASSUME_BODY = b"Action=AssumeRole&"
IMDS_URL_BASE = "http://169.254.169.254/latest/"
LOOPBACK_URL_PREFIX = "http://127.0.0.1:"
FAKE_AWS_FLAG = "PLX_CRYPTO_FAKE_AWS"
_REGION = re.compile(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]{1,2}")
_IMDS_CREDS_PATH = "/latest/meta-data/iam/security-credentials/"


class SenderRefused(Exception):
    """A request not made (an unlisted method or URL) or refused (a redirect)."""


def allowed(method: str, url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.query or parts.fragment or parts.username or parts.password:
        return False
    for prefix in (KMS_URL_PREFIX, SECRETS_URL_PREFIX, STS_URL_PREFIX):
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
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as reply:
            return reply.status, reply.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read()
