"""People's identities in the business database as vault tokens: the switch, the one list of
identity columns, tokenisation where rows are written, and the one edge helper that turns tokens
back into names after the permission door. Design: docs/identity-vault.md.

Switch ``PLX_IDENTITY_VAULT`` (read on every call; default off):

* unset, ``off`` or ``0``: every function here returns its input object unchanged (no copy, no
  vault, no network), so the business database, every page, Ask, Assist, Autopilot and
  Insights are byte for byte what they are without this module.
* ``on`` or ``1``: identity columns (``COLUMNS``) are written as vault tokens; every served
  payload (``served``) and every AI tool result or prompt goes through one batched reveal for
  the request's reader. Refused (``IdentityConfigError``) while ``PENDING_CONSUMERS`` is not
  empty: a module that still reads those columns as plaintext would otherwise see tokens.
* any other value: ``IdentityConfigError`` (fail closed: never a guessed state).

Who sees what does not change: the existing door decides which rows a reader gets; ``served``
reveals the tokens inside what the door already returned, for that reader (the vault records
the reader id and the tokens, never values). One vault round trip per served payload (a page,
an Ask tool result), tokens cached for the rest of the request; timing in ``RequestReveal``.
"""
from __future__ import annotations

import contextvars
import json
from dataclasses import dataclass, field
import os
import re
import threading
import time
from typing import Any, Iterable, Mapping, Optional, Sequence

from operating.crypto.errors import CryptoError
from operating.crypto.vault import TokenVault
from operating.vault_token import TOKEN_LENGTH, TOKEN_PREFIX, TOKEN_RE

SWITCH = "PLX_IDENTITY_VAULT"
DSN_ENV = "PLX_VAULT_DSN"                 # libpq conninfo of plx_vault (local socket, no password)
# the operator door's own login (a member of vault_pg.FULL_ROLE): the only one that opens
# every scope; the app login's '*' is refused by the vault itself
OPERATOR_DSN_ENV = "PLX_VAULT_OPERATOR_DSN"
REGION_ENV = "PLX_KMS_REGION"             # adviser decision D2 (default: the server's region)
KEK_ENVS = {"identity": "PLX_KMS_KEY_IDENTITY", "search": "PLX_KMS_KEY_SEARCH"}
SCOPE = "org"   # one organisation-wide identity scope: a token means one written form everywhere,
                # so joins and "both people on one message" stay exact (docs/identity-vault.md 3)
_OFF, _ON = ("", "off", "0"), ("on", "1")


class IdentityConfigError(CryptoError):
    """The switch has an unknown value, or is on without the vault's configuration, or is on
    while modules still read identity columns as plaintext."""


@dataclass(frozen=True)
class Column:
    """One identity column of the business database. ``shape``: ``text``, ``text[]`` or
    ``json`` (``keys`` name the identity keys inside the object). ``writer``: the module that
    tokenises it when the switch is on."""
    table: str
    column: str
    kind: str
    shape: str = "text"
    keys: tuple[str, ...] = ()
    writer: str = "operating.pg.business_views_access"


# THE list of identity columns (one definition). Kinds from the 11-30 shape measurement on the
# s7d3d build copy (docs/identity-vault.md 2): biz.emails addresses are 100% address-shaped,
# teams senders are display names, meetings attendees addresses. Company names (customers.name,
# suppliers.name) are not personal data and stay plaintext (adviser decision 3).
COLUMNS: tuple[Column, ...] = (
    Column("biz.staff", "name", "person_name"),
    Column("biz.staff", "email", "email"),
    Column("biz.staff", "manager", "person_name"),
    Column("biz.staff", "manager_email", "email"),
    Column("biz.customers", "email", "email"),
    Column("biz.customers", "phone", "phone"),
    Column("biz.customers", "contact_person", "person_name"),
    Column("biz.customers", "salesperson", "person_name"),
    Column("biz.suppliers", "email", "email"),
    Column("biz.suppliers", "phone", "phone"),
    Column("biz.purchase_orders", "purchaser", "person_name"),
    Column("biz.sales_orders", "salesperson", "person_name"),
    Column("biz.party_members", "evidence", "email", "json", ("email",), "operating.pg.parties"),
    Column("biz.party_members", "evidence", "phone", "json", ("phone",), "operating.pg.parties"),
    Column("biz.party_candidates", "evidence", "email", "json", ("email",), "operating.pg.parties"),
    Column("biz.party_candidates", "evidence", "phone", "json", ("phone",), "operating.pg.parties"),
    # communications tables: set-based SQL builds (business_comms), next piece
    Column("biz.emails", "sender", "email", writer="operating.pg.business_comms"),
    Column("biz.emails", "to_addresses", "email", "text[]", writer="operating.pg.business_comms"),
    Column("biz.emails", "cc_addresses", "email", "text[]", writer="operating.pg.business_comms"),
    Column("biz.emails", "addresses", "email", "text[]", writer="operating.pg.business_comms"),
    Column("biz.teams_messages", "sender", "person_name", writer="operating.pg.business_comms"),
    Column("biz.meetings", "organizer", "email", writer="operating.pg.business_comms"),
    Column("biz.meetings", "attendees", "email", "text[]", writer="operating.pg.business_comms"),
)

# Modules that read a column above as plaintext (match addresses, map a signed-in reader to
# a staff row, filter by name in SQL) and are not yet token-aware: the switch stays refused
# until this is empty (census 11-30, docs/identity-vault.md 5).
PENDING_CONSUMERS: tuple[str, ...] = (
    "operating.pg.business_comms",       # writes the comms identity columns (set-based SQL)
    # its whole source is in business_comms.links_rule: an edit relinks every comms row, so
    # its staff-address read changes only with the comms train piece
    "operating.pg.comm_links",
    "operating.pg.party_adjudication",
    "operating.pg.business_staff", "operating.pg.mail_calendar", "operating.pg.teams_links",
    "operating.staff_scope", "operating.autopilot_roster", "operating.team_activity",
    "operating.assist_matters", "operating.briefs", "operating.ontology_tools_policy",
    "operator_api.team_view", "operator_api.autopilot_area", "operator_api.insights",
    "operator_api.home_needs", "operator_api.backend",
    "operator_api.sql_views (Ask plx.sql: name predicates over tokens, adviser decision D7)",
    # derived from the addresses (split_part, 100% of rows on the 11-25 copy): tokenised with
    # them as ``dom1_`` (audience.Tokeniser.domain), their readers converted with the
    # addresses' (moved here from audience.PENDING_AUDIENCE_CONSUMERS)
    "biz.emails.sender_domain / domains, biz.teams_messages.domains (business_comms, "
    "comms_search party match, message_parties, assist_readings, assist_routes, reply_eval: "
    "docs/identity-vault.md 10.2 c)",
    "ontology.value_cells personal fields (backfill plan, docs/identity-vault.md 6)",
    # what leaves the Workbench must carry written values, never tokens
    "operator_api.doc_fill_api (filled documents)", "operating.prepared_writes",
    "operating.autopilot_write", "operating.autopilot_write_adapters", "integrations.graph_send",
)


def state() -> bool:
    """True when the vault is on; raises for an unknown value or an unready system."""
    value = os.environ.get(SWITCH, "").strip().lower()
    if value in _OFF:
        return False
    if value not in _ON:
        raise IdentityConfigError(f"{SWITCH} must be off or on")
    if PENDING_CONSUMERS:
        raise IdentityConfigError(
            f"{SWITCH}=on refused: {len(PENDING_CONSUMERS)} modules still read identity "
            "columns as plaintext (identity.PENDING_CONSUMERS)")
    return True


def columns_of(table: str) -> dict[str, list[Column]]:
    out: dict[str, list[Column]] = {}
    for col in COLUMNS:
        if col.table == table:
            out.setdefault(col.column, []).append(col)
    return out


# ---- the vault the process uses -------------------------------------------------------

_VAULT: Optional[TokenVault] = None
_VAULT_LOCK = threading.Lock()


def vault() -> TokenVault:
    """The process's vault, built once from the environment (KMS key ids, vault DSN)."""
    global _VAULT
    with _VAULT_LOCK:
        if _VAULT is None:
            _VAULT = _from_env()
        return _VAULT


def use_vault(v: Optional[TokenVault]) -> None:
    """Set (tests, the benchmark, a build worker with its own vault) or clear the vault."""
    global _VAULT
    with _VAULT_LOCK:
        _VAULT = v


def operator_vault() -> TokenVault:
    """A vault over the operator door's own login (``PLX_VAULT_OPERATOR_DSN``), for
    ``operating.crypto.reveal`` only: never the API's."""
    if not os.environ.get(OPERATOR_DSN_ENV):
        raise IdentityConfigError(f"the operator door needs {OPERATOR_DSN_ENV}")
    return _from_env(os.environ[OPERATOR_DSN_ENV])


def _from_env(dsn: Optional[str] = None) -> TokenVault:
    from operating.crypto.blind_index import NANP, BlindIndexer
    from operating.crypto.classes import DataClass
    from operating.crypto.envelope import Envelope
    from operating.crypto.keys import KeyRing
    from operating.crypto.kms import AwsKmsProvider
    from operating.crypto.vault_pg import PgKeyStore, PgVaultStore
    missing = [n for n in (DSN_ENV, REGION_ENV, *KEK_ENVS.values()) if not os.environ.get(n)]
    if missing:
        raise IdentityConfigError(f"{SWITCH}=on needs {', '.join(missing)}")
    dsn = dsn or os.environ[DSN_ENV]
    ring = KeyRing(PgKeyStore(dsn), AwsKmsProvider(os.environ[REGION_ENV]),
                   {DataClass.IDENTITY: os.environ[KEK_ENVS["identity"]],
                    DataClass.SEARCH: os.environ[KEK_ENVS["search"]]})
    # North American numbers written without +1 (the company's own plan; explicit, not guessed)
    return TokenVault(Envelope(ring), BlindIndexer(ring.index_root, NANP), PgVaultStore(dsn))


def start_warming(hours: Optional[int] = None) -> Optional[threading.Thread]:
    """With the switch on: open into the process cache, once at the API's start, the values
    readers opened in the last ``hours`` (``vault.recent_tokens``; never every identity, and
    never a periodic bulk reveal), so a returning reader's page does not wait on the vault.
    From then on a value stays open while it is served (the audit writer keeps each served
    value another lifetime, off the request's path) and one nobody reads expires; a value
    not open yet is revealed on its first read, recorded for that reader. Off: nothing."""
    if not state():
        return None
    import logging
    from operating.crypto.vault import WARM_HOURS, WARM_READER
    log = logging.getLogger("operating.crypto.identity")

    def warm() -> None:
        v = vault()
        started = time.perf_counter()
        try:
            done = v.warm_values(_DoorReader(WARM_READER), hours or WARM_HOURS)
            log.info("identity values warmed: %s in %.1f s", done, time.perf_counter() - started)
        except CryptoError as error:   # said, and reads still work cold (fetch + open)
            log.error("identity values not warmed: %s: %s", type(error).__name__, error)
    thread = threading.Thread(target=warm, name="identity-warm", daemon=True)
    thread.start()
    return thread


# ---- tokenise where rows are written ------------------------------------------------------

@dataclass
class TokeniseStats:
    values: int = 0
    vault_calls: int = 0
    ms: float = 0.0


def tokenise_rows(table: str, names: Sequence[str], rows: Sequence[Sequence[Any]],
                  stats: Optional[TokeniseStats] = None) -> Sequence[Sequence[Any]]:
    """``rows`` (value tuples in ``names`` order) with the table's identity columns as tokens:
    one vault batch per kind for the whole chunk. Off: ``rows`` itself."""
    if not state():
        return rows
    declared = columns_of(table)
    at = [(i, declared[n]) for i, n in enumerate(names) if n in declared]
    if not at or not rows:
        return rows
    started = time.perf_counter()
    wanted: dict[str, set[str]] = {}
    for row in rows:
        for i, cols in at:
            for col in cols:
                for value in _identity_values(row[i], col):
                    wanted.setdefault(col.kind, set()).add(value)
    tokens = _tokens(wanted, stats)
    out = []
    for row in rows:
        row = list(row)
        for i, cols in at:
            for col in cols:
                row[i] = _replace(row[i], col, tokens[col.kind])
        out.append(tuple(row))
    if stats is not None:
        stats.ms += (time.perf_counter() - started) * 1000
    return out


def tokenise_json(table: str, column: str, obj: Any) -> Any:
    """One JSON object of an identity ``json`` column with its identity keys as tokens."""
    return tokenise_rows(table, [column], [(obj,)])[0][0]


def _identity_values(value: Any, col: Column) -> Iterable[str]:
    if value is None or value == "":
        return ()
    if col.shape == "text":
        return (value,) if isinstance(value, str) else ()
    if col.shape == "text[]":
        return [v for v in value if isinstance(v, str) and v] if isinstance(value, (list, tuple)) else ()
    if col.shape == "json" and isinstance(value, Mapping):
        return [value[k] for k in col.keys if isinstance(value.get(k), str) and value[k]]
    return ()


def _replace(value: Any, col: Column, tokens: Mapping[str, str]) -> Any:
    if value is None or value == "":
        return value
    if col.shape == "text":
        return tokens.get(value, value) if isinstance(value, str) else value
    if col.shape == "text[]" and isinstance(value, (list, tuple)):
        return [tokens.get(v, v) if isinstance(v, str) else v for v in value]
    if col.shape == "json" and isinstance(value, Mapping):
        return {k: (tokens.get(v, v) if k in col.keys and isinstance(v, str) else v)
                for k, v in value.items()}
    return value


def _tokens(wanted: Mapping[str, set[str]], stats: Optional[TokeniseStats]) -> dict[str, dict[str, str]]:
    v = vault()
    out: dict[str, dict[str, str]] = {}
    for kind, values in wanted.items():
        # a value already a token (a re-run over tokenised rows) stays itself
        plain = sorted(x for x in values if not _is_token(x))
        found = dict(zip(plain, v.tokenize_many(kind, plain, SCOPE))) if plain else {}
        found.update({x: x for x in values if _is_token(x)})
        out[kind] = found
        if stats is not None:
            stats.values += len(plain)
            stats.vault_calls += 1 if plain else 0
    return out


def _is_token(text: str) -> bool:
    return text.startswith(TOKEN_PREFIX) and TOKEN_RE.fullmatch(text) is not None


# ---- reveal at the edge, after the door ----------------------------------------------------

@dataclass
class RequestReveal:
    """One request's reader, its revealed tokens and what revealing cost."""
    reader_id: str = "api:unresolved"
    cache: dict[str, str] = field(default_factory=dict)
    warm: set = field(default_factory=set)   # served from the process cache, to record
    ended: bool = False
    calls: int = 0
    tokens: int = 0
    ms: float = 0.0


_REQUEST: contextvars.ContextVar[Optional[RequestReveal]] = contextvars.ContextVar(
    "plx_identity_request", default=None)


def begin_request() -> Optional[RequestReveal]:
    """A fresh per-request holder (the API middleware); None while the switch is off."""
    if not state():
        return None
    holder = RequestReveal()
    _REQUEST.set(holder)
    return holder


def note_reader(reader_id: str) -> None:
    """The request's reader, once the door resolved it (mutates the shared holder, so a
    dependency run on another thread still names the reader for the response)."""
    holder = _REQUEST.get()
    if holder is not None:
        holder.reader_id = reader_id


def current() -> Optional[RequestReveal]:
    return _REQUEST.get()


def served(value: Any, *, purpose: str = "") -> Any:
    """``value`` (a JSON-shaped payload the door already allowed) with every vault token in it
    turned back into its value: one vault round trip for the tokens not yet revealed in this
    request. Off: ``value`` itself. A token the vault refuses or cannot open raises (the
    payload is never served with a silent gap)."""
    found = reveal_map(value, purpose=purpose)
    return value if found is None else substitute(value, found)


def reveal_map(value: Any, *, purpose: str = "") -> Optional[Mapping[str, str]]:
    """token -> value for every token in ``value``, revealed in one vault round trip (the
    tokens this request already revealed are not asked again); None when the switch is off or
    ``value`` holds no token (then nothing is asked of the vault)."""
    if not state():
        return None
    found: set[str] = set()
    _collect(value, found)
    if not found:
        return None
    holder = _REQUEST.get()
    if holder is None:   # outside a request (a worker, an AI job): its own holder, not kept
        holder = RequestReveal(reader_id=f"service:{purpose or 'unnamed'}")
    _reveal(holder, found)
    return holder.cache


def warm_text(text: str, cold: Optional[set] = None) -> tuple[str, bool]:
    """One served string with its tokens shown as written, from what this process has already
    opened (warmed at start, ``start_warming``): no vault call on the request's path. Returns
    (shown, rememberable); off: (``text``, True). A token not opened yet goes into ``cold``
    (the caller asks the vault once for all of them and walks again) or, with no ``cold``, is
    revealed now in one call. The access is recorded by the audit writer off the request's
    path (``_AUDIT``); while that writer is failing or behind, every token takes the
    synchronous, recorded path instead (fail closed)."""
    if not state():
        return text, True
    parts = text.split(TOKEN_PREFIX)
    if len(parts) == 1:
        return text, True
    holder = _REQUEST.get()
    asked = holder.cache if holder is not None else {}
    items, now = vault().values.snapshot() if _AUDIT.usable() else ({}, 0.0)
    out, found, warm, missing, plain = [parts[0]], {}, set(), [], True
    for part in parts[1:]:
        body = part[:_BODY]
        if len(part) > _BODY and part[_BODY] in _B32:   # longer than a token: not one
            out.append(TOKEN_PREFIX + part)
            continue
        token = TOKEN_PREFIX + body
        value = asked.get(token)
        if value is None:
            item = items.get(token)
            if item is not None and item[2] > now and item[1] == SCOPE:
                value = item[0]
                warm.add(token)
        if value is None:
            if TOKEN_RE.fullmatch(token):   # a token this process has not opened
                missing.append(token)
            out.append(TOKEN_PREFIX + part)
            continue
        found[token] = value
        if plain:
            safe = _SAFE.get(token)
            if safe is None:
                safe = _SAFE[token] = _json_safe(value, True)
            plain = safe
        out.append(value)
        out.append(part[_BODY:])
    if missing:
        if cold is not None:
            cold.update(missing)
            return text, False
        reveal_now(missing)
        return warm_text(text, None)
    if warm:
        _AUDIT.note(holder, warm)
    if not plain:   # a value JSON writes differently: escaped where the text is JSON
        return substitute(text, found), True
    return "".join(out), True


_BODY = TOKEN_LENGTH - len(TOKEN_PREFIX)
_B32 = frozenset("abcdefghijklmnopqrstuvwxyz234567")
_SAFE: dict[str, bool] = {}   # token -> JSON writes its value byte for byte (ASCII text)


def reveal_now(tokens: Iterable[str]) -> Mapping[str, str]:
    """Reveal ``tokens`` in one recorded vault call for the request's reader (or a service
    reader outside a request); token -> value."""
    holder = _REQUEST.get() or RequestReveal(reader_id="service:unnamed")
    _reveal(holder, set(tokens))
    return holder.cache


def end_request(holder: Optional[RequestReveal]) -> None:
    """The request's warm reveals go to the audit writer as one record (the API middleware);
    a stream's later events are recorded as they are served."""
    if holder is not None:
        _AUDIT.end(holder)


def flush_audit() -> None:
    """Write the pending access records now (tests; the writer thread does it every second)."""
    _AUDIT.flush()


class _AuditWriter:
    """Access records of values served from this process's warm cache, written by a thread
    every ``EVERY`` s through ``vault.record`` (one statement per flush). A failed write is
    logged and turns warm serving off (``usable``) until the writer succeeds again, so values
    are then revealed only through the synchronous, recorded path; so is a backlog past
    ``MOST`` records."""
    EVERY = 1.0
    MOST = 10_000

    def __init__(self) -> None:
        self.pending: list[tuple[str, str]] = []
        self.failing: Optional[str] = None
        self.lock = threading.Lock()
        self.thread: Optional[threading.Thread] = None

    def usable(self) -> bool:
        return self.failing is None and len(self.pending) < self.MOST

    def note(self, holder: Optional[RequestReveal], warm: Mapping[str, str]) -> None:
        if holder is not None and not holder.ended:
            holder.warm.update(warm)
            return
        reader = holder.reader_id if holder is not None else "service:unnamed"
        self._add(reader, warm)

    def end(self, holder: RequestReveal) -> None:
        holder.ended = True
        if holder.warm:
            self._add(holder.reader_id, holder.warm)
            holder.warm = set()

    def _add(self, reader: str, tokens: Iterable[str]) -> None:
        with self.lock:
            self.pending.append((reader, ",".join(sorted(tokens))))
            if self.thread is None:
                self.thread = threading.Thread(target=self._loop, name="identity-audit",
                                               daemon=True)
                self.thread.start()

    def _loop(self) -> None:
        while True:
            time.sleep(self.EVERY)
            self.flush()

    def flush(self) -> None:
        with self.lock:
            batch, self.pending = self.pending, []
        if not batch:
            return
        # served values stay open another lifetime (in use); unread ones expire
        vault().values.touch({t for _, tokens in batch for t in tokens.split(",") if t})
        try:
            vault().store.record_many(batch)
            self.failing = None
        except Exception as error:  # noqa: BLE001 - logged, and warm serving stops (usable)
            import logging
            logging.getLogger("operating.crypto.identity").error(
                "identity access records not written (%d): %s", len(batch), type(error).__name__)
            self.failing = type(error).__name__
            with self.lock:
                self.pending[:0] = batch   # kept for the next attempt, never dropped


_AUDIT = _AuditWriter()


def plain_values(values: Sequence[Any], *, purpose: str) -> list[Any]:
    """Build-side reveal (a matcher that needs the written form): each value with tokens
    revealed, anything else unchanged. Off: ``values`` as a list."""
    return list(served(list(values), purpose=purpose)) if state() else list(values)


def _collect(value: Any, found: set[str]) -> None:
    if isinstance(value, str):
        if TOKEN_PREFIX in value:
            if len(value) == TOKEN_LENGTH and TOKEN_RE.fullmatch(value):
                found.add(value)   # a cell that is one token (most identity cells)
            else:
                found.update(TOKEN_RE.findall(value))
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _collect(key, found)
            _collect(item, found)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect(item, found)


def _json_safe(value: str, ascii_only: bool) -> bool:
    """Whether JSON writes ``value`` inside a string literal byte for byte as it is."""
    return '"' not in value and "\\" not in value and value.isprintable() \
        and (value.isascii() or not ascii_only)


def _json_text(text: str) -> bool:
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _reveal(holder: RequestReveal, found: set[str]) -> None:
    new = sorted(t for t in found if t not in holder.cache)
    if not new:
        return
    started = time.perf_counter()
    values = vault().detokenize_many(new, _DoorReader(holder.reader_id), strict=True)
    holder.cache.update(zip(new, values))   # strict: every value is text
    holder.calls += 1
    holder.tokens += len(new)
    holder.ms += (time.perf_counter() - started) * 1000


class _DoorReader:
    """The reader the existing door already allowed this payload for: the identity scope."""
    scopes = (SCOPE,)

    def __init__(self, reader_id: str):
        self.reader_id = reader_id


def substitute(value: Any, cache: Mapping[str, str]) -> Any:
    """``value`` with each token replaced from ``cache`` (``reveal_map``'s result)."""
    if isinstance(value, str):
        if TOKEN_PREFIX not in value:
            return value
        whole = cache.get(value)
        if whole is not None:   # a cell that is one token
            return whole
        ascii_only = value.isascii()
        escaping: list[bool] = []

        def raw(m: re.Match) -> str:
            got = cache[m.group(0)]
            if not escaping and not _json_safe(got, ascii_only):
                escaping.append(True)
            return got
        out = TOKEN_RE.sub(raw, value)
        if escaping and value.lstrip()[:1] in ("{", "[") and _json_text(value):
            # a JSON document as text (a tool result's text part) and a value JSON would write
            # differently (a quote, a backslash, a control or non-ASCII character): a token is
            # always inside a string literal, so its value goes in escaped as that literal
            # needs; every other byte stays as it was
            return TOKEN_RE.sub(lambda m: json.dumps(cache[m.group(0)],
                                                     ensure_ascii=ascii_only)[1:-1], value)
        return out
    if isinstance(value, Mapping):
        return {substitute(k, cache): substitute(v, cache) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [substitute(v, cache) for v in value]
    return value
