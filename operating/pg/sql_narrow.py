"""The guarded schema's two index lookups for ``plx.sql`` (12-02, Ask speed): ``narrow`` and
``mentions``, each a function returning the handles of the rows of a communications view that
THIS reader's guarded view shows and that match, read through the tables' indexes.

Why: a guarded view is a ``security_barrier`` view, so no predicate of the model's that is not
leakproof (``ILIKE``, ``~*``, ``&&``, ``@@``) can be pushed below it to an index: on 12-02 a
statement with ``sender ILIKE '%intuit.com' AND subject ILIKE '%stork%'`` read every mail of
the reader since 2025-06 row by row (225 s), with a trigram index on ``subject`` unused. A
predicate ``handle = ANY(narrow(...))`` is pushed down (``texteq`` is leakproof and the call
reads no column of the view) and becomes an index condition on the handle.

``narrow(view, column, op, value, since, until, within)``: the handles where ``column op
value`` holds (and, when given, the view's date column is within ``since``..``until``, both
kept: bounds the statement itself states, so its rows are all among them; and the handle is
one of ``within``: an earlier condition's handles of the same statement), ``op`` one
of LIKE / ILIKE / regular expression (a text value, a trigram index) or ``&&`` / ``@>`` (an
array value, a GIN index). The candidates come from the table by its index; each is then kept
only when the guarded view shows the row AND the predicate holds on the view's own column
(a cell the view hid would read NULL there: a masked value never decides a match). The
caller (``ontology_tools_sql_narrow``) keeps its own predicate beside it, so the rows are
exactly those of the statement as written.

``mentions(view, words)``: the handles whose WHOLE text holds every word (``emails`` and
``teams_messages``: the header words and the comms text sidecar ``biz.comm_text``, read by
``comms_search._side_pieces``'s own rule: unmarked fields only, fields newer than the
sidecar read the old way; ``attachments``: the file's own extracted text). ``words`` is the
word index's query (``words.tsquery``), which the tool writes from the model's words.

Both run as ``OWNER`` (SECURITY DEFINER, fixed ``search_path``): the reader's role may read
neither the tables nor the text index. Every handle they return passes the reader's guarded
view in the same transaction (its settings are the reader's), so a call returns nothing the
reader could not read with a statement: no count, no handle, no existence of a hidden row.
``EXECUTE`` is granted to the model's role only (``sql_views.ROLE``), never PUBLIC.

    python3 -m operating.pg.sql_narrow install [--dsn D]
"""
from __future__ import annotations

import argparse
import sys
from typing import Any, Sequence

from operating.pg import business_views as bv

# the role the functions run as: the store's own, which reads the comms tables, the text
# index and the guarded views (``sql_views.COMMS_READERS``); never a superuser. Without it
# no function is made (``install`` says so) and ``plx.sql`` reads as before.
OWNER = "plx_api"
# the views narrowed, with each one's date column
VIEWS = {"emails": "received_at", "teams_messages": "created_at", "attachments": "seen_at"}
TEXT_OPS = ("~~", "~~*", "~", "~*")
ARRAY_OPS = ("&&", "@>")
MENTIONS_VIEWS = ("emails", "teams_messages", "attachments")


def _narrow_ddl(g: str, biz: str, *, array: bool) -> str:
    kind, ops, typ = (("text[]", ARRAY_OPS, "_text") if array else ("text", TEXT_OPS, "text"))
    views = ", ".join(f"'{v}'" for v in VIEWS)
    dates = " ".join(f"WHEN '{v}' THEN '{d}'" for v, d in VIEWS.items())
    allowed = ", ".join(f"'{o}'" for o in ops)
    return f"""
CREATE OR REPLACE FUNCTION {g}.narrow(v text, col text, op text, val {kind},
                                      since timestamptz, until timestamptz, within text[])
RETURNS text[] LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $narrow$
DECLARE got text[]; cand text[]; dc text; win text := '';
BEGIN
  IF v IS NULL OR v NOT IN ({views}) THEN
    RAISE EXCEPTION 'narrow: % is not a communications view', v;
  END IF;
  IF op IS NULL OR op NOT IN ({allowed}) THEN
    RAISE EXCEPTION 'narrow: % is not an operator for a {kind} value', op;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
                 WHERE a.attrelid = to_regclass(format('{g}.%I', v)) AND a.attname = col
                   AND a.attnum > 0 AND NOT a.attisdropped AND t.typname = '{typ}') THEN
    RAISE EXCEPTION 'narrow: %.% is no {kind} column of the view', v, col;
  END IF;
  IF val IS NULL THEN
    RETURN '{{}}'::text[];
  END IF;
  dc := CASE v {dates} END;
  IF since IS NOT NULL THEN win := win || format(' AND b.%I >= $2', dc); END IF;
  IF until IS NOT NULL THEN win := win || format(' AND b.%I <= $3', dc); END IF;
  IF within IS NOT NULL THEN win := win || ' AND b.handle = ANY($4)'; END IF;
  -- two steps: the candidates by the table's index, then the guarded view by handle with
  -- them as a parameter (a parameter is pushed below the view's barrier to its handle
  -- index; a sub-select would not be, and the view would be read whole)
  EXECUTE format('SELECT array_agg(b.handle) FROM {biz}.%1$I b WHERE b.%2$I %3$s $1%4$s',
                 v, col, op, win)
    INTO cand USING val, since, until, within;
  IF cand IS NULL THEN
    RETURN '{{}}'::text[];
  END IF;
  EXECUTE format('SELECT array_agg(g.handle) FROM {g}.%1$I g WHERE g.handle = ANY($1) '
                 'AND g.%2$I %3$s $2', v, col, op)
    INTO got USING cand, val;
  RETURN coalesce(got, '{{}}'::text[]);
END
$narrow$"""


def _mentions_ddl(g: str, biz: str) -> str:
    """``mentions(view, words)``: the handles of every copy the reader may read (the
    per-copy door view, ``comms_identity.door_rel``) whose text holds the words; over
    ``emails`` (one row per message) ``handle = ANY(mentions('emails', ...))`` keeps a
    message whose shown copy holds them."""
    from operating.pg import comms_search
    from operating.pg.comms_identity import door_rel
    parts = []
    for view in ("emails", "teams_messages"):
        when = VIEWS[view]
        match, _own = comms_search._side_pieces(view, biz, when, (), "",
                                                words_from="ontology.chunk_words w")
        match = (match.replace("%(q)s::tsquery", "_q").replace(f"%(cov_{view})s", "_cov")
                 .replace(f"%(mark_{view})s", "_mark"))
        # the old way below the sidecar's cover is read only when the table holds rows there
        match = match.replace(f"b.{when} < _cov", f"_old AND b.{when} < _cov")
        if "%(" in match:
            raise RuntimeError(f"mentions: a parameter of comms_search is not bound: {match}")
        parts.append(f"""
  ELSIF v = '{view}' THEN
    SELECT coalesce(s.covered_from, 'infinity'), coalesce(s.built_field_id, 0)
      INTO _cov, _mark FROM biz.comm_text_state s WHERE s.view = '{view}';
    _cov := coalesce(_cov, 'infinity'); _mark := coalesce(_mark, 0);
    _old := EXISTS (SELECT 1 FROM {biz}.{view} b WHERE b.{when} < _cov);
    SELECT array_agg(x.handle) INTO cand FROM (
      SELECT b.handle FROM {biz}.{view} b WHERE b.words @@ _q
      UNION {match}) x;
    SELECT array_agg(g.handle) INTO got FROM {door_rel(g, view)} g WHERE g.handle = ANY(cand);""")
    return f"""
CREATE OR REPLACE FUNCTION {g}.mentions(v text, _q tsquery)
RETURNS text[] LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $mentions$
#variable_conflict use_column
DECLARE got text[]; cand text[]; _cov timestamptz; _mark bigint; _old boolean;
BEGIN
  IF _q IS NULL THEN
    RETURN '{{}}'::text[];
  ELSIF v = 'attachments' THEN
    SELECT array_agg(x.handle) INTO cand FROM (
      SELECT b.handle FROM {biz}.attachments b WHERE b.words @@ _q
      UNION SELECT b.handle FROM ontology.chunk_words w
        JOIN ontology.text_chunks c ON c.chunk_id = w.chunk_id
        JOIN ontology.text_fields fd ON fd.field_id = c.field_id
        JOIN {biz}.attachments b ON b.object_ids[1] = fd.object_id
         AND b.handle = fd.version_handle
       WHERE w.words @@ _q AND fd.document_kind = 'attachment' AND fd.markings = '[]') x;
    SELECT array_agg(g.handle) INTO got FROM {g}.attachments g WHERE g.handle = ANY(cand);
{"".join(parts)}
  ELSE
    RAISE EXCEPTION 'mentions: % is not emails, teams_messages or attachments', v;
  END IF;
  RETURN coalesce(got, '{{}}'::text[]);
END
$mentions$"""


SIGNATURES = ("narrow(text, text, text, text, timestamptz, timestamptz, text[])",
              "narrow(text, text, text, text[], timestamptz, timestamptz, text[])",
              "mentions(text, tsquery)")


def statements(schema: str | None = None) -> list[str]:
    """The DDL for ``schema``'s guarded schema (``sql_views.guarded_schema``)."""
    from operating.pg import sql_views
    g, biz = sql_views.guarded_schema(schema), schema or bv.SCHEMA
    out = [_narrow_ddl(g, biz, array=False), _narrow_ddl(g, biz, array=True),
           _mentions_ddl(g, biz)]
    for sig in SIGNATURES:
        out += [f"ALTER FUNCTION {g}.{sig} OWNER TO {OWNER}",
                f"REVOKE ALL ON FUNCTION {g}.{sig} FROM PUBLIC",
                f"GRANT EXECUTE ON FUNCTION {g}.{sig} TO {sql_views.ROLE}"]
    return out


def install(write: Any, schema: str | None = None) -> bool:
    """Make (or replace) the functions in one transaction of the caller's. False, and
    nothing made, when ``OWNER`` or the model's role does not exist (``plx.sql`` then reads
    as before: ``ontology_tools_sql_narrow.present``)."""
    from operating.pg import sql_views
    roles = {r for (r,) in write.execute(
        "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
        ([OWNER, sql_views.ROLE],)).fetchall()}
    if roles != {OWNER, sql_views.ROLE}:
        return False
    for stmt in statements(schema):
        write.execute(stmt)
    return True


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.pg.sql_narrow")
    ap.add_argument("command", choices=("install",))
    ap.add_argument("--dsn")
    ap.add_argument("--schema")
    args = ap.parse_args(argv)
    import psycopg
    from operating.pg import config, sql_views
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as write:
        made = sql_views.short(write, lambda w: install(w, args.schema), "sql_narrow")
    if not made:
        print(f"not made: role {OWNER} or {sql_views.ROLE} is missing", file=sys.stderr)
        return 1
    print("made: " + ", ".join(SIGNATURES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
