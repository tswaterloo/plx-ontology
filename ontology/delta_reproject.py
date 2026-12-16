"""The delta's side of the re-projection queue (``ontology.reproject``): the objects a schema
migration (or a repair: ``operating.pg.link_gaps``) queued are opened again in the delta
state, so the next cycle projects them under the served schema (``ontology.delta``)."""

from __future__ import annotations

from typing import Any, Callable, Mapping, TYPE_CHECKING

if TYPE_CHECKING:
    from ontology.delta import Base, State


def reproject_requests(state: "State", base: "Base", environ: Mapping[str, str],
                       report: dict[str, Any],
                       excluded: Callable[[str], bool] | None = None) -> int:
    """Open again the records of the objects a schema migration queued in the Postgres
    ontology (``ontology.reproject``: changed since its snapshot, or held out of a layer
    of the schema it moved from, or a version its text index has no fields of yet,
    ``text_index.reprojected``): this cycle projects them under its schema, and the
    queue entry goes when a layer of the served schema replaces the object
    (``operating.pg.ontology_delta``). Nothing without Postgres; a failure to read the
    queue is reported and changes nothing.

    An object a delta cycle projected is found in the state (``owned``). Every other one
    (projected only by the generation build or a migration: REPROJ-1115, 181,541 of
    188,603 queued on 11-15) is found by its versions' L1 handles in Postgres
    (:func:`record_of_handle`). An object whose handles name no record the delta reads (a
    person of the people directory, an object gone) stays queued and is counted
    (``no_record``); one with no version and no object row left goes (``gone``). A mail
    record is opened only when ``excluded`` says its mailbox is not left out (the people
    exclusion, decided as ``discover`` decides changed mail): with no guard every mail
    record stays queued (fail closed)."""
    from ontology.delta import SOURCES, _chunks, _order, _tuple, record_of_handle
    # the delta's own Postgres (Base(postgres=...) stores the DSN in ``base._dsn`` while
    # ``base.postgres`` is a bool; also honor PLX_DELTA_PG=1 + PLX_PG_DSN for SQLite-base
    # runs, keeping this module below the operating layer).
    dsn = getattr(base, "_dsn", None)
    if not dsn and isinstance(base.postgres, str):
        dsn = base.postgres
    if not dsn and (base.postgres or environ.get("PLX_DELTA_PG") == "1"):
        dsn = environ.get("PLX_PG_DSN")
    if not dsn:
        return 0
    try:
        import psycopg
        with psycopg.connect(dsn, connect_timeout=5) as pg:
            if not pg.execute("SELECT to_regclass('ontology.reproject') IS NOT NULL"
                              ).fetchone()[0]:
                return 0
            ids = [r[0] for r in pg.execute("SELECT object_id FROM ontology.reproject")]
            records = state.owned_records(ids)
            unknown = sorted(set(ids) - set(records))
            handles: dict[str, set[str]] = {}
            for part in _chunks(unknown, 10_000):
                for oid, handle in pg.execute(
                        "SELECT object_id, l1_handle FROM ontology.object_versions WHERE "
                        "object_id = ANY(%s)", (list(part),)):
                    handles.setdefault(oid, set()).add(handle)
            # an entry whose object has no version and no row left (a person the people
            # exclusion removed, a list item deleted upstream: 12-01, 482 such entries were
            # asked again every cycle since 11-11) can never be replaced by a layer: it
            # leaves the queue, counted (``gone``); a day's grace for an object a layer of
            # an older schema held out and has not projected yet
            gone = pg.execute(
                "DELETE FROM ontology.reproject r WHERE r.object_id = ANY(%s) AND r.since < "
                "now() - interval '1 day' AND NOT EXISTS (SELECT 1 FROM ontology.objects o "
                "WHERE o.object_id = r.object_id) AND NOT EXISTS (SELECT 1 FROM "
                "ontology.object_versions v WHERE v.object_id = r.object_id)",
                ([oid for oid in unknown if oid not in handles],)).rowcount
    except Exception as exc:  # noqa: BLE001 - reported; the queue stays for the next cycle
        report["reproject"] = {"error": type(exc).__name__}
        return 0
    if not ids:
        return 0
    wanted: set[tuple[str, Any]] = {(source, key) for source, key in records.values()}
    resolved = no_record = 0
    mirror_keys = _mirror_keys() if any(oid not in handles for oid in unknown) else {}
    for oid in unknown:
        found = {hit for hit in map(record_of_handle, sorted(handles.get(oid, ())))
                 if hit is not None and hit[0] in SOURCES}
        if not found and oid not in handles:
            # never served (no version to name its record: a captured row the delta never
            # projected, ``operating.pg.record_gaps``): its binding's capture key, the
            # mirror's (relation, key JSON) the object id's native key is
            hit = _capture_key(oid, mirror_keys)
            found = {hit} if hit is not None else set()
        if found:
            resolved += 1
            wanted.update((source, _tuple(key)) for source, key in found)
        else:
            no_record += 1
    by_source: dict[str, set[Any]] = {}
    withheld = 0
    for source, key in wanted:
        if source == "graph_mail" and (excluded is None or excluded(key[0])):
            withheld += 1      # left out, undecided or no guard: stays queued, unread
            continue
        by_source.setdefault(source, set()).add(key)
    for source, keys in by_source.items():   # asked again each cycle: keeps its place
        state.add(source, sorted(keys, key=_order), keep_place=True)
    opened = sum(len(keys) for keys in by_source.values())
    # the records opened here, for this cycle only (popped by ``build_delta``): a record a
    # migration queued has its links projected again, never kept (``ontology.delta_kept``)
    report["_reprojected"] = {s: set(keys) for s, keys in by_source.items()}
    report["reproject"] = {"queued": len(ids), "owned": len(records),
                           "resolved": resolved, "no_record": no_record,
                           "unknown": no_record, "records": opened,
                           "mail_withheld": withheld, "gone": gone,
                           "by_source": {s: len(k) for s, k in sorted(by_source.items())}}
    return opened


def _mirror_keys() -> dict[str, str]:
    """binding id -> relation of every binding the schema reads from the source mirror
    (``portal_api``); {} when the schema cannot be read (said by the caller's counts)."""
    try:
        from ontology.schema import load_schema
        schema = load_schema()
    except Exception:  # noqa: BLE001 - no schema: no capture key, counted no_record
        return {}
    return {b["id"]: b["relation"] for spec in schema.object_types.values()
            for b in spec.get("bindings") or ()
            if b.get("source") == "portal_api" and b.get("relation") and b.get("key")}


def _capture_key(object_id: str, relations: Mapping[str, str]) -> tuple[str, Any] | None:
    """("portal_api", (relation, key JSON)) of an object id whose binding reads the source
    mirror: the id's native key is the canonical JSON of the binding key, which is the
    mirror's ``key_json`` of the row (``ontology.project.object_id_of``); None for any
    other binding or an id that does not parse. A key the mirror does not hold reads no
    row: the delta projects nothing and the entry leaves the queue as ``gone``."""
    import json
    from ontology.delta import _tuple
    from ontology.project import native_key_of
    parts = object_id.split(":", 2)
    if len(parts) != 3 or parts[1] not in relations:
        return None
    try:
        key = json.loads(native_key_of(object_id))
    except ValueError:
        return None
    if not isinstance(key, dict) or not key:
        return None
    return "portal_api", _tuple((relations[parts[1]],
                                 json.dumps(key, sort_keys=True, separators=(",", ":"),
                                            ensure_ascii=False)))
