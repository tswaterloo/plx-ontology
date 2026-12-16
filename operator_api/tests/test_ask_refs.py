"""Answers by reference (Ask plan A2, ``operator_api.ask_refs``): the host prints the figures
the model takes from plx.sql results; a reference that does not resolve and a typed figure
no result holds are listed under the answer. Replays the HARD20 hand-arithmetic facts."""
import datetime as dt
import json
import unittest

from operator_api import ask_refs as r

A = "sql://" + "a" * 20
B = "sql://" + "b" * 20
TODAY = dt.date(2026, 11, 23)


def sql(rid, columns, cells, profile=None):
    return {"type": "tool_call", "name": "plx.sql", "result": json.dumps({
        "result": rid, "columns": columns, "profile": profile or {},
        "rows": [{"cite": f"{rid}#row={i}", "cells": c} for i, c in enumerate(cells)]})}


LATE = sql(A, ["po_number", "supplier", "days_late", "total", "total_currency",
               "requested_date"],
           [["106001", "DSM", "152", "1993.33", "CAD", "2026-06-24"],
            ["PO100109", {"untrusted_text": "Croda Canada Ltd"}, "131", "664210", "CAD",
             "2026-07-15"]],
           {"rows": 2, "exact": True, "columns": [
               {"column": "total", "nulls": 0, "distinct": 2,
                "sum": [{"currency": "CAD", "sum": "666203.33"}]},
               {"column": "days_late", "nulls": 0, "distinct": 2, "sum": "283"},
               {"column": "supplier", "nulls": 0, "distinct": 2}]})
MAIL = {"type": "tool_call", "name": "plx.search", "result": json.dumps({"documents": [
    {"text": {"untrusted_text": "Croda: we ship 500 kg on 12 Nov 2026, ref R-0098"}}]})}


def render(text, events=(LATE, MAIL), **kw):
    return r.render(text, list(events), today=TODAY, **kw)


class Refs(unittest.TestCase):
    def test_answer_preserves_the_authors_attribution_in_stream_and_final(self):
        prose = ("Portal oe order header (the FileMaker import seeds 0)\n"
                 "Check claims against Sage Sage; FileMaker")
        literal = "```text\nPortal oe order header: COST_NOT_VALUED\n```"
        for stream in (True, False):
            with self.subTest(stream=stream):
                def printed(text):
                    return render(text, events=(), partial=stream, stream=stream).text

                self.assertEqual(printed(prose), prose)
                self.assertEqual(printed(literal), literal)
                for phrase in ("COST_NOT_VALUED: check claims", "Status changed to WAIT_FOR_QA.",
                               "Code ON_HOLD or quoted 'ON_HOLD'."):
                    self.assertEqual(printed(phrase), phrase)
                    self.assertEqual(printed(printed(phrase)), phrase)

    def test_literals_in_ask_and_shared_proposal_arguments(self):
        exact = ("`LOT_CODE 2026-06-24` and RATE_USD.pdf "
                 "[read](https://example.org/COST_NOT_VALUED/2026-06-24) and /tmp/LOT_CODE")
        self.assertEqual(render(exact, events=()).text, exact)
        # Tool argument rendering is shared with Assist and retains its old behavior.
        shared = r._printed_args({"title": "Sage oe order header"}, {}, [])
        self.assertEqual(shared["title"], "Sage sales order")

    def test_counts_sums_cells_and_arithmetic_are_printed_by_the_host(self):
        got = render(f"{{{{count({A})}}}} late, {{{{sum({A}.total, CAD)}}}} CAD; "
                     f"{{{{{A}#row=1.supplier}}}} {{{{{A}#row=1.po_number}}}} is "
                     f"{{{{{A}#row=1.days_late}}}} days late (asked {{{{{A}#row=1.requested_date}}}}); "
                     f"share {{{{{A}#row=1.total / sum({A}.total) * 100 | 1}}}}%; "
                     f"{{{{days({A}#row=1.requested_date, today)}}}} days; "
                     f"{{{{distinct({A}.supplier)}}}} suppliers")
        self.assertEqual(got.text, "2 late, 666,203.33 CAD; Croda Canada Ltd PO100109 is "
                                   "131 days late (asked 15 Jul 2026); share 99.7%; 131 days; "
                                   "2 suppliers")
        self.assertEqual((got.bad, got.untraced), ([], []))
        # a number held in a text column (a PO number) prints as stored, never "106,001"
        self.assertEqual(render(f"{{{{{A}#row=0.po_number}}}} {{{{{A}#row=0.total}}}}").text,
                         "106001 1,993.33")

    def test_a_reference_that_does_not_resolve_is_listed_with_why(self):
        got = render(f"{{{{{A}#row=9.total}}}} {{{{count({B})}}}} {{{{{A}#row=0.nope}}}} "
                     f"{{{{sum({A}.supplier)}}}} {{{{1 / 0}}}} {{{{sum({A}.total, USD)}}}}")
        self.assertEqual(got.text, " ".join([r.UNRESOLVED] * 6))
        why = " | ".join(got.bad)
        # sum of a text column is made from its cells' digits (12-15), and a name is none
        for part in ("was not shown to you", "not a result you got", "no column nope",
                     "sum() takes a number column", "division by zero", "no USD sum"):
            self.assertIn(part, why)

    def test_count_of_a_one_row_aggregate_result_is_refused_never_printed_as_1(self):
        """Live 12-03 (release 0ee929a862): "1 open purchase orders are late" over a 4-row
        table: the headline was count() of the late measure's one row (value 4). A result
        that is one row by construction (a measure read with no breakdown, a statement of
        aggregates and no GROUP BY) has no row count to print: count() of it goes back for
        repair saying which cell to cite; a listing's count and a grouped count print."""
        def ev(rid, args, got):
            e = sql(rid, ["value", "row_count", "unread_cells"], [["4", "4", "0"]],
                    {"rows": 1, "exact": True})
            body = json.loads(e["result"])
            body.update(got)
            return dict(e, result=json.dumps(body), input=args)
        cases = (
            (ev(B, {"measure": "late_purchase_orders"}, {"measure": {"id": "late"}}), True),
            (ev(B, {"measure": "late_purchase_orders", "by": "supplier"},
                {"measure": {"id": "late"}}), False),
            (ev(B, {"sql": "SELECT count(*) AS n, max(days_late) FROM purchase_orders "
                           "WHERE verdict = 'late'"}, {}), True),
            (ev(B, {"sql": "SELECT supplier, count(*) FROM purchase_orders GROUP BY 1"}, {}),
             False),
            (ev(B, {"sql": "SELECT po_number FROM purchase_orders WHERE x"}, {}), False),
            (ev(B, {"sql": "not sql at all ((("}, {}), False))
        for event, refused in cases:
            got = render(f"{{{{count({B})}}}} open purchase orders are late; "
                         f"{{{{{B}#row=0.value}}}} by the measure", [event])
            if refused:
                self.assertTrue(got.text.startswith(r.UNRESOLVED), event["input"])
                self.assertIn("cite the cell that holds the count", got.bad[0])
                self.assertTrue(got.text.endswith("4 by the measure"))
            else:
                self.assertEqual(got.text, "1 open purchase orders are late; 4 by the measure",
                                 event["input"])

    def test_a_measures_stated_exclusion_is_printed_by_reference(self):
        late = json.loads(LATE["result"])
        # S2: the reference prints how many records the parameter leaves out (n), never
        # the measure's value over them (a sum measure's value is no count of records)
        late["excluded"] = [{"parameter": "bc_only", "says": "held only in Business Central",
                             "result": B, "n": 3, "value": "664210"}]
        got = render(f"{{{{count({A})}}}} late; {{{{excluded({A}, bc_only)}}}} more held "
                     f"only in Business Central; {{{{excluded({A}, nope)}}}}",
                     [dict(LATE, result=json.dumps(late))])
        self.assertEqual(got.text, "2 late; 3 more held only in Business Central; "
                                   + r.UNRESOLVED)
        self.assertIn("no count for that exclusion", got.bad[0])

    def test_a_partial_profile_prints_no_whole_result_figure(self):
        """The whole-result statement failed: the profile covers the held rows only
        (exact false). No column figure of it is printed as the result's; the model is
        told to read it with a query."""
        part = sql(B, ["v"], [["1"]], {"rows": None, "exact": False,
                                        "note": "counted over the first 5,000 rows only",
                                        "columns": [{"column": "v", "sum": "123.4",
                                                     "min": "1", "max": "9", "nulls": 0,
                                                     "distinct": 4}]})
        for f in ("sum", "min", "max", "nulls", "distinct"):
            got = render(f"Total {{{{{f}({B}.v)}}}}", [part])
            self.assertEqual(got.text, "Total " + r.UNRESOLVED, f)
            self.assertIn("first 5,000 rows", got.bad[0])
        self.assertIn("exact row count is not known", render(f"{{{{count({B})}}}}", [part]).bad[0])

    def test_a_figure_past_the_decimal_context_is_refused_not_raised(self):
        big = sql(B, ["v"], [["1" + "0" * 40]], {"rows": 1, "columns": [{"column": "v", "max": "1" + "0" * 40}]})
        got = render(f"{{{{max({B}.v) | 2}}}}", [big])
        self.assertEqual(got.text, r.UNRESOLVED)

    def test_money_in_several_currencies_is_its_parts_never_one_total(self):
        two = sql(B, ["v", "c"], [["1", "CAD"], ["2", "USD"]], {"rows": 2, "columns": [
            {"column": "v", "sum": [{"currency": "CAD", "sum": "1"},
                                    {"currency": "USD", "sum": "2"}]}]})
        got = render(f"{{{{sum({B}.v)}}}}", [two])
        self.assertEqual((got.text, got.bad), ("1 CAD + 2 USD", []))
        self.assertEqual(render(f"{{{{sum({B}.v, USD)}}}}", [two]).text, "2")
        # a mean across currencies has no split: refused, with why
        mean = render(f"{{{{avg({B}.v)}}}}", [two])
        self.assertIn("per currency (CAD, USD)", mean.bad[0])

    def test_typed_figures_must_be_held_by_a_result_or_the_person(self):
        """HARD20 C1: '108 open POs' (the result held 109), '4 meetings' above 5 rows, a
        record number nobody returned: listed for repair. Held values, the person's own
        figures, a message's figures and dates, today and list numbers pass."""
        got = render("1. PO100109 is 131 days late; 108 POs open; PO999123 too; Croda "
                     "ships 500 kg on 12 Nov 2026 (R-0098); 3 Oct; as of 23 Nov; top 5.",
                     asked=["top 5 please"])
        self.assertEqual(got.untraced, ["3 Oct", "PO999123", "108"])

    def test_a_figure_typed_inside_hand_arithmetic_needs_review(self):
        """Live 12-05: "pays US$19.80 per case of 4 gallons, which works out to US$19.56/4 =
        4.95 a gallon": 19.80 printed from the record, 19.56 typed and held by no result. A
        decimal joined to "/" was never read as a figure, so it was never listed; now it is,
        and the inspection says it was found in no read. A date or fraction (12/07, 3/4)
        is still no figure, and a held figure divided passes."""
        cost = sql(B, ["item", "case_price", "case_gallons"], [["X-1", "19.80", "4"]],
                   {"rows": 1, "exact": True})
        got = render(f"It pays US${{{{{B}#row=0.case_price}}}} per case of "
                     f"{{{{{B}#row=0.case_gallons}}}} gallons, which works out to "
                     "US$19.56/4 = 4.95 a gallon; 3/4 of them came 12/07.", [cost])
        self.assertEqual(got.bad, [])
        self.assertEqual(got.untraced, ["19.56", "4.95"])
        from operator_api import ask_inspect
        _held, _worked, missing = ask_inspect.sort_figures(
            got.untraced, r.backing([cost], today=TODAY), got.text)
        self.assertIn("19.56", missing)
        self.assertEqual(render("works out to US$19.80/4 = 4.95", [cost]).untraced, ["4.95"])

    def test_chart_blocks_and_links_are_left_as_written(self):
        got = render("```chart\n{\"a\": {\"b\": 77}}\n```\nSee [x](https://x/7777)")
        self.assertEqual(got.untraced, [])
        self.assertIn('{"a": {"b": 77}}', got.text)

    def test_a_stream_holds_back_an_unclosed_reference(self):
        self.assertEqual(render(f"So far {{{{count({A})}}}} and {{{{sum({A}.to",
                                partial=True).text, "So far 2 and ")

    def test_the_hard20_hand_arithmetic_cannot_be_written_by_reference(self):
        """Replay (model-free) of the HARD20 C1 facts A1's profile alone leaves open:
        h18's share summed from rounded rows (61.5% where the unrounded totals give
        61.3%) and h16's cross-counts read off a 48-row list (13 vs 10, 8 vs 6). By
        reference the share is taken from the unrounded totals and the counts from the
        query's own rows; typed, each is listed for repair."""
        top = sql(B, ["rev"], [["4869.83"], ["6130.17"]],
                  {"rows": 2, "columns": [{"column": "rev", "sum": "11000.00"}]})
        whole = sql(A, ["rev"], [["17945.00"]],
                    {"rows": 1, "columns": [{"column": "rev", "sum": "17945.00"}]})
        share = render(f"{{{{sum({B}.rev) / sum({A}.rev) * 100 | 1}}}}%", [top, whole])
        self.assertEqual(share.text, "61.3%")
        self.assertEqual(render("61.5%", [top, whole]).untraced, ["61.5"])
        counts = sql(B, ["status", "dated", "n"], [["open", "yes", "10"], ["open", "no", "6"]],
                     {"rows": 2, "columns": [{"column": "n", "sum": "16"}]})
        got = render(f"{{{{{B}#row=0.n}}}} of {{{{sum({B}.n)}}}} dated; 13 open dated, "
                     "8 undated", [counts])
        self.assertEqual(got.text.split(";")[0], "10 of 16 dated")
        self.assertEqual(got.untraced, ["13", "8"])


class ToolsPrintReferences(unittest.TestCase):
    """One prompt, one renderer: a write, document or proposal tool of a session on the
    Ask's prompt gets the references in its arguments printed from the session's own
    results before it acts (A2a); one that does not resolve refuses the call, named."""

    def tool(self):
        from operating.agent_session import LocalTool
        calls = []
        made = LocalTool(spec={"name": "plx.make_document"},
                         call=lambda a: calls.append(a) or {"ok": True})
        return r.rendering(made), calls

    def test_a_document_holds_the_host_s_figures_and_a_hole_refuses_it(self):
        tool, calls = self.tool()
        self.assertTrue(tool.sees_results)
        ok = tool.call({"content": f"Late: {{{{count({A})}}}}, CAD {{{{sum({A}.total, CAD)}}}}",
                        "tables": [{"rows": [[f"{{{{{A}#row=1.po_number}}}}"]]}],
                        "template": "Dear {{supplier_name}}"}, [LATE])
        self.assertEqual(ok, {"ok": True})
        self.assertEqual(calls[0]["content"], "Late: 2, CAD 666,203.33")
        self.assertEqual(calls[0]["tables"][0]["rows"][0][0], "PO100109")
        # a template's own field is no reference: left as written
        self.assertEqual(calls[0]["template"], "Dear {{supplier_name}}")
        bad = tool.call({"content": f"Total {{{{sum({B}.total)}}}}"}, [LATE])
        self.assertEqual(bad["error"], r.REF_REFUSED)
        self.assertIn(B, bad["references"][0])
        self.assertEqual(len(calls), 1)   # the tool itself was never called for the hole

    def test_a_draft_s_words_are_polished_and_its_printed_values_stay_exact(self):
        """A reminder email to a supplier (``plx.prepare_write`` mail): the model's words
        in what a person reads are polished piece by piece as an answer's are, the number
        after a printed count read with it; every printed cell is exactly as stored; the
        inputs a system acts on (a status to set, a find text, an address) are untouched."""
        cell = "Customer_x0020_Name PENDING_APPROVAL 1 item(s)"
        rows = sql(B, ["k", "n", "note"], [["1", "2", cell]],
                   {"rows": 1, "exact": True,
                    "columns": [{"column": "k", "distinct": 1, "nulls": 0}]})
        tool, calls = self.tool()
        words = "Open_x0020_Orders: {{%s[k=1].n}} item(s) PENDING_APPROVAL, see {{%s[k=1].note}}"
        ok = tool.call({"system": "mail", "operation": "send_email", "reason": words % (B, B),
                        "change": {"to": ["ann__lee@example.test"], "subject": words % (B, B),
                                   "body": ["Dear {{supplier_name}}, " + words % (B, B)],
                                   "status": "PENDING_APPROVAL {{%s[k=1].n}}" % B},
                        "find": "2 item(s) {{%s[k=1].note}}" % B}, [rows])
        self.assertEqual(ok, {"ok": True})
        made = calls[0]
        want = "Open Orders: 2 items pending approval, see " + cell
        self.assertEqual(made["reason"], want)
        self.assertEqual(made["change"]["subject"], want)
        self.assertEqual(made["change"]["body"], ["Dear {{supplier_name}}, " + want])
        # what a system matches or sets: references printed, nothing else rewritten
        self.assertEqual(made["change"]["status"], "PENDING_APPROVAL 2")
        self.assertEqual(made["find"], "2 item(s) " + cell)
        self.assertEqual(made["change"]["to"], ["ann__lee@example.test"])
        self.assertEqual(made["operation"], "send_email")

    def test_a_table_of_1_10_60_rows_prints_in_one_pass(self):
        """1/10/60 rows: the session's results are read once per call (one pass over the
        events), however many references the arguments hold."""
        from unittest import mock
        tool, calls = self.tool()
        real = r.results
        for n in (1, 10, 60):
            res = sql(B, ["v"], [[str(i)] for i in range(n)], {"rows": n, "exact": True})
            rows = [[f"{{{{{B}#row={i}.v}}}}"] for i in range(n)]
            with mock.patch.object(r, "results", side_effect=real) as read:
                tool.call({"tables": [{"rows": rows}]}, [res])
            self.assertEqual([c[0] for c in calls[-1]["tables"][0]["rows"]],
                             [str(i) for i in range(n)])
            self.assertEqual(read.call_count, 1, "the results are read once per call")

    def test_the_gate_hands_a_seeing_tool_the_session_s_results_so_far(self):
        """``serve_gate``: a local tool that ``sees_results`` is called with the results of
        the host reads the session made before it (as events), so a made file is printed
        from what the session read; a tool that does not see them is called as before."""
        import io, sys, tempfile, textwrap, threading
        from pathlib import Path
        from operating import agent_session
        got_seen = []
        seeing = agent_session.LocalTool(spec={"name": "plx.make_document"},
                                         call=lambda a, seen: got_seen.append(seen) or {"ok": 1},
                                         sees_results=True)
        plain = agent_session.LocalTool(spec={"name": "plx.memory"}, call=lambda a: {"ok": 2})

        def breaks(a):
            raise TypeError("expected string, got 'dict' for Harbor Naturals")
        broken = agent_session.LocalTool(spec={"name": "plx.quote"}, call=breaks)
        payload = json.loads(LATE["result"])
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / "host.py"
            host.write_text(textwrap.dedent(f"""
                import json, sys
                for line in sys.stdin:
                    m = json.loads(line)
                    if "id" not in m:
                        continue
                    r = {{"tools": [{{"name": "plx.sql"}}]}} if m["method"] == "tools/list" else {{"content": [{{"type": "text", "text": {json.dumps(json.dumps(payload))}}}], "isError": False}}
                    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": m["id"], "result": r}}) + "\\n")
                    sys.stdout.flush()
            """), encoding="utf-8")
            out = io.StringIO()
            answered = threading.Event()

            class Out(io.StringIO):
                def write(self, text):
                    if '"id": 2' in text:
                        answered.set()
                    return out.write(text)

            def lines():
                yield json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n"
                yield json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": "plx.sql", "arguments": {"sql": "select 1"}}}) + "\n"
                answered.wait(10)
                yield json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "plx.make_document", "arguments": {"content": "x"}}}) + "\n"
                yield json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                    "name": "plx.memory", "arguments": {}}}) + "\n"
                yield json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                    "name": "plx.quote", "arguments": {}}}) + "\n"
            with self.assertLogs("operating.agent_session", "WARNING") as logged:
                agent_session.serve_gate(["plx.sql"], [sys.executable, str(host)],
                                         Path(tmp) / "refused.jsonl", stdin=lines(),
                                         stdout=Out(),
                                         local={"plx.make_document": seeing,
                                                "plx.memory": plain, "plx.quote": broken})
        (seen,) = got_seen
        self.assertEqual([e["name"] for e in seen], ["plx.sql"])
        self.assertEqual(r.print_refs(f"{{{{count({A})}}}}", seen)[0], "2")
        replies = {m["id"]: m["result"] for m in map(json.loads, out.getvalue().splitlines())}
        self.assertEqual(json.loads(replies[4]["content"][0]["text"]), {"ok": 2})
        # a local tool that breaks: the model is told its kind, the log says where it broke
        # (frames), and no value its message carried reaches either
        self.assertEqual(json.loads(replies[5]["content"][0]["text"]),
                         {"ok": False, "error": "local_tool_failed", "kind": "TypeError"})
        said = [json.loads(m.split(":", 2)[2]) for m in logged.output
                if "local_tool_failed" in m]
        self.assertEqual(said[0]["local_tool_failed"], "plx.quote")
        self.assertTrue(any(f.endswith(" breaks") for f in said[0]["frames"]), said)
        self.assertNotIn("Harbor", json.dumps(said) + json.dumps(replies[5]))


class Form(unittest.TestCase):
    """A number read as stored prints its own digits, never padded (h18 12-05: a share
    stored as 16.9 printed "16.90"); trailing zeros past the second decimal (a numeric's
    scale) go, a fraction longer than 4 decimals is rounded to 4, and a column the profile
    declares money is in cents at least. Money is the profile's own kind, never a name or a
    value."""

    def sql(self):
        return sql(B, ["supplier", "owed", "unit_price", "ratio", "n"],
                   [["Apex", "873195.750", "114.21044689095", "3.123456", "12.500"]],
                   {"rows": 1, "exact": True, "columns": [
                       {"column": "owed", "kind": "money", "nulls": 0, "distinct": 1,
                        "sum": [{"currency": "CAD", "sum": "873195.750"}]},
                       {"column": "unit_price", "kind": "money", "nulls": 0, "distinct": 1,
                        "sum": [{"currency": "CAD", "sum": "114.21044689095"}]},
                       {"column": "ratio", "nulls": 0, "distinct": 1, "sum": "3.123456"},
                       {"column": "n", "nulls": 0, "distinct": 1, "sum": "12.500"}]})

    def test_stored_digits_print_to_4_decimals_with_no_scale_zeros(self):
        got = render(f"{{{{{B}#row=0.owed}}}} | {{{{{B}#row=0.unit_price}}}} | "
                     f"{{{{{B}#row=0.ratio}}}} | {{{{{B}#row=0.n}}}} | "
                     f"{{{{sum({B}.owed, CAD)}}}}", events=[self.sql()])
        self.assertEqual(got.text, "873,195.75 | 114.2104 | 3.1235 | 12.50 | 873,195.75")
        self.assertEqual(got.bad, [])

    def test_a_whole_number_stored_at_a_scale_prints_whole(self):
        """h16 (12-03): avg() over integers came back 26.0000000000000000 and printed so;
        a stored number never keeps trailing zeros, whole or not."""
        ev = sql(B, ["avg_days_late", "n"], [["26.0000000000000000", "1000"]],
                 {"rows": 1, "exact": True, "columns": [
                     {"column": "avg_days_late", "nulls": 0, "distinct": 1,
                      "sum": "26.0000000000000000", "max": "26.0000000000000000"},
                     {"column": "n", "nulls": 0, "distinct": 1, "sum": "1000"}]})
        got = render(f"{{{{{B}#row=0.avg_days_late}}}} days | {{{{{B}#row=0.n}}}} | "
                     f"{{{{max({B}.avg_days_late)}}}}", events=[ev])
        self.assertEqual((got.text, got.bad), ("26 days | 1,000 | 26", []))

    def test_a_header_that_is_no_plain_name_never_breaks_printing(self):
        """h18 (12-03): a TypeError ("expected string ..., got 'dict'") in printing ended the
        Ask with no answer. A result whose header holds a wrapped name, a blank or a number
        (a document's sheet) prints its references; the wrapped name is matched as text."""
        ev = sql(B, [{"untrusted_text": "Customer name"}, None, 2026, "total"],
                 [["Luvo", "x", "y", "21631.18"]],
                 {"rows": 1, "exact": True, "columns": [
                     {"column": "total", "nulls": 0, "distinct": 1, "sum": "21631.18"}]})
        got = render(f"{{{{{B}#row=0.total}}}} | {{{{{B}#row=0.\"Customer name\"}}}}",
                     events=[ev])
        self.assertEqual((got.text, got.bad), ("21,631.18 | Luvo", []))

    def test_a_column_the_profile_does_not_call_money_is_never_rounded_to_cents(self):
        ev = sql(B, ["x"], [["1.23456"]], {"rows": 1, "exact": True, "columns": [
            {"column": "x", "nulls": 0, "distinct": 1, "sum": "1.23456"}]})
        self.assertEqual(render(f"{{{{{B}#row=0.x}}}}", events=[ev]).text, "1.2346")

    def test_computed_currency_paired_money_keeps_two_decimals(self):
        ev = sql(B, ["customer", "currency", "rev", "docs"],
                 [["Acme", "CAD", "1160132.10", "7"],
                  ["Beta", "CAD", "15763.500", "2"]],
                 {"rows": 2, "exact": True, "columns": [
                     {"column": "rev", "nulls": 0, "distinct": 2,
                      "sum": [{"currency": "CAD", "sum": "1175895.60"}]},
                     {"column": "docs", "nulls": 0, "distinct": 2,
                      "sum": [{"currency": "CAD", "sum": "9"}]}]})
        got = render(
            f"{{{{{B}#row=0.rev}}}} CAD | {{{{{B}#row=1.rev}}}} CAD | "
            f"{{{{sum({B}.rev, CAD)}}}} CAD | {{{{{B}#row=0.docs}}}} docs",
            events=[ev])
        self.assertEqual(got.text, "1,160,132.10 CAD | 15,763.50 CAD | 1,175,895.60 CAD | 7 docs")
        self.assertEqual(got.bad, [])

    def test_currency_adjacent_single_decimal_pads_cents_unless_explicit_precision(self):
        ev = sql(B, ["rev"], [["1160132.10"]],
                 {"rows": 1, "exact": True, "columns": [
                     {"column": "rev", "nulls": 0, "distinct": 1, "sum": "1160132.10"}]})
        self.assertEqual(render(f"{{{{{B}#row=0.rev}}}} CAD", events=[ev]).text, "1,160,132.10 CAD")
        self.assertEqual(render(f"${{{{{B}#row=0.rev}}}}", events=[ev]).text, "$1,160,132.10")
        self.assertEqual(render(f"{{{{{B}#row=0.rev | 1}}}} CAD", events=[ev]).text, "1,160,132.1 CAD")

    def test_a_rounded_share_and_cents_print_as_stored_never_padded(self):
        """h18 (HARD20, 12-05): the query rounded a share to one decimal (16.9, 25.5) in a
        result with a currency column, and the host printed "16.90" and "25.50": a
        precision the record does not have. Each prints with its stored digits; an amount
        stored in cents keeps them; a declared money column is in cents at least."""
        ev = sql(B, ["Rank", "currency", "Share of currency %", "revenue", "booked"],
                 [["1", "CAD", "16.9", "1168912.90", "1168912.9"],
                  ["2", "CAD", "25.5", "0.30000000000000004", "80"]],
                 {"rows": 2, "exact": True, "columns": [
                     {"column": "Share of currency %", "nulls": 0, "distinct": 2,
                      "sum": [{"currency": "CAD", "sum": "42.4"}]},
                     {"column": "revenue", "nulls": 0, "distinct": 2,
                      "sum": [{"currency": "CAD", "sum": "1168913.2"}]},
                     {"column": "booked", "kind": "money", "nulls": 0, "distinct": 2,
                      "sum": [{"currency": "CAD", "sum": "1168992.9"}]}]})
        got = render(f'({{{{{B}[Rank=1]."Share of currency %"}}}}% of CAD revenue), '
                     f'{{{{{B}[Rank=2]."Share of currency %"}}}}%; '
                     f"{{{{{B}#row=0.revenue}}}} CAD; ${{{{{B}#row=1.revenue}}}}; "
                     f"{{{{{B}#row=0.booked}}}} | {{{{{B}#row=1.booked}}}}", events=[ev])
        self.assertEqual(got.bad, [])
        self.assertEqual(got.text, "(16.9% of CAD revenue), 25.5%; 1,168,912.90 CAD; $0.3; "
                                   "1,168,912.90 | 80.00")

    def test_unquoted_spaced_or_parenthesized_column_aliases_resolve_cleanly(self):
        ev = sql(
            B,
            ["Customer", "Total revenue", "Months with invoices (Sep 2025–Aug 2026)"],
            [["Acme", "42500.50", "8"]],
            {"rows": 1, "exact": True, "columns": [
                {"column": "Total revenue", "kind": "money", "nulls": 0, "distinct": 1,
                 "sum": [{"currency": "CAD", "sum": "42500.50"}]},
                {"column": "Months with invoices (Sep 2025–Aug 2026)", "nulls": 0, "distinct": 1,
                 "sum": "8"},
            ]},
        )
        got = render(
            f"Rev {{{{{B}#row=0.Total revenue}}}} CAD across "
            f"{{{{{B}#row=0.Months with invoices (Sep 2025–Aug 2026)}}}} months "
            f"(sum {{{{sum({B}.Total revenue, CAD)}}}}).",
            events=[ev],
        )
        self.assertEqual(got.bad, [])
        self.assertEqual(got.untraced, [])
        self.assertEqual(got.text, "Rev 42,500.50 CAD across 8 months (sum 42,500.50).")

    def test_compact_day_ranges_backed_by_dates_do_not_false_flag_start_day(self):
        ev = sql(B, ["d"], [["2026-11-27"], ["2026-11-28"]],
                 {"rows": 2, "exact": True, "columns": []})
        got_ok = render("Updated on 27–28 Nov 2026 (Nov 27–28, 2026).", events=[ev])
        self.assertEqual(got_ok.untraced, [])
        got_bad = render("Updated on 15–28 Nov 2026.", events=[ev])
        self.assertEqual(got_bad.untraced, ["15–28 Nov 2026"])

    def test_markdown_table_escaped_pipe_and_unary_plus_resolve(self):
        ev = sql(B, ["sales_2025", "sales_2026", "gm_2026"],
                 [[6775702.33, 7669581.41, 2267819.71]],
                 {"rows": 1, "exact": True, "columns": [
                     {"column": "sales_2025", "nulls": 0, "distinct": 1, "sum": "6775702.33"},
                     {"column": "sales_2026", "nulls": 0, "distinct": 1, "sum": "7669581.41"},
                     {"column": "gm_2026", "nulls": 0, "distinct": 1, "sum": "2267819.71"},
                 ]})
        got = render(
            f"| CAD sales | +{{{{({B}#row=0.sales_2026 - {B}#row=0.sales_2025) / {B}#row=0.sales_2025 * 100 \\| 1}}}}% | "
            f"{{{{+{B}#row=0.gm_2026 / {B}#row=0.sales_2026 * 100 \\| 1}}}}% |",
            events=[ev],
        )
        self.assertEqual(got.bad, [])
        self.assertEqual(got.text, "| CAD sales | +13.2% | 29.6% |")

    def test_fenced_svg_org_chart_coordinates_produce_zero_false_untraced_figures(self):
        from operator_api import ask_refs
        ev = sql(B, ["dept", "headcount"], [["Operations", 24], ["Sales", 11]],
                 {"rows": 2, "exact": True, "columns": [
                     {"column": "headcount", "nulls": 0, "distinct": 2, "sum": "35"},
                 ]})
        svg_lines = [
            '<svg viewBox="0 0 960 540" xmlns="http://www.w3.org/2000/svg">',
            '  <title>Company Structure Map</title>',
        ]
        # 10 nodes x 4+ coordinate/layout attributes = 40+ SVG numbers & hex colors
        for idx in range(10):
            x = 40 + (idx % 5) * 180
            y = 70 + (idx // 5) * 190
            svg_lines.append(
                f'  <rect x="{x}" y="{y}" width="156" height="68" rx="8" ry="8" '
                f'fill="#eff6ff" stroke="#2563eb" stroke-width="1.5" opacity="0.95" />'
            )
            svg_lines.append(
                f'  <text x="{x + 78}" y="{y + 38}" font-size="13" font-weight="600" '
                f'fill="#0f172a" text-anchor="middle">Team {idx + 1}</text>'
            )
        svg_lines.append('  <path d="M 480 60 L 480 120 L 118 120 L 118 260" stroke="#64748b" stroke-width="2" fill="none" />')
        svg_lines.append("</svg>")
        answer = (
            f"The organization spans {{{{sum({B}.headcount)}}}} staff across Operations "
            f"({{{{{B}#row=0.headcount}}}}) and Sales ({{{{{B}#row=1.headcount}}}}).\n\n"
            "```svg\n" + "\n".join(svg_lines) + "\n```\n"
        )
        got = render(answer, events=[ev])
        self.assertEqual(got.bad, [])
        self.assertEqual(got.untraced, [])
        self.assertIn('viewBox="0 0 960 540"', got.text)
        self.assertIn("The organization spans 35 staff across Operations (24) and Sales (11).", got.text)
        # ask_refs.sentence_spans must ignore all lines inside the fenced SVG block
        sent_texts = [got.text[a:b] for a, b in ask_refs.sentence_spans(got.text)]
        self.assertFalse(any("<rect" in s or "viewBox" in s for s in sent_texts))



class SessionRefsOutsideMarksTests(unittest.TestCase):
    """Live 12-09: refs the model wrote as Markdown links or bare words are source marks."""
    TEXT = ("See [Azelis invoice 375653 (PO 5064)](graph-mail://r.afjvvp34q6), PO lines "
            f"{A} and mail graph-mail://r.abcdefghij.")

    def test_link_and_bare_ref_print_no_raw_handle(self):
        got = r.render(self.TEXT, [LATE], today=TODAY).text
        self.assertEqual(got, "See Azelis invoice 375653 (PO 5064), PO lines and mail.")

    def test_evidence_sees_them_as_source_marks(self):
        from operator_api import ask_evidence
        answered = ask_evidence.Answered(r.canonical(self.TEXT, [LATE]), "")
        self.assertEqual(sorted(answered.sources), ["graph-mail://r.abcdefghij", "graph-mail://r.afjvvp34q6", A])
        self.assertIn("Azelis invoice 375653 (PO 5064)", answered.sources["graph-mail://r.afjvvp34q6"][0])

    def test_code_and_existing_marks_are_left_alone(self):
        t = "a `graph-mail://r.abcdefghij` b {{graph-mail://r.abcdefghij}}"
        self.assertEqual(r.marked(t), t)
        self.assertEqual(r.marked("[x](https://e.com/a) [y](nothing)"), "[x](https://e.com/a) [y](nothing)")


if __name__ == "__main__":
    unittest.main()


# live 12-08 (work log seqs 1349, 1351): "1,426,843.2894 CAD" and "down -1,110,875.7526" were
# printed because a typed figure traced only when copied with every stored digit, and the
# prompt offered no format; ``| money`` itself printed the stored fraction
PO = "sql://" + "d" * 20
PO_EV = sql(PO, ["supplier", "po_value", "whole_change", "unit_cost", "total", "total_currency"],
            [["Multi-Mold", "1426843.2894", "-1110875.7526", "4.1213", "8687.0784", "CAD"]],
            {"rows": 1, "exact": True, "columns": [
                {"column": "total", "kind": "money", "nulls": 0, "distinct": 1,
                 "sum": [{"currency": "CAD", "sum": "8687.0784"}]},
                {"column": "unit_cost", "kind": "money", "nulls": 0, "distinct": 1,
                 "sum": "4.1213"},
                {"column": "po_value", "nulls": 0, "distinct": 1, "sum": "1426843.2894"},
                {"column": "whole_change", "nulls": 0, "distinct": 1, "sum": "-1110875.7526"}]})


class MoneyAsPeopleReadIt(unittest.TestCase):
    def test_a_typed_figure_traces_within_the_cent_and_a_wrong_one_does_not(self):
        traced = render("Worth 1,426,843.29 CAD, down 1,110,875.75; IPA 4.12/kg.",
                        events=[PO_EV])
        self.assertEqual(traced.untraced, [])
        # a wrong cent, a coarser figure and a wrong rate stay untraced (the trace still
        # catches a figure no read holds; rounding to fewer places is a | N reference)
        wrong = render("Worth 1,426,843.30 CAD, about 1,426,843 CAD, IPA 4.13/kg, or 1.43.",
                       events=[PO_EV])
        self.assertEqual(wrong.untraced, ["4.13/kg", "1,426,843.30", "1,426,843", "1.43"])

    def test_the_writer_chooses_the_format_and_money_is_printed_to_the_cent(self):
        def one(ref):
            got = render(f"{{{{{PO}#row=0.{ref}}}}}", events=[PO_EV])
            self.assertEqual(got.bad, [], ref)
            return got.text
        self.assertEqual(one("total|money"), "8,687.08")
        self.assertEqual(one("po_value | money CAD"), "1,426,843.29")
        self.assertEqual(one("whole_change|0"), "-1,110,876")
        # unsaid, a declared money column keeps its stored digits: a unit price's 4 places
        # are a price, not noise (the host never decides a format for the writer)
        self.assertEqual((one("unit_cost"), one("total")), ("4.1213", "8,687.0784"))

    def test_a_table_column_takes_the_writer_s_format(self):
        from operator_api import ask_show
        got = render(f"All:\n\n{{{{table({PO}; supplier, po_value | money, unit_cost, "
                     f"total|money, total_currency, whole_change \\| 0)}}}}",
                     events=[PO_EV], blocks=ask_show.Blocks())
        self.assertEqual(got.bad, [])
        self.assertIn("| Multi-Mold | 1,426,843.29 | 4.1213 | 8,687.08 | CAD | -1,110,876 |",
                      got.text)
        plain = render(f"All:\n\n{{{{table({PO}; supplier, total)}}}}", events=[PO_EV],
                       blocks=ask_show.Blocks())
        self.assertIn("| Multi-Mold | 8,687.0784 CAD |", plain.text)
        with self.assertRaises(r.RefError):
            r.block(f"table({PO}; total | cents)", r.results([PO_EV]))

    def test_an_answer_kept_before_table_formats_keeps_its_block_key(self):
        from operator_api import ask_rerender
        old = ("table", PO, None, None, ("supplier", "total"))
        self.assertEqual(ask_rerender._key(old), ask_rerender._key((*old, ())))
        self.assertNotEqual(ask_rerender._key(old),
                            ask_rerender._key((*old, (("total", "money"),))))


# live 12-14/15 (work log seq 1908; an invoice total asked 12-15): every Sage view's column is
# text, so a Sage amount the run read printed "(value not in the reads)" as soon as the answer
# gave it a format (| money, | N) or computed with it (a CAD amount from the USD total), while
# the same digits printed bare and in the answer's own working
SAGE = "sql://" + "5" * 20
SAGE_COLS = ["idinvc", "amtinvctc", "amtduetc", "codecurn", "exchratehc", "fiscyr", "datedue"]
SAGE_ROWS = [["IN00000362", "150178.560", "150178.560", "USD", "1.3712000", "2026", "20261029"],
             ["IN00000363", "0.000", "0", "USD", "1.3712000", "2026", "20261201"]]


def text_result(rid, cols, rows, total=None):
    """A result whose columns are all text: profiled without a sum, min or max."""
    return sql(rid, cols, rows, {"rows": len(rows) if total is None else total, "exact": True,
                                 "columns": [{"column": c, "nulls": 0, "distinct": len(rows)}
                                             for c in cols]})


SAGE_EV = text_result(SAGE, SAGE_COLS, SAGE_ROWS)
CCY = "sql://" + "6" * 20
CCY_EV = text_result(CCY, ["amount", "amount_currency", "note"], [["100.5", "USD", "n/a"]])
MIX = "sql://" + "7" * 20
MIX_EV = text_result(MIX, ["idinvc", "amtinvctc", "codecurn"],
                     [["A1", "100.10", "USD"], ["A2", "200.20", "CAD"], ["A3", "5", "USD"]])
PART = "sql://" + "8" * 20
PART_EV = text_result(PART, ["idinvc", "amtinvctc"], [["A1", "1"], ["A2", "2"]], total=40)
PAIR = "sql://" + "9" * 20
PAIR_EV = text_result(PAIR, ["amt", "amt_currency"], [["1.5", "USD"], ["2", "CAD"], ["3", "USD"]])


class NumbersHeldAsText(unittest.TestCase):
    def one(self, body):
        return render("{{" + body + "}}", events=[SAGE_EV, CCY_EV, MIX_EV, PART_EV, PAIR_EV])

    def test_a_formatted_or_computed_sage_amount_prints_the_figure_read(self):
        for body, want in (
                (f"{SAGE}#row=0.amtinvctc | money", "150,178.56"),
                (f"{SAGE}#row=0.amtinvctc | money USD", "150,178.56"),
                (f"{SAGE}[idinvc=IN00000362].amtduetc|money", "150,178.56"),
                (f"{SAGE}#row=0.amtinvctc | 2", "150,178.56"),
                (f"{SAGE}#row=0.amtinvctc * {SAGE}#row=0.exchratehc | money CAD", "205,924.84"),
                (f"{SAGE}#row=1.amtduetc | money", "0.00"),
                (f"{SAGE}#row=0.fiscyr | id", "2026"),
                (f"{SAGE}#row=0.datedue | id", "20261029"),
                # unformatted it is printed exactly as stored, as before
                (f"{SAGE}#row=0.amtinvctc", "150178.560"),
                (f"{SAGE}#row=0.idinvc", "IN00000362")):
            with self.subTest(body=body):
                got = self.one(body)
                self.assertEqual((got.text, got.bad), (want, []))

    def test_sum_min_max_of_a_text_column_are_its_digits_figures(self):
        for body, want in (
                (f"sum({SAGE}.amtinvctc) | money", "150,178.56"),
                (f"max({SAGE}.amtduetc) | money", "150,178.56"),
                (f"min({SAGE}.amtduetc) | 2", "0.00"),
                (f"sum({SAGE}[idinvc=IN00000363].amtinvctc) | money", "0.00"),
                (f"sum({MIX}[codecurn=CAD].amtinvctc) | money", "200.20"),
                (f"sum({PAIR}.amt, USD) | money", "4.50")):   # its own partner states USD
            with self.subTest(body=body):
                got = self.one(body)
                self.assertEqual((got.text, got.bad), (want, []))
        for body in (f"sum({SAGE}.idinvc)",              # text that is no number
                     f"max({SAGE}[fiscyr=2026].idinvc)",
                     f"min({SAGE}.datedue)",             # yyyymmdd dates: no number figure
                     f"max({SAGE}.datedue) | id",
                     f"sum({MIX}.amtinvctc)",            # rows holding USD and CAD codes
                     f"avg({MIX}.amtinvctc)",
                     f"sum({MIX}.amtinvctc, USD)",       # no partner says which is USD
                     f"sum({PAIR}.amt)",                 # its partner: USD and CAD
                     f"sum({PAIR}.amt, EUR)",
                     f"sum({PART}.amtinvctc)"):          # 2 of 40 rows shown
            with self.subTest(body=body):
                got = self.one(body)
                self.assertEqual((got.text, len(got.bad)), (r.UNRESOLVED, 1))

    def test_only_a_stated_pairing_says_an_amount_s_currency(self):
        # its own partner column states USD: a named CAD contradicts it
        got = self.one(f"{CCY}#row=0.amount | money CAD")
        self.assertEqual(got.text, r.UNRESOLVED)
        self.assertIn("in USD, not CAD", got.bad[0])
        self.assertEqual(self.one(f"{CCY}#row=0.amount | money").text, "100.50")
        # a column of codes beside it pairs with no amount: the writer's currency stands
        self.assertEqual(self.one(f"{SAGE}#row=0.amtinvctc | money CAD").bad, [])

    def test_a_table_labels_an_amount_only_with_its_own_partner_currency(self):
        from operator_api import ask_show
        rid = "sql://" + "4" * 20
        ev = text_result(rid, ["amttc", "amthc", "codecurn", "amt", "amt_currency"],
                         [["100", "137.12", "USD", "5", "CAD"]])
        got = render(f"T:\n\n{{{{table({rid}; amttc | money, amthc | money, amt | money)}}}}",
                     events=[ev], blocks=ask_show.Blocks())
        self.assertEqual(got.bad, [])
        # the home-currency amount beside a USD document code is never said to be USD
        self.assertIn("| 100.00 | 137.12 | 5.00 CAD |", got.text)

    def test_a_table_column_formatted_as_money_prints_each_text_amount_to_the_cent(self):
        from operator_api import ask_show
        got = render(f"Open:\n\n{{{{table({SAGE}; idinvc, amtduetc | money, codecurn)}}}}",
                     events=[SAGE_EV], blocks=ask_show.Blocks())
        self.assertEqual(got.bad, [])
        self.assertIn("| IN00000362 | 150,178.56 | USD |", got.text)
        self.assertIn("| IN00000363 | 0.00 | USD |", got.text)

    def test_the_gate_still_blanks_what_no_read_holds(self):
        for body in (f"{SAGE}#row=0.amtpaid | money",          # no such column
                     f"{SAGE}#row=7.amtinvctc | money",        # a row never read
                     f"{SAGE}[idinvc=IN99].amtinvctc | money",  # no row has that key
                     f"{SAGE}#row=0.idinvc | money",           # text, not a number
                     f"{SAGE}#row=0.idinvc | 2",
                     f"{SAGE}#row=0.idinvc * 2",
                     f"{SAGE}#row=0.amtinvctc | id",           # not a whole number
                     f"{CCY}#row=0.note | money"):
            with self.subTest(body=body):
                got = self.one(body)
                self.assertEqual(got.text, r.UNRESOLVED)
                self.assertEqual(len(got.bad), 1)

    def test_an_unresolved_reference_logs_which_and_why_without_the_data(self):
        cases = ((f"{SAGE}[idinvc=IN00000362].amtpaid | money", "missing_column",
                  f"{SAGE}[idinvc=…].amtpaid | money"),
                 (f"{SAGE}#row=7.amtinvctc", "unread_row", None),
                 (f"{SAGE}[idinvc=IN00000362].idinvc | money", "not_a_number", None),
                 (f"sum({MIX}.amtinvctc, USD)", "currency", None))
        for body, kind, shape in cases:
            with self.subTest(kind=kind):
                with self.assertLogs("operator_api.ask_refs", "WARNING") as logged:
                    self.one(body)
                self.assertEqual(len(logged.records), 1)
                line = json.loads(logged.records[0].getMessage())
                self.assertEqual((line["ask_refs"], line["kind"]), ("unresolved", kind))
                if shape:
                    self.assertEqual(line["ref"], shape)
                self.assertNotIn("IN00000362", logged.output[0])
                self.assertNotIn("150178", logged.output[0])
        # a stream flush is printed again by the final render: it logs nothing
        with self.assertNoLogs("operator_api.ask_refs", "WARNING"):
            render("{{" + SAGE + "#row=7.amtinvctc}}", events=[SAGE_EV], partial=True,
                   stream=True)

    def test_each_of_many_rows_prints_its_own_partner_currency_once(self):
        from operator_api import ask_show
        for n in (1, 10, 60):
            rows = [[f"I{i}", f"{i}.5", "USD" if i % 2 else "CAD"] for i in range(n)]
            got = render(f"T:\n\n{{{{table({MIX}; idinvc, amt | money)}}}}",
                         events=[text_result(MIX, ["idinvc", "amt", "amt_currency"], rows)],
                         blocks=ask_show.Blocks())
            printed = [line for line in got.text.splitlines()
                       if line.startswith("| I") and "Idinvc" not in line]
            self.assertEqual(printed, [f"| I{i} | {i}.50 {'USD' if i % 2 else 'CAD'} |"
                                       for i in range(n)])
