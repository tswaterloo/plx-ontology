"""Service sessions in every mode: their sign-in, kill switch and the walk's route rule.

A service session is a console ticket the host minted for a service, never for a person
(``console_ticket mint --service``, through root's ``plx-mint-link``: only root holds the
session secret's file); its signed ticket id names the service
(``session_identity.SERVICE_JTI_PREFIX``). ``POST /api/auth/service-login`` takes such a
ticket in every mode (``ServiceLogin``), so the Ask canary, the page measure and an operator
agent's walk of the app (docs/ops-walk.md) sign in to an Entra-mode API too. A person's own
ticket is refused there (``service_ticket_required``) before it is used up: in Entra mode
Microsoft sign-in stays the only way in for people.

Kill switch (``SWITCH_FILE``, ``/etc/plx/service-sessions.conf`` unless
``PLX_SERVICE_SWITCH_FILE`` names another): one ``<service>=on`` line per service allowed.
A service not ``on`` there, a missing or unreadable file, one not root's or one others may
write, turns the
service off: refused at sign-in and on every request of a session already open (fail
closed). In Entra mode every service is under the switch; in dev mode the walk is (the
canary's and the measure's dev sign-in predate it and stay as they were).

The walk (``SERVICE_WALK``) uses the app as the owner reader does, with exactly one block,
on the server: a route that reaches the outside world (``WALK_OUTSIDE``: a send, an
approved or executed system write, an upload, live Autopilot, the Teams connection) is
refused, and so is any write route not classified as in-app (``WALK_INSIDE``): a new route
is refused until someone classifies it (``tests/test_service_login.py`` fails on it). The
same block is also kept at the source: every backend method that reaches the outside world
or arms a later automatic one is wrapped in ``outside_world`` (and the Autopilot accept that
runs the write path calls ``refuse_walk``), so a route that reaches one by another name (a
matter id's twin of an item route) is refused too.

Every service sign-in (made or refused) and every request of a service session is logged
with its service (``operator_api.auth`` and the request log's ``service``); no ticket,
cookie or ticket id is logged.
"""

from __future__ import annotations

import functools
import json
import logging
import os
from pathlib import Path
import stat
import threading
from typing import Any, Callable, Optional, TypeVar

from operating import session_identity
from operating.session_identity import (SERVICE_CANARY, SERVICE_MEASURE, SERVICE_WALK,
                                        SessionIdentityRefused)

SWITCH_ENV = "PLX_SERVICE_SWITCH_FILE"
SWITCH_FILE = "/etc/plx/service-sessions.conf"
SERVICES = (SERVICE_CANARY, SERVICE_MEASURE, SERVICE_WALK)
_log = logging.getLogger("operator_api.auth")

# The walk's one block: routes (method, route template) that reach the outside world.
WALK_OUTSIDE = frozenset({
    ("POST", "/api/actions/confirm"),                    # a card's mail or Teams send
    ("POST", "/api/prepared/{prepared_id}/confirm"),     # a prepared system write or send
    ("POST", "/api/prepared/{prepared_id}/retry"),       # ... done again
    ("POST", "/api/prepared/{prepared_id}/undo"),        # ... its inverse, written
    ("POST", "/api/writes/{intent_id}/approve"),         # BC write approval
    ("POST", "/api/writes/{intent_id}/execute"),         # BC write
    ("POST", "/api/autopilot/items/{item_id}/decision"),  # accept runs the workflow's actions
    ("POST", "/api/autopilot/items/{item_id:matter}/decision"),  # its matter twin: the same
    ("POST", "/api/autopilot/items/{item_id}/always"),    # auto from now on
    ("POST", "/api/autopilot/opt-in"),                   # a workflow switched on (live)
    ("POST", "/api/autopilot/mode"),                     # a category set to auto
    ("POST", "/api/autopilot/pause"),                    # resume switches live work back on
    ("POST", "/api/autopilot/switches"),                 # the write path's global switch
    ("PUT", "/api/autopilot/workflows/{workflow}/mode"),  # a workflow set to auto
    ("POST", "/api/autopilot/audit/{key}/undo"),         # a live action's inverse, written
    ("POST", "/api/instruct/uploads/{upload_id}/approve"),  # a SharePoint upload run
    ("POST", "/api/artifacts/sharepoint-upload"),        # a SharePoint upload
    ("POST", "/api/teams/connect"),                      # the owner's Microsoft account
    ("DELETE", "/api/teams/connection"),
})

# Write routes the walk may use: in-app state only (prepared, drafted, kept, marked or
# asked; nothing sent or written to another system).
WALK_INSIDE = frozenset({
    ("POST", "/api/auth/logout"),
    ("POST", "/api/actions/preview"), ("POST", "/api/email-draft"),
    ("POST", "/api/ask"), ("POST", "/api/ask/chats/{conversation_id}"),
    ("POST", "/api/ask/chats/{conversation_id}/share"),
    ("DELETE", "/api/ask/chats/{conversation_id}/share/{recipient_key}"),
    # shared items: in-app only (shared, co-edited, commented, versioned)
    ("POST", "/api/shared/items"), ("PATCH", "/api/shared/items/{item_id}"),
    ("DELETE", "/api/shared/items/{item_id}"),
    ("POST", "/api/shared/items/{item_id}/access"),
    ("DELETE", "/api/shared/items/{item_id}/access/{person_key}"),
    ("POST", "/api/shared/items/{item_id}/updates"),
    ("POST", "/api/shared/items/{item_id}/figures"),
    ("POST", "/api/shared/items/{item_id}/comments"),
    ("PATCH", "/api/shared/items/{item_id}/comments/{comment_id}"),
    ("DELETE", "/api/shared/items/{item_id}/comments/{comment_id}"),
    ("POST", "/api/shared/items/{item_id}/versions"),
    ("POST", "/api/shared/notifications/read"),
    ("POST", "/api/ask/files"), ("DELETE", "/api/ask/files/{upload_id}"),
    ("POST", "/api/ask/optionality/resolve"), ("POST", "/api/ask/runs/{conversation_id}/stop"),
    ("POST", "/api/ask/warm"), ("POST", "/api/mcp"), ("POST", "/api/work/display"),
    ("POST", "/api/assist/items/{item_id}/refine"),
    ("POST", "/api/assist/jobs"), ("POST", "/api/assist/jobs/{job_id}/stop"),
    ("POST", "/api/assist/jobs/{job_id}/pieces/{n}/decision"),
    ("POST", "/api/assist/jobs/{job_id}/pieces/{n}/changes/{index}/prepare"),
    ("POST", "/api/assist/workflows"), ("POST", "/api/assist/workflows/parse"),
    ("POST", "/api/assist/workflows/dry-run"),
    ("POST", "/api/assist/workflows/{workflow_id}/dry-run"),
    ("PATCH", "/api/assist/workflows/{workflow_id}"),
    ("DELETE", "/api/assist/workflows/{workflow_id}"),
    ("POST", "/api/assist/workflows/{workflow_id}/pause"),
    ("POST", "/api/assist/workflows/{workflow_id}/resume"),
    ("POST", "/api/assist/workflows/{workflow_id}/run"),
    ("POST", "/api/assist/workflows/{workflow_id}/stop"),
    ("POST", "/api/autopilot/conditions"), ("POST", "/api/autopilot/drafts"),
    ("POST", "/api/autopilot/never"), ("POST", "/api/autopilot/notices/ack"),
    ("POST", "/api/autopilot/workflows"), ("POST", "/api/autopilot/workflows/{workflow}/replay"),
    ("POST", "/api/autopilot/items/{item_id}/hand"), ("POST", "/api/autopilot/items/{item_id}/take"),
    ("POST", "/api/autopilot/items/{item_id}/reply-from-line"),
    ("POST", "/api/autopilot/items/{item_id}/jobs/{index}/prepare"),
    ("POST", "/api/autopilot/items/{item_id:matter}/draft"),
    ("POST", "/api/autopilot/items/{item_id}/draft"),   # a stale chat draft written again; nothing is sent
    ("POST", "/api/autopilot/items/{item_id:matter}/hand"),
    ("POST", "/api/autopilot/items/{item_id:matter}/reply-from-line"),
    ("POST", "/api/autopilot/items/{item_id:matter}/take"),
    ("POST", "/api/briefing/seen"), ("POST", "/api/briefing/watcher/{item_id}"),
    ("POST", "/api/charts/file"), ("POST", "/api/doc-fill"), ("POST", "/api/export/xlsx"),
    # a file the model makes for the person in an Ask run (their reads, their door), kept
    # for them only; attaching or saving it to SharePoint confirms on those desks
    ("POST", "/api/model-files"),
    # living documents: the person's own document store under /api/ask-docs (opened from an
    # answer, a file Ask made or an original they may open; edited, versioned, commented);
    # "file" keeps a Word copy among their Ask files (prepare with no target: no upload)
    ("POST", "/api/ask-docs"), ("PUT", "/api/ask-docs/{doc_id}"),
    ("POST", "/api/ask-docs/markdown"), ("POST", "/api/ask-docs/as-markdown"),
    ("POST", "/api/ask-docs/{doc_id}/versions/{n}/restore"),
    ("POST", "/api/ask-docs/{doc_id}/comments"),
    ("POST", "/api/ask-docs/{doc_id}/comments/{cid}/replies"),
    ("PATCH", "/api/ask-docs/{doc_id}/comments/{cid}"),
    ("DELETE", "/api/ask-docs/{doc_id}/comments/{cid}"),
    ("POST", "/api/ask-docs/{doc_id}/file"),
    ("POST", "/api/files/sheet/save"), ("POST", "/api/files/sheet/restore"),   # a new file kept for the saver only
    ("POST", "/api/files/doc/save"), ("POST", "/api/files/doc/restore"),       # the same, a document
    ("POST", "/api/entries/{entry_id}/confirm"),
    ("POST", "/api/feedback"), ("POST", "/api/feedback/item"), ("POST", "/api/feedback/note"),
    ("POST", "/api/feedback/{feedback_id}/status"),
    ("POST", "/api/home/item-state"),
    ("POST", "/api/insight-news/{run_id}/seen"),
    ("POST", "/api/insights"), ("POST", "/api/insights/save-answer"),
    ("POST", "/api/insights/watch"), ("PUT", "/api/insights/layout"),
    ("DELETE", "/api/insights/pages/{page_id}"), ("DELETE", "/api/insights/{insight_id}"),
    ("POST", "/api/insights/{insight_id}/filtered"),
    ("PUT", "/api/insights/{insight_id}/schedule"),
    ("POST", "/api/instructions/recurring"), ("PATCH", "/api/instructions/recurring/{rid}"),
    ("DELETE", "/api/instructions/recurring/{rid}"),
    ("POST", "/api/measures/candidates"),
    ("POST", "/api/measures/candidates/{candidate_id}/approve"),
    ("POST", "/api/measures/candidates/{candidate_id}/dismiss"),
    ("POST", "/api/memory"), ("PUT", "/api/memory/{item_id}"),
    ("POST", "/api/notebook/{note_id}/check"),          # the data notebook's own state
    ("POST", "/api/notebook"),                          # a note in the person's words
    ("DELETE", "/api/memory/{item_id}"), ("POST", "/api/memory/{item_id}/done"),
    ("POST", "/api/my-work/{item_id}/write"),           # a write intent, prepared only
    ("POST", "/api/prepared/{prepared_id}/dismiss"),
    ("POST", "/api/projects"),
    ("PATCH", "/api/projects/{project_id}"),
    ("POST", "/api/projects/{project_id}/handoff"),
    ("POST", "/api/projects/{project_id}/claim"),
    ("POST", "/api/projects/{project_id}/take-up"), ("POST", "/api/projects/{project_id}/threads"),
    ("POST", "/api/projects/{project_id}/comments"),
    ("POST", "/api/projects/{project_id}/lease-agent"),
    ("POST", "/api/purchase-orders/close"), ("POST", "/api/purchase-orders/reopen"),
    ("POST", "/api/po/updates/prepare"),   # prepared only: the confirm is WALK_OUTSIDE
    ("POST", "/api/statement/read"),
    ("POST", "/api/templates"), ("POST", "/api/templates/propose"),
    ("POST", "/api/templates/extract-file"),
    ("PUT", "/api/templates/{template_id}"), ("DELETE", "/api/templates/{template_id}"),
    ("POST", "/api/templates/{template_id}/fill"),
    ("PUT", "/api/brand-kit"), ("DELETE", "/api/brand-kit/logo"),
    # a kept layout for a kind of document (the person's, or the company's default the owner
    # confirms): in-app state the Ask follows, as the brand kit
    ("POST", "/api/layouts"),
    ("PATCH", "/api/shared/made/{file_id}"),   # a made file renamed or removed in the library
    ("POST", "/api/team/who-does-what/edits"),  # one RACI edit kept under the editor's name
    ("POST", "/api/view-as/{event}"),
    ("POST", "/api/watch/alerts/read"), ("POST", "/api/watch/follow"),
    ("DELETE", "/api/watch/follow/{object_id:path}"), ("POST", "/api/watch/rules"),
    ("POST", "/api/watch/rules/compile"), ("DELETE", "/api/watch/rules/{rule_id}"),
    ("POST", "/api/work-log/saved"), ("POST", "/api/work-log/threads/{thread:path}"),
    ("POST", "/api/workload/grants"),
    ("POST", "/api/writes"),                             # a write intent, recorded only
    # Home/Insights tiles: saved questions asked by Ask as their reader, kept in the Workbench
    # (a share names a colleague in-app, as an Ask chat's share; nothing is sent)
    ("POST", "/api/tiles"), ("POST", "/api/tiles/seen"), ("PATCH", "/api/tiles/{tile_id}"),
    ("DELETE", "/api/tiles/{tile_id}"), ("POST", "/api/tiles/{tile_id}/again"),
    ("POST", "/api/tiles/{tile_id}/show"), ("POST", "/api/tiles/{tile_id}/share"),
    ("DELETE", "/api/tiles/{tile_id}/share/{recipient_key}"),
    ("PUT", "/api/tiles/freshness"),         # the person's preference, nothing asked or sent
    ("POST", "/api/panels/{panel}/ask"),     # a Home panel's question to the Ask, as /api/ask
    ("POST", "/api/ask/runs/{conversation_id}/answer"),  # a reply to the run's own question
    ("PUT", "/api/alerts/audience/{event_type}"),        # which alert types are yours, in-app
})
READS = ("GET", "HEAD", "OPTIONS")


WALK_OUTSIDE_MESSAGE = ("This walk session never sends, approves or writes outside the "
                        "Workbench, nor switches on work that would.")
_F = TypeVar("_F", bound=Callable[..., Any])
# every method wrapped by ``outside_world``, by qualified name (tests call each as a walk)
OUTSIDE_SINKS: dict[str, Callable[..., Any]] = {}


def refuse_walk(reader: Any) -> None:
    """Refuse the walk (``UserFacing`` 403 ``ops_walk_outside_refused``), logged; anyone else
    passes."""
    if getattr(getattr(reader, "session", None), "service", None) != SERVICE_WALK:
        return
    from .errors import UserFacing
    _log.info(json.dumps({"event": "service_refused", "service": SERVICE_WALK,
                          "reason": "ops_walk_outside_refused"}))
    raise UserFacing("ops_walk_outside_refused", WALK_OUTSIDE_MESSAGE, 403)


def outside_world(fn: _F) -> _F:
    """A backend method ``(self, reader, ...)`` that reaches the outside world (a send, a
    system write, an upload) or arms a later automatic one: the walk is refused before it
    runs, whichever route called it."""
    @functools.wraps(fn)
    def guarded(self: Any, reader: Any, *args: Any, **kwargs: Any) -> Any:
        refuse_walk(reader)
        return fn(self, reader, *args, **kwargs)
    OUTSIDE_SINKS[fn.__qualname__] = guarded
    return guarded  # type: ignore[return-value]


def walk_refusal(method: str, route: Optional[str]) -> Optional[str]:
    """None when the walk is served ``method`` on the route template ``route``, else the
    refusal code: ``ops_walk_outside_refused`` (reaches the outside world) or
    ``ops_walk_route_unclassified`` (a write route nobody classified, or no route)."""
    if method in READS:
        return None
    if route is None:
        return "ops_walk_route_unclassified"
    if (method, route) in WALK_OUTSIDE:
        return "ops_walk_outside_refused"
    if (method, route) in WALK_INSIDE:
        return None
    return "ops_walk_route_unclassified"


class Switch:
    """The kill switch file, read again whenever it changes (one stat per check)."""

    def __init__(self, path: Optional[str] = None, *, owner_uid: int = 0) -> None:
        self.path = Path(path or os.environ.get(SWITCH_ENV) or SWITCH_FILE)
        self.owner_uid = owner_uid      # root's; a test gives its own
        self._lock = threading.Lock()
        self._stamp: Any = ()
        self._on: frozenset[str] = frozenset()

    def _read(self) -> tuple[Any, frozenset[str], Optional[str]]:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return None, frozenset(), "switch_file_missing"
        except OSError as error:
            return None, frozenset(), f"switch_file_unreadable:{type(error).__name__}"
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_mode, st.st_uid)
        if stamp == self._stamp:
            return stamp, self._on, None
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022:
            return stamp, frozenset(), "switch_file_writable_by_others"
        if st.st_uid != self.owner_uid:
            return stamp, frozenset(), "switch_file_not_roots"
        try:
            text = self.path.read_text("utf-8")
        except (OSError, UnicodeDecodeError) as error:
            return None, frozenset(), f"switch_file_unreadable:{type(error).__name__}"
        on = set()
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            name, sep, value = line.partition("=")
            if sep and name.strip() in SERVICES and value.strip().lower() == "on":
                on.add(name.strip())
        return stamp, frozenset(on), None

    def enabled(self, service: str) -> bool:
        with self._lock:
            stamp, on, problem = self._read()
            if stamp != self._stamp or problem is not None:
                if stamp != self._stamp:
                    _log.warning(json.dumps({"event": "service_switch_read",
                                             "path": str(self.path), "on": sorted(on),
                                             "problem": problem}))
                self._stamp, self._on = stamp, on
            return service in self._on


class ServiceLogin:
    """``POST /api/auth/service-login``: a service ticket signs in through ``login_auth``
    (a ``DevAuth`` taking tickets, whose sign-in uses the ticket up), after its MAC,
    service and switch were checked without using it up. ``entra``: every service is under
    the switch; else only the walk."""

    def __init__(self, login_auth: Any, secret: Any, *, entra: bool,
                 switch: Optional[Switch] = None) -> None:
        self.login_auth, self.secret, self.entra = login_auth, secret, entra
        self.switch = switch or Switch()

    def gated(self, service: str) -> bool:
        return self.entra or service == SERVICE_WALK

    def allowed(self, service: Optional[str]) -> bool:
        """Whether a session of ``service`` may be served now (the switch)."""
        return service in SERVICES and (not self.gated(service) or self.switch.enabled(service))

    def check(self, ticket: Any) -> str:
        """The ticket's service, or ``SessionIdentityRefused``; nothing is used up."""
        if self.secret is None:
            raise SessionIdentityRefused("session_secret_unavailable")
        claims = session_identity.verify_session_ticket(ticket, self.secret)
        service = session_identity.ticket_service(claims)
        if service is None:
            raise SessionIdentityRefused("service_ticket_required")
        if not self.allowed(service):
            raise SessionIdentityRefused("service_off")
        return service

    def identity(self, inner: Any) -> Any:
        """``inner`` (a ticket identity) that refuses any ticket ``check`` refuses: the
        sign-in and every later request of a service-only session."""
        def identity(ticket: str) -> Any:
            self.check(ticket)
            return inner(ticket)
        return identity


def serve_entra(auth: Any, resolver: Any, secret: Any, replay_guard: Any,
                store_path: Any = None, *, switch: Optional[Switch] = None) -> ServiceLogin:
    """Serve service sessions on an Entra-mode API (``auth``, an ``EntraAuth``): a dev
    session store over service tickets only (every request re-checks the ticket, its
    service and the switch), and the sign-in that fills it."""
    from .auth import DevAuth, ticket_identity
    login = ServiceLogin(None, secret, entra=True, switch=switch)
    auth.service_auth = DevAuth(
        ticket_identity=login.identity(ticket_identity(resolver, secret, replay_guard)),
        sign_in_identity=login.identity(ticket_identity(resolver, secret, replay_guard,
                                                        single_use=True)),
        mode="dev", store_path=store_path)
    login.login_auth = auth.service_auth
    auth.service_login = login
    return login


def audit(event: str, *, service: Optional[str], ok: bool, reason: Optional[str] = None,
          session_ref: Optional[str] = None) -> None:
    """One service sign-in line: the service, whether it was made, why not; the session's
    short reference (a prefix of the SHA-256 of the ticket id, as the mint audit names it),
    never the ticket or the cookie."""
    _log.info(json.dumps({"event": event, "service": service, "ok": ok, "reason": reason,
                             "session": (session_ref or "")[:12] or None}))
