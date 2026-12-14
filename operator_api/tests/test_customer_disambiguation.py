"""Customer name disambiguation: twin Sage accounts (e.g. CAD vs USD under one customer name)
carry their Sage account code and currency in search results and customer page headers."""
from __future__ import annotations

import unittest
from unittest import mock

from operating import page_reads
from operator_api import page_sql


class CustomerDisambiguationTest(unittest.TestCase):
    def test_find_sql_selects_customer_currency(self) -> None:
        # fd1f8629eb: a currency the copies disagree on is said ("systems disagree: ..."), not dropped
        self.assertIn("'customer' AS kind, c.handle AS handle, c.name AS title, "
                      "c.customer_code AS code, c.chain AS context, COALESCE(c.currency, (CASE WHEN",
                      page_reads.FIND_SQL)
        self.assertIn(") AS status", page_reads.FIND_SQL)
        self.assertIn("'customer' AS kind, handle AS handle, name AS title, customer_code AS code, "
                      "chain AS context, currency AS status", page_reads.FIND_NEAR_SQL)

    def test_search_includes_sage_code_and_currency_for_twin_customers(self) -> None:
        rows = {
            "find": [
                {
                    "kind": "customer",
                    "handle": "api://sage.ar_customer/%7B%22idcust%22%3A%22ALLS11%22%7D@v1",
                    "title": "ALL STAR CAR WASH",
                    "code": "ALLS11",
                    "context": None,
                    "status": "CAD",
                    "members": None,
                    "rank": 1,
                },
                {
                    "kind": "customer",
                    "handle": "api://sage.ar_customer/%7B%22idcust%22%3A%22ALLS11USD%22%7D@v1",
                    "title": "ALL STAR CAR WASH",
                    "code": "ALLS11USD",
                    "context": "All Star Group",
                    "status": "USD",
                    "members": None,
                    "rank": 1,
                },
            ]
        }
        with mock.patch.object(page_sql, "read", return_value=(rows, {})):
            got = page_sql.search(object(), object(), "ALL STAR CAR WASH", 10)
        self.assertEqual([(g.label, g.sublabel) for g in got], [
            ("ALL STAR CAR WASH", "ALLS11 · CAD"),
            ("ALL STAR CAR WASH", "ALLS11USD · USD · All Star Group"),
        ])

    def test_customer_page_subtitle_includes_sage_code_and_currency(self) -> None:
        rows = {
            "customer_accounts": [{
                "name": "ALL STAR CAR WASH",
                "customer_code": "ALLS11USD",
                "codes": "sage:ALLS11USD",
                "currency": "USD",
                "handle": "api://sage.ar_customer/alls11usd",
                "withheld": [],
            }],
            "customer_chain_size": [{"accounts": 1}],
            "customer_open_totals": [],
            "customer_open_orders": [],
            "customer_owed": [],
            "customer_invoices": [],
            "customer_sales_years": [],
            "views_as_of": [],
        }
        with mock.patch.object(page_sql, "read", return_value=(rows, {})), \
             mock.patch.object(page_sql, "_sales_order_non_live_handles", return_value={}):
            page = page_sql.account(object(), object(), "customer",
                                    handle="api://sage.ar_customer/alls11usd")
        self.assertEqual(page.title, "ALL STAR CAR WASH")
        self.assertEqual(page.subtitle, "Customer · ALLS11USD · USD")


if __name__ == "__main__":
    unittest.main()
