"""12-02 pilot walk: an invoice's source page listed 26 'Linked to those' rows, 19 of them its own
Sage table rows named by the invoice's number ('IN1000180004 . Rel sage ar pjd'). A system's own
table row of the document a source was read into is a system link (folded, in business words);
the customer, the order, payments and the rest stay listed; identical rows are one."""
from __future__ import annotations

import unittest

from operator_api import page_parts as pp

SAGE = "SalesInvoice:portal.sage_oe_invoice_header:{\"invuniq\":\"1\"}"


def item(object_id, kind, display, how="linked", link="sales_invoice"):
    return {"object_id": object_id, "object_type": kind, "display": display, "how": how,
            "link_type": link}


class View:
    def __init__(self, records, truncated=False):
        self.records, self.truncated = records, truncated

    def cited_by(self, handle):
        return {"status": "read", "records": self.records, "truncated": self.truncated}


def listed(records):
    return pp.source_records(View(records), "api://sage.oe_invoice_header/1@v1").records


class SystemLinks(unittest.TestCase):
    def test_rows_of_the_same_document_in_other_tables_fold_and_business_records_stay(self):
        rows = [item(SAGE, "SalesInvoice", "IN1000180004", how="from", link=None),
                item("Customer:a", "Customer", "Stoney Creek YMCa", link="billed_to"),
                item("SalesOrder:a", "SalesOrder", "OR1000153830", link="bills"),
                *[item(f"RelSageArPjd:{i}", "RelSageArPjd", "IN1000180004",
                       link="RelSageArPjd.sales_invoice") for i in range(6)],
                item("RelSageArStobl:1", "RelSageArStobl", "IN1000180004",
                     link="RelSageArStobl.sales_invoice")]
        out = listed(rows)
        folded = [r for r in out if r.system_link]
        shown = [r for r in out if not r.system_link]
        self.assertEqual([r.record.label for r in shown],
                         ["IN1000180004", "Stoney Creek YMCa", "OR1000153830"])
        # identical rows are one, counting how many they stand for
        self.assertEqual(sorted((r.type_label, r.repeats) for r in folded),
                         [("AR posted transaction line", 6), ("AR statement document", 1)])
        # a system table's link kind never reads as its code; its business type does
        for r in folded:
            self.assertIsNone(r.link)
            self.assertNotIn("Rel", r.type_label)
        self.assertEqual(sum(r.repeats for r in folded), 7)

    def test_a_system_table_row_with_its_own_name_is_not_folded(self):
        out = listed([item(SAGE, "SalesInvoice", "IN1000180004", how="from", link=None),
                      item("RelSageArObp:1", "RelSageArObp", "Receipt 5512")])
        row = next(r for r in out if r.record.type == "RelSageArObp")
        self.assertFalse(row.system_link)
        self.assertEqual(row.type_label, "AR payment application")

    def test_a_business_record_carrying_the_documents_number_is_never_folded(self):
        """A shipment or credit note named by the same number is a different record."""
        out = listed([item(SAGE, "SalesInvoice", "IN1000180004", how="from", link=None),
                      item("Shipment:1", "Shipment", "IN1000180004", link="ships")])
        self.assertEqual([r.system_link for r in out], [False, False])

    def test_cardinality_no_record_is_lost(self):
        """1, 10 and 60 distinct records: every one is listed once (folded or not), and the
        repeats of identical ones add up to the records read."""
        for n in (1, 10, 60):
            rows = [item(SAGE, "SalesInvoice", "IN1", how="from", link=None)]
            rows += [item(f"RelSageArPjd:{i}", "RelSageArPjd", "IN1") for i in range(n)]
            rows += [item(f"Customer:{i}", "Customer", f"Customer {i}", link="billed_to")
                     for i in range(n)]
            out = listed(rows)
            self.assertEqual(sum(r.repeats for r in out), 1 + 2 * n, n)
            self.assertEqual(len([r for r in out if not r.system_link]), 1 + n, n)
            self.assertEqual(sum(r.repeats for r in out if r.system_link), n, n)

    def test_truncation_and_served_pass_through(self):
        got = pp.source_records(View([item(SAGE, "SalesInvoice", "IN1", how="from")], True), "h")
        self.assertTrue(got.truncated)
        self.assertTrue(got.served)


if __name__ == "__main__":
    unittest.main()
