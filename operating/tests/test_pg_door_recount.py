"""``operating.pg.door.recount``: a view's class counts made equal to its table by difference.
The result is exactly a fresh count (what the old DELETE + INSERT left); a class whose count
did not change is never rewritten (its xmin stays: no dead copy, no WAL); other views are
untouched; N = 1, 10 and 60 classes; bad names refused."""
from __future__ import annotations

import unittest

from operating.pg import door
from operating.tests import pg_testdb

DDL = """CREATE SCHEMA b;
CREATE TABLE b.class_counts (view text NOT NULL, access_class integer NOT NULL,
  col_class integer NOT NULL, rows bigint NOT NULL, PRIMARY KEY (view, access_class, col_class));
CREATE TABLE b.v (handle text, access_class integer NOT NULL, col_class integer NOT NULL);"""


class ClassCountsTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        self.pg.execute(DDL)

    def fill(self, classes):
        """classes: {(access_class, col_class): rows}."""
        self.pg.execute("TRUNCATE b.v")
        with self.pg.cursor() as cur:
            cur.executemany("INSERT INTO b.v VALUES (%s, %s, %s)",
                            [(f"h{a}-{c}-{i}", a, c) for (a, c), n in classes.items()
                             for i in range(n)])

    def state(self, view="v"):
        return {(a, c): (n, x) for a, c, n, x in self.pg.execute(
            "SELECT access_class, col_class, rows, xmin::text FROM b.class_counts "
            "WHERE view = %s", (view,)).fetchall()}

    def test_only_changed_classes_are_written_and_the_result_is_a_fresh_count(self):
        self.pg.execute("INSERT INTO b.class_counts VALUES ('other', 1, 1, 7)")
        other = self.state("other")
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.pg.execute("DELETE FROM b.class_counts WHERE view = 'v'")
                first = {(a, a % 3): a + 1 for a in range(n)}
                self.fill(first)
                self.assertEqual(door.recount(self.pg, "b", "v"),
                                 {"deleted": 0, "written": n})
                before = self.state()
                self.assertEqual({k: v[0] for k, v in before.items()}, first)
                # unchanged table: nothing written, every row's xmin kept
                self.assertEqual(door.recount(self.pg, "b", "v"),
                                 {"deleted": 0, "written": 0})
                self.assertEqual(self.state(), before)
                # one class grows, the last disappears, a new one arrives
                second = dict(first)
                second[(0, 0)] = 5
                if n > 1:
                    del second[(n - 1, (n - 1) % 3)]
                second[(999, 2)] = 3
                self.fill(second)
                got = door.recount(self.pg, "b", "v")
                self.assertEqual(got, {"deleted": 1 if n > 1 else 0, "written": 2})
                after = self.state()
                self.assertEqual({k: v[0] for k, v in after.items()}, second)
                for key in second:
                    if key in first and second[key] == first[key]:
                        self.assertEqual(after[key][1], before[key][1])   # not rewritten
                self.assertEqual(self.state("other"), other)

    def test_an_empty_table_leaves_no_classes(self):
        self.fill({(1, 1): 2})
        door.recount(self.pg, "b", "v")
        self.fill({})
        self.assertEqual(door.recount(self.pg, "b", "v"),
                         {"deleted": 1, "written": 0})
        self.assertEqual(self.state(), {})

    def test_bad_names_are_refused(self):
        for schema, name, table in (("b;drop", "v", None), ("b", "v; drop table b.v", None),
                                    ("b", "v", "a.b"), ("", "v", None)):
            with self.assertRaises(ValueError):
                door.recount(self.pg, schema, name, table)


if __name__ == "__main__":
    unittest.main()
