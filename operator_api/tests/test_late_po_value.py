"""A late purchase order as the list shows it: judged per unreceived line (M6). The days come
from a real expected date whose basis is said; the amount is what is still to receive (the
unreceived quantity x unit price of its open lines), never the whole header total unlabelled;
a header that differs from its lines is said, never silently chosen."""
from __future__ import annotations

import datetime as dt
import unittest
from decimal import Decimal

from operating import po_status as ps
from operator_api import home_needs, models as m, page_sql as ps_sql
from operator_api.presentation import day_words
import re


def row(**kw):
    base = {"handle": "h1", "po_number": "PO1", "supplier": "Acme", "status": "open",
            "verdict": "late", "days_late": 5, "requested_date": dt.date(2026, 11, 1),
            "date_basis": "header_requested_date", "total": Decimal("19662"),
            "total_currency": "USD", "lines_total": Decimal("17400"),
            "lines_total_currency": "USD", "open_lines": 2, "open_unpriced": 0,
            "open_currencies": 1, "open_currency": "USD", "open_value": Decimal("2985")}
    base.update(kw)
    return base


class OpenLinesSqlTest(unittest.TestCase):
    def test_an_unpriced_line_is_unvalued_with_no_case_for_the_view_s_unverified_lines(self):
        """The view carries no unit price and no line total for a line it does not trust
        (``amount_basis`` migrated_unverified): the open value reads that line as NULL like
        any unpriced line, so nothing here names the basis."""
        from operating import page_reads as pr
        self.assertNotIn("amount_basis", pr.OPEN_LINES)
        self.assertNotIn("amount_basis", pr._LINE_VALUE)
        self.assertIn("WHEN l.unit_price > 0 THEN", pr._LINE_VALUE)
        self.assertIn(f"count(*) FILTER (WHERE {pr._OPEN} AND v.value IS NULL) AS open_unpriced",
                      pr.OPEN_LINES)


class LatePoValueTest(unittest.TestCase):
    def po(self, **kw):
        return ps_sql.late_po(row(**kw), {})

    def test_amount_is_the_open_value_not_the_header_total(self):
        po = self.po()
        self.assertEqual((po.amount.amount, po.amount.currency), ("2985", "USD"))
        self.assertIsNone(po.amount_suspect)
        self.assertEqual(po.open_lines, 2)

    def test_header_total_that_differs_from_its_lines_is_said(self):
        po = self.po()
        self.assertIn("data check: the header total 19662 USD differs from its lines' 17400 USD",
                      po.reason)
        agree = self.po(lines_total=Decimal("19662"))
        self.assertNotIn("data check", agree.reason)

    def test_unpriced_open_lines_are_counted_never_valued(self):
        po = self.po(open_unpriced=1)
        self.assertIn("1 of 2 unreceived lines have no price", po.reason)
        self.assertEqual(po.amount.amount, "2985")

    def test_no_priced_open_line_shows_the_whole_total_marked_as_such(self):
        po = self.po(open_value=None, open_currency=None, open_currencies=0, open_unpriced=2)
        self.assertEqual(po.amount.amount, "19662")
        self.assertIn("not what is still to receive", po.amount_suspect)

    def test_open_lines_in_two_currencies_are_never_summed(self):
        po = self.po(open_currencies=2, open_value=Decimal("5000"))
        self.assertEqual(po.amount.amount, "19662")
        self.assertIsNotNone(po.amount_suspect)

    def test_a_price_basis_that_differs_from_the_line_total_is_said(self):
        po = self.po(open_basis_differs=1)
        self.assertIn("price basis differs from line total", po.reason)
        self.assertEqual(po.amount.amount, "2985")
        self.assertNotIn("price basis", self.po(open_basis_differs=0).reason)

    def test_a_whole_order_amount_never_reaches_the_needs_item_unlabelled(self):
        po = self.po(open_value=None, open_currency=None, open_currencies=0, open_unpriced=2)
        self.assertIsNotNone(po.amount_suspect)
        item = home_needs._late_item(po)
        self.assertIsNone(item.amount)
        priced = home_needs._late_item(self.po())
        self.assertEqual(priced.amount.amount, "2985")

    def test_a_line_date_is_said_with_the_header_date_beside_it(self):
        po = self.po(date_basis="line_expected_date", header_requested_date=dt.date(2026, 12, 20))
        self.assertIn(f"An unreceived line's expected date {day_words('2026-11-01')} has passed", po.reason)
        self.assertIn(f"the order header says needed by {day_words('2026-12-20')}", po.reason)
        plain = self.po()
        self.assertIn(f"Needed by {day_words('2026-11-01')}, still open", plain.reason)

    def test_day_words_adds_the_year_only_outside_the_business_year(self):
        today = dt.date(2026, 12, 5)
        self.assertEqual(day_words("2026-12-02", today), "2 Dec")
        self.assertEqual(day_words(dt.date(2025, 3, 4), today), "4 Mar 2025")
        self.assertEqual(day_words("not a day", today), "not a day")

    def test_the_view_states_which_date_judges_the_order(self):
        d = dt.date(2026, 1, 1)
        self.assertEqual(ps.date_basis(ps.Need(d, d)), "header_requested_date")
        self.assertEqual(ps.date_basis(ps.Need(d, d, source="line")), "line_expected_date")
        self.assertEqual(ps.date_basis(ps.Need(d, d, basis="vendor_eta")), "supplier_promised_date")
        self.assertEqual(ps.date_basis(ps.Need(d, d, basis="lead_time")), "lead_time")
        self.assertIsNone(ps.date_basis(ps.Need()))


# Fields that are data (kept ISO, ids, links); every other text field of the model is a human line.
DATA = {m.LatePo: {"object_id", "due_date", "open_url"},
        m.HomeNeedItem: {"id", "kind", "source", "state", "action", "href", "matter_id", "basis_at",
                         "due_at", "verified_at", "object_id", "object_type", "event_type",
                         "alert_kind", "plan_status", "section", "badge"}}
ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def human_text(obj):
    """(field, text) of every string field of the model that is not data, and of its string lists."""
    skip = DATA[type(obj)]
    for name, info in type(obj).model_fields.items():
        value = getattr(obj, name)
        if name in skip:
            continue
        for text in ([value] if isinstance(value, str) else value if isinstance(value, list) else []):
            if isinstance(text, str):
                yield name, text


class NoRawDatesInWordsTest(unittest.TestCase):
    def test_late_po_and_its_needs_item_say_dates_in_words(self):
        for kw in ({}, {"date_basis": "line_expected_date", "header_requested_date": dt.date(2026, 12, 20)},
                   {"date_basis": "supplier_promised_date"},
                   {"promised_date": dt.date(2026, 12, 3)}):
            po = ps_sql.late_po(row(**kw), {})
            item = home_needs._late_item(po)
            for obj in (po, item):
                for name, text in human_text(obj):
                    self.assertIsNone(ISO_DAY.search(text), (type(obj).__name__, name, text))
            self.assertEqual((po.due_date, item.due_at), ("2026-11-01", "2026-11-01"))  # data stays ISO


if __name__ == "__main__":
    unittest.main()
