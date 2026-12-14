"""The pure rules of stock and lots (``business_views_stock``, ``record_lists``): the unit
restating of a history line, a lot's one state and the conflicts behind it, an expiry
placeholder, and a yes/no filter's third choice. The views built over a scratch store are
tested in ``test_inventory_views``."""
from __future__ import annotations

import datetime as dt
import unittest
from decimal import Decimal

from operating import record_lists as rl
from operating.pg import business_views  # noqa: F401  (registers the views first)
from operating.pg import business_views_stock as st

DAY = dt.date(2026, 12, 6)


class Units(unittest.TestCase):
    FACTORS = {("A-1", "CSE"): (Decimal(24), None, None)}

    def test_a_line_is_restated_with_the_items_own_conversion(self):
        got, used = st.to_stock_unit(Decimal(4), "cse ", "A-1", "EA", self.FACTORS)
        self.assertEqual(got, 96)
        self.assertIsNotNone(used)
        self.assertEqual(st.to_stock_unit(Decimal(3), "EA", "A-1", "EA", self.FACTORS),
                         (Decimal(3), None))

    def test_no_unit_or_no_conversion_is_never_read_as_the_stocking_unit(self):
        for unit, item in ((None, "A-1"), ("", "A-1"), ("BX", "A-1"), ("CSE", "B-2")):
            self.assertEqual(st.to_stock_unit(Decimal(5), unit, item, "EA", self.FACTORS),
                             (None, None), (unit, item))
        self.assertEqual(st.to_stock_unit(Decimal(5), "CSE", "A-1", None, self.FACTORS),
                         (None, None))


class LotState(unittest.TestCase):
    def state(self, qc, remaining=None):
        return st.lot_status(qc, remaining)

    def test_the_stored_state_is_what_qc_states_without_the_date(self):
        # released stays released however old its expiry: that is judged at read time
        self.assertEqual(self.state("Released", Decimal(5)), "released")
        self.assertEqual(self.state("Expired"), "expired")
        self.assertEqual(self.state(" quarantine "), "on_hold")

    def test_consumption_hold_and_rejection_come_first(self):
        self.assertEqual(self.state("Released", Decimal(0)), "consumed")
        self.assertEqual(self.state("Finished"), "consumed")
        self.assertEqual(self.state("Quarantine", Decimal(0)), "on_hold")
        self.assertEqual(self.state("Rejected", Decimal(0)), "rejected")
        self.assertIsNone(self.state(None))
        self.assertEqual(self.state(None, Decimal(0)), "consumed")   # nothing left, whatever QC

    def test_a_qc_word_outside_the_sources_enumeration_is_unknown_never_guessed(self):
        # fragments of a known word are not the word: no substring reads "Not Rejected" as rejected
        for word in ("Not Rejected", "Unfinished", "Pre-release", "On Hold", "Expiring"):
            self.assertIsNone(self.state(word, Decimal(5)), word)
            self.assertEqual(st.lot_reason(word, None, None, Decimal(5), False),
                             "qc_status_unknown", word)
        for word in st.QC_WORDS:            # the five the source states are all read
            self.assertIsNotNone(self.state(word.title(), Decimal(5)), word)
            self.assertIsNone(st.lot_reason(word.title(), None, None, None, False), word)

    def test_conflicts_are_flagged_not_fixed(self):
        far = st.expiry_is_placeholder(dt.date(2099, 6, 30), DAY)
        self.assertTrue(far)
        self.assertFalse(st.expiry_is_placeholder(dt.date(2036, 12, 6), DAY))
        self.assertEqual(st.lot_reason("Finished", None, None, Decimal(3), False),
                         "finished_quantity_remains")
        self.assertEqual(st.lot_reason("Released", dt.date(2024, 1, 1), dt.date(2025, 1, 1),
                                       None, False), "expiry_before_receipt")
        self.assertEqual(st.lot_reason("Released", None, None, None, True), "expiry_placeholder")
        self.assertIsNone(st.lot_reason("Released", dt.date(2027, 1, 1), dt.date(2025, 1, 1),
                                        None, False))


class StateAtReadTime(unittest.TestCase):
    def test_every_reader_judges_expiry_with_one_statement_against_the_company_day(self):
        sql = rl.LOT_STATE_SQL
        self.assertIn("'released'", sql)
        self.assertIn("America/New_York", sql)
        self.assertEqual(rl.shown_sql("lots", "status"), sql)        # lists, filters, choices
        self.assertIn(sql, rl.queries()["list__lots__count"].sql)    # the status filter
        from operating import page_reads
        self.assertIn(sql, page_reads.QUERIES["lot_by_handle_or_number"].sql)   # the lot page
        from operating import ontology_tools_sql_catalog as cat
        self.assertIn(sql, cat.DOC_UNTIL_TRAIN[("lots", "status")])  # the Ask dictionary
        self.assertEqual(rl.shown_sql("lots", "qc_status"), '"qc_status"')   # only the state


class NullBooleans(unittest.TestCase):
    def test_a_stored_yes_no_column_offers_not_recorded_and_selects_it(self):
        self.assertEqual([v for v, _ in rl.boolean_values("lots", "on_hold")],
                         ["yes", "no", "unknown"])
        # the batches' on-hold flag is the stored column too (no measure re-reads it, 12-09)
        self.assertEqual([v for v, _ in rl.boolean_values("batches", "on_hold")],
                         ["yes", "no", "ended", "unknown"])
        sql = rl.queries()["list__lots__count"].sql
        self.assertIn("IS NULL", sql)
        self.assertNotIn("IS NOT DISTINCT FROM", sql)

    def test_the_lot_list_filters_by_its_one_state(self):
        spec = rl.specs()["lots"]
        self.assertIsNotNone(spec.filter("status"))
        self.assertIn(("status", "status_reason"), spec.reasons)


if __name__ == "__main__":
    unittest.main()
