"""Sealed values in the app's own tables and state files (Assist's AI readings, the write
journal, purchase-order close reasons, kept drafts): what the AI or a person wrote about a
message, stored only as ciphertext, every reader seeing exactly what it sees today. Coverage:
``operating/crypto/coverage.json`` (the manifest says which columns are sealed; ``COLUMNS`` are
the ones built here, a test holds the two equal).

Switch ``PLX_APP_CRYPTO`` (read on every call; default off):

* unset, ``off`` or ``0``: every helper returns what it was given: the same SQL string, the
  same row objects; no key, no extension call, no network. Byte for byte today.
* ``read``: readers open what they read (``opened_sql`` in their SQL, through the ``plx_aead``
  extension in the session; ``open_values`` in Python for the state files); writers write plain.
  A value that is not sealed reads as stored, so rows written before stay readable.
* ``on``: ``read``, and writers seal the columns of ``COLUMNS`` whose readers all open
  (``ready``): a column with a module still in ``PENDING`` is written plain.
* anything else: ``AppCryptoConfigError`` (fail closed).
The app columns ride on the comms machinery: its keys (``comms_keys``), its
extension (``plx_aead``) and the keys it loads into each pooled session (``comms.attach``). So
``read``/``on`` here needs ``PLX_COMMS_CRYPTO`` not off, else ``AppCryptoConfigError``.

Envelope: the library's standard (``envelope``): AES-256-GCM, associated data = header + table,
column, row key and the key's scope, so a value moved to another row, column or table does not
open. Stored form: the comms sealed text (U+FDD0 + base64 envelope); a jsonb column holds it as a
JSON string (the payload is the value's JSON text). Each column names its row key twice, as SQL
over the row (``row_key_sql``, what the readers' SQL passes to ``plx_open_text``) and as the
writer computes it; a test holds the two equal on real rows.

Keys: comms data keys per (scope, month). A reading's scope is its message's audience (the
message's ``audience_keys[1]`` through ``crypto.comms_scopes``: one key per mailbox or chat
per month, the same scope a reader's key pack holds for the message itself); a message kept in
several mailboxes gives its reading the scope of its copy set (``copy_source``; a reader of any
copy holds it: ``reader_scopes``); a reading whose message is not in the business tables any
more gets the scope of ``UNSCOPED`` (said, counted). A matter is its owner's scope, a precedent
and an act the person's (``Column.source_sql``); the other tables and the state files have one
scope each (``SOURCES``).

Where values are sealed and opened: a Python writer seals rows (``seal_rows``); a set-based SQL
writer seals in its own statement (``sealed_sql``, keys made first with ``prepare``), so a value
copied from one table into another (a reading's summary into a matter's title) is opened and
sealed again bound to its new row, never copied as ciphertext. Readers open in their statements:
a column (``opened_sql``) or a whole table (``relation``: a subquery the planner folds, opening
only what the statement uses); comparisons run on opened values. Old rows: copy-and-swap
(``operating/crypto/app_backfill.py``, ``tools/app_seal_backfill.py``).
"""
from __future__ import annotations

import binascii
import hashlib
from dataclasses import dataclass
import datetime as dt
import json
import logging
import os
import re
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from operating.crypto.coverage import SEALED_TEXT_MARK as TEXT_MARK
from operating.crypto.errors import CryptoError

LOG = logging.getLogger("operating.crypto.app_seal")

SWITCH = "PLX_APP_CRYPTO"
_OFF, _READ, _ON = ("", "off", "0"), ("read",), ("on", "1")


class AppCryptoConfigError(CryptoError):
    """The switch has an unknown value, or is not off while the comms switch is."""


class SealedUnreadable(CryptoError):
    """A sealed value that does not open (malformed, tampered, moved to another row, its key
    missing or destroyed). Raised to the reader: never shown as empty or as ciphertext."""


def mode(environ: Optional[Mapping[str, str]] = None) -> str:
    """``off``, ``read`` or ``on``; raises for anything else, and for read/on while the comms
    switch (whose keys and session loading this uses) is off."""
    env = environ if environ is not None else os.environ
    value = env.get(SWITCH, "").strip().lower()
    if value in _OFF:
        return "off"
    if value in _READ:
        got = "read"
    elif value in _ON:
        got = "on"
    else:
        raise AppCryptoConfigError(f"{SWITCH}={value!r}: expected off, read or on")
    from operating.crypto import comms
    if not comms.reading(env):
        raise AppCryptoConfigError(f"{SWITCH}={got} needs {comms.SWITCH} read or on (its keys "
                                   "and its session loading open these columns)")
    return got


def reading(environ: Optional[Mapping[str, str]] = None) -> bool:
    return mode(environ) != "off"


# ------------------------------------------------------------------------------ the columns

@dataclass(frozen=True)
class Column:
    """One sealed column. ``shape``: ``text``, ``json`` (a jsonb value sealed whole),
    ``json_keys`` (a jsonb object whose string values under ``keys`` are sealed one by one, the
    rest of the object, its join keys, staying plain) or ``json_items`` (a jsonb array of
    objects: the string values under ``keys`` of each item sealed, bound to the item's position;
    the items' codes stay plain, so a statement opens only the texts it reads). ``row_key_sql``: the AAD's row key as SQL
    over the row alias ``{t}``; ``row_key``: the same from a row dict (the writer's). ``when``:
    the row field whose time gives the key's month (None: now). ``source_sql`` / ``source``:
    the row's key scope source (``crypto.comms_scopes``) as SQL over ``{t}`` and from a row
    dict, for tables whose scope is a row's (a matter's owner); None: ``SOURCES`` (one scope for
    the table) or, for readings, the message's audience given by the writer."""
    table: str
    column: str
    shape: str
    writer: str
    row_key_sql: str
    row_key: Callable[[Mapping[str, Any]], str]
    when: Optional[str] = None
    source_sql: Optional[str] = None
    source: Optional[Callable[[Mapping[str, Any]], str]] = None
    keys: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return f"{self.table}.{self.column}"

    def aad_column(self, key: Optional[str] = None, item: Optional[int] = None) -> str:
        """The column name bound into a value's AAD: ``sources.promise`` for a json_keys
        value, ``findings.2.summary`` for the third item's summary of a json_items column (a
        value moved to another key or item does not open)."""
        if item is not None:
            return f"{self.column}.{item}.{key}"
        return f"{self.column}.{key}" if key else self.column

    def item_aad_sql(self, key: str, ordinality: str) -> str:
        """SQL: ``aad_column`` of item ``key`` from a 1-based ordinality expression."""
        return f"{_lit(self.column + '.')} || (({ordinality}) - 1) || {_lit('.' + key)}"


def _rk(*fields: str) -> tuple[str, Callable[[Mapping[str, Any]], str]]:
    sql = " || '|' || ".join(f"{{t}}.{f}" for f in fields)
    return sql, (lambda r: "|".join(str(r[f]) for f in fields))


_READ_RK = _rk("source", "message_key")
_MATTER_RK = _rk("matter_id")
_PRECEDENT_RK = _rk("action_key")
_ACTION_RK = _rk("action_key")
_CLOSE_RK = _rk("handle", "action", "by_person")
_DRAFT_RK = _rk("owner", "object_id")
_CARD_RK = _rk("reader", "card_id")

# a matter is its owner's: one scope per owner (a role pool's matters, the pool's)
_MATTER_SCOPE = ("'app:assist.matters:' || {t}.owner_person",
                 lambda r: "app:assist.matters:" + str(r["owner_person"]))

# a precedent is the person's own act: one scope per person
_PRECEDENT_SCOPE = ("'app:assist.precedents:' || {t}.person",
                    lambda r: "app:assist.precedents:" + str(r["person"]))

# an act's fields are the acting person's: one scope per person
_ACTION_SCOPE = ("'app:assist.actions:' || {t}.person",
                 lambda r: "app:assist.actions:" + str(r["person"]))

# the company picture's own words (``operating.company_picture``): a topic's title and state,
# a link's relation and reason, a decision's reason. They are written from claims of many
# sources, so they are sealed under one full-reader label (``SOURCES``); the guarded views show
# a topic's words only to a reader who may read every claim they were written from, and while
# sealed only to a full reader (``picture_views``)
_TOPIC_RK = _rk("topic_id")
_LINK_RK = _rk("link_id")
_OP_RK = _rk("op_id")
PICTURE_SCOPE = "app:picture"

STATE_REPLY_DRAFTS = "state:reply-drafts"
STATE_EMAIL_DRAFTS = "state:email-drafts"

# THE list of columns this module seals (each a ``seal`` entry of coverage.json; a column is
# ``built`` there exactly when it is ``ready`` here: operating/tests/test_app_seal.py).
COLUMNS: tuple[Column, ...] = (
    *(Column("assist.readings", c, "text", "operating.assist_readings", *_READ_RK, "said_at")
      for c in ("act", "quote", "summary", "promise", "topic", "waiting_on")),
    # each finding's words (its summary and who said it) sealed; its kind and topic are codes
    # (assist_readings.KINDS / TOPICS) Ask counts and filters by without opening anything
    Column("assist.readings", "findings", "json_items", "operating.assist_readings", *_READ_RK,
           "said_at", keys=("summary", "who")),
    # a matter's own texts: sealed in the statement that writes them (``sealed_sql``), under
    # the owner's scope, bound to the matter id; the readings' summary and act copied into a
    # conversation matter are opened and sealed again there (never copied as ciphertext)
    *(Column("assist.matters", c, "text", "operating.assist_matters", *_MATTER_RK, None,
             *_MATTER_SCOPE) for c in ("title", "detail", "verify_note")),
    Column("assist.matters", "plan", "json", "operating.assist_plan", *_MATTER_RK, None,
           *_MATTER_SCOPE),
    # sources is the matter's join keys (reading keys, record handles, task and approval ids:
    # read by key in SQL everywhere); its one text, a commitment's words, is sealed in place
    Column("assist.matters", "sources", "json_keys", "operating.assist_waits", *_MATTER_RK,
           None, *_MATTER_SCOPE, keys=("promise",)),
    # a past act's situation (what was asked, what is embedded) and the person's own words
    *(Column("assist.precedents", c, "text", "operating.assist_precedents", *_PRECEDENT_RK,
             None, *_PRECEDENT_SCOPE) for c in ("situation", "act_text")),
    Column("assist.precedents", "act_fields", "json", "operating.assist_precedents",
           *_PRECEDENT_RK, None, *_PRECEDENT_SCOPE),
    # what a system write keyed (the review names it: today the record handles only, the
    # column's contract is field -> value), sealed whole under the acting person's scope
    Column("assist.actions", "fields", "json", "operating.assist_actions", *_ACTION_RK, None,
           *_ACTION_SCOPE),
    Column("assist.po_closures", "reason", "text", "operator_api.po_closing", *_CLOSE_RK),
    *(Column("picture.topics", c, "text", "operating.company_picture", *_TOPIC_RK)
      for c in ("title", "state")),
    *(Column("picture.links", c, "text", "operating.company_picture", *_LINK_RK)
      for c in ("relation", "reason")),
    Column("picture.ops", "reason", "text", "operating.company_picture", *_OP_RK),
    # the app's state files (coverage.json "files", form rows): the value inside the store is
    # sealed, the store's own keys (owner, card id, reader) stay plain for the reader's door
    *(Column(STATE_REPLY_DRAFTS, c, "text", "operating.reply_drafts", *_DRAFT_RK)
      for c in ("body", "ask", "options", "why")),
    Column(STATE_EMAIL_DRAFTS, "entry", "json", "operator_api.brief_email", *_CARD_RK),
)
BY_NAME = {c.name: c for c in COLUMNS}

# the scope source (crypto.comms_scopes) of the tables whose rows are not one message's
SOURCES: Mapping[str, str] = {
    "assist.po_closures": "app:assist.po_closures",
    "picture.topics": PICTURE_SCOPE,
    "picture.links": PICTURE_SCOPE,
    "picture.ops": PICTURE_SCOPE,
    STATE_REPLY_DRAFTS: "app:reply-drafts",
    STATE_EMAIL_DRAFTS: "app:email-drafts",
}
UNSCOPED = "app:assist.readings:no-message"   # a reading whose message is gone

# A reading of a message kept in several mailboxes (one copy, one handle per mailbox) is one
# row: it is sealed under the scope of its copy set (open decision assist-seal2-1201-copies),
# a source named by the sorted audiences of its copies, whose members are recorded in
# ``crypto.comms_scope_members``; a reader's key pack takes every copy set one of its audiences
# is a member of (``reader_scopes``; the table: ``comms_setup.DDL``), so a reader holding any copy's key opens the reading
# and a reader holding none does not. A reading of one copy keeps that copy's own scope.
COPY_SET_PREFIX = "app:copies:"


def copy_source(audiences: Iterable[Optional[str]]) -> Optional[str]:
    """The scope source of a value read from the copies whose audiences are ``audiences``:
    None when none is known (``UNSCOPED``), the audience itself for one, else the copy set's
    source (``COPY_SET_PREFIX`` + SHA-256 of the sorted audiences: no address or name in it)."""
    got = sorted({a for a in audiences if a})
    if not got:
        return None
    if len(got) == 1:
        return got[0]
    return COPY_SET_PREFIX + hashlib.sha256("\n".join(got).encode("utf-8")).hexdigest()[:32]


def copy_source_sql(audiences: str) -> str:
    """SQL: ``copy_source`` of the text[] expression ``audiences`` (the same value: a test
    holds the two equal), NULL when it holds none."""
    a = (f"(SELECT array_agg(DISTINCT x COLLATE \"C\" ORDER BY x COLLATE \"C\") FROM unnest({audiences}) x "
         "WHERE x <> '')")   # bytewise: the order Python sorts code points in
    return (f"(CASE coalesce(cardinality({a}), 0) WHEN 0 THEN NULL WHEN 1 THEN ({a})[1] ELSE "
            f"{_lit(COPY_SET_PREFIX)} || left(encode(sha256(convert_to(array_to_string({a}, "
            "E'\\n'), 'UTF8')), 'hex'), 32) END)")


def record_members(store: Any, sets: Mapping[str, Sequence[str]]) -> None:
    """Record each copy set's member audiences (idempotent): what ``reader_scopes`` reads."""
    pairs = sorted({(src, m) for src, ms in sets.items() if src.startswith(COPY_SET_PREFIX)
                    for m in ms if m})
    if pairs:
        store._run("INSERT INTO crypto.comms_scope_members (source, member) SELECT s, m FROM "
                   "unnest(%s::text[], %s::text[]) u(s, m) ON CONFLICT DO NOTHING",
                   ([s for s, _ in pairs], [m for _, m in pairs]))


def reader_scopes(store: Any, audiences: Sequence[str], persons: Sequence[str] = ()
                  ) -> list[str]:
    """The scope ids (``crypto.comms_scopes``) of the app's sealed values a reader may open:
    the scopes of the reader's own audiences, of every copy set one of them is a member of, and
    of the matters of ``persons`` (the reader and the role pools it reads). For
    ``CommsKeys.reader_pack``. Nothing for a reader with no audience and no person."""
    sources = [*audiences, *(_MATTER_SCOPE[1]({"owner_person": p}) for p in persons)]
    if not sources:
        return []
    rows = store._run(
        "SELECT s.scope FROM crypto.comms_scopes s WHERE s.source = ANY(%s::text[]) UNION "
        "SELECT s.scope FROM crypto.comms_scope_members m JOIN crypto.comms_scopes s ON "
        "s.source = m.source WHERE m.member = ANY(%s::text[]) ORDER BY 1",
        (list(sources), list(audiences)))
    return [r[0] for r in rows]


# Where a sealed value can be read besides its own table: views that pass it through
# (``matter_items`` shows the reading's quote and the matter's texts, ``card_readings`` the act
# fields, ``findings_feed`` the findings). A module whose SQL names one of these relations must
# open them (``opened_sql`` / ``relation``) or be listed in the census test with why it reads
# no sealed column.
READ_THROUGH: Mapping[str, tuple[str, ...]] = {
    "assist.readings": ("assist.readings", "assist.card_readings", "assist.reading_by_handle",
                        "assist.matter_items", "assist.findings_feed"),
    "assist.matters": ("assist.matters", "assist.matter_items"),
    "assist.precedents": ("assist.precedents",),
    "assist.actions": ("assist.actions",),
    "assist.po_closures": ("assist.po_closures",),
}
# state stores: their one reader each
STATE_READERS: Mapping[str, tuple[str, ...]] = {
    STATE_REPLY_DRAFTS: ("operating.reply_drafts",),
    STATE_EMAIL_DRAFTS: ("operator_api.brief_email",),
}

# Readers that still read a column above as stored: while a column has one, ``on`` does not
# seal it (it is written plain), so no reader ever sees ciphertext. Empty: every reader opens.
PENDING: Mapping[str, tuple[str, ...]] = {}

# The columns of each table ``relation`` reads, in the table's order (a test holds them equal
# to the migrated table): the subquery names every column, the sealed ones opened.
RELATION_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "assist.matters": (
        "matter_id", "owner_person", "kind", "subject_key", "sources", "basis_at", "opened_at",
        "title", "detail", "next_act", "due_at", "counterpart", "counterpart_party",
        "audiences", "markings", "state", "done_reason", "done_at", "verified_at",
        "verify_note", "plan", "plan_status", "plan_reason", "plan_ver", "plan_at", "ready_at",
        "legacy_item_id", "touched_at", "plan_seen_at"),
    "assist.actions": (
        "action_key", "person", "at", "system", "kind", "target_type", "target_handle", "source",
        "message_key", "thread_key", "recipients", "has_attachment", "counterpart",
        "counterpart_party", "fields", "attributed_by", "not_human", "loaded_at"),
    "assist.precedents": (
        "action_key", "person", "role", "at", "trigger_kind", "trigger_source",
        "trigger_message_key", "trigger_at", "thread_key", "channel", "counterpart",
        "counterpart_party", "act", "act_to", "latency_s", "situation", "situation_sha",
        "act_text", "act_fields", "new_facts", "built_at"),
}


def column(table: str, name: str) -> Column:
    try:
        return BY_NAME[f"{table}.{name}"]
    except KeyError:
        raise AppCryptoConfigError(f"{table}.{name} is not an app-sealed column") from None


def ready(col: Column) -> bool:
    return not PENDING.get(col.name)


def sealing(table: str, name: str, environ: Optional[Mapping[str, str]] = None) -> bool:
    """True when a writer must seal ``table.name`` now."""
    col = column(table, name)
    return mode(environ) == "on" and ready(col)


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


# ------------------------------------------------------------------------------ SQL side

def _open_expr(col: Column, expr: str, rk: str, cname: Optional[str] = None) -> str:
    """SQL: stored ``expr`` of ``col`` opened with row key SQL ``rk`` (no switch test)."""
    if col.shape == "json":
        return (f"(plx_open_text(({expr}) #>> '{{}}', {_lit(col.table)}, "
                f"{cname or _lit(col.column)}, {rk}))::jsonb")
    if col.shape == "json_keys":
        out = f"({expr})"
        for k in col.keys:
            got = (f"to_jsonb(plx_open_text({out} ->> {_lit(k)}, {_lit(col.table)}, "
                   f"{_lit(col.aad_column(k))}, {rk}))")
            out = (f"(CASE WHEN jsonb_typeof({out} -> {_lit(k)}) = 'string' THEN "
                   f"jsonb_set({out}, {_lit('{' + k + '}')}, {got}) ELSE {out} END)")
        return out
    if col.shape == "json_items":
        item = "q_.e"
        for k in col.keys:
            got = item_opened_sql(col, item, "q_.n", rk, k)
            item = (f"(CASE WHEN jsonb_typeof({item} -> {_lit(k)}) = 'string' THEN "
                    f"jsonb_set({item}, {_lit('{' + k + '}')}, to_jsonb({got})) ELSE {item} END)")
        return (f"(CASE WHEN jsonb_typeof({expr}) = 'array' THEN coalesce((SELECT jsonb_agg({item} "
                f"ORDER BY q_.n) FROM jsonb_array_elements({expr}) WITH ORDINALITY q_(e, n)), "
                f"'[]'::jsonb) ELSE ({expr}) END)")
    return f"plx_open_text({expr}, {_lit(col.table)}, {cname or _lit(col.column)}, {rk})"


def item_opened_sql(col: Column, item: str, ordinality: str, rk: str, key: str) -> str:
    """SQL: the text under ``key`` of one item of a json_items column, opened (no switch test):
    ``item`` the element (jsonb), ``ordinality`` its 1-based position, ``rk`` the row key."""
    return (f"plx_open_text({item} ->> {_lit(key)}, {_lit(col.table)}, "
            f"{col.item_aad_sql(key, ordinality)}, {rk})")


def item_sql(table: str, name: str, key: str, item: str, ordinality: str, row: str,
             environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """SQL reading the text under ``key`` of one item of a json_items column, opened when the
    switch reads sealed values (the row key from the row alias ``row``); None while off (the
    caller keeps exactly its own ``item->>'key'``)."""
    col = column(table, name)
    if not reading(environ) or not ready(col) or key not in col.keys:
        return None
    return item_opened_sql(col, item, ordinality, col.row_key_sql.format(t=row), key)


def opened_sql(expr: str, table: str, name: str, row: str, *, alias: Optional[str] = None,
               column_sql: Optional[str] = None, row_key_sql: Optional[str] = None,
               environ: Optional[Mapping[str, str]] = None) -> str:
    """SQL reading ``expr`` (a stored value of ``table.name``) as plaintext inside the
    database (``plx_open_text`` with the session's keys), the row key from the row alias
    ``row`` (``Column.row_key_sql``). Off, or a column not ready: ``expr`` itself (with
    ``alias``: exactly ``expr``, no AS). ``column_sql``: the column name as SQL when one
    expression reads several columns (a CASE over them); ``row_key_sql``: the row key as SQL
    when the relation read is a view that names the row otherwise (``matter_items``)."""
    col = column(table, name)
    if not reading(environ) or not ready(col):
        return expr
    rk = row_key_sql or col.row_key_sql.format(t=row)
    got = _open_expr(col, expr, rk, column_sql)
    return f"{got} AS {alias}" if alias else got


def relation(table: str, *, named: bool = False,
             environ: Optional[Mapping[str, str]] = None) -> str:
    """A FROM item reading ``table`` with its sealed columns opened: ``table`` itself while
    off; else a subquery naming every column (``RELATION_COLUMNS``), the sealed ones through
    ``opened_sql``, which the planner folds into the statement (indexes on the other columns
    still apply; a value is opened only where the statement uses it). ``named``: the site has
    no alias of its own, so the subquery is named as the table."""
    cols = RELATION_COLUMNS.get(table)
    if cols is None:
        raise AppCryptoConfigError(f"{table}: no relation columns")
    if not reading(environ) or not any(ready(c) for c in COLUMNS if c.table == table):
        return table
    items = ", ".join(opened_sql(f"o.{c}", table, c, "o", alias=c, environ=environ)
                      if f"{table}.{c}" in BY_NAME else f"o.{c}" for c in cols)
    return f"(SELECT {items} FROM {table} o)" + (f" {table.split('.', 1)[1]}" if named else "")


_MONTH_SQL = "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM')"


def _over(template: str, row: Any) -> str:
    """SQL ``template`` over ``{t}.<field>`` for the row ``row``: an alias (``m``) or a map
    of field name -> SQL (an INSERT's values, ``{"matter_id": "x.id", ...}``)."""
    if isinstance(row, str):
        return template.format(t=row)

    def one(m: "re.Match[str]") -> str:
        if m.group(1) not in row:
            raise AppCryptoConfigError(f"no SQL for the row's {m.group(1)}")
        return f"({row[m.group(1)]})"
    return re.sub(r"\{t\}\.([a-z_]+)", one, template)


def source_sql(table: str, row: Any) -> str:
    """SQL: the key scope source of ``table``'s row ``row`` (alias or field map; ``_over``):
    the column's per-row source, or the table's one ``SOURCES`` scope."""
    if table in SOURCES:
        return _lit(SOURCES[table])
    col = next((c for c in COLUMNS if c.table == table and c.source_sql), None)
    if col is None:
        raise AppCryptoConfigError(f"{table}: the writer names the scope source")
    return _over(col.source_sql, row)


def sealed_sql(expr: str, table: str, name: str, row: Any,
               environ: Optional[Mapping[str, str]] = None, *, if_plain: bool = False,
               source: Optional[str] = None) -> str:
    """SQL writing plaintext ``expr`` into ``table.name`` of the row ``row`` (its alias, or a
    map of field -> SQL when the row is being made: ``_over``): sealed in the statement
    (``plx_seal_text`` with the session's keys) when the writer must seal (``sealing``), bound
    to the row's key (``Column.row_key_sql``) under its scope (``source_sql``) and the current
    month; else ``expr`` itself. Empty values (NULL, '', and for json NULL, {}, []) stay as
    they are. The statement's keys must exist first (``prepare`` / ``prepare_sql``)."""
    col = column(table, name)
    if not sealing(table, name, environ):
        return expr
    rk = _over(col.row_key_sql, row)
    scope = f"crypto.comms_scope({source or source_sql(table, row)})"
    mark = "U&'\\FDD0'"

    def seal(text: str, cname: str) -> str:
        return (f"plx_seal_text({text}, {_lit(col.table)}, {_lit(cname)}, {rk}, {scope}, "
                f"{_MONTH_SQL})")
    if col.shape == "text":
        skip = f" OR left({expr}, 1) = {mark}" if if_plain else ""
        return (f"(CASE WHEN ({expr}) IS NULL OR ({expr}) = ''{skip} THEN ({expr}) "
                f"ELSE {seal(f'({expr})', col.column)} END)")
    if col.shape == "json":
        j = f"({expr})::jsonb"
        skip = (f" OR (jsonb_typeof({j}) = 'string' AND left({j} #>> '{{}}', 1) = {mark})"
                if if_plain else "")
        return (f"(CASE WHEN {j} IS NULL OR {j} IN ('{{}}'::jsonb, '[]'::jsonb, 'null'::jsonb, "
                f"'\"\"'::jsonb){skip} THEN {j} ELSE to_jsonb({seal(f'{j}::text', col.column)}) END)")
    if col.shape == "json_items":
        item = "q_.e"
        for k in col.keys:
            v = f"({item} ->> {_lit(k)})"
            skip = f" AND left({v}, 1) <> {mark}" if if_plain else ""
            sealed = (f"plx_seal_text({v}, {_lit(col.table)}, {col.item_aad_sql(k, 'q_.n')}, {rk}, "
                      f"{scope}, {_MONTH_SQL})")
            item = (f"(CASE WHEN jsonb_typeof({item} -> {_lit(k)}) = 'string' AND {v} <> ''{skip} "
                    f"THEN jsonb_set({item}, {_lit('{' + k + '}')}, to_jsonb({sealed})) "
                    f"ELSE {item} END)")
        j = f"({expr})::jsonb"
        return (f"(CASE WHEN jsonb_typeof({j}) = 'array' AND {j} <> '[]'::jsonb THEN (SELECT "
                f"jsonb_agg({item} ORDER BY q_.n) FROM jsonb_array_elements({j}) WITH ORDINALITY "
                f"q_(e, n)) ELSE {j} END)")
    out = f"({expr})::jsonb"
    for k in col.keys:
        v = f"({out} ->> {_lit(k)})"
        skip = f" AND left({v}, 1) <> {mark}" if if_plain else ""
        out = (f"(CASE WHEN jsonb_typeof({out} -> {_lit(k)}) = 'string' AND {v} <> ''{skip} THEN "
               f"jsonb_set({out}, {_lit('{' + k + '}')}, "
               f"to_jsonb({seal(v, col.aad_column(k))})) ELSE {out} END)")
    return out


def prepare(table: str, sources: Iterable[str], environ: Optional[Mapping[str, str]] = None
            ) -> int:
    """Before a statement that seals ``table`` in SQL (``sealed_sql``): an active key, opened
    in the database, for each scope source of ``sources`` this month. Nothing while no column
    of ``table`` is sealing. Returns the number of sources prepared."""
    if mode(environ) != "on" or not any(ready(c) for c in COLUMNS if c.table == table):
        return 0
    got = sorted({s for s in sources if s})
    if table in SOURCES:
        got = [SOURCES[table]]
    if got:
        keys().prepare([(s, _month(None)) for s in got])
    return len(got)


def prepare_sql(pg: Any, table: str, sql: str, params: Any = None,
                environ: Optional[Mapping[str, str]] = None) -> int:
    """``prepare`` with the scope sources one SQL statement returns (first column), run only
    while ``table`` is sealing."""
    if mode(environ) != "on" or not any(ready(c) for c in COLUMNS if c.table == table):
        return 0
    return prepare(table, [r[0] for r in pg.execute(sql, params).fetchall()], environ)


# ------------------------------------------------------------------------------ keys

def keys():
    """The process's comms keys (``comms_keys.runtime``: KMS over ``crypto.data_keys``)."""
    from operating.crypto import comms_keys
    return comms_keys.runtime()


def _month(when: Any) -> str:
    if isinstance(when, str) and when:
        when = dt.datetime.fromisoformat(when.replace("Z", "+00:00"))
    if isinstance(when, dt.datetime):
        if when.tzinfo is not None:
            when = when.astimezone(dt.timezone.utc)
        return when.strftime("%Y-%m")
    if isinstance(when, dt.date):
        return when.strftime("%Y-%m")
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")


def _jsonb_order(value: Any) -> Any:
    """``value`` with every object's keys in jsonb's storage order (shorter keys first, then by
    bytes), so a value opened in Python is the object a plain jsonb column returns."""
    if isinstance(value, dict):
        ks = sorted(value, key=lambda k: (len(str(k).encode("utf-8")), str(k).encode("utf-8")))
        return {str(k): _jsonb_order(value[k]) for k in ks}
    if isinstance(value, (list, tuple)):
        return [_jsonb_order(v) for v in value]
    return value


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


# ------------------------------------------------------------------------------ writers

def _source_of(table: str, cols: Sequence[Column], row: Mapping[str, Any], given: Any) -> str:
    if table in SOURCES:
        return SOURCES[table]
    if cols[0].source is not None:
        return cols[0].source(row)
    if isinstance(given, (list, tuple)):     # the audiences of a message's copies
        given = copy_source(given)
    return given if given else UNSCOPED


def seal_rows(table: str, rows: Sequence[Mapping[str, Any]],
              sources: Optional[Sequence[Any]] = None) -> list[Mapping[str, Any]]:
    """``rows`` as stored in ``table`` now: each sealing column of each row sealed under the
    row's key (``Column.row_key``), the scope of its source (``sources[i]``: an audience key,
    or the list of the audiences of a message's copies (``copy_source``); None: ``UNSCOPED``
    for readings; tables of one scope: ``SOURCES``; tables whose scope is a row's: the column's
    ``source``) and the month of its ``when``. Off / read / nothing sealing: ``rows`` itself,
    every row the same object. Empty values (None, '', [], {}) stay as they are (SQL tests them
    for emptiness); a value already sealed (a copy) is refused: it would be bound to another
    row."""
    if mode() != "on":
        return list(rows) if not isinstance(rows, list) else rows
    cols = [c for c in COLUMNS if c.table == table and ready(c)]
    if not cols or not rows:
        return list(rows)
    from operating.crypto import comms_keys
    k = keys()
    given = sources if sources is not None else [None] * len(rows)
    srcs = [_source_of(table, cols, r, g) for r, g in zip(rows, given)]
    sets = {copy_source(g): list(g) for g in given if isinstance(g, (list, tuple))
            and (copy_source(g) or "").startswith(COPY_SET_PREFIX)}
    record_members(k.store, sets)
    periods = [_month(r.get(cols[0].when)) if cols[0].when else _month(None) for r in rows]
    scope_of = k.prepare(list(zip(srcs, periods)))
    unscoped = sum(1 for s in srcs if s == UNSCOPED)
    if unscoped:
        LOG.warning("app_seal: %d %s row(s) without their message sealed under %s", unscoped,
                    table, UNSCOPED)

    def seal(c: Column, r: Mapping[str, Any], src: str, period: str, text: str,
             key: Optional[str] = None, item: Optional[int] = None) -> str:
        aad = c if not key else Column(c.table, c.aad_column(key, item), "text", c.writer,
                                       c.row_key_sql, c.row_key)
        try:
            return comms_keys.seal_text(k, aad, c.row_key(r), scope_of[src], period, text)
        except CryptoError as error:
            raise AppCryptoConfigError(f"{c.name}: {error}") from error

    out = []
    for r, src, period in zip(rows, srcs, periods):
        new = dict(r)
        for c in cols:
            v = r.get(c.column)
            if c.column not in r or _empty(v):
                continue
            if c.shape in ("json", "json_keys", "json_items"):
                obj = json.loads(v) if isinstance(v, (str, bytes)) else v
                if _empty(obj):
                    continue
                if isinstance(obj, str) and obj.startswith(TEXT_MARK):
                    raise AppCryptoConfigError(f"{c.name}: value is sealed already")
                if c.shape == "json_items":
                    if not isinstance(obj, list):
                        raise AppCryptoConfigError(f"{c.name} is a JSON array")
                    items = []
                    for i, it in enumerate(obj):
                        it = dict(it) if isinstance(it, Mapping) else it
                        for key in c.keys if isinstance(it, dict) else ():
                            x = it.get(key)
                            if isinstance(x, str) and x:
                                if x.startswith(TEXT_MARK):
                                    raise AppCryptoConfigError(f"{c.name}.{key}: sealed already")
                                it[key] = seal(c, r, src, period, x, key, i)
                        items.append(it)
                    new[c.column] = items
                    continue
                if c.shape == "json_keys":
                    if not isinstance(obj, Mapping):
                        raise AppCryptoConfigError(f"{c.name} is a JSON object")
                    obj = dict(obj)
                    for key in c.keys:
                        x = obj.get(key)
                        if isinstance(x, str) and x:
                            if x.startswith(TEXT_MARK):
                                raise AppCryptoConfigError(f"{c.name}.{key}: sealed already")
                            obj[key] = seal(c, r, src, period, x, key)
                    new[c.column] = obj
                    continue
                text = json.dumps(_jsonb_order(obj), ensure_ascii=False, separators=(", ", ": "),
                                  default=str)
            else:
                if not isinstance(v, str):
                    raise AppCryptoConfigError(f"{c.name} is text; got {type(v).__name__}")
                text = v
            new[c.column] = seal(c, r, src, period, text)
        out.append(new)
    return out


def seal_row(table: str, row: Mapping[str, Any], source: Optional[str] = None
             ) -> Mapping[str, Any]:
    """``seal_rows`` of one row (``row`` itself when nothing is sealing)."""
    if mode() != "on":
        return row
    return seal_rows(table, [row], [source])[0]


def json_param(value: Any) -> str:
    """The JSON text to bind for a jsonb column (a sealed value binds as a JSON string)."""
    return json.dumps(value)


# ------------------------------------------------------------------------------ Python readers

def open_values(table: str, name: str, items: Iterable[tuple[str, Any]]) -> list[Any]:
    """The plaintext of each (row key, stored value) of ``table.name``: a value not sealed as
    stored (a json column's sealed value back to its object; a json_keys object with its sealed
    keys opened). Off: the values as given. One key read per distinct key
    (``CommsKeys.read_key`` caches). A sealed value that does not open raises
    ``SealedUnreadable`` (fail closed, logged)."""
    col = column(table, name)
    pairs = list(items)
    if not reading():
        return [v for _k, v in pairs]
    from operating.crypto import comms_keys
    k = keys()

    def one(c: Column, row_key: str, v: str) -> str:
        try:
            return comms_keys.open_value(k, c, row_key, v)
        except (CryptoError, binascii.Error, ValueError, UnicodeDecodeError) as error:
            LOG.error("app_seal: a sealed %s value did not open: %s", c.name,
                      type(error).__name__)
            raise SealedUnreadable(f"{c.name}: a sealed value did not open: "
                                   f"{type(error).__name__}") from error
    out = []
    for row_key, v in pairs:
        if col.shape == "json_items" and isinstance(v, list):
            got_items = []
            for i, it in enumerate(v):
                it = dict(it) if isinstance(it, Mapping) else it
                for key in col.keys if isinstance(it, dict) else ():
                    if is_sealed(it.get(key)):
                        aad = Column(col.table, col.aad_column(key, i), "text", col.writer,
                                     col.row_key_sql, col.row_key)
                        it[key] = one(aad, row_key, it[key])
                got_items.append(it)
            out.append(got_items)
            continue
        if col.shape == "json_keys" and isinstance(v, Mapping):
            got = dict(v)
            for key in col.keys:
                x = got.get(key)
                if is_sealed(x):
                    aad = Column(col.table, col.aad_column(key), "text", col.writer,
                                 col.row_key_sql, col.row_key)
                    got[key] = one(aad, row_key, x)
            out.append(got)
            continue
        if not is_sealed(v):
            out.append(v)
            continue
        text = one(col, row_key, v)
        out.append(json.loads(text) if col.shape == "json" else text)
    return out


def open_one(table: str, name: str, row_key: str, value: Any) -> Any:
    return open_values(table, name, [(row_key, value)])[0]


def is_sealed(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(TEXT_MARK)


__all__ = ["AppCryptoConfigError", "COLUMNS", "Column", "PENDING", "READ_THROUGH",
           "RELATION_COLUMNS", "SealedUnreadable", "TEXT_MARK", "column", "copy_source",
           "json_param", "is_sealed", "mode", "open_one", "open_values", "opened_sql", "prepare",
           "prepare_sql", "copy_source_sql", "item_sql", "reader_scopes", "ready", "reading", "record_members", "relation",
           "seal_row", "seal_rows", "sealed_sql", "sealing", "source_sql"]
