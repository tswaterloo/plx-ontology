"""The editable grid's save (``/api/files/sheet``, ``operating.xlsx_edit``) at its HTTP
boundary: a workbook opened for editing with each cell's value, formula and format; the
grid's edits saved into the same package (cells, formulas, rows and columns inserted and
deleted, sheets added, renamed, hidden and deleted, widths, frozen panes, filters) with
everything else the file had kept as it was, and everything that points at moved cells
moved (charts' ranges and anchors, defined names, conditional formats, merged cells); each
save a new version kept for the saver only, the one it was made on kept too; a stale save
refused; another reader seeing nothing; an edit this does not know refused with nothing
written."""
from __future__ import annotations

import io
import re
import unittest
import unittest.mock
import zipfile
from xml.etree import ElementTree as ET

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operating import instruct_files as files
from operating import xlsx_edit, xlsx_grid
from operator_api.app import create_app
from operator_api.auth import DevAuth, Reader, fixture_identity
from operator_api.mock import MockBackend

ANA_OID = "20000000-2222-4333-8444-555555555555"
BEN_OID = "21000000-2222-4333-8444-555555555555"
NS = ('xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
      'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
      'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
      'xmlns:x14ac="http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac" '
      'mc:Ignorable="x14ac"')
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
M = xlsx_grid.M
C = xlsx_grid.C
XDR = xlsx_grid.XDR
CUSTOMERS = ("Acme", "Borealis", "Cobalt", "Dunmore", "Eastline")


def book(n: int) -> bytes:
    """November revenue by customer as a model writes it: a bold header row on a fill,
    ``n`` customers with money in a currency format, a shared-formula share column, a SUM
    total, the header frozen, an autofilter, a defined name, a data bar over the amounts, a
    bar chart over the customers and amounts, and a second sheet whose formula reads the
    first."""
    styles = (
        f'<styleSheet {NS}><numFmts count="1"><numFmt numFmtId="164" '
        'formatCode="&quot;$&quot;#,##0.00"/></numFmts>'
        '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts>'
        '<fills count="3"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill><fill><patternFill '
        'patternType="solid"><fgColor rgb="FF1F3864"/></patternFill></fill></fills>'
        '<borders count="1"><border/></borders>'
        '<cellXfs count="4"><xf/><xf fontId="1" fillId="2"/><xf numFmtId="164"/>'
        '<xf numFmtId="10"/></cellXfs></styleSheet>')
    rows = ['<row r="1" ht="24" customHeight="1">' + "".join(
        f'<c r="{c}1" s="1" t="s"><v>{i}</v></c>' for i, c in enumerate("ABC")) + "</row>"]
    shared = ["Customer", "Amount", "Share"]
    last = n + 1
    for i in range(n):
        r = i + 2
        shared.append(CUSTOMERS[i % 5] + f" {i}")
        share = (f'<f t="shared" ref="C2:C{last}" si="0">B2/SUM($B$2:$B${last})</f>' if i == 0
                 else '<f t="shared" si="0"/>')
        rows.append(f'<row r="{r}"><c r="A{r}" t="s"><v>{len(shared) - 1}</v></c>'
                    f'<c r="B{r}" s="2"><v>{1000 + 100 * i}</v></c>'
                    f'<c r="C{r}" s="3">{share}<v>0.1</v></c></row>')
    rows.append(f'<row r="{last + 1}"><c r="A{last + 1}" t="inlineStr"><is><r><rPr><b/></rPr>'
                f'<t>Total</t></r></is></c><c r="B{last + 1}" s="2"><f>SUM(B2:B{last})</f>'
                f'<v>{sum(1000 + 100 * i for i in range(n))}</v></c></row>')
    sheet = (f'<worksheet {NS}><dimension ref="A1:C{last + 1}"/><sheetViews><sheetView '
             'workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
             'state="frozen"/><selection pane="bottomLeft" activeCell="B3" sqref="B3"/>'
             '</sheetView></sheetViews><sheetFormatPr defaultRowHeight="15" '
             'x14ac:dyDescent="0.25"/><cols><col min="1" max="1" width="24" customWidth="1"/>'
             '<col min="2" max="3" width="14" customWidth="1"/></cols><sheetData>'
             + "".join(rows) + f'</sheetData><autoFilter ref="A1:C{last}"/>'
             f'<conditionalFormatting sqref="B2:B{last}"><cfRule type="dataBar" priority="1">'
             '<dataBar><cfvo type="min"/><cfvo type="max"/><color rgb="FF638EC6"/></dataBar>'
             '</cfRule></conditionalFormatting><pageMargins left="0.7" right="0.7" top="0.75" '
             'bottom="0.75" header="0.3" footer="0.3"/><drawing r:id="rId1"/></worksheet>')
    pts = lambda vals: "".join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>'   # noqa: E731
                               for i, v in enumerate(vals))
    chart = ('<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
             'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart>'
             '<c:title><c:tx><c:rich><a:p><a:r><a:t>November revenue</a:t></a:r></a:p>'
             '</c:rich></c:tx></c:title><c:plotArea><c:barChart><c:barDir val="bar"/>'
             '<c:grouping val="clustered"/><c:ser><c:idx val="0"/><c:order val="0"/><c:tx>'
             '<c:strRef><c:f>Revenue!$B$1</c:f><c:strCache><c:ptCount val="1"/><c:pt idx="0">'
             '<c:v>Amount</c:v></c:pt></c:strCache></c:strRef></c:tx><c:cat><c:strRef>'
             f'<c:f>Revenue!$A$2:$A${last}</c:f><c:strCache><c:ptCount val="{n}"/>'
             + pts(shared[3:]) + '</c:strCache></c:strRef></c:cat><c:val><c:numRef>'
             f'<c:f>Revenue!$B$2:$B${last}</c:f><c:numCache><c:formatCode>General'
             f'</c:formatCode><c:ptCount val="{n}"/>'
             + pts([1000 + 100 * i for i in range(n)]) + '</c:numCache></c:numRef></c:val>'
             '</c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>')
    drawing = ('<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/'
               'spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/'
               f'2006/main" xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
               f'xmlns:r="{REL}"><xdr:twoCellAnchor><xdr:from><xdr:col>4</xdr:col><xdr:colOff>'
               '0</xdr:colOff><xdr:row>1</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:to>'
               '<xdr:col>10</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>16</xdr:row><xdr:rowOff>'
               '0</xdr:rowOff></xdr:to><xdr:graphicFrame macro=""><xdr:nvGraphicFramePr>'
               '<xdr:cNvPr id="2" name="Chart 1"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr>'
               '<xdr:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/></xdr:xfrm><a:graphic>'
               '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
               '<c:chart r:id="rId1"/></a:graphicData></a:graphic></xdr:graphicFrame>'
               '<xdr:clientData/></xdr:twoCellAnchor></xdr:wsDr>')
    rels = lambda *items: ('<Relationships xmlns="http://schemas.openxmlformats.org/package/'  # noqa: E731
                           '2006/relationships">' + "".join(
                               f'<Relationship Id="{i}" Type="{REL}/{t}" Target="{p}"/>'
                               for i, t, p in items) + "</Relationships>")
    ct = "application/vnd.openxmlformats-officedocument."
    sst = (f'<sst {NS} count="{len(shared)}" uniqueCount="{len(shared)}">'
           + "".join(f"<si><t>{s}</t></si>" for s in shared) + "</sst>")
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
            'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{ct}spreadsheetml.sheet.'
            'main+xml"/>' + "".join(
                f'<Override PartName="/xl/worksheets/sheet{k}.xml" ContentType="{ct}'
                'spreadsheetml.worksheet+xml"/>' for k in (1, 2))
            + f'<Override PartName="/xl/styles.xml" ContentType="{ct}spreadsheetml.styles+xml"/>'
            f'<Override PartName="/xl/sharedStrings.xml" ContentType="{ct}spreadsheetml.'
            'sharedStrings+xml"/>'
            f'<Override PartName="/xl/drawings/drawing1.xml" ContentType="{ct}drawing+xml"/>'
            f'<Override PartName="/xl/charts/chart1.xml" ContentType="{ct}drawingml.chart+xml"/>'
            '</Types>'),
        "_rels/.rels": rels(("rId1", "officeDocument", "xl/workbook.xml")),
        "xl/workbook.xml": (f'<workbook {NS}><bookViews><workbookView activeTab="0"/>'
                            '</bookViews><sheets><sheet name="Revenue" sheetId="1" r:id="rId1"/>'
                            '<sheet name="Notes" sheetId="2" r:id="rId2"/></sheets>'
                            '<definedNames><definedName name="Amounts">'
                            f'Revenue!$B$2:$B${last}</definedName><definedName '
                            'name="_xlnm._FilterDatabase" localSheetId="0" hidden="1">'
                            f'Revenue!$A$1:$C${last}</definedName></definedNames>'
                            '<calcPr calcId="191029"/></workbook>'),
        "xl/_rels/workbook.xml.rels": rels(("rId1", "worksheet", "worksheets/sheet1.xml"),
                                           ("rId2", "worksheet", "worksheets/sheet2.xml"),
                                           ("rId3", "styles", "styles.xml"),
                                           ("rId4", "sharedStrings", "sharedStrings.xml")),
        "xl/styles.xml": styles,
        "xl/sharedStrings.xml": sst,
        "xl/worksheets/sheet1.xml": sheet,
        "xl/worksheets/sheet2.xml": (f'<worksheet {NS}><sheetData><row r="1"><c r="A1" '
                                     't="inlineStr"><is><t>Top customer amount</t></is></c>'
                                     '<c r="B1" s="2"><f>Revenue!B2</f><v>1000</v></c></row>'
                                     '</sheetData></worksheet>'),
        "xl/worksheets/_rels/sheet1.xml.rels": rels(("rId1", "drawing",
                                                     "../drawings/drawing1.xml")),
        "xl/drawings/drawing1.xml": drawing,
        "xl/drawings/_rels/drawing1.xml.rels": rels(("rId1", "chart", "../charts/chart1.xml")),
        "xl/charts/chart1.xml": chart,
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in parts.items():
            z.writestr(name, body)
    return out.getvalue()


def cells_of(sheet: dict) -> dict[tuple[int, int], list]:
    return {(c[0], c[1]): list(c) for c in sheet["cells"]}


def shifted(cells: dict, at: int, n: int) -> dict:
    """The grid's cells after ``n`` rows inserted at ``at`` (as the grid moves them)."""
    out = {}
    for (r, c), cell in cells.items():
        nr = r + n if r >= at else r
        out[(nr, c)] = [nr, c, *cell[2:]]
    return out


def part(data: bytes, name: str) -> bytes:
    return zipfile.ZipFile(io.BytesIO(data)).read(name)


class SheetEditTests(unittest.TestCase):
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

    def keep(self, data: bytes, name: str = "November revenue by customer.xlsx") -> str:
        return "file:" + self.backend.instruct_uploads.prepare(
            self.ana_key, name=name, kind="xlsx", data=data, target=None)["file_id"]

    def open(self, handle: str, client=None) -> dict:
        got = (client or self.ana).get("/api/files/sheet", params={"handle": handle})
        self.assertEqual(got.status_code, 200, got.text)
        return got.json()

    def save(self, handle: str, base: str, edit: dict, status: int = 200, client=None):
        got = (client or self.ana).post("/api/files/sheet/save",
                                        json={"handle": handle, "base": base, "edit": edit})
        self.assertEqual(got.status_code, status, got.text)
        return got.json()

    def download(self, url: str) -> bytes:
        got = self.ana.get(url)
        self.assertEqual(got.status_code, 200)
        return got.content

    def test_opened_for_editing_with_values_formulas_and_formats(self) -> None:
        handle = self.keep(book(3))
        body = self.open(handle)
        self.assertEqual((body["head"], body["kind"], body["editable"]), (handle, "xlsx", True))
        rev, notes = body["sheets"]
        self.assertEqual((rev["id"], rev["name"], notes["name"]), ("s0", "Revenue", "Notes"))
        cells = cells_of(rev)
        self.assertEqual(cells[(1, 1)], [1, 1, "n", 1000, None, 2])
        self.assertEqual(cells[(0, 0)], [0, 0, "s", "Customer", None, 1])
        # a shared formula written out for each cell it covers
        self.assertEqual([cells[(r, 2)][4] for r in (1, 2, 3)],
                         ["B2/SUM($B$2:$B$4)", "B3/SUM($B$2:$B$4)", "B4/SUM($B$2:$B$4)"])
        self.assertEqual(cells[(4, 1)][4], "SUM(B2:B4)")
        self.assertEqual(body["formats"][2], '"$"#,##0.00')
        self.assertTrue(body["styles"][1].get("b"))
        self.assertEqual(rev["freeze"], {"rows": 1, "cols": 0})
        self.assertEqual(rev["filter"], "A1:C4")
        refs = rev["charts"][0]["series"][0]["refs"]
        self.assertEqual(refs, {"name": "Revenue!$B$1", "categories": "Revenue!$A$2:$A$4",
                                "values": "Revenue!$B$2:$B$4"})

    def test_edits_insert_rows_and_sheets_saved_into_the_same_package(self) -> None:
        original = book(3)
        handle = self.keep(original)
        body = self.open(handle)
        rev = body["sheets"][0]
        # two rows inserted above the third customer, one filled; an amount changed and
        # the total recalculated as the grid computed it; a new sheet; Notes renamed
        cells = shifted(cells_of(rev), 3, 2)
        cells[(3, 0)] = [3, 0, "s", "Fjord 9", None, 0]
        cells[(3, 1)] = [3, 1, "n", 2500, None, 2]
        cells[(1, 1)][3] = 1234.5
        cells[(6, 1)] = [6, 1, "n", 1234.5 + 1100 + 2500 + 1200, "SUM(B2:B6)", 2]
        edit = {"sheets": [
            {"id": "s0", "name": "Revenue", "cells": list(cells.values()),
             "merges": [], "freeze": {"rows": 1, "cols": 0}, "filter": "A1:C6",
             "widths": {"0": 250}},
            {"id": "s1", "name": "Summary", "cells": [
                [0, 0, "s", "Top customer amount", None, 0], [0, 1, "n", 1234.5, "Revenue!B2", 2]]},
            {"id": "x9", "name": "Working", "new": True,
             "cells": [[0, 0, "s", "  spaced & <odd>  ", None, 0],
                       [1, 0, "n", 2469, "Revenue!B2*2", 0], [2, 0, "b", True, None, 0]]}],
            "ops": [{"op": "insert_rows", "sheet": "s0", "at": 3, "n": 2}]}
        saved = self.save(handle, handle, edit)
        self.assertNotEqual(saved["handle"], handle)
        data = self.download(saved["download_url"])
        # parts the edit never touched are byte for byte the same
        for name in ("xl/styles.xml", "xl/sharedStrings.xml", "_rels/.rels"):
            self.assertEqual(part(data, name), part(original, name), name)
        shown = xlsx_grid.read(data, "x.xlsx")
        self.assertEqual([s["name"] for s in shown["sheets"]], ["Revenue", "Summary", "Working"])
        again = self.open(handle)
        self.assertEqual(again["head"], saved["handle"])
        got = cells_of(again["sheets"][0])
        self.assertEqual(got[(1, 1)][2:], ["n", 1234.5, None, 2])
        self.assertEqual(got[(3, 0)][2:4], ["s", "Fjord 9"])
        self.assertNotIn((4, 0), got)                              # inserted, left empty
        self.assertEqual(got[(5, 0)][3], "Cobalt 2")              # moved down two rows
        self.assertEqual(got[(5, 2)][4], "B4/SUM($B$2:$B$4)")    # the grid's formula, kept
        self.assertEqual(got[(6, 1)][2:], ["n", 6034.5, "SUM(B2:B6)", 2])
        work = cells_of(again["sheets"][2])
        self.assertEqual(work[(0, 0)][3], "  spaced & <odd>  ")
        self.assertEqual(work[(1, 0)][2:5], ["n", 2469, "Revenue!B2*2"])
        self.assertEqual(work[(2, 0)][2:4], ["b", True])
        # the rich text total label was not changed: copied as it was
        sheet1 = part(data, "xl/worksheets/sheet1.xml").decode()
        self.assertIn("<rPr><b/></rPr>", sheet1)
        # the file's own namespace declarations kept (mc:Ignorable still names x14ac)
        self.assertIn('xmlns:x14ac=', sheet1)
        self.assertIn('mc:Ignorable="x14ac"', sheet1)
        # what points at the moved rows moved with them
        wb = part(data, "xl/workbook.xml").decode()
        self.assertIn("Revenue!$B$2:$B$6</definedName>", wb)
        self.assertIn('fullCalcOnLoad="1"', wb)
        self.assertIn('sqref="B2:B6"', sheet1)
        self.assertIn('<autoFilter ref="A1:C6"/>', sheet1)
        chart = part(data, "xl/charts/chart1.xml").decode()
        self.assertIn("Revenue!$A$2:$A$6", chart)
        self.assertIn("Revenue!$B$2:$B$6", chart)
        drawing = ET.fromstring(part(data, "xl/drawings/drawing1.xml"))
        self.assertEqual(drawing.find(f".//{XDR}to/{XDR}row").text, "18")
        # the chart's cached points are the saved values (a preview that does not
        # calculate shows them): five points, the inserted row's among them
        series = shown["sheets"][0]["charts"][0]["series"][0]
        self.assertEqual(series["values"], ["1234.5", "1100", "2500", "", "1200"])
        self.assertEqual(series["categories"][:3], ["Acme 0", "Borealis 1", "Fjord 9"])
        # the width the person dragged, in Excel's unit
        self.assertIn('<col min="1" max="1" width="35', sheet1)
        # the version it was made on is still there
        self.assertEqual([v["saved"] for v in saved["versions"]], [False, True])
        self.assertEqual(self.download(saved["versions"][0]["download_url"]), original)

    def test_a_chart_without_caches_gets_them_and_text_categories_are_text(self) -> None:
        # as openpyxl writes a chart: categories as a number range over text, no caches
        data = book(3)
        src = zipfile.ZipFile(io.BytesIO(data))
        chart = src.read("xl/charts/chart1.xml").decode()
        chart = re.sub(r"<c:cat><c:strRef><c:f>([^<]+)</c:f>.*?</c:strRef></c:cat>",
                       r"<c:cat><c:numRef><c:f>\1</c:f></c:numRef></c:cat>", chart)
        chart = re.sub(r"<c:numCache>.*?</c:numCache>", "", chart)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            for name in src.namelist():
                z.writestr(name, chart if name == "xl/charts/chart1.xml" else src.read(name))
        handle = self.keep(out.getvalue())
        cells = cells_of(self.open(handle)["sheets"][0])
        cells[(1, 1)][3] = 1000.1 + 0.2       # a sum the grid computed: 1000.3000000000001
        saved = self.save(handle, handle, {"sheets": [
            {"id": "s0", "name": "Revenue", "cells": list(cells.values())},
            {"id": "s1", "name": "Notes"}]})
        data = self.download(saved["download_url"])
        series = xlsx_grid.read(data, "x.xlsx")["sheets"][0]["charts"][0]["series"][0]
        self.assertEqual(series["categories"], ["Acme 0", "Borealis 1", "Cobalt 2"])
        self.assertEqual(series["values"], ["1000.3", "1100", "1200"])
        self.assertIn("<v>1000.3</v>", part(data, "xl/worksheets/sheet1.xml").decode())

    def test_a_number_format_typed_into_a_cell_is_kept_as_a_new_cell_format(self) -> None:
        handle = self.keep(book(2))
        cells = cells_of(self.open(handle)["sheets"][0])
        # a date and a percent typed under the table, onto cells with the money format
        cells[(5, 1)] = [5, 1, "n", 46357, None, [2, "m/d/yyyy"]]
        cells[(6, 1)] = [6, 1, "n", 0.125, None, [2, "0.0%"]]
        cells[(7, 1)] = [7, 1, "n", 0.5, None, [2, "0.0%"]]
        saved = self.save(handle, handle, {"sheets": [
            {"id": "s0", "name": "Revenue", "cells": list(cells.values())},
            {"id": "s1", "name": "Notes"}]})
        data = self.download(saved["download_url"])
        texts = {(c[0], c[1]): c[2] for c in xlsx_grid.read(data, "x.xlsx")["sheets"][0]["cells"]}
        self.assertEqual((texts[(5, 1)], texts[(6, 1)], texts[(7, 1)]),
                         ("12/1/2026", "12.5%", "50.0%"))
        styles = part(data, "xl/styles.xml").decode()
        self.assertEqual(styles.count('formatCode="0.0%"'), 1)        # added once
        self.assertIn('<cellXfs count="6">', styles)
        again = cells_of(self.open(handle)["sheets"][0])
        self.assertEqual(again[(1, 1)][5], 2)                          # the others keep theirs

    def test_formatting_a_person_gives_cells_is_saved_as_excel_keeps_it(self) -> None:
        handle = self.keep(book(2))
        body = self.open(handle)
        cells = cells_of(body["sheets"][0])
        look = {"f": "Calibri", "sz": 11, "b": True, "c": "FF0000", "bg": "FFF2CC",
                "bb": "2px solid #000000", "ha": "center", "wrap": True}
        cells[(1, 0)][5] = [0, None, look]
        cells[(2, 0)][5] = [0, None, look]                    # the same look: one format
        # the header made italic and a different size, its bold, white and fill kept
        header = {**body["styles"][1], "i": True, "sz": 14}
        cells[(0, 0)][5] = [1, None, header]
        # a number format and a look together, on a money cell
        cells[(1, 1)][5] = [2, "0.0%", {"f": "Arial", "sz": 11, "i": True}]
        saved = self.save(handle, handle, {"sheets": [
            {"id": "s0", "name": "Revenue", "cells": list(cells.values())},
            {"id": "s1", "name": "Notes"}]})
        again = self.open(handle)
        got = cells_of(again["sheets"][0])
        st = again["styles"]
        self.assertEqual(got[(1, 0)][5], got[(2, 0)][5])
        self.assertEqual({k: st[got[(1, 0)][5]].get(k) for k in look if k not in ("f", "sz")},
                         {k: v for k, v in look.items() if k not in ("f", "sz")})
        self.assertEqual({k: st[got[(0, 0)][5]].get(k) for k in ("b", "i", "sz", "c", "bg")},
                         {"b": True, "i": True, "sz": 14.0, "c": "FFFFFF", "bg": "1F3864"})
        money = st[got[(1, 1)][5]]
        self.assertEqual((money.get("f"), money.get("i"), again["formats"][got[(1, 1)][5]]),
                         ("Arial", True, "0.0%"))
        self.assertEqual(got[(3, 1)][5], 2)                     # untouched cells keep theirs
        styles = part(self.download(saved["download_url"]), "xl/styles.xml").decode()
        self.assertEqual(styles.count('rgb="FFFFF2CC"'), 1)
        # a look Excel does not keep is refused, nothing written
        for bad in ({"b": "yes"}, {"c": "red"}, {"bt": "9px wavy #000000"}, {"glow": True},
                    {"ha": "middle"}):
            with self.subTest(look=bad):
                cells[(1, 0)][5] = [0, None, bad]
                refused = self.save(handle, saved["handle"], {"sheets": [
                    {"id": "s0", "name": "Revenue", "cells": list(cells.values())},
                    {"id": "s1", "name": "Notes"}]}, status=422)
                self.assertEqual(refused["error"]["code"], "bad_edit")
        self.assertEqual(len(self.open(handle)["versions"]), 2)

    def test_a_cleared_look_with_a_number_format_and_any_order_of_cells_save_the_same(self) -> None:
        original = book(2)
        mixed = {(0, 0): [1, "0.0%", {}],                     # the header cleared, a percent
                 (0, 1): [1, "0.0%", {"i": True}],            # the header italic only, a percent
                 (1, 1): [2, "0.0%"],                          # a percent on money
                 (2, 1): [2, "0.0%"],
                 (1, 0): [0, None, {"b": True}],
                 (2, 0): [1, "0.0%", {}]}
        from operating import xlsx_edit
        name = "November revenue by customer.xlsx"
        opened = cells_of(xlsx_edit.editable(original, name)["sheets"][0])
        results = []
        for order in (list(mixed), list(reversed(mixed))):
            cells = {k: list(v) for k, v in opened.items()}
            for key in order:
                cells[key][5] = mixed[key]
            sent = [cells[k] for k in order] + [c for k, c in cells.items() if k not in mixed]
            data, _notes = xlsx_edit.save(original, name, {"sheets": [
                {"id": "s0", "name": "Revenue", "cells": sent}, {"id": "s1", "name": "Notes"}]})
            again = xlsx_edit.editable(data, name)
            got = cells_of(again["sheets"][0])
            results.append({k: (again["styles"][got[k][5]], again["formats"][got[k][5]])
                            for k in mixed})
        self.assertEqual(results[0], results[1])
        cleared, fmt = results[0][(0, 0)]
        self.assertEqual(fmt, "0.0%")
        self.assertFalse({"b", "i", "c", "bg"} & set(cleared), cleared)
        italic, fmt = results[0][(0, 1)]
        self.assertEqual((fmt, italic.get("i"), italic.get("b"), italic.get("bg")),
                         ("0.0%", True, None, None))
        self.assertEqual(results[0][(1, 0)][0].get("b"), True)
        self.assertEqual(results[0][(1, 1)], results[0][(2, 1)])
        self.assertEqual(results[0][(0, 0)], results[0][(2, 0)])

    def test_a_filter_set_in_the_grid_is_saved_as_excel_keeps_it(self) -> None:
        handle = self.keep(book(5))
        rev = self.open(handle)["sheets"][0]
        # keep two customers by value, and amounts over 1,100 (columns counted from A)
        flt = {"ref": "A1:C6", "columns": [
            {"colId": 0, "filters": {"filters": ["Acme 0", "Cobalt 2"]}},
            {"colId": 1, "customFilters": {"customFilters": [
                {"operator": "greaterThan", "val": 1100}]}}], "hidden": [2, 4, 5]}
        saved = self.save(handle, handle, {"sheets": [
            {"id": "s0", "name": "Revenue", "cells": rev["cells"], "filter": flt,
             "hidden_rows": []}, {"id": "s1", "name": "Notes"}]})
        sheet1 = part(self.download(saved["download_url"]), "xl/worksheets/sheet1.xml").decode()
        self.assertIn('<autoFilter ref="A1:C6"><filterColumn colId="0"><filters><filter '
                      'val="Acme 0"/><filter val="Cobalt 2"/></filters></filterColumn>'
                      '<filterColumn colId="1"><customFilters><customFilter '
                      'operator="greaterThan" val="1100"/></customFilters></filterColumn>'
                      '</autoFilter>', sheet1)
        hidden = sorted(int(m) for m in re.findall(r'<row r="(\d+)"[^>]*hidden="1"', sheet1))
        self.assertEqual(hidden, [3, 5, 6])        # rows the criteria hide, as Excel saves them
        again = self.open(handle)["sheets"][0]
        # read back as the file keeps it (a condition's value is the file's text)
        self.assertEqual(again["filter_columns"], [
            {"colId": 0, "filters": {"filters": ["Acme 0", "Cobalt 2"]}},
            {"colId": 1, "customFilters": {"customFilters": [
                {"operator": "greaterThan", "val": "1100"}]}}])
        # a filter whose criteria this grid does not apply is said, and kept as it was
        self.save(handle, saved["handle"], {"sheets": [
            {"id": "s0", "name": "Revenue", "cells": rev["cells"],
             "filter": {"ref": "A1:C6", "columns": [{"colId": 9, "filters": {}}]}},
            {"id": "s1", "name": "Notes"}]}, status=422)

    def test_deleted_rows_and_sheets_take_what_points_at_them(self) -> None:
        handle = self.keep(book(3))
        rev = self.open(handle)["sheets"][0]
        cells = {}
        for (r, c), cell in cells_of(rev).items():
            if r in (1, 2, 3):
                continue
            nr = r - 3 if r > 3 else r
            cells[(nr, c)] = [nr, c, *cell[2:]]
        cells[(1, 1)] = [1, 1, "n", 0, "SUM(#REF!)", 2]
        edit = {"sheets": [{"id": "s0", "name": "Revenue", "cells": list(cells.values())}],
                "deleted": ["s1"],
                "ops": [{"op": "delete_rows", "sheet": "s0", "at": 1, "n": 3}]}
        saved = self.save(handle, handle, edit)
        data = self.download(saved["download_url"])
        names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        self.assertNotIn("xl/worksheets/sheet2.xml", names)
        wb = part(data, "xl/workbook.xml").decode()
        self.assertNotIn("Notes", wb)
        self.assertIn(">#REF!</definedName>", wb)                  # every amount deleted
        sheet1 = part(data, "xl/worksheets/sheet1.xml").decode()
        self.assertNotIn("conditionalFormatting", sheet1)            # its cells are gone
        self.assertIn("#REF!", part(data, "xl/charts/chart1.xml").decode())
        ct = part(data, "[Content_Types].xml").decode()
        self.assertNotIn("sheet2.xml", ct)
        xlsx_grid.read(data, "x.xlsx")

    def test_every_row_kept_at_any_size(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(rows=n):
                handle = self.keep(book(n), f"Revenue {n}.xlsx")
                rev = self.open(handle)["sheets"][0]
                # a row inserted below the first customer: inside the chart's range when
                # there is a second (Excel widens a range a row goes into, and moves one a
                # row goes in above)
                cells = shifted(cells_of(rev), 2, 1)
                cells[(2, 0)] = [2, 0, "s", "New second", None, 0]
                cells[(2, 1)] = [2, 1, "n", 1, None, 2]
                edit = {"sheets": [{"id": "s0", "name": "Revenue",
                                    "cells": list(cells.values())},
                                   {"id": "s1", "name": "Notes"}],
                        "ops": [{"op": "insert_rows", "sheet": "s0", "at": 2, "n": 1}]}
                saved = self.save(handle, handle, edit)
                again = cells_of(self.open(handle)["sheets"][0])
                self.assertEqual(sum(1 for (r, c) in again if c == 0), n + 3)
                self.assertEqual([again[(r, 0)][3] for r in [1, *range(3, n + 2)]],
                                 [CUSTOMERS[i % 5] + f" {i}" for i in range(n)])
                data = self.download(saved["download_url"])
                pts = xlsx_grid.read(data, "x.xlsx")["sheets"][0]["charts"][0]["series"][0]
                self.assertEqual(len(pts["values"]), n + 1 if n > 1 else 1)
                self.assertEqual(pts["values"][:2], ["1000", "1"] if n > 1 else ["1000"])

    def test_a_stale_save_is_refused_and_nothing_is_written(self) -> None:
        handle = self.keep(book(2))
        body = self.open(handle)
        edit = {"sheets": [{"id": "s0", "name": "Revenue",
                            "cells": body["sheets"][0]["cells"]}, {"id": "s1", "name": "Notes"}]}
        first = self.save(handle, handle, edit)
        refused = self.save(handle, handle, edit, status=409)
        self.assertEqual(refused["error"]["code"], "changed")
        self.assertEqual(len(self.open(handle)["versions"]), 2)
        self.assertEqual(self.open(handle)["head"], first["handle"])

    def test_a_save_that_changes_nothing_keeps_no_new_version(self) -> None:
        handle = self.keep(book(2))
        self.open(handle)
        same = {"sheets": [{"id": "s0", "name": "Revenue", "hidden": False},
                           {"id": "s1", "name": "Notes"}], "ops": [], "deleted": [], "active": 1}
        got = self.save(handle, handle, same, status=422)
        self.assertEqual(got["error"]["code"], "unchanged")
        self.assertEqual(len(self.open(handle)["versions"]), 1)
        self.assertEqual(self.open(handle)["head"], handle)
        # a sheet renamed, hidden or moved is a change, said by its name alone
        for edit in ({"sheets": [{"id": "s0", "name": "Revenue 2026"}, {"id": "s1", "name": "Notes"}]},
                     {"sheets": [{"id": "s0", "name": "Revenue"},
                                 {"id": "s1", "name": "Notes", "hidden": True}]},
                     {"sheets": [{"id": "s1", "name": "Notes"}, {"id": "s0", "name": "Revenue"}]}):
            with self.subTest(edit=str(edit)[:90]):
                head = self.open(handle)["head"]
                saved = self.save(handle, head, edit)
                self.assertNotEqual(saved["handle"], head)
        self.assertEqual(len(self.open(handle)["versions"]), 4)

    def test_restore_makes_an_earlier_version_the_newest(self) -> None:
        original = book(2)
        handle = self.keep(original)
        body = self.open(handle)
        cells = cells_of(body["sheets"][0])
        cells[(1, 1)][3] = 5
        saved = self.save(handle, handle, {"sheets": [
            {"id": "s0", "name": "Revenue", "cells": list(cells.values())},
            {"id": "s1", "name": "Notes"}]})
        got = self.ana.post("/api/files/sheet/restore", json={
            "handle": handle, "base": saved["handle"], "version": handle})
        self.assertEqual(got.status_code, 200, got.text)
        back = got.json()
        self.assertEqual(self.download(back["download_url"]), original)
        self.assertEqual(len(back["versions"]), 3)
        self.assertEqual(cells_of(self.open(handle)["sheets"][0])[(1, 1)][3], 1000)
        bad = self.ana.post("/api/files/sheet/restore", json={
            "handle": handle, "base": back["handle"], "version": "file:f_" + "0" * 24})
        self.assertEqual(bad.status_code, 404)

    def test_another_reader_opens_and_saves_nothing(self) -> None:
        handle = self.keep(book(2))
        body = self.open(handle)
        self.assertEqual(self.ben.get("/api/files/sheet", params={"handle": handle}).status_code,
                         404)
        edit = {"sheets": [{"id": "s0", "name": "Revenue", "cells": body["sheets"][0]["cells"]},
                           {"id": "s1", "name": "Notes"}]}
        self.save(handle, handle, edit, status=404, client=self.ben)
        got = self.ben.post("/api/files/sheet/restore",
                            json={"handle": handle, "base": handle, "version": handle})
        self.assertEqual(got.status_code, 404)
        mine = self.save(handle, handle, edit)
        # Ana's new version is hers alone, by its own handle too
        self.assertEqual(self.ben.get("/api/files/sheet",
                                      params={"handle": mine["handle"]}).status_code, 404)
        self.assertEqual(self.ben.get(mine["download_url"]).status_code, 404)

    def test_an_edit_this_does_not_save_is_refused_and_nothing_is_written(self) -> None:
        handle = self.keep(book(2))
        cells = self.open(handle)["sheets"][0]["cells"]
        keep = {"id": "s1", "name": "Notes"}
        bad = [
            ({"sheets": [{"id": "s0", "name": "Revenue", "cells": cells}, keep],
              "ops": [{"op": "move_rows", "sheet": "s0", "at": 1, "n": 1}]}, "bad_edit"),
            ({"sheets": [{"id": "s0", "name": "Rev/2", "cells": cells}, keep]}, "bad_sheet_name"),
            ({"sheets": [{"id": "s0", "name": "Revenue", "cells": cells},
                         {"id": "s1", "name": "revenue"}]}, "bad_sheet_name"),
            ({"sheets": [{"id": "s0", "name": "Revenue",
                          "cells": [[0, 0, "n", "12", None, 0]]}, keep]}, "bad_edit"),
            ({"sheets": [{"id": "s0", "name": "Revenue",
                          "cells": [[2_000_000, 0, "n", 1, None, 0]]}, keep]}, "bad_edit"),
            ({"sheets": [{"id": "s0", "name": "Revenue",
                          "cells": [[0, 0, "n", 1, None, 99]]}, keep]}, "bad_edit"),
            ({"sheets": [{"id": "s0", "name": "Revenue", "cells": cells, "style": {}}, keep]},
             "bad_edit"),
            ({"sheets": [{"id": "s7", "name": "Ghost", "cells": []}]}, "bad_edit"),
            ({"sheets": [{"id": "s0", "name": "Revenue", "hidden": True},
                          {"id": "s1", "name": "Notes", "hidden": True}]}, "bad_edit"),
            # a sheet the edit does not name is never dropped: the save is refused
            ({"sheets": [{"id": "s0", "name": "Revenue", "cells": cells}]}, "sheets_missing"),
            ({"sheets": [{"id": "s0", "name": "Revenue"}, keep], "deleted": ["s1"]}, "bad_edit"),
            ({"sheets": [], "ops": []}, "bad_edit"),
            ({"sheets": [{"id": "s0", "name": "Revenue"}, keep], "macros": 1}, "bad_edit"),
        ]
        for edit, code in bad:
            with self.subTest(edit=str(edit)[:80]):
                got = self.save(handle, handle, edit, status=422)
                self.assertEqual(got["error"]["code"], code)
        self.assertEqual(len(self.open(handle)["versions"]), 1)
        csv = "file:" + self.backend.instruct_uploads.prepare(
            self.ana_key, name="list.csv", kind="csv", data=b"a,b\n1,2\n", target=None)["file_id"]
        got = self.ana.get("/api/files/sheet", params={"handle": csv})
        self.assertEqual((got.status_code, got.json()["error"]["code"]), (422, "not_editable"))


    def test_the_save_body_is_read_only_after_sign_in_and_is_bounded(self) -> None:
        from operator_api import sheet_api
        handle = self.keep(book(2))
        stranger = TestClient(self.ana.app, base_url="http://testserver")   # no sign-in
        big = {"handle": handle, "base": handle,
               "edit": {"sheets": [{"id": "s0", "name": "x" * 4000}]}}
        with unittest.mock.patch.object(sheet_api, "SAVE_BODY_MAX", 2048):
            self.assertEqual(stranger.post("/api/files/sheet/save", json=big).status_code, 401)
            got = self.ana.post("/api/files/sheet/save", json=big)
            self.assertEqual((got.status_code, got.json()["error"]["code"]), (413, "too_large"))
        self.assertEqual(len(self.open(handle)["versions"]), 1)

    def test_a_save_overtaken_by_another_keeps_no_file(self) -> None:
        from operator_api import sheet_api
        handle = self.keep(book(2))
        body = self.open(handle)
        edit = {"handle": handle, "base": handle,
                "edit": {"sheets": [{"id": "s0", "name": "Revenue",
                                     "cells": body["sheets"][0]["cells"][:3]},
                                    {"id": "s1", "name": "Notes"}]}}
        # two saves made on the same version: the second is refused and keeps no file
        self.assertEqual(self.ana.post("/api/files/sheet/save", json=edit).status_code, 200)
        before = len(self.backend.instruct_uploads._rows())
        got = self.ana.post("/api/files/sheet/save", json=edit)
        self.assertEqual(got.status_code, 409, got.text)
        self.assertEqual(len(self.backend.instruct_uploads._rows()), before)
        # another save lands while this one is being written (after the route's first
        # check, before its keeping): the store keeps it only on its base, so a 409
        head = self.open(handle)["versions"][-1]["handle"]
        real = sheet_api.xlsx_edit.save

        def overtaken(*args, **kwargs):
            self.backend.instruct_uploads.prepare(
                self.ana_key, name="other.xlsx", kind="xlsx", data=book(3), target=None,
                version_of=head[len("file:"):], strict_version=True, source="grid_edit")
            return real(*args, **kwargs)
        before = len(self.backend.instruct_uploads._rows())
        with unittest.mock.patch.object(sheet_api.xlsx_edit, "save", overtaken):
            got = self.ana.post("/api/files/sheet/save", json={**edit, "base": head})
        self.assertEqual(got.status_code, 409, got.text)
        self.assertEqual(len(self.backend.instruct_uploads._rows()), before + 1)   # theirs only

    def test_a_workbook_as_excel_writes_one_keeps_its_parts(self) -> None:
        data = excel_book()
        handle = self.keep(data, "Pipeline.xlsx")
        opened = self.open(handle)
        sheet = opened["sheets"][0]
        cells = cells_of(sheet)
        self.assertEqual(cells[(1, 0)][2:4], ["s", "North region"])     # a shared string
        self.assertEqual(cells[(2, 0)][2:4], ["s", "Total, all regions"])   # rich text
        self.assertEqual(cells[(1, 1)][5], 2)                           # its own cell format
        cells[(1, 1)][3] = 1500                                          # an amount changed
        cells[(2, 1)][3] = 1500 + 2000                                   # its total, recalculated
        cells[(3, 0)] = [3, 0, "s", "South region", None, 1]            # text the file has
        cells[(4, 0)] = [4, 0, "s", "New region", None, 1]              # text it has not
        saved = self.save(handle, handle, {"sheets": [
            {"id": "s0", "name": "Pipeline", "cells": list(cells.values())}]})
        out = self.download(saved["download_url"])
        names = zipfile.ZipFile(io.BytesIO(out)).namelist()
        for name in ("xl/styles.xml", "xl/sharedStrings.xml", "xl/theme/theme1.xml",
                     "docProps/app.xml", "docProps/core.xml"):
            self.assertEqual(part(out, name), part(data, name), name)
        # Excel's calculation chain is Excel's to rebuild: gone with its relationship and type
        self.assertNotIn("xl/calcChain.xml", names)
        self.assertNotIn("calcChain", part(out, "[Content_Types].xml").decode())
        self.assertNotIn("calcChain", part(out, "xl/_rels/workbook.xml.rels").decode())
        sheet1 = part(out, "xl/worksheets/sheet1.xml").decode()
        # the file's own declarations and Excel's markers kept
        self.assertIn('mc:Ignorable="x14ac xr xr2 xr3"', sheet1)
        for prefix in ("x14ac", "xr", "xr2", "xr3"):
            self.assertIn(f"xmlns:{prefix}=", sheet1)
        self.assertIn('xr:uid="{00000000-0001-0000-0000-000000000000}"', sheet1)
        self.assertIn('x14ac:dyDescent="0.25"', sheet1)
        self.assertIn('<c r="A3" t="s"><v>4</v></c>', sheet1)    # rich text kept, by reference
        self.assertIn('<c r="A4" s="1" t="s"><v>3</v></c>', sheet1)    # the file's string
        self.assertIn("<is><t>New region</t></is>", sheet1)
        self.assertIn('<c r="B2" s="2"><v>1500</v></c>', sheet1)
        self.assertIn('<f>SUM(B2:B3)</f><v>3500</v>', sheet1)
        wb = part(out, "xl/workbook.xml").decode()
        self.assertIn('xr:revisionPtr', wb)
        self.assertIn("Pipeline!$A$1:$B$3</definedName>", wb)
        again = cells_of(self.open(handle)["sheets"][0])
        self.assertEqual(again[(4, 0)][3], "New region")
        xlsx_grid.read(out, "x.xlsx")


EXCEL_NS = ('xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
            'mc:Ignorable="x14ac xr xr2 xr3" '
            'xmlns:x14ac="http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac" '
            'xmlns:xr="http://schemas.microsoft.com/office/spreadsheetml/2014/revision" '
            'xmlns:xr2="http://schemas.microsoft.com/office/spreadsheetml/2015/revision2" '
            'xmlns:xr3="http://schemas.microsoft.com/office/spreadsheetml/2016/revision3"')


def excel_book() -> bytes:
    """A workbook laid out part for part as Excel 365 saves one (no Excel-written file can be
    kept in the repository, and none of this data is real): shared strings with a rich-text
    run, styles with cellStyleXfs, cellStyles, dxfs and an extension list, a theme, the
    calculation chain, document properties, ``mc:Ignorable`` naming four prefixes, revision
    ids (``xr:uid``, ``xr:revisionPtr``), ``x14ac:dyDescent`` on the rows, a defined name."""
    ct = "application/vnd.openxmlformats-officedocument."
    sst = (f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="4" '
           'uniqueCount="4"><si><t>Region</t></si><si><t>Amount</t></si><si><t>North region'
           '</t></si><si><t>South region</t></si><si><r><rPr><b/><sz val="11"/><color '
           'theme="1"/><rFont val="Calibri"/><family val="2"/><scheme val="minor"/></rPr><t>'
           'Total</t></r><r><rPr><sz val="11"/><color theme="1"/><rFont val="Calibri"/><family '
           'val="2"/><scheme val="minor"/></rPr><t xml:space="preserve">, all regions</t></r>'
           '</si></sst>')
    sst = sst.replace('count="4" uniqueCount="4"', 'count="5" uniqueCount="5"')
    styles = (
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'mc:Ignorable="x14ac x16r2 xr" xmlns:x14ac="http://schemas.microsoft.com/office/'
        'spreadsheetml/2009/9/ac" xmlns:x16r2="http://schemas.microsoft.com/office/'
        'spreadsheetml/2015/02/main" xmlns:xr="http://schemas.microsoft.com/office/'
        'spreadsheetml/2014/revision"><numFmts count="1"><numFmt numFmtId="164" formatCode='
        '"&quot;$&quot;#,##0.00"/></numFmts><fonts count="2" x14ac:knownFonts="1"><font>'
        '<sz val="11"/><color theme="1"/><name val="Calibri"/><family val="2"/><scheme '
        'val="minor"/></font><font><b/><sz val="11"/><color theme="1"/><name val="Calibri"/>'
        '<family val="2"/><scheme val="minor"/></font></fonts><fills count="2"><fill>'
        '<patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/>'
        '</fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/>'
        '</border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" '
        'borderId="0"/></cellStyleXfs><cellXfs count="3"><xf numFmtId="0" fontId="0" '
        'fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="0" '
        'xfId="0" applyFont="1"/><xf numFmtId="164" fontId="0" fillId="0" borderId="0" '
        'xfId="0" applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle '
        'name="Normal" xfId="0" builtinId="0"/></cellStyles><dxfs count="0"/><tableStyles '
        'count="0" defaultTableStyle="TableStyleMedium2" defaultPivotStyle="PivotStyleLight16"/>'
        '<extLst><ext uri="{EB79DEF2-80B8-43e5-95BD-54CBDDF9020C}" xmlns:x14="http://schemas.'
        'microsoft.com/office/spreadsheetml/2009/9/main"><x14:slicerStyles defaultSlicerStyle='
        '"SlicerStyleLight1"/></ext></extLst></styleSheet>')
    sheet = (
        f'<worksheet {EXCEL_NS} xr:uid="{{00000000-0001-0000-0000-000000000000}}">'
        '<dimension ref="A1:B3"/><sheetViews><sheetView tabSelected="1" workbookViewId="0">'
        '<selection activeCell="B2" sqref="B2"/></sheetView></sheetViews><sheetFormatPr '
        'defaultRowHeight="15" x14ac:dyDescent="0.25"/><cols><col min="1" max="1" '
        'width="22.7109375" customWidth="1"/></cols><sheetData>'
        '<row r="1" spans="1:2" x14ac:dyDescent="0.25"><c r="A1" s="1" t="s"><v>0</v></c>'
        '<c r="B1" s="1" t="s"><v>1</v></c></row>'
        '<row r="2" spans="1:2" x14ac:dyDescent="0.25"><c r="A2" t="s"><v>2</v></c>'
        '<c r="B2" s="2"><v>1000</v></c></row>'
        '<row r="3" spans="1:2" x14ac:dyDescent="0.25"><c r="A3" t="s"><v>4</v></c>'
        '<c r="B3" s="2"><f>SUM(B2:B2)</f><v>1000</v></c></row></sheetData>'
        '<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" '
        'footer="0.3"/></worksheet>')
    sheet = sheet.replace("SUM(B2:B2)", "SUM(B2:B3)").replace(
        '<c r="A3" t="s"><v>4</v></c>', '<c r="A3" t="s"><v>4</v></c>')
    workbook = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'mc:Ignorable="x15 xr xr6 xr10 xr2" '
        'xmlns:x15="http://schemas.microsoft.com/office/spreadsheetml/2010/11/main" '
        'xmlns:xr="http://schemas.microsoft.com/office/spreadsheetml/2014/revision" '
        'xmlns:xr6="http://schemas.microsoft.com/office/spreadsheetml/2016/revision6" '
        'xmlns:xr10="http://schemas.microsoft.com/office/spreadsheetml/2016/revision10" '
        'xmlns:xr2="http://schemas.microsoft.com/office/spreadsheetml/2015/revision2">'
        '<fileVersion appName="xl" lastEdited="7" lowestEdited="7" rupBuild="28526"/>'
        '<workbookPr defaultThemeVersion="202300"/><mc:AlternateContent '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"><mc:Choice '
        'Requires="x15"><x15ac:absPath url="C:\\Users\\demo\\" xmlns:x15ac="http://schemas.'
        'microsoft.com/office/spreadsheetml/2010/11/ac"/></mc:Choice></mc:AlternateContent>'
        '<xr:revisionPtr revIDLastSave="0" documentId="8_{00000000-0000-0000-0000-000000000000}"'
        ' xr6:coauthVersionLast="47" xr6:coauthVersionMax="47" xr10:uidLastSave="{00000000-'
        '0000-0000-0000-000000000000}"/><bookViews><workbookView xWindow="-120" yWindow="-120" '
        'windowWidth="29040" windowHeight="15720" xr2:uid="{00000000-000D-0000-FFFF-FFFF00000000}"'
        '/></bookViews><sheets><sheet name="Pipeline" sheetId="1" r:id="rId1"/></sheets>'
        '<definedNames><definedName name="Regions">Pipeline!$A$1:$B$3</definedName>'
        '</definedNames><calcPr calcId="191029"/><extLst><ext uri="{140A7094-0E35-4892-8432-'
        'C4D2E57EDEB5}" xmlns:x15="http://schemas.microsoft.com/office/spreadsheetml/2010/11/'
        'main"><x15:workbookPr chartTrackingRefBase="1"/></ext></extLst></workbook>')
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rels = lambda *items: ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'  # noqa: E731
                           '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
                           '2006/relationships">' + "".join(
                               f'<Relationship Id="{i}" Type="{t}" Target="{p}"/>'
                               for i, t, p in items) + "</Relationships>")
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
    parts = {
        "[Content_Types].xml": head + (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
            'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{ct}spreadsheetml.sheet.'
            'main+xml"/>'
            f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{ct}spreadsheetml.'
            'worksheet+xml"/>'
            f'<Override PartName="/xl/theme/theme1.xml" ContentType="{ct}theme+xml"/>'
            f'<Override PartName="/xl/styles.xml" ContentType="{ct}spreadsheetml.styles+xml"/>'
            f'<Override PartName="/xl/sharedStrings.xml" ContentType="{ct}spreadsheetml.'
            'sharedStrings+xml"/>'
            f'<Override PartName="/xl/calcChain.xml" ContentType="{ct}spreadsheetml.calcChain'
            '+xml"/>'
            '<Override PartName="/docProps/core.xml" ContentType="application/vnd.'
            'openxmlformats-package.core-properties+xml"/>'
            f'<Override PartName="/docProps/app.xml" ContentType="{ct}extended-properties'
            '+xml"/></Types>'),
        "_rels/.rels": rels(
            ("rId3", f"{rel}/extended-properties", "docProps/app.xml"),
            ("rId2", "http://schemas.openxmlformats.org/package/2006/relationships/metadata/"
             "core-properties", "docProps/core.xml"),
            ("rId1", f"{rel}/officeDocument", "xl/workbook.xml")),
        "xl/workbook.xml": head + workbook,
        "xl/_rels/workbook.xml.rels": rels(
            ("rId3", f"{rel}/styles", "styles.xml"), ("rId2", f"{rel}/theme",
                                                     "theme/theme1.xml"),
            ("rId1", f"{rel}/worksheet", "worksheets/sheet1.xml"),
            ("rId5", f"{rel}/calcChain", "calcChain.xml"),
            ("rId4", f"{rel}/sharedStrings", "sharedStrings.xml")),
        "xl/worksheets/sheet1.xml": head + sheet,
        "xl/theme/theme1.xml": head + (
            '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'name="Office Theme"><a:themeElements><a:clrScheme name="Office"><a:dk1>'
            '<a:sysClr val="windowText" lastClr="000000"/></a:dk1><a:lt1><a:sysClr val="window" '
            'lastClr="FFFFFF"/></a:lt1><a:dk2><a:srgbClr val="0E2841"/></a:dk2><a:lt2><a:srgbClr '
            'val="E8E8E8"/></a:lt2><a:accent1><a:srgbClr val="156082"/></a:accent1><a:accent2>'
            '<a:srgbClr val="E97132"/></a:accent2><a:accent3><a:srgbClr val="196B24"/>'
            '</a:accent3><a:accent4><a:srgbClr val="0F9ED5"/></a:accent4><a:accent5><a:srgbClr '
            'val="A02B93"/></a:accent5><a:accent6><a:srgbClr val="4EA72E"/></a:accent6><a:hlink>'
            '<a:srgbClr val="467886"/></a:hlink><a:folHlink><a:srgbClr val="96607D"/>'
            '</a:folHlink></a:clrScheme></a:themeElements></a:theme>'),
        "xl/styles.xml": head + styles,
        "xl/sharedStrings.xml": head + sst,
        "xl/calcChain.xml": head + ('<calcChain xmlns="http://schemas.openxmlformats.org/'
                                    'spreadsheetml/2006/main"><c r="B3" i="1"/></calcChain>'),
        "docProps/app.xml": head + (
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-'
            'properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/'
            'docPropsVTypes"><Application>Microsoft Excel</Application><DocSecurity>0'
            '</DocSecurity><ScaleCrop>false</ScaleCrop><AppVersion>16.0300</AppVersion>'
            '</Properties>'),
        "docProps/core.xml": head + (
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/'
            'metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/'
            'XMLSchema-instance"><dc:creator>Demo</dc:creator><dcterms:created '
            'xsi:type="dcterms:W3CDTF">2026-12-01T09:00:00Z</dcterms:created>'
            '</cp:coreProperties>'),
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in parts.items():
            z.writestr(name, body)
    return out.getvalue()


class FormulaRefTests(unittest.TestCase):
    """References in a formula moved as Excel moves them."""

    def test_shared_formula_offsets_and_literals(self) -> None:
        self.assertEqual(xlsx_edit.shifted_formula('IF(A1>0,"A1",$B$1+B2:C3)', 2, 1),
                         'IF(B3>0,"A1",$B$1+C4:D5)')
        self.assertEqual(xlsx_edit.shifted_formula("LOG10(A1)+'My sheet'!A1", 1, 0),
                         "LOG10(A2)+'My sheet'!A2")
        self.assertEqual(xlsx_edit.shifted_formula("A1", -1, 0), "#REF!")

    def test_axis_moves_ranges_like_excel(self) -> None:
        axis = xlsx_edit.Axis([("ins", 3, 2), ("del", 0, 1)])
        self.assertEqual([axis.map(i) for i in range(5)], [None, 0, 1, 4, 5])
        self.assertEqual(axis.span(1, 4), (0, 5))
        self.assertEqual([axis.origin(j) for j in range(6)], [1, 2, None, None, 3, 4])
        self.assertIsNone(xlsx_edit.Axis([("del", 2, 3)]).span(2, 4))
        self.assertEqual(xlsx_edit.Axis([("del", 2, 3)]).span(0, 9), (0, 6))


if __name__ == "__main__":
    unittest.main()
