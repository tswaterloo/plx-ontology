"""A door-scoped page read that fails is never silent (``page_parts.plx_page_rows``): the caller
falls back to the slower graph read, and that degraded page is logged with its reason, kept in
this process only (a cut, ``page_store.complete``) and says so where it could not count (the
live 12-02 customer page said "no order status is recorded" for an account with 3 open orders,
hours after one failed read). Evidence label: isolated-fixture (a fake view)."""
from __future__ import annotations

import unittest

from operator_api import page_parts as pp
from operator_api.page_store import complete


class View:
    def __init__(self, answer):
        self.answer, self.tools = answer, {"plx.page": {}}

    def _call(self, name, args):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


GOOD = {"reads": {"customer_accounts": {"columns": ["handle"], "rows": [["h"]]}}}


class PageReadFailed(unittest.TestCase):
    def read(self, answer):
        with complete() as cuts:
            got = pp.plx_page_rows(View(answer), [{"name": "customer_accounts", "params": {}}])
        return got, cuts

    def test_a_good_read_is_whole_and_clears_an_earlier_failure(self):
        pp.PAGE_READ_FAILED.set("timeout")
        got, cuts = self.read(GOOD)
        self.assertEqual(got[0]["customer_accounts"], [{"handle": "h"}])
        self.assertEqual((cuts, pp.PAGE_READ_FAILED.get()), ([], ""))

    def test_every_kind_of_failure_is_logged_cut_and_named(self):
        for answer, why in ((RuntimeError("x"), "RuntimeError"),
                            ({"error": {"code": "timeout"}}, "timeout"),
                            ({"error": {}}, "no_reads"),
                            ({"reads": "?"}, "no_reads"), (None, "no_reads")):
            with self.subTest(why=why), self.assertLogs(pp.__name__, "WARNING") as log:
                got, cuts = self.read(answer)
                self.assertIsNone(got)
                self.assertEqual(len(cuts), 1)
                self.assertEqual(pp.PAGE_READ_FAILED.get(), why)
                self.assertIn(why, log.output[0])


if __name__ == "__main__":
    unittest.main()
