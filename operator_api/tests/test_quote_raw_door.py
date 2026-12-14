"""The quote's reads of FileMaker's finished products and Business Central's rate table go
through the raw copies and the reader's raw door (``qe.finished_products`` / ``siblings`` /
``exchange_rates``, ``QuoteApi._quote_raw_door``), never the ``Rel*`` records.

SYNTHETIC rows. Evidence label: ``injected-transport`` (the live comparison of the old and the
new reads is ``tools/quote_raw_equivalence.py``).
"""
from __future__ import annotations

import json
import unittest

from operating import quote_evidence as qe
from operator_api import quote_api
from operating import quote_draft as qd

FM_ROW = {"fm_code": "FM-1", "name": "Zed", "erp_code": "ZZ-1", "standard_cost": None,
          "units_per_box": "4", "bulk_id": "7", "status": "Unlocked", "updated_at": None,
          "_key": '{"id":116}'}
RATE_ROW = {"as_of": "2026-06-10", "amount": "1", "relational": "1.4",
            "_key": "production/co/currencyExchangeRates/abc"}


def reads(rows_for, masked=None):
    seen = []

    def q(sql, params):
        seen.append(sql)
        return [dict(r) for r in rows_for(sql)]
    if masked is not None:
        q.raw_masked = masked
    q.seen = seen
    return q


class RawEvidenceReads(unittest.TestCase):
    def test_reads_the_raw_copies_and_cites_the_record_key_without_a_version(self):
        q = reads(lambda sql: [FM_ROW] if "filemaker.finished_products" in sql else [])
        got = qe.finished_products(q, "ZZ-1")
        self.assertEqual(got[0]["handle"], "api://silver.finished_products/%7B%22id%22%3A116%7D")
        self.assertNotIn("Rel", " ".join(q.seen))
        q2 = reads(lambda sql: [RATE_ROW] if "currencyExchangeRates" in sql else [])
        rate = [r for r in qe.exchange_rates(q2, "2026-07-01") if r["basis"] == "bc_rate_table"]
        self.assertEqual(rate[0]["handle"], "bc://production/co/currencyExchangeRates/abc")
        self.assertEqual((rate[0]["amount"], rate[0]["relational"]), ("1", "1.4"))
        self.assertNotIn("Rel", " ".join(q2.seen))

    def test_a_cost_the_door_hid_is_named_never_read_as_zero(self):
        rows = lambda sql: [FM_ROW]  # noqa: E731
        hid = qe.finished_products(reads(rows, {qe.FM_PRODUCTS_RELATION: ["total_cost"]}), "ZZ-1")
        self.assertEqual((hid[0]["standard_cost"], hid[0]["withheld"]), (None, ["total_cost"]))

    def test_a_null_cost_the_reader_holds_is_not_called_withheld(self):
        # the door hides nothing from a reader who holds the markings: NULL is the source's own
        rows = lambda sql: [FM_ROW]  # noqa: E731
        for masked in ({qe.FM_PRODUCTS_RELATION: []}, {}):
            got = qe.finished_products(reads(rows, masked), "ZZ-1")
            self.assertEqual(got[0]["withheld"], [])

    def test_a_row_with_a_cost_names_nothing(self):
        rows = lambda sql: [{**FM_ROW, "standard_cost": "1.5"}]  # noqa: E731
        got = qe.finished_products(reads(rows, {qe.FM_PRODUCTS_RELATION: ["total_cost"]}), "ZZ-1")
        self.assertEqual(got[0]["withheld"], [])


class Host:
    def __init__(self, door=None, boom=None):
        self.door, self.boom = door, boom

    def run(self, reader, job):
        if self.boom:
            raise self.boom
        return self.door


class RawDoorDecision(unittest.TestCase):
    def mixin(self):
        return quote_api.QuoteMixin.__new__(quote_api.QuoteMixin)

    def patch_job(self, door):
        from unittest import mock
        return mock.patch("operating.page_reads.raw_door_ahead", lambda view, rels: door)

    def test_settings_of_each_readable_relation_are_merged(self):
        m = self.mixin()
        door = {qe.FM_PRODUCTS_RELATION: {"settings": {
                    "plx.raw_read": json.dumps(["silver.finished_products"]),
                    "plx.raw_held": "[]", "plx.raw_whole": "off", "plx.raw_owner": "off",
                    "plx.raw_units": "[]"}, "masked": ["total_cost"]},
                qe.BC_RATES_RELATION: {"settings": {
                    "plx.raw_read": json.dumps(["bc-capture/bc/currencyExchangeRates"]),
                    "plx.raw_held": "[]", "plx.raw_whole": "off", "plx.raw_owner": "off",
                    "plx.raw_units": json.dumps(["bc:x/currencyExchangeRates"])}, "masked": []}}
        m.access_worker = Host(door)
        with self.patch_job(door):
            got = m._quote_raw_door(object())
        self.assertEqual(json.loads(got["settings"]["plx.raw_read"]),
                         ["bc-capture/bc/currencyExchangeRates", "silver.finished_products"])
        self.assertEqual(json.loads(got["settings"]["plx.raw_units"]),
                         ["bc:x/currencyExchangeRates"])
        self.assertEqual(got["masked"][qe.FM_PRODUCTS_RELATION], ["total_cost"])

    def test_finished_products_not_readable_is_refused_by_name_not_read_as_none(self):
        m = self.mixin()
        door = {qe.FM_PRODUCTS_RELATION: {"refused": "no access"},
                qe.BC_RATES_RELATION: {"refused": "no access"}}
        m.access_worker = Host(door)
        with self.patch_job(door), self.assertRaises(qd.QuoteRefused) as cm:
            m._quote_raw_door(object())
        self.assertEqual(cm.exception.code, "not_readable")

    def test_rates_not_readable_reads_no_rate_row_and_the_quote_goes_on(self):
        m = self.mixin()
        door = {qe.FM_PRODUCTS_RELATION: {"settings": {"plx.raw_read": json.dumps(["a"]),
                                                       "plx.raw_units": "[]"}, "masked": []},
                qe.BC_RATES_RELATION: {"refused": "no access"}}
        m.access_worker = Host(door)
        with self.patch_job(door):
            got = m._quote_raw_door(object())
        self.assertNotIn(qe.BC_RATES_RELATION, got["masked"])
        self.assertEqual(json.loads(got["settings"]["plx.raw_read"]), ["a"])

    def test_an_undecided_door_fails_closed(self):
        m = self.mixin()
        m.access_worker = Host(boom=RuntimeError("down"))
        with self.patch_job({}), self.assertRaises(qd.QuoteRefused):
            m._quote_raw_door(object())
        n = self.mixin()
        with self.assertRaises(qd.QuoteRefused):
            n._quote_raw_door(object())


class SqlToolRawDoor(unittest.TestCase):
    """``SqlTool.raw_door``: a relation the catalog does not hold, or one the reader may not read,
    is refused by name, never answered with an empty read."""

    def tool(self, settings, boom=None):
        from operating.ontology_tools_sql import SqlTool, ToolError

        class T(SqlTool):
            def _reader(self, actor):
                return object(), None

            def _raw_settings(self, conn, sql, actor):
                if boom:
                    raise ToolError("not_readable", boom)
                return settings, {}, {}
        return T(object())

    def test_not_in_the_catalog_is_refused(self):
        got = self.tool({}).raw_door(["filemaker.finished_products"], object())
        self.assertIn("refused", got["filemaker.finished_products"])

    def test_not_readable_is_refused_with_why(self):
        got = self.tool({}, boom="no finance").raw_door(["bc.currencyExchangeRates"], object())
        self.assertEqual(got["bc.currencyExchangeRates"], {"refused": "no finance"})


if __name__ == "__main__":
    unittest.main()
