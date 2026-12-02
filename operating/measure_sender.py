"""The number check's one sender (``operating.numbers_check``): reads of the Workbench's own
API on this host's loopback, nothing else.

``measure_request`` refuses before any request anything but:

* ``GET`` of ``API_BASE`` + a path (the screens' own reads: the server decides which of them
  the page measure's service session is served, ``operator_api.app.service_route``: GET
  only, never a write, an action, an upload);
* ``POST`` of ``API_BASE`` + ``auth/service-login`` (the measure session's minted ticket).

Redirects are refused and no proxy is used whatever the environment says: the request goes
to the loopback or nowhere. It reaches no business system. Pinned by the HTTP-egress gate
(``scripts/check_http_egress.py``: ALLOWED and SENDER_URLS) to this function and this one
base URL.
"""

from __future__ import annotations

from typing import Mapping, Optional
import urllib.error
import urllib.request

API_BASE = "http://127.0.0.1:8780/api/"
LOGIN = "auth/service-login"
MAX_BODY = 64 * 1024 * 1024


class SenderRefused(Exception):
    """A request not made (an unlisted route) or refused (a redirect)."""


def allowed(method: str, url: str) -> bool:
    if not url.startswith(API_BASE) or ".." in url or "\n" in url or "\r" in url:
        return False
    path = url[len(API_BASE):]
    return (method == "POST" and path == LOGIN) or (method == "GET" and bool(path))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D102
        raise SenderRefused("redirect refused")


def measure_request(method: str, url: str, headers: Mapping[str, str],
                    body: Optional[bytes], timeout: float
                    ) -> tuple[int, Mapping[str, str], bytes]:
    """One request to an allowed route: (status, lower-cased headers, the reply's body). An
    HTTP error is its status with its body."""
    if not allowed(method, url) or (method == "GET") != (body is None):
        raise SenderRefused("route not allowed")
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        reply = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        try:
            return error.code, {k.lower(): v for k, v in error.headers.items()}, \
                error.read(MAX_BODY)
        finally:
            error.close()
    with reply:
        return reply.status, {k.lower(): v for k, v in reply.headers.items()}, \
            reply.read(MAX_BODY)
