"""A purchase order's order date in ``purchase_orders``: the earliest day any copy states (no
threshold). The Portal's migration day on a FileMaker order, or a BC posting after the Portal
order, is never earlier than the order it copies; a sentinel day is none; an order with no
stated day states none. A FileMaker copy whose order date is blank (FileMaker stopped filling
it in April 2026: the Portal then dated 404 orders by its 2026-09-30 load) is dated by
FileMaker's own creation time of the order, its America/New_York day; the lead-time due date
reads the same day. Checked on the view's own date rule over copies."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import unittest

from operating import po_status
from operating.pg import business_views_supply as sup
from operating.pg.business_views import Cell, Rec


def copy(day, created=None, binding="portal.app_purchase_order"):
    cells = {}
    for prop, value in (("order_date", day), ("fm_created_at", created)):
        if value is not None:
            cells[prop] = [Cell(value, None, None, f"row.{prop}", 1, "[]", f"h-{prop}-{value}")]
    return Rec(f"PurchaseOrder:{binding}:{day}-{created}", "PurchaseOrder", binding, "",
               cells=cells)


class Row:
    def __init__(self):
        self.values, self.cites = {}, {}

    def read(self, cell, column, value=None, *, rec=None):
        self.values[column] = None if cell is None else value
        if cell is not None:
            self.cites[column] = cell.handle


def date_of(*copies):
    row = Row()
    sup._stated_order_date(row, sup.Thing([c if isinstance(c, Rec) else copy(c)
                                           for c in copies]))
    return row


class OrderDateTest(unittest.TestCase):
    def test_the_earliest_copy_is_the_order_date_and_is_cited(self):
        got = date_of("2026-03-28", "2018-12-06")   # Portal migration day, FileMaker's own
        self.assertEqual(got.values["order_date"], dt.date(2018, 12, 6))
        self.assertEqual(got.cites["order_date"], "h-order_date-2018-12-06")
        # a BC posting a few days after the Portal order
        self.assertEqual(date_of("2026-10-31", "2026-10-27").values["order_date"],
                         dt.date(2026, 10, 27))

    def test_one_copy_keeps_its_day_even_a_busy_one(self):
        self.assertEqual(date_of("2026-03-28").values["order_date"], dt.date(2026, 3, 28))

    def test_a_sentinel_or_blank_is_no_day(self):
        self.assertEqual(date_of("1900-01-01", "2026-05-02").values["order_date"],
                         dt.date(2026, 5, 2))
        self.assertIsNone(date_of("1900-01-01").values["order_date"])
        self.assertIsNone(date_of(None, "").values["order_date"])

    def test_a_filemaker_order_with_no_order_date_is_dated_by_its_creation_day(self):
        """Served 12-01 (PO5623 / Portal PO100546): FileMaker created the order 11-16 at
        11:32 New York time and left its order date blank; the Portal's copy is dated 11-18
        (its load). The order's date is 11-16, cited to FileMaker's creation stamp, and an
        evening stamp is its New York day, not the UTC one."""
        fm = copy("", "2026-11-16T16:32:12.000000Z", "portal.fm_generated_purchase_order")
        got = date_of("2026-11-18", fm)
        self.assertEqual(got.values["order_date"], dt.date(2026, 11, 16))
        self.assertEqual(got.cites["order_date"], "h-fm_created_at-2026-11-16T16:32:12.000000Z")
        late = copy(None, "2026-09-30T23:30:00Z", "portal.fm_generated_purchase_order")
        self.assertEqual(date_of(late).values["order_date"], dt.date(2026, 9, 30))
        # a stated order date leads: the creation stamp is only its stand-in
        both = copy("2026-01-05", "2025-12-20T15:00:00Z", "portal.fm_generated_purchase_order")
        self.assertEqual(date_of(both).values["order_date"], dt.date(2026, 1, 5))

    def test_the_lead_time_due_date_counts_from_the_same_day(self):
        """Served 12-01 (PO5508, Actera): created 10-01 with FileMaker's own 40-day lead time
        and no order date: due 11-10, so the open order is judged late, never undated."""
        props = {"order_date": [{"value": ""}],
                 "fm_created_at": [{"value": "2026-10-01T15:59:13Z", "property": "fm_created_at"}],
                 po_status.LEAD_TIME: [{"value": "40"}]}
        start, days, _rows = po_status._lead_time(props)
        self.assertEqual((start, days), (dt.date(2026, 10, 1), Decimal(40)))
        self.assertIsNone(po_status._lead_time({**props, "fm_created_at": []}))


if __name__ == "__main__":
    unittest.main()
