"""The one read of a customer invoice's balance (``operating.pg.receivable_reads``) on a throwaway
Postgres holding ``biz.sales_invoices``, ``biz.customer_balances`` and the permission classes: it
answers what the views state, so a Sage invoice with no raw status has a balance and a status, a
pilot record is answered like any (no default pilot exclusion, owner 12-09), an unstated balance is None (never 0), and rows that state a figure
differently are still answered: that figure None, every row's in ``copies``.

SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import sqlite3
import unittest

from operating.pg import receivable_reads
from operating.tests import pg_testdb

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS biz;
CREATE TABLE biz.access_classes (id int primary key, audience_keys text[], rec_marks text[],
  doc_marks text[], blocked boolean);
CREATE TABLE biz.col_classes (id int primary key, marks jsonb, needs jsonb);
CREATE TABLE biz.lineage (view text, handle text, object_ids text[], cites jsonb);
CREATE TABLE biz.sales_invoices (handle text, document_kind text, due_date date, status text,
  total numeric, total_currency text, remaining numeric, remaining_currency text,
  record_class text, access_class int, col_class int, ai_ok boolean);
CREATE TABLE biz.receivable_documents (handle text, invoice_handle text, document_type text,
  due_date date, status text, amount_due numeric, amount_due_currency text, original_amount numeric,
  original_amount_currency text, record_class text, access_class int, col_class int, ai_ok boolean);
CREATE TABLE biz.customer_balances (handle text, document_type text, due_date date,
  amount_due numeric, amount_due_currency text, original_amount numeric,
  original_amount_currency text, days_overdue int, record_class text, access_class int,
  col_class int, ai_ok boolean);
INSERT INTO biz.access_classes VALUES (1, '{a}', '{[]}', '{}', false),
  (2, '{a}', '{"[\\"finance\\"]"}', '{}', false);
INSERT INTO biz.col_classes VALUES (0, '{}', '{}'), (1, '{"remaining": "[\\"pii\\"]"}', '{}'),
  (2, '{"due_date": "[\\"pii\\"]"}', '{}');
"""


class ReceivableReads(unittest.TestCase):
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
        for table in ("sales_invoices", "receivable_documents", "customer_balances", "lineage"):
            self.pg.execute(f"DELETE FROM biz.{table}")
        self.n = 0

    def _lineage(self, view, oid, cites):
        handle = f"h{self.n}"
        self.pg.execute("INSERT INTO biz.lineage VALUES (%s, %s, %s, %s)",
                        (view, handle, [oid, "Other:x"], cites))
        return handle

    def invoice(self, oid, remaining, *, status=None, due="2026-01-10", kind="invoice",
                record_class="real", access=1, col=0, ai_ok=True, total="100"):
        self.n += 1
        self.pg.execute("INSERT INTO biz.sales_invoices VALUES (%s,%s,%s,%s,%s,'CAD',%s,'CAD',%s,%s,%s,%s)",
                        (f"h{self.n}", kind, due, status, total, remaining, record_class, access,
                         col, ai_ok))
        self._lineage("sales_invoices", oid, '{"remaining": ["rem-%d"], "due_date": ["due-%d"]}'
                      % (self.n, self.n))
        return f"h{self.n}"

    def document(self, invoice_handle, amount, due, *, status="open", record_class="real"):
        """A Sage receivable document linked to the invoice row ``invoice_handle``."""
        self.n += 1
        self.pg.execute("INSERT INTO biz.receivable_documents VALUES (%s,%s,'invoice',%s,%s,%s,"
                        "'CAD',100,'CAD',%s,1,0,true)", (f"h{self.n}", invoice_handle, due, status,
                                                         amount, record_class))
        self.pg.execute("INSERT INTO biz.lineage VALUES ('receivable_documents', %s, %s, %s)", (
            f"h{self.n}", ["RelSageArOpenDocument:d%d" % self.n],
            '{"amount_due": ["doc-%d"], "due_date": ["docdue-%d"], "status": ["docst-%d"]}'
            % (self.n, self.n, self.n)))

    def balance(self, oid, amount, days, *, due="2026-01-10"):
        self.n += 1
        self.pg.execute("INSERT INTO biz.customer_balances VALUES (%s,'invoice',%s,%s,'CAD',100,"
                        "'CAD',%s,'real',1,0,true)", (f"h{self.n}", due, amount, days))
        self._lineage("customer_balances", oid, '{"amount_due": ["bal-%d"]}' % self.n)

    def test_a_sage_invoice_states_its_due_date_and_status_from_its_document(self):
        """The invoice view states a Sage invoice no due date and no status: the receivable
        document linked to it does."""
        handle = self.invoice("SalesInvoice:s", "40.50", due=None)
        self.document(handle, "40.50", "2026-01-10")
        row = receivable_reads.stated(self.conn, ["SalesInvoice:s"])["SalesInvoice:s"]
        self.assertEqual((row["remaining"], row["total"], row["due_date"], row["status"],
                          row["currency"], row["kind"]),
                         ("40.5", "100", "2026-01-10", "open", "CAD", "invoice"))
        self.assertEqual((row["remaining_handle"], row["due_handle"], row["status_handle"]),
                         ("rem-1", "docdue-2", "docst-2"))

    def test_a_pilot_document_is_stated_and_views_that_differ_are_all_shown(self):
        handle = self.invoice("SalesInvoice:p", None, due=None)
        self.document(handle, "9", "2026-01-10", record_class="pilot")
        other = self.invoice("SalesInvoice:d", "10", due=None)
        self.document(other, "12", "2026-01-10")
        got = receivable_reads.stated(self.conn, ["SalesInvoice:p", "SalesInvoice:d"])
        # its pilot document states it (a1867b7c62: a pilot record is counted, not hidden)
        self.assertEqual(got["SalesInvoice:p"]["remaining"], "9")
        # the invoice and its document state 10 and 12: the invoice is still answered (audit
        # 12-08 D10: never dropped), no view is chosen over the other, each is listed
        row = got["SalesInvoice:d"]
        self.assertIsNone(row["remaining"])
        self.assertIsNone(row["remaining_handle"])
        self.assertEqual(sorted((c["view"], c["remaining"]) for c in row["copies"]),
                         [("receivable_documents", "12"), ("sales_invoices", "10")])
        self.assertTrue(all(c["handle"] for c in row["copies"]))

    def test_an_open_sage_document_states_its_days_overdue_under_its_own_id(self):
        self.balance("RelSageArOpenDocument:x", "40.50", 30)
        row = receivable_reads.stated(self.conn, ["RelSageArOpenDocument:x"])[
            "RelSageArOpenDocument:x"]
        self.assertEqual((row["remaining"], row["days_overdue"], row["status"], row["due_date"]),
                         ("40.5", 30, "open", "2026-01-10"))

    def test_an_unstated_balance_is_none_and_a_stated_zero_is_zero(self):
        self.invoice("SalesInvoice:none", None)
        self.invoice("SalesInvoice:zero", "0")
        got = receivable_reads.stated(self.conn, ["SalesInvoice:none", "SalesInvoice:zero"])
        self.assertIsNone(got["SalesInvoice:none"]["remaining"])
        self.assertEqual(got["SalesInvoice:zero"]["remaining"], "0")

    def test_withheld_test_rows_and_marked_columns_are_left_out_a_pilot_kept(self):
        self.invoice("SalesInvoice:pilot", "9", record_class="pilot")
        self.invoice("SalesInvoice:test", "9", record_class="test")
        self.invoice("SalesInvoice:finance", "9", access=2)
        self.invoice("SalesInvoice:no-ai", "9", ai_ok=False)
        self.invoice("SalesInvoice:marked", "9", col=1)
        self.invoice("SalesInvoice:real", "9", col=2)    # only the due date is marked
        ids = ["SalesInvoice:" + n for n in ("pilot", "test", "finance", "no-ai", "marked", "real")]
        got = receivable_reads.stated(self.conn, ids)
        # 11-23: Freightcom is read like any other data (no ai_ok filter): a row with
        # ai_ok false is read as any other row (12-16, view_reads.READABLE)
        self.assertEqual(sorted(got), ["SalesInvoice:no-ai", "SalesInvoice:pilot",
                                       "SalesInvoice:real"])
        self.assertIsNone(got["SalesInvoice:real"]["due_date"])

    def test_rows_that_state_a_figure_differently_are_answered_with_every_copy(self):
        self.invoice("SalesInvoice:clash", "10")
        self.invoice("SalesInvoice:clash", "20")
        self.invoice("SalesInvoice:viewclash", "10")
        self.balance("SalesInvoice:viewclash", "12", 5)   # a second view row of one id
        self.invoice("SalesInvoice:same", "10")
        self.invoice("SalesInvoice:same", "10.00")
        got = receivable_reads.stated(self.conn, ["SalesInvoice:clash", "SalesInvoice:viewclash",
                                                  "SalesInvoice:same"])
        self.assertEqual(sorted(got), ["SalesInvoice:clash", "SalesInvoice:same",
                                       "SalesInvoice:viewclash"])
        self.assertEqual((got["SalesInvoice:same"]["remaining"],
                          "copies" in got["SalesInvoice:same"]), ("10", False))
        for oid, said in (("SalesInvoice:clash", ["10", "20"]),
                          ("SalesInvoice:viewclash", ["10", "12"])):
            row = got[oid]
            self.assertIsNone(row["remaining"], oid)       # never one copy's figure, never 0
            self.assertEqual(sorted(c["remaining"] for c in row["copies"]), said, oid)
            # an alert reading it finds no balance stated (it says balance_unknown), never 0
            self.assertNotIn("remaining_amount", receivable_reads.as_props(got)[oid])

    def test_a_store_without_the_views_and_no_ids_state_nothing(self):
        self.assertEqual(receivable_reads.stated(sqlite3.connect(":memory:"), ["SalesInvoice:a"]), {})
        self.assertEqual(receivable_reads.stated(self.conn, []), {})


if __name__ == "__main__":
    unittest.main()
