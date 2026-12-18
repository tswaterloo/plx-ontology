"""Every cited record opens in its original system, or shows the original document.

* Portal: a cited Portal row opens the Portal page that reads it, by the FileMaker id both
  Portal databases hold (the handle's key or the record field the config names); a table with
  no page, a row without that id, an unset base or a malformed handle gets no link and says why.
* Business Central: the web client card page in the record's own company (named from the
  books file by the company id in its handle), filtered to its number.
* Mission Control: where MC links its records (an approval on the Approvals screen with its
  task page and pull request beside it; tasks, projects, buckets on their pages); anything
  else gets no link. A URL a row carries is never a record's link.
* SharePoint: a list item opens on its list's display form, never its hidden _.000 file.
* A record's documents (``/api/files?carrying=``): the mail attachments whose text holds the
  record's own number, only those the reader's gate lets them open, one per file content, the
  ones that also name the other party first; a record the reader may not read finds nothing.

SYNTHETIC handles, rows and gate. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from urllib.parse import quote

from operator_api import ask_evidence, file_finder, source_links
from operator_api.tests.test_file_finder import ALICE, BOB, client_for
from operator_api.mock import MockBackend

PORTAL = {"PLX_PORTAL_WEB_URL": "https://portal.example"}
MY_COMPANY = "fbd2ba74-f148-f111-b476-7ced8db443c4"   # integrations/bc_company_books.json


def portal_handle(table: str, key: dict) -> str:
    return f"api://public.{table}/{quote(json.dumps(key, separators=(',', ':')), safe='')}@v1-1"


class PortalPages(unittest.TestCase):
    def link(self, handle: str, fields=None, env=PORTAL):
        return source_links.resolve_external_link(handle, fields=fields, environ=env)

    def test_a_portal_row_opens_the_page_that_reads_it_by_its_filemaker_id(self) -> None:
        fm_po = portal_handle("generated_purchase_order", {"id": 5708})
        self.assertEqual(self.link(fm_po), ("https://portal.example/mrp/purchase-orders/5708", "Open in Portal"))
        gold = portal_handle("app_purchase_order", {"id": "cmx517ocqfba399f2da"})
        # the gold row's own id is the staging database's: its FileMaker id is used
        self.assertEqual(self.link(gold, {"fm_generated_po_id": "5708"})[0],
                         "https://portal.example/mrp/purchase-orders/5708")
        self.assertEqual(self.link(portal_handle("order_entry", {"id": 151}))[0],
                         "https://portal.example/mrp/orders/151")
        self.assertEqual(self.link(portal_handle("app_sales_order", {"id": "fm-so-151"}),
                                   {"row.fm_id": 151})[0], "https://portal.example/mrp/orders/151")
        self.assertEqual(self.link(portal_handle("assembly_order", {"id": 10147}))[0],
                         "https://portal.example/mrp/assembly/10147")
        self.assertEqual(self.link(portal_handle("batch", {"id": 10829}))[0],
                         "https://portal.example/mrp/batching/10829")
        self.assertEqual(self.link(portal_handle("receipt_raw_material", {"id": 100}))[0],
                         "https://portal.example/mrp/receiving/raw/100")

    def test_no_shared_id_no_page_no_base_or_a_bad_handle_gets_no_link_and_says_why(self) -> None:
        gold = portal_handle("app_purchase_order", {"id": "cmx517ocqfba399f2da"})
        self.assertEqual(self.link(gold, {"po_number": "PO100608"}), (None, None))
        with unittest.mock.patch.dict("os.environ", PORTAL):
            self.assertIn("no id the live Portal shares", source_links.no_link_reason(gold, "Portal"))
            customer = portal_handle("app_customer", {"id": "fm-cust-1"})
            self.assertEqual(self.link(customer), (None, None))
            self.assertIn("no page of its own", source_links.no_link_reason(customer, "Portal"))
        self.assertEqual(self.link(portal_handle("batch", {"id": 10829}), env={}), (None, None))
        self.assertEqual(self.link(portal_handle("batch", {"id": 10829}),
                                   env={"PLX_PORTAL_WEB_URL": "http://portal.example"}), (None, None))
        for bad in ("api://public.batch/%7Bnot-json@v1", "api://public.batch/@v1",
                    "api://public.batch/%5B1%2C2%5D@v1", portal_handle("batch", {"id": True}),
                    portal_handle("batch", {"id": None}), portal_handle("batch", {"other": 1})):
            with self.subTest(bad=bad):
                self.assertEqual(self.link(bad), (None, None))
        # an id is one path segment, never a path
        url, _ = self.link(portal_handle("batch", {"id": "../../admin"}))
        self.assertEqual(url, "https://portal.example/mrp/batching/..%2F..%2Fadmin")
        # a Sage row is not a Portal row
        sage = "api://sage.oe_invoice_header/%7B%22invuniq%22%3A%221635099%22%7D@v1"
        self.assertEqual(self.link(sage), (None, None))
        self.assertIn("Sage 300 has no web page", source_links.no_link_reason(sage, "Sage"))


class BusinessCentralAndMissionControl(unittest.TestCase):
    def test_bc_opens_the_card_page_in_the_records_own_company(self) -> None:
        env = {"PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/tenant-x/Production"}
        h = f"bc://production/{MY_COMPANY}/purchaseOrders/0036c475@g"
        url, label = source_links.resolve_external_link(h, fields={"po_number": "PO100414"}, environ=env)
        self.assertEqual(label, "Open in Business Central")
        self.assertTrue(url.startswith("https://businesscentral.dynamics.com/tenant-x/Production?company=My%20Company"))
        self.assertIn("&page=50&filter='Purchase%20Header'.'No.'%20IS%20'PO100414'", url)
        # a company the books do not name: no link, never the base's own company
        other = "bc://production/00000000-0000-0000-0000-000000000000/purchaseOrders/x@g"
        self.assertEqual(source_links.resolve_external_link(other, fields={"po_number": "PO1"}, environ=env),
                         (None, None))

    def test_mc_records_open_where_mc_links_them_and_an_unknown_one_gets_none(self) -> None:
        """MC's own deep links (PLX_MC envelope.ts): an approval opens on the Approvals screen
        where it is decided, with its task page and its gate's pull request beside it; a task,
        project and bucket on their pages; a task event on its task's page; an id MC's page
        would send home, a malformed gate scope or a collection with no page gets nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "mc-capture"
            store.mkdir()
            db = sqlite3.connect(store / "capture.sqlite")
            db.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, path TEXT, payload TEXT, superseded_at TEXT)")
            for path, row in (
                    ("live/task_events/TASK-2774~1575531", {"task_id": "TASK-2774"}),
                    ("live/approvals/apg_1", {"task_id": "TASK-1567", "gate_scope": {
                        "repo": "acme/portal", "pr": 4592, "kind": "merge"}}),
                    ("live/approvals/apg_2", {"task_id": "not a task", "gate_scope": {
                        "repo": "acme/portal; rm", "pr": "4592"}})):
                db.execute("INSERT INTO versions (path, payload) VALUES (?, ?)",
                           (path, json.dumps({"row": row})))
            db.commit()
            db.close()
            also: dict = {}
            got = source_links.resolve_external_links_batch(
                [{"handle": "mc://live/task_events/TASK-2774~1575531@v1"},
                 {"handle": "mc://live/approvals/apg_1@v1"}, {"handle": "mc://live/approvals/apg_2@v1"},
                 {"handle": "mc://live/projects/PRJ-BC@v1"}, {"handle": "mc://live/buckets/BKT-7@v1"},
                 {"handle": "mc://live/buckets/b1@v1"}, {"handle": "mc://live/knowledge/k1@v1"},
                 {"handle": "mc://live/tasks/TASK-12@v1"}, {"handle": "mc://live/tasks/task-x@v1"}],
                state_dir=Path(tmp), environ={}, also=also)
        mc = "https://mc.plxcustomer.io"
        self.assertEqual(got["mc://live/task_events/TASK-2774~1575531@v1"], (f"{mc}/tasks/TASK-2774", "Open in Mission Control"))
        self.assertEqual(got["mc://live/approvals/apg_1@v1"], (f"{mc}/?screen=approvals&gate=apg_1", "Open in Mission Control"))
        self.assertEqual(also["mc://live/approvals/apg_1@v1"], [
            (f"{mc}/tasks/TASK-1567", "Open in Mission Control: TASK-1567"),
            ("https://github.com/acme/portal/pull/4592", "Open in GitHub: pull request #4592")])
        self.assertEqual(got["mc://live/approvals/apg_2@v1"][0], f"{mc}/?screen=approvals&gate=apg_2")
        self.assertNotIn("mc://live/approvals/apg_2@v1", also)   # no task id, a bad scope: nothing more
        self.assertEqual(got["mc://live/projects/PRJ-BC@v1"][0], f"{mc}/projects/PRJ-BC")
        self.assertEqual(got["mc://live/buckets/BKT-7@v1"][0], f"{mc}/buckets/BKT-7")
        self.assertEqual(got["mc://live/tasks/TASK-12@v1"][0], f"{mc}/tasks/TASK-12")
        for none in ("mc://live/buckets/b1@v1", "mc://live/knowledge/k1@v1", "mc://live/tasks/task-x@v1"):
            self.assertNotIn(none, got)
        self.assertIn("no page of its own", source_links.no_link_reason("mc://live/knowledge/k1@v1"))

    def test_a_url_a_row_carries_is_never_taken_for_the_records_link(self) -> None:
        """12-14: Portal search pages that rows carried showed as "Open in Portal" on Sage and
        BC records. A record's link is its system's own; a row's URL is not."""
        sage = "api://sage.oe_order_header/%7B%22orduniq%22%3A%228034305%22%7D@v1"
        row = {"external_url": "https://portal.example/mrp/sales-orders?q=OR1", "url": "https://x.example/"}
        self.assertEqual(source_links.resolve_external_link(sage, fields=row, environ=PORTAL), (None, None))
        po = portal_handle("generated_purchase_order", {"id": 5507})
        self.assertEqual(source_links.resolve_external_link(
            po, fields={"external_url": "https://portal.example/mrp/purchase-orders?q=PO5482"}, environ=PORTAL),
            ("https://portal.example/mrp/purchase-orders/5507", "Open in Portal"))

    def test_a_sharepoint_list_item_opens_on_its_lists_display_form(self) -> None:
        """Graph's list-item webUrl is its hidden <id>_.000 file, which a browser cannot open:
        the item opens on <list>/DispForm.aspx?ID=<id>, the list being the shortest folder
        its items sit in (an item in a sub-folder still opens on the list's form); a library
        file's own URL stands; an item whose list is not found gets none."""
        site = "petrasoap.sharepoint.com%2Cs1%2Cw1"
        base = "https://t.sharepoint.com/sites/RD/Lists/RD%20QUEUE"
        tasks = "https://t.sharepoint.com/sites/RD/Lists/Tasks"
        rows = [(f"{site}/L1/6", "6", f"{base}/6_.000"), (f"{site}/L1/9", "9", f"{base}/Sub/9_.000"),
                # every item in a sub-folder, none at the top: the list's address is not known
                (f"{site}/L4/1", "1", f"{tasks}/Planning/1_.000"), (f"{site}/L4/2", "2", f"{tasks}/Closure/2_.000"),
                (f"{site}/L2/3", "3", "https://t.sharepoint.com/sites/RD/Docs/a.docx"),
                (f"{site}/L3/4", "4", "https://t.sharepoint.com/sites/RD/Lists/X/5_.000")]
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "sharepoint-list-capture"
            store.mkdir()
            db = sqlite3.connect(store / "capture.db")
            db.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, "
                       "payload TEXT, superseded_at TEXT)")
            for path, ident, url in rows:
                db.execute("INSERT INTO versions (kind, path, payload) VALUES ('sharepoint_list', ?, ?)",
                           (path, json.dumps({"row": {"id": ident, "webUrl": url}})))
            db.commit()
            db.close()
            got = source_links.resolve_external_links_batch(
                [{"handle": f"sharepoint-list://{p}@v1"} for p, _, _ in rows], state_dir=Path(tmp))
        self.assertEqual(got[f"sharepoint-list://{site}/L1/6@v1"][0], f"{base}/DispForm.aspx?ID=6")
        self.assertEqual(got[f"sharepoint-list://{site}/L1/9@v1"][0], f"{base}/DispForm.aspx?ID=9")
        self.assertEqual(got[f"sharepoint-list://{site}/L2/3@v1"][0], "https://t.sharepoint.com/sites/RD/Docs/a.docx")
        # a _.000 file that is not the item's own id's: no page known, no link
        self.assertNotIn(f"sharepoint-list://{site}/L3/4@v1", got)
        self.assertNotIn(f"sharepoint-list://{site}/L4/1@v1", got)
        self.assertNotIn(f"sharepoint-list://{site}/L4/2@v1", got)


class GoneFromSource(unittest.TestCase):
    """12-16 measure: 3 of 59 Outlook calendar links did not open: recurring-meeting
    occurrences Outlook no longer holds, which the capture had marked missing from source
    since 12-07 while the resolver still linked them. An item the capture marks gone gets no
    link (it opens here as captured, said), in the calendar, Teams and list stores alike."""

    def test_an_item_its_source_no_longer_holds_gets_no_link(self) -> None:
        stores = {
            "meetings-capture": ("calendar_event", "calendar-event://", "web_link",
                                 "https://outlook.office365.com/owa/?itemid=AAMk{n}&exvsurl=1&path=/calendar/item"),
            "teams-capture": ("teams_chat", "teams-chat://", "original_url",
                              "https://teams.microsoft.com/l/message/19%3Aa%40thread.v2/{n}"),
            "sharepoint-list-capture": ("sharepoint_list", "sharepoint-list://", "webUrl",
                                        "https://t.sharepoint.com/sites/RD/Docs/{n}.docx"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            handles = {}
            for store, (kind, scheme, col, url) in stores.items():
                (Path(tmp) / store).mkdir()
                db = sqlite3.connect(Path(tmp) / store / "capture.db")
                db.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, "
                           "payload TEXT, superseded_at TEXT, missing_from_source_since TEXT)")
                for n, gone in ((1, None), (2, "2026-12-07T14:24:40Z")):
                    path = f"site/list/{n}" if kind == "sharepoint_list" else f"box/{n}"
                    db.execute("INSERT INTO versions (kind, path, payload, missing_from_source_since) "
                               "VALUES (?,?,?,?)", (kind, path, json.dumps({"row": {
                                   "id": str(n), col: url.format(n=n)}}), gone))
                    handles[(store, n)] = f"{scheme}{path}@v1"
                db.commit()
                db.close()
            got = source_links.resolve_external_links_batch(
                [{"handle": h} for h in handles.values()], state_dir=Path(tmp))
        for store in stores:
            self.assertIn(handles[(store, 1)], got, store)
            self.assertNotIn(handles[(store, 2)], got, store)
        self.assertIn("cancelled", source_links.no_link_reason(handles[("meetings-capture", 2)]))


INVOICE = "api://sage.oe_invoice_header/%7B%22invuniq%22%3A%221635099%22%7D@v1"
D1, D2, D3 = "a" * 64, "b" * 64, "c" * 64


def att(box: str, n: int, digest: str, name: str, at: str, sender: str, to: list[str]) -> tuple:
    h = f"graph-mail://{box}/m{n}@v#attachment=a{n}&sha256={digest}"
    return (file_finder.MAIL, h, name, "application/pdf", 1000 + n, at, box, digest,
            "Invoice 180109", sender, n, to)


class RecordDocuments(unittest.TestCase):
    def setUp(self) -> None:
        file_finder._KEPT.clear()
        b = self.backend = MockBackend()
        self.numbers = {ALICE[1]: {"number": "IN1000180109", "also": ["MALAKE01"], "as_of": "2026-12-02T15:05:57+00:00"}}
        self.asked: list[dict] = []
        self.rows: list[tuple] = []
        self.allowed: dict[str, set[str]] = {}

        def number(reader, record):
            self.assertEqual(record, INVOICE)
            return self.numbers.get(reader.session.subject_oid or "")

        def candidates(sql, params):
            if sql == file_finder.DAYS_SQL:
                return []
            self.assertEqual(sql, file_finder.CARRYING_SQL)
            self.asked.append(params)
            return list(self.rows)

        def gate(reader, handles):
            mine = self.allowed.get(reader.session.subject_oid or "", set())
            return [h for h in handles if h in mine], []
        b.document_number, b.file_candidates, b.file_gate = number, candidates, gate

    def docs(self, who, **params) -> dict:
        r = client_for(self.backend, who).get("/api/files", params={"carrying": INVOICE, **params})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_the_sent_pdf_first_only_what_the_reader_may_open_one_per_file(self) -> None:
        sent = att("maria", 1, D1, "Inv 180109.pdf", "2026-11-12T17:56:06+00:00",
                   "maria@petrasoap.com", ["lhardwick@mayfairclubs.com"])
        sent_copy = att("connie", 2, D1, "Inv 180109.pdf", "2026-11-12T17:56:06+00:00",
                        "maria@petrasoap.com", ["lhardwick@mayfairclubs.com"])
        reply = att("connie", 3, D2, "180109 - MAYF03.pdf", "2026-11-25T18:34:21+00:00",
                    "bwalfisz@mayfairclubs.com", ["connie@petrasoap.com"])
        private = att("vince", 4, D3, "Statement.pdf", "2026-11-30T10:00:00+00:00",
                      "x@petrasoap.com", ["y@example.com"])
        self.rows = [sent, sent_copy, reply, private]   # the candidates' order: also first, then earliest
        self.allowed[ALICE[1]] = {sent_copy[1], reply[1]}
        got = self.docs(ALICE)
        self.assertEqual(self.asked[-1], {"number": "IN1000180109", "also": ["MALAKE01"]})
        self.assertEqual([i["handle"] for i in got["items"]], [sent_copy[1], reply[1]])
        self.assertEqual(got["items"][0]["to"], ["lhardwick@mayfairclubs.com"])
        self.assertEqual(got["searched_for"], "IN1000180109")
        self.assertEqual(got["as_of"], "2026-12-02T15:05:57+00:00")
        self.assertEqual(got["total"], 2)
        self.assertNotIn("Statement.pdf", json.dumps(got))

    def test_a_record_the_reader_may_not_read_finds_nothing_and_inputs_fail_closed(self) -> None:
        self.rows = [att("maria", 1, D1, "Inv 180109.pdf", "2026-11-12T17:56:06+00:00", "m@p.com", [])]
        self.allowed[BOB[1]] = {self.rows[0][1]}
        got = self.docs(BOB)                      # BOB's door holds no such record
        self.assertEqual((got["items"], got["total"]), ([], 0))
        self.assertEqual(self.asked, [])          # nothing was looked for
        c = client_for(self.backend, ALICE)
        for params in ({"carrying": INVOICE, "q": "inv"}, {"carrying": INVOICE, "record": INVOICE},
                       {"carrying": " "}, {"carrying": INVOICE, "cursor": "x"}):
            with self.subTest(params=params):
                self.assertEqual(c.get("/api/files", params=params).status_code, 422)

    def test_cardinality_no_file_lost_or_repeated_across_pages(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(n=n):
                file_finder._KEPT.clear()
                self.rows = [att("maria", i, f"{i:064x}", f"Inv {i}.pdf", f"2026-11-{1 + i % 28:02d}T10:00:00+00:00",
                                 "m@p.com", ["c@x.com"]) for i in range(n)]
                self.allowed[ALICE[1]] = {r[1] for r in self.rows}
                seen, cursor = [], ""
                while True:
                    got = self.docs(ALICE, limit=25, **({"cursor": cursor} if cursor else {}))
                    seen += [i["handle"] for i in got["items"]]
                    if not got["more"]:
                        break
                    cursor = got["next"]
                self.assertEqual(seen, [r[1] for r in self.rows])   # every one, once, in order


def _mail_store(root: Path) -> None:
    store = root / "mail-capture"
    store.mkdir()
    db = sqlite3.connect(store / "capture.db")
    db.execute("CREATE TABLE mailboxes (mailbox_id TEXT PRIMARY KEY, upn TEXT)")
    db.execute("CREATE TABLE messages (version_id INTEGER PRIMARY KEY, l1_handle TEXT, mailbox_id TEXT, "
               "message_id TEXT, record TEXT, recorded_at TEXT, superseded_at TEXT)")
    db.execute("INSERT INTO mailboxes VALUES ('maria-box', 'maria@petrasoap.com')")
    db.execute("INSERT INTO messages (l1_handle, mailbox_id, message_id, record, recorded_at) VALUES "
               "('graph-mail://maria-box/M1@v1', 'maria-box', 'M1', ?, '2026-12-01T21:24:02+00:00')",
               (json.dumps({"web_link": "https://outlook.office365.com/owa/?ItemID=M1"}),))
    db.commit()
    db.close()


class WhatACardShows(unittest.TestCase):
    """The Chain of Custody cards: no safety envelope ever shown raw; a message in another
    person's mailbox opens as its captured copy, said whose and when, with no Outlook link."""

    def events(self, sender: object) -> list:
        envelope = lambda t: {"untrusted_text": t, "origin": {"citation": "graph-mail://maria-box/M1@v1"}}
        return [{"type": "tool_result", "name": "plx.open", "result": {
            "citation": "graph-mail://maria-box/M1@v1", "subject": envelope("Robertet to Concord"),
            "from": sender, "text": envelope("Keenan booked Stork Logistics for the Sidia load.")}}]

    def test_a_wrapped_value_never_renders_raw(self) -> None:
        envelope = {"untrusted_text": "vince@petrasoap.com", "origin": {"citation": "graph-mail://x/1@v"}}
        for sender in (envelope, {"address": envelope}, {"emailAddress": {"address": envelope}},
                       [{"name": envelope}], str(envelope), json.dumps(envelope)):
            with self.subTest(sender=str(sender)[:40]):
                got = ask_evidence.evidence_items(self.events(sender), answer_text="Stork Logistics",
                                                  answer=ask_evidence.Answered("", "Stork Logistics"))
                self.assertEqual(got[0]["who"], "vince@petrasoap.com")
                self.assertEqual(got[0]["title"], "Robertet to Concord")
                self.assertNotIn("untrusted_text", json.dumps(got))
                self.assertNotIn("origin", json.dumps(got))
        # a plain string holding braces is left as written
        self.assertEqual(ask_evidence.display_text("{draft} v2"), "{draft} v2")

    def test_another_mailboxs_message_opens_as_its_captured_copy_never_a_dead_outlook_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _mail_store(Path(tmp))
            vince = source_links.LinkReader(mailboxes=frozenset({"vince-box"}))
            got = ask_evidence.evidence_items(self.events("maria@petrasoap.com"), state_dir=Path(tmp),
                                              answer_text="Stork Logistics", reader=vince,
                                              answer=ask_evidence.Answered("", "Stork Logistics"))
            self.assertIsNone(got[0]["external_url"])
            self.assertEqual(got[0]["no_link"], "Copy from maria@petrasoap.com's Outlook, captured 1 Dec 2026; "
                                                "not in your mailbox. It opens here as captured.")
            self.assertTrue(got[0]["open_url"].startswith("/source?handle="))
            maria = source_links.LinkReader(mailboxes=frozenset({"maria-box"}))
            got = ask_evidence.evidence_items(self.events("maria@petrasoap.com"), state_dir=Path(tmp),
                                              answer_text="Stork Logistics", reader=maria,
                                              answer=ask_evidence.Answered("", "Stork Logistics"))
            self.assertEqual(got[0]["external_url"], "https://outlook.office365.com/owa/?ItemID=M1")
            self.assertIsNone(got[0]["no_link"])


if __name__ == "__main__":
    unittest.main()


class LinksAsTheyOpenNow(unittest.TestCase):
    """Needs you items carry where their record opens; a kept Ask answer's links are worked
    out again for whoever reads it (never the links kept when it ran)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        store = Path(self.tmp.name) / "mc-capture"
        store.mkdir()
        db = sqlite3.connect(store / "capture.sqlite")
        db.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, path TEXT, payload TEXT, superseded_at TEXT)")
        db.execute("INSERT INTO versions (path, payload) VALUES (?, ?)", ("live/approvals/apg_c0", json.dumps(
            {"row": {"task_id": "TASK-6801", "gate_scope": {"repo": "acme/portal", "pr": 4592}}})))
        db.commit()
        db.close()
        places = {"state_dir": Path(self.tmp.name), "portal_ids": None,
                  "link_reader": source_links.LinkReader(mailboxes=frozenset({"me-oid"}))}
        patcher = unittest.mock.patch("operator_api.simple_ask._payload_places", return_value=places)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_needs_you_item_gets_its_records_own_places_and_nothing_guessed(self) -> None:
        from operator_api import models as m, needs_you

        class Pool:   # ontology.object_versions: the object's current row
            def connection(self):
                return self

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params):
                assert "ontology.object_versions" in sql and "superseded_at IS NULL" in sql
                self.rows = [(o, {"MCApproval:x": "mc://live/approvals/apg_c0@v1",
                                  "Email:y": "graph-mail://someone-else/m1@v1"}[o])
                             for o in params[0] if o in ("MCApproval:x", "Email:y")]
                return self

            def fetchall(self):
                return self.rows

            def rollback(self):
                pass

        def item(i, oid):
            return m.HomeNeedItem(id=f"event:{i}", kind="task", source="system", source_label="Workbench",
                                  title="Sign the new head of PR #4592", line="", action="do",
                                  action_label="Now", href="/object/x", object_id=oid, links=[], rank=i)
        with unittest.mock.patch("operator_api.assist_routes._pool", return_value=Pool()):
            got = needs_you.with_record_links(object(), object(), [
                item(1, "MCApproval:x"), item(2, "Email:y"), item(3, None)])
        self.assertEqual([(lk.label, lk.href) for lk in got[0].links], [
            ("Open in Mission Control", "https://mc.plxcustomer.io/?screen=approvals&gate=apg_c0"),
            ("Open in Mission Control: TASK-6801", "https://mc.plxcustomer.io/tasks/TASK-6801"),
            ("Open in GitHub: pull request #4592", "https://github.com/acme/portal/pull/4592")])
        self.assertEqual(got[1].links, [])   # another person's mailbox: Outlook would not open it
        self.assertEqual(got[2].links, [])

    def test_a_kept_answers_links_are_the_readers_now_not_as_kept(self) -> None:
        kept = [{"handle": "mc://live/approvals/apg_c0@v1", "system": "MC", "external_url": None,
                 "external_label": None, "no_link": "Mission Control has a page for tasks only; this opens here.",
                 "opens_copy": True, "copy_label": "Opens copy"},
                {"handle": "api://sage.oe_order_header/%7B%22orduniq%22%3A%221%22%7D@v1", "system": "Sage",
                 "external_url": "https://portal.example/mrp/sales-orders?q=OR1", "external_label": "Open in Portal",
                 "no_link": None, "opens_copy": False, "copy_label": None},
                {"handle": "graph-mail://someone-else/m1@v1", "system": "Email",
                 "external_url": "https://outlook.office365.com/owa/?ItemID=x", "external_label": "Open in Outlook",
                 "no_link": None, "opens_copy": False, "copy_label": None},
                {"handle": "api://sage.oe_invoice_header/x@v1", "system": "Sage", "external_url": None,
                 "no_link": ask_evidence.LIVE_COPY_NO_LINK}]
        ask_evidence.relink(object(), object(), [kept])
        self.assertEqual(kept[0]["external_url"], "https://mc.plxcustomer.io/?screen=approvals&gate=apg_c0")
        self.assertFalse(kept[0]["opens_copy"])
        for gone in kept[1:3]:   # a search page on a Sage record, another mailbox's message
            self.assertIsNone(gone["external_url"])
            self.assertTrue(gone["opens_copy"] and gone["no_link"])
        self.assertEqual(kept[3]["no_link"], ask_evidence.LIVE_COPY_NO_LINK)
