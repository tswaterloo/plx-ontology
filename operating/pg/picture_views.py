"""The company picture as rows a reader sees through their own door (owner Option C, 12-17;
built by ``operating.company_picture``).

Three guarded views in plx.sql's schema (``<biz>_sql``), granted to plx.sql's role only;
the ``picture`` tables themselves are read by no reader role (migration 0155):

* ``picture_claims``: one row per claim (a message's reading, a meeting item, a change of a
  record) the reader may read: the reader's OWN guarded view of the claim's source shows its
  row now (``picture_sees``: the mail copies, the Teams messages, the meeting transcripts or
  the records view, each with its whole rule: unit, people exclusion, hidden ids, Teams
  window, Freightcom, the transcript item rule, the record's access classes). The claim's
  words are its source's own stored reading (``assist.readings.summary``, opened as the
  readings are; a meeting item's text) or, for a record change, the record's open fields. A
  restricted claim (an hr- or pii-marked meeting item: linked by id only, never text) shows
  to a full reader only, and never its words.
* ``picture_topics``: a topic shows when the reader may read at least one of its claims;
  ``people`` / ``records`` are those of the claims they may read. Its ``title`` and ``state``
  (the model's words) show only to a reader who may read EVERY claim they were written from
  (``basis``; the notebook rule, ``operator_api/notebook.py``); anyone else reads them NULL,
  named in ``withheld``, and composes the picture from the claims they may read.
* ``picture_links``: topic to topic, person, record: a link shows only to a reader who may
  read every claim it cites and one claim of each topic it joins; its words (``relation``,
  ``reason``: written from everything the placement call saw) to a full reader only.

``picture_sees`` is a plpgsql function in the guarded schema (as ``sql_narrow.mentions``):
the views name no communications or records view themselves, so a business build's swap of
those views is never blocked by them, and a source view missing at read time is an error to
the reader (fail closed), never an empty pass. It runs as the invoker (plx.sql's reader), so
it reads only through the views that reader's grants and settings reach. A source the
function does not know reads false.

Evidence: isolated-fixture (``operating/tests/test_company_picture.py``: the mail parity
fixture's real door, readers of one, two and every mailbox)."""
from __future__ import annotations

from typing import Any

SCHEMA = "picture"
CLAIMS, TOPICS, LINKS = "picture.claims", "picture.topics", "picture.links"
VIEWS = ("picture_claims", "picture_topics", "picture_links")
FUNCTION = "picture_sees"
SIGNATURE = f"{FUNCTION}(text, text[])"
READINGS = "assist.readings"
MEETING_ITEMS = "assist.meeting_items"
# the sources a claim can come from (the door each is read through): plumbing, the CHECK of
# migration 0155 holds the same list
SOURCES = ("emails", "teams_messages", "meeting", "record")


def function_ddl(g: str) -> str:
    """``<g>.picture_sees(source, handles)``: the reader's own guarded view of ``source``
    shows one of ``handles`` now. Each source's door view, as the findings view and the
    meeting notes read them (``comms_findings.view_ddl``, ``meeting_notes.view_ddl``)."""
    from operating.pg.comms_identity import door_rel
    return f"""
CREATE OR REPLACE FUNCTION {g}.{FUNCTION}(src text, handles text[])
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY INVOKER
SET search_path = pg_catalog, pg_temp AS $sees$
BEGIN
  IF handles IS NULL OR cardinality(handles) = 0 THEN
    RETURN false;
  ELSIF src = 'emails' THEN
    RETURN EXISTS (SELECT 1 FROM {door_rel(g, 'emails')} e WHERE e.handle = ANY(handles));
  ELSIF src = 'teams_messages' THEN
    RETURN EXISTS (SELECT 1 FROM {g}.teams_messages t WHERE t.handle = handles[1]);
  ELSIF src = 'meeting' THEN
    RETURN EXISTS (SELECT 1 FROM {g}.meeting_transcripts t WHERE t.handle = handles[1]);
  ELSIF src = 'record' THEN
    RETURN EXISTS (SELECT 1 FROM {g}.records r WHERE r.record_id = handles[1]);
  END IF;
  RETURN false;
END
$sees$"""


def _full() -> str:
    """The reader is a full reader (the transcript door's own setting: the one definition,
    ``meeting_notes.FULL_READER_SQL``)."""
    from operating.pg.meeting_notes import FULL_READER_SQL
    return FULL_READER_SQL


def visible_sql(g: str, c: str) -> str:
    """SQL: the reader may read claim row ``c`` (its source's door; restricted: full only)."""
    return f"((NOT {c}.restricted OR {_full()}) AND {g}.{FUNCTION}({c}.source, {c}.handles))"


def all_seen_sql(g: str, ids: str) -> str:
    """SQL: the reader may read every claim of the text[] ``ids`` (an id no longer held is
    not read: then false)."""
    return (f"((SELECT count(*) FROM {CLAIMS} b WHERE b.claim_id = ANY({ids}) AND "
            f"{visible_sql(g, 'b')}) = cardinality({ids}))")


def claim_text_sql() -> str:
    """SQL over ``c`` (claim), ``r`` (its reading), ``m`` (its meeting item): the claim's
    words, a reading's summary opened when the app switch reads sealed values
    (``app_seal.opened_sql``, bound to the reading's row key)."""
    from operating.crypto import app_seal
    summary = app_seal.opened_sql("r.summary", READINGS, "summary", "r")
    return (f"CASE WHEN c.restricted THEN NULL WHEN c.source IN ('emails', 'teams_messages') "
            f"THEN nullif({summary}, '') WHEN c.source = 'meeting' THEN m.text ELSE c.text END")


def claims_ddl(g: str) -> str:
    from operating.pg import business_views as bv
    return (
        f"CREATE OR REPLACE VIEW {g}.picture_claims WITH (security_barrier) AS SELECT "
        "c.claim_id, c.topic_id, CASE c.source WHEN 'emails' THEN 'email' WHEN "
        "'teams_messages' THEN 'teams' ELSE c.source END AS source, c.said_at, "
        f"(c.said_at AT TIME ZONE '{bv.BUSINESS_TZ}')::date AS said_date, "
        f"{claim_text_sql()} AS text, c.people, c.records, c.ended_by, c.ended_at, "
        "c.handles[1] AS handle, c.handles, c.restricted, c.markings, "
        "CASE WHEN c.restricted THEN ARRAY['text'] ELSE '{}'::text[] END AS withheld "
        f"FROM {CLAIMS} c LEFT JOIN {READINGS} r ON c.source IN ('emails', 'teams_messages') "
        "AND r.source = c.source AND r.message_key = c.source_key "
        f"LEFT JOIN {MEETING_ITEMS} m ON c.source = 'meeting' AND m.meeting_id = c.thread_key "
        "AND c.source_key = m.meeting_id || '#' || m.item_id "
        f"WHERE {visible_sql(g, 'c')}")


def topics_ddl(g: str) -> str:
    from operating.crypto import app_seal
    seen = all_seen_sql(g, "t.basis")
    title = app_seal.opened_sql("t.title", TOPICS, "title", "t")
    state = app_seal.opened_sql("t.state", TOPICS, "state", "t")
    # sealed under the full-reader label (``app_seal``): opened for a full reader only while
    # the switch reads sealed values; anyone else composes from the claims they read
    sealed = app_seal.reading()
    shown = f"({seen} AND {_full()})" if sealed else seen
    return (
        f"CREATE OR REPLACE VIEW {g}.picture_topics WITH (security_barrier) AS SELECT "
        "t.topic_id, t.opened_at, t.last_evidence_at, t.faded_at, t.state_at, "
        f"CASE WHEN w.shown THEN {title} END AS title, "
        f"CASE WHEN w.shown THEN {state} END AS state, v.claims_seen, v.live_seen, "
        "v.people, v.records, CASE WHEN w.shown THEN '{}'::text[] ELSE "
        "ARRAY['title', 'state'] END AS withheld "
        f"FROM {TOPICS} t CROSS JOIN LATERAL (SELECT count(*) AS claims_seen, "
        "count(*) FILTER (WHERE c.ended_at IS NULL) AS live_seen, "
        "coalesce(array_agg(DISTINCT p) FILTER (WHERE p IS NOT NULL), '{}') AS people, "
        "coalesce(array_agg(DISTINCT rec) FILTER (WHERE rec IS NOT NULL), '{}') AS records "
        f"FROM {CLAIMS} c LEFT JOIN LATERAL unnest(c.people) p ON true LEFT JOIN LATERAL "
        f"unnest(c.records) rec ON true WHERE c.topic_id = t.topic_id AND "
        f"{visible_sql(g, 'c')}) v CROSS JOIN LATERAL (SELECT cardinality(t.basis) > 0 AND "
        f"{shown} AS shown) w WHERE t.merged_into IS NULL AND v.claims_seen > 0")


def links_ddl(g: str) -> str:
    """A link shows to a reader who may read every claim it cites and one claim of each
    topic it joins; its words (written from everything its call saw) to a full reader only."""
    from operating.crypto import app_seal
    relation = app_seal.opened_sql("l.relation", LINKS, "relation", "l")
    reason = app_seal.opened_sql("l.reason", LINKS, "reason", "l")
    one = (f"EXISTS (SELECT 1 FROM {CLAIMS} c WHERE c.topic_id = {{t}} AND "
           f"{visible_sql(g, 'c')})")
    return (
        f"CREATE OR REPLACE VIEW {g}.picture_links WITH (security_barrier) AS SELECT "
        f"l.topic_id, l.target_kind, l.target, CASE WHEN {_full()} THEN {relation} END AS "
        f"relation, CASE WHEN {_full()} THEN {reason} END AS reason, l.claims, l.made_at, "
        f"CASE WHEN {_full()} THEN '{{}}'::text[] ELSE ARRAY['relation', 'reason'] END AS "
        f"withheld FROM {LINKS} l WHERE l.ended_at IS NULL AND cardinality(l.claims) > 0 AND "
        f"{all_seen_sql(g, 'l.claims')} AND {one.format(t='l.topic_id')} AND "
        f"(l.target_kind <> 'topic' OR {one.format(t='l.target')})")


def statements(g: str) -> list[str]:
    from operating.pg import sql_views
    return [function_ddl(g),
            f"REVOKE ALL ON FUNCTION {g}.{SIGNATURE} FROM PUBLIC",
            f"GRANT EXECUTE ON FUNCTION {g}.{SIGNATURE} TO {sql_views.ROLE}"]


def missing(pg: Any, schema: str | None = None) -> list[str]:
    """What the views need and the database lacks (the tables, the guarded schema, plx.sql's
    reader role): empty when they can be made."""
    from operating.pg import sql_views
    g = sql_views.guarded_schema(schema)
    out = []
    for rel in (CLAIMS, TOPICS, LINKS, READINGS, MEETING_ITEMS):
        if pg.execute("SELECT to_regclass(%s) IS NULL", (rel,)).fetchone()[0]:
            out.append(rel)
    if pg.execute("SELECT to_regnamespace(%s) IS NULL", (g,)).fetchone()[0]:
        out.append(g)
    for role in (sql_views.ROLE,):
        if not pg.execute("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)",
                          (role,)).fetchone()[0]:
            out.append(f"role {role}")
    return out


def install(pg: Any, schema: str | None = None) -> dict[str, Any]:
    """The function and the three views, granted to plx.sql's role only, in one transaction
    of their own (an unchanged view takes no lock: ``sql_views.put``). ``missing`` when
    something they need is not there: nothing is made (plx.sql then reads no picture: fail
    closed, said)."""
    from operating.pg import sql_views
    lack = missing(pg, schema)
    if lack:
        return {"status": "missing", "missing": lack}
    g = sql_views.guarded_schema(schema)
    made = []
    with pg.transaction():
        for stmt in statements(g):
            pg.execute(stmt)
        for name, ddl in (("picture_claims", claims_ddl(g)), ("picture_topics", topics_ddl(g)),
                          ("picture_links", links_ddl(g))):
            if sql_views.put(pg, f"{g}.{name}", ddl):
                made.append(name)
            pg.execute(f"REVOKE ALL ON {g}.{name} FROM PUBLIC")
            sql_views._grant(pg, (sql_views.ROLE,), f"SELECT ON {g}.{name}")
    return {"status": "ok", "made": made}


__all__ = ["CLAIMS", "FUNCTION", "LINKS", "SCHEMA", "SOURCES", "TOPICS", "VIEWS",
           "all_seen_sql", "claims_ddl", "function_ddl", "install", "links_ddl", "missing",
           "statements", "topics_ddl", "visible_sql"]
