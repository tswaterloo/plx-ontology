"""The Ask answer's chain of custody (``ask_evidence.evidence_items`` with ``answer``) and
the method rules behind Vince's 12-01 freight question (PILOT-1202).

On 12-01 the evidence list held everything the session read (every search hit, every SQL
row with a handle, cut at 60 items / 40 rows a read): the Robertet/Sidia purchase orders the
session merely looked at sat under an answer about other POs, while the documents the answer
turned on were missing. The list is now what the answer stands on: documents it opened, rows
its references name, and records or files it names by their own number or title. No cut."""
from __future__ import annotations

import json
import unittest

from operator_api import ask_evidence as ae
from operator_api import simple_ask as sa


def _sql(rid: str, rows: list[list[object]], cols: list[str], view: str) -> dict:
    return {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT ..."},
            "result": json.dumps({
                "result": rid, "columns": cols, "views": [view],
                "rows": [{"cells": r, "cite": f"{rid}#row={i}"} for i, r in enumerate(rows)]})}


def _search(hits: list[dict]) -> dict:
    return {"type": "tool_call", "name": "plx.search", "arguments": {"query": "stork"},
            "result": json.dumps({"documents": hits})}


def _open(handle: str, title: str) -> dict:
    return {"type": "tool_call", "name": "plx.open", "arguments": {"citation": handle},
            "result": json.dumps({"citation": handle, "title": title, "text": "INVOICE 1855"})}


RID = "sql://" + "a" * 20
COLS = ["po_number", "supplier", "handle"]
PO_ROWS = [["PO4344", "Robertet", "api://public.app_purchase_order/%7B%22id%22%3A1%7D@v1"],
           ["PO4759", "Sidia", "api://public.app_purchase_order/%7B%22id%22%3A2%7D@v1"],
           ["PO2-FM406", "Robertet", "api://public.app_purchase_order/%7B%22id%22%3A3%7D@v1"]]
MAIL_A = "graph-mail://m1/AAA@v1"
MAIL_B = "graph-mail://m1/BBB@v1"
ATT = "graph-mail://m1/CCC@v1#attachment=x&sha256=" + "d" * 64


def _items(events, written, shown):
    return ae.evidence_items(events, answer=ae.Answered(written, shown), environ={})


class ChainOfCustodyTests(unittest.TestCase):
    def test_only_records_the_answer_stands_on_are_linked(self):
        events = [
            _sql(RID, PO_ROWS, COLS, "purchase_orders"),
            _search([{"citation": MAIL_A, "title": "RE: PO00215", "sender": "Stork"},
                     {"citation": MAIL_B, "title": "Outstanding invoices", "sender": "Stork"}]),
            _open(ATT, "Invoice_1855_from_Stork_Logistical_Solutions_Inc.pdf"),
        ]
        shown = ("Stork billed 675.00 CAD for PO-00215 (invoice 1855) and 650.00 CAD for "
                 "PO#4344.")
        got = _items(events, shown, shown)
        titles = [i["title"] for i in got]
        handles = [i["handle"] for i in got]
        # the opened invoice, the PO the answer names (any punctuation), the mail named
        self.assertIn(ATT, handles)
        self.assertTrue(any("PO4344" in t for t in titles), titles)
        self.assertIn(MAIL_A, handles)
        # read on the way, never used: not in the chain
        self.assertFalse(any("PO4759" in t or "PO2-FM406" in t for t in titles), titles)
        self.assertNotIn(MAIL_B, handles)
        # opened documents first
        self.assertEqual(got[0]["handle"], ATT)

    def test_reference_to_one_row_or_a_whole_result_links_those_rows(self):
        events = [_sql(RID, PO_ROWS, COLS, "purchase_orders")]
        one = _items(events, "Open: {{sql://%s#row=1.po_number}}" % ("a" * 20), "Open: 1")
        self.assertEqual([i["title"] for i in one if "PO4759" in i["title"]].__len__(), 1)
        self.assertEqual(len(one), 1)
        whole = _items(events, "Total {{sum(sql://%s.total, CAD)}}" % ("a" * 20), "Total 9")
        self.assertEqual(len(whole), 3)

    def test_no_cut_on_rows_or_items(self):
        rows = [[f"PO{9000 + i}", "S", f"api://public.app_purchase_order/{i}@v1"]
                for i in range(150)]
        events = [_sql(RID, rows, COLS, "purchase_orders")]
        got = _items(events, "All of {{count(sql://%s)}}" % ("a" * 20), "All of 150")
        self.assertEqual(len(got), 150)
        # without an answer (every item read): still every row, no 40-row / 60-item cut
        self.assertEqual(len(ae.evidence_items(events, environ={})), 150)

    def test_short_or_bare_words_never_link_by_accident(self):
        answered = ae.Answered("", "We shipped 12 cases to Acme on PO 7.")
        self.assertFalse(answered.names("12"))
        self.assertFalse(answered.names("Acme"))      # a bare word under 6 letters
        self.assertFalse(answered.names("PO7"))       # under 4 characters
        self.assertFalse(answered.names(None))
        self.assertTrue(ae.Answered("", "Robertet confirmed.").names("Robertet"))

    def test_no_answer_links_only_opened_documents(self):
        events = [_sql(RID, PO_ROWS, COLS, "purchase_orders"), _open(ATT, "Invoice.pdf")]
        got = _items(events, "", "")
        self.assertEqual([i["handle"] for i in got], [ATT])


class MethodRulesTests(unittest.TestCase):
    """The search contract says where document text is found."""

    def test_search_contract_says_it_reads_inside_attachments(self):
        from operating.ontology_tools_policy import load_contracts
        desc = load_contracts()["tools"]["plx.search"]["description"]
        self.assertIn("text inside mail attachments and files", desc)


if __name__ == "__main__":
    unittest.main()


class WarmUnattachedRetryTests(unittest.TestCase):
    """A ready session whose tools did not attach (12-01/02: 6 Asks in 3 h failed
    "client_unattached" after ~120 s) is asked once more on a fresh session; a fresh one
    that fails too is the error, never a loop."""

    def _asker(self, sessions):
        from types import SimpleNamespace
        return SimpleNamespace(
            _reader_key=lambda s: "r1", _scope_digest=lambda s: "d1",
            _start_digest=lambda s: "s1",
            _host_for=lambda s: SimpleNamespace(close=lambda: None),
            _agent_for=lambda on: SimpleNamespace(
                open_session=lambda h, prestart=False: sessions.pop(0)))

    def _session(self, outcomes):
        from operating.agent_session import CLIENT_UNATTACHED, ToolsUnattached

        class Fake:
            def __init__(self):
                self.prompts, self.alive, self.closed = [], True, 0

            def turn(self, prompt, on_line, cancel, **_kw):
                self.prompts.append(prompt)
                out = outcomes.pop(0)
                if out is None:
                    raise ToolsUnattached(CLIENT_UNATTACHED, retry=True)
                return out

            def close(self):
                self.alive = False
                self.closed += 1
        return Fake()

    def _run(self, text):
        from types import SimpleNamespace
        return SimpleNamespace(final_text=text, events=[], usage={"subtype": "success"})

    def test_ready_session_unattached_retries_once_on_a_fresh_session(self):
        from unittest import mock
        warm = sa.WarmSessions()
        ready = self._session([None])
        fresh = self._session([self._run("Here are the 3 open orders.")])
        sessions = [ready, fresh]
        asker = self._asker(sessions)
        with mock.patch.object(sa, "spares_per_reader", return_value=1):
            self.assertTrue(warm.prepare(asker, object(), wait=True))
        with mock.patch.object(sa, "spares_per_reader", return_value=0), \
                self.assertLogs("operator_api.ask", "WARNING") as logs:
            ran = warm.turn(asker, object(), "c1", "open orders?", (), lambda line: None, None)
        self.assertEqual(ran.final_text, "Here are the 3 open orders.")
        self.assertEqual(ran.usage["spare_miss"], "unattached_retry")
        self.assertEqual(ready.closed, 1)
        self.assertEqual(len(fresh.prompts), 1)
        self.assertIn("ask_warm_unattached_retry", "".join(logs.output))
        warm.close_all()

    def test_a_fresh_session_that_does_not_attach_is_the_error(self):
        from unittest import mock
        from operating.agent_session import ToolsUnattached
        warm = sa.WarmSessions()
        ready = self._session([None])
        fresh = self._session([None])
        asker = self._asker([ready, fresh])
        with mock.patch.object(sa, "spares_per_reader", return_value=1):
            self.assertTrue(warm.prepare(asker, object(), wait=True))
        with mock.patch.object(sa, "spares_per_reader", return_value=0), \
                self.assertLogs("operator_api.ask", "WARNING"), \
                self.assertRaises(ToolsUnattached):
            warm.turn(asker, object(), "c1", "open orders?", (), lambda line: None, None)
        self.assertEqual(len(fresh.prompts), 1)
        warm.close_all()


class NewSessionUnattachedRetryTests(WarmUnattachedRetryTests):
    def test_a_new_session_unattached_also_retries_once(self):
        from unittest import mock
        warm = sa.WarmSessions()
        first = self._session([None])
        fresh = self._session([self._run("Done.")])
        asker = self._asker([first, fresh])
        with mock.patch.object(sa, "spares_per_reader", return_value=0), \
                self.assertLogs("operator_api.ask", "WARNING"):
            ran = warm.turn(asker, object(), "c1", "q?", (), lambda line: None, None)
        self.assertEqual(ran.final_text, "Done.")
        self.assertEqual(first.closed, 1)
        warm.close_all()


class SystemFromTheRowsTests(unittest.TestCase):
    """12-02: every business view was labelled "BC" in the chain of custody, so Sage 300
    invoices (the live ERP) showed as Business Central. A row's system is its own
    ``source_systems``."""

    def test_sage_rows_and_results_say_sage(self):
        cols = ["invoice_number", "customer", "total", "source_systems"]
        rows = [["IN1000178656", "SIDIA", "1091.23", "sage"],
                ["IN1000178657", "SIDIA", "10.00", "sage"]]
        ev = _sql("sql://" + "b" * 20, rows, cols, "sales_invoices")
        got = ae.evidence_items([ev], answer=ae.Answered("", "Invoice IN1000178656 is open."),
                                environ={})
        self.assertEqual([(i["title"].split(" · ")[0], i["system"]) for i in got],
                         [("Sales invoice IN1000178656", "Sage")])
        agg = _sql("sql://" + "c" * 20, [["CAD", "5.00", "sage"]],
                   ["currency", "total", "source_systems"], "sales_invoices")
        whole = ae.evidence_items([agg], answer=ae.Answered("", "Total 5.00 CAD."), environ={})
        self.assertEqual([i["system"] for i in whole], ["Sage"])


class LiveSystemOfRecordTests(unittest.TestCase):
    """12-02 walk: a receivables answer cited 19 "Business Central" customers (the test company)
    with BC links, but every balance is Sage's. A record whose merged ``source_systems`` names
    Sage is Sage's: named so, opened on the app's page, no BC link; one with no Sage copy stays BC,
    and a failed lookup leaves the item as read."""
    BC1 = "bc://production/fbd2ba74/customers/aaa@v1"      # two BC companies hold the one customer
    BC2 = "bc://production/ca41a27f/customers/bbb@v1"
    BC3 = "bc://production/fbd2ba74/customers/ccc@v1"      # a BC-only customer

    def _events(self):
        cols = ["customer_code", "customer", "amount_due", "customer_handle", "source_systems"]
        rows = [["A1TEXT11", "A1 American", "5.00", self.BC1, "sage"],
                ["A1TEXT11", "A1 American", "6.00", self.BC2, "sage"],
                ["ZZBC01", "BC Only Ltd", "7.00", self.BC3, "sage"]]
        return [_sql("sql://" + "d" * 20, rows, cols, "customer_balances")]

    @staticmethod
    def _systems(record_type, handles):
        known = {"bc://production/fbd2ba74/customers/aaa@v1": ("bc,filemaker,portal,sage", "A1TEXT11"),
                 "bc://production/ca41a27f/customers/bbb@v1": ("bc,filemaker,portal,sage", "A1TEXT11"),
                 "bc://production/fbd2ba74/customers/ccc@v1": ("bc", "ZZBC01")}
        return {h: known[h] for h in handles if h in known}

    def test_a_customer_sage_also_holds_is_sage_and_opens_the_app_page_once(self):
        shown = "A1TEXT11 owes 11.00 and ZZBC01 7.00."
        got = ae.evidence_items(self._events(), answer=ae.Answered("", shown), environ={},
                                record_systems=self._systems)
        a1 = next(i for i in got if "A1TEXT11" in i["title"])
        self.assertEqual((a1["system"], a1["open_url"]), ("Sage", "/customer/A1TEXT11"))
        self.assertIsNone(a1["external_url"])
        self.assertIn("Sage 300", a1["no_link"])
        self.assertEqual(sum(1 for i in got if "A1TEXT11" in i["title"]), 1)    # two BC copies, one record
        other = next(i for i in got if "ZZBC01" in i["title"])
        self.assertNotEqual(other["system"], "Sage")                         # no Sage copy: as read

    def test_a_failed_lookup_leaves_the_items_as_read(self):
        def broken(record_type, handles):
            raise OSError("db gone")
        got = ae.evidence_items(self._events(), answer=ae.Answered("", "A1TEXT11 owes 11.00."),
                                environ={}, record_systems=broken)
        self.assertTrue(got)
        self.assertTrue(all(i["open_url"] != "/customer/A1TEXT11" for i in got))

    def test_opened_or_searched_bc_customer_without_record_type_resolves_to_sage(self):
        # plx.open / plx.search emit _record_type=None; _bc_record_type infers Customer from
        # bc://.../customers/... so BC test-company customer cards still rewrite to Sage.
        ev = {
            "type": "tool_call",
            "name": "plx.open",
            "arguments": {"citation": self.BC1},
            "result": json.dumps({"citation": self.BC1, "customer_code": "A1TEXT11", "name": "A1 American"}),
        }
        got = ae.evidence_items([ev], answer=ae.Answered("", "A1TEXT11 owes 11.00."),
                                environ={}, record_systems=self._systems)
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["system"], got[0]["open_url"]), ("Sage", "/customer/A1TEXT11"))
        self.assertIsNone(got[0]["external_url"])
        self.assertIn("Sage 300", got[0]["no_link"])

    def test_customer_balances_aggregate_without_source_systems_column_labels_sage(self):
        agg = _sql("sql://" + "e" * 20, [["A1TEXT11", "A1 American", "59670.80"]],
                   ["customer_code", "customer", "overdue"], "customer_balances")
        got = ae.evidence_items([agg], answer=ae.Answered("", "A1TEXT11 owes 59,670.80."),
                                environ={})
        self.assertEqual([i["system"] for i in got], ["Sage"])

    def test_record_systems_finder_matches_secondary_bc_company_handle_in_party_handles(self):
        from unittest import mock

        class _FakeCursor:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

        class _FakePg:
            def __init__(self):
                self.queries = []

            def execute(self, stmt, params=None):
                self.queries.append((str(stmt), params))
                if params is None:
                    return _FakeCursor([])
                return _FakeCursor([(
                    "bc://production/fbd2ba74/customers/aaa@v9",
                    [
                        "bc://production/fbd2ba74/customers/aaa@v9",
                        "bc://production/ca41a27f/customers/bbb@v9",
                    ],
                    "bc,filemaker,portal,sage",
                    "A1TEXT11",
                )])

            def rollback(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        pg = _FakePg()

        class _FakePool:
            def connection(self):
                return pg

        with mock.patch("operator_api.assist_routes._pool", return_value=_FakePool()):
            finder = ae.record_systems_finder(object())
        self.assertIsNotNone(finder)
        got = finder("Customer", [self.BC2])
        self.assertEqual(got, {self.BC2: ("bc,filemaker,portal,sage", "A1TEXT11")})
        self.assertTrue(any("party_handles" in q for q, _ in pg.queries))


class WholeResultMarkTests(unittest.TestCase):
    """Live 12-09: "- Sage AP invoice: sql://<id>" lost its ref and read "Sage AP invoice:"."""

    def test_a_bare_result_ref_is_a_mark_to_the_whole_result(self):
        from operator_api import ask_refs
        events = [_sql(RID, PO_ROWS, COLS, "purchase_orders")]
        text = f"Sources:\n- Sage AP invoice: {RID}\n- PO lines {RID}."
        shown = ask_refs.render(text, events).text
        self.assertNotIn("sql://", shown)
        self.assertIn("- Sage AP invoice:", shown)
        got = _items(events, ask_refs.canonical(text, events), shown)
        self.assertEqual(len(got), 3)
        self.assertTrue(all("Sage AP invoice:" in i["why"] for i in got))

    def test_a_result_the_session_never_read_is_left_out(self):
        from operator_api import ask_refs
        events = [_sql(RID, PO_ROWS, COLS, "purchase_orders")]
        text = "- Other: sql://" + "f" * 20
        got = _items(events, ask_refs.canonical(text, events), "Other")
        self.assertFalse(any("Other" in str(i.get("why")) for i in got))
