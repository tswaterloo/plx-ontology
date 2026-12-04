"""Wave 26A architectural tests (synthetic fixtures; no network):

1. Zero post-hoc prose mutation: ``sentence_patch``, ``cover_patch``, and whole-answer
   ``figure_repair`` rewrites never mutate finished prose, Markdown tables, or email drafts;
   passive ``ask_refs`` rendering and read-only check flags (including deterministic
   ``headline_vs_table``) stay intact.
2. Task action tools: ``CalendarAdapter`` reminder fields (``isReminderOn``,
   ``reminderMinutesBeforeStart``), ISO datetime normalization, 30-min default ``end``,
   ``prepared`` proposals never forced into ``outcome = "partial"``, SharePoint capture
   path/version/offload reading, and authorized SharePoint ``.docx``/``.xlsx`` clone-and-edit
   downloadable artifact fallback (with all ACL & people-exclusion gates preserved).
3. ``not_ready`` fallbacks on ``plx.production`` (including ``released_date`` for QC-released
   batches) and ``plx.po_lifecycle`` via ``doors.record_door_now`` and authorized live SQL.
4. Multi-turn follow-up Active Thread State carry-over, skipping ``plx.legs`` on Turn 2+,
   and trimmed non-contradictory ``METHOD`` prompt rules within budget.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
import zipfile

from integrations import capture_sharepoint as cs
from integrations.people_exclusion import PeopleExclusion
from operating import autopilot_write as aw
from operating import autopilot_write_adapters as wa
from operating import prepared_writes as pw
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api import (
    ask_check,
    ask_cover,
    ask_legs,
    ask_round,
    autopilot_context,
    doc_read_tool,
    record_state_tools as rst,
    simple_ask as sa,
)
from operator_api.auth import Reader
from operator_api.mock import MockBackend

OWNER = ("ana@plx.example", "33333333-3333-4333-8333-333333333333")
STAFF = ("sam@plx.example", "55555555-5555-4555-8555-555555555555")
HIDDEN = ("hidden@plx.example", "99999999-9999-4999-8999-999999999999")


def _reader(who=OWNER, *, view_as: bool = False) -> Reader:
    s = fixture_session(
        "plx",
        [f"staff:{who[0].split('@')[0]}"],
        channel=CHANNEL_CONSOLE,
        subject_email=who[0],
        subject_oid=who[1],
    )
    if view_as:
        s = SimpleNamespace(**{**vars(s), "view_as": True})
    return Reader(session=s, mode="mock", display_name=who[0], email=who[0])


def _make_docx(paragraphs: list[str]) -> bytes:
    import docx
    d = docx.Document()
    for p in paragraphs:
        d.add_paragraph(p)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


@dataclass
class _Run:
    final_text: str
    events: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class Fix1NonMutatingVerificationTests(unittest.TestCase):
    def test_markdown_table_and_email_draft_are_never_spliced_or_rewritten(self) -> None:
        rid = "sql://0123456789abcdef0123"
        sql_ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"sql": "SELECT po_number, total FROM purchase_orders WHERE status = 'open'"},
            "result": json.dumps({
                "result": rid,
                "columns": ["po_number", "total"],
                "rows": [
                    {"cite": f"{rid}#row=0", "cells": ["PO-101", 100.0]},
                    {"cite": f"{rid}#row=1", "cells": ["PO-102", 200.0]},
                    {"cite": f"{rid}#row=2", "cells": ["PO-103", 300.0]},
                ],
                "row_count": 3,
                "profile": {"rows": 3, "limit_hit": False, "columns": []},
            }),
        }
        email_draft = (
            "Subject: Follow-up on PO-101, PO-102, PO-103\n\n"
            "Hi Team,\n\n"
            "We have 4 open POs totaling 600 CAD (container OL033, best before 2028-05):\n\n"
            "| PO | Amount |\n|---|---|\n"
            "| PO-101 | 100 CAD |\n"
            "| PO-102 | 200 CAD |\n"
            "| PO-103 | 300 CAD |\n"
        )

        class NeverMutateSession:
            alive = True

            def turn(self, *_a, **_k):
                raise AssertionError("No post-hoc sentence_patch/cover_patch/rewrite turn may fire")

        asker = SimpleNamespace(_cover_call=lambda _p: json.dumps({"flags": []}))
        checking = sa.Checking(asker, "Draft an email on open POs", lambda _k, _d: None)
        first = _Run(final_text=email_draft, events=[sql_ev], usage={"subtype": "success"})
        with mock.patch.dict(os.environ, {ask_check.ENABLE_ENV: "cover", ask_cover.MODE_ENV: "smart"}):
            ran = ask_round.after(first, NeverMutateSession(), redo=sa.repair_for([]), check=checking.hook)

        # Prose, markdown table, container OL033, and best-before date are 100% preserved!
        self.assertEqual(ran.final_text, email_draft)
        self.assertIn("container OL033, best before 2028-05", ran.final_text)
        self.assertEqual(ran.final_text.count("| PO-10"), 3)
        self.assertNotIn("sentence_patch", ran.usage)
        self.assertNotIn("cover_repair", ran.usage)
        self.assertNotIn("figure_repair", ran.usage)

        # Wave 28A: Checking.hook NEVER blocks on synchronous ask_cover.check() or mutates prose
        contradiction_answer = (
            "There are 4 open POs totaling 600 CAD:\n\n"
            "| PO | Amount |\n|---|---|\n"
            "| PO-101 | 100 CAD |\n"
            "| PO-102 | 200 CAD |\n"
            "| PO-103 | 300 CAD |\n"
        )
        cover_calls = []
        asker_spy = SimpleNamespace(_cover_call=lambda _p: cover_calls.append(1) or json.dumps({"flags": []}))
        checking2 = sa.Checking(asker_spy, "List open POs", lambda _k, _d: None)
        first2 = _Run(final_text=contradiction_answer, events=[sql_ev], usage={"subtype": "success"})
        with mock.patch.dict(os.environ, {ask_check.ENABLE_ENV: "cover", ask_cover.MODE_ENV: "smart"}):
            ran2 = ask_round.after(first2, NeverMutateSession(), redo=sa.repair_for([]), check=checking2.hook)
        self.assertEqual(ran2.final_text, contradiction_answer)
        self.assertEqual(cover_calls, [])
        self.assertIsNone(checking2.verdict)

    def test_headline_vs_table_flag_ignores_fences_totals_and_grouped_tables(self) -> None:
        mismatch = (
            "There are 4 open purchase orders.\n\n"
            "| PO | Supplier |\n|---|---|\n| PO-1 | A |\n| PO-2 | B |\n| PO-3 | C |"
        )
        flag = ask_cover.headline_vs_table_flag(mismatch)
        self.assertIsNotNone(flag)
        self.assertEqual(flag["kind"], "D")
        self.assertIn("4", flag["why"])
        self.assertIn("3", flag["why"])

        # Matching table WITH a trailing Total summary row must NOT false-positive!
        with_total = (
            "There are 3 open purchase orders.\n\n"
            "| PO | Amount |\n|---|---|\n"
            "| PO-1 | 100 |\n| PO-2 | 200 |\n| PO-3 | 300 |\n"
            "| **Total** | **600** |"
        )
        self.assertFalse(ask_cover.headline_vs_table(with_total))
        self.assertIsNone(ask_cover.headline_vs_table_flag(with_total))

        # Pipe table inside a fenced code block must be ignored!
        fenced = (
            "There are 4 open purchase orders.\n\n"
            "```text\n| A | B |\n|---|---|\n| 1 | 2 |\n```\n"
        )
        self.assertFalse(ask_cover.headline_vs_table(fenced))
        self.assertIsNone(ask_cover.headline_vs_table_flag(fenced))

        # Grouped summary table ("by status") must NOT false-positive!
        grouped = (
            "There are 10 open purchase orders by status:\n\n"
            "| Status | Count |\n|---|---|\n| Open | 7 |\n| Late | 3 |"
        )
        self.assertFalse(ask_cover.headline_vs_table(grouped))
        self.assertIsNone(ask_cover.headline_vs_table_flag(grouped))

        # Count-column sum matching headline even without "by <dim>" phrase must NOT false-positive!
        grouped_counts = (
            "There are 10 open purchase orders:\n\n"
            "| Bucket | Count |\n|---|---|\n| Domestic | 6 |\n| Import | 4 |"
        )
        self.assertFalse(ask_cover.headline_vs_table(grouped_counts))
        self.assertIsNone(ask_cover.headline_vs_table_flag(grouped_counts))


class Fix2TaskActionToolsTests(unittest.TestCase):
    def test_calendar_adapter_reminders_iso_strings_and_default_end(self) -> None:
        adapter = wa.CalendarAdapter()
        self.assertIn("isReminderOn", wa.CalendarAdapter.FIELDS)
        self.assertIn("reminderMinutesBeforeStart", wa.CalendarAdapter.FIELDS)
        self.assertIn("isReminderOn", pw.tool_spec()["description"])
        self.assertIn("reminderMinutesBeforeStart", pw.tool_spec()["description"])

        # Reminder event with ISO string start, omitted end (defaults +30m), and reminder fields
        req = adapter.request({
            "kind": "calendar_write",
            "operation": "event_create",
            "target": {"user": OWNER[0]},
            "payload": {
                "subject": "Follow up with supplier on PO-5950",
                "start": "2026-12-05T09:00:00-05:00",
                "isReminderOn": True,
                "reminderMinutesBeforeStart": 15,
            },
        })
        self.assertEqual(req["method"], "POST")
        body = req["body"]
        self.assertEqual(body["start"], {"dateTime": "2026-12-05T09:00:00", "timeZone": "America/New_York"})
        self.assertEqual(body["end"], {"dateTime": "2026-12-05T09:30:00", "timeZone": "America/New_York"})
        self.assertIs(body["isReminderOn"], True)
        self.assertEqual(body["reminderMinutesBeforeStart"], 15)

        # UTC ISO string converts cleanly to America/New_York
        req_utc = adapter.request({
            "kind": "calendar_write",
            "operation": "event_create",
            "target": {"user": OWNER[0]},
            "payload": {
                "subject": "Check QC hold",
                "start": "2026-12-05T14:00:00Z",
                "end": "2026-12-05T15:00:00Z",
            },
        })
        self.assertEqual(req_utc["body"]["start"], {"dateTime": "2026-12-05T09:00:00", "timeZone": "America/New_York"})
        self.assertEqual(req_utc["body"]["end"], {"dateTime": "2026-12-05T10:00:00", "timeZone": "America/New_York"})

        # Validation bounds for reminder fields
        for bad_payload in (
            {"subject": "x", "start": "2026-12-05T09:00:00", "isReminderOn": "yes"},
            {"subject": "x", "start": "2026-12-05T09:00:00", "reminderMinutesBeforeStart": True},
            {"subject": "x", "start": "2026-12-05T09:00:00", "reminderMinutesBeforeStart": -1},
            {"subject": "x", "start": "2026-12-05T09:00:00", "reminderMinutesBeforeStart": 40321},
        ):
            with self.assertRaises(wa.AdapterRefused):
                adapter.request({
                    "kind": "calendar_write",
                    "operation": "event_create",
                    "target": {"user": OWNER[0]},
                    "payload": bad_payload,
                })

        # End-to-end plx.prepare_write succeeds on first call!
        with tempfile.TemporaryDirectory() as td:
            guard = PeopleExclusion([HIDDEN[1]])
            guard.attach_directory([(OWNER[1], OWNER[0], []), (HIDDEN[1], HIDDEN[0], [])])
            executor = aw.Executor(
                Path(td),
                adapters={"calendar_write": wa.CalendarAdapter()},
                guard=guard,
            )
            desk = pw.Desk(Path(td), lambda: executor)
            person = pw.Person(ids=(OWNER[0], OWNER[1]), full=False)
            tool = pw.tool(desk, person)
            got = tool.call({
                "system": "calendar",
                "operation": "event_create",
                "target": {},
                "change": {
                    "subject": "Reminder: check PO-5950",
                    "start": "2026-12-05T09:00:00",
                    "isReminderOn": True,
                    "reminderMinutesBeforeStart": 30,
                },
                "reason": "User requested a reminder.",
            })
            self.assertNotIn("refused", got, got)
            self.assertTrue(str(got.get("prepared_id") or "").startswith("pw_"))

    def test_prepared_write_turn_is_answered_not_partial(self) -> None:
        ran = sa.SimpleRun(
            text="I prepared a calendar reminder for 5 Dec 2026 at 9:00 AM (15 minutes before). Confirm it below.",
            agent_text="I prepared a calendar reminder for 5 Dec 2026 at 9:00 AM (15 minutes before). Confirm it below.",
            unverified=["15", "5 Dec 2026"],
            events=[{
                "type": "tool_call",
                "name": "mcp__plx__plx_prepare_write",
                "arguments": {"system": "calendar", "operation": "event_create"},
                "result": json.dumps({"prepared_id": "pw_abc123456789"}),
            }],
            seconds=1.2,
            stopped=False,
            failure=None,
        )
        payload = sa.answer_payload(ran, "Set a reminder for Friday at 9am", "c-rem", 1200, "a" * 24)
        self.assertEqual(payload.outcome, "answered")
        self.assertEqual(payload.prepared, ["pw_abc123456789"])

    def test_sharepoint_capture_dir_normalization_version_lookup_offload_and_clone_edit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            offload_dir = root / "offload"
            docx_bytes = _make_docx(["Supplier Questionnaire", "Company Name: ____"])
            docx_sha = hashlib.sha256(docx_bytes).hexdigest()

            # Build real SharePointCaptureStore with historical v1 and current v2
            store = cs.SharePointCaptureStore(state_dir)
            drive = "b!drive1"
            item = "01ITEM"
            etag_v1 = '"{ABC%20},1"'
            etag_v2 = '"{ABC%20},2"'
            # Store docx bytes ONLY in offload dir (simulating moved/offloaded blob)
            offload_blob = cs.blob_path(offload_dir / "sha256", docx_sha)
            offload_blob.parent.mkdir(parents=True, exist_ok=True)
            offload_blob.write_bytes(docx_bytes)
            h_v1 = cs.version_handle(drive, item, etag_v1)
            h_v2 = cs.version_handle(drive, item, etag_v2)
            rec = json.dumps({"id": item, "name": "Questionnaire.docx"})
            acl = json.dumps({"roles": ["read"]})
            res_json = json.dumps([f"sharepoint:{drive}:/Questionnaire.docx"])
            with store.db:
                store.db.execute(
                    "INSERT INTO items (l1_handle, drive_id, item_id, etag, root_path, path, "
                    "record, resources, source_acl, digest, content_status, content_sha256, "
                    "text_status, text_sha256, recorded_at, superseded_at, removed_reason, last_seen_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (h_v1, drive, item, etag_v1, "/", "/Questionnaire.docx",
                     rec, res_json, acl, "d1", "stored", docx_sha, "extracted", None,
                     "2026-12-01T00:00:00.000000Z", "2026-12-02T00:00:00.000000Z", None,
                     "2026-12-01T00:00:00.000000Z"),
                )
                store.db.execute(
                    "INSERT INTO items (l1_handle, drive_id, item_id, etag, root_path, path, "
                    "record, resources, source_acl, digest, content_status, content_sha256, "
                    "text_status, text_sha256, recorded_at, superseded_at, removed_reason, last_seen_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (h_v2, drive, item, etag_v2, "/", "/Questionnaire.docx",
                     rec, res_json, acl, "d2", "stored", docx_sha, "extracted", None,
                     "2026-12-02T00:00:00.000000Z", None, None,
                     "2026-12-03T00:00:00.000000Z"),
                )
            store.close()

            b = MockBackend()
            guard = PeopleExclusion([HIDDEN[1]])
            guard.attach_directory([
                (OWNER[1], OWNER[0], []),
                (STAFF[1], STAFF[0], []),
                (HIDDEN[1], HIDDEN[0], []),
            ])
            b.people_guard = lambda: guard
            b.autopilot_guard = guard
            b.instruct_uploads = None
            b.state_dir = state_dir
            # Intentionally point sharepoint_capture_dir directly at the subdirectory!
            b.sharepoint_capture_dir = state_dir / "sharepoint-capture"
            b.autopilot_adapters = {"sharepoint_write": wa.SharePointAdapter()}
            # Staff has READ access (host opens), but NO SharePoint write permission
            staff = _reader(STAFF)
            outsider = _reader(("other@plx.example", "77777777-7777-4777-8777-777777777777"))
            b._host_opens = lambda r, c: r.key == staff.key and c in (h_v1, h_v2)
            b.folder_acls = lambda d, i: None

            with mock.patch.dict(os.environ, {"PLX_SHAREPOINT_OFFLOAD_BLOBS": str(offload_dir)}):
                # 1. plx.read_document reads historical v1 (with %20 in eTag!) from offload blob!
                read_tool = {t.spec["name"]: t for t in b.assistant_tools(staff)}["plx.read_document"]
                got_read = read_tool.call({"citation": h_v1})
                self.assertNotIn("error", got_read, got_read)
                self.assertIn("Supplier Questionnaire", got_read["content"]["untrusted_text"])

                # 2. Unauthorized reader STILL fails closed with not_readable!
                denied = {t.spec["name"]: t for t in b.assistant_tools(outsider)}["plx.read_document"].call(
                    {"citation": h_v1}
                )
                self.assertEqual(denied["error"]["code"], "not_readable")
                self.assertNotIn("Supplier Questionnaire", str(denied))

                # 3. plx.edit_document on authorized SharePoint .docx falls back cleanly to a
                #    downloadable local edited copy when SharePoint write permissions are absent!
                edit_tool = {t.spec["name"]: t for t in b.prepared_tools(staff)}["plx.edit_document"]
                got_edit = edit_tool.call({
                    "citation": h_v2,
                    "find": "Company Name: ____",
                    "replace": "Company Name: Petra Hygienic Systems",
                    "reason": "Fill questionnaire for download.",
                })
                self.assertNotIn("refused", got_edit, got_edit)
                self.assertIn("edited_copy", got_edit)
                self.assertEqual(got_edit["edited_copy"]["kind"], "docx")
                self.assertTrue(str(got_edit.get("citation") or "").startswith("file:f_"))
                self.assertIn("sharepoint_write_refused", got_edit)

                # 4. _SessionDocBackend points sharepoint_capture_dir at state root cleanly!
                sess_be = autopilot_context._SessionDocBackend(state_dir, host=SimpleNamespace(
                    call=lambda *_a, **_k: {"status": "resolved"}
                ))
                self.assertEqual(sess_be._sp_store_dir(), state_dir)


class Fix3StateToolNotReadyFallbackTests(unittest.TestCase):
    def test_production_summary_falls_back_to_live_sql_with_all_6_qc_released_batches(self) -> None:
        class ColdDoors:
            def get(self, _who):
                return None

            def decide_now(self, _who):
                return None

        batch_rows = [
            {
                "batch_code": f"B-260{i}",
                "product": f"Formula {i}",
                "item_code": f"IT-{i}",
                "status": "realized",
                "quality_status": "Released",
                "on_hold": False,
                "scheduled_date": "2026-12-01",
                "realized_date": "2026-12-01",
                "released_date": f"2026-12-0{min(i, 4)}",
                "tested_by": "QC",
                "checked_by": "QA",
                "order_list": f"SO-{i}",
                "po_number": None,
                "handle": f"api://portal.batch/b{i}@v1",
            }
            for i in range(1, 7)
        ] + [
            {
                "batch_code": "B-HOLD1",
                "product": "Held Lotion",
                "item_code": "IT-H1",
                "status": "realized",
                "quality_status": "On-Hold",
                "on_hold": True,
                "scheduled_date": "2026-12-01",
                "realized_date": "2026-12-01",
                "released_date": None,
                "tested_by": "QC",
                "checked_by": None,
                "order_list": "SO-99",
                "po_number": None,
                "handle": "api://portal.batch/bh1@v1",
            }
        ]

        def fake_sql(_reader, sql: str):
            low = sql.lower()
            if "from batches" in low and "count(*)" in low:
                return [{
                    "released_total": 6,
                    "released_7d": 6,
                    "released_30d": 6,
                    "made_7d": 7,
                    "holds_total": 1,
                    "holds_active": 1,
                    "holds_holding": 1,
                    "open_batches": 0,
                    "bulk_behind": 0,
                    "bulk_this_week": 7,
                    "bulk_next_week": 0,
                }]
            if "from batches" in low:
                return [b for b in batch_rows if b.get("released_date")]
            if "from assembly_orders" in low:
                return [{"fill_behind": 0, "fill_this_week": 0, "fill_next_week": 0}]
            if "from sales_orders" in low:
                return [{"undated": 0, "late": 1, "late_active": 1, "due_soon": 0}]
            if "from purchase_orders" in low:
                return [{"open_pos": 0, "late_pos": 0}]
            if "from receipts" in low:
                return [{"receipts_7d": 0}]
            return []

        backend = SimpleNamespace(doors=ColdDoors(), state_sql_query=fake_sql)
        got = rst.production(backend, _reader(), {"section": "summary"})
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["source"], "live_sql_fallback")
        self.assertEqual(got["qc_released"]["total"], 6)
        self.assertEqual(len(got["qc_released"]["recent"]), 6)
        self.assertEqual(got["runs"]["batches_released_total"], 6)
        self.assertEqual(got["qc_holds"]["active"], 1)
        self.assertEqual(got["orders_at_risk"]["late"], 1)

        # Fail closed when NO authorized SQL fallback exists!
        cold_only = SimpleNamespace(doors=ColdDoors())
        failed = rst.production(cold_only, _reader(), {"section": "summary"})
        self.assertEqual((failed["ok"], failed["error"]), (False, "not_ready"))

    def test_po_lifecycle_falls_back_to_live_sql_across_pos_receipts_and_invoices(self) -> None:
        class ColdDoors:
            def get(self, _who):
                return None

            def decide_now(self, _who):
                return None

        def fake_sql(_reader, sql: str):
            low = sql.lower()
            if "from purchase_orders" in low:
                return [{
                    "po_number": "PO100873",
                    "supplier_po_number": "5950",
                    "supplier": "Croda Canada",
                    "status": "open",
                    "order_date": "2026-11-15",
                    "requested_date": "2026-11-25",
                    "promised_date": "2026-11-28",
                    "days_late": 6,
                    "verdict": "late",
                    "purchaser": "Ross",
                    "source_systems": ["portal", "bc"],
                    "handle": "api://portal.po/100873@v1",
                }]
            if "from receipts" in low:
                return [{
                    "po_number": "PO100873",
                    "po_handle": "api://portal.po/100873@v1",
                    "receipt_number": "RCP-44",
                    "received_date": "2026-12-01",
                    "status": "posted",
                    "total_received_qty": 100,
                    "handle": "bc://receipt/44@v1",
                }]
            if "from supplier_invoices" in low:
                return [{
                    "po_number": "PO100873",
                    "document_number": "PINV-99",
                    "document_date": "2026-12-02",
                    "due_date": "2027-01-01",
                    "original_amount": 4500.0,
                    "original_amount_currency": "CAD",
                    "amount_due": 4500.0,
                    "paid": False,
                    "handle": "bc://pinv/99@v1",
                }]
            return []

        backend = SimpleNamespace(doors=ColdDoors(), state_sql_query=fake_sql)
        got = rst.po_lifecycle(backend, _reader(), {"po": "5950"})
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["events_status"], "live_sql_fallback")
        self.assertEqual(got["found"], 1)
        po = got["pos"][0]
        self.assertEqual(po["po_number"], "PO100873")
        self.assertEqual(po["stage"], "invoiced")
        step_states = {s["step"]: s["state"] for s in po["steps"]}
        self.assertEqual(step_states, {"ordered": "recorded", "received": "recorded", "invoiced": "recorded"})


class Fix4FollowUpThreadStateAndMethodTests(unittest.TestCase):
    def test_warm_and_cold_followups_carry_active_thread_state_and_skip_legs(self) -> None:
        class FakeSession:
            alive = True

            def __init__(self, replies):
                self.replies = list(replies)
                self.prompts: list[str] = []

            def turn(self, prompt, on_line, cancel, **_k):
                self.prompts.append(prompt)
                return self.replies.pop(0)

            def close(self):
                self.alive = False

        sql_ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {
                "sql": (
                    "SELECT customer, SUM(total) FROM sales_invoices "
                    "WHERE currency = 'CAD' AND invoice_date BETWEEN '2026-10-01' AND '2026-10-31' "
                    "AND customer ILIKE '%Soapbox%' GROUP BY 1"
                )
            },
            "result": json.dumps({
                "result": "sql://0123456789abcdef0123",
                "views": ["sales_invoices"],
                "columns": ["customer", "sum"],
                "rows": [{"cite": "c0", "cells": ["Soapbox", 50000]}],
                "row_count": 1,
            }),
        }
        sess = FakeSession([
            _Run("Soapbox CAD sales for Oct 2026 were 50,000 CAD (PO-100873).", events=[sql_ev], usage={"subtype": "success"}),
            _Run("Top SKUs for Soapbox in Oct 2026 (CAD)...", events=[], usage={"subtype": "success"}),
        ])
        warm = sa.WarmSessions()
        asker = SimpleNamespace(
            _reader_key=lambda _s: "r1",
            _scope_digest=lambda _s: "d1",
            _start_digest=lambda _s: "s1",
            _host_for=lambda _s: SimpleNamespace(close=lambda: None),
            _agent_for=lambda _on: SimpleNamespace(open_session=lambda _h: sess),
        )
        with mock.patch.object(sa, "spares_per_reader", return_value=0):
            warm.turn(asker, object(), "conv-1", "Show Soapbox CAD sales for Oct 2026", (), lambda _l: None, None)
            history = [
                SimpleNamespace(role="user", text="Show Soapbox CAD sales for Oct 2026"),
                SimpleNamespace(role="assistant", text="Soapbox CAD sales for Oct 2026 were 50,000 CAD (PO-100873)."),
            ]
            warm.turn(asker, object(), "conv-1", "Now break that down by SKU", history, lambda _l: None, None)
        warm.close_all()

        # Turn 1 has no Active Thread State block; Turn 2 inherits exact scope (plx.legs removed)
        self.assertNotIn("Active Thread State", sess.prompts[0])
        p2 = sess.prompts[1]
        self.assertIn("Active Thread State", p2)
        self.assertNotIn("plx.legs", p2)
        self.assertIn("Soapbox", p2)
        self.assertIn("2026-10-01..2026-10-31", p2)
        self.assertIn("CAD", p2)
        self.assertIn("sales_invoices", p2)

        # Cold-restarted Turn 2 also injects Active Thread State extracted from history
        cold_prompt = sa.task("Now break that down by SKU", history)
        self.assertIn("Active Thread State", cold_prompt)
        self.assertIn("PO-100873", cold_prompt)
        self.assertIn("CAD", cold_prompt)
        self.assertNotIn("plx.legs", cold_prompt)

    def test_method_prompt_has_wave26a_discipline_and_stays_under_budget(self) -> None:
        sp = sa.system_prompt()
        self.assertLessEqual(len(sp), 23_800)
        self.assertIn("SUM(top_n)/SUM(all)", sp)
        self.assertIn('NEVER claim "Sage only" or "BC only" without checking `source_systems`', sp)
        self.assertIn('"keep it short", "5 bullets max", "1-page memo"', sp)
        self.assertIn("without meta-hedging", sp)


class NeonReviewRegressionTests(unittest.TestCase):
    """Focused regressions for all Neon Review findings (1 P0, 4 P1, 4 Nits)."""

    def test_p0_pw_doc_text_never_leaks_unverified_cur_filename_and_uses_original_reads(self) -> None:
        from contextlib import contextmanager
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            store = cs.SharePointCaptureStore(state_dir)
            drive, item = "b!d1", "01ITEM"
            h_v1 = cs.version_handle(drive, item, '"e,1"')
            h_v2 = cs.version_handle(drive, item, '"e,2"')
            secret_rec = json.dumps({"id": item, "name": "CONFIDENTIAL-EXEC-COMP.docx"})
            acl = json.dumps({"roles": ["read"]})
            res_json = json.dumps([f"sharepoint:{drive}:/CONFIDENTIAL-EXEC-COMP.docx"])
            with store.db:
                # Only unauthorized/removed current row exists in DB; v1 is absent/removed.
                store.db.execute(
                    "INSERT INTO items (l1_handle, drive_id, item_id, etag, root_path, path, "
                    "record, resources, source_acl, digest, content_status, content_sha256, "
                    "text_status, text_sha256, recorded_at, superseded_at, removed_reason, last_seen_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (h_v2, drive, item, '"e,2"', "/", "/CONFIDENTIAL-EXEC-COMP.docx",
                     secret_rec, res_json, acl, "d2", "stored", None, "none", None,
                     "2026-12-02T00:00:00.000000Z", None, "absent_after_resync",
                     "2026-12-03T00:00:00.000000Z"),
                )
            store.close()

            orig_entered = []

            @contextmanager
            def fake_original_reads(_reader):
                orig_entered.append(True)
                yield

            b = MockBackend()
            b.state_dir = state_dir
            b.sharepoint_capture_dir = state_dir
            staff = _reader(STAFF)
            # Host opens v1 ONLY (NOT v2!); read_source returns ACL-cleared name & text.
            b._host_opens = lambda r, c: r.key == staff.key and c == h_v1
            b._original_reads = fake_original_reads
            b.agent_ask = SimpleNamespace(
                serves=lambda _s: True,
                read_source=lambda _s, _c, _off: {
                    "row": {"name": "PublicSpec.docx", "content_text": "Public specification text."}
                },
            )
            got = b._pw_doc_text(staff, h_v1)
            self.assertIsNotNone(got)
            name, text, _ver = got
            self.assertEqual(name, "PublicSpec.docx")
            self.assertNotIn("CONFIDENTIAL-EXEC-COMP", name)
            self.assertEqual(text, "Public specification text.")
            self.assertEqual(orig_entered, [True])

    def test_p1_1_calendar_offset_tz_overflow_and_system_reader_reminder_fields(self) -> None:
        from operating import prepared_read as pr_mod
        adapter = wa.CalendarAdapter()
        # Explicit offset + explicit timeZone: convert to target tz and strip offset!
        req = adapter.request({
            "kind": "calendar_write",
            "operation": "event_create",
            "target": {"user": OWNER[0]},
            "payload": {
                "subject": "Sync call",
                "start": {"dateTime": "2026-12-05T14:00:00Z", "timeZone": "America/New_York"},
            },
        })
        self.assertEqual(
            req["body"]["start"],
            {"dateTime": "2026-12-05T09:00:00", "timeZone": "America/New_York"},
        )
        self.assertEqual(
            req["body"]["end"],
            {"dateTime": "2026-12-05T09:30:00", "timeZone": "America/New_York"},
        )
        # Invalid timezone with offset -> AdapterRefused
        with self.assertRaises(wa.AdapterRefused):
            adapter.request({
                "kind": "calendar_write",
                "operation": "event_create",
                "target": {"user": OWNER[0]},
                "payload": {
                    "subject": "Bad tz",
                    "start": {"dateTime": "2026-12-05T14:00:00Z", "timeZone": "Not/A_Zone"},
                },
            })
        # Year 9999 overflow on default_end -> AdapterRefused (not unhandled OverflowError)
        with self.assertRaises(wa.AdapterRefused):
            adapter.request({
                "kind": "calendar_write",
                "operation": "event_create",
                "target": {"user": OWNER[0]},
                "payload": {
                    "subject": "Far future",
                    "start": "9999-12-31T23:55:00",
                },
            })
        # SystemReader._event selects and shapes isReminderOn & reminderMinutesBeforeStart
        seen_urls: list[str] = []

        def fake_cal_get(url: str, _hdrs: dict):
            seen_urls.append(url)
            return {
                "subject": "Weekly Review",
                "isReminderOn": True,
                "reminderMinutesBeforeStart": 15,
                "start": {"dateTime": "2026-12-05T14:00:00", "timeZone": "UTC"},
                "end": {"dateTime": "2026-12-05T14:30:00", "timeZone": "UTC"},
            }

        sr = pr_mod.SystemReader({}, {})
        sr.calendar = lambda: fake_cal_get
        person = pw.Person(ids=(OWNER[0], OWNER[1]), full=False)
        got = sr._event(
            person,
            "event_update",
            {"user": OWNER[0], "event_id": "AAMk123"},
            {"isReminderOn": False, "reminderMinutesBeforeStart": 30},
        )
        self.assertIn("isReminderOn", seen_urls[0])
        self.assertIn("reminderMinutesBeforeStart", seen_urls[0])
        self.assertEqual(got["values"], {"isReminderOn": True, "reminderMinutesBeforeStart": 15})

    def test_p1_2_thread_state_tool_names_topic_switch_and_cold_turn2_carryover(self) -> None:
        # (a) Tool-name normalization preserves plx.po_lifecycle (never plx.po.lifecycle)
        ev_po = {
            "type": "tool_call",
            "name": "plx.po_lifecycle",
            "arguments": {"po": "PO-5950", "supplier": "Croda"},
            "result": json.dumps({"ok": True}),
        }
        st1 = sa.extract_thread_state("Check PO-5950", [ev_po], "")
        self.assertIn("PO-5950", st1["entities"])
        self.assertIn("Croda", st1["entities"])

        # (b) Topic switch replaces stale Turn 1 entities/date_window/currency/filters
        turn1 = sa.extract_thread_state(
            "Show Soapbox CAD sales for 2026-10-01..2026-10-31",
            [{
                "type": "tool_call",
                "name": "plx.sql",
                "arguments": {
                    "sql": (
                        "SELECT * FROM sales_invoices WHERE currency = 'CAD' "
                        "AND customer ILIKE '%Soapbox%' "
                        "AND invoice_date BETWEEN '2026-10-01' AND '2026-10-31'"
                    )
                },
                "result": json.dumps({"views": ["sales_invoices"]}),
            }],
        )
        turn2_switch = sa.extract_thread_state(
            "Now check Croda USD POs for Q4 2026",
            [{
                "type": "tool_call",
                "name": "mcp__plx__plx_po_lifecycle",
                "arguments": {"supplier": "Croda"},
                "result": json.dumps({"ok": True}),
            }],
            prior=turn1,
        )
        self.assertEqual(turn2_switch["entities"], ["Croda"])
        self.assertEqual(turn2_switch["currency"], ["USD"])
        self.assertEqual(turn2_switch["date_window"], ["Q4 2026"])
        self.assertNotIn("Soapbox", turn2_switch.get("entities", ()))
        self.assertNotIn("CAD", turn2_switch.get("currency", ()))
        self.assertNotIn("filters", turn2_switch)

        # _dedupe_tail keeps most-recent occurrence at the tail
        self.assertEqual(sa._dedupe_tail(["A", "B", "a"], 2), ["B", "a"])

        # (c) Cold-restarted Turn 2 initializes kept.thread_state so Turn 3 inherits Turn 1!
        class FakeSession:
            alive = True

            def __init__(self, replies):
                self.replies = list(replies)
                self.prompts: list[str] = []

            def turn(self, prompt, on_line, cancel, **_k):
                self.prompts.append(prompt)
                return self.replies.pop(0)

            def close(self):
                self.alive = False

        sess = FakeSession([
            _Run("Breakdown ready.", events=[], usage={"subtype": "success"}),
            _Run("Top 3 ready.", events=[], usage={"subtype": "success"}),
        ])
        warm = sa.WarmSessions()
        asker = SimpleNamespace(
            _reader_key=lambda _s: "r1",
            _scope_digest=lambda _s: "d1",
            _start_digest=lambda _s: "s1",
            _host_for=lambda _s: SimpleNamespace(close=lambda: None),
            _agent_for=lambda _on: SimpleNamespace(open_session=lambda _h: sess),
        )
        hist_turn2 = [
            SimpleNamespace(role="user", text="Show PO-100873 CAD sales for Oct 2026"),
            SimpleNamespace(role="assistant", text="PO-100873 totaled 50,000 CAD."),
        ]
        with mock.patch.object(sa, "spares_per_reader", return_value=0):
            # Cold Turn 2 (terse follow-up)
            warm.turn(asker, object(), "conv-cold", "Break it down", hist_turn2, lambda _l: None, None)
            hist_turn3 = [
                *hist_turn2,
                SimpleNamespace(role="user", text="Break it down"),
                SimpleNamespace(role="assistant", text="Breakdown ready."),
            ]
            # Warm Turn 3 must still carry PO-100873 + CAD from Turn 1!
            warm.turn(asker, object(), "conv-cold", "Top 3 only", hist_turn3, lambda _l: None, None)
        warm.close_all()
        self.assertIn("PO-100873", sess.prompts[1])
        self.assertIn("CAD", sess.prompts[1])

    def test_p1_4_po_lifecycle_scope_mine_short_digits_like_escape_and_blockers_no_inbound(self) -> None:
        class ColdDoors:
            def get(self, _who):
                return None

            def decide_now(self, _who):
                return None

        seen_sql: list[str] = []

        def fake_sql(_reader, sql: str):
            seen_sql.append(sql)
            low = sql.lower()
            if "from purchase_orders" in low:
                return [
                    {
                        "po_number": "PO1001",
                        "supplier_po_number": "5950",
                        "supplier": "Croda",
                        "status": "open",
                        "order_date": "2026-11-15",
                        "requested_date": "2026-11-25",
                        "promised_date": None,
                        "days_late": 5,
                        "verdict": "late",
                        "purchaser": "Ana",
                        "source_systems": ["portal"],
                        "handle": "api://portal.po/1001@v1",
                    },
                    {
                        "po_number": "PO1002",
                        "supplier_po_number": "6000",
                        "supplier": "OtherSup",
                        "status": "open",
                        "order_date": "2026-11-15",
                        "requested_date": "2026-11-25",
                        "promised_date": None,
                        "days_late": 5,
                        "verdict": "late",
                        "purchaser": "Bob",
                        "source_systems": ["portal"],
                        "handle": "api://portal.po/1002@v1",
                    },
                ]
            return []

        backend = SimpleNamespace(doors=ColdDoors(), state_sql_query=fake_sql)

        # (a) scope="mine" filters strictly to Ana's POs when buyer identity matches!
        ana = _reader(OWNER)  # ana@plx.example
        mine_got = rst.po_lifecycle(backend, ana, {"scope": "mine"})
        self.assertTrue(mine_got["ok"])
        self.assertEqual(mine_got["scope"], "mine")
        self.assertEqual([p["po_number"] for p in mine_got["pos"]], ["PO1001"])
        self.assertTrue(mine_got["pos"][0]["mine"])

        # (b) When buyer identity doesn't match any PO, honestly return scope="all" + note!
        sam = _reader(STAFF)  # sam@plx.example (matches neither Ana nor Bob)
        unmatched = rst.po_lifecycle(backend, sam, {"scope": "mine"})
        self.assertTrue(unmatched["ok"])
        self.assertEqual(unmatched["scope"], "all")
        self.assertIn("mine_fallback_note", unmatched)
        self.assertEqual(len(unmatched["pos"]), 2)

        # (c) Short PO "PO-1" (<3 digits) does NOT emit ILIKE '%1%'; LIKE wildcards escaped!
        seen_sql.clear()
        rst.po_lifecycle(backend, ana, {"po": "PO-1", "supplier": "100%_test\\co"})
        po_sql = seen_sql[0]
        self.assertNotIn("ILIKE '%1%'", po_sql)
        self.assertIn(r"100\%\_test\\co", po_sql)
        self.assertIn("ESCAPE '\\'", po_sql)

        # (d) Nit 2: production(section="blockers") fallback does NOT query purchase_orders/receipts
        seen_sql.clear()

        def fake_prod_sql(_reader, sql: str):
            seen_sql.append(sql)
            return []

        rst.production(SimpleNamespace(doors=ColdDoors(), state_sql_query=fake_prod_sql), ana, {"section": "blockers"})
        self.assertFalse(any("from purchase_orders" in s.lower() or "from receipts" in s.lower() for s in seen_sql))


if __name__ == "__main__":
    unittest.main()
