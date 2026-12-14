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

    # batches whose formula the view cannot or may not name: the formula id no formulation
    # carries, none stated, one carried by two formulation records, one finance-marked
    shared = [obj(s, f, "gen.public.app_formulation", k, {"formula_code": code,
                                                         "external_id": "fm-form-4001"})
              for k, code in (("pq-f4a", "F-26-4001"), ("pq-f4b", "F-26-4011"))]
    obj(s, f, "gen.public.app_formulation", "pq-f5", {
        "formula_code": "F-26-4002", "external_id": "fm-form-4002"}, markings='["finance"]')
    for key, fm_id in (("pq-b2", "3817"), ("pq-b3", None), ("pq-b4", "4001"),
                       ("pq-b5", "4002"), ("pq-b6", " 3783 ")):
        code = "BC-261" + key[-1].zfill(2) + "A"
        batch = obj(s, "Batch", "portal.fm_batch", key, {"batch_code": code})
        if fm_id is not None:
            sheet = obj(s, "BatchSheet", "portal.fm_batch.sheet", key, {"formula_id": fm_id})
            s.link(f"{key}-sheet", "BatchSheet.sheet_of", sheet, batch, "verified")
    assert len(shared) == 2

    spec = obj(s, "RelPublicRawsupp", "gen.public.rawsupp", "pq-spec", {
        "ph": "5.0 - 7.0", "specificgravity": "1.26", "viscosity": "NaN",
        "part_number": "RS-GLY-01"})
    s.link("pq-spec-m", "RelPublicRawsupp.material", spec, glycerin, "verified")
    s.link("pq-spec-s", "RelPublicRawsupp.supplier", spec, supplier, "verified")
    # FileMaker's own formula records: 3783 is the one the Portal copies (v2: one version,
    # its FileMaker lines not read again); 3820 and 3821 no Portal record copies (versions of
    # their own, live 12-05: 405 of 3,725); 3821 is finance-marked
    fm, fl = "RelPublicFormula", "RelPublicFormulaItem"
    rd = obj(s, fm, "gen.public.formula", "pq-rd", {
        "id": "3783", "formulacode": "F-26-1167", "status": "Final", "sampleph": "6.2",
        "samplephcomm": "drifted to 6.0 in 24 h", "phsp": "NaN"})
    s.link("pq-rd-p", f"{fm}.bulk_product", rd, bulk, "verified")
    copied_line = obj(s, fl, "gen.public.formula_item", "pq-fi0", {"perctfinal_c": "0.125"})
    s.link("pq-fi0-f", f"{fl}.formula", copied_line, rd, "verified")
    s.link("pq-fi0-m", f"{fl}.material", copied_line, glycerin, "verified")
    semi = obj(s, "Product", "portal.fm_bulk_product", '{"id":78}', {"name": "Surfactant Premix",
                                                                     "code": "SB-0078"})
    own = obj(s, fm, "gen.public.formula", "pq-fm1", {
        "id": "3820", "formulacode": "F-26-1203", "formulaidno": "1398", "status": "Final",
        "sumpercen_c": "1", "audittimestampcreated": "2026-10-14T12:03:02Z",
        "sampleph": "5.8"})
    s.link("pq-fm1-p", f"{fm}.bulk_product", own, bulk, "verified")
    for key, link, material, share, step, phase in (
            ("pq-fi1", "material", glycerin, "0.125", "1", "A"),      # same as v2
            ("pq-fi2", "semi_bulk", semi, "0.8451", "2.0", "B")):     # a Bulk line
        line = obj(s, fl, "gen.public.formula_item", key, {
            "perctfinal_c": share, "perctentry": "0.5", "stepno": step,
            "phase": phase})   # the entered share is not the line's share
        s.link(f"{key}-f", f"{fl}.formula", line, own, "verified")
        s.link(f"{key}-m", f"{fl}.{link}", line, material, "verified")
    # a formula FileMaker states Final whose Portal copy states DRAFT, named final by the
    # bulk's FileMaker card (bulk_product.finalformula: Product.final_formula)
    obj(s, f, "gen.public.app_formulation", "pq-f6", {
        "formula_code": "F-26-1100", "status": "DRAFT", "external_id": "fm-form-3830"})
    final = obj(s, fm, "gen.public.formula", "pq-fm3", {
        "id": "3830", "formulacode": "F-26-1100", "status": "Final"})
    s.link("pq-fm3-final", "Product.final_formula", bulk, final, "verified")
    closed = obj(s, fm, "gen.public.formula", "pq-fm2", {
        "id": "3821", "formulacode": "F-26-1204", "status": "R&D"}, markings='["finance"]')
    s.link("pq-fm2-p", f"{fm}.bulk_product", closed, semi, "verified")
    for key, fm_id in (("pq-b7", "3820"), ("pq-b8", "3821")):
        code = "BC-263" + key[-1].zfill(2) + "A"
        batch = obj(s, "Batch", "portal.fm_batch", key, {"batch_code": code})
        sheet = obj(s, "BatchSheet", "portal.fm_batch.sheet", key, {"formula_id": fm_id})
        s.link(f"{key}-sheet", "BatchSheet.sheet_of", sheet, batch, "verified")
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
        # the two copies state different readings: none picked, both said as the copies
        # state them (the schema holds these readings as text; value_copies lists each)
        self.assertEqual((got[0]["qc_ph_24h"], got[0]["qc_specific_gravity_24h"]),
                         ("6.10 / 6.20", "1.02 / 1.05"))
        self.assertEqual(got[0]["qc_appearance_24h"], "Conform")       # only one copy states it
        self.assertIsNone(got[0]["qc_solids_24h"])                    # 'NaN' is no value
        self.assertEqual(got[0]["formula_id"], "3783")

    def test_batch_names_its_exact_formula_version_or_says_why_not(self):
        sql = ("SELECT batch_code, formula_id, formula_code, formula_handle, formula_link "
               "FROM batches WHERE batch_code LIKE 'BC-261%'")
        got = {r["batch_code"]: r for r in self.rows(sql)}
        self.assertEqual(len(got), 6, got)
        v2 = self.rows("SELECT handle FROM formulations WHERE formula_code = 'F-26-1167'")
        made = got["BC-26100A"]
        self.assertEqual((made["formula_code"], made["formula_handle"], made["formula_link"]),
                         ("F-26-1167", v2[0]["handle"], "linked"))
        # the page/Ask join is one equality on the handle, to the version's own lines
        lines = self.rows("SELECT i.material_code FROM batches b JOIN formulation_ingredients i "
                          "ON i.formulation_handle = b.formula_handle "
                          "WHERE b.batch_code = 'BC-26100A' ORDER BY 1")
        self.assertEqual([r["material_code"] for r in lines], ["RM-GLY", "RM-NACL"])
        for code, link in (("BC-26102A", "formula_not_found"), ("BC-26103A", "no_formula_id"),
                           ("BC-26104A", "ambiguous"), ("BC-26106A", "linked")):
            self.assertEqual(got[code]["formula_link"], link, got[code])
        for code in ("BC-26102A", "BC-26103A", "BC-26104A"):   # never one picked or guessed
            self.assertEqual((got[code]["formula_code"], got[code]["formula_handle"]),
                             (None, None), got[code])
        self.assertEqual(got["BC-26106A"]["formula_code"], "F-26-1167")
        self.assertEqual((got["BC-26105A"]["formula_code"], got["BC-26105A"]["formula_link"]),
                         ("F-26-4002", "linked"))
        # the finance-marked formulation closes its columns, never the batch, to ops
        ops = {r["batch_code"]: r for r in self.rows(sql, OPS)}
        self.assertEqual(set(ops), set(got))
        self.assertEqual((ops["BC-26105A"]["formula_code"], ops["BC-26105A"]["formula_handle"],
                          ops["BC-26105A"]["formula_link"]), (None, None, None))
        self.assertEqual(ops["BC-26100A"]["formula_code"], "F-26-1167")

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
            "FROM formulation_ingredients WHERE formula_code IN ('F-25-0039', 'F-26-1167')")}
        self.assertEqual(len(lines), 4)   # v2's FileMaker record's line is not read again
        gly = lines[("F-26-1167", "RM-GLY")]
        self.assertEqual((gly["change"], Decimal(str(gly["previous_percentage"]))),
                         ("changed", Decimal("10")))
        self.assertEqual(lines[("F-26-1167", "RM-NACL")]["change"], "added")
        self.assertEqual(lines[("F-25-0039", "RM-H2O")]["change"], "first")
        # the batches made to the new version (BC-26106A's sheet pads the id with spaces)
        made = self.rows("SELECT b.batch_code FROM batches b JOIN formulations f ON "
                         "f.handle = b.formula_handle WHERE f.formula_code = 'F-26-1167' "
                         "ORDER BY 1")
        self.assertEqual([r["batch_code"] for r in made], ["BC-26100A", "BC-26106A"])

    def test_a_filemaker_formula_no_portal_record_copies_is_a_version_of_its_own(self):
        got = self.rows("SELECT formula_code, source, status, version_number, fm_formula_id, "
                        "total_percentage, previous_formula_code, created_date, item_code, "
                        "handle FROM formulations WHERE fm_formula_id IN ('3783', '3820', "
                        "'3821') ORDER BY formula_code")
        self.assertEqual([(r["formula_code"], r["source"]) for r in got],
                         [("F-26-1167", "Portal"), ("F-26-1203", "FileMaker"),
                          ("F-26-1204", "FileMaker")])     # the copied one once, as the Portal's
        own = got[1]
        self.assertEqual((own["status"], own["version_number"], own["fm_formula_id"],
                          own["previous_formula_code"], str(own["created_date"]),
                          own["item_code"]),
                         ("Final", "1398", "3820", "F-26-1167", "2026-10-14", "DVS-9001"))
        self.assertEqual(Decimal(str(own["total_percentage"])), Decimal("100"))
        # its lines: FileMaker's fraction reads as a percentage; compared with v2 (Portal)
        lines = {r["material_code"]: r for r in self.rows(
            "SELECT material_code, material, percentage, phase, order_of_addition, "
            "previous_percentage, change FROM formulation_ingredients "
            "WHERE formulation_handle = '" + own["handle"] + "'")}
        self.assertEqual(set(lines), {"RM-GLY", "SB-0078"})
        gly, semi = lines["RM-GLY"], lines["SB-0078"]
        self.assertEqual((Decimal(str(gly["percentage"])), gly["change"]),
                         (Decimal("12.500"), "same"))
        self.assertEqual((Decimal(str(semi["percentage"])), semi["change"], semi["phase"],
                          int(semi["order_of_addition"]), semi["material"]),
                         (Decimal("84.5100"), "added", "B", 2, "Surfactant Premix"))
        # the batch made to it links (batches.formula_id is FileMaker's formula id)
        batch = self.rows("SELECT b.formula_code, b.formula_link, count(i.*) AS n FROM batches b "
                          "JOIN formulation_ingredients i ON i.formulation_handle = "
                          "b.formula_handle WHERE b.batch_code = 'BC-26307A' "
                          "GROUP BY 1, 2")
        self.assertEqual([(r["formula_code"], r["formula_link"], int(r["n"])) for r in batch],
                         [("F-26-1203", "linked", 2)])
        # the door: a finance-marked FileMaker formula is no row for ops, its batch stays
        # (its formula columns closed); a reader with no scope sees nothing
        full = self.rows("SELECT formula_code, formula_link FROM batches "
                         "WHERE batch_code = 'BC-26308A'")
        self.assertEqual(full, [{"formula_code": "F-26-1204", "formula_link": "linked"}])
        ops = self.rows("SELECT formula_code, formula_link FROM batches "
                        "WHERE batch_code = 'BC-26308A'", OPS)
        self.assertEqual(ops, [{"formula_code": None, "formula_link": None}])
        self.assertEqual(self.rows("SELECT formula_code FROM formulations "
                                   "WHERE fm_formula_id = '3821'", OPS), [])
        for view in ("formulations", "formulation_ingredients", "rd_samples"):
            self.assertEqual(self.rows(f"SELECT * FROM {view}", NOBODY), [], view)

    def test_a_formula_both_systems_hold_lists_what_each_states(self):
        """No copy outranks another (owner 12-08): FileMaker's own record of a formula the
        Portal copies is the row's other copy; their statuses differ, so the column shows
        both (owner 12-09) and value_copies lists each; the bulk's FileMaker card names its
        final formula."""
        import json
        got = {r["formula_code"]: r for r in self.rows(
            "SELECT formula_code, status, value_copies::text AS copies FROM formulations "
            "WHERE formula_code IN ('F-26-1100', 'F-26-1167')")}
        for code, portal, filemaker in (("F-26-1100", "DRAFT", "Final"),
                                        ("F-26-1167", "APPROVED", "Final")):
            self.assertEqual(got[code]["status"], f"{portal} / {filemaker}")   # none picked
            said = json.loads(got[code]["copies"])["status"]
            self.assertEqual(sorted((c["binding"], c["value"]) for c in said),
                             [("gen.public.app_formulation", portal),
                              ("gen.public.formula", filemaker)], code)
            self.assertTrue(all(c["handle"] and c["captured_at"] for c in said), said)
        bulk = self.rows("SELECT current_formula_code, fm_final_formula_code FROM products "
                         "WHERE item_code LIKE 'DVS-9001%'")
        self.assertEqual(bulk, [{"current_formula_code": "F-26-1203",
                                 "fm_final_formula_code": "F-26-1100"}])
        # the door: a reader with no scope reads neither
        self.assertEqual(self.rows("SELECT value_copies FROM formulations", NOBODY), [])

    def test_product_carries_its_formula_batches_and_specs(self):
        got = self.rows("SELECT item_code, current_formula_code, latest_formula_code, "
                        "formula_versions, batches_made, last_batch_code, ph_24h_min, "
                        "ph_24h_max FROM products WHERE item_code LIKE 'DVS-9001%'")
        self.assertEqual(len(got), 1, got)    # the minted Portal item is the FM product
        bulk = got[0]
        # FileMaker's own F-26-1203 (Final) is the newest approved version of either source
        self.assertEqual((bulk["current_formula_code"], bulk["latest_formula_code"],
                          int(bulk["formula_versions"])), ("F-26-1203", "F-26-1203", 4))
        self.assertEqual((int(bulk["batches_made"]), bulk["last_batch_code"]), (1, "BC-26100A"))
        # its one made batch's copies state different 24 h pH: no reading to range over
        self.assertEqual((bulk["ph_24h_min"], bulk["ph_24h_max"]), (None, None))
        gly = self.rows("SELECT spec_suppliers FROM products WHERE item_code = 'RM-GLY'")
        self.assertEqual([int(r["spec_suppliers"]) for r in gly], [1])

    def test_material_specs_and_rd_samples(self):
        spec = self.rows("SELECT material_code, supplier, part_number, ph_spec, "
                         "specific_gravity_spec, viscosity_spec FROM raw_material_specs WHERE "
                         "material_code = 'RM-GLY'")
        # the material-supplier record's own part number: with material and supplier, its key
        self.assertEqual(spec, [{"material_code": "RM-GLY", "supplier": "Univar",
                                 "part_number": "RS-GLY-01",
                                 "ph_spec": "5.0 - 7.0", "specific_gravity_spec": "1.26",
                                 "viscosity_spec": None}])
        rd = self.rows("SELECT item_code, formula_code, version_number, sample_ph, "
                       "sample_ph_comment, ph_spec FROM rd_samples WHERE item_code LIKE "
                       "'DVS-9001%' ORDER BY formula_code")
        # every FileMaker formula, the ones the Portal copies too (one R&D record each); the
        # formula's id number tells apart records FileMaker holds under one formula number
        self.assertEqual(rd, [{"item_code": "DVS-9001", "formula_code": "F-26-1167",
                               "version_number": None, "sample_ph": "6.2",
                               "sample_ph_comment": "drifted to 6.0 in 24 h", "ph_spec": None},
                              {"item_code": "DVS-9001", "formula_code": "F-26-1203",
                               "version_number": "1398", "sample_ph": "5.8",
                               "sample_ph_comment": None, "ph_spec": None}])


if __name__ == "__main__":
    unittest.main()
