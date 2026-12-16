"""Why and evidence on a card (``operator_api.card_evidence``) and the links behind it
(``operator_api.source_links``): what a person verifying a card or an answer is shown.

* A card's evidence is what its words stand on, most relied on first, each with a verbatim
  line; a cited source that shares nothing with the card is counted, never listed; one the
  reader may not open is counted, never named.
* A link opens the original only where it opens for this reader: Outlook through the reader's
  own copy of a message (another mailbox's link is dead), Mission Control on a task's page;
  everything else says why it has no link.
* A decision's choices carry their why, risk and the one recommendation, never guessed.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from operating import assist_plan
from operator_api import ask_evidence, card_evidence, models as m, source_links
from operator_api.errors import UserFacing
from operator_api.tests.test_ask_evidence_and_links import _make_capture_stores

ASKING = "Can you advise what date the shipments were picked up so I can prepare for their arrivals."
BOL = "graph-mail://mbx-1/MSG001@v1#attachment=a1&sha256=" + "b" * 64
CLAIMS = ["Lisa asks what date PO 8738 was picked up. The carrier's bill of lading for PO 8738 "
          "shows pickup on Nov 21; reply with that date."]


def _src(handle: str, title: str, text: str, **kw: object) -> dict:
    return {"handle": handle, "system": kw.pop("system", "Email"), "kind": "Email", "title": title,
            "who": None, "when": None, "text": text, "open_url": f"/source?handle={handle}",
            "external_url": kw.pop("external_url", None), "external_label": kw.pop("external_label", None)}


class RankTest(unittest.TestCase):
    def test_asking_message_first_then_by_dependence_unrelated_counted_not_listed(self) -> None:
        sources = [
            _src("graph-mail://a/1", "Lunch", "Pizza on Friday for the team?"),
            _src("graph-mail://a/2", "Re: DHS PO 8738", "Hi Oleg. Thank you Vince, " + ASKING),
            _src("sharepoint://d/bol", "Petra PO 8738 BOL.pdf",
                 "BILL OF LADING. Shipper: Petra Soap.\nPO 8738, 12 pallets.\nPickup date: Nov 21 2026.",
                 system="File"),
            _src("graph-mail://a/3", "Weekly status", "The shipments for the season are on track."),
        ]
        got, not_used, repeated = card_evidence.rank(CLAIMS + [ASKING], sources, basis=ASKING)
        self.assertEqual([g["handle"] for g in got], ["graph-mail://a/2", "sharepoint://d/bol"])
        self.assertEqual((not_used, repeated), (2, 0))
        self.assertEqual(got[0]["why"], "The message this card is about")
        # the line quoted is the source's own, the one that bears on the claim (the pickup date)
        self.assertEqual(got[1]["excerpt"], "Pickup date: Nov 21 2026.")
        self.assertIsNone(got[1]["why"], "a supporting source carries no word-overlap line")
        self.assertTrue(all(g["no_link"] for g in got), "no link known: each says why")

    def test_one_message_in_two_mailboxes_is_one_entry_the_openable_copy(self) -> None:
        theirs = _src("graph-mail://vince/m@1", "Re: DHS PO 8738", ASKING)
        mine = _src("graph-mail://oleg/m@1", "Re: DHS PO 8738", ASKING,
                    external_url="https://outlook.office365.com/owa/?ItemID=OLEG", external_label="Open in Outlook")
        got, not_used, repeated = card_evidence.rank(CLAIMS, [theirs, mine], basis=ASKING)
        self.assertEqual([g["handle"] for g in got], ["graph-mail://oleg/m@1"])
        self.assertEqual((not_used, repeated), (0, 1))

    def test_the_asking_message_is_the_earliest_holding_its_words_not_a_reply_quoting_it(self) -> None:
        reply = dict(_src("graph-mail://o/r@1", "RE: DHS PO 8738", "Noted, checking.\n> " + ASKING), when="2026-12-01T18:00:00Z")
        ask = dict(_src("graph-mail://o/a@1", "Re: DHS PO 8738", ASKING), when="2026-12-01T15:49:35Z")
        got, _, repeated = card_evidence.rank(CLAIMS, [reply, ask], basis=ASKING)
        self.assertEqual(got[0]["handle"], "graph-mail://o/a@1")
        self.assertEqual(repeated, 1)

    def test_quote_is_verbatim_and_bounded(self) -> None:
        text = ("x " * 300) + "The truck for PO 8738 was picked up on Nov 21. " + ("y " * 300)
        quote, shown, score = card_evidence._quote(text, {"8738": 3.0})
        self.assertIn("PO 8738 was picked up on Nov 21", quote)
        self.assertLessEqual(len(quote), card_evidence.QUOTE_CHARS)
        self.assertGreater(score, 0)

    def test_different_po_number_email_rejected_even_when_sharing_generic_words(self) -> None:
        claims = ["Chase Spacekraft on PO 100481: their confirmed delivery date 19 Nov 2026 has passed"]
        sources = [
            {"handle": "graph-mail://ross/m1@v1", "system": "Outlook", "kind": "Email",
             "title": "RE: PO#5553 (order confirmation)",
             "text": "Our production department confirmed we can meet your requested delivery date for PO#5553."},
            {"handle": "graph-mail://ross/m2@v1", "system": "Outlook", "kind": "Email",
             "title": "RE: PO 100481 Spacekraft schedule",
             "text": "Spacekraft confirmed PO 100481 will ship after 19 Nov 2026."},
        ]
        got, not_used, _ = card_evidence.rank(claims, sources)
        self.assertEqual([g["handle"] for g in got], ["graph-mail://ross/m2@v1"])
        self.assertEqual(not_used, 1)


class LinkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        _make_capture_stores(self.state)
        with sqlite3.connect(self.state / "mail-capture" / "capture.db") as c:
            c.execute("INSERT INTO messages VALUES (2, ?, ?, ?, ?, NULL)",
                      ("graph-mail://vince/MSG001V@v1", "vince", "MSG001V",
                       json.dumps({"original_url": "https://outlook.office365.com/owa/?ItemID=VINCECOPY"})))
            c.execute("CREATE TABLE attachments (message_handle TEXT, attachment_id TEXT, l1_handle TEXT, "
                      "mailbox_id TEXT, metadata TEXT)")
            c.execute("INSERT INTO attachments VALUES (?, 'a1', ?, 'mbx-1', ?)",
                      ("graph-mail://mbx-1/MSG001@v1", BOL, json.dumps({"name": "261119-PO8738-BOL-O-458.pdf"})))
        (self.state / "mc-capture").mkdir()
        with sqlite3.connect(self.state / "mc-capture" / "capture.sqlite") as c:
            c.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, "
                      "payload TEXT, superseded_at TEXT)")
            c.execute("INSERT INTO versions VALUES (1, 'mission_control', 'live/approvals/apg_1', ?, NULL)",
                      (json.dumps({"row": {"task_id": "TASK-6250"}}),))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_mail_opens_only_through_the_readers_own_copy(self) -> None:
        h = "graph-mail://mbx-1/MSG001@v1"      # a copy in mailbox mbx-1
        own = source_links.LinkReader(mailboxes=frozenset({"mbx-1"}))
        self.assertIn(h, source_links.resolve_external_links_batch([{"handle": h}], state_dir=self.state, reader=own))
        # the stored link on the item's own fields is that mailbox's too: never used for another reader
        other = source_links.LinkReader(mailboxes=frozenset({"vince"}))
        got = source_links.resolve_external_links_batch(
            [{"handle": h, "fields": {"original_url": "https://outlook.office365.com/owa/?ItemID=MSG001"}}],
            state_dir=self.state, reader=other)
        self.assertNotIn(h, got)
        self.assertIn("another person's mailbox", source_links.no_link_reason(h, "Email", reader=other))
        # the reader's own copy of the same message opens instead
        copies = source_links.LinkReader(mailboxes=frozenset({"vince"}),
                                         find_copies=lambda hs, boxes: {h: "graph-mail://vince/MSG001V@v1"})
        got = source_links.resolve_external_links_batch([{"handle": h}], state_dir=self.state, reader=copies)
        self.assertEqual(got[h], ("https://outlook.office365.com/owa/?ItemID=VINCECOPY", "Open in Outlook"))
        # a finder that fails (or returns another mailbox's copy) gives no link, never a dead one
        broken = source_links.LinkReader(mailboxes=frozenset({"vince"}),
                                         find_copies=lambda hs, boxes: (_ for _ in ()).throw(RuntimeError()))
        self.assertNotIn(h, source_links.resolve_external_links_batch([{"handle": h}], state_dir=self.state, reader=broken))
        wrong = source_links.LinkReader(mailboxes=frozenset({"vince"}),
                                        find_copies=lambda hs, boxes: {h: "graph-mail://mbx-1/MSG001@v1"})
        self.assertNotIn(h, source_links.resolve_external_links_batch([{"handle": h}], state_dir=self.state, reader=wrong))

    def test_mission_control_links_only_pages_it_has(self) -> None:
        task, approval, project = ("mc://live/tasks/TASK-5277", "mc://live/approvals/apg_1",
                                   "mc://live/projects/PRJ-PORTAL-GOLIVE")
        got = source_links.resolve_external_links_batch(
            [{"handle": task}, {"handle": approval}, {"handle": project}], state_dir=self.state, environ={})
        self.assertEqual(got[task], ("https://mc.plxcustomer.io/tasks/TASK-5277", "Open in Mission Control"))
        # an approval opens on the Approvals screen (MC's own gate link), a project on its page
        self.assertEqual(got[approval][0], "https://mc.plxcustomer.io/?screen=approvals&gate=apg_1")
        self.assertEqual(got[project][0], "https://mc.plxcustomer.io/projects/PRJ-PORTAL-GOLIVE")
        self.assertIn("no page of its own", source_links.no_link_reason("mc://live/knowledge/k1", "MC"))

    def test_ask_evidence_links_through_the_reader_and_ranks_what_the_answer_names(self) -> None:
        mail_h = "graph-mail://mbx-1/MSG001@v1"
        events = [
            {"type": "tool_result", "name": "plx.open", "result": {
                "citation": "graph-mail://mbx-9/OTHER@v1", "subject": "Weekly status",
                "text": "Nothing about it here."}},
            {"type": "tool_result", "name": "plx.open", "result": {
                "citation": mail_h, "subject": "Re: DHS PO 8738",
                "text": "Greetings.\nPO 8738 was picked up on Nov 21 by the carrier."}},
        ]
        events.append({"type": "tool_result", "name": "plx.search", "result": {"documents": [{"citation": BOL}]}})
        # the same message saved in another mailbox: one item, its copies said
        events.append({"type": "tool_result", "name": "plx.open", "result": {
            "citation": "graph-mail://mbx-2/MSG001@v1", "subject": "Re: DHS PO 8738",
            "text": "Greetings.\nPO 8738 was picked up on Nov 21 by the carrier."}})
        answer = "PO 8738 was picked up on Nov 21 (Re: DHS PO 8738; 261119-PO8738-BOL-O-458.pdf)."
        stranger = source_links.LinkReader(mailboxes=frozenset({"someone-else"}))
        got = ask_evidence.evidence_items(events, state_dir=self.state, answer_text=answer,
                                          answer=ask_evidence.Answered("", answer), reader=stranger)
        self.assertEqual(got[0]["handle"], mail_h)
        self.assertEqual(got[0]["why"], "Named in the answer; the same passage is in 1 other copy")
        self.assertNotIn("graph-mail://mbx-2/MSG001@v1", [g["handle"] for g in got])
        self.assertIn("picked up on Nov 21", got[0]["excerpt"])
        self.assertIsNone(got[0]["external_url"])
        self.assertIn("another person's mailbox", got[0]["no_link"])
        # an attachment the answer names is listed by its own file name, never "Email attachment"
        self.assertIn("261119-PO8738-BOL-O-458.pdf", [g["title"] for g in got])
        # a mail whose subject is one plain word of the answer is not named by it
        self.assertFalse(ask_evidence.Answered("", "The revised rate is 4.65.").stands_on(
            {"handle": "graph-mail://mbx-9/X@1", "title": "Revised"}))
        owner = source_links.LinkReader(mailboxes=frozenset({"mbx-1"}))
        got = ask_evidence.evidence_items(events, state_dir=self.state, answer_text=answer,
                                          answer=ask_evidence.Answered("", answer), reader=owner)
        self.assertEqual(got[0]["external_label"], "Open in Outlook")


class QueryRowsTest(unittest.TestCase):
    """12-02 quality watch: of 22 Ask answers only 4 had every source open; 37 rows linked to
    a search page (/records?q=) the API cannot open, 11 query results had no link at all."""

    def _events(self) -> list:
        return [{"type": "tool_result", "name": "plx.sql", "args": {"sql": "select ..."}, "result": {
            "result": "sql://fbe091a6158a0c79f1af", "views": ["sales_orders"],
            "scope": "sales_orders where customer = 'North Co'; 2 rows",
            "columns": ["so_number", "customer", "total", "currency"],
            "rows": [{"cite": "sql://fbe091a6158a0c79f1af#row=0", "cells": ["PO-00197", "North Co", "54000.00", "USD"]},
                     {"cite": "sql://fbe091a6158a0c79f1af#row=1", "cells": ["PO-00198", "North Co", "100.00", "USD"]}]}}]

    def test_a_row_opens_its_record_or_shows_itself_never_a_search_page(self) -> None:
        answer = "North Co owes 54,000.00 USD on PO-00197."
        seen = []

        # a number is no identity across systems: PO-00198 is held only by another party's record
        held = {("PO-00197", "North Co"): ["portal://sales_orders/so-197@v1"],
                ("PO-00198", "South Ltd"): ["api://sage.oe_order_header/south-198@v1"]}

        def find(view, col, num, party=None):
            seen.append((view, col, num, party))
            return [h for (n, p), hs in held.items() for h in hs
                    if n == num and (party is None or p == party)]
        both = "North Co owes 54,000.00 USD on PO-00197 and 100.00 USD on PO-00198."
        got = ask_evidence.evidence_items(self._events(), answer_text=both,
                                          answer=ask_evidence.Answered("", both), find_rows=find)
        row = next(g for g in got if g["handle"] == "portal://sales_orders/so-197@v1")
        self.assertTrue(row["open_url"].startswith("/source?handle="))
        self.assertIn(("sales_orders", "so_number", "PO-00197", "North Co"), seen)
        # the badge is the found record's own system, not the view's default (Sage)
        self.assertEqual(row["system"], "Portal")
        # North Co's PO-00198 row never opens South Ltd's record; it stays the row as read
        other = next(g for g in got if "PO-00198" in g["handle"])
        self.assertEqual(other["handle"],
                         ask_evidence.row_handle("sales_orders", "PO-00198", "North Co"))
        self.assertIsNone(other["open_url"])
        self.assertIsNone(ask_evidence.row_record(find, other["handle"]))
        self.assertFalse(any((g["open_url"] or "").startswith("/records?q=") for g in got))
        # unresolved (no finder): no link, and the row as read is shown
        got = ask_evidence.evidence_items(self._events(), answer_text=answer,
                                          answer=ask_evidence.Answered("", answer))
        row = next(g for g in got if g["handle"].startswith("record://"))
        self.assertIsNone(row["open_url"])
        # the row in words: no column names, no repeat of the title's number and party
        self.assertEqual(row["excerpt"], "Total 54000.00 · Currency USD")
        self.assertTrue(row["no_link"])

    def test_one_record_read_as_header_and_lines_is_one_card_in_words(self) -> None:
        """12-09 walk: PO5483 was listed twice (its header row and its line row) with
        "po_number: ... verdict: late" dumps."""
        def result(rid, view, columns, cells):
            return {"type": "tool_result", "name": "plx.sql", "args": {"sql": "select ..."},
                    "result": {"result": rid, "views": [view], "columns": columns, "rows": [
                        {"cite": f"{rid}#row=0", "cells": cells}]}}
        events = [
            result("sql://aaaaaaaaaaaaaaaaaaa1", "purchase_orders",
                   ["po_number", "supplier", "promised_date", "verdict", "total",
                    "total_currency"],
                   ["PO-5483", "Azelis", "2026-11-27", "late", "9006.67", "CAD"]),
            result("sql://aaaaaaaaaaaaaaaaaaa2", "purchase_order_lines",
                   ["po_number", "supplier", "item_code", "received_quantity"],
                   ["PO-5483", "Azelis", "R-0869", "1"])]
        answer = "PO-5483 from Azelis is late."

        def find(view, col, num, party=None):
            return ["api://public.app_purchase_order/po-5483@v1"] if num == "PO-5483" else []
        got = ask_evidence.evidence_items(events, answer_text=answer,
                                          answer=ask_evidence.Answered("", answer),
                                          find_rows=find)
        cards = [g for g in got if "po-5483" in g["handle"]]
        self.assertEqual(len(cards), 1, got)
        self.assertEqual(cards[0]["excerpt"],
                         "Promised date 27 Nov 2026 · Verdict late · Total 9006.67 CAD; "
                         "Item code R-0869 · Received quantity 1")

    def test_a_query_result_shows_what_it_covers(self) -> None:
        ev = [{"type": "tool_result", "name": "plx.sql", "args": {"sql": "select ..."}, "result": {
            "result": "sql://aaaaaaaaaaaaaaaaaaaa", "views": ["sales_invoices"],
            "scope": "sales_invoices where invoice_date in Nov 2026; 1 row",
            "columns": ["total", "currency"],
            "rows": [{"cite": "sql://aaaaaaaaaaaaaaaaaaaa#row=0", "cells": ["316000.00", "CAD"]}]}}]
        got = ask_evidence.evidence_items(ev, answer_text="Revenue was 316,000.00 CAD.",
                                          answer=ask_evidence.Answered("{{sum(sql://aaaaaaaaaaaaaaaaaaaa.total, CAD)}}", "Revenue was 316,000.00 CAD."))
        self.assertEqual(len(got), 1)
        self.assertIn("Nov 2026", got[0]["excerpt"])
        self.assertIn("Total 316000.00", got[0]["excerpt"])
        # it opens as how it was worked out (``ask_queries``), never a dead end
        self.assertEqual(got[0]["open_url"], "/source?handle=sql%3A%2F%2Faaaaaaaaaaaaaaaaaaaa")
        self.assertIn("it opens here", got[0]["no_link"])
        # our calculation is shown as one, never as a record of a system (12-04 QC answer: 13 of
        # 22 cited items were calculations titled like FileMaker lots and receipts)
        self.assertEqual(got[0]["kind"], "Calculation")
        self.assertEqual(got[0]["title"], "Computed from sales invoices (1 row)")

    def test_identifiers_are_never_passed_unchecked(self) -> None:
        items = [{"handle": "record://x/1", "_view": "sales_orders; drop", "_num_col": "so_number", "_number": "1"}]
        self.assertEqual(ask_evidence.resolve_rows(items, lambda *a: ["a://1"]), 0)


class _Backend:
    """The parts of the app backend ``for_item`` reads: the reader's list and ``source``."""

    def __init__(self, listed: list, readable: dict, state: Path) -> None:
        self._listed, self._readable, self._state = listed, readable, state

    def _prepared_read(self, reader: object) -> m.AutopilotDrafts:
        return m.AutopilotDrafts(items=self._listed, never_senders=[])

    def _apa_state(self) -> Path:
        return self._state

    def source(self, reader: object, handle: str, offset: int) -> m.SourceView:
        if handle not in self._readable:
            raise UserFacing("not_found", "Not found.", 404)
        title, text = self._readable[handle]
        return m.SourceView(handle=handle, system="Email", label="Email", kind="text", title=title, text=text)


class ForItemTest(unittest.TestCase):
    def test_only_a_listed_card_and_only_sources_the_reader_opens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "autopilot").mkdir()
            cites = ["graph-mail://r/ask@1", "graph-mail://r/secret@1", "graph-mail://r/bol@1"]
            with sqlite3.connect(state / "autopilot" / "autopilot.sqlite") as c:
                c.execute("CREATE TABLE items (item_id TEXT, citations TEXT)")
                c.execute("INSERT INTO items VALUES ('ap_1', ?)", (json.dumps(cites),))
                c.execute("INSERT INTO items VALUES ('ap_2', ?)", (json.dumps(cites),))
            item = m.AutopilotPrepared(item_id="ap_1", sender="Lisa", channel="mail", subject="Re: DHS PO 8738",
                                       message=ASKING, kind="your_call", ask="What date was PO 8738 picked up?",
                                       created_at="2026-12-01T15:49:35+00:00")
            backend = _Backend([item], {
                cites[0]: ("Re: DHS PO 8738", ASKING),
                cites[2]: ("PO 8738 BOL", "PO 8738 pickup date: Nov 21 2026."),
            }, state)
            reader = SimpleNamespace(session=None)
            with mock.patch.object(card_evidence, "link_reader",
                                   return_value=source_links.LinkReader(mailboxes=frozenset({"r"}))):
                got = card_evidence.for_item(backend, reader, "ap_1")
                with self.assertRaises(UserFacing) as no:
                    card_evidence.for_item(backend, reader, "ap_2")   # cited the same, not on this list
            self.assertEqual(no.exception.status, 404)
            self.assertEqual([e.handle for e in got.evidence], [cites[0], cites[2]])
            self.assertEqual((got.cited, got.not_opened, got.not_used, got.repeated), (3, 1, 0, 0))
            self.assertNotIn("secret", json.dumps(got.model_dump()))

    def test_cardinality_every_cited_source_is_opened(self) -> None:
        for n in (1, 10, 60):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                (state / "autopilot").mkdir()
                cites = [f"graph-mail://r/m{i}@1" for i in range(n)]
                with sqlite3.connect(state / "autopilot" / "autopilot.sqlite") as c:
                    c.execute("CREATE TABLE items (item_id TEXT, citations TEXT)")
                    c.execute("INSERT INTO items VALUES ('ap_1', ?)", (json.dumps(cites),))
                item = m.AutopilotPrepared(item_id="ap_1", sender="Lisa", channel="mail", subject="PO 8738",
                                           message="", kind="your_call", ask="PO 8738 pickup?", created_at="")
                backend = _Backend([item], {h: (f"PO 8738 note {i}", f"PO 8738 line {i}.")
                                            for i, h in enumerate(cites)}, state)
                with mock.patch.object(card_evidence, "link_reader",
                                       return_value=source_links.LinkReader(mailboxes=frozenset({"r"}))):
                    got = card_evidence.for_item(backend, SimpleNamespace(session=None), "ap_1")
                # every cited source opened and accounted for: listed once, or counted
                self.assertEqual(got.not_opened, 0)
                self.assertEqual(len(got.evidence) + got.not_used + got.repeated, n)
                self.assertEqual(len({e.handle for e in got.evidence}), len(got.evidence))
                self.assertGreaterEqual(len(got.evidence), 1)


class ChoicesTest(unittest.TestCase):
    def test_choices_keep_why_risk_and_one_recommendation(self) -> None:
        got = assist_plan.choices_of([
            {"label": "Yes, picked up Nov 21", "why": "BOL dated Nov 21", "risk": "none", "recommended": True},
            "Not yet",
            {"label": "", "why": "dropped: no label"},
            7,
        ])
        self.assertEqual([c["label"] for c in got], ["Yes, picked up Nov 21", "Not yet", "7"])
        self.assertEqual(got[0]["why"], "BOL dated Nov 21")
        self.assertTrue(got[0]["recommended"])
        two = assist_plan.choices_of([{"label": "A", "recommended": True}, {"label": "B", "recommended": True}])
        self.assertFalse(any(c["recommended"] for c in two), "two recommended: none, never guessed")
        self.assertEqual(assist_plan.choices_of("not a list"), [])

    def test_planned_decisions_strip_only_the_models_own_lettering(self) -> None:
        plan = {"acts": [
            {"act": "ask_person", "question": "Which key model?",
             "choices": ["A: one key per person", "B: one shared key"]},
            {"act": "ask_person", "question": "Ship today?", "choices": ["B: ship", "Hold"]},
            {"act": "reply", "question": "", "choices": []},
        ]}
        got = assist_plan.decisions_of(plan)
        self.assertEqual([o["label"] for o in got[0]["options"]], ["one key per person", "one shared key"])
        self.assertEqual([o["label"] for o in got[1]["options"]], ["B: ship", "Hold"])
        self.assertEqual(len(got), 2)


class PlanOpenedHandlesAndWhyCitationTest(unittest.TestCase):
    def test_plan_handles_keeps_planner_and_prepared_reads_only(self) -> None:
        plan = {
            "opened_handles": [
                "graph-mail://m1/laura-1201@1",
                "https://example.com/not-a-record",
                "teams-chat://r.abcdefghij",
            ],
            "prepared": {"reads": ["planner-task://p1/t1@v1"]},
        }
        self.assertEqual(
            card_evidence._plan_handles(plan),
            ["graph-mail://m1/laura-1201@1", "planner-task://p1/t1@v1"],
        )

    def test_rank_surfaces_message_cited_by_author_and_date_in_plan_why(self) -> None:
        why = (
            "Laura's 2026-12-01 reply already covers the PO#5675 requisition glitch, "
            "so only the two unacknowledged invoices need a reply."
        )
        sources = [
            {
                "handle": "graph-mail://m1/laura-1201@1", "system": "Email", "kind": "Email",
                "title": "Re: Filemaker Glitch - PO#5675", "who": "laura@petrasoap.com",
                "when": "2026-12-01 23:50:44+00:00",
                "text": "Hi, This was messier than expected because requisitions get deleted once moved.",
                "open_url": "/source?handle=x", "external_url": "https://outlook.office.com/mail/id/1",
                "external_label": "Open in Outlook",
            },
            {
                "handle": "graph-mail://m1/ooo@1", "system": "Email", "kind": "Email",
                "title": "Automatic reply: Filemaker Glitch - PO#5675", "who": "jesse@petrasoap.com",
                "when": "2026-11-30 22:19:10+00:00",
                "text": "Thank you for your message. I am out of the office until Thursday.",
                "open_url": "/source?handle=y", "external_url": "https://outlook.office.com/mail/id/2",
                "external_label": "Open in Outlook",
            },
        ]
        ev, not_used, repeated = card_evidence.rank([why], sources)
        self.assertEqual([e["handle"] for e in ev], ["graph-mail://m1/laura-1201@1"])
        self.assertIn("messier than expected", ev[0]["excerpt"])
        self.assertEqual((not_used, repeated), (1, 0))

    def test_prefer_reader_copies_maps_foreign_mail_to_reader_mailbox(self) -> None:
        lr = source_links.LinkReader(
            mailboxes=frozenset({"ross-box"}),
            find_copies=lambda hs, boxes: {
                "graph-mail://laura-box/m1@1": "graph-mail://ross-box/m1@1"
            },
        )
        got = card_evidence._prefer_reader_copies(
            ["graph-mail://laura-box/m1@1", "graph-mail://laura-box/only-laura@1", "planner-task://p/t@1"],
            lr,
        )
        self.assertEqual(
            got,
            ["graph-mail://ross-box/m1@1", "graph-mail://laura-box/only-laura@1", "planner-task://p/t@1"],
        )


if __name__ == "__main__":
    unittest.main()
