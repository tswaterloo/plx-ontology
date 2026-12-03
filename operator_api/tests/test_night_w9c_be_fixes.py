"""Focused unit tests for Wave 9C backend fixes:
1. P1-2: Find/Chooser PO lookup (5482 / PO 5482 / PO5482) + file search exclusion of
   /PLX Mission Control/ CI artifacts & bare UUID .png images.
2. P1-3: assist_doc_prep grounded_facts regex hygiene + read-time suppression of corrupt
   legacy prepared_documents containing [TBD or regex-garbage facts.
3. P1-4 + P2-7: Stacked Re:/FW: subject collapse, empty-body draft hygiene, and
   self-recipient / wrong-owner attribution guards across assist.matters and autopilot.sqlite.
4. P2-6: meeting_brief_door missing-concerns-column crash fix, GIN-indexed findings join,
   and _partial_meeting_brief_from_pg party title/note fix.

Evidence label: ``isolated-fixture``."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operating import assist_doc_prep as doc_prep
from operating import assist_matters as am
from operating import assist_plan_hygiene as aph
from operating import autopilot_engine as ae
from operating import autopilot_handlers as ah
from operating import autopilot_work as aw
from operating import meeting_brief_door as mbd
from operating import page_reads as pr
from operating import record_evidence as rev
from operator_api import assist_routes as ar
from operator_api import autopilot_area as aa
from operator_api import briefs as api_briefs
from operator_api import file_finder as ff


class FindPoLookupAndFileFilterTests(unittest.TestCase):
    def test_find_sql_matches_po_by_bare_number_spaced_and_supplier_po_number(self) -> None:
        self.assertIn("supplier_po_number", pr.FIND_SQL)
        self.assertIn("po_number", pr.FIND_SQL)
        # Verify against Postgres when available (or check exact SQL invariants).
        try:
            import psycopg
            from operating.tests import test_assist_matters as pg_base
            dsn = pg_base.dsn()
        except Exception:
            self.skipTest("local Postgres fixture unavailable")
        schema = "test_w9c_po_find"
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            conn.execute(f"CREATE SCHEMA {schema}")
            try:
                conn.execute(
                    f"CREATE TABLE {schema}.purchase_orders ("
                    "handle text, po_number text, supplier_po_number text, "
                    "vendor_number text, supplier text, status text, pilot boolean)"
                )
                conn.execute(
                    f"INSERT INTO {schema}.purchase_orders VALUES "
                    "('api://po/100414', 'PO100414', 'PO5482', 'V08880', 'Acme Containers', 'open', false), "
                    "('api://po/999', 'PO-1', NULL, 'V00001', 'Beta Supply', 'open', false)"
                )
                px, pp = pr._po_num()
                po_title = (
                    "CASE WHEN NULLIF(btrim(COALESCE(p.supplier_po_number, '')), '') IS NOT NULL "
                    "AND lower(btrim(p.supplier_po_number)) <> lower(btrim(COALESCE(p.po_number, ''))) "
                    "THEN COALESCE(p.po_number, p.supplier_po_number) || ' (' || btrim(p.supplier_po_number) || ')' "
                    "ELSE COALESCE(p.po_number, p.supplier_po_number) END"
                )
                sql = (
                    f"SELECT {po_title} AS title, {pr._rank(px, pp)} AS rank "
                    f"FROM {schema}.purchase_orders p, {pr._HEADS} "
                    f"WHERE ({pr._PO_NUM_QUERY} OR {pr._narrow(*pr._cols('p', 'purchase_orders'))})"
                )
                for q in ("5482", "PO 5482", "PO5482", "PO-5482", "100414", "PO 100414"):
                    with self.subTest(q=q):
                        rows = [
                            (t, r) for t, r in conn.execute(sql, {"q": q}).fetchall()
                            if r < 9
                        ]
                        self.assertEqual(rows, [("PO100414 (PO5482)", 0)])
                # Non-numeric prefix PO-1 still works without altering title
                po1 = [
                    (t, r) for t, r in conn.execute(sql, {"q": "PO-1"}).fetchall()
                    if r < 9
                ]
                self.assertEqual(po1, [("PO-1", 0)])
                # Unrelated SO-1 returns empty
                so1 = [
                    (t, r) for t, r in conn.execute(sql, {"q": "SO-1"}).fetchall()
                    if r < 9
                ]
                self.assertEqual(so1, [])
            finally:
                conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")

    def test_file_search_excludes_mission_control_ci_artifacts_and_uuid_pngs(self) -> None:
        ci_sp = ff.Candidate(
            kind=ff.SHAREPOINT,
            handle="sharepoint://d1/ci1@v1",
            name="20261121T152936Z-a77303ee-task-5482-summary.pdf",
            content_type="application/pdf",
            size=1024,
            at="2026-11-21T15:29:36Z",
            place="/PLX Mission Control/PRJ-CI-V2-demo/20261121T152936Z-a77303ee-task-5482-summary.pdf",
            digest=None,
        )
        uuid_img = ff.Candidate(
            kind=ff.MAIL,
            handle="graph-mail://m1/id1#attachment=1",
            name="ccd40fe4-5482-4a2b-9c1d-1234567890ab.png",
            content_type="image/png",
            size=8400,
            at="2026-11-21T10:00:00Z",
            place="mbx1",
            digest="abc",
        )
        good_po_pdf = ff.Candidate(
            kind=ff.SHAREPOINT,
            handle="sharepoint://d1/po5482@v1",
            name="PO5482_Acme_Containers.pdf",
            content_type="application/pdf",
            size=42000,
            at="2026-11-21T10:00:00Z",
            place="/Suppliers/Acme Containers/PO5482_Acme_Containers.pdf",
            digest=None,
        )
        good_coa_img = ff.Candidate(
            kind=ff.MAIL,
            handle="graph-mail://m1/id2#attachment=1",
            name="COA_Lot_26329A.png",
            content_type="image/png",
            size=55000,
            at="2026-11-21T10:00:00Z",
            place="mbx1",
            digest="def",
        )
        self.assertTrue(ff._is_internal_ci_artifact(ci_sp.name, ci_sp.place))
        self.assertTrue(rev.is_non_business_artifact(uuid_img.name, None))
        self.assertFalse(ff._is_business_candidate(ci_sp, set()))
        self.assertFalse(ff._is_business_candidate(uuid_img, set()))
        self.assertTrue(ff._is_business_candidate(good_po_pdf, set()))
        self.assertTrue(ff._is_business_candidate(good_coa_img, set()))


class AssistDocPrepAndLegacySuppressionTests(unittest.TestCase):
    def test_extract_grounded_facts_rejects_english_words_and_address_fax_garbage(self) -> None:
        noisy = (
            "POPE MOVES MONITOR MOVE MONDAY SOMEONE MODULE SOVEREIGN "
            "SOVEREIGNCONSULTING SORRY POLICY POST WORK INVOICE. "
            "66 Guided Court Ste 202 Toronto ON. Tel 9044 x102 Fax 2200 Ext 814 www.vendor.example. "
            "On 17 December and asks for 51 message and 7454 www. Net 60 days. 25 of each again. "
            "so 2026 plan looks fine."
        )
        facts = doc_prep.extract_grounded_facts({"title": "Quarterly Monitor Review"}, noisy)
        self.assertEqual(facts["order_refs"], [])
        self.assertEqual(facts["quantities"], [])

    def test_extract_grounded_facts_keeps_real_order_refs_and_unit_quantities(self) -> None:
        clean = (
            "Draft PO for 10,000 8oz bottles and 5,000 pump caps referencing PO 5482, "
            "PO100414, Batch BC-26329A, LOT-2026-01, INV-9001, SO-10421. "
            "Also 75 cases of DashWipes and Qty: 500 kg glycerin."
        )
        facts = doc_prep.extract_grounded_facts({"title": "PO Draft"}, clean)
        self.assertEqual(
            facts["order_refs"],
            ["PO-5482", "PO100414", "BATCH-BC-26329A", "LOT-2026-01", "INV-9001", "SO-10421"],
        )
        qty_pairs = {(q["quantity"], q["item"]) for q in facts["quantities"]}
        self.assertIn(("10,000", "8oz bottles"), qty_pairs)
        self.assertIn(("5,000", "pump caps"), qty_pairs)
        self.assertIn(("75", "cases of DashWipes"), qty_pairs)
        self.assertIn(("500", "kg glycerin"), qty_pairs)

    def test_read_time_hygiene_suppresses_corrupt_legacy_prepared_documents_and_keeps_clean(self) -> None:
        corrupt_tbd = {
            "artifact_id": "doc_bad1",
            "filename": "Q11_Monitor.pptx",
            "kind": "pptx",
            "grounded_facts": ["References: POPE, MOVES, MONITOR, MONDAY, SOMEONE"],
            "placeholders_needed": ["Revenue"],
        }
        corrupt_qty = {
            "artifact_id": "doc_bad2",
            "filename": "Application.docx",
            "kind": "docx",
            "grounded_facts": ["Requested quantity: 66 Guided Court Ste", "Requested quantity: 9044 x102 Fax"],
        }
        corrupt_slide_tbd = {
            "artifact_id": "doc_bad3",
            "filename": "Deck.pptx",
            "kind": "pptx",
            "slides": [{"title": "Context", "bullets": ["Figures: [TBD - confirm from BC/inventory]"]}],
        }
        clean_doc = {
            "file_id": "doc_clean1",
            "name": "Q4_Margin_Deck.pptx",
            "kind": "pptx",
            "summary": "Margin breakdown for Q4.",
            "grounded_facts": ["References: PO-5482, SO-10421", "Requested quantity: 500 kg glycerin"],
        }
        self.assertTrue(aph.is_corrupt_prepared_document(corrupt_tbd))
        self.assertTrue(aph.is_corrupt_prepared_document(corrupt_qty))
        self.assertTrue(aph.is_corrupt_prepared_document(corrupt_slide_tbd))
        self.assertFalse(aph.is_corrupt_prepared_document(clean_doc))

        plan = {"prepared_documents": [corrupt_tbd, corrupt_qty, corrupt_slide_tbd, clean_doc]}
        kept = am._prepared_documents_list(plan, None)
        self.assertEqual([d["file_id"] for d in kept], ["doc_clean1"])


class DraftSubjectEmptyBodyAndSelfRecipientTests(unittest.TestCase):
    def test_clean_draft_subject_collapses_stacked_re_and_fw_prefixes(self) -> None:
        stacked = "RE: " * 13 + "New Opportunity - Packaging"
        self.assertEqual(aph.clean_draft_subject(stacked), "Re: New Opportunity - Packaging")
        self.assertEqual(aph.clean_draft_subject("RE: RE: FW: Foo"), "Re: Foo")
        self.assertEqual(aph.clean_draft_subject("Re:Re: URGENT - Pay OL032"), "Re: URGENT - Pay OL032")
        self.assertEqual(aph.clean_draft_subject("FWD: Fw: Quote 44"), "Fwd: Quote 44")
        self.assertEqual(aph.clean_draft_subject("FWD: Quote 44", is_reply=True), "Re: Quote 44")
        self.assertEqual(aph.clean_draft_subject("Order 123", is_reply=True), "Re: Order 123")
        self.assertEqual(aph.clean_draft_subject("Order 123", is_reply=False), "Order 123")

    def test_write_time_reply_and_engine_collapse_subject_and_drop_empty_body(self) -> None:
        rep = ah._reply(
            {"subject": "RE: RE: FW: PO 5482", "sender": "vendor@outside.example", "object_id": "Email:m1"},
            ["Confirmed for Friday."],
        )
        self.assertEqual(rep["subject"], "Re: PO 5482")

        fake_people = SimpleNamespace(unavailable=None, is_excluded=lambda _a: False)
        work_empty = {
            "draft": {
                "channel": "mail",
                "to": [{"address": "vendor@outside.example"}],
                "subject": "RE: RE: RE: Empty Test",
                "body": "   \n  ",
                "in_reply_to": "Email:m1",
            },
        }
        with mock.patch("operating.assist.resolve_reply") as mock_resolve:
            out_empty = ae._recipients(work_empty, {"object_id": "Email:m1"}, "alex@ours.example", fake_people, {})
            self.assertNotIn("draft", out_empty)
            self.assertIn("empty_draft_body", out_empty.get("gaps") or [])
            mock_resolve.assert_not_called()

        work_ok = {
            "draft": {
                "channel": "mail",
                "to": [{"address": "vendor@outside.example"}],
                "subject": "RE: RE: FW: Status",
                "body": "We will ship tomorrow.",
                "in_reply_to": "Email:m1",
            },
        }
        resolved = SimpleNamespace(
            to=["vendor@outside.example"], cc=[], basis={"vendor@outside.example": "sender"},
            sources={"vendor@outside.example": "Email:m1"}, withheld=[], ask=[],
        )
        with mock.patch("operating.assist.resolve_reply", return_value=resolved):
            out_ok = ae._recipients(work_ok, {"object_id": "Email:m1"}, "alex@ours.example", fake_people, {})
            self.assertEqual(out_ok["draft"]["subject"], "Re: Status")

    def test_wrong_owner_self_addressed_draft_dropped_and_empty_body_never_reply(self) -> None:
        now = dt.datetime(2026, 12, 3, 10, 0, tzinfo=dt.timezone.utc)
        row = {
            "matter_id": "b7a8610980ccb4ab905298aa",
            "owner_person": "emp-alex",
            "kind": "promise",
            "subject_key": "t-1",
            "sources": {},
            "basis_at": now,
            "title": "You said: work on requested parts",
            "detail": "work on requested parts",
            "next_act": "reply",
            "due_at": None,
            "state": "open",
            "verified_at": now,
            "verify_note": "",
            "plan": {
                "acts": [{
                    "act": "reply",
                    "to": ["alex@ours.example", "jordan@ours.example"],
                    "body": "Hi Alex, working on the parts today. Thanks, Morgan",
                }],
                "prepared": {
                    "draft": {
                        "to": ["alex@ours.example", "jordan@ours.example"],
                        "body": "Hi Alex, working on the parts today. Thanks, Morgan",
                    },
                },
            },
            "plan_status": "drafted",
            "plan_reason": "",
            "audiences": [],
            "markings": [],
            "counterpart": "",
            "legacy_item_id": None,
            "handles": [],
            "source": "emails",
            "quote": "Will work on parts today",
            "sender": "morgan@ours.example",
            "subject": "RE: RE: RE: Parts Update",
            "tsender": None,
        }
        names = {"emp-alex": "Alex Mercer", "alex@ours.example": "Alex Mercer"}
        addresses = {"alex@ours.example": frozenset({"emp-alex"})}
        item = am.item_of(row, names=names, addresses=addresses, now=now)
        self.assertEqual(item["subject"], "Re: Parts Update")
        # Self-addressed wrong-owner draft must be dropped cleanly (not served as reply!)
        self.assertEqual(item["body"], "")
        self.assertNotEqual(item["kind"], "reply")
        self.assertNotIn("alex@ours.example", item["to"])

        # assist_routes._prepared must never serve kind="reply" with empty body
        prep_model = ar._prepared({**item, "kind": "reply", "body": "   "})
        self.assertNotEqual(prep_model.kind, "reply")
        self.assertEqual(prep_model.subject, "Re: Parts Update")

    def test_autopilot_area_strips_self_recipients_cleans_subject_and_drops_empty_reply(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="test-w9c-ap-"))
        qpath = tmp / "autopilot.sqlite"
        conn = sqlite3.connect(qpath)
        conn.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("CREATE TABLE items (item_id TEXT PRIMARY KEY, owner TEXT, state TEXT)")
        conn.commit()
        conn.close()

        class _FakeBackend(aa.AutopilotAreaMixin):
            def _apa_state(self):
                return tmp

            def _ap_queue_path(self):
                return qpath

            def _apa_me(self, reader):
                return {"emp-alex", "alex@ours.example"}

            def _apa_pools(self, reader):
                return ()

            def _apa_is_owner(self, reader):
                return False

            def _apa_capture_root(self):
                return None

            def _apa_used(self, reader, item, cache):
                return None

            def _ap_visible(self, reader, also=(), pools=()):
                return [
                    {
                        "item_id": "ap_stacked_subj",
                        "owner": "emp-alex",
                        "mine": True,
                        "autopilot": "assistant",
                        "title": "Follow up",
                        "created_at": "2026-12-03T09:00:00Z",
                        "body": {
                            "happened": {"channel": "mail", "sender": "vendor@outside.example", "subject": "RE: RE: FW: Order"},
                            "prepared": {
                                "draft": {
                                    "channel": "mail",
                                    "to": [{"address": "alex@ours.example"}, {"address": "vendor@outside.example"}],
                                    "cc": [{"address": "alex@ours.example"}, {"address": "colleague@ours.example"}],
                                    "subject": "RE: RE: RE: FW: Order 5482",
                                    "body": "Thanks, confirmed.",
                                },
                            },
                        },
                    },
                    {
                        "item_id": "ap_empty_body_no_call",
                        "owner": "emp-alex",
                        "mine": True,
                        "autopilot": "assistant",
                        "title": "Empty draft",
                        "created_at": "2026-12-03T08:00:00Z",
                        "body": {
                            "happened": {"channel": "mail", "sender": "vendor@outside.example", "subject": "Empty"},
                            "prepared": {
                                "draft": {
                                    "channel": "mail",
                                    "to": [{"address": "vendor@outside.example"}],
                                    "subject": "Re: Empty",
                                    "body": "   ",
                                },
                            },
                        },
                    },
                    {
                        "item_id": "ap_your_call_ok",
                        "owner": "emp-alex",
                        "mine": True,
                        "autopilot": "assistant",
                        "title": "Decision",
                        "created_at": "2026-12-03T07:00:00Z",
                        "body": {
                            "happened": {"channel": "mail", "sender": "vendor@outside.example", "subject": "RE: RE: Ship now?"},
                            "prepared": {
                                "draft": {
                                    "channel": "mail",
                                    "to": [{"address": "vendor@outside.example"}],
                                    "subject": "RE: RE: Ship now?",
                                    "body": "",
                                },
                                "your_call": {
                                    "ask": "Ship today or hold?",
                                    "options": [{"label": "Ship today", "reply": "Please ship today."}],
                                },
                            },
                        },
                    },
                ]

        reader = SimpleNamespace(email="alex@ours.example", session=SimpleNamespace(identities=["alex@ours.example"]))
        res = _FakeBackend()._prepared_read(reader)
        by_id = {i.item_id: i for i in res.items}
        self.assertIn("ap_stacked_subj", by_id)
        self.assertEqual(by_id["ap_stacked_subj"].subject, "Re: Order 5482")
        self.assertEqual(by_id["ap_stacked_subj"].to, ["vendor@outside.example"])
        self.assertEqual(by_id["ap_stacked_subj"].cc, ["colleague@ours.example"])
        # Empty-body draft with no your_call must be dropped completely
        self.assertNotIn("ap_empty_body_no_call", by_id)
        # Valid your_call card with empty draft body is kept as kind="your_call" (never "reply")
        self.assertIn("ap_your_call_ok", by_id)
        self.assertEqual(by_id["ap_your_call_ok"].kind, "your_call")
        self.assertEqual(by_id["ap_your_call_ok"].subject, "Re: Ship now?")


class MeetingBriefDoorAndFallbackTests(unittest.TestCase):
    def test_read_business_phase_handles_alerts_view_without_concerns_column(self) -> None:
        executed: list[str] = []

        class _FakeCursor:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _FakePg:
            def execute(self, sql, params=None):
                executed.append(sql)
                if "FROM pg_class c JOIN pg_namespace" in sql:
                    return _FakeCursor([("customers",), ("alerts",)])
                if "FROM pg_attribute a" in sql:
                    # Simulate real biz_page.alerts lacking the 'concerns' column
                    return _FakeCursor([])
                if "FROM customers WHERE" in sql:
                    return _FakeCursor([("bc://cust/1", "Northstar Soaps", None)])
                if "FROM alerts" in sql:
                    if "lower(concerns)" in sql or "since, concerns," in sql:
                        raise RuntimeError('column "concerns" does not exist')
                    return _FakeCursor([
                        ("so_late", "late_order", "sales_orders", "bc://cust/1", "t", "Order late", "2026-12-01", None, 1),
                    ])
                return _FakeCursor([])

        comms_data = {
            "customers": ["bc://cust/1"],
            "suppliers": [],
            "records": [],
            "all_addrs": [],
            "counterparty_addrs": [],
        }
        biz_data = mbd._read_business_phase(
            _FakePg(), "biz_page", "Customer", "bc://cust/1", comms_data, has_finance=False,
        )
        self.assertEqual(biz_data["customers"][0]["name"], "Northstar Soaps")
        self.assertEqual(len(biz_data["alerts"]), 1)
        self.assertIsNone(biz_data["alerts"][0]["concerns"])
        self.assertFalse(any("lower(concerns)" in q for q in executed))

    def test_findings_query_uses_gin_contains_operator(self) -> None:
        src = Path(mbd.__file__).read_text(encoding="utf-8")
        self.assertIn("f.handles @> ARRAY[e.handle]", src)
        self.assertIn("f.handles @> ARRAY[t.handle]", src)
        self.assertNotIn("e.handle = ANY(f.handles)", src)

    def test_partial_brief_from_pg_resolves_customer_name_instead_of_generic_type(self) -> None:
        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                return SimpleNamespace(fetchone=lambda: ("Northstar Soaps",))

        class _FakePool:
            def connection(self):
                return _FakeConn()

        class _FakeBackend(api_briefs.BriefsMixin):
            doors = SimpleNamespace(
                get=lambda _r: (SimpleNamespace(grant="fake-grant"), "postgresql:///fake", {"plx.reader_audience": "[]"}),
            )

        with (
            mock.patch("operating.page_reads.pool_for", return_value=_FakePool()),
            mock.patch.object(mbd, "_resolve_subject_handle", return_value="bc://cust/1"),
            mock.patch("operating.ontology_tools_sql.Door", lambda g: g),
            mock.patch(
                "operating.ontology_tools_sql.scoped_read",
                side_effect=lambda pg, door, fn, *a, **kw: fn(pg),
            ),
        ):
            raw = _FakeBackend()._partial_meeting_brief_from_pg(
                SimpleNamespace(key="r1"), "Customer", 'Customer:bc.customers:{"id":"1"}',
            )
        self.assertIsNotNone(raw)
        self.assertEqual(raw["title"], "Northstar Soaps")
        self.assertEqual(raw["subject"]["label"], "Northstar Soaps")
        self.assertEqual(raw["sections"][0]["title"], "Account context")
        self.assertNotIn("calendar event details", raw["sections"][0]["note"])


if __name__ == "__main__":
    unittest.main()
