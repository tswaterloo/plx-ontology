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
         "item_stock_by_location", "stock", "lots", "batches")
FIN = '["finance"]'
N_MOVES = 60   # cardinality probe: every move is one row


def _store():
    s = tbv.build()
    obj = tbv.obj
    glyc = obj(s, "Product", "portal.fm_raw_material", "iv-gly", {"name": "Glycerin 99",
                                                                   "code": "RM-GLY99",
                                                                   "uom": "kg"})
    cap = obj(s, "Product", "portal.fm_packaging", "iv-cap", {"name": "Overcap 24/410",
                                                               "code": "PK-CAP"})
    fg = obj(s, "Product", "portal.sage_ic_item", "iv-fg", {"name": "Calm Serum 30 mL",
                                                             "code": "FP-CALM", "uom": "EA"})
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
    ao = obj(s, "AssemblyOrder", "portal.fm_assembly_order", "iv-ao", {"code": "AO-IV1"})
    s.link("iv-p1-ao", f"{pack}.assembly_order", used, ao, "verified")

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
        "lastshipdt": "0", "stdcost": "0", "recentcost": "3.500", "qtycommit": "0"})
    s.val(loc, "totalcost", "text", "517.500", markings=FIN)
    s.link("iv-l1-i", "RelSageIcItemLocation.item", loc, fg, "verified")

    item = obj(s, "SupplierItem", "portal.fm_raw_material_supplier", "iv-si", {
        "supplier_item_number": "2118"})
    s.link("iv-si-p", "SupplierItem.for_item", item, glyc, "verified")
    s.link("iv-si-s", "SupplierItem.offered_by", item, "Supplier:portal.app_supplier:cro",
           "verified")
    trade = obj(s, "RelPublicInventoryTrade", "gen.public.inventory_trade", "iv-t1", {
        "dateinventory": "2024-07-01", "amtonhand_c": "29.122", "amtexpired_c": "3.478",
        "status_c": "Available"})
    s.link("iv-t1-s", "RelPublicInventoryTrade.supplier_item", trade, item, "verified")
    _stock_fixture(s, obj, glyc)
    return s


def _stock_fixture(s, obj, glyc):
    """The step C stock sources of the stock, lots and reconciliation tests: a Sage item with
    history in each and in case (24 each), one whose history unit has no conversion, a
    FileMaker count (the latest month speaks, negative as stated), Portal lots in one unit and
    in two, an item no source states (with a Business Central figure that is never read)."""
    hist, loc, unit = "RelSageIcHist", "RelSageIcItemLocation", "ItemUnitOfMeasure"
    for key, code, qty, rows in (("rec", "FP-RECON", "99", (("3", "EA"), ("4", "CSE"))),
                                 ("bad", "FP-BAD", "5", (("5", "BX"),))):
        item = obj(s, "Product", "portal.sage_ic_item", f"iv-{key}", {
            "name": f"Sage {key}", "code": code, "erp_code": code, "uom": "EA"})
        for i, (amount, u) in enumerate(rows):
            h = obj(s, hist, "gen.sage.ic_hist", f"iv-{key}-h{i}", {
                "transdate": "20261001", "transtype": "1", "app": "PO", "quantity": amount,
                "unit": u, "itemno": code, "location": "15"})
            s.link(f"iv-{key}-h{i}-i", f"{hist}.item", h, item, "verified")
        stock = obj(s, loc, "gen.sage.ic_item_location", f"iv-{key}-l", {
            "location": "15", "qtyonhand": qty, "audtdate": "20261101",
            "stdcost": "4.25" if key == "rec" else "0", "qtycommit": "2" if key == "rec" else "0"})
        s.link(f"iv-{key}-l-i", f"{loc}.item", stock, item, "verified")
    obj(s, unit, "portal.sage_ic_item_uom", "iv-u1", {"item_number": "FP-RECON", "unit": "CSE",
                                                      "conversion": "24"})
    raw_month = "RelPublicInventoryRaw"
    for key, day, amount in (("old", "2026-11-01", "50"), ("new", "2026-12-01", "-12.5")):
        m = obj(s, raw_month, "gen.public.inventory_raw", f"iv-fm-{key}", {
            "dateinventory": day, "amtonhand_c": amount})
        s.link(f"iv-fm-{key}-i", f"{raw_month}.raw_material", m, glyc, "verified")
    lt = "RelPublicAppInventoryLot"
    for key, name, lots in (("one", "Portal One", (("10", "kg"), ("5", "kg"))),
                            ("mix", "Portal Mix", (("10", "kg"), ("3", "l")))):
        item = obj(s, "Product", "portal.app_product", f"iv-pl-{key}", {
            "name": name, "code": f"PL-{key.upper()}", "uom": "kg"})
        for i, (amount, u) in enumerate(lots):
            lot = obj(s, lt, "gen.public.app_inventory_lot", f"iv-pl-{key}-{i}", {
                "lot_number": f"PL-{key}-{i}", "quantity_on_hand": amount, "uom": u,
                "updated_at": f"2026-12-0{i + 2}T05:00:00.000"})
            s.link(f"iv-pl-{key}-{i}-p", f"{lt}.product", lot, item, "verified")
    none = obj(s, "Product", "portal.app_product", "iv-none", {
        "name": "Nothing Stated", "code": "NS-1", "uom": "kg", "quantity_on_hand": "0"})
    s.conn.execute("UPDATE object_values SET unit = 'KG' WHERE object_id = ? AND "
                   "property = 'quantity_on_hand'", (none,))
    rl = obj(s, "ReceiptLine", "portal.sage_po_receipt_detail", "iv-rl", {"lab_id": "25153-7"})
    for key, qc, expiry in (("a", "Released", "2026-06-30"), ("b", "Finished", "2099-06-30"),
                            ("c", "Finished", "2027-01-01"), ("d", "Quarantine", "2027-01-01"),
                            ("e", "Released", "2035-01-01")):
        lot = obj(s, "Lot", "portal.fm_receipt_raw_material.lotnoqc", f"iv-lot-{key}", {
            "lot_number": f"LOT-{key.upper()}", "qc_status": qc, "expiry_date": expiry})
        s.link(f"iv-lot-{key}-i", "Lot.of_item", lot, glyc, "verified")
        if key in ("a", "c"):                       # the lab ID of the glycerin ledger's lines
            s.link(f"iv-lot-{key}-rl", "Lot.qc_decided_receipt_line", lot, rl, "verified")
    # a lot one of whose ledger lines the reader may not read (finance-marked): its remaining
    # quantity and the state derived from it close with that line
    marked = obj(s, "Product", "portal.fm_raw_material", "iv-mk", {"name": "Marked Ledger",
                                                                 "code": "RM-MK", "uom": "kg"})
    for i, amount in enumerate(("10", "-10")):
        mv = obj(s, "RelPublicInventoryItem", "gen.public.inventory_item", f"iv-mk-r{i}", {
            "datecreated": "2025-02-07", "idlab": "MK-1", "units": "kg", "amtonhand_c": amount,
            "type_u": "Received" if i == 0 else "Used-Remove from OnHand"},
            markings="[]" if i == 0 else FIN)       # the second line only is closed to OPS
        s.link(f"iv-mk-r{i}-m", "RelPublicInventoryItem.raw_material", mv, marked, "verified")
    rl_mk = obj(s, "ReceiptLine", "portal.sage_po_receipt_detail", "iv-rl-mk", {"lab_id": "MK-1"})
    lot_mk = obj(s, "Lot", "portal.fm_receipt_raw_material.lotnoqc", "iv-lot-m", {
        "lot_number": "LOT-M", "qc_status": "Released", "expiry_date": "2035-01-01"})
    s.link("iv-lot-m-i", "Lot.of_item", lot_mk, marked, "verified")
    s.link("iv-lot-m-rl", "Lot.qc_decided_receipt_line", lot_mk, rl_mk, "verified")
    # a Sage stock figure the reader may not read: its sign (status negative) closes with it
    neg = obj(s, "Product", "portal.sage_ic_item", "iv-neg", {
        "name": "Sage neg", "code": "FP-NEG", "erp_code": "FP-NEG", "uom": "EA"})
    neg_loc = obj(s, loc, "gen.sage.ic_item_location", "iv-neg-l", {"location": "15",
                                                                      "audtdate": "20261101"})
    s.val(neg_loc, "qtyonhand", "text", "-3", markings=FIN)
    s.link("iv-neg-l-i", f"{loc}.item", neg_loc, neg, "verified")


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

    def rows_sql(self, statement):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            return [tuple(r) for r in c.execute(statement).fetchall()]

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

    def test_a_move_names_its_batch_or_its_assembly_order_each_by_its_own_handle(self):
        used = self.rows("SELECT batch_handle, assembly_order_handle, order_reference FROM "
                         "stock_history WHERE item_code = 'RM-GLY99' AND "
                         "movement LIKE 'Used%'")
        (batch,) = self.rows("SELECT handle FROM batches WHERE batch_code = 'BC-25038A'")
        self.assertEqual({(r["batch_handle"], r["assembly_order_handle"], r["order_reference"])
                          for r in used}, {(batch["handle"], None, "BC-25038A")})
        (pack,) = self.rows("SELECT batch_handle, assembly_order_handle, order_reference FROM "
                            "stock_history WHERE item_code = 'PK-CAP'")
        self.assertIsNone(pack["batch_handle"])
        self.assertIsNotNone(pack["assembly_order_handle"])
        self.assertEqual(pack["order_reference"], "AO-IV1")
        others = self.rows("SELECT batch_handle, assembly_order_handle FROM stock_history "
                           "WHERE ledger IN ('Portal lots', 'Sage inventory history')")
        self.assertTrue(others)
        self.assertEqual({(r["batch_handle"], r["assembly_order_handle"]) for r in others},
                         {(None, None)})

    def test_every_ledgers_rows_name_their_system_never_gen(self):
        got = {r["ledger"]: r["source_systems"] for r in self.rows(
            "SELECT DISTINCT ledger, source_systems FROM stock_history")}
        self.assertEqual(got["Sage inventory history"], ["sage"])
        self.assertEqual(got["Portal lots"], ["portal"])
        self.assertEqual(got["FileMaker raw materials"], ["portal"])   # the Portal's public schema
        for view in ("stock_monthly", "lot_stock", "stock_history"):
            self.assertEqual(self.rows(f"SELECT 1 AS x FROM {view} WHERE "
                                       "source_systems LIKE '%gen%'"), [], view)

    def test_a_location_states_its_costs_in_sages_currency_and_keeps_its_stated_zeros(self):
        (calm,) = self.rows("SELECT standard_unit_cost, standard_unit_cost_currency, "
                            "recent_unit_cost, recent_unit_cost_currency, total_cost_currency, "
                            "committed, cost_currency_basis FROM item_stock_by_location WHERE item_code = 'FP-CALM'")
        # a stated 0 is kept (owner 12-09, a1867b7c62: never blanked by rule); the reader
        # judges a 0 standard cost, nothing hides it
        self.assertEqual(Decimal(str(calm["standard_unit_cost"])), Decimal("0"))
        self.assertEqual(Decimal(str(calm["recent_unit_cost"])), Decimal("3.5"))
        self.assertEqual((calm["recent_unit_cost_currency"], calm["total_cost_currency"]),
                         ("CAD", "CAD"))
        self.assertEqual(calm["cost_currency_basis"], "inferred_home_currency")
        self.assertEqual(Decimal(str(calm["committed"])), Decimal("0"))   # stated 0, kept
        (rec,) = self.rows("SELECT standard_unit_cost, standard_unit_cost_currency, committed "
                           "FROM item_stock_by_location WHERE item_code = 'FP-RECON'")
        self.assertEqual((Decimal(str(rec["standard_unit_cost"])),
                          rec["standard_unit_cost_currency"], Decimal(str(rec["committed"]))),
                         (Decimal("4.25"), "CAD", 2))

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
                           "unit, status, supplier, supplier_handle, supplier_item_number "
                           "FROM stock_monthly WHERE per_supplier_item AND item_code <> "
                           "'RM-BASE'")   # the base fixture's own
        self.assertEqual((str(row["month"]), row["item_code"], row["unit"], row["status"]),
                         ("2024-07-01", "RM-GLY99", "KG", "Available"))
        self.assertEqual(Decimal(str(row["on_hand"])), Decimal("29.122"))
        # the supplier item it counts and its supplier: the key a whole-item count has not
        self.assertEqual(row["supplier_item_number"], "2118")
        # its copies' names differ: none picked, every one shown
        self.assertEqual(row["supplier"], "Croda Canada / CRODA")
        self.assertTrue(row["supplier_handle"])
        whole = self.rows("SELECT supplier, supplier_handle, supplier_item_number FROM "
                          "stock_monthly WHERE NOT per_supplier_item")
        self.assertTrue(whole)
        self.assertEqual({tuple(r.values()) for r in whole}, {(None, None, None)})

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

    def stock(self, code):
        (row,) = self.rows("SELECT on_hand, on_hand_unit, stock_source, as_of, status, "
                           f"status_reason FROM stock WHERE item_code = '{code}'")
        return row

    def test_stock_is_the_source_of_records_figure_with_its_own_day_and_unit(self):
        sage = self.stock("FP-RECON")
        self.assertEqual((Decimal(str(sage["on_hand"])), sage["on_hand_unit"],
                          sage["stock_source"], str(sage["as_of"]), sage["status"]),
                         (99, "EA", "sage", "2026-11-01", "stated"))   # Sage's day, not the build's
        calm = self.stock("FP-CALM")                       # 25 in Sage; the Portal lot's 245 loses
        self.assertEqual((Decimal(str(calm["on_hand"])), calm["stock_source"]), (25, "sage"))
        pl = self.stock("PL-ONE")                          # the Portal's lots, one unit: added
        self.assertEqual((Decimal(str(pl["on_hand"])), pl["on_hand_unit"], pl["stock_source"],
                          str(pl["as_of"])), (15, "KG", "portal", "2026-12-03"))

    def test_a_negative_count_is_kept_and_flagged_and_the_latest_month_speaks(self):
        fm = self.stock("RM-GLY99")
        self.assertEqual((Decimal(str(fm["on_hand"])), fm["on_hand_unit"], fm["stock_source"],
                          str(fm["as_of"]), fm["status"], fm["status_reason"]),
                         (Decimal("-12.5"), "KG", "filemaker", "2026-12-01", "negative",
                          "negative_as_stated"))

    def test_no_source_states_is_null_never_zero_and_units_are_never_mixed(self):
        none = self.stock("NS-1")           # BC's 0 on the item card is not stock
        self.assertEqual((none["on_hand"], none["on_hand_unit"], none["stock_source"],
                          none["as_of"], none["status"], none["status_reason"]),
                         (None, None, None, None, "not_stated", "no_source_states_stock"))
        mix = self.stock("PL-MIX")
        self.assertEqual((mix["on_hand"], mix["status"], mix["status_reason"]),
                         (None, "mixed_units", "units_differ"))
        self.assertEqual(mix["on_hand_unit"], "mixed: KG, L")
        (prod,) = self.rows("SELECT on_hand, on_hand_unit FROM products WHERE item_code = 'NS-1'")
        self.assertIsNone(prod["on_hand"])        # the item page and the stock view agree

    def test_sage_history_restated_in_the_stocking_unit_reconciles_to_on_hand(self):
        got = self.rows("SELECT item_code, unit, stock_unit, on_hand_change, "
                        "on_hand_change_stock_unit FROM stock_history WHERE "
                        "ledger = 'Sage inventory history' AND item_code IN ('FP-RECON', 'FP-BAD')")
        by = {(r["item_code"], r["unit"]): r for r in got}
        self.assertEqual(Decimal(str(by[("FP-RECON", "CSE")]["on_hand_change_stock_unit"])), 96)
        self.assertEqual(by[("FP-RECON", "CSE")]["stock_unit"], "EA")
        total = sum(Decimal(str(r["on_hand_change_stock_unit"])) for r in got
                    if r["item_code"] == "FP-RECON")
        self.assertEqual(total, Decimal(str(self.stock("FP-RECON")["on_hand"])))
        self.assertIsNone(by[("FP-BAD", "BX")]["on_hand_change_stock_unit"])   # no conversion

    def test_the_reconcile_check_counts_the_items_that_do_not_by_cause(self):
        from operating import numbers_checks as checks
        found = dict(self.rows_sql(checks.STOCK_RECONCILE_SQL))
        self.assertGreaterEqual(found.get("unit_not_convertible", 0), 1)   # FP-BAD
        self.assertGreaterEqual(found.get("reconciles", 0), 1)      # FP-RECON

    def test_a_lot_has_one_state_from_qc_expiry_and_what_is_left(self):
        got = {r["lot_number"]: r for r in self.rows(
            "SELECT lot_number, qc_status, on_hold, status, status_reason, remaining_quantity, "
            "remaining_unit, expiry_date FROM lots")}
        a, b, c = got["LOT-A"], got["LOT-B"], got["LOT-C"]
        # released by QC with the ledger's 20 x 25 - 20 x 4.5 left; the stored state does not
        # judge the expiry (it is past: read below as expired at read time, never fixed at build)
        self.assertEqual((a["qc_status"], a["status"], Decimal(str(a["remaining_quantity"])),
                          a["remaining_unit"]), ("Released", "released", 410, "KG"))
        # a 2099 expiry is no expiry; QC's finished stands; no ledger states the lot
        self.assertEqual((b["status"], b["expiry_date"], b["status_reason"], b["remaining_quantity"],
                          b["on_hold"]), ("consumed", None, "expiry_placeholder", None, None))
        self.assertEqual((c["status"], c["status_reason"]), ("consumed", "finished_quantity_remains"))
        self.assertEqual((got["LOT-D"]["status"], got["LOT-D"]["on_hold"]), ("on_hold", True))
        self.assertEqual((got["LOT-E"]["status"], got["LOT-E"]["remaining_quantity"]),
                         ("released", None))

    def test_expiry_is_judged_when_the_lot_is_read_by_the_one_statement_every_reader_uses(self):
        from operating import record_lists as rl
        got = dict(self.rows_sql(f"SELECT lot_number, {rl.LOT_STATE_SQL} FROM biz.lots"))
        self.assertEqual((got["LOT-A"], got["LOT-E"]), ("expired", "released"))   # 2026-06 / 2035
        self.assertEqual((got["LOT-B"], got["LOT-D"]), ("consumed", "on_hold"))   # QC and ledger first
        stored = dict(self.rows_sql("SELECT lot_number, status FROM biz.lots"))
        self.assertEqual(stored["LOT-A"], "released")      # what a rebuild before its expiry stored
        found = self.rows_sql("SELECT lot_number FROM biz.lots WHERE "
                              f"{rl.shown_sql('lots', 'status')} = 'expired'")
        self.assertIn(("LOT-A",), found)                   # the status filter finds LOT-A
        self.assertNotIn(("LOT-E",), found)

    def test_a_reader_without_the_ledger_or_the_stock_cell_gets_the_state_withheld(self):
        sql = ("SELECT status, status_reason, remaining_quantity, remaining_unit FROM lots "
               "WHERE lot_number = 'LOT-M'")
        (full,) = self.rows(sql)                           # the ledger nets to 0: nothing remains
        self.assertEqual((full["status"], Decimal(str(full["remaining_quantity"]))),
                         ("consumed", 0))
        (ops,) = self.rows(sql, OPS)                       # ... not "consumed" for one who may not
        self.assertEqual((ops["status"], ops["status_reason"], ops["remaining_quantity"],
                          ops["remaining_unit"]), (None, None, None, None))
        sql = "SELECT on_hand, status, status_reason FROM stock WHERE item_code = 'FP-NEG'"
        (full,) = self.rows(sql)
        self.assertEqual((Decimal(str(full["on_hand"])), full["status"]), (-3, "negative"))
        (ops,) = self.rows(sql, OPS)                       # the sign of a figure is the figure
        self.assertEqual((ops["on_hand"], ops["status"], ops["status_reason"]),
                         (None, None, None))


if __name__ == "__main__":
    unittest.main()
