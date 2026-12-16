"""The reader-scoped views ``plx.sql`` reads (migration 0042_sql_reader): one
``security_barrier`` view ``<biz schema>_sql.<view>`` over each built business table
``<biz schema>.<view>`` (``operating.pg.business_views``), owned by the build's role and
granted to the NOLOGIN role ``plx_sql_reader`` only (a communications view also to the
store's roles, ``COMMS_READERS``). That role holds no other grant: no ontology table, no
business table, no function of ours.

Each view is DOOR v2's (``operating.pg.door.view_ddl``, the canonical classes contract of
migration 0041): a row is there when its ``access_class`` is among the reader's
(transaction-local settings the tool sets before it switches to the role) and ``ai_ok``
(no text of it names Freightcom); a cell whose marking or ``needs`` the reader lacks reads
NULL and its column is named in ``withheld``. An unset setting reads as no scope: no row
(fail closed). A table without the class columns (an old-shape table not yet rebuilt or
converted, ``door.convert``) gets NO view: plx.sql cannot read it (fail closed).
A communications table (``View.fill``: emails, teams_messages) gets its own guarded view
(``business_comms.view_ddl``: unit held, ``ai_ok``, the people exclusion, hidden ids and
the Teams window inside the view, from the ``SETTINGS`` the tool sets), and a person's
own view in ``person_schema`` (the same rule without ``ai_ok``: Freightcom is kept from
the AI only), which ``ROLE`` cannot read.

The business build swaps a table in one transaction (``build_view``); it calls ``drop``
before and ``create`` after the rename, so the guarded view always reads the live table;
``create`` then has the door follow the people exclusion (``door.follow``).
A PERSON's pages (``plx.page``, never a model tool) read a second set of views,
``<biz schema>_page.<view>`` (migration 0043_page_reader), granted to the NOLOGIN role
``plx_page_reader`` only: the same door WITHOUT the ``ai_ok`` predicate (Freightcom data never goes through an AI model, people may still see it). The AI's role
holds no grant on that schema, so no statement of the model's can read a Freightcom row.
``create`` and ``drop`` keep both sets in step.

The AI's reader (``ROLE``) reads every guarded relation of its schema, the generic records,
links and type catalog and the build stamps included (``RAW``; owner 12-08: the model reasons
over all the data at question time, never over curated views only; migration
0118_model_reads_all reverses 0116 for it). Those relations are DOOR v2 views like every other
(``generic_views``: row ``access_class`` ranges, ``ai_ok``, a field marked beyond its record
withholds the record, ``fields`` masked to ``fields_open``), so the permission door is the same
one. A person's pages reader (``PAGE_ROLE``) still reads the raw relations only through its
internal role (``PAGE_INTERNAL_ROLE``, migration 0116), which only this repository's fixed
statements set; ``INTERNAL_ROLE`` stays (a member of ``ROLE``) for the fixed statements that
ask for it (``ontology_tools_sql.scoped_read(..., raw=True)``). ``grant_select`` is the one
place a guarded view is granted (``RAW_INTERNAL_ONLY``: the readers that never hold a raw
relation themselves).

``python3 -m operating.pg.sql_views install`` (re)creates the schemas, the roles' grants
and every view over the tables built so far (after migrations 0042 and 0043, or for a
scratch schema ``PLX_BIZ_SCHEMA``). It runs on the live store while people ask: each step
is a transaction of its own that waits at most ``LOCK_TIMEOUT_MS`` for a lock and is tried
again (``short``), a view whose definition is unchanged (its ``COMMENT`` holds the hash of
its DDL, ``put``) is not touched, and the door's exclusion follow-up (``door.follow``,
seconds per table) runs outside any view's lock. A reader therefore waits at most about
``LOCK_TIMEOUT_MS`` behind it, never the whole install (one transaction over every view
held each view's ACCESS EXCLUSIVE lock until the last was made: 245 s of blocked reads)."""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
import time
from typing import Any, Callable, Sequence

from operating.pg import business_views as bv

ROLE = "plx_sql_reader"
# the store's login roles the comms search/open statement runs as (``ontology_tools_sql``
# ``_comms_scoped``: it reads the text index beside the comms views, which ``ROLE`` may
# not): USAGE on the guarded schema and SELECT on its communications views only; on the
# person schema (its views) the API's role only. Never ``ROLE`` on the person schema.
# ``plx_rls_reader`` (``operating.pg.rls.READER_ROLE``): the role the API's comms search and
# open run as while row-level security is on; granted each view as it is made again (a role
# that does not exist is passed over: nothing changes while RLS was never set up)
COMMS_READERS = ("plx_api", "plx_eval", "plx_rls_reader")
PERSON_READERS = ("plx_api", "plx_rls_reader")
# the communications views' reader settings (``business_comms.view_ddl``)
SETTINGS = ("plx.reader_audience", "plx.reader_marks", "plx.reader_hidden")
PAGE_ROLE = "plx_page_reader"
# The raw relations of the guarded schemas: the generic records, their links and type catalog
# (``generic_views``: every captured row, copies uncollapsed, raw source values, no record
# class) and the build stamps (``view_state``). No model-facing or saved read (plx.sql, a
# measure, a custom or saved insight, a saved answer, a report page, a person's page
# statement) may read them (contract census C9): they are no curated business view.
RAW = ("records", "record_links", "record_types", "view_state")
# the roles a raw relation is granted to (migration 0116): a member of the side's reader role
INTERNAL_ROLE = "plx_sql_internal"
PAGE_INTERNAL_ROLE = "plx_page_internal"
INTERNAL_OF = {ROLE: INTERNAL_ROLE, PAGE_ROLE: PAGE_INTERNAL_ROLE}
# the readers a raw relation is never granted to (their side's internal role holds it): a
# person's saved page statements only. The AI's reader reads them through the door
# (migration 0118_model_reads_all).
RAW_INTERNAL_ONLY = frozenset({PAGE_ROLE})
# A statement naming one of ``FULL_SCHEMAS`` reads as ``FULL_ROLE``
# (SELECT-only, a member of ``ROLE``, so the guarded views still read through the door). No
# other reader sets it: the people rule keeps the partners' items the owner's alone, and the
# raw tables carry them (``ontology_tools_sql.SqlTool._owner``).
FULL_ROLE = "plx_ask_full"
FULL_SCHEMAS = ("ontology", "search", "assist", "biz", "insights", "memory", "templates",
                "plx_meta")
# a raw relation named after FROM or JOIN, bare or schema-qualified (``reads_raw``)
_RAW_READ = re.compile(r'\b(?:FROM|JOIN)\s+(?:[\w"{}]+\.)?"?(?:' + "|".join(RAW) + r')"?\b',
                       re.IGNORECASE)
# the old-shape (v1) permission and lineage columns: never in a v2 table
INTERNAL = ("object_ids", "audience_keys", "rec_marks", "col_marks", "cites")
# install's lock budget per step: a reader queued behind a step's lock request waits at
# most this long; the step gives way (its transaction rolled back) and is tried again
LOCK_TIMEOUT_MS = 2000
LOCK_TRIES = 90
# the business view the capture coverage view reads (the reader's own org chart)
STAFF = "staff"
SHOWN_COMMON = (("handle", "text", "the row's record handle (cite it)"),
                ("withheld", "text[]", "columns of this row whose value you may not read "
                                       "(they read NULL)"))


def guarded_schema(schema: str | None = None) -> str:
    return f"{schema or bv.SCHEMA}_sql"


def person_schema(schema: str | None = None) -> str:
    """A person's own communications views (``business_comms.view_ddl(ai=False)``): no
    grant to ``ROLE`` or PUBLIC; only the store's role reads them, for the app's pages."""
    return f"{schema or bv.SCHEMA}_person"


def page_schema(schema: str | None = None) -> str:
    """The person-only views' schema (no ``ai_ok`` filter; ``PAGE_ROLE`` only)."""
    return f"{schema or bv.SCHEMA}_page"


def _setting(name: str) -> str:
    return f"ARRAY(SELECT json_array_elements_text(current_setting('{name}', true)::json))"


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _grant(write: Any, roles: Sequence[str], what: str) -> None:
    """``GRANT <what> TO`` each of ``roles`` that exists (idempotent). A ``SELECT ON`` a raw
    relation (``RAW``) meant for a reader of ``RAW_INTERNAL_ONLY`` goes to that side's
    internal role instead (``reader_of``): no grant path of any module can hand a person's
    page reader a raw relation."""
    target = what[len("SELECT ON "):] if what.startswith("SELECT ON ") else None
    for role in roles:
        if target is not None:
            role = reader_of(role, target)
        write.execute(f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
                      f"'{role}') THEN EXECUTE 'GRANT {what} TO {role}'; END IF; END $$")


def reader_of(role: str, name: str) -> str:
    """The role a guarded view ``name`` (``[schema.]view``) of reader ``role``'s schema is
    granted to: the side's internal role for a raw relation (``RAW``) of a reader in
    ``RAW_INTERNAL_ONLY``, else ``role`` (the AI's reader reads every guarded view)."""
    leaf = name.rsplit(".", 1)[-1].strip('"')
    return INTERNAL_OF.get(role, role) if leaf in RAW and role in RAW_INTERNAL_ONLY else role


def reads_raw(sql: str) -> bool:
    """Whether this repository's fixed statement ``sql`` reads a raw relation (``RAW``, named
    after FROM or JOIN): such a statement reads as the side's internal role
    (``scoped_read(..., raw=True)``); every other one as the reader role."""
    return bool(_RAW_READ.search(sql or ""))


def grant_select(write: Any, role: str, name: str) -> None:
    """``GRANT SELECT ON name`` to the role that may read it (``reader_of``): the one place
    a guarded view of a reader's schema is granted. A raw relation's grant to a reader of
    ``RAW_INTERNAL_ONLY`` itself is revoked (the view kept from before 0116 holds it until
    made again); the AI's internal role reads what its reader reads (a member of it)."""
    to = reader_of(role, name)
    _grant(write, (to,), f"SELECT ON {name}")
    if to != role:
        write.execute(f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
                      f"'{role}') THEN EXECUTE 'REVOKE ALL ON {name} FROM {role}'; END IF; END $$")


def short(write: Any, step: Callable[[Any], Any], what: str, *,
          lock_timeout_ms: int | None = None, tries: int | None = None) -> Any:
    """``step(write)`` in a transaction of its own (``write`` in autocommit) that waits at
    most ``lock_timeout_ms`` for any lock; on a lock timeout (or a deadlock with a refresh)
    it is rolled back and tried again after a short pause, so a long reader delays only this step and the readers
    queued behind it wait no longer than the timeout. RuntimeError after ``tries``."""
    import psycopg
    wait_ms = LOCK_TIMEOUT_MS if lock_timeout_ms is None else int(lock_timeout_ms)
    n = LOCK_TRIES if tries is None else int(tries)
    for attempt in range(n):
        try:
            with write.transaction():
                write.execute(f"SET LOCAL lock_timeout = {wait_ms}")
                return step(write)
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected):
            time.sleep(min(0.25 * (attempt + 1), 3.0))
    raise RuntimeError(f"{what}: a lock stayed held through {n} tries of {wait_ms} ms")


def _refs(write: Any, name: str) -> list[str]:
    """The relations view ``name`` reads, by their names now (a table renamed away by a
    rebuild's swap reads under its new name)."""
    return [r[0] for r in write.execute(
        "SELECT DISTINCT n.nspname || '.' || c.relname FROM pg_rewrite r JOIN pg_depend d "
        "ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid AND d.refclassid = "
        "'pg_class'::regclass AND d.refobjid <> r.ev_class JOIN pg_class c ON c.oid = "
        "d.refobjid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE r.ev_class = "
        "to_regclass(%s) ORDER BY 1", (name,)).fetchall()]


def tag(ddl: str, refs: Sequence[str]) -> str:
    """The comment ``put`` keeps on a view: the hash of the DDL it was made from and of
    the names of the relations it read when made."""
    text = ddl + "\n" + "\n".join(sorted(refs))
    return "plx-ddl:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def put(write: Any, name: str, ddl: str, *,
        before: Callable[[], Any] | None = None) -> bool:
    """View ``name`` made from ``ddl`` (``CREATE VIEW name ...``) unless it already was:
    its comment is the tag of ``ddl`` and of the relations it reads under their names now
    (a table swapped since, the old one renamed, changes them). An unchanged view takes no
    lock. Else it is dropped and made again (CREATE OR REPLACE cannot drop or retype a
    column; in the caller's transaction no reader sees it missing) and tagged; ``before``
    is called first (it drops a view that reads this one, which would block the DROP).
    True when it was made."""
    have = write.execute("SELECT obj_description(to_regclass(%s), 'pg_class')",
                         (name,)).fetchone()[0]
    if have is not None and have == tag(ddl, _refs(write, name)):
        return False
    if before is not None:
        before()
    write.execute(f"DROP VIEW IF EXISTS {name}")
    write.execute(ddl)
    write.execute(f"COMMENT ON VIEW {name} IS {_literal(tag(ddl, _refs(write, name)))}")
    return True


def _drop_attachments(write: Any, schema: str | None) -> None:
    """The attachments views read the mail views (an attachment is readable only where its
    message is): dropped before a mail view is dropped, made again after by ``_remake_attachments``."""
    _drop_one(write, f"{guarded_schema(schema)}.attachments")
    _drop_one(write, f"{person_schema(schema)}.attachments")
    _drop_sealed(write, "attachments", schema)


def _remake_attachments(write: Any, schema: str | None) -> None:
    """The attachments views, when a mail view's drop took them and the table is there."""
    v = bv.VIEWS.get("attachments")
    if v is None or write.execute("SELECT to_regclass(%s)",
                                  (f"{schema or bv.SCHEMA}.attachments",)).fetchone()[0] is None:
        return
    dst = guarded_schema(schema)
    gone = write.execute("SELECT to_regclass(%s) IS NULL", (f"{dst}.attachments",)).fetchone()[0]
    person = person_schema(schema)
    if write.execute("SELECT to_regnamespace(%s)", (person,)).fetchone()[0] is not None:
        gone |= write.execute("SELECT to_regclass(%s) IS NULL",
                              (f"{person}.attachments",)).fetchone()[0]
    if gone:
        make(write, v, schema)


def drop(write: Any, name: str, schema: str | None = None) -> None:
    # a row-level policy over the table (``operating.pg.rls``: the comms text sidecar's)
    # would block the swap's DROP of the old table; ``make`` puts it back
    from operating.pg import comms_identity, rls
    rls.unfollow(write, schema or bv.SCHEMA, name)
    _drop_dependents(write, name, schema)
    write.execute(f"DROP VIEW IF EXISTS {guarded_schema(schema)}.{name}")
    if name in comms_identity.COPIES:   # the Ask's per-copy view of the table (its identity
        # view, ``name`` itself, went above)
        write.execute(f"DROP VIEW IF EXISTS {guarded_schema(schema)}."
                      f"{comms_identity.COPIES[name]}")
    if write.execute("SELECT to_regnamespace(%s)", (person_schema(schema),)
                     ).fetchone()[0] is not None:
        write.execute(f"DROP VIEW IF EXISTS {person_schema(schema)}.{name}")
    write.execute(f"DROP VIEW IF EXISTS {page_schema(schema)}.{name}")
    from operating.pg import generic_views   # a generic view over this table (``other_records``)
    for over in generic_views.generic_views():   # goes with it: it would block the table's drop
        if over.table == name and over.name != name:
            for where in (guarded_schema(schema), page_schema(schema)):
                write.execute(f"DROP VIEW IF EXISTS {where}.{over.name}")
    _drop_sealed(write, name, schema)


def _drop_sealed(write: Any, name: str, schema: str | None) -> None:
    """The stored-value layers of a comms view (``business_comms.opened_layers``, made only
    while the comms switch is not off): they read the table, so a swap drops them too."""
    from operating.pg import comms_identity
    from operating.pg.business_comms import SEALED_SUFFIX
    for dst in (guarded_schema(schema), person_schema(schema)):
        if write.execute("SELECT to_regnamespace(%s)", (dst + SEALED_SUFFIX,)
                         ).fetchone()[0] is not None:
            write.execute(f"DROP VIEW IF EXISTS {dst}{SEALED_SUFFIX}."
                          f"{comms_identity.door_view(dst, name)}")


def create(write: Any, v: bv.View, schema: str | None = None, *, follow: bool = True) -> None:
    """The guarded view of ``v`` (its schema made first when missing) and its grant, in
    the caller's transaction (a build's swap): made, then the door follows the people
    exclusion and every reader's door is decided again. ``follow`` False: the caller decided
    the table's rows against the exclusion already (a swap that did it on the staged table,
    ``door.exclude(staged=)``, so its locks never wait on that scan)."""
    drop(write, v.name, schema)
    make(write, v, schema, follow=follow)


def make(write: Any, v: bv.View, schema: str | None = None, *,
         follow: bool = False) -> bool | None:
    """``v``'s views and grants. ``follow``: the door then follows the people exclusion
    (``door.follow``) before the stamp is bumped. None when ``v`` gets no view (plx.sql off,
    or an old-shape table: fail closed); else whether a view was (re)made, the readers'
    doors then decided again (``door._bump``)."""
    dst = guarded_schema(schema)
    if write.execute("SELECT to_regnamespace(%s)", (dst,)).fetchone()[0] is None:
        return None   # migration 0042 (or ``install``) not applied: plx.sql is off
    from operating.pg import door
    src = schema or bv.SCHEMA
    made = False
    if v.fill:   # a communications table: its own guarded view rule (``business_comms``)
        from operating.pg import business_comms, comms_findings, teams_file_links
        # the findings view reads the guarded mail and Teams views: dropped before one of
        # them is made again (it would block the DROP) and made again after, in this same
        # transaction, so no reader sees it missing
        from operating.pg import comms_identity
        findings = v.name in comms_findings.SOURCES
        mail = v.name == "emails"
        links = v.name in teams_file_links.SOURCES   # Teams message -> shared file view
        from operating.pg import meeting_notes
        notes = v.name == meeting_notes.SOURCE_VIEW   # the meetings' items read through it
        identity = v.name in comms_identity.COPIES   # the Ask's one row per message/meeting
        from operating.pg import comms_ranks, write_stamp
        business_comms.ensure_unit_op(write)   # the operator the view's unit rule reads
        if identity:   # what the identity view decides its representatives by (a swap
            comms_ranks.ensure(write, v.name, src)   # staged it: then nothing to do)
        # the write stamp shown where the table has it (the train's): the candidate watermark
        stamp = write_stamp.stamped(write, f"{src}.{v.name}")
        # the door view of the table: in the Ask's schema the per-copy view of an identity
        # table goes by its copies name, its identity view (made over it) by the table's
        door_name = comms_identity.door_view(dst, v.name)
        remade = put(write, f"{dst}.{door_name}",
                     business_comms.view_ddl(v, src, dst, stamp=stamp, name=door_name),
                     before=(lambda: _drop_dependents(write, v.name, schema))
                     if findings or links or mail or identity or notes else None)
        made |= remade
        if identity:
            made |= put(write, f"{dst}.{v.name}", comms_identity.view_ddl(
                v.name, dst, [c.name for c in v.cols],
                probe=comms_identity.table_probe(v.name, src, dst),
                ranks=comms_identity.side_probe(v.name, src, dst),
                stamp=write_stamp.WRITE_STAMP if stamp else None))
            _grant(write, COMMS_READERS, f"SELECT ON {dst}.{door_name}")
            _grant(write, (ROLE,), f"SELECT ON {dst}.{door_name}")
            _coverage(write, schema)
        if links and (remade or write.execute(
                "SELECT to_regclass(%s) IS NULL",
                (f"{dst}.{teams_file_links.VIEW}",)).fetchone()[0]):
            _links(write, schema)
        if findings and (remade or write.execute(
                "SELECT to_regclass(%s) IS NULL",
                (f"{dst}.{comms_findings.VIEW}",)).fetchone()[0]):
            _findings(write, schema)
        if notes and (remade or write.execute(
                "SELECT to_regclass(%s) IS NULL",
                (f"{dst}.{meeting_notes.VIEW}",)).fetchone()[0]):
            _notes(write, schema)
        person = person_schema(schema)
        if write.execute("SELECT to_regnamespace(%s)", (person,)).fetchone()[0] is not None:
            made |= put(write, f"{person}.{v.name}",
                        business_comms.view_ddl(v, src, person, ai=False, stamp=stamp),
                        before=(lambda: _drop_attachments(write, schema)) if mail else None)
            _grant(write, PERSON_READERS, f"SELECT ON {person}.{v.name}")
        _grant(write, COMMS_READERS, f"SELECT ON {dst}.{v.name}")
        _drop_one(write, f"{page_schema(schema)}.{v.name}")   # never a person-page view
        if mail:   # the attachments views read the mail views: made again over the new ones
            _remake_attachments(write, schema)
    elif not door.is_v2(write, src, v.name):
        drop(write, v.name, schema)   # an old-shape table: no view (fail closed)
        return None
    else:
        made |= put(write, f"{dst}.{v.name}", door.view_ddl(write, v, src, dst),
                    before=(lambda: _drop_dependents(write, v.name, schema))
                    if v.name == STAFF else None)
        if v.name == STAFF:   # the coverage view reads the reader's own org chart
            _coverage(write, schema)
        page = page_schema(schema)
        if write.execute("SELECT to_regnamespace(%s)", (page,)).fetchone()[0] is not None:
            # migration 0043 applied: a person's pages read this one (no ai_ok)
            made |= put(write, f"{page}.{v.name}",
                        door.view_ddl(write, v, src, page, ai_only=False))
            _grant(write, (PAGE_ROLE,), f"SELECT ON {page}.{v.name}")
    if follow:
        # plx.sql reads these views beside the door's: the door follows the exclusion set
        door.follow(write, src, v.name)
    if made or follow:
        # the table, its lineage and its class counts may all be new (a rebuild's swap):
        # every reader's door (plx.sql's cache, keyed on the stamp) is decided again, in
        # this same transaction, so no reader keeps a scope computed against the old rows
        door._bump(write, src)
    _grant(write, (ROLE,), f"SELECT ON {dst}.{v.name}")
    # row-level security on (``operating.pg.rls``): a table a build swapped in carries no
    # policy of its own; it gets its policies, RLS and the reader role's grant here, in the
    # swap's transaction (off: one catalog read, nothing done)
    from operating.pg import rls
    rls.follow(write, src, v.name)
    return made


def _drop_one(write: Any, name: str) -> None:
    if write.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] is not None:
        write.execute(f"DROP VIEW IF EXISTS {name}")


def _drop_dependents(write: Any, name: str, schema: str | None) -> None:
    """The views reading a guarded communications view (the findings view, the Teams
    message -> file view, the Ask's identity view over a per-copy view) or the guarded
    ``staff`` view (the capture coverage view) are dropped before it is (they would block
    the DROP) and made again by ``create`` in the same transaction."""
    from operating.pg import capture_coverage, comms_findings, comms_identity, teams_file_links
    if name == STAFF:
        capture_coverage.drop_view(write, schema)
    if name == "emails":   # an attachment is readable only where its message is
        _drop_attachments(write, schema)
    if name in comms_findings.SOURCES:
        comms_findings.drop_view(write, schema)
    from operating.pg import meeting_notes
    if name == meeting_notes.SOURCE_VIEW:   # the meetings' items are read through it
        meeting_notes.drop_view(write, schema)
    if name == "emails":   # a PO's lifecycle steps are shown only where their mail is
        from operating import purchasing_events
        purchasing_events.drop_view(write, schema)
    if name in teams_file_links.SOURCES:
        teams_file_links.drop_view(write, schema)
    if name in comms_identity.COPIES:
        # the Ask's identity view reads the per-copy view: dropped before it is made again
        # (last: an install from before the identity views had the views above read the
        # table's door view under this name), with the stored-value layer of that old view
        from operating.pg.business_comms import SEALED_SUFFIX
        _drop_one(write, f"{guarded_schema(schema)}.{name}")
        if write.execute("SELECT to_regnamespace(%s)", (guarded_schema(schema) + SEALED_SUFFIX,)
                         ).fetchone()[0] is not None:
            write.execute(f"DROP VIEW IF EXISTS {guarded_schema(schema)}{SEALED_SUFFIX}.{name}")


def _coverage(write: Any, schema: str | None) -> None:
    """The capture coverage view (``capture_coverage``) once its table and the views it
    reads are there; its failure never fails a swap (without it plx.sql reads no coverage:
    fail closed)."""
    from operating.pg import capture_coverage
    try:
        with write.transaction():
            capture_coverage.make_view(write, schema)
    except Exception as exc:  # noqa: BLE001 - no coverage view; the swap goes on
        print(f"capture coverage view not made: {type(exc).__name__}", file=sys.stderr)


def _links(write: Any, schema: str | None) -> None:
    """The Teams message -> shared file view; its failure never fails the swap (without it
    plx.sql reads no link: fail closed)."""
    from operating.pg import teams_file_links
    try:
        with write.transaction():
            teams_file_links.create_view(write, schema)
    except Exception as exc:  # noqa: BLE001
        print(f"teams file links view not made: {type(exc).__name__}", file=sys.stderr)


def _notes(write: Any, schema: str | None) -> None:
    """The meetings' items view (``meeting_notes``) over the transcripts view made now. Its
    failure never fails the swap: without it plx.sql reads no meeting item (fail closed)."""
    from operating.pg import meeting_notes
    try:
        with write.transaction():
            meeting_notes.create_view(write, schema)
    except Exception as exc:  # noqa: BLE001 - no notes view; the swap goes on
        print(f"meeting notes view not made: {type(exc).__name__}", file=sys.stderr)


def _findings(write: Any, schema: str | None) -> None:
    """The findings view (``comms_findings``) over the communications views made now. Its
    failure never fails their swap: without it plx.sql reads no finding (fail closed)."""
    from operating.pg import comms_findings
    try:
        with write.transaction():
            comms_findings.create_view(write, schema)
    except Exception as exc:  # noqa: BLE001 - no findings view; the swap goes on
        print(f"comms findings view not made: {type(exc).__name__}", file=sys.stderr)
    from operating import purchasing_events
    try:   # the PO lifecycle steps read from mail: the same rule, the same fail-closed
        with write.transaction():
            purchasing_events.create_view(write, schema)
    except Exception as exc:  # noqa: BLE001 - no events view (none is read); the swap goes on
        print(f"po events view not made: {type(exc).__name__}", file=sys.stderr)


def ensure(write: Any, schema: str | None = None) -> None:
    """Migrations 0042's and 0043's DDL for ``schema`` (the AI's and the person's guarded
    schemas, the roles, their grants)."""
    from operating.pg.migrate import MIGRATIONS_DIR
    ddl = (MIGRATIONS_DIR / "0042_sql_reader.sql").read_text(encoding="utf-8")
    write.execute(ddl.replace("biz_sql", guarded_schema(schema)))
    # the store's roles reach the communications views there (``COMMS_READERS``; SELECT
    # on those views only, granted as each is made by ``create``)
    _grant(write, COMMS_READERS, f"USAGE ON SCHEMA {guarded_schema(schema)}")
    # a person's own communications views: readable by the store's role only
    person = person_schema(schema)
    write.execute(f"CREATE SCHEMA IF NOT EXISTS {person}")
    write.execute(f"REVOKE ALL ON SCHEMA {person} FROM PUBLIC")
    write.execute(f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}') "
                  f"THEN EXECUTE 'REVOKE ALL ON SCHEMA {person} FROM {ROLE}'; END IF; END $$")
    _grant(write, PERSON_READERS, f"USAGE ON SCHEMA {person}")
    ddl = (MIGRATIONS_DIR / "0043_page_reader.sql").read_text(encoding="utf-8")
    write.execute(ddl.replace("biz_page", page_schema(schema)))
    # the internal roles (0116), then the AI's reader reads the raw relations again (0118:
    # the page reader still does not)
    for name in ("0116_internal_readers.sql", "0118_model_reads_all.sql"):
        ddl = (MIGRATIONS_DIR / name).read_text(encoding="utf-8")
        write.execute(ddl.replace("biz_sql", guarded_schema(schema))
                      .replace("biz_page", page_schema(schema)))


class InstallFailed(RuntimeError):
    """Steps of ``install`` that failed (each named with its error); every other step ran."""


def install(dsn: str, schema: str | None = None) -> list[str]:
    """The schema, the role and a guarded view over every business table built now, on
    the live store: every step a short transaction of its own (``short``), unchanged views
    untouched (``put``), the exclusion follow-up of each table outside its view's lock.
    A step that fails rolls back alone (its view stays as it was) and the others still
    run; then ``InstallFailed`` names every failed step (a non-zero exit: never a
    half-made install reported as done)."""
    import psycopg
    from operating.pg import comms_ranks, door, generic_views
    src = schema or bv.SCHEMA
    made: list[str] = []
    failed: list[str] = []

    def step(write: Any, work: Callable[[Any], Any], what: str) -> Any:
        try:
            return short(write, work, what)
        except (psycopg.Error, RuntimeError) as exc:
            failed.append(f"{what}: {type(exc).__name__}: {str(exc).strip()}")
            return None

    with psycopg.connect(dsn, autocommit=True) as write:
        short(write, lambda w: ensure(w, schema), "ensure")
        dst = guarded_schema(schema)
        # when each table was built, never how many rows it holds (a count over rows
        # the reader may not read)
        for where, role in ((dst, ROLE), (page_schema(schema), PAGE_ROLE)):
            def state(w: Any, where: str = where, role: str = role) -> None:
                put(w, f"{where}.view_state",
                    f"CREATE VIEW {where}.view_state AS SELECT view, built_at FROM {src}.state")
                grant_select(w, role, f"{where}.view_state")   # a raw relation: internal only
            step(write, state, f"{where}.view_state")
        for name, v in bv.VIEWS.items():
            if write.execute("SELECT to_regclass(%s)", (f"{src}.{name}",)
                             ).fetchone()[0] is None:
                continue
            if (v.fill or door.is_v2(write, src, name)) and write.execute(
                    "SELECT to_regnamespace(%s)", (dst,)).fetchone()[0] is not None:
                # the exclusion follow-up first, in its own transaction: it deletes rows
                # (seconds over the lineage) and needs no lock a reader of the view holds
                step(write, lambda w, name=name: door.follow(w, src, name),
                     f"{src}.{name} follow")
                if name in comms_ranks.SIDE:   # its outranked copies, outside the view's lock
                    step(write, lambda w, name=name: comms_ranks.ensure(w, name, src),
                         f"{src}.{comms_ranks.SIDE[name]}")
            if step(write, lambda w, v=v: make(w, v, schema), f"{dst}.{name}") is not None:
                made.append(f"{dst}.{name}")
        # the generic door (``generic_views``): the catalog, and records/record_links
        # once ``generic_records`` built them
        made += generic_views.make_views(write, schema,
                                         step=lambda f, what: step(write, f, what))
        # whose mail and calendars are captured (``capture_coverage``: its table and the
        # views it reads made above)
        from operating.pg import capture_coverage
        if step(write, lambda w: capture_coverage.make_view(w, schema), f"{dst}.mail_coverage"):
            made.append(f"{dst}.{capture_coverage.VIEW}")
        # when each source binding last confirmed its records (``source_checked``)
        from operating.pg import source_checked
        if step(write, lambda w: source_checked.make_view(w, schema),
                f"{dst}.{source_checked.VIEW}"):
            made.append(f"{dst}.{source_checked.VIEW}")
        # plx.sql's index lookups over the communications views (``sql_narrow``)
        from operating.pg import sql_narrow
        if step(write, lambda w: sql_narrow.install(w, schema), f"{dst} narrow/mentions"):
            made.append(f"{dst}.narrow, {dst}.mentions")
        # daily AR snapshots (migration 0087): guarded views when the table exists
        if write.execute("SELECT to_regclass(%s)",
                         (f"{src}.ar_daily_snapshots",)).fetchone()[0] is not None:
            from operating.pg import ar_daily_snapshots
            res = step(write, lambda w: ar_daily_snapshots.ensure_views(w, schema=src),
                       f"{dst}.ar_daily_snapshots")
            if res and res.get("sql"):
                made.append(f"{dst}.ar_daily_snapshots")
        # PO value snapshots (migration 0117): guarded views when the table exists
        if write.execute("SELECT to_regclass(%s)",
                         (f"{src}.po_value_snapshots",)).fetchone()[0] is not None:
            from operating.pg import po_value_snapshots
            res = step(write, lambda w: po_value_snapshots.ensure_views(w, schema=src),
                       f"{dst}.po_value_snapshots")
            if res and res.get("sql"):
                made.append(f"{dst}.po_value_snapshots")
    if failed:
        raise InstallFailed("; ".join(failed))
    return made


def follow(dsn: str, schema: str | None = None) -> list[str]:
    """The Ask's communications layout (``comms_identity``: a per-copy view under its copies
    name, the table's own name its one row per message or meeting; ``mail_coverage``) made
    where the guarded schema does not serve it yet, by ``install``'s own steps for those
    tables (the views and their dependents, the coverage view, the narrowing functions over
    the copies; the tables and their door decisions are not touched), and a schema that serves
    it is a no-op (two catalog reads). The views are code: a release that reads them serves
    before anything makes them, so this runs right after a release's restart (``plx-release``)
    and at every ``business_views`` refresh; until it has, the code reads the per-copy
    views under their old names and refuses the identity views as not ready
    (``comms_identity.served``). ``InstallFailed`` names a step that failed."""
    import psycopg
    from operating.pg import capture_coverage, comms_identity, comms_ranks, sql_narrow
    src, dst = schema or bv.SCHEMA, guarded_schema(schema)
    made: list[str] = []
    failed: list[str] = []

    def step(write: Any, work: Callable[[Any], Any], what: str) -> Any:
        try:
            return short(write, work, what)
        except (psycopg.Error, RuntimeError) as exc:
            failed.append(f"{what}: {type(exc).__name__}: {str(exc).strip()}")
            return None

    with psycopg.connect(dsn, autocommit=True) as write:
        if write.execute("SELECT to_regnamespace(%s)", (dst,)).fetchone()[0] is None:
            return []   # no guarded schema: ``install`` makes it
        comms_identity.forget()
        have = comms_identity.served(write, dst)
        for name in comms_identity.COPIES:
            # a table whose views an install made before this layout (none: ``install``'s)
            if name in have or write.execute(
                    "SELECT to_regclass(%s) IS NULL OR to_regclass(%s) IS NULL",
                    (f"{src}.{name}", f"{dst}.{name}")).fetchone()[0]:
                continue
            # the table and its door decisions are unchanged: its outranked copies (a scan
            # of the table, under no view's lock), then its views
            step(write, lambda w, name=name: comms_ranks.ensure(w, name, src),
                 f"{src}.{comms_ranks.SIDE[name]}")
            if step(write, lambda w, name=name: make(w, bv.VIEWS[name], schema),
                    f"{dst}.{name}") is not None:
                made.append(f"{dst}.{name}")
        if (made or have) and write.execute(
                "SELECT to_regclass(%s) IS NULL", (f"{dst}.{capture_coverage.VIEW}",)
                ).fetchone()[0] and step(
                write, lambda w: capture_coverage.make_view(w, schema), f"{dst}.mail_coverage"):
            made.append(f"{dst}.{capture_coverage.VIEW}")
        if made and step(write, lambda w: sql_narrow.install(w, schema),
                         f"{dst} narrow/mentions"):
            made.append(f"{dst}.narrow, {dst}.mentions")
        # snapshot tables (migrations 0087, 0117): ensure guarded views when base table exists
        # and either guarded view is missing so views_named_exist stays green across deploys
        page = page_schema(src)
        has_page = write.execute("SELECT to_regnamespace(%s)", (page,)).fetchone()[0] is not None
        from operating.pg import ar_daily_snapshots, po_value_snapshots
        for mod in (ar_daily_snapshots, po_value_snapshots):
            tbl = mod.TABLE
            if write.execute("SELECT to_regclass(%s)", (f"{src}.{tbl}",)).fetchone()[0] is None:
                continue
            missing_sql = write.execute(
                "SELECT to_regclass(%s) IS NULL", (f"{dst}.{tbl}",)).fetchone()[0]
            missing_page = has_page and write.execute(
                "SELECT to_regclass(%s) IS NULL", (f"{page}.{tbl}",)).fetchone()[0]
            if missing_sql or missing_page:
                res = step(write, lambda w, m=mod: m.ensure_views(w, schema=src), f"{dst}.{tbl}")
                if res and res.get("sql"):
                    made.append(f"{dst}.{tbl}")
        # ``other_records``' class decisions: the next bounded window (``other_records.refresh``:
        # at most ``SCAN`` record ids and ``SECONDS`` a run, every refresh and release)
        if write.execute("SELECT to_regclass(%s)", (f"{src}.records",)).fetchone()[0] is not None:
            from operating.pg import other_records
            try:   # the views never depend on it: a failure is logged and the next run retries
                other_records.refresh(write, src)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning(
                    "%s.other_records refresh: %s: %s", src, type(exc).__name__,
                    str(exc).strip())
    if failed:
        raise InstallFailed("; ".join(failed))
    return made


def follow_reported(dsn: str, schema: str | None = None) -> dict[str, Any] | None:
    """``follow`` for a refresh: what it made, or why it failed (reported in the refresh's
    output and never the refresh's failure: the code refuses the views it lacks meanwhile);
    None when there was nothing to make."""
    import psycopg
    try:
        made = follow(dsn, schema)
    except (psycopg.Error, RuntimeError) as exc:
        return {"failed": f"{type(exc).__name__}: {str(exc).strip()}"}
    return {"made": made} if made else None


BUSY = 75   # ``follow``'s exit status while a refresh runs (the refresh follows itself)


def follow_alone(dsn: str, schema: str | None = None) -> list[str] | None:
    """``follow`` outside a refresh (``plx-release`` after a restart): under the refresh's
    own lock, so the two never make the same views at once; None when a refresh holds it
    (that refresh, or the next one within its timer's half hour, follows)."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as meta:
        if not meta.execute("SELECT pg_try_advisory_lock(%s)", (bv.REFRESH_LOCK,)).fetchone()[0]:
            return None
        try:
            return follow(dsn, schema)
        finally:
            meta.execute("SELECT pg_advisory_unlock(%s)", (bv.REFRESH_LOCK,))


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.pg.sql_views")
    ap.add_argument("command", choices=("install", "follow"))
    ap.add_argument("--dsn")
    args = ap.parse_args(argv)
    from operating.pg import config
    dsn = args.dsn or config.dsn()
    made = install(dsn) if args.command == "install" else follow_alone(dsn)
    if made is None:
        print("a business views refresh is running: it makes them", file=sys.stderr)
        return BUSY
    for name in made:
        print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
