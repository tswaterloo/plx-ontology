"""Tests for Pillar 1:
1. ``plx.template`` connected to learned ``doc-style/templates.json`` + ``exemplars/``
   (list/filter with reader ACLs & people exclusion, get layout/slots, clone into the
   reader's ``file:<id>`` store, and ``plx.edit_document`` editing the cloned workbook
   or Word document while preserving formatting and formulas).
2. ``plx.prepare_write`` for Business Central ``sales_quote_create`` and
   ``purchase_order_create`` (required-field & $metadata validation, 2-step preview +
   confirm + undo, BC write-grant enforcement, class B classification, and fail-closed
   rejection of invalid/missing fields).

SYNTHETIC people, customers, vendors, and documents; fake transports only.
Evidence label: ``isolated-fixture`` / ``injected-transport``.
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from fastapi.testclient import TestClient

from integrations import live_source_guard as lsg
from operating import autopilot_write as aw
from operating import autopilot_write_adapters as wa
from operating import doc_style as ds
from operating import prepared_writes as pw
from operating import write_classes as wc
from operating import write_intents as wi
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operating.tests.test_autopilot_write import Transport
from operating.tests.test_doc_style import SENT
from operator_api.app import create_app
from operator_api.auth import DevAuth, Reader
from operator_api.mock import MockBackend
from operator_api.tests import test_instruct as ti
from operator_api.tests.test_instruct import ANA, BEN, BEN_MAIL, COMPANY, FILE_H, MAIL, Guard, World

ROOT = Path(__file__).resolve().parents[2]
XML_METADATA = wi.Metadata.from_csdl(
    (ROOT / "integrations" / "tests" / "fixtures" / "bc_api_v2_metadata.xml").read_bytes(),
    "fixture",
)


def _make_proposal_docx(customer: str, day: str, price: str) -> bytes:
    """Minimal real .docx proposal with fixed headings/sign-off and variable customer/price."""
    units = [
        ds.Unit("p0", "COMMERCIAL PROPOSAL", ""),
        ds.Unit("p1", f"Customer: {customer}", ""),
        ds.Unit("p2", f"Date: {day}", ""),
        ds.Unit("p3", f"Quoted Price: {price}", ""),
        ds.Unit("p4", "Terms: Net 30, FOB origin", ""),
        ds.Unit("p5", "Kind regards,", ""),
        ds.Unit("p6", "Pat Example, Sales", ""),
    ]
    return ds.plain_docx(units)


SAMPLE_QUOTE_DOCX_A = _make_proposal_docx("Northwind Labs", "Jan 5, 2026", "$12.40")
SAMPLE_QUOTE_DOCX_B = _make_proposal_docx("Bluefin Goods", "Feb 9, 2026", "$11.80")


def _make_xlsx_with_formula(customer: str, qty: int, price: str,
                            extra_note: str = "Standard terms: Net 30") -> bytes:
    """Minimal real .xlsx workbook with styles, a formula cell (=B4*C4), and inline strings."""
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    wb = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Quote" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
        '</Relationships>'
    )
    styles = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
        '<borders count="1"><border/></borders>'
        '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellXfs>'
        '</styleSheet>'
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>Sales Quotation</t></is></c>'
        '</row>'
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>Customer</t></is></c>'
        f'<c r="B2" t="inlineStr"><is><t>{customer}</t></is></c>'
        '</row>'
        '<row r="3">'
        '<c r="A3" t="inlineStr"><is><t>Item</t></is></c>'
        '<c r="B3" t="inlineStr"><is><t>Quantity</t></is></c>'
        '<c r="C3" t="inlineStr"><is><t>Unit Price</t></is></c>'
        '<c r="D3" t="inlineStr"><is><t>Extended</t></is></c>'
        '</row>'
        '<row r="4">'
        '<c r="A4" t="inlineStr"><is><t>Oat Oil 25kg</t></is></c>'
        f'<c r="B4"><v>{qty}</v></c>'
        f'<c r="C4"><v>{price}</v></c>'
        '<c r="D4"><f>B4*C4</f><v>300</v></c>'
        '</row>'
        '<row r="5">'
        f'<c r="A5" t="inlineStr"><is><t>{extra_note}</t></is></c>'
        '</row>'
        '</sheetData>'
        '</worksheet>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/styles.xml", styles)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


def _learn_template(sources, docs, *, author="pat@plx.example", kind="quote"):
    members = []
    for n, (source, data) in enumerate(zip(sources, docs)):
        reading = ds.read(data)
        members.append(ds.Member(
            source, f"2026-0{n + 1}-01T10:00:00Z",
            hashlib.sha256(data).hexdigest(), reading.units, reading.format,
            f"customer{n}.test", (f"buyer@customer{n}.test",),
        ))
    return ds.learn(author, kind, members)


class _ManualStoreStub:
    """Minimal in-memory manual template store implementing list/get/save/delete."""

    def __init__(self, rows=None):
        self.rows = list(rows or [])

    def list(self, reader, roles=()):
        return [r for r in self.rows if r["owner"] == reader.key]

    def get(self, reader, template_id, roles=()):
        return next((r for r in self.rows
                     if r["id"] == template_id and r["owner"] == reader.key), None)

    def delete(self, reader, template_id):
        before = len(self.rows)
        self.rows = [r for r in self.rows
                     if not (r["id"] == template_id and r["owner"] == reader.key)]
        return len(self.rows) < before


def _reader(who):
    return Reader(
        session=fixture_session("plx", [who[0]], channel=CHANNEL_CONSOLE,
                                subject_email=who[0], subject_oid=who[1]),
        mode="mock", display_name=who[0], email=who[0],
    )


class LearnedTemplateToolTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.style_dir = self.root / "doc-style"
        (self.style_dir / "exemplars").mkdir(parents=True)

        self.xlsx_a = _make_xlsx_with_formula("Northwind Foods", 25, "12.00")
        self.xlsx_b = _make_xlsx_with_formula("Bluefin Goods", 40, "11.50")
        self.xlsx_tpl = _learn_template([MAIL, FILE_H], [self.xlsx_a, self.xlsx_b],
                                        author="pat@plx.example", kind="quote")
        self.docx_tpl = _learn_template([MAIL, FILE_H], [SAMPLE_QUOTE_DOCX_A, SAMPLE_QUOTE_DOCX_B],
                                        author="pat@plx.example", kind="proposal")
        # Includes BEN_MAIL which Ana cannot open -> must NEVER be shown to Ana
        self.wider_tpl = _learn_template([MAIL, FILE_H, BEN_MAIL], SENT,
                                         author="pat@plx.example", kind="quote")
        # Authored by excluded person x@plx.example -> must NEVER be shown
        self.excluded_author_tpl = _learn_template(
            [MAIL, FILE_H], [self.xlsx_a, self.xlsx_b],
            author="x@plx.example", kind="spec_sheet",
        )
        # Exemplar containing an excluded person's address inside the document body
        self.xlsx_excl_a = _make_xlsx_with_formula("Northwind Foods", 10, "9.00",
                                                   extra_note="Contact x@plx.example")
        self.xlsx_excl_b = _make_xlsx_with_formula("Bluefin Goods", 20, "8.50",
                                                   extra_note="Contact x@plx.example")
        self.excluded_body_tpl = _learn_template(
            [MAIL, FILE_H], [self.xlsx_excl_a, self.xlsx_excl_b],
            author="pat@plx.example", kind="coa",
        )
        # Synthetic non-editable PDF learned template
        pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF"
        pdf_digest = hashlib.sha256(pdf_bytes).hexdigest()
        self.pdf_tpl = {
            **self.docx_tpl,
            "id": "pdf1111122223333",
            "kind": "letter",
            "format": "pdf",
            "exemplar": {"source": FILE_H, "sent": "2026-04-01T10:00:00Z", "digest": pdf_digest},
        }

        for blob in (self.xlsx_a, self.xlsx_b, SAMPLE_QUOTE_DOCX_A, SAMPLE_QUOTE_DOCX_B,
                     SENT[2], self.xlsx_excl_a, self.xlsx_excl_b, pdf_bytes):
            (self.style_dir / "exemplars" / hashlib.sha256(blob).hexdigest()).write_bytes(blob)
        ds.save(
            self.style_dir / "templates.json",
            [self.xlsx_tpl, self.docx_tpl, self.wider_tpl, self.excluded_author_tpl,
             self.excluded_body_tpl, self.pdf_tpl],
            "2026-04-01T00:00:00Z",
        )

        self.guard = Guard()
        self.ana = _reader(ANA)
        self.ben = _reader(BEN)
        self.manual = _ManualStoreStub([{
            "id": 42, "owner": self.ana.key, "name": "Order confirmation email",
            "doc_type": "order_confirmation", "mine": True,
            "body": "Confirmed {{po_number}}.",
            "placeholders": [{"name": "po_number"}],
        }])
        self.backend = World()
        self.backend.people_guard = lambda: self.guard
        self.backend.autopilot_guard = self.guard
        self.backend.autopilot_write_state = self.root / "autopilot-write"
        self.backend.autopilot_owner = lambda r: r.session.subject_oid == ANA[1]
        self.backend.writes_environ = {}
        self.backend.style_store = lambda: self.style_dir
        self.backend.template_store = lambda: self.manual
        self.backend.template_roles = lambda r: (set(), set())

    def _template_tool(self, reader):
        tools = {t.spec["name"]: t for t in self.backend.assistant_tools(reader)}
        return tools["plx.template"]

    def _edit_tool(self, reader):
        tools = {t.spec["name"]: t for t in self.backend.prepared_tools(reader)}
        return tools["plx.edit_document"]

    def test_list_returns_manual_and_visible_learned_with_filters_and_acls(self):
        ana_tool = self._template_tool(self.ana)
        ben_tool = self._template_tool(self.ben)

        # Unfiltered list for Ana includes her manual template + visible learned templates,
        # never wider_tpl (uses BEN_MAIL) and never excluded_author_tpl (author x@plx.example)
        listed = ana_tool.call({"action": "list"})["templates"]
        manual_ids = {t["id"] for t in listed if t.get("source") == "manual"}
        learned_ids = {t["template_id"] for t in listed if t.get("source") == "learned"}
        self.assertEqual(manual_ids, {42})
        self.assertIn(self.xlsx_tpl["id"], learned_ids)
        self.assertIn(self.docx_tpl["id"], learned_ids)
        self.assertNotIn(self.wider_tpl["id"], learned_ids)
        self.assertNotIn(self.excluded_author_tpl["id"], learned_ids)

        xlsx_row = next(t for t in listed if t.get("template_id") == self.xlsx_tpl["id"])
        self.assertEqual(xlsx_row["kind"], "quote")
        self.assertEqual(xlsx_row["doc_type"], "quote")
        self.assertEqual(xlsx_row["format"], ".xlsx")
        self.assertTrue(xlsx_row["has_exemplar"])
        self.assertTrue(xlsx_row["editable"])
        self.assertTrue(xlsx_row["name"])
        self.assertIsInstance(xlsx_row["fields"], list)

        # doc_type filter
        quotes = ana_tool.call({"action": "list", "doc_type": "quote"})["templates"]
        self.assertEqual([t["template_id"] for t in quotes], [self.xlsx_tpl["id"]])

        # query filter
        by_query = ana_tool.call({"action": "list", "query": "proposal docx"})["templates"]
        self.assertEqual([t["template_id"] for t in by_query], [self.docx_tpl["id"]])

        # Ben cannot open MAIL or FILE_H, so he sees zero learned templates
        ben_listed = ben_tool.call({"action": "list"})["templates"]
        self.assertEqual(ben_listed, [])

        # Fail closed when people-exclusion guard is unavailable
        self.backend.people_guard = lambda: None
        self.assertIn("refused", ana_tool.call({"action": "list"}))

    def test_get_learned_template_returns_layout_and_enforces_acls(self):
        ana_tool = self._template_tool(self.ana)
        ben_tool = self._template_tool(self.ben)

        got = ana_tool.call({"action": "get", "template_id": self.xlsx_tpl["id"]})
        self.assertEqual(got["source"], "learned")
        self.assertEqual(got["template_id"], self.xlsx_tpl["id"])
        self.assertEqual(got["format"], ".xlsx")
        self.assertTrue(got["has_exemplar"])
        self.assertTrue(got["editable"])
        self.assertIn("Quote", got["sheets_or_sections"])
        self.assertIn("Customer", got["fields"])
        self.assertIn("clone", got["next"].lower())

        # Unauthorized templates (wider_tpl for Ana, xlsx_tpl for Ben) are refused as not found
        self.assertIn("refused", ana_tool.call({"action": "get", "template_id": self.wider_tpl["id"]}))
        self.assertIn("refused", ben_tool.call({"action": "get", "template_id": self.xlsx_tpl["id"]}))

    def test_clone_xlsx_and_docx_then_edit_document_preserves_formatting_and_formulas(self):
        ana_tpl = self._template_tool(self.ana)
        ana_edit = self._edit_tool(self.ana)
        ben_edit = self._edit_tool(self.ben)

        # Clone real .xlsx exemplar
        cloned = ana_tpl.call({"action": "clone", "template_id": self.xlsx_tpl["id"],
                               "name": "Harbor Quote"})
        self.assertNotIn("refused", cloned, cloned)
        self.assertTrue(cloned["file_id"].startswith("f_"))
        self.assertEqual(cloned["citation"], f"file:{cloned['file_id']}")
        self.assertEqual(cloned["name"], "Harbor Quote.xlsx")
        self.assertEqual(cloned["format"], ".xlsx")
        self.assertIn("plx.edit_document", cloned["next"])

        # Ben cannot edit Ana's cloned file:<id>
        ben_attempt = ben_edit.call({
            "citation": cloned["citation"], "sheet": "Quote", "cell": "B2",
            "value": "Spoofed", "reason": "Unauthorized attempt",
        })
        self.assertIn("refused", ben_attempt)

        # Ana edits the cloned workbook with plx.edit_document
        edited = ana_edit.call({
            "citation": cloned["citation"],
            "changes": [
                {"sheet": "Quote", "cell": "B2", "value": "Harbor Naturals"},
                {"sheet": "Quote", "cell": "B4", "value": 50},
                {"sheet": "Quote", "cell": "C4", "value": 14.5},
            ],
            "reason": "Populate Harbor Naturals quote",
        })
        self.assertNotIn("refused", edited, edited)
        self.assertTrue(edited["citation"].startswith("file:f_"))
        edited_id = edited["citation"][len("file:"):]
        edited_bytes = self.backend._uploads().file(self.ana.key, edited_id)
        self.assertIsNotNone(edited_bytes)
        with zipfile.ZipFile(io.BytesIO(edited_bytes)) as z_new, \
                zipfile.ZipFile(io.BytesIO(self.xlsx_b)) as z_orig:
            sheet_xml = z_new.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertIn("Harbor Naturals", sheet_xml)
            self.assertIn("<v>50</v>", sheet_xml)
            self.assertIn("<v>14.5</v>", sheet_xml)
            # Formula and workbook styles are preserved intact
            self.assertIn("<f>B4*C4</f>", sheet_xml)
            self.assertEqual(z_new.read("xl/styles.xml"), z_orig.read("xl/styles.xml"))

        # Clone real .docx exemplar and edit via plx.edit_document
        cloned_doc = ana_tpl.call({"action": "clone", "template_id": self.docx_tpl["id"],
                                   "name": "Harbor Proposal"})
        self.assertNotIn("refused", cloned_doc, cloned_doc)
        self.assertEqual(cloned_doc["format"], ".docx")
        edited_doc = ana_edit.call({
            "citation": cloned_doc["citation"],
            "find": "Bluefin",
            "replace": "Harbor Naturals",
            "reason": "Swap customer name in cloned proposal template",
        })
        self.assertNotIn("refused", edited_doc, edited_doc)
        edited_doc_bytes = self.backend._uploads().file(
            self.ana.key, edited_doc["citation"][len("file:"):])
        words = " ".join(u.text for u in ds.read(edited_doc_bytes).units)
        self.assertIn("Harbor Naturals", words)
        self.assertIn("Kind regards,", words)

    def test_clone_fail_closed_on_acl_excluded_person_pdf_missing_and_tampered(self):
        ana_tpl = self._template_tool(self.ana)
        ben_tpl = self._template_tool(self.ben)

        # Unauthorized reader / ACL-blocked template
        self.assertIn("refused", ana_tpl.call({"action": "clone", "template_id": self.wider_tpl["id"]}))
        self.assertIn("refused", ben_tpl.call({"action": "clone", "template_id": self.xlsx_tpl["id"]}))

        # An exemplar whose content merely names an excluded person is cloned like any other;
        # one an excluded person authored stays unlisted (above)
        excl = ana_tpl.call({"action": "clone", "template_id": self.excluded_body_tpl["id"]})
        self.assertNotIn("refused", excl, excl)
        self.assertEqual([r["file_id"] for r in self.backend._uploads()._rows()],
                         [excl["file_id"]])

        # Non-editable PDF exemplar is refused cleanly
        pdf_res = ana_tpl.call({"action": "clone", "template_id": self.pdf_tpl["id"]})
        self.assertIn("refused", pdf_res)
        self.assertIn(".pdf", pdf_res["refused"])

        # Tampered exemplar bytes fail SHA-256 integrity check
        ex_path = self.style_dir / "exemplars" / self.xlsx_tpl["exemplar"]["digest"]
        ex_path.write_bytes(b"corrupted bytes")
        tampered = ana_tpl.call({"action": "clone", "template_id": self.xlsx_tpl["id"]})
        self.assertIn("refused", tampered)

        # Missing exemplar file fails closed
        ex_path.unlink()
        missing = ana_tpl.call({"action": "clone", "template_id": self.xlsx_tpl["id"]})
        self.assertIn("refused", missing)


class BCSalesQuoteAndPOCreateTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fake = Transport()
        self.guard = Guard()
        self.grants_file = self.root / "grants.json"
        self.grants_file.write_text(json.dumps({
            "schema": "plx-write-grants/v1",
            "grants": {
                ANA[0]: ["bc:salesQuotes", "bc:purchaseOrders"],
            },
        }), encoding="utf-8")
        self.env = {
            aw.APPROVED_ENV: "bc_write",
            "PLX_AUTOPILOT_BC_COMPANY_ID": COMPANY,
            "PLX_BC_SANDBOX_ENVIRONMENT": "Sandbox2",
            "BC_TENANT_ID": "11111111-2222-4333-8444-555555555555",
            wi.GRANTS_FILE_ENV: str(self.grants_file),
        }
        b = self.backend = MockBackend()
        b.writes_environ = self.env
        b.autopilot_write_state = self.root / "autopilot-write"
        b.autopilot_owner = lambda r: False   # enforce BC write grants explicitly!
        b.autopilot_guard = self.guard
        b.autopilot_adapters = {"bc_write": wa.BCAdapter(self.fake, environ=self.env)}
        b.prepared_read = lambda reader, person, action: None

    def _client(self, who) -> TestClient:
        s = fixture_session("plx", [who[0]], channel=CHANNEL_CONSOLE,
                            subject_email=who[0], subject_oid=who[1])
        client = TestClient(create_app(self.backend, DevAuth(lambda: s, mode="mock"),
                                       secure_cookie=False), base_url="http://testserver")
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        return client

    def _prepare_tool(self, who):
        tools = {t.spec["name"]: t for t in self.backend.prepared_tools(_reader(who))}
        return tools["plx.prepare_write"]

    def _quote_request(self, **change_overrides):
        change = {
            "customerNumber": "C-100",
            "externalDocumentNumber": "RFQ-2026-77",
            "documentDate": "2026-12-02",
            "validUntilDate": "2026-12-31",
            "currencyCode": "USD",
            "lines": [
                {
                    "lineType": "Item",
                    "lineObjectNumber": "ITEM-101",
                    "description": "Oat Oil 25kg",
                    "quantity": "25",
                    "unitPrice": "12.40",
                    "unitOfMeasureCode": "KG",
                },
            ],
        }
        change.update(change_overrides)
        return {
            "system": "bc",
            "operation": "sales_quote_create",
            "target": {"company_id": COMPANY},
            "change": change,
            "reason": "Create BC sales quote for Harbor Naturals.",
            "citations": ["bc://Sandbox2/c/customers/1@1"],
        }

    def _po_request(self, **change_overrides):
        change = {
            "vendorNumber": "V-200",
            "orderDate": "2026-12-02",
            "requestedReceiptDate": "2026-12-20",
            "currencyCode": "USD",
            "lines": [
                {
                    "lineType": "Item",
                    "lineObjectNumber": "RM-500",
                    "description": "Raw Carrier Oil",
                    "quantity": "100",
                    "directUnitCost": "4.25",
                },
            ],
        }
        change.update(change_overrides)
        return {
            "system": "bc",
            "operation": "purchase_order_create",
            "target": {"company_id": COMPANY},
            "change": change,
            "reason": "Create BC purchase order for supplier V-200.",
            "citations": ["bc://Sandbox2/c/vendors/1@1"],
        }

    def test_tool_spec_and_write_classes_include_sales_quote_and_purchase_order(self):
        pw._SPEC_WITH_FIELDS.clear()
        desc = pw.tool_spec()["description"]
        self.assertIn("sales_quote_create", desc)
        self.assertIn("purchase_order_create", desc)
        self.assertIn("validUntilDate", desc)
        self.assertIn("directUnitCost", desc)
        self.assertEqual(wc.write_class({"system": "bc", "operation": "sales_quote_create"}), "B")
        self.assertEqual(wc.write_class({"system": "bc", "operation": "purchase_order_create"}), "B")

    def test_sales_quote_create_two_step_confirmation_metadata_guard_and_undo(self):
        ana_tool = self._prepare_tool(ANA)
        ben_tool = self._prepare_tool(BEN)

        # Ben has no bc:salesQuotes grant -> refused fail-closed
        denied = ben_tool.call(self._quote_request())
        self.assertIn("refused", denied)
        self.assertIn("salesQuotes", " ".join(denied["refused"]))

        # Ana prepares the quote (nothing written yet!)
        prepared = ana_tool.call(self._quote_request())
        self.assertNotIn("refused", prepared, prepared)
        pid = prepared["prepared_id"]
        self.assertTrue(pid.startswith("pw_"))
        self.assertIn("not done", prepared["note"].lower())
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(prepared["actions"][0]["operation"], "sales_quote_create")
        self.assertEqual(prepared["actions"][0]["system"], "bc")
        diff_fields = {row["field"] for row in prepared["diff"]}
        self.assertIn("customerNumber", diff_fields)
        self.assertIn("lines", diff_fields)

        # Two-step preview -> confirm via API routes
        ana = self._client(ANA)
        shown = ana.get(f"/api/prepared/{pid}").json()
        self.assertTrue(shown["live"], shown.get("missing"))
        self.assertTrue(shown["preview_hash"])
        # Confirm rejected without explicit confirm=True or wrong hash
        self.assertEqual(ana.post(f"/api/prepared/{pid}/confirm", json={
            "preview_hash": shown["preview_hash"], "confirm": False}).status_code, 409)
        self.assertEqual(ana.post(f"/api/prepared/{pid}/confirm", json={
            "preview_hash": "0" * 64, "confirm": True}).status_code, 409)
        self.assertEqual(self.fake.calls, [])

        # Confirm executes POST .../salesQuotes with salesQuoteLines
        quote_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        self.fake.answers = [(201, {"id": quote_id, "@odata.etag": 'W/"sq1"'})]
        done = ana.post(f"/api/prepared/{pid}/confirm", json={
            "preview_hash": shown["preview_hash"], "confirm": True}).json()
        self.assertEqual(done["state"], "confirmed")
        self.assertEqual([o["status"] for o in done["outcome"]], ["done"])
        self.assertEqual(len(self.fake.calls), 1)
        req, _key = self.fake.calls[0]
        self.assertEqual(req["method"], "POST")
        self.assertTrue(req["url"].endswith(f"/companies({COMPANY})/salesQuotes"))
        self.assertIn("salesQuoteLines", req["body"])
        self.assertEqual(req["body"]["customerNumber"], "C-100")
        self.assertEqual(req["body"]["salesQuoteLines"][0]["unitPrice"], "12.40")
        # Wire JSON sends decimals as JSON numbers
        wire = json.loads(req["body_json"])
        self.assertEqual(wire["salesQuoteLines"][0]["quantity"], 25)
        self.assertAlmostEqual(wire["salesQuoteLines"][0]["unitPrice"], 12.4)

        # Request holds against BOTH pinned $metadata and committed XML fixture
        built = wi.build_request(
            {"operation": "sales_quote_create", "environment": "Sandbox2",
             "company_id": COMPANY, "payload": self._quote_request()["change"],
             "precondition": {}, "record_id": None},
            [wi.Metadata.from_pin(), XML_METADATA],
        )
        self.assertEqual(built["problems"], [])

        # Live egress guard accepts both POST salesQuotes and undo DELETE salesQuotes({id})
        live_env = {**self.env, lsg.WRITES_FLAG: "bc"}
        post_url = f"https://{lsg.BC_HOST}" + req["url"].replace("{tenant}", self.env["BC_TENANT_ID"])
        self.assertEqual(
            lsg.check_write_request("POST", post_url, req["headers"],
                                    req["body_json"].encode("utf-8"), environ=live_env),
            "bc",
        )
        self.fake.answers = [(204, {})]
        undone = ana.post(f"/api/prepared/{pid}/undo").json()
        self.assertEqual(undone["state"], "undone")
        undo_req, _undo_key = self.fake.calls[-1]
        self.assertEqual(undo_req["method"], "DELETE")
        self.assertTrue(undo_req["url"].endswith(f"/companies({COMPANY})/salesQuotes({quote_id})"))
        del_url = f"https://{lsg.BC_HOST}" + undo_req["url"].replace("{tenant}", self.env["BC_TENANT_ID"])
        self.assertEqual(
            lsg.check_write_request("DELETE", del_url, undo_req["headers"], None,
                                    environ=live_env),
            "bc",
        )

    def test_purchase_order_create_two_step_confirmation_and_grant_gate(self):
        ana_tool = self._prepare_tool(ANA)
        ben_tool = self._prepare_tool(BEN)

        denied = ben_tool.call(self._po_request())
        self.assertIn("refused", denied)
        self.assertIn("purchaseOrders", " ".join(denied["refused"]))

        prepared = ana_tool.call(self._po_request())
        self.assertNotIn("refused", prepared, prepared)
        pid = prepared["prepared_id"]
        self.assertEqual(self.fake.calls, [])

        ana = self._client(ANA)
        shown = ana.get(f"/api/prepared/{pid}").json()
        self.assertTrue(shown["live"], shown.get("missing"))
        po_id = "11111111-2222-4333-8444-666666666666"
        self.fake.answers = [(201, {"id": po_id, "@odata.etag": 'W/"po1"'})]
        done = ana.post(f"/api/prepared/{pid}/confirm", json={
            "preview_hash": shown["preview_hash"], "confirm": True}).json()
        self.assertEqual((done["state"], [o["status"] for o in done["outcome"]]),
                         ("confirmed", ["done"]))
        req, _key = self.fake.calls[0]
        self.assertEqual(req["method"], "POST")
        self.assertTrue(req["url"].endswith(f"/companies({COMPANY})/purchaseOrders"))
        self.assertIn("purchaseOrderLines", req["body"])

    def test_invalid_or_missing_fields_are_refused_fail_closed(self):
        ana_tool = self._prepare_tool(ANA)
        bad_cases = {
            "missing customerNumber": self._quote_request(customerNumber=""),
            "missing lines": {**self._quote_request(), "change": {"customerNumber": "C-100"}},
            "empty lines": self._quote_request(lines=[]),
            "zero quantity": self._quote_request(lines=[
                {"lineType": "Item", "lineObjectNumber": "ITEM-1", "quantity": "0"}]),
            "negative quantity": self._quote_request(lines=[
                {"lineType": "Item", "lineObjectNumber": "ITEM-1", "quantity": "-2"}]),
            "float unitPrice": self._quote_request(lines=[
                {"lineType": "Item", "lineObjectNumber": "ITEM-1",
                 "quantity": "5", "unitPrice": 12.4}]),
            "salesOrder-only header field orderDate": self._quote_request(orderDate="2026-12-02"),
            "salesOrderLine-only field shipmentDate": self._quote_request(lines=[
                {"lineType": "Item", "lineObjectNumber": "ITEM-1",
                 "quantity": "5", "shipmentDate": "2026-12-10"}]),
            "missing company target": {**self._quote_request(), "target": {}},
            "missing vendorNumber on PO": self._po_request(vendorNumber=""),
            "empty lines on PO": self._po_request(lines=[]),
        }
        for label, req in bad_cases.items():
            with self.subTest(label):
                got = ana_tool.call(req)
                self.assertIn("refused", got, f"{label} should be refused: {got}")
        self.assertEqual(self.fake.calls, [])


if __name__ == "__main__":
    unittest.main()
