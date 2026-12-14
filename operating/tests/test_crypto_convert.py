"""Converting existing rows to ciphertext (operating/crypto/convert.py) on a real Postgres:
every row ends up once in the converted table and opens back to its value; the rows written
while the copy ran are in it too; a stopped run resumes without duplicates; the swap keeps
views (through the spec's views_sql), grants, the sequence and the primary key; the plain
table is gone only after ``finish``; a rollback before or after the swap gives back the plain
table with every row written meanwhile; anything the tool does not understand stops it before
it writes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest import mock

from operating.crypto import DataClass, Envelope, Field, KeyRing, MemoryKeyStore
from operating.crypto.envelope import ENVELOPE_V1, ENVELOPE_V2, AccessLabel
from operating.crypto.errors import DecryptError, LabelError
from operating.crypto.local import LocalDevProvider
from operating.tests import pg_testdb

try:
    import psycopg
    from operating.crypto import convert
except ImportError:  # pragma: no cover
    psycopg = None

KEYRING: KeyRing | None = None
READER = "plx_conv_test_reader"
# the row's access label, as the crypto service's door reads it (bound into every v2 envelope)
LABEL = {"access_class": "access_class", "handle": "handle"}


@unittest.skipIf(psycopg is None, "no psycopg")
class ConvertTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        global KEYRING
        cls.tmp = Path(tempfile.mkdtemp(prefix="plx-convert-"))
        cls.env = mock.patch.dict(os.environ, {"PLX_CRYPTO_LOCAL_DEV": "1",
                                               "PLX_BACKUP_DIR": str(cls.tmp)})
        cls.env.start()
        key_file = LocalDevProvider.create_key_file(cls.tmp / "keks.json", ["comms-kek", "identity-kek"])
        KEYRING = KeyRing(MemoryKeyStore(), LocalDevProvider(key_file),
                          {DataClass.COMMS: "comms-kek", DataClass.IDENTITY: "identity-kek"})
        cls.db, cls.dsn = pg_testdb.create_db()
        server = {k: os.environ[v] for k, v in (("host", "PGHOST"), ("port", "PGPORT")) if os.environ.get(v)}
        cls.dsn = psycopg.conninfo.make_conninfo(cls.dsn, **server)
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (READER,)).fetchone():
                conn.execute(f"CREATE ROLE {READER} NOLOGIN")
        cls.envelope = Envelope(KEYRING)

    @classmethod
    def tearDownClass(cls) -> None:
        pg_testdb.drop_db(cls.db)
        cls.env.stop()
        shutil.rmtree(cls.tmp)

    def restore_tested(self, conn, ok: bool = True, hours: float = 1.0,
                       without: tuple = ()) -> None:
        """The restore-test record of a backup taken ``hours`` from now holding every table
        of the test's schema and the key table (``plx_backup.record_restore_test``'s shape)."""
        tables = [f"conv.{r[0]}" for r in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'conv'")]
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() + hours * 3600))
        (self.tmp / "restore-test.json").write_text(json.dumps({
            "schema": "plx-restore-test/v1", "ok": ok, "stamp": stamp,
            "restored_tables": [t for t in tables + ["crypto_svc.data_keys"] if t not in without]}))

    def setUp(self) -> None:
        (self.tmp / "restore-test.json").unlink(missing_ok=True)
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA IF EXISTS conv CASCADE")
            conn.execute("DROP SCHEMA IF EXISTS crypto CASCADE")
            conn.execute("CREATE SCHEMA conv")
            conn.execute("CREATE TABLE conv.mail (id bigserial PRIMARY KEY, mbx text NOT NULL, "
                         "sent date NOT NULL, subject text, body jsonb, n int, access_class int, handle text)")
            conn.execute("CREATE INDEX mail_n ON conv.mail (n)")
            conn.execute("CREATE INDEX mail_subject ON conv.mail (subject)")
            conn.execute("CREATE VIEW conv.mail_v AS SELECT id, mbx, subject FROM conv.mail")
            conn.execute(f"GRANT USAGE ON SCHEMA conv TO {READER}")
            conn.execute(f"GRANT SELECT ON conv.mail, conv.mail_v TO {READER}")
        self.views_sql = self.tmp / "views.sql"
        self.views_sql.write_text(
            "DROP VIEW conv.mail_v; CREATE VIEW conv.mail_v AS SELECT id, mbx, subject_enc FROM conv.mail; "
            f"GRANT SELECT ON conv.mail_v TO {READER};")
        self.spec = convert.load_spec({
            "table": "conv.mail", "key": "id", "parts": 4, "workers": 3, "min_free_gb": 0,
            "views_sql": str(self.views_sql), "drop_indexes": [], "label": LABEL,
            "columns": [
                {"source": "subject", "target": "subject_enc", "class": "comms",
                 "scope_sql": "mbx", "period_sql": "to_char(sent, 'YYYY-MM')"},
                {"source": "body", "target": "body_enc", "class": "comms",
                 "scope_sql": "mbx", "period_sql": "to_char(sent, 'YYYY-MM')"}]})

    def conn(self):
        return psycopg.connect(self.dsn)

    def insert(self, n: int, start: int = 0) -> None:
        with self.conn() as conn:
            for i in range(start, start + n):
                conn.execute("INSERT INTO conv.mail (mbx, sent, subject, body, n, access_class, handle) "
                             "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                             (f"mbx-{i % 3}", f"2026-{1 + i % 11:02d}-15",
                              None if i % 7 == 6 else f"Subject {i} from person{i}@example.com",
                              json.dumps({"text": f"body {i}", "to": [f"p{i}@example.com"]}), i,
                              None if i % 9 == 8 else i % 4, None if i % 5 == 4 else f"h{i}"))

    def plain_rows(self, table: str = "mail") -> dict[str, tuple]:
        with self.conn() as conn:
            return {str(r[0]): (r[1], r[2], json.dumps(r[3], sort_keys=True) if r[3] is not None else None)
                    for r in conn.execute(f"SELECT id, mbx, subject, body FROM conv.{table}")}

    def opened_rows(self) -> dict[str, tuple]:
        out = {}
        with self.conn() as conn:
            for k, mbx, subject, body, ac, handle in conn.execute(
                    "SELECT id::text, mbx, subject_enc, body_enc, access_class, handle FROM conv.mail"):
                get = lambda col, blob: None if blob is None else self.envelope.open(
                    Field(DataClass.COMMS, "conv.mail", col, mbx), k, bytes(blob),
                    AccessLabel(ac, handle)).decode()
                b = get("body_enc", body)
                out[k] = (mbx, get("subject_enc", subject),
                          json.dumps(json.loads(b), sort_keys=True) if b is not None else None)
        return out

    def convert_all(self, **run_kw) -> dict:
        with self.conn() as conn:
            convert.prepare(conn, self.spec)
        out = convert.run(self.dsn, self.spec, KEYRING, read_lag=lambda: 0, log=lambda m: None, **run_kw)
        with self.conn() as conn:
            convert.build_indexes(conn, self.spec)
            convert.swap(conn, self.spec, self.envelope)
        return out

    def test_every_row_once_opens_back_at_1_10_60(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.insert(n)
                before = self.plain_rows()
                out = self.convert_all()
                self.assertEqual((out["rows"], out["parts_left"], out["stopped"]), (n, 0, None))
                self.assertEqual(self.opened_rows(), before)
                with self.conn() as conn:
                    cols = {r[0] for r in conn.execute(
                        "SELECT attname FROM pg_attribute WHERE attrelid = 'conv.mail'::regclass AND attnum > 0 "
                        "AND NOT attisdropped")}
                    self.assertFalse({"subject", "body"} & cols)
                    raw = b"".join(bytes(r[0]) for r in conn.execute(
                        "SELECT subject_enc FROM conv.mail WHERE subject_enc IS NOT NULL"))
                    self.assertNotIn(b"example.com", raw)
                    # the view reads the converted table, the reader keeps its grants
                    conn.execute(f"SET ROLE {READER}")
                    self.assertEqual(conn.execute("SELECT count(*) FROM conv.mail_v").fetchone()[0], n)
                    conn.execute("RESET ROLE")
                    self.assertEqual(conn.execute("SELECT count(*) FROM conv.mail__plain").fetchone()[0], n)
                    # the plaintext goes only after a restore test of a later backup passed
                    for record in (None, {"ok": False}, {"hours": -1},
                                   {"without": ("crypto_svc.data_keys",)},
                                   {"without": ("conv.mail",)}):
                        if record is not None:
                            self.restore_tested(conn, **record)
                        with self.assertRaises(convert.ConvertError, msg=str(record)):
                            convert.finish(conn, self.spec)
                        conn.rollback()
                    self.restore_tested(conn)
                    done = convert.finish(conn, self.spec)
                    self.assertGreater(done["plain_bytes_dropped"], 0)
                    self.assertIsNone(conn.execute("SELECT to_regclass('conv.mail__plain')").fetchone()[0])
                    idx = {r[0] for r in conn.execute(
                        "SELECT indexname FROM pg_indexes WHERE schemaname = 'conv' AND tablename = 'mail'")}
                    self.assertEqual(idx, {"mail_pkey", "mail_n"})   # the subject index went with it
                    pk = conn.execute("SELECT count(*) FROM pg_constraint WHERE conrelid = 'conv.mail'::regclass "
                                      "AND contype = 'p'").fetchone()[0]
                    self.assertEqual(pk, 1)
                    # the sequence survived the drop of the old table: new rows get new ids
                    conn.execute("INSERT INTO conv.mail (mbx, sent, n) VALUES ('mbx-0', '2026-11-30', 999)")
                    conn.commit()

    def test_resume_and_writes_during_the_copy(self):
        self.insert(40)
        with self.conn() as conn:
            convert.prepare(conn, self.spec)
        first = convert.run(self.dsn, self.spec, KEYRING, max_parts=2, read_lag=lambda: 0, log=lambda m: None)
        self.assertEqual((first["parts_done"], first["parts_left"]), (2, 2))
        with self.conn() as conn:   # the app keeps writing meanwhile
            conn.execute("UPDATE conv.mail SET subject = 'changed after copy' WHERE id = 1")
            conn.execute("DELETE FROM conv.mail WHERE id = 2")
            conn.commit()
        self.insert(5, start=100)
        second = convert.run(self.dsn, self.spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        self.assertEqual(second["parts_left"], 0)
        with self.conn() as conn:
            convert.build_indexes(conn, self.spec)
            conn.execute("UPDATE conv.mail SET subject = 'changed before swap' WHERE id = 3")
            conn.commit()
            before = self.plain_rows()
            convert.swap(conn, self.spec, self.envelope)
        after = self.opened_rows()
        self.assertEqual(after, before)
        self.assertEqual(after["1"][1], "changed after copy")
        self.assertEqual(after["3"][1], "changed before swap")
        self.assertNotIn("2", after)
        self.assertEqual(len(after), 44)

    def test_rollback_before_and_after_the_swap(self):
        self.insert(12)
        before = self.plain_rows()
        with self.conn() as conn:
            convert.prepare(conn, self.spec)
        convert.run(self.dsn, self.spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        with self.conn() as conn:
            self.assertEqual(convert.rollback(conn, self.spec, self.envelope), "prepared")
            self.assertIsNone(conn.execute("SELECT to_regclass('conv.mail__enc')").fetchone()[0])
            self.assertEqual(conn.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid = "
                                          "'conv.mail'::regclass AND NOT tgisinternal").fetchone()[0], 0)
        self.assertEqual(self.plain_rows(), before)
        self.convert_all()
        with self.conn() as conn:   # written to the converted table after the swap
            # a writer that seals binds the row's label (as capture does)
            sealed = self.envelope.seal(Field(DataClass.COMMS, "conv.mail", "subject_enc", "mbx-1"),
                                        "500", "written after the swap", "2026-11",
                                        AccessLabel(2, "h500"))
            conn.execute("INSERT INTO conv.mail (id, mbx, sent, subject_enc, n, access_class, handle) "
                         "VALUES (500, 'mbx-1', '2026-11-30', %s, 500, 2, 'h500')", (sealed,))
            conn.execute("DELETE FROM conv.mail WHERE id = 4")
            conn.commit()
            self.assertEqual(convert.rollback(conn, self.spec, self.envelope), "swapped")
        back = self.plain_rows()
        self.assertEqual(back["500"][1], "written after the swap")
        self.assertNotIn("4", back)
        self.assertEqual(len(back), 12)
        with self.conn() as conn:
            conn.execute(f"SET ROLE {READER}")
            self.assertEqual(conn.execute("SELECT subject FROM conv.mail_v WHERE id = 500").fetchone()[0],
                             "written after the swap")

    def test_unknown_or_unsafe_input_stops_before_writing(self):
        base = {"table": "conv.mail", "key": "id", "label": LABEL,
                "columns": [{"source": "subject", "target": "subject_enc", "class": "comms",
                             "scope_sql": "mbx", "period_sql": "'2026-11'"}]}
        bad = {"unknown field": {**base, "compress": True},
               "unknown class": {**base, "columns": [{**base["columns"][0], "class": "secret"}]},
               "backup class": {**base, "columns": [{**base["columns"][0], "class": "backup"}]},
               "no scope": {**base, "columns": [{**base["columns"][0], "scope_sql": ""}]},
               "bad table": {**base, "table": "conv.mail; drop"},
               "keyring by import path": {**base, "keyring": "os:system"},
               "no label said": {k: v for k, v in base.items() if k != "label"},
               "label without class": {**base, "label": {"handle": "handle"}},
               "label unknown field": {**base, "label": {**LABEL, "scope": "mbx"}},
               "label as text": {**base, "label": "access_class"}}
        for name, raw in bad.items():
            with self.assertRaises(convert.ConvertError, msg=name):
                convert.load_spec(raw)
        with self.conn() as conn:
            with self.assertRaises(convert.ConvertError):     # a dependent view, no views_sql
                convert.prepare(conn, convert.load_spec(base))
            conn.rollback()
            with self.assertRaises(convert.ConvertError):
                convert.check(conn, convert.load_spec({**base, "columns": [
                    {**base["columns"][0], "source": "nope"}]}))
            conn.rollback()
            conn.execute("CREATE TABLE conv.parted (id int PRIMARY KEY, t text) PARTITION BY RANGE (id)")
            conn.commit()
            with self.assertRaises(convert.ConvertError):
                convert.check(conn, convert.load_spec({**base, "table": "conv.parted", "columns": [
                    {**base["columns"][0], "source": "t", "target": "t_enc"}]}))
            conn.rollback()
            self.assertIsNone(conn.execute("SELECT to_regclass('conv.mail__enc')").fetchone()[0])
        # a value without a scope stops the run; its part stays pending (never marked done)
        self.insert(3)
        with self.conn() as conn:
            conn.execute("ALTER TABLE conv.mail ALTER COLUMN mbx DROP NOT NULL")
            conn.execute("UPDATE conv.mail SET mbx = NULL WHERE id = 2")
            conn.commit()
            spec = convert.load_spec({**base, "views_sql": str(self.views_sql), "parts": 1,
                                      "workers": 1, "min_free_gb": 0})
            convert.prepare(conn, spec)
        with self.assertRaises(convert.ConvertError):
            convert.run(self.dsn, spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        with self.conn() as conn:
            self.assertEqual(convert.status(conn, spec)["parts"], {"pending": {"n": 1, "rows": 0, "seconds": 0.0, "slowest_seconds": 0.0}})
            self.assertEqual(conn.execute("SELECT count(*) FROM conv.mail__enc").fetchone()[0], 0)

    def test_disk_and_lag_guards(self):
        self.insert(5)
        spec = convert.load_spec({
            "table": "conv.mail", "key": "id", "parts": 2, "workers": 1, "min_free_gb": 10 ** 9,
            "views_sql": str(self.views_sql), "label": LABEL,
            "columns": [{"source": "subject", "target": "subject_enc", "class": "comms",
                         "scope_sql": "mbx", "period_sql": "'2026-11'"}]})
        with self.conn() as conn:
            convert.prepare(conn, spec)
        out = convert.run(self.dsn, spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        self.assertEqual((out["parts_done"], out["stopped"]), (0, "disk_guard"))
        lags = iter([9 * 1024 ** 3, 5 * 1024 ** 3, 1024 ** 3])
        pauses = convert.wait_for_lag(lambda: next(lags), sleep=lambda s: None, log=lambda m: None)
        self.assertEqual(pauses, 2)
        self.assertEqual(convert.wait_for_lag(lambda: 7 * 1024 ** 3, sleep=lambda s: None), 0)

    def test_only_where_seals_the_personal_rows_and_keeps_the_rest(self):
        """value_cells-shaped: one column holds personal and business values; only the rows
        the predicate names are sealed (their plaintext gone from the converted table), the
        others keep theirs; a rollback after the swap puts every value back."""
        self.insert(20)
        spec = convert.load_spec({
            "table": "conv.mail", "key": "id", "parts": 3, "workers": 2, "min_free_gb": 0,
            "views_sql": str(self.views_sql.with_name("v2.sql")), "label": LABEL,
            "columns": [{"source": "subject", "target": "subject_enc", "class": "comms",
                         "scope_sql": "mbx", "period_sql": "'2026-11'", "drop_source": False,
                         "only_where": "n % 2 = 0"}]})
        self.views_sql.with_name("v2.sql").write_text(
            "CREATE OR REPLACE VIEW conv.mail_v AS SELECT id, mbx, subject FROM conv.mail;")
        before = self.plain_rows()
        with self.conn() as conn:
            convert.prepare(conn, spec)
        convert.run(self.dsn, spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        with self.conn() as conn:
            convert.build_indexes(conn, spec)
            convert.swap(conn, spec, self.envelope)
            for k, n, subject, sealed, mbx, ac, h in conn.execute(
                    "SELECT id::text, n, subject, subject_enc, mbx, access_class, handle "
                    "FROM conv.mail").fetchall():
                want = before[k][1]
                if n % 2 == 0 and want is not None:
                    self.assertIsNone(subject)
                    self.assertEqual(self.envelope.open(Field(DataClass.COMMS, "conv.mail", "subject_enc", mbx),
                                                        k, bytes(sealed), AccessLabel(ac, h)).decode(), want)
                else:
                    self.assertEqual((subject, sealed), (want, None))
            self.assertEqual(convert.rollback(conn, spec, self.envelope), "swapped")
        self.assertEqual(self.plain_rows(), before)
        with self.assertRaises(convert.ConvertError):
            convert.load_spec({**{"table": "conv.mail", "key": "id", "label": LABEL}, "columns": [{
                "source": "subject", "target": "s_enc", "class": "comms", "scope_sql": "mbx",
                "period_sql": "'x'", "only_where": "true"}]})          # would drop the kept rows

    def test_drop_columns_leave_with_the_conversion(self):
        """A derived copy (here ``n`` stands in for a word index or an embedding) named in
        drop_columns is not in the converted table and its index is not rebuilt; a rollback
        after the swap gives the old rows theirs back; a drop column that is the key or a
        sealed column is refused."""
        self.insert(10)
        spec = convert.load_spec({**self.spec_dict(), "drop_columns": ["n"]})
        before = self.plain_rows()
        with self.conn() as conn:
            convert.prepare(conn, spec)
        convert.run(self.dsn, spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        with self.conn() as conn:
            convert.build_indexes(conn, spec)
            convert.swap(conn, spec, self.envelope)
            cols = {r[0] for r in conn.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid = 'conv.mail'::regclass AND attnum > 0 "
                "AND NOT attisdropped")}
            self.assertNotIn("n", cols)
            idx = {r[0] for r in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'conv' AND tablename = 'mail'")}
            self.assertEqual(idx, {"mail_pkey__enc"})
            self.assertEqual(self.opened_rows(), before)
            self.assertEqual(convert.rollback(conn, spec, self.envelope), "swapped")
            self.assertEqual(conn.execute("SELECT count(*) FROM conv.mail WHERE n IS NULL").fetchone()[0], 0)
        self.assertEqual(self.plain_rows(), before)
        for bad in (["id"], ["subject"], ["subject_enc"], ["Bad-Name"]):
            with self.subTest(drop=bad), self.assertRaises(convert.ConvertError):
                convert.load_spec({**self.spec_dict(), "drop_columns": bad})

    def test_sealed_values_are_bound_to_the_row_label(self):
        """The conversion writes v2 envelopes bound to each row's access label (read from the
        row in the same statement as the value): a row relabelled afterwards (someone with
        write access swapping access_class or handle) no longer opens with the label the door
        reads; an unbound spec (label null) writes v1, which a label check refuses."""
        self.insert(10)
        self.convert_all()
        f = Field(DataClass.COMMS, "conv.mail", "subject_enc", "mbx-1")
        with self.conn() as conn:
            got = conn.execute("SELECT id::text, subject_enc, access_class, handle FROM conv.mail "
                               "WHERE subject_enc IS NOT NULL").fetchall()
            self.assertEqual({bytes(r[1])[0] for r in got}, {ENVELOPE_V2})
            k, blob, ac, h = next(r for r in got if r[2] is not None and r[3] is not None
                                  and self._mbx(conn, r[0]) == "mbx-1")
            blob = bytes(blob)
            self.assertIn(b"Subject", self.envelope.open(f, k, blob, AccessLabel(ac, h)))
            conn.execute("UPDATE conv.mail SET access_class = %s WHERE id = %s", (ac + 100, int(k)))
            ac2 = conn.execute("SELECT access_class FROM conv.mail WHERE id = %s", (int(k),)).fetchone()[0]
            for label in (AccessLabel(ac2, h), AccessLabel(ac, h + "x"), AccessLabel(ac, None),
                          AccessLabel(None, h)):
                with self.subTest(label=label), self.assertRaises(DecryptError):
                    self.envelope.open(f, k, blob, label)
            with self.assertRaises(LabelError):   # a v2 value never opens without its label
                self.envelope.open(f, k, blob)
        unbound = convert.load_spec({**self.spec_dict(), "label": None})
        self.setUp()
        self.insert(3)
        with self.conn() as conn:
            convert.prepare(conn, unbound)
        convert.run(self.dsn, unbound, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        with self.conn() as conn:
            k, blob, mbx, ac, h = conn.execute(
                "SELECT id::text, subject_enc, mbx, access_class, handle FROM conv.mail__enc "
                "WHERE subject_enc IS NOT NULL LIMIT 1").fetchone()
        blob = bytes(blob)
        self.assertEqual(blob[0], ENVELOPE_V1)
        fld = Field(DataClass.COMMS, "conv.mail", "subject_enc", mbx)
        self.assertIn(b"Subject", self.envelope.open(fld, k, blob))
        with self.assertRaises(LabelError):
            self.envelope.open(fld, k, blob, AccessLabel(ac, h))

    def _mbx(self, conn, k: str) -> str:
        return conn.execute("SELECT mbx FROM conv.mail WHERE id = %s", (int(k),)).fetchone()[0]

    def spec_dict(self) -> dict:
        return {"table": "conv.mail", "key": "id", "parts": 3, "workers": 2, "min_free_gb": 0,
                "views_sql": str(self.views_sql), "label": LABEL,
                "columns": [{"source": "subject", "target": "subject_enc", "class": "comms",
                             "scope_sql": "mbx", "period_sql": "to_char(sent, 'YYYY-MM')"},
                            {"source": "body", "target": "body_enc", "class": "comms",
                             "scope_sql": "mbx", "period_sql": "to_char(sent, 'YYYY-MM')"}]}

    def test_index_step_stops_at_its_deadline_and_resumes(self):
        self.insert(10)
        with self.conn() as conn:
            convert.prepare(conn, self.spec)
        convert.run(self.dsn, self.spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        ticks = iter([0.0, 0.0, 10 ** 6, 10 ** 6, 10 ** 6])   # past the deadline after one index
        with self.conn() as conn:
            made = convert.build_indexes(conn, self.spec, max_minutes=1, clock=lambda: next(ticks))
            self.assertEqual(len(made), 1)
            self.assertEqual(convert.step_of(conn, self.spec)[0], "prepared")
            with self.assertRaises(convert.ConvertError):
                convert.swap(conn, self.spec, self.envelope)       # not every index yet
            conn.rollback()
            self.assertEqual(sorted(convert.build_indexes(conn, self.spec)), ["mail_n", "mail_pkey"])
            self.assertEqual(convert.step_of(conn, self.spec)[0], "indexed")

    def test_plan_measures_the_sealed_size_on_real_rows(self):
        self.insert(30)
        with self.conn() as conn:
            conn.execute("ANALYZE conv.mail")
            out = convert.plan(conn, self.spec, KEYRING, sample=1000)
        self.assertEqual(out["sample_rows"], 30)
        self.assertGreater(out["sample_sealed_bytes"], out["sample_plain_bytes"])   # 46 B per value + no compression
        self.assertGreater(out["need_free_bytes_est"], 0)
        self.assertEqual(out["dependent_views"], ["conv.mail_v"])

    # -- composite keys (value_cells) ------------------------------------------------------

    def cells_setup(self, n_src: int) -> None:
        """value_cells-shaped: (src, field) key, personal fields mixed with amounts; the
        personal ones are chosen by a field list (as the manifest's selection)."""
        with self.conn() as conn:
            conn.execute("DROP TABLE IF EXISTS conv.cells, conv.picked")
            conn.execute("CREATE TABLE conv.cells (src bigint NOT NULL, field int NOT NULL, kind int NOT NULL, "
                         "value text, value_num numeric, PRIMARY KEY (src, field))")
            conn.execute("CREATE INDEX cells_by_field ON conv.cells (field, src)")
            conn.execute("CREATE INDEX cells_words ON conv.cells (lower(value)) WHERE value_num IS NULL")
            conn.execute("CREATE TABLE conv.picked (field int PRIMARY KEY)")
            conn.execute("INSERT INTO conv.picked VALUES (2), (3)")
            for src in range(1, n_src + 1):
                conn.execute("INSERT INTO conv.cells VALUES (%s, 1, 10, %s, %s), (%s, 2, 11, %s, NULL), "
                             "(%s, 3, 11, %s, NULL), (%s, 4, 12, 'open', NULL)",
                             (src, f"{src}.50", src + 0.5, src, f"p{src}@example.com",
                              src, None if src % 5 == 0 else f"+1 555 01{src:02d}", src))
            conn.commit()

    def cells_spec(self, **over) -> "convert.Spec":
        return convert.load_spec({
            "table": "conv.cells", "key": ["src", "field"], "parts": 4, "workers": 2, "min_free_gb": 0,
            "label": None,   # opened in Postgres by its audience door, never by the service's
            "columns": [{"source": "value", "target": "value_enc", "class": "comms",
                         "scope_sql": "'cells-' || (src % 3)", "period_sql": "'2026-11'",
                         "drop_source": False,
                         "only_where": "field IN (SELECT p.field FROM conv.picked p)"}], **over})

    def cells_rows(self) -> dict:
        with self.conn() as conn:
            return {(r[0], r[1]): r[2:] for r in conn.execute(
                "SELECT src, field, kind, value, value_num FROM conv.cells")}

    def test_composite_key_seals_only_the_selected_cells_at_1_10_60(self):
        """Every cell once; the selected fields' values sealed under (src, field) and opened
        back; amounts, kinds and other fields byte-identical; the sealed values' plaintext is
        nowhere in the converted table (not in the column, not in the word index)."""
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.cells_setup(n)
                before = self.cells_rows()
                spec = self.cells_spec()
                with self.conn() as conn:
                    convert.prepare(conn, spec)
                out = convert.run(self.dsn, spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
                with_value = sum(1 for (s, f), r in before.items() if f in (2, 3) and r[1] is not None)
                self.assertEqual((out["rows"], out["sealed"], out["parts_left"]), (4 * n, with_value, 0))
                with self.conn() as conn:
                    convert.build_indexes(conn, spec)
                    convert.swap(conn, spec, self.envelope)
                    got = {}
                    for src, field, kind, value, num, sealed in conn.execute(
                            "SELECT src, field, kind, value, value_num, value_enc FROM conv.cells"):
                        if sealed is not None:
                            self.assertIsNone(value)
                            self.assertIn(field, (2, 3))
                            value = self.envelope.open(
                                Field(DataClass.COMMS, "conv.cells", "value_enc", f"cells-{src % 3}"),
                                convert.row_key([src, field]), bytes(sealed)).decode()
                        got[(src, field)] = (kind, value, num)
                    self.assertEqual(got, before)
                    self.assertEqual(conn.execute(
                        "SELECT count(*) FROM conv.cells WHERE lower(value) LIKE '%%example.com' "
                        "AND value_num IS NULL").fetchone()[0], 0)
                    # a value moved to another cell's row does not open there (the AAD's row key)
                    blob = conn.execute("SELECT value_enc FROM conv.cells WHERE src = 1 AND field = 2").fetchone()[0]
                    with self.assertRaises(Exception):
                        self.envelope.open(Field(DataClass.COMMS, "conv.cells", "value_enc", "cells-1"),
                                           convert.row_key([1, 3]), bytes(blob))
                    self.restore_tested(conn)
                    convert.finish(conn, spec)

    def test_composite_key_catchup_and_rollback(self):
        """Cells written, changed and deleted during the copy and after the swap are in the
        converted table and come back opened on a rollback; the change capture keys are typed
        (no text cast of the key: the key index is usable)."""
        self.cells_setup(12)
        spec = self.cells_spec()
        with self.conn() as conn:
            convert.prepare(conn, spec)
            self.assertEqual([r[0] for r in conn.execute(
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = "
                "'conv.cells__chg'::regclass AND attnum > 0 ORDER BY attnum")], ["bigint", "integer"])
        convert.run(self.dsn, spec, KEYRING, max_parts=1, read_lag=lambda: 0, log=lambda m: None)
        with self.conn() as conn:
            conn.execute("UPDATE conv.cells SET value = 'changed@example.com' WHERE src = 1 AND field = 2")
            conn.execute("DELETE FROM conv.cells WHERE src = 2")
            conn.execute("INSERT INTO conv.cells VALUES (100, 2, 11, 'new@example.com', NULL), (100, 1, 10, '9', 9)")
            conn.commit()
        convert.run(self.dsn, spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        with self.conn() as conn:
            convert.build_indexes(conn, spec)
            before = self.cells_rows()
            convert.swap(conn, spec, self.envelope)
            rows = conn.execute("SELECT count(*), count(value_enc) FROM conv.cells").fetchone()
            self.assertEqual(rows[0], len(before))
            sealed_row = self.envelope.seal(Field(DataClass.COMMS, "conv.cells", "value_enc", "cells-2"),
                                            convert.row_key([200, 3]), "after@example.com", "2026-11")
            conn.execute("INSERT INTO conv.cells (src, field, kind, value_enc) VALUES (200, 3, 11, %s)",
                         (sealed_row,))
            conn.commit()
            self.assertEqual(convert.rollback(conn, spec, self.envelope), "swapped")
        back = self.cells_rows()
        self.assertEqual(back[(1, 2)][1], "changed@example.com")
        self.assertEqual(back[(100, 2)][1], "new@example.com")
        self.assertEqual(back[(200, 3)][1], "after@example.com")
        self.assertNotIn((2, 2), back)
        self.assertEqual({k: v for k, v in back.items() if k != (200, 3)}, before)

    def test_views_over_views_survive_the_swap_and_the_rollback(self):
        """value_cells' shape: a view over the table (replaced by views_sql with the opened
        value) and a view over that view; the rollback puts the first back in place without
        dropping the second (found by the 12-01 rehearsal: DROP VIEW failed on the dependent)."""
        self.cells_setup(5)
        with self.conn() as conn:
            conn.execute("CREATE VIEW conv.cells_v AS SELECT src, field, value FROM conv.cells")
            conn.execute("CREATE VIEW conv.cells_vv AS SELECT src, value FROM conv.cells_v WHERE field = 2")
            conn.commit()
        views = self.tmp / "cells_views.sql"
        views.write_text("CREATE OR REPLACE VIEW conv.cells_v AS SELECT src, field, "
                         "coalesce(value, 'sealed') AS value FROM conv.cells;")
        spec = self.cells_spec(views_sql=str(views))
        with self.conn() as conn:
            convert.prepare(conn, spec)
        convert.run(self.dsn, spec, KEYRING, read_lag=lambda: 0, log=lambda m: None)
        with self.conn() as conn:
            convert.build_indexes(conn, spec)
            convert.swap(conn, spec, self.envelope)
            self.assertEqual({r[0] for r in conn.execute("SELECT value FROM conv.cells_vv")}, {"sealed"})
            self.assertEqual(convert.rollback(conn, spec, self.envelope), "swapped")
            got = sorted(r[1] for r in conn.execute("SELECT src, value FROM conv.cells_vv"))
        self.assertEqual(got, sorted(f"p{i}@example.com" for i in range(1, 6)))

    def test_composite_key_needs_its_unique_index(self):
        self.cells_setup(2)
        with self.conn() as conn:
            conn.execute("ALTER TABLE conv.cells DROP CONSTRAINT cells_pkey")
            conn.execute("CREATE UNIQUE INDEX cells_fs ON conv.cells (field, src)")   # other order
            conn.commit()
            with self.assertRaises(convert.ConvertError):
                convert.check(conn, self.cells_spec())
        for bad in ([], ["src", "src"], ["src", "Bad"], ["a", "b", "c", "d", "e"]):
            with self.subTest(key=bad), self.assertRaises(convert.ConvertError):
                convert.load_spec({"table": "conv.cells", "key": bad, "label": None, "columns": [
                    {"source": "value", "target": "value_enc", "class": "comms", "scope_sql": "'s'",
                     "period_sql": "'p'"}]})
        with self.assertRaises(convert.ConvertError):   # a key column is never sealed
            convert.load_spec({"table": "conv.cells", "key": ["src", "value"], "label": None, "columns": [
                {"source": "value", "target": "value_enc", "class": "comms", "scope_sql": "'s'",
                 "period_sql": "'p'"}]})
        self.assertEqual(convert.row_key(["a:1", "b"]) != convert.row_key(["a", "1b"]), True)

    # -- partitioned tables (link_rows) ----------------------------------------------------

    def links_setup(self, n: int) -> None:
        with self.conn() as conn:
            conn.execute("DROP TABLE IF EXISTS conv.links CASCADE")
            conn.execute("CREATE SEQUENCE IF NOT EXISTS conv.links_row_no")
            conn.execute("CREATE TABLE conv.links (link_id text NOT NULL, link_type text NOT NULL, "
                         "reason_id bigint, reason text, why_not text NOT NULL, "
                         "row_no bigint DEFAULT nextval('conv.links_row_no'), "
                         "CHECK ((reason_id IS NULL) = (reason IS NOT NULL)), "
                         "PRIMARY KEY (link_id, link_type)) PARTITION BY LIST (link_type)")
            conn.execute("CREATE INDEX links_by_row_no ON conv.links (row_no)")
            conn.execute("CREATE TABLE conv.links_a PARTITION OF conv.links FOR VALUES IN ('A.x', 'A.y')")
            conn.execute("CREATE TABLE conv.links_b PARTITION OF conv.links FOR VALUES IN ('B.x')")
            conn.execute("CREATE TABLE conv.links_d PARTITION OF conv.links DEFAULT")
            conn.execute("CREATE VIEW conv.links_v AS SELECT link_id, link_type, reason FROM conv.links")
            conn.execute(f"GRANT SELECT ON conv.links, conv.links_v TO {READER}")
            types = ["A.x", "A.y", "B.x", "C.z"]
            for i in range(n):
                coded = i % 4 == 3
                conn.execute("INSERT INTO conv.links (link_id, link_type, reason_id, reason, why_not) "
                             "VALUES (%s, %s, %s, %s, %s)",
                             (f"L{i}", types[i % 4], 7 if coded else None,
                              None if coded else f"matched person{i}@example.com", f"why {i}"))
            conn.commit()
        self.constraints_sql = self.tmp / "links_checks.sql"
        self.constraints_sql.write_text(
            "ALTER TABLE {table} DROP CONSTRAINT links_check; ALTER TABLE {table} ADD CONSTRAINT "
            "links_check CHECK ((reason_id IS NULL) = (reason IS NOT NULL OR reason_enc IS NOT NULL)); "
            "ALTER TABLE {table} ALTER COLUMN why_not DROP NOT NULL; ALTER TABLE {table} ADD CONSTRAINT "
            "links_why CHECK (why_not IS NOT NULL OR why_not_enc IS NOT NULL);")
        self.links_views = self.tmp / "links_views.sql"
        self.links_views.write_text(
            "DROP VIEW conv.links_v; CREATE VIEW conv.links_v AS SELECT link_id, link_type, reason_enc "
            f"FROM conv.links; GRANT SELECT ON conv.links_v TO {READER};")

    def links_spec(self, **over) -> "convert.Spec":
        return convert.load_spec({
            "table": "conv.links", "key": ["link_id", "link_type"], "parts": 2, "workers": 2,
            "min_free_gb": 0, "constraints_sql": str(self.constraints_sql),
            "views_sql": str(self.links_views), "label": None,
            "columns": [{"source": "reason", "target": "reason_enc", "class": "comms",
                         "scope_sql": "'links'", "period_sql": "'2026-11'"},
                        {"source": "why_not", "target": "why_not_enc", "class": "comms",
                         "scope_sql": "'links'", "period_sql": "'2026-11'", "drop_source": False,
                         "only_where": "link_type <> 'B.x'"}], **over})

    def links_rows(self) -> dict:
        out = {}
        with self.conn() as conn:
            cols = {r[0] for r in conn.execute("SELECT attname FROM pg_attribute WHERE attrelid = "
                                                "'conv.links'::regclass AND attnum > 0 AND NOT attisdropped")}
            for row in conn.execute(
                    "SELECT link_id, link_type, reason_id, "
                    + ("reason, " if "reason" in cols else "NULL, ")
                    + ("reason_enc, " if "reason_enc" in cols else "NULL, ")
                    + "why_not, " + ("why_not_enc, " if "why_not_enc" in cols else "NULL, ")
                    + "tableoid::regclass::text FROM conv.links"):
                lid, lt, rid, reason, reason_enc, why, why_enc, part = row
                rk = convert.row_key([lid, lt])
                f = lambda col: Field(DataClass.COMMS, "conv.links", col, "links")   # noqa: E731
                if reason_enc is not None:
                    self.assertIsNone(reason)
                    reason = self.envelope.open(f("reason_enc"), rk, bytes(reason_enc)).decode()
                if why_enc is not None:
                    self.assertIsNone(why)
                    why = self.envelope.open(f("why_not_enc"), rk, bytes(why_enc)).decode()
                out[(lid, lt)] = (rid, reason, why, part)
        return out

    def run_links(self, spec) -> list:
        with self.conn() as conn:
            convert.prepare_parent(conn, spec)
            leaves = convert.expand(conn, spec)
            for leaf in leaves:
                convert.prepare(conn, leaf)
        for leaf in leaves:
            out = convert.run(self.dsn, leaf, KEYRING, read_lag=lambda: 0, log=lambda m: None)
            self.assertEqual(out["parts_left"], 0)
        with self.conn() as conn:
            for leaf in leaves:
                convert.build_indexes(conn, leaf)
                convert.swap(conn, leaf, self.envelope)
        return leaves

    def test_partitioned_leaf_by_leaf_at_1_10_60(self):
        """Every row once in its own partition; the sealed values open under the parent's
        name; the parent's constraint, view, grants, index and sequence keep working; after
        finish no plaintext of a sealed value is left and the dropped source is gone."""
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.links_setup(n)
                before = self.links_rows()
                spec = self.links_spec()
                leaves = self.run_links(spec)
                self.assertEqual([x.name for x in leaves], ["links_a", "links_b", "links_d"])
                self.assertEqual(self.links_rows(), before)
                with self.conn() as conn:
                    self.assertEqual(conn.execute("SELECT count(*) FROM conv.links WHERE reason LIKE "
                                                  "'%%example.com'").fetchone()[0], 0)
                    self.assertEqual(conn.execute("SELECT count(*) FROM conv.links_b WHERE why_not_enc "
                                                  "IS NOT NULL").fetchone()[0], 0)   # only_where kept B.x
                    with self.assertRaises(psycopg.errors.CheckViolation):   # the restated check holds
                        conn.execute("INSERT INTO conv.links (link_id, link_type, why_not) VALUES ('X', 'A.x', 'w')")
                    conn.rollback()
                    with self.assertRaises(psycopg.errors.CheckViolation):   # the bound still holds
                        conn.execute("INSERT INTO conv.links_b (link_id, link_type, reason_id, why_not) "
                                     "VALUES ('X', 'A.x', 1, 'w')")
                    conn.rollback()
                    conn.execute(f"SET ROLE {READER}")
                    self.assertEqual(conn.execute("SELECT count(*) FROM conv.links_v").fetchone()[0], n)
                    conn.execute("RESET ROLE")
                    attached = {r[0] for r in conn.execute(
                        "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                        "WHERE i.inhparent = 'conv.links'::regclass")}
                    self.assertEqual(attached, {"links_a", "links_b", "links_d"})
                    # every leaf's indexes are the parent's (attached), the pk among them
                    self.assertEqual(conn.execute(
                        "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                        "WHERE i.inhparent = 'conv.links_pkey'::regclass").fetchone()[0], 3)
                    conn.execute("INSERT INTO conv.links (link_id, link_type, reason_id, why_not) "
                                 "VALUES ('new', 'B.x', 1, 'w')")
                    conn.commit()
                    self.restore_tested(conn)
                    for leaf in leaves:
                        convert.finish(conn, leaf)
                    self.assertEqual(convert.finish_parent(conn, spec), {"dropped": ["reason"]})
                    cols = {r[0] for r in conn.execute(
                        "SELECT attname FROM pg_attribute WHERE attrelid = 'conv.links'::regclass "
                        "AND attnum > 0 AND NOT attisdropped")}
                    self.assertNotIn("reason", cols)
                    self.assertIsNone(conn.execute("SELECT to_regclass('conv.links_a__plain')").fetchone()[0])

    def test_partitioned_rollback_puts_every_leaf_and_the_parent_back(self):
        self.links_setup(20)
        before = self.links_rows()
        with self.conn() as conn:
            plain_check = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                                       "'conv.links'::regclass AND conname = 'links_check'").fetchone()[0]
        spec = self.links_spec()
        leaves = self.run_links(spec)
        with self.conn() as conn:   # one leaf back to before its swap, the others after it
            sealed = self.envelope.seal(Field(DataClass.COMMS, "conv.links", "reason_enc", "links"),
                                        convert.row_key(["late", "A.y"]), "late person@example.com", "2026-11")
            conn.execute("INSERT INTO conv.links (link_id, link_type, reason_enc, why_not) VALUES "
                         "('late', 'A.y', %s, 'late why')", (sealed,))
            conn.commit()
            for leaf in reversed(leaves):
                convert.rollback(conn, leaf, self.envelope)
            self.assertEqual(convert.rollback_parent(conn, spec), "parent_prepared")
            self.assertEqual(conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                                          "'conv.links'::regclass AND conname = 'links_check'").fetchone()[0],
                             plain_check)
        back = self.links_rows()
        self.assertEqual(back.pop(("late", "A.y"))[1:3], ("late person@example.com", "late why"))
        self.assertEqual(back, before)

    def test_partitioned_refusals(self):
        """A CHECK over a sealed column left unrestated, a sealed partition key, and a leaf
        before its parent stop before anything is written."""
        self.links_setup(4)
        with self.conn() as conn:
            no_restate = self.links_spec(constraints_sql=None)
            with self.assertRaises(convert.ConvertError):
                convert.prepare_parent(conn, no_restate)
            conn.rollback()
            self.assertEqual(conn.execute("SELECT count(*) FROM pg_attribute WHERE attrelid = "
                                          "'conv.links'::regclass AND attname = 'reason_enc' "
                                          "AND NOT attisdropped").fetchone()[0], 0)
            with self.assertRaises(convert.ConvertError):
                convert.expand(conn, convert.load_spec({
                    "table": "conv.links", "key": ["link_id", "link_type"], "columns": [
                        {"source": "link_type", "target": "lt_enc", "class": "comms",
                         "scope_sql": "'s'", "period_sql": "'p'"}]}))
            leaf = convert.expand(conn, self.links_spec())[0]
            with self.assertRaises(convert.ConvertError):
                convert.prepare(conn, leaf)
            conn.rollback()
            self.assertIsNone(conn.execute("SELECT to_regclass('conv.links_a__enc')").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
