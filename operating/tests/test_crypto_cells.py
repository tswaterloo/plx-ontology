"""Personal value cells sealed at rest (operating/crypto/cells.py) at their boundaries: the
switch (off writes exactly as before, unknown fails closed, read/on refused while readers or
writers are pending), the writer (only the declared fields sealed, under the manifest's scope
and period, at 1/10/60 sources; a cell without a scope or with a numeric copy stops the write),
the batched open (every value back, one key read per key, a moved or broken value a typed
error in its place), and the delta writing a real layer sealed and opening back to the full
build's values."""
from __future__ import annotations

import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from operating.crypto import cells
from operating.crypto.errors import DecryptError, FormatError
from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

SCOPE_FN_DDL = ("CREATE SCHEMA IF NOT EXISTS crypto; CREATE OR REPLACE FUNCTION "
                "crypto.comms_scope(text) RETURNS text LANGUAGE sql IMMUTABLE AS "
                "$$ SELECT 'c' || left(md5($1), 24) $$")
FIELDS = (("email", "row.email", "email"), ("phone", "row.phone", "phone"))
# the sealed search process the sealed cells' words need (rehearsal: its pending list waived)
WORDS = {cells.WORD_SERVICE: "1", "PLX_SEALED_SEARCH_REHEARSAL": "1"}


def _load_cells_pack(c, reader: str, pack: bytes) -> str:
    """Load a cells key pack the way the door does (comms-fix-1201): the session marked as the
    key host (as test_comms_crypto.key_host does; on the box: the primary's own conf.d file),
    bind parameters never logged, the pack sent as a bind parameter, then the transaction names
    its reader so the pack opens (another reader's transaction opens nothing)."""
    from operating.crypto import comms
    c.execute("SELECT plx_crypto_loaded()")
    c.execute("SET plx_aead.key_host = on; SET log_parameter_max_length = 0; "
              "SET log_parameter_max_length_on_error = 0")
    c.commit()
    tag = comms.reader_tag(reader)
    comms._load(c, "plx_crypto_set_keys", pack, tag)
    c.execute("SELECT set_config(%s, %s, true)", (comms.READER_SETTING, tag))
    return tag


class Env:
    """The rehearsal keyring (dev KEKs in a temp file) and the switch, for one test."""

    def __init__(self, tmp: Path, switch: str = "on"):
        self.vars = {"PLX_CRYPTO_LOCAL_DEV": "1", "PLX_CRYPTO_DEV_KEYFILE": str(tmp / "keks.json"),
                     cells.KEYRING_ENV: "rehearsal", cells.SWITCH: switch, **WORDS}

    def __enter__(self):
        self.patch = mock.patch.dict(os.environ, self.vars)
        self.patch.start()
        self.pending = [mock.patch.object(cells, "PENDING_READERS", ()),
                        mock.patch.object(cells, "PENDING_WRITERS", ())]
        for p in self.pending:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.pending:
            p.stop()
        self.patch.stop()


class SwitchTest(unittest.TestCase):
    def test_off_unknown_and_pending(self):
        from operating.pg import ontology_delta
        self.assertEqual(ontology_delta.CELLS_SWITCH, cells.SWITCH)
        poison = mock.Mock(execute=mock.Mock(side_effect=AssertionError("queried when off")))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(cells.SWITCH, None)
            self.assertIsNone(ontology_delta._cell_sealer(poison))
        for off in ("", "off", "0", " OFF "):
            with self.subTest(off=off):
                self.assertIsNone(cells.writer(poison, {cells.SWITCH: off}))
        for bad in ("yes", "true", "seal", "2"):
            with self.subTest(bad=bad), self.assertRaises(cells.CellsConfigError):
                cells.writer(poison, {cells.SWITCH: bad})
        # both censuses are empty (readers since wordtok, writers since the data-protection
        # train): what still refuses is the sealed search process
        self.assertEqual(cells.PENDING_READERS, ())
        self.assertEqual(cells.PENDING_WRITERS, ())
        for on in ("read", "on"):
            # without the sealed search process the sealed cells' words have no reader
            with self.subTest(on=on), self.assertRaises(cells.CellsConfigError):
                cells.writer(poison, {cells.SWITCH: on, cells.KEYRING_ENV: "rehearsal"})
            # nor while that process may not serve live reads (its own pending list)
            with self.subTest(on=on, live=True), self.assertRaises(cells.CellsConfigError):
                cells.ready({cells.SWITCH: on, cells.WORD_SERVICE: "1"})
        self.assertEqual(cells.ready({cells.SWITCH: "read", **WORDS}), "read")
        self.assertIsNone(cells.writer(poison, {cells.SWITCH: "read", **WORDS}))
        with mock.patch.object(cells, "PENDING_WRITERS", ("a writer",)), \
                self.assertRaises(cells.CellsConfigError):   # a writer pending
            cells.ready({cells.SWITCH: "on", **WORDS})
        with self.assertRaises(cells.CellsConfigError):   # no keyring named
            cells.writer(poison, {cells.SWITCH: "on", **WORDS})

    def test_the_manifest_declares_the_selection(self):
        got = cells.declared()
        self.assertGreaterEqual(len(got), 40)
        self.assertTrue({k for _, _, k in got} <= {"email", "phone", "person_name", "address", "text"})
        props = {p for p, _, _ in got}
        # recipients, attendees and previews are in; amounts, dates and statuses are not
        self.assertTrue({"to_addresses", "cc_addresses", "attendees", "body_preview"} <= props)
        self.assertFalse(props & {"amount", "status", "doc_date", "currency", "transdesc"})


@unittest.skipIf(psycopg is None, "no psycopg")
class WriterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="plx-cells-"))
        cls.db, cls.dsn = pg_testdb.create_db()
        server = {k: os.environ[v] for k, v in (("host", "PGHOST"), ("port", "PGPORT")) if os.environ.get(v)}
        cls.dsn = psycopg.conninfo.make_conninfo(cls.dsn, **server)

    @classmethod
    def tearDownClass(cls) -> None:
        pg_testdb.drop_db(cls.db)
        shutil.rmtree(cls.tmp)

    def setUp(self) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA IF EXISTS ontology CASCADE")
            conn.execute("CREATE SCHEMA ontology")
            conn.execute(SCOPE_FN_DDL)
            conn.execute("CREATE TABLE ontology.objects (object_id text PRIMARY KEY, audience_key text NOT NULL, "
                         "first_recorded_at text NOT NULL)")
            conn.execute("CREATE TABLE ontology.object_versions (ver bigint PRIMARY KEY, object_id text NOT NULL)")
            conn.execute("CREATE TABLE ontology.value_sources (src bigint PRIMARY KEY, ver bigint NOT NULL)")
            conn.execute("CREATE TABLE ontology.value_fields (field int PRIMARY KEY, property text, field_path text)")
            conn.execute("CREATE TABLE ontology.value_cells (src bigint, field int, kind int, value text, "
                         "value_num numeric, value_enc bytea, PRIMARY KEY (src, field))")
            conn.execute("INSERT INTO ontology.value_fields VALUES (7, 'email', 'row.email'), "
                         "(8, 'phone', 'row.phone'), (9, 'amount', 'row.amount'), (10, 'status', 'row.status')")
        self.decl = mock.patch.object(cells, "declared", return_value=FIELDS)
        self.decl.start()
        self.addCleanup(self.decl.stop)

    def objects(self, n: int, start: int = 1) -> list[tuple]:
        """n sources over 3 audiences, each with an email, a phone, an amount and a status."""
        rows = []
        with psycopg.connect(self.dsn) as conn:
            for i in range(start, start + n):
                conn.execute("INSERT INTO ontology.objects VALUES (%s, %s, %s)",
                             (f"o{i}", f"mail:box{i % 3}", f"2026-{1 + i % 11:02d}-03T00:00:00Z"))
                conn.execute("INSERT INTO ontology.object_versions VALUES (%s, %s)", (i, f"o{i}"))
                conn.execute("INSERT INTO ontology.value_sources VALUES (%s, %s)", (i, i))
                rows += [(i, 7, 1, f"person{i}@example.com", None), (i, 8, 1, f"+1 416 555 {i:04d}", None),
                         (i, 9, 2, f"{i}.25", i + 0.25), (i, 10, 3, "OPEN", None)]
        return rows

    def write(self, rows: list[tuple]) -> dict:
        cols = ("src", "field", "kind", "value", "value_num")
        with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
            sealer = cells.writer(cur)
            out = sealer.rows(cols, rows)
            with cur.copy(f"COPY ontology.value_cells ({', '.join(sealer.columns(cols))}) FROM STDIN") as copy:
                for row in out:
                    copy.write_row(row)
            conn.commit()
            return {"sealed": sealer.sealed, "keyring": sealer.envelope.keyring}

    def test_declared_cells_sealed_and_opened_back_at_1_10_60(self):
        for n in (1, 10, 60):
            with self.subTest(n=n), Env(self.tmp):
                self.setUp()
                rows = self.objects(n)
                got = self.write(rows)
                self.assertEqual(got["sealed"], 2 * n)
                with psycopg.connect(self.dsn) as conn:
                    stored = conn.execute("SELECT src, field, kind, value, value_num, value_enc FROM "
                                          "ontology.value_cells ORDER BY 1, 2").fetchall()
                    raw = b"".join(bytes(r[5]) for r in stored if r[5] is not None)
                self.assertEqual(len(stored), 4 * n)
                self.assertNotIn(b"example.com", raw)
                self.assertNotIn(b"555", raw)
                sealed = [(r[0], r[1], r[5]) for r in stored if r[5] is not None]
                self.assertTrue(all(r[3] is None for r in stored if r[5] is not None))
                # business cells untouched: the amount and its number, the status
                plain = {(r[0], r[1]): (r[2], r[3], r[4]) for r in stored if r[1] in (9, 10)}
                want = {(r[0], r[1]): (r[2], r[3], r[4]) for r in rows if r[1] in (9, 10)}
                self.assertEqual({k: (v[0], v[1], float(v[2]) if v[2] is not None else None)
                                  for k, v in plain.items()},
                                 {k: (v[0], v[1], v[2]) for k, v in want.items()})
                reads = {"n": 0}
                keyring = got["keyring"]
                real = keyring.read_key

                def counted(dek_id):
                    reads["n"] += 1
                    return real(dek_id)
                with mock.patch.object(keyring, "read_key", side_effect=counted):
                    opened = cells.open_cells(keyring, sealed)
                self.assertEqual({(o.src, o.field): o.value for o in opened},
                                 {(r[0], r[1]): r[3] for r in rows if r[1] in (7, 8)})
                self.assertTrue(all(o.error is None for o in opened))
                # one data key per (audience scope, month): at most 3 x 11 here, never one per cell
                self.assertLessEqual(reads["n"], 2 * len(sealed))
                self.assertLessEqual(len({bytes(b)[2:18] for _, _, b in sealed}), 33)

    def test_moved_broken_and_unscoped_cells_fail_typed(self):
        with Env(self.tmp):
            rows = self.objects(3)
            got = self.write(rows)
            with psycopg.connect(self.dsn) as conn:
                blob = bytes(conn.execute("SELECT value_enc FROM ontology.value_cells WHERE src = 1 "
                                          "AND field = 7").fetchone()[0])
            opened = cells.open_cells(got["keyring"], [(1, 7, blob), (2, 7, blob), (1, 7, b"x" * 50),
                                                        (1, 7, blob[:-1] + bytes([blob[-1] ^ 1]))])
            self.assertEqual(opened[0].value, "person1@example.com")
            self.assertIsInstance(opened[1].error, DecryptError)      # another cell's row key
            self.assertIsInstance(opened[2].error, FormatError)
            self.assertIsInstance(opened[3].error, DecryptError)      # a flipped bit
            self.assertTrue(all(o.value is None for o in opened[1:]))
            cols = ("src", "field", "kind", "value", "value_num")
            with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
                sealer = cells.writer(cur)
                with self.assertRaises(cells.CellsWriteError):          # no object: no scope
                    sealer.rows(cols, [(999, 7, 1, "nobody@example.com", None)])
                with self.assertRaises(cells.CellsWriteError):          # a numeric copy would leak it
                    sealer.rows(cols, [(1, 8, 1, "4165550001", 4165550001)])
                self.assertEqual(sealer.rows(cols, [(1, 7, 1, None, None)]),
                                 [(1, 7, 1, None, None, None)])          # nothing to seal


@unittest.skipIf(psycopg is None, "no psycopg")
class DeltaWritesSealedTest(unittest.TestCase):
    """A real layer (ontology/tests/test_delta.py's fixture) applied with the switch on: the
    declared field's cells of the layer are sealed and open back to the full build's values;
    every other cell is the full build's, as with the switch off."""

    def test_a_layer_writes_the_declared_cells_sealed(self):
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1, T2
        from operating.pg import ontology_delta, ontology_load
        from operating.tests.test_pg_ontology_delta import MIGRATIONS
        tmp = Path(tempfile.mkdtemp(prefix="plx-cells-delta-"))
        self.addCleanup(shutil.rmtree, tmp)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        report = fixture.cycle(base)
        results = {}
        with Env(tmp, "on"):
            from operating.crypto import convert
            keyring = convert.load_keyring("rehearsal")   # data keys in this process's memory
        for switch in ("off", "on"):
            name, dsn = pg_testdb.create_db()
            self.addCleanup(pg_testdb.drop_db, name)
            with psycopg.connect(dsn, autocommit=True) as pg:
                for migration in MIGRATIONS:
                    pg.execute(migration.read_text(encoding="utf-8"))
            ontology_load.load(base, dsn, workers=1, replace=True, log=io.StringIO())
            with psycopg.connect(dsn, autocommit=True) as pg:
                pg.execute(SCOPE_FN_DDL)
                pg.execute("ALTER TABLE ontology.value_cells ADD COLUMN value_enc bytea")
                declared = tuple((p, f, "text") for p, f in pg.execute(
                    "SELECT property, field_path FROM ontology.value_fields WHERE property = 'status'"))
            self.assertTrue(declared)
            with Env(tmp, switch), mock.patch.object(cells, "declared", return_value=declared), \
                    mock.patch.object(cells, "_keyring", return_value=keyring):
                applied = ontology_delta.apply_layer(report["store"], dsn)
            self.assertTrue(applied["applied"], applied)
            with psycopg.connect(dsn) as pg:
                results[switch] = (applied, pg.execute(
                    "SELECT c.src, c.field, c.kind, c.value, c.value_num, c.value_enc, f.property FROM "
                    "ontology.value_cells c JOIN ontology.value_fields f ON f.field = c.field "
                    "ORDER BY 1, 2").fetchall(), declared)
        off_applied, off_rows, _ = results["off"]
        on_applied, on_rows, declared = results["on"]
        self.assertNotIn("sealed.value_cells", off_applied)
        self.assertTrue(all(r[5] is None for r in off_rows))
        self.assertGreater(on_applied["sealed.value_cells"], 0)
        sealed = [r for r in on_rows if r[5] is not None]
        self.assertEqual(len(sealed), on_applied["sealed.value_cells"])
        self.assertTrue(all(r[6] == "status" and r[3] is None for r in sealed))
        opened = cells.open_cells(keyring, [(r[0], r[1], r[5]) for r in sealed])
        self.assertTrue(all(o.error is None for o in opened))
        on_view = {(r[0], r[1]): (r[2], r[3], r[4]) for r in on_rows}
        for o in opened:
            kind, _, num = on_view[(o.src, o.field)]
            on_view[(o.src, o.field)] = (kind, o.value, num)
        self.assertEqual(on_view, {(r[0], r[1]): (r[2], r[3], r[4]) for r in off_rows})



class ReaderSqlTest(unittest.TestCase):
    """Readers' SQL: off, exactly today's text; reading, every FROM/JOIN of value_cells opened,
    whatever its alias; the word index and other tables untouched."""

    QUERIES = (
        "SELECT v.object_id, c.value FROM object_versions v JOIN value_sources s ON s.ver = "
        "v.rowid JOIN value_cells c ON c.src = s.src WHERE c.field = ?",
        "SELECT count(*) FROM value_cells WHERE field = 3",
        "SELECT c.value FROM value_cells c INDEXED BY value_cells_by_field WHERE c.src = :s",
        "SELECT x.value FROM value_sources s CROSS JOIN value_cells AS x ON x.src = s.src",
    )

    def test_off_is_todays_sql_and_reading_opens_every_cell_read(self):
        from operating.pg import sqlite_compat as sc
        for q in self.QUERIES:
            sc.translate.cache_clear()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop(cells.SWITCH, None)
                off = sc.translate(q)
            sc.translate.cache_clear()
            with mock.patch.dict(os.environ, {cells.SWITCH: "off"}):
                self.assertEqual(sc.translate(q), off)
            sc.translate.cache_clear()
            with mock.patch.dict(os.environ, {cells.SWITCH: "read", **WORDS}):
                on = sc.translate(q)
            sc.translate.cache_clear()
            self.assertNotIn("value_cells c_", off)
            self.assertIn("plx_open_cell(c_.value_enc, 'ontology.value_cells', 'value_enc', "
                          "c_.src, c_.field)", on)
            self.assertEqual(on.count("FROM ontology.value_cells c_"), 1)
        self.assertEqual(cells.relation(environ={cells.SWITCH: "off"}), "ontology.value_cells")
        self.assertEqual(cells.relation("value_cells", {cells.SWITCH: "off"}), "value_cells")
        from operating.pg import people_reindex, people_scope
        os.environ.pop(cells.SWITCH, None)
        self.assertIn("JOIN ontology.value_cells c ON", people_reindex._values_sql())
        self.assertIn("JOIN ontology.value_cells c ON", people_scope._cells_pg())
        # read per call, never frozen at import: the same function opens once the switch reads
        with mock.patch.dict(os.environ, {cells.SWITCH: "read", **WORDS}):
            self.assertIn("plx_open_cell", people_reindex._values_sql())
            self.assertIn("plx_open_cell", people_scope._cells_pg())
            self.assertIn("plx_open_cell", sc.translate(self.QUERIES[1]))   # no cache_clear
        self.assertNotIn("plx_open_cell", sc.translate(self.QUERIES[1]))

    def test_reading_is_refused_while_the_census_is_not_empty(self):
        """relation, opened and the compat translation refuse (never read NULL silently)
        while the sealed cells' words have no reader (the sealed search process off); the
        backfill refuses outside a rehearsal while writers are pending."""
        from operating.pg import sqlite_compat as sc
        self.assertTrue(cells.census())
        with mock.patch.dict(os.environ, {cells.SWITCH: "read"}):
            for call in (lambda: cells.relation(), lambda: cells.opened("c"),
                         lambda: sc.translate(self.QUERIES[1])):
                with self.assertRaises(cells.CellsConfigError):
                    call()
        import contextlib
        import io as _io
        from tools import crypto_convert
        for step in crypto_convert.SEALING_STEPS:
            out = _io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = crypto_convert.main([step, "--table", "ontology.value_cells", "--dsn",
                                          "host=/nonexistent dbname=x", "--approved-by", "t"])
            self.assertEqual(rc, 2)
            self.assertIn("cannot handle sealed rows yet", out.getvalue())


@unittest.skipIf(psycopg is None, "no psycopg")
class InDatabaseOpenTest(unittest.TestCase):
    _schema = WriterTest.setUp
    objects = WriterTest.objects
    write = WriterTest.write
    """plx_open_cell (deploy/pg/plx_aead) opens what the Python writer sealed, with the row key
    made in C from (src, field); the swap's view and ``relation`` read the same values as the
    plain table; another cell's value, a broken value and a session without keys raise."""

    @classmethod
    def setUpClass(cls):
        from operating.tests.test_comms_crypto import _pg_config, build_extension, extension_sql
        if not _pg_config():
            raise unittest.SkipTest("needs gcc and the Postgres server headers (run on a Spark)")
        cls.tmp = Path(tempfile.mkdtemp(prefix="plx-cells-ext-"))
        cls.so = build_extension(cls.tmp)
        cls.db, cls.dsn = pg_testdb.create_db()
        with psycopg.connect(cls.dsn, autocommit=True) as a:
            a.execute(extension_sql(cls.so))

    @classmethod
    def tearDownClass(cls):
        pg_testdb.drop_db(cls.db)
        shutil.rmtree(cls.tmp)

    def test_opened_in_the_database_at_1_10_60(self):
        from operating.crypto import comms
        from operating.crypto.classes import DataClass
        mig = Path(__file__).resolve().parents[1] / "pg" / "migrations"
        for n in (1, 10, 60):
            with self.subTest(n=n), Env(self.tmp):
                self._schema()   # the small ontology schema, its scope function
                with psycopg.connect(self.dsn, autocommit=True) as a:
                    a.execute("CREATE TABLE IF NOT EXISTS ontology.value_kinds (kind int PRIMARY KEY, "
                              "value_type text, unit text, quantity_role text, tax_basis text, "
                              "parser text, authority_rank int, markings text)")
                    a.execute("INSERT INTO ontology.value_kinds (kind, value_type, parser, markings) VALUES "
                              "(1, 'text', 'as_is', '[]'), (2, 'money', 'decimal_text', '[]'), "
                              "(3, 'enum', 'as_is', '[]')")
                    for col in ("l1_handle", "digest", "lineage", "markings", "recorded_at", "superseded_at"):
                        a.execute(f"ALTER TABLE ontology.object_versions ADD COLUMN {col} text")
                    for col in ("binding_id", "digest", "lineage", "recorded_at", "superseded_at"):
                        a.execute(f"ALTER TABLE ontology.value_sources ADD COLUMN {col} text")
                    a.execute("ALTER TABLE ontology.value_cells ADD COLUMN currency text, "
                              "ADD COLUMN currency_citation text")
                    a.execute("CREATE TABLE ontology.packed_sources (src bigint PRIMARY KEY)")
                    a.execute("CREATE FUNCTION ontology.sq_words(t text) RETURNS tsvector LANGUAGE sql "
                              "IMMUTABLE AS $$ SELECT to_tsvector('simple', t) $$")
                    a.execute("CREATE VIEW ontology.value_field_order AS SELECT f.field, (row_number() "
                              "OVER (ORDER BY f.property, f.field_path, f.field))::bigint AS ord "
                              "FROM ontology.value_fields f")
                rows = self.objects(n)
                got = self.write(rows)
                with psycopg.connect(self.dsn, autocommit=True) as a:
                    a.execute((Path(cells.__file__).parents[2] / cells.VIEWS_SQL).read_text())
                keyring = got["keyring"]
                recs = list(keyring.store.records(DataClass.COMMS))
                keys = keyring.read_keys([r.dek_id for r in recs])
                pack = b"".join(r.dek_id + keys[r.dek_id]._raw + r.scope.encode() for r in recs)
                want = {(r[0], r[1]): r[3] for r in rows}
                with psycopg.connect(self.dsn) as c:
                    with self.assertRaises(psycopg.Error):   # no keys in this session: refused
                        c.execute("SELECT value FROM ontology.object_values_typed WHERE field = 7").fetchall()
                    c.rollback()
                    _load_cells_pack(c, "owner", pack)
                    view = {(r[0], r[1]): r[2] for r in c.execute(
                        "SELECT src, field, value FROM ontology.object_values_typed")}
                    rel = {(r[0], r[1]): r[2] for r in c.execute(
                        f"SELECT c.src, c.field, c.value FROM {cells.relation(environ={cells.SWITCH: 'read', **WORDS})} c")}
                    self.assertEqual(view, want)
                    self.assertEqual(rel, want)
                    blob = c.execute("SELECT value_enc FROM ontology.value_cells WHERE src = %s AND field = 7",
                                     (rows[0][0],)).fetchone()[0]
                    with self.assertRaises(psycopg.Error):   # another cell's row key
                        c.execute("SELECT plx_open_cell(%s, 'ontology.value_cells', 'value_enc', %s, 8)",
                                  (blob, rows[0][0])).fetchone()
                    c.rollback()
                    _load_cells_pack(c, "owner2", pack)
                    with self.assertRaises(psycopg.Error):   # a flipped bit
                        c.execute("SELECT plx_open_cell(%s, 'ontology.value_cells', 'value_enc', %s, 7)",
                                  (bytes(blob)[:-1] + bytes([bytes(blob)[-1] ^ 1]), rows[0][0])).fetchone()
                    c.rollback()
                    # the words of a sealed cell are not in the word view (the open decision)
                    _load_cells_pack(c, "owner3", pack)
                    self.assertEqual(c.execute("SELECT count(*) FROM ontology.value_words WHERE field IN "
                                               "(7, 8)").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
