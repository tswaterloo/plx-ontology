"""``search.chunks`` / ``search.entities`` writes (Postgres 17 + pgvector).

Upserts go through a staged ``COPY`` and one ``INSERT ... ON CONFLICT``: a row whose
content (``content_sha``), keys, markings, links or citation changed is rewritten; its
embedding is kept only while ``content_sha`` is unchanged (re-embed only what changed).
A full pass deletes the rows of the kinds it covered that it did not produce, unless that
would remove more than ``SHRINK_GUARD`` of a kind (a broken read is not a deletion; the
operator passes ``allow_shrink``); rows of an audience unit the people exclusion now
withholds are always deleted.

Embeddings are written as ``halfvec`` text (``[x,y,...]``); a vector narrower than the
column is zero-padded (cosine unchanged; ``embed_model`` names the model, so search
compares like with like), a wider one is refused.
"""

from __future__ import annotations

from typing import Any, Iterable, Iterator, Sequence

import numpy as np

from operating.chunking import Chunk
from operating.chunking.projection import WINDOW_SCHEMES
from operating.chunking.entities import Entity

SHRINK_GUARD = 0.5
_CHUNK_COLUMNS = ("chunk_id", "source_handle", "object_id", "kind", "title", "author_role",
                  "occurred_at", "header", "body", "content_sha", "linked_ids", "audience_key",
                  "markings", "authority")
_ENTITY_COLUMNS = ("entity_id", "object_id", "type", "name", "alias", "normalized",
                   "audience_key", "markings")


# A chunk re-marked ``finance`` and ``pii`` in place (``python3 -m operating.chunking.remark``:
# a label the projection does not hold, a rule newer than the run) keeps both while its
# text is unchanged: a rewrite never unmarks a sensitive document (fail closed).
_STICKY_MARKINGS = (
    "CASE WHEN t.content_sha = EXCLUDED.content_sha AND t.markings @> '{finance,pii}' "
    "THEN ARRAY(SELECT DISTINCT m FROM unnest(EXCLUDED.markings || '{finance,pii}'::text[]) "
    "AS m ORDER BY m) ELSE EXCLUDED.markings END")


def _stored(keys: Sequence[str]) -> dict[str, str] | None:
    """written -> stored for ``keys`` with ``PLX_AUDIENCE_TOKENS`` on (names registered in the
    vault before any row carries them: ``audience.stored_many``); None while off (rows are
    written exactly as before)."""
    from operating.crypto import audience
    if not keys or not audience.state():
        return None
    distinct = sorted(set(keys))
    return dict(zip(distinct, audience.stored_many(distinct)))


class SchemaMissing(RuntimeError):
    pass


def connect(dsn: str) -> Any:
    import psycopg
    return psycopg.connect(dsn, autocommit=False)


def column_dim(conn: Any, table: str | None = None, column: str = "embedding") -> int | None:
    from operating.pg import chunk_vectors
    return chunk_vectors.column_dim(conn, table, column)


def require_schema(conn: Any) -> None:
    for table in ("chunks", "entities"):
        row = conn.execute("SELECT to_regclass(%s)", (f"search.{table}",)).fetchone()
        if row is None or row[0] is None:
            raise SchemaMissing(f"search.{table} absent: run python3 -m operating.pg migrate")


def vector_text(vector: np.ndarray, dim: int) -> str:
    if vector.shape[0] > dim:
        raise ValueError(f"embedding_wider_than_column:{vector.shape[0]}>{dim}")
    if vector.shape[0] < dim:
        vector = np.concatenate([vector, np.zeros(dim - vector.shape[0], dtype=vector.dtype)])
    return "[" + ",".join(f"{x:.6g}" for x in vector.tolist()) + "]"


class ChunkWriter:
    """One run's writes over one connection (``seen`` is a session temp table)."""

    def __init__(self, conn: Any, unit_of: Any = None) -> None:
        """``unit_of(audience_key)``: the ``search.audience_units`` row of a unit, written
        in the same transaction as, and before, the unit's first chunks or entities."""
        self.conn = conn
        self.unit_of = unit_of
        self.units_written: set[str] = set()
        self.units_recorded = 0
        self._has_units: bool | None = None
        self.inserted = 0
        self.updated = 0
        self.unchanged = 0
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS seen_chunks (chunk_id text PRIMARY KEY)")
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS seen_entities (entity_id text PRIMARY KEY)")
        # A new run on a reused connection starts with nothing seen.
        conn.execute("TRUNCATE seen_chunks, seen_entities")
        conn.commit()

    def _units(self, keys: Iterable[str]) -> None:
        """Upsert the units rows of ``keys`` not yet written this run (no commit: the
        caller's chunk or entity write commits them together)."""
        if self.unit_of is None:
            return
        if self._has_units is None:
            self._has_units = self.conn.execute(
                "SELECT to_regclass('search.audience_units')").fetchone()[0] is not None
        new = sorted(set(keys) - self.units_written)
        if not self._has_units or not new:
            return
        stored = _stored(new)   # PLX_AUDIENCE_TOKENS on: each unit's token (off: itself)
        for key in new:
            row = self.unit_of(key)
            if stored is not None:
                row = {**row, "audience_key": stored[key]}
            self.units_recorded += self.conn.execute(
                "INSERT INTO search.audience_units AS u (audience_key, sharing, label, people, "
                "updated_at) VALUES (%s, %s, %s, %s, now()) ON CONFLICT (audience_key) DO "
                "UPDATE SET sharing = EXCLUDED.sharing, label = EXCLUDED.label, people = "
                "EXCLUDED.people, updated_at = now() WHERE (u.sharing, u.label, u.people) IS "
                "DISTINCT FROM (EXCLUDED.sharing, EXCLUDED.label, EXCLUDED.people)",
                (row["audience_key"], row["sharing"], row["label"], row["people"])).rowcount
        self.units_written.update(new)

    def write(self, chunks: Sequence[Chunk]) -> None:
        if not chunks:
            return
        self._units(c.audience_key for c in chunks)
        stored = _stored([c.audience_key for c in chunks])
        cur = self.conn.cursor()
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS stage_chunks "
                    "(LIKE search.chunks INCLUDING DEFAULTS) ON COMMIT DELETE ROWS")
        # The stage holds the generated tsvector too: never copied into, defaults only.
        with cur.copy(f"COPY stage_chunks ({', '.join(_CHUNK_COLUMNS)}, updated_at) "
                      "FROM STDIN") as copy:
            for c in chunks:
                copy.write_row((c.chunk_id, c.source_handle, c.object_id, c.kind, c.title,
                                c.author_role, c.occurred_at, c.header, c.body, c.content_sha,
                                list(c.linked_ids),
                                c.audience_key if stored is None else stored[c.audience_key],
                                list(c.markings),
                                c.authority, "now"))
        cols = ", ".join(_CHUNK_COLUMNS)
        new = {col: f"EXCLUDED.{col}" for col in _CHUNK_COLUMNS}
        new["markings"] = _STICKY_MARKINGS
        changed = " OR ".join(f"t.{col} IS DISTINCT FROM {new[col]}"
                              for col in _CHUNK_COLUMNS if col != "chunk_id")
        # Narrow vector storage can coexist with legacy columns. Inspect the target
        # each batch: a reused writer or its temp table may predate a schema change.
        legacy = {name for (name,) in cur.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = 'search.chunks'::regclass "
            "AND NOT attisdropped AND attname IN ('embedding', 'embed_model')").fetchall()}
        # A rewritten text always leaves its old cluster, and loses any inline vector.
        resets = "".join(
            f", {col} = CASE WHEN t.content_sha = EXCLUDED.content_sha THEN t.{col} END"
            for col in ("embedding", "dup_group", "embed_model")
            if col == "dup_group" or col in legacy)
        rows = cur.execute(
            f"INSERT INTO search.chunks AS t ({cols}, updated_at) "
            f"SELECT DISTINCT ON (chunk_id) {cols}, now() FROM stage_chunks "
            f"ORDER BY chunk_id "
            f"ON CONFLICT (chunk_id) DO UPDATE SET "
            + ", ".join(f"{col} = {new[col]}" for col in _CHUNK_COLUMNS if col != "chunk_id")
            + resets + ", updated_at = now() WHERE " + changed + " RETURNING (xmax = 0)").fetchall()
        inserted = sum(1 for r in rows if r[0])
        self.inserted += inserted
        self.updated += len(rows) - inserted
        self.unchanged += len({c.chunk_id for c in chunks}) - len(rows)
        cur.execute("INSERT INTO seen_chunks SELECT DISTINCT chunk_id FROM stage_chunks "
                    "ON CONFLICT DO NOTHING")
        self.conn.commit()

    @property
    def _name_vector_reset(self) -> str:
        """A changed name or alias drops the entity's name vector (and its model, when the
        schema records one: ``name_embed_model``)."""
        if not hasattr(self, "_has_name_model"):
            self._has_name_model = self.conn.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = 'search' AND "
                "table_name = 'entities' AND column_name = 'name_embed_model'").fetchone() \
                is not None
        same = "t.name = EXCLUDED.name AND t.alias = EXCLUDED.alias"
        out = f", name_embedding = CASE WHEN {same} THEN t.name_embedding END"
        if self._has_name_model:
            out += f", name_embed_model = CASE WHEN {same} THEN t.name_embed_model END"
        return out

    def write_entities(self, entities: Sequence[Entity], *, new_only: bool = False) -> None:
        """Upsert ``entities``; ``new_only``: rows not stored yet are added, stored ones
        are left as they are (a row-delta layer sees only part of what names them)."""
        if not entities:
            return
        self._units(e.audience_key for e in entities)
        stored = _stored([e.audience_key for e in entities])
        cur = self.conn.cursor()
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS stage_entities "
                    "(LIKE search.entities INCLUDING DEFAULTS) ON COMMIT DELETE ROWS")
        with cur.copy(f"COPY stage_entities ({', '.join(_ENTITY_COLUMNS)}) FROM STDIN") as copy:
            for e in entities:
                copy.write_row((e.entity_id, e.object_id, e.type, e.name, list(e.alias),
                                e.normalized, e.audience_key if stored is None
                                else stored[e.audience_key], list(e.markings)))
        cols = ", ".join(_ENTITY_COLUMNS)
        changed = " OR ".join(f"t.{col} IS DISTINCT FROM EXCLUDED.{col}"
                              for col in _ENTITY_COLUMNS if col != "entity_id")
        conflict = "DO NOTHING" if new_only else (
            "DO UPDATE SET " + ", ".join(f"{col} = EXCLUDED.{col}" for col in _ENTITY_COLUMNS
                                         if col != "entity_id")
            + self._name_vector_reset + " WHERE " + changed)
        cur.execute(
            f"INSERT INTO search.entities AS t ({cols}) SELECT DISTINCT ON (entity_id) {cols} "
            f"FROM stage_entities ORDER BY entity_id ON CONFLICT (entity_id) {conflict}")
        cur.execute("INSERT INTO seen_entities SELECT entity_id FROM stage_entities "
                    "ON CONFLICT DO NOTHING")
        self.conn.commit()

    def mark_seen(self, chunk_ids: Sequence[str]) -> None:
        """Record rows other connections wrote this run (parallel chunking shards), so a
        full pass's ``delete_stale`` keeps them."""
        cur = self.conn.cursor()
        with cur.copy("COPY seen_chunks (chunk_id) FROM STDIN") as copy:
            for chunk_id in dict.fromkeys(chunk_ids):
                copy.write_row((chunk_id,))
        self.conn.commit()

    def delete_units(self, audience_keys: Iterable[str]) -> int:
        """Delete every chunk and entity of audience units the exclusion withholds now."""
        keys = sorted(set(audience_keys))
        stored = _stored(keys)
        if stored is not None:
            keys = sorted(stored[k] for k in keys)
        if not keys:
            return 0
        n = self.conn.execute("DELETE FROM search.chunks WHERE audience_key = ANY(%s)",
                              (keys,)).rowcount
        n += self.conn.execute("DELETE FROM search.entities WHERE audience_key = ANY(%s)",
                               (keys,)).rowcount
        self.conn.commit()
        return n

    def delete_stale(self, kinds: Sequence[str], *, allow_shrink: bool = False,
                     keep_before: str | None = None, written_before: Any = None
                     ) -> dict[str, Any]:
        """Delete rows of ``kinds`` this full pass did not produce (module docstring).
        ``keep_before`` (ISO date, a windowed pass): mail rows dated before it, or
        undated, were not read and are kept. ``written_before`` (the pass's start): a row
        another run wrote while the pass ran (a delta layer's) is newer than the pass and
        kept."""
        out: dict[str, Any] = {}
        kept = ("" if not keep_before else
                " AND NOT (c.source_handle LIKE ANY(%(windowed)s) AND (c.occurred_at IS NULL "
                "OR c.occurred_at < %(before)s::date))")
        if written_before is not None:
            kept += " AND c.updated_at < %(written_before)s"
        params = {"windowed": [f"{s}%" for s in WINDOW_SCHEMES], "before": keep_before,
                  "written_before": written_before}
        for kind in kinds:
            total, stale = self.conn.execute(
                "SELECT count(*), count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM seen_chunks "
                f"s WHERE s.chunk_id = c.chunk_id)) FROM search.chunks c WHERE kind = %(kind)s"
                f"{kept}", dict(params, kind=kind)).fetchone()
            if total and stale / total > SHRINK_GUARD and not allow_shrink:
                out[kind] = {"refused": "shrink_guard", "stale": stale, "total": total}
                continue
            deleted = self.conn.execute(
                "DELETE FROM search.chunks c WHERE kind = %(kind)s AND NOT EXISTS "
                f"(SELECT 1 FROM seen_chunks s WHERE s.chunk_id = c.chunk_id){kept}",
                dict(params, kind=kind)).rowcount
            out[kind] = {"deleted": deleted}
        self.conn.commit()
        return out

    def delete_stale_entities(self, types: Sequence[str], *, allow_shrink: bool = False
                              ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for etype in types:
            total, stale = self.conn.execute(
                "SELECT count(*), count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM "
                "seen_entities s WHERE s.entity_id = e.entity_id)) FROM search.entities e "
                "WHERE type = %s", (etype,)).fetchone()
            if total and stale / total > SHRINK_GUARD and not allow_shrink:
                out[etype] = {"refused": "shrink_guard", "stale": stale, "total": total}
                continue
            out[etype] = {"deleted": self.conn.execute(
                "DELETE FROM search.entities e WHERE type = %s AND NOT EXISTS (SELECT 1 FROM "
                "seen_entities s WHERE s.entity_id = e.entity_id)", (etype,)).rowcount}
        self.conn.commit()
        return out


def drop_overtaken(conn: Any, written_before: Any) -> int:
    """At the end of a generation pass (its ``seen_chunks`` on ``conn``): delete the rows
    the pass wrote for an object of which another run (a delta layer, newer than the
    generation) wrote a different version while the pass ran. One version per object,
    the newest; a pass never leaves its older version beside a layer's."""
    n = conn.execute(
        "DELETE FROM search.chunks g USING seen_chunks s WHERE g.chunk_id = s.chunk_id "
        "AND g.updated_at >= %(t)s AND g.object_id IS NOT NULL AND EXISTS (SELECT 1 FROM "
        "search.chunks l WHERE l.object_id = g.object_id AND l.kind = g.kind AND "
        "l.updated_at >= %(t)s AND split_part(l.source_handle, '#', 1) <> "
        "split_part(g.source_handle, '#', 1) AND NOT EXISTS (SELECT 1 FROM seen_chunks s2 "
        "WHERE s2.chunk_id = l.chunk_id))", {"t": written_before}).rowcount
    conn.commit()
    return n


def delete_other_versions(conn: Any, current: dict[str, str]) -> int:
    """Rows of each object in ``current`` (object id -> its current version handle) that
    cite another version of it: a layer that finds an object already indexed at its
    current version still leaves no older one beside it. Case originals are their own."""
    if not current:
        return 0
    ids = sorted(current)
    n = conn.execute(
        "DELETE FROM search.chunks c USING unnest(%s::text[], %s::text[]) AS v(oid, handle) "
        "WHERE c.object_id = v.oid AND split_part(c.source_handle, '#', 1) <> v.handle "
        "AND c.source_handle NOT LIKE 'original://%%'",
        (ids, [current[i] for i in ids])).rowcount
    conn.commit()
    return n


def delete_replaced(conn: Any, produced: Iterable[tuple[str, str]], keep: Iterable[str]
                    ) -> int:
    """Rows of each (object, kind) a row-delta layer chunked again that it did not produce:
    the chunks of that object's earlier version. An object the layer holds no text for
    keeps its rows (the next generation pass decides)."""
    pairs = sorted(set(produced))
    if not pairs:
        return 0
    n = conn.execute(
        "DELETE FROM search.chunks c USING unnest(%s::text[], %s::text[]) AS p(oid, kind) "
        "WHERE c.object_id = p.oid AND c.kind = p.kind AND NOT (c.chunk_id = ANY(%s))",
        ([o for o, _ in pairs], [k for _, k in pairs], sorted(set(keep)))).rowcount
    conn.commit()
    return n


def purge_excluded(conn: Any, exclusion: Any) -> dict[str, int]:
    """Delete, on every run, every chunk and entity of a unit the people exclusion no longer
    clears: its key (a mailbox, chat or OneDrive of an excluded or undecidable person) or a
    person its ``search.audience_units`` row names. Runs before anything is written."""
    keys = {r[0] for r in conn.execute(
        "SELECT DISTINCT audience_key FROM search.chunks UNION "
        "SELECT DISTINCT audience_key FROM search.entities")}
    bad = {k for k in keys if not exclusion.unit_clear(k)}
    if conn.execute("SELECT to_regclass('search.audience_units')").fetchone()[0] is not None:
        for key, people in conn.execute("SELECT audience_key, people FROM search.audience_units"):
            if any(not exclusion.participant_clear(p) for p in people or ()):
                bad.add(key)
    if not bad:
        return {"units": 0, "rows": 0}
    keys_list = sorted(bad)
    rows = conn.execute("DELETE FROM search.chunks WHERE audience_key = ANY(%s)",
                        (keys_list,)).rowcount
    rows += conn.execute("DELETE FROM search.entities WHERE audience_key = ANY(%s)",
                         (keys_list,)).rowcount
    conn.commit()
    return {"units": len(bad), "rows": rows}


def purge_objects(conn: Any, object_ids: Iterable[str]) -> int:
    """Delete every chunk of these objects (an uncleared sender's messages and their
    attachments, ``projection.withheld_messages``), in any unit."""
    ids = sorted(set(object_ids))
    if not ids:
        return 0
    cur = conn.cursor()
    cur.execute("CREATE TEMP TABLE IF NOT EXISTS purge_ids (object_id text PRIMARY KEY) "
                "ON COMMIT DELETE ROWS")
    with cur.copy("COPY purge_ids (object_id) FROM STDIN") as copy:
        for oid in ids:
            copy.write_row((oid,))
    n = cur.execute("DELETE FROM search.chunks c USING purge_ids p WHERE c.object_id = "
                    "p.object_id").rowcount
    conn.commit()
    return n


def reuse_embeddings(conn: Any, model: str) -> int:
    """Rows whose content another row already embedded with ``model`` take that vector
    (in 'narrow' mode a vector is per kind and hash already: nothing to copy)."""
    from operating.pg import chunk_vectors
    if chunk_vectors.writing_narrow(conn):
        conn.commit()
        return 0
    n = conn.execute(
        "UPDATE search.chunks c SET embedding = d.embedding, embed_model = d.embed_model "
        "FROM (SELECT DISTINCT ON (content_sha) content_sha, embedding, embed_model FROM "
        "search.chunks WHERE embed_model = %s AND embedding IS NOT NULL AND content_sha IN "
        "(SELECT content_sha FROM search.chunks WHERE embedding IS NULL OR embed_model IS "
        "DISTINCT FROM %s)) d "
        "WHERE c.content_sha = d.content_sha AND (c.embedding IS NULL OR "
        "c.embed_model IS DISTINCT FROM %s)", (model, model, model)).rowcount
    conn.commit()
    return n


# Chunks found by their words alone, never embedded: record codes and references.
WORDS_ONLY_KINDS = ("record_words",)
# Embedding priority (review 2026-10-29 + meeting inclusion): curated documents & meetings
# first, mail last (newest first within each kind).
PRIORITY = ("map_stage", "original", "sharepoint", "sheet_row", "meeting", "teams",
            "mc_task", "record_text", "list_item", "portal_text", "bc_text",
            "attachment", "mail")


def pending(conn: Any, model: str, kinds: Sequence[str] | None = None,
            limit: int | None = None, order: str = "recent", recent_days: int = 90,
            recent_only: bool = False) -> list[str]:
    """Content hashes still to embed with ``model``. ``recent``: round-robin interleaved
    across every pending kind (in ``PRIORITY`` tie-break order, newest & highest-authority
    first within each kind) so live ``mail`` influx cannot starve ``sharepoint``,
    ``sheet_row``, ``meeting``, ``list_item``, or ``mc_task``. ``priority``: strictly by
    ``PRIORITY`` kind (a hash shared by kinds takes its best), newest first within a kind.
    ``backfill``: every text dated in the last ``recent_days`` and every undated record
    text first (interleaved fairly across kinds, newest first within each kind), then the
    older rest (also interleaved across kinds); ``recent_only``: the first part alone."""
    from operating.pg import chunk_vectors
    where = chunk_vectors.pending_predicate(conn) + " AND kind <> ALL(%s::text[])"
    where_params: list[Any] = [model, list(WORDS_ONLY_KINDS)]
    if kinds:
        where += " AND kind = ANY(%s)"
        where_params.append(list(kinds))
    old = ("bool_and(occurred_at IS NOT NULL AND occurred_at < now() - "
           "make_interval(days => %s))")
    having = ""
    having_params: list[Any] = []
    if recent_only:
        having = f" HAVING NOT {old}"
        having_params.append(int(recent_days))
    prio_list = list(PRIORITY)
    if order == "priority":
        params = [*where_params, *having_params, prio_list]
        ranking = ("min(coalesce(array_position(%s::text[], kind), 99)), "
                   "max(occurred_at) DESC NULLS LAST, content_sha")
        sql = (f"SELECT content_sha FROM search.chunks WHERE {where} "
               f"GROUP BY content_sha{having} ORDER BY {ranking}")
    elif order == "recent":
        params = [prio_list, prio_list, *where_params, *having_params]
        sql = (
            "WITH grouped AS ("
            "SELECT content_sha, "
            "min(lpad(coalesce(array_position(%s::text[], kind), 99)::text, 2, '0') "
            "|| ':' || kind) AS top_kind_key, "
            "min(coalesce(array_position(%s::text[], kind), 99)) AS kind_rank, "
            "max(occurred_at) AS newest_at, "
            "max(authority) AS max_auth "
            f"FROM search.chunks WHERE {where} GROUP BY content_sha{having}), "
            "ranked AS ("
            "SELECT content_sha, kind_rank, newest_at, max_auth, "
            "row_number() OVER (PARTITION BY top_kind_key "
            "ORDER BY newest_at DESC NULLS LAST, max_auth DESC, content_sha) AS kind_slot "
            "FROM grouped) "
            "SELECT content_sha FROM ranked "
            "ORDER BY kind_slot, kind_rank, newest_at DESC NULLS LAST, max_auth DESC, content_sha"
        )
    elif order == "backfill":
        params = [prio_list, prio_list, int(recent_days), *where_params, *having_params]
        sql = (
            "WITH grouped AS ("
            "SELECT content_sha, "
            "min(lpad(coalesce(array_position(%s::text[], kind), 99)::text, 2, '0') "
            "|| ':' || kind) AS top_kind_key, "
            "min(coalesce(array_position(%s::text[], kind), 99)) AS kind_rank, "
            "max(occurred_at) AS newest_at, "
            "max(authority) AS max_auth, "
            f"{old} AS is_old "
            f"FROM search.chunks WHERE {where} GROUP BY content_sha{having}), "
            "ranked AS ("
            "SELECT content_sha, kind_rank, newest_at, max_auth, is_old, "
            "row_number() OVER (PARTITION BY is_old, top_kind_key "
            "ORDER BY newest_at DESC NULLS LAST, max_auth DESC, content_sha) AS kind_slot "
            "FROM grouped) "
            "SELECT content_sha FROM ranked "
            "ORDER BY is_old, kind_slot, kind_rank, newest_at DESC NULLS LAST, "
            "max_auth DESC, content_sha"
        )
    else:
        raise ValueError(f"embed_order_unknown:{order}")
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    return [r[0] for r in conn.execute(sql, params).fetchall()]


def texts_for(conn: Any, shas: Sequence[str]) -> list[tuple[str, str]]:
    """(content_sha, header + body) of each hash (one row per hash: equal hashes are
    equal texts)."""
    rows = conn.execute(
        "SELECT DISTINCT ON (content_sha) content_sha, header, body FROM search.chunks "
        "WHERE content_sha = ANY(%s) ORDER BY content_sha", (list(shas),)).fetchall()
    return [(sha, header + "\n\n" + body) for sha, header, body in rows]


def store_embeddings(conn: Any, model: str, dim: int, shas: Sequence[str],
                     vectors: np.ndarray, row_cap: int | None = None, *,
                     wal: list[int] | None = None) -> int:
    """Store each hash's vector for every chunk holding it: appended to the narrow table
    in 'narrow' mode (``operating.pg.chunk_vectors``: no UPDATE of the wide row), else
    into ``search.chunks.embedding``. The chunk rows written. In the wide-table mode only
    rows still missing this model are updated; ``row_cap`` bounds that UPDATE's rows (a
    hash left partly unwritten stays pending and continues on the next pass). ``wal``:
    the WAL bytes this write itself made are appended to it (``chunk_vectors.
    explain_wal``: never another writer's), for the follower's write budget."""
    from operating.pg import chunk_vectors
    texts = [vector_text(v, dim) for v in vectors]
    if chunk_vectors.writing_narrow(conn):
        return chunk_vectors.store(conn, model, dim, shas, texts, wal=wal)
    params = {"model": model, "shas": list(shas), "texts": texts, "cap": row_cap}
    if row_cap is None:
        sql = (f"UPDATE search.chunks c SET embedding = u.vec::halfvec({dim}), "
               "embed_model = %(model)s FROM unnest(%(shas)s::text[], %(texts)s::text[]) "
               "AS u(sha, vec) WHERE c.content_sha = u.sha AND (c.embedding IS NULL OR "
               "c.embed_model IS DISTINCT FROM %(model)s)")
    else:
        sql = ("WITH u AS (SELECT sha, vec, ord FROM unnest(%(shas)s::text[], "
               "%(texts)s::text[]) WITH ORDINALITY AS x(sha, vec, ord)), targets AS ("
               "SELECT c.chunk_id, u.sha, u.vec FROM u JOIN search.chunks c ON "
               "c.content_sha = u.sha WHERE (c.embedding IS NULL OR c.embed_model IS "
               "DISTINCT FROM %(model)s) ORDER BY u.ord, c.chunk_id LIMIT %(cap)s) "
               f"UPDATE search.chunks c SET embedding = u.vec::halfvec({dim}), "
               "embed_model = %(model)s FROM targets u WHERE c.chunk_id = u.chunk_id")
    if wal is None:
        n = conn.execute(sql, params).rowcount
    else:
        # RETURNING: a plan's ModifyTable node counts the rows it returns, none without it
        n, written = chunk_vectors.explain_wal(conn, sql + " RETURNING 1", params)
        wal.append(written)
    conn.commit()
    return n


def bodies(conn: Any, kinds: Sequence[str] | None = None) -> Iterator[tuple[str, str]]:
    """(chunk_id, body) of every chunk (server-side cursor)."""
    with conn.cursor(name="dedup_bodies") as cur:
        if kinds:
            cur.execute("SELECT chunk_id, body FROM search.chunks WHERE kind = ANY(%s)",
                        (list(kinds),))
        else:
            cur.execute("SELECT chunk_id, body FROM search.chunks")
        for row in cur:
            yield row[0], row[1]


def groups_table(conn: Any) -> bool:
    """Whether the clusters live in ``search.chunk_groups`` (migration 0037)."""
    return conn.execute("SELECT to_regclass('search.chunk_groups')").fetchone()[0] is not None


def bodies_by_id(conn: Any, chunk_ids: Sequence[str], batch: int = 5000) -> dict[str, str]:
    """chunk_id -> body for ``chunk_ids`` (the near-duplicate candidates' check)."""
    out: dict[str, str] = {}
    ids = list(chunk_ids)
    for i in range(0, len(ids), batch):
        out.update(conn.execute("SELECT chunk_id, body FROM search.chunks WHERE "
                                "chunk_id = ANY(%s)", (ids[i:i + batch],)).fetchall())
    return out


def write_groups(conn: Any, groups: dict[str, str], kinds: Sequence[str] | None = None) -> int:
    """Set ``dup_group`` from ``groups`` (chunk_id -> group); every other chunk of the
    covered kinds gets none."""
    cur = conn.cursor()
    cur.execute("CREATE TEMP TABLE IF NOT EXISTS stage_groups (chunk_id text PRIMARY KEY, "
                "dup_group text) ON COMMIT DELETE ROWS")
    with cur.copy("COPY stage_groups (chunk_id, dup_group) FROM STDIN") as copy:
        for chunk_id, group in groups.items():
            copy.write_row((chunk_id, group))
    scope = "AND c.kind = ANY(%s)" if kinds else ""
    params = [list(kinds)] if kinds else []
    n = cur.execute(
        "UPDATE search.chunks c SET dup_group = g.dup_group FROM stage_groups g WHERE "
        "g.chunk_id = c.chunk_id AND c.dup_group IS DISTINCT FROM g.dup_group").rowcount
    n += cur.execute(
        f"UPDATE search.chunks c SET dup_group = NULL WHERE c.dup_group IS NOT NULL {scope} "
        "AND NOT EXISTS (SELECT 1 FROM stage_groups g WHERE g.chunk_id = c.chunk_id)",
        params).rowcount
    conn.commit()
    return n


__all__ = ["ChunkWriter", "SchemaMissing", "bodies", "bodies_by_id", "column_dim", "connect",
           "groups_table",
           "pending",
           "purge_excluded", "purge_objects",
           "require_schema", "reuse_embeddings", "store_embeddings", "texts_for",
           "vector_text", "write_groups"]


def pending_names(conn: Any, model: str, limit: int) -> list[tuple[str, str]]:
    """(entity_id, name) of entities whose name has no vector of ``model`` yet."""
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT entity_id, name FROM search.entities WHERE name IS NOT NULL AND name <> '' "
        "AND (name_embedding IS NULL OR name_embed_model IS DISTINCT FROM %s) "
        "ORDER BY entity_id LIMIT %s", (model, limit)).fetchall()]


def store_name_embeddings(conn: Any, model: str, dim: int, ids: Sequence[str],
                          vectors: np.ndarray) -> int:
    texts = [vector_text(v, dim) for v in vectors]
    n = conn.execute(
        f"UPDATE search.entities e SET name_embedding = u.vec::halfvec({dim}), "
        "name_embed_model = %s FROM unnest(%s::text[], %s::text[]) AS u(id, vec) "
        "WHERE e.entity_id = u.id", (model, list(ids), texts)).rowcount
    conn.commit()
    return n
