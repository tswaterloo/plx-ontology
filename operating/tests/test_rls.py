"""Row-level security (``operating.pg.rls``) on a throwaway database of the test cluster: the
reader role reads only the rows its settings hold on every covered table family, the full
members (NOINHERIT ones too) read every row with their index plans, an unset setting or an
unknown role reads nothing, a table swapped in without its policy is unreadable to the reader
role until ``follow`` puts it back, and ``scoped_read`` runs a reader's own-table transaction
as the reader role only while the session's switch is on. Evidence label: isolated-fixture.
"""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from operating.tests import pg_testdb

# roles are the cluster's: new ones per run, so a membership a run before made (its options
# included) never stands in for this run's
_RUN = f"{os.getpid()}_{os.urandom(3).hex()}"
APP, OTHER = f"plx_rls_test_app_{_RUN}", f"plx_rls_test_other_{_RUN}"
MINE, THEIRS = "mail:me@x.test", "mail:you@x.test"

SCHEMA = f"""
CREATE SCHEMA biz; CREATE SCHEMA ontology; CREATE SCHEMA search;
CREATE TABLE biz.comms_units (unit serial PRIMARY KEY, audience_key text, marks text[]);
INSERT INTO biz.comms_units (audience_key, marks) VALUES
  ('{MINE}', '{{"[]"}}'), ('{THEIRS}', '{{"[]"}}'), ('{MINE}', '{{"[\\"finance\\"]"}}');
CREATE TABLE biz.emails (handle text, unit int, subject text, received_at timestamptz,
  words tsvector);
INSERT INTO biz.emails VALUES ('e1', 1, 'mine'), ('e2', 2, 'theirs'), ('e3', 3, 'finance');
CREATE TABLE biz.teams_messages (handle text, unit int, created_at timestamptz);
INSERT INTO biz.teams_messages VALUES ('t2', 2);
CREATE TABLE biz.comm_text (handle text, view text, tsv tsvector);
INSERT INTO biz.comm_text VALUES ('e1', 'emails', to_tsvector('simple', 'invoice one')),
  ('e2', 'emails', to_tsvector('simple', 'invoice two')),
  ('t2', 'teams_messages', to_tsvector('simple', 'invoice chat')),
  ('x9', 'unknown_view', to_tsvector('simple', 'invoice'));
CREATE INDEX ON biz.comm_text USING gin (tsv);
CREATE TABLE biz.sales_orders (handle text, access_class integer, col_class integer,
  ai_ok boolean, total numeric);
INSERT INTO biz.sales_orders VALUES ('s1', 1, 0, true, 10), ('s2', 2, 0, true, 20);
CREATE TABLE biz.notes (handle text, body text);
INSERT INTO biz.notes VALUES ('n1', 'not covered');
CREATE TABLE ontology.objects (object_id text PRIMARY KEY, audience_key text);
INSERT INTO ontology.objects VALUES ('o1', '{MINE}'), ('o2', '{THEIRS}');
CREATE TABLE ontology.text_fields (field_id bigint PRIMARY KEY, object_id text, markings text);
INSERT INTO ontology.text_fields VALUES (1, 'o1', '[]'), (2, 'o2', '[]'), (3, 'o1', '["finance"]');
CREATE TABLE ontology.text_chunks (chunk_id bigint PRIMARY KEY, field_id bigint, body bytea);
INSERT INTO ontology.text_chunks VALUES (10, 1, 'a'), (20, 2, 'b'), (30, 3, 'c');
CREATE TABLE ontology.chunk_words (chunk_id bigint PRIMARY KEY, words tsvector);
INSERT INTO ontology.chunk_words VALUES (10, 'a'), (20, 'b'), (30, 'c');
CREATE TABLE search.chunks (chunk_id text, audience_key text, markings text[]);
INSERT INTO search.chunks VALUES ('c1', '{MINE}', '{{}}'), ('c2', '{THEIRS}', '{{}}'),
  ('c3', '{MINE}', '{{finance}}');
"""


DEFAULT_ENFORCED = {"test_by_default_the_comms_are_enforced_and_the_text_and_word_indexes_stay_off",
                    "test_the_comms_policy_keeps_the_api_plan_and_its_estimate",
                    "test_whole_table_facts_read_as_the_api_role_reads_them"}


def reader_settings(keys=(MINE,), sets=("[]",), held=(), classes="{[1,2)}") -> dict:
    return {"plx.reader_audience": json.dumps(list(keys)),
            "plx.reader_marks": json.dumps(list(sets)),
            "plx.reader_held": json.dumps(list(held)), "plx.held": classes,
            "plx.dheld": "{}", "plx.d_hidden": "{}"}


@unittest.skipIf(pg_testdb.psycopg is None, "psycopg missing")
class RlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from operating.pg import scratch_db
        cls.db, dsn = pg_testdb.create_db()
        cls.su = scratch_db.superuser_dsn(dsn)
        psycopg = pg_testdb.psycopg
        with psycopg.connect(cls.su, autocommit=True) as conn:
            if not conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                                ).fetchone()[0]:
                pg_testdb.drop_db(cls.db)
                raise unittest.SkipTest("no superuser login on the test cluster")
            for role in (APP, OTHER):   # NOINHERIT, as plx_api and plx_eval are
                conn.execute(f"CREATE ROLE {role} NOLOGIN NOINHERIT")
            conn.execute(SCHEMA)
            conn.execute(f"GRANT USAGE ON SCHEMA biz, ontology, search TO {APP}, {OTHER}")
            # OTHER gets its SELECT only inside a test, after ``enable`` (``grant_other``):
            # ``enable`` refuses while a role no policy admits may read a covered table
            # (``rls.blind_readers``, e0aa53e99f)
            conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA biz, ontology, search "
                         f"TO {APP}")

    @classmethod
    def tearDownClass(cls) -> None:
        from operating.pg import rls
        with pg_testdb.psycopg.connect(cls.su, autocommit=True) as conn:
            with mock.patch.object(rls, "MIRROR_OF", APP), \
                    mock.patch.object(rls, "FULL_MEMBERS", (APP,)):
                rls.drop(conn)
        pg_testdb.drop_db(cls.db)
        from operating.pg import scratch_db
        with pg_testdb.psycopg.connect(scratch_db.superuser_dsn(scratch_db.admin_dsn()),
                                       autocommit=True) as conn:
            for role in (APP, OTHER):
                conn.execute(f"DROP ROLE IF EXISTS {role}")

    def setUp(self) -> None:
        from operating.pg import rls
        self.rls = rls
        patches = [("MIRROR_OF", APP), ("READER_MEMBERS", (APP,)), ("FULL_MEMBERS", (APP,))]
        if self._testMethodName not in DEFAULT_ENFORCED:
            # every family's policy proven under RLS (the text and word indexes are off by
            # default: ``rls.NOT_ENFORCED``, their own test)
            patches += [("NOT_ENFORCED", ()), ("NOT_ENFORCED_BIZ", ())]
        for name, value in patches:
            patch = mock.patch.object(rls, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.admin = pg_testdb.psycopg.connect(self.su, autocommit=True)
        self.addCleanup(self.admin.close)
        rls.enable(self.admin)
        self.addCleanup(rls.disable, self.admin)
        # whatever a test granted OTHER goes before the next test's ``enable``
        self.addCleanup(self.admin.execute, "REVOKE ALL ON ALL TABLES IN SCHEMA biz, "
                        f"ontology, search FROM {OTHER}")

    def grant_other(self) -> None:
        """OTHER may SELECT every table, in neither policy: what ``enable`` refuses to start
        with, so granted after it (a grant made later); ``status`` names it a problem
        while RLS is on, and RLS shows it no row."""
        self.admin.execute("GRANT SELECT ON ALL TABLES IN SCHEMA biz, ontology, search "
                           f"TO {OTHER}")

    def connect(self, role: str = APP, switch: str | None = None):
        pg = pg_testdb.psycopg.connect(self.su)
        self.addCleanup(pg.close)
        pg.execute(f"SET SESSION AUTHORIZATION {role}")
        if switch is not None:
            pg.execute("SELECT set_config('plx.rls', %s, false)", (switch,))
        pg.commit()
        return pg

    def as_reader(self, sql: str, settings: dict, role: str = APP) -> list:
        pg = self.connect(role)
        with pg.transaction():
            if "plx.reader_audience" in settings:   # the held units, as ``scoped_read`` sets
                newest = pg.execute("SELECT max(unit) FROM biz.comms_units").fetchone()[0]
                units = self.rls.held_units(pg, "biz", settings["plx.reader_audience"],
                                            settings["plx.reader_marks"], newest)
                settings = {**settings, self.rls.UNITS_SETTING: units or "{1,2,3,4}"}
            for k, v in settings.items():
                pg.execute("SELECT set_config(%s, %s, true)", (k, v))
            pg.execute(f"SET LOCAL ROLE {self.rls.READER_ROLE}")
            return [r[0] for r in pg.execute(sql).fetchall()]

    # ---------------------------------------------------------------- the rows

    def test_a_second_enable_takes_no_exclusive_lock_while_a_reader_holds_a_table(self):
        # 12-19: a refresh re-ran ALTER TABLE ... ENABLE ROW LEVEL SECURITY on tables RLS was
        # already on for; it queued behind the nightly dump's ACCESS SHARE lock for 30 min
        held = pg_testdb.psycopg.connect(self.su)
        self.addCleanup(held.close)
        tables = [t for t in self.rls.covered(self.admin) if self.rls.enforced(t, self.admin)]
        self.assertTrue(tables)
        for t in tables:
            held.execute(f"LOCK TABLE {t} IN ACCESS SHARE MODE")
        self.admin.execute("SET lock_timeout = '2s'")
        self.addCleanup(self.admin.execute, "RESET lock_timeout")
        self.rls.enable(self.admin)   # raises LockNotAvailable if it still ALTERs a held table
        held.rollback()

    def test_the_reader_role_reads_only_its_own_rows_on_every_family(self):
        mine = reader_settings()
        cases = {"SELECT handle FROM biz.emails ORDER BY 1": ["e1"],
                 "SELECT handle FROM biz.comm_text ORDER BY 1": ["e1"],
                 "SELECT handle FROM biz.sales_orders ORDER BY 1": ["s1"],
                 "SELECT field_id FROM ontology.text_fields ORDER BY 1": [1],
                 "SELECT chunk_id FROM ontology.text_chunks ORDER BY 1": [10],
                 "SELECT chunk_id FROM ontology.chunk_words ORDER BY 1": [10],
                 "SELECT chunk_id FROM search.chunks ORDER BY 1": ["c1"]}
        for sql, want in cases.items():
            with self.subTest(sql=sql):
                self.assertEqual(self.as_reader(sql, mine), want)
        # the finance marking held: the marked rows of the same audience come in
        fin = reader_settings(sets=("[]", '["finance"]'), held=("finance",))
        self.assertEqual(self.as_reader("SELECT handle FROM biz.emails ORDER BY 1", fin),
                         ["e1", "e3"])
        self.assertEqual(self.as_reader("SELECT chunk_id FROM search.chunks ORDER BY 1", fin),
                         ["c1", "c3"])
        self.assertEqual(self.as_reader("SELECT field_id FROM ontology.text_fields "
                                        "ORDER BY 1", fin), [1, 3])

    def test_an_unset_reader_reads_nothing_and_an_uncovered_table_is_unchanged(self):
        for sql in ("SELECT handle FROM biz.emails", "SELECT handle FROM biz.comm_text",
                    "SELECT handle FROM biz.sales_orders", "SELECT chunk_id FROM search.chunks",
                    "SELECT chunk_id FROM ontology.chunk_words"):
            with self.subTest(sql=sql):
                self.assertEqual(self.as_reader(sql, {}), [])
        self.assertEqual(self.as_reader("SELECT handle FROM biz.notes", {}), ["n1"])

    def test_full_members_read_every_row_and_other_roles_none(self):
        app = self.connect(APP)
        self.assertEqual(app.execute("SELECT count(*) FROM biz.emails").fetchone()[0], 3)
        self.assertEqual(app.execute("SELECT count(*) FROM search.chunks").fetchone()[0], 3)
        # NOINHERIT, granted with INHERIT: the full policy applies, so the plan is the
        # table's own (no policy condition on the GIN scan)
        plan = "\n".join(r[0] for r in app.execute(
            "EXPLAIN SELECT * FROM biz.comm_text WHERE tsv @@ 'invoice'::tsquery"))
        self.assertNotIn("EXISTS", plan)
        app.rollback()
        self.grant_other()
        self.assertTrue(any(OTHER in p and "no policy admits" in p
                            for p in self.rls.status(self.admin)["problems"]))
        other = self.connect(OTHER)   # in neither role: RLS denies by default
        self.assertEqual(other.execute("SELECT count(*) FROM biz.emails").fetchone()[0], 0)
        self.assertEqual(self.rls.full_lacking(self.admin, (APP, OTHER)), [OTHER])

    def test_the_reader_role_never_holds_full_access(self):
        self.admin.execute(f"GRANT {self.rls.FULL_ROLE} TO {self.rls.READER_ROLE}")
        try:
            with self.assertRaises(self.rls.RlsError):
                self.rls.ensure_roles(self.admin)
            self.assertTrue(any("full access" in p for p in self.rls.status(self.admin)[
                "problems"]))
        finally:
            self.admin.execute(f"REVOKE {self.rls.FULL_ROLE} FROM {self.rls.READER_ROLE}")

    def test_a_word_search_keeps_its_index_under_the_reader_policy(self):
        pg = self.connect(APP)
        with pg.transaction():
            for k, v in reader_settings().items():
                pg.execute("SELECT set_config(%s, %s, true)", (k, v))
            pg.execute(f"SET LOCAL ROLE {self.rls.READER_ROLE}")
            pg.execute("SET LOCAL enable_seqscan = off")
            plan = "\n".join(r[0] for r in pg.execute(
                "EXPLAIN SELECT handle FROM biz.comm_text WHERE tsv @@ 'invoice'::tsquery"))
        self.assertIn("Index Cond", plan)
        self.assertTrue(all(self.rls.leakproof(self.admin).values()))

    def test_by_default_the_comms_are_enforced_and_the_text_and_word_indexes_stay_off(self):
        for fn in self.rls.LEAKPROOF:   # as a database never enabled has it
            self.admin.execute(f"ALTER FUNCTION {fn} NOT LEAKPROOF")
        self.rls.enable(self.admin)
        st = self.rls.status(self.admin)["tables"]
        for t in ("ontology.text_fields", "ontology.text_chunks", "ontology.chunk_words",
                  "biz.comm_text"):
            with self.subTest(table=t):
                self.assertFalse(st[t]["rls"])
                self.assertTrue(st[t]["policies"])   # made, ready, no effect
        for t in ("biz.emails", "biz.teams_messages", "biz.sales_orders", "search.chunks"):
            with self.subTest(table=t):
                self.assertTrue(st[t]["rls"])
        # the comms tables' header word index under the reader's policy needs it
        self.assertTrue(all(self.rls.leakproof(self.admin).values()))
        # a reader's own-table transaction: the reader role over the units it holds
        from operating import ontology_tools_sql as ts
        mine = {"plx.reader_audience": json.dumps([MINE]),
                "plx.reader_marks": json.dumps(["[]"])}
        got = ts.scoped_read(self.connect(APP, switch="on"), None, lambda pg: (
            pg.execute("SELECT current_user").fetchone()[0],
            pg.execute("SELECT handle FROM biz.emails").fetchall(),
            pg.execute("SELECT count(*) FROM biz.sales_orders").fetchone()[0]), 0,
            as_role=False, extra=mine)
        self.assertEqual(got, (self.rls.READER_ROLE, [("e1",)], 0))   # no door classes: none
        self.assertEqual(set(self.rls.dates_views(self.connect(APP, switch="on"), "biz")),
                         {"emails", "teams_messages", "sharepoint_files"})
        self.assertEqual(self.rls.status(self.admin)["problems"], [])
        # the reader role still reads the text and word indexes as the API's role does
        self.assertEqual(len(self.as_reader("SELECT chunk_id FROM ontology.chunk_words",
                                            reader_settings())), 3)

    def test_the_comms_policy_keeps_the_api_plan_and_its_estimate(self):
        """The reader's statement on a comms table plans as the API's: the same scan and
        index, the row estimate within ``UNIT_OP``'s constant (never the reader's share), the
        header word index used (LEAKPROOF), no index on the unit; the rows its own."""
        a = self.admin
        a.execute("INSERT INTO biz.emails SELECT 'b' || i, 1 + i % 3, 's', "
                  "'2026-01-01'::timestamptz + i * interval '1 minute', "
                  "to_tsvector('simple', CASE WHEN i % 97 = 0 THEN 'invoice' ELSE 'other' END) "
                  "FROM generate_series(1, 6000) i")
        a.execute("CREATE INDEX emails_at_test ON biz.emails (received_at)")
        a.execute("CREATE INDEX emails_unit_at_test ON biz.emails (unit, received_at)")
        a.execute("CREATE INDEX emails_words_test ON biz.emails USING gin (words)")
        a.execute("ANALYZE biz.emails")

        def cleanup():
            a.execute("DROP INDEX biz.emails_at_test, biz.emails_unit_at_test, "
                      "biz.emails_words_test")
            a.execute("DELETE FROM biz.emails WHERE handle LIKE 'b%%'")
        self.addCleanup(cleanup)
        stmts = ("SELECT handle FROM biz.emails WHERE received_at >= '2026-01-04'",
                 "SELECT handle FROM biz.emails b WHERE b.words @@ 'invoice'::tsquery")

        def plan(pg, sql):
            got = pg.execute("EXPLAIN (FORMAT JSON) " + sql).fetchone()[0]
            got = json.loads(got) if isinstance(got, str) else got
            return got[0]["Plan"]

        def scans(node):
            yield node.get("Node Type"), node.get("Index Name")
            for c in node.get("Plans") or ():
                if c.get("Parent Relationship") != "InitPlan":
                    yield from scans(c)
        app = self.connect(APP)
        api = {sql: plan(app, sql) for sql in stmts}
        app.rollback()
        pg = self.connect(APP)
        with pg.transaction():
            newest = pg.execute("SELECT max(unit) FROM biz.comms_units").fetchone()[0]
            units = self.rls.held_units(pg, "biz", json.dumps([MINE]), json.dumps(["[]"]),
                                        newest)
            pg.execute("SELECT set_config(%s, %s, true)", (self.rls.UNITS_SETTING, units))
            pg.execute(f"SET LOCAL ROLE {self.rls.READER_ROLE}")
            for sql in stmts:
                with self.subTest(sql=sql):
                    mine = plan(pg, sql)
                    self.assertEqual(list(scans(mine)), list(scans(api[sql])))
                    # the policy's constant (0.995), rounded to whole rows
                    self.assertLessEqual(mine["Plan Rows"], api[sql]["Plan Rows"])
                    self.assertGreaterEqual(mine["Plan Rows"], round(api[sql]["Plan Rows"]
                                                                     * 0.995) - 1)
                    self.assertNotIn("unit", json.dumps(mine.get("Index Cond", "")))
            self.assertIn("emails_words_test", json.dumps(plan(pg, stmts[1])))
            got = {r[0] for r in pg.execute(stmts[0])}
        want = {r[0] for r in a.execute(
            "SELECT handle FROM biz.emails WHERE received_at >= '2026-01-04' AND unit = 1")}
        self.assertEqual(got, want)
        self.assertTrue(want)

    def test_held_units_of_one_ten_and_sixty_units_admit_exactly_their_rows(self):
        """Cardinality probe: a reader holding 1, 10 or 60 units scattered among 120 (others'
        between them) reads every row of its units and none of the others'."""
        a = self.admin
        start = a.execute("SELECT max(unit) FROM biz.comms_units").fetchone()[0]
        a.execute("INSERT INTO biz.comms_units (audience_key, marks) SELECT 'mail:u' || i, "
                  "'{\"[]\"}' FROM generate_series(1, 120) i")
        a.execute("INSERT INTO biz.emails (handle, unit) SELECT 'p' || u.unit || '-' || j, "
                  f"u.unit FROM biz.comms_units u, generate_series(1, 3) j WHERE u.unit > {start}")

        def cleanup():
            a.execute("DELETE FROM biz.emails WHERE handle LIKE 'p%%'")
            a.execute(f"DELETE FROM biz.comms_units WHERE unit > {start}")
        self.addCleanup(cleanup)
        for n in (1, 10, 60):
            keys = [f"mail:u{i}" for i in range(1, 2 * n, 2)]   # every other one: gaps
            with self.subTest(units=n):
                got = self.as_reader("SELECT handle FROM biz.emails WHERE handle LIKE 'p%%'",
                                     reader_settings(keys=keys))
                want = [r[0] for r in a.execute(
                    "SELECT e.handle FROM biz.emails e JOIN biz.comms_units u ON u.unit = "
                    "e.unit WHERE u.audience_key = ANY(%s)", (keys,))]
                self.assertEqual(sorted(got), sorted(want))
                self.assertEqual(len(got), 3 * n)

    def test_a_malformed_or_foreign_input_fails_closed(self):
        """A units setting that is not a multirange is an error (never every row); the word
        estimate refuses a table that is not a comms table of the schema."""
        pg = self.connect(APP)
        with self.assertRaises(pg_testdb.psycopg.errors.InvalidTextRepresentation):
            with pg.transaction():
                pg.execute("SELECT set_config(%s, 'every', true)", (self.rls.UNITS_SETTING,))
                pg.execute(f"SET LOCAL ROLE {self.rls.READER_ROLE}")
                pg.execute("SELECT handle FROM biz.emails").fetchall()
        on = self.connect(APP, switch="on")
        fn = self.rls.words_rows(on, "biz")
        with self.assertRaises(pg_testdb.psycopg.errors.RaiseException):
            with on.transaction():
                on.execute(f"SELECT {fn}('sales_orders', 'invoice'::tsquery)")

    def test_whole_table_facts_read_as_the_api_role_reads_them(self):
        """Under the reader's policy, what the search reads of the whole table (a word's
        estimate, whether a handle is a message at all) is what the API's role reads."""
        from operating.pg import comms_search as cs
        on = self.connect(APP, switch="on")
        app = self.connect(APP)
        want = cs._plan_rows(app, "SELECT 1 FROM biz.emails b WHERE b.words @@ %s::tsquery",
                             ("invoice",))
        app.rollback()
        with on.transaction():
            fn, whole = self.rls.words_rows(on, "biz"), self.rls.dates_views(on, "biz")
            on.execute("SELECT set_config(%s, '{}', true)", (self.rls.UNITS_SETTING,))
            on.execute(f"SET LOCAL ROLE {self.rls.READER_ROLE}")
            self.assertEqual(on.execute(f"SELECT {fn}('emails', 'invoice'::tsquery)"
                                        ).fetchone()[0], want)
            # another's message: none under the policy, still a message to ``open``
            self.assertEqual(on.execute("SELECT count(*) FROM biz.emails").fetchone()[0], 0)
            self.assertTrue(on.execute(cs.exists_sql(["emails"], biz="biz", whole=whole),
                                       {"h": "e2"}).fetchone()[0])
            self.assertFalse(on.execute(cs.exists_sql(["emails"], biz="biz", whole=whole),
                                        {"h": "nope"}).fetchone()[0])

    # ---------------------------------------------------------------- the lifecycle

    def swap_emails(self) -> None:
        """A build's swap of biz.emails, in ``business_comms.build_view``'s order: the guarded
        views (``sql_views.drop``: ``rls.unfollow``) out, rename, DROP the old table."""
        a = self.admin
        with a.transaction():
            a.execute("CREATE TABLE biz.emails_next (LIKE biz.emails)")
            a.execute("INSERT INTO biz.emails_next SELECT * FROM biz.emails")
            self.rls.unfollow(a, "biz", "emails")   # ``sql_views.drop``: policy and view
            a.execute("DROP VIEW IF EXISTS biz_sql.emails")
            from operating.pg import swap_dependents   # the dates view, as the build keeps it
            leaning = swap_dependents.save(a, "biz.emails")
            swap_dependents.drop(a, leaning)
            a.execute("ALTER TABLE biz.emails RENAME TO emails_old")
            a.execute("ALTER TABLE biz.emails_next RENAME TO emails")
            a.execute("DROP TABLE biz.emails_old")   # no policy holds the old table
            swap_dependents.restore(a, leaning)
            a.execute(f"GRANT SELECT ON biz.emails TO {APP}")
            # the guarded view made again over the new table, granted to the API's role
            a.execute("CREATE SCHEMA IF NOT EXISTS biz_sql")
            a.execute(f"GRANT USAGE ON SCHEMA biz_sql TO {APP}")
            a.execute("CREATE VIEW biz_sql.emails AS SELECT handle FROM biz.emails")
            a.execute(f"GRANT SELECT ON biz_sql.emails TO {APP}")

    def test_a_swapped_in_table_is_closed_to_the_reader_until_it_follows(self):
        a = self.admin
        self.swap_emails()   # committed without ``follow``: closed, never open
        self.assertTrue(any("biz.emails" in p for p in self.rls.status(a)["problems"]))
        with self.assertRaises(pg_testdb.psycopg.errors.InsufficientPrivilege):
            self.as_reader("SELECT handle FROM biz.emails", reader_settings())
        self.assertEqual(self.as_reader("SELECT handle FROM biz.comm_text", reader_settings()),
                         [])   # its reader policy went with the old table: closed
        with a.transaction():
            self.assertTrue(self.rls.follow(a, "biz", "emails"))
        self.assertEqual(self.as_reader("SELECT handle FROM biz.emails", reader_settings()),
                         ["e1"])
        self.assertEqual(self.as_reader("SELECT handle FROM biz.comm_text", reader_settings()),
                         ["e1"])
        # the re-made view: readable by the reader role (the view's own rows, owner's rights)
        self.assertEqual(len(self.as_reader("SELECT handle FROM biz_sql.emails",
                                            reader_settings())), 3)
        self.assertEqual(self.rls.status(a)["problems"], [])

    def test_a_swap_with_policies_made_and_the_switch_off_still_drops_the_old_table(self):
        self.rls.disable(self.admin)
        self.swap_emails()
        with self.admin.transaction():
            self.assertFalse(self.rls.follow(self.admin, "biz", "emails"))

    def test_off_means_no_rls_and_follow_does_nothing(self):
        self.rls.disable(self.admin)
        self.assertFalse(self.rls.switch_on(self.admin))
        st = self.rls.status(self.admin)
        self.assertFalse(any(v["rls"] for v in st["tables"].values()))
        with self.admin.transaction():
            self.assertFalse(self.rls.follow(self.admin, "biz", "emails"))
        self.grant_other()
        other = self.connect(OTHER)
        self.assertEqual(other.execute("SELECT count(*) FROM biz.emails").fetchone()[0], 3)

    # ---------------------------------------------------------------- the API's door

    def test_scoped_read_reads_own_tables_as_the_reader_only_while_on(self):
        from operating import ontology_tools_sql as ts
        settings = {k: v for k, v in reader_settings().items()
                    if k in ("plx.reader_audience", "plx.reader_marks")}

        def read(pg):
            return sorted(r[0] for r in pg.execute("SELECT handle FROM biz.emails"))
        on = self.connect(APP, switch="on")
        self.assertEqual(ts.scoped_read(on, None, read, 0, as_role=False, extra=settings),
                         ["e1"])
        off = self.connect(APP, switch="")
        self.assertEqual(ts.scoped_read(off, None, read, 0, as_role=False, extra=settings),
                         ["e1", "e2", "e3"])
        with mock.patch.dict("os.environ", {self.rls.OFF_ENV: "off"}):
            stopped = self.connect(APP, switch="on")
            self.assertEqual(ts.scoped_read(stopped, None, read, 0, as_role=False,
                                            extra=settings), ["e1", "e2", "e3"])

        def escape(pg):
            pg.execute("SET LOCAL ROLE NONE")
            return read(pg)
        with self.assertRaises(ts.ToolError) as caught:
            ts.scoped_read(self.connect(APP, switch="on"), None, escape, 0, as_role=False,
                           extra=settings)
        self.assertEqual(caught.exception.code, "integrity")

    def test_a_reader_holding_every_unit_keeps_the_api_role_and_a_new_unit_is_decided(self):
        from operating import ontology_tools_sql as ts
        every = {"plx.reader_audience": json.dumps([MINE, THEIRS]),
                 "plx.reader_marks": json.dumps(["[]", '["finance"]'])}

        def read(pg):
            return (pg.execute("SELECT current_user").fetchone()[0],
                    sorted(r[0] for r in pg.execute("SELECT handle FROM biz.emails")))
        self.assertEqual(ts.scoped_read(self.connect(APP, switch="on"), None, read, 0,
                                        as_role=False, extra=every),
                         (APP, ["e1", "e2", "e3"]))
        mine = {"plx.reader_audience": json.dumps([MINE]),
                "plx.reader_marks": json.dumps(["[]"])}
        self.assertEqual(ts.scoped_read(self.connect(APP, switch="on"), None, read, 0,
                                        as_role=False, extra=mine)[1], ["e1"])
        # a unit added later (a new mailbox the reader holds): decided, never a stale set
        self.admin.execute(f"INSERT INTO biz.comms_units (audience_key, marks) VALUES "
                           f"('{MINE}', '{{\"[]\"}}')")
        self.admin.execute("INSERT INTO biz.emails VALUES ('e4', 4, 'new')")
        self.addCleanup(lambda: (self.admin.execute("DELETE FROM biz.emails WHERE handle = 'e4'"),
                                 self.admin.execute("DELETE FROM biz.comms_units WHERE unit = 4")))
        self.assertEqual(ts.scoped_read(self.connect(APP, switch="on"), None, read, 0,
                                        as_role=False, extra=mine)[1], ["e1", "e4"])

    def test_the_search_floor_reads_the_table_wide_dates_view_while_on(self):
        from operating.pg import comms_search as cs
        on = self.connect(APP, switch="on")
        views = self.rls.dates_views(on, "biz")
        self.assertEqual(views["emails"], "plx_rls.biz_emails_dates")
        self.assertEqual(self.rls.dates_views(self.connect(APP, switch=""), "biz"), {})
        # the reader role reads every date there (a floor is the table's), and no subject
        self.assertEqual(len(self.as_reader("SELECT handle FROM plx_rls.biz_emails_dates",
                                            reader_settings())), 3)
        with self.assertRaises(pg_testdb.psycopg.errors.UndefinedColumn):
            self.as_reader("SELECT subject FROM plx_rls.biz_emails_dates", reader_settings())
        sql = cs.search_sql(["emails"], guarded="biz_sql", biz="biz", query=True,
                            party_kind=None, since=False, until=False, cursor=False,
                            floor_from=views)
        self.assertIn("FROM plx_rls.biz_emails_dates e", sql)
        self.assertNotIn("plx_rls", cs.search_sql(
            ["emails"], guarded="biz_sql", biz="biz", query=True, party_kind=None,
            since=False, until=False, cursor=False))

    def test_the_database_switch_reaches_new_sessions(self):
        pg = self.connect(APP)
        self.assertTrue(self.rls.active(pg))
        self.rls.disable(self.admin)
        self.assertFalse(self.rls.active(self.connect(APP)))
        self.assertTrue(self.rls.active(pg))   # a session keeps the switch it started with


if __name__ == "__main__":
    unittest.main()
