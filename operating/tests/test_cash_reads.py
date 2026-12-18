"""The one read of the receivable and payable documents behind the cash alerts and the forecast
(``operating.pg.cash_reads``) on a throwaway Postgres holding the receivable and supplier views and
the permission classes: a Sage document and the invoice it is linked to are one document, a test
document and a row no AI reader may open are left out (a pilot one is kept, owner 12-09), a credit memo's remaining is the
view's own, an unstated figure is None (never 0), and two views stating an open document's balance
differently: none is chosen (None) and both are kept in ``copies``.

SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import sqlite3
import unittest

from operating.pg import cash_reads
from operating.tests import pg_testdb

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS biz;
CREATE TABLE biz.access_classes (id int primary key, audience_keys text[], rec_marks text[],
  doc_marks text[], blocked boolean);
CREATE TABLE biz.col_classes (id int primary key, marks jsonb, needs jsonb);
CREATE TABLE biz.lineage (view text, handle text, object_ids text[], cites jsonb);
CREATE TABLE biz.sales_invoices (handle text, invoice_number text, document_kind text,
  customer_code text, invoice_date date, due_date date, status text, total numeric,
  total_currency text, remaining numeric, remaining_currency text, record_class text,
  access_class int, col_class int, ai_ok boolean, source_systems text);
CREATE TABLE biz.receivable_documents (handle text, invoice_handle text, customer_code text,
  document_number text, document_type text, document_date date, due_date date, paid_date date,
  status text, amount_due numeric, amount_due_currency text, original_amount numeric,
  original_amount_currency text, record_class text, access_class int, col_class int, ai_ok boolean);
CREATE TABLE biz.customer_balances (handle text, amount_due numeric, record_class text,
  access_class int, col_class int, ai_ok boolean);
CREATE TABLE biz.supplier_invoices (handle text, supplier_code text, document_number text,
  document_type text, document_date date, due_date date, original_amount numeric,
  original_amount_currency text, amount_due numeric, amount_due_currency text, paid boolean,
  po_number text, record_class text, access_class int, col_class int, ai_ok boolean,
  source_systems text);
CREATE TABLE biz.supplier_balances (handle text, amount_due numeric, record_class text,
  access_class int, col_class int, ai_ok boolean);
INSERT INTO biz.access_classes VALUES (1, '{a}', '{[]}', '{}', false),
  (2, '{a}', '{"[\\"finance\\"]"}', '{}', false);
INSERT INTO biz.col_classes VALUES (0, '{}', '{}'), (1, '{"amount_due": "[\\"pii\\"]"}', '{}'),
  (2, '{"due_date": "[\\"pii\\"]"}', '{}');
"""
TABLES = ("sales_invoices", "receivable_documents", "customer_balances", "supplier_invoices",
          "supplier_balances", "lineage")


class CashReads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.pg.sqlite_compat import PgCompatConnection
        cls.name, cls.dsn = pg_testdb.create_db()
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg_testdb.apply_migrations(pg, pg_testdb.ontology_migrations())
            pg.execute(SCHEMA)
        cls.conn = PgCompatConnection(cls.dsn)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        pg_testdb.drop_db(cls.name)

    def setUp(self):
        import psycopg
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        for table in TABLES:
            self.pg.execute(f"DELETE FROM biz.{table}")
        self.n = 0

    def _lineage(self, view, oid, cites):
        self.pg.execute("INSERT INTO biz.lineage VALUES (%s, %s, %s, %s)",
                        (view, f"h{self.n}", [oid], cites))
        return f"h{self.n}"

    def invoice(self, oid, remaining, *, kind="invoice", total="100", status=None,
                record_class="real", access=1, ai_ok=True, number="N", systems="sage"):
        self.n += 1
        self.pg.execute(
            "INSERT INTO biz.sales_invoices VALUES (%s,%s,%s,'C1','2026-01-01','2026-01-31',%s,%s,"
            "'CAD',%s,'CAD',%s,%s,0,%s,%s)", (f"h{self.n}", number, kind, status, total,
                                              remaining, record_class, access, ai_ok, systems))
        return self._lineage("sales_invoices", oid, '{"remaining": ["rem-%d"], "total": ["tot-%d"]}'
                             % (self.n, self.n))

    def document(self, oid, amount, *, link=None, kind="invoice", status="open", paid="2026-01-20",
                 col=0):
        self.n += 1
        self.pg.execute(
            "INSERT INTO biz.receivable_documents VALUES (%s,%s,'C1','D1',%s,'2026-01-01',"
            "'2026-01-31',%s,%s,%s,'CAD',100,'CAD','real',1,%s,true)",
            (f"h{self.n}", link, kind, paid, status, amount, col))
        return self._lineage("receivable_documents", oid,
                             '{"amount_due": ["doc-%d"], "paid_date": ["pd-%d"]}' % (self.n, self.n))

    def balance(self, view, oid, amount):
        self.n += 1
        self.pg.execute(f"INSERT INTO biz.{view} VALUES (%s,%s,'real',1,0,true)",
                        (f"h{self.n}", amount))
        self._lineage(view, oid, "{}")

    def supplier(self, oid, amount, *, paid=False, po="PO1", record_class="real"):
        self.n += 1
        self.pg.execute(
            "INSERT INTO biz.supplier_invoices VALUES (%s,'v1','S1','invoice','2026-01-01',"
            "'2026-01-31',100,'CAD',%s,'CAD',%s,%s,%s,1,0,true,'sage')",
            (f"h{self.n}", amount, paid, po, record_class))
        self._lineage("supplier_invoices", oid, '{"amount_due": ["sup-%d"]}' % self.n)

    def book(self, side=cash_reads.RECEIVABLE):
        return cash_reads.book(self.conn, side)

    def test_a_sage_document_and_the_invoice_linked_to_it_are_one_document(self):
        handle = self.invoice("SalesInvoice:s", "40")
        self.document("RelSageArOpenDocument:d", "40", link=handle)
        self.invoice("SalesInvoice:alone", "7", status="Open")
        got = self.book()
        self.assertEqual([r["oids"] for r in got],
                         [["RelSageArOpenDocument:d"], ["SalesInvoice:alone"]])
        self.assertEqual((got[0]["remaining"], got[0]["status"], got[0]["paid_date"]),
                         ("40", "open", "2026-01-20"))
        self.assertEqual(got[0]["cells"]["remaining"], "doc-2")

    def test_an_unlinked_invoice_sharing_an_object_id_with_a_document_is_counted_once(self):
        self.document("RelSageArOpenDocument:d", "40")
        self.invoice("RelSageArOpenDocument:d", "40")        # not linked by handle, same oid
        self.invoice("SalesInvoice:other", "5")
        self.assertEqual([r["oids"] for r in self.book()],
                         [["RelSageArOpenDocument:d"], ["SalesInvoice:other"]])

    def test_a_document_and_its_invoice_stating_two_open_balances_keep_both(self):
        agree = self.invoice("SalesInvoice:a", "40")
        self.document("RelSageArOpenDocument:a", "40", link=agree)
        differ = self.invoice("SalesInvoice:b", "40")
        self.document("RelSageArOpenDocument:b", "35", link=differ)
        paid = self.invoice("SalesInvoice:c", "0", status="Paid")
        self.document("RelSageArOpenDocument:c", "0", link=paid, status="open")
        got = {r["oids"][0]: r for r in self.book()}
        self.assertEqual(got["RelSageArOpenDocument:a"]["remaining"], "40")
        self.assertIsNone(got["RelSageArOpenDocument:b"]["remaining"])
        self.assertNotIn("remaining", got["RelSageArOpenDocument:b"]["cells"])
        # neither view's balance is chosen; both are kept with their view and handle
        self.assertEqual(sorted((c["view"], c["handle"], c["remaining"])
                                for c in got["RelSageArOpenDocument:b"]["copies"]),
                         sorted([("receivable_documents", got["RelSageArOpenDocument:b"]["handle"],
                                  "35"), ("sales_invoices", differ, "40")]))
        self.assertNotIn("copies", got["RelSageArOpenDocument:a"])
        self.assertIsNone(got["RelSageArOpenDocument:c"]["remaining"])   # open here, paid there

    def test_the_system_is_the_views_source_with_sage_first(self):
        self.invoice("SalesInvoice:both", "1", systems="bc,sage")
        self.invoice("SalesInvoice:bc", "1", systems="bc")
        self.invoice("SalesInvoice:none", "1", systems=None)
        self.document("RelSageArOpenDocument:d", "1")
        got = {r["oids"][0].split(":")[1]: r["system"] for r in self.book()}
        self.assertEqual(got, {"both": "sage", "bc": "bc", "none": None, "d": "sage"})
        self.supplier("SalesInvoice:x", "1")
        self.assertEqual(self.book(cash_reads.PAYABLE)[0]["system"], "sage")

    def test_a_test_or_withheld_document_is_left_out_and_a_pilot_one_kept(self):
        # no default pilot exclusion (owner 12-09, a1867b7c62): a pilot document is counted
        self.invoice("SalesInvoice:pilot", "9", record_class="pilot")
        self.invoice("SalesInvoice:test", "9", record_class="test")
        self.invoice("SalesInvoice:finance", "9", access=2)
        self.invoice("SalesInvoice:no-ai", "9", ai_ok=False)
        self.invoice("SalesInvoice:real", "9")
        # 11-23: Freightcom is read like any other data (no ai_ok filter): a row with
        # ai_ok false is read as any other row (12-16, view_reads.READABLE)
        self.assertEqual(sorted(r["oids"][0] for r in self.book()),
                         ["SalesInvoice:no-ai", "SalesInvoice:pilot", "SalesInvoice:real"])

    def test_a_credit_memos_remaining_is_the_views_not_its_total(self):
        self.invoice("SalesInvoice:cm", "-20", kind="credit_note", total="-120")
        (row,) = self.book()
        self.assertEqual((row["kind"], row["total"], row["remaining"]), ("credit", "-120", "-20"))

    def test_an_unstated_remaining_is_none_and_a_stated_zero_is_zero(self):
        self.invoice("SalesInvoice:none", None)
        self.invoice("SalesInvoice:zero", "0")
        got = {r["oids"][0]: r for r in self.book()}
        self.assertIsNone(got["SalesInvoice:none"]["remaining"])
        self.assertNotIn("remaining", got["SalesInvoice:none"]["cells"])
        self.assertEqual(got["SalesInvoice:zero"]["remaining"], "0")

    def test_two_views_stating_an_open_balance_differently_state_nothing(self):
        self.document("RelSageArOpenDocument:a", "40")
        self.balance("customer_balances", "RelSageArOpenDocument:a", "55")
        self.document("RelSageArOpenDocument:b", "40")
        self.balance("customer_balances", "RelSageArOpenDocument:b", "40")
        got = {r["oids"][0]: r for r in self.book()}
        self.assertIsNone(got["RelSageArOpenDocument:a"]["remaining"])
        self.assertEqual(got["RelSageArOpenDocument:b"]["remaining"], "40")

    def test_a_marked_amount_column_leaves_the_document_out(self):
        self.document("RelSageArOpenDocument:marked", "40", col=1)
        self.document("RelSageArOpenDocument:open", "40")
        self.assertEqual([r["oids"] for r in self.book()], [["RelSageArOpenDocument:open"]])

    def test_payables_state_paid_the_po_and_the_balance_cross_check(self):
        self.supplier("RelSageApOpenDocument:a", "30", po="PO7")
        self.balance("supplier_balances", "RelSageApOpenDocument:a", "31")
        self.supplier("RelSageApOpenDocument:b", "0", paid=True)
        self.supplier("PurchaseInvoice:pilot", "5", record_class="pilot")
        got = {r["oids"][0]: r for r in self.book(cash_reads.PAYABLE)}
        self.assertEqual(sorted(got), ["PurchaseInvoice:pilot", "RelSageApOpenDocument:a",
                                       "RelSageApOpenDocument:b"])   # pilot kept (12-09)
        self.assertEqual((got["RelSageApOpenDocument:a"]["po"], got["RelSageApOpenDocument:a"]["remaining"]),
                         ("PO7", None))
        self.assertEqual((got["RelSageApOpenDocument:b"]["status"], got["RelSageApOpenDocument:b"]["remaining"]),
                         ("paid", "0"))

    def test_a_store_without_the_views_states_nothing(self):
        self.assertEqual(cash_reads.book(sqlite3.connect(":memory:"), cash_reads.RECEIVABLE), [])


if __name__ == "__main__":
    unittest.main()
