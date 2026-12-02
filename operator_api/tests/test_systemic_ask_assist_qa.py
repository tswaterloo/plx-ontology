"""Permanent Automated Systemic Ask + Assist QA Gate.

Fast (<2 s), zero-network, zero-live-PG regression suite enforcing core systemic
invariants across Ask, Assist, and Autopilot so recurring failure classes can never
regress:

1.  Deterministic anti-punt cover gate (Ask + Assist shared patterns, resilient to LLM fail).
2.  Email ``plx.open`` exposes captured attachments with short ``ref``s (ACL-gated).
3.  Multi-sheet workbook ``plx.open`` sheet index, ``near`` jump, ``read_document_hint``,
    and ``plx.read_document`` short-ref expansion + Assist session binding.
4.  Empty captured image attachment ``plx.open`` emits ``image_ocr_hint`` for local OCR.
5.  ``document_marks`` uses ``SELECT DISTINCT`` + atomic disk cache round-trip & drop.
6.  Indexed ``unnest(...handles)`` SQL in ``assist_readings.prune``, ``assist_matters``,
    and ``assist_waits`` (zero ``= ANY(handles)`` full-table spills).
7.  Canonical ERP precedence (``bc`` > ``portal`` > ``sage`` > ``filemaker``), >5% legacy
    variance tracking, FX source+date validation, and 6-role document classification.
8.  Assist prompts, deterministic anti-punt & FX checks, org template lookup
    (``doc-style/templates.json``), and canonical BC reconciliation in ``assist_doc_prep``.
9.  Exact-match record link safety (never fuzzy-links unrelated party on missing scope/code).
10. Source link resolution across Outlook, SharePoint, OneDrive, Teams, Calendar, and BC
    with strict fail-closed rejection of unsafe URLs.
11. Live-ops hygiene gate: zero blank ``Prepared for you: `` dead cards, zero systemd/ops
    or Power Automate bot spam, zero model self-noop cards, and zero blocked MC
    ``job_approval`` PR merge cards leaking into Home/Needs You or Assist.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import itertools
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import types
import unittest
from unittest import mock

from operating import agent_session as ags
from operating import assist_doc_prep as doc_prep
from operating import assist_job as aj
from operating import assist_matters as am
from operating import assist_prepared as aprep
from operating import assist_readings as ar
from operating import assist_waits as aw
from operating import autopilot as ap
from operating import autopilot_agent as aag
from operating import canonical_truth as ct
from operating import doc_style as ds
from operating import ontology_tools_identity as oti
from operating import ontology_tools_search as ots
from operating import open_refs
from operating.ontology_tools_sql import SqlTool
from operating.search import document_marks as dm
from operator_api import ask_cover as ac
from operator_api import assist_routes
from operator_api import autopilot_context as apc
from operator_api import home_needs
from operator_api import source_links


class Invariant01AntiPuntGateTests(unittest.TestCase):
    """Invariant 1: anti-punt gate catches every lazy phrasing even if cover LLM fails."""

    def test_catches_all_lazy_punt_phrasings_in_ask_and_shared_helper(self) -> None:
        punts = [
            "The brokerage fee is likely in the attached PDFs, which I didn't open.",
            "Her reply included an attachment I haven't opened yet.",
            "Alternatively, I can open the invoice PDFs and pull the total.",
            "I couldn't verify tier 2 pricing. Please send me that workbook so I can check.",
            "I did not open the attached BOLs during this pass.",
            "Only titles and links are in the records for these files.",
            "Estimated cost without opening the attached spreadsheet.",
        ]
        for text in punts:
            with self.subTest(text=text):
                self.assertTrue(ct.find_punt_phrases(text), text)
                flags = ac.punt_flags(text)
                self.assertEqual(len(flags), 1, text)
                self.assertEqual(flags[0]["kind"], "A")
                needs, reason = ac.needs_sync_check(text, [])
                self.assertTrue(needs, text)
                self.assertEqual(reason, "unopened_files_punt")

    def test_cover_check_enforces_punt_flags_when_llm_empty_or_none(self) -> None:
        draft = "Matched 3 shipments. Breakdown is in the attached PDFs, which I didn't open."
        got_empty = ac.check(object(), "q?", draft, [], call=lambda _p: '{"flags": []}')
        self.assertEqual(got_empty.status, "checked")
        self.assertEqual(len(got_empty.flags), 1)
        got_none = ac.check(object(), "q?", draft, [], call=lambda _p: None)
        self.assertEqual(got_none.status, "checked")
        self.assertEqual(len(got_none.flags), 1)

    def test_no_false_positives_on_actually_opened_files(self) -> None:
        clean = (
            "Opened the two broker invoice PDFs attached to the 5 May email. "
            "Brokerage totaled 412.50 CAD across shipment SH-1002 and SH-1004."
        )
        self.assertEqual(ct.find_punt_phrases(clean), [])
        self.assertEqual(ac.punt_flags(clean), [])


class Invariant02EmailAttachmentsAclAndRefsTests(unittest.TestCase):
    """Invariant 2: plx.open on emails exposes captured attachments with short refs (ACL-gated)."""

    def test_mail_attachments_queries_guarded_view_and_mints_short_refs(self) -> None:
        class _Cur:
            def __init__(self, rows: list[tuple]) -> None:
                self._rows = rows

            def fetchone(self) -> tuple:
                return self._rows[0]

            def fetchall(self) -> list[tuple]:
                return self._rows

        class _Pg:
            def __init__(self) -> None:
                self.sqls: list[str] = []

            def execute(self, sql: str, params=None):  # noqa: ANN001, ANN201
                self.sqls.append(sql)
                if "to_regclass" in sql:
                    return _Cur([("biz_reader_a.attachments",)])
                return _Cur([
                    ("graph-mail://mbx-1/msg-9@v1#attachment=a1&sha256=" + "d" * 64,
                     "Broker_Invoice.pdf", "pdf", "application/pdf", 42000),
                ])

        pg = _Pg()
        view = SqlTool.__new__(SqlTool)
        atts, trunc = view._mail_attachments(pg, "biz_reader_a", "graph-mail://mbx-1/msg-9@v1")
        self.assertFalse(trunc)
        self.assertEqual(len(atts), 1)
        self.assertIn("biz_reader_a.attachments", pg.sqls[1])
        self.assertNotIn("ontology.objects", pg.sqls[1])

        refs = open_refs.Refs()
        tagged = refs.opened({
            "citation": "graph-mail://mbx-1/msg-9@v1",
            "attachments": [{"citation": atts[0]["citation"], "name": atts[0]["name"]}],
        })
        att_ref = tagged["attachments"][0]["ref"]
        self.assertTrue(open_refs.is_ref(att_ref))
        self.assertEqual(refs.resolve(att_ref), atts[0]["citation"])


class Invariant03WorkbookSheetsNearAndReadDocTests(unittest.TestCase):
    """Invariant 3: multi-sheet workbook index, near jump, read_document_hint & Assist binding."""

    def test_workbook_index_near_jump_and_short_ref_expansion(self) -> None:
        self.assertIn("plx.read_document", ags.OPEN_REF_TOOLS)
        sp = "sharepoint://drv-9/tier-pricing-workbook-0123456789abcdef@v4"
        ref = open_refs.short(sp)
        refs: dict[str, str] = {}
        open_refs.learn(json.dumps({"citation": sp, "ref": ref}, separators=(",", ":")), refs)
        expanded = open_refs.expand({"citation": ref, "sheet": "Tier Pricing", "table": True}, refs)
        self.assertEqual(expanded["citation"], sp)

        def fake_read(args: dict) -> dict:
            if args.get("find") == "[Sheet:":
                return {
                    "matches": {
                        "hits": [
                            {"offset": 0, "text": {"untrusted_text": "[Sheet: Summary]"}},
                            {"offset": 18200, "text": {"untrusted_text": "[Sheet: Tier Pricing]"}},
                        ]
                    }
                }
            if (args.get("find") or "").lower() == "tier pricing":
                return {"matches": {"hits": [{"offset": 18200, "text": {"untrusted_text": "[Sheet: Tier Pricing]"}}]}}
            off = args.get("text_offset", 0)
            return {
                "citation": sp,
                "content": {"untrusted_text": "[Sheet: Summary]\nRow 1", "truncated": True},
                "text_window": {"offset": off, "chars": 22, "total_chars": 32000, "next_offset": 20000},
            }

        got = ots.open_one(fake_read, {"citation": sp, "near": "Tier Pricing"})
        self.assertTrue(got.get("near_found"))
        self.assertEqual(got["text_window"]["offset"], 18000)
        self.assertEqual(
            got.get("sheets"),
            [{"name": "Summary", "offset": 0}, {"name": "Tier Pricing", "offset": 18200}],
        )
        self.assertIn("plx.read_document", got.get("read_document_hint", ""))

    def test_assist_session_binds_acl_gated_read_document_tool(self) -> None:
        calls: list[tuple[str, dict]] = []

        class _DeniedHost:
            def call(self, name: str, args: dict) -> dict:
                calls.append((name, dict(args)))
                return {"error": {"code": "forbidden"}}

        with tempfile.TemporaryDirectory() as tmp:
            tool = apc._session_read_document_tool(Path(tmp), _DeniedHost(), "alex@acme.example")
            self.assertEqual(tool.spec["name"], "plx.read_document")
            res = tool.call({"citation": "sharepoint://drv-1/item-1@v1"})
            self.assertIn("error", res)
            # Fail-closed: never reads bytes without host ACL + people-exclusion approval.
            self.assertTrue(
                any(n == "plx.open" for n, _ in calls)
                or res["error"]["code"] in ("not_readable", "not_ready", "egress_withheld"),
                res,
            )


class Invariant04ImageOcrHintTests(unittest.TestCase):
    """Invariant 4: plx.open on empty captured image attachment emits image_ocr_hint."""

    def test_empty_captured_image_emits_ocr_hint(self) -> None:
        att = "graph-mail://mbx-2/msg-4@v1#attachment=img1&sha256=" + ("e" * 64)
        got = ots.open_one(
            lambda _a: {
                "citation": att,
                "fields": {"name": "label-photo.png", "content_type": "image/png"},
                "content": {"untrusted_text": ""},
                "gaps": [{"reason": "unsupported"}],
            },
            {"citation": att},
        )
        self.assertIn("plx.read_document", got.get("image_ocr_hint", ""))
        self.assertIn("local OCR", got.get("image_ocr_hint", ""))


class Invariant05DocumentMarksSpeedTests(unittest.TestCase):
    """Invariant 5: document_marks uses SELECT DISTINCT + atomic disk cache."""

    def test_distinct_sql_and_atomic_disk_cache_round_trip(self) -> None:
        self.assertIn("SELECT DISTINCT", dm.MARKED_SQL)
        with tempfile.TemporaryDirectory() as tmp:
            dsn = "postgresql://unit-qa-host/testdb"
            with mock.patch.dict(os.environ, {"PLX_DOC_MARKS_CACHE": "1", "PLX_DOC_MARKS_CACHE_DIR": tmp}):
                sample = (
                    {"SharePointFile:x1": frozenset({"restricted"})},
                    {"sharepoint://drv/x1": frozenset({"restricted"})},
                )
                dm._write_disk_cache(dsn, sample)
                self.assertEqual(dm._read_disk_cache(dsn), sample)
                dm._drop_disk_cache(dsn)
                self.assertIsNone(dm._read_disk_cache(dsn))


class Invariant06IndexedAssistHandlesSqlTests(unittest.TestCase):
    """Invariant 6: Assist SQL uses indexed unnest(...handles) joins instead of = ANY(handles)."""

    def test_assist_readings_prune_uses_lateral_unnest(self) -> None:
        executed: list[str] = []

        class _Cur:
            rowcount = 0

            def fetchone(self):  # noqa: ANN201
                return ("biz.emails",)

        class _Pg:
            def execute(self, sql: str, params=None):  # noqa: ANN001, ANN201
                executed.append(sql)
                return _Cur()

        ar.prune(_Pg(), "biz", 1)
        deletes = [s for s in executed if s.startswith("DELETE FROM")]
        self.assertEqual(len(deletes), len(ar.SOURCES))
        for sql in deletes:
            self.assertIn("CROSS JOIN LATERAL unnest(r.handles)", sql)
            self.assertNotIn("= ANY(f.handles)", sql)

    def test_assist_matters_and_waits_avoid_any_handles_spills(self) -> None:
        sql_blocks = {
            "matters._noise_readings_sql": am._noise_readings_sql(),
            "matters._open_for_noise_sql": am._open_for_noise_sql(),
            "matters._backfill_teams_sql": am._backfill_teams_sql(),
            "matters._conversations_sql": am._conversations_sql(),
            "waits._candidates_sql": aw._candidates_sql(),
        }
        for name, sql in sql_blocks.items():
            with self.subTest(query=name):
                self.assertIn("unnest(", sql, name)
                self.assertNotIn("e.handle = ANY(", sql, name)
                self.assertNotIn("t.handle = ANY(", sql, name)
                self.assertNotIn("tm.handle = ANY(", sql, name)


class Invariant07CanonicalErpFxAndDocRolesTests(unittest.TestCase):
    """Invariant 7: BC > Portal > Sage > FileMaker determinism, >5% variance, FX & doc roles."""

    def test_erp_precedence_is_order_independent_and_flags_material_variance(self) -> None:
        rows = [
            {"source_system": "filemaker", "sku": "ITEM-100", "unit_cost": "10.00", "currency": "CAD"},
            {"source_system": "sage", "sku": "ITEM-100", "unit_cost": "10.30", "currency": "CAD"},
            {"source_system": "bc", "sku": "ITEM-100", "unit_cost": "10.00", "currency": "CAD"},
            {"source_system": "portal", "sku": "ITEM-100", "unit_cost": "11.20", "currency": "CAD"},
        ]
        # Every permutation must yield the exact same canonical BC choice and variance list.
        baseline = None
        for perm in itertools.permutations(rows):
            got = ct.pick_canonical_metric(perm, "unit_cost")
            self.assertEqual(got.source_system, "bc")
            self.assertEqual(got.value, Decimal("10.00"))
            self.assertFalse(got.is_legacy_fallback)
            var_systems = [v.source_system for v in got.variances]
            # Portal (+12%) > 5% is flagged; Sage (+3%) <= 5% and FileMaker (0%) are not.
            self.assertEqual(var_systems, ["portal"])
            if baseline is None:
                baseline = got.as_dict()
            else:
                self.assertEqual(got.as_dict(), baseline)

    def test_reconcile_product_records_flags_filemaker_variance_against_bc(self) -> None:
        merged = ct.reconcile_product_records([
            {"source_system": "filemaker", "sku": "SKU-9", "name": "Widget", "unit_cost": "14.50", "unit_price": "25.00"},
            {"source_system": "bc", "sku": "SKU-9", "name": "Widget", "unit_cost": "12.00", "unit_price": "25.00"},
        ])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["canonical_source"], "bc")
        self.assertEqual(merged[0]["unit_cost"], "12.00")
        self.assertTrue(merged[0].get("legacy_variances"))
        self.assertIn("filemaker", merged[0].get("erp_note", ""))

    def test_fx_extraction_validation_and_unattributed_assumption_detection(self) -> None:
        rates = ct.extract_fx_rates(
            "Converted at 1 USD = 1.3850 CAD per Business Central invoice INV-900 on 2026-11-20."
        )
        self.assertEqual(len(rates), 1)
        self.assertEqual((rates[0].from_currency, rates[0].to_currency, rates[0].rate), ("USD", "CAD", Decimal("1.3850")))
        self.assertEqual(rates[0].as_of_date, dt.date(2026, 11, 20))

        ok = ct.validate_fx_assumption(
            "1.3850", from_currency="USD", to_currency="CAD",
            source="BC invoice INV-900", as_of_date="2026-11-20", reference_date="2026-12-01",
        )
        self.assertTrue(ok.valid)

        unattr = ct.validate_fx_assumption("1.35", from_currency="USD", to_currency="CAD")
        self.assertFalse(unattr.valid)
        self.assertTrue(unattr.unattributed)

        stale = ct.validate_fx_assumption(
            "1.35", from_currency="USD", to_currency="CAD",
            source="Old sheet", as_of_date="2026-08-01", reference_date="2026-12-01",
        )
        self.assertFalse(stale.valid)
        self.assertTrue(stale.stale)

        self.assertTrue(ct.find_unattributed_fx_assumptions("Landed cost is $14.20 assuming 1.36 USD/CAD."))
        self.assertEqual(
            ct.find_unattributed_fx_assumptions("Converted using BC invoice rate 1.3850 on 2026-11-20."),
            [],
        )

    def test_document_role_classification_covers_all_six_canonical_roles(self) -> None:
        cases = [
            ("2026_Customer_Pricing_Tier_Sheet.xlsx", "MOQ 500 units Tier 1 unit price $4.50", "pricing_tier_sheet"),
            ("Surfactant_SDS_Rev4.pdf", "Section 3 Composition / Information on Ingredients CAS No 123-45-6", "sds_ingredient"),
            ("Customs_Brokerage_Invoice_4421.pdf", "Customs brokerage and duty charges HS code", "broker_freight_invoice"),
            ("Signed_BOL_POD_8812.pdf", "Bill of Lading Shipper Consignee Received in good order", "bol_pod"),
            ("Lot_2601_COA.pdf", "Certificate of Analysis Batch No 2601 pH 6.2 Viscosity pass", "coa"),
            ("Customer_Quote_Template_2026.docx", "Quotation Number QT-100 Valid Until FOB Plant", "quote_template"),
        ]
        for name, text, want in cases:
            with self.subTest(role=want):
                got = ct.classify_document_role(name, text=text)
                self.assertEqual(got.role, want)
                self.assertIn(got.role, ct.DOCUMENT_ROLES)


class Invariant08AssistAntiPuntAndDocPrepTests(unittest.TestCase):
    """Invariant 8: Assist prompts/checks forbid punting & wire templates + BC precedence."""

    def test_assist_prompts_forbid_punting_and_require_read_document_and_bc_fx_rules(self) -> None:
        for label, prompt in (
            ("assist_job.PLAN_TASK", aj.PLAN_TASK),
            ("assist_job.PIECE_TASK", aj.PIECE_TASK),
            ("assist_prepared.LEAD", aprep.LEAD),
            ("autopilot_agent.READS", aag.READS),
        ):
            with self.subTest(prompt=label):
                self.assertIn("plx.read_document", prompt)
                self.assertIn("Business Central", prompt)
                self.assertIn("FX", prompt)
                self.assertIn("attachments", prompt)

    def test_assist_job_detects_plan_and_piece_punts_and_unattributed_fx(self) -> None:
        bad_plan = {
            "summary": "Review shipment costs (attached PDFs which I didn't open).",
            "pieces": [{"title": "Check", "instruction": "Please send me that workbook.", "records": []}],
            "found": "", "not_found": "", "nothing": "",
        }
        self.assertEqual(len(aj.detect_plan_punts(bad_plan)), 2)

        bad_piece = aag.Decision(
            summary="Drafted customer reply assuming 1.35 USD/CAD.",
            reply="I haven't opened the attached invoice PDF yet.",
            proposals=[{
                "tool": "plx.prepare_write",
                "arguments": {"system": "mail", "operation": "send_email",
                              "change": {"body": "Please send me that PDF so I can check."}},
            }],
        )
        self.assertGreaterEqual(len(aj.detect_piece_punts(bad_piece)), 2)
        self.assertTrue(aj.detect_piece_unattributed_fx(bad_piece))

    def test_assist_doc_prep_connects_org_templates_and_canonical_bc_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            style_dir = state / "doc-style"
            style_dir.mkdir(parents=True)
            template = {
                "id": "tpl-quote-cad-1",
                "author": "alex",
                "kind": "quote",
                "support": 2,
                "members": ["doc-1", "doc-2"],
                "exemplar": {"digest": "abc123", "ext": "docx", "sent": "2026-11-01T00:00:00Z"},
                "units": [],
                "conventions": {"currency_code": "CAD"},
                "terms": ["FOB Origin", "Net 30 days"],
                "signoff": ["Best regards,", "Alex"],
            }
            ds.save(style_dir / "templates.json", [template], "2026-11-01T00:00:00Z")

            spec = doc_prep.build_document_spec(
                {"act": "prepare_document", "document": {"kind": "docx", "title": "Customer Quote Acme", "about": "Draft quote for Acme"}},
                matter={"counterpart": "Acme Corp", "owner_person": "alex"},
                grounded_records=[
                    {"source_system": "filemaker", "sku": "W-100", "item": "Widget 100", "quantity": 500, "unit_price": "9.00"},
                    {"source_system": "bc", "sku": "W-100", "item": "Widget 100", "quantity": 500, "unit_price": "10.00", "extended_total": "5000.00"},
                ],
                state_dir=state,
            )
            self.assertEqual(spec["org_template"]["template_id"], "tpl-quote-cad-1")
            self.assertIn("Currency (org template): CAD", spec["content"])
            self.assertIn("Standard term: FOB Origin", spec["content"])
            # Canonical BC unit price (10.00) wins over FileMaker (9.00), with variance recorded.
            self.assertIn("| 1 | Widget 100 | 500 | 10.00 | 5000.00 |", spec["content"])
            self.assertTrue(spec.get("erp_variances"))
            self.assertEqual(spec["erp_variances"][0]["source_system"], "filemaker")


class Invariant09ExactMatchLinkSafetyTests(unittest.TestCase):
    """Invariant 9: exact-match record link safety never fuzzy-links unrelated parties."""

    def test_scoped_identifier_never_exact_without_party_scope(self) -> None:
        class _FakeGrammar:
            def kind_spec(self, kind: str) -> dict:
                if kind == "customer_po":
                    return {"identity_scope": "customer"}
                return {}

            def exact_compare(self, kind, stored, asked) -> bool:  # noqa: ANN001
                return str(stored).strip() == str(asked).strip()

        g = _FakeGrammar()
        # Same PO number on an unrelated customer without scope must NEVER count as exact.
        self.assertFalse(oti.exact_match("customer_po", "PO-1001", "PO-1001", g, scoped=False))
        # With verified scope and literal match, exact_match succeeds.
        self.assertTrue(oti.exact_match("customer_po", "PO-1001", "PO-1001", g, scoped=True))
        # Missing/mismatched code never fuzzy-matches.
        self.assertFalse(oti.exact_match("po_number", "PO-1002", "PO-1001", g, scoped=False))
        self.assertFalse(oti.exact_match("po_number", "PO-1001", "", g, scoped=False))


class Invariant10SourceLinksSafetyTests(unittest.TestCase):
    """Invariant 10: source links resolve Outlook, SharePoint, Teams, Calendar, BC safely."""

    def test_resolves_all_supported_systems_and_rejects_unsafe_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "mail-capture").mkdir()
            with sqlite3.connect(state / "mail-capture" / "capture.db") as c:
                c.execute("CREATE TABLE messages (version_id INTEGER PRIMARY KEY, l1_handle TEXT, mailbox_id TEXT, message_id TEXT, record TEXT, superseded_at TEXT)")
                c.execute("INSERT INTO messages VALUES (1, ?, 'mbx-1', 'M1', ?, NULL)",
                          ("graph-mail://mbx-1/M1@v1", json.dumps({"original_url": "https://outlook.office365.com/owa/?ItemID=M1"})))
            (state / "sharepoint-capture").mkdir()
            with sqlite3.connect(state / "sharepoint-capture" / "capture.db") as c:
                c.execute("CREATE TABLE items (version_id INTEGER PRIMARY KEY, l1_handle TEXT, drive_id TEXT, item_id TEXT, record TEXT, superseded_at TEXT)")
                c.execute("INSERT INTO items VALUES (1, ?, 'd1', 'i1', ?, NULL)",
                          ("sharepoint://d1/i1@e1", json.dumps({"original_url": "https://acme.sharepoint.com/sites/Ops/File.pdf"})))
            (state / "teams-capture").mkdir()
            with sqlite3.connect(state / "teams-capture" / "capture.db") as c:
                c.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, payload TEXT, superseded_at TEXT)")
                c.execute("INSERT INTO versions VALUES (1, 'teams_chat', '19%3Ach1%40thread.v2/100', ?, NULL)",
                          (json.dumps({"row": {"original_url": "https://teams.microsoft.com/l/message/19%3Ach1/100"}}),))
            (state / "meetings-capture").mkdir()
            with sqlite3.connect(state / "meetings-capture" / "capture.db") as c:
                c.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, payload TEXT, superseded_at TEXT)")
                c.execute("INSERT INTO versions VALUES (1, 'calendar_event', 'mbx-1/EV1', ?, NULL)",
                          (json.dumps({"row": {"web_link": "https://outlook.office365.com/owa/?itemid=EV1"}}),))

            from operating import alert_playbooks as apb
            bc_comp_spec = ((apb.load_links().get("systems") or {}).get("bc") or {}).get("company") or {}
            bc_names = apb._company_names(str(bc_comp_spec.get("names_file") or ""))
            bc_env = next(iter(bc_names), "production")
            bc_company_id = next(iter(bc_names.get(bc_env) or {}), "00000000-0000-4000-8000-000000000001")
            mail_h = "graph-mail://mbx-1/M1@v1"
            att_h = mail_h + "#attachment=a1&sha256=" + ("f" * 64)
            sp_h = "sharepoint://d1/i1@e1"
            tm_h = "teams-chat://19:ch1@thread.v2/100@100"
            cal_h = "calendar-event://mbx-1/EV1@c1"
            bc_h = f"bc://{bc_env}/{bc_company_id}/purchaseOrders/uuid-9"

            got = source_links.resolve_external_links_batch(
                [
                    {"handle": mail_h},
                    {"handle": att_h},
                    {"handle": sp_h},
                    {"handle": tm_h},
                    {"handle": cal_h},
                    {"handle": bc_h, "number": "PO900101"},
                    {"handle": "http://insecure.example/x", "fields": {"external_url": "http://insecure.example/x"}},
                    {"handle": "javascript:alert(1)", "fields": {"external_url": "javascript:alert(1)"}},
                ],
                state_dir=state,
                environ={"PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production?company=Default"},
            )
            self.assertEqual(got[mail_h][1], "Open in Outlook")
            self.assertEqual(got[att_h][1], "Open in Outlook")
            self.assertEqual(got[sp_h][1], "Open in SharePoint")
            self.assertEqual(got[tm_h][1], "Open in Teams")
            self.assertEqual(got[cal_h][1], "Open in Outlook Calendar")
            self.assertEqual(got[bc_h][1], "Open in Business Central")
            for url, _label in got.values():
                self.assertTrue(url.startswith("https://"), url)
            self.assertNotIn("http://insecure.example/x", got)
            self.assertNotIn("javascript:alert(1)", got)


class Invariant11LiveAssistAndNeedsYouHygieneTests(unittest.TestCase):
    """Invariant 11: zero blank Prepared titles, zero ops/Power Automate bot spam, zero blocked MC PR approvals."""

    def test_automated_ops_systemd_and_power_automate_alerts_are_filtered(self) -> None:
        noise_cases = [
            {"sender": "ops@acme.example", "subject": "ALERT: plx-assist-readings-fresh.service failed",
             "message": "Check status page at https://workbench.example/ops"},
            {"sender": "monitor@acme.example", "subject": "Host disk alert",
             "message": "disk_used:vol0 exceeded 90% on plx-source-coverage.service"},
            {"sender": "microsoft-noreply@microsoft.com",
             "subject": "Power Automate disabled one of your flows",
             "summary": "Power Automate disabled one of your flows due to inactivity. No reply is needed."},
            {"sender": "no-reply@alerts.example",
             "subject": "Automated ops alert: systemd unit failed",
             "message": "plx-worker.service entered failed state"},
        ]
        for case in noise_cases:
            with self.subTest(case=case["subject"]):
                self.assertTrue(ar.is_automated_system_alert(**case), case)
                self.assertEqual(
                    ap._dead_or_noise_card_reason({"kind": "job", "summary": case.get("summary", ""), "jobs": []}, case),
                    "system_noise",
                )

        # Legitimate business email from a vendor portal must NOT be filtered as system noise.
        legit = {
            "sender": "orders@supplier.example",
            "subject": "PO 90412 delivery date confirmed for 12 Dec",
            "message": "Your purchase order 90412 ships Tuesday via LTL.",
        }
        self.assertFalse(ar.is_automated_system_alert(**legit))

    def test_blank_prepared_title_and_model_noop_cards_are_blocked_or_filled(self) -> None:
        # Blank summary + todos fills non-empty title instead of "Prepared for you: ".
        title = ap._prepared_card_title(
            "Prepared for you",
            {"kind": "job", "summary": "", "jobs": [], "todos": [{"system": "bc", "what": "Confirm PO 90412 ship date"}]},
            {"subject": "PO 90412"},
        )
        self.assertEqual(title, "Prepared for you: Confirm PO 90412 ship date")
        self.assertFalse(title.endswith(":"))

        # Completely blank empty-jobs card is refused from queueing.
        self.assertEqual(
            ap._dead_or_noise_card_reason({"kind": "job", "summary": "", "jobs": [], "todos": []}, {"subject": ""}),
            "empty_card",
        )

        # Model self-noop conclusion ("No reply is needed.") with empty jobs is refused.
        self.assertEqual(
            ap._dead_or_noise_card_reason(
                {"kind": "job", "summary": "Flow disabled notification. No reply is needed.", "jobs": []},
                {"sender": "alerts@partner.example", "subject": "Status update"},
            ),
            "nothing_to_do",
        )
        self.assertTrue(assist_routes._is_automated_bot_or_noop_matter({
            "subject": "Prepared for you: ",
            "summary": "",
            "body": "",
            "options": [],
            "todos": [],
        }))
        self.assertTrue(assist_routes._is_automated_bot_or_noop_matter({
            "subject": "Power Automate disabled one of your flows",
            "summary": "Power Automate disabled one of your flows. No reply is needed.",
            "body": "",
            "options": [],
            "todos": [{"what": "Review flow"}],
        }))

    def test_blocked_mc_job_approval_cards_are_excluded_from_home_and_assist(self) -> None:
        mc_matter = {
            "item_id": "ap_dead_mc_1",
            "autopilot": "job_approval",
            "kind_of_matter": "record",
            "sources_detail": {"autopilot": "job_approval"},
            "subject": "PR merge approval for repo#100",
            "summary": "Approve merge gate",
        }
        self.assertTrue(home_needs._mc_approval_matter(mc_matter))
        self.assertTrue(assist_routes._is_mc_approval_spam(mc_matter))
        self.assertTrue(home_needs._mc_approval_alert(types.SimpleNamespace(
            event_type="approval.requested", alert_kind="", autopilot="job_approval",
            object_type="", object_id="",
        )))


if __name__ == "__main__":
    unittest.main()
