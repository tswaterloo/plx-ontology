"""How full each column of the business views is (contract C6, ``biz.column_health``,
migration 0060; master plan RC6 / G5): measured after the refresh built a view, so a feature
built on a column nobody profiled (a 255-character preview, a 100% NULL due date) shows
itself in data, not in a sweep.

Per view, ONE statement over the view (the comms views on a 2% ``TABLESAMPLE``): per column
the fill (share of rows not NULL), the distinct count (scalar columns), ``cut_share`` (the
share of filled text values exactly at the column's largest length, when values differ in
length and several different values stop at that one length: the shape of a cut preview; a
code column of one fixed length reads 0; the reader of the health judges the number, no list
of suspect lengths here), and up to ``TOP`` short values with their counts. ``top_values`` is NULL for a column a marking may hide on some rows
(``biz.col_classes`` marks of the view's own column classes) and for every comms view (its
rows are per mailbox): the table is readable without the door, so it holds no value a
reader could not read.

A view's declared grain (contract C1, ``business_views.view(grain=...)``) is measured beside
its columns in one more statement (``business_views_contract.grain_sql``) and kept as a row of
kind ``grain`` named ``(grain) <columns>``: fill = the share of rows with a complete key,
distinct_n = the keys, cut_share = the share of rows missing a key part, top_share = the share
of keyed rows whose key another row holds, top_values = those counts. A grain that does not
hold is said there and in the log, never a failed build. A key part whose NULL is a value of
the key (``business_views_contract.GRAIN_NULLABLE``) never makes a row incomplete, and a view
declaring rows its source holds twice (``SOURCE_DUPLICATES``) carries that evidence in the
reading's top_values.

Every property whose copies a view's last build listed (``value_copies``) has its plain copies
count: a row of kind ``copies`` named ``(copies) <property>``, from ``biz.state.notes['copies']``:
fill = the share of the view's rows listing two or more copies' statements of it, top_share =
the share of those whose copies state more than one value (the column reading it is then
empty), distinct_n = those rows. Counts only, never a value, no class of disagreement.

Every number column (money, a measured quantity) also has its zero reading (contract C5,
``business_views_zeros``): a row of kind ``zero`` named ``(zero) <column>``, fill = the share of
the rows stating it that state 0, top_share = the largest one source system's share,
top_values = the counts per system and the column's declared decision. The ops check
``zero_defaults`` breaches when a column reads at or above ``ZERO_SHARE`` with no decision, or
when an ``AMBIGUOUS`` column's live zero share moves more than ``ZERO_DRIFT`` from declared.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Iterable, Mapping, Sequence

from operating.pg import business_views_units as units
from operating.pg import business_views_zeros as zeros
from operating.pg.business_views_contract import (GRAIN_KIND, SOURCE_DUPLICATES, grain_column,
                                                  grain_nullable, grain_reading, grain_sql)
from operating.pg.business_views_links import (LINK_DROP, LINK_KIND, link_basis, link_column,
                                               link_drops, link_reading, link_sql, links_of)

SAMPLE_PERCENT = 2   # the comms views: millions of rows, measured on a sample (stated: rows)
TOP = 12             # most common values kept per column (Ask spec R3: up to 12 short values)
SHORT = 64           # a value longer than this is not a "short value" (R3): not listed
EXTRA = ("comms_findings",)   # biz tables measures read that are not business views
_SCALAR = {"text", "character varying", "integer", "bigint", "numeric", "double precision",
           "real", "smallint", "boolean", "date", "timestamp with time zone",
           "timestamp without time zone"}
_TEXT = {"text", "character varying"}
_NUMBER = {"integer", "bigint", "numeric", "double precision", "real", "smallint"}
_DATE = {"date", "timestamp with time zone", "timestamp without time zone"}


def kind_of(data_type: str) -> str | None:
    """The column's kind as health states it (from its declared type, nothing read)."""
    return ("date" if data_type in _DATE else "number" if data_type in _NUMBER else
            "text" if data_type in _TEXT else "flag" if data_type == "boolean" else None)


def _columns(conn: Any, schema: str, view: str) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
        (schema, view)).fetchall()]


def _marked(conn: Any, schema: str, view: str, has_col_class: bool) -> set[str]:
    """Columns some row of the view carries a marking for (their values may be hidden)."""
    if not has_col_class:
        return set()
    return {r[0] for r in conn.execute(
        f"SELECT DISTINCT jsonb_object_keys(c.marks) FROM {schema}.col_classes c "
        f"WHERE c.id IN (SELECT DISTINCT col_class FROM {schema}.{view})").fetchall()}


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def statement(schema: str, view: str, cols: Sequence[tuple[str, str]], sampled: bool,
              hide: set[str]) -> str:
    """The one statement measuring every column of ``view`` (module doc): one pass for the
    counts and longest lengths, one for the rows at those lengths, one per listed column
    for its most common values; each column's result is one jsonb array
    ``[name, fill, distinct_n, top_values, cut_share, kind, min, max, top_share]`` of the
    single row returned."""
    src = f"{schema}.{_q(view)}" + (f" TABLESAMPLE SYSTEM ({SAMPLE_PERCENT})" if sampled else "")
    aggs, cuts, outs = ["count(*) AS n"], ["0 AS z"], []
    for i, (name, kind) in enumerate(cols):
        c = _q(name)
        scalar, text = kind in _SCALAR, kind in _TEXT
        aggs.append(f"count({c}) AS f{i}")
        aggs.append(f"count(DISTINCT {c}) AS d{i}" if scalar else f"NULL::bigint AS d{i}")
        aggs.append(f"max(length({c})) AS m{i}, min(length({c})) AS l{i}" if text
                    else f"NULL::int AS m{i}, NULL::int AS l{i}")
        cuts.append(f"count(*) FILTER (WHERE length({c}) = a.m{i}) AS k{i}, count(DISTINCT {c}) "
                    f"FILTER (WHERE length({c}) = a.m{i}) AS u{i}" if text
                    else f"NULL::bigint AS k{i}, NULL::bigint AS u{i}")
        top = ("NULL::jsonb" if not scalar or name in hide or sampled else
               f"(SELECT jsonb_agg(jsonb_build_array(v, cnt)) FROM (SELECT {c}::text AS v, "
               f"count(*) AS cnt FROM s WHERE {c} IS NOT NULL AND length({c}::text) <= {SHORT} "
               f"GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT {TOP}) t)")
        # range facts (G8): the smallest and largest of a date or number column no marking may
        # hide, and the share of filled rows holding the commonest value; none for a sample
        ranged = kind_of(kind) in ("date", "number") and name not in hide and not sampled
        aggs.append(f"min({c})::text AS lo{i}, max({c})::text AS hi{i}" if ranged
                    else f"NULL::text AS lo{i}, NULL::text AS hi{i}")
        share = (f"(SELECT max(cnt)::float8 FROM (SELECT count(*) AS cnt FROM s WHERE {c} IS "
                 f"NOT NULL GROUP BY {c}) g) / nullif(a.f{i}, 0)"
                 if scalar and not sampled else "NULL::float8")
        outs.append(f"jsonb_build_array({name!r}::text, a.f{i}::float8 / nullif(a.n, 0), a.d{i}, "
                    f"{top}, CASE WHEN a.m{i} > a.l{i} AND k.u{i} >= 2 THEN k.k{i}::float8 / "
                    f"nullif(a.f{i}, 0) ELSE 0 END, {'NULL' if kind_of(kind) is None else repr(kind_of(kind))}::text, a.lo{i}, a.hi{i}, "
                    f"{share})")
    return (f"WITH s AS MATERIALIZED (SELECT * FROM {src}), a AS (SELECT {', '.join(aggs)} "
            f"FROM s), k AS (SELECT {', '.join(cuts)} FROM s, a) SELECT {', '.join(outs)} "
            "FROM a, k")


def measured(conn: Any, schema: str, view: str, sampled: bool) -> list[list[Any]] | None:
    """Per column of ``view``: [name, fill, distinct_n, top_values, cut_share, kind, min,
    max, top_share] (ONE statement); None when the view has no table."""
    cols = _columns(conn, schema, view)
    if not cols:
        return None
    hide = _marked(conn, schema, view, any(c == "col_class" for c, _k in cols))
    return list(conn.execute(statement(schema, view, cols, sampled, hide)).fetchone())


def export(conn: Any, schema: str, views: Iterable[str], comms: Iterable[str]
           ) -> dict[str, dict[str, dict[str, Any]]]:
    """{view: {column: {fill, distinct_n, cut_share}}} measured now, written nowhere: the
    nightly column-health export the fill test reads (no values in it)."""
    comms = set(comms)
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for view in views:
        got = measured(conn, schema, view, view in comms)
        if got is None:
            continue
        out[view] = {c: {"fill": None if f is None else round(float(f), 4), "distinct_n": d,
                         "cut_share": None if k is None else round(float(k), 4)}
                     for c, f, d, _top, k, _kind, _lo, _hi, _share in got}
    return out


def typed(view: str, cols: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """``cols`` (name, information_schema type) with the view registry's own column kind where
    the view is registered: money and quantity are both ``numeric`` in the database, so what a
    column is (money, quantity, text) is the registry's, never the type's."""
    from operating.pg import business_views as bv
    registered = bv.VIEWS.get(view)
    kinds = {c.name: c.kind for c in registered.cols} if registered is not None else {}
    return [(n, kinds.get(n, t)) for n, t in cols]


def _unit_rows(conn: Any, schema: str, view: str, cols: Sequence[tuple[str, str]]
               ) -> list[tuple[str, dict[str, Any]]]:
    """(row name, reading) per quantity column of ``view`` (contract C4); a gap is said in the
    log, never a failed measure."""
    paired = units.pairing(view, typed(view, cols))
    if not paired:
        return []
    siblings = {c: d for c, (how, d) in paired.items() if how == units.SIBLING}
    counts: dict[str, tuple[int, int]] = {}
    if siblings:
        try:
            with conn.transaction():
                got = conn.execute(units.units_sql(schema, view, siblings)).fetchone()
            counts = {c: (got[2 * i], got[2 * i + 1]) for i, c in enumerate(siblings)}
        except Exception as exc:  # noqa: BLE001 - the pairing is still kept, its counts are not
            logging.getLogger(__name__).warning("%s: units unmeasured: %s", view,
                                                type(exc).__name__)
    out = []
    for col, (how, detail) in paired.items():
        out.append((units.unit_column(col), units.unit_reading(how, detail, *counts.get(
            col, (None, None)))))
    gap = [c for c, (how, _d) in paired.items() if how == units.NONE]
    if gap:
        logging.getLogger(__name__).warning("%s: quantity columns with no unit: %s", view,
                                            ", ".join(gap))
    return out


def _link_rows(conn: Any, schema: str, view: str, cols: Sequence[tuple[str, str]]
               ) -> list[tuple[str, dict[str, Any]]] | None:
    """(row name, reading) per link column of ``view`` (contract C6), each with the previous
    reading's shares carried from the row it replaces; None when the links could not be
    measured this run (said): their old rows, the baseline, are then kept."""
    links = links_of(typed(view, cols), view)
    if not links:
        return []
    previous = {r[0]: {"non_null": r[1], "match": r[2]} for r in conn.execute(
        f'SELECT "column", fill, top_share FROM {schema}.column_health WHERE view = %s '
        "AND kind = %s", (view, LINK_KIND)).fetchall()}
    try:
        with conn.transaction():
            got = conn.execute(link_sql(schema, view, links)).fetchone()
    except Exception as exc:  # noqa: BLE001 - e.g. the target view is not built yet
        logging.getLogger(__name__).warning("%s: links unmeasured: %s", view, type(exc).__name__)
        return None
    out = []
    for i, (col, target) in enumerate(links.items()):
        name = link_column(col, target)
        out.append((name, link_reading(got[0], got[1 + 2 * i], got[2 + 2 * i],
                                       previous.get(name), link_basis(view, links, got, col))))
    return out


def _zero_rows(conn: Any, schema: str, view: str, cols: Sequence[tuple[str, str]]
               ) -> list[tuple[str, dict[str, Any]]]:
    """(row name, reading) per number column of ``view`` (contract C5): how often it is 0, per
    source system where the view names them; a column reading zero-prone with no decision is
    said in the log, never a failed measure."""
    nums = zeros.number_columns(typed(view, cols))
    if not nums:
        return []
    by_system = any(n == "source_systems" for n, _t in cols)
    try:
        with conn.transaction():
            got = conn.execute(zeros.zeros_sql(schema, view, nums, by_system)).fetchall()
    except Exception as exc:  # noqa: BLE001 - the columns' health is still kept
        logging.getLogger(__name__).warning("%s: zeros unmeasured: %s", view,
                                            type(exc).__name__)
        return []
    out = []
    for i, col in enumerate(nums):
        groups = {r[0]: (r[1], r[2 + 2 * i], r[3 + 2 * i]) for r in got}
        out.append((zeros.zero_column(col), zeros.zero_reading(view, col, groups)))
    loud = [n.removeprefix("(zero) ") for n, r in out if r["top_values"]["undeclared"]]
    if loud:
        logging.getLogger(__name__).warning("%s: zero-prone columns with no decision: %s",
                                            view, ", ".join(loud))
    return out


COPIES_KIND = "copies"


def _copies_rows(conn: Any, schema: str, view: str) -> list[tuple[str, dict[str, Any]]]:
    """(row name, reading) per property the view's last build listed copies of
    (``business_views_access.count_copies``, kept in ``<schema>.state.notes['copies']``). A
    view built before the count: none."""
    got = conn.execute(f"SELECT rows, notes FROM {schema}.state WHERE view = %s",
                       (view,)).fetchone()
    if got is None:
        return []
    rows, notes = got
    if isinstance(notes, str):
        try:
            notes = json.loads(notes)
        except ValueError:
            logging.getLogger(__name__).warning("%s: state notes unreadable: no copies count",
                                                view)
            return []
    out = []
    for column, n in sorted(((notes or {}).get("copies") or {}).items()):
        listed, differ = int(n.get("rows", 0)), int(n.get("differ", 0))
        out.append((f"(copies) {column}", {
            "fill": round(listed / rows, 6) if rows else None,
            "top_share": round(differ / listed, 6) if listed else None,
            "distinct_n": differ, "top_values": {"rows": rows, "listed": listed,
                                                 "differ": differ}}))
    return out


def measure(conn: Any, schema: str, views: Iterable[str], comms: Iterable[str],
            grains: Mapping[str, Sequence[str]] | None = None) -> dict[str, int]:
    """Measure ``views`` (``comms``: the ones measured on a sample, values never kept) and
    replace their rows in ``<schema>.column_health``; returns the columns measured per view.
    A view not built (no table) is left out and said so in the result as -1. ``grains``:
    {view: its declared grain}, each measured and kept as its ``grain`` row (module doc)."""
    comms = set(comms)
    out: dict[str, int] = {}
    for view in views:
        cols = _columns(conn, schema, view)
        if not cols:
            out[view] = -1
            continue
        sampled = view in comms
        hide = _marked(conn, schema, view, any(c == "col_class" for c, _k in cols))
        got = list(conn.execute(statement(schema, view, cols, sampled, hide)).fetchone())
        grain, held = tuple((grains or {}).get(view) or ()), None
        try:   # a grain unreadable (a table built before its key column) is said, never fatal
            if grain:
                with conn.transaction():
                    held = grain_reading(*conn.execute(grain_sql(
                        schema, view, grain, grain_nullable(view, grain))).fetchone(),
                        declared=SOURCE_DUPLICATES.get(view))
        except Exception as exc:  # noqa: BLE001 - the columns' health is still kept
            logging.getLogger(__name__).warning("%s: grain %s unmeasured: %s", view, grain,
                                                type(exc).__name__)
        link_rows = None if sampled else _link_rows(conn, schema, view, cols)
        extra = [] if sampled else [(n, r, units.UNIT_KIND) for n, r in
                                    _unit_rows(conn, schema, view, cols)] + [
            (n, r, LINK_KIND) for n, r in link_rows or ()] + [
            (n, r, zeros.ZERO_KIND) for n, r in _zero_rows(conn, schema, view, cols)] + [
            (n, r, COPIES_KIND) for n, r in _copies_rows(conn, schema, view)]
        with conn.transaction():   # links unmeasured this run keep their previous rows
            conn.execute(f"DELETE FROM {schema}.column_health WHERE view = %s"
                         + (" AND kind IS DISTINCT FROM 'link'" if link_rows is None
                            and links_of(typed(view, cols), view) else ""), (view,))
            for name, r, kind in extra:
                conn.execute(
                    f'INSERT INTO {schema}.column_health (view, "column", fill, distinct_n, '
                    "top_values, kind, top_share, measured_at) VALUES (%s, %s, %s, %s, %s, %s, "
                    "%s, now())", (view, name, r["fill"], r.get("distinct_n"),
                                   json.dumps(r["top_values"]), kind, r.get("top_share")))
            for col, fill, distinct_n, top, cut_share, kind, low, high, share in got:
                conn.execute(
                    f'INSERT INTO {schema}.column_health (view, "column", fill, distinct_n, '
                    "top_values, cut_share, kind, min_value, max_value, top_share, measured_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())",
                    (view, col, fill, distinct_n, None if top is None else json.dumps(top),
                     cut_share, kind, low, high, share))
            if held is not None:
                conn.execute(
                    f'INSERT INTO {schema}.column_health (view, "column", fill, distinct_n, '
                    "top_values, cut_share, kind, top_share, measured_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())",
                    (view, grain_column(grain), held["fill"], held["distinct_n"],
                     json.dumps(held["top_values"]), held["cut_share"], GRAIN_KIND,
                     held["top_share"]))
        if held is not None and (held["cut_share"] or held["top_share"]):
            logging.getLogger(__name__).warning(
                "%s: grain %s does not hold: %s", view, grain, json.dumps(held["top_values"]))
        out[view] = len(got)
    return out


def alarm_checks(conn: Any, schema: str = "biz") -> list[dict[str, Any]]:
    """The ops checks ``link_coverage`` (contract C6): breach when a link's non-null or match
    share fell by more than ``LINK_DROP`` against the reading before it (held in the link's own
    row), or its share is under its declared floor (``LINK_FLOORS``, held in the same row); and
    ``zero_defaults`` (contract C5): breach when a number column reads 0 on at least
    ``ZERO_SHARE`` of its value rows and ``business_views_zeros`` declares no decision for it,
    or an ``AMBIGUOUS`` column's live zero share moved more than ``ZERO_DRIFT`` from its
    declared share (judged against the code's declarations now, so a decision landed clears it
    without a rebuild). Each is an ``unknown`` that says so when the readings cannot be read,
    never an ``ok``."""
    from operating.ops_health import _check
    out = []
    try:
        rows = conn.execute(
            f'SELECT view, "column", fill, top_share, top_values FROM {schema}.column_health '
            "WHERE kind = %s ORDER BY view, \"column\"", (LINK_KIND,)).fetchall()
    except Exception as exc:  # noqa: BLE001 - said as unknown with the error type
        out.append(_check("link_coverage", None, 0, None, "links",
                          f"not checked: {type(exc).__name__}"))
    else:
        fell = [(f"{v}.{c.removeprefix('(link) ')}", link_drops(t, f, m))
                for v, c, f, m, t in rows if link_drops(t, f, m)]
        detail = (f"{len(rows)} links read" if not fell else "fell by more than "
                  f"{LINK_DROP:.0%} or under its floor: "
                  + "; ".join(f"{n} ({', '.join(d)})" for n, d in fell[:8]))
        out.append(_check("link_coverage", len(fell), 0, bool(fell), "links", detail))
    try:
        got = conn.execute(
            f'SELECT view, "column", fill FROM {schema}.column_health WHERE kind = %s '
            'ORDER BY view, "column"', (zeros.ZERO_KIND,)).fetchall()
    except Exception as exc:  # noqa: BLE001 - said as unknown with the error type
        out.append(_check("zero_defaults", None, 0, None, "zeros",
                          f"not checked: {type(exc).__name__}"))
        return out
    loud = [(f"{v}.{c.removeprefix('(zero) ')}", f) for v, c, f in got
            if zeros.undeclared(v, c.removeprefix("(zero) "), f)]
    moved = [(f"{v}.{c.removeprefix('(zero) ')}", d) for v, c, f in got
             if (d := zeros.drifted(v, c.removeprefix("(zero) "), f)) is not None]
    parts = []
    if loud:
        parts.append(f"0 on at least {zeros.ZERO_SHARE:.0%} with no decision: "
                     + "; ".join(f"{n} ({f:.0%})" for n, f in loud))   # every one named
    if moved:
        parts.append(f"ambiguous zero share moved more than {zeros.ZERO_DRIFT:.0%}: "
                     + "; ".join(f"{n} ({now:.0%} vs {base:.0%} declared)"
                                 for n, (now, base) in moved))
    detail = "; ".join(parts) if parts else f"{len(got)} number columns read"
    out.append(_check("zero_defaults", len(loud) + len(moved), 0, bool(parts), "zeros", detail))
    return out


def read(conn: Any, schema: str, view: str | None = None) -> list[Mapping[str, Any]]:
    cols = ("view", "column", "fill", "distinct_n", "top_values", "cut_share", "measured_at",
            "kind", "min_value", "max_value", "top_share")
    where, args = ("WHERE view = %s", (view,)) if view else ("", ())
    return [dict(zip(cols, r)) for r in conn.execute(
        f'SELECT {", ".join(chr(34) + c + chr(34) for c in cols)} FROM {schema}.column_health '
        f'{where} ORDER BY view, "column"', args).fetchall()]


def main(argv: Sequence[str] | None = None) -> int:
    """``python3 -m operating.pg.column_health export [--dsn DSN]``: the export, as JSON on
    stdout (read-only: a standby works); ``measure``: the health of every view again, written
    to ``biz.column_health`` (the primary)."""
    import argparse
    import psycopg
    import sys
    ap = argparse.ArgumentParser(prog="column_health")
    ap.add_argument("command", choices=("export", "measure"))
    ap.add_argument("--dsn")
    args = ap.parse_args(argv)
    from operating.pg import business_views as bv, config
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as conn:
        # the views, and the findings table measures read (its rows follow their messages:
        # no values kept, as for the comms views)
        names = [n for n in bv.VIEWS] + list(EXTRA)
        if args.command == "measure":
            # in place, after migration 0079: every view's health again with the range facts
            # (the refresh measures only the views it remade)
            done = measure(conn, bv.SCHEMA, names,
                           [n for n in names if n in EXTRA or bv.VIEWS[n].fill is not None],
                           grains={n: v.grain for n, v in bv.VIEWS.items()})
            sys.stdout.write(json.dumps(done, indent=1, sort_keys=True) + "\n")
            return 0
        got = export(conn, bv.SCHEMA, names,
                     [n for n in names if n in EXTRA or bv.VIEWS[n].fill is not None])
    sys.stdout.write(json.dumps(got, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
