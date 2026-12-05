"""Insights' fast copies on Postgres (``operator_api.insights_fast.Fast``): the copies keep
only the rows the comms door gives any reader, stand under the Ask's names (``emails`` one
row per message, ``email_copies`` one per mailbox copy), follow the people exclusion's stamp,
and fail one statement alone. Moved out of ``test_insights`` (its size).

Evidence label: isolated-fixture."""
from __future__ import annotations

import unittest

from operator_api import insights as ins
from operator_api import models as m
from operator_api.errors import UserFacing
from operator_api.tests.test_insights import ANA, BEN, FAST_SQL, Backend, fast_spec
from operator_api.tests.test_memory import reader
from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None


class FastCopies(unittest.TestCase):
    """insights_fast.Fast on Postgres: the copies keep only the rows the comms door gives
    any reader, follow the people exclusion's stamp, and fail one statement alone."""

    @classmethod
    def setUpClass(cls):
        from operating.pg import business_views as bv
        cls.schema = bv.SCHEMA
        cls.db, cls.dsn = pg_testdb.create_db()

    @classmethod
    def tearDownClass(cls):
        pg_testdb.drop_db(cls.db)

    def setUp(self):
        s = self.schema
        with psycopg.connect(self.dsn) as pg:
            pg.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE; DROP SCHEMA IF EXISTS ontology "
                       f"CASCADE; CREATE SCHEMA {s}; CREATE SCHEMA ontology")
            pg.execute(f"CREATE TABLE {s}.emails (message_id text, sender text, mailbox text, "
                       "received_at timestamptz, handle text, object_ids text[], ver bigint, "
                       "excluded boolean, ai_ok boolean, unit integer)")
            pg.execute(f"CREATE TABLE {s}.staff (name text, email text, person_id text, "
                       "handle text)")
            pg.execute(f"CREATE TABLE {s}.state (view text, built_at text, rows bigint)")
            pg.execute(f"INSERT INTO {s}.state VALUES ('emails', '2026-11-19T05:00:00+00:00', "
                       "10), ('staff', '2026-11-19T04:00:00+00:00', 2)")
            pg.execute("CREATE TABLE ontology.people_excluded_state (exclusion text, built_at "
                       "text, updated_at text, covered_ver bigint)")
            pg.execute("CREATE TABLE ontology.people_excluded_objects (object_id text)")
            pg.execute("INSERT INTO ontology.people_excluded_state VALUES ('ids:x', 'b', 'u1', "
                       "100)")
            pg.execute(f"INSERT INTO {s}.staff VALUES ('Ana', 'ana@plx.example', '{ANA}', "
                       f"'h:ana'), ('Ben', 'ben@plx.example', '{BEN}', 'h:ben')")

    def mail(self, mid, sender, days=1, ver=1, excluded=False, ai_ok=True, handle="h",
             obj=None, mailbox="mb"):
        with psycopg.connect(self.dsn) as pg:
            pg.execute(f"INSERT INTO {self.schema}.emails VALUES (%s, %s, %s, now() - "
                       "make_interval(days => %s), %s, %s, %s, %s, %s, 1)",
                       (mid, sender, mailbox, days, handle and f"{handle}:{mid}:{mailbox}",
                        [obj or f"o:{mid}"], ver, excluded, ai_ok))

    def maker(self, specs, clock=None, role=None):
        from operator_api import insights_fast as f

        def connect():
            conn = psycopg.connect(self.dsn)
            if role:
                conn.execute(f"SET ROLE {role}")
                conn.commit()
            return conn
        return f.Fast(connect, lambda: specs, **({"clock": clock} if clock else {}),
                      fresh=300.0)

    def counts(self, maker, spec):
        got = maker.get(spec)["got"]
        return {r["cells"][0]: r["cells"][1] for r in got["rows"]}

    def test_only_rows_the_door_gives_any_reader_are_counted(self):
        a = "ana@plx.example"
        self.mail("m1", a)
        self.mail("m1", a, mailbox="other")       # a second mailbox's copy: counted once
        self.mail("m2", a, excluded=True)         # in the people exclusion's set at build
        self.mail("m3", a, ai_ok=False)           # names Freightcom
        self.mail("m4", a, ai_ok=None)            # Freightcom not decided yet
        self.mail("m5", a, ver=101)               # a version the exclusion has not decided
        self.mail("m6", a, obj="o:gone")          # its object excluded since the build
        self.mail("m7", a, handle=None)
        self.mail("m8", a, days=40)               # outside the statement's 28 days
        self.mail("m9", a, days=150)              # outside the copied window
        self.mail("b1", "ben@plx.example")
        with psycopg.connect(self.dsn) as pg:
            pg.execute("INSERT INTO ontology.people_excluded_objects VALUES ('o:gone')")
        spec = fast_spec()
        got = self.maker([spec]).get(spec)
        self.assertEqual({r["cells"][0]: r["cells"][1:] for r in got["got"]["rows"]},
                         {"Ana": ["1", ANA], "Ben": ["1", BEN]})
        self.assertEqual(got["got"]["as_of"], "2026-11-19T04:00:00+00:00")   # oldest read
        # the Team rule then keeps a staff reader's own row only
        b = Backend(None, everyone=False, me=frozenset({ANA}))
        shown = ins.result(b, reader("ana"), spec, b.scope, got)
        self.assertEqual(shown.rows, [["Ana", "1"]])

    def test_a_message_is_one_row_of_emails_and_a_copy_one_of_email_copies(self):
        """The copies stand under the Ask's names: ``emails`` one row per message (the one in
        two mailboxes counted once, by ``count(*)``), ``email_copies`` one per mailbox copy
        (whose mailbox), each as the live path's schema answers."""
        from operator_api import insights_fast as f
        a = "ana@plx.example"
        self.mail("m1", a, mailbox=ANA)
        self.mail("m1", a, mailbox=BEN)           # the same message in Ben's mailbox
        self.mail("m2", a, mailbox=ANA)
        sent = fast_spec(sid="sent", sql=(
            "SELECT s.name AS person, count(*) AS n, max(e.copies) AS most, s.person_id FROM "
            "emails e JOIN staff s ON s.email = e.sender WHERE e.received_at >= now() - "
            "interval '28 days' GROUP BY s.name, s.person_id ORDER BY 1"))
        held = fast_spec(sid="held", sql=(
            "SELECT s.name AS person, count(*) AS n, s.person_id FROM email_copies e JOIN "
            "staff s ON s.person_id = e.mailbox WHERE e.received_at >= now() - interval "
            "'28 days' GROUP BY s.name, s.person_id ORDER BY 1"))
        self.assertTrue(f.eligible(sent) and f.eligible(held))
        self.assertEqual(f.views_read(held.sql), ["email_copies", "staff"])
        maker = self.maker([sent, held])
        got = maker.get(sent)["got"]
        self.assertEqual({r["cells"][0]: r["cells"][1:3] for r in got["rows"]},
                         {"Ana": ["2", "2"]})
        self.assertEqual(got["as_of"], "2026-11-19T04:00:00+00:00")
        self.assertEqual(self.counts(maker, held), {"Ana": "2", "Ben": "1"})

    def test_one_row_per_person_at_any_size(self):
        import time
        for n in (1, 10, 60):
            with self.subTest(n=n), psycopg.connect(self.dsn) as pg:
                pg.execute(f"TRUNCATE {self.schema}.staff, {self.schema}.emails")
                for i in range(n):
                    pg.execute(f"INSERT INTO {self.schema}.staff VALUES (%s, %s, %s, 'h')",
                               (f"P{i:02d}", f"p{i}@plx.example", f"id{i}"))
                    for k in range(i % 3 + 1):
                        pg.execute(f"INSERT INTO {self.schema}.emails VALUES (%s, %s, 'mb', "
                                   "now() - interval '2 days', 'h', ARRAY['o'], 1, false, "
                                   "true, 1)", (f"m{i}.{k}", f"p{i}@plx.example"))
                pg.commit()
                spec = fast_spec()
                started = time.monotonic()
                got = self.counts(self.maker([spec]), spec)
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertEqual(got, {f"P{i:02d}": str(i % 3 + 1) for i in range(n)})

    def test_a_moved_exclusion_is_made_again_and_none_serves_nothing(self):
        from operator_api import insights_fast as f
        self.mail("m1", "ana@plx.example")
        spec, now = fast_spec(), [0.0]
        maker = self.maker([spec], clock=lambda: now[0])
        self.assertEqual(self.counts(maker, spec), {"Ana": "1"})
        self.mail("m2", "ana@plx.example")
        self.mail("m3", "ana@plx.example")
        self.assertEqual(self.counts(maker, spec), {"Ana": "1"})   # kept: same stamp, fresh
        with psycopg.connect(self.dsn) as pg:    # the set grew by m1's object
            pg.execute("INSERT INTO ontology.people_excluded_objects VALUES ('o:m1')")
            pg.execute("UPDATE ontology.people_excluded_state SET updated_at = 'u2'")
        self.assertEqual(self.counts(maker, spec), {"Ana": "2"})   # m2, m3; never m1 again
        self.mail("m4", "ana@plx.example")
        self.assertEqual(self.counts(maker, spec), {"Ana": "2"})
        now[0] = 400.0                           # older than fresh: made again
        self.assertEqual(self.counts(maker, spec), {"Ana": "3"})
        with psycopg.connect(self.dsn) as pg:
            pg.execute("DELETE FROM ontology.people_excluded_state")
        with self.assertRaises(f.Unserved):
            maker.get(spec)

    def test_a_failing_statement_fails_alone_and_says_what_is_missing(self):
        self.mail("m1", "ana@plx.example")
        bad = fast_spec(sid="bad", sql=FAST_SQL.replace("s.person_id", "s.no_such_col"))
        good = fast_spec()
        maker = self.maker([bad, good])
        with self.assertRaises(UserFacing) as e:
            maker.get(bad)
        self.assertEqual(e.exception.code, "insight_gone")
        self.assertIn("no_such_col", e.exception.message)
        self.assertEqual(self.counts(maker, good), {"Ana": "1"})

    def test_kept_ready_ahead_of_the_next_open_only_while_someone_looks(self):
        from operator_api import insights_fast as f
        self.mail("m1", "ana@plx.example")
        spec, now = fast_spec(), [0.0]
        maker = self.maker([spec], clock=lambda: now[0])
        maker.tick()                      # nobody opened one: nothing is made
        self.assertIsNone(maker._made)
        self.assertEqual(self.counts(maker, spec), {"Ana": "1"})
        self.mail("m2", "ana@plx.example")
        now[0] = 250.0                    # near fresh: the tick makes it again
        maker.tick()
        self.assertEqual(maker._made[1], 250.0)
        self.assertEqual(self.counts(maker, spec), {"Ana": "2"})
        now[0] = 250.0 + f.WARM_SECONDS + 1   # nobody looked for an hour: left alone
        maker.tick()
        self.assertEqual(maker._made[1], 250.0)

    def test_made_twice_on_one_connection_inside_an_open_transaction(self):
        from operator_api import insights_fast as f
        self.mail("m1", "ana@plx.example")
        with psycopg.connect(self.dsn) as pg:
            stamp = f.exclusion_stamp(pg)            # opens a transaction on pg
            for _ in range(2):
                got = f.compute(pg, [fast_spec()], int(stamp[3]))
                self.assertEqual(len(got["fx"]["got"]["rows"]), 1)

    def findings_fixture(self):
        """Readings with findings over the comms tables (the door cases); the spec counting
        them by kind."""
        s = self.schema
        with psycopg.connect(self.dsn) as pg:
            pg.execute(f"ALTER TABLE {s}.emails ADD COLUMN subject text, ADD COLUMN thread "
                       "text, ADD COLUMN customers text[], ADD COLUMN suppliers text[]")
            from operating import assist_readings as ar
            from operating.pg import comms_findings as cf
            for stmt in ar.ddl() + ar.several() + cf.feed_ddl():
                pg.execute(stmt)
            pg.execute("TRUNCATE assist.readings")
            pg.execute(f"CREATE TABLE {s}.teams_messages (created_at timestamptz, sender "
                       "text, chat text, subject text, customers text[], suppliers text[], "
                       "handle text, object_ids text[], ver bigint, excluded boolean, ai_ok "
                       "boolean)")
        a = "ana@plx.example"
        self.mail("m1", a)
        self.mail("m2", a, excluded=True)       # its message is in the exclusion's set
        self.mail("m3", a, ai_ok=False)         # names Freightcom
        self.mail("m4", a, obj="o:gone")        # excluded since the build
        with psycopg.connect(self.dsn) as pg:
            pg.execute("INSERT INTO ontology.people_excluded_objects VALUES ('o:gone')")
            # one reading per message (assist.readings), its findings as items
            for n, (kind, days, handles) in enumerate((
                    ("complaint", 3, ["h:m1:mb"]), ("complaint", 3, ["h:m2:mb"]),
                    ("complaint", 3, ["h:m3:mb"]), ("complaint", 3, ["h:m4:mb"]),
                    ("praise", 3, ["h:none:mb"]),         # no copy at all
                    ("complaint", 150, ["h:m1:mb"]))):    # outside the copied window
                pg.execute("INSERT INTO assist.readings (source, message_key, handles, said_at, "
                           "read_ver, status, from_side, findings) VALUES ('emails', %s, %s, "
                           "now() - make_interval(days => %s), 1, 'ok', 'customer', "
                           "jsonb_build_array(jsonb_build_object('kind', %s::text, 'topic', "
                           "'delivery', 'summary', 'x', 'who', '')))",
                           (f"k{n}", handles, days, kind))
        spec = fast_spec(person="", scope="full", sid="fb", sql=(
            "SELECT kind, count(*) AS n FROM comms_findings WHERE said_at >= now() - "
            "interval '90 days' GROUP BY kind"))
        return spec

    def test_findings_are_counted_only_with_a_copy_of_their_message_the_door_gives_any_reader(self):
        from operator_api import insights_fast as f
        s = self.schema
        spec = self.findings_fixture()
        self.assertTrue(f.eligible(ins.Spec(**{**spec.__dict__, "fast": True})))
        # a table it reads is missing (no Teams messages table): never answered here
        with psycopg.connect(self.dsn) as pg:
            pg.execute(f"ALTER TABLE {s}.teams_messages RENAME TO teams_gone")
        with self.assertRaises(f.Unserved):
            self.maker([spec]).get(spec)
        with psycopg.connect(self.dsn) as pg:
            pg.execute(f"ALTER TABLE {s}.teams_gone RENAME TO teams_messages")
        self.assertEqual(self.counts(self.maker([spec]), spec), {"complaint": "1"})
        # a message hidden from every reader (PLX's own documents) is not counted, and the
        # copies are made again when that set changes (the stamp holds it)
        from unittest import mock
        maker = self.maker([spec])
        before = maker.stamp()
        with mock.patch("operating.search.document_marks._own_issued",
                        return_value=frozenset({"o:m1"})):
            self.assertNotEqual(maker.stamp(), before)
            self.assertEqual(self.counts(self.maker([spec]), spec), {})
        # a finding is never a person's own row: a people view of it is never fast
        mine = fast_spec(sql="SELECT who AS person_id, count(*) AS n FROM comms_findings "
                             "WHERE said_at >= now() - interval '30 days' GROUP BY 1")
        self.assertFalse(f.eligible(mine))
