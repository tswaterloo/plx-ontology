"""Comms-content encryption (operating.crypto.comms, comms_keys, comms_setup; the plx_aead
extension, deploy/pg/plx_aead): the switch, sealing and opening in Python and in Postgres
(either side opens what the other sealed), what fails closed, who may do what, and that a
decrypting scan keeps its parallel workers.

Postgres parts run on a throwaway database of the test cluster (operating.pg.scratch_db) with
the extension built from deploy/pg/plx_aead into a temporary directory and its SQL script run
with MODULE_PATHNAME set to that build (what CREATE EXTENSION runs), so nothing is installed
into the server. They skip, saying why, where no compiler or server headers exist (the box).
Keys: LocalDevProvider (no AWS). Evidence label: isolated-fixture.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[2]
EXT = ROOT / "deploy" / "pg" / "plx_aead"

from operating.crypto import comms  # noqa: E402
from operating.crypto.classes import DataClass  # noqa: E402
from operating.crypto.envelope import Unreadable  # noqa: E402
from operating.crypto.errors import CryptoError  # noqa: E402
from operating.crypto.keys import DekCache, KeyRing  # noqa: E402

OFF = {comms.SWITCH: "off"}
READ = {comms.SWITCH: "read"}
ON = {comms.SWITCH: "on"}
REHEARSE = {comms.SWITCH: "on", comms.REHEARSAL_ENV: "1"}
READ_ALL = {comms.SWITCH: "read", comms.REHEARSAL_ENV: "1"}
# a writer process on a copy (builds, the operator door): the database-open key
WRITER = {**READ_ALL, comms.KEYS_ENV: "writer"}


class NoConn:
    """A connection that must not be used: any statement fails the test."""
    def execute(self, *a, **k):
        raise AssertionError("ran a statement")


class SwitchTest(unittest.TestCase):
    def test_unknown_value_fails_closed(self):
        for bad in ("yes", "true", "ON2", "enable"):
            with self.assertRaises(comms.CommsConfigError):
                comms.mode({comms.SWITCH: bad})
        with self.assertRaises(comms.CommsConfigError):
            comms.opened("t.subject", "biz.emails", "subject", "t.handle", {comms.SWITCH: "x"})
        with self.assertRaises(comms.CommsConfigError):
            comms.column("biz.emails", "sender")   # an identity column: the vault's, not ours

    def test_off_is_the_given_sql_and_runs_nothing(self):
        for c in comms.COLUMNS:
            self.assertEqual(comms.opened("x.v", c.table, c.column, "x.k", OFF), "x.v")
            self.assertEqual(comms.sealed("x.v", c.table, c.column, "x", OFF), "x.v")

        self.assertFalse(comms.attach(NoConn(), OFF))
        self.assertIsNone(comms.attach_reader(NoConn(), "r", lambda: b"x", OFF))
        self.assertEqual(comms.attach_door(NoConn(), ["mail:a"], OFF), {})

    def test_a_column_that_takes_no_part_is_todays_sql_in_every_mode(self):
        """Held (slower than today's plaintext) or pending (a reader not converted): never
        opened, never sealed, whatever the switch: the owner's no-slowdown rule."""
        self.assertTrue(comms.HELD["biz.emails.said"])
        self.assertTrue(comms.PENDING["ontology.text_chunks.body"])
        for env in (READ,):
            self.assertEqual(comms.opened("t.said", "biz.emails", "said", "t.handle", env), "t.said")
            self.assertEqual(comms.opened_body("c.body", "c.chunk_id", env), "c.body")
            self.assertEqual(comms.sealed("x.said", "biz.emails", "said", "x", env), "x.said")
            self.assertEqual(comms.relation("emails", environ=env), "biz.emails")

    def test_the_watermark_is_the_write_stamp_and_an_open_one_refuses(self):
        """Design review 12-01 (watermark), closed by the data-protection train: the cut-off
        column is the write stamp, so ``on`` is accepted, and the biz comms columns stay
        ``HELD`` (speed) whatever the switch says. Were it open again (None), ``on`` is refused
        outside a rehearsal on a copy and a biz comms column taken out of ``HELD`` raises."""
        from unittest import mock
        from operating.pg import write_stamp
        self.assertEqual(comms.WATERMARK, write_stamp.WRITE_STAMP)
        self.assertEqual(comms.mode(ON), "on")
        self.assertEqual(comms.sealed("x.said", "biz.emails", "said", "x", ON), "x.said")
        with mock.patch.object(comms, "WATERMARK", None):
            with self.assertRaisesRegex(comms.CommsConfigError, "watermark"):
                comms.mode(ON)
            with self.assertRaisesRegex(comms.CommsConfigError, "watermark"):
                comms.sealed("x.said", "biz.emails", "said", "x", ON)
            self.assertEqual(comms.mode(REHEARSE), "on")
            with mock.patch.object(comms, "HELD", {}):
                with self.assertRaisesRegex(comms.CommsConfigError, "watermark"):
                    comms.opened("t.said", "biz.emails", "said", "t.handle", READ)

    def test_no_key_is_loaded_while_no_column_takes_part(self):
        """``read`` with every column held or pending: nothing to open, so no session gets a
        key (no statement run) and the Ask's reads keep their standby."""
        from operating import standby_route
        self.assertFalse(comms.keys_needed(READ))
        self.assertTrue(comms.keys_needed(READ_ALL))
        for env in (READ, {**READ, comms.KEYS_ENV: "writer"}):
            self.assertFalse(comms.attach(NoConn(), env))
            self.assertIsNone(comms.attach_reader(NoConn(), "r", lambda: b"x", env))
            self.assertEqual(comms.attach_door(NoConn(), ["mail:a"], env), {})
        standby = {**READ, standby_route.DSN_ENV: "host=standby"}
        standby_route.reset()
        self.addCleanup(standby_route.reset)
        self.assertEqual(standby_route.route("host=primary", standby, probe=lambda d: None),
                         ("host=standby", None))

    def test_a_reader_process_never_loads_the_database_open_key(self):
        """Design review 12-01 C1: the API (``key_role`` reader, the default) refuses the
        database-open key before any statement; its pooled connections get none; an unknown
        role fails closed; reads that may open sealed text stay on the primary (keys are
        never loaded on a standby)."""
        from unittest import mock
        from operating import standby_route
        from operating.pg import pool
        self.assertEqual(comms.key_role({}), "reader")
        with self.assertRaises(comms.CommsConfigError):
            comms.key_role({comms.KEYS_ENV: "admin"})
        with self.assertRaisesRegex(comms.CommsConfigError, "writer processes"):
            comms.attach(NoConn(), READ_ALL)

        class Conn:
            closed = False

            def close(self):
                self.closed = True
        made = Conn()
        with mock.patch.dict(os.environ, READ_ALL), \
                mock.patch.object(pool.psycopg, "connect", lambda *a, **k: made), \
                mock.patch.object(comms, "attach", side_effect=AssertionError("attached")):
            os.environ.pop(comms.KEYS_ENV, None)
            self.assertIs(pool.connect("host=x"), made)
        standby = {**READ_ALL, standby_route.DSN_ENV: "host=standby"}
        target, why = standby_route.route("host=primary", standby, probe=lambda d: None)
        self.assertEqual(target, "host=primary")
        self.assertIn("only on the primary", why)
        from operator_api import standby_reads
        self.assertEqual(standby_reads.choose("host=primary", standby), ("host=primary", None))

    def test_the_door_loads_the_readers_own_keys_once_per_connection(self):
        """``scoped_read``'s key step (``attach_door``): the door's audience keys (never the
        full-reader marker) or, with no door, the comms views' reader setting; one pack per
        connection per reader, made again for another reader or after ``PACK_SECONDS``; the
        transaction's setting names that pack's tag. Unknown setting shapes fail closed."""
        from unittest import mock
        from operating import ontology_tools_sql as ots

        class Grant:
            keys = ("mail:a", ots.FULL_KEY, "teams:chat:1")

        class Door:
            grant = Grant()
        self.assertEqual(ots._door_audience(Door(), None), ("mail:a", "teams:chat:1"))
        self.assertEqual(ots._door_audience(None, {"plx.reader_audience": '["mail:b"]'}),
                         ("mail:b",))
        self.assertEqual(ots._door_audience(None, None), ())
        with self.assertRaises(ots.ToolError):
            ots._door_audience(None, {"plx.reader_audience": '{"mail:b": 1}'})

        class Info:
            transaction_status = 0

        class Conn:
            info, autocommit = Info(), True
        loads, made = [], []

        class Runtime:
            def pack_for_sources(self, sources):
                made.append(sources)
                return b"pack:" + ",".join(sources).encode()
        conn, now = Conn(), [0.0]
        with mock.patch.object(comms, "_load", lambda c, fn, *a: loads.append((fn, a))), \
                mock.patch("operating.crypto.comms_keys.runtime", lambda *a: Runtime()), \
                mock.patch.object(comms.time, "monotonic", lambda: now[0]):
            got = comms.attach_door(conn, ["mail:a", "mail:a", "teams:chat:1"], READ_ALL)
            tag = comms.reader_tag("mail:a\nteams:chat:1")
            self.assertEqual(got, {comms.READER_SETTING: tag})
            self.assertEqual(comms.attach_door(conn, ["teams:chat:1", "mail:a"], READ_ALL), got)
            self.assertEqual(made, [("mail:a", "teams:chat:1")])
            self.assertEqual(loads, [("plx_crypto_set_keys", (b"pack:mail:a,teams:chat:1", tag))])
            other = comms.attach_door(conn, ["mail:b"], READ_ALL)   # another reader
            self.assertNotEqual(other, got)
            self.assertEqual(len(loads), 2)
            now[0] += comms.PACK_SECONDS                              # aged: made again
            comms.attach_door(conn, ["mail:b"], READ_ALL)
            self.assertEqual(len(loads), 3)

    def test_read_opens_and_on_seals_a_column_that_takes_part(self):
        # a rehearsal on a copy takes every column: what a column does once it takes part
        self.assertEqual(comms.opened("t.said", "biz.emails", "said", "t.handle", READ_ALL),
                         "plx_open_text(t.said, 'biz.emails', 'said', t.handle)")
        self.assertEqual(comms.opened_body("c.body", "c.chunk_id", READ_ALL),
                         "plx_open_body(c.body, 'ontology.text_chunks', 'body', CAST(c.chunk_id AS text))")
        self.assertEqual(comms.sealed("x.said", "biz.emails", "said", "x",
                                      {**READ_ALL}), "x.said")   # read never seals
        got = comms.sealed("x.said", "biz.emails", "said", "x", REHEARSE)
        self.assertTrue(got.startswith("plx_seal_text(x.said, 'biz.emails', 'said', x.handle, "
                                       "crypto.comms_scope(x.audience_keys[1]), "), got)
        rel = comms.relation("emails", named=True, environ=READ_ALL)
        self.assertTrue(rel.startswith("(SELECT ") and rel.endswith(" FROM biz.emails o) emails"))
        self.assertIn("plx_open_text(o.\"said\", 'biz.emails', 'said', o.handle) AS \"said\"", rel)


class ViewTest(unittest.TestCase):
    def test_guarded_views_open_comms_columns_above_the_door_and_off_is_the_same_ddl(self):
        from unittest import mock
        from operating.pg import business_comms as bc
        v = bc.bv.VIEWS["emails"]
        with mock.patch.object(bc, "_where", return_value=(["<door>"], "")):
            with mock.patch.dict(os.environ, OFF):
                off = bc.view_ddl(v, "biz", "biz_sql")
            with mock.patch.dict(os.environ, READ):
                held = bc.view_ddl(v, "biz", "biz_sql")
            with mock.patch.dict(os.environ, READ_ALL):
                read = bc.view_ddl(v, "biz", "biz_sql")
        stored = ", ".join(f't."{c.name}"' for c in v.cols)
        door = (f"{stored}, t.handle, t.systems, t.copies, '{{}}'::text[] AS withheld FROM "
                "biz.emails t WHERE <door>")
        # off, and read while the columns are held: the one barrier view, exactly as before
        self.assertEqual(off, f"CREATE VIEW biz_sql.emails WITH (security_barrier) AS SELECT {door}")
        self.assertEqual(held, off)
        # read: the same door over the stored values, and the opening view over it
        self.assertIn("CREATE VIEW biz_sql_sealed.emails WITH (security_barrier) AS SELECT "
                      + door, read)
        outer = read.split("CREATE VIEW biz_sql.emails AS SELECT ", 1)[1]
        self.assertIn('plx_open_text(r."subject", \'biz.emails\', \'subject\', r.handle) AS "subject"',
                      outer)
        self.assertIn('plx_open_text(r."said", \'biz.emails\', \'said\', r.handle) AS "said"', outer)
        self.assertEqual(outer.count("plx_open_text"), 2)   # identities stay the vault's
        self.assertTrue(outer.endswith("FROM biz_sql_sealed.emails r"))


class CensusTest(unittest.TestCase):
    # modules that read the text_chunks of a layer file (SQLite), never Postgres
    LAYER_READERS = {"operating.chunking.projection": "reads delta layer files (sqlite3)"}

    def test_every_document_text_reader_opens_the_body_or_is_listed(self):
        """A module whose SQL selects ``body`` near ``text_chunks`` opens it (``body_col`` /
        ``opened_body``) or is in ``comms.PENDING`` (the switch then never seals the body)."""
        import re
        near = re.compile(r"text_chunks.{0,400}?\b(?:[a-z]{1,2}\.)?body\b|"
                          r"\b[a-z]{1,2}\.body\b.{0,400}?text_chunks", re.S)
        pending = set(comms.PENDING["ontology.text_chunks.body"])
        unlisted = []
        for path in sorted([*ROOT.glob("operating/**/*.py"), *ROOT.glob("operator_api/**/*.py")]):
            rel = path.relative_to(ROOT)
            name = ".".join(rel.with_suffix("").parts)
            if "tests" in rel.parts or rel.parts[:2] == ("operating", "crypto"):
                continue
            text = path.read_text("utf-8")
            if not near.search(text) or name in self.LAYER_READERS:
                continue
            if "body_col(" in text or "opened_body(" in text or "_body(" in text:
                continue
            if name not in pending:
                unlisted.append(name)
        self.assertEqual(unlisted, [], "document-text readers that neither open the body nor "
                         "are in comms.PENDING")
        for name in pending:   # the census names real modules
            self.assertTrue((ROOT / (name.replace(".", "/") + ".py")).exists(), name)

    # modules whose SQL names a biz comms table but reads none of its comms columns, or reads
    # it through the guarded views (which open them): each with why
    NO_TEXT = {
        "operating.pg.business_comms": "the builder; its reads are handle existence checks",
        "operating.pg.record_history": "handle existence",
        "operating.pg.comms_search": "the guarded views; one handle check",
        "operating.pg.mail_calendar": "writes meetings; its attachment read takes no name",
        "operating.search.oldmail_leg": "handles and door columns",
        "operating.read_ceiling": "the guarded views (plx.sql)",
        "operating.pg.sql_views": "makes the views",
        "operating.pg.sql_narrow": "handles and word-index lookup; gated through guarded view",
        "operating.pg.business_views_supply": "handles and object_ids only",
        "operating.pg.business_views_links": "handles, party and record arrays and the excluded flag of the parent email; no text column",
        "operating.needs_rank": "author_kind and is_bulk flags only",
        "operating.numbers_checks": "dates, mailbox counts, and message ids only",
        "operating.record_quality": "handles and timestamps only",
        "operating.ontology_tools_sql": "handle and object_ids joins only; comms text read via guarded views",
        "operator_api.briefs": "one handle and exclusion check (no comms column)",
        "operating.autopilot_decide": "handles with the is_bulk / author_kind flags only",
        "operating.known_domains": "sender_domain and domains (not comms columns) only",
        "operating.mail_layout": "the layout measure: attachment handles and records arrays only",
    }

    def test_every_direct_reader_of_the_message_tables_opens_them_or_is_listed(self):
        import re
        rx = re.compile(r"(?<!DELETE )\b(?:FROM|JOIN)\s+(?:biz|\{[A-Za-z_.]+\})\."
                        r"(?:emails|teams_messages|attachments|sharepoint_files|meetings)\b")
        guarded = re.compile(r"\{(?:dst|person|person_schema|guarded|g)\}\.")
        pending = set(comms.PENDING["biz.emails.said"])
        unlisted = []
        for path in sorted([*ROOT.glob("operating/**/*.py"), *ROOT.glob("operator_api/**/*.py")]):
            rel = path.relative_to(ROOT)
            name = ".".join(rel.with_suffix("").parts)
            if "tests" in rel.parts or rel.parts[:2] == ("operating", "crypto"):
                continue
            text = path.read_text("utf-8")
            if "comms.relation(" in text:   # opens where its statements are put together
                continue
            hits = [m for m in rx.finditer(text) if not guarded.search(m.group(0))]
            if hits and name not in pending and name not in self.NO_TEXT:
                unlisted.append(name)
        self.assertEqual(unlisted, [])

    def test_no_module_shadows_the_opening_helper_it_imports(self):
        """A reader that imports ``body_col`` under a short name must not define that name
        again (learning_signals had its own ``_body``: the import was shadowed, 11-30)."""
        import re
        clash = []
        for path in sorted([*ROOT.glob("operating/**/*.py"), *ROOT.glob("operator_api/**/*.py")]):
            text = path.read_text("utf-8")
            for alias in re.findall(r"^from operating\.crypto\.comms import body_col as (\w+)$",
                                    text, re.M):
                if re.search(rf"^(?:def|class) {alias}\b|^{alias}\s*=", text, re.M):
                    clash.append(f"{path.relative_to(ROOT)}: {alias}")
        self.assertEqual(clash, [])


def _pg_config() -> str | None:
    found = shutil.which("pg_config")
    if not found or not shutil.which("gcc"):
        return None
    inc = subprocess.run([found, "--includedir-server"], capture_output=True, text=True)
    return found if inc.returncode == 0 and Path(inc.stdout.strip(), "postgres.h").exists() \
        else None


def build_extension(work: Path) -> Path:
    """plx_aead.so built from deploy/pg/plx_aead into ``work`` (the server's headers)."""
    pgc = _pg_config()
    so = work / "plx_aead.so"
    q = lambda *a: subprocess.check_output([pgc, *a], text=True).strip()   # noqa: E731
    subprocess.check_call(["gcc", "-O2", "-fPIC", "-shared", "-Wall", "-Werror",
                           "-I", q("--includedir-server"), "-I", q("--includedir"),
                           str(EXT / "plx_aead.c"), "-L", q("--libdir"),
                           f"-Wl,-rpath,{q('--libdir')}", "-lcrypto", "-o", str(so)])
    return so


def extension_sql(so: Path) -> str:
    """The extension's SQL script as CREATE EXTENSION runs it (MODULE_PATHNAME = the build)."""
    text = (EXT / "plx_aead--1.0.sql").read_text("utf-8")
    text = "\n".join(line for line in text.splitlines() if not line.startswith("\\echo"))
    return text.replace("MODULE_PATHNAME", str(so))


def key_host(c) -> None:
    """``c``'s session as the primary's: the extension loaded, plx_aead.key_host on (a
    superuser's session; on the box: its own conf.d file), bind parameters never logged."""
    c.execute("SELECT plx_crypto_loaded()")
    c.execute("SET plx_aead.key_host = on; SET log_parameter_max_length = 0; "
              "SET log_parameter_max_length_on_error = 0")
    c.commit()


@unittest.skipUnless(_pg_config(), "needs gcc and the Postgres server headers (run on a Spark)")
class InDatabaseTest(unittest.TestCase):
    """One throwaway database: the extension, the setup's objects, keys under the dev
    provider, a ``plx_sql_reader``-like role that reads through a view."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.crypto import comms_keys, comms_setup
        from operating.crypto.local import LOCAL_DEV_FLAG, LocalDevProvider
        from operating.pg import scratch_db
        cls.work = Path(tempfile.mkdtemp(prefix="comms-crypto-"))
        cls.so = build_extension(cls.work)
        scratch_db.use_test_cluster()
        cls.db, cls.dsn = scratch_db.create_db()
        cls.reader = f"plx_test_reader_{os.getpid()}"
        os.environ[LOCAL_DEV_FLAG] = "1"
        keyfile = LocalDevProvider.create_key_file(cls.work / "dev.json", ["comms-kek"])
        cls.admin = psycopg.connect(cls.dsn, autocommit=True)
        cls.admin.execute(extension_sql(cls.so))
        # the setup without its first statement (which wants CREATE EXTENSION's catalog row)
        cls.admin.execute(comms_setup.DDL + comms_setup.grants())
        cls.admin.execute(f"CREATE ROLE {cls.reader} NOLOGIN")
        cls.admin.execute(f"GRANT USAGE ON SCHEMA crypto TO {cls.reader}")
        cls.admin.execute(f"GRANT EXECUTE ON FUNCTION crypto.comms_dek(bytea), crypto.comms_deks(), "
                          f"{', '.join(comms_setup.EXT_OPEN)} TO {cls.reader}")
        cls.store = comms_keys.PgCommsKeyStore(lambda: psycopg.connect(cls.dsn))
        ring = KeyRing(cls.store, LocalDevProvider(keyfile), {DataClass.COMMS: "comms-kek"},
                       DekCache())
        cls.keys = comms_keys.CommsKeys(ring, cls.store, refresh=0)
        comms_keys.set_runtime(cls.keys)
        cls.ck = comms_keys

    @classmethod
    def tearDownClass(cls):
        from operating.pg import scratch_db
        cls.ck.set_runtime(None)
        cls.admin.execute(f"DROP OWNED BY {cls.reader}")
        cls.admin.close()
        scratch_db.drop_db(cls.db)
        with scratch_db.admin() as a:
            a.execute(f"DROP ROLE IF EXISTS {cls.reader}")
        shutil.rmtree(cls.work, ignore_errors=True)

    def conn(self, keys: bool = True, host: bool = True, **kwargs):
        """A session; ``host``: as on the primary (plx_aead.key_host on, bind parameters never
        logged: what the setup pins for the loading roles); ``keys``: a writer's
        database-open key loaded."""
        import psycopg
        c = psycopg.connect(self.dsn, **kwargs)
        self.addCleanup(c.close)
        if host:
            key_host(c)
        if keys:
            self.assertTrue(comms.attach(c, WRITER))
        return c

    def test_python_and_database_open_what_the_other_sealed(self):
        col = comms.column("biz.emails", "said")
        scopes = self.keys.prepare([("mbx:a@x", "2026-10"), ("mbx:b@x", "2026-11")])
        texts = ["plain ascii", "Ünïcødé — 日本語 🚚", "", "x" * 70_000]
        c = self.conn()
        c.execute("CREATE TABLE t (handle text, audience_keys text[], received_at timestamptz, "
                  "said text)")
        sealed = [self.ck.seal_text(self.keys, col, f"h{i}", scopes["mbx:a@x"], "2026-10", t)
                  for i, t in enumerate(texts)]
        for i, s in enumerate(sealed):
            self.assertTrue(s.startswith(comms.TEXT_MARK))
            if texts[i]:
                self.assertNotIn(texts[i][:8], s)
            c.execute("INSERT INTO t VALUES (%s, '{mbx:a@x}', '2026-10-05', %s)", (f"h{i}", s))
        got = [r[0] for r in c.execute(
            "SELECT plx_open_text(said, 'biz.emails', 'said', handle) FROM t ORDER BY "
            "handle::text COLLATE \"C\"").fetchall()]
        self.assertEqual(sorted(got), sorted(texts))
        # sealed in the database (the builders' path), opened in Python and in SQL
        c.execute("INSERT INTO t VALUES ('db1', '{mbx:b@x}', '2026-11-02 12:00Z', NULL)")
        expr = comms.sealed("%(v)s", "biz.emails", "said", "t", REHEARSE)
        c.execute(f"UPDATE t SET said = {expr} WHERE handle = 'db1'", {"v": "ordered 40 drums"})
        stored = c.execute("SELECT said FROM t WHERE handle = 'db1'").fetchone()[0]
        self.assertTrue(stored.startswith(comms.TEXT_MARK))
        self.assertEqual(self.ck.open_value(self.keys, col, "db1", stored), "ordered 40 drums")
        # the key it used is the (scope, month) of the row, with a database-open wrapping
        dek = self.ck.parse_header(__import__("base64").b64decode(stored[1:])).dek_id
        rec, dok_id, blob = self.store.db_row(dek)
        self.assertEqual((rec.scope, rec.period), (scopes["mbx:b@x"], "2026-11"))
        self.assertIsNotNone(blob)
        # a value not sealed reads as stored (rows from before the switch); NULL stays NULL
        self.assertEqual(c.execute("SELECT plx_open_text('as stored', 'biz.emails', 'said', 'h')"
                                   ).fetchone()[0], "as stored")
        self.assertIsNone(c.execute("SELECT plx_open_text(NULL, 'biz.emails', 'said', 'h')"
                                    ).fetchone()[0])
        zbody = zlib.compress("whole message text".encode())
        self.assertEqual(bytes(c.execute(
            "SELECT plx_open_body(%s, 'ontology.text_chunks', 'body', '7')", (zbody,)
        ).fetchone()[0]), zbody)
        scope = self.keys.prepare([("team:1", "2026-09")])["team:1"]
        env = self.ck.seal_body(self.keys, "7", scope, "2026-09", zbody)
        self.assertEqual(bytes(c.execute(
            "SELECT plx_open_body(%s, 'ontology.text_chunks', 'body', '7')", (env,)
        ).fetchone()[0]), zbody)
        self.assertEqual(self.ck.open_value(self.keys, comms.column("ontology.text_chunks", "body"),
                                            "7", env), zbody)

    def test_fails_closed(self):
        import psycopg
        col = comms.column("biz.emails", "subject")
        scope = self.keys.prepare([("mbx:c@x", "2026-08")])["mbx:c@x"]
        s = self.ck.seal_text(self.keys, col, "h1", scope, "2026-08", "quote for 12 pallets")
        cases = {
            "no session key": (False, s, "h1", "subject"),
            "moved to another row": (True, s, "h2", "subject"),
            "moved to another column": (True, s, "h1", "said"),
            "tampered": (True, s[:-6] + ("A" if s[-6] != "A" else "B") + s[-5:], "h1", "subject"),
            "marked but not base64": (True, comms.TEXT_MARK + "!!!!", "h1", "subject"),
            "marked but not an envelope": (True, comms.TEXT_MARK + "AAAA", "h1", "subject"),
        }
        for name, (keys, value, row, column) in cases.items():
            with self.subTest(name):
                c = self.conn(keys=keys)
                with self.assertRaises(psycopg.Error):
                    c.execute("SELECT plx_open_text(%s, 'biz.emails', %s, %s)",
                              (value, column, row)).fetchone()
        # Python: a batch keeps every other row and names the one that did not open
        got = self.ck.open_values(self.keys, col, [("h1", s), ("h2", s), ("h3", "plain")])
        self.assertEqual(got[0], "quote for 12 pallets")
        self.assertIsInstance(got[1], Unreadable)
        self.assertEqual(got[2], "plain")
        with self.assertRaises(CryptoError):
            self.ck.open_value(self.keys, col, "h2", s)
        # a database seal with no key for the scope and month refuses (never writes plain)
        c = self.conn()
        with self.assertRaises(psycopg.Error):
            c.execute("SELECT plx_seal_text('x', 'biz.emails', 'said', 'h', 'c000000000000000000000000', "
                      "'1999-01')").fetchone()
        c = self.conn()
        with self.assertRaises(psycopg.Error):
            c.execute("SELECT plx_seal_text('x', 'biz.emails', 'said', 'h', NULL, '2026-08')"
                      ).fetchone()

    def test_reader_role_opens_through_a_view_and_nothing_more(self):
        import psycopg
        col = comms.column("biz.teams_messages", "said")
        scope = self.keys.prepare([("teams:chat:9", "2026-07")])["teams:chat:9"]
        c = self.conn()
        c.execute("CREATE TABLE tm (handle text, said text)")
        c.execute("INSERT INTO tm VALUES ('m1', %s)",
                  (self.ck.seal_text(self.keys, col, "m1", scope, "2026-07", "see you at 3"),))
        c.execute("CREATE VIEW tm_v AS SELECT handle, plx_open_text(said, 'biz.teams_messages', "
                  "'said', handle) AS said FROM tm")
        c.execute(f"GRANT SELECT ON tm_v TO {self.reader}")
        c.commit()
        c.execute(f"SET ROLE {self.reader}")
        self.assertEqual(c.execute("SELECT said FROM tm_v WHERE said ILIKE '%at 3%'").fetchone()[0],
                         "see you at 3")
        # the role keeps the session's key through RESET ALL, cannot see it, load or drop it,
        # and cannot read the key table
        c.execute("RESET ALL")
        self.assertEqual(c.execute("SELECT said FROM tm_v").fetchone()[0], "see you at 3")
        for sql in ("SHOW plx_aead.session", "SELECT current_setting('plx_aead.session')",
                    "SELECT plx_crypto_clear()", "SELECT plx_crypto_set_session('\\x00'::bytea)",
                    "SELECT set_config('plx_aead.session', '', false)",
                    "SELECT count(*) FROM crypto.data_keys", "SELECT * FROM tm"):
            with self.subTest(sql):
                with self.assertRaises(psycopg.Error):
                    c.execute(sql).fetchall()
                c.rollback()
                c.execute(f"SET ROLE {self.reader}")
        names = [r[0] for r in c.execute("SELECT name FROM pg_settings").fetchall()]
        self.assertNotIn("plx_aead.session", names)

    def test_builder_writes_comms_columns_sealed_and_nothing_else_changes(self):
        """The refresh's sealed write (``business_comms._seal_prepare`` + ``_sealed_select``)
        over a table of ``biz.attachments``' real shape: the name sealed under the row's
        audience and month, opened back to what was staged; every other column as staged;
        off writes the staged row itself."""
        from unittest import mock
        from operating.pg import business_comms as bc
        spec = bc.SPECS["attachments"]
        cols = bc.columns(bc.bv.VIEWS["attachments"])
        c = self.conn()
        ddl = ", ".join(f'"{n}" {t}' for n, t in cols)
        c.execute(f"CREATE TEMP TABLE cm_rows ({ddl})")
        c.execute(f"CREATE TABLE att ({ddl})")
        names = [n for n, _ in cols]
        row = {n: None for n in names}
        row.update(name="Q-1234 pallet quote.pdf", handle="graph-mail://m/1#attachment=a",
                   audience_keys=["mailbox:ops@x"], seen_at="2026-11-03T10:00:00Z",
                   mailbox="ops@x", object_ids=["Attachment:1"])
        c.execute(f"INSERT INTO cm_rows ({', '.join(chr(34) + n + chr(34) for n in names)}) "
                  f"VALUES ({', '.join(['%s'] * len(names))})", [row[n] for n in names])
        # the builder is a writer process (its sessions hold the database-open key)
        for env, sealed in ((OFF, False), ({**REHEARSE, comms.KEYS_ENV: "writer"}, True)):
            with mock.patch.dict(os.environ, env):
                c.execute("TRUNCATE att")
                self.assertEqual(bc._seal_prepare(c, spec, "cm_rows"), ["name"] if sealed else [])
                c.execute(f"INSERT INTO att SELECT {bc._sealed_select(spec, 's')} FROM cm_rows s")
            stored = c.execute("SELECT name FROM att").fetchone()[0]
            self.assertEqual(stored.startswith(comms.TEXT_MARK), sealed)
            got = c.execute("SELECT plx_open_text(name, 'biz.attachments', 'name', handle) FROM att"
                            ).fetchone()[0]
            self.assertEqual(got, "Q-1234 pallet quote.pdf")
            self.assertEqual(c.execute(
                "SELECT count(*) FROM att a JOIN cm_rows s USING (handle) WHERE (to_jsonb(a) - "
                "'name') = (to_jsonb(s) - 'name')").fetchone()[0], 1)
        dek = self.ck.parse_header(__import__("base64").b64decode(stored[1:])).dek_id
        rec = self.store.get(dek)
        scope = self.store.scopes(["mailbox:ops@x"])["mailbox:ops@x"]
        self.assertEqual((rec.scope, rec.period), (scope, "2026-11"))

    def test_operator_door_reads_opened_text_only_while_open_and_recorded(self):
        import json
        import psycopg
        from operating.crypto import comms_setup
        from operating.crypto.errors import AccessDenied, AuditError
        from operating.crypto.operator_door import FileAuditSink
        from tools.plx_door import SqlDoor
        col = comms.column("biz.emails", "subject")
        scope = self.keys.prepare([("mbx:door@x", "2026-06")])["mbx:door@x"]
        c = self.conn(keys=False)
        c.execute("CREATE SCHEMA IF NOT EXISTS biz")
        c.execute("CREATE TABLE IF NOT EXISTS biz.emails (handle text, subject text, said text)")
        c.execute("INSERT INTO biz.emails VALUES ('d1', %s, NULL)",
                  (self.ck.seal_text(self.keys, col, "d1", scope, "2026-06", "drum quote"),))
        with c.transaction():
            c.execute(comms_setup.door_ddl())
        c.commit()
        policy, log = self.work / "door.json", self.work / "door.jsonl"
        door = SqlDoor(None, policy, FileAuditSink(log))
        sql = "SELECT handle, subject FROM plx_door.emails() WHERE subject ILIKE '%drum%'"
        def connect():
            got = psycopg.connect(self.dsn)
            key_host(got)       # the door runs on the primary, as a writer
            return got
        with self.assertRaises(AccessDenied):            # no policy file: the door is shut
            door.sql("claude-code", "check", sql, connect)
        policy.write_text(json.dumps({"enabled": True, "principals": ["claude-code"]}))
        with self.assertRaises(AccessDenied):            # not a door principal
            door.sql("someone", "check", sql, connect)

        class Out(list):
            def write(self, text):
                self.append(text)
        out = Out()
        self.assertEqual(door.sql("claude-code", "check the quote", sql, connect, out), 1)
        self.assertEqual("".join(out), "handle\tsubject\nd1\tdrum quote\n")
        events = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([e["action"] for e in events], ["sql", "sql_done"])
        self.assertEqual((events[0]["principal"], events[0]["statement"], events[1]["rows"]),
                         ("claude-code", sql, 1))
        self.assertNotIn("drum quote", log.read_text())  # the record names what, never values
        policy.write_text(json.dumps({"enabled": False, "principals": ["claude-code"]}))
        with self.assertRaises(AccessDenied):            # the switch: the next read refused
            door.sql("claude-code", "check", sql, connect)
        policy.write_text(json.dumps({"enabled": True, "principals": ["claude-code"]}))

        class Broken:
            def record(self, event):
                raise OSError("disk full")
        with self.assertRaises(AuditError):              # no record, no read
            SqlDoor(None, policy, Broken()).sql("claude-code", "check", sql, connect)
        # a raw login without the door reads ciphertext only
        raw = self.conn(keys=False).execute("SELECT subject FROM biz.emails").fetchone()[0]
        self.assertTrue(raw.startswith(comms.TEXT_MARK))

    def test_text_conditions_ask_the_candidate_index_and_answer_exactly(self):
        """The planner hook asks the sealed candidate index about
        ILIKE / LIKE / = (and ANY, OR, an AND inside an OR, an OR with another kind of
        condition) on an opened column; the rows it names (by plx_handle_id) and every row
        past its watermark are the only ones opened and rechecked, so every answer equals the
        plaintext's, including a row written after the index was made. "all" (no 3-character
        literal run), NOT, a regex: as written. An index that does not answer, or answers
        without a watermark: as written, and a warning says so."""
        import hashlib
        from tools.sealed_candidates_stub import handle_id, memory_answer, serve
        col = comms.column("biz.emails", "subject")
        scope = self.keys.prepare([("mbx:cand@x", "2026-05")])["mbx:cand@x"]
        texts = {f"c{i}": t for i, t in enumerate(
            ["Croda invoice 12", "re: CRODA pallets", "drum quote", "Quote: drums x40",
             "100% cotton", "croda", "under_score name", None])}
        late = {"c8": "croda drums, written after the index"}
        c = self.conn()
        c.execute("CREATE TABLE ce (handle text, subject text, plain text, at timestamptz, "
                  "tag int)")
        for i, (h, t) in enumerate({**texts, **late}.items()):
            c.execute("INSERT INTO ce VALUES (%s, %s, %s, %s, %s)", (
                h, self.ck.seal_text(self.keys, col, h, scope, "2026-05", t), t,
                "2026-05-02" if h in late else "2026-05-01", i % 3))
        c.execute("CREATE INDEX ON ce (plx_handle_id(handle))")
        c.execute("CREATE VIEW ce_v AS SELECT handle, plx_open_text(subject, 'biz.emails', "
                  "'subject', handle) AS subject, at, tag FROM ce")
        c.commit()
        self.assertEqual(c.execute("SELECT plx_handle_id('c1')").fetchone()[0], handle_id("c1"))
        self.assertEqual(handle_id("c1"), int.from_bytes(
            hashlib.sha256(b"c1").digest()[:8], "big", signed=True))
        indexed = {"biz.emails": {h: {"subject": t} for h, t in texts.items() if t is not None}}
        wm = {"biz.emails": {"column": "at", "value": "2026-05-01 00:00:00+00"}}
        notices = []
        c.add_notice_handler(lambda d: notices.append(d.message_primary))
        cases = {   # condition -> narrowed?
            "subject ILIKE '%croda%'": True,
            "subject LIKE 'Quote%'": True,
            "subject = 'drum quote'": True,
            "subject ILIKE '%nothing here%'": True,
            "subject ILIKE ANY (ARRAY['%drum%', '%pallet%'])": True,
            "(subject ILIKE '%croda%' OR subject ILIKE '%cotton%')": True,
            "subject ILIKE '%100\\%%'": True,
            "(subject ILIKE '%croda%' AND subject ILIKE '%pallet%' OR subject ILIKE '%drum%')": True,
            "(subject ILIKE '%croda%' OR handle = 'c2')": True,       # relaxed, not covered
            "(tag = 1 OR subject ILIKE '%quote%') AND at IS NOT NULL": True,
            "subject ILIKE '%o%'": False,                     # "all": no 3-character run
            "(subject ILIKE '%o%' OR handle = 'c2')": False,
            "NOT subject ILIKE '%croda%'": False,
            "subject ~* 'croda'": False,
        }
        for version, ids in (("v2 ids", True), ("v1 handles", False)):
            sock = str(self.work / f"cand-{int(ids)}.sock")
            srv = serve(sock, memory_answer(indexed, wm, ids=ids))
            self.addCleanup(srv.close)
            c.execute(f"SET plx_aead.candidate_socket = '{sock}'")
            for cond, narrowed in cases.items():
                with self.subTest(version, cond=cond):
                    want = sorted(r[0] for r in c.execute(
                        f"SELECT handle FROM ce WHERE {cond.replace('subject', 'plain')}"))
                    got = sorted(r[0] for r in c.execute(f"SELECT handle FROM ce_v WHERE {cond}"))
                    plan = " ".join(r[0] for r in c.execute(
                        f"EXPLAIN SELECT handle FROM ce_v WHERE {cond}").fetchall())
                    self.assertEqual(got, want)
                    self.assertEqual("plx_handle_id(" in plan, narrowed, plan)
            self.assertIn("c8", [r[0] for r in c.execute(
                "SELECT handle FROM ce_v WHERE subject ILIKE '%croda%'")])   # past the watermark
        self.assertEqual(notices, [])
        for where, why in ((str(self.work / "absent.sock"), "no index"),
                           (str(self.work / "no-wm.sock"), "no watermark")):
            if why == "no watermark":
                self.addCleanup(serve(where, memory_answer(indexed)).close)
            with self.subTest(why):
                notices.clear()
                c.execute(f"SET plx_aead.candidate_socket = '{where}'")
                got = sorted(r[0] for r in c.execute(
                    "SELECT handle FROM ce_v WHERE subject ILIKE '%croda%'"))
                self.assertEqual(got, ["c0", "c1", "c5", "c8"])     # as written: exact, and said so
                self.assertTrue(any("sealed_search_fallback" in n for n in notices), notices)
        with self.subTest("a pattern too long to ask"):
            notices.clear()
            c.execute(f"SET plx_aead.candidate_socket = '{self.work / 'cand-1.sock'}'")
            long = "%croda" + "x" * 1100 + "%"
            self.assertEqual(c.execute(f"SELECT count(*) FROM ce_v WHERE subject ILIKE '{long}'"
                                       ).fetchone()[0], 0)
            self.assertTrue(any("too long" in n for n in notices), notices)
        c.rollback()

    def test_a_reader_pack_opens_its_scopes_only_with_workers_and_once_per_connection(self):
        """Design review C1 (12-01): a reader's session holds the data keys of its own scopes
        (``reader_pack``), never the database-open key. Its values open, in the backend and in
        parallel workers; a value of another scope raises (never opens); a session with no
        pack opens nothing; the pack is loaded once per connection per reader."""
        import psycopg
        col = comms.column("biz.emails", "said")
        pairs = [(f"mbx:pk{i}@x", f"2026-{1 + i % 12:02d}") for i in range(40)]
        scopes = self.keys.prepare(pairs)
        mine = {scopes[src] for src, _ in pairs[:30]}
        admin = self.conn()
        admin.execute("CREATE TABLE pk (handle text, said text, plain text, scope text)")
        rows = []
        for n in range(3000):
            src, period = pairs[n % len(pairs)]
            text = f"note {n} " + ("pallet-77 " if n % 5 == 0 else "") + "end"
            rows.append((f"p{n}", self.ck.seal_text(self.keys, col, f"p{n}", scopes[src], period,
                                                    text), text, scopes[src]))
        with admin.cursor().copy("COPY pk FROM STDIN") as cp:
            for r in rows:
                cp.write_row(r)
        admin.execute("ANALYZE pk")
        admin.commit()
        opened = "plx_open_text(said, 'biz.emails', 'said', handle)"
        reader = self.conn(keys=False)
        with self.assertRaises(psycopg.Error):         # no pack, no DOK: nothing opens
            reader.execute(f"SELECT {opened} FROM pk LIMIT 1").fetchall()
        reader.rollback()
        pack = self.keys.reader_pack(mine)
        self.assertEqual(len(pack) % 73, 0)
        calls = []
        tag = comms.attach_reader(reader, "r1", lambda: calls.append(1) or pack, READ_ALL)
        self.assertEqual(comms.attach_reader(reader, "r1", lambda: calls.append(1) or pack,
                                             READ_ALL), tag)
        self.assertEqual(len(calls), 1)                 # kept on the connection
        # outside a transaction naming the reader (another borrower of a pooled connection, a
        # read that is not the door's) the pack opens nothing
        with self.assertRaisesRegex(psycopg.Error, "not open to this transaction"):
            reader.execute(f"SELECT {opened} FROM pk WHERE scope = ANY(%s) LIMIT 1",
                           (sorted(mine),)).fetchall()
        reader.rollback()
        with reader.transaction():
            reader.execute("SELECT set_config(%s, %s, true)", (comms.READER_SETTING, tag))
            self.assertEqual(reader.execute(
                f"SELECT count(*) FROM pk WHERE scope = ANY(%s) AND {opened} IS DISTINCT FROM "
                "plain", (sorted(mine),)).fetchone()[0], 0)
        with self.assertRaisesRegex(psycopg.Error, "not open to this transaction"):
            reader.execute(f"SELECT {opened} FROM pk WHERE scope = ANY(%s) LIMIT 1",
                           (sorted(mine),)).fetchall()      # the transaction ended: shut again
        reader.rollback()
        reader.execute(f"SET {comms.READER_SETTING} = '{tag}'")
        reader.execute("SET parallel_setup_cost = 0; SET parallel_tuple_cost = 0; "
                       "SET min_parallel_table_scan_size = 0; "
                       "SET max_parallel_workers_per_gather = 4")
        q = (f"SELECT count(*) FROM pk WHERE scope = ANY(%s) AND {opened} ILIKE '%%pallet-77%%'")
        plan = "\n".join(r[0] for r in reader.execute(
            "EXPLAIN (ANALYZE, COSTS OFF) " + q, (sorted(mine),)).fetchall())
        self.assertIn("Workers Launched", plan)
        self.assertNotIn("Workers Launched: 0", plan)
        self.assertEqual(reader.execute(q, (sorted(mine),)).fetchone()[0], admin.execute(
            "SELECT count(*) FROM pk WHERE scope = ANY(%s) AND plain ILIKE '%%pallet-77%%'",
            (sorted(mine),)).fetchone()[0])
        self.assertEqual(reader.execute(
            f"SELECT count(*) FROM pk WHERE scope = ANY(%s) AND {opened} IS DISTINCT FROM plain",
            (sorted(mine),)).fetchone()[0], 0)
        with self.assertRaisesRegex(psycopg.Error, "holds no key for that value"):
            reader.execute(f"SELECT count({opened}) FROM pk WHERE NOT scope = ANY(%s)",
                           (sorted(mine),)).fetchall()
        reader.rollback()
        with self.assertRaises(psycopg.Error):         # a pack that is not whole keys
            reader.execute("SELECT plx_crypto_set_keys(%s, %s)", (pack[:-1], tag)).fetchall()
        reader.rollback()

    def test_a_pack_beside_the_database_open_key_never_falls_back_to_it(self):
        """Design review 12-01 C1 repair: a session holding a reader's pack AND the
        database-open key (forced in by a superuser; the loaders themselves make the two
        exclusive) opens its pack's scopes and refuses every other scope; loading a pack drops
        the database-open key from the session."""
        import psycopg
        col = comms.column("biz.emails", "said")
        scopes = self.keys.prepare([("mbx:fb1@x", "2026-03"), ("mbx:fb2@x", "2026-03")])
        mine, other = scopes["mbx:fb1@x"], scopes["mbx:fb2@x"]
        c = self.conn()                                 # a writer: the DOK
        c.execute("CREATE TABLE fb (handle text, said text)")
        c.execute("INSERT INTO fb VALUES ('a', %s), ('b', %s)",
                  (self.ck.seal_text(self.keys, col, "a", mine, "2026-03", "mine"),
                   self.ck.seal_text(self.keys, col, "b", other, "2026-03", "other")))
        c.commit()
        q = "SELECT plx_open_text(said, 'biz.emails', 'said', handle) FROM fb WHERE handle = %s"
        self.assertEqual(c.execute(q, ("b",)).fetchone()[0], "other")
        c.commit()
        tag = comms.attach_reader(c, "fb", lambda: self.keys.reader_pack([mine]), READ_ALL)
        c.execute("SELECT set_config(%s, %s, false)", (comms.READER_SETTING, tag))
        self.assertEqual(c.execute("SELECT plx_crypto_loaded()").fetchone()[0], 1)  # no DOK
        # both at once, by force: the pack decides, never the DOK
        c.execute("SELECT set_config('plx_aead.session', %s, false)",
                  (self.keys.session_pack().hex(),))
        c.execute(q, ("x",))                            # the setting itself is accepted
        self.assertEqual(c.execute(q, ("a",)).fetchone()[0], "mine")
        with self.assertRaisesRegex(psycopg.Error, "holds no key for that value"):
            c.execute(q, ("b",)).fetchone()
        c.rollback()

    def test_keys_load_only_on_the_key_host_with_parameters_unlogged_and_as_parameters(self):
        """Design review 12-01: no key is sent to a server that is not the key host
        (``plx_aead.key_host``, the primary's own configuration; a hot standby is refused by
        the same check: RecoveryInProgress) or where a bind parameter could be logged; the
        refusal comes before the key leaves the process. A key goes as a bind parameter even
        on a connection made with a client-side-binding cursor (never statement text)."""
        import psycopg
        admin = self.admin
        for name, setup in (("not the key host", "SET log_parameter_max_length = 0"),
                            ("parameters logged", "SET plx_aead.key_host = on; "
                             "SET log_parameter_max_length = -1"),
                            ("parameters logged on error", "SET plx_aead.key_host = on; "
                             "SET log_parameter_max_length = 0; "
                             "SET log_parameter_max_length_on_error = 64")):
            with self.subTest(name):
                c = self.conn(keys=False, host=False)
                c.execute("SELECT plx_crypto_loaded()")
                c.execute(setup)
                c.commit()
                with self.assertRaises(comms.CommsConfigError):
                    comms.attach(c, WRITER)
                pid = c.info.backend_pid
                last = admin.execute("SELECT query FROM pg_stat_activity WHERE pid = %s",
                                     (pid,)).fetchone()[0]
                self.assertIn("plx_crypto_may_load", last)   # nothing after the question
                c.rollback()
                if "on error" not in name:   # (there a refused key would be logged: not sent)
                    with self.assertRaisesRegex(psycopg.Error, "comms keys|key_host|log"):
                        c.execute("SELECT plx_crypto_set_session(%s)",   # the loader checks too
                                  (self.keys.session_pack(),)).fetchone()
                    c.rollback()
                self.assertEqual(c.execute("SELECT plx_crypto_loaded()").fetchone()[0], 0)
        c = self.conn(keys=False, autocommit=True, cursor_factory=psycopg.ClientCursor)
        pack = self.keys.reader_pack()
        comms.attach_reader(c, "bind", lambda: pack, READ_ALL)
        last = admin.execute("SELECT query FROM pg_stat_activity WHERE pid = %s",
                             (c.info.backend_pid,)).fetchone()[0]
        self.assertIn("plx_crypto_set_keys($1, $2)", last)
        self.assertNotIn(pack[:16].hex(), last)

    def test_the_door_opens_the_readers_audiences_and_nothing_else(self):
        """``attach_door`` with a reader's audience keys: values of those audiences open
        inside the door's transaction; another audience's raise; another reader taking the
        connection replaces the pack; a reader with no audience holds nothing."""
        import psycopg
        col = comms.column("biz.emails", "said")
        scopes = self.keys.prepare([("mbx:door-a@x", "2026-04"), ("mbx:door-b@x", "2026-04")])
        c = self.conn()
        c.execute("CREATE TABLE dr (handle text, aud text, said text)")
        for h, aud in (("a1", "mbx:door-a@x"), ("b1", "mbx:door-b@x")):
            c.execute("INSERT INTO dr VALUES (%s, %s, %s)",
                      (h, aud, self.ck.seal_text(self.keys, col, h, scopes[aud], "2026-04", h)))
        c.commit()
        q = "SELECT plx_open_text(said, 'biz.emails', 'said', handle) FROM dr WHERE handle = %s"

        def read(settings, handle):
            with c.transaction():
                for k, v in settings.items():
                    c.execute("SELECT set_config(%s, %s, true)", (k, v))
                return c.execute(q, (handle,)).fetchone()[0]
        a = comms.attach_door(c, ["mbx:door-a@x", "mbx:nothing-sealed@x"], READ_ALL)
        self.assertEqual(read(a, "a1"), "a1")
        with self.assertRaisesRegex(psycopg.Error, "holds no key"):
            read(a, "b1")
        b = comms.attach_door(c, ["mbx:door-b@x"], READ_ALL)
        self.assertEqual(read(b, "b1"), "b1")
        for settings in (a, b):                     # a's tag no longer opens anything
            with self.assertRaises(psycopg.Error):
                read(settings, "a1")
        none = comms.attach_door(c, [], READ_ALL)
        self.assertEqual(c.execute("SELECT plx_crypto_loaded()").fetchone()[0], 0)
        with self.assertRaises(psycopg.Error):
            read(none, "a1")

    def test_a_decrypting_scan_keeps_its_workers_and_every_row(self):
        """Many scopes and months, opened by parallel workers (each reads its keys' rows
        itself) and then by one backend past its bulk-load point (2,048 keys met: every key is
        loaded at once): the count matches the plaintext both ways, the first plan is
        parallel."""
        col = comms.column("biz.emails", "said")
        pairs = [(f"mbx:{i // 12}@x", f"2026-{1 + i % 12:02d}") for i in range(2100)]
        scopes = self.keys.prepare(pairs)
        c = self.conn()
        c.execute("CREATE TABLE em (handle text, said text, plain text)")
        rows = []
        for n in range(6000):
            src, period = pairs[n % len(pairs)]
            text = f"message {n} " + ("needle-po100 " if n % 7 == 0 else "") + "regards"
            rows.append((f"e{n}", self.ck.seal_text(self.keys, col, f"e{n}", scopes[src], period,
                                                    text), text))
        with c.cursor().copy("COPY em FROM STDIN") as cp:
            for r in rows:
                cp.write_row(r)
        c.execute("ANALYZE em")
        c.commit()
        c.execute("SET parallel_setup_cost = 0; SET parallel_tuple_cost = 0; "
                  "SET min_parallel_table_scan_size = 0; SET max_parallel_workers_per_gather = 4")
        q = ("SELECT count(*) FROM em WHERE plx_open_text(said, 'biz.emails', 'said', handle) "
             "ILIKE '%needle-po100%'")
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN (ANALYZE, COSTS OFF) " + q).fetchall())
        self.assertIn("Workers Launched", plan)
        self.assertNotIn("Workers Launched: 0", plan)
        self.assertEqual(c.execute(q).fetchone()[0],
                         c.execute("SELECT count(*) FROM em WHERE plain ILIKE '%needle-po100%'"
                                   ).fetchone()[0])
        self.assertEqual(c.execute(
            "SELECT count(*) FROM em WHERE plx_open_text(said, 'biz.emails', 'said', handle) "
            "IS DISTINCT FROM plain").fetchone()[0], 0)
        serial = self.conn()            # a fresh backend, no workers: past the bulk load
        serial.execute("SET max_parallel_workers_per_gather = 0")
        self.assertEqual(serial.execute(
            "SELECT count(*) FROM em WHERE plx_open_text(said, 'biz.emails', 'said', handle) "
            "IS DISTINCT FROM plain").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
