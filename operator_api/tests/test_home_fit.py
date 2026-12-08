"""Home's starting cards come from what the person worked on (operator_api/home_fit.py): the
types of record they acted on, weighed against everyone's, shared over Home's places, each type's
measures from the catalogue. No role, page or person is named anywhere in the rule."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from operator_api import home_fit as hf

TABLES = {"purchase_orders": ["PurchaseOrder"], "batches": ["Batch"], "sales_orders": ["SalesOrder"]}
MEASURES = [
    ("measure_po_value", {"view": "purchase_orders", "date": "order_date"}),
    ("measure_late_pos", {"view": "purchase_orders", "date": ""}),
    ("measure_batches_made", {"view": "batches", "date": "realized_date"}),
    ("measure_batch_holds", {"view": "batches", "date": ""}),
    ("measure_batch_rejects", {"view": "batches", "date": "realized_date"}),
    ("measure_open_orders", {"view": "sales_orders", "date": ""}),
    ("measure_ledger", {"view": "batches", "date": "posted", "tile_by": "account"}),
    ("measure_assembly", {"source": {"type": "AssemblyOrder"}, "date": "realized"}),
]
EVERYONE = {"PurchaseOrder": 1000, "Batch": 500, "SalesOrder": 1000, "AssemblyOrder": 100}


class PickTests(unittest.TestCase):
    def test_a_persons_cards_are_the_measures_of_the_records_they_work_on(self) -> None:
        cards, weights = hf.pick({"PurchaseOrder": 290, "Batch": 3}, EVERYONE, MEASURES, TABLES)
        self.assertEqual([t for t, _w in weights], ["PurchaseOrder", "Batch"])
        # every place goes to purchase orders' measures (snapshot first), a type with
        # almost no weight gets none, and nothing from a type they never touched
        self.assertEqual(cards, ["measure_late_pos", "measure_po_value"])

    def test_a_type_everyone_touches_ranks_below_one_that_is_theirs(self) -> None:
        # more purchase-order records than batches, but purchase orders are in everyone's
        # work and batches are this person's in particular
        _cards, weights = hf.pick({"PurchaseOrder": 40, "Batch": 61, "AssemblyOrder": 18},
                                  EVERYONE, MEASURES, TABLES)
        self.assertEqual(weights[0][0], "Batch")

    def test_places_are_shared_in_proportion_and_cards_take_turns(self) -> None:
        cards, _w = hf.pick({"Batch": 62, "PurchaseOrder": 70, "SalesOrder": 33, "AssemblyOrder": 20},
                            EVERYONE, MEASURES, TABLES, slots=6)
        self.assertEqual(len(cards), len(set(cards)))
        self.assertLessEqual(len(cards), 6)
        # batches 2.6 places, POs 1.7, assembly 1.4, sales 0.4: largest remainder gives 3/2/1/0,
        # and the cards take one of each type in rank order, round and round
        self.assertEqual(cards, ["measure_batch_holds", "measure_late_pos", "measure_assembly",
                                 "measure_batches_made", "measure_po_value", "measure_batch_rejects"])
        self.assertNotIn("measure_ledger", cards)      # a breakdown is no card

    def test_only_measures_the_reader_may_see_are_picked(self) -> None:
        seen = [m for m in MEASURES if m[0] != "measure_late_pos"]
        cards, _w = hf.pick({"PurchaseOrder": 290}, EVERYONE, seen, TABLES)
        self.assertEqual(cards, ["measure_po_value"])

    def test_no_work_or_unknown_types_pick_nothing(self) -> None:
        self.assertEqual(hf.pick({}, EVERYONE, MEASURES, TABLES)[0], [])
        self.assertEqual(hf.pick({"MysteryType": 50}, EVERYONE, MEASURES, TABLES)[0], [])
        self.assertEqual(hf.apportion([], 6), {})

    def test_cardinality_no_card_lost_or_duplicated(self) -> None:
        for n in (1, 10, 60):
            measures = [(f"measure_m{i}", {"view": "batches", "date": ""}) for i in range(n)]
            cards, _w = hf.pick({"Batch": 5}, EVERYONE, measures, TABLES, slots=n)
            self.assertEqual(cards, [f"measure_m{i}" for i in range(n)])

    def test_apportion_gives_every_place_exactly_once(self) -> None:
        got = hf.apportion([("A", 88.7), ("B", 82.2), ("C", 25.5), ("D", 16.4)], 6)
        self.assertEqual(sum(got.values()), 6)
        # 2.50, 2.32, 0.72, 0.46 of a place: floors 2, 2, 0, 0, the two left to C and A
        self.assertEqual(got, {"A": 3, "B": 2, "C": 1})


class FitTests(unittest.TestCase):
    def _reader(self, oid: str):
        return NS(session=NS(subject_oid=oid, identities=(oid,)), email=None, key=f"employee:{oid}")

    def _specs(self):
        return [NS(id=tid) for tid, _e in MEASURES]

    def test_company_readers_keep_the_company_view(self) -> None:
        # who may read the whole company (a permission, never a title) keeps the company view
        with mock.patch("operator_api.feedback.owner_open", return_value=True):
            self.assertEqual(hf.fit(NS(), self._reader("x"), self._specs()).basis, "company")

    def test_a_failed_read_is_said_not_an_empty_home(self) -> None:
        class Pool:
            @contextmanager
            def connection(self):
                raise RuntimeError("database away")
                yield
        backend = NS(pg=lambda: Pool())
        hf._HELD.pop(id(backend), None)
        with mock.patch("operator_api.feedback.owner_open", return_value=False), \
                self.assertLogs("operator_api.home_fit", "WARNING"):
            got = hf.fit(backend, self._reader("x"), self._specs())
        self.assertEqual((got.basis, got.measures), ("unread", []))

    def test_home_reads_only_the_stored_counts_and_says_when_there_are_none(self) -> None:
        import datetime as dt

        class Conn:
            def __init__(self, work):
                self.work = work

            def execute(self, sql):
                # never the sealed actions: the counts the matters cycle kept, and the types
                self.test.assertNotIn("assist.actions", sql)
                return NS(fetchall=lambda: self.work if "person_work" in sql else
                          [("PurchaseOrder", "Purchase order", ["purchase_orders"])])
        at = dt.datetime(2026, 12, 2, 20, tzinfo=dt.timezone.utc)
        Conn.test = self
        held = hf.read_work(Conn([("P1", "PurchaseOrder", 290, 91, at), ("p2", "PurchaseOrder", 10, 91, at)]))
        self.assertEqual((held.people, held.everyone, held.error), (
            {"p1": {"PurchaseOrder": 290}, "p2": {"PurchaseOrder": 10}}, {"PurchaseOrder": 300}, None))
        self.assertEqual((held.tables, held.counted_at), ({"purchase_orders": ["PurchaseOrder"]}, at.isoformat()))
        empty = hf.read_work(Conn([]))
        self.assertEqual(empty.error, "not_counted")
        backend = NS()
        hf._HELD[id(backend)] = empty
        empty.at = 1e18
        try:
            with mock.patch("operator_api.feedback.owner_open", return_value=False), \
                    self.assertLogs("operator_api.home_fit", "WARNING"):
                self.assertEqual(hf.fit(backend, self._reader("p1"), self._specs()).basis, "unread")
        finally:
            hf._HELD.pop(id(backend), None)

    def test_their_own_work_picks_their_cards(self) -> None:
        held = hf._Held()
        held.at = 1e18
        held.people = {"p1": {"PurchaseOrder": 290}, "p2": {"Batch": 200}}
        held.everyone = dict(EVERYONE)
        held.tables = TABLES
        held.names = {"PurchaseOrder": "Purchase order"}
        catalogue = {tid[len("measure_"):]: e for tid, e in MEASURES}
        backend = NS()
        hf._HELD[id(backend)] = held
        try:
            with mock.patch("operator_api.feedback.owner_open", return_value=False), \
                    mock.patch("operator_api.home_fit.person_ids", side_effect=lambda _b, r: [r.key[9:]]), \
                    mock.patch("operating.measures.measures", return_value=catalogue):
                one = hf.fit(backend, self._reader("p1"), self._specs())
                none = hf.fit(backend, self._reader("p3"), self._specs())
        finally:
            hf._HELD.pop(id(backend), None)
        self.assertEqual(one.basis, "work")
        self.assertEqual(one.measures, ["measure_late_pos", "measure_po_value"])
        self.assertEqual([(w.name, w.records) for w in one.work], [("Purchase order", 290)])
        self.assertEqual((none.basis, none.measures), ("none", []))


if __name__ == "__main__":
    unittest.main()
