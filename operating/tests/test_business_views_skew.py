"""A refresh's link settle (``operating/pg/business_views_skew.py``): the views one refresh
builds hold links that resolve, even when the delta gives a linked record a new version
between the build of the view it is a row of and the build of a view that links to it
(12-15 live: 1,534 receipts named purchase-order versions no ``purchase_orders`` row held).
Over the ``test_business_views`` Postgres fixture."""

from __future__ import annotations

import contextlib
import unittest
from unittest import mock

from operating.pg import business_views as bv
from operating.pg import business_views_parallel as par
from operating.pg import business_views_skew as skew
from operating.pg.business_views_links import link_sql, links_of
from operating.tests import test_business_views as tbv

SCHEMA, AS_OF = tbv.SCHEMA, tbv.AS_OF
PREFERRED = (("receipts", "po_handle"), ("sales_orders", "customer_handle"))


class LinkSettle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tbv.BusinessViews.setUpClass.__func__(cls)

    def _conn(self):
        import psycopg
        return psycopg.connect(self.dsn, autocommit=True)

    def _pair(self, c):
        """A link of the fixture whose every row resolves (a preferred one when it has one)."""
        found = []
        for name, v in bv.VIEWS.items():
            if v.fill is not None:
                continue
            links = {col: t for col, t in links_of([(x.name, x.kind) for x in v.cols],
                                                    name).items() if t != name}
            if not links or c.execute("SELECT to_regclass(%s)", (f"biz.{name}",)
                                      ).fetchone()[0] is None:
                continue
            got = c.execute(link_sql("biz", name, links)).fetchone()
            for i, (col, target) in enumerate(links.items()):
                if got[2 + 2 * i] > 0 and got[1 + 2 * i] == got[2 + 2 * i]:
                    found.append((name, col, target))
        self.assertTrue(found, "the fixture holds no resolving link")
        return next((p for p in found if p[:2] in PREFERRED), found[0])

    def _dangling(self, c, view, col, target):
        return c.execute(f"SELECT count(v.{col}) FILTER (WHERE NOT EXISTS (SELECT 1 FROM "
                         f"biz.{target} t WHERE t.handle = v.{col})) FROM biz.{view} v"
                         ).fetchone()[0]

    def _feed(self, c, types):
        """The change feed, every view's mark at 0 and its digest old (its staleness is the
        feed's), and a change of each of ``types``: the views reading them are stale."""
        from operating.pg import change_feed
        c.execute(change_feed.DDL)
        c.execute("INSERT INTO ontology.change_cycles (name, source) VALUES ('t', 'delta')")
        c.execute("UPDATE biz.state SET digest = 'before', notes = notes || '{\"feed\": 0}'")
        for t in sorted(types):
            c.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, object_type, "
                      "kind) VALUES (1, %s, %s, 'c')", (f"{t}:feed:1", t))

    def _drop_feed(self, c):
        c.execute("DROP TABLE IF EXISTS ontology.change_feed, ontology.change_cycles, "
                  "ontology.change_cursors")

    def _reversion(self, c, view, col, target):
        """The delta's move: the record a link of ``view`` names gets a new version (a new
        handle), with its change in the feed. Returns the old handle."""
        handle = c.execute(f"SELECT v.{col} FROM biz.{view} v JOIN biz.{target} t ON "
                           f"t.handle = v.{col} ORDER BY 1 LIMIT 1").fetchone()[0]
        oid = c.execute("SELECT object_id FROM ontology.object_versions WHERE l1_handle = %s "
                        "AND superseded_at IS NULL", (handle,)).fetchone()[0]
        otype = c.execute("SELECT object_type FROM ontology.objects WHERE object_id = %s",
                          (oid,)).fetchone()[0]
        c.execute("UPDATE ontology.object_versions SET l1_handle = l1_handle || '-next' "
                  "WHERE object_id = %s AND superseded_at IS NULL", (oid,))
        c.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, object_type, kind) "
                  "VALUES (1, %s, %s, 'c')", (oid, otype))
        return handle

    def _raced_refresh(self, view, col, target, *, settle=True):
        """A refresh during which the delta re-versions a record the link names, after the
        target view is built and before the linking view is (the 12-15 order)."""
        real = par.build
        state = {"moved": None}

        def build(dsn, names, **kw):
            names = list(names)
            if state["moved"] is not None or target not in names:
                return real(dsn, names, **kw)
            got, failed = real(dsn, [target], **kw)
            with self._conn() as c:
                state["moved"] = self._reversion(c, view, col, target)
            rest = [n for n in names if n != target]
            more, more_failed = real(dsn, rest, **kw) if rest else ([], {})
            return got + more, {**failed, **more_failed}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(par, "build", build))
            if not settle:   # the refresh as it was before the settle
                stack.enter_context(mock.patch.object(skew, "settle", lambda *a, **k: {}))
            out = bv.refresh(self.dsn, schema=SCHEMA, as_of=AS_OF)
        self.assertIsNotNone(state["moved"], "the target view was not built by the refresh")
        return out

    def test_a_record_reversioned_mid_refresh_leaves_no_link_dangling(self):
        """12-15 live: the delta gave purchase orders new versions while a refresh ran, after
        it built purchase_orders and before it built receipts; 1,534 receipts named an order
        no purchase_orders row held for 75 minutes. Without the settle the same race leaves
        the link dangling (reproduced); with it both ends are built again in the same run,
        every link of the pair resolves, and the run says what it found and rebuilt."""
        with self._conn() as c:
            view, col, target = self._pair(c)
            reads = set(bv.VIEWS[view].reads) | set(bv.VIEWS[target].reads)
            self.assertEqual(self._dangling(c, view, col, target), 0)
        for settle in (False, True):
            with self._conn() as c:
                self._feed(c, reads)
            try:
                out = self._raced_refresh(view, col, target, settle=settle)
                with self._conn() as c:
                    left = self._dangling(c, view, col, target)
                if not settle:   # the bug, reproduced
                    self.assertGreater(left, 0, (view, col, target))
                    self.assertNotIn("link_skew", out)
                    continue
                self.assertEqual(left, 0, out.get("link_skew"))
                got = out["link_skew"]
                key = f"{view}.{col} -> {target}"
                self.assertGreater(got["found"][key], 0, got)
                self.assertLessEqual({view, target}, set(got["rebuilt"]), got)
                self.assertNotIn(key, got["left"], got)
                self.assertNotIn("failed", got)
            finally:
                with self._conn() as c:
                    self._drop_feed(c)

    def test_a_dangling_link_whose_ends_did_not_move_is_reported_never_rebuilt(self):
        """A link naming no row of its target while neither view's inputs moved since its
        build is no version skew (a record the target does not list): the settle reports it
        (``not_skew`` and ``left``) and builds nothing again; an end with no table is no
        reading (never an error)."""
        with self._conn() as c:
            view, col, target = self._pair(c)
            self._feed(c, ())
            c.execute("UPDATE biz.state SET notes = notes || '{\"feed\": 1}'")
            try:
                row = c.execute(f"SELECT handle FROM biz.{view} WHERE {col} IS NOT NULL "
                                "ORDER BY handle LIMIT 1").fetchone()[0]
                c.execute(f"UPDATE biz.{view} SET {col} = 'api://nowhere/1@0' WHERE "
                          "handle = %s", (row,))
                calls = []
                got = skew.settle(c, "biz", bv.VIEWS, [view],
                                  lambda names: calls.append(names) or {})
                key = f"{view}.{col} -> {target}"
                self.assertEqual(calls, [])
                self.assertEqual((got["found"][key], got["not_skew"][key], got["left"][key]),
                                 (1, 1, 1), got)
                self.assertNotIn("rebuilt", got)
                # every link resolving: an empty reading
                bv.build(self.dsn, [view], schema=SCHEMA, as_of=AS_OF)
                c.execute("UPDATE biz.state SET notes = notes || '{\"feed\": 1}'")
                self.assertEqual(skew.settle(c, "biz", bv.VIEWS, [view],
                                             lambda names: calls.append(names) or {}), {})
                self.assertEqual(calls, [])
                with mock.patch.object(skew, "_tables", lambda *a: set()):
                    self.assertEqual(skew.dangling(c, "biz", bv.VIEWS, [view]), {})
            finally:
                self._drop_feed(c)


if __name__ == "__main__":
    unittest.main()
