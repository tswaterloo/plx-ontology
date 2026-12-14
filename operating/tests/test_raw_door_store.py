"""Contract census C9 as the owner set it on 12-08, the door's store half: the AI's reader
(``sql_views.ROLE``) reads the raw relations (``sql_views.RAW``: generic records, links, type
catalog, build stamps; migration 0118_model_reads_all) as itself, through the same door: a
staff reader reads no finance-marked cell and no finance-marked record, a reader with no grant
reads no row, an excluded person's record is nobody's. A person's saved page statements
(``sql_views.PAGE_ROLE``) still read none of them. Derived from the grants an ephemeral store
holds after ``sql_views.install`` (the ``test_generic_views`` fixture); the static half is
``operator_api.tests.test_raw_door``. Evidence label: isolated-fixture (a throwaway Postgres)."""
from __future__ import annotations

import unittest

from unittest import mock

from operating import ontology_tools_sql as ts
from operating.tests.test_generic_views import (FULL, NEVER, NOBODY, OPS, OPS_SECRET, TAG,
                                              Fixture)


class RawRelationsThroughTheDoor(Fixture, unittest.TestCase):
    """Who may select a raw relation, derived from the grants the store holds (every relation
    of the guarded schemas a role may select), never from a list of views; then what the AI's
    reader role itself reads of them through the door."""

    @staticmethod
    def _readable(c, role):
        from operating.pg import sql_views
        schemas = [sql_views.guarded_schema(), sql_views.page_schema(),
                   sql_views.person_schema()]
        return set(c.execute(
            "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
            "c.relnamespace WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'v', 'm', "
            "'p', 'f') AND has_table_privilege(%s, c.oid, 'SELECT')",
            (schemas, role)).fetchall())

    def as_model_role(self, sql, actor):
        """``sql`` read as the AI's reader role itself (``scoped_read`` with ``raw`` False: the
        role every model and saved statement reads as), with ``actor``'s door settings; no
        statement check of the tool in between, so the grant and the door alone decide."""
        from operating.pg import sql_views
        full = (lambda base, a: TAG if a is FULL else "")
        tool = ts.SqlTool(self.base())
        seen = []

        def work(pg):
            seen.append(pg.execute("SELECT current_user").fetchone()[0])
            return [list(r) for r in pg.execute(sql).fetchall()]
        with mock.patch("operating.pg.people_excluded.full_reader", full):
            conn, scope = tool._reader(actor)
            door = ts.Door(ts.reader_grant(scope, full=tool._full(actor)))
            got = tool._scoped(conn, door, work, full=True, seconds=0.0, raw=False)
        self.assertEqual(seen, [sql_views.ROLE])
        return got

    def test_the_model_reader_holds_each_raw_relation_the_page_reader_none(self):
        import psycopg
        from operating.pg import sql_views
        paths = sorted({*sql_views.INTERNAL_OF, *sql_views.COMMS_READERS,
                        *sql_views.PERSON_READERS})
        with psycopg.connect(self.dsn) as c:
            present = {r for (r,) in c.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (paths,))}
            self.assertLessEqual(set(sql_views.INTERNAL_OF), present)
            guarded, page = sql_views.guarded_schema(), sql_views.page_schema()
            held = {n for (n,) in c.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                "c.relnamespace WHERE n.nspname = %s AND c.relname = ANY(%s)",
                (guarded, list(sql_views.RAW)))}
            self.assertIn("records", held)
            self.assertIn("record_links", held)
            model = {n for s, n in self._readable(c, sql_views.ROLE) if s == guarded}
            self.assertLessEqual(held, model)
            # the AI's reader reads nothing of the person-only or page schemas
            self.assertEqual({s for s, _n in self._readable(c, sql_views.ROLE)}, {guarded})
            # every other path role (a person's saved page statements, the comms readers):
            # still no raw relation
            for role in sorted(present - {sql_views.ROLE}):
                got = {n for _s, n in self._readable(c, role)}
                self.assertEqual(got & set(sql_views.RAW), set(), role)
            page_raw = {n for (n,) in c.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                "c.relnamespace WHERE n.nspname = %s AND c.relname = ANY(%s)",
                (page, list(sql_views.RAW)))}
            self.assertIn("records", page_raw)
            self.assertLessEqual(page_raw, {n for s, n in self._readable(
                c, sql_views.PAGE_INTERNAL_ROLE) if s == page})
            # an install run again (``ensure`` re-applies 0116, then 0118) keeps both sides
            sql_views.install(self.dsn)
            self.assertLessEqual(held, {n for s, n in self._readable(c, sql_views.ROLE)
                                        if s == guarded})
            self.assertEqual({n for s, n in self._readable(c, sql_views.PAGE_ROLE)
                              if s == page} & set(sql_views.RAW), set())

    def test_a_staff_model_reader_reads_no_finance_cell_or_record(self):
        sql = ("SELECT label, fields->>'total_amount', fields::text FROM records "
               "WHERE type = 'SalesInvoice' ORDER BY label")
        full = self.as_model_role(sql, FULL)
        self.assertEqual([r[:2] for r in full], [["IN-1", "4444.44"], ["IN-2", "12.50"]])
        ops = self.as_model_role(sql, OPS)
        self.assertEqual([r[:2] for r in ops], [["IN-1", None], ["IN-2", "12.50"]])
        self.assertNotIn("4444", repr(ops))
        for probe in ("SELECT fields::text FROM records",
                      "SELECT jsonb_object_keys(fields) FROM records WHERE label = 'IN-1'",
                      "SELECT count(*) FROM records WHERE (fields->>'total_amount')::numeric"
                      " > 4000",
                      "SELECT r.label, l.* FROM record_links l JOIN records r "
                      "ON r.handle = l.from_handle"):
            self.assertNotIn("4444", repr(self.as_model_role(probe, OPS)), probe)
        self.assertEqual(self.as_model_role(
            "SELECT count(*) FROM records WHERE (fields->>'total_amount')::numeric > 4000",
            OPS), [[0]])
        # the finance-marked customer is marked as a whole record: FULL's only
        self.assertEqual(self.as_model_role(
            "SELECT count(*) FROM records WHERE label = 'Hidden Co'", OPS), [[0]])
        self.assertEqual(self.as_model_role(
            "SELECT count(*) FROM records WHERE label = 'Hidden Co'", FULL), [[1]])
        # no grant: no row of either (fail closed)
        for view in ("records", "record_links"):
            self.assertEqual(self.as_model_role(f"SELECT count(*) FROM {view}", NOBODY),
                             [[0]])
        # an excluded person's record and a source-deleted one are nobody's
        for actor in (FULL, OPS):
            dump = repr(self.as_model_role("SELECT * FROM records", actor)) + repr(
                self.as_model_role("SELECT * FROM record_links", actor))
            for secret in NEVER:
                self.assertNotIn(secret, dump, actor)
        for secret in OPS_SECRET[:2]:
            self.assertNotIn(secret, repr(self.as_model_role("SELECT * FROM records", OPS)))

    def test_the_page_reader_role_is_refused_each_raw_relation(self):
        import psycopg
        from operating.pg import sql_views
        with psycopg.connect(self.dsn) as c:
            c.execute(f"GRANT {sql_views.PAGE_ROLE} TO CURRENT_USER")
        for name in sql_views.RAW:
            with psycopg.connect(self.dsn) as c:
                c.execute(f"SET LOCAL ROLE {sql_views.PAGE_ROLE}")
                with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=name):
                    c.execute(f"SELECT count(*) FROM {sql_views.page_schema()}.{name}")


if __name__ == "__main__":
    unittest.main()


class OwnerReadsEverySchema(Fixture, unittest.TestCase):
    """Migration 0121_ask_full_reader on an ephemeral store: THE owner's statement naming a
    business schema itself reads as ``sql_views.FULL_ROLE`` (SELECT-only); every other reader
    is told the schemas are the owner's before anything is read, and the role writes nothing."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        super().setUpClass()
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute((MIGRATIONS_DIR / "0121_ask_full_reader.sql").read_text())

    def test_the_owner_reads_the_schemas_as_the_select_only_role(self):
        from operating.pg import sql_views
        sql = ("SELECT current_user AS who, (SELECT count(*) FROM ontology.objects) AS n, "
               "(SELECT count(*) FROM records) AS through_the_door")
        got = self.call({"sql": sql}, FULL, owner=True, model=True)
        self.assertNotIn("error", got, got)
        who, n, door = got["rows"][0]["cells"]
        self.assertEqual(who, sql_views.FULL_ROLE)
        self.assertGreater(int(n), 0)
        self.assertGreater(int(door), 0)
        # a statement over the views alone reads as the AI's reader, unchanged
        plain = self.call({"sql": "SELECT current_user AS who"}, FULL, owner=True, model=True)
        self.assertEqual(plain["rows"][0]["cells"][0], sql_views.ROLE)
        listed = self.call({"describe": "ontology"}, FULL, owner=True)
        self.assertIn("ontology.objects", listed["relations"])

    def test_no_other_reader_reaches_a_schema_and_the_role_writes_nothing(self):
        import psycopg
        from operating.pg import sql_views
        for actor in (FULL, OPS):     # a full reader who is not the owner, staff
            for args, code in (({"sql": "SELECT count(*) FROM ontology.objects"}, "invalid_sql"),
                               ({"sql": "SELECT count(*) FROM \"ontology\".objects"},
                                "invalid_sql"),
                               ({"describe": "ontology.objects"}, "not_readable")):
                got = self.call(args, actor, model=True)
                self.assertEqual(got.get("error", {}).get("code"), code, args)
                self.assertIn("owner", got["error"]["message"])
        # the owner's statement is checked as any other: no way to set the role back or out
        got = self.call({"sql": "SELECT set_config('role', 'plx_sql_internal', true) FROM "
                                "ontology.objects"}, FULL, owner=True, model=True)
        self.assertEqual(got["error"]["code"], "invalid_sql")
        with psycopg.connect(self.dsn) as c:
            c.execute(f"SET LOCAL ROLE {sql_views.FULL_ROLE}")
            for statement in ("DELETE FROM ontology.objects",
                              "CREATE TABLE ontology.plx_probe (x int)"):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=statement):
                    with c.transaction():
                        c.execute(statement)
