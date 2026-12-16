"""Owned records whose content did not change keep their served links.

A delta cycle owns every record it follows and replaces every link at an owned end, so it
projects every link partner of every owned record again (``ontology.delta.closure``). A
record whose captures since the version its served object cites say what that version says
(a Teams chat whose ``last_activity_at`` moved; a record opened only because another
links to it now) gets the same links back, re-minted: 56-58% of the objects three 12-15
cycles projected were such partners. Such a record is *kept*: its object, versions and
values are projected and applied as before, but its link partners are not projected and
the apply leaves its served links whose other end the layer does not own as they were
(``operating.pg.ontology_delta._links_staged``); a link to a record the layer does own is
written from both ends as before.

A record is kept only when, by construction, no link of it to an unowned record can differ:

* each binding over its relation writes rows that are a function of its own records alone
  (:func:`own_rows_bindings`: its unit reads no other binding: no lineage, marking, unit or
  currency read through a link, no event qualifier, no stand-in, no ETL copy), so the
  partners feed nothing but the links;
* its captures since the served version say the same: Portal, every path a binding reads
  (``delta_restamp._restamped``, the discovery's restamp check, which also refuses a removal
  and a lineage reclassification); a capture store, every version since is the served one
  but for the relation's declared write stamps (``ontology.stamps``, the projector's own
  fold), with the same lineage and access unit and no removal or absence (:func:`store_same`);
* it is judged twice: when the closure is cut (live captures) and again on the cycle's own
  subset files, the snapshot the projection reads (``ontology.delta``); a record that fails
  the second is closed with its partners as before;
* the apply checks once more that its projected access and markings are the served ones;
  a record that differs keeps its links this cycle and is queued to be projected again
  whole (``ontology.reproject``).

What changes for a kept record: its links keep the id, evidence, reason and span they were
written with (the capture at which they last changed), instead of being re-minted from its
newest restamp. Which links exist, their ends, type, tier, markings and openness do not,
nor any business view. Over a SQLite base nothing is kept (its readers take an owned
object's links from the layer alone).

Stdlib only.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from typing import Any, Iterable, Mapping

KEPT_TABLE = "delta_links_kept"
# Sources whose records may be kept: Portal and the capture stores (mail and SharePoint
# documents feed mention and text-match links, read from their text: never kept).
KEPT_SOURCES = ("portal_api", "bc", "teams", "mission_control", "meetings")


def own_rows_bindings(schema: Any) -> frozenset[str]:
    """The bindings whose projected rows read their own records alone: the binding's unit
    depends on that binding only (``project_incremental.plan``), no binding stands for it
    or is stood for by it, and its relation is not ETL re-inserted."""
    from ontology.project import ETL_REINSERTED, binding_unit
    from ontology.project_incremental import plan
    p = plan(schema)
    if not p.acyclic:
        return frozenset()
    stood = {(b.get("stands_for") or {}).get("binding") for _, b in p.bindings.values()}
    out = set()
    for bid, (_tid, b) in p.bindings.items():
        if p.units.get(binding_unit(bid)) != frozenset({bid}):
            continue
        if b.get("stands_for") or bid in stood:
            continue
        if b.get("relation") in ETL_REINSERTED.get(b.get("source"), {}):
            continue
        out.add(bid)
    return frozenset(out)


def eligible(plan: Any, own: frozenset[str], source: str, key: Any) -> bool:
    """Whether every binding over the record's relation writes rows of its own records
    alone (and there is one)."""
    from ontology.delta import record_relation
    if source not in KEPT_SOURCES:
        return False
    bids = plan.by_relation.get((source, record_relation(source, key))) or []
    return bool(bids) and all(bid in own for bid in bids)


def served_captures(base: Any, source: str, keys: Iterable[Any]) -> dict[Any, int]:
    """record -> the newest capture the served object's current versions cite (records
    with no served object, or a handle that names no capture, are left out)."""
    from ontology.delta import _chunks, handle_prefix, portal_capture
    prefixes = {handle_prefix(source, key): key for key in set(keys)}
    out: dict[Any, int] = {}
    for rows in base._parts(
            "SELECT p.value, v.l1_handle FROM json_each(?) p JOIN object_versions v "
            "ON v.l1_handle >= p.value AND v.l1_handle < p.value || ? "
            "WHERE v.superseded_at IS NULL",
            ((json.dumps(list(part)), "\U0010ffff") for part in _chunks(sorted(prefixes)))):
        for prefix, handle in rows:
            capture = handle_capture(source, handle)
            if capture is None:
                continue
            key = prefixes[prefix]
            out[key] = max(out.get(key, capture), capture)
    return out


def handle_capture(source: str, handle: str) -> int | None:
    """The capture id an L1 handle cites (``...@<generation>-<capture>`` of a capture store,
    ``portal_capture`` of a Portal one); None when it names none."""
    if source == "portal_api":
        from ontology.delta import portal_capture
        parsed = portal_capture(handle)
        return parsed[0] if parsed else None
    tail = handle.rpartition("@")[2]
    number = tail.rpartition("-")[2]
    return int(number) if number.isdigit() else None


def store_same(conn: sqlite3.Connection, family: str, key: tuple[str, str], served: int,
               stamps: Mapping[tuple[str, str], Any]) -> bool:
    """Every version of the capture-store record ``key`` from capture ``served`` on is
    that version but for its relation's declared write stamps (the projector's
    ``sighting_key``), with the same lineage and access unit, still present at the source,
    and the record never had a removal stretch."""
    from ontology.delta import record_relation
    kind, path = key
    rows = conn.execute(
        "SELECT capture_id, payload, lineage, unit, missing_from_source_since FROM versions "
        "WHERE kind = ? AND path = ? AND capture_id >= ? ORDER BY capture_id",
        (kind, path, served)).fetchall()
    if not rows or rows[0][0] != served or rows[-1][4] is not None:
        return False
    if conn.execute("SELECT 1 FROM removals WHERE kind = ? AND path = ? LIMIT 1",
                    (kind, path)).fetchone() is not None:
        return False
    declared = stamps.get((family, record_relation(family, key) or ""))

    def sighting(payload: str) -> str | None:
        try:
            row = json.loads(payload).get("row")
        except (ValueError, AttributeError):
            return None
        if declared is not None:
            return declared.sighting_key(row)
        return json.dumps(row, sort_keys=True, separators=(",", ":"), default=str)
    first = sighting(rows[0][1])
    return first is not None and all(
        r[2] == rows[0][2] and r[3] == rows[0][3] and sighting(r[1]) == first
        for r in rows[1:])


class Judge:
    """Which records of a cycle keep their links (module docstring), judged against one
    snapshot of the captures: ``mirror`` (a Portal mirror file) and ``stores`` (family ->
    a capture-store file), read-only."""

    def __init__(self, plan: Any, own: frozenset[str], mirror: Any,
                 stores: Mapping[str, Any]) -> None:
        from ontology.stamps import load
        self.plan, self.own = plan, own
        self.mirror, self.stores = mirror, dict(stores)
        self.stamps = load()

    def same(self, source: str, keys: Iterable[Any], served: Mapping[Any, int]) -> set[Any]:
        """The records of ``keys`` (of ``source``) whose captures since ``served`` say the
        same (a record with no served capture is not)."""
        from ontology.delta import _restamped
        from ontology.delta_io import _ro
        keys = [k for k in keys if k in served]
        if not keys:
            return set()
        out: set[Any] = set()
        if source == "portal_api":
            if self.mirror is None:
                return out
            with contextlib.closing(_ro(self.mirror)) as conn:
                has_reason = any(r[1] == "reason" for r in conn.execute(
                    "PRAGMA table_info(capture)"))
                for key in keys:
                    key = tuple(key)
                    now = conn.execute("SELECT max(capture_id) FROM row_current WHERE "
                                       "relation = ? AND key_json = ?", key).fetchone()[0]
                    if now is not None and now <= served[key]:
                        # no capture since the served one: the same, unless a removal
                        # stretch opened or closed (a removal is never a restamp)
                        if conn.execute("SELECT 1 FROM row_removal WHERE relation = ? AND "
                                        "key_json = ? LIMIT 1", key).fetchone() is None:
                            out.add(key)
                    elif _restamped(conn, self.plan, key, served[key], has_reason):
                        out.add(key)
            return out
        path = self.stores.get(source)
        if path is None:
            return out
        with contextlib.closing(_ro(path)) as conn:
            for key in keys:
                if store_same(conn, source, tuple(key), served[key], self.stamps):
                    out.add(key)
        return out


def note_kept(store: Any, object_ids: Iterable[str]) -> None:
    """List in the layer the owned objects whose links to unowned objects stay as served."""
    with contextlib.closing(sqlite3.connect(store, isolation_level=None)) as conn:
        conn.execute(f"CREATE TABLE IF NOT EXISTS {KEPT_TABLE} (object_id TEXT PRIMARY KEY)")
        conn.execute("BEGIN")
        conn.executemany(f"INSERT OR IGNORE INTO {KEPT_TABLE} VALUES (?)",
                         [(oid,) for oid in object_ids])
        conn.execute("COMMIT")


def kept_of(conn: sqlite3.Connection) -> set[str]:
    """The objects a layer lists as keeping their served links (none: an older layer)."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (KEPT_TABLE,)).fetchone() is None:
        return set()
    return {r[0] for r in conn.execute(f"SELECT object_id FROM {KEPT_TABLE}")}
