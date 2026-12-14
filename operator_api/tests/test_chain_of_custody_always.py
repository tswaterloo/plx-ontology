"""Comprehensive regression tests guaranteeing Chain of Custody ALWAYS appears,
NEVER surfaces unread search noise ahead of opened/cited originals, and ALWAYS
resolves direct external links across every captured scheme."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from operating import open_refs
from operator_api import ask_answer_cache, ask_evidence, simple_ask, source_links


def _make_full_capture_stores(root: Path) -> None:
    (root / "mail-capture").mkdir(parents=True)
    # 0-byte decoy capture.sqlite must be ignored in favor of non-empty capture.db
    (root / "mail-capture" / "capture.sqlite").write_bytes(b"")
    with sqlite3.connect(root / "mail-capture" / "capture.db") as c:
        c.execute(
            "CREATE TABLE messages (version_id INTEGER PRIMARY KEY, l1_handle TEXT, "
            "mailbox_id TEXT, message_id TEXT, record TEXT, superseded_at TEXT)"
        )
        c.execute(
            "CREATE TABLE attachments (message_handle TEXT, attachment_id TEXT, "
            "l1_handle TEXT, mailbox_id TEXT, metadata TEXT)"
        )
        c.execute(
            "INSERT INTO messages VALUES (1, ?, ?, ?, ?, NULL)",
            (
                "graph-mail://00000000-0000-0000-0000-000000000001/MSG_LONG_IDENTIFIER_00000001@v1",
                "00000000-0000-0000-0000-000000000001",
                "MSG_LONG_IDENTIFIER_00000001",
                json.dumps({"original_url": "https://outlook.office365.com/owa/?ItemID=MSG1"}),
            ),
        )
        c.execute(
            "INSERT INTO messages VALUES (2, ?, ?, ?, ?, NULL)",
            (
                "graph-mail://00000000-0000-0000-0000-000000000001/MSG_LONG_IDENTIFIER_00000002@v2",
                "00000000-0000-0000-0000-000000000001",
                "MSG_LONG_IDENTIFIER_00000002",
                json.dumps({"web_link": "https://outlook.office365.com/owa/?ItemID=MSG2"}),
            ),
        )
        c.execute(
            "INSERT INTO attachments VALUES (?, ?, ?, ?, ?)",
            (
                "graph-mail://00000000-0000-0000-0000-000000000001/MSG_LONG_IDENTIFIER_00000002@v2",
                "ATT-99",
                "graph-mail://00000000-0000-0000-0000-000000000001/MSG_ALIAS_ONLY@v1#attachment=ATT-99&sha256=" + "d" * 64,
                "00000000-0000-0000-0000-000000000001",
                json.dumps({"name": "Invoice_99.pdf"}),
            ),
        )

    (root / "sharepoint-capture").mkdir(parents=True)
    (root / "sharepoint-capture" / "capture.sqlite").write_bytes(b"")
    with sqlite3.connect(root / "sharepoint-capture" / "capture.db") as c:
        c.execute(
            "CREATE TABLE items (version_id INTEGER PRIMARY KEY, l1_handle TEXT, "
            "drive_id TEXT, item_id TEXT, record TEXT, superseded_at TEXT)"
        )
        c.execute(
            "INSERT INTO items VALUES (1, ?, ?, ?, ?, NULL)",
            (
                "sharepoint://b%21DriveAlpha0000000000000000000001/ITEM_SP_0000000001@etag1",
                "b!DriveAlpha0000000000000000000001",
                "ITEM_SP_0000000001",
                json.dumps({"webUrl": "https://contoso.sharepoint.com/sites/Ops/Shared/Quote.xlsx"}),
            ),
        )
        c.execute(
            "INSERT INTO items VALUES (2, ?, ?, ?, ?, NULL)",
            (
                "sharepoint://b%21DriveBeta00000000000000000000002/ITEM_OD_0000000002@etag2",
                "b!DriveBeta00000000000000000000002",
                "ITEM_OD_0000000002",
                json.dumps({"original_url": "https://contoso-my.sharepoint.com/personal/u/Spec.pdf"}),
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
                "19%3Achat_alpha_0000000000000000%40thread.v2/1700001001",
                json.dumps({"row": {"original_url": "https://teams.microsoft.com/l/message/19%3Achat_alpha/1700001001"}}),
            ),
        )
        c.execute(
            "INSERT INTO versions VALUES (2, 'teams_channel', ?, ?, NULL)",
            (
                "team-0001/19%3Achan_ops_0000000000000000%40thread.tacv2/1700002002",
                json.dumps({"row": {"original_url": "https://teams.cloud.microsoft/l/channel/19%3Achan_ops/1700002002"}}),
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
                "mbx-001/EV_WEEKLY_0001",
                json.dumps({"row": {"web_link": "https://outlook.office365.com/owa/?itemid=EV_WEEKLY_0001"}}),
            ),
        )


class ChainOfCustodySourceLinksTest(unittest.TestCase):
    def test_resolves_all_schemes_including_attachment_fallback_teams_cloud_portal_and_mc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _make_full_capture_stores(state)

            mail_h = "graph-mail://00000000-0000-0000-0000-000000000001/MSG_LONG_IDENTIFIER_00000001@v1"
            att_direct = f"{mail_h}#attachment=A1&sha256={'a' * 64}"
            att_table = (
                "graph-mail://00000000-0000-0000-0000-000000000001/MSG_ALIAS_ONLY@v1"
                "#attachment=ATT-99&sha256=" + "d" * 64
            )
            sp_h = "sharepoint://b%21DriveAlpha0000000000000000000001/ITEM_SP_0000000001@etag1"
            od_h = "sharepoint://b%21DriveBeta00000000000000000000002/ITEM_OD_0000000002@etag2"
            tc_h = "teams-chat://19:chat_alpha_0000000000000000@thread.v2/1700001001@1700001001"
            tch_h = "teams-channel://team-0001/19:chan_ops_0000000000000000@thread.tacv2/1700002002@1700002002"
            cal_h = "calendar-event://mbx-001/EV_WEEKLY_0001@ck1"
            bc_quote_h = "bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/salesQuotes/uuid-q1"
            portal_h = "portal://purchase-orders/PO100999"
            mc_h = "mc://live/tasks/TASK-5277@v3"
            # MC has no page of its own for an approval: it opens on its task's page, which only
            # the MC capture names (none here): no link, never a guessed /approvals route
            mc_appr = "mc://live/approvals/apg_demo_001@v3"
            short_ref = open_refs.short(mail_h)

            env = {
                "PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production?company=Default",
                "PLX_PORTAL_WEB_URL": "https://portal.contoso.example",
                "PLX_MC_WEB_URL": "https://mc.contoso.example",
            }
            got = source_links.resolve_external_links_batch(
                [
                    {"handle": mail_h},
                    {"handle": att_direct},
                    {"handle": att_table},
                    {"handle": sp_h},
                    {"handle": od_h},
                    {"handle": tc_h},
                    {"handle": tch_h},
                    {"handle": cal_h},
                    {"handle": bc_quote_h, "record_type": "SalesQuote", "fields": {"quote_number": "SQ-4001"}},
                    {"handle": portal_h, "number": "PO100999"},
                    {"handle": mc_h},
                    {"handle": mc_appr},
                    {"handle": short_ref},
                ],
                state_dir=state,
                environ=env,
            )

            self.assertEqual(got[mail_h], ("https://outlook.office365.com/owa/?ItemID=MSG1", "Open in Outlook"))
            self.assertEqual(got[att_direct], ("https://outlook.office365.com/owa/?ItemID=MSG1", "Open in Outlook"))
            self.assertEqual(got[att_table], ("https://outlook.office365.com/owa/?ItemID=MSG2", "Open in Outlook"))
            self.assertEqual(got[sp_h], ("https://contoso.sharepoint.com/sites/Ops/Shared/Quote.xlsx", "Open in SharePoint"))
            self.assertEqual(got[od_h], ("https://contoso-my.sharepoint.com/personal/u/Spec.pdf", "Open in OneDrive"))
            self.assertEqual(got[tc_h][1], "Open in Teams")
            self.assertEqual(got[tch_h], ("https://teams.cloud.microsoft/l/channel/19%3Achan_ops/1700002002", "Open in Teams"))
            self.assertEqual(got[cal_h], ("https://outlook.office365.com/owa/?itemid=EV_WEEKLY_0001", "Open in Outlook Calendar"))
            self.assertIn("page=41", got[bc_quote_h][0])
            self.assertIn("SQ-4001", got[bc_quote_h][0])
            self.assertEqual(got[bc_quote_h][1], "Open in Business Central")
            self.assertEqual(got[portal_h], ("https://portal.contoso.example/purchase-orders/PO100999", "Open in Portal"))
            self.assertEqual(got[mc_h], ("https://mc.contoso.example/tasks/TASK-5277", "Open in Mission Control"))
            self.assertNotIn(mc_appr, got)
            # Unexpanded short ref must never resolve directly
            self.assertNotIn(short_ref, got)
            # teams.cloud.microsoft label works even for bare https:// handle
            self.assertEqual(
                source_links.label_for_external_url("https://teams.cloud.microsoft/l/message/abc"),
                "Open in Teams",
            )


class ChainOfCustodyExtractionAndRankingTest(unittest.TestCase):
    def test_expands_short_refs_in_open_and_read_document_and_drops_unknown_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _make_full_capture_stores(state)

            mail_h = "graph-mail://00000000-0000-0000-0000-000000000001/MSG_LONG_IDENTIFIER_00000001@v1"
            att_h = f"{mail_h}#attachment=A1&sha256={'a' * 64}"
            sp_h = "sharepoint://b%21DriveAlpha0000000000000000000001/ITEM_SP_0000000001@etag1"

            mail_ref = open_refs.short(mail_h)
            att_ref = open_refs.short(att_h)
            sp_ref = open_refs.short(sp_h)
            unknown_ref = "graph-mail://r.aaaaaaaaaa"

            events = [
                {
                    "name": "plx.search",
                    "result": json.dumps({
                        "documents": [
                            {"citation": mail_h, "ref": mail_ref, "title": "RE: Freight Quote", "sender": "ops@contoso.example"},
                            {"citation": sp_h, "ref": sp_ref, "title": "Quote.xlsx"},
                        ]
                    }),
                },
                {
                    # MCP-prefixed tool name + input key + short ref argument + nested attachment ref
                    "name": "mcp__plx__plx_open",
                    "input": {"citation": mail_ref},
                    "result": json.dumps({
                        "title": "RE: Freight Quote",
                        "text": "See attached workbook.",
                        "attachments": [{"citation": att_h, "ref": att_ref, "name": "Freight_Detail.pdf"}],
                    }),
                },
                {
                    # plx.read_document called with short ref only; result echoes ref instead of full handle
                    "name": "mcp__plx__plx_read_document",
                    "arguments": {"citation": att_ref},
                    "result": json.dumps({
                        "citation": att_ref,
                        "name": "Freight_Detail.pdf",
                        "content": {"untrusted_text": "Total freight charge $1,250.00 CAD"},
                    }),
                },
                {
                    # plx.read_document called on SharePoint short ref
                    "name": "plx.read_document",
                    "arguments": {"citation": sp_ref},
                    "result": json.dumps({
                        "citation": sp_ref,
                        "name": "Quote.xlsx",
                        "content": {"untrusted_text": "Row 1 | SKU-100 | $4.50"},
                    }),
                },
                {
                    # Unknown short ref must NEVER leak into Chain of Custody
                    "name": "plx.open",
                    "arguments": {"citation": unknown_ref},
                    "result": json.dumps({"title": "Phantom"}),
                },
            ]

            items = ask_evidence.evidence_items(events, state_dir=state, answer_text="Freight_Detail.pdf shows $1,250.00 CAD.")
            handles = [it["handle"] for it in items]
            self.assertEqual(len(items), 3)
            self.assertIn(mail_h, handles)
            self.assertIn(att_h, handles)
            self.assertIn(sp_h, handles)
            for h in handles:
                self.assertFalse(open_refs.is_ref(h), f"Short ref leaked: {h}")

            by_h = {it["handle"]: it for it in items}
            self.assertTrue(by_h[mail_h]["opened"])
            self.assertTrue(by_h[att_h]["opened"])
            self.assertTrue(by_h[sp_h]["opened"])
            self.assertEqual(by_h[mail_h]["external_label"], "Open in Outlook")
            self.assertEqual(by_h[att_h]["external_label"], "Open in Outlook")
            self.assertEqual(by_h[sp_h]["external_label"], "Open in SharePoint")

    def test_opened_items_rank_first_and_suppress_unread_search_noise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _make_full_capture_stores(state)

            real_mail = "graph-mail://00000000-0000-0000-0000-000000000001/MSG_LONG_IDENTIFIER_00000001@v1"
            cited_sp = "sharepoint://b%21DriveAlpha0000000000000000000001/ITEM_SP_0000000001@etag1"

            noise_docs = [
                {
                    "citation": f"graph-mail://00000000-0000-0000-0000-000000000001/NOISE_MSG_{i:03d}@v1",
                    "title": f"Unrelated thread #{i} from Wrong Vendor Co",
                    "sender": "other@wrongvendor.example",
                    "snippet": "Random search hit never opened.",
                }
                for i in range(20)
            ]
            # Put real mail & cited SharePoint file at the very end of the noisy search list
            noise_docs.append({"citation": real_mail, "title": "Actual PO100432 confirmation", "sender": "buyer@contoso.example"})
            noise_docs.append({"citation": cited_sp, "title": "Quote.xlsx"})

            events = [
                {"name": "plx.search", "result": json.dumps({"documents": noise_docs})},
                {
                    "name": "plx.open",
                    "arguments": {"citation": real_mail},
                    "result": json.dumps({
                        "citation": real_mail,
                        "title": "Actual PO100432 confirmation",
                        "sender": "buyer@contoso.example",
                        "text": "PO100432 confirmed for delivery.",
                    }),
                },
            ]

            items = ask_evidence.evidence_items(
                events,
                state_dir=state,
                answer_text="Per Quote.xlsx and the confirmation email for PO100432, delivery is scheduled.",
            )
            # Only the opened email + explicitly cited Quote.xlsx survive; all 20 unread noise hits dropped!
            self.assertEqual([it["handle"] for it in items], [real_mail, cited_sp])
            self.assertTrue(items[0]["opened"])
            self.assertFalse(items[1]["opened"])

    def test_sql_only_without_handle_column_and_object_id_and_card_always_produce_evidence(self) -> None:
        events_records = [
            {
                "name": "plx.sql",
                "arguments": {"sql": "SELECT customer, customer_code, overdue_net FROM customer_balances ORDER BY overdue_net DESC"},
                "result": json.dumps({
                    "views": ["customer_balances"],
                    "columns": ["customer", "customer_code", "overdue_net", "as_of"],
                    "row_count": 2,
                    "as_of": "2026-12-01",
                    "rows": [
                        {"cells": ["North Co", "NORTH01", "54000.00", "2026-12-01"]},
                        {"cells": ["South Ltd", "SOUTH02", "12000.00", "2026-12-01"]},
                    ],
                }),
            },
            {
                "name": "plx.sql",
                "arguments": {"sql": "SELECT object_id, order_number, customer FROM sales_orders"},
                "result": json.dumps({
                    "views": ["sales_orders"],
                    "columns": ["object_id", "order_number", "customer"],
                    "row_count": 1,
                    "rows": [
                        {"cells": ["SalesOrder:bc.live:so-100210", "SO100210", "North Co"]},
                    ],
                }),
            },
        ]
        items = ask_evidence.evidence_items(
            events_records,
            answer_text="North Co (NORTH01) has $54,000 overdue on SO100210.",
        )
        by_h = {it["handle"]: it for it in items}
        north = ask_evidence.row_handle("customer_balances", "NORTH01", "North Co")
        # what the answer stands on (12-02): the order and the account it names; South Ltd's
        # row was read on the way and is not linked under an answer about North Co
        self.assertEqual(set(by_h), {"SalesOrder:bc.live:so-100210",
                                     north})
        self.assertIn("SalesOrder:bc.live:so-100210", by_h)
        self.assertEqual(by_h["SalesOrder:bc.live:so-100210"]["open_url"], "/object/SalesOrder/SalesOrder%3Abc.live%3Aso-100210")
        self.assertIn(north, by_h)
        # a search page is not the record (12-02 quality watch: 37 such links, none opened): no
        # link until the record's own handle is found; the row as read is shown meanwhile
        self.assertIsNone(by_h[north]["open_url"])
        # the row's number and party are the card's title, its other cells the excerpt in
        # words (c596146529, 12-09: never repeated in both)
        self.assertIn("NORTH01", by_h[north]["title"])
        self.assertIn("Overdue net 54000.00", by_h[north]["excerpt"])
        # Aggregate-only SQL (no handle, no object_id, no record number) still produces Chain of Custody
        events_agg = [
            {
                "name": "plx.sql",
                "arguments": {"sql": "SELECT currency, SUM(overdue_net) AS total FROM customer_balances GROUP BY currency"},
                "result": json.dumps({
                    "result": "sql://agg1234567890abcdef",
                    "views": ["customer_balances"],
                    "columns": ["currency", "total"],
                    "row_count": 2,
                    "as_of": "2026-12-01",
                    "rows": [
                        {"cells": ["CAD", "442021.08"]},
                        {"cells": ["USD", "88100.00"]},
                    ],
                }),
            }
        ]
        agg_items = ask_evidence.evidence_items(events_agg, answer_text="Overdue AR is 442,021.08 CAD and 88,100.00 USD.")
        self.assertEqual(len(agg_items), 1)
        self.assertEqual(agg_items[0]["system"], "Sage")
        self.assertTrue(agg_items[0]["opened"])
        # a calculation of ours says so, never a record's title (12-04)
        self.assertEqual(agg_items[0]["title"], "Computed from customer balances (2 rows)")
        self.assertIsNone(agg_items[0]["open_url"])

    def test_cached_and_repaired_answers_preserve_chain_of_custody(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _make_full_capture_stores(state)
            mail_h = "graph-mail://00000000-0000-0000-0000-000000000001/MSG_LONG_IDENTIFIER_00000001@v1"
            events = [
                {
                    "type": "tool_call",
                    "name": "plx.open",
                    "arguments": {"citation": mail_h},
                    "result": json.dumps({
                        "citation": mail_h,
                        "title": "RE: Order ETA",
                        "sender": "ops@contoso.example",
                        "text": "Ships Friday.",
                    }),
                }
            ]
            entry = ask_answer_cache.CachedEntry(
                key="k1",
                reader_key="r1",
                door_mark="d1",
                watermarks={"view:emails": "w1"},
                as_of="2026-12-01T21:00:00Z",
                stored_at=0.0,
                run_data={
                    "text": "Order ships Friday.",
                    "agent_text": "Order ships Friday.",
                    "unverified": [],
                    "events": events,
                    "as_of": "2026-12-01T21:00:00Z",
                    "charts": [],
                    "clarify": None,
                    "work_items": [],
                    "gaps": [],
                    "check": {"status": "repaired", "claims": 1, "seconds": 0.5},
                    "working": [],
                    "coverage": [],
                },
            )
            cached_run = ask_answer_cache.to_simple_run(entry, seconds=0.02)
            payload = simple_ask.answer_payload(
                cached_run, "When does it ship?", "conv-c1", 20, "ans-c1", state_dir=state
            )
            self.assertEqual(len(payload.evidence), 1)
            self.assertEqual(payload.evidence[0].handle, mail_h)
            self.assertEqual(payload.evidence[0].external_label, "Open in Outlook")
            self.assertEqual(payload.evidence[0].external_url, "https://outlook.office365.com/owa/?ItemID=MSG1")


if __name__ == "__main__":
    unittest.main()
