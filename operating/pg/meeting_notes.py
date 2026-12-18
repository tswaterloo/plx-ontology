"""What recorded meetings settled, as rows the Ask reads under the meeting's own door.

The model reads each transcript once (``operating.meeting_followup``: summary, decisions,
action items with their owner, due date and records, open questions, risks, each tied to its
exact quote). ``publish`` keeps every follow-up read from a captured Teams transcript in
``assist.meeting_items`` (migration 0149): one row per summary sentence and item, with the
capture handle of the transcript it came from (``handle``: its provenance) and its own
markings (``meeting_followup.item_markings``: the meeting's, plus ``hr`` and ``pii`` when the
model found that sentence or item sensitive or did not say: owner 2026-12-17, model-only).

WHO SEES A ROW (``view_ddl``): the guarded view ``<schema>_sql.meeting_notes`` (plx.sql's AI
door) shows an item only with the transcript it came from, as the reader's own guarded
``meeting_transcripts`` view shows that transcript now (its unit, its participants and their
departments, ``operating.meeting_audience``; the people exclusion; Freightcom): access
follows from the source mechanically; what the model said only ever narrows it: an
``hr``-marked item (its meeting judged sensitive, or the item itself, or undecided) is shown
to a full reader only. The table itself is read by no reader
role (migration 0149 revokes it): only through this view.

``elsewhere``: how many meetings the reader may NOT open, only because they are not theirs or
their department's (every other door condition, the people exclusion first, holds), hold
items matching some words (a number, nothing else: no title, date, text, and no person unless the one switch
``PLX_MEETING_POINTER_NAMES`` is on, default off: then their organizers' names), never
counting an ``hr`` or ``pii`` marked meeting; a full reader reads every meeting, so it is
always 0 for them.

Evidence: isolated-fixture (``operating/tests/test_meeting_followup.py``)."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping, Sequence

TABLE = "assist.meeting_items"
VIEW = "meeting_notes"
SOURCE_VIEW = "meeting_transcripts"
COLUMNS = ("meeting_id", "item_id", "handle", "kind", "text", "quote", "cite", "said_by",
           "owner_name", "owner_address", "owner_basis", "due", "records", "status",
           "meeting_title", "meeting_start", "markings", "model", "digest", "rows_digest",
           "embed_model", "embedding")
KINDS = ("summary", "decision", "action", "question", "risk")
# the words an item is matched by: the expression of migration 0150's index
WORDS = ("to_tsvector('english', coalesce(m.text, '') || ' ' || coalesce(m.quote, '') || ' ' "
         "|| coalesce(m.meeting_title, ''))")
_FULL = ("coalesce((nullif(current_setting('plx.reader_self', true), '')::jsonb->>'full') "
         "= 'true', false)")
# the reader is a full reader (the transcript door's own setting): the one definition, read by
# the company picture's views too (``picture_views``)
FULL_READER_SQL = _FULL


def rows_of(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The table rows of one follow-up: none unless it was read by the model and came from
    a captured transcript (its handle: the door's provenance; an export has none)."""
    meeting = record.get("meeting") or {}
    handle = meeting.get("handle")
    extraction = record.get("extraction") or {}
    if not handle or extraction.get("status") != "read":
        return []
    from operating.meeting_followup import item_markings
    base = {"meeting_id": meeting["meeting_id"], "handle": handle,
            "meeting_title": meeting.get("title"), "meeting_start": meeting.get("start"),
            "model": extraction.get("model") or "", "digest": meeting.get("digest") or ""}
    out = []
    for n, point in enumerate(record.get("summary_points") or ()):
        out.append({**base, "item_id": f"s_{n}", "kind": "summary", "text": point["text"],
                    "quote": point.get("quote"), "cite": point["citations"][0],
                    "markings": item_markings(point, meeting)})
    for plural in ("decisions", "actions", "questions", "risks"):
        for item in record.get(plural) or ():
            owner = item.get("owner") or {}
            out.append({**base, "item_id": item["id"], "kind": item["kind"],
                        "text": item["text"], "quote": item.get("quote"),
                        "cite": item["citations"][0], "said_by": item.get("said_by"),
                        "owner_name": owner.get("name"), "owner_address": owner.get("address"),
                        "owner_basis": item.get("owner_basis") or (
                            "unassigned" if item["kind"] == "action" else None),
                        "due": item.get("due"),
                        "records": [lk["object_id"] for lk in item.get("records") or ()
                                    if lk.get("status") == "linked"],
                        "status": item.get("status"),
                        "markings": item_markings(item, meeting)})
    stamp = hashlib.sha256(json.dumps(out, sort_keys=True, default=str).encode("utf-8")
                           ).hexdigest()[:32]  # guard-ok: fixed-length derived identifier
    return [{**{c: None for c in COLUMNS}, "records": [], **r, "rows_digest": stamp}
            for r in out]


def words_of(row: Mapping[str, Any]) -> str:
    """What an item is found by, in words and by meaning: its text, quote and meeting."""
    return " ".join(str(row.get(k) or "") for k in ("text", "quote", "meeting_title")).strip()


def _vector(values: Sequence[float]) -> str:
    return "[" + ",".join(f"{float(v):.6g}" for v in values) + "]"


def embed_rows(rows: list[dict[str, Any]], embedder: Any) -> str | None:
    """Each row's ``embedding`` by the search's own embedder (``default_embedder``), with
    its model's name; None when it embedded them, else why not (the rows keep none and are
    embedded at a later publish: said in the counts, never silent)."""
    if embedder is None:
        return "no_embedder"
    try:
        model = embedder.model
        vectors = embedder.embed([words_of(r) for r in rows]) if model else None
    except Exception as exc:  # noqa: BLE001 - said in the counts, embedded later
        return "embed_failed:" + type(exc).__name__
    if not model or vectors is None or len(vectors) != len(rows):
        return "embedder_unavailable"
    for row, vec in zip(rows, vectors):
        row["embed_model"], row["embedding"] = model, _vector(vec)
    return None


def publish(pg: Any, records: Iterable[Mapping[str, Any]], embedder: Any = None, *,
            remove_gone: bool = True) -> dict[str, Any]:
    """Each follow-up's rows in the table, a meeting's rows replaced whole in one
    transaction only when they changed (``rows_digest``) or were kept without their
    embedding; a meeting no longer read (or gone from the store) keeps no row, unless
    ``remove_gone`` is False (the store could not read every follow-up: ``kept`` says how
    many meetings were left as they were). Counts."""
    held = dict(pg.execute(f"SELECT meeting_id, max(rows_digest) FROM {TABLE} "
                           "GROUP BY meeting_id").fetchall())
    bare = {r[0] for r in pg.execute(f"SELECT DISTINCT meeting_id FROM {TABLE} WHERE "
                                     "embedding IS NULL").fetchall()}
    counts: dict[str, Any] = {"meetings": 0, "written": 0, "unchanged": 0, "removed": 0,
                              "rows": 0, "not_embedded": 0}
    seen = set()
    for record in records:
        rows = rows_of(record)
        mid = (record.get("meeting") or {}).get("meeting_id")
        if not rows:
            continue
        seen.add(mid)
        counts["meetings"] += 1
        if held.get(mid) == rows[0]["rows_digest"] and mid not in bare:
            counts["unchanged"] += 1
            continue
        why = embed_rows(rows, embedder)
        if why is not None:
            counts["not_embedded"] += 1
            counts["embed_problem"] = why
            if held.get(mid) == rows[0]["rows_digest"]:
                counts["unchanged"] += 1
                continue
        with pg.transaction():
            pg.execute(f"DELETE FROM {TABLE} WHERE meeting_id = %s", (mid,))
            for row in rows:
                pg.execute(f"INSERT INTO {TABLE} ({', '.join(COLUMNS)}) VALUES "
                           f"({', '.join(['%s'] * (len(COLUMNS) - 1))}, %s::halfvec)",
                           [row[c] for c in COLUMNS])
        counts["written"] += 1
        counts["rows"] += len(rows)
    gone = sorted(set(held) - seen)
    if gone and not remove_gone:
        counts["kept"] = len(gone)
    elif gone:
        pg.execute(f"DELETE FROM {TABLE} WHERE meeting_id = ANY(%s)", (gone,))
        counts["removed"] = len(gone)
    return counts


def view_ddl(dst: str) -> str:
    """``CREATE VIEW <dst>.meeting_notes`` (module doc): each item with the transcript row
    of its handle that the reader's own guarded ``meeting_transcripts`` view shows now."""
    from operating.pg import business_views as bv
    return (
        f"CREATE OR REPLACE VIEW {dst}.{VIEW} WITH (security_barrier) AS SELECT m.kind, "
        "m.text, m.quote, m.said_by, m.owner_name, m.owner_address, m.owner_basis, m.due, "
        "m.status, m.records, m.meeting_title AS meeting, m.meeting_start, "
        f"(m.meeting_start AT TIME ZONE '{bv.BUSINESS_TZ}')::date AS meeting_date, "
        "t.ical_uid, split_part(m.cite, '#', 2) AS at, t.handle, "
        f"{WORDS} AS words, m.embed_model, m.embedding "
        f"FROM {TABLE} m JOIN {dst}.{SOURCE_VIEW} t ON t.handle = m.handle "
        f"WHERE NOT ('hr' = ANY(m.markings)) OR {_FULL}")


def _not_theirs(dst: str, src: str, t: str = "t") -> str:
    """The transcript row ``t`` passes every condition of the reader's guarded door (the
    unit, the people exclusion and its decided set, hidden ids, Freightcom, the settings:
    ``business_comms._where``, the one definition) EXCEPT the participant rule, and fails
    that one: a meeting withheld from this reader only because it is not their meeting or
    their department's. A meeting withheld for any other reason (an excluded person's, an
    undecided set, an unset setting: fail closed) is never pointed to."""
    from operating.pg import business_comms, business_views as bv
    where, join = business_comms._where(bv.VIEWS[SOURCE_VIEW], src, dst, ai=True, a=t)
    rule = where[-1]
    if join or "participants &&" not in rule:
        raise ValueError("the transcripts door has no participant rule last: no pointer")
    return " AND ".join(where[:-1]) + f" AND NOT {rule}"


def elsewhere_sql(dst: str, src: str = "biz") -> str:
    """How many meetings the reader may not open hold items matching ``%(q)s`` (a
    websearch query): only meetings withheld from them for not being theirs
    (``_not_theirs``), never an hr/pii-marked one; 0 for a full reader. Run as the store's
    own role with the reader's settings."""
    return (
        f"SELECT count(DISTINCT m.meeting_id) FROM {TABLE} m JOIN {src}.{SOURCE_VIEW} t ON "
        f"t.handle = m.handle WHERE NOT {_FULL} AND NOT (m.markings && ARRAY['hr', 'pii']) "
        f"AND {WORDS} @@ websearch_to_tsquery('english', %(q)s) AND {_not_theirs(dst, src)}")


# Whether a pointer names who organized the meetings it counts (owner 2026-12-16: one
# switch, default off, people not named for now). Off: the count alone.
POINTER_NAMES_ENV = "PLX_MEETING_POINTER_NAMES"


def pointer_names_on(environ: Mapping[str, str] | None = None) -> bool:
    import os
    env = os.environ if environ is None else environ
    return str(env.get(POINTER_NAMES_ENV) or "").strip().lower() in ("1", "on", "true")


def elsewhere_organizers_sql(dst: str, src: str = "biz") -> str:
    """With the switch on only: the organizer ids of the meetings ``elsewhere_sql`` counts."""
    return elsewhere_sql(dst, src).replace("SELECT count(DISTINCT m.meeting_id)",
                                           "SELECT DISTINCT t.organizer", 1)


def drop_view(write: Any, schema: str | None = None) -> None:
    """Before the guarded transcripts view is dropped (a build's swap): this view reads it."""
    from operating.pg import sql_views
    write.execute(f"DROP VIEW IF EXISTS {sql_views.guarded_schema(schema)}.{VIEW}")


def create_view(write: Any, schema: str | None = None) -> bool:
    """The guarded view, granted to plx.sql's role only. Nothing when the table or the
    guarded transcripts view is missing (fail closed: plx.sql then reads no meeting note)."""
    from operating.pg import sql_views
    dst = sql_views.guarded_schema(schema)
    if write.execute("SELECT to_regclass(%s) IS NULL OR to_regclass(%s) IS NULL",
                     (TABLE, f"{dst}.{SOURCE_VIEW}")).fetchone()[0]:
        return False
    write.execute(view_ddl(dst))
    write.execute(f"REVOKE ALL ON {dst}.{VIEW} FROM PUBLIC")
    sql_views._grant(write, (sql_views.ROLE,), f"SELECT ON {dst}.{VIEW}")
    return True


def run(dsn: str, records: Sequence[Mapping[str, Any]], embedder: Any = None, *,
        remove_gone: bool = True) -> dict[str, Any]:
    """``publish`` and the guarded view made where missing, on ``dsn`` (the follow-up
    cycle's step). A standby (a Spark's copy): ``standby``; a table not migrated yet:
    ``not_migrated``; no follow-up given while the table holds rows (an empty or wrong
    store, never a reason to remove every meeting): ``empty_store`` with ``held`` (each
    said, nothing written or removed)."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as pg:
        if pg.execute("SELECT pg_is_in_recovery()").fetchone()[0]:
            return {"status": "standby"}
        if pg.execute("SELECT to_regclass(%s) IS NULL", (TABLE,)).fetchone()[0]:
            return {"status": "not_migrated"}
        if not records:
            held = pg.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0]
            if held:
                return {"status": "empty_store", "held": held}
        if embedder is None:
            from operating.search.models import default_embedder
            embedder = default_embedder()
        counts = publish(pg, records, embedder, remove_gone=remove_gone)
        from operating.pg import sql_views
        made = False
        if pg.execute("SELECT to_regclass(%s) IS NULL",
                      (f"{sql_views.guarded_schema()}.{VIEW}",)).fetchone()[0]:
            with pg.transaction():
                made = create_view(pg)
    return {"status": "ok", **counts, "view": made}


__all__ = ["FULL_READER_SQL", "embed_rows", "words_of", "POINTER_NAMES_ENV", "elsewhere_organizers_sql", "pointer_names_on", "COLUMNS", "KINDS", "TABLE", "VIEW", "create_view", "drop_view", "elsewhere_sql",
           "publish", "rows_of", "run", "view_ddl"]
