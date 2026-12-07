"""The Team view (``/api/team``, ``/api/team/{key}``): each person's activity across systems,
their open work and who they work with, served from the precomputed snapshot
(``operating.team_activity``) and the run's inbox, so a page reads in well under a second.

Who sees whom (2026-11-11), decided per request from the signed-in
session only (nothing in a request can claim it):

* the owner-open reader (``ReadPolicy.unrestricted``) and the readers ``PLX_TEAM_VIEW_READERS``
  names (object ids or addresses) see everyone;
* every other reader sees only their own row;
* the people ``PLX_TEAM_HIDDEN_PEOPLE`` names (the owner) are in no row, no drill-down and
  no partner list, for every reader, themselves included. Fail closed: with it unset, the
  owner-open reader's own ids are hidden and every other reader sees only their own row;
* the people exclusion fails closed: a person it does not clear, or every person while it
  is unavailable, is shown to nobody.

A row's ``key`` is an opaque handle (a digest of the object id), so no id reaches a page or
a URL. Open items come from the reader's own trimmed alert list, so a marked item they cannot
open is counted (``withheld``), never shown.

The productivity tracker (AUDIT2-12; the measure decided under Internal
only, the owner hidden). Each row's ``weeks``: the last four Monday weeks (US Eastern, the
current one cut at the snapshot's day) of **done** (everything they sent or did: mail sent,
Teams messages, meetings and each system's recorded actions; mail received is what **came
in**, not work), **closed** (their alerts resolved that week), the **median reply** and the
replies it rests on, and **time saved** (the work log's estimate, joined per request by the
API: everyone's for the owner only, as ``/api/time-saved``; a named Team reader sees only
their own, other rows null). **Waiting** is the row's open replies, tasks and alerts now. No
single blended score: a score would rank people by what the captured systems happen to see
(floor, lab and phone work are not seen), so the tracker shows the parts side by side.
"""

from __future__ import annotations
from operating.crypto.comms import relation as _comms_rel

from collections import Counter
from datetime import date, timedelta
import hashlib
import json
import logging
import os
import re
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional

from operating.file_modes import keep_shared
from . import team_accounts as ta_accounts
from operating import briefs as br
from . import models as m
from .auth import Reader
from .errors import UserFacing
from .page_core import clean_person, clean_subject, clean_text

LOG = logging.getLogger(__name__)

READERS_ENV = "PLX_TEAM_VIEW_READERS"
HIDDEN_ENV = "PLX_TEAM_HIDDEN_PEOPLE"
FILE_ENV = "PLX_TEAM_ACTIVITY_FILE"
# what counts as work done in the tracker: every channel but mail they received
DONE_CHANNELS = frozenset(("mail_sent", "teams", "meetings", "mc_approvals", "mc_questions",
                           "mc_tasks", "planner", "sharepoint", "filemaker", "bc", "portal", "sage"))
NOTE = "Mail, Teams, meetings and the systems that record who did what. Floor, lab and phone work is not seen."

_CACHE: dict[str, tuple[float, Any]] = {}
_LOCK = threading.Lock()
TEAM_CACHE_TTL_SECONDS = 60.0
TEAM_CACHE_STALE_SECONDS = 300.0
_INBOX_COUNTS_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Counter]]] = {}
_PG_DOMAINS_CACHE: dict[tuple[Any, ...], tuple[float, tuple[str, ...]]] = {}
_PARTS_CACHE: dict[tuple[Any, ...], tuple[float, Any]] = {}
_PARTS_INFLIGHT: dict[tuple[Any, ...], threading.Event] = {}
_PARTS_REFRESHING: set[tuple[Any, ...]] = set()
_PARTS_LOCK = threading.Lock()

# guard-ok: filters printer/bot/UAT/noreply tenant accounts from Team roster display only (never affects ACLs)
_NON_HUMAN_LOCAL_RE = re.compile(
    r"^(?:printer|noreply|no-reply|donotreply|do-not-reply|mailer-daemon|"
    r"postmaster|bounces?|scanner|copier|fax|notifications?|automated|"
    r"quarantine|calendar-notification|uat|test|testing|sandbox|staging|"
    r"demo|qa|bot|service-?account|svc)(?:[._+-].*)?$",
    re.IGNORECASE,
)
# guard-ok: filters known UAT/sandbox display names from Team roster display only (never affects ACLs)
_NON_HUMAN_NAME_RE = re.compile(
    r"^(?:uat\s+testing|test\s+account|test\s+user|qa\s+testing|sandbox|demo\s+user)$",
    re.IGNORECASE,
)
_EXTERNAL_PERSONAL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com",
    "hotmail.com", "outlook.com", "live.com", "msn.com",
    "icloud.com", "me.com", "aol.com", "protonmail.com", "proton.me",
})


def clear_cache() -> None:
    """Clear in-memory Team aggregation caches (intended for tests)."""
    with _PARTS_LOCK:
        _INBOX_COUNTS_CACHE.clear()
        _PG_DOMAINS_CACHE.clear()
        _PARTS_CACHE.clear()
        _PARTS_INFLIGHT.clear()
        _PARTS_REFRESHING.clear()


def _path_mtime(path: Optional[Path]) -> Optional[float]:
    if path is None:
        return None
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None


def _is_non_human_or_external_account(
    row: Mapping[str, Any],
    domains: Iterable[str] = (),
) -> bool:
    """True for automated/device/test accounts (printer@, noreply@, uat@, UAT Testing),
    Entra B2B external guest accounts (#ext#@), or external personal-mail non-staff
    accounts (@gmail.com, @yahoo.com, etc.) with no non-guest internal company address."""
    own = {str(d).strip().lower() for d in domains if str(d or "").strip()}
    name = str(row.get("name") or "").strip().lower()
    if _NON_HUMAN_NAME_RE.match(name):
        return True
    if "@" in name:
        nlocal, _, ndom = name.partition("@")
        if _NON_HUMAN_LOCAL_RE.match(nlocal) or "#ext#" in nlocal:
            return True
        if ndom in _EXTERNAL_PERSONAL_DOMAINS and not row.get("addresses"):
            return True
    elif _NON_HUMAN_LOCAL_RE.match(name) and not row.get("addresses"):
        return True

    raw_addrs = [str(a).strip().lower() for a in (row.get("addresses") or ()) if str(a or "").strip()]
    addrs = [a for a in raw_addrs if "@" in a]
    if not addrs:
        return False
    parsed = [(a.partition("@")[0], a.partition("@")[2]) for a in addrs]
    if all(_NON_HUMAN_LOCAL_RE.match(local) for local, _dom in parsed):
        return True
    has_internal = bool(
        own and any(
            dom in own and "#ext#" not in local and not _NON_HUMAN_LOCAL_RE.match(local)
            for local, dom in parsed
        )
    )
    if not has_internal and all(
        "#ext#" in local or dom in _EXTERNAL_PERSONAL_DOMAINS
        for local, dom in parsed
    ):
        return True
    return False


def _primary_address(row: Mapping[str, Any]) -> Optional[str]:
    """Choose the cleanest non-guest, non-onmicrosoft address for disambiguating duplicate names."""
    addrs = [
        str(a).strip().lower()
        for a in (row.get("addresses") or ())
        if isinstance(a, str) and "@" in a and "#ext#@" not in a.lower()
    ]
    if not addrs:
        return None
    non_onms = [a for a in addrs if not a.endswith(".onmicrosoft.com")]
    return (non_onms or addrs)[0]


def _disambiguate_name(oid: str, people: Mapping[str, Mapping[str, Any]], shown: Iterable[str]) -> str:
    """When two or more shown rows share the same display name (e.g. duplicate ``info``
    mailboxes), disambiguate with the account's full email address."""
    row = people[oid]
    base = str(row.get("name") or "").strip()
    low = base.lower()
    dup = sum(1 for o in shown if str(people[o].get("name") or "").strip().lower() == low) > 1
    if not dup:
        return base
    addr = _primary_address(row)
    if not addr:
        return base
    local, _, _dom = addr.partition("@")
    if local == low or "@" in base:
        return addr
    return f"{base} ({addr})"


def key_of(oid: str) -> str:
    return hashlib.sha256(f"plx-team:{oid.lower()}".encode()).hexdigest()[:16]


def _listed(name: str) -> frozenset[str]:
    return frozenset(v.strip().lower() for v in (os.environ.get(name) or "").split(",")
                     if v.strip())


OWNER_IDS_FILE = "team-owner-ids.json"
_OID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _learned_owners(path: Optional[Path]) -> frozenset[str]:
    try:
        data = json.loads(Path(path).read_text()) if path else []
    except (OSError, ValueError, TypeError):
        return frozenset()
    return frozenset(v for v in data if isinstance(v, str) and _OID_RE.fullmatch(v)) \
        if isinstance(data, list) else frozenset()


def _learn_owner(path: Optional[Path], oids: Iterable[str]) -> None:
    """Keep the object ids of an owner-open session (the one owner test) so every later
    reader's views hide the owner without any setting."""
    new = {o.lower() for o in oids if _OID_RE.fullmatch(o.lower())}
    if path is None or not new:
        return
    with _LOCK:
        have = _learned_owners(path)
        if new <= have:
            return
        try:
            tmp = Path(str(path) + ".tmp")
            tmp.write_text(json.dumps(sorted(have | new)))
            keep_shared(tmp, 0o600)
            os.replace(tmp, path)
        except OSError:
            pass


_SAME_PERSON: dict[tuple[int, tuple[str, ...]], dict[str, frozenset[str]]] = {}


def _same_person(people: Mapping[str, Any], domains: Iterable[str]
                 ) -> dict[str, frozenset[str]]:
    """Per object id, every object id of the same person by ``merge_identities``' rules (the
    one definition of who one person is here), computed once per snapshot."""
    key = (id(people), tuple(sorted(str(d).lower() for d in domains)))
    with _LOCK:
        held = _SAME_PERSON.get(key)
    if held is not None:
        return held
    _merged, _counts, members = merge_identities(people, list(people), {}, key[1])
    # ids compare lower-case here, as every hidden id is kept
    groups = {o.lower(): frozenset(x.lower() for x in ms) for ms in members.values() for o in ms}
    with _LOCK:
        if len(_SAME_PERSON) > 4:
            _SAME_PERSON.clear()
        _SAME_PERSON[key] = groups
    return groups


def hidden_people(env_values: Iterable[str], learned: Iterable[str],
                  people: Optional[Mapping[str, Any]] = None,
                  domains: Iterable[str] = ()) -> frozenset[str]:
    """Object ids shown to nobody: ``PLX_TEAM_HIDDEN_PEOPLE`` (object ids or e-mail
    addresses; an address is resolved through the snapshot's addresses, one that resolves
    to nobody hides nobody) and the owner ids kept from owner sessions, each with every
    other account of the same person (``merge_identities`` over the snapshot and its
    ``domains``): a hidden person's second account is that person, never a row of its own."""
    out = {str(v).lower() for v in learned}
    by_address = {a: o for o, row in (people or {}).items()
                  for a in (row.get("addresses") or ())}
    for value in env_values:
        v = value.strip().lower()
        if _OID_RE.fullmatch(v):
            out.add(v)
        elif v in by_address:
            out.add(str(by_address[v]).lower())
    if out and people:
        same = _same_person(people, domains)
        out |= {o for h in list(out) for o in same.get(h, ())}
    return frozenset(out)


def snapshot(path: Optional[Path]) -> Optional[dict[str, Any]]:
    """The team snapshot (``team_activity.load``), parsed once per file change."""
    from operating import team_activity as ta
    if path is None:
        return None
    try:
        stamp = Path(path).stat().st_mtime
    except OSError:
        return None
    with _LOCK:
        held = _CACHE.get(str(path))
        if held and held[0] == stamp:
            return held[1]
    data = ta.load(Path(path))
    with _LOCK:
        _CACHE[str(path)] = (stamp, data)
    return data


def _sum(days: Mapping[str, Mapping[str, int]], start: date, until: date) -> dict[str, int]:
    out: Counter = Counter()
    for day, counts in days.items():
        if start.isoformat() <= day <= until.isoformat():
            out.update({k: int(v) for k, v in counts.items()})
    return {k: v for k, v in out.items() if v}


CLOSED_ON = "closed_on:"     # open_counts key prefix: alerts closed on that day


def tracker_weeks(row: Mapping[str, Any], *, until: date,
                  open_: Mapping[str, int]) -> list[dict[str, Any]]:
    """The productivity tracker (AUDIT2-12): per Monday week, the current one last and cut
    at ``until``: work done (everything they sent or did in a system), messages received,
    alerts closed, the median reply time and the replies it rests on. Time saved is joined
    in by the API from the work log (``attach_saved``); waiting is the row's open counts."""
    from operating import team_activity as ta
    days = row.get("days") or {}
    replies = row.get("reply_weeks") or {}
    out = []
    for start in ta.week_starts(until):
        end = min(start + timedelta(days=6), until)
        counts = _sum(days, start, end)
        closed = sum(int(v) for k, v in open_.items() if k.startswith(CLOSED_ON)
                     and start.isoformat() <= k[len(CLOSED_ON):] <= end.isoformat())
        reply = replies.get(start.isoformat()) or {}
        out.append({"week": start.isoformat(), "to": end.isoformat(),
                    "partial": end < start + timedelta(days=6),
                    "done": sum(n for c, n in counts.items() if c in DONE_CHANNELS),
                    "received": counts.get("mail_received", 0), "closed": closed,
                    "reply_minutes": reply.get("median"), "replies": int(reply.get("n") or 0),
                    "saved_minutes": None})
    return out


def attach_saved(people: Iterable[Any], found: Optional[Mapping[str, Any]],
                 reader_key: Optional[str] = None) -> None:
    """Fills each person's (``TeamPerson`` models already shown to the reader) weekly ``saved_minutes`` from ``work_log.time_saved``
    (keyed by the reader's principals, which name their object ids). Only rows already in
    the view get a figure (the owner, hidden, never does); a week the log has no row for
    stays None (not counted), a counted week with nothing used is 0. ``reader_key``: the
    log was read for that reader alone, so only their own row gets a figure."""
    from operating.proactive_commitments import owner_ids
    if found is None:
        return
    by_key: dict[str, dict[str, int]] = {}
    for person in found.get("people") or ():
        weeks = {str(w.get("start")): int(w.get("minutes") or 0) for w in person.get("weeks") or ()}
        for oid in owner_ids(str(person.get("reader") or "")):
            slot = by_key.setdefault(key_of(oid), {})
            for start, minutes in weeks.items():
                slot[start] = slot.get(start, 0) + minutes
    counted = {str(s) for s in found.get("weeks") or ()}
    only = None if reader_key is None else {key_of(o) for o in owner_ids(reader_key)}
    for person in people:
        if only is not None and person.key not in only:
            continue
        mine = by_key.get(person.key, {})
        for week in person.weeks:
            if week.week in counted:
                week.saved_minutes = mine.get(week.week, 0)


LIST_WEEKS = 2   # tracker weeks per person in the Team list (the drill-down has all four)


def _clean_csv(value: Optional[str]) -> Optional[str]:
    if not value:
        return value
    parts: list[str] = []
    seen: set[str] = set()
    for raw in str(value).split(","):
        cleaned = clean_text(raw)
        if not cleaned or cleaned.lower() in seen:
            continue
        seen.add(cleaned.lower())
        parts.append(cleaned)
    return ", ".join(parts) if parts else None


def person_row(oid: str, row: Mapping[str, Any], *, until: date, team: Optional[str],
               open_: Mapping[str, int], is_self: bool, shared: bool = False) -> dict[str, Any]:
    from operating import team_activity as ta
    days = row.get("days") or {}
    trend = [sum(int(v) for v in (days.get((until - timedelta(days=i)).isoformat()) or {}
                                  ).values()) for i in range(27, -1, -1)]
    roles = list(dict.fromkeys(
        _clean_csv(ta.ROLE_LABELS[r]) or ta.ROLE_LABELS[r]
        for r in row.get("roles") or () if r in ta.ROLE_LABELS
    ))
    reply, n = row.get("reply") or {}, row.get("reply_n") or {}
    name = clean_text(row.get("name")) or str(row.get("name") or "")
    start7 = (until - timedelta(days=6)).isoformat()
    end7 = until.isoformat()
    closed_7_from_dates = sum(
        int(v) for k, v in open_.items()
        if k.startswith(CLOSED_ON) and start7 <= k[len(CLOSED_ON):] <= end7
    )
    alerts_closed_7 = max(int(open_.get("alerts_closed_7", 0) or 0), closed_7_from_dates)
    return {"key": key_of(oid), "name": name, "self": is_self, "shared": shared,
            "team": _clean_csv(team or row.get("department") or row.get("job_title") or row.get("title")),   # a derived role is a role, never a team
            "roles": roles,
            "d7": _sum(days, until - timedelta(days=6), until),
            "d28": _sum(days, until - timedelta(days=27), until),
            "awaiting_reply": open_.get("awaiting_reply", 0), "tasks": open_.get("tasks", 0),
            "alerts": open_.get("alerts", 0), "alerts_closed": open_.get("alerts_closed", 0),
            "alerts_closed_7": alerts_closed_7,
            "reply_minutes_7": reply.get("7"), "reply_minutes_28": reply.get("28"),
            "replies_7": int(n.get("7") or 0),
            "replies_28": int(n.get("28") or 0), "trend": trend,
            "hours": [int(h) for h in (row.get("hours") or [0] * 24)][:24],
            "weeks": tracker_weeks(row, until=until, open_=open_)}


def open_counts(rows: Iterable[Mapping[str, Any]], closed: Iterable[Mapping[str, Any]],
                owner_kinds: Iterable[str]) -> dict[str, Counter]:
    from operating import inbox_triage as it
    per: dict[str, Counter] = {}
    for row in rows:
        if row.get("owner"):
            per.setdefault(row["owner"], Counter())[it.bucket_of(row.get("kind"),
                                                                 owner_kinds)] += 1
    for row in closed:
        if row.get("owner"):
            mine = per.setdefault(row["owner"], Counter())
            mine["alerts_closed"] += 1
            if row.get("resolved_on"):
                mine[CLOSED_ON + str(row["resolved_on"])] += 1
    return per


_NAME_RANK = {"teams": 0, "calendar": 1, "address": 2}
# guard-ok: strips trailing department/role display suffix when merging duplicate Team person rows
_ROLE_NAME_SUFFIX_RE = re.compile(
    r"\s+(?:ap|ar|hr|qa|qc|it|ops|admin|finance|sales|billing|shipping|warehouse|purchasing)$",
    re.IGNORECASE,
)


def _canonical_person_base_name(row: Mapping[str, Any]) -> Optional[str]:
    """Normalized multi-word person name for identity merging, stripping trailing role tags
    such as 'AP' ('Roshanthy Nicholas AP' -> 'roshanthy nicholas'). Returns None for
    single-word names, address-only rows, or group mailboxes."""
    if row.get("group_address") or row.get("name_from") not in ("teams", "calendar"):
        return None
    raw = clean_text(row.get("name")) or str(row.get("name") or "").strip()
    if not raw or "@" in raw:
        return None
    stripped = _ROLE_NAME_SUFFIX_RE.sub("", raw).strip()
    low = " ".join(stripped.lower().split())
    parts = low.split()
    if len(parts) < 2:
        return None
    return low


def _has_internal_domain(row: Mapping[str, Any], own: frozenset[str]) -> bool:
    if not own:
        return False
    for a in row.get("addresses") or ():
        local, _, dom = str(a).lower().partition("@")
        if local and dom in own and "#ext#" not in local:
            return True
    return False


def _is_ext_guest_row(row: Mapping[str, Any]) -> bool:
    return any("#ext#@" in str(a).lower() for a in (row.get("addresses") or ()))


def merge_identities(people: Mapping[str, Mapping[str, Any]], shown: Iterable[str],
                     counts: Mapping[str, Counter], domains: Iterable[str] = ()
                     ) -> tuple[dict[str, dict[str, Any]], dict[str, Counter], dict[str, frozenset[str]]]:
    """One row per person: the snapshot keeps one row per directory object, and one person
    can hold several (a work address and a second brand's address, a tenant sign-in, a
    calendar alias, or an Entra B2B guest alias).

    Two non-group rows are merged into one person when ``domains`` is known and any of:
    1. They share the local part of an address at one of the directory's own ``domains``,
       at least one has a Teams display name, and the other has either no name (address only)
       or the same Teams name (at most one name-less row per local part).
    2. Both have internal addresses at ``domains`` and share the same multi-word human name
       (from Teams or Calendar, stripping trailing role suffixes such as 'AP', e.g.
       'Vince Alton' + 'Vince Alton', 'Greg Mitchell' + 'Greg Mitchell',
       'Roshanthy Nicholas' + 'Roshanthy Nicholas AP').
    3. An Entra B2B guest row (``#ext#@``) shares an email local part with a Teams-named
       internal row whose single-word name is the first name of the guest's multi-word name
       (e.g. 'Rishi' + 'Rishi Rais').

    Two rows with no Teams/Calendar full name are never joined (role mailboxes like info@ at
    two brands stay apart), nor is a Calendar row joined to a name-less address row.
    Counts add; the reply times of the row with the most replies stand (a median cannot be
    added); partners are re-pointed to the merged rows. Returns (people with the merged rows,
    their open counts, representative -> members)."""
    own = frozenset(str(d).lower() for d in domains)
    shown = [o for o in shown if o in people]
    parent = {o: o for o in shown}

    def find(o: str) -> str:
        while parent[o] != o:
            parent[o] = parent[parent[o]]
            o = parent[o]
        return o

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    def named(o: str) -> Optional[str]:
        row = people[o]
        return str(row.get("name")).strip().lower() if row.get("name_from") == "teams" else None

    by_local: dict[str, list[str]] = {}
    for oid in shown:
        for a in people[oid].get("addresses") or ():
            local, _, dom = str(a).lower().partition("@")
            if local and dom in own and not people[oid].get("group_address"):
                by_local.setdefault(local, []).append(oid)
    # Rule 1: same internal local part with one Teams display name (+ at most one address-only row)
    for oids in by_local.values():
        oids = list(dict.fromkeys(oids))
        anchors = [o for o in oids if people[o].get("name_from") == "teams"]
        plain = [o for o in oids if people[o].get("name_from") == "address"]
        # one Teams name in the bucket, and at most one name-less row: two name-less rows
        # sharing a local part may be two people or one role mailbox, so none is joined
        if len({named(o) for o in anchors}) != 1:
            continue   # no Teams name, or two that differ
        if len(plain) > 1:
            plain = []
        if len(anchors) + len(plain) < 2:
            continue
        for other in anchors[1:] + plain:
            union(anchors[0], other)

    # Rule 2: identical multi-word full name (Teams/Calendar, ignoring trailing role tags like 'AP')
    # across internal company domains (e.g. Vince Alton, Greg Mitchell, Roshanthy Nicholas / AP)
    if own:
        by_fullname: dict[str, list[str]] = {}
        for oid in shown:
            row = people[oid]
            if not _has_internal_domain(row, own) or _is_ext_guest_row(row):
                continue
            base = _canonical_person_base_name(row)
            if base:
                by_fullname.setdefault(base, []).append(oid)
        for oids in by_fullname.values():
            oids = list(dict.fromkeys(oids))
            if len(oids) < 2:
                continue
            for other in oids[1:]:
                union(oids[0], other)

        # Rule 3: Entra B2B #ext#@ guest duplicate of a Teams-named internal person with matching
        # email local part and matching first name (e.g. 'Rishi' + 'Rishi Rais')
        teams_by_local: dict[str, list[str]] = {}
        for oid in shown:
            row = people[oid]
            if row.get("group_address") or row.get("name_from") != "teams" or _is_ext_guest_row(row):
                continue
            for a in row.get("addresses") or ():
                local, _, dom = str(a).lower().partition("@")
                if local and dom in own and "#ext#" not in local:
                    teams_by_local.setdefault(local, []).append(oid)
        for oid in shown:
            row = people[oid]
            if row.get("group_address") or not _is_ext_guest_row(row):
                continue
            g_name = " ".join(str(row.get("name") or "").strip().lower().split())
            if not g_name:
                continue
            g_locals = {
                str(a).lower().partition("@")[0]
                for a in (row.get("addresses") or ())
                if "@" in str(a) and "#ext#" not in str(a).lower()
            }
            for gl in g_locals:
                cands = list(dict.fromkeys(teams_by_local.get(gl) or ()))
                if len(cands) != 1:
                    continue
                t_oid = cands[0]
                t_name = " ".join(str(people[t_oid].get("name") or "").strip().lower().split())
                if t_name and (g_name == t_name or g_name.startswith(t_name + " ")):
                    union(t_oid, oid)
                    break

    groups: dict[str, list[str]] = {}
    for oid in shown:
        groups.setdefault(find(oid), []).append(oid)
    for members in groups.values():
        members.sort(key=lambda o: (
            1 if _is_ext_guest_row(people[o]) else 0,
            _NAME_RANK.get(str(people[o].get("name_from")), 3),
            1 if _ROLE_NAME_SUFFIX_RE.search(str(people[o].get("name") or "").strip()) else 0,
            o,
        ))
    alias = {m: members[0] for members in groups.values() for m in members}
    merged = {o: people[o] for o in people if o not in alias}
    new_counts: dict[str, Counter] = {o: c for o, c in counts.items() if o not in alias}
    members_of: dict[str, frozenset[str]] = {}
    for members in groups.values():
        rep = members[0]
        members_of[rep] = frozenset(members)
        rows = [people[o] for o in members]
        days: dict[str, Counter] = {}
        hours = [0] * 24
        for row in rows:
            for d, c in (row.get("days") or {}).items():
                days.setdefault(d, Counter()).update({k: int(v) for k, v in c.items()})
            for i, h in enumerate((row.get("hours") or [])[:24]):
                hours[i] += int(h)
        best = max(rows, key=lambda r: int((r.get("reply_n") or {}).get("28") or 0))
        partners: Counter = Counter()
        for row in rows:
            for o, n in (row.get("with") or {}).items():
                target = alias.get(o, o)
                if target != rep:
                    partners[target] += int(n)
        row0 = dict(rows[0])
        # If the representative has a single-word first name (e.g. 'Rishi') and a merged
        # member carries the full multi-word name ('Rishi Rais'), prefer the full name.
        rep_name = str(row0.get("name") or "").strip()
        if rep_name and " " not in rep_name:
            for r in rows[1:]:
                cand = str(r.get("name") or "").strip()
                if cand and cand.lower().startswith(rep_name.lower() + " ") and not _ROLE_NAME_SUFFIX_RE.search(cand):
                    row0["name"] = cand
                    break
        row0.update({
            "roles": sorted({r for row in rows for r in row.get("roles") or ()}),
            "department": next((r.get("department") for r in rows if r.get("department")), None),
            "addresses": sorted({a for row in rows for a in row.get("addresses") or ()})[:10],
            "days": {d: dict(c) for d, c in sorted(days.items())}, "hours": hours,
            "reply": best.get("reply"), "reply_n": best.get("reply_n"),
            "reply_weeks": best.get("reply_weeks"), "with": dict(partners.most_common())})
        merged[rep] = row0
        total: Counter = Counter()
        for o in members:
            total.update(counts.get(o, Counter()))
        if total:
            new_counts[rep] = total
    for row in merged.values():   # a partner row merged into another is that row
        if row.get("with"):
            tally: Counter = Counter()
            for o, n in row["with"].items():
                tally[alias.get(o, o)] += int(n)
            row["with"] = dict(tally.most_common())
    return merged, new_counts, members_of


def _action_channel(system: str, kind: str) -> Optional[str]:
    """Map an ``assist.actions`` (system, kind) pair to a TeamView channel key."""
    s = str(system or "").strip().lower()
    k = str(kind or "").strip().lower()
    if k == "mail_sent" or s == "mail":
        return "mail_sent"
    if k == "teams_sent" or s == "teams":
        return "teams"
    if k == "sharepoint_edit" or s == "sharepoint":
        return "sharepoint"
    if s == "filemaker" or k.startswith("filemaker"):
        return "filemaker"
    if s == "sage" or k.startswith("sage"):
        return "sage"
    if s == "planner" or k.startswith("planner"):
        return "planner"
    if k in ("approval", "mc_approval", "mc_approvals") or (s == "mission_control" and "approv" in k):
        return "mc_approvals"
    if k in ("question", "mc_question", "mc_questions") or (s == "mission_control" and "question" in k):
        return "mc_questions"
    if s == "mission_control":
        return "mc_tasks"
    if s == "bc":
        return "bc"
    if s == "portal":
        return "portal"
    if s == "calendar" or k.startswith("meeting"):
        return "meetings"
    return None


def enrich_from_pg(
    pg: Any,
    people: Mapping[str, Mapping[str, Any]],
    counts: Mapping[str, Counter],
    members: Mapping[str, frozenset[str]],
    *,
    until: date,
) -> tuple[dict[str, dict[str, Any]], dict[str, Counter], date]:
    """Enrich Team rows with live Postgres aggregates from ``assist.actions`` (human-only),
    ``assist.matters`` (open count and 14-day closed throughput), and ``biz.meetings``
    (non-cancelled, non-excluded meetings) without forcing a ``0`` meetings key for people
    with no calendar capture. Safe no-op when tables are absent or PG is unavailable."""
    out_people: dict[str, dict[str, Any]] = {
        k: {**v, "days": {d: dict(c) for d, c in (v.get("days") or {}).items()}}
        for k, v in people.items()
    }
    out_counts: dict[str, Counter] = {k: Counter(v) for k, v in counts.items()}
    if pg is None or not out_people:
        return out_people, out_counts, until

    # Map every lower-cased member oid and address -> representative oid
    oid_to_rep: dict[str, str] = {}
    addr_to_rep: dict[str, str] = {}
    for rep, ms in members.items():
        if rep not in out_people:
            continue
        oid_to_rep[rep.lower()] = rep
        for m_oid in ms:
            oid_to_rep[str(m_oid).lower()] = rep
        for addr in out_people[rep].get("addresses") or ():
            a = str(addr or "").strip().lower()
            if a and a not in addr_to_rep:
                addr_to_rep[a] = rep

    from datetime import datetime, timezone
    today = date.today()
    window_start = min(until, today) - timedelta(days=35)
    latest_day = until

    from contextlib import nullcontext
    tx_fn = getattr(pg, "transaction", None)
    def _subtx() -> Any:
        return tx_fn() if callable(tx_fn) else nullcontext()

    has_actions = False
    try:
        with _subtx():
            has_actions = bool(pg.execute("SELECT to_regclass('assist.actions') IS NOT NULL").fetchone()[0])
    except Exception:  # noqa: BLE001
        LOG.debug("team_view: assist.actions presence check failed", exc_info=True)
        has_actions = False

    if has_actions:
        try:
            with _subtx():
                since_ts = datetime(window_start.year, window_start.month, window_start.day, tzinfo=timezone.utc)
                pg_days: dict[str, dict[str, Counter]] = {}
                for person, system, kind, day, n in pg.execute(
                    "SELECT lower(person), system, kind, "
                    "(at AT TIME ZONE 'America/New_York')::date AS day, count(*) "
                    "FROM assist.actions "
                    "WHERE coalesce(not_human, '') = '' AND at >= %s "
                    "GROUP BY 1, 2, 3, 4",
                    (since_ts,),
                ).fetchall():
                    rep = oid_to_rep.get(str(person or "").strip().lower())
                    if not rep or day is None:
                        continue
                    chan = _action_channel(system, kind)
                    if not chan:
                        continue
                    day_iso = day.isoformat() if hasattr(day, "isoformat") else str(day)[:10]
                    if hasattr(day, "isoformat") and day > latest_day:
                        latest_day = day
                    pg_days.setdefault(rep, {}).setdefault(day_iso, Counter())[chan] += int(n or 0)
                for rep, by_day in pg_days.items():
                    days = out_people[rep]["days"]
                    for day_iso, ch_counts in by_day.items():
                        slot = days.setdefault(day_iso, {})
                        for chan, n in ch_counts.items():
                            if n > int(slot.get(chan, 0)):
                                slot[chan] = n
        except Exception:  # noqa: BLE001 - plx_api lacks SELECT on assist.actions; savepoint prevents tx poison
            LOG.debug("team_view: assist.actions enrichment skipped", exc_info=True)

    matters_read = False
    for matter_rel, closed_expr, closed_7d_expr in (
        (
            "assist.matters",
            "count(*) FILTER (WHERE state = 'done' AND done_at >= now() - interval '14 days')",
            "count(*) FILTER (WHERE state = 'done' AND done_at >= now() - interval '7 days')",
        ),
        (
            "assist.matter_items",
            "count(*) FILTER (WHERE state = 'done' AND coalesce(verified_at, touched_at) >= now() - interval '14 days')",
            "count(*) FILTER (WHERE state = 'done' AND coalesce(verified_at, touched_at) >= now() - interval '7 days')",
        ),
    ):
        if matters_read:
            break
        try:
            with _subtx():
                has_rel = bool(pg.execute(f"SELECT to_regclass('{matter_rel}') IS NOT NULL").fetchone()[0])
                if not has_rel:
                    continue
                open_tasks_by_rep: Counter = Counter()
                open_alerts_by_rep: Counter = Counter()
                closed_by_rep: Counter = Counter()
                closed_7d_by_rep: Counter = Counter()
                for row_vals in pg.execute(
                    f"SELECT lower(owner_person), "
                    f"count(*) FILTER (WHERE state IN ('open', 'unverified') AND kind = 'task' "
                    f"AND (due_at IS NULL OR due_at >= now() - interval '90 days')) AS open_tasks, "
                    f"count(*) FILTER (WHERE state IN ('open', 'unverified') AND kind IS DISTINCT FROM 'task') AS open_alerts, "
                    f"{closed_expr} AS closed_14d, "
                    f"{closed_7d_expr} AS closed_7d "
                    f"FROM {matter_rel} "
                    "WHERE owner_person NOT LIKE 'pool:%%' "
                    "GROUP BY 1"
                ).fetchall():
                    if len(row_vals) >= 5:
                        owner, open_tasks_n, open_alerts_n, closed_14d, closed_7d = (
                            row_vals[0], row_vals[1], row_vals[2], row_vals[3], row_vals[4]
                        )
                    elif len(row_vals) >= 4:
                        owner, open_tasks_n, open_alerts_n, closed_14d = row_vals[0], row_vals[1], row_vals[2], row_vals[3]
                        closed_7d = 0
                    else:
                        owner, open_tasks_n, closed_14d = row_vals[0], row_vals[1], row_vals[2]
                        open_alerts_n = 0
                        closed_7d = 0
                    rep = oid_to_rep.get(str(owner or "").strip().lower())
                    if not rep:
                        continue
                    open_tasks_by_rep[rep] += int(open_tasks_n or 0)
                    open_alerts_by_rep[rep] += int(open_alerts_n or 0)
                    closed_by_rep[rep] += int(closed_14d or 0)
                    closed_7d_by_rep[rep] += int(closed_7d or 0)
                for rep in set(open_tasks_by_rep) | set(open_alerts_by_rep) | set(closed_by_rep) | set(closed_7d_by_rep):
                    slot = out_counts.setdefault(rep, Counter())
                    if open_tasks_by_rep[rep] > slot.get("tasks", 0):
                        slot["tasks"] = open_tasks_by_rep[rep]
                    if open_alerts_by_rep[rep] > slot.get("alerts", 0):
                        slot["alerts"] = open_alerts_by_rep[rep]
                    if closed_by_rep[rep] > slot.get("alerts_closed", 0):
                        slot["alerts_closed"] = closed_by_rep[rep]
                    if closed_7d_by_rep[rep] > slot.get("alerts_closed_7", 0):
                        slot["alerts_closed_7"] = closed_7d_by_rep[rep]
                matters_read = True
        except Exception:  # noqa: BLE001 - fall back from assist.matters to API-granted assist.matter_items
            LOG.debug("team_view: %s read failed; trying fallback", matter_rel, exc_info=True)
            continue

    has_meetings = False
    try:
        with _subtx():
            has_meetings = bool(pg.execute("SELECT to_regclass('biz.meetings') IS NOT NULL").fetchone()[0])
    except Exception:  # noqa: BLE001
        LOG.debug("team_view: biz.meetings presence check failed", exc_info=True)
        has_meetings = False

    if has_meetings:
        try:
            with _subtx():
                since_ts = datetime(window_start.year, window_start.month, window_start.day, tzinfo=timezone.utc)
                seen_mtgs: dict[str, set[tuple[str, str]]] = {}
                mtg_days: dict[str, Counter] = {}
                for start_at, start_date, ical_uid, mailbox, organizer, attendees in pg.execute(
                    "SELECT start_at, start_date, ical_uid, lower(coalesce(mailbox, '')), "
                    "lower(coalesce(organizer, '')), attendees "
                    f"FROM {_comms_rel('meetings', named=True)} "
                    "WHERE start_at >= %s AND start_at <= now() "
                    "AND COALESCE(excluded, false) = false "
                    "AND COALESCE(is_cancelled, false) = false",
                    (since_ts,),
                ).fetchall():
                    if start_at is None:
                        continue
                    day_iso = (
                        start_date.isoformat() if hasattr(start_date, "isoformat")
                        else start_at.date().isoformat()
                    )
                    uid_key = (str(ical_uid or ""), str(start_at))
                    matched_reps: set[str] = set()
                    if mailbox and mailbox in oid_to_rep:
                        matched_reps.add(oid_to_rep[mailbox])
                    if mailbox and mailbox in addr_to_rep:
                        matched_reps.add(addr_to_rep[mailbox])
                    if organizer and organizer in addr_to_rep:
                        matched_reps.add(addr_to_rep[organizer])
                    for a in attendees or ():
                        al = str(a or "").strip().lower()
                        if al in addr_to_rep:
                            matched_reps.add(addr_to_rep[al])
                    for rep in matched_reps:
                        if uid_key[0] and uid_key in seen_mtgs.setdefault(rep, set()):
                            continue
                        if uid_key[0]:
                            seen_mtgs[rep].add(uid_key)
                        mtg_days.setdefault(rep, Counter())[day_iso] += 1
                for rep, by_day in mtg_days.items():
                    days = out_people[rep]["days"]
                    for day_iso, n in by_day.items():
                        if n > 0:
                            slot = days.setdefault(day_iso, {})
                            if n > int(slot.get("meetings", 0)):
                                slot["meetings"] = n
        except Exception:  # noqa: BLE001
            LOG.warning("team_view: biz.meetings enrichment failed", exc_info=True)

    # Enrich missing department/title/roles from biz.staff so staff without snapshot role
    # tags fall into their real org-chart department or title rather than "No role".
    try:
        with _subtx():
            has_staff = bool(pg.execute("SELECT to_regclass('biz.staff') IS NOT NULL").fetchone()[0])
            if has_staff:
                from operating import autopilot_roster as ar_roster
                from operating import team_activity as ta
                for pid, email, dept, title in pg.execute(
                    "SELECT person_id, email, to_jsonb(s)->>'department', to_jsonb(s)->>'title' "
                    "FROM biz.staff s WHERE person_id IS NOT NULL"
                ).fetchall():
                    rep = (
                        oid_to_rep.get(str(pid or "").strip().lower())
                        or addr_to_rep.get(str(email or "").strip().lower())
                    )
                    if not rep:
                        continue
                    slot_row = out_people[rep]
                    dept_s = str(dept or "").strip()
                    title_s = str(title or "").strip()
                    if dept_s and not slot_row.get("department"):
                        slot_row["department"] = dept_s
                    if title_s and not slot_row.get("job_title"):
                        slot_row["job_title"] = title_s
                    if not slot_row.get("roles") and (dept_s or title_s):
                        if not ar_roster.is_non_operational_staff(dept_s, title_s):
                            inferred = [
                                r for r in ar_roster.DEPARTMENT_RULES
                                if r in ta.ROLE_LABELS and ar_roster.staff_matches_role(r, dept_s, title_s)
                            ]
                            if inferred:
                                slot_row["roles"] = inferred
    except Exception:  # noqa: BLE001 - best-effort org-chart enrichment
        LOG.warning("team_view: biz.staff org-chart enrichment failed", exc_info=True)

    # Strip any literal zero-valued channel entries so users without calendar capture
    # never appear with a synthetic "meetings": 0 entry.
    for row in out_people.values():
        for day_iso, slot in list(row["days"].items()):
            cleaned = {k: int(v) for k, v in slot.items() if int(v or 0) > 0}
            if cleaned:
                row["days"][day_iso] = cleaned
            else:
                row["days"].pop(day_iso, None)

    return out_people, out_counts, latest_day


def _pg_alias_domains(pg: Any, existing_domains: Iterable[str]) -> tuple[str, ...]:
    """Collect additional internal company email domains from ``biz.staff`` and
    ``biz.mailbox_owners`` so brand-alias accounts (such as ``vince@1hourafter.com``) merge into
    their canonical person row even when the static snapshot omitted that domain. Each query is
    isolated in a savepoint so a ``plx_api`` permission denial on ``biz.mailbox_owners`` never
    skips ``biz.staff`` or poisons the surrounding Postgres transaction."""
    from contextlib import nullcontext
    doms = {str(d).strip().lower() for d in existing_domains if str(d or "").strip()}
    if pg is None:
        return tuple(sorted(doms))
    tx_fn = getattr(pg, "transaction", None)
    def _subtx() -> Any:
        return tx_fn() if callable(tx_fn) else nullcontext()
    try:
        with _subtx():
            if pg.execute("SELECT to_regclass('biz.staff') IS NOT NULL").fetchone()[0]:
                for (email,) in pg.execute("SELECT email FROM biz.staff WHERE email IS NOT NULL").fetchall():
                    _, _, d = str(email or "").strip().lower().partition("@")
                    if d:
                        doms.add(d)
    except Exception:  # noqa: BLE001
        LOG.debug("team_view: biz.staff alias domains read failed", exc_info=True)
    try:
        with _subtx():
            if pg.execute("SELECT to_regclass('biz.mailbox_owners') IS NOT NULL").fetchone()[0]:
                for (addrs,) in pg.execute("SELECT addrs FROM biz.mailbox_owners").fetchall():
                    for a in addrs or ():
                        _, _, d = str(a or "").strip().lower().partition("@")
                        if d:
                            doms.add(d)
    except Exception:  # noqa: BLE001
        LOG.debug("team_view: biz.mailbox_owners alias domains read failed", exc_info=True)
    return tuple(sorted(doms))


class TeamViewMixin:
    """``/api/team`` and ``/api/team/{key}`` on the real backend."""

    def _team_file(self) -> Optional[Path]:
        from operating import team_activity as ta
        named = os.environ.get(FILE_ENV)
        if named:
            return Path(named)
        # the API's data directory, else the state directory the nightly unit writes to
        # (plx-team-activity --out <state>/team-activity.json): a host that never set
        # PLX_TEAM_ACTIVITY_FILE showed "not counted yet" beside a fresh snapshot
        dirs = [Path(d) for d in (getattr(self, "data_dir", None), getattr(self, "state_dir", None)) if d]
        for d in dirs:
            if (d / ta.SNAPSHOT_FILE).is_file():
                return d / ta.SNAPSHOT_FILE
        return dirs[0] / ta.SNAPSHOT_FILE if dirs else None

    def my_roles(self, reader: Reader) -> list[str]:
        """The reader's own work roles in the team snapshot (``team_activity.ROLE_LABELS``
        keys, e.g. ``purchasing``), falling back to ``biz.staff`` org-chart role resolution
        when the snapshot has no role tags (e.g. executive CEO under legacy AD dept ``IT``
        or newly added Finance/Quality/Purchasing staff)."""
        from operating import team_activity as ta
        roles: set[str] = set()
        try:
            people = (snapshot(self._team_file()) or {}).get("people") or {}
            mine = self._my_oids(reader)   # type: ignore[attr-defined]
            roles = {str(r) for oid in mine for r in ((people.get(oid) or {}).get("roles") or ())}
        except Exception:  # noqa: BLE001 - a default, never a page failure
            LOG.warning("team_view: my_roles snapshot read failed", exc_info=True)
            roles = set()
        kept = sorted(r for r in roles if r in ta.ROLE_LABELS)
        if kept:
            return kept
        try:
            from .home_needs import reader_primary_role
            primary = reader_primary_role(self, reader)
        except Exception:  # noqa: BLE001 - best-effort org-chart role fallback
            LOG.debug("team_view: my_roles org-chart fallback failed", exc_info=True)
            primary = None
        fallback_map = {
            "executive": ["finance"],
            "finance": ["finance"],
            "finance_ap": ["finance", "payables"],
            "purchasing": ["purchasing"],
            "quality": ["quality"],
            "customer_service": ["customer_service"],
            "production": ["production_planning"],
        }
        return [r for r in fallback_map.get(primary or "", ()) if r in ta.ROLE_LABELS]

    def _team_scope(self, reader: Reader) -> tuple[bool, frozenset[str], Callable[[str], bool], bool]:
        """(sees everyone, the reader's own ids, whether a person is shown to nobody)."""
        from operating import inbox_triage as it
        me = self._my_oids(reader)   # type: ignore[attr-defined]
        owner = self._is_owner(reader)   # type: ignore[attr-defined]
        held = {str(v).lower() for v in getattr(reader.session, "identities", ()) or ()} | me
        data_dir = getattr(self, "data_dir", None)
        owners_file = Path(data_dir) / OWNER_IDS_FILE if data_dir else None
        if owner:
            _learn_owner(owners_file, me)
        snap = snapshot(self._team_file())
        hidden = hidden_people(_listed(HIDDEN_ENV), _learned_owners(owners_file) | (
            me if owner else frozenset()), (snap or {}).get("people"),
            (snap or {}).get("domains") or ())
        # no owner known (never signed in, nothing set): a plain reader's view must not
        # name anyone it cannot be sure is not the owner
        # a leader (``team_access``: the owner-open reader, a full-read leadership persona,
        # or one PLX_TEAM_LEADERS names) sees everyone; the /api/team route refuses non-leaders
        # and view-as separately (owner 12-02: leadership only)
        from .feedback import has_full_read_access
        from .team_access import named_leaders
        full_read = has_full_read_access(getattr(reader, "session", None))
        everyone = bool(hidden) and (
            owner or full_read or bool(held & (_listed(READERS_ENV) | named_leaders()))
        )
        excluded = it.excluded_by(br.env_people())

        def gone(oid: str) -> bool:
            return oid in hidden or excluded(oid)
        return everyone, me, gone, bool(hidden)

    def _cached_inbox_counts(self, inbox: Optional[Path]) -> dict[str, Counter]:
        from operating import inbox_triage as it
        from operating.proactive_commitments import OWNER_KINDS
        if inbox is None:
            return {}
        mtime = _path_mtime(inbox)
        if mtime is None:
            return {}
        key = (str(inbox), mtime)
        now = time.monotonic()
        with _PARTS_LOCK:
            hit = _INBOX_COUNTS_CACHE.get(key)
            if hit is not None and now - hit[0] < TEAM_CACHE_TTL_SECONDS:
                return {k: Counter(v) for k, v in hit[1].items()}
        since = ""   # every resolved alert, not the last 28 days (owner no-limits rule 11-23)
        counts = open_counts(it.open_rows(inbox), it.closed_rows(inbox, since), OWNER_KINDS)
        with _PARTS_LOCK:
            _INBOX_COUNTS_CACHE[key] = (time.monotonic(), {k: Counter(v) for k, v in counts.items()})
            if len(_INBOX_COUNTS_CACHE) > 8:
                oldest = min(_INBOX_COUNTS_CACHE, key=lambda k: _INBOX_COUNTS_CACHE[k][0])
                _INBOX_COUNTS_CACHE.pop(oldest, None)
        return counts

    def _cached_pg_domains(self, pg_provider: Any, domains: tuple[str, ...]) -> tuple[str, ...]:
        if pg_provider is None or not domains:
            return domains
        pg_dsn = getattr(self, "pg_dsn", None)
        key = (str(pg_dsn or ""), domains)
        now = time.monotonic()
        with _PARTS_LOCK:
            hit = _PG_DOMAINS_CACHE.get(key)
            if hit is not None and now - hit[0] < TEAM_CACHE_TTL_SECONDS:
                return hit[1]
        try:
            with pg_provider().connection() as conn:
                merged = _pg_alias_domains(conn, domains)
        except Exception:  # noqa: BLE001
            LOG.warning("team_view: PG alias domains lookup failed", exc_info=True)
            return domains
        with _PARTS_LOCK:
            _PG_DOMAINS_CACHE[key] = (time.monotonic(), merged)
            if len(_PG_DOMAINS_CACHE) > 8:
                oldest = min(_PG_DOMAINS_CACHE, key=lambda k: _PG_DOMAINS_CACHE[k][0])
                _PG_DOMAINS_CACHE.pop(oldest, None)
        return merged

    def _build_team_parts(
        self,
        everyone: bool,
        me: frozenset[str],
        gone: Callable[[str], bool],
        known: bool,
    ):
        from operating import proactive_engine as pe
        snap = snapshot(self._team_file())
        store = getattr(self, "store_path", None)
        inbox = pe.inbox_path(store) if store else None
        counts = self._cached_inbox_counts(inbox)
        grants = self._workload_grants()   # type: ignore[attr-defined]
        teams = (grants.load() if grants else {}).get("teams") or {}
        people = (snap or {}).get("people") or {}
        domains = tuple((snap or {}).get("domains") or ())
        pg_provider = self.pg if getattr(self, "pg_dsn", None) and callable(getattr(self, "pg", None)) else None
        domains = self._cached_pg_domains(pg_provider, domains)
        shown = {
            oid for oid in people
            if not gone(oid)
            and (everyone or oid in me)
            and (oid in me or not _is_non_human_or_external_account(people[oid], domains))
        }
        people, counts, members = merge_identities(people, shown, counts, domains)
        shown = {oid for oid in shown if oid in people}
        me = frozenset(me | {rep for rep, ms in members.items() if ms & me})
        if pg_provider is not None and snap is not None and snap.get("status") == "built":
            try:
                base_until = date.fromisoformat(snap["window"]["to"])
                with pg_provider().connection() as conn:
                    people, counts, new_until = enrich_from_pg(
                        conn, people, counts, members, until=base_until,
                    )
                if new_until > base_until:
                    snap = {**snap, "window": {**snap["window"], "to": new_until.isoformat()}}
            except Exception:  # noqa: BLE001 - fall back to snapshot only if PG unavailable
                LOG.warning("team_view: PG enrichment failed; using snapshot only", exc_info=True)
        return everyone, me, gone, snap, counts, teams, people, shown, known, members

    def _team_parts(self, reader: Reader):
        from operating import proactive_engine as pe
        everyone, me, gone, known = self._team_scope(reader)
        team_file = self._team_file()
        store = getattr(self, "store_path", None)
        inbox = pe.inbox_path(store) if store else None
        grants = self._workload_grants()   # type: ignore[attr-defined]
        grants_path = getattr(grants, "path", None) if grants else None
        cache_key = (
            id(self),
            str(team_file or ""),
            _path_mtime(team_file),
            str(inbox or ""),
            _path_mtime(inbox),
            _path_mtime(grants_path),
            str(getattr(self, "pg_dsn", None) or ""),
            everyone,
            me,
            known,
            os.environ.get(HIDDEN_ENV, ""),
            os.environ.get(READERS_ENV, ""),
        )
        now = time.monotonic()
        with _PARTS_LOCK:
            hit = _PARTS_CACHE.get(cache_key)
            if hit is not None:
                age = now - hit[0]
                if age < TEAM_CACHE_TTL_SECONDS:
                    return hit[1]
                if age < TEAM_CACHE_STALE_SECONDS:
                    if cache_key not in _PARTS_REFRESHING:
                        _PARTS_REFRESHING.add(cache_key)

                        def _refresh() -> None:
                            try:
                                fresh = self._build_team_parts(everyone, me, gone, known)
                                with _PARTS_LOCK:
                                    _PARTS_CACHE[cache_key] = (time.monotonic(), fresh)
                            except Exception:  # noqa: BLE001
                                LOG.warning("team_view: background cache refresh failed", exc_info=True)
                            finally:
                                with _PARTS_LOCK:
                                    _PARTS_REFRESHING.discard(cache_key)

                        threading.Thread(target=_refresh, name="team-view-refresh", daemon=True).start()
                    return hit[1]
            inflight = _PARTS_INFLIGHT.get(cache_key)
            owner_flight = inflight is None
            if owner_flight:
                inflight = _PARTS_INFLIGHT[cache_key] = threading.Event()
        if not owner_flight:
            inflight.wait(timeout=8.0)
            with _PARTS_LOCK:
                hit = _PARTS_CACHE.get(cache_key)
            if hit is not None:
                return hit[1]
            return self._build_team_parts(everyone, me, gone, known)
        try:
            built = self._build_team_parts(everyone, me, gone, known)
            with _PARTS_LOCK:
                _PARTS_CACHE[cache_key] = (time.monotonic(), built)
                if len(_PARTS_CACHE) > 32:
                    oldest = min(_PARTS_CACHE, key=lambda k: _PARTS_CACHE[k][0])
                    _PARTS_CACHE.pop(oldest, None)
            return built
        finally:
            with _PARTS_LOCK:
                _PARTS_INFLIGHT.pop(cache_key, None)
            inflight.set()

    def team_view(self, reader: Reader) -> m.TeamView:
        everyone, me, _gone, snap, counts, teams, people, shown, _known, _members = self._team_parts(reader)
        if snap is None or snap.get("status") != "built":
            return m.TeamView(scope="everyone" if everyone else "self",
                              state="blocked" if snap else "not_built", note=NOTE)
        until = date.fromisoformat(snap["window"]["to"])
        # the list's columns read only this week and last (``thisWeek``, ``lastWeek``); the
        # whole four-week tracker comes with the person's own drill-down (``team_person``)
        rows = []
        for oid in sorted(shown, key=lambda o: _disambiguate_name(o, people, shown).lower()):
            row = person_row(
                oid, people[oid], until=until, team=teams.get(oid),
                open_=counts.get(oid, {}), is_self=oid in me,
                shared=ta_accounts.is_shared(oid, people[oid], getattr(self, "state_dir", None)),
            )
            row["name"] = _disambiguate_name(oid, people, shown) or row["name"]
            rows.append(m.TeamPerson(**{
                **row,
                "weeks": row["weeks"][-LIST_WEEKS:],
                "trend": row["trend"] if any(row.get("trend") or ()) else [],
                "hours": row["hours"] if any(row.get("hours") or ()) else [],
            }))
        rows.sort(key=lambda p: (
            0 if (
                sum(p.d28.values()) > 0
                or sum(p.d7.values()) > 0
                or p.awaiting_reply > 0
                or p.tasks > 0
                or p.alerts > 0
                or p.alerts_closed > 0
                or p.replies_28 > 0
                or p.reply_minutes_28 is not None
            ) else 1,
            (p.name or "").lower(),
        ))
        return m.TeamView(scope="everyone" if everyone else "self", state="ready",
                          as_of=snap.get("generated_at"), window_to=snap["window"]["to"],
                          people=rows, note=NOTE,
                          coverage=[m.SystemCoverage(**c) for c in snap.get("coverage") or ()])

    def _pg_team_person_items(
        self,
        reader: Reader,
        *,
        person_name: str,
        match_tokens: set[str],
        address_excluded: Callable[[str], bool],
        today: date,
    ) -> Optional[list[dict[str, Any]]]:
        """Fast Postgres door read for a person's open items (``biz_page.alerts`` and open
        ``MCTask``/``MCApproval`` records in ``biz_page.records``), strictly through this
        reader's own ``Door``. Returns None when doors are not configured."""
        doors = getattr(self, "doors", None)
        if doors is None or not match_tokens:
            return None
        held = doors.get(reader)
        if held is None and callable(getattr(doors, "decide_now", None)):
            held = doors.decide_now(reader)
        if held is None:
            return None
        door_obj, dsn = held[0], held[1]
        from operating.ontology_tools_sql import Door, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import business_views as bv, sql_views
        from contextlib import nullcontext
        page_schema = sql_views.page_schema(bv.SCHEMA)
        toks = sorted(t for t in match_tokens if t)
        access_mark = doors.access_mark(reader) if hasattr(doors, "access_mark") else None
        p_cache_key = (
            getattr(reader, "key", None),
            access_mark,
            doors.stamp() if hasattr(doors, "stamp") else None,
            tuple(toks),
            today.isoformat(),
        )
        now_mono = time.monotonic()
        with _PARTS_LOCK:
            p_cache = self.__dict__.setdefault("_team_person_pg_cache", {})
            p_hit = p_cache.get(p_cache_key)
            if p_hit is not None and now_mono - p_hit[0] < TEAM_CACHE_TTL_SECONDS:
                return [dict(r) for r in p_hit[1]]

        def _read_fn(conn: Any) -> list[dict[str, Any]]:
            tx_fn = getattr(conn, "transaction", None)
            found: list[dict[str, Any]] = []
            try:
                with (tx_fn() if callable(tx_fn) else nullcontext()):
                    arows = conn.execute(
                        f"SELECT rule, kind, handle, why, since, concerns "
                        f"FROM {page_schema}.alerts "
                        "WHERE state = 'open' AND lower(coalesce(concerns, '')) = ANY(%(toks)s) "
                        "ORDER BY since ASC NULLS LAST, handle LIMIT 100",
                        {"toks": toks},
                    ).fetchall()
                for rule, kind, handle, why, since, _concerns in arows or ():
                    age = max(0, (today - since.date()).days) if hasattr(since, "date") else None
                    k_str = str(kind or rule or "alert")
                    bucket = "awaiting_reply" if k_str == "reply_owed" else "alerts"
                    title = clean_text(why, max_len=240, strip_email_noise=True) or k_str.replace("_", " ").title()
                    found.append({
                        "id": f"pg-alert:{rule}:{handle}",
                        "bucket": bucket,
                        "kind": k_str,
                        "title": title,
                        "counterpart": None,
                        "age_days": age,
                        "channel": "mail" if bucket == "awaiting_reply" else None,
                        "waiting_on": person_name,
                        "snippet": None,
                        "record_id": str(handle) if handle else None,
                        "record_type": None,
                    })
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "sqlstate", None) == "42703" or type(exc).__name__ == "UndefinedColumn":
                    LOG.info("team_view: %s.alerts lacks concerns column; skipping PG person alerts until view refresh", page_schema)
                else:
                    LOG.warning("team_view: PG person alerts query failed", exc_info=True)
            try:
                with (tx_fn() if callable(tx_fn) else nullcontext()):
                    trows = conn.execute(
                        f"SELECT type, handle, label, fields FROM {page_schema}.records "
                        "WHERE type IN ('MCTask', 'MCApproval') "
                        "  AND lower(coalesce(fields->>'status', '')) NOT IN ('done', 'closed', 'completed', 'approved', 'rejected', 'cancelled') "
                        "  AND ("
                        "    lower(coalesce(fields->>'assignee', '')) = ANY(%(toks)s) "
                        "    OR lower(coalesce(fields->>'assigned_to', '')) = ANY(%(toks)s) "
                        "    OR lower(coalesce(fields->>'approver', '')) = ANY(%(toks)s) "
                        "    OR lower(coalesce(fields->>'requested_by', '')) = ANY(%(toks)s)"
                        "  ) LIMIT 60",
                        {"toks": toks},
                    ).fetchall()
                for rtype, handle, rname, fields in trows or ():
                    f = fields if isinstance(fields, Mapping) else {}
                    counterpart = str(f.get("requested_by") or f.get("created_by") or "").strip()
                    if counterpart and "@" in counterpart and address_excluded(counterpart):
                        continue
                    dt_raw = str(f.get("requested_at") or f.get("created_at") or "").strip()
                    age = None
                    if dt_raw:
                        try:
                            age = max(0, (today - date.fromisoformat(dt_raw[:10])).days)
                        except ValueError:
                            age = None
                    title = clean_text(f.get("title") or f.get("reason") or rname or rtype, max_len=240) or str(rtype)
                    found.append({
                        "id": f"pg-rec:{rtype}:{handle}",
                        "bucket": "tasks",
                        "kind": "mc_approval_pending" if rtype == "MCApproval" else "mc_task_stuck",
                        "title": title,
                        "counterpart": clean_person(counterpart) if counterpart else None,
                        "age_days": age,
                        "channel": "mission_control",
                        "waiting_on": person_name,
                        "snippet": None,
                        "record_id": str(handle) if handle else None,
                        "record_type": str(rtype),
                    })
            except Exception:  # noqa: BLE001
                LOG.warning("team_view: PG person tasks/approvals query failed", exc_info=True)
            return found

        def _after_ids(conn: Any, rows_in: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
            handles = [r["record_id"] for r in rows_in if r.get("record_id")]
            if not handles:
                return {}
            out: dict[str, tuple[str, str]] = {}
            for h_val, oid_val, otype in conn.execute(
                "SELECT v.l1_handle, o.object_id, o.object_type FROM ontology.object_versions v "
                "JOIN ontology.objects o ON o.object_id = v.object_id "
                "WHERE v.l1_handle = ANY(%s) AND v.superseded_at IS NULL",
                (handles,),
            ).fetchall():
                out.setdefault(str(h_val), (str(oid_val), str(otype)))
            return out

        try:
            with pool_for(dsn).connection() as pg:
                rows_out, id_map = scoped_read(   # the MC tasks read the raw records: ``raw``
                    pg, Door(door_obj.grant), _read_fn, 3.0,
                    person=True, as_role=True, lock_ms=200, after=_after_ids, raw=True,
                )
        except Exception:  # noqa: BLE001
            LOG.warning("team_view: scoped PG person items read failed", exc_info=True)
            return None
        for r in rows_out:
            hit = id_map.get(r.get("record_id") or "")
            if hit:
                r["record_id"], r["record_type"] = hit
            elif r.get("record_id") and "://" in str(r["record_id"]):
                r["record_id"] = None
        with _PARTS_LOCK:
            p_cache = self.__dict__.setdefault("_team_person_pg_cache", {})
            p_cache[p_cache_key] = (time.monotonic(), [dict(r) for r in rows_out])
            if len(p_cache) > 128:
                oldest = min(p_cache, key=lambda k: p_cache[k][0])
                p_cache.pop(oldest, None)
        return rows_out

    def team_person(self, reader: Reader, key: str) -> m.TeamPersonDetail:
        """One person's drill-down; 404 for a key the reader may not open (never 403, so a
        key tells nothing about who exists)."""
        from operating import inbox_triage as it
        from operating import proactive_engine as pe
        from operating.proactive_commitments import OWNER_KINDS
        everyone, me, gone, snap, counts, teams, people, shown, known, members = self._team_parts(reader)
        oid = next((o for o in shown if key_of(o) == key), None)
        if oid is None or snap is None:
            raise UserFacing("not_found", "No such person.", 404)
        row = people[oid]
        until = date.fromisoformat(snap["window"]["to"])
        person = person_row(oid, row, until=until, team=teams.get(oid), shared=ta_accounts.is_shared(
            oid, row, getattr(self, "state_dir", None)),
                            open_=counts.get(oid, {}), is_self=oid in me)
        person["name"] = _disambiguate_name(oid, people, shown) or person["name"]
        days = row.get("days") or {}
        timeline = [m.TeamDay(day=d, counts={k: int(v) for k, v in
                                             (days.get(d) or {}).items() if v})
                    for d in ((until - timedelta(days=i)).isoformat() for i in range(27, -1, -1))]
        partners = [m.TeamPartner(key=key_of(o) if o in shown else None,
                                  name=_disambiguate_name(o, people, shown) if o in shown else str(people[o].get("name")),
                                  n=int(n))
                    for o, n in (row.get("with") or {}).items()
                    if known and o in people and not gone(o)]   # owner unknown: name no one
        from . import feedback
        guard_fn = getattr(self, "people_guard", None)
        people_guard = guard_fn() if callable(guard_fn) else br.env_people()
        excluded = it.excluded_by(people_guard)

        def address_excluded(address: str) -> bool:
            return feedback._excluded_address(people_guard, address)

        mine = members.get(oid) or frozenset({oid})   # every row this one person is
        today_d = date.today()
        match_tokens = {m_id.lower() for m_id in mine}
        if person.get("name"):
            match_tokens.add(str(person["name"]).strip().lower())
        if row.get("name"):
            match_tokens.add(str(row["name"]).strip().lower())
        for addr in (row.get("addresses") or ()):
            if isinstance(addr, str) and addr.strip():
                match_tokens.add(addr.strip().lower())

        pg_items = (
            TeamViewMixin._pg_team_person_items(
                self,
                reader,
                person_name=person["name"],
                match_tokens=match_tokens,
                address_excluded=address_excluded,
                today=today_d,
            )
            if known
            else None
        )
        items: list[dict[str, Any]] = []
        unread = False
        gaps: Any = ()
        if pg_items is not None:
            items = pg_items
        else:
            # Fallback for non-Postgres / fixture environments without doors: bounded timeout
            store = getattr(self, "store_path", None)
            kinds = sorted({r["kind"] for r in (it.open_rows(pe.inbox_path(store)) if store
                                                else ())
                            if r.get("owner") in mine and isinstance(r.get("kind"), str)})

            def job(view: Any) -> Any:
                found = view.gap_inbox(limit=br_max(), all_owners=everyone, kinds=kinds,
                                       include_off=True)
                if not isinstance(found, Mapping) or found.get("status") != "read":
                    return None
                return found.get("gaps") or ()
            try:
                gaps = None if not known else () if not kinds else \
                    self._brief_run(reader, job, timeout=5.0)   # type: ignore[attr-defined]
            except (UserFacing, TimeoutError):
                # a busy or slow old-engine read must not fail the panel: its counts, days and
                # partners stand, and the open items say they could not be read just now
                gaps, unread = None, True
            for bucket in it.BUCKETS:
                for member in sorted(mine):
                    for x in it.owner_items(gaps or (), person=member, bucket=bucket,
                                            owner_kinds=OWNER_KINDS, excluded=lambda o: gone(o)
                                            or excluded(o), address_excluded=address_excluded,
                                            today=today_d):
                        if x["waiting_on"] in mine:
                            x["waiting_on"] = person["name"]
                        else:
                            x["waiting_on"] = clean_person(x.get("waiting_on")) or person["name"]
                        if x.get("summary"):
                            x["summary"] = clean_text(x["summary"], strip_email_noise=True)
                        if x.get("counterpart"):
                            x["counterpart"] = clean_person(x["counterpart"])
                        if x.get("subject"):
                            x["subject"] = clean_subject(x["subject"], fallback="") or None
                        items.append({**x, "bucket": bucket})
        counted = sum(counts.get(oid, {}).get(b, 0) for b in it.BUCKETS)
        items.sort(key=lambda r: (-(r["age_days"] if r["age_days"] is not None else -1),
                                  r["id"]))
        return m.TeamPersonDetail(
            person=m.TeamPerson(**person), timeline=timeline, partners=partners,
            items=[m.TeamItem(**x) for x in items[:it.DRILL_MAX]],
            withheld=0 if unread else max(counted - len(items), 0) if gaps is not None else counted,
            truncated=len(items) > it.DRILL_MAX, items_unread=unread)


def br_max() -> int:
    from .briefs import bf_max
    return bf_max()
