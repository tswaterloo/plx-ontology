"""Tests for Ask exact-original Chain of Custody, direct external source links,
mail attachment surfacing in ``plx.open``, and ``open_refs`` nested ref minting."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from operating import open_refs
from operating.ontology_tools_sql import SqlTool
from operator_api import ask_evidence, simple_ask, source_links


def _make_capture_stores(root: Path) -> None:
    (root / "mail-capture").mkdir(parents=True)
    with sqlite3.connect(root / "mail-capture" / "capture.db") as c:
        c.execute(
            "CREATE TABLE messages (version_id INTEGER PRIMARY KEY, l1_handle TEXT, "
            "mailbox_id TEXT, message_id TEXT, record TEXT, superseded_at TEXT)"
        )
        c.execute(
            "INSERT INTO messages VALUES (1, ?, ?, ?, ?, NULL)",
            (
                "graph-mail://mbx-1/MSG001@v1",
                "mbx-1",
                "MSG001",
                json.dumps({"original_url": "https://outlook.office365.com/owa/?ItemID=MSG001"}),
            ),
        )
    (root / "sharepoint-capture").mkdir(parents=True)
    with sqlite3.connect(root / "sharepoint-capture" / "capture.db") as c:
        c.execute(
            "CREATE TABLE items (version_id INTEGER PRIMARY KEY, l1_handle TEXT, "
            "drive_id TEXT, item_id TEXT, record TEXT, superseded_at TEXT)"
        )
        c.execute(
            "INSERT INTO items VALUES (1, ?, ?, ?, ?, NULL)",
            (
                "sharepoint://drv-1/ITEM1@etag1",
                "drv-1",
                "ITEM1",
                json.dumps({"original_url": "https://contoso.sharepoint.com/sites/Ops/Shared/BOL.pdf"}),
            ),
        )
        c.execute(
            "INSERT INTO items VALUES (2, ?, ?, ?, ?, NULL)",
            (
                "sharepoint://drv-2/ITEM2@etag2",
                "drv-2",
                "ITEM2",
                json.dumps({"original_url": "https://contoso-my.sharepoint.com/personal/u/Sheet.xlsx"}),
            ),
        )
    (root / "teams-capture").mkdir(parents=True)
    with sqlite3.connect(root / "teams-capture" / "capture.db") as c:
        c.execute(
            "CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, "
            "payload TEXT, superseded_at TEXT)"
        )
        c.execute(
            "INSERT INTO versions VALUES (1, 'teams_chat', ?, ?, NULL)",
            (
                "19%3Achat1%40thread.v2/1700001",
                json.dumps({"row": {"original_url": "https://teams.microsoft.com/l/message/19%3Achat1/1700001"}}),
            ),
        )
    (root / "meetings-capture").mkdir(parents=True)
    with sqlite3.connect(root / "meetings-capture" / "capture.db") as c:
        c.execute(
            "CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, "
            "payload TEXT, superseded_at TEXT)"
        )
        c.execute(
            "INSERT INTO versions VALUES (1, 'calendar_event', ?, ?, NULL)",
            (
                "mbx-1/EV001",
                json.dumps({"row": {"web_link": "https://outlook.office365.com/owa/?itemid=EV001"}}),
            ),
        )


class SourceLinksTest(unittest.TestCase):
    def test_resolves_mail_sharepoint_onedrive_teams_calendar_and_bc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _make_capture_stores(state)
            mail_h = "graph-mail://mbx-1/MSG001@v1"
            att_h = "graph-mail://mbx-1/MSG001@v1#attachment=att1&sha256=" + "a" * 64
            sp_h = "sharepoint://drv-1/ITEM1@etag1"
            od_h = "sharepoint://drv-2/ITEM2@etag2"
            tm_h = "teams-chat://19:chat1@thread.v2/1700001@1700001"
            cal_h = "calendar-event://mbx-1/EV001@ck1"
            bc_h = "bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/purchaseOrders/uuid-1"
            bad_h = "http://insecure.example/x"

            got = source_links.resolve_external_links_batch(
                [
                    {"handle": mail_h},
                    {"handle": att_h},
                    {"handle": sp_h},
                    {"handle": od_h},
                    {"handle": tm_h},
                    {"handle": cal_h},
                    {"handle": bc_h, "number": "PO100432"},
                    {"handle": bad_h},
                ],
                state_dir=state,
                environ={"PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production?company=Default"},
            )
            self.assertEqual(got[mail_h], ("https://outlook.office365.com/owa/?ItemID=MSG001", "Open in Outlook"))
            self.assertEqual(got[att_h], ("https://outlook.office365.com/owa/?ItemID=MSG001", "Open in Outlook"))
            self.assertEqual(got[sp_h], ("https://contoso.sharepoint.com/sites/Ops/Shared/BOL.pdf", "Open in SharePoint"))
            self.assertEqual(got[od_h], ("https://contoso-my.sharepoint.com/personal/u/Sheet.xlsx", "Open in OneDrive"))
            self.assertEqual(got[tm_h], ("https://teams.microsoft.com/l/message/19%3Achat1/1700001", "Open in Teams"))
            self.assertEqual(got[cal_h], ("https://outlook.office365.com/owa/?itemid=EV001", "Open in Outlook Calendar"))
            self.assertIn("page=50", got[bc_h][0])
            self.assertIn("PO100432", got[bc_h][0])
            self.assertEqual(got[bc_h][1], "Open in Business Central")
            self.assertNotIn(bad_h, got)


class AskEvidenceTest(unittest.TestCase):
    def test_extracts_opened_pdfs_emails_search_hits_and_sql_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _make_capture_stores(state)
            mail_h = "graph-mail://mbx-1/MSG001@v1"
            att_h = f"{mail_h}#attachment=att1&sha256={'a' * 64}"
            sp_h = "sharepoint://drv-1/ITEM1@etag1"
            bc_h = "bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/purchaseOrders/uuid-1"
            events = [
                {
                    "name": "plx.search",
                    "result": json.dumps({
                        "documents": [
                            {
                                "citation": mail_h,
                                "title": "RE: Duties Invoice IN1000178656",
                                "sender": "alice@example.com",
                                "date": "2026-05-05T18:38:00Z",
                                "snippet": "See attached broker invoices.",
                            },
                            {
                                "citation": sp_h,
                                "title": "BOL.pdf",
                                "date": "2025-11-18T12:00:00Z",
                                "snippet": "Bill of lading 18 Nov 2025.",
                            },
                        ]
                    }),
                },
                {
                    "name": "plx.open",
                    "result": json.dumps({
                        "opened": [
                            {
                                "citation": mail_h,
                                "title": {"untrusted_text": "RE: Duties Invoice IN1000178656"},
                                "sender": {"untrusted_text": "alice@example.com"},
                                "date": "2026-05-05T18:38:00Z",
                                "text": {"untrusted_text": "Attached are the 7 invoice PDFs."},
                            },
                            {
                                "citation": att_h,
                                "title": "DHL_INVY0919838.pdf",
                                "text": "Invoice total $420.00 CAD",
                            },
                        ]
                    }),
                },
                {
                    "name": "plx.sql",
                    "result": json.dumps({
                        "views": ["purchase_orders"],
                        "columns": ["po_number", "supplier", "order_date", "handle"],
                        "rows": [
                            {"cite": "sql://abc#row=0", "cells": ["PO100432", "Vendor A", "2025-07-15", bc_h]},
                        ],
                    }),
                },
            ]

            items = ask_evidence.evidence_items(
                events,
                state_dir=state,
                environ={"PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production?company=Default"},
            )
            by_h = {it["handle"]: it for it in items}
            # Opened email + attachment appear first, deduplicated against plx.search
            self.assertEqual(len(items), 4)
            self.assertTrue(items[0]["opened"])
            self.assertTrue(items[1]["opened"])
            self.assertEqual(by_h[mail_h]["external_label"], "Open in Outlook")
            self.assertEqual(by_h[att_h]["kind"], "Email attachment")
            self.assertEqual(by_h[att_h]["external_label"], "Open in Outlook")
            self.assertEqual(by_h[sp_h]["external_label"], "Open in SharePoint")
            self.assertEqual(by_h[bc_h]["external_label"], "Open in Business Central")
            self.assertIn("PO100432", by_h[bc_h]["title"])

            # Verify answer_payload attaches evidence cleanly
            run = simple_ask.SimpleRun(
                text="Found 4 shipments.",
                agent_text="Found 4 shipments.",
                unverified=[],
                events=events,
                seconds=1.2,
                stopped=False,
                failure=None,
                usage={},
                as_of="2026-12-01T21:00:00Z",
            )
            payload = simple_ask.answer_payload(
                run, "Shipments?", "conv-1", 1200, "ans-1", state_dir=state
            )
            self.assertEqual(len(payload.evidence), 4)
            self.assertEqual(payload.evidence[0].external_label, "Open in Outlook")


class OpenRefsAndMailAttachmentsTest(unittest.TestCase):
    def test_open_refs_tags_nested_mail_attachments_and_shared_files(self) -> None:
        refs = open_refs.Refs()
        att_handle = "graph-mail://63d8d890-05f2-4a46-a29b-9c7990d7b0d7/MSG123@v1#attachment=A1&sha256=" + "b" * 64
        sp_handle = "sharepoint://b%21DriveIdLongValueHere1234567890/ITEM987654321@etag1"
        result = {
            "citation": "graph-mail://63d8d890-05f2-4a46-a29b-9c7990d7b0d7/MSG123@v1",
            "attachments": [{"citation": att_handle, "name": "Invoice.pdf"}],
            "shared_files": [{"citation": sp_handle, "name": "BOL.pdf"}],
        }
        tagged = refs.opened(result)
        att_ref = tagged["attachments"][0]["ref"]
        sp_ref = tagged["shared_files"][0]["ref"]
        self.assertTrue(open_refs.is_ref(att_ref))
        self.assertTrue(open_refs.is_ref(sp_ref))
        self.assertEqual(refs.resolve(att_ref), att_handle)
        self.assertEqual(refs.resolve(sp_ref), sp_handle)

    def test_mail_attachments_queries_guarded_view_only(self) -> None:
        class _FakeCursor:
            def __init__(self, rows: list[tuple]) -> None:
                self._rows = rows

            def fetchone(self) -> tuple:
                return self._rows[0]

            def fetchall(self) -> list[tuple]:
                return self._rows

        class _FakePg:
            def __init__(self) -> None:
                self.queries: list[str] = []

            def execute(self, sql: str, params=None):  # noqa: ANN001, ANN201
                self.queries.append(sql)
                if "to_regclass" in sql:
                    return _FakeCursor([("biz_person.attachments",)])
                return _FakeCursor([
                    ("graph-mail://mbx/msg1@v1#attachment=1&sha256=" + "c" * 64, "DHL_INV.pdf", "pdf", "application/pdf", 84035),
                ])

        pg = _FakePg()
        view = SqlTool.__new__(SqlTool)
        atts, trunc = view._mail_attachments(pg, "biz_person", "graph-mail://mbx/msg1@v1")
        self.assertFalse(trunc)
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0]["extension"], "pdf")
        self.assertEqual(atts[0]["size"], 84035)
        self.assertIn("biz_person.attachments", pg.queries[1])


if __name__ == "__main__":
    unittest.main()
