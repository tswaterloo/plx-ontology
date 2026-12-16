"""``operating.file_measure``: what a file holds, measured from its bytes, never guessed from
its text. Evidence: isolated-fixture."""
from __future__ import annotations

import io
import re
import unittest
from unittest import mock
import zipfile

from operating import file_measure as fm
from operating import plain_files as pf

try:
    import pypdf  # noqa: F401
    PDF = True
except ImportError:
    PDF = False

CONTENT = ("# One\n| customer | balance |\n|---|---|\n| a | 1 |\n| b | 2 |\n| c | 3 |\n"
           "- point\n\n# Two\n- more\n\n# Three\n- last")


class Bytes(unittest.TestCase):
    def test_pptx_slides_are_the_decks_own_slide_list(self):
        data = pf.document("pptx", CONTENT)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            listed = len(re.findall(r"<p:sldId ", z.read("ppt/presentation.xml").decode()))
        self.assertEqual(fm.made("pptx", data)["slides"], listed)

    def test_docx_gives_words_never_pages(self):
        got = fm.made("docx", pf.document("docx", CONTENT), name="x.docx")
        self.assertNotIn("pages", got)
        self.assertEqual(got["not_measured"], ["pages"])
        self.assertGreater(got["words"], 10)

    def test_xlsx_gives_each_sheet_with_its_last_row(self):
        got = fm.made("xlsx", pf.document("xlsx", CONTENT))
        self.assertEqual([(s["name"], s["last_row"]) for s in got["sheets"]],
                         [("One", 5), ("Two", 1), ("Three", 1)])

    def test_csv_data_rows_leave_out_the_header_and_keep_a_quoted_line_break(self):
        self.assertEqual(fm.made("csv", pf.document("csv", "| a | b |\n| 1 | 2 |\n| 3 | 4 |")),
                         {"data_rows": 2})
        quoted = '\ufeffname,note\r\na,"two\r\nlines"\r\nb,plain\r\n'.encode("utf-8")
        self.assertEqual(fm.measure("csv", quoted), {"data_rows": 2})

    @unittest.skipUnless(PDF, "pypdf is optional")
    def test_pdf_pages_are_counted_and_a_long_one_is_not_one_page(self):
        self.assertEqual(fm.made("pdf", pf.document("pdf", CONTENT))["pages"], 1)
        long = pf.document("pdf", "# Long\n" + "\n".join(
            f"- line {n} " + "word " * 25 for n in range(120)))
        self.assertGreater(fm.made("pdf", long)["pages"], 1)

    def test_measuring_that_fails_says_unreadable(self):
        self.assertIn("unreadable", fm.made("pptx", b"not a zip", name="x.pptx"))
        self.assertIn("unreadable", fm.made("xlsx", b"", name="x.xlsx"))
        boom = mock.Mock(side_effect=RuntimeError("no"))
        with mock.patch.dict(fm._MEASURES, {"pptx": boom}):
            self.assertEqual(fm.made("pptx", b"x"),
                             {"unreadable": "RuntimeError: the file could not be measured"})


if __name__ == "__main__":
    unittest.main()
