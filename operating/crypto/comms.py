"""Communications content (email, Teams, SharePoint and attachment text, subjects, previews,
file names) stored only as ciphertext, every reader seeing exactly what it sees today.
Design, rollout and limits: docs/data-protection.md 13.

Switch ``PLX_COMMS_CRYPTO`` (read on every call; default off):

* unset, ``off`` or ``0``: every helper here returns the SQL or value it was given (same
  string, no extension call, no key, no network), so every statement, view and row is byte for
  byte what it is without this module.
* ``read``: readers open what they read (``opened`` / ``opened_body`` in their SQL, the
  ``plx_aead`` extension in the database, ``attach`` on every pooled connection); a value that
  is not sealed reads as stored, so rows written before stay readable. Writers write plaintext.
* ``on``: ``read``, and writers seal the columns of ``COLUMNS`` whose readers are all converted
  (``ready``): a column with a reader still listed in ``PENDING`` keeps being written plain.
* any other value: ``CommsConfigError`` (fail closed: never a guessed state).

Rollout: off -> read on every process (API, build, workers) -> on. Rollback: on -> read
(writers stop sealing, sealed rows still open) -> the sealed rows opened in place (a
backfill, not built yet: docs/data-protection.md 13.6) -> off.

Keys: data keys (DEKs) of class comms per (scope, period): scope an opaque id per audience
(a mailbox, a team chat, a site: ``crypto.comms_scopes`` maps the row's audience key to a
random id, so no name or address reaches a key context or CloudTrail), period the month of
the item ('YYYY-MM'). Each DEK is stored KMS-wrapped (``wrapped``) and wrapped under the
database-open key (``db_wrapped``): the DOK is itself a comms DEK (scope ``db-open``), held
unwrapped only in the API's memory and in the sessions it loads it into, so the database opens
any comms value for a loaded session without one KMS call per key, and nothing else opens it.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import time
from typing import Any, Callable, Iterable, Mapping, Optional
import weakref

from operating.crypto.errors import CryptoError

SWITCH = "PLX_COMMS_CRYPTO"
REGION_ENV = "PLX_KMS_REGION"          # adviser decision D2 (default: the server's own region)
KEK_ENV = "PLX_KMS_KEY_COMMS"          # the comms class's KMS key id (ARN or alias): not a secret
DSN_ENV = "PLX_PG_DSN"
KEYS_ENV = "PLX_COMMS_KEYS"      # this process's key role: reader (default) or writer (``key_role``)
_OFF, _READ, _ON = ("", "off", "0"), ("read",), ("on", "1")

# A sealed text value: U+FDD0 (a Unicode noncharacter, reserved for internal use, never in
# interchanged text) then the base64 envelope. Our own format tag, as the envelope's version
# byte is: never a meaning read from the text (guard-ok: syntax of our own ciphertext).
TEXT_MARK = "﷐"


class CommsConfigError(CryptoError):
    """The switch has an unknown value, or is not off without the configuration it needs."""


# The sealed candidate index's cut-off column (the "watermark": rows written after the index was
# built are rechecked past it): the write stamp ``written_xid`` (a row trigger on every insert
# and update, whatever the writer; the cut-off is the build's snapshot, ``value`` its xmin - 1
# for plx_aead's ``column > value``). Decided 12-01 (closed by the data-protection train):
# the train ships the column on the six comms tables and the guarded views expose it where the
# table has it (``business_comms.view_ddl``); the search process follows past the cut-off
# (``operating/sealed_search/delta.py``). None would refuse ``on`` and every unheld biz column.
from operating.pg.write_stamp import WRITE_STAMP as _STAMP   # noqa: E402 (one definition)
WATERMARK: Optional[str] = _STAMP
WATERMARK_DECISION = "devloop/DECISIONS/open-comms-enc-1201-watermark.md"


def mode(environ: Optional[Mapping[str, str]] = None) -> str:
    """``off``, ``read`` or ``on``; raises for anything else, and for ``on`` while the
    watermark decision is open (``WATERMARK``), outside a rehearsal on a copy."""
    env = environ if environ is not None else os.environ
    value = env.get(SWITCH, "").strip().lower()
    if value in _OFF:
        return "off"
    if value in _READ:
        return "read"
    if value in _ON:
        if WATERMARK is None and env.get(REHEARSAL_ENV) != "1":
            raise CommsConfigError(f"{SWITCH}={value!r} refused: the candidate watermark is "
                                   f"undecided ({WATERMARK_DECISION}); use read or off")
        return "on"
    raise CommsConfigError(f"{SWITCH}={value!r}: expected off, read or on")


def reading(environ: Optional[Mapping[str, str]] = None) -> bool:
    return mode(environ) != "off"


# ------------------------------------------------------------------------------ the columns

@dataclass(frozen=True)
class Column:
    """One comms-content column. ``shape``: ``text`` (a text column; sealed as TEXT_MARK +
    base64 envelope) or ``body`` (a bytea zlib body; sealed as the envelope of the zlib bytes).
    ``row_key``, ``source`` and ``period``: SQL over the row alias ``{t}`` (the AAD's row key,
    the audience the scope is of, the month). ``writer``: who seals it."""
    table: str
    column: str
    shape: str
    row_key: str
    source: str
    period: str
    writer: str

    @property
    def name(self) -> str:
        return f"{self.table}.{self.column}"


def month_sql(ts: str) -> str:
    """SQL: the 'YYYY-MM' (UTC) of timestamp expression ``ts``; the current month when NULL
    (an item without a date: the month it was written)."""
    return (f"coalesce(to_char(({ts}) AT TIME ZONE 'UTC', 'YYYY-MM'), "
            "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM'))")


def current_month() -> str:
    """'YYYY-MM' (UTC) now: the period of a value whose item has no date of its own on the
    row being written (a document text chunk: the month it entered the store)."""
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")


def _biz(view: str, column: str, when: str) -> Column:
    return Column(f"biz.{view}", column, "text", "{t}.handle", "{t}.audience_keys[1]",
                  month_sql("{t}." + when), "operating.pg.business_comms")


# THE list of comms-content columns (one definition). Identities (senders, addresses,
# attendees) are the vault's (operating.crypto.identity); the derived word indexes
# (``words``, ontology.chunk_words, biz.comm_text, search.chunks) move to the search service
# (inventory section 1, a separate piece) and are not listed here.
COLUMNS: tuple[Column, ...] = (
    # sealed in Python by the delta apply (its rows come from a layer file): scope of the
    # object's audience key, period ``current_month``
    Column("ontology.text_chunks", "body", "body", "{t}.chunk_id::text", "", "",
           "operating.pg.ontology_delta"),
    _biz("emails", "subject", "received_at"),
    _biz("emails", "said", "received_at"),
    _biz("teams_messages", "subject", "created_at"),
    _biz("teams_messages", "said", "created_at"),
    _biz("teams_messages", "chat_topic", "created_at"),
    _biz("attachments", "name", "seen_at"),
    _biz("sharepoint_files", "name", "modified_at"),
    _biz("sharepoint_files", "path", "modified_at"),
    _biz("meetings", "subject", "start_at"),
)
BY_NAME = {c.name: c for c in COLUMNS}

# Readers that still read a column above as stored (no ``opened``): while a column has one,
# ``on`` does not seal it (it is written plain), so no reader ever sees ciphertext. Census
# 11-30 (docs/data-protection.md 13.4); ``CensusTest`` in operating/tests/test_comms_crypto.py
# fails a new document-text reader that neither opens the body nor is listed here.
_BIZ_DIRECT = (   # read biz.<comms table> text in their own SQL without ``relation``
    "operating.pg.message_parties",
    "operating.assist_workflows",        # added on main 12-01 (T3 work): reads mail text directly
    "operating.purchasing_events",       # reads biz.emails.subject directly
    "operating.record_evidence",         # reads biz.sharepoint_files.name directly
    "operator_api.file_finder",          # reads biz.attachments/sharepoint_files/emails text directly
)
PENDING: Mapping[str, tuple[str, ...]] = {
    "ontology.text_chunks.body": (
        "operating.pg.message_parties",    # One select item
        "operating.pg.ontology_load",      # a full load's word index (full loads retired 11-06)
        "operating.ontology_tools_reader", # feeds the served store's code digest: its two select
                                           # items move with the next digest-moving landing
        "operating.step_spark_runner",     # copies a step's formula chunks to a Spark (step
                                           # code: converted with the next step landing)
    ),
    **{c.name: _BIZ_DIRECT for c in COLUMNS if c.table.startswith("biz.")},
}
# Rehearsal on a copy (never production): seal columns whose census is not empty yet, to
# measure the converted readers (tools/comms_crypto_compare.py). Refused unless set to "1".
REHEARSAL_ENV = "PLX_COMMS_CRYPTO_REHEARSAL"


def column(table: str, name: str) -> Column:
    try:
        return BY_NAME[f"{table}.{name}"]
    except KeyError:
        raise CommsConfigError(f"{table}.{name} is not a comms-content column") from None


# Columns whose every reader is converted but whose sealed reads were measured slower than
# today's plaintext on the same copy (business rule 11-30: no read may get slower, not by any
# percentage): never opened in SQL, never sealed, whatever the switch says, until a measured
# path at or below today's timings exists (docs/data-protection.md 13.7, 13.9).
_SPEED = ("Ask plx.sql ILIKE scans open every scanned value (0.42 us each: +38% serially on "
          "the copy) and sealed rows are wider (+11% table, +13% on width-bound scans)")
HELD: Mapping[str, str] = {c.name: _SPEED for c in COLUMNS if c.table.startswith("biz.")}


def ready(col: Column, environ: Optional[Mapping[str, str]] = None) -> bool:
    """A column takes part (opened by readers when the switch is not off, sealed when on):
    every reader converted (``PENDING``) and not held (``HELD``); a rehearsal on a copy
    (``REHEARSAL_ENV``) takes every column, to measure it."""
    env = environ if environ is not None else os.environ
    if env.get(REHEARSAL_ENV) == "1":
        return True
    if WATERMARK is None and col.table.startswith("biz.") and col.name not in HELD:
        raise CommsConfigError(f"{col.name} is not held but the candidate watermark is "
                               f"undecided ({WATERMARK_DECISION}): a text condition could miss "
                               "a row written after the index was built")
    return not PENDING.get(col.name) and col.name not in HELD


def sealing(table: str, name: str, environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether a writer seals ``table.name`` now: the switch on and the column ``ready``."""
    return mode(environ) == "on" and ready(column(table, name), environ)


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def opened(expr: str, table: str, name: str, row_key: str,
           environ: Optional[Mapping[str, str]] = None) -> str:
    """SQL reading ``expr`` (the stored value of ``table.name`` on a row whose AAD row key
    is ``row_key``) as plaintext: ``expr`` itself while the switch is off."""
    col = column(table, name)
    if not reading(environ) or not ready(col, environ):
        return expr   # off, or a column that takes no part: exactly today's SQL
    fn = "plx_open_body" if col.shape == "body" else "plx_open_text"
    return f"{fn}({expr}, {_lit(col.table)}, {_lit(col.column)}, {row_key})"


def opened_body(expr: str, chunk_id: str, environ: Optional[Mapping[str, str]] = None) -> str:
    """``opened`` for ``ontology.text_chunks.body`` (its row key: the chunk id)."""
    return opened(expr, "ontology.text_chunks", "body", f"CAST({chunk_id} AS text)", environ)


def opened_col(expr: str, table: str, name: str, row_key: str, alias: str,
               environ: Optional[Mapping[str, str]] = None) -> str:
    """``opened`` as a select-list item keeping the column's name (``AS alias`` only when
    it is opened: off, the item is ``expr`` exactly)."""
    got = opened(expr, table, name, row_key, environ)
    return expr if got == expr else f"{got} AS {alias}"


def body_col(expr: str, chunk_id: str, alias: str = "body",
             environ: Optional[Mapping[str, str]] = None) -> str:
    """``opened_col`` of ``ontology.text_chunks.body``."""
    got = opened_body(expr, chunk_id, environ)
    return expr if got == expr else f"{got} AS {alias}"


def relation(view: str, named: bool = False, schema: str = "biz",
             environ: Optional[Mapping[str, str]] = None) -> str:
    """A FROM item reading ``biz.<view>`` with its comms columns opened, for a reader's own
    SQL: ``biz.<view>`` itself while the switch is off; else a subquery over it, every column
    by its name (comms ones through ``opened``), which the planner folds into the statement,
    so indexes on the other columns still apply and a value is opened only where it is used.
    ``named``: the site had no alias, so the subquery is named as the table; ``schema``: the
    built tables' schema (a scratch build's). A module-level statement is made at import
    (the switch is set before a process starts)."""
    table = f"biz.{view}"    # the AAD's table: the logical name, whatever schema holds it
    if not reading(environ) or not any(ready(c, environ) for c in COLUMNS if c.table == table):
        return f"{schema}.{view}"
    from operating.pg import business_comms as bc
    names = [n for n, _ in bc.columns(bc.bv.VIEWS[view])]
    cols = ", ".join(opened(f'o."{n}"', table, n, "o.handle", environ) + f' AS "{n}"'
                     if f"{table}.{n}" in BY_NAME else f'o."{n}"' for n in names)
    return f"(SELECT {cols} FROM {schema}.{view} o)" + (f" {view}" if named else "")


def sealed(expr: str, table: str, name: str, row: str = "",
           environ: Optional[Mapping[str, str]] = None) -> str:
    """SQL writing ``expr`` into ``table.name`` of the row whose columns ``row`` qualifies
    (``row.handle`` ...): sealed when ``sealing``, else ``expr`` itself."""
    col = column(table, name)
    if not sealing(table, name, environ):
        return expr
    t = row or col.table
    fn = "plx_seal" if col.shape == "body" else "plx_seal_text"
    return (f"{fn}({expr}, {_lit(col.table)}, {_lit(col.column)}, {col.row_key.format(t=t)}, "
            f"crypto.comms_scope({col.source.format(t=t)}), {col.period.format(t=t)})")


def scope_keys_sql(table: str, name: str, row: str, relation: str) -> str:
    """SQL: the distinct (source, period) pairs of the rows of ``relation`` (alias ``row``)
    a sealed write of ``table.name`` needs keys for (``CommsKeys.prepare``)."""
    col = column(table, name)
    return (f"SELECT DISTINCT {col.source.format(t=row)}, {col.period.format(t=row)} "
            f"FROM {relation} {row}")


def keys_needed(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether any session of this process needs a comms key: the switch not off and some
    column taking part (``ready``). While every column is held or pending nothing is opened or
    sealed, so no key is loaded anywhere and reads keep their standby (``standby_route``).
    The app's own sealed values (``app_seal``: Assist readings, matters, acts) ride on these
    keys: they need them whenever that switch reads."""
    if not reading(environ):
        return False
    if any(ready(c, environ) for c in COLUMNS):
        return True
    from operating.crypto import app_seal
    return app_seal.reading(environ)


def key_role(environ: Optional[Mapping[str, str]] = None) -> str:
    """This process's key role (``KEYS_ENV``): ``reader`` (the default, the API: its sessions
    hold only the reader packs the permission door loads, never the database-open key) or
    ``writer`` (builds, delta, capture writers, the operator door: the database-open key).
    Anything else raises (fail closed)."""
    value = (environ if environ is not None else os.environ).get(KEYS_ENV, "").strip().lower()
    if value in ("", "reader"):
        return "reader"
    if value == "writer":
        return "writer"
    raise CommsConfigError(f"{KEYS_ENV}={value!r}: expected reader or writer")


def _load(conn: Any, fn: str, *args: Any) -> None:
    """Send a key to ``fn`` (``plx_crypto_set_session`` / ``plx_crypto_set_keys``) only after
    the server says it may hold one (``plx_crypto_may_load``: never a hot standby, only the
    host whose own configuration names it the primary, never where a bind parameter could be
    logged), and only as a bind parameter of a server-side-binding cursor (never statement
    text, whatever cursor factory the connection was made with)."""
    import psycopg
    with psycopg.Cursor(conn) as cur:
        (why,) = cur.execute("SELECT plx_crypto_may_load()").fetchone()
        if why is not None:
            raise CommsConfigError(f"comms keys refused on this server: {why}")
        cur.execute(f"SELECT {fn}(" + ", ".join(["%b" if isinstance(a, bytes) else "%s"
                                                 for a in args]) + ")", args)


def attach(conn: Any, environ: Optional[Mapping[str, str]] = None) -> bool:
    """Load the comms database-open key into ``conn``'s session (``plx_aead``): a writer's
    session (``key_role`` writer; a reader process raises: its sessions hold reader packs
    only, ``attach_door``). On an idle connection it is committed at once, so the session keeps
    it through every later transaction and ``RESET ALL``; inside the caller's transaction (a
    build) it commits with it. False (nothing imported, nothing run) while no key is needed
    (``keys_needed``). Raises when needed without the extension, the keys, or a server that
    may hold them (the connection is then not used: fail closed)."""
    if not keys_needed(environ):
        return False
    if key_role(environ) != "writer":
        raise CommsConfigError(
            f"the database-open key is loaded only by writer processes ({KEYS_ENV}=writer); "
            "this process reads through reader packs (comms.attach_door)")
    from operating.crypto import comms_keys
    pack = comms_keys.runtime().session_pack()
    idle = conn.info.transaction_status == 0   # psycopg TransactionStatus.IDLE
    _load(conn, "plx_crypto_set_session", pack)
    _READER_ON.pop(conn, None)
    if idle and not conn.autocommit:
        conn.commit()
    return True


# (the reader tag, when loaded) of the key pack each connection holds (a connection that is
# gone drops out)
_READER_ON: "weakref.WeakKeyDictionary[Any, tuple[str, float]]" = weakref.WeakKeyDictionary()
READER_SETTING = "plx_aead.reader"   # the door transaction's reader (transaction-local)
PACK_SECONDS = 150.0   # a connection's pack is reloaded after this long (new keys reach it)


def reader_tag(reader: str) -> str:
    """The opaque tag (32 hex) a reader's pack is loaded under and its transactions name."""
    import hashlib
    return hashlib.sha256(reader.encode("utf-8")).hexdigest()[:32]


def attach_reader(conn: Any, reader: str, pack: Callable[[], bytes],
                  environ: Optional[Mapping[str, str]] = None,
                  clock: Optional[Callable[[], float]] = None) -> Optional[str]:
    """Load ``reader``'s key pack (``pack()``: ``CommsKeys.reader_pack`` of the scopes the
    reader may read) into ``conn``'s session, unless this connection already holds it (loaded
    less than ``PACK_SECONDS`` ago): a pooled connection keeps one reader's keys until another
    reader takes it. The database-open key is dropped from the session (``plx_aead``), and the
    pack opens values only in a transaction that sets ``READER_SETTING`` to the returned tag
    (``reader_settings``): another borrower of the same connection opens nothing. A value of
    another scope raises (never opens). None while no key is needed (``keys_needed``)."""
    if not keys_needed(environ):
        return None
    tag = reader_tag(reader)
    held = _READER_ON.get(conn)
    now = (clock or time.monotonic)()
    if held is not None and held[0] == tag and now - held[1] < PACK_SECONDS:
        return tag
    idle = conn.info.transaction_status == 0
    _READER_ON.pop(conn, None)
    data = pack()
    if data:
        _load(conn, "plx_crypto_set_keys", data, tag)
    else:   # a reader with no scope: nothing held (no other reader's keys either)
        with __import__("psycopg").Cursor(conn) as cur:
            cur.execute("SELECT plx_crypto_clear()")
    if idle and not conn.autocommit:
        conn.commit()
    if idle:   # inside a caller's transaction it could still roll back: loaded again next time
        _READER_ON[conn] = (tag, now)
    return tag


def reader_settings(tag: Optional[str]) -> dict[str, str]:
    """The transaction-local settings that open ``tag``'s pack (none when no key is held)."""
    return {READER_SETTING: tag} if tag else {}


def attach_door(conn: Any, audience_keys: Iterable[str],
                environ: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """The permission door's key step (``operating.ontology_tools_sql.scoped_read``, before its
    transaction): load into ``conn`` the data keys of the scopes whose audience is among
    ``audience_keys`` (the reader's keys as the door decided them; the comms views admit a row
    only when its audience key is one of them), and return the settings the door's transaction
    sets (``reader_settings``). {} while no key is needed: today's statements, nothing run."""
    if not keys_needed(environ):
        return {}
    sources = tuple(sorted({k for k in audience_keys if isinstance(k, str) and k}))
    reader = "\n".join(sources)

    def pack() -> bytes:
        from operating.crypto import comms_keys
        return comms_keys.runtime().pack_for_sources(sources)

    return reader_settings(attach_reader(conn, reader, pack, environ))
