"""What a plx.sql read really read, from Postgres itself, and whether all of it is the
company's own records (alarms-1215c option 1: taint by lineage, not by the Workbench's label).

Every plx.sql result leaves the output boundary as Workbench text (``workbench://plx.sql``),
whatever it read, so the label tells the taint nothing (``operating.taint``). What a read
opened is a fact Postgres holds: every relation a transaction reads is locked by it until it
ends (the planner and the executor take AccessShareLock on each table and index they open,
a view's tables when it is expanded, a function's own reads too), and ``pg_locks`` lists this
backend's locks (``read_so_far``: ~0.15 ms, no I/O). Read when the statement's work starts and
after its fetch, the growth is every base relation the statement could have read: its
narrowing lookups (a ``mentions`` call reads text: it is the statement's read), its fetch and
the files counted beside its rows; what was opened before (its door's decision) is judged
with it, never listed as the statement's. An index counts as its table, a partition as its
root, and a TOAST value is reached only through a row of its locked table. A relation opened
but not scanned (a branch the plan never ran) counts too: the list errs toward more, never
fewer. A plan running in parallel workers (their functions' reads are locked in their own
backends) has no lineage (``unmeasured``).

The scan counts ``pg_stat_xact_all_tables`` shows were the first design (alarms-1215c): they
cost a scan of all of ``pg_class`` twice a read (~1,085 pages here: 7-22 ms a read on the box
under load, 16-19 ms in the replay) and the backend keeps them across transactions until it
next flushes them, so they need a second read to tell this transaction's from an earlier one's.

A result is the company's own only when EVERY relation it read is on the one list
``own_relations`` derives from what already declares lineage, never a list kept by hand:

- the source systems' copies (``raw_sources.VIEW_SCHEMAS`` but ``QUOTING_SYSTEMS``, whose
  records quote mail and Teams text): the base relations of the ``raw_sources.STORE`` schema
  that those schemas' views are defined over (``pg_depend``);
- the curated business views (``business_views.VIEWS``) with no communications fill whose
  every read type comes from the source systems only (``biz.record_types.systems``, the
  one system rule ``order_value.record_system``);
- the snapshots of an own view (``<snapshot module>.SOURCE``);
- the door's own tables (``people_excluded.TABLE`` / ``STATE``: object ids, no text).

Anything else (mail, Teams, meetings, files, the generic records with mail subjects, every
view read out of messages, a sidecar no declaration names) or a read with no lineage keeps
tainting (fail closed). Who decides: a fixed rule, class safety (``tools/decision-rules.json``).
"""
from __future__ import annotations

import importlib
import json
import logging
import threading
import time
from typing import Any, Iterable, Mapping, Optional, Sequence

LOG = logging.getLogger("operating.pg.read_lineage")

# the first OID initdb leaves to user objects (Postgres's FirstNormalObjectId): below it are
# the system catalogs and their TOAST, which the planner and the catalog caches open for
# every statement. A statement cannot name one (``ontology_tools_sql_check``: system catalog
# names are refused), and ``own_relations`` refuses a readable view defined over one.
FIRST_USER_OID = 16384
# the TOAST schema's OID (Postgres's PG_TOAST_NAMESPACE): a TOAST table is never a read of its
# own: its value is reached only through a row of its table, which is locked too
TOAST_SCHEMA_OID = 99
# ``schema.relation`` of every relation this backend's transaction holds a lock on (a view's
# lock is left out: its tables are locked when it is expanded; a TOAST table's: its table is
# locked; a sequence's: numbers only), an index as its table, a partition as its root. Every
# catalog lookup is a scalar subquery on an OID index: the plan stays the same when the read
# has turned nested loops off (``ontology_tools_sql_narrow.avoid_nested_seq_scan``: a hash
# join plan scanned all of pg_class and pg_index, 8.5 ms). A relation whose name cannot be
# read is named by its OID (never own).
READ_SQL = " ".join("""
WITH h AS (SELECT DISTINCT relation AS o FROM pg_catalog.pg_locks
 WHERE pid = pg_catalog.pg_backend_pid() AND locktype = 'relation' AND relation >= %s::oid),
b AS (SELECT coalesce((SELECT indrelid FROM pg_catalog.pg_index WHERE indexrelid = h.o), h.o) AS o,
 (SELECT relkind IN ('v', 'S') OR relnamespace = %s::oid FROM pg_catalog.pg_class
  WHERE oid = h.o) AS skip FROM h),
r AS (SELECT DISTINCT coalesce(pg_catalog.pg_partition_root(o), o)::oid AS o FROM b
 WHERE skip IS NOT TRUE)
SELECT coalesce((SELECT n.nspname || '.' || c.relname FROM pg_catalog.pg_class c
 JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE c.oid = r.o), 'oid:' || r.o)
FROM r""".split())
# per view of the given schemas (its schema and name), the base relations (tables, partitioned
# tables, materialized views) and system catalog relations its definition reads, through
# every view between (``pg_depend`` of its rewrite rule)
DEPENDS_SQL = """
WITH RECURSIVE dep(root_schema, root, rel) AS (
  SELECT n.nspname::text, c.relname::text, c.oid FROM pg_catalog.pg_class c
  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = ANY(%s) AND c.relkind IN ('v', 'm')
  UNION
  SELECT dep.root_schema, dep.root, d.refobjid FROM dep
  JOIN pg_catalog.pg_rewrite w ON w.ev_class = dep.rel
  JOIN pg_catalog.pg_depend d ON d.objid = w.oid
   AND d.classid = 'pg_catalog.pg_rewrite'::regclass
   AND d.refclassid = 'pg_catalog.pg_class'::regclass AND d.refobjid <> dep.rel
)
SELECT DISTINCT dep.root_schema, dep.root, n.nspname::text, c.relname::text, c.oid::int8
FROM dep JOIN pg_catalog.pg_class c ON c.oid = dep.rel
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'm') OR c.oid < %s::oid
"""
# a plan running part of itself in parallel workers (a worker's own reads, in a function it
# runs, are locked in its own backend and released when it ends)
PARALLEL_NODES = frozenset({"Gather", "Gather Merge"})
OWN_SECONDS = 300.0   # how long a derived list is reused (definitions change by migration)

_OWN: dict[str, Any] = {}
_OWN_LOCK = threading.Lock()


def read_so_far(pg: Any) -> list[str]:
    """``schema.relation`` of every base relation this transaction has opened so far, sorted
    (``READ_SQL``)."""
    return sorted(r for (r,) in pg.execute(READ_SQL, (FIRST_USER_OID, TOAST_SCHEMA_OID)))


def unmeasured(plan: Any) -> Optional[str]:
    """Why the locks cannot tell everything ``plan`` (``EXPLAIN (FORMAT JSON)``) reads (None:
    they can): a node running in parallel workers."""
    stack = [plan]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, Mapping):
            continue
        kind = node.get("Node Type")
        if kind in PARALLEL_NODES:
            return f"the plan reads in parallel workers ({kind})"
        stack.extend(v for k, v in node.items() if k in ("Plan", "Plans"))
    return None


# --------------------------------------------------------------------------- the own list


def door_tables() -> frozenset[str]:
    """The door's own tables (no text anyone wrote): what deciding a read's door reads in its
    transaction (``door``: the decided stamp, the views, the access classes' audience keys and
    marks, the column classes and the class counts) and the people exclusion a source
    system's view reads beside its copy (object ids of the partners' items)."""
    from operating.pg import business_views as bv, door, people_excluded
    return frozenset({*(f"{bv.SCHEMA}.{t}" for t in (door.STATE, door.VIEWS_TABLE, door.CLASSES,
                                                      door.COL_CLASSES, door.COUNTS)),
                      people_excluded.TABLE, people_excluded.STATE})


# The source systems whose records quote text written outside the company (the one declared
# set; the data cannot tell it apart): Mission Control's tasks, task events, approvals and
# knowledge carry mail and Teams text that automation copied in (12-15).
# Their copies and every view reading their types are outside, whole tables: a read's lineage
# names relations, never columns, so a table's ids and dates cannot be told from its text.
# Neither their links (MC's to mail are people, as the Portal's and BC's are) nor their
# column types (every raw copy column is text) separate them from the other systems.
QUOTING_SYSTEMS = frozenset({"mission_control"})


def source_systems() -> frozenset[str]:
    """The company's systems of record whose records hold only their own text: the source
    systems plx.sql reads by schema (``raw_sources.VIEW_SCHEMAS``) but ``QUOTING_SYSTEMS``."""
    from operating.pg import raw_sources
    return frozenset(raw_sources.VIEW_SCHEMAS) - QUOTING_SYSTEMS


def snapshots() -> dict[str, str]:
    """Each snapshot table (``ontology_tools_sql_catalog.SNAPSHOT_TABLES``) -> the view it
    snapshots (its module's ``SOURCE``); a snapshot whose module declares none is left out
    (not own)."""
    from operating.ontology_tools_sql_catalog import SNAPSHOT_TABLES
    out: dict[str, str] = {}
    for name in SNAPSHOT_TABLES:
        try:
            module = importlib.import_module(f"operating.pg.{name}")
        except ImportError:
            LOG.warning(json.dumps({"read_lineage": "snapshot_undeclared", "table": name}))
            continue
        table, source = getattr(module, "TABLE", None), getattr(module, "SOURCE", None)
        if table == name and isinstance(source, str) and source:
            out[name] = source
    return out


def own_views(type_systems: Mapping[str, Iterable[str]],
              views: Optional[Mapping[str, Any]] = None) -> frozenset[str]:
    """The curated business views whose rows are the company's own: no communications fill
    (``View.fill``) and every type they read (``View.reads``) held by the source systems only
    (``type_systems``: type -> the systems holding its records). A type no system is known
    for is not own (fail closed)."""
    if views is None:
        from operating.pg import business_views as bv
        views = bv.VIEWS
    systems = source_systems()
    out = set()
    for name, view in views.items():
        if getattr(view, "fill", None) is not None:
            continue
        reads = tuple(getattr(view, "reads", ()) or ())
        held = [set(type_systems.get(t) or ()) for t in reads]
        if reads and all(h and h <= systems for h in held):
            out.add(name)
    return frozenset(out)


def derive(source_tables: Iterable[str], type_systems: Mapping[str, Iterable[str]],
           schema: Optional[str] = None,
           views: Optional[Mapping[str, Any]] = None) -> frozenset[str]:
    """The one list of the company's own base relations (``schema.relation``): the source
    systems' copies (``source_tables``), the own curated views' tables (``own_views``) in the
    business schema, the snapshots of an own view, and the door's own tables."""
    if schema is None:
        from operating.pg import business_views as bv
        schema = bv.SCHEMA
    curated = own_views(type_systems, views)
    out = set(source_tables) | {f"{schema}.{v}" for v in curated} | set(door_tables())
    out |= {f"{schema}.{table}" for table, source in snapshots().items() if source in curated}
    return frozenset(out)


def dependencies(pg: Any, schemas: Sequence[str]) -> list[tuple[str, str, str, int]]:
    """(view schema, view, ``schema.relation`` it reads, that relation's OID) for every view
    of ``schemas`` (``DEPENDS_SQL``)."""
    return [(vs, v, f"{s}.{r}", int(oid)) for vs, v, s, r, oid in pg.execute(
        DEPENDS_SQL, (sorted(schemas), FIRST_USER_OID)).fetchall()]


def source_tables(pg: Any) -> tuple[frozenset[str], list[str]]:
    """(the base relations in ``raw_sources.STORE`` that the source systems' views are
    defined over, every system catalog relation a view a reader reads is defined over)."""
    from operating.pg import raw_sources, sql_views
    systems = source_systems()
    deps = dependencies(pg, sorted(systems | {sql_views.guarded_schema()}))
    catalog = sorted({rel for _vs, _v, rel, oid in deps if oid < FIRST_USER_OID})
    tables = frozenset(rel for vs, _v, rel, oid in deps if vs in systems
                       and oid >= FIRST_USER_OID
                       and rel.split(".", 1)[0] == raw_sources.STORE)
    return tables, catalog


def type_systems(pg: Any) -> dict[str, frozenset[str]]:
    """Each record type -> the systems holding its records (``biz.record_types``)."""
    from operating.pg import business_views as bv
    return {t: frozenset(s or ()) for t, s in pg.execute(
        f"SELECT type, systems FROM {bv.SCHEMA}.record_types").fetchall()}


def own_relations(pg: Any, fresh: bool = False) -> frozenset[str]:
    """``derive`` from the database (as the store's own role), kept ``OWN_SECONDS``. A
    readable view defined over a system catalog relation makes catalog reads count, so every
    read then has no lineage: ``RuntimeError`` (said by the caller, never an own verdict)."""
    now = time.monotonic()
    with _OWN_LOCK:
        if not fresh and _OWN.get("at") is not None and now - _OWN["at"] < OWN_SECONDS:
            return _OWN["own"]
    tables, catalog = source_tables(pg)
    if catalog:
        raise RuntimeError("a readable view is defined over a system catalog relation ("
                           + ", ".join(catalog[:3]) + "): catalog reads are then data")
    own = derive(tables, type_systems(pg))
    with _OWN_LOCK:
        _OWN.update(at=now, own=own)
    return own


def verdict(relations: Sequence[str], own: Iterable[str],
            why_not: Optional[str] = None, before: Iterable[str] = ()) -> dict[str, Any]:
    """The lineage a result carries (``taint.LINEAGE_KEY``): the relations the statement read,
    every one its transaction opened that is not on the own list (``before``: those opened
    before the statement began, its door's decision: judged too, never listed as the
    statement's), and ``company_own`` (True only when nothing else was opened and the read
    was measured)."""
    own = frozenset(own)
    outside = sorted({r for r in (*relations, *before) if r not in own})
    out: dict[str, Any] = {"relations": list(relations), "outside": outside,
                           "company_own": not outside and why_not is None}
    if why_not is not None:
        out["unmeasured"] = why_not
    return out


def unknown(why: str) -> dict[str, Any]:
    """A read whose lineage could not be measured: never the company's own."""
    return {"relations": [], "outside": [], "company_own": False, "unmeasured": why}


NOTHING_READ = {"relations": [], "outside": [], "company_own": True,
                "read": "nothing: refused before the store was read"}


def check(pg: Any) -> dict[str, Any]:
    """The live check (``python3 -m operating.pg.read_lineage check``): the own list, and
    every base relation the communications, generic and quoting systems' views
    (``QUOTING_SYSTEMS``) are defined over that is on it (only the door's own tables may be)."""
    from operating.pg import business_comms, rls, sql_views
    from operating.ontology_tools_sql_catalog import COMMS_DERIVED, GENERIC
    own = own_relations(pg, fresh=True)
    comms = set(business_comms.SPECS) | {rls.COMM_TEXT} | set(COMMS_DERIVED) | set(GENERIC)
    under = sorted({rel for vs, v, rel, _oid in dependencies(
        pg, [sql_views.guarded_schema(), *sorted(QUOTING_SYSTEMS)])
        if v in comms or vs in QUOTING_SYSTEMS})
    wrong = sorted(set(under) & own - door_tables())
    return {"own": sorted(own), "comms_base": under, "comms_base_own": wrong,
            "ok": not wrong}


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    import psycopg
    from operating.pg import config
    ap = argparse.ArgumentParser(prog="read_lineage")
    ap.add_argument("what", choices=["check"])
    ap.add_argument("--dsn", default=None)
    args = ap.parse_args(argv)
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as pg:
        pg.execute("SET statement_timeout = '30s'")
        got = check(pg)
    print(json.dumps({"ok": got["ok"], "own": len(got["own"]),
                      "comms_base": got["comms_base"], "comms_base_own": got["comms_base_own"]},
                     indent=1))
    return 0 if got["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
