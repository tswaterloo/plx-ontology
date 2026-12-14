"""The Ask's whole-document read (``plx.read_document``) and the tables a made file holds
(``plx.make_document`` ``tables``), through the real backend mixins on the mock backend.

Read: the person's own file and a SharePoint file their host opens are read to the end
(pages, find, a sheet's rows counted and totalled); another reader's file, a SharePoint
file the host does not open for them, an unknown argument and no exclusion list answer
nothing of the text; Freightcom or an excluded person named far past the first page
withholds every kind of read, and so does a person excluded after the reading was kept.

Tables: every row of the statement as the person reads it, past plx.sql's page (N=1/10/60
and 450 rows, pages of 37: none lost or doubled, the statement's own order kept), another
reader's rows never; a count that moves while read, a table past a kind's bound and a
deck's long table are refused, never a short file. SYNTHETIC people and rows; no network.
Evidence label: isolated-fixture."""
from __future__ import annotations

import io
from pathlib import Path
import re
import shutil
import tempfile
import time
import unittest
from unittest import mock
import zipfile

from integrations.people_exclusion import PeopleExclusion
from operating import doc_read
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api.auth import Reader
from operator_api.mock import MockBackend

OWNER = ("ana@plx.example", "33333333-3333-4333-8333-333333333333")
STAFF = ("sam@plx.example", "55555555-5555-4555-8555-555555555555")
HIDDEN = ("hidden@plx.example", "99999999-9999-4999-8999-999999999999")
SP = "sharepoint://b%21drive/01ITEM@%22%7BE1%7D%2C1%22"


def reader_of(who) -> Reader:
    return Reader(session=fixture_session("plx", [f"staff:{who[0].split('@')[0]}"],
                                          channel=CHANNEL_CONSOLE, subject_email=who[0],
                                          subject_oid=who[1]),
                  mode="mock", display_name=who[0], email=who[0])


def csv_bytes(n: int, tail: str = "") -> bytes:
    lines = ["Item,Price,Note"] + [f"IT-{i:05d},{i}.25,ok" for i in range(n)]
    return ("\n".join(lines) + ("\n" + tail if tail else "") + "\n").encode()


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b = self.b = MockBackend()
        self.guard = PeopleExclusion([HIDDEN[1]])
        self.guard.attach_directory([(OWNER[1], OWNER[0], []), (STAFF[1], STAFF[0], []),
                                     (HIDDEN[1], HIDDEN[0], [])])
        b.people_guard = lambda: self.guard
        b.instruct_uploads = None
        b.state_dir = Path(tmp.name)
        self.ana, self.sam = reader_of(OWNER), reader_of(STAFF)

    def tools(self, reader):
        return {t.spec["name"]: t for t in self.b.assistant_tools(reader)}

    def own_file(self, reader, data: bytes, name="list.csv") -> str:
        row = self.b._uploads().prepare(reader.key, name=name, kind="csv", data=data,
                                        target=None, people=[])
        return f"file:{row['file_id']}"


class ReadDocument(Base):
    def test_exact_offsets_belong_only_to_ask_document_reads(self):
        from operator_api import autopilot_context, simple_ask

        att = "graph-mail://mbx/msg@ck#attachment=A&sha256=" + "a" * 64
        text = "[page 1]\n" + "αβγ" * 1100 + "\n[page 2]\nfinal line"
        self.b.prepared_mail_attachment = lambda r, c: (
            "Example.pdf", None, text) if r.key == self.ana.key and c == att else None
        ask = next(t for t in simple_ask.ask_tools(self.b, self.ana)
                   if t.spec["name"] == "plx.read_document")
        standard = self.tools(self.ana)["plx.read_document"]
        assist = autopilot_context._session_read_document_tool(self.b.state_dir, None, OWNER[0])
        args = {"citation": att, "offset": 1000, "chars": 1000}
        full = ask.call({"citation": att})["content"]["untrusted_text"]
        self.assertIn("final line", full)
        self.assertEqual(ask.call(args)["content"]["untrusted_text"], full[1000:2000])
        expected = full.index("\n") + 1
        self.assertEqual(standard.call(args)["offset"], expected)
        with mock.patch.object(autopilot_context._SessionDocBackend, "_pw_mail_attachment",
                               return_value=("Example.pdf", None, text)):
            self.assertEqual(assist.call(args)["offset"], expected)
        for tool in (ask, standard, assist):
            self.assertNotIn("exact_offset", tool.spec["inputSchema"]["properties"])
            denied = tool.call({**args, "exact_offset": True})
            self.assertEqual(denied["error"]["code"], "invalid_input")
        first = ask.call({"citations": [att], "chars": 1000})["documents"][0]
        parts = [first["content"]["untrusted_text"]]
        offset = first["next_offset"]
        while offset is not None:
            page = ask.call({**args, "offset": offset})
            self.assertEqual(page["offset"], offset)
            parts.append(page["content"]["untrusted_text"])
            following = page["next_offset"]
            if following is not None:
                self.assertGreater(following, offset)
            offset = following
        self.assertEqual("".join(parts), full)
        match = ask.call({"citation": att, "find": "final"})["matches"][0]
        self.assertEqual(match["offset"], full.index("final"))
        self.assertEqual(ask.call({**args, "offset": match["offset"]})["content"]
                         ["untrusted_text"], full[match["offset"]:])
        self.assertEqual(ask.call({**args, "offset": len(full)})["returned"], 0)

    def test_ask_find_shows_late_matches_in_single_and_batch_reads(self):
        from operator_api import simple_ask

        att = "graph-mail://mbx/msg@ck#attachment=X&sha256=" + "c" * 64
        tail = "Orchid 2031-05-27"
        text = "[page 3]\n" + "x" * 3000 + tail
        self.b.prepared_mail_attachment = lambda r, c: (
            "Example.pdf", None, text) if r.key == self.ana.key and c == att else None
        ask = next(t for t in simple_ask.ask_tools(self.b, self.ana)
                   if t.spec["name"] == "plx.read_document")
        with mock.patch.object(doc_read, "FIND_LINE_CHARS", 600):
            args = {"citation": att, "find": "orchid"}
            one = ask.call(args)
            batch = ask.call({"citations": [att], "find": "orchid"})["documents"][0]
            default = self.tools(self.ana)["plx.read_document"].call(args)
        self.assertEqual(default["matches"][0]["line"], "x" * 600)
        self.assertEqual(one["matches"], batch["matches"])
        hit, = one["matches"]
        self.assertEqual(hit["in"], "page 3")
        self.assertEqual(len(hit["line"]), 600)
        self.assertIn(tail, hit["line"])
        self.assertIn(tail, batch["content"]["untrusted_text"])
        more = ask.call({"citation": att, "offset": hit["offset"]})
        self.assertEqual(more["content"]["untrusted_text"], hit["line"])
        other = next(t for t in simple_ask.ask_tools(self.b, self.sam)
                     if t.spec["name"] == "plx.read_document")
        self.assertEqual(other.call(args)["error"]["code"], "not_readable")

    def test_ask_find_repeated_single_byte_cuts_preserve_match_and_offsets(self):
        from operator_api import doc_read_tool as drt, simple_ask

        att = "graph-mail://mbx/msg@ck#attachment=X&sha256=" + "d" * 64
        line = "😀" * 3000 + "Orchid 2031"
        text = "[page 2]\n" + line
        self.b.prepared_mail_attachment = lambda r, c: (
            "Example.pdf", None, text) if r.key == self.ana.key and c == att else None
        ask = next(t for t in simple_ask.ask_tools(self.b, self.ana)
                   if t.spec["name"] == "plx.read_document")
        args = {"citation": att, "find": "orchid 2031"}
        for width in (2400, len(line)):
            with self.subTest(width=width), mock.patch.object(doc_read, "FIND_LINE_CHARS", width), \
                    mock.patch.object(drt, "SINGLE_MAX_BYTES", 4096):
                got = ask.call(args)
                self.assertLessEqual(drt._json_bytes(got), 4096)
                hit, = got["matches"]
                self.assertLess(len(hit["line"]), width // 2)
                self.assertEqual(hit["line_offset"], text.index(line))
                self.assertEqual(hit["line_chars"], len(line))
                self.assertEqual(hit["in"], "page 2")
                self.assertTrue(hit["truncated"])
                self.assertIn("Orchid 2031", hit["line"])
                self.assertEqual(text[hit["offset"]:], hit["line"])
                self.assertEqual(text[hit["match_start"]:hit["match_end"]], "Orchid 2031")
                self.assertEqual(got["content"]["untrusted_text"],
                                 drt._format_find_matches(got["matches"]))
                legacy = self.tools(self.ana)["plx.read_document"].call(args)["matches"][0]
                self.assertEqual(legacy["offset"], text.index(line))
                self.assertNotIn("match_start", legacy)
                self.assertNotIn("Orchid", legacy["line"])

    def test_ask_find_batch_byte_cuts_keep_late_matches_in_every_document(self):
        from operator_api import doc_read_tool as drt, simple_ask

        refs = [f"graph-mail://mbx/msg@ck#attachment={i}&sha256={i:064x}"
                for i in range(drt.BATCH_MAX)]
        line = "😀" * 3000 + "Orchid"
        text = "[page 4]\n" + line
        self.b.prepared_mail_attachment = lambda r, c: (
            "Example.pdf", None, text) if r.key == self.ana.key and c in refs else None
        ask = next(t for t in simple_ask.ask_tools(self.b, self.ana)
                   if t.spec["name"] == "plx.read_document")
        for width in (2400, len(text)):
            with self.subTest(width=width), mock.patch.object(doc_read, "FIND_LINE_CHARS", width):
                batch = ask.call({"citations": refs, "find": "orchid"})
                self.assertEqual(batch["succeeded"], len(refs))
                self.assertLessEqual(drt._json_bytes(batch), drt.BATCH_MAX_BYTES)
                self.assertEqual([d["citation"] for d in batch["documents"]], refs)
                self.assertTrue(any(d["matches"][0]["offset"] > len(text) - min(width, len(line))
                                    for d in batch["documents"]))
                for doc in batch["documents"]:
                    hit, = doc["matches"]
                    self.assertIn("Orchid", hit["line"])
                    self.assertEqual(text[hit["offset"]:], hit["line"])
                    self.assertEqual(hit["match_start"], text.index("Orchid"))
                    self.assertEqual(hit["match_end"], len(text))
                    self.assertEqual(doc["content"]["untrusted_text"],
                                     drt._format_find_matches(doc["matches"]))

    def test_ask_unpaged_pdf_preserves_offsets_without_guessing_pages(self):
        from integrations import document_understanding as du
        from operator_api import doc_read_tool as drt, simple_ask

        att = "graph-mail://mbx/msg@ck#attachment=U&sha256=" + "e" * 64
        self.b.prepared_mail_attachment = lambda r, c: (
            "Example.pdf", b"%PDF-1.7 synthetic", None) if c == att else None
        ask = next(t for t in simple_ask.ask_tools(self.b, self.ana)
                   if t.spec["name"] == "plx.read_document")
        legacy = self.tools(self.ana)["plx.read_document"]
        args = {"citation": att}
        body = "Cover\n[page 9]\nOrchid"
        reading = du.Reading("fixture", "extracted", "markitdown", body)
        for first in (legacy, ask):
            with self.subTest(first=first is ask), mock.patch.object(drt, "KEPT", drt._Kept()), \
                    mock.patch.object(du, "read_pages", return_value=reading) as pages:
                first.call(args)
                old = legacy.call(args)["content"]["untrusted_text"]
                self.assertEqual(old, "[page 1]\n" + body)
                new = ask.call(args)
                self.assertFalse(new["page_numbers_available"])
                self.assertEqual(new["outline"], [])
                self.assertEqual(new["total_chars"], len(old))
                self.assertEqual(new["content"]["untrusted_text"].strip(), body)
                hit, = ask.call({"citations": [att], "find": "Orchid"})["documents"][0]["matches"]
                self.assertIsNone(hit["in"])
                self.assertEqual(hit["offset"], old.index("Orchid"))
                self.assertEqual(ask.call(dict(args, offset=hit["offset"]))["content"]
                                 ["untrusted_text"], "Orchid")
                table = ask.call(dict(args, table=True))
                self.assertNotEqual(table["result"], legacy.call(dict(args, table=True))["result"])
                cells = [row["cells"] for row in table["rows"]]
                self.assertEqual([row[1] for row in cells], body.splitlines())
                self.assertTrue(all(not row[0] and row[2] == "document text" for row in cells))
                pages.assert_called_once()

    def test_ask_image_ocr_keeps_its_provenance(self):
        from operator_api import doc_read_tool as drt, simple_ask

        att = "graph-mail://mbx/msg@ck#attachment=I&sha256=" + "b" * 64
        self.b.prepared_mail_attachment = lambda r, c: (
            "Example.png", b"\x89PNG\r\n\x1a\nfixture", None) if c == att else None
        ask = next(t for t in simple_ask.ask_tools(self.b, self.ana)
                   if t.spec["name"] == "plx.read_document")
        reading = doc_read.Reading("image", "Orchid", parts=1, ocr_pages=1)
        with mock.patch.object(drt, "KEPT", drt._Kept()), \
                mock.patch.object(doc_read, "_image", return_value=reading):
            table = ask.call({"citation": att, "table": True})
            self.assertNotIn("page_numbers_available", table)
            self.assertEqual(table["rows"][0]["cells"][1:], ["Orchid", "ocr"])

    def test_ask_paged_pdf_keeps_real_page_numbers_after_blank_cover(self):
        from integrations import document_understanding as du
        from operator_api import doc_read_tool as drt, simple_ask

        att = "graph-mail://mbx/msg@ck#attachment=P&sha256=" + "f" * 64
        self.b.prepared_mail_attachment = lambda r, c: (
            "Example.pdf", b"%PDF-1.7 paged", None) if c == att else None
        ask = next(t for t in simple_ask.ask_tools(self.b, self.ana)
                   if t.spec["name"] == "plx.read_document")
        reading = du.Reading("fixture", "extracted", "markitdown", "Orchid",
                             (du.Page(1, "", "markitdown"), du.Page(2, "Orchid", "markitdown")))
        with mock.patch.object(drt, "KEPT", drt._Kept()), \
                mock.patch.object(du, "read_pages", return_value=reading), \
                mock.patch.object(doc_read, "_ocr_pdf", return_value=({1: "Cover"}, 1, [], [])):
            got = ask.call({"citation": att})
            self.assertEqual(got["outline"], ["page 1", "page 2"])
            self.assertEqual(got["ocr_pages"], 1)
            self.assertNotIn("page_numbers_available", got)
            hit, = ask.call({"citation": att, "find": "Orchid"})["matches"]
            self.assertEqual(hit["in"], "page 2")

    def test_own_and_opened_files_are_read_to_the_end(self):
        read = self.tools(self.ana)["plx.read_document"]
        cite = self.own_file(self.ana, csv_bytes(4000))
        first = read.call({"citation": cite})
        self.assertNotIn("error", first)
        text, offset = first["content"]["untrusted_text"], first["next_offset"]
        while offset is not None:
            page = read.call({"citation": cite, "offset": offset})
            text += page["content"]["untrusted_text"]
            offset = page["next_offset"]
        rows = re.findall(r"^r\d+ \| (IT-\d{5})", text, re.M)
        self.assertEqual(rows, [f"IT-{i:05d}" for i in range(4000)])
        found = read.call({"citation": cite, "find": "IT-03999"})
        self.assertEqual(len(found["matches"]), 1)
        counted = read.call({"citation": cite, "where": [{"column": "Price", "op": ">=",
                                                          "value": 3000}], "sum": ["Price"]})
        self.assertEqual(counted["matched"], 1000)
        self.assertEqual(counted["sums"]["Price"], sum(i + 0.25 for i in range(3000, 4000)))
        # a SharePoint file: only as the reader's host opens it
        opened = {self.ana.key}
        self.b.prepared_doc_read = lambda r, c: ("Plan.csv", csv_bytes(30), '"e,1"') \
            if r.key in opened and c == SP else None
        self.assertEqual(read.call({"citation": SP, "find": "IT-00029"})["matches"][0]["in"],
                         "rows")
        theirs = self.tools(self.sam)["plx.read_document"].call({"citation": SP})
        self.assertEqual(theirs["error"]["code"], "not_readable")
        self.assertNotIn("content", theirs)

    def test_a_dropped_original_is_read_from_its_captured_text_for_those_the_host_opens(self):
        """11-22 (HARD20 h07): 29,473 of 70,954 SharePoint PDFs have no original any more but
        the text the capture extracted; plx.read_document answered not_readable for all of
        them. It now reads that text through the same host gate and says so; a reader the
        host does not open it for still gets nothing; text withheld by the egress check
        is still withheld."""
        read = self.tools(self.ana)["plx.read_document"]
        coa = "Certificate of Analysis\nLot Number:\n26233A\nBulk Lot Number: BC-26181D\n"
        opened = {self.ana.key}
        self.b.prepared_doc_read = lambda r, c: None               # the original is gone
        self.b.prepared_doc_text = lambda r, c: ("COA K18.pdf", coa, "v1") \
            if r.key in opened and c == SP else None
        got = read.call({"citation": SP})
        self.assertNotIn("error", got, got)
        self.assertEqual(got["kind"], "captured_text")
        self.assertEqual(got["name"], "COA K18.pdf")
        self.assertIn("26233A", got["content"]["untrusted_text"])
        self.assertIn("not held here", got["captured_text_note"])
        found = read.call({"citation": SP, "find": "BC-26181D"})
        self.assertEqual(len(found["matches"]), 1)
        theirs = self.tools(self.sam)["plx.read_document"].call({"citation": SP})
        self.assertEqual(theirs["error"]["code"], "not_readable")
        self.assertNotIn("content", theirs)
        # no text kept either: the plain refusal, never an empty read
        self.b.prepared_doc_text = lambda r, c: None
        self.assertEqual(read.call({"citation": SP})["error"]["code"], "not_readable")

    def test_a_mail_attachment_is_read_whole_or_from_its_captured_text(self):
        """A byte-pinned mail-attachment citation reads like a file the host opens: its
        original when held, else the text extracted from it; nothing for a reader the host
        does not open it for, nor for a citation without its pin."""
        read = self.tools(self.ana)["plx.read_document"]
        att = "graph-mail://mbx/msg@ck#attachment=AAA&sha256=" + "a" * 64
        opened = {self.ana.key}
        self.b.prepared_mail_attachment = lambda r, c: ("Plan.csv", csv_bytes(30), None) \
            if r.key in opened and c == att else None
        got = read.call({"citation": att, "find": "IT-00029"})
        self.assertEqual(got["matches"][0]["in"], "rows")
        self.b.prepared_mail_attachment = lambda r, c: ("Spec.pdf", None, "Lot 26233A passes") \
            if r.key in opened and c == att else None
        got = read.call({"citation": att})
        self.assertEqual(got["kind"], "captured_text")
        self.assertEqual(got["name"], "Spec.pdf")
        self.assertIn("26233A", got["content"]["untrusted_text"])
        theirs = self.tools(self.sam)["plx.read_document"].call({"citation": att})
        self.assertEqual(theirs["error"]["code"], "not_readable")
        self.assertEqual(read.call({"citation": "graph-mail://mbx/msg@ck"})["error"]["code"],
                         "unsupported")

    def test_nobody_reads_what_they_may_not(self):
        read = self.tools(self.ana)["plx.read_document"]
        mine = self.own_file(self.ana, csv_bytes(50))
        for who, citation, code in ((self.sam, mine, "not_found"),
                                    (self.ana, "file:f_" + "0" * 24, "not_found"),
                                    (self.ana, "original://x/1", "unsupported")):
            with self.subTest(citation=citation):
                got = self.tools(who)["plx.read_document"].call({"citation": citation})
                self.assertEqual(got["error"]["code"], code)
                self.assertNotIn("content", got)
        for bad in ({"citation": mine, "max_chars": 5}, {"citation": mine, "offset": 0,
                                                         "find": "x"},
                    {"citation": mine, "offset": -1}, {"citation": mine, "sum": "Price"}):
            with self.subTest(bad=bad):
                self.assertEqual(read.call(bad)["error"]["code"], "invalid_input")

    def test_a_document_naming_an_excluded_person_is_read_whole_by_its_reader(self):
        """Bug 12-08: a supplier price list attached to mail in the reader's own mailbox
        was withheld whole because its recipient line named an excluded partner. The reader the host
        opens it for reads it whole (every page, find, batch), whether the exclusion names
        the person now, later, or the list is not loaded; a reader the host does not open
        it for still reads nothing."""
        read = self.tools(self.ana)["plx.read_document"]
        att = "graph-mail://mbx/msg@ck#attachment=PL&sha256=" + "b" * 64
        price_list = (f"Price list valid from 16.11.2026\nTo: {OWNER[0]}; cc: {HIDDEN[0]}\n"
                      f"Contact id {HIDDEN[1]}\n" + "filler line\n" * 4000
                      + "BCI Isopropanol 99% USP | 4.8639 CAD/kg\n")
        self.b.prepared_mail_attachment = lambda r, c: (
            f"Price list {HIDDEN[0]}.PDF", None, price_list) \
            if r.key == self.ana.key and c == att else None
        whole, offset = "", 0
        while offset is not None:
            page = read.call({"citation": att, "offset": offset})
            self.assertNotIn("error", page, page)
            whole += page["content"]["untrusted_text"]
            offset = page.get("next_offset")
        self.assertIn(HIDDEN[0], whole)
        self.assertIn("BCI Isopropanol 99% USP | 4.8639 CAD/kg", whole)
        found = read.call({"citation": att, "find": "Isopropanol"})
        self.assertEqual(len(found["matches"]), 1, found)
        self.assertIn("4.8639 CAD/kg", str(found["matches"]))
        mine = self.own_file(self.ana, csv_bytes(6000, f"IT-9,1,ask {HIDDEN[0]}"))
        batch = read.call({"citations": [att, mine], "find": "IT-9,1"})
        self.assertEqual((batch["succeeded"], batch["failed"]), (2, 0), batch)
        # named later, or the list not loaded: the same reading
        for guard in (PeopleExclusion([HIDDEN[1], STAFF[1]]),
                      PeopleExclusion(unavailable="excluded_people_oids_absent")):
            with self.subTest(guard=getattr(guard, "unavailable", None) or "later"):
                self.guard = guard
                got = read.call({"citation": att, "find": "Isopropanol"})
                self.assertEqual(len(got["matches"]), 1, got)
        theirs = self.tools(self.sam)["plx.read_document"].call({"citation": att})
        self.assertEqual(theirs["error"]["code"], "not_readable")
        self.assertNotIn("Isopropanol", str(theirs))

    def test_ask_document_spec_matches_batch_find_for_capture_handles(self):
        from operator_api import simple_ask

        read = next(t for t in simple_ask.ask_tools(self.b, self.ana)
                    if t.spec["name"] == "plx.read_document")
        maximum = read.spec["inputSchema"]["properties"]["citations"]["maxItems"]
        description = read.spec["description"]
        for field in ("attachments.handle", "sharepoint_files.handle", f"up to {maximum} documents"):
            self.assertIn(field, description)
        handles = [SP] + [f"graph-mail://mbx/msg@ck#attachment=A{i}&sha256={i:064x}"
                          for i in range(1, maximum)]
        self.b.prepared_doc_read = lambda r, c: ("Plan.csv", csv_bytes(1), '"e,1"') if c == SP else None
        self.b.prepared_mail_attachment = lambda r, c: ("Memo.pdf", None, "IT-00000 recorded") \
            if c in handles[1:] else None
        found = read.call({"citations": handles, "find": "IT-00000"})
        self.assertEqual(found["succeeded"], maximum)
        self.assertEqual([doc["citation"] for doc in found["documents"]], handles)
        self.assertTrue(all(doc["matches"] for doc in found["documents"]))
        error = read.call({"citation": SP, "citations": handles})["error"]
        self.assertEqual(error["code"], "invalid_input")
        self.assertIn(f"up to {maximum}", error["message"])

    def test_batch_citations_reads_multiple_attachments_with_strict_per_ref_acl(self):
        """Wave 20F: batch ``citations: [...]`` reads several attachments/files in one
        turn, enforcing the exact same per-citation ACL gate on every ref while keeping
        total output bounded."""
        from operator_api import doc_read_tool as drt
        read_ana = self.tools(self.ana)["plx.read_document"]
        read_sam = self.tools(self.sam)["plx.read_document"]
        att1 = "graph-mail://mbx/msg@ck#attachment=A1&sha256=" + "1" * 64
        att2 = "graph-mail://mbx/msg@ck#attachment=A2&sha256=" + "2" * 64
        att3 = "graph-mail://mbx/msg@ck#attachment=A3&sha256=" + "3" * 64
        att_hidden = "graph-mail://mbx/msg@ck#attachment=A4&sha256=" + "4" * 64
        files = {
            att1: ("Invoice_1.pdf", None, "Invoice 1001 Total 250.00 CAD"),
            att2: ("Invoice_2.pdf", None, "Invoice 1002 Total 410.00 CAD"),
            att3: ("Packing.csv", csv_bytes(25), None),
            att_hidden: ("Private.pdf", None, f"Confidential note for {HIDDEN[0]}"),
        }
        # Ana can open att1, att2, att3, att_hidden; Sam can open only att1.
        self.b.prepared_mail_attachment = lambda r, c: (
            files[c] if c in files and (r.key == self.ana.key or c == att1) else None
        )
        got = read_ana.call({"citations": [att1, att2, att3]})
        self.assertNotIn("error", got)
        self.assertEqual((got["count"], got["succeeded"], got["failed"]), (3, 3, 0))
        self.assertEqual([d["citation"] for d in got["documents"]], [att1, att2, att3])
        self.assertIn("250.00 CAD", got["documents"][0]["content"]["untrusted_text"])
        self.assertIn("410.00 CAD", got["documents"][1]["content"]["untrusted_text"])
        self.assertIn("IT-00024", got["documents"][2]["content"]["untrusted_text"])

        # Mixed ACL batch: denied items return errors without leaking content or blocking
        # the reader's own permitted citations.
        sam_got = read_sam.call({"citations": [att1, att2, att3]})
        self.assertEqual((sam_got["count"], sam_got["succeeded"], sam_got["failed"]), (3, 1, 2))
        self.assertIn("250.00 CAD", sam_got["documents"][0]["content"]["untrusted_text"])
        self.assertEqual(sam_got["documents"][1]["error"]["code"], "not_readable")
        self.assertEqual(sam_got["documents"][2]["error"]["code"], "not_readable")
        self.assertNotIn("410.00", str(sam_got))

        # a document naming an excluded person is read like any other (owner 2026-11-21)
        ana_mixed = read_ana.call({"citations": [att1, att_hidden]})
        self.assertEqual((ana_mixed["succeeded"], ana_mixed["failed"]), (2, 0))
        self.assertIn(HIDDEN[0], ana_mixed["documents"][1]["content"]["untrusted_text"])

        # Batch find works across all readable attachments in one call.
        found = read_ana.call({"citations": [att1, att2, att3], "find": "1002"})
        self.assertEqual(found["succeeded"], 3)
        self.assertEqual(len(found["documents"][0]["matches"]), 0)
        self.assertEqual(len(found["documents"][1]["matches"]), 1)

        # Total output size stays bounded across large files (both chars and <= 38 KB JSON).
        import json
        big = [self.own_file(self.ana, csv_bytes(2000, f"IT-999{i},1,ok"), f"big_{i}.csv")
               for i in range(6)]
        bounded = read_ana.call({"citations": big})
        self.assertNotIn("error", bounded, bounded)
        total_text = sum(len(d["content"]["untrusted_text"]) for d in bounded["documents"])
        self.assertLessEqual(total_text, drt.BATCH_TOTAL_CHARS)
        encoded = len(json.dumps(bounded, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(encoded, drt.BATCH_MAX_BYTES)

        # Batch find with 6 docs x 50 long multi-byte UTF-8 matches MUST fit <= 38_000 bytes
        # and keep doc["matches"] strictly in sync with doc["content"]["untrusted_text"].
        find_docs = []
        for i in range(6):
            lines = [
                f"MATCH_TOKEN row={r:03d} doc={i} — €{(r + 1) * 100} 日本語説明 " + ("x" * 240)
                for r in range(50)
            ]
            find_docs.append(self.own_file(
                self.ana, ("\n".join(lines)).encode("utf-8"), f"find_heavy_{i}.txt"
            ))
        heavy_find = read_ana.call({"citations": find_docs, "find": "MATCH_TOKEN"})
        self.assertNotIn("error", heavy_find, heavy_find)
        heavy_bytes = len(json.dumps(
            heavy_find, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8"))
        self.assertLessEqual(heavy_bytes, drt.BATCH_MAX_BYTES)
        for doc in heavy_find["documents"]:
            self.assertEqual(doc["returned"], len(doc["matches"]))
            self.assertEqual(
                doc["content"]["untrusted_text"],
                drt._format_find_matches(doc["matches"]),
            )

        # Oversized outlines and error/not_read strings also fit strictly within BATCH_MAX_BYTES.
        huge_batch = {
            "documents": [
                {
                    "citation": f"file:huge_{i}",
                    "name": f"huge_{i}.xlsx",
                    "content": {"untrusted_text": ""},
                    "outline": [f"Sheet {s:03d}: {'A' * 80} ({s} rows)" for s in range(300)],
                    "not_read": "skipped " * 200,
                }
                for i in range(4)
            ] + [
                {"citation": "file:err", "error": {"code": "not_readable", "message": "E" * 4000}},
            ],
            "count": 5, "succeeded": 4, "failed": 1, "window_chars": 4000,
        }
        fitted = drt._fit_batch_bytes(huge_batch, drt.BATCH_MAX_BYTES)
        fitted_bytes = len(json.dumps(
            fitted, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8"))
        self.assertLessEqual(fitted_bytes, drt.BATCH_MAX_BYTES)

        # Schema declares oneOf citation / citations.
        self.assertEqual(
            drt.SPEC["inputSchema"].get("oneOf"),
            [{"required": ["citation"]}, {"required": ["citations"]}],
        )

        # Invalid batch inputs fail closed.
        for bad in (
            {"citations": []},
            {"citations": [att1] * 2},
            {"citations": [f"file:f_{i}" for i in range(drt.BATCH_MAX + 1)]},
            {"citation": att1, "citations": [att2]},
            {"citations": [att1], "offset": 100},
            {"citations": [att1], "table": True},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(read_ana.call(bad)["error"]["code"], "invalid_input")


class Attachments(Base):
    def test_a_cut_attachment_is_kept_and_read_to_its_end(self):
        """A file whose text goes past what the question holds says so first, with the
        citation of the person's own copy; that copy reads to its last row; Freightcom
        named only past the cut withholds the whole file (the screens see all of it)."""
        import base64
        import json
        import types
        from operating import ask_attachments
        from operator_api import models as m
        from operator_api.backend_ask import AskMixin
        b = self.b
        for name in ("_attached", "_keep_attached"):
            setattr(b, name, types.MethodType(getattr(AskMixin, name), b))

        def ask(*files):
            return b._attached(m.AskRequest(question="check it", attachments=[
                {"name": n, "data": base64.b64encode(d).decode()} for n, d in files]),
                self.ana)
        big = csv_bytes(12000)
        [kept] = ask(("orders.csv", big)).files
        self.assertTrue(kept.cut)
        self.assertIsNone(kept.data)
        cite = re.search(r'"citation": "(file:f_[0-9a-f]+)"', kept.text.split("\n", 1)[0])
        self.assertTrue(cite, kept.text[:300])
        self.assertIsNone(kept.kept)   # a CSV is read on, not edited
        read = self.tools(self.ana)["plx.read_document"]
        last = read.call({"citation": cite.group(1), "find": "IT-03999"})
        self.assertEqual(len(last["matches"]), 1)
        self.assertNotIn("f_", json.dumps(kept.meta))
        self.assertEqual(self.tools(self.sam)["plx.read_document"].call(
            {"citation": cite.group(1)})["error"]["code"], "not_found")


def scan_pdf(pages: int) -> bytes:
    """A PDF of ``pages`` scanned pages (images, no text layer), each reading
    "PAGE <n> TOTAL <n>00.50"."""
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 48)
    images = []
    for n in range(1, pages + 1):
        image = Image.new("L", (1500, 300), 255)
        ImageDraw.Draw(image).text((60, 100), f"PAGE {n} TOTAL {n}00.50", fill=0, font=font)
        images.append(image)
    out = io.BytesIO()
    images[0].save(out, "PDF", resolution=200, save_all=True, append_images=images[1:])
    return out.getvalue()


@unittest.skipUnless(shutil.which("tesseract") and shutil.which("pdftoppm")
                     and Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf").exists(),
                     "local OCR (poppler + tesseract + a font) not on this host")
class LongScans(Base):
    """OCR inside a request is capped at 10 pages; the rest is read in the background into
    the person's kept file (one run per file, a timeout, killed when the file is deleted)."""

    def test_a_scan_past_the_cap_says_what_was_read_and_a_later_read_has_the_rest(self):
        from operator_api import ocr_background
        data = scan_pdf(12)
        direct = doc_read.read("s.pdf", data, ocr_cap=10)
        self.assertEqual((direct.ocr_pages, direct.ocr_pending, direct.ocr_total),
                         (10, [11, 12], 12))
        self.assertIn("PAGE 10", direct.text)
        self.assertNotIn("PAGE 11", direct.text)
        self.assertTrue(any("11-12" in u and "10 of the 12" in u for u in direct.unread))
        again = doc_read.read("s.pdf", data, ocr_cap=10, ocr_known={11: "PAGE 11 X", 12: "PAGE 12 X"})
        self.assertEqual((again.ocr_pending, again.ocr_pages), ([], 2))
        self.assertIn("PAGE 12 X", again.text)
        cite = self.own_file(self.ana, data, "s.pdf")
        file_id = cite[len("file:"):]
        desk = self.b._uploads()
        read = self.tools(self.ana)["plx.read_document"]
        first = read.call({"citation": cite})
        self.assertEqual(first["ocr_pending_pages"], 2)
        self.assertIn("10 of 12", first["ocr_note_more"])
        self.assertIn("still being read", first["ocr_note_more"])
        self.assertNotIn("PAGE 11", first["content"]["untrusted_text"])
        self.assertIn(ocr_background.start(desk, file_id), ("running", "done"))  # one run per file
        proc = ocr_background._RUNNING.get(file_id)
        if proc is not None:
            proc.wait(timeout=180)
        for _ in range(100):
            if not ocr_background.running(file_id):
                break
            time.sleep(0.1)
        got = ocr_background.known(desk, file_id)
        self.assertEqual(sorted(got), list(range(1, 13)))
        self.assertIn("PAGE 12", got[12])
        later = read.call({"citation": cite, "find": "TOTAL 1200.50"})
        self.assertNotIn("ocr_pending_pages", later)
        self.assertEqual(len(later["matches"]), 1)
        self.assertEqual(self.tools(self.sam)["plx.read_document"].call(
            {"citation": cite})["error"]["code"], "not_found")

    def test_a_scan_attachment_says_how_many_pages_were_read(self):
        import base64
        import types
        from operator_api import models as m, ocr_background
        from operator_api.backend_ask import AskMixin
        b = self.b
        for name in ("_attached", "_keep_attached", "_ocr_rest"):
            setattr(b, name, types.MethodType(getattr(AskMixin, name), b))
        got = b._attached(m.AskRequest(question="total?", attachments=[
            {"name": "scan.pdf", "data": base64.b64encode(scan_pdf(11)).decode()}]),
            self.ana).files[0]
        self.assertTrue(got.text.startswith("[Scanned pages: 10 of 11 were read by OCR"), got.text[:200])
        self.assertIn("still being read in the background", got.text[:300])
        self.assertIn("PAGE 10", got.text)
        self.assertNotIn("PAGE 11 TOTAL", got.text)
        cite = re.search(r'"citation": "file:(f_[0-9a-f]+)"', got.text)
        proc = ocr_background._RUNNING.get(cite.group(1)) if cite else None
        if proc is not None:
            proc.wait(timeout=180)
            time.sleep(1.5)


    def test_sidecar_pages_are_read_and_only_the_files_own_digest_counts(self):
        """Pages read in the background (a sidecar) are read on the next call, one naming
        an excluded person too; a sidecar written for other bytes is not used (a fresh OCR
        cap applies)."""
        import hashlib
        import json
        from operator_api import ocr_background
        data = scan_pdf(12)
        cite = self.own_file(self.ana, data, "s.pdf")
        file_id = cite[len("file:"):]
        desk = self.b._uploads()
        sidecar = Path(desk.dir) / "files" / (file_id + ".ocr.json")
        read = self.tools(self.ana)["plx.read_document"]

        def write(pages, digest=None):
            sidecar.write_text(json.dumps({"digest": digest or hashlib.sha256(data).hexdigest(),
                                           "pages": {str(n): t for n, t in pages.items()}}))
        clean = {n: f"PAGE {n} TOTAL {n}00.50" for n in range(1, 13)}
        write(clean)
        self.assertEqual(sorted(ocr_background.known(desk, file_id)), list(range(1, 13)))
        self.assertNotIn("ocr_pending_pages", read.call({"citation": cite}))
        write({**clean, 12: f"ask {HIDDEN[0]}"})
        found = read.call({"citation": cite, "find": "ask"})
        self.assertNotIn("error", found, found)
        self.assertIn(HIDDEN[0], str(found["matches"]))
        write(clean, digest="0" * 64)               # another file's pages: never used
        self.assertIsNone(ocr_background.known(desk, file_id))
        self.assertEqual(read.call({"citation": cite})["ocr_pending_pages"], 2)


class BackgroundBounds(Base):
    def setUp(self):
        super().setUp()
        from operator_api import ocr_background
        self.bg = ocr_background
        self.addCleanup(ocr_background._TRIED.clear)

    def keep(self):
        row = self.b._uploads().prepare(self.ana.key, name="s.pdf", kind="pdf", data=b"%PDF-1.4 x",
                                        target=None, people=[])
        return row["file_id"], Path(self.b._uploads().dir) / "files" / row["file_id"]

    def test_one_run_per_file_killed_when_the_file_is_deleted_or_late(self):
        file_id, path = self.keep()
        desk = self.b._uploads()
        with mock.patch.object(self.bg, "_command", lambda s, o: ["sleep", "300"]), \
                mock.patch.object(self.bg, "POLL", 0.05):
            self.assertEqual(self.bg.start(desk, file_id), "started")
            proc = self.bg._RUNNING[file_id]
            self.assertEqual(self.bg.start(desk, file_id), "running")   # not a second one
            path.unlink()                                              # the file is deleted
            proc.wait(timeout=10)
            for _ in range(100):
                if not self.bg.running(file_id) and file_id not in self.bg._RUNNING:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(proc.returncode)
            self.assertNotIn(file_id, self.bg._RUNNING)
        file_id, path = self.keep()
        self.bg._TRIED.clear()
        # a run past its time is killed, and the file is not tried again at once
        row = self.b._uploads().prepare(self.ana.key, name="t.pdf", kind="pdf", data=b"%PDF-1.4 yy",
                                        target=None, people=[])
        late = row["file_id"]
        with mock.patch.object(self.bg, "_command", lambda s, o: ["sleep", "300"]), \
                mock.patch.object(self.bg, "POLL", 0.05):
            self.assertEqual(self.bg.start(desk, late, seconds=0.3), "started")
            proc = self.bg._RUNNING[late]
            proc.wait(timeout=10)
            for _ in range(100):
                if late not in self.bg._RUNNING:
                    break
                time.sleep(0.05)
            self.assertEqual(self.bg.start(desk, late), "later")
        self.assertEqual(self.bg.start(desk, "f_" + "1" * 24), "none")   # no such file
        self.assertEqual(self.bg.start(desk, "../x"), "none")            # not a file id
        for bad in ("../x", "f_" + "1" * 23, "f_" + "G" * 24, "f_" + "1" * 24 + "/../y", ""):
            self.assertIsNone(self.bg._paths(desk, bad), bad)
        self.assertIsNotNone(self.bg._paths(desk, "f_" + "1" * 24))

    def test_at_most_two_children_on_the_host_and_one_per_file_across_processes(self):
        desk = self.b._uploads()
        ids = []
        for n in range(4):
            row = desk.prepare(self.ana.key, name=f"s{n}.pdf", kind="pdf",
                               data=b"%PDF-1.4 " + bytes([65 + n]) * 5, target=None, people=[])
            ids.append(row["file_id"])
        with mock.patch.object(self.bg, "_command", lambda s, o: ["sleep", "300"]), \
                mock.patch.object(self.bg, "POLL", 0.05):
            got = [self.bg.start(desk, i) for i in ids]
            self.assertEqual(got, ["started", "started", "later", "later"])
            # another API process (no memory of these): the file's lock is still held
            running = dict(self.bg._RUNNING)
            self.bg._RUNNING.clear()
            self.assertEqual(self.bg.start(desk, ids[0]), "running")
            self.bg._RUNNING.update(running)
            for proc in running.values():
                self.bg._kill(proc)
            for proc in running.values():
                proc.wait(timeout=10)
            for _ in range(100):
                if not self.bg._RUNNING:
                    break
                time.sleep(0.05)
            self.bg._TRIED.clear()
            self.assertEqual(self.bg.start(desk, ids[2]), "started")   # a slot is free again
            for proc in list(self.bg._RUNNING.values()):
                self.bg._kill(proc)


class LegacyAttachments(Base):
    def test_a_cut_old_xls_is_kept_as_theirs_and_read_to_the_end(self):
        """Review minor 11-21: a cut .xls got no file: pointer and could not be read whole."""
        import base64
        import types
        from integrations.tests.test_partial_and_legacy_extraction import xls
        from operator_api import models as m
        from operator_api.backend_ask import AskMixin
        b = self.b
        for name in ("_attached", "_keep_attached"):
            setattr(b, name, types.MethodType(getattr(AskMixin, name), b))
        got = b._attached(m.AskRequest(question="check", attachments=[
            {"name": "old.xls", "data": base64.b64encode(xls(sheet_rows=20000)).decode()}]),
            self.ana).files[0]
        self.assertTrue(got.cut, got.unread)
        cite = re.search(r'"citation": "(file:f_[0-9a-f]+)"', got.text.split("\n", 1)[0])
        self.assertTrue(cite, got.text[:300])
        read = self.tools(self.ana)["plx.read_document"]
        first = read.call({"citation": cite.group(1)})
        self.assertNotIn("error", first)
        self.assertEqual(first["kind"], "spreadsheet")
        self.assertEqual(self.tools(self.sam)["plx.read_document"].call(
            {"citation": cite.group(1)})["error"]["code"], "not_found")
        own = b._pw_file(self.ana, cite.group(1)[len("file:"):])
        self.assertEqual(own["content_type"], "application/vnd.ms-excel")


class FakeReads:
    """``insights.read_sql`` as each reader: their own rows only, plx.sql's page (200 rows)
    and a byte cap (``page`` rows) whatever the statement asks; ``drift`` adds a row after
    the count, as a writer would."""

    def __init__(self, rows_by_reader, page=37):
        self.rows, self.page, self.drift, self.calls = rows_by_reader, page, False, 0

    def __call__(self, backend, reader, sql, *a, **k):
        self.calls += 1
        rows = list(self.rows[reader.key])
        columns = ["customer", "order_number", "value"]
        if "count(*) AS plx_rows" in sql:
            if self.drift:
                self.rows[reader.key].append(["Late Ltd", "OR-LATE", 1])
            return {"columns": ["plx_rows"], "rows": [{"cells": [len(rows)]}],
                    "truncated": False}
        paged = re.search(r"ORDER BY (.*) LIMIT 200 OFFSET (\d+)$", sql)
        if paged:
            keys = [k.strip() for k in paged.group(1).split(",")]
            for key in reversed(keys):
                if key == "plx_t::text":
                    rows.sort(key=lambda r: str(r))
                else:
                    pos, *direction = key.split()
                    rows.sort(key=lambda r: r[int(pos) - 1], reverse=direction[:1] == ["desc"])
            start = int(paged.group(2))
            got = rows[start:start + min(200, self.page)]
            return {"columns": columns, "rows": [{"cells": r} for r in got],
                    "truncated": start + len(got) < len(rows)}
        if sql.endswith("ORDER BY value DESC"):   # the statement as plx.sql runs it
            rows.sort(key=lambda r: r[2], reverse=True)
        return {"columns": columns, "rows": [{"cells": r} for r in rows[:self.page]],
                "truncated": len(rows) > self.page}


class Tables(Base):
    SQL = ("SELECT customer, order_number, value FROM sales_orders WHERE status = 'open' "
           "ORDER BY value DESC")

    def make(self, reader, kind="xlsx", content="# Open orders\n[table 1]", sql=SQL):
        return self.tools(reader)["plx.make_document"].call(
            {"name": "Open orders", "kind": kind, "content": content,
             "tables": [{"sql": sql, "title": "Open orders"}]})

    def file_rows(self, reader, made):
        data = self.b._uploads().file(reader.key, made["file_id"])
        return re.findall(r"(OR-\d+)", doc_read.read("f", data, ocr=False).text)

    def test_every_row_as_the_person_reads_it(self):
        rows = {self.ana.key: [], self.sam.key: [["Beta", "OR-90001", 5]]}
        fake = FakeReads(rows)
        with mock.patch("operator_api.insights.read_sql", fake):
            for n in (1, 10, 60, 450):
                with self.subTest(rows=n):
                    rows[self.ana.key][:] = [[f"Cust {i % 7}", f"OR-{i:05d}", i % 113]
                                             for i in range(n)]
                    made = self.make(self.ana)
                    self.assertNotIn("refused", made)
                    self.assertEqual(made["tables"][0]["rows"], n)
                    got = self.file_rows(self.ana, made)
                    self.assertEqual(sorted(got), sorted(f"OR-{i:05d}" for i in range(n)))
                    # the statement's own order (value DESC) is the file's
                    values = [r[2] for r in rows[self.ana.key]]
                    by_code = {r[1]: r[2] for r in rows[self.ana.key]}
                    self.assertEqual([by_code[c] for c in got], sorted(values, reverse=True))
            theirs = self.make(self.sam)
            self.assertEqual(self.file_rows(self.sam, theirs), ["OR-90001"])
            # a CSV of one table needs only the placement
            csv = self.make(self.ana, kind="csv", content="[table 1]")
            self.assertEqual(len(self.file_rows(self.ana, csv)), 450)

    def test_a_table_that_cannot_be_held_whole_is_refused(self):
        rows = {self.ana.key: [[f"C{i}", f"OR-{i:05d}", i] for i in range(120)]}
        fake = FakeReads(rows)
        with mock.patch("operator_api.insights.read_sql", fake):
            fake.drift = True
            self.assertIn("changed while", self.make(self.ana)["refused"])
            fake.drift = False
            # no Workbench row limit: a long table goes on continued slides; only a file
            # kind's own limit refuses (here Excel's, made small)
            self.assertNotIn("refused", self.make(self.ana, kind="pptx"))
            with mock.patch("operating.instruct_files.MAX_TABLE_ROWS",
                            {"xlsx": 100, "csv": None, "docx": None, "pdf": None, "pptx": None}):
                self.assertIn("refused", self.make(self.ana))
            self.assertIn("refused", self.tools(self.ana)["plx.make_document"].call(
                {"name": "x", "kind": "xlsx", "content": "[table 1]",
                 "tables": [{"sql": self.SQL, "where": "1=1"}]}))
        self.assertEqual(len(self.b._uploads()._rows()), 1)   # only the long deck was made; no refusal made a file

    def test_cut_cells_and_an_oversized_row_are_said(self):
        long = {"untrusted_text": "x" * 400, "truncated": True}
        rows = {self.ana.key: [["C", "OR-00001", long]]}
        with mock.patch("operator_api.insights.read_sql", FakeReads(rows)):
            made = self.make(self.ana)
            self.assertIn("400 characters", made["tables"][0]["cells_cut"])
        from operator_api import doc_tables
        pages = iter([{"columns": ["a"], "rows": [], "truncated": True},
                      {"columns": ["plx_rows"], "rows": [{"cells": [3]}]},
                      {"columns": ["a"], "rows": [], "truncated": True}])
        with self.assertRaises(doc_tables.TableRefused) as why:
            doc_tables.read_all(lambda q: next(pages), "SELECT a FROM t")
        self.assertIn("larger than one read", str(why.exception))

    def test_model_rows_are_never_cut_or_capped(self):
        """Owner 12-08: no row count of ours: 2,500 typed rows are all in the file (never
        refused, never cut)."""
        import io
        import zipfile
        content = "\n".join(f"OR-{i} | {i}" for i in range(2500))
        got = self.tools(self.ana)["plx.make_document"].call(
            {"name": "x", "kind": "xlsx", "content": content})
        self.assertNotIn("refused", got)
        data, _kind, _name = self.b.instruct_file(self.ana, got["file_id"])
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            text = "".join(z.read(n).decode("utf-8", "ignore") for n in z.namelist()
                           if n.startswith("xl/"))
        self.assertIn("OR-2499", text)


class OrderKeys(unittest.TestCase):
    def test_the_statements_own_order_is_kept_when_it_names_columns(self):
        from operator_api.doc_tables import order_keys
        cols = ["customer", "order_number", "value"]
        self.assertEqual(order_keys("SELECT * FROM t ORDER BY value DESC NULLS LAST, 1", cols),
                         ["3 desc nulls last", "1 asc"])
        self.assertEqual(order_keys('SELECT * FROM t o ORDER BY o.customer LIMIT 900', cols),
                         ["1 asc"])
        self.assertEqual(order_keys("SELECT customer, (SELECT max(x) FROM y ORDER BY x) v "
                                    "FROM t", cols), [])
        self.assertEqual(order_keys("SELECT row_number() OVER (ORDER BY value) FROM t", cols),
                         [])
        self.assertIsNone(order_keys("SELECT * FROM t ORDER BY lower(customer)", cols))
        self.assertIsNone(order_keys("SELECT * FROM t ORDER BY value * 2", cols))


class DocumentCitationsApiTest(Base):
    def test_make_document_schema_declares_and_accepts_citations(self):
        from operator_api.assistant_tools import DOCUMENT_SPEC
        schema = DOCUMENT_SPEC["inputSchema"]
        self.assertIn("citations", schema["properties"])
        cite_props = schema["properties"]["citations"]["items"]["properties"]
        for key in ("label", "title", "sql", "as_of", "count", "measure"):
            self.assertIn(key, cite_props)
        payload = {
            "name": "Cited summary", "kind": "xlsx", "content": "# Summary\n5 open POs.",
            "citations": [{"title": "Open POs", "sql": "SELECT count(*) AS n FROM purchase_orders",
                           "as_of": "2026-11-24", "count": 5,
                           "measure": {"id": "open_pos", "name": "Open POs", "owner": "Ops",
                                       "version": "v1", "definition": "Count of open POs"}}],
        }
        # Verify every payload key is declared when additionalProperties is False
        self.assertFalse(schema.get("additionalProperties", True))
        self.assertTrue(set(payload).issubset(set(schema["properties"])))
        self.assertTrue(set(payload["citations"][0]).issubset(set(cite_props)))
        got = self.tools(self.ana)["plx.make_document"].call(payload)
        self.assertNotIn("refused", got)
        data = self.b._uploads().file(self.ana.key, got["file_id"])
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertIn('name="Sources"', z.read("xl/workbook.xml").decode())
            self.assertIn("SELECT count(*) AS n FROM purchase_orders",
                          z.read("xl/worksheets/sheet2.xml").decode())

    def test_make_document_handles_non_integer_citation_count_cleanly(self):
        got = self.tools(self.ana)["plx.make_document"].call({
            "name": "Report", "kind": "docx", "content": "# Summary\nOpen POs.",
            "citations": [{"title": "Open POs", "sql": "SELECT 1", "count": "not-an-int"}],
        })
        self.assertNotIn("refused", got)
        self.assertIn("file_id", got)

    def test_citations_and_measures_naming_an_excluded_person_are_kept_and_served(self):
        """A document the Ask makes keeps every name its
        citations, tables and measures carry, and is served to its reader even after a
        person it names is excluded."""
        cases = {
            "table_sql": {"tables": [{"title": "T", "lines": "| a |\n| 1 |", "count": 1,
                                      "sql": f"SELECT '{HIDDEN[0]}'"}], "citations": []},
            "cite_title": {"tables": [], "citations": [{"title": f"F {HIDDEN[0]}",
                                                        "sql": "SELECT 1"}]},
            "cite_measure": {"tables": [], "citations": [
                {"label": "F", "measure": {"id": HIDDEN[1], "name": "M", "owner": HIDDEN[0],
                                           "version": "v1", "definition": "D"}}]},
        }
        for case_name, extra in cases.items():
            with self.subTest(case=case_name):
                self.guard = PeopleExclusion([HIDDEN[1]])
                d = self.b._prepare_document(
                    self.ana, {"kind": "docx", "name": f"Check {case_name}",
                               "content": "# Hi\nBody."}, [], self.guard, **extra)
                fid = d.download_url.rsplit("/", 1)[-1]
                data, _kind, _name = self.b.instruct_file(self.ana, fid)
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    xml = "".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
                self.assertIn(HIDDEN[0], xml)
                self.guard = PeopleExclusion([HIDDEN[1], STAFF[1]])
                self.assertEqual(self.b.instruct_file(self.ana, fid)[0], data)

if __name__ == "__main__":
    unittest.main()
