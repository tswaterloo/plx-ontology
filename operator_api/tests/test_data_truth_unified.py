"""Unit tests for unified data truth across operator_api surfaces:
  - Link honesty (``source_links.describe_source_link`` / ``is_link_honest`` +
    ``backend_screens.ScreensMixin.source`` Teams membership re-check & copy labels)
  - Home Needs-you cross-system PO dedupe guard, non-actionable promise/stale po_chase
    filtering, and alert recommendation gate
  - Assist ``autopilot_area`` alert recommendation gate
  - Built-in Insights governed ``{where:revenue}`` and live/non-quote order guard

Evidence: isolated-fixture.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from operating import measures as measures_mod
from operator_api import home_needs as hn
from operator_api import models as m
from operator_api import source_links
from operator_api.backend_screens import ScreensMixin

ROOT = Path(__file__).resolve().parents[2]


class LinkHonestyTests(unittest.TestCase):
    def test_describe_source_link_distinguishes_verified_original_from_copy(self) -> None:
        orig = source_links.describe_source_link(
            "api://public.generated_purchase_order/%7B%22id%22%3A5708%7D@v1",
            "Portal",
            external_url="https://portal.example/mrp/purchase-orders/5708",
            external_label="Open in Portal",
        )
        self.assertFalse(orig["opens_copy"])
        self.assertIsNone(orig["copy_label"])
        self.assertTrue(source_links.is_link_honest(orig))

        sage_copy = source_links.describe_source_link(
            "api://sage.oe_invoice_header/%7B%22invuniq%22%3A%221%22%7D@v1",
            "Sage",
            external_url=None,
            external_label=None,
        )
        self.assertTrue(sage_copy["opens_copy"])
        self.assertEqual(sage_copy["copy_label"], source_links.COPY_LABEL)
        self.assertIn("Sage 300", sage_copy["no_link"] or "")
        self.assertTrue(source_links.is_link_honest(sage_copy))

        # Non-https URL is rejected as an external original and downgraded to an honest copy
        bogus = source_links.describe_source_link(
            "graph-mail://box-a/msg-1",
            "Email",
            external_url="javascript:alert(1)",
            external_label="Open",
        )
        self.assertTrue(bogus["opens_copy"])
        self.assertIsNone(bogus["external_url"])
        self.assertEqual(bogus["copy_label"], "Opens copy")
        self.assertTrue(source_links.is_link_honest(bogus))

        # Unlabeled missing external URL fails honesty check
        self.assertFalse(source_links.is_link_honest({"external_url": None, "opens_copy": False, "copy_label": None}))

    def test_backend_screens_source_rechecks_teams_membership_and_labels_copies(self) -> None:
        class FakeScreens(ScreensMixin):
            state_dir = None

            def _row_record(self, handle: str):
                return None

            def _source_view(self, reader, handle, text_offset):
                return m.SourceView(
                    handle=handle,
                    system="Teams",
                    label="Teams: Ops thread",
                    kind="text",
                    title="Ops thread",
                    external_url="https://teams.microsoft.com/l/message/chat-secret/123",
                    external_label="Open in Teams",
                )

            def _labelled(self, reader, sv, route):
                return sv

        screens = FakeScreens()
        reader = SimpleNamespace(
            key="outsider",
            email="outsider@example.com",
            session=SimpleNamespace(subject_oid="p-outsider", identities=("outsider@example.com",)),
        )
        sv = screens.source(reader, "teams-chat://chat-secret/msg-1", 0)
        # Non-member reader must NOT get the dead Teams deep link; must be clearly marked as copy
        self.assertIsNone(sv.external_url)
        self.assertTrue(sv.opens_copy)
        self.assertEqual(sv.copy_label, "Opens copy")
        self.assertTrue(sv.copy_note)


class HomeNeedsTruthTests(unittest.TestCase):
    def _item(self, **kw) -> m.HomeNeedItem:
        base = dict(
            id="id-1",
            kind="alert",
            source="alerts",
            source_label="Alert",
            title="PO100999",
            person="Alpha Containers",
            line="PO100999 is 5 days late",
            href="/order?kind=purchase_order&h=a",
            object_id="bc://production/co/purchaseOrders/uuid-1@v1",
            facts=["5 days past ETA"],
            action="decide",
            action_label="Chase supplier",
            rank=1,
        )
        base.update(kw)
        return m.HomeNeedItem(**base)

    def test_distinct_cross_system_object_ids_never_collapse_on_bare_po_number(self) -> None:
        bc_item = self._item(
            id="a1",
            kind="alert",
            title="PO100999 — Alpha Containers",
            person="Alpha Containers",
            object_id="bc://production/co/purchaseOrders/uuid-bc@v1",
            href="/order?kind=purchase_order&h=bc",
        )
        portal_item = self._item(
            id="m1",
            kind="task",
            source="pos",
            source_label="Purchase order",
            title="Chase Beta Packaging on PO100999",
            person="Beta Packaging",
            object_id="api://public.app_purchase_order/%7B%22id%22%3A%22cmw-999%22%7D@v1",
            href="/order?kind=purchase_order&h=portal",
        )
        self.assertFalse(hn._are_duplicate_needs(bc_item, portal_item))

    def test_filtered_reply_matter_hides_empty_promises_and_stale_po_chases_but_keeps_dated_promises(self) -> None:
        # Non-actionable promise with next_act=nothing and no due_at/draft/ask -> HIDDEN
        self.assertTrue(
            hn._filtered_reply_matter({
                "kind_of_matter": "promise",
                "subject": "You said: Printing now",
                "summary": "Printing now",
                "next_act": "nothing",
                "due_at": None,
                "sources_detail": {},
            })
        )
        # Dated self-promise (offline task with due_at) -> KEPT (protects Needs-you recall)
        self.assertFalse(
            hn._filtered_reply_matter({
                "kind_of_matter": "promise",
                "subject": "You said: Set up courier waybill tomorrow",
                "summary": "Set up courier waybill tomorrow",
                "next_act": "nothing",
                "due_at": dt.datetime(2026, 12, 4, 15, 0, tzinfo=dt.timezone.utc),
                "sources_detail": {},
            })
        )
        # Stale/progressed po_chase (unknown in ERP / already shipped / billed in AP) -> HIDDEN
        for reason in (
            "PO 100481 is unknown in Sage",
            "shipped (2026-11-28) — tracking 1Z99",
            "1 supplier invoice(s) in AP",
        ):
            with self.subTest(reason=reason):
                self.assertTrue(
                    hn._filtered_reply_matter({
                        "kind_of_matter": "record",
                        "subject": "Chase Vendor on PO 100481",
                        "summary": "Their date passed",
                        "next_act": "new_message",
                        "sources_detail": {
                            "check": {"finding": "po_chase", "po_number": "PO100481"},
                            "reasons": [reason],
                        },
                    })
                )
        # Live open po_chase with no shipment/AP invoice -> KEPT
        self.assertFalse(
            hn._filtered_reply_matter({
                "kind_of_matter": "record",
                "subject": "Chase Open Vendor on PO 100999",
                "summary": "Supplier date passed with no reply",
                "next_act": "new_message",
                "sources_detail": {
                    "check": {"finding": "po_chase", "po_number": "PO100999"},
                    "reasons": ["supplier date 2026-11-15 passed", "no reply since"],
                },
            })
        )


class InsightsGovernedTruthTests(unittest.TestCase):
    def test_builtin_insights_use_governed_revenue_and_live_non_quote_orders(self) -> None:
        raw = json.loads((ROOT / "operator_api" / "insights_builtin.json").read_text(encoding="utf-8"))
        by_id = {t["id"]: t for t in raw["insights"]}
        for tid in ("revenue_this_month_outlook", "customers_lost", "customers_below_cost", "customers_price_dropped"):
            sql = by_id[tid]["sql"]
            self.assertIn("{where:revenue}", sql, tid)
            filled = measures_mod.fill(sql)
            # the revenue measure's own pilot exclusion: the record class, never the raw flag
            self.assertIn(f"{measures_mod.bc_pilot_sql('sales_invoice_lines')} IS NOT TRUE", filled, tid)
            self.assertNotIn("(pilot) IS NOT TRUE", filled, tid)
        svo = by_id["stock_vs_open_orders"]["sql"]
        self.assertIn("open_state", svo)
        self.assertIn("quote", svo)


if __name__ == "__main__":
    unittest.main()
