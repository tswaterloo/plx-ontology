"""Pre-reads before the model's first turn (Ask spec 19 S2, A1): deterministic
``plx.sql`` name-finder and record-card reads placed in the result store before the
model writes its first token."""
from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from operating import open_refs, session_prefetch
from operating.agent_session import AgentRun, HostGate, HostPool, LocalTool, PrereadJob
from operator_api import ask_legs, ask_preread, ask_refs, record_state_tools, simple_ask as sa


CARD_RES = {
    "result": "sql://11111111111111111111",
    "scope": "record PO100523; 1 of 1 rows shown",
    "columns": ["hop", "direction", "type", "handle", "label", "facts"],
    "rows": [{"cite": "sql://11111111111111111111#row=0",
              "cells": ["0", "start", "PurchaseOrder", "api://po/100523", "PO100523",
                        '{"status":"open","total":1250}']}],
    "row_count": 1,
    "profile": {"rows": 1, "shown": 1},
    "views": ["records", "record_links"],
    "as_of": "2026-11-24T18:00:00+00:00",
    "card": {"records_named": 1, "messages": 0},
}
NAMES_RES = {
    "result": "sql://22222222222222222222",
    "scope": "names: 'croda'; 1 of 1 rows shown",
    "columns": ["kind", "status", "blocked", "active", "n", "kind_total", "example"],
    "rows": [{"cite": "sql://22222222222222222222#row=0",
              "cells": ["supplier", "active", "(none)", "-", "1", "1", "Croda Canada"]}],
    "row_count": 1,
    "profile": {"rows": 1, "shown": 1},
    "views": ["suppliers"],
    "as_of": "2026-11-24T18:00:00+00:00",
}


class ReadsForTest(unittest.TestCase):
    def test_codes_and_names_produce_record_and_names_reads(self):
        reads = ask_preread.reads_for("What is the status of PO100523 from Croda?")
        self.assertIn(("plx.sql", {"record": "PO100523"}), reads)
        self.assertIn(("plx.sql", {"names": "Croda"}), reads)

    def test_context_record_is_included_without_duplication(self):
        reads = ask_preread.reads_for("is this late?", context_record="PurchaseOrder:bc:PO100523")
        self.assertEqual(reads, [("plx.sql", {"record": "PO100523", "type": "PurchaseOrder"})])
        reads_h = ask_preread.reads_for("status?", context_record="api://po/100523")
        self.assertEqual(reads_h, [("plx.sql", {"record": "api://po/100523"})])

    def test_general_question_with_no_names_runs_no_prereads(self):
        self.assertEqual(ask_preread.reads_for("how many late purchase orders are open right now?"), [])
        self.assertEqual(ask_preread.reads_for("   "), [])

    def test_prompt_section_summarizes_oversized_result_with_paging_pointer(self):
        big = {**CARD_RES, "rows": [{"cite": f"sql://11111111111111111111#row={i}",
                                     "cells": ["0", "start", "PurchaseOrder", "x" * 200, "PO1", "{}"]}
                                    for i in range(400)]}
        ev = {"type": "tool_call", "name": "plx.sql", "arguments": {"record": "PO100523"},
              "result": big, "is_error": False, "prefetched": True}
        sec = ask_preread.prompt_section([ev], max_chars=2000)
        self.assertIn("sql://11111111111111111111", sec)
        self.assertIn('"rows_in_store":true', sec)
        self.assertIn('"offset":0', sec)

    def test_error_and_not_found_prereads_are_filtered_out(self):
        bad = {"type": "tool_call", "name": "plx.sql", "arguments": {"record": "NOPE1"},
               "result": {"error": {"code": "not_found", "message": "missing"}},
               "is_error": False, "prefetched": True}
        ok = {"type": "tool_call", "name": "plx.sql", "arguments": {"names": "Croda"},
              "result": NAMES_RES, "is_error": False, "prefetched": True}
        self.assertEqual(len(ask_preread.valid_events([bad, ok])), 1)

    def test_reads_for_shares_one_definition_with_session_prefetch_and_has_no_regex(self):
        q = "What is the status of PO100523 from Croda?"
        self.assertEqual(ask_preread.reads_for(q), session_prefetch.sql_reads(q))
        src = Path(ask_preread.__file__).read_text(encoding="utf-8")
        self.assertNotIn("re.compile", src)

    def test_both_paths_see_the_same_bare_number_leads(self):
        q = "what is 100523?"
        first = session_prefetch.first_reads(q)
        sql = ask_preread.reads_for(q)
        find_queries = [a["query"] for n, a in first if n == "plx.find" and "query" in a]
        sql_records = [a["record"] for n, a in sql if n == "plx.sql" and "record" in a]
        self.assertEqual(find_queries, ["100523"])
        self.assertTrue(sql_records)
        self.assertTrue(any("100523" in r for r in sql_records), sql_records)

    def test_prompt_section_reports_failed_and_skipped_prereads_to_the_model(self):
        sec = ask_preread.prompt_section(
            [],
            failed=[("plx.sql", {"record": "NOPE1"}, "not_found: missing")],
            skipped=[("plx.sql", {"names": "Croda"}, "still running in background")],
        )
        self.assertIn("NOPE1", sec)
        self.assertIn("not_found: missing", sec)
        self.assertIn("Croda", sec)
        self.assertIn("still running in background", sec)


class NonBlockingAndCancelPrereadTest(unittest.TestCase):
    def test_slow_preread_runs_alongside_turn_without_serial_stall(self):
        script = textwrap.dedent("""
            import json, sys, time
            for line in sys.stdin:
                msg = json.loads(line)
                m = msg.get("method")
                if m == "initialize":
                    out = {"jsonrpc": "2.0", "id": msg["id"],
                           "result": {"protocolVersion": "2024-11-05", "capabilities": {},
                                      "serverInfo": {"name": "stub", "version": "1"}}}
                elif m == "tools/call":
                    args = msg["params"]["arguments"]
                    if args.get("names") == "SlowCo":
                        time.sleep(2.0)
                    body = {"result": "sql://aaaaaaaaaaaaaaaaaaaa", "columns": ["k"],
                            "rows": [{"cite": "sql://aaaaaaaaaaaaaaaaaaaa#row=0",
                                      "cells": [args.get("record") or args.get("names")]}],
                            "row_count": 1, "views": ["records"]}
                    out = {"jsonrpc": "2.0", "id": msg["id"],
                           "result": {"content": [{"type": "text", "text": json.dumps(body)}],
                                      "isError": False}}
                else:
                    continue
                sys.stdout.write(json.dumps(out) + "\\n")
                sys.stdout.flush()
        """)
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "stub.py"
            stub.write_text(script, encoding="utf-8")
            gate = HostGate(
                ["plx.sql"],
                {"command": sys.executable, "args": [str(stub)]},
                Path(tmp),
                log=Path(tmp) / "refused.jsonl",
                ready=True,
            )
            try:
                self.assertIsNone(gate.host_ready(5.0))
                t0 = time.monotonic()
                job = gate.start_reads([("plx.sql", {"record": "PO100523"}),
                                        ("plx.sql", {"names": "SlowCo"})])
                job.wait(0.25)
                elapsed = time.monotonic() - t0
                # returns right after the brief window instead of stalling for 2+ seconds
                self.assertLess(elapsed, 1.0)
                events, failed, skipped = job.snapshot()
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["arguments"], {"record": "PO100523"})
                self.assertEqual(failed, [])
                self.assertEqual(len(skipped), 1)
                self.assertEqual(skipped[0][1], {"names": "SlowCo"})
                self.assertIn("still running in background", skipped[0][2])
                # serve_gate lookup sees the in-flight SlowCo read and joins it
                joined = gate._lookup_preread("plx.sql", {"names": "SlowCo"})
                self.assertIsNotNone(joined)
                done_ev, get_raw = joined
                self.assertTrue(done_ev.wait(5.0))
                self.assertIsNotNone(get_raw())
            finally:
                gate.finish(None)

    def test_cancel_wakes_wait_immediately_and_skips_unstarted_reads(self):
        cancel = threading.Event()
        cancel.set()
        batch = ask_preread.start_on_session(
            SimpleNamespace(start_preread=lambda reads, cancel=None: self.fail("should not start")),
            [("plx.sql", {"record": "PO100523"})],
            cancel=cancel,
        )
        self.assertEqual(batch.events, [])
        self.assertEqual(len(batch.skipped), 1)
        self.assertIn("cancelled", batch.skipped[0][2])

        # mid-wait cancel wakes PrereadJob.wait immediately
        job = PrereadJob([("plx.sql", {"record": "PO100523"})])
        c2 = threading.Event()
        threading.Timer(0.05, c2.set).start()
        t0 = time.monotonic()
        finished = job.wait(5.0, cancel=c2)
        self.assertFalse(finished)
        self.assertLess(time.monotonic() - t0, 0.5)


class WarmPrereadTest(unittest.TestCase):
    def test_warm_turn_runs_prereads_before_first_turn_and_resolves_refs_without_legs_repair(self):
        seen = {}
        emitted: list[tuple[str, dict]] = []

        class FakeSession:
            alive = True

            def preread(self, reads):
                seen["prereads"] = list(reads)
                return [
                    {"seq": 0, "type": "tool_call", "name": "plx.sql",
                     "arguments": {"record": "PO100523"}, "result": CARD_RES,
                     "is_error": False, "prefetched": True},
                    {"seq": 1, "type": "tool_call", "name": "plx.sql",
                     "arguments": {"names": "Croda"}, "result": NAMES_RES,
                     "is_error": False, "prefetched": True},
                ]

            def turn(self, prompt, on_line=None, cancel=None, **kw):
                seen["prompt"] = prompt
                seen.setdefault("turns", 0)
                seen["turns"] += 1
                # simulate streaming a reference to the pre-read result on turn 1
                if on_line is not None:
                    on_line(json.dumps({"type": "stream_event", "event": {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta",
                                  "text": "Found {{sql://22222222222222222222#row=0.example}}."}}}))
                    on_line(json.dumps({"type": "stream_event", "event": {
                        "type": "content_block_stop"}}))
                return AgentRun(
                    events=[],
                    final_text="PO100523 for {{sql://22222222222222222222#row=0.example}} "
                               "has {{count(sql://11111111111111111111)}} row.",
                    usage={"subtype": "success"})

            def close(self):
                pass

        warm = sa.WarmSessions()
        old = sa.WARM
        sa.WARM = warm
        try:
            asker = SimpleNamespace(
                _reader_key=lambda s: "r1",
                _scope_digest=lambda s: "d1",
                _start_digest=lambda s: "s1",
                _host_for=lambda s: SimpleNamespace(close=lambda: None),
                _agent_for=lambda on: SimpleNamespace(
                    open_session=lambda h, prestart=False: FakeSession()),
            )
            ran = sa.run(asker, object(), "Status of PO100523 from Croda?",
                         emit=lambda k, d: emitted.append((k, dict(d))),
                         conversation="conv-1", tools=[sa.legs_tool()])
        finally:
            sa.WARM = old
            warm.close_all()

        self.assertIn(("plx.sql", {"record": "PO100523"}), seen["prereads"])
        self.assertIn(("plx.sql", {"names": "Croda"}), seen["prereads"])
        self.assertIn(ask_preread.HEADING, seen["prompt"])
        self.assertIn("sql://11111111111111111111", seen["prompt"])
        self.assertIn("sql://22222222222222222222", seen["prompt"])
        # answered in 1 turn with no NO_LEGS repair triggered by prefetched reads
        self.assertEqual(seen["turns"], 1)
        self.assertEqual(ran.text, "PO100523 for Croda Canada has 1 row.")
        self.assertEqual(ran.unverified, [])
        # streamed text resolved the pre-read reference cleanly during turn 1
        streamed_texts = [d["text"] for k, d in emitted if k == "text"]
        self.assertTrue(any("Croda Canada" in t for t in streamed_texts), streamed_texts)
        # repair_part ignores prefetched-only events
        self.assertIsNone(ask_legs.repair_part(ask_legs.ledger(ran.events), ran.events))


class HostGateRunReadsTest(unittest.TestCase):
    def test_host_gate_run_reads_executes_before_client_connects_through_early_start(self):
        script = textwrap.dedent("""
            import json, sys
            for line in sys.stdin:
                msg = json.loads(line)
                m = msg.get("method")
                if m == "initialize":
                    out = {"jsonrpc": "2.0", "id": msg["id"],
                           "result": {"protocolVersion": "2024-11-05", "capabilities": {},
                                      "serverInfo": {"name": "stub", "version": "1"}}}
                elif m == "tools/call":
                    args = msg["params"]["arguments"]
                    body = {"result": "sql://aaaaaaaaaaaaaaaaaaaa", "columns": ["k"],
                            "rows": [{"cite": "sql://aaaaaaaaaaaaaaaaaaaa#row=0",
                                      "cells": [args.get("record") or args.get("names")]}],
                            "row_count": 1, "views": ["records"]}
                    out = {"jsonrpc": "2.0", "id": msg["id"],
                           "result": {"content": [{"type": "text", "text": json.dumps(body)}],
                                      "isError": False}}
                else:
                    continue
                sys.stdout.write(json.dumps(out) + "\\n")
                sys.stdout.flush()
        """)
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "stub.py"
            stub.write_text(script, encoding="utf-8")
            gate = HostGate(
                ["plx.sql"],
                {"command": sys.executable, "args": [str(stub)]},
                Path(tmp),
                log=Path(tmp) / "refused.jsonl",
                ready=True,
            )
            try:
                self.assertIsNone(gate.host_ready(5.0))
                events = gate.run_reads([("plx.sql", {"record": "PO100523"})])
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["name"], "plx.sql")
                self.assertTrue(events[0]["prefetched"])
                self.assertEqual(events[0]["result"]["result"], "sql://aaaaaaaaaaaaaaaaaaaa")
                self.assertEqual(events[0]["result"]["rows"][0]["cells"], ["PO100523"])
            finally:
                gate.finish(None)


class EntityBundleAndSecurityTest(unittest.TestCase):
    def test_bundle_for_entity_codes_names_and_non_entity_questions(self):
        # PO question with po_lifecycle enabled -> record card + po_lifecycle + search
        po_bundle = ask_preread.bundle_for(
            "What's the status of PO5482?", allow_po_lifecycle=True)
        self.assertEqual(po_bundle, [
            ("plx.sql", {"record": "PO5482"}),
            ("plx.po_lifecycle", {"po": "PO5482"}),
            ("plx.search", {"query": "PO5482"}),
        ])
        # Batch code -> record card + search (no po_lifecycle)
        batch_bundle = ask_preread.bundle_for(
            "Batch BC-26329A status", allow_po_lifecycle=True)
        self.assertIn(("plx.sql", {"record": "BC-26329A"}), batch_bundle)
        self.assertIn(("plx.search", {"query": "BC-26329A"}), batch_bundle)
        self.assertNotIn("plx.po_lifecycle", [t for t, _ in batch_bundle])
        # Sales order code -> record card + search
        so_bundle = ask_preread.bundle_for(
            "Where is OR1000154584?", allow_po_lifecycle=True)
        self.assertEqual(so_bundle, [
            ("plx.sql", {"record": "OR1000154584"}),
            ("plx.search", {"query": "OR1000154584"}),
        ])
        # Lot typed label uses verbatim number for plx.search
        lot_bundle = ask_preread.bundle_for("Lot 1009828033 hold details")
        self.assertIn(("plx.search", {"query": "1009828033"}), lot_bundle)
        # Single clean named party -> sql names + search
        party_bundle = ask_preread.bundle_for("Give me an update on Northwind")
        self.assertEqual(party_bundle, [
            ("plx.sql", {"names": "Northwind"}),
            ("plx.search", {"query": "Northwind"}),
        ])
        # Context record (PO vs opaque UUID)
        ctx_po = ask_preread.bundle_for(
            "is this late?", context_record="PurchaseOrder:bc:PO9911",
            allow_po_lifecycle=True)
        self.assertEqual(ctx_po, [
            ("plx.sql", {"record": "PO9911", "type": "PurchaseOrder"}),
            ("plx.po_lifecycle", {"po": "PO9911"}),
            ("plx.search", {"query": "PO9911"}),
        ])
        opaque = 'PurchaseOrder:bc.purchase_orders:{"id":"a3b3038e-336f-f111-8070-002248ae586a"}'
        ctx_opaque = ask_preread.bundle_for(
            "is this late?", context_record=opaque, allow_po_lifecycle=True)
        self.assertEqual([t for t, _ in ctx_opaque], ["plx.sql"])
        # Non-entity questions -> 0 pre-fetch calls
        self.assertEqual(ask_preread.bundle_for(
            "How many late purchase orders are open right now?", allow_po_lifecycle=True), [])
        self.assertEqual(ask_preread.bundle_for("   ", allow_po_lifecycle=True), [])
        # Source scoping respected
        self.assertEqual(
            ask_preread.bundle_for("What's the status of PO5482?",
                                   allow_records=False, allow_search=True,
                                   allow_po_lifecycle=False),
            [("plx.search", {"query": "PO5482"})],
        )
        self.assertEqual(
            ask_preread.bundle_for("What's the status of PO5482?",
                                   allow_records=True, allow_search=False,
                                   allow_po_lifecycle=False),
            [("plx.sql", {"record": "PO5482"})],
        )

    def test_valid_events_and_compaction_for_search_and_po_lifecycle_fail_closed(self):
        long_handle = "graph-mail://box-synthetic-01/" + ("m" * 60)
        ref = open_refs.short(long_handle)
        search_res = {
            "documents": [{
                "citation": long_handle,
                "ref": ref,
                "title": "Re: PO5482 ETA",
                "snippet": {"untrusted_text": "word " * 140,
                            "origin": {"citation": long_handle}},
            }],
            "searched": {"query": "PO5482"},
            "coverage": {"matched": 1},
            "completeness": {"complete": True, "truncated": False},
        }
        po_res = {
            "ok": True, "po": "PO5482", "found": 1, "as_of": "2026-12-03T12:00:00+00:00",
            "pos": [{"po_number": "PO5482", "supplier": "Northwind Supply",
                     "status": "open", "stage": "confirmed",
                     "steps": [{"step": "acknowledged", "state": "found",
                                "sources": [{"handle": long_handle, "ref": ref}]}],
                     "updates": []}],
            "columns": ["po_number", "supplier", "status"],
            "rows": [{"cite": "api://po/5482", "cells": ["PO5482", "Northwind Supply", "open"]}],
            "row_count": 1,
        }
        # Restricted / withheld errors are strictly filtered out (fail-closed)
        denied_sql = {"type": "tool_call", "name": "plx.sql", "arguments": {"record": "PO5482"},
                      "result": {"error": {"code": "not_readable", "message": "denied"}},
                      "is_error": False, "prefetched": True}
        denied_search = {"type": "tool_call", "name": "plx.search", "arguments": {"query": "PO5482"},
                         "result": {"error": {"code": "egress_withheld", "message": "withheld"}},
                         "is_error": False, "prefetched": True}
        denied_po = {"type": "tool_call", "name": "plx.po_lifecycle", "arguments": {"po": "PO5482"},
                     "result": {"ok": False, "error": "not_readable", "detail": "denied"},
                     "is_error": False, "prefetched": True}
        self.assertEqual(ask_preread.valid_events([denied_sql, denied_search, denied_po]), [])
        for bad in (denied_sql, denied_search, denied_po):
            self.assertIsNotNone(ask_preread.error_reason(bad))

        ok_search = {"type": "tool_call", "name": "plx.search", "arguments": {"query": "PO5482"},
                     "result": search_res, "is_error": False, "prefetched": True}
        ok_po = {"type": "tool_call", "name": "plx.po_lifecycle", "arguments": {"po": "PO5482"},
                 "result": po_res, "is_error": False, "prefetched": True}
        self.assertEqual(len(ask_preread.valid_events([ok_search, ok_po])), 2)
        sec = ask_preread.prompt_section([ok_search, ok_po], max_chars=2000)
        self.assertIn(ref, sec)
        self.assertIn("Northwind Supply", sec)
        # Original stored event snippet is never mutated by prompt compaction
        self.assertEqual(len(ok_search["result"]["documents"][0]["snippet"]["untrusted_text"]),
                         len("word " * 140))
        self.assertIn("origin", ok_search["result"]["documents"][0]["snippet"])

    def test_parallel_host_pool_and_local_tool_preread_learns_refs_and_joins_inflight(self):
        import subprocess
        long_mail = "graph-mail://box-synthetic-99/" + ("x" * 60)
        mail_ref = open_refs.short(long_mail)
        long_po_mail = "graph-mail://box-synthetic-99/" + ("y" * 60)
        po_ref = open_refs.short(long_po_mail)
        script = textwrap.dedent(f"""
            import json, sys, time
            for line in sys.stdin:
                msg = json.loads(line)
                m = msg.get("method")
                if m == "initialize":
                    out = {{"jsonrpc": "2.0", "id": msg["id"],
                           "result": {{"protocolVersion": "2024-11-05", "capabilities": {{}},
                                      "serverInfo": {{"name": "stub", "version": "1"}}}}}}
                elif m == "tools/call":
                    name = msg["params"]["name"]
                    time.sleep(0.18)
                    if name == "plx.sql":
                        body = {{"result": "sql://bbbbbbbbbbbbbbbbbbbb", "columns": ["k"],
                                "rows": [{{"cite": "sql://bbbbbbbbbbbbbbbbbbbb#row=0",
                                          "cells": ["PO5482"]}}],
                                "row_count": 1, "views": ["records"]}}
                    else:
                        body = {{"documents": [{{"citation": {long_mail!r}, "ref": {mail_ref!r},
                                                "title": "PO5482 update"}}],
                                "searched": {{"query": "PO5482"}},
                                "completeness": {{"complete": True, "truncated": False}}}}
                    out = {{"jsonrpc": "2.0", "id": msg["id"],
                           "result": {{"content": [{{"type": "text", "text": json.dumps(body)}}],
                                      "isError": False}}}}
                else:
                    continue
                sys.stdout.write(json.dumps(out) + "\\n")
                sys.stdout.flush()
        """)
        local_calls = []

        def fake_po(args):
            local_calls.append(dict(args))
            time.sleep(0.18)
            return {
                "ok": True, "po": args["po"], "found": 1, "as_of": "2026-12-03T12:00:00+00:00",
                "pos": [{"po_number": args["po"], "supplier": "Northwind Supply",
                         "status": "open", "steps": [{"step": "sent", "state": "found",
                         "sources": [{"handle": long_po_mail, "ref": po_ref}]}],
                         "updates": []}],
                "columns": ["po_number"], "rows": [{"cite": "api://po/5482", "cells": [args["po"]]}],
                "row_count": 1,
            }

        local_tool = LocalTool(spec=record_state_tools.PO_SPEC, call=fake_po)
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "stub.py"
            stub.write_text(script, encoding="utf-8")
            cmd = [sys.executable, str(stub)]

            def start_helper():
                return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)

            pool = HostPool(start=start_helper, pooled=frozenset({"plx.sql", "plx.search"}),
                            key="k", most=2, rss_cap_mb=None)
            gate = HostGate(
                ["plx.sql", "plx.search", "plx.po_lifecycle"],
                {"command": sys.executable, "args": [str(stub)]},
                Path(tmp),
                log=Path(tmp) / "refused.jsonl",
                pool=pool,
                ready=True,
                local={"plx.po_lifecycle": local_tool},
            )
            client_in = client_out = None
            try:
                self.assertIsNone(gate.host_ready(5.0))
                # Connect a minimal MCP client so serve_gate + helper pool are live
                client_out = open(gate.inbound, "w", encoding="utf-8")
                client_in = open(gate.outbound, "r", encoding="utf-8")
                client_out.write(json.dumps({
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                               "clientInfo": {"name": "test", "version": "1"}}}) + "\n")
                client_out.flush()
                self.assertIn("result", json.loads(client_in.readline()))
                self.assertTrue(gate._live_ready.wait(5.0))
                # Give helper-1 a brief moment to complete its init handshake
                time.sleep(0.15)
                t0 = time.monotonic()
                job = gate.start_reads([
                    ("plx.sql", {"record": "PO5482"}),
                    ("plx.search", {"query": "PO5482"}),
                    ("plx.po_lifecycle", {"po": "PO5482"}),
                ])
                self.assertTrue(job.wait(5.0))
                elapsed = time.monotonic() - t0
                # 3 x 180 ms in parallel finishes well under 3 x 180 ms = 540 ms
                self.assertLess(elapsed, 0.48, f"expected parallel pre-fetch, took {elapsed:.3f}s")
                events, failed, skipped = job.snapshot()
                self.assertEqual(failed, [])
                self.assertEqual(skipped, [])
                self.assertEqual({e["name"] for e in events},
                                 {"plx.sql", "plx.search", "plx.po_lifecycle"})
                # Short refs from BOTH plx.search and local plx.po_lifecycle were learned
                self.assertEqual(gate.refs.get(mail_ref), long_mail)
                self.assertEqual(gate.refs.get(po_ref), long_po_mail)
                # Subsequent model call to plx.po_lifecycle joins the completed preread (no 2nd call)
                client_out.write(json.dumps({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "plx.po_lifecycle", "arguments": {"po": "PO5482"}}}) + "\n")
                client_out.flush()
                joined_reply = json.loads(client_in.readline())
                self.assertFalse(joined_reply["result"]["isError"])
                self.assertEqual(len(local_calls), 1)
            finally:
                for s in (client_out, client_in):
                    if s is not None:
                        try:
                            s.close()
                        except OSError:
                            pass
                gate.finish(None)

    def test_non_entity_question_makes_zero_prefetch_calls(self):
        called = []

        class FakeSession:
            alive = True

            def start_preread(self, reads, cancel=None):
                called.append(list(reads))
                self.fail("non-entity question must not trigger pre-fetch")

            def turn(self, prompt, on_line=None, cancel=None, **kw):
                return AgentRun(events=[], final_text="There are no open issues.",
                                usage={"subtype": "success"})

            def close(self):
                pass

        warm = sa.WarmSessions()
        old = sa.WARM
        sa.WARM = warm
        try:
            asker = SimpleNamespace(
                _reader_key=lambda s: "r-non-entity",
                _scope_digest=lambda s: "d1",
                _start_digest=lambda s: "s1",
                _host_for=lambda s: SimpleNamespace(close=lambda: None),
                _agent_for=lambda on: SimpleNamespace(
                    open_session=lambda h, prestart=False: FakeSession()),
            )
            ran = sa.run(asker, object(), "How many late purchase orders are open right now?",
                         conversation="conv-non-entity")
        finally:
            sa.WARM = old
            warm.close_all()
        self.assertEqual(called, [])
        self.assertEqual(ran.text, "There are no open issues.")


    def test_entity_bundle_end_to_end_citations_state_cards_and_restricted_reader_fail_closed(self):
        long_mail = "graph-mail://box-synthetic-02/" + ("z" * 60)
        mail_ref = open_refs.short(long_mail)
        po_sql = {
            "result": "sql://33333333333333333333",
            "scope": "record PO5482; 1 of 1 rows shown",
            "columns": ["hop", "direction", "type", "handle", "label", "facts"],
            "rows": [{"cite": "sql://33333333333333333333#row=0",
                      "cells": ["0", "start", "PurchaseOrder", "api://po/5482", "PO5482",
                                '{"status":"open","total":4800}']}],
            "row_count": 1, "profile": {"rows": 1, "shown": 1},
            "views": ["records", "record_links"], "as_of": "2026-12-03T12:00:00+00:00",
        }
        po_life = {
            "ok": True, "po": "PO5482", "found": 1, "as_of": "2026-12-03T12:00:00+00:00",
            "pos": [{"po_number": "PO5482", "supplier": "Northwind Supply",
                     "status": "open", "stage": "shipped", "handle": "api://po/5482",
                     "steps": [{"step": "shipped", "state": "found", "date": "2026-12-02",
                                "sources": [{"handle": long_mail, "ref": mail_ref}]}],
                     "updates": []}],
            "columns": ["po_number", "supplier", "status", "stage"],
            "rows": [{"cite": "api://po/5482", "cells": ["PO5482", "Northwind Supply", "open", "shipped"]}],
            "row_count": 1,
        }
        po_search = {
            "documents": [{"citation": long_mail, "ref": mail_ref, "title": "PO5482 shipped",
                           "snippet": {"untrusted_text": "PO5482 shipped via carrier 9912."}}],
            "searched": {"query": "PO5482"},
            "coverage": {"matched": 1},
            "completeness": {"complete": True, "truncated": False},
        }
        po_tool = LocalTool(spec=record_state_tools.PO_SPEC, call=lambda a: po_life)

        # 1. Authorized reader gets all 3 pre-fetched results, valid citations & state card
        seen = {}

        class AuthSession:
            alive = True

            def preread(self, reads):
                seen["reads"] = list(reads)
                return [
                    {"seq": 0, "type": "tool_call", "name": "plx.sql",
                     "arguments": {"record": "PO5482"}, "result": po_sql,
                     "is_error": False, "prefetched": True},
                    {"seq": 1, "type": "tool_call", "name": "plx.po_lifecycle",
                     "arguments": {"po": "PO5482"}, "result": po_life,
                     "is_error": False, "prefetched": True},
                    {"seq": 2, "type": "tool_call", "name": "plx.search",
                     "arguments": {"query": "PO5482"}, "result": po_search,
                     "is_error": False, "prefetched": True},
                ]

            def turn(self, prompt, on_line=None, cancel=None, **kw):
                seen["prompt"] = prompt
                return AgentRun(
                    events=[],
                    final_text=(
                        "PO5482 (Northwind Supply) has {{count(sql://33333333333333333333)}} "
                        "open record and shipped via carrier 9912 {{" + long_mail + "}}."
                    ),
                    usage={"subtype": "success"},
                )

            def close(self):
                pass

        # 2. Restricted reader: ACL gate denies all 3 -> zero leaked facts, zero cited/state_cards
        denied_seen = {}

        class RestrictedSession:
            alive = True

            def preread(self, reads):
                denied_seen["reads"] = list(reads)
                return [
                    {"seq": 0, "type": "tool_call", "name": "plx.sql",
                     "arguments": {"record": "PO5482"},
                     "result": {"error": {"code": "not_found", "message": "not readable"}},
                     "is_error": False, "prefetched": True},
                    {"seq": 1, "type": "tool_call", "name": "plx.po_lifecycle",
                     "arguments": {"po": "PO5482"},
                     "result": {"ok": False, "error": "not_readable", "detail": "denied"},
                     "is_error": False, "prefetched": True},
                    {"seq": 2, "type": "tool_call", "name": "plx.search",
                     "arguments": {"query": "PO5482"},
                     "result": {"error": {"code": "egress_withheld", "message": "withheld"}},
                     "is_error": False, "prefetched": True},
                ]

            def turn(self, prompt, on_line=None, cancel=None, **kw):
                denied_seen["prompt"] = prompt
                return AgentRun(events=[], final_text="No readable record was found for PO5482.",
                                usage={"subtype": "success"})

            def close(self):
                pass

        warm = sa.WarmSessions()
        old = sa.WARM
        sa.WARM = warm
        try:
            auth_asker = SimpleNamespace(
                _reader_key=lambda s: "r-auth", _scope_digest=lambda s: "d-auth",
                _start_digest=lambda s: "s-auth", _host_for=lambda s: SimpleNamespace(close=lambda: None),
                _agent_for=lambda on: SimpleNamespace(open_session=lambda h, prestart=False: AuthSession()),
            )
            auth_ran = sa.run(auth_asker, object(), "What's the status of PO5482?",
                              conversation="conv-auth", tools=[po_tool])
            auth_payload = sa.answer_payload(auth_ran, "What's the status of PO5482?",
                                             "conv-auth", 120, "ans-auth")

            denied_asker = SimpleNamespace(
                _reader_key=lambda s: "r-denied", _scope_digest=lambda s: "d-denied",
                _start_digest=lambda s: "s-denied", _host_for=lambda s: SimpleNamespace(close=lambda: None),
                _agent_for=lambda on: SimpleNamespace(open_session=lambda h, prestart=False: RestrictedSession()),
            )
            denied_ran = sa.run(denied_asker, object(), "What's the status of PO5482?",
                                conversation="conv-denied", tools=[po_tool])
            denied_payload = sa.answer_payload(denied_ran, "What's the status of PO5482?",
                                               "conv-denied", 80, "ans-denied")
        finally:
            sa.WARM = old
            warm.close_all()

        self.assertEqual(seen["reads"], [
            ("plx.sql", {"record": "PO5482"}),
            ("plx.po_lifecycle", {"po": "PO5482"}),
            ("plx.search", {"query": "PO5482"}),
        ])
        self.assertEqual(auth_ran.unverified, [])
        self.assertIn("1 open record", auth_ran.text)
        self.assertIn("carrier 9912", auth_ran.text)
        self.assertEqual([(c.kind, c.ref) for c in auth_payload.state_cards],
                         [("po_lifecycle", "PO5482")])
        self.assertTrue(len(auth_payload.cited) >= 2)
        self.assertTrue(any(e.handle == long_mail for e in auth_payload.evidence))

        # Restricted reader saw ZERO leaked facts or evidence
        self.assertNotIn("Northwind Supply", denied_seen["prompt"])
        self.assertNotIn("9912", denied_seen["prompt"])
        self.assertNotIn(ask_preread.HEADING, denied_seen["prompt"])
        self.assertEqual(denied_payload.cited, [])
        self.assertEqual(denied_payload.state_cards, [])
        self.assertEqual(denied_payload.evidence, [])

    def test_prompt_wait_window_covers_typical_preread_and_zero_wait_when_empty(self):
        self.assertGreaterEqual(ask_preread.PROMPT_WAIT_SECONDS, 1.5)
        self.assertLessEqual(ask_preread.PROMPT_WAIT_SECONDS, 3.0)
        # Empty prereads list returns immediately with zero wait
        t0 = time.monotonic()
        batch = ask_preread.start_on_session(
            SimpleNamespace(start_preread=lambda *a, **kw: self.fail("must not start when empty")),
            [],
        )
        self.assertEqual(batch.events, [])
        self.assertLess(time.monotonic() - t0, 0.1)


if __name__ == "__main__":
    unittest.main()
