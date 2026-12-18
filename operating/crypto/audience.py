"""Audience keys and email domains as keyed tokens in the business database (switch
``PLX_AUDIENCE_TOKENS``, default off). Design: docs/identity-vault.md section 10.

Why (adversarial review 12-01, H2): an audience key names who may see a row
(``mail:<mailbox id>``, ``teams:<chat id>``, ``sharepoint:<drive id>``) and sits plaintext in
``ontology.objects``, ``search.*``, every ``biz.*.audience_keys`` and the door's class table,
so a dump names each mailbox's messages and, with the domains, rebuilds a named graph.

What a token is: ``<family>:aud1_`` + 26 base32 characters (the first 128 bits of
HMAC-SHA256 of the whole written key, under a key derived from the vault's blind-index root:
class identity, scope ``audience``, the exact form); a domain is ``dom1_`` + 26 the same way
(scope ``domain``). Deterministic, so every writer of one key writes the same token and every
set-based copy (``business_comms``, the door's classes, the 1-bit copy, the shared key sets)
carries it without knowing it is one. The family stays readable (a source system's name, never
a person's): the code that labels or groups by family keeps working. The fixed protocol keys
(``CONSTANT_KEYS``: the owner's, the full reader's, the org chart's) are not unit names and
stay as they are, so the door's SQL that names them is unchanged.

Who sees what does not change: storage and every SQL filter compare keys only for equality,
so a reader's TOKEN set selects exactly the rows its key set selected. What decides a key by
its written form (grant patterns such as ``api:public.app_*``; the people exclusion's
``mail:<oid>``) reads the name this process holds (``operating.audience_names``): names are
sealed under the identity class in the vault database (``vault.names``) and opened only in the
API process (``load_names``), never written to the business database.

Switch: unset / ``off`` / ``0``: every function returns its input unchanged and nothing is
contacted (tested byte for byte). ``on`` / ``1``: refused (``AudienceConfigError``) while
``PENDING_AUDIENCE_CONSUMERS`` is not empty (modules that still write or parse keys as
written) or the identity vault is not configured. Anything else: ``AudienceConfigError``.
"""
from __future__ import annotations

import base64
import dataclasses
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

from operating import audience_names
from operating.crypto.errors import CryptoError

SWITCH = "PLX_AUDIENCE_TOKENS"
_OFF, _ON = ("", "off", "0"), ("on", "1")
NAMES_TABLE = "vault.names"
NAMES_COLUMN = "name"
KIND_AUDIENCE, KIND_DOMAIN = "audience", "domain"
RELOAD_SECONDS = 30.0   # a running API names new units within this (they fail closed meanwhile)


class AudienceConfigError(CryptoError):
    """Unknown switch value, or on while not ready (pending consumers, no vault)."""


def _constant_keys() -> frozenset[str]:
    # one definition each: the owner's and the full reader's class keys, the org chart's
    from operating.ontology_tools_policy import VIEW_ONLY_KEYS
    from operating.pg.access_classes import FULL_KEY, OWNER_KEY
    return frozenset({*VIEW_ONLY_KEYS, OWNER_KEY, FULL_KEY})


@dataclass(frozen=True)
class Column:
    """One business-database column holding audience keys or domains. ``shape``: ``text``,
    ``text[]`` or ``jsonb`` (a JSON array of keys). ``writer``: who writes it."""
    table: str
    column: str
    kind: str
    shape: str
    writer: str


# THE list of audience-key and domain columns of the business database (one definition;
# measured on the s7d3d build copy pi-fill-1123, 12-01, information_schema).
# ``ontology.item_audience_rosters`` (empty; 0145 dropped the recorded audiences) holds
# reader-key hashes (``r:<sha256>``), never a unit's name: not listed.
COLUMNS: tuple[Column, ...] = (
    Column("ontology.objects", "audience_key", KIND_AUDIENCE, "text", "ontology store load"),
    Column("ontology.store_meta", "value", KIND_AUDIENCE, "jsonb",
           "ontology/project.py (the 'audience_keys' row)"),
    Column("ontology.reader_key_sets", "key", KIND_AUDIENCE, "text",
           "operating.pg.reader_settings (a reader's own key list: tokens when the keys are)"),
    Column("search.chunks", "audience_key", KIND_AUDIENCE, "text", "operating.embed.store"),
    Column("search.entities", "audience_key", KIND_AUDIENCE, "text", "operating.embed.store"),
    Column("search.audience_units", "audience_key", KIND_AUDIENCE, "text",
           "operating.embed.store"),
    Column("search.reader_bits", "audience_key", KIND_AUDIENCE, "text",
           "trigger from search.chunks (migration 0056)"),
    Column("search.chunk_bits", "audience_key", KIND_AUDIENCE, "text",
           "triggers from search.chunks and search.chunk_vectors (migration 0157), "
           "operating.pg.chunk_bits"),
    Column("biz.access_classes", "audience_keys", KIND_AUDIENCE, "text[]",
           "operating.pg.door (set-based, from the view rows)"),
    Column("biz.col_classes", "needs", KIND_AUDIENCE, "jsonb",
           "operating.pg.door (each column need's audience_keys)"),
    Column("biz.emails", "audience_keys", KIND_AUDIENCE, "text[]", "operating.pg.business_comms"),
    Column("biz.attachments", "audience_keys", KIND_AUDIENCE, "text[]",
           "operating.pg.business_comms"),
    Column("biz.comm_party_links", "audience_keys", KIND_AUDIENCE, "text[]",
           "operating.pg.comm_links"),
    Column("biz.comms_units", "audience_key", KIND_AUDIENCE, "text",
           "operating.pg.business_comms"),
    Column("biz.meetings", "audience_keys", KIND_AUDIENCE, "text[]",
           "operating.pg.business_comms"),
    Column("biz.meeting_transcripts", "audience_keys", KIND_AUDIENCE, "text[]",
           "operating.pg.business_comms"),
    Column("biz.sharepoint_files", "audience_keys", KIND_AUDIENCE, "text[]",
           "operating.pg.business_comms"),
    Column("biz.teams_messages", "audience_keys", KIND_AUDIENCE, "text[]",
           "operating.pg.business_comms"),
    Column("biz.teams_file_links", "file_audience_keys", KIND_AUDIENCE, "text[]",
           "operating.pg.teams_file_links"),
    Column("biz.teams_file_links", "msg_audience_keys", KIND_AUDIENCE, "text[]",
           "operating.pg.teams_file_links"),
    Column("assist.matters", "audiences", KIND_AUDIENCE, "jsonb", "operating.assist_matters"),
    Column("biz.emails", "sender_domain", KIND_DOMAIN, "text", "operating.pg.business_comms"),
    Column("biz.emails", "domains", KIND_DOMAIN, "text[]", "operating.pg.business_comms"),
)

# What still writes audience keys or domains as written into the business database: the
# switch stays refused until this is empty. Census 12-01 (every reader of ``COLUMNS`` and
# every key built from a written unit). Token-aware now: the policy builders
# (``ontology_host.case_host_policy``, ``case_tools_host.policy_now``: decided as written,
# keyed both ways), ``permissions.scope_for``, the search writer (``operating.embed.store``),
# the chunking read (``chunking.projection``), ``people_reindex``, ``ai_watcher``,
# ``autopilot_records``, ``object_workspace.audience_unit``; ``door`` / ``reader_settings`` /
# ``reader_bits`` and every set-based copy (comms tables' ``audience_keys``, ``comm_links``,
# ``teams_file_links``, ``assist.matters``) compare or copy keys only. Left: three writers
# in step code or digest-feeding modules and the comms domains (each moves served data, so
# each rides a Spark build train; docs/identity-vault.md 10.2 states the change).
# 12-01: 10.2 d done (``written_policy``); 10.2 c moved to the identity
# vault's census (``identity.PENDING_CONSUMERS``): measured on the s7d3d copy of 11-25, every
# ``sender_domain`` and ``domains`` value is ``split_part`` of the address columns the vault
# tokenises (emails 3,279,303 of 3,279,303 rows, Teams 254,920 of 254,920), so a domain token
# hides nothing while the addresses are written, and its readers (Ask's plx.sql predicates,
# adviser decision D7) are the addresses' readers. Domains are not audience keys: this switch
# does not depend on them.
PENDING_AUDIENCE_CONSUMERS: tuple[str, ...] = ()


def state() -> bool:
    """True when audience tokens are on; raises for an unknown value or an unready system."""
    value = os.environ.get(SWITCH, "").strip().lower()
    if value in _OFF:
        return False
    if value not in _ON:
        raise AudienceConfigError(f"{SWITCH} must be off or on")
    if PENDING_AUDIENCE_CONSUMERS:
        raise AudienceConfigError(
            f"{SWITCH}=on refused: {len(PENDING_AUDIENCE_CONSUMERS)} modules still write or parse "
            "audience keys as written (audience.PENDING_AUDIENCE_CONSUMERS)")
    from operating.crypto import identity
    if not (os.environ.get(identity.DSN_ENV) or "").strip():
        raise AudienceConfigError(f"{SWITCH}=on refused: the identity vault (the names and the "
                                  f"blind-index root) is not configured ({identity.DSN_ENV})")
    return True


def _b32(mac: bytes) -> str:
    return base64.b32encode(mac[1:17]).decode("ascii").rstrip("=").lower()


class Tokeniser:
    """Keyed tokens of audience keys and domains from a blind indexer (``BlindIndexer``: the
    root is fetched, KMS-unwrapped, on first use). Pure: no store, no switch."""

    def __init__(self, indexer: Any, constants: Optional[Iterable[str]] = None):
        self.indexer = indexer
        self.constants = frozenset(constants) if constants is not None else _constant_keys()

    def key(self, key: str) -> str:
        from operating.crypto.blind_index import EXACT
        from operating.crypto.classes import DataClass
        from operating.crypto.errors import NormalisationError
        if not isinstance(key, str) or not key:
            raise NormalisationError("an audience key is non-empty text")
        if key in self.constants or audience_names.is_token(key):
            return key
        family, sep, unit = key.partition(":")
        if not sep or not unit or not audience_names.FAMILY_RE.fullmatch(family):
            # never tokenised under a guessed family: the writer's key is malformed
            raise NormalisationError("an audience key is <family>:<unit>")
        mac = self.indexer.token(DataClass.IDENTITY, KIND_AUDIENCE, EXACT, key)
        return f"{family}:{audience_names.TOKEN_MARK}{_b32(mac)}"

    def domain(self, domain: str) -> str:
        from operating.crypto.blind_index import EXACT
        from operating.crypto.classes import DataClass
        from operating.crypto.errors import NormalisationError
        if not isinstance(domain, str) or not domain:
            raise NormalisationError("a domain is non-empty text")
        if audience_names.is_domain_token(domain):
            return domain
        mac = self.indexer.token(DataClass.IDENTITY, KIND_DOMAIN, EXACT, domain)
        return f"{audience_names.DOMAIN_MARK}{_b32(mac)}"


_TOKENISER: Optional[Tokeniser] = None
_LOCK = threading.Lock()


def tokeniser() -> Tokeniser:
    global _TOKENISER
    with _LOCK:
        if _TOKENISER is None:
            from operating.crypto import identity
            _TOKENISER = Tokeniser(identity.vault().indexer)
        return _TOKENISER


def use_tokeniser(t: Optional[Tokeniser]) -> None:
    """Set (tests, the comparison tool, a build worker) or clear the tokeniser."""
    global _TOKENISER
    with _LOCK:
        _TOKENISER = t


def stored(key: str) -> str:
    """The form of ``key`` the business database holds. Off: ``key``."""
    if not state():
        return key
    return tokeniser().key(key)


def stored_many(keys: Sequence[str], *, kind: str = KIND_AUDIENCE) -> Sequence[str]:
    """Each key (or domain) as stored, after registering the names in the vault (so every
    API process can name them before a row carries them). Off: ``keys`` itself."""
    if not state():
        return keys
    names = register(keys, kind=kind)
    return [names[k] for k in keys]


# ---- a reader's policy over stored tokens -----------------------------------------------

POLICIES_KEPT = 64
_POLICIES: "OrderedDict[int, tuple[Any, int, Any]]" = OrderedDict()
_STORED: "OrderedDict[int, Any]" = OrderedDict()   # the stored-form policies made here
_POLICIES_LOCK = threading.Lock()


def token_policy(policy: Any) -> Any:
    """``policy`` (an ``operating.ontology_tools_policy.ReadPolicy`` decided over written
    keys) in stored form: every exact entry and listed unit keyed by its token, so a reader's
    grants over the stored keys are exact lookups as they are today. ``policy`` itself while
    tokens are off, when it holds no unit (an owner's ``*``), or when it is already one this
    function made. Pure data: the class is not changed (its module feeds the served store's
    code digest).

    Family patterns (``mail:*``, ``*``) read a token as they read its key (a token keeps its
    family). A prefix inside a family (``api:public.app_*``) cannot match a token, so each
    named unit under it gets an exact entry with what the prefix decides for it, and
    ``<family>:aud1_*`` gives a token this process cannot name only what every unit of that
    family gets (fail closed). Made once per policy object and names load (the policy
    builders cache their policies; ``POLICIES_KEPT`` here)."""
    if not audience_names.ACTIVE:
        return policy
    version = audience_names.VERSION
    key = id(policy)
    with _POLICIES_LOCK:
        if _STORED.get(key) is policy:
            return policy
        hit = _POLICIES.get(key)
        if hit is not None and hit[0] is policy and hit[1] == version:
            _POLICIES.move_to_end(key)
            return hit[2]
    out = _to_stored(policy)
    with _POLICIES_LOCK:
        _POLICIES[key] = (policy, version, out)   # holds the policy: no id is reused
        _STORED[id(out)] = out
        while len(_POLICIES) > POLICIES_KEPT:
            _POLICIES.popitem(last=False)
        while len(_STORED) > POLICIES_KEPT:
            _STORED.popitem(last=False)
    return out


_WRITTEN_POLICIES: "OrderedDict[int, tuple[Any, int, Any]]" = OrderedDict()


def written_policy(policy: Any) -> Any:
    """``policy`` (a ``ReadPolicy`` in stored form: ``token_policy``'s, or a builder's made
    with ``stored_grants``) in written form, for a reader of rows that carry WRITTEN keys:
    the delta overlay's SQLite layers (docs/identity-vault.md 10.2 d; the layer writer is the
    projection's, which keeps written keys). Each named token's entry keyed by its name again,
    family and prefix patterns kept as they are (they decide a written key as today), the
    ``<family>:aud1_*`` floor dropped (it decides only tokens this process cannot name, and a
    written key is never one), and an entry or unit of a token this process cannot name left
    out (fail closed: no written key takes its grant). So a layer row is decided on its
    written key exactly as the stored policy decides its token, with no per-row work and no
    vault write. ``policy`` itself while tokens are off. Kept per policy object and names
    load."""
    if not audience_names.ACTIVE:
        return policy
    version = audience_names.VERSION
    key = id(policy)
    with _POLICIES_LOCK:
        hit = _WRITTEN_POLICIES.get(key)
        if hit is not None and hit[0] is policy and hit[1] == version:
            return hit[2]
    names = audience_names.NAMES
    floor = f":{audience_names.TOKEN_MARK}*"
    out: dict[str, Any] = {}
    for pattern, principals in policy.audiences.items():
        if audience_names.is_token(pattern):
            name = names.get(pattern)
            if name is not None:
                out[name] = principals
        elif not pattern.endswith(floor):
            out.setdefault(pattern, principals)

    def unit(k: str) -> Optional[str]:
        return names.get(k) if audience_names.is_token(k) else k
    units = {family: tuple(sorted({w for w in map(unit, keys) if w is not None}))
             for family, keys in policy.units.items()}
    made_ = dataclasses.replace(policy, audiences=out, units=units)
    with _POLICIES_LOCK:
        _WRITTEN_POLICIES[key] = (policy, version, made_)   # holds it: no id is reused
        while len(_WRITTEN_POLICIES) > POLICIES_KEPT:
            _WRITTEN_POLICIES.popitem(last=False)
    return made_


_INDEX: list = [None, None]   # [names version, (sorted (written, token), written -> token)]


def _names_index() -> tuple[list[tuple[str, str]], dict[str, str]]:
    """The named audience tokens as (written, token) sorted by written key, and written ->
    token: made once per names load, shared by every policy."""
    version = audience_names.VERSION
    if _INDEX[0] != version:
        _INDEX[1] = (sorted(audience_names.BY_WRITTEN.items()), audience_names.BY_WRITTEN)
        _INDEX[0] = version
    return _INDEX[1]


def stored_grants(grants: Mapping[str, Any], units: Mapping[str, Sequence[str]]
                  ) -> tuple[dict[str, Any], dict[str, tuple[str, ...]]]:
    """A policy builder's (grants, units) decided over written keys, keyed as stored: each
    named key by its token (a token, a protocol key, a family pattern kept as it is), in one
    pass, so the builder constructs its policy once and no larger than today. Only for
    builders whose patterns are exact keys and family wildcards (a prefix inside a family
    goes through ``token_policy``)."""
    get = audience_names.BY_WRITTEN.get
    out = {get(k, k): v for k, v in grants.items()}
    listed = {f: tuple(dict.fromkeys(get(k, k) for k in keys)) for f, keys in units.items()}
    return out, listed


_WRITTEN: list = [None, None, None]   # [input object, names version, its written form]


def written_keys(keys: Sequence[str]) -> list[str]:
    """A store's key listing as written (named tokens by their names; a token this process
    cannot name left out: decided for no one), kept for the same listing object and names
    load, so a policy builder converts it once, not per decision."""
    version = audience_names.VERSION
    if not isinstance(keys, (list, tuple)):
        keys = list(keys)
    if _WRITTEN[1] == version and (_WRITTEN[0] is keys or _WRITTEN[0] == keys):
        return _WRITTEN[2]
    names = audience_names.NAMES
    out = []
    for k in keys:
        w = names.get(k)
        if w is not None:
            out.append(w)
        elif not (audience_names.is_token(k) or audience_names.is_domain_token(k)):
            out.append(k)
        else:
            audience_names.unknown(k)
    _WRITTEN[:] = [keys, version, out]
    return out


_WINDEX: list = [None, None, None]   # [input object, names version, stored -> written]


def written_index(keys: Iterable[str]) -> dict[str, Optional[str]]:
    """stored -> written (None: a token this process cannot name) over a key listing, kept
    for the same listing object and names load (a reader's scope over the search tables'
    listing reads it per key, so it is made once, not per scope)."""
    version = audience_names.VERSION
    if not isinstance(keys, (list, tuple)):
        keys = list(keys)
    if _WINDEX[1] == version and (_WINDEX[0] is keys or _WINDEX[0] == keys):
        return _WINDEX[2]   # the same listing (a re-read lists the same keys): one compare
    names = audience_names.NAMES
    out: dict[str, Optional[str]] = {}
    for k in keys:
        if not isinstance(k, str):
            continue
        w = names.get(k)
        if w is None and (audience_names.is_token(k) or audience_names.is_domain_token(k)):
            audience_names.unknown(k)
        out[k] = w if w is not None else (None if audience_names.is_token(k) else k)
    _WINDEX[:] = [keys, version, out]
    return out


def made(policy: Any) -> Any:
    """Register a policy a builder made in stored form (``stored_grants``), so
    ``token_policy`` passes it through without a second conversion."""
    with _POLICIES_LOCK:
        _STORED[id(policy)] = policy
        while len(_STORED) > POLICIES_KEPT:
            _STORED.popitem(last=False)
    return policy


_MAPPED: "OrderedDict[int, tuple[Any, int, dict]]" = OrderedDict()


def written_mapping(mapping: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """A mapping keyed by stored keys (``search.audience_units`` rows, BC units) keyed as
    written; unnamed tokens left out. Kept per mapping object and names load (the host
    reads the units once per write generation)."""
    if mapping is None:
        return None
    version = audience_names.VERSION
    hit = _MAPPED.get(id(mapping))
    if hit is not None and hit[0] is mapping and hit[1] == version:
        return hit[2]
    names = audience_names.NAMES
    out = {names.get(k, k): v for k, v in mapping.items()
           if k in names or not audience_names.is_token(k)}
    _MAPPED[id(mapping)] = (mapping, version, out)
    while len(_MAPPED) > 8:
        _MAPPED.popitem(last=False)
    return out


def stored_of(keys: Iterable[str]) -> list[str]:
    """Each written key as stored (named tokens; a protocol key or a token itself kept; a key
    never registered: its keyed token, computed)."""
    by_written = _names_index()[1]
    out = []
    for k in keys:
        t = by_written.get(k)
        out.append(t if t is not None else tokeniser().key(k))
    return out


def _starting(pairs: list[tuple[str, str]], stem: str) -> list[tuple[str, str]]:
    import bisect
    lo = bisect.bisect_left(pairs, (stem, ""))
    hi = lo
    while hi < len(pairs) and pairs[hi][0].startswith(stem):
        hi += 1
    return pairs[lo:hi]


def _to_stored(policy: Any) -> Any:
    patterns = dict(policy.audiences)
    pairs, _ = _names_index()
    out: dict[str, frozenset] = {}
    prefixes: dict[str, list[str]] = {}
    exact: list[str] = []
    for pattern, principals in patterns.items():
        family, sep, rest = pattern.partition(":")
        if pattern == "*" or (sep and rest == "*"):
            out[pattern] = principals            # reads a token as it reads its key
        elif pattern.endswith("*"):
            prefixes.setdefault(family, []).append(pattern)
            out[pattern] = principals            # kept: decides nothing stored, harmless
        elif audience_names.is_token(pattern):
            out[pattern] = principals
        else:
            exact.append(pattern)
    for pattern, token in zip(exact, stored_of(exact)):
        out[token] = patterns[pattern]
    for family, stems in prefixes.items():
        level = patterns.get(f"{family}:*", patterns.get("*", frozenset()))
        floor = frozenset(level)
        for pattern in stems:
            floor = floor & patterns[pattern]
            for written, token in _starting(pairs, pattern[:-1]):
                if written not in patterns and token not in patterns:
                    out[token] = policy._principals(written)
        out[f"{family}:{audience_names.TOKEN_MARK}*"] = floor
    units = {family: tuple(sorted(set(stored_of(keys)))) for family, keys in policy.units.items()}
    if out == patterns and units == dict(policy.units):
        return policy
    return dataclasses.replace(policy, audiences=out, units=units)


# ---- names: sealed in the vault, opened in this process -------------------------------

def _field(kind: str) -> Any:
    from operating.crypto.classes import DataClass
    from operating.crypto.envelope import Field
    return Field(DataClass.IDENTITY, NAMES_TABLE, NAMES_COLUMN, kind)


def register(values: Iterable[str], *, kind: str = KIND_AUDIENCE, vault: Any = None,
             tok: Optional[Tokeniser] = None) -> dict[str, str]:
    """written -> token for ``values``, each name sealed (identity class, AAD bound to its
    token) and added to ``vault.names`` (one statement; existing names kept)."""
    if kind not in (KIND_AUDIENCE, KIND_DOMAIN):
        raise AudienceConfigError(f"unknown name kind {kind!r}")
    from operating.crypto import identity
    v = vault or identity.vault()
    t = tok or tokeniser()
    make = t.key if kind == KIND_AUDIENCE else t.domain
    out = {w: make(w) for w in dict.fromkeys(values)}
    fresh = [(tk, w) for w, tk in out.items() if tk != w]
    if fresh:
        period = time.strftime("%Y-%m", time.gmtime(v.clock()))
        v.store.add_names([(tk, kind, v.envelope.seal(_field(kind), tk, w, period))
                           for tk, w in fresh])
    return out


def load_names(reader_id: str = "service:audience-door", *, vault: Any = None,
               active: bool = True) -> dict[str, int]:
    """Open every name into this process (``operating.audience_names``): one recorded vault
    statement (``vault.open_names``, the reader must hold scope ``names`` in the vault's own
    reader table). A name that does not open stops the load (never a partial map)."""
    from operating.crypto import identity
    v = vault or identity.vault()
    rows = v.store.open_names(reader_id)
    names: dict[str, str] = {}
    for kind in (KIND_AUDIENCE, KIND_DOMAIN):
        group = [(tk, sealed) for tk, k, sealed in rows if k == kind]
        if not group:
            continue
        opened = v.envelope.open_many(_field(kind), group, True)
        names.update((tk, value.decode("utf-8")) for (tk, _), value in zip(group, opened))
    if names != audience_names.NAMES or active != audience_names.ACTIVE:
        audience_names.replace(names, active=active)   # a new version: policies re-expand
    return {"names": len(names)}


def start(every_seconds: float = RELOAD_SECONDS) -> Optional[threading.Thread]:
    """With the switch on: load the names now and keep them current (a daemon thread; the
    API's start). A token not named yet asks for a reload at once. Off: nothing (None)."""
    if not state():
        return None
    import logging
    log = logging.getLogger("operating.crypto.audience")
    wake = threading.Event()
    audience_names.on_unknown(wake.set)
    load_names()   # the first load is on the start path: the API never decides without names

    def loop() -> None:
        while True:
            wake.wait(every_seconds)
            wake.clear()
            try:
                load_names()
            except CryptoError as error:   # said; the names already held stay in use
                log.error("audience names not reloaded: %s", type(error).__name__)
    thread = threading.Thread(target=loop, name="audience-names", daemon=True)
    thread.start()
    return thread


def written_many(values: Iterable[Any]) -> list[Any]:
    """Each stored key or domain as written (a build-side reader that must parse units);
    anything not a token unchanged. A token this process cannot name raises."""
    out = []
    for value in values:
        if isinstance(value, str) and (audience_names.is_token(value)
                                       or audience_names.is_domain_token(value)):
            name = audience_names.NAMES.get(value)
            if name is None:
                raise AudienceConfigError("an audience token this process cannot name")
            out.append(name)
        else:
            out.append(value)
    return out


STORED_BATCH = 20_000


def stored_rows(rows: Iterable[Sequence[Any]], at: int) -> Iterable[Sequence[Any]]:
    """``rows`` with the audience key at position ``at`` as stored (train 10.2 a: the
    Postgres load and the delta's copy of ``ontology.objects``), in batches: each batch's
    distinct keys registered first (``stored_many``), so no row carries a token its name is
    not in the vault for. Off: ``rows`` itself, untouched. An empty or NULL key stays (no
    audience: no reader holds it either way)."""
    if not state():
        return rows

    def gen() -> Iterable[Sequence[Any]]:
        batch: list[Sequence[Any]] = []

        def flush() -> list[Sequence[Any]]:
            keys = sorted({r[at] for r in batch if isinstance(r[at], str) and r[at]})
            names = dict(zip(keys, stored_many(keys)))
            return [(*r[:at], names.get(r[at], r[at]), *r[at + 1:]) for r in batch]
        for row in rows:
            batch.append(tuple(row))
            if len(batch) >= STORED_BATCH:
                yield from flush()
                batch = []
        if batch:
            yield from flush()
    return gen()


def stored_list(value: str) -> str:
    """A JSON list of audience keys (``store_meta`` ``audience_keys``, train 10.2 b) as
    stored, sorted as the build sorts it. Off: ``value`` unchanged."""
    if not state():
        return value
    import json
    keys = [k for k in json.loads(value) if isinstance(k, str) and k]
    rest = [k for k in json.loads(value) if not (isinstance(k, str) and k)]
    return json.dumps(rest + sorted(stored_many(keys)))


def tokens_of(mapping: Mapping[str, str]) -> dict[str, str]:
    """token -> written, from a written -> token map (``register``'s)."""
    return {t: w for w, t in mapping.items() if t != w}
