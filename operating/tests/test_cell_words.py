"""Word search over sealed value cells (operating/sealed_search/cell_words.py) at its boundaries:
the in-memory match equals Postgres's ``sq_words(value) @@ query`` on the same values (terms,
prefixes, AND, OR, NOT, accented and non-Latin words) at 1, 10 and 60 cells; inputs it does not
know fail closed; the value word reader (``WordWindows._read``) and the compatibility layer's
fenced word read return with the switch on exactly the rows the plain index returned before
sealing, find a cell sealed after the index was built, refuse an index of another table, and
with the switch off run today's SQL without asking the process."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import threading
import types
import unittest
from unittest import mock

from operating.crypto import cells
from operating.sealed_search import cell_words as cw
from operating.sealed_search.index import IndexInputError
from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

ROOT = Path(__file__).resolve().parents[2]
_MIG = (ROOT / "operating/pg/migrations/0010_ontology_words.sql").read_text()
SQ_WORDS = _MIG[_MIG.index("CREATE FUNCTION ontology.sq_words"):]
SQ_WORDS = SQ_WORDS[:SQ_WORDS.index("$$;") + 3]
# words of every shape the index cuts: ASCII, digits, a Latin letter's accent removed, a word
# of another script, a word inside an address, a shared prefix
WORDS = ("anna", "annabel", "annex", "zoë", "Müller", "δοκιμή", "smith", "smithers",
         "ann.lee@example.com", "+1 416 555 0101", "Rue de l'Église 4", "o'brien")
QUERIES = ("'anna'", "'anna':*", "'ann':*", "'smith' & 'anna':*", "'smith' | 'zoe'",
           "'anna':* & !'annabel'", "!'smith'", "'muller'", "'δοκιμη':*", "'example' & 'com'",
           "'0101'", "'eglise'", "'nothing'", "('ann':* | 'smith') & !'annex'", "'o':*")
WORDS_ON = {cells.SWITCH: "read", cells.WORD_SERVICE: "1", "PLX_SEALED_SEARCH_REHEARSAL": "1"}


def values(n: int) -> list[str]:
    """n values, each two or three of WORDS (deterministic)."""
    return [" ".join(WORDS[(i * k) % len(WORDS)] for k in (1, 3, 7)[: 2 + i % 2])
            for i in range(n)]


class Fake:
    """The search process's socket client, answering from a ``CellWords`` (counts its calls)."""

    def __init__(self, words: cw.CellWords, follower=None):
        self.words, self.calls, self.follower = words, 0, follower

    def value_words(self, query: str, version=None) -> dict:
        """As the server answers: a reader of another data version makes the process catch
        up first (when it follows the database)."""
        self.calls += 1
        if self.follower is not None and version is not None and \
                str(version) != self.words.as_of["version"]:
            self.follower.ensure()
        return self.words.answer({"op": "value_words", "query": query})


class InputTest(unittest.TestCase):
    def setUp(self) -> None:
        self.words = cw.CellWords.from_rows([(1, 7, 1, ["anna", "smith"]), (2, 7, 1, ["zoe"])],
                                            {"table": 5, "after": 2, "version": "7"})

    def test_unknown_inputs_fail_closed(self):
        for bad in (None, "", "   ", 7, "'a' &", "&&", "'a' 'b'", "anna", "('a'", "'a' & x"):
            with self.subTest(bad=bad), self.assertRaises(IndexInputError):
                self.words.match(bad)
        for bad in ({}, {"keys": "!!", "kinds": "", "n": 0, "as_of": {"table": 1, "after": 1}},
                    {**self.words.answer({"query": "'anna'"}), "n": 5},
                    {**self.words.answer({"query": "'anna'"}), "as_of": {"table": 1}},
                    {**self.words.answer({"query": "'anna'"}), "as_of": {"table": True, "after": 0,
                                                                         "version": "1"}},
                    {**self.words.answer({"query": "'anna'"}), "as_of": {"table": 1, "after": 0,
                                                                         "version": ""}}):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(cw.CellWordsError):
                cw.decode(bad)
        with self.assertRaises(cw.CellWordsError):   # a key that is no (src << 20) | field
            cw.CellWords.from_rows([(1, 1 << 20, 1, ["x"])], {"table": 1, "after": 1, "version": "1"})
        with self.assertRaises(cw.CellWordsError):
            cw.CellWords.from_rows([(1, 7, 1, ["x"]), (1, 7, 1, ["y"])], {"table": 1, "after": 1, "version": "1"})

    def test_the_process_answers_or_says_it_cannot(self):
        from operating.sealed_search.server import answer
        got = answer(types.SimpleNamespace(), {"op": "value_words", "query": "'anna'"}, {})
        self.assertEqual(got["error"], "NoCellWords")
        got = answer(types.SimpleNamespace(cell_words=self.words),
                     {"op": "value_words", "query": "'anna'"}, {})
        keys, kinds, as_of = cw.decode(got)
        self.assertEqual(keys.tolist(), [(1 << 20) | 7])
        self.assertEqual(as_of, {"table": 5, "after": 2, "version": "7"})
        got = answer(types.SimpleNamespace(cell_words=self.words), {"op": "value_words"}, {})
        self.assertEqual(got["error"], "IndexInputError")
        from operating import sealed_search
        with self.assertRaises(sealed_search.SealedSearchUnavailable):   # in-process index
            cw.ask("'anna'", service=types.SimpleNamespace())

    def test_off_never_asks_and_reads_todays_sql(self):
        from operating.pg import sqlite_compat as sc
        from operating.pg.ontology_reader import WordWindows
        ww = WordWindows(types.SimpleNamespace())
        poison = mock.Mock(side_effect=AssertionError("asked while off"))
        q = ("SELECT v.object_id FROM value_text f JOIN object_values_numbered v ON "
             "v.row_no = f.rowid WHERE value_text MATCH :w")
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch("operating.sealed_search.service", poison):
            os.environ.pop(cells.SWITCH, None)
            self.assertIsNone(ww._sealed("'anna'"))
            sc.translate.cache_clear()
            off = sc.translate(q, words=True)
        self.assertNotIn("__sealed", off)
        sc.translate.cache_clear()
        with mock.patch.dict(os.environ, WORDS_ON):
            on = sc.translate(q, words=True)
            self.assertIn("UNION ALL SELECT (s.src << 20) | o.ord", on)
            self.assertIn("%(w__sealed_keys)s", on)
            with self.assertRaises(sc.Untranslatable):   # a MATCH the sealed words cannot join
                sc.translate("SELECT rowid FROM value_text WHERE value_text MATCH ?", words=True)
        sc.translate.cache_clear()


@unittest.skipIf(psycopg is None, "no psycopg")
class SameAsPostgresTest(unittest.TestCase):
    """The in-memory match against ``sq_words(value) @@ query`` in Postgres, same values."""

    @classmethod
    def setUpClass(cls):
        cls.db, cls.dsn = pg_testdb.create_db()

    @classmethod
    def tearDownClass(cls):
        pg_testdb.drop_db(cls.db)

    def test_every_query_at_1_10_60(self):
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("CREATE SCHEMA IF NOT EXISTS ontology")
            c.execute(SQ_WORDS)
            for n in (1, 10, 60):
                c.execute("DROP TABLE IF EXISTS t")
                c.execute("CREATE TABLE t (src bigint, field int, kind int, v text)")
                rows = [(i + 1, 3 + i % 4, 1, v) for i, v in enumerate(values(n))]
                with c.cursor().copy("COPY t FROM STDIN") as cp:
                    for r in rows:
                        cp.write_row(r)
                got = c.execute("SELECT src, field, kind, tsvector_to_array(ontology.sq_words(v)) "
                                "FROM t").fetchall()
                words = cw.CellWords.from_rows(got, {"table": 1, "after": n, "version": "1"})
                for q in QUERIES:
                    with self.subTest(n=n, q=q):
                        want = sorted((s << 20) | f for s, f in c.execute(
                            "SELECT src, field FROM t WHERE ontology.sq_words(v) @@ %s::tsquery",
                            (q,)))
                        keys, kinds = words.match(q)
                        self.assertEqual(keys.tolist(), want)
                        self.assertEqual(len(kinds), len(want))


@unittest.skipIf(psycopg is None, "no psycopg")
class SealedReaderTest(unittest.TestCase):
    """Cells sealed by the delta's writer, words built from the opened values in Postgres
    (plx_aead, the reader key pack): the readers return the plain index's rows."""

    @classmethod
    def setUpClass(cls):
        from operating.tests.test_comms_crypto import _pg_config, build_extension, extension_sql
        if not _pg_config():
            raise unittest.SkipTest("needs gcc and the Postgres server headers (run on a Spark)")
        cls.tmp = Path(tempfile.mkdtemp(prefix="plx-cell-words-"))
        cls.so = build_extension(cls.tmp)
        cls.db, cls.dsn = pg_testdb.create_db()
        with psycopg.connect(cls.dsn, autocommit=True) as a:
            a.execute(cls._extension(extension_sql(cls.so)))

    @staticmethod
    def _extension(sql: str) -> str:
        return sql

    @classmethod
    def tearDownClass(cls):
        pg_testdb.drop_db(cls.db)
        shutil.rmtree(cls.tmp)

    def env(self):
        """The rehearsal keyring and the switch on (the writers' census waived: this test's
        writer is the delta's own)."""
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cells, "PENDING_WRITERS", ()).start()
        return mock.patch.dict(os.environ, {
            "PLX_CRYPTO_LOCAL_DEV": "1", "PLX_CRYPTO_DEV_KEYFILE": str(self.tmp / "keks.json"),
            cells.KEYRING_ENV: "rehearsal", **WORDS_ON, cells.SWITCH: "on"})

    def schema(self, c) -> None:
        c.execute("DROP SCHEMA IF EXISTS ontology CASCADE")
        c.execute("CREATE SCHEMA ontology")
        c.execute("CREATE SCHEMA IF NOT EXISTS crypto; CREATE OR REPLACE FUNCTION "
                  "crypto.comms_scope(text) RETURNS text LANGUAGE sql IMMUTABLE AS "
                  "$$ SELECT 'c' || left(md5($1), 24) $$")
        c.execute(SQ_WORDS)
        # the data version a delta moves (ontology.sq_data_version): a table the test moves
        c.execute("CREATE TABLE ontology.dv (v bigint)")
        c.execute("INSERT INTO ontology.dv VALUES (1)")
        c.execute("CREATE FUNCTION ontology.sq_data_version() RETURNS bigint LANGUAGE sql "
                  "STABLE AS $$ SELECT v FROM ontology.dv $$")
        c.execute("CREATE TABLE ontology.objects (object_id text PRIMARY KEY, audience_key text, "
                  "first_recorded_at text)")
        c.execute("CREATE TABLE ontology.object_versions (ver bigint PRIMARY KEY, object_id text)")
        c.execute("CREATE TABLE ontology.value_sources (src bigint PRIMARY KEY, ver bigint)")
        c.execute("CREATE TABLE ontology.value_fields (field int PRIMARY KEY, property text, "
                  "field_path text)")
        c.execute("CREATE TABLE ontology.value_kinds (kind int PRIMARY KEY, value_type text)")
        c.execute("CREATE TABLE ontology.packed_sources (src bigint PRIMARY KEY)")
        c.execute("CREATE TABLE ontology.value_cells (src bigint, field int, kind int, value text, "
                  "value_num numeric, value_enc bytea, PRIMARY KEY (src, field))")
        c.execute("CREATE INDEX value_cells_words ON ontology.value_cells USING gin "
                  "(ontology.sq_words(value)) WHERE value_num IS NULL AND value IS NOT NULL")
        c.execute("INSERT INTO ontology.value_fields VALUES (7, 'email', 'row.email'), "
                  "(8, 'name', 'row.name'), (9, 'note', 'row.note')")
        c.execute("INSERT INTO ontology.value_kinds VALUES (1, 'text'), (2, 'money')")
        c.execute("CREATE VIEW ontology.value_field_order AS SELECT f.field, (row_number() OVER "
                  "(ORDER BY f.property COLLATE \"C\", f.field_path COLLATE \"C\", f.field))::bigint "
                  "AS ord FROM ontology.value_fields f")
        c.execute("CREATE VIEW ontology.value_words AS SELECT (c.src << 20) | o.ord AS row_no, "
                  "c.src, c.field, ontology.sq_words(c.value) AS words FROM ontology.value_cells c "
                  "JOIN ontology.value_field_order o ON o.field = c.field WHERE c.value_num IS NULL "
                  "AND c.value IS NOT NULL AND c.kind IN (SELECT kind FROM ontology.value_kinds "
                  "WHERE value_type IN ('text', 'identifier', 'enum')) AND NOT EXISTS "
                  "(SELECT 1 FROM ontology.packed_sources p WHERE p.src = c.src)")

    def rows(self, n: int, start: int = 1) -> list[tuple]:
        """n sources: a sealed email and name (declared), a plain note; source 3 packed."""
        vs = values(3 * n + 3)
        out = []
        for i in range(start, start + n):
            out += [(i, 7, 1, vs[3 * i % len(vs)] + " x@example.com", None),
                    (i, 8, 1, vs[(3 * i + 1) % len(vs)], None),
                    (i, 9, 1, vs[(3 * i + 2) % len(vs)], None)]
        return out

    def load(self, c, rows: list[tuple], seal: bool) -> None:
        """``rows`` written as the delta writes them (``seal``: through ``cells.writer``, whose
        keyring is kept for the reader's key pack)."""
        for src in sorted({r[0] for r in rows}):
            c.execute("INSERT INTO ontology.objects VALUES (%s, %s, '2026-11-03T00:00:00Z') "
                      "ON CONFLICT DO NOTHING", (f"o{src}", f"mail:box{src % 3}"))
            c.execute("INSERT INTO ontology.object_versions VALUES (%s, %s)", (src, f"o{src}"))
            c.execute("INSERT INTO ontology.value_sources VALUES (%s, %s)", (src, src))
        cols = ("src", "field", "kind", "value", "value_num")
        with c.cursor() as cur:
            if seal:
                w = cells.writer(cur)
                out, cols = w.rows(cols, rows), w.columns(cols)
                self.rings.append(w.envelope.keyring)
            else:
                out = rows
            with cur.copy(f"COPY ontology.value_cells ({', '.join(cols)}) FROM STDIN") as cp:
                for r in out:
                    cp.write_row(r)

    def pack(self) -> bytes:
        """Every scope's keys of the writers so far (the owner's reader pack)."""
        from operating.crypto.classes import DataClass
        out = []
        for ring in self.rings:
            recs = list(ring.store.records(DataClass.COMMS))
            keys = ring.read_keys([r.dek_id for r in recs])
            out += [r.dek_id + keys[r.dek_id]._raw + r.scope.encode() for r in recs]
        return b"".join(out)

    @staticmethod
    def key_host(c):
        """A session that may hold keys as the box's primary may (its conf.d there): key host,
        bind parameters never logged (comms-fix-1201)."""
        c.execute("SELECT plx_crypto_loaded()")
        c.execute("SET plx_aead.key_host = on; SET log_parameter_max_length = 0; "
                  "SET log_parameter_max_length_on_error = 0")
        return c

    def attach(self, c, pack: bytes) -> str:
        """The reader pack loaded as the door loads it; its reader named for the session (the
        reads here are autocommit statements)."""
        from operating.crypto import comms
        self.key_host(c)
        tag = cw.load_pack(c, pack, "test:reader")
        c.execute("SELECT set_config(%s, %s, false)", (comms.READER_SETTING, tag))
        return tag

    def reader(self, c):
        from operating.pg.ontology_reader import WordWindows
        ww = WordWindows(types.SimpleNamespace(_lock=threading.Lock(), _pg=c))
        ww.facts = {}
        return ww

    def test_readers_return_the_plain_rows_at_1_10_60(self):
        decl = (("email", "row.email", "email"), ("name", "row.name", "person_name"))
        for n in (1, 10, 60):
            self.rings = []
            with self.subTest(n=n), self.env(), \
                    mock.patch.object(cells, "declared", return_value=decl), \
                    psycopg.connect(self.dsn, autocommit=True) as c:
                rows = self.rows(n)
                # before: the plain table and today's read
                self.schema(c)
                self.load(c, rows, seal=False)
                if n >= 3:
                    c.execute("INSERT INTO ontology.packed_sources VALUES (3)")
                ww = self.reader(c)
                with mock.patch.dict(os.environ, {cells.SWITCH: "off"}):
                    want = {q: sorted(ww._read("value_text", q, 1, n, 1, n, False, None, None))
                            for q in QUERIES if not q.startswith("!")}
                    bounded = sorted(ww._read("value_text", "'example'", 2, 2, 1, n, False,
                                              None, [7, 9]))
                    every = sorted(ww._read("value_text", "'example'", 1, n, 1, n, False,
                                            None, None))
                # the queries reach the declared cells: most match, some only sealed ones
                self.assertGreater(sum(bool(v) for v in want.values()), len(want) // 2)
                self.assertTrue(any(r[1] in (7, 8) for v in want.values() for r in v))
                # after: the declared cells sealed, the words in the process
                self.schema(c)
                self.load(c, rows, seal=True)
                if n >= 3:
                    c.execute("INSERT INTO ontology.packed_sources VALUES (3)")
                self.assertEqual(c.execute("SELECT count(*) FROM ontology.value_cells WHERE "
                                           "value_enc IS NOT NULL").fetchone()[0], 2 * n)
                pack = self.pack()
                self.attach(c, pack)
                fake = Fake(cw.CellWords.build_from(c))
                with mock.patch("operating.sealed_search.service", return_value=fake):
                    # the index current with the data version read, and behind it: the same
                    for version in ("1", None):
                        ww = self.reader(c)
                        ww.version = version
                        for q, rows_want in want.items():
                            self.assertEqual(sorted(ww._read("value_text", q, 1, n, 1, n, False,
                                                             None, None)), rows_want, (q, version))
                        self.assertEqual(sorted(ww._read("value_text", "'example'", 2, 2, 1, n,
                                                         False, None, [7, 9])), bounded)
                    # the process rebuilt between the cut-off this reader kept and its answer:
                    # the read is made again on the answer's own cut-off
                    ww = self.reader(c)
                    ww.version = "1"
                    ww.facts["sealed_as_of"] = {**fake.words.as_of, "after": 0}
                    self.assertEqual(sorted(ww._read("value_text", "'example'", 1, n, 1, n,
                                                     False, None, None)), every)
                    # a delta replaces source 1 (its cells deleted) and moves the data version:
                    # the index is behind, so its keys are checked on the live table
                    c.execute("DELETE FROM ontology.value_cells WHERE src = 1")
                    c.execute("UPDATE ontology.dv SET v = 2")
                    ww = self.reader(c)
                    ww.version = 2
                    gone = ww._read("value_text", "'example'", 1, n, 1, n, False, None, None)
                    self.assertEqual(sorted(gone), [r for r in every if r[0] != 1])
                    # a source sealed after the build: found through the cut-off's recheck
                    late = [(n + 1, 7, 1, "late.comer@example.com", None)]
                    self.load(c, late, seal=True)
                    self.attach(c, self.pack())
                    ww = self.reader(c)
                    got = ww._read("value_text", "'comer':*", 1, n + 1, 1, n + 1, False, None,
                                   None)
                    self.assertEqual(got, [(n + 1, 7, 1)])
                    # a reader whose key pack cannot open that cell: refused, never dropped
                    rings, self.rings = self.rings, self.rings[:-1]
                    self.attach(c, self.pack())
                    self.rings = rings
                    with self.assertRaises(psycopg.Error):
                        self.reader(c)._read("value_text", "'comer':*", 1, n + 1, 1, n + 1,
                                             False, None, None)
                    self.attach(c, self.pack())
                    # the compatibility layer's fenced read: the same objects' cells
                    self.compat(c, n)
                    # an index built on another table is refused, never read as current
                    fake.words.as_of = {**fake.words.as_of, "table": 1}
                    ww = self.reader(c)
                    with self.assertRaises(cw.CellWordsError):
                        ww._read("value_text", "'anna'", 1, n + 1, 1, n + 1, False, None, None)

    def truth(self, c, q: str, n: int) -> list:
        """The oracle: every cell opened on the live table, matched by the index's function."""
        return sorted(c.execute(
            "SELECT c.src, c.field, c.kind FROM ontology.value_cells c WHERE c.value_num IS NULL "
            "AND c.kind IN (SELECT kind FROM ontology.value_kinds WHERE value_type IN ('text', "
            "'identifier', 'enum')) AND NOT EXISTS (SELECT 1 FROM ontology.packed_sources p "
            "WHERE p.src = c.src) AND c.src >= 1 AND c.src <= %s AND ontology.sq_words("
            "coalesce(c.value, " + cells.opened("c", opened_now=True) + ")) @@ %s::tsquery",
            (n, q)).fetchall())

    def test_delta_segments_keep_the_index_current_at_1_10_60(self):
        """With the cells log (the train's ``write_stamp.cells_log_sql``) the process follows
        the database (``delta.Follower``): after a delta that deletes a source, rewrites a
        sealed cell under its own key and seals a new source, a reader of the new data version
        makes the process catch up once and reads the current path (nothing opened in its
        statement), with exactly the oracle's rows; a process that did not catch up is read
        through the log (``rows_part`` marks) with the same rows; a restricted reader on the
        current path is not refused; a reader of the old version after the catch-up is exact
        too (the process ahead of it)."""
        from operating.pg import write_stamp
        from operating.sealed_search import delta
        decl = (("email", "row.email", "email"), ("name", "row.name", "person_name"))
        for n in (1, 10, 60):
            self.rings = []
            with self.subTest(n=n), self.env(), \
                    mock.patch.object(cells, "declared", return_value=decl), \
                    psycopg.connect(self.dsn, autocommit=True) as c:
                self.schema(c)
                for sql in write_stamp.cells_log_sql():
                    c.execute(sql)
                self.load(c, self.rows(n), seal=True)
                self.attach(c, self.pack())
                base = cw.CellWords.build_from(c)
                self.assertIn("snapshot", base.as_of)
                live = cw.LiveCellWords(base)
                index = types.SimpleNamespace(cell_words=live)
                follower = delta.Follower(
                    index, lambda: self.key_host(psycopg.connect(self.dsn, autocommit=True)),
                    pack=self.pack)
                self.addCleanup(lambda f=follower: f._conn is not None and f._conn.close())
                fake = Fake(live, follower)
                # the delta: source 1 replaced (its cells deleted), source 2's name rewritten
                # under its own key (a writer that keeps the source), source n+1 sealed new
                c.execute("DELETE FROM ontology.value_cells WHERE src = 1")
                c.execute("DELETE FROM ontology.value_sources WHERE src = 1")
                if n >= 2:
                    c.execute("DELETE FROM ontology.value_cells WHERE src = 2 AND field = 8")
                    with c.cursor() as cur:
                        w = cells.writer(cur)
                        self.rings.append(w.envelope.keyring)
                        cols = ("src", "field", "kind", "value", "value_num")
                        out = list(w.rows(cols, [(2, 8, 1, "rewritten zoë anna", None)]))
                        with cur.copy(f"COPY ontology.value_cells ({', '.join(w.columns(cols))})"
                                      " FROM STDIN") as cp:   # sealed first: no query in a COPY
                            for r in out:
                                cp.write_row(r)
                self.load(c, [(n + 1, 7, 1, "late.comer@example.com anna", None)], seal=True)
                c.execute("UPDATE ontology.dv SET v = 2")
                self.attach(c, self.pack())
                qs = ("'anna':*", "'comer'", "'zoe'", "'example' & 'com'", "'smith' | 'zoe'",
                      "'anna':* & !'annabel'")
                truth = {q: self.truth(c, q, n + 1) for q in qs}
                self.assertTrue(truth["'comer'"])
                # 1. a process that did not follow (another process's answer, frozen): the
                # log names what changed, read again in the reader's statement
                frozen = Fake(cw.LiveCellWords(base))
                with mock.patch("operating.sealed_search.service", return_value=frozen):
                    for q in qs:
                        ww = self.reader(c)
                        ww.version = 2
                        self.assertEqual(sorted(ww._read("value_text", q, 1, n + 1, 1, n + 1,
                                                         False, None, None)), truth[q],
                                         ("behind", q))
                # 2. the following process: one catch-up, then the current path
                with mock.patch("operating.sealed_search.service", return_value=fake), \
                        mock.patch.object(cw, "part_sql", wraps=cw.part_sql) as part:
                    for q in qs:
                        ww = self.reader(c)
                        ww.version = 2
                        ww.refresh = lambda ww=ww: ww.facts   # the version set above
                        self.assertEqual(sorted(ww._read("value_text", q, 1, n + 1, 1, n + 1,
                                                         False, None, None)), truth[q],
                                         ("current", q))
                    self.assertEqual(part.call_count, 0)   # current: nothing opened in SQL
                self.assertEqual(follower.status["catch_ups"], 1)
                self.assertEqual(live.as_of["version"], "2")
                self.assertEqual(live.parts, 2 if n >= 1 else 1)
                # 3. a restricted reader (its pack lacks the late cell's keys) on the current
                # path: the process holds the words, nothing of that cell is opened here
                rings, self.rings = self.rings, self.rings[:-1]
                self.attach(c, self.pack())
                self.rings = rings
                with mock.patch("operating.sealed_search.service", return_value=fake):
                    ww = self.reader(c)
                    ww.version = 2
                    self.assertEqual(sorted(ww._read("value_text", "'comer'", 1, n + 1, 1,
                                                     n + 1, False, None, None)), truth["'comer'"])
                self.attach(c, self.pack())
                # 4. a reader still on the old version (the process ahead of it): exact too
                with mock.patch("operating.sealed_search.service", return_value=fake):
                    ww = self.reader(c)
                    ww.version = 1
                    ww.refresh = lambda ww=ww: ww.facts
                    for q in qs:
                        self.assertEqual(sorted(ww._read("value_text", q, 1, n + 1, 1, n + 1,
                                                         False, None, None)), truth[q],
                                         ("old reader", q))
                follower._conn.close()
                follower._conn = None

    def compat(self, c, n: int) -> None:
        from operating.pg import sqlite_compat as sc
        sc.translate.cache_clear()
        text = sc.translate("SELECT f.rowid, f.src FROM value_text f WHERE value_text MATCH :w "
                            "ORDER BY f.rowid", words=True)
        params = cw.fill_fence(text, {"w": "'comer':*"})
        c.execute("SET search_path = ontology, public")
        got = c.execute(text, params).fetchall()
        c.execute("RESET search_path")
        sc.translate.cache_clear()
        self.assertEqual([r[1] for r in got], [n + 1])


if __name__ == "__main__":
    unittest.main()
