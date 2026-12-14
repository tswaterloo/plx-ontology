"""The owner's "view as <person>" (UI-07): the owner-open reader sees exactly one employee's
My work, alerts and drafts, as that employee's own screens show them, and nothing in it can
be sent, approved or logged as them.

How (2026-11-10; owner only and read only):

* The app sends ``X-PLX-View-As: <key>`` (``key_of``: an opaque digest of the employee's
  object id; no id reaches a page or a URL) with its reads while the owner views as someone.
* ``reader_for`` (the API's reader dependency) serves it only when every rule holds, else 403:
  the signed-in reader is the owner-open reader (decided from their own session, nothing in
  the request can claim it); the request is a GET or HEAD on ``ROUTES`` (My work, the
  briefing, alerts, approvals, replies, the autopilot's prepared drafts, the late list);
  the key names a person ``people`` lists (active in the Portal, cleared by the people
  exclusion, never the owner); and that person resolves again now exactly as their
  sign-in would (``session_identity.view_as_session``: an inactive, unverified or excluded
  employee is refused).
* The view-as session writes nothing: every write route refuses the header, its identity
  refuses every intent (``SessionIdentity.intent_identity``), the API logs nothing in that
  person's work log for it, and the backend neither remembers nor reads ahead for it.
* Every served or refused view-as request is audited (``Audit``): when, who viewed
  (``viewer_of``: an opaque digest of the signed-in principals, never an object id), whom
  (the key), the route and the status, appended to ``<state>/view-as/audit.jsonl`` (0600).
  A failed audit write refuses the request. Starting and stopping a view are audited too
  (``mark``: route ``view-as:start`` / ``view-as:stop``).
* The people exclusion is asked again on every request, not only when the list of
  viewable people is built, so a person excluded a moment ago can no longer be viewed.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from operating.file_modes import keep_shared
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterable, Optional

HEADER = "x-plx-view-as"
SESSION_SECONDS = 15 * 60
PEOPLE_SECONDS = 5 * 60
# Exact read-only GET/HEAD routes a view-as request may make across Home, Assist
# (Inbox/Suggestions/Workflows/Memory/Log/Switches), Meetings, Insights, Documents,
# Records, Quality, and Ask history. Write methods and owner/identity/admin endpoints
# (/api/me, /api/view-as/*, /api/ops/*, /api/feedback, /api/writes, /api/team, etc.)
# remain strictly refused.
ROUTES = frozenset({
    # Home & Briefing
    "/api/home", "/api/home/bundle", "/api/home/needs", "/api/late", "/api/sidebar",
    "/api/briefing", "/api/briefing/items", "/api/briefing/pages", "/api/briefing/unjudged",
    "/api/suggestions", "/api/replies", "/api/actions/state", "/api/my-work",
    "/api/purchase-orders/closure", "/api/po/pipeline", "/api/po/mine", "/api/po/lifecycle", "/api/data-health",
    # Projects, Schedule & Finance (read-only; writes stay strictly refused)
    "/api/projects", "/api/projects/ledger", "/api/projects/people",
    "/api/schedule/overview", "/api/finance/currency-audit",
    # Files (read-only through the viewed person's host item gate)
    "/api/files", "/api/files/original",
    "/api/files/pages", "/api/files/grid", "/api/files/grid/rows",
    # Assist / Autopilot / Memory / Work Log / Switches
    "/api/autopilot", "/api/autopilot/drafts", "/api/autopilot/schedules", "/api/autopilot/audit",
    "/api/autopilot/catalog", "/api/autopilot/colleagues",
    "/api/autopilot/scorecard", "/api/autopilot/time-saved",
    "/api/assist/workflows", "/api/assist/jobs",
    "/api/prepared", "/api/digests", "/api/instructions/recurring",
    "/api/memory", "/api/memory/people",
    "/api/work-log", "/api/work-log/autopilot-days", "/api/time-saved", "/api/actions/log",
    "/api/teams/connection",
    # Meetings
    "/api/brief/meetings", "/api/brief/weekly", "/api/meetings/action-items",
    # Insights
    "/api/insights", "/api/insights/all/stream", "/api/insights/pages", "/api/insight-news",
    # Documents & Templates
    "/api/templates", "/api/templates/learned", "/api/templates/suggest",
    "/api/templates/answer-bank", "/api/templates/repo", "/api/brand-kit",
    "/api/sharepoint/folders",
    # Records, Search & Trust
    "/api/records/views", "/api/records/list", "/api/biz/page", "/api/suggest",
    "/api/order", "/api/account",
    "/api/source", "/api/source/records", "/api/source/conversation", "/api/feeds", "/api/trust",
    # Ask history & optionality catalog (read-only; POST /api/ask remains refused)
    "/api/ask/chats", "/api/ask/optionality",
    # Alerts & Watching
    "/api/approvals", "/api/watch", "/api/alert-kinds", "/api/alerts/audience",
})
# Parameterized read-only GET/HEAD route prefixes allowed during View-As (every one
# enforces the viewed person's own door and writes nothing).
ROUTE_PREFIXES = (
    "/api/insights/",
    "/api/files/pages/",
    "/api/object/",
    "/api/page/",
    "/api/records/",
    "/api/explore/",
    "/api/history/",
    "/api/as-of/",
    "/api/object-section/",
    "/api/object-impact/",
    "/api/record-pack/",
    "/api/label-changes/",
    "/api/label-revisions/",
    "/api/brief/",
    "/api/meetings/follow-up/",
    "/api/assist/",
    "/api/autopilot/items/",
    "/api/autopilot/workflows/",
    "/api/prepared/",
    "/api/work-log/threads/",
    "/api/my-work/",
    "/api/projects/",
)
READ_ONLY = "Viewing as someone is read only: nothing can be sent, approved or logged as them."


def route_allowed(route: str) -> bool:
    """True when ``route`` is an allowed read-only View-As GET/HEAD path."""
    path = str(route or "").strip()
    if not path or ".." in path.split("/"):
        return False
    if path in ROUTES:
        return True
    if path.startswith("/api/alerts/") and path.endswith("/playbook"):
        return True
    return any(path.startswith(prefix) and len(path) > len(prefix) for prefix in ROUTE_PREFIXES)


# Exact local-part names of non-human service, system, and shared mailboxes excluded from
# the View-As picker and human-sender queues.
_SERVICE_LOCAL_EXACT = frozenset({
    "printer", "filezillasync", "sage300", "report-phishing", "qaqc", "dba", "uat",
    "order-confirmation", "info", "admin", "accounting", "cos", "noreply", "no-reply",
    "donotreply", "do-not-reply", "postmaster", "mailer-daemon", "scanner", "fax",
    "support", "billing", "helpdesk", "notifications", "notification", "alerts", "alert",
    "monitoring", "staging", "stage-rail", "maccount", "quarantine", "password-expiry",
    "svc", "service", "bot", "shared", "backup", "archive", "invoices", "invoice",
    "orders", "order", "ordersupport", "shipping", "ship", "shipmentconfirmation",
    "receiving", "warehouse", "torontowh", "purchasing", "purchase-order", "sourcing",
    "security", "compliance", "edi", "erp", "portal", "workbench", "api", "cron",
    "relay", "email-relay", "ap", "ar", "ltcustomercare", "customersupport",
    "adversereports", "crm", "designrequests", "machineshop", "meetpetralabx",
    "petgrooming", "qc-qa", "qcrequests", "qclabresults", "qms2", "rndlab",
    "tracking", "label", "mixing", "compounding", "steward", "technicalwriter",
    "documents",
})
_SERVICE_LOCAL_PREFIXES = (
    "noreply", "no-reply", "donotreply", "do-not-reply", "printer", "scanner",
    "filezilla", "sage300", "report-phishing", "order-confirmation", "qaqc",
    "plxbot-", "plxbot_", "svc-", "svc_", "service-", "service_", "uat-", "uat_",
    "bot-", "bot_", "stage-", "stage_", "staging-", "staging_",
)
_SERVICE_LOCAL_SUFFIXES = (
    "-archive", "_archive", "-bot", "_bot", "-sync", "_sync",
    "-service", "_service", "-svc", "_svc", "-mailbox", "_mailbox",
    "-shared", "_shared", "-noreply", "_noreply",
)
_SERVICE_LOCAL_RE = re.compile(r"^(?:csr\d+|qa\d*|qc\d*|ap\d+|ar\d+)$", re.IGNORECASE)


def is_service_mailbox(email: Optional[str]) -> bool:
    """True for obvious non-human service, system, or shared mailboxes that should not appear
    in the View-As person picker or human-sender feeds."""
    raw = str(email or "").strip().lower()
    if not raw or "@" not in raw:
        return False
    local = raw.split("@", 1)[0].strip()
    if not local:
        return True
    if local in _SERVICE_LOCAL_EXACT:
        return True
    if "archive" in local:
        return True
    if _SERVICE_LOCAL_RE.match(local):
        return True
    if local.startswith(_SERVICE_LOCAL_PREFIXES) or local.endswith(_SERVICE_LOCAL_SUFFIXES):
        return True
    return False


class Refused(Exception):
    def __init__(self, message: str, status: int = 403) -> None:
        super().__init__(message)
        self.message, self.status = message, status


def key_of(oid: str) -> str:
    return hashlib.sha256(f"plx-view-as:{oid.strip().lower()}".encode()).hexdigest()[:20]


def viewer_of(reader: Any) -> str:
    """Who viewed, for the audit: a stable opaque digest of the signed-in principals (the
    same person, the same value), so the file holds no object id or address."""
    principals = ",".join(sorted(str(p).lower() for p in
                                 (getattr(getattr(reader, "session", None), "principals", ())
                                  or ())))
    return "viewer:" + hashlib.sha256(f"plx-view-as-viewer:{principals}".encode()
                                      ).hexdigest()[:20]


def name_of(email: Optional[str], display_name: Optional[str] = None) -> str:
    shown = " ".join(str(display_name or "").split()).strip()
    if shown and "@" not in shown:
        return shown
    if email and "@" in email:
        return email.split("@", 1)[0].replace(".", " ").replace("_", " ").title()
    return "Employee"


# Internal sister-company domains in priority order (primary staff domain first).
# When the same employee has accounts on multiple sister domains (e.g. amrit@1hourafter.com
# and amrit@petrasoap.com), View-As deduplicates them to one entry preferring the lower index.
_SISTER_DOMAIN_PRIORITY: dict[str, int] = {
    "petrasoap.com": 0,
    "petralabx.com": 1,
    "petralabx.ca": 2,
    "1hourafter.com": 3,
    "1hourafter.ca": 4,
}
_INTERNAL_COMPANY_DOMAINS = frozenset(_SISTER_DOMAIN_PRIORITY)
_EXTERNAL_VENDOR_DOMAINS = frozenset({
    "dignitasdigital.com",
    "gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com",
    "live.com", "icloud.com", "me.com", "aol.com", "protonmail.com", "proton.me",
})
_EXTERNAL_VENDOR_NAMES = frozenset({
    "dignitas digital",
})


def is_external_account(email: Optional[str], display_name: Optional[str] = None, *,
                        internal_domains: Iterable[str] = ()) -> bool:
    """True for Entra B2B external guest accounts (#ext#), known external vendor/personal
    accounts (e.g. Dignitas Digital), or accounts outside the company's internal domains when
    company domains are active."""
    raw = str(email or "").strip().lower()
    disp = " ".join(str(display_name or "").split()).strip().lower()
    if disp and disp in _EXTERNAL_VENDOR_NAMES:
        return True
    if not raw or "@" not in raw:
        return False
    local, dom = raw.split("@", 1)
    local, dom = local.strip(), dom.strip()
    if "#ext#" in local or "#ext#" in raw:
        return True
    if dom in _EXTERNAL_VENDOR_DOMAINS:
        return True
    if "dignitas" in local or "dignitas" in dom:
        return True
    allowed = {str(d).strip().lower() for d in internal_domains if d}
    if allowed and dom not in allowed:
        return True
    return False


_BRAND_TAG_SUFFIX_RE = re.compile(r"\s*[\[(][^\]\)]{1,16}[\])]\s*$")


def _canonical_person_name(name: str) -> str:
    """Strip trailing brand/entity tags (e.g. ``Vince Alton [1HR]`` -> ``vince alton``)
    so sister-company accounts for the same employee collapse into one canonical entry."""
    return " ".join(_BRAND_TAG_SUFFIX_RE.sub("", str(name or "")).split()).strip().lower()


def _dedupe_sister_domain_people(
    entries: list[tuple[str, str, str, str]],
) -> list[tuple[str, str, str, str]]:
    """Collapse same-person duplicates across internal sister company domains (e.g.
    ``Amrit Dogra`` on ``1hourafter.com`` and ``petrasoap.com``, or ``Vince Alton [1HR]``
    on ``1hourafter.com`` and ``Vince Alton`` on ``petrasoap.com``) into a single entry,
    preferring the primary company domain (``petrasoap.com`` > ``petralabx.com`` >
    ``1hourafter.com``)."""
    by_name: dict[str, list[tuple[str, str, str, str]]] = {}
    for entry in entries:
        canon = _canonical_person_name(entry[3]) or entry[3].strip().lower()
        by_name.setdefault(canon, []).append(entry)
    kept: list[tuple[str, str, str, str]] = []
    for group in by_name.values():
        if len(group) == 1:
            kept.append(group[0])
            continue
        sister_entries: list[tuple[str, str, str, str]] = []
        other_entries: list[tuple[str, str, str, str]] = []
        for entry in group:
            email = entry[2].lower()
            dom = email.split("@", 1)[1] if "@" in email else ""
            if dom in _SISTER_DOMAIN_PRIORITY:
                sister_entries.append(entry)
            else:
                other_entries.append(entry)
        if sister_entries:
            sister_doms = {e[2].split("@", 1)[1].lower() for e in sister_entries if "@" in e[2]}
            if len(sister_doms) > 1:
                best = min(
                    sister_entries,
                    key=lambda e: (
                        _SISTER_DOMAIN_PRIORITY.get(e[2].split("@", 1)[1].lower(), 99),
                        e[2].lower(),
                        e[1],
                    ),
                )
                kept.append(best)
            else:
                kept.extend(sister_entries)
        kept.extend(other_entries)
    return kept


def _disambiguate_names(entries: list[tuple[str, str, str, str]]) -> dict[str, str]:
    """Given ``[(key, oid, email, base_name), ...]``, disambiguate colliding names with
    ``Name (domain)`` (or ``Name (email)`` if even domain collides)."""
    by_name: dict[str, list[tuple[str, str, str, str]]] = {}
    for entry in entries:
        by_name.setdefault(entry[3].lower(), []).append(entry)
    out: dict[str, str] = {}
    for group in by_name.values():
        if len(group) == 1:
            k, _oid, _email, base = group[0]
            out[k] = base
            continue
        domains = [e[2].split("@", 1)[1].lower() if "@" in e[2] else "" for e in group]
        dom_counts: dict[str, int] = {}
        for d in domains:
            dom_counts[d] = dom_counts.get(d, 0) + 1
        for (k, _oid, email, base), dom in zip(group, domains):
            if dom and dom_counts.get(dom, 0) == 1:
                out[k] = f"{base} ({dom})"
            elif email:
                out[k] = f"{base} ({email})"
            else:
                out[k] = base
    return out


class Audit:
    """``<state>/view-as/audit.jsonl``, appended under a lock; memory without a state dir."""

    def __init__(self, state_dir: Optional[Path]) -> None:
        self.path = Path(state_dir) / "view-as" / "audit.jsonl" if state_dir else None
        self.rows: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record(self, *, viewer: str, key: str, route: str, status: int) -> None:
        row = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds")
               .replace("+00:00", "Z"), "viewer": viewer, "viewed": key, "route": route,
               "status": status}
        with self._lock:
            if self.path is None:
                self.rows.append(row)
                return
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            keep_shared(self.path, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, sort_keys=True) + "\n")


class ViewAs:
    """Who the owner may view as and the reader to serve them with.

    ``candidates``: (object id, address) of every active Portal user; ``identity``: the
    view-as session of one object id expiring at a time (``session_identity.view_as_session``
    over the served resolver, which refuses an excluded employee again); ``excluded``: the
    people exclusion now, as a test of one object id (it names, or cannot clear, the id);
    raising, nobody is listed. Any of them missing: nobody can be viewed (fail closed)."""

    def __init__(self, *, candidates: Optional[Callable[[], Iterable[tuple]]] = None,
                 identity: Optional[Callable[[str, int], Any]] = None,
                 excluded: Optional[Callable[[], Callable[[str], bool]]] = None,
                 staff_names: Optional[Callable[[], dict[str, str]]] = None,
                 staff_meta: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
                 audit: Optional[Audit] = None, clock: Callable[[], float] = time.time) -> None:
        self.candidates, self.identity, self.excluded = candidates, identity, excluded
        self.staff_names = staff_names
        self.staff_meta = staff_meta
        self.audit = audit or Audit(None)
        self.clock = clock
        self._people: tuple[float, dict[str, tuple[str, str, str]]] | None = None
        self._meta_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return None not in (self.candidates, self.identity, self.excluded)

    def _staff_map(self) -> dict[str, str]:
        if not callable(self.staff_names):
            return {}
        try:
            raw = self.staff_names() or {}
        except Exception:  # noqa: BLE001 - best-effort display name enrichment
            return {}
        return {str(k).strip().lower(): str(v).strip() for k, v in raw.items() if k and v}

    def _staff_meta_map(self) -> dict[str, dict[str, Any]]:
        if not callable(self.staff_meta):
            return {}
        now = self.clock()
        with self._lock:
            if self._meta_cache and now - self._meta_cache[0] < PEOPLE_SECONDS:
                return self._meta_cache[1]
        try:
            raw = self.staff_meta() or {}
        except Exception:  # noqa: BLE001 - best-effort metadata enrichment
            raw = {}
        cleaned = {
            str(k).strip().lower(): dict(v)
            for k, v in raw.items()
            if k and isinstance(v, dict)
        }
        with self._lock:
            self._meta_cache = (now, cleaned)
        return cleaned

    def _table(self) -> dict[str, tuple[str, str, str]]:
        """key -> (object id, address, display_name) of everyone who may be viewed, kept a few minutes."""
        if not self.available:
            return {}
        now = self.clock()
        with self._lock:
            if self._people and now - self._people[0] < PEOPLE_SECONDS:
                return self._people[1]
        table: dict[str, tuple[str, str, str]] = {}
        try:
            rows = list(self.candidates())   # type: ignore[misc]
            test = self.excluded()   # type: ignore[misc]
        except Exception:  # noqa: BLE001 - no list or no exclusion: nobody
            rows, test = [], None

        def gone(oid: str) -> bool:
            try:
                return test is None or bool(test(oid))
            except Exception:  # noqa: BLE001 - undecidable: never viewed
                return True
        staff_map = self._staff_map()
        for row in rows:
            if len(row) >= 3:
                oid_raw, email_raw, explicit_name = row[0], row[1], row[2]
            else:
                oid_raw, email_raw, explicit_name = row[0], row[1], ""
            oid = str(oid_raw or "").strip().lower()
            if len(oid) != 36 or gone(oid):
                continue
            email = str(email_raw or "").strip().lower()
            staff_name = (
                str(explicit_name or "").strip()
                or staff_map.get(oid)
                or (staff_map.get(email) if email else "")
                or ""
            )
            table[key_of(oid)] = (oid, email, name_of(email, staff_name))
        with self._lock:
            self._people = (now, table)
        return table

    def people(self, owner_ids: Iterable[str]) -> list[dict[str, str]]:
        """Everyone the owner may view as now: the kept table re-asked of the people
        exclusion as it is now (a person excluded since the table was read is not named;
        no exclusion: nobody) (SEC-011). Excludes non-human service/shared mailboxes and
        disambiguates colliding display names by email domain."""
        mine = {str(i).lower() for i in owner_ids}
        try:
            test = self.excluded()   # type: ignore[misc]
        except Exception:  # noqa: BLE001 - undecidable: nobody listed
            return []
        if test is None:
            return []

        def gone(oid: str) -> bool:
            try:
                return bool(test(oid))
            except Exception:  # noqa: BLE001 - undecidable: not listed
                return True
        table = self._table()
        # Infer active company domains: when the tenant uses PLX's internal domains
        # (petrasoap.com / petralabx.com / 1hourafter.com), exclude external vendor domains
        # outside that set; synthetic test domains (e.g. plx.example) stay unaffected.
        all_domains = {
            email.split("@", 1)[1].lower()
            for (_oid, email, _display) in table.values()
            if "@" in email
        } | {
            ident.split("@", 1)[1].lower()
            for ident in mine
            if "@" in ident
        }
        internal_domains = _INTERNAL_COMPANY_DOMAINS if (all_domains & _INTERNAL_COMPANY_DOMAINS) else ()
        meta_map = self._staff_meta_map()

        def _is_contractor(oid: str, email: str) -> bool:
            m_info = meta_map.get(oid) or (meta_map.get(email) if email else None) or {}
            return bool(m_info.get("external_contractor"))

        eligible = [
            (k, oid, email, display)
            for k, (oid, email, display) in table.items()
            if oid not in mine
            and email not in mine
            and not gone(oid)
            and not is_service_mailbox(email)
            and not is_external_account(email, display, internal_domains=internal_domains)
            and not _is_contractor(oid, email)
        ]
        eligible = _dedupe_sister_domain_people(eligible)
        shown = _disambiguate_names(eligible)
        out: list[dict[str, Any]] = []
        for k, oid, email, _display in eligible:
            m_info = meta_map.get(oid) or (meta_map.get(email) if email else None) or {}
            entry: dict[str, Any] = {"key": k, "name": shown[k]}
            if email:
                entry["email"] = email
            if m_info.get("department"):
                entry["department"] = str(m_info["department"])
            if m_info.get("role"):
                entry["role"] = str(m_info["role"])
            out.append(entry)
        return sorted(out, key=lambda p: p["name"].lower())

    def named(self, key: str, owner_ids: Iterable[str]) -> Optional[tuple[str, str]]:
        """(object id, name) of the one person ``people`` lists now under ``key``, else
        None."""
        key = str(key or "").strip().lower()[:40]
        matched = next((p for p in self.people(owner_ids) if p["key"] == key), None)
        if matched is None:
            return None
        found = self._table().get(key)
        return (found[0], matched["name"]) if found else None

    def names_of(self, oids: Iterable[str]) -> dict[str, str]:
        """object id -> name, for the ids of active staff the people exclusion clears now
        (asked once, as ``people`` does); an id it does not clear, or does not hold, gets no
        name. Only names people a caller already lists: nobody is added by it."""
        wanted = {str(i).strip().lower() for i in oids}
        if not wanted:
            return {}
        try:
            test = self.excluded()   # type: ignore[misc]
        except Exception:  # noqa: BLE001 - undecidable: nobody named
            return {}
        if test is None:
            return {}
        out: dict[str, str] = {}
        for oid, email, display in self._table().values():
            if oid not in wanted:
                continue
            try:
                if test(oid):
                    continue
            except Exception:  # noqa: BLE001 - undecidable: not named
                continue
            out[oid] = display or name_of(email)
        return out

    def name_among(self, owner_ids: Iterable[str]) -> str:
        """The name of the first of these ids the table holds, else "A colleague"."""
        ids = {str(i).lower() for i in owner_ids}
        for oid, email, display in self._table().values():
            if oid in ids:
                return display or name_of(email)
        return "A colleague"

    def reader_for(self, owner: Any, key: str, *, method: str, route: str,
                   is_owner: Callable[[Any], bool], reader_type: Any) -> Any:
        """The reader to serve this view-as request with (rules: module doc), audited
        served or refused; ``Refused`` (403, or 404 for an unknown person)."""
        viewer = viewer_of(owner)
        key = str(key or "").strip().lower()[:40]

        def refuse(message: str, status: int = 403) -> Refused:
            try:
                self.audit.record(viewer=viewer, key=key, route=route, status=status)
            except OSError:
                pass   # refused either way
            return Refused(message, status)

        if method not in ("GET", "HEAD"):
            raise refuse(READ_ONLY)
        if not is_owner(owner):
            raise refuse("Only the owner can view as someone else.")
        if not route_allowed(route):
            raise refuse("That route is not available while viewing as someone else.")
        found = self._table().get(key)
        owner_ids = {str(i).lower() for i in getattr(owner.session, "identities", ()) or ()}
        if found is None or found[0] in owner_ids or found[1] in owner_ids:
            raise refuse("No such person to view as.", 404)
        oid, email, display = found
        if self._excluded_now(oid):
            raise refuse("That person cannot be viewed now.", 404)
        try:
            session = self.identity(oid, int(self.clock()) + SESSION_SECONDS)  # type: ignore[misc]
        except Exception:  # noqa: BLE001 - refused now (inactive, excluded, no access)
            raise refuse("That person cannot be viewed now.", 404) from None
        if not getattr(session, "view_as", False):
            raise refuse("That person cannot be viewed now.", 404)
        try:
            self.audit.record(viewer=viewer, key=key, route=route, status=200)
        except OSError:
            raise Refused("The view could not be audited, so it is not shown.", 503) from None
        return reader_type(session, getattr(owner, "mode", "entra"), display or name_of(email), email)

    def warm_reader(self, owner: Any, key: str, *, is_owner: Callable[[Any], bool],
                    reader_type: Any) -> Any:
        """Build the viewed ``Reader`` after ``mark('start')`` has already audited the view-as
        transition, strictly for pre-deciding that person's door ahead of their first GET.
        Returns ``None`` on any refusal or exclusion (fail closed, no extra audit row)."""
        if not is_owner(owner):
            return None
        key = str(key or "").strip().lower()[:40]
        found = self._table().get(key)
        owner_ids = {str(i).lower() for i in getattr(owner.session, "identities", ()) or ()}
        if found is None or found[0] in owner_ids or found[1] in owner_ids:
            return None
        oid, email, display = found
        if self._excluded_now(oid):
            return None
        try:
            session = self.identity(oid, int(self.clock()) + SESSION_SECONDS)  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            return None
        if not getattr(session, "view_as", False):
            return None
        return reader_type(session, getattr(owner, "mode", "entra"), display or name_of(email), email)

    def _excluded_now(self, oid: str) -> bool:
        """The people exclusion asked now (not the cached list): excluded, or undecidable."""
        try:
            test = self.excluded()   # type: ignore[misc]
            return test is None or bool(test(oid))
        except Exception:  # noqa: BLE001 - undecidable: never viewed
            return True

    def mark(self, owner: Any, key: str, event: str, *, is_owner: Callable[[Any], bool]
             ) -> None:
        """Audit the owner starting or stopping a view (``event``: start or stop).
        ``Refused``: not the owner (403), starting on someone who cannot be viewed (404),
        the audit not written (503). Stopping needs no viewable person: it is always
        recorded for the owner."""
        viewer, key = viewer_of(owner), str(key or "").strip().lower()[:40]
        route = f"view-as:{event}"

        def refuse(message: str, status: int) -> Refused:
            try:
                self.audit.record(viewer=viewer, key=key, route=route, status=status)
            except OSError:
                pass
            return Refused(message, status)

        if event not in ("start", "stop"):
            raise refuse("No such view-as event.", 404)
        if not is_owner(owner):
            raise refuse("Only the owner can view as someone else.", 403)
        if event == "start":
            found = self._table().get(key)
            if found is None or self._excluded_now(found[0]):
                raise refuse("No such person to view as.", 404)
        try:
            self.audit.record(viewer=viewer, key=key, route=route, status=200)
        except OSError:
            raise Refused("The view could not be audited.", 503) from None
