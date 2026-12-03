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
            said = "Found 4 shipments, among them PO100432."
            run = simple_ask.SimpleRun(
                text=said,
                agent_text=said,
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
            # what the answer stands on: the two documents it opened and the PO it names;
            # the SharePoint search hit it never opened nor named is not in the chain
            self.assertEqual(sorted(e.handle for e in payload.evidence),
                             sorted([mail_h, att_h, bc_h]))
            self.assertEqual(payload.evidence[0].external_label, "Open in Outlook")
            # an answer naming neither the PO nor the file keeps only what it opened:
            # the chain of custody is what the answer stands on (12-02)
            bare = simple_ask.SimpleRun(
                text="Found 4 shipments.", agent_text="Found 4 shipments.", unverified=[],
                events=events, seconds=1.2, stopped=False, failure=None, usage={},
                as_of="2026-12-01T21:00:00Z")
            got = simple_ask.answer_payload(bare, "Shipments?", "conv-1", 1200, "ans-2",
                                            state_dir=state)
            self.assertEqual(sorted(e.handle for e in got.evidence), sorted([mail_h, att_h]))


class TeamsLinksOpenForTheReaderTest(unittest.TestCase):
    """Owner 12-02: a Teams source in a Chain of Custody did not open. Teams opens a chat or
    channel message only for the conversation's members, and the full reader sees every
    captured chat: a link to a chat the reader is not in is dead. With a reader a Teams
    message links only when the reader is among the members the capture read for its
    conversation; otherwise it opens as our captured copy and ``no_link`` says why. The links
    are Graph's own ``webUrl`` (chat: ``/l/message/<chatId>/<messageId>?context=chat``;
    channel: ``groupId``, ``tenantId``, ``parentMessageId``)."""
    ME, OTHER, THIRD = ("aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002",
                        "cccccccc-0000-4000-8000-000000000003")
    CHAT = "19%3Aaaaaaaaa-0000-4000-8000-000000000001_bbbbbbbb-0000-4000-8000-000000000002%40unq.gbl.spaces"
    THEIRS = "19%3Abbbbbbbb-0000-4000-8000-000000000002_cccccccc-0000-4000-8000-000000000003%40unq.gbl.spaces"
    UNREAD = "19%3Ameeting_Zm9vYmFy%40thread.v2"
    TEAM, CHANNEL = "dddddddd-0000-4000-8000-000000000004", "19%3Aops0000000000000000%40thread.tacv2"

    def _store(self, root: Path) -> None:
        def chat_url(chat: str, mid: str) -> str:
            return (f"https://teams.microsoft.com/l/message/{chat}/{mid}"
                    "?context=%7b%22contextType%22%3a%22chat%22%7d&tenantId=t")
        rows = [
            ("teams_chat", f"{self.CHAT}/conversation", {"participants": [{"id": self.ME}, {"id": self.OTHER}]}),
            ("teams_chat", f"{self.CHAT}/1795709866565", {"original_url": chat_url(self.CHAT, "1795709866565")}),
            ("teams_chat", f"{self.THEIRS}/conversation", {"participants": [{"id": self.OTHER}, {"id": self.THIRD}]}),
            ("teams_chat", f"{self.THEIRS}/1796075281282", {"original_url": chat_url(self.THEIRS, "1796075281282")}),
            # a conversation whose membership the capture did not read
            ("teams_chat", f"{self.UNREAD}/1796000000000", {"original_url": chat_url(self.UNREAD, "1796000000000")}),
            ("teams_channel", f"{self.TEAM}/{self.CHANNEL}/conversation",
             {"participants": [{"id": self.ME.upper()}], "participants_basis": "team_members"}),
            ("teams_channel", f"{self.TEAM}/{self.CHANNEL}/1796222284814", {"original_url": (
                f"https://teams.microsoft.com/l/message/{self.CHANNEL}/1796222284814?groupId={self.TEAM}"
                "&tenantId=t&createdTime=1796222284814&parentMessageId=1796222284814")}),
        ]
        (root / "teams-capture").mkdir(parents=True)
        with sqlite3.connect(root / "teams-capture" / "capture.db") as c:
            c.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, "
                      "payload TEXT, superseded_at TEXT)")
            for i, (kind, path, row) in enumerate(rows, 1):
                c.execute("INSERT INTO versions VALUES (?, ?, ?, ?, NULL)",
                          (i, kind, path, json.dumps({"row": row})))

    def test_a_teams_link_only_for_a_member_else_the_copy_says_why(self) -> None:
        mine = f"teams-chat://{self.CHAT}/1795709866565@c7f46f0e7f4f3f3b-642024"
        theirs = f"teams-chat://{self.THEIRS}/1796075281282@c7f46f0e7f4f3f3b-643190"
        unread = f"teams-chat://{self.UNREAD}/1796000000000@v1"
        channel = f"teams-channel://{self.TEAM}/{self.CHANNEL}/1796222284814@v1"
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self._store(state)
            # a stored link carried in the row's fields is the same dead link: never taken unchecked
            items = [{"handle": mine}, {"handle": theirs, "fields": {"original_url": "https://teams.microsoft.com/l/x"}},
                     {"handle": unread}, {"handle": channel}]
            reader = source_links.LinkReader(mailboxes=frozenset({self.ME}))
            got = source_links.resolve_external_links_batch(items, state_dir=state, reader=reader)
            self.assertEqual(sorted(got), sorted([mine, channel]))
            self.assertTrue(got[mine][0].startswith(f"https://teams.microsoft.com/l/message/{self.CHAT}/1795709866565?"))
            self.assertIn("%22chat%22", got[mine][0])
            self.assertEqual(got[mine][1], "Open in Teams")
            self.assertIn("parentMessageId=1796222284814", got[channel][0])
            self.assertIn(f"groupId={self.TEAM}", got[channel][0])
            not_in = source_links.no_link_reason(theirs, "Teams", reader=reader)
            self.assertIn("You are not in this Teams chat", not_in)
            self.assertIn("captured copy", not_in)
            self.assertIn("are not known", source_links.no_link_reason(unread, "Teams", reader=reader))

            # a reader whose account is unknown gets no link that may be dead; one in the other chat does
            nobody = source_links.LinkReader(mailboxes=frozenset())
            self.assertEqual(source_links.resolve_external_links_batch(items, state_dir=state, reader=nobody), {})
            self.assertIn("not known here", source_links.no_link_reason(mine, "Teams", reader=nobody))
            other = source_links.LinkReader(mailboxes=frozenset({self.THIRD}))
            self.assertEqual(sorted(source_links.resolve_external_links_batch(items, state_dir=state, reader=other)),
                             [theirs])
            self.assertIn("not a member of this Teams channel's team",
                          source_links.no_link_reason(channel, "Teams", reader=other))

    def test_the_chain_of_custody_names_the_sender_and_says_why_a_chat_has_no_link(self) -> None:
        theirs = f"teams-chat://{self.THEIRS}/1796075281282@c7f46f0e7f4f3f3b-643190"
        party = json.dumps({"display_name": "Morgan Lee", "id": self.OTHER, "kind": "user"})
        events = [{"name": "plx.sql", "result": json.dumps({
            "views": ["teams_messages"], "columns": ["created_at", "sender", "said", "handle"],
            "rows": [{"cite": "sql://abc#row=0",
                      "cells": ["2026-11-30T21:48:01Z", party, "We publish bridge updates to Sandbox2.", theirs]}]})},
                  {"name": "plx.open", "result": json.dumps({"opened": [{
                      "citation": theirs, "text": {"untrusted_text": "We publish bridge updates to Sandbox2."}}]})}]
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self._store(state)
            items = ask_evidence.evidence_items(
                events, state_dir=state, answer_text="Alex said they publish bridge updates to Sandbox2.",
                reader=source_links.LinkReader(mailboxes=frozenset({self.ME})))
        (item,) = [it for it in items if it["handle"] == theirs]
        self.assertEqual(item["who"], "Morgan Lee")
        self.assertNotIn("display_name", json.dumps(item))
        self.assertIsNone(item["external_url"])
        self.assertIn("You are not in this Teams chat", item["no_link"])
        self.assertTrue(item["open_url"].startswith("/source?handle="))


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


class ProjectsEvidenceTest(unittest.TestCase):
    def test_plx_projects_list_and_detail_emit_clickable_citations(self) -> None:
        events = [
            {
                "type": "tool_call",
                "name": "plx.projects",
                "is_error": False,
                "arguments": {"q": "BC"},
                "result": {
                    "ok": True,
                    "items": [
                        {
                            "id": "mc:PRJ-BC",
                            "title": "BC Go-Live Migration",
                            "source": "mc",
                            "stage": "active",
                            "owner": "Vince",
                            "last_activity": "2026-12-01T14:00:00Z",
                            "notes": "Cutover checklist ready.",
                            "open_url": "https://mc.petrasoap.com/projects/PRJ-BC",
                            "open_label": "Open in Mission Control",
                            "handle": "https://mc.petrasoap.com/projects/PRJ-BC",
                        },
                        {
                            "id": "user:local-1",
                            "title": "Personal Scratch Item",
                            "source": "user",
                            "stage": "active",
                            "open_url": None,
                            "handle": "",
                        },
                    ],
                },
            },
            {
                "type": "tool_call",
                "name": "plx.projects",
                "is_error": False,
                "arguments": {"project_id": "planner:PLAN-QA"},
                "result": {
                    "ok": True,
                    "project": {
                        "id": "planner:PLAN-QA",
                        "title": "Quality Audit 2026",
                        "source": "planner",
                        "owner": "Glenn",
                        "open_url": "https://planner.cloud.microsoft/webui/plan/PLAN-QA",
                        "open_label": "Open in Planner",
                        "handle": "https://planner.cloud.microsoft/webui/plan/PLAN-QA",
                    },
                    "open_tasks": [
                        {
                            "id": "task-1",
                            "title": "Sign COA batch checklist",
                            "state": "open",
                            "open": True,
                            "assignee": "Glenn",
                            "due": "2026-12-05",
                            "open_url": "https://planner.cloud.microsoft/webui/task/T-1",
                        },
                    ],
                    "done_7d": [],
                    "recurring": [],
                },
            },
        ]
        got = ask_evidence.evidence_items(
            events,
            answer_text="BC Go-Live Migration and Quality Audit 2026 are active; Sign COA batch checklist is due Dec 5.",
        )
        by_h = {it["handle"]: it for it in got}
        self.assertIn("https://mc.petrasoap.com/projects/PRJ-BC", by_h)
        mc_item = by_h["https://mc.petrasoap.com/projects/PRJ-BC"]
        self.assertEqual(mc_item["system"], "MC")
        self.assertEqual(mc_item["kind"], "Mission Control project")
        self.assertEqual(mc_item["external_url"], "https://mc.petrasoap.com/projects/PRJ-BC")
        self.assertEqual(mc_item["who"], "Vince")

        self.assertIn("https://planner.cloud.microsoft/webui/plan/PLAN-QA", by_h)
        plan_item = by_h["https://planner.cloud.microsoft/webui/plan/PLAN-QA"]
        self.assertEqual(plan_item["system"], "Planner")
        self.assertEqual(plan_item["kind"], "Planner plan")
        self.assertEqual(plan_item["external_url"], "https://planner.cloud.microsoft/webui/plan/PLAN-QA")
        self.assertEqual(plan_item["external_label"], "Open in Planner")

        self.assertIn("https://planner.cloud.microsoft/webui/task/T-1", by_h)
        task_item = by_h["https://planner.cloud.microsoft/webui/task/T-1"]
        self.assertEqual(task_item["system"], "Planner")
        self.assertEqual(task_item["kind"], "Planner task")
        self.assertEqual(task_item["external_url"], "https://planner.cloud.microsoft/webui/task/T-1")
        self.assertEqual(task_item["who"], "Glenn")

    def test_package_tools_emit_clickable_evidence_for_all_four_bundles(self) -> None:
        po_h = "api://public.app_purchase_order/%7B%22id%22%3A%22po-7712%22%7D@v1"
        mail_h = "graph-mail://box-a/" + ("A" * 56) + "@ck1"
        att_h = mail_h + "#attachment=f1"
        cust_h = "api://sage.ar_customer/%7B%22id%22%3A%22CUST1%22%7D@v1"
        fb_h = "api://public.freight_bill/%7B%22id%22%3A%22FB-1%22%7D@v1"
        prod_h = "api://bc.item/%7B%22id%22%3A%22FG-101%22%7D@v1"
        sp_h = "sharepoint://drive-1/" + ("P" * 56) + "@v1"
        events = [
            {
                "type": "tool_call",
                "name": "plx.purchase_order_package",
                "arguments": {"po": "PO7712"},
                "result": {
                    "ok": True,
                    "purchase_orders": [{"po_number": "PO7712", "supplier": {"untrusted_text": "Northwind"}, "handle": po_h}],
                    "emails": [{"subject": {"untrusted_text": "PO7712 update"}, "sender": {"untrusted_text": "ops@nw.example"}, "received_date": "2026-11-20", "handle": mail_h}],
                    "attachments": [{"name": {"untrusted_text": "PO7712-BOL.pdf"}, "handle": att_h, "email_handle": mail_h}],
                },
            },
            {
                "type": "tool_call",
                "name": "plx.party_relationship_brief",
                "arguments": {"overdue_customers": True},
                "result": {
                    "ok": True,
                    "customers": [{"name": {"untrusted_text": "Bluejay Hospitality"}, "handle": cust_h}],
                },
            },
            {
                "type": "tool_call",
                "name": "plx.shipment_cost_package",
                "arguments": {"carrier": "Summit Freight"},
                "result": {
                    "ok": True,
                    "freight_bills": [{"bill_number": "FB-1", "carrier": {"untrusted_text": "Summit Freight"}, "handle": fb_h}],
                },
            },
            {
                "type": "tool_call",
                "name": "plx.pricing_catalog_brief",
                "arguments": {"query": "shampoo"},
                "result": {
                    "ok": True,
                    "products": [{"item_code": "FG-101", "name": {"untrusted_text": "Botanical Shampoo"}, "handle": prod_h}],
                    "price_files": {"sharepoint_files": [{"name": {"untrusted_text": "PriceList.xlsx"}, "handle": sp_h}]},
                },
            },
        ]
        got = ask_evidence.evidence_items(
            events,
            answer_text="PO7712 from Northwind, Bluejay Hospitality, FB-1, FG-101 Botanical Shampoo, PriceList.xlsx.",
        )
        handles = {it["handle"] for it in got}
        for expected in (po_h, mail_h, att_h, cust_h, fb_h, prod_h, sp_h):
            self.assertIn(expected, handles, f"missing evidence handle {expected}")


if __name__ == "__main__":
    unittest.main()
