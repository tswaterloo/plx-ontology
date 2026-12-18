"""The document editor's routes and saves (``operator_api.doc_api``, ``operating.office_edit``,
``operating.md_edit``): a Word file, a PowerPoint deck, a Markdown file and a PDF opened, edited
in place and saved as the saver's next version, the file's own formatting kept (every part no
edit touches byte for byte; inside the edited part only the changed paragraphs written; in a
Markdown file every block not changed byte for byte), the pieces it keeps (fields, tracked
changes, pictures) written back as they were and never dropped, link text edited inside its
link, tables and decks drawn as their styles say, the same version rules as the grid (stale,
unchanged, restore, another reader), every edit it cannot save refused.

Evidence: isolated-fixture (packages written here, stdlib; PDFs drawn with reportlab)."""
from __future__ import annotations

import io
import unittest
import zipfile

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operating import instruct_files as files
from operating import office_edit
from operator_api.app import create_app
from operator_api.auth import DevAuth, Reader, fixture_identity
from operator_api.mock import MockBackend

ANA_OID = "11111111-2222-3333-4444-555555555555"
BEN_OID = "66666666-7777-8888-9999-000000000000"
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" ' \
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ' \
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" ' \
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
CT = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
      '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>{}</Types>')


def _zip(parts: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return buf.getvalue()


def _para(text: str, *, style: str | None = None, bold: bool = False) -> str:
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    rpr = '<w:rPr><w:rFonts w:ascii="Georgia"/><w:b/><w:sz w:val="28"/></w:rPr>' if bold else \
        '<w:rPr><w:rFonts w:ascii="Georgia"/><w:color w:val="1F3864"/></w:rPr>'
    return f'<w:p>{ppr}<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def word(n_paras: int = 2) -> bytes:
    """A Word file as a company sends one: a header with the logo, a heading style, body
    paragraphs with their own fonts, a paragraph with a link, a table."""
    body = (_para("Quotation QT-9", style="Heading1")
            + "".join(_para(f"Line {i} of the letter", bold=(i == 0)) for i in range(n_paras))
            + '<w:p><w:hyperlink r:id="rLink"><w:r><w:t>petra.example</w:t></w:r></w:hyperlink></w:p>'
            + '<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/></w:tblPr>'
            + '<w:tr><w:tc>' + _para("Qty") + '</w:tc><w:tc>' + _para("Unit price") + '</w:tc></w:tr>'
            + '<w:tr><w:tc>' + _para("40") + '</w:tc><w:tc>' + _para("$12.50") + '</w:tc></w:tr></w:tbl>'
            + '<w:sectPr><w:headerReference w:type="default" r:id="rHdr"/><w:pgSz w:w="12240" w:h="15840"/>'
            + '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr>')
    header = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:hdr {W}><w:p><w:r><w:drawing>'
              '<wp:inline><wp:extent cx="1270000" cy="635000"/><a:graphic><a:graphicData><a:blip r:embed="rLogo"/>'
              '</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p></w:hdr>')
    styles = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles {W}>'
              '<w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/></w:rPr></w:rPrDefault></w:docDefaults>'
              '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
              '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
              '<w:pPr><w:jc w:val="center"/></w:pPr><w:rPr><w:b/><w:sz w:val="40"/></w:rPr></w:style></w:styles>')
    return _zip({
        "[Content_Types].xml": CT.format('<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'),
        "_rels/.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml": f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {W}><w:body>{body}</w:body></w:document>',
        "word/_rels/document.xml.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rHdr" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/><Relationship Id="rLink" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://petra.example" TargetMode="External"/></Relationships>',
        "word/header1.xml": header,
        "word/_rels/header1.xml.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rLogo" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/logo.png"/></Relationships>',
        "word/media/logo.png": PNG,
        "word/styles.xml": styles,
    })


def deck() -> bytes:
    """A deck with one slide: a title placeholder placed by its layout and a text box of its own."""
    ns = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
          'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
    rel = '<Relationship Id="{}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/{}" Target="{}"/>'
    rels = lambda *rs: '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(rel.format(*r) for r in rs) + "</Relationships>"  # noqa: E731
    xfrm = '<a:xfrm><a:off x="{}" y="{}"/><a:ext cx="{}" cy="{}"/></a:xfrm>'
    title_ph = '<p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>'
    slide = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:sld {ns}><p:cSld><p:spTree>'
             f'<p:sp>{title_ph}<p:spPr/><p:txBody><a:bodyPr/><a:p><a:r><a:rPr lang="en-US"/><a:t>Q4 review</a:t></a:r></a:p></p:txBody></p:sp>'
             '<p:sp><p:nvSpPr><p:cNvPr id="3" name="Box"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
             f'<p:spPr>{xfrm.format(914400, 2743200, 3657600, 914400)}</p:spPr><p:txBody><a:bodyPr/>'
             '<a:p><a:pPr algn="ctr"/><a:r><a:rPr lang="en-US" sz="2400"><a:solidFill><a:srgbClr val="C00000"/></a:solidFill></a:rPr><a:t>Sales up 12%</a:t></a:r></a:p></p:txBody></p:sp>'
             '</p:spTree></p:cSld></p:sld>')
    layout = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:sldLayout {ns}><p:cSld><p:spTree>'
              f'<p:sp>{title_ph}<p:spPr>{xfrm.format(457200, 274638, 8229600, 1143000)}</p:spPr></p:sp></p:spTree></p:cSld></p:sldLayout>')
    master = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:sldMaster {ns}><p:cSld><p:spTree/></p:cSld>'
              '<p:txStyles><p:titleStyle><a:lvl1pPr algn="ctr"><a:defRPr sz="4400" b="1"/></a:lvl1pPr></p:titleStyle></p:txStyles></p:sldMaster>')
    return _zip({
        "[Content_Types].xml": CT.format(""),
        "ppt/presentation.xml": f'<?xml version="1.0"?><p:presentation {ns}><p:sldIdLst><p:sldId id="256" r:id="rS1"/></p:sldIdLst><p:sldSz cx="9144000" cy="6858000"/></p:presentation>',
        "ppt/_rels/presentation.xml.rels": rels(("rS1", "slide", "slides/slide1.xml")),
        "ppt/slides/slide1.xml": slide,
        "ppt/slides/_rels/slide1.xml.rels": rels(("rL", "slideLayout", "../slideLayouts/slideLayout1.xml")),
        "ppt/slideLayouts/slideLayout1.xml": layout,
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": rels(("rM", "slideMaster", "../slideMasters/slideMaster1.xml")),
        "ppt/slideMasters/slideMaster1.xml": master,
    })


def word_with(body: str, table_styles: str = "") -> bytes:
    """A Word file with ``body`` as its body (and ``table_styles`` among its styles)."""
    styles = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles {W}>'
              '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
              + table_styles + '</w:styles>')
    return _zip({
        "[Content_Types].xml": CT.format(""),
        "word/document.xml": f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {W}><w:body>{body}</w:body></w:document>',
        "word/_rels/document.xml.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rLink" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://petra.example" TargetMode="External"/></Relationships>',
        "word/styles.xml": styles,
    })


def deck_with_objects() -> bytes:
    """A slide as decks Ask makes have them: a filled rounded card with white text on a slide
    background, a grouped text box, a table with fills, a bar chart, and a SmartArt diagram."""
    ns = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
          'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
          'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"')
    rel = '<Relationship Id="{}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/{}" Target="{}"/>'
    rels = lambda *rs: '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(rel.format(*r) for r in rs) + "</Relationships>"  # noqa: E731
    xfrm = '<a:xfrm><a:off x="{}" y="{}"/><a:ext cx="{}" cy="{}"/></a:xfrm>'
    solid = '<a:solidFill><a:srgbClr val="{}"/></a:solidFill>'
    card = ('<p:sp><p:nvSpPr><p:cNvPr id="2" name="Card"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
            f'<p:spPr>{xfrm.format(457200, 457200, 3000000, 1000000)}<a:prstGeom prst="roundRect"><a:avLst/></a:prstGeom>{solid.format("1F6F78")}</p:spPr>'
            f'<p:txBody><a:bodyPr anchor="ctr"/><a:p><a:r><a:rPr lang="en-US" sz="1400">{solid.format("FFFFFF")}</a:rPr><a:t>CAD 7.23M</a:t></a:r></a:p></p:txBody></p:sp>')
    group = ('<p:grpSp><p:nvGrpSpPr><p:cNvPr id="3" name="G"/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
             '<p:grpSpPr><a:xfrm><a:off x="1000000" y="3000000"/><a:ext cx="2000000" cy="1000000"/><a:chOff x="0" y="0"/><a:chExt cx="4000000" cy="2000000"/></a:xfrm></p:grpSpPr>'
             '<p:sp><p:nvSpPr><p:cNvPr id="4" name="T"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
             f'<p:spPr>{xfrm.format(2000000, 0, 2000000, 1000000)}</p:spPr><p:txBody><a:bodyPr/><a:p><a:r><a:rPr lang="en-US"/><a:t>Grouped note</a:t></a:r></a:p></p:txBody></p:sp></p:grpSp>')
    cell = lambda t, fill: (f'<a:tc><a:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:rPr lang="en-US" sz="1100"/><a:t>{t}</a:t></a:r></a:p></a:txBody>'  # noqa: E731
                            f'<a:tcPr marL="91440">{solid.format(fill) if fill else ""}</a:tcPr></a:tc>')
    table = ('<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="5" name="Table"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>'
             '<p:xfrm><a:off x="4000000" y="457200"/><a:ext cx="4000000" cy="1200000"/></p:xfrm><a:graphic>'
             '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table"><a:tbl><a:tblPr firstRow="1"/>'
             '<a:tblGrid><a:gridCol w="2000000"/><a:gridCol w="2000000"/></a:tblGrid>'
             f'<a:tr h="370840">{cell("Region", "E2E8F0")}{cell("Revenue", "E2E8F0")}</a:tr>'
             f'<a:tr h="370840">{cell("North", "")}{cell("1,200", "F1F5F9")}</a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame>')
    chart = ('<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="6" name="Chart"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>'
             '<p:xfrm><a:off x="4000000" y="2000000"/><a:ext cx="4000000" cy="3000000"/></p:xfrm><a:graphic>'
             '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart"><c:chart r:id="rC"/></a:graphicData></a:graphic></p:graphicFrame>')
    smart = ('<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="7" name="Diagram"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>'
             '<p:xfrm><a:off x="0" y="5000000"/><a:ext cx="1000000" cy="1000000"/></p:xfrm><a:graphic>'
             '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/diagram"/></a:graphic></p:graphicFrame>')
    slide = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:sld {ns}><p:cSld>'
             f'<p:bg><p:bgPr>{solid.format("F8FAFC")}<a:effectLst/></p:bgPr></p:bg><p:spTree>'
             f'{card}{group}{table}{chart}{smart}</p:spTree></p:cSld></p:sld>')
    pts = lambda vals: "".join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate(vals))  # noqa: E731
    chart_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><c:chartSpace '
                 'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                 '<c:chart><c:plotArea><c:barChart><c:barDir val="col"/><c:grouping val="clustered"/><c:ser><c:idx val="0"/>'
                 f'<c:tx><c:strRef><c:strCache><c:ptCount val="1"/>{pts(["CAD"])}</c:strCache></c:strRef></c:tx>'
                 f'<c:spPr>{solid.format("1F6F78")}</c:spPr>'
                 f'<c:cat><c:strRef><c:strCache><c:ptCount val="2"/>{pts(["North", "South"])}</c:strCache></c:strRef></c:cat>'
                 f'<c:val><c:numRef><c:numCache><c:formatCode>General</c:formatCode><c:ptCount val="2"/>{pts([120, 80])}</c:numCache></c:numRef></c:val>'
                 '</c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>')
    layout = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:sldLayout {ns}><p:cSld><p:spTree/></p:cSld></p:sldLayout>')
    master = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:sldMaster {ns}><p:cSld><p:spTree/></p:cSld>'
              '<p:txStyles><p:otherStyle><a:lvl1pPr><a:defRPr sz="1800"/></a:lvl1pPr></p:otherStyle></p:txStyles></p:sldMaster>')
    return _zip({
        "[Content_Types].xml": CT.format(""),
        "ppt/presentation.xml": f'<?xml version="1.0"?><p:presentation {ns}><p:sldIdLst><p:sldId id="256" r:id="rS1"/></p:sldIdLst><p:sldSz cx="9144000" cy="6858000"/></p:presentation>',
        "ppt/_rels/presentation.xml.rels": rels(("rS1", "slide", "slides/slide1.xml")),
        "ppt/slides/slide1.xml": slide,
        "ppt/slides/_rels/slide1.xml.rels": rels(("rL", "slideLayout", "../slideLayouts/slideLayout1.xml"), ("rC", "chart", "../charts/chart1.xml")),
        "ppt/charts/chart1.xml": chart_xml,
        "ppt/slideLayouts/slideLayout1.xml": layout,
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": rels(("rM", "slideMaster", "../slideMasters/slideMaster1.xml")),
        "ppt/slideMasters/slideMaster1.xml": master,
    })


def pdf_form() -> bytes:
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    c.drawString(72, 720, "Certificate of analysis")
    c.acroForm.textfield(name="lot", x=72, y=600, width=200, height=20, value="")
    c.save()
    return buf.getvalue()


def boxes_of(flow: list) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for it in flow:
        if it["t"] == "box":
            out[it["id"]] = it
        elif it["t"] == "table":
            for row in it["rows"]:
                for cell in row["cells"]:
                    out.update(boxes_of(cell["flow"]))
    return out


def as_edit(box: dict) -> list[dict]:
    """A box as the editor saves it untouched: each paragraph's runs and kept pieces in order."""
    return [{"id": p["id"], "runs": [{"keep": r["keep"]} if "keep" in r else {k: r[k] for k in ("r", "text", "b", "i", "u")}
                                     for r in p["runs"]]}
            for p in box["paras"]]


def members(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n: z.read(n) for n in z.namelist()}


class DocEditApiTests(unittest.TestCase):
    def setUp(self) -> None:
        guard = PeopleExclusion([])
        self.backend = MockBackend()
        self.backend.people_guard = lambda: guard
        self.backend.instruct_uploads = files.UploadDesk(None)
        ana, ben = (fixture_identity("plx", [f"entra:{oid}"]) for oid in (ANA_OID, BEN_OID))
        self.ana = TestClient(create_app(self.backend, DevAuth(ana, mode="mock"), secure_cookie=False),
                              base_url="http://testserver")
        self.ben = TestClient(create_app(self.backend, DevAuth(ben, mode="mock"), secure_cookie=False),
                              base_url="http://testserver")
        for client in (self.ana, self.ben):
            assert client.post("/api/auth/dev-login", json={}).status_code == 200
        self.ana_key = Reader(session=ana(), mode="mock", display_name="Ana").key

    def keep(self, data: bytes, name: str) -> str:
        return "file:" + self.backend.instruct_uploads.prepare(
            self.ana_key, name=name, kind=name.rsplit(".", 1)[-1], data=data, target=None)["file_id"]

    def open(self, handle: str, client=None, status: int = 200) -> dict:
        got = (client or self.ana).get("/api/files/doc", params={"handle": handle})
        self.assertEqual(got.status_code, status, got.text)
        return got.json()

    def save(self, handle: str, base: str, edit: dict, status: int = 200, client=None) -> dict:
        got = (client or self.ana).post("/api/files/doc/save", json={"handle": handle, "base": base, "edit": edit})
        self.assertEqual(got.status_code, status, got.text)
        return got.json()

    def download(self, url: str) -> bytes:
        got = self.ana.get(url)
        self.assertEqual(got.status_code, 200)
        return got.content

    def test_a_word_file_is_edited_in_place_and_keeps_its_formatting(self) -> None:
        original = word()
        handle = self.keep(original, "Quote QT-9.docx")
        body = self.open(handle)
        doc = body["doc"]
        self.assertEqual((body["kind"], doc["kind"], body["head"]), ("docx", "docx", handle))
        # the header's logo is a kept picture in its paragraph, the link's text is a run in its
        # link, the table's cells editable
        logo = doc["header"][0]["paras"][0]["runs"][0]
        self.assertEqual((logo["what"], logo["label"]), ("picture", "A picture, kept where it is."))
        self.assertTrue(logo["runs"][0]["pictures"][0]["src"].startswith("data:image/png;base64,"))
        boxes = boxes_of(doc["body"])
        main = boxes["b2"]
        heading, first, second, link = main["paras"]
        self.assertEqual((link["runs"][0]["text"], link["runs"][0]["link"]), ("petra.example", "https://petra.example"))
        self.assertEqual((heading["runs"][0]["b"], heading["css"]), (True, "text-align:center"))
        self.assertIn("font-size:20pt", heading["runs"][0]["css"])
        self.assertIn("font-family:'Georgia'", first["runs"][0]["css"])
        # change a word, take bold off the first line, split a new line in after it
        edit = as_edit(main)
        edit[1]["runs"][0].update(text="Line 0 of the letter, revised", b=False)
        edit.insert(2, {"id": None, "like": first["id"], "runs": [{"r": 0, "text": "A new line & more", "b": False, "i": True, "u": False}]})
        price = next(b for b in boxes.values() if b["paras"][0]["runs"][0]["text"] == "$12.50")
        cell_edit = as_edit(price)
        cell_edit[0]["runs"][0]["text"] = "$13.75"
        saved = self.save(handle, handle, {"boxes": {"b2": edit, price["id"]: cell_edit}})
        self.assertNotEqual(saved["handle"], handle)
        new = self.download(saved["download_url"])
        before, after = members(original), members(new)
        self.assertEqual(sorted(before), sorted(after))
        for name in before:
            if name != "word/document.xml":
                self.assertEqual(before[name], after[name], name)     # every other part byte for byte
        xml_before, xml_after = before["word/document.xml"].decode(), after["word/document.xml"].decode()
        # what was not edited is the same text: the heading, the second line, the link, the qty cell, the section
        for kept in (_para("Quotation QT-9", style="Heading1"), _para("Line 1 of the letter"), _para("40"),
                     '<w:hyperlink r:id="rLink"><w:r><w:t>petra.example</w:t></w:r></w:hyperlink>',
                     '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/>'):
            self.assertIn(kept, xml_after)
        self.assertNotIn("$12.50", xml_after)
        # the edited run keeps its own font and size; bold is turned off explicitly (its own w:b went)
        self.assertIn('<w:rPr><w:rFonts w:ascii="Georgia"/><w:sz w:val="28"/></w:rPr><w:t xml:space="preserve">Line 0 of the letter, revised</w:t>', xml_after)
        # the new paragraph is made from the one it was split from, its text escaped
        self.assertIn('<w:i/>', xml_after)
        self.assertIn("A new line &amp; more", xml_after)
        self.assertEqual(xml_before.count("<w:p>") + 1, xml_after.count("<w:p>"))
        reopened = boxes_of(self.open(handle)["doc"]["body"])["b2"]
        self.assertEqual([p["runs"][0]["text"] for p in reopened["paras"]],
                         ["Quotation QT-9", "Line 0 of the letter, revised", "A new line & more", "Line 1 of the letter", "petra.example"])
        self.assertEqual(len(self.open(handle)["versions"]), 2)
        # a viewer learns the newest version (Ana only: Ben is told nothing of it)
        got = self.ana.get("/api/files/versions", params={"handle": handle})
        self.assertEqual((got.status_code, got.json()["head"]), (200, saved["handle"]))
        self.assertEqual(self.ben.get("/api/files/versions", params={"handle": handle}).status_code, 404)

    def test_every_paragraph_kept_at_any_size(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(paragraphs=n):
                handle = self.keep(word(n), f"Letter {n}.docx")
                main = boxes_of(self.open(handle)["doc"]["body"])["b2"]
                self.assertEqual(len(main["paras"]), n + 2)
                edit = as_edit(main)
                for p in edit[1:-1]:
                    p["runs"][0]["text"] += " (checked)"
                saved = self.save(handle, handle, {"boxes": {"b2": edit}})
                xml = members(self.download(saved["download_url"]))["word/document.xml"].decode()
                for i in range(n):
                    self.assertEqual(xml.count(f"Line {i} of the letter (checked)<"), 1)
                self.assertEqual(xml.count("of the letter"), n)

    def test_a_slide_is_edited_where_it_sits(self) -> None:
        original = deck()
        handle = self.keep(original, "Q4.pptx")
        doc = self.open(handle)["doc"]
        slide = doc["slides"][0]
        title, box = slide["items"]
        # the title placed by its layout, styled by its master; the text box by its own place
        self.assertAlmostEqual(title["x"], 457200 / 9144000)
        self.assertEqual((title["flow"][0]["paras"][0]["runs"][0]["b"], title["flow"][0]["paras"][0]["css"]), (True, "text-align:center"))
        self.assertIn("font-size:calc(44pt * var(--de-fs, 1))", title["flow"][0]["paras"][0]["runs"][0]["css"])
        para = box["flow"][0]["paras"][0]
        self.assertIn("color:#C00000", para["runs"][0]["css"])
        edit = as_edit(box["flow"][0])
        edit[0]["runs"][0].update(text="Sales up 14%", u=True)
        saved = self.save(handle, handle, {"boxes": {box["flow"][0]["id"]: edit}})
        after = members(self.download(saved["download_url"]))
        for name, data in members(original).items():
            if name != "ppt/slides/slide1.xml":
                self.assertEqual(data, after[name], name)
        xml = after["ppt/slides/slide1.xml"].decode()
        self.assertIn('<a:rPr lang="en-US" sz="2400" u="sng"><a:solidFill><a:srgbClr val="C00000"/></a:solidFill></a:rPr><a:t>Sales up 14%</a:t>', xml)
        self.assertIn('<a:pPr algn="ctr"/>', xml)
        self.assertIn("<a:t>Q4 review</a:t>", xml)

    def test_text_keeps_its_lines(self) -> None:
        handle = self.keep(b"Notes\r\nfirst\r\n", "notes.txt")
        box = self.open(handle)["doc"]["body"][0]
        edit = as_edit(box) + [{"id": None, "like": "p2", "runs": [{"r": 0, "text": "second", "b": False, "i": False, "u": False}]}]
        saved = self.save(handle, handle, {"boxes": {"b1": edit}})
        self.assertEqual(self.download(saved["download_url"]), b"Notes\r\nfirst\r\nsecond\r\n")

    def test_markdown_opens_formatted_and_a_save_rewrites_only_the_block_changed(self) -> None:
        source = ("---\r\ntitle: Weekly sync\r\n---\r\n\r\n# Weekly  purchasing sync\r\n\r\n"
                  "* Glycerin price up **4%**\r\n* Chemcore late on 2 POs\r\n\r\n"
                  "See [the spec](specs/glycerin.md).\r\n\r\nNext meeting: Thursday\r\n")
        handle = self.keep(source.encode(), "notes.md")
        doc = self.open(handle)["doc"]
        blocks = doc["blocks"]
        self.assertEqual(doc["kind"], "markdown")
        # front matter and a relative link are kept as their own text; the rest formatted
        self.assertEqual([("raw" if "raw" in b else b["node"]["type"]) for b in blocks],
                         ["raw", "heading", "bulletList", "raw", "paragraph"])
        self.assertEqual(blocks[3]["raw"], "See [the spec](specs/glycerin.md).")
        bold = blocks[2]["node"]["content"][0]["content"][0]["content"][1]
        self.assertEqual((bold["text"], bold["marks"]), ("4%", [{"type": "bold"}]))
        as_is = [{"id": b["id"], **({"raw": b["raw"]} if "raw" in b else {"node": b["node"]})} for b in blocks]
        self.assertEqual(self.save(handle, handle, {"blocks": as_is}, status=422)["error"]["code"], "unchanged")
        # one word changed in the last paragraph, a new block after it: every other block's own
        # bytes stay (its odd spacing, its * marks, its CRLF)
        edit = [dict(b) for b in as_is]
        edit[4] = {"id": "m5", "node": {"type": "paragraph", "content": [{"type": "text", "text": "Next meeting: Friday"}]}}
        edit.append({"id": None, "node": {"type": "bulletList", "content": [{"type": "listItem", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "bring the "}, {"type": "text", "text": "PO list", "marks": [{"type": "italic"}]}]}]}]}})
        saved = self.save(handle, handle, {"blocks": edit})
        self.assertEqual(self.download(saved["download_url"]).decode(),
                         source.replace("Thursday\r\n", "Friday\r\n\r\n- bring the *PO list*\r\n"))
        # a raw block edited as text is written as typed; a block removed leaves no gap
        again = self.open(handle)["doc"]["blocks"]
        edit2 = [{"id": b["id"], **({"raw": b["raw"]} if "raw" in b else {"node": b["node"]})} for b in again if b["id"] != "m3"]
        edit2[0]["raw"] = edit2[0]["raw"].replace("Weekly sync", "Weekly purchasing sync")
        third = self.save(handle, saved["handle"], {"blocks": edit2})
        text = self.download(third["download_url"]).decode()
        self.assertTrue(text.startswith("---\r\ntitle: Weekly purchasing sync\r\n---\r\n\r\n# Weekly  purchasing sync\r\n\r\nSee"))
        for bad in ({"blocks": [{"id": "m1", "node": {"type": "script"}}]},
                    {"blocks": [{"id": "m1", "node": {"type": "paragraph"}, "raw": "x"}]},
                    {"blocks": [{"id": "m99", "raw": "x"}]},
                    {"blocks": [{"id": None, "node": {"type": "paragraph", "content": [{"type": "text", "text": "x", "marks": [{"type": "link", "attrs": {"href": "javascript:x"}}]}]}}]},
                    {"boxes": {}}):
            with self.subTest(edit=str(bad)[:60]):
                self.assertEqual(self.save(handle, third["handle"], bad, status=422)["error"]["code"], "bad_edit")

    def test_a_markdown_list_edit_keeps_every_other_items_own_lines(self) -> None:
        source = ("* Glycerin price up 4%,\n  confirmed by the supplier\n* Chemcore late on 2 POs\n\n"
                  "1) call them\n2) chase the date\n\nDone.\n")
        handle = self.keep(source.encode(), "list.md")
        blocks = self.open(handle)["doc"]["blocks"]
        # a soft line end inside an item reads as a space, as Markdown renders it
        first = blocks[0]["node"]["content"][0]["content"][0]["content"][0]["text"]
        self.assertEqual(first, "Glycerin price up 4%, confirmed by the supplier")
        edit = [{"id": b["id"], "node": b["node"]} for b in blocks]
        edit[0]["node"]["content"][1]["content"][0]["content"][0]["text"] = "Chemcore late on 3 POs"
        edit[1]["node"]["content"].append({"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "update the plan"}]}]})
        saved = self.save(handle, handle, {"blocks": edit})
        self.assertEqual(self.download(saved["download_url"]).decode(),
                         "* Glycerin price up 4%,\n  confirmed by the supplier\n* Chemcore late on 3 POs\n\n"
                         "1) call them\n2) chase the date\n3) update the plan\n\nDone.\n")

    def test_markdown_keeps_mixed_line_endings_and_escapes_literal_marks(self) -> None:
        source = b"# Notes\r\n\r\nfirst line\nstill first\r\n\r\nlast\r\n"
        handle = self.keep(source, "mixed.md")
        blocks = self.open(handle)["doc"]["blocks"]
        edit = [{"id": b["id"], "node": b["node"]} for b in blocks]
        edit[2]["node"] = {"type": "paragraph", "content": [{"type": "text", "text": "use ~~ and == as typed"}]}
        saved = self.save(handle, handle, {"blocks": edit})
        out = self.download(saved["download_url"])
        self.assertEqual(out, b"# Notes\r\n\r\nfirst line\nstill first\r\n\r\nuse \\~\\~ and \\=\\= as typed\r\n")
        reread = self.open(handle)["doc"]["blocks"][2]["node"]
        self.assertEqual(reread, {"type": "paragraph", "content": [{"type": "text", "text": "use ~~ and == as typed"}]})

    def test_a_pdf_takes_notes_and_its_fields(self) -> None:
        handle = self.keep(pdf_form(), "COA.pdf")
        doc = self.open(handle)["doc"]
        self.assertEqual((len(doc["pages"]), [f["name"] for f in doc["fields"]]), (1, ["lot"]))
        saved = self.save(handle, handle, {"notes": [{"page": 0, "x": 72, "y": 100, "w": 200, "h": 30, "text": "Checked by QA"}],
                                           "fields": {"lot": "L-4471"}})
        again = office_edit.editable(self.download(saved["download_url"]), "COA.pdf")
        self.assertEqual([n["text"] for n in again["notes"]], ["Checked by QA"])
        self.assertEqual(again["fields"][0]["value"], "L-4471")
        for bad in ({"notes": [{"page": 3, "x": 0, "y": 0, "w": 1, "h": 1, "text": "x"}]},
                    {"fields": {"nope": "1"}}, {"stamps": []}):
            with self.subTest(edit=str(bad)):
                self.assertEqual(self.save(handle, saved["handle"], bad, status=422)["error"]["code"], "bad_edit")

    def test_versions_follow_the_grid_rules(self) -> None:
        original = word()
        handle = self.keep(original, "Quote.docx")
        main = boxes_of(self.open(handle)["doc"]["body"])["b2"]
        same = {"boxes": {"b2": as_edit(main)}}
        self.assertEqual(self.save(handle, handle, same, status=422)["error"]["code"], "unchanged")
        self.assertEqual(len(self.open(handle)["versions"]), 1)
        edit = as_edit(main)
        edit[2]["runs"][0]["text"] = "Changed"
        first = self.save(handle, handle, {"boxes": {"b2": edit}})
        self.assertEqual(self.save(handle, handle, {"boxes": {"b2": edit}}, status=409)["error"]["code"], "changed")
        back = self.ana.post("/api/files/doc/restore", json={"handle": handle, "base": first["handle"], "version": handle})
        self.assertEqual(back.status_code, 200, back.text)
        self.assertEqual(self.download(back.json()["download_url"]), original)
        self.assertEqual(len(back.json()["versions"]), 3)
        # another reader opens nothing and saves nothing
        self.open(handle, client=self.ben, status=404)
        self.save(handle, handle, {"boxes": {"b2": edit}}, status=404, client=self.ben)

    def test_an_edit_this_does_not_save_is_refused_and_nothing_is_written(self) -> None:
        handle = self.keep(word(), "Quote.docx")
        boxes = boxes_of(self.open(handle)["doc"]["body"])
        main, cell = as_edit(boxes["b2"]), as_edit(next(b for k, b in boxes.items() if k != "b2"))
        bad = [
            {"boxes": {"b99": main}},                                            # no such part
            {"boxes": {"b2": main + cell}},                                      # a paragraph of another part
            {"boxes": {"b2": [{**main[0], "runs": [{"r": 9, "text": "x"}]}]}},   # a run its part does not have
            {"boxes": {"b2": [{**main[0], "runs": [{"r": True, "text": "x"}]}]}},  # a run named by a flag
            {"boxes": {"b2": [{**main[0], "style": "Title"}]}},                  # an unknown key
            {"boxes": {"b2": [{**main[0], "runs": [{"r": 0, "text": 3}]}]}},     # text that is not text
            {"boxes": {"b2": [{**main[0], "runs": [{"keep": "k1"}]}]}},          # a kept piece of another part
            {"boxes": {"b2": [{**main[0], "runs": [{"keep": "k99", "text": "x"}]}]}},  # a kept piece with text
            {"boxes": {"b2": []}},                                               # a part left with nothing
            {"boxes": {"b2": main}, "macros": 1},
        ]
        for edit in bad:
            with self.subTest(edit=str(edit)[:80]):
                self.assertEqual(self.save(handle, handle, edit, status=422)["error"]["code"], "bad_edit")
        self.assertEqual(len(self.open(handle)["versions"]), 1)
        sheet = self.keep(b"PK\x03\x04", "book.xlsx")
        self.assertEqual(self.open(sheet, status=422)["error"]["code"], "not_editable")
        broken = self.keep(b"not a zip", "broken.docx")
        self.assertEqual(self.open(broken, status=422)["error"]["code"], "unreadable")

    def test_fields_tracked_changes_and_links_stay_while_the_text_around_them_is_edited(self) -> None:
        body = ('<w:p><w:r><w:t xml:space="preserve">Page </w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> PAGE </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>3</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r>'
                '<w:r><w:t xml:space="preserve"> of the quote, </w:t></w:r>'
                '<w:ins w:id="1" w:author="Ana Ruiz" w:date="2026-12-01T00:00:00Z"><w:r><w:t>revised</w:t></w:r></w:ins>'
                '<w:del w:id="2" w:author="Ana Ruiz"><w:r><w:delText>draft</w:delText></w:r></w:del>'
                '<w:r><w:t xml:space="preserve"> see </w:t></w:r>'
                '<w:hyperlink r:id="rLink"><w:r><w:rPr><w:u w:val="single"/></w:rPr><w:t>petra.example</w:t></w:r></w:hyperlink></w:p>'
                '<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Second</w:t></w:r></w:p>'
                '<w:sectPr/>')
        data = word_with(body)
        handle = self.keep(data, "Tracked.docx")
        main = boxes_of(self.open(handle)["doc"]["body"])["b1"]
        runs = main["paras"][0]["runs"]
        kept = [r for r in runs if "keep" in r]
        self.assertEqual([(k["what"], "".join(x["text"] for x in k["runs"])) for k in kept],
                         [("field", "3"), ("inserted", "revised"), ("deleted", "draft")])
        self.assertEqual(kept[0]["label"], "A field Word fills in (PAGE); it is kept as it is.")
        self.assertEqual(kept[1]["label"], "Added by Ana Ruiz as a tracked change; accept or reject it in Word.")
        # change the text around them and the link's text; join the second paragraph into the first
        edit = as_edit(main)
        first = edit[0]["runs"]
        first[0]["text"] = "Sheet "
        link = next(r for r in first if r.get("text") == "petra.example")
        link["text"] = "petra.example/quotes"
        first += edit[1]["runs"]
        saved = self.save(handle, handle, {"boxes": {"b1": [edit[0]]}})
        xml = members(self.download(saved["download_url"]))["word/document.xml"].decode()
        for kept_xml in ('<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> PAGE </w:instrText></w:r>'
                         '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>3</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r>',
                         '<w:ins w:id="1" w:author="Ana Ruiz" w:date="2026-12-01T00:00:00Z"><w:r><w:t>revised</w:t></w:r></w:ins>',
                         '<w:del w:id="2" w:author="Ana Ruiz"><w:r><w:delText>draft</w:delText></w:r></w:del>'):
            self.assertIn(kept_xml, xml)
        self.assertIn('<w:hyperlink r:id="rLink"><w:r><w:rPr><w:u w:val="single"/></w:rPr><w:t xml:space="preserve">petra.example/quotes</w:t></w:r></w:hyperlink>', xml)
        # the joined run keeps its own bold (runs are the box's, not the paragraph's)
        self.assertIn('<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">Second</w:t></w:r></w:p>', xml)
        self.assertEqual(xml.count("<w:p>"), 1)
        # a save that leaves a kept piece out, or moves one, is refused and writes nothing
        main = boxes_of(self.open(handle)["doc"]["body"])["b1"]
        edit = as_edit(main)
        keeps = [r for r in edit[0]["runs"] if "keep" in r]
        dropped = [{**edit[0], "runs": [r for r in edit[0]["runs"] if r is not keeps[0]]}]
        moved = [{**edit[0], "runs": [keeps[1], *[r for r in edit[0]["runs"] if r is not keeps[1]]]}]
        doubled = [{**edit[0], "runs": edit[0]["runs"] + [keeps[0]]}]
        for bad in (dropped, moved, doubled):
            got = self.save(handle, saved["handle"], {"boxes": {"b1": bad}}, status=422)
            self.assertEqual(got["error"]["code"], "bad_edit")
        self.assertIn("removed or moved", got["error"]["message"])
        self.assertEqual(len(self.open(handle)["versions"]), 2)

    def test_bookmarks_stay_once_and_where_they_were(self) -> None:
        # the review's repro: a bookmark before a field, a bookmark end and start inside the
        # field's own bytes, only the trailing text edited
        field = ('<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> PAGE </w:instrText></w:r>'
                 '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:bookmarkEnd w:id="1"/>'
                 '<w:bookmarkStart w:id="2" w:name="Inner"/><w:r><w:t>3</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r>')
        body = ('<w:p><w:bookmarkStart w:id="0" w:name="Before"/>' + field
                + '<w:r><w:t xml:space="preserve"> of the quote</w:t></w:r><w:bookmarkEnd w:id="2"/><w:bookmarkEnd w:id="0"/></w:p>'
                # a heading a REF points at: its bookmark around its text, a proofing mark inside
                '<w:p><w:bookmarkStart w:id="5" w:name="_Ref1"/><w:r><w:t xml:space="preserve">Late </w:t></w:r>'
                '<w:proofErr w:type="spellStart"/><w:r><w:t>orders</w:t></w:r><w:proofErr w:type="spellEnd"/>'
                '<w:bookmarkEnd w:id="5"/></w:p><w:sectPr/>')
        handle = self.keep(word_with(body), "Marks.docx")
        main = boxes_of(self.open(handle)["doc"]["body"])["b1"]
        edit = as_edit(main)
        edit[0]["runs"][-1]["text"] = " of the revised quote"
        edit[1]["runs"][0]["text"] = "Late customer "
        saved = self.save(handle, handle, {"boxes": {"b1": edit}})
        xml = members(self.download(saved["download_url"]))["word/document.xml"].decode()
        for mark in ('<w:bookmarkStart w:id="0" w:name="Before"/>', '<w:bookmarkEnd w:id="1"/>',
                     '<w:bookmarkStart w:id="2" w:name="Inner"/>', '<w:bookmarkEnd w:id="2"/>',
                     '<w:bookmarkEnd w:id="0"/>', '<w:bookmarkStart w:id="5" w:name="_Ref1"/>',
                     '<w:bookmarkEnd w:id="5"/>', '<w:proofErr w:type="spellStart"/>'):
            self.assertEqual(xml.count(mark), 1, mark)
        # each in its place: before the field, inside the field's bytes, after the edited text
        self.assertIn('<w:p><w:bookmarkStart w:id="0" w:name="Before"/>' + field, xml)
        self.assertIn('of the revised quote</w:t></w:r><w:bookmarkEnd w:id="2"/><w:bookmarkEnd w:id="0"/></w:p>', xml)
        # the heading's bookmark still holds its (edited) text: a REF to it is not empty
        self.assertIn('<w:bookmarkStart w:id="5" w:name="_Ref1"/><w:r><w:t xml:space="preserve">Late customer </w:t></w:r>'
                      '<w:proofErr w:type="spellStart"/><w:r><w:t xml:space="preserve">orders</w:t></w:r><w:proofErr w:type="spellEnd"/>'
                      '<w:bookmarkEnd w:id="5"/></w:p>', xml)
        # two paragraphs joined: the second's marks come along, once each
        main = boxes_of(self.open(handle)["doc"]["body"])["b1"]
        edit = as_edit(main)
        joined = [{**edit[0], "runs": edit[0]["runs"] + edit[1]["runs"]}]
        again = self.save(handle, saved["handle"], {"boxes": {"b1": joined}})
        xml = members(self.download(again["download_url"]))["word/document.xml"].decode()
        self.assertEqual((xml.count("<w:p>"), xml.count('<w:bookmarkStart w:id="5"'), xml.count('<w:bookmarkEnd w:id="5"/>')), (1, 1, 1))
        self.assertIn('<w:bookmarkStart w:id="5" w:name="_Ref1"/><w:r><w:t xml:space="preserve">Late customer </w:t></w:r>', xml)

    def test_a_field_running_into_another_paragraph_is_read_only_and_says_why(self) -> None:
        body = ('<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>TOC \\o</w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>Contents</w:t></w:r></w:p>'
                '<w:p><w:r><w:t>Intro</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
                '<w:p><w:r><w:t>Body text</w:t></w:r></w:p><w:sectPr/>')
        doc = self.open(self.keep(word_with(body), "Toc.docx"))["doc"]
        kinds = [(it["t"], it.get("para", {}).get("why", "")[:30]) for it in doc["body"]]
        self.assertEqual(kinds, [("fixed", "A field here runs on into anot"), ("fixed", "A field here runs on into anot"), ("box", "")])

    def test_a_table_is_drawn_as_its_style_says(self) -> None:
        styles = ('<w:style w:type="table" w:styleId="GridAccent"><w:name w:val="Grid Accent"/>'
                  '<w:tblPr><w:tblBorders><w:top w:val="single" w:sz="6" w:color="CBD5E1"/>'
                  '<w:insideH w:val="single" w:sz="4" w:color="E2E8F0"/><w:left w:val="none"/></w:tblBorders>'
                  '<w:tblCellMar><w:left w:w="110" w:type="dxa"/></w:tblCellMar></w:tblPr>'
                  '<w:tblStylePr w:type="firstRow"><w:rPr><w:b/><w:color w:val="FFFFFF"/></w:rPr>'
                  '<w:tcPr><w:shd w:val="clear" w:fill="1F6F78"/></w:tcPr></w:tblStylePr>'
                  '<w:tblStylePr w:type="band1Horz"><w:tcPr><w:shd w:val="clear" w:fill="F1F5F9"/></w:tcPr></w:tblStylePr>'
                  '</w:style>')
        rows = "".join(f'<w:tr><w:tc><w:tcPr><w:tcW w:w="2000" w:type="dxa"/></w:tcPr><w:p><w:r><w:t>r{i}</w:t></w:r></w:p></w:tc>'
                       f'<w:tc><w:tcPr><w:tcW w:w="3000" w:type="dxa"/><w:vAlign w:val="center"/></w:tcPr><w:p><w:r><w:t>v{i}</w:t></w:r></w:p></w:tc></w:tr>'
                       for i in range(4))
        body = ('<w:tbl><w:tblPr><w:tblStyle w:val="GridAccent"/><w:tblLook w:val="04A0"/></w:tblPr>'
                '<w:tblGrid><w:gridCol w:w="2000"/><w:gridCol w:w="3000"/></w:tblGrid>' + rows + '</w:tbl><w:sectPr/>')
        table = self.open(self.keep(word_with(body, styles), "Styled.docx"))["doc"]["body"][0]
        self.assertEqual(table["widths"], [100.0, 150.0])
        css = [[c["css"] for c in r["cells"]] for r in table["rows"]]
        self.assertIn("background-color:#1F6F78", css[0][0])                    # the header row's fill
        self.assertIn("border-top:0.75pt solid #CBD5E1", css[0][0])
        self.assertIn("border-left:none", css[0][0])
        self.assertIn("padding:0pt 5.4pt 0pt 5.5pt", css[0][0])
        self.assertIn("background-color:#F1F5F9", css[1][0])                    # the first band
        self.assertNotIn("background-color", css[2][0])                          # the second band
        self.assertIn("background-color:#F1F5F9", css[3][0])
        self.assertIn("border-top:0.5pt solid #E2E8F0", css[2][1])
        self.assertIn("vertical-align:middle", css[1][1])
        rule = word_with('<w:p><w:pPr><w:pBdr><w:bottom w:val="single" w:sz="6" w:space="4" w:color="CFD5DB"/></w:pBdr>'
                         '<w:shd w:val="clear" w:fill="F8FAFC"/></w:pPr><w:r><w:t>Actions</w:t></w:r></w:p><w:sectPr/>')
        heading = boxes_of(self.open(self.keep(rule, "Rule.docx"))["doc"]["body"])["b1"]["paras"][0]
        self.assertIn("border-bottom:0.75pt solid #CFD5DB;padding-bottom:4pt", heading["css"])
        self.assertIn("background-color:#F8FAFC", heading["css"])
        head = table["rows"][0]["cells"][0]["flow"][0]["paras"][0]["runs"][0]
        self.assertEqual((head["b"], "color:#FFFFFF" in head["css"]), (True, True))
        body_run = table["rows"][1]["cells"][0]["flow"][0]["paras"][0]["runs"][0]
        self.assertFalse(body_run["b"])

    def test_a_deck_draws_its_tables_charts_groups_and_fills_and_saves_a_cell(self) -> None:
        original = deck_with_objects()
        handle = self.keep(original, "Review.pptx")
        slide = self.open(handle)["doc"]["slides"][0]
        kinds = [it["kind"] for it in slide["items"]]
        self.assertEqual(kinds, ["text", "text", "table", "chart"])
        self.assertEqual(slide["bg"], "background-color:#F8FAFC")
        card, grouped, table, chart = slide["items"]
        self.assertIn("background-color:#1F6F78", card["css"])
        self.assertIn("border-radius", card["css"])
        self.assertIn("color:#FFFFFF", card["flow"][0]["paras"][0]["runs"][0]["css"])
        # a shape in a group, placed through the group's transform (child space twice the group's)
        self.assertAlmostEqual(grouped["x"], (1000000 + (2000000 - 0) * 0.5) / 9144000)
        self.assertAlmostEqual(grouped["w"], 1000000 / 9144000)
        self.assertEqual(slide["kept"], ["a SmartArt diagram"])
        self.assertEqual((chart["chart"]["kind"], chart["chart"]["drawn"], chart["chart"]["categories"]), ("bar", True, ["North", "South"]))
        self.assertEqual(chart["chart"]["series"][0]["values"], [120.0, 80.0])
        cell = table["table"]["rows"][1]["cells"][1]
        self.assertIn("background-color:#F1F5F9", cell["css"])
        box = cell["flow"][0]
        edit = as_edit(box)
        edit[0]["runs"][0]["text"] = "1,350"
        saved = self.save(handle, handle, {"boxes": {box["id"]: edit}})
        after = members(self.download(saved["download_url"]))
        self.assertIn("<a:t>1,350</a:t>", after["ppt/slides/slide1.xml"].decode())
        self.assertNotIn("<a:t>1,200</a:t>", after["ppt/slides/slide1.xml"].decode())
        for name, data in members(original).items():
            if name != "ppt/slides/slide1.xml":
                self.assertEqual(data, after[name], name)

    def test_a_header_is_edited_in_its_own_part(self) -> None:
        handle = self.keep(word(), "Quote.docx")
        doc = self.open(handle)["doc"]
        self.assertEqual(doc["header"][0]["t"], "box")
        edit = as_edit(doc["header"][0])
        edit[0]["runs"].append({"r": None, "text": " Petra Hygienic Systems", "b": False, "i": False, "u": False})
        saved = self.save(handle, handle, {"boxes": {doc["header"][0]["id"]: edit}})
        before, after = members(word()), members(self.download(saved["download_url"]))
        self.assertIn("Petra Hygienic Systems", after["word/header1.xml"].decode())
        self.assertIn('<a:blip r:embed="rLogo"/>', after["word/header1.xml"].decode())
        self.assertEqual(before["word/document.xml"], after["word/document.xml"])



if __name__ == "__main__":
    unittest.main()
