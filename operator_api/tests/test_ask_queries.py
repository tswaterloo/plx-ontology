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


LEAD = ["invoice_date", "customer", "customer_chain", "item_code", "item_name", "category",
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
        head = [date, customer, None, "X-1", "Soap", "Cat", "d", "item"]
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
                         "2026 to 30 Sep 2026, Business Central records left out (pilot), "
                         "totalled by currency.")
        self.view.asked.clear()
        got = aq.open_source(self.backend, self.vince, RID, 0, advanced=True)
        q = got.query
        self.assertEqual(got.system, "Sage")
        self.assertEqual(q.reads, ["Sage 300 sales invoices"])
        self.assertEqual(q.conditions, ["invoice date from 1 Sep 2026 to 30 Sep 2026",
                                        "Business Central records left out (pilot)"])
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
        q = aq.open_source(self.backend, self.vince, RID, 0).query
        self.assertEqual(q.rows_from, "now")
        self.assertIn("changed since", q.rows_note)
        self.assertIn(STATEMENT, self.view.asked)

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
        self.assertEqual(both.evidence[0].excerpt, item.excerpt)   # Advanced: as read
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


class CalculationReason(unittest.TestCase):
    def test_a_calculation_over_sage_rows_says_it_opens_here(self) -> None:
        from operator_api.source_links import no_link_reason
        self.assertIn("it opens here", no_link_reason(RID, "Sage"))


class MeasureResults(Fixture):
    def test_a_measure_result_keeps_the_statement_the_tool_made_and_lists_its_lines(self):
        """A revenue figure read with {"measure": "revenue"} whose result came back without
        its entry (12-02 watch: every revenue answer) keeps the catalogue's statement; its
        records are the invoice lines summed, each opening as its invoice."""
        from operating import measures
        args = {"measure": "revenue", "period": "2026-09"}
        made, entry = measures.statement("revenue", None, None, False, "2026-09", None, None,
                                         False)
        event = {"type": "tool_call", "name": "plx.sql", "arguments": args,
                 "result": json.dumps({"result": RID, "views": ["sales_invoice_lines"],
                                       "columns": ["revenue_currency", "value"],
                                       "rows": [{"cells": ["CAD", "472011.04"], "cite": RID + "#row=0"}]})}
        table = sa._cited([event])[0][0]
        self.assertEqual((table["result"], table["query"]), (RID, made))
        self.assertEqual(table["measure"]["id"], "revenue")
        # as the session really gets it: the entry through the host's output boundary,
        # its text in untrusted_text envelopes (12-02 live: the statement was lost here)
        from operating.mcp_server_results import _firewall
        walled = _firewall({"result": RID, "views": ["sales_invoice_lines"],
                            "columns": ["revenue_currency", "value"],
                            "rows": [{"cells": ["CAD", "1.00"], "cite": RID + "#row=0"}],
                            "measure": entry}, "plx.sql")
        self.assertIn("untrusted_text", json.dumps(walled["measure"]))
        got = sa._cited([{**event, "result": json.dumps(walled)}])[0][0]
        self.assertEqual((got["result"], got["query"], got["measure"]["name"]),
                         (RID, made, "Revenue invoiced"))
        self.assertEqual(set(aq.keep(self.backend, self.vince, {"cited": [table]}, "door-1")),
                         {RID})
        invoice = "api://sage.oe_invoice_header/7@v1"

        def reads(sql):
            if sql.startswith("SELECT source_systems, count(*)"):
                return {"columns": ["source_systems", "records"], "rows": [{"cells": ["sage", "1"]}]}
            if sql.startswith("WITH k AS"):
                self.assertIn("invoice_handle AS opens", sql)
                return grouped_reply([(invoice, "IN7", "2026-09-04", "Stoney Creek YMCa",
                                       "472011.04", 3)])
            raise AssertionError(sql)
        self.view.answer = reads
        q = aq.open_source(self.backend, self.vince, RID, 0).query
        self.assertTrue(q.measure.startswith("Revenue invoiced: "))
        self.assertIn("Business Central records left out (pilot)", q.conditions)
        self.assertEqual([(r.handle, r.label) for r in q.records], [(invoice, "IN7")])
        # a document, not a line: its header columns the lines agree on, its sum, its line count
        self.assertEqual(q.records_columns, ["invoice_number", "invoice_date", "customer",
                                             "customer_chain", "revenue", "revenue_currency",
                                             "lines"])
        self.assertEqual(q.records[0].cells, ["IN7", "2026-09-04", "Stoney Creek YMCa", None,
                                              "472011.04", "CAD", "3"])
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
        q = self._open(lambda sql: grouped_reply(docs, agree=1) if sql.startswith("WITH k AS")
                       else _reads(sql))
        self.assertEqual(q.records_columns, ["invoice_number", "invoice_date", "revenue",
                                             "revenue_currency", "lines"])
        self.assertEqual(q.records[0].cells, ["IN1", "2026-09-01", "5.00", "CAD", "2"])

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
