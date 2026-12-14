"""The app's Ask on the scoreboard's agent path (``operator_api.agent_ask``) over the
console's fixture world, the session a scripted Claude Code stream (injected-transport):
the reader's own host and the card prompt, progress streamed as the session runs, the
answer only what the session's answer gate passed, sources opened only for this reader,
the hard cap answering partial or "still working", the late-PO list from the data Home
shows, the reader identity failing closed, and the source page showing the field that
ties a migrated purchase order to the number asked about."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from evals import runner
from operating import proactive_engine
from operator_api import agent_ask as aa
from operator_api import backend as be
from operator_api import models as m
from operator_api.tests.test_backend_fixture import OPS, Served, events
from operator_api.workspace import case_console
from operator_api.workspace import object_workspace as objects
from operator_api.tests import case_fixtures

def tool_use(n, name, arguments):
    return {"type": "assistant", "message": {"content": [{
        "type": "tool_use", "id": f"t{n}", "name": runner.mcp_tool_name(name),
        "input": arguments}]}}


def tool_result(n, result):
    return {"type": "user", "message": {"content": [{
        "type": "tool_result", "tool_use_id": f"t{n}", "content": json.dumps(result)}]}}


def envelope(text):
    return {"origin": {"citation": "workbench://plx.case_get"}, "untrusted_text": text}


def decision(handle, value, *, outcome="answered", text=None):
    """A gate decision as ``plx.case_get`` answer mode returns it (envelopes and all)."""
    claim = {"id": "m1", "check": {"status": "passed", "failures": []},
             "citations": [envelope(handle)],
             "text": envelope(f"The order status is {value}."),
             "value_claims": [{"citation": handle, "field": "row.status", "kind": "text",
                               "value": {"origin": {"citation": handle},
                                         "untrusted_text": value}}]}
    return {"outcome": outcome, "claims": [claim], "unsupported_claims": [],
            "answerability": {"state": "answerable"},
            "reply": {"text": envelope(text or f"The order status is {value}.")}}


class ScriptedSession:
    """A Claude Code session's stream: each line handed to ``on_line`` with a pause, then
    the run ``parse_stream_json`` makes of it (as ``ClaudeCodeAgent`` returns it)."""

    gates_final_reply = True

    def __init__(self, on_line, lines, final_text, *, stopped=False, pause=0.05,
                 seen=None):
        self.on_line, self.lines, self.final_text = on_line, lines, final_text
        self.stopped, self.pause, self.seen = stopped, pause, seen

    def run(self, prompt, host):
        if self.seen is not None:
            self.seen.update(prompt=prompt, host=host)
        for line in self.lines:
            self.on_line(json.dumps(line) + "\n")
            time.sleep(self.pause)
        run = runner.parse_stream_json([json.dumps(line) for line in self.lines],
                                       ["plx.find", "plx.object", "plx.case_get"])
        events = [{**event, "type": "tool_call"} for event in run.events]
        usage = {"subtype": "timeout", "is_error": True} if self.stopped else {}
        return runner.AgentRun(events, "" if self.stopped else self.final_text, usage, {})




def answer_block(handle, value, extra_text=""):
    return ("```json\n" + json.dumps({
        "format": "plx-eval-answer/v1", "answerability": "answerable",
        "text": f"The order status is {value}.{extra_text}",
        "values": [{"name": "order_status", "value": value,
                    "citations": [{"l1_handle": handle, "field_path": "row.status"}]}],
        "gaps": [{"state": "unknown", "subject": "receipt_date",
                  "reason": "no_receipt_recorded"}]}) + "\n```")


class AgentPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="app-agent-ask-"))
        cls.state = cls.tmp / "state"
        case_fixtures.seed(cls.state, "plx")
        store = cls.state / case_console.ONTOLOGY_FILE
        objects.project_mirror(cls.state, store)
        proactive_engine.after_build(store)
        cls.ops = Served(cls.state, OPS, cls.tmp / "ops-app")
        cls.outsider = Served(cls.state, ["staff:outsider"], cls.tmp / "outsider-app")
        # a purchase order's source the ops reader may read (the briefing's: Home's late list
        # is the model's pinned answer since 12-09, none asked here)
        items = cls.ops.client.get("/api/briefing").json()["items"]
        cls.handle = next(i["sources"][0]["handle"] for i in items
                          if i.get("object_type") == "PurchaseOrder" and i.get("sources"))

    @classmethod
    def tearDownClass(cls):
        cls.ops.stop()
        cls.outsider.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def use(self, served, make_session, seconds=60):
        backend = served.app.state.backend
        hosts = []

        def host_for(session):
            hosts.append(session)
            return SimpleNamespace(close=lambda: None)
        backend.agent_ask = aa.AgentAsk(seconds=seconds, host_for=host_for,
                                        agent_for=make_session)
        self.addCleanup(setattr, backend, "agent_ask", None)
        return hosts


    def ask(self, served, question, attachments=()):
        started = time.monotonic()
        seen = []
        body = {"question": question, **({"attachments": list(attachments)}
                                         if attachments else {})}
        with served.client.stream("POST", "/api/ask", json=body) as reply:
            self.assertEqual(reply.status_code, 200)
            buffer = ""
            for chunk in reply.iter_text():
                buffer += chunk
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    seen.append((events(block)[0], time.monotonic() - started))
        return seen





    def setUp(self):
        # the work log keeps Asks only while the people exclusion decides (fail closed)
        from operator_api.tests.test_work_log import Guard
        self.guard = Guard()
        for served in (self.ops, self.outsider):
            store = served.app.state.work_log
            self.addCleanup(setattr, store, "guard", store.guard)
            store.guard = lambda: self.guard










    def test_progress_names_plain_steps_never_an_identifier_or_a_tool(self):
        """The one Ask path streams plain-words steps as the session reads (no tool name,
        id, handle or argument). (The gate-checked verdict and the refused-source reader of
        the old agent path are gone with it: the permission door now sits in the tools.)"""
        status = "Overdue"
        po = "PurchaseOrder:bc.purchase_orders:x-1"
        lines = [tool_use(1, "plx.object", {"object_id": "Receipt:bc.purchase_receipts:r-9"}),
                 tool_result(1, {"object_id": "Receipt:bc.purchase_receipts:r-9"}),
                 tool_use(2, "plx.documents", {"object_id": po,
                                               "query": "order confirmation"}),
                 tool_result(2, {"documents": [{"kind": "email", "citation": "x"}]}),
                 tool_use(3, "plx.sql", {"sql": "select 1"}),
                 tool_result(3, {"row_count": 1, "views": []})]
        prose = f"The order status is {status}.\n\n" + answer_block(self.handle, status)
        self.use(self.ops, lambda on_line: ScriptedSession(on_line, lines, prose, pause=0.4))
        got = self.ask(self.ops, "What did the supplier confirm for PO 90412?")
        for (name, data), _ in got:
            m.ASK_EVENTS[name].model_validate(data)
        steps = [data["message"] for (name, data), _ in got if name == "status"]
        self.assertIn("Reading PO 90412", steps)
        for step in steps:   # never a tool name, an id, a handle or an argument
            for internal in ("plx.", "plx_", "://", ":bc.", "x-1", "r-9", "order confirmation"):
                self.assertNotIn(internal, step)






    def test_only_the_unqualified_list_question_reads_as_the_late_list(self):
        # plx.find's home mode (``mcp_portfolio.late_list_words``): the one late-list
        # grammar left; the Ask's ready late list is routed by the front door's reading
        from operating.mcp_portfolio import late_list_words
        for asked in ("Which purchase orders are late?", "which POs are late",
                      "What's late?", "late purchase orders", "show me overdue POs",
                      "Are there any POs past due?", "Which POs are late right now?",
                      # chat spellings and typos (demo rehearsal 2026-10-31)
                      "wat r the late pos", "any late pos rn?", "late purchse ordres",
                      "whats overdue atm", "any late p.o.s?"):
            self.assertTrue(late_list_words(asked), asked)
        for asked in ("Why is our latest PO late?", "Which of Acme's POs are late?",
                      "Which POs from Thames Chemicals are late?",
                      "Show POs that are not late", "Which POs were late last quarter?",
                      "Which POs will be late next week?", "Which open POs are late?",
                      "Which purchase orders are late for PO5455?",
                      "Which purchase orders did we receive?",
                      "Which of Maria's purchase orders are overdue?",
                      f"is {case_fixtures.PO_NUMBER} late?", "Are POs 12 and 14 late?",
                      "which of our late purchase orders has the vendor confirmed a "
                      "delivery date for?", "older late pos", "any late pos from dsm rn?",
                      "wat r the late pos not confirmed"):
            self.assertFalse(late_list_words(asked), asked)








    def test_original_reads_are_capped_and_a_failing_host_is_a_logged_500(self):
        backend = self.ops.app.state.backend
        reader = SimpleNamespace(key="a")
        other = SimpleNamespace(key="b")
        with mock.patch.object(be, "ORIGINAL_READ_WAIT", 0.05):
            with backend._original_reads(reader), backend._original_reads(reader):
                with self.assertRaises(be.errors.UserFacing):   # a third for one reader
                    with backend._original_reads(reader):
                        pass
                with backend._original_reads(other), backend._original_reads(other):
                    with self.assertRaises(be.errors.UserFacing):   # five overall
                        with backend._original_reads(SimpleNamespace(key="c")):
                            pass
            with backend._original_reads(reader):   # released again
                pass

        def broken(session):
            def call(name, arguments):
                raise RuntimeError("host_session_ended")
            return SimpleNamespace(call=call, close=lambda: None)
        backend.agent_ask = aa.AgentAsk(seconds=30, host_for=broken,
                                        agent_for=lambda on_line: self.fail("no session"))
        self.addCleanup(setattr, backend, "agent_ask", None)
        # a host that failed is the server's failure, not a missing original
        # (followups-1115: only a refusal or RecordNotFound is a 404); nothing of it shown
        with self.assertLogs("operator_api", "ERROR"):
            got = self.ops.client.get("/api/source",
                                      params={"handle": "original://nr-0123456789ab#page=1"})
        self.assertEqual((got.status_code, got.json()["error"]["code"]), (500, "internal"))
        self.assertNotIn("host_session_ended", got.text)

    def test_captured_source_api_keeps_file_text_and_rechecks_each_page(self):
        from operating.ontology_tools_evidence import _envelope
        handle = "sharepoint://b%21DRIVE/01ITEM@%22%7BE%7D%2C1%22"
        first = "α" * 810
        offsets = []

        def call(name, arguments):
            self.assertEqual((name, arguments["citation"]), ("plx.read", handle))
            offset = arguments.get("text_offset", 0)
            offsets.append(offset)
            if offset:
                return {"status": "refused", "error": {"code": "original_not_visible"}}
            return {"status": "resolved", "citation": handle,
                    "content": _envelope(first, handle, "row.content_text", cut=True)}

        backend = self.ops.app.state.backend
        with mock.patch.object(backend, "agent_ask", aa.AgentAsk(
                seconds=30, host_for=lambda session: SimpleNamespace(call=call),
                agent_for=lambda on_line: self.fail("no session"))):
            start = self.ops.client.get("/api/source", params={"handle": handle})
            self.assertEqual(start.status_code, 200)
            self.assertEqual(start.json()["text"], first)
            offset = start.json()["next_offset"]
            self.assertEqual(offset, len(first))
            denied = self.ops.client.get("/api/source", params={"handle": handle,
                                                                "text_offset": offset})
            self.assertEqual(denied.status_code, 404)
            self.assertNotIn(first, denied.text)
        self.assertEqual(offsets, [0, len(first)])

    def test_a_captured_original_opens_only_through_the_readers_host(self):
        backend = self.ops.app.state.backend
        handle = "original://nr-0123456789ab#page=1"
        calls = []

        def host_for(session):
            def call(name, arguments):
                calls.append((session, name, dict(arguments)))
                if arguments["citation"] == handle:
                    return {"status": "resolved", "page": 1,
                            "row": {"filename": "Map.zip", "sha256": "ab" * 32},
                            "text": envelope("The screening process, end to end."),
                            "next_text_offset": 34}
                return {"status": "refused", "error": {"code": "original_not_visible"}}
            return SimpleNamespace(call=call, close=lambda: None)
        backend.agent_ask = aa.AgentAsk(seconds=30, host_for=host_for,
                                        agent_for=lambda on_line: self.fail("no session"))
        self.addCleanup(setattr, backend, "agent_ask", None)
        opened = self.ops.client.get("/api/source", params={"handle": handle})
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(opened.json()["text"], "The screening process, end to end.")
        # read as the page's text under the file's name, paged as the host pages it
        self.assertEqual((opened.json()["kind"], opened.json()["title"],
                          opened.json()["fields"], opened.json()["next_offset"]),
                         ("text", "Map.zip, page 1", None, 34))
        self.assertEqual(calls[-1][1:], ("plx.read", {"citation": handle}))
        self.assertTrue(set(OPS) <= set(calls[-1][0].principals))   # as this reader
        # the reader's host refusing it is not found, never the text
        refused = self.ops.client.get("/api/source",
                                      params={"handle": "original://nr-ffffffffffff"})
        self.assertEqual(refused.status_code, 404)
        self.assertNotIn("screening", refused.text)
        # a SharePoint file the app's runtime cannot open goes the same way
        sp = "sharepoint://b%21DRIVE/01ITEM@%22%7BE%7D%2C1%22"
        calls.clear()
        self.assertEqual(self.ops.client.get("/api/source",
                                             params={"handle": sp}).status_code, 404)
        self.assertEqual(calls[-1][1:], ("plx.read", {"citation": sp}))
        # any other family never reaches the host path
        before = len(calls)
        self.assertEqual(self.ops.client.get(
            "/api/source", params={"handle": "graph-mail://box/AAA@g-1"}).status_code, 404)
        self.assertEqual(len(calls), before)







class MailAttachmentSource(unittest.TestCase):
    """``read_source`` takes a byte-pinned mail attachment handle (the plx.read_document path
    for a mail attachment goes through ``Backend._host_opens`` -> ``read_source``), and only
    as the reader's own host reads it: a reader the capture's gate does not show the parent
    message gets nothing. Nothing here replaces ``read_source`` or ``_host_opens``."""
    PIN = "a" * 64
    HANDLE = "graph-mail://mbx/msg@ck#attachment=AAA&sha256=" + PIN

    class Host:
        def __init__(self, sees_parent):
            self.sees_parent, self.asked = sees_parent, []

        def call(self, tool, arguments):
            self.asked.append((tool, arguments))
            if not self.sees_parent:   # the capture's gate: the parent message is not theirs
                return {"error": {"code": "citation_unresolvable"}}
            return {"status": "resolved", "citation": arguments["citation"]}

    def ask_for(self, sees_parent):
        host = self.Host(sees_parent)
        return aa.AgentAsk(seconds=5, host_for=lambda session: host,
                           agent_for=lambda on_line: self.fail("no session")), host

    def test_a_reader_who_sees_the_parent_message_reads_it_and_one_who_does_not_is_refused(self):
        ask, host = self.ask_for(True)
        self.assertEqual(ask.read_source(object(), self.HANDLE)["status"], "resolved")
        self.assertEqual(host.asked, [("plx.read", {"citation": self.HANDLE})])
        ask, host = self.ask_for(False)
        from operator_api.errors import RecordNotFound
        with self.assertRaises(RecordNotFound):
            ask.read_source(object(), self.HANDLE)

    def test_only_a_byte_pinned_attachment_handle_is_taken_from_mail(self):
        ask, host = self.ask_for(True)
        for bad in ("graph-mail://mbx/msg@ck",                       # a message
                    "graph-mail://mbx/msg@ck#attachment=AAA",         # no pin
                    "graph-mail://mbx/msg@ck#attachment=AAA&sha256=" + "A" * 64,   # not hex
                    "graph-mail://mbx/msg@ck#attachment=AAA&sha256=" + "a" * 63,
                    "graph-mail://mbx/msg@ck#attachment=AAA&sha256=" + self.PIN + "&x=1"):
            with self.subTest(handle=bad), self.assertRaises(KeyError):
                ask.read_source(object(), bad)
        self.assertEqual(host.asked, [])


class ReaderIdentity(unittest.TestCase):
    TENANT = "11111111-1111-4111-8111-111111111111"
    OID = "22222222-2222-4222-8222-222222222222"

    def test_the_ticket_names_the_signed_in_employee_and_fails_closed_otherwise(self):
        employee = SimpleNamespace(kind="employee", tenant_id=self.TENANT, object_id=self.OID)
        session = SimpleNamespace(employee=employee, email="reader@example.com",
                                  portal_user_id="u-7", identities=frozenset())
        self.assertEqual(aa.ticket_claims(session), {
            "uid": "u-7", "email": "reader@example.com", "entraTenantId": self.TENANT,
            "entraObjectId": self.OID})
        for refused in (SimpleNamespace(employee=None, email="x@example.com"),
                        SimpleNamespace(employee=SimpleNamespace(kind="agent"), email="x@y"),
                        SimpleNamespace(employee=employee, email=None, identities=frozenset(
                            {self.OID}), portal_user_id=None)):
            with self.assertRaises(aa.ReaderRefused):
                aa.ticket_claims(refused)
        # no employee: the agent path is not this reader's (the objective box answers)
        self.assertFalse(aa.AgentAsk(state_dir=Path("."), host_config=Path("x"),
                                     secret="s" * 40).serves(SimpleNamespace(employee=None)))
        self.assertIsNone(aa.AgentAsk.from_args(Path("."), None, {}))
        # why it cannot run, as a code (the server logs it and marks its answers)
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "host.json"
            config.write_text("{}", encoding="utf-8")
            secret = {"PLX_WORKBENCH_SESSION_SECRET": "s" * 40}
            self.assertEqual(aa.AgentAsk.missing(None, secret), "no_host_config")
            self.assertEqual(aa.AgentAsk.missing(config, {}), "no_session_secret")
            self.assertEqual(aa.AgentAsk.missing(config, {**secret, "PATH": tmp}),
                             "no_claude_cli")
            self.assertIsNone(aa.AgentAsk.from_args(Path(tmp), config,
                                                    {**secret, "PATH": tmp}))
            cli = Path(tmp) / "claude"
            cli.write_text("#!/bin/sh\n", encoding="utf-8")
            cli.chmod(0o755)
            self.assertIsNone(aa.AgentAsk.missing(config, {**secret, "PATH": tmp}))

    def test_the_agent_and_prompt_are_the_scoreboards(self):
        from operating import agent_session
        from scripts.eval_case_cards import CARD_AGENT
        self.assertEqual(aa.AGENT, CARD_AGENT)
        question = "Which lot did we receive?"
        self.assertEqual(agent_session.ask_prompt(question),
                         runner.build_prompt(runner.UNPINNED_ITEM, question))
        from operating.prose_style import PROSE_STYLE_RULE
        self.assertNotIn(PROSE_STYLE_RULE, runner.build_prompt(runner.UNPINNED_ITEM, question))
        defs = runner._schema()["$defs"]
        self.assertEqual(list(agent_session.QUANTITY_ROLES), defs["quantity_role"]["enum"])
        self.assertEqual(list(agent_session.GAP_STATES), defs["gap_state"]["enum"])


class Streaming(unittest.TestCase):
    def test_lines_arrive_while_the_session_runs_and_the_cap_kills_it(self):
        got = []
        spawn = runner.streaming_spawn(lambda line: got.append((line, time.monotonic())))
        script = ("import sys,time\nfor i in range(3):\n print(i, flush=True)\n"
                  " time.sleep(0.4)\n")
        started = time.monotonic()
        code, out = spawn([sys.executable, "-c", script], ".", {}, 30)
        self.assertEqual((code, out.split()), (0, ["0", "1", "2"]))
        self.assertLess(got[0][1] - started, got[-1][1] - started - 0.5)
        with self.assertRaises(subprocess.TimeoutExpired) as stopped:
            spawn([sys.executable, "-c", "import time\nprint('a', flush=True)\n"
                   "time.sleep(60)"], ".", {}, 1)
        self.assertEqual(stopped.exception.output, "a\n")


class SourcePage(unittest.TestCase):
    def test_captured_file_windows_reassemble_without_clipping_or_repeating(self):
        from operating.ontology_tools_evidence import _envelope
        for handle in (MailAttachmentSource.HANDLE, "sharepoint://drive/item@v1"):
            chunks = ["α" * 720 + "😀", "☃" * 603, "last"]
            offset = 0
            shown = []
            for i, part in enumerate(chunks):
                end = offset + len(part)
                following = end if i < len(chunks) - 1 else None
                got = {"status": "resolved", "citation": handle,
                       "content": _envelope(part, handle, "row.content_text", cut=True)}
                if i:
                    got["text_window"] = {"offset": offset, "chars": len(part),
                                          "total_chars": sum(map(len, chunks)),
                                          "next_offset": following}
                else:
                    got["fields"] = {"row.name": "scan.pdf", "row.note": got["content"]}
                for payload in (got, aa.plain_tree(got)):
                    view = be.source_payload(handle, payload, offset)
                    self.assertEqual((view.text_offset, view.next_offset), (offset, following))
                    self.assertEqual(view.text, part)
                    if not i:
                        self.assertEqual(view.fields["row.note"], part[:500])
                shown.append(view.text)
                offset = end
            self.assertEqual("".join(shown), "".join(chunks))

    def test_capture_slice_requires_same_visible_file_and_valid_window(self):
        from operating.ontology_tools_evidence import _envelope
        handle = MailAttachmentSource.HANDLE
        body = "a" * 650
        envelope = _envelope(body, handle, "row.content_text")
        got = {"status": "resolved", "content": envelope}
        self.assertEqual(be.source_payload(handle, got, 0).text, body)
        self.assertIsNone(be.source_payload(handle, got, 0).next_offset)
        for other in (dict(got, status="changed_since"),
                      dict(got, content=_envelope(body, handle, "row.name")),
                      dict(got, content=_envelope(body, "sharepoint://d/i@v", "row.content_text")),
                      dict(got, text_window={"offset": 0, "chars": 650, "next_offset": 0})):
            view = be.source_payload(handle, other, 0)
            self.assertEqual((view.text, view.next_offset), (body[:500], None))
        hidden = dict(envelope, untrusted_text="", withheld="not_po_like", truncated=True)
        view = be.source_payload(handle, dict(got, content=hidden), 0)
        self.assertEqual((view.text, view.next_offset), ("", None))

    def test_original_text_cursor_without_page_number_and_nested_precedence(self):
        handle = "original://nr-0123456789ab"
        got = {"text": "hello", "next_text_offset": 5}
        self.assertEqual(be.source_payload(handle, got, 0).next_offset, 5)
        got["page"] = {"next_text_offset": None}
        self.assertIsNone(be.source_payload(handle, got, 0).next_offset)

    def test_a_nested_field_tying_the_record_to_the_number_asked_is_shown(self):
        # A Portal PO migrated from FileMaker: its own number is not the one asked about;
        # the FileMaker number it carries sits in a nested field the page used to drop.
        row = {"po_number": "PO-200", "status": "Complete",
               "custom_fields": {"fmPoNumber": "PO#17", "fmGeneratedPoId": 42},
               "lines": [{"sku": "x"}], "note": {"untrusted_text": "hello"}}
        fields = be.record_fields(row)
        self.assertEqual(fields["custom_fields.fmPoNumber"], "PO#17")
        self.assertEqual(fields["custom_fields.fmGeneratedPoId"], "42")
        self.assertEqual(fields["po_number"], "PO-200")
        self.assertEqual(fields["note"], "hello")
        self.assertNotIn("lines", fields)


if __name__ == "__main__":
    unittest.main()


class ProgressWords(unittest.TestCase):
    """``ask_progress``: an unknown, failed or empty read names no source; a verdict the
    reply screen would change is not sent."""

    def test_a_read_that_names_nothing_known_gives_no_source_step(self):
        from operator_api import ask_progress as p
        receipt = {"object_id": "Receipt:bc.purchase_receipts:r-1"}
        self.assertEqual(p.result_step("plx.object", receipt, json.dumps({"ok": 1})),
                         "Reading Business Central receipts")
        self.assertIsNone(p.result_step("plx.object", receipt, "{}", is_error=True))
        self.assertIsNone(p.result_step("plx.object", receipt, json.dumps({"error": "x"})))
        self.assertIsNone(p.result_step("plx.object", receipt, "not json"))
        self.assertIsNone(p.result_step("plx.object", {"object_id": "Secret:hr.pay:1"}, "{}"))
        self.assertIsNone(p.result_step("plx.documents", {}, json.dumps({"documents": []})))
        self.assertIsNone(p.result_step("plx.unknown", receipt, "{}"))
        self.assertEqual(p.call_step("plx.unknown"), "Reading records")
        self.assertEqual(p.result_step("plx.around", {"from": "PurchaseOrder:bc.po:1"},
                                       json.dumps({"objects": [
                                           {"object_id": "Receipt:portal.app_receipt:2"},
                                           {"object_id": "PurchaseOrder:bc.po:1"}]})),
                         "Reading Portal receipts")
        self.assertEqual(p.finding_steps("why is PO 90412 late"), ["Finding PO 90412"])
        self.assertEqual(p.finding_steps("is the soap order late"), [])

    def test_a_verdict_only_from_an_answered_decision_the_screen_keeps(self):
        from operator_api import ask_progress as p
        handle = "api://public.app_purchase_order/x@1-1"
        kept = decision(handle, "Overdue")
        self.assertEqual(p.verdict(kept, "status?"), "The order status is Overdue.")
        self.assertIsNone(p.verdict(decision(handle, "Overdue", outcome="repair"), "q"))
        self.assertIsNone(p.verdict(decision(handle, "Overdue", text="It shipped 999 "
                                             "totes."), "q"))
        self.assertIsNone(p.verdict({**kept, "reply": {"text": ""}}, "q"))
        self.assertEqual(p.citations(kept), [handle])
        uncited = {**kept, "claims": [{**kept["claims"][0], "citations": []}]}
        self.assertIsNone(p.citations(uncited))


class ReplyProseTests(unittest.TestCase):
    def test_the_research_stopped_line_leads_the_answer_never_replaces_it(self):
        """A reply rendered from the gate's decision is only its answer block; a session
        cut short puts the research-stopped line before it. The reader sees the line and
        then the answer's text (11-06: a not-found answer showed the line alone)."""
        from operating.deep_investigation import STOPPED_LINE
        said = "No purchase order for that product from that supplier was found."
        block = "```json\n" + json.dumps({"format": "plx-eval-answer/v1", "text": said}) \
            + "\n```"
        self.assertEqual(aa.reply_prose(STOPPED_LINE + "\n\n" + block, {"text": said}),
                         STOPPED_LINE + "\n\n" + said)
        # the agent's own prose around the block stays the reply
        own = STOPPED_LINE + "\n\nThe order shipped on Monday.\n\n" + block
        self.assertEqual(aa.reply_prose(own, {"text": said}),
                         STOPPED_LINE + "\n\nThe order shipped on Monday.")
        self.assertEqual(aa.reply_prose(block, {"text": said}), said)
        # the answer's text saying it stopped itself is said once
        own_stop = "I stopped researching at the time limit; the lots were not checked."
        self.assertEqual(aa.reply_prose(STOPPED_LINE + "\n\n" + block, {"text": own_stop}),
                         own_stop)


class AuthDetectionAndWarmProcessTests(unittest.TestCase):
    def test_no_tool_prose_is_not_a_provider_diagnostic_on_explicit_success(self):
        clean = {"subtype": "success", "is_error": False}
        for text, failure in (("The prompt is too long.", "context_full"),
                              ("The service reported a rate limit.", "usage_limit"),
                              ("The request was unauthorized.", "sign_in")):
            with self.subTest(text=text):
                self.assertIsNone(aa.session_failure(text, clean, [], None))
                self.assertIsNone(aa.session_failure(text, dict(clean, exit_code=0), [], None))
                for usage in ({}, {"subtype": "success"}, dict(clean, is_error=True),
                              dict(clean, exit_code=1)):
                    self.assertEqual(aa.session_failure(text, usage, [], None), failure)
        self.assertEqual(aa.session_failure("  ", clean, [], None), "error")

    def test_auth_text_and_session_failure_match_oauth_401_variants(self):
        for msg in (
            "OAuth access token has expired",
            "Please re-authenticate to continue.",
            "Your token has expired",
            "token expired",
            'API Error: 401 {"type":"error","error":{"type":"authentication_error"}}',
            "HTTP 401 Unauthorized",
            "401 oauth token invalid",
        ):
            self.assertEqual(
                aa.session_failure(msg, {"is_error": True, "exit_code": 1}, [], None),
                "sign_in",
                msg,
            )
        # Normal answer mentioning 401 with no error does not false-positive
        self.assertIsNone(
            aa.session_failure("There are 401 open cases.", {"is_error": False}, [], None)
        )

    def test_warm_process_closes_and_marks_dead_on_error_result(self):
        import io
        from operating import agent_session

        class _FakeChild:
            def __init__(self) -> None:
                self.stdin = io.StringIO()
                self.stdout = io.StringIO(
                    json.dumps({"type": "result", "is_error": True,
                                "result": "OAuth access token has expired"}) + "\n"
                )
                self.returncode = 0
                self.pid = 99999

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        child = _FakeChild()
        with mock.patch("subprocess.Popen", return_value=child):
            proc = agent_session.WarmProcess(["claude"], "/tmp", {})
            rc, out = proc.turn("hello", 10)
        self.assertEqual(rc, 1)
        self.assertTrue(proc.dead)
        self.assertIn("OAuth access token has expired", out)
        with self.assertRaises(agent_session.ToolsUnattached):
            proc.turn("retry on dead proc", 10)
