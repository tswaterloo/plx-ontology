"""The in-app source viewer (``/api/source/conversation``, ``/api/files/grid``, ``/api/files/pages``) and which
"Open in ..." links a reader is given (``source_links.LinkReader``).

* A reader permitted to read another person's mailbox opens that person's email with its
  whole conversation in order: every mailbox's copy of each message folded to one (their own
  copy where they hold one), threads joined by a shared Message-ID, and never a message from
  a mailbox their door does not admit. A forbidden email is not found and nothing around it
  is read; a missing door is said (503), never an empty conversation.
* A Teams message opens in its chat, paged earlier and later until every message of the
  chat is reached once, in order, for chats of 1, 10 and 60 messages.
* A Word file opens laid out as its document and a workbook as its sheets, only for a reader
  whose host opens the file.
* SharePoint, Business Central and calendar links are given only where they open for the
  reader; anything else says why and opens here.

SYNTHETIC rows, mailboxes, files and stores; the door is a scratch Postgres view admitting a
reader's mailboxes. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operating.tests import pg_testdb
from operator_api import source_links, source_viewer
from operator_api import models as m
from operator_api.errors import RecordNotFound
from operator_api.mock import MockBackend
from operator_api.tests.test_file_finder import ALICE, BOB, client_for

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

S = "viewer_fixture"
T0 = datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc)
MINE, THEIRS, OTHER, HIDDEN = "box-alice", "box-ross", "box-jesse", "box-partner"
# message id, mailbox, thread (the mailbox's own conversation id), minutes after T0, sender
MAIL = [
    ("m1", MINE, "ta", 0, "buyer@customer.example"), ("m1", THEIRS, "tr", 0, "buyer@customer.example"),
    ("m2", THEIRS, "tr", 30, "ross@plx.example"),
    ("m3", THEIRS, "tr", 60, "buyer@customer.example"), ("m3", OTHER, "tj", 60, "buyer@customer.example"),
    ("m4", OTHER, "tj", 90, "jesse@plx.example"),     # only in Jesse's copy of the thread
    ("m5", HIDDEN, "th", 45, "partner@plx.example"), ("m3", HIDDEN, "th", 60, "buyer@customer.example"),
    ("m6", HIDDEN, "th", 50, "partner@plx.example"),  # reached only through a mailbox not admitted
    ("z1", THEIRS, "tz", 10, "news@vendor.example"),  # another conversation of the same mailbox
]


def mail_handle(box: str, msg: str) -> str:
    return f"graph-mail://{box}/{msg}@ck1"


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


@unittest.skipIf(psycopg is None, "psycopg not installed")
class Conversations(unittest.TestCase):
    """The routes over a scratch Postgres door: the reader's view admits their mailboxes only."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.db, cls.dsn = pg_testdb.create_db()
        with psycopg.connect(cls.dsn) as pg:
            pg.execute(f"CREATE SCHEMA {S}")
            pg.execute(f"CREATE TABLE {S}.email_rows (handle text, thread text, message_id text, "
                       "mailbox text, sent_at timestamptz, received_at timestamptz, sender text, "
                       "to_addresses text[], cc_addresses text[], subject text, said text, attachments int)")
            for msg, box, thread, minutes, sender in MAIL:
                at = T0 + timedelta(minutes=minutes)
                pg.execute(f"INSERT INTO {S}.email_rows VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                           (mail_handle(box, msg), thread, msg, box, at, at, sender,
                            ["sales@plx.example"], [], f"Re: lot 4471 ({msg})", f"text of {msg}", 0))
            # the guarded view: a row only of a mailbox the reader's door admits
            pg.execute(f"CREATE VIEW {S}.emails AS SELECT * FROM {S}.email_rows WHERE mailbox = "
                       "ANY(string_to_array(current_setting('plx.reader_boxes', true), ','))")
            pg.execute(f"CREATE TABLE {S}.teams_rows (handle text, chat text, created_at timestamptz, "
                       "author text, sender text, said text, message_type text, chat_topic text, "
                       "chat_type text, subject text, member text)")
            pg.execute(f"CREATE VIEW {S}.teams_messages AS SELECT * FROM {S}.teams_rows WHERE member = "
                       "ANY(string_to_array(current_setting('plx.reader_boxes', true), ','))")

    @classmethod
    def tearDownClass(cls) -> None:
        pg_testdb.drop_db(cls.db)

    def setUp(self) -> None:
        self.backend = b = MockBackend()
        self.opened: list[str] = []
        self.forbidden: set[str] = set()
        self.reads: list[dict] = []

        def source(reader, handle, text_offset, **_):
            if handle in self.forbidden:
                raise RecordNotFound("citation_unresolvable_for_actor")
            self.opened.append(handle)
            system = "Email" if handle.startswith("graph-mail://") else "Teams"
            return m.SourceView(handle=handle, system=system, label=system, kind="text", text="x")
        b.source = source
        b.doors = SimpleNamespace(get=lambda reader: (object(), self.dsn,
                                                      {"plx.reader_boxes": f"{MINE},{THEIRS},{OTHER}"}),
                                  decide=lambda reader: None)
        dsn, reads = self.dsn, self.reads

        def scoped(pg, door, work, seconds, **kw):
            reads.append(kw)
            with pg.transaction():
                for k, v in (kw.get("extra") or {}).items():
                    pg.execute("SELECT set_config(%s, %s, true)", (k, v))
                return work(pg)

        class Pool:
            @contextlib.contextmanager
            def connection(self):
                with psycopg.connect(dsn, autocommit=True) as conn:
                    yield conn
        for target, value in (("operating.ontology_tools_sql.scoped_read", scoped),
                              ("operating.page_reads.pool_for", lambda d: Pool()),
                              ("operating.pg.sql_views.person_schema", lambda s: S),
                              ("operator_api.card_evidence.link_reader",
                               lambda backend, reader: source_links.LinkReader(mailboxes=frozenset({MINE})))):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = client_for(b, ALICE)   # one sign-in per test

    def conversation(self, handle: str, cursor: str = ""):
        return self.client.get("/api/source/conversation", params={"handle": handle, "cursor": cursor})

    def test_a_reader_opens_another_persons_email_with_its_whole_conversation(self) -> None:
        cited = mail_handle(THEIRS, "m2")   # Ross's mailbox, not Alice's: her door admits it
        got = self.conversation(cited)
        self.assertEqual(got.status_code, 200, got.text)
        body = got.json()
        self.assertEqual(self.opened, [cited])   # opened through /api/source's own gates first
        self.assertEqual(self.reads[0]["person"], True)
        self.assertEqual(self.reads[0]["extra"], {"plx.reader_boxes": f"{MINE},{THEIRS},{OTHER}"})
        handles = [x["handle"] for x in body["messages"]]
        # one per message in time order; m1 as Alice's own copy; m4 reached through Jesse's
        # thread by the shared m3; m5 and m6 (a mailbox not admitted) and z1 never listed
        self.assertEqual(handles, [mail_handle(MINE, "m1"), cited, mail_handle(THEIRS, "m3"),
                                   mail_handle(OTHER, "m4")])
        self.assertEqual([x["cited"] for x in body["messages"]], [False, True, False, False])
        self.assertTrue(body["complete"])
        self.assertNotIn("partner@", got.text)

    def test_a_forbidden_email_is_not_found_and_nothing_around_it_is_read(self) -> None:
        cited = mail_handle(HIDDEN, "m5")
        self.forbidden.add(cited)
        got = self.conversation(cited)
        self.assertEqual(got.status_code, 404, got.text)
        self.assertEqual(self.reads, [])
        self.assertNotIn("m6", got.text)

    def test_no_door_is_said_never_an_empty_conversation(self) -> None:
        self.backend.doors = SimpleNamespace(get=lambda reader: None, decide_now=lambda reader: None,
                                             decide=lambda reader: None)
        got = self.conversation(mail_handle(THEIRS, "m2"))
        self.assertEqual((got.status_code, got.json()["error"]["code"]), (503, "viewer_unread"), got.text)

    def test_unknown_input_is_refused(self) -> None:
        for handle, cursor in (("sharepoint://d/i@1", ""), (mail_handle(THEIRS, "m2") + "#attachment=a", ""),
                               (mail_handle(THEIRS, "m2"), "later:2026-11-02T14:00:00+00:00|x"),
                               ("teams-chat://19%3Ac%40thread.v2/1@v", "sideways:x|y"),
                               ("teams-chat://19%3Ac%40thread.v2/1@v", "earlier:not-a-time|y")):
            with self.subTest(handle=handle, cursor=cursor):
                self.assertEqual(self.conversation(handle, cursor).status_code, 422)

    def test_a_teams_chat_pages_to_every_message_once_in_order(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(n=n), psycopg.connect(self.dsn, autocommit=True) as pg:
                chat = f"19:chat{n}@thread.v2"
                pg.execute(f"DELETE FROM {S}.teams_rows")
                rows = [(f"teams-chat://19%3Achat{n}%40thread.v2/{1000 + i}@v", chat,
                         T0 + timedelta(minutes=i // 2), f"Person {i % 3}", None, f"line {i}",
                         "message", "Lot 4471", "group", None, MINE) for i in range(n)]
                # another chat, and a message of this chat the door does not admit
                rows.append(("teams-chat://19%3Aother%40thread.v2/9@v", "19:other@thread.v2", T0,
                             "X", None, "elsewhere", "message", None, "group", None, MINE))
                rows.append((f"teams-chat://19%3Achat{n}%40thread.v2/9999@v", chat, T0, "Partner",
                             None, "not yours", "message", None, "group", None, HIDDEN))
                with pg.cursor() as cur:
                    cur.executemany(f"INSERT INTO {S}.teams_rows VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows)
                want = [r[0] for r in rows[:n]]
                cited = want[n // 2]
                first = self.conversation(cited).json()
                self.assertEqual([x["handle"] for x in first["messages"] if x["cited"]], [cited])
                seen = [x["handle"] for x in first["messages"]]
                body = first
                while body.get("earlier"):
                    body = self.conversation(cited, body["earlier"]).json()
                    seen = [x["handle"] for x in body["messages"]] + seen
                body = first
                while body.get("later"):
                    body = self.conversation(cited, body["later"]).json()
                    seen += [x["handle"] for x in body["messages"]]
                self.assertEqual(seen, want)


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
        for path in ("/api/files/preview", "/api/files/page"):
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
