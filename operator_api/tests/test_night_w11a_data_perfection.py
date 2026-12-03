"""Wave 11A tests: fallback record labels, server-side mc-question-prep filtering
(including View-As), and bracket-stub outgoing draft guards across assist_plan_hygiene,
assist_matters, and autopilot_area._prepared_read."""
from __future__ import annotations

import datetime as dt
import unittest
from types import SimpleNamespace
from unittest import mock

from operating import assist_matters as am
from operating import assist_plan_hygiene as aph
from operating.pg import generic_records as gr
from operator_api import assist_workflows as api_wf
from operator_api.autopilot_area import AutopilotAreaMixin


def _make_reader(
    email: str = "alex@acme-mfg.example",
    *,
    view_as: bool = False,
    object_id: str = "emp-1",
):
    emp = SimpleNamespace(object_id=object_id, email=email)
    session = SimpleNamespace(
        view_as=view_as,
        identities=(email, object_id),
        employee=emp,
    )
    return SimpleNamespace(email=email, session=session, principal=f"employee:{object_id}")


class FallbackRecordLabelTests(unittest.TestCase):
    def test_sales_order_and_core_fallbacks_prevent_none_labels(self) -> None:
        self.assertEqual(
            gr.fallback_record_label(
                "SalesOrder", None,
                {"fm_id": "109", "customer_po": "MARCH 2025", "required_date": "2025-03-28"},
            ),
            "Sales Order MARCH 2025",
        )
        self.assertEqual(
            gr.fallback_record_label(
                "SalesOrder", "NA",
                {"fm_id": "11", "customer_po": None, "required_date": "2024-10-24"},
            ),
            "SO-FM-11",
        )
        self.assertEqual(
            gr.fallback_record_label(
                "SalesOrder", None,
                {"order_date": "2024-06-26", "status": "Closed"},
            ),
            "Sales Order 2024-06-26",
        )
        self.assertEqual(
            gr.fallback_record_label(
                "PurchaseOrder", None,
                {"fm_generated_po_id": "100", "order_date": "2016-08-08"},
            ),
            "PO-FM-100",
        )
        self.assertEqual(
            gr.fallback_record_label("Batch", None, {"lot_number": "BC-00A"}),
            "Lot BC-00A",
        )
        self.assertEqual(
            gr.fallback_record_label("Product", None, {"external_id": "fm-bulk-1387"}),
            "Product fm-bulk-1387",
        )
        self.assertEqual(
            gr.fallback_record_label("Supplier", None, {"rep_email": "sales@northfield.example"}),
            "sales@northfield.example",
        )
        # Existing clean label is preserved unchanged
        self.assertEqual(
            gr.fallback_record_label("SalesOrder", "OR1000152132", {"customer_po": "PO-0002"}),
            "OR1000152132",
        )


class ServerWorkflowTemplateFilterTests(unittest.TestCase):
    def test_mc_question_prep_hidden_for_staff_and_view_as_shown_for_owner(self) -> None:
        class _Backend:
            def __init__(self, owners: set[str]):
                self._owners = owners

            def _is_owner(self, reader) -> bool:
                return getattr(reader, "email", "") in self._owners

        backend = _Backend({"owner@acme-mfg.example"})
        owner = _make_reader("owner@acme-mfg.example", view_as=False, object_id="emp-owner")
        view_as_staff = _make_reader("owner@acme-mfg.example", view_as=True, object_id="emp-wh")
        staff = _make_reader("sam@acme-mfg.example", view_as=False, object_id="emp-wh")

        with mock.patch("operator_api.feedback.is_admin", return_value=False), \
             mock.patch("operator_api.home_needs.reader_primary_role", return_value="production"):
            owner_ids = [t.template_id for t in api_wf._templates(backend, owner)]
            view_as_ids = [t.template_id for t in api_wf._templates(backend, view_as_staff)]
            staff_ids = [t.template_id for t in api_wf._templates(backend, staff)]

        self.assertIn("mc-question-prep", owner_ids)
        self.assertNotIn("mc-question-prep", view_as_ids)
        self.assertNotIn("mc-question-prep", staff_ids)
        self.assertEqual(view_as_ids, staff_ids)


class BracketStubDraftGuardTests(unittest.TestCase):
    def test_detects_model_placeholder_stubs_and_ignores_valid_codes(self) -> None:
        stubs_samples = [
            "Hi Sam, please confirm [who pays for what] before Friday.",
            "Here is [pricing for the four items] and [largest bulk size].",
            "Let us know [quote terms] and [your answer: yes or no].",
            "Invoice update: [Paid status, payment date and method].",
            "We can ship on [date] at [day/time] — details [TBD].",
            "Please share [Insert tracking number] when ready.",
        ]
        for body in stubs_samples:
            found = aph.find_draft_placeholders(body)
            self.assertTrue(found, f"expected stub in {body!r}")

        clean_samples = [
            "Hi Sam, please send the COA for [R-1623] and [PO5482] today.",
            "Following up on [OR1000152132] / [LOT-2026-01] and [P-0444].",
            "[External] Confirming receipt of [PO 5482] for Northfield Chem.",
            "See attached [cid:image001.png] and [Request received] confirmation.",
        ]
        for body in clean_samples:
            self.assertEqual(aph.find_draft_placeholders(body), [], f"false positive in {body!r}")

    def test_assist_matters_item_of_downgrades_stub_draft_to_your_call(self) -> None:
        now = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)
        row = {
            "matter_id": "m-stub-1",
            "owner_person": "emp-1",
            "kind": "conversation",
            "title": "Quote terms request",
            "detail": "Confirm quote terms for bulk order",
            "next_act": "reply",
            "state": "open",
            "plan_status": "drafted",
            "plan_reason": "",
            "plan_at": now,
            "requested_at": None,
            "basis_at": now,
            "due_at": None,
            "touched_at": None,
            "verified_at": now,
            "source": "emails",
            "subject": "Re: Bulk quote",
            "quote": "Can you share bulk pricing and terms?",
            "sender": "buyer@northfield.example",
            "counterpart": "buyer@northfield.example",
            "sources": {},
            "audiences": [],
            "markings": [],
            "legacy_item_id": None,
            "handles": [],
            "plan": {
                "prepared": {
                    "draft": {
                        "to": ["buyer@northfield.example"],
                        "body": "Hi, our pricing is [pricing for the four items] with [quote terms].",
                    }
                }
            },
        }
        item = am.item_of(row, now=now)
        self.assertEqual(item["kind"], "your_call")
        self.assertEqual(item["body"], "")
        self.assertIn("pricing for the four items", item["ask"])
        self.assertIn("quote terms", item["ask"])

    def test_prepared_read_downgrades_sqlite_stub_draft_to_your_call(self) -> None:
        reader = _make_reader("alex@acme-mfg.example", object_id="emp-1")
        q_item = {
            "item_id": "ap_stub_1",
            "autopilot": "mail_reply",
            "owner": "emp-1",
            "mine": True,
            "title": "Re: Bulk quote",
            "created_at": "2026-12-03T10:00:00Z",
            "due_at": "2026-12-04T10:00:00Z",
            "audiences": [],
            "markings": [],
            "citations": [],
            "body": {
                "happened": {
                    "channel": "mail",
                    "sender": "buyer@northfield.example",
                    "subject": "Re: Bulk quote",
                    "snippet": "Can you share bulk size and terms?",
                },
                "prepared": {
                    "draft": {
                        "to": ["buyer@northfield.example"],
                        "subject": "Re: Bulk quote",
                        "body": "Hi, we offer [largest bulk size] under [quote terms].",
                    }
                },
            },
        }

        class _FakeBackend(AutopilotAreaMixin):
            def _apa_state(self):
                return None

            def _ap_queue_path(self):
                return None

            def _ap_env(self):
                return {}

            def _apa_me(self, _r):
                return {"emp-1"}

            def _apa_is_owner(self, _r):
                return False

            def _apa_pools(self, _r):
                return ()

            def _ap_visible(self, _r, **_kw):
                return [q_item]

            def _apa_used(self, _r, _item, _cache):
                return None

            def _apa_with_switch(self, _state, _mine, _by_id, out):
                return out

        res = _FakeBackend()._prepared_read(reader)
        self.assertEqual(len(res.items), 1)
        card = res.items[0]
        self.assertEqual(card.kind, "your_call")
        self.assertEqual(card.body, "")
        self.assertIn("largest bulk size", card.ask)
        self.assertIn("quote terms", card.ask)


if __name__ == "__main__":
    unittest.main()
