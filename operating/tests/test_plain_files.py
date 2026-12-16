"""Plain files (``operating.plain_files``): the only files the Workbench writes itself. A
workbook is its header and typed rows and nothing designed; an export keeps every row and
says what it is drawn from; Assist's documents hold the text as written; nothing is cut and
an unknown kind is refused. Checked in the bytes. Evidence: isolated-fixture."""
from __future__ import annotations

import io
import re
import time
import unittest
import zipfile
from decimal import Decimal

from operating import plain_files as pf

VISA = "4111 1111 1111 1111"


def parts(data: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n: z.read(n).decode("utf-8") for n in z.namelist()}


def sheets(data: bytes) -> dict[str, str]:
    p = parts(data)
    names = re.findall(r'<sheet name="([^"]*)" sheetId="(\d+)"', p["xl/workbook.xml"])
    return {n: p[f"xl/worksheets/sheet{i}.xml"] for n, i in names}


class Workbook(unittest.TestCase):
    def test_cells_are_typed_by_their_form_only_and_nothing_is_styled(self):
        rows = [["Code", "Qty", "Due", "Total", "Note", "Big"],
                ["00412", "12.50", "2026-11-20", "16,704.00 CAD", "=HYPERLINK(1)", "1234567890123456"],
                ["A-1", 7, None, Decimal("0.10"), True, 1e-7]]
        xml = sheets(pf.workbook([pf.Sheet("T", rows)]))["T"]
        self.assertIn('<c r="A2" t="inlineStr"><is><t>00412</t></is></c>', xml)   # a code
        self.assertIn('<c r="B2"><v>12.50</v></c>', xml)                         # exact digits
        self.assertIn('<c r="C2" s="1"><v>46346</v></c>', xml)                   # a date
        self.assertIn("<t>16,704.00 CAD</t>", xml)                               # no guessing
        self.assertIn("<t>=HYPERLINK(1)</t>", xml)                               # never a formula
        self.assertNotIn("<f>", xml)
        self.assertIn("<t>1234567890123456</t>", xml)                            # > 15 digits
        self.assertIn('<c r="D3"><v>0.10</v></c>', xml)
        self.assertIn('<c r="E3" t="b"><v>1</v></c>', xml)
        self.assertIn('<c r="F3"><v>0.0000001</v></c>', xml)
        self.assertNotIn('r="C3"', xml)                                          # empty: no cell
        self.assertIn("<t>Qty</t>", xml)                                         # header is text
        styles = parts(pf.workbook([pf.Sheet("T", rows)]))["xl/styles.xml"]
        self.assertIn('<cellXfs count="2">', styles)       # general, and Excel's own short date
        self.assertNotIn("solid", styles)
        self.assertNotRegex(xml, r"<cols>|<pane|autoFilter|<sheetView")

    def test_past_excels_own_limits_nothing_is_made_never_cut(self):
        with self.assertRaises(pf.Refused) as got:
            pf.workbook([pf.Sheet("T", [["x"]] * (pf.EXCEL_ROWS + 1))])
        self.assertEqual(got.exception.code, "table_size")
        with self.assertRaises(pf.Refused):
            pf.workbook([pf.Sheet("T", [["x" * (pf.EXCEL_CELL + 1)]])])
        with self.assertRaises(pf.Refused):
            pf.workbook([])

    def test_sheet_names_are_valid_and_unique(self):
        used: set = set()
        names = [pf.sheet_name("Open: POs / late", "S", used) for _ in range(3)]
        self.assertEqual(names, ["Open POs late", "Open POs late (2)", "Open POs late (3)"])
        self.assertEqual(pf.sheet_name("x" * 40, "S", set()), "x" * 31)
        self.assertEqual(pf.sheet_name("[]", "Fallback", set()), "Fallback")


CHART = {"kind": "bar", "title": "Spend by supplier", "x": "supplier",
         "labels": ["Acme", "Beta"], "series": [{"name": "open", "values": [10.5, None]}],
         "rows": 40, "shown": 2, "partial": True, "currency": "CAD", "sql": "SELECT  a\nFROM b",
         "as_of": "2026-12-14T10:00:00Z"}


class Export(unittest.TestCase):
    def test_every_table_and_chart_row_with_where_it_comes_from(self):
        data = pf.export(title="Late", summary=f"Ship today (unverified)\nCard {VISA}",
                         tables=[{"title": "Open POs", "columns": ["PO", "Open"],
                                  "rows": [["PO-1", "10.00"], ["PO-2", "5"]],
                                  "sql": "SELECT *\n FROM po", "as_of": "2026-12-14",
                                  "total_rows": 9, "truncated": True}],
                         charts=[CHART],
                         citations=[{"label": "Total", "sql": "SELECT 1", "count": 3}])
        got = sheets(data)
        self.assertEqual(list(got), ["Answer", "Open POs", "Spend by supplier", "Sources"])
        self.assertNotIn("unverified", got["Answer"])
        self.assertNotIn("1111 1111 1111", "".join(got.values()))       # masked
        self.assertIn("<t>Acme</t>", got["Spend by supplier"])
        self.assertIn("<v>10.5</v>", got["Spend by supplier"])
        src = got["Sources"]
        self.assertIn("2 of 9 rows shown (preview)", src)                # no silent limit
        self.assertIn("SELECT * FROM po", src)                           # the whole statement
        self.assertIn("The chart shows 2 of them.", src)
        self.assertIn("Amounts in CAD.", src)
        self.assertIn("SELECT 1", src)

    def test_nothing_or_a_misaligned_chart_is_refused(self):
        with self.assertRaises(ValueError):
            pf.export(title="x")
        with self.assertRaises(ValueError):
            pf.export(charts=[dict(CHART, labels=["only one"])])
        with self.assertRaises(ValueError):
            pf.export(charts=[dict(CHART, trend="bad")])

    def test_small_multiples_and_scatter_keep_every_point(self):
        facet = {"kind": "line", "x": "m", "spec": {"facet": "c"}, "labels": [], "series": [],
                 "panels": [{"title": "a", "labels": ["1", "2"],
                             "series": [{"name": "t", "values": [1, 2]}]},
                            {"title": "b", "labels": ["1"],
                             "series": [{"name": "u", "values": [3]}]}]}
        self.assertEqual(pf.chart_table(facet), [["c", "m", "t", "u"], ["a", "1", 1, None],
                                                 ["a", "2", 2, None], ["b", "1", None, 3]])
        scatter = {"kind": "scatter", "x": "x", "spec": {"label": "item"}, "labels": ["p", "q"],
                   "xs": [1, 2], "series": [{"name": "y", "values": [5, 6]}]}
        self.assertEqual(pf.chart_table(scatter), [["item", "x", "y"], ["p", 1, 5], ["q", 2, 6]])

    def test_one_ten_sixty_and_many_rows_none_lost_or_doubled_and_fast(self):
        for n in (1, 10, 60, 20000):
            rows = [[f"PO-{i}", str(i)] for i in range(n)]
            start = time.monotonic()
            data = pf.export(tables=[{"title": "T", "columns": ["PO", "N"], "rows": rows}])
            took = time.monotonic() - start
            xml = sheets(data)["T"]
            self.assertEqual(len(re.findall(r"<row ", xml)), n + 1, n)
            self.assertEqual(len(set(re.findall(r"<t>(PO-\d+)</t>", xml))), n, n)
            self.assertLess(took, 5.0, n)


class AssistDocuments(unittest.TestCase):
    TEXT = ("# Report\nSome **bold** words; PO Number: _____\n\n## Orders\n| PO | Qty |\n"
            "|---|---|\n| 0012 | 5 |\n| A-1 | 12.50 |\n\nTotal line")

    def test_each_kind_holds_the_text_as_written(self):
        csv = pf.document("csv", self.TEXT).decode("utf-8-sig")
        self.assertIn("PO,Qty\r\n0012,5\r\n", csv)
        x = sheets(pf.document("xlsx", self.TEXT))
        self.assertEqual(list(x), ["Report", "Orders"])
        self.assertIn("<t>0012</t>", x["Orders"])
        self.assertIn("<v>12.50</v>", x["Orders"])
        doc = parts(pf.document("docx", self.TEXT))["word/document.xml"]
        self.assertIn("PO Number: _____", doc)          # a form's blank stays a blank
        self.assertIn("<w:b/></w:rPr><w:t xml:space=\"preserve\">bold</w:t>", doc)
        self.assertIn("<w:tbl>", doc)
        deck = parts(pf.document("pptx", self.TEXT))
        self.assertIn("<a:tbl>", deck["ppt/slides/slide2.xml"])   # Orders: its table
        self.assertIn("Total line", deck["ppt/slides/slide3.xml"])   # then its line, in order
        self.assertTrue(pf.document("pdf", self.TEXT).startswith(b"%PDF"))

    def test_a_long_part_continues_on_the_next_slide_and_nothing_is_dropped(self):
        lines = "\n".join(f"- line {i}" for i in range(40))
        table = "| a | b |\n" + "\n".join(f"| r{i} | {i} |" for i in range(30))
        deck = parts(pf.document("pptx", f"# Long\n{lines}\n{table}"))
        text = "".join(v for k, v in deck.items() if k.startswith("ppt/slides/slide"))
        for i in range(40):
            self.assertIn(f"- line {i}<", text)
        for i in range(30):
            self.assertIn(f">r{i}<", text)

    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(pf.Refused):
            pf.document("odt", "x")


if __name__ == "__main__":
    unittest.main()
