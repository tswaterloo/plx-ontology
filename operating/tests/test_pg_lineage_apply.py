"""``operating.pg.lineage_apply``: a view's lineage made equal to a staged set by difference.
The result is exactly the staged set (what the old DELETE + INSERT left), an unchanged row
is never rewritten (its xmin stays: no dead copy, no WAL), other views and handles outside
``only`` are untouched; N = 1, 10 and 60 rows; bad names refused."""
from __future__ import annotations

import unittest

from operating.pg import lineage_apply
from operating.tests import pg_testdb

DDL = """CREATE SCHEMA b;
CREATE TABLE b.lineage (view text NOT NULL, handle text NOT NULL, object_ids text[] NOT NULL,
  read_ids text[] NOT NULL DEFAULT '{}', col_objects jsonb NOT NULL DEFAULT '{}',
  cites jsonb NOT NULL DEFAULT '{}', systems text[] NOT NULL DEFAULT '{}',
  copies integer NOT NULL DEFAULT 0, PRIMARY KEY (view, handle));
CREATE TABLE b.staged (LIKE b.lineage INCLUDING DEFAULTS);"""


def row(view, n, objs=None, cites=None):
    return (view, f"h{n}", objs or [f"o{n}"], [], '{"c": %d}' % (cites if cites is not None
                                                                  else n))


class LineageApplyTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        self.pg.execute(DDL)

    def put(self, table, rows):
        self.pg.execute(f"TRUNCATE b.{table}")
        with self.pg.cursor() as cur:
            cur.executemany(f"INSERT INTO b.{table} (view, handle, object_ids, read_ids, "
                            "cites) VALUES (%s, %s, %s, %s, %s)", rows)

    def state(self, view):
        return self.pg.execute("SELECT handle, object_ids, cites, xmin::text FROM b.lineage "
                               "WHERE view = %s ORDER BY handle", (view,)).fetchall()

    def test_only_what_differs_moves_and_the_result_is_the_staged_set(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                old = [row("v", i) for i in range(n)] + [row("other", i) for i in range(3)]
                self.put("lineage", old)
                before = {h: x for h, _o, _c, x in self.state("v")}
                others = self.state("other")
                # staged: the first half unchanged, one changed, the last gone, two new
                keep = [row("v", i) for i in range(n // 2)]
                changed = [row("v", n // 2, objs=["new"])] if n > 1 else []
                new = [row("v", 1000 + i) for i in range(2)]
                self.put("staged", keep + changed + new)
                got = lineage_apply.apply(self.pg, "b", "v", "b.staged")
                after = self.state("v")
                staged = sorted((r[1], r[2]) for r in keep + changed + new)
                self.assertEqual([(h, o) for h, o, _c, _x in after], staged)
                for h, _o, _c, x in after:           # unchanged rows not rewritten
                    if h in {r[1] for r in keep}:
                        self.assertEqual(x, before[h])
                self.assertEqual(got, {"deleted": n - len(keep), "inserted":
                                       len(changed) + len(new)})
                self.assertEqual(self.state("other"), others)
                again = lineage_apply.apply(self.pg, "b", "v", "b.staged")
                self.assertEqual(again, {"deleted": 0, "inserted": 0})

    def test_a_change_in_any_column_is_applied(self):
        self.put("lineage", [row("v", 1)])
        self.put("staged", [row("v", 1, cites=99)])
        self.assertEqual(lineage_apply.apply(self.pg, "b", "v", "b.staged"),
                         {"deleted": 1, "inserted": 1})
        self.assertEqual(self.state("v")[0][2], {"c": 99})

    def test_only_scopes_the_handles_decided(self):
        self.put("lineage", [row("v", i) for i in range(5)])
        self.put("staged", [row("v", 1, objs=["x"])])      # a refresh touching h1 and h2
        got = lineage_apply.apply(self.pg, "b", "v", "b.staged",
                                  only="SELECT unnest(ARRAY['h1', 'h2'])")
        self.assertEqual(got, {"deleted": 2, "inserted": 1})   # h2 gone, h1 changed
        self.assertEqual([(h, o) for h, o, _c, _x in self.state("v")],
                         [("h0", ["o0"]), ("h1", ["x"]), ("h3", ["o3"]), ("h4", ["o4"])])

    def test_bad_names_are_refused(self):
        for schema, staged in (("b; DROP TABLE b.lineage", "b.staged"),
                               ("b", "b.staged; DROP TABLE b.lineage"), ("b", "a.b.c")):
            with self.subTest(schema=schema, staged=staged), self.assertRaises(ValueError):
                lineage_apply.apply(self.pg, schema, "v", staged)


if __name__ == "__main__":
    unittest.main()
