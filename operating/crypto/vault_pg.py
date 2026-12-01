"""The identity vault's own Postgres database (``plx_vault``): entries, the access log and the
identity class's key table, with the roles that keep them apart from the business database.

Not a migration (``operating/pg/migrations`` apply on every deploy to ``plx``): the vault is a
separate database created and upgraded by hand with ``python3 -m operating.crypto.vault_setup``
(it prints the SQL; ``--apply`` runs it on a DSN the operator names).

Roles (no passwords: local socket, peer/ident mapping, as the business database):

* ``vault_owner`` owns the schemas; nobody logs in as it for reads.
* ``vault_app`` (the API and the build, through ``PgVaultStore``): may look entries up by their
  blind tokens and insert new ones, but has no SELECT on ``sealed`` and no right on the access
  log: a sealed value leaves the database only through ``vault.reveal``, which writes the access
  record in the same statement. So even the app's own login cannot bulk-read the vault without
  a record per read, and the sealed values are useless without the identity KMS key.
* The key table ``crypto.data_keys`` (identity DEKs and the vault's blind-index root, wrapped by
  KMS) lives in the vault database too, so the business database holds neither keys nor values.

One round trip per page: ``reveal`` is one ``SELECT * FROM vault.reveal(...)`` (values the
app process already opened are checked and recorded but not fetched again).
"""
from __future__ import annotations

import datetime as dt
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional, Sequence

from operating.crypto.blind_index import KINDS
from operating.crypto.classes import DataClass
from operating.crypto.errors import AccessDenied, AuditError, CryptoError
from operating.crypto.keys import KeyRecord
from operating.crypto.vault import (NAMES_SCOPE, WARM_HOURS, WARM_READER,  # noqa: F401
                                     TokenNotFound, VaultEntry)

OWNER_ROLE = "vault_owner"
APP_ROLE = "vault_app"
FULL_ROLE = "vault_full"          # every scope: granted by hand to the operator door's login only
OPERATOR_ROLE = "vault_operator"  # the operator door's login (member of FULL_ROLE)
DATABASE = "plx_vault"
# identity.start_warming's reader (its reads never seed a warm), the scope that opens
# vault.names and the warm window: one definition each, in operating.crypto.vault

_KIND_LIST = ", ".join(f"'{k}'" for k in KINDS)

# The one definition of the vault database's objects (setup prints and applies this; the
# tests apply it to a throwaway database).
DDL = f"""
CREATE SCHEMA IF NOT EXISTS vault;
CREATE SCHEMA IF NOT EXISTS crypto;

CREATE TABLE IF NOT EXISTS vault.entries (
  token      text PRIMARY KEY CHECK (token ~ '^tk_[a-z2-7]{{26}}$'),
  kind       text NOT NULL CHECK (kind IN ({_KIND_LIST})),
  scope      text NOT NULL CHECK (scope <> ''),
  blind      bytea NOT NULL CHECK (length(blind) = 33),
  match      bytea CHECK (match IS NULL OR length(match) = 33),
  sealed     bytea NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, scope, blind)
);
CREATE INDEX IF NOT EXISTS entries_match ON vault.entries (kind, scope, match)
  WHERE match IS NOT NULL;

CREATE TABLE IF NOT EXISTS vault.access_log (
  id        bigserial PRIMARY KEY,
  at        timestamptz NOT NULL DEFAULT now(),
  reader_id text NOT NULL CHECK (reader_id <> ''),
  allowed   boolean NOT NULL,
  n         integer NOT NULL,
  tokens    text NOT NULL            -- the asked tokens, comma separated (never values)
);
-- who really asked: the database login (peer-mapped from the OS user), never a parameter;
-- what was asked (values, names) and the scopes the vault's own table gave the reader
ALTER TABLE vault.access_log ADD COLUMN IF NOT EXISTS db_user name NOT NULL DEFAULT session_user;
ALTER TABLE vault.access_log ADD COLUMN IF NOT EXISTS what text NOT NULL DEFAULT 'values';
ALTER TABLE vault.access_log ADD COLUMN IF NOT EXISTS scopes text[];
CREATE INDEX IF NOT EXISTS access_log_at ON vault.access_log (at);

-- Which scopes a reader may open, decided here and never by the caller: the longest
-- ``reader_prefix`` of the reader id wins; a reader no row covers opens nothing. '*' (every
-- scope) is never a row: only a login that is a member of a role in ``vault.full_roles``
-- (the operator door's) opens every scope. The app login can neither read nor write these.
CREATE TABLE IF NOT EXISTS vault.reader_scopes (
  reader_prefix text PRIMARY KEY,
  scopes     text[] NOT NULL CHECK (cardinality(scopes) > 0 AND NOT ('*' = ANY (scopes))
                                    AND array_position(scopes, NULL) IS NULL),
  note       text NOT NULL DEFAULT '',
  granted_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS vault.full_roles (role name PRIMARY KEY);

-- Audience keys' and domains' written names (operating.crypto.audience), sealed under the
-- identity class; the business database holds only their keyed tokens.
CREATE TABLE IF NOT EXISTS vault.names (
  token      text PRIMARY KEY CHECK (token ~ '^[a-z][a-z0-9-]*:aud1_[a-z2-7]{{26}}$'
                                     OR token ~ '^dom1_[a-z2-7]{{26}}$'),
  kind       text NOT NULL CHECK (kind IN ('audience', 'domain')),
  sealed     bytea NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION vault.scopes_of(p_reader text) RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
SELECT CASE
  WHEN EXISTS (SELECT 1 FROM vault.full_roles f
                WHERE pg_has_role(session_user, f.role, 'MEMBER')) THEN ARRAY['*']
  ELSE (SELECT r.scopes FROM vault.reader_scopes r
         WHERE starts_with(coalesce(p_reader, ''), r.reader_prefix)
         ORDER BY length(r.reader_prefix) DESC LIMIT 1)
END
$fn$;

CREATE TABLE IF NOT EXISTS crypto.data_keys (
  dek_id       bytea PRIMARY KEY CHECK (length(dek_id) = 16),
  data_class   text  NOT NULL CHECK (data_class IN ('identity','search')),
  scope        text  NOT NULL,
  period       text  NOT NULL,
  kek_id       text  NOT NULL,
  wrapped      bytea NOT NULL,
  state        text  NOT NULL DEFAULT 'active'
               CHECK (state IN ('active','decrypt_only','destroyed')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  rewrapped_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS data_keys_one_active
  ON crypto.data_keys (data_class, scope, period) WHERE state = 'active';

-- The only way a sealed value leaves the database. Every asked token is recorded (the caller's
-- own cache answers some of them: they are recorded, not fetched); the reader's scopes come
-- from ``vault.scopes_of`` (this database's own table, never the caller); the tokens of
-- ``p_fetch`` (only those among ``p_tokens``) are returned only when the reader is known and
-- all of them exist and lie in its scopes; a refused or partly unknown request is recorded
-- as refused (with the login that asked) and returns one refusal row.
DROP FUNCTION IF EXISTS vault.reveal(text, text, text[], text);
CREATE OR REPLACE FUNCTION vault.reveal(p_reader text, p_tokens text, p_fetch text)
RETURNS TABLE (token text, kind text, scope text, blind bytea, match bytea, sealed bytea,
               created_at timestamptz, refusal text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
WITH sc AS (SELECT vault.scopes_of(p_reader) AS s),
asked AS (SELECT DISTINCT u.t FROM unnest(string_to_array(p_tokens, ',')) u(t)),
wanted AS (SELECT DISTINCT f.t FROM unnest(string_to_array(p_fetch, ',')) f(t)
             JOIN asked a ON a.t = f.t),
got AS (SELECT f.t, e.token, e.kind, e.scope, e.blind, e.match, e.sealed, e.created_at
          FROM wanted f LEFT JOIN vault.entries e ON e.token = f.t),
verdict AS (
  SELECT count(*) FILTER (WHERE got.token IS NULL) AS missing,
         count(*) FILTER (WHERE got.token IS NOT NULL AND NOT coalesce(
             '*' = ANY ((SELECT s FROM sc)::text[])
             OR got.scope = ANY ((SELECT s FROM sc)::text[]), false))
           AS outside,
         (SELECT s FROM sc) IS NULL AS unknown_reader,
         (array_agg(got.t ORDER BY got.t) FILTER (WHERE got.token IS NULL))[1:5] AS missing_tokens
    FROM got),
logged AS (
  INSERT INTO vault.access_log (reader_id, allowed, n, tokens, what, scopes)
  SELECT p_reader, v.missing = 0 AND v.outside = 0 AND NOT v.unknown_reader,
         cardinality(string_to_array(p_tokens, ',')), p_tokens, 'values', (SELECT s FROM sc)
    FROM verdict v
  RETURNING allowed)
SELECT got.token, got.kind, got.scope, got.blind, got.match, got.sealed, got.created_at,
       NULL::text
  FROM logged l, got
 WHERE l.allowed
UNION ALL
SELECT NULL::text, NULL::text, NULL::text, NULL::bytea, NULL::bytea, NULL::bytea,
       NULL::timestamptz,
       CASE WHEN v.unknown_reader THEN 'unknown_reader'
            WHEN v.missing > 0 THEN 'missing:' || array_to_string(v.missing_tokens, ',')
            ELSE 'denied' END
  FROM logged l, verdict v
 WHERE NOT l.allowed
$fn$;

-- Every audience/domain name, for a reader the vault's table gives scope 'names' (the API's
-- door decides grant patterns on written keys): one access record per call.
CREATE OR REPLACE FUNCTION vault.open_names(p_reader text)
RETURNS TABLE (token text, kind text, sealed bytea, refusal text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
WITH sc AS (SELECT vault.scopes_of(p_reader) AS s),
logged AS (
  INSERT INTO vault.access_log (reader_id, allowed, n, tokens, what, scopes)
  SELECT p_reader, coalesce('*' = ANY (sc.s) OR '{NAMES_SCOPE}' = ANY (sc.s), false),
         (SELECT count(*) FROM vault.names)::integer, '', 'names', sc.s
    FROM sc
  RETURNING allowed)
SELECT n.token, n.kind, n.sealed, NULL::text FROM logged l, vault.names n WHERE l.allowed
UNION ALL
SELECT NULL::text, NULL::text, NULL::bytea, 'denied' FROM logged l WHERE NOT l.allowed
$fn$;

-- The tokens readers opened in the last ``p_hours`` (never the warm-up's own reads): what an
-- API start warms (tokens only; values still leave through vault.reveal, recorded).
CREATE OR REPLACE FUNCTION vault.recent_tokens(p_hours integer)
RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
SELECT DISTINCT u.t
  FROM vault.access_log a, unnest(string_to_array(a.tokens, ',')) u(t)
 WHERE a.allowed AND a.what = 'values' AND a.reader_id <> '{WARM_READER}'
   AND a.at > now() - make_interval(hours => greatest(p_hours, 0)) AND u.t <> ''
 ORDER BY 1
$fn$;

-- Access records of values the app served from its own cache (values it opened through
-- vault.reveal): written by its audit thread, off the request's path.
CREATE OR REPLACE FUNCTION vault.record(p_readers text[], p_tokens text[])
RETURNS integer
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
WITH ins AS (
  INSERT INTO vault.access_log (reader_id, allowed, n, tokens, what)
  SELECT u.r, true, cardinality(string_to_array(u.t, ',')), u.t, 'values'
    FROM unnest(p_readers, p_tokens) u(r, t)
  RETURNING 1)
SELECT count(*)::integer FROM ins
$fn$;
"""


def grants(owner: str = OWNER_ROLE, app: str = APP_ROLE, full: str = FULL_ROLE) -> str:
    """Ownership and the app role's narrow rights (run as a superuser or the owner). ``full``
    (a NOLOGIN role, granted by hand to the operator door's login only) has the app role's
    rights and is the one role whose members open every scope (``vault.full_roles``)."""
    return f"""
ALTER SCHEMA vault OWNER TO {owner};
ALTER SCHEMA crypto OWNER TO {owner};
ALTER TABLE vault.entries OWNER TO {owner};
ALTER TABLE vault.access_log OWNER TO {owner};
ALTER TABLE vault.reader_scopes OWNER TO {owner};
ALTER TABLE vault.full_roles OWNER TO {owner};
ALTER TABLE vault.names OWNER TO {owner};
ALTER TABLE crypto.data_keys OWNER TO {owner};
ALTER FUNCTION vault.scopes_of(text) OWNER TO {owner};
ALTER FUNCTION vault.reveal(text, text, text) OWNER TO {owner};
ALTER FUNCTION vault.open_names(text) OWNER TO {owner};
ALTER FUNCTION vault.recent_tokens(integer) OWNER TO {owner};
ALTER FUNCTION vault.record(text[], text[]) OWNER TO {owner};
REVOKE ALL ON SCHEMA vault, crypto FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA vault, crypto FROM PUBLIC;
REVOKE ALL ON FUNCTION vault.scopes_of(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION vault.reveal(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION vault.open_names(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION vault.recent_tokens(integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION vault.record(text[], text[]) FROM PUBLIC;
GRANT USAGE ON SCHEMA vault, crypto TO {app};
GRANT SELECT (token, kind, scope, blind, match), INSERT ON vault.entries TO {app};
GRANT SELECT (token, kind), INSERT ON vault.names TO {app};
GRANT EXECUTE ON FUNCTION vault.reveal(text, text, text) TO {app};
GRANT EXECUTE ON FUNCTION vault.open_names(text) TO {app};
GRANT EXECUTE ON FUNCTION vault.recent_tokens(integer) TO {app};
GRANT EXECUTE ON FUNCTION vault.record(text[], text[]) TO {app};
GRANT SELECT, INSERT, UPDATE (state, wrapped, kek_id, rewrapped_at) ON crypto.data_keys TO {app};
GRANT {app} TO {full};
INSERT INTO vault.full_roles (role) VALUES ('{full}') ON CONFLICT DO NOTHING;
"""


# The reader table's starting rows (printed by ``vault_setup plan``; run as the owner): every
# app reader opens the one organisation-wide identity scope (adviser decision V5), and only
# the audience door's service reader opens the names. Per-mailbox scopes are rows here later.
SEED_READERS = (
    ("", ("org",), "every app reader: the one organisation-wide identity scope (V5)"),
    ("service:audience-door", (NAMES_SCOPE,), "the API's door: audience and domain names"),
)


def seed_sql() -> str:
    def lit(text: str) -> str:
        return "'" + text.replace("'", "''") + "'"
    rows = ",\n  ".join(f"({lit(p)}, ARRAY[{', '.join(lit(s) for s in sc)}], {lit(n)})"
                         for p, sc, n in SEED_READERS)
    return ("INSERT INTO vault.reader_scopes (reader_prefix, scopes, note) VALUES\n  "
            + rows + "\nON CONFLICT (reader_prefix) DO NOTHING;\n")


class VaultUnavailable(CryptoError):
    """The vault database could not be reached or refused a statement (typed, never empty)."""


class _Pool:
    """A few autocommit connections to the vault database, opened on first use (concurrent
    requests do not queue behind one connection; a broken one is dropped, not reused)."""

    def __init__(self, conninfo: str, size: int = 8):
        self.conninfo, self.size = conninfo, size
        self._idle: list[Any] = []
        self._lock = threading.Lock()

    @contextmanager
    def conn(self) -> Iterator[Any]:
        import psycopg
        with self._lock:
            conn = self._idle.pop() if self._idle else None
        try:
            if conn is None:
                conn = psycopg.connect(self.conninfo, autocommit=True)
            yield conn
        except psycopg.Error as error:
            if conn is not None:
                conn.close()
            raise VaultUnavailable(f"vault database: {type(error).__name__}") from error
        except BaseException:
            if conn is not None:
                conn.close()
            raise
        else:
            with self._lock:
                if len(self._idle) < self.size and not conn.closed:
                    self._idle.append(conn)
                    conn = None
            if conn is not None:
                conn.close()

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            conn.close()


def _ts(at: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(at, dt.timezone.utc)


def _epoch(value: Any) -> float:
    return value.timestamp() if isinstance(value, dt.datetime) else float(value or 0.0)


class PgVaultStore:
    """``VaultStore`` over the vault database (role ``vault_app``)."""

    def __init__(self, conninfo: str, pool_size: int = 8):
        self.pool = _Pool(conninfo, pool_size)
        self.round_trips = 0

    def find_many(self, kind: str, scope: str, blinds: Sequence[bytes]) -> dict[bytes, str]:
        if not blinds:
            return {}
        self.round_trips += 1
        with self.pool.conn() as conn:
            rows = conn.execute(
                "SELECT blind, token FROM vault.entries WHERE kind = %s AND scope = %s "
                "AND blind = ANY(%s)", (kind, scope, list(blinds))).fetchall()
        return {bytes(b): t for b, t in rows}

    def insert_many(self, entries: Sequence[VaultEntry]) -> dict[bytes, str]:
        if not entries:
            return {}
        self.round_trips += 1
        cols = list(zip(*[(e.token, e.kind, e.scope, e.blind, e.match, e.sealed, _ts(e.created_at))
                          for e in entries]))
        with self.pool.conn() as conn:
            got = {bytes(b): t for b, t in conn.execute(
                "INSERT INTO vault.entries (token, kind, scope, blind, match, sealed, created_at) "
                "SELECT * FROM unnest(%s::text[], %s::text[], %s::text[], %s::bytea[], "
                "%s::bytea[], %s::bytea[], %s::timestamptz[]) "
                "ON CONFLICT (kind, scope, blind) DO NOTHING RETURNING blind, token",
                [list(c) for c in cols]).fetchall()}
            lost = [e for e in entries if e.blind not in got]
            if lost:   # a concurrent writer's token won: read the winners (rare)
                self.round_trips += 1
                for kind, scope in {(e.kind, e.scope) for e in lost}:
                    got.update({bytes(b): t for b, t in conn.execute(
                        "SELECT blind, token FROM vault.entries WHERE kind = %s AND scope = %s "
                        "AND blind = ANY(%s)", (kind, scope,
                                                [e.blind for e in lost
                                                 if (e.kind, e.scope) == (kind, scope)])).fetchall()})
        missing = [e for e in entries if e.blind not in got]
        if missing:
            raise VaultUnavailable(f"{len(missing)} vault entries neither inserted nor found")
        return got

    def find_match(self, kind: str, scope: str, match: bytes) -> list[str]:
        self.round_trips += 1
        with self.pool.conn() as conn:
            return [t for (t,) in conn.execute(
                "SELECT token FROM vault.entries WHERE kind = %s AND scope = %s AND match = %s "
                "ORDER BY token", (kind, scope, match)).fetchall()]

    def recent_tokens(self, hours: int) -> list[str]:
        """The tokens readers opened in the last ``hours`` (``vault.recent_tokens``: never the
        warm-up's own reads; tokens only, no value leaves this way)."""
        self.round_trips += 1
        with self.pool.conn() as conn:
            return [t for (t,) in conn.execute("SELECT * FROM vault.recent_tokens(%s)",
                                               (int(hours),)).fetchall()]

    def add_names(self, rows: Sequence[tuple[str, str, bytes]]) -> None:
        """(token, kind, sealed name) rows into ``vault.names``; a name already held is kept."""
        if not rows:
            return
        self.round_trips += 1
        with self.pool.conn() as conn:
            conn.execute("INSERT INTO vault.names (token, kind, sealed) SELECT * FROM "
                         "unnest(%s::text[], %s::text[], %s::bytea[]) ON CONFLICT (token) "
                         "DO NOTHING", [list(c) for c in zip(*rows)])

    def open_names(self, reader_id: str) -> list[tuple[str, str, bytes]]:
        """Every (token, kind, sealed name), recorded; AccessDenied when the vault's reader
        table does not give ``reader_id`` the names scope."""
        self.round_trips += 1
        try:
            with self.pool.conn() as conn:
                rows = conn.execute("SELECT * FROM vault.open_names(%s)",
                                    (reader_id,)).fetchall()
        except VaultUnavailable as error:
            raise AuditError("vault access record not written; nothing opened") from error
        if len(rows) == 1 and rows[0][3] is not None:
            raise AccessDenied(f"{reader_id} may not open audience names")
        return [(t, k, bytes(sealed)) for t, k, sealed, _ in rows]

    def record_many(self, entries: Sequence[tuple[str, str]]) -> None:
        with self.pool.conn() as conn:
            done = conn.execute("SELECT vault.record(%s, %s)", ([r for r, _ in entries],
                                                                [t for _, t in entries])).fetchone()[0]
        if done != len(entries):
            raise VaultUnavailable(f"{done} of {len(entries)} access records written")

    def reveal(self, tokens: Sequence[str], reader_id: str, scopes: Sequence[str],
               at: float, fetch: Optional[Sequence[str]] = None) -> list[VaultEntry]:
        self.round_trips += 1
        wanted = list(tokens)
        fetch = wanted if fetch is None else list(fetch)
        try:
            with self.pool.conn() as conn:
                # tokens as one comma-joined text: a 1,000-element array parameter alone
                # cost ~0.9 ms to send and parse (11-30, sb4ec)
                # the reader's scopes are the vault's own (vault.scopes_of), never sent
                rows = conn.execute("SELECT * FROM vault.reveal(%s, %s, %s)",
                                    (reader_id, ",".join(wanted), ",".join(fetch))).fetchall()
        except VaultUnavailable as error:
            # the record is written in the same statement: a failed statement revealed nothing
            raise AuditError("vault access record not written; nothing revealed") from error
        if len(rows) == 1 and rows[0][7] is not None:
            refusal = rows[0][7]
            if refusal.startswith("missing:"):
                raise TokenNotFound(refusal[len("missing:"):])
            if refusal == "unknown_reader":
                raise AccessDenied(f"{reader_id} is not a reader the vault knows")
            raise AccessDenied(f"{reader_id} may not detokenize these values")
        if len(rows) != len(set(fetch)):
            raise VaultUnavailable(f"vault returned {len(rows)} of {len(set(fetch))} entries")
        return [VaultEntry(t, k, s, bytes(b), bytes(sealed), _epoch(c),
                           bytes(m) if m is not None else None)
                for t, k, s, b, m, sealed, c, _ in rows]


class PgKeyStore:
    """``KeyStore`` (operating.crypto.keys) over ``crypto.data_keys`` in the vault database."""

    _COLS = "dek_id, data_class, scope, period, kek_id, wrapped, state, created_at"

    def __init__(self, conninfo: str, pool: Optional[_Pool] = None):
        self.pool = pool or _Pool(conninfo, 2)

    @staticmethod
    def _record(row: Sequence[Any]) -> KeyRecord:
        dek_id, data_class, scope, period, kek_id, wrapped, state, created = row
        return KeyRecord(bytes(dek_id), DataClass(data_class), scope, period, kek_id,
                         bytes(wrapped), state, _epoch(created))

    def get(self, dek_id: bytes) -> Optional[KeyRecord]:
        with self.pool.conn() as conn:
            row = conn.execute(f"SELECT {self._COLS} FROM crypto.data_keys WHERE dek_id = %s",
                               (dek_id,)).fetchone()
        return self._record(row) if row else None

    def active(self, data_class: DataClass, scope: str, period: str) -> Optional[KeyRecord]:
        with self.pool.conn() as conn:
            row = conn.execute(f"SELECT {self._COLS} FROM crypto.data_keys WHERE data_class = %s "
                               "AND scope = %s AND period = %s AND state = 'active'",
                               (data_class.value, scope, period)).fetchone()
        return self._record(row) if row else None

    def insert_active(self, record: KeyRecord) -> KeyRecord:
        with self.pool.conn() as conn:
            conn.execute("INSERT INTO crypto.data_keys (dek_id, data_class, scope, period, kek_id, "
                         "wrapped, state, created_at) VALUES (%s, %s, %s, %s, %s, %s, 'active', %s) "
                         "ON CONFLICT DO NOTHING",
                         (record.dek_id, record.data_class.value, record.scope, record.period,
                          record.kek_id, record.wrapped, _ts(record.created_at)))
        winner = self.active(record.data_class, record.scope, record.period)
        if winner is None:
            raise VaultUnavailable("no active data key after insert")
        return record if winner.dek_id == record.dek_id else winner

    def set_state(self, dek_id: bytes, state: str) -> None:
        with self.pool.conn() as conn:
            if conn.execute("UPDATE crypto.data_keys SET state = %s WHERE dek_id = %s",
                            (state, dek_id)).rowcount != 1:
                raise VaultUnavailable(f"no data key {dek_id.hex()}")

    def swap_wrapped(self, dek_id: bytes, old_wrapped: bytes, new_wrapped: bytes,
                     new_kek_id: str) -> bool:
        with self.pool.conn() as conn:
            return conn.execute("UPDATE crypto.data_keys SET wrapped = %s, kek_id = %s, "
                                "rewrapped_at = now() WHERE dek_id = %s AND wrapped = %s",
                                (new_wrapped, new_kek_id, dek_id, old_wrapped)).rowcount == 1

    def records(self, data_class: Optional[DataClass] = None) -> Iterator[KeyRecord]:
        with self.pool.conn() as conn:
            rows = conn.execute(f"SELECT {self._COLS} FROM crypto.data_keys WHERE %s::text IS NULL "
                                "OR data_class = %s ORDER BY created_at, dek_id",
                                (data_class.value if data_class else None,
                                 data_class.value if data_class else None)).fetchall()
        return iter([self._record(r) for r in rows])
