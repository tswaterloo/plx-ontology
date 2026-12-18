"""The chunk vectors' narrow table (migration 0052, ``operating.pg.chunk_vectors``) on a
real Postgres + pgvector: each kind's partition is copied from search.chunks (no row lost
or doubled at 1/10/60 hashes), indexed and attached; 'narrow' is refused until every
embedded kind is built; in 'narrow' a stored vector is an appended row (search.chunks is
not updated), pending follows the narrow table, and the search (``dense.filtered_knn``,
``retrievers.dense``) returns what the chunks path returns, only rows the reader's scope
admits: a vector shared by chunks of two audiences never lends one reader the other's
chunk."""
from __future__ import annotations

import hashlib
import os
import random
import tempfile
import threading
import time
import unittest

import numpy as np

from operating.tests import pg_testdb

try:
    import psycopg
    from operating.embed import store as st
    from operating.pg import chunk_vectors as cv, dense, migrate, permissions as perm
    from operating.search import retrievers
except ImportError:  # pragma: no cover
    psycopg = None

DIM = 8
BUYER = "mail:11111111-1111-4111-8111-111111111111"
CEO = "mail:22222222-2222-4222-8222-222222222222"
TEAMS = "teams:channel:T1/C1"


def vec(values) -> str:
    return "[" + ",".join(f"{v:.4f}" for v in values) + "]"


def add(conn, chunk_id, key, kind, sha, embedding=None, body="x"):
    conn.execute(
        "INSERT INTO search.chunks (chunk_id, source_handle, kind, header, body, content_sha,"
        " audience_key, markings, authority, embedding, embed_model, updated_at) VALUES "
        "(%s, %s, %s, 'Header', %s, %s, %s, '{}', 2, %s, %s, now())",
        (chunk_id, f"original://{chunk_id}", kind, body, sha, key, embedding,
         "m" if embedding else None))


def sha(i) -> str:
    return hashlib.sha256(str(i).encode()).hexdigest()


@unittest.skipIf(psycopg is None, "no psycopg")
class NarrowVectors(unittest.TestCase):
    def setUp(self):
        self.db, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db)
        self.conn = psycopg.connect(self.dsn)
        self.addCleanup(self.conn.close)
        migrate.migrate(self.conn, values={"embed_model": "m", "embed_dim": DIM})
        cv.clear_cache()
        self.addCleanup(cv.clear_cache)
        self.quiet = lambda e: None
        slots = tempfile.TemporaryDirectory()
        self.addCleanup(slots.cleanup)
        self.slot_dir = slots.name
        kept = retrievers.WALK_SLOTS
        retrievers.WALK_SLOTS = retrievers.WalkSlots(slots.name)
        self.addCleanup(setattr, retrievers, "WALK_SLOTS", kept)

    def fill(self, n):
        """``n`` mail hashes (one shared by a buyer chunk and a CEO chunk), 5 Teams, one
        words-only record; every mail/Teams chunk embedded in search.chunks."""
        rnd = random.Random(n)
        self.vectors = {}
        for i in range(n):
            v = [1.0] + [rnd.gauss(0, 0.5) for _ in range(DIM - 1)]
            self.vectors[sha(i)] = v
            add(self.conn, f"m{i}", BUYER if i % 2 == 0 else CEO, "mail", sha(i), vec(v))
        add(self.conn, "m0-ceo", CEO, "mail", sha(0), vec(self.vectors[sha(0)]))
        for i in range(5):
            v = [1.0] + [rnd.gauss(0, 0.5) for _ in range(DIM - 1)]
            add(self.conn, f"t{i}", TEAMS, "teams", sha(f"t{i}"), vec(v))
        add(self.conn, "r1", TEAMS, "record_words", sha("r1"))
        self.conn.commit()

    def count(self, sql, *a):
        n = self.conn.execute(sql, a).fetchone()[0]
        self.conn.commit()
        return n

    def test_each_kind_is_copied_once_at_any_size_and_narrow_waits_for_every_kind(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.conn.execute("TRUNCATE search.chunks")
                for k, p in cv.attached(self.conn).items():
                    self.conn.execute(f"DROP TABLE search.{p}")
                self.conn.execute("TRUNCATE search.chunk_vectors")
                self.conn.execute("UPDATE search.vector_mode SET mode = 'chunks'")
                self.conn.commit()
                cv.clear_cache()
                self.fill(n)
                got = cv.build(self.dsn, ["mail"], log=self.quiet, min_free=0)
                self.assertEqual(got[0]["rows"], n)            # one row per hash
                self.assertEqual(cv.switch(self.dsn, "narrow"),
                                 {"refused": "kinds_not_built", "kinds": ["teams"]})
                cv.build(self.dsn, log=self.quiet, min_free=0)  # the rest; mail skipped
                self.assertEqual(sorted(cv.attached(self.conn)), ["mail", "teams"])
                self.conn.commit()
                self.assertEqual(cv.missing(self.conn), {})
                self.conn.commit()
                self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors"),
                                 n + 5)
                for k, part in cv.attached(self.conn).items():   # the HNSW was adopted
                    idx = self.count(
                        "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON "
                        "c.oid = i.inhrelid WHERE i.inhparent = "
                        "'search.chunk_vectors_hnsw'::regclass AND c.relname = %s",
                        f"{part}_hnsw")
                    self.assertEqual(idx, 1, k)
                    # one unique key per partition, the parent's (12-11: a plain unique
                    # index was not adopted, ATTACH built a second, ~1.4 GB on the box)
                    keys = [r[0] for r in self.conn.execute(
                        "SELECT c.relname FROM pg_index x JOIN pg_class c ON c.oid = "
                        "x.indexrelid WHERE x.indrelid = %s::regclass AND x.indisunique",
                        (f"search.{part}",)).fetchall()]
                    self.assertEqual(keys, [f"{part}_pkey"], k)
                    self.assertEqual(self.count(
                        "SELECT count(*) FROM pg_inherits WHERE inhparent = "
                        "'search.chunk_vectors_pkey'::regclass AND inhrelid = %s::regclass",
                        f"search.{part}_pkey"), 1, k)
                self.assertEqual(cv.switch(self.dsn, "narrow"), {"mode": "narrow"})

    def test_narrow_search_matches_the_chunks_path_and_keeps_to_the_scope(self):
        self.fill(60)
        buyer, ceo = perm.SearchScope((BUYER,), ()), perm.SearchScope((CEO,), ())
        q = [1.0] + [0.0] * (DIM - 1)
        before = [dense.filtered_knn(self.conn, s, q, 40)["hits"] for s in (buyer, ceo)]
        rscope = {"allowed": [BUYER], "held": [], "kinds": None}
        before_r = retrievers.dense(self.conn, rscope, [q], "m", 10)
        self.conn.commit()
        cv.build(self.dsn, log=self.quiet, min_free=0)
        cv.switch(self.dsn, "narrow")
        for s, was in zip((buyer, ceo), before):
            got = dense.filtered_knn(self.conn, s, q, 40)
            self.assertEqual([h[0] for h in got["hits"]], [h[0] for h in was])
        got = dense.filtered_knn(self.conn, buyer, q, 40)["hits"]
        ids = {h[0] for h in got}
        self.assertIn("m0", ids)
        self.assertNotIn("m0-ceo", ids)                      # same vector, CEO's chunk
        self.assertTrue(all(int(i[1:]) % 2 == 0 for i in ids))
        self.assertIn("m0-ceo", {h[0] for h in dense.filtered_knn(self.conn, ceo, q, 40)["hits"]})
        self.assertEqual(dense.filtered_knn(self.conn, perm.SearchScope((TEAMS,), ()), q, 10,
                                            kinds=["mail"])["hits"], [])
        after_r = retrievers.dense(self.conn, rscope, [q], "m", 10)
        self.conn.commit()
        self.assertEqual([c for c, _ in after_r], [c for c, _ in before_r])

    def test_active_width_and_coverage_survive_removal_of_inline_vectors(self):
        from operating.embed.follow import embedded_gate
        self.fill(4)
        self.assertEqual(st.column_dim(self.conn), DIM)
        self.assertEqual(retrievers.column_dim(self.conn), DIM)
        self.assertEqual(embedded_gate(self.conn)["by_kind"]["mail"]["embedded"], 5)
        self.conn.execute("UPDATE search.vector_mode SET mode = 'narrow'")
        cv.clear_cache()
        # Two chunks share a vector. A different model, kind or stale text must not count.
        for kind, digest, model in (("mail", sha(0), "m"), ("mail", sha(1), "previous"),
                                    ("file", sha(2), "m"), ("mail", sha("stale"), "m")):
            self.conn.execute("INSERT INTO search.chunk_vectors VALUES (%s, %s, %s, %s)",
                              (kind, digest, model, vec(self.vectors[sha(0)])))
        held = embedded_gate(self.conn)
        self.assertEqual(held["by_kind"]["mail"], {"chunks": 5, "embedded": 2, "share": 0.4})
        self.assertEqual(held["by_kind"]["teams"]["embedded"], 0)
        self.conn.execute("DROP TRIGGER reader_bits_sync ON search.chunks")
        self.conn.execute("ALTER TABLE search.chunks DROP COLUMN embedding, DROP COLUMN embed_model")
        self.assertEqual(embedded_gate(self.conn), held)
        self.assertIsNone(st.column_dim(self.conn, "chunks"))
        self.assertEqual(st.column_dim(self.conn, "entities", "name_embedding"), DIM)
        self.assertEqual(st.column_dim(self.conn), DIM)
        self.assertEqual(retrievers.column_dim(self.conn), DIM)
        scope = {"allowed": [BUYER], "held": [], "kinds": None}
        hits = retrievers.dense(self.conn, scope, [[1.0]], "m", 10)
        self.assertEqual([key for key, _ in hits], ["m0"])

    def test_migration_0132_drops_the_inline_copy_only_in_narrow_and_writes_go_on(self):
        from pathlib import Path
        from operating.chunking import Chunk
        sql = (Path(migrate.__file__).parent / "migrations" /
               "0132_chunks_embedding_dropped.sql").read_text()

        def columns():
            return {r[0] for r in self.conn.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid = 'search.chunks'::regclass "
                "AND NOT attisdropped AND attname IN ('embedding', 'embed_model')")}

        def triggers():
            return {r[0] for r in self.conn.execute(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = 'search.chunks'::regclass "
                "AND tgname LIKE 'reader_bits%%'")}

        self.fill(4)
        self.conn.execute(sql)           # still 'chunks': its readers use the columns
        self.conn.commit()
        self.assertEqual(columns(), {"embedding", "embed_model"})
        self.assertTrue(triggers())
        cv.build(self.dsn, log=self.quiet, min_free=0)
        cv.switch(self.dsn, "narrow")
        q = [1.0] + [0.0] * (DIM - 1)
        scope = {"allowed": [BUYER], "held": [], "kinds": None}
        before = retrievers.dense(self.conn, scope, [q], "m", 10)
        self.conn.commit()

        self.conn.execute(sql)
        self.conn.commit()
        self.assertEqual((columns(), triggers()), (set(), set()))
        self.conn.execute(sql)           # again: nothing left to drop, no error
        self.conn.commit()
        # the same search, and the real writer: a new text is pending, then stored narrow
        self.assertEqual(retrievers.dense(self.conn, scope, [q], "m", 10), before)
        self.conn.commit()
        st.ChunkWriter(self.conn).write([Chunk(
            chunk_id="w1", source_handle="original://w1", object_id=None, kind="mail",
            title=None, author_role=None, occurred_at=None, header="Header", body="fresh",
            linked_ids=(), audience_key=BUYER, markings=(), authority=2)])
        fresh = self.conn.execute(
            "SELECT content_sha FROM search.chunks WHERE chunk_id = 'w1'").fetchone()[0]
        self.conn.commit()
        self.assertEqual(st.pending(self.conn, "m"), [fresh])
        self.conn.commit()
        self.assertEqual(st.store_embeddings(self.conn, "m", DIM, [fresh],
                                             np.asarray([q], dtype=np.float32)), 1)
        self.assertEqual(st.pending(self.conn, "m"), [])
        self.conn.commit()
        self.assertEqual(retrievers.dense(self.conn, scope, [q], "m", 1)[0][0], "w1")

    def test_inline_commands_refuse_partial_and_absent_sources_before_side_effects(self):
        from operating.pg import reader_bits as rb
        self.fill(4)
        self.assertEqual(cv.mode(self.conn), "chunks")  # stale reader cache
        self.conn.execute("UPDATE search.vector_mode SET mode = 'narrow'")
        self.conn.execute("UPDATE search.reader_bits_state SET filled_at = now(), ready = false")
        self.conn.execute("DROP TRIGGER reader_bits_sync ON search.chunks")
        self.conn.commit()
        self.assertEqual(rb.switch(self.dsn, "on"), {"refused": "reader_bits_sync_unavailable"})
        expected = {"refused": "inline_chunk_vectors_unavailable"}
        for column in ("embed_model", "embedding"):
            with self.subTest(column=column):
                self.conn.execute(f"ALTER TABLE search.chunks DROP COLUMN {column}")
                self.conn.commit()
                for layout in ("chunks", "narrow"):
                    self.assertEqual(cv.switch(self.dsn, layout), expected)
                self.assertEqual(cv.read_mode(self.conn), "narrow")
                for call in (lambda: cv.build(self.dsn), lambda: cv.build(self.dsn, ["fresh"]),
                             lambda: cv.missing(self.conn), lambda: cv.catch_up(self.dsn)):
                    with self.assertRaisesRegex(cv.InlineVectorsUnavailable, expected["refused"]):
                        call()
                self.assertIsNone(self.count("SELECT to_regclass('search.chunk_vectors_k_fresh')"))
                self.assertEqual(rb.stage(self.dsn), expected)
                for source in ("chunks", "staging"):
                    self.assertEqual(rb.fill(self.dsn, source=source), expected)
                self.assertEqual(rb.prune(self.dsn), expected)
                self.assertEqual(rb.switch(self.dsn, "on"), expected)
                self.assertFalse(self.count("SELECT ready FROM search.reader_bits_state"))
                self.assertIsNone(self.count("SELECT to_regclass('search.reader_bits_staging')"))
                self.assertEqual(rb.switch(self.dsn, "off"), {"ready": False})

    def test_missing_mode_row_is_not_a_successful_switch(self):
        self.conn.execute("DELETE FROM search.vector_mode WHERE singleton")
        self.conn.commit()
        self.assertEqual(cv.switch(self.dsn, "chunks"), {"refused": "vector_mode_missing"})

    def test_narrow_maintenance_never_recreates_the_inline_indexes(self):
        from operating.pg import bulk, kind_indexes
        self.assertEqual(cv.mode(self.conn), "chunks")  # prime the normal reader cache
        self.conn.execute("UPDATE search.vector_mode SET mode = 'narrow'")
        self.conn.commit()
        before = self.count("SELECT 'search.chunk_vectors_hnsw'::regclass::oid")
        self.assertFalse(bulk.drop_vector_index(self.conn))
        self.assertIsNotNone(self.count("SELECT to_regclass('search.chunks_embedding_hnsw')"))
        # Simulate a retired copy in this disposable database, then attempt recovery.
        self.conn.execute("DROP INDEX search.chunks_embedding_hnsw")
        self.conn.commit()
        self.assertEqual(bulk.rebuild_vector_index(self.conn),
                         {"mode": "narrow", "partition_index_valid": True, "reindexed": False})
        self.assertIsNone(self.count("SELECT to_regclass('search.chunks_embedding_hnsw')"))
        self.assertTrue(bulk.vector_index_present(self.conn))
        self.assertEqual(before, self.count("SELECT 'search.chunk_vectors_hnsw'::regclass::oid"))
        with psycopg.connect(self.dsn, autocommit=True) as admin:
            with self.assertRaisesRegex(ValueError, "inactive_in_narrow_mode"):
                kind_indexes.build(admin)
        # the bit index alone (migration 0153; the state once the halfvec one is dropped
        # under PLX_SEARCH_BQ) is a vector index; none at all is refused
        self.conn.execute("DROP INDEX search.chunk_vectors_hnsw")
        self.assertIsNotNone(self.count("SELECT to_regclass('search.chunk_vectors_bq')"))
        self.assertTrue(bulk.vector_index_present(self.conn))
        self.conn.execute("DROP INDEX search.chunk_vectors_bq")
        self.assertFalse(bulk.vector_index_present(self.conn))
        self.conn.commit()
        self.assertEqual(bulk.rebuild_vector_index(self.conn)["refused"],
                         "partition_index_missing_or_invalid")

    def test_load_observes_current_mode_and_prevents_switch_until_unlock(self):
        from operating.pg import kind_indexes
        self.assertEqual(cv.mode(self.conn), "chunks")
        self.conn.execute("UPDATE search.vector_mode SET mode = 'narrow'")
        self.conn.commit()
        refused = {"refused": "vector_maintenance_running"}
        with cv.loading(self.conn):
            self.assertTrue(cv.narrow(self.conn))
            self.conn.commit()
            self.assertEqual(cv.switch(self.dsn, "chunks"), refused)
        for key in (migrate.LOCK_KEY, kind_indexes.BUILD_LOCK_KEY):
            self.conn.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
            self.assertEqual(cv.switch(self.dsn, "chunks"), refused)
            self.conn.commit()
        with self.assertRaises(psycopg.errors.DivisionByZero):
            with cv.loading(self.conn):
                self.conn.execute("SELECT 1/0")
        self.assertEqual(cv.switch(self.dsn, "chunks"), {"mode": "chunks"})

    def test_standalone_batches_lock_current_layout_and_release_on_commit(self):
        from unittest.mock import patch

        values = np.ones((1, DIM), dtype=np.float32)
        add(self.conn, "existing", BUYER, "mail", sha(1), vec(values[0]))
        add(self.conn, "copy", CEO, "mail", sha(1))
        add(self.conn, "new", BUYER, "mail", sha(2))
        self.assertEqual(cv.mode(self.conn), "chunks")
        self.conn.commit()
        # A different process changed the mode. This worker still has a warm
        # reader cache, just like a backfill or the remote writer threads.
        with psycopg.connect(self.dsn) as other:
            other.execute("UPDATE search.vector_mode SET mode = 'narrow'")
        self.assertEqual(cv.mode(self.conn), "chunks")
        read = cv.read_mode

        def racing_switch(conn):
            self.assertEqual(cv.switch(self.dsn, "chunks"), {"refused": "vector_maintenance_running"})
            return read(conn)

        with patch.object(cv, "read_mode", side_effect=racing_switch) as current:
            self.assertEqual(st.reuse_embeddings(self.conn, "m"), 0)
            self.assertEqual(st.store_embeddings(self.conn, "m", DIM, [sha(2)], values), 1)
            self.assertEqual(current.call_count, 2)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunks WHERE embedding IS NOT NULL"), 1)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors WHERE content_sha=%s",
                                    sha(2)), 1)
        self.assertEqual(cv.switch(self.dsn, "chunks"), {"mode": "chunks"})
        self.assertEqual(st.reuse_embeddings(self.conn, "m"), 1)
        with cv.loading(self.conn), patch.object(cv, "read_mode", side_effect=AssertionError):
            self.assertEqual(st.store_embeddings(self.conn, "m", DIM, [sha(2)], values), 1)
        self.assertEqual(cv.switch(self.dsn, "chunks"), {"mode": "chunks"})

    def test_unpinned_autocommit_cannot_release_the_layout_lock_before_a_write(self):
        with psycopg.connect(self.dsn, autocommit=True) as other:
            with self.assertRaisesRegex(ValueError, "vector_write_requires_transaction"):
                st.reuse_embeddings(other, "m")
            with cv.loading(other):
                self.assertEqual(st.reuse_embeddings(other, "m"), 0)

    def test_narrow_writes_append_and_never_update_a_chunk(self):
        self.fill(4)
        cv.build(self.dsn, log=self.quiet, min_free=0)
        cv.switch(self.dsn, "narrow")
        add(self.conn, "new1", BUYER, "mail", sha("new"))
        add(self.conn, "new2", CEO, "mail", sha("new"))
        add(self.conn, "new3", TEAMS, "brand_new_kind", sha("new"))
        self.conn.commit()
        self.assertEqual(st.pending(self.conn, "m"), [sha("new")])
        self.conn.commit()
        n = st.store_embeddings(self.conn, "m", DIM, [sha("new")],
                                np.asarray([[1.0] + [0.0] * (DIM - 1)], dtype=np.float32))
        self.assertEqual(n, 3)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunks WHERE chunk_id LIKE "
                                    "'new%%' AND embedding IS NOT NULL"), 0)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors WHERE "
                                    "content_sha = %s", sha("new")), 2)   # mail + new kind
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 1)
        self.assertEqual(st.pending(self.conn, "m"), [])
        self.conn.commit()
        q = [1.0] + [0.0] * (DIM - 1)
        hits = dense.filtered_knn(self.conn, perm.SearchScope((BUYER,), ()), q, 3)["hits"]
        self.assertEqual(hits[0][0], "new1")
        self.conn.commit()  # release the search reader before explicit maintenance
        # a later build of the new kind takes its rows out of the default partition
        cv.build(self.dsn, ["brand_new_kind"], log=self.quiet, min_free=0)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 0)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_k_brand_new_kind"),
                         1)

    def lend(self, refuse: str = ""):
        """A ``core._Borrowed`` stand-in: a fresh autocommit connection per walk; a statement
        holding ``refuse`` is cancelled as a statement limit would cancel it."""
        dsn, opened = self.dsn, []
        self.open_now, self.open_peak = 0, 0
        count = threading.Lock()
        test = self

        class Refusing:
            def __init__(self, conn):
                self.conn = conn

            def transaction(self):
                return self.conn.transaction()

            def execute(self, sql, *a):
                if refuse and refuse in sql:
                    raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
                return self.conn.execute(sql, *a)

        class Lent:
            def __enter__(self):
                self.conn = psycopg.connect(dsn, autocommit=True)
                opened.append(1)
                with count:
                    test.open_now += 1
                    test.open_peak = max(test.open_peak, test.open_now)
                return Refusing(self.conn)

            def __exit__(self, *exc):
                time.sleep(0.01)   # a held walk, so concurrent ones overlap
                with count:
                    test.open_now -= 1
                self.conn.close()
                return False
        return (lambda: Lent()), opened

    def test_partition_walks_at_once_return_the_one_statements_rows(self):
        """12-09: the merged statement walked every kind partition one after another and ran
        past its 8 s limit in every live search; the walks at once (``lend``) must return
        exactly its rows, for any reader, kinds filter and vector count, rows in the default
        partition included, at 1/10/60 hashes."""
        readers = {"all": [BUYER, CEO, TEAMS], "buyer": [BUYER], "ceo": [CEO],
                   "teams": [TEAMS], "none": []}
        rnd = random.Random(7)
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.conn.execute("TRUNCATE search.chunks")
                for k, p in cv.attached(self.conn).items():
                    self.conn.execute(f"DROP TABLE search.{p}")
                self.conn.execute("TRUNCATE search.chunk_vectors")
                self.conn.execute("UPDATE search.vector_mode SET mode = 'chunks'")
                self.conn.commit()
                cv.clear_cache()
                self.fill(n)
                cv.build(self.dsn, log=self.quiet, min_free=0)
                cv.switch(self.dsn, "narrow")
                # a kind with no partition yet: its vector is in the default partition
                add(self.conn, "late-kind", BUYER, "brand_new_kind", sha("late-kind"))
                self.conn.commit()
                st.store_embeddings(self.conn, "m", DIM, [sha("late-kind")],
                                    np.asarray([[1.0] * DIM], dtype=np.float32))
                self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 1)
                lend, opened = self.lend()
                for name, allowed in readers.items():
                    for kinds in (None, ["mail"], ["teams", "brand_new_kind"]):
                        for nvec in (1, 3):
                            vectors = [[1.0] + [rnd.gauss(0, 0.5) for _ in range(DIM - 1)]
                                       for _ in range(nvec)]
                            scope = {"allowed": allowed, "held": [], "kinds": kinds}
                            for limit in (1, 10, 80):
                                one = retrievers.dense(self.conn, scope, vectors, "m", limit)
                                self.conn.commit()
                                walks = retrievers.dense(self.conn, scope, vectors, "m",
                                                         limit, lend=lend)
                                self.conn.commit()
                                self.assertEqual(walks, one, (name, kinds, nvec, limit))
                                if name == "all" and kinds is None and limit == 80:
                                    self.assertEqual(len(one), min(80, n + 7))   # no row lost
                                    self.assertIn("late-kind", {c for c, _ in walks})
                                if name in ("buyer", "none"):
                                    self.assertFalse({c for c, _ in walks}
                                                     & {"m0-ceo", "t0", "t1"})
                self.assertGreater(len(opened), 0)   # the walks did run on lent connections

    def test_bit_index_walk_returns_the_halfvec_walks_rows_and_keeps_to_the_scope(self):
        """PLX_SEARCH_BQ on the narrow table (migration 0153, ``narrow_bq_candidates``): the
        bit index's Hamming order yields the candidates and the stored halfvec orders them,
        so where the candidates cover every visible row (these sizes) the list is the halfvec
        walk's own, one statement or partition walks, for every reader, at 1/10/60 hashes;
        and the walk is the bit index's."""
        from unittest import mock
        readers = {"all": [BUYER, CEO, TEAMS], "buyer": [BUYER], "teams": [TEAMS], "none": []}
        rnd = random.Random(11)
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.conn.execute("TRUNCATE search.chunks")
                for k, p in cv.attached(self.conn).items():
                    self.conn.execute(f"DROP TABLE search.{p}")
                self.conn.execute("TRUNCATE search.chunk_vectors")
                self.conn.execute("UPDATE search.vector_mode SET mode = 'chunks'")
                self.conn.commit()
                cv.clear_cache()
                self.fill(n)
                cv.build(self.dsn, log=self.quiet, min_free=0)
                cv.switch(self.dsn, "narrow")
                self.assertIsNotNone(self.count("SELECT to_regclass('search.chunk_vectors_bq')"))
                lend, _opened = self.lend()
                for name, allowed in readers.items():
                    for kinds in (None, ["mail"]):
                        vectors = [[1.0] + [rnd.gauss(0, 0.5) for _ in range(DIM - 1)]]
                        scope = {"allowed": allowed, "held": [], "kinds": kinds}
                        for limit in (1, 10, 80):
                            halfvec = retrievers.dense(self.conn, scope, vectors, "m", limit)
                            self.conn.commit()
                            sscope = perm.SearchScope(tuple(allowed), ())
                            knn_half = (dense.filtered_knn(self.conn, sscope, vectors[0], limit,
                                                           kinds=kinds) if allowed else None)
                            self.conn.commit()
                            with mock.patch.dict(os.environ, {"PLX_SEARCH_BQ": "1"}):
                                bits = retrievers.dense(self.conn, scope, vectors, "m", limit)
                                self.conn.commit()
                                walks = retrievers.dense(self.conn, scope, vectors, "m", limit,
                                                         lend=lend)
                                self.conn.commit()
                                knn = (dense.filtered_knn(self.conn, sscope, vectors[0], limit,
                                                          kinds=kinds) if allowed else None)
                                self.conn.commit()
                            key = (name, kinds, limit)
                            self.assertEqual([c for c, _ in bits], [c for c, _ in halfvec], key)
                            self.assertEqual(walks, bits, key)
                            if allowed:
                                self.assertEqual([h[0] for h in knn["hits"]],
                                                 [h[0] for h in knn_half["hits"]], key)
                            if name in ("buyer", "none", "teams"):
                                self.assertFalse({c for c, _ in bits} & {"m0-ceo"}, key)
        plan = "\n".join(r[0] for r in self.conn.execute(
            "EXPLAIN SELECT v.content_sha FROM search.chunk_vectors v ORDER BY "
            f"binary_quantize(v.embedding)::bit({DIM}) <~> "
            f"binary_quantize(%s::halfvec)::bit({DIM}) LIMIT 5",
            ("[" + ",".join(["1"] * DIM) + "]",)).fetchall())
        self.conn.commit()
        self.assertIn("bq", plan)

    def test_twenty_searches_at_once_share_the_host_wide_slots_and_all_finish(self):
        """20 people searching at once (owner bar 12-09): every Ask session is its own
        process, so the walks' connections are bounded by host-wide slots, not per process.
        With 3 slots, 20 concurrent dense lists over 3 partitions never hold more than 3
        walk connections, each waits rather than fails (said in the log), and each returns
        the one statement's rows."""
        self.fill(30)
        cv.build(self.dsn, log=self.quiet, min_free=0)
        cv.switch(self.dsn, "narrow")
        retrievers.WALK_SLOTS = retrievers.WalkSlots(self.slot_dir, count=3)
        said_after = retrievers.SLOT_WAIT_SAID_SECONDS
        retrievers.SLOT_WAIT_SAID_SECONDS = 0.0   # any wait is said
        self.addCleanup(setattr, retrievers, "SLOT_WAIT_SAID_SECONDS", said_after)
        lend, _ = self.lend()
        scope = {"allowed": [BUYER, CEO, TEAMS], "held": [], "kinds": None}
        rnd = random.Random(20)
        vectors = [[[1.0] + [rnd.gauss(0, 0.5) for _ in range(DIM - 1)]] for _ in range(20)]
        want = []
        for v in vectors:
            want.append(retrievers.dense(self.conn, scope, v, "m", 10))
            self.conn.commit()
        got, errors = [None] * 20, []

        def one(i):
            try:
                with psycopg.connect(self.dsn) as own:
                    got[i] = retrievers.dense(own, scope, vectors[i], "m", 10, lend=lend)
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
        with self.assertLogs("operating.search", "WARNING") as said:
            threads = [threading.Thread(target=one, args=(i,)) for i in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(120)
        self.assertEqual(errors, [])
        self.assertEqual(got, want)
        self.assertLessEqual(self.open_peak, 3)
        self.assertEqual(self.open_peak, 3)   # the slots were used, not one walk at a time
        self.assertTrue(any("waits for a connection slot" in m for m in said.output))

    def test_slots_are_sized_from_the_servers_connections(self):
        self.fill(1)
        most = int(self.conn.execute("SHOW max_connections").fetchone()[0])
        self.conn.commit()
        slots = retrievers.WalkSlots(self.slot_dir)
        self.assertEqual(slots._count(self.conn), max(1, int(most * retrievers.WALK_SHARE)))
        self.assertLess(slots._count(self.conn), most)

    def test_a_partition_walk_that_fails_fails_the_list(self):
        self.fill(10)
        cv.build(self.dsn, log=self.quiet, min_free=0)
        cv.switch(self.dsn, "narrow")
        lend, _ = self.lend(refuse="v.kind = 'teams'")
        scope = {"allowed": [BUYER, CEO, TEAMS], "held": [], "kinds": None}
        with self.assertRaises(psycopg.errors.QueryCanceled):
            retrievers.dense(self.conn, scope, [[1.0] + [0.0] * (DIM - 1)], "m", 10,
                             lend=lend)

    def test_catch_up_takes_what_the_chunks_writers_stored_after_the_copy(self):
        self.fill(3)
        cv.build(self.dsn, log=self.quiet, min_free=0)
        add(self.conn, "late", BUYER, "mail", sha("late"), vec([1.0] * DIM))
        self.conn.commit()
        cv.switch(self.dsn, "narrow")
        self.assertEqual(cv.missing(self.conn), {"mail": 1})
        self.conn.commit()
        self.assertEqual(cv.catch_up(self.dsn), {"mail": 1, "teams": 0})
        self.assertEqual(cv.missing(self.conn), {})

    def _narrow_only(self):
        self.conn.execute("UPDATE search.vector_mode SET mode = 'narrow'")
        self.conn.execute("DROP TRIGGER reader_bits_sync ON search.chunks")
        self.conn.execute("ALTER TABLE search.chunks DROP COLUMN embed_model, DROP COLUMN embedding")
        for kind, model in (("fresh", "m"), ("fresh", "old"), ("other", "m")):
            self.conn.execute("INSERT INTO search.chunk_vectors VALUES (%s, %s, %s, %s)",
                              (kind, sha("same"), model, vec([1.0] * DIM)))
        self.conn.commit()
        self.rehearsal = {
            "rehearsed_default_bytes": self.count(
                "SELECT pg_total_relation_size('search.chunk_vectors_other')"),
            "cutover_ms": 10000,
        }

    def _attach_fresh(self, budget):
        return cv.attach_default(self.dsn, "fresh", budget=budget, **self.rehearsal)

    def test_attach_yields_to_reader_that_will_write(self):
        from unittest import mock
        self._narrow_only()
        self.conn.execute("SELECT 1 FROM search.chunk_vectors_other LIMIT 1")
        with mock.patch.object(cv, "_attach") as cutover:
            self.assertEqual(self._attach_fresh(mock.Mock()), {"refused": "vector_partition_busy"})
            cutover.assert_not_called()
        self.conn.execute("INSERT INTO search.chunk_vectors VALUES ('fresh', %s, 'm', %s)",
                          (sha("later"), vec([1.0] * DIM)))
        self.conn.commit()
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 4)
        self.assertIsNone(self.count("SELECT to_regclass('search.chunk_vectors_k_fresh')"))

    def test_attach_rechecks_default_identity_after_preflight(self):
        from unittest import mock
        self._narrow_only()
        original = cv._lock_default

        def detach(conn):
            self.conn.execute("SET LOCAL lock_timeout = '1s'")
            self.conn.execute("ALTER TABLE search.chunk_vectors DETACH PARTITION "
                              "search.chunk_vectors_other")
            self.conn.commit()
            return original(conn)

        with mock.patch.object(cv, "_lock_default", detach):
            self.assertEqual(self._attach_fresh(mock.Mock()),
                             {"refused": "vector_default_changed"})
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 3)
        self.assertIsNone(self.count("SELECT to_regclass('search.chunk_vectors_k_fresh')"))

    def test_default_attachment_requires_rehearsal_and_refuses_growth(self):
        from unittest import mock
        self._narrow_only()
        budget = mock.Mock()
        self.assertEqual(cv.attach_default(self.dsn, "fresh", budget=budget),
                         {"refused": "vector_rehearsal_required"})
        measured = self.rehearsal["rehearsed_default_bytes"]
        self.rehearsal["rehearsed_default_bytes"] = measured - 1
        self.assertEqual(self._attach_fresh(budget),
                         {"refused": "default_exceeds_rehearsal", "default_bytes": measured})
        self.assertIsNone(self.count("SELECT to_regclass('search.chunk_vectors_k_fresh')"))
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 3)

    def test_explicit_default_only_attachment_preserves_all_models_and_racing_writer(self):
        from unittest import mock
        budget = mock.Mock()
        self.assertEqual(cv.attach_default(self.dsn, "fresh", budget=budget),
                         {"refused": "narrow_only_schema_required"})
        self._narrow_only()
        before = self.conn.execute("SELECT kind, content_sha, embed_model, halfvec_send(embedding) "
                                   "FROM search.chunk_vectors ORDER BY 1,2,3").fetchall()
        self.conn.commit()
        with cv.loading(self.conn):
            self.assertEqual(self._attach_fresh(budget),
                             {"refused": "vector_maintenance_running"})
        self.conn.commit()
        # Interleave an independent direct writer at the old INSERT/DELETE gap.
        original = cv._attach
        late = ("INSERT INTO search.chunk_vectors VALUES ('fresh', %s, 'm', %s)",
                (sha("late"), vec([2.0] * DIM)))
        with psycopg.connect(self.dsn, autocommit=True) as writer:
            writer.execute("SET lock_timeout = '150ms'")
            blocked = []

            def interleave(conn, kind):
                class Observe:
                    info = conn.info

                    def execute(proxy, sql, *args):
                        result = conn.execute(sql, *args)
                        if sql.startswith("INSERT INTO search.chunk_vectors_k_fresh "):
                            with self.assertRaises(psycopg.errors.LockNotAvailable):
                                writer.execute(*late)
                            blocked.append(True)
                        return result
                return original(Observe(), kind)

            with mock.patch.object(cv, "_attach", interleave):
                self.assertEqual(self._attach_fresh(budget),
                                 {"kind": "fresh", "moved": 2})
            self.assertEqual(blocked, [True])
            self.assertEqual(before, self.conn.execute(
                "SELECT kind, content_sha, embed_model, halfvec_send(embedding) "
                "FROM search.chunk_vectors ORDER BY 1,2,3").fetchall())
            self.conn.commit()
            writer.execute(*late)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_k_fresh"), 3)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 1)
        # one valid index per index the parent declares (key, vector indexes): each adopted
        # once, none built twice
        self.assertEqual(self.count("SELECT count(*) FROM pg_index WHERE indisvalid AND "
                                    "indrelid='search.chunk_vectors_k_fresh'::regclass"),
                         self.count("SELECT count(*) FROM pg_index WHERE "
                                    "indrelid='search.chunk_vectors'::regclass"))
        self.assertEqual(self._attach_fresh(budget)["skipped"], "attached")

    def test_default_attachment_rolls_back_and_refuses_existing_build_debris(self):
        from unittest import mock
        self._narrow_only()
        budget = mock.Mock()
        attach = cv._attach

        def interrupted(conn, kind):
            attach(conn, kind)
            raise RuntimeError("interrupted")
        with mock.patch.object(cv, "_attach", interrupted), self.assertRaisesRegex(
                RuntimeError, "interrupted"):
            self._attach_fresh(budget)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 3)
        self.assertIsNone(self.count("SELECT to_regclass('search.chunk_vectors_k_fresh')"))
        self.conn.execute("CREATE TABLE search.chunk_vectors_k_fresh (LIKE search.chunk_vectors)")
        self.conn.commit()
        self.assertEqual(self._attach_fresh(budget),
                         {"refused": "detached_vector_table_exists"})
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 3)

    def test_conflicting_default_value_aborts_legacy_cutover(self):
        add(self.conn, "first", BUYER, "mail", sha("same"), vec([1.0] * DIM))
        self.conn.execute("INSERT INTO search.chunk_vectors VALUES ('mail', %s, 'm', %s)",
                          (sha("same"), vec([2.0] * DIM)))
        self.conn.commit()
        with self.assertRaisesRegex(ValueError, "default_vector_conflict"):
            cv.build(self.dsn, ["mail"], min_free=0, log=self.quiet)
        self.assertEqual(self.count("SELECT count(*) FROM search.chunk_vectors_other"), 1)
        self.assertNotIn("mail", cv.attached(self.conn))

    def test_a_kind_name_outside_the_pattern_is_never_inlined(self):
        for bad in ("Mail", "mail'; drop table x; --", "", "a" * 60):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cv.build(self.dsn, [bad], log=self.quiet, min_free=0)
        with self.assertRaises(ValueError):
            cv.switch(self.dsn, "both")


if __name__ == "__main__":
    unittest.main()
