"""Living documents (``operator_api.living_docs``, ``operating.living_doc``) at their API:
open from an answer, a made Word file or an original; save with revisions (a stale save is
refused, never written over); version history and restore; comments with replies; export
to Word (suggestions as tracked changes, comments as Word comments), PDF and Markdown; save
back to the Ask file; and the door: another reader, or the owner viewing as someone, gets
nothing and changes nothing. Evidence: isolated-fixture."""
from __future__ import annotations

import base64
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from operating import living_doc as ld
from operator_api import living_docs
from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend

MEMO = """# Late supplier memo

Prepared for **Vince**, see [the PO](https://example.com/po).

## Findings
- First point with `code`
- Second point
  - nested point
1. call them
2. chase the date

- [ ] confirm the ship date
- [x] read the PO

| PO | Supplier | Amount |
|---|---|---|
| PO100 | Acme | 1,200.00 |

> a quoted line

---
Last line
"""
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def _client(backend: MockBackend, principal: str) -> TestClient:
    ident = fixture_identity("plx", [principal])
    client = TestClient(create_app(backend, DevAuth(ident, mode="mock"), secure_cookie=False),
                        base_url="http://testserver")
    assert client.post("/api/auth/dev-login", json={}).status_code == 200
    return client


def _parts(data: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return {n: zf.read(n).decode("utf-8", "replace") for n in zf.namelist() if not n.startswith("word/media/")}


class LivingDocApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.backend = MockBackend()
        self.backend.state_dir = Path(self.tmp.name)
        self.ana = _client(self.backend, "staff:ana")
        self.ben = _client(self.backend, "staff:ben")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def open_answer(self, client: TestClient, answer_id: str = "a1", md: str = MEMO) -> dict:
        r = client.post("/api/ask-docs", json={"markdown": md, "answer_id": answer_id, "conversation_id": "c1"})
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()

    def test_answer_opens_as_its_own_structure_and_reopens_with_edits(self) -> None:
        doc = self.open_answer(self.ana)
        kinds = [b["type"] for b in doc["content"]["content"]]
        self.assertEqual(kinds, ["heading", "paragraph", "heading", "bulletList", "orderedList", "taskList",
                                 "table", "blockquote", "horizontalRule", "paragraph"])
        self.assertEqual(doc["title"], "Late supplier memo")
        self.assertEqual(doc["role"], "own")
        edited = json.loads(json.dumps(doc["content"]))
        edited["content"].append({"type": "paragraph", "content": [{"type": "text", "text": "Added by Ana"}]})
        r = self.ana.put(f"/api/ask-docs/{doc['id']}", json={"rev": doc["rev"], "content": edited})
        self.assertEqual(r.status_code, 200, r.text)
        again = self.open_answer(self.ana)   # the same answer: the same document, with the edit
        self.assertEqual(again["id"], doc["id"])
        self.assertEqual(again["content"]["content"][-1]["content"][0]["text"], "Added by Ana")
        # a save from the old revision is refused and the newer content stays
        stale = self.ana.put(f"/api/ask-docs/{doc['id']}", json={"rev": doc["rev"], "content": doc["content"]})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "doc_changed")
        self.assertNotIn("Late supplier", stale.text)   # an error body never carries the document
        self.assertEqual(self.ana.get(f"/api/ask-docs/{doc['id']}").json()["content"], edited)

    def test_another_reader_and_view_as_get_nothing_through_any_route(self) -> None:
        doc = self.open_answer(self.ana)
        did = doc["id"]
        c = self.ana.post(f"/api/ask-docs/{did}/comments", json={"id": "c1", "body": "check", "quote": "x"})
        self.assertEqual(c.status_code, 201)
        attempts = [
            ("get", f"/api/ask-docs/{did}", None),
            ("get", f"/api/ask-docs/{did}/versions/1", None),
            ("post", f"/api/ask-docs/{did}/versions/1/restore", {"rev": doc["rev"]}),
            ("put", f"/api/ask-docs/{did}", {"rev": doc["rev"], "content": doc["content"]}),
            ("get", f"/api/ask-docs/{did}/export.docx", None),
            ("get", f"/api/ask-docs/{did}/export.md", None),
            ("get", f"/api/ask-docs/{did}/export.pdf", None),
            ("post", f"/api/ask-docs/{did}/file", None),
            ("post", f"/api/ask-docs/{did}/comments", {"id": "c2", "body": "hi"}),
            ("post", f"/api/ask-docs/{did}/comments/c1/replies", {"body": "hi"}),
            ("patch", f"/api/ask-docs/{did}/comments/c1", {"resolved": True}),
            ("delete", f"/api/ask-docs/{did}/comments/c1", None),
        ]
        for method, path, body in attempts:
            r = getattr(self.ben, method)(path, **({"json": body} if body is not None else {}))
            self.assertEqual(r.status_code, 404, f"{method} {path}: {r.status_code}")
            self.assertNotIn("Late supplier", r.text)
        # Ben opening the same answer id gets a document of his own, never Ana's
        mine = self.open_answer(self.ben, md="# Ben's\n")
        self.assertNotEqual(mine["id"], did)
        self.assertEqual(mine["title"], "Ben's")
        # Ana viewing as someone (the session's own view-as proof): every write is refused
        self.assertTrue(living_docs._viewing_as(SimpleNamespace(session=SimpleNamespace(view_as=True))))
        with mock.patch.object(living_docs, "_viewing_as", lambda who: True):
            for method, path, body in attempts[2:4] + attempts[7:]:
                r = getattr(self.ana, method)(path, **({"json": body} if body is not None else {}))
                self.assertEqual(r.status_code, 403, f"{method} {path}: {r.status_code}")
            self.assertEqual(self.ana.post("/api/ask-docs", json={"markdown": "x", "answer_id": "z"}).status_code, 403)
        after = self.ana.get(f"/api/ask-docs/{did}").json()
        self.assertEqual(after["rev"], doc["rev"])
        self.assertEqual([c["id"] for c in after["comments"]], ["c1"])
        self.assertFalse(after["comments"][0]["resolved"])

    def test_unknown_or_unsafe_content_is_refused_and_not_kept(self) -> None:
        doc = self.open_answer(self.ana)
        bad = [
            {"type": "doc", "content": [{"type": "script", "text": "x"}]},
            {"type": "doc", "content": [{"type": "paragraph", "content": [
                {"type": "text", "text": "x", "marks": [{"type": "link", "attrs": {"href": "javascript:alert(1)"}}]}]}]},
            {"type": "doc", "content": [{"type": "image", "attrs": {"src": "https://tracker.example/p.png"}}]},
            {"type": "doc", "content": [{"type": "paragraph", "attrs": {"onclick": "x"}}]},
            {"type": "doc", "content": [{"type": "paragraph", "content": [
                {"type": "text", "text": "x", "marks": [{"type": "fancy"}]}]}]},
            {"type": "paragraph"},
        ]
        for content in bad:
            r = self.ana.put(f"/api/ask-docs/{doc['id']}", json={"rev": doc["rev"], "content": content})
            self.assertEqual(r.status_code, 422, json.dumps(content))
        self.assertEqual(self.ana.get(f"/api/ask-docs/{doc['id']}").json()["rev"], doc["rev"])
        nested: dict = {"type": "doc", "content": []}
        cur = nested
        for _ in range(400):
            q = {"type": "blockquote", "content": []}
            cur["content"].append(q)
            cur = q
        r = self.ana.put(f"/api/ask-docs/{doc['id']}", json={"rev": doc["rev"], "content": nested})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.ana.post("/api/ask-docs", json={"answer_id": "x"}).status_code, 422)
        self.assertEqual(self.ana.post("/api/ask-docs", json={"markdown": "x"}).status_code, 422)

    def test_versions_one_per_sitting_named_steps_and_restore(self) -> None:
        doc = self.open_answer(self.ana)
        did, rev, content = doc["id"], doc["rev"], doc["content"]

        def put(text: str, label: str | None = None) -> dict:
            nonlocal rev
            c = json.loads(json.dumps(content))
            c["content"].append({"type": "paragraph", "content": [{"type": "text", "text": text}]})
            body = {"rev": rev, "content": c, **({"label": label} if label else {})}
            got = self.ana.put(f"/api/ask-docs/{did}", json=body).json()
            rev = got["rev"]
            return got

        put("one")
        got = put("two")
        self.assertEqual([v["label"] for v in got["versions"]], ["Made from the answer", "Edited"])
        got = put("three", "Ask: shorter")
        got = put("four")
        self.assertEqual([v["label"] for v in got["versions"]],
                         ["Made from the answer", "Edited", "Ask: shorter", "Edited"])
        v2 = self.ana.get(f"/api/ask-docs/{did}/versions/2").json()
        self.assertEqual(v2["content"]["content"][-1]["content"][0]["text"], "two")
        r = self.ana.post(f"/api/ask-docs/{did}/versions/1/restore", json={"rev": rev})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["content"], content)
        self.assertEqual(r.json()["versions"][-1]["label"], "Restored version 1")
        self.assertEqual(len(r.json()["versions"]), 5)   # nothing dropped from the history
        self.assertEqual(self.ana.get(f"/api/ask-docs/{did}/versions/9").status_code, 404)

    def test_comments_replies_and_word_export_carries_them_and_suggestions(self) -> None:
        doc = self.open_answer(self.ana)
        did = doc["id"]
        c = json.loads(json.dumps(doc["content"]))
        para = c["content"][1]["content"]
        para[0] = {**para[0], "marks": [{"type": "comment", "attrs": {"id": "k1"}}]}
        para.append({"type": "text", "text": " (new words)", "marks": [{"type": "insertion", "attrs": {"id": 1}}]})
        para.append({"type": "text", "text": "old words", "marks": [{"type": "deletion", "attrs": {"id": 2}}]})
        self.assertEqual(self.ana.put(f"/api/ask-docs/{did}", json={"rev": doc["rev"], "content": c}).status_code, 200)
        self.assertEqual(self.ana.post(f"/api/ask-docs/{did}/comments",
                                       json={"id": "k1", "body": "Is this right?", "quote": "Prepared for"}).status_code, 201)
        self.assertEqual(self.ana.post(f"/api/ask-docs/{did}/comments", json={"id": "k1", "body": "again"}).status_code, 409)
        r = self.ana.post(f"/api/ask-docs/{did}/comments/k1/replies", json={"body": "Yes, checked"})
        self.assertEqual(r.json()["comments"][0]["replies"][0]["body"], "Yes, checked")
        word = self.ana.get(f"/api/ask-docs/{did}/export.docx")
        self.assertEqual(word.status_code, 200)
        p = _parts(word.content)
        self.assertIn("Is this right?", p["word/comments.xml"])
        self.assertIn("Yes, checked", p["word/comments.xml"])
        self.assertIn("<w:commentRangeStart", p["word/document.xml"])
        self.assertIn("<w:ins ", p["word/document.xml"])
        self.assertIn("<w:delText xml:space=\"preserve\">old words</w:delText>", p["word/document.xml"])
        md = self.ana.get(f"/api/ask-docs/{did}/export.md").text
        self.assertIn("(new words)", md)
        self.assertNotIn("old words", md)
        # Word reads them back as suggestions and a comment
        back = ld.from_docx(word.content)
        marks = {m["type"] for m in ld._all_marks(back["content"]["content"])}
        self.assertTrue({"insertion", "deletion", "comment"} <= marks)
        self.assertEqual(back["comments"][0]["text"].splitlines()[0], "Is this right?")
        resolved = self.ana.patch(f"/api/ask-docs/{did}/comments/k1", json={"resolved": True}).json()
        self.assertTrue(resolved["comments"][0]["resolved"])
        self.assertNotIn("word/comments.xml", _parts(self.ana.get(f"/api/ask-docs/{did}/export.docx").content))
        self.assertEqual(self.ana.delete(f"/api/ask-docs/{did}/comments/k1").json()["comments"], [])

    def test_pdf_is_printed_or_refused_in_words(self) -> None:
        doc = self.open_answer(self.ana)
        r = self.ana.get(f"/api/ask-docs/{doc['id']}/export.pdf")
        if r.status_code == 200:
            self.assertTrue(r.content.startswith(b"%PDF"))
        else:   # no printer on this host: said, never an empty file
            self.assertEqual(r.status_code, 503)
            self.assertEqual(r.json()["error"]["code"], "pdf_unavailable")

    def test_made_word_file_opens_and_saves_back_keeping_the_original(self) -> None:
        source = ld.from_markdown(MEMO)
        source["content"].append({"type": "image", "attrs": {
            "src": "data:image/png;base64," + base64.b64encode(PNG).decode(), "alt": "logo"}})
        original = ld.to_docx(source, title="Memo")
        row = self.backend._uploads().prepare("staff:ana", name="Memo.docx", kind="docx", data=original, target=None)
        fid = row["file_id"]
        # only its reader opens it
        self.assertEqual(self.ben.post("/api/ask-docs", json={"file_id": fid}).status_code, 404)
        r = self.ana.post("/api/ask-docs", json={"file_id": fid, "conversation_id": "c1"})
        self.assertEqual(r.status_code, 201, r.text)
        doc = r.json()
        self.assertEqual(doc["title"], "Memo")
        self.assertEqual(doc["origin"]["name"], "Memo.docx")
        self.assertEqual(ld.to_markdown(doc["content"]).split("![")[0].strip(), ld.to_markdown(ld.from_markdown(MEMO)).strip())
        self.assertEqual(doc["content"]["content"][-1]["type"], "image")
        c = json.loads(json.dumps(doc["content"]))
        c["content"][0]["content"][0]["text"] = "Late supplier memo (edited)"
        self.ana.put(f"/api/ask-docs/{doc['id']}", json={"rev": doc["rev"], "content": c})
        saved = self.ana.post(f"/api/ask-docs/{doc['id']}/file").json()["file"]
        self.assertEqual(saved["name"], "Memo.docx")
        self.assertEqual(saved["replaces"], fid)
        self.assertNotEqual(saved["file_id"], fid)
        new = self.ana.get(saved["download_url"])
        self.assertEqual(new.status_code, 200)
        self.assertIn("(edited)", _parts(new.content)["word/document.xml"])
        self.assertEqual(self.ana.get(f"/api/instruct/files/{fid}").content, original)   # kept as it was
        self.assertEqual(self.ben.get(saved["download_url"]).status_code, 404)
        # the same file opened again: the edited document
        self.assertEqual(self.ana.post("/api/ask-docs", json={"file_id": fid}).json()["id"], doc["id"])
        # access to the file lost since: no route shows, changes or returns the document
        did = doc["id"]
        self.assertEqual(self.ana.post(f"/api/ask-docs/{did}/comments", json={"id": "k9", "body": "x"}).status_code, 201)
        now = self.ana.get(f"/api/ask-docs/{did}").json()
        before = json.dumps(now["content"])
        with mock.patch.object(type(self.backend), "instruct_file", side_effect=living_docs.NOT_FOUND):
            for r in (self.ana.get(f"/api/ask-docs/{did}"), self.ana.post("/api/ask-docs", json={"file_id": fid}),
                      self.ana.get(f"/api/ask-docs/{did}/export.docx"), self.ana.get(f"/api/ask-docs/{did}/versions/1"),
                      self.ana.post(f"/api/ask-docs/{did}/file"),
                      self.ana.post(f"/api/ask-docs/{did}/comments", json={"id": "k10", "body": "y"}),
                      self.ana.post(f"/api/ask-docs/{did}/comments/k9/replies", json={"body": "y"}),
                      self.ana.patch(f"/api/ask-docs/{did}/comments/k9", json={"resolved": True}),
                      self.ana.delete(f"/api/ask-docs/{did}/comments/k9"),
                      self.ana.put(f"/api/ask-docs/{did}", json={"rev": 1, "content": now["content"]}),            # stale rev
                      self.ana.put(f"/api/ask-docs/{did}", json={"rev": now["rev"], "content": now["content"]}),   # current rev
                      self.ana.post(f"/api/ask-docs/{did}/versions/1/restore", json={"rev": now["rev"]})):
                self.assertEqual(r.status_code, 404, r.request.url)
                self.assertNotIn("Late supplier", r.text)
                self.assertNotIn("reviewed", r.text)
        after = self.ana.get(f"/api/ask-docs/{did}").json()
        self.assertEqual(after["rev"], now["rev"])
        self.assertEqual(json.dumps(after["content"]), before)
        self.assertEqual([(c["id"], c["resolved"], len(c["replies"])) for c in after["comments"]], [("k9", False, 0)])

    def test_an_original_opens_through_its_readers_own_door(self) -> None:
        from operator_api import file_finder
        data = ld.to_docx(ld.from_markdown("# Spec sheet\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"))
        handle = "sharepoint://drive/item-1"

        def original(backend, reader, h):  # noqa: ANN001
            if h != handle or "staff:ana" not in reader.key:
                raise LookupError("not_found")
            return file_finder.Original(name="Spec sheet.docx", content=data, media_type="application/octet-stream", inline=False)

        with mock.patch.object(file_finder, "original", original):
            self.assertEqual(self.ben.post("/api/ask-docs", json={"source": handle}).status_code, 404)
            r = self.ana.post("/api/ask-docs", json={"source": handle})
            self.assertEqual(r.status_code, 201, r.text)
            doc = r.json()
            self.assertEqual(doc["title"], "Spec sheet")
            self.assertEqual([b["type"] for b in doc["content"]["content"]], ["heading", "table"])
            self.assertEqual(self.ben.get(f"/api/ask-docs/{doc['id']}").status_code, 404)
        with mock.patch.object(file_finder, "original", side_effect=LookupError("not_found")):
            self.assertEqual(self.ana.get(f"/api/ask-docs/{doc['id']}").status_code, 404)
        with mock.patch.object(file_finder, "original", side_effect=LookupError("original_not_held")):
            self.assertEqual(self.ana.get(f"/api/ask-docs/{doc['id']}").status_code, 200)
            self.assertEqual(self.ana.post("/api/ask-docs", json={"source": "sharepoint://drive/other"}).status_code, 410)

    def test_a_file_that_is_not_word_is_refused(self) -> None:
        row = self.backend._uploads().prepare("staff:ana", name="t.csv", kind="csv", data=b"a,b\n1,2\n", target=None)
        r = self.ana.post("/api/ask-docs", json={"file_id": row["file_id"]})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "doc_not_word")

    def test_markdown_routes_convert_both_ways_with_the_one_converter(self) -> None:
        r = self.ana.post("/api/ask-docs/markdown", json={"markdown": "Shorter: **two** lines\n\n- a\n- b"})
        content = r.json()["content"]
        self.assertEqual([b["type"] for b in content["content"]], ["paragraph", "bulletList"])
        back = self.ana.post("/api/ask-docs/as-markdown", json={"content": content}).json()["markdown"]
        self.assertEqual(back, "Shorter: **two** lines\n\n- a\n- b\n")
        bad = {"type": "doc", "content": [{"type": "iframe"}]}
        self.assertEqual(self.ana.post("/api/ask-docs/as-markdown", json={"content": bad}).status_code, 422)

    def test_cardinality_every_document_and_version_kept_once(self) -> None:
        for n in (1, 10, 60):
            ids = [self.open_answer(self.ana, f"n{n}-{i}", f"# Doc {n}-{i}\n")["id"] for i in range(n)]
            self.assertEqual(len(set(ids)), n)
            again = [self.open_answer(self.ana, f"n{n}-{i}", "# changed\n")["id"] for i in range(n)]
            self.assertEqual(again, ids)
            titles = [self.ana.get(f"/api/ask-docs/{d}").json()["title"] for d in ids]
            self.assertEqual(titles, [f"Doc {n}-{i}" for i in range(n)])
        doc = self.open_answer(self.ana, "versions")
        rev = doc["rev"]
        for i in range(60):
            rev = self.ana.put(f"/api/ask-docs/{doc['id']}", json={
                "rev": rev, "content": doc["content"], "label": f"step {i}"}).json()["rev"]
        versions = self.ana.get(f"/api/ask-docs/{doc['id']}").json()["versions"]
        self.assertEqual([v["n"] for v in versions], list(range(1, 62)))
        self.assertEqual([v["label"] for v in versions[1:]], [f"step {i}" for i in range(60)])


class WordConversion(unittest.TestCase):
    def test_round_trip_keeps_structure(self) -> None:
        doc = ld.from_markdown(MEMO)
        back = ld.from_docx(ld.to_docx(doc))
        self.assertEqual(ld.to_markdown(back["content"]), ld.to_markdown(doc))
        self.assertEqual(back["notes"], [])

    def test_what_the_editor_does_not_carry_is_named(self) -> None:
        data = ld.to_docx(ld.from_markdown("# Title\n\nBody\n"))
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w") as dst:
            for item in src.infolist():
                body = src.read(item)
                if item.filename == "word/document.xml":
                    body = body.replace(b"<w:body>", b'<w:body><w:p><w:r><w:drawing><c:chart xmlns:c="'
                                        b'http://schemas.openxmlformats.org/drawingml/2006/chart"/></w:drawing></w:r></w:p>')
                    body = body.replace(b'w:w="12240" w:h="15840"', b'w:w="11906" w:h="16838"')
                if item.filename == "word/_rels/document.xml.rels":
                    body = body.replace(b"</Relationships>", b'<Relationship Id="rIdH" Type="http://schemas.'
                                        b'openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/></Relationships>')
                dst.writestr(item, body)
            dst.writestr("word/header1.xml", '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                                             "<w:p><w:r><w:t>Company header</w:t></w:r></w:p></w:hdr>")
        notes = {n["kind"]: n["count"] for n in ld.from_docx(buf.getvalue())["notes"]}
        self.assertEqual(notes, {"chart": 1, "header": 1, "section": 1})

    def test_hostile_files_are_refused(self) -> None:
        with self.assertRaises(ld.DocRefused) as e:
            ld.from_docx(b"not a zip")
        self.assertEqual(e.exception.code, "not_a_word_file")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("word/document.xml", '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')
        with self.assertRaises(ld.DocRefused) as e:
            ld.from_docx(buf.getvalue())
        self.assertEqual(e.exception.code, "unsafe_xml")


if __name__ == "__main__":
    unittest.main()
