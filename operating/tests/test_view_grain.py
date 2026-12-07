"""Contract C1, the census's grains (2026-12-07): each view declares the key its source numbers
a record by (stock_monthly per supplier item, selling_prices per currency and pricing unit,
raw_material_specs per part number, a FileMaker formula by its id number), a key part whose
NULL is a value of the key is declared so, and rows the source holds twice are declared with
the evidence and counted, never collapsed. Evidence: isolated-fixture."""
from __future__ import annotations

import importlib
import pkgutil
import unittest

import operating.pg as pg_pkg
from operating.pg import business_views as bv
from operating.pg import business_views_contract as contract


def _views() -> dict:
    for m in pkgutil.iter_modules(pg_pkg.__path__):
        if m.name.startswith("business_views"):
            importlib.import_module(f"operating.pg.{m.name}")
    return bv.VIEWS


class TheCensusGrainsAreTheSourcesKeys(unittest.TestCase):
    def test_each_view_declares_the_key_its_source_numbers_a_record_by(self):
        views = _views()
        want = {
            "stock_monthly": ("month", "category", "product_handle", "supplier_handle",
                              "supplier_item_number"),
            "selling_prices": ("item_code", "price_list", "pricing_unit",
                               "unit_price_currency"),
            "raw_material_specs": ("material_handle", "supplier_handle", "part_number"),
            "rd_samples": ("formula_code", "version_number"),
            "formulations": ("formula_code", "version_number"),
            "bin_stock": ("bin", "lot"),
            "assembly_orders": ("order_number",)}
        self.assertEqual({n: views[n].grain for n in want}, want)
        self.assertEqual(contract.grain_nullable("stock_monthly", want["stock_monthly"]),
                         ("supplier_handle", "supplier_item_number"))
        self.assertEqual(contract.grain_nullable("rd_samples", want["rd_samples"]),
                         ("version_number",))
        self.assertEqual(contract.grain_nullable("selling_prices", want["selling_prices"]), ())
        for name in ("bin_stock", "selling_prices", "assembly_orders", "stock_monthly"):
            self.assertIn(name, contract.SOURCE_DUPLICATES)
        self.assertIn("23", contract.SOURCE_DUPLICATES["selling_prices"])
        self.assertIn("conflict", contract.SOURCE_DUPLICATES["selling_prices"])

    def test_declarations_name_registered_views_and_their_own_grain_parts(self):
        views = _views()
        for name, parts in contract.GRAIN_NULLABLE.items():
            self.assertIn(name, views)
            for part, why in parts.items():
                self.assertIn(part, views[name].grain, (name, part))
                self.assertGreaterEqual(len(why), 30, (name, part))
        for name, why in contract.SOURCE_DUPLICATES.items():
            self.assertIn(name, views)
            self.assertGreaterEqual(len(why), 60, name)

    def test_a_reading_carries_the_declared_duplicates_and_counts_them(self):
        got = contract.grain_reading(10, 0, 8, 2, 4, declared="the source holds two")
        self.assertEqual(got["top_values"]["source_duplicates"], "the source holds two")
        self.assertEqual((got["top_values"]["duplicate_rows"], got["top_share"]), (4, 0.4))
        self.assertNotIn("source_duplicates", contract.grain_reading(1, 0, 1, 0, 0)["top_values"])


class ANullablePartOnARealTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from operating.tests import test_view_contract as tvc
        tvc.ContractOnTheFixture.setUpClass.__func__(cls)

    def test_a_nullable_parts_null_is_a_value_and_a_required_parts_is_missing(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS biz.grain_probe")
            c.execute("CREATE TABLE biz.grain_probe (m text, p text, s text)")
            try:
                c.execute("INSERT INTO biz.grain_probe VALUES ('1', 'a', NULL), "
                          "('1', 'a', NULL), ('1', 'a', 'x'), ('1', 'b', NULL), (NULL, 'c', NULL)")
                grain = ("m", "p", "s")
                got = c.execute(contract.grain_sql("biz", "grain_probe", grain, ("s",))).fetchone()
                # rows, missing a required part, keys, keys held twice, rows holding them
                self.assertEqual(tuple(got), (5, 1, 3, 1, 2))
                strict = c.execute(contract.grain_sql("biz", "grain_probe", grain)).fetchone()
                self.assertEqual(tuple(strict), (5, 4, 1, 0, 0))
            finally:
                c.execute("DROP TABLE biz.grain_probe")

    def test_a_whole_items_month_count_misses_no_key_part(self):
        import psycopg
        from operating.pg import column_health as ch
        grain = bv.VIEWS["stock_monthly"].grain
        with psycopg.connect(self.dsn, autocommit=True) as c:
            ch.measure(c, "biz", ["stock_monthly"], [], grains={"stock_monthly": grain})
            (r,) = [x for x in ch.read(c, "biz", "stock_monthly") if x["kind"] == "grain"]
            whole, missing = c.execute(
                "SELECT count(*) FILTER (WHERE NOT per_supplier_item AND supplier_handle IS NULL "
                "AND supplier_item_number IS NULL AND month IS NOT NULL AND category IS NOT NULL "
                "AND product_handle IS NOT NULL), count(*) FILTER (WHERE month IS NULL OR "
                "category IS NULL OR product_handle IS NULL) FROM biz.stock_monthly").fetchone()
        self.assertGreater(whole, 0)     # keyed, though it names no supplier
        self.assertEqual(r["top_values"]["null_key_rows"], missing)
        self.assertEqual(r["top_values"]["source_duplicates"],
                         contract.SOURCE_DUPLICATES["stock_monthly"])


if __name__ == "__main__":
    unittest.main()
