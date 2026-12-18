"""``plx.quote`` (``operator_api.quote_api``): the lines the model decided, for any item (no
recipe, no pricing here), prepared on the real prepared-writes desk (BC adapter and mail
transport faked) as an email with the made document attached, a BC sales quote and the Sage
lines; nothing sent or written; anything unusable refused before anything is prepared.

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
from operating import write_intents as wi
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operating.tests.test_autopilot_write import Transport
from operator_api import quote_api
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
    """The mock backend; its record reads are the fixture's (``quote_reads``)."""

    bc: dict = {}

    def quote_reads(self, reader):
        return lambda sql, params: []


BC = {"customers": [{"number": "WEST01", "name": "Westway Recreation", "email": "buyer@westway.example",
                     "currency": "", "company_id": COMPANY,
                     "handle": f"bc://Sandbox2/{COMPANY}/customers/1@1"}],
      "items": [{"number": "BW-300", "name": "Body Wash 300", "company_id": COMPANY,
                 "handle": f"bc://Sandbox2/{COMPANY}/items/1@1"}]}

# the model's own lines: an item with no recipe on record, priced as it decided
LINES = [{"kind": "item", "item_code": "BW-300", "description": "Body Wash 300, 4 x 3.78 L",
          "quantity": 50, "unit": "CS", "unit_price": "66.50"}]
FREIGHT = {"kind": "charge", "description": "Freight", "quantity": 1, "unit_price": "120.00"}
ARGS = {"customer": "Westway Recreation", "customer_code": "WEST01", "reference": "Q-1215-7",
        "valid_until": "2027-01-14", "currency": "CAD", "lines": LINES,
        "email_subject": "Your quote Q-1215-7", "email_body": "Hi,\n\nOur quote is attached.\n\nAna"}


class QuoteToolTests(unittest.TestCase):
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
        self.bc = copy.deepcopy(BC)
        self.asked: list = []

        def targets(q, customers, items):
            self.asked.append((list(customers), list(items)))
            return copy.deepcopy(self.bc)
        p = mock.patch.object(quote_api, "bc_targets", targets)
        p.start()
        self.addCleanup(p.stop)
        self.ana, self.ben = _reader(ANA), _reader(BEN)

    def made(self, who) -> str:
        """A file ``who`` made in Ask (as plx.build_file keeps one)."""
        row = self.backend._uploads().prepare(who.key, name="Quotation.pdf", kind="pdf",
                                              data=b"%PDF-1.4 Quotation " + str(who.key).encode(),
                                              target=None)
        return row["file_id"]

    def call(self, who=None, **over):
        args = {**ARGS, "file_id": self.made(who or self.ana), **over}
        return self.backend.quote_tool(who or self.ana).call(args)

    def client(self, who) -> TestClient:
        s = fixture_session("plx", [who[0]], channel=CHANNEL_CONSOLE, subject_email=who[0],
                            subject_oid=who[1])
        c = TestClient(create_app(self.backend, DevAuth(lambda: s, mode="mock"),
                                  secure_cookie=False), base_url="http://testserver")
        self.assertEqual(c.post("/api/auth/dev-login", json={}).status_code, 200)
        return c

    def desk_ids(self) -> list:
        return [c.prepared_id for c in self.backend.prepared_list(self.ana).items]

    def test_the_models_lines_are_prepared_for_any_item_and_nothing_is_sent(self):
        done = self.call()
        self.assertEqual(done["status"], "ok", done)
        self.assertTrue(done["email"]["prepared"], done["email"])
        self.assertTrue(done["bc"]["prepared"], done["bc"])
        # BC is asked about the customer and the item the model named, nothing else
        self.assertEqual(self.asked, [(["WEST01"], ["BW-300"])])
        ana = self.client(ANA)
        card = ana.get(f"/api/prepared/{done['bc']['prepared_id']}").json()
        self.assertEqual(card["actions"][0]["operation"], "sales_quote_create")
        said = json.dumps(card)
        self.assertIn("66.5", said)
        self.assertIn("Q-1215-7", said)
        self.assertNotIn("currencyCode", said)    # CAD: BC's blank local currency
        mail = ana.get(f"/api/prepared/{done['email']['prepared_id']}").json()
        self.assertIn(done["document"]["file_id"], json.dumps(mail))
        self.assertIn("buyer@westway.example", json.dumps(mail))   # BC's address on record
        self.assertEqual(done["sage"]["lines"], [{
            "item_number": "BW-300", "description": "Body Wash 300, 4 x 3.78 L", "quantity": "50",
            "unit": "CS", "unit_price": "66.50", "extended": "3325.00"}])
        self.assertEqual(done["sage"]["total"], "3325.00")
        self.assertEqual((self.fake.calls, self.mail.sent), ([], []))   # nothing written or sent
        # the same call again: the same cards, never a second email or quote
        again = self.backend.quote_tool(self.ana).call({**ARGS, "file_id": done["document"]["file_id"]})
        self.assertEqual((again["email"]["prepared_id"], again["bc"]["prepared_id"]),
                         (done["email"]["prepared_id"], done["bc"]["prepared_id"]))
        self.assertEqual(len(self.desk_ids()), 2)
        # the Ask's answer shows both cards from the tool's result
        from operator_api import simple_ask as sa
        event = [{"type": "tool_call", "name": "mcp__plx__plx_quote",
                  "result": json.dumps(done, default=str)}]
        self.assertEqual(sa.prepared_ids(event),
                         [done["email"]["prepared_id"], done["bc"]["prepared_id"]])

    def test_a_charge_line_bc_has_no_number_for_is_named_and_kept_off_bc_only(self):
        got = self.call(lines=[*LINES, FREIGHT])
        self.assertFalse(got["bc"]["prepared"])
        self.assertIn("line 2 (Freight)", got["bc"]["why"])
        self.assertTrue(got["email"]["prepared"])
        self.assertEqual(got["sage"]["charges"], [{"misc_charge": None, "description": "Freight",
                                                   "amount": "120.00"}])
        self.assertEqual(got["sage"]["total"], "3445.00")
        # with its G/L account the whole quote goes to BC, every line as given
        got = self.call(lines=[*LINES, {**FREIGHT, "bc_number": "40100", "bc_line_type": "Account"}],
                        currency="USD")
        self.assertTrue(got["bc"]["prepared"], got["bc"])
        card = json.dumps(self.client(ANA).get(f"/api/prepared/{got['bc']['prepared_id']}").json())
        self.assertIn("40100", card)
        self.assertIn("USD", card)

    def test_every_line_reaches_bc_and_sage_once_at_1_10_and_60_lines(self):
        for count in (1, 10, 60):
            self.bc["items"] = [{**BC["items"][0], "number": f"BW-{i}",
                                 "handle": f"bc://Sandbox2/{COMPANY}/items/{i}@1"} for i in range(count)]
            lines = [{**LINES[0], "item_code": f"BW-{i}", "unit_price": f"{i}.25"} for i in range(count)]
            got = self.call(lines=lines, reference=f"Q-N{count}")
            self.assertTrue(got["bc"]["prepared"], got["bc"])
            self.assertEqual([ln["item_number"] for ln in got["sage"]["lines"]],
                             [f"BW-{i}" for i in range(count)])
            card = self.client(ANA).get(f"/api/prepared/{got['bc']['prepared_id']}").json()
            said = json.dumps(card)
            self.assertEqual([i for i in range(count) if f'"BW-{i}"' in said], list(range(count)))
            total = sum(50 * (i + 0.25) for i in range(count))
            self.assertEqual(got["sage"]["total"], f"{total:.2f}")

    def test_bc_identity_is_never_guessed(self):
        other = {**BC["customers"][0], "company_id": "c2", "handle": "bc://Sandbox2/c2/customers/9@1"}
        self.bc["customers"].append(other)
        self.bc["items"].append({**BC["items"][0], "company_id": "c2",
                                 "handle": "bc://Sandbox2/c2/items/9@1"})
        got = self.call()
        self.assertFalse(got["bc"]["prepared"])
        self.assertIn("more than one customer record", got["bc"]["why"])
        self.bc["items"] = [BC["items"][0]]          # only one company holds the item
        self.assertTrue(self.call()["bc"]["prepared"])
        self.bc["customers"], self.bc["items"] = [BC["customers"][0]], []
        got = self.call()
        self.assertIn("line 1 (BW-300): no item record", got["bc"]["why"])

    def test_unusable_input_is_refused_before_anything_is_prepared(self):
        cases = [
            ({"margin_pct": 30}, "bad_arguments"),
            ({"lines": [{**LINES[0], "unit_price": "about 60"}]}, "bad_line"),
            ({"lines": [{**LINES[0], "unit_price": float("nan")}]}, "bad_line"),
            ({"lines": [{**LINES[0], "quantity": 0}]}, "bad_line"),
            ({"lines": [{**LINES[0], "unit_price": "1,5"}]}, "bad_line"),   # never a guess
            ({"lines": [{**LINES[0], "quantity": True}]}, "bad_line"),
            ({"lines": [{k: v for k, v in LINES[0].items() if k != "item_code"}]}, "bad_line"),
            ({"lines": [{**LINES[0], "price_tier": 2}]}, "bad_line"),
            ({"lines": [{**LINES[0], "bc_line_type": "Account"}]}, "bad_line"),   # no account no.
            ({"lines": []}, "missing"),
            ({"currency": "dollars"}, "bad_arguments"),
            ({"valid_until": "next month"}, "bad_arguments"),
            ({"reference": ""}, "missing"),
            ({"file_id": "f_" + "0" * 24}, "needs_document"),        # no file of theirs
            ({"email_body": ""}, "needs_email"),
        ]
        for over, code in cases:
            got = self.call(**over)
            self.assertEqual((got["status"], got["code"]), ("refused", code), (over, got))
        # another reader's document is not theirs to send
        got = self.backend.quote_tool(self.ana).call({**ARGS, "file_id": self.made(self.ben)})
        self.assertEqual(got["code"], "needs_document")
        self.assertEqual(self.desk_ids(), [])
        self.assertEqual((self.fake.calls, self.mail.sent), ([], []))

    def test_no_address_given_or_on_record_says_so_and_bc_and_sage_still_come(self):
        self.bc["customers"][0]["email"] = None
        got = self.call()
        self.assertFalse(got["email"]["prepared"])
        self.assertIn("no address", got["email"]["why"])
        self.assertTrue(got["bc"]["prepared"])

    def test_no_door_for_the_reader_refuses_fail_closed(self):
        class NoDoor(QuoteBackend):
            quote_reads = None
            doors = None
        b = NoDoor()
        b._uploads = self.backend._uploads
        row = b._uploads().prepare(self.ana.key, name="Q.pdf", kind="pdf", data=b"%PDF q",
                                   target=None)
        got = b.quote_tool(self.ana).call({**ARGS, "file_id": row["file_id"]})
        self.assertEqual((got["status"], got["code"]), ("refused", "not_ready"))

    def test_the_ask_offers_the_tool(self):
        names = {t.spec["name"] for t in self.backend.assistant_tools(self.ana)}
        self.assertIn("plx.quote", names)
        # the layout a person keeps for quotes (layout_choices, said in their context) comes
        # before the company's sent quotations: the tool never steers past their choice
        said = quote_api.SPEC["description"]
        self.assertLess(said.index("quote layout this person keeps"), said.index("company's own sent quotations"))


if __name__ == "__main__":
    unittest.main()
