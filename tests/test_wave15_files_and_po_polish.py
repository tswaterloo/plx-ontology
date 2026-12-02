"""Wave 15 regression tests: reader-scoped 2-letter /api/files search (so Ross searching
'PO' hits his own mailbox instead of getting starved by company-wide LIMIT 600) and
preventing internal company email domains from being prefilled as external supplier To."""
from __future__ import annotations

import datetime as dt
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from operating.purchasing_loop import evaluate_po_lifecycle
from operator_api import file_finder as ff


class TestScopedShortCodeFileFinder(unittest.TestCase):
    def test_candidates_sql_for_uses_indexed_comms_units_when_scoped_mail_true(self) -> None:
        unscoped = ff.candidates_sql_for(["po"], scoped_mail=False)
        scoped = ff.candidates_sql_for(["po"], scoped_mail=True)
        self.assertNotIn("biz.comms_units", unscoped)
        self.assertIn("a.unit = ANY(ARRAY(SELECT unit FROM biz.comms_units WHERE audience_key = ANY(%(mail_auds)s)))", scoped)
        self.assertIn("a.words @@ plainto_tsquery('simple', %(t0)s)", scoped)
        self.assertIn("ORDER BY a.ver DESC NULLS LAST LIMIT", scoped)
        self.assertNotIn("ORDER BY a.ver", unscoped)
        self.assertNotIn("ORDER BY s.modified_at", scoped)

    def test_reader_mail_audiences_extracts_per_mailbox_keys_and_ignores_wildcard(self) -> None:
        backend = SimpleNamespace()
        reader = SimpleNamespace()
        with patch(
            "operator_api.served._door_for",
            return_value=(None, "dsn", {"plx.reader_audience": json.dumps(["mail:user-1", "mail:shared-1", "teams:chat:x"])}),
        ):
            self.assertEqual(ff._reader_mail_audiences(backend, reader), ["mail:shared-1", "mail:user-1"])

        with patch(
            "operator_api.served._door_for",
            return_value=(None, "dsn", {"plx.reader_audience": json.dumps(["mail:*", "teams:*"])}),
        ):
            self.assertIsNone(ff._reader_mail_audiences(backend, reader))


class TestSupplierEmailExcludesInternalDomain(unittest.TestCase):
    def test_internal_sender_never_prefilled_as_supplier_to(self) -> None:
        with patch.dict(os.environ, {"PLX_ACTIONS_INTERNAL_DOMAINS": "company.example"}):
            item = evaluate_po_lifecycle(
                {
                    "handle": 'api://public.app_purchase_order/{"id":"po_1"}',
                    "po_number": "PO100568",
                    "supplier": "Acme Packaging",
                    "status": "open",
                    "order_date": "2026-11-01",
                    "requested_date": "2026-11-10",
                },
                events=[
                    {
                        "kind": "invoiced",
                        "said": "2026-11-15T12:00:00Z",
                        "sender": "staff@company.example",
                        "quote": "Forwarding invoice",
                        "confidence": "high",
                        "handle": "graph-mail://m1",
                    }
                ],
                as_of=dt.date(2026, 11, 20),
            )
            self.assertTrue(item.exceptions)
            draft = item.exceptions[0].draft
            self.assertIsNotNone(draft)
            self.assertNotEqual(draft.editable_fields.get("to"), "staff@company.example")


if __name__ == "__main__":
    unittest.main()
