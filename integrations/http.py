"""Small GET transport shared by read-only integrations (HTTPS sources; loopback for this machine's own API)."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import os
import re
from typing import Any, Callable, Mapping
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class SourceUnavailable(RuntimeError):
    """Source cannot be read or did not return its documented contract."""


class SourceResponseTooLarge(SourceUnavailable):
    """A bounded GET exceeded its response limit."""


class SourceHttpError(SourceUnavailable):
    """An HTTP error status from a read-only source.

    Carries only what a caller needs to pace or restart a read: the status, the
    ``Retry-After`` delay in seconds (``None`` when absent or unparseable) and a
    short machine error code from a JSON ``{"error": {"code": ...}}`` body.
    The message stays the generic one; the body text is never kept.
    """

    def __init__(self, message: str, *, status: int, retry_after_seconds: float | None = None,
                 error_code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after_seconds = retry_after_seconds
        self.error_code = error_code


_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def retry_after_seconds(value: Any, *, now: datetime | None = None) -> float | None:
    """RFC 9110 ``Retry-After``: delay-seconds or an HTTP-date, as seconds >= 0."""
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        return None
    text = value.strip()
    if text.isdigit():
        return float(int(text))
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (moment - (now or datetime.now(timezone.utc))).total_seconds())


def _http_error(exc: HTTPError) -> SourceHttpError:
    code = None
    try:
        raw = exc.read(4097)
        if len(raw) <= 4096:
            body = json.loads(raw)
            candidate = body.get("error", {}).get("code") if isinstance(body, dict) else None
            if isinstance(candidate, str) and _ERROR_CODE.fullmatch(candidate):
                code = candidate
    except Exception:  # the body is optional detail; the status is the contract
        code = None
    headers = getattr(exc, "headers", None)
    delay = retry_after_seconds(headers.get("Retry-After") if headers is not None else None)
    return SourceHttpError("read-only source GET failed: HTTPError", status=int(exc.code),
                           retry_after_seconds=delay, error_code=code)


# the public-web proxy of ``get_web_bytes`` (``plx.read_web_link``), set by the host
WEB_PROXY_ENV = "PLX_WEB_PROXY"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SourceUnavailable("read-only source redirected; refusing credential forwarding")


class _HoldRedirect(HTTPRedirectHandler):
    """Stop redirect following so the caller can re-validate each redirect hop."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_web_bytes(
    url: str,
    headers: Mapping[str, str],
    *,
    max_bytes: int = 1_500_000,
    timeout_seconds: float = 12.0,
) -> tuple[int, str, str | None, bytes, bool]:
    """Perform one bounded read-only GET of a validated public http(s) URL.

    Never follows redirects automatically: 3xx responses return
    ``(status, "", location, b"", False)`` so callers validate every hop.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.username or parts.password:
        raise ValueError("public web URL must be http(s) without credentials")
    if not isinstance(max_bytes, int) or not 1 <= max_bytes <= 10_000_000:
        raise ValueError("web response bound must be 1..10 MB")
    if not isinstance(timeout_seconds, (int, float)) or not 0 < timeout_seconds <= 60:
        raise ValueError("web timeout must be 0..60 seconds")
    request = Request(url, headers=dict(headers), method="GET")
    # the egress proxy's web listener (deploy/egress/egress_proxy.py) when the host sets it:
    # public pages leave through it, never through the services' allowlist-only proxy
    web_proxy = os.environ.get(WEB_PROXY_ENV, "").strip()
    handlers: list[Any] = [_HoldRedirect()]
    if web_proxy:
        handlers.append(ProxyHandler({"http": web_proxy, "https": web_proxy}))
    try:
        with build_opener(*handlers).open(request, timeout=timeout_seconds) as response:
            status = int(getattr(response, "status", 200) or 200)
            ctype = str(response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            raw = read_bounded(response, max_bytes + 1, timeout_seconds)
            truncated = len(raw) > max_bytes
            if truncated:
                raw = raw[:max_bytes]
            return status, ctype, None, raw, truncated
    except HTTPError as exc:
        code = int(exc.code or 0)
        if code in (301, 302, 303, 307, 308):
            loc = exc.headers.get("Location") if exc.headers else None
            return code, "", (loc.strip() if isinstance(loc, str) and loc.strip() else None), b"", False
        raise _http_error(exc) from None


def check_https_origin(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc or parts.username or parts.password or parts.fragment:
        raise ValueError("source URL must be a plain HTTPS origin")


def check_https_base(url: str) -> None:
    check_https_origin(url)
    parts = urlsplit(url)
    if parts.path not in ("", "/") or parts.query:
        raise ValueError("source base URL must contain only an HTTPS origin")


def _source_get_request(url: str, headers: Mapping[str, str], max_bytes: int,
                        timeout_seconds: float) -> "Request":
    check_https_origin(url)
    if not isinstance(max_bytes, int) or not 1 <= max_bytes <= 28_000_000:
        raise ValueError("source response bound must be 1..28 MB")
    if not isinstance(timeout_seconds, (int, float)) or not 0 < timeout_seconds <= 60:
        raise ValueError("source timeout must be 0..60 seconds")
    return Request(url, headers=dict(headers), method="GET")


def get_https_bytes(url: str, headers: Mapping[str, str], *, max_bytes: int = 4_000_000,
                    timeout_seconds: float = 15,
                    opener: Callable[[Request, float], bytes] | None = None) -> bytes:
    """One bounded HTTPS GET requiring 200. Keep status and transport failures distinct.

    The caller validates the credential destination. A test opener supplies the
    bytes of a successful response or raises the corresponding transport error.
    """
    request = _source_get_request(url, headers, max_bytes, timeout_seconds)
    if opener is not None:
        raw = opener(request, timeout_seconds)
    else:
        with build_opener(_HoldRedirect()).open(request, timeout=timeout_seconds) as response:
            status = getattr(response, "status", None)
            if type(status) is not int or not 100 <= status <= 599:
                raise SourceUnavailable("missing or invalid HTTP status")
            if status != 200:
                raise SourceHttpError("unexpected source GET status", status=status)
            raw = read_bounded(response, max_bytes + 1, timeout_seconds)
    if len(raw) > max_bytes:
        raise SourceResponseTooLarge("source response exceeds configured bound")
    return raw


def get_json(url: str, headers: Mapping[str, str], *, max_bytes: int = 4_000_000,
             timeout_seconds: float = 15) -> Any:
    """Perform one GET, never follow a redirect, and omit credentials from errors."""
    request = _source_get_request(url, headers, max_bytes, timeout_seconds)
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout_seconds) as response:
            raw = read_bounded(response, max_bytes + 1, timeout_seconds)
            if len(raw) > max_bytes:
                raise SourceUnavailable("source response exceeds configured bound")
            return json.loads(raw)
    except SourceUnavailable:
        raise
    except HTTPError as exc:
        raise _http_error(exc) from None
    except Exception as exc:
        raise SourceUnavailable(f"read-only source GET failed: {type(exc).__name__}") from None


def read_bounded(response: Any, limit: int, timeout_seconds: float) -> bytes:
    """At most ``limit`` bytes of ``response``, read one socket read at a time and given
    up past four timeouts plus the bound at 64 KiB/s (``TimeoutError``): a server that
    trickles bytes never holds the reader (``live_source_guard.request_seconds``)."""
    import time
    deadline = time.monotonic() + 4 * float(timeout_seconds) + limit / (64 * 1024)
    read = getattr(response, "read1", None)
    read = read if callable(read) else response.read
    chunks, total = [], 0
    while total < limit:
        if time.monotonic() >= deadline:
            raise TimeoutError("request_deadline")
        chunk = read(min(65_536, limit - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def get_local_json(url: str, *, max_bytes: int = 65536, timeout_seconds: float = 10) -> Any:
    """One GET of this machine's own API (http or https on a loopback host only, no
    credentials in the URL), never following a redirect; anything else is refused."""
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or parts.hostname not in LOOPBACK_HOSTS
            or parts.username or parts.password or parts.fragment):
        raise ValueError("local URL must be a loopback http(s) address")
    if not isinstance(max_bytes, int) or not 1 <= max_bytes <= 4_000_000:
        raise ValueError("local response bound must be 1 byte..4 MB")
    request = Request(url, headers={"Accept": "application/json"}, method="GET")
    with build_opener(_NoRedirect()).open(request, timeout=timeout_seconds) as response:
        raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise SourceUnavailable("local response exceeds configured bound")
    return json.loads(raw)
