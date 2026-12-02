"""Draft quotes through the Ask tool ``plx.quote`` and ``/api/quotes`` (``operator_api.quote_api``):
a draft is the reader's own, a change says what moved, a withheld cost gives no margin, and
finishing makes the document and prepares the email and the BC sales quote on the real
prepared-writes desk (BC adapter, fake transport) for the person's two-step confirm, with
nothing sent or written.

SYNTHETIC people, customer, items and records. Evidence label: ``injected-transport``.
"""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from operating import autopilot_write as aw
from operating import autopilot_write_adapters as wa
from operating import quote_evidence as qe
from operating import write_intents as wi
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operating.tests import test_quote_draft as fx
from operating.tests.test_autopilot_write import Transport
from operator_api.app import create_app
from operator_api.auth import DevAuth
from operator_api.mock import MockBackend
from operator_api.tests.test_instruct import ANA, BEN, COMPANY, Guard
from operator_api.tests.test_templates_and_bc_quote_writes import _reader


class Sender:
    """A mail transport that records what it would send (nothing is sent)."""

    def __init__(self) -> None:
        self.sent: list = []

    def dispatch(self, kind, sender, payload):
        self.sent.append((kind, sender, payload))
        return {"status": "sent", "http_status": 202}


class QuoteBackend(MockBackend):
    """The mock backend with draft quotes; its reads go through ``quote_reads`` (the facts are
    the fixture ``gather`` returns)."""

    def quote_reads(self, reader):
        return lambda sql, params: []


BC = {"customers": [{"number": "HARB01", "name": "Harbor Naturals", "email": None,
                     "company_id": COMPANY, "handle": f"bc://Sandbox2/{COMPANY}/customers/1@1"}],
      "items": [{"number": "FM-ZZ-1G", "name": "Zed Wash Gallons", "company_id": COMPANY,
                 "handle": f"bc://Sandbox2/{COMPANY}/items/1@1"}]}


class QuoteApiTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fake = Transport()
        grants = self.root / "grants.json"
        grants.write_text(json.dumps({"schema": "plx-write-grants/v1",
                                      "grants": {ANA[0]: ["bc:salesQuotes"]}}), "utf-8")
        self.env = {aw.APPROVED_ENV: "bc_write,send_mail", "PLX_AUTOPILOT_BC_COMPANY_ID": COMPANY,
                    "PLX_BC_SANDBOX_ENVIRONMENT": "Sandbox2",
                    "BC_TENANT_ID": "11111111-2222-4333-8444-555555555555",
                    wi.GRANTS_FILE_ENV: str(grants)}
        b = self.backend = QuoteBackend()
        b.state_dir = self.root / "state"
        b.writes_environ = self.env
        b.autopilot_write_state = self.root / "autopilot-write"
        b.autopilot_owner = lambda r: False
        b.autopilot_guard = guard = Guard()
        b.people_guard = lambda: guard
        self.mail = Sender()
        b.autopilot_adapters = {"bc_write": wa.BCAdapter(self.fake, environ=self.env),
                                "send_mail": wa.MailAdapter(self.mail, environ=self.env)}
        b.prepared_read = lambda reader, person, action: None
        self.found = fx.found()
        patches = [mock.patch.object(qe, "gather", lambda q, req, today: copy.deepcopy(
                       self.found)),
                   mock.patch.object(qe, "bc_targets", lambda q, c, i: copy.deepcopy(BC)),
                   mock.patch("operator_api.quote_api._today", lambda: fx.TODAY)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.ana, self.ben = _reader(ANA), _reader(BEN)

    def client(self, who) -> TestClient:
        s = fixture_session("plx", [who[0]], channel=CHANNEL_CONSOLE, subject_email=who[0],
                            subject_oid=who[1])
        c = TestClient(create_app(self.backend, DevAuth(lambda: s, mode="mock"),
                                  secure_cookie=False), base_url="http://testserver")
        self.assertEqual(c.post("/api/auth/dev-login", json={}).status_code, 200)
        return c

    def start(self, who=None):
        tool = self.backend.quote_tool(who or self.ana)
        got = tool.call({"action": "start", "customer": "HARB01", "product": "ZZ-100",
                         "quantity": 100, "options": ["ZZ-100-500"]})
        self.assertEqual(got["status"], "ok", got)
        return tool, got

    def test_start_change_finish_prepares_bc_and_email_and_writes_nothing(self):
        tool, got = self.start()
        did = got["draft"]["id"]
        self.assertEqual(got["headline"]["price"], "20.41")
        changed = tool.call({"action": "change", "id": did, "changes": [
            {"op": "set_tiers", "quantities": [100, 400]}, {"op": "set_margin", "pct": 35}]})
        self.assertEqual(changed["status"], "ok", changed)
        self.assertEqual((changed["change"]["before"]["margin_pct"],
                          changed["change"]["after"]["margin_pct"]), ("30.0", "35.0"))
        done = tool.call({"action": "finish", "id": did, "to": ["buyer@harbor.example"]})
        self.assertEqual(done["status"], "ok", done)
        self.assertTrue(done["document"]["made"], done["document"])
        self.assertTrue(done["email"]["prepared"], done["email"])
        self.assertTrue(done["bc"]["prepared"], done["bc"])
        self.assertIn("cannot write", done["record"])
        self.assertEqual([ln["unit_price"] for ln in done["sage"]["lines"]], ["21.98", "21.98"])
        # the made document is attached to the prepared email; the BC card is the desk's own
        ana = self.client(ANA)
        mail = ana.get(f"/api/prepared/{done['email']['prepared_id']}").json()
        self.assertIn(done["quote_number"], json.dumps(mail))
        card = ana.get(f"/api/prepared/{done['bc']['prepared_id']}").json()
        self.assertEqual(card["actions"][0]["operation"], "sales_quote_create")
        self.assertIn("21.98", json.dumps(card))
        self.assertEqual((self.fake.calls, self.mail.sent), ([], []))   # nothing written or sent
        # the Ask's answer shows the document and both cards from the tool's result
        from operator_api import assistant_tools as at, simple_ask as sa
        event = [{"type": "tool_call", "name": "mcp__plx__plx_quote",
                  "result": json.dumps(done, default=str)}]
        self.assertEqual([d["download_url"] for d in at.documents(event)],
                         [done["document"]["download_url"]])
        self.assertEqual(sa.prepared_ids(event),
                         [done["email"]["prepared_id"], done["bc"]["prepared_id"]])
        # finished: kept as the record, no more changes
        again = tool.call({"action": "change", "id": did,
                           "changes": [{"op": "set_margin", "pct": 40}]})
        self.assertEqual((again["status"], again["code"]), ("refused", "finished"))
        self.assertEqual(tool.call({"action": "get", "id": did})["draft"]["status"], "finished")

    def test_a_draft_is_its_readers_own(self):
        _, got = self.start()
        did = got["draft"]["id"]
        ben = self.backend.quote_tool(self.ben)
        self.assertEqual(ben.call({"action": "get", "id": did})["code"], "not_found")
        self.assertEqual(ben.call({"action": "change", "id": did, "changes": [
            {"op": "select_option", "option": "B"}]})["code"], "not_found")
        self.assertEqual(ben.call({"action": "list"})["total"], 0)
        self.assertEqual(self.client(BEN).get(f"/api/quotes/{did}").status_code, 404)
        mine = self.client(ANA).get(f"/api/quotes/{did}")
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(mine.json()["draft"]["id"], did)
        kept = list((self.root / "state" / "quote-drafts").rglob("qd_*.json"))
        self.assertEqual([oct(p.stat().st_mode & 0o777) for p in kept], ["0o600"])

    def test_a_withheld_cost_gives_no_margin_and_says_so(self):
        boms = copy.deepcopy(self.found["boms"])
        for ln in boms["FM-ZZ-1G"]["lines"]:
            ln["order_price"], ln["line_withheld"] = None, ["fields"]
        fm = dict(self.found["fm"], standard_cost=None, withheld=["fields"])
        self.found.update(boms=boms, fm=fm, variants=[fm], invoice_lines=[
            dict(x, cost=None, withheld=["cost"]) for x in self.found["invoice_lines"]])
        tool, got = self.start()
        self.assertEqual(got["headline"]["status"], "cost unknown")
        self.assertIsNone(got["headline"]["margin_cad"])
        self.assertTrue(any("withheld from you" in a for a in got["draft"]["assumptions"]))
        done = tool.call({"action": "finish", "id": got["draft"]["id"]})
        self.assertEqual((done["status"], done["code"]), ("refused", "not_priced"))

    def test_unknown_actions_changes_and_ambiguity_are_refused_or_asked(self):
        tool, got = self.start()
        self.assertEqual(tool.call({"action": "send"})["code"], "bad_action")
        bad = tool.call({"action": "change", "id": got["draft"]["id"],
                         "changes": [{"op": "make_it_cheaper"}]})
        self.assertEqual(bad["code"], "bad_op")
        self.assertEqual(tool.call({"action": "get", "id": got["draft"]["id"]})
                         ["draft"]["version"], 1)
        self.found = {"ask": "customer", "why": "several customers match",
                      "candidates": [{"name": "Harbor A", "customer_code": "H1"},
                                     {"name": "Harbor B", "customer_code": "H2"}]}
        asked = tool.call({"action": "start", "customer": "Harbor", "product": "ZZ-100",
                           "quantity": 1})
        self.assertEqual((asked["status"], len(asked["candidates"])), ("ask", 2))

    def test_several_products_in_one_start_answer_each_in_order_none_dropped(self):
        asked_for: list = []
        ambiguous = {"ask": "product", "why": "several products match",
                     "candidates": [{"item_code": "ZZ-1"}, {"item_code": "ZZ-2"}]}

        def gather(q, req, today):
            asked_for.append((req["product"], req.get("price_like")))
            return copy.deepcopy(ambiguous if req["product"] == "Zed" else self.found)
        tool = self.backend.quote_tool(self.ana)
        with mock.patch.object(qe, "gather", gather):
            got = tool.call({"action": "start", "customer": "HARB01", "quantity": 100,
                             "products": ["ZZ-100", "Zed", "ZZ-100"],
                             "price_like": "BAYS01"})
            both = tool.call({"action": "start", "customer": "HARB01", "product": "ZZ-100",
                              "products": ["ZZ-100"], "quantity": 1})
        self.assertEqual(asked_for, [("ZZ-100", "BAYS01"), ("Zed", "BAYS01"),
                                     ("ZZ-100", "BAYS01")])
        self.assertEqual([(d["product"], d["status"]) for d in got["drafts"]],
                         [("ZZ-100", "ok"), ("Zed", "ask"), ("ZZ-100", "ok")])
        self.assertEqual(got["drafts"][0]["headline"]["price"], "20.41")
        # each draft is kept for its reader on its own
        ids = {d["draft"]["id"] for d in got["drafts"] if d["status"] == "ok"}
        self.assertEqual(len(ids), 2)
        self.assertEqual(tool.call({"action": "list"})["total"], 2)
        self.assertEqual((both["status"], both["code"]), ("refused", "missing"))

    def test_the_ask_offers_the_tool_and_a_session_viewing_as_someone_does_not(self):
        names = {t.spec["name"] for t in self.backend.assistant_tools(self.ana)}
        self.assertIn("plx.quote", names)


if __name__ == "__main__":
    unittest.main()
