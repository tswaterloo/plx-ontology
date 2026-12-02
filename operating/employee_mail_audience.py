"""Which mailboxes an employee reads (``mail_reach``, the one definition), and the
live-source audience a case runtime reads captured mail with: the host's audience map,
with the mail an employee reads decided by that reach.

Why: every captured-mail read (``MailCaptureStore._visible`` and the ``may_read_any``
checks before it: the source page, ``plx.read``, the mail item gate, search and table
rules) asked the host's live-source audience map whether the reader may see a mailbox at
all. That map is host configuration that grants ``mail:*`` to the principals of the host's
eval reader, classified ``restricted``; the staff and full-reader scopes decide mail
without it (``ontology_host._staff_policy``: no live audience call), but the item reads
did not, so every employee but the eval reader was refused their own mail (2026-12-02:
view-as Jesse, Ross, Stefan, Luis, Ricardo, Maria: 0 of 18 own messages opened; owner 6
of 6).

The reach of a resolved employee (``EmployeeActorGate.entitlement``):

* ``ALL``: THE owner, and a full reader ``PLX_FULL_MAIL_READERS`` names
  (``EmployeeEntitlement.full_mail``): every mailbox.
* another full reader (a full-read grant covering mail): their own mailbox, the mailboxes
  of everyone who reports to them in the org chart, directly or not (``reports_of``: the
  org chart capture's managers), and the shared mailboxes staff read. Their record access
  is unchanged; only mail is scoped.
* staff, while the staff scope is on (``PLX_STAFF_SCOPE`` not ``off``): their own mailbox
  and the shared mailboxes every employee reads (``CaseRuntime.staff_shared_mailboxes``:
  the capture's shared mailboxes minus ``PLX_RESTRICTED_SHARED_MAILBOXES``).

A mailbox is named by its Entra object id only (the ``mail:<object id>`` key of a captured
mailbox's resources), never by an address it lists. A reach other than ``ALL`` needs a
usable people exclusion that clears the reader; anyone undecidable has none (None).

The audience: for a ``mail:`` resource set of a reader with a reach, the reach decides
(the map's grant does not widen it); for every other family, every non-employee actor and
every reader without a reach, the map alone decides. Every later check still decides each
item (the store's people exclusion over the mailbox, the employee item ACL in
``CaseRuntime._employee_acl_denial``, the participants rule, the case mail scope).

The reach also bounds the policy's mail units of a full reader (``ontology_host.
_full_reader_policy``), the full-read item check (``CaseRuntime._employee_acl_denial``) and
the full readers' fast item gate (``case_tools_host_gates``), so a scoped full reader is
decided by it on every path. Mailbox units also carry calendars and organizer transcripts
(``capture_meetings``: ``mail:<object id>`` resources), so a staff reader's own calendar
opens through the same reach; each item's own check still decides it.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

from integrations.live_source_guard import LiveSourceAudience
from ontology.types import Actor

_LOG = logging.getLogger(__name__)

MAIL = "mail:"
EMPLOYEE_PREFIX = "employee:"
ALL = "all"
# What one reader's reach is kept for (a revocation lands within it; the reader's policy
# itself is kept 120 s, ``object_workspace.POLICY_KEPT_SECONDS``), and how many readers.
REACH_SECONDS = 5.0
REACH_KEPT = 512
# The org chart is read again at most this often per runtime.
ORG_SECONDS = 300.0
_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def mailbox_of(keys: Iterable[str]) -> str | None:
    """The Entra object id a captured mailbox's ``mail:`` keys name: the one key that is an
    object id; None when every key is not a ``mail:`` key, or none or several are ids."""
    keys = [str(k).strip().lower() for k in keys if isinstance(k, str)]
    if not keys or not all(k.startswith(MAIL) and len(k) > len(MAIL) for k in keys):
        return None
    ids = {k[len(MAIL):] for k in keys if _GUID.match(k[len(MAIL):])}
    return next(iter(ids)) if len(ids) == 1 else None


def reports_of(runtime: Any, manager: str) -> frozenset[str]:
    """Everyone who reports to ``manager`` (an object id) in the org chart, directly or
    through others: the org chart capture's current rows (``integrations.capture_org.
    current_rows``, ``<state>/org-capture``), each a person's manager by object id when
    ``manager_state`` is ``listed``. Empty when the chart names none or cannot be read
    (logged). Kept ``ORG_SECONDS`` per runtime."""
    from integrations.capture_org import DB_FILE, STORE_DIR, current_rows
    held = getattr(runtime, "_org_reports", None)
    now = time.monotonic()
    if held is None or held[0] <= now:
        path = Path(getattr(runtime, "state_dir", None) or ".") / STORE_DIR / DB_FILE
        children: dict[str, set[str]] = {}
        if not path.is_file():
            _LOG.warning("mail reach: no org chart capture here; scoped full readers read "
                         "no report's mail")
        else:
            for oid, row in current_rows(path).items():
                boss = str(row.get("manager_object_id") or "").strip().lower()
                if row.get("manager_state") == "listed" and boss and boss != oid.lower():
                    children.setdefault(boss, set()).add(oid.strip().lower())
        held = (now + ORG_SECONDS, children)
        runtime._org_reports = held
    children = held[1]
    found: set[str] = set()
    todo = [str(manager).strip().lower()]
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in found and child != manager:
                found.add(child)
                todo.append(child)
    return frozenset(found)


def _staff_shared(runtime: Any) -> frozenset[str]:
    held = getattr(runtime, "staff_shared_mailboxes", None)
    if held is None:
        return frozenset()
    try:
        return frozenset(str(m).strip().lower() for m in held())
    except Exception as error:  # noqa: BLE001 - unreadable: no shared mailbox
        _LOG.warning("mail reach: shared mailboxes unreadable (%s); none added",
                     type(error).__name__)
        return frozenset()


def mail_reach(runtime: Any, entitlement: Any) -> Any:
    """``ALL``, the frozenset of mailbox object ids, or None (no reach: the map decides)
    of the resolved employee ``entitlement`` (module doc)."""
    if entitlement is None or getattr(entitlement, "actor", None) is None:
        return None
    if entitlement.full_mail():
        return ALL
    full = entitlement.full_read_covers("mail")
    if not full and os.environ.get("PLX_STAFF_SCOPE", "").strip().lower() == "off":
        return None
    guard = getattr(runtime, "people_exclusion", None)
    if guard is None or getattr(guard, "unavailable", True):
        return None
    own = str(entitlement.principal.object_id).strip().lower()
    from .excluded_people import people_excluded
    try:
        if people_excluded(guard, [own]):
            return None
        reach = {own} | set(_staff_shared(runtime))
        if full:
            reach |= {m for m in reports_of(runtime, own) if not people_excluded(guard, [m])}
            if entitlement.full_read.grant.mail_scope == "shared_only":
                # the grant's own declared shared mailboxes (``FullReadAccess``)
                reach |= {str(m).strip().lower() for m in entitlement.full_read.shared_mailboxes}
    except Exception as error:  # noqa: BLE001 - undecidable: no reach
        _LOG.warning("mail reach: not decided (%s); the audience map decides",
                     type(error).__name__)
        return None
    return frozenset(reach)


def reach_allows(reach: Any, mailbox: str | None) -> bool:
    return reach == ALL or (isinstance(reach, frozenset) and mailbox is not None
                            and mailbox.strip().lower() in reach)


class EmployeeMailAudience(LiveSourceAudience):
    """``base`` (a ``LiveSourceAudience``) with mail decided by the reader's reach (module
    doc). ``runtime``: the case runtime whose employee gate, people exclusion, org chart
    and shared mailboxes decide it (read when asked)."""

    def __init__(self, base: LiveSourceAudience, runtime: Any) -> None:
        if not isinstance(base, LiveSourceAudience):
            raise TypeError("LiveSourceAudience required")
        # the map's own state, so every inherited decision is the map's exactly
        self.__dict__.update(base.__dict__)
        self._runtime = runtime
        self._reach: dict[Actor, tuple[float, Any]] = {}
        self._reach_lock = threading.Lock()

    def _reach_of(self, actor: Any) -> Any:
        """The reader's ``mail_reach`` (None: not an employee of this tenant, or none),
        kept ``REACH_SECONDS`` per actor."""
        if not isinstance(actor, Actor) or actor.tenant != self.tenant or not any(
                str(p).lower().startswith(EMPLOYEE_PREFIX) for p in actor.principals):
            return None
        now = time.monotonic()
        with self._reach_lock:
            held = self._reach.get(actor)
            if held is not None and held[0] > now:
                return held[1]
        reach = self._decide_reach(actor)
        with self._reach_lock:
            if len(self._reach) >= REACH_KEPT:
                self._reach.clear()
            self._reach[actor] = (now + REACH_SECONDS, reach)
        return reach

    def _decide_reach(self, actor: Actor) -> Any:
        gate = getattr(self._runtime, "employee_gate", None)
        if gate is None:
            return None
        try:
            entitlement = gate.entitlement(actor)
        except Exception as error:  # noqa: BLE001 - a refused employee: the map decides
            _LOG.info("employee mail audience: reader not resolved (%s); the audience map "
                      "decides", type(error).__name__)
            return None
        if entitlement is None or getattr(entitlement, "actor", None) is None \
                or entitlement.principal.principal not in actor.principals:
            return None   # not this employee's own gated actor
        return mail_reach(self._runtime, entitlement)

    def _mail_decided(self, actor: Any, keys: Sequence[str]) -> bool | None:
        """For a ``mail:`` key set of a reader with a reach: whether the reach holds the
        mailbox (its object id key); None when the map decides."""
        keys = [k for k in keys if isinstance(k, str)]
        if not keys or not all(k.strip().lower().startswith(MAIL) for k in keys):
            return None
        reach = self._reach_of(actor)
        if reach is None:
            return None
        return reach_allows(reach, mailbox_of(keys))

    def _acl_holds(self, actor: Any, resources: Iterable[str], source_acl: Any) -> bool:
        """Where the map requires an item's own source ACL, that ACL names one of the
        employee's own identities (``EmployeeEntitlement.item_acl_allows``)."""
        if not self.source_acl_required_any(resources):
            return True
        try:
            entitlement = self._runtime.employee_gate.entitlement(actor)
            return bool(entitlement is not None and entitlement.item_acl_allows(
                source_acl, statuses=("read", "derived")))
        except Exception as error:  # noqa: BLE001 - undecidable: not visible
            _LOG.info("employee mail audience: item ACL undecidable (%s)",
                      type(error).__name__)
            return False

    # ---- the audience calls ------------------------------------------------------------

    def allows(self, actor: Actor, resource: str) -> bool:
        decided = self._mail_decided(actor, [resource])
        return super().allows(actor, resource) if decided is None else decided

    def allows_all(self, actor: Actor, resources: Iterable[str]) -> bool:
        resources = list(resources)
        decided = self._mail_decided(actor, resources)
        return super().allows_all(actor, resources) if decided is None else decided

    def visible_all(self, actor: Actor, resources: Sequence[str],
                    source_acl: Any) -> bool:
        resources = list(resources)
        decided = self._mail_decided(actor, resources)
        if decided is None:
            return super().visible_all(actor, resources, source_acl)
        return decided and self._acl_holds(actor, resources, source_acl)

    def item_visible(self, actor: Actor, resource: str, source_acl: Any) -> bool:
        decided = self._mail_decided(actor, [resource])
        if decided is None:
            return super().item_visible(actor, resource, source_acl)
        return decided and self._acl_holds(actor, [resource], source_acl)

    def may_read_any(self, actor: Actor, prefix: str) -> bool:
        if isinstance(prefix, str) and prefix.lower() == MAIL \
                and self._reach_of(actor) is not None:
            return True
        return super().may_read_any(actor, prefix)


def for_runtime(live: Any, runtime: Any) -> Any:
    """``live`` (``LiveReaders``) with its audience read through ``EmployeeMailAudience``
    for ``runtime``; ``live`` itself when it has none or already has one."""
    from dataclasses import replace
    audience = getattr(live, "audience", None)
    if live is None or not isinstance(audience, LiveSourceAudience) \
            or isinstance(audience, EmployeeMailAudience):
        return live
    return replace(live, audience=EmployeeMailAudience(audience, runtime))
