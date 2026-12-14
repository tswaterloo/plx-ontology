"""Pure HTTP header, ETag, Vary, and public-policy status helpers for ``operator_api.app``.

Kept as a cohesive sibling module (``tests/test_module_size.py``) and re-exported by
``operator_api.app`` so every caller and test import path stays unchanged.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping

# A refusal reason public health may show as it is: a lower-case code. Any other text (a
# parser's message quoting the file) is shown there as ``POLICY_REFUSED`` only.
_POLICY_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
POLICY_REFUSED = "employee_policy_unreadable"


def public_policy_status(status: Any) -> dict[str, Any] | None:
    """The employee policy's status for public health: state, counts, times and a refusal
    code, never the refusal's text or anything else the status holds."""
    if not isinstance(status, Mapping):
        return None
    error = status.get("reload_error")
    if error is not None:
        error = error if isinstance(error, str) and _POLICY_CODE.fullmatch(error) \
            else POLICY_REFUSED
    alarm = status.get("alarm_error")
    return {"digest": status.get("digest") if isinstance(status.get("digest"), str) else None,
            "reload_error": error,
            "reloads": status.get("reloads") if isinstance(status.get("reloads"), int) else 0,
            "state": status.get("state") if status.get("state") in (
                "in_force", "kept_last_good") else "unknown",
            "refused_since": status.get("refused_since")
            if isinstance(status.get("refused_since"), str) else None,
            # an exception's class name, else the code
            "alarm_error": None if alarm is None else alarm if isinstance(alarm, str)
            and alarm.isidentifier() and len(alarm) <= 64 else POLICY_REFUSED}


def _weak_etag(raw: bytes) -> bytes:
    """Fast weak ETag over serialized JSON bytes using blake2b (8-byte digest)."""
    return f'W/"{hashlib.blake2b(raw, digest_size=8).hexdigest()}"'.encode("ascii")


def _wire_etag(raw: bytes) -> bytes:
    """Distinct weak ETag over ``X-PLX-Wire: 1`` compact bytes."""
    return f'W/"w1-{hashlib.blake2b(raw, digest_size=8).hexdigest()}"'.encode("ascii")


def _etag_matches(if_none_match: bytes, etag: bytes) -> bool:
    """True when an ``If-None-Match`` header matches ``etag`` (weak comparison per RFC 9110)."""
    if not if_none_match:
        return False
    val = if_none_match.strip()
    if val == b"*":
        return True
    target = etag[2:] if etag.startswith((b"W/", b"w/")) else etag
    for part in val.split(b","):
        token = part.strip()
        if token.startswith((b"W/", b"w/")):
            token = token[2:]
        if token == target:
            return True
    return False


_API_VARY_TOKENS: tuple[bytes, ...] = (b"Cookie", b"Authorization", b"Accept-Encoding")
_API_VARY_HEADER: bytes = b", ".join(_API_VARY_TOKENS)
_API_WIRE_VARY_TOKENS: tuple[bytes, ...] = (*_API_VARY_TOKENS, b"X-PLX-Wire")
_API_WIRE_VARY_HEADER: bytes = b", ".join(_API_WIRE_VARY_TOKENS)


def _accepts_encoding(accept_header: bytes, coding: bytes) -> bool:
    """True when RFC 9110 ``Accept-Encoding`` accepts ``coding`` with q > 0."""
    if not accept_header or len(accept_header) > 512:
        return False
    target = coding.lower()
    for part in accept_header.split(b","):
        bits = [b.strip().lower() for b in part.split(b";")]
        if not bits or bits[0] != target:
            continue
        q = 1.0
        for param in bits[1:]:
            if param.startswith(b"q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    return False
        return q > 0.0
    return False


def _ensure_vary(headers: list[tuple[bytes, bytes]],
                 required: tuple[bytes, ...] = _API_VARY_TOKENS) -> list[tuple[bytes, bytes]]:
    """Ensure ``Vary`` includes every token in ``required`` without duplicating values."""
    existing: list[bytes] = []
    seen: set[bytes] = set()
    out: list[tuple[bytes, bytes]] = []
    for k, v in headers:
        if k.lower() == b"vary":
            for part in v.split(b","):
                tok = part.strip()
                tl = tok.lower()
                if tok and tl not in seen:
                    seen.add(tl)
                    existing.append(tok)
        else:
            out.append((k, v))
    for req in required:
        rl = req.lower()
        if rl not in seen:
            seen.add(rl)
            existing.append(req)
    out.append((b"vary", b", ".join(existing)))
    return out
