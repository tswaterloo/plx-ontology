"""``operating.file_measure``: what a made file holds. Charts and tables as the house
builders placed them (``Placement`` through ``instruct_files.make``), never guessed from
the file's text; the length measured from the bytes. Evidence: isolated-fixture."""
from __future__ import annotations

import io
import re
import unittest
from unittest import mock
import zipfile

from operating import chart_ooxml as ox
from operating import file_measure as fm
from operating import instruct_files as files
from operator_api import charts as ch

try:
    import pypdf  # noqa: F401
    import reportlab  # noqa: F401
    PDF = True
except ImportError:
    PDF = False

KINDS = ("pptx", "docx", "xlsx", "pdf") if PDF else ("pptx", "docx", "xlsx")


def chart(spec, cols, rows, title):
    return ch.build(ch.parse(spec), cols, rows, title=title)


BAR = chart({"type": "bar", "x": "c", "y": ["t"]}, ["c", "t"], [["a", 1], ["b", 2]],
            "Top Customers")
KPI = chart({"type": "kpi", "y": ["t"]}, ["t"], [[5]], "Open balance")
HEAT = chart({"type": "heatmap", "x": "m", "y": ["t"], "split": "c"}, ["m", "c", "t"],
             [["2026-01", "a", 1], ["2026-02", "b", 2], ["2026-01", "b", 3]], "Heat by month")
GRID = chart({"type": "table", "x": "c", "y": ["t"]}, ["c", "t"], [["a", 1], ["b", 2]],
             "Chart table")
FACET = chart({"type": "line", "x": "m", "y": ["t"], "facet": "c"}, ["m", "c", "t"],
              [["2026-01", "a", 1], ["2026-02", "a", 2], ["2026-01", "b", 3],
               ["2026-02", "b", 4]], "Sales by customer")
TABLE = files.table("Open invoices", ["customer", "balance"],
                    [["a", "1"], ["b", "2"], ["c", "3"]])
CONTENT = "# One\n[chart 1]\n[table 1]\n- point\n\n# Two\n- more\n\n# Three\n- last"


def made(kind, charts=(), tables=(), content=CONTENT):
    placed = fm.Placement()
    data = files.make(kind, content, list(charts), list(tables), placed=placed)
    return placed.made(), data


class Placed(unittest.TestCase):
    def test_every_chart_kind_is_one_drawn_chart_in_every_kind(self):
        # a heatmap, a coloured table and KPI tiles have no chart part (drawn as a
        # table); small multiples write a part each: each is still one chart drawn
        for kind in KINDS:
            for c, shown in ((BAR, "chart"), (KPI, "table"), (HEAT, "table"),
                             (GRID, "table"), (FACET, "chart")):
                got, _ = made(kind, [c])
                self.assertEqual(got["charts"], [{"title": c["title"], "drawn": True,
                                                  "drawn_as": shown}], (kind, c["kind"]))
                self.assertEqual(got["mismatch"], [], (kind, c["kind"]))

    def test_a_faceted_chart_beside_a_dropped_one_shows_the_dropped_one(self):
        # facets write two parts; they never stand in for the bar chart that was not drawn
        real = ox.embedded_charts
        none_for_bar = lambda c, *a, **k: [] if c.get("title") == "Top Customers" \
            else real(c, *a, **k)
        for kind in ("pptx", "docx"):
            with mock.patch.object(ox, "embedded_charts", none_for_bar):
                got, data = made(kind, [FACET, BAR],
                                 content="# Top Customers\n[chart 1]\n[chart 2]")
            self.assertEqual([c["drawn"] for c in got["charts"]], [True, False], kind)
            self.assertEqual(got["mismatch"], [
                "chart 2 (Top Customers) asked for, not drawn: no chart could be drawn "
                "from its rows"], kind)
            with zipfile.ZipFile(io.BytesIO(data)) as z:   # the facets' two parts are there
                self.assertEqual(len([n for n in z.namelist()
                                      if re.fullmatch(r"\w+/charts/chart\d+\.xml", n)]), 2)

    def test_charts_past_the_most_a_file_holds_are_not_drawn_and_said(self):
        many = [chart({"type": "bar", "x": "c", "y": ["t"]}, ["c", "t"], [["a", 1]],
                      f"Chart {n}") for n in range(1, files.MAX_DOC_CHARTS + 2)]
        for kind in KINDS:
            got, _ = made(kind, many, content="# R\n- point")
            self.assertEqual([c["drawn"] for c in got["charts"]],
                             [True] * files.MAX_DOC_CHARTS + [False], kind)
            self.assertEqual(got["mismatch"], [
                f"chart {files.MAX_DOC_CHARTS + 1} (Chart {files.MAX_DOC_CHARTS + 1}) "
                f"asked for, not drawn: a file holds at most {files.MAX_DOC_CHARTS} "
                "charts"], kind)

    @unittest.skipUnless(PDF, "pypdf and reportlab are optional")
    def test_pdf_charts_are_placed_whatever_their_titles(self):
        # a title longer than the 90 characters drawn, one shared with a table placed
        # under a heading, two charts of one title: each drawn chart is recorded once
        long = chart({"type": "bar", "x": "c", "y": ["t"]}, ["c", "t"], [["a", 1]],
                     "Open invoice balance by customer and by month for the current fiscal "
                     "year, in Canadian dollars, all regions")
        same = files.table("Top Customers", ["customer", "balance"], [["a", "1"]])
        got, _ = made("pdf", [long, BAR, BAR], [same],
                      content="# Top Customers\n[table 1]\n\n# Charts\n[chart 1]\n[chart 2]")
        self.assertEqual([c["drawn"] for c in got["charts"]], [True, True, True])
        self.assertEqual(got["tables"], [{"title": "Top Customers", "placed": True,
                                          "rows": 1}])
        self.assertEqual(got["mismatch"], [])

    def test_a_dropped_chart_is_a_mismatch_though_a_heading_bears_its_title(self):
        with mock.patch.object(ox, "embedded_charts", lambda *a, **k: []):
            got, _ = made("docx", [BAR], content="# Top Customers\n[chart 1]\n- Top Customers")
        self.assertFalse(got["charts"][0]["drawn"])
        self.assertEqual(len(got["mismatch"]), 1)

    def test_tables_are_placed_with_their_rows_in_every_kind(self):
        wide = files.table("Receivables aging detail",
                           [f"metric_column_{n}_long_name" for n in range(14)],
                           [[n * r for n in range(14)] for r in range(30)])
        for kind in (*KINDS, "csv"):
            got, _ = made(kind, [], [TABLE, wide], content="# Report\n[table 2]\n- note")
            self.assertEqual(got["tables"], [
                {"title": "Open invoices", "placed": True, "rows": 3},
                {"title": "Receivables aging detail", "placed": True, "rows": 30}], kind)
            self.assertEqual(got["mismatch"], [], kind)

    def test_a_table_left_unplaced_is_a_mismatch(self):
        placed = fm.Placement()
        placed.expect([], [TABLE])
        self.assertEqual(placed.record()["mismatch"], [
            "table 1 (Open invoices) asked for, not placed: the file maker placed it nowhere"])

    def test_nothing_asked_is_nothing_claimed(self):
        got, _ = made("pptx", content="# One\n- a")
        self.assertEqual((got["charts"], got["tables"], got["mismatch"]), ([], [], []))


class Bytes(unittest.TestCase):
    def test_pptx_slides_are_the_decks_own_slide_list(self):
        got, data = made("pptx", [BAR], [TABLE])
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            listed = len(re.findall(r"<p:sldId ", z.read("ppt/presentation.xml").decode()))
        self.assertEqual(got["slides"], listed)
        narrative, _ = made("pptx", [BAR], content=CONTENT.replace("[table 1]\n", ""))
        self.assertEqual(narrative["slides"], 3)

    def test_docx_gives_words_never_pages(self):
        got, _ = made("docx", [BAR], [TABLE])
        self.assertNotIn("pages", got)
        self.assertEqual(got["not_measured"], ["pages"])
        self.assertGreater(got["words"], 10)

    def test_xlsx_gives_each_sheet_with_its_last_row(self):
        got, _ = made("xlsx", [BAR], [TABLE])
        names = [s["name"] for s in got["sheets"]]
        self.assertIn("Read Me", names)
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(isinstance(s["last_row"], int) and s["last_row"] > 0
                            for s in got["sheets"]))

    def test_csv_data_rows_leave_out_the_header_and_keep_a_quoted_line_break(self):
        got, _ = made("csv", [], [TABLE], content="[table 1]")
        self.assertEqual(got["data_rows"], 3)
        quoted = '﻿name,note\r\na,"two\r\nlines"\r\nb,plain\r\n'.encode("utf-8")
        self.assertEqual(fm.measure("csv", quoted), {"data_rows": 2})

    @unittest.skipUnless(PDF, "pypdf and reportlab are optional")
    def test_pdf_pages_are_counted_and_a_long_one_is_not_one_page(self):
        one, _ = made("pdf", [BAR], [TABLE])
        self.assertEqual(one["pages"], 1)
        long, _ = made("pdf", content="# Long\n" + "\n".join(
            f"- line {n} " + "word " * 25 for n in range(120)))
        self.assertGreater(long["pages"], 1)

    def test_measuring_that_fails_says_unreadable(self):
        self.assertIn("unreadable", fm.made("pptx", b"not a zip", name="x.pptx"))
        self.assertIn("unreadable", fm.made("xlsx", b"", name="x.xlsx"))
        boom = mock.Mock(side_effect=RuntimeError("no"))
        with mock.patch.dict(fm._MEASURES, {"pptx": boom}):
            data = files.make("pptx", CONTENT, [BAR], [TABLE], placed=(placed := fm.Placement()))
        self.assertTrue(data)   # the file is made all the same
        self.assertEqual(placed.made(),
                         {"unreadable": "RuntimeError: the file could not be measured"})
        self.assertEqual(fm.Placement().made(), {"unreadable": "the file was not measured"})

    def test_a_file_made_again_starts_its_record_over(self):
        placed = fm.Placement()
        files.make("pptx", CONTENT, [BAR, KPI], [TABLE], placed=placed)
        files.make("docx", "# Plain\n- text", [], [], placed=placed)
        got = placed.made()
        self.assertEqual((got["charts"], got["tables"], got["mismatch"]), ([], [], []))
        self.assertIn("words", got)


if __name__ == "__main__":
    unittest.main()
