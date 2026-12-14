"""Regression tests for R4-4 audit & fixes: end-to-end write paths, proactive copy quality,
and Assist workflow ACL / departmental isolation.

Evidence label: isolated-fixture / injected-transport (zero live external mutations)."""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
from pathlib import Path
import unittest
from unittest import mock

import psycopg

from integrations import live_source_guard as guard
from integrations import teams_delegated as td
from integrations import write_transports as wt
from operating import assist_job as aj
from operating import assist_matters as am
from operating import assist_workflows as awf
from operating import assist_writes as asw
from operating import autopilot_jobs as ajobs
from operating import autopilot_write_adapters as wa
from operating import autopilot_write_readiness as readiness
from operating import prepared_writes as pw
from operating import proactive_integrity as pi
from operating import proactive_ops as pops
from operating import proactive_quality as pq
from operating import proactive_suggestions as ps
from operating.pg.migrate import MIGRATIONS_DIR
from operating.tests import pg_testdb
from operating.tests.test_autopilot_write import OWNER
from operating.tests.test_autopilot_write_guards import OTHER, people_guard
from operating.tests.test_proactive_business import money
from operating.tests.test_proactive_engine import AS_OF, Engine, World
from operating.tests.test_proactive_integrity import FIN, sage_day
from operating.tests.test_proactive_ops import DECLARED, assembly, task
from operating.tests.test_proactive_quality import party
from tests.test_write_transports import OPEN, Sender, token


PDF_B64 = base64.b64encode(b"%PDF-1.4 regression fixture").decode("ascii")
TEAM_UPPER = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
CHANNEL_ID = "19:abc_123@thread.tacv2"
ANA = ("ana@plx.example", "33333333-3333-4333-8333-333333333333")


def _jwt(**claims) -> str:
    def _part(doc):
        return base64.urlsafe_b64encode(json.dumps(doc).encode()).rstrip(b"=").decode()

    return f"{_part({'alg': 'none'})}.{_part(claims)}.sig"


class WritePathEndToEndTests(unittest.TestCase):
    def test_sharepoint_create_folder_and_upload_document_pass_guard_and_transport(self) -> None:
        # Strict SharePoint fail-only guard (2d197daf9b): folder creation and rename/replace
        # conflict modes are refused by the write guard; only single-step fail-only upload into
        # a named parent folder item passes.
        send = Sender((201, {"id": "file-1", "eTag": '"{FILE},1"'}))
        transport = wt.GraphWriteTransport(
            "sharepoint",
            OPEN,
            bearer=lambda: token("Sites.ReadWrite.All"),
            send=send,
        )
        adapter = wa.SharePointAdapter(transport, environ=OPEN)
        refused_action = {
            "kind": "sharepoint_write",
            "system": "sharepoint",
            "operation": "upload_document",
            "target": {"drive_id": "b!drive1"},
            "payload": {
                "name": "Q4 Report.pdf",
                "content_b64": PDF_B64,
                "content_type": "application/pdf",
                "folder_path": "2026 Reports/Q4 Review",
                "create_folders": True,
                "conflict_behavior": "rename",
            },
        }
        refused_out = adapter.perform(adapter.request(refused_action), "sp_k0")
        self.assertEqual((refused_out["status"], refused_out["detail"]), ("failed", "guard_refused"))
        self.assertEqual(send.calls, [])

        approved_action = {
            "kind": "sharepoint_write",
            "system": "sharepoint",
            "operation": "upload_document",
            "target": {"drive_id": "b!drive1", "parent_id": "fld-1"},
            "payload": {
                "name": "Q4 Report.pdf",
                "content_b64": PDF_B64,
                "content_type": "application/pdf",
                "conflict_behavior": "fail",
            },
        }
        req = adapter.request(approved_action)
        out = adapter.perform(req, "sp_k1")
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(len(send.calls), 1)
        self.assertEqual(
            send.calls[0][1],
            "https://graph.microsoft.com/v1.0/drives/b!drive1/items/fld-1:/"
            "Q4%20Report.pdf:/content?@microsoft.graph.conflictBehavior=fail",
        )
        # Invariant: queryless PUT and path traversal remain refused by guard
        self.assertIsNone(
            guard.write_shape("PUT", "https://graph.microsoft.com/v1.0/drives/b!drive1/root:/a.pdf:/content")
        )
        self.assertIsNone(
            guard.write_shape("PUT", "https://graph.microsoft.com/v1.0/drives/b!drive1/root:/a%2E.pdf:/content?" + guard.UPLOAD_QUERY)
        )

    def test_assist_writes_builds_portal_and_sharepoint_folder_upload_intents(self) -> None:
        now = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)
        ready_map = {
            "schema": readiness.SCHEMA,
            "checked_at": now.isoformat(timespec="seconds"),
            "systems": {
                "sharepoint": {"status": "ready-live", "live_flag": True, "missing": []},
                "portal": {"status": "ready-dry-run", "live_flag": False, "missing": []},
            },
        }
        # Portal update_order canonicalizes to sales-order.update and requires current read
        with self.assertRaises(pw.Refused) as err:
            asw.build_write_intent(
                {
                    "system": "portal",
                    "operation": "update_order",
                    "target": {"id": "so-1042"},
                    "change": {"notes": "Customer requested Friday dock."},
                    "reason": "Customer confirmed dock schedule.",
                },
                pw.Person(ids=(OWNER,), full=False),
                may=lambda _p, _a: None,
                guard=people_guard(),
                readiness_map=ready_map,
                known_domains=("plx.example",),
                now=now,
            )
        self.assertEqual(err.exception.status, 422)

        intent = asw.build_write_intent(
            {
                "system": "portal",
                "operation": "update_order",
                "target": {"id": "so-1042"},
                "change": {"notes": "Customer requested Friday dock."},
                "reason": "Customer confirmed dock schedule.",
            },
            pw.Person(ids=(OWNER,), full=False),
            may=lambda _p, _a: None,
            guard=people_guard(),
            read_current=lambda _p, _a: {
                "name": "SO-1042",
                "condition": {"updated_at": "2026-11-28T10:00:00Z"},
                "values": {"notes": "Hold for pickup"},
            },
            readiness_map=ready_map,
            known_domains=("plx.example",),
            now=now,
        )
        self.assertEqual(intent["system"], "portal")
        self.assertEqual(intent["action"], "sales-order.update")
        self.assertEqual(intent["safety_class"], "class_b")
        self.assertTrue(intent["confirm_only"])
        self.assertFalse(intent["auto_allowed"])
        self.assertEqual(intent["before"], {"notes": "Hold for pickup"})
        self.assertEqual(intent["after"], {"notes": "Customer requested Friday dock."})

        # SharePoint "upload document" with folder_path routes to upload_document (not file_upload)
        sp_intent = asw.build_write_intent(
            {
                "system": "SharePoint Online",
                "operation": "upload document",
                "target": {"drive_id": "b!drive123"},
                "change": {
                    "name": "Brief.pdf",
                    "content_b64": PDF_B64,
                    "content_type": "application/pdf",
                    "folder_path": "Executive/Weekly",
                    "create_folders": True,
                    "conflict_behavior": "rename",
                },
                "reason": "Save weekly executive brief.",
            },
            pw.Person(ids=(OWNER,), full=False),
            may=lambda _p, _a: None,
            guard=people_guard(),
            readiness_map=ready_map,
            known_domains=("plx.example",),
            now=now,
        )
        self.assertEqual(sp_intent["system"], "sharepoint")
        self.assertEqual(sp_intent["action"], "upload_document")
        self.assertEqual(sp_intent["mode"], "dry_run")
        self.assertEqual(len(sp_intent["request_preview"]["steps"]), 2)

    def test_teams_channel_lowercases_team_guid_enforces_scope_and_validates_proposals(self) -> None:
        env = {
            "MICROSOFT_GRAPH_TENANT_ID": "11111111-1111-4111-8111-111111111111",
            "MICROSOFT_GRAPH_CLIENT_ID": "22222222-2222-4222-8222-222222222222",
            "MICROSOFT_GRAPH_CLIENT_SECRET": "synthetic",
            td.REDIRECT_ENV: "https://wb.plx.example/api/teams/callback",
            guard.ACTION_FLAG: "1",
        }
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            store = td.Store(Path(tmp))
            store.save(
                ANA[0],
                {"email": ANA[0], "oid": ANA[1], "scopes": ["ChatMessage.Send"], "refresh_token": "r0"},
            )
            posts = []

            def fake_post(url, bearer, body):
                posts.append((url, bearer.reveal(), json.loads(body)))
                return 201, {}, b'{"id": "m1"}'

            def entra_chat_only(_m, _u, _h, *, form, max_bytes):
                body = {
                    "access_token": _jwt(oid=ANA[1], tid=env["MICROSOFT_GRAPH_TENANT_ID"], scp="ChatMessage.Send"),
                    "refresh_token": "r1",
                    "expires_in": 3600,
                }
                return 200, {}, json.dumps(body).encode()

            transport = td.Transport(env, store, request=entra_chat_only, post=fake_post)
            adapter = wa.TeamsAdapter(transport, environ=env)
            action = {
                "kind": "send_teams",
                "system": "graph",
                "operation": "channel_message",
                "target": {"user": ANA[0], "team_id": TEAM_UPPER, "channel_id": CHANNEL_ID},
                "payload": {"team_id": TEAM_UPPER, "channel_id": CHANNEL_ID, "body": "Batch released."},
            }
            req = adapter.request(action)
            self.assertIn(TEAM_UPPER.lower(), req["url"])
            # Channel post rejected with 403 when token only has ChatMessage.Send
            res = adapter.perform(req, "k-chan-deny")
            self.assertNotEqual(res["status"], "done")
            self.assertEqual(posts, [])

            # Now grant ChannelMessage.Send and verify guard + transport succeed
            def entra_full(_m, _u, _h, *, form, max_bytes):
                body = {
                    "access_token": _jwt(
                        oid=ANA[1],
                        tid=env["MICROSOFT_GRAPH_TENANT_ID"],
                        scp="ChatMessage.Send ChannelMessage.Send",
                    ),
                    "refresh_token": "r2",
                    "expires_in": 3600,
                }
                return 200, {}, json.dumps(body).encode()

            transport2 = td.Transport(env, store, request=entra_full, post=fake_post)
            adapter2 = wa.TeamsAdapter(transport2, environ=env)
            ok_res = adapter2.perform(req, "k-chan-ok")
            self.assertEqual(ok_res["status"], "done", ok_res)
            self.assertEqual(len(posts), 1)

        # Proposal checker accepts team_id + channel_id and rejects malformed channel suffix
        self.assertEqual(
            ajobs.check(
                "plx.prepare_write",
                {
                    "system": "teams",
                    "operation": "channel_message",
                    "target": {"team_id": TEAM_UPPER, "channel_id": CHANNEL_ID},
                    "change": {"body": "QA lot cleared."},
                    "reason": "Notify production channel.",
                },
            ),
            [],
        )
        bad = ajobs.check(
            "plx.prepare_write",
            {
                "system": "teams",
                "operation": "channel_message",
                "target": {"team_id": TEAM_UPPER, "channel_id": "19:bad@notthread"},
                "change": {"body": "QA lot cleared."},
                "reason": "Notify production channel.",
            },
        )
        self.assertTrue(bad)


class ProactiveAndAssistCopyQualityTests(Engine):
    def test_ops_and_quality_and_integrity_copy_are_clean_english(self) -> None:
        w = World()
        task(w, "progress", updated=30)
        item = w.obj("Item", {"number": "ITEM-1", "name": "Bottle"}, audience="production:ops")
        assembly(w, item, due=10)
        self.run_engine(w, only=[pops.MC_STUCK, pops.PRODUCTION], ops_sources=DECLARED)
        prod_gaps = self.read(kinds=[pops.PRODUCTION], limit=100)["gaps"]
        self.assertEqual(len(prod_gaps), 1)
        self.assertTrue(prod_gaps[0]["summary"].startswith("Assembly order is "))
        self.assertIn("assembly order records", prod_gaps[0]["summary"])
        self.assertNotIn("AssemblyOrder", prod_gaps[0]["summary"])

        # Customer.bc_credit_limit twin disagreement displays "credit limit" without "bc " prefix
        qw = World()
        c_bc = party(qw, "Customer", "bc.customer", "Acme Spa", bc_credit_limit="10000")
        c_pt = party(qw, "Customer", "portal.app_customer", "Acme Spa", bc_credit_limit="25000")
        money(qw, c_bc, "bc_credit_limit", "CAD")
        money(qw, c_pt, "bc_credit_limit", "CAD")
        qw.link("Customer.same_record_as", c_bc, c_pt)
        self.run_engine(qw, only=[pq.DISAGREE_RULE], ops_sources=DECLARED)
        q_gaps = self.read(kinds=[pq.DISAGREE], limit=100)["gaps"]
        self.assertEqual(len(q_gaps), 1)
        self.assertIn("on its credit limit", q_gaps[0]["summary"])
        self.assertNotIn("bc credit limit", q_gaps[0]["summary"])
        self.assertEqual(pq.SOURCE_WORDS["mail"], "mail")
        self.assertEqual(pq.SOURCE_WORDS["mc"], "Mission Control")

        # GL posting errors pluralizes batches cleanly without "batchs"
        gw = World()
        for bid, open_bid in (("000100", "000101"), ("000200", "000201")):
            gw.obj("RelSageGlBatch", {"batchid": bid, "batchstat": "4"},
                   binding="gen.sage.gl_batch", audience="api:sage.gl", markings=FIN)
            gw.obj("RelSageGlBatch", {"batchid": open_bid, "batchstat": "1"},
                   binding="gen.sage.gl_batch", audience="api:sage.gl", markings=FIN)
            gw.obj("RelSageGlPerr", {"batchnbr": bid, "errbatch": open_bid,
                                     "audtdate": sage_day(2), "errdesc": "Period closed"},
                   binding="gen.sage.gl_perr", audience="api:sage.gl", markings=FIN)
        self.run_engine(gw, only=[pi.GL_RULE], ops_sources=DECLARED)
        g_gaps = self.read(kinds=[pi.GL_RULE], limit=100)["gaps"]
        self.assertEqual(len(g_gaps), 1)
        self.assertIn("2 general-ledger batches still open", g_gaps[0]["summary"])
        self.assertNotIn("batchs", g_gaps[0]["summary"])

    def test_suggestions_never_emit_empty_action_or_dangling_dot(self) -> None:
        lead = {
            "id": "f1",
            "event_type": "po_late",
            "rule": "po_late",
            "object_id": "po-1",
            "object_type": "PurchaseOrder",
            "label": "PO-5501",
            "summary": "PO-5501 is 5 days late",
            "days_late": 5,
            "citations": ["PurchaseOrder:bc.po:1"],
            "acknowledged": False,
            "new_this_generation": True,
        }
        trail = {
            "trails": [{
                "due": {"date": "2026-11-23", "basis": "requested",
                        "source": {"handle": "PurchaseOrder:bc.po:1", "system": "bc", "label": "BC"}},
                "eta": {"state": "confirmed", "promise": {"promised_date": "2026-12-03"}, "text": "",
                        "source": {"handle": "Email:m1", "system": "graph_mail", "label": "Mail"}},
                "next_action": {"text": "", "rule": "po_late"},
            }],
        }
        card = ps.compose([lead], label="PO-5501", labels={}, trail=trail)
        self.assertIn("supplier", card["action"]["text"].lower())
        eta_reason = next(r["text"] for r in card["reasoning"] if r["text"].startswith("ETA confirmed?"))
        self.assertEqual(eta_reason, "ETA confirmed? yes, 2026-12-03.")

    def test_clean_user_text_strips_xml_escapes_and_internal_ids(self) -> None:
        cleaned = am.clean_user_text(
            "Updated_x0020_Pricing PurchaseOrder:bc.po:12345678 from graph-mail://ann@plx.example/m1 \u2014 review (P2)"
        )
        self.assertNotIn("_x0020_", cleaned)
        self.assertNotIn("PurchaseOrder:bc.po:", cleaned)
        self.assertNotIn("graph-mail://", cleaned)
        self.assertNotIn("(P2)", cleaned)
        self.assertNotIn("\u2014", cleaned)


class AssistWorkflowAclAndDepartmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)

    def setUp(self) -> None:
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        self.pg.execute("DROP SCHEMA IF EXISTS assist CASCADE; CREATE SCHEMA assist")
        self.pg.execute("DROP SCHEMA IF EXISTS biz CASCADE; CREATE SCHEMA biz")
        self.pg.execute("DROP SCHEMA IF EXISTS ontology CASCADE; CREATE SCHEMA ontology")
        self.pg.execute("DROP SCHEMA IF EXISTS search CASCADE; CREATE SCHEMA search")
        self.pg.execute((MIGRATIONS_DIR / "0082_assist_job_log.sql").read_text(encoding="utf-8"))
        self.pg.execute((MIGRATIONS_DIR / "0114_assist_job_origin.sql").read_text(encoding="utf-8"))
        self.pg.execute((MIGRATIONS_DIR / "0083_assist_workflows.sql").read_text(encoding="utf-8"))
        self.pg.execute("""
            CREATE TABLE ontology.people_excluded_objects (object_id text PRIMARY KEY);
            CREATE TABLE search.audience_units (
              audience_key text PRIMARY KEY, sharing text NOT NULL,
              people text[] NOT NULL DEFAULT '{}');
            CREATE TABLE biz.staff (
              person_id text PRIMARY KEY, email text, name text, department text, title text);
            CREATE TABLE biz.mailbox_owners (mailbox text PRIMARY KEY, addrs text[] NOT NULL DEFAULT '{}');
            CREATE TABLE biz.purchase_orders (
              handle text PRIMARY KEY, po_number text, supplier_po_number text, supplier text, verdict text,
              days_late integer, record_class text, access_class integer);
            CREATE TABLE biz.access_classes (
              id integer PRIMARY KEY,
              audience_keys text[] NOT NULL,
              rec_marks text[] NOT NULL,
              doc_marks text[] NOT NULL DEFAULT '{}',
              blocked boolean NOT NULL DEFAULT false);
            CREATE TABLE biz.sales_orders (
              handle text PRIMARY KEY, order_number text, customer_name text,
              order_date date NOT NULL, object_id text, excluded boolean DEFAULT false,
              access_class integer);
            CREATE TABLE biz.supplier_invoices (
              handle text PRIMARY KEY, invoice_number text, supplier_name text,
              invoice_date date NOT NULL, object_id text, excluded boolean DEFAULT false,
              access_class integer);
            CREATE TABLE biz.sharepoint_files (
              handle text PRIMARY KEY, name text, modified_at timestamptz NOT NULL,
              object_id text, audience_keys text[] NOT NULL DEFAULT '{}',
              rec_marks text[] DEFAULT ARRAY['[]']::text[],
              ai_ok boolean DEFAULT true, excluded boolean DEFAULT false,
              security_class text DEFAULT 'OPERATIONS');
        """)
        self.pg.execute(
            "INSERT INTO biz.access_classes VALUES "
            "(1, ARRAY['bc:orders'], ARRAY['[]'], '{}', false), "
            "(2, ARRAY['bc:ap'], ARRAY['[\"finance\"]'], '{}', false)"
        )
        self.pg.execute(
            "INSERT INTO biz.staff VALUES "
            "('buyer-1', 'buyer@plx.example', 'Buyer', 'Purchasing', 'Buyer'), "
            "('fin-1', 'fin@plx.example', 'Fin', 'Finance', 'Controller'), "
            "('it-1', 'it@plx.example', 'IT', 'IT', 'Software Engineer'), "
            "('leader-1', 'alex@plx.example', 'Alex', 'Executive', 'CEO')"
        )

    def test_department_scoping_people_exclusion_and_sharepoint_acl(self) -> None:
        now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=5)
        self.pg.execute("INSERT INTO ontology.people_excluded_objects VALUES ('obj-excl-so'), ('obj-excl-doc')")
        self.pg.execute(
            "INSERT INTO search.audience_units VALUES "
            "('sp:ops', 'shared', '{}'), "
            "('sp:fin', 'restricted', ARRAY['fin@plx.example'])"
        )
        # Create workflows for Buyer, Finance, IT Engineer, and Leader
        w_buyer_po = awf.create(
            self.pg, "buyer-1", name="PO late", instruction="Chase",
            trigger_kind="event", trigger={"event": "po_late"},
        )
        w_buyer_fin = awf.create(
            self.pg, "buyer-1", name="AP invoice", instruction="Review AP",
            trigger_kind="event", trigger={"event": "supplier_invoice_received"},
        )
        w_fin_inv = awf.create(
            self.pg, "fin-1", name="AP invoice", instruction="Review AP",
            trigger_kind="event", trigger={"event": "supplier_invoice_received"},
        )
        w_it_po = awf.create(
            self.pg, "it-1", name="IT PO", instruction="Peek",
            trigger_kind="event", trigger={"event": "po_late"},
        )
        w_leader_so = awf.create(
            self.pg, "leader-1", name="New SO", instruction="Review SO",
            trigger_kind="event", trigger={"event": "sales_order_created"},
        )
        w_buyer_sp = awf.create(
            self.pg, "buyer-1", name="SP docs", instruction="Summarize",
            trigger_kind="event", trigger={"event": "sharepoint_updated"},
        )

        # Late orders by the one late definition; the finance-marked one is outside ordinary staff's door
        self.pg.execute(
            "INSERT INTO biz.purchase_orders VALUES "
            "('po://1', 'PO-101', NULL, 'Croda', 'late', 0, 'real', 1), "
            "('po://fin', 'PO-102', NULL, 'Croda', 'late', 0, 'real', 2)"
        )
        today = now.date()
        self.pg.execute(
            "INSERT INTO biz.sales_orders VALUES "
            "('so://ok', 'SO-100', 'Acme', %s, 'obj-so-1', false, 1), "
            "('so://excl', 'SO-101', 'Hidden', %s, 'obj-excl-so', false, 1)",
            (today, today),
        )
        self.pg.execute(
            "INSERT INTO biz.supplier_invoices VALUES "
            "('ap://1', 'INV-901', 'Croda', %s, 'obj-ap-1', false, 2)",
            (today,),
        )
        self.pg.execute(
            "INSERT INTO biz.sharepoint_files VALUES "
            "('sp://shared', 'Ops Spec', %s, 'obj-doc-1', ARRAY['sp:ops'], ARRAY['[]'], true, false, 'OPERATIONS'), "
            "('sp://fin-secret', 'Payroll Bonus', %s, 'obj-doc-2', ARRAY['sp:fin'], ARRAY['[]'], true, false, 'FINANCE'), "
            "('sp://excl-doc', 'Excluded Doc', %s, 'obj-excl-doc', ARRAY['sp:ops'], ARRAY['[]'], true, false, 'OPERATIONS')",
            (now, now, now),
        )

        with mock.patch.dict(os.environ, {"PLX_FULL_READERS": "fin@plx.example"}):
            out = awf.tick(self.pg, now=now + dt.timedelta(seconds=5))

        # Expected fires under the real access_class door (assist_workflow_door):
        # active ordinary staff (buyer-1 and it-1) both see ordinary unmarked late orders,
        # while finance supplier_invoice_received stays withheld from ordinary staff (w_buyer_fin).
        # w_buyer_po (po://1), w_fin_inv (ap://1), w_it_po (po://1), w_leader_so (so://ok only), w_buyer_sp (sp://shared only)
        self.assertEqual(out["fired"], 5)
        self.assertEqual(len(awf.fold(awf.rows_of(self.pg, w_buyer_po))["runs"]), 1)
        self.assertEqual(awf.fold(awf.rows_of(self.pg, w_buyer_fin))["runs"], [])
        self.assertEqual(len(awf.fold(awf.rows_of(self.pg, w_fin_inv))["runs"]), 1)
        self.assertEqual(len(awf.fold(awf.rows_of(self.pg, w_it_po))["runs"]), 1)
        for wid in (w_buyer_po, w_it_po):
            run = awf.fold(awf.rows_of(self.pg, wid))["runs"][0]
            po_text = aj.fold(aj.rows_of(self.pg, run["job_id"]))["text"]
            self.assertIn("po://1", po_text)
            self.assertNotIn("po://fin", po_text)

        so_runs = awf.fold(awf.rows_of(self.pg, w_leader_so))["runs"]
        self.assertEqual(len(so_runs), 1)
        self.assertIn("so://ok", aj.fold(aj.rows_of(self.pg, so_runs[0]["job_id"]))["text"])

        sp_runs = awf.fold(awf.rows_of(self.pg, w_buyer_sp))["runs"]
        self.assertEqual(len(sp_runs), 1)
        sp_text = aj.fold(aj.rows_of(self.pg, sp_runs[0]["job_id"]))["text"]
        self.assertIn("sp://shared", sp_text)
        self.assertNotIn("sp://fin-secret", sp_text)
        self.assertNotIn("sp://excl-doc", sp_text)


if __name__ == "__main__":
    unittest.main()
