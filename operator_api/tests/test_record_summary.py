"""A record opened from an answer leads with what a person needs, from its governed view.

12-04 record-view walk: a Sage supplier invoice showed "Amount due 0.00" but not its amount and
named its supplier by code; a Portal PO named no supplier and listed no lines. The summary is
read from the governed business views (``record_summary.summary_on``) on a throwaway database
built with the declared views' columns; the reader's door is ``scoped_read``'s job, here the
statements run as written.

SYNTHETIC rows. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import unittest

from operating.pg import business_views as bv
from operating.pg import scratch_db
from operator_api import record_summary as rs

scratch_db.use_test_cluster()

PO = "api://public.app_purchase_order/%7B%22id%22%3A%22cm1%22%7D@v1-2"
PO_OLD = "api://public.app_purchase_order/%7B%22id%22%3A%22cm1%22%7D@v1-1"   # a cited older version
SUPP = "bc://production/co/vendors/v1@v1"
INV = "api://sage.ap_open_document/%7B%22pk%22%3A%22O%27NEIL%7C55%22%7D@v1"   # a quote in it
TWICE = "api://public.app_sales_order/%7B%22id%22%3A%22so2%22%7D@v1"
PROD, PROD2, PROD3 = ("bc://production/co/items/i1@v1", "bc://production/co/items/i2@v1",
                      "bc://production/co/items/i3@v1")
SO, SO2, SO3 = ("api://sage.oe_order_header/%7B%22o%22%3A1%7D@v1",
                "api://sage.oe_order_header/%7B%22o%22%3A2%7D@v1",
                "api://sage.oe_order_header/%7B%22o%22%3A3%7D@v1")
LOT = "api://public.receipt_raw_material/%7B%22id%22%3A12491%7D@v1"
LOT_OLD, LOT_NEW, LOT_FIN = (f"api://public.receipt_raw_material/%7B%22id%22%3A{n}%7D@v1"
                             for n in (12492, 12493, 12494))


class RecordSummary(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg
        cls.name, cls.dsn = scratch_db.create_db()
        views = set(rs.SPECS) | {s.lines.view for s in rs.SPECS.values() if s.lines} | {"stock"}
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg.execute("CREATE SCHEMA biz")
            for v in sorted(views):
                cols = [c.name for c in bv.VIEWS[v].cols]
                kinds = {c.name: ("text[]" if c.name == "party_handles" else
                                  "date" if c.kind == "date" else "text") for c in bv.VIEWS[v].cols}
                pg.execute(f"CREATE TABLE biz.{v} ({', '.join(f'{c} {kinds[c]}' for c in cols)}"
                           + (", handle text" if "handle" not in cols else "") + ")")
            pg.execute("INSERT INTO biz.purchase_orders (po_number, supplier, supplier_handle, status, "
                       "order_date, portal_total, portal_total_currency, handle) VALUES "
                       "('PO5447', 'Ningbo Packaging', %s, 'open', '2026-09-14', '37600', 'USD', %s)",
                       (SUPP, PO))
            for i in (2, 1):
                pg.execute("INSERT INTO biz.purchase_order_lines (po_handle, item_code, ordered_quantity, "
                           "line_total, line_total_currency, handle) VALUES (%s, %s, '12500', '9400', 'USD', %s)",
                           (PO, f"P-0245{i}", f"api://line/{i}@v1"))
            # the reader may not see the amount still owed: the door returns it empty
            pg.execute("INSERT INTO biz.supplier_invoices (document_number, document_type, supplier, "
                       "supplier_handle, document_date, original_amount, original_amount_currency, "
                       "amount_due, handle) VALUES ('5099056', 'invoice', 'Robertet, Inc.( (EFT)', %s, "
                       "'2025-07-16', '2775', 'USD', NULL, %s)",
                       (SUPP, INV))
            pg.execute("INSERT INTO biz.suppliers (name, supplier_code, party_handles, handle) VALUES "
                       "('Ningbo Packaging', 'V07830', ARRAY['api://public.app_supplier/x@v1'], %s)", (SUPP,))
            for _ in range(2):   # two rows hold one handle: not one record
                pg.execute("INSERT INTO biz.sales_orders (order_number, handle) VALUES ('OR1', %s)", (TWICE,))
            # 12-05 walk: codes and FileMaker's hint text read as words, from tables we hold
            pg.execute("CREATE TABLE biz.records (type text, fields jsonb)")
            pg.execute("CREATE TABLE biz.staff (name text, email text, person_id text)")
            pg.execute("INSERT INTO biz.records VALUES "
                       "('RelBcItemCategories', '{\"code\": \"RAW\", \"display_name\": \"Raw Material\"}'),"
                       "('RelBcItemCategories', '{\"code\": \"RAW\", \"display_name\": \"Raw Material\"}'),"
                       "('RelBcItemCategories', '{\"code\": \"DUP\", \"display_name\": \"One\"}'),"
                       "('RelBcItemCategories', '{\"code\": \"DUP\", \"display_name\": \"Two\"}'),"
                       "('RelSageArSalesperson', '{\"codeslsp\": \"SB      \", \"codeempl\": \"shannel   \"}'),"
                       "('RelSageArSalesperson', '{\"codeslsp\": \"JJ      \", \"codeempl\": \"jj\"}')")
            pg.execute("INSERT INTO biz.staff VALUES ('Shannel Brooks', 'Shannel@petra.example', 'p1'), "
                       "('J One', 'jj@petra.example', 'p2'), ('J Two', 'jj@other.example', 'p3')")
            pg.execute("INSERT INTO biz.products (item_code, item_type, category, handle) VALUES "
                       "('R-1455', 'RAW_MATERIAL', 'RAW', %s), ('R-2', 'Inventory', 'DUP', %s), "
                       "('R-3', 'BULK', 'PLABEL', %s)", (PROD, PROD2, PROD3))
            pg.execute("INSERT INTO biz.sales_orders (order_number, status, salesperson, handle) VALUES "
                       "('1000089609', 'closed', 'SB', %s), ('1000000002', 'partly_shipped', 'JJ', %s), "
                       "('1000000003', 'Open', 'ZZ', %s)", (SO, SO2, SO3))
            pg.execute("INSERT INTO biz.lots (lot_number, lab_id, product, product_handle, handle) VALUES "
                       "('14780-14781', '26334-2', 'Sodium Laureth Sulfate Hint: ES-2 / SLES', %s, %s)",
                       (PROD, LOT))
            # lots: the state is judged at read time; stock: one statement of on hand per item
            pg.execute("INSERT INTO biz.lots (lot_number, status, expiry_date, handle) VALUES "
                       "('L-OLD', 'released', '2020-01-01', %s), ('L-NEW', 'released', '2099-01-01', %s), "
                       "('L-FIN', 'consumed', NULL, %s)", (LOT_OLD, LOT_NEW, LOT_FIN))
            pg.execute("UPDATE biz.lots SET status_reason = 'finished_quantity_remains' WHERE handle = %s",
                       (LOT_FIN,))
            pg.execute("ALTER TABLE biz.lots ADD COLUMN IF NOT EXISTS record_class text")
            pg.execute("INSERT INTO biz.lots (lot_number, status, expiry_date, remaining_quantity, "
                       "remaining_unit, product_handle, handle) VALUES ('L-EXP', 'released', "
                       "'2020-01-01', 7, 'KG', %s, 'api://fixture/expired-lot@g1')", (PROD,))
            pg.execute("ALTER TABLE biz.stock ADD COLUMN withheld text[]")
            pg.execute("INSERT INTO biz.stock (product_handle, on_hand, on_hand_unit, as_of, stock_source, "
                       "withheld) VALUES (%s, '1200', 'KG', '2026-12-05', 'sage', '{}')", (PROD,))
            pg.execute("INSERT INTO biz.stock (product_handle, status_reason, withheld) VALUES "
                       "(%s, 'no_source_states_stock', '{}'), (%s, NULL, '{on_hand}')", (PROD2, PROD3))
            # a schema whose code tables cannot be read: the summary still reads, codes stay
            pg.execute("CREATE SCHEMA bare")
            pg.execute("CREATE TABLE bare.sales_orders AS SELECT * FROM biz.sales_orders WHERE handle = %s", (SO,))
            for v in sorted(views - {"sales_orders"}):
                pg.execute(f"CREATE TABLE bare.{v} AS SELECT * FROM biz.{v} WHERE false")

    @classmethod
    def tearDownClass(cls) -> None:
        scratch_db.drop_db(cls.name)

    def summary(self, handle):
        # the door (the reader's grant on the person views) is scoped_read's: here the views
        # are read as written
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            return rs.summary_on(pg, handle, "biz")

    def test_a_po_leads_with_its_supplier_dates_amount_and_every_line(self) -> None:
        for h in (PO, PO_OLD):
            with self.subTest(h=h):
                got = self.summary(h)
                self.assertEqual((got.kind, got.number, got.party), ("Purchase order", "PO5447", "Ningbo Packaging"))
                self.assertEqual(got.party_url, "/source?handle=" + "bc%3A%2F%2Fproduction%2Fco%2Fvendors%2Fv1%40v1")
                facts = {f.label: f.value for f in got.facts}
                self.assertEqual(facts["Ordered"], "14 Sep 2026")
                # each system's own total, named by it (c3f67fdddf 12-10: no one value chosen)
                self.assertEqual(facts["Portal total"], "37,600.00 USD")
                self.assertEqual([l.cells[0] for l in got.lines], ["P-02451", "P-02452"])
                self.assertEqual(got.lines[0].cells[got.line_columns.index("Line total")], "9,400.00 USD")

    def test_an_invoice_shows_its_amount_and_supplier_name_never_a_hidden_cell(self) -> None:
        got = self.summary(INV)
        # its own kind and its party as a person reads it (the ledger's EFT suffix dropped)
        self.assertEqual((got.kind, got.party), ("Invoice", "Robertet, Inc."))
        facts = {f.label: f.value for f in got.facts}
        self.assertEqual(facts["Amount"], "2,775.00 USD")
        self.assertNotIn("Still owed", facts)   # empty for this reader: left out, never 0.00

    def test_a_merged_party_is_found_by_its_copies_handle(self) -> None:
        got = self.summary("api://public.app_supplier/x@v1")
        self.assertEqual((got.kind, got.number), ("Supplier", "V07830"))

    def facts(self, handle, schema="biz"):
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            got = rs.summary_on(pg, handle, schema)
        return {f.label: f.value for f in got.facts}, {f.label: f.value for f in got.related}

    def test_codes_read_as_words_from_the_tables_that_hold_their_meaning(self) -> None:
        facts, _ = self.facts(PROD)
        self.assertEqual((facts["Type"], facts["Category"]), ("Raw material", "Raw Material"))
        # two meanings for one code, or a code no table holds: the code stays, never a guess
        self.assertEqual(self.facts(PROD2)[0]["Category"], "DUP")
        self.assertEqual(self.facts(PROD3)[0], {"Type": "BULK", "Category": "PLABEL",
                                               "On hand": "Withheld"})
        facts, _ = self.facts(SO)
        self.assertEqual((facts["Status"], facts["Salesperson"]), ("Closed", "Shannel Brooks (SB)"))
        facts, _ = self.facts(SO2)   # the login names two people: the code stays
        self.assertEqual((facts["Status"], facts["Salesperson"]), ("Partly shipped", "JJ"))
        self.assertEqual(self.facts(SO3)[0], {"Status": "Open", "Salesperson": "ZZ"})

    def test_a_lot_names_its_product_without_filemakers_hint(self) -> None:
        facts, related = self.facts(LOT)
        self.assertEqual(related["Product"], "Sodium Laureth Sulfate")
        self.assertEqual(facts["Lab ID"], "26334-2")

    def test_a_lot_reads_its_state_at_read_time_never_the_raw_on_hold_flag(self) -> None:
        old, _ = self.facts(LOT_OLD)       # released when last built, its expiry is past now
        self.assertEqual(old["State"], "Expired")
        self.assertNotIn("On hold", old)
        self.assertEqual(self.facts(LOT_NEW)[0]["State"], "Released")
        fin, _ = self.facts(LOT_FIN)
        self.assertTrue(fin["State"].startswith("Consumed (QC says the lot is finished"))
        self.assertNotIn("State", self.facts(LOT)[0])      # QC states nothing: no state is made up

    def test_on_hand_is_the_item_pages_statement_with_its_source_and_day_or_not_stated_or_withheld(self) -> None:
        self.assertEqual(self.facts(PROD)[0]["On hand"], "1200 KG (Sage, as of Dec 5, 2026; 7 KG in expired lots)")
        self.assertTrue(self.facts(PROD2)[0]["On hand"].startswith("Not stated ("))
        self.assertEqual(self.facts(PROD3)[0]["On hand"], "Withheld")

    def test_a_code_table_that_cannot_be_read_leaves_the_code_and_the_summary(self) -> None:
        with self.assertLogs("operator_api.record_summary", "WARNING"):
            facts, _ = self.facts(SO, schema="bare")
        self.assertEqual((facts["Status"], facts["Salesperson"]), ("Closed", "SB"))

    def test_enum_words_only_rewrites_codes(self) -> None:
        for raw, want in (("RAW_MATERIAL", "Raw material"), ("closed", "Closed"), ("on_hold", "On hold"),
                          ("Quarantine", "Quarantine"), ("RAW", "RAW"), ("Partly received", "Partly received"),
                          ("FG2", "FG2"), ("", "")):
            with self.subTest(raw=raw):
                self.assertEqual(rs.enum_words(raw), want)

    def test_unknown_or_ambiguous_records_get_no_summary(self) -> None:
        for h in (TWICE, "api://public.nothing/%7B%7D@v1", "graph-mail://m/1", "sql://abc", "",
                  "api://x/'; drop table biz.purchase_orders; --@v1"):
            with self.subTest(h=h):
                self.assertIsNone(self.summary(h))
        self.assertIsNotNone(self.summary(PO))   # the table is still there


if __name__ == "__main__":
    unittest.main()


class StatusWords(unittest.TestCase):
    def test_a_stored_state_reads_as_people_write_it(self):
        from operator_api.record_summary import _shown
        self.assertEqual(_shown("status", "open", {}, set()), "Open")
        self.assertEqual(_shown("qc_status", "in_transit", {}, set()), "In transit")
        self.assertEqual(_shown("status", "Pending", {}, set()), "Pending")
        self.assertEqual(_shown("unit", "kg", {}, set()), "kg")
