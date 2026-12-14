"""A workbook shown as a report page is read in the build sandbox, never in the API process."""
from __future__ import annotations

import io
import unittest
import zipfile
from unittest import mock

from operator_api import report_pages
from operator_api.tests.test_file_build import sandbox_runs


def workbook(rows, extra=None) -> bytes:
    cells = "".join(
        f'<row r="{i}">' + "".join(
            f'<c r="{"ABC"[j]}{i}" t="inlineStr"><is><t>{v}</t></is></c>' for j, v in enumerate(r))
        + "</row>" for i, r in enumerate(rows, 1))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + cells + "</sheetData></worksheet>")
        for k, v in (extra or {}).items():
            z.writestr(k, v)
    return buf.getvalue()


def sparse_workbook(n: int) -> bytes:
    """n rows, each one cell in column XFD (the last)."""
    cells = "".join(f'<row r="{i}"><c r="XFD{i}" t="inlineStr"><is><t>v{i}</t></is></c></row>'
                    for i in range(1, n + 1))
    return _with_sheet(cells)


def _with_sheet(cells: str) -> bytes:
    base = zipfile.ZipFile(io.BytesIO(workbook([["h"]])))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as w:
        for i in base.infolist():
            if i.filename == "xl/worksheets/sheet1.xml":
                w.writestr(i.filename, '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + cells + "</sheetData></worksheet>")
            else:
                w.writestr(i, base.read(i.filename))
    return out.getvalue()


def in_process_parse_is_a_failure():
    stack = mock.patch.multiple(
        report_pages, create=True,
        **{n: mock.Mock(side_effect=AssertionError("parsed in the API process"))
           for n in ("_sheet_sections_here", "_docx_parts_here", "_pptx_notes_here",
                     "_pdf_notes_here")})
    return stack


@unittest.skipUnless(sandbox_runs(), "this host does not let bubblewrap make namespaces")
class Sandboxed(unittest.TestCase):
    def test_normal_workbook_and_csv_keep_every_row(self):
        with in_process_parse_is_a_failure():
            got = report_pages.from_file(
                workbook([["Item", "Qty"], ["Bolt", "5"], ["Nut", "7"]]), "xlsx", "a.xlsx")
            csv = report_pages.from_file(b"a,b\n1,2\n3,4\n", "csv", "a.csv")
        sec = got["sections"][0]
        self.assertEqual([c["name"] for c in sec["columns"]][:2], ["Item", "Qty"])
        self.assertEqual(sec["rows"][0][:2], ["Bolt", "5"])
        self.assertEqual(len(sec["rows"]), 2)
        self.assertEqual(csv["sections"][0]["rows"], [["1", "2"], ["3", "4"]])

    def test_long_sheet_is_paged_and_says_so(self):
        n = report_pages._SHOWN + 50
        got = report_pages.from_file(workbook([["h"]] + [[str(i)] for i in range(n)]),
                                     "xlsx", "big.xlsx")
        sec = got["sections"][0]
        self.assertEqual(len(sec["rows"]), report_pages._SHOWN)
        self.assertIn(f"{n + 1:,} rows", sec["note"])

    def test_wide_sparse_sheet_is_bounded(self):
        n = 20000
        with in_process_parse_is_a_failure():
            got = report_pages.from_file(sparse_workbook(n), "xlsx", "wide.xlsx")
        sec = got["sections"][0]
        self.assertLessEqual(len(sec["rows"]) * len(sec["columns"]), report_pages._CELLS)
        self.assertGreater(len(sec["rows"]), 0)
        self.assertIn("Shown here", sec["note"])
        self.assertIn(f"{n:,} rows", sec["note"])

    def test_docx_and_pptx_are_read_in_the_sandbox(self):
        W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        A = "http://schemas.openxmlformats.org/drawingml/2006/main"
        d, p = io.BytesIO(), io.BytesIO()
        with zipfile.ZipFile(d, "w") as z:
            z.writestr("word/document.xml", f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>Hello doc</w:t></w:r></w:p></w:body></w:document>')
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("ppt/slides/slide1.xml", f'<s xmlns:a="{A}"><a:p><a:t>Slide one</a:t></a:p></s>')
        with in_process_parse_is_a_failure():
            doc = report_pages.from_file(d.getvalue(), "docx", "a.docx")
            deck = report_pages.from_file(p.getvalue(), "pptx", "a.pptx")
        self.assertEqual(doc["notes"][0]["text"], "Hello doc")
        self.assertEqual(deck["notes"][0]["text"], "Slide one")

    def test_oversize_answer_is_never_loaded(self):
        with in_process_parse_is_a_failure(), mock.patch.object(report_pages, "_MOST_BYTES", 10):
            got = report_pages.from_file(workbook([["h"], ["1"]]), "xlsx", "a.xlsx")
        self.assertEqual(got["sections"], [])
        self.assertIn("could not be read", got["notes"][0]["text"])

    def test_zip_bomb_is_a_note_not_an_api_allocation(self):
        bomb = workbook([["h"], ["x"]], extra={"xl/media/pad.bin": b"\0" * (400 * 1024 * 1024)})
        self.assertLess(len(bomb), 2 * 1024 * 1024)
        with in_process_parse_is_a_failure():
            got = report_pages.from_file(bomb, "xlsx", "bomb.xlsx")
        self.assertTrue(got["sections"] or got["notes"])   # a payload, never a raise
        # a bomb in the sheet itself: over the parser's byte cap, said in a note
        sheet = workbook([["h"]], extra={})
        z = zipfile.ZipFile(io.BytesIO(sheet))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as w:
            for i in z.infolist():
                w.writestr(i, z.read(i.filename))
            w.writestr("xl/worksheets/sheet2.xml", b" " * (300 * 1024 * 1024))
        with in_process_parse_is_a_failure():
            got = report_pages.from_file(out.getvalue(), "xlsx", "bomb2.xlsx")
        self.assertTrue(got["sections"] or got["notes"])


class NoSandbox(unittest.TestCase):
    def test_missing_sandbox_is_said_never_parsed_in_process(self):
        with in_process_parse_is_a_failure(), \
                mock.patch("operator_api.file_build.run", side_effect=FileNotFoundError("bwrap")):
            got = report_pages.from_file(workbook([["h"], ["1"]]), "xlsx", "a.xlsx")
        self.assertEqual(got["sections"], [])
        self.assertIn("could not be read", got["notes"][0]["text"])


if __name__ == "__main__":
    unittest.main()
