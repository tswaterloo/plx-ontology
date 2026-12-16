"""The file viewer's routes (``/api/files/grid``, ``/api/files/pages``): a workbook laid out
as Excel shows it (number formats, fonts, fills, merged cells, frozen panes, column widths,
charts; every row), a PDF as its pages drawn one by one, through the reader's own door
(another reader's file reads as not found), and what is not drawn said, never dropped."""
from __future__ import annotations

import io
import shutil
import unittest
import zipfile

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operating import instruct_files as files
from operating import xlsx_grid
from operator_api.app import create_app
from operator_api.auth import DevAuth, Reader, fixture_identity
from operator_api.mock import MockBackend

ANA_OID = "20000000-2222-4333-8444-555555555555"
BEN_OID = "21000000-2222-4333-8444-555555555555"
NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" ' \
     'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def workbook(data_rows: int) -> bytes:
    """A workbook as Excel writes one: a title merged over three columns, a frozen header
    row on a navy fill in white bold, money and percent and date formats, set column widths,
    ``data_rows`` rows of data and a column chart over them."""
    styles = (
        f'<styleSheet {NS}><numFmts count="1"><numFmt numFmtId="164" '
        'formatCode="&quot;$&quot;#,##0.00;[Red]\\(&quot;$&quot;#,##0.00\\)"/></numFmts>'
        '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts>'
        '<fills count="3"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill><fill><patternFill '
        'patternType="solid"><fgColor rgb="FF1F3864"/></patternFill></fill></fills>'
        '<borders count="2"><border/><border><bottom style="medium"><color rgb="FF000000"/>'
        '</bottom></border></borders><cellXfs count="5"><xf/>'
        '<xf fontId="1" fillId="2" borderId="1"><alignment horizontal="center"/></xf>'
        '<xf numFmtId="164"/><xf numFmtId="10"/><xf numFmtId="14"/></cellXfs></styleSheet>')
    rows = ['<row r="1"><c r="A1" t="inlineStr"><is><t>Quote lines</t></is></c></row>',
            '<row r="2" ht="30" customHeight="1">' + "".join(
                f'<c r="{c}2" s="1" t="inlineStr"><is><t>{h}</t></is></c>'
                for c, h in zip("ABCD", ("Item", "Amount", "Margin", "Date"))) + "</row>"]
    for i in range(data_rows):
        r = i + 3
        rows.append(f'<row r="{r}"><c r="A{r}" t="inlineStr"><is><t>MC{i:04d}</t></is></c>'
                    f'<c r="B{r}" s="2"><v>{-1234.5 if i == 0 else 100 + i}</v></c>'
                    f'<c r="C{r}" s="3"><v>0.742</v></c><c r="D{r}" s="4"><v>46000</v></c></row>')
    sheet = (f'<worksheet {NS}><sheetViews><sheetView workbookViewId="0"><pane ySplit="2" '
             'topLeftCell="A3" state="frozen"/></sheetView></sheetViews><cols>'
             '<col min="1" max="1" width="20" customWidth="1"/></cols><sheetData>'
             + "".join(rows) + '</sheetData><mergeCells count="1"><mergeCell ref="A1:C1"/>'
             '</mergeCells><conditionalFormatting sqref="B3"><cfRule type="dataBar" '
             'priority="1"/></conditionalFormatting><drawing r:id="rId1"/></worksheet>')
    chart = ('<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
             'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart>'
             '<c:title><c:tx><c:rich><a:p><a:r><a:t>Amounts</a:t></a:r></a:p></c:rich></c:tx>'
             '</c:title><c:plotArea><c:barChart><c:barDir val="col"/><c:grouping '
             'val="clustered"/><c:ser><c:tx><c:v>Amount</c:v></c:tx><c:cat><c:strRef>'
             '<c:strCache><c:pt idx="0"><c:v>MC0000</c:v></c:pt><c:pt idx="1"><c:v>MC0001'
             '</c:v></c:pt></c:strCache></c:strRef></c:cat><c:val><c:numRef><c:numCache>'
             '<c:pt idx="0"><c:v>-1234.5</c:v></c:pt><c:pt idx="1"><c:v>101</c:v></c:pt>'
             '</c:numCache></c:numRef></c:val></c:ser><c:dLbls><c:showVal val="1"/>'
             '</c:dLbls></c:barChart><c:catAx><c:scaling><c:orientation val="maxMin"/>'
             '</c:scaling><c:delete val="0"/></c:catAx><c:valAx><c:delete val="1"/>'
             '<c:numFmt formatCode="#,##0" sourceLinked="0"/></c:valAx></c:plotArea>'
             '</c:chart>'
             '</c:chartSpace>')
    drawing = ('<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/'
               'spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/'
               f'2006/main" xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
               f'xmlns:r="{REL}"><xdr:twoCellAnchor><xdr:from><xdr:col>5</xdr:col><xdr:colOff>'
               '0</xdr:colOff><xdr:row>2</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:to>'
               '<xdr:col>11</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>18</xdr:row><xdr:rowOff>'
               '0</xdr:rowOff></xdr:to><xdr:graphicFrame><a:graphic><a:graphicData><c:chart '
               'r:id="rId1"/></a:graphicData></a:graphic></xdr:graphicFrame><xdr:clientData/>'
               '</xdr:twoCellAnchor><xdr:twoCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>'
               '0</xdr:colOff><xdr:row>0</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:to>'
               '<xdr:col>1</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>1</xdr:row><xdr:rowOff>0'
               '</xdr:rowOff></xdr:to><xdr:sp/><xdr:clientData/></xdr:twoCellAnchor></xdr:wsDr>')
    rels = lambda *items: ('<Relationships xmlns="http://schemas.openxmlformats.org/package/'  # noqa: E731
                           '2006/relationships">' + "".join(
                               f'<Relationship Id="{i}" Type="{REL}/{t}" Target="{p}"/>'
                               for i, t, p in items) + "</Relationships>")
    ct = "application/vnd.openxmlformats-officedocument."
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
            'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{ct}spreadsheetml.sheet.'
            'main+xml"/>' + "".join(
                f'<Override PartName="/xl/worksheets/sheet{n}.xml" ContentType="{ct}'
                'spreadsheetml.worksheet+xml"/>' for n in (1, 2))
            + f'<Override PartName="/xl/styles.xml" ContentType="{ct}spreadsheetml.styles+xml"/>'
            f'<Override PartName="/xl/drawings/drawing1.xml" ContentType="{ct}drawing+xml"/>'
            f'<Override PartName="/xl/charts/chart1.xml" ContentType="{ct}drawingml.chart+xml"/>'
            '</Types>'),
        "_rels/.rels": rels(("rId1", "officeDocument", "xl/workbook.xml")),
        "xl/workbook.xml": f'<workbook {NS}><sheets><sheet name="Lines" sheetId="1" '
                           'r:id="rId1"/><sheet name="Old" sheetId="2" state="hidden" '
                           'r:id="rId2"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": rels(("rId1", "worksheet", "worksheets/sheet1.xml"),
                                           ("rId2", "worksheet", "worksheets/sheet2.xml")),
        "xl/styles.xml": styles,
        "xl/worksheets/sheet1.xml": sheet,
        "xl/worksheets/sheet2.xml": f'<worksheet {NS}><sheetData/></worksheet>',
        "xl/worksheets/_rels/sheet1.xml.rels": rels(("rId1", "drawing",
                                                     "../drawings/drawing1.xml")),
        "xl/drawings/drawing1.xml": drawing,
        "xl/drawings/_rels/drawing1.xml.rels": rels(("rId1", "chart", "../charts/chart1.xml")),
        "xl/charts/chart1.xml": chart,
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, body in parts.items():
            z.writestr(name, body)
    return out.getvalue()


def two_page_pdf(box: str = "0 0 612 792") -> bytes:
    """A two-page PDF written by hand (no PDF library needed), each page ``box`` big."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [" + box + "] >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [" + box + "] >>"]
    body, offsets = b"%PDF-1.4\n", []
    for n, o in enumerate(objs, 1):
        offsets.append(len(body))
        body += f"{n} 0 obj {o} endobj\n".encode()
    xref = len(body)
    body += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    body += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    body += f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return body


def sandbox_runs() -> bool:
    """Whether the build sandbox starts on this host (a Spark without user namespaces
    cannot): the tests that print or draw pages need it, as the server does."""
    import tempfile
    from pathlib import Path
    from operator_api import file_build
    if not (shutil.which("bwrap") and shutil.which("pdftoppm")):
        return False
    with tempfile.TemporaryDirectory() as tmp:
        try:
            return file_build.run(Path(tmp), ["true"], timeout=60).returncode == 0
        except (FileNotFoundError, OSError):
            return False


SANDBOX = sandbox_runs()


def formula_book() -> bytes:
    """A workbook as openpyxl writes one: formulas with no stored values (the 12-09 live
    Sidia by-month workbook read blank in the viewer)."""
    rows = "".join(f'<row r="{r}"><c r="A{r}" t="inlineStr"><is><t>M{r}</t></is></c>'
                   f'<c r="B{r}"><v>{100 * r}</v></c><c r="C{r}"><f>B{r}*2</f><v></v></c></row>'
                   for r in (1, 2, 3))
    rows += '<row r="4"><c r="B4"><f>SUM(B1:B3)</f></c><c r="C4"><f>SUM(C1:C3)</f></c></row>'
    ct = "application/vnd.openxmlformats-officedocument.spreadsheetml."
    parts = {
        "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
        'content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-'
        'package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{ct}sheet.main+xml"/>'
        f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{ct}worksheet+xml"/>'
        '</Types>',
        "_rels/.rels": f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
        f'relationships"><Relationship Id="rId1" Type="{REL}/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook {NS}><sheets><sheet name="By month" sheetId="1" '
        'r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="http://schemas.openxmlformats.org/'
        f'package/2006/relationships"><Relationship Id="rId1" Type="{REL}/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f"<worksheet {NS}><sheetData>{rows}</sheetData></worksheet>",
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, body in parts.items():
            z.writestr(name, body)
    return out.getvalue()


class FileViewerRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        guard = PeopleExclusion([])
        self.backend = MockBackend()
        self.backend.people_guard = lambda: guard
        self.backend.instruct_uploads = files.UploadDesk(None)
        ana, ben = (fixture_identity("plx", [f"entra:{oid}"]) for oid in (ANA_OID, BEN_OID))
        self.ana = TestClient(create_app(self.backend, DevAuth(ana, mode="mock"),
                                         secure_cookie=False), base_url="http://testserver")
        self.ben = TestClient(create_app(self.backend, DevAuth(ben, mode="mock"),
                                         secure_cookie=False), base_url="http://testserver")
        for client in (self.ana, self.ben):
            assert client.post("/api/auth/dev-login", json={}).status_code == 200
        self.ana_key = Reader(session=ana(), mode="mock", display_name="Ana").key

    def keep(self, name: str, kind: str, data: bytes) -> str:
        return "file:" + self.backend.instruct_uploads.prepare(
            self.ana_key, name=name, kind=kind, data=data, target=None)["file_id"]

    @unittest.skipUnless(SANDBOX, "the build sandbox is not here")
    def test_a_workbook_is_laid_out_as_excel_shows_it_every_row(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(rows=n):
                handle = self.keep("Lines.xlsx", "xlsx", workbook(n))
                got = self.ana.get("/api/files/grid", params={"handle": handle})
                self.assertEqual(got.status_code, 200, got.text)
                body = got.json()
                lines, old = body["sheets"]
                self.assertTrue(old["hidden"])
                self.assertEqual(body["active"], 0)
                cells = {(r, c): (text, body["styles"][s]) for r, c, text, s, _k in lines["cells"]}
                # every data row, once, in order
                items = [t for (r, c), (t, _s) in sorted(cells.items()) if c == 0 and r >= 2]
                self.assertEqual(items, [f"MC{i:04d}" for i in range(n)])
                self.assertEqual(cells[(2, 1)], ("($1,234.50)",
                                                 {"c": "FF0000"}))
                self.assertEqual(cells[(2, 2)][0], "74.20%")
                self.assertEqual(cells[(2, 3)][0], "12/9/2025")
                head = cells[(1, 0)][1]
                self.assertEqual((head["b"], head["c"], head["bg"], head["ha"]),
                                 (True, "FFFFFF", "1F3864", "center"))
                self.assertEqual(head["bb"], "2px solid #000000")
                self.assertEqual(lines["merges"], [[0, 0, 0, 2]])
                self.assertEqual(lines["freeze"], {"rows": 2, "cols": 0})
                self.assertEqual(lines["cols"][0]["px"], 145)
                self.assertEqual(lines["rows"][0], {"i": 1, "px": 40})
                (chart,) = lines["charts"]
                self.assertEqual((chart["title"], chart["kind"]), ("Amounts", "column"))
                self.assertEqual(chart["series"][0]["values"], ["-1234.5", "101"])
                # drawn as its XML says Excel draws it (no legend element: no legend)
                self.assertEqual((chart["reverse"], chart["axes"], chart["value_format"],
                                  chart["data_labels"], chart["legend"]),
                                 (True, {"category": True, "value": False}, "#,##0", True,
                                  None))
                # what is not drawn is said
                self.assertTrue(any("Conditional formatting" in x for x in lines["notes"]))
                self.assertTrue(any("a shape or text box" in x for x in lines["notes"]))

    def test_another_readers_file_or_an_unknown_handle_reads_as_not_found(self) -> None:
        handle = self.keep("Lines.xlsx", "xlsx", workbook(3))
        for path in ("/api/files/grid", "/api/files/pages"):
            with self.subTest(path=path):
                self.assertEqual(self.ben.get(path, params={"handle": handle}).status_code, 404)
                self.assertEqual(self.ana.get(path, params={
                    "handle": "file:f_000000000000000000000000"}).status_code, 404)
                self.assertEqual(self.ana.get(path, params={"handle": "file:../x"}).status_code,
                                 404)
        self.assertEqual(self.ben.get("/api/files/pages/1", params={"handle": handle})
                         .status_code, 404)

    @unittest.skipUnless(SANDBOX, "the build sandbox is not here")
    def test_rows_past_the_first_window_are_reached_window_by_window(self) -> None:
        from unittest import mock
        from operator_api import file_pages
        handle = self.keep("Lines.xlsx", "xlsx", workbook(60))
        self.enterContext(mock.patch.object(file_pages, "GRID_ROWS", 10))
        body = self.ana.get("/api/files/grid", params={"handle": handle}).json()
        lines = body["sheets"][0]
        self.assertEqual((lines["more_from"], lines["filled_rows"]), (10, 62))
        seen = {r for r, *_ in lines["cells"]}
        start = lines["more_from"]
        while start is not None:   # every row, once, window by window; a huge end is a page
            got = self.ana.get("/api/files/grid/rows", params={
                "handle": handle, "sheet": 0, "start": start, "end": 10_000_000}).json()
            rows = {r for r, *_ in got["cells"]}
            self.assertLessEqual(len(rows), 10)
            self.assertFalse(rows & seen)
            seen |= rows
            start = got["more_from"]
        self.assertEqual(seen, set(range(62)))
        with mock.patch.object(file_pages, "GRID_CELLS", 5):   # a cell bound, rows never split
            got = self.ana.get("/api/files/grid/rows", params={
                "handle": handle, "sheet": 0, "start": 2, "end": 10_000_000}).json()
        self.assertEqual(({r for r, *_ in got["cells"]}, got["more_from"]), ({2, 3}, 4))
        self.assertEqual(self.ben.get("/api/files/grid/rows", params={
            "handle": handle, "sheet": 0, "start": 0, "end": 5}).status_code, 404)

    @unittest.skipUnless(SANDBOX, "the build sandbox is not here")
    def test_a_packed_bomb_is_refused_in_the_sandbox_never_unpacked_in_the_api(self) -> None:
        # 1.1 GiB of one repeated cell packed into ~1 MB: refused where it is read (the
        # sandbox), the API process never unpacks it
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("xl/workbook.xml", f'<workbook {NS}><sheets><sheet name="A" '
                       'sheetId="1" r:id="rId1"/></sheets></workbook>')
            with z.open("xl/worksheets/sheet1.xml", "w", force_zip64=True) as fh:
                block = b"<c/>" * (1 << 18)
                for _ in range(1100):
                    fh.write(block)
        bomb = self.keep("Bomb.xlsx", "xlsx", out.getvalue())
        from unittest import mock
        from operating import xlsx_grid as grid_reader
        with mock.patch.object(grid_reader, "read", side_effect=AssertionError("read in the API")):
            got = self.ana.get("/api/files/grid", params={"handle": bomb})
        self.assertEqual(got.status_code, 422, got.text)
        self.assertIn(got.json()["error"]["code"], ("too_large", "not_laid_out"))

    @unittest.skipUnless(SANDBOX, "the build sandbox is not here")
    def test_a_file_this_view_does_not_read_is_refused_with_why(self) -> None:
        memo = self.keep("Memo.docx", "docx", files.make("docx", "# Memo\nHello."))
        got = self.ana.get("/api/files/grid", params={"handle": memo})
        self.assertEqual(got.status_code, 422)
        self.assertIn("shown as its pages", got.json()["error"]["message"])
        broken = self.keep("Broken.xlsx", "xlsx", b"PK\x03\x04 not a zip")
        got = self.ana.get("/api/files/grid", params={"handle": broken})
        self.assertEqual((got.status_code, got.json()["error"]["code"]), (422, "not_a_workbook"))

    @unittest.skipUnless(SANDBOX, "the build sandbox or poppler is not here")
    def test_a_pdf_is_shown_page_by_page_and_no_further(self) -> None:
        handle = self.keep("Quote.pdf", "pdf", two_page_pdf())
        got = self.ana.get("/api/files/pages", params={"handle": handle})
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual((got.json()["pages"], got.json()["kind"]), (2, "pdf"))
        for page in (1, 2):
            png = self.ana.get(f"/api/files/pages/{page}", params={"handle": handle, "dpi": 72})
            self.assertEqual(png.status_code, 200)
            self.assertTrue(png.content.startswith(b"\x89PNG"))
        self.assertEqual(self.ana.get("/api/files/pages/3", params={"handle": handle})
                         .status_code, 404)

    @unittest.skipUnless(SANDBOX, "the build sandbox or poppler is not here")
    def test_a_huge_page_is_drawn_smaller_or_refused_never_whole(self) -> None:
        # 5,000 pt square at 288 dpi would be 20,000 px a side (1.2 GB of pixels): said and lowered
        big = self.keep("Big.pdf", "pdf", two_page_pdf("0 0 5000 5000"))
        got = self.ana.get("/api/files/pages/1", params={"handle": big, "dpi": 288})
        self.assertEqual(got.status_code, 200, got.text)
        self.assertLess(int(got.headers["X-Plx-Dpi"]), 288)
        self.assertIn("large", got.headers["X-Plx-Dpi-Note"])
        from PIL import Image
        wide = Image.open(io.BytesIO(got.content)).size
        self.assertLessEqual(wide[0] * wide[1], 40_000_000)
        # one the lowest zoom can't hold is refused with the download said
        giant = self.keep("Giant.pdf", "pdf", two_page_pdf("0 0 200000 200000"))
        got = self.ana.get("/api/files/pages/1", params={"handle": giant, "dpi": 48})
        self.assertEqual((got.status_code, got.json()["error"]["code"]), (422, "page_too_large"))
        self.assertEqual(self.ana.get("/api/files/pages/3", params={"handle": big})
                         .status_code, 404)

    @unittest.skipUnless(SANDBOX and shutil.which("soffice"), "LibreOffice or the sandbox is not here")
    def test_an_office_file_is_printed_to_its_pages(self) -> None:
        memo = self.keep("Memo.docx", "docx", files.make("docx", "# Memo\nHello world."))
        book = self.keep("Lines.xlsx", "xlsx", workbook(3))
        for handle, pages in ((memo, 1), (book, 2)):
            with self.subTest(handle=handle):
                got = self.ana.get("/api/files/pages", params={"handle": handle})
                self.assertEqual(got.status_code, 200, got.text)
                self.assertEqual(got.json()["pages"], pages)
                png = self.ana.get("/api/files/pages/1", params={"handle": handle, "dpi": 72})
                self.assertTrue(png.content.startswith(b"\x89PNG"))

    @unittest.skipUnless(SANDBOX and shutil.which("soffice"), "LibreOffice or the sandbox is not here")
    def test_formulas_without_stored_values_show_their_values_and_formulas(self) -> None:
        handle = self.keep("Sidia_invoiced_by_month.xlsx", "xlsx", formula_book())
        got = self.ana.get("/api/files/grid", params={"handle": handle})
        self.assertEqual(got.status_code, 200, got.text)
        cells = {(r, c): (text, rest) for r, c, text, _s, _k, *rest in got.json()["sheets"][0]["cells"]}
        self.assertEqual(cells[(0, 2)], ("200", ["=B1*2"]))
        self.assertEqual(cells[(3, 1)], ("600", ["=SUM(B1:B3)"]))
        self.assertEqual(cells[(3, 2)], ("1200", ["=SUM(C1:C3)"]))
        self.assertEqual(got.json()["sheets"][0]["notes"], [])

    @unittest.skipUnless(SANDBOX and shutil.which("soffice"), "LibreOffice or the sandbox is not here")
    def test_a_built_workbook_is_kept_with_its_formulas_values(self) -> None:
        import tempfile
        from pathlib import Path
        from operator_api import file_build
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "out").mkdir()
            (work / "out" / "by_month.xlsx").write_bytes(formula_book())
            data, why = file_build.recalculated(work, "by_month.xlsx")
            self.assertEqual(why, "")
            self.assertFalse(xlsx_grid.uncached(data))
            self.assertTrue(xlsx_grid.uncached(formula_book()))
            (work / "out" / "plain.xlsx").write_bytes(workbook(2))
            self.assertEqual(file_build.recalculated(work, "plain.xlsx"), (None, ""))


class NumberFormatTests(unittest.TestCase):
    def test_formats_print_as_excel_prints_them(self) -> None:
        cases = [("1234.5", "#,##0.00", "1,234.50"), ("0.256", "0.0%", "25.6%"),
                 ("-5", "0;-0;\"zero\"", "-5"), ("0", "0;-0;\"zero\"", "zero"),
                 ("185", '#,##0.00 "CAD"', "185.00 CAD"), ("3.5", "[$€-407] #,##0.00", "€ 3.50"),
                 ("1234567", '#,##0,"K"', "1,235K"), ("12345.678", "0.00E+00", "1.23E+04"),
                 ("45999.5", "m/d/yyyy h:mm AM/PM", "12/8/2025 12:00 PM"),
                 ("1.25", "[h]:mm:ss", "30:00:00"), ("2.5", "# ?/?", "2 1/2"),
                 ("0.333333333333", "General", "0.3333333333"),
                 ("123456789012", "General", "1.23457E+11"),
                 ("0", '_(* #,##0.00_);_(* \\(#,##0.00\\);_(* "-"??_);_(@_)', " - "),
                 ("not a number", "#,##0", "not a number")]
        for raw, code, want in cases:
            with self.subTest(raw=raw, code=code):
                self.assertEqual(xlsx_grid.format_value(raw, code)[0], want)


if __name__ == "__main__":
    unittest.main()
