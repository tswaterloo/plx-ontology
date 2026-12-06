"""A Records list says why a status reads as it does: a purchase order's status and verdict read
with their ``*_reason`` columns, said in the one set of words (``unjudged_words.reason_words``),
and a BC pilot order said on its row and offered as a filter by ``po_pilot``'s one rule (pilot
12-02: the PO list showed "Unknown" and an empty Verdict with no reason, test orders unmarked).

SYNTHETIC rows; the list statement's text is checked, not run. Evidence: ``isolated-fixture``
(the live table was read with these statements on 12-02: 375 pilot rows, 11,342 not)."""
from __future__ import annotations

import unittest

from operating import record_lists as rl
from operating.po_pilot import PILOT_WORDS, bc_pilot_po_sql
from operating.unjudged_words import reason_words
from operator_api import models as m
from operator_api import page_sql


class OpenOrdersNote(unittest.TestCase):
    def test_pilot_orders_left_out_are_said_beside_the_open_count_never_added_to_it(self):
        self.assertEqual(page_sql._orders_note(5, 1, ["CAD 10.00"], 0, 5, pilot=2),
                         "5 open, 1 late, 2 BC pilot left out; worth CAD 10.00.")
        self.assertEqual(page_sql._orders_note(5, 0, [], 0, 5), "5 open.")


class Reasons(unittest.TestCase):
    def setUp(self) -> None:
        self.spec = rl.specs()["purchase_orders"]

    def cells(self, row):
        cells = [m.BizCell(text=row.get(c.name)) for c in self.spec.columns]
        page_sql._say_why(self.spec, row, cells)
        return {c.name: cells[i] for i, c in enumerate(self.spec.columns)}

    def test_the_list_reads_each_status_with_its_reason_and_the_pilot_flag(self) -> None:
        self.assertEqual(self.spec.reasons, (("status", "status_reason"), ("verdict", "verdict_reason")))
        self.assertIn(rl.PILOT, [f.name for f in self.spec.filters])
        q = rl.queries()[rl.list_name("purchase_orders", self.spec.sort, "desc")].text()
        self.assertIn('"status_reason"', q)
        self.assertIn('"verdict_reason"', q)
        self.assertIn(f'{bc_pilot_po_sql("purchase_orders")} AS "pilot"', q)
        count = rl.queries()["list__purchase_orders__count"].text()
        self.assertIn(f"(%(f_pilot)s = '' OR {bc_pilot_po_sql('purchase_orders')} = (%(f_pilot)s = 'yes'))", count)

    def test_reasons_are_said_in_words_never_left_blank(self) -> None:
        got = self.cells({"status": "unknown", "status_reason": "sage_unmapped", "verdict": "unknown",
                          "verdict_reason": "status_unknown", "pilot": False})
        self.assertEqual(got["status"].why, reason_words("sage_unmapped"))
        self.assertEqual(got["verdict"].why, "Its status isn't known, so lateness isn't judged.")
        got = self.cells({"status": "open", "verdict": "unknown", "verdict_reason": "no_requested_date"})
        self.assertIsNone(got["status"].why)
        self.assertEqual(got["verdict"].why, "No requested-by date is recorded, so lateness isn't judged.")
        # a reason code nobody worded yet is still said, never dropped
        got = self.cells({"status": "unknown", "status_reason": "a_new_reason"})
        self.assertEqual(got["status"].why, "The check couldn't read what it needs.")
        got = self.cells({"status": "closed", "status_reason": "complete_in_sage"})
        self.assertEqual(got["status"].why, "Complete in Sage.")

    def test_a_pilot_order_is_said_on_its_status(self) -> None:
        got = self.cells({"status": "draft", "verdict": "neither", "pilot": True})
        self.assertEqual(got["status"].why, PILOT_WORDS)
        got = self.cells({"status": "unknown", "status_reason": "quantities_unknown", "pilot": True})
        self.assertTrue(got["status"].why.startswith(PILOT_WORDS))
        self.assertIn("quantities", got["status"].why)

    def test_a_hidden_status_gets_no_reason(self) -> None:
        cells = [m.BizCell(text=None, hidden=c.name == "status") for c in self.spec.columns]
        page_sql._say_why(self.spec, {"status_reason": "sage_unmapped"}, cells)
        self.assertIsNone(cells[[c.name for c in self.spec.columns].index("status")].why)


if __name__ == "__main__":
    unittest.main()
