"""``OrderCurrency`` of the business views (split out of ``test_business_views`` for size;
unchanged): an order's currency is the one its source of record states."""
from __future__ import annotations

import json
import os
import unittest
from decimal import Decimal
from unittest import mock

from operating.pg import business_views as bv
from operating.tests import test_business_views as tbv
from tests import test_ontology_tools_evidence as ev


class OrderCurrency(unittest.TestCase):
    """The order's currency is the one its source of record states: the invoice's when
    invoiced, else the Sage order header's, else the customer's; a Portal or FileMaker
    copy's own currency cell (an entry default) never speaks."""
    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_store_mode
        import tempfile
        cls._org_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._org_dir.cleanup)
        tbv.org_capture(cls._org_dir.name)
        env = mock.patch.dict(os.environ, {"PLX_STATE_DIR": cls._org_dir.name})
        env.start()
        cls.addClassCleanup(env.stop)
        cls.store = tbv.currency_store()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for mig in ("0038_own_issued_documents.sql", "0040_people_excluded_objects.sql", "0041_business_views.sql"):
                c.execute((MIGRATIONS_DIR / mig).read_text())
        bv.build(cls.dsn, None, schema=tbv.SCHEMA, as_of=tbv.AS_OF)

    base, call = tbv.BusinessViews.base, tbv.BusinessViews.call
    text, sums = staticmethod(tbv.BusinessViews.text), tbv.BusinessViews.sums
    EVERY = tbv.BusinessViews.EVERY

    def rows(self, view="sales_orders", actor=tbv.FULL, key="order_number", select=(
            "order_number", "value", "value_basis", "value_note")):
        out = self.call({"view": view, "where": [self.EVERY], "select": list(select),
                         "limit": 200}, actor)
        return out, {self.text(r["values"][key]["value"]): r["values"] for r in out["rows"]}

    def test_the_source_of_record_states_the_currency(self):
        _out, rows = self.rows()

        def got(n):
            v = rows[n]
            return (v["value"]["value"], v["value"].get("currency"),
                    v["value_basis"]["value"], v["value_note"]["value"])
        # closed in Sage, its header zeroed: the USD invoice billing it
        self.assertEqual(got("SO-C1"), ("11970", "USD", "invoices", None))
        self.assertEqual(got("SO-C2"), ("500", "USD", "source_total", None))
        self.assertEqual(got("SO-C9"), ("25113.6", "USD", "source_total", None))
        self.assertEqual(got("SO-C3"), ("20", "USD", "order_lines", None))
        self.assertEqual(got("SO-C4"), (None, None, None, "no_currency_stated"))
        self.assertEqual(got("SO-C5"), (None, None, None, "currency_mismatch"))
        self.assertEqual(got("SO-C6"), (None, None, None, "currencies_differ"))
        self.assertEqual(got("SO-C8"), (None, None, None, "customer_currency_unreadable"))
        # no CAD anywhere: the Portal copies' CAD cells never label an amount
        out = self.call({"view": "sales_orders", "where": [self.EVERY],
                         "measures": [{"fn": "sum", "field": "value"}]})
        self.assertEqual(self.sums(out), {"USD": "37673.6", None: None})
        # the currency is cited to the record that stated it (SO-C3: its customer's Sage
        # account, while its value rests on the Portal copy's line)
        import psycopg
        with psycopg.connect(self.dsn) as c:
            cites, col_objects = c.execute(
                "SELECT l.cites, l.col_objects FROM biz.sales_orders t JOIN "
                "biz.lineage l ON l.view = 'sales_orders' AND l.handle = t.handle "
                "WHERE t.order_number = 'SO-C3'").fetchone()
        self.assertIn("Customer:portal.sage_ar_customer:usd",
                      col_objects.get("value_currency") or (), col_objects)
        self.assertIn("sage_ar_customer", json.dumps(cites.get("value_currency")))

    def test_lines_of_a_copy_stating_none_are_in_the_currency_of_record(self):
        _out, lines = self.rows("sales_order_lines", select=(
            "order_number", "unit_price", "line_amount"))
        c3 = lines["SO-C3"]
        self.assertEqual((c3["unit_price"]["value"], c3["unit_price"].get("currency"),
                          c3["line_amount"]["value"], c3["line_amount"].get("currency")),
                         ("10", "USD", "20", "USD"))
        c4 = lines["SO-C4"]
        self.assertEqual((c4["unit_price"]["value"], c4["line_amount"]["value"]), (None, None))

    def test_a_reader_closed_to_the_stating_invoice_never_gets_the_currency(self):
        _out, full = self.rows()
        self.assertEqual(full["SO-C7"]["value"].get("currency"), "USD")
        out, ops = self.rows(actor=tbv.OPS)
        dumped = json.dumps(ops.get("SO-C7", {}))
        self.assertNotIn("USD", dumped, dumped)
        self.assertNotIn("IN-C7", json.dumps(out))

    def test_every_surface_states_a_changed_order_alike(self):
        """The business view, plx.object (``for_reader``) and the engine's cards
        (``for_store``) state each order at one value in one currency: a Portal copy CAD
        labels (SO-C1 invoiced in USD, SO-C2 Sage-stated USD, SO-C9 the stale Portal copy
        Sage values) and a Portal-only order in its customer's currency (SO-C3); an order
        withheld in the view (SO-C6, invoices in two currencies) is withheld on each."""
        import sqlite3
        import tempfile
        from pathlib import Path
        from operating import order_value as ov
        from operating.proactive_engine import _Store
        _out, rows = self.rows()
        tools = self.base()
        scope = tools._scope(tbv.FULL, ev.NOW)
        portal = {n: f"SalesOrder:portal.app_sales_order:{k}"
                  for n, k in (("SO-C1", "c1"), ("SO-C2", "c2"), ("SO-C3", "c3"),
                               ("SO-C9", "c9"), ("SO-C6", "c6"))}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "store.sqlite"
            dst = sqlite3.connect(path)
            self.store.conn.backup(dst)
            dst.close()
            st = _Store(path, file_only=True)
            try:
                cards = ov.for_store(st, sorted(portal.values()))
            finally:
                st.close()
        for n, oid in portal.items():
            view = rows[n]["value"]
            if n == "SO-C6":   # withheld (invoices in two currencies) on every surface
                self.assertIsNone(view["value"], n)
                for surface, got in (("plx.object", ov.for_reader(tools, scope, oid)),
                                     ("cards", cards[oid])):
                    self.assertEqual((got.amount, got.currency), (None, None), (n, surface))
                    self.assertTrue(got.reason, (n, surface))
                continue
            want = (Decimal(view["value"]), view.get("currency"))
            self.assertEqual(want[1], "USD", n)
            for surface, got in (("plx.object", ov.for_reader(tools, scope, oid)),
                                 ("cards", cards[oid])):
                self.assertEqual((got.amount, got.currency), want, (n, surface, got.reason))


if __name__ == "__main__":
    unittest.main()
