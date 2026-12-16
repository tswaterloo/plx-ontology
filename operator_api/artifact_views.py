"""One-time views of an interactive page, for the frame the app shows it in.

An interactive page the Ask built (``file_build.PAGES``) runs in a sandboxed frame
(``sandbox="allow-scripts"``: an opaque origin, no parent, no cookies to read) under its own
policy (``file_build.artifact_csp``), which only a response of its own can carry: a frame
given the page as ``srcdoc`` or a ``blob:`` URL takes the app's policy instead (a nonce its
scripts don't hold), so the page must be a navigation the API answers.

A frame's navigation carries no ``Authorization`` header. A person signed in with Microsoft
is known by that header alone (``auth.EntraAuth``), so a frame pointed at the page's route
was refused for every real person (12-15: the panel showed the 401's JSON). So the app first
asks for a view with its normal signed-in read (``mint``: the page opened through its own
door, as the reader), and frames the page's route with that view (``redeem``): the frame
needs no header or cookie.

A view is the page as its door opened it for that reader at the mint, bound to that page
(its route and id), good once and for ``TTL_SECONDS`` (a safety bound on a capability in a
URL, not a limit on what is read: the app mints one per frame it shows, at the moment it
shows it). The token is 256 random bits, held only as its SHA-256 and never logged.

Where views are kept: with a state directory, one file per view in ``<state>/artifact-views``
(0700 directory, 0600 files), which every API process of the deploy reads (the deploy's warm
switch moves readers between two processes mid-load, 12-15 review); claimed by an atomic
rename, so exactly one request across processes opens it. With none (tests, a fixture demo):
in this process's memory, said once in the log. A page's bytes sit there at most a minute
past the mint, beside the file store the same page is kept in.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

TTL_SECONDS = 60
SPOOL = "artifact-views"
# the routes a view opens (the frame's page route is ``SCOPES[scope]`` with the id)
SCOPES = {"instruct": "/api/instruct/files/{id}/artifact.html",
          "shared": "/api/shared/items/{id}/artifact.html"}
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")   # secrets.token_urlsafe(32)
_KEY = re.compile(r"^[0-9a-f]{64}\.json$")

# what a frame shows when its view does not open (said in the frame, under a policy that
# runs nothing): never the page, never a JSON error
GONE_PAGE = ("<!doctype html><meta charset=utf-8><title>Page not shown</title>"
             "<body style=\"font:13px system-ui,sans-serif;color:#555;padding:16px\">"
             "<p>This view of the page has expired or was already used. Close the page and "
             "open it again.</p>")
GONE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'; "
            "base-uri 'none'; form-action 'none'; sandbox")


def _key(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class ArtifactViews:
    """The views minted by this deploy's API processes (module doc)."""

    def __init__(self, state_dir: Optional[os.PathLike[str] | str] = None, *,
                 clock: Callable[[], float] = time.time, ttl: float = TTL_SECONDS) -> None:
        self._clock, self._ttl = clock, ttl
        self._lock = threading.Lock()
        self._held: dict[str, tuple[str, str, str, float]] = {}
        self.dir: Optional[Path] = Path(state_dir) / SPOOL if state_dir else None
        if self.dir is None:
            log.info("artifact views: held in this process only (no state directory)")

    # -- the store ------------------------------------------------------------------------

    def _spool(self) -> Path:
        assert self.dir is not None
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self.dir

    def _put(self, key: str, scope: str, target: str, page: str, expires: float) -> None:
        if self.dir is None:
            with self._lock:
                self._held[key] = (scope, target, page, expires)
            return
        spool = self._spool()
        tmp = spool / f".{key}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump({"scope": scope, "target": target, "page": page, "expires": expires}, out)
        os.replace(tmp, spool / f"{key}.json")

    def _take(self, key: str) -> Optional[tuple[str, str, str, float]]:
        """The view, removed for good (one taker across processes), or None."""
        if self.dir is None:
            with self._lock:
                return self._held.pop(key, None)
        path = self.dir / f"{key}.json"
        claimed = self.dir / f".{key}.{os.getpid()}.{secrets.token_hex(4)}.claimed"
        try:
            os.rename(path, claimed)   # atomic: exactly one request wins it
        except FileNotFoundError:
            return None
        try:
            got = json.loads(claimed.read_text("utf-8"))
            return (str(got["scope"]), str(got["target"]), str(got["page"]),
                    float(got["expires"]))
        except (OSError, ValueError, KeyError, TypeError) as error:
            log.warning("artifact view unreadable: %s", type(error).__name__)
            return None
        finally:
            claimed.unlink(missing_ok=True)

    def _sweep(self, now: float) -> None:
        """Views past their time (and claims a crashed request left) are removed."""
        if self.dir is None:
            with self._lock:
                for key in [k for k, v in self._held.items() if v[3] <= now]:
                    del self._held[key]
            return
        try:
            entries = list(os.scandir(self.dir))
        except FileNotFoundError:
            return
        for entry in entries:
            try:
                if entry.stat().st_mtime + self._ttl + 30 <= now:
                    os.unlink(entry.path)
            except FileNotFoundError:
                continue

    # -- views ----------------------------------------------------------------------------

    def mint(self, scope: str, target: str, page: str) -> str:
        """A new view of ``page`` (target ``target`` of ``scope``, already opened through its
        door for the reader); the token to put in the frame's URL."""
        if scope not in SCOPES:
            raise ValueError(f"unknown artifact view scope: {scope!r}")
        token = secrets.token_urlsafe(32)
        now = self._clock()
        self._sweep(now)
        self._put(_key(token), scope, target, page, now + self._ttl)
        return token

    def url(self, scope: str, target: str, page: str) -> str:
        """The frame's URL: the page's own route with a new view."""
        return SCOPES[scope].format(id=target) + "?view=" + self.mint(scope, target, page)

    def redeem(self, token: str, scope: str, target: str) -> Optional[str]:
        """The page the view holds, once; None (logged with its reason, never the token)
        for a malformed, unknown, used, expired or other page's view."""
        if not isinstance(token, str) or not _TOKEN.match(token):
            log.info("artifact view refused: malformed")
            return None
        now = self._clock()
        held = self._take(_key(token))
        if held is None:
            log.info("artifact view refused: unknown or used")
            return None
        got_scope, got_target, page, expires = held
        if expires <= now:
            log.info("artifact view refused: expired")
            return None
        if (got_scope, got_target) != (scope, target):
            log.warning("artifact view refused: minted for another page")
            return None
        return page

    def held(self) -> int:
        """How many views are outstanding (tests)."""
        if self.dir is None:
            with self._lock:
                return len(self._held)
        try:
            return sum(1 for e in os.scandir(self.dir) if _KEY.match(e.name))
        except FileNotFoundError:
            return 0
