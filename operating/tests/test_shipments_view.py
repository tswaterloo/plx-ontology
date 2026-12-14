"""Tests for typed biz.shipments view (PLAN-P2-A5 / PLAN-A18) and Weekly Review
door-guarded shipment on-time reporting."""
from __future__ import annotations

import unittest

from operating.pg import business_views as bv
from operating.pg import business_views_code as bvc


class ShipmentsViewContract(unittest.TestCase):
    def test_shipments_view_is_registered_with_expected_columns(self):
        self.assertIn("shipments", bv.VIEWS)
        v = bv.VIEWS["shipments"]
        cols = {c.name for c in v.cols}
        for need in ("shipment_number", "ship_date", "order_number", "order_date",
                     "required_date", "required_date_note", "on_time", "days_late",
                     "customer", "customer_chain", "pilot", "order_handle", "customer_handle"):
            self.assertIn(need, cols)
        self.assertFalse(v.covers)
        self.assertIn("Shipment", v.reads)
        self.assertIn("SalesOrder", v.reads)

    def test_comms_view_fingerprints_unchanged(self):
        expected_comms = {
            "attachments": "v1:f90e714104cff1349974311017864",
            "emails": "v1:0377181db363657b46ceacffc0b3e",
            "meeting_transcripts": "v1:d51aabf2d8f791a3231cfe6181708",
            "meetings": "v1:832642c23e15e38416345a2961744",
            "sharepoint_files": "v1:18a697266bb7d64bc596b6c1484da",
            "teams_messages": "v1:4ec2ecc2fea2d6ac01553c3ad5561",
        }
        for name, fp in expected_comms.items():
            self.assertEqual(bvc.fingerprint(bv.VIEWS[name]), fp, name)


if __name__ == "__main__":
    unittest.main()
