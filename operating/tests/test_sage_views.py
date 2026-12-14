"""The step D business views (``operating.pg.business_views_sage``): sales_history,
purchase_invoices and bom_components, and the views that state what the Ask and the measures
read from the generic ``records`` before (contract census C9): gl_postings, unit_conversions
and finished_products; built on a scratch store and read through ``plx.sql``
(the guarded views): one row per record (no row lost or doubled at N=60), the customer, item,
BOM and component read through the declared links, amounts in the currency the record states
(none stated: no amount), and the door: finance-marked sales amounts read NULL for a reader
without finance while the quantity stays, a reader with no scope sees nothing."""
from __future__ import annotations

import datetime as dt
import time
import unittest
from decimal import Decimal

from operating import ontology_tools_sql as sqlt
from operating.pg import business_views as bv
from operating.pg import sql_views
from operating.tests import test_business_views as tbv
from operating.tests import test_ontology_tools_table as tab

FULL, OPS, NOBODY = tab.FULL, tab.OPS, tab.NOBODY
VIEWS = ("customers", "products", "sales_history", "purchase_invoices", "bom_components",
         "gl_postings", "unit_conversions", "finished_products")
FIN = '["finance"]'
N_LINES = 60   # cardinality probe: every sales history line is one row
POSTED = (dt.date.today() - dt.timedelta(days=5)).strftime("%Y%m%d")
# (amount, home currency, source type): a debit and its credit, a year-end closing line and a
# line stating no currency (its amount is left out, never assumed)
GL = (("1250.00", "CAD", "IN"), ("-1250.00", "CAD", "IN"), ("300.00", "CAD", "CL"),
      ("75.00", None, "IN"))


def _store():
    s = tbv.build()
    obj = tbv.obj
    fg = obj(s, "Product", "portal.sage_ic_item", "sv-fg", {"name": "Calm Serum 30 mL",
                                                             "code": "FP-CALM", "uom": "CSE"})
    fg_portal = obj(s, "Product", "portal.app_product", "sv-fg-p", {
        "name": "Calm Serum 30 mL", "code": "FP-CALM", "uom": "ea"})
    # Portal ETL copy sourced from Sage (carries Sage's CSE stockunit): must not override FM/Portal
    fg_sage_etl = "Product:portal.app_product:sv-fg-sage-etl"
    s.obj(fg_sage_etl, "api:portal.app_product", tbv._api("portal.app_product", "sv-fg-sage-etl"),
          "gold_etl_from_sage")
    for prop, value in (("name", "Calm Serum 30 mL"), ("code", "FP-CALM"), ("uom", "cse")):
        s.val(fg_sage_etl, prop, "text", value)
    s.link("sv-fg-same", "Product.same_record_as", fg_portal, fg, "verified")
    s.link("sv-fg-same-etl", "Product.same_record_as", fg_sage_etl, fg, "verified")
    base = obj(s, "Product", "portal.sage_ic_item", "sv-base", {"name": "Serum base",
                                                                 "code": "BK-BASE"})
    acme = "Customer:portal.sage_ar_customer:acme"
    hist = "RelSageOeShdt"
    for i in range(N_LINES):
        line = obj(s, hist, "gen.sage.oe_shdt", f"sv-h{i}", {
            "trandate": "20250210", "yr": "2025", "period": "02", "customer": "ACME        ",
            "trannum": f"IN{i:07d}", "ordnumber": "ORD0001", "qtysold": "12",
            # the last line states no currency: its amounts are left out, never assumed
            **({"scurn": "CAD"} if i < N_LINES - 1 else {})})
        s.val(line, "samtsales", "text", "120.00", markings=FIN)
        s.val(line, "scstsales", "text", "45.50", markings=FIN)
        s.link(f"sv-h{i}-c", f"{hist}.customer", line, acme, "verified")
        s.link(f"sv-h{i}-i", f"{hist}.item", line, fg, "verified")
    inv = obj(s, "RelSagePoInvh1", "gen.sage.po_invh1", "sv-inv", {
        "invnumber": "V-88812", "date": "20251103", "vdcode": "AZELIS", "vdname": "Azelis",
        "ponumber": "PO012345", "currency": "USD"})
    s.val(inv, "doctotal", "text", "9876.54", markings=FIN)
    bom = obj(s, "RelSageIcBomh", "gen.sage.ic_bomh", "sv-bom", {
        "bomno": "STD", "desc": "Standard build", "buildqty": "100", "unit": "EA"})
    s.link("sv-bom-i", "RelSageIcBomh.item", bom, fg, "verified")
    comp = obj(s, "RelSageIcBomd", "gen.sage.ic_bomd", "sv-bomd", {
        "bomno": "STD", "qty": "3.000", "unit": "L", "compbomno": ""})
    s.val(comp, "unitcost", "text", "7.25", markings='["purchasing_prices"]')
    s.link("sv-bomd-b", "RelSageIcBomd.bom", comp, bom, "verified")
    s.link("sv-bomd-i", "RelSageIcBomd.item", comp, base, "verified")
    acct = obj(s, "RelSageGlAccount", "gen.sage.gl_account", "sv-acct", {
        "acctid": "41900310001", "acctdesc": "Freight in"})
    for i, (amount, cur, kind) in enumerate(GL):
        gl = obj(s, "RelSageGlPjd", "gen.sage.gl_pjd", f"sv-gl{i}", {
            "jrnldate": POSTED, "docdate": POSTED, "fiscalyr": "2026", "fiscalperd": "11",
            "acctid": "41900310001", "srceledger": "AP", "srcetype": kind,
            "batchnbr": "047296", "entrynbr": f"{i:05d}", **({"hcurncode": cur} if cur else {})})
        s.val(gl, "transamt", "text", amount, markings=FIN)
        s.val(gl, "jnldtldesc", "text", "Freight on PO", markings=FIN)
        s.val(gl, "jnldtlref", "text", "REF-4471", markings='["finance","pii"]')
        s.link(f"sv-gl{i}-a", "RelSageGlPjd.gl_account", gl, acct, "verified")
    for i, (unit, conv) in enumerate((("CSE", "24"), ("EA", "1"), ("PL", "n/a"))):
        u = obj(s, "ItemUnitOfMeasure", "gen.sage.ic_unit", f"sv-u{i}", {
            "item_number": "FP-CALM", "unit": unit, "conversion": conv})
        s.link(f"sv-u{i}-i", "ItemUnitOfMeasure.unit_of", u, fg, "verified")
    fp = obj(s, "RelSilverFinishedProducts", "gen.silver.finished_products", "sv-fp", {
        "code": "FG-CALM", "name": "Calm Serum 30 mL", "erp_code": "FP-CALM",
        "units_per_box": "12", "lead_time": "two weeks"})
    s.link("sv-fp-p", "RelSilverFinishedProducts.fm_record", fp, fg, "verified")
    s.conn.commit()
    return s


class SageViews(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating import ontology_tools as ot
        from operating.pg.migrate import MIGRATIONS_DIR
        from operating.tests import pg_store_mode
        cls.store = _store()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for name in ("0038_own_issued_documents.sql", "0040_people_excluded_objects.sql",
                         "0041_business_views.sql"):
                c.execute((MIGRATIONS_DIR / name).read_text())
        bv.build(cls.dsn, list(VIEWS), schema=ot.SchemaView.from_documents([tbv.DOMAIN]),
                 as_of=tbv.AS_OF)
        for attempt in range(5):
            try:
                sql_views.install(cls.dsn)
                break
            except psycopg.errors.InternalError:
                time.sleep(0.5 * (attempt + 1))
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute(f"GRANT {sql_views.ROLE} TO CURRENT_USER")

    @classmethod
    def tearDownClass(cls):
        for pool in list(sqlt._POOLS.values()):
            pool.close()
        sqlt._POOLS.clear()

    def setUp(self):
        sqlt._DOOR.clear()
        sqlt._GRANTS.clear()

    def rows(self, statement, actor=FULL):
        out = sqlt.SqlTool(tbv.BusinessViews.base(self)).call("plx.sql", {"sql": statement},
                                                               actor)
        self.assertNotIn("error", out, out)
        cols = out["columns"]
        return [dict(zip(cols, [v["untrusted_text"] if isinstance(v, dict) else v
                                for v in r["cells"]])) for r in out["rows"]]

    def test_every_sales_history_line_is_one_row_with_its_customer_item_and_currency(self):
        sql = ("SELECT document_number, customer, customer_code, item_code, quantity_sold, "
               "unit, sales, sales_currency, cost_of_sales, transaction_date, fiscal_period "
               "FROM sales_history WHERE item_code = 'FP-CALM'")
        got = self.rows(sql)
        self.assertEqual(len(got), N_LINES)                       # none lost, none doubled
        self.assertEqual(len({r["document_number"] for r in got}), N_LINES)
        # Sage stocking unit (CSE), never the merged Portal copy's ea
        self.assertEqual({r["unit"] for r in got}, {"CSE"})
        self.assertEqual({(r["customer"], r["customer_code"], str(r["transaction_date"]),
                           r["fiscal_period"]) for r in got},
                         {("Acme Ltd", "ACME", "2025-02-10", "02")})
        stated = [r for r in got if r["sales_currency"] is not None]
        self.assertEqual(len(stated), N_LINES - 1)
        self.assertEqual({(Decimal(str(r["sales"])), r["sales_currency"],
                           Decimal(str(r["cost_of_sales"]))) for r in stated},
                         {(Decimal("120.00"), "CAD", Decimal("45.50"))})
        (unstated,) = [r for r in got if r["sales_currency"] is None]
        self.assertIsNone(unstated["sales"])                      # no currency: no amount
        ops = self.rows(sql, OPS)                                 # the rows stay, money closes
        self.assertEqual(len(ops), N_LINES)
        self.assertTrue(all(r["sales"] is None and r["cost_of_sales"] is None for r in ops))
        self.assertTrue(all(Decimal(str(r["quantity_sold"])) == 12 for r in ops))
        self.assertEqual(self.rows("SELECT document_number FROM sales_history", NOBODY), [])

    def test_purchase_invoice_total_in_its_currency_and_closed_without_finance(self):
        sql = ("SELECT invoice_number, vendor, vendor_code, po_number, invoice_date, total, "
               "total_currency FROM purchase_invoices WHERE invoice_number = 'V-88812'")
        (full,) = self.rows(sql)
        self.assertEqual((full["vendor"], full["vendor_code"], full["po_number"],
                          str(full["invoice_date"]), full["total_currency"]),
                         ("Azelis", "AZELIS", "PO012345", "2025-11-03", "USD"))
        self.assertEqual(Decimal(str(full["total"])), Decimal("9876.54"))
        for r in self.rows(sql, OPS):
            self.assertIsNone(r["total"])

    def test_a_bom_component_reads_its_built_item_and_component(self):
        (row,) = self.rows("SELECT item_code, bom_number, bom_description, build_quantity, "
                           "component_code, quantity, unit, unit_cost, component_bom "
                           "FROM bom_components WHERE item_code = 'FP-CALM'")
        self.assertEqual((row["bom_number"], row["bom_description"], row["component_code"],
                          row["unit"], row["component_bom"]),
                         ("STD", "Standard build", "BK-BASE", "L", None))
        self.assertEqual((Decimal(str(row["build_quantity"])), Decimal(str(row["quantity"])),
                          Decimal(str(row["unit_cost"]))),
                         (Decimal(100), Decimal(3), Decimal("7.25")))

    def test_every_posted_ledger_line_is_one_row_with_its_account_and_home_currency(self):
        sql = ("SELECT entry_number, account, account_description, ledger, entry_type, "
               "posted_date, amount, amount_currency, description, reference, record_class "
               "FROM gl_postings WHERE account = '41900310001' ORDER BY entry_number")
        got = self.rows(sql)
        self.assertEqual(len(got), len(GL))                       # none lost, none doubled
        posted = dt.datetime.strptime(POSTED, "%Y%m%d").date()
        self.assertEqual({(r["account_description"], r["ledger"], str(r["posted_date"]),
                           r["record_class"]) for r in got},
                         {("Freight in", "AP", posted.isoformat(), "real")})
        self.assertEqual([(None if r["amount"] is None else Decimal(str(r["amount"])),
                           r["amount_currency"], r["entry_type"]) for r in got],
                         [(Decimal("1250.00"), "CAD", "IN"), (Decimal("-1250.00"), "CAD", "IN"),
                          (Decimal("300.00"), "CAD", "CL"), (None, None, "IN")])
        self.assertEqual(got[0]["description"], "Freight on PO")
        self.assertIsNone(got[0]["reference"])          # a pii-marked cell: this reader lacks it
        ops = self.rows(sql, OPS)                                 # the rows stay, money closes
        self.assertEqual(len(ops), len(GL))
        self.assertTrue(all(r["amount"] is None and r["description"] is None for r in ops))
        self.assertEqual(self.rows("SELECT entry_number FROM gl_postings", NOBODY), [])

    def test_the_ledger_measure_reads_the_ledger_view_through_the_door(self):
        """ledger_posted (C9: it read the generic records) is the gl_postings rows: the debit
        and credit net to zero, the closing line only when counted in, the line with no
        currency counted as unread, never as a number. Its statement (the pages' plumbing
        since 12-09, no longer a plx.sql argument) is read through the door as written."""
        from operating import measures
        tool = sqlt.SqlTool(tbv.BusinessViews.base(self))

        def figure(**kw):
            made, _entry = measures.statement("ledger_posted", days=30, **kw)
            out = tool.call("plx.sql", {"sql": made}, FULL)
            self.assertNotIn("error", out, out)
            cols = out["columns"]
            rows = [dict(zip(cols, [v["untrusted_text"] if isinstance(v, dict) else v
                                    for v in r["cells"]])) for r in out["rows"]]
            return {r["currency"]: r for r in rows}
        got = figure()
        self.assertEqual(Decimal(str(got["CAD"]["value"])), Decimal("0"))
        self.assertEqual(int(got["CAD"]["row_count"]), 2)
        self.assertEqual(int(got[None]["unread_cells"]), 1)
        closing = figure(parameters={"closing_entries": True})
        self.assertEqual(Decimal(str(closing["CAD"]["value"])), Decimal("300.00"))

    def test_a_unit_conversion_is_a_number_sage_states_or_none(self):
        got = {r["unit"]: r for r in self.rows(
            "SELECT unit, conversion, item_number, item_code, product_handle, record_class "
            "FROM unit_conversions WHERE item_number = 'FP-CALM'")}
        self.assertEqual(set(got), {"CSE", "EA", "PL"})
        self.assertEqual(Decimal(str(got["CSE"]["conversion"])), Decimal(24))
        self.assertEqual(Decimal(str(got["EA"]["conversion"])), Decimal(1))
        self.assertIsNone(got["PL"]["conversion"])               # no number: NULL, never 0
        (product,) = self.rows("SELECT handle FROM products WHERE item_code = 'FP-CALM'")
        self.assertEqual({(r["item_code"], r["product_handle"], r["record_class"])
                          for r in got.values()}, {("FP-CALM", product["handle"], "real")})

    def test_a_finished_product_carries_its_erp_code_and_pack(self):
        (row,) = self.rows("SELECT code, erp_code, units_per_box, min_inventory_unit, "
                           "lead_time_days, product_handle, record_class "
                           "FROM finished_products WHERE code = 'FG-CALM'")
        (product,) = self.rows("SELECT handle FROM products WHERE item_code = 'FP-CALM'")
        self.assertEqual((row["code"], row["erp_code"], row["min_inventory_unit"],
                          row["product_handle"], row["record_class"]),
                         ("FG-CALM", "FP-CALM", "EA", product["handle"], "real"))
        self.assertEqual(Decimal(str(row["units_per_box"])), Decimal(12))
        self.assertIsNone(row["lead_time_days"])                  # "two weeks": no number


if __name__ == "__main__":
    unittest.main()
