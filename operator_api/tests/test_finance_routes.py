"""API tests for GET /api/finance/currency-audit (operator_api.finance_routes)."""
from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from operating.currency_audit import CurrencyAuditBucket, CurrencyAuditReport
from operator_api.app import MEASURE_ROUTES, create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend
from operator_api import service_login as sl


class FinanceRoutesTests(unittest.TestCase):
    def _client(self, backend=None):
        auth = DevAuth(fixture_identity("plx", ["staff:analyst"]), mode="mock")
        app = create_app(backend or MockBackend(), auth, secure_cookie=False)
        client = TestClient(app, base_url="http://testserver")
        resp = client.post("/api/auth/dev-login", json={})
        self.assertEqual(resp.status_code, 200)
        return client

    def test_requires_authentication(self):
        auth = DevAuth(fixture_identity("plx", ["staff:analyst"]), mode="mock")
        app = create_app(MockBackend(), auth, secure_cookie=False)
        client = TestClient(app, base_url="http://testserver")
        resp = client.get("/api/finance/currency-audit")
        self.assertEqual(resp.status_code, 401)

    def test_currency_audit_returns_exact_display_order_and_totals(self):
        client = self._client()
        resp = client.get("/api/finance/currency-audit?year=2026")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["year"], 2026)
        self.assertEqual(data["display_order"], ["USD", "CAD", "FUNCTIONAL_CAD"])
        self.assertTrue(data["pilot_excluded"])
        self.assertIn("ytd", data)
        self.assertIn("months", data)
        self.assertEqual(data["ytd"]["usd_amount"], 180000.0)
        self.assertEqual(data["ytd"]["cad_amount"], 270000.0)
        self.assertEqual(data["ytd"]["functional_cad"], 495000.0)
        self.assertEqual(data["ytd"]["exchange_rate_applied"], 1.25)
        self.assertEqual(data["ytd"]["rate_source"], "sage_invoice_exchange_rate")
        self.assertEqual(data["ytd"]["missing_rate_count"], 0)

    def test_invalid_date_window_returns_422(self):
        client = self._client()
        resp = client.get("/api/finance/currency-audit?since=2026-06-01&until=2026-05-01")
        self.assertEqual(resp.status_code, 422)

    def test_custom_backend_hook_preserves_missing_rate_honesty(self):
        class CustomBackend(MockBackend):
            def currency_audit_report(self, who, *, year, since, until, customer_handle=""):
                bucket = CurrencyAuditBucket(
                    period="ytd",
                    usd_amount=1200.0,
                    cad_amount=800.0,
                    functional_cad=2050.0,
                    exchange_rate_applied=1.25,
                    rate_source="sage_invoice_exchange_rate",
                    missing_rate_count=1,
                    missing_rate_usd=200.0,
                    invoice_count=4,
                    line_count=10,
                )
                return CurrencyAuditReport(
                    year=year,
                    since=since,
                    until=until,
                    as_of="2026-12-02T00:00:00+00:00",
                    ytd=bucket,
                    months=[],
                )

        client = self._client(CustomBackend())
        resp = client.get("/api/finance/currency-audit?year=2026")
        self.assertEqual(resp.status_code, 200)
        ytd = resp.json()["ytd"]
        self.assertEqual(ytd["missing_rate_count"], 1)
        self.assertEqual(ytd["missing_rate_usd"], 200.0)

    def test_allowed_for_measure_and_walk_get_routes(self):
        self.assertIn("/api/finance/currency-audit", MEASURE_ROUTES)
        self.assertIsNone(sl.walk_refusal("GET", "/api/finance/currency-audit"))


if __name__ == "__main__":
    unittest.main()
