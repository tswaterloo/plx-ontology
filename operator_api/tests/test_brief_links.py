"""Tests for direct external source link enrichment on meeting briefs and weekly reviews
(``operator_api.briefs.enrich_brief_links`` via ``source_links`` + ``portal_ids``)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from operator_api import briefs
from operator_api import models as m
from operator_api.source_links import LinkReader


class BriefLinksEnrichmentTest(unittest.TestCase):
    def test_enrich_brief_links_resolves_outlook_bc_and_portal_sources_reader_scoped(self) -> None:
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "mail-capture").mkdir(parents=True)
            mail_h = "graph-mail://mbx-1/MSG-BRIEF-1@v1"
            foreign_mail_h = "graph-mail://mbx-other/MSG-BRIEF-2@v1"
            with sqlite3.connect(state / "mail-capture" / "capture.db") as c:
                c.execute(
                    "CREATE TABLE messages (version_id INTEGER PRIMARY KEY, l1_handle TEXT, "
                    "mailbox_id TEXT, message_id TEXT, record TEXT, superseded_at TEXT)"
                )
                c.execute(
                    "INSERT INTO messages VALUES (1, ?, 'mbx-1', 'MSG-BRIEF-1', ?, NULL)",
                    (mail_h, json.dumps({"original_url": "https://outlook.office365.com/owa/?ItemID=MSG-BRIEF-1"})),
                )
                c.execute(
                    "INSERT INTO messages VALUES (2, ?, 'mbx-other', 'MSG-BRIEF-2', ?, NULL)",
                    (foreign_mail_h, json.dumps({"original_url": "https://outlook.office365.com/owa/?ItemID=MSG-BRIEF-2"})),
                )
            bc_h = "bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/purchaseOrders/uuid-1"
            portal_h = 'api://public.app_purchase_order/{"id":"cmpo88"}@v1'
            field_url = "/source?handle=bc%3A%2F%2Fpo%2F1&field=total"

            brief = m.Brief(
                kind="meeting",
                title="Vendor sync",
                subject=m.ObjectRef(object_id="Supplier:bc:V1", type="Supplier", label="Croda", open_url="/object/Supplier/1"),
                subject_sources=[m.Source(system="Email", handle=mail_h, label="Mail", open_url=None)],
                as_of="2026-12-03T12:00:00Z",
                basis="Meeting prep",
                sections=[
                    m.BriefSection(
                        key="open",
                        title="Open items",
                        state="shown",
                        rows=[
                            m.BriefRow(
                                label="PO 100432",
                                object=m.ObjectRef(
                                    object_id="PurchaseOrder:bc:100432",
                                    type="PurchaseOrder",
                                    label="PO 100432",
                                    open_url="/object/PurchaseOrder/1",
                                ),
                                sources=[
                                    m.Source(system="BC", handle=bc_h, label="BC PO 100432", open_url=None),
                                    m.Source(system="Portal", handle=portal_h, label="Portal PO 88", open_url=None),
                                    m.Source(system="Email", handle=foreign_mail_h, label="Other mail", open_url=None),
                                    m.Source(system="BC", handle=bc_h, label="Field link", open_url=field_url),
                                ],
                            ),
                        ],
                        figures=[
                            m.BriefFigure(
                                label="Open POs",
                                value="1",
                                unit="records",
                                sources=[m.Source(system="Portal", handle=portal_h, label="Portal PO 88", open_url=None)],
                            ),
                        ],
                    ),
                ],
            )
            backend = SimpleNamespace(state_dir=state)
            reader = SimpleNamespace(key="alice")

            with mock.patch("operator_api.ask_evidence.link_reader_for",
                            return_value=LinkReader(mailboxes=frozenset({"mbx-1"}))), \
                 mock.patch("operator_api.portal_ids.finder",
                            return_value=lambda hs: {portal_h: {"fm_generated_po_id": "FM-88"}}), \
                 mock.patch.dict(os.environ, {
                     "PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production?company=Default",
                     "PLX_PORTAL_WEB_URL": "https://portal.petrasoap.com",
                 }):
                enriched = briefs.enrich_brief_links(brief, backend, reader)

            # Own mailbox email -> Outlook deep link
            self.assertEqual(
                enriched.subject_sources[0].open_url,
                "https://outlook.office365.com/owa/?ItemID=MSG-BRIEF-1",
            )
            row_srcs = enriched.sections[0].rows[0].sources
            # BC PO -> Business Central deep link
            self.assertIn("businesscentral.dynamics.com", row_srcs[0].open_url or "")
            self.assertIn("100432", row_srcs[0].open_url or "")
            # Portal PO -> Portal deep link via portal_ids
            self.assertIn("portal.petrasoap.com", row_srcs[1].open_url or "")
            # Foreign mailbox email -> stays None (never a dead link to another mailbox)
            self.assertIsNone(row_srcs[2].open_url)
            # Explicit &field= link -> preserved verbatim
            self.assertEqual(row_srcs[3].open_url, field_url)
            # Figure source -> enriched too
            self.assertIn("portal.petrasoap.com", enriched.sections[0].figures[0].sources[0].open_url or "")


if __name__ == "__main__":
    unittest.main()
