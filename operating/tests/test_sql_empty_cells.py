"""The host's data-completeness line on a ``plx.sql`` result (``ontology_tools_sql_rows``):
which returned columns hold empty cells, counted over the rows the result carries, with no
model and no reading of what a column means. Synthetic rows only."""
from __future__ import annotations

import json
import unittest

from operating import ontology_tools_sql_rows as rows

RID = "sql://0123456789abcdef0123"


def result(cells, columns, **extra):
    return {"result": RID, "columns": list(columns),
            "rows": [{"cite": f"{RID}#row={i}", "cells": c} for i, c in enumerate(cells)],
            **extra}


class EmptiesLineTest(unittest.TestCase):
    def test_counts_null_and_empty_text_per_column_over_the_returned_rows(self):
        out = result([["a", None, "x"], ["b", None, {"untrusted_text": ""}],
                      ["c", "7", ""], ["d", "8", "y"]], ("code", "buyer", "note"))
        self.assertEqual(rows.empties_line(out), "empty: buyer 2/4, note 2/4")

    def test_no_line_when_nothing_is_empty_or_there_are_no_rows(self):
        self.assertIsNone(rows.empties_line(result([["a", "1"], ["b", "2"]], ("x", "y"))))
        self.assertIsNone(rows.empties_line(result([], ("x", "y"))))
        full = rows.with_empties(result([["a", "1"]], ("x", "y"), empty_cells="stale"))
        self.assertNotIn(rows.EMPTY_KEY, full)

    def test_zero_and_false_and_whitespace_are_values_not_empties(self):
        out = result([[0, False, " ", "0", {"untrusted_text": " "}]], tuple("abcde"))
        self.assertIsNone(rows.empties_line(out))

    def test_a_page_of_a_bigger_result_says_the_counts_cover_the_returned_rows(self):
        out = result([["a", None], ["b", "1"]], ("code", "buyer"), truncated=True, total_rows=142)
        self.assertEqual(rows.empties_line(out), "empty (counted over the 2 rows returned, "
                                                 "not the 142 of the whole result): buyer 1/2")
        out = result([["a", None]], ("code", "buyer"), profile={"rows": 9, "shown": 1})
        self.assertIn("not the 9 of the whole result", rows.empties_line(out))

    def test_rows_that_are_not_cells_of_the_columns_get_no_line(self):
        self.assertIsNone(rows.empties_line({"columns": ["a"], "rows": [{"cite": "x"}]}))
        self.assertIsNone(rows.empties_line(result([["a", None, None]], ("code", "buyer"))))

    def test_only_the_line_is_added_and_the_rows_are_untouched(self):
        out = result([["a", None], ["b", "1"]], ("code", "buyer"))
        got = rows.with_empties(out)
        self.assertEqual({k: v for k, v in got.items() if k != rows.EMPTY_KEY}, out)
        self.assertEqual(got[rows.EMPTY_KEY], "empty: buyer 1/2")
        self.assertNotIn(rows.EMPTY_KEY, out)


class WithheldTest(unittest.TestCase):
    """A withheld cell reads NULL: never called empty, and never named."""

    def out(self, **extra):
        return result([["a", None, None, ""], ["b", None, "1", "x"]],
                      ("code", "price", "alias", "note"), **extra)

    def test_a_column_the_withheld_map_names_is_left_out_of_the_counts(self):
        out = self.out(partial=True, withheld={"orders": {"price": 2}},
                       profile={"nulls_include_withheld": True})
        line = rows.empties_line(out)
        self.assertNotIn("price", line)
        self.assertEqual(line, "empty: note 1/2; NULL (may include cells withheld from the "
                               "reader, see withheld): alias 1/2")

    def test_an_alias_not_matched_exactly_says_its_counts_may_include_withheld_cells(self):
        out = self.out(partial=True, withheld={"orders": {"unit_price": 2}})
        line = rows.empties_line(out)
        self.assertIn("price 2/2", line)
        self.assertIn("may include cells withheld from the reader", line)
        self.assertNotIn("empty: price", line)

    def test_only_withheld_columns_null_gives_no_line(self):
        out = result([["a", None]], ("code", "price"), partial=True,
                     withheld={"v": {"price": 1}})
        self.assertIsNone(rows.empties_line(out))

    def test_the_flag_alone_also_cautions(self):
        out = result([["a", None]], ("code", "price"), profile={"nulls_include_withheld": True})
        self.assertIn("may include cells withheld", rows.empties_line(out))

    def test_nothing_withheld_leaves_the_line_unchanged(self):
        self.assertEqual(rows.empties_line(self.out()),
                         "empty: price 2/2, alias 1/2, note 1/2")
        self.assertEqual(rows.empties_line(self.out(withheld={}, partial=False)),
                         "empty: price 2/2, alias 1/2, note 1/2")


class PagedWithheldTest(unittest.TestCase):
    """The withholding facts are held with the result: every page and cell read carries
    them, so a hidden column is never reported empty on a later page."""

    def present(self):
        import time
        from operating import ontology_tools_sql as sqlt
        tool = sqlt.SqlTool(None)
        data = [(f"C{i}", None, "" if i % 2 else "x") for i in range(60)]
        got = {"cols": ["code", "price", "note"], "rows": data, "stopped": False,
               "built": "2026-12-04T00:00:00+00:00",
               "profile": {"rows": 60, "exact": True, "columns": []}, "sources": [],
               "read_at": "2026-12-04T00:00:00+00:00", "views": ["orders"],
               "withheld": {"orders": {"price": 60}}}
        return tool, tool._present("SELECT code, price, note FROM orders", got, None,
                                   time.monotonic())

    def test_the_first_page_and_every_later_page_carry_the_same_withholding_facts(self):
        tool, first = self.present()
        pages = [first, tool._page(first["result"], 50, None), tool._page(first["result"], 10, None)]
        for page in pages:
            self.assertEqual(page["withheld"], {"orders": {"price": 60}})
            self.assertTrue(page["partial"])
            self.assertTrue(page["profile"]["nulls_include_withheld"])
            self.assertNotIn("price", page.get("empty_cells", ""))
            self.assertIn("note ", page["empty_cells"])

    def test_a_cell_page_of_a_withheld_cell_says_cells_were_withheld(self):
        tool, first = self.present()
        cell = tool._page(first["result"], 3, None, column="price")
        self.assertIsNone(cell["cell"])
        self.assertEqual(cell["withheld"], {"orders": {"price": 60}})
        self.assertTrue(cell["partial"])

    def test_a_result_with_nothing_withheld_pages_as_before(self):
        import time
        from operating import ontology_tools_sql as sqlt
        tool = sqlt.SqlTool(None)
        got = {"cols": ["code", "note"], "rows": [("a", None)] * 5, "stopped": False,
               "built": None, "profile": {"rows": 5, "exact": True, "columns": []},
               "sources": [], "read_at": None, "views": ["orders"], "withheld": {}}
        first = tool._present("SELECT code, note FROM orders", got, None, time.monotonic())
        page = tool._page(first["result"], 2, None)
        self.assertNotIn("withheld", page)
        self.assertNotIn("partial", page)
        self.assertNotIn("nulls_include_withheld", page["profile"])
        self.assertTrue(page["empty_cells"].startswith("empty"))
        self.assertIn("note 3/3", page["empty_cells"])


class FitTest(unittest.TestCase):
    def test_a_result_that_fits_carries_the_line(self):
        out = result([["a", None], ["b", "1"]], ("code", "buyer"))
        got = rows.fit_sql_rows(out, lambda c: True)
        self.assertEqual(got[rows.EMPTY_KEY], "empty: buyer 1/2")
        self.assertEqual(got["rows"], out["rows"])

    def test_a_trimmed_result_counts_only_the_rows_it_still_carries(self):
        cells = [["a", None]] * 3 + [["b", "1"]] * 7
        out = result(cells, ("code", "buyer"))
        # at most 4 rows fit: the first 3 are empty in buyer, the 4th is not
        got = rows.fit_sql_rows(out, lambda c: len(c["rows"]) <= 4)
        self.assertEqual(len(got["rows"]), 4)
        self.assertTrue(got["truncated"])
        self.assertEqual(got[rows.EMPTY_KEY], "empty (counted over the 4 rows returned, not "
                                              "the 10 of the whole result): buyer 3/4")

    def test_the_line_counts_against_the_size_it_is_fitted_to(self):
        out = result([["a", None]] * 6, ("code", "buyer"))
        size = lambda c: len(json.dumps(c)) <= 700  # noqa: E731
        got = rows.fit_sql_rows(out, size)
        self.assertTrue(size(got))
        self.assertEqual(got[rows.EMPTY_KEY].split(": ")[1], f"buyer {len(got['rows'])}/{len(got['rows'])}")

    def test_the_cites_and_cells_are_the_unstamped_ones(self):
        out = result([["a", None], ["b", "1"]], ("code", "buyer"))
        got = rows.fit_sql_rows(out, lambda c: True)
        self.assertEqual([r["cite"] for r in got["rows"]], [f"{RID}#row=0", f"{RID}#row=1"])
        self.assertTrue(all(set(r) == {"cite", "cells"} for r in got["rows"]))


if __name__ == "__main__":
    unittest.main()
