"""``POST /api/autopilot/items/{id}/reply-from-line`` and the redraft on open (split from
test_autopilot_area.py to keep each test module under the 2,000-line cap; the fixtures are
that module's own)."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api.tests.test_autopilot_area import (  # noqa: F401 - the shared fixtures
    COLLEAGUE, OWNER, AutopilotArea, ap, listed_kind, queued, reply_card)

class ReplyFromLine(unittest.TestCase):
    """``POST /api/autopilot/items/{id}/reply-from-line``: a "your call" card of the reader's
    own gets its reply written from their line (figures only from the line and the card's
    material, the writer's screens read again), kept as their edit; nothing is sent."""

    client = AutopilotArea.client

    def setUp(self) -> None:
        AutopilotArea.setUp(self)
        from operating import autopilot_drafter as ad
        from operating.tests.test_autopilot_drafter import BIN, HOME, Model, People
        self.ad, self.Model, self.People, self.BIN, self.HOME = ad, Model, People, BIN, HOME
        q = ap.Queue(self.backend.autopilot_queue)
        with q.conn:
            q.add_item(self.card("ap_card", OWNER[1]))
            q.add_item(self.card("ap_card_sam", COLLEAGUE[1]))
        q.close()
        self.backend.autopilot_people = People()

    card = staticmethod(reply_card)

    def writer(self, reply: str):
        model = self.Model(reply)
        return self.ad.Writer("opus", binary=self.BIN, home=self.HOME, seconds=5,
                              per_cycle=4, call=model), model

    def ask(self, client, item_id: str, line: str):
        return client.post(f"/api/autopilot/items/{item_id}/reply-from-line",
                           json={"line": line})

    def test_the_reply_is_kept_as_the_persons_edit_and_nothing_is_sent(self) -> None:
        self.backend.autopilot_writer, model = self.writer(
            "Hi,\n\nYes, 12.50 a case works for 400 cases on PO P-1.\n\nAna")
        owner = self.client(OWNER)
        got = self.ask(owner, "ap_card", "yes ok for 400")
        self.assertEqual(got.status_code, 200, got.text)
        item = got.json()
        self.assertEqual(item["state"], "edited")
        self.assertIn("12.50 a case works", item["decision"]["text"])
        self.assertFalse(item["decision"]["sent"])
        self.assertEqual(self.bc.calls, [])
        self.assertIn("yes ok for 400", model.prompts[0])
        # the page is shown the question and facts, never the kept thread or event
        shown = item["prepared"]["your_call"]
        self.assertEqual(set(shown), {"ask", "facts"})
        listed = next(i for i in owner.get("/api/autopilot").json()["items"]
                      if i["item_id"] == "ap_card")
        self.assertEqual(set(listed["prepared"]["your_call"]), {"ask", "facts"})

    def test_a_card_lists_a_reply_per_choice_and_never_its_material(self) -> None:
        item = self.card("ap_opts", OWNER[1])
        item["body"]["prepared"]["your_call"]["options"] = [
            {"label": "Yes", "reply": "Yes, 12.50 a case for 400 works."},
            {"label": "No", "reply": "Sorry, we cannot go below list."},
            {"label": "broken", "reply": ""}, "junk"]
        q = ap.Queue(self.backend.autopilot_queue)
        with q.conn:
            q.add_item(item)
        q.close()
        owner = self.client(OWNER)
        got = next(i for i in owner.get("/api/autopilot/drafts").json()["items"]
                   if i["item_id"] == "ap_opts")
        self.assertEqual((got["kind"], got["body"]), ("your_call", ""))
        # each choice also carries its why, risk and recommendation (none given here)
        self.assertEqual([{k: o[k] for k in ("label", "reply")} for o in got["options"]], [
            {"label": "Yes", "reply": "Yes, 12.50 a case for 400 works."},
            {"label": "No", "reply": "Sorry, we cannot go below list."}])
        self.assertEqual({(o.get("why"), o.get("risk"), o.get("recommended")) for o in got["options"]},
                         {(None, None, False)})
        listed = next(i for i in owner.get("/api/autopilot").json()["items"]
                      if i["item_id"] == "ap_opts")
        self.assertEqual(set(listed["prepared"]["your_call"]), {"ask", "facts", "options"})
        self.assertNotIn("can you do 12.50 a case on PO P-1",
                         json.dumps(listed["prepared"]["your_call"]))
        # someone else never sees it
        self.assertNotIn("ap_opts", self.client(COLLEAGUE).get("/api/autopilot/drafts").text)

    def test_the_model_comes_from_the_servers_environment(self) -> None:
        from unittest import mock
        self.backend.autopilot_writer = None
        owner = self.client(OWNER)
        self.assertEqual(self.ask(owner, "ap_card", "yes").status_code, 409)   # unset
        self.backend.writes_environ = {**self.backend.writes_environ,
                                       self.ad.MODEL_ENV: "opus"}
        writer, model = self.writer("Yes, 12.50 a case works for 400 cases.")
        named: list[str] = []

        def make(name, **kw):
            named.append(name)
            return writer
        with mock.patch.object(self.ad, "Writer", make):
            got = self.ask(owner, "ap_card", "yes ok for 400")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(named, ["opus"])
        self.assertEqual(len(model.prompts), 1)

    def test_the_api_units_name_the_model_and_the_autopilots_claude_home(self) -> None:
        root = Path(__file__).resolve().parents[2] / "deploy" / "systemd"
        for name in ("plx-api.service", "plx-api@.service"):    # the warm switch needs both alike
            text = (root / name).read_text()
            self.assertIn(f"Environment={self.ad.MODEL_ENV}=opus", text, name)
            self.assertIn("Environment=PLX_CHAT_ASK_CLAUDE_HOME=/var/lib/plx-autopilot/claude-home",
                          text, name)
            self.assertNotIn("~/.claude", text.replace("never an operator's ~/.claude", ""))

    def test_drafts_list_newest_first_without_thread_text_or_answered_mail(self) -> None:
        owner = self.client(OWNER)
        thread = "The whole earlier thread: quoted history nobody asked to see again."
        q = ap.Queue(self.backend.autopilot_queue)
        with q.conn:
            older = self.card("ap_older", OWNER[1])
            older["created_at"] = older["due_at"] = "2026-11-01T10:00:00Z"
            older["body"]["prepared"]["your_call"]["material"]["text"] = thread
            q.add_item(older)
            bare = queued("ap_nodraft", OWNER[1])
            bare["body"]["prepared"] = {"summary": "Nothing to act on."}
            q.add_item(bare)
        q.close()
        got = owner.get("/api/autopilot/drafts")
        self.assertEqual(got.status_code, 200, got.text)
        ids = [i["item_id"] for i in got.json()["items"]]
        self.assertEqual(ids[-1], "ap_older")                     # newest first
        self.assertNotIn("ap_sam", ids)                           # mine only
        self.assertNotIn("ap_nodraft", ids)                       # nothing prepared: not listed
        first = next(i for i in got.json()["items"] if i["item_id"] == "ap_card")
        self.assertEqual((first["kind"], first["channel"], first["to"]),
                         ("your_call", "mail", ["buyer@customer.example"]))
        for path in ("/api/autopilot/drafts", "/api/autopilot", "/api/my-work"):
            self.assertNotIn("quoted history", owner.get(path).text, path)
        # the owner answered that conversation after the message: it is not listed
        q = ap.Queue(self.backend.autopilot_queue)
        with q.conn:
            q.conn.execute(
                "INSERT INTO events (event_id, event_type, object_id, object_type, seen_at, "
                "body) VALUES ('e-ap_card', 'message.received', 'Email:1', 'Email', "
                "'2026-11-01T09:00:00Z', ?)", (json.dumps(
                    {"at": "2026-11-01T09:00:00Z", "conversation_id": "conv-1"}),))
            q.conn.execute("INSERT INTO sent VALUES (?, ?, ?, ?)", (
                OWNER[1], ap._digest("thread", "conv-1"), "x", "2026-11-01T09:30:00Z"))
        q.close()
        ids = [i["item_id"] for i in owner.get("/api/autopilot/drafts").json()["items"]]
        self.assertNotIn("ap_card", ids)

    def test_a_line_reply_is_rate_limited_per_person_and_copy_checked(self) -> None:
        owner = self.client(OWNER)
        self.backend.autopilot_writer, _ = self.writer(
            "The real question is the price. Yes, 12.50 a case works.")
        got = self.ask(owner, "ap_card", "yes")
        self.assertEqual(got.status_code, 422, got.text)       # the copy rules refuse it
        self.assertIn("template", got.json()["error"]["message"])
        from operator_api import autopilot_area as aa
        self.backend.autopilot_writer, model = self.writer("Yes, 12.50 a case works.")
        # every attempt counts, the refused one above included (it called the model too)
        with patch.object(aa, "LINE_REPLIES_PER_HOUR", 2):
            self.assertEqual(self.ask(owner, "ap_card", "yes").status_code, 200)
            self.assertEqual(self.ask(owner, "ap_card", "yes").status_code, 429)
        self.assertEqual(len(model.prompts), 1)               # the limit stops the call
        # many at once never pass the last slot together (counted under one lock)
        from concurrent.futures import ThreadPoolExecutor
        with patch.object(aa, "LINE_REPLIES_PER_HOUR", 5):
            with ThreadPoolExecutor(8) as pool:
                codes = list(pool.map(lambda _: self.ask(owner, "ap_card", "yes").status_code,
                                      range(8)))
        self.assertEqual(sorted(codes), [200, 200, 200, 429, 429, 429, 429, 429])

    def test_a_refused_send_stays_prepared_and_a_teams_send_counts_as_sent(self) -> None:
        from operating import autopilot_outcomes as ao
        q = ap.Queue(self.backend.autopilot_queue)
        item = self.card("ap_teams", OWNER[1])
        prepared = item["body"]["prepared"]
        prepared.pop("your_call")
        prepared["teams_draft"] = {**prepared.pop("draft"), "channel": "teams", "body":
                                   "Yes, 12.50 a case works.", "conversation": "19:abc@thread.v2"}
        prepared["message"] = {"text": "Can you do 12.50?\r\n\r\nFrom: Earlier Person\r\n"
                                       "Sent: Monday\r\nThe quoted history below it."}
        with q.conn:
            q.add_item(item)
        q.close()
        owner = self.client(OWNER)
        listed = {i["item_id"]: i for i in owner.get("/api/autopilot/drafts").json()["items"]}
        # the message beside the reply is the newest one, the quoted thread cut
        self.assertEqual(listed["ap_teams"]["message"], "Can you do 12.50?")

        class Executor:
            status = "refused"

            def live_kinds(self, _item):
                return []

            def run(self, _item, _now, _approval):
                return [{"kind": "send_teams", "status": Executor.status,
                         "reasons": ["not_live"]}]

        with patch.object(type(self.backend), "_apa_executor", lambda *_a: Executor()):
            for status in ("refused", "failed", "killed"):
                Executor.status = status
                got = owner.post("/api/autopilot/items/ap_teams/decision",
                                 json={"decision": "accept"}).json()
                self.assertEqual((got["state"], got["decision"]["outcome"],
                                  got["decision"]["sent"]), ("waiting", status, False))
                ids = [i["item_id"] for i in owner.get("/api/autopilot/drafts").json()["items"]]
                self.assertIn("ap_teams", ids, status)     # still there to confirm again
                decision = self.backend._apa_decisions(self.backend._apa_state())["ap_teams"]
                self.assertEqual(ao.classify(dict(item, state="open"), decision,
                                             datetime.now(timezone.utc))[0], "waiting")
            Executor.status = "done"
            got = owner.post("/api/autopilot/items/ap_teams/decision",
                             json={"decision": "accept"}).json()
        self.assertEqual((got["state"], got["decision"]["sent"]), ("accepted", True))
        ids = [i["item_id"] for i in owner.get("/api/autopilot/drafts").json()["items"]]
        self.assertNotIn("ap_teams", ids)

    def test_a_teams_reply_from_a_line_can_be_confirmed(self) -> None:
        q = ap.Queue(self.backend.autopilot_queue)
        item = self.card("ap_teams", OWNER[1])
        prepared = item["body"]["prepared"]
        prepared["teams_draft"] = {**prepared.pop("draft"), "channel": "teams",
                                   "conversation": "19:abc@thread.v2", "post": False}
        item["body"]["prepared"]["your_call"]["event"]["channel"] = "teams"
        with q.conn:
            q.add_item(item)
        q.close()
        owner = self.client(OWNER)
        self.backend.autopilot_writer, _ = self.writer("Yes, 12.50 a case works.")
        self.assertEqual(self.ask(owner, "ap_teams", "yes").status_code, 200)
        got = owner.post("/api/autopilot/items/ap_teams/decision",
                         json={"decision": "accept"})
        self.assertEqual(got.status_code, 200, got.text)
        self.assertFalse(got.json()["decision"]["sent"])

    def _chat_item(self) -> str:
        """A Teams card drafted from the last line alone, its sender's run (links) in the capture."""
        import sqlite3
        root = Path(self.backend.autopilot_queue).parent.parent
        (root / "teams-capture").mkdir(exist_ok=True)
        conn = sqlite3.connect(root / "teams-capture" / "capture.db")
        conn.execute("CREATE TABLE versions (kind TEXT, unit TEXT, path TEXT, payload TEXT, superseded_at TEXT)")
        unit = "teams:chat:19:rishi@thread.v2"
        who = {"user": {"id": "bbbb", "display_name": "Rishi"}}
        for mid, at, body, html in (
                ("a", "2026-11-15T08:30:00Z", "https://claude.ai/artifact/old", "<p>https://claude.ai/artifact/old</p>"),
                ("b", "2026-11-26T10:19:00Z", "Are we off for Thanksgiving?", "<p>Are we off for Thanksgiving?</p>"),
                ("1", "2026-11-27T09:55:00Z", "Encryption guide",
                 '<p><a href="https://docs.example/kms.html">Encryption guide</a></p>'),
                ("2", "2026-11-27T09:56:00Z", "Kindly go through these", "<p>Kindly go through these</p>")):
            conn.execute("INSERT INTO versions VALUES ('teams_chat', ?, ?, ?, NULL)", (unit, "p" + mid, json.dumps(
                {"row": {"kind": "chat_message", "id": mid, "created_at": at, "from": who, "message_type": "message",
                         "body_text": body, "body_content": html, "body_content_type": "html", "attachments": []}})))
        conn.commit()
        conn.close()
        item = self.card("ap_chat_stale", OWNER[1])
        prepared = item["body"]["prepared"]
        prepared.pop("your_call")
        prepared.pop("draft", None)
        prepared["kind"] = "reply"
        prepared["message"] = {"text": "Kindly go through these"}
        prepared["teams_draft"] = {"channel": "teams", "conversation": unit, "post": False, "body":
                                   "Nothing came through with your message. Could you resend it?"}
        item["body"]["happened"] = {"channel": "teams", "event_type": "message.received", "sender": "bbbb",
                                    "sender_name": "Rishi", "snippet": "Kindly go through these",
                                    "object_id": 'TeamsChatMessage:gen.teams.chat_messages:{"chat_id":"19:rishi@thread.v2","id":"2"}'}
        q = ap.Queue(self.backend.autopilot_queue)
        with q.conn:
            q.add_item(item)
        q.close()
        return "ap_chat_stale"

    def test_a_draft_written_without_the_senders_run_is_withheld_and_written_again_on_open(self) -> None:
        # 12-02 walk: Rishi shared three links, then wrote "Kindly go through these"; the draft asked him to resend
        item_id = self._chat_item()
        owner = self.client(OWNER)
        self.backend.autopilot_people = type("ChatPeople", (self.People,), {"unit_clear": lambda self, unit: True})()
        listed = {i["item_id"]: i for i in owner.get("/api/autopilot/drafts").json()["items"]}
        card = listed[item_id]
        self.assertEqual(card["plan_status"], "stale")
        self.assertEqual(card["body"], "")                                   # the old draft is never shown
        self.assertIn("https://docs.example/kms.html", card["message"])      # what they wrote: the run, links in
        self.assertIn("Kindly go through these", card["message"])
        self.assertNotIn("claude.ai", card["message"])                       # other days' messages are not the ask
        self.assertNotIn("Thanksgiving", card["message"])
        self.assertEqual(card["subject"], "Kindly go through these")         # titled by the ask, never by the run's first page
        self.backend.autopilot_writer, model = self.writer("Will do; I'll go through the encryption guide.")
        got = owner.post(f"/api/autopilot/items/{item_id}/draft")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertIn("https://docs.example/kms.html", model.prompts[0])     # the new draft read the links
        after = {i["item_id"]: i for i in owner.get("/api/autopilot/drafts").json()["items"]}[item_id]
        self.assertEqual(after["body"], "Will do; I'll go through the encryption guide.")
        self.assertNotEqual(after.get("plan_status"), "stale")
        # a draft already written from everything is nothing to write again
        again = owner.post(f"/api/autopilot/items/{item_id}/draft")
        self.assertEqual(again.status_code, 409)
        self.assertEqual(owner.post("/api/autopilot/items/ap_card/draft").status_code, 409)

    def test_a_redraft_that_finds_a_call_for_the_person_shows_its_choices(self) -> None:
        # 12-02 walk: the redraft of Rishi's links came back as choices and was refused as "no reply"
        item_id = self._chat_item()
        owner = self.client(OWNER)
        self.backend.autopilot_people = type("ChatPeople", (self.People,), {"unit_clear": lambda self, unit: True})()
        model = self.Model(answer={
            "kind": "your_call", "ask": "Say when you will go through the encryption guide",
            "facts": ["Kindly go through these"],
            "options": [{"label": "This week", "reply": "Thanks, I'll go through the encryption guide this week."},
                        {"label": "After the pilot", "reply": "Thanks, I'll read the encryption guide after the pilot."}]})
        self.backend.autopilot_writer = self.ad.Writer("opus", binary=self.BIN, home=self.HOME, seconds=5,
                                                       per_cycle=4, call=model)
        got = owner.post(f"/api/autopilot/items/{item_id}/draft")
        self.assertEqual(got.status_code, 200, got.text)
        after = {i["item_id"]: i for i in owner.get("/api/autopilot/drafts").json()["items"]}[item_id]
        self.assertEqual(after["ask"], "Say when you will go through the encryption guide")
        self.assertEqual([o["label"] for o in after["options"]], ["This week", "After the pilot"])
        self.assertEqual(after["body"], "")          # the stale "could you resend it" reply is gone

    def test_a_model_reply_is_rewritten_from_a_line_and_never_shows_its_material(self) -> None:
        q = ap.Queue(self.backend.autopilot_queue)
        item = self.card("ap_redo", OWNER[1])
        prepared = item["body"]["prepared"]
        prepared["redo"] = prepared.pop("your_call")
        prepared["redo"].pop("ask"), prepared["redo"].pop("facts")
        prepared["draft"]["subject"] = "RE: PO P-REDO"
        prepared["draft"]["body"] = "Hi,\n\nLet me check the price.\n\nAna"
        plain = self.card("ap_plain", OWNER[1])
        plain["body"]["prepared"].pop("your_call")
        plain["body"]["prepared"]["draft"]["subject"] = "RE: PO P-PLAIN"
        plain["body"]["prepared"]["draft"]["body"] = "Thanks, noted."
        with q.conn:
            q.add_item(item)
            q.add_item(plain)
        q.close()
        owner = self.client(OWNER)
        listed = {i["item_id"]: i for i in owner.get("/api/autopilot/drafts").json()["items"]}
        self.assertEqual((listed["ap_redo"]["kind"], listed["ap_redo"]["redo"]), ("reply", True))
        self.assertFalse(listed["ap_plain"]["redo"])
        shown = next(i for i in owner.get("/api/autopilot").json()["items"]
                     if i["item_id"] == "ap_redo")
        self.assertNotIn("redo", shown["prepared"])
        self.assertNotIn("material", json.dumps(shown))
        self.backend.autopilot_writer, model = self.writer(
            "Hi,\n\nYes, 12.50 a case works for 400 cases.\n\nAna")
        got = self.ask(owner, "ap_redo", "say yes to 12.50 for 400")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertIn("12.50 a case works", got.json()["decision"]["text"])
        self.assertFalse(got.json()["decision"]["sent"])
        self.assertIn("say yes to 12.50 for 400", model.prompts[0])
        again = {i["item_id"]: i for i in owner.get("/api/autopilot/drafts").json()["items"]}
        self.assertEqual((again["ap_redo"]["body"], again["ap_redo"]["edited"]),
                         ("Hi,\n\nYes, 12.50 a case works for 400 cases.\n\nAna", True))
        self.assertEqual(self.bc.calls, [])
        # a reply kept without its material: refused, and the model is never asked
        n = len(model.prompts)
        self.assertEqual(self.ask(owner, "ap_plain", "say yes").status_code, 422)
        self.assertEqual(len(model.prompts), n)
        # someone else's: not found
        self.assertEqual(self.ask(self.client(COLLEAGUE), "ap_redo", "yes").status_code, 404)

    def test_refusals_fail_closed(self) -> None:
        owner = self.client(OWNER)
        # not mine: not found, and the model is never asked
        self.backend.autopilot_writer, model = self.writer("Fine.")
        self.assertEqual(self.ask(owner, "ap_card_sam", "yes").status_code, 404)
        self.assertEqual(model.prompts, [])
        # an empty line, an item with a real draft
        self.assertEqual(self.ask(owner, "ap_card", "  ").status_code, 422)
        self.assertEqual(self.ask(owner, "ap_own", "yes").status_code, 422)
        # a figure in the reply that neither the line nor the message states
        self.backend.autopilot_writer, _ = self.writer("Yes, 11.75 a case is fine.")
        got = self.ask(owner, "ap_card", "yes but a bit lower")
        self.assertEqual(got.status_code, 422, got.text)
        self.assertIn("figure", got.json()["error"]["message"])
        # the people screen: an excluded sender never reaches the model
        self.backend.autopilot_people = self.People({"buyer@customer.example"})
        self.backend.autopilot_writer, model = self.writer("Yes.")
        self.assertEqual(self.ask(owner, "ap_card", "yes").status_code, 422)
        self.assertEqual(model.prompts, [])
        # no model set up on the server
        self.backend.autopilot_people = self.People()
        self.backend.autopilot_writer = None
        self.assertEqual(self.ask(owner, "ap_card", "yes").status_code, 409)
        # nothing was recorded for any refusal
        item = next(i for i in owner.get("/api/autopilot").json()["items"]
                    if i["item_id"] == "ap_card")
        self.assertEqual(item["state"], "waiting")

    def test_reopen_clears_decision_and_owner_it_still_receives_qc_holds(self) -> None:
        owner = self.client(OWNER)
        self.assertEqual(
            owner.post("/api/autopilot/items/ap_own/decision", json={"decision": "reject"}).status_code,
            200,
        )
        self.assertEqual(
            next(i for i in owner.get("/api/autopilot").json()["items"] if i["item_id"] == "ap_own")["state"],
            "rejected",
        )
        owner_reader = self.backend._test_reader if hasattr(self.backend, "_test_reader") else type(
            "R", (), {"key": OWNER[1], "email": OWNER[0],
                      "session": fixture_session("plx", ["staff:demo"], channel=CHANNEL_CONSOLE,
                                                 subject_email=OWNER[0], subject_oid=OWNER[1])}
        )()
        self.assertTrue(self.backend.autopilot_reopen(owner_reader, "ap_own", reason="undo"))
        self.assertEqual(
            next(i for i in owner.get("/api/autopilot").json()["items"] if i["item_id"] == "ap_own")["state"],
            "waiting",
        )

        # QC holds reach a reader by the person, never by department or title (c7d3632b11,
        # 12-08 "people, not boxes"): the owner reads every one; a colleague reads the hold
        # prepared for them by name, never one prepared for someone else, whatever the
        # department rows say
        q = ap.Queue(self.backend.autopilot_queue)
        qc_owner = queued("ap_qc_owner", OWNER[1])
        qc_owner.update(autopilot="qc_hold", title="QC hold: Lot L-1")
        qc_owner["body"]["prepared"] = {
            "summary": "Lot L-1 on hold", "lot": "L-1", "reasons": ["QC hold"],
            "affected": [{"customer": "Three Ships", "order_number": "OR-9",
                          "object_id": 'SalesOrder:portal.app_sales_order:{"id":"s1"}'}],
        }
        qc_sam = queued("ap_qc_sam", COLLEAGUE[1])
        qc_sam.update(autopilot="qc_hold", title="QC hold: Lot L-2")
        qc_sam["body"]["prepared"] = {
            "summary": "Lot L-2 on hold", "lot": "L-2", "reasons": ["QC hold"],
            "affected": [{"customer": "Soapbox", "order_number": "OR-20",
                          "object_id": 'SalesOrder:portal.app_sales_order:{"id":"s20"}'}],
        }
        with q.conn:
            q.add_item(qc_owner)
            q.add_item(qc_sam)
        q.close()
        staff_rows = [
            {"person_id": OWNER[1], "email": OWNER[0], "department": "IT", "title": "", "reports_count": 27},
            {"person_id": COLLEAGUE[1], "email": COLLEAGUE[0], "department": "Production", "title": "", "reports_count": 0},
        ]
        with patch("operating.autopilot_roster._load_staff_rows", return_value=staff_rows):
            owner_ids = {i["item_id"] for i in owner.get("/api/autopilot/drafts").json()["items"]}
            sam_ids = {i["item_id"] for i in self.client(COLLEAGUE).get("/api/autopilot/drafts").json()["items"]}
        self.assertIn("ap_qc_owner", owner_ids)
        self.assertIn("ap_qc_sam", sam_ids)
        self.assertNotIn("ap_qc_owner", sam_ids)


def setUpModule():
    # the Portal's department catalogue (operating.portal_departments) as test data: the
    # product reads app_department from the host's source mirror
    from operating.tests import portal_departments_fixture
    portal_departments_fixture.install()


def tearDownModule():
    from operating.tests import portal_departments_fixture
    portal_departments_fixture.uninstall()


if __name__ == "__main__":
    unittest.main()
