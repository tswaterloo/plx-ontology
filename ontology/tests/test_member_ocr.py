"""Offline member OCR, with synthetic archives and stubbed local engines."""
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock
from zipfile import ZipFile

from integrations import captured_text as ct
from integrations import document_understanding as du
from operating import member_ocr as ocr
from ontology import project_graph as graph
from ontology.project import CapturedRecord


def archive(parts):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as z:
        for name, data in parts:
            z.writestr(name, data)
    return buffer.getvalue()


class OfflineMemberOCR(TestCase):
    engine = "fixture/1"
    keys = {"attachment_id": "attachment_id"}

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.blobs = Path(tmp.name)
        self.image = b"\x89PNG\r\n\x1a\nfixture"
        self.pdf = b"%PDF-1.4 synthetic"
        inner = archive([("scan.png", self.image), ("._scan.png", b"sidecar")])
        self.data = archive([("inner.zip", inner), ("pages.pdf", self.pdf),
                             ("note.txt", b"existing text")])
        digest = sha256(self.data).hexdigest()
        self.path = ct.blob_path(self.blobs, digest)
        self.path.parent.mkdir()
        self.path.write_bytes(self.data)
        self.rec = CapturedRecord(
            "graph_mail", "attachments", "record", {"name": "archive.zip",
            "content_sha256": digest, "attachment_id": "a"},
            "graph-mail://fixture/m#attachment=a", "row", digest, "2020-01-01",
            None, "2020-01-02", "mail:fixture")
        self.patch(du, "local_image_ocr_available", return_value=True)
        self.image_ocr = self.patch(du, "local_image_text", return_value="label")
        self.pdf_ocr = ct.CapturedText(
            sha256(self.pdf).hexdigest(), "application/pdf", "extracted", "ocr",
            ((1, ""), (2, "page two")), frozenset({2}), True)
        real = ct.read_text

        def read(data, mime, **kwargs):
            if data != self.pdf:
                return real(data, mime, **kwargs)
            if kwargs.get("local_pdf_ocr"):
                return self.pdf_ocr
            return replace(self.pdf_ocr, status="no_text", pages=(), ocr_pages=frozenset())

        self.patch(ct, "read_text", side_effect=read)

    def patch(self, module, name, **kwargs):
        patcher = mock.patch.object(module, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def produce(self):
        return ocr.produce(self.rec, self.blobs, engine=self.engine)

    def project(self, batch, record=None, engine=None):
        return list(ocr.project(record or self.rec, self.blobs, self.keys, batch,
                                engine=engine or self.engine))

    def test_ocr_is_opt_in_and_keeps_audience_and_pinned_page_citations(self):
        def normal():
            return list(graph.member_records([self.rec], self.blobs, self.keys))
        before = normal()
        self.image_ocr.assert_not_called()
        batch = self.produce()
        self.image_ocr.assert_called_once()
        results = self.project(batch)
        self.assertEqual(len(results), 2)
        originals = {r.l1_handle: r for r in before}
        for item in results:
            record, doc = item.record, item.document
            self.assertEqual(doc.citation, record.l1_handle)
            self.assertEqual(record.record_key, originals[doc.citation].record_key)
            self.assertEqual(record.audience_key, self.rec.audience_key)
            self.assertEqual(doc.recorded_at, self.rec.recorded_at)
            self.assertEqual(record.row["text_status"], ct.TEXT_OCR)
            self.assertIn(self.rec.digest, doc.citation)
            self.assertIn(item.reading.source_sha256, doc.citation)
            field = doc.fields[-1]
            if item.reading.paged:
                self.assertEqual(field.citation, doc.citation + "&page=2")
                self.assertEqual(field.text, item.reading.page(2))
            else:
                self.assertEqual(field.text, "label")
                self.assertEqual(field.citation, doc.citation)
        self.assertEqual(normal(), before)
        self.assertNotIn("page two", repr(batch))

    def test_no_reuse_across_people_versions_paths_or_engine_changes(self):
        batch = self.produce()
        self.assertTrue(batch.readings)
        for change in (dict(audience_key="mail:other"), dict(source="other"),
                       dict(l1_handle="graph-mail://other/m#attachment=a"),
                       dict(row=dict(self.rec.row, name="different.zip")),
                       dict(superseded_at="2020-01-03"), dict(digest="0" * 64)):
            self.assertEqual(self.project(batch, replace(self.rec, **change)), [])
        self.assertEqual(self.project(batch, engine="fixture/2"), [])
        with mock.patch.object(ct, "readings_code", return_value="changed"):
            self.assertEqual(self.project(batch), [])
        for path, reading in batch.readings:
            wrong = replace(reading, source_sha256="0" * 64)
            for pair in ((path, wrong), ("other", reading)):
                self.assertEqual(self.project(replace(batch, readings=(pair,))), [])

    def test_dropped_or_altered_original_invalidates_even_a_warm_reading(self):
        batch = self.produce()
        self.assertTrue(self.project(batch))
        self.path.write_bytes(b"changed")
        self.assertEqual(self.project(batch), [])
        self.path.unlink()
        self.assertEqual(self.project(batch), [])
        self.assertFalse(self.produce().readings)

    def test_failed_and_incomplete_scans_remain_gaps(self):
        self.image_ocr.side_effect = OSError("unavailable")
        self.pdf_ocr = replace(self.pdf_ocr, skipped_pages=(3, 4))
        self.assertFalse(self.produce().readings)

    def test_deferred_and_withheld_results_cannot_replace_gaps(self):
        complete = self.produce()
        self.assertEqual(len(complete.readings), 2)
        for flags in (dict(ocr_deferred=True), dict(skipped_pages=(3, 4))):
            incomplete = tuple((path, replace(r, **flags)) for path, r in complete.readings)
            self.assertEqual(self.project(replace(complete, readings=incomplete)), [])
        self.pdf_ocr = replace(self.pdf_ocr, ocr_deferred=True)
        self.assertEqual(len(self.produce().readings), 1)

    def test_origin_must_still_be_unread_and_never_withheld(self):
        batch = self.produce()
        self.assertEqual(len(batch.readings), 2)
        base = ct.container_members(self.blobs, self.rec.row)
        for flags in (dict(ocr_deferred=True), dict(skipped_pages=(3, 4)),
                      dict(status="extracted", pages=((1, "already readable"),))):
            changed = replace(base, members=tuple(
                replace(m, reading=replace(m.reading, **flags)) if m.reading else m
                for m in base.members))
            with mock.patch.object(ct, "read_container", return_value=changed), \
                    mock.patch.object(ct, "container_members", return_value=changed):
                self.assertFalse(self.produce().readings)
                self.assertEqual(self.project(batch), [])


class LocalEngine(TestCase):
    def test_rendered_scan_and_image_in_one_archive(self):
        if not du.local_ocr_available() or not du.local_image_ocr_available():
            self.skipTest("local OCR tools unavailable")
        from PIL import Image, ImageDraw, ImageFont
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", 58)
        except OSError:
            self.skipTest("fixture font unavailable")

        def rendered(kind, word):
            image = Image.new("RGB", (1450, 500), "white")
            draw = ImageDraw.Draw(image)
            for index, line in enumerate(("Warehouse shipping sample", word,
                                           "Printed label for local testing")):
                draw.text((65, 70 + index * 105), line, font=font, fill="black")
            data = BytesIO()
            image.save(data, kind, resolution=180, quality=97)
            return data.getvalue()

        scan = rendered("PDF", "Violet Mountain")
        label = rendered("PNG", "Silver River")
        data = archive([("sheet.pdf", scan), ("label.png", label)])
        digest = sha256(data).hexdigest()
        rec = CapturedRecord(
            "graph_mail", "attachments", "demo", {"name": "sample.zip",
            "content_sha256": digest, "attachment_id": "sample"},
            "graph-mail://demo/mail#attachment=sample", "row", digest, "2020-01-01",
            None, "2020-01-02", "mail:demo")
        with TemporaryDirectory() as tmp:
            blobs = Path(tmp)
            path = ct.blob_path(blobs, digest)
            path.parent.mkdir()
            path.write_bytes(data)
            batch = ocr.produce(rec, blobs, engine="fixture-local")
            keys = {"attachment_id": "attachment_id"}
            result = list(ocr.project(rec, blobs, keys, batch, engine="fixture-local"))
            other = replace(rec, audience_key="mail:other")
            self.assertEqual(list(ocr.project(other, blobs, keys, batch,
                                              engine="fixture-local")), [])
        self.assertEqual(len(result), 2)
        by_name = {item.record.row["name"]: item for item in result}
        for name, payload, words in (("sheet.pdf", scan, "Violet Mountain"),
                                      ("label.png", label, "Silver River")):
            item = by_name[name]
            field = item.document.fields[-1]
            citation = ct.member_handle(ct.byte_pinned(rec.l1_handle, digest),
                                        name, sha256(payload).hexdigest())
            self.assertEqual(item.record.l1_handle, citation)
            self.assertEqual(item.record.audience_key, rec.audience_key)
            self.assertIn(words, field.text)
            if name == "sheet.pdf":
                self.assertEqual(field.citation, citation + "&page=1")
                self.assertEqual(field.text, item.reading.page(1))
            else:
                self.assertEqual(field.citation, citation)
