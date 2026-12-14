"""Unit tests for operating.currency_audit (USD | CAD | Sage Functional CAD)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import unittest

from operating import currency_audit as ca


class CurrencyAuditTests(unittest.TestCase):
    def test_exact_display_order_and_weighted_fx_conversion(self):
        rows = [
            {
                "invoice_date": date(2026, 1, 10),
                "invoice_handle": "inv:1",
                "revenue": Decimal("1000.00"),
                "revenue_currency": "USD",
                "exchange_rate": Decimal("1.25"),
                "source_systems": "sage",
                "pilot": False,
            },
            {
                "invoice_date": date(2026, 1, 15),
                "invoice_handle": "inv:2",
                "revenue": Decimal("500.00"),
                "revenue_currency": "CAD",
                "exchange_rate": Decimal("1.00"),
                "source_systems": "sage",
                "pilot": False,
            },
            {
                "invoice_date": date(2026, 2, 5),
                "invoice_handle": "inv:3",
                "revenue": Decimal("2000.00"),
                "revenue_currency": "USD",
                "exchange_rate": Decimal("1.35"),
                "source_systems": "sage",
                "pilot": False,
            },
        ]
        report = ca.compute_currency_audit(
            rows, year=2026, since="2026-01-01", until="2027-01-01"
        )
        self.assertEqual(report.display_order, ("USD", "CAD", "FUNCTIONAL_CAD"))
        self.assertTrue(report.pilot_excluded)
        self.assertEqual([m.period for m in report.months], ["2026-01", "2026-02"])

        jan, feb = report.months
        self.assertEqual(jan.usd_amount, 1000.0)
        self.assertEqual(jan.cad_amount, 500.0)
        self.assertEqual(jan.functional_cad, 1750.0)
        self.assertEqual(jan.exchange_rate_applied, 1.25)
        self.assertEqual(jan.rate_source, "sage_invoice_exchange_rate")
        self.assertEqual(jan.missing_rate_count, 0)

        self.assertEqual(feb.usd_amount, 2000.0)
        self.assertEqual(feb.cad_amount, 0.0)
        self.assertEqual(feb.functional_cad, 2700.0)
        self.assertEqual(feb.exchange_rate_applied, 1.35)

        # YTD weighted FX = (1000*1.25 + 2000*1.35) / 3000 = 3950 / 3000 = 1.3167
        self.assertEqual(report.ytd.usd_amount, 3000.0)
        self.assertEqual(report.ytd.cad_amount, 500.0)
        self.assertEqual(report.ytd.functional_cad, 4450.0)
        self.assertEqual(report.ytd.exchange_rate_applied, 1.3167)
        self.assertEqual(report.ytd.invoice_count, 3)
        self.assertEqual(report.ytd.line_count, 3)

    def test_pilot_rows_counted_unless_excluded_and_missing_rate_never_guessed(self):
        rows = [
            {
                "invoice_date": date(2026, 3, 1),
                "invoice_handle": "inv:pilot",
                "revenue": Decimal("999999.00"),
                "revenue_currency": "USD",
                "exchange_rate": Decimal("1.40"),
                "source_systems": "bc",
                "pilot": True,
            },
            {
                "invoice_date": date(2026, 3, 2),
                "invoice_handle": "inv:inv_pilot",
                "revenue": Decimal("500000.00"),
                "revenue_currency": "CAD",
                "exchange_rate": Decimal("1.00"),
                "source_systems": "bc",
                "pilot": False,
                "invoice_pilot": True,
            },
            {
                "invoice_date": date(2026, 3, 5),
                "invoice_handle": "inv:missing_fx",
                "revenue": Decimal("400.00"),
                "revenue_currency": "USD",
                "exchange_rate": None,
                "source_systems": "sage",
                "pilot": False,
            },
            {
                "invoice_date": date(2026, 3, 6),
                "invoice_handle": "inv:zero_fx",
                "revenue": Decimal("100.00"),
                "revenue_currency": "USD",
                "exchange_rate": Decimal("0"),
                "source_systems": "sage",
                "pilot": False,
            },
            {
                "invoice_date": date(2026, 3, 7),
                "invoice_handle": "inv:cad_only",
                "revenue": Decimal("250.00"),
                "revenue_currency": "CAD",
                "exchange_rate": Decimal("1.00"),
                "source_systems": "sage",
                "pilot": False,
            },
        ]
        # pilot rows are counted by default (exclude_pilot=False is the named choice)
        counted = ca.compute_currency_audit(
            rows, year=2026, since="2026-01-01", until="2027-01-01"
        )
        self.assertGreater(counted.ytd.usd_amount, 500.0)
        report = ca.compute_currency_audit(
            rows, year=2026, since="2026-01-01", until="2027-01-01", exclude_pilot=True
        )
        # Pilot rows omitted on request; missing-rate USD rows NOT converted into functional_cad
        self.assertEqual(report.ytd.usd_amount, 500.0)
        self.assertEqual(report.ytd.cad_amount, 250.0)
        self.assertEqual(report.ytd.functional_cad, 250.0)
        self.assertIsNone(report.ytd.exchange_rate_applied)
        self.assertEqual(report.ytd.rate_source, "missing")
        self.assertEqual(report.ytd.missing_rate_count, 2)
        self.assertEqual(report.ytd.missing_rate_usd, 500.0)

    def test_acl_masked_revenue_counted_as_hidden_not_leaked(self):
        rows = [
            {
                "invoice_date": date(2026, 4, 1),
                "invoice_handle": "inv:masked",
                "revenue": None,
                "revenue_currency": "USD",
                "exchange_rate": Decimal("1.25"),
                "pilot": False,
            }
        ]
        report = ca.compute_currency_audit(
            rows, year=2026, since="2026-01-01", until="2027-01-01"
        )
        self.assertEqual(report.ytd.usd_amount, 0.0)
        self.assertEqual(report.ytd.functional_cad, 0.0)
        self.assertEqual(report.ytd.hidden_line_count, 1)
        self.assertEqual(report.ytd.line_count, 1)

    def test_guarded_schema_validation_and_pg_aggregate_loader(self):
        with self.assertRaises(ValueError):
            ca.validate_guarded_schema("biz")
        with self.assertRaises(ValueError):
            ca.validate_guarded_schema("public")
        self.assertEqual(ca.validate_guarded_schema("biz_page"), "biz_page")
        self.assertEqual(ca.validate_guarded_schema("biz_sql"), "biz_sql")

        class FakeCursor:
            def __init__(self, rows):
                self.description = []
                self._rows = rows

            def fetchall(self):
                return self._rows

        class FakePG:
            def __init__(self):
                self.queries = []

            def execute(self, sql, params):
                if "pg_catalog.pg_class" in sql:   # the catalog of a whole-row read: none held
                    return FakeCursor([])
                self.queries.append((sql, params))
                if "usd_with_rate" in sql:
                    return FakeCursor([
                        {
                            "month_key": "2026-01",
                            "source_systems": "sage",
                            "line_count": 10,
                            "hidden_line_count": 0,
                            "invoice_count": 3,
                            "usd_amount": Decimal("1000.00"),
                            "cad_amount": Decimal("500.00"),
                            "usd_with_rate": Decimal("1000.00"),
                            "usd_converted_cad": Decimal("1250.00"),
                            "missing_rate_count": 0,
                            "missing_rate_usd": Decimal("0"),
                        }
                    ])
                if "margin_usd_converted_cad" in sql:
                    return FakeCursor([{
                        "month_key": "2026-01",
                        "margin_usd": Decimal("200.00"),
                        "margin_cad": Decimal("100.00"),
                        "margin_usd_converted_cad": Decimal("250.00"),
                        "margin_missing_rate_usd": Decimal("0"),
                    }])
                if "unknown_cost_usd" in sql:
                    return FakeCursor([{"month_key": "2026-01", "unknown_cost_cad": Decimal("44000.00"),
                                        "unknown_cost_usd": Decimal("500.00")}])
                if "NOT IN ('USD', 'CAD')" in sql:
                    return FakeCursor([])
                return FakeCursor([{"invoice_count": 3}])

        pg = FakePG()
        report = ca.load_currency_audit_from_pg(pg, guarded_schema="biz_page", year=2026)
        self.assertEqual(report.ytd.usd_amount, 1000.0)
        self.assertEqual(report.ytd.cad_amount, 500.0)
        self.assertEqual(report.ytd.functional_cad, 1750.0)
        self.assertEqual(report.ytd.exchange_rate_applied, 1.25)
        self.assertEqual(report.ytd.invoice_count, 3)
        self.assertEqual(
            (report.months[0].margin_usd, report.months[0].margin_cad,
             report.months[0].margin_functional_cad),
            (200.0, 100.0, 350.0))
        margin_sql = next(sql for sql, _ in pg.queries if "margin_usd_converted_cad" in sql)
        from operating import governed_truth
        self.assertIn(governed_truth.governed_where("gross_margin", alias="l"), margin_sql)   # one definition
        self.assertNotIn("to_jsonb(sales_invoice_lines)", margin_sql)
        self.assertTrue(all("biz_page.sales_invoice_lines" in sql for sql, _ in pg.queries))
        # the revenue-side queries and the unknown-cost query take their lines from the measures'
        # own definitions, not a hand-written pilot guard
        revenue_where = governed_truth.governed_where("revenue", alias="l")
        self.assertTrue(all(revenue_where in sql for sql, _ in pg.queries
                            if "usd_with_rate" in sql or "NOT IN ('USD', 'CAD')" in sql or "COUNT(DISTINCT" in sql))
        unknown_sql = next(sql for sql, _ in pg.queries if "unknown_cost_usd" in sql)
        self.assertIn(governed_truth.governed_where("revenue_without_cost", alias="l"), unknown_sql)
        self.assertEqual((report.months[0].margin_unknown_cost_cad, report.months[0].margin_unknown_cost_usd),
                         (44000.0, 500.0))


if __name__ == "__main__":
    unittest.main()
