"""Regression & perfection tests for R4-2: artificial cap removal, explicit continuation
metadata, persistent memory & preferences, and Word/Excel/PowerPoint/PDF round-trips.
"""
from __future__ import annotations

import datetime as dt
import importlib
import io
import os
import re
import sqlite3
import tempfile
import unittest
from unittest import mock
from xml.etree import ElementTree as ET
import zipfile

import docx
import pptx
import pypdf
from reportlab.pdfgen import canvas

from operating import ask_attachments as aa
from operating import autopilot_memory as apm
from operating import case_tools_host_rules as host_rules
from operating import doc_edit
from operating import doc_excel_ops as xops
from operating import doc_fill as df
from operating import doc_gather as dg
from operating import doc_read
from operating import doc_render as dr
from operating import doc_style as ds
from operating import document_conflicts as dconf
from operating import document_pack as dpack
from operating import document_tables as dtab
from operating import excel_export
from operating import instruct_files as ifiles
from operating import ontology_tools_evidence as ev
from operating import ontology_tools_results as otr
from operating import ontology_tools_table as ott
from operating.tests import pg_testdb
from operator_api import doc_fill_api, doc_read_tool
from operator_api import memory as mem

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None


def _make_multipage_pdf(pages: int, *, flat_form_last_page: bool = False) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for n in range(1, pages + 1):
        c.drawString(60, 760, f"Page marker {n} confidential summary")
        c.drawString(60, 720, f"Amount {n * 10}.50 USD")
        if flat_form_last_page and n == pages:
            c.drawString(60, 680, "PO Number: ____________")
        c.showPage()
    c.save()
    return buf.getvalue()


def _make_multi_sheet_xlsx_with_formula() -> bytes:
    """Build an .xlsx with >5 sheets, relative target rels, hidden sheet, and uncached formula."""
    buf = io.BytesIO()
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    sheet_names = [f"Sheet {i}" for i in range(1, 7)]
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            + "".join(
                f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                for i in range(1, 7)
            )
            + "</Types>",
        )
        z.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        z.writestr(
            "xl/workbook.xml",
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<workbook xmlns="{ns}" xmlns:r="{r_ns}"><sheets>'
            + "".join(
                f'<sheet name="{name}" sheetId="{i}"'
                + (' state="hidden"' if i == 6 else "")
                + f' r:id="rId{i}"/>'
                for i, name in enumerate(sheet_names, 1)
            )
            + "</sheets></workbook>",
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdStyle" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            + "".join(
                f'<Relationship Id="rId{i}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="{"./worksheets/sheet1.xml" if i == 1 else f"worksheets/sheet{i}.xml"}"/>'
                for i in range(1, 7)
            )
            + "</Relationships>",
        )
        z.writestr("xl/styles.xml", dr.XLSX_STYLES)
        for i in range(1, 7):
            if i == 1:
                body = (
                    '<row r="1"><c r="A1" t="inlineStr"><is><t>Item</t></is></c>'
                    '<c r="B1" t="inlineStr"><is><t>Qty</t></is></c>'
                    '<c r="C1" t="inlineStr"><is><t>FormulaTotal</t></is></c></row>'
                    '<row r="2"><c r="A2" t="inlineStr"><is><t>Oat Oil</t></is></c>'
                    '<c r="B2"><v>10</v></c>'
                    '<c r="C2"><f>B2*12</f></c></row>'
                    '<row r="3"><c r="A3" t="inlineStr"><is><t>Shea Butter</t></is></c>'
                    '<c r="B3"><v>5</v></c>'
                    '<c r="C3"><f>B3*20</f></c></row>'
                    '<row r="4"><c r="A4" t="inlineStr"><is><t>Total</t></is></c>'
                    '<c r="C4"><f>SUM(C2:C3)</f></c></row>'
                )
            else:
                body = (
                    f'<row r="1"><c r="A1" t="inlineStr"><is><t>Tab {i}</t></is></c>'
                    f'<c r="B1"><v>{i * 100}</v></c></row>'
                )
            z.writestr(
                f"xl/worksheets/sheet{i}.xml",
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<worksheet xmlns="{ns}"><sheetData>{body}</sheetData></worksheet>',
            )
    return buf.getvalue()


def _make_rich_docx_with_extras() -> bytes:
    """Create a .docx with SDT, table, header, footer, footnote, and comment parts."""
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    ct = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
        '<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
        '<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>'
        '<Override PartName="/word/comments.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>'
        "</Types>"
    )
    doc_xml = (
        f'<w:document xmlns:w="{w}"><w:body>'
        '<w:p><w:r><w:t>Main body paragraph alpha</w:t></w:r></w:p>'
        '<w:sdt><w:sdtContent><w:p><w:r><w:t>SDT control value beta</w:t></w:r></w:p></w:sdtContent></w:sdt>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Col1</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>Col2</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        "</w:body></w:document>"
    )
    header_xml = f'<w:hdr xmlns:w="{w}"><w:p><w:r><w:t>Header clause H-99</w:t></w:r></w:p></w:hdr>'
    footer_xml = f'<w:ftr xmlns:w="{w}"><w:p><w:r><w:t>Footer ref F-88</w:t></w:r></w:p></w:ftr>'
    fn_xml = f'<w:footnotes xmlns:w="{w}"><w:footnote w:id="1"><w:p><w:r><w:t>Footnote detail N-77</w:t></w:r></w:p></w:footnote></w:footnotes>'
    cm_xml = f'<w:comments xmlns:w="{w}"><w:comment w:id="0"><w:p><w:r><w:t>Comment note C-66</w:t></w:r></w:p></w:comment></w:comments>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("word/document.xml", doc_xml)
        z.writestr("word/header1.xml", header_xml)
        z.writestr("word/footer1.xml", footer_xml)
        z.writestr("word/footnotes.xml", fn_xml)
        z.writestr("word/comments.xml", cm_xml)
    return buf.getvalue()


def _make_rich_pptx_with_notes() -> bytes:
    prs = pptx.Presentation()
    for idx in range(1, 4):
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = f"Slide Title {idx}"
        slide.placeholders[1].text = f"Slide body bullet {idx}"
        slide.notes_slide.notes_text_frame.text = f"Speaker note hidden detail {idx}"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


class UncapDocsReadingTests(unittest.TestCase):
    def test_lifted_doc_read_and_tool_constants_are_generous_and_env_configurable(self):
        self.assertGreaterEqual(doc_read.WINDOW, 120_000)
        self.assertGreaterEqual(doc_read.MAX_WINDOW, 250_000)
        self.assertGreaterEqual(doc_read.MAX_FIND, 250)
        self.assertGreaterEqual(doc_read.MAX_QUERY_ROWS, 500)
        self.assertGreaterEqual(doc_read_tool.KEEP_DOCS, 32)
        self.assertGreaterEqual(doc_read_tool.KEEP_CHARS, 64_000_000)
        self.assertGreaterEqual(doc_read_tool.TABLE_PAGE, 500)
        props = doc_read_tool.SPEC["inputSchema"]["properties"]
        self.assertEqual(props["find"]["maxLength"], 1000)
        self.assertEqual(props["where"]["maxItems"], 32)
        self.assertEqual(props["sum"]["maxItems"], 32)
        with mock.patch.dict(os.environ, {"PLX_DOC_WINDOW_CHARS": "180000", "PLX_DOC_TABLE_PAGE": "750"}):
            importlib.reload(doc_read)
            importlib.reload(doc_read_tool)
            self.assertEqual(doc_read.WINDOW, 180_000)
            self.assertEqual(doc_read_tool.TABLE_PAGE, 750)
        importlib.reload(doc_read)
        importlib.reload(doc_read_tool)

    def test_multipage_pdf_beyond_20_pages_read_by_all_readers_and_form_tools(self):
        pdf_bytes = _make_multipage_pdf(28, flat_form_last_page=True)
        reading = doc_read.read("long_28_pages.pdf", pdf_bytes, ocr=False)
        self.assertEqual(reading.parts, 28)
        self.assertIn("[page 28]", reading.text)
        self.assertIn("Page marker 28 confidential summary", reading.text)

        # doc_fill._PdfFlat previously stopped at reader.pages[:20]
        form = df.open_document(pdf_bytes, df.load_terms())
        labels = [f.label for f in form.fields()]
        self.assertIn("PO Number", labels)

        # doc_style._read_pdf previously stopped at pdf.pages[:20]
        styled = ds.read(pdf_bytes)
        self.assertTrue(any("Page marker 28" in u.text for u in styled.units))

        # doc_read_tool _outline includes all pages cleanly beyond 80 entries
        fake_text = "\n".join(f"[page {n}]\nRow {n} payload" for n in range(1, 105))
        outline = doc_read_tool._outline(fake_text)
        self.assertEqual(len(outline), 104)
        self.assertEqual(outline[-1], "page 104")

    def test_multisheet_xlsx_recovers_uncached_formulas_and_reads_all_sheets(self):
        xlsx_bytes = _make_multi_sheet_xlsx_with_formula()
        reading = doc_read.read("multi.xlsx", xlsx_bytes, ocr=False)
        for i in range(1, 7):
            self.assertIn(f"[sheet Sheet {i}:", reading.text)
        self.assertIn(", hidden]", reading.text)
        # Uncached <f> formulas recovered cleanly when <v> is absent
        self.assertIn("=B2*12", reading.text)
        self.assertIn("=SUM(C2:C3)", reading.text)

        # Continuation metadata from window/find/query
        long_text = "\n".join(f"[sheet Big: 700 rows]\n" + f"r{n} | match item | {n}" for n in range(1, 701))
        w = doc_read.window(long_text, 0, 2000)
        self.assertTrue(w["truncated"])
        self.assertEqual(w["total_available"], len(long_text))
        self.assertEqual(w["returned"], len(w["text"]))
        self.assertIsNotNone(w["next_offset"])

        f = doc_read.find(long_text, "match", limit=10, skip=0, max_line_chars=2400)
        self.assertEqual(f["returned"], 10)
        self.assertEqual(f["total_available"], 700)
        self.assertTrue(f["truncated"])
        self.assertEqual(f["next_skip"], 10)

        sheet_rows = ["[sheet Data: 600 rows]", "r1 | Name | Qty"] + [
            f"r{n} | P{n} | {n}" for n in range(2, 602)
        ]
        q = doc_read.query("\n".join(sheet_rows), where=[{"column": "Qty", "op": ">=", "value": 1}])
        self.assertEqual(q["returned"], 500)
        self.assertEqual(q["total_available"], 600)
        self.assertTrue(q["truncated"])

    def test_ask_attachments_reads_docx_extras_sdts_and_pptx_speaker_notes(self):
        docx_bytes = _make_rich_docx_with_extras()
        doc_text, _clipped = aa._docx_text(docx_bytes)
        for expected in (
            "Main body paragraph alpha",
            "SDT control value beta",
            "Col1\tCol2",
            "Header clause H-99",
            "Footer ref F-88",
            "Footnote detail N-77",
            "Comment note C-66",
        ):
            self.assertIn(expected, doc_text)

        pptx_bytes = _make_rich_pptx_with_notes()
        deck_text, _ = aa._pptx_text(pptx_bytes)
        for i in range(1, 4):
            self.assertIn(f"Slide Title {i}", deck_text)
            self.assertIn(f"Speaker note hidden detail {i}", deck_text)
        self.assertIn("[notes]", deck_text)

    def test_document_tables_uncapped_past_2000_rows_and_parties_past_20_accounts(self):
        lines = ["[Sheet: BigForecast]", "A1=Item | B1=Description | C1=Jan 2026"]
        for r in range(2, 2502):
            lines.append(f"A{r}=SKU-{r} | B{r}=Desc {r} | C{r}={r}")
        tables = dtab.tables("\n".join(lines))
        self.assertEqual(len(tables), 1)
        self.assertEqual(len(tables[0].rows), 2500)
        self.assertEqual(tables[0].total_rows, 2500)
        self.assertFalse(tables[0].truncated)

        with mock.patch.object(dtab, "MAX_ROWS", 100):
            capped = dtab.tables("\n".join(lines))
            self.assertEqual(len(capped[0].rows), 100)
            self.assertEqual(capped[0].total_rows, 2500)
            self.assertTrue(capped[0].truncated)

        # Parties.of handles >20 customer accounts sharing a domain (Account #25 has distinct name)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE objects (object_id TEXT, object_type TEXT)")
        conn.execute("CREATE TABLE object_values (object_id TEXT, property TEXT, value TEXT, unit TEXT, currency TEXT, markings TEXT, l1_handle TEXT, superseded_at TEXT)")
        conn.execute("CREATE TABLE link_rows (from_object TEXT, to_object TEXT, link_type TEXT, tier TEXT, superseded_at TEXT)")
        for i in range(25):
            oid = f"Customer:c{i:03d}"
            conn.execute("INSERT INTO objects VALUES (?, 'Customer')", (oid,))
            name = "Acme Corp" if i < 24 else "Completely Different Party Inc"
            conn.execute(
                "INSERT INTO object_values VALUES (?, 'name', ?, NULL, NULL, '[]', ?, NULL)",
                (oid, name, f"bc://{oid}"),
            )
            conn.execute(
                "INSERT INTO object_values VALUES (?, 'email', 'buyer@acme.example', NULL, NULL, '[]', ?, NULL)",
                (oid, f"bc://{oid}"),
            )
        parties = dtab.Parties(conn, "Customer", "Customer.same_record_as")
        # Because account #25 (index 24) beyond old [:20] cap has a different name, Parties.of safely returns None
        # instead of erroneously resolving to Acme Corp from only the first 20!
        self.assertIsNone(parties.of("buyer@acme.example"))
        # And when all 25 accounts share the exact normalized name, Parties.of resolves cleanly:
        conn.execute(
            "UPDATE object_values SET value = 'Acme Corp' WHERE object_id = 'Customer:c024' AND property = 'name'"
        )
        parties_same = dtab.Parties(conn, "Customer", "Customer.same_record_as")
        self.assertEqual(parties_same.of("buyer@acme.example"), "Customer:c000")
        conn.close()

    def test_lifted_doc_edit_gather_pack_conflicts_and_ontology_limits(self):
        self.assertGreaterEqual(doc_edit.MAX_TEXT, 32_000)
        self.assertGreaterEqual(doc_edit.MAX_CHANGES, 500)
        self.assertGreaterEqual(doc_edit.MAX_REDLINE_LISTED, 500)
        self.assertGreaterEqual(dg.MAX_RECORDS, 10)
        self.assertGreaterEqual(dg.MAX_DOCUMENTS, 25)
        self.assertGreaterEqual(dg.MAX_TEXT, 200_000)
        self.assertGreaterEqual(dg.MAX_THREAD, 30)
        self.assertGreaterEqual(dpack.MAX_LINKED, 40)
        self.assertGreaterEqual(dpack.MAX_PER_FAMILY, 15)
        self.assertGreaterEqual(dconf.MAX_CONFLICTS, 15)
        self.assertGreaterEqual(dconf.MAX_SNIPPET_CHARS, 600)
        self.assertEqual(ev.DEFAULT_READ_CHARS, 20_000)
        self.assertEqual(ev.MENTION_SNIPPET_CHARS, 600)
        self.assertEqual(otr.TEXT_SNIPPET_CHARS, 600)
        self.assertEqual(host_rules.ATTACHMENT_FIND_HITS, 20)
        self.assertEqual(ott.TEXT_LIMIT, 4000)


class MemoryAndPreferencesPerfectionTests(unittest.TestCase):
    def test_autopilot_memory_recalls_many_rules_and_keeps_distinct_same_scope_subjects(self):
        self.assertGreaterEqual(apm.MEMORY_LINES, 50)
        now = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)
        entries = [
            {"id": i, "scope": "user", "kind": "instruction", "subject": "shipping",
             "text": f"Shipping instruction #{i}: always confirm dock slot {i} and carrier booking.",
             "importance": 0.9 - i * 0.005}
            for i in range(1, 22)
        ] + [
            {"id": 900, "scope": "company", "kind": "preference", "subject": "shipping",
             "text": "Company default shipping instruction: use standard ground.", "importance": 0.95},
            {"id": 901, "scope": "user", "kind": "instruction", "subject": "long_rule",
             "text": "Detailed instruction " + ("context clause " * 45), "importance": 0.85},
            {"id": 902, "scope": "user", "kind": "instruction", "subject": "other",
             "reader": "employee:other-user", "text": "Other user secret rule", "importance": 0.99},
        ]
        resolved = apm.resolve_memory_entries("p-alice", domain="ops", entries=entries, now=now)
        ids = {r["id"] for r in resolved}
        # All 21 user rules preserved even with same subject 'shipping'; company default overridden
        for i in range(1, 22):
            self.assertIn(i, ids)
        self.assertNotIn(900, ids)
        self.assertNotIn(902, ids)
        long_entry = next(r for r in resolved if r["id"] == 901)
        self.assertGreater(len(long_entry["text"]), 500)

    def test_memory_pg_large_write_recall_and_tool_truncation_metadata(self):
        self.assertIsNotNone(psycopg)
        db, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, db)
        from operating.pg import migrate
        with psycopg.connect(dsn) as conn:
            migrate.migrate(conn, values={"embed_model": "m", "embed_dim": 3})

        store = mem.Memory.for_dsn(dsn, sync=True)
        self.addCleanup(store.pool.close)
        guard = type("G", (), {
            "unavailable": None,
            "is_excluded": lambda _s, v: False,
            "decides": lambda _s, a: True,
            "known_domains": lambda _s: {"plx.example"},
        })()
        store.guard = lambda: guard
        store.names = lambda: frozenset()
        ana = type("R", (), {
            "key": "plx:staff:ana", "display_name": "Ana", "email": "ana@plx.example",
            "session": type("S", (), {"identities": frozenset(), "subject_oid": None, "view_as": False})(),
        })()
        ben = type("R", (), {
            "key": "plx:staff:ben", "display_name": "Ben", "email": "ben@plx.example",
            "session": type("S", (), {"identities": frozenset(), "subject_oid": None, "view_as": False})(),
        })()

        # Accepts instructions well above old 1000-char cutoff (up to MAX_WRITE=8000)
        long_rule = "Always verify certificate numbers and batch expiry dates for Kestrel. " + ("detail " * 250)
        self.assertGreater(len(long_rule), 1500)
        iid, why = store.write(ana, kind="instruction", text=long_rule)
        self.assertIsNone(why)
        self.assertIsNotNone(iid)
        rendered = mem.say(store.core(ana)[0])
        self.assertGreater(len(rendered), 1000)  # no longer cut at 600 chars

        # Isolation check + explicit truncated/returned metadata in plx.memory tool
        self.assertEqual(store.items(ben), [])
        for n in range(1, 6):
            store.write(ana, kind="fact", text=f"Kestrel batch reference alpha{n:02d}")
        tool = store.tool(ana)
        res_cut = tool.call({"query": "Kestrel batch", "limit": 2})
        self.assertTrue(res_cut["ok"])
        self.assertEqual(res_cut["returned"], 2)
        self.assertTrue(res_cut["truncated"])

        res_all = tool.call({"query": "Kestrel batch", "limit": 50})
        self.assertTrue(res_all["ok"])
        self.assertEqual(res_all["returned"], 6)
        self.assertFalse(res_all["truncated"])


class DocumentAndExcelCreationRoundTripTests(unittest.TestCase):
    def test_excel_studio_ops_date_totals_widths_row_heights_and_append_styling(self):
        # Build base workbook and add styled sheet with currency, percent, date, multiline text, and totals formulas
        base = ifiles.make("xlsx", "Seed|Val\nA|1")
        rows = [
            ["SKU-100", "2026-11-15", "$1,250.50", "12.5%", "Line 1 note\nLine 2 detail\nLine 3 more"],
            ["SKU-200", "2026-12-01", "$749.50", "15.0%", "Single line"],
        ]
        headers = ["Item", "Ship Date", "Amount", "Margin", "Notes"]
        wb = xops.add_sheet_to_workbook(
            base,
            "Forecast Summary — 2026 Q4 Extra Long Sheet Tab Name",
            headers,
            rows,
            title="Q4 Shipment & Margin Forecast",
            number_formats={"Ship Date": "date", "Amount": "currency", "Margin": "percent"},
            formulas={
                "Amount": "SUM",
                "Margin": "AVG",
                "B5": "=MAX(B3:B4)",
            },
        )
        # Validate zip integrity and inspect summary
        with zipfile.ZipFile(io.BytesIO(wb), "r") as z:
            self.assertIsNone(z.testzip())
            book_xml = z.read("xl/workbook.xml").decode("utf-8")
            self.assertIn('fullCalcOnLoad="1"', book_xml)
            # Sheet XML: check total_date style applied to B5, date width >= 12, multiline custom row height
            target_entry = [s for s in xops._workbook_sheets(z) if "Forecast Summary" in s["name"]][0]
            self.assertLessEqual(len(target_entry["name"]), 31)
            sheet_xml = z.read(target_entry["target"]).decode("utf-8")
            self.assertIn('state="frozen"', sheet_xml)
            self.assertIn("<autoFilter ", sheet_xml)
            # B5 formula must NOT use decimal total style; check styles match B3 date numFmtId (165 -> yyyy-mm-dd)
            root = ET.fromstring(sheet_xml)
            ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            styles_root = ET.fromstring(z.read("xl/styles.xml"))
            xfs = styles_root.find(f"{ns}cellXfs")
            cells = {c.get("r"): c for c in root.iter(f"{ns}c")}
            b3_style = int(cells["B3"].get("s"))
            b5_style = int(cells["B5"].get("s"))
            codes = {nf.get("numFmtId"): nf.get("formatCode")
                     for nf in styles_root.iter(f"{ns}numFmt")}
            self.assertEqual(codes[xfs[b3_style].get("numFmtId")], "yyyy-mm-dd")
            self.assertEqual(xfs[b5_style].get("numFmtId"), xfs[b3_style].get("numFmtId"))
            # Multiline row 3 has custom height > 25
            row_map = {int(r.get("r")): r for r in root.iter(f"{ns}row")}
            self.assertGreater(float(row_map[3].get("ht")), 30.0)
            # Column 2 (Ship Date) width >= 12
            cols = list(root.iter(f"{ns}col"))
            self.assertGreaterEqual(int(cols[1].get("width")), 12)

        info = xops.inspect_workbook(wb)
        self.assertEqual(len(info["sheets"]), 3)   # the Read Me, the seed table, the new tab
        summary_meta = [s for s in info["sheets"] if "Forecast Summary" in s["name"]][0]
        self.assertEqual(summary_meta["formula_count"], 3)

        # Verify doc_read round-trips dates and formulas cleanly
        read_back = doc_read.read("forecast.xlsx", wb, ocr=False)
        self.assertIn("2026-11-15", read_back.text)
        self.assertIn("=SUM(C3:C4)", read_back.text)
        self.assertIn("=MAX(B3:B4)", read_back.text)

        # append_rows_to_sheet onto a plain sheet with unstyled columns auto-styles ISO dates & currency
        plain = ifiles.make("xlsx", "Order|Due|Total|Margin\nPO-1|TextFirst|PlainVal|TextM")
        first_sheet = xops.inspect_workbook(plain)["sheet_names"][1]   # after the Read Me
        appended = xops.append_rows_to_sheet(
            plain, first_sheet, [["PO-2", "2026-12-20", "$450.25", "18.5%"]],
        )
        with zipfile.ZipFile(io.BytesIO(appended), "r") as z:
            self.assertIsNone(z.testzip())
            sxml = z.read("xl/worksheets/sheet2.xml").decode("utf-8")
            self.assertIn("<v>46376</v>", sxml)  # 2026-12-20 serial
            sroot = ET.fromstring(sxml)
            ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            styles_root = ET.fromstring(z.read("xl/styles.xml"))
            st = styles_root.find(f"{ns}cellXfs")
            codes = {nf.get("numFmtId"): nf.get("formatCode")
                     for nf in styles_root.iter(f"{ns}numFmt")}
            b3 = next(c for c in sroot.iter(f"{ns}c") if c.get("r") == "B3")
            self.assertIsNotNone(b3.get("s"))
            self.assertEqual(codes[st[int(b3.get("s"))].get("numFmtId")], "yyyy-mm-dd")

    def test_docx_pptx_xlsx_export_and_edit_roundtrips(self):
        # Round-trip DOCX via python-docx
        wbytes = ifiles.make("docx", "# Executive Brief\nKey finding **confirmed**.\n| Item | Qty |\n|---|---|\n| A1 | 25 |")
        wdoc = docx.Document(io.BytesIO(wbytes))
        self.assertIn("Executive Brief", "\n".join(p.text for p in wdoc.paragraphs))
        self.assertEqual(len(wdoc.tables), 1)
        self.assertEqual(wdoc.tables[0].rows[1].cells[0].text, "A1")

        # Round-trip PPTX via python-pptx
        pptx_bytes = ifiles.make(
            "pptx",
            "# Open POs\nSummary line.\n| PO | Total |\n|---|---|\n| PO-100 | $4,250.00 |",
            citations=[{"title": "Open POs", "count": 1, "sql": "SELECT 1"}],
        )
        prs = pptx.Presentation(io.BytesIO(pptx_bytes))
        self.assertGreaterEqual(len(prs.slides), 1)
        slide_text = "\n".join(sh.text for sh in prs.slides[0].shapes if sh.has_text_frame)
        self.assertIn("Open POs", slide_text)

        # Round-trip XLSX export with Sources sheet
        pbytes = excel_export.workbook_xlsx(
            title="Report Title",
            summary="Executive summary line 1",
            tables=[{"title": "Open Orders", "columns": ["Order", "Amount"], "rows": [["PO-1", "100.00"]],
                     "sql": "SELECT order_no, amount FROM orders", "as_of": "2026-11-28"}],
        )
        with zipfile.ZipFile(io.BytesIO(pbytes), "r") as z:
            self.assertIsNone(z.testzip())
            self.assertIn("Sources", [s["name"] for s in xops._workbook_sheets(z)])

        # doc_render.xlsx_sheet live formulas when allow_formulas=True vs inert when literal=True
        sheet_f = dr.xlsx_sheet([["Item", "Qty", "Double"], ["X", "10", "=B2*2"]], allow_formulas=True)
        self.assertIn("<f>B2*2</f>", sheet_f)
        sheet_lit = dr.xlsx_sheet([["Item", "Text"], ["X", "=SUM(1,2)"]], literal=True)
        self.assertNotIn("<f>", sheet_lit)
        self.assertIn("inlineStr", sheet_lit)

        # doc_edit large batch (>50 changes & >4000-char payload)
        para_text = " ".join(f"tok{i:03d}" for i in range(60))
        d = docx.Document()
        d.add_paragraph(para_text)
        buf = io.BytesIO()
        d.save(buf)
        big_replace = "Z" * 6000
        edited, diff = doc_edit.edit(
            "batch.docx",
            buf.getvalue(),
            {"changes": [{"find": f"tok{i:03d}", "replace": f"new{i:03d}" if i else big_replace} for i in range(60)]},
        )
        self.assertEqual(len(diff), 60)
        self.assertIn(big_replace, doc_edit.text_of("batch.docx", edited))

        # Redline >40 changed paragraphs returns complete diff list cleanly (up to MAX_REDLINE_LISTED=500)
        d_old, d_new = docx.Document(), docx.Document()
        for i in range(55):
            d_old.add_paragraph(f"Clause {i} original text")
            d_new.add_paragraph(f"Clause {i} revised text")
        b1, b2 = io.BytesIO(), io.BytesIO()
        d_old.save(b1)
        d_new.save(b2)
        red_bytes, changes = doc_edit.redline("v1.docx", b1.getvalue(), "v2.docx", b2.getvalue())
        self.assertEqual(len(changes), 55)
        with zipfile.ZipFile(io.BytesIO(red_bytes), "r") as z:
            self.assertIsNone(z.testzip())

        # PDF creation round-trip via pypdf
        pdf_out = dr.pdf("# Summary\nAll items reconciled.\n| Item | Status |\n|---|---|\n| SKU-1 | OK |",
                         title="Test Summary")
        reader = pypdf.PdfReader(io.BytesIO(pdf_out))
        self.assertEqual(len(reader.pages), 1)
        self.assertIn("All items reconciled.", reader.pages[0].extract_text())


if __name__ == "__main__":
    unittest.main()
