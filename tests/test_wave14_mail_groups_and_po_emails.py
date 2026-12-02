"""Wave 14 regression tests: per-email-reading mail_handle_groups door checks (with
strict fail-closed enforcement and citation stripping), migration 0098 match, and
guarded-schema supplier email prefill for PO Draft Follow-Up."""
from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from operating import assist_matters as am
from operating.autopilot_reading import citations_readable, may_show
from operating.purchasing_loop import _attach_supplier_emails
from operator_api.assist_routes import _door


class TestMailHandleGroupsDoor(unittest.TestCase):
    def test_internal_email_allowed_when_reader_copy_allowed_and_colleague_copy_stripped(self) -> None:
        item = {
            "item_id": "m-internal",
            "audiences": ["mail:sender-oid", "mail:reader-oid"],
            "markings": [],
            "citations": ["graph-mail://sender-oid/m1", "graph-mail://reader-oid/m1"],
            "mail_handle_groups": [["graph-mail://sender-oid/m1", "graph-mail://reader-oid/m1"]],
        }
        may_read = lambda a: a == "mail:reader-oid"
        refused = {"graph-mail://sender-oid/m1": "denied", "graph-mail://reader-oid/m1": None}
        self.assertTrue(citations_readable(item["citations"], refused, mail_handle_groups=item["mail_handle_groups"]))
        self.assertTrue(may_show(item, may_read=may_read, held=set(), refused=refused, cited=item["citations"]))

        # Verify _door both allows the item AND strips the colleague's mailbox handle from citations
        backend = SimpleNamespace(autopilot_grant=(may_read, set(), lambda hs: {h: refused[h] for h in hs}))
        allowed = _door(backend, SimpleNamespace())([item])
        self.assertEqual(allowed, {"m-internal"})
        self.assertEqual(item["citations"], ["graph-mail://reader-oid/m1"])

    def test_undecided_colleague_copy_is_stripped_too(self) -> None:
        # the door returns only the handles it decided; a colleague's copy it never decided
        # must not stay on the item (it would show who else got the mail)
        item = {
            "item_id": "m-undecided",
            "audiences": ["mail:sender-oid", "mail:reader-oid"],
            "markings": [],
            "citations": ["graph-mail://sender-oid/m2", "graph-mail://reader-oid/m2"],
            "mail_handle_groups": [["graph-mail://sender-oid/m2", "graph-mail://reader-oid/m2"]],
        }
        may_read = lambda a: a == "mail:reader-oid"
        decided = {"graph-mail://reader-oid/m2": None}
        backend = SimpleNamespace(autopilot_grant=(may_read, set(), lambda hs: {h: decided[h] for h in hs if h in decided}))
        allowed = _door(backend, SimpleNamespace())([item])
        self.assertEqual(allowed, {"m-undecided"})
        self.assertEqual(item["citations"], ["graph-mail://reader-oid/m2"])

    def test_multi_email_matter_blocked_if_any_email_reading_is_unreadable(self) -> None:
        item = {
            "item_id": "m-mixed",
            "audiences": ["mail:sender-oid", "mail:reader-oid", "mail:hr-oid"],
            "markings": [],
            "citations": [
                "graph-mail://sender-oid/m1",
                "graph-mail://reader-oid/m1",
                "graph-mail://sender-oid/m2-private",
                "graph-mail://hr-oid/m2-private",
            ],
            "mail_handle_groups": [
                ["graph-mail://sender-oid/m1", "graph-mail://reader-oid/m1"],
                ["graph-mail://sender-oid/m2-private", "graph-mail://hr-oid/m2-private"],
            ],
        }
        may_read = lambda a: a == "mail:reader-oid"
        refused = {
            "graph-mail://sender-oid/m1": "denied",
            "graph-mail://reader-oid/m1": None,
            "graph-mail://sender-oid/m2-private": "denied",
            "graph-mail://hr-oid/m2-private": "denied",
        }
        self.assertFalse(may_show(item, may_read=may_read, held=set(), refused=refused, cited=item["citations"]))

    def test_mixed_email_and_restricted_record_handle_blocked(self) -> None:
        item = {
            "item_id": "m-rec",
            "audiences": ["mail:sender-oid", "mail:reader-oid"],
            "markings": [],
            "citations": ["graph-mail://sender-oid/m1", "graph-mail://reader-oid/m1", "erp://secret/1"],
            "mail_handle_groups": [["graph-mail://sender-oid/m1", "graph-mail://reader-oid/m1"]],
        }
        may_read = lambda a: a == "mail:reader-oid"
        refused = {
            "graph-mail://sender-oid/m1": "denied",
            "graph-mail://reader-oid/m1": None,
            "erp://secret/1": "denied",
        }
        self.assertFalse(may_show(item, may_read=may_read, held=set(), refused=refused, cited=item["citations"]))

    def test_legacy_item_without_mail_handle_groups_stays_strict_all(self) -> None:
        item = {
            "item_id": "m-legacy",
            "audiences": ["mail:sender-oid", "mail:reader-oid"],
            "markings": [],
            "citations": ["graph-mail://sender-oid/m1", "graph-mail://reader-oid/m1"],
        }
        may_read = lambda a: a == "mail:reader-oid"
        refused = {"graph-mail://sender-oid/m1": "denied", "graph-mail://reader-oid/m1": None}
        self.assertFalse(may_show(item, may_read=may_read, held=set(), refused=refused, cited=item["citations"]))

    def test_migration_0098_matches_items_view_ddl_3(self) -> None:
        mig = Path(__file__).resolve().parents[1] / "operating/pg/migrations/0098_assist_mail_groups.sql"
        self.assertIn(am.items_view_ddl(3)[0], mig.read_text(encoding="utf-8"))


class _FakeCur:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _FakeSuppPg:
    def __init__(self, suppliers):
        self.suppliers = suppliers

    def execute(self, sql: str, params=None):
        if "to_regclass" in sql:
            return _FakeCur([(True,)])
        return _FakeCur(self.suppliers)


class TestAttachSupplierEmails(unittest.TestCase):
    def test_populates_supplier_email_by_handle_and_name_without_overwriting_existing(self) -> None:
        pg = _FakeSuppPg([
            {"handle": "supp:1", "name": "Acme Packaging", "email": "Orders <orders@acme.example>"},
            {"handle": "supp:2", "name": "Cedar Oils", "email": "dispatch@cedar.example"},
        ])
        po_rows = [
            {"po_number": "1001", "supplier_handle": "supp:1", "supplier": "Acme Packaging"},
            {"po_number": "1002", "supplier_handle": None, "supplier": "cedar oils"},
            {"po_number": "1003", "supplier_handle": "supp:1", "supplier": "Acme Packaging", "supplier_email": "custom@acme.example"},
        ]
        _attach_supplier_emails(pg, "biz_sql", po_rows)
        self.assertEqual(po_rows[0]["supplier_email"], "orders@acme.example")
        self.assertEqual(po_rows[1]["supplier_email"], "dispatch@cedar.example")
        self.assertEqual(po_rows[2]["supplier_email"], "custom@acme.example")


if __name__ == "__main__":
    unittest.main()
