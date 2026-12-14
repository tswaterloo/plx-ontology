"""The purchase orders past their date, one read (``operator_api.late_page``): Home's card and
the "see all" list state the same total, the date groups add up to it, and no group is dropped
(12-06: the card said 43, its list could page 9, and what the count leaves out was not said).
12-08: the quiet ones (nothing recorded since their date) are a sub-count INSIDE the total,
never a group out of it, and an estimate passed is said as an estimate, never "late"."""
import unittest
from types import SimpleNamespace
from unittest import mock

from operating import po_status
from operator_api import late_page as lp
from operator_api import models as m
from operator_api import page_sql

ROWS = [{"date_basis": "supplier_lead_time", "stale": False, "late": 39},
        {"date_basis": "supplier_promised_date", "stale": False, "late": 5},
        {"date_basis": "lead_time", "stale": False, "late": 2},
        {"date_basis": None, "stale": False, "late": 1},
        {"date_basis": "supplier_lead_time", "stale": True, "late": 3}]


def read(late_rows=ROWS, count=50, left=None):
    def fake(backend, reader, reads, ids=False):
        names = [r["name"] for r in reads]
        out = {}
        for n in names:
            if n.endswith("_count"):
                out[n] = [{"late": count}]
            elif n.endswith("_list"):
                out[n] = []
            elif n.endswith("_buckets"):
                out[n] = late_rows
            elif n == "late_po_left_out":
                out[n] = [left if left is not None else {"bc_pilot": 2, "test_records": 0}]
            elif n == "views_as_of":
                out[n] = [{"view": "purchase_orders", "built_at": "2026-12-06T12:00:00+00:00"}]
            elif n == "alert_runs":
                out[n] = []
        return out, {}
    return fake


class Buckets(unittest.TestCase):
    def page(self, **kw):
        with mock.patch.object(page_sql, "read", read(**kw)), \
                mock.patch("operator_api.po_closing.params", lambda *a: {"closed": "", "alive": ""}):
            return lp.late_page(object(), object())

    def test_the_listed_groups_add_up_to_the_total_the_card_and_list_state(self):
        got = self.page()
        listed = [b for b in got.buckets if b.kind == "listed"]
        self.assertEqual(got.total, 50)
        self.assertEqual(sum(b.count for b in listed), got.total)   # the quiet 3 included
        self.assertNotIn("unplaced", [b.id for b in got.buckets])

    def test_no_group_is_dropped_an_order_with_no_basis_and_an_unnamed_basis_are_said(self):
        rows = ROWS + [{"date_basis": "some_new_basis", "stale": False, "late": 4}]
        got = self.page(late_rows=rows, count=54)
        by = {b.id: b for b in got.buckets}
        self.assertEqual(by["none"].count, 1)
        self.assertEqual(by["none"].label, lp.NO_BASIS)
        self.assertEqual(by["some_new_basis"].label, "Some new basis")
        self.assertEqual(sum(b.count for b in got.buckets if b.kind == "listed"), 54)

    def test_the_quiet_ones_are_a_sub_count_inside_the_total_and_what_was_left_out_is_said(self):
        got = self.page()
        by = {b.id: b for b in got.buckets}
        self.assertEqual((by["stale"].count, by["stale"].kind), (3, "no_sign_of_life"))
        # they are in their date group too: never taken out of the count, never a verdict
        self.assertEqual(by["supplier_lead_time"].count, 42)
        self.assertNotRegex(by["stale"].label.lower(), r"closed|sign of life|stale")
        self.assertIn("nothing recorded", by["stale"].label.lower())
        self.assertEqual((by["bc_pilot"].count, by["bc_pilot"].kind), (2, "left_out"))
        self.assertTrue(by["bc_pilot"].note)
        # its name is what the measure says it is, never the parameter's id
        from operating import measures
        said = {p["id"]: p for p in measures.parameters_of(
            measures.measures()["late_purchase_orders"])}["bc_pilot"]["says"]
        self.assertEqual(by["bc_pilot"].label, "Left out by default: " + said.split(" (")[0])
        self.assertNotIn("bc pilot", by["bc_pilot"].label)

    def test_a_total_the_groups_do_not_place_is_said_never_dropped(self):
        got = self.page(count=53)
        by = {b.id: b for b in got.buckets}
        self.assertEqual(by["unplaced"].count, 3)

    def test_every_date_basis_the_view_can_state_has_its_own_words(self):
        for basis in ("header_requested_date", "line_expected_date", "supplier_promised_date"):
            self.assertIn(basis, lp.BASIS_LABELS)
        # facts, never a verdict: no group calls an order late, and none is a worked-out date
        for basis, label in lp.BASIS_LABELS.items():
            self.assertNotIn("late", label.lower(), basis)
        self.assertFalse({"lead_time", "supplier_lead_time"} & set(lp.BASIS_LABELS))

    def test_the_wrappers_return_the_same_total_and_page_as_the_one_read(self):
        with mock.patch.object(page_sql, "read", read()), \
                mock.patch("operator_api.po_closing.params", lambda *a: {"closed": "", "alive": ""}):
            total, items, as_of = lp.late_pos(object(), object())
            page = lp.late_page(object(), object())
        self.assertEqual((total, items, as_of), (page.total, page.items, page.as_of))
        self.assertIs(page_sql.late_pos, lp.late_pos)


class LateListNeverSwitchesEngine(unittest.TestCase):
    def test_a_door_that_cannot_read_is_an_error_never_the_other_engines_count(self):
        from operator_api import backend_screens as bs
        from operator_api.errors import UserFacing
        cls = next(c for c in vars(bs).values() if isinstance(c, type) and "late_list" in vars(c))
        old_engine = mock.Mock()
        me = SimpleNamespace(doors=SimpleNamespace(get=lambda r: object()), pg_dsn="x",
                             _late_list=old_engine,
                             _serving=lambda reader, key, fn, inputs=None, reading=None: fn(),
                             _screen_inputs=lambda **k: None)
        reader = SimpleNamespace(session=SimpleNamespace(view_as=False))
        with mock.patch.object(page_sql, "alerts_on", return_value=False), \
                mock.patch.object(page_sql, "on", return_value=False), \
                mock.patch("operator_api.po_closing.params", lambda *a: {}), \
                mock.patch.object(lp, "late_page", side_effect=page_sql.PageDoorUnavailable("busy")):
            with self.assertRaises(UserFacing):
                cls.late_list(me, reader, offset=0, limit=25)
        old_engine.assert_not_called()

    def test_the_list_carries_the_groups_and_the_stale_total_from_the_same_read(self):
        from operator_api import backend_screens as bs
        cls = next(c for c in vars(bs).values() if isinstance(c, type) and "late_list" in vars(c))
        got_page = lp.LatePage(47, [], "2026-12-06T12:00:00+00:00",
                               [m.LateBucket(id="supplier_lead_time", label="x", count=47, kind="listed"),
                                m.LateBucket(id="stale", label=lp.STALE_LABEL, count=3,
                                             kind="no_sign_of_life")])
        me = SimpleNamespace(doors=SimpleNamespace(get=lambda r: object()), pg_dsn="x",
                             freshness=lambda: SimpleNamespace(as_of=None),
                             _serving=lambda reader, key, fn, inputs=None, reading=None: fn(),
                             _screen_inputs=lambda **k: None)
        reader = SimpleNamespace(session=SimpleNamespace(view_as=False))
        with mock.patch.object(page_sql, "alerts_on", return_value=True), \
                mock.patch.object(page_sql, "po_dating", return_value=None), \
                mock.patch("operator_api.po_closing.params", lambda *a: {}), \
                mock.patch.object(lp, "late_page", return_value=got_page):
            out = cls.late_list(me, reader, offset=0, limit=8)
        self.assertEqual((out.total, out.stale_total), (47, 3))
        self.assertEqual([b.id for b in out.buckets], ["supplier_lead_time", "stale"])


if __name__ == "__main__":
    unittest.main()
