"""A restricted reader's dense list reads each kind partition by what they may read of it
(``retrievers._kind_reads``, migration 0151): a partition holding none of their rows is not
walked, one holding few is compared row by row, the rest walked as before. 12-16 live: every
staff search's dense list ran past its 8 s limit walking partitions they hold no row of
(mail 12.5 s for 0 rows, meetings 6.6 s, teams 7.2 s for 14 of 2,016 rows; the exact scan of
those 2,016 rows: 0.5 s). The rows found are the reader's nearest visible chunks, never one
of another audience, the same with or without the index."""
from __future__ import annotations

import contextlib
import hashlib
import random
import tempfile
import unittest

from operating.tests import pg_testdb

try:
    import psycopg
    from operating.pg import chunk_bits, chunk_vectors as cv, dense as pgd, migrate
    from operating.search import retrievers
except ImportError:  # pragma: no cover
    psycopg = None

DIM = 8
BUYER = "mail:11111111-1111-4111-8111-111111111111"
CEO = "mail:22222222-2222-4222-8222-222222222222"
TEAMS = "teams:channel:T1/C1"


def vec(values) -> str:
    return "[" + ",".join(f"{v:.4f}" for v in values) + "]"


def sha(i) -> str:
    return hashlib.sha256(str(i).encode()).hexdigest()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.db, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db)
        self.conn = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.conn.close)
        migrate.migrate(self.conn, values={"embed_model": "m", "embed_dim": DIM})
        cv.clear_cache()
        self.addCleanup(cv.clear_cache)
        slots = tempfile.TemporaryDirectory()
        self.addCleanup(slots.cleanup)
        kept = retrievers.WALK_SLOTS
        retrievers.WALK_SLOTS = retrievers.WalkSlots(slots.name)
        self.addCleanup(setattr, retrievers, "WALK_SLOTS", kept)
        retrievers._INDEX_SEEN.clear()
        self.addCleanup(retrievers._INDEX_SEEN.clear)
        chunk_bits.clear_cache()
        self.addCleanup(chunk_bits.clear_cache)

    def fill(self, n: int) -> None:
        rnd = random.Random(n)
        self.vectors = {}
        for i in range(n):
            v = [1.0] + [rnd.gauss(0, 0.5) for _ in range(DIM - 1)]
            key = CEO if i % 3 else BUYER          # the buyer holds a third of the mail
            self.vectors[f"m{i}"] = v
            self.conn.execute(
                "INSERT INTO search.chunks (chunk_id, source_handle, kind, header, body, "
                "content_sha, audience_key, markings, authority, embedding, embed_model, "
                "updated_at) VALUES (%s, %s, 'mail', 'H', 'x', %s, %s, '{}', 2, %s, 'm', now())",
                (f"m{i}", f"original://m{i}", sha(i), key, vec(v)))
        for i in range(5):
            v = [1.0] + [rnd.gauss(0, 0.5) for _ in range(DIM - 1)]
            self.vectors[f"t{i}"] = v
            self.conn.execute(
                "INSERT INTO search.chunks (chunk_id, source_handle, kind, header, body, "
                "content_sha, audience_key, markings, authority, embedding, embed_model, "
                "updated_at) VALUES (%s, %s, 'teams', 'H', 'x', %s, %s, '{}', 2, %s, 'm', "
                "now())", (f"t{i}", f"original://t{i}", sha(f"t{i}"), TEAMS, vec(v)))
        cv.build(self.dsn, log=lambda e: None, min_free=0)
        cv.switch(self.dsn, "narrow")
        cv.clear_cache()

    def reset(self, n: int) -> None:
        self.conn.execute("TRUNCATE search.chunks")
        for _k, part in cv.attached(self.conn).items():
            self.conn.execute(f"DROP TABLE search.{part}")
        self.conn.execute("TRUNCATE search.chunk_vectors")
        self.conn.execute("UPDATE search.vector_mode SET mode = 'chunks'")
        cv.clear_cache()
        chunk_bits.clear_cache()
        self.fill(n)

    def modes(self):
        return {m for m, _ in self.settings}

    def walks(self, allowed, q, held=()):
        self.settings = []   # per statement read: (its kind's mode, enable_sort in force)

        @contextlib.contextmanager
        def lend():
            c = psycopg.connect(self.dsn, autocommit=True)
            real = c.execute

            def execute(sql, *args, **kw):
                got = real(sql, *args, **kw)
                if isinstance(sql, str) and ("search.chunk_vectors" in sql
                                             or "search.chunk_bits" in sql):
                    mode = ("slice" if "search.chunk_bits" in sql else
                            "rerank" if "%(shas)s" in sql else
                            "exact" if "+ 0" in sql else "walk")
                    self.settings.append((mode, real("SHOW enable_sort").fetchone()[0]))
                return got
            c.execute = execute
            try:
                yield c
            finally:
                c.close()
        scope = {"allowed": list(allowed), "held": list(held), "kinds": None}
        return retrievers._narrow_walks(self.conn, lend, scope, [q], "m", 10, DIM, 40, 100)

    def nearest(self, allowed, q, n, held=()):
        """The exact nearest visible chunks, by cosine, for comparison."""
        import math

        def cos(a, b):
            return sum(x * y for x, y in zip(a, b)) / (
                math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))
        rows = self.conn.execute("SELECT chunk_id FROM search.chunks WHERE audience_key = "
                                 "ANY(%s) AND markings <@ %s::text[]",
                                 (list(allowed), list(held))).fetchall()
        return sorted((r[0] for r in rows), key=lambda c: -cos(self.vectors[c], q))[:n]


@unittest.skipIf(psycopg is None, "no psycopg")
class KindReads(Fixture):
    def test_each_partition_is_read_by_what_the_reader_holds_of_it(self):
        q = [1.0] + [0.2] * (DIM - 1)
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.reset(n)
                kinds = sorted(cv.attached(self.conn))
                self.assertEqual(retrievers._kind_reads(
                    self.conn, {"allowed": [TEAMS], "held": []}, kinds),
                    {"mail": "none", "teams": "exact"})
                for allowed in ([TEAMS], [BUYER], [BUYER, TEAMS], [CEO, BUYER, TEAMS]):
                    got = [c for c, _ in self.walks(allowed, q)]
                    want = self.nearest(allowed, q, len(got))
                    self.assertEqual(got, want, allowed)                 # the nearest visible
                    held = {r[0] for r in self.conn.execute(
                        "SELECT chunk_id FROM search.chunks WHERE audience_key = ANY(%s)",
                        (allowed,)).fetchall()}
                    self.assertTrue(set(got) <= held, allowed)           # never another's
                    self.assertEqual(len(got), min(10, len(held)), allowed)   # none lost
                # a walk reads the vector index in its distance order (never the reader's
                # rows read whole and sorted: the exact read's), an exact read sorts them
                self.walks([CEO, BUYER, TEAMS], q)
                self.assertEqual({m for m, on in self.settings if on == "off"}, {"walk"})
                self.assertTrue(all(on == "on" for m, on in self.settings if m == "exact"))
                # without the index every partition is walked, the rows the same
                with_index = [c for c, _ in self.walks([BUYER, TEAMS], q)]
                self.conn.execute("DROP INDEX search.chunks_kind_audience")
                retrievers._INDEX_SEEN.clear()
                self.assertEqual(retrievers._kind_reads(
                    self.conn, {"allowed": [TEAMS], "held": []}, kinds), {})
                self.assertEqual([c for c, _ in self.walks([BUYER, TEAMS], q)], with_index)
                self.conn.execute("CREATE INDEX chunks_kind_audience ON search.chunks "
                                  "(kind, audience_key)")
                retrievers._INDEX_SEEN.clear()

    def test_the_migration_builds_the_index_again_over_an_invalid_leftover(self):
        """0151 runs CONCURRENTLY outside a transaction (search.chunks never blocked); a
        build cut short leaves an INVALID index, which the next run drops and builds again,
        recording the migration only once the index is valid."""
        def valid():
            row = self.conn.execute(
                "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = 'chunks_kind_audience'").fetchone()
            return None if row is None else bool(row[0])
        self.assertTrue(valid())
        self.conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = "
                          "'search.chunks_kind_audience'::regclass")   # an interrupted build
        self.conn.execute("DELETE FROM plx_meta.migrations WHERE name LIKE '0151_%'")
        self.assertFalse(valid())
        self.assertEqual(migrate.migrate(self.conn, values={"embed_model": "m",
                                                            "embed_dim": DIM}),
                         ["0151_search_chunks_kind_audience"])
        self.assertTrue(valid())
        retrievers._INDEX_SEEN.clear()
        self.assertTrue(retrievers._has_kind_audience_index(self.conn))


@unittest.skipIf(psycopg is None, "no psycopg")
class Slices(Fixture):
    """A reader's rows of a kind ranked over those rows only (``search.chunk_bits``, migration
    0157, ``retrievers._slice_part``). 12-17 live, EXPLAIN ANALYZE: a staff walk of the mail and
    attachment partitions visited ~23,500 candidates each to find the reader's (21-28 s cold,
    35 of 46 staff questions past the 8 s limit); the slice reads only their rows."""

    def filled(self, n: int) -> None:
        self.reset(n)
        self.assertEqual(chunk_bits.ready_kinds(self.conn), frozenset())   # not filled yet
        out = self.fill_out = chunk_bits.fill(self.dsn, min_free=0, batch=7)
        self.assertEqual({k: v["ready"] for k, v in out["kinds"].items()},
                         {"mail": True, "teams": True})
        chunk_bits.clear_cache()
        self.assertEqual(chunk_bits.ready_kinds(self.conn), {"mail", "teams"})

    def check(self, allowed, q, held=()):
        got = [c for c, _ in self.walks(allowed, q, held)]
        want = self.nearest(allowed, q, 10, held)
        self.assertEqual(got, want, allowed)                       # the nearest visible
        return got

    def test_the_slice_is_the_readers_nearest_visible_rows(self):
        q = [1.0] + [0.2] * (DIM - 1)
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.filled(n)
                bits = self.conn.execute(
                    "SELECT count(*), count(DISTINCT (kind, audience_key, content_sha)) "
                    "FROM search.chunk_bits").fetchone()
                self.assertEqual(bits, (n + 5, n + 5))              # one row per unit and text
                for allowed in ([TEAMS], [BUYER], [BUYER, TEAMS], [CEO, BUYER, TEAMS]):
                    self.check(allowed, q)
                    self.assertEqual(self.modes() - {"walk"}, {"slice", "rerank"}, allowed)
                    self.assertEqual([m for m in self.settings if m[0] != "walk"],
                                     [m for m in self.settings if m[1] == "on"])
                # a chunk marked beyond what the reader holds is never read through the slice
                first = self.conn.execute("SELECT chunk_id FROM search.chunks WHERE "
                                          "audience_key = %s ORDER BY chunk_id LIMIT 1",
                                          (BUYER,)).fetchone()
                if first:
                    self.conn.execute("UPDATE search.chunks SET markings = '{purchasing_prices}' "
                                      "WHERE chunk_id = %s", first)
                    self.assertNotIn(first[0], self.check([BUYER], q))
                    self.assertIn(first[0], self.check([BUYER], q, held=("purchasing_prices",)))

    def test_a_slice_read_in_parts_is_the_same_list(self):
        """12-18 live: one statement over a staff reader's ~1M rows of a kind took 7.2 s of
        the list's 8 s (beside three more such kinds); the slice is read in text hash ranges
        at once and its candidates checked again in groups at once. Every part count, from
        one row a part to more parts than rows, gives the reader's nearest visible rows, each
        once, never another's."""
        from unittest import mock
        q = [1.0] + [0.2] * (DIM - 1)
        for n in (1, 10, 60):
            self.filled(n)
            for allowed in ([BUYER], [BUYER, TEAMS], [CEO, BUYER, TEAMS]):
                whole = self.check(allowed, q)
                for part_rows, group in ((1, 1), (3, 4), (7, 1000)):
                    with self.subTest(n=n, allowed=allowed, part_rows=part_rows, group=group), \
                            mock.patch.object(retrievers, "SLICE_PART_ROWS", part_rows), \
                            mock.patch.object(retrievers, "RERANK_PART", group):
                        got = [c for c, _ in self.walks(allowed, q)]
                        self.assertEqual(got, whole)
                        self.assertEqual(len(got), len(set(got)))
                        held = {r[0] for r in self.conn.execute(
                            "SELECT chunk_id FROM search.chunks WHERE audience_key = ANY(%s)",
                            (allowed,)).fetchall()}
                        self.assertTrue(set(got) <= held)
                        mail = int(self.conn.execute(
                            "SELECT count(*) FROM search.chunks WHERE kind = 'mail' "
                            "AND audience_key = ANY(%s)", (allowed,)).fetchone()[0])
                        teams = int(TEAMS in allowed) * 5
                        parts = sum(1 for m, _ in self.settings if m == "slice")
                        self.assertEqual(parts, sum(
                            len(retrievers._slice_bounds(k)) for k in (mail, teams) if k))
        # the ranges hold every hash once, whatever its form
        for rows in (0, 1, 200_000, 200_001, 10**9):
            bounds = retrievers._slice_bounds(rows)
            self.assertEqual(bounds[0][0], None)
            self.assertEqual(bounds[-1][1], None)
            self.assertEqual([lo for lo, _ in bounds[1:]], [hi for _, hi in bounds[:-1]])
            self.assertEqual(bounds, sorted(bounds, key=lambda b: b[0] or ""))
        self.assertEqual(len(retrievers._slice_bounds(1_150_672)), 6)

    def test_the_triggers_keep_each_units_rows_current(self):
        q = [1.0] + [0.2] * (DIM - 1)
        self.filled(12)
        ceo_only = "m1"                                  # i % 3 != 0: the CEO's
        text = self.conn.execute("SELECT content_sha FROM search.chunks WHERE chunk_id = %s",
                                 (ceo_only,)).fetchone()[0]
        # the same text copied into the buyer's unit: its row comes with the chunk
        self.conn.execute(
            "INSERT INTO search.chunks (chunk_id, source_handle, kind, header, body, "
            "content_sha, audience_key, markings, authority, updated_at) VALUES "
            "('copy', 'original://copy', 'mail', 'H', 'x', %s, %s, '{}', 2, now())",
            (text, BUYER))
        self.vectors["copy"] = self.vectors[ceo_only]
        self.assertIn("copy", self.check([BUYER], q))
        self.assertNotIn(ceo_only, self.check([BUYER], q))   # the CEO's chunk stays theirs
        # moved to another unit: the buyer's row goes (no chunk of theirs holds the text)
        self.conn.execute("UPDATE search.chunks SET audience_key = %s WHERE chunk_id = 'copy'",
                          (TEAMS,))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM search.chunk_bits WHERE audience_key = %s AND content_sha = %s",
            (BUYER, text)).fetchone()[0], 0)
        self.assertIn("copy", self.check([TEAMS], q))
        self.assertNotIn("copy", self.check([BUYER], q))
        # deleted: its row goes, the CEO's row of the same text stays
        self.conn.execute("DELETE FROM search.chunks WHERE chunk_id = 'copy'")
        self.assertEqual(self.conn.execute(
            "SELECT array_agg(audience_key ORDER BY audience_key) FROM search.chunk_bits "
            "WHERE content_sha = %s", (text,)).fetchone()[0], [CEO])
        del self.vectors["copy"]
        # a new text: the chunk first, its vector stored later (the embed follower's write)
        v = [1.0] + [0.21] * (DIM - 1)
        self.conn.execute(
            "INSERT INTO search.chunks (chunk_id, source_handle, kind, header, body, "
            "content_sha, audience_key, markings, authority, updated_at) VALUES "
            "('late', 'original://late', 'mail', 'H', 'x', %s, %s, '{}', 2, now())",
            (sha("late"), BUYER))
        self.assertNotIn("late", [c for c, _ in self.walks([BUYER], q)])
        cv.store(self.conn, "m", DIM, [sha("late")], [vec(v)])
        self.vectors["late"] = v
        self.assertIn("late", self.check([BUYER], q))

    def test_a_filled_kind_is_read_from_the_index_alone(self):
        """12-18 live: a slice read before any vacuum of the rows the fill wrote fetched every
        one of its 989,434 rows from the table (the visibility map unset), 8 s cold; the fill
        vacuums before a kind is read, and 0158 keeps autovacuum after every 10,000 inserts
        on both tables the reader's index-only reads use."""
        self.filled(60)
        self.assertEqual(self.fill_out["kinds"]["mail"]["pages_all_visible"], 1.0)
        q = [1.0] + [0.2] * (DIM - 1)
        with self.conn.transaction():
            self.conn.execute("SET LOCAL enable_seqscan = off; SET LOCAL enable_bitmapscan = off")
            plan = self.conn.execute(
                "EXPLAIN (ANALYZE, FORMAT JSON) "
                + retrievers._slice_part("mail", DIM, False, False),
                retrievers._params({"allowed": [BUYER], "held": [], "kinds": None},
                                   v=vec(q), model="m", cand=40)).fetchone()[0]

        def nodes(n):
            yield n
            for child in n.get("Plans", ()):
                yield from nodes(child)
        scans = [n for n in nodes(plan[0]["Plan"]) if n.get("Relation Name") == "chunk_bits"]
        self.assertEqual([(n["Node Type"], n["Heap Fetches"], n["Actual Rows"]) for n in scans],
                         [("Index Only Scan", 0, 20)])          # the buyer's 20 mail rows
        for table in ("chunks", "chunk_bits"):
            opts = self.conn.execute("SELECT reloptions FROM pg_class WHERE oid = %s::regclass",
                                     (f"search.{table}",)).fetchone()[0]
            self.assertIn("autovacuum_vacuum_insert_threshold=10000", opts, table)
            self.assertIn("autovacuum_vacuum_insert_scale_factor=0", opts, table)

    def test_a_kind_not_filled_for_its_partition_now_is_walked(self):
        q = [1.0] + [0.2] * (DIM - 1)
        self.filled(30)
        want = [c for c, _ in self.walks([BUYER, TEAMS], q)]
        self.assertEqual(self.modes(), {"slice", "rerank", "walk"})
        # the mail partition rebuilt since its fill (another oid): mail is walked again
        self.conn.execute("UPDATE search.chunk_bits_kinds SET part_oid = 1 WHERE kind = 'mail'")
        chunk_bits.clear_cache()
        self.assertEqual(chunk_bits.ready_kinds(self.conn), {"teams"})
        self.assertEqual([c for c, _ in self.walks([BUYER, TEAMS], q)], want)
        self.assertEqual(self.modes(), {"exact", "slice", "rerank", "walk"})
        self.assertEqual(retrievers._kind_reads(
            self.conn, {"allowed": [BUYER], "held": []}, ["mail"],
            slices=chunk_bits.ready_kinds(self.conn), want=40), {"mail": "exact"})
        # a trigger switched off: nothing is read from the table
        self.conn.execute("ALTER TABLE search.chunks DISABLE TRIGGER chunk_bits_chunk_drop")
        chunk_bits.clear_cache()
        self.assertEqual(chunk_bits.ready_kinds(self.conn), frozenset())
        self.conn.execute("ALTER TABLE search.chunks ENABLE TRIGGER chunk_bits_chunk_drop")
        # a truncate empties the table and every kind is unfilled until the next fill
        self.conn.execute("TRUNCATE search.chunk_vectors")
        chunk_bits.clear_cache()
        self.assertEqual(chunk_bits.ready_kinds(self.conn), frozenset())
        self.assertEqual(self.conn.execute("SELECT count(*) FROM search.chunk_bits"
                                           ).fetchone()[0], 0)

    def test_a_reader_holding_much_of_a_kind_walks_it(self):
        """The slice is read while the reader's rows are few against the kind
        (``_slice_rows``); past that the walk, which then finds them sooner."""
        self.filled(60)           # mail: the buyer 20 rows, the CEO 40
        slices = chunk_bits.ready_kinds(self.conn)
        from unittest import mock
        with mock.patch.object(pgd, "NARROW_ROWS", 0), \
                mock.patch.object(retrievers, "_slice_rows",
                                  side_effect=lambda size, want: 30):
            self.assertEqual(retrievers._kind_reads(
                self.conn, {"allowed": [BUYER], "held": []}, ["mail", "teams"],
                slices=slices, want=40), {"mail": "slice", "teams": "none"})
            self.assertEqual(retrievers._kind_reads(
                self.conn, {"allowed": [BUYER, CEO], "held": []}, ["mail"],
                slices=slices, want=40), {"mail": "walk"})
        # the measured rule: a slice of n rows of a kind of N while n * n <= want * N * ratio
        self.assertEqual(retrievers._slice_rows(0, 1000), 0)
        n = retrievers._slice_rows(3_275_237, 1000)
        self.assertLessEqual(n * n, 1000 * 3_275_237 * pgd.SLICE_COST_RATIO)
        self.assertGreater((n + 1) * (n + 1), 1000 * 3_275_237 * pgd.SLICE_COST_RATIO)


if __name__ == "__main__":
    unittest.main()
