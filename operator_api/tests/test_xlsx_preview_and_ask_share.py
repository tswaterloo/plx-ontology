"""Wave 20D tests:
1. Native-Claude multi-tab Excel generator (separate named tabs, stripped Markdown,
   table-only column widths, clean currency formatting, live =SUM totals, no CAD+USD sum,
   structured ``sheets`` parameter on ``plx.make_document``).
2. ``GET /api/instruct/files/{file_id}/preview`` (authorized reader gets parsed tabs with
   evaluated =SUM totals; unauthorized reader gets 404).
3. General attachment-PDF research guidance in ``ontology_tools_sql_catalog`` and
   ``simple_ask.system_prompt()`` <= 36,000 chars.
4. ACL-safe Ask thread sharing (owner shares -> recipient sees authorized turns +
   unauthorized turns withheld fail-closed by ``kept_turns`` -> revoke returns 404 ->
   non-owner cannot share -> excluded person blocked).
"""
from __future__ import annotations

import io
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operating import instruct_files as files
from operating import ontology_tools_sql_catalog as catalog
from operator_api import simple_ask, view_as, work_log as wl
from operator_api.app import create_app
from operator_api.auth import DevAuth, Reader, fixture_identity
from operator_api.mock import MockBackend

NS_X = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
EXCLUDED_OID = "11111111-2222-4333-8444-555555555555"
ANA_OID = "20000000-2222-4333-8444-555555555555"
BEN_OID = "21000000-2222-4333-8444-555555555555"
CAROL_OID = "22000000-2222-4333-8444-555555555555"


def _make_guard(also_excluded: tuple[str, ...] = ()) -> PeopleExclusion:
    guard = PeopleExclusion([EXCLUDED_OID, *also_excluded])
    guard.attach_directory([
        (EXCLUDED_OID, "excluded@plx.example", []),
        (ANA_OID, "ana@plx.example", []),
        (BEN_OID, "ben@plx.example", []),
        (CAROL_OID, "carol@plx.example", []),
    ])
    return guard


def _xf(p: dict[str, str], cell_xml: str) -> dict[str, str]:
    s = re.search(r' s="(\d+)"', cell_xml)
    xfs = re.findall(r"<xf [^>]*>", p["xl/styles.xml"].split("<cellXfs")[1])
    return dict(re.findall(r'(\w+)="([^"]*)"', xfs[int(s.group(1)) if s else 0]))


def _look(p: dict[str, str], sheet_xml: str, ref: str) -> tuple[bool, bool, float, bool]:
    """(bold, italic, size, white type on a solid fill) of a cell as the styles give it."""
    c = re.search(rf'<c r="{ref}"[^>]*>', sheet_xml).group(0)
    xf = _xf(p, c)
    fonts = re.findall(r"<font>.*?</font>", p["xl/styles.xml"])
    font = fonts[int(xf.get("fontId", "0"))]
    fills = re.findall(r"<fill>.*?</fill>", p["xl/styles.xml"])
    solid = 'patternType="solid"' in fills[int(xf.get("fillId", "0"))]
    size = float(re.search(r'<sz val="([\d.]+)"', font).group(1))
    return "<b/>" in font, "<i/>" in font, size, solid and "FFFFFFFF" in font


def _fmt(p: dict[str, str], cell_xml: str) -> str:
    fid = _xf(p, cell_xml).get("numFmtId", "0")
    codes = dict(re.findall(r'<numFmt numFmtId="(\d+)" formatCode="([^"]*)"', p["xl/styles.xml"]))
    return codes.get(fid, fid)


def _parts(data: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        return {n: zf.read(n).decode("utf-8", "replace") for n in zf.namelist()}


class MultiTabExcelGeneratorTests(unittest.TestCase):
    def test_markdown_sections_split_into_named_sheets_strip_md_size_cols_and_sum_uniform_currency(self) -> None:
        md = (
            "# Vendor AP Ledger 2025 to 2026\n"
            "All invoices are in USD and fully settled with zero open balance across the period.\n"
            "Payments match invoices by dollar amount for reconciliation.\n\n"
            "| Document no. | Type | Date | Due date | Amount | Currency | Still owing | Paid | Reference |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
            "| 5099056 | invoice | 2025-07-16 | 2025-08-15 | 2775 | USD | 0 | Yes | **Batch A** `ref-1` |\n"
            "| 5101504 | invoice | 2025-10-06 | 2025-11-05 | 2902.650 | USD | 0 | Yes | Very long warehouse receipt and carrier shipment notes for reconciliation audit |\n\n"
            "## Carrier Freight Bills [Q3/Q4]: *West*\n"
            "Carrier bills in CAD:\n"
            "| Bill no. | Date | Amount | Currency | Paid | Notes |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            "| 1752 | 2025-07-18 | 650 | CAD | Yes | Delivered |\n"
            "| 1855 | 2025-12-23 | 675 | CAD | Yes | Delivered |\n\n"
            "## Mixed Currency Ledger\n"
            "| Invoice | Amount | Currency |\n"
            "| --- | --- | --- |\n"
            "| INV-1 | 100.00 | USD |\n"
            "| INV-2 | 200.00 | CAD |\n"
        )
        data = files.make(
            "xlsx",
            md,
            citations=[{"label": "AP query", "sql": "SELECT 1", "as_of": "2026-12-03"}],
        )
        p = _parts(data)
        wb = p["xl/workbook.xml"]
        sheet_names = re.findall(r'<sheet name="([^"]+)"', wb)
        self.assertEqual(len(sheet_names), 5)
        self.assertEqual(sheet_names[0], "Read Me")
        self.assertNotIn("Sheet1", sheet_names)
        self.assertEqual(sheet_names[-1], "Sources")
        for sname in sheet_names:
            self.assertLessEqual(len(sname), 31)
            self.assertIsNone(re.search(r"[\[\]:*?/\\]", sname))
        self.assertIn('fullCalcOnLoad="1"', wb)

        s1 = p["xl/worksheets/sheet2.xml"]
        # Zero raw Markdown headings, bold markers, or backticks leaked into cells
        self.assertNotIn("# Vendor", s1)
        self.assertNotIn("## Carrier", s1)
        self.assertNotIn("**Batch A**", s1)
        self.assertNotIn("`ref-1`", s1)
        self.assertIn("Vendor AP Ledger 2025 to 2026", s1)
        self.assertIn("Batch A ref-1", s1)
        # title bold and large, the note under it muted italic, the header white bold on a fill
        self.assertEqual(_look(p, s1, "A1")[:2], (True, False))
        self.assertGreaterEqual(_look(p, s1, "A1")[2], 13)
        self.assertTrue(_look(p, s1, "A2")[1])
        self.assertTrue(_look(p, s1, "A3")[0])
        self.assertTrue(_look(p, s1, "A3")[3])
        # Column widths clamped sensibly (never 50+ for Date or Currency)
        root1 = ET.fromstring(s1)
        widths = {int(c.attrib["min"]): float(c.attrib["width"]) for c in root1.findall(".//x:col", NS_X)}
        self.assertLessEqual(widths[3], 14)   # Date
        self.assertLessEqual(widths[4], 14)   # Due date
        self.assertLessEqual(widths[6], 14)   # Currency
        self.assertLessEqual(widths[9], 44)   # Reference clamped at 44
        for w in widths.values():
            self.assertGreaterEqual(w, 10)
            self.assertLessEqual(w, 44)
        # 2902.650 shown with 2 decimals, not 3
        amount = re.search(r'<c r="E5"[^>]*>', s1).group(0)
        self.assertEqual(_fmt(p, amount), "#,##0.00;-#,##0.00")
        # a live total of the single-currency amounts on sheets 1 and 2, exact
        self.assertIn("<f>SUBTOTAL(109,E4:E5)</f><v>5677.650</v>", s1)
        self.assertIn(">Total<", s1)
        s2 = p["xl/worksheets/sheet3.xml"]
        self.assertIn("<f>SUBTOTAL(109,C4:C5)</f>", s2)
        # Mixed currency sheet 3 MUST NOT sum CAD + USD together!
        s3 = p["xl/worksheets/sheet4.xml"]
        self.assertNotIn("<f>", s3)

    def test_structured_sheets_parameter_on_make_and_make_document_tool(self) -> None:
        backend = MockBackend()
        guard = _make_guard()
        backend.people_guard = lambda: guard
        backend.instruct_uploads = files.UploadDesk(None)
        reader = Reader(
            session=fixture_identity("plx", [f"entra:{ANA_OID}"])(),
            mode="mock",
            display_name="Ana",
            email="ana@plx.example",
        )
        tools = {t.spec["name"]: t for t in backend.assistant_tools(reader)}
        res = tools["plx.make_document"].call({
            "name": "Q4 Margin Model",
            "kind": "xlsx",
            "content": "",
            "sheets": [
                {
                    "name": "Revenue Summary",
                    "title": "Q4 Revenue by Line",
                    "subtitle": "All amounts in USD",
                    "headers": ["Line", "Currency", "Amount"],
                    "rows": [
                        ["Line A", "USD", "12500.50"],
                        ["Line B", "USD", "8400.00"],
                    ],
                    "totals": True,
                },
                {
                    "name": "Units",
                    "headers": ["SKU", "Qty"],
                    "rows": [["00142", "500"], ["00143", "300"]],
                    "totals": False,
                },
            ],
        })
        self.assertIn("file_id", res)
        data, kind, name = backend.instruct_file(reader, res["file_id"])
        self.assertEqual(kind, "xlsx")
        self.assertEqual(name, "Q4 Margin Model.xlsx")
        preview = files.parse_xlsx_preview(data, name)
        self.assertEqual([s["name"] for s in preview["sheets"]],
                         ["Read Me", "Revenue Summary", "Units"])
        self.assertEqual(preview["sheets"][1]["title"], "Q4 Revenue by Line")
        self.assertEqual(preview["sheets"][1]["subtitle"], "All amounts in USD")
        # the live total, shown in the preview
        self.assertEqual(preview["sheets"][1]["rows"][-1], ["Total", "", "20,900.50"])
        # Leading zero SKU preserved as text
        self.assertEqual(preview["sheets"][2]["rows"][0][0], "00142")

    def test_formula_injection_blocked_and_zero_preserved_and_non_money_and_blank_currency_not_summed(self) -> None:
        # P0 #1: Formula injection in Markdown AND structured sheets[] must NEVER emit <f> tags
        md = (
            "# Untrusted Input\n"
            "| Item | Amount | Order Count | Year | Weight | Currency |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            '| =HYPERLINK("http://evil.example","x") | 100.00 | 5 | 2026 | 12 | USD |\n'
            "| =SUM(B3:B4) | 200.00 | 7 | 2026 | 15 | |\n"
            "| +cmd|' /C calc'!A0 | 0 | 0 | 2025 | 0 | USD |\n"
        )
        data = files.make("xlsx", md)
        s1 = _parts(data)["xl/worksheets/sheet2.xml"]
        self.assertNotIn("<f>HYPERLINK", s1)
        self.assertNotIn("<f>SUM(", s1)
        self.assertNotIn("<f>cmd", s1)
        self.assertIn("=HYPERLINK(", s1)
        self.assertIn("=SUM(B3:B4)", s1)
        # P0 #3: Blank currency cell in row 2 MUST skip auto_totals
        self.assertNotIn(">Total<", s1)

        # P0 #3: Non-money headers with uniform currency MUST NOT sum IDs/Counts/Years/Weights/Scores
        md2 = (
            "# Operational Metrics\n"
            "| PO Amount ID | Order Count | Age | Year | Weight | Score | Amount | Currency |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
            "| 1001 | 4 | 10 | 2026 | 25 | 98 | 500.00 | USD |\n"
            "| 1002 | 6 | 12 | 2026 | 30 | 95 | 700.00 | USD |\n"
        )
        s_metrics = _parts(files.make("xlsx", md2))["xl/worksheets/sheet2.xml"]
        # Only column G (Amount) should be summed, NEVER A..F
        self.assertEqual(re.findall(r"<f>(.*?)</f>", s_metrics), ["SUBTOTAL(109,G3:G4)"])

        # P0 #2 & P1 #4: Numeric 0 / 0.0 survive sheets[] via plx.make_document, reserved "History" renamed, control chars stripped
        backend = MockBackend()
        guard = _make_guard()
        backend.people_guard = lambda: guard
        backend.instruct_uploads = files.UploadDesk(None)
        reader = Reader(
            session=fixture_identity("plx", [f"entra:{ANA_OID}"])(),
            mode="mock",
            display_name="Ana",
            email="ana@plx.example",
        )
        tools = {t.spec["name"]: t for t in backend.assistant_tools(reader)}
        res = tools["plx.make_document"].call({
            "name": "Zero Check",
            "kind": "xlsx",
            "content": "",
            "sheets": [
                {
                    "name": "History",
                    "title": "Balances\x00\x0b",
                    "headers": ["Account", "Overdue Days", "Balance", "FormulaText"],
                    "rows": [
                        ["Acct-1\x00", 0, 0.0, "=1+1"],
                        ["Acct-2", 5, 125.5, "=SUM(A1:A2)"],
                    ],
                    "totals": True,
                },
            ],
        })
        zdata, _, zname = backend.instruct_file(reader, res["file_id"])
        zp = _parts(zdata)
        self.assertNotIn('name="History"', zp["xl/workbook.xml"])
        self.assertIn('name="History Data"', zp["xl/workbook.xml"])
        zs1 = zp["xl/worksheets/sheet2.xml"]
        # Valid XML (control chars stripped) and untrusted formulas never become <f>
        ET.fromstring(zs1)
        self.assertNotIn("<f>1+1</f>", zs1)
        self.assertNotIn("<f>SUM(A1:A2)</f>", zs1)
        # the only formula is the total's, on the Balance column
        self.assertEqual(re.findall(r"<f>(.*?)</f>", zs1), ["SUBTOTAL(109,C3:C4)"])
        preview = files.parse_xlsx_preview(zdata, zname, kind="xlsx")
        # 0 and 0.0 preserved (not blank!)
        self.assertEqual(preview["sheets"][1]["rows"][0][1], "0")
        self.assertEqual(preview["sheets"][1]["rows"][0][2], "0.00")
        self.assertEqual(preview["sheets"][1]["rows"][0][3], "=1+1")

        # P1 #4: Too many structured sheets refused
        with self.assertRaises(files.FileRefused) as ctx:
            files.make(
                "xlsx",
                "",
                sheets=[{"name": f"S{i}", "headers": ["A"], "rows": [["1"]]} for i in range(21)],
            )
        self.assertEqual(ctx.exception.code, "content_size")


def _plain_xlsx(grid: bool, filt: bool) -> bytes:
    """A minimal uploaded workbook: one sheet, a plain header row, no house markings."""
    ct = ('<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="xml" ContentType="application/xml"/></Types>')
    rels = ('<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    wb = ('<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
          '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>')
    wr = ('<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
          '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
    rows = "".join(
        f'<row r="{i}">' + "".join(
            f'<c r="{c}{i}" t="inlineStr"><is><t>{v}</t></is></c>'
            for c, v in zip("ABC", ["Item", "Qty", "Price"] if i == 1 else [f"x{i}", "1", "2"])) + "</row>"
        for i in range(1, 7))
    sheet = ('<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             f'<sheetViews><sheetView showGridLines="{1 if grid else 0}"/></sheetViews><sheetData>{rows}</sheetData>'
             + ('<autoFilter ref="A1:C6"/>' if filt else "") + "</worksheet>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", wr)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


class HouseWorkbookPreviewShapeTests(unittest.TestCase):
    """The house Read Me is a document sheet (no gridlines, no header row): it previews as
    blocks, its key figure is not a column header; data tabs keep their real header row."""

    def _preview(self) -> dict:
        from operating import excel_export as ex
        data = ex.workbook_xlsx(
            title="PO4344 lines", summary="One line, invoiced.",
            tables=[{"title": "Lines", "columns": ["Supplier", "Item", "Qty", "Cost"],
                     "rows": [["Robertet", "R-1271", "50", "2775.00"],
                              ["Robertet", "R-1272", "10", "100.00"],
                              ["Robertet", "R-1273", "5", "50.00"]],
                     "sql": "SELECT 1"}],
        )
        return files.parse_xlsx_preview(data, "x.xlsx", kind="xlsx")

    def test_read_me_is_a_document_and_data_tab_keeps_its_header(self) -> None:
        sheets = {s["name"]: s for s in self._preview()["sheets"]}
        readme = sheets["Read Me"]
        self.assertEqual(readme["kind"], "document")
        self.assertEqual(readme["headers"], [])
        self.assertEqual(readme["blocks"][0], {"type": "title", "text": "PO4344 lines"})
        self.assertIn({"type": "heading", "text": "Contents"}, readme["blocks"])
        fields = [b["cells"] for b in readme["blocks"] if b["type"] == "fields"]
        self.assertTrue(any(c[0] == "Lines" and c[1] == "3 rows" for c in fields))
        lines = sheets["Lines"]
        self.assertNotEqual(lines.get("kind"), "document")
        self.assertEqual(lines["headers"], ["Supplier", "Item", "Qty", "Cost"])
        self.assertEqual(len(lines["rows"]), 3)
        self.assertNotEqual(sheets["Sources"].get("kind"), "document")

    def test_dates_read_the_house_way_and_tab_names_are_whole_words(self) -> None:
        from operating import report_model as rm, xlsx_house as xh
        long_name = "PO4344 line as recorded on the PO header and every receipt"
        cols = [{"name": "Doc", "type": "id"}, {"name": "Invoice date", "type": "date"},
                {"name": "Amount", "type": "money", "currency": "USD"}]
        book = rm.build(title="T", sheets=[{"name": long_name, "columns": cols,
                                            "rows": [["5099056", "2025-07-16", "2775.00"]]}])
        data = xh.workbook(book)
        sheets = {s["name"]: s for s in files.parse_xlsx_preview(data, "x.xlsx", kind="xlsx")["sheets"]}
        name = [n for n in sheets if n not in ("Read Me",)][0]
        self.assertLessEqual(len(name), 31)
        self.assertTrue(name.endswith("\u2026"))
        self.assertTrue(long_name.startswith(name[:-1].rstrip()))
        self.assertTrue(long_name[len(name[:-1].rstrip()):].startswith(" "))   # cut at a word
        self.assertEqual(sheets[name]["rows"][0][1], "16 Jul 2025")
        self.assertIn(long_name, sheets[name]["title"])   # the full title stays inside the sheet

    def test_only_a_declared_sheet_is_a_document(self) -> None:
        # an uploaded sheet with gridlines off, no filter and a plain header row stays a table
        for grid in (True, False):
            for filt in (False, True):
                sh = files.parse_xlsx_preview(_plain_xlsx(grid, filt), "a.xlsx")["sheets"][0]
                self.assertNotIn("kind", sh)
                self.assertEqual(sh["headers"], ["Item", "Qty", "Price"])
                self.assertEqual(len(sh["rows"]), 5)

    def test_plain_sheet_without_declaration_stays_a_table(self) -> None:
        csv = files.parse_xlsx_preview(b"a,b\n1,2\n", "t.csv", kind="csv")
        self.assertNotIn("kind", csv["sheets"][0])


class SpreadsheetPreviewRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = _make_guard()
        self.backend = MockBackend()
        self.backend.people_guard = lambda: self.guard
        self.backend.instruct_uploads = files.UploadDesk(None)

        ana_id = fixture_identity("plx", [f"entra:{ANA_OID}"])
        ben_id = fixture_identity("plx", [f"entra:{BEN_OID}"])
        self.ana_app = create_app(self.backend, DevAuth(ana_id, mode="mock"), secure_cookie=False)
        self.ben_app = create_app(self.backend, DevAuth(ben_id, mode="mock"), secure_cookie=False)
        self.ana = TestClient(self.ana_app, base_url="http://testserver")
        self.ben = TestClient(self.ben_app, base_url="http://testserver")
        assert self.ana.post("/api/auth/dev-login", json={}).status_code == 200
        assert self.ben.post("/api/auth/dev-login", json={}).status_code == 200
        self.ana_reader = Reader(session=ana_id(), mode="mock", display_name="Ana", email="ana@plx.example")

    def test_authorized_reader_gets_parsed_tabs_and_unauthorized_reader_gets_404(self) -> None:
        xlsx = files.make(
            "xlsx",
            "# Tab One\n| Item | Amount |\n|---|---|\n| A | 100.50 |\n| B | 200.25 |\n\n"
            "## Tab Two\n| Code | Note |\n|---|---|\n| 0042 | Ready |\n",
        )
        row = self.backend.instruct_uploads.prepare(
            self.ana_reader.key, name="Report.xlsx", kind="xlsx", data=xlsx, target=None,
        )
        fid = row["file_id"]

        ok = self.ana.get(f"/api/instruct/files/{fid}/preview")
        self.assertEqual(ok.status_code, 200)
        body = ok.json()
        self.assertEqual(body["name"], "Report.xlsx")
        self.assertEqual([s["name"] for s in body["sheets"]], ["Read Me", "Tab One", "Tab Two"])
        self.assertEqual(body["sheets"][1]["rows"][-1], ["Total", "300.75"])
        self.assertEqual(body["sheets"][2]["rows"][0], ["0042", "Ready"])

        # Another authenticated user MUST NOT access Ana's file
        denied = self.ben.get(f"/api/instruct/files/{fid}/preview")
        self.assertEqual(denied.status_code, 404)

        # Non-spreadsheet file returns 422
        docx = files.make("docx", "# Memo\nHello world.")
        drow = self.backend.instruct_uploads.prepare(
            self.ana_reader.key, name="Memo.docx", kind="docx", data=docx, target=None,
        )
        self.assertEqual(self.ana.get(f"/api/instruct/files/{drow['file_id']}/preview").status_code, 422)

    def test_preview_handles_malformed_xml_zip_caps_huge_formula_range_dec4_and_csv_kind(self) -> None:
        # P0 #6: Malformed XML inside xlsx returns 422, NEVER 500
        bad_buf = io.BytesIO()
        with zipfile.ZipFile(bad_buf, "w") as zf:
            zf.writestr("xl/workbook.xml", "<workbook><broken")
        bad_row = self.backend.instruct_uploads.prepare(
            self.ana_reader.key, name="Broken.xlsx", kind="xlsx", data=bad_buf.getvalue(), target=None,
        )
        self.assertEqual(self.ana.get(f"/api/instruct/files/{bad_row['file_id']}/preview").status_code, 422)

        # P0 #6: Huge formula range =SUM(B2:B1048576) evaluates sparsely & safely without OOM/hang
        # P1 #6: dec4 (0.0000) formatted with 4 decimal places (checked before 0.000)
        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
            ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Rates" sheetId="1" r:id="rId1"/></sheets></workbook>'
        )
        rels_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="../xl/worksheets/sheet1.xml"/>'
            '</Relationships>'
        )
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<numFmts count="1"><numFmt numFmtId="170" formatCode="0.0000"/></numFmts>'
            '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="170"/></cellXfs>'
            '</styleSheet>'
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>Item</t></is></c><c r="B1" t="inlineStr"><is><t>Rate</t></is></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>FX</t></is></c><c r="B2" s="1"><v>1.2345</v></c></row>'
            '<row r="3"><c r="A3" t="inlineStr"><is><t>Total</t></is></c><c r="B3" s="1"><f>SUM(B2:B1048576)</f></c></row>'
            '</sheetData></worksheet>'
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("xl/workbook.xml", wb_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
            zf.writestr("xl/styles.xml", styles_xml)
            zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        prev = files.parse_xlsx_preview(buf.getvalue(), "Rates.xlsx", kind="xlsx")
        self.assertEqual(prev["sheets"][0]["rows"][0], ["FX", "1.2345"])
        self.assertEqual(prev["sheets"][0]["rows"][1], ["Total", "1.2345"])

        # P0 #6: Oversized member rejected with ValueError -> 422
        bomb_buf = io.BytesIO()
        with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/workbook.xml", " " * (files._PREVIEW_MAX_MEMBER_BYTES + 1024))
        bomb_row = self.backend.instruct_uploads.prepare(
            self.ana_reader.key, name="Bomb.xlsx", kind="xlsx", data=bomb_buf.getvalue(), target=None,
        )
        self.assertEqual(self.ana.get(f"/api/instruct/files/{bomb_row['file_id']}/preview").status_code, 422)

        # P1 #6: CSV without .csv suffix previews when kind="csv"
        csv_row = self.backend.instruct_uploads.prepare(
            self.ana_reader.key, name="export-without-ext", kind="csv", data=b"ColA,ColB\n1,2\n", target=None,
        )
        csv_res = self.ana.get(f"/api/instruct/files/{csv_row['file_id']}/preview")
        self.assertEqual(csv_res.status_code, 200)
        self.assertEqual(csv_res.json()["sheets"][0]["headers"], ["ColA", "ColB"])


class AttachmentCatalogGuidanceTests(unittest.TestCase):
    def test_catalog_guides_attachment_pdf_research_and_system_prompt_under_cap(self) -> None:
        d = catalog._dictionary()
        sup_about = d["supplier_invoices"]["about"].lower()
        att_about = d["attachments"]["about"].lower()
        self.assertIn("attachments", sup_about)
        self.assertIn("plx.read_document", sup_about)
        self.assertIn("plx.read_document", att_about)
        self.assertIn("bol", sup_about)
        prompt = simple_ask.system_prompt()
        self.assertLessEqual(len(prompt), 36_000)


class AskThreadSharingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test-ask-share-"))
        self.guard = _make_guard()
        self.backend = MockBackend()
        self.backend.people_guard = lambda: self.guard
        self.backend.work_log = wl.WorkLog(self.tmp / "wl", guard=lambda: self.guard)

        # Configure ViewAs directory with Ana, Ben, Carol, and Excluded Person
        va_dir = view_as.ViewAs(
            candidates=lambda: [
                (ANA_OID, "ana@plx.example", "Ana Ops"),
                (BEN_OID, "ben@plx.example", "Ben Buyer"),
                (CAROL_OID, "carol@plx.example", "Carol Finance"),
                (EXCLUDED_OID, "excluded@plx.example", "Excluded Person"),
            ],
            identity=lambda oid, exp: fixture_identity("plx", [f"entra:{oid}"])(),
            excluded=lambda: lambda ident: (
                str(ident).lower() in (EXCLUDED_OID, "excluded@plx.example")
            ),
            audit=view_as.Audit(self.tmp / "audit.jsonl"),
        )
        self.backend.view_as = va_dir

        self.ana_id = fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])
        self.ben_id = fixture_identity("plx", [f"entra:{BEN_OID}", "ben@plx.example"])
        self.carol_id = fixture_identity("plx", [f"entra:{CAROL_OID}", "carol@plx.example"])
        self.ana_reader = Reader(session=self.ana_id(), mode="mock", display_name="Ana Ops", email="ana@plx.example")
        self.ben_reader = Reader(session=self.ben_id(), mode="mock", display_name="Ben Buyer", email="ben@plx.example")

        # Per-reader source ACL check enforced by kept_turns:
        # "graph-mail://ana-private/1" is ONLY readable by Ana; "erp://po/100" is readable by Ana and Ben.
        def fake_ask_withheld(who: Reader, handles, *, answer=None, rechecked=None, budget=None):
            for h in handles or ():
                if "ana-private" in str(h) and ANA_OID not in who.key:
                    return "withheld"
            return None

        self.backend.ask_withheld = fake_ask_withheld

        self.ana = TestClient(create_app(self.backend, DevAuth(self.ana_id, mode="mock"), secure_cookie=False),
                              base_url="http://testserver")
        self.ben = TestClient(create_app(self.backend, DevAuth(self.ben_id, mode="mock"), secure_cookie=False),
                              base_url="http://testserver")
        self.carol = TestClient(create_app(self.backend, DevAuth(self.carol_id, mode="mock"), secure_cookie=False),
                                base_url="http://testserver")
        assert self.ana.post("/api/auth/dev-login", json={}).status_code == 200
        assert self.ben.post("/api/auth/dev-login", json={}).status_code == 200
        assert self.carol.post("/api/auth/dev-login", json={}).status_code == 200

        # Seed a 2-turn Ask thread owned by Ana:
        # Turn 1 cites shared ERP source (Ben CAN read); Turn 2 cites Ana's private email (Ben CANNOT read!)
        self.conv_id = "conv_share_test_1"
        self.thread = f"ask:{self.conv_id}"
        self.backend.work_log.record(
            self.ana_reader,
            kind="ask",
            verb="asked",
            title="Show open PO summary",
            thread=self.thread,
            source="ask",
            source_id="ans_1",
            records=[{"object_id": "po:100", "type": "PurchaseOrder", "label": "PO 100"}],
            detail={
                "question": "Show open PO summary",
                "conversation_id": self.conv_id,
                "answer_id": "ans_1",
                "outcome": "answered",
                "latency_ms": 120,
                "direct_answer": "PO 100 is open for $4,500.",
                "facts": [{"text": "PO 100 is open", "sources": [{"handle": "erp://po/100", "system": "BC", "label": "PO 100"}]}],
            },
        )
        self.backend.work_log.record(
            self.ana_reader,
            kind="ask",
            verb="asked",
            title="What did my private inbox say?",
            thread=self.thread,
            source="ask",
            source_id="ans_2",
            records=[{"object_id": "mail:secret", "type": "Email", "label": "Private Mail"}],
            people=["ana@plx.example"],
            detail={
                "question": "What did my private inbox say?",
                "conversation_id": self.conv_id,
                "answer_id": "ans_2",
                "outcome": "answered",
                "latency_ms": 140,
                "direct_answer": "Confidential salary adjustment details.",
                "facts": [{"text": "Private mail", "sources": [{"handle": "graph-mail://ana-private/1", "system": "Email", "label": "Inbox"}]}],
            },
        )

    def test_full_acl_safe_share_lifecycle(self) -> None:
        ben_key = view_as.key_of(BEN_OID)
        excluded_key = view_as.key_of(EXCLUDED_OID)

        # 1. Before sharing, Ben cannot read Ana's thread
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 404)
        self.assertEqual(self.ben.get("/api/ask/shared").json()["chats"], [])

        # 2. Non-owner (Ben) CANNOT share Ana's thread
        carol_key = view_as.key_of(CAROL_OID)
        self.assertEqual(
            self.ben.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": carol_key}).status_code,
            404,
        )

        # 3. Excluded person CANNOT be shared with
        self.assertEqual(
            self.ana.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": excluded_key}).status_code,
            404,
        )

        # 4. Owner (Ana) shares thread with Ben with a note
        sh_res = self.ana.post(
            f"/api/ask/chats/{self.conv_id}/share",
            json={"to": ben_key, "note": "Check PO 100 details"},
        )
        self.assertEqual(sh_res.status_code, 200)
        shares = sh_res.json()["shares"]
        self.assertEqual(len(shares), 1)
        self.assertEqual(shares[0]["recipient_key"], ben_key)
        self.assertEqual(shares[0]["note"], "Check PO 100 details")

        # 5. Ben sees thread in /api/ask/shared; Carol still does NOT
        ben_shared = self.ben.get("/api/ask/shared").json()
        self.assertTrue(ben_shared["available"])
        self.assertEqual(len(ben_shared["chats"]), 1)
        self.assertEqual(ben_shared["chats"][0]["conversation_id"], self.conv_id)
        self.assertEqual(ben_shared["chats"][0]["owner_name"], "Ana Ops")
        self.assertEqual(self.carol.get("/api/ask/shared").json()["chats"], [])
        self.assertEqual(self.carol.get(f"/api/work-log/threads/{self.thread}").status_code, 404)

        # 6. Ben reads the shared thread: Turn 1 visible, Turn 2 WITHHELD fail-closed by kept_turns!
        thread_res = self.ben.get(f"/api/work-log/threads/{self.thread}")
        self.assertEqual(thread_res.status_code, 200)
        payload = thread_res.json()
        self.assertEqual(payload["shared_by"]["name"], "Ana Ops")
        self.assertEqual(payload["shared_by"]["note"], "Check PO 100 details")
        turns = payload["resume"]["turns"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0]["answer"]["direct_answer"], "PO 100 is open for $4,500.")
        self.assertIsNone(turns[0]["withheld"])
        # Turn 2 MUST be withheld with answer=None and no secret leaked in payload!
        self.assertIsNone(turns[1]["answer"])
        self.assertTrue(turns[1]["withheld"])
        self.assertNotIn("Confidential salary adjustment", thread_res.text)
        # Private record metadata on withheld event sanitized
        withheld_ev = next(e for e in payload["events"] if e["title"] == "What did my private inbox say?")
        self.assertEqual(withheld_ev["records"], [])
        self.assertEqual(withheld_ev["people"], [])

        # 7. Owner revokes share -> Ben IMMEDIATELY gets 404 (no cache leak) and shared list is empty
        rev = self.ana.delete(f"/api/ask/chats/{self.conv_id}/share/{ben_key}")
        self.assertEqual(rev.status_code, 200)
        self.assertEqual(rev.json()["shares"], [])
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 404)
        self.assertEqual(self.ben.get("/api/ask/shared").json()["chats"], [])

    def test_share_works_under_an_exclusion_of_object_ids_alone_and_says_what_went_wrong(self) -> None:
        """Pilot 12-04: the live exclusion is the env list of object ids with no directory
        (``backend_run.view_as_for``: an address put to it raises), so every share 404'd.
        Here both the view-as list and the work log hold that shape: the colleague's object
        id decides, each refusal has its own code, and exclusion still fails closed."""
        import threading

        def ids_only(*oids: str) -> PeopleExclusion:
            return PeopleExclusion([EXCLUDED_OID, *oids])

        self.guard = ids_only()
        self.backend.view_as.excluded = lambda: (lambda v: bool(ids_only().is_excluded(v)))
        with self.assertRaises(Exception):
            ids_only().is_excluded("ben@plx.example")   # the shape: an address is not decided
        ben_key = view_as.key_of(BEN_OID)

        shared = self.ana.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": ben_key})
        self.assertEqual(shared.status_code, 200, shared.text)
        self.assertEqual([s["recipient_key"] for s in shared.json()["shares"]], [ben_key])
        self.assertEqual(
            [s["recipient_key"] for s in self.ana.get(f"/api/ask/chats/{self.conv_id}/shares").json()["shares"]],
            [ben_key])
        self.assertEqual([c["conversation_id"] for c in self.ben.get("/api/ask/shared").json()["chats"]],
                         [self.conv_id])
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 200)

        # an excluded person and an unknown key: not among the people you can share with
        for to in (view_as.key_of(EXCLUDED_OID), "0" * 20):
            refused = self.ana.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": to})
            self.assertEqual(refused.status_code, 404)
            self.assertEqual(refused.json()["error"]["code"], "share_colleague_unavailable")
        # not your conversation: the uniform not found (no colleague is told apart)
        refused = self.ben.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": ben_key})
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(refused.json()["error"]["code"], "not_found")

        # a conversation whose first answer is still being written: said so, not "not found"
        gate = threading.Event()
        runs = self.ana.app.state.ask_runs
        runs.start(self.ana_reader.key, "conv_running_1", "Still working?", lambda run: gate.wait(10))
        try:
            refused = self.ana.post("/api/ask/chats/conv_running_1/share", json={"to": ben_key})
            self.assertEqual(refused.status_code, 409)
            self.assertEqual(refused.json()["error"]["code"], "share_still_answering")
            self.assertEqual(self.ana.get("/api/ask/chats/conv_running_1/shares").status_code, 409)
        finally:
            gate.set()

        # Ben excluded later: the share is gone for him and from Ana's list (object id decides)
        self.guard = ids_only(BEN_OID)
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 404)
        self.assertEqual(self.ben.get("/api/ask/shared").json()["chats"], [])
        self.assertEqual(self.ana.get(f"/api/ask/chats/{self.conv_id}/shares").json()["shares"], [])

    def test_p0_long_withheld_turn_non_asked_events_excluded_recipient_and_p1_hardening(self) -> None:
        ben_key = view_as.key_of(BEN_OID)
        # P0 #4: >300-char withheld question + failed + rated events on the same thread
        long_q = ("What did my private inbox say about executive bonus allocations? " * 8).strip()
        self.assertGreater(len(long_q), 300)
        self.backend.work_log.record(
            self.ana_reader,
            kind="ask",
            verb="asked",
            title=long_q[:300],
            thread=self.thread,
            source="ask",
            source_id="ans_long_secret",
            records=[{"object_id": "mail:exec", "type": "Email", "label": "Executive Bonus Mail"}],
            people=["ana@plx.example"],
            detail={
                "question": long_q,
                "conversation_id": self.conv_id,
                "answer_id": "ans_long_secret",
                "outcome": "answered",
                "latency_ms": 110,
                "direct_answer": "Top secret executive bonus table.",
                "facts": [{"text": "Exec mail", "sources": [{"handle": "graph-mail://ana-private/2", "system": "Email", "label": "Exec"}]}],
            },
        )
        # Owner's failed prompt and rated feedback event MUST NOT leak to recipient!
        self.backend.work_log.record(
            self.ana_reader,
            kind="ask",
            verb="failed",
            title="Failed private prompt draft",
            thread=self.thread,
            source="ask",
            detail={"question": "Failed private prompt draft"},
        )
        self.backend.work_log.record(
            self.ana_reader,
            kind="note",
            verb="rated",
            title="Private feedback note",
            thread=self.thread,
            source="ask",
            detail={"rating": "down", "note": "Private feedback note"},
        )

        # Share with Ben
        self.assertEqual(
            self.ana.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": ben_key}).status_code,
            200,
        )
        res = self.ben.get(f"/api/work-log/threads/{self.thread}")
        self.assertEqual(res.status_code, 200)
        payload = res.json()
        # Non-asked events (failed, rated) completely absent
        verbs = {e["verb"] for e in payload["events"]}
        self.assertEqual(verbs, {"asked"})
        self.assertNotIn("Failed private prompt draft", res.text)
        self.assertNotIn("Private feedback note", res.text)
        self.assertNotIn("Top secret executive bonus table", res.text)
        self.assertNotIn("Executive Bonus Mail", res.text)
        # >300-char withheld event stripped by seq (NOT truncated title match!)
        long_ev = next(e for e in payload["events"] if e["title"].startswith("What did my private inbox say about executive"))
        self.assertEqual(long_ev["records"], [])
        self.assertEqual(long_ev["people"], [])
        self.assertIsNone(long_ev["source_id"])

        # P1 #2: Non-owner gets uniform 404 for existing vs nonexistent colleague (no enumeration oracle)
        r_valid = self.carol.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": ben_key})
        r_missing = self.carol.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": "nobody@plx.example"})
        self.assertEqual(r_valid.status_code, 404)
        self.assertEqual(r_missing.status_code, 404)
        self.assertEqual(r_valid.json(), r_missing.json())
        # Invalid thread ID on GET /shares returns 404
        self.assertEqual(self.ana.get("/api/ask/chats/bad%20id!/shares").status_code, 404)

        # P1 #2: Group/role principal in session.principals does NOT match personal shares
        group_id = fixture_identity("plx", [f"entra:{CAROL_OID}", f"group:{BEN_OID}", f"role:{ben_key}"])
        group_client = TestClient(create_app(self.backend, DevAuth(group_id, mode="mock"), secure_cookie=False),
                                  base_url="http://testserver")
        assert group_client.post("/api/auth/dev-login", json={}).status_code == 200
        self.assertEqual(group_client.get("/api/ask/shared").json()["chats"], [])
        self.assertEqual(group_client.get(f"/api/work-log/threads/{self.thread}").status_code, 404)

        # P1 #3: Recipient posting /api/ask with shared conversation_id forks to a fresh conversation_id
        ask_res = self.ben.post("/api/ask", json={"question": "Follow up question", "conversation_id": self.conv_id})
        self.assertEqual(ask_res.status_code, 200)
        import json as _json
        forked_cid = None
        for line in ask_res.text.splitlines():
            if line.startswith("data: "):
                try:
                    ev = _json.loads(line[6:])
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("conversation_id"):
                    forked_cid = ev["conversation_id"]
        self.assertTrue(forked_cid)
        self.assertNotEqual(forked_cid, self.conv_id)
        # Original shared thread remains readable as Ana's shared thread
        still_shared = self.ben.get(f"/api/work-log/threads/{self.thread}")
        self.assertEqual(still_shared.status_code, 200)
        self.assertEqual(still_shared.json()["shared_by"]["name"], "Ana Ops")

        # P0 #5: Excluded recipient fail-closed even when share row already exists in SQLite
        self.guard = _make_guard(also_excluded=(BEN_OID,))
        self.backend.people_guard = lambda: self.guard
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 404)
        self.assertEqual(self.ben.get("/api/ask/shared").json()["chats"], [])

    def test_p1_sql_backed_shared_turn_rechecked_under_recipient_door_without_stubbing_ask_withheld(self) -> None:
        import contextlib
        from types import MethodType, SimpleNamespace as NS
        from unittest import mock as umock
        from operator_api import ask_queries as aq, ask_reopen as ar, backend as be

        sql_handle = "sql://" + "ab" * 10
        stmt = "SELECT customer, sum(amount_due) AS owed FROM customer_balances GROUP BY customer"
        cols = ["customer", "owed"]
        rows = [["Acme Co", "1200.50"], ["North Supply", "800.00"]]

        state_dir = self.tmp / "sql_reopen"
        state_dir.mkdir(parents=True, exist_ok=True)
        sql_reads: list[tuple[str, str]] = []

        def run_reads(reader, fn, **kw):
            def call(tool, args):
                sql_reads.append((reader.key, args.get("sql", "")))
                if BEN_OID in reader.key:
                    return {"columns": cols, "rows": [{"cells": r} for r in rows]}
                # Carol is restricted from customer_balances
                return {"error": {"code": "forbidden", "message": "denied"}}

            return fn(NS(_call=call))

        fake = NS(
            state_dir=state_dir,
            reads=NS(run=run_reads),
            _ask_door_mark=lambda reader: "same-mark",
            feedback_grant=lambda reader: None,
            agent_ask=NS(serves=lambda s: False),
            _original_reads=lambda reader: contextlib.nullcontext(),
        )
        for name in ("ask_withheld", "_host_opens"):
            setattr(fake, name, MethodType(getattr(be.WorkspaceBackend, name), fake))

        # Owner Ana saves a SQL result with door_mark="same-mark"
        store = aq.store_for(fake)
        assert store is not None
        store.put({
            "rid": aq.rid_of(sql_handle),
            "at": "2026-12-03T12:00:00Z",
            "reader": self.ana_reader.key,
            "door_mark": "same-mark",
            "answer_id": "ans_sql_1",
            "about": "Customer balances",
            "statement": stmt,
            "columns": cols,
            "rows": rows,
            "records": len(rows),
        })

        carol_reader = Reader(session=self.carol_id(), mode="mock", display_name="Carol Finance", email="carol@plx.example")

        with (
            umock.patch.object(ar, "keeps_out", lambda b, r, s: True),
            umock.patch.object(ar, "full_reader", lambda b, r: False),
        ):
            # 1. Without shared_owner_key, Ben cannot open Ana's saved SQL handle
            self.assertIsNotNone(fake.ask_withheld(self.ben_reader, [sql_handle]))
            # 2. With shared_owner_key=Ana's key, Ben's OWN door is re-checked (NOT short-circuited by owner's door_mark!)
            sql_reads.clear()
            self.assertIsNone(fake.ask_withheld(self.ben_reader, [sql_handle], shared_owner_key=self.ana_reader.key))
            self.assertEqual(len(sql_reads), 1)
            self.assertEqual(sql_reads[0][0], self.ben_reader.key)
            # 3. Carol (unauthorized for customer_balances) has the SQL-backed turn WITHHELD fail-closed!
            sql_reads.clear()
            reason = fake.ask_withheld(carol_reader, [sql_handle], shared_owner_key=self.ana_reader.key)
            self.assertIsNotNone(reason)
            self.assertEqual(len(sql_reads), 1)
            self.assertEqual(sql_reads[0][0], carol_reader.key)


if __name__ == "__main__":
    unittest.main()
