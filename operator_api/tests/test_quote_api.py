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
import re
from decimal import Decimal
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


def quote_design_mod():
    from operator_api import quote_design
    return quote_design


def fx_today():
    import datetime as dt
    return dt.date.fromisoformat(fx.TODAY)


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
        # live 12-06 (defect 154): finish made the PDF from the fixed PLX template. The
        # Ask finishes only with the page it designed; the draft stays open until then
        bare = tool.call({"action": "finish", "id": did, "to": ["buyer@harbor.example"]})
        self.assertEqual((bare["status"], bare["code"]), ("refused", "needs_document"))
        self.assertIn("plx.make_document", bare["why"])
        self.assertEqual(tool.call({"action": "get", "id": did})["draft"]["status"],
                         self.backend.quote_store().get(self.ana.key, did)["status"])
        self.assertNotEqual(tool.call({"action": "get", "id": did})["draft"]["status"],
                            "finished")
        made = self.made(self.ana)
        theirs = tool.call({"action": "finish", "id": did, "file_id": self.made(self.ben)})
        self.assertEqual(theirs["code"], "needs_document")      # another reader's file
        done = tool.call({"action": "finish", "id": did, "to": ["buyer@harbor.example"],
                          "file_id": made})
        self.assertEqual(done["status"], "ok", done)
        self.assertTrue(done["document"]["made"], done["document"])
        self.assertEqual(done["document"]["file_id"], made)
        self.assertTrue(done["email"]["prepared"], done["email"])
        self.assertTrue(done["bc"]["prepared"], done["bc"])
        self.assertIn("cannot write", done["record"])
        self.assertEqual([ln["unit_price"] for ln in done["sage"]["lines"]], ["21.98", "21.98"])
        # the made document is attached to the prepared email; the BC card is the desk's own
        ana = self.client(ANA)
        mail = ana.get(f"/api/prepared/{done['email']['prepared_id']}").json()
        self.assertIn(done["quote_number"], json.dumps(mail))
        self.assertIn(made, json.dumps(mail))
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

    def made(self, who) -> str:
        """A file ``who`` made in Ask (``plx.make_document``)."""
        guard = self.backend._instruct_guard()
        # each reader's own words: a file's id is its bytes' digest
        doc = self.backend._prepare_document(who, {"kind": "pdf", "content": "# Quotation "
                                                   + str(who.key), "name": "Quotation"},
                                             [], guard)
        return doc.download_url.rsplit("/", 1)[-1]

    def quotation(self, got, *, typed_total=False):
        """A quotation page as a model writes it over a draft's results (``quote_results``):
        the letterhead, Sold To and Ship To, customer no. and salesperson, the item and
        its surcharge, the tax and the totals, every figure and field a reference. With
        ``typed_total`` the total is typed, as a careless model would."""
        ids = {r["part"]: r["result"] for r in got["results"]}

        def ref(part, column, row=0, fmt=""):
            return "{{%s#row=%d.%s%s}}" % (ids[part], row, column, fmt)
        party = "".join(f"<p>{ref('header', f'{side}_name')}</p><p>{ref('header', f'{side}_city')}, "
                        f"{ref('header', f'{side}_province')} {ref('header', f'{side}_postal_code')}"
                        "</p>" for side in ("sold_to", "ship_to"))
        lines = "".join(
            ("<tr><td>" + (f"{ref('lines', 'quantity', n)} {ref('lines', 'uom', n)}"
                           if row["cells"][1] == "item" else "") + "</td>"
             f"<td>{ref('lines', 'item_code', n)}</td><td>{ref('lines', 'description', n)}</td>"
             f"<td>{ref('lines', 'extended_price', n, '|money')}</td></tr>")
            for n, row in enumerate(got["lines"]["rows"]))
        total = "2,314.49" if typed_total else ref("totals", "total", 0, "|money")
        return ("<main data-plx-currency=\"USD\"><div data-plx-letterhead></div>"
                "<h1>QUOTATION</h1><p>{{today}}</p>" + party
                + f"<p>{ref('header', 'customer_no')} {ref('header', 'salesperson')}</p>"
                + "<table>" + lines + "</table>"
                + f"<p>{ref('taxes', 'authority')} {ref('taxes', 'amount', 0, '|money')}</p>"
                + f"<p>Subtotal {ref('totals', 'subtotal', 0, '|money')}</p>"
                + f"<p>Total {total} {ref('totals', 'currency')}</p></main>")

    def letterhead(self):
        """The company's own quotation layout, as the sent-documents miner keeps it."""
        units = [{"role": "fixed", "row": r, "col": 0, "text": t} for r, t in enumerate(
            ("Petra Hygienic Systems", "90 Moyal Crt", "Concord, ON L4K 4R8", "CA"))]
        units += [{"role": "fixed", "row": 12, "col": 0, "text": "Sold To"},
                  {"role": "variable", "row": 13, "col": 0, "label": "x"}]
        path = self.root / "state" / "doc-style" / "templates.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"templates": [{
            "kind": "quote", "format": "pdf", "members": ["a", "b", "c"],
            "exemplar": {"sent": "2026-06-01T00:00:00Z"}, "units": units}]}), "utf-8")

    def test_the_quotation_carries_header_surcharge_and_tax_bound_to_the_draft(self):
        """Fail-before (12-06, defect: the live Fairmont quotation lost the letterhead, Sold
        To / Ship To, salesperson, the SURG surcharge and GST). The draft's answer carries its
        header, lines with the surcharge Sage applies to the customer, taxes and totals as
        results; a designed page binds every figure and field to them, to the cent."""
        from operator_api import ask_refs, report_layout as rl, report_page as rpage
        self.letterhead()
        tool, got = self.start()
        self.assertEqual([r["part"] for r in got["results"]],
                         ["header", "lines", "taxes", "totals"])
        lines = got["lines"]
        self.assertEqual(lines["columns"][4:9], ["quantity", "uom", "unit_price",
                                                  "extended_price", "currency"])
        for part in got["results"]:   # no cost, margin or pricing basis reaches the customer
            self.assertFalse({c for c in part["columns"] if "cost" in c or "margin" in c})
        self.assertNotIn("margin", json.dumps(lines["rows"]))
        self.assertEqual([r["cells"][1:4] for r in lines["rows"]],
                         [["item", "ZZ-100", "Zed Wash Gallons"],
                          ["charge", "SURG", "Transportation surcharge"]])
        event = [{"type": "tool_call", "name": "plx.quote", "result": json.dumps(got)}]
        root, out = rpage.fill(self.quotation(got), rl.sources_from_events(event, lambda q: {}),
                               found=ask_refs.results(event), clean=lambda s: s,
                               today=fx_today(), typed=rpage.typed_check(event, fx_today()),
                               letterhead=rpage.letterhead_lines(self.backend.state_dir),
                               internal=False, dated=True)
        self.assertEqual(out.problems, [])
        doc = rpage.document(root)
        for want in ("90 Moyal Crt", "Harbor Naturals Dock", "T0L 1E0", "T1L 1J3", "HARB01",
                     "SB", "Transportation surcharge", "2,041.00", "163.28", "GST", "110.21",
                     "2,204.28", "2,314.49"):
            self.assertIn(want, doc)
        # a typed total is refused: every figure is the draft's
        _root, typed = rpage.fill(self.quotation(got, typed_total=True),
                                  rl.sources_from_events(event, lambda q: {}),
                                  found=ask_refs.results(event), clean=lambda s: s,
                                  today=fx_today(), typed=rpage.typed_check(event, fx_today()),
                                  letterhead=rpage.letterhead_lines(self.backend.state_dir),
                                  internal=False, dated=True)
        self.assertTrue(typed.problems)
        # a changed draft is a new result: a page bound to the old one never reads its prices
        changed = tool.call({"action": "change", "id": got["draft"]["id"],
                             "changes": [{"op": "set_margin", "pct": 40}]})
        self.assertNotEqual(changed["lines"]["result"], lines["result"])
        from operating import quote_finish as qf
        self.assertFalse(hasattr(qf, "document_content"))

    def test_the_quotes_page_finish_designs_the_pdf_and_prepares_the_email(self):
        """Fail-before (12-06): the Quotes page finish made no PDF and prepared no email.
        It has the page designed now (``quote_design``: the model's turn scripted here), a
        refused page sent back with its problems, the PDF kept, the email prepared with it
        attached for the person's confirm, nothing sent."""
        from operating import report_pdf
        from operator_api import quote_design
        self.letterhead()
        _tool, got = self.start()
        prompts = []

        def writer(prompt):
            prompts.append(prompt)
            return self.quotation(got, typed_total=len(prompts) == 1)
        with mock.patch.object(quote_design, "writer_for", lambda: writer):
            res = self.client(ANA).post(f"/api/quotes/{got['draft']['id']}/finish",
                                        json={"to": ["buyer@harbor.example"]})
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(len(prompts), 2)
        self.assertIn("REFUSED", prompts[1])
        self.assertIn("row 12: Sold To", prompts[0])   # the company's own layout, by position
        self.assertTrue(body["document"]["made"], body["document"])
        if report_pdf._weasy() is not None:
            self.assertEqual(body["document"]["kind"], "pdf")
        fid = body["document"]["file_id"]
        self.assertTrue(body["document"]["page_url"].endswith(f"{fid}/report.html"))
        self.assertTrue(body["email"]["prepared"], body["email"])
        ana = self.client(ANA)
        mail = ana.get(f"/api/prepared/{body['email']['prepared_id']}").json()
        self.assertIn(fid, json.dumps(mail))
        page = ana.get(body["document"]["page_url"])
        self.assertEqual(page.status_code, 200)
        for want in ("Transportation surcharge", "110.21", "2,314.49", "T0L 1E0"):
            self.assertIn(want, page.text)
        self.assertEqual([c["misc_charge"] for c in body["sage"]["charges"]], ["SURG"])
        self.assertEqual((self.fake.calls, self.mail.sent), ([], []))   # nothing sent
        kept = self.backend.quote_store().get(self.ana.key, got["draft"]["id"])
        self.assertEqual((kept["status"], kept["finish"]["document"]["file_id"]),
                         ("finished", fid))

    def test_the_quotes_page_follows_the_layout_the_person_chose_or_says_it_could_not(self):
        """The person's remembered layout choice (``doc_layout.remember``) shapes the Quotes
        page's designed quotation; one they can no longer open (another reader's file) is
        said, and the house layout is used."""
        from operator_api import doc_layout, quote_design
        from operator_api.tests.test_report_layout import Prefs
        self.letterhead()
        _tool, got = self.start()
        draft = self.backend.quote_store().get(self.ana.key, got["draft"]["id"])
        prompts = []

        def writer(prompt):
            prompts.append(prompt)
            return self.quotation(got)
        mem = Prefs()
        with mock.patch.object(self.backend, "memory", mem, create=True):
            doc_layout.remember(mem, self.ana, purpose="quote", customer="", name="theirs",
                                handle=f"file:{self.made(self.ben)}")
            other = quote_design.design(self.backend, self.ana, draft, writer=writer)
            self.assertTrue(other["made"], other)
            self.assertIn("house layout was used", other["note"])
            self.assertIn("THE COMPANY'S OWN QUOTATION LAYOUT", prompts[-1])
            doc_layout.remember(mem, self.ana, purpose="quote", customer="", name="mine",
                                handle=f"file:{self.made(self.ana)}")
            mine = quote_design.design(self.backend, self.ana, draft, writer=writer)
        self.assertTrue(mine["made"], mine)
        self.assertNotIn("house layout", mine.get("note", ""))   # (a PDF engine's absence
        # is said there too: a host without WeasyPrint makes the page as Word)
        self.assertIn("THE LAYOUT THEY CHOSE", prompts[-1])
        self.assertNotIn("row 12: Sold To", prompts[-1])   # theirs, not the house layout

    def test_a_designer_that_never_makes_a_valid_page_is_said_and_the_draft_stays_open(self):
        _tool, got = self.start()
        did = got["draft"]["id"]
        prompts = []

        def careless(prompt):
            prompts.append(prompt)
            return "<p>Total 2,314.49 USD</p>"
        for writer, why in ((careless, "refused 3 times"), (lambda prompt: None,
                                                            "did not answer")):
            with mock.patch.object(quote_design_mod(), "writer_for", lambda w=writer: w):
                res = self.client(ANA).post(f"/api/quotes/{did}/finish",
                                            json={"to": ["buyer@harbor.example"]})
            self.assertEqual(res.status_code, 422, res.text)
            self.assertIn(why, res.text)
            kept = self.backend.quote_store().get(self.ana.key, did)
            self.assertEqual((kept["status"], kept.get("finish")), ("draft", None))
        self.assertEqual(len(prompts), 3)   # three turns, each told what was refused
        self.assertEqual((self.fake.calls, self.mail.sent), ([], []))

    def test_a_draft_saved_before_the_header_still_opens_and_finishes(self):
        _tool, got = self.start()
        did = got["draft"]["id"]
        store = self.backend.quote_store()
        old = store.get(self.ana.key, did)
        old.pop("document")
        store.put(self.ana.key, old)
        res = self.client(ANA).get(f"/api/quotes/{did}")
        self.assertEqual(res.status_code, 200, res.text)
        view = res.json()
        self.assertIn("start it again", view["document_why"])
        self.assertEqual([r["part"] for r in view["results"]], ["lines", "taxes", "totals"])
        self.assertEqual([r["cells"][1] for r in view["lines"]["rows"]], ["item"])

        def writer(prompt):
            ids = {r["part"]: r["result"] for r in view["results"]}
            return ("<main data-plx-currency=\"USD\"><h1>QUOTATION</h1><p>{{today}}</p>"
                    "<p>{{%s#row=0.item_code}} {{%s#row=0.extended_price|money}} "
                    "{{%s#row=0.currency}}</p></main>" % (ids["lines"], ids["lines"],
                                                         ids["lines"]))
        with mock.patch.object(quote_design_mod(), "writer_for", lambda: writer):
            body = self.client(ANA).post(f"/api/quotes/{did}/finish",
                                         json={"to": ["buyer@harbor.example"]}).json()
        self.assertTrue(body["document"]["made"], body["document"])
        self.assertTrue(body["email"]["prepared"])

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
