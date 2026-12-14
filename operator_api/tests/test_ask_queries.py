"""A query result an Ask answer cites (``sql://``) opens as how it was worked out, for the
reader it was given to only, as long as the answer is kept; a row an answer read without its
record's handle opens as the record its number names (the order a line is of).

12-02 quality watch: 13 of 15 answers right, 6 of 15 passed, because every cited ``sql://``
result read as not found (``plx.sql`` holds a result only in the answering session's host)
and ``record://sales_order_lines/...`` / ``record://receipt_lines/...`` rows had no resolver."""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace as NS

from operator_api import ask_evidence as ae
from operator_api import ask_queries as aq
from operator_api import models as m
from operator_api import simple_ask as sa
from operator_api.errors import RecordNotFound

RID = "sql://" + "1b" * 10
STATEMENT = ("SELECT total_currency AS currency, count(*) AS invoices, sum(subtotal) AS subtotal "
             "FROM sales_invoices WHERE invoice_date >= '2026-09-01' AND invoice_date < "
             "'2026-10-01' AND NOT (pilot) GROUP BY 1 ORDER BY 1")
ROWS = [["CAD", "303", "472011.04"], ["USD", "28", "350992.64"]]
INVOICES = [[f"api://sage.oe_invoice_header/{i}@v1", None, f"IN{1000 + i}",
             "2026-09-0%d" % (i % 9 + 1), "CAD", "10.00"] for i in range(3)]


def _event(rid: str = RID, statement: str = STATEMENT, rows=ROWS) -> dict:
    return {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": statement},
            "result": json.dumps({
                "result": rid, "views": ["sales_invoices"], "as_of": "2026-12-02T08:00:00Z",
                "columns": ["currency", "invoices", "subtotal"],
                "rows": [{"cells": r, "cite": f"{rid}#row={i}"} for i, r in enumerate(rows)]})}


class _View:
    """The reader's own ``plx.sql`` (``insights.read_sql`` calls it): every statement it is
    asked, answered from ``answer``."""

    def __init__(self, answer) -> None:
        self.answer, self.asked = answer, []

    def _call(self, name, args):
        assert name == "plx.sql"
        self.asked.append(args["sql"])
        return self.answer(args["sql"])


def _reads(sql: str) -> dict:
    """The one read of a traced statement's page: its rows, how many records there are and
    where they are held, as the single statement ``ask_queries._records`` writes."""
    if sql.startswith("WITH k AS"):
        rows = [r + [str(len(INVOICES)), "sage:%d" % len(INVOICES)] for r in INVOICES]
        return {"columns": ["handle", "opens", "invoice_number", "invoice_date",
                            "total_currency", "subtotal", "plx_total", "plx_systems"],
                "rows": [{"cells": r} for r in rows]}
    if sql.startswith("SELECT source_systems, count(*)"):
        return {"columns": ["source_systems", "records"],
                "rows": [{"cells": ["sage", "3"]}]}
    return {"columns": ["currency", "invoices", "subtotal"],
            "rows": [{"cells": r} for r in ROWS]}


LEAD = ["document_kind", "invoice_date", "customer", "customer_chain", "item_code", "item_name", "category",
        "description", "line_type"]


def grouped_reply(docs, *, agree=3, total=None, lines=None, systems="sage:%d") -> dict:
    """What the grouped statement returns: a document per row (its number, handle, the header
    columns every line of it agrees on, its summed revenue and currency, its line count), the
    flags of the leading columns the lines agree on (the first ``agree`` of ``LEAD``), the
    counts and the systems, on each row."""
    total = len(docs) if total is None else total
    lines = sum(int(d[5]) for d in docs) if lines is None else lines
    flags = ["true" if i < agree else "false" for i in range(len(LEAD))]
    cols = ["opens", "num", *LEAD, *[f"plx_ok{i}" for i in range(len(LEAD))], "revenue",
            "revenue_currency", "handle", "plx_lines", "plx_total", "plx_nlines",
            *[f"plx_all{i}" for i in range(len(LEAD))], "plx_systems"]
    rows = []
    for handle, number, date, customer, revenue, n in docs:
        head = ["invoice", date, customer, None, "X-1", "Soap", "Cat", "d", "item"]
        rows.append({"cells": [handle, number, *head, *flags, revenue, "CAD", handle + "#l",
                               str(n), str(total), str(lines), *flags,
                               systems % lines if "%d" in systems else systems]})
    return {"columns": cols, "rows": rows}


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.view = _View(_reads)
        self.door = ["door-1"]
        self.backend = NS(state_dir=Path(tmp.name), _ask_door_mark=lambda r: self.door[0],
                          reads=NS(run=lambda reader, fn, **kw: fn(self.view)))
        self.vince = NS(key="vince@plx")
        self.other = NS(key="ross@plx")

    def _answer(self, events) -> dict:
        tables, _more = sa._cited(events)
        items = ae.evidence_items(events, answer=ae.Answered("{{sum(%s.subtotal, CAD)}}" % RID,
                                                             "472,011.04 CAD"), environ={})
        return {"answer_id": "a1", "cited": tables, "evidence": items}

    def _keep(self, events=None) -> set[str]:
        return set(aq.keep(self.backend, self.vince, self._answer(events or [_event()]),
                           "door-1"))


class QuerySourceOpens(Fixture):
    def test_a_cited_result_opens_as_how_it_was_worked_out(self) -> None:
        answer = self._answer([_event()])
        ev = next(i for i in answer["evidence"] if i["handle"] == RID)
        self.assertEqual(ev["open_url"], "/source?handle=" + RID.replace("://", "%3A%2F%2F"))
        kept = aq.keep(self.backend, self.vince, answer, "door-1")
        self.assertEqual(set(kept), {RID})
        # in words, held where its records are (read as the reader): never a view's guess
        self.assertEqual(kept[RID]["systems"], ["Sage"])
        self.assertEqual(kept[RID]["words"], "Sage 300 sales invoices, invoice date from 1 Sep "
                         "2026 to 30 Sep 2026, Business Central records left out, "
                         "totalled by currency.")
        self.view.asked.clear()
        got = aq.open_source(self.backend, self.vince, RID, 0, advanced=True)
        q = got.query
        self.assertEqual(got.system, "Sage")
        self.assertEqual(q.reads, ["Sage 300 sales invoices"])
        self.assertEqual(q.conditions, ["invoice date from 1 Sep 2026 to 30 Sep 2026",
                                        "Business Central records left out"])
        self.assertEqual(q.grouped_by, ["currency"])
        # the rows as the answer read them (same reader, same door): not read again
        self.assertEqual((q.rows_from, q.rows), ("answer", ROWS))
        self.assertEqual(q.statement, STATEMENT)
        # the records behind it: that view's rows the same WHERE keeps, read as the reader,
        # each opening as its own source
        page = next(s for s in self.view.asked if s.startswith("WITH k AS"))
        self.assertIn("FROM sales_invoices WHERE invoice_date >= '2026-09-01' AND invoice_date "
                      "< '2026-10-01' AND NOT (pilot)) SELECT", page)
        # the page, the count and the systems are ONE read of the reader's door (each costs ~1 s)
        self.assertEqual(len(self.view.asked), 1)
        self.assertEqual(q.records_total, 3)
        self.assertEqual([r.handle for r in q.records], [r[0] for r in INVOICES])
        self.assertTrue(all(r.open_url.startswith("/source?handle=api") for r in q.records))
        self.assertIsNone(q.records_next)
        self.assertIn("sales invoices", got.text)

    def test_a_statement_over_an_earlier_result_is_kept_whole_and_reads_again(self) -> None:
        """12-09 walk: a follow-up "... FROM result" (plx.sql ``over``) was kept as the
        model's outer statement alone; no reader can read it again, so every such turn was
        withheld when its chat was reopened. The cited table keeps the whole statement
        plx.sql read (the earlier statement as the CTE ``result``)."""
        outer = "SELECT currency, subtotal FROM result WHERE currency = 'CAD'"
        whole = f"WITH result AS (\n{STATEMENT}\n)\n{outer}"
        rid2 = "sql://" + "2c" * 10
        over = {**_event(rid2, outer, ROWS[:1])}
        body = json.loads(over["result"])
        over["arguments"] = {"sql": outer, "over": RID}
        over["result"] = json.dumps({**body, "over": {"result": RID, "read_again": True,
                                                      "statement": whole}})
        table = next(t for t in sa._cited([_event(), over])[0] if t.get("result") == rid2)
        self.assertEqual(table["query"], whole)
        kept = aq.keep(self.backend, self.vince, self._answer([_event(), over]), "door-1")
        self.assertIn(rid2, kept)
        self.assertEqual(aq.store_for(self.backend).get(aq.rid_of(rid2))["statement"], whole)
        # a host that did not say the whole statement: nothing unreadable is kept as its
        # statement; the table has no result to open (``finish`` says it was not kept)
        over["result"] = json.dumps({**body, "over": {"result": RID, "read_again": True}})
        bare = next(t for t in sa._cited([_event(), over])[0] if t.get("result") != RID)
        self.assertIsNone(bare["query"])
        self.assertNotIn("result", bare)

    def test_only_its_reader_opens_it_and_an_unknown_one_is_not_found(self) -> None:
        self._keep()
        self.view.asked.clear()
        for reader, handle in ((self.other, RID), (self.vince, "sql://" + "f" * 20),
                               (self.vince, RID + "#row=0"), (self.vince, "sql://x")):
            with self.subTest(handle=handle, reader=reader.key), \
                    self.assertRaises(RecordNotFound):
                aq.open_source(self.backend, reader, handle, 0)
        self.assertEqual(self.view.asked, [])   # nothing read for a refused one

    def test_after_an_access_change_the_rows_are_read_again_as_the_reader_is_now(self) -> None:
        self._keep()
        self.door[0] = "door-2"
        # the door's parts kept for the answer's mark differ from the parts now: said
        with mock.patch("operator_api.ask_reopen_door.kept_parts", return_value={"rule": "a"}), \
                mock.patch("operator_api.ask_reopen_door.parts_now", return_value={"rule": "b"}):
            q = aq.open_source(self.backend, self.vince, RID, 0).query
        self.assertEqual(q.rows_from, "now")
        self.assertIn("changed since", q.rows_note)
        self.assertIn(STATEMENT, self.view.asked)

    def test_a_mark_that_moved_with_no_change_on_record_is_read_again_without_a_claim(self) -> None:
        # 12-05: every reopened answer said "your access, which has changed" when only the
        # mark had moved and no part of the door was known to differ
        self._keep()
        self.door[0] = "door-2"
        q = aq.open_source(self.backend, self.vince, RID, 0).query
        self.assertEqual(q.rows_from, "now")
        self.assertEqual(q.rows_note, "Read again now.")

    def test_a_result_opened_at_its_rows_lists_only_their_records(self) -> None:
        # 12-05 QC answer: "62 blocked lots" listed all 8,950 lots; opened at the rows its
        # figures came from, the records are those groups' (the statement's own GROUP BY)
        self._keep()
        got = aq.open_source(self.backend, self.vince, RID + "#rows=1", 0)
        self.assertEqual(got.handle, RID + "#rows=1")      # paging keeps the rows
        self.assertEqual(got.query.records_for, ["USD"])
        page = [sql for sql in self.view.asked if sql.startswith("WITH k AS")][-1]
        self.assertIn("lower(CAST(\"total_currency\" AS text)) = 'usd'", page)
        # a blank or junk key last, never first
        self.assertIn("!~ '[[:alnum:]]{2}'", page)

    def test_later_record_pages_reread_on_changed_or_unknown_access(self):
        self._keep()
        fresh = {**_reads(STATEMENT), "rows": [{"cells": ["CAD", "303", None]}]}
        self.view.answer = lambda sql: fresh if sql == STATEMENT else _reads(sql)
        for mark in ("door-2", None):
            self.door[0] = mark
            for offset in (0, 3):
                q = aq.open_source(self.backend, self.vince, RID, offset).query
                self.assertEqual(q.rows_from, "now")
                self.assertEqual(q.rows, [["CAD", "303", None]])
                with self.assertRaises(RecordNotFound):
                    aq.open_source(self.backend, self.vince, RID + "#rows=1", offset)
        self.view.answer = lambda sql: {"error": {"code": "not_permitted", "message": "no"}}
        with self.assertRaises(RecordNotFound):
            aq.open_source(self.backend, self.vince, RID, 3)

    def test_raw_grants_are_rechecked_on_every_page_even_with_the_same_mark(self):
        statement = "SELECT currency, invoices, subtotal FROM portal.summary"
        self._keep([_event(statement=statement)])
        for offset in (0, 3):
            self.view.answer = lambda sql: {**_reads(STATEMENT),
                                            "rows": [{"cells": ["CAD", "303", None]}]}
            q = aq.open_source(self.backend, self.vince, RID, offset).query
            self.assertEqual(q.rows_from, "now")
            self.assertEqual(q.rows, [["CAD", "303", None]])
            self.view.answer = lambda sql: {"error": {"code": "not_permitted", "message": "no"}}
            with self.assertRaises(RecordNotFound):
                aq.open_source(self.backend, self.vince, RID, offset)

    def test_a_result_kept_in_part_is_read_whole_again(self) -> None:
        many = [_event(rows=ROWS)]
        answer = self._answer(many)
        answer["cited"][0]["records"] = 5   # the session read 2 of 5 rows
        aq.keep(self.backend, self.vince, answer, "door-1")
        q = aq.open_source(self.backend, self.vince, RID, 0).query
        self.assertEqual(q.rows_from, "now")
        self.assertIn("2 of its 5 rows", q.rows_note)

    def test_records_page_on_until_the_last(self) -> None:
        self._keep()
        old = aq.RECORDS_PAGE
        aq.RECORDS_PAGE = 2
        self.addCleanup(setattr, aq, "RECORDS_PAGE", old)
        big = [[f"api://x/{i}@v1", None, f"IN{i}", "2026-09-01", "CAD", "1"] for i in range(5)]

        def reads(sql):
            if sql.startswith("WITH k AS"):
                off = int(re.search(r"OFFSET (\d+)", sql).group(1))
                return {"columns": ["handle", "opens", "invoice_number", "invoice_date",
                                    "total_currency", "subtotal", "plx_total", "plx_systems"],
                        "rows": [{"cells": [*r, "5", "sage:5"]} for r in big[off:off + 2]]}
            return _reads(sql)
        self.view.answer = reads
        seen, offset = [], 0
        while offset is not None:
            q = aq.open_source(self.backend, self.vince, RID, offset).query
            seen += [r.handle for r in q.records]
            offset = q.records_next
        self.assertEqual(seen, [r[0] for r in big])   # every record reached, none twice

    def test_a_joined_result_says_its_records_cannot_be_listed(self) -> None:
        joined = ("SELECT c.name, sum(i.total) FROM sales_invoices i JOIN customers c ON "
                  "c.handle = i.customer_handle GROUP BY 1")
        self._keep([_event(statement=joined)])
        q = aq.open_source(self.backend, self.vince, RID, 0).query
        self.assertEqual(q.records, [])
        self.assertIn("cannot be listed one by one", q.records_note)
        self.assertFalse(any(s.startswith("WITH k AS") for s in self.view.asked))

    def test_the_card_says_its_systems_and_words_and_the_sql_is_advanced_only(self) -> None:
        """12-02 live: the revenue card said "BC" for Sage lines and showed the statement's
        text to every reader."""
        ev = next(i for i in self._answer([_event()])["evidence"] if i["handle"] == RID)
        item = m.EvidenceItem.model_validate({k: v for k, v in ev.items()
                                              if k in m.EvidenceItem.model_fields})
        answer = m.AnswerPayload.model_construct(evidence=[item])
        kept = {RID: {"systems": ["Sage"], "system": "Sage", "words": "Sage 300 sales invoices."}}
        plain = aq.finish(answer, kept, advanced=False).evidence[0]
        self.assertEqual((plain.system, plain.excerpt, plain.open_url),
                         ("Sage", "Sage 300 sales invoices.", item.open_url))
        both = aq.finish(answer, {RID: {"systems": ["Sage", "BC"], "system": "Query", "words": "x"}}, True)
        self.assertEqual(both.evidence[0].system, "Query")
        # 12-05 owner: an Advanced reader's card is words too; the statement is on the page
        self.assertEqual(both.evidence[0].excerpt, "x")
        got = aq.finish(answer, {}, advanced=False).evidence[0]
        self.assertIsNone(got.open_url)
        self.assertIn("not kept with the answer", got.no_link)
        self.assertEqual(got.system, "Query")
        self.assertIsNone(got.excerpt)
        # the page: the statement only for an Advanced reader
        self._keep()
        self.assertIsNone(aq.open_source(self.backend, self.vince, RID, 0).query.statement)
        self.assertEqual(aq.open_source(self.backend, self.vince, RID, 0, advanced=True)
                         .query.statement, STATEMENT)


class PresentedForPeople(unittest.TestCase):
    """12-05 owner ("disgusting"): what sits around an answer reads as people read it: the
    working's conditions in words, an agreed measure in plain words, a query card in words;
    never a statement's text, a quoted list of values or a column name of a measure."""

    STORED = {
        "cited": [
            {"about": "supplier invoices", "columns": ["supplier", "amount"], "rows": [],
             "records": 11, "result": "sql://a1",
             "query": "SELECT supplier, amount FROM supplier_invoices WHERE supplier_code = "
                      "'BLAN01' AND document_number IN ('1752','1766','1808','1847','1849',"
                      "'1853') AND document_date >= '2025-01-01' AND document_date >= "
                      "'2025-01-01' AND (supplier ILIKE '%stork%' OR carrier ILIKE '%stork%')",
             "work": {"views": ["supplier_invoices"], "filters": [], "more_filters": 0}},
            {"about": "orders", "columns": ["n"], "rows": [], "records": 22,
             "result": "sql://a2",
             "query": "SELECT count(*) AS n FROM sales_orders WHERE order_date >= "
                      "current_date - 365 AND order_date >= current_date - 365",
             "work": {"views": ["sales_orders"], "filters": [], "more_filters": 0}}],
        "definitions": [{"id": "open_orders", "name": "Open sales orders",
                         "definition": "x (open_state='live')", "owner": "Customer Service",
                         "version": "v1"}],
        "evidence": [{"handle": "sql://a1", "system": "Sage", "kind": "Calculation",
                      "title": "Computed from supplier invoices",
                      "excerpt": "reads supplier_invoices; where supplier_code = 'BLAN01'"}],
    }

    def test_a_kept_turn_reads_in_words_and_twice_is_the_same(self) -> None:
        import copy
        got = aq.present(copy.deepcopy(self.STORED))
        said = got["cited"][0]["work"]["said"]
        self.assertEqual(said, ["document date on or after 1 Jan 2025",
                                "supplier code is BLAN01",
                                "document number is one of 6 listed values",
                                "supplier contains \u201cstork\u201d or carrier contains "
                                "\u201cstork\u201d"])
        self.assertEqual(got["cited"][1]["work"]["said"], ["order date in the last 365 days"])
        plain = got["definitions"][0]["plain"]
        self.assertNotIn("open_state", plain)
        self.assertNotIn("=", plain)
        card = got["evidence"][0]["excerpt"]
        self.assertTrue(card.startswith("Sage 300 supplier invoices, "), card)
        for raw in ("supplier_code", "'", "IN (", "ILIKE", "1752"):
            self.assertNotIn(raw, card + " ".join(said))
        # a turn kept under older words is worded again as people read it now
        stale = copy.deepcopy(self.STORED)
        stale["cited"][1]["work"]["said"] = ["order date in the last 365 days", "order date in the last 365 days"]
        self.assertEqual(aq.present(stale)["cited"][1]["work"]["said"], ["order date in the last 365 days"])
        again = aq.present(copy.deepcopy(got))
        self.assertEqual(again, got)
        # the answer's own figures and text are never touched
        self.assertEqual([t["query"] for t in got["cited"]],
                         [t["query"] for t in self.STORED["cited"]])

    def test_an_unworkable_statement_keeps_its_card_and_says_so_in_the_log(self) -> None:
        import copy
        bad = copy.deepcopy(self.STORED)
        with mock.patch.object(aq, "describe", side_effect=ValueError("x")), \
                self.assertLogs("operator_api.ask_queries", "WARNING") as logged:
            got = aq.present(bad)
        self.assertEqual(got["evidence"][0]["excerpt"], self.STORED["evidence"][0]["excerpt"])
        self.assertIn("card not worded", " ".join(logged.output))


class CalculationReason(unittest.TestCase):
    def test_a_calculation_over_sage_rows_says_it_opens_here(self) -> None:
        from operator_api.source_links import no_link_reason
        self.assertIn("it opens here", no_link_reason(RID, "Sage"))


class MeasureResults(Fixture):
    def test_a_kept_measure_result_keeps_the_statement_it_carries_and_lists_its_lines(self):
        """A turn kept before 12-09 read revenue with {"measure": "revenue"}: its result
        carries the catalogue entry and statement it was made with, and opens as it was;
        its records are the invoice lines summed, each opening as its invoice. One kept
        without its entry is never given a statement made again from the catalogue (the
        catalogue left the Ask): it has none, and says nothing it did not read."""
        from operating import measures
        args = {"measure": "revenue", "period": "2026-09"}
        made, entry = measures.statement("revenue", None, None, False, "2026-09", None, None,
                                         False)
        event = {"type": "tool_call", "name": "plx.sql", "arguments": args,
                 "result": json.dumps({"result": RID, "views": ["sales_invoice_lines"],
                                       "columns": ["revenue_currency", "value"],
                                       "rows": [{"cells": ["CAD", "472011.04"], "cite": RID + "#row=0"}]})}
        bare = sa._cited([event])[0][0]
        self.assertEqual((bare["query"], bare["measure"]), (None, None))
        self.assertNotIn("result", bare)
        # as the session really gets it: the entry through the host's output boundary,
        # its text in untrusted_text envelopes (12-02 live: the statement was lost here)
        from operating.mcp_server_results import _firewall
        walled = _firewall({"result": RID, "views": ["sales_invoice_lines"],
                            "columns": ["revenue_currency", "value"],
                            "rows": [{"cells": ["CAD", "1.00"], "cite": RID + "#row=0"}],
                            "measure": entry}, "plx.sql")
        self.assertIn("untrusted_text", json.dumps(walled["measure"]))
        table = got = sa._cited([{**event, "result": json.dumps(walled)}])[0][0]
        self.assertEqual((got["result"], got["query"], got["measure"]["name"]),
                         (RID, made, "Revenue invoiced"))
        self.assertEqual(table["measure"]["id"], "revenue")
        self.assertEqual(set(aq.keep(self.backend, self.vince, {"cited": [table]}, "door-1")),
                         {RID})
        invoice = "api://sage.oe_invoice_header/7@v1"

        def reads(sql):
            if sql.startswith("SELECT source_systems, count(*)"):
                return {"columns": ["source_systems", "records"], "rows": [{"cells": ["sage", "1"]}]}
            if sql.startswith("WITH k AS"):
                self.assertIn("invoice_handle AS opens", sql)
                return grouped_reply([(invoice, "IN7", "2026-09-04", "Stoney Creek YMCa",
                                       "472011.04", 3)], agree=4)
            raise AssertionError(sql)
        self.view.answer = reads
        q = aq.open_source(self.backend, self.vince, RID, 0).query
        self.assertTrue(q.measure.startswith("Revenue invoiced: "))
        # no default pilot exclusion (owner 12-09, a1867b7c62): BC pilot records are counted,
        # so no condition says they are left out; the statement's own conditions are said
        self.assertNotIn("Business Central records left out", q.conditions)
        self.assertIn("invoice date from 1 Sep 2026 to 30 Sep 2026", q.conditions)
        self.assertEqual([(r.handle, r.label) for r in q.records], [(invoice, "IN7")])
        # a document, not a line: its header columns the lines agree on, its sum, its line count
        # (the view's lines lead with document_kind: its header leads with it too)
        self.assertEqual(q.records_columns, ["invoice_number", "document_kind", "invoice_date",
                                             "customer", "customer_chain", "revenue",
                                             "revenue_currency", "lines"])
        self.assertEqual(q.records[0].cells, ["IN7", "invoice", "2026-09-04", "Stoney Creek YMCa",
                                              None, "472011.04", "CAD", "3"])
        self.assertEqual((q.records_group, q.records_by_line, q.records_total, q.records_lines),
                         ("invoice", False, 1, 3))


LINES_STATEMENT = ("SELECT revenue_currency, sum(revenue) AS value, count(*) AS row_count FROM "
                   "sales_invoice_lines WHERE (NOT (pilot)) AND invoice_date >= '2026-09-01' "
                   "AND invoice_date < '2026-10-01' GROUP BY revenue_currency")


class RecordsByDocument(Fixture):
    """12-02 live: 'Records behind it (1,512)' listed IN1000180004 seven times, one row per
    invoice line. Lines of a document list as the document, with a way to see the lines."""

    def _open(self, reply, *, by_line=False, offset=0):
        self._keep([_event(statement=LINES_STATEMENT)])
        self.view.answer = lambda sql: reply(sql)
        self.view.asked.clear()
        return aq.open_source(self.backend, self.vince, RID, offset, by_line=by_line).query

    def test_lines_of_documents_list_once_per_document_in_one_read(self) -> None:
        docs = [(f"api://sage.oe_invoice_header/{i}@v1", f"IN{i}", "2026-09-01", "Acme",
                 f"{10 * (i + 1)}.50", i + 1) for i in range(4)]
        q = self._open(lambda sql: grouped_reply(docs, lines=10) if sql.startswith("WITH k AS")
                       else _reads(sql))
        self.assertEqual(len(self.view.asked), 1)
        sql = self.view.asked[0]
        # grouped by the document's own handle and number, the statement's own sum, in its
        # currency: the rows add up to the figure
        self.assertIn("GROUP BY opens, num, revenue_currency", sql)
        self.assertIn("sum(revenue) AS revenue", sql)
        self.assertEqual([r.handle for r in q.records], [d[0] for d in docs])
        self.assertEqual([r.cells[0] for r in q.records], [d[1] for d in docs])
        self.assertTrue(all(r.open_url.startswith("/source?handle=api") for r in q.records))
        self.assertEqual((q.records_total, q.records_lines, q.records_group), (4, 10, "invoice"))
        self.assertEqual(q.records_columns[-1], "lines")
        self.assertEqual(sum(int(r.cells[-1]) for r in q.records), 10)

    def test_the_header_columns_stop_where_a_document_lines_disagree(self) -> None:
        docs = [("api://sage.oe_invoice_header/1@v1", "IN1", "2026-09-01", "Acme", "5.00", 2)]
        q = self._open(lambda sql: grouped_reply(docs, agree=2) if sql.startswith("WITH k AS")
                       else _reads(sql))
        # the view's lines lead with document_kind, then the invoice's date: the header takes
        # the leading columns the document's lines agree on (two here) and stops at the customer
        self.assertEqual(q.records_columns, ["invoice_number", "document_kind", "invoice_date",
                                             "revenue", "revenue_currency", "lines"])
        self.assertEqual(q.records[0].cells, ["IN1", "invoice", "2026-09-01", "5.00", "CAD", "2"])

    def test_each_line_is_one_request_away_and_still_opens_its_document(self) -> None:
        def reply(sql):
            self.assertNotIn("GROUP BY opens", sql)
            self.assertIn("invoice_handle AS opens", sql)
            return {"columns": ["handle", "opens", "invoice_number", "invoice_date", "revenue",
                                "revenue_currency", "plx_total", "plx_systems"],
                    "rows": [{"cells": [f"api://l/{i}", "api://sage.oe_invoice_header/1@v1",
                                        "IN1", "2026-09-01", "1.00", "CAD", "7", "sage:7"]}
                             for i in range(2)]}
        q = self._open(reply, by_line=True)
        self.assertTrue(q.records_by_line)
        self.assertEqual((q.records_total, q.records_lines, q.records_group), (7, 7, "invoice"))
        self.assertEqual({r.handle for r in q.records}, {"api://sage.oe_invoice_header/1@v1"})
        self.assertEqual(q.records_next, 2)

    def test_a_view_without_a_document_pairing_lists_its_own_rows(self) -> None:
        self._keep()
        self.assertIsNone(aq.open_source(self.backend, self.vince, RID, 0).query.records_group)

    def test_the_page_names_the_system_holding_most_records_and_the_others(self) -> None:
        """12-02: the September invoices read held 331 Sage rows and 2 Business Central pilot
        ones; the card read 'Query'. The chip is Sage; the words name both."""
        docs = [("api://sage.oe_invoice_header/1@v1", "IN1", "2026-09-01", "Acme", "5.00", 2)]
        got = None

        def reply(sql):
            return grouped_reply(docs, systems="sage:331 | bc:2")
        self._keep([_event(statement=LINES_STATEMENT)])
        self.view.answer = reply
        got = aq.open_source(self.backend, self.vince, RID, 0)
        self.assertEqual(got.system, "Sage")
        self.assertEqual(got.query.systems, ["Sage", "BC"])
        self.assertTrue(got.query.reads[0].startswith("Sage 300 + BC "))

    def test_two_systems_holding_the_same_number_stay_query_and_none_known_too(self) -> None:
        self.assertEqual(aq.system_of_tally({"Sage": 5, "BC": 5}), "Query")
        self.assertEqual(aq.system_of_tally({}), "Query")
        self.assertEqual(aq.system_of_tally({"Sage": 6, "BC": 5}), "Sage")
        self.assertEqual(aq.system_of_tally({"BC": 2}), "BC")
        self.assertEqual(aq.systems_tally("sage:331 | bc,sage:2 | :x | junk"),
                         {"Sage": 333, "BC": 2})

    def test_the_answer_card_names_sage_for_a_read_with_a_few_pilot_rows(self) -> None:
        """The second Evidence card read 'Query' for the September invoices (sage + 2 bc)."""
        def reads(sql):
            if sql.startswith("SELECT source_systems, count(*)"):
                return {"columns": ["source_systems", "records"],
                        "rows": [{"cells": ["sage", "331"]}, {"cells": ["bc", "2"]}]}
            return _reads(sql)
        self.view.answer = reads
        kept = aq.keep(self.backend, self.vince, self._answer([_event()]), "door-1")
        self.assertEqual((kept[RID]["system"], kept[RID]["systems"]), ("Sage", ["Sage", "BC"]))
        ev = next(i for i in self._answer([_event()])["evidence"] if i["handle"] == RID)
        item = m.EvidenceItem.model_validate({k: v for k, v in ev.items()
                                              if k in m.EvidenceItem.model_fields})
        answer = m.AnswerPayload.model_construct(evidence=[item])
        self.assertEqual(aq.finish(answer, kept, advanced=False).evidence[0].system, "Sage")


class SavedQueryRows(Fixture):
    """A row with a number, but no unique original record. Use the real answer path."""

    @staticmethod
    def events():
        event = _event(statement="SELECT order_number, customer, quantity FROM orders")
        raw = {"result": RID, "views": [], "row_count": 80,
               "columns": ["order_number", "customer", "quantity"],
               "rows": [{"cells": ["OR9800", "Other", "109"], "cite": f"{RID}#row=0"}]}
        page = {**raw, "rows": [{"cells": ["OR9842", "Party", "284"], "cite": f"{RID}#row=50"}]}
        return [{**event, "result": raw},
                {**event, "arguments": {"page": RID, "offset": 50}, "result": page}]

    def payload(self, events=None, find=None):
        text = "OR9842 has 284 units."
        ran = sa.SimpleRun(text=text, agent_text=text, unverified=[], events=events or self.events(),
                           seconds=1.0, stopped=False, failure=None)
        return sa.answer_payload(ran, "q", "c", 1, "k" * 24, state_dir=self.backend.state_dir,
                                 find_rows=find or (lambda *args, **kwargs: []))

    def finish(self, payload, mark="door-1"):
        kept = aq.keep(self.backend, self.vince, payload, mark)
        return aq.present(aq.finish(payload, kept, advanced=False)).evidence[0]

    def test_search_only_reopen_keeps_explicit_empty_private_slots(self):
        from operator_api import ask_plain, work_log
        payload = self.payload([{"type": "tool_call", "name": "plx.search", "arguments": {},
                                 "result": {"documents": [{"title": "Example"}]}}])
        self.assertEqual(payload._sql_tables, ())
        self.assertNotIn("_sql_tables", payload.model_dump())
        store = mock.Mock()
        store.record.return_value = None
        notes = work_log.Notes(store, lambda _: None)
        notes.memory = mock.Mock()
        notes.ask(self.vince, payload.model_copy(), door_mark="door-1")
        self.assertNotIn("_sql_tables", notes.memory.observe.call_args.args[-1])
        detail = store.record.call_args.kwargs["detail"]
        kept = json.loads(work_log._kept_detail(detail))
        self.assertEqual(kept["_sql_tables"], [])
        self.assertNotIn("_sql_tables", ask_plain.for_person(kept))

    def test_statementless_sql_keeps_private_provenance_beside_a_search(self):
        from operator_api import ask_plain, ask_reopen as ar, work_log
        search = {"type": "tool_call", "name": "plx.search", "arguments": {},
                  "result": {"documents": [{"title": "Example"}]}}
        page = self.events()[1]
        over = {**page, "arguments": {"sql": "SELECT * FROM result", "over": RID}}
        for event in (page, over):
            with self.subTest(arguments=event["arguments"]):
                payload = self.payload([search, event])
                self.assertEqual(payload._sql_tables, (1,))
                self.assertIsNone(payload.cited[1].query)
                self.assertNotIn("_sql_tables", payload.model_dump())
                store = mock.Mock()
                store.record.return_value = None
                notes = work_log.Notes(store, lambda _: None)
                notes.memory = mock.Mock()
                notes.ask(self.vince, payload.model_copy(), door_mark="door-1")
                self.assertNotIn("_sql_tables", notes.memory.observe.call_args.args[-1])
                detail = store.record.call_args.kwargs["detail"]
                kept = json.loads(work_log._kept_detail(detail))
                self.assertEqual(kept["_sql_tables"], [1])
                with mock.patch.object(ar, "full_reader", return_value=frozenset()):
                    self.assertEqual(ar.check(self.backend, self.other, kept, [], "door-1",
                                              shared_owner_key=self.vince.key)[0], ar.NOT_KEPT)
                    self.assertIsNone(ar.check(self.backend, self.vince, kept, [], "door-1")[0])
                self.assertNotIn("_sql_tables", ask_plain.for_person(kept))

    def test_attachment_ownership_survives_work_log_and_reopen(self):
        from operator_api import ask_plain, work_log
        from operator_api.models import EvidenceItem

        a, b, c = (f"graph-mail://box/m@tag#attachment={n}" for n in "abc")
        search = {"type": "tool_call", "name": "plx.search", "arguments": {},
                  "result": {"documents": [
                      {"citation": a, "handle": b, "quantity": "284.004"},
                      {"citation": b, "handle": a, "quantity": "284"},
                      {"citation": b, "handle": c, "quantity": "11"},
                  ]}}
        page = self.events()[1]
        page["result"].update(columns=["handle", "citation", "order_number", "quantity"],
                              rows=[{"cells": [a, c, "OR9842", "284"]}])
        payload = self.payload([search, page])
        payload.evidence = [EvidenceItem(handle=h, system="Email", kind="File", title="Original")
                            for h in (a, b, c)]
        self.assertEqual(payload._sql_tables, (1,))
        expected = {a: [0, 1], b: [0], c: []}
        fresh = ask_plain.for_person(aq.present(payload))
        self.assertEqual({e.handle: e.read_in for e in fresh.evidence}, expected)
        store = mock.Mock()
        store.record.return_value = None
        notes = work_log.Notes(store, lambda _: None)
        notes.memory = mock.Mock()
        notes.ask(self.vince, payload.model_copy(), door_mark="door-1")
        self.assertNotIn("_sql_tables", notes.memory.observe.call_args.args[-1])
        detail = store.record.call_args.kwargs["detail"]
        kept = json.loads(work_log._kept_detail(detail))
        self.assertEqual(kept["_sql_tables"], [1])
        # A reopen must recompute ownership even for an earlier, incorrect attribution.
        for item in kept["evidence"]:
            item["read_in"] = [1]
        reopened = ask_plain.for_person(aq.present(kept))
        self.assertNotIn("_sql_tables", reopened)
        self.assertEqual({e["handle"]: e["read_in"] for e in reopened["evidence"]}, expected)
        self.assertEqual(reopened["direct_answer"], fresh.direct_answer)

    def test_sparse_saved_page_verifies_only_its_original_absolute_row(self):
        from operator_api.serving import open_url
        payload = self.payload()
        original = payload.evidence[0]
        self.assertTrue(original.handle.startswith("record://"))
        self.assertIsNone(original.open_url)
        self.assertNotIn("_query_row", original.model_dump())
        card = self.finish(payload)
        self.assertEqual(aq.saved_row(card.handle), (RID, 1, 50))
        self.assertEqual(card.open_url, open_url(card.handle))
        self.assertEqual((card.system, card.kind), ("Query", "Saved query row"))
        self.assertIn(original.title, card.title)
        self.assertEqual(card.excerpt, original.excerpt)
        self.assertEqual(card.read_in, [0])
        self.assertFalse(card.external_url)
        self.view.asked.clear()
        self.view.answer = lambda sql: {**self.events()[1]["result"], "row_count": 1}
        view = aq.open_source(self.backend, self.vince, card.handle, 0, advanced=True)
        self.assertEqual(view.label, card.kind)
        self.assertEqual(view.handle, card.handle)
        self.assertEqual(view.query.rows_from, "answer")
        self.assertEqual(view.query.row_count, 1)
        self.assertEqual(view.query.rows, [["OR9842", "Party", "284"]])
        self.assertEqual(view.query.columns, ["order_number", "customer", "quantity"])
        self.assertIsNone(view.query.statement)
        self.assertEqual(view.query.records, [])
        self.assertNotIn("OR9800", view.model_dump_json())
        self.assertEqual(len(self.view.asked), 1)
        self.assertTrue(self.view.asked[0].endswith("OFFSET 50 LIMIT 1"))
        self.assertIn(self.events()[0]["arguments"]["sql"], self.view.asked[0])

    def test_even_an_unchanged_door_cannot_open_a_redacted_missing_or_changed_row(self):
        h = self.finish(self.payload()).handle
        current = {**self.events()[1]["result"], "row_count": 1}
        for result in ({"error": {"code": "not_permitted", "message": "no"}},
                       {**current, "rows": []},
                       {**current, "rows": [{"cells": ["OR9842", None, "284"]}]},
                       {**current, "rows": [{"cells": ["OR9842", "Party", "816"]}]},
                       {**current, "columns": ["code", "who", "quantity"]}):
            self.view.answer = lambda sql: result
            for offset in (0, 2):
                with self.assertRaises(RecordNotFound):
                    aq.open_source(self.backend, self.vince, h, offset)
            with self.assertRaises(RecordNotFound):
                aq.kept_for(self.backend, self.vince, h)

    def test_malformed_or_truncated_live_result_never_validates_a_saved_row(self):
        h = self.finish(self.payload()).handle
        valid = {**self.events()[1]["result"], "row_count": 1}
        row = valid["rows"][0]
        cases = [{"row_count": n} for n in (True, 0, 2, 80, 1.0, "1", None)]
        cases.extend({"rows": value} for value in (
            [row, row], [row, None], [None], row, ["bad"], None,
            [{"cells": row["cells"] + ["extra"]}], [{"cells": row["cells"][:-1]}],
            [{"cells": tuple(row["cells"])}], [{"cells": None}], [{**row, "truncated": True}],
            [{"cells": ["OR9842", {"untrusted_text": "Party", "truncated": True}, "284"]}]))
        cases.append({"truncated": True})
        for changes in cases:
            self.view.answer = lambda sql: {**valid, **changes}
            with self.assertRaises(RecordNotFound):
                aq.open_source(self.backend, self.vince, h, 0)

    def test_permitted_null_with_masked_columns_is_still_the_same_saved_row(self):
        events = self.events()
        events[1]["result"]["rows"][0]["cells"][1] = None
        h = self.finish(self.payload(events)).handle
        self.view.answer = lambda sql: {**events[1]["result"], "row_count": 1, "partial": True}
        got = aq.open_source(self.backend, self.vince, h, 0)
        self.assertEqual(got.query.rows, [["OR9842", None, "284"]])

    def test_other_readers_changed_or_unknown_door_and_tampered_row_fail_closed(self):
        h = self.finish(self.payload()).handle
        self.view.asked.clear()
        for reader, door, handle in (
                (self.other, "door-1", h), (self.vince, "door-2", h), (self.vince, None, h),
                (self.vince, "door-1", h.replace("#saved=1.", "#saved=0.")),
                (self.vince, "door-1", h.replace("#saved=1.", "#saved=2.")),
                (self.vince, "door-1", h.replace(".50.", ".11.")),
                (self.vince, "door-1", h + "#rows=0")):
            self.door[0] = door
            with self.assertRaises(RecordNotFound):
                aq.open_source(self.backend, reader, handle, 1)
            with self.assertRaises(RecordNotFound):
                aq.kept_for(self.backend, reader, handle)
        self.assertEqual(self.view.asked, [])

    def test_missing_or_changed_saved_row_never_opens_or_links(self):
        payload = self.payload()
        card = self.finish(payload)
        store = aq.store_for(self.backend)
        saved = store.get(aq.rid_of(RID))
        for value in (None, {**saved, "rows": saved["rows"][:1]},
                      {**saved, "rows": list(reversed(saved["rows"]))},
                      {**saved, "columns": list(reversed(saved["columns"]))},
                      {**saved, "reader": self.other.key}, {**saved, "door_mark": None}):
            with mock.patch.object(store, "get", return_value=value):
                with self.assertRaises(RecordNotFound):
                    aq.open_source(self.backend, self.vince, card.handle, 0)
                self.assertIsNone(self.finish(payload).open_url)

    def test_no_invented_link_without_a_kept_result_unambiguous_cite_and_known_door(self):
        payload = self.payload()
        self.assertIsNone(aq.finish(payload, {}, advanced=True).evidence[0].open_url)
        for cite in (None, "sql://" + "c" * 20 + "#row=50"):
            events = self.events()
            events[1]["result"]["rows"][0]["cite"] = cite
            self.assertIsNone(self.finish(self.payload(events)).open_url)
        events = self.events()
        events[0]["result"]["rows"][0]["cells"][0:2] = ["OR9842", "Party"]
        self.assertIsNone(self.finish(self.payload(events)).open_url)
        self.assertIsNone(self.finish(payload, mark=None).open_url)

    def test_conflicting_page_identity_offset_or_snapshot_invalidates_links(self):
        for args, extra in (
                ({"page": RID, "offset": True}, {}),
                ({"page": RID, "offset": -1}, {}),
                ({"page": RID, "offset": 51}, {}),
                ({"page": RID, "offset": 50}, {"continue": {"from": 51}}),
                ({"page": "sql://" + "2c" * 10, "offset": 50}, {}),
                ({"page": RID, "offset": 50}, {"as_of": "2026-01-01T00:00:00Z"})):
            events = self.events()
            events[1]["arguments"] = args
            events[1]["result"].update(extra)
            self.assertIsNone(self.finish(self.payload(events)).open_url)

    def test_second_statement_invalidates_even_a_prior_page_and_an_over_query(self):
        for args, extra in (
                ({"sql": "SELECT * FROM another"}, {}),
                ({"sql": "SELECT * FROM result", "over": "sql://" + "2c" * 10},
                 {"over": {"statement": "WITH result AS (SELECT 1) SELECT * FROM result"}})):
            events = self.events()
            repeat = {**events[0], "arguments": args, "result": {**events[0]["result"], **extra}}
            self.assertIsNone(self.finish(self.payload([*events, repeat])).open_url)

    def test_an_unreadable_citation_number_is_not_a_row(self):
        self.assertEqual(ae._row_ref({"result": RID}, {"cite": RID + "#row=bad"}), (RID, None))
        with mock.patch("operator_api.ask_evidence.int", side_effect=ValueError, create=True):
            self.assertEqual(ae._row_ref({"result": RID}, {"cite": RID + "#row=50"}), (RID, None))

    def test_conflicting_readings_of_one_cite_are_not_linked(self):
        for change in ("cells", "columns"):
            events = self.events()
            duplicate = json.loads(json.dumps(events[-1]))
            if change == "cells":
                duplicate["result"]["rows"][0]["cells"][2] = "844"
            else:
                duplicate["result"]["columns"][-1] = "price"
            self.assertIsNone(self.finish(self.payload([*events, duplicate])).open_url)

    def test_resolved_record_keeps_its_own_handle(self):
        payload = self.payload(find=lambda *args, **kwargs: ["api://order/9842@v1"]
                               if args[2] == "OR9842" else [])
        card = self.finish(payload)
        self.assertEqual(card.handle, "api://order/9842@v1")
        self.assertNotEqual(card.kind, "Saved query row")


class LineRowsOpenTheirRecord(unittest.TestCase):
    """A row read from a line view without its handle (``record://sales_order_lines/OR...``)
    opens as the record its number names: every line of that number points at one order."""

    LINES = {("sales_order_lines", "order_number", "OR1"): ["api://order/1@v1"],
             ("purchase_orders", "po_number", "PO4847"): ["api://po/4847@v1"]}

    def find(self, view, column, number):
        return self.LINES.get((view, column, number), [])

    def test_a_line_row_opens_its_order_and_a_number_is_looked_for_in_every_view_read(self):
        items = [{"handle": "record://sales_order_lines/OR1", "_view": "sales_order_lines",
                  "_num_col": "order_number", "_number": "OR1"},
                 # a receipt row whose number is its PO's: found in the other view read
                 {"handle": "record://receipt_lines/PO4847", "_view": "receipt_lines",
                  "_views": ["receipt_lines", "purchase_orders"], "_num_col": "po_number",
                  "_number": "PO4847"}]
        self.assertEqual(ae.resolve_rows(items, self.find), 2)
        self.assertEqual([i["handle"] for i in items], ["api://order/1@v1", "api://po/4847@v1"])

    def test_the_source_page_resolves_an_old_row_handle_and_refuses_an_ambiguous_one(self):
        self.assertEqual(ae.row_record(self.find, "record://sales_order_lines/OR1"),
                         "api://order/1@v1")
        two = lambda v, c, n: ["api://a@v1", "api://b@v1"] if c == "order_number" else []
        self.assertIsNone(ae.row_record(two, "record://sales_order_lines/OR1"))
        self.assertIsNone(ae.row_record(self.find, "record://sales_order_lines/NOPE"))
        self.assertIsNone(ae.row_record(self.find, "record://x; drop/1"))


if __name__ == "__main__":
    unittest.main()


class WorkingForAClerk(unittest.TestCase):
    """12-05 owner round 2: the same window said once; the same column said once in an OR;
    a spreadsheet row quoted under its sheet's own header, or only a few of its values."""

    def test_one_window_over_several_dates_and_one_column_in_an_or(self) -> None:
        said = aq.worded("SELECT 1 FROM sales_orders WHERE order_date >= current_date - 365 "
                         "AND invoice_date >= current_date - 365 AND ship_date >= current_date - 365 "
                         "AND status = 'open'", [])[1]
        self.assertEqual(said, ["order date, invoice date or ship date in the last 365 days",
                                "status is open"])
        self.assertEqual(aq.condition_words("name ILIKE '%robertet%' OR name ILIKE '%stork%'"),
                         "name contains “robertet” or “stork”")

    def test_a_listed_column_is_narrowed_once_and_all_of_its_values_is_no_condition(self) -> None:
        """12-05 r3: "status is open or closed, status is open" read twice and contradictory."""
        said = aq.worded("SELECT 1 FROM purchase_orders WHERE status IN ('open','closed') "
                         "AND status = 'open' AND verdict = 'unknown'", [])[1]
        self.assertEqual(said, ["status is open", "verdict is unknown"])
        self.assertEqual(aq.worded("SELECT 1 FROM purchase_orders p WHERE p.status IN "
                                   "('open','closed','draft','unknown')", [])[1], [])
        self.assertEqual(aq.worded("SELECT 1 FROM purchase_orders WHERE status IN "
                                   "('open','closed','unknown')", [])[1], ["status not draft"])
        # a value the column's documentation does not list is said as written
        self.assertEqual(aq.worded("SELECT 1 FROM purchase_orders WHERE status = 'odd'", [])[1],
                         ["status is odd"])

    def test_conditions_no_value_meets_are_said_as_written_and_never_fail(self) -> None:
        """Review r3: status = open AND status = closed raised IndexError on reopen."""
        sql = "SELECT 1 FROM purchase_orders WHERE status = 'open' AND status = 'closed'"
        self.assertEqual(aq.worded(sql, [])[1], ["status is open", "status is closed"])
        self.assertTrue(aq.describe(sql, [], None).endswith("status is open, status is closed."))

    def test_the_same_column_of_two_tables_is_never_merged(self) -> None:
        """Review r3: o.status and l.status of a join are two conditions, not one."""
        sql = ("SELECT 1 FROM purchase_orders o JOIN purchase_orders l ON l.po_number = o.po_number "
               "WHERE o.status IN ('open','closed') AND l.status = 'draft' AND o.status = 'open'")
        # o's two conditions are one (open); l's stays its own (draft), never intersected to nothing
        self.assertEqual(aq.worded(sql, [])[1], ["status is open", "status is draft"])
        self.assertEqual([aq._enum_condition(t)[0] for t in ("o.status = 'open'", "l.status = 'open'",
                                                            "status = 'open'")], ["o", "l", ""])

    def test_the_live_lot_hold_reads_are_said_in_their_filters_words(self) -> None:
        """Live chat 12-05: "Read lots with one condition", "a further condition on b,
        scheduled date", "realized date is empty" and a join said as a condition."""
        self.assertEqual(aq.condition_words("qc_status IN ('Quarantine','Rejected') OR on_hold"),
                         "qc status is Quarantine or Rejected, or on hold")
        self.assertEqual(aq.condition_words(
            "b.scheduled_date BETWEEN DATE '2026-11-01' AND DATE '2026-12-31'"),
            "scheduled date from 1 Nov 2026 to 31 Dec 2026")
        self.assertEqual(aq.condition_words("(expiry_date IS NULL OR expiry_date >= CURRENT_DATE)"),
                         "no expiry date is recorded, or expiry date is on or after today")
        self.assertEqual(aq.condition_words("b.realized_date IS NULL"), "no realized date is recorded")
        self.assertEqual(aq.condition_words("item_code IS NOT NULL"), "item code is recorded")
        # a rule only the statement can say names its columns, never a table's alias
        self.assertEqual(aq.condition_words("coalesce(b.qty, 0) * 2 > s.on_hand"),
                         "a further condition on qty, on hand (the exact rule is in the statement)")
        sql = ("SELECT b.batch_code, (SELECT sum(on_hand) FROM stock s WHERE s.item_code = b.item_code) "
               "FROM batches b WHERE b.realized_date IS NULL AND b.scheduled_date BETWEEN "
               "DATE '2026-11-23' AND DATE '2026-12-31'")
        self.assertEqual(aq.worded(sql, [])[1], ["no realized date is recorded",
                                                 "scheduled date from 23 Nov 2026 to 31 Dec 2026"])
        # what a read totals by reaches the answer's working on every reopen
        turn = {"cited": [{"about": "lots", "columns": ["qc_status", "on_hold", "n"], "rows": [],
                           "query": "SELECT qc_status, on_hold, COUNT(*) AS n FROM lots GROUP BY 1,2",
                           "work": {"views": ["lots"], "filters": [], "more_filters": 0}}]}
        self.assertEqual(aq.present(turn)["cited"][0]["work"]["grouped"], ["qc status", "on hold"])

    def test_conditions_of_different_reads_in_one_statement_are_said_per_table(self) -> None:
        """Review 12-05: "qc status is Quarantine or Rejected, or on hold, item code is
        recorded, qc status is Released" read as one contradictory condition list."""
        sql = ("WITH held AS (SELECT item_code FROM lots WHERE (qc_status IN ('Quarantine','Rejected') "
               "OR on_hold) AND item_code IS NOT NULL), rel AS (SELECT item_code FROM lots WHERE "
               "qc_status='Released' AND (expiry_date IS NULL OR expiry_date >= CURRENT_DATE)), up AS "
               "(SELECT b.item_code FROM batches b JOIN products p ON p.handle = b.product_handle "
               "WHERE b.realized_date IS NULL) SELECT 1 FROM held h JOIN up ON up.item_code = h.item_code "
               "LEFT JOIN rel r ON r.item_code = h.item_code")
        self.assertEqual(aq.worded_parts(sql), [
            "lots where qc status is Quarantine or Rejected, or on hold",
            "lots where qc status is Released and no expiry date is recorded, or expiry date is on "
            "or after today",
            "batches where no realized date is recorded"])
        said = aq.worded(sql, [])[1]
        self.assertNotIn("item code is recorded", said)   # a join column filled in: not said
        # one table narrowed: no parts, the conditions say it whole
        self.assertEqual(aq.worded_parts("SELECT 1 FROM lots WHERE qc_status = 'Released' "
                                         "AND expiry_date IS NULL"), [])

    def test_a_kept_turn_says_each_untraced_figure_once(self) -> None:
        turn = {"untraced": ["640.6", "4,321"], "cited": [
            {"columns": ["on_hand"], "rows": [["-640.613"], ["3"]]}],
            "inspect": {"status": "partial", "seconds": 0.0, "plain":
                        "Checked: 2 figures not tied to any read (640.6, 4,321).",
                        "detail": ["not in any result read: 640.6, 4,321"]}}
        got = aq.present(turn)["inspect"]
        self.assertEqual(got["plain"], "Checked: 1 figure matches the rows read; 1 figure not "
                                       "found in any read.")
        self.assertEqual((got["detail"], got["not_found"]), ([], ["4,321"]))

    def test_a_row_reads_under_its_header_and_without_one_says_few_values(self) -> None:
        from operator_api.sheet_rows import sheet_row_words as words
        sheet = ("[sheet AP: 3 rows]\nr1 | Invoice | Date | Due | Amount | Paid | Ref | Note\n"
                 "r2 | 5099056 | 2025-07-16 | 2025-08-15 | 2775.50 | 2775.5 | PY1 | Braless\n\n"
                 "[sheet Raw: 2 rows]\nr1 | 1 | 2 | 3 | 4 | 5\nr2 | 9 | 2025-01-01 | 7 | 8 | 10")
        self.assertEqual(words(sheet, "r2 | 5099056 | 2025-07-16 | 2025-08-15 | 2775.50 | 2775.5 | PY1 | Braless"),
                         "Invoice 5099056 · Date 16 Jul 2025 · Due 15 Aug 2025 · "
                         "Amount 2,775.50 · Paid 2,775.5 · Ref PY1 …")
        # a cut passage still finds its row; a sheet whose first row is numbers has no header
        self.assertTrue(words(sheet, "…5099056 | 2025-07-16…").startswith("Invoice 5099056"))
        self.assertEqual(words(sheet, "r2 | 9 | 2025-01-01 | 7 | 8 | 10"), "9 · 1 Jan 2025 · 7 · 8 …")
        # a CSV reads the same; text that is not a row stays as quoted
        self.assertEqual(words("[rows: 2]\nr1 | PO | Qty\nr2 | PO4344 | 50", "r2 | PO4344 | 50"), "PO PO4344 \u00b7 Qty 50")
        self.assertIsNone(words(sheet, "Paid in full on 9 Oct."))


class RowsOfARenamedValue(unittest.TestCase):
    """12-05 review: a result opened at its rows (``#rows=``) listed zero records when the
    statement renamed a calculated value to a view column's name: the row's value (a month)
    was matched against the column (a day). A calculated key cannot narrow the records (the
    whole statement's are listed); a bare column under an alias narrows by the column read."""

    VIEW_COLS = ["handle", "invoice_date", "total_currency", "subtotal"]

    def where(self, sql: str, grouped: list, columns: list, row: list):
        return aq._groups_where({"grouped_by": grouped}, columns, [row], self.VIEW_COLS,
                                aq._select_columns(sql))

    def test_a_calculated_value_under_a_column_name_never_narrows(self):
        sql = ("SELECT date_trunc('month', invoice_date) AS invoice_date, sum(subtotal) AS subtotal "
               "FROM sales_invoices GROUP BY 1")
        for grouped in (["1"], ["invoice_date"]):
            with self.subTest(grouped=grouped):
                self.assertIsNone(self.where(sql, grouped, ["invoice_date", "subtotal"],
                                             ["2026-11-01 00:00:00+00", "10.00"]))

    def test_a_bare_column_under_an_alias_narrows_by_the_column_read(self):
        sql = "SELECT total_currency AS currency, sum(subtotal) AS subtotal FROM sales_invoices GROUP BY currency"
        got = self.where(sql, ["currency"], ["currency", "subtotal"], ["USD", "1.00"])
        self.assertIn("lower(CAST(\"total_currency\" AS text)) = 'usd'", got or "")
