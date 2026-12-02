"""Wave 16 regression tests: newest-first written_xid ordering on 2-letter /api/files
short-code search and active-only (non-stale) oldest_blocker_days summary on /schedule."""
from __future__ import annotations

from datetime import date
import unittest

from operating.schedule_productivity import build_schedule_productivity_overview
from operator_api import file_finder as ff


class TestWave16Polish(unittest.TestCase):
    def test_short_code_file_search_orders_newest_first_before_limit(self) -> None:
        sql = ff.candidates_sql_for(["po"], scoped_mail=True)
        self.assertIn("ORDER BY a.ver DESC NULLS LAST LIMIT", sql)
        self.assertIn("a.ver AS ver", sql)
        self.assertIn("biz.comms_units", sql)
        self.assertNotIn("ORDER BY s.modified_at", sql)

    def test_undated_mail_candidates_rank_by_ver_desc_before_filename_length(self) -> None:
        old_short = ff._row((
            ff.MAIL, "graph-mail://box/m1#attachment=a1&sha256=" + "a" * 64,
            "PO#3847.pdf", "application/pdf", 100, None, "box", "a" * 64, 12000000,
        ))
        new_long = ff._row((
            ff.MAIL, "graph-mail://box/m2#attachment=a2&sha256=" + "b" * 64,
            "Order Confirmation PO 5573.pdf", "application/pdf", 200, None, "box", "b" * 64, 61170934,
        ))
        out = ff.ranked([old_short, new_long], ["po"])
        self.assertEqual([c.name for c in out], ["Order Confirmation PO 5573.pdf", "PO#3847.pdf"])

    def test_schedule_late_order_formats_short_erp_salesperson_code(self) -> None:
        ov = build_schedule_productivity_overview(
            as_of=date(2026, 12, 2),
            sales_orders=[
                {
                    "handle": "so:live-code",
                    "order_number": "SO-2001",
                    "customer": "Acme Co",
                    "status": "open",
                    "verdict": "late",
                    "order_date": "2026-09-01",
                    "required_date": "2026-11-02",
                    "open_state": "live",
                    "salesperson": "HS",
                },
            ],
        )
        self.assertEqual(ov.blockers[0].owner_name, "Sales rep HS")
        self.assertEqual(ov.blockers[0].owner_department, "Sales")

    def test_schedule_oldest_blocker_summary_ignores_stale_orders_when_active_blockers_exist(self) -> None:
        ov = build_schedule_productivity_overview(
            as_of=date(2026, 12, 2),
            sales_orders=[
                {
                    "handle": "so:live-1",
                    "order_number": "SO-1001",
                    "customer": "Acme Co",
                    "status": "open",
                    "verdict": "late",
                    "order_date": "2026-09-01",
                    "required_date": "2026-11-02",
                    "open_state": "live",
                },
                {
                    "handle": "so:stale-legacy",
                    "order_number": "SO-0001",
                    "customer": "Old Co",
                    "status": "open",
                    "verdict": "late",
                    "order_date": "2022-01-01",
                    "required_date": "2022-07-01",
                    "open_state": "stale",
                },
            ],
        )
        # Active blocker is 30d old; stale 2022 order (1615d) must not distort Card 2 Oldest
        self.assertEqual(ov.blocker_summary.oldest_blocker_days, 30)
        self.assertEqual(ov.blocker_summary.median_wait_days, 30.0)


if __name__ == "__main__":
    unittest.main()
