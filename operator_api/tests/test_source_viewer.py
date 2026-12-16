"""The in-app source viewer (``/api/files/grid``, ``/api/files/pages``) and which
"Open in ..." links a reader is given (``source_links.LinkReader``).

* A Word file opens laid out as its document and a workbook as its sheets, only for a reader
  whose host opens the file.
* SharePoint, Business Central and calendar links are given only where they open for the
  reader; anything else says why and opens here.

SYNTHETIC files and stores. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from operator_api import source_links, source_viewer
from operator_api.mock import MockBackend
from operator_api.tests.test_file_finder import ALICE, BOB, client_for


def make_xlsx() -> bytes:
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg = "http://schemas.openxmlformats.org/package/2006/relationships"

    def sheet(rows: list[list[str]]) -> str:
        cells = "".join(
            f"<row r='{r}'>" + "".join(f"<c r='{chr(65 + c)}{r}' t='inlineStr'><is><t>{v}</t></is></c>"
                                      for c, v in enumerate(vals)) + "</row>"
            for r, vals in enumerate(rows, 1))
        return f"<worksheet xmlns='{main}'><sheetData>{cells}</sheetData></worksheet>"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types xmlns='http://schemas.openxmlformats.org/package/2006/content-types'/>")
        z.writestr("xl/workbook.xml",
                   f"<workbook xmlns='{main}' xmlns:r='{rel}'><sheets>"
                   "<sheet name='Lots' sheetId='1' r:id='rId1'/><sheet name='Totals' sheetId='2' r:id='rId2'/>"
                   "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   f"<Relationships xmlns='{pkg}'>"
                   "<Relationship Id='rId1' Type='x' Target='worksheets/sheet1.xml'/>"
                   "<Relationship Id='rId2' Type='x' Target='worksheets/sheet2.xml'/></Relationships>")
        z.writestr("xl/worksheets/sheet1.xml",
                   sheet([["Lot", "Qty"], *[[f"L{i:03d}", str(i)] for i in range(1, 251)]]))
        z.writestr("xl/worksheets/sheet2.xml", sheet([["Total", "31375"]]))
    return buf.getvalue()


class FileViewer(unittest.TestCase):
    """A mail attachment or SharePoint file in the file viewer (``/api/files/grid``,
    ``/api/files/pages``): read and drawn in the build sandbox, only for a reader whose door
    opens it (the source viewer's ``_kept``)."""

    def setUp(self) -> None:
        from operator_api.tests.test_file_viewer import SANDBOX
        if not SANDBOX:
            self.skipTest("the build sandbox is not here")
        self.backend = b = MockBackend()
        self.clients: dict = {}
        self.files = {"sharepoint://drive/item1@%22v1%22": ("Lots.xlsx", make_xlsx())}

        def attachment(reader, handle):
            got = self.files.get(handle) if reader.session.subject_oid == ALICE[1] else None
            return (got[0], got[1], None) if got else None
        b._pw_mail_attachment = attachment
        b._pw_doc_bytes = lambda reader, h: self.files.get(h) if reader.session.subject_oid == ALICE[1] else None
        b._pw_doc_text = lambda reader, h: None
        source_viewer._KEPT.clear()
        self.addCleanup(source_viewer._KEPT.clear)

    def get(self, who, path, **params):
        if who not in self.clients:
            self.clients[who] = client_for(self.backend, who)
        return self.clients[who].get(path, params=params)

    def test_a_workbook_is_laid_out_only_for_a_reader_who_may_open_it(self) -> None:
        handle = "sharepoint://drive/item1@%22v1%22"
        book = self.get(ALICE, "/api/files/grid", handle=handle)
        self.assertEqual(book.status_code, 200, book.text)
        self.assertEqual([s["name"] for s in book.json()["sheets"]], ["Lots", "Totals"])
        lots = book.json()["sheets"][0]
        self.assertIsNone(lots["more_from"])   # every row of the sheet, none cut
        self.assertEqual(lots["filled_rows"], 251)
        refused = self.get(BOB, "/api/files/grid", handle=handle)
        self.assertEqual(refused.status_code, 404)
        self.assertNotIn("Lot", refused.text)

    def test_a_pdf_opens_as_its_pages_drawn_only_for_a_reader_who_may_open_it(self) -> None:
        try:
            from pypdf import PdfWriter
        except ImportError:
            self.skipTest("pypdf not installed")
        writer, buf = PdfWriter(), io.BytesIO()
        for _ in range(3):
            writer.add_blank_page(width=612, height=792)
        writer.write(buf)
        handle = "graph-mail://box/m2#attachment=a2"
        self.files[handle] = ("COA lot 4471.pdf", buf.getvalue())
        got = self.get(ALICE, "/api/files/pages", handle=handle).json()
        self.assertEqual((got["kind"], got["pages"]), ("pdf", 3))
        page = self.get(ALICE, "/api/files/pages/3", handle=handle)
        self.assertEqual((page.status_code, page.headers["content-type"]), (200, "image/png"))
        self.assertEqual(self.get(ALICE, "/api/files/pages/4", handle=handle).status_code, 404)
        # another reader is never served the page Alice's read kept
        self.assertEqual(self.get(BOB, "/api/files/pages", handle=handle).status_code, 404)
        self.assertEqual(self.get(BOB, "/api/files/pages/1", handle=handle).status_code, 404)

    def test_the_old_host_side_previews_are_gone(self) -> None:
        # they unzipped and parsed attachments in the API process; the viewer reads in the sandbox
        # and the conversation read no screen called (removed 12-15) answers nothing
        for path in ("/api/files/preview", "/api/files/page", "/api/source/conversation"):
            with self.subTest(path=path):
                self.assertEqual(self.get(ALICE, path, handle="sharepoint://drive/item1@%22v1%22",
                                          page=1).status_code, 404)


class Links(unittest.TestCase):
    """Which links a reader gets: only where the system opens for them."""
    ME, ME_MAIL = "aaaaaaaa-0000-4000-8000-000000000001", "alice@plx.example"

    def store(self, root: Path) -> None:
        (root / "sharepoint-capture").mkdir(parents=True)
        with sqlite3.connect(root / "sharepoint-capture" / "capture.db") as c:
            c.execute("CREATE TABLE items (version_id INTEGER PRIMARY KEY, l1_handle TEXT, drive_id TEXT, "
                      "item_id TEXT, record TEXT, source_acl TEXT, superseded_at TEXT)")
            acls = {"direct": {"status": "read", "identities": ["sitegroup:4", f"i:0#.f|membership|{self.ME_MAIL}"]},
                    "group": {"status": "read", "identities": ["sitegroup:4", "group:ops-members"]},
                    "everyone": {"status": "read", "identities": ["c:0-.f|rolemanager|spo-grid-all-users/tenant"]},
                    "unread": {"status": "unreadable"}}
            for i, (name, acl) in enumerate(acls.items(), 1):
                c.execute("INSERT INTO items VALUES (?, ?, 'd', ?, ?, ?, NULL)",
                          (i, f"sharepoint://d/{name}@e", name,
                           json.dumps({"original_url": f"https://t.sharepoint.com/{name}.pdf"}), json.dumps(acl)))

    def test_sharepoint_bc_and_calendar_links_only_where_they_open_for_the_reader(self) -> None:
        reader = lambda: source_links.LinkReader(mailboxes=frozenset({self.ME}),  # noqa: E731
                                                  identities=frozenset({self.ME_MAIL}))
        bc = "bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/purchaseOrders/0036c475@g"
        env = {"PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production"}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.store(state)
            items = [{"handle": f"sharepoint://d/{n}@e"} for n in ("direct", "group", "everyone", "unread")]
            items.append({"handle": bc, "number": "PO1001"})
            r = reader()
            got = source_links.resolve_external_links_batch(items, state_dir=state, environ=env, reader=r)
            self.assertEqual(sorted(got), ["sharepoint://d/direct@e", "sharepoint://d/everyone@e"])
            self.assertIn("through a group", source_links.no_link_reason("sharepoint://d/group@e", reader=r))
            self.assertIn("were not read", source_links.no_link_reason("sharepoint://d/unread@e", reader=r))
            self.assertIn("is not set up here", source_links.no_link_reason(bc, "BC", reader=r))
            # Business Central for a reader the setting names; not for one it does not
            listed = {**env, "PLX_BC_WEB_USERS": f"someone@plx.example, {self.ME_MAIL.upper()}"}
            self.assertEqual(source_links.resolve_external_links_batch(
                [items[-1]], state_dir=state, environ=listed, reader=reader())[bc][1],
                "Open in Business Central")
            other = source_links.LinkReader(mailboxes=frozenset({"x"}), identities=frozenset({"bob@plx.example"}))
            self.assertEqual(source_links.resolve_external_links_batch(
                [items[-1]], state_dir=state, environ=listed, reader=other), {})
            self.assertIn("no Business Central account", source_links.no_link_reason(bc, "BC", reader=other))
        # another person's calendar copy opens only in their Outlook: no link, said
        event = "calendar-event://bbbbbbbb-0000-4000-8000-000000000002/AAMkEvent@v"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "meetings-capture").mkdir()
            with sqlite3.connect(Path(tmp) / "meetings-capture" / "capture.db") as c:
                c.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, "
                          "payload TEXT, superseded_at TEXT)")
                c.execute("INSERT INTO versions VALUES (1, 'calendar_event', ?, ?, NULL)",
                          ("bbbbbbbb-0000-4000-8000-000000000002/AAMkEvent",
                           json.dumps({"row": {"web_link": "https://outlook.office365.com/owa/?itemid=AAMkEvent"}})))
            r = reader()
            self.assertEqual(source_links.resolve_external_links_batch(
                [{"handle": event}], state_dir=Path(tmp), reader=r), {})
            self.assertIn("another person's calendar", source_links.no_link_reason(event, reader=r))


if __name__ == "__main__":
    unittest.main()
