"""Restricted (K2) grants and the Restricted role (FINAL-PLAN L1/L2).

A Restricted value (payroll, HR, legal) opens only under a grant: an id, issued by a NAMED
person (``issuers``: directory ids in the service config, signed in with their own Entra token),
to one grantee, for the Restricted class, inside a time box (at most ``max_hours``), with a
reason. Grants and revocations are hash-chained lines in their own append-only file; the
decrypt log names the grant of every Restricted read.

With KMS, the grant is also the KMS boundary: the service assumes the Restricted role for each
request (STS AssumeRole, ``grant_id`` as a session tag, the session no longer than the grant),
and K2's key policy lets only that role Decrypt, only with the tag. Its data keys are unwrapped
per request and never cached. With the interim KEK there is no second principal: the grant is
enforced by this service alone (residual, stated in the report).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
import json
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable, Mapping, Optional
import urllib.parse
import xml.etree.ElementTree as ET

from operating.crypto import kms_sender
from operating.crypto.classes import DataClass
from operating.crypto.errors import AccessDenied, ProviderError
from operating.crypto.kms import Credentials, sigv4_headers
from operating.crypto_service.audit import AppendOnly


@dataclass(frozen=True)
class Grant:
    grant_id: str
    issuer: str
    grantee: str
    data_class: str
    not_before: float
    expires: float
    reason_sha256: str


class GrantBook:
    def __init__(self, path: Path, issuers: Mapping[str, str], max_hours: float = 8.0,
                 clock: Callable[[], float] = time.time):
        self._log = AppendOnly(path)
        self.path, self.issuers, self.max_hours, self.clock = Path(path), dict(issuers), max_hours, clock
        self._grants: dict[str, Grant] = {}
        self._revoked: set[str] = set()
        self._lock = threading.Lock()
        if self.path.exists():
            for line in self.path.read_text("utf-8").splitlines():
                self._apply(json.loads(line))

    def _apply(self, rec: Mapping[str, Any]) -> None:
        if rec.get("event") == "grant":
            g = Grant(rec["grant_id"], rec["issuer"], rec["grantee"], rec["class"],
                      rec["not_before"], rec["expires"], rec["reason_sha256"])
            self._grants[g.grant_id] = g
        elif rec.get("event") == "revoke":
            self._revoked.add(rec["grant_id"])

    def issue(self, issuer_oid: str, grantee_oid: str, hours: float, reason: str,
              data_class: DataClass = DataClass.RESTRICTED) -> Grant:
        from operating.crypto_service.audit import why_digest
        if issuer_oid not in self.issuers:
            raise AccessDenied("only a named issuer may grant Restricted access")
        if data_class != DataClass.RESTRICTED:
            raise AccessDenied("grants are for the Restricted class only")
        if not 0 < hours <= self.max_hours:
            raise AccessDenied(f"a grant lasts more than 0 and at most {self.max_hours} h")
        if not reason.strip() or not grantee_oid:
            raise AccessDenied("a grant needs a grantee and a reason")
        now = self.clock()
        rec = {"event": "grant", "grant_id": "g_" + secrets.token_hex(12), "issuer": issuer_oid,
               "issuer_name": self.issuers[issuer_oid], "grantee": grantee_oid,
               "class": data_class.value, "not_before": now, "expires": now + hours * 3600,
               "reason_sha256": why_digest(reason)}
        with self._lock:
            self._log.append(rec)
            self._apply(rec)
        return self._grants[rec["grant_id"]]

    def revoke(self, issuer_oid: str, grant_id: str) -> None:
        if issuer_oid not in self.issuers:
            raise AccessDenied("only a named issuer may revoke")
        with self._lock:
            self._log.append({"event": "revoke", "grant_id": grant_id, "by": issuer_oid})
            self._revoked.add(grant_id)

    def check(self, grant_id: Optional[str], grantee_oid: str, data_class: DataClass) -> Grant:
        if not grant_id:
            raise AccessDenied("Restricted data needs a grant")
        with self._lock:
            grant = self._grants.get(grant_id)
            revoked = grant_id in self._revoked
        now = self.clock()
        if grant is None or revoked:
            raise AccessDenied("no such grant, or revoked")
        if grant.grantee != grantee_oid:
            raise AccessDenied("the grant is another person's")
        if grant.data_class != data_class.value:
            raise AccessDenied("the grant is for another class")
        if not grant.not_before <= now < grant.expires:
            raise AccessDenied("the grant is outside its time box")
        return grant


class RestrictedRole:
    """Credentials of the Restricted role for one grant (STS AssumeRole with the grant id as a
    session tag), kept until a minute before they end and never past the grant."""

    def __init__(self, base: Any, role_arn: str, endpoint: str, region: str,
                 sender: Callable = kms_sender.send_aws, clock: Callable[[], float] = time.time):
        self.base, self.role_arn, self.endpoint, self.region = base, role_arn, endpoint, region
        self._send, self._clock = sender, clock
        self._cache: dict[str, Credentials] = {}
        self._lock = threading.Lock()

    def credentials_for(self, grant: Grant) -> Credentials:
        with self._lock:
            got = self._cache.get(grant.grant_id)
        if got is not None and got.expires_at and got.expires_at - 60 > self._clock():
            return got
        seconds = int(max(900, min(3600, grant.expires - self._clock())))
        body = urllib.parse.urlencode([
            ("Action", "AssumeRole"), ("Version", "2011-06-15"), ("RoleArn", self.role_arn),
            ("RoleSessionName", grant.grant_id), ("DurationSeconds", str(seconds)),
            ("Tags.member.1.Key", "grant_id"), ("Tags.member.1.Value", grant.grant_id)]).encode()
        host = self.endpoint.split("://", 1)[1].split("/", 1)[0]
        amz_date = dt.datetime.fromtimestamp(self._clock(), dt.timezone.utc).strftime(
            "%Y%m%dT%H%M%SZ")
        headers = sigv4_headers("POST", host, "/", "", {
            "content-type": "application/x-www-form-urlencoded; charset=utf-8"}, body,
            self.base.credentials(), self.region, "sts", amz_date)
        status, reply = self._send("POST", self.endpoint, headers, body, 5.0)
        if status != 200:
            raise ProviderError("AssumeRoleRefused", f"STS returned {status}")
        node = ET.fromstring(reply).find(".//{*}Credentials")
        if node is None:
            raise ProviderError("AssumeRoleRefused", "no credentials in the STS answer")

        def get(tag: str) -> str:
            el = node.find("{*}" + tag)
            return el.text if el is not None and el.text else ""
        expires = dt.datetime.strptime(get("Expiration"), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
        creds = Credentials(get("AccessKeyId"), get("SecretAccessKey"), get("SessionToken"),
                            min(expires, grant.expires))
        with self._lock:
            self._cache[grant.grant_id] = creds
        return creds


class GrantCredentials:
    """A ``CredentialSource`` of one grant's Restricted-role session."""

    def __init__(self, role: RestrictedRole, grant: Grant):
        self.role, self.grant = role, grant

    def credentials(self) -> Credentials:
        return self.role.credentials_for(self.grant)
