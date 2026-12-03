"""Regression tests for Wave 3B Night Pilot Audit backend fixes (2026-12-03).

Covers:
- P0-2: GET /api/alert-kinds returns HTTP 200 even when alert_kinds.json precision carries
  extra audit metadata keys (such as note12_02).
- P1-3a: Direct /po/5482 resolves to PO100414 (supplier_po_number=PO5482) via
  purchase_orders_by_numbers instead of colliding on fm_generated_po_id=5482 (PO100390).
- P2-5: customers_lost excludes redirect customer accounts ("- use <CODE>" / "USE <CODE>")
  while keeping legitimate customer names (e.g. "House of Commons Ottawa").
- P2-2: Sage-only customer object_ids whose "%20" padding was URL-decoded to spaces resolve
  to the stored "%20" object_id under the reader's visible_objects ACL gate.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest import mock

from fastapi.testclient import TestClient
import psycopg

from operating import alert_kinds as ak
from operating import page_reads
from operating.tests import pg_testdb
from operator_api import app as api_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api import insights as ins
from operator_api import models as m
from operator_api import suggest
from operator_api.mock import MockBackend


class AlertKindsApiTests(unittest.TestCase):
    def test_public_registry_validates_against_strict_alert_kinds_model(self) -> None:
        pub = ak.public()
        parsed = m.AlertKinds(**pub)
        self.assertGreater(len(parsed.types), 0)
        self.assertGreater(len(parsed.kinds), 0)
        for item in pub["types"]:
            if item["precision"] is not None:
                self.assertNotIn("note12_02", item["precision"])

    def test_public_strips_future_extra_precision_keys(self) -> None:
        fake_reg = {
            "rule": "test",
            "kinds": [{"kind": "late_po", "label": "Late PO", "surface": "alert"}],
            "types": [{
                "type": "po_late",
                "kind": "late_po",
                "label": "Late purchase order",
                "precision": {
                    "value": 0.95,
                    "checked": 20,
                    "correct": 19,
                    "on": "2026-12-03",
                    "source": "audit",
                    "note": "base note",
                    "note12_02": "extra internal audit note",
                    "internal_sample": "/tmp/sample.tsv",
                },
                "actionable": True,
                "default": "on",
                "home": True,
                "roles": ["purchasing"],
            }],
        }
        with mock.patch.object(ak, "registry", return_value=fake_reg):
            parsed = m.AlertKinds(**ak.public())
        self.assertEqual(len(parsed.types), 1)
        self.assertEqual(parsed.types[0].precision.note, "base note")

    def test_get_api_alert_kinds_returns_200(self) -> None:
        auth = DevAuth(fixture_identity("plx", ["staff:demo"]), mode="mock")
        client = TestClient(
            api_app.create_app(MockBackend(), auth, secure_cookie=False),
            base_url="http://testserver",
        )
        login = client.post("/api/auth/dev-login", json={})
        self.assertEqual(login.status_code, 200, login.text)
        resp = client.get("/api/alert-kinds")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertIn("types", body)
        self.assertIn("kinds", body)


class PurchaseOrderResolutionTests(unittest.TestCase):
    def test_resolve_po_5482_uses_purchase_orders_view_over_fm_generated_po_id_collision(self) -> None:
        atlas_handle = 'api://public.app_purchase_order/%7B%22id%22%3A%22cmunenf2h5c3eb13588%22%7D@1'
        atlas_oid = 'PurchaseOrder:portal.app_purchase_order:{"id":"cmunenf2h5c3eb13588"}'
        wrong_oid_1 = 'PurchaseOrder:portal.app_purchase_order:{"id":"cmunen9vd97d74a3359"}'
        wrong_oid_2 = 'PurchaseOrder:portal.fm_generated_purchase_order:{"id":5482}'

        class _View:
            tools = {"plx.page", "plx.find"}
            access = SimpleNamespace(
                identifier_records=lambda code, otype: frozenset({wrong_oid_1, wrong_oid_2}),
            )

            def _call(self, name, args):
                if name == "plx.page":
                    return {
                        "reads": {
                            "purchase_orders_by_numbers": {
                                "columns": [
                                    "po_number",
                                    "supplier_po_number",
                                    "supplier",
                                    "status",
                                    "pilot",
                                    "handle",
                                ],
                                "rows": [[
                                    "PO100414",
                                    "PO5482",
                                    "Atlas Containers",
                                    "open",
                                    False,
                                    atlas_handle,
                                ]],
                            },
                        },
                        "ids": {atlas_handle: {"object_id": atlas_oid}},
                    }
                return {"candidates": []}

        view = _View()
        for ref in ("5482", "PO5482", "PO 5482", "PO-5482", "PO100414", "100414"):
            with self.subTest(ref=ref):
                self.assertEqual(suggest.resolve_object(view, "PurchaseOrder", ref), atlas_oid)

    def test_purchase_orders_by_numbers_query_executes_cleanly_in_postgres(self) -> None:
        db, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, db)
        q = page_reads.QUERIES["purchase_orders_by_numbers"]
        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute(
                "CREATE TABLE purchase_orders (po_number text, supplier_po_number text, "
                "supplier text, status text, total numeric, total_currency text, "
                "order_date date, requested_date date, promised_date date, pilot boolean, "
                "source_systems text, handle text, withheld text[])"
            )
            pg.execute(
                "INSERT INTO purchase_orders VALUES "
                "('PO100390', 'PO5457', 'PK Chem', 'closed', 40600, 'CAD', "
                " '2026-09-17', '2026-10-21', '2026-10-21', false, 'filemaker,portal', 'h-390', '{}'), "
                "('PO100414', 'PO5482', 'Atlas Containers', 'open', 3169.40, 'CAD', "
                " '2026-09-24', '2026-10-09', '2026-10-09', false, 'filemaker,portal', 'h-414', '{}')"
            )
            variants = ",".join(suggest._po_number_variants("5482"))
            rows = pg.execute(q.sql, {"numbers": variants}).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "PO100414")
            self.assertEqual(rows[0][1], "PO5482")


class SageObjectIdPercentEncodingTests(unittest.TestCase):
    def test_resolve_object_maps_url_decoded_sage_padding_spaces_to_stored_pct20(self) -> None:
        decoded = 'Customer:portal.sage_ar_customer:{"idcust":"ALLS11      "}'
        stored = 'Customer:portal.sage_ar_customer:{"idcust":"ALLS11%20%20%20%20%20%20"}'
        view = SimpleNamespace(
            access=SimpleNamespace(
                visible_objects=lambda ids: frozenset(i for i in ids if i == stored),
            ),
        )
        self.assertEqual(suggest.resolve_object(view, "Customer", decoded), stored)

    def test_resolve_object_fails_closed_when_sage_customer_not_visible(self) -> None:
        decoded = 'Customer:portal.sage_ar_customer:{"idcust":"PHIL04      "}'
        view = SimpleNamespace(
            access=SimpleNamespace(visible_objects=lambda _ids: frozenset()),
        )
        # Unchanged id falls through to the store read and returns 404 without leaking existence.
        self.assertEqual(suggest.resolve_object(view, "Customer", decoded), decoded)


class CustomersLostRedirectFilterTests(unittest.TestCase):
    def test_customers_lost_excludes_redirect_use_code_accounts_and_keeps_real_customers(self) -> None:
        db, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, db)
        sql = {s.id: s for s in ins.builtin()}["customers_lost"].sql
        with psycopg.connect(dsn, autocommit=True) as pg:
            today = pg.execute("SELECT (now() AT TIME ZONE 'America/New_York')::date").fetchone()[0]
            pg.execute(
                "CREATE TABLE sales_invoice_lines (customer text, customer_chain text, "
                "revenue_currency text, invoice_date date, revenue numeric, pilot boolean)"
            )
            samples = [
                ("Bic Wolrd HQ- use BICW12 only", Decimal("7000.00")),
                ("PETRA-1 (NA)-  USE PETRA-1 only!!!  don't use", Decimal("5000.00")),
                ("GOODLIFE FITNESS- use GOVAUG01", Decimal("4000.00")),
                ("SHERATON VANCOUVER AIRPORT - USE SHTORO01", Decimal("3000.00")),
                ("USE CODY12", Decimal("2000.00")),
                ("Amazon Warehouse", Decimal("25000.00")),
                ("House of Commons Ottawa", Decimal("1500.00")),
            ]
            for name, rev in samples:
                pg.execute(
                    "INSERT INTO sales_invoice_lines VALUES (%s, NULL, 'USD', %s, %s, false)",
                    (name, today - dt.timedelta(days=200), rev),
                )
            got = [r[0] for r in pg.execute(sql).fetchall()]
            self.assertEqual(got, ["Amazon Warehouse", "House of Commons Ottawa"])


if __name__ == "__main__":
    unittest.main()
