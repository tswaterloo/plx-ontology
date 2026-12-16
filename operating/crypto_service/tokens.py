"""Entra access tokens for the crypto service's own audience (FINAL-PLAN L2).

The API exchanges the signed-in person's token for one issued to this service (OAuth 2.0
on-behalf-of); the service accepts nothing else: no link session, no API-asserted identity.
A token is accepted only when ALL hold, otherwise ``TokenRefused`` with the reason:

* compact JWS, header ``alg`` RS256 (no ``none``, no HMAC, no other algorithm), a ``kid``
  present in the tenant's JWKS (the keys file a separate job refreshes from
  ``https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys``: this process makes no
  outbound call but KMS), and the RSA PKCS#1 v1.5 SHA-256 signature verifies;
* ``ver`` 2.0, ``iss`` exactly ``https://login.microsoftonline.com/<tenant>/v2.0``, ``tid``
  the tenant, ``aud`` this service's audience;
* ``exp`` in the future and ``nbf``/``iat`` not in the future (60 s leeway), and the token's
  life (``exp - iat``) at most ``max_lifetime_seconds`` (plan: 60 min; Entra issues 60-90 min
  by default, so the service app needs a token lifetime policy of 60 min, or the setting);
* ``azp`` (the calling app of the on-behalf-of flow) one of the allowed callers (the API);
* ``scp`` holds the required scope; ``oid`` is present (the person's directory id).

The person's app roles (``roles``: Entra puts the app roles assigned to them, directly or
through a group, in the token) are kept on ``Person.roles`` for the record door's own
permission decision (``operating.record_door.policy``); a ``roles`` claim that is not a list
of strings refuses the token.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

LEEWAY_SECONDS = 60


class TokenRefused(Exception):
    """A token the service does not accept; ``reason`` is a short code, never the token."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Person:
    oid: str
    tenant: str
    name: str            # preferred_username (UPN), for the audit log
    scopes: frozenset
    expires_at: float
    roles: frozenset = frozenset()


@dataclass(frozen=True)
class TokenPolicy:
    tenant: str
    audience: str
    allowed_callers: Sequence[str]
    required_scope: str
    max_lifetime_seconds: int = 3600

    @property
    def issuer(self) -> str:
        return f"https://login.microsoftonline.com/{self.tenant}/v2.0"


def _b64(part: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (ValueError, TypeError) as error:
        raise TokenRefused("malformed") from error


def _int(n: str) -> int:
    return int.from_bytes(_b64(n), "big")


class Jwks:
    """RSA signing keys by ``kid`` from a JWKS document (Entra's keys endpoint format)."""

    def __init__(self, document: Mapping[str, Any]):
        self.keys: dict[str, rsa.RSAPublicKey] = {}
        for key in document.get("keys") or []:
            if key.get("kty") == "RSA" and key.get("kid") and key.get("use", "sig") == "sig":
                self.keys[key["kid"]] = rsa.RSAPublicNumbers(_int(key["e"]), _int(key["n"])
                                                             ).public_key()

    @classmethod
    def from_file(cls, path: Path) -> "Jwks":
        return cls(json.loads(Path(path).read_text("utf-8")))


class JwksFile:
    """The JWKS file, re-read when its mtime or size changes, and on a token naming an unknown
    key at most once per ``refresh_seconds`` (Entra rolls keys; a flood of made-up kids must
    not turn into a flood of reads). A file that cannot be read keeps the last good keys and
    says so in the log; never read: no key (every token refused)."""

    def __init__(self, path: Path, refresh_seconds: float = 60.0,
                 clock: Callable[[], float] = time.monotonic):
        self.path, self.refresh_seconds, self._clock = Path(path), refresh_seconds, clock
        self._seen: Optional[tuple] = None
        self._keys = Jwks({})
        self._forced_at = -1e18
        self.reloads = 0

    def _load(self, force: bool) -> None:
        try:
            st = self.path.stat()
        except OSError:
            return
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        if sig == self._seen and not force:
            return
        try:
            self._keys = Jwks.from_file(self.path)
            self._seen = sig
            self.reloads += 1
        except (OSError, ValueError, KeyError):
            import logging
            logging.getLogger("plx.crypto_service").error("JWKS file unreadable; last keys kept")

    def __call__(self) -> Jwks:
        self._load(False)
        return self._keys

    def unknown_kid(self) -> Jwks:
        now = self._clock()
        if now - self._forced_at >= self.refresh_seconds:
            self._forced_at = now
            self._load(True)
        return self._keys


class Validator:
    def __init__(self, policy: TokenPolicy, jwks: Callable[[], Jwks],
                 clock: Callable[[], float] = time.time):
        self.policy, self._jwks, self._clock = policy, jwks, clock
        self._accepted: dict[bytes, tuple[Person, str]] = {}

    def validate(self, token: Any) -> Person:
        """A token already accepted is answered from memory until it expires (its signature
        and claims cannot change: the key is its SHA-256); the JWKS key it named must still be
        published."""
        if isinstance(token, str):
            import hashlib
            digest = hashlib.sha256(token.encode("utf-8", "replace")).digest()
            hit = self._accepted.get(digest)
            if hit is not None and hit[0].expires_at > self._clock() - LEEWAY_SECONDS \
                    and hit[1] in self._jwks().keys:
                return hit[0]
            person, kid = self._validate(token)
            if len(self._accepted) >= 4096:
                self._accepted.clear()
            self._accepted[digest] = (person, kid)
            return person
        raise TokenRefused("malformed")

    def _validate(self, token: str) -> tuple[Person, str]:
        if not isinstance(token, str) or token.count(".") != 2:
            raise TokenRefused("malformed")
        head_b64, body_b64, sig_b64 = token.split(".")
        try:
            header = json.loads(_b64(head_b64))
            claims = json.loads(_b64(body_b64))
        except ValueError as error:
            raise TokenRefused("malformed") from error
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise TokenRefused("malformed")
        if header.get("alg") != "RS256":
            raise TokenRefused("algorithm")
        kid = str(header.get("kid") or "")
        key = self._jwks().keys.get(kid)
        if key is None and hasattr(self._jwks, "unknown_kid"):
            key = self._jwks.unknown_kid().keys.get(kid)
        if key is None:
            raise TokenRefused("unknown_key")
        try:
            key.verify(_b64(sig_b64), f"{head_b64}.{body_b64}".encode("ascii"),
                       padding.PKCS1v15(), hashes.SHA256())
        except (InvalidSignature, ValueError) as error:
            raise TokenRefused("signature") from error
        p, now = self.policy, self._clock()
        if claims.get("ver") != "2.0" or claims.get("iss") != p.issuer:
            raise TokenRefused("issuer")
        if claims.get("tid") != p.tenant:
            raise TokenRefused("tenant")
        if claims.get("aud") != p.audience:
            raise TokenRefused("audience")
        exp, nbf, iat = claims.get("exp"), claims.get("nbf"), claims.get("iat")
        if not all(isinstance(x, (int, float)) for x in (exp, nbf, iat)):
            raise TokenRefused("times")
        if exp <= now - LEEWAY_SECONDS:
            raise TokenRefused("expired")
        if nbf > now + LEEWAY_SECONDS or iat > now + LEEWAY_SECONDS:
            raise TokenRefused("not_yet_valid")
        if exp - iat > p.max_lifetime_seconds:
            raise TokenRefused("lifetime")
        if claims.get("azp") not in p.allowed_callers:
            raise TokenRefused("caller")
        scopes = frozenset(str(claims.get("scp") or "").split())
        if p.required_scope not in scopes:
            raise TokenRefused("scope")
        oid = claims.get("oid")
        if not isinstance(oid, str) or not oid:
            raise TokenRefused("subject")
        roles = claims.get("roles", [])
        if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            raise TokenRefused("roles")
        return Person(oid, p.tenant, str(claims.get("preferred_username") or ""), scopes,
                      float(exp), frozenset(roles)), str(header.get("kid"))


def policy_from(cfg: Mapping[str, Any]) -> Optional[TokenPolicy]:
    entra = cfg.get("entra")
    if not entra:
        return None
    return TokenPolicy(entra["tenant"], entra["audience"], tuple(entra["allowed_callers"]),
                       entra["required_scope"], int(entra.get("max_lifetime_seconds", 3600)))
