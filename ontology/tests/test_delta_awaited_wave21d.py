"""Wave 21D ontology delta tests: Portal bogus awaited target ID normalization & skipping."""
from __future__ import annotations

import unittest

from ontology import delta


class PortalAwaitedKeyNormalizationTests(unittest.TestCase):
    def test_prefixed_int_fm_bulk_and_fp_ids_normalize_to_bare_keys(self) -> None:
        got_bulk = delta._key_target_ids(
            "Product", "portal.fm_bulk_product", "id", "fm-bulk-1607", "fm_bulk_product_id")
        self.assertEqual(got_bulk, {
            'Product:portal.fm_bulk_product:{"id":1607}',
            'Product:portal.fm_bulk_product:{"id":"1607"}',
        })
        self.assertNotIn('Product:portal.fm_bulk_product:{"id":"fm-bulk-1607"}', got_bulk)

        # Other FM product families never emit impossible fm_bulk_product targets
        self.assertEqual(
            delta._key_target_ids(
                "Product", "portal.fm_bulk_product", "id", "fm-raw-1607", "fm_bulk_product_id"),
            set(),
        )
        self.assertEqual(
            delta._key_target_ids(
                "Product", "portal.fm_bulk_product", "id", "fm-fp-626", "fm_bulk_product_id"),
            set(),
        )

        # fm-fp-<N> normalizes cleanly for portal.fm_finished_product
        got_fp = delta._key_target_ids(
            "Product", "portal.fm_finished_product", "id", "fm-fp-626", "fm_finished_product_id")
        self.assertEqual(got_fp, {
            'Product:portal.fm_finished_product:{"id":626}',
            'Product:portal.fm_finished_product:{"id":"626"}',
        })

    def test_synthetic_make_prefix_orduniq_is_skipped_while_bare_orduniq_stays(self) -> None:
        self.assertEqual(
            delta._key_target_ids(
                "SalesOrder", "portal.sage_oe_order_header", "orduniq",
                "MAKE:8032769", "sage_ord_uniq"),
            set(),
        )
        self.assertEqual(
            delta._key_target_ids(
                "SalesOrder", "portal.sage_oe_order_header", "orduniq",
                "make:8032769", "sage_ord_uniq"),
            set(),
        )
        # Bare numeric orduniq continues to emit normal integer/string key forms
        got_bare = delta._key_target_ids(
            "SalesOrder", "portal.sage_oe_order_header", "orduniq",
            "8032769", "sage_ord_uniq")
        self.assertEqual(got_bare, {
            'SalesOrder:portal.sage_oe_order_header:{"orduniq":8032769}',
            'SalesOrder:portal.sage_oe_order_header:{"orduniq":"8032769"}',
        })


if __name__ == "__main__":
    unittest.main()
