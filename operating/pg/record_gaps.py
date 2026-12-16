"""Records a capture holds that the served ontology does not: the completeness check between
the source mirror and ``ontology.objects``, and their repair through the delta's
re-projection queue (``ontology.reproject``).

Why (Ross, 12-08): FileMaker's lines of PO5702-PO5707 (``public.generated_purchase_order_item``
11502-11507, item cost 0.775 x 10,752) were captured on 12-04 at 18:04 UTC and reached the
ontology only on 12-08 at 18:00 (change feed kind ``n``), when FileMaker changed them again; in
between every reader saw the Portal's migrated copy with no origin line to price it, so the
lines read unpriced and Ask said "no price". Items 11509-11510 and order 5733 (PO5708),
captured 12-07, were still not served a day later. A record the delta never projected, or a
layer apply left out, stays out until its source row changes: nothing compared what the capture
holds with what is served.

One rule for every binding the schema reads from the source mirror (``source`` portal_api: the
Portal's own tables and its FileMaker and Sage mirrors), no list of relations: per binding,
every current captured row of its relation (not missing from the source, not deleted, not
absent) that the binding's ``where`` keeps, named by the object id the projector gives it
(``ontology.project.object_id_of`` over the binding's key), is

* ``served`` when ``ontology.objects`` holds that id (not missing from the source, no open
  removal),
* ``removed`` (by its removal's basis), ``missing`` or ``excluded`` when the served store holds
  it out on purpose: an open ``ontology.object_removals`` row (a source soft delete, a
  missing-from-source removal), ``objects.missing_from_source_since`` set, or the people
  exclusion (``ontology.people_excluded_objects``). These are decisions, never gaps: queueing
  them would re-project what the store keeps out, every run,
* ``in_flight`` when it was first captured after the newest capture the served store holds for
  the relation (the delta has not reached it yet: the served handles name their capture,
  ``api://...@<generation>-<capture>``), so a fresh row is never called a gap,
* ``gap`` otherwise: captured, due, not served.

A served record is ``stale`` when the version it is served from (its handles' newest capture,
of this mirror's generation) is older than its current captured row, that row is within the
delta's reach, and some version since differs on a field the ontology reads (the delta's own
restamp comparison, ``ontology.delta_restamp``). 12-15 live: the delta's cursor passed
captures written behind a long one (fixed in ``ontology.delta``), and a later restamp of the
same rows was judged against the version never projected: order 7833744 stayed served at
its 10-29 total 50,790 while Sage has said 31,525.54 since 12-02. Without a mirror
generation stale is not judged and each binding says so (``stale_not_checked``).

Counted beside them, never gaps: ``filtered`` (the binding's ``where`` leaves the row out),
``no_key`` (a key column absent or blank), ``unreadable`` (no captured row of the key
parses), and per binding ``not_checked`` with its reason: a ``where`` over a link (not a
column), a relation the Portal ETL re-inserts under fresh ids
(``ontology.project.ETL_REINSERTED``: which copy is served waits on the mirror), a binding
that ``stands_for`` another record (served as that record when one matches), a binding
the served store holds no version of (no capture to measure reach by).

The other capture families (``FAMILIES``: BC, mail, meetings, Mission Control, SharePoint,
Teams; 12-09) by the same rule, read through the projector's own readers
(``operating.host.open_state_capture``: the records, their keys and object ids exactly as
the delta projects them), one relation per read so no read holds a store's snapshot for
long; mail, the one large store, is read a mailbox at a time by key (``_mail_records``),
never in one snapshot of its 28 GB file. A record is current when its newest version is not
superseded and not missing from the source (a removed or missing one is counted
``source_missing``, never a gap). ``in_flight`` there is the delta's own reach
(``DeltaReach``): the record is open in the delta's queue, or its capture position (store
capture id, mail version, list-item capture) is past the one the delta last read, or (a
SharePoint file, whose handle names no position) it was recorded after the delta's last
cycle began. Mail of a mailbox the people exclusion names is ``excluded`` (the delta never
reads it); with the exclusion unreadable mail is not judged (``not_checked``). Relations a
reader derives by reading documents (``DERIVED``: typed document fields, container members,
notices, people) are ``not_checked`` ``derived_relation``: re-deriving them is the delta's
document work, not a read. The brain knowledge family is listed as not checked.

``audit`` reads only (``--family F``: those capture families instead of the mirror).
``queue LABEL --max N`` (the mirror's gaps and stale records only) queues the first ``N`` (by
binding and id) into ``ontology.reproject`` (``link_gaps.queue``: refused while ``LABEL`` still
has entries); the delta opens each by its capture key (``ontology.delta_reproject``) and
projects it.

    python3 -m operating.pg.record_gaps audit [--state DIR] [--json] [--family F ...]
    python3 -m operating.pg.record_gaps queue LABEL --max 5000 [--state DIR]
    (either, the mirror's: ``--binding ID`` repeatable: only those bindings, said in the
    report's ``scope``; an id the schema does not read from the mirror exits 2)

Exit 0: no gap; 1: gaps or stale records (listed); 2: the check could not run, or some binding
was not read. Reads the served ontology and the source mirror; writes only
``ontology.reproject`` (in no content digest). Stdlib and psycopg.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import re
import sys
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

log = logging.getLogger(__name__)

SOURCE = "portal_api"
SAMPLE = 20            # gap ids kept per binding in the report (ids only, never values)
TRIES = 3              # reads of one binding before it is said read_failed
_CAPTURE = re.compile(r"-([0-9]+)$")
_GENERATION = re.compile(r"@([^@/]*)-[0-9]+$")   # the mirror generation a handle was minted by

# the objects the store holds of a binding, each with whether it is missing from the source
HELD_OF = """
SELECT o.object_id, o.missing_from_source_since IS NOT NULL FROM ontology.objects o
WHERE o.binding_id = %s
"""
# the open removals (object id, basis) and the people exclusion's objects, read once per audit
# (each held out on purpose, with or without an object row: never a gap)
REMOVED = """
SELECT object_id, min(basis) FROM ontology.object_removals
WHERE until IS NULL AND split_part(object_id, ':', 2) = ANY(%s) GROUP BY 1
"""
EXCLUDED = ("SELECT DISTINCT object_id FROM ontology.people_excluded_objects "
            "WHERE split_part(object_id, ':', 2) = ANY(%s)")
# the served versions' handles of a binding, with their objects: the newest capture among them
# is the delta's reach, and each object's newest is the version it is served from
HANDLES_OF = """
SELECT v.object_id, v.l1_handle FROM ontology.objects o
JOIN ontology.object_versions v ON v.object_id = o.object_id AND v.superseded_at IS NULL
WHERE o.binding_id = %s
"""
# the current captured rows of a relation the source still holds
CAPTURED = ("SELECT key_json, first_seen_capture, row_json, capture_id FROM row_current "
            "WHERE relation = ? AND missing_from_source_since IS NULL "
            "AND deleted_in_source IS NULL AND absent_since_capture IS NULL "
            "ORDER BY key_json, run_index")


def mirror_bindings(schema: Any) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """(type id, binding) of every binding the schema reads from the source mirror."""
    for tid, spec in sorted(schema.object_types.items()):
        for b in spec.get("bindings") or ():
            if b.get("source") == SOURCE and b.get("relation") and b.get("key"):
                yield tid, b


def capture_of(handle: Any) -> int | None:
    """The capture id a mirror handle names (its ``-<capture>`` suffix), else None."""
    if not isinstance(handle, str) or not handle.startswith("api://"):
        return None
    m = _CAPTURE.search(handle)
    return int(m.group(1)) if m else None


def _not_checked(binding: Mapping[str, Any]) -> str | None:
    from ontology.project import ETL_REINSERTED
    if binding["relation"] in ETL_REINSERTED.get(binding.get("source", SOURCE), {}):
        return "etl_reinserted"
    if any("path" not in w for w in binding.get("where") or ()):
        return "where_over_link"
    if binding.get("stands_for"):
        # served as the record it stands for when one matches, else as its own object:
        # whether a record is a gap needs that match, which only the projector makes
        return "stands_for"
    return None


def _expected(tid: str, binding: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
              ) -> tuple[str, str | None]:
    """(``unreadable`` | ``filtered`` | ``no_key`` | ``kept``, the object id) of one captured
    key's rows (``unreadable``: no row of it parses as a JSON object)."""
    from ontology.project import _blank, _cell, _predicate, object_id_of
    if not rows:
        return "unreadable", None
    kept = [r for r in rows if all(_predicate(r, w) for w in binding.get("where") or ())]
    if not kept:
        return "filtered", None
    key: dict[str, Any] = {}
    for column in binding["key"]:
        present, value = _cell(kept[0], column)
        if not present or _blank(value) or isinstance(value, (dict, list)):
            return "no_key", None
        key[column] = value
    return "kept", object_id_of(tid, binding["id"], key)


def audit_binding(pg: Any, mirror: Any, tid: str, binding: Mapping[str, Any],
                  held_out: Mapping[str, str] | None = None,
                  same: Callable[[tuple[str, str], int, int], bool] | None = None,
                  generation: str | None = None) -> dict[str, Any]:
    """The counts of one binding (module doc) and its gap and stale ids (all of them,
    sorted). ``held_out``: object id -> why the store keeps it out (``removed:<basis>`` or
    ``excluded``), of any binding (``held_out_of``). ``same(key, served, current)``: whether
    every version of the mirror row from capture ``served`` to ``current`` says the same on
    every field the ontology reads (``stale_judge``); with it and the mirror's
    ``generation``, a served record whose served version is older than a change the delta
    has passed is ``stale``; without them stale is not judged (``stale_not_checked``)."""
    out: dict[str, Any] = {"type": tid, "relation": binding["relation"]}
    reason = _not_checked(binding)
    if reason is not None:
        out["not_checked"] = reason
        return out
    held = {r[0]: bool(r[1]) for r in pg.execute(HELD_OF, (binding["id"],))}
    held_out = held_out or {}
    reach: int | None = None
    served_at: dict[str, int] = {}   # object id -> the newest capture it is served from
    for oid, handle in pg.execute(HANDLES_OF, (binding["id"],)):
        capture = capture_of(handle)
        if capture is None:
            continue
        reach = capture if reach is None else max(reach, capture)
        minted = _GENERATION.search(handle)
        if generation is not None and minted is not None and minted.group(1) == generation:
            served_at[oid] = max(served_at.get(oid, capture), capture)
    counts = dict.fromkeys(("captured", "unreadable", "filtered", "no_key", "served",
                            "stale", "removed", "missing", "excluded", "in_flight", "gap"), 0)
    removed_by: dict[str, int] = {}
    gaps: list[str] = []
    stale: list[str] = []
    seen: set[str] = set()

    def judge(key_json: str, first: int, newest: int, rows: list[dict[str, Any]]) -> None:
        counts["captured"] += 1
        state, oid = _expected(tid, binding, rows)
        if state != "kept" or oid is None:
            counts[state] += 1
            return
        if oid in seen:        # two captured keys naming one object: one record
            return
        seen.add(oid)
        why = held_out.get(oid)
        if why == "excluded":
            counts["excluded"] += 1
        elif why is not None:
            counts["removed"] += 1
            basis = why.removeprefix("removed:")
            removed_by[basis] = removed_by.get(basis, 0) + 1
        elif oid in held and held[oid]:
            counts["missing"] += 1
        elif oid in held:
            was = served_at.get(oid)
            # served from an older version than one the delta has passed (12-15: an order
            # served at 50,790 that Sage has said 31,525.54 since 12-02): stale unless every
            # version since says the same on every field the ontology reads
            if (same is not None and was is not None and reach is not None
                    and was < newest <= reach
                    and not same((binding["relation"], key_json), was, newest)):
                counts["stale"] += 1
                stale.append(oid)
            else:
                counts["served"] += 1
        elif reach is None or first > reach:
            counts["in_flight"] += 1
        else:
            counts["gap"] += 1
            gaps.append(oid)

    current: str | None = None
    first = newest = 0
    rows: list[dict[str, Any]] = []
    for key_json, first_seen, row_json, capture in mirror.execute(
            CAPTURED, (binding["relation"],)):
        if key_json != current:
            if current is not None:
                judge(current, first, newest, rows)
            current, first, newest, rows = key_json, int(first_seen), int(capture), []
        first = min(first, int(first_seen))
        newest = max(newest, int(capture))
        try:
            row = json.loads(row_json)
        except ValueError:
            row = None
        if isinstance(row, dict):
            rows.append(row)
    if current is not None:
        judge(current, first, newest, rows)
    if reach is None and counts["captured"] and not held:
        # the served store holds no version of this binding: nothing measures the delta's
        # reach, and a binding the projector does not project is no gap of the delta
        out["not_checked"] = "no_served_version"
        out["captured"] = counts["captured"]
        return out
    out.update(counts, reach=reach, gaps=sorted(gaps), stale_ids=sorted(stale))
    if same is None or generation is None:
        out["stale_not_checked"] = ("no mirror generation to compare captures by"
                                    if generation is None else "no version comparison given")
    if removed_by:
        out["removed_by"] = removed_by
    return out


def stale_judge(mirror: Any, schema: Any) -> Callable[[tuple[str, str], int, int], bool]:
    """``same(key, served, current)`` over the source mirror: the delta's own restamp
    comparison (``ontology.delta_restamp``), every version from the served capture on
    against it, on the fields the ontology reads. A served version the mirror no longer
    holds compares as changed (re-projecting an unchanged record changes nothing)."""
    from ontology.delta import Plan
    from ontology.delta_restamp import _restamped
    plan = Plan(schema)
    has_reason = any(r[1] == "reason" for r in mirror.execute("PRAGMA table_info(capture)"))

    def same(key: tuple[str, str], served: int, current: int) -> bool:
        return _restamped(mirror, plan, key, served, has_reason, capture=current)
    return same


def mirror_generation(mirror: Any) -> str | None:
    """The generation the mirror file mints its handles under (capture ids of another
    generation do not compare); None when the mirror states none (said per binding)."""
    try:
        row = mirror.execute("SELECT value FROM mirror_meta WHERE name = 'generation'"
                             ).fetchone()
    except Exception as exc:  # noqa: BLE001 - no table: stale is not judged, said
        log.warning("record_gaps: mirror generation not read: %s", type(exc).__name__)
        return None
    return str(row[0]) if row and row[0] else None


def held_out_of(pg: Any, bindings: Sequence[str]) -> dict[str, str]:
    """object id -> ``excluded`` (the people exclusion) or ``removed:<basis>`` (an open
    removal) of the objects of ``bindings``: what the store keeps out on purpose."""
    ids = sorted(set(bindings))
    out = {oid: f"removed:{basis}" for oid, basis in pg.execute(REMOVED, (ids,))}
    out.update((oid, "excluded") for (oid,) in pg.execute(EXCLUDED, (ids,)))
    return out


def scoped(schema: Any, only: Sequence[str] | None
           ) -> list[tuple[str, Mapping[str, Any]]]:
    """The mirror bindings an audit reads: every one, or exactly the ``only`` ids. An id
    that names no mirror binding is refused (``ValueError``), never read as "no gap"."""
    every = list(mirror_bindings(schema))
    if not only:
        return every
    known = {b["id"] for _t, b in every}
    unknown = sorted(set(only) - known)
    if unknown:
        raise ValueError(f"not a binding the schema reads from the source mirror: {unknown}")
    wanted = set(only)
    return [(tid, b) for tid, b in every if b["id"] in wanted]


def audit(connect: Callable[[], Any], mirror: Any, schema: Any,
          tries: int = TRIES, only: Sequence[str] | None = None,
          same: Callable[[tuple[str, str], int, int], bool] | None = None) -> dict[str, Any]:
    """Every mirror binding's counts (``only``: just those binding ids, named in the
    report's ``scope``: a whole audit reads every relation of the mirror, a repair of one
    relation needs only its own); ``gap`` and ``stale`` the totals; their ids per binding
    (``same``: the version comparison, ``stale_judge`` over this mirror unless given). Each binding
    is read on its own connection (``connect()``, short statements: a hot standby cancels a
    long snapshot); a read that fails ``tries`` times is said (``not_checked``
    ``read_failed: <error>``, counted in ``failed``), never taken as no gap."""
    from ontology.delta import SOURCES
    bindings = scoped(schema, only)
    scope = sorted(b["id"] for _t, b in bindings) if only else "all"
    generation = mirror_generation(mirror)
    if same is None and generation is not None:
        same = stale_judge(mirror, schema)
    by: dict[str, Any] = {}
    held_out: dict[str, str] | None = None
    error = None
    for _ in range(tries):
        try:
            pg = connect()
            try:
                held_out = held_out_of(pg, [b["id"] for _t, b in bindings])
            finally:
                close = getattr(pg, "close", None)
                if close is not None:
                    close()
            error = None
            break
        except Exception as exc:  # noqa: BLE001 - retried, then the audit is not run
            error = f"{type(exc).__name__}"
    if held_out is None:
        # without the removals and the exclusion every held-out record would read as a gap:
        # no binding is judged (fail closed), each said read_failed
        log.warning("record_gaps: removals/exclusion not read: %s", error)
        by = {b["id"]: {"type": tid, "relation": b["relation"],
                        "not_checked": f"read_failed: {error}"}
              for tid, b in bindings}
        return {"source": SOURCE, "scope": scope, "bindings": by, "gap": 0, "stale": 0,
                "failed": len(by),
                "families_not_checked": sorted(s for s in SOURCES if s != SOURCE)}
    for tid, binding in bindings:
        error = None
        for _ in range(tries):
            try:
                pg = connect()
                try:
                    by[binding["id"]] = audit_binding(pg, mirror, tid, binding, held_out,
                                                      same, generation)
                finally:
                    close = getattr(pg, "close", None)
                    if close is not None:
                        close()
                error = None
                break
            except Exception as exc:  # noqa: BLE001 - retried, then said per binding
                error = f"{type(exc).__name__}"
        if error is not None:
            log.warning("record_gaps: %s not read: %s", binding["id"], error)
            by[binding["id"]] = {"type": tid, "relation": binding["relation"],
                                 "not_checked": f"read_failed: {error}"}
    return {"source": SOURCE, "scope": scope, "bindings": by,
            "gap": sum(b.get("gap", 0) for b in by.values()),
            "stale": sum(b.get("stale", 0) for b in by.values()),
            "failed": sum(1 for b in by.values()
                          if str(b.get("not_checked", "")).startswith("read_failed")),
            "families_not_checked": sorted(s for s in SOURCES if s != SOURCE)}


# ------------------------------------------------------------------ the other families

FAMILIES = ("bc", "graph_mail", "meetings", "mission_control", "sharepoint", "teams")
# Relations a family's reader derives by reading captured documents (the delta's document
# work), never read here: the typed fields of documents, container members, notices, people.
DERIVED = frozenset({"documentFields", "containerMembers", "notices", "noticeReferences",
                     "people"})
_POSITION = re.compile(r"@[^@]*-([0-9]+)$")
# the delta's watermark of each family's capture positions (``ontology.delta`` state meta)
REACH_KEY = {"bc": "bc_capture", "teams": "teams_capture", "meetings": "meetings_capture",
             "mission_control": "mission_control_capture", "graph_mail": "mail_version",
             "sharepoint-list": "sharepoint_list"}


class DeltaReach:
    """What the delta has reached (``<state>/projection/delta``): the records open in its
    queue (``changed``, not closed), each family's capture watermark (``REACH_KEY``) and
    when its last cycle began (``CURRENT.json``: built_at less its seconds). Read once,
    read-only."""

    def __init__(self, state_dir: Path) -> None:
        import datetime as dt
        import sqlite3
        root = Path(state_dir) / "projection" / "delta"
        conn = sqlite3.connect(f"file:{root / 'state.sqlite'}?mode=ro", uri=True, timeout=30)
        try:
            meta = {name: json.loads(value) for name, value in
                    conn.execute("SELECT name, value FROM meta")}
            self.open: dict[str, set[str]] = {}
            for source, key in conn.execute("SELECT source, key FROM changed "
                                            "WHERE closed <> 1"):
                self.open.setdefault(source, set()).add(key)
        finally:
            conn.close()
        self.marks = {family: meta.get(name) for family, name in REACH_KEY.items()}
        pointer = json.loads((root / "CURRENT.json").read_text(encoding="utf-8"))
        built = dt.datetime.fromisoformat(str(pointer["built_at"]).replace("Z", "+00:00"))
        took = float((pointer.get("seconds") or {}).get("total") or 0)
        self.cycle_started = (built - dt.timedelta(seconds=took)).isoformat().replace(
            "+00:00", "Z")

    def in_flight(self, handle: str, recorded_at: Any = None,
                  position: int | None = None) -> bool:
        """Whether the delta has not reached the record of ``handle`` yet."""
        from ontology.delta import record_of_handle
        hit = record_of_handle(handle)
        if hit is None:
            return False
        if json.dumps(list(hit[1])) in self.open.get(hit[0], ()):
            return True
        family = "sharepoint-list" if handle.startswith("sharepoint-list://") else hit[0]
        if position is None and family in REACH_KEY and family != "graph_mail":
            found = _POSITION.search(handle)
            position = int(found.group(1)) if found else None
        mark = self.marks.get(family)
        if position is not None and isinstance(mark, int):
            return position > mark
        # no position to compare (a SharePoint file's handle names its eTag)
        return isinstance(recorded_at, str) and recorded_at > self.cycle_started


def family_bindings(schema: Any, family: str) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """(type id, binding) of every binding of ``family`` with a relation and a key."""
    for tid, spec in sorted(schema.object_types.items()):
        for b in spec.get("bindings") or ():
            if b.get("source") == family and b.get("relation") and b.get("key"):
                yield tid, b


def judge_records(pg: Any, tid: str, binding: Mapping[str, Any],
                  held_out: Mapping[str, str],
                  items: Iterable[tuple[list[dict[str, Any]], bool]]) -> dict[str, Any]:
    """The counts of one binding of a capture family and its gap ids: ``items`` are the
    current captured records, each (its rows, whether the delta has not reached it)."""
    out: dict[str, Any] = {"type": tid, "relation": binding["relation"]}
    held = {r[0]: bool(r[1]) for r in pg.execute(HELD_OF, (binding["id"],))}
    counts = dict.fromkeys(("captured", "unreadable", "filtered", "no_key", "served",
                            "removed", "missing", "excluded", "in_flight", "gap"), 0)
    removed_by: dict[str, int] = {}
    gaps: list[str] = []
    seen: set[str] = set()
    for rows, fresh in items:
        counts["captured"] += 1
        state, oid = _expected(tid, binding, rows)
        if state != "kept" or oid is None:
            counts[state] += 1
            continue
        if oid in seen:        # two captured records naming one object: one record
            continue
        seen.add(oid)
        why = held_out.get(oid)
        if why == "excluded":
            counts["excluded"] += 1
        elif why is not None:
            counts["removed"] += 1
            basis = why.removeprefix("removed:")
            removed_by[basis] = removed_by.get(basis, 0) + 1
        elif oid in held:
            counts["missing" if held[oid] else "served"] += 1
        elif fresh:
            counts["in_flight"] += 1
        else:
            counts["gap"] += 1
            gaps.append(oid)
    out.update(counts, gaps=sorted(gaps))
    if removed_by:
        out["removed_by"] = removed_by
    return out


def _store_records(source: Any, relation: str, reach: DeltaReach, tally: dict[str, int]
                   ) -> Iterator[tuple[list[dict[str, Any]], bool]]:
    """The current records of one relation of a capture source, by record key: (rows,
    in flight). A record whose newest version is missing from the source is counted in
    ``tally['source_missing']``, never yielded."""
    current: dict[str, Any] = {}
    for record in source.records([relation])[relation]:
        if record.superseded_at is None:
            current[record.record_key] = record
    for record in current.values():
        if record.missing_from_source_since is not None:
            tally["source_missing"] += 1
            continue
        yield [dict(record.row)], reach.in_flight(record.l1_handle, record.recorded_at)


# Mail, a mailbox at a time: each message's newest version (``MailCaptures``: its latest
# interval; a removal ends it), and the captured file attachments of that version.
_MAIL_LATEST = ("SELECT m.message_id, m.version_id, m.l1_handle, m.record, m.recorded_at, "
                "m.removed_reason IS NOT NULL FROM messages m WHERE m.mailbox_id = ? AND "
                "m.version_id = (SELECT MAX(x.version_id) FROM messages x WHERE x.mailbox_id "
                "= m.mailbox_id AND x.message_id = m.message_id)")
_MAIL_ATTACHED = ("SELECT a.attachment_id, a.metadata, a.content_sha256, a.content_status "
                  "FROM attachments a WHERE a.message_handle = ? AND a.l1_handle IS NOT NULL "
                  "AND a.content_sha256 IS NOT NULL")


def _mail_records(db: Any, relation: str, reach: DeltaReach, exclusion: Any,
                  tally: dict[str, int]) -> Iterator[tuple[list[dict[str, Any]], bool]]:
    """The current messages (or their captured attachments) of every mailbox the people
    exclusion does not name, each mailbox one short read."""
    from ontology.project import MailCaptures
    mailboxes = [r[0] for r in db.execute("SELECT DISTINCT mailbox_id FROM folders "
                                          "ORDER BY 1")]
    for mailbox in mailboxes:
        if exclusion.is_excluded(mailbox):
            tally["mailbox_excluded"] += 1
            continue
        for message_id, version, handle, record, recorded, removed in db.execute(
                _MAIL_LATEST, (mailbox,)).fetchall():
            if removed:
                tally["source_missing"] += 1
                continue
            fresh = reach.in_flight(handle, recorded, version)
            if relation == "messages":
                yield [MailCaptures._message_row(record)], fresh
                continue
            for attachment_id, metadata, sha, status in db.execute(_MAIL_ATTACHED,
                                                                   (handle,)).fetchall():
                yield [{**json.loads(metadata), "mailbox": mailbox, "message_id": message_id,
                        "attachment_id": attachment_id, "content_sha256": sha,
                        "content_status": status}], fresh


def _mail_exclusion(environ: Mapping[str, str]) -> Any:
    """The delta's people exclusion (``PeopleExclusion.from_env``), or None when it cannot
    be used: mail is then not judged."""
    from integrations.people_exclusion import PeopleExclusion
    try:
        exclusion = PeopleExclusion.from_env(environ)
    except Exception as exc:  # noqa: BLE001 - said: mail not judged
        log.warning("record_gaps: people exclusion unreadable: %s", type(exc).__name__)
        return None
    return None if exclusion.unavailable or not exclusion.count else exclusion


def audit_families(connect: Callable[[], Any], state_dir: Path, schema: Any,
                   families: Sequence[str] = FAMILIES,
                   environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Every binding of ``families`` judged as :func:`audit` judges the mirror's (module
    doc); a family or binding that could not be read is said, never taken as no gap."""
    import os
    import sqlite3
    from operating.host import capture_held, open_state_capture, state_capture_paths
    environ = os.environ if environ is None else environ
    unknown = sorted(set(families) - set(FAMILIES))
    if unknown:
        raise ValueError(f"unknown capture family: {unknown}")
    by: dict[str, Any] = {}
    bindings = {f: list(family_bindings(schema, f)) for f in families}

    def said(why: str, family: str) -> None:
        for tid, b in bindings[family]:
            by.setdefault(b["id"], {"type": tid, "relation": b["relation"],
                                    "not_checked": why})
    try:
        reach = DeltaReach(state_dir)
        pg = connect()
        try:
            held_out = held_out_of(pg, [b["id"] for f in families for _t, b in bindings[f]])
        finally:
            pg.close()
    except Exception as exc:  # noqa: BLE001 - nothing judged without them (fail closed)
        for family in families:
            said(f"read_failed: {type(exc).__name__}", family)
        return {"families": list(families), "bindings": by, "gap": 0, "failed": len(by)}
    paths = state_capture_paths(state_dir)
    for family in families:
        if not capture_held(state_dir, family):
            said("store_absent", family)
            continue
        exclusion = _mail_exclusion(environ) if family == "graph_mail" else None
        for tid, b in bindings[family]:
            reason = "derived_relation" if b["relation"] in DERIVED else _not_checked(b)
            if reason is not None:
                by[b["id"]] = {"type": tid, "relation": b["relation"], "not_checked": reason}
                continue
            if family == "graph_mail" and exclusion is None:
                by[b["id"]] = {"type": tid, "relation": b["relation"],
                               "not_checked": "exclusion_unavailable"}
                continue
            tally = {"source_missing": 0, "mailbox_excluded": 0}
            try:
                pg = connect()
                try:
                    if family == "graph_mail":
                        db = sqlite3.connect(f"file:{paths[family]}?mode=ro", uri=True,
                                             timeout=30)
                        try:
                            found = judge_records(pg, tid, b, held_out, _mail_records(
                                db, b["relation"], reach, exclusion, tally))
                        finally:
                            db.close()
                    else:
                        with open_state_capture(state_dir, family) as source:
                            found = judge_records(pg, tid, b, held_out, _store_records(
                                source, b["relation"], reach, tally))
                finally:
                    pg.close()
                found.update({k: v for k, v in tally.items() if v})
                by[b["id"]] = found
            except Exception as exc:  # noqa: BLE001 - said per binding, never no gap
                log.warning("record_gaps: %s not read: %s", b["id"], type(exc).__name__)
                by[b["id"]] = {"type": tid, "relation": b["relation"],
                               "not_checked": f"read_failed: {type(exc).__name__}"}
    return {"families": list(families), "bindings": by,
            "gap": sum(b.get("gap", 0) for b in by.values()),
            "failed": sum(1 for b in by.values()
                          if str(b.get("not_checked", "")).startswith("read_failed"))}


def to_queue(report: Mapping[str, Any], limit: int) -> list[str]:
    """The first ``limit`` gap and stale records, by binding then gaps before stale, each
    once."""
    out: list[str] = []
    seen: set[str] = set()
    for bid in sorted(report["bindings"]):
        b = report["bindings"][bid]
        for oid in [*(b.get("gaps") or ()), *(b.get("stale_ids") or ())]:
            if oid not in seen and len(out) < limit:
                seen.add(oid)
                out.append(oid)
    return out


def summary(report: Mapping[str, Any]) -> dict[str, Any]:
    """The report with each binding's gap ids cut to a sample (the count stays whole)."""
    out = dict(report)
    out["bindings"] = {bid: {**{k: v for k, v in b.items() if k not in ("gaps", "stale_ids")},
                             **({"gap_sample": list(b["gaps"][:SAMPLE])} if b.get("gaps")
                                else {}),
                             **({"stale_sample": list(b["stale_ids"][:SAMPLE])}
                                if b.get("stale_ids") else {})}
                       for bid, b in report["bindings"].items()}
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("audit", "queue"):
        p = sub.add_parser(name)
        if name == "queue":
            p.add_argument("label")
            p.add_argument("--max", type=int, required=True)
        p.add_argument("--state", default="/data/plx-state")
        p.add_argument("--dsn", default=None)
        p.add_argument("--json", action="store_true", help="every gap id, not a sample")
        p.add_argument("--binding", action="append", default=None,
                       help="only this mirror binding id (repeatable; default every one)")
    sub.choices["audit"].add_argument(
        "--family", action="append", choices=FAMILIES,
        help="audit this capture family instead of the Portal mirror (repeatable)")
    args = parser.parse_args(argv)
    import sqlite3
    import psycopg
    from ontology.schema import load_schema
    from operating.pg import config, link_gaps
    if getattr(args, "family", None) and args.binding:
        print(json.dumps({"error": "--binding names mirror bindings; not with --family"}))
        return 2
    if getattr(args, "family", None):
        dsn = args.dsn or config.dsn()

        def connect_ro() -> Any:
            pg = psycopg.connect(dsn, autocommit=True)
            pg.execute("SET statement_timeout = '600s'")
            pg.execute("SET default_transaction_read_only = on")
            return pg
        report = audit_families(connect_ro, Path(args.state), load_schema(),
                                list(dict.fromkeys(args.family)))
        print(json.dumps(report if args.json else summary(report), indent=1, sort_keys=True,
                         default=str))
        return 2 if report["failed"] else 1 if report["gap"] else 0
    path = Path(args.state) / "case-runtime" / "source-mirror.sqlite"
    try:
        mirror = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        mirror.execute("PRAGMA query_only = 1")
    except sqlite3.Error as exc:
        print(json.dumps({"error": f"mirror_unreadable: {type(exc).__name__}"}))
        return 2
    dsn = args.dsn or config.dsn()

    def connect() -> Any:
        pg = psycopg.connect(dsn, autocommit=True)
        pg.execute("SET statement_timeout = '600s'")
        return pg
    try:
        try:
            report = audit(connect, mirror, load_schema(), only=args.binding)
        except ValueError as exc:   # a binding id the schema does not read from the mirror
            print(json.dumps({"error": str(exc)}))
            return 2
        if args.command == "queue":
            if report["failed"]:
                report["queue"] = {"queued": 0, "refused": f"{report['failed']} bindings "
                                   "not read: no queue from a partial audit"}
            else:
                with psycopg.connect(dsn) as pg:
                    report["queue"] = link_gaps.queue(pg, args.label,
                                                      to_queue(report, args.max))
    finally:
        mirror.close()
    print(json.dumps(report if args.json else summary(report), indent=1, sort_keys=True,
                     default=str))
    return 2 if report["failed"] else 1 if report["gap"] or report.get("stale") else 0


if __name__ == "__main__":
    sys.exit(main())
