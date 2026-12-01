"""Served records missing a key-named link whose target is served, and their repair through
the delta's re-projection queue (``ontology.reproject``).

A record names another by that object's key (a production task its assembly order by
``mo_id``): the projector links them when it projects the record with the object held
(``ontology.delta`` closure, "named by values"). A record projected while no link type
carried that key, or before its object arrived, has no link, and nothing projects it
again unless it changes. 12-01: of 38,623 served delta-era records with no such link,
38,603 were the 11-06 copies of rows the Portal ETL re-inserts under fresh ids, projected
on 11-06 while their foreign key had no link type (the 11-08 retarget's migrations never
reached delta-written objects: ``ontology.applied_owned`` starts 11-11), and 20 were real
gaps (FileMaker and Sage rows read before or with their target).

One rule for every link type, read from the schema (no list of types): a link binding of
kind ``fk`` with one pair whose ``to`` column is the whole key of the target binding (the
delta's key-named test). Per such binding: the served records of its ``from`` binding first
recorded at or after ``--since`` with no current link of the type; for each, its captured
row (``ontology.delta.Captures``), the pair's value in every form the delta tries, the
binding's ``where`` filter, and whether a served object (not missing, not removed) is one
of those target ids. Counted per link type: ``checked``, ``no_value``, ``filtered``,
``target_missing``, ``unread`` (no captured row) and ``gap`` (a served target and no link).
A ``from`` binding over a relation the Portal ETL re-inserts under fresh ids
(``ontology.project.ETL_REINSERTED``) is not checked: a build keeps one copy per natural
key, the one still in the source, and the mirror has never marked a copy of these
relations gone (12-01: the copies last seen 10-29 and 11-06 still count as present), so
which copy should carry the link is undecided until it does; their records are counted
``etl_copies`` and never queued.

``audit`` reads only. ``queue LABEL --max N`` queues the first ``N`` gaps (by link type and
id) into ``ontology.reproject`` with ``migration = LABEL`` (``ontology_migrate.reproject``);
the delta opens them (``ontology.delta_reproject``) and projects each with its named
object, writing the link, and the entry goes when that layer applies. One batch at a time:
it refuses while entries of ``LABEL`` are still queued (the delta drains them first).

    python3 -m operating.pg.link_gaps audit --since 2026-11-05T14:32:11 [--state DIR]
    python3 -m operating.pg.link_gaps queue LABEL --max 5000 --since ... [--state DIR]

Reads the served ontology and the capture stores; writes only ``ontology.reproject`` (in
no content digest). Stdlib and psycopg.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Iterable, Iterator, Mapping, Sequence

BATCH = 2000   # served ids looked up per statement


def key_named(schema: Any) -> Iterator[tuple[str, Mapping[str, Any], str, Mapping[str, Any]]]:
    """(link type id, link binding, target type id, target binding) of every key-named
    foreign-key binding of ``schema``: one pair, its ``to`` the target binding's whole key,
    its ``from`` binding one the schema has."""
    bindings = {b["id"]: (tid, b) for tid, spec in schema.object_types.items()
                for b in spec.get("bindings") or ()}
    for lid, link in sorted(schema.link_types.items()):
        for lb in link.get("bindings") or ():
            pairs = lb.get("pairs") or ()
            if lb.get("kind") != "fk" or len(pairs) != 1 or lb.get("via"):
                continue
            if lb.get("from_binding") not in bindings or lb.get("to_binding") not in bindings:
                continue
            ttid, tb = bindings[lb["to_binding"]]
            if list(tb.get("key") or ()) == [pairs[0]["to"]]:
                yield lid, lb, ttid, tb


def forms(value: Any) -> set[Any]:
    """Each form of a key value the delta looks a named object up by."""
    out = {value, str(value)}
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        out.add(int(value))
    return out


CANDIDATES = """
SELECT o.object_id, v.l1_handle FROM ontology.objects o
JOIN ontology.object_versions v ON v.object_id = o.object_id AND v.superseded_at IS NULL
WHERE o.binding_id = %s AND o.first_recorded_at >= %s AND o.missing_from_source_since IS NULL
  AND NOT EXISTS (SELECT 1 FROM ontology.object_removals r
                  WHERE r.object_id = o.object_id AND r.until IS NULL)
  AND NOT EXISTS (SELECT 1 FROM ontology.link_rows l WHERE l.from_object = o.object_id
                  AND l.link_type = %s AND l.superseded_at IS NULL)
ORDER BY o.object_id
"""
SERVED = """
SELECT o.object_id FROM ontology.objects o WHERE o.object_id = ANY(%s)
  AND o.missing_from_source_since IS NULL
  AND NOT EXISTS (SELECT 1 FROM ontology.object_removals r
                  WHERE r.object_id = o.object_id AND r.until IS NULL)
"""


def audit(pg: Any, captures: Any, schema: Any, since: str
          ) -> tuple[dict[str, dict[str, int]], dict[str, list[str]]]:
    """(counts per link type, the gap records per link type)."""
    from ontology.delta import record_of_handle
    from ontology.project import ETL_REINSERTED, _cell, _predicate, object_id_of
    sources = {b["id"]: (b.get("source"), b.get("relation"))
               for spec in schema.object_types.values() for b in spec.get("bindings") or ()}
    counts: dict[str, dict[str, int]] = {}
    gaps: dict[str, list[str]] = {}
    for lid, lb, ttid, _tb in key_named(schema):
        pair = lb["pairs"][0]
        c = counts.setdefault(lid, {k: 0 for k in ("checked", "no_value", "filtered",
                                                     "target_missing", "unread", "gap")})
        source, relation = sources[lb["from_binding"]]
        if relation in ETL_REINSERTED.get(source, {}):
            # a relation the Portal ETL re-inserts under fresh ids: which copy of a natural
            # key is served (and linked) waits on the mirror marking the old copies gone
            # (12-01: batch 1 linked 4,990 current damage copies while their old copies
            # still served, so their orders list each twice); counted, never queued
            c["etl_copies"] = c.get("etl_copies", 0) + sum(
                1 for _ in pg.execute(CANDIDATES, (lb["from_binding"], since, lid)))
            continue
        if any("path" not in w for w in lb.get("where", ())):   # a filter over a link
            c["unsupported_where"] = c.get("unsupported_where", 0) + 1   # said, not checked
            continue
        wanted: dict[str, set[str]] = {}
        for oid, handle in pg.execute(CANDIDATES, (lb["from_binding"], since, lid)):
            c["checked"] += 1
            hit = record_of_handle(handle)
            rows = captures.rows(*hit) if hit is not None else []
            if not rows:
                c["unread"] += 1
                continue
            targets: set[str] = set()
            filtered = True
            for row in rows:
                if not all(_predicate(row, w) for w in lb.get("where", ())):
                    continue
                filtered = False
                present, value = _cell(row, pair["from"])
                if present and value not in (None, "") and not isinstance(value, (dict, list)):
                    targets |= {object_id_of(ttid, lb["to_binding"], {pair["to"]: f})
                                for f in forms(value)}
            if filtered:
                c["filtered"] += 1
            elif not targets:
                c["no_value"] += 1
            else:
                wanted[oid] = targets
        ids = sorted({t for ts in wanted.values() for t in ts})
        served: set[str] = set()
        for start in range(0, len(ids), BATCH):
            served |= {r[0] for r in pg.execute(SERVED, (ids[start:start + BATCH],))}
        for oid, targets in sorted(wanted.items()):
            if targets & served:
                c["gap"] += 1
                gaps.setdefault(lid, []).append(oid)
            else:
                c["target_missing"] += 1
    return {k: v for k, v in counts.items()
            if v["checked"] or v.get("unsupported_where") or v.get("etl_copies")}, gaps


def to_queue(gaps: Mapping[str, Sequence[str]], limit: int) -> list[str]:
    """The first ``limit`` gap records, by link type then id, each once."""
    out: list[str] = []
    seen: set[str] = set()
    for lid in sorted(gaps):
        for oid in gaps[lid]:
            if oid not in seen and len(out) < limit:
                seen.add(oid)
                out.append(oid)
    return out


def queue(pg: Any, label: str, ids: Iterable[str]) -> dict[str, Any]:
    """Queue ``ids`` under ``label``; refused while ``label`` still has entries queued."""
    from operating.pg import ontology_migrate
    left = pg.execute("SELECT count(*) FROM ontology.reproject WHERE migration = %s",
                      (label,)).fetchone()[0]
    if left:
        return {"queued": 0, "refused": f"{left} entries of {label} still queued"}
    with pg.cursor() as cur:
        n = ontology_migrate.reproject(cur, ids, label)
    return {"queued": n, "label": label}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("audit", "queue"):
        p = sub.add_parser(name)
        if name == "queue":
            p.add_argument("label")
            p.add_argument("--max", type=int, required=True)
        p.add_argument("--since", required=True, help="first recorded at or after (ISO)")
        p.add_argument("--state", default="/data/plx-state")
        p.add_argument("--dsn", default=None)
    args = parser.parse_args(argv)
    import psycopg
    from ontology.delta import Captures
    from ontology.schema import load_schema
    from operating.pg import config
    state = Path(args.state)
    captures = Captures(state, state / "case-runtime" / "source-mirror.sqlite")
    try:
        with psycopg.connect(args.dsn or config.dsn()) as pg:
            pg.execute("SET statement_timeout = '600s'")
            counts, gaps = audit(pg, captures, load_schema(), args.since)
            out: dict[str, Any] = {"since": args.since, "by_link_type": counts,
                                   "gap": sum(c["gap"] for c in counts.values())}
            if args.command == "queue":
                out["queue"] = queue(pg, args.label, to_queue(gaps, args.max))
    finally:
        captures.close()
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
