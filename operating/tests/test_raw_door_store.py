"""Contract census C9, the door's store half: no model-facing or saved path's role reads a
raw relation (``sql_views.RAW``), derived from the grants an ephemeral store holds after
``sql_views.install`` (the ``test_generic_views`` fixture); the static half (tiles, measures,
catalog, grant functions) is ``operator_api.tests.test_raw_door``. Evidence label:
isolated-fixture (a throwaway Postgres)."""
from __future__ import annotations

import unittest

from operating.tests.test_generic_views import FULL, OPS, Fixture


class RawRelationsInternalOnly(Fixture, unittest.TestCase):
    """Contract census C9: no model-facing or saved path's role reads a raw relation
    (``sql_views.RAW``), derived from the grants the store holds (every relation of the
    guarded schemas a path's role may select), never from a list of views; the internal
    roles the repository's fixed statements read as hold each raw relation of their side."""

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

    def test_no_path_role_reads_a_raw_relation(self):
        import psycopg
        from operating.pg import sql_views
        paths = sorted({*sql_views.INTERNAL_OF, *sql_views.COMMS_READERS,
                        *sql_views.PERSON_READERS})
        with psycopg.connect(self.dsn) as c:
            present = {r for (r,) in c.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (paths,))}
            self.assertLessEqual(set(sql_views.INTERNAL_OF), present)
            for role in sorted(present):
                got = self._readable(c, role)
                self.assertEqual({n for _s, n in got} & set(sql_views.RAW), set(), role)
            for reader, internal in sql_views.INTERNAL_OF.items():
                schema = sql_views.guarded_schema() if reader == sql_views.ROLE \
                    else sql_views.page_schema()
                held = {n for (n,) in c.execute(
                    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                    "c.relnamespace WHERE n.nspname = %s AND c.relname = ANY(%s)",
                    (schema, list(sql_views.RAW)))}
                self.assertIn("records", held, schema)
                mine = {n for s, n in self._readable(c, internal) if s == schema}
                self.assertLessEqual(held, mine, internal)
                # the internal role reads what its reader reads besides (a member of it)
                self.assertLessEqual({n for s, n in self._readable(c, reader) if s == schema},
                                     mine, internal)

    def test_the_model_and_a_saved_statement_are_refused_each_raw_relation(self):
        import psycopg
        from operating.pg import sql_views
        for name in sql_views.RAW:
            out = self.call({"sql": f"SELECT count(*) FROM {name}"}, FULL, model=True)
            self.assertEqual(out["error"]["code"], "not_readable", (name, out))
            out = self.call({"sql": f"SELECT 1 FROM sales_invoices s JOIN {name} r ON true "
                                    "LIMIT 1"}, FULL, model=True)
            self.assertEqual(out["error"]["code"], "not_readable", (name, out))
        # past the statement check, the grant itself refuses the reader role
        with psycopg.connect(self.dsn) as c:
            c.execute(f"SET LOCAL ROLE {sql_views.ROLE}")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                c.execute(f"SELECT count(*) FROM {sql_views.guarded_schema()}.records")
        # the same statement read by an internal reader still goes through the door
        self.assertEqual(self.rows("SELECT count(*) FROM records WHERE type = 'MCTask'",
                                   OPS), [["71"]])


if __name__ == "__main__":
    unittest.main()
