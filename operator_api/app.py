"""The Workbench app API: FastAPI routes over one backend and one authenticator.

``create_app(backend, auth)`` serves the contract's endpoints (``operator_api.models``);
the backend is the real one over the console's object workspace
(``operator_api.backend.WorkspaceBackend``) or the fixture one (``operator_api.mock``).

Every route except ``GET /api/auth/config`` and ``POST /api/auth/dev-login`` resolves the
reader first (``PUBLIC_ROUTES``; a test walks every route so a new one cannot skip it).
Errors are ``{"error": {"code", "message"}}`` with a plain-language message: no stack
trace, exception text or raw upstream JSON reaches a person; an unexpected failure is
logged with an incident id the message names. Each request's route template, status and
milliseconds are logged (``operator_api.latency``), never its query or body.
"""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
import asyncio
import contextvars
from datetime import date, datetime, timezone
import gzip
import hashlib
import importlib
import itertools
import json
import logging
import os
import re
import secrets
import threading
import time
from typing import Any, Callable, Iterator, Literal, Mapping, Optional, Sequence
from urllib.parse import quote, urlsplit

from fastapi import Body, Depends, FastAPI, Path as PathParam, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse as _JSONResponse, PlainTextResponse, StreamingResponse
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import cookie_parser

from . import feedback as fb
from . import notebook
from . import sheet_api
from . import doc_api
from . import view_as as va
from .door_value import DOOR_HEADER, SESSION_HEADER, SESSION_REFUSED, door_value
from .events import EventCenter

EVENTS_POLL_SECONDS = 5.0
from .routes import page as page_routes
from . import ask_runs as ar
from . import work_log as wl
from . import memory as mem
from .stream_encoding import stream_encoding
from operating.card_text import mask_served, mask_served_in
from operating.crypto import identity
from . import models as m
from .briefing_view import HOME_GROUP_PAGE_ROWS, home_group_pages
from .auth import SESSION_COOKIE, AuthRequired, DevAuth, Reader
from . import service_login as sl
from operating.session_identity import SessionIdentityRefused
from .errors import BUSY, RecordNotFound, UserFacing, source_refused
from . import team_access

log = logging.getLogger("operator_api")
latency_log = logging.getLogger("operator_api.latency")

# The only routes the Ask canary's service session is served (session_identity.SERVICE_CANARY)
CANARY_ROUTES = frozenset({("GET", "/api/me"), ("POST", "/api/ask")})
# how far a list may be paged (late list, its supplier and search pages): every row, not 20,000
LIST_OFFSET_MOST = 10_000_000

# The page measure's service session (session_identity.SERVICE_MEASURE): the screens' reads,
# GET (a path exactly one of MEASURE_ROUTES or under one of MEASURE_PREFIXES) and the
# MEASURE_POSTS; never a write, an action, an upload or the view-as list
MEASURE_ROUTES = frozenset({
    "/api/me", "/api/home", "/api/home/bundle", "/api/home/needs", "/api/sidebar", "/api/briefing", "/api/briefing/items",
    "/api/briefing/pages", "/api/briefing/unjudged", "/api/suggestions", "/api/insights",
    "/api/insight-news", "/api/alert-kinds", "/api/late", "/api/data-health",
    "/api/data-health/export", "/api/labour",
    "/api/my-work", "/api/suggest",
    "/api/biz/page", "/api/records/list", "/api/records/views", "/api/brief/meetings", "/api/brief/weekly", "/api/team", "/api/workload",
    "/api/workload/grants", "/api/approvals", "/api/replies", "/api/autopilot",
    "/api/autopilot/catalog", "/api/autopilot/schedules", "/api/autopilot/drafts",
    "/api/trust", "/api/ops/status", "/api/watch", "/api/actions/state", "/api/prepared",
    "/api/writes", "/api/meetings/action-items", "/api/templates", "/api/templates/learned",
    # the screens' own reads the measure was refused (11-23, owner: all 18 screens valid): the
    # reader's chats list, feeds, Teams connection state, recurring instructions, action log,
    # memory (and the people it names), the answer bank and the work log; GET only, read as
    # the owner the measure's ticket names, nothing remembered or written for the session
    "/api/ask/chats", "/api/feeds", "/api/teams/connection", "/api/instructions/recurring",
    "/api/events",
    "/api/actions/log", "/api/memory", "/api/memory/people", "/api/templates/answer-bank",
    "/api/work-log",
    # a source and the records read out of it (business rule 11-23: every tool gets everything,
    # the measure session reads as the owner): GET only; no file download or upload route
    "/api/source", "/api/source/records", "/api/time-saved",
    "/api/sharepoint/folders",
    # every screen as the owner sees it (owner 11-23): the feedback list, the autopilot's
    # audit; the work log's threads and days are under MEASURE_PREFIXES
    "/api/feedback", "/api/autopilot/audit", "/api/ask/optionality",
    "/api/finance/currency-audit",
    "/api/assist/learning-health",
    "/api/schedule/overview"})
# what the measure may POST: an Ask (a service session's Ask is nobody's: no work log,
# memory, chat, upload or kept session, and always the answer path, never the
# instruction engine) and the briefing's "seen" mark, answered without marking anything
MEASURE_POSTS = frozenset({"/api/ask", "/api/ask/optionality/resolve", "/api/briefing/seen"})
MEASURE_PREFIXES = ("/api/work-log/", "/api/object/", "/api/object-section/", "/api/object-impact/",
                    "/api/explore/", "/api/history/", "/api/brief/", "/api/insights/",
                    "/api/team/", "/api/as-of/", "/api/label-changes/", "/api/label-revisions/",
                    "/api/autopilot/workflows/", "/api/meetings/follow-up/", "/api/alerts/")


def service_route(session: Any, method: str, path: str) -> bool:
    """Whether a service session (the Ask canary, the page measure) is served this route."""
    if getattr(session, "measure", False):
        if method == "POST":
            return path in MEASURE_POSTS
        return method == "GET" and ".." not in path and (
            path in MEASURE_ROUTES or path.startswith(MEASURE_PREFIXES))
    return (method, path) in CANARY_ROUTES


def _check_session_gate(
    auth: Any,
    who: Reader,
    *,
    method: str,
    path: str,
    route_path: Optional[str] = None,
    has_view_as_header: bool = False,
    allow_warm_ahead: bool = False,
) -> Optional[str]:
    """Shared pure session authorization gate enforced by both ``reader()`` and
    ``_StreamingSafeGZipMiddleware._cache_key()`` before any hot-read cache lookup.

    Enforces ``warm_ahead``, ``view_as``, ``service_login.allowed()``,
    ``service_login.walk_refusal()``, and ``canary`` route/view-as restrictions identically.
    Returns the session's ``service`` name (or None) on allow; raises ``AuthRequired`` on refusal."""
    session = getattr(who, "session", None)
    if not allow_warm_ahead and getattr(session, "warm_ahead", False):
        raise AuthRequired("sign_in_required")
    if getattr(session, "view_as", False):
        raise AuthRequired("sign_in_required")
    service = getattr(session, "service", None)
    if service is not None:
        login = getattr(auth, "service_login", None)
        if login is not None and not login.allowed(service):
            raise AuthRequired("service_off", 403)
        if service == sl.SERVICE_WALK:
            refused = sl.walk_refusal(method, route_path)
            if refused is not None:
                raise AuthRequired(refused, 403)
    if getattr(session, "canary", False) and (
        not service_route(session, method, path) or has_view_as_header
    ):
        raise AuthRequired("canary_route_refused", 403)
    return service


# /api/teams/callback: Microsoft's cross-site redirect carries no session; the signed,
# single-use state it returns binds the sign-in to the person who started it
# (``integrations.teams_delegated.finish``)
PUBLIC_ROUTES = frozenset({("GET", "/api/auth/config"), ("POST", "/api/auth/dev-login"),
                           ("POST", "/api/auth/service-login"),
                           ("GET", "/api/health"), ("GET", "/api/ready"),
                           ("GET", "/api/teams/callback"), ("POST", "/graph/notify")})
# the loopback addresses a deploy's probe of /api/ready comes from (never through Caddy,
# which answers /api/ready itself and adds X-Forwarded-For to everything it proxies)
LOOPBACK = frozenset({"127.0.0.1", "::1"})

MESSAGES = {
    "sign_in_required": "Please sign in with your PLX Microsoft account.",
    "canary_route_refused": "This service session is served its own routes only.",
    "ops_walk_outside_refused": "This walk session never sends, approves or writes outside "
                                "the Workbench.",
    "ops_walk_route_unclassified": "This walk session is not served this change.",
    "service_off": "This service session is switched off on this server.",
    "service_ticket_required": "Only a service session signs in here; people sign in with "
                               "Microsoft.",
    "no_workbench_access": "Your account is signed in but has no Workbench access yet. "
                           "Ask your manager or IT to grant it.",
    "insufficient_scope": "Your sign-in does not include Workbench access. Sign out and "
                          "sign in again.",
    "access_check_unavailable": "Your access could not be checked just now. You are still "
                                "signed in; try again in a moment.",
    "dev_ticket_required": "Signing in here needs the access link you were given.",
    "dev_ticket_not_accepted": "This demo sign-in does not take an access link.",
    "access_link_refused": "This access link has expired or is not valid. Ask for a new one.",
    "dev_login_not_served": "Demo sign-in is off. Sign in with Microsoft.",
    "not_found": "We couldn't find that, or you don't have access to it.",
    "moved": "This is read from {where} now; reload the app.",
    "invalid_request": "That request wasn't understood. Check it and try again.",
    "request_too_large": "Attachments can be up to ten files, 50 MB together.",
    "origin_refused": "This request came from a page the Workbench does not trust.",
    "not_served": "That part of the Workbench isn't switched on here yet.",
    "forbidden": "Only the owner and the admins can do that.",
    "notebook_read_only": "A session viewing as someone writes nothing in their name.",
    "team_leadership_only": "The Team page is open to the company's leadership only.",
    "files_unavailable": "Files can't be searched right now. Try again in a minute.",
    "original_not_held": "Only the text of this file was kept, not the file itself. Its text "
                         "is on its page.",
    "internal": "The Workbench server failed on this request. Try again; if it keeps happening, "
                "quote incident {incident}.",
}


@contextmanager
def first_partial() -> Iterator[None]:
    """A Today list or a record's page asked for by the app: with no page kept for the
    reader, answered ``reading`` after a moment rather than held for its whole first read
    (``WorkspaceBackend._serving``); the app asks again."""
    from .serving import FIRST_PARTIAL
    token = FIRST_PARTIAL.set(True)
    try:
        yield
    finally:
        FIRST_PARTIAL.reset(token)


def problem(code: str, status: int, **values: Any) -> JSONResponse:
    message = MESSAGES.get(code, MESSAGES["invalid_request"]).format(**values)
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def _incident(error: BaseException, where: str) -> str:
    incident = secrets.token_hex(4)
    log.error("incident %s in %s: %s", incident, where, type(error).__name__, exc_info=error)
    return incident


try:
    import orjson as _orjson
except ImportError:
    _orjson = None

try:
    import brotli as _brotli
except ImportError:
    _brotli = None


def _compact_json_bytes(obj: Any) -> bytes:
    """Serialize ``obj`` to compact UTF-8 JSON bytes with no extra whitespace."""
    if _orjson is not None:
        try:
            return _orjson.dumps(obj)
        except TypeError:
            pass
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class JSONResponse(_JSONResponse):
    """Every JSON body the API sends, with credential-shaped text and payment card numbers
    masked (SEC-S-09, ``operating.card_text``: a secret or a card in captured mail, an OCR
    reading or a document is never shown, whichever route reads it)."""

    def render(self, content: Any) -> bytes:
        masked = mask_served_in(content)
        if _orjson is not None:
            try:
                return _orjson.dumps(masked)
            except TypeError:
                pass
        return super().render(masked)


def sse(event: str, payload: Any) -> str:
    data = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else payload
    data = mask_served_in(data)
    return f"event: {event}\ndata: {_compact_json_bytes(data).decode('utf-8')}\n\n"


# How often a stream with nothing new to send says it is still alive (an SSE comment the
# app's parser skips): the app stops waiting after a minute of silence (``ask`` in
# app/src/lib/api.ts), so a frozen or restarted server reads as "the answer was cut off",
# never a question that waits for ever, while an answer still being worked on keeps going.
KEEP_ALIVE_SECONDS = 15.0
KEEP_ALIVE = ": keep-alive\n\n"


def origin_allowed(origin: str, headers: Any, allowed_origins: frozenset[str]) -> bool:
    """A browser POST's ``Origin`` is the page's own origin: the host the browser
    addressed, or one named with ``--allowed-origin``.

    The host the browser addressed is ``X-Forwarded-Host`` when a proxy in front set one,
    else ``Host``. Both deployed fronts are on the app's own host and set it from the
    browser's ``Host``: Caddy (``/api/*`` to the API, Host kept) and the Next.js rewrite
    of ``next start``/``next dev`` (Host becomes the API's loopback address, the browser's
    goes to ``X-Forwarded-Host``). A cross-site page cannot forge it: a browser sends no
    custom header cross-origin without a CORS preflight, and the API grants none. A
    header listing several hosts is not trusted (fail closed to ``Host``).
    """
    if origin in allowed_origins:
        return True
    netloc = urlsplit(origin).netloc
    if not netloc:
        return False   # "null" and other opaque origins
    forwarded = (headers.get("x-forwarded-host") or "").strip()
    if forwarded and "," not in forwarded:
        return netloc.lower() == forwarded.lower()
    return netloc.lower() == (headers.get("host") or "").strip().lower()


from .write_screens import (  # noqa: E402,F401
    ASK_RUN_WRITES, CHAT_WRITES, READ_POSTS, WRITE_SCREENS, _ASSIST_WORKFLOW_SCREENS,
    _SCREEN_HOT_PATHS, _hot_paths_for_screens, _is_read_post, _write_screens_for)


# Who besides the owner reads the reliability alarms: the Team view's readers (object ids or
# addresses), one list for both (operator_api.team_view, 2026-11-11).
OPS_READERS_ENV = "PLX_TEAM_VIEW_READERS"


# Every request body but a file's (``STREAMED``): notes, decisions, questions and sign-in
# bodies are a few kilobytes to a few megabytes (SEC-007). A file goes to ``STREAMED`` and is
# written to disk as it arrives; no size limit (owner 11-23).
BODY_MAX = 1024 * 1024
# a question's JSON body: its text and history (a file is sent by upload, or inline when small)
ASK_JSON_MAX = 64 * 1024 * 1024   # a transport guard on memory, not a read limit
STREAMED = frozenset({"/api/ask/files",
                      "/api/files/sheet/save",    # reads its own body after sign-in (sheet_api)
                      "/api/files/doc/save"})     # the same, for the document editor (doc_api)
# Threads for the synchronous routes at once (AnyIO's default is 40). A screen route's
# thread waits on the read workers (up to its read limit), so at 40 such waits every other
# route queued behind them, the ones that read nothing too (11-16 walk: /api/auth/config
# up to 40 s, /api/health 29 s, /api/me 44 s with 93 requests in flight). A waiting
# thread holds no worker and little memory; the read workers still bound the real work.
ROUTE_THREADS = 256


# A record id no record can have (malformed for its type, ``ObjectWorkspace``): read as
# not found, as an unseen record is (no oracle), never a 500 incident (11-13: a Sage AR id
# with padded spaces in /api/object raised one).
BAD_OBJECT_IDS = frozenset({"object_id_invalid", "object_id_required"})
# A reader's people and conversations (Memory, Home's side panel) worked out from one read
# of their mail are served again for this long (``_people_of``).
PEOPLE_SECONDS = 600

READ_TIMEOUT = UserFacing("timeout", "That took too long to read. Try again in a moment; "
                          "if it keeps happening, tell the Workbench team.", 504)


# Postgres at its connection limit (11-18 3:46-4:12 PM ET "sorry, too many clients
# already", SQLSTATE 53300, also when the store's reconnect was refused for it): the
# Workbench is busy, try again (503), never "the server failed" (500). Any other connection
# failure (wrong password, server down, a pool that got none: its cause unknown) stays an
# incident, so a misconfiguration is logged, never hidden as busy.
# Matched on the error's words too, as libpq gives no SQLSTATE before a session.
_DB_REFUSED = ("too many clients", "remaining connection slots are reserved")
# Postgres not taking connections for a moment: shutting down, starting up, in recovery
# (SQLSTATE 57P03 ``cannot_connect_now``; 12-18 walk: a planned Postgres stop gave a file's
# versions and its document 500 incidents). Busy, try again (503 with Retry-After), logged as
# a warning; a wrong password or an unreachable server is still an incident.
_DB_NOT_NOW = ("the database system is shutting down", "the database system is starting up",
               "the database system is in recovery mode", "the database system is not yet "
               "accepting connections", "the database system is not accepting connections")


def _db_refused(error: BaseException) -> bool:
    """``error`` or what it was raised from is Postgres refusing a connection at its
    connection limit, or not taking connections for a moment (``_DB_NOT_NOW``)."""
    seen = 0
    while error is not None and seen < 8:
        if getattr(error, "sqlstate", None) in ("53300", "57P03") \
                or type(error).__name__ in ("TooManyConnections", "CannotConnectNow") \
                or any(w in str(error) for w in _DB_REFUSED):
            return True
        if any(w in str(error) for w in _DB_NOT_NOW):
            log.warning(
                "postgres not taking connections now: answered busy (503): %s",
                type(error).__name__)
            return True
        error = error.__cause__ or error.__context__  # type: ignore[assignment]
        seen += 1
    return False


def _known(error: BaseException) -> Optional[JSONResponse]:
    """The honest answer to a failure with a known meaning, else None (an incident): a
    malformed record id or a ``RecordNotFound`` is not found (404), any other ``KeyError``
    an incident; a store read stopped at its time limit (a SQLite interrupt, a Postgres
    statement cancelled: ``sqlite3.OperationalError`` "interrupted"; a Postgres read that
    waited past the role's ``lock_timeout`` behind a schema change) timed out (504), never
    "the server failed"."""
    import sqlite3
    if _db_refused(error):
        return JSONResponse({"error": {"code": BUSY.code, "message": BUSY.message}},
                            status_code=BUSY.status, headers={"Cache-Control": "no-store",
                                                              "Retry-After": "5"})
    if isinstance(error, RecordNotFound):   # a record not one the reader may read
        return problem("not_found", 404)
    if isinstance(error, ValueError) and str(error) in BAD_OBJECT_IDS:
        return problem("not_found", 404)
    if isinstance(error, sqlite3.OperationalError) and (
            str(error) == "interrupted"
            or str(error).startswith(("postgres: LockNotAvailable", "postgres: QueryCanceled"))):
        return JSONResponse({"error": {"code": READ_TIMEOUT.code,
                                       "message": READ_TIMEOUT.message}},
                            status_code=READ_TIMEOUT.status,
                            headers={"Cache-Control": "no-store"})
    return None


class BodyLimit:
    """A request body over its route's limit is refused (413) before any of it is parsed
    (every route, signed in or not: ``limits`` by path, else ``limit``): a stated length
    over it at once, a streamed one once it passes it. The body is read in full only up
    to the limit, then handed on. GET and HEAD carry no body and pass through."""

    def __init__(self, app: Any, limit: int, limits: Optional[Mapping[str, int]] = None,
                 streamed: frozenset = frozenset()) -> None:
        self.app, self.limit, self.limits = app, limit, dict(limits or {})
        self.streamed = streamed

    async def __call__(self, scope: Any, receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http" or scope.get("method") in ("GET", "HEAD") \
                or scope.get("path") in self.streamed:   # a file's route reads its own stream
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        limit = self.limits.get(path) or next(
            (v for k, v in self.limits.items() if k.endswith("/") and path.startswith(k)), self.limit)
        stated = dict(scope.get("headers") or ()).get(b"content-length")
        try:
            too_big = stated is not None and int(stated) > limit
        except ValueError:
            too_big = True
        chunks: list[bytes] = []
        size, more = 0, True
        while more and not too_big:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            too_big = size > limit
            chunks.append(chunk)
            more = message.get("more_body", False)
        if too_big:
            await problem("request_too_large", 413)(scope, receive, send)
            return
        body, sent = b"".join(chunks), False

        async def replay() -> dict:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await self.app(scope, replay, send)


from .app_http_helpers import (  # noqa: E402,F401
    POLICY_REFUSED,
    _API_VARY_HEADER,
    _API_VARY_TOKENS,
    _API_WIRE_VARY_HEADER,
    _API_WIRE_VARY_TOKENS,
    _POLICY_CODE,
    _accepts_encoding,
    _ensure_vary,
    _etag_matches,
    _weak_etag,
    _wire_etag,
    public_policy_status,
)
from .wire_codec import (  # noqa: E402,F401
    BATCH_SUB_SCOPE_KEY,
    MAX_BATCH_ITEMS,
    WIRE_HEADER_BYTES,
    WIRE_VERSION_BYTES,
    dispatch_batch,
    encode_wire_bytes,
)


# Internal-only ASGI scope key for in-process warm/SWR refreshes (impossible to forge over HTTP)
_WARM_SCOPE_KEY = object()

_WARM_PRIMARY_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("/api/home", ""),
    ("/api/home/bundle", ""),
    ("/api/home/needs", ""),
    ("/api/briefing", "since_visit=false"),
    ("/api/late", "offset=0&limit=8"),
    ("/api/late", "offset=0&limit=25"),
    ("/api/late", "offset=0&limit=100"),
    ("/api/sidebar", ""),
    ("/api/suggestions", ""),
    ("/api/approvals", ""),
    ("/api/replies", ""),
    ("/api/autopilot/drafts", ""),
    ("/api/autopilot", ""),
    ("/api/insights", ""),
    ("/api/insight-news", ""),
    ("/api/assist/jobs", ""),
    ("/api/assist/workflows", ""),
    ("/api/brief/meetings", ""),
    ("/api/meetings/action-items", ""),
    ("/api/records/list", "view=purchase_orders&limit=25"),
    ("/api/records/list", "view=customers&limit=25"),
    ("/api/records/list", "view=sales_orders&limit=25"),
    ("/api/records/list", "view=suppliers&limit=25"),
    ("/api/team", ""),
    ("/api/workload", ""),
    ("/api/labour", ""),
    ("/api/sharepoint/folders", ""),
    ("/api/ask/optionality", ""),
)
_WARM_OPS_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("/api/ops/status", ""),
    ("/api/data-health", ""),
)


class _HotCacheEntry:
    """Mutable per-key hot-read cache entry storing pre-masked JSON plus lazily populated
    pre-compressed ``br`` / ``gz`` and ``X-PLX-Wire: 1`` compact variants."""
    __slots__ = (
        "cache_key", "inputs", "expires_at", "swr_until", "raw", "gz", "br", "etag",
        "content_type", "door", "size_bytes", "extra_headers",
        "wire_computed", "wire_raw", "wire_gz", "wire_br", "wire_etag",
    )

    def __init__(self, *, cache_key: tuple, inputs: Any, expires_at: float, swr_until: float,
                 raw: bytes, gz: Optional[bytes], br: Optional[bytes],
                 etag: bytes, content_type: bytes, door: str,
                 extra_headers: tuple[tuple[bytes, bytes], ...] = ()) -> None:
        self.cache_key = cache_key
        self.inputs = inputs
        self.expires_at = expires_at
        self.swr_until = swr_until
        self.raw = raw
        self.gz = gz
        self.br = br
        self.etag = etag
        self.content_type = content_type
        self.door = door
        self.extra_headers = extra_headers
        self.wire_computed = False
        self.wire_raw: Optional[bytes] = None
        self.wire_gz: Optional[bytes] = None
        self.wire_br: Optional[bytes] = None
        self.wire_etag: Optional[bytes] = None
        self.size_bytes = len(raw) + (len(gz) if gz else 0) + (len(br) if br else 0)


class _HotReadCache:
    """Short-TTL, reader-scoped, door-scoped, write-invalidated response cache with
    stale-while-revalidate (SWR) for hot GETs.

    Stores pre-masked JSON bytes alongside pre-compressed Brotli/GZip bytes, optional
    ``X-PLX-Wire: 1`` compact bytes, and weak ETags so warm reads, cold-prewarmed opens,
    and reloads return in <2ms without repeating Pydantic serialization, regex masking,
    JSON encoding, or compression. Never caches view-as, streaming, non-200, or unsettled
    (``reading:true`` / ``stale_since``) responses. Isolation is strictly keyed by
    ``(reader_key, scope_mark, path, query)`` so any change to reader identity, door,
    department grants, markings, or exclusions misses at once."""

    SWR_WINDOW_SECONDS: float = 1200.0

    _EXACT_TTL: dict[str, float] = {
        "/api/me": 30.0,
        "/api/sharepoint/folders": 300.0,
        "/api/records/views": 120.0,
        "/api/ask/optionality": 120.0,
        "/api/alert-kinds": 60.0,
        "/api/autopilot/catalog": 60.0,
        "/api/autopilot/colleagues": 60.0,
        "/api/autopilot/schedules": 30.0,
        "/api/autopilot/audit": 20.0,
        "/api/suggest": 30.0,
        "/api/source": 30.0,
        "/api/source/records": 30.0,
        "/api/biz/page": 20.0,
        "/api/purchase-orders/closure": 20.0,
        "/api/watch": 20.0,
        "/api/actions/state": 20.0,
        "/api/suggestions": 30.0,
        "/api/sidebar": 30.0,
        "/api/home/bundle": 30.0,
        "/api/home/needs": 30.0,
        "/api/home": 30.0,
        "/api/briefing": 20.0,
        "/api/briefing/items": 20.0,
        "/api/briefing/pages": 20.0,
        "/api/briefing/unjudged": 20.0,
        "/api/replies": 20.0,
        "/api/my-work": 20.0,
        "/api/prepared": 20.0,
        "/api/writes": 15.0,
        "/api/late": 30.0,
        "/api/records/list": 30.0,
        "/api/team": 45.0,
        "/api/labour": 120.0,
        "/api/workload": 60.0,
        "/api/workload/grants": 60.0,
        "/api/time-saved": 60.0,
        "/api/approvals": 20.0,
        "/api/brief/meetings": 30.0,
        # never /api/brief/weekly nor /api/brief/{type}/{id}: opening one is the person
        # asking (``preset_answers``) and its payload changes when the run lands; a kept
        # response served stale (SWR) while the refresh asked showed the owner an empty
        # review (12-09 walk)
        "/api/meetings/action-items": 30.0,
        "/api/insights": 30.0,
        "/api/insights/pages": 45.0,
        "/api/insight-news": 30.0,
        "/api/assist/jobs": 15.0,
        "/api/assist/workflows": 20.0,
        "/api/assist/learning-health": 30.0,
        "/api/autopilot/drafts": 20.0,
        "/api/autopilot": 20.0,
        "/api/ask/chats": 15.0,
        "/api/data-health": 30.0,
        "/api/answers/gaps": 30.0,
        "/api/answers/observed": 30.0,
        "/api/measures/candidates": 30.0,
        "/api/feedback": 15.0,
        "/api/ops/status": 15.0,
        "/api/trust": 30.0,
        "/api/templates": 30.0,
        "/api/templates/learned": 30.0,
        "/api/templates/answer-bank": 30.0,
        "/api/memory": 20.0,
        "/api/memory/people": 30.0,
        "/api/actions/log": 15.0,
        "/api/work-log": 15.0,
        "/api/work-log/autopilot-days": 30.0,
        "/api/files": 20.0,
        "/api/feeds": 30.0,
        "/api/teams/connection": 30.0,
        "/api/instructions/recurring": 20.0,
        "/api/finance/currency-audit": 60.0,
        "/api/schedule/overview": 30.0,
    }
    _PREFIX_TTL: tuple[tuple[str, float], ...] = (
        ("/api/object-section/", 30.0),
        ("/api/object-impact/", 20.0),
        ("/api/object/", 20.0),
        ("/api/record-pack/", 20.0),
        ("/api/explore/", 30.0),
        ("/api/history/", 30.0),
        ("/api/as-of/", 30.0),
        ("/api/label-revisions/", 30.0),
        ("/api/label-changes/", 30.0),
        ("/api/insights/", 30.0),
        ("/api/team/", 30.0),
        ("/api/work-log/threads/", 15.0),
        ("/api/autopilot/workflows/", 20.0),
        ("/api/meetings/follow-up/", 20.0),
        ("/api/alerts/", 20.0),
    )

    def __init__(self, *, max_entries: int = 512, max_bytes: int = 4_000_000,
                 max_total_bytes: int = 32 * 1024 * 1024,
                 swr_window: Optional[float] = None) -> None:
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._max_total_bytes = max_total_bytes
        self._swr_window = self.SWR_WINDOW_SECONDS if swr_window is None else max(0.0, float(swr_window))
        self._total_bytes = 0
        self._lock = threading.Lock()
        # swr_key: (reader_key, scope_mark, path, query) -> _HotCacheEntry
        self._entries: "OrderedDict[tuple, _HotCacheEntry]" = OrderedDict()
        # Lightweight ETag-only index so 304 Not Modified still short-circuits in <1ms even
        # when full response bodies were evicted by max_total_bytes (strictly keyed on exact
        # inputs + scope_mark + reader_key and cleared on every write invalidation).
        self._etags: "OrderedDict[tuple, tuple[Any, float, bytes, str]]" = OrderedDict()
        self._max_etags = max(2048, max_entries * 4)

    @classmethod
    def ttl_for(cls, path: str) -> float:
        ttl = cls._EXACT_TTL.get(path)
        if ttl is not None:
            return ttl
        for prefix, pttl in cls._PREFIX_TTL:
            if path.startswith(prefix):
                return pttl
        return 0.0

    @staticmethod
    def _swr_key(key: tuple) -> tuple:
        return (key[0], key[1], key[3], key[4])

    def get(self, key: tuple) -> Optional[tuple[bytes, Optional[bytes], bytes, bytes, str]]:
        now = time.monotonic()
        skey = self._swr_key(key)
        with self._lock:
            entry = self._entries.get(skey)
            if entry is None:
                return None
            if now >= entry.swr_until:
                self._entries.pop(skey, None)
                self._total_bytes = max(0, self._total_bytes - entry.size_bytes)
                return None
            if entry.inputs != key[2] or now >= entry.expires_at:
                return None
            self._entries.move_to_end(skey)
            return entry.raw, entry.gz, entry.etag, entry.content_type, entry.door

    def get_swr(self, key: tuple) -> tuple[Optional[tuple[bytes, Optional[bytes], bytes, bytes, str]], bool]:
        """Return ``(cached_payload, needs_refresh)`` for ``key``. Serves instantly if within
        ``swr_until`` for the exact same ``(reader_key, scope_mark, path, query)`` and signals
        ``needs_refresh=True`` when fresh TTL expired or ``inputs`` moved."""
        entry, needs_refresh = self.get_entry_swr(key)
        if entry is None:
            return None, False
        return (entry.raw, entry.gz, entry.etag, entry.content_type, entry.door), needs_refresh

    def get_entry_swr(self, key: tuple) -> tuple[Optional[_HotCacheEntry], bool]:
        """Return ``(_HotCacheEntry, needs_refresh)`` for ``key``."""
        now = time.monotonic()
        skey = self._swr_key(key)
        with self._lock:
            entry = self._entries.get(skey)
            if entry is None:
                return None, False
            if now >= entry.swr_until:
                self._entries.pop(skey, None)
                self._total_bytes = max(0, self._total_bytes - entry.size_bytes)
                return None, False
            self._entries.move_to_end(skey)
            is_fresh = (entry.inputs == key[2] and now < entry.expires_at)
            return entry, (not is_fresh)

    def store_variant(self, entry: _HotCacheEntry, *,
                      gz: Optional[bytes] = None, br: Optional[bytes] = None,
                      wire_computed: Optional[bool] = None,
                      wire_raw: Optional[bytes] = None,
                      wire_etag: Optional[bytes] = None,
                      wire_gz: Optional[bytes] = None,
                      wire_br: Optional[bytes] = None) -> None:
        """Lazily attach pre-compressed or compact-wire bytes to an existing cache entry."""
        added = 0
        with self._lock:
            if gz is not None and entry.gz is None:
                entry.gz = gz
                added += len(gz)
            if br is not None and entry.br is None:
                entry.br = br
                added += len(br)
            if wire_computed is not None and not entry.wire_computed:
                entry.wire_computed = wire_computed
                if wire_raw is not None:
                    entry.wire_raw = wire_raw
                    entry.wire_etag = wire_etag
                    added += len(wire_raw)
            if wire_gz is not None and entry.wire_gz is None:
                entry.wire_gz = wire_gz
                added += len(wire_gz)
            if wire_br is not None and entry.wire_br is None:
                entry.wire_br = wire_br
                added += len(wire_br)
            # Compression can yield while a write invalidates or replaces the
            # entry. Only bytes retained by this cache count toward its budget.
            if added and self._entries.get(entry.cache_key) is entry:
                entry.size_bytes += added
                self._total_bytes += added
                self._trim_locked()

    def _trim_locked(self) -> None:
        while self._entries and (len(self._entries) > self._max_entries
                                 or self._total_bytes > self._max_total_bytes):
            _, evicted = self._entries.popitem(last=False)
            self._total_bytes -= evicted.size_bytes

    def get_etag(self, key: tuple) -> Optional[tuple[bytes, str]]:
        """Return ``(etag, door)`` when ``key`` matches an exact ``(reader_key, scope_mark,
        inputs, path, query)`` recently served and still within ``swr_until``, even if the
        full body was evicted by ``max_total_bytes``. Used for <1ms 304 short-circuits."""
        now = time.monotonic()
        skey = self._swr_key(key)
        with self._lock:
            entry = self._etags.get(skey)
            if entry is None:
                return None
            if now >= entry[1]:
                self._etags.pop(skey, None)
                return None
            if entry[0] != key[2]:
                return None
            self._etags.move_to_end(skey)
            return entry[2], entry[3]

    def put(self, key: tuple, *, raw: bytes, gz: Optional[bytes], etag: bytes,
            content_type: bytes, door: str, ttl: float,
            br: Optional[bytes] = None,
            extra_headers: tuple[tuple[bytes, bytes], ...] = ()) -> Optional[_HotCacheEntry]:
        if len(raw) > self._max_bytes:
            return None
        # Never cache partial/in-progress or stale-served responses
        if b'"reading":true' in raw or b'"reading": true' in raw:
            return None
        # a model panel being worked out (``panel_answers``): its answer lands in the background
        if b'"status":"asking"' in raw or b'"status": "asking"' in raw:
            return None
        if b'"stale_since":"' in raw or b'"stale_since": "' in raw:
            return None
        # Never cache a /api/home/bundle response containing any failed sub-part
        if key[3] == "/api/home/bundle" and (b'"error":{' in raw or b'"error": {' in raw):
            return None
        now = time.monotonic()
        expires = now + ttl
        swr_until = now + max(ttl, self._swr_window)
        skey = self._swr_key(key)
        entry = _HotCacheEntry(
            cache_key=skey, inputs=key[2], expires_at=expires, swr_until=swr_until,
            raw=raw, gz=gz, br=br, etag=etag, content_type=content_type,
            door=door, extra_headers=extra_headers,
        )
        with self._lock:
            prev = self._entries.pop(skey, None)
            if prev is not None:
                self._total_bytes = max(0, self._total_bytes - prev.size_bytes)
            self._entries[skey] = entry
            self._total_bytes += entry.size_bytes
            self._entries.move_to_end(skey)
            self._etags[skey] = (key[2], swr_until, etag, door)
            self._etags.move_to_end(skey)
            while len(self._etags) > self._max_etags:
                self._etags.popitem(last=False)
            self._trim_locked()
        return entry

    def invalidate_reader(self, reader_key: str) -> None:
        with self._lock:
            dead = [k for k in self._entries if k[0] == reader_key]
            for k in dead:
                evicted = self._entries.pop(k, None)
                if evicted is not None:
                    self._total_bytes = max(0, self._total_bytes - evicted.size_bytes)
            for k in [k for k in self._etags if k[0] == reader_key]:
                self._etags.pop(k, None)

    def invalidate_reader_paths(self, reader_key: str, paths: tuple[str, ...]) -> None:
        if not paths:
            return
        exact = frozenset(p for p in paths if not p.endswith("/"))
        prefixes = tuple(p for p in paths if p.endswith("/"))
        with self._lock:
            dead = [
                k for k in self._entries
                if k[0] == reader_key and (
                    k[2] in exact or any(k[2].startswith(pf) for pf in prefixes)
                )
            ]
            for k in dead:
                evicted = self._entries.pop(k, None)
                if evicted is not None:
                    self._total_bytes = max(0, self._total_bytes - evicted.size_bytes)
            for k in [
                k for k in self._etags
                if k[0] == reader_key and (
                    k[2] in exact or any(k[2].startswith(pf) for pf in prefixes)
                )
            ]:
                self._etags.pop(k, None)

    def invalidate_path(self, path_prefix: str) -> None:
        with self._lock:
            dead = [k for k in self._entries if k[2].startswith(path_prefix)]
            for k in dead:
                evicted = self._entries.pop(k, None)
                if evicted is not None:
                    self._total_bytes = max(0, self._total_bytes - evicted.size_bytes)
            for k in [k for k in self._etags if k[2].startswith(path_prefix)]:
                self._etags.pop(k, None)

    def invalidate_all(self) -> None:
        with self._lock:
            self._entries.clear()
            self._etags.clear()
            self._total_bytes = 0


class _HotCacheWarmer:
    """Background server-side pre-warmer for ``_HotReadCache`` so cold opens of primary
    screens serve in <10ms from warm per-reader, per-door snapshots rather than waiting
    1.5-5s for cold reads. Strictly isolated by ``(reader.key, scope_mark)`` and never
    caches view-as or canary sessions."""

    ACTIVE_TTL_SECONDS = 3600.0
    MIN_WARM_INTERVAL_SECONDS = 120.0
    PERPETUAL_WARM_INTERVAL_SECONDS = 300.0
    POLL_INTERVAL_SECONDS = 30.0
    FAIL_BACKOFF_SECONDS = 120.0
    MAX_ACTIVE_READERS = 24
    MAX_PERPETUAL_READERS = 8

    def __init__(self, app: FastAPI, backend: Any, hot_cache: _HotReadCache,
                 ops_reader: Callable[[Reader], bool]) -> None:
        self._app = app
        self._backend = backend
        self._hot_cache = hot_cache
        self._ops_reader = ops_reader
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # reader.key -> (Reader, last_seen_monotonic, last_warmed_monotonic)
        self._active: dict[str, tuple[Reader, float, float]] = {}
        self._inflight: set[tuple[str, str, str]] = set()
        self._failed_until: dict[tuple[str, str, str], float] = {}
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="plx-hot-warm")

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._loop = loop
            self._stop.clear()
            self._thread = threading.Thread(target=self._run_loop, daemon=True,
                                            name="plx-hot-cache-warmer")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def forget(self, reader_key: str) -> None:
        with self._lock:
            self._active.pop(reader_key, None)

    def _valid_reader(self, who: Reader) -> bool:
        session = getattr(who, "session", None)
        if session is None or getattr(session, "view_as", False) or getattr(session, "canary", False):
            return False
        exp = getattr(session, "expires_at", None)
        if isinstance(exp, (int, float)) and exp <= time.time():
            return False
        ref = getattr(session, "session_ref", None)
        revoked = getattr(self._backend, "revoked", None)
        if isinstance(ref, str) and callable(revoked):
            try:
                if revoked(ref):
                    return False
            except Exception:  # noqa: BLE001
                return False
        return True

    def _endpoints_for(self, who: Reader) -> tuple[tuple[str, str], ...]:
        eps = _WARM_PRIMARY_ENDPOINTS
        try:
            if self._ops_reader(who):
                eps = eps + _WARM_OPS_ENDPOINTS
        except Exception:  # noqa: BLE001
            pass
        return eps

    def warm_reader(self, who: Reader, *, force: bool = False,
                    endpoints: Optional[tuple[tuple[str, str], ...]] = None) -> None:
        if self._stop.is_set() or not self._valid_reader(who):
            return
        now = time.monotonic()
        with self._lock:
            if self._loop is None or self._loop.is_closed():
                return
            prev = self._active.get(who.key)
            last_warmed = prev[2] if prev is not None else -self.MIN_WARM_INTERVAL_SECONDS
            self._active[who.key] = (who, now, last_warmed)
            while len(self._active) > self.MAX_ACTIVE_READERS:
                oldest = min(self._active, key=lambda k: self._active[k][1])
                self._active.pop(oldest, None)
            if not force and endpoints is None and now - last_warmed < self.MIN_WARM_INTERVAL_SECONDS:
                return
            if endpoints is None:
                self._active[who.key] = (who, now, now)
        targets = endpoints if endpoints is not None else self._endpoints_for(who)
        try:
            self._pool.submit(self._warm_endpoints, who, targets)
        except RuntimeError:
            pass

    def refresh_one(self, who: Reader, path: str, query: str) -> None:
        if self._stop.is_set() or not self._valid_reader(who):
            return
        with self._lock:
            if self._loop is None or self._loop.is_closed():
                return
        try:
            self._pool.submit(self._warm_endpoints, who, ((path, query),))
        except RuntimeError:
            pass

    def _is_fresh_in_cache(self, who: Reader, path: str, query: str) -> bool:
        try:
            doors = getattr(self._backend, "doors", None)
            if doors is not None and hasattr(doors, "access_mark"):
                access = doors.access_mark(who)
                door = door_value(who, access)
                if door is None:
                    return False
                scope_mark = door
            else:
                scope_mark = f"local:{who.key}:{getattr(who, 'mode', '')}"
            inputs_fn = getattr(self._backend, "inputs_stamp", None)
            inputs = inputs_fn() if callable(inputs_fn) else None
            return self._hot_cache.get((who.key, scope_mark, inputs, path, query)) is not None
        except Exception:  # noqa: BLE001
            return False

    def _yield_to_live(self) -> None:
        serving_fn = getattr(self._backend, "serving", None)
        if not callable(serving_fn):
            return
        for _ in range(8):
            if self._stop.is_set():
                return
            try:
                if not serving_fn():
                    return
            except Exception:  # noqa: BLE001
                return
            self._stop.wait(0.25)

    def _warm_endpoints(self, who: Reader, endpoints: tuple[tuple[str, str], ...]) -> None:
        for path, query in endpoints:
            if self._stop.is_set() or not self._valid_reader(who):
                return
            fkey = (who.key, path, query)
            now = time.monotonic()
            with self._lock:
                if fkey in self._inflight:
                    continue
                if now < self._failed_until.get(fkey, 0.0):
                    continue
                self._inflight.add(fkey)
                loop = self._loop
            if loop is None or loop.is_closed():
                with self._lock:
                    self._inflight.discard(fkey)
                return
            try:
                if self._is_fresh_in_cache(who, path, query):
                    continue
                self._yield_to_live()
                if self._stop.is_set():
                    return
                fut = asyncio.run_coroutine_threadsafe(self._dispatch_one(who, path, query), loop)
                status = fut.result(timeout=45.0)
                if isinstance(status, int) and status >= 400:
                    with self._lock:
                        self._failed_until[fkey] = time.monotonic() + self.FAIL_BACKOFF_SECONDS
            except Exception:  # noqa: BLE001 - best-effort warmup
                with self._lock:
                    self._failed_until[fkey] = time.monotonic() + self.FAIL_BACKOFF_SECONDS
            finally:
                with self._lock:
                    self._inflight.discard(fkey)

    async def _dispatch_one(self, who: Reader, path: str, query: str) -> int:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("latin-1"),
            "headers": [(b"accept-encoding", b"zstd"), (b"x-forwarded-for", b"127.0.0.1")],
            "client": ("127.0.0.1", 0),
            "server": ("127.0.0.1", 0),
            _WARM_SCOPE_KEY: who,
        }
        status_box = [200]

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                status_box[0] = int(message.get("status", 200))
            return None

        await self._app(scope, receive, send)
        return status_box[0]

    def _known_readers_to_warm(self) -> list[Reader]:
        identity_for = getattr(self._backend, "identity_for", None)
        prewarm_people = getattr(self._backend, "prewarm_people", None)
        if not (callable(identity_for) and callable(prewarm_people)):
            return []
        revoked = getattr(self._backend, "revoked", None)
        mode = str(getattr(self._backend, "reader_mode", "dev") or "dev")
        out: list[Reader] = []
        try:
            people = list(prewarm_people())[:self.MAX_PERPETUAL_READERS]
        except Exception:  # noqa: BLE001
            return []
        doors = getattr(self._backend, "doors", None)
        pilot_fn = getattr(self._backend, "pilot_reader_oids", None)
        pilots = set(pilot_fn()) if callable(pilot_fn) else set()
        for oid, exp, ref in people:
            try:
                if ref is not None and callable(revoked) and revoked(ref):
                    continue
                session = identity_for(oid, exp)
                r = Reader(session, mode, "", None)
                if doors is not None and oid.lower() in pilots and hasattr(doors, "pin"):
                    doors.pin(r)
                out.append(r)
            except Exception:  # noqa: BLE001
                continue
        return out

    def _run_loop(self) -> None:
        # Initial startup pass for known/pilot/recent readers (after a brief pause for workers to settle)
        last_known_warm = time.monotonic()
        if not self._stop.wait(1.0):
            for who in self._known_readers_to_warm():
                if self._stop.is_set():
                    return
                self._warm_endpoints(who, self._endpoints_for(who))
            last_known_warm = time.monotonic()
        inputs_fn = getattr(self._backend, "inputs_stamp", None)
        try:
            last_inputs = inputs_fn() if callable(inputs_fn) else None
        except Exception:  # noqa: BLE001
            last_inputs = None
        while not self._stop.wait(self.POLL_INTERVAL_SECONDS):
            try:
                cur_inputs = inputs_fn() if callable(inputs_fn) else None
            except Exception:  # noqa: BLE001
                cur_inputs = last_inputs
            inputs_changed = cur_inputs is not None and cur_inputs != last_inputs
            if cur_inputs is not None:
                last_inputs = cur_inputs
            now = time.monotonic()
            to_warm: list[Reader] = []
            seen_keys: set[str] = set()
            with self._lock:
                for key in list(self._active):
                    who, last_seen, last_warmed = self._active[key]
                    if now - last_seen > self.ACTIVE_TTL_SECONDS or not self._valid_reader(who):
                        self._active.pop(key, None)
                        continue
                    if inputs_changed or now - last_warmed >= self.MIN_WARM_INTERVAL_SECONDS:
                        self._active[key] = (who, last_seen, now)
                        to_warm.append(who)
                        seen_keys.add(who.key)
            if inputs_changed or now - last_known_warm >= self.PERPETUAL_WARM_INTERVAL_SECONDS:
                last_known_warm = now
                for who in self._known_readers_to_warm():
                    if who.key not in seen_keys:
                        to_warm.append(who)
                        seen_keys.add(who.key)
            for who in to_warm:
                if self._stop.is_set():
                    return
                self._warm_endpoints(who, self._endpoints_for(who))


def _fast_core_from_held(backend: Any, who: Reader, object_type: str,
                         object_id: str) -> Optional[m.ObjectPage]:
    """Serve ``core=True`` directly from ``backend._held_good`` when this exact reader's
    quick page is already cached under the exact same access policy state (<1ms vs 400ms)."""
    session = getattr(who, "session", None)
    if getattr(session, "view_as", False) or getattr(session, "canary", False):
        return None
    held_fn = getattr(backend, "_held_good", None)
    access_fn = getattr(backend, "_access_now", None)
    labelled_fn = getattr(backend, "_labelled", None)
    if not (callable(held_fn) and callable(access_fn) and callable(labelled_fn)):
        return None
    try:
        held = held_fn((who.key, getattr(who, "mode", None),
                        ("page", object_type, object_id, True)))
        if type(held) is not tuple or len(held) < 3:
            return None
        page = held[1]
        if not isinstance(page, m.ObjectPage) or getattr(page, "reading", False):
            return None
        access_now = access_fn(who)
        if access_now is None or access_now != held[2]:
            return None
        return labelled_fn(who, page, "/api/object")
    except Exception:  # noqa: BLE001 - fall back to normal object_core read
        return None


class _StreamingSafeGZipMiddleware:
    """ASGI GZip compression, weak ETag / 304 validation, and optional short-TTL hot-read cache
    for JSON/text/CSV/SVG API responses >= ``minimum_size`` bytes.

    Strictly passes through streaming media types (``text/event-stream``, ``application/x-ndjson``),
    already-encoded bodies, binary downloads, and 204/304 responses with zero buffering so live
    Ask/Insights/Events streams flush immediately."""

    _SKIP_PREFIXES = (
        b"text/event-stream",
        b"application/x-ndjson",
        b"application/octet-stream",
        b"application/pdf",
        b"application/vnd.",
        b"image/png",
        b"image/jpeg",
        b"image/webp",
        b"image/gif",
        b"image/x-icon",
    )

    _ETAG_PREFIXES = (
        b"application/json",
        b"text/plain",
        b"text/csv",
        b"text/html",
        b"text/markdown",
        b"image/svg+xml",
        b"application/xml",
    )

    def __init__(self, app: Any, *, minimum_size: int = 256, compresslevel: int = 6,
                 brotli_quality: int = 5, brotli_cached_quality: int = 6,
                 hot_cache: Optional[_HotReadCache] = None,
                 auth: Any = None, backend: Any = None,
                 warmer: Optional[Any] = None) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel
        self.brotli_quality = brotli_quality
        self.brotli_cached_quality = brotli_cached_quality
        self.hot_cache = hot_cache
        self.auth = auth
        self.backend = backend
        self.warmer = warmer
        self._fast_in_memory_cache_key = (
            getattr(backend, "doors", None) is None
            and getattr(backend, "inputs_stamp", None) is None
            and getattr(auth, "mode", None) == "mock"
        )

    async def _compress_br(self, data: bytes, *, cached: bool) -> Optional[bytes]:
        if _brotli is None or len(data) < self.minimum_size:
            return None
        q = self.brotli_cached_quality if cached else self.brotli_quality
        out = (
            await asyncio.to_thread(_brotli.compress, data, _brotli.MODE_TEXT, q)
            if len(data) >= 32768
            else _brotli.compress(data, mode=_brotli.MODE_TEXT, quality=q)
        )
        return out if len(out) < len(data) else None

    async def _compress_gz(self, data: bytes) -> Optional[bytes]:
        if len(data) < self.minimum_size:
            return None
        out = (
            await asyncio.to_thread(gzip.compress, data, self.compresslevel)
            if len(data) >= 32768
            else gzip.compress(data, compresslevel=self.compresslevel)
        )
        return out if len(out) < len(data) else None

    @staticmethod
    def _mark_cached_read(scope: dict[str, Any], who: Optional[Reader]) -> None:
        # Cache hits already passed the session gate but bypass reader() and routing.
        # Keep service reads out of adoption, as on the normal path.
        if who is not None and getattr(who.session, "service", None) is None:
            scope.setdefault("state", {})["plx_adoption_who"] = who

    def _cache_key(self, scope: dict[str, Any], path: str, *,
                   warm_reader: Optional[Reader] = None) -> tuple[Optional[tuple], Optional[str], float, Optional[Reader]]:
        if self.hot_cache is None or (self.auth is None and warm_reader is None):
            return None, None, 0.0, None
        ttl = self.hot_cache.ttl_for(path)
        if ttl <= 0.0:
            return None, None, 0.0, None
        query = (scope.get("query_string") or b"").decode("latin-1")
        if "refresh=1" in query or "refresh=true" in query:
            return None, None, 0.0, None
        # Streaming insight routes and explicit live/refresh queries must bypass the response cache
        if path.startswith("/api/insights/") and (
            path == "/api/insights/all/stream"
            or "again=true" in query
            or "live=true" in query
        ):
            return None, None, 0.0, None
        has_view_as_header = False
        if warm_reader is not None:
            who = warm_reader
        else:
            hdrs = Headers(scope=scope)
            has_view_as_header = hdrs.get(va.HEADER) is not None
            if has_view_as_header:
                return None, None, 0.0, None
            raw_cookie = hdrs.get("cookie")
            cookies = cookie_parser(raw_cookie) if raw_cookie else {}
            try:
                who = self.auth.authenticate(hdrs, cookies)
            except Exception:  # noqa: BLE001 - let normal route auth handler report 401
                return None, None, 0.0, None
        method = str(scope.get("method") or "GET").upper()
        try:
            _check_session_gate(
                self.auth,
                who,
                method=method,
                path=path,
                route_path=path,
                has_view_as_header=has_view_as_header,
                allow_warm_ahead=(warm_reader is not None),
            )
        except AuthRequired:
            return None, None, 0.0, None
        session = getattr(who, "session", None)
        if getattr(session, "canary", False):
            return None, None, 0.0, None
        doors = getattr(self.backend, "doors", None)
        if doors is not None and hasattr(doors, "access_mark"):
            access = doors.access_mark(who)
            door = door_value(who, access)
            if door is None:
                return None, None, 0.0, None
            stamp_fn = getattr(doors, "stamp", None)
            if callable(stamp_fn):
                try:
                    dstamp = stamp_fn()
                except Exception:  # noqa: BLE001
                    dstamp = None
                scope_mark = f"{door}|{dstamp}" if dstamp is not None else door
            else:
                scope_mark = door
        else:
            door = None
            scope_mark = f"local:{who.key}:{getattr(who, 'mode', '')}"
        inputs_fn = getattr(self.backend, "inputs_stamp", None)
        try:
            inputs = inputs_fn() if callable(inputs_fn) else None
        except Exception:  # noqa: BLE001
            inputs = None
        return (who.key, scope_mark, inputs, path, query), door, ttl, who

    async def __call__(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "")
        warm_reader = scope.get(_WARM_SCOPE_KEY)
        accept = b""
        if_none_match = b""
        wire_hdr = b""
        has_forwarded = False
        for k, v in scope.get("headers") or ():
            kl = k.lower()
            if kl == b"accept-encoding":
                accept = v.lower()
            elif kl == b"if-none-match":
                if_none_match = v
            elif kl == WIRE_HEADER_BYTES:
                wire_hdr = v.strip()
            elif kl in (b"x-forwarded-for", b"x-forwarded-proto"):
                has_forwarded = True
        # When proxied behind Caddy (which runs compiled Go `encode { zstd better; gzip 6 }` on
        # non-streaming API content types), skip Python-side compression when zstd is accepted so
        # Caddy delivers faster, smaller zstd at zero Python GIL cost. Otherwise negotiate Brotli
        # (`br`) ahead of `gzip` directly from Python.
        via_proxy_zstd = _accepts_encoding(accept, b"zstd") and has_forwarded
        wants_br = _brotli is not None and _accepts_encoding(accept, b"br") and not via_proxy_zstd
        wants_gzip = _accepts_encoding(accept, b"gzip") and not via_proxy_zstd and not wants_br
        wants_compress = wants_br or wants_gzip
        is_read = method in ("GET", "HEAD")
        wants_wire = is_read and wire_hdr == WIRE_VERSION_BYTES
        vary_header = _API_WIRE_VARY_HEADER if wants_wire else _API_VARY_HEADER
        vary_tokens = _API_WIRE_VARY_TOKENS if wants_wire else _API_VARY_TOKENS

        cache_key: Optional[tuple] = None
        cache_door: Optional[str] = None
        cache_ttl = 0.0
        cache_who: Optional[Reader] = None
        if method == "GET" and self.hot_cache is not None and self.hot_cache.ttl_for(path) > 0.0:
            # Pure in-memory mock auth without doors/inputs_stamp avoids asyncio.to_thread
            # wakeup latency; real Postgres/Entra backends always offload off the event loop.
            if self._fast_in_memory_cache_key and warm_reader is None and getattr(self.backend, "doors", None) is None:
                cache_key, cache_door, cache_ttl, cache_who = self._cache_key(
                    scope, path, warm_reader=None)
            else:
                cache_key, cache_door, cache_ttl, cache_who = await asyncio.to_thread(
                    self._cache_key, scope, path, warm_reader=warm_reader)
            if cache_key is not None and warm_reader is None:
                entry, needs_refresh = self.hot_cache.get_entry_swr(cache_key)
                if entry is not None:
                    self._mark_cached_read(scope, cache_who)
                    if needs_refresh and cache_who is not None:
                        warmer = self.warmer() if callable(self.warmer) else self.warmer
                        if callable(getattr(warmer, "refresh_one", None)):
                            warmer.refresh_one(cache_who, path, cache_key[4])
                    use_wire = False
                    if wants_wire and entry.content_type.startswith(b"application/json"):
                        if not entry.wire_computed:
                            w_bytes = encode_wire_bytes(entry.raw)
                            w_etag = _wire_etag(w_bytes) if w_bytes is not None else None
                            self.hot_cache.store_variant(
                                entry, wire_computed=True, wire_raw=w_bytes, wire_etag=w_etag)
                        if entry.wire_raw is not None and entry.wire_etag is not None:
                            use_wire = True
                    etag_cached = entry.wire_etag if use_wire else entry.etag
                    assert etag_cached is not None
                    is_batch_sub = BATCH_SUB_SCOPE_KEY in scope
                    etag_hit = _etag_matches(if_none_match, etag_cached) or (
                        use_wire and _etag_matches(if_none_match, entry.etag)
                    ) or (
                        is_batch_sub
                        and not use_wire
                        and entry.wire_etag is not None
                        and _etag_matches(if_none_match, entry.wire_etag)
                    )
                    if etag_hit:
                        headers_304 = [
                            (b"etag", etag_cached),
                            (b"cache-control", b"no-store"),
                            (b"x-content-type-options", b"nosniff"),
                            (b"vary", vary_header),
                        ]
                        if use_wire:
                            headers_304.append((WIRE_HEADER_BYTES, WIRE_VERSION_BYTES))
                        if entry.door:
                            headers_304.append((DOOR_HEADER.lower().encode("ascii"), entry.door.encode("ascii")))
                        await send({"type": "http.response.start", "status": 304, "headers": headers_304})
                        await send({"type": "http.response.body", "body": b"", "more_body": False})
                        return
                    raw_target = entry.wire_raw if use_wire else entry.raw
                    assert raw_target is not None
                    enc_label: Optional[bytes] = None
                    payload = raw_target
                    if wants_br:
                        cached_br = entry.wire_br if use_wire else entry.br
                        if cached_br is None and len(raw_target) >= self.minimum_size:
                            cached_br = await self._compress_br(raw_target, cached=True)
                            if cached_br is not None:
                                if use_wire:
                                    self.hot_cache.store_variant(entry, wire_br=cached_br)
                                else:
                                    self.hot_cache.store_variant(entry, br=cached_br)
                        if cached_br is not None:
                            payload = cached_br
                            enc_label = b"br"
                    elif wants_gzip:
                        cached_gz = entry.wire_gz if use_wire else entry.gz
                        if cached_gz is None and len(raw_target) >= self.minimum_size:
                            cached_gz = await self._compress_gz(raw_target)
                            if cached_gz is not None:
                                if use_wire:
                                    self.hot_cache.store_variant(entry, wire_gz=cached_gz)
                                else:
                                    self.hot_cache.store_variant(entry, gz=cached_gz)
                        if cached_gz is not None:
                            payload = cached_gz
                            enc_label = b"gzip"
                    out_headers = [
                        (b"content-type", entry.content_type),
                        (b"content-length", str(len(payload)).encode("ascii")),
                        (b"etag", etag_cached),
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"vary", vary_header),
                    ]
                    if entry.extra_headers:
                        out_headers.extend(entry.extra_headers)
                    if use_wire:
                        out_headers.append((WIRE_HEADER_BYTES, WIRE_VERSION_BYTES))
                    if entry.door:
                        out_headers.append((DOOR_HEADER.lower().encode("ascii"), entry.door.encode("ascii")))
                    if enc_label is not None:
                        out_headers.append((b"content-encoding", enc_label))
                    await send({"type": "http.response.start", "status": 200, "headers": out_headers})
                    await send({"type": "http.response.body", "body": payload, "more_body": False})
                    return
                if if_none_match and not wants_wire:
                    ehit = self.hot_cache.get_etag(cache_key)
                    if ehit is not None and _etag_matches(if_none_match, ehit[0]):
                        self._mark_cached_read(scope, cache_who)
                        etag_cached, door_cached = ehit
                        headers_304 = [
                            (b"etag", etag_cached),
                            (b"cache-control", b"no-store"),
                            (b"x-content-type-options", b"nosniff"),
                            (b"vary", vary_header),
                        ]
                        if door_cached:
                            headers_304.append((DOOR_HEADER.lower().encode("ascii"), door_cached.encode("ascii")))
                        await send({"type": "http.response.start", "status": 304, "headers": headers_304})
                        await send({"type": "http.response.body", "body": b"", "more_body": False})
                        return

        if not wants_compress and not is_read:
            await self.app(scope, receive, send)
            return

        started = False
        passthrough = False
        start_message: dict[str, Any] = {}
        resp_ct = b""
        resp_status = 200
        existing_etag: Optional[bytes] = None
        is_etag_eligible = False
        chunks: list[bytes] = []

        async def _send(message: dict[str, Any]) -> None:
            nonlocal started, passthrough, start_message, resp_ct, resp_status, existing_etag, is_etag_eligible
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                started = True
                resp_status = int(message.get("status", 200))
                headers = list(message.get("headers") or ())
                ct = b""
                has_ce = False
                existing_etag = None
                for k, v in headers:
                    kl = k.lower()
                    if kl == b"content-type":
                        ct = v.lower()
                    elif kl == b"content-encoding":
                        has_ce = True
                    elif kl == b"etag":
                        existing_etag = v
                resp_ct = ct
                if (
                    has_ce
                    or resp_status < 200
                    or resp_status in (204, 304)
                    or any(ct.startswith(p) for p in self._SKIP_PREFIXES)
                ):
                    passthrough = True
                    await send(message)
                    return
                is_etag_eligible = is_read and resp_status == 200 and any(
                    ct.startswith(p) for p in self._ETAG_PREFIXES
                )
                if not wants_compress and not is_etag_eligible:
                    passthrough = True
                    await send(message)
                    return
                start_message = {"type": "http.response.start", "status": resp_status, "headers": headers}
                return

            if msg_type == "http.response.body":
                if passthrough or not started:
                    await send(message)
                    return
                body = message.get("body") or b""
                more = bool(message.get("more_body", False))
                if body:
                    chunks.append(body)
                if more:
                    return
                raw = b"".join(chunks) if len(chunks) > 1 else (chunks[0] if chunks else b"")
                chunks.clear()
                headers = list(start_message.get("headers") or ())
                std_etag: Optional[bytes] = existing_etag
                if is_etag_eligible and std_etag is None:
                    std_etag = _weak_etag(raw)

                use_wire = False
                wire_bytes: Optional[bytes] = None
                wire_etag: Optional[bytes] = None
                if wants_wire and resp_status == 200 and resp_ct.startswith(b"application/json"):
                    wire_bytes = encode_wire_bytes(raw)
                    if wire_bytes is not None:
                        use_wire = True
                        wire_etag = _wire_etag(wire_bytes)

                target_raw = wire_bytes if use_wire and wire_bytes is not None else raw
                etag_val = wire_etag if use_wire and wire_etag is not None else std_etag

                is_cacheable = (
                    cache_key is not None
                    and resp_status == 200
                    and resp_ct.startswith(b"application/json")
                    and self.hot_cache is not None
                )
                compressed: Optional[bytes] = None
                enc_label: Optional[bytes] = None
                if wants_br:
                    compressed = await self._compress_br(target_raw, cached=is_cacheable)
                    if compressed is not None:
                        enc_label = b"br"
                elif wants_gzip:
                    compressed = await self._compress_gz(target_raw)
                    if compressed is not None:
                        enc_label = b"gzip"

                if is_cacheable and self.hot_cache is not None and cache_key is not None:
                    extra_hdrs = tuple(
                        (k, v) for k, v in headers if k.lower() == b"server-timing"
                    )
                    entry = self.hot_cache.put(
                        cache_key,
                        raw=raw,
                        gz=compressed if (not use_wire and enc_label == b"gzip") else None,
                        br=compressed if (not use_wire and enc_label == b"br") else None,
                        etag=std_etag or _weak_etag(raw),
                        content_type=resp_ct,
                        door=cache_door or "",
                        ttl=cache_ttl,
                        extra_headers=extra_hdrs,
                    )
                    if entry is not None and wants_wire:
                        self.hot_cache.store_variant(
                            entry,
                            wire_computed=True,
                            wire_raw=wire_bytes,
                            wire_etag=wire_etag,
                            wire_gz=compressed if (use_wire and enc_label == b"gzip") else None,
                            wire_br=compressed if (use_wire and enc_label == b"br") else None,
                        )

                if etag_val is not None:
                    if existing_etag is None:
                        headers.append((b"etag", etag_val))
                    elif use_wire:
                        headers = [(k, v) for k, v in headers if k.lower() != b"etag"]
                        headers.append((b"etag", etag_val))
                if use_wire:
                    headers.append((WIRE_HEADER_BYTES, WIRE_VERSION_BYTES))

                if etag_val is not None and _etag_matches(if_none_match, etag_val):
                    headers_304 = _ensure_vary([
                        (k, v) for k, v in headers
                        if k.lower() not in (
                            b"content-length", b"content-encoding", b"content-type", b"server-timing"
                        )
                    ], required=vary_tokens)
                    await send({"type": "http.response.start", "status": 304, "headers": headers_304})
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return
                if enc_label is not None and compressed is not None:
                    new_headers = [
                        (k, v) for k, v in headers if k.lower() != b"content-length"
                    ]
                    new_headers.append((b"content-encoding", enc_label))
                    new_headers.append((b"content-length", str(len(compressed)).encode("ascii")))
                    new_headers = _ensure_vary(new_headers, required=vary_tokens)
                    await send({**start_message, "headers": new_headers})
                    await send({"type": "http.response.body", "body": b"" if method == "HEAD" else compressed, "more_body": False})
                    return
                if use_wire:
                    headers = [(k, v) for k, v in headers if k.lower() != b"content-length"]
                    headers.append((b"content-length", str(len(target_raw)).encode("ascii")))
                out_headers = _ensure_vary(headers, required=vary_tokens) if (is_etag_eligible or wants_wire) else headers
                await send({**start_message, "headers": out_headers})
                await send({"type": "http.response.body", "body": b"" if method == "HEAD" else target_raw, "more_body": False})
                return

            await send(message)

        await self.app(scope, receive, _send)


def _route_threads() -> None:
    """At least ``ROUTE_THREADS`` threads for the synchronous routes (on the event loop)."""
    from anyio import to_thread
    limiter = to_thread.current_default_thread_limiter()
    if limiter.total_tokens < ROUTE_THREADS:
        limiter.total_tokens = ROUTE_THREADS


_home_group_pages = home_group_pages   # (the name the tests and the route use)


# Shared bounded pools: no OS thread made and torn down per request in ``home_bundle`` and
# ``_briefing_pages``; separate pools, so a bundle part that reads briefing pages never waits
# on its own pool.
_BUNDLE_POOL = ThreadPoolExecutor(max_workers=28, thread_name_prefix="plx-bundle")
_BRIEFING_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="plx-briefing")


def _briefing_pages(backend: Any, who: Reader, types: list[str], limit: int,
                    since_visit: bool, must_one: bool = False) -> list[Any]:
    """The first page of each of several event types, read at once; one that could not be
    read is left out (its group opens on its own). ``must_one``: every one failing is that
    failure."""
    got: dict[str, Any] = {}

    def one(kind: str) -> None:
        try:
            got[kind] = backend.briefing_items(who, kind, offset=0, limit=limit,
                                               since_visit=since_visit)
        except (UserFacing, TimeoutError) as error:
            got[kind] = error

    futures = [_BRIEFING_POOL.submit(contextvars.copy_context().run, one, kind)
               for kind in types]
    for future in futures:
        future.result()
    pages = [got[t] for t in types if isinstance(got.get(t), m.BriefingItems)]
    if not pages and must_one:
        raise next(e for e in (got[t] for t in types) if isinstance(e, Exception))
    return pages


# Modules Home's reads import lazily inside their routes; importing them at start keeps
# that cost off the first reader's request.
def _warm_import(name: str) -> None:
    """One optional first-use import (a failure only logged). Every call passes the module
    as a literal, so tools/import_graph.py links each one: a loop over a tuple of names made
    operator_api.app a computed import and ran its ~240 importing tests on every change."""
    try:
        importlib.import_module(name)
    except Exception as error:  # noqa: BLE001 - optional cold-start warmup
        log.debug("first-use import %s skipped: %s", name, type(error).__name__)


def _warm_first_use(backend: Any) -> None:
    """Pay first-use costs at start (a background thread; each step optional, a failure
    only logged): lazy imports, the code version, the Ask catalog, a backend's own warm-up."""
    _warm_import("operator_api.home_needs")
    _warm_import("operator_api.needs_you")
    _warm_import("operator_api.briefs")
    _warm_import("operator_api.insights")
    _warm_import("operator_api.late_po_rows")
    _warm_import("operator_api.recurring_api")
    _warm_import("operator_api.autopilot_api")
    _warm_import("operator_api.page_store")
    _warm_import("operating.briefing")
    _warm_import("operating.assist_job")
    _warm_import("operating.recurring_instructions")
    _warm_import("operating.inbox_triage")
    _warm_import("operating.proactive_commitments")
    _warm_import("operating.gap_list")
    _warm_import("operating.po_status")
    _warm_import("operating.alert_kinds")
    try:
        from .page_store import code_version
        code_version()
    except Exception as error:  # noqa: BLE001 - optional cold-start warmup
        log.debug("code version warmup skipped: %s", type(error).__name__)
    if _brotli is not None:
        try:
            _brotli.compress(b'{"warm":true}', quality=4)
        except Exception as error:  # noqa: BLE001 - optional cold-start warmup
            log.debug("Brotli warmup skipped: %s", type(error).__name__)
    try:
        # one JSON document with repeated keys, large enough to be compacted
        sample = {"items": [{"item_id": n, "display_name": "Example"} for n in range(20)]}
        encode_wire_bytes(json.dumps(sample).encode("utf-8"))
    except Exception as error:  # noqa: BLE001 - optional cold-start warmup
        log.debug("wire warmup skipped: %s", type(error).__name__)
    try:
        from . import ask_optionality
        ask_optionality.warm()
    except Exception as error:  # noqa: BLE001 - optional cold-start warmup
        log.debug("Ask catalog warmup skipped: %s", type(error).__name__)
    for hook in ("warm_startup", "warm_cold_paths"):
        fn = getattr(backend, hook, None)
        if callable(fn):
            try:
                fn()
            except Exception as error:  # noqa: BLE001 - optional cold-start warmup
                log.debug("backend %s skipped: %s", hook, type(error).__name__)


def create_app(backend: Any, auth: Any, *, allowed_origins: frozenset[str] = frozenset(),
               auth_config: Optional[dict[str, Any]] = None,
               secure_cookie: bool = True,
               response_cache: Optional[bool] = None) -> FastAPI:
    """``auth_config``: the public sign-in configuration (``AuthConfig`` fields beyond the
    authenticator's own mode and dev-login switch)."""
    center = EventCenter(backend)
    state_dir = getattr(backend, "state_dir", None)
    use_hot_cache = (state_dir is not None) if response_cache is None else bool(response_cache)
    hot_cache = _HotReadCache() if use_hot_cache else None
    warmer_box: list[Optional[_HotCacheWarmer]] = [None]

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        identity.start_warming()   # people's names opened ahead of reads (off: nothing)
        # First-use costs paid once, off the event loop and off any reader's request: the
        # code version (hashes the source tree), the Ask catalog's registries, and the
        # modules Home's reads import on first use.
        threading.Thread(target=_warm_first_use, args=(backend,), daemon=True,
                         name="plx-first-use-warm").start()
        if state_dir is not None:
            def _warm_startup_metadata() -> None:
                if callable(getattr(backend, "records_views", None)):
                    try:
                        backend.records_views(None)
                    except Exception:  # noqa: BLE001 - optional cold-start warmup
                        pass
                if callable(getattr(backend, "sharepoint_folders", None)):
                    try:
                        backend.sharepoint_folders(None, limit=200)
                    except Exception:  # noqa: BLE001 - optional cold-start warmup
                        pass
                if callable(getattr(backend, "_capture_alarm", None)) and callable(getattr(backend, "clock", None)):
                    try:
                        backend._capture_alarm(backend.clock())
                    except Exception:  # noqa: BLE001 - optional cold-start warmup
                        pass
                pg_dsn = getattr(backend, "pg_dsn", None)
                if pg_dsn:
                    try:
                        from operating import po_status
                        from operating.pg import sqlite_compat
                        conn = sqlite_compat.PgCompatConnection(pg_dsn)
                        try:
                            po_status.DateDefaults.of_store(conn)
                        finally:
                            conn.close()
                    except Exception:  # noqa: BLE001 - optional cold-start warmup
                        pass
            threading.Thread(target=_warm_startup_metadata, daemon=True,
                             name="plx-startup-warm").start()
        warmer = warmer_box[0]
        if warmer is not None and state_dir is not None:
            warmer.start(asyncio.get_running_loop())
        trim_stop = threading.Event()
        if state_dir is not None:
            def _trim_loop() -> None:
                from .serving import periodic_trim
                from .warm_process import own_memory_mb
                while not trim_stop.wait(60.0):
                    periodic_trim(own_memory_mb)
            threading.Thread(target=_trim_loop, daemon=True, name="plx-mem-trim").start()
        try:
            yield
        finally:
            trim_stop.set()
            if warmer is not None:
                warmer.stop()
            center.shutdown()

    app = FastAPI(title="PLX Workbench app API", version=m.API_VERSION,
                  description="Workbench API for the web app. Every route but "
                              "auth/config, auth/dev-login, auth/service-login and health "
                              "needs a signed-in "
                              "reader. Errors are {error:{code,message}}. Generated from "
                              "operator_api/models.py by `python3 -m operator_api openapi "
                              "--write`; never edit openapi.json by hand.",
                  docs_url=None, redoc_url=None, openapi_url=None,
                  default_response_class=JSONResponse, lifespan=lifespan)
    app.state.backend, app.state.auth = backend, auth
    app.state.event_center = center
    app.state.hot_cache = hot_cache
    from .graph_notify import GRAPH_NOTIFY_BODY_MAX, GRAPH_NOTIFY_PATH, register_graph_notify_route
    app.add_middleware(BodyLimit, limit=BODY_MAX,
                       limits={"/api/ask": ASK_JSON_MAX, "/api/ask-docs": ASK_JSON_MAX,
                               "/api/ask-docs/": ASK_JSON_MAX,   # a document with its pictures
                               GRAPH_NOTIFY_PATH: GRAPH_NOTIFY_BODY_MAX},
                       streamed=STREAMED)
    app.add_middleware(_StreamingSafeGZipMiddleware, minimum_size=256, compresslevel=6,
                       hot_cache=hot_cache, auth=auth, backend=backend,
                       warmer=lambda: warmer_box[0])
    register_graph_notify_route(app, backend)
    # a read whose connection closes cancels its work (``request_cancel``)
    from .request_cancel import CancelOnDisconnect
    app.add_middleware(CancelOnDisconnect)
    # Operator freshness targets (operating.ops_health): the page latency window this
    # process measures, and the checks over the served state dir (none for a fixture).
    from operating.ops_health import CachedHealth, LatencyWindow
    pages = LatencyWindow()
    ops = CachedHealth(state_dir, pages) if state_dir else None
    # every request's milliseconds and each Ask's first words, for the 7-day speed alarms
    from operating import api_speed
    api_speed.register(state_dir)
    # the library's thumbnails, kept across restarts under the state dir (``thumbs``)
    from . import thumbs as _thumbs
    _thumbs.register(state_dir)
    # Each person's own writing style for the drafts written as them and their humanize
    # rewrite (``operating.person_style``: learned from the mail they sent; none for a
    # fixture without a state dir, or PLX_PERSON_STYLE=off)
    if state_dir:
        from operating import person_style
        person_style.register(state_dir)
        from operating import measure_candidates as _mc
        _mc.register(state_dir)
    app.state.page_latency = pages
    feedback_store = getattr(backend, "feedback_store", None) \
        or fb.FeedbackStore.for_backend(backend)
    if getattr(backend, "feedback_store", None) is None:
        backend.feedback_store = feedback_store
    app.state.feedback = feedback_store
    from operating import measure_candidates as _mc_mod
    candidate_store = getattr(backend, "candidate_store", None) \
        or _mc_mod.CandidateStore.for_backend(backend)
    app.state.measure_candidates = candidate_store
    # The work log (``operator_api.work_log``): every path below appends what it did.
    work = getattr(backend, "work_log", None) or wl.WorkLog.for_backend(backend)
    app.state.work_log = work
    # Content-free per-person adoption log (``operator_api.adoption``): counts, kinds & times only.
    from . import adoption as _adoption_mod
    adoption = getattr(backend, "adoption_log", None) or _adoption_mod.AdoptionLog.for_backend(backend)
    app.state.adoption_log = adoption
    # the runs under way are marked on disk, so a run a restart cut off is said, not lost, and
    # a run another API process runs (a deploy's switch) is followed here from its journal
    def _remote_run_ended(run: ar.RemoteRun) -> None:
        if hot_cache is not None:   # no longer "running" in this process's list and thread
            hot_cache.invalidate_path("/api/ask/chats")
            hot_cache.invalidate_path(f"/api/work-log/threads/ask:{run.conversation_id}")

    ask_runs = ar.AskRunRegistry(
        marks=ar.RunMarks(ar.Path(state_dir) / "ask-runs") if state_dir else None, frame=sse,
        on_remote_end=_remote_run_ended)
    app.state.ask_runs = ask_runs
    if getattr(backend, "work_log", None) is None:
        backend.work_log = work     # the Ask drafts' cards read the reader's kept Asks
    mailbox = getattr(backend, "_mailbox", None) or (lambda who: who.email)
    notes = wl.Notes(work, mailbox, getattr(backend, "mail_conversation", None))
    # Each person's memory (``operator_api.memory``, over the backend's Postgres; none
    # without one): told what every path did, read by the Ask.
    if getattr(backend, "memory", None) is None:
        try:
            backend.memory = mem.Memory.for_backend(backend)
        except Exception as error:  # noqa: BLE001 - no memory: the app runs without it
            logging.getLogger("operator_api.memory").warning(
                "memory off: %s", type(error).__name__)
            backend.memory = None
    notes.memory = backend.memory
    if backend.memory is not None and getattr(backend.memory, "stated", False) is None:
        # what a person states about their drafts ("sign off with Thanks, Ana") is a rule
        # the drafter applies over anything learned (``operating.learning.stated_rules``)
        from operating import learning as _learning
        rules_dir = _learning.ledger_dir(state_dir)

        def _stated(who: Any, item: int, text: Optional[str]) -> Any:
            return _learning.set_stated(rules_dir, _learning.person_id(who.key), item, text)
        backend.memory.stated = _stated if rules_dir is not None else None

        def _unlearn(who: Any, subject: str) -> Any:
            return _learning.unlearn(rules_dir, _learning.person_id(who.key), subject)
        backend.memory.unlearn = _unlearn if rules_dir is not None else None

    # "View as <person>" (UI-07): who the owner may view as and the audit of every view.
    viewing = getattr(backend, "view_as", None) or va.ViewAs(audit=va.Audit(state_dir))

    def is_owner(who: Reader) -> bool:
        decide = getattr(backend, "_is_owner", None)
        try:
            return bool(decide(who)) if callable(decide) else fb.owner_open(who.session)
        except Exception:  # noqa: BLE001 - an undecidable reader is not the owner
            return False

    def views_as(who: Reader) -> bool:
        """Who may view as someone: the owner-open reader who also reads every mailbox
        (``SessionIdentity.full_mail``, ``EmployeeEntitlement.full_mail``: the owner, or a
        full reader ``PLX_FULL_MAIL_READERS`` names). A view
        shows that person's own mail, so a reader whose mail is scoped may not view."""
        return is_owner(who) and getattr(getattr(who, "session", None), "full_mail",
                                         False) is True

    def ops_reader(who: Reader) -> bool:
        """Who reads the reliability alarms (2026-11-11, the
        Team view's rule): the owner-open reader and the readers ``PLX_TEAM_VIEW_READERS``
        names (object ids or addresses), decided from the signed-in session only."""
        decide = getattr(backend, "_is_owner", None)
        try:
            if callable(decide) and decide(who):
                return True
        except Exception:  # noqa: BLE001 - an undecidable reader is not the owner
            return False
        named = {v.strip().lower() for v in (os.environ.get(OPS_READERS_ENV) or "").split(",")
                 if v.strip()}
        if not named:
            return False
        session = who.session
        held = {str(v).lower() for v in getattr(session, "identities", ()) or ()}
        employee = getattr(session, "employee", None)
        if getattr(employee, "object_id", None):
            held.add(str(employee.object_id).lower())
        return bool(held & named)

    if hot_cache is not None:
        warmer_box[0] = _HotCacheWarmer(app, backend, hot_cache, ops_reader)
    app.state.hot_warmer = warmer_box[0]

    # ---- errors ---------------------------------------------------------------------

    @app.exception_handler(AuthRequired)
    async def _auth(request: Request, error: AuthRequired) -> JSONResponse:
        response = problem(error.code, error.status)
        if error.status == 503:
            # the access check could not be made now (``SessionRightsUnresolved``): not a
            # refused session, so nothing kept is forgotten; the same request may be sent again
            response.headers["Retry-After"] = "2"
        elif (request.headers.get("authorization") or request.cookies.get(SESSION_COOKIE)) \
                and error.code not in ("canary_route_refused", "ops_walk_outside_refused",
                                       "ops_walk_route_unclassified"):
            # credentials were sent and refused (expired, revoked, no access): the desktop app
            # forgets what it kept. A request with none (Microsoft mode's first read, before
            # the token is attached) says nothing about the person. A route-scoped refusal on
            # a read-only service session does not invalidate the session itself.
            response.headers[SESSION_HEADER] = SESSION_REFUSED
        if error.status == 401 and auth.mode == "entra":
            response.headers["WWW-Authenticate"] = 'Bearer realm="plx-workbench"'
        return response

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, error: RequestValidationError) -> JSONResponse:
        return problem("invalid_request", 422)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, error: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "invalid_request"}.get(error.status_code,
                                                               "invalid_request")
        return problem(code, error.status_code)

    @app.exception_handler(UserFacing)
    async def _plain(request: Request, error: UserFacing) -> JSONResponse:
        return JSONResponse({"error": {"code": error.code, "message": error.message}},
                            status_code=error.status, headers={"Cache-Control": "no-store"})

    from operating.made_store import Unopened

    @app.exception_handler(Unopened)
    async def _not_opened(request: Request, error: Unopened) -> JSONResponse:
        # made content the record door did not open for this reader: said, never empty
        return JSONResponse({"error": {"code": "not_opened", "message": (
            "This content is encrypted and could not be opened for you now "
            f"({error.why}).")}}, status_code=403, headers={"Cache-Control": "no-store"})

    @app.exception_handler(TimeoutError)
    async def _busy(request: Request, error: TimeoutError) -> JSONResponse:
        return JSONResponse({"error": {"code": BUSY.code, "message": BUSY.message}},
                            status_code=BUSY.status, headers={"Cache-Control": "no-store"})

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, error: Exception) -> JSONResponse:
        return _known(error) or problem("internal", 500,
                                        incident=_incident(error, request.url.path))

    # ---- middleware -------------------------------------------------------------------

    @app.middleware("http")
    async def _guard_and_time(request: Request, call_next: Callable) -> Response:
        started = time.perf_counter()
        reveal = identity.begin_request()   # people's tokens revealed per request (off: None)
        from operating.record_door import context as record_door
        record_door.begin_request()   # the record door's reader for this request (off: None)
        _route_threads()
        origin = request.headers.get("origin")
        if origin is not None and request.method not in ("GET", "HEAD", "OPTIONS"):
            if not origin_allowed(origin, request.headers, allowed_origins):
                return problem("origin_refused", 403)
        try:
            response = await call_next(request)
        except Exception as error:  # noqa: BLE001 - never a stack trace to a person
            from operating import call_limits
            if call_limits.cancelled() and isinstance(error, RuntimeError) \
                    and str(error) == "No response returned.":
                response = Response(status_code=499)
            else:
                response = _known(error) or problem("internal", 500,
                                                    incident=_incident(error, request.url.path))
        from operating import call_limits as _cl
        if _cl.cancelled() and response.status_code in (503, 504):
            # Client closed the connection mid-read (CancelOnDisconnect); record 499 rather
            # than polluting server 503/504 metrics with aborted browser navigations.
            response = Response(status_code=499)
        wrote = getattr(request.state, "plx_wrote", None)
        if wrote is not None:
            backend.reader_wrote(*wrote)
            if hot_cache is not None:
                req_path = request.url.path
                if wrote[1] is None:
                    hot_cache.invalidate_reader(wrote[0].key)
                else:
                    hot_cache.invalidate_reader_paths(wrote[0].key, _hot_paths_for_screens(wrote[1]))
                if req_path == "/api/artifacts/sharepoint-upload":
                    hot_cache.invalidate_path("/api/sharepoint/folders")
                elif req_path == "/api/insights" or req_path.startswith("/api/insights/"):
                    hot_cache.invalidate_reader_paths(wrote[0].key, ("/api/insights", "/api/insights/"))
                elif req_path in ("/api/purchase-orders/close", "/api/purchase-orders/reopen"):
                    for p in ("/api/purchase-orders/closure", "/api/late", "/api/sidebar",
                              "/api/home", "/api/home/needs", "/api/home/bundle", "/api/po/"):
                        hot_cache.invalidate_path(p)
            if response.status_code < 400:
                center.publish_mine(wrote[0].key)
            again = getattr(backend, "reread_after_write", None)
            if again is not None and wrote[1] is not None and response.status_code < 400:
                again(*wrote)   # the screens it changed, read for the next visit
                warmer = warmer_box[0]
                if warmer is not None:
                    re_paths = tuple((p, "") for p in _hot_paths_for_screens(wrote[1]) if not p.endswith("/"))
                    if re_paths:
                        warmer.warm_reader(wrote[0], force=True, endpoints=re_paths)
        elif hot_cache is not None and request.method not in ("GET", "HEAD", "OPTIONS") \
                and response.status_code < 400:
            if request.url.path == "/api/ask":
                hot_cache.invalidate_path("/api/ask/chats")
                hot_cache.invalidate_path("/api/work-log")
                hot_cache.invalidate_path("/api/home")
                hot_cache.invalidate_path("/api/home/bundle")
            elif request.url.path in ("/api/purchase-orders/close", "/api/purchase-orders/reopen"):
                for p in ("/api/purchase-orders/closure", "/api/late", "/api/sidebar",
                          "/api/home", "/api/home/needs", "/api/home/bundle", "/api/po/"):
                    hot_cache.invalidate_path(p)
            elif request.url.path in ("/api/auth/dev-login", "/api/auth/service-login",
                                      "/api/auth/logout", "/graph/notify"):
                pass   # login/webhook are not global data writes; logout invalidates only the logging-out reader
            elif not _is_read_post(request.url.path):
                if request.url.path == "/api/artifacts/sharepoint-upload":
                    hot_cache.invalidate_path("/api/sharepoint/folders")
                else:
                    hot_cache.invalidate_all()
        route = request.scope.get("route")
        ms = round((time.perf_counter() - started) * 1000, 1)
        path = getattr(route, "path", "unmatched")
        is_internal_warm = _WARM_SCOPE_KEY in request.scope
        identity.end_request(reveal)   # warm reveals recorded off the request's path
        if not is_internal_warm and BATCH_SUB_SCOPE_KEY not in request.scope:
            line = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "method": request.method, "route": path, "status": response.status_code,
                    "ms": ms}
            service = getattr(request.state, "plx_service", None)
            if service is not None:   # a service session's request (``service_login``)
                line["service"] = service
            src = getattr(request.state, "plx_src", None)
            if src is not None:   # where a served page came from (``served.SRC``)
                line["src"] = src
            if reveal is not None and reveal.calls:   # what revealing identities cost this request
                line["vault"] = {"calls": reveal.calls, "tokens": reveal.tokens,
                                 "ms": round(reveal.ms, 2)}
            latency_log.info(json.dumps(line))
            api_speed.route(path, ms)
            if request.method == "GET" and path.startswith("/api/") and path not in (
                    "/api/health", "/api/ready", "/api/ask",
                    "/api/ask/runs/{conversation_id}/stream") and response.status_code < 500:
                pages.add(ms)
        # Time the batch once, but attribute each actual page to its own authenticated
        # route. The batch envelope, speculative reads, and internal warmers are not opens.
        if not is_internal_warm and path != "/api/batch" and not (
                request.method == "GET" and request.headers.get("x-plx-ahead") == "1"):
            adopt_who = getattr(request.state, "plx_adoption_who", None)
            if adopt_who is not None and response.status_code < 400:
                # Cache hits bypass routing. Recover only classified templates,
                # never pass concrete IDs or query strings to the adoption log.
                if route is None:
                    path = next((r.path for r in adoption_reads
                                 if r.path_regex.fullmatch(request.scope["path"])), "unmatched")
                classified = _adoption_mod.classify_route(request.method, path)
                if classified is not None:
                    try:
                        # written on the log's own thread: never on the event loop, never
                        # in the page's response time
                        adoption.record_later(
                            adopt_who.key,
                            classified[0],
                            classified[1],
                            reader_name=(getattr(adopt_who, "display_name", "")
                                         or getattr(adopt_who, "name", "") or ""),
                            reader_email=getattr(adopt_who, "email", None),
                            actor=adopt_who,
                        )
                    except Exception:  # noqa: BLE001 - adoption logging must never break a request
                        logging.getLogger("operator_api.adoption").debug(
                            "adoption record skipped", exc_info=True)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        door = getattr(request.state, "plx_door", None)
        if door is not None:   # the session's own door (``door_value``), for the desktop store
            response.headers[DOOR_HEADER] = door
        return response

    def reader(request: Request) -> Reader:
        warm_who = request.scope.get(_WARM_SCOPE_KEY)
        if warm_who is not None:
            who = warm_who
            doors = getattr(backend, "doors", None)
            access = doors.access_mark(who) if hasattr(doors, "access_mark") else None
            request.state.plx_door = door_value(who, access)
            if getattr(who.session, "view_as", False) or getattr(who.session, "canary", False):
                raise AuthRequired("sign_in_required")
            from operating.record_door import context as record_door
            record_door.note_session(who.session)
            return who
        who = auth.authenticate(request.headers, request.cookies)
        identity.note_reader(who.key)   # the vault's access record names who read
        if request.headers.get(va.HEADER) is None:   # a view-as read opens nothing sealed
            from operating.record_door import context as record_door
            record_door.note_session(who.session)
        # none on a view-as read: its answer is the viewed person's, never kept on the machine
        if request.headers.get(va.HEADER) is not None:
            request.state.plx_door = None
        else:
            doors = getattr(backend, "doors", None)
            access = doors.access_mark(who) if hasattr(doors, "access_mark") else None
            request.state.plx_door = door_value(who, access)
        service = getattr(who.session, "service", None)
        if service is not None:
            # every request of a service session is logged with its service (the request
            # log's line), the refused ones too
            request.state.plx_service = service
        _check_session_gate(
            auth,
            who,
            method=request.method,
            path=request.url.path,
            route_path=getattr(request.scope.get("route"), "path", None),
            has_view_as_header=(request.headers.get(va.HEADER) is not None),
        )
        asked = request.headers.get(va.HEADER)
        if asked is not None:
            # the owner viewing as someone (``operator_api.view_as``): read only, audited
            identity.note_reader(f"{who.key} viewing as {asked}")
            try:
                return viewing.reader_for(who, asked, method=request.method,
                                          route=request.url.path, is_owner=views_as,
                                          reader_type=Reader)
            except va.Refused as refused:
                raise UserFacing("view_as_refused", refused.message, refused.status) from None
        if request.method not in ("GET", "HEAD", "OPTIONS") and \
                not _is_read_post(request.url.path):
            # a write: the reader's kept screens are not current (before it runs and,
            # in the middleware, after it ran). An Ask under way is no write: its answer
            # counts once given (``WorkspaceBackend.ask``), so a long Ask never makes the asker's
            # other screens wait for a read
            wrote = getattr(backend, "reader_wrote", None)
            if wrote is not None:
                screens = _write_screens_for(request.url.path)
                wrote(who, screens)
                request.state.plx_wrote = (who, screens)
        if service is None and not getattr(who.session, "view_as", False) and \
                not getattr(who.session, "canary", False):
            request.state.plx_adoption_who = who
        return who

    # an interactive page's frame carries no Authorization header (``artifact_views``): the
    # app mints a view with its signed-in read, the frame's URL carries it; kept where every
    # API process of the deploy reads it (a warm switch moves readers mid-load)
    from .artifact_views import ArtifactViews
    artifact_views = ArtifactViews(state_dir)
    app.state.artifact_views = artifact_views

    # ---- auth -----------------------------------------------------------------------

    @app.get("/api/health", include_in_schema=False)
    def health() -> dict[str, Any]:
        """Public liveness ("status" stays "ok" while the process serves), the operator
        freshness targets (``ops``: each check's value, target and breach; ages and
        counts only, never a record) and, with an employee resolver, the employee policy's
        digest in force and why its file's latest edit was not applied, if it was not."""
        out: dict[str, Any] = {"status": "ok"}
        # the employee policy in force (its digest) and why a file edit was not applied
        # (reload_error), so an operator sees an edit take or not (SEC-005)
        # (AUDIT4-13: public health holds status, ages and counts; the refusal is a code,
        # its text only on /api/ops/status)
        policy_of = getattr(getattr(auth, "resolver", None), "policy_status", None)
        if callable(policy_of):
            try:
                out["employee_policy"] = public_policy_status(policy_of())
            except Exception as error:  # noqa: BLE001 - liveness never fails on a check
                log.warning("employee policy status failed: %s", type(error).__name__)
                out["employee_policy"] = None
        if ops is None:
            return out
        try:
            return {**out, "ops": ops.get()}
        except Exception as error:  # noqa: BLE001 - liveness never fails on a check
            log.warning("ops health failed: %s", type(error).__name__)
            return {**out, "ops": None}

    @app.get("/api/ready", include_in_schema=False)
    def ready(request: Request) -> Response:
        """Public readiness, for a deploy (``deploy/release/plx-release``, ARCH-T6): 200 once
        this API may be routed readers (``WorkspaceBackend.ready``: it serves and the
        known readers' first read-ahead is kept under this code version), else 503; the
        body is that and the code version only. Asked directly on loopback (not through
        Caddy), it also starts the warm-up now rather than after a first live request:
        no reader is routed to an API a deploy is still probing."""
        from .page_store import code_version
        client = request.client.host if request.client is not None else ""
        if client in LOOPBACK and "x-forwarded-for" not in request.headers:
            start = getattr(backend, "start_warm_now", None)
            if callable(start):
                try:
                    start()
                except Exception as error:  # noqa: BLE001 - the warm-up starts on its own
                    log.warning("warm-up start failed: %s", type(error).__name__)
        try:
            check = getattr(backend, "ready", None)
            is_ready = bool(check()) if callable(check) else True
        except Exception as error:  # noqa: BLE001 - unknown is not ready
            log.warning("readiness check failed: %s", type(error).__name__)
            is_ready = False
        return JSONResponse({"ready": is_ready, "code_version": code_version()},
                            status_code=200 if is_ready else 503,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/ops/status", include_in_schema=False,
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def ops_status(summary: bool = False, who: Reader = Depends(reader)) -> dict[str, Any]:
        """The reliability alarms' last pass (``operating.ops_alarms``): open incidents,
        recent recoveries, every check and ``running`` (the pass is under 15 minutes
        old). The owner and the Team readers only (403 for every other reader); unit names,
        ages and counts, never a record. ``configured: False`` without a served state dir.
        ``queue``: the host job queue's last snapshot (``operating.jobq.status``: depth,
        running and waiting jobs, refusals, dead letters; class and unit names and numbers
        only), ``fresh: False`` when its worker stopped writing it.

        ``summary=1`` (speed plan 9.3 A4, the shell's nav dot): the same pass's ``configured``,
        ``running``, ``checked_at`` and the ``open`` incidents (and their count), without the
        recovered list, the checks, the queue and the policy: the same source, the same
        readers, less to read and send."""
        if not ops_reader(who):
            raise UserFacing("forbidden", "Only the owner and the Team readers see the "
                             "reliability alarms.", 403)
        if summary:
            if not state_dir:
                return {"configured": False, "running": False, "open": [], "open_count": 0}
            from operating.ops_alarms import read_status
            full = read_status(state_dir)
            opened = full.get("open") or []
            return {"configured": full.get("configured", True),
                    "running": bool(full.get("running")), "checked_at": full.get("checked_at"),
                    "open": opened, "open_count": len(opened)}
        if not state_dir:
            return {"configured": False, "running": False, "open": [], "recovered": [],
                    "checks": [], "queue": {"configured": False, "fresh": False}}
        from operating.jobq.status import read_snapshot
        from operating.ops_alarms import read_status
        from pathlib import Path as _Path
        from operating.ops_alarms_spend import read as read_spend
        out = {**read_status(state_dir), "queue": read_snapshot(state_dir),
               "spend": read_spend(_Path(state_dir))}
        # the employee policy's refusal in full (public health shows only its code)
        policy_of = getattr(getattr(auth, "resolver", None), "policy_status", None)
        if callable(policy_of):
            try:
                out["employee_policy"] = policy_of()
            except Exception as error:  # noqa: BLE001 - the status page never fails on it
                log.warning("employee policy status failed: %s", type(error).__name__)
                out["employee_policy"] = None
        return out

    @app.get("/api/feeds", response_model=m.FeedStates, tags=["trust"],
             responses={401: {"model": m.ErrorResponse}})
    def feed_states(who: Reader = Depends(reader)) -> m.FeedStates:
        """Whether the background jobs behind Home's lists (reply drafts, autopilot entries,
        findings, late purchase orders and alerts) are running, from the reliability alarms'
        last pass: a stopped job is said, never shown as an empty list. The same for every
        signed-in reader; unit state only, never a record."""
        from . import feed_state
        return m.FeedStates(**feed_state.build(state_dir))

    @app.get("/api/trust", response_model=m.TrustPage, tags=["trust"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def trust_page(who: Reader = Depends(reader)) -> Response:
        """The Trust page: freshness per source system, answer scores per question set,
        alert precision per type, the autopilot's workflows with their countdown, what is
        live, gated and pending, and each system's write switch. The owner and the Team
        readers only (404 for every other reader); counts, times and switches only."""
        if not ops_reader(who):
            raise UserFacing("not_found", "Not found.", 404)
        from . import trust
        page = trust.build(backend, who)
        return JSONResponse(page.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.get("/api/view-as/people", response_model=m.ViewAsPeople, tags=["identity"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def view_as_people(who: Reader = Depends(reader)) -> m.ViewAsPeople:
        """Whom the owner may view as (active in the Portal, cleared by the people
        exclusion, never the owner): an opaque key and a name each. The owner only (403
        for every other reader). Viewing is read only and audited."""
        if not views_as(who):
            raise UserFacing("forbidden", "Only the owner can view as someone else.", 403)
        mine = set(getattr(who.session, "identities", ()) or ())
        return m.ViewAsPeople(available=viewing.available,
                              people=[m.ViewAsPerson(**p) for p in viewing.people(mine)])

    display_store: dict[str, Any] = {}

    @app.post("/api/work/display", tags=["assist"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def work_display(body: dict[str, Any], who: Reader = Depends(reader)) -> dict[str, Any]:
        """The words the Work focus view shows for the given items (title, why, choices),
        written once per item by a cheap model under fixed copy rules and kept until the
        item changes. The owner only (the preview page is the owner's); it rewords what the
        caller already sees and writes nothing to a business system."""
        if not views_as(who):
            raise UserFacing("forbidden", "Only the owner can open this page.", 403)
        from operating import assist_display
        items = [i for i in (body.get("items") or []) if isinstance(i, dict)][:40]
        if "store" not in display_store:
            from pathlib import Path as _Path
            root = _Path(getattr(backend, "state_dir", None) or "/tmp") / "assist-display"
            display_store["store"] = assist_display.Store(root / "display.sqlite")
        return {"items": assist_display.write(items, display_store["store"], assist_display.model_call())}

    @app.post("/api/view-as/{event}", response_model=m.ViewAsMarked, tags=["identity"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}})
    def view_as_mark(event: Literal["start", "stop"], body: m.ViewAsMark,
                     who: Reader = Depends(reader)) -> m.ViewAsMarked:
        """The owner starting or stopping a view as someone, written to the view-as audit
        (the reads in between are audited one by one). The owner only; nothing else
        changes."""
        try:
            viewing.mark(who, body.key, event, is_owner=views_as)
        except va.Refused as refused:
            raise UserFacing("view_as_refused", refused.message, refused.status) from None
        if event == "start":
            doors = getattr(backend, "doors", None)
            warm_fn = getattr(viewing, "warm_reader", None)
            if doors is not None and callable(getattr(doors, "decide", None)) and callable(warm_fn):
                try:
                    viewed = warm_fn(who, body.key, is_owner=views_as, reader_type=Reader)
                except Exception:  # noqa: BLE001 - best-effort door pre-warm only
                    viewed = None
                if viewed is not None:
                    threading.Thread(
                        target=doors.decide,
                        args=(viewed,),
                        name="view-as-door-warm",
                        daemon=True,
                    ).start()
        return m.ViewAsMarked(recorded=True, event=event)

    @app.get("/api/auth/config", response_model=m.AuthConfig, tags=["auth"])
    def auth_config_route() -> m.AuthConfig:
        """Public: how to sign in (identifiers only)."""
        base = {**(auth_config or {}), **auth.config()}
        base.setdefault("sign_in_available", True)
        return m.AuthConfig(**base)

    @app.post("/api/auth/dev-login", response_model=m.DevLoginResponse, tags=["auth"],
              responses={400: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}})
    def dev_login(response: Response,
                  body: m.DevLoginRequest = Body(default_factory=m.DevLoginRequest)
                  ) -> m.DevLoginResponse:
        """Dev and mock modes only: open a demo session (HttpOnly cookie)."""
        if not isinstance(auth, DevAuth):
            raise AuthRequired("dev_login_not_served", 404)
        token, who = auth.login(body.ticket)
        doors = getattr(backend, "doors", None)
        if doors is not None:
            doors.decide(who)   # before the cookie: the reader's first page never decides it
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict",
                            secure=secure_cookie, path="/api",
                            max_age=24 * 60 * 60)   # the server session is the authority (8 h idle, 24 h cap)
        me_val = backend.me(who)
        if warmer_box[0] is not None:
            warmer_box[0].warm_reader(who)
        return m.DevLoginResponse(ok=True, me=me_val)

    @app.post("/api/auth/service-login", response_model=m.DevLoginResponse, tags=["auth"],
              responses={400: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}})
    def service_login_route(response: Response,
                            body: m.DevLoginRequest = Body(default_factory=m.DevLoginRequest)
                            ) -> m.DevLoginResponse:
        """A service session's sign-in (``operator_api.service_login``; docs/ops-walk.md):
        a ticket the host minted for a service (the Ask canary, the page measure, an
        operator's walk) opens an HttpOnly session cookie, in every mode. A person's ticket
        is refused (403 ``service_ticket_required``) and not used up; a service switched off
        is refused (403 ``service_off``). Audited, never the ticket."""
        login = getattr(auth, "service_login", None)
        if login is None or login.login_auth is None:
            raise AuthRequired("service_login_not_served", 404)
        if not body.ticket:
            raise AuthRequired("dev_ticket_required", 400)
        try:
            service = login.check(body.ticket)
        except SessionIdentityRefused as refused:
            reason = getattr(refused, "reason", "") or "refused"
            sl.audit("service_login", service=None, ok=False, reason=reason)
            if reason in ("service_ticket_required", "service_off"):
                raise AuthRequired(reason, 403) from None
            raise AuthRequired("access_link_refused", 403) from None
        try:
            token, who = login.login_auth.login(body.ticket)
        except AuthRequired as refused:
            sl.audit("service_login", service=service, ok=False, reason=refused.code)
            raise
        sl.audit("service_login", service=service, ok=True,
                 session_ref=getattr(who.session, "session_ref", None))
        if isinstance(auth, DevAuth):
            mode_who = who
        else:   # served as the API's own mode, as every later request is (``EntraAuth``)
            mode_who = Reader(who.session, auth.mode, who.display_name, who.email)
        doors = getattr(backend, "doors", None)
        if doors is not None:
            doors.decide(mode_who)
        expires = getattr(who.session, "expires_at", None)
        left = 24 * 60 * 60 if expires is None else max(0, int(expires) - int(time.time()))
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict",
                            secure=secure_cookie, path="/api", max_age=min(left, 24 * 60 * 60))
        me_val = backend.me(mode_who)
        if warmer_box[0] is not None and not getattr(who.session, "canary", False):
            warmer_box[0].warm_reader(mode_who)
        return m.DevLoginResponse(ok=True, me=me_val)

    @app.post("/api/auth/logout", response_model=m.LogoutResponse, tags=["auth"])
    def logout(request: Request, response: Response,
               who: Reader = Depends(reader)) -> m.LogoutResponse:
        """Ends a dev session (Entra sign-out is the front end's MSAL logout)."""
        if isinstance(auth, DevAuth):
            auth.logout(request.cookies.get(SESSION_COOKIE))
            response.delete_cookie(SESSION_COOKIE, path="/api")
        elif getattr(auth, "service_auth", None) is not None \
                and getattr(who.session, "service", None) is not None:
            auth.service_auth.logout(request.cookies.get(SESSION_COOKIE))   # a service session
            response.delete_cookie(SESSION_COOKIE, path="/api")
        if hot_cache is not None:
            hot_cache.invalidate_reader(who.key)
        if warmer_box[0] is not None:
            warmer_box[0].forget(who.key)
        forget = getattr(backend, "forget_reader", None)
        if forget is not None:
            forget(who)   # signed out: no longer read ahead for
        return m.LogoutResponse(ok=True)

    @app.get("/api/me", response_model=m.Me, tags=["identity"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def me(who: Reader = Depends(reader)) -> m.Me:
        roles = getattr(backend, "my_roles", None)
        out = backend.me(who).model_copy(update={"feedback_admin": fb.is_admin(who),
                                                 "roles": roles(who) if roles else [],
                                                 "ops_reader": ops_reader(who),
                                                 "team_leader": team_access.is_leader(backend, who),
                                                 "raci_editor": team_access.may_edit_raci(backend, who),
                                                 "owner": is_owner(who),
                                                 "can_view_as": viewing.available
                                                 and views_as(who)})
        if warmer_box[0] is not None:
            warmer_box[0].warm_reader(who)
        return out

    # ---- events -----------------------------------------------------------------------

    events_doc = {
        200: {"description": "Server-sent events: release, cycle, mine and door; heartbeats are SSE comments.",
              "content": {"text/event-stream": {"schema": {
                  "type": "string", "x-sse-events": {
                      name: {"$ref": f"#/components/schemas/{model.__name__}"}
                      for name, model in m.PAGE_EVENTS.items()}}}}},
        401: {"model": m.ErrorResponse}}

    @app.get("/api/events", tags=["events"], responses=events_doc, response_class=StreamingResponse)
    async def page_events(request: Request, who: Reader = Depends(reader)) -> StreamingResponse:
        """The session's own event stream: no content, only marks that say what to re-read."""
        q = center.subscribe(who.key)

        def _poll_session_and_door() -> tuple[bool, Optional[str]]:
            """Re-validate session/revocation and compute the current door mark off the event loop."""
            session = getattr(who, "session", None)
            exp = getattr(session, "expires_at", None)
            if isinstance(exp, (int, float)) and exp <= time.time():
                return False, None
            ref = getattr(session, "session_ref", None)
            revoked = getattr(backend, "revoked", None)
            if isinstance(ref, str) and callable(revoked):
                try:
                    if revoked(ref):
                        return False, None
                except Exception:  # noqa: BLE001 - fail closed on revocation check error
                    return False, None
            try:
                fresh = auth.authenticate(request.headers, request.cookies)
                _check_session_gate(
                    auth,
                    fresh,
                    method="GET",
                    path="/api/events",
                    route_path="/api/events",
                    has_view_as_header=(request.headers.get(va.HEADER) is not None),
                )
            except Exception:  # noqa: BLE001 - session expired, revoked, logged out, or kill-switched
                return False, None
            doors = getattr(backend, "doors", None)
            access = doors.access_mark(who) if doors is not None and hasattr(doors, "access_mark") else None
            return True, door_value(who, access)

        async def stream():
            from .page_store import code_version
            door = getattr(request.state, "plx_door", None)
            checked = beat = time.monotonic()
            try:
                if center.stopping:
                    return
                # the first call hashes the source tree: never on the event loop
                release_ver = await asyncio.to_thread(code_version)
                yield sse("release", {"release": release_ver})
                if door:
                    yield sse("door", {"door": door})
                while not center.stopping and not await request.is_disconnected():
                    poll_s = EVENTS_POLL_SECONDS
                    item = None
                    try:
                        item = await asyncio.wait_for(q.get(), timeout=poll_s)
                    except asyncio.TimeoutError:
                        pass
                    if center.is_stop(item) or center.stopping:
                        break
                    if item is not None:
                        yield sse(item[0], item[1])
                    now = time.monotonic()
                    if now - checked >= poll_s:
                        checked = now
                        still_valid, moved = await asyncio.to_thread(_poll_session_and_door)
                        if not still_valid:
                            break
                        if moved and moved != door:
                            door = moved
                            yield sse("door", {"door": moved})
                    if now - beat >= 20.0:
                        beat = now
                        yield KEEP_ALIVE
            finally:
                center.unsubscribe(q)

        sent = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        return StreamingResponse(stream(), media_type="text/event-stream", headers=sent)

    # ---- ask --------------------------------------------------------------------------

    ask_doc = {
        200: {"description": "Server-sent events. Each event's `event:` is its name and "
                             "`data:` one JSON object: understanding (UnderstandingEvent), "
                             "status (StatusEvent: a plain-words progress step), sources "
                             "(SourcesEvent), verdict (VerdictEvent: the answer's first "
                             "line once the answer gate accepts it), token "
                             "(TokenEvent), ask_person (AskPersonEvent: a question the "
                             "session asks you and waits on, again once it is answered), "
                             "answer (AnswerPayload, last), error (ErrorBody, last).",
              "content": {"text/event-stream": {"schema": {
                  "type": "string", "x-sse-events": {
                      name: {"$ref": f"#/components/schemas/{model.__name__}"}
                      for name, model in m.ASK_EVENTS.items()}}}}},
        401: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}}

    def _run_ask_events(who: Reader, body: m.AskRequest,
                        emit: Callable[[str, Any], None],
                        cancelled: Callable[[], bool], *, keep: bool = True) -> None:
        """Execute one Ask turn and emit masked SSE events through ``emit``, writing the
        finished answer (or failure) to the work log even if no HTTP stream is attached.
        ``keep`` False (a service session's ask): the answer is streamed only, nothing of it
        kept (work log, kept queries, threads)."""
        started, steps = time.perf_counter(), []
        failed: Optional[str] = None
        told: Optional[str] = None      # what a failure said to the person
        made: list[dict] = []           # the files kept so far (the last ``documents``)
        this_run = ar.current_run()
        # when it was asked: a chat's turns are reopened in this order (``work_log.resume``)
        asked_at = this_run.started_ts if this_run is not None else time.time()
        answered = False
        try:
            can_instruct = callable(getattr(backend, "instruct_ask", None))
            does = body.clarified is None and (
                body.instruction is not None
                or body.mode == "do"
                or (body.mode == "action" and can_instruct)
            ) and not getattr(who.session, "canary", False)
            events = (backend.instruct_ask(who, body) if does
                      else asks_or_hands_off(who, body))
            held: list[str] = []
            whole: Optional[str] = None
            sent_text: Optional[str] = None
            for event, payload in itertools.chain(events, [("", None)]):
                if cancelled() and not answered:
                    break
                if held and event != "token":
                    for word in re.findall(r"^\s+|\S+\s*", mask_served("".join(held))):
                        emit("token", m.TokenEvent(text=word))
                    held = []
                if whole is not None and event != "token":
                    full = mask_served(whole)
                    if full.rstrip() != (sent_text or "").rstrip():
                        sent_text = full
                        emit("token", m.TokenEvent(text=sent_text, whole=True))
                    whole = None
                if event == "token" and getattr(payload, "whole", False):
                    held, whole = [], payload.text
                    ended = re.match(r"(?s).*\s", whole)
                    part = mask_served(ended.group(0)) if ended is not None else ""
                    if part.strip() and not (sent_text or "").startswith(part):
                        sent_text = part
                        emit("token", m.TokenEvent(text=part, whole=True))
                    if ended is not None and ended.group(0) == whole:
                        whole = None
                    continue
                if event == "token":
                    held.append(payload.text)
                    continue
                if event not in m.ASK_EVENTS:
                    continue
                if event == "status":
                    steps.append({"step": payload.step, "message": payload.message,
                                  "elapsed_ms": payload.elapsed_ms})
                if event == "documents":
                    made = [d.model_dump(mode="json") for d in payload.documents]
                if event == "answer":
                    answered = True
                    stream_ms = int((time.perf_counter() - started) * 1000)
                    if getattr(payload, "latency_ms", None) in (None, 0) and stream_ms > 0:
                        try:
                            payload = payload.model_copy(update={"latency_ms": stream_ms})
                        except Exception:  # noqa: BLE001
                            pass
                    if not getattr(payload, "outcome", None):
                        try:
                            payload = payload.model_copy(update={"outcome": "answered"})
                        except Exception:  # noqa: BLE001
                            pass
                    from . import answer_cost
                    spent = answer_cost.take(payload.answer_id)
                if event == "answer" and keep:
                    door_fn = getattr(backend, "_ask_door_mark", None)
                    dmark = door_fn(who) if callable(door_fn) else None
                    # the query results it cites open as long as it is kept (``ask_queries``);
                    # one that could not be kept is left without a link, said why
                    from . import ask_queries
                    payload = ask_queries.present(ask_queries.finish(
                        payload, ask_queries.keep(backend, who, payload, dmark),
                        ops_reader(who)))
                    from . import ask_backs, ask_rerender, simple_ask
                    ask_backs.threads(backend, who, [payload])
                    asked_on = body.object_id or getattr(body.context, "object_id", None)
                    notes.ask(who, payload, about=[asked_on] if asked_on else (), review={
                        "steps": steps[:40],
                        "stream_ms": stream_ms,
                        "asked_at": asked_at,
                        **({"cost": spent} if spent else {})},
                        door_mark=dmark,
                        # the taint mark of the session that answered (``operating.taint``)
                        untrusted_by=simple_ask.untrusted_take(payload.answer_id),
                        # what its text was printed from, when that prints it again exactly
                        raw=ask_rerender.checked(ask_rerender.take(payload.answer_id), payload))
                    # the door's parts under that mark, so a reopen tells a widened door from
                    # a narrowed one (``ask_reopen_door``); off the answer's path
                    from .ask_reopen_door import remember
                    threading.Thread(target=remember, args=(backend, who, dmark),
                                     name="ask-door-parts", daemon=True).start()
                if event == "answer":
                    # as people see it: no statement text, no checker (``ask_plain``); what
                    # was kept above keeps both
                    from . import ask_plain
                    payload = ask_plain.for_person(payload)
                emit(event, payload)
            if cancelled() and not answered:
                emit("error", m.ErrorBody(
                    code="stopped", message="Stopped. Ask again whenever you're ready."))
        except UserFacing as error:
            if cancelled():
                emit("error", m.ErrorBody(
                    code="stopped", message="Stopped. Ask again whenever you're ready."))
            else:
                failed, told = error.code, error.message
                emit("error", m.ErrorBody(code=error.code, message=error.message))
        except TimeoutError:
            failed, told = BUSY.code, BUSY.message
            emit("error", m.ErrorBody(code=BUSY.code, message=BUSY.message))
        except (KeyError, LookupError):
            failed, told = "not_found", MESSAGES["not_found"]
            emit("error", m.ErrorBody(code="not_found",
                                      message=MESSAGES["not_found"]))
        except Exception as error:  # noqa: BLE001 - plain words, never a trace
            if cancelled():
                emit("error", m.ErrorBody(
                    code="stopped", message="Stopped. Ask again whenever you're ready."))
            else:
                incident = _incident(error, "/api/ask")
                failed = f"internal:{incident}"
                told = MESSAGES["internal"].format(incident=incident)
                emit("error", m.ErrorBody(code="internal", message=told))
        finally:
            # every turn that ends without its answer is kept as it ended, so the chat
            # reopens with its question on any device (12-15: a chat stopped before its
            # first answer said "couldn't be opened"); a run that returned with neither
            # (the registry then ends it ``no_answer``) is a failure too
            stream_ms = int((time.perf_counter() - started) * 1000)
            if keep and not answered:
                if cancelled():
                    reason = (this_run.ended_reason if this_run is not None else None) \
                        or "stopped"
                    notes.ask_stopped(who, body, reason, steps=steps[:40],
                                      stream_ms=stream_ms, asked_at=asked_at,
                                      documents=made)
                else:
                    notes.ask_failed(who, body, failed or "no_answer", steps=steps[:40],
                                     stream_ms=stream_ms, message=told,
                                     asked_at=asked_at)

    @app.post("/api/ask", tags=["ask"], responses=ask_doc, response_class=StreamingResponse)
    def ask(body: m.AskRequest, request: Request,
            who: Reader = Depends(reader)) -> StreamingResponse:
        """Ask a question; the answer streams as server-sent events.

        User runs execute decoupled from the HTTP connection so a page reload or tab close
        never drops an in-flight answer; only an explicit Stop request cancels it."""
        if getattr(who.session, "canary", False):
            # Service sessions (canary / page measure) keep nothing (no work log, no chats
            # list, no run mark) but run as every Ask does, in the run registry: they end
            # said like any run (a restart, a stall), and a reader gone stops them.
            def canary_runner(run: ar.AskRun) -> None:
                _run_ask_events(who, body, run.emit, run.cancel.is_set, keep=False)

            # under a key of its own: the reader whose claims it carries never reattaches to it
            canary = ask_runs.start(f"service:{who.key}",
                                    body.conversation_id or secrets.token_hex(8),
                                    body.question, canary_runner, machine=True)

            def canary_stream() -> Iterator[str]:
                try:
                    yield from canary.subscribe(every=KEEP_ALIVE_SECONDS)
                finally:
                    canary.stop()   # its reader went away (or it ended): nothing to keep

            sent = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
            return StreamingResponse(stream_encoding(request.headers, canary_stream(), sent),
                                     media_type="text/event-stream", headers=sent)

        conversation_id = body.conversation_id or secrets.token_hex(8)
        # Shared-thread fork safety: if a recipient posts a follow-up under a colleague's
        # shared conversation_id (where they own no events yet), fork cleanly into a fresh
        # conversation_id so they never shadow or overwrite the shared thread.
        if body.conversation_id:
            cand_thread = f"ask:{body.conversation_id}"
            if wl.valid_thread(cand_thread) and not work.owns_ask_thread(who.key, cand_thread):
                from . import ask_share_routes
                rec_keys, rec_emails = ask_share_routes.recipient_identities(backend, who)
                if work.active_share_for(
                    cand_thread, rec_keys, recipient_emails=rec_emails, recipient_reader=who
                ) is not None:
                    conversation_id = secrets.token_hex(8)
        # the app's id of the ask is the run registry's (a stop sent before it), never the Ask's
        run_body = body.model_copy(update={"conversation_id": conversation_id,
                                           "client_run": None})

        raw_machine = request.headers.get(wl.MACHINE_ASK_HEADER)
        machine = (
            (raw_machine is not None and raw_machine.strip().lower() not in ("", "0", "false", "no"))
            or isinstance(getattr(who.session, "service", None), str)
        )

        def runner(run: ar.AskRun) -> None:
            token = wl.MACHINE_ASK.set(machine)   # this run's own thread: its Ask event is kept off the chats list
            try:
                _run_ask_events(
                    who,
                    run_body,
                    run.emit,
                    run.cancel.is_set,
                )
            finally:
                wl.MACHINE_ASK.reset(token)
                if hot_cache is not None and not machine:
                    hot_cache.invalidate_path("/api/ask/chats")

        run = ask_runs.start(who.key, conversation_id, body.question, runner, machine=machine,
                             client_run=body.client_run)
        sent = {
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "X-PLX-Conversation-Id": conversation_id,
            ar.RUN_ELAPSED_HEADER: str(run.elapsed_ms()),
        }
        return StreamingResponse(
            stream_encoding(request.headers, run.subscribe(every=KEEP_ALIVE_SECONDS), sent),
            media_type="text/event-stream",
            headers=sent,
        )

    @app.get("/api/ask/runs/{conversation_id}/stream", tags=["ask"],
             responses={**ask_doc, 404: {"model": m.ErrorResponse}},
             response_class=StreamingResponse)
    def ask_run_stream(request: Request,
                       conversation_id: str = PathParam(..., pattern=r"^[A-Za-z0-9_-]{1,80}$"),
                       who: Reader = Depends(reader)) -> Response:
        """Reattach to an in-flight (or just-finished) Ask run for one of your conversations."""
        run = ask_runs.get(who.key, conversation_id)
        if run is None:
            return problem("not_found", 404)
        sent = {
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "X-PLX-Conversation-Id": conversation_id,
            # the timer counts from the run's own start, not this reattach (12-15)
            ar.RUN_ELAPSED_HEADER: str(run.elapsed_ms()),
        }
        stream = run.subscribe(
            snapshot=True,
            every=KEEP_ALIVE_SECONDS,
            make_token_frame=lambda text, whole: sse("token", m.TokenEvent(text=text, whole=whole)),
        )
        return StreamingResponse(
            stream_encoding(request.headers, stream, sent),
            media_type="text/event-stream",
            headers=sent,
        )

    @app.post("/api/ask/runs/{conversation_id}/stop", response_model=m.AskRunStop, tags=["ask"],
              responses={401: {"model": m.ErrorResponse}})
    def ask_run_stop(conversation_id: str = PathParam(..., pattern=r"^[A-Za-z0-9_-]{1,80}$"),
                     client_run: Optional[str] = Query(None, pattern=r"^[A-Za-z0-9_-]{8,64}$"),
                     who: Reader = Depends(reader)) -> m.AskRunStop:
        """Explicitly stop an in-flight Ask run for one of your conversations. ``client_run``:
        the app's id of the ask it stops: one not under way yet stops as it starts."""
        stopped = ask_runs.stop(who.key, conversation_id, client_run)
        return m.AskRunStop(stopped=stopped, conversation_id=conversation_id)

    @app.post("/api/ask/runs/{conversation_id}/answer", response_model=m.AskPersonAnswered,
              tags=["ask"], responses={401: {"model": m.ErrorResponse},
                                       404: {"model": m.ErrorResponse},
                                       409: {"model": m.AskPersonAnswered}})
    def ask_run_answer(body: m.AskPersonReply,
                       conversation_id: str = PathParam(..., pattern=r"^[A-Za-z0-9_-]{1,80}$"),
                       who: Reader = Depends(reader)) -> Response:
        """Answer the question your running Ask asked you (``plx.ask_person``): an option's
        index or your own words. The run goes on from it in the same session. Only your own
        run of this conversation hears it (404 otherwise); 409 when the question is not
        waiting any more or the answer does not fit it (the outcome says which)."""
        run = ask_runs.get(who.key, conversation_id)
        if run is None:
            return problem("not_found", 404)
        outcome = run.answer_person(body.question_id, option=body.option, text=body.text)
        if outcome in ("unknown", "no_person"):
            return problem("not_found", 404)
        got = m.AskPersonAnswered(question_id=body.question_id, outcome=outcome)
        if outcome != "answered":
            return JSONResponse(got.model_dump(), status_code=409)
        return JSONResponse(got.model_dump())

    def ask_files() -> Any:
        """The store of streamed uploads: the backend's own (the Ask reads from it), else one
        under the served state dir."""
        own = getattr(backend, "ask_uploads", None)
        if callable(own):
            return own()
        if getattr(app.state, "ask_files", None) is None:
            from operating import ask_uploads
            app.state.ask_files = ask_uploads.Uploads.for_state_dir(
                getattr(backend, "state_dir", None))
        return app.state.ask_files

    @app.post("/api/ask/files", tags=["ask"], response_model=m.AskUpload,
              responses={401: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}})
    async def ask_upload(request: Request, name: str = Query(..., min_length=1),
                         who: Reader = Depends(reader)) -> m.AskUpload:
        """Send one file to attach to a question: the request body IS the file (any size),
        written to disk as it arrives, held for the person until they remove it (or a week).
        The answer is its id, which ``/api/ask`` names in ``attachments``."""
        from operating.disk_guard import DiskRefused
        from . import ask_files as files
        uploads = ask_files()
        try:
            meta = await files.receive(request.stream(), uploads, who.key, name)
        except DiskRefused as why:
            raise UserFacing("disk_full", str(why), 507) from None
        except ConnectionError:
            raise UserFacing("upload_cut_off", "The upload stopped before it ended: attach "
                             "the file again.", 400) from None
        if not meta["size"]:
            uploads.forget(who.key, meta["id"])
            raise UserFacing("invalid_request", "That file arrived empty: attach it again.")
        return m.AskUpload(**meta)

    @app.delete("/api/ask/files/{upload_id}", status_code=204, tags=["ask"],
                responses={401: {"model": m.ErrorResponse}})
    def ask_upload_remove(upload_id: str = PathParam(..., pattern=r"^[0-9a-f]{32}$"),
                          who: Reader = Depends(reader)) -> Response:
        """Take a file off a question: remove what ``POST /api/ask/files`` kept."""
        ask_files().forget(who.key, upload_id)
        return Response(status_code=204)

    def asks_or_hands_off(who: Reader, body: m.AskRequest) -> Iterator[tuple[str, Any]]:
        """The Ask's events; when its model gave the line to the drafting desk
        (``plx.hand_off``: the answer's ``instruction`` part is a ``route`` one,
        ``simple_ask.answer_payload``) the instruction engine answers it in its place, as
        though the person had picked "Do it" (the Ask's own answer is never shown or kept)."""
        for event, payload in backend.ask(who, body):
            part = getattr(payload, "instruction", None) if event == "answer" else None
            if part is not None and part.status == "route" and body.clarified is None \
                    and not getattr(who.session, "canary", False):
                yield from backend.instruct_ask(who, body.model_copy(update={"mode": "do"}))
                return
            yield event, payload

    @app.get("/api/suggest", response_model=m.SuggestResponse, tags=["search"],
             responses={401: {"model": m.ErrorResponse}})
    def suggest(q: str = Query(..., min_length=1, max_length=100),
                limit: int = Query(8, ge=1, le=20),
                who: Reader = Depends(reader)) -> m.SuggestResponse:
        """Typo-tolerant autocomplete over the records this reader may see."""
        return backend.suggest(who, q, limit, person=True)

    @app.get("/api/biz/page", response_model=m.BizPage, tags=["search"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        503: {"model": m.ErrorResponse}})
    def biz_page(kind: Literal["customer", "chain", "supplier", "purchase_order",
                               "sales_order", "product", "batch",
                               "supplier_invoice"],
                 request: Request,
                 h: str = Query("", max_length=4000), chain: str = Query("", max_length=4000),
                 record: str = Query("", max_length=4000),
                 who: Reader = Depends(reader)) -> m.BizPage:
        """A customer's, chain's or supplier's account page, or a PO's or customer order's
        page (header, then lines): every number from the business tables, as you may see
        them, in one read. ``record``: a record id (object id) instead of ``h``: the page
        of the row it was read into."""
        from . import served
        try:
            return backend.biz_page(who, kind, handle=h, chain=chain, record=record)
        finally:
            request.state.plx_src = served.SRC.get()

    page_routes.register(app, backend, reader)

    @app.get("/api/records/views", response_model=m.RecordViews, tags=["search"],
             responses={401: {"model": m.ErrorResponse}})
    def records_views(who: Reader = Depends(reader)) -> m.RecordViews:
        """Every list Records offers: one per business view the door serves, from the
        views' own metadata."""
        return m.RecordViews(views=backend.records_views(who))

    @app.get("/api/records/list", response_model=m.RecordList, tags=["search"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        503: {"model": m.ErrorResponse}})
    def records_list(view: str = Query(..., max_length=60),
                     f: list[str] = Query([], max_length=100),
                     q: str = Query("", max_length=80),
                     sort: str = Query("", max_length=60),
                     direction: Literal["", "asc", "desc"] = Query(""),
                     facets: bool = Query(True),
                     offset: int = Query(0, ge=0, le=LIST_OFFSET_MOST), limit: int = Query(25, ge=1, le=100),
                     who: Reader = Depends(reader)) -> m.RecordList:
        """A list of one business view's records as you may see them: its columns, sort,
        filters (``f=<column>:<value>``, repeated) and text search come from the view's
        metadata. ``facets=false`` leaves the filters' choices out (a later page of the same
        list)."""
        chosen = {name: value for name, _, value in (x.partition(":") for x in f)}
        return backend.records_list(who, view, chosen, q, sort, direction, offset, limit, facets)

    @app.get("/api/home", response_model=m.Home, tags=["home"],
             responses={401: {"model": m.ErrorResponse}})
    def home(request: Request, who: Reader = Depends(reader)) -> m.Home:
        from . import page_sql
        if _WARM_SCOPE_KEY in request.scope or page_sql.alerts_on():
            return backend.home(who)
        with first_partial():
            return backend.home(who)

    @app.get("/api/home/needs", response_model=m.HomeNeeds, response_model_exclude_none=True,
             tags=["home"], responses={401: {"model": m.ErrorResponse}})
    def home_needs(request: Request, who: Reader = Depends(reader)) -> m.HomeNeeds:
        """Home's unified Needs-you list: Assist matters of every age, late purchase orders,
        alerts routed to you, and (for the owner) new feedback and undefined gap alerts, merged
        and ranked server-side with items older than 90 days folded rather than dropped."""
        if _WARM_SCOPE_KEY in request.scope:
            return backend.home_needs(who, feedback_store)
        with first_partial():
            return backend.home_needs(who, feedback_store)

    @app.post("/api/home/item-state", response_model=m.HomeItemStateResponse, tags=["home"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def home_item_state(body: m.HomeItemStateRequest,
                        who: Reader = Depends(reader)) -> m.HomeItemStateResponse:
        """Close/dismiss, snooze, or restore any Home Needs-you item for this reader and
        immediately invalidate their cached Home Needs-you view."""
        if getattr(getattr(who, "session", None), "view_as", False):
            raise UserFacing("view_as_refused", va.READ_ONLY, 403)
        from . import home_needs as hn
        return hn.set_home_item_state(backend, who, body)

    @app.get("/api/sidebar", response_model=m.Sidebar, tags=["home"],
             responses={401: {"model": m.ErrorResponse}})
    def sidebar(request: Request, who: Reader = Depends(reader)) -> m.Sidebar:
        """The sidebar's numbers on every page: how many late purchase orders you may see
        and the suppliers with the most, your recent questions and the data's as-of. Small
        and kept for you (never Home's lists); null count when it could not be read."""
        if _WARM_SCOPE_KEY in request.scope:   # the API's own read-ahead: no Ask session
            return backend.sidebar(who, ahead=True)
        with first_partial():
            return backend.sidebar(who)

    @app.get("/api/data-health", response_model=m.DataHealth, tags=["home"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def data_health(who: Reader = Depends(reader),
                    check: Optional[str] = Query(None, max_length=80),
                    offset: int = Query(0, ge=0, le=LIST_OFFSET_MOST),
                    limit: int = Query(25, ge=1, le=100),
                    q: Optional[str] = Query(None, max_length=200),
                    object_type: Optional[str] = Query(None, max_length=80)) -> m.DataHealth:
        """Every data-health check: the findings you may see, and how many more it found on
        records you may not open (counted, never named). An Admin page: the owner and the
        Team readers only, as its menu entry (403 for every other reader). ``check``: one
        check's findings from ``offset`` (a page of them), cut from the page's one read;
        optional ``q`` and ``object_type`` filter across all rows before slicing."""
        if not ops_reader(who):
            raise UserFacing("forbidden", "Only the owner and the Team readers see data "
                             "health.", 403)
        from . import data_health as dh
        if check is None:
            return backend.data_health(who)   # open counts only: findings are read per check
        return dh.window(backend.data_health(who, check), check, offset, limit,
                         q=q, object_type=object_type)

    @app.get("/api/data-health/export", tags=["home"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def data_health_export(who: Reader = Depends(reader),
                           check: Optional[str] = Query(None, max_length=80),
                           q: Optional[str] = Query(None, max_length=200),
                           object_type: Optional[str] = Query(None, max_length=80)) -> Response:
        """The findings you may see, one check's or all, as a spreadsheet (CSV): the same
        rows the page lists, never more."""
        if not ops_reader(who):
            raise UserFacing("forbidden", "Only the owner and the Team readers see data "
                             "health.", 403)
        import csv
        import io
        from . import data_health as dh
        full = backend.data_health(who, check) if check else (
            backend.data_health_all(who) if hasattr(backend, "data_health_all")
            else backend.data_health(who))
        if full.status != "read":
            raise UserFacing("page_unavailable", "The checks couldn't be read just now.", 503)
        buf = io.StringIO()
        csv.writer(buf).writerows(dh.export_rows(full, check, q=q, object_type=object_type))
        name = "data-health" + (f"-{re.sub(r'[^a-z0-9_-]', '', check.lower())}" if check else "")
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}.csv"',
                                 "Cache-Control": "no-store"})

    @app.get("/api/late", response_model=m.LateList, tags=["home"],
             responses={401: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}})
    def late_list(request: Request, offset: int = Query(0, ge=0, le=LIST_OFFSET_MOST), limit: int = Query(25, ge=1, le=100),
                  stale: bool = False, who: Reader = Depends(reader)) -> m.LateList:
        """Home's late purchase orders: the orders the model judged really late and worth
        chasing when you asked (``answer``: the panel, ``POST /api/panels/late_purchase_orders/ask``),
        in its order, each with its reason, a page at a time. Nothing is listed or asked
        until you ask it. Each order your records name carries its own facts (dates, value,
        lines). ``stale``: the model's list has no quiet group (none listed)."""
        from . import panel_answers
        return panel_answers.late_list(backend, who, offset=offset, limit=limit, stale=stale)

    @app.get("/api/purchase-orders/closure", response_model=m.PoClosure, tags=["home"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def po_closure(handle: Optional[str] = Query(None, max_length=700),
                   object_id: Optional[str] = Query(None, max_length=700),
                   who: Reader = Depends(reader)) -> m.PoClosure:
        """Whether a person closed this purchase order in the Workbench, who, when and why, and
        any receipt or message that arrived after."""
        if hasattr(backend, "po_closure"):
            return backend.po_closure(who, handle, object_id)
        from . import po_closing
        return po_closing.status(backend, who, po_closing.handle_of(backend, who, handle, object_id),
                                 must_see=True)

    @app.post("/api/purchase-orders/close", response_model=m.PoClosure, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def po_close(body: m.PoCloseRequest, who: Reader = Depends(reader)) -> m.PoClosure:
        """Close a purchase order you may see, for everyone, in the Workbench only (nothing is
        written to Business Central, the Portal or Sage). It leaves every late list and count;
        undo it with ``/api/purchase-orders/reopen``."""
        from . import po_closing
        return po_closing.close(backend, who, po_closing.handle_of(
            backend, who, body.handle, body.object_id), body.reason)

    @app.post("/api/purchase-orders/reopen", response_model=m.PoClosure, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def po_reopen(body: m.PoCloseRequest, who: Reader = Depends(reader)) -> m.PoClosure:
        """Undo a close: the order is back in the late lists if it is still late."""
        from . import po_closing
        return po_closing.reopen(backend, who, po_closing.handle_of(
            backend, who, body.handle, body.object_id))

    @app.get("/api/briefing", response_model=m.Briefing, response_model_exclude_none=True,
             tags=["home"], responses={401: {"model": m.ErrorResponse}})
    def briefing(view: Literal["all", "since_visit"] = "all", pages: bool = False,
                 who: Reader = Depends(reader)) -> m.Briefing:
        """Your briefing: the events routed to you that you may see, ranked by impact; the
        top ones each with why, a suggested next action and how we know, every other one
        counted in its type's group; each check's state; and a preview of the daily
        digest (never sent). ``view=since_visit``: only what is new since your last visit.
        ``pages=true``: also the first page of each group Home lists past its top items
        (``pages``), so Home asks once."""
        from .briefing_view import slim_briefing_sources
        with first_partial():
            got = backend.briefing(who, since_visit=view == "since_visit")
        if not pages or got.status != "read":
            return slim_briefing_sources(got)
        kinds = _home_group_pages(got)
        if not kinds:
            return slim_briefing_sources(got)
        return slim_briefing_sources(got.model_copy(update={"pages": _briefing_pages(
            backend, who, kinds, HOME_GROUP_PAGE_ROWS, view == "since_visit")}))

    @app.get("/api/briefing/items", response_model=m.BriefingItems,
             response_model_exclude_none=True, tags=["home"],
             responses={401: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}})
    def briefing_items(event_type: m.EventType, offset: int = Query(0, ge=0, le=5000),
                       limit: int = Query(25, ge=1, le=100),
                       view: Literal["all", "since_visit"] = "all",
                       who: Reader = Depends(reader)) -> m.BriefingItems:
        """One event type's items of your briefing, a page at a time (a group's "+N more")."""
        from .briefing_view import slim_briefing_sources
        return slim_briefing_sources(backend.briefing_items(
            who, event_type, offset=offset, limit=limit, since_visit=view == "since_visit"))

    @app.get("/api/briefing/pages", response_model=m.BriefingPages,
             response_model_exclude_none=True, tags=["home"],
             responses={401: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}})
    def briefing_pages(event_type: list[m.EventType] = Query(min_length=1, max_length=12),
                       limit: int = Query(25, ge=1, le=100),
                       view: Literal["all", "since_visit"] = "all",
                       who: Reader = Depends(reader)) -> m.BriefingPages:
        """The first page of each of several event types' items of your briefing in one
        request (Home's groups, one answer for what were four): each as
        ``/api/briefing/items`` answers it. A type that could not be read is left out; every
        one failing is that failure."""
        from .briefing_view import slim_briefing_sources
        pages = _briefing_pages(backend, who, list(dict.fromkeys(event_type)), limit,
                                view == "since_visit", must_one=True)
        return slim_briefing_sources(m.BriefingPages(pages=pages))

    @app.get("/api/briefing/unjudged", response_model=m.BriefingUnjudged, tags=["home"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        422: {"model": m.ErrorResponse}})
    def briefing_unjudged(check: str = Query(min_length=1, max_length=64),
                          reason: Optional[str] = Query(None, min_length=1, max_length=64),
                          offset: int = Query(0, ge=0, le=100000),
                          limit: int = Query(50, ge=1, le=200),
                          who: Reader = Depends(reader)) -> m.BriefingUnjudged:
        """The records one check could not judge that you may read, a page at a time (a
        data note's list on the briefing)."""
        return backend.briefing_unjudged(who, check, reason, offset=offset, limit=limit)

    @app.get("/api/suggestions", response_model=m.Suggestions, response_model_exclude_none=True,
             tags=["home"], responses={401: {"model": m.ErrorResponse}})
    def suggestions(who: Reader = Depends(reader)) -> m.Suggestions:
        """What needs your attention and what to do: late or unconfirmed purchase orders
        and the customer orders they hold up, "ETA confirmed?", customer orders at risk and
        margin alerts, ranked by impact; each with how we know, confidence, what is missing,
        a draft message and the actions it offers (``/api/actions/*``: nothing is sent
        without your confirm)."""
        with first_partial():
            return backend.suggestions(who)

    @app.get("/api/approvals", response_model=m.ApprovalsQueue, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def approvals_queue(who: Reader = Depends(reader)) -> m.ApprovalsQueue:
        """Every pending approval on your alert list (mail asks with no answer from the
        approver, Mission Control approvals), by who it waits on and how long, each with a
        drafted nudge. Nothing is sent."""
        with first_partial():
            return backend.approvals_queue(who)

    @app.get("/api/alert-kinds", response_model=m.AlertKinds, tags=["briefing"],
             responses={401: {"model": m.ErrorResponse}})
    def alert_kinds_registry(who: Reader = Depends(reader)) -> m.AlertKinds:
        """The alert registry: every alert type with its measured precision, its kind,
        whether it is on by default and whether it reaches My work (Watching lists it)."""
        from operating import alert_kinds
        return m.AlertKinds(**alert_kinds.public())

    @app.get("/api/alerts/audience", response_model=m.AlertAudience, tags=["briefing"],
             responses={401: {"model": m.ErrorResponse}})
    def alert_audience(who: Reader = Depends(reader)) -> m.AlertAudience:
        """Which alert types are yours: each with what you chose, what the model suggested
        from the notes about your work (with why) and whether its alerts reach you. No
        department or job title decides it."""
        return backend.alert_audience(who)

    @app.put("/api/alerts/audience/{event_type}", response_model=m.AlertAudience,
             tags=["briefing"], responses={401: {"model": m.ErrorResponse},
                                           403: {"model": m.ErrorResponse},
                                           422: {"model": m.ErrorResponse}})
    def alert_audience_choose(body: m.AlertAudienceChoice,
                              event_type: str = PathParam(pattern=r"^[a-z_]{1,60}$"),
                              who: Reader = Depends(reader)) -> m.AlertAudience:
        """Say whether one alert type is yours (``mine``), not yours (``not_mine``), or let
        the suggestion from your work decide (null). Remembered; your word outranks the
        suggestion."""
        return backend.alert_audience_choose(who, event_type, body.choice)

    @app.get("/api/replies", response_model=m.ReplyTriage, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def reply_triage(who: Reader = Depends(reader)) -> m.ReplyTriage:
        """What needs your reply today: your own mail and one-to-one chats where someone
        asked you something you have not answered, heaviest first, each with a drafted
        reply. Only your own mailbox. Nothing is sent."""
        with first_partial():
            return backend.reply_triage(who)

    @app.get("/api/home/bundle", tags=["home"],
             responses={401: {"model": m.ErrorResponse}})
    def home_bundle(request: Request, who: Reader = Depends(reader)) -> Response:
        """Home's seven first reads in ONE answer (home, sidebar, briefing with its group pages,
        the first 100 late orders, suggestions, replies, approvals): each part is exactly what
        its own route answers this reader, from the same kept pages and the same permission
        checks, with its own status (a part that failed carries its own error; the others
        stand). One round trip instead of seven; the parts run side by side."""
        parts: dict[str, Callable[[], Any]] = {
            "home": lambda: home(request, who),
            "sidebar": lambda: sidebar(request, who),
            "briefing": lambda: briefing("all", True, who),
            "late": lambda: late_list(request, offset=0, limit=100, who=who),
            "suggestions": lambda: suggestions(who),
            "replies": lambda: reply_triage(who),
            "approvals": lambda: approvals_queue(who)}

        # viewing as someone: only the parts view-as may read (view_as.ROUTES)
        viewing_as = bool(getattr(getattr(who, "session", None), "view_as", False))
        as_allowed = {"home", "sidebar", "briefing", "late", "suggestions", "replies", "approvals"}

        part_ms: dict[str, float] = {}

        def one(name: str) -> dict[str, Any]:
            started = time.perf_counter()
            try:
                return _one(name)
            finally:
                part_ms[name] = round((time.perf_counter() - started) * 1000, 1)

        def _one(name: str) -> dict[str, Any]:
            if viewing_as and name not in as_allowed:
                return {"status": 403, "body": {"error": {
                    "code": "view_as_refused", "message": va.READ_ONLY}}}
            try:
                got = parts[name]()
                return {"status": 200, "body": got.model_dump(
                    mode="json", by_alias=True, exclude_none=name in ("briefing", "suggestions"))}
            except UserFacing as error:
                return {"status": error.status,
                        "body": {"error": {"code": error.code, "message": error.message}}}
            except AuthRequired as error:
                return {"status": error.status, "body": {"error": {"code": error.code}}}
            except Exception as error:  # noqa: BLE001 - this part's answer; the others stand
                known = _known(error) or problem("internal", 500, incident=_incident(
                    error, f"/api/home/bundle:{name}"))
                return {"status": known.status_code, "body": json.loads(known.body)}
        futures = {n: _BUNDLE_POOL.submit(contextvars.copy_context().run, one, n) for n in parts}
        out = {n: f.result() for n, f in futures.items()}
        # each part's own time (speed plan 9.3 A1): in the log and as Server-Timing, never in the body
        latency_log.info(json.dumps({"route": "/api/home/bundle", "parts_ms": part_ms}))
        return JSONResponse({"parts": out}, headers={"Server-Timing": ", ".join(
            f"{n};dur={ms}" for n, ms in part_ms.items())})

    @app.get("/api/batch", include_in_schema=False)
    async def batch_reads(
        request: Request,
        p: list[str] = Query(default=[]),
        e: list[str] = Query(default=[]),
        who: Reader = Depends(reader),
    ) -> Response:
        """Coalesced read-only JSON GET batch: dispatches up to 12 sub-paths concurrently
        through each route's own auth, permissions, door, View-As, canary/walk gates, and
        ETag/304 validation (``e`` or ``X-PLX-Batch-ETags``)."""
        if not p or len(p) > MAX_BATCH_ITEMS:
            return problem("invalid_request", 422)
        etags_map: Optional[dict[str, str]] = None
        raw_map = request.headers.get("x-plx-batch-etags")
        if raw_map:
            try:
                parsed = json.loads(raw_map)
                if isinstance(parsed, dict):
                    etags_map = {str(k): str(v) for k, v in parsed.items()}
            except ValueError:
                return problem("invalid_request", 422)
        payload = await dispatch_batch(app, request.scope, p, etags_list=e, etags_map=etags_map)
        return JSONResponse(payload)

    @app.get("/api/my-work", response_model=m.MyWork, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def my_work(who: Reader = Depends(reader)) -> m.MyWork:
        """The work the autopilots prepared for you from new mail, tasks, approvals, QC
        results, meetings and record changes, each with what happened, the prepared work,
        its evidence and one-click approve through the confirm flows; your digest and
        nudges. Only yours (and your granted reports'). Nothing is sent or written."""
        return backend.my_work(who)

    @app.post("/api/my-work/{item_id}/write", response_model=m.WriteIntentView,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           404: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse},
                                           422: {"model": m.ErrorResponse}})
    def my_work_write(item_id: str, who: Reader = Depends(reader)) -> m.WriteIntentView:
        """Your item's prepared entry as a write intent the autopilot prepared: preview and
        approve it in ``/api/writes*`` (dry run until writes are granted)."""
        return backend.my_work_write(who, item_id)

    @app.get("/api/my-work/{item_id}/order-import", tags=["actions"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        409: {"model": m.ErrorResponse}})
    def my_work_order_import(item_id: str, who: Reader = Depends(reader)) -> Response:
        """Your item's prepared order as an import file (CSV, one row per order line) to
        paste or import into the Portal or Business Central. Nothing is entered."""
        name, data = backend.my_work_order_import(who, item_id)
        data = mask_served(data.decode("utf-8")).encode("utf-8") \
            if isinstance(data, bytes) else mask_served(data)
        return Response(data, media_type="text/csv; charset=utf-8",
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": f'attachment; filename="{name}"'})

    from . import assist_routes   # the list from matters; a matter's item actions first
    assist_routes.install(app, backend, reader, notes)
    from . import assist_jobs   # a whole job handed to Assist (ASSIST10)
    assist_jobs.install(app, backend, reader)
    from . import assist_workflows   # a person's own repeatable workflows (PLAN-1124 (b))
    assist_workflows.install(app, backend, reader)
    from . import sharepoint_upload_routes   # SharePoint folder discovery + artifact upload
    sharepoint_upload_routes.install(app, backend, reader)
    from . import projects_routes   # Shared projects & cross-team handoffs roadmap
    projects_routes.install(app, backend, reader)
    from . import who_tool   # who does what: the RACI matrix on the Team page, and its edits
    who_tool.install(app, backend, reader)
    from . import layout_choices   # the go-to layout of a kind of document (yours, company's)
    layout_choices.install(app, backend, reader)
    from . import model_files   # files the model makes outside a chat (chart, brief, save)
    model_files.install(app, backend, reader)
    from . import finance_routes    # Dual-currency numbers audit (USD | CAD | Functional CAD)
    finance_routes.install(app, backend, reader)
    from . import learning_routes   # Live Assist learning & anticipation health
    learning_routes.install(app, backend, reader)
    from . import brand_api         # Company brand kit, structured repo templates & file extract
    brand_api.install(app, backend, reader)

    @app.get("/api/autopilot", response_model=m.AutopilotArea, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def autopilot_area(who: Reader = Depends(reader)) -> m.AutopilotArea:
        """The autopilot area: today's prepared items you may see (the owner: everyone's),
        each with its evidence, drafted action and decision; per role and workflow the dev
        and fresh scores, state and switches. Read only."""
        area = backend.autopilot_area(who)
        if not getattr(who.session, "view_as", False):   # nothing logged as the person viewed
            notes.autopilot_prepared(who, area)
        return area

    @app.post("/api/autopilot/never", response_model=m.AutopilotDrafts, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                         409: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}})
    def autopilot_never(body: m.AutopilotNeverRequest,
                        who: Reader = Depends(reader)) -> m.AutopilotDrafts:
        """Never (or again) prepare anything for you from one sender: your list, back."""
        return backend.autopilot_never(who, body)

    @app.get("/api/autopilot/colleagues", response_model=m.AutopilotColleagues,
             tags=["actions"], responses={401: {"model": m.ErrorResponse}})
    def autopilot_colleagues(who: Reader = Depends(reader)) -> m.AutopilotColleagues:
        """Whom an alert on your list can be passed to: a key and a name each."""
        return backend.autopilot_colleagues(who)

    @app.post("/api/autopilot/items/{item_id}/hand", response_model=m.AutopilotDrafts,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           404: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse},
                                           422: {"model": m.ErrorResponse}})
    def autopilot_hand(item_id: str, body: m.AutopilotHandRequest,
                       who: Reader = Depends(reader)) -> m.AutopilotDrafts:
        """Pass an alert on your list to a colleague: on their list too, under their own
        access, only to set aside there; nothing is decided, sent or written."""
        return backend.autopilot_hand(who, item_id, body)

    @app.post("/api/autopilot/items/{item_id}/take", response_model=m.AutopilotDrafts,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           404: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse}})
    def autopilot_take(item_id: str, who: Reader = Depends(reader)) -> m.AutopilotDrafts:
        """Take an item your role holds (no record names who handles it): yours alone from
        now, to check and confirm like any of your items; nothing is sent or written."""
        return backend.autopilot_take(who, item_id)

    @app.post("/api/autopilot/items/{item_id}/decision", response_model=m.AutopilotItem,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           404: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse},
                                           422: {"model": m.ErrorResponse}})
    def autopilot_decide(item_id: str, body: m.AutopilotDecisionRequest,
                         who: Reader = Depends(reader)) -> m.AutopilotItem:
        """Accept, edit, reject or snooze an item of your own. Accept runs it through the
        gated write path: a dry run (the decision recorded, nothing written) unless its
        workflow passed the fresh gate for you and you switched it on for yourself."""
        item = backend.autopilot_decide(who, item_id, body)
        notes.autopilot_decided(who, item)
        return item

    @app.post("/api/autopilot/items/{item_id}/reply-from-line", response_model=m.AutopilotItem,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           404: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse},
                                           422: {"model": m.ErrorResponse}})
    def autopilot_reply_from_line(item_id: str, body: m.AutopilotLineRequest,
                                  who: Reader = Depends(reader)) -> m.AutopilotItem:
        """Write the reply to a "your call" card of your own from your one line: kept as your
        edit of its draft for you to change and confirm. Nothing is sent."""
        return backend.autopilot_reply_from_line(who, item_id, body)

    _pw_errors = {401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                  409: {"model": m.ErrorResponse}}

    @app.get("/api/teams/connection", response_model=m.TeamsConnection, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def teams_connection(who: Reader = Depends(reader)) -> m.TeamsConnection:
        """Your own Teams sign-in: connected or not, the scopes, when (never the token)."""
        return backend.teams_connection(who)

    @app.post("/api/teams/connect", response_model=m.TeamsConnectStart, tags=["actions"],
              responses={**_pw_errors, 403: {"model": m.ErrorResponse}})
    def teams_connect(who: Reader = Depends(reader)) -> m.TeamsConnectStart:
        """Start your one-time Teams sign-in: open the address it answers."""
        return backend.teams_connect(who)

    @app.get("/api/teams/callback", include_in_schema=False)
    def teams_callback(code: Optional[str] = Query(None, max_length=4096),
                       state: Optional[str] = Query(None, max_length=256),
                       error: Optional[str] = Query(None, max_length=200)) -> Response:
        """Microsoft's redirect back after a sign-in. No session reaches it (a cross-site
        redirect); the signed one-time state completes it only for the person who started
        it, and only with their own Microsoft account."""
        target = backend.teams_callback(code, state, error)
        return Response(status_code=303, headers={"Location": target,
                                                  "Cache-Control": "no-store"})

    @app.delete("/api/teams/connection", response_model=m.TeamsConnection, tags=["actions"],
                responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def teams_disconnect(who: Reader = Depends(reader)) -> m.TeamsConnection:
        """Forget your Teams sign-in: nothing is posted as you after this."""
        return backend.teams_disconnect(who)

    @app.post("/api/autopilot/items/{item_id}/jobs/{index}/prepare",
              response_model=m.PreparedWrite, tags=["actions"],
              responses={**_pw_errors, 422: {"model": m.ErrorResponse}})
    def autopilot_job_prepare(item_id: str, index: int,
                              who: Reader = Depends(reader)) -> m.PreparedWrite:
        """Review one system change an autopilot proposed on an item of yours: it is
        prepared as you (the record read from its system, before and after); confirm it in
        two steps on /api/prepared/{id}. Nothing is written here."""
        return backend.autopilot_job_prepare(who, item_id, index)

    @app.get("/api/prepared", response_model=m.PreparedWrites, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def prepared_list(who: Reader = Depends(reader)) -> m.PreparedWrites:
        """Your open prepared changes (Ask and your autopilots prepared them): nothing in
        them is done before you confirm it."""
        return backend.prepared_list(who)

    @app.get("/api/prepared/{prepared_id}", response_model=m.PreparedWrite,
             tags=["actions"], responses=_pw_errors)
    def prepared_preview(prepared_id: str, who: Reader = Depends(reader)) -> m.PreparedWrite:
        """One prepared change of yours, before and after, with what confirming it does
        now (written at once, or recorded only, and why) and the hash its confirm carries.
        Another person's is not found."""
        return backend.prepared_preview(who, prepared_id)

    @app.post("/api/prepared/{prepared_id}/confirm", response_model=m.PreparedWrite,
              tags=["actions"], responses={**_pw_errors, 422: {"model": m.ErrorResponse}})
    def prepared_confirm(prepared_id: str, body: m.PreparedConfirmRequest,
                         who: Reader = Depends(reader)) -> m.PreparedWrite:
        """Your second step: the preview's hash and confirm=true. Runs the change once,
        as you, under every write guard; a changed preview is refused (409)."""
        return backend.prepared_confirm(who, prepared_id, body)

    @app.post("/api/prepared/{prepared_id}/dismiss", response_model=m.PreparedWrite,
              tags=["actions"], responses=_pw_errors)
    def prepared_dismiss(prepared_id: str, who: Reader = Depends(reader)) -> m.PreparedWrite:
        """Drop a prepared change of yours; nothing is written."""
        return backend.prepared_dismiss(who, prepared_id)

    @app.post("/api/prepared/{prepared_id}/undo", response_model=m.PreparedWrite,
              tags=["actions"], responses=_pw_errors)
    def prepared_undo(prepared_id: str, who: Reader = Depends(reader)) -> m.PreparedWrite:
        """Undo a change of yours that was written, through the inverse recorded when it
        ran (refused when the system has none or someone changed it since)."""
        return backend.prepared_undo(who, prepared_id)

    @app.post("/api/prepared/{prepared_id}/retry", response_model=m.PreparedWrite,
              tags=["actions"], responses=_pw_errors)
    def prepared_retry(prepared_id: str, who: Reader = Depends(reader)) -> m.PreparedWrite:
        """Prepare again a change of yours that was dismissed, expired, failed or only
        recorded: a new prepared change, checked anew; nothing is written."""
        return backend.prepared_retry(who, prepared_id)

    @app.get("/api/instruct/uploads/{upload_id}", response_model=m.UploadPreview,
             tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                          404: {"model": m.ErrorResponse}})
    def upload_preview(upload_id: str, who: Reader = Depends(reader)) -> m.UploadPreview:
        """A document's upload to SharePoint: before and after, re-checked as you now."""
        return backend.upload_preview(who, upload_id)

    @app.post("/api/instruct/uploads/{upload_id}/approve", response_model=m.UploadPreview,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           404: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse}})
    def upload_approve(upload_id: str, body: m.UploadApprove,
                       who: Reader = Depends(reader)) -> m.UploadPreview:
        """Approve the upload you previewed (your confirm, for that preview). Recorded as
        would upload: this build has no SharePoint upload path."""
        return backend.upload_approve(who, upload_id, body)

    @app.get("/api/instructions/recurring", response_model=m.RecurringInstructions,
             tags=["actions"], responses={401: {"model": m.ErrorResponse}})
    def recurring_list(who: Reader = Depends(reader)) -> m.RecurringInstructions:
        """Your recurring instructions (only yours)."""
        return m.RecurringInstructions(instructions=backend.recurring_list(who))

    @app.post("/api/instructions/recurring", response_model=m.RecurringInstruction,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           422: {"model": m.ErrorResponse}})
    def recurring_keep(body: m.RecurringKeep,
                       who: Reader = Depends(reader)) -> m.RecurringInstruction:
        """Keep a recurring instruction ("every Monday ..."): when it runs is read from the
        line. Each run prepares its work for you to confirm; nothing is sent on its own."""
        return m.RecurringInstruction(**backend.recurring_keep(
            who, body.text, body.label, body.hour, body.sender, body.subject))

    @app.patch("/api/instructions/recurring/{rid}", response_model=m.RecurringInstruction,
               tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                            404: {"model": m.ErrorResponse},
                                            422: {"model": m.ErrorResponse}})
    def recurring_change(rid: str, body: m.RecurringChange,
                         who: Reader = Depends(reader)) -> m.RecurringInstruction:
        """Change one of yours: its hour, weekday or name, or pause and resume it."""
        return m.RecurringInstruction(**backend.recurring_change(
            who, rid, **body.model_dump(exclude_none=True)))

    @app.delete("/api/instructions/recurring/{rid}", status_code=204, tags=["actions"],
                responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def recurring_stop(rid: str, who: Reader = Depends(reader)) -> Response:
        """Stop one of yours: it is deleted and never runs again."""
        backend.recurring_stop(who, rid)
        return Response(status_code=204)

    def _instruct_page(who: Reader, file_id: str) -> str:
        """The reader's made interactive page, through the file's own door."""
        from . import file_build
        data, kind, _name = backend.instruct_file(who, file_id)
        if kind not in file_build.PAGES:
            raise UserFacing("not_artifact", "That file is not an interactive page.", 404)
        return data.decode("utf-8", "replace")

    @app.get("/api/instruct/files/{file_id}/artifact-view", response_model=m.ArtifactView,
             tags=["actions"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def instruct_file_artifact_view(file_id: str, who: Reader = Depends(reader)) -> Response:
        """A one-time view of an interactive page the Ask built for you, for the frame the
        app shows it in (``artifact_views``: a frame carries no sign-in header): the page's
        URL with the view, good once and for a minute."""
        from .file_build import NO_PREFETCH
        page = _instruct_page(who, file_id)
        return JSONResponse({"url": artifact_views.url("instruct", file_id, page)},
                            headers={"Cache-Control": "no-store", **NO_PREFETCH})

    @app.get("/api/instruct/files/{file_id}/artifact.html", tags=["actions"],
             response_class=HTMLResponse,
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        410: {"description": "The view expired or was used"}})
    def instruct_file_artifact(request: Request, file_id: str,
                               view: Optional[str] = Query(None, max_length=64)) -> Response:
        """An interactive page the Ask built for you (``plx.build_file``), read through the
        file's own door, under its own policy (``file_build.artifact_csp``: its own scripts
        run, nothing is fetched, no parent, its own origin). ``view``: a one-time view from
        ``artifact-view`` (the frame's own request carries no sign-in: the page as its door
        opened it for the reader at the view's mint); without one, the request's sign-in."""
        from . import file_build
        from .artifact_views import GONE_CSP, GONE_PAGE
        page = artifact_views.redeem(view, "instruct", file_id) if view is not None else \
            _instruct_page(reader(request), file_id)
        if page is None:
            return HTMLResponse(GONE_PAGE, status_code=410, headers={
                "Cache-Control": "no-store", "Content-Security-Policy": GONE_CSP,
                **file_build.NO_PREFETCH,
                "X-Frame-Options": "SAMEORIGIN", "X-Content-Type-Options": "nosniff"})
        return HTMLResponse(page, headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": file_build.artifact_csp(page), **file_build.NO_PREFETCH,
            "X-Frame-Options": "SAMEORIGIN", "X-Content-Type-Options": "nosniff"})

    @app.get("/api/instruct/files/{file_id}", tags=["actions"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def instruct_file(file_id: str, who: Reader = Depends(reader)) -> Response:
        """A document an instruction made for you."""
        from operating.instruct_files import content_type
        data, kind, name = backend.instruct_file(who, file_id)
        # saved under the document's own name (an ASCII stand-in for older clients)
        plain = re.sub(r'[^A-Za-z0-9 ._()-]', "_", name).strip() or f"{file_id}.{kind}"
        media = content_type(kind)
        return Response(data, media_type=media,
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": f'attachment; filename="{plain}"; '
                                 f"filename*=UTF-8''{quote(name or plain, safe='')}"})

    @app.post("/api/doc-fill", response_model=m.InstructFill, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}})
    def doc_fill(body: m.DocFillRequest, who: Reader = Depends(reader)) -> m.InstructFill:
        """Fill a form for a record: a new file with every blank listed beside its source,
        for you to review. Nothing is saved or sent; saving it beside its SharePoint
        original is the upload you approve."""
        return backend.doc_fill_request(who, body)

    # ---- templates (``operator_api.templates``): each person's own, shared with a role ----

    errs = {401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
            404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
            422: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}}

    def _builder_reader(who: Reader) -> bool:
        """The owner and the Team readers (not while viewing as someone): who sees a
        measure's SQL and source table."""
        return ops_reader(who) and not getattr(getattr(who, "session", None), "view_as", False)

    def _insight_sent(who: Reader, out: Any) -> Response:
        """One chart's read as sent: its statement and parsed views only to a builder reader."""
        from operator_api.insights import hide_builder_result
        sent = out.model_dump(mode="json")
        if not _builder_reader(who):
            sent = hide_builder_result(sent)
        return JSONResponse(sent, headers={"Cache-Control": "no-store"})

    def _insights() -> Any:
        if not hasattr(backend, "insights_list"):
            raise UserFacing("insights_not_served", "Insights aren't served here.", 503)
        return backend

    @app.get("/api/insights", response_model=m.InsightList, tags=["insights"],
             responses={401: {"model": m.ErrorResponse}})
    def insights_list(who: Reader = Depends(reader)) -> Response:
        """Your dashboard: the tiles you asked (your own, then those shared with you) and
        the charts you pinned from Ask; ``home`` names Home's cards (your own tiles whose
        answer is a headline figure). No catalogue is listed."""
        from operator_api.insights import hide_builder_fields
        sent = _insights().insights_list(who).model_dump(mode="json", exclude_none=True)
        if not _builder_reader(who):
            sent = hide_builder_fields(sent)
            sent["measures"] = [{k: v for k, v in mi.items() if v is not None}
                                for mi in sent.get("measures") or []]
        return JSONResponse(sent, headers={"Cache-Control": "no-store"})

    @app.get("/api/insights/all/stream", tags=["insights"], response_class=StreamingResponse,
             responses={401: {"model": m.ErrorResponse}})
    def insights_stream(request: Request, eager: Optional[int] = None,
                        ids: Optional[str] = Query(None, max_length=2000),
                        who: Reader = Depends(reader)) -> StreamingResponse:
        """The whole dashboard in one response (one JSON object per line): your list, then
        each chart as it is read (its own result or its own error, each read as you).
        Pass ``ids`` (comma-separated tile ids) to stream those exact visible canvas tiles
        first in parallel instead of streaming the first ``eager`` catalog entries."""
        backend_ = _insights()
        wanted_ids: Optional[list[str]] = None
        if ids is not None:
            wanted_ids = [x.strip() for x in ids.split(",") if x.strip()][:24]
        try:
            lines = backend_.insights_stream(who, eager, ids=wanted_ids)
        except TypeError:
            lines = backend_.insights_stream(who, eager)

        from operator_api.insights import hide_builder_fields, hide_builder_result
        hide = not _builder_reader(who)

        def body() -> Iterator[bytes]:
            for line in lines:
                if hide and isinstance(line, dict) and isinstance(line.get("list"), dict):
                    line = {**line, "list": hide_builder_fields(line["list"])}
                if hide and isinstance(line, dict) and isinstance(line.get("result"), dict):
                    line = {**line, "result": hide_builder_result(line["result"])}
                yield _compact_json_bytes(line) + b"\n"
        sent = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        return StreamingResponse(stream_encoding(request.headers, body(), sent),
                                 media_type="application/x-ndjson", headers=sent)

    @app.post("/api/insights/save-answer", response_model=m.InsightAnswerPage, tags=["insights"],
              responses=errs)
    def insight_save_answer(body: m.InsightAnswerSave, who: Reader = Depends(reader)) -> Response:
        """Save a whole Ask answer (title, summary, charts, and queries or catalogue measures)
        as one cohesive Insights page strictly scoped to the signed-in reader."""
        out = _insights().insight_save_answer(who, body)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.get("/api/insights/pages", response_model=m.InsightAnswerPageList, tags=["insights"],
             responses={401: {"model": m.ErrorResponse}})
    def insight_pages_list(who: Reader = Depends(reader)) -> Response:
        """List saved Ask answer pages owned by the signed-in reader."""
        out = _insights().insight_pages_list(who)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.get("/api/insights/pages/{page_id}", response_model=m.InsightAnswerPage, tags=["insights"],
             responses=errs)
    def insight_page_get(page_id: str = PathParam(pattern=r"^p[a-f0-9]{12}$"),
                         who: Reader = Depends(reader)) -> Response:
        """Read one saved Ask answer page owned by the signed-in reader."""
        out = _insights().insight_page_get(who, page_id)
        if out is None:
            return problem("not_found", 404)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.delete("/api/insights/pages/{page_id}", response_model=m.InsightDeleted, tags=["insights"],
                responses=errs)
    def insight_page_delete(page_id: str = PathParam(pattern=r"^p[a-f0-9]{12}$"),
                            who: Reader = Depends(reader)) -> Response:
        """Remove one of your saved Ask answer pages and all of its tiles."""
        if not _insights().insight_page_delete(who, page_id):
            return problem("not_found", 404)
        return JSONResponse(m.InsightDeleted(deleted=True).model_dump(mode="json"))

    @app.get("/api/insights/{insight_id}", response_model=m.InsightResult, tags=["insights"],
             responses=errs)
    def insight_result(insight_id: str = PathParam(pattern=r"^[a-z0-9_]{1,61}$"),
                       again: bool = False, live: bool = False,
                       who: Reader = Depends(reader)) -> Response:
        """One insight as you read it (its stored value with its read time; a Refresh starts
        the read behind it, a tile with nothing stored says 202; ``live=true`` executes the
        query now through the reader's door and returns the fresh result): its definition
        (the statement), rows, chart and the people they name."""
        from .insights import FILLING, NotStored
        backend_ = _insights()
        if live:
            out = backend_.insight_result(who, insight_id, True, stored_only=False)
            return _insight_sent(who, out)
        try:
            out = backend_.insight_result(who, insight_id, again, stored_only=True)
        except NotStored:
            if not again and callable(getattr(backend_, "wait_filling", None)) \
                    and backend_.wait_filling(who, insight_id):
                try:
                    out = backend_.insight_result(who, insight_id, False, stored_only=True)
                except NotStored:
                    raise FILLING from None
            else:
                raise FILLING   # its read is running in the background; nothing is computed here
        return _insight_sent(who, out)

    @app.post("/api/insights/{insight_id}/filtered", response_model=m.InsightResult,
              tags=["insights"], responses=errs)
    def insight_filtered(body: m.FilterEdits,
                         insight_id: str = PathParam(pattern=r"^[a-z0-9_]{1,61}$"),
                         who: Reader = Depends(reader)) -> Response:
        """One insight read now with filters you changed or took out (its own statement's
        conditions only), as you: nothing is saved or kept."""
        out = _insights().insight_filtered(who, insight_id, body.edits)
        return _insight_sent(who, out)

    @app.post("/api/statement/read", response_model=m.StatementRead, tags=["insights"],
              responses=errs)
    def statement_read(body: m.StatementEdit, who: Reader = Depends(reader)) -> Response:
        """An answer's query read now with filters you changed or took out, as you (your
        door, as your Ask reads): nothing is saved."""
        if not hasattr(backend, "statement_read"):
            raise UserFacing("insights_not_served", "Insights aren't served here.", 503)
        out = backend.statement_read(who, body.sql, body.edits)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.post("/api/insights", response_model=m.InsightInfo, tags=["insights"],
              responses=errs)
    def insight_save(body: m.InsightSave, who: Reader = Depends(reader)) -> Response:
        """Pin a chart from an answer (or save a statement) to your dashboard: it reads
        again as whoever opens it."""
        out = _insights().insight_save(who, body)
        from . import measure_candidates_api as mc_api
        mc_api.capture_from_saved_tile(
            candidate_store, backend, who,
            tile_id=out.id, title=out.title, question=out.question or "", sql=body.sql or "")
        return JSONResponse(out.model_dump(mode="json"))

    @app.post("/api/insights/watch", response_model=m.InsightInfo, tags=["insights"],
              responses=errs)
    def insight_watch(body: m.InsightWatchCreate, who: Reader = Depends(reader)) -> Response:
        """Create a deterministic SQL threshold or percent-move monitor over a governed measure."""
        out = _insights().insight_watch(who, body)
        return JSONResponse(out.model_dump(mode="json"))

    @app.put("/api/insights/layout", response_model=m.InsightList, tags=["insights"],
             responses=errs)
    def insight_layout(body: m.InsightLayout, who: Reader = Depends(reader)) -> Response:
        """Keep your own arrangement of the dashboard (the order of your charts and the ones
        you took off); gives the dashboard back as it now is."""
        out = _insights().insight_layout(who, body)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.delete("/api/insights/{insight_id}", response_model=m.InsightDeleted,
                tags=["insights"], responses=errs)
    def insight_delete(insight_id: str = PathParam(pattern=r"^s[0-9]{1,18}$"),
                       who: Reader = Depends(reader)) -> Response:
        """Remove one of your saved insights."""
        if not _insights().insight_delete(who, insight_id):
            return problem("not_found", 404)
        return JSONResponse(m.InsightDeleted(deleted=True).model_dump(mode="json"))

    @app.put("/api/insights/{insight_id}/schedule", response_model=m.InsightInfo,
              tags=["insights"], responses=errs)
    def insight_schedule(body: m.InsightSchedule,
                         insight_id: str = PathParam(pattern=r"^s[0-9]{1,18}$"),
                         who: Reader = Depends(reader)) -> Response:
        """When one of your saved insights runs by itself (read as you, through your own
        access) and when what it finds comes to you on Home."""
        out = _insights().insight_schedule(who, insight_id, body)
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/insight-news", response_model=m.InsightNewsList, tags=["insights"],
             responses={401: {"model": m.ErrorResponse}})
    def insight_news(who: Reader = Depends(reader)) -> Response:
        """What your scheduled insights found that came to you (counts only: open the
        insight to read its rows, live, as you)."""
        out = _insights().insight_news(who)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.post("/api/insight-news/{run_id}/seen", response_model=m.InsightNewsSeen,
              tags=["insights"], responses=errs)
    def insight_news_seen(run_id: str = PathParam(pattern=r"^r[0-9]{1,18}$"),
                          who: Reader = Depends(reader)) -> Response:
        """Put one away: it leaves Home."""
        if not _insights().insight_news_seen(who, run_id):
            return problem("not_found", 404)
        return JSONResponse(m.InsightNewsSeen(seen=True).model_dump(mode="json"))

    @app.post("/api/charts/file", tags=["insights"], responses={
        **errs, 200: {"content": {"application/vnd.openxmlformats-officedocument."
                                  "spreadsheetml.sheet": {}}, "description": "The file."}})
    def chart_file(body: m.ChartFile, who: Reader = Depends(reader)) -> Response:
        """A chart you were shown as a plain Excel workbook: its rows, typed, and what it
        is drawn from. Nothing is read, kept or sent."""
        from operator_api.charts import NotDrawn, as_file
        from operating.instruct_files import MEDIA, file_name
        try:
            data = as_file(body.chart.model_dump(mode="json"), body.format)
        except NotDrawn as why:
            raise UserFacing("chart_file", str(why), 422) from None
        name = file_name(body.chart.title or "Chart", body.format)
        plain = re.sub(r'[^A-Za-z0-9 ._()-]', "_", name).strip() or f"chart.{body.format}"
        return Response(data, media_type=MEDIA[body.format],
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": f'attachment; filename="{plain}"'})

    @app.post("/api/export/xlsx", tags=["insights"], responses={
        **errs, 200: {"content": {"application/vnd.openxmlformats-officedocument."
                                  "spreadsheetml.sheet": {}}, "description": "Excel workbook."}})
    def export_xlsx(body: m.ExportXlsxRequest, who: Reader = Depends(reader)) -> Response:
        """Export any chart, table or answer as a plain Excel (.xlsx) workbook: a sheet per
        table and chart (its header and typed rows, nothing styled), the answer's words, and
        a Sources sheet of each one's rows, as-of and whole statement. Nothing is kept or
        sent."""
        from operating import plain_files
        from operating.instruct_files import MEDIA, file_name
        from .charts import NotDrawn, _check_shape
        chart_dicts = [c.model_dump(mode="json") for c in body.charts]
        try:
            for c in chart_dicts:
                _check_shape(c)
            data = plain_files.export(
                title=body.title,
                summary=body.summary,
                tables=[t.model_dump(mode="json") for t in body.tables],
                charts=chart_dicts,
                citations=body.citations,
            )
        except (ValueError, NotDrawn) as why:
            raise UserFacing("export_xlsx", str(why), 422) from None
        name = file_name(body.title or "Export", "xlsx")
        plain = re.sub(r'[^A-Za-z0-9 ._()-]', "_", name).strip() or "export.xlsx"
        return Response(data, media_type=MEDIA["xlsx"],
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": f'attachment; filename="{plain}"'})

    @app.get("/api/templates", response_model=m.TemplateList, tags=["templates"],
             responses={401: {"model": m.ErrorResponse}})
    def templates_list(doc_type: Optional[m.TemplateDocType] = None,
                       who: Reader = Depends(reader)) -> Response:
        """Your saved templates and those shared with a role of yours, most used first,
        with the document types, the record fields a placeholder may name and the roles
        you may share with."""
        out = backend.templates_list(who, doc_type)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.get("/api/templates/learned", response_model=m.LearnedTemplates, tags=["templates"],
             responses={401: {"model": m.ErrorResponse}})
    def templates_learned(who: Reader = Depends(reader)) -> Response:
        """The kinds of document learned from your own sent documents (daily), each with
        the words that ask Ask for one."""
        out = backend.learned_templates(who)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.post("/api/templates", response_model=m.Template, tags=["templates"],
              responses=errs)
    def templates_create(body: m.TemplateSave, who: Reader = Depends(reader)) -> m.Template:
        """Save a template (private unless shared with a role of yours). Pay and finance
        are refused, and every placeholder must name a record field."""
        return backend.template_save(who, body)

    @app.put("/api/templates/{template_id}", response_model=m.Template, tags=["templates"],
             responses=errs)
    def templates_update(body: m.TemplateSave, template_id: int = PathParam(ge=1),
                         who: Reader = Depends(reader)) -> m.Template:
        """Change one of your own templates (one shared with you reads as not found)."""
        return backend.template_save(who, body, template_id)

    @app.delete("/api/templates/{template_id}", response_model=m.TemplateDeleted,
                tags=["templates"], responses=errs)
    def templates_delete(template_id: int = PathParam(ge=1),
                         who: Reader = Depends(reader)) -> Response:
        """Delete one of your own templates."""
        if not backend.template_delete(who, template_id):
            return problem("not_found", 404)
        return JSONResponse(m.TemplateDeleted(deleted=True).model_dump(mode="json"))

    @app.post("/api/templates/propose", response_model=m.TemplateProposal,
              tags=["templates"], responses=errs)
    def templates_propose(body: m.TemplateProposeRequest,
                          who: Reader = Depends(reader)) -> m.TemplateProposal:
        """A draft's text as a template: each value the record holds exactly becomes its
        placeholder. Nothing is saved."""
        return backend.template_propose(who, body)

    @app.post("/api/templates/{template_id}/fill", response_model=m.TemplateFilled,
              tags=["templates"], responses=errs)
    def templates_fill(body: m.TemplateFillRequest, template_id: int = PathParam(ge=1),
                       who: Reader = Depends(reader)) -> m.TemplateFilled:
        """A template filled from a record you can read: each placeholder from one value
        the records agree on, with its source, else marked check. Nothing is sent."""
        return backend.template_fill(who, template_id, body.record)

    @app.get("/api/templates/suggest", response_model=m.TemplateSuggestions,
             tags=["templates"], responses=errs)
    def templates_suggest(doc_type: m.TemplateDocType, who: Reader = Depends(reader)
                          ) -> Response:
        """The templates to offer when you start a document of this type: yours and those
        shared with you, then the layout learned from what you sent of that kind."""
        out = backend.template_suggest(who, doc_type)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.post("/api/autopilot/switches", response_model=m.AutopilotSwitches,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           403: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse}})
    def autopilot_global(body: m.AutopilotSwitchRequest,
                         who: Reader = Depends(reader)) -> m.AutopilotSwitches:
        """The global kill switch of the write path. Owner only (403 for every other
        reader)."""
        return backend.autopilot_global(who, body)

    @app.post("/api/autopilot/notices/ack", response_model=m.AutopilotArea, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def autopilot_ack_notice(body: m.AutopilotNoticeAck,
                             who: Reader = Depends(reader)) -> m.AutopilotArea:
        """The owner acknowledges that a workflow passed its fresh gate for a role (told
        once). Owner only (403 for every other reader); turns nothing on."""
        return backend.autopilot_ack_notice(who, body)

    @app.post("/api/autopilot/opt-in", response_model=m.AutopilotArea, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def autopilot_opt_in(body: m.AutopilotOptInRequest,
                         who: Reader = Depends(reader)) -> m.AutopilotArea:
        """Switch one of your own workflows on (only while it passes its gate for you: 409
        otherwise) or off. Always your own; recorded on the audit log. It acts only while
        the host's master switch is on, and only on routine items."""
        return backend.autopilot_opt_in(who, body)

    @app.post("/api/autopilot/drafts", response_model=m.AutopilotArea, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def autopilot_drafts(body: m.AutopilotDraftsRequest,
                         who: Reader = Depends(reader)) -> m.AutopilotArea:
        """Switch one choice of prepared work on or off for yourself (``my_drafts``):
        drafts and prepared actions wait in My work for your confirm; nothing is sent or
        written by itself. Always your own; recorded on the audit log."""
        return backend.autopilot_drafts(who, body)

    @app.post("/api/autopilot/mode", response_model=m.AutopilotArea, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def autopilot_mode(body: m.AutopilotChoiceModeRequest,
                       who: Reader = Depends(reader)) -> m.AutopilotArea:
        """Set one category of your own work to off, confirm (prepared in full, one click
        of yours performs it) or auto (performed by itself only where your replay score
        earned it: 409 otherwise). Always your own; recorded on the audit log."""
        return backend.autopilot_mode(who, body)

    @app.post("/api/autopilot/conditions", response_model=m.AutopilotArea, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def autopilot_conditions(body: m.AutopilotConditionsRequest,
                             who: Reader = Depends(reader)) -> m.AutopilotArea:
        """Set your own limits on one category's auto: only these senders, these days,
        these hours (US Eastern), your own stricter bar. Limits only narrow auto."""
        return backend.autopilot_conditions(who, body)

    @app.post("/api/autopilot/items/{item_id}/always", response_model=m.AutopilotArea,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           403: {"model": m.ErrorResponse},
                                           404: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse},
                                           422: {"model": m.ErrorResponse}})
    def autopilot_always(item_id: str, body: m.AutopilotAlwaysRequest,
                         who: Reader = Depends(reader)) -> m.AutopilotArea:
        """Always do this: auto for this item's sender, or its whole category, where your
        replay score earned auto (409 otherwise). Money and unclear items still wait."""
        return backend.autopilot_always(who, item_id, body)

    @app.post("/api/autopilot/pause", response_model=m.AutopilotArea, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         409: {"model": m.ErrorResponse}})
    def autopilot_pause(body: m.AutopilotPauseRequest,
                        who: Reader = Depends(reader)) -> m.AutopilotArea:
        """Pause (or resume) everything you switched on, at once. Your own only."""
        return backend.autopilot_pause(who, body)

    @app.get("/api/autopilot/workflows/{workflow}", response_model=m.AutopilotWorkflowDetail,
             tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                          404: {"model": m.ErrorResponse}})
    def autopilot_workflow_detail(workflow: str,
                                  who: Reader = Depends(reader)) -> m.AutopilotWorkflowDetail:
        """One workflow: trigger, conditions, actions, gate, mode, per role its row, what it
        caught and missed, its history (owner). A reader outside its roles gets 404."""
        return backend.autopilot_workflow_detail(who, workflow)

    @app.put("/api/autopilot/workflows/{workflow}/mode",
             response_model=m.AutopilotWorkflowDetail, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                        404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
                        422: {"model": m.ErrorResponse}})
    def autopilot_set_mode(workflow: str, body: m.AutopilotModeRequest,
                           who: Reader = Depends(reader)) -> m.AutopilotWorkflowDetail:
        """Set a workflow's mode (owner only): off, draft, or auto with approval (after its
        fresh gate passed for the role). A mode this server lacks is refused (409)."""
        return backend.autopilot_set_mode(who, workflow, body)

    @app.post("/api/autopilot/workflows", response_model=m.AutopilotDraftKept,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           403: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse},
                                           422: {"model": m.ErrorResponse}})
    def autopilot_draft(body: m.AutopilotWorkflowDraft,
                        who: Reader = Depends(reader)) -> m.AutopilotDraftKept:
        """Keep a drafted workflow (owner only). It starts in Draft mode, never live."""
        return backend.autopilot_draft(who, body)

    @app.post("/api/autopilot/workflows/{workflow}/replay", response_model=m.AutopilotReplay,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           403: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse}})
    def autopilot_replay(workflow: str, body: m.AutopilotReplayRequest,
                         who: Reader = Depends(reader)) -> m.AutopilotReplay:
        """Try a workflow on past days: caught, missed and false alarms. Owner only; nothing
        is sent or written."""
        return backend.autopilot_replay(who, workflow, body)

    @app.get("/api/autopilot/catalog", response_model=m.AutopilotCatalog, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def autopilot_catalog(who: Reader = Depends(reader)) -> m.AutopilotCatalog:
        """The triggers, conditions and actions the workflow builder offers."""
        return backend.autopilot_catalog(who)

    @app.get("/api/autopilot/schedules", response_model=m.AutopilotSchedules,
             tags=["actions"], responses={401: {"model": m.ErrorResponse}})
    def autopilot_schedules(who: Reader = Depends(reader)) -> m.AutopilotSchedules:
        """The workflows that run on a schedule, as the reader may see them."""
        return backend.autopilot_schedules(who)

    @app.get("/api/autopilot/audit", response_model=m.AutopilotAudit, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def autopilot_audit(who: Reader = Depends(reader)) -> m.AutopilotAudit:
        """The write path's audit log, newest first, with undo where the system has one.
        Owner only (403 for every other reader)."""
        return backend.autopilot_audit(who)

    @app.post("/api/autopilot/audit/{key}/undo", response_model=m.AutopilotAudit,
              tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                           403: {"model": m.ErrorResponse},
                                           409: {"model": m.ErrorResponse}})
    def autopilot_undo(key: str, who: Reader = Depends(reader)) -> m.AutopilotAudit:
        """Undo a live action once through its recorded inverse. Owner only."""
        return backend.autopilot_undo(who, key)

    @app.get("/api/workload", response_model=m.Workload, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def workload(who: Reader = Depends(reader)) -> Any:
        """Open threads awaiting reply, open tasks and alerts per team; per person only
        your own and the teams the owner granted you. Counts only. Leadership only
        (``team_access``): 403 for anyone else."""
        if not team_access.is_leader(backend, who):
            return problem("team_leadership_only", 403)
        return backend.workload(who)

    @app.get("/api/team", response_model=m.TeamView, response_model_exclude_none=True,
             tags=["actions"], responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def team_view(who: Reader = Depends(reader)) -> Any:
        """Per person: activity in every captured system over 7 and 28 days, open work,
        median reply time, a daily trend and busiest hours. The owner and the named Team
        readers see everyone; every other reader only their own row. Each row carries a
        weekly tracker (done, received, closed, reply time, time saved) and their standing in
        their role as the model judged it when you asked (``panels``). Leadership only
        (``team_access``): 403 for anyone else."""
        if not team_access.is_leader(backend, who):
            return problem("team_leadership_only", 403)
        view = backend.team_view(who)
        if getattr(view, "state", None) != "ready" or not view.people:
            return view
        view = view.model_copy(deep=True)
        team_saved(view.people, who, everyone=view.scope == "everyone")
        # each person's standing in their role is the model's, when the reader asked
        # (``panel_answers``: Most output, Needs support); none until then
        from . import panel_answers
        non_shared = [p for p in view.people if not p.shared]
        placed, view.panels = panel_answers.standings(backend, who, non_shared)
        for p in view.people:
            p.standing = placed.get(p.key)
            p.standing_7 = None
        return view

    def team_saved(people: list, who: Reader, *, everyone: bool) -> None:
        """Time saved joined into the tracker per request (the work log moves faster than
        the snapshot); everyone's only for the owner (as /api/time-saved): a named Team
        reader sees everyone's activity but only their own time saved."""
        from .team_view import attach_saved
        alone = None if everyone and is_owner(who) else who.key
        try:
            found = wl.time_saved(work, reader=alone, weeks=4)
        except Exception:  # noqa: BLE001 - the page stands without the figure (None)
            found = None
        attach_saved(people, found, alone)

    @app.get("/api/team/{key}", response_model=m.TeamPersonDetail, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def team_person(key: str, who: Reader = Depends(reader)) -> Any:
        """One person's drill-down: each day of the last 28 across systems, who they work
        with most and their open items (marked items you cannot open stay withheld). 404 for
        a person you may not open. Leadership only (``team_access``): 403 for anyone else."""
        if not team_access.is_leader(backend, who):
            return problem("team_leadership_only", 403)
        found = backend.team_person(who, key).model_copy(deep=True)
        # only a person the reader may open reaches here (404 otherwise)
        team_saved([found.person], who, everyone=True)
        return found

    @app.get("/api/templates/answer-bank", response_model=m.DocList, tags=["templates"],
             responses={401: {"model": m.ErrorResponse}})
    def templates_answer_bank(question: Optional[str] = Query(None),
                              who: Reader = Depends(reader)) -> m.DocList:
        """The questionnaire answers we gave that any customer may get, as you may read
        them (read only), each with the document it came from; ranked against ``question``
        when given. An answer specific to one customer is on that customer's page."""
        with first_partial():
            return backend.answer_bank(who, question)

    @app.get("/api/workload/grants", response_model=m.WorkloadGrantSheet, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                        404: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}})
    def workload_grant_sheet(who: Reader = Depends(reader)) -> Any:
        """The owner's grant editor: each person the exclusion clears, their team and the
        teams they see per person. Owner only (403 for every other reader)."""
        if not team_access.is_leader(backend, who):
            return problem("team_leadership_only", 403)
        return backend.workload_grant_sheet(who)

    @app.post("/api/workload/grants", response_model=m.WorkloadGrants, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}})
    def assign_workload_grants(body: m.WorkloadGrants,
                               who: Reader = Depends(reader)) -> Any:
        """The owner assigns each person's team and the teams each manager sees per
        person (kept in the Workbench's own data directory). Entries for people the grant
        sheet never shows are kept as they are."""
        if not team_access.is_leader(backend, who):
            return problem("team_leadership_only", 403)
        return backend.assign_workload_grants(who, body)

    @app.get("/api/label-changes/{object_id:path}", response_model=m.LabelChanges,
             tags=["actions"], responses={401: {"model": m.ErrorResponse}})
    def label_changes(object_id: str, who: Reader = Depends(reader)) -> m.LabelChanges:
        """The item page's label and artwork section: changes requested, approved, done,
        stale or with no approval, from your own alert list."""
        return backend.label_changes(who, object_id)

    @app.get("/api/label-revisions/{object_id:path}", response_model=m.LabelRevisions,
             tags=["actions"], responses={401: {"model": m.ErrorResponse}})
    def label_revisions(object_id: str, who: Reader = Depends(reader)) -> m.LabelRevisions:
        """A record's label and artwork revision history: every revision of each file, who
        approved it and when, and on an order the superseded revisions it points at, from
        your own alert list."""
        return backend.label_revisions(who, object_id)

    @app.get("/api/record-pack/{object_type}/{object_id:path}", response_model=m.RecordPack,
             tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                          404: {"model": m.ErrorResponse}})
    def record_pack(object_type: str, object_id: str,
                    who: Reader = Depends(reader)) -> m.RecordPack:
        """The documents a customer or supplier usually asks for about this record (invoice,
        packing slip, BOL, COA, confirmation, ...), found in captured attachments,
        SharePoint and originals around it as you may read them, and a drafted reply.
        Nothing is sent: the draft goes through ``/api/actions/*`` and your confirm."""
        return backend.record_pack(who, object_type, object_id)

    @app.get("/api/alerts/{alert_id}/playbook", response_model=m.AlertPlaybook,
             tags=["actions"], responses={401: {"model": m.ErrorResponse},
                                          404: {"model": m.ErrorResponse}})
    def alert_playbook(alert_id: str = PathParam(min_length=1, max_length=200),
                       who: Reader = Depends(reader)) -> m.AlertPlaybook:
        """One alert's ready-to-use next steps, worded from its own cited sources as you
        read them: a drafted email to the supplier or customer, a Teams note to the record's
        owner, links to the record here and in its source system, the change to make in the
        source system yourself, and snooze / assign / mark handled. Nothing is sent or
        written: its actions go through ``/api/actions/*`` (card id = its ``id``) and your
        confirm."""
        return backend.alert_playbook(who, alert_id)

    @app.get("/api/brief/meetings", response_model=m.UpcomingMeetings, tags=["briefs"],
             responses={401: {"model": m.ErrorResponse}})
    def upcoming_meetings(who: Reader = Depends(reader)) -> m.UpcomingMeetings:
        """Calendar events in the next 14 days you may read, soonest first, each with the
        link to its meeting prep brief."""
        with first_partial():
            return backend.upcoming_meetings(who)

    @app.get("/api/labour", response_model=m.LabourPage, tags=["briefs"],
             responses={401: {"model": m.ErrorResponse}})
    def labour(weeks: int = Query(12, ge=0, le=1000, description="The last this many weeks "
                                  "(0: every week)"), who: Reader = Depends(reader)
               ) -> m.LabourPage:
        """Labour hours from the department time sheets: department and week totals of
        hours, overtime hours and headcount-days, the overtime trend and the overtime-spike
        alert (30% over a department's 8-week median). Hours only, never pay; no per-person
        figure; groups of fewer than 3 people are not shown. Only a reader granted hr or
        ops-management sees any figure (state not_granted otherwise). The last 12 weeks
        by default (``older`` says more are held; weeks=0 gives every week)."""
        return backend.labour(who, weeks)

    # the weekly review and the meeting prep brief: each one Ask answer, kept per person
    # (``preset_answers``: GET /api/brief/weekly, /api/brief/{type}/{id}, POST open, again)
    from . import preset_answers
    preset_answers.install(app, backend, reader)

    @app.get("/api/meetings/follow-up/{meeting_id}", response_model=m.MeetingFollowUp,
             tags=["briefs"], responses={401: {"model": m.ErrorResponse},
                                         404: {"model": m.ErrorResponse}})
    def meeting_follow_up(meeting_id: str, who: Reader = Depends(reader)) -> m.MeetingFollowUp:
        """A recorded meeting's follow-up: summary, decisions, action items with the work
        prepared for each (a draft to approve and send, a document pack, a write intent for
        the write desk, a proposed Planner task or an answer computed now) and their status.
        Only the meeting's organiser and attendees see it; an HR meeting needs the hr
        marking. Nothing is sent or written here."""
        if len(meeting_id) > 200:
            return problem("invalid_request", 422)
        return backend.meeting_follow_up(who, meeting_id)

    @app.get("/api/meetings/action-items", response_model=m.MyActionItems, tags=["briefs"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def my_action_items(person: Optional[str] = Query(None, max_length=200),
                        who: Reader = Depends(reader)) -> m.MyActionItems:
        """My action items from recorded meetings (``person``: another person's, shown only
        for meetings you organised), open and overdue first."""
        return backend.my_action_items(who, person)

    @app.post("/api/email-draft", response_model=m.EmailDraftPrepared, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}})
    def prepare_email_draft(body: m.EmailDraftRequest,
                            who: Reader = Depends(reader)) -> m.EmailDraftPrepared:
        """Draft an email for a brief or answer (with its chart attached as an Office file)
        for confirm-before-send through ``/api/actions/preview`` and ``/api/actions/confirm``.
        Email only; live send remains gated by ``PLX_ACTIONS_LIVE`` and ``PLX_ACTIONS_SENDERS``."""
        return backend.prepare_email_draft(who, body)

    @app.post("/api/actions/preview", response_model=m.ActionPreview, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def action_preview(body: m.ActionRequest, who: Reader = Depends(reader)
                       ) -> m.ActionPreview:
        """One action on one of your suggestion cards, as it would be done: the exact final
        payload (to, cc, subject, body, the message it replies to), the Graph request, the
        cited facts it still states, what blocks it and what a live send lacks. Nothing is
        done."""
        return backend.action_preview(who, body)

    @app.post("/api/actions/confirm", response_model=m.ActionResult, tags=["actions"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}})
    def action_confirm(body: m.ActionConfirm, who: Reader = Depends(reader)
                       ) -> m.ActionResult:
        """Do the action you previewed, as yourself, once per idempotency key; recorded in
        the append-only actions journal. A message goes from your own mailbox only when
        sending is enabled and permitted; otherwise it is recorded as a dry run that names
        what is missing."""
        try:
            card = backend._card(who, body.card_id)
        except Exception:  # noqa: BLE001 - the confirm below says why
            card = None
        result = backend.action_confirm(who, body)
        try:
            # the row this confirm ended on, kept by the desk: never a read of the whole
            # journal per confirm
            row = backend._desk().recorded(body.idempotency_key)
        except Exception:  # noqa: BLE001 - the log keeps what the result says
            row = None
        notes.action(who, result, row, card)
        return result

    @app.get("/api/actions/state", response_model=m.ActionStates, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def action_states(who: Reader = Depends(reader)) -> m.ActionStates:
        """Each of your cards' latest action by you (sent, dry run, failed, done, ...)."""
        return backend.action_states(who)

    @app.get("/api/actions/log", response_model=m.ActionsLog, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def actions_log(limit: int = Query(200, ge=1, le=1000),
                    who: Reader = Depends(reader)) -> m.ActionsLog:
        """Your confirmed actions, newest first, from the actions journal."""
        return backend.actions_log(who, limit)

    # ---- approve-to-write (operating.write_intents) ------------------------------------
    _wr = {401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
           404: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
           422: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}}

    @app.post("/api/writes", response_model=m.WriteIntentView, tags=["writes"], responses=_wr)
    def write_prepare(body: m.WritePrepare, who: Reader = Depends(reader)) -> m.WriteIntentView:
        """Record an exact entry for a business system (a BC purchase order, sales order,
        purchase order line change, vendor or customer note) with its precondition, reason
        and citations, as you. The same entry again returns the same intent. Nothing is
        written."""
        view = backend.write_prepare(who, body)
        notes.write(who, "prepared", view)
        return view

    @app.get("/api/entries/{entry_id}", response_model=m.EntryHold, tags=["writes"],
             responses=_wr)
    def entry_view(entry_id: str, who: Reader = Depends(reader)) -> m.EntryHold:
        """An order or PO you prepared that is held until its checks are settled: each
        value it needs, cited, confirmed by you or still a check with its suggestions."""
        return backend.entry_view(who, entry_id)

    @app.post("/api/entries/{entry_id}/confirm", response_model=m.EntryHold,
              tags=["writes"], responses=_wr)
    def entry_confirm(entry_id: str, body: m.EntryConfirm, who: Reader = Depends(reader)
                      ) -> m.EntryHold:
        """Enter or confirm one value of your held entry (recorded as yours, with when).
        Nothing is written to BC: with no check left the entry goes to the write desk,
        where a colleague who holds the write grant approves it."""
        return backend.entry_confirm(who, entry_id, body)

    @app.get("/api/writes", response_model=m.WriteIntentList, tags=["writes"], responses=_wr)
    def write_list(who: Reader = Depends(reader)) -> m.WriteIntentList:
        """The write entries you prepared or hold a write grant for, newest first."""
        return backend.write_list(who)

    @app.get("/api/writes/{intent_id}/preview", response_model=m.WritePreview,
             tags=["writes"], responses=_wr)
    def write_preview(intent_id: str, who: Reader = Depends(reader)) -> m.WritePreview:
        """The entry field by field against the record as read now (read-only), its
        warnings and refusals, the exact BC API v2.0 request and the undo note."""
        return backend.write_preview(who, intent_id)

    @app.post("/api/writes/{intent_id}/approve", response_model=m.WriteIntentView,
              tags=["writes"], responses=_wr)
    def write_approve(intent_id: str, body: m.WriteApprove, who: Reader = Depends(reader)
                      ) -> m.WriteIntentView:
        """Approve the entry you previewed: only with a write grant for its entity, never
        your own entry, cleared by the people exclusion, warnings acknowledged."""
        view = backend.write_approve(who, intent_id, body)
        notes.write(who, "approved", view)
        return view

    @app.post("/api/writes/{intent_id}/execute", response_model=m.WriteIntentView,
              tags=["writes"], responses=_wr)
    def write_execute(intent_id: str, body: m.WriteExecute, who: Reader = Depends(reader)
                      ) -> m.WriteIntentView:
        """Run an approved entry once per entry: today recorded as "would write" with the
        exact request; live writing is off."""
        view = backend.write_execute(who, intent_id, body)
        notes.write(who, "executed", view)
        return view

    # ---- watchlists and alert rules ----------------------------------------------------

    @app.get("/api/watch", response_model=m.Watchlist, tags=["watch"],
             responses={401: {"model": m.ErrorResponse}})
    def watchlist(who: Reader = Depends(reader)) -> m.Watchlist:
        """Your follows, your alert rules and your alerts (newest first), each alert shown
        only as far as your grant admits now. Kept in the Workbench, never in a source."""
        return backend.watchlist(who)

    @app.post("/api/watch/follow", response_model=m.WatchFollow, tags=["watch"],
              responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def watch_follow(body: m.WatchFollowRequest, who: Reader = Depends(reader)
                     ) -> m.WatchFollow:
        """Follow a record you can open: you are told when it or a record linked to it
        changes, and when a new record (a mail, a shipment, an invoice) is linked to it."""
        found = backend.watch_follow(who, body)
        notes.watch(who, "followed", found)
        return found

    @app.delete("/api/watch/follow/{object_id:path}", response_model=m.WatchFollow,
                tags=["watch"], responses={401: {"model": m.ErrorResponse}})
    def watch_unfollow(object_id: str = PathParam(min_length=1, max_length=2000),
                       who: Reader = Depends(reader)) -> m.WatchFollow:
        """Stop following a record."""
        found = backend.watch_unfollow(who, object_id)
        notes.watch(who, "unfollowed", found)
        return found

    @app.post("/api/watch/rules/compile", response_model=m.WatchRuleDraft, tags=["watch"],
              responses={401: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}})
    def watch_rule_compile(body: m.WatchRuleCompileRequest, who: Reader = Depends(reader)
                           ) -> m.WatchRuleDraft:
        """An alert rule in plain words, compiled into the restricted rule spec and shown
        back in plain words for you to confirm; nothing is kept. A rule the grammar cannot
        hold, or one over figures your markings do not cover, is refused with the reason."""
        return backend.watch_rule_compile(who, body)

    @app.post("/api/watch/rules", response_model=m.WatchRule, tags=["watch"],
              responses={401: {"model": m.ErrorResponse}, 409: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def watch_rule_create(body: m.WatchRuleRequest, who: Reader = Depends(reader)
                          ) -> m.WatchRule:
        """Keep the rule you were shown (its spec and digest), validated again."""
        found = backend.watch_rule_create(who, body)
        notes.watch(who, "rule_added", found)
        return found

    @app.delete("/api/watch/rules/{rule_id}", response_model=m.WatchRuleDeleted,
                tags=["watch"], responses={401: {"model": m.ErrorResponse},
                                           404: {"model": m.ErrorResponse}})
    def watch_rule_delete(rule_id: str = PathParam(min_length=1, max_length=40),
                          who: Reader = Depends(reader)) -> m.WatchRuleDeleted:
        """Delete one of your rules."""
        gone = backend.watch_rule_delete(who, rule_id)
        if gone.deleted:
            notes.watch(who, "rule_removed", {"rule_id": rule_id})
        return gone

    @app.post("/api/watch/alerts/read", response_model=m.WatchReadResult, tags=["watch"],
              responses={401: {"model": m.ErrorResponse}})
    def watch_read(body: m.WatchReadRequest, who: Reader = Depends(reader)
                   ) -> m.WatchReadResult:
        """Mark some of your alerts read."""
        read = backend.watch_read(who, body)
        notes.alerts_read(who, body.alert_ids, read.marked)
        return read

    @app.post("/api/briefing/seen", response_model=m.BriefingSeen, tags=["home"],
              responses={401: {"model": m.ErrorResponse}})
    def briefing_seen(who: Reader = Depends(reader)) -> m.BriefingSeen:
        """Mark your briefing seen now: the next "since your last visit" starts here."""
        if getattr(who.session, "canary", False):
            return m.BriefingSeen(ok=False)   # a service session marks nothing of anyone's
        return backend.briefing_seen(who)

    @app.post("/api/briefing/watcher/{item_id}", response_model=m.WatcherItemState,
              tags=["home"], responses={400: {"model": m.ErrorResponse},
                                        401: {"model": m.ErrorResponse},
                                        404: {"model": m.ErrorResponse}})
    def watcher_item_state(item_id: str, body: m.WatcherItemStateRequest,
                           who: Reader = Depends(reader)) -> m.WatcherItemState:
        """Dismiss or snooze one item the AI watcher flagged in your briefing (``open``
        undoes it). Only your own briefing changes; nothing is sent."""
        done = backend.watcher_item_state(who, item_id, body)
        notes.alert_state(who, done, body)
        return done

    @app.get("/api/object/{object_type}/{object_id:path}", response_model=m.ObjectPage,
             tags=["object"], responses={401: {"model": m.ErrorResponse},
                                         404: {"model": m.ErrorResponse}})
    def object_page(object_type: str, object_id: str,
                    quick: bool = Query(False, description="A first read without the "
                                        "checks (complete=false), shown while the full "
                                        "page is read"),
                    core: bool = Query(False, description="The record's own details "
                                       "only (core=true), served before the quick read; "
                                       "status 'reading' until that lands"),
                    who: Reader = Depends(reader)) -> Response:
        """One record's page. ``object_id``: the URL-encoded object id, or a business
        reference (e.g. a PO number) resolved within ``object_type``."""
        if len(object_type) > 60 or len(object_id) > 700 or not object_id:
            return problem("invalid_request", 422)
        try:
            with first_partial():
                if core:
                    page = _fast_core_from_held(backend, who, object_type, object_id)
                    if page is None:
                        page = backend.object_core(who, object_type, object_id)
                elif quick:
                    page = backend.object_page(who, object_type, object_id, quick=True)
                else:
                    page = backend.object_page(who, object_type, object_id)
        except RecordNotFound:   # only that: any other error is a logged 500
            return problem("not_found", 404)
        except PermissionError as exc:
            if str(exc).startswith("ontology_store_"):
                return problem("store_unavailable", 503)
            raise
        return JSONResponse(page.model_dump(mode="json"))

    @app.get("/api/explore/{object_type}/{object_id:path}", response_model=m.Explore,
             tags=["object"], responses={401: {"model": m.ErrorResponse},
                                         404: {"model": m.ErrorResponse}})
    def explore(object_type: str, object_id: str, who: Reader = Depends(reader)) -> Response:
        """The link explorer: a record's neighbours one hop out, grouped by kind of link,
        capped per kind, as this reader may see them. Walk on by asking for a neighbour.
        Not found reads the same as a record the reader cannot see."""
        if len(object_type) > 60 or len(object_id) > 700 or not object_id:
            return problem("invalid_request", 422)
        try:
            out = backend.explore(who, object_type, object_id)
        except RecordNotFound:   # only that: any other error is a logged 500
            return problem("not_found", 404)
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/history/{object_type}/{object_id:path}", response_model=m.RecordHistory,
             tags=["object"], responses={401: {"model": m.ErrorResponse},
                                         404: {"model": m.ErrorResponse},
                                         422: {"model": m.ErrorResponse}})
    def record_history(object_type: str, object_id: str,
                       cursor: Optional[str] = Query(None, min_length=1, max_length=512,
                                                     description="next_cursor of the page "
                                                     "before, for older changes"),
                       who: Reader = Depends(reader)) -> Response:
        """A record's History tab: every change to its values and links over time, newest
        first, each with when and which system wrote it, as this reader may read them (a
        value marked beyond them then or since is left out, and the page says some are).
        Not found reads the same as a record the reader cannot see."""
        if len(object_type) > 60 or len(object_id) > 700 or not object_id:
            return problem("invalid_request", 422)
        if object_type == "PurchaseOrder":
            # served from the store only (route_budgets.SERVES history:PurchaseOrder): never
            # computed here again (speed specs 9.3 V2)
            return problem("moved", 410, where="/api/page/history/")
        try:
            out = backend.record_history(who, object_type, object_id, cursor)
        except ValueError:
            return problem("invalid_request", 422)
        except RecordNotFound:   # only that: any other error is a logged 500
            return problem("not_found", 404)
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/as-of/{object_type}/{object_id:path}", response_model=m.RecordAsOf,
             tags=["object"], responses={401: {"model": m.ErrorResponse},
                                         404: {"model": m.ErrorResponse},
                                         422: {"model": m.ErrorResponse}})
    def record_as_of(object_type: str, object_id: str,
                     at: str = Query(..., min_length=10, max_length=40,
                                     pattern=r"^\d{4}-\d{2}-\d{2}([T ][0-9:.]+(Z|[+-]\d{2}:?\d{2}))?$",
                                     description="A date (its end) or an ISO time with zone"),
                     who: Reader = Depends(reader)) -> Response:
        """The record as the Workbench had recorded it at a time: its values and its links
        counted per kind, as this reader may read them. Not found reads the same as a
        record the reader cannot see, or one not yet recorded then."""
        if len(object_type) > 60 or len(object_id) > 700 or not object_id:
            return problem("invalid_request", 422)
        try:
            out = backend.record_as_of(who, object_type, object_id, at)
        except ValueError:
            return problem("invalid_request", 422)
        except RecordNotFound:   # only that: any other error is a logged 500
            return problem("not_found", 404)
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/object-section/{section}/{object_type}/{object_id:path}",
             response_model=m.ObjectSection, tags=["object"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def object_section(section: Literal["late", "people", "landed_cost", "trail", "margin",
                                        "knows", "documents", "formula"],
                       object_type: str, object_id: str,
                       who: Reader = Depends(reader)) -> Response:
        """One slow section of a record's page (late check, people, landed cost, how we
        know), read after its quick first read and merged into it. Not found reads the
        same as a record the reader cannot see."""
        if len(object_type) > 60 or len(object_id) > 700 or not object_id:
            return problem("invalid_request", 422)
        try:
            out = backend.object_section(who, object_type, object_id, section)
        except RecordNotFound:   # only that: any other error is a logged 500
            return problem("not_found", 404)
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/object-impact/{mode}/{object_type}/{object_id:path}",
             response_model=m.ImpactPanel, tags=["object"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def object_impact(mode: Literal["what_if", "why"], object_type: str, object_id: str,
                      change: Optional[Literal["delay", "out_of_stock", "customer_lost",
                                               "price_change"]] = None,
                      days: Optional[int] = Query(None, ge=1, le=365),
                      percent: Optional[str] = Query(None, pattern=r"^-?\d{1,4}(\.\d{1,2})?$"),
                      who: Reader = Depends(reader)) -> Response:
        """A record's Impact panel, read on demand: what a change (a delay of N days, out
        of stock, a customer lost, a price change) puts at risk downstream, or why an order
        is late or unprofitable. Not found reads the same as a record the reader cannot
        see; nothing is written."""
        if len(object_type) > 60 or len(object_id) > 700 or not object_id:
            return problem("invalid_request", 422)
        spec: Optional[dict[str, Any]] = None
        if mode == "what_if":
            kind = change or "delay"
            spec = {"kind": kind}
            if kind == "delay":
                spec["days"] = days or 7
            elif kind == "price_change":
                if percent is None:
                    return problem("invalid_request", 422)
                spec["percent"] = percent
        elif change is not None:
            return problem("invalid_request", 422)
        try:
            out = backend.object_impact(who, object_type, object_id, mode, spec)
        except RecordNotFound:   # only that: any other error is a logged 500
            return problem("not_found", 404)
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/source", response_model=m.SourceView, tags=["object"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def source(handle: str = Query(..., min_length=3, max_length=2000),
               text_offset: int = Query(0, ge=0, le=10_000_000),
               lines: bool = Query(False),
               who: Reader = Depends(reader)) -> Response:
        """A cited source as this reader may open it (a Source's open_url page reads it).
        ``lines``: a cited calculation's records one per line, not one per document."""
        try:
            # a cited calculation's statement is an Advanced reader's only (as Insights)
            view = (backend.source(who, handle, text_offset, advanced=ops_reader(who),
                                   by_line=lines)
                    if handle.startswith("sql://") else backend.source(who, handle, text_offset))
        except (LookupError, ValueError) as error:   # only a not-found: else a logged 500
            if not source_refused(error):
                raise
            return problem("not_found", 404)
        return JSONResponse(view.model_dump(mode="json"))

    @app.get("/api/files", response_model=m.FileList, tags=["search"],
             responses={401: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}})
    def files(q: str = Query("", max_length=200), record: str = Query("", max_length=2000),
              carrying: str = Query("", max_length=2000),
              cursor: str = Query("", max_length=12), limit: int = Query(25, ge=1, le=100),
              who: Reader = Depends(reader)) -> Response:
        """Files you may open (captured mail attachments and SharePoint files), newest first:
        those whose name or folder holds every word of ``q``, those linked to the record
        ``record`` (its handle), or the ones the record ``carrying`` (its handle) went out or
        came in as: mail attachments whose text holds its number, the record read through
        your door first. Each was checked for you by your own access before it is listed;
        ``next`` reads on (``operator_api.file_finder``)."""
        from . import file_finder
        if sum(bool(x.strip()) for x in (q, record, carrying)) != 1:
            return problem("invalid_request", 422)
        try:
            out = (file_finder.search(backend, who, q, cursor, limit) if q.strip()
                   else file_finder.for_record(backend, who, record.strip(), cursor, limit)
                   if record.strip()
                   else file_finder.for_document(backend, who, carrying.strip(), cursor, limit))
        except ValueError:
            return problem("invalid_request", 422)
        except file_finder.FinderUnavailable as exc:
            return problem("files_unavailable", 503)
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/files/original", tags=["search"], response_class=Response,
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        410: {"model": m.ErrorResponse}})
    def file_original(handle: str = Query(..., min_length=3, max_length=2000),
                      download: bool = Query(False),
                      who: Reader = Depends(reader)) -> Response:
        """The original of a mail attachment or SharePoint file your access opens now (the
        bytes as captured). Not one you may open reads as not found; one you may open whose
        original was not kept (only its text) is 410 ``original_not_held``. A PDF or image is
        shown inline unless ``download``; anything else is only ever a download."""
        from . import file_finder
        try:
            got = file_finder.original(backend, who, handle)
        except ValueError:
            return problem("not_found", 404)
        except LookupError as exc:
            if str(exc.args[0] if exc.args else "") == "original_not_held":
                return problem("original_not_held", 410)
            return problem("not_found", 404)
        name = got.name.replace('"', "").replace("\r", " ").replace("\n", " ")
        disposition = "inline" if got.inline and not download else "attachment"
        return Response(content=got.content, media_type=got.media_type, headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Cache-Control": "private, no-store"})

    @app.get("/api/source/records", response_model=m.SourceRecords, tags=["object"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def source_records(handle: str = Query(..., min_length=3, max_length=2000),
                       who: Reader = Depends(reader)) -> Response:
        """The records citing a source (the ones read from it and the ones linked to
        those), as this reader may read them. A source the reader cannot open is not
        found, as on ``/api/source``; a record they cannot read is left out."""
        try:
            out = backend.source_records(who, handle)
        except (LookupError, ValueError) as error:   # only a not-found: else a logged 500
            if not source_refused(error):
                raise
            return problem("not_found", 404)
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/files/pages", response_model=m.FilePages, tags=["search"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        422: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}})
    def file_pages_count(handle: str = Query(..., min_length=3, max_length=2000),
                         who: Reader = Depends(reader)) -> Response:
        """A file your access opens now (one the Ask made for you, ``file:<id>``; a mail
        attachment or SharePoint file) as its pages, as Word, PowerPoint, Excel or a PDF
        reader prints it (``file_pages``): how many and the page size. Not one you may
        open reads as not found."""
        from . import file_pages
        try:
            name, data = file_pages.opened(backend, who, handle)
            got = file_pages.pages(name, data)
        except LookupError:   # a refusal (FilePagesRefused) is said by the UserFacing handler
            return problem("not_found", 404)
        out = m.FilePages(handle=handle, name=name, kind=file_pages.ext(name),
                          pages=got["pages"], width_pt=got.get("width_pt"),
                          height_pt=got.get("height_pt"))
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "private, no-store"})

    @app.get("/api/files/pages/{page}", tags=["search"], response_class=Response,
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        503: {"model": m.ErrorResponse}})
    def file_pages_image(page: int = PathParam(..., ge=1, le=1_000_000),
                         handle: str = Query(..., min_length=3, max_length=2000),
                         dpi: int = Query(110, ge=48, le=288),
                         who: Reader = Depends(reader)) -> Response:
        """Page ``page`` of that file drawn as an image at ``dpi`` (the viewer's zoom).
        Not one you may open, or no such page, reads as not found."""
        from . import file_pages
        try:
            name, data = file_pages.opened(backend, who, handle)
            png, drawn = file_pages.page_png(name, data, page, dpi)
        except LookupError:   # a refusal (FilePagesRefused) is said by the UserFacing handler
            return problem("not_found", 404)
        said = {"X-Plx-Dpi": str(drawn)}
        if drawn < dpi:
            said["X-Plx-Dpi-Note"] = (f"This page is large: drawn at {drawn} dpi, not the "
                                      f"{dpi} asked, to stay within the size this view draws.")
        return Response(content=png, media_type="image/png", headers={
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store", **said})

    @app.get("/api/files/grid", response_model=m.WorkbookGrid, tags=["search"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        422: {"model": m.ErrorResponse}})
    def file_grid(handle: str = Query(..., min_length=3, max_length=2000),
                  who: Reader = Depends(reader)) -> Response:
        """A workbook your access opens now laid out as Excel shows it (every sheet, cell,
        format, fill, border, merged cell, frozen pane and chart; ``operating.xlsx_grid``).
        Not one you may open reads as not found."""
        from . import file_pages
        try:
            name, data = file_pages.opened(backend, who, handle)
            got = file_pages.grid(name, data)
        except LookupError:   # a refusal (FilePagesRefused) is said by the UserFacing handler
            return problem("not_found", 404)
        out = m.WorkbookGrid(handle=handle, **got)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "private, no-store"})

    @app.get("/api/files/grid/rows", response_model=m.GridRows, tags=["search"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        422: {"model": m.ErrorResponse}})
    def file_grid_rows(handle: str = Query(..., min_length=3, max_length=2000),
                       sheet: int = Query(..., ge=0, le=100_000),
                       start: int = Query(..., ge=0), end: int = Query(..., ge=1),
                       who: Reader = Depends(reader)) -> Response:
        """Rows ``start`` to ``end`` (exclusive) of a sheet of that workbook: every row of
        a sheet is reachable this way, window by window."""
        from . import file_pages
        try:
            name, data = file_pages.opened(backend, who, handle)
            got = file_pages.grid_rows(name, data, sheet, start, end)
        except LookupError:
            return problem("not_found", 404)
        return JSONResponse(m.GridRows(**got).model_dump(mode="json"),
                            headers={"Cache-Control": "private, no-store"})

    sheet_api.register(app, backend, reader)   # the editable grid (/api/files/sheet)
    doc_api.register(app, backend, reader)     # the document editor (/api/files/doc)

    @app.post("/api/feedback", response_model=m.FeedbackResponse, tags=["feedback"],
              responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def feedback(body: m.FeedbackRequest, who: Reader = Depends(reader)) -> Response:
        """Rate an answer you were given: up or down, what was wrong, the claims that were
        wrong and the right answer, kept as you saw the answer. The rating and its record
        are one write: when either fails, neither is kept."""
        try:
            entry, out = fb.record_answer(feedback_store, backend, who, body,
                                          then=lambda: backend.feedback(who, body))
        except RecordNotFound:   # not an answer given to this reader; else a logged 500
            return problem("not_found", 404)
        notes.answer_rated(who, body, entry)
        # a correction (rated down with the right answer or what was wrong) becomes a
        # candidate note in the data notebook; a failure is logged and the response says
        # where it was kept (``stored_in``), never a silent miss
        note_id = None
        try:
            made = notebook.from_correction(backend, who, entry)
            note_id = made["id"] if made else None
        except Exception as error:  # noqa: BLE001 - the rating is kept; the note is said missing
            log.warning("notebook: the correction %s was not kept as a note (%s)",
                        entry.get("id"), type(error).__name__)
        if body.rating == 1:
            from . import measure_candidates_api as mc_api
            mc_api.capture_from_accepted_answer(
                candidate_store, backend, who, body.answer_id,
                (entry.get("context") or {}).get("markings"))
        out = out.model_copy(update={
            "feedback_id": entry["id"], "note_id": note_id,
            "stored_in": [*out.stored_in, "feedback_store", *(["notebook"] if note_id else [])]})
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/notebook", response_model=m.NotebookList, tags=["feedback"],
             responses={401: {"model": m.ErrorResponse}})
    def notebook_list(query: Optional[str] = Query(None, max_length=2000),
                      who: Reader = Depends(reader)) -> Response:
        """The company's data notebook as you may read it: every note whose words match
        ``query`` (none: every note), with its evidence, status and checks."""
        got = notebook.readable(backend, who, query)
        return JSONResponse(m.NotebookList(notes=[m.NotebookNote(**n) for n in got],
                                           total=len(got)).model_dump(mode="json"))

    @app.post("/api/notebook", response_model=m.NotebookNote, tags=["feedback"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def notebook_add(body: m.NotebookAddRequest, who: Reader = Depends(reader)) -> Response:
        """Add a note in plain words (the owner, from Admin): kept with you as its writer, a
        candidate until someone else confirms it (your own check does not count)."""
        if notebook.read_only(who):
            return problem("notebook_read_only", 403)
        if not is_owner(who):
            return problem("forbidden", 403)
        try:
            note = notebook.from_person(backend, who, body.text,
                                        readable_by_all=body.readable_by_all)
        except notebook.NoteRefused as refused:
            return JSONResponse({"error": {"code": "refused", "message": str(refused)}},
                                status_code=422, headers={"Cache-Control": "no-store"})
        return JSONResponse(m.NotebookNote(**notebook.readable_note(backend, who, note["id"]))
                            .model_dump(mode="json"))

    @app.post("/api/notebook/{note_id}/check", response_model=m.NotebookNote, tags=["feedback"],
              responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}})
    def notebook_check(note_id: str, body: m.NotebookCheckRequest,
                       who: Reader = Depends(reader)) -> Response:
        """Say whether a note holds: a person other than its writer agreeing confirms it;
        saying it does not hold disputes it. A note you may not read is not found."""
        if notebook.read_only(who):
            return problem("notebook_read_only", 403)
        try:
            notebook.readable_note(backend, who, note_id)
        except RecordNotFound:
            return problem("not_found", 404)
        guard = fb.exclusion()
        by = fb._who(who, guard)
        store = notebook.store_for(backend)
        said = fb.clean(body.said, guard, notebook.MAX_TEXT)
        oid = notebook.reader_oid(who)
        checked = store.check(note_id, kind="person", holds=body.holds, by=who.key,
                              by_name=by["reader_name"], said=said, by_oid=oid)
        # a person saying a note about them does not hold, in their own words: their
        # correction is kept as their word and outranks the note
        if checked.get("about") and checked["about"] == oid and not body.holds and said:
            store.correct(oid, text=said, by=who.key, by_name=by["reader_name"],
                          replaces=[note_id])
        shown = notebook.readable_note(backend, who, note_id)
        return JSONResponse(m.NotebookNote(**shown, counted=checked["counted"])
                            .model_dump(mode="json"))

    @app.post("/api/feedback/item", response_model=m.FeedbackResponse, tags=["feedback"],
              responses={401: {"model": m.ErrorResponse}})
    def feedback_item(body: m.ItemFeedbackRequest, who: Reader = Depends(reader)) -> Response:
        """A briefing or alert item: useful, not useful or wrong. Not useful or wrong
        suppresses it in your briefing (the AI watcher's and the proactive engine's)."""
        entry = fb.record_item(feedback_store, backend, who, body)
        notes.item_rated(who, body)
        return JSONResponse(m.FeedbackResponse(ok=True, feedback_id=entry["id"],
                                               stored_in=["feedback_store"]).model_dump())

    @app.post("/api/feedback/note", response_model=m.FeedbackResponse, tags=["feedback"],
              responses={401: {"model": m.ErrorResponse}})
    def feedback_note(body: m.NoteFeedbackRequest, who: Reader = Depends(reader)) -> Response:
        """A note on a page, a record, a list, the app itself or anything else: general
        feedback needs only the note; a page or record is attached when sent."""
        entry = fb.record_note(feedback_store, backend, who, body, work=work)
        notes.note(who, body, entry)
        return JSONResponse(m.FeedbackResponse(ok=True, feedback_id=entry["id"],
                                               stored_in=["feedback_store"]).model_dump())

    @app.get("/api/feedback", response_model=m.FeedbackList, tags=["feedback"],
             responses={401: {"model": m.ErrorResponse}})
    def feedback_list(kind: Optional[m.FeedbackKind] = None,
                      page: Optional[str] = Query(None, max_length=300),
                      status: Optional[m.FeedbackStatus] = None,
                      order: Literal["newest", "oldest"] = "newest",
                      offset: int = Query(0, ge=0, le=100_000),
                      limit: int = Query(50, ge=1, le=200),
                      who: Reader = Depends(reader)) -> Response:
        """Your feedback, newest first; the owner and the admins see every reader's (an
        admin who is not the owner reads another reader's answer as their own markings
        allow)."""
        admin = fb.is_admin(who)
        rows, total, counts = feedback_store.list(
            reader=None if admin else who.key, kind=kind, page=page, status=status,
            oldest_first=order == "oldest", limit=limit, offset=offset)
        viewer = fb.Viewer(backend, who, rows)
        out = m.FeedbackList(all_readers=admin, total=total, offset=offset, counts=counts,
                             entries=[_feedback_entry(viewer.entry(r), who, admin)
                                      for r in rows])
        return JSONResponse(out.model_dump(mode="json"))

    @app.get("/api/answers/gaps", response_model=m.GapList, tags=["feedback"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def answer_gaps(who: Reader = Depends(reader)) -> Response:
        """What Ask and Genie were asked that no view or measure defines, with how many times
        (the owner and the admins)."""
        if not fb.is_admin(who):
            return problem("forbidden", 403)
        from operating import gap_list
        p = gap_list.path()
        if p is None:
            out = m.GapList(on=False, gaps=[], open=0, available=False)
            return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
        if not gap_list.readable(p):
            out = m.GapList(on=False, gaps=[], open=0, available=False)
            return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
        try:
            raw_counts = gap_list.counts()
        except (PermissionError, OSError):
            out = m.GapList(on=False, gaps=[], open=0, available=False)
            return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
        gaps = [m.GapRow(**g, defined=gap_list.defined(g["kind"], g["name"]))
                for g in raw_counts]
        out = m.GapList(on=True, gaps=gaps,
                        open=sum(1 for g in gaps if not g.defined),
                        available=True)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.get("/api/answers/observed", response_model=m.AskObserved, tags=["feedback"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def answers_observed(who: Reader = Depends(reader)) -> Response:
        """How the Ask has been doing: per day the answers, failures, time and steps, and every
        failed question (the owner and the admins; the question text and the error text only for the owner)."""
        if not fb.is_admin(who):
            return problem("forbidden", 403)
        got = work.observed()
        if got is None:
            out = m.AskObserved(available=False, days=[], failures=[])
        else:
            from .feedback import owner_open
            owner = bool(owner_open(getattr(who, "session", None)))
            out = m.AskObserved(available=True, days=[m.AskDay(**d) for d in got["days"]],
                                failures=[m.AskFailure(at=f["at"], error=f["error"] if owner else None,
                                                       question=f["question"] if owner else None)
                                          for f in got["failures"]])
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.post("/api/feedback/{feedback_id}/status", response_model=m.FeedbackEntry,
              tags=["feedback"], responses={401: {"model": m.ErrorResponse},
                                            403: {"model": m.ErrorResponse},
                                            404: {"model": m.ErrorResponse}})
    def feedback_status(feedback_id: str, body: m.FeedbackStatusRequest,
                        who: Reader = Depends(reader)) -> Response:
        """Triage (the owner and the admins): new, accepted, fixed or won't fix."""
        if not fb.is_admin(who):
            return problem("forbidden", 403)
        try:
            row = feedback_store.set_status(feedback_id, body.status, who.display_name)
        except RecordNotFound:   # only that: any other error is a logged 500
            return problem("not_found", 404)
        shown = fb.Viewer(backend, who, [row]).entry(row)
        return JSONResponse(_feedback_entry(shown, who, True).model_dump(mode="json"))

    # ---- candidate business measure definitions --------------------------------------

    @app.get("/api/measures/candidates", response_model=m.MeasureCandidateList,
             tags=["measures"], responses={401: {"model": m.ErrorResponse},
                                           403: {"model": m.ErrorResponse}})
    def measure_candidates_list(
        status: Optional[m.MeasureCandidateStatus] = None,
        who: Reader = Depends(reader),
    ) -> Response:
        """Candidate measure definitions captured from accepted answers, saved charts, or
        direct proposals (no silent cap; respects per-reader exclusion and masking)."""
        if getattr(getattr(who, "session", None), "view_as", False):
            raise UserFacing("view_as_refused", va.READ_ONLY, 403)
        from . import measure_candidates_api as mc_api
        owner = is_owner(who)
        admin = fb.is_admin(who)
        all_rows, _ = candidate_store.list(status=None)
        visible_all = mc_api.present_candidates(
            all_rows, backend=backend, reader=who, owner=owner, admin=admin)
        counts = {s: 0 for s in _mc_mod.CANDIDATE_STATES}
        for item in visible_all:
            counts[item.status] = counts.get(item.status, 0) + 1
        shown = [item for item in visible_all if status is None or item.status == status]
        out = m.MeasureCandidateList(
            can_review=owner, total=len(shown), counts=counts, candidates=shown)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.post("/api/measures/candidates", response_model=m.MeasureCandidate,
              tags=["measures"], responses={401: {"model": m.ErrorResponse},
                                            403: {"model": m.ErrorResponse},
                                            404: {"model": m.ErrorResponse},
                                            422: {"model": m.ErrorResponse}})
    def measure_candidates_propose(
        body: m.MeasureCandidatePropose,
        who: Reader = Depends(reader),
    ) -> Response:
        """Propose or capture a candidate shared measure definition from SQL, a saved chart,
        or an accepted Ask answer."""
        if getattr(getattr(who, "session", None), "view_as", False):
            raise UserFacing("view_as_refused", va.READ_ONLY, 403)
        from . import measure_candidates_api as mc_api
        sql = (body.sql or "").strip()
        title = (body.title or "").strip()
        question = (body.question or "").strip()
        source_kind = body.source_kind
        source_ref = (body.source_ref or "").strip()
        markings = fb.served_markings(backend, who)

        if not sql and body.insight_id:
            store = backend.insight_store() if hasattr(backend, "insight_store") else None
            spec = store.get(who.key, body.insight_id) if store is not None else None
            if spec is None:
                return problem("not_found", 404)
            sql = spec.sql
            title = title or spec.title
            question = question or spec.question
            source_kind = "saved_tile"
            source_ref = source_ref or spec.id
        elif not sql and body.answer_id:
            try:
                kept = backend.answer_context(who, body.answer_id)
            except RecordNotFound:
                return problem("not_found", 404)
            queries = [q for q in (kept.get("queries") or ()) if isinstance(q, Mapping) and q.get("sql")]
            chosen = next((q for q in queries if not q.get("measure_id")), queries[0] if queries else None)
            if chosen is None:
                raise UserFacing("invalid_request", "That answer did not run a SQL query to propose.", 422)
            sql = str(chosen["sql"])
            title = title or str(chosen.get("title") or "")
            question = question or str(kept.get("question") or "")
            source_kind = "accepted_answer"
            source_ref = source_ref or body.answer_id
            kept_markings = kept.get("markings")
            if kept_markings is None or markings is None:
                markings = None
            else:
                markings = sorted((set(kept_markings) | set(markings)) & set(fb.SENSITIVE))

        if not sql:
            raise UserFacing("invalid_request", "Send a SQL statement, a saved chart id, or an answer id.", 422)

        guard = fb.exclusion()
        hidden = fb.reader_excluded(who, guard)
        try:
            row = candidate_store.capture(
                sql=sql,
                source_kind=source_kind,
                title=title,
                question=question,
                source_ref=source_ref,
                name=(body.name or "").strip(),
                description=(body.description or "").strip(),
                owner=(body.owner or "").strip(),
                proposer_key=who.key,
                proposer_name=None if hidden else who.display_name,
                proposer_hidden=hidden,
                markings=markings,
                guard=guard,
            )
        except _mc_mod.CandidateError as exc:
            raise UserFacing(exc.code, exc.message, exc.status) from None
        presented = mc_api.present_candidates(
            [row], backend=backend, reader=who, owner=is_owner(who), admin=fb.is_admin(who), guard=guard)
        if not presented:
            safe_row = m.MeasureCandidate(
                id=str(row["id"]),
                signature=str(row["signature"]),
                status=row["status"],
                source_kind=row["source_kind"],
                usage_count=int(row.get("usage_count") or 1),
                first_seen_at=str(row["first_seen_at"]),
                last_seen_at=str(row["last_seen_at"]),
                proposed_id="withheld",
                proposed_name="Existing candidate definition",
                proposed_description=None,
                proposed_owner="Company",
                proposed_unit=str(row.get("proposed_unit") or "number"),
                proposed_grain=str(row.get("proposed_grain") or "row"),
                withheld=["pending"],
            )
            return JSONResponse(safe_row.model_dump(mode="json"))
        return JSONResponse(presented[0].model_dump(mode="json"))

    @app.post("/api/measures/candidates/{candidate_id}/approve",
              response_model=m.MeasureCandidate, tags=["measures"],
              responses={401: {"model": m.ErrorResponse},
                         403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse},
                         409: {"model": m.ErrorResponse},
                         422: {"model": m.ErrorResponse}})
    def measure_candidates_approve(
        candidate_id: str,
        body: Optional[m.MeasureCandidateApprove] = None,
        who: Reader = Depends(reader),
    ) -> Response:
        """Owner-only: promote a candidate into the live governed measure overlay."""
        if getattr(getattr(who, "session", None), "view_as", False):
            raise UserFacing("view_as_refused", va.READ_ONLY, 403)
        if not is_owner(who):
            return problem("forbidden", 403)
        from . import measure_candidates_api as mc_api
        guard = fb.exclusion()
        edits = body.model_dump(exclude_none=True) if body is not None else None
        try:
            row = candidate_store.approve(
                candidate_id,
                reviewer_name=who.display_name,
                edits=edits,
                guard=guard,
            )
        except _mc_mod.CandidateError as exc:
            raise UserFacing(exc.code, exc.message, exc.status) from None
        presented = mc_api.present_candidates(
            [row], backend=backend, reader=who, owner=True, admin=True, guard=guard)
        return JSONResponse(presented[0].model_dump(mode="json"))

    @app.post("/api/measures/candidates/{candidate_id}/dismiss",
              response_model=m.MeasureCandidate, tags=["measures"],
              responses={401: {"model": m.ErrorResponse},
                         403: {"model": m.ErrorResponse},
                         404: {"model": m.ErrorResponse}})
    def measure_candidates_dismiss(
        candidate_id: str,
        body: Optional[m.MeasureCandidateDismiss] = None,
        who: Reader = Depends(reader),
    ) -> Response:
        """Owner-only: dismiss a candidate definition from the review queue."""
        if getattr(getattr(who, "session", None), "view_as", False):
            raise UserFacing("view_as_refused", va.READ_ONLY, 403)
        if not is_owner(who):
            return problem("forbidden", 403)
        from . import measure_candidates_api as mc_api
        guard = fb.exclusion()
        try:
            row = candidate_store.dismiss(
                candidate_id,
                reviewer_name=who.display_name,
                reason=body.reason if body is not None else None,
                guard=guard,
            )
        except _mc_mod.CandidateError as exc:
            raise UserFacing(exc.code, exc.message, exc.status) from None
        presented = mc_api.present_candidates(
            [row], backend=backend, reader=who, owner=True, admin=True, guard=guard)
        return JSONResponse(presented[0].model_dump(mode="json"))

    # ---- the work log ---------------------------------------------------------------

    def _work_event(row: dict, who: Reader, everyone: bool) -> m.WorkLogEvent:
        mine = row["reader"] == who.key
        return m.WorkLogEvent(
            mine=mine, reader_name=row.get("reader_name") if everyone else None,
            **{k: row[k] for k in ("seq", "at", "kind", "verb", "title", "thread", "source",
                                   "source_id", "records", "people", "thread_name",
                                   "pinned", "case_id", "loop")})

    @app.get("/api/memory", response_model=m.MemoryItems, tags=["work-log"],
             responses={401: {"model": m.ErrorResponse}})
    def memory_items(who: Reader = Depends(reader)) -> Response:
        """What the Workbench remembers about you and uses in every answer: your standing
        instructions, preferences, open commitments and facts, newest first. Only yours
        (the owner too sees only their own)."""
        store = getattr(backend, "memory", None)
        if store is None or getattr(who.session, "view_as", False):
            out = m.MemoryItems(items=[], available=False)
        else:
            try:
                decide = getattr(backend, "_memory_decide", None)
                rows = store.items(who, decide=decide(who, wait=True) if decide else None)
                out = m.MemoryItems(available=store._reading(who) is not None,
                                    items=[_memory_item(r) for r in rows])
            except Exception as error:  # noqa: BLE001 - unreadable now: said, never guessed
                logging.getLogger("operator_api.memory").warning(
                    "memory list failed: %s", type(error).__name__)
                out = m.MemoryItems(items=[], available=False)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    people_kept: dict[str, tuple[Any, float, Any]] = {}
    people_lock = threading.Lock()

    def _people_of(mail: tuple, oid: str) -> Any:
        """``my_people.people_and_threads`` of the reader's mail read, worked out once per
        read of their mail (the same kept read: ``HISTORY``) for PEOPLE_SECONDS: 10-12 s a
        request for a staff mailbox on the 11-18 walk, on every Home."""
        from operating import my_people
        now = time.monotonic()
        with people_lock:
            hit = people_kept.get(oid)
        if hit is not None and hit[0] is mail and now - hit[1] <= PEOPLE_SECONDS:
            return hit[2]
        found = my_people.people_and_threads(mail[0], oid, mail[1],
                                             now=datetime.now(timezone.utc),
                                             finance=mem.finance_text)
        with people_lock:
            people_kept[oid] = (mail, now, found)
            if len(people_kept) > 256:
                people_kept.pop(next(iter(people_kept)))
        return found

    @app.get("/api/memory/people", response_model=m.MemoryPeople, tags=["work-log"],
             responses={401: {"model": m.ErrorResponse}})
    def memory_people(who: Reader = Depends(reader)) -> Response:
        """The people you work with most and your conversations going (whose turn it is),
        read from your own mailbox for the last 90 days; nothing stored. Only yours."""
        from operating import my_people
        out = m.MemoryPeople(available=False)
        mail_of = getattr(backend, "_assist_mail", None)
        oid = str(getattr(who.session, "subject_oid", "") or "").lower()
        if mail_of is not None and oid and not getattr(who.session, "view_as", False):
            try:
                # never held on a cold mailbox: the read runs in the background and the
                # page asks again while ``reading`` (a pool thread waits 1 s at most)
                mail = mail_of(who, 1.0)
                reading = getattr(backend, "_assist_mail_reading", None)
                if mail is None and callable(reading) and reading(who):
                    return JSONResponse(m.MemoryPeople(available=False, reading=True)
                                        .model_dump(mode="json"),
                                        headers={"Cache-Control": "no-store"})
                found = None if mail is None else _people_of(mail, oid)
                if found is not None:
                    out = m.MemoryPeople(
                        available=True, threads=[m.MemoryThread(**t) for t in found["threads"]],
                        people=[m.MemoryPerson(name=my_people.label(p["address"]), **p)
                                for p in found["people"]])
            except Exception as error:  # noqa: BLE001 - unreadable now: said, never guessed
                logging.getLogger("operator_api.memory").warning(
                    "memory people failed: %s", type(error).__name__)
                out = m.MemoryPeople(available=False)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    def _memory_item(row: Mapping[str, Any]) -> m.MemoryItem:
        from .assistant_tools import autopilot_effect
        due = mem.due_of(row["text"], row["at"]) if row["kind"] == "commitment" else None
        rules = autopilot_effect(row["text"]) if row["kind"] in ("instruction",
                                                                 "preference") else []
        return m.MemoryItem(due=due, autopilot=rules, **{
            k: row[k] for k in m.MemoryItem.model_fields if k not in ("due", "autopilot")})

    def _memory_saved(who: Reader, body: m.MemorySave, replaces: Optional[int]) -> Response:
        store = getattr(backend, "memory", None)
        if store is None:
            raise UserFacing("memory_refused", mem.WRITE_REFUSED["unavailable"], 503)
        kept, why = store.write(who, kind=body.kind, text=body.text, replaces=replaces,
                                records=body.records)
        if kept is None:
            if why == "not_found":
                return problem("not_found", 404)
            raise UserFacing("memory_refused", mem.WRITE_REFUSED.get(why, why or ""),
                             503 if why == "unavailable" else 422)
        decide = getattr(backend, "_memory_decide", None)
        rows = [r for r in store.items(who, decide=decide(who, wait=True) if decide else None)
                if r["id"] == kept]
        if not rows:   # kept, but not openable to this reader now (it cites a source)
            raise UserFacing("memory_refused", mem.WRITE_REFUSED["unavailable"], 503)
        item = _memory_item(rows[0])
        from . import simple_ask
        simple_ask.WARM.note_memory_changed()
        return JSONResponse(item.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.post("/api/memory", response_model=m.MemoryItem, tags=["work-log"],
              responses={401: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse},
                         503: {"model": m.ErrorResponse}})
    def memory_write(body: m.MemorySave, who: Reader = Depends(reader)) -> Response:
        """Tell the Workbench something to remember in your own words: a standing
        instruction, a preference, a commitment or a fact. Used in every answer of yours,
        never anyone else's. Pay and finance, and anything naming someone the Workbench
        leaves out, are refused."""
        return _memory_saved(who, body, None)

    @app.put("/api/memory/{item_id}", response_model=m.MemoryItem, tags=["work-log"],
             responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
                        422: {"model": m.ErrorResponse}, 503: {"model": m.ErrorResponse}})
    def memory_correct(body: m.MemorySave, item_id: int = PathParam(ge=1),
                       who: Reader = Depends(reader)) -> Response:
        """Correct one of your items in your own words: the new text replaces it, and
        nothing the Workbench learns later writes over it. Another person's reads as not
        found."""
        return _memory_saved(who, body, item_id)

    @app.post("/api/memory/{item_id}/done", response_model=m.MemoryForgotten,
              tags=["work-log"],
              responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def memory_done(item_id: int = PathParam(ge=1), who: Reader = Depends(reader)) -> Response:
        """Mark one of your commitments done: it leaves Today and your memory, and your
        memory log keeps that it was done. Another person's reads as not found."""
        store = getattr(backend, "memory", None)
        if store is None or getattr(who.session, "view_as", False) \
                or not store.done(who, item_id):
            return problem("not_found", 404)
        from . import simple_ask
        simple_ask.WARM.note_memory_changed()
        return JSONResponse(m.MemoryForgotten(forgotten=True).model_dump(mode="json"))

    @app.delete("/api/memory/{item_id}", response_model=m.MemoryForgotten, tags=["work-log"],
                responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def memory_forget(item_id: int = PathParam(ge=1), who: Reader = Depends(reader)) -> Response:
        """Delete one thing the Workbench remembers about you; it is not used again. Only
        your own (another person's reads as not found)."""
        store = getattr(backend, "memory", None)
        if store is None or getattr(who.session, "view_as", False) \
                or not store.forget(who, item_id):
            return problem("not_found", 404)
        from . import simple_ask
        simple_ask.WARM.note_memory_changed()
        return JSONResponse(m.MemoryForgotten(forgotten=True).model_dump(mode="json"))

    @app.get("/api/work-log", response_model=m.WorkLogPage, tags=["work-log"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def work_log(q: Optional[str] = Query(None, max_length=200),
                 kind: Optional[m.WorkLogKind] = None,
                 record: Optional[str] = Query(None, max_length=700),
                 thread: Optional[str] = Query(None, max_length=420),
                 since: Optional[str] = Query(None, max_length=40),
                 until: Optional[str] = Query(None, max_length=40),
                 case_id: Optional[str] = Query(None, max_length=120),
                 pinned: bool = False, waiting: bool = False,
                 everyone: bool = Query(False, description="The owner only: every person's."),
                 offset: int = Query(0, ge=0, le=100_000), limit: int = Query(50, ge=1, le=200),
                 who: Reader = Depends(reader)) -> Response:
        """Your work log, newest first: what you asked, read, dismissed, approved, sent,
        noted, saved and watched, with the records and people involved. Search with ``q``;
        ``record`` is the record page's section; ``waiting``: your sent messages still
        open. The owner may read everyone's (``everyone``)."""
        if everyone and not is_owner(who):
            return problem("forbidden", 403)
        rows, total = work.events(reader=None if everyone else who.key, q=q, kind=kind,
                                  record=record, thread=thread, since=since, until=until,
                                  case_id=case_id, pinned=pinned, open_loops=waiting,
                                  limit=limit, offset=offset)
        out = m.WorkLogPage(events=[_work_event(r, who, everyone) for r in rows],
                            total=total, offset=offset, all_readers=everyone)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.get("/api/work-log/autopilot-days", response_model=m.AutopilotScorecard,
             tags=["work-log"], responses={401: {"model": m.ErrorResponse}})
    def autopilot_days(days: int = Query(14, ge=1, le=60),
                       who: Reader = Depends(reader)) -> m.AutopilotScorecard:
        """Your autopilot scorecard per day from your own work log: items prepared for
        you, accepted, edited and rejected. Yours only."""
        found = wl.autopilot_days(work, reader=who.key, days=days)
        if found is None:
            return m.AutopilotScorecard(available=False)
        return m.AutopilotScorecard(available=True,
                                    days=[m.AutopilotScoreDay(**d) for d in found])

    @app.get("/api/time-saved", response_model=m.TimeSaved, tags=["work-log"],
             responses={401: {"model": m.ErrorResponse}, 403: {"model": m.ErrorResponse}})
    def time_saved(everyone: bool = Query(False, description="The owner only: every "
                                          "person's."),
                   weeks: int = Query(4, ge=1, le=12),
                   who: Reader = Depends(reader)) -> m.TimeSaved:
        """The time the Workbench saved you each week (the owner: everyone), from your work
        log: an estimate, its method stated. Counts only what was used."""
        if everyone and not is_owner(who):
            raise UserFacing("forbidden", "Only the owner sees everyone's time saved.", 403)
        found = wl.time_saved(work, reader=None if everyone else who.key, weeks=weeks)
        if found is None:
            return m.TimeSaved(available=False, all_readers=everyone)
        # the owner is never one of the people in a people view: their own row stays out
        # of everyone's (their own view, everyone False, is theirs alone)
        people = [m.TimeSavedPerson(name=p["name"], mine=p["reader"] == who.key,
                                    weeks=[m.TimeSavedWeek(**w) for w in p["weeks"]])
                  for p in found["people"] if not (everyone and p["reader"] == who.key)]
        return m.TimeSaved(available=True, all_readers=everyone, weeks=found["weeks"],
                           people=people, minutes=found["minutes"], basis=found["basis"],
                           method=found["method"])

    @app.get("/api/work-log/threads/{thread:path}", response_model=m.WorkLogThread,
             tags=["work-log"], responses={401: {"model": m.ErrorResponse},
                                           404: {"model": m.ErrorResponse}})
    def work_log_thread(thread: str, who: Reader = Depends(reader)) -> Response:
        """One of your threads (or an Ask thread shared with you, filtered through your
        own access) with what continuing it reopens."""
        if not wl.valid_thread(thread):
            return problem("not_found", 404)
        rows, total = work.events(reader=who.key, thread=thread, limit=200)
        active_run = None
        interrupted_run = None
        if thread.startswith("ask:"):
            live = ask_runs.get(who.key, thread[len("ask:"):])
            if live is not None and not live.done:
                active_run = m.AskActiveRun(**live.active_summary())
            else:
                interrupted_run = _interrupted_run(who, thread[len("ask:"):], rows)
        shared_by: Optional[m.SharedByInfo] = None
        if not rows and active_run is None and interrupted_run is None:
            if not thread.startswith("ask:"):
                return problem("not_found", 404)
            from . import ask_share_routes
            rec_keys, rec_emails = ask_share_routes.recipient_identities(backend, who)
            share = work.active_share_for(
                thread, rec_keys, recipient_emails=rec_emails, recipient_reader=who
            )
            if share is None:
                # an admin opening the conversation a feedback entry is about (Feedback
                # triage): its writer's turns, read like a share, through the admin's own
                # access (``kept_turns`` with the writer as ``shared_owner_key``)
                share = _feedback_share(who, thread[len("ask:"):])
            if share is None:
                return problem("not_found", 404)
            owner_rows, _ = work.events(reader=share["owner_key"], thread=thread, limit=200)
            # Only expose completed Ask turns (never owner's failed prompts or rated feedback)
            asked_rows = [
                r for r in owner_rows
                if r.get("kind") == "ask" and r.get("verb") == "asked"
            ]
            if not asked_rows:
                return problem("not_found", 404)
            meta = work._meta(share["owner_key"], thread)
            withheld_seqs: set[int] = set()
            resumed = kept_turns(
                who,
                wl.resume(thread, [{**r, "seq": r["seq"]} for r in asked_rows]),
                shared_owner_key=share["owner_key"],
                withheld_seqs=withheld_seqs,
            )
            safe_events = []
            for r in asked_rows:
                sanitized = {
                    **r,
                    "pinned": False,
                    "case_id": None,
                    "loop": None,
                }
                if r["seq"] in withheld_seqs:
                    sanitized["records"] = []
                    sanitized["people"] = []
                    sanitized["source_id"] = None
                safe_events.append(_work_event(sanitized, who, False))
            shared_by = m.SharedByInfo(
                name=share["owner_name"],
                note=share.get("note"),
                shared_at=share["shared_at"],
            )
            out = m.WorkLogThread(
                thread=thread, name=meta["name"], pinned=False, case_id=None,
                closed_at=None, events=safe_events, related=[],
                resume=m.WorkLogResume(**resumed, active_run=None),
                shared_by=shared_by,
            )
            return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
        ids = {r["object_id"] for e in rows for r in e["records"]}
        related: dict[int, dict] = {}
        for oid in sorted(ids)[:10]:
            for e in work.events(reader=who.key, record=oid, limit=20)[0]:
                if e["thread"] != thread:
                    related[e["seq"]] = e
        meta = work._meta(who.key, thread)
        resumed = kept_turns(who, wl.resume(
            thread, [{**r, "seq": r["seq"]} for r in rows]),
            own=not (getattr(who.session, "view_as", False)
                     or getattr(who.session, "canary", False)))
        out = m.WorkLogThread(
            thread=thread, name=meta["name"], pinned=meta["pinned"], case_id=meta["case_id"],
            closed_at=meta["closed_at"], events=[_work_event(r, who, False) for r in rows],
            related=[_work_event(r, who, False)
                     for r in sorted(related.values(), key=lambda e: -e["seq"])[:20]],
            resume=m.WorkLogResume(**resumed, active_run=active_run,
                                   interrupted_run=interrupted_run),
            shared_by=shared_by)
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    def _interrupted_run(who: Reader, conversation_id: str,
                         rows: Sequence[Mapping[str, Any]]) -> Optional[m.AskInterruptedRun]:
        """The run of this conversation an API restart cut off, unless a turn of it was
        logged after all (then its mark is dropped)."""
        cut = ask_runs.interrupted(who.key, conversation_id)
        if cut is None:
            # its run is still under way in the process an update is replacing: said, so
            # a reload that reaches this one never answers "not found" (12-15)
            away = ask_runs.elsewhere(who.key, conversation_id)
            if away is None or any(r.get("kind") == "ask"
                                   and str(r.get("at") or "") >= away["started_at"]
                                   for r in rows):
                return None
            return m.AskInterruptedRun(question=away["question"],
                                       started_at=away["started_at"], still_running=True)
        if any(r.get("kind") == "ask" and str(r.get("at") or "") >= cut["started_at"]
               for r in rows):
            if ask_runs.marks is not None:
                ask_runs.marks.clear(who.key, conversation_id)
            return None
        return m.AskInterruptedRun(question=cut["question"], started_at=cut["started_at"])

    def _feedback_share(who: Reader, conversation_id: str) -> Optional[dict]:
        """The share-shaped opening of an Ask conversation a feedback entry is about, for
        the owner and the feedback admins only (``fb.is_admin``): the entry's writer is the
        owner of the turns shown (the conversation id was kept from the writer's own answer
        when the entry was written). The writer is named as Feedback triage names them
        (``fb.Viewer``: an excluded writer is "a colleague"). None: not an admin, or no
        entry is about this conversation."""
        if not conversation_id or not fb.is_admin(who):
            return None
        rows = [r for r in feedback_store.about_conversation(conversation_id)
                if r.get("reader") and r.get("reader") != who.key]
        if not rows:
            return None
        row = rows[-1]
        shown = fb.Viewer(backend, who, [row]).entry(row)
        return {"owner_key": row["reader"], "owner_name": shown.get("reader_name") or fb.COLLEAGUE,
                "note": "Opened from Feedback triage", "shared_at": row["at"]}

    def kept_turns(who: Reader, resumed: dict, *,
                   shared_owner_key: Optional[str] = None, own: bool = False,
                   withheld_seqs: Optional[set[int]] = None) -> dict:
        """An Ask session's kept turns as this reader may see them now: a turn whose cited
        source is no longer open to them (or cannot be decided) is withheld with the one
        line why; one whose query results were read again under their access now says so
        (``ask_reopen``). When ``shared_owner_key`` is set (verified shared thread), SQL
        queries saved by that owner are re-checked strictly under ``who``'s own door.
        ``own``: the person's own chat (never shared, view-as or a service session): a turn
        is withheld only on a proven loss (``ask_reopen.withheld_own``); a slow or failed
        re-read shows it with a quiet as-of note (``rechecked``)."""
        from . import ask_reopen
        budget = ask_reopen.Budget()     # the page's time for every turn's re-checks
        for turn in resumed.get("turns") or ():
            turn_seq = turn.pop("_seq", None)
            if turn.get("ended") is not None:
                continue    # ended before its answer: no answer to re-check
            rechecked: list[str] = []
            # the one decision for a kept answer shown again (``ask_reopen.withheld_now``)
            unsettled: list[str] = []
            if own and shared_owner_key is None:
                held = ask_reopen.withheld_own(backend, who, turn["answer"] or {},
                                               budget=budget, rechecked=rechecked,
                                               unsettled=unsettled)
            else:
                held = ask_reopen.withheld_now(backend, who, turn["answer"] or {},
                                               budget=budget, rechecked=rechecked,
                                               shared_owner_key=shared_owner_key)
            if held:
                turn["answer"] = None
                turn["withheld"] = ask_reopen.reason(held)
                if withheld_seqs is not None and isinstance(turn_seq, int):
                    withheld_seqs.add(turn_seq)
            elif turn.get("withheld") and turn.get("answer") is None:
                if withheld_seqs is not None and isinstance(turn_seq, int):
                    withheld_seqs.add(turn_seq)
            elif isinstance(turn.get("answer"), dict):
                # opened for this reader: its text printed again by the host's code now, from
                # what it kept (``ask_rerender``; none kept or not printable: as printed)
                from . import ask_queries, ask_rerender
                ask_rerender.reopened(turn["answer"])
                # a turn kept before its working was worded reads as people read it now
                ask_queries.present(turn["answer"])
                if rechecked:
                    turn["rechecked"] = ask_reopen.RECHECKED
                elif unsettled:
                    turn["rechecked"] = ask_reopen.not_rechecked(turn.get("at"))
                if turn["answer"].get("outcome") is None:
                    turn["answer"]["outcome"] = "answered"
                if not isinstance(turn["answer"].get("latency_ms"), int):
                    review = turn["answer"].get("_review")
                    sms = review.get("stream_ms") if isinstance(review, dict) else None
                    turn["answer"]["latency_ms"] = sms if isinstance(sms, int) else 0
                # as people see it (``ask_plain``): what is kept keeps its statements
                from . import ask_plain
                ask_plain.for_person(turn["answer"], shared=shared_owner_key is not None)
                turn["answer"].pop("_kept", None)
                turn["answer"].pop("_cited", None)
                turn["answer"].pop("_review", None)
                turn["answer"].pop("_door_mark", None)
        # every kept answer's links as they open for this reader now (never as kept)
        from . import ask_evidence
        ask_evidence.relink(backend, who, [t["answer"]["evidence"] for t in
                                           resumed.get("turns") or ()
                                           if isinstance(t.get("answer"), dict)
                                           and isinstance(t["answer"].get("evidence"), list)])
        # each email source's thread, one read for every turn, so a thread is listed once
        from . import ask_backs
        ask_backs.threads(backend, who, [t["answer"] for t in resumed.get("turns") or ()
                                         if isinstance(t.get("answer"), dict)])
        return resumed

    @app.post("/api/work-log/threads/{thread:path}", response_model=m.WorkLogThread,
              tags=["work-log"], responses={401: {"model": m.ErrorResponse},
                                            404: {"model": m.ErrorResponse}})
    def work_log_organise(thread: str, body: m.WorkLogOrganise,
                          who: Reader = Depends(reader)) -> Response:
        """Name, pin, attach to a case or close one of your own threads."""
        try:
            work.organise(who.key, thread, name=body.name, pinned=body.pinned,
                          case_id=body.case_id, closed=body.closed)
        except (KeyError, ValueError):
            return problem("not_found", 404)
        return work_log_thread(thread, who)

    @app.post("/api/ask/warm", response_model=m.AskWarmStatus, tags=["ask"],
              responses={401: {"model": m.ErrorResponse}})
    def ask_warm(who: Reader = Depends(reader)) -> Response:
        """Start a warm Ask session for this reader when the Ask box opens or focuses
        (Ask spec 19 S3). Non-blocking; no model call is made."""
        from . import simple_ask
        asker = getattr(backend, "agent_ask", None)
        if asker is None or getattr(getattr(who, "session", None), "view_as", False):
            out = m.AskWarmStatus(ready=False, warming=False)
            return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
        done, starting = simple_ask.WARM.ready_state(asker, who.session)
        if not done and not starting:
            _ask_ready_background(who)
            out = m.AskWarmStatus(ready=False, warming=True)
        else:
            out = m.AskWarmStatus(ready=done, warming=bool(starting and not done))
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    _ask_ready_lock = threading.Lock()
    _ask_ready_inflight: set[str] = set()
    _ask_ready_recent: dict[str, float] = {}

    def _ask_ready_background(who: Reader) -> None:
        """Warm the reader's next Ask session in a deduplicated background thread so
        ``/api/ask/chats`` never blocks on tool/catalog setup."""
        now = time.monotonic()
        with _ask_ready_lock:
            if who.key in _ask_ready_inflight:
                return
            if now - _ask_ready_recent.get(who.key, -30.0) < 15.0:
                return
            _ask_ready_inflight.add(who.key)
            _ask_ready_recent[who.key] = now

        def _run() -> None:
            try:
                from . import simple_ask
                simple_ask.ready(backend, who)
            except Exception:  # noqa: BLE001 - background warm never fails chats list
                pass
            finally:
                with _ask_ready_lock:
                    _ask_ready_inflight.discard(who.key)

        threading.Thread(target=_run, name="plx-ask-ready", daemon=True).start()

    @app.get("/api/ask/chats", response_model=m.AskChats, tags=["ask"],
             responses={401: {"model": m.ErrorResponse}})
    def ask_chats(q: Optional[str] = Query(None, max_length=200),
                  limit: int = Query(100, ge=1, le=500),
                  who: Reader = Depends(reader)) -> Response:
        """Your Ask conversations, pinned first then the most recent: open one with
        ``/ask?c=<conversation_id>`` and go on asking in it. ``q``: words in its name or
        its questions. Yours only."""
        if not getattr(getattr(who, "session", None), "view_as", False):
            _ask_ready_background(who)   # non-blocking: warm next session without stalling list load
        found = work.chats(who.key, q=q, limit=limit)
        chats_list = [dict(c) for c in (found or ())]
        if found is not None:
            active = ask_runs.active_for(who.key)
            cut_off = ask_runs.interrupted_for(who.key)
            if cut_off:
                from .work_log import _clean_chat_title as clean_chat_title
                words = [w.lower() for w in (q or "").split()]
                by_id = {c["conversation_id"]: c for c in chats_list}
                for cut in cut_off:
                    existing = by_id.get(cut["conversation_id"])
                    if existing is not None:
                        if str(existing.get("last_at") or "") < cut["started_at"]:
                            existing["interrupted"] = True
                            existing["last_at"] = cut["started_at"]
                            existing["question"] = cut["question"] or existing.get("question")
                        continue
                    kept = work.thread_state(who.key, f"ask:{cut['conversation_id']}")
                    if kept["hidden"]:
                        continue
                    title = clean_chat_title(kept["name"] or cut["question"],
                                             named=bool(kept["name"]))
                    haystack = f"{title} {cut['question']}".lower()
                    if words and any(w not in haystack for w in words):
                        continue
                    chats_list.append({"conversation_id": cut["conversation_id"],
                                       "title": title, "named": bool(kept["name"]),
                                       "question": cut["question"] or None,
                                       "pinned": kept["pinned"],
                                       "questions": 1, "last_at": cut["started_at"],
                                       "interrupted": True})
                if not active:
                    chats_list.sort(key=lambda c: (bool(c.get("pinned")),
                                                   str(c.get("last_at") or "")), reverse=True)
                    chats_list = chats_list[:limit]
            if active:
                words = [w.lower() for w in (q or "").split()[:8]]
                by_id = {c["conversation_id"]: c for c in chats_list}
                for live in active:
                    existing = by_id.get(live.conversation_id)
                    if existing is not None:
                        existing["running"] = True
                        if live.started_at > existing["last_at"]:
                            existing["last_at"] = live.started_at
                            existing["question"] = live.question or existing.get("question")
                    else:
                        from .work_log import _clean_chat_title as clean_chat_title
                        raw_q = live.question or ""
                        # named, pinned or deleted while its first answer runs (no event yet)
                        kept = work.thread_state(who.key, f"ask:{live.conversation_id}")
                        if kept["hidden"]:
                            continue
                        title = clean_chat_title(kept["name"] or raw_q, named=bool(kept["name"]))
                        haystack = f"{title} {raw_q}".lower()
                        if words and any(w not in haystack for w in words):
                            continue
                        chats_list.append({
                            "conversation_id": live.conversation_id,
                            "title": title,
                            "named": bool(kept["name"]),
                            "question": raw_q or None,
                            "pinned": kept["pinned"],
                            "questions": 1,
                            "last_at": live.started_at,
                            "running": True,
                        })
                chats_list.sort(key=lambda c: (bool(c.get("pinned")), str(c.get("last_at") or "")),
                                reverse=True)
                chats_list = chats_list[:limit]
        out = m.AskChats(available=found is not None,
                         chats=[m.AskChat(**c) for c in chats_list])
        return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.post("/api/ask/chats/{conversation_id}", response_model=m.AskChats, tags=["ask"],
              responses={401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse}})
    def ask_chat_update(conversation_id: str, body: m.AskChatUpdate,
                        who: Reader = Depends(reader)) -> Response:
        """Rename, pin or delete one of your own Ask conversations; your chats list after."""
        thread = f"ask:{conversation_id}"
        # a run of this reader's under way in it: the chat is theirs before its first answer
        # is logged (renamed, pinned or deleted right after asking: never "not found")
        live = ask_runs.get(who.key, conversation_id)
        running = live is not None and not live.done
        cut = ask_runs.interrupted(who.key, conversation_id)
        try:
            if body.deleted:
                # a run a restart cut off is forgotten with its conversation; one under way
                # is stopped
                if cut is not None and ask_runs.marks is not None:
                    ask_runs.marks.clear(who.key, conversation_id)
                if running:
                    ask_runs.stop(who.key, conversation_id)
                try:
                    work.hide(who.key, thread, running=running)
                except KeyError:
                    if cut is None:
                        raise
            elif body.name is not None or body.pinned is not None:
                work.organise(who.key, thread, name=body.name, pinned=body.pinned,
                              running=running or cut is not None)
        except (KeyError, ValueError):
            return problem("not_found", 404)
        return ask_chats(None, 100, who)

    def _on_share_change(cid: str) -> None:
        if hot_cache is not None:
            hot_cache.invalidate_path(f"/api/work-log/threads/ask:{cid}")
            hot_cache.invalidate_path("/api/ask/shared")

    from . import ask_share_routes   # ACL-safe Ask thread sharing + shared-with-me list
    ask_share_routes.install(app, backend, work, reader, on_change=_on_share_change)
    from . import living_docs   # documents Ask writes or opens, edited in the chat
    living_docs.install(app, backend, reader)
    from . import shared_routes   # shared items: access, live co-editing, comments, versions
    shared_routes.install(app, backend, work, auth, reader, allowed_origins=allowed_origins,
                          origin_allowed=origin_allowed, session_gate=_check_session_gate,
                          artifact_views=artifact_views)
    from . import tiles   # Home and Insights tiles: saved questions, answered by Ask
    tiles.install(app, backend, reader)
    from . import panel_answers
    panel_answers.install(app, backend, reader)

    @app.post("/api/work-log/saved", response_model=m.WorkLogPage, tags=["work-log"],
              responses={401: {"model": m.ErrorResponse}})
    def work_log_saved(body: m.WorkLogSave, who: Reader = Depends(reader)) -> Response:
        """A Save or Unsave on a record page or a question, kept in your work log."""
        if body.kind == "object" and body.object_id and body.object_type:
            thread = f"record:{body.object_type}/{body.object_id}"
            records = [{"object_id": body.object_id, "type": body.object_type,
                        "label": body.label}]
        else:
            thread, records = "record:saved/question", []
        if not wl.valid_thread(thread):
            # a record id outside the thread grammar (every projected id: ``{"id":...}``)
            # is kept under one saved-records thread with its record attached, as notes
            # and watches are; a 422 here lost every Save of a real record silently
            thread = "record:saved/record"
        notes._put(who, kind="save", verb="saved" if body.saved else "unsaved",
                   title=body.label, thread=thread, source="saved", records=records)
        rows, total = work.events(reader=who.key, thread=thread, limit=1)
        return JSONResponse(m.WorkLogPage(events=[_work_event(r, who, False) for r in rows],
                                          total=total).model_dump(mode="json"))

    def _feedback_entry(row: dict, who: Reader, admin: bool) -> m.FeedbackEntry:
        ctx = row.get("context") or {}
        return m.FeedbackEntry(
            id=row["id"], at=row["at"], kind=row["kind"], status=row["status"],
            mine=row["reader"] == who.key,
            reader_name=row.get("reader_name") if admin or row["reader"] == who.key else None,
            **{k: row.get(k) for k in ("rating", "verdict", "note", "expected", "page",
                                       "object_type", "object_id", "label", "item_id",
                                       "question", "answer", "answer_id")},
            conversation_id=ctx.get("conversation_id"),
            claims=row.get("claims") or [], flagged=row.get("flagged") or [],
            withheld=row.get("withheld") or [],
            review_requested=bool(row.get("review_requested")),
            served_version=ctx.get("served_version"), app_version=ctx.get("app_version"))

    @app.get("/api/ask/optionality", response_model=m.AskOptionalityCatalog, tags=["ask"],
             responses={401: {"model": m.ErrorResponse}})
    def get_ask_optionality(department: Optional[str] = Query(default=None),
                            who: Reader = Depends(reader)) -> Response:
        """Return dynamic Ask modes, slash commands, playbooks, MCP sources, and display formats."""
        from . import ask_optionality as ao
        payload = ao.catalog(who, department=department)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.post("/api/ask/optionality/resolve", response_model=m.AskOptionalityResolution,
              tags=["ask"],
              responses={401: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}})
    def post_ask_optionality_resolve(body: m.AskOptionalityResolveRequest,
                                     who: Reader = Depends(reader)) -> Response:
        """Resolve a slash command, skill, mode, display format, and source scope for Ask."""
        from . import ask_optionality as ao
        resolved = ao.resolve_command(
            body.text,
            mode=body.mode,
            display_format=body.display_format,
            sources=body.sources,
            skill_id=body.skill_id,
        )
        resolved["reader_authenticated"] = True
        return JSONResponse(resolved, headers={"Cache-Control": "no-store"})

    @app.post("/api/mcp", include_in_schema=False)
    async def genie_mcp_endpoint(request: Request) -> JSONResponse:
        who = reader(request)
        if request.headers.get(va.HEADER) is not None:
            raise UserFacing(
                "view_as_refused",
                "MCP endpoint is read-only for the authenticated reader; view-as is not permitted",
                403,
            )
        from .genie_mcp import handle_mcp_request
        return await handle_mcp_request(request, backend, who, builder=_builder_reader(who))

    adoption_reads = tuple(r for r in app.routes if "GET" in (getattr(r, "methods", None) or ())
                           and _adoption_mod.classify_route("GET", r.path) is not None)
    return app


def openapi_document(app: FastAPI) -> dict[str, Any]:
    """The OpenAPI document with every SSE event model in ``components.schemas``."""
    from fastapi.openapi.utils import get_openapi
    from pydantic.json_schema import models_json_schema

    doc = get_openapi(title=app.title, version=app.version, description=app.description,
                      routes=app.routes)
    _, defs = models_json_schema([(model, "serialization") for model in
                                  [*m.ASK_EVENTS.values(), *m.PAGE_EVENTS.values(), m.ErrorResponse]],
                                 ref_template="#/components/schemas/{model}")
    schemas = doc.setdefault("components", {}).setdefault("schemas", {})
    for name, schema in (defs.get("$defs") or {}).items():
        schemas.setdefault(name, schema)
    return doc
