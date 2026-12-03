"""What the model is shown of a tool result (``operating.model_view``), at the session gate's
boundary: the client gets a compact copy that says what it cut and how to read the whole;
the run gets every result back whole (``restore``)."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from operating import agent_session, model_view as mv

HANDLE = ("graph-mail://29e05178-0bd1-49b9-be6e-b01be1975f70/AAkALgAAAAAAHYQDEapmEc2byACqAC"
          "-EWg0Adt0tirioBUGAxAh_WJGUtQAJp3SRDgAA@CQAAABYAAAB23S2KuKgFQYDECH5YkZS1AAmgReXQ")
LINK = ("https://can01.safelinks.protection.outlook.com/?url=https%3A%2F%2Fwww.example.com%2F"
        "&data=05%7C02%7Cx%40example.com%7C20df3cf34f514c6c188008df4ca0ab3e%7C0%7C0")


def _env(text, cite=HANDLE):
    return {"untrusted_text": text, "origin": {"citation": cite}}


def _hit(n, body):
    cite = f"{HANDLE}{n}"
    return {"citation": cite, "ref": f"graph-mail://r.{n:010d}", "kind": "email",
            "title": _env(f"RE: order {n}", cite), "date": "2026-12-01T10:00:00Z",
            "sender": {"address": _env("someone@example.com", cite), "sender_class": "external"},
            "snippet": _env(body, cite), "direction": "from_them"}


def _search(hits):
    return {"documents": hits, "completeness": {"next_cursor": "c2"}}


class Search(unittest.TestCase):
    def test_long_snippet_is_an_excerpt_saying_its_whole_length_and_how_to_read_it(self):
        body = ("Payment of 5,000 goes out Friday. " + LINK + " ") * 20
        whole = _search([_hit(1, body)])
        view = mv.ModelView()
        shown = view.value("plx.search", whole)
        snip = shown["documents"][0]["snippet"]
        self.assertLessEqual(len(snip["untrusted_text"]), mv.EXCERPT_CHARS)
        self.assertTrue(snip["truncated"])
        self.assertEqual(snip["chars"], len(body))
        self.assertIn("Payment of 5,000 goes out Friday.", snip["untrusted_text"])
        self.assertNotIn("%7C", snip["untrusted_text"])          # the long link is shortened
        self.assertIn("https://can01.safelinks.protection.outlook.com/…", snip["untrusted_text"])
        note = shown[mv.SHORTENED]
        self.assertEqual(note["texts"], 1)
        self.assertIn("plx.open", note["how"])
        # the citation and ref stay; the origin that only repeated the hit's handle goes
        self.assertEqual(shown["documents"][0]["citation"], f"{HANDLE}1")
        self.assertNotIn("origin", snip)
        self.assertNotIn("origin", shown["documents"][0]["sender"]["address"])
        self.assertEqual(shown["completeness"], whole["completeness"])
        # the whole result is kept, unchanged, under the note's id
        self.assertIs(view.whole[note["id"]], whole)
        self.assertEqual(whole["documents"][0]["snippet"]["untrusted_text"], body)

    def test_an_origin_naming_another_item_is_kept(self):
        hit = _hit(1, "short")
        hit["snippet"] = _env("short", "sharepoint://elsewhere/file.pdf")
        shown = mv.ModelView().value("plx.search", _search([hit]))
        self.assertEqual(shown["documents"][0]["snippet"]["origin"],
                         {"citation": "sharepoint://elsewhere/file.pdf"})

    def test_a_hit_shown_before_with_the_same_text_is_its_handle_title_and_date(self):
        view = mv.ModelView()
        first = view.value("plx.search", _search([_hit(1, "x " * 400), _hit(2, "y")]))
        again = view.value("plx.search", _search([_hit(2, "y"), _hit(3, "z")]))
        self.assertNotIn("shown_before", first["documents"][1])
        stub = again["documents"][0]
        self.assertTrue(stub["shown_before"])
        self.assertEqual(stub["citation"], f"{HANDLE}2")
        self.assertNotIn("snippet", stub)
        self.assertEqual(again[mv.SHORTENED]["shown_before"], 1)
        self.assertEqual(again["documents"][1]["snippet"]["untrusted_text"], "z")
        # the same hit with other text (another query's window) is shown again
        other = view.value("plx.search", _search([_hit(2, "y but another window")]))
        self.assertNotIn("shown_before", other["documents"][0])

    def test_every_hit_stays_in_order_at_1_10_and_60(self):
        for n in (1, 10, 60):
            view = mv.ModelView()
            whole = _search([_hit(i, f"hit {i} " + "w " * 500) for i in range(n)])
            started = time.monotonic()
            shown = view.value("plx.search", whole)
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertEqual([d["citation"] for d in shown["documents"]],
                             [d["citation"] for d in whole["documents"]])
            self.assertEqual(shown[mv.SHORTENED]["texts"], n)
            restored = [{"result": json.loads(json.dumps(shown))}]
            self.assertEqual(mv.restore(restored, view.whole), 0)
            self.assertEqual(restored[0]["result"], whole)


class Sql(unittest.TestCase):
    def rows(self, said):
        return {"result": "sql://abc", "columns": ["nm", "said", "handle"],
                "rows": [{"cite": "sql://abc#row=0",
                          "cells": [{"untrusted_text": "A1 American"},
                                    {"untrusted_text": said}, HANDLE]}],
                "row_count": 1}

    def test_a_long_text_cell_is_an_excerpt_and_says_how_to_read_it_whole(self):
        said = "Working on this payment. " * 60
        shown = mv.ModelView().value("plx.sql", self.rows(said))
        cell = shown["rows"][0]["cells"][1]
        self.assertTrue(cell["truncated"])
        self.assertEqual(cell["chars"], len(said))
        self.assertLessEqual(len(cell["untrusted_text"]), mv.EXCERPT_CHARS)
        self.assertEqual(shown["rows"][0]["cells"][0], {"untrusted_text": "A1 American"})
        self.assertEqual(shown["rows"][0]["cells"][2], HANDLE)
        self.assertIn('"column"', shown[mv.SHORTENED]["how"])

    def test_a_short_result_is_the_same_object(self):
        whole = self.rows("short")
        self.assertIs(mv.ModelView().value("plx.sql", whole), whole)

    def test_a_whole_cell_read_is_never_cut(self):
        whole = {"result": "sql://abc", "cite": "sql://abc#row=0", "column": "said",
                 "cell": {"untrusted_text": "z" * 20000}, "chars": 20000, "next": None}
        self.assertIs(mv.ModelView().value("plx.sql", whole), whole)

    def test_an_origin_only_change_is_still_restored_whole(self):
        view = mv.ModelView()
        whole = _search([_hit(1, "short")])
        shown = view.value("plx.search", whole)
        self.assertNotIn("origin", shown["documents"][0]["snippet"])
        events = [{"result": json.loads(json.dumps(shown))}]
        self.assertEqual(mv.restore(events, view.whole), 0)
        self.assertEqual(events[0]["result"], whole)

    def test_the_answer_gate_and_other_tools_reach_the_model_as_sent(self):
        # 12-03 lander: plx.case_get's claims lost their envelope origins (the client
        # read {'untrusted_text': 'stated'} for 'stated') and nothing restored them
        gate = {"outcome": "answered", "claims": [
            {"name": {"untrusted_text": "stated",
                      "origin": {"citation": "workbench://plx.case_get"}},
             "citations": ["@ABC1"]}]}
        view = mv.ModelView()
        for tool in ("plx.case_get", "plx.open", "plx.read", "plx.po_lifecycle"):
            self.assertIs(view.value(tool, gate), gate)
        result = {"content": [{"type": "text", "text": json.dumps(gate)}],
                  "structuredContent": gate, "isError": False}
        self.assertIs(view.result("plx.case_get", result), result)

    def test_errors_and_unknown_tools_pass_untouched(self):
        view = mv.ModelView()
        err = {"error": {"code": "invalid_request", "message": "x" * 5000}}
        self.assertIs(view.value("plx.sql", err), err)
        other = {"text": "q" * 5000}
        self.assertIs(view.value("plx.open", other), other)
        failed = {"content": [{"type": "text", "text": "{}"}], "isError": True}
        self.assertIs(view.result("plx.search", failed), failed)


class Restore(unittest.TestCase):
    def test_a_result_no_longer_kept_is_said_never_silently_left_short(self):
        view = mv.ModelView(most=1)
        a = view.value("plx.search", _search([_hit(1, "a " * 400)]))
        b = view.value("plx.search", _search([_hit(2, "b " * 400)]))
        events = [{"result": a}, {"result": b}, {"result": {"plain": 1}}]
        self.assertEqual(mv.restore(events, view.whole), 1)
        self.assertTrue(events[0][mv.RESTORE_MISSED])
        self.assertEqual(events[1]["result"]["documents"][0]["snippet"]["untrusted_text"],
                         "b " * 400)
        self.assertEqual(events[2], {"result": {"plain": 1}})


class Gate(unittest.TestCase):
    HOST = textwrap.dedent("""
        import json, sys
        body = sys.argv[1]
        for line in sys.stdin:
            m = json.loads(line)
            if "id" not in m:
                continue
            value = {"documents": [{"citation": "graph-mail://x/1", "kind": "email",
                     "snippet": {"untrusted_text": body,
                                 "origin": {"citation": "graph-mail://x/1"}}}]}
            r = {"content": [{"type": "text", "text": json.dumps(value)}],
                 "structuredContent": value, "isError": False}
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}) + "\\n")
            sys.stdout.flush()
    """)

    def run_gate(self, view):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / "host.py"
            host.write_text(self.HOST, encoding="utf-8")
            out = io.StringIO()
            calls = "".join(json.dumps({"jsonrpc": "2.0", "id": n, "method": "tools/call",
                                        "params": {"name": "plx.search",
                                                   "arguments": {"query": "x"}}}) + "\n"
                            for n in (1, 2))
            agent_session.serve_gate(["plx.search"], [sys.executable, str(host), "b " * 2000],
                                     Path(tmp) / "refused.jsonl", stdin=io.StringIO(calls),
                                     stdout=out, view=view)
            return [json.loads(line)["result"] for line in out.getvalue().splitlines()]

    def test_the_client_gets_the_compact_copy_and_the_run_gets_the_whole(self):
        view = mv.ModelView()
        got = self.run_gate(view)
        self.assertEqual(len(got), 2)
        first = json.loads(got[0]["content"][0]["text"])
        self.assertEqual(first, got[0]["structuredContent"])
        self.assertLessEqual(len(first["documents"][0]["snippet"]["untrusted_text"]),
                             mv.EXCERPT_CHARS)
        stats = view.stats()
        self.assertEqual((stats["results"], stats["shortened"]), (2, 2))
        self.assertLess(stats["shown_chars"] * 4, stats["whole_chars"])
        second = json.loads(got[1]["content"][0]["text"])
        self.assertTrue(second["documents"][0]["shown_before"])
        events = [{"type": "tool_call", "name": "plx.search", "result": first},
                  {"type": "tool_call", "name": "plx.search", "result": second}]
        self.assertEqual(mv.restore(events, view.whole), 0)
        for event in events:
            self.assertEqual(event["result"]["documents"][0]["snippet"]["untrusted_text"],
                             "b " * 2000)
            self.assertNotIn(mv.SHORTENED, event["result"])

    def test_a_gate_without_a_view_sends_every_result_as_the_host_did(self):
        got = self.run_gate(None)
        body = json.loads(got[0]["content"][0]["text"])
        self.assertEqual(body["documents"][0]["snippet"]["untrusted_text"], "b " * 2000)


if __name__ == "__main__":
    unittest.main()
