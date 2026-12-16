"""Row hashes (migration 0138, ``operating/pg/row_hashes.py``): a business view's rebuild
writes only the rows whose hash or tuple moved, and ends exactly as a whole build leaves the
view. Over the ``test_business_views`` Postgres fixture."""

from __future__ import annotations

import unittest
from unittest import mock

from operating.pg import business_views as bv
from operating.tests import test_business_views as tbv

SCHEMA, AS_OF = tbv.SCHEMA, tbv.AS_OF


class RowHashes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tbv.BusinessViews.setUpClass.__func__(cls)

    _snapshot = tbv.BusinessViews._snapshot
    _leftovers = tbv.BusinessViews._leftovers

    def _build_one(self, view, **kw):
        got = bv.build(self.dsn, [view], schema=SCHEMA, as_of=AS_OF, **kw)
        self.assertEqual(len(got), 1)
        return got[0]

    def _tuples(self, view):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            return dict(c.execute(f"SELECT handle, ctid::text FROM biz.{view}").fetchall())

    def test_a_rebuild_stages_only_the_rows_whose_hash_or_tuple_moved(self):
        """Row hashes (migration 0138): a rebuild of an unchanged view stages no row and
        writes none; N = 1, 10 and 60 served rows another writer changed (their tuples
        moved), a lineage row changed alone, a row deleted out of band, and a served or
        lineage row no build makes are each staged or deleted, and the view ends exactly as
        a whole build leaves it (rows, lineage, class counts), the other rows untouched."""
        import psycopg
        view = "customer_balances"
        self._build_one(view)
        want = self._snapshot(view)
        self.assertGreater(len(want[0]), 70)
        with psycopg.connect(self.dsn) as c:   # every served row's hash is kept
            self.assertEqual(c.execute("SELECT count(*) FROM biz.row_hashes WHERE view = %s",
                                       (view,)).fetchone()[0], len(want[0]))
        before = self._tuples(view)
        got = self._build_one(view)
        self.assertEqual((got["rows_staged"], got["rows_unchanged"], got["rows_deleted"],
                          got["rows_inserted"]), (0, len(want[0]), 0, 0))
        self.assertEqual((self._snapshot(view), self._tuples(view)), (want, before))
        handles = sorted(before)
        for n in (1, 10, 60):
            with psycopg.connect(self.dsn, autocommit=True) as c:
                c.execute(f"UPDATE biz.{view} SET customer = 'tampered' WHERE handle = ANY(%s)",
                          (handles[:n],))
            kept = {h: t for h, t in self._tuples(view).items() if h not in handles[:n]}
            got = self._build_one(view)
            self.assertEqual((got["rows_staged"], got["rows_deleted"], got["rows_inserted"]),
                             (n, n, n), n)
            self.assertEqual(self._snapshot(view), want, n)
            now = self._tuples(view)
            self.assertEqual({h: now[h] for h in kept}, kept, n)   # the others untouched
        gone, lin_only = handles[0], handles[1]
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(f"DELETE FROM biz.{view} WHERE handle = %s", (gone,))
            c.execute("UPDATE biz.lineage SET copies = copies + 7 WHERE view = %s AND "
                      "handle = %s", (view, lin_only))
            # a served row and a lineage row of a handle no build makes
            c.execute(f"CREATE TEMP TABLE stray AS SELECT * FROM biz.{view} WHERE handle = %s",
                      (handles[2],))
            c.execute("UPDATE stray SET handle = 'stray'")
            c.execute(f"INSERT INTO biz.{view} SELECT * FROM stray")
            c.execute("INSERT INTO biz.lineage SELECT view, 'stray-lineage', object_ids, "
                      "read_ids, col_objects, cites, systems, copies FROM biz.lineage WHERE "
                      "view = %s AND handle = %s", (view, handles[2]))
        got = self._build_one(view)
        self.assertEqual((got["rows_staged"], got["rows_deleted"], got["rows_inserted"]),
                         (2, 1, 1))   # the deleted row back, the lineage row put right
        self.assertEqual(self._snapshot(view), want)

    def test_a_row_another_writer_changes_while_the_view_builds_fails_the_build(self):
        """A row the build found unchanged (its kept hash) that another writer changes before
        the build applies is never left behind silently: the build fails, the table is kept
        as it is, nothing is left staged, and the next build puts the row right."""
        import dataclasses
        import psycopg
        view = "customer_balances"
        self._build_one(view)
        want = self._snapshot(view)
        real = bv.VIEWS[view]
        with psycopg.connect(self.dsn) as c:
            handle = c.execute(f"SELECT handle FROM biz.{view} ORDER BY handle LIMIT 1"
                               ).fetchone()[0]

        def meddled(rd, as_of):
            for i, row in enumerate(real.build(rd, as_of)):
                if i == 5:
                    with psycopg.connect(self.dsn, autocommit=True) as c:
                        c.execute(f"UPDATE biz.{view} SET customer = 'meddled' WHERE "
                                  "handle = %s", (handle,))
                yield row
        with mock.patch.dict(bv.VIEWS, {view: dataclasses.replace(real, build=meddled)}), \
                self.assertRaisesRegex(RuntimeError, "changed while it built"):
            self._build_one(view)
        self.assertEqual(self._leftovers(), [])
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(c.execute(f"SELECT customer FROM biz.{view} WHERE handle = %s",
                                       (handle,)).fetchone()[0], "meddled")
        got = self._build_one(view)
        self.assertEqual((got["rows_staged"], got["rows_deleted"], got["rows_inserted"]),
                         (1, 1, 1))
        self.assertEqual(self._snapshot(view), want)

    def test_a_row_changed_in_the_transaction_that_kept_its_hash_is_compared_again(self):
        """The door's follow can change a row in the very transaction that wrote it and kept
        its hash (the same xmin): its tuple moved all the same (ctid), so the next build
        stages it and puts the build's row back, as a whole build would."""
        import psycopg
        from operating.pg import business_views_access as acc
        view = "customers"
        self._build_one(view)
        want = self._snapshot(view)
        with psycopg.connect(self.dsn) as c:
            handle = c.execute(f"SELECT handle FROM biz.{view} ORDER BY handle LIMIT 1"
                               ).fetchone()[0]

        class Guard:   # its follow changes one row inside the build's transaction
            @staticmethod
            def drop(write, name, schema):
                pass

            @staticmethod
            def create(write, v, schema, **kw):
                pass

            @staticmethod
            def make(write, v, schema, follow=False):
                if follow:
                    write.execute(f"UPDATE {schema}.{v.name} SET name = 'followed' WHERE "
                                  "handle = %s", (handle,))
                return None
        with psycopg.connect(self.dsn, autocommit=True) as c:   # staged, written again
            c.execute(f"UPDATE biz.{view} SET name = 'moved' WHERE handle = %s", (handle,))
        with mock.patch.object(bv, "_guarded_views", lambda: Guard), \
                mock.patch.object(acc, "_still_decided", lambda *a: False):
            got = self._build_one(view)
        self.assertEqual((got["rows_staged"], got["rows_inserted"]), (1, 1))
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(c.execute(f"SELECT name FROM biz.{view} WHERE handle = %s",
                                       (handle,)).fetchone()[0], "followed")
            # its hash was kept with the row as written, in the same transaction
            self.assertEqual(c.execute(
                f"SELECT h.row_xmin = t.xmin::text::bigint FROM biz.row_hashes h JOIN "
                f"biz.{view} t ON t.handle = h.handle WHERE h.view = %s AND h.handle = %s",
                (view, handle)).fetchone()[0], True)
        got = self._build_one(view)
        self.assertEqual((got["rows_staged"], got["rows_deleted"], got["rows_inserted"]),
                         (1, 1, 1))
        self.assertEqual(self._snapshot(view), want)

    def test_a_value_no_hash_states_whole_is_compared_every_build(self):
        """Fail closed: a value whose type's repr may not state it whole (here a str
        subclass) gives its row no hash: the row is staged and compared on every build
        (nothing written while it is equal), never skipped on a hash. A handle made twice
        fails the build, the table kept."""
        import dataclasses
        view = "customers"
        self._build_one(view)
        want = self._snapshot(view)
        real = bv.VIEWS[view]

        class Text(str):
            pass

        def odd(rd, as_of):
            for row in real.build(rd, as_of):
                if isinstance(row.values.get("name"), str):
                    row.values["name"] = Text(row.values["name"])
                yield row
        with mock.patch.dict(bv.VIEWS, {view: dataclasses.replace(real, build=odd)}):
            got = self._build_one(view)
        self.assertGreater(got["rows_unhashed"], 0)
        self.assertEqual(got["rows_staged"], got["rows_unhashed"])
        self.assertEqual((got["rows_deleted"], got["rows_inserted"]), (0, 0))
        self.assertEqual(self._snapshot(view), want)

        def twice(rd, as_of):
            rows = list(real.build(rd, as_of))
            yield from rows + rows[:1]
        with mock.patch.dict(bv.VIEWS, {view: dataclasses.replace(real, build=twice)}), \
                self.assertRaisesRegex(RuntimeError, "duplicate handle"):
            self._build_one(view)
        self.assertEqual((self._snapshot(view), self._leftovers()), (want, []))


if __name__ == "__main__":
    unittest.main()
