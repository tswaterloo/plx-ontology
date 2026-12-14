"""Regression tests for Assist job automation, workflows, and write-path hardening.

Strictly write-guarded with injected fake transports — never touches live systems.
Evidence label: ``injected-transport``.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from operating import assist_job as aj
from operating import assist_workflows as awf
from operating import assist_writes as awr
from operating import autopilot_jobs as ajobs
from operating import autopilot_write as aw
from operating import autopilot_write_adapters as wa
from operating import instruct_files as files
from operating import prepared_writes as pw
from operating.prepared_read import SystemReader
from operating.tests.test_autopilot_write import BC_COMPANY, NOW, Base, Transport
from operating.tests.test_prepared_read import FakeGet, LINE, ME, TENANT
from operator_api import assist_jobs as api_jobs
from operator_api import assist_routes
from operator_api import models as m
from operator_api.tests.test_autopilot_area import COLLEAGUE, OWNER
from operator_api.tests import test_prepared_routes as pr_mod


class AssistJobDocumentsAndCaps(unittest.TestCase):
    setUp = pr_mod.PreparedRoutes.setUp
    client = pr_mod.PreparedRoutes.client
    def test_job_generated_document_is_visible_downloadable_and_attachable_only_by_owner(self) -> None:
        # Simulate assist_job saving a generated .docx under the person's Entra OID
        desk = self.backend._uploads()
        data = files.make("docx", "# Weekly Summary\n\nAll orders on track.")
        row = desk.prepare(OWNER[1], name="Weekly Summary.docx", kind="docx", data=data, target=None)
        fid = str(row["file_id"])

        # 1. API model exposes piece.documents
        folded = {
            "job_id": "a" * 24, "person": OWNER[1], "text": "Build weekly summary",
            "status": "finished", "reason": "", "message": "", "progress": "",
            "requested_at": NOW, "summary": "Built summary", "checklist": [],
            "found": "", "not_found": "", "nothing": "", "planned": 1,
            "unread": [], "fallbacks": [], "unread_reads": [], "plan_reads": [],
            "usd": None,
            "pieces": [{
                "n": 1, "title": "Summary doc", "instruction": "Write summary",
                "status": "prepared", "documents": [{"file_id": fid, "name": "Weekly Summary.docx", "kind": "docx"}],
                "proposals": [], "todos": [], "reads": [], "tool_reads": [],
            }],
        }
        job_model = api_jobs.shown(folded)
        self.assertEqual(len(job_model.pieces[0].documents), 1)
        self.assertEqual(job_model.pieces[0].documents[0]["file_id"], fid)

        # 2. Owner downloads it through /api/instruct/files/{file_id}; colleague gets 404
        dl = self.client(OWNER).get(f"/api/instruct/files/{fid}")
        self.assertEqual(dl.status_code, 200, dl.text)
        self.assertEqual(dl.content[:2], b"PK")
        other = self.client(COLLEAGUE).get(f"/api/instruct/files/{fid}")
        self.assertEqual(other.status_code, 404)

        # 3. Owner can attach it in mail send_email and upload it via SharePoint upload_document
        from operator_api.auth import Reader
        owner_reader = Reader(session=pr_mod.session(OWNER), mode="mock", display_name=OWNER[0], email=OWNER[0])
        sam_reader = Reader(session=pr_mod.session(COLLEAGUE), mode="mock", display_name=COLLEAGUE[0], email=COLLEAGUE[0])

        mail_args = {
            "system": "mail", "operation": "send_email", "target": {},
            "change": {"to": ["buyer@customer.example"], "subject": "Summary", "body": "Attached.", "attachments": [fid]},
            "reason": "Send generated summary",
        }
        resolved_mail, err = self.backend._pw_resolve(owner_reader, mail_args)
        self.assertIsNone(err)
        self.assertEqual(resolved_mail["change"]["attachments"][0]["file_id"], fid)

        # Colleague cannot steal the owner's generated file_id
        bad_mail, err_sam = self.backend._pw_resolve(sam_reader, mail_args)
        self.assertIsNone(bad_mail)
        self.assertIsNotNone(err_sam)

        sp_args = {
            "system": "sharepoint", "operation": "upload_document",
            "target": {"drive_id": "b!drive1", "parent_id": "root"},
            "change": {"file_id": fid, "folder_path": "Shared Documents/Operations"},
            "reason": "Upload summary to SharePoint",
        }
        resolved_sp, err_sp = self.backend._pw_resolve(owner_reader, sp_args)
        self.assertIsNone(err_sp)
        self.assertEqual(resolved_sp["change"]["name"], "Weekly Summary.docx")
        self.assertTrue(resolved_sp["change"]["content_b64"])

    def test_lock_key_handles_non_hex_ids_without_crashing(self) -> None:
        key = aj.lock_key("sp_1234567890ab")
        self.assertIsInstance(key, int)
        self.assertGreaterEqual(key, 0)
        self.assertEqual(key, aj.lock_key("sp_1234567890ab"))

    def test_non_owner_bc_sharepoint_and_planner_grants_work_across_all_operations(self) -> None:
        from operator_api.auth import Reader
        sam_reader = Reader(session=pr_mod.session(COLLEAGUE), mode="mock", display_name=COLLEAGUE[0], email=COLLEAGUE[0])
        sam_person = pw.Person((COLLEAGUE[0], COLLEAGUE[1]))
        grants_doc = {
            "schema": "plx-write-grants/v1",
            "grants": {
                COLLEAGUE[1]: [
                    "bc:salesOrders",
                    "bc:salesOrderLines",
                    "bc:purchaseOrders",
                    "sharepoint:drive:b!drive1",
                    "planner:plan-ops-1",
                ],
            },
        }
        with tempfile.TemporaryDirectory() as td:
            gpath = Path(td) / "grants.json"
            gpath.write_text(json.dumps(grants_doc), encoding="utf-8")
            self.backend.writes_environ = {**self.backend.writes_environ, "PLX_WRITE_GRANTS_FILE": str(gpath)}
            may = self.backend._pw_may(sam_reader)

            # BC DOC_UPDATES, LINE_UPDATES, DELETES, ATTACHES now resolve entity sets properly
            self.assertIsNone(may(sam_person, {"kind": "bc_write", "operation": "sales_order_update", "target": {}}))
            self.assertIsNone(may(sam_person, {"kind": "bc_write", "operation": "purchase_order_update", "target": {}}))
            self.assertIsNone(may(sam_person, {"kind": "bc_write", "operation": "sales_order_line_update", "target": {}}))
            self.assertIsNone(may(sam_person, {"kind": "bc_write", "operation": "sales_order_attach", "target": {}}))
            # Unlisted entity stays refused
            self.assertIsNotNone(may(sam_person, {"kind": "bc_write", "operation": "purchase_order_line_update", "target": {}}))

            # SharePoint upload_document and create_folder accept explicit drive grant, refuse other drives
            self.assertIsNone(may(sam_person, {"kind": "sharepoint_write", "operation": "upload_document",
                                               "target": {"drive_id": "b!drive1", "parent_id": "root"}}))
            self.assertIsNone(may(sam_person, {"kind": "sharepoint_write", "operation": "create_folder",
                                               "target": {"drive_id": "b!drive1"}}))
            self.assertIsNotNone(may(sam_person, {"kind": "sharepoint_write", "operation": "upload_document",
                                                  "target": {"drive_id": "b!other-drive", "parent_id": "root"}}))

            # Planner task_update reads authoritative plan_id from precondition (server-read), refuses ungranted plans
            self.assertIsNone(may(sam_person, {
                "kind": "planner_write", "operation": "task_update",
                "target": {"task_id": "task-1"},
                "payload": {"title": "Updated"},
                "precondition": {"etag": "W/1", "plan_id": "plan-ops-1", "prior": {"title": "Old"}},
            }))
            self.assertIsNotNone(may(sam_person, {
                "kind": "planner_write", "operation": "task_update",
                "target": {"task_id": "task-1"},
                "payload": {"title": "Updated"},
                "precondition": {"etag": "W/1", "plan_id": "plan-secret", "prior": {"title": "Old"}},
            }))


class ProposalValidationAndCatalogueTests(unittest.TestCase):
    def test_proposals_accept_generated_file_ids_for_mail_and_sharepoint(self) -> None:
        fid = "f_" + "a" * 24
        self.assertGreaterEqual(ajobs.MOST, 20)
        mail_with_att = {
            "system": "mail", "operation": "send_email", "target": {},
            "change": {"to": ["buyer@customer.example"], "subject": "Report", "body": "See attached.",
                       "attachments": [fid]},
            "reason": "Send generated report",
        }
        self.assertEqual(ajobs.check("plx.prepare_write", mail_with_att), [])
        bad_att = {**mail_with_att, "change": {**mail_with_att["change"], "attachments": ["/etc/passwd"]}}
        self.assertTrue(ajobs.check("plx.prepare_write", bad_att))

        sp_upload = {
            "system": "sharepoint", "operation": "file_upload",
            "target": {"beside": "sharepoint://b!drive1/item1@1"},
            "change": {"file_id": fid, "name": "Summary.docx"},
            "reason": "Save generated summary to SharePoint",
        }
        self.assertEqual(ajobs.check("plx.prepare_write", sp_upload), [])

        sp_folder = {
            "system": "sharepoint", "operation": "create_folder",
            "target": {"drive_id": "b!drive1"},
            "change": {"folder_path": "Shared Documents/Operations/2026"},
            "reason": "Create target folder",
        }
        self.assertEqual(ajobs.check("plx.prepare_write", sp_folder), [])

        # Catalogue accurately documents SharePoint folder/upload operations (not list columns)
        lines = ajobs.catalogue()
        cf_line = next(l for l in lines if l.startswith("sharepoint create_folder:"))
        self.assertIn("drive_id", cf_line)
        self.assertIn("folder_path", cf_line)
        self.assertNotIn("list_id", cf_line)

        up_line = next(l for l in lines if l.startswith("sharepoint upload_document:"))
        self.assertIn("drive_id", up_line)
        self.assertIn("file_id", up_line)
        self.assertNotIn("list_id", up_line)

        self.assertEqual(awr.CANONICAL_TO_ADAPTER_OP[("sharepoint", "create_folder")], "create_folder")


class SystemReaderHardeningTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.fake = Transport()
        self.env = {
            "PLX_AUTOPILOT_BC_COMPANY_ID": BC_COMPANY, "BC_TENANT_ID": TENANT,
            "PLX_BC_SANDBOX_ENVIRONMENT": "Sandbox2",
            aw.APPROVED_ENV: "bc_write,planner_write,mc_task",
        }
        self.bc_get = FakeGet({})
        self.calendar = FakeGet({})
        self.mc_tasks: dict[str, dict] = {}
        self.probe_bc(self.env, {BC_COMPANY: "PLX"})

    def _desk(self) -> pw.Desk:
        env = self.env

        def executor() -> aw.Executor:
            return self.executor(env, planner_write=wa.PlannerAdapter(self.fake, environ=env),
                                 mc_task=wa.MCTaskAdapter(self.fake, environ=env))

        reader = SystemReader(env, executor().adapters, graph=FakeGet({}),
                              calendar=self.calendar, bc=self.bc_get,
                              mc=lambda tid: self.mc_tasks[tid])
        return pw.Desk(self.state, executor, may=lambda p, a: None, read=reader)

    def test_purchase_order_line_update_reads_from_bc_and_confirms_with_undo(self) -> None:
        self.bc_get.answers = {
            f"purchaseOrderLines({LINE})": {
                "id": LINE, "description": "Lavender Oil", "expectedReceiptDate": "2026-11-20",
                "@odata.etag": 'W/"pol-1"',
            }
        }
        desk = self._desk()
        card = desk.prepare(ME, {
            "system": "bc", "operation": "purchase_order_line_update",
            "target": {"company_name": "PLX", "record_id": LINE},
            "change": {"expectedReceiptDate": "2026-11-28"},
            "reason": "Supplier updated ship date.",
        }, now=NOW)
        self.assertEqual(card["diff"], [{"field": "expectedReceiptDate",
                                         "before": "2026-11-20", "after": "2026-11-28"}])
        self.assertEqual(card["actions"][0]["condition"], {"etag": 'W/"pol-1"'})
        self.bc.answers = [(200, {"id": LINE, "@odata.etag": 'W/"pol-2"'})]
        shown = desk.preview(ME, card["prepared_id"], now=NOW)
        done = desk.confirm(ME, card["prepared_id"], preview_hash=shown["preview_hash"], confirm=True, now=NOW)
        self.assertEqual([o["status"] for o in done["outcome"]], ["done"])

    def test_mc_task_update_and_planner_plan_id_read(self) -> None:
        self.mc_tasks["TASK-42"] = {"task": {"id": "TASK-42", "title": "Old title", "priority": "low"}}
        self.calendar.answers = {
            "planner/tasks/pt-1": {
                "id": "pt-1", "title": "Old task", "planId": "plan-ops-9", "@odata.etag": 'W/"pt1"',
            }
        }
        desk = self._desk()
        mc_card = desk.prepare(ME, {
            "system": "mc", "operation": "task_update",
            "target": {"task_id": "TASK-42"},
            "change": {"title": "New title"},
            "reason": "Clarify title",
        }, now=NOW)
        self.assertEqual(mc_card["diff"], [{"field": "title", "before": "Old title", "after": "New title"}])

        pl_card = desk.prepare(ME, {
            "system": "planner", "operation": "task_update",
            "target": {"task_id": "pt-1"},
            "change": {"title": "New task"},
            "reason": "Rename task",
        }, now=NOW)
        self.assertEqual(pl_card["actions"][0]["condition"].get("plan_id"), "plan-ops-9")


class WorkflowAndDedupeHardeningTests(unittest.TestCase):
    def test_parse_plain_language_wave2_business_events_and_routine_mapping(self) -> None:
        cases = [
            ("When a sales order for Acme is created, prepare the order ack", "sales_order_created", "customer", "Acme"),
            ("When a shipment for Glow is posted, email the tracking number", "shipment_posted", "customer", "Glow"),
            ("When a supplier invoice from Croda is received, check PO match", "supplier_invoice_received", "supplier", "Croda"),
            ("When an invoice for Harbor goes overdue, draft a payment reminder", "invoice_overdue", "customer", "Harbor"),
            ("When a purchase receipt from Maple is posted, notify planning", "receipt_posted", "supplier", "Maple"),
            ("When a batch of Lavender is released from QC, alert shipping", "batch_released", "product", "Lavender"),
        ]
        for prompt, ev, key, val in cases:
            parsed = awf.parse_plain_language(prompt)
            self.assertEqual(parsed["trigger_kind"], "event", prompt)
            self.assertEqual(parsed["trigger"]["event"], ev, prompt)
            self.assertEqual(parsed["trigger"].get(key), val, prompt)
            self.assertEqual(awf.validate_trigger("event", parsed["trigger"]), parsed["trigger"])

        # Dead approval_requested mapping removed; Wave 2 events mapped cleanly
        self.assertIsNone(awf._routine_event_trigger({"event": "approval_requested"}))
        self.assertEqual(
            awf._routine_event_trigger({"event": "sales_order_created", "customer": "Acme"}),
            {"event": "sales_order_created", "customer": "Acme"},
        )

    def test_dedupe_by_keys_keeps_distinct_cards_and_matters(self) -> None:
        ts = "2026-11-28T00:00:00Z"
        items = [
            m.AutopilotPrepared(item_id="a" * 24, kind="todo", channel="mail", subject="PO 100",
                                summary="Confirm PO 100", sender="buyer@x.com", created_at=ts),
            m.AutopilotPrepared(item_id="b" * 24, kind="todo", channel="mail", subject="Re: PO 100",
                                summary="Confirm PO 100", sender="buyer@x.com", created_at=ts),
            m.AutopilotPrepared(item_id="ap_dup_matter", kind="todo", channel="mail", subject="PO 100",
                                summary="Confirm PO 100", sender="buyer@x.com", created_at=ts),
            m.AutopilotPrepared(item_id="ap_job", kind="job", channel="system", subject="Weekly ops",
                                summary="Tasks agreed", sender="",
                                jobs=[{"index": 0, "tool": "plx.prepare_write", "system": "planner",
                                       "operation": "task_create", "reason": "Follow up"}],
                                created_at=ts),
            m.AutopilotPrepared(item_id="ap_brief", kind="job", channel="system", subject="Weekly ops",
                                summary="Tasks agreed", sender="", message="Open: PO 77 date", created_at=ts),
            m.AutopilotPrepared(item_id="ap_gate", kind="job", channel="system", subject="Weekly ops",
                                summary="Tasks agreed", sender="", facts=["Recommended: approve"], created_at=ts),
        ]
        # keys only (audit 12-08 F5): two matters with one title are two; a queue card goes
        # only when a listed matter holds its thread
        kept = [i.item_id for i in assist_routes._dedupe_prepared_items(items)]
        self.assertEqual(kept, ["a" * 24, "b" * 24, "ap_dup_matter", "ap_job", "ap_brief", "ap_gate"])
        kept = [i.item_id for i in assist_routes._dedupe_prepared_items(
            items, item_thread_keys={"a" * 24: {"thread:t1"}, "ap_dup_matter": {"thread:t1"}})]
        self.assertEqual(kept, ["a" * 24, "b" * 24, "ap_job", "ap_brief", "ap_gate"])


if __name__ == "__main__":
    unittest.main()
