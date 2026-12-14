"""``other_records`` and ``other_record_links``: the contracted way to read every record type no
curated view holds, as PLAIN guarded views (``door.view_ddl``) over the built ``records`` and
``record_links`` tables. Nothing is materialized: no table of 9M rows, no daily rebuild, no WAL
beyond a narrow side table, and the views are never a ``business_views.VIEWS`` entry, so
``stale_views`` and every build skip them (they are made by ``generic_views.make_views``, after
``generic_records`` built or refreshed its tables and at ``sql_views install``).

The contract, by the door and the expressions of the views (nothing is copied):
* Permissions: the views read ``records.access_class`` and ``col_class`` through the one door
  (``door.held_class_sql``): a row's class holds its audience keys, its record markings and the
  people exclusion's owner-only key. ``fields`` is always masked: a reader lacking the marking
  of a marked cell reads ``fields_open`` (the cells marked no more than the record) in its
  place, exactly as ``records`` does, and never a partial marked value. Only records of
  business systems (``records.biz``) are served. A link is served by its own class (both ends'
  and its evidence's), settled tiers only (no lead), never a lead.
* Covered types are derived from the registry, never listed (``held_types``): a type some
  registered view reads as its head type (and every read type of a ``covers=False`` view) is
  a curated view's. The list is written into the views at ``make_views``, so a curated view
  added later takes its type out at the next make (after a deploy: the records refresh's, or
  ``sql_views install``).
* One row per real thing: a twin cluster (``record_types.identity_links``, verified/reviewed
  links) shows its representative copy (``other_records_side.dup_of``), its systems all listed
  in ``source_systems``; a record of such a type not yet decided is not shown.
* Class: ``pilot`` is the BC-only rule over the record's source binding
  (``record_class.PILOT_PREFIXES``), ``is_test`` the named test rules over its label
  (``test_records.is_test``), decided by ``refresh`` into the side table (a record not decided at
  its current ``ver`` is ``unknown``, never guessed real).
* Unknown is NULL: a declared blank (``business_views_contract.BLANKS``: by source binding and
  field path; a ``0`` in a date field) is removed from ``fields``, with its currency and unit, by
  the view's expression, for the rules whose binding falls in a type the view serves (``blank_sql``:
  none for the numeric rules today, the Sage date rule for 4 types).

``refresh`` is incremental and bounded: a window of ``SCAN`` record ids from a cursor per run
(wrapping), deciding the records whose side row is missing or older than their ``ver``;
``python3 -m operating.pg.other_records refresh|status``.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from typing import Any, Sequence

from operating.pg import business_views_contract as contract
from operating.pg import record_class as rc

NAME, LINKS = "other_records", "other_record_links"
SIDE, CURSOR = "other_records_side", "other_records_cursor"
SIDE_DDL = """CREATE TABLE IF NOT EXISTS {s}.other_records_side (
    rid bigint PRIMARY KEY, ver bigint NOT NULL, is_test boolean NOT NULL, dup_of bigint,
    systems text)"""
CURSOR_DDL = """CREATE TABLE IF NOT EXISTS {s}.other_records_cursor (
    k boolean PRIMARY KEY DEFAULT true CHECK (k), rid bigint NOT NULL DEFAULT 0, swept_at text)"""
SCAN = int(os.environ.get("PLX_OTHER_RECORDS_SCAN", "500000"))      # record ids per run
SECONDS = float(os.environ.get("PLX_OTHER_RECORDS_SECONDS", "90"))  # a run's time budget
CAP = int(os.environ.get("PLX_OTHER_RECORDS_CLUSTER", "200"))  # copies of a twin cluster decided
HOPS = 4   # identity-link hops followed from a record decided in a window
TIERS = rc.USE_TIERS
RECORD_COLS = ("record_type", "label", "record_date", "first_seen", "updated_at", "fields",
               "pilot", "is_test", "record_class", "source_systems")
DOC = ("every record of a type NO curated view holds (Sage GL, AR and AP journals, assembly "
       "components, shipment lines, FileMaker and Portal records, BC ledger entries ...), one row "
       "per real thing (source_systems lists every system holding it), classed. A curated view "
       "of the type is preferred (record_types.tables says). Filter record_type = '<Type>' first.")
COLUMN_DOCS = {
    "record_type": "text: the record type (always filter on it; record_types lists the types)",
    "label": "text: its display name or number",
    "record_date": "text YYYY-MM-DD: its date of record (the first of record_types.date_fields; "
                   "where that date's role is stamp it is only the day the source last wrote "
                   "the row)",
    "first_seen": "text: when it was first captured", "updated_at": "text: when it last changed",
    "fields": "jsonb: field -> value, the authority-first value of each field the reader may "
              "read (money beside fields->>'name_currency', quantities beside "
              "fields->>'name_unit'); a field nobody filled (a source's default) is absent, "
              "never 0; a cell marked finance, pii or the like is absent for a reader lacking "
              "the marking, never partly shown",
    "pilot": rc.PILOT_DOC,
    "is_test": "boolean: a test rule marks the record (NULL: not decided yet, record_class "
               "unknown)",
    "record_class": rc.RECORD_CLASS_DOC,
    "source_systems": "text: the system holding it (bc, filemaker, portal, sage ...), every "
                      "system when twins are one row",
}
LINK_DOC = ("the settled links (never a lead) of the records other_records holds: a record's "
            "link type, the record at its other end (to_handle joins any view's handle) and its "
            "tier; the same door as the records")


def held_types(skip: Sequence[str] = (NAME, LINKS)) -> frozenset[str]:
    """The types a registered view holds: each one's head type (``View.reads[0]``), and every
    type a view of only some of its types (``covers=False``) reads. From the registry at call
    time: a curated view added later takes its type out."""
    from operating.pg import business_views as bv
    out: set[str] = set()
    for name, v in bv.VIEWS.items():
        if name in skip or not v.reads:
            continue
        out.add(v.reads[0])
        if not v.covers:
            out.update(v.reads)
    return frozenset(out)


def _lit(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _array(values: Sequence[str]) -> str:
    return "ARRAY[" + ", ".join(_lit(v) for v in sorted(values)) + "]::text[]"


def _served(held: frozenset[str]) -> str:
    return f"(t.biz AND NOT (t.type = ANY({_array(held)})))"


def _of_binding(column: str, blank: contract.Blank) -> str:
    b = blank.binding
    if b.endswith((".", "_")):
        return f"left({column}, {len(b)}) = {_lit(b)}"
    return f"{column} = {_lit(b)}"


def blank_sql(pg: Any, s: str, held: frozenset[str]) -> str:
    """The expression over ``t."fields"`` that leaves out each declared blank
    (``contract.BLANKS``, the date 0 only) of the types served, for the rules whose binding one of those types'
    sources falls in; ``t."fields"`` itself when none does. The rule's keys: the properties
    whose source path is the rule's (``value_fields``), or every date field of the type; a
    removed key takes its ``_currency`` and ``_unit`` with it."""
    types = [(t, srcs or [], flds or []) for t, srcs, flds in pg.execute(
        f"SELECT type, sources, fields FROM {s}.record_types WHERE NOT (type = ANY(%s))",
        (sorted(held),))]
    parts: list[str] = []
    for blank in contract.BLANKS:
        if blank.when:   # conditional on another cell: read per record (declared_blank) only
            continue
        if blank.kind == contract.DATE:
            cond = "v IN (" + ", ".join(_lit(v) for v in blank.values) + ")"
        else:
            cond = ("(CASE WHEN v ~ '^-?[0-9]+(\\.[0-9]+)?$' THEN v::numeric END) IN ("
                    + ", ".join(str(contract.to_decimal(v)) for v in blank.values) + ")")
        paths = set(blank.fields)
        props = {r[0] for r in pg.execute(
            "SELECT DISTINCT property FROM ontology.value_fields WHERE field_path = ANY(%s)",
            (sorted(paths),))} if paths else set()
        pairs = []
        for type_, sources, fields in types:
            if not any(contract._of_binding(blank, x) for x in sources):
                continue
            fields = json.loads(fields) if isinstance(fields, str) else fields
            for f in fields:
                name = f.get("name")
                if name and (f.get("kind") in ("date", "timestamp") if blank.kind == contract.DATE
                             else name in props):
                    pairs.append((type_, name))
        if pairs:
            vals = ", ".join(f"({_lit(a)}, {_lit(b)})" for a, b in sorted(pairs))
            parts.append(f"({_of_binding('t.source', blank)} AND EXISTS (SELECT 1 FROM (VALUES "
                         f"{vals}) kv(ty, key) WHERE kv.ty = t.type AND kv.key = e.k) AND {cond})")
    if not parts:
        return 't."fields"'
    return ('t."fields" - ARRAY(SELECT x FROM jsonb_each_text(t."fields") e(k, v), LATERAL '
            "unnest(ARRAY[e.k, e.k || '_currency', e.k || '_unit']) x WHERE "
            + " OR ".join(parts) + ")")


JOIN = "LEFT JOIN {s}.other_records_side o ON o.rid = t.rid AND o.ver = t.ver"
PILOT = "(" + " OR ".join(f"left(t.source, {len(p)}) = {_lit(p)}" for p in rc.PILOT_PREFIXES) + ")"


def record_exprs(fields_expr: str) -> dict[str, str]:
    return {
        "record_type": "t.type", "updated_at": "t.changed_at", "source_systems":
            "COALESCE(o.systems, t.system)", "fields": fields_expr,
        "pilot": f"COALESCE({PILOT}, false)", "is_test": "o.is_test",
        "record_class": ("CASE WHEN o.rid IS NULL THEN 'unknown' WHEN o.is_test THEN 'test' "
                         "WHEN COALESCE(t.source, '') = '' THEN 'unknown' WHEN " + PILOT +
                         " THEN 'pilot' ELSE 'real' END")}


def record_also(held: frozenset[str], s: str) -> list[str]:
    return [_served(held), "o.dup_of IS NULL",
            f"(o.rid IS NOT NULL OR NOT (t.type IN (SELECT x.type FROM {s}.record_types x WHERE "
            "cardinality(x.identity_links) > 0)))"]


def link_also(held: frozenset[str]) -> list[str]:
    return ["t.biz", f"NOT (t.from_type = ANY({_array(held)}))",
            "t.tier = ANY(" + _array(TIERS) + ")"]


# --------------------------------------------------------------------------- refresh

def ensure(write: Any, s: str) -> None:
    for name, ddl in ((SIDE, SIDE_DDL), (CURSOR, CURSOR_DDL)):
        if write.execute("SELECT to_regclass(%s)", (f"{s}.{name}",)).fetchone()[0] is None:
            write.execute(ddl.format(s=s))


def refresh(write: Any, s: str, *, scan: int = SCAN, seconds: float = SECONDS) -> dict[str, Any]:
    """Decide the next window of ``scan`` record ids (``is_test``): the records of the types
    served whose side row is missing or older than their ``ver``; the cursor wraps at the end.
    The window and its cursor commit first (bounded by ``scan`` ids and ``seconds``; side rows
    of records that no longer exist in the window are dropped), then the twins of the records
    decided (``_twins``) in a time box of their own, so a twin failure never undoes the window.
    Run it on an autocommit connection. Returns what it did; writes only the side table and
    the cursor."""
    from operating import test_records as tr
    started = time.monotonic()
    ensure(write, s)
    held = held_types()
    named = tr.listed(None)
    with write.transaction():
        write.execute(f"SET LOCAL statement_timeout = {int(seconds * 1000)}")
        write.execute(f"INSERT INTO {s}.{CURSOR} (k) VALUES (true) ON CONFLICT DO NOTHING")
        (cur,) = write.execute(f"SELECT rid FROM {s}.{CURSOR}").fetchone()
        (top,) = write.execute(f"SELECT max(rid) FROM {s}.records").fetchone()
        if top is None:
            return {"examined": 0, "cursor": 0}
        rows = write.execute(
            f"SELECT t.rid, t.ver, t.label, t.system, t.type FROM {s}.records t LEFT JOIN "
            f"{s}.{SIDE} o ON o.rid = t.rid AND o.ver = t.ver WHERE t.rid > %s AND "
            f"t.rid <= %s AND {_served(held)} AND o.rid IS NULL", (cur, cur + scan)).fetchall()
        done = [(rid, ver, tr.is_test([label], named=named), system)
                for rid, ver, label, system, _type in rows]
        with write.cursor() as c:
            c.executemany(
                f"INSERT INTO {s}.{SIDE} (rid, ver, is_test, systems) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (rid) DO UPDATE SET ver = excluded.ver, is_test = excluded.is_test, "
                "systems = excluded.systems, dup_of = NULL", done)
        write.execute(
            f"DELETE FROM {s}.{SIDE} o WHERE o.rid > %s AND o.rid <= %s AND NOT EXISTS "
            f"(SELECT 1 FROM {s}.records t WHERE t.rid = o.rid)", (cur, cur + scan))
        nxt = cur + scan if cur + scan < top else 0
        write.execute(f"UPDATE {s}.{CURSOR} SET rid = %s, swept_at = CASE WHEN %s::bigint = 0 "
                      "THEN %s ELSE swept_at END",
                      (nxt, nxt, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
    seeds: dict[str, list[int]] = {}
    for rid, _ver, _label, _system, type_ in rows:
        seeds.setdefault(type_, []).append(rid)
    out: dict[str, Any] = {"examined": len(done), "cursor": nxt}
    try:
        out["twins"] = _twins(write, s, held, seeds, seconds)
    except Exception as exc:   # a twin pass never undoes the window; the rows stay visible
        logging.getLogger(__name__).warning("other_records twins: %s: %s", type(exc).__name__,
                                            str(exc).strip())
        out["twins_error"] = type(exc).__name__
    out["seconds"] = round(time.monotonic() - started, 1)
    return out


def _twins(write: Any, s: str, held: frozenset[str], seeds: dict[str, list[int]],
           seconds: float = SECONDS) -> int:
    """The twin clusters touched by the records decided in this window (``seeds``, by type),
    for the types served that have identity links (``record_types.identity_links``; verified/
    reviewed links): from each seed the identity links are followed ``HOPS`` hops; per cluster
    the representative copy (the business views' listing: by source binding, then the lowest id)
    shows, every other copy is ``dup_of`` it and the representative's ``systems`` lists every
    copy's. A cluster over ``CAP`` members, or not closed within ``HOPS``, is left undecided
    (every copy shows) and logged. One transaction with its own time limit."""
    from operating.pg import business_views as bv
    log = logging.getLogger(__name__)
    changed = 0
    with write.transaction():
        write.execute(f"SET LOCAL statement_timeout = {int(seconds * 1000)}")
        types = [(t, ids) for t, ids in write.execute(
            f"SELECT type, identity_links FROM {s}.record_types WHERE "
            "cardinality(identity_links) > 0 AND NOT (type = ANY(%s)) AND type = ANY(%s)",
            (sorted(held), sorted(seeds)))]
        for type_, link_types in types:
            args = (type_, type_, list(link_types), list(bv.IDENTITY_TIERS))
            sql = (f"SELECT from_rid, to_rid FROM {s}.record_links WHERE from_type = %s AND "
                   "to_type = %s AND link_type = ANY(%s) AND tier = ANY(%s) AND biz AND ")
            members = set(seeds[type_])
            frontier = list(members)
            edges: set[tuple[int, int]] = set()
            for _hop in range(HOPS):
                if not frontier or len(members) > 4 * SCAN:
                    break
                ids = list(frontier)
                new = []
                for col in ("from_rid", "to_rid"):
                    for a, b in write.execute(sql + f"{col} = ANY(%s)", args + (ids,)):
                        edges.add((a, b))
                        for x in (a, b):
                            if x not in members:
                                members.add(x)
                                new.append(x)
                frontier = new
            open_ends = set(frontier)
            recs = {rid: (src, system) for rid, src, system in write.execute(
                f"SELECT rid, source, system FROM {s}.records WHERE rid = ANY(%s) AND type = %s "
                "AND biz", (list(members), type_))}
            parent = {r: r for r in recs}

            def find(x: int) -> int:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x
            for a, b in edges:
                if a in recs and b in recs:
                    parent[find(a)] = find(b)
            groups: dict[int, list[int]] = {}
            for r in recs:
                groups.setdefault(find(r), []).append(r)
            want: dict[int, tuple[int | None, str | None]] = {}
            for members_of in groups.values():
                if len(members_of) > CAP or open_ends.intersection(members_of):
                    log.warning("other_records: a %s twin cluster of %d copies is over the "
                                "bound (%d members, %d hops) and is left undecided",
                                type_, len(members_of), CAP, HOPS)
                    for r in members_of:
                        want[r] = (None, None)
                    continue
                rep = min(members_of, key=lambda r: (recs[r][0] or "", r))
                systems = ",".join(sorted({recs[r][1] for r in members_of if recs[r][1]}))
                for r in members_of:
                    want[r] = (None if r == rep else rep, systems if r == rep else None)
            have = {rid: (dup, systems) for rid, dup, systems in write.execute(
                f"SELECT rid, dup_of, systems FROM {s}.{SIDE} WHERE rid = ANY(%s)",
                (list(recs),))}
            for rid, (dup, systems) in want.items():
                if rid in have and (dup != have[rid][0] or (
                        dup is None and systems is not None and systems != have[rid][1])):
                    write.execute(f"UPDATE {s}.{SIDE} SET dup_of = %s, systems = COALESCE(%s, "
                                  "systems) WHERE rid = %s", (dup, systems, rid))
                    changed += 1
    return changed


def status(write: Any, s: str) -> dict[str, Any]:
    ensure(write, s)
    cur = write.execute(f"SELECT rid, swept_at FROM {s}.{CURSOR}").fetchone()
    (n,) = write.execute(f"SELECT count(*) FROM {s}.{SIDE}").fetchone()
    return {"cursor": cur[0] if cur else 0, "last_full_sweep": cur[1] if cur else None,
            "decided": n}


def main(argv: Sequence[str] | None = None) -> int:
    import psycopg
    from operating.pg import business_views as bv, config
    ap = argparse.ArgumentParser(prog="python3 -m operating.pg.other_records")
    ap.add_argument("command", choices=("refresh", "status"))
    ap.add_argument("--dsn")
    ap.add_argument("--scan", type=int, default=SCAN)
    args = ap.parse_args(argv)
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as write:
        out = refresh(write, bv.SCHEMA, scan=args.scan) if args.command == "refresh" \
            else status(write, bv.SCHEMA)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
