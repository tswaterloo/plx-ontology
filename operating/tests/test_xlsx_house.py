"""The house style every Ask workbook gets (``operating/xlsx_house.py`` over
``operating/report_model.py``) and the report page's model of the same file
(``GET /api/instruct/files/{id}/report``). Evidence: isolated-fixture.

What is held at the boundary (the bytes a person downloads, the JSON the page reads):
a Read Me first; cells typed from their column (ids stay text, dates and money are numbers
with formats, a blank is a blank); totals only where a column is totalled, exact in Decimal
and never across currencies; charts on their own tab with the statement on Sources, not
over the chart; no empty tabs; links only to http(s) originals; no formula from text; every
row kept (N = 1/10/60); the report served only through the file's own door."""
from __future__ import annotations

import io
import re
import unittest
import zipfile
from decimal import Decimal

from integrations.people_exclusion import PeopleExclusion
from operating import excel_export as ex
from operating import instruct_files as files
from operator_api.auth import Reader, fixture_identity
from operator_api.errors import UserFacing
from operator_api.mock import MockBackend
from operator_api.tests.test_file_build import sandbox_runs as _sandbox_runs

ANA = "20000000-2222-4333-8444-555555555555"
BEN = "21000000-2222-4333-8444-555555555555"


def parts(data: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n: z.read(n).decode("utf-8", "replace") for n in z.namelist()}


def tabs(p: dict[str, str]) -> list[str]:
    return re.findall(r'<sheet name="([^"]+)"', p["xl/workbook.xml"])


def cell(sheet_xml: str, ref: str) -> str:
    m = re.search(rf'<c r="{ref}"[^>]*?(?:/>|>.*?</c>)', sheet_xml)
    return m.group(0) if m else ""


def fmt_of(p: dict[str, str], cell_xml: str) -> str:
    """The number format code a cell is shown with."""
    s = re.search(r' s="(\d+)"', cell_xml)
    xfs = re.findall(r"<xf numFmtId=\"(\d+)\"", p["xl/styles.xml"].split("<cellXfs")[1])
    fid = int(xfs[int(s.group(1)) if s else 0])
    codes = dict(re.findall(r'<numFmt numFmtId="(\d+)" formatCode="([^"]*)"', p["xl/styles.xml"]))
    return {0: "General", 3: "#,##0", 49: "@"}.get(fid, codes.get(str(fid), str(fid)))


INVOICES = {
    "name": "Invoices", "title": "Robertet invoices", "subtitle": "Paid in Sage",
    "columns": [{"name": "Invoice", "type": "id"}, {"name": "Date", "type": "date"},
                {"name": "Amount", "type": "money", "currency": "USD", "total": True},
                {"name": "Unit price", "type": "money", "currency": "USD"},
                {"name": "Kg", "type": "integer"}, {"name": "Note", "type": "text"}],
    "rows": [["5099056", "2025-07-16", 2775.0, "55.50", 50, None],
             [5101504, "2025-10-06", "2,902.65", 58.053, 50, "=SUM(A1:A9)"],
             ["0042", "2025-11-21", 0.1, None, 100, "x"]],
}


class HouseWorkbook(unittest.TestCase):
    def test_typed_sheet_reads_as_an_analyst_would_lay_it_out(self) -> None:
        data = files.make("xlsx", "", sheets=[INVOICES], title="Robertet AP",
                          figures=[{"label": "Invoices paid", "value": 3, "type": "integer"},
                                   {"label": "Total paid", "value": "5677.75",
                                    "type": "money", "currency": "USD",
                                    "of": {"table": "Invoices", "column": "Amount",
                                           "how": "sum"}}])
        p = parts(data)
        self.assertEqual(tabs(p), ["Read Me", "Invoices"])
        readme, sh = p["xl/worksheets/sheet1.xml"], p["xl/worksheets/sheet2.xml"]
        self.assertIn("Robertet AP", readme)
        self.assertIn("Key figures", readme)          # every key figure in one list
        self.assertNotIn("From the answer", readme)   # owner 12-05: no meaningless label
        self.assertIn("location=\"'Invoices'!A1\"", readme)   # contents link to the tab
        self.assertIn("3 rows", readme)
        # header row 3 (title, note, header), frozen under it, filter over every row
        self.assertIn('state="frozen"', sh)
        self.assertIn('ySplit="3"', sh)
        self.assertIn('<autoFilter ref="A3:F6"/>', sh)
        self.assertIn("Amount (USD)", sh)
        # ids stay text (a number typed as a number too), leading zero kept
        for ref, want in (("A4", "5099056"), ("A5", "5101504"), ("A6", "0042")):
            c = cell(sh, ref)
            self.assertIn('t="inlineStr"', c, ref)
            self.assertIn(f">{want}<", c)
            self.assertEqual(fmt_of(p, c), "@")
        # a date is a date serial shown as 16 Jul 2025
        d = cell(sh, "B4")
        self.assertIn("<v>45854</v>", d)
        self.assertEqual(fmt_of(p, d), "d mmm yyyy")
        # money is a number, exact as written ("2,902.65" typed into a money column reads)
        self.assertIn("<v>2902.65</v>", cell(sh, "C5"))
        self.assertTrue(fmt_of(p, cell(sh, "C5")).startswith("#,##0.00"))
        self.assertEqual(fmt_of(p, cell(sh, "E4")), "#,##0")
        # a blank is no value, never an empty string
        self.assertNotIn("<t></t>", sh)
        self.assertNotIn("inlineStr", cell(sh, "F4"))
        # text that looks like a formula stays text; the only formula is the total's
        self.assertIn("=SUM(A1:A9)", sh)
        self.assertEqual(re.findall(r"<f>(.*?)</f>", sh), ["SUBTOTAL(109,C4:C6)"])
        # the total: money only, exact in Decimal, cached for readers without recalculation
        total = cell(sh, "C7")
        self.assertIn("<v>5677.75</v>", total)
        self.assertNotIn("<f>", cell(sh, "D7"))   # unit price: money, never declared a total
        self.assertNotIn("<f>", cell(sh, "E7"))   # an integer column is not totalled
        self.assertIn(">Total<", cell(sh, "A7"))
        # printed: landscape, header repeated
        self.assertIn("_xlnm.Print_Titles", p["xl/workbook.xml"])
        self.assertIn('orientation="landscape"', sh)

    def test_no_total_row_unless_a_column_is_totalled_and_never_across_currencies(self) -> None:
        mixed = {"name": "Mixed", "columns": [
            {"name": "Ref", "type": "id"}, {"name": "Amount", "type": "money", "total": True,
                                             "currency_column": "Currency"},
            {"name": "Currency", "type": "text"}],
            "rows": [["A", 10, "USD"], ["B", 20, "CAD"]]}
        counts = {"name": "Counts", "columns": [{"name": "Batch", "type": "id"},
                                                {"name": "Batches", "type": "integer"}],
                  "rows": [["X", 1], ["Y", 2]]}
        p = parts(files.make("xlsx", "", sheets=[mixed, counts]))
        mixed_xml, counts_xml = p["xl/worksheets/sheet2.xml"], p["xl/worksheets/sheet3.xml"]
        self.assertNotIn("<f>", mixed_xml)
        self.assertNotIn(">Total<", mixed_xml)
        self.assertIn("more than one currency", mixed_xml)
        self.assertNotIn(">Total<", counts_xml)
        self.assertNotIn("<f>", counts_xml)

    def test_money_total_is_exact_decimal(self) -> None:
        sheet = {"name": "Cents", "columns": [{"name": "Amount", "type": "money",
                                                "currency": "CAD", "total": True}],
                 "rows": [[0.1], [0.2], ["0.3"]]}
        book = files.report_of("xlsx", "", sheets=[sheet])
        self.assertEqual(Decimal(book["sections"][0]["totals"]["0"]), Decimal("0.6"))
        sh = parts(files.make("xlsx", "", sheets=[sheet]))["xl/worksheets/sheet2.xml"]
        self.assertIn("<v>0.6</v>", sh)

    def test_statement_table_is_typed_by_the_database_not_its_text(self) -> None:
        profile = {"columns": [{"column": "PO", "nulls": 0, "distinct": 2},
                               {"column": "Total", "kind": "money", "sum": "300.50"},
                               {"column": "Lines", "sum": "7"},
                               {"column": "Due", "min": "2026-01-02", "max": "2026-02-03"},
                               {"column": "Currency", "nulls": 0}]}
        t = files.table("Open POs", ["PO", "Total", "Lines", "Due", "Currency"],
                        [["10045", "100.25", 3, "2026-01-02", "CAD"],
                         ["10046", "200.25", 4, "2026-02-03", "CAD"]],
                        sql="SELECT 1", as_of="2026-12-04T10:00:00Z", profile=profile)
        book = files.report_of("xlsx", "[table 1]", tables=[t])
        sec = book["sections"][0]
        self.assertEqual([c["type"] for c in sec["columns"]],
                         ["text", "money", "integer", "date", "text"])
        # each row's currency stays its own cell (no column name names a currency for it)
        self.assertEqual([r[4] for r in sec["rows"]], ["CAD", "CAD"])
        # no total of ours: what a statement's rows add up to is the writer's to state
        self.assertEqual(sec["totals"], {})
        self.assertEqual(book["as_of"], "2026-12-04")
        p = parts(files.make("xlsx", "[table 1]", tables=[t]))
        self.assertEqual(tabs(p), ["Read Me", "Open POs", "Sources"])
        self.assertIn('t="inlineStr"', cell(p["xl/worksheets/sheet2.xml"], "A3"))  # PO text
        self.assertIn("SELECT 1", p["xl/worksheets/sheet3.xml"])

    def test_every_row_is_kept_at_1_10_60(self) -> None:
        for n in (1, 10, 60):
            sheet = {"name": "Rows", "columns": [{"name": "Ref", "type": "id"},
                                                 {"name": "Amount", "type": "money",
                                                  "currency": "USD", "total": True}],
                     "rows": [[f"R{i}", f"{i}.10"] for i in range(n)]}
            book = files.report_of("xlsx", "", sheets=[sheet])
            self.assertEqual(len(book["sections"][0]["rows"]), n)
            sh = parts(files.make("xlsx", "", sheets=[sheet]))["xl/worksheets/sheet2.xml"]
            refs = re.findall(r'<c r="A(\d+)"[^>]*t="inlineStr"><is><t[^>]*>R\d+<', sh)
            self.assertEqual(len(refs), n, n)
            want = sum((Decimal(f"{i}.10") for i in range(n)), Decimal(0))
            self.assertIn(f"<v>{want}</v>", sh)

    def test_chart_tab_has_no_statement_over_it_and_says_what_is_left_out(self) -> None:
        from operator_api import charts as ch
        chart = ch.build({"type": "bar", "x": "Batch", "y": ["Viscosity"]},
                         ["Batch", "Viscosity"],
                         [["B1", 4350], ["B2", None], ["B3", 3450], ["B4", None]],
                         title="Viscosity by batch", as_of="2026-12-04",
                         sql="SELECT batch, visc FROM batches")
        p = parts(files.make("xlsx", "Batches checked.", charts=[chart]))
        names = tabs(p)
        self.assertEqual(names[0], "Read Me")
        self.assertTrue(names[1].startswith("Chart - Viscosity"))
        self.assertEqual(names[-1], "Sources")
        chart_sheet = p["xl/worksheets/sheet2.xml"]
        self.assertNotIn("SELECT", chart_sheet)
        self.assertIn("2 of 4 rows have no value and are left out", chart_sheet)
        self.assertIn("SELECT batch, visc FROM batches", p[f"xl/worksheets/sheet{len(names)}.xml"])
        cx = p["xl/charts/chart1.xml"]
        self.assertIn('<c:tickLblSkip val="1"/>', cx)
        self.assertIn("Viscosity by batch", cx)
        self.assertIn("$A$5:$A$6", cx)   # the two rows with a value, under the header at 4

    def test_empty_table_gets_no_tab_and_is_named_on_the_read_me(self) -> None:
        empty = {"name": "Nothing", "columns": [{"name": "Ref", "type": "id"}], "rows": []}
        full = {"name": "Some", "columns": [{"name": "Ref", "type": "id"}], "rows": [["A"]]}
        p = parts(files.make("xlsx", "", sheets=[empty, full]))
        self.assertEqual(tabs(p), ["Read Me", "Some"])
        self.assertIn("Nothing", p["xl/worksheets/sheet1.xml"])
        self.assertIn("no rows", p["xl/worksheets/sheet1.xml"])

    def test_links_only_to_web_originals(self) -> None:
        sheet = {"name": "Docs", "columns": [{"name": "Original", "type": "link"}],
                 "rows": [[{"text": "BOL 97", "url": "https://example.sharepoint.com/b97"}],
                          [{"text": "Bad", "url": "javascript:alert(1)"}],
                          ["file:///etc/passwd"]]}
        p = parts(files.make("xlsx", "", sheets=[sheet]))
        rels = p["xl/worksheets/_rels/sheet2.xml.rels"]
        self.assertIn('Target="https://example.sharepoint.com/b97" TargetMode="External"', rels)
        self.assertNotIn("javascript", rels)
        self.assertNotIn("file:", rels)
        self.assertEqual(p["xl/worksheets/sheet2.xml"].count("<hyperlink "), 1)

    def test_unknown_column_type_is_text(self) -> None:
        sheet = {"name": "X", "columns": [{"name": "Code", "type": "barcode"}],
                 "rows": [["00123"], [45]]}
        sec = files.report_of("xlsx", "", sheets=[sheet])["sections"][0]
        self.assertEqual(sec["columns"][0]["type"], "text")
        self.assertEqual(sec["rows"], [["00123"], ["45"]])

    def test_answer_export_uses_the_house_style(self) -> None:
        data = ex.workbook_xlsx(title="Open POs", summary="Two open POs.",
                                tables=[{"title": "Open POs", "columns": ["PO", "Total"],
                                         "rows": [["PO1", "12.50"], ["PO2", "7.25"]],
                                         "sql": "SELECT 2"}])
        p = parts(data)
        self.assertEqual(tabs(p), ["Read Me", "Open POs", "Sources"])
        self.assertIn("Two open POs.", p["xl/worksheets/sheet1.xml"])


class HouseDeck(unittest.TestCase):
    """A deck of figures and tables is designed as slides; nothing is left out of it."""

    def test_deck_leads_with_the_message_and_keeps_every_row_and_column(self) -> None:
        wide = {"name": "Batches", "columns": [{"name": "Batch", "type": "id"}] + [
            {"name": f"C{i}", "type": "integer"} for i in range(1, 12)],
            "rows": [[f"B{r:02d}"] + [r * 100 + i for i in range(1, 12)] for r in range(40)]}
        short = {"name": "Loads", "columns": [{"name": "PO", "type": "id"},
                                              {"name": "Freight", "type": "money",
                                               "currency": "CAD"}],
                 "rows": [["PO1", 650], ["PO2", 675]]}
        data = files.make("pptx", "", sheets=[wide, short], title="Batches",
                          summary=["40 batches made; all released.", "Two loads."],
                          figures=[{"label": "Made", "value": 40, "type": "integer"}],
                          next_steps=["Record the spec limits."])
        p = parts(data)
        slides = [p[f"ppt/slides/slide{i}.xml"] for i in range(1, 1 + sum(
            1 for n in p if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)))]
        text = lambda x: " ".join(re.findall(r"<a:t>([^<]*)</a:t>", x))
        self.assertIn("Batches", text(slides[0]))
        self.assertIn("40 batches made; all released.", text(slides[1]))   # the message titles the figures
        self.assertIn("Made", text(slides[1]))
        loads = next(x for x in slides if "Loads" in text(x) and "<a:tbl>" in x)
        self.assertIn('sz="1400"', loads)                                  # a short table at 14 pt
        self.assertTrue(any("What to do next" in text(x) for x in slides))
        appendix = " ".join(text(x) for x in slides if "Appendix: Batches" in text(x))
        for r in range(40):
            self.assertIn(f"B{r:02d}", appendix)
        for i in range(1, 12):
            self.assertIn(f"C{i}", appendix)                              # every column too
        self.assertNotIn("SELECT", "".join(slides))


CARD = "4111111111111111"


class CardsAndFigures(unittest.TestCase):
    """No card number reaches a made file in any kind, typed as text or as a number; a key
    figure is shown as checked only when the file's own tables hold it."""

    def _every_kind(self, **kw) -> dict[str, str]:
        out = {}
        for kind in ("xlsx", "docx", "pdf", "pptx"):
            data = files.make(kind, "# Cards\n[table 1]", **kw)
            if kind == "pdf":   # its text as a reader extracts it (the streams are deflated)
                import io as _io
                from pypdf import PdfReader
                out[kind] = " ".join(pg.extract_text() or "" for pg in
                                     PdfReader(_io.BytesIO(data)).pages)
                self.assertIn("P2", out[kind])   # the table is there, read
            else:
                out[kind] = "".join(parts(data).values())
        return out

    def test_a_card_number_typed_as_a_number_is_masked_in_every_kind_and_the_model(self) -> None:
        t = files.table("Payments", ["Ref", "Card", "Amount"],
                        [["P1", int(CARD), 10.5], ["P2", CARD, 4.5]],
                        sql="SELECT 1", as_of="2026-12-04",
                        profile={"columns": [{"column": "Card", "sum": "1"},
                                             {"column": "Amount", "kind": "money", "sum": "15"}]})
        sheet = {"name": "Typed", "columns": [{"name": "Card", "type": "integer"},
                                               {"name": "Note", "type": "text"}],
                 "rows": [[int(CARD), f"card {CARD}"]]}
        for kind, text in self._every_kind(tables=[t]).items():
            self.assertNotIn(CARD, text, kind)
        sheet_xlsx = "".join(parts(files.make("xlsx", "", sheets=[sheet])).values())
        self.assertNotIn(CARD, sheet_xlsx)
        self.assertNotIn(CARD, "".join(parts(files.make("pptx", "", sheets=[sheet])).values()))
        model = files.report_of("xlsx", "[table 1]", tables=[t], sheets=[sheet],
                                figures=[{"label": "Card", "value": int(CARD), "type": "integer"}])
        import json
        self.assertNotIn(CARD, json.dumps(model))

    def test_a_figure_is_checked_only_against_the_files_own_tables(self) -> None:
        of = lambda how, col="Amount": {"table": "Invoices", "column": col, "how": how}
        model = files.report_of("xlsx", "", sheets=[INVOICES], figures=[
            {"label": "Paid", "value": "5677.75", "type": "money", "currency": "USD",
             "of": of("sum")},
            {"label": "Invoices", "value": 3, "type": "integer", "of": of("count")},
            {"label": "Wrong sum", "value": "999.99", "type": "money", "of": of("sum")},
            {"label": "Paid in CAD", "value": "5677.75", "type": "money", "currency": "CAD",
             "of": of("sum")},
            {"label": "Largest kg", "value": 100, "type": "integer", "of": of("largest", "Kg")},
            {"label": "No source", "value": "5677.75", "type": "money", "currency": "USD"},
            {"label": "Kg total", "value": 200, "type": "integer"}])
        basis = {f["label"]: f["basis"] for f in model["figures"]}
        self.assertEqual(basis["Paid"], "sum of Amount in Robertet invoices")
        self.assertEqual(basis["Invoices"], "rows of Robertet invoices")
        self.assertEqual(basis["Largest kg"], "largest of Kg in Robertet invoices")
        self.assertIsNone(basis["Wrong sum"])       # said where, but the table disagrees
        self.assertIsNone(basis["Paid in CAD"])     # a sum in USD is never a CAD figure
        # a value that merely equals a column's sum is not taken as its source
        self.assertIsNone(basis["No source"])
        self.assertIsNone(basis["Kg total"])
        from operator_api import models as m
        m.InstructReport(file_id="f_" + "0" * 24, name="x", kind="xlsx", download_url="/x",
                         **model)
        readme = parts(files.make("xlsx", "", sheets=[INVOICES], figures=[
            {"label": "Paid", "value": "5677.75", "type": "money", "currency": "USD",
             "of": of("sum")},
            {"label": "Guessed", "value": "999.99", "type": "money"}]))["xl/worksheets/sheet1.xml"]
        # one list in the house voice: no formula and no "From the answer" on the front page
        # (where each comes from is the Sources tab); both figures listed, in order
        self.assertNotIn("= sum of", readme)
        self.assertNotIn("From the answer", readme)
        self.assertLess(readme.index("Paid"), readme.index("Guessed"))
        doc = parts(files.make("docx", "# AP\n| Invoice | Amount |\n|---|---|\n| A|B | 1.00 |",
                               figures=[{"label": "Odd | label", "value": 7, "type": "integer"}]))
        body = doc["word/document.xml"]
        self.assertIn("Odd / label", body)          # a | in a label never splits the cover table
        self.assertNotIn("From the answer", body)

    def test_withheld_cells_say_the_total_is_partial(self) -> None:
        t = files.table("Lines", ["Ref", "Amount"], [["A", 5], ["B", None]], sql="SELECT 1",
                        profile={"columns": [{"column": "Amount", "kind": "money", "sum": "5"}]},
                        partial=True)
        model = files.report_of("xlsx", "[table 1]", tables=[t])
        self.assertIn(files.PARTIAL_NOTE, model["sections"][0]["note"])
        self.assertIn("withheld", parts(files.make("xlsx", "[table 1]", tables=[t]))[
            "xl/worksheets/sheet2.xml"])
        self.assertIn("withheld", parts(files.make("docx", "[table 1]", tables=[t]))[
            "word/document.xml"])


def _reader(oid: str, name: str) -> Reader:
    return Reader(session=fixture_identity("plx", [f"entra:{oid}"])(), mode="mock",
                  display_name=name, email=f"{name.lower()}@plx.example")


class ReportPage(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = MockBackend()
        guard = PeopleExclusion(["11111111-2222-4333-8444-555555555555"])
        guard.attach_directory([(ANA, "ana@plx.example", []), (BEN, "ben@plx.example", [])])
        self.backend.people_guard = lambda: guard
        self.backend.instruct_uploads = files.UploadDesk(None)
        self.ana, self.ben = _reader(ANA, "Ana"), _reader(BEN, "Ben")

    def _make(self) -> str:
        tools = {t.spec["name"]: t for t in self.backend.assistant_tools(self.ana)}
        res = tools["plx.make_document"].call({
            "name": "Robertet AP", "kind": "xlsx", "content": "# Robertet AP\nAll paid.",
            "sheets": [INVOICES],
            "figures": [{"label": "Total paid", "value": 5677.75, "type": "money",
                         "currency": "USD"}]})
        self.assertIn("file_id", res, res)
        return res["file_id"]

    def test_report_is_the_files_model_through_the_files_door(self) -> None:
        fid = self._make()
        rep = self.backend.instruct_file_report(self.ana, fid)
        self.assertEqual(rep["title"], "Robertet AP")
        self.assertEqual(rep["figures"][0]["value"], "5677.75")
        sec = rep["sections"][0]
        self.assertEqual(len(sec["rows"]), 3)
        self.assertEqual(sec["totals"], {"2": "5677.75"})
        self.assertIn({"text": "All paid.", "heading": False}, rep["notes"])
        # the workbook made from the same call says the same total
        data, kind, _ = self.backend.instruct_file(self.ana, fid)
        self.assertEqual(kind, "xlsx")
        self.assertIn("<v>5677.75</v>", parts(data)["xl/worksheets/sheet2.xml"])
        from operator_api import models as m
        m.InstructReport(**rep)   # the route's response model takes it
        # another person: the file's own 404, never the report
        with self.assertRaises(UserFacing) as ctx:
            self.backend.instruct_file_report(self.ben, fid)
        self.assertEqual(ctx.exception.status, 404)

    def _kept(self, name: str, kind: str, data: bytes) -> str:
        """A file kept with no report (as ``plx.build_file`` keeps a sandbox-built file)."""
        return self.backend.instruct_uploads.prepare(self.ana.key, name=name, kind=kind,
                                                     data=data, target=None)["file_id"]

    # the file is read in the build sandbox, as the server reads it; a host that refuses
    # bubblewrap its namespaces (sb4ec, 12-13 suite) cannot (operator_api.tests.test_file_build)
    @unittest.skipUnless(_sandbox_runs(), "this host does not let bubblewrap make namespaces")
    def test_a_file_with_no_kept_report_shows_its_own_content_never_a_404(self) -> None:
        from operator_api import models as m
        # a workbook built in the sandbox: every sheet and every row, at 1, 10 and 60 rows
        for n in (1, 10, 60):
            body = "\n".join(f"| R{i} | {i}.50 |" for i in range(n))
            fid = self._kept(f"built{n}.xlsx", "xlsx",
                             files.make("xlsx", f"| Ref | Amount |\n|---|---|\n{body}"))
            rep = self.backend.instruct_file_report(self.ana, fid)
            m.InstructReport(**rep)   # the payload the frozen app renders
            sec = next(x for x in rep["sections"] if x["name"] != "Read Me")
            self.assertEqual(len(sec["rows"]), n, n)
            self.assertEqual([c["name"] for c in sec["columns"]], ["Ref", "Amount"])
            self.assertEqual(sec["rows"][-1][0], f"R{n - 1}")
            self.assertIsNone(rep.get("page_url"))   # the app's table view, not a frame
        # a Word file: its headings and paragraphs, and its table
        docx = files.make("docx", "# Findings\nAll paid on time.\n\n| PO | Days |\n|---|---|\n"
                                  "| 5447 | 3 |")
        rep = self.backend.instruct_file_report(self.ana, self._kept("memo.docx", "docx", docx))
        m.InstructReport(**rep)
        self.assertIn("All paid on time.", [x["text"] for x in rep["notes"]])
        self.assertIn(["5447", "3"], [r for sec in rep["sections"] for r in sec["rows"]])
        # an interactive page: its visible text, never its script
        page = (b"<html><head><script>var secret='x'</script></head><body><h1>Late POs</h1>"
                b"<p>3 open</p></body></html>")
        rep = self.backend.instruct_file_report(self.ana, self._kept("late.html", "html", page))
        texts = [x["text"] for x in rep["notes"]]
        self.assertIn("Late POs", texts)
        self.assertIn("3 open", texts)
        self.assertNotIn("secret", " ".join(texts))
        # a picture, and a file that does not parse: the payload says so (no 404, no guess)
        for name, kind, data in (("chart.png", "png", b"\x89PNG\r\n"),
                                 ("broken.xlsx", "xlsx", b"not a zip")):
            rep = self.backend.instruct_file_report(self.ana, self._kept(name, kind, data))
            m.InstructReport(**rep)
            self.assertEqual(rep["sections"], [])
            self.assertIn("open the file itself", rep["notes"][0]["text"])
        # the file's own door still decides: another person gets its 404
        with self.assertRaises(UserFacing) as ctx:
            self.backend.instruct_file_report(self.ben, fid)
        self.assertEqual(ctx.exception.status, 404)

    def test_unknown_file_id_is_not_found(self) -> None:
        for fid in ("f_" + "0" * 24, "../../etc", ""):
            with self.assertRaises(UserFacing):
                self.backend.instruct_file_report(self.ana, fid)


if __name__ == "__main__":
    unittest.main()
