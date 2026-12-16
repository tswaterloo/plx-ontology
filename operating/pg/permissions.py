"""A reader's ``ReadPolicy`` as the permission filter of every search query (fail closed).

The the rule: every query filters ``audience_key = ANY($allowed_keys) AND
markings <@ $held_markings`` inside SQL, before ranking, and the item gate still runs on the
hits shown. This module turns the existing per-reader policy
(``operating.ontology_tools.ReadPolicy``, built per reader by
``operating.ontology_host.case_host_policy``) into those two arrays (``SearchScope``).

Allowed keys. The policy grants by exact key or trailing-``*`` prefix, most specific
pattern first. That rule is not re-implemented in SQL: the audience keys the search tables
hold are listed (a loose index scan) and each is decided by ``ReadPolicy.may_read`` itself.
A key written after the listing is in no set, so it stays hidden and uncounted: new data
fails closed.

People exclusion (``integrations.people_exclusion``, ``PLX_EXCLUDED_PEOPLE_OIDS`` /
``_FILE``). A unit of an excluded person (a mailbox ``mail:<oid>`` of one, or a unit whose
``search.audience_units.people`` names one) is dropped from results and from hidden
counts. A mail key that is not an object id, or a unit naming a malformed person id, is
dropped too. When the exclusion list does not load, every unit that can hold a person's
own data (mail, all of Teams, SharePoint drives not recorded as shared, personal knowledge
namespaces, any unit naming people, any family not known to be shared) is dropped and no
hidden count is given (``withheld``).

Hidden counts (``hidden_counts``) never title a row. They name an owner only for a shared
unit (a Portal relation family, a BC company, a SharePoint site or list, a Teams team or
channel, a Mission Control scope, a shared knowledge namespace, or a unit the ingest records
as ``shared``), by its human label (never a raw id); or for a unit the reader may open
(the policy grants it; only markings hide the rows). Everything else (other people's mail,
chats, OneDrives, personal namespaces, unknown units) is one unnamed count.

Scopes are cached per (database, write generation, policy, actor, exclusion) for at most
``ScopeCache.ttl`` seconds (``search.write_generation`` is bumped by every write that can
change the keys or units).
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

import psycopg

from integrations.knowledge_source import is_personal as _personal_namespace
from integrations.people_exclusion import PeopleExclusion, is_object_id
from ontology import store_ddl
from ontology.types import Actor
from operating import audience_names as _audience_names
from operating.crypto.audience import token_policy as _token_policy
from operating.ontology_tools_policy import ReadPolicy

SEARCH_TABLES = ("chunks", "entities")
_ALIAS = re.compile(r"^[a-z_][a-z0-9_]*$")
PRIVATE_BUCKET = "Other people's mail, chats and files you can't open"
WITHHELD_EXCLUSION = "people_exclusion_unavailable"
# Families whose units are shared by nature (a units row saying 'personal' still wins).
_SHARED_FAMILIES = {"api": "Portal", "bc": "Business Central", "mc": "Mission Control",
                    "sharepoint-list": "SharePoint"}
# Human fallback labels by family, for a unit the reader may open or a shared unit with
# no recorded label. Never a raw id.
_FAMILY_LABELS = {**_SHARED_FAMILIES, "mail": "Mail", "mail-any": "Mail", "teams": "Teams",
                  "sharepoint": "SharePoint", "brain": "Knowledge base",
                  "original": "Documents", "repo": "Repository"}


@dataclass(frozen=True)
class Unit:
    """What ``search.audience_units`` records about one audience unit."""
    sharing: str
    label: str | None = None
    people: tuple[str, ...] = ()


def _family(key: str) -> str:
    return key.partition(":")[0]


def is_shared(key: str, unit: Unit | None) -> bool:
    """Whether the unit is shared (its owner label may be shown to anyone). Unknown:
    personal."""
    if unit is not None and unit.sharing == "personal":
        return False
    if unit is not None and unit.sharing == "shared":
        return True
    family = _family(key)
    if family in _SHARED_FAMILIES or key.startswith("teams:channel:"):
        return True
    if family == "brain":
        return not _personal_namespace(key.partition(":")[2])
    return False


def _label(key: str, unit: Unit | None) -> str:
    if unit is not None and unit.label:
        return unit.label
    if key.startswith("teams:chat:"):
        return "Teams chat"
    return _FAMILY_LABELS.get(_family(key), "Other source")


def is_excluded(key: str, unit: Unit | None, exclusion: PeopleExclusion) -> bool:
    """Whether the unit is dropped under the people exclusion (fail closed)."""
    if exclusion.unavailable:
        # Without the list only shared units that name no person survive.
        return (not is_shared(key, unit) or _family(key) in ("mail", "teams")
                or bool(unit and unit.people))
    people = list(unit.people) if unit else []
    if _family(key) == "teams":
        # who is in a chat decides nothing (business rule 2026-11-21): only a person's OWN
        # mailbox, calendar or OneDrive is theirs to withhold
        people = []
    if _family(key) == "mail":
        people.append(key.partition(":")[2])
    if _family(key) == "mail-any":
        # several mailboxes (``ontology.people_directory``), each granted as its own unit
        # is (an excluded one never is); a key outside the grammar is dropped
        from ontology.people_directory import is_composite
        if not is_composite(key):
            return True
    for person in people:
        if not is_object_id(person) or exclusion.is_excluded(person):
            return True
    return False


@dataclass(frozen=True)
class SearchScope:
    """What one reader may see in the search tables, now.

    ``allowed_audience_keys`` / ``held_markings`` are the SQL filter. ``countable`` maps
    each key whose hidden rows may be counted to its owner label, or to None for the one
    unnamed bucket. ``withheld`` says why no hidden count may be given."""

    allowed_audience_keys: tuple[str, ...]
    held_markings: tuple[str, ...]
    countable: Mapping[str, str | None] = field(default_factory=dict)
    withheld: str | None = None

    def __post_init__(self) -> None:
        keys = tuple(sorted(set(self.allowed_audience_keys)))
        if any(not isinstance(k, str) or not k or "*" in k for k in keys):
            raise ValueError("search_scope_key_invalid")
        held = tuple(sorted(set(self.held_markings)))
        if set(held) - set(store_ddl.MARKINGS):
            raise ValueError("search_scope_marking_unknown")
        object.__setattr__(self, "allowed_audience_keys", keys)
        object.__setattr__(self, "held_markings", held)
        object.__setattr__(self, "countable", dict(self.countable))

    @property
    def empty(self) -> bool:
        return not self.allowed_audience_keys

    def clause(self, alias: str = "c") -> str:
        """The SQL predicate a row of ``alias`` must pass to be visible (named params
        ``plx_allowed_keys`` / ``plx_held_markings``, see ``params``)."""
        if not isinstance(alias, str) or not _ALIAS.match(alias):
            raise ValueError("search_scope_alias_invalid")
        return (f"({alias}.audience_key = ANY(%(plx_allowed_keys)s::text[]) "
                f"AND {alias}.markings <@ %(plx_held_markings)s::text[])")

    def params(self, **extra: Any) -> dict[str, Any]:
        if any(name.startswith("plx_") for name in extra):
            raise ValueError("search_scope_param_clash")
        return dict(extra, plx_allowed_keys=list(self.allowed_audience_keys),
                    plx_held_markings=list(self.held_markings))


EMPTY_SCOPE = SearchScope((), (), withheld="no_read_policy")


def scope_for(policy: Any, actor: Any, audience_keys: Iterable[str], *,
              units: Mapping[str, Unit] | None = None,
              exclusion: PeopleExclusion | None = None) -> SearchScope:
    """The reader's scope over ``audience_keys`` (the keys the tables hold). Fail closed:
    no policy, no actor, another tenant: the empty scope; no exclusion object: an
    unavailable exclusion."""
    if (not isinstance(policy, ReadPolicy) or not isinstance(actor, Actor)
            or actor.tenant != policy.tenant):
        return EMPTY_SCOPE
    if not isinstance(exclusion, PeopleExclusion):
        exclusion = PeopleExclusion(unavailable="excluded_people_oids_absent")
    units = units or {}
    if _audience_names.ACTIVE:
        # stored tokens (PLX_AUDIENCE_TOKENS): decided as their written keys
        return _token_scope(policy, actor, audience_keys, units, exclusion)
    allowed: set[str] = set()
    countable: dict[str, str | None] = {}
    for key in audience_keys:
        if not isinstance(key, str) or not key or "*" in key or ":" not in key:
            continue
        unit = units.get(key)
        if is_excluded(key, unit, exclusion):
            continue
        readable = policy.may_read(actor, key)
        if readable:
            allowed.add(key)
        countable[key] = _label(key, unit) if readable or is_shared(key, unit) else None
    withheld = WITHHELD_EXCLUSION if exclusion.unavailable else None
    return SearchScope(tuple(allowed), tuple(policy.held_markings(actor)),
                       {} if withheld else countable, withheld)


_FACTS: list = [None, None]   # [(listing, units, exclusion, names version), facts]
_FACTS_LOCK = threading.Lock()


def _listing_facts(keys: Any, units: Mapping[str, Unit], exclusion: PeopleExclusion
                   ) -> tuple[tuple[str, str | None, bool], ...]:
    """Per stored key of a listing, what no reader changes: dropped when it is not a key, a
    token this process cannot name, or excluded (decided on its written unit); else (key,
    label, shared). Kept for the same listing, units and exclusion objects and names load
    (``ScopeCache`` shares one listing among every reader of a write generation), so a
    reader's scope then costs one policy decision per key."""
    stamp = (keys, units, exclusion, _audience_names.VERSION)
    with _FACTS_LOCK:
        hit = _FACTS[0]
        if hit is not None and all(a is b for a, b in zip(hit[:3], stamp[:3])) \
                and hit[3] == stamp[3]:
            return _FACTS[1]
    from operating.crypto.audience import written_index
    resolve = written_index(keys)
    out = []
    for key in keys:
        if not isinstance(key, str) or not key or "*" in key or ":" not in key:
            continue
        written = resolve.get(key)
        if written is None:
            continue   # a token this process cannot name: neither allowed nor counted
        unit = units.get(key)
        if is_excluded(written, unit, exclusion):
            continue
        out.append((key, _label(written, unit), is_shared(written, unit)))
    facts = tuple(out)
    with _FACTS_LOCK:
        _FACTS[0], _FACTS[1] = stamp, facts
    return facts


def _token_scope(policy: Any, actor: Any, keys: Any, units: Mapping[str, Unit],
                 exclusion: PeopleExclusion) -> SearchScope:
    """``scope_for`` over stored tokens: the exclusion and labels from the written units
    (``_listing_facts``), the policy (``token_policy``: keyed as stored) on the tokens."""
    if not isinstance(keys, (list, tuple)):
        keys = list(keys)
    policy = _token_policy(policy)
    may = policy.may_read
    allowed: set[str] = set()
    countable: dict[str, str | None] = {}
    for key, label, shared in _listing_facts(keys, units, exclusion):
        readable = may(actor, key)
        if readable:
            allowed.add(key)
        countable[key] = label if readable or shared else None
    withheld = WITHHELD_EXCLUSION if exclusion.unavailable else None
    return SearchScope(tuple(allowed), tuple(policy.held_markings(actor)),
                       {} if withheld else countable, withheld)


# ---------------------------------------------------------------- database reads

def audience_keys_in(conn: psycopg.Connection,
                     tables: Iterable[str] = SEARCH_TABLES) -> list[str]:
    """Every distinct audience key of the search tables (a loose index scan: one index
    probe per distinct key, not a scan of every row)."""
    keys: set[str] = set()
    for table in tables:
        if table not in SEARCH_TABLES:
            raise ValueError(f"search_table_unknown:{table}")
        keys.update(row[0] for row in conn.execute(
            f"""WITH RECURSIVE k(key) AS (
                    (SELECT audience_key FROM search.{table} ORDER BY audience_key LIMIT 1)
                    UNION ALL
                    SELECT (SELECT t.audience_key FROM search.{table} t
                            WHERE t.audience_key > k.key ORDER BY t.audience_key LIMIT 1)
                    FROM k WHERE k.key IS NOT NULL)
                SELECT key FROM k WHERE key IS NOT NULL"""))
    return sorted(keys)


def units_in(conn: psycopg.Connection) -> dict[str, Unit]:
    from operating.pg import meta_cache

    def _build(rows: list[tuple[Any, ...]]) -> dict[str, Unit]:
        return {key: Unit(sharing, label, tuple(people))
                for key, sharing, label, people in rows}

    cached = meta_cache.load_audience_units_full(conn, build=_build)
    if cached is not None:
        return cached
    return _build(conn.execute("SELECT audience_key, sharing, label, people "
                               "FROM search.audience_units").fetchall())


def write_generation(conn: psycopg.Connection) -> int:
    last, called = conn.execute(
        "SELECT last_value, is_called FROM search.write_generation").fetchone()
    return int(last) if called else 0


# ---------------------------------------------------------------- exclusion + cache

_EXCLUSION_LOCK = threading.Lock()
_EXCLUSION: tuple[tuple, PeopleExclusion] | None = None


def load_exclusion(environ: Mapping[str, str] | None = None) -> PeopleExclusion:
    """The people exclusion from the environment, reloaded when its settings or file
    change. Never raises: a broken source is an unavailable guard (fail closed)."""
    global _EXCLUSION
    environ = os.environ if environ is None else environ
    path = environ.get("PLX_EXCLUDED_PEOPLE_FILE") or ""
    try:
        mtime = Path(path).stat().st_mtime_ns if path else None
    except OSError:
        mtime = -1
    stamp = (environ.get("PLX_EXCLUDED_PEOPLE_OIDS"), path, mtime,
             environ.get("PLX_EXCLUDED_PEOPLE_CLEAR"))
    with _EXCLUSION_LOCK:
        if _EXCLUSION is None or _EXCLUSION[0] != stamp:
            try:
                guard = PeopleExclusion.from_env(environ)
            except Exception:  # noqa: BLE001 - any failure is an unavailable guard
                guard = PeopleExclusion(unavailable="excluded_people_file_unreadable")
            _EXCLUSION = (stamp, guard)
        return _EXCLUSION[1]


def exclusion_stamp(environ: Mapping[str, str] | None = None) -> str:
    """A digest of the people exclusion now (``load_exclusion``'s settings and file
    state, and whether its guard can decide): the same in every process and across
    restarts while the exclusion is the same, so a result kept under it outlives the
    process (a page kept on disk) and a change of the exclusion is a new key."""
    return _exclusion_digest(environ, exclusion_set_stamp())


def exclusion_rule_stamp(environ: Mapping[str, str] | None = None) -> str:
    """``exclusion_stamp`` without the set's ``covered_ver``: the exclusion's settings,
    file state, guard and the list tag the precomputed set was built for, never the
    newest version it decided. The set only gains rows for versions above its old
    ``covered_ver`` (``people_excluded.update``); a list change rebuilds it under a new
    tag, which moves this stamp. A result kept under an older ``covered_ver`` is the
    reader's again once every record it shows is decided under the set now (a kept
    page: ``backend_serving._held_good``); the version moves with every delta cycle."""
    got = exclusion_set_stamp()
    return _exclusion_digest(environ, None if got is None else got[:1])


def _exclusion_digest(environ: Mapping[str, str] | None, set_part: Any) -> str:
    environ = os.environ if environ is None else environ
    guard = load_exclusion(environ)
    path = environ.get("PLX_EXCLUDED_PEOPLE_FILE") or ""
    try:
        mtime = Path(path).stat().st_mtime_ns if path else None
    except OSError:
        mtime = -1
    clear_env = environ.get("PLX_EXCLUDED_PEOPLE_CLEAR")
    parts: list[Any] = [environ.get("PLX_EXCLUDED_PEOPLE_OIDS"), path, mtime,
                        getattr(guard, "unavailable", None), set_part]
    if clear_env:
        parts.append(clear_env)
    body = json.dumps(parts)
    return hashlib.sha256(body.encode()).hexdigest()


def exclusion_set_version() -> Any:
    """The precomputed set's ``covered_ver`` this process holds (None: no set in use;
    "unreadable": the set could not be read, never equal to a version)."""
    got = exclusion_set_stamp()
    if got is None:
        return None
    return "unreadable" if got == ["unreadable"] else got[1]


def exclusion_set_stamp() -> list[Any] | None:
    """The precomputed people-exclusion set as this process holds it (``people_excluded``:
    the list tag its rows were computed for and the newest version they decided,
    ``covered_ver``); None when no set is in use. The set grows with each update: a
    result kept under one stamp (a page's counts or aggregates built over the set's
    rows) is never found again under a later one."""
    from . import people_excluded
    try:
        got = people_excluded.excluded()
    except Exception:  # noqa: BLE001 - an unreadable set: a key of its own, never a hit
        return ["unreadable"]
    if got is None:
        return None
    return [got.exclusion, got.covered_ver]


# (id(policy), actor) -> (the policy, its fingerprint): one policy object is fingerprinted
# once (a page reads its key many times over one request's policy); the policy is held so
# no id is reused.
_FINGERPRINTS: OrderedDict[tuple, tuple[ReadPolicy, str]] = OrderedDict()
_FINGERPRINTS_LOCK = threading.Lock()


def _fingerprint(policy: ReadPolicy, actor: Actor) -> str:
    key = (id(policy), actor)
    with _FINGERPRINTS_LOCK:
        hit = _FINGERPRINTS.get(key)
    if hit is not None and hit[0] is policy:
        return hit[1]
    out = _fingerprint_of(policy, actor)
    with _FINGERPRINTS_LOCK:
        _FINGERPRINTS[key] = (policy, out)
        while len(_FINGERPRINTS) > 64:
            _FINGERPRINTS.popitem(last=False)
    return out


_PARTS: OrderedDict[tuple, tuple[ReadPolicy, tuple, "PolicyReach"]] = OrderedDict()


@dataclass(frozen=True)
class PolicyReach:
    """The values behind three of ``policy_parts``' digests, for a comparison a digest
    cannot make (``operator_api.backend_pages.kept_verdict``: did what the reader may read
    only grow?): ``held``, the patterns the actor holds (``audiences_held``); ``denied``,
    the entries within its reach it does not hold (``audiences_reach`` less ``held``:
    a deny or another person's entry inside a held wildcard); ``keys``, every pattern's
    name (``audiences_keys``)."""
    held: tuple[str, ...]
    denied: tuple[str, ...]
    keys: frozenset[str]


def policy_parts(policy: ReadPolicy, actor: Actor) -> tuple[tuple[str, str], ...]:
    """The reader's policy as ``_fingerprint`` takes it, a digest per part: ((part,
    digest), ...) for tenant, audiences, markings, units and actor. Equal exactly when the
    fingerprints are; a kept page's access state holds it, so a refusal can say which part
    changed (never a value), also for a page another process kept. Memoized per policy
    object as ``_fingerprint``."""
    return _parts_and_reach(policy, actor)[0]


def policy_reach(policy: ReadPolicy, actor: Actor) -> PolicyReach:
    """``PolicyReach`` of the same policy and actor as ``policy_parts`` (one computation,
    memoized with it)."""
    return _parts_and_reach(policy, actor)[1]


def _parts_and_reach(policy: ReadPolicy, actor: Actor
                     ) -> tuple[tuple[tuple[str, str], ...], PolicyReach]:
    key = (id(policy), actor)
    with _FINGERPRINTS_LOCK:
        hit = _PARTS.get(key)
    if hit is not None and hit[0] is policy:
        return hit[1], hit[2]
    body = _body(policy, actor)
    # two finer views of ``audiences`` (each changes only when it does, so a state holding
    # them refuses nothing more): the patterns this actor holds, and every pattern's name;
    # a refusal then says whether the reader's own slice moved or only someone else's
    held = set(actor.principals)
    body["audiences_held"] = sorted(p for p, v in body["audiences"].items() if held & set(v))
    body["audiences_keys"] = sorted(body["audiences"])
    # every entry (pattern and who holds it) that can decide a key one of the reader's own
    # patterns matches: any key the reader may read is decided by its most specific matching
    # entry, which then shares a key with a held pattern (``_overlap``). An entry outside it
    # (another person's slice elsewhere) decides nothing the reader may read, so a state may
    # leave ``audiences`` / ``audiences_keys`` out while this part is compared
    # (``operator_api.backend_pages.same_access``): a deny or another person's entry inside
    # a held wildcard moves it
    reaches = _reach_test(body["audiences_held"])
    body["audiences_reach"] = sorted([p, v] for p, v in body["audiences"].items() if reaches(p))
    out = tuple((name, hashlib.sha256(json.dumps(part, sort_keys=True).encode()).hexdigest())
                for name, part in sorted(body.items()))
    reach = PolicyReach(
        held=tuple(body["audiences_held"]),
        denied=tuple(p for p, v in body["audiences_reach"] if not held & set(v)),
        keys=frozenset(body["audiences_keys"]))
    with _FINGERPRINTS_LOCK:
        _PARTS[key] = (policy, out, reach)
        while len(_PARTS) > 64:
            _PARTS.popitem(last=False)
    return out, reach


def _reach_test(held: list[str]) -> Callable[[str], bool]:
    """``pattern -> any(_overlap(pattern, h) for h in held)`` in a few lookups: the held
    wildcards' stems by length (a stem that starts the pattern's text) and every held
    pattern's text sorted (one that starts with a wildcard pattern's stem)."""
    import bisect
    stems = {h[:-1] for h in held if h.endswith("*")}
    lengths = sorted({len(x) for x in stems})
    texts = sorted(h[:-1] if h.endswith("*") else h for h in held)
    exact = {h for h in held if not h.endswith("*")}

    def reaches(pattern: str) -> bool:
        wild = pattern.endswith("*")
        stem = pattern[:-1] if wild else pattern
        if not wild and pattern in exact:
            return True
        if any(stem[:n] in stems for n in lengths if n <= len(stem)):
            return True   # a held wildcard covers the pattern (or its stem)
        if wild:   # a held pattern within this wildcard
            at = bisect.bisect_left(texts, stem)
            return at < len(texts) and texts[at].startswith(stem)
        return False
    return reaches


def _overlap(a: str, b: str) -> bool:
    """Whether two audience patterns (an exact key, or a prefix ending ``*``, as
    ``ReadPolicy._principals`` reads them) match at least one key in common."""
    wild_a, wild_b = a.endswith("*"), b.endswith("*")
    stem_a, stem_b = (a[:-1] if wild_a else a), (b[:-1] if wild_b else b)
    if wild_a and wild_b:
        return stem_a.startswith(stem_b) or stem_b.startswith(stem_a)
    if wild_a:
        return b.startswith(stem_a)
    if wild_b:
        return a.startswith(stem_b)
    return a == b


def _body(policy: ReadPolicy, actor: Actor) -> dict[str, Any]:
    return {"tenant": policy.tenant,
            "audiences": {p: sorted(v) for p, v in sorted(policy.audiences.items())},
            "markings": {m: sorted(v) for m, v in sorted(policy.markings.items())},
            "units": {f: list(k) for f, k in sorted(policy.units.items())},
            # the owner mark decides what the people exclusion withholds (the owner sees
            # the partners' rows, nobody else): setting or clearing it is a new key
            "owner": getattr(policy, "owner", False) is True,
            "unrestricted": getattr(policy, "unrestricted", False) is True,
            "actor": [actor.tenant, sorted(actor.principals), actor.clearance]}


def _fingerprint_of(policy: ReadPolicy, actor: Actor) -> str:
    return hashlib.sha256(json.dumps(_body(policy, actor), sort_keys=True).encode()
                          ).hexdigest()


class ScopeCache:
    """Scopes per (database, write generation, policy+actor fingerprint, exclusion
    object), each kept at most ``ttl`` seconds; the key and unit listing per (database,
    generation) likewise."""

    def __init__(self, ttl: float = 60.0, maxsize: int = 512) -> None:
        self.ttl, self.maxsize = ttl, maxsize
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, tuple[float, Any, Any]] = OrderedDict()
        self.listings = 0  # listings read from the database (observability, tests)

    def _get(self, key: tuple, guard: Any = None) -> Any:
        with self._lock:
            hit = self._entries.get(key)
            if hit is None or time.monotonic() - hit[0] > self.ttl or hit[2] is not guard:
                return None
            self._entries.move_to_end(key)
            return hit[1]

    def _put(self, key: tuple, value: Any, guard: Any = None) -> None:
        with self._lock:
            self._entries[key] = (time.monotonic(), value, guard)
            self._entries.move_to_end(key)
            while len(self._entries) > self.maxsize:
                self._entries.popitem(last=False)

    def scope(self, conn: psycopg.Connection, policy: Any, actor: Any,
              exclusion: PeopleExclusion) -> SearchScope:
        if (not isinstance(policy, ReadPolicy) or not isinstance(actor, Actor)
                or actor.tenant != policy.tenant):
            return EMPTY_SCOPE
        info = conn.info
        db = (info.host, info.port, info.dbname)
        generation = write_generation(conn)
        listing = self._get(("listing", db, generation))
        if listing is None:
            listing = (audience_keys_in(conn), units_in(conn))
            self.listings += 1
            self._put(("listing", db, generation), listing)
        # the exclusion set's stamp too: a scope decided before the set grew is not reused
        excl_stamp = exclusion_set_stamp()
        excl_key = tuple(excl_stamp) if isinstance(excl_stamp, list) else excl_stamp
        key = ("scope", db, generation, _fingerprint(policy, actor), excl_key)
        scope = self._get(key, exclusion)
        if scope is None:
            scope = scope_for(policy, actor, listing[0], units=listing[1], exclusion=exclusion)
            self._put(key, scope, exclusion)
        return scope


DEFAULT_CACHE = ScopeCache()


def reader_scope(conn: psycopg.Connection, policy: Any, actor: Any, *,
                 exclusion: PeopleExclusion | None = None,
                 cache: ScopeCache | None = DEFAULT_CACHE) -> SearchScope:
    """The reader's scope over what the search tables hold now (cached, see
    ``ScopeCache``). ``exclusion`` defaults to ``load_exclusion()``."""
    exclusion = load_exclusion() if exclusion is None else exclusion
    if cache is None:
        return scope_for(policy, actor, audience_keys_in(conn), units=units_in(conn),
                         exclusion=exclusion)
    return cache.scope(conn, policy, actor, exclusion)


# ---------------------------------------------------------------- hidden counts

def hidden_counts(conn: psycopg.Connection, scope: SearchScope, *,
                  text: str | None = None, linked_ids: Sequence[str] | None = None,
                  kinds: Sequence[str] | None = None, object_ids: Sequence[str] | None = None,
                  table: str = "chunks") -> dict[str, Any]:
    """How many rows matching the given filters (all bound parameters: a websearch text
    query over ``tsv``, any of ``linked_ids``, ``kinds``, ``object_ids``) the reader may
    not see, in total and by owner or team, per the rules of this module. Counts only.
    ``count`` is None when the count is withheld (``withheld`` says why)."""
    if table not in SEARCH_TABLES:
        raise ValueError(f"search_table_unknown:{table}")
    if scope.withheld:
        return {"count": None, "by_owner": [], "withheld": scope.withheld}
    where = ["c.audience_key = ANY(%(plx_countable_keys)s::text[])",
             f"({scope.clause('c')}) IS NOT TRUE"]
    params: dict[str, Any] = {"plx_countable_keys": sorted(scope.countable)}
    if text is not None:
        if table != "chunks":
            raise ValueError("hidden_counts_text_needs_chunks")
        where.append("c.tsv @@ websearch_to_tsquery('english', %(plx_text)s)")
        params["plx_text"] = str(text)
    for name, values, column in (("linked", linked_ids, "linked_ids"),
                                 ("kinds", kinds, "kind"), ("objects", object_ids, "object_id")):
        if values is None:
            continue
        if isinstance(values, str) or not all(isinstance(v, str) for v in values):
            raise ValueError(f"hidden_counts_{name}_invalid")
        if column != "object_id" and table != "chunks":
            raise ValueError(f"hidden_counts_{name}_needs_chunks")
        where.append({"linked_ids": "c.linked_ids && %(plx_linked)s::text[]",
                      "kind": "c.kind = ANY(%(plx_kinds)s::text[])",
                      "object_id": "c.object_id = ANY(%(plx_objects)s::text[])"}[column])
        params[f"plx_{name}"] = list(values)
    rows = conn.execute(
        f"SELECT c.audience_key, count(*) FROM search.{table} c WHERE "
        + " AND ".join(where) + " GROUP BY c.audience_key",
        {**params, "plx_allowed_keys": list(scope.allowed_audience_keys),
         "plx_held_markings": list(scope.held_markings)}).fetchall()
    named: dict[str, int] = {}
    unnamed = 0
    for key, count in rows:
        label = scope.countable.get(key)
        if label is None:
            unnamed += count
        else:
            named[label] = named.get(label, 0) + count
    by_owner = [{"owner_or_team": label, "count": count, "named": True}
                for label, count in sorted(named.items(), key=lambda i: (-i[1], i[0]))]
    if unnamed:
        by_owner.append({"owner_or_team": PRIVATE_BUCKET, "count": unnamed, "named": False})
    return {"count": sum(named.values()) + unnamed, "by_owner": by_owner}
