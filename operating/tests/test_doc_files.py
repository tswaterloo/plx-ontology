"""The general document edits (``doc_edit``): a person's own file changed in place (find and
replace, a form's blanks, an Excel cell), every other part of it kept, and a redline of two
versions; the output contract of each, checked in the bytes. Evidence: isolated-fixture."""
import io
import unittest
import zipfile

from operating import doc_edit


def parts(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    return {n: z.read(n).decode("utf-8", "replace") for n in z.namelist()}


def docx(*paras, table=()):
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    rows = "".join("<w:tr>" + "".join(
        f"<w:tc><w:p><w:r><w:rPr><w:b/></w:rPr><w:t>{c}</w:t></w:r></w:p></w:tc>" if c
        else "<w:tc><w:p/></w:tc>" for c in r) + "</w:tr>" for r in table)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="{w}"><w:body>' + "".join(
            f'<w:p><w:pPr><w:jc w:val="center"/></w:pPr><w:r><w:rPr><w:i/></w:rPr>'
            f"<w:t>{p}</w:t></w:r></w:p>" for p in paras)
            + (f"<w:tbl>{rows}</w:tbl>" if rows else "") + "</w:body></w:document>")
        z.writestr("word/styles.xml", "<styles>kept</styles>")
    return out.getvalue()


class EditsTest(unittest.TestCase):
    def test_changes_apply_together_or_not_at_all(self):
        data = docx("Price 14.20", "Total 355.00")
        new, diff = doc_edit.edit("q.docx", data, {"changes": [
            {"find": "14.20", "replace": "12.50"}, {"find": "355.00", "replace": "312.50"}]})
        self.assertEqual(doc_edit.text_of("q.docx", new).split(),
                         ["Price", "12.50", "Total", "312.50"])
        self.assertEqual(len(diff), 2)
        self.assertEqual(parts(new)["word/styles.xml"], "<styles>kept</styles>")
        with self.assertRaises(doc_edit.Refused):
            doc_edit.edit("q.docx", data, {"changes": [{"find": "14.20", "replace": "1"},
                                                       {"find": "nope", "replace": "2"}]})
        for bad in ({"changes": []}, {"changes": [{"changes": []}]},
                    {"changes": [{"find": "a", "replace": "b"}], "find": "x"},
                    {"changes": [{}] * (doc_edit.MAX_CHANGES + 1)}):
            with self.assertRaises(doc_edit.Refused):
                doc_edit.edit("q.docx", data, bad)

    def test_a_forms_blanks_fill_by_label_and_nothing_is_guessed(self):
        data = docx("Certificate", table=[("Product", ""), ("Test", "Spec", "Result"),
                                          ("pH", "4.5", ""), ("Odour", "Mint", "")])
        labels = [b["label"] for b in doc_edit.form_blanks(data)]
        self.assertEqual(labels, ["Product", "pH / Result", "Odour / Result"])
        new, diff = doc_edit.edit("c.docx", data, {"fields": {"product": "Body Wash",
                                                              "pH / Result": 5.23}})
        self.assertEqual([d["after"] for d in diff], ["Body Wash", "5.23"])
        body = parts(new)["word/document.xml"]
        self.assertIn("Body Wash", body)
        self.assertNotRegex(body, r"<w:b\s*/></w:rPr><w:t[^>]*>Body Wash")  # not the label's
        self.assertRegex(body, r'<w:jc w:val="center"\s*/>')              # the rest kept
        for wanted in ({"Colour": "green"}, {}, {"Product": ""}, {"Product": None}):
            with self.assertRaises(doc_edit.Refused):
                doc_edit.edit("c.docx", data, {"fields": wanted})
        filled, _ = doc_edit.edit("c.docx", data, {"fields": {"Product": "A"}})
        with self.assertRaisesRegex(doc_edit.Refused, "find and replace"):
            doc_edit.edit("c.docx", filled, {"fields": {"Product": "B"}})
        with self.assertRaises(doc_edit.Refused):
            doc_edit.edit("c.xlsx", data, {"fields": {"Product": "B"}})

    def test_an_excel_date_cell_keeps_a_date_and_an_empty_cell_can_be_written(self):
        styles = ('<styleSheet><numFmts><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/>'
                  '</numFmts><cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="164"/>'
                  "</cellXfs></styleSheet>")
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("xl/workbook.xml", '<workbook xmlns:r="r"><sheets><sheet name="S" '
                       'sheetId="1" r:id="rId1"/></sheets></workbook>')
            z.writestr("xl/_rels/workbook.xml.rels", '<Relationships><Relationship Id="rId1" '
                       'Target="worksheets/sheet1.xml"/></Relationships>')
            z.writestr("xl/styles.xml", styles)
            z.writestr("xl/worksheets/sheet1.xml", '<worksheet><sheetData><row r="2">'
                       '<c r="A2"><v>1</v></c><c r="C2" s="1"><v>46191</v></c></row>'
                       "</sheetData></worksheet>")
        new, diff = doc_edit.edit("p.xlsx", out.getvalue(), {"changes": [
            {"sheet": "S", "cell": "C2", "value": "2026-12-14"},
            {"sheet": "S", "cell": "B2", "value": 506.48}]})
        sheet = parts(new)["xl/worksheets/sheet1.xml"]
        self.assertIn('<c r="C2" s="1"><v>46370</v></c>', sheet)
        self.assertLess(sheet.index('r="A2"'), sheet.index('r="B2"'))
        self.assertLess(sheet.index('r="B2"'), sheet.index('r="C2"'))
        self.assertEqual(diff[0]["before"], "2026-06-18")

    def test_a_redline_marks_exactly_what_changed_in_the_newer_version(self):
        old = docx("Validity 30 days.", "Price 21.80 per unit.", "Freight at cost.")
        new = docx("Validity 30 days.", "Price 22.40 per unit.", "Labels from buyer.")
        red, changed = doc_edit.redline("v1.docx", old, "v2.docx", new)
        body = parts(red)["word/document.xml"]
        self.assertEqual([(c["before"], c["after"]) for c in changed], [
            ("Price 21.80 per unit.", "Price 22.40 per unit."),
            ("Freight at cost.", "Labels from buyer.")])
        self.assertRegex(body, r"<w:delText[^>]*>21\.80</w:delText>")
        self.assertRegex(body, r"<w:ins [^>]*><w:r><w:rPr><w:i/></w:rPr><w:t[^>]*>22\.40<")
        self.assertIn("<w:t>Validity 30 days.</w:t>", body)    # an unchanged one as it was
        self.assertEqual(parts(red)["word/styles.xml"], "<styles>kept</styles>")
        with self.assertRaises(doc_edit.Refused):
            doc_edit.redline("v1.docx", old, "v1b.docx", old)
        with self.assertRaises(doc_edit.Refused):
            doc_edit.redline("v1.docx", old, "v2.pptx", new)


if __name__ == "__main__":
    unittest.main()
