"""The production and QC business views (``operating.pg.business_views_production``) and the
batch sheet columns of ``batches``, built on a scratch store and read through ``plx.sql``
(the guarded views): one row per record, values from the linked records, the previous
formulation version's percentages, ``NaN`` text as no value, and the door: a row read from
a record the reader may not see is not shown, a reader with no scope sees nothing."""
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
VIEWS = ("products", "suppliers", "batches", "batch_materials", "formulations",
         "formulation_ingredients", "raw_material_specs", "rd_samples")


def _store():
    s = tbv.build()
    obj = tbv.obj
    # the FileMaker bulk product and the Portal item the Portal's migration minted for it
    # (id fm-bulk-77): one product; batch records name the minted item
    bulk = obj(s, "Product", "portal.fm_bulk_product", '{"id":77}', {"name": "Body Wash Base",
                                                                     "code": "DVS-9001"})
    minted_key = '{"id":"fm-bulk-77"}'
    minted = f"Product:portal.app_product:{minted_key}"
    s.obj(minted, "api:portal.app_product", tbv._api("portal.app_product", minted_key),
          "gold_native_staging")   # the Portal's own staging copy, as the live one is
    s.val(minted, "name", "text", "Body Wash Base")
    s.val(minted, "code", "text", "DVS-9001-77")
    glycerin = obj(s, "Product", "portal.app_product", "pq-gly", {"name": "Glycerin",
                                                                  "code": "RM-GLY"})
    water = obj(s, "Product", "portal.app_product", "pq-h2o", {"name": "Water", "code": "RM-H2O"})
    salt = obj(s, "Product", "portal.app_product", "pq-salt", {"name": "Salt", "code": "RM-NACL"})
    supplier = obj(s, "Supplier", "portal.fm_supplier", "pq-sup", {"name": "Univar"})
    item = obj(s, "SupplierItem", "portal.fm_raw_material_supplier", "pq-si", {})
    s.link("pq-si-sup", "SupplierItem.offered_by", item, supplier, "verified")

    # one batch held twice (FileMaker and the Portal's copy), each row with its sheet whose
    # readings differ: the sheet columns come from the copy the batch's other QC columns do
    fm = obj(s, "Batch", "portal.fm_batch", "pq-b1", {"batch_code": "BC-26100A",
                                                      "qc_ph_24h": "6.10"})
    app = obj(s, "Batch", "portal.app_batch_record", "pq-b1", {"batch_code": "BC-26100A",
                                                               "qc_ph_24h": "6.20",
                                                               "realized_date": "2026-10-02"})
    s.link("pq-b1-same", "Batch.same_record_as", app, fm, "verified")
    s.link("pq-b1-makes", "Batch.makes_bulk", app, minted, "verified")
    fm_sheet = obj(s, "BatchSheet", "portal.fm_batch.sheet", "pq-b1", {
        "qc_specific_gravity_24h": "1.02", "qc_appearance_24h": "Conform",
        "qc_solids_24h": "NaN", "formula_id": "3783"})
    app_sheet = obj(s, "BatchSheet", "portal.app_batch_record.sheet", "pq-b1", {
        "qc_specific_gravity_24h": "1.05"})
    s.link("pq-b1-sheet-fm", "BatchSheet.sheet_of", fm_sheet, fm, "verified")
    s.link("pq-b1-sheet-app", "BatchSheet.sheet_of", app_sheet, app, "verified")

    # material lines: one weighed from a received lab-ID lot, one whose lab id names no lot,
    # one from a lot only finance may read (the line is then not shown to others)
    lot = obj(s, "RelPublicInventoryLabTest", "gen.public.inventory_lab_test", "pq-lot", {
        "idlab": "26090-1", "lotno": "SUP-LOT-77", "status_c": "Available",
        "expdate_c": "2027-09-30"})
    s.link("pq-lot-si", "RelPublicInventoryLabTest.supplier_item", lot, item, "verified")
    fin_lot = obj(s, "RelPublicInventoryLabTest", "gen.public.inventory_lab_test", "pq-lot-f", {
        "idlab": "26091-1", "lotno": "FIN-LOT"}, markings='["finance"]')
    m = "RelPublicAppBatchRecordMaterial"
    for key, material, planned, actual, lab, lab_lot in (
            ("pq-m1", glycerin, "210.00", "212.50", "26090-1", lot),
            ("pq-m2", water, "720.00", "720.00", "N/A", None),
            ("pq-m3", salt, "5.00", "5.00", "26091-1", fin_lot)):
        line = obj(s, m, "gen.public.app_batch_record_material", key, {
            "qty_theoretical": planned, "qty_actual": actual, "lab_id": lab})
        s.link(f"{key}-b", f"{m}.batch", line, app, "verified")
        s.link(f"{key}-p", f"{m}.material", line, material, "verified")
        if lab_lot:
            s.link(f"{key}-l", f"{m}.lab_lot", line, lab_lot, "verified")

    # two versions of the bulk's formula: v2 raises glycerin, drops water, adds salt
    f, i = "RelPublicAppFormulation", "RelPublicAppFormulationIngredient"
    v1 = obj(s, f, "gen.public.app_formulation", "pq-f1", {
        "formula_code": "F-25-0039", "name": "NaN", "status": "OBSOLETE",
        "external_id": "fm-form-2512"})
    v2 = obj(s, f, "gen.public.app_formulation", "pq-f2", {
        "formula_code": "F-26-1167", "name": "Body Wash", "status": "APPROVED",
        "external_id": "fm-form-3783", "total_percentage": "100"})
    # the Portal's line-less DRAFT copy of v1 (code F-25-0039-2512): compared with nothing
    copy = obj(s, f, "gen.public.app_formulation", "pq-f1c", {
        "formula_code": "F-25-0039-2512", "status": "DRAFT"})
    for v in (v1, v2, copy):
        s.link(f"{v}-bulk", f"{f}.bulk_product", v, bulk, "verified")
    for key, version, material, pct, phase in (
            ("pq-i1", v1, glycerin, "10", "A"), ("pq-i2", v1, water, "90", "A"),
            ("pq-i3", v2, glycerin, "12.5", "A"), ("pq-i4", v2, salt, "87.5", "B")):
        line = obj(s, i, "gen.public.app_formulation_ingredient", key, {
            "percentage": pct, "phase": phase, "order_of_addition": "1", "is_active": "true"})
        s.link(f"{key}-f", f"{i}.formulation", line, version, "verified")
        s.link(f"{key}-m", f"{i}.material", line, material, "verified")

    spec = obj(s, "RelPublicRawsupp", "gen.public.rawsupp", "pq-spec", {
        "ph": "5.0 - 7.0", "specificgravity": "1.26", "viscosity": "NaN"})
    s.link("pq-spec-m", "RelPublicRawsupp.material", spec, glycerin, "verified")
    s.link("pq-spec-s", "RelPublicRawsupp.supplier", spec, supplier, "verified")
    rd = obj(s, "RelPublicBulkFormula", "gen.public.bulk_formula", "pq-rd", {
        "formulacode": "F-26-1167", "sampleph": "6.2", "samplephcomm": "drifted to 6.0 in 24 h",
        "phsp": "NaN"})
    s.link("pq-rd-p", "RelPublicBulkFormula.bulk_product", rd, bulk, "verified")
    return s


class ProductionViews(unittest.TestCase):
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

    def test_batch_sheet_joins_batches_as_one_truth(self):
        got = self.rows("SELECT batch_code, qc_ph_24h, qc_specific_gravity_24h, "
                        "qc_appearance_24h, qc_solids_24h, formula_id FROM batches "
                        "WHERE batch_code = 'BC-26100A'")
        self.assertEqual(len(got), 1, got)
        self.assertIn((got[0]["qc_ph_24h"], got[0]["qc_specific_gravity_24h"]),
                      {("6.10", "1.02"), ("6.20", "1.05")})            # one copy, never mixed
        self.assertEqual(got[0]["qc_appearance_24h"], "Conform")       # only one copy states it
        self.assertIsNone(got[0]["qc_solids_24h"])                    # 'NaN' is no value
        self.assertEqual(got[0]["formula_id"], "3783")

    def test_batch_materials_carry_lot_supplier_and_variance_and_obey_the_door(self):
        full = {r["lab_id"]: r for r in self.rows(
            "SELECT batch_code, material_code, planned_quantity, actual_quantity, variance, "
            "lab_id, lab_lot_found, supplier_lot, lab_lot_expiry, supplier, batch_handle "
            "FROM batch_materials WHERE batch_code = 'BC-26100A'")}
        self.assertEqual(set(full), {"26090-1", "N/A", "26091-1"})
        used = full["26090-1"]
        self.assertEqual((used["batch_code"], used["material_code"], used["supplier_lot"],
                          used["supplier"]), ("BC-26100A", "RM-GLY", "SUP-LOT-77", "Univar"))
        self.assertEqual(Decimal(str(used["variance"])), Decimal("2.50"))
        self.assertEqual(str(used["lab_lot_expiry"]), "2027-09-30")
        self.assertTrue(used["lab_lot_found"])
        self.assertIsNotNone(used["batch_handle"])
        self.assertFalse(full["N/A"]["lab_lot_found"])
        self.assertIsNone(full["N/A"]["supplier_lot"])
        # a reader without finance does not see the line read from the finance-marked lot
        ops = {r["lab_id"] for r in self.rows("SELECT lab_id FROM batch_materials WHERE "
                                              "batch_code = 'BC-26100A'", OPS)}
        self.assertEqual(ops, {"26090-1", "N/A"})
        self.assertEqual(self.rows("SELECT lab_id FROM batch_materials", NOBODY), [])

    def test_formulation_versions_compare_to_the_previous_version(self):
        versions = {r["formula_code"]: r for r in self.rows(
            "SELECT formula_code, name, item_code, previous_formula_code, fm_formula_id "
            "FROM formulations WHERE item_code LIKE 'DVS-9001%'")}
        self.assertEqual(versions["F-26-1167"]["previous_formula_code"], "F-25-0039")
        self.assertIsNone(versions["F-25-0039"]["previous_formula_code"])
        self.assertIsNone(versions["F-25-0039-2512"]["previous_formula_code"])
        self.assertIsNone(versions["F-25-0039"]["name"])               # 'NaN' is no value
        self.assertEqual(versions["F-26-1167"]["fm_formula_id"], "3783")
        self.assertEqual(versions["F-26-1167"]["item_code"], "DVS-9001")
        lines = {(r["formula_code"], r["material_code"]): r for r in self.rows(
            "SELECT formula_code, material_code, percentage, previous_percentage, change "
            "FROM formulation_ingredients WHERE formula_code <> 'F-20-0001'")}
        self.assertEqual(len(lines), 4)
        gly = lines[("F-26-1167", "RM-GLY")]
        self.assertEqual((gly["change"], Decimal(str(gly["previous_percentage"]))),
                         ("changed", Decimal("10")))
        self.assertEqual(lines[("F-26-1167", "RM-NACL")]["change"], "added")
        self.assertEqual(lines[("F-25-0039", "RM-H2O")]["change"], "first")
        # the batch made to the new version: batches.formula_id = formulations.fm_formula_id
        made = self.rows("SELECT b.batch_code FROM batches b JOIN formulations f ON "
                         "f.fm_formula_id = b.formula_id WHERE f.formula_code = 'F-26-1167'")
        self.assertEqual([r["batch_code"] for r in made], ["BC-26100A"])

    def test_product_carries_its_formula_batches_and_specs(self):
        got = self.rows("SELECT item_code, current_formula_code, latest_formula_code, "
                        "formula_versions, batches_made, last_batch_code, ph_24h_min, "
                        "ph_24h_max FROM products WHERE item_code LIKE 'DVS-9001%'")
        self.assertEqual(len(got), 1, got)    # the minted Portal item is the FM product
        bulk = got[0]
        self.assertEqual((bulk["current_formula_code"], bulk["latest_formula_code"],
                          int(bulk["formula_versions"])), ("F-26-1167", "F-26-1167", 3))
        self.assertEqual((int(bulk["batches_made"]), bulk["last_batch_code"]), (1, "BC-26100A"))
        self.assertEqual(Decimal(str(bulk["ph_24h_min"])), Decimal(str(bulk["ph_24h_max"])))
        gly = self.rows("SELECT spec_suppliers FROM products WHERE item_code = 'RM-GLY'")
        self.assertEqual([int(r["spec_suppliers"]) for r in gly], [1])

    def test_material_specs_and_rd_samples(self):
        spec = self.rows("SELECT material_code, supplier, ph_spec, specific_gravity_spec, "
                         "viscosity_spec FROM raw_material_specs WHERE material_code = 'RM-GLY'")
        self.assertEqual(spec, [{"material_code": "RM-GLY", "supplier": "Univar",
                                 "ph_spec": "5.0 - 7.0", "specific_gravity_spec": "1.26",
                                 "viscosity_spec": None}])
        rd = self.rows("SELECT item_code, formula_code, sample_ph, sample_ph_comment, ph_spec "
                       "FROM rd_samples WHERE item_code LIKE 'DVS-9001%'")
        self.assertEqual(rd, [{"item_code": "DVS-9001", "formula_code": "F-26-1167",
                               "sample_ph": "6.2", "sample_ph_comment": "drifted to 6.0 in 24 h",
                               "ph_spec": None}])


if __name__ == "__main__":
    unittest.main()
