"""A period ``plx.search`` read whole on the host in one call (``operating/search_whole.py``),
tested at the host's tool boundary (``CallsMixin._call``) against the contract, and against
the answer repair that used to send the model back page by page (``ask_legs.unfollowed``)."""
from __future__ import annotations

import json
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from ontology.json_contract import validate
from operating import ontology_tools_search as s
from operating import search_whole as w
from operating.mcp_server_calls import CallsMixin, search_fits
from operator_api import ask_legs

CONTRACT = json.loads((Path(s.__file__).with_name("ontology_tool_contracts.json"))
                      .read_text(encoding="utf-8"))


def mail(i: int, *, title: str = "", words: int = 20, kind: str = "mail") -> dict:
    cite = f"graph-mail://{kind}/{i}"
    return {"citation": cite, "kind": "email",
            "title": {"untrusted_text": title or f"order {i % 7}", "origin": {"citation": cite}},
            "sender": {"address": {"untrusted_text": f"p{i % 3}@acme.com",
                                   "origin": {"citation": cite}}, "sender_class": "external"},
            "snippet": {"untrusted_text": "purchase order " * words, "origin": {"citation": cite}},
            "date": f"2026-{9 + i % 3:02d}-{1 + i % 28:02d}"}


def leg(n: int, prefix: str = "c1", fail_at: int | None = None, **kw):
    """A leg of ``n`` hits paged by ``limit`` with ``<prefix>:<offset>`` cursors; its calls."""
    calls = []

    def answer(arguments):
        calls.append(dict(arguments))
        start = int(arguments["cursor"].split(":")[1]) if arguments.get("cursor") else 0
        if fail_at is not None and start >= fail_at:
            return {"error": {"code": "query_failed", "message": "statement timeout"}}
        stop = min(n, start + int(arguments.get("limit", 20)))
        more = stop < n
        return {"documents": [mail(i, kind=prefix, **kw) for i in range(start, stop)],
                "searched": {"sources": ["graph_mail"]}, "gaps": [],
                "completeness": {"complete": not more, "truncated": more,
                                 "returned": stop - start,
                                 **({"reason": "page_cap", "next_cursor": f"{prefix}:{stop}"}
                                    if more else {})}}
    answer.calls = calls
    return answer


def host(legs):
    class Host(CallsMixin):
        def _generic_call(self, name, wanted):
            return legs[name](wanted)

        def _ontology_host(self):
            return SimpleNamespace(request=nullcontext, per_call=nullcontext)

        def _refs(self):
            return SimpleNamespace(search=lambda result: result)
    return Host()


def event(arguments, result):
    return {"type": "tool_call", "name": "plx.search", "arguments": arguments,
            "result": json.dumps(result)}


def table_rows(got) -> list[str]:
    return [line for text in got["rollup"].get("table") or ()
            for line in text["untrusted_text"].split("\n")]


class WholePeriodTest(unittest.TestCase):
    def test_every_hit_of_the_period_is_read_in_one_call_for_1_10_60_and_2500(self):
        for n in (1, 10, 60, 2500):
            comms = leg(n)
            h = host({s.COMMS_SEARCH: comms, s.DOCUMENTS: lambda wanted: {"documents": []}})
            args = {"participant": "@acme.com", "since": "2026-08-01"}
            got = h._call(s.TOOL_NAME, args)
            with self.subTest(n=n):
                self.assertNotIn("error", got)
                self.assertEqual(validate(got, CONTRACT["tools"][s.TOOL_NAME]["output"],
                                          root=CONTRACT), [])
                self.assertTrue(search_fits(got))
                roll = got["rollup"]
                self.assertEqual(roll["matched"], n)
                self.assertEqual(sum(roll["months"].values()), n)
                self.assertEqual(got["coverage"]["matched"], n)
                self.assertEqual(got["completeness"]["total"], n)
                self.assertTrue(got["completeness"]["complete"])
                rows = table_rows(got)
                senders = [r for r in rows[1:] if r.startswith(tuple("0123456789"))
                           and r.endswith("@acme.com")]
                # every hit counted once in the sender lines (no row lost or doubled)
                self.assertEqual(sum(int(r.split(" | ")[0]) for r in senders), n)
                # the pages after the first in large statements: 1 + ceil((n-50)/1000) calls
                self.assertEqual(len(comms.calls), 1 + -(-max(0, n - s.MAX_HITS) // w.GATHER_PAGE))
                # the answer repair asks for no page: the period is read
                self.assertEqual(ask_legs.unfollowed([event(args, got)]), [])

    def test_a_hit_is_counted_in_the_month_it_is_shown_dated_in(self):
        """Hits are shown in New York time: an evening message on a month's last day (the
        next month in UTC) counts in the month its date says; a bare date is its own."""
        months = w.counts([{"kind": "email", "date": "2026-12-01T03:30:00Z"},
                           {"kind": "email", "date": "2026-12-01T15:00:00Z"},
                           {"kind": "file", "date": "2026-12-01"},
                           {"kind": "file"}])["months"]
        self.assertEqual(months, {"undated": 1, "2026-12": 2, "2026-11": 1})

    def test_the_hits_after_the_first_continue_from_the_read_and_reach_every_one(self):
        comms = leg(130)
        h = host({s.COMMS_SEARCH: comms, s.DOCUMENTS: lambda wanted: {"documents": []}})
        got = h._call(s.TOOL_NAME, {"participant": "@acme.com", "since": "2026-08-01",
                                     "limit": 25})
        seen = [d["citation"] for d in got["documents"]]
        self.assertLessEqual(len(seen), 25)
        calls = len(comms.calls)
        while got["rollup"].get("more_hits"):
            got = h._call(s.TOOL_NAME, {"cursor": got["rollup"]["more_hits"]["cursor"],
                                         "limit": 50})
            self.assertEqual(validate(got, CONTRACT["tools"][s.TOOL_NAME]["output"],
                                      root=CONTRACT), [])
            seen += [d["citation"] for d in got["documents"]]
        self.assertEqual(len(comms.calls), calls)     # served from the read, never again
        self.assertEqual(sorted(seen), sorted(f"graph-mail://c1/{i}" for i in range(130)))

    def test_a_rollup_too_long_for_one_response_continues_and_the_repair_asks_for_it(self):
        from operating.tests import result_window
        result_window.small(self)
        comms = leg(3000, title="")
        # every hit its own subject line: 3,000 lines, more than one response holds
        distinct = lambda wanted: {**comms(wanted), "documents": [
            {**d, "title": {**d["title"], "untrusted_text": "subject " + d["citation"] * 2}}
            for d in comms(wanted)["documents"]]}
        h = host({s.COMMS_SEARCH: distinct, s.DOCUMENTS: lambda wanted: {"documents": []}})
        args = {"query": "order", "since": "2026-08-01"}
        got = h._call(s.TOOL_NAME, args)
        self.assertTrue(search_fits(got))
        done = got["completeness"]
        self.assertTrue(done["truncated"] and not done["complete"])
        self.assertEqual(done["next_cursor"], got["rollup"]["next"])
        self.assertEqual(len(ask_legs.unfollowed([event(args, got)])), 1)
        lines = table_rows(got)
        events = [event(args, got)]
        while got["rollup"].get("next"):
            nxt = {**args, "cursor": got["rollup"]["next"]}
            got = h._call(s.TOOL_NAME, nxt)
            self.assertTrue(search_fits(got))
            self.assertEqual(validate(got, CONTRACT["tools"][s.TOOL_NAME]["output"],
                                      root=CONTRACT), [])
            events.append(event(nxt, got))
            lines += table_rows(got)
        subjects = [x for x in lines if x.startswith(tuple("0123456789"))
                    and " | subject " in x]
        self.assertEqual(len(subjects), 3000)
        self.assertEqual(len(set(subjects)), 3000)
        self.assertEqual(ask_legs.unfollowed(events), [])

    def test_a_page_that_fails_is_said_and_its_cursor_is_asked_for_again(self):
        comms = leg(3000, fail_at=1050)
        h = host({s.COMMS_SEARCH: comms, s.DOCUMENTS: lambda wanted: {"documents": []}})
        args = {"participant": "@acme.com", "since": "2026-08-01"}
        got = h._call(s.TOOL_NAME, args)
        done = got["completeness"]
        self.assertFalse(done["complete"])
        self.assertEqual(done["reason"], "page_failed")
        self.assertEqual(done["next_cursor"], "c1:1050")
        self.assertEqual(got["rollup"]["matched"], 1050)
        self.assertTrue(any(g["reason"] == "query_failed" for g in got["gaps"]))
        self.assertIn("c1:1050", " ".join(ask_legs.unfollowed([event(args, got)])))

    def test_a_list_that_gives_back_its_own_cursor_ends_said_not_forever(self):
        def stuck(wanted):
            return {"documents": [mail(1)], "searched": {"sources": ["graph_mail"]},
                    "gaps": [], "completeness": {"complete": False, "truncated": True,
                                                 "returned": 1, "reason": "page_cap",
                                                 "next_cursor": "c1:same"}}
        h = host({s.COMMS_SEARCH: stuck, s.DOCUMENTS: lambda wanted: {"documents": []}})
        got = h._call(s.TOOL_NAME, {"participant": "@acme.com", "since": "2026-08-01"})
        self.assertFalse(got["completeness"]["complete"])
        self.assertTrue(any(g["reason"] == "cursor_repeated" for g in got["gaps"]))
        self.assertEqual(got["rollup"]["matched"], 1)

    def test_attachment_gap_survives_a_finished_word_list_without_replaying_it(self):
        calls = []

        def first(wanted):
            calls.append(wanted.get("cursor"))
            if wanted.get("cursor"):
                self.assertEqual(wanted["cursor"], "c1:1")
                return {"documents": [mail(2)], "searched": {"sources": ["graph_mail"]},
                        "gaps": [], "completeness": {"complete": True, "truncated": False,
                                                     "returned": 1}}
            return s._merged([{
                "documents": [mail(1)], "searched": {"sources": ["graph_mail"]},
                "gaps": [{"state": "unknown", "reason": "attachment_timeout",
                          "subject": "graph_mail", "detail": "Attachment text search timed out."}],
                "completeness": {"complete": False, "truncated": True, "returned": 1,
                                 "reason": "page_cap", "next_cursor": "c1:1",
                                 "continue": [{"cursor": "c1:1"}, {"cursor": "a1:start"}]}},
                {"documents": [], "searched": {"sources": ["teams"]}}])

        h = host({s.COMMS_SEARCH: first, s.DOCUMENTS: lambda wanted: {"documents": []},
                  s.RECORDS_SEARCH: lambda wanted: {"documents": []}})
        got = h._call(s.TOOL_NAME, {"query": "widget", "since": "2026-08-01",
                                     "sources": ["graph_mail", "teams"]})
        self.assertEqual(calls, [None, "c1:1"])
        self.assertEqual(validate(got, CONTRACT["tools"][s.TOOL_NAME]["output"], root=CONTRACT), [])
        self.assertEqual(got["rollup"]["matched"], 2)
        self.assertEqual(got["rollup"]["read"], w.READ_FAILED)
        self.assertEqual(got["rollup"]["widened_more"][0]["cursor"], "a1:start")
        self.assertFalse(got["completeness"]["complete"])
        self.assertEqual(got["completeness"]["reason"], "attachment_timeout")
        self.assertNotIn("total", got["completeness"])
        self.assertNotIn("coverage", got)

    def test_failed_source_survives_successful_sibling_cursor_and_optional_gaps(self):
        notices = [{"state": "unknown", "reason": "search_partial", "subject": f"ranking {i}",
                    "detail": "Optional ranking unavailable."} for i in range(w.GAPS_MOST)]
        for failure in (s._timeout_result(["sharepoint"], 1),
                        s._docs_gap(["original"], "not_ready", "Unavailable")):
            calls = []

            def run(wanted):
                calls.append(wanted.get("cursor"))
                if wanted.get("cursor"):
                    return {"documents": [mail(2)], "searched": {"sources": ["graph_mail"]},
                            "gaps": [], "completeness": {"complete": True, "returned": 1,
                                                         "truncated": False}}
                mixed = s._merged([{"documents": [mail(1)], "gaps": notices,
                                    "searched": {"sources": ["graph_mail"]},
                                    "completeness": {"complete": False, "truncated": True,
                                                     "returned": 1, "total": 2, "reason": "page_cap",
                                                     "next_cursor": "c1:1"}}, failure])
                self.assertNotIn("total", mixed["completeness"])
                return mixed

            args = {"query": "widget", "since": "2026-08-01"}
            got = s.with_coverage(w.answer(run, args, w.Gathered(), lambda _: True), args)
            self.assertEqual(calls, [None, "c1:1"])
            self.assertEqual(validate(got, CONTRACT["tools"][s.TOOL_NAME]["output"], root=CONTRACT), [])
            self.assertFalse(got["completeness"]["complete"])
            self.assertEqual(got["completeness"]["reason"], failure["gaps"][0]["reason"])
            self.assertEqual(got.get("timed_out_sources"), failure.get("timed_out_sources"))
            self.assertNotIn("coverage", got)
            self.assertNotIn("total", got["completeness"])
            self.assertEqual(got["rollup"]["read"], w.READ_FAILED)
            self.assertEqual(got["rollup"]["matched"], 2)
            self.assertIn(failure["gaps"][0], got["gaps"])

    def test_source_stopped_without_cursor_does_not_hide_another_list(self):
        stopped = {"documents": [], "searched": {"sources": ["original"]},
                   "completeness": {"complete": False, "truncated": True, "returned": 0,
                                    "reason": "scan_cap"}}
        paged = {"documents": [mail(1)], "searched": {"sources": ["graph_mail"]},
                 "completeness": {"complete": False, "truncated": True, "returned": 1,
                                  "reason": "page_cap", "next_cursor": "c1:1"}}
        for legs in ([stopped, paged], [paged, stopped]):
            mixed = s._merged(legs)
            self.assertEqual(s.continuations(mixed["completeness"]), ["c1:1"])
            self.assertEqual(mixed["completeness"]["reason"], "scan_cap")
            self.assertNotIn("coverage", s.with_coverage(mixed, {}))

            def run(wanted):
                if not wanted.get("cursor"):
                    return mixed
                self.assertEqual(wanted["cursor"], "c1:1")
                return {"documents": [mail(2)], "searched": {"sources": ["graph_mail"]},
                        "completeness": {"complete": True, "truncated": False, "returned": 1}}

            held = w.Gathered()
            first = s.with_coverage(w.answer(run, {}, held, lambda r: r["rollup"]["lines"]["to"] <= 1), {})
            cursor = first["rollup"]["next"]
            more = {"cursor": cursor}
            last = s.with_coverage(w.continued(more, held, lambda _: True), more)
            for got in (first, last):
                self.assertEqual(got["rollup"]["read"], w.READ_FAILED)
                self.assertEqual(got["rollup"]["matched"], 2)
                self.assertNotIn("coverage", got)
                self.assertNotIn("total", got["completeness"])
                self.assertFalse(got["completeness"]["complete"])
            self.assertEqual(s.continuations(first["completeness"]), [cursor])
            self.assertEqual(last["completeness"]["reason"], "scan_cap")

    def test_later_partial_read_persists_but_optional_warnings_leave_counts_alone(self):
        for reason in ("query_failed", "query_timeout", "search_partial", "snippets_shortened"):
            def run(wanted):
                if not wanted.get("cursor"):
                    return {"documents": [mail(1)], "searched": {"sources": ["graph_mail"]},
                            "gaps": [], "completeness": {"complete": False, "truncated": True,
                                                         "reason": "page_cap", "next_cursor": "c1:1"}}
                return {"documents": [mail(2)], "searched": {"sources": ["graph_mail"]},
                        "gaps": [{"state": "unknown", "reason": reason,
                                  "subject": "graph_mail", "detail": "Search note."}],
                        "completeness": {"complete": True, "truncated": False, "returned": 1}}

            got = s.with_coverage(w.answer(run, {}, w.Gathered(), lambda _: True), {})
            self.assertEqual(got["gaps"][0]["reason"], reason)
            if reason in ("query_failed", "query_timeout"):
                self.assertFalse(got["completeness"]["complete"])
                self.assertNotIn("coverage", got)
                self.assertNotIn("total", got["completeness"])
                self.assertEqual(got["rollup"]["read"], w.READ_FAILED)
            else:
                self.assertTrue(got["completeness"]["complete"])
                self.assertEqual(got["coverage"]["matched"], 2)
                self.assertEqual(got["rollup"]["read"], w.READ_ALL)

    def test_a_widened_stream_is_not_followed_and_stays_readable(self):
        def first(wanted):
            if wanted.get("cursor"):
                raise AssertionError("a widened stream was followed")
            return {"documents": [mail(1)], "searched": {"sources": ["graph_mail"]},
                    "gaps": [], "completeness": {"complete": False, "truncated": True,
                                                 "returned": 1, "reason": "meaning_continue",
                                                 "next_cursor": "m1:1:24:w"}}
        h = host({s.COMMS_SEARCH: first, s.DOCUMENTS: lambda wanted: {"documents": []},
                  s.RECORDS_SEARCH: lambda wanted: {"documents": []}})
        got = h._call(s.TOOL_NAME, {"query": "order", "since": "2026-08-01",
                                     "sources": ["graph_mail"]})
        self.assertTrue(got["completeness"]["complete"])
        self.assertNotIn("loosely_matched", got["rollup"])
        self.assertEqual(got["rollup"]["widened_more"],
                         [{"cursor": "m1:1:24:w", "reason": "meaning_continue"}])

    def test_gaps_of_many_failed_pages_are_folded_and_counted_never_dropped_unsaid(self):
        for n in (1, 10, 60):
            gaps = [{"state": "inaccessible", "reason": "query_failed", "subject": "mail",
                     "detail": "timeout"} for _ in range(n)] + [
                {"state": "unknown", "reason": f"r{i}", "subject": "x", "detail": "d"}
                for i in range(n)]
            got = w.folded(gaps)
            with self.subTest(n=n):
                self.assertLessEqual(len(got), w.GAPS_MOST)
                # every gap is counted: folded ones by count, the rest in the last
                self.assertEqual(sum(int(g.get("count") or 1) for g in got), 2 * n)
                self.assertEqual(got[0].get("count", 1), n)
                if n + 1 > w.GAPS_MOST:
                    self.assertEqual(got[-1]["reason"], "more_gaps")
                    self.assertEqual(got[-1]["count"], n + 1 - (w.GAPS_MOST - 1))

    def test_unknown_foreign_or_malformed_continuations_fail_closed(self):
        h = host({s.COMMS_SEARCH: leg(5), s.DOCUMENTS: lambda wanted: {"documents": []}})
        for cursor in ("g1:", "g1:abc", "g1:abc:x1", "g1:set:abc:h-1", "g1:abc:h0",
                       "g1:set::h0", "g1:set:" + "0" * 32 + ":h0"):
            with self.subTest(cursor=cursor):
                got = h._call(s.TOOL_NAME, {"query": "order", "cursor": cursor})
                self.assertEqual(got["error"]["code"], "invalid_input")
        # another host's list is not this one's
        other = host({s.COMMS_SEARCH: leg(80), s.DOCUMENTS: lambda wanted: {"documents": []}})
        cur = other._call(s.TOOL_NAME, {"participant": "@acme.com", "since": "2026-08-01"}
                          )["rollup"]["more_hits"]["cursor"]
        self.assertEqual(h._call(s.TOOL_NAME, {"query": "order", "cursor": cur})
                         ["error"]["code"], "invalid_input")
        # the session's gate sends a continuation to the host holding its list
        from operating.agent_session import _SET_HANDLE
        self.assertEqual(len(_SET_HANDLE.findall(json.dumps({"cursor": cur}))), 1)

    def test_a_search_with_no_period_is_one_page_as_before(self):
        comms = leg(80)
        h = host({s.COMMS_SEARCH: comms, s.DOCUMENTS: lambda wanted: {"documents": []}})
        got = h._call(s.TOOL_NAME, {"participant": "@acme.com"})
        self.assertNotIn("rollup", got)
        self.assertEqual(len(comms.calls), 1)
        self.assertEqual(got["completeness"]["next_cursor"], "c1:20")


if __name__ == "__main__":
    unittest.main()
