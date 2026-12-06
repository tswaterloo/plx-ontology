"""The step C business views (``operating.pg.business_views_inventory``): stock_history,
stock_monthly, lot_stock and item_stock_by_location, built on a scratch store and read
through ``plx.sql`` (the guarded views): one row per record across FileMaker's ledgers, the
Portal's lot moves and Sage's history (no row lost or doubled at N=60), the item, lot and
order read through the declared links, the signed on-hand effect as the source states it, a
month count of a supplier item resolved to its item, and the door: a finance-marked Sage
inventory value reads NULL for a reader without finance, a reader with no scope sees nothing."""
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
VIEWS = ("products", "stock_history", "stock_monthly", "lot_stock",
         "item_stock_by_location")
FIN = '["finance"]'
N_MOVES = 60   # cardinality probe: every move is one row


def _store():
    s = tbv.build()
    obj = tbv.obj
    glyc = obj(s, "Product", "portal.fm_raw_material", "iv-gly", {"name": "Glycerin 99",
                                                                   "code": "RM-GLY99"})
    cap = obj(s, "Product", "portal.fm_packaging", "iv-cap", {"name": "Overcap 24/410",
                                                               "code": "PK-CAP"})
    fg = obj(s, "Product", "portal.sage_ic_item", "iv-fg", {"name": "Calm Serum 30 mL",
                                                             "code": "FP-CALM"})
    batch = obj(s, "Batch", "portal.fm_batch", "iv-b1", {"batch_code": "BC-25038A"})
    raw, pack = "RelPublicInventoryItem", "RelPublicPackagingInventoryItem"
    for i in range(N_MOVES):   # Received +, Used -, Committed (moves no stock)
        kind, amounts = [("Received", {"amtonhand_c": "25", "amtreceived": "25"}),
                         ("Used-Remove from OnHand", {"amtonhand_c": "-4.5", "amtactual": "4.5"}),
                         ("Committed", {"amtcommitted": "4.5"})][i % 3]
        mv = obj(s, raw, "gen.public.inventory_item", f"iv-r{i}", {
            "datecreated": "2025-02-07", "type_u": kind, "idlab": "25153-7", "units": "kg",
            "auditcreator": "Laura", **amounts})
        s.link(f"iv-r{i}-m", f"{raw}.raw_material", mv, glyc, "verified")
        if kind != "Received":
            s.link(f"iv-r{i}-b", f"{raw}.batch", mv, batch, "verified")
    used = obj(s, pack, "gen.public.packaging_inventory_item", "iv-p1", {
        "datecreated": "2020-12-17", "type_c": "Used-Remove from OnHand", "amtonhand_c": "-1080",
        "amtactual": "1080"})
    s.link("iv-p1-m", f"{pack}.packaging", used, cap, "verified")

    lt, tx = "RelPublicAppInventoryLot", "RelPublicAppInventoryTransaction"
    lot = obj(s, lt, "gen.public.app_inventory_lot", "iv-lot", {
        "lot_number": "SAGE-12-FL1", "quantity_on_hand": "245", "quantity_available": "245",
        "quantity_reserved": "0", "uom": "ea", "status": "RELEASED",
        "updated_at": "2026-12-05T05:00:29.473"})
    s.link("iv-lot-p", f"{lt}.product", lot, fg, "verified")
    bin_ = obj(s, "RelPublicAppBinLocation", "gen.public.app_bin_location", "iv-bin",
               {"code": "D15-6"})
    s.link("iv-lot-b", f"{lt}.bin", lot, bin_, "verified")
    pick = obj(s, tx, "gen.public.app_inventory_transaction", "iv-tx", {
        "created_at": "2026-11-24T13:28:52.333", "transaction_type": "PICK", "quantity": "-12",
        "uom": "ea", "reference_type": "WM", "reference_id": "11806"})
    s.link("iv-tx-l", f"{tx}.lot", pick, lot, "verified")
    s.link("iv-tx-b", f"{tx}.bin", pick, bin_, "verified")

    hist = obj(s, "RelSageIcHist", "gen.sage.ic_hist", "iv-h1", {
        "transdate": "20250210", "transtype": "4", "app": "OE", "quantity": "-74",
        "unit": "EA        ", "docnum": "SHI00003446           "})
    s.val(hist, "homeextcst", "text", "-114.600", markings=FIN)
    s.link("iv-h1-i", "RelSageIcHist.item", hist, fg, "verified")
    loc = obj(s, "RelSageIcItemLocation", "gen.sage.ic_item_location", "iv-l1", {
        "location": "15    ", "qtyonhand": "25", "qtyonorder": "0", "lastrcptdt": "20260615",
        "lastshipdt": "0"})
    s.val(loc, "totalcost", "text", "517.500", markings=FIN)
    s.link("iv-l1-i", "RelSageIcItemLocation.item", loc, fg, "verified")

    item = obj(s, "SupplierItem", "portal.fm_raw_material_supplier", "iv-si", {
        "supplier_item_number": "2118"})
    s.link("iv-si-p", "SupplierItem.for_item", item, glyc, "verified")
    trade = obj(s, "RelPublicInventoryTrade", "gen.public.inventory_trade", "iv-t1", {
        "dateinventory": "2024-07-01", "amtonhand_c": "29.122", "amtexpired_c": "3.478",
        "status_c": "Available"})
    s.link("iv-t1-s", "RelPublicInventoryTrade.supplier_item", trade, item, "verified")
    return s


class InventoryViews(unittest.TestCase):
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

    def test_every_move_of_every_ledger_is_one_row_with_its_signed_effect(self):
        got = self.rows("SELECT ledger, movement, item_code, lot, on_hand_change, used, "
                        "committed, unit, order_reference, moved_date FROM stock_history "
                        "WHERE item_code = 'RM-GLY99'")
        self.assertEqual(len(got), N_MOVES)                      # none lost, none doubled
        by = {}
        for r in got:
            by.setdefault(r["movement"], []).append(r)
        self.assertEqual({k: len(v) for k, v in by.items()},
                         {"Received": 20, "Used-Remove from OnHand": 20, "Committed": 20})
        self.assertTrue(all(Decimal(str(r["on_hand_change"])) == 25 for r in by["Received"]))
        self.assertTrue(all(Decimal(str(r["on_hand_change"])) == Decimal("-4.5")
                            and Decimal(str(r["used"])) == Decimal("4.5")
                            and r["order_reference"] == "BC-25038A"
                            for r in by["Used-Remove from OnHand"]))
        # a commitment moves no stock: no on-hand effect is made up for it
        self.assertTrue(all(r["on_hand_change"] is None for r in by["Committed"]))
        self.assertEqual({(r["ledger"], r["lot"], r["unit"], str(r["moved_date"])) for r in got},
                         {("FileMaker raw materials", "25153-7", "kg", "2025-02-07")})
        net = sum(Decimal(str(r["on_hand_change"])) for r in got if r["on_hand_change"] is not None)
        self.assertEqual(net, Decimal(20 * 25) - Decimal("4.5") * 20)

    def test_portal_and_sage_moves_read_their_lot_item_and_document(self):
        got = {r["ledger"]: r for r in self.rows(
            "SELECT ledger, movement, item_code, lot, bin, on_hand_change, unit, "
            "order_reference, moved_date FROM stock_history WHERE item_code = 'FP-CALM'")}
        self.assertEqual(set(got), {"Portal lots", "Sage inventory history"})
        portal, sage = got["Portal lots"], got["Sage inventory history"]
        self.assertEqual((portal["movement"], portal["lot"], portal["bin"], portal["unit"],
                          portal["order_reference"], str(portal["moved_date"])),
                         ("PICK", "SAGE-12-FL1", "D15-6", "ea", "WM: 11806", "2026-11-24"))
        self.assertEqual(Decimal(str(portal["on_hand_change"])), -12)
        self.assertEqual((sage["movement"], sage["unit"], sage["order_reference"],
                          str(sage["moved_date"])), ("OE 4", "EA", "SHI00003446", "2025-02-10"))
        self.assertEqual(Decimal(str(sage["on_hand_change"])), -74)
        self.assertEqual(self.rows("SELECT ledger FROM stock_history", NOBODY), [])

    def test_a_supplier_items_month_count_is_its_items(self):
        (row,) = self.rows("SELECT month, item_code, per_supplier_item, on_hand, expired, "
                           "status FROM stock_monthly WHERE per_supplier_item")
        self.assertEqual((str(row["month"]), row["item_code"], row["status"]),
                         ("2024-07-01", "RM-GLY99", "Available"))
        self.assertEqual(Decimal(str(row["on_hand"])), Decimal("29.122"))

    def test_lot_and_location_stock_close_the_inventory_value_without_finance(self):
        (lot,) = self.rows("SELECT lot, item_code, bin, on_hand, unit, status, last_changed_date "
                           "FROM lot_stock WHERE lot = 'SAGE-12-FL1'")
        self.assertEqual((lot["item_code"], lot["bin"], lot["unit"], lot["status"],
                          str(lot["last_changed_date"])),
                         ("FP-CALM", "D15-6", "ea", "RELEASED", "2026-12-05"))
        sql = ("SELECT location, item_code, on_hand, total_cost, last_receipt_date, "
               "last_shipment_date FROM item_stock_by_location WHERE item_code = 'FP-CALM'")
        (full,) = self.rows(sql)
        self.assertEqual((full["location"], str(full["last_receipt_date"]),
                          full["last_shipment_date"]), ("15", "2026-06-15", None))
        self.assertEqual(Decimal(str(full["total_cost"])), Decimal("517.500"))
        (ops,) = self.rows(sql, OPS)                              # the row stays, the value closes
        self.assertIsNone(ops["total_cost"])
        self.assertEqual(Decimal(str(ops["on_hand"])), 25)


if __name__ == "__main__":
    unittest.main()
