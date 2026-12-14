"""The designed page: HTML and CSS Ask writes for its content (no house template), filled
only from the answer's checked results (``report_page`` over ``report_layout``'s binding)
and made as each file from the same filled page. Evidence: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import io
import re
import unittest
import zipfile
from decimal import Decimal

from operator_api import report_layout as rl
from operating import result_profile as rp

TODAY = dt.date(2026, 12, 5)
A = "sql://" + "a" * 20
B = "sql://" + "b" * 20


def source(rid, about, cols, rows, cats, found=None):
    found = found or [(None, None)] * len(cols)
    rows = [[Decimal(str(v)) if cats[i] == rp.NUMBER and v is not None else v
             for i, v in enumerate(r)] for r in rows]
    return rl.Source(rid=rid, about=about, columns=cols, rows=rows, as_of="2026-12-05",
                     profile=rp.from_rows(cols, rows, cats, found))


def sources(n_rows=3):
    lines = source(A, "supplier invoices", ["document_number", "amount", "currency", "note"],
                   [[f"D{i:04d}", f"{100 + i}.25", "USD", f"line {i}"] for i in range(n_rows)],
                   [rp.OTHER, rp.NUMBER, rp.OTHER, rp.OTHER])
    one = source(B, "suppliers", ["supplier", "open_usd"], [["Acme", "2011.875"]],
                 [rp.OTHER, rp.NUMBER])
    return {A: lines, B: one}


# a table of the fixture's invoices whose amounts (computed: no view types them) say they
# are money, as a page must where its rows state a currency (``ask_refs.money_unsaid``)
AMOUNTS = [{"column": "document_number", "name": "Document"},
           {"column": "amount", "name": "Amount", "type": "money"}]


def fill(page, srcs=None, **kw):
    from operator_api import report_page as rpage
    kw.setdefault("found", None)
    kw.setdefault("clean", lambda s: s)
    kw.setdefault("today", TODAY)
    return rpage.fill(page, srcs if srcs is not None else sources(), **kw)


def table(rid, **spec):
    import json as _json
    return "<table data-plx-table='%s'></table>" % _json.dumps({"from": rid, **spec})


def chart(spec):
    import json as _json
    return "<figure data-plx-chart='%s'><figcaption>c</figcaption></figure>" % _json.dumps(spec)


class Binding(unittest.TestCase):
    """What a page may bind and how: every figure, row and bar from a result of the answer."""

    def test_unknown_parts_fail_closed_naming_each_problem(self):
        page = (table(A, columns=[{"column": "zzz"}])
                + chart({"type": "pie", "from": A, "x": "document_number", "y": ["amount"]})
                + chart({"type": "bar", "from": A, "x": "document_number", "y": ["amount"],
                         "rename": {"D0001": "7 days"}})
                + "<p data-plx-ref='%s#row=0.nope'></p>" % A)
        _, out = fill(page)
        text = " | ".join(out.problems)
        for needle in ("has no column 'zzz'", "draws bar, line, area, waterfall",
                       "adds a number", "no column nope"):
            self.assertIn(needle, text)

    def test_where_says_which_rows_it_shows(self):
        from operator_api import report_page as rpage
        root, out = fill(table(A, where={"document_number": "D0001"},
                               columns=[{"column": "document_number", "name": "Document"}]),
                         sources(5))
        self.assertEqual(out.problems, [])
        self.assertIn("1 of the 5 rows read, those where Document is D0001",
                      rpage.document(root))

    def test_waterfall_total_is_computed_and_currencies_never_mix(self):
        found = [(None, None), ("supplier_invoices", "original_amount_currency")]
        usd = source(A, "x", ["a", "a_currency"], [["10.50", "USD"], ["4.25", "USD"]],
                     [rp.NUMBER, rp.OTHER], found)
        mixed = source(B, "y", ["a", "a_currency"], [["3", "CAD"], ["4", "USD"]],
                       [rp.NUMBER, rp.OTHER], found)

        def page(rid):
            return chart({"type": "waterfall", "points": [
                {"label": "A", "ref": f"{rid}#row=0.a"}, {"label": "B", "ref": f"{rid}#row=1.a"}]})
        _, out = fill(page(A), {A: usd, B: mixed})
        self.assertEqual(out.problems, [])
        self.assertEqual(out.charts[0]["chart"]["total"]["exact"], "14.75")
        self.assertEqual(out.charts[0]["chart"]["currency"], "USD")
        _, out = fill(page(B), {A: usd, B: mixed})
        self.assertIn("one series per currency", " ".join(out.problems))

    def test_page_and_its_files_carry_no_statement_or_script(self):
        from operator_api import report_files, report_page as rpage
        srcs = sources()
        srcs[A].statement = "SELECT secret_column FROM supplier_invoices"
        root, out = fill("<h1>What is open</h1>" + table(A, columns=AMOUNTS) + chart(
            {"type": "bar", "from": A, "x": "document_number", "y": ["amount"]}), srcs)
        self.assertEqual(out.problems, [])
        doc = rpage.document(root)
        self.assertNotIn("SELECT", doc)
        self.assertNotIn("<script", doc.lower())
        self.assertIn("Supplier invoices: 3 records, as of 5 Dec 2026", doc)
        kept = rpage.kept(root, out, None, srcs, "T")
        # the Word file a reader shares holds no statement (the workbook's Sources tab
        # keeps each statement on purpose, for whoever checks the figures)
        for kind in ("docx",):
            z = zipfile.ZipFile(io.BytesIO(report_files.make_page(kind, kept)))
            xml = "".join(z.read(n).decode("utf-8", "replace") for n in z.namelist()
                          if n.endswith(".xml"))
            self.assertNotIn("SELECT", xml)

    def test_a_page_shown_a_day_after_its_data_says_so(self):
        from operator_api import report_files, report_page as rpage
        root, out = fill("<p>{{%s#row=0.open_usd}}</p>" % B)
        kept = rpage.kept(root, out, None, sources(), "T")
        kept["as_of"] = "2026-12-04T20:10:00+00:00"
        later = report_files.page_doc(kept, now=dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc))
        self.assertIn("These figures are as they stood on 4 Dec 2026, 3:10 PM ET", later)
        same = report_files.page_doc(kept, now=dt.datetime(2026, 12, 4, 21,
                                                           tzinfo=dt.timezone.utc))
        self.assertNotIn("as they stood", same)


class Production(unittest.TestCase):
    """The layout as the Ask's document tool gets it: the session's own results."""

    def events(self, rows=3):
        sql = "SELECT document_number, amount, currency FROM supplier_invoices"
        cols = ["document_number", "amount", "currency"]
        cells = [[f"D{i}", f"{10 + i}.50", "USD"] for i in range(rows)]
        got = {"result": A, "columns": cols, "views": ["supplier_invoices"],
               "rows": [{"cite": f"{A}#row={i}", "cells": c} for i, c in enumerate(cells[:2])],
               "profile": {"rows": rows, "exact": True, "columns": [
                   {"column": "amount", "sum": str(sum(Decimal(c[1]) for c in cells))}]},
               "as_of": "2026-12-04T20:10:00+00:00"}
        total = {"result": B, "columns": ["n"], "views": ["sales_orders"],
                 "rows": [{"cite": f"{B}#row=0", "cells": ["403"]}],
                 "profile": {"rows": 1, "exact": True, "columns": [{"column": "n", "sum": "403"}]},
                 # the read's own time, as plx.sql says it (live 12-05: a dict crashed the page)
                 "data_as_of": {"read_from": "standby", "as_of": "2026-12-04T20:10:00+00:00"}}
        import json as _json
        return [{"type": "tool_call", "name": "plx.sql", "arguments": {"sql": sql},
                 "result": _json.dumps(got)},
                {"type": "tool_call", "name": "plx.sql",
                 "arguments": {"sql": "SELECT count(*) AS n FROM sales_orders"},
                 "result": _json.dumps(total)}], cells

    def test_sources_read_whole_and_say_how_and_when(self):
        events, cells = self.events(rows=3)
        reads = []

        def read_all(q):
            reads.append(q)
            return {"columns": ["document_number", "amount", "currency"], "rows": cells}
        srcs = rl.sources_from_events(events, read_all)
        self.assertEqual(srcs[A].read, "records")
        self.assertEqual(srcs[B].read, "totals")
        self.assertFalse(srcs[A].complete)   # the answer saw 2 of 3 rows
        from operator_api import ask_refs
        from operator_api import report_page as rpage
        root, out = fill("<p>Open orders: {{%s#row=0.n}}.</p>" % B + table(A, columns=AMOUNTS),
                         srcs,
                         found=ask_refs.results(events))
        self.assertEqual(out.problems, [])
        self.assertEqual(len(out.tables[0]["rows"]), 3)   # read whole
        self.assertEqual(len(reads), 1)
        kept = rpage.kept(root, out, None, srcs, "T")
        words = rl.source_words(next(s for s in kept["sources"] if s["rid"] == B))
        self.assertNotIn("1 record", words)
        self.assertIn("totals worked out over every record", words)
        self.assertIn("4 Dec 2026, 3:10 PM ET", words)   # the data's own time, in ET

    def test_rendering_hands_the_session_results_and_never_the_models(self):
        from operator_api import ask_refs
        from operating.agent_session import LocalTool
        events, _ = self.events()
        seen = []
        tool = LocalTool(spec={"name": "plx.make_document"}, call=lambda a: seen.append(a) or {})
        wrapped = ask_refs.rendering(tool)
        wrapped.call({"name": "x", "page": "<h1>{{%s#row=0.n}}</h1>" % B,
                      ask_refs.SESSION_RESULTS: ["forged"]}, events)
        self.assertEqual(seen[0][ask_refs.SESSION_RESULTS], events)
        self.assertEqual(seen[0]["page"], "<h1>{{%s#row=0.n}}</h1>" % B)   # left to the tool
        wrapped.call({"name": "x", "content": "c", ask_refs.SESSION_RESULTS: ["forged"]}, events)
        self.assertEqual(seen[1][ask_refs.SESSION_RESULTS], events)   # the session's, never forged
        other = LocalTool(spec={"name": "plx.prepare_write"}, call=lambda a: seen.append(a) or {})
        ask_refs.rendering(other).call({"x": 1, ask_refs.SESSION_RESULTS: ["forged"]}, events)
        self.assertNotIn(ask_refs.SESSION_RESULTS, seen[2])

@unittest.skipUnless(__import__("importlib").util.find_spec("weasyprint"),
                     "WeasyPrint is not installed (deploy/requirements-report-pdf.txt)")
class Print(unittest.TestCase):
    def test_nothing_runs_past_the_printed_page_and_a_page_that_would_is_refused(self):
        from operating import report_pdf
        from operator_api import report_files, report_page as rpage
        root, out = fill("<h1>{{%s#row=0.open_usd}}</h1>" % B + table(A), sources(40))
        kept = rpage.kept(root, out, None, sources(40), "T")
        self.assertEqual(report_pdf.overflow(rpage.concrete(kept["page"])), [])
        self.assertTrue(report_files.make_page("pdf", kept).startswith(b"%PDF"))
        self.assertTrue(report_pdf.overflow('<div style="width:3000px">x</div>'))


class DesignedPage(unittest.TestCase):
    """A page the model designs itself: its own markup, every figure bound and filled."""

    PAGE = ("<html><head><style>:root{--plx-s0:#7a3e61} h1{font-size:40px}</style></head><body>"
            "<section><h1>Open: USD {{%s#row=0.open_usd|money}}</h1>"
            "<p class=k data-plx-ref='count(%s)' data-plx-format='exact'></p>"
            "<table data-plx-table='{\"from\": \"%s\", \"columns\": [{\"column\": "
            "\"document_number\", \"name\": \"Document\"}]}' data-plx-rows='3'></table>"
            "<figure data-plx-chart='{\"type\": \"bar\", \"from\": \"%s\", \"x\": "
            "\"document_number\", \"y\": [\"amount\"]}'><figcaption>Amounts</figcaption></figure>"
            "<p data-plx-sources></p></section></body></html>") % (B, A, A, A)

    def fill(self, page, n=5, typed=None):
        from operator_api import report_page as rp
        return rp.fill(page, sources(n), found=None, clean=lambda s: s, today=TODAY, typed=typed)

    def test_bound_page_is_filled_whole_and_says_its_sources_and_time(self):
        from operator_api import report_page as rp
        for n in (1, 10, 60):
            root, out = self.fill(self.PAGE, n)
            self.assertEqual(out.problems, [])
            doc = rp.document(root)
            self.assertIn("Open: USD 2,011.88", doc)   # | money: its currency's cent (owner 12-08: never the raw fraction)
            self.assertEqual(len(out.tables[0]["rows"]), n)    # every row, none lost
            self.assertEqual(doc.count("<tr"), n + 1)
            self.assertIn("Supplier invoices:", doc)
            self.assertIn("Data as of 5 Dec 2026", doc)
            self.assertIn("var(--plx-s0", doc)                 # the page's own chart colour
            self.assertNotIn("<script", doc.lower())
        kept = rp.kept(root, out, None, sources(60), "T")
        from operator_api import report_files
        self.assertTrue(report_files.make_page("docx", kept).startswith(b"PK"))
        self.assertTrue(report_files.make_page("xlsx", kept).startswith(b"PK"))

    def test_anything_outside_the_allowlist_or_typed_is_refused_by_name(self):
        bad = ("<p onclick='x()'>Paid 123,456</p><script>alert(1)</script><img src=x>"
               "<a href='https://x.example'>y</a><style>@import url(http://x.example)</style>"
               "<iframe></iframe><div style=\"background:url(http://x.example/a.png)\"></div>")
        _, out = self.fill(bad, typed=lambda t: ["123,456"] if "123,456" in t else [])
        text = " | ".join(out.problems)
        for needle in ("no event handlers", "<script> is not allowed", "<img> is not allowed",
                       "only #fragments", "no @import", "<iframe> is not allowed",
                       "no outside address", "'123,456' is typed"):
            self.assertIn(needle, text)
        _, out = self.fill("<p>{{%s#row=0.nope}}</p><table data-plx-table='{\"from\": "
                           "\"sql://%s\"}'></table>" % (A, "c" * 20))
        text = " | ".join(out.problems)
        self.assertIn("no column nope", text)
        self.assertIn("not a result of this answer", text)

    def test_card_numbers_never_reach_the_page(self):
        from operator_api import report_page as rp
        srcs = sources()
        srcs[A].rows[0][3] = "4111 1111 1111 1111"
        page = ("<table data-plx-table='{\"from\": \"%s\"}'></table>" % A)
        root, out = rp.fill(page, srcs, found=None, clean=lambda s: s, today=TODAY)
        self.assertNotIn("4111 1111 1111 1111", rp.document(root))


class Documents(unittest.TestCase):
    """Quotes, letters and memos on the same engine: the company's own letterhead, drawings
    sized by reference, colours a print engine can draw, and an editable Word file."""

    def test_letterhead_is_the_companys_own_from_its_sent_quotations(self):
        import json, tempfile
        from pathlib import Path
        from operator_api import report_page as rp
        units = [{"role": "fixed", "row": 0, "col": 0, "text": "Acme Soap"},
                 {"role": "fixed", "row": 0, "col": 1, "text": "Quotation"},
                 {"role": "slot", "row": 1, "col": 0, "shape": "{date}"},
                 {"role": "fixed", "row": 2, "col": 0, "text": "1 Main St"},
                 {"role": "fixed", "row": 3, "col": 0, "text": "Phone:"},
                 {"role": "fixed", "row": 3, "col": 1, "text": "555-0100"},
                 {"role": "fixed", "row": 12, "col": 0, "text": "Sold To:"}]
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "doc-style").mkdir()
            (Path(d) / "doc-style" / "templates.json").write_text(json.dumps({"templates": [
                {"kind": "quote", "format": "pdf", "members": [1, 2, 3], "units": units,
                 "exemplar": {"sent": "2026-12-01T00:00:00Z"}}]}))
            lines = rp.letterhead_lines(d)
        self.assertEqual(lines, ["Acme Soap", "1 Main St", "Phone: 555-0100"])
        root, out = rp.fill('<div data-plx-letterhead></div>', sources(), found=None,
                            clean=lambda s: s, today=TODAY, letterhead=lines)
        self.assertIn("555-0100", rp.document(root))         # filled, never typed
        _, out = rp.fill('<div data-plx-letterhead></div>', sources(), found=None,
                         clean=lambda s: s, today=TODAY)
        self.assertTrue(any("letterhead" in p for p in out.problems))

    def test_a_drawing_sized_by_reference_and_coloured_for_print(self):
        from operator_api import report_page as rp
        page = ("<style>:root{--brand:#7a3e61}</style><svg viewBox='0 0 200 20'>"
                "<rect width='{{%s#row=0.open_usd / 20 | 1}}' height='10' fill='var(--brand)'/>"
                "</svg>" % B)
        root, out = rp.fill(page, sources(), found=None, clean=lambda s: s, today=TODAY)
        self.assertEqual(out.problems, [])
        doc = rp.document(root)
        self.assertIn('width="100.6"', doc)                  # 2011.875 / 20, one place
        self.assertIn('fill="#7a3e61"', rp.concrete(doc))

    @unittest.skipUnless(__import__("importlib").util.find_spec("weasyprint"),
                         "WeasyPrint is not installed")
    def test_word_file_keeps_the_pages_tables_and_drawings(self):
        from operating import html_docx
        from operator_api import report_page as rp
        page = ("<style>td{border-bottom:1px solid #ccc;background:#eee}</style>"
                "<h1 style='color:#7a3e61'>Quote</h1><div style='display:flex'><div>A</div>"
                "<div>B</div></div><table><tr><td>{{%s#row=0.open_usd}}</td></tr></table>"
                "<svg width='100' height='20'><rect width='50' height='10'/></svg>" % B)
        root, _ = rp.fill(page, sources(), found=None, clean=lambda s: s, today=TODAY)
        data = html_docx.docx(rp.concrete(rp.document(root)))
        import io, zipfile
        z = zipfile.ZipFile(io.BytesIO(data))
        xml = z.read("word/document.xml").decode()
        self.assertIn("2,011.875", xml)
        self.assertIn('w:fill="EEEEEE"', xml)
        self.assertEqual(xml.count('w:fill="EEEEEE"'), 1)     # the cell's, not again its line's
        self.assertIn("<w:tr><w:tc>", xml.replace("<w:tr><w:trPr><w:tblHeader/></w:trPr>", "<w:tr>"))               # the cell's shading
        self.assertIn('w:color w:val="7A3E61"', xml)          # the heading's colour
        self.assertTrue(any(n.startswith("word/media/") for n in z.namelist()))


class PageParts(unittest.TestCase):
    """Live 12-05: a sources line written onto a table emptied it; bold words lost their
    spaces; every part said every source."""

    def test_table_keeps_rows_spaces_kept_and_each_part_says_its_own_sources(self):
        from operator_api import report_page as rp
        page = ("<h2>One</h2><p>in <b>bold</b> words {{%s#row=0.open_usd|money}}</p>"
                "<table data-plx-sources='what this read' data-plx-table='{\"from\": \"%s\", "
                "\"columns\": [{\"column\": \"document_number\"}, {\"column\": \"amount\", "
                "\"type\": \"money\"}]}'>"
                "</table><p data-plx-sources></p><h2>Two</h2><p>{{count(%s)}}</p>"
                "<p data-plx-sources></p>") % (B, A, A)
        root, out = rp.fill(page, sources(3), found=None, clean=lambda s: s.strip(), today=TODAY)
        self.assertEqual(out.problems, [])
        doc = rp.document(root)
        self.assertIn("in <b>bold</b> words", doc)
        self.assertEqual(doc.count("<tr"), 4)                    # header + 3 rows, kept
        lines = re.findall(r"<p data-plx-sources>(.*?)</p>", doc)
        self.assertEqual(len(lines), 2)
        self.assertIn("Suppliers", lines[0])
        self.assertIn("Supplier invoices", lines[0])
        self.assertNotIn("Suppliers", lines[1])                  # part two read invoices only


class MarksOnContent(unittest.TestCase):
    def test_a_mark_on_an_element_with_content_never_empties_it(self):
        # live 12-05: data-plx-asof on the page's own container wiped the whole page
        from operator_api import report_page as rp
        page = ("<div class=page data-plx-asof><h1>Title</h1><p>{{%s#row=0.open_usd}}</p>"
                "<footer data-plx-sources><p>Read from Sage</p></footer></div>") % B
        root, out = rp.fill(page, sources(), found=None, clean=lambda s: s, today=TODAY)
        doc = rp.document(root)
        self.assertIn("<h1>Title</h1>", doc)
        self.assertIn("Data as of 5 Dec 2026", doc)
        self.assertIn("Read from Sage", doc)
        self.assertIn("Source: Suppliers", doc)
        # an inline mark in the writer's own sentence gets the time alone
        root, _ = rp.fill("<p>Data read <span data-plx-asof></span>. {{%s#row=0.open_usd}}</p>"
                          % B, sources(), found=None, clean=lambda s: s, today=TODAY)
        doc = rp.document(root)
        self.assertNotIn("Data read Data as of", doc)
        self.assertIsNotNone(re.search(r"Data read <span[^>]*>5 Dec 2026</span>", doc),
                             "the inline mark does not hold the time alone")
        # live 12-05: a sources mark on a grid of key figures got its line as a grid cell;
        # the line goes right after the marked element, never inside it
        page = ("<div class=kpis data-plx-sources><div>{{%s#row=0.open_usd}}</div>"
                "<div>{{count(%s)}}</div></div><p>after</p>") % (B, A)
        root, out = rp.fill(page, sources(), found=None, clean=lambda s: s, today=TODAY)
        doc = rp.document(root)
        self.assertIsNotNone(re.search(r'<div>3</div></div><p class="plx-sources">Source: ', doc),
                             "the sources line is not right after the marked grid")


class CopiedFigures(unittest.TestCase):
    def test_a_copied_amount_or_a_reference_to_no_result_is_refused(self):
        # live 12-05: "CAD 76905.80" copied into the words and {{days(2026-10-15,today)}}
        # shown as braces
        from operator_api import report_page as rp
        _, out = rp.fill("<p>Bill CAD 76905.80 and 1,234.50; due {{days(2026-10-15,today)}} "
                         "days; R25-1806 stays; 8 invoices</p>", sources(), found=None,
                         clean=lambda s: s, today=TODAY)
        text = " | ".join(out.problems)
        self.assertIn("'76905.80' is an amount typed", text)
        self.assertIn("'1,234.50' is an amount typed", text)
        self.assertIn("reads no result of this answer", text)
        self.assertNotIn("R25", text)


class CustomerDocuments(unittest.TestCase):
    def test_a_customer_document_carries_no_internal_lines(self):
        from operator_api import report_page as rp
        page = "<p data-plx-sources></p><p>Total {{%s#row=0.open_usd}}</p>" % B
        root, _ = rp.fill(page, sources(), found=None, clean=lambda s: s, today=TODAY,
                          internal=False)
        doc = rp.document(root)
        self.assertNotIn("Source:", doc)
        self.assertNotIn("Data as of", doc)
        self.assertIn("2,011.875", doc)
        # live 12-06: a quote's line table said "7 more columns are in the workbook"
        root, _ = rp.fill("<table data-plx-table='{\"from\": \"%s\", \"columns\": "
                          "[{\"column\": \"amount\"}]}'></table>" % A, sources(), found=None,
                          clean=lambda s: s, today=TODAY, internal=False)
        self.assertNotIn("workbook", rp.document(root))
        # its empty marks go whole (live 12-06: two bordered empty lines under a quote)
        root, _ = rp.fill("<p>{{%s#row=0.open_usd}}</p><p class=src data-plx-sources></p>"
                          "<p class=src data-plx-asof></p>" % B, sources(), found=None,
                          clean=lambda s: s, today=TODAY, internal=False)
        self.assertNotRegex(rp.document(root), r"class=\"?src")


class Tool(unittest.TestCase):
    """The document tool takes no house design: a layout is refused, a page is the model's,
    and slides are asked for only when the file is a deck."""

    def call(self, args):
        from operator_api.assistant_tools import AssistantToolsMixin
        from operator_api import ask_refs

        class Host(AssistantToolsMixin):
            def _instruct_guard(self):
                return object()
        return Host()._document_call(object(), {**args, ask_refs.SESSION_RESULTS: []})

    def test_a_house_layout_is_refused_and_slides_only_for_a_deck(self):
        got = self.call({"name": "r", "kind": "pdf", "layout": {"headline": "x"}})
        self.assertIn("layout is not taken", got["refused"])
        got = self.call({"name": "r", "kind": "pptx", "page": "<h1>x</h1>"})
        self.assertIn("give slides too", got["refused"])
        # a report as a PDF needs no slides: what refuses it is its own problem, said whole
        got = self.call({"name": "r", "kind": "pdf", "purpose": "report",
                         "page": "<h1>{{%s#row=0.x}}</h1><script></script>" % A})
        self.assertNotIn("slides", got["refused"])
        self.assertIn("<script> is not allowed", got["refused"])
        self.assertRegex(got["refused"], r"\(\d+ problems\)")


class ParsedNotPassedThrough(unittest.TestCase):
    """Review 4a84a3811d: markup a browser reads differently from our parser, CSS escapes,
    and figures in words a reader reads outside the text nodes. Each is refused by name, and
    nothing outside the page reaches the written document."""

    def problems(self, page, typed=None):
        _, out = fill(page, typed=typed)
        return " | ".join(out.problems)

    def test_a_style_inside_svg_is_refused_and_its_markup_never_written(self):
        from operator_api import report_page as rpage
        bad = ("<svg><style><img src=https://evil.example/a><a href=https://evil.example/b>go"
               "</a><meta http-equiv=refresh content='0;url=https://evil.example'></style></svg>")
        self.assertIn("<style> inside <svg> is not allowed", self.problems(bad))
        root = rpage.parse(bad)
        rpage.sanitise(root)
        doc = rpage.document(root)
        self.assertNotIn("evil.example", doc)
        self.assertNotIn("<img", doc)
        # a style outside the drawing is written once, in the head, never in the body; one
        # whose text could close it is refused
        root = rpage.parse("<div><style>h1{color:red}</style><p>x</p></div>")
        self.assertEqual(rpage.sanitise(root), [])
        doc = rpage.document(root)
        self.assertEqual(doc.count("h1{color:red}"), 1)
        self.assertNotIn("<style", doc.split("<body", 1)[1])
        self.assertIn("CSS holds no '<'", self.problems("<style>p{content:'</style'}</style>"))

    def test_css_is_checked_as_a_browser_reads_it(self):
        loads = ['body{background:\\75 rl(https://evil.example/c)}',
                 'body{background:u\\72l(https://evil.example/c)}',
                 'body{background:\\000075\\000072\\00006c(https://evil.example/c)}',
                 'body{background:image-set("https://evil.example/x" 1x)}',
                 'body{background:-webkit-image-set("https://evil.example/x" 1x)}',
                 'body{width:expression(alert(1))}',
                 'body{background:src("https://evil.example/x")}']
        for css in loads:
            self.assertIn("no outside address", self.problems("<style>%s</style>" % css), css)
            self.assertIn("no outside address",
                          self.problems("<p style='%s'>x</p>" % css.split("{")[1][:-1]), css)
        for css in ('@\\69mport "https://evil.example/d.css";', "@import 'x.css';",
                    '@\\66ont-face{font-family:x}', "@namespace svg url(x);"):
            self.assertIn("no @", self.problems("<style>%s</style>" % css), css)
        ok = ("<style>:root{--plx-ink:#222} @media print{h1{color:red}} @page{size:A4} "
              ".a>.b{fill:url(#g)} li::before{content:'\\2022'}</style><p>x</p>")
        self.assertEqual(self.problems(ok), "")

    def test_meta_base_link_and_outside_addresses_are_refused(self):
        for bad, needle in (("<meta http-equiv=refresh content='0;url=https://e.example'>",
                             "<meta content http-equiv> is not allowed"),
                            ("<base href='https://e.example/'>", "<base> is not allowed"),
                            ("<link rel=stylesheet href='https://e.example/x.css'>",
                             "<link> is not allowed"),
                            ("<svg><use xlink:href='https://e.example/x#a'/></svg>",
                             "<use xlink:href>: a link leaves the page"),
                            ("<svg><a href='https://e.example'><text>x</text></a></svg>",
                             "<a href>: a link leaves the page"),
                            ("<svg><use href='//e.example/x#a'/></svg>",
                             "<use href>: a link leaves the page")):
            self.assertIn(needle, self.problems(bad), bad)
        from operator_api import report_page as rpage
        root, out = fill("<meta charset=utf-8><a href='#part-2'>on</a><svg><use href='#g'/></svg>")
        self.assertEqual(out.problems, [])
        doc = rpage.document(root)
        self.assertIn('href="#part-2"', doc)
        self.assertEqual(doc.count("<meta"), 2)   # the host's own head only

    def test_figures_typed_in_titles_aria_labels_or_css_content_are_refused(self):
        typed = lambda t: ["123,456"] if "123,456" in t else []   # noqa: E731
        for bad, needle in (("<p title='Paid 123,456'>x</p>", "typed in the page's title"),
                            ("<p aria-label='Paid 123,456'>x</p>",
                             "typed in the page's aria-label"),
                            ("<p title='1,234.50 owed'>x</p>", "'1,234.50' is an amount typed"),
                            ("<head><title>Paid 123,456</title></head><p>x</p>",
                             "'123,456' is typed in the page"),
                            ("<svg><title>Paid 123,456</title></svg>",
                             "'123,456' is typed in the page"),
                            ("<style>p::after{content:'1,234'}</style>",
                             "CSS content holds a figure"),
                            ("<style>p::after{content:'\\31 ,234'}</style>",
                             "CSS content holds a figure"),
                            ("<style>:root{--n:'5'} p::after{content:var(--n)}</style>",
                             "CSS content holds a figure")):
            self.assertIn(needle, self.problems(bad, typed=typed), bad)
        # a title written by reference is filled and passes
        from operator_api import report_page as rpage
        root, out = fill("<head><title>Open {{%s#row=0.open_usd|money}}</title></head>"
                         "<p title='Open {{%s#row=0.open_usd|money}}'>x</p>" % (B, B), typed=typed)
        self.assertEqual(out.problems, [])
        self.assertIn("<title>Open 2,011.88</title>", rpage.document(root))   # | money: to the cent


class PrinterReadsNothingOutside(unittest.TestCase):
    """The server prints a page without fetching anything but data: addresses, whatever the
    page holds (the filter is not the only guard)."""

    def fake_weasy(self, asks):
        from unittest import mock
        seen = {"fetched": [], "fetcher": []}

        class Doc:
            pages = []

            def write_pdf(self):
                return b"%PDF-fake"

        class HTML:
            def __init__(self, string, url_fetcher=None):
                seen["fetcher"].append(url_fetcher)
                for url in asks:   # what the document asks for while it is laid out
                    try:
                        url_fetcher(url)
                    except ValueError:
                        pass

            def render(self):
                return Doc()

            def write_pdf(self):
                return b"%PDF-fake"

        def default_url_fetcher(url):
            seen["fetched"].append(url)
            return {"string": b"", "mime_type": "font/woff2"}
        weasy = mock.Mock(spec=["HTML", "default_url_fetcher"], HTML=HTML,
                          default_url_fetcher=default_url_fetcher)
        return weasy, seen

    def test_an_outside_address_is_never_fetched_and_the_file_is_refused(self):
        from unittest import mock
        from operating import html_docx, report_pdf
        outside = ["https://evil.example/c", "http://127.0.0.1:9/x", "file:///etc/passwd",
                   "ftp://evil.example/x"]
        for call in (report_pdf.overflow, report_pdf.html_pdf, html_docx.docx):
            weasy, seen = self.fake_weasy(["data:font/woff2;base64,AA==", *outside])
            with mock.patch.object(report_pdf, "_weasy", return_value=weasy), \
                    self.assertLogs("operating.report_pdf", "WARNING"):
                with self.assertRaises(report_pdf.PdfRefused) as got:
                    call("<html><head></head><body>x</body></html>")
            self.assertEqual(got.exception.code, "pdf_outside_address", call)
            self.assertIsNotNone(seen["fetcher"][0], call)
            self.assertEqual(seen["fetched"], ["data:font/woff2;base64,AA=="], call)
        weasy, seen = self.fake_weasy(["data:font/woff2;base64,AA=="])
        with mock.patch.object(report_pdf, "_weasy", return_value=weasy):
            self.assertEqual(report_pdf.html_pdf("<p>x</p>"), b"%PDF-fake")

    def test_chromium_prints_under_the_pages_policy_with_no_host_resolving(self):
        from pathlib import Path
        from unittest import mock
        from urllib.parse import unquote, urlparse
        from operating import report_pdf
        got = {}

        def run(cmd, **kw):
            got["cmd"] = cmd
            got["html"] = Path(unquote(urlparse(cmd[-1]).path)).read_text("utf-8")
            out = next(a for a in cmd if a.startswith("--print-to-pdf="))
            Path(out.split("=", 1)[1]).write_bytes(b"%PDF-c")
        with mock.patch.object(report_pdf, "_weasy", return_value=None), \
                mock.patch.object(report_pdf, "_chromium", return_value="/bin/chromium"), \
                mock.patch.object(report_pdf.subprocess, "run", side_effect=run):
            self.assertEqual(report_pdf.html_pdf("<html><head></head><body>x</body></html>"),
                             b"%PDF-c")
        self.assertIn("--host-resolver-rules=MAP * ~NOTFOUND", got["cmd"])
        self.assertIn('<head><meta http-equiv="Content-Security-Policy" content="default-src '
                      "'none'", got["html"])

    @unittest.skipUnless(__import__("importlib").util.find_spec("weasyprint"),
                         "WeasyPrint is not installed here")
    def test_real_weasyprint_opens_no_connection(self):
        import socket
        from unittest import mock
        from operating import report_pdf
        page = ("<html><head><style>body{background:url(http://127.0.0.1:9/x.png)}</style>"
                "</head><body><img src='https://evil.example/a.png'>x</body></html>")
        with mock.patch.object(socket, "create_connection",
                               side_effect=AssertionError("a connection was opened")), \
                mock.patch.object(socket.socket, "connect",
                                  side_effect=AssertionError("a connection was opened")), \
                self.assertLogs("operating.report_pdf", "WARNING"):
            with self.assertRaises(report_pdf.PdfRefused) as got:
                report_pdf.html_pdf(page)
        self.assertEqual(got.exception.code, "pdf_outside_address")

    def test_every_weasyprint_document_is_made_by_the_guarded_printer(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        found = []
        for d in ("operating", "operator_api", "integrations", "tools"):
            for f in (root / d).rglob("*.py"):
                if "tests" in f.parts or f.name == "report_pdf.py":
                    continue
                text = f.read_text("utf-8", errors="replace")
                if re.search(r"\bHTML\s*\(\s*(?:string|filename|url|file_obj)\s*=|"
                             r"weasyprint\.(?:HTML|CSS)\b|\.write_pdf\s*\(", text):
                    found.append(str(f.relative_to(root)))
        self.assertEqual(found, [])


Q = "sql://" + "9" * 20


def quote_events(open_text=None):
    """A quote's reads as the session got them (live 12-06, Fairmont): the invoice line
    with its quantity and unit, and the customer's ship-to as text columns; optionally a
    message opened in this answer that holds the address (``open_text``)."""
    import json as _json
    cols = ["item_code", "quantity", "quantity_unit", "unit_price", "address_line1",
            "postal_code", "phone", "customer_po"]
    cells = ["MC3055", "2", "CSE", "185.00", "111 Lake Louise Drive", "T0L 1E0",
             "403-522-0575", "0042"]
    got = {"result": Q, "columns": cols, "views": ["sales_invoice_lines"],
           "rows": [{"cite": f"{Q}#row=0", "cells": cells}],
           "profile": {"rows": 1, "exact": True, "columns": [
               {"column": "item_code", "nulls": 0, "distinct": 1},
               {"column": "quantity", "sum": "2"},
               {"column": "quantity_unit", "nulls": 0, "distinct": 1},
               {"column": "unit_price", "sum": "185.00", "kind": "money"},
               {"column": "address_line1", "nulls": 0, "distinct": 1},
               {"column": "postal_code", "nulls": 0, "distinct": 1},
               {"column": "phone", "nulls": 0, "distinct": 1},
               {"column": "customer_po", "nulls": 0, "distinct": 1}]}}
    events = [{"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
               "result": _json.dumps(got)}]
    if open_text is not None:
        events.append({"type": "tool_call", "name": "plx.open", "arguments": {},
                       "result": _json.dumps({"text": open_text, "total": "419.58"})})
    return events


class TextFields(unittest.TestCase):
    """Live 12-06 (Fairmont quote as a PDF): the address lost "111" and "T0L 1E0" because
    the page was told never to type a number. Identifiers and text holding digits are no
    quantities: bound or written as the records read hold them; only quantities stay
    references."""

    def test_identifiers_held_as_text_pass_and_quantities_stay_references(self):
        from operator_api import report_page as rp
        check = rp.typed_check(quote_events(), TODAY)
        ok = ("Ship to 111 Lake Louise Drive, Lake Louise AB T0L 1E0. Phone 403-522-0575. "
              "Item MC3055, PO 0042.")
        self.assertEqual(check(ok), [])
        got = dict(check("Qty 2 of MC3055"))        # 2 is held only as a quantity
        self.assertIn("2", got)
        self.assertIn("holds as a number", got["2"])
        got = dict(check("Ship to 222 Lake Louise Drive"))   # read nowhere in this answer
        self.assertIn("read it again here", got["222"])
        self.assertIn("{{sql://<id>#row=N.<column>}}", got["222"])
        # read in a message opened in this answer: the address comes from the records
        check = rp.typed_check(quote_events(open_text="Ship to: 222 Lake Louise Drive"), TODAY)
        self.assertEqual(check("Ship to 222 Lake Louise Drive"), [])
        # a number field of an opened record is a quantity, never words
        self.assertIn("holds as a number", dict(check("Total 419.58"))["419.58"])

    def test_a_page_binds_text_fields_as_stored_and_types_them_whole(self):
        from operator_api import ask_refs, report_page as rp
        events = quote_events()
        srcs = rl.sources_from_events(events, lambda q: {})
        page = ("<p>{{%s#row=0.address_line1}}<br>Lake Louise AB {{%s#row=0.postal_code}}"
                "<br>PO {{%s#row=0.customer_po}}</p><p>Phone 403-522-0575</p>"
                "<p>Qty 2</p>" % (Q, Q, Q))
        root, out = rp.fill(page, srcs, found=ask_refs.results(events), clean=lambda s: s,
                            today=TODAY, typed=rp.typed_check(events, TODAY))
        doc = rp.document(root)
        self.assertIn("111 Lake Louise Drive", doc)
        self.assertIn("T0L 1E0", doc)
        self.assertIn("PO 0042", doc)                       # a text column, as stored
        self.assertEqual(len(out.problems), 1)              # only the typed quantity
        self.assertIn("'2' is a figure a result holds as a number", out.problems[0])

    def test_the_tool_tells_the_model_to_bind_text_and_write_an_address_whole(self):
        from operator_api.assistant_tools import DOCUMENT_SPEC
        said = DOCUMENT_SPEC["description"]
        self.assertNotIn("never type a number,", said)
        self.assertIn("{{sql://<id>#row=0.<column>}}", said)
        self.assertIn("street number and postal code", said)
        self.assertIn("{{today}}", said)
        self.assertIn("data-plx-required", said)


class DateOfIssue(unittest.TestCase):
    """Live 12-06: the quote's Date was blank. The date of issue is the host's ({{today}},
    Eastern), and a required field printed empty refuses the page."""

    def test_today_is_filled_and_an_empty_required_field_refuses(self):
        from operator_api import report_page as rp
        root, out = fill("<p>Date: {{today}}</p><p data-plx-ref='today'></p>"
                         "<p title='Issued {{ today }}'>x</p>", dated=True)
        self.assertEqual(out.problems, [])
        doc = rp.document(root)
        self.assertEqual(doc.count("5 Dec 2026"), 3)
        _, out = fill("<table><tr><th>Date</th><td data-plx-required='Date'></td></tr></table>"
                      "<p>{{%s#row=0.open_usd}}</p>" % B, dated=True)
        text = " | ".join(out.problems)
        self.assertIn("Date: a required field is empty", text)
        self.assertIn("carries the date it is issued", text)
        root, out = fill("<p data-plx-required='Sold To'>{{%s#row=0.supplier}}</p>" % B)
        self.assertEqual(out.problems, [])
        self.assertNotIn("data-plx-required", rp.document(root))


class Paper(unittest.TestCase):
    """Live 12-06: the page sat flush against the frame's left edge. It is paper: margins
    on screen and in print, even when its own CSS sets none."""

    def test_margins_hold_on_screen_and_in_print_over_the_pages_own_css(self):
        from operator_api import report_page as rp
        root, _ = fill("<style>@page{margin:0} html,body{margin:0;padding:0}</style>"
                       "<p>{{%s#row=0.open_usd}}</p>" % B)
        doc = rp.document(root)
        own = doc.index("@page{margin:0}")
        paper = doc.index(rp.PAPER_CSS)
        self.assertGreater(paper, own)                     # after the page's own CSS
        self.assertIn("@page{margin:15mm}", rp.PAPER_CSS)
        self.assertRegex(rp.PAPER_CSS, r"@media screen\{html\{[^}]*padding:15mm")
        deck = rp.slides_document(root)                    # a slide keeps its own paper
        self.assertGreater(deck.index(rp.SLIDE_CSS), deck.index(rp.PAPER_CSS))

    @unittest.skipUnless(__import__("importlib").util.find_spec("weasyprint"),
                         "WeasyPrint is not installed")
    def test_printed_content_starts_inside_the_margin(self):
        from operating import report_pdf
        from operator_api import report_page as rp
        root, _ = fill("<style>@page{margin:0} body{margin:0}</style><p>x</p>")
        page = report_pdf.render(rp.document(root)).pages[0]
        box = page._page_box
        self.assertGreaterEqual(box.margin_left, 15 * 96 / 25.4 - 0.5)


class UnitOnce(unittest.TestCase):
    """Live 12-06: "2 CSE CSE": a quantity prints with its unit, and the words beside it
    printed the unit again."""

    def test_a_quantitys_unit_is_said_once(self):
        from operator_api import ask_refs, report_page as rp
        events = quote_events()
        found = ask_refs.results(events)

        def said(text):
            return ask_refs.print_refs(text, events, TODAY, found=found, answer=True)[0]
        self.assertEqual(said("{{%s#row=0.quantity}} {{%s#row=0.quantity_unit}} at" % (Q, Q)),
                         "2 CSE at")
        self.assertEqual(said("{{%s#row=0.quantity}} CSE at" % Q), "2 CSE at")
        self.assertEqual(said("{{%s#row=0.quantity}} at" % Q), "2 CSE at")
        self.assertEqual(said("{{%s#row=0.quantity}} cases" % Q), "2 CSE cases")
        srcs = rl.sources_from_events(events, lambda q: {})
        root, out = rp.fill("<table><tr><td>{{%s#row=0.quantity}}</td><td>{{%s#row=0."
                            "quantity_unit}}</td></tr></table><p>{{%s#row=0.quantity}}</p>"
                            % (Q, Q, Q), srcs, found=found, clean=lambda s: s, today=TODAY)
        self.assertEqual(out.problems, [])
        doc = rp.document(root)
        self.assertIn("<td>2</td><td>CSE</td>", doc)        # the unit in its own cell only
        self.assertIn("<p>2 CSE</p>", doc)                  # alone, it keeps its unit


F = "sql://" + "f" * 20


def fairmont_events(limit_rows=None):
    """The live 12-06 Fairmont quote's read as the session got it: every column computed in
    the model's own SQL (no view types it money) with the row's currency beside them, so
    the profile sums them "as plain numbers" (live: "185", "399.6", "0" on the PDF)."""
    import json as _json
    cols = ["item_code", "qty_ordered", "unit_price", "uom", "extended_price", "surcharge",
            "surcharge_pct", "subtotal", "order_discount", "gst", "total_order", "big",
            "invoice_year", "currency"]
    cells = ["MC3055", "2", "185", "CSE", "370.00", "29.60", "8.00", "399.6", "0.0", "19.98",
             "419.58", "1185", "2026", "CAD"]
    note = rp.PLAIN_NOTE
    prof = [{"column": c, "nulls": 0, "distinct": 1} for c in ("item_code", "uom")]
    prof += [{"column": c, "nulls": 0, "distinct": 1, "sum": v, "note": note}
             for c, v in zip(cols, cells) if c not in ("item_code", "uom", "currency")]
    prof.append({"column": "currency", "nulls": 0, "distinct": 1})
    got = {"result": F, "columns": cols, "views": ["sales_invoice_lines", "sales_invoices"],
           "rows": [{"cite": f"{F}#row=0", "cells": cells}],
           "profile": {"rows": 1, "exact": True, "columns": prof}}
    events = [{"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
               "result": _json.dumps(got)}]
    if limit_rows is not None:   # a top-N read: LIMIT 10 over the customers
        n, rows = limit_rows
        top = {"result": T, "columns": ["customer", "orders"],
               "rows": [{"cite": f"{T}#row={i}", "cells": [f"C{i}", str(40 - i)]}
                        for i in range(rows)],
               "profile": {"rows": rows, "exact": True, "columns": [
                   {"column": "customer", "nulls": 0, "distinct": rows},
                   {"column": "orders", "nulls": 0, "distinct": rows, "sum": "1"}],
                   **({"limit_hit": True, "limit_note": f"stopped at its own LIMIT {n}"}
                      if rows == n else {})}}
        events.append({"type": "tool_call", "name": "plx.sql",
                       "arguments": {"sql": f"SELECT customer, orders FROM x LIMIT {n}"},
                       "result": _json.dumps(top)})
    return events


T = "sql://" + "7" * 20


def fairmont_fill(page, events=None, **kw):
    from operator_api import ask_refs, report_page as rpage
    events = events or fairmont_events()
    kw.setdefault("internal", False)
    return rpage.fill(page, rl.sources_from_events(events, lambda q: {}),
                      found=ask_refs.results(events), clean=lambda s: s, today=TODAY,
                      typed=rpage.typed_check(events, TODAY), **kw)


class MoneyHasItsCents(unittest.TestCase):
    """Live 12-06 (defect 153): prices the model computed in its own SQL printed "185",
    "370", "399.6", "0" on the Fairmont quote: the result column carries no money type.
    An amount says it is one ({{ref|money}}) and prints to the cent of its currency,
    grouped; a number printed bare where money is in play is refused with how to fix it;
    quantities stay plain and years ungrouped."""

    def test_an_amount_prints_to_the_cent_and_a_bare_one_is_refused(self):
        from operator_api import report_page as rpage
        cell = "{{%s#row=0.%%s}}" % F
        page = ("<table><tr><td>" + cell % "qty_ordered" + "</td><td>" + cell % "uom"
                + "</td><td>" + cell % "unit_price|money" + "</td><td>"
                + cell % "extended_price | money" + "</td></tr></table>"
                "<p>Subtotal " + cell % "subtotal|money" + "</p><p>Discount "
                + cell % "order_discount|money" + "</p><p>Total " + cell % "total_order|money"
                + " " + cell % "currency" + "</p><p>Big " + cell % "big|money" + "</p>"
                "<p>Surcharge rate " + cell % "surcharge_pct" + "%</p><p>Year "
                + cell % "invoice_year|id" + "</p><p>{{today}}</p>")
        root, out = fairmont_fill(page, dated=True)
        self.assertEqual(out.problems, [])
        doc = rpage.document(root)
        for shown in ("<td>2</td><td>CSE</td><td>185.00</td><td>370.00</td>",
                      "Subtotal 399.60", "Discount 0.00", "Total 419.58 CAD", "Big 1,185.00",
                      "Surcharge rate 8%", "Year 2026"):
            self.assertIn(shown, doc)
        # the same page with the amounts bare: each refused, the fix said
        _, out = fairmont_fill(page.replace("|money", "").replace(" | money", ""), dated=True)
        text = " | ".join(out.problems)
        for col in ("unit_price", "extended_price", "subtotal", "order_discount", "total_order",
                    "big"):
            self.assertIn(f"#row=0.{col}}}}} prints a number where money is in play", text)
        self.assertIn("{{<ref>|money}}", text)
        for col in ("qty_ordered", "surcharge_pct", "uom", "currency"):
            self.assertNotIn(f".{col}}}}}", text)          # quantities, shares and words stay
        # an internal page: the row's own currency puts its numbers in a money context
        _, out = fairmont_fill("<p>" + cell % "gst" + "</p>", internal=True)
        self.assertIn("prints a number where money is in play", " ".join(out.problems))
        # a data-plx-ref figure too
        _, out = fairmont_fill("<p data-plx-ref='%s#row=0.subtotal'></p>" % F, internal=True)
        self.assertIn("prints a number where money is in play", " ".join(out.problems))

    def test_currency_comes_from_the_row_or_the_parts_own_never_a_guess(self):
        from operator_api import ask_refs, report_page as rpage
        cell = "{{%s#row=0.%%s}}" % F
        # the row says CAD: a different code is refused
        _, out = fairmont_fill("<p>" + cell % "subtotal|money USD" + "</p>")
        self.assertIn("in CAD, not USD", " ".join(out.problems))
        # a result with no currency column: |money needs one; a part may say the
        # currency the records hold; one no read holds is refused
        events = fairmont_events()
        import json as _json
        got = _json.loads(events[0]["result"])
        at = got["columns"].index("currency")
        got["columns"][at] = "ccy_note"         # no currency column any more
        events[0]["result"] = _json.dumps(got)
        _, out = fairmont_fill("<p>" + cell % "subtotal|money" + "</p>", events)
        self.assertIn("needs the amount's currency", " ".join(out.problems))
        part = ("<div data-plx-currency='CAD'><p>" + cell % "subtotal|money"
                + "</p><p data-plx-ref='%s#row=0.gst|money'></p></div>" % F)
        # owner 12-08: a customer document never takes an amount's currency from the
        # writer's say, only from the amount's own record; an internal report may
        _, out = fairmont_fill(part, events)
        self.assertIn("the record it reads states no currency", " ".join(out.problems))
        root, out = fairmont_fill(part, events, internal=True)
        self.assertEqual(out.problems, [])
        doc = rpage.document(root)
        self.assertIn("399.60", doc)
        self.assertIn(">19.98<", doc)
        self.assertNotIn("data-plx-currency", doc)
        _, out = fairmont_fill("<div data-plx-currency='EUR'><p>" + cell % "subtotal|money"
                               + "</p></div>", events, internal=True)
        self.assertIn("data-plx-currency='EUR'", " ".join(out.problems))
        # a customer document says what every untyped figure is, even with no currency
        _, out = fairmont_fill("<p>" + cell % "subtotal" + "</p>", events)
        self.assertIn("prints a number where money is in play", " ".join(out.problems))
        # unknown formats and a money format on a quantity fail closed
        with self.assertRaises(ask_refs.RefError):
            ask_refs.read_ref("%s#row=0.qty_ordered|money" % F,
                              ask_refs.results(fairmont_events()), TODAY)
        with self.assertRaises(ask_refs.RefError):
            ask_refs.read_ref("%s#row=0.subtotal|cash" % F,
                              ask_refs.results(fairmont_events()), TODAY)

    def test_a_customer_document_is_in_its_records_currency_said_on_it(self):
        """Owner 12-08: no amount on a customer document without its currency, taken from
        the amount's own record: a USD customer's quote says USD; amounts whose records
        are in different currencies, or a page that never says its currency, are refused."""
        import json as _json
        from operator_api import report_page as rpage
        events = fairmont_events()
        got = _json.loads(events[0]["result"])
        got["rows"][0]["cells"][-1] = "USD"
        events[0]["result"] = _json.dumps(got)
        cell = "{{%s#row=0.%%s}}" % F
        page = ("<p>Subtotal " + cell % "subtotal|money" + "</p><p>Total "
                + cell % "total_order|money" + " " + cell % "currency" + "</p>")
        root, out = fairmont_fill(page, events)
        self.assertEqual(out.problems, [])
        self.assertIn("Total 419.58 USD", rpage.document(root))
        _, out = fairmont_fill(page.replace(" " + cell % "currency", ""), events)
        self.assertIn("never says USD", " ".join(out.problems))
        # a second read in CAD on the same document: refused, never printed bare
        other = _json.loads(fairmont_events()[0]["result"])
        other["result"] = T
        other["rows"][0]["cite"] = f"{T}#row=0"
        both = events + [{"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "S"},
                          "result": _json.dumps(other)}]
        _, out = fairmont_fill(page + "<p>{{%s#row=0.total_order|money}}</p>" % T, both)
        self.assertIn("different currencies (CAD, USD", " ".join(out.problems))

    def test_a_table_of_amounts_says_its_types(self):
        from operator_api import report_page as rpage
        bare = table(F, columns=[{"column": "item_code", "name": "Item"},
                                 {"column": "qty_ordered", "name": "Qty"},
                                 {"column": "unit_price", "name": "Unit Price"}])
        _, out = fairmont_fill(bare, internal=True)
        text = " | ".join(out.problems)
        self.assertIn("'Unit Price' is a number where money is in play", text)
        self.assertNotIn("'Qty'", text)
        typed = table(F, columns=[{"column": "item_code", "name": "Item"},
                                  {"column": "qty_ordered", "name": "Qty"},
                                  {"column": "unit_price", "name": "Unit Price",
                                   "type": "money"}])
        root, out = fairmont_fill(typed, internal=True)
        self.assertEqual(out.problems, [])
        self.assertIn("185.00", rpage.document(root))

    def test_the_tool_tells_the_model_how_to_print_money(self):
        from operator_api.assistant_tools import DOCUMENT_SPEC
        said = DOCUMENT_SPEC["description"]
        self.assertIn("|money}}", said)
        self.assertIn("data-plx-currency", said)
        self.assertIn("|id}}", said)


class TopN(unittest.TestCase):
    """Review 0dbb1f5403: "Top 10" in an internal page's heading was refused, the 10 held
    only by a number column. A whole number that is a read's own LIMIT, the read having
    returned that many rows, is the page's wording of that read; a LIMIT the rows did not
    reach is no claim the page may make."""

    def test_a_heading_says_the_reads_own_limit(self):
        from operator_api import report_page as rpage
        check = rpage.typed_check(fairmont_events(limit_rows=(10, 10)), TODAY)
        self.assertEqual(check("Top 10 customers by orders"), [])
        check = rpage.typed_check(fairmont_events(limit_rows=(10, 7)), TODAY)
        self.assertIn("10", dict(check("Top 10 customers by orders")))
        check = rpage.typed_check(fairmont_events(limit_rows=(10, 10)), TODAY)
        self.assertIn("12", dict(check("Top 12 customers by orders")))


LOGO = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 10"><defs><clipPath id="c">'
        b'<rect width="40" height="10"/></clipPath></defs><g clip-path="url(#c)">'
        b'<path d="M0 0H40V10H0Z" fill="#2a7"/></g></svg>')


class Prefs:
    """A person's memory as ``doc_layout`` uses it (``memory.Memory.remember``/``items``):
    an item of the same subject supersedes the one before; ``fail`` makes reads raise."""

    def __init__(self, fail=False):
        self.kept, self.fail = [], fail

    def remember(self, reader, *, kind, text, source, subject, citations=()):
        reader = getattr(reader, "key", reader)
        self.kept = [i for i in self.kept if (i["reader"], i["subject"]) != (reader, subject)]
        self.kept.append({"reader": reader, "id": len(self.kept) + 1, "kind": kind,
                          "text": text, "subject": subject, "citations": list(citations)})
        return self.kept[-1]["id"]

    def items(self, reader, *, kinds, limit):
        if self.fail:
            raise RuntimeError("memory down")
        reader = getattr(reader, "key", reader)
        return [i for i in self.kept if i["reader"] == reader and i["kind"] in kinds]


class LayoutFrom(unittest.TestCase):
    """The company's logo in its letterhead (``company_logo``), any document as a page's
    layout, read for its layout and never its values (``doc_layout``), and the person's
    choice remembered."""

    REF = ["Quotation", "Sold To:", "Northwind Spa", "EG200 x 10 at CAD 71.96",
           "Thank you for your business"]

    def setUp(self):
        import base64, hashlib, json, tempfile
        from pathlib import Path
        from operating import doc_style as ds
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.doc = ds.plain_docx([ds.Unit(f"p{i}", t, "") for i, t in enumerate(self.REF)])
        uids = [u.uid for u in ds.read(self.doc).units]
        roles = ["fixed", "fixed", "variable", "slot", "fixed"]
        (self.state / "doc-style").mkdir()
        (self.state / "doc-style" / "templates.json").write_text(json.dumps({"templates": [{
            "id": "t1", "author": "ana@example.com", "kind": "quote", "format": "docx",
            "members": [{"source": f"m{i}"} for i in range(3)],
            "exemplar": {"digest": hashlib.sha256(self.doc).hexdigest(), "sent": "2026-11-01"},
            "units": [{"uid": uid, "role": role, "row": -1, "col": -1}
                      | ({"text": self.REF[i]} if role == "fixed" else {})
                      for i, (uid, role) in enumerate(zip(uids, roles))]}]}))
        files = {("ana", "ref"): {"name": "Quote Northwind.docx",
                                  "content_b64": base64.b64encode(self.doc).decode()}}
        state = self.state

        class Guard:
            unavailable = False

            def decides(self, address):
                return True

            def is_excluded(self, address):
                return address.startswith("sam@")

        from operator_api.assistant_tools import AssistantToolsMixin

        class Host(AssistantToolsMixin):
            state_dir = state
            memory = Prefs()
            withheld = None

            def _instruct_guard(self):
                return Guard()

            def _pw_file(self, reader, file_id):
                return files.get((reader, file_id))

            def _pw_withheld(self, text, guard):
                return self.withheld if self.withheld and "Northwind" in text else None
        self.host = Host()

    def call(self, reader, **args):
        from operator_api import ask_refs
        return self.host._document_call(reader, {"name": "Quote", "kind": "pdf", "content": "",
                                                 "purpose": "quote", ask_refs.SESSION_RESULTS:
                                                 args.pop("seen", []), **args})

    def test_the_logo_is_the_companys_own_printed_by_the_host_and_kept_only_when_safe(self):
        from operator_api import company_logo as cl, report_page as rp
        meta = cl.install(self.state, LOGO, {"handle": "sharepoint://d/i@v", "path":
                                             "/Brand Guidelines/letterhead.docx",
                                             "member": "word/media/image6.svg"})
        logo = cl.load(self.state)
        self.assertEqual((logo["sha256"], logo["source"]["path"]),
                         (meta["sha256"], "/Brand Guidelines/letterhead.docx"))
        root, out = fill('<div data-plx-letterhead></div><p>Quote</p>',
                         letterhead=["Acme Soap", "1 Main St"], logo=logo)
        doc = rp.document(root)
        self.assertEqual(out.problems, [])
        self.assertIn('<img class="plx-lh-logo" alt="Acme Soap" src="data:image/svg+xml;'
                      'base64,', doc)
        self.assertLess(doc.index("plx-lh-logo"), doc.index("1 Main St"))
        _, alone = fill('<div data-plx-letterhead></div>', logo=logo)   # a logo, no lines
        self.assertEqual(alone.problems, [])
        _, own = fill('<div data-plx-letterhead></div><img src="data:image/png;base64,AA">',
                      logo=logo)                        # the model never writes an image
        self.assertTrue(any("<img>" in p for p in own.problems), own.problems)
        from operating import report_pdf
        if report_pdf._weasy() is not None:   # printed under the page's own policy
            from operator_api import report_files
            import pypdf
            pdf = report_files.make_page("pdf", rp.kept(root, out, None, sources(), "Quote"))
            drawn = pypdf.PdfReader(io.BytesIO(pdf)).pages[0].get_contents().get_data()
            self.assertIn(b"0.133333 0.666667 0.466667 rg", drawn)   # the logo's own green
        for bad in (b'<svg xmlns="http://www.w3.org/2000/svg"><script>x()</script></svg>',
                    b'<svg xmlns="http://www.w3.org/2000/svg" onload="x()"/>',
                    b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:l="http://www.w3.org/1999'
                    b'/xlink"><image l:href="https://evil.example/x.png"/></svg>',
                    b'<!DOCTYPE svg [<!ENTITY e "x">]><svg xmlns="http://www.w3.org/2000/svg"/>',
                    b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>',
                    b'GIF89a', b''):
            with self.assertRaises(cl.LogoRefused, msg=bad):
                cl.install(self.state, bad, {})
        self.assertEqual(cl.load(self.state)["sha256"], meta["sha256"])   # the kept one stays
        (self.state / "doc-style" / meta["file"]).write_bytes(LOGO + b" ")   # damaged
        with self.assertLogs("operator_api.company_logo", "WARNING"):
            self.assertIsNone(cl.load(self.state))

    def test_a_document_gives_its_layout_never_its_values_to_its_own_reader_only(self):
        import json
        from operator_api import doc_layout
        got = self.call("ana", layout_from="file:ref")
        self.assertEqual(got["format"], "docx")
        self.assertIn("learned layout this document was sent in", got["roles"])
        self.assertEqual(got["rows"], ["row 0: Quotation", "row 1: Sold To:", "row 2: [value]",
                                       "row 3: [value]", "row 4: Thank you for your business"])
        said = json.dumps(got)
        for value in ("Northwind", "71.96", "EG200"):
            self.assertNotIn(value, said)
        self.assertNotIn("_guarded", got)
        self.assertEqual(self.call("ben", layout_from="file:ref")["error"]["code"], "not_found")
        # a person the document names withholds nothing any more (owner 2026-11-21/23: the
        # mention rule left doc_layout with 3a2ede6c85); its own reader still gets the layout
        self.host.withheld = "names a person whose data stays out"
        self.assertNotIn("error", self.call("ana", layout_from="file:ref"))
        self.host.withheld = None
        # the page: another customer's value typed on it is refused by name; bound to this
        # answer's records, or held by them, it is theirs
        page = "<h1>Quotation</h1><p>Sold To:</p><p>Northwind Spa</p><p>Thanks</p>"
        made = self.call("ana", layout_from="file:ref", page=page)
        self.assertIn("'northwind spa' is the reference document's own value", made["refused"])
        rid = "sql://" + "c" * 20
        seen = [{"type": "tool_call", "name": "plx.sql", "result": json.dumps(
            {"result": rid, "columns": ["customer"], "views": ["customers"],
             "rows": [{"cite": f"{rid}#row=0", "cells": ["Northwind Spa"]}],
             "profile": {"rows": 1, "exact": True}})}]
        self.assertEqual(doc_layout.copied(page, ["Northwind Spa"], seen), [])
        self.assertTrue(doc_layout.copied("<svg><text>Northwind Spa</text></svg>",
                                          ["Northwind Spa"], []))
        self.assertEqual(doc_layout.copied("<p>{{%s#row=0.customer}}</p>" % rid,
                                           ["Northwind Spa"], []), [])
        # a layout learned from an excluded person's documents is never used; a document
        # matching no learned layout hides each unit holding a value
        path = self.state / "doc-style" / "templates.json"
        path.write_text(path.read_text().replace("ana@example.com", "sam@example.com"))
        other = self.call("ana", layout_from="file:ref")
        self.assertIn("no learned layout", other["roles"])
        self.assertIn("row 3: [value]", other["rows"])
        self.assertNotIn("71.96", json.dumps(other))

    def test_the_persons_choice_is_remembered_per_customer_and_read_back(self):
        from operator_api import doc_layout
        mem = self.host.memory
        doc_layout.remember(mem, "ana", purpose="quote", customer="", handle="house",
                            name="house")
        doc_layout.remember(mem, "ana", purpose="quote", customer="Northwind Spa",
                            handle="file:old", name="old.docx")
        doc_layout.remember(mem, "ana", purpose="quote", customer="northwind  spa",
                            handle="file:ref", name="Quote Northwind.docx")   # supersedes
        got = self.call("ana", layout_from="house", customer="Northwind Spa")
        self.assertEqual([(r["for"], r["layout_from"]) for r in got["remembered"]],
                         [("northwind spa", "file:ref"), ("any customer", "house")])
        self.assertEqual(self.call("ben", layout_from="house")["remembered"], "none kept")
        self.host.memory = Prefs(fail=True)
        self.assertIn("can't be read", self.call("ana", layout_from="house")["remembered"])
        self.assertIsNone(doc_layout.remember(None, "ana", purpose="quote", customer="",
                                              handle="house", name="house"))
        self.assertIn("customer needs customer",
                      self.call("ana", layout_from="house", remember="customer")["refused"])


if __name__ == "__main__":
    unittest.main()
