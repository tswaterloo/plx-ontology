"""Tokenisation vault: personal identifiers (names, email addresses, phone numbers, postal
addresses) replaced by random tokens in business tables; the values live only here, sealed under
the identity class.

One token per written form (``exact`` blind index), so a revealed value is byte for byte what
was stored and a screen shows exactly what it showed before tokenisation (business rule 1, 11-30).
Each entry also carries a ``match`` blind token of its kind's normal form (email lower case,
phone E.164, ...), so ``lookup`` finds every written form of one address, number or name; a
value its kind cannot normalise has no match token (exact lookup only) and is counted by the
caller, never indexed under a guessed form.

``tokenize_many`` costs at most two store round trips per batch (find the known forms, insert
the new ones); ``detokenize_many`` one (``VaultStore.reveal`` records the access and returns
the sealed values in one statement, so nothing is revealed without its record). The vault adds
no permission rule of its own: ``Reader.scopes`` are the scopes the caller's door allows
(``ALL_SCOPES`` only for the operator door). The store lives in its own database with its own
login (``operating.crypto.vault_pg``), so a dump of the business database holds tokens only.
There the reader's scopes are the vault's own (``vault.reader_scopes``; every scope only for a
login holding the full-reader role), whatever ``Reader.scopes`` says: the caller's scopes
decide only its own cache (``ValueCache``), never what leaves the database.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import datetime as dt
import os
import threading
import time
from collections import OrderedDict
from typing import Callable, Iterable, Mapping, Optional, Protocol, Sequence, Union

from operating.crypto.blind_index import EXACT, KINDS, BlindIndexer
from operating.crypto.classes import DataClass
from operating.crypto.envelope import Envelope, Field, Unreadable
from operating.crypto.errors import AccessDenied, AuditError, CryptoError, NormalisationError

VAULT_TABLE = "vault.entries"
VAULT_COLUMN = "value"
_TOKEN_RANDOM_BYTES = 16
from operating.vault_token import TOKEN_LENGTH, TOKEN_PREFIX  # noqa: E402  the one grammar
WARM_READER = "service:warm"   # the warm-up's reader (vault_pg.WARM_READER, one value)
WARM_HOURS = 24                # a start warms what readers opened in this window
NAMES_SCOPE = "names"          # the reader scope that opens audience names
ALL_SCOPES = ("*",)   # the operator door's reader: every scope (its own login), still recorded


class TokenNotFound(CryptoError):
    """A token the vault does not hold."""


@dataclass(frozen=True)
class VaultEntry:
    token: str
    kind: str
    scope: str
    blind: bytes            # exact form: unique per (kind, scope)
    sealed: bytes
    created_at: float
    match: Optional[bytes] = None   # the kind's normal form; None when it has none


class Reader(Protocol):
    """Who asks for values and which scopes the caller's permission door allows them."""
    reader_id: str
    scopes: Sequence[str]


class VaultStore(Protocol):
    def find_many(self, kind: str, scope: str, blinds: Sequence[bytes]) -> dict[bytes, str]:
        """exact blind -> token, for the forms already held (one round trip)."""
    def insert_many(self, entries: Sequence[VaultEntry]) -> dict[bytes, str]:
        """Insert each unless (kind, scope, blind) exists; exact blind -> the stored token (a
        concurrent writer's token wins, so one written form never gets two tokens)."""
    def find_match(self, kind: str, scope: str, match: bytes) -> list[str]: ...
    def reveal(self, tokens: Sequence[str], reader_id: str, scopes: Sequence[str],
               at: float, fetch: Optional[Sequence[str]] = None) -> list[VaultEntry]:
        """Record the access to all of ``tokens``; return the entries of ``fetch`` (default:
        all of ``tokens``; never a token outside them; any order) only when each exists and lies
        in ``scopes`` (``ALL_SCOPES``: any). Tokens not fetched are ones the caller opened before
        (``ValueCache``, scope checked by the caller). Raises TokenNotFound or AccessDenied
        after recording a refused access; AuditError when the record fails."""
    def recent_tokens(self, hours: int) -> list[str]:
        """The tokens readers (never the warm-up) opened in the last ``hours``: what a process
        start warms (no value leaves this way)."""
    def add_names(self, rows: Sequence[tuple[str, str, bytes]]) -> None:
        """(token, kind, sealed name) rows of audience keys and domains; existing ones kept."""
    def open_names(self, reader_id: str) -> list[tuple[str, str, bytes]]:
        """Every (token, kind, sealed name), recorded; AccessDenied for a reader without the
        names scope."""
    def record_many(self, entries: Sequence[tuple[str, str]]) -> None:
        """Access records (reader id, comma-joined tokens) of values the caller served from
        its own cache of values it opened through ``reveal``; raises when not written."""


class MemoryVaultStore:
    """The vault store in memory (tests, the benchmark). ``reader_scopes`` (reader id prefix
    -> scopes) makes it decide scopes as the database does (the longest prefix; an unknown
    reader opens nothing; '*' only with ``full``); without it the caller's scopes are used."""

    def __init__(self, reader_scopes: Optional[Mapping[str, Sequence[str]]] = None,
                 full: bool = False) -> None:
        self.reader_scopes = dict(reader_scopes) if reader_scopes is not None else None
        self.full = full
        self.names: dict[str, tuple[str, bytes]] = {}
        self.entries: dict[str, VaultEntry] = {}
        self.by_blind: dict[tuple[str, str, bytes], str] = {}
        self.access_log: list[tuple[tuple[str, ...], str, bool, float]] = []
        self.round_trips = 0
        self._lock = threading.Lock()

    def find_many(self, kind: str, scope: str, blinds: Sequence[bytes]) -> dict[bytes, str]:
        self.round_trips += 1
        return {b: self.by_blind[(kind, scope, b)] for b in blinds if (kind, scope, b) in self.by_blind}

    def insert_many(self, entries: Sequence[VaultEntry]) -> dict[bytes, str]:
        self.round_trips += 1
        out = {}
        with self._lock:
            for entry in entries:
                key = (entry.kind, entry.scope, entry.blind)
                if key not in self.by_blind:
                    self.entries[entry.token] = entry
                    self.by_blind[key] = entry.token
                out[entry.blind] = self.by_blind[key]
        return out

    def find_match(self, kind: str, scope: str, match: bytes) -> list[str]:
        self.round_trips += 1
        return sorted(e.token for e in self.entries.values()
                      if e.kind == kind and e.scope == scope and e.match == match)

    def record_access(self, tokens: list[str], reader_id: str, allowed: bool, at: float) -> None:
        self.access_log.append((tuple(tokens), reader_id, allowed, at))

    def scopes_of(self, reader_id: str, asked: Sequence[str]) -> Optional[tuple[str, ...]]:
        if self.reader_scopes is None:
            return tuple(asked)
        if self.full:
            return ALL_SCOPES
        best = max((p for p in self.reader_scopes if reader_id.startswith(p)), key=len,
                   default=None)
        return None if best is None else tuple(s for s in self.reader_scopes[best] if s != "*")

    def reveal(self, tokens: Sequence[str], reader_id: str, scopes: Sequence[str],
               at: float, fetch: Optional[Sequence[str]] = None) -> list[VaultEntry]:
        self.round_trips += 1
        wanted = list(tokens)
        asked = set(wanted)
        fetched = [t for t in dict.fromkeys(wanted if fetch is None else fetch) if t in asked]
        found = [self.entries.get(t) for t in fetched]
        missing = [t for t, e in zip(fetched, found) if e is None]
        granted = self.scopes_of(reader_id, scopes)
        allowed = (granted is not None and not missing
                   and all(_in_scopes(e.scope, granted) for e in found if e))
        try:
            self.record_access(wanted, reader_id, allowed, at)
        except Exception as error:
            raise AuditError("vault access log write failed; nothing revealed") from error
        if granted is None:
            raise AccessDenied(f"{reader_id} is not a reader the vault knows")
        if missing:
            raise TokenNotFound(_named(sorted(missing)))
        if not allowed:
            raise AccessDenied(f"{reader_id} may not detokenize these values")
        return found  # type: ignore[return-value]

    def record_many(self, entries: Sequence[tuple[str, str]]) -> None:
        for reader_id, tokens in entries:
            self.record_access(tokens.split(","), reader_id, True, time.time())

    def recent_tokens(self, hours: int) -> list[str]:
        self.round_trips += 1
        since = time.time() - hours * 3600
        return sorted({t for tokens, reader, allowed, at in self.access_log
                       if allowed and at > since and reader != WARM_READER
                       for t in tokens if t})

    def add_names(self, rows: Sequence[tuple[str, str, bytes]]) -> None:
        self.round_trips += 1
        with self._lock:
            for token, kind, sealed in rows:
                self.names.setdefault(token, (kind, sealed))

    def open_names(self, reader_id: str) -> list[tuple[str, str, bytes]]:
        self.round_trips += 1
        granted = self.scopes_of(reader_id, (NAMES_SCOPE,))
        allowed = granted is not None and (granted == ALL_SCOPES or NAMES_SCOPE in granted)
        self.record_access([], reader_id, allowed, time.time())
        if not allowed:
            raise AccessDenied(f"{reader_id} may not open audience names")
        return [(t, k, sealed) for t, (k, sealed) in sorted(self.names.items())]


class ValueCache:
    """Opened values (and their scope) by token, in process memory for ``ttl_seconds`` (whoever
    can read this process's memory holds the identity data keys anyway; adviser decision D6
    sets both lifetimes). A cached token is still recorded by the store on every request and
    scope-checked here; only its fetch and decryption are skipped. Entries never change (a
    token names one written form), so a long lifetime returns nothing stale. About 200 bytes a
    value: the measured ~160k identities are ~30 MB."""

    def __init__(self, ttl_seconds: float = 3600.0, max_entries: int = 1_000_000,
                 clock: Callable[[], float] = time.monotonic):
        self.ttl, self.max, self.clock = ttl_seconds, max_entries, clock
        self._items: "OrderedDict[str, tuple[str, str, float]]" = OrderedDict()
        self._lock = threading.Lock()
        self.hits = self.misses = 0

    def get_many(self, tokens: Iterable[str]) -> dict[str, tuple[str, str]]:
        """token -> (value, scope) of the cached ones."""
        now, out = self.clock(), {}
        with self._lock:
            for token in tokens:
                item = self._items.get(token)
                if item is not None and item[2] > now:
                    out[token] = (item[0], item[1])
                    self._items.move_to_end(token)
                elif item is not None:
                    del self._items[token]
            self.hits += len(out)
        return out

    def touch(self, tokens: Iterable[str]) -> int:
        """Keep the cached ``tokens`` another lifetime (they were just served): values in use
        stay open, values nobody reads expire. The audit writer calls it off the request's
        path. Returns how many were cached."""
        until = self.clock() + self.ttl
        n = 0
        with self._lock:
            for token in tokens:
                item = self._items.get(token)
                if item is not None:
                    self._items[token] = (item[0], item[1], until)
                    n += 1
        return n

    def snapshot(self) -> tuple[Mapping[str, tuple[str, str, float]], float]:
        """(token -> (value, scope, until), now) for a caller's lock-free reads (a dict read
        is atomic in CPython): a served string's tokens cost one lookup each."""
        return self._items, self.clock()

    def put_many(self, values: Mapping[str, tuple[str, str]]) -> None:
        until = self.clock() + self.ttl
        with self._lock:
            for token, (value, scope) in values.items():
                self._items[token] = (value, scope, until)
                self._items.move_to_end(token)
            self.misses += len(values)
            while len(self._items) > self.max:
                self._items.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


def _named(tokens: Sequence[str]) -> str:
    """An error message naming the count and the first few tokens (a message, not a read)."""
    shown = tokens[:5]  # guard-ok: an error message names a few; the count says how many
    return f"{len(tokens)} not in the vault: {', '.join(shown)}"


def _in_scopes(scope: str, scopes: Sequence[str]) -> bool:
    return tuple(scopes) == ALL_SCOPES or scope in scopes


def _month(at: float) -> str:
    return dt.datetime.fromtimestamp(at, dt.timezone.utc).strftime("%Y-%m")


def new_token() -> str:
    return TOKEN_PREFIX + base64.b32encode(os.urandom(_TOKEN_RANDOM_BYTES)).decode("ascii").rstrip("=").lower()


class TokenVault:
    def __init__(self, envelope: Envelope, indexer: BlindIndexer, store: VaultStore,
                 clock: Callable[[], float] = time.time, values: Optional[ValueCache] = None):
        self.envelope, self.indexer, self.store, self.clock = envelope, indexer, store, clock
        self.values = values if values is not None else ValueCache()
        self.unmatched = 0   # values tokenised whose kind could not normalise them (exact only)

    @staticmethod
    def field(scope: str) -> Field:
        return Field(DataClass.IDENTITY, VAULT_TABLE, VAULT_COLUMN, scope)

    def _exact(self, scope: str, value: str) -> bytes:
        return self.indexer.token(DataClass.IDENTITY, scope, EXACT, value)

    def _match(self, kind: str, scope: str, value: str) -> Optional[bytes]:
        try:
            return self.indexer.token(DataClass.IDENTITY, scope, kind, value)
        except NormalisationError:
            return None

    def tokenize(self, kind: str, value: str, scope: str) -> str:
        return self.tokenize_many(kind, [value], scope)[0]

    def tokenize_many(self, kind: str, values: Iterable[str], scope: str) -> list[str]:
        """The token of each value (same order, duplicates allowed); new forms are sealed and
        inserted in one batch."""
        if kind not in KINDS:
            raise NormalisationError(f"unknown vault kind {kind!r}")
        wanted = list(values)
        for value in wanted:
            if not isinstance(value, str) or not value:
                raise NormalisationError("a vault value is non-empty text")
        forms = list(dict.fromkeys(wanted))
        blinds = {v: self._exact(scope, v) for v in forms}
        known = self.store.find_many(kind, scope, list(blinds.values())) if forms else {}
        fresh = []
        now = self.clock()
        for value in forms:
            if blinds[value] in known:
                continue
            token = new_token()
            match = self._match(kind, scope, value)
            if match is None:
                self.unmatched += 1
            sealed = self.envelope.seal(self.field(scope), token, value, _month(now))
            fresh.append(VaultEntry(token, kind, scope, blinds[value], sealed, now, match))
        if fresh:
            known.update(self.store.insert_many(fresh))
        return [known[blinds[v]] for v in wanted]

    def lookup(self, kind: str, value: str, scope: str) -> list[str]:
        """Every token whose value is this one in the kind's normal form (all written forms of
        one address), or the exact form's token when the kind cannot normalise it; [] when the
        vault has never seen it in that scope. Never creates one."""
        match = self._match(kind, scope, value)
        if match is not None:
            return self.store.find_match(kind, scope, match)
        found = self.store.find_many(kind, scope, [self._exact(scope, value)])
        return sorted(found.values())

    def warm_values(self, reader: Reader, hours: int = WARM_HOURS,
                    batch: int = 20_000) -> dict[str, int]:
        """Open into the process cache the values readers opened in the last ``hours`` (the
        vault's access log; never every value), batch by batch, each batch recorded as one
        access, so a returning reader does not wait on fetching and opening after a start.
        Values that do not open are counted and left out (a read of one then goes cold)."""
        tokens = self.store.recent_tokens(hours)
        unreadable = 0
        for at in range(0, len(tokens), batch):
            out = self.detokenize_many(tokens[at:at + batch], reader, strict=False)
            unreadable += sum(1 for v in out if isinstance(v, Unreadable))
        return {"tokens": len(tokens), "unreadable": unreadable}

    def detokenize(self, token: str, reader: Reader) -> str:
        value = self.detokenize_many([token], reader, strict=True)[0]
        assert isinstance(value, str)
        return value

    def detokenize_many(self, tokens: Iterable[str], reader: Reader, strict: bool = True
                        ) -> list[Union[str, Unreadable]]:
        """A page's tokens in one store round trip with one access record (every token checked
        and recorded, cached ones too), the values not in the process cache fetched and opened
        with each distinct DEK unwrapped once. Refused whole (AccessDenied) if any one is
        outside the reader's scopes."""
        wanted = list(tokens)
        if not wanted:
            return []
        scopes = tuple(reader.scopes)
        cached = self.values.get_many(wanted)
        outside = sorted(t for t, (_, scope) in cached.items() if not _in_scopes(scope, scopes))
        known: dict[str, Union[str, Unreadable]] = {t: v for t, (v, _) in cached.items()}
        # outside the reader's scopes: fetched, so the store refuses and records the refusal
        fetch = [t for t in dict.fromkeys(wanted) if t not in known or t in outside]
        entries = self.store.reveal(wanted, reader.reader_id, scopes, self.clock(), fetch)
        if outside:   # a store that did not refuse them: refused here all the same
            raise AccessDenied(f"{reader.reader_id} may not detokenize these values")
        by_scope: dict[str, list[VaultEntry]] = {}
        for entry in entries:
            by_scope.setdefault(entry.scope, []).append(entry)
        opened_ok: dict[str, tuple[str, str]] = {}
        for scope, group in by_scope.items():
            opened = self.envelope.open_many(
                self.field(scope), [(e.token, e.sealed) for e in group], strict)
            for entry, value in zip(group, opened):
                if isinstance(value, bytes):
                    text = value.decode("utf-8")
                    opened_ok[entry.token] = (text, scope)
                    known[entry.token] = text
                else:
                    known[entry.token] = value
        self.values.put_many(opened_ok)
        missing = [t for t in fetch if t not in known]
        if missing:   # the store returned fewer entries than asked: never a silent gap
            raise TokenNotFound(_named(missing))
        return [known[t] for t in wanted]
