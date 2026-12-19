"""Row-level security on the tables that hold mail, chats, files, their text and restricted
records (data-protection plan, part E): Postgres itself keeps a reader's transaction to the
reader's own rows, so an application bug inside that transaction cannot return another
person's. OFF unless ``python3 -m operating.pg.rls enable`` ran; nothing here is a migration.

Why an ops module and no migration: migrations apply on every deploy, and the business and
comms tables are re-created by their builds (a swap renames a new table in; a policy belongs
to the table it was made on). So the policies are kept by code, in one place: ``apply`` makes
them (no effect while RLS is off on the table), ``enable`` turns RLS on table by table and sets
the database switch, ``disable`` undoes that, ``drop`` removes everything, and ``follow``
(called by ``sql_views.make`` after each build swap) puts a swapped-in table back under its
policy while the switch is on. ``status`` reports drift.

Roles (cluster-wide, NOLOGIN):

* ``READER_ROLE`` (``plx_rls_reader``): never BYPASSRLS. The API sets it, with the reader's
  settings, as the role of a reader's own transaction (``ontology_tools_sql.scoped_read``,
  the comms search and open, which read the base comms tables and the text index directly).
  Its grants are a copy of ``plx_api``'s SELECT grants (``_mirror``) except on a covered
  table, which it is granted only once that table's RLS is on (``_enable_table``): a table
  swapped in without its policy is unreadable to the role (an error), never open.
* ``FULL_ROLE`` (``plx_rls_full``): a policy ``USING (true)`` on every covered table. Its
  members keep full access with RLS on: the API and evaluation roles outside a reader's
  transaction (every worker, Assist, Autopilot, Insights precompute), the loader, the owner
  role and replication (``FULL_MEMBERS``). Superusers (postgres: the coding agents
  and ops) and the tables' owners bypass RLS anyway. Revoking the full access of every
  member is one statement: ``REVOKE plx_rls_full FROM plx_api, plx_eval, plx_loader,
  plx_owner, plx_standby``. A constant-true policy adds no condition to a statement, so
  the members' plans (index use included) are what they are without RLS.

The reader's key is the settings its transaction already carries, set LOCAL per transaction
(``set_config(..., true)``): ``plx.reader_audience`` / ``plx.reader_marks`` (the reader's
audience keys and marking sets, the comms views' own, ``sql_views.SETTINGS``), the door's
held classes (``plx.held`` ...: ``door.held_class_sql``) and, for ``search.*``, the held
marking tokens ``HELD_SETTING``. An unset setting admits nothing (fail closed). Each
policy is the condition the guarded view of the same rows already applies (one definition,
imported, never copied), so a reader's role admits at least every row its view does.

The guarded views (``biz_sql``, ``biz_page``, ``biz_person``) are owned by the build's role
(a superuser), so RLS on their tables does not apply to a statement reading through them:
they already are the database-level door for plx.sql and pages (security_barrier, the same
settings, fail closed on an unset one). RLS covers what reads the tables themselves.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
from collections import OrderedDict
from typing import Any, Callable, Iterable, Sequence

READER_ROLE = "plx_rls_reader"
FULL_ROLE = "plx_rls_full"
# roles that may SET ROLE to the reader role (the API's, the evaluation copy's)
READER_MEMBERS = ("plx_api", "plx_eval")
# roles that keep full access with RLS on (revocable in one statement, see the docstring).
# ``plx_ask_full`` (``sql_views.FULL_ROLE``): THE owner's Ask statements naming a business
# schema run SET ROLE to it (a full reader by this policy, never by a superuser login or
# BYPASSRLS); without the full policy RLS would show it no row of a covered table (12-10).
# ``plx_svc_reader`` / ``plx_jobs_writer``: the background services' own logins,
# which read and write the covered tables for every reader.
FULL_MEMBERS = ("plx_api", "plx_eval", "plx_loader", "plx_owner", "plx_standby",
                "plx_ask_full", "plx_svc_reader", "plx_jobs_writer")
# the role whose SELECT grants the reader role copies
MIRROR_OF = "plx_api"
# the database switch: ``ALTER DATABASE <db> SET plx.rls = 'on'`` (unset: off)
SWITCH = "plx.rls"
# the class-guarded tables' own switch (``enable(only=CLASSES)``): a build's swap puts a
# swapped-in class table back under RLS while it is on (``follow``), whatever ``SWITCH`` says
CLASSES_SWITCH = "plx.rls_classes"
# an emergency stop for one process: "off" never sets the reader role, whatever the switch
OFF_ENV = "PLX_PG_RLS"
READER_POLICY, FULL_POLICY = "plx_rls_reader", "plx_rls_full"
TAG = "plx-rls:"
# the held marking tokens of a reader (``search.chunks``' rule, ``retrievers.PERM``)
HELD_SETTING = "plx.reader_held"
AUDIENCE, MARKS = "plx.reader_audience", "plx.reader_marks"
# the communications tables (``business_comms.SPECS``) and their text sidecar
COMMS = ("emails", "attachments", "teams_messages", "sharepoint_files", "meetings",
         "meeting_transcripts")
COMM_TEXT = "comm_text"
TEXT_FIELDS, TEXT_CHUNKS, CHUNK_WORDS = ("ontology.text_fields", "ontology.text_chunks",
                                         "ontology.chunk_words")
SEARCH = ("search.chunks", "search.entities")
# The tables RLS is turned on for (``enable``, ``follow``). The text index and the word indexes
# (``ontology.text_fields`` / ``text_chunks`` / ``chunk_words``, ``biz.comm_text``) keep their
# policies (``apply``) but stay OFF: their rule joins each row to its message or object, and
# the mail search reads them in bulk (one word's chunk ids, 190k rows), so it cost time on the
# owner's and staff's searches (Spark copy 11-30; owner bar: no slowdown). On again only with an
# indexed audience column of their own (a data change of 27M-row tables: a comms train).
# The comms tables are enforced: their rule (``comms_rule``) is one operator on the row's own
# ``unit`` whose planner estimate is a constant 0.995 (``UNIT_OP``), never the reader's
# share of the table, and that no index serves, so a reader's statement keeps the plan the
# API's role gets (11-30: as ``unit = ANY(int4[])`` the estimates dropped and a staff mail
# search read all 9M text fields, over 4 min against seconds). What the search reads of the
# whole table (its date floors, whether a handle is a message at all) it reads from the dates
# views (``dates_views``), never under the reader's policy.
NOT_ENFORCED = (TEXT_FIELDS, TEXT_CHUNKS, CHUNK_WORDS)
NOT_ENFORCED_BIZ = (COMM_TEXT,)
# Once the data-protection train gave them their own ``unit`` column (``text_units``), these
# tables' rule is the comms tables' one operator on the row (``comms_rule``: no join, no
# estimate change), and they are enforced like the comms tables, but only where the column is
# there: a database without it keeps them out (``enforced(table, read)``). Empty while the
# owner's no-slowdown measurement of the unit rule on these tables is not in
# (docs/data-protection-train.md, rehearsal): a table moves here with that evidence.
UNIT_ENFORCED: tuple[str, ...] = ()


def enforced(table: str, read: Any = None) -> bool:
    """Whether ``enable`` turns RLS on for ``table``. A text table only with its unit column
    there (``read`` given) and listed in ``UNIT_ENFORCED``."""
    if table not in NOT_ENFORCED and table.split(".", 1)[1] not in NOT_ENFORCED_BIZ:
        return True
    unit_name = table if table in NOT_ENFORCED else COMM_TEXT
    return (read is not None and unit_name in UNIT_ENFORCED and _exists(read, table)
            and _has(read, table, "unit"))


def comms_enforced(schema: str | None = None) -> bool:
    """Whether the comms tables are under RLS when it is on (then a reader's transaction
    carries its held units, ``held_units``, and the search floors read ``dates_views``)."""
    return enforced(f"{schema or 'biz'}.emails")
LOCK_TIMEOUT_MS = 2000
# The comms search's date floors (``comms_search._floor``) are dates of the whole table, never
# a reader's rows: read under the reader's policy they became the reader's own (a staff
# search's floor moved from the 4,000th newest mail to their own 4,000th, and every later step
# read 4,000 rows instead of 77: 0.5 s -> 1.1 s, Spark copy 11-30). With the switch on they read
# these views of the date and handle only (no subject, text or address), owned by the
# superuser who runs ``apply``, so the policy does not apply to them; the API's, the
# evaluation and the reader roles may read them. A build's swap keeps them
# (``swap_dependents``). Off: the floor reads the table as before.
DATES_SCHEMA = "plx_rls"
# Functions a reader's filter calls that must run before a policy's condition for an index to
# serve the filter. Under RLS a filter whose function is not LEAKPROOF runs only after the
# policy, over every row it admits: the reader's ``tsv @@ query`` on biz.comm_text read all
# 367,650 rows (46.7 s; with this marking 0.2 s, the same 7,013 rows; Spark copy 11-30). The
# ``plx_ops`` operator copy of migration 0051 cannot serve here (a GIN family holds one
# ``@@`` (tsvector, tsquery)), so ``enable`` marks the builtin itself. Why it may be marked:
# it returns a boolean of its two arguments and raises no error that depends on a row's
# value (a stored tsvector is valid; the query is the reader's own). ``drop`` unmarks it.
LEAKPROOF = ("pg_catalog.ts_match_vq(tsvector, tsquery)",)


class RlsError(RuntimeError):
    """A step that could not be done as asked (named), with what was done before it."""


# --------------------------------------------------------------------------- predicates


def _listed(setting: str) -> str:
    """The JSON array in ``setting`` as rows; unset or '' reads as no row (fail closed)."""
    return (f"SELECT json_array_elements_text(NULLIF(current_setting('{setting}', true), '')"
            "::json)")


# The comms units the reader holds, as one int4multirange per transaction (``held_units``):
# the units whose audience key and record marks the reader's settings hold, the same rule as
# the first condition of the guarded views (``business_comms._where``), decided once per
# (reader, newest unit) instead of at every reference (the views' form, rebuilt from the
# reader's 10k JSON keys per reference, cost the owner's mail search 0.6 s -> 3.7-5.7 s on one
# statement as a policy). A reader holding every unit never switches (``held_units``), so the
# set is a staff reader's own units (Spark copy 11-30).
UNITS_SETTING = "plx.reader_units"
# ``unit <@ held`` for a comms row (``comms_rule``): the guarded communications views' own
# operator (``comms_unit_op.UNIT_OP``, one definition): the builtin element-in-multirange test
# under an operator the planner can neither size nor serve by an index. Its estimate is
# ``neqsel``'s constant for an operator with no negator (1 - 0.005): every comms scan keeps the
# row estimate the API's role gets within half a percent, whatever the reader holds, and the
# plan stays the API's (11-30: as ``unit = ANY(int4[])`` the planner sized the reader's share,
# the estimates for the mail table dropped and a staff search read all 9M text fields; builtin
# ``<@`` sizes it at 0.5%). No negator: nothing may rewrite a NOT of it. It lives outside
# ``DATES_SCHEMA``, which ``drop`` removes: the views read it whether RLS is on or not.
from operating.pg.comms_unit_op import GUARD_SCHEMA as OPS_SCHEMA, UNIT_OP  # noqa: E402


def units_held_sql(schema: str) -> str:
    """(int4multirange text of the held units, whether every unit is held, newest unit) for
    the reader's audience and marks bound as %(aud)s / %(marks)s (JSON arrays)."""
    return ("SELECT coalesce(range_agg(int4range(u.unit, u.unit, '[]')) FILTER (WHERE "
            "u.held), '{}'::int4multirange)::text, coalesce(bool_and(u.held), true), "
            "max(u.unit) FROM (SELECT unit, (audience_key IN (SELECT "
            "json_array_elements_text(%(aud)s::json)) AND marks <@ ARRAY(SELECT "
            f"json_array_elements_text(%(marks)s::json))) AS held FROM {schema}.comms_units) u")


def comms_rule(schema: str, name: str) -> str:
    """A communications table's row rule: its unit among the reader's held units (unset or
    '': none, fail closed; the operator is STRICT)."""
    return (f"({name}.unit {UNIT_OP} (SELECT NULLIF(current_setting('{UNITS_SETTING}', "
            "true), '')::int4multirange))")


def _put_ops(write: Any) -> None:
    """The dates views' schema and ``UNIT_OP`` (superuser: the ``plx_no_code`` trigger refuses
    anyone else)."""
    from operating.pg import comms_unit_op
    write.execute(f"CREATE SCHEMA IF NOT EXISTS {DATES_SCHEMA}")
    write.execute(f"REVOKE ALL ON SCHEMA {DATES_SCHEMA} FROM PUBLIC")
    comms_unit_op.ensure_unit_op(write)
    ensure_array_op(write)


_UNITS: "OrderedDict[tuple[str, str, str, int | None], tuple[str, bool]]" = OrderedDict()
_UNITS_KEPT = 64


def held_units(pg: Any, schema: str, audience: str, marks: str,
               newest: int | None) -> str | None:
    """The reader's held comms units as an int4[] text, or None when it holds every
    unit (RLS then narrows nothing for it: the transaction keeps the API's role). Kept per
    (reader's keys, marks, the newest unit id read in the caller's snapshot): units are only
    ever added, so a new one is a new key and is decided before any row of it is read."""
    key = (schema, hashlib.sha256(audience.encode()).hexdigest(),
           hashlib.sha256(marks.encode()).hexdigest(), newest)
    with _ACTIVE_LOCK:
        hit = _UNITS.get(key)
    if hit is None:
        units, every, top = pg.execute(units_held_sql(schema),
                                        {"aud": audience, "marks": marks}).fetchone()
        if top != newest:
            raise RlsError("the comms units moved inside one snapshot")
        hit = (units, bool(every))
        with _ACTIVE_LOCK:
            _UNITS[key] = hit
            while len(_UNITS) > _UNITS_KEPT:
                _UNITS.popitem(last=False)
    return None if hit[1] else hit[0]


def comm_text_rule(schema: str, present: Sequence[str]) -> str:
    """A text sidecar row is read where its message is: the reader's role reads the parent row
    under that table's own policy. Only the views the sidecar is built for (``comm_text.VIEWS``,
    the ones there now); any other view: nothing."""
    from operating.pg import comm_text
    present = [v for v in present if v in comm_text.VIEWS]
    arms = " ".join(f"WHEN '{v}' THEN EXISTS (SELECT 1 FROM {schema}.{v} p WHERE p.handle = "
                    f"{COMM_TEXT}.handle)" for v in present)
    return f"CASE {COMM_TEXT}.view {arms} ELSE false END" if arms else "false"


def class_rule(name: str) -> str:
    """A class-guarded business table's row rule: the door's (``door.held_class_sql``)."""
    from operating.pg import door
    return f"({door.held_class_sql(name)})"


def text_fields_rule() -> str:
    """A document text field: its object's audience key and the field's marking set held."""
    return (f"(text_fields.markings IN ({_listed(MARKS)}) AND EXISTS (SELECT 1 FROM "
            "ontology.objects o WHERE o.object_id = text_fields.object_id AND o.audience_key "
            f"IN ({_listed(AUDIENCE)})))")


def text_chunks_rule() -> str:
    return ("EXISTS (SELECT 1 FROM ontology.text_fields f WHERE f.field_id = "
            "text_chunks.field_id)")


def chunk_words_rule() -> str:
    return ("EXISTS (SELECT 1 FROM ontology.text_chunks c WHERE c.chunk_id = "
            "chunk_words.chunk_id)")


# ``a <@ b`` for text arrays under an operator of its own (``ARRAY_OP``): the builtin
# ``arraycontained`` with ``neqsel``'s constant estimate (0.995), as ``UNIT_OP`` is for the
# comms units. The search policy as ``audience_key IN (<the reader's keys>) AND markings <@
# ARRAY(<held>)`` made the planner size a reader's share of search.chunks at 48 rows of
# 19,159 (the InitPlans' arrays are unknown at plan time), so the BM25 lexeme read left the
# word index (tsv GIN bitmap, 1.8 s) for the audience-key index and a filter over every
# readable row (28.7 s; Spark copy 12-10, EXPLAIN ANALYZE off vs on). With this operator a
# reader's statement keeps the API's plan; the rows admitted are the same.
ARRAY_FN = f"{OPS_SCHEMA}.held_all(text[], text[])"
ARRAY_OP = f"OPERATOR({OPS_SCHEMA}.<@)"


def ensure_array_op(write: Any) -> None:
    """``ARRAY_OP`` and its function, made when missing (a superuser's statement)."""
    if write.execute("SELECT 1 FROM pg_catalog.pg_operator WHERE oprname = '<@' AND "
                     "oprnamespace = to_regnamespace(%s) AND oprleft = 'text[]'::regtype AND "
                     "oprright = 'text[]'::regtype", (OPS_SCHEMA,)).fetchone():
        return
    write.execute(f"CREATE SCHEMA IF NOT EXISTS {OPS_SCHEMA}")
    write.execute(f"CREATE OR REPLACE FUNCTION {ARRAY_FN} RETURNS boolean LANGUAGE internal "
                  "IMMUTABLE STRICT PARALLEL SAFE AS 'arraycontained'")
    write.execute(f"CREATE OPERATOR {OPS_SCHEMA}.<@ (LEFTARG = text[], RIGHTARG = text[], "
                  f"FUNCTION = {ARRAY_FN.split('(')[0]}, RESTRICT = neqsel)")


def search_rule(name: str) -> str:
    """``retrievers.PERM`` over the reader's settings: its audience keys and held markings
    (unset or '': no key, nothing admitted), each under ``ARRAY_OP``."""
    return (f"(ARRAY[{name}.audience_key] {ARRAY_OP} (SELECT ARRAY({_listed(AUDIENCE)})) "
            f"AND {name}.markings {ARRAY_OP} (SELECT ARRAY({_listed(HELD_SETTING)})))")


# --------------------------------------------------------------------------- catalog


def _exists(read: Any, name: str) -> bool:
    return read.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def _has(read: Any, name: str, column: str) -> bool:
    schema, table = name.split(".", 1)
    return bool(read.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
        "AND column_name = %s", (schema, table, column)).fetchone())


# The covered tables by kind (``enable(..., only=CLASSES)``): the class-guarded business
# tables alone can be put under RLS without the database switch, since no reader's
# transaction reads them as the reader role (plx.sql and pages read them through views the
# build's superuser owns, everyone else holds the full policy): RLS on them then refuses
# every login that holds neither policy (a second layer for a database login), and changes
# no row any served path reads. The comms tables, the text index and the search store need
# the switch (the reader role reads them itself) and their own speed evidence.
CLASSES = "classes"


def kind_of(table: str) -> str:
    """``comms``, ``text``, ``search`` or ``classes`` for a covered table."""
    if table in SEARCH:
        return "search"
    if table in NOT_ENFORCED:
        return "text"
    name = table.split(".", 1)[1]
    if name in COMMS or name == COMM_TEXT:
        return "comms"
    return CLASSES


def rule_for(read: Any, biz: str, name: str) -> str | None:
    """The row rule of the business-schema table ``biz.name`` there now, or None when it is
    not covered. A comms table without its ``unit`` column (an old build) gets ``false``:
    nothing until it is rebuilt."""
    from operating.pg import door
    table = f"{biz}.{name}"
    if not _exists(read, table):
        return None
    if name in COMMS:
        return comms_rule(biz, name) if _has(read, table, "unit") else "false"
    if name == COMM_TEXT:
        if _has(read, table, "unit"):   # the train's column (``text_units``): no join
            return comms_rule(biz, name)
        return comm_text_rule(biz, [v for v in COMMS if _exists(read, f"{biz}.{v}")])
    return class_rule(name) if door.is_class_guarded(read, biz, name) else None


def covered(read: Any, schema: str | None = None) -> dict[str, str]:
    """Every covered table there now -> its row rule (``rule_for``; the text index and the
    search store beside the business schema's)."""
    from operating.pg import business_views as bv
    biz = schema or bv.SCHEMA
    out: dict[str, str] = {}
    for (name,) in read.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relkind IN ('r', 'p') AND NOT c.relispartition "
            "ORDER BY 1", (biz,)).fetchall():
        rule = rule_for(read, biz, name)
        if rule is not None:
            out[f"{biz}.{name}"] = rule
    for table, rule in ((TEXT_FIELDS, text_fields_rule), (TEXT_CHUNKS, text_chunks_rule),
                        (CHUNK_WORDS, chunk_words_rule)):
        if _exists(read, table):
            # with the train's unit column (``text_units``) the row's own unit, as a comms row
            out[table] = (comms_rule("ontology", table.split(".", 1)[1])
                          if _has(read, table, "unit") else rule())
    for table in SEARCH:
        if _exists(read, table):
            out[table] = search_rule(table.split(".", 1)[1])
    return out


def dates_view(schema: str, view: str) -> str:
    return f"{DATES_SCHEMA}.{schema}_{view}_dates"


def dates_views(pg: Any, schema: str) -> dict[str, str]:
    """view -> its dates view, for the comms search's floors while this session's switch is
    on (``active``); {} when off (the floor reads the table, as before)."""
    from operating.pg import comms_search as cs
    return {v: dates_view(schema, v) for v in cs.VIEWS} if (
        comms_enforced(schema) and active(pg)) else {}


def words_rows_fn(schema: str) -> str:
    return f"{DATES_SCHEMA}.{schema}_words_rows"


def words_rows(pg: Any, schema: str) -> str | None:
    """The function giving the planner's estimate of a comms table's header word match
    (``comms_search.direct_reads``) while this session's switch is on: an estimate of the whole
    table, as the API's role gets it (the reader's policy scales every estimate of the table by
    ``UNIT_OP``'s constant, which would move a word across ``COMMON_MESSAGES``). None: off."""
    return words_rows_fn(schema) if comms_enforced(schema) and active(pg) else None


def _put_words_rows(write: Any, schema: str, views: Sequence[str], readers: Sequence[str]
                    ) -> None:
    """``words_rows_fn``: SECURITY DEFINER (made by the superuser running ``apply``, so the
    estimate is the table's, not a reader's), one fixed statement over a comms table of
    ``views`` (any other name raises), returning only the estimate. A reader learns nothing
    its own EXPLAIN under the policy does not tell: the planner's statistics are the table's
    either way."""
    fn = words_rows_fn(schema)
    allowed = ", ".join(f"'{v}'" for v in views) or "NULL"
    write.execute(
        f"CREATE OR REPLACE FUNCTION {fn}(view text, q tsquery) RETURNS bigint LANGUAGE "
        "plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $f$ DECLARE plan json; "
        f"BEGIN IF view IS NULL OR view NOT IN ({allowed}) THEN RAISE EXCEPTION "
        "'not a comms table: %', view; END IF; EXECUTE format('EXPLAIN (FORMAT JSON) SELECT 1 "
        f"FROM {schema}.%I b WHERE b.words @@ %L::tsquery', view, q::text) INTO plan; "
        "RETURN (plan->0->'Plan'->>'Plan Rows')::bigint; END $f$")
    write.execute(f"REVOKE ALL ON FUNCTION {fn}(text, tsquery) FROM PUBLIC")
    for r in readers:
        write.execute(f"GRANT EXECUTE ON FUNCTION {fn}(text, tsquery) TO {r}")


def _put_dates(write: Any, schema: str) -> list[str]:
    """The dates views of the comms tables there (``comms_search.VIEWS``' date columns)."""
    from operating.pg import comms_search as cs
    made = []
    write.execute(f"CREATE SCHEMA IF NOT EXISTS {DATES_SCHEMA}")
    write.execute(f"REVOKE ALL ON SCHEMA {DATES_SCHEMA} FROM PUBLIC")
    readers = [r for r in (*READER_MEMBERS, READER_ROLE) if _role_exists(write, r)]
    for r in readers:
        write.execute(f"GRANT USAGE ON SCHEMA {DATES_SCHEMA} TO {r}")
    for view, (_, when, _) in cs.VIEWS.items():
        if not _exists(write, f"{schema}.{view}"):
            continue
        name = dates_view(schema, view)
        write.execute(f'CREATE OR REPLACE VIEW {name} AS SELECT "{when}", handle FROM '
                      f"{schema}.{view}")
        write.execute(f"REVOKE ALL ON {name} FROM PUBLIC")
        for r in readers:
            write.execute(f"GRANT SELECT ON {name} TO {r}")
        made.append(name)
    _put_words_rows(write, schema, [v for v in cs.VIEWS if v not in cs.SEARCH_ONLY
                                    and _exists(write, f"{schema}.{v}")], readers)
    return made


def _tag(rule: str) -> str:
    return TAG + hashlib.sha256(rule.encode("utf-8")).hexdigest()[:24]


def _role_exists(read: Any, role: str) -> bool:
    return bool(read.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone())


def switch_on(read: Any, name: str = SWITCH) -> bool:
    """Whether the database switch ``name`` is set on (the database's own setting, not this
    session's: a session reads the switch it started with)."""
    row = read.execute(
        "SELECT 1 FROM pg_db_role_setting s JOIN pg_database d ON d.oid = s.setdatabase "
        "WHERE d.datname = current_database() AND s.setrole = 0 AND %s = ANY(s.setconfig)",
        (f"{name}=on",)).fetchone()
    return bool(row)


# --------------------------------------------------------------------------- the API's side

# (connection object id, its server process id) -> the session's switch; psycopg connections
# take no weak reference, and an id alone may be a closed connection's
_ACTIVE: "OrderedDict[tuple[int, int], bool]" = OrderedDict()
_ACTIVE_KEPT = 512
_ACTIVE_LOCK = threading.Lock()


def active(pg: Any) -> bool:
    """Whether a reader's transaction on ``pg`` runs as ``READER_ROLE``: this session started
    with the switch on and this process is not stopped (``OFF_ENV``). Read once per session,
    inside the caller's transaction (a session's switch cannot change)."""
    if os.environ.get(OFF_ENV, "").strip().lower() == "off":
        return False
    pid = getattr(getattr(pg, "info", None), "backend_pid", None)
    key = (id(pg), pid) if isinstance(pid, int) else None
    if key is not None:
        with _ACTIVE_LOCK:
            if key in _ACTIVE:
                return _ACTIVE[key]
    row = pg.execute("SELECT current_setting(%s, true)", (SWITCH,)).fetchone()
    on = bool(row) and row[0] == "on"
    if key is not None:
        with _ACTIVE_LOCK:
            _ACTIVE[key] = on
            while len(_ACTIVE) > _ACTIVE_KEPT:
                _ACTIVE.popitem(last=False)
    return on


# --------------------------------------------------------------------------- ops


def _q(name: str) -> str:
    """A schema-qualified name quoted part by part."""
    return ".".join('"' + p.replace('"', '""') + '"' for p in name.split(".", 1))


def _short(write: Any, step: Callable[[Any], Any], what: str) -> Any:
    from operating.pg import sql_views
    return sql_views.short(write, step, what, lock_timeout_ms=LOCK_TIMEOUT_MS)


def ensure_roles(write: Any, *, reader_members: Iterable[str] | None = None,
                 full_members: Iterable[str] | None = None) -> list[str]:
    """The two roles and their members (those that exist; default ``READER_MEMBERS`` and
    ``FULL_MEMBERS``); what was made or granted."""
    reader_members = READER_MEMBERS if reader_members is None else tuple(reader_members)
    full_members = FULL_MEMBERS if full_members is None else tuple(full_members)
    done = []
    for role in (READER_ROLE, FULL_ROLE):
        if not _role_exists(write, role):
            write.execute(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOINHERIT NOCREATEDB "
                          "NOCREATEROLE NOREPLICATION NOBYPASSRLS")
            done.append(f"role {role}")
    write.execute(f"ALTER ROLE {READER_ROLE} NOBYPASSRLS")
    # explicit options (PG 16+): the API's and owner roles are NOINHERIT, and a plain GRANT
    # would give them no privilege of the full role, so its policy would not apply and RLS
    # would show them no row at all (measured on the Spark copy 11-30)
    for role in reader_members:
        if _role_exists(write, role):
            write.execute(f"GRANT {READER_ROLE} TO {role} WITH INHERIT FALSE, SET TRUE")
            done.append(f"{role} may set {READER_ROLE}")
    for role in full_members:
        if _role_exists(write, role):
            write.execute(f"GRANT {FULL_ROLE} TO {role} WITH INHERIT TRUE, SET FALSE")
            done.append(f"{role} in {FULL_ROLE}")
    _refuse_reader_full(write)
    missing = full_lacking(write, full_members)
    if missing:
        raise RlsError(f"{', '.join(missing)} would not hold {FULL_ROLE}'s policy: refused")
    return done


def full_lacking(read: Any, members: Iterable[str] | None = None) -> list[str]:
    """The existing ``members`` (default ``FULL_MEMBERS``) a ``FULL_ROLE`` policy would not
    apply to (a policy applies to a role holding the privileges of the role it names:
    membership with INHERIT)."""
    members = FULL_MEMBERS if members is None else tuple(members)
    return [r for (r,) in read.execute(
        "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s) AND NOT (EXISTS (SELECT 1 FROM "
        "pg_roles f WHERE f.rolname = %s) AND pg_has_role(rolname, %s, 'USAGE')) ORDER BY 1",
        (list(members), FULL_ROLE, FULL_ROLE)).fetchall()]


def blind_readers(read: Any, tables: Iterable[str]) -> dict[str, list[str]]:
    """table -> the roles that may SELECT it (directly or through a role they inherit) but
    that no policy of it admits: not a superuser, BYPASSRLS, its owner, ``READER_ROLE`` or a
    holder of ``FULL_ROLE``'s policy. With RLS on, such a role would read NO row of the table
    and no error: a silent empty answer. ``enable`` refuses while any is listed (12-10: the
    owner's Ask role was one)."""
    out: dict[str, list[str]] = {}
    for t in tables:
        if not _exists(read, t):
            continue
        roles = [r for (r,) in read.execute(
            "SELECT r.rolname FROM pg_roles r, pg_class c WHERE c.oid = to_regclass(%s) AND "
            "r.rolname NOT LIKE 'pg\\_%%' AND NOT r.rolsuper AND NOT r.rolbypassrls AND "
            "r.oid <> c.relowner AND r.rolname <> %s AND has_table_privilege(r.oid, c.oid, "
            "'SELECT') AND NOT (EXISTS (SELECT 1 FROM pg_roles f WHERE f.rolname = %s) AND "
            "pg_has_role(r.oid, %s, 'USAGE')) ORDER BY 1",
            (t, READER_ROLE, FULL_ROLE, FULL_ROLE)).fetchall()]
        if roles:
            out[t] = roles
    return out


def _refuse_reader_full(read: Any) -> None:
    """The reader role must hold no full access, directly or through any role it is in."""
    row = read.execute(
        "SELECT pg_has_role(%s, %s, 'MEMBER'), rolbypassrls, rolsuper FROM pg_roles "
        "WHERE rolname = %s", (READER_ROLE, FULL_ROLE, READER_ROLE)).fetchone()
    if row is not None and any(row):
        raise RlsError(f"{READER_ROLE} holds full access (member of {FULL_ROLE}, BYPASSRLS "
                       "or superuser): refused")


def mirror_gaps(read: Any, skip: Iterable[str] = (),
                schemas: Sequence[str] | None = None) -> dict[str, list[str]]:
    """What ``MIRROR_OF`` may use that the reader role may not: relations (SELECT; ``skip``
    left out: the covered tables, granted only with their RLS on; ``schemas``: only theirs),
    schemas (USAGE), functions (EXECUTE)."""
    skip = set(skip)
    rels = [r for (r,) in read.execute(
        "SELECT n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n ON "
        "n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname "
        "NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%%' AND "
        "(%s::text[] IS NULL OR n.nspname = ANY(%s::text[])) AND "
        "has_table_privilege(%s, c.oid, 'SELECT') AND NOT has_table_privilege(%s, c.oid, "
        "'SELECT') ORDER BY 1", (None if schemas is None else list(schemas),
                                 None if schemas is None else list(schemas), MIRROR_OF,
                                 READER_ROLE)).fetchall() if r not in skip]
    schemas = [s for (s,) in read.execute(
        "SELECT nspname FROM pg_namespace WHERE nspname NOT IN ('pg_catalog', "
        "'information_schema') AND nspname NOT LIKE 'pg\\_%%' AND has_schema_privilege(%s, "
        "oid, 'USAGE') AND NOT has_schema_privilege(%s, oid, 'USAGE') ORDER BY 1",
        (MIRROR_OF, READER_ROLE)).fetchall()]
    funcs = [f for (f,) in read.execute(
        "SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n ON n.oid = "
        "p.pronamespace WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND "
        "n.nspname NOT LIKE 'pg\\_%%' AND has_function_privilege(%s, p.oid, 'EXECUTE') AND "
        "NOT has_function_privilege(%s, p.oid, 'EXECUTE') ORDER BY 1",
        (MIRROR_OF, READER_ROLE)).fetchall()]
    return {"relations": rels, "schemas": schemas, "functions": funcs}


def _mirror(write: Any, skip: Iterable[str], schemas: Sequence[str] | None = None) -> int:
    """The reader role granted what ``MIRROR_OF`` may read (``mirror_gaps``); how many."""
    if not _role_exists(write, MIRROR_OF):
        return 0
    gaps = mirror_gaps(write, skip, schemas)
    for s in gaps["schemas"]:
        write.execute(f'GRANT USAGE ON SCHEMA "{s}" TO {READER_ROLE}')
    for r in gaps["relations"]:
        write.execute(f"GRANT SELECT ON {_q(r)} TO {READER_ROLE}")
    for f in gaps["functions"]:
        write.execute(f"GRANT EXECUTE ON FUNCTION {f} TO {READER_ROLE}")
    db = write.execute("SELECT current_database()").fetchone()[0]
    write.execute(f'GRANT CONNECT, TEMPORARY ON DATABASE "{db}" TO {READER_ROLE}')
    return sum(len(v) for v in gaps.values())


def policy_ddl(table: str, rule: str) -> list[str]:
    """The two policies of ``table`` (each tagged with its rule's hash)."""
    t = _q(table)
    return [f"DROP POLICY IF EXISTS {READER_POLICY} ON {t}",
            f"CREATE POLICY {READER_POLICY} ON {t} AS PERMISSIVE FOR SELECT TO {READER_ROLE} "
            f"USING ({rule})",
            f"COMMENT ON POLICY {READER_POLICY} ON {t} IS '{_tag(rule)}'",
            f"DROP POLICY IF EXISTS {FULL_POLICY} ON {t}",
            f"CREATE POLICY {FULL_POLICY} ON {t} AS PERMISSIVE FOR ALL TO {FULL_ROLE} "
            "USING (true) WITH CHECK (true)",
            f"COMMENT ON POLICY {FULL_POLICY} ON {t} IS '{_tag('true')}'"]


def _policies_now(read: Any, table: str) -> dict[str, str | None]:
    """policy name -> its tag comment, of ``table``'s plx policies (none: no such table)."""
    if not _exists(read, table):
        return {}
    return {name: tag for name, tag in read.execute(
        "SELECT p.polname, obj_description(p.oid, 'pg_policy') FROM pg_policy p "
        "WHERE p.polrelid = to_regclass(%s) AND p.polname IN (%s, %s)",
        (table, READER_POLICY, FULL_POLICY)).fetchall()}


def _policies_current(read: Any, table: str, rule: str) -> bool:
    return _policies_now(read, table) == {READER_POLICY: _tag(rule), FULL_POLICY: _tag("true")}


def _put_policies(write: Any, table: str, rule: str, *, force: bool = False) -> bool:
    """``table``'s policies made (or re-made when their rule changed, or ``force``: a table its
    rule reads was swapped, and a policy holds the table it read when it was made); whether
    anything ran."""
    if not force and _policies_current(write, table, rule):
        return False
    for stmt in policy_ddl(table, rule):
        write.execute(stmt)
    return True


def _enable_table(write: Any, table: str) -> None:
    """RLS on (not FORCE: the owner and superusers keep reading), then, and only then, the
    reader role's grant (a covered table is one the API reads; a build's swap grants
    ``MIRROR_OF`` only after its views are made, so that grant is not waited for)."""
    # each only when not so already: ALTER TABLE takes an ACCESS EXCLUSIVE lock even when it
    # changes nothing, and a refresh calling this every cycle queued behind the nightly dump's
    # ACCESS SHARE and blocked every reader of the table behind it (12-19)
    on, granted = write.execute(
        "SELECT c.relrowsecurity, has_table_privilege(%s, c.oid, 'SELECT') FROM pg_class c "
        "WHERE c.oid = to_regclass(%s)", (READER_ROLE, table)).fetchone() or (False, False)
    if not on:
        write.execute(f"ALTER TABLE {_q(table)} ENABLE ROW LEVEL SECURITY")
    if not granted:
        write.execute(f"GRANT SELECT ON {_q(table)} TO {READER_ROLE}")


def apply(write: Any, schema: str | None = None, **members: Any) -> dict[str, Any]:
    """Roles, the reader role's grants and every covered table's policies. Changes nothing a
    statement reads while RLS is off on the tables (a policy without RLS has no effect). On a
    table RLS is already on for, a changed rule is replaced in its own short transaction."""
    out: dict[str, Any] = {"roles": _short(write, lambda w: ensure_roles(w, **members),
                                           "roles")}
    tables = covered(write, schema)
    out["granted"] = _short(write, lambda w: _mirror(w, [t for t in tables
                                                         if enforced(t, write)]),
                            "reader grants")
    _short(write, _put_ops, "the unit operator")   # the comms rules name it
    out["policies"] = [t for t in tables
                       if _short(write, lambda w, t=t: _put_policies(w, t, tables[t]), t)]
    from operating.pg import business_views as bv
    out["dates_views"] = _short(write, lambda w: _put_dates(w, schema or bv.SCHEMA),
                                "dates views")
    out["tables"] = sorted(tables)
    return out


def enable(write: Any, schema: str | None = None, only: str | None = None,
           **members: Any) -> dict[str, Any]:
    """``apply``, then RLS on for every covered table, then the database switch on (last:
    no session switches to the reader role before every table is under its policy).
    Each table is its own short transaction (``sql_views.short``). ``only=CLASSES``: the
    class-guarded business tables alone, and the switch is left as it is (see ``CLASSES``)."""
    if only not in (None, CLASSES):
        raise RlsError(f"only: {only!r} is not {CLASSES!r}")
    out = apply(write, schema, **members)
    tables = [t for t in covered(write, schema) if enforced(t, write)
              and (only is None or kind_of(t) == only)]
    blind = blind_readers(write, tables)
    if blind:
        raise RlsError("refused before any table: these roles may read a covered table but "
                       "no policy admits them, so RLS would show them no row: "
                       + "; ".join(f"{t}: {', '.join(r)}" for t, r in sorted(blind.items())))
    if any(_worded(t) for t in tables):
        for fn in LEAKPROOF:   # only a word index under RLS needs it
            write.execute(f"ALTER FUNCTION {fn} LEAKPROOF")
    for t in tables:
        _short(write, lambda w, t=t: _enable_table(w, t), f"enable {t}")
    db = write.execute("SELECT current_database()").fetchone()[0]
    write.execute(f"ALTER DATABASE \"{db}\" SET {SWITCH if only is None else CLASSES_SWITCH}"
                  " = 'on'")
    out["enabled"] = sorted(tables)
    out["switch"] = "on" if only is None else ("on" if switch_on(write) else "off")
    return out


def disable(write: Any, schema: str | None = None, only: str | None = None
            ) -> dict[str, Any]:
    """The switch off first (new sessions read every table as before), then RLS off on every
    covered table; the policies, roles and grants stay (``drop`` removes them).
    ``only=CLASSES``: RLS off on the class-guarded business tables alone, switch untouched."""
    if only not in (None, CLASSES):
        raise RlsError(f"only: {only!r} is not {CLASSES!r}")
    db = write.execute("SELECT current_database()").fetchone()[0]
    for name in ((SWITCH, CLASSES_SWITCH) if only is None else (CLASSES_SWITCH,)):
        write.execute(f"ALTER DATABASE \"{db}\" RESET {name}")
    tables = [t for t in _rls_tables(write) if only is None or kind_of(t) == only]
    for t in tables:
        _short(write, lambda w, t=t: w.execute(
            f"ALTER TABLE {_q(t)} DISABLE ROW LEVEL SECURITY"), f"disable {t}")
    return {"disabled": tables}


def _worded(table: str) -> bool:
    """Whether ``table`` carries a word index a reader's statement reads (the comms tables'
    ``words``, the text sidecar's ``tsv``, the chunk word index): under RLS its ``@@`` needs
    ``LEAKPROOF``."""
    return table == CHUNK_WORDS or table.split(".", 1)[-1] in (COMM_TEXT, *COMMS)


def _rls_tables(read: Any) -> list[str]:
    """The tables carrying a plx policy (whatever is covered now)."""
    return [t for (t,) in read.execute(
        "SELECT DISTINCT n.nspname || '.' || c.relname FROM pg_policy p JOIN pg_class c ON "
        "c.oid = p.polrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE p.polname IN "
        "(%s, %s) ORDER BY 1", (READER_POLICY, FULL_POLICY)).fetchall()]


def drop(write: Any, schema: str | None = None) -> dict[str, Any]:
    """Everything undone in this database: ``disable``, the policies dropped and the reader
    role's grants revoked. The roles stay while another database still names them."""
    out = disable(write, schema)
    for t in out["disabled"]:
        def step(w: Any, t: str = t) -> None:
            w.execute(f"DROP POLICY IF EXISTS {READER_POLICY} ON {_q(t)}")
            w.execute(f"DROP POLICY IF EXISTS {FULL_POLICY} ON {_q(t)}")
        _short(write, step, f"drop policies {t}")
    write.execute(f"DROP SCHEMA IF EXISTS {DATES_SCHEMA} CASCADE")
    if _role_exists(write, READER_ROLE):
        write.execute(f"DROP OWNED BY {READER_ROLE}")   # its grants in this database
    for fn in LEAKPROOF:
        write.execute(f"ALTER FUNCTION {fn} NOT LEAKPROOF")
    return out


def leakproof(read: Any) -> dict[str, bool]:
    return {fn: bool(read.execute("SELECT proleakproof FROM pg_proc WHERE oid = "
                                  "%s::regprocedure", (fn,)).fetchone()[0]) for fn in LEAKPROOF}


def follow(write: Any, schema: str, name: str) -> bool:
    """After a build swapped ``schema.name`` in (``sql_views.make``, the swap's transaction):
    while the switch is on, the new table gets its policies, RLS and the reader role's grant
    (a new table carries none). Off: nothing (``enable`` covers it). Whether it acted."""
    rule = rule_for(write, schema, name)
    if rule is None:
        return False
    if not (switch_on(write) or (kind_of(f"{schema}.{name}") == CLASSES
                                 and switch_on(write, CLASSES_SWITCH))):
        return False
    if not enforced(f"{schema}.{name}", write):
        _put_policies(write, f"{schema}.{name}", rule)
        return False
    table = f"{schema}.{name}"
    _put_policies(write, table, rule)
    _enable_table(write, table)
    # the guarded views the swap made again (and views made over them) are new objects:
    # whatever the API's role may read there, the reader role may too (views apply their
    # own door; none is a covered table)
    from operating.pg import sql_views
    _mirror(write, (), [sql_views.guarded_schema(schema), sql_views.person_schema(schema),
                        sql_views.page_schema(schema)])
    if name in COMMS and _exists(write, f"{schema}.{COMM_TEXT}"):
        # the text sidecar's rule reads the comms tables: made again over the new one
        _put_policies(write, f"{schema}.{COMM_TEXT}", rule_for(write, schema, COMM_TEXT),
                      force=True)
        if enforced(f"{schema}.{COMM_TEXT}", write):
            _enable_table(write, f"{schema}.{COMM_TEXT}")
    return True


def unfollow(write: Any, schema: str, name: str) -> bool:
    """Before a build's swap drops ``schema.name`` (``sql_views.drop``, the swap's
    transaction): the text sidecar's reader policy reads the comms tables and would block
    that DROP, so it goes (whatever the switch: ``apply`` alone makes it); ``follow`` makes it
    again over the new table while the switch is on (meanwhile the sidecar's RLS admits no
    reader row: closed, never open). Whether it acted."""
    table = f"{schema}.{COMM_TEXT}"
    if name not in COMMS or READER_POLICY not in _policies_now(write, table):
        return False
    write.execute(f"DROP POLICY IF EXISTS {READER_POLICY} ON {_q(table)}")
    return True


def status(read: Any, schema: str | None = None) -> dict[str, Any]:
    """The switch, the roles and, per covered table, RLS on, policies current and the reader
    role's grant; ``problems`` lists every way the switch's promise does not hold now."""
    tables = covered(read, schema)
    on = switch_on(read)
    problems: list[str] = []
    roles = {r: _role_exists(read, r) for r in (READER_ROLE, FULL_ROLE)}
    if roles[READER_ROLE]:
        try:
            _refuse_reader_full(read)
        except RlsError as exc:
            problems.append(str(exc))
    per: dict[str, dict[str, Any]] = {}
    for t, rule in tables.items():
        rls, forced = read.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                                   "WHERE oid = to_regclass(%s)", (t,)).fetchone()
        grant = roles[READER_ROLE] and read.execute(
            "SELECT has_table_privilege(%s, to_regclass(%s), 'SELECT')",
            (READER_ROLE, t)).fetchone()[0]
        current = _policies_current(read, t, rule)
        per[t] = {"kind": kind_of(t), "rls": bool(rls), "forced": bool(forced),
                  "policies": current,
                  "reader_grant": bool(grant), "enforced": enforced(t, read)}
        if not enforced(t, read):
            if rls:
                problems.append(f"{t}: RLS on, but it is not enforced (it costs readers time)")
            continue
        if on and not (rls and current):
            problems.append(f"{t}: switch on but RLS {'on' if rls else 'off'}, policies "
                            f"{'current' if current else 'missing or stale'}")
        if grant and not rls:
            problems.append(f"{t}: the reader role may read it with RLS off")
    if on and not all(roles.values()):
        problems.append("switch on but a role is missing")
    from operating.pg import business_views as bv
    from operating.pg import comms_search as cs
    missing = [v for v in cs.VIEWS if _exists(read, f"{schema or bv.SCHEMA}.{v}")
               and not _exists(read, dates_view(schema or bv.SCHEMA, v))]
    if on and missing:
        problems.append(f"switch on but the dates views of {', '.join(missing)} are missing "
                        "(run apply)")
    if on and comms_enforced(schema or bv.SCHEMA) and not read.execute(
            "SELECT to_regprocedure(%s) IS NOT NULL",
            (words_rows_fn(schema or bv.SCHEMA) + "(text, tsquery)",)).fetchone()[0]:
        problems.append("switch on but the comms word estimate is missing (run apply)")
    lacking = full_lacking(read)
    if lacking and (on or per and any(v["rls"] for v in per.values())):
        problems.append(f"{', '.join(lacking)} hold no full access: RLS shows them no row")
    gaps = mirror_gaps(read, [t for t in tables if enforced(t, read)]) if roles[READER_ROLE] and _role_exists(
        read, MIRROR_OF) else {}
    if on and any(gaps.values()):
        problems.append(f"the reader role lacks {sum(len(v) for v in gaps.values())} grants "
                        f"{MIRROR_OF} holds (run apply)")
    # only where RLS is on (or about to be: the switch): before ``apply`` no role holds a
    # policy yet, and nothing is blind while RLS is off
    blind = blind_readers(read, [t for t in tables if enforced(t, read)
                                 and (on or per.get(t, {}).get("rls"))])
    if blind:
        problems.append("roles no policy admits (they would read no row with RLS on): "
                        + "; ".join(f"{t}: {', '.join(r)}" for t, r in sorted(blind.items())))
    marked = leakproof(read)
    words = any(v["rls"] for t, v in per.items() if _worded(t))
    if words and not all(marked.values()):
        problems.append("switch on but a reader's word search runs after the policy (not "
                        "LEAKPROOF): " + ", ".join(f for f, ok in marked.items() if not ok))
    return {"switch": "on" if on else "off",
            "classes_switch": "on" if switch_on(read, CLASSES_SWITCH) else "off",
            "roles": roles, "tables": per,
            "leakproof": marked,
            "mirror_gaps": {k: len(v) for k, v in gaps.items()}, "problems": problems}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.pg.rls", description=__doc__.split(
        "\n\n")[0])
    ap.add_argument("command", choices=("status", "sql", "apply", "enable", "disable", "drop"))
    ap.add_argument("--dsn", help="default: the store's (PLX_PG_DSN); a superuser login")
    ap.add_argument("--schema", help="the business schema (default: the served one)")
    ap.add_argument("--only", choices=(CLASSES,), help="enable/disable: the class-guarded "
                    "business tables alone, the database switch untouched")
    args = ap.parse_args(argv)
    import psycopg

    from operating.pg import config
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as pg:
        if args.command == "sql":
            for t, rule in covered(pg, args.schema).items():
                sys.stdout.write(";\n".join(policy_ddl(t, rule)) + ";\n")
            return 0
        fn = {"status": status, "apply": apply, "enable": enable, "disable": disable,
              "drop": drop}[args.command]
        got = fn(pg, args.schema, only=args.only) if args.command in ("enable", "disable") \
            else fn(pg, args.schema)
    sys.stdout.write(json.dumps(got, indent=1, default=str) + "\n")
    return 1 if args.command == "status" and got["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["READER_ROLE", "FULL_ROLE", "SWITCH", "OFF_ENV", "RlsError", "active", "apply",
           "blind_readers", "covered", "disable", "drop", "enable", "follow", "full_lacking", "mirror_gaps", "policy_ddl",
           "rule_for", "status", "kind_of", "CLASSES", "switch_on", "unfollow", "enforced",
           "held_units", "units_held_sql", "UNITS_SETTING", "dates_view",
           "dates_views", "DATES_SCHEMA", "comms_enforced", "words_rows", "UNIT_OP"]
