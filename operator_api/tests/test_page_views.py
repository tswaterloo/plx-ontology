"""A kept page goes stale only when a business view its read read changed (``page_views``):
12-16 live, one view or another was rebuilt every 1-4 minutes and every kept page of every
reader went stale each time, so the biggest customer's page (1-2 min a read under load) was
never current for the numbers check. What a read read is measured from its statements; a
read that named a business table that is no view, or was read in part by another process,
depends on every view, as before."""
from __future__ import annotations

import os
import time
import unittest
from unittest import mock

from operating.pg import business_views_reads as reads
from operator_api import backend as be
from operator_api import page_views as pv
from operator_api.tests import test_last_good_page as lgp


def marks(**at: str) -> pv.ViewMarks:
    return pv.ViewMarks(sorted(at.items()))


def stamp(**at: str) -> tuple:
    return ("served-1", (10, "2026-12-16", marks(**at)))


class StampCurrent(unittest.TestCase):
    def test_only_the_views_read_decide(self) -> None:
        then = stamp(customers="a", sales_orders="b", stock="c")
        self.assertTrue(pv.stamp_current(then, then, None))
        moved = stamp(customers="a", sales_orders="b", stock="c2")
        self.assertTrue(pv.stamp_current(then, moved, frozenset({"customers"})))
        self.assertFalse(pv.stamp_current(then, moved, frozenset({"stock"})))
        self.assertFalse(pv.stamp_current(then, moved, None))          # not measured: all
        self.assertTrue(pv.stamp_current(then, moved, frozenset()))     # read no view
        gone = stamp(sales_orders="b", stock="c2")                      # a view it read gone
        self.assertFalse(pv.stamp_current(then, gone, frozenset({"customers"})))
        other = ("served-2",) + then[1:]                                # the store moved
        self.assertFalse(pv.stamp_current(then, other, frozenset()))
        loads = ("served-1", (11, "2026-12-16", then[1][2]))            # a load ran
        self.assertFalse(pv.stamp_current(then, loads, frozenset()))
        for odd in (None, "x", ("served-1", (10, "t", "not marks")), ("served-1",)):
            self.assertFalse(pv.stamp_current(odd, moved, frozenset()), odd)
            self.assertFalse(pv.stamp_current(then, odd, frozenset()), odd)
        whole_then, whole_now = (then, (0, 0), None), (moved, (0, 0), None)
        self.assertTrue(pv.inputs_current(whole_then, whole_now, frozenset({"customers"})))
        self.assertFalse(pv.inputs_current(whole_then, (moved, (1, 0), None),
                                           frozenset({"customers"})))   # the reader wrote

    def test_what_a_read_read_is_measured_and_fails_closed(self) -> None:
        known = marks(customers="a", sales_orders="b")

        def measured(*sql: str, elsewhere: bool = False):
            with pv.measured() as got:
                for text in sql:
                    reads.seen(text)
                if elsewhere:
                    reads.elsewhere()
            return pv.views_read(got, known)
        self.assertEqual(measured("SELECT * FROM biz.customers WHERE handle = %s",
                                  "SELECT 1 FROM ontology.objects"), {"customers"})
        self.assertEqual(measured(), frozenset())
        # composed statements render quoted names (psycopg.sql.Identifier("biz", view))
        self.assertEqual(measured('SELECT * FROM "biz"."sales_orders" s JOIN biz."customers" c'),
                         {"sales_orders", "customers"})
        self.assertIsNone(measured('SELECT * FROM "biz"."lineage"'))
        self.assertIsNone(measured("SELECT * FROM biz.lineage"))        # no view: every view
        self.assertIsNone(measured("SELECT * FROM biz.state"))
        self.assertIsNone(measured("SELECT * FROM biz.customers", elsewhere=True))
        self.assertIsNone(pv.views_read(None, known))
        with pv.measured() as got:
            reads.seen("SELECT * FROM biz.customers")
        self.assertIsNone(pv.views_read(got, ("not", "marks")))
        with pv.measured() as got, reads.unseen():
            reads.seen("SELECT * FROM biz.state")                       # the stamp's own read
        self.assertEqual(pv.views_read(got, known), frozenset())


class KeptPageStaleOnlyOnItsViews(lgp._LastGoodPageBase):
    def setUp(self) -> None:
        lgp.LastGoodPage.setUp(self)
        self.inputs = stamp(customers="a", sales_orders="b")
        patched = mock.patch.object(be.WorkspaceBackend, "inputs_stamp",
                                    lambda backend: self.inputs)
        patched.start()
        self.addCleanup(patched.stop)
        marks_ = mock.patch.object(be, "_marks_stamp", lambda view, own_issued=True: None)
        marks_.start()
        self.addCleanup(marks_.stop)

    def reading(self, total: int, *sql: str, elsewhere: bool = False):
        calls: list = []

        def read():
            calls.append(1)
            for text in sql:
                reads.seen(text)
            if elsewhere:
                reads.elsewhere()
            return lgp.page(total)
        return read, calls

    def wait_kept(self, who, total: int) -> None:
        key = (who.key, who.mode, ("late", 0, 25))
        for _ in range(400):
            held = self.backend._good.get(key)
            if held is not None and held[1].total == total and not self.backend._refreshing:
                return
            time.sleep(0.02)
        self.fail("fresh page not kept")

    def test_a_change_to_a_view_it_did_not_read_keeps_it_current(self) -> None:
        who = lgp.reader("grp-a")
        read, _ = self.reading(3, "SELECT * FROM biz.customers")
        self.serve(who, read)
        again, calls = self.reading(9, "SELECT * FROM biz.customers")
        self.inputs = stamp(customers="a", sales_orders="b2")      # another view changed
        got = self.serve(who, again)
        self.assertEqual((got.total, got.stale_since, calls), (3, None, []))
        self.inputs = stamp(customers="a2", sales_orders="b2")     # a view it read changed
        got = self.serve(who, again)
        self.assertEqual(got.total, 3)
        self.assertIsNotNone(got.stale_since)
        self.wait_kept(who, 9)

    def test_a_read_whose_views_are_not_all_known_is_stale_on_any_change(self) -> None:
        for sql, elsewhere in ((("SELECT * FROM biz.lineage",), False),
                               (("SELECT * FROM biz.customers",), True)):
            with self.subTest(sql=sql, elsewhere=elsewhere):
                who = lgp.reader("grp-" + str(elsewhere))
                self.inputs = stamp(customers="a", sales_orders="b")
                read, _ = self.reading(3, *sql, elsewhere=elsewhere)
                self.serve(who, read)
                self.inputs = stamp(customers="a", sales_orders="b3")
                again, _ = self.reading(5, *sql, elsewhere=elsewhere)
                got = self.serve(who, again)
                self.assertIsNotNone(got.stale_since)
                self.wait_kept(who, 5)

    def serve(self, who, read):
        with mock.patch.dict(os.environ, {"PLX_EXCLUDED_PEOPLE_OIDS": ""}):
            return self.backend._serving(who, ("late", 0, 25), read)


if __name__ == "__main__":
    unittest.main()
