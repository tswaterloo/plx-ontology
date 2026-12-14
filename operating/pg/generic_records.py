"""The generic door's tables (ARCH addendum 9 + part 2 s.14, DOOR v2): ``<biz>.records``, one
narrow row per current record of every type the comms tables do not own, and
``<biz>.record_links``, one row per live link between two such records, built inside
Postgres in bounded batches (no record is loaded into Python) and refreshed in place.

``records`` (one row per record; ``rid`` = the store's ``objects.row_no``):
  type, system, source (binding), handle, record_id, label, record_date (YYYY-MM-DD text),
  first_seen, changed_at, ``fields`` (jsonb: per property the value the schema's precedence
  ranks first, numbers as numbers, ``<field>_currency`` / ``<field>_unit`` beside a money or
  quantity value), and the permission columns decided at build:
  * ``access_class``: the record's (audience key, current versions' markings) pattern in
    ``access_classes``; a record of a system that is not a business system (citation scheme
    other than ``api``/``bc``/``mc``: SharePoint lists, Planner, records read out of mail)
    also carries ``FULL_KEY`` (a full reader's only, as plx.table shows such records to no
    staff reader);
  * a field whose first-ranked cell is marked beyond the record's own markings is withheld
    from a reader lacking that marking, never the record: ``fields`` holds every field,
    ``fields_open`` only the fields marked no more than the record, and ``col_class`` marks
    ``fields`` with the union of those cells' markings (``door.view_ddl``: a reader not
    holding it reads ``fields_open`` in its place, with ``fields`` in ``withheld``). Owner
    rule 2026-11-17: staff read every business record, finance and pii values withheld (a
    Sage vendor's balances are finance-marked cells: the vendor was hidden whole, 6.58M of
    the 8.03M Sage records, 2026-11-19); the label and record date are read from unmarked
    cells;
  * ``ver`` / ``biz``: the record's newest current version and whether its system is a
    business system. The people exclusion decides versions only up to its ``covered_ver``:
    the views serve a record of any other system only once ``ver`` is at or below it (the
    communications tables' rule; no decided set: none), so a record read out of mail an
    excluded person sent is never shown before the set decided it;
  * ``ai_ok``: false when any cell of the current version, the handle, binding or native
    key names Freightcom (the owner's no-AI rule; regex once here, never per query).
  The excluded people's own records (``ontology.people_excluded_objects``) are the
  owner's alone (``OWNER_KEY`` among their keys); no set built
  for the store = no record of a non-business system served at all.
  Never in the table: records whose source no longer holds them, PLX's own issued
  documents (``own_issued_documents``) and
  the types ``LEFT_OUT`` (mail, chat messages, calendar events, transcripts: the comms
  tables'; attachments and files: the documents').

``record_links``: (from_rid, link_type, to_rid, tier) for live links at a shown tier between
two records of ``records`` (no never-authority end); its ``access_class`` is the union of
both ends' patterns, the link's own markings and, when the link was learned from anything
but a business system or its from record (evidence handles), ``FULL_KEY``: one class test
says both ends and the link are the reader's. Its ``ver`` is the newest of both ends' and its
evidence's, ``biz`` only when both ends are and no such evidence exists, ``ev_ids`` the
evidence's records (lineage ``read_ids``: evidence of the people set makes the link the
owner's alone, ``OWNER_KEY``).

  python3 -m operating.pg.generic_records build [--schema S] [--workers N]
  python3 -m operating.pg.generic_records refresh [--schema S]
  python3 -m operating.pg.generic_records indexes [--schema S]   (any the live tables lack)
  python3 -m operating.pg.generic_records labels [--schema S]    (label the served rows again)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import re
import sys
import time
from typing import Any, Mapping, Sequence

from operating.crypto import cells as _cells
from operating.pg import access_classes as ac
from operating.chunking import headers
from operating.pg import business_views as bv
from operating.pg import comms_indexes
from operating.pg import generic_views as gv

ONT = "ontology"
BATCH = 50_000           # store rows (objects.row_no / link_rows.row_no) per statement
# Disk: a batch's temp tables take about 4 GB at 100k rows (8 workers took /data from 56 to
# 22 GB free, 11-18 7:20 PM ET); each batch first waits for the floor plus every worker's
# share free (``room``), and gives up, failing the build (the served tables kept), when it
# does not come back. The capture must never run short.
BATCH_GB = 3.0           # one worker's temp tables at BATCH rows, with headroom
ROOM_WAIT_SECONDS = 600.0
# A refresh that would drop at least this share of the served records (a rule change moved
# every record's version) builds the tables beside the served ones and swaps them in
# (``build``, parallel batches) instead of deleting and reading them again in place in one
# transaction; the refresh's output names it (``rebuilt``: the share and this number).
# 12-09 live: the last full build took 50 min (10.3M records, 25.5M links); the in-place
# path over a share this size had not been timed and its link step reads by index probes.
REBUILD_SHARE = 0.25
# the keys of a build's type choice (``type_choice``) kept in the served notes
CHOICE_KEYS = ("skip_types", "skip_mirrors", "skip_prefixes")
# The comms tables own these (operating.pg.business_comms and its successors), and the
# attachments and files are the documents' (search reads their text). Every other type is a
# record here: Teams chats and channels, channel messages, meeting objects and container
# members (no table of their own) are not a business system's, so a full reader's only
# (``FULL_KEY``) and served once the people exclusion decided their version.
LEFT_OUT = ("Email", "Attachment", "SharePointFile", "CalendarEvent", "MeetingTranscript",
            "TeamsChatMessage")
UNMARKED = "[]"
# ``records.fields``'s column class (``col_classes.marks``): the union of the markings of the
# record's cells marked beyond it, as one marking set (``ontology.store_ddl.MARKING_SETS``'
# spelling: sorted, quoted, no spaces), or nothing marked
COL_MARKS_SQL = (
    "CASE WHEN cardinality(COALESCE(f.col_marks, '{}'::text[])) = 0 THEN '{}'::jsonb ELSE "
    "jsonb_build_object('fields', (SELECT '[' || string_agg('\"' || m || '\"', ',' ORDER BY m) "
    "|| ']' FROM (SELECT DISTINCT jsonb_array_elements_text(x::jsonb) AS m FROM "
    "unnest(f.col_marks) x) q)) END")
# every link type of ``record_links`` by its index, one step per type (a loose scan)
LINK_TYPES_SQL = ("WITH RECURSIVE t(x) AS ((SELECT link_type FROM {s}.record_links ORDER BY 1 "
                  "LIMIT 1) UNION ALL SELECT (SELECT l.link_type FROM {s}.record_links l WHERE "
                  "l.link_type > t.x ORDER BY 1 LIMIT 1) FROM t WHERE t.x IS NOT NULL) "
                  "SELECT x FROM t WHERE x IS NOT NULL")
# the column a reader not holding a masked column's marking reads in its place
FALLBACK = {"fields": "fields_open"}

RECORDS_DDL = """CREATE TABLE {s}.{t} (
    rid bigint PRIMARY KEY, record_id text NOT NULL, type text NOT NULL, system text NOT NULL,
    source text NOT NULL, handle text NOT NULL, label text, record_date text,
    first_seen text, changed_at text, access_class integer NOT NULL,
    col_class integer NOT NULL DEFAULT 0, ai_ok boolean NOT NULL, link_ok boolean NOT NULL,
    fields jsonb NOT NULL, ver bigint NOT NULL, biz boolean NOT NULL,
    fields_open jsonb NOT NULL DEFAULT '{{}}')"""
LINKS_DDL = """CREATE TABLE {s}.{t} (
    from_rid bigint NOT NULL, link_type text NOT NULL, to_rid bigint NOT NULL,
    tier text NOT NULL, from_id text NOT NULL, from_type text NOT NULL, from_handle text,
    to_id text NOT NULL, to_type text NOT NULL, to_handle text, handle text NOT NULL UNIQUE,
    access_class integer NOT NULL, col_class integer NOT NULL DEFAULT 0,
    ai_ok boolean NOT NULL, ver bigint NOT NULL, biz boolean NOT NULL,
    ev_ids text[] NOT NULL DEFAULT '{{}}')"""
# the generic views' columns (``door.view_ddl`` adds handle and withheld)
RECORD_COLS = ("record_id", "type", "system", "source", "label", "record_date", "first_seen",
               "changed_at", "fields")
LINK_COLS = ("from_id", "from_type", "from_handle", "link_type", "to_id", "to_type",
             "to_handle", "tier")


def _lit(text: str) -> str:
    return gv._lit(text)


def _arr(values: Sequence[str]) -> str:
    return gv._arr(values)


def _removal_rules(o: str, now: str) -> tuple[str, str]:
    """Missing without any interval, and an active interval (joined as rm)."""
    at = f"{ONT}.sq_julianday({now})"
    since = f"COALESCE(rm.since, {o}.missing_from_source_since)"
    missing = (f"{o}.missing_from_source_since IS NOT NULL AND COALESCE({ONT}.sq_julianday("
               f"{o}.missing_from_source_since) <= {at}, true) AND NOT EXISTS (SELECT 1 FROM "
               f"{ONT}.object_removals rm WHERE rm.object_id = {o}.object_id)")
    active = (f"{since} IS NOT NULL AND COALESCE({ONT}.sq_julianday({since}) <= {at}, true) AND "
              f"(rm.until IS NULL OR COALESCE({ONT}.sq_julianday(rm.until) > {at}, true))")
    return missing, active


def removed_sql(o: str, now: str) -> str:
    """plx.table's removal rule (``ontology_tools_table._held``) at ``now``: a missing mark
    with no removal row, or a removal row in force; an unreadable time keeps it out."""
    missing, active = _removal_rules(o, now)
    return (f"(({missing}) OR EXISTS (SELECT 1 FROM {ONT}.object_removals rm "
            f"WHERE rm.object_id = {o}.object_id AND {active}))")


def _now() -> str:
    """The store's latest time (``ontology.store.LATEST_SQL``): a record its source no longer
    holds is out whenever its mark was set (the catalog's and the comms tables' rule)."""
    from ontology.store import LATEST_SQL
    return LATEST_SQL


def _stage(pg: Any, where: str, excluded_ready: bool) -> None:
    """``pg_temp.gr_b``: the records of ``where`` (over ``o``) that belong in ``records``,
    each with its newest current version, its class pattern and flags; ``gr_c``: per record
    and property the first-ranked cell."""
    business = _arr(bv.BUSINESS_SCHEMES)
    # no exclusion set for the store: records of non-business systems stay out (fail closed)
    item_ok = "true" if excluded_ready else "false"
    pg.execute("DROP TABLE IF EXISTS pg_temp.gr_b, pg_temp.gr_c, pg_temp.gr_f")
    pg.execute(
        "CREATE TEMP TABLE gr_b AS SELECT o.row_no AS rid, o.object_id, o.object_type, "
        "o.binding_id, o.first_recorded_at, v.ver, v.l1_handle, v.recorded_at, "
        f"(split_part(v.l1_handle, '://', 1) = ANY({business})) AS biz, "
        "(SELECT array_agg(k ORDER BY k) FROM unnest("
        f"CASE WHEN split_part(v.l1_handle, '://', 1) = ANY({business}) THEN "
        f"ARRAY[o.audience_key] ELSE ARRAY[o.audience_key, {_lit(ac.FULL_KEY)}] END "
        # a record of the people set: the owner's alone
        f"|| CASE WHEN EXISTS (SELECT 1 FROM {ONT}.people_excluded_objects peo WHERE "
        f"peo.object_id = o.object_id) THEN ARRAY[{_lit(ac.OWNER_KEY)}] ELSE '{{}}'::text[] "
        "END) k) AS keys, "
        f"ARRAY(SELECT DISTINCT w.markings FROM {ONT}.object_versions w WHERE w.object_id = "
        "o.object_id AND w.superseded_at IS NULL ORDER BY 1) AS marks, "
        f"NOT (COALESCE(v.lineage, '') = ANY({_arr(bv.NEVER_AUTHORITY_LINEAGES)})) AS link_ok, "
        "true AS ai_ok "
        f"FROM {ONT}.objects o CROSS JOIN LATERAL (SELECT * FROM {ONT}.object_versions v "
        "WHERE v.object_id = o.object_id AND v.superseded_at IS NULL ORDER BY v.ver DESC "
        f"LIMIT 1) v WHERE ({where}) AND NOT (o.object_type = ANY({_arr(LEFT_OUT)})) "
        f"AND NOT {removed_sql('o', _now())} "
        f"AND NOT EXISTS (SELECT 1 FROM {ONT}.own_issued_documents oi WHERE "
        "oi.object_id = o.object_id) "
        f"AND (split_part(v.l1_handle, '://', 1) = ANY({business}) OR {item_ok})")
    pg.execute(
        "CREATE TEMP TABLE gr_c AS SELECT DISTINCT ON (b.rid, f.property) b.rid, f.property, "
        "c.value, c.value_num, c.currency, k.unit, k.value_type, k.markings, "
        # a cell marked as the record itself is no more than the record's class
        f"(k.markings = {_lit(UNMARKED)} OR k.markings = ANY(b.marks)) AS free "
        f"FROM gr_b b JOIN {ONT}.value_sources s ON s.ver = b.ver AND s.superseded_at IS NULL "
        f"JOIN {_cells.relation(f'{ONT}.value_cells')} c ON c.src = s.src JOIN {ONT}.value_fields f ON "
        f"f.field = c.field JOIN {ONT}.value_kinds k ON k.kind = c.kind "
        "ORDER BY b.rid, f.property, k.authority_rank NULLS LAST, c.field, c.value")
    nums = _arr(gv.NUMERIC_KINDS)
    pg.execute(
        "CREATE TEMP TABLE gr_f AS SELECT rid, "
        "jsonb_object_agg(property, CASE WHEN value_type = ANY(" + nums + ") AND value_num "
        "IS NOT NULL THEN to_jsonb(value_num) ELSE to_jsonb(value) END) "
        "|| COALESCE(jsonb_object_agg(property || '_currency', currency) FILTER (WHERE "
        "currency IS NOT NULL), '{}') || COALESCE(jsonb_object_agg(property || '_unit', "
        "unit) FILTER (WHERE unit IS NOT NULL), '{}') AS fields, "
        # the fields a reader of the record reads whatever else it holds (``fields_open``)
        "COALESCE(jsonb_object_agg(property, CASE WHEN value_type = ANY(" + nums + ") AND "
        "value_num IS NOT NULL THEN to_jsonb(value_num) ELSE to_jsonb(value) END) FILTER "
        "(WHERE free), '{}') || COALESCE(jsonb_object_agg(property || '_currency', currency) "
        "FILTER (WHERE free AND currency IS NOT NULL), '{}') || COALESCE(jsonb_object_agg("
        "property || '_unit', unit) FILTER (WHERE free AND unit IS NOT NULL), '{}') "
        "AS fields_open, "
        "jsonb_object_agg(property, markings) FILTER (WHERE NOT free) AS field_marks, "
        "ARRAY(SELECT DISTINCT m FROM unnest(array_agg(markings) FILTER (WHERE NOT free)) m "
        "ORDER BY 1) AS col_marks FROM gr_c GROUP BY rid")
    pg.execute("CREATE INDEX ON gr_c (rid)")
    pg.execute("ANALYZE gr_b")
    pg.execute("ANALYZE gr_c")
    pg.execute("ANALYZE gr_f")


DAY = ("CASE WHEN c.value ~ '^[12][0-9]{3}-[01][0-9]-[0-3][0-9]' THEN left(c.value, 10) "
       "WHEN c.value ~ '^[12][0-9]{3}[01][0-9][0-3][0-9]$' THEN substr(c.value, 1, 4) "
       "|| '-' || substr(c.value, 5, 2) || '-' || substr(c.value, 7, 2) END")


# A value that is not a name never becomes a label (11-21: "tbd", "NA", a lone quote, a date
# read as a title). By shape, in three strengths by where the text came from:
# * true junk (``junk_sql``): empty, no letter or digit, a generic placeholder; applies to
#   every source, identifiers included (the label column's own clearing uses only this);
# * a display field (``display_valid_sql``): also under two characters; a date is allowed
#   (a record's own number may read as one: SO "17-06-2025", PO "12/11/2018");
# * free text (title, name, a list item's JSON Title; ``free_valid_sql``): also a date.
# A record's own identifier is its name whatever it looks like (lot "09/08/22", CAS
# "9005-65-6") and a one-character code ("X", "9") is kept (11-21 review).
PLACEHOLDERS = ("tbd", "tba", "tbc", "n/a", "na", "n.a.", "none", "null", "nil", "unknown",
                "unspecified", "undefined", "not applicable", "no data", "missing")
_MONTH = ("(jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|"
          "sep(t(ember)?)?|oct(ober)?|nov(ember)?|dec(ember)?)")
_DATE_SHAPES = ("^[0-9]{4}[-/.][0-9]{1,2}[-/.][0-9]{1,2}([T ][0-9:.+Z-]*)?$",
                "^[0-9]{1,2}[-/.][0-9]{1,2}[-/.][0-9]{2,4}$",
                f"^{_MONTH}[.]? [0-9]{{1,2}},? [0-9]{{2,4}}$")


def junk_sql(e: str) -> str:
    """SQL: whether text ``e`` is true junk: empty, no letter or digit, a placeholder, or
    numerically zero ("0", "00.0": unset; 107k live RelSageApIbd ``transnbr`` = 0 rows, whose
    ``cntbtch`` holds the real batch, so the record's next label field names it)."""
    return (f"(btrim({e}) = '' OR {e} !~ '[[:alnum:]]' OR lower(btrim({e})) = "
            f"ANY({_arr(PLACEHOLDERS)}) OR btrim({e}) ~ '^0+([.]0+)?$')")


def _date_sql(e: str) -> str:
    return "(" + " OR ".join(f"lower(btrim({e})) ~ {_lit(d.lower())}" for d in _DATE_SHAPES) + ")"


def valid_sql(e: str) -> str:
    """SQL: ``e`` trimmed, NULL when it is true junk (an identifier's rule)."""
    return f"(CASE WHEN NOT {junk_sql(e)} THEN btrim({e}) END)"


def display_valid_sql(e: str) -> str:
    return f"(CASE WHEN NOT {junk_sql(e)} AND length(btrim({e})) >= 2 THEN btrim({e}) END)"


def free_valid_sql(e: str) -> str:
    return (f"(CASE WHEN NOT {junk_sql(e)} AND length(btrim({e})) >= 2 AND NOT {_date_sql(e)} "
            f"THEN btrim({e}) END)")


def _first_unmarked(col: str, expr: str, cond: str) -> str:
    """``expr`` over the record's first-ranked unmarked cell of the first of the catalog's
    ``col`` fields (in their declared order) that has one meeting ``cond``."""
    return (f"(SELECT {expr} FROM gr_c c WHERE c.rid = b.rid AND c.free "
            f"AND c.value IS NOT NULL AND c.property = ANY(rt.{col}) AND "
            f"{cond} ORDER BY array_position(rt.{col}, c.property) LIMIT 1)")


def _insert(pg: Any, schema: str, table: str) -> int:
    """Classes for the staged patterns, then the staged rows into ``<schema>.<table>``."""
    # the record's class is its own markings; a field marked beyond them marks the column
    # (``fields``: the union of those cells' markings, one marking set), so a reader lacking
    # it reads the record with ``fields_open`` in its place
    pg.execute("DROP TABLE IF EXISTS pg_temp.gr_k")
    pg.execute("CREATE TEMP TABLE gr_k AS SELECT b.rid, b.keys, ARRAY(SELECT DISTINCT m FROM "
               f"unnest(b.marks || ARRAY[{_lit(UNMARKED)}]) m ORDER BY 1) AS marks, "
               f"{COL_MARKS_SQL} AS cms FROM gr_b b LEFT JOIN gr_f f ON f.rid = b.rid")
    with pg.transaction():   # short: a build's parallel batches only wait on the ids
        ac.assign(pg, schema, "SELECT keys, marks FROM gr_k")
        ac.assign_cols(pg, schema, "SELECT DISTINCT cms FROM gr_k")
    label = _first_unmarked("label_fields", display_valid_sql("c.value"),
                            f"{display_valid_sql('c.value')} IS NOT NULL")
    record_date = _first_unmarked("date_fields", DAY, f"({DAY}) IS NOT NULL")
    cur = pg.execute(
        f"INSERT INTO {schema}.{table} (rid, record_id, type, system, source, handle, label, "
        "record_date, first_seen, changed_at, access_class, col_class, ai_ok, link_ok, "
        "fields, fields_open, ver, biz) SELECT b.rid, b.object_id, b.object_type, "
        f"{gv.system_sql('b.binding_id')}, b.binding_id, b.l1_handle, {label}, "
        f"{record_date}, b.first_recorded_at, b.recorded_at, k.id, cc.id, "
        "b.ai_ok, b.link_ok, COALESCE(f.fields, '{}'), "
        "COALESCE(f.fields_open, '{}'), b.ver, b.biz "
        f"FROM gr_b b JOIN gr_k gk ON gk.rid = b.rid JOIN {schema}.access_classes k ON "
        "k.audience_keys = gk.keys AND k.rec_marks = gk.marks AND k.doc_marks = '{}' AND "
        f"NOT k.blocked JOIN {schema}.col_classes cc ON cc.marks = gk.cms AND "
        "cc.needs = '{}'::jsonb LEFT JOIN gr_f f ON f.rid = b.rid "
        f"LEFT JOIN {schema}.record_types rt ON rt.type = b.object_type")
    _labels(pg, schema, table, "r.rid IN (SELECT rid FROM gr_b)")
    return cur.rowcount


# A record no display field names (``record_types.label_fields`` empty, or none of them
# holding a value: 1.64M of 10.3M live on 11-21, mostly lines) is labelled by its own title
# or name field as any reader of the record reads it (``fields_open``: 4,490 live, e.g.
# expense receipts), else by the Title of a field holding its columns as one JSON object
# (a SharePoint list item's ``fields``), else by its first current, unmarked business
# identifier with the kind's word ("PO5267", "Lot 390373", "Tracking 1Z..."), so
# ``label ILIKE`` and plx.search's records leg find it by its name or number.
# Never a technical identifier (``chunking.headers.TECHNICAL``: FileMaker row ids, BC
# system ids, hashes: 11-21 review, 5,669 FileMaker POs would have read "5292" for PO5267),
# and a carrier's reference (a tracking number) only when nothing else names the record.
CARRIER_KINDS = ("tracking_number",)
_ID_WORDS = "CASE i.identifier_kind " + " ".join(
    f"WHEN {_lit(k)} THEN {_lit(w)}" for k, w in sorted(headers._LABELS.items())) + " END"
_ID_LABEL = (
    "(SELECT CASE WHEN w.word IS NULL THEN w.raw WHEN w.word !~ ' ' AND w.raw ~* ('^' || "
    "w.word || '[-#[:space:]]?[0-9]') THEN w.raw ELSE w.word || ' ' || w.raw END FROM ("
    f"SELECT btrim(i.raw) AS raw, {_ID_WORDS} AS word FROM {ONT}.identifiers i WHERE "
    "i.object_id = r.record_id AND i.superseded_at IS NULL AND "
    f"i.markings = {_lit(UNMARKED)} AND {valid_sql('i.raw')} IS NOT NULL AND NOT "
    f"(i.identifier_kind = ANY({_arr(sorted(headers.TECHNICAL))})) ORDER BY "
    f"(i.identifier_kind = ANY({_arr(CARRIER_KINDS)})), (i.role = 'primary') DESC, "
    "i.identifier_kind, i.normalized LIMIT 1) w)")
# a title that is only a number (a list's date column exported as an Excel serial) names
# nothing
_TITLE = free_valid_sql("COALESCE(x.j->>'Title', x.j->>'title')")
_JSON_TITLE = (
    f"(SELECT {_TITLE} FROM "
    "jsonb_each(r.fields_open) e(k, v) CROSS JOIN LATERAL (SELECT CASE WHEN "
    "jsonb_typeof(e.v) = 'string' AND left(ltrim(e.v #>> '{}'), 1) = '{' AND "
    "pg_input_is_valid(e.v #>> '{}', 'jsonb') THEN (e.v #>> '{}')::jsonb WHEN "
    "jsonb_typeof(e.v) = 'object' THEN e.v END AS j) x WHERE jsonb_typeof(x.j) = 'object' "
    f"AND {_TITLE} IS NOT NULL AND {_TITLE} !~ '^[0-9]+([.][0-9]+)?$' ORDER BY e.k LIMIT 1)")
# A Sage shipment or receipt header is named by its own number ("Shipment SHI0001",
# "Receipt RCP0042"; live 11-21: 86,129 Shipment and 6,517 Receipt records, none labelled):
# the type's number property (live names: ``fields_open`` sage_shipment_number /
# sage_receipt_number).
NUMBER_FIELDS = {"Shipment": ("sage_shipment_number", "Shipment"),
                 "Receipt": ("sage_receipt_number", "Receipt")}


def _own_number() -> str:
    arms = []
    for typ, (col, word) in sorted(NUMBER_FIELDS.items()):
        n = valid_sql(f"r.fields_open->>{_lit(col)}")
        arms.append(f"WHEN {_lit(typ)} THEN (CASE WHEN {n} IS NULL THEN NULL WHEN {n} ~* "
                    f"{_lit('^' + word)} THEN {n} ELSE {_lit(word + ' ')} || {n} END)")
    return "(CASE r.type " + " ".join(arms) + " END)"


def _fallback_label_sql() -> str:
    """Last-resort human-readable label for core business records whose primary number
    field is empty or junk (e.g. a FileMaker ``SalesOrder`` lacking ``order_number`` that
    still holds ``customer_po``, ``fm_id``, or ``order_date``/``required_date``), so no
    business record renders as ``SalesOrder None``."""
    so_po = display_valid_sql("r.fields_open->>'customer_po'")
    so_ref = display_valid_sql("r.fields_open->>'fm_reference'")
    so_fmid = valid_sql("r.fields_open->>'fm_id'")
    so_date = (
        "CASE WHEN COALESCE(r.fields_open->>'order_date', r.fields_open->>'required_date', '') "
        "~ '^[12][0-9]{3}-[01][0-9]-[0-3][0-9]' THEN 'Sales Order ' || "
        "left(COALESCE(r.fields_open->>'order_date', r.fields_open->>'required_date'), 10) END"
    )
    so_arm = (
        f"COALESCE(CASE WHEN {so_po} IS NOT NULL THEN 'Sales Order ' || {so_po} END, "
        f"{so_ref}, "
        f"CASE WHEN {so_fmid} IS NOT NULL THEN 'SO-FM-' || {so_fmid} END, "
        f"{so_date})"
    )
    po_alt = f"COALESCE({display_valid_sql('r.fields_open->>\'fm_po_number\'')}, " \
             f"{display_valid_sql('r.fields_open->>\'sage_po_number\'')})"
    po_fmid = valid_sql("r.fields_open->>'fm_generated_po_id'")
    po_date = (
        "CASE WHEN COALESCE(r.fields_open->>'order_date', '') "
        "~ '^[12][0-9]{3}-[01][0-9]-[0-3][0-9]' THEN 'Purchase Order ' || "
        "left(r.fields_open->>'order_date', 10) END"
    )
    po_arm = (
        f"COALESCE({po_alt}, "
        f"CASE WHEN {po_fmid} IS NOT NULL THEN 'PO-FM-' || {po_fmid} END, "
        f"{po_date})"
    )
    b_lot = f"COALESCE({display_valid_sql('r.fields_open->>\'lot_number\'')}, " \
            f"{display_valid_sql('r.fields_open->>\'fm_batch_number\'')})"
    b_arm = f"(CASE WHEN {b_lot} IS NULL THEN NULL WHEN {b_lot} ~* '^lot\\b' THEN {b_lot} ELSE 'Lot ' || {b_lot} END)"
    p_erp = display_valid_sql("r.fields_open->>'erp_code'")
    p_ext = display_valid_sql("r.fields_open->>'external_id'")
    p_fmid = valid_sql("r.fields_open->>'fm_id'")
    p_arm = (
        f"COALESCE({p_erp}, "
        f"CASE WHEN {p_ext} IS NOT NULL THEN 'Product ' || {p_ext} END, "
        f"CASE WHEN {p_fmid} IS NOT NULL THEN 'Product FM-' || {p_fmid} END)"
    )
    sup_email = f"COALESCE({display_valid_sql('r.fields_open->>\'rep_email\'')}, " \
                f"{display_valid_sql('r.fields_open->>\'csr_email\'')})"
    return (
        f"(CASE r.type WHEN 'SalesOrder' THEN {so_arm} "
        f"WHEN 'PurchaseOrder' THEN {po_arm} "
        f"WHEN 'Batch' THEN {b_arm} "
        f"WHEN 'Product' THEN {p_arm} "
        f"WHEN 'Supplier' THEN {sup_email} END)"
    )


def fallback_record_label(record_type: str, label: Any, fields: Any) -> Optional[str]:
    """Pure-Python equivalent of ``_fallback_label_sql`` for display paths reading a
    record whose ``biz.records.label`` has not yet been relabelled."""
    text = str(label or "").strip()
    if text and text.lower() not in PLACEHOLDERS:
        return text
    if not isinstance(fields, Mapping):
        return None

    def _clean(key: str, min_len: int = 2) -> Optional[str]:
        val = str(fields.get(key) or "").strip()
        if not val or len(val) < min_len:
            return None
        if val.lower() in PLACEHOLDERS or not re.search(r"[A-Za-z0-9]", val):
            return None
        if re.fullmatch(r"0+(?:\.0+)?", val):
            return None
        return val

    def _iso_day(*keys: str) -> Optional[str]:
        for k in keys:
            val = str(fields.get(k) or "").strip()
            if re.match(r"^[12][0-9]{3}-[01][0-9]-[0-3][0-9]", val):
                return val[:10]
        return None

    if record_type == "SalesOrder":
        if cpo := _clean("customer_po"):
            return f"Sales Order {cpo}"
        if ref := _clean("fm_reference"):
            return ref
        if fid := _clean("fm_id", min_len=1):
            return f"SO-FM-{fid}"
        if day := _iso_day("order_date", "required_date"):
            return f"Sales Order {day}"
    elif record_type == "PurchaseOrder":
        if alt := (_clean("fm_po_number") or _clean("sage_po_number")):
            return alt
        if fid := _clean("fm_generated_po_id", min_len=1):
            return f"PO-FM-{fid}"
        if day := _iso_day("order_date"):
            return f"Purchase Order {day}"
    elif record_type == "Batch":
        if lot := (_clean("lot_number") or _clean("fm_batch_number")):
            return lot if re.match(r"^lot\b", lot, re.I) else f"Lot {lot}"
    elif record_type == "Product":
        if erp := _clean("erp_code"):
            return erp
        if ext := _clean("external_id"):
            return f"Product {ext}"
        if fid := _clean("fm_id", min_len=1):
            return f"Product FM-{fid}"
    elif record_type == "Supplier":
        if email := (_clean("rep_email") or _clean("csr_email")):
            return email
    return None


_OWN_TITLE = free_valid_sql("r.fields_open->>'title'")
_OWN_NAME = free_valid_sql("r.fields_open->>'name'")
# the record's display fields as the catalog declares them (``record_types.label_fields``,
# in order), the first holding a name: what a build writes, read again from ``fields_open``
_DISPLAY = (f"(SELECT {display_valid_sql('r.fields_open->>u.p')} FROM @SCHEMA@.record_types rt "
            "CROSS JOIN LATERAL unnest(rt.label_fields) WITH ORDINALITY u(p, n) WHERE "
            f"rt.type = r.type AND {display_valid_sql('r.fields_open->>u.p')} IS NOT NULL "
            "ORDER BY u.n LIMIT 1)")
LABEL_SQL = (f"COALESCE({_OWN_TITLE}, {_OWN_NAME}, {_DISPLAY}, {_JSON_TITLE}, "
             f"{_own_number()}, {_ID_LABEL}, {_fallback_label_sql()})")


def _labels(pg: Any, schema: str, table: str, where: str) -> int:
    """Label the rows of ``where`` (over ``r``) that have none (``LABEL_SQL``, read once
    per row)."""
    return pg.execute(f"UPDATE {schema}.{table} t SET label = x.l FROM (SELECT r.rid, "
                      f"{LABEL_SQL.replace('@SCHEMA@', schema)} AS l FROM {schema}.{table} r WHERE ({where}) AND "
                      "r.label IS NULL) x WHERE t.rid = x.rid AND x.l IS NOT NULL").rowcount


def relabel(dsn: str, schema: str | None = None, *, step: int = BATCH) -> dict[str, int]:
    """The served rows with no label labelled as a build labels them now (``_labels``), in
    place: one short transaction per ``step`` rows of ``rid`` (row locks only; the refresh
    goes on). A padded label is left as it is (11-21 live: 6.85M rows, a rewrite of most of
    the table): a build or refresh writes the row trimmed."""
    import psycopg
    s = schema or bv.SCHEMA
    out = {"cleared": 0, "labelled": 0}
    with psycopg.connect(dsn, autocommit=True) as pg:
        _session(pg)
        lo, hi = pg.execute(f"SELECT coalesce(min(rid), 0), coalesce(max(rid), -1) FROM "
                            f"{s}.records").fetchone()
        from operating.pg import wal_budget
        budget = wal_budget.Budget.for_conn(pg, job="records_relabel")
        longest = wal_budget.max_wait_seconds()
        for start in range(lo, hi + 1, step):
            budget.wait(max_seconds=longest)   # between the steps' transactions
            with pg.transaction():
                out["cleared"] += pg.execute(
                    f"UPDATE {s}.records SET label = NULL WHERE rid >= {int(start)} AND rid < "
                    f"{int(start + step)} AND label IS NOT NULL AND ({junk_sql('label')} OR "
                    f"(type = 'SharePointListItem' AND {_date_sql('label')}))").rowcount
                out["labelled"] += _labels(pg, s, "records", f"r.rid >= {int(start)} AND "
                                           f"r.rid < {int(start + step)}")
    return out


from operating import record_evidence as _rev

CONTRADICTORY_LEAD_PO_SQL = _rev.contradictory_lead_link_sql("l", "f", "t")


def _link_insert(pg: Any, schema: str, records: str, table: str, where: str, *,
                 unique: bool = True) -> int:
    """Live links of ``where`` (over ``l``, ``ontology.link_rows``; it may name the ends
    ``f``/``t``) between two rows of ``records`` (a relation, schema-qualified), into
    ``table`` (schema-qualified), each with its class (both ends, its markings, mail
    evidence), its version and its evidence records. ``unique``: ``table`` holds the link
    handle's unique index (a served or new table: a handle already there is kept); a
    refresh's staging table has none (``refresh`` picks one row per link when it applies).

    Evidence (``evidence_handles``) other than a business system's or the from record's
    own handle (mail, Teams, SharePoint, Planner...) makes the link a full reader's only
    (``FULL_KEY``) and not a business link (``biz`` false: the views serve it only once the
    people exclusion decided its newest version, ``ver``); its records are the link's
    ``ev_ids`` (``lineage.read_ids``: the exclusion makes the link the owner's alone,
    ``door.exclude``). A link with evidence from an excluded person's record is the
    owner's alone (``OWNER_KEY``); one with evidence the store cannot name as a record
    (undecidable) is left out (fail closed); a page or
    attachment handle names its message's or file's record (live sample 2026-11-18, read
    only: 0 of 14,771 such evidence handles unnamed so; 434 without the fragment rule)."""
    business = _arr(bv.BUSINESS_SCHEMES)
    ev = f"COALESCE(l.evidence_handles, {ONT}.link_text(l.evidence_id, l.slots, 1, l.ek))"
    handles = (f"json_array_elements_text(CASE WHEN {ev} IS NULL OR {ev} = '' THEN "
               f"'[]'::json ELSE ({ev})::json END) h(x)")
    evidence = (
        "SELECT count(h.x) AS n, count(h.x) FILTER (WHERE ov.object_id IS NULL) AS lost, "
        "COALESCE(array_agg(DISTINCT ov.object_id ORDER BY ov.object_id) FILTER (WHERE "
        "ov.object_id IS NOT NULL), '{}'::text[]) AS ids, max(ov.ver) AS ver "
        # a page or attachment of a message or file (``...#page=1``) is its record's
        f"FROM {handles} LEFT JOIN {ONT}.object_versions ov ON ov.l1_handle IN (h.x, "
        "split_part(h.x, '#', 1)) "
        f"WHERE split_part(h.x, '://', 1) <> ALL({business}) AND h.x <> f.handle")
    pg.execute("DROP TABLE IF EXISTS pg_temp.gr_l")
    pg.execute(
        "CREATE TEMP TABLE gr_l AS SELECT f.rid AS from_rid, l.link_type, t.rid AS to_rid, "
        "l.tier, f.record_id AS from_id, f.type AS from_type, f.handle AS from_handle, "
        "t.record_id AS to_id, t.type AS to_type, t.handle AS to_handle, "
        "f.ai_ok AND t.ai_ok AS ai_ok, ARRAY(SELECT DISTINCT k FROM unnest(fc.audience_keys "
        "|| tc.audience_keys || CASE WHEN e.n > 0 THEN "
        f"ARRAY[{_lit(ac.FULL_KEY)}] ELSE '{{}}'::text[] END "
        # evidence from the people set: the owner's alone
        f"|| CASE WHEN EXISTS (SELECT 1 FROM unnest(e.ids) i JOIN {ONT}.people_excluded_objects "
        f"peo ON peo.object_id = i) THEN ARRAY[{_lit(ac.OWNER_KEY)}] ELSE '{{}}'::text[] END) k "
        "ORDER BY 1) AS keys, ARRAY(SELECT DISTINCT m FROM unnest(fc.rec_marks || "
        "tc.rec_marks || ARRAY[l.markings]) m ORDER BY 1) AS marks, "
        "greatest(f.ver, t.ver, COALESCE(e.ver, 0)) AS ver, "
        "f.biz AND t.biz AND e.n = 0 AS biz, e.ids AS ev_ids "
        f"FROM {ONT}.link_rows l JOIN {records} f ON f.record_id = l.from_object "
        f"JOIN {records} t ON t.record_id = l.to_object "
        f"JOIN {schema}.access_classes fc ON fc.id = f.access_class "
        f"JOIN {schema}.access_classes tc ON tc.id = t.access_class "
        f"CROSS JOIN LATERAL ({evidence}) e "
        f"WHERE ({where}) AND l.superseded_at IS NULL AND l.tier = ANY({_arr(gv.LINK_TIERS)}) "
        f"AND f.link_ok AND t.link_ok AND e.lost = 0 AND NOT {CONTRADICTORY_LEAD_PO_SQL}")
    with pg.transaction():
        ac.assign(pg, schema, "SELECT keys, marks FROM gr_l")
    return pg.execute(
        f"INSERT INTO {table} (from_rid, link_type, to_rid, tier, from_id, from_type, "
        "from_handle, to_id, to_type, to_handle, handle, access_class, col_class, ai_ok, ver, "
        "biz, ev_ids) "
        "SELECT DISTINCT ON (g.from_rid, g.link_type, g.to_rid) g.from_rid, g.link_type, "
        "g.to_rid, g.tier, g.from_id, g.from_type, "
        "g.from_handle, g.to_id, g.to_type, g.to_handle, 'link:' || g.from_rid || '/' || "
        "g.link_type || '/' || g.to_rid, k.id, 0, g.ai_ok, g.ver, g.biz, g.ev_ids "
        f"FROM gr_l g JOIN {schema}.access_classes k ON k.audience_keys = g.keys AND "
        "k.rec_marks = g.marks AND k.doc_marks = '{}' AND NOT k.blocked "
        # one row per (from, link type, to): the best tier's link row (its own class)
        "ORDER BY g.from_rid, g.link_type, g.to_rid, array_position("
        f"{_arr(gv.LINK_TIERS)}, g.tier), k.id"
        + (" ON CONFLICT (handle) DO NOTHING" if unique else "")).rowcount


def excluded_ready(pg: Any) -> bool:
    """Whether the store's people-exclusion set is built (its state row says so)."""
    try:
        row = pg.execute(f"SELECT exclusion FROM {ONT}.people_excluded_state").fetchone()
    except Exception:  # noqa: BLE001 - no state table: no set
        return False
    return bool(row and row[0])


def _marks(pg: Any) -> dict[str, int]:
    ver, link, row = pg.execute(
        f"SELECT (SELECT max(ver) FROM {ONT}.object_versions), (SELECT max(row_no) FROM "
        f"{ONT}.link_rows), (SELECT max(row_no) FROM {ONT}.objects)").fetchone()
    return {"ver": int(ver or 0), "link": int(link or 0), "row": int(row or 0)}


def min_free_bytes() -> int:
    """The one disk floor (``operating.disk_budget``) in bytes, never a second number."""
    from operating import disk_budget
    return int(disk_budget.floor_gb() * 1024 ** 3)


def room(pg: Any, workers: int, *, wait: float = ROOM_WAIT_SECONDS,
         sleep: Any = None, free: Any = None, wal: bool = True) -> int:
    """Before a batch: wait until the database's disk has the floor plus ``workers``
    batches' temp tables free; still short after ``wait`` seconds (or its free space
    unreadable): raise (the batch's transaction never starts; a build keeps the served
    tables). ``wal``: also wait for the WAL budget (``wal_budget``, up to
    ``PLX_WAL_MAX_WAIT_S``); the in-place refresh (the delta) passes False. Return
    how many whole batches fit above the floor at this check, not a reservation."""
    import time as _time
    from operating.pg import business_comms
    sleep = sleep or _time.sleep
    if wal:
        from operating.pg import wal_budget
        wal_budget.Budget.for_conn(pg, job="records_build", check_seconds=0).wait(
            max_seconds=wal_budget.max_wait_seconds(), sleep=sleep)
    free = free or business_comms.free_bytes
    path = business_comms.disk_path(pg)
    floor = min_free_bytes()
    batch_bytes = int(BATCH_GB * 1024 ** 3)
    need = floor + max(1, workers) * batch_bytes
    deadline = _time.monotonic() + wait
    while True:
        try:
            have = free(path)
        except OSError as exc:
            raise RuntimeError(f"records: the free space of {path} cannot be read "
                               f"({exc}); stopped") from exc
        if have >= need:
            return (have - floor) // batch_bytes
        if _time.monotonic() >= deadline:
            gb = 1024 ** 3
            raise RuntimeError(f"records: {have / gb:.1f} GB free on {path}, below the "
                               f"{need / gb:.0f} GB a batch needs (the disk budget's "
                               f"floor + {max(1, workers)} batches); stopped")
        sleep(15)


def _batches(dsn: str, statements: Sequence[Any], workers: int, setup: Any) -> int:
    """Run ``statements`` (callables taking a connection, each its own transaction) on
    ``workers`` connections; the first failure stops the build."""
    import psycopg
    total = 0

    def run(chunk: Sequence[Any]) -> int:
        n = 0
        with psycopg.connect(dsn, autocommit=True) as pg:
            setup(pg)
            for step in chunk:
                n += step(pg)
        return n

    if not statements:
        return 0
    parts = [p for p in (statements[i::workers] for i in range(max(1, workers))) if p]
    with cf.ThreadPoolExecutor(max_workers=len(parts)) as pool:
        for got in pool.map(run, parts):
            total += got
    return total


def _session(pg: Any) -> None:
    pg.execute("SET work_mem = '256MB'")
    pg.execute("SET search_path = ontology, public")


def covered_types() -> list[str]:
    """The types a business table holds one row per record of (its first read type,
    ``business_views.View.reads[0]``: the curated tables' and the communications tables'):
    ``build(uncovered=True)`` leaves them out, with the raw relational mirrors (``Rel...``),
    for a first build that must stay small (disk); a full build holds every type. A type a
    curated table only reads from (shipments for an order's status, a supplier's
    confirmation for a PO's promise) is not one: its records are in ``records``."""
    return sorted({v.reads[0] for v in bv.VIEWS.values()
                   if v.reads and getattr(v, "covers", True)})


def comms_types() -> list[str]:
    """The types a communications table holds one row per record of (``View.fill``)."""
    return sorted({v.reads[0] for v in bv.VIEWS.values()
                   if v.reads and getattr(v, "fill", None) and getattr(v, "covers", True)})


def type_choice(uncovered: bool, mirrors: bool,
                skip_prefixes: Sequence[str] = (), business: bool = False) -> dict[str, Any]:
    """A build's type choice (kept in its notes: the refresh follows the same types).
    ``skip_prefixes``: type name prefixes left out besides (``RelSage``: Sage's 7.5M mirror
    records, too many for the disk free at the time). A prefix is letters and digits only.
    ``business`` with ``uncovered``: the curated tables' own types too (each system's copy
    its own record, with that system's own words: a curated row folds the copies into one
    status by rule, so "open in BC" by BC's own word was read nowhere), only the
    communications tables' types left out."""
    bad = [p for p in skip_prefixes if not (isinstance(p, str) and p.isalnum())]
    if bad:
        raise ValueError(f"a type prefix is letters and digits only: {bad!r}")
    skip = (comms_types() if business else covered_types()) if uncovered else []
    return {"skip_types": skip,
            "skip_mirrors": bool(uncovered) and not mirrors,
            "skip_prefixes": sorted(set(skip_prefixes))}


def types_sql(notes: Mapping[str, Any]) -> str:
    """The record filter (over ``o``) of a build's type choice (its ``notes``)."""
    skip = list(notes.get("skip_types") or ())
    out = f"NOT (o.object_type = ANY({_arr(skip)}))" if skip else "true"
    if notes.get("skip_mirrors"):
        out += " AND o.object_type NOT LIKE 'Rel%'"
    for prefix in notes.get("skip_prefixes") or ():
        if not (isinstance(prefix, str) and prefix.isalnum()):
            return "false"   # a choice not made here: no record (fail closed)
        out += f" AND o.object_type NOT LIKE '{prefix}%'"
    return out


def narrowed(served: Mapping[str, Any], choice: Mapping[str, Any]) -> list[str]:
    """What a build's type choice (``type_choice``) leaves out that the served build's
    (its kept ``notes``) held: types, ``Rel*`` (the mirrors) or ``<prefix>*``. A rebuild
    that narrows the served records takes those types out of plx.search and the door
    without a word (11-19 live: a rebuild with ``--uncovered`` and without ``--business``
    left out every customer, product, order, invoice, supplier, PO and batch). Empty:
    nothing the served records hold is lost."""
    old_skip = set(served.get("skip_types") or ())
    old_mirrors = bool(served.get("skip_mirrors"))
    old_prefixes = [p for p in served.get("skip_prefixes") or () if isinstance(p, str)]
    new_mirrors = bool(choice.get("skip_mirrors"))

    def held(name: str) -> bool:
        return not ((old_mirrors and name.startswith("Rel"))
                    or any(name.startswith(p) for p in old_prefixes))
    out = sorted(t for t in set(choice.get("skip_types") or ()) - old_skip if held(t))
    if new_mirrors and not old_mirrors:
        out.append("Rel*")
    out += sorted(f"{p}*" for p in set(choice.get("skip_prefixes") or ())
                  if held(p) and not (new_mirrors and p.startswith("Rel")))
    return out


def served_notes(pg: Any, s: str) -> dict[str, Any] | None:
    """The served ``records`` build's kept notes (its type choice); ``None`` before a
    first build."""
    if not pg.execute("SELECT to_regclass(%s) IS NOT NULL AND to_regclass(%s) IS NOT NULL",
                      (f"{s}.state", f"{s}.records")).fetchone()[0]:
        return None
    row = pg.execute(f"SELECT notes FROM {s}.state WHERE view = 'records'").fetchone()
    if row is None:
        return None
    notes = row[0]
    return dict(json.loads(notes) if isinstance(notes, str) else notes or {})


def served_notes_dsn(dsn: str, s: str) -> dict[str, Any] | None:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as pg:
        return served_notes(pg, s)


def door_side(pg: Any, s: str, touched: Mapping[str, str] | None = None,
              tables: Mapping[str, str] | None = None) -> None:
    """The door's side tables for the generic tables: their ``lineage`` (each row's own
    records: the people exclusion drops a row naming one, ``door.exclude``; a handle two
    records share names both) and ``class_counts``. ``touched``: per view, a query of the
    handles whose rows changed (a refresh: only those are decided again); else whole. In
    the caller's transaction. ``tables``: per view, the table the rows are read from when it
    is not the served one (a build's own ``_new`` table, decided before the swap takes its
    locks)."""
    from operating.pg import door, lineage_apply
    for view, ids, read in (("records", "ARRAY[record_id]", "'{}'::text[]"),
                            ("record_links", "ARRAY[from_id, to_id]", "ev_ids")):
        only = touched[view] if touched is not None else None
        where = f"WHERE handle IN ({only})" if only else ""
        # the new lineage staged, then applied by difference (lineage_apply): a build
        # rewrote both views' 36M rows whole, leaving the old copy dead and both in WAL
        pg.execute("DROP TABLE IF EXISTS pg_temp.lineage_staged")
        pg.execute(f"CREATE TEMP TABLE lineage_staged (LIKE {s}.lineage INCLUDING DEFAULTS) "
                   "ON COMMIT DROP")
        # a link's evidence records are read ids: the exclusion drops it with any of them
        pg.execute("INSERT INTO pg_temp.lineage_staged (view, handle, object_ids, read_ids) "
                   "SELECT %s, handle, array_agg(DISTINCT x ORDER BY x), COALESCE(array_agg("
                   "DISTINCT y ORDER BY y) FILTER (WHERE y IS NOT NULL), '{}'::text[]) "
                   f"FROM {s}.{(tables or {}).get(view, view)} LEFT JOIN LATERAL "
                   f"unnest({read}) y ON true, unnest({ids}) x {where} GROUP BY handle",
                   (view,))
        pg.execute("ANALYZE pg_temp.lineage_staged")
        lineage_apply.apply(pg, s, view, "pg_temp.lineage_staged", only)
        pg.execute("DROP TABLE pg_temp.lineage_staged")
        door.recount(pg, s, view, (tables or {}).get(view))


def build(dsn: str, schema: str | None = None, workers: int | None = None, *,
          uncovered: bool = False, mirrors: bool = False,
          skip_prefixes: Sequence[str] = (), business: bool = False,
          narrow: bool = False, choice: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build ``records`` and ``record_links`` beside the live ones, index them, then swap
    them in with the guarded views re-made (one transaction: readers see old or new).
    ``uncovered``: the types no curated table holds; ``mirrors`` with it: the raw relational
    mirrors (``Rel...``, 184 types and 7.8M records on 11-18, Sage's history among them)
    too, else they are left out (a first build that must stay small); ``business`` with it:
    the curated tables' own types too (``type_choice``). A choice that leaves out types the
    served build holds (``narrowed``) is refused before anything is dropped or written,
    unless ``narrow``. ``choice``: a type choice as kept (``CHOICE_KEYS``: the refresh's
    rebuild keeps the served one) in place of the flags."""
    import psycopg
    from operating.pg import business_comms
    s = schema or bv.SCHEMA
    workers = max(1, int(workers or business_comms.read_workers()))
    started = time.monotonic()
    if choice is not None:
        choice = {"skip_types": list(choice.get("skip_types") or ()),
                  "skip_mirrors": bool(choice.get("skip_mirrors")),
                  "skip_prefixes": list(choice.get("skip_prefixes") or ())}
        bad = [p for p in choice["skip_prefixes"] if not (isinstance(p, str) and p.isalnum())]
        if bad:   # types_sql would read no record: an empty build swapped in (fail closed)
            raise ValueError(f"a type prefix is letters and digits only: {bad!r}")
    else:
        choice = type_choice(uncovered, mirrors, skip_prefixes, business)
    which = types_sql(choice)
    with psycopg.connect(dsn, autocommit=True) as pg:
        served = served_notes(pg, s)
        lost = narrowed(served, choice) if served is not None else []
        if lost and not narrow:
            raise ValueError("this build leaves out types the served records hold: "
                             f"{', '.join(lost)} (same types: the served build's choice, e.g. "
                             "--uncovered --mirrors --business; on purpose: --narrow)")
        ac.ensure(pg, s)
        pg.execute(gv.CATALOG_DDL.format(s=s))
        got: dict[str, Any] = _marks(pg)
        part_state = _link_partition_state(pg)
        if part_state is not None:
            got["link_part_mut"] = part_state[0]
            got["link_stats_reset"] = part_state[3]
        ready = excluded_ready(pg)
        for t in ("records_new", "record_links_new"):
            pg.execute(f"DROP TABLE IF EXISTS {s}.{t}")
        pg.execute(RECORDS_DDL.format(s=s, t="records_new"))
        pg.execute(LINKS_DDL.format(s=s, t="record_links_new"))

    def rec_step(lo: int) -> Any:
        def step(pg: Any) -> int:
            pg.execute("DISCARD TEMP")   # the last batch's temp tables, before the check
            room(pg, workers)
            _stage(pg, f"o.row_no > {lo} AND o.row_no <= {lo + BATCH} AND {which}", ready)
            return _insert(pg, s, "records_new")
        return step

    rows = _batches(dsn, [rec_step(lo) for lo in range(0, got["row"], BATCH)], workers,
                    _session)
    with psycopg.connect(dsn, autocommit=True) as pg:
        # a record the delta wrote again under a new store row while the batches ran was
        # read twice (old and new row, each by its own batch): its newest row stays (11-18
        # live: Person records rewritten every cycle failed the unique index below)
        pg.execute(f"DELETE FROM {s}.records_new a USING {s}.records_new b WHERE "
                   "a.record_id = b.record_id AND a.rid < b.rid")
        pg.execute(f"CREATE UNIQUE INDEX ON {s}.records_new (record_id)")
        pg.execute(f"ANALYZE {s}.records_new")

    def link_step(lo: int) -> Any:
        def step(pg: Any) -> int:
            room(pg, workers)
            with pg.transaction():
                return _link_insert(pg, s, f"{s}.records_new", f"{s}.record_links_new",
                                    f"l.row_no > {lo} AND l.row_no <= {lo + BATCH}")
        return step

    links = _batches(dsn, [link_step(lo) for lo in range(0, got["link"], BATCH)], workers,
                     _session)
    with psycopg.connect(dsn, autocommit=True) as pg:
        index(pg, s, "records_new", "record_links_new")
        swap(pg, s, got, {"records": rows, "record_links": links,
                          "seconds": round(time.monotonic() - started, 1),
                          "people_excluded_ready": ready, **choice})
    return {"records": rows, "record_links": links, "marks": got,
            "seconds": round(time.monotonic() - started, 1)}


# The served tables' indexes (besides the record id's unique one), as (table, method, key):
# a build makes them on its new tables, ``ensure_indexes`` adds any the live tables lack.
# ``record_links`` is read by the text ids the guarded view shows (``from_id``/``to_id``: a
# reader's filter or a join to ``records.record_id``); without them every such read scanned
# its link type or all 25M links (11-21 live: 45-58 s, a records join timed out at 60 s).
INDEXES = (("records", "btree", "type, access_class) INCLUDE (ai_ok, record_id"),
           ("records", "btree", "handle"), ("records", "btree", "type, record_date"),
           ("records", "btree", "source"), ("records", "btree", "system, type"),
           # a record found by its name or number (``label ILIKE '%...%'``) without a scan
           ("records", "gin", "label gin_trgm_ops"),
           # the search box's number lookup (``page_reads.FIND_SQL``): a label equal to a
           # number or starting with one, by ``texteq`` / ``text_pattern_ge`` (leakproof, so
           # the guarded view lets them reach this index; ``lower()`` could not: a scan of
           # every shipment's row, 410 ms)
           ("records", "btree", "type, label text_pattern_ops"),
           ("record_links", "btree", "from_rid, link_type"),
           ("record_links", "btree", "to_rid, link_type"),
           ("record_links", "btree", "link_type"),
           ("record_links", "btree", "from_id, link_type"),
           ("record_links", "btree", "to_id, link_type"),
           # a record's links by the handle of either end (``to_handle = ...``: 60 s, and by
           # handle, 40 s, in the 11-23 Ask run: the table has an index on ids only)
           ("record_links", "btree", "to_handle"),
           ("record_links", "btree", "from_handle"))


def _trgm(pg: Any) -> bool:
    return pg.execute("SELECT 1 FROM pg_opclass WHERE opcname = 'gin_trgm_ops'").fetchone() \
        is not None


def index(pg: Any, s: str, records: str, links: str) -> None:
    names = {"records": records, "record_links": links}
    trgm = _trgm(pg)
    for table, method, key in INDEXES:
        if "gin_trgm_ops" in key and not trgm:
            continue
        pg.execute(f"CREATE INDEX ON {s}.{names[table]} USING {method} ({key})")
    pg.execute(f"ANALYZE {s}.{records}")
    pg.execute(f"ANALYZE {s}.{links}")


def _index_shape(method: str, key: str) -> str:
    """An index's method and key as ``pg_get_indexdef`` spells them, spaces dropped.
    Strips one redundant outer paren pair around a single parenthesized SQL expression
    (e.g. ``(coalesce(message_id, handle))``), since PostgreSQL requires extra parens in
    ``CREATE INDEX ... ((expr))`` while ``pg_get_indexdef`` prints ``(expr)``."""
    k = key.strip()
    if k.startswith("(") and k.endswith(")"):
        depth = 0
        wrapped = True
        for i, ch in enumerate(k):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(k) - 1:
                    wrapped = False
                    break
        if wrapped and depth == 0:
            k = k[1:-1]
    return re.sub(r"\s+", "", f"USING {method} ({k})").lower()


LOCK_TIMEOUT_S = 600


def ensure_indexes(dsn: str, schema: str | None = None, *, free: Any = None,
                   wait: float = ROOM_WAIT_SECONDS) -> list[str]:
    """Make each ``INDEXES`` entry the live tables lack, ``CONCURRENTLY`` (reads and the
    refresh's writes go on), one at a time, each after the disk check a batch makes
    (``room``: the floor plus one batch free). An invalid index of the same shape (a
    concurrent build that failed) is dropped and made again. Returns what it made; nothing
    before ``records`` exists."""
    import psycopg
    s = schema or bv.SCHEMA
    made: list[str] = []
    with psycopg.connect(dsn, autocommit=True) as pg:
        # a concurrent build waits for every older transaction: bounded, an index it
        # could not finish is left invalid and made again on the next run
        pg.execute(f"SET lock_timeout = '{int(LOCK_TIMEOUT_S)}s'")
        trgm = _trgm(pg)
        for table, method, key in (*INDEXES, *comms_indexes.INDEXES):
            if "gin_trgm_ops" in key and not trgm:
                continue
            if pg.execute("SELECT to_regclass(%s)", (f"{s}.{table}",)).fetchone()[0] is None:
                continue
            if comms_indexes.missing_function(pg, key):
                continue   # its migration (0111) first; business_comms says it skipped
            want = _index_shape(method, key)
            have = [(name, valid) for name, valid, ddl in pg.execute(
                "SELECT c.relname, i.indisvalid, pg_get_indexdef(i.indexrelid) FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = %s::regclass",
                (f"{s}.{table}",)).fetchall()
                if re.sub(r"\s+", "", ddl).lower().endswith(want)]
            if any(valid for _, valid in have):
                continue
            for name, _ in have:
                pg.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {s}."{name}"')
            room(pg, 1, free=free, wait=wait)
            pg.execute(f"CREATE INDEX CONCURRENTLY ON {s}.{table} USING {method} ({key})")
            made.append(f"{table} ({key})")
    return made


def swap(pg: Any, s: str, got: Mapping[str, Any], notes: Mapping[str, Any]) -> None:
    """The new tables in place of the old in one transaction, the guarded views re-made
    over them (a view follows its table, so it is dropped and made again). Everything heavy
    (each table's lineage, its class counts, the state row: 11-19 live, 22 minutes over
    ~36M rows) is done first against the new tables, none of it locking a table a reader
    has open; the lock-taking statements then run as ``swap_lock.swap_in`` does for every
    other view (a short lock wait, tried again), so a reader never queues behind the swap."""
    from operating.pg import door, swap_lock
    with pg.transaction():
        dst = gv.sql_views.guarded_schema(s)
        door_side(pg, s, tables={"records": "records_new", "record_links": "record_links_new"})
        _state(pg, s, got, notes, "records_new")
        revoked = False
        if door.present(pg, s):
            door.ensure(pg, s)
            revoked = (door.classes_changed(pg, s, "records", f"{s}.records_new")
                       or door.classes_changed(pg, s, "record_links", f"{s}.record_links_new"))

        def steps() -> None:
            if pg.execute("SELECT to_regnamespace(%s)", (dst,)).fetchone()[0] is not None:
                for name in ("record_links", "records"):
                    gv.sql_views.drop(pg, name, s)
            _drop_reading_views(pg, s)
            for old, new in (("records", "records_new"), ("record_links", "record_links_new")):
                pg.execute(f"DROP TABLE IF EXISTS {s}.{old}")
                pg.execute(f"ALTER TABLE {s}.{new} RENAME TO {old}")
            if pg.execute("SELECT to_regclass(%s)", (f"{s}.record_types",)).fetchone()[0]:
                gv.mark_tables(pg, s)
            if pg.execute("SELECT to_regnamespace(%s)", (dst,)).fetchone()[0] is not None:
                gv.make_views(pg, s)
            if revoked:
                door.bump_revoked(pg, s)
        swap_lock.swap_in(pg, steps)


def _drop_reading_views(pg: Any, s: str) -> None:
    """Every view still reading ``records`` / ``record_links`` before the swap drops them:
    a generic view ``make_views`` makes again (one that joins them, as the person pages'
    ``plan_section_items``: 12-14 a build failed at DROP TABLE after 22 minutes) is dropped;
    any other stops the swap by name before anything is dropped (never CASCADE)."""
    names = {v.name for v in gv.generic_views()}
    names |= {f"{n}_hidden" for n in names}
    ours = {gv.sql_views.guarded_schema(s), gv.sql_views.page_schema(s)}
    deps = pg.execute(
        "SELECT DISTINCT n.nspname, c.relname FROM pg_depend d JOIN pg_rewrite r ON r.oid = "
        "d.objid JOIN pg_class c ON c.oid = r.ev_class JOIN pg_namespace n ON n.oid = "
        "c.relnamespace WHERE d.classid = 'pg_rewrite'::regclass AND d.refobjid = ANY(ARRAY["
        "to_regclass(%s), to_regclass(%s)]) AND c.oid <> d.refobjid ORDER BY 1, 2",
        (f"{s}.records", f"{s}.record_links")).fetchall()
    other = [f"{n}.{v}" for n, v in deps if n not in ours or v not in names]
    if other:
        raise RuntimeError(f"records: views no make_views makes read records/record_links "
                           f"({', '.join(other)}); the swap would drop them: stopped")
    for n, v in deps:
        pg.execute(f'DROP VIEW IF EXISTS "{n}"."{v}"')


def _state(pg: Any, s: str, got: Mapping[str, Any], notes: Mapping[str, Any],
           table: str = "records", *, seconds: float | None = None) -> None:
    from operating.pg import view_state
    pg.execute(f"CREATE TABLE IF NOT EXISTS {s}.state (view text PRIMARY KEY, "
               "built_at text NOT NULL, digest text, rows bigint NOT NULL, "
               "seconds double precision, notes jsonb NOT NULL DEFAULT '{}')")
    now = dt.datetime.now(dt.timezone.utc)
    rows = pg.execute(f"SELECT count(*) FROM {s}.{table}").fetchone()[0]
    pg.execute(f"INSERT INTO {s}.state (view, built_at, rows, notes) VALUES ('records', %s, "
               "%s, %s) ON CONFLICT (view) DO UPDATE SET built_at = EXCLUDED.built_at, rows = "
               "EXCLUDED.rows, notes = EXCLUDED.notes",
               (now.isoformat(timespec="seconds"), rows,
                json.dumps({**notes, "marks": dict(got)})))
    if view_state.ready(pg, s):
        view_state.ok(pg, s, ["records"], watermark=got.get("ver"), at=now,
                      seconds={"records": seconds} if seconds is not None else None)


def _probe_plan(pg: Any, *temps: str | None) -> None:
    """Keep the store's links read by index probes (11-20 live: from 12:54 PM ET every
    refresh failed past ``temp_file_limit``). The temp tables are analysed first (a table
    made a moment ago has no statistics, so the planner merge-sorted all 45M live link rows
    against it), and hash and merge joins are off for the transaction: the planner still
    judged a hash join over every link partition cheaper than 11k index probes, and its
    union then spilled 10 GB. Called with no table to turn them back on."""
    on = "on" if not [t for t in temps if t] else "off"
    for t in temps:
        if t:
            pg.execute(f"ANALYZE {t}")
    pg.execute(f"SET LOCAL enable_hashjoin = {on}")
    pg.execute(f"SET LOCAL enable_mergejoin = {on}")


DEAD_WORKERS = 8
_LIST_BOUND_RE = re.compile(r"^FOR VALUES IN \((.*)\)$", re.S)
_SQL_LIT_RE = re.compile(r"'((?:[^']|'')*)'")


def _parse_list_bound(bound: str | None) -> tuple[str, list[str]]:
    """Parse ``pg_get_expr(relpartbound, oid)`` for a LIST partition of ``link_rows``."""
    text = (bound or "").strip()
    if text == "DEFAULT":
        return ("default", [])
    match = _LIST_BOUND_RE.match(text)
    if not match:
        return ("unknown", [])
    inner = match.group(1).strip()
    if not inner:
        return ("unknown", [])
    values: list[str] = []
    pos = 0
    while pos < len(inner):
        while pos < len(inner) and inner[pos].isspace():
            pos += 1
        lit = _SQL_LIT_RE.match(inner, pos)
        if not lit:
            return ("unknown", [])
        values.append(lit.group(1).replace("''", "'"))
        pos = lit.end()
        while pos < len(inner) and inner[pos].isspace():
            pos += 1
        if pos < len(inner):
            if inner[pos] != ",":
                return ("unknown", [])
            pos += 1
            while pos < len(inner) and inner[pos].isspace():
                pos += 1
            if pos >= len(inner):
                return ("unknown", [])
    return ("in", values)


def _link_partition_state(
    pg: Any,
) -> tuple[dict[str, list[int]], dict[str, str], str | None, str | None] | None:
    """Snapshot per-partition ``(relfilenode, n_tup_upd, n_tup_del)`` of ``ontology.link_rows``
    (or the table itself when unpartitioned), the ``link_type -> relname`` map, the DEFAULT
    partition name (when unambiguous), and ``pg_stat_database.stats_reset``. Returns ``None``
    on any catalog/stat error so callers fail safe and run a full ``_dead_links`` check."""
    try:
        try:
            pg.execute("SELECT pg_stat_clear_snapshot()")
        except Exception:  # noqa: BLE001 - best-effort; autocommit still reads fresh stats
            pass
        row = pg.execute(
            "SELECT c.oid, c.relname, c.relkind, c.relfilenode::bigint "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relname = 'link_rows'",
            (ONT,),
        ).fetchone()
        if not row:
            return None
        oid, relname, relkind, relfilenode = row
        reset_row = pg.execute(
            "SELECT stats_reset::text FROM pg_stat_database WHERE datname = current_database()"
        ).fetchone()
        stats_reset = str(reset_row[0]) if reset_row and reset_row[0] is not None else None
        if relkind == "p":
            parts = pg.execute(
                "SELECT c.relname, c.relkind, c.relfilenode::bigint, "
                "pg_get_expr(c.relpartbound, c.oid), s.relid IS NOT NULL, "
                "COALESCE(s.n_tup_upd, 0)::bigint, COALESCE(s.n_tup_del, 0)::bigint "
                "FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
                "WHERE i.inhparent = %s ORDER BY c.relname",
                (oid,),
            ).fetchall()
            if not parts:
                return None
            mut: dict[str, list[int]] = {}
            type_to_part: dict[str, str] = {}
            default_part: str | None = None
            has_unknown = False
            for pname, pkind, pnode, bound, has_stat, upd, dels in parts:
                if pkind == "r" and has_stat and int(pnode or 0) > 0:
                    mut[pname] = [int(pnode), int(upd), int(dels)]
                kind, vals = _parse_list_bound(bound)
                if kind == "in":
                    for lt in vals:
                        type_to_part[lt] = pname
                elif kind == "default":
                    default_part = pname
                else:
                    has_unknown = True
            if has_unknown:
                default_part = None
            return mut, type_to_part, default_part, stats_reset
        if relkind == "r":
            stat = pg.execute(
                "SELECT s.relid IS NOT NULL, COALESCE(s.n_tup_upd, 0)::bigint, "
                "COALESCE(s.n_tup_del, 0)::bigint FROM pg_class c "
                "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid WHERE c.oid = %s",
                (oid,),
            ).fetchone()
            if not stat or not stat[0] or int(relfilenode or 0) <= 0:
                return None
            return {relname: [int(relfilenode), int(stat[1]), int(stat[2])]}, {}, relname, stats_reset
        return None
    except Exception:  # noqa: BLE001 - fail safe: caller runs full _dead_links
        return None


def _unchanged_link_partitions(
    prev_mut: Any,
    cur_mut: Mapping[str, list[int]],
    prev_reset: Any,
    cur_reset: str | None,
) -> set[str]:
    """Partitions whose ``(relfilenode, n_tup_upd, n_tup_del)`` is provably unchanged since
    the last completed refresh (no UPDATE, DELETE, rewrite, or stats reset)."""
    if not isinstance(prev_mut, Mapping) or not prev_mut:
        return set()
    if prev_reset != cur_reset:
        return set()
    unchanged: set[str] = set()
    for part, cur_vec in cur_mut.items():
        prev_vec = prev_mut.get(part)
        if not (isinstance(prev_vec, (list, tuple)) and len(prev_vec) == 3):
            continue
        if any(isinstance(x, bool) or not isinstance(x, int) for x in prev_vec):
            continue
        if (cur_vec[0] > 0 and cur_vec[1] >= 0 and cur_vec[2] >= 0
                and prev_vec[0] == cur_vec[0]
                and prev_vec[1] == cur_vec[1]
                and prev_vec[2] == cur_vec[2]):
            unchanged.add(part)
    return unchanged


def _dead_links_plan(
    types: Sequence[str],
    *,
    sweep: bool,
    prev_mut: Any,
    prev_reset: Any,
    part_state: tuple[dict[str, list[int]], dict[str, str], str | None, str | None] | None,
) -> tuple[list[str], int]:
    """Split ``types`` into ``(to_check, skipped_count)``: skips a link type only when
    ``sweep`` is False and its ``ontology.link_rows`` partition's ``(relfilenode, n_tup_upd,
    n_tup_del)`` and database ``stats_reset`` are unchanged since the last refresh."""
    if sweep or part_state is None:
        return list(types), 0
    cur_mut, type_to_part, default_part, cur_reset = part_state
    unchanged = _unchanged_link_partitions(prev_mut, cur_mut, prev_reset, cur_reset)
    if not unchanged:
        return list(types), 0
    to_check: list[str] = []
    skipped = 0
    for lt in types:
        part = type_to_part.get(lt, default_part)
        if part is not None and part in unchanged:
            skipped += 1
        else:
            to_check.append(lt)
    return to_check, skipped


def _dead_links(
    dsn: str,
    s: str,
    workers: int = DEAD_WORKERS,
    *,
    sweep: bool = False,
    prev_mut: Mapping[str, Any] | None = None,
    prev_reset: str | None = None,
    part_state: tuple[dict[str, list[int]], dict[str, str], str | None, str | None] | None = None,
    stats: dict[str, int] | None = None,
) -> list[tuple[str, str, str]]:
    """The served links (from, type, to) the store no longer holds live at their tier, found
    one link type at a time on ``workers`` read-only connections before the refresh's
    transaction opens (it held 164 s of the transaction on 17-25M links, one connection).
    The store's links are partitioned by type, so each check is an index probe per link in
    that type's partition; over the whole table the planner hashed all 17M links against all
    live link rows and spilled past temp_file_limit (10 GB) on every refresh once Sage's
    links were served (2026-11-19 12:37 AM ET on: the records step failed each run). On
    incremental refreshes (``sweep=False``), link types whose ``ontology.link_rows`` partition
    has an unchanged ``(relfilenode, n_tup_upd, n_tup_del)`` since the last completed refresh
    cannot have lost any previously live link and are skipped (fail-safe: ``sweep=True``,
    unrecorded partitions, stats resets, relfilenode changes, or unreadable stats always run
    full checks). A link that dies after this read is found by the next refresh; one found
    here but live again by the transaction is read again from the store, so it is served
    either way."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as pg:
        types = [t for (t,) in pg.execute(LINK_TYPES_SQL.format(s=s)).fetchall()]
    to_check, skipped = _dead_links_plan(
        types, sweep=sweep, prev_mut=prev_mut, prev_reset=prev_reset, part_state=part_state,
    )
    if stats is not None:
        stats["checked"] = len(to_check)
        stats["skipped"] = skipped
    if not to_check:
        return []

    def check(chunk: Sequence[str]) -> list[tuple[str, str, str]]:
        found: list[tuple[str, str, str]] = []
        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute("SET work_mem = '256MB'")
            pg.execute("SET default_transaction_read_only = on")
            # link_type cardinality skews from 1 row to 1.4M rows: force custom plans so
            # PostgreSQL uses per-type MCV stats and plan-time partition pruning instead of
            # caching a one-size-fits-all generic plan across link types.
            pg.execute("SET plan_cache_mode = force_custom_plan")
            for link_type in chunk:
                found.extend(pg.execute(
                    "SELECT l.from_id, l.link_type, l.to_id FROM "
                    f"{s}.record_links l WHERE l.link_type = %(t)s AND NOT EXISTS (SELECT 1 "
                    f"FROM {ONT}.link_rows r WHERE r.link_type = %(t)s AND r.from_object = "
                    "l.from_id AND r.to_object = l.to_id AND "
                    "r.superseded_at IS NULL AND r.tier = l.tier)", {"t": link_type}).fetchall())
        return found

    n = max(1, min(workers, len(to_check)))
    with cf.ThreadPoolExecutor(max_workers=n) as pool:
        return [row for part in pool.map(check, [to_check[i::n] for i in range(n)])
                for row in part]


# A refresh's staging tables (``refresh``): unlogged, in ``<biz>``, made at its start and
# dropped at its end (one left by a stopped run is dropped by the next). The batches read and
# write them on their own connections, so they cannot be the coordinator's temp tables.
STAGE_CHANGED = "records_refresh_changed"   # rid: every store row with a newer version
STAGE_DROP = "records_refresh_drop"         # rid, record_id: the served rows the refresh drops
STAGE_ROWS = "records_refresh_rows"         # the changed records' new rows (``records``' shape)
STAGE_TODO = "records_refresh_links_todo"   # n, a link (from, type, to) or a dropped record
STAGE_LINKS = "record_links_refresh_rows"   # their links' new rows (no unique handle)
STAGES = (STAGE_CHANGED, STAGE_DROP, STAGE_ROWS, STAGE_TODO, STAGE_LINKS)


def _drop_stages(pg: Any, s: str) -> None:
    pg.execute("DROP TABLE IF EXISTS " + ", ".join(f"{s}.{t}" for t in STAGES))


def _stage_space(pg: Any) -> str:
    """``TABLESPACE <name>`` for the staging tables: the first of the database's
    ``temp_tablespaces`` (where its temporary tables already go: /data2 since 11-24), else
    nothing (the default tablespace)."""
    (raw,) = pg.execute("SELECT current_setting('temp_tablespaces')").fetchone()
    for name in (raw or "").split(","):
        name = name.strip().strip('"')
        if name:
            (ok,) = pg.execute("SELECT has_tablespace_privilege(%s, 'CREATE')",
                               (name,)).fetchone()
            if ok:
                return "TABLESPACE " + pg.execute("SELECT quote_ident(%s)",
                                                  (name,)).fetchone()[0]
    return ""


def _bounds(pg: Any, table: str, key: str) -> list[tuple[int, int]]:
    """``table``'s ``key`` (unique, bigint) cut into ranges of ``BATCH`` rows each, every row
    in exactly one range: [lo, hi)."""
    los = [int(v) for (v,) in pg.execute(
        f"SELECT {key} FROM (SELECT {key}, row_number() OVER (ORDER BY {key}) - 1 AS pos "
        f"FROM {table}) x WHERE pos % {int(BATCH)} = 0 ORDER BY 1").fetchall()]
    if not los:
        return []
    (top,) = pg.execute(f"SELECT max({key}) FROM {table}").fetchone()
    return list(zip(los, los[1:] + [int(top) + 1]))


def refresh(dsn: str, schema: str | None = None, *, sweep: bool = False,
            on_progress: Callable[[], None] | None = None,
            workers: int | None = None, rebuild: bool = True,
            follower_day: dt.date | None = None) -> dict[str, Any]:
    """Bring the live tables up to the store by what changed since the last marks (the
    newest version, store row and link row it read; ``biz.state`` notes ``marks``): records
    with a version recorded or a new store row are read again, records removed from their
    source, newly excluded or found to be PLX's own documents since are dropped with their
    links, and every link of a dropped record or named by a new or dead link row is read
    again. A record the store holds under a new row (deleted and written again: its ``rid``
    moved) is dropped by its id before it is read again (11-18 live). ``sweep``: also every
    row whose store row is gone (a full scan, once a day: 2,516 such rows on 11-18).

    Two phases. The reading is done first, set-based on ``workers`` connections
    (``business_comms.read_workers``: every core unless the unit says), in batches of
    ``BATCH`` changed store rows and then ``BATCH`` links, each its own short transaction,
    into unlogged staging tables (``STAGES``) on the temp tablespace: the same ``_stage`` /
    ``_insert`` / ``_link_insert`` a build runs, never one connection over the whole change
    (12-09 live: 4.68M new Rel* mirror rows since 12-06 staged on one backend inside the
    apply transaction, then an INSERT probing a 17 GB temp table per row: 4+ hours, killed at
    the unit's 3 h each run; records stale from 12-06). The served tables are then changed
    in one transaction that only deletes and inserts what was staged (readers see the old
    rows or the new, never half). Links are read against the records as they will be
    (served rows not dropped, plus the staged rows). Past ``REBUILD_SHARE`` of the served
    rows to drop, nothing is staged: the tables are built beside and swapped (``build``),
    unless ``rebuild`` is False (the follower job, ``follow``): then the change is applied in
    place all the same and the output says the share (``in_place_over``). A build rewrites
    every row of both tables (12-11: the box's WAL is shipped off AWS by the byte; in place
    logs only the rows that changed)."""
    import psycopg
    from operating.pg import business_comms
    started = time.monotonic()
    s = schema or bv.SCHEMA
    workers = max(1, int(workers or business_comms.read_workers()))
    ping = on_progress or (lambda: None)
    try:
        return _refresh(dsn, s, sweep, ping, workers, started, rebuild, follower_day)
    finally:
        with psycopg.connect(dsn, autocommit=True) as pg:
            _drop_stages(pg, s)


def _refresh(dsn: str, s: str, sweep: bool, ping: Callable[[], None], workers: int,
             started: float, rebuild: bool = True,
             follower_day: dt.date | None = None) -> dict[str, Any]:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as pg:
        _session(pg)
        (notes,) = pg.execute(f"SELECT notes FROM {s}.state WHERE view = 'records'").fetchone()
        notes = dict(notes or {})
        since = notes.get("marks") or {}
        if follower_day is not None:
            # A catalog rebuild commits before this job can sweep. Only the
            # records transaction below publishes proof of a completed sweep.
            row = pg.execute(f"SELECT built_at FROM {s}.state WHERE view = 'record_types'").fetchone()
            stamp = row[0] if row else None
            if _catalog_day(stamp) != follower_day:
                sweep = True
                notes.pop("swept_catalog", None)
            elif sweep or notes.get("swept_catalog") != stamp:
                sweep = True
                notes["swept_catalog"] = stamp
        capacity = room(pg, 1, wal=False)
        if not rebuild:
            # Size the in-place follower before probing links. Both staging passes
            # recheck room for this many workers before starting each batch.
            workers = min(workers, capacity)
        ping()
        _open_column(pg, s)
        _drop_stages(pg, s)
        # Snapshot partition mutation counters BEFORE _dead_links so any UPDATE/DELETE
        # occurring during the scan is guaranteed to trigger a check on the next refresh.
        part_state = _link_partition_state(pg)
        dead_stats: dict[str, int] = {"checked": 0, "skipped": 0}
        dead = _dead_links(
            dsn, s, workers=min(workers, DEAD_WORKERS), sweep=sweep,
            prev_mut=since.get("link_part_mut"),
            prev_reset=since.get("link_stats_reset"),
            part_state=part_state,
            stats=dead_stats,
        )
        ping()
        # the marks this refresh reads up to: a change after them is the next refresh's (a
        # batch that reads a newer version stores it; the next refresh reads it again)
        got: dict[str, Any] = _marks(pg)
        if part_state is not None:
            got["link_part_mut"] = part_state[0]
            got["link_stats_reset"] = part_state[3]
        lo_ver, lo_link = int(since.get("ver") or 0), int(since.get("link") or 0)
        pg.execute("DROP TABLE IF EXISTS pg_temp.gr_changed")
        pg.execute(
            "CREATE TEMP TABLE gr_changed AS SELECT DISTINCT o.row_no AS rid FROM "
            f"{ONT}.object_versions v JOIN {ONT}.objects o ON o.object_id = v.object_id "
            "WHERE v.ver > %s AND v.ver <= %s UNION SELECT o.row_no FROM "
            f"{ONT}.objects o WHERE o.row_no > %s AND o.row_no <= %s",
            (lo_ver, got["ver"], int(since.get("row") or 0), got["row"]))
        pg.execute("ANALYZE gr_changed")
        ping()
        for stmt in _drop_sql(s, sweep):
            pg.execute(stmt)
        drop = pg.execute("SELECT count(*) FROM gr_drop").fetchone()[0]
        served = _served_rows(pg, s)
        big = {"drop": drop, "served": served, "share": round(drop / served, 4),
               "at": REBUILD_SHARE} if served and drop >= REBUILD_SHARE * served else None
        if big and rebuild:
            # most of the table goes (a rule change moved every record's version): built
            # beside the served tables and swapped, nothing written in place (12-09 live: the
            # last full build took 50 min). The build's sessions carry the unit's PGAPPNAME,
            # so the business-views heartbeat (``view_state.PROGRESS_SQL``) sees them run.
            out = build(dsn, s, workers, choice={k: notes.get(k) for k in CHOICE_KEYS})
            return {**out, "rebuilt": big}
        space = _stage_space(pg)
        pg.execute(f"CREATE UNLOGGED TABLE {s}.{STAGE_CHANGED} (rid bigint PRIMARY KEY) {space}")
        pg.execute(f"INSERT INTO {s}.{STAGE_CHANGED} SELECT rid FROM gr_changed")
        pg.execute(f"CREATE UNLOGGED TABLE {s}.{STAGE_DROP} {space} AS SELECT g.rid, "
                   f"g.own_doc, r.record_id FROM gr_drop g JOIN {s}.records r ON r.rid = g.rid")
        pg.execute(f"ALTER TABLE {s}.{STAGE_DROP} ADD PRIMARY KEY (rid)")
        # keyed from the start: each batch labels its own rows by rid (``_labels``)
        pg.execute(f"CREATE UNLOGGED TABLE {s}.{STAGE_ROWS} (LIKE {s}.records INCLUDING "
                   f"DEFAULTS, PRIMARY KEY (rid)) {space}")
        for t in (STAGE_CHANGED, STAGE_DROP):
            pg.execute(f"ANALYZE {s}.{t}")
        rec_bounds = _bounds(pg, f"{s}.{STAGE_CHANGED}", "rid")
        ready = excluded_ready(pg)
    which = types_sql(notes)

    def rec_step(lo: int, hi: int) -> Any:
        def step(pg: Any) -> int:
            pg.execute("DISCARD TEMP")   # the last batch's temp tables, before the check
            room(pg, workers, wal=False)   # unlogged: no WAL
            _stage(pg, f"o.row_no IN (SELECT rid FROM {s}.{STAGE_CHANGED} WHERE rid >= {lo} "
                   f"AND rid < {hi}) AND {which}", ready)
            return _insert(pg, s, STAGE_ROWS)
        return step

    _batches(dsn, [rec_step(lo, hi) for lo, hi in rec_bounds], workers, _session)
    ping()
    with psycopg.connect(dsn, autocommit=True) as pg:
        _session(pg)
        # a record the delta wrote again under a new store row while the batches ran was
        # read twice (old and new row): its newest row stays (``build``'s rule)
        pg.execute(f"DELETE FROM {s}.{STAGE_ROWS} a USING {s}.{STAGE_ROWS} b WHERE "
                   "a.record_id = b.record_id AND a.rid < b.rid")
        pg.execute(f"CREATE UNIQUE INDEX ON {s}.{STAGE_ROWS} (record_id)")
        pg.execute(f"ANALYZE {s}.{STAGE_ROWS}")
        # the links to read again: every (from, type, to) a new link row names or the store
        # no longer holds live (``_dead_links``), and every link of a dropped record
        space = _stage_space(pg)
        pg.execute(f"CREATE UNLOGGED TABLE {s}.{STAGE_TODO} (n bigint PRIMARY KEY, "
                   "from_object text, link_type text, to_object text, gone_id text) " + space)
        pg.execute("DROP TABLE IF EXISTS pg_temp.gr_lt")
        pg.execute(f"CREATE TEMP TABLE gr_lt AS SELECT DISTINCT from_object, link_type, "
                   f"to_object FROM {ONT}.link_rows WHERE row_no > %s AND row_no <= %s",
                   (lo_link, got["link"]))
        with pg.cursor().copy("COPY gr_lt FROM STDIN") as cp:
            for row in dead:
                cp.write_row(row)
        pg.execute(f"INSERT INTO {s}.{STAGE_TODO} SELECT row_number() OVER (), from_object, "
                   "link_type, to_object, NULL FROM (SELECT DISTINCT * FROM gr_lt) x")
        pg.execute(f"INSERT INTO {s}.{STAGE_TODO} SELECT (SELECT COALESCE(max(n), 0) FROM "
                   f"{s}.{STAGE_TODO}) + row_number() OVER (), NULL, NULL, NULL, record_id "
                   f"FROM {s}.{STAGE_DROP}")
        pg.execute(f"ANALYZE {s}.{STAGE_TODO}")
        pg.execute(f"CREATE UNLOGGED TABLE {s}.{STAGE_LINKS} (LIKE {s}.record_links INCLUDING "
                   f"DEFAULTS) {space}")
        link_bounds = _bounds(pg, f"{s}.{STAGE_TODO}", "n")
    ping()

    def link_setup(pg: Any) -> None:
        _session(pg)
        # the records as the apply leaves them: the served rows it keeps and the staged
        # ones (a staged record's served row, if any, is in the drop: ``_drop_sql``; a record
        # read again keeps its rid, so only the served arm is checked against the drop)
        pg.execute(f"CREATE TEMP VIEW gr_next AS SELECT r.*, false AS staged FROM {s}.records "
                   f"r UNION ALL SELECT x.*, true FROM {s}.{STAGE_ROWS} x")

    def link_step(lo: int, hi: int) -> Any:
        def step(pg: Any) -> int:
            room(pg, workers, wal=False)
            with pg.transaction():
                pg.execute("DROP TABLE IF EXISTS pg_temp.gr_lid")
                todo = f"{s}.{STAGE_TODO} t"
                rng = f"t.n >= {lo} AND t.n < {hi}"
                # index probes per link, never a hash of every link row (``_probe_plan``).
                # A (from, type, to) is probed by its from end (OFFSET 0: the to end is a
                # filter, never the index): 12-09 live, 300 new triples sampled, from-side
                # fan-out 1 at p100, to-side up to 68,142 rows, and the planner probed two
                # partitions by the to end: 50k triples 7+ min, by the from end 5.1 s.
                pg.execute("SET LOCAL enable_hashjoin = off")
                pg.execute("SET LOCAL enable_mergejoin = off")
                pg.execute(
                    f"CREATE TEMP TABLE gr_lid ON COMMIT DROP AS SELECT l.link_id, l.link_type "
                    f"FROM {todo} CROSS JOIN LATERAL (SELECT x.link_id, x.link_type, "
                    f"x.to_object FROM {ONT}.link_rows x WHERE x.from_object = t.from_object "
                    "AND x.link_type = t.link_type OFFSET 0) l WHERE l.to_object = t.to_object "
                    f"AND {rng} AND t.gone_id IS NULL UNION SELECT l.link_id, l.link_type FROM "
                    f"{todo} JOIN {ONT}.link_rows l ON l.from_object = t.gone_id WHERE {rng} "
                    "UNION SELECT l.link_id, l.link_type FROM "
                    f"{todo} JOIN {ONT}.link_rows l ON l.to_object = t.gone_id WHERE {rng}")
                _probe_plan(pg, None)
                pg.execute("ANALYZE gr_lid")
                dropped = f"SELECT 1 FROM {s}.{STAGE_DROP} d WHERE d.rid = "
                return _link_insert(
                    pg, s, "pg_temp.gr_next", f"{s}.{STAGE_LINKS}",
                    "(l.link_id, l.link_type) IN (SELECT link_id, link_type FROM gr_lid) AND "
                    f"(f.staged OR NOT EXISTS ({dropped}f.rid)) AND "
                    f"(t.staged OR NOT EXISTS ({dropped}t.rid))",
                    unique=False)
        return step

    _batches(dsn, [link_step(lo, hi) for lo, hi in link_bounds], workers, link_setup)
    ping()
    with psycopg.connect(dsn, autocommit=True) as pg:
        _session(pg)
        room(pg, 1, wal=False)   # before the transaction: never waits holding its locks
        with pg.transaction():
            pg.execute("CREATE TEMP TABLE gr_changed ON COMMIT DROP AS SELECT rid FROM "
                       f"{s}.{STAGE_CHANGED}")
            pg.execute("CREATE TEMP TABLE gr_drop ON COMMIT DROP AS SELECT rid, own_doc FROM "
                       f"{s}.{STAGE_DROP}")
            pg.execute("ANALYZE gr_drop")
            pg.execute(
                "CREATE TEMP TABLE gr_gone ON COMMIT DROP AS WITH d AS (DELETE FROM " + s +
                ".records r USING gr_drop g WHERE r.rid = g.rid RETURNING r.rid, r.record_id, "
                "r.handle, r.access_class, r.col_class, g.own_doc) SELECT * FROM d")
            gone = pg.execute("SELECT count(*) FROM gr_gone").fetchone()[0]
            pg.execute("ANALYZE gr_gone")
            ping()
            # the staging tables are ``LIKE`` the served ones: the same columns in order
            added = pg.execute(f"INSERT INTO {s}.records SELECT * FROM {s}.{STAGE_ROWS}"
                               ).rowcount
            ping()
            pg.execute("CREATE TEMP TABLE gr_lt ON COMMIT DROP AS SELECT from_object, "
                       f"link_type, to_object FROM {s}.{STAGE_TODO} WHERE gone_id IS NULL")
            pg.execute("ANALYZE gr_lt")
            pg.execute("CREATE TEMP TABLE gr_ldel (handle text, access_class integer, "
                       "col_class integer) ON COMMIT DROP")
            for stmt in _link_drop_sql(s):
                pg.execute(stmt)
            ping()
            # one row per (from, link type, to): the best tier's (``_link_insert``'s rule
            # across the batches, which each picked within their own)
            linked = pg.execute(
                f"INSERT INTO {s}.record_links SELECT DISTINCT ON (from_rid, link_type, "
                f"to_rid) * FROM {s}.{STAGE_LINKS} ORDER BY from_rid, "
                f"link_type, to_rid, array_position({_arr(gv.LINK_TIERS)}, tier), "
                "access_class ON CONFLICT (handle) DO NOTHING").rowcount
            ping()
            _state(pg, s, got, {**{k: v for k, v in notes.items() if k != "marks"},
                                "refreshed": {"dropped": gone, "read": added,
                                              "links_read": linked,
                                              "dead_links_checked": dead_stats["checked"],
                                              "dead_links_skipped": dead_stats["skipped"],
                                              "workers": workers}},
                   seconds=round(time.monotonic() - started, 1))
            door_side(pg, s, {
                "records": "SELECT handle FROM gr_gone UNION SELECT handle FROM "
                           f"{s}.records WHERE rid IN (SELECT rid FROM gr_changed)",
                "record_links": "SELECT handle FROM gr_ldel UNION SELECT handle FROM "
                                f"{s}.{STAGE_LINKS}"})
            ping()
            gv.mark_tables(pg, s)
            from operating.pg import door
            _views_follow_masks(pg, s)
            door.follow(pg, s, "records")
            door.follow(pg, s, "record_links")
            ping()
            revoked = door.present(pg, s) and bool(pg.execute(
                "SELECT EXISTS (SELECT 1 FROM gr_gone WHERE own_doc) "
                f"OR EXISTS (SELECT 1 FROM gr_gone g JOIN {s}.records r ON r.handle = g.handle "
                "WHERE g.access_class IS DISTINCT FROM r.access_class "
                "OR g.col_class IS DISTINCT FROM r.col_class) "
                f"OR EXISTS (SELECT 1 FROM gr_ldel g JOIN {s}.record_links l ON l.handle = g.handle "
                "WHERE g.access_class IS DISTINCT FROM l.access_class "
                "OR g.col_class IS DISTINCT FROM l.col_class)"
            ).fetchone()[0])
            if revoked:
                door.bump_revoked(pg, s)
            else:
                door._bump(pg, s)
    return {"dropped": gone, "read": added, "links_read": linked, "marks": got,
            "dead_links_checked": dead_stats["checked"],
            "dead_links_skipped": dead_stats["skipped"], "workers": workers,
            "batches": {"records": len(rec_bounds), "links": len(link_bounds)},
            **({"in_place_over": big} if big else {})}


def _served_rows(pg: Any, s: str) -> int:
    """The served ``records``' row count as the planner holds it (``reltuples``), counted
    when the table was never analysed (``-1``): the base of ``REBUILD_SHARE``."""
    (est,) = pg.execute("SELECT reltuples FROM pg_class WHERE oid = %s::regclass",
                        (f"{s}.records",)).fetchone()
    if est is not None and est >= 0:
        return int(est)
    return int(pg.execute(f"SELECT count(*) FROM {s}.records").fetchone()[0])


def _drop_sql(s: str, sweep: bool) -> list[str]:
    """``pg_temp.gr_drop`` (rid, own_doc): the served records a refresh drops, each reason
    its own join, the union distinct. Never one DELETE with ``IN (subquery) OR ...``: an OR
    of subqueries cannot become joins, and a subquery whose hash would pass ``work_mem`` is
    scanned again for every served row (12-09 live: the record ids of ~4.8M changed records,
    123 bytes wide, re-scanned for each of 10.9M rows: a plan cost of 6.4e11, 3+ hours)."""
    changed_ids = (f"SELECT o.object_id FROM gr_changed c JOIN {ONT}.objects o ON "
                   "o.row_no = c.rid")
    # The point-read OR/EXISTS plans a removal lookup per served record.
    # Split the same predicates into two sets: missing marks on the objects
    # and intervals joined to their objects. UNION deduplicates overlapping
    # intervals and reasons. The final join by rid excludes unserved rows.
    missing, active = _removal_rules("o", _now())
    why = [f"SELECT r.rid FROM {s}.records r JOIN gr_changed c ON c.rid = r.rid",
           # a record the store holds under a new row (its rid moved): dropped by its id
           f"SELECT r.rid FROM {s}.records r JOIN ({changed_ids}) x ON "
           "x.object_id = r.record_id",
           f"SELECT r.rid FROM {s}.records r JOIN (SELECT DISTINCT object_id FROM "
           f"{ONT}.own_issued_documents) oi ON oi.object_id = r.record_id",
           f"SELECT o.row_no AS rid FROM {ONT}.objects o WHERE {missing}",
           f"SELECT o.row_no AS rid FROM {ONT}.object_removals rm JOIN {ONT}.objects o "
           f"ON o.object_id = rm.object_id WHERE {active}"]
    if sweep:
        why.append(f"SELECT r.rid FROM {s}.records r WHERE NOT EXISTS (SELECT 1 FROM "
                   f"{ONT}.objects o WHERE o.row_no = r.rid)")
    return ["DROP TABLE IF EXISTS pg_temp.gr_drop",
            "CREATE TEMP TABLE gr_drop AS SELECT u.rid, (oi.object_id IS NOT NULL) AS own_doc "
            f"FROM ({' UNION '.join(why)}) u JOIN {s}.records r ON r.rid = u.rid LEFT JOIN "
            f"(SELECT DISTINCT object_id FROM {ONT}.own_issued_documents) oi ON "
            "oi.object_id = r.record_id",
            "ANALYZE gr_drop"]


def _link_drop_sql(s: str) -> list[str]:
    """The served links a refresh drops into ``gr_ldel``: every link of a dropped record
    (either end), and every link (from, type, to) ``gr_lt`` names; one join each, never an
    OR of subqueries (``_drop_sql``). A link the first statement drops is gone for the
    next, so none is returned twice."""
    ret = "RETURNING l.handle, l.access_class, l.col_class) INSERT INTO gr_ldel SELECT * FROM d"
    return [f"WITH d AS (DELETE FROM {s}.record_links l USING gr_gone g "
            f"WHERE l.from_rid = g.rid {ret}",
            f"WITH d AS (DELETE FROM {s}.record_links l USING gr_gone g "
            f"WHERE l.to_rid = g.rid {ret}",
            f"WITH d AS (DELETE FROM {s}.record_links l USING gr_lt t "
            f"JOIN {s}.records f ON f.record_id = t.from_object JOIN {s}.records x ON "
            "x.record_id = t.to_object WHERE f.rid = l.from_rid AND x.rid = l.to_rid AND "
            f"t.link_type = l.link_type {ret}"]


def _open_column(pg: Any, s: str) -> None:
    """``records.fields_open`` on a table built before it (empty: such a row's class holds
    its marked fields' markings, as built then); its DDL only when missing (ALTER TABLE
    locks the table even when the column exists)."""
    if pg.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = %s AND "
                  "table_name = 'records' AND column_name = 'fields_open'", (s,)).fetchone():
        return
    pg.execute(f"ALTER TABLE {s}.records ADD COLUMN IF NOT EXISTS fields_open jsonb NOT NULL "
               "DEFAULT '{}'")


def _views_follow_masks(pg: Any, s: str) -> None:
    """The guarded views made again when the rows' column classes now mark a column their
    view does not mask (a refresh read the first record with a marked field): until then
    ``door.reader_scope`` refuses the view for every reader (``refused``), never shows the
    column unmasked. In the caller's transaction."""
    from operating.pg import door
    for view in ("records", "record_links"):
        recorded = pg.execute(f"SELECT masked FROM {s}.{door.VIEWS_TABLE} WHERE view = %s",
                              (view,)).fetchone()
        if recorded is not None and set(door.masked_columns(pg, s, view)) <= set(
                recorded[0] or ()):
            continue
        dst = gv.sql_views.guarded_schema(s)
        if pg.execute("SELECT to_regnamespace(%s)", (dst,)).fetchone()[0] is not None:
            gv.make_views(pg, s)
        return


def code_fingerprints() -> dict[str, str]:
    """Digests of the code that writes the catalog and ``records``/``record_links``
    (``ontology.build_keys.code_digest``); a table whose code cannot be read has none."""
    from ontology.build_keys import code_digest
    mod = "operating.pg.generic_records"
    out: dict[str, str] = {}
    for table, roots in (("catalog", [("operating.pg.generic_views", "build_catalog")]),
                         ("records", [(mod, "refresh"), (mod, "build")])):
        digest = code_digest(roots)
        if digest:
            out[table] = digest[:32]
    return out


def _held_codes(dsn: str, s: str) -> dict[str, str | None]:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as pg:
        return {view: (notes or {}).get("code") for view, notes in pg.execute(
            f"SELECT view, notes FROM {s}.state WHERE view IN ('records', 'record_types')")}


def _record_codes(dsn: str, s: str, codes: dict[str, str]) -> None:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as pg:
        for view, table in (("record_types", "catalog"), ("records", "records")):
            if table in codes:
                pg.execute(f"UPDATE {s}.state SET notes = COALESCE(notes, '{{}}'::jsonb) || "
                           "jsonb_build_object('code', %s::text) WHERE view = %s",
                           (codes[table], view))


def _catalog_day(stamp: Any) -> dt.date | None:
    """Catalog timestamps are UTC. The follower uses the business calendar."""
    from zoneinfo import ZoneInfo
    if not isinstance(stamp, str):
        return None
    try:
        at = dt.datetime.fromisoformat(stamp)
        return at.astimezone(ZoneInfo(bv.BUSINESS_TZ)).date() if at.tzinfo else None
    except (ValueError, OverflowError):
        return None


def follow(dsn: str, day: dt.date, schema: str | None = None, *,
           on_progress: Callable[[], None] | None = None) -> dict[str, Any]:
    """The business views' refresh (``business_views.refresh``) keeps the generic door
    current: the catalog again on a new day (new types, fields and counts), then
    ``records``/``record_links`` in place by what changed. Nothing before they were first
    built (``build``)."""
    import psycopg
    s = schema or bv.SCHEMA
    ping = on_progress or (lambda: None)
    with psycopg.connect(dsn, autocommit=True) as pg:
        if pg.execute("SELECT to_regclass(%s)", (f"{s}.state",)).fetchone()[0] is None:
            return {}
        built = dict(pg.execute(f"SELECT view, built_at FROM {s}.state WHERE view IN "
                                "('records', 'record_types')").fetchall())
    if "records" not in built:
        return {}
    out: dict[str, Any] = {}
    new_day = _catalog_day(built.get("record_types")) != day
    # the code that writes each table, as of its last build/refresh (state.notes['code'])
    codes = code_fingerprints()
    held = _held_codes(dsn, s)
    if not new_day and codes.get("catalog") and held.get("record_types") not in (
            None, codes["catalog"]):   # none held: adopted below, no rebuild
        new_day = True   # the catalog's own code changed: it is small, built again now
        out["catalog_code_changed"] = True
    if new_day:
        from ontology.schema import load_schema
        from operating.ontology_tools_identity import SchemaView
        out["catalog"] = gv.build_catalog(dsn, SchemaView.from_compiled(load_schema()), s)
        ping()
    if codes.get("records") and held.get("records") not in (None, codes["records"]):
        # a code change alone never rebuilds ``records`` (a deliberate ``build``): reported
        # once, then the new code is the baseline (``refresh`` builds beside and swaps only
        # when the data it must drop reaches ``REBUILD_SHARE``)
        out["records_code_changed"] = ("rows written before this change keep the old "
                                       "rule until a deliberate generic_records build")
    _record_codes(dsn, s, codes)
    # in place always (never a whole rebuild from here): its WAL is the changed rows only
    out["records"] = refresh(dsn, s, sweep=new_day, on_progress=ping, rebuild=False,
                             follower_day=day)
    ping()
    try:   # speed only: a failure is reported, never the refresh's
        made = ensure_indexes(dsn, s)
    except (psycopg.Error, RuntimeError) as exc:
        out["indexes_failed"] = str(exc).splitlines()[0][:300]
    else:
        if made:
            out["indexes"] = made
    return out


# pg advisory lock key: one writer of ``records``/``record_links`` at a time (``follow_run``,
# ``build``, ``refresh`` from the command line); the business views' refresh holds its own
# (``business_views.REFRESH_LOCK``) and no longer runs this follower (12-11).
FOLLOW_LOCK = 41042


def follow_run(dsn: str, day: dt.date, schema: str | None = None, *,
               heartbeat: Any = None) -> dict[str, Any]:
    """The records follower as its own job (``plx-generic-records.service``): ``follow``
    under ``FOLLOW_LOCK``, its outcome recorded in ``view_state`` under ``records`` (``ok``,
    or the failure with its class: the views' behind/failing alarms read it), never inside
    the business views' refresh. 12-06..12-11 live: it ran at the end of every views refresh
    under the refresh's lock; with five days of changes (4.8M records, 9.45M links to read
    again) it took hours, so no views refresh started and 42 views fell behind. The views
    now refresh on their cadence whatever this one takes.

    Returns ``follow``'s output, ``{"skipped": ...}`` when another writer holds the lock, or
    raises after recording the failure (the unit then fails: its OnFailure alarm)."""
    import psycopg
    from operating.pg import view_state as vs
    s = schema or bv.SCHEMA
    ping = (lambda: heartbeat.step("records", ["records"])) if heartbeat is not None else None
    with psycopg.connect(dsn, autocommit=True) as meta:
        if not meta.execute("SELECT pg_try_advisory_lock(%s)", (FOLLOW_LOCK,)).fetchone()[0]:
            if heartbeat is not None:
                heartbeat.ready()
            return {"skipped": "another records writer is running"}
        try:
            if heartbeat is not None:
                heartbeat.start()
            tracked = vs.ready(meta, s)
            at = dt.datetime.now(dt.timezone.utc)
            lsn = meta.execute("SELECT pg_current_wal_lsn()").fetchone()[0]
            try:
                got = follow(dsn, day, s, on_progress=ping)
            except Exception as exc:
                if tracked:
                    vs.failed(meta, s, "records", f"{type(exc).__name__}: {exc}")
                raise
            if got:
                # the WAL the whole box wrote while this run ran (every writer's, not this
                # run's alone: Postgres keeps no per-session count); per relation:
                # deploy/spark/wal_by_relation.py over the run's window
                (wal,) = meta.execute("SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), %s)",
                                      (lsn,)).fetchone()
                got["box_wal_gb_during_run"] = round(float(wal) / 1024 ** 3, 2)
                got["seconds"] = round((dt.datetime.now(dt.timezone.utc) - at)
                                       .total_seconds(), 1)
            if tracked and got:
                vs.ok(meta, s, ["records"], watermark=None, at=at)
            return got or {"skipped": "records not built yet (generic_records build)"}
        finally:
            meta.execute("SELECT pg_advisory_unlock(%s)", (FOLLOW_LOCK,))


def _locked(dsn: str, run: Callable[[], Any]) -> Any:
    """``run()`` under ``FOLLOW_LOCK`` (a hand-run build or refresh never writes beside the
    job); held elsewhere: said, nothing run."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as meta:
        if not meta.execute("SELECT pg_try_advisory_lock(%s)", (FOLLOW_LOCK,)).fetchone()[0]:
            return {"skipped": "another records writer is running"}
        try:
            return run()
        finally:
            meta.execute("SELECT pg_advisory_unlock(%s)", (FOLLOW_LOCK,))


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.pg.generic_records")
    ap.add_argument("command", choices=("follow", "build", "refresh", "indexes", "labels"))
    ap.add_argument("--dsn")
    ap.add_argument("--schema")
    ap.add_argument("--workers", type=int, default=None,
                    help="connections reading at once (default: PLX_BIZ_READ_WORKERS, else "
                         "every core)")
    ap.add_argument("--uncovered", action="store_true",
                    help="build: only the types no curated table reads, no Rel* mirrors")
    ap.add_argument("--mirrors", action="store_true",
                    help="build --uncovered: the Rel* raw relational mirrors too")
    ap.add_argument("--business", action="store_true",
                    help="build --uncovered: the curated tables' types too, each system's "
                         "copy its own record (only the comms tables' types left out)")
    ap.add_argument("--narrow", action="store_true",
                    help="build: allow leaving out types the served records hold")
    ap.add_argument("--skip-prefix", action="append", default=[],
                    help="build: leave out the types whose name starts so (e.g. RelSage)")
    args = ap.parse_args(argv)
    from operating.pg import config
    dsn = args.dsn or config.dsn()
    if args.command == "follow":   # the unit's job (plx-generic-records.service)
        bv._stop_on_term()   # SIGTERM unwinds: staging tables dropped, served ones kept
        heartbeat = bv._heartbeat(dsn)
        try:
            out = follow_run(dsn, bv.today(), args.schema, heartbeat=heartbeat)
        finally:
            heartbeat.stop()
        print(json.dumps(out, default=str))
        if not out.get("skipped"):
            import os
            state_dir = os.environ.get("PLX_INGEST_STATE") or os.environ.get("PLX_STATE_DIR")
            if state_dir:
                from operating.ops_alarms_timers import record_unit_ok
                record_unit_ok(state_dir, "plx-generic-records.service")
        return 0
    if args.command == "build":
        from ontology.schema import load_schema
        from operating.ontology_tools_identity import SchemaView

        def run() -> Any:
            gv.build_catalog(dsn, SchemaView.from_compiled(load_schema()), args.schema)
            return build(dsn, args.schema, args.workers, uncovered=args.uncovered,
                         mirrors=args.mirrors, skip_prefixes=args.skip_prefix,
                         business=args.business, narrow=args.narrow)
        out = _locked(dsn, run)
    elif args.command == "indexes":
        out = {"indexes": ensure_indexes(dsn, args.schema)}
    elif args.command == "labels":
        out = _locked(dsn, lambda: relabel(dsn, args.schema))
    else:
        out = _locked(dsn, lambda: refresh(dsn, args.schema))
    print(json.dumps(out, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
