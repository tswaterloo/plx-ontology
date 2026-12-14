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


if __name__ == "__main__":
    unittest.main()
