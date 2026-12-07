"""The step B2a business views (``operating.pg.business_views_operations``): projects,
selling prices, warehouse scans and bin stock, built on a scratch store and read through
``plx.sql`` (the guarded views): one row per record (no row lost or doubled), values from the
linked records, a lot or project linked to two things names none, and the door: a
finance-marked price reads NULL for a reader without finance, a reader with no scope sees
nothing."""
from __future__ import annotations

import time
import unittest
from decimal import Decimal

from operating import ontology_tools_sql as sqlt
from operating.pg import business_views as bv
from operating.pg import sql_views
from operating.tests import test_business_views as tbv
from operating.tests import test_ontology_tools_table as tab

FULL, OPS, NOBODY = tab.FULL, tab.OPS, tab.NOBODY
VIEWS = ("products", "customers", "projects", "selling_prices", "stock_movements",
         "bin_stock")
FIN = '["finance"]'
N_MOVES = 60   # cardinality probe: every scan is one row


def _store():
    s = tbv.build()
    obj = tbv.obj
    cust = obj(s, "Customer", "portal.fm_customer", "op-c", {"name": "Clarion Labs"})
    fp = obj(s, "Product", "portal.fm_finished_product", "op-fp", {"name": "Calm Serum 30 mL",
                                                                   "code": "FP-CALM"})
    glyc = obj(s, "Product", "portal.fm_raw_material", "op-gly", {"name": "Glycerin 99",
                                                                   "code": "RM-GLY99"})
    cap = obj(s, "Product", "portal.fm_packaging", "op-cap", {"name": "Overcap 24/410",
                                                               "code": "PK-CAP"})
    pr = "RelPublicProject"
    p1 = obj(s, pr, "gen.public.project", "op-p1", {
        "projectno": "PD-26-2026", "name": "Clarion Calm Serum", "status": "Project Development",
        "type": "Tech Transfer", "auditcreator": "Erin Lusk", "packtype": "PET bottles",
        "moq": "10000.0", "audittimestampcreated": "2026-02-09T15:10:55Z",
        "specph": "NaN"})
    s.val(p1, "targetprice", "text", "7.80", markings=FIN)
    s.link("op-p1-c", f"{pr}.customer", p1, cust, "verified")
    s.link("op-p1-fp", f"{pr}.finished_product", p1, fp, "verified")
    obj(s, pr, "gen.public.project", "op-p2", {"projectno": "PD-26-2027", "name": "No Link",
                                               "status": "Closed"})

    sp = "RelPublicAppProductSellingPrice"
    price = obj(s, sp, "gen.public.app_product_selling_price", "op-sp1", {
        "price_list_code": "DIST", "qty_unit": "CSE", "currency": "USD"})
    s.val(price, "unit_price", "text", "31.20", markings=FIN)
    s.link("op-sp1-p", f"{sp}.product", price, fp, "verified")

    bs, mv = "RelPublicWarehouseLocationProduct", "RelPublicWarehouseMovement"
    stock = obj(s, bs, "gen.public.warehouse_location_product", "op-bs1", {
        "idlab": "25153-7", "idloc": "C07-B01", "category": "Raw", "qty_c": "2",
        "uom": "EA", "locqty_c": "2 at C07-B01"})
    s.link("op-bs1-m", f"{bs}.raw_material", stock, glyc, "verified")
    both = obj(s, bs, "gen.public.warehouse_location_product", "op-bs2", {
        "idlab": "P-01865", "idloc": "B27-A02", "category": "Pack", "qty_c": "0"})
    s.link("op-bs2-a", f"{bs}.packaging", both, cap, "verified")
    s.link("op-bs2-b", f"{bs}.raw_material", both, glyc, "verified")   # two items: none
    for i in range(N_MOVES):
        kind, lab, qty = [("Put Away", "25153-7", "1.0"), ("Pick", "25153-7", "-1"),
                          ("Cycle Count", "P-01865", "3.0")][i % 3]
        values = {"typemove": kind, "idlab": lab, "idloc": "C07-B01", "qty": qty,
                  "category": "Raw" if lab[0].isdigit() else "Pack",
                  "audittimestampcreated": "2025-12-23T13:01:30Z", "auditcreator": "BetterForms"}
        if lab.startswith("P-"):
            values["itemname"] = "Overcap (scan text)"
        obj(s, mv, "gen.public.warehouse_movement", f"op-mv{i}", values)
    # conflicting bin-stock units on one lot: unit stays NULL (never one picked)
    obj(s, bs, "gen.public.warehouse_location_product", "op-bs-mix1", {
        "idlab": "MIX-LAB", "idloc": "A01-A01", "category": "Raw", "qty_c": "1", "uom": "KG"})
    obj(s, bs, "gen.public.warehouse_location_product", "op-bs-mix2", {
        "idlab": "MIX-LAB", "idloc": "A01-A02", "category": "Raw", "qty_c": "1", "uom": "EA"})
    obj(s, mv, "gen.public.warehouse_movement", "op-mv-mix", {
        "typemove": "Put Away", "idlab": "MIX-LAB", "idloc": "A01-A01", "qty": "1",
        "category": "Raw", "audittimestampcreated": "2025-12-23T13:01:30Z"})
    # marked bin-stock uom: closes only unit for OPS, keeping the movement row visible
    bs_fin = obj(s, bs, "gen.public.warehouse_location_product", "op-bs-fin", {
        "idlab": "FIN-LAB", "idloc": "A02-A01", "category": "Raw", "qty_c": "2"})
    s.val(bs_fin, "uom", "text", "kg", markings=FIN)
    obj(s, mv, "gen.public.warehouse_movement", "op-mv-fin", {
        "typemove": "Put Away", "idlab": "FIN-LAB", "idloc": "A02-A01", "qty": "2",
        "category": "Raw", "audittimestampcreated": "2025-12-23T13:01:30Z"})
    # own uom on movement overrides bin stock
    obj(s, mv, "gen.public.warehouse_movement", "op-mv-own", {
        "typemove": "Put Away", "idlab": "MIX-LAB", "idloc": "A01-A01", "qty": "5",
        "uom": "kg", "category": "Raw", "audittimestampcreated": "2025-12-23T13:01:30Z"})
    # conflicting bin-stock rows where one is FIN-marked: OPS gets unit=None with 'unit' withheld
    obj(s, bs, "gen.public.warehouse_location_product", "op-bs-mixfin1", {
        "idlab": "MIXFIN-LAB", "idloc": "A03-A01", "category": "Raw", "qty_c": "1", "uom": "KG"})
    bs_mf2 = obj(s, bs, "gen.public.warehouse_location_product", "op-bs-mixfin2", {
        "idlab": "MIXFIN-LAB", "idloc": "A03-A02", "category": "Raw", "qty_c": "1"})
    s.val(bs_mf2, "uom", "text", "EA", markings=FIN)
    obj(s, mv, "gen.public.warehouse_movement", "op-mv-mixfin", {
        "typemove": "Put Away", "idlab": "MIXFIN-LAB", "idloc": "A03-A01", "qty": "3",
        "category": "Raw", "audittimestampcreated": "2025-12-23T13:01:30Z"})
    return s


class OperationsViews(unittest.TestCase):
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

    def test_project_reads_its_customer_product_and_brief_and_closes_the_price(self):
        sql = ("SELECT project_number, name, stage, customer, customer_handle, created_by, "
               "pack_type, moq, target_price, spec_ph, created_date, finished_product_code "
               "FROM projects WHERE project_number LIKE 'PD-26-202%' ORDER BY project_number")
        got = self.rows(sql)
        self.assertEqual([r["project_number"] for r in got], ["PD-26-2026", "PD-26-2027"])
        p = got[0]
        self.assertEqual((p["stage"], p["customer"], p["created_by"], p["pack_type"],
                          p["finished_product_code"]),
                         ("Project Development", "Clarion Labs", "Erin Lusk", "PET bottles",
                          "FP-CALM"))
        self.assertEqual(Decimal(str(p["moq"])), Decimal("10000"))
        self.assertEqual(Decimal(str(p["target_price"])), Decimal("7.80"))
        self.assertIsNone(p["spec_ph"])                         # 'NaN' is no value
        self.assertEqual(str(p["created_date"]), "2026-02-09")
        cust = self.rows("SELECT handle FROM customers WHERE name = 'Clarion Labs'")
        self.assertEqual(p["customer_handle"], cust[0]["handle"])
        self.assertIsNone(got[1]["customer"])                    # no link: never guessed
        ops = self.rows(sql, OPS)
        self.assertEqual(len(ops), 2)   # the price closes its column, never the row
        self.assertIsNone(ops[0]["target_price"])                # finance column closed
        self.assertEqual(ops[0]["moq"], p["moq"])

    def test_selling_price_is_money_in_the_list_currency_and_finance_only(self):
        sql = ("SELECT product, item_code, price_list, pricing_unit, unit_price, "
               "unit_price_currency FROM selling_prices WHERE item_code = 'FP-CALM'")
        (row,) = self.rows(sql)
        self.assertEqual((row["product"], row["item_code"], row["price_list"],
                          row["pricing_unit"], row["unit_price_currency"]),
                         ("Calm Serum 30 mL", "FP-CALM", "DIST", "CSE", "USD"))
        self.assertEqual(Decimal(str(row["unit_price"])), Decimal("31.20"))
        (ops,) = self.rows(sql, OPS)
        self.assertIsNone(ops["unit_price"])
        self.assertEqual(ops["price_list"], "DIST")

    def test_every_scan_is_one_row_with_its_lot_item_and_cycle_counts(self):
        got = self.rows("SELECT move, lot, quantity, unit, item, item_code, move_date "
                        "FROM stock_movements WHERE lot IN ('25153-7', 'P-01865')")
        self.assertEqual(len(got), N_MOVES)                      # none lost, none doubled
        raw = [r for r in got if r["lot"] == "25153-7"]
        self.assertEqual({r["item_code"] for r in raw}, {"RM-GLY99"})
        self.assertEqual({r["unit"] for r in raw}, {"EA"})       # from lot's bin_stock uom
        picks = [r for r in raw if r["move"] == "Pick"]
        self.assertTrue(picks and all(Decimal(str(r["quantity"])) == -1 for r in picks))
        counts = [r for r in got if r["move"] == "Cycle Count"]
        self.assertEqual(len(counts), N_MOVES // 3)
        # the packaging lot two bin-stock items claim names neither: the scan's own text
        self.assertEqual({(r["item"], r["item_code"], r["unit"]) for r in counts},
                         {("Overcap (scan text)", None, None)})
        self.assertEqual(str(got[0]["move_date"]), "2025-12-23")
        self.assertEqual(self.rows("SELECT lot FROM stock_movements", NOBODY), [])

    def test_stock_movement_unit_conflict_override_and_column_door(self):
        mix = self.rows("SELECT quantity, unit FROM stock_movements WHERE lot = 'MIX-LAB' "
                        "ORDER BY quantity")
        self.assertEqual([(Decimal(str(r["quantity"])), r["unit"]) for r in mix],
                         [(Decimal("1"), None), (Decimal("5"), "KG")])
        (full,) = self.rows("SELECT quantity, unit FROM stock_movements WHERE lot = 'FIN-LAB'")
        self.assertEqual((Decimal(str(full["quantity"])), full["unit"]), (Decimal("2"), "KG"))
        (ops,) = self.rows("SELECT quantity, unit FROM stock_movements WHERE lot = 'FIN-LAB'", OPS)
        self.assertEqual(Decimal(str(ops["quantity"])), Decimal("2"))
        self.assertIsNone(ops["unit"])
        # conflicted lot with a FIN-marked bin row: OPS sees unit=None AND 'unit' in withheld
        (mixfin,) = self.rows(
            "SELECT quantity, unit, withheld FROM stock_movements WHERE lot = 'MIXFIN-LAB'", OPS)
        self.assertEqual(Decimal(str(mixfin["quantity"])), Decimal("3"))
        self.assertIsNone(mixfin["unit"])
        self.assertIn("unit", mixfin["withheld"])

    def test_bin_stock_names_one_item_or_none(self):
        got = {r["lot"]: r for r in self.rows(
            "SELECT bin, lot, item_code, quantity, unit, where_summary FROM bin_stock "
            "WHERE lot IN ('25153-7', 'P-01865')")}
        self.assertEqual(set(got), {"25153-7", "P-01865"})
        self.assertEqual((got["25153-7"]["bin"], got["25153-7"]["item_code"],
                          got["25153-7"]["unit"], got["25153-7"]["where_summary"]),
                         ("C07-B01", "RM-GLY99", "EA", "2 at C07-B01"))
        self.assertEqual(Decimal(str(got["25153-7"]["quantity"])), Decimal("2"))
        self.assertIsNone(got["P-01865"]["item_code"])
        self.assertEqual(self.rows("SELECT lot FROM bin_stock", NOBODY), [])


if __name__ == "__main__":
    unittest.main()
