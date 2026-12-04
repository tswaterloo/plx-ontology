"""Wave 32B regression tests: Whole-Ontology Bucket C Linking & View Projections.

Covers all 3 pillars on 100% synthetic fixtures against real Postgres scratch DB + Door v2:
- Pillar 1: receipt_lines, freight_bills, batches, lots, purchase_order_lines,
  supplier_invoices, receivable_documents, quotes
- Pillar 2: certificates_of_analysis 7 Door-v2 column-scoped *_handle projections
  (including transitive intermediate-hop markings & parent email rec_marks)
- Pillar 3: attachments parent-email inheritance (_compose + incremental refresh) &
  sharepoint_files fail-closed ACL record-party derivation (finance, doc_marks,
  plx:full-reader, plx:owner, col_class-masked party, 0-row fast path).
"""
from __future__ import annotations

import datetime as dt
import unittest
from unittest import mock

from ontology.types import Actor
from operating import ontology_tools as ot
from operating.pg import access_classes as ac
from operating.pg import business_comms as bc
from operating.pg import business_views as bv
from operating.pg import business_views_links as bvl
from operating.pg import sql_views
from operating.tests import test_business_views as tbv
from operating.tests import test_chain_views_extra as tcve
from operating.tests import test_ontology_tools_table as tab

FULL, OPS, NOBODY = tab.FULL, tab.OPS, tab.NOBODY
# Reader who holds api:*, bc:*, mail:*, but NOT 'finance' markings
MAIL_OPS = Actor("plx", frozenset({"mail_ops"}))
MAIL_OPS_POLICY = ot.ReadPolicy(
    tenant="plx",
    audiences={
        "api:*": {"ops", "mail_ops", "full"},
        "bc:*": {"mail_ops", "full"},
        "mail:*": {"mail_ops", "full"},
    },
    markings={"finance": {"full"}},
)
AS_OF = dt.date(2026, 12, 4)


def _build_wave32b_store():
    """Extend standard business_views fixture with synthetic Bucket C scenarios across all 3 pillars."""
    s = tbv.build()
    obj = tbv.obj
    doc = tcve._doc_obj

    # Core entities: Supplier, Customer, Products, PO, POL, SO, SOL, Invoice, Shipment
    sup = obj(s, "Supplier", "portal.app_supplier", "w32b-sup", {
        "name": "Apex Chemical Supplies Inc.", "code": "V-APEX",
    })
    cust = obj(s, "Customer", "portal.app_customer", "w32b-cust", {
        "name": "Nordic Care Brands Ltd.", "code": "C-NORD",
    })
    prod_sage = obj(s, "Product", "portal.app_product", "w32b-prod-sage", {
        "name": "Synthetic Emulsifier 50", "code": "RM-EM50", "erp_code": "RM-EM50",
    })
    prod_bulk = obj(s, "Product", "portal.app_product", "w32b-prod-bulk", {
        "name": "Bulk Lotion Base W32", "code": "BK-W32",
    })
    obj(s, "Product", "portal.app_product", "w32b-prod-code", {
        "name": "Code-Fallback Resin", "code": "RM-CF99",
    })

    po_main = obj(s, "PurchaseOrder", "portal.app_purchase_order", "w32b-po1", {
        "po_number": "PO4686", "sage_po_number": "PO4686", "order_date": "2026-10-01",
    })
    s.link("w32b-po1-sup", "PurchaseOrder.ordered_from", po_main, sup, "verified")
    pol_main = obj(s, "PurchaseOrderLine", "portal.app_purchase_order_line", "w32b-pol1", {
        "item_code": "RM-EM50", "description": "Emulsifier drum",
        "ordered_quantity": "100", "unit_price": "12.00", "line_total": "1200.00",
    })
    s.link("w32b-pol1-po", "PurchaseOrderLine.line_of", pol_main, po_main, "verified")
    # Lead-tier item link on POL that already has item_code populated
    s.link("w32b-pol1-item", "PurchaseOrderLine.for_item", pol_main, prod_sage, "lead")

    # Finance-marked PO for Door-v2 column ACL tests
    po_fin = obj(s, "PurchaseOrder", "portal.app_purchase_order", "w32b-po-fin", {
        "po_number": "PO-FIN-9001", "order_date": "2026-10-02",
    }, markings='["finance"]')
    s.link("w32b-pofin-sup", "PurchaseOrder.ordered_from", po_fin, sup, "verified")

    # Placeholder PO/SO records (N/A, NONE, STOCK, 2025) that MUST be rejected by require_digit/bare-year guard
    obj(s, "PurchaseOrder", "portal.app_purchase_order", "w32b-po-placeholder", {
        "po_number": "STOCK", "sage_po_number": "2025", "order_date": "2026-10-01",
    })
    obj(s, "SalesOrder", "portal.sage_oe_order_header", "w32b-so-placeholder", {
        "order_number": "NONE", "customer_po": "STOCK", "order_date": "2026-10-01",
    })
    obj(s, "SalesOrder", "portal.sage_oe_order_header", "w32b-so-year", {
        "order_number": "2025", "customer_po": "N/A", "order_date": "2026-10-01",
    })

    so_main = obj(s, "SalesOrder", "portal.sage_oe_order_header", "w32b-so1", {
        "order_number": "OR9000150975", "sage_order_number": "OR9000150975",
        "customer_po": "CPO-NORD-881", "order_date": "2026-10-05",
    })
    s.link("w32b-so1-cust", "SalesOrder.ordered_by", so_main, cust, "verified")
    sol_main = obj(s, "SalesOrderLine", "portal.app_sales_order_line", "w32b-sol1", {
        "description": "Lotion 500ml", "ordered_quantity": "50",
    })
    s.link("w32b-sol1-so", "SalesOrderLine.line_of", sol_main, so_main, "verified")

    so_second = obj(s, "SalesOrder", "portal.sage_oe_order_header", "w32b-so2", {
        "order_number": "OR9000150869", "sage_order_number": "OR9000150869",
        "customer_po": "CPO-NORD-882", "order_date": "2026-10-06",
    })
    s.link("w32b-so2-cust", "SalesOrder.ordered_by", so_second, cust, "verified")

    # Finance-marked SalesOrder for batches.order_handles Door-v2 masking test
    so_fin = obj(s, "SalesOrder", "portal.sage_oe_order_header", "w32b-so-fin", {
        "order_number": "OR9000199999", "customer_po": "CPO-FIN-999", "order_date": "2026-10-07",
    }, markings='["finance"]')
    s.link("w32b-sofin-cust", "SalesOrder.ordered_by", so_fin, cust, "verified")

    si_main = obj(s, "SalesInvoice", "portal.sage_oe_invoice_header", "w32b-si1", {
        "invoice_number": "INV-W32B-01", "invoice_date": "2026-10-10",
        "total_amount": "500.00", "currency": "CAD",
    })
    s.link("w32b-si1-cust", "SalesInvoice.billed_to", si_main, cust, "verified")
    s.link("w32b-si1-so", "SalesInvoice.bills", si_main, so_main, "verified")

    ship_main = obj(s, "Shipment", "portal.sage_oe_shipment_header", "w32b-ship1", {
        "shipment_number": "SHP-W32B-01", "ship_date": "2026-10-09",
    })
    s.link("w32b-ship1-cust", "Shipment.shipped_to", ship_main, cust, "verified")
    s.link("w32b-ship1-so", "Shipment.ships", ship_main, so_main, "verified")

    # 1. Receipt + ReceiptLine (Sage lead item link, FM lead receipt link, 2-hop receives_line -> POL -> PO)
    rcp_fm = obj(s, "Receipt", "portal.fm_receipt", "w32b-rcp-fm", {
        "sage_receipt_number": "RCP-W32B-1", "received_date": "2026-10-11",
    })
    rl_fm = obj(s, "ReceiptLine", "portal.fm_receipt_raw", "w32b-rl-fm", {
        "received_quantity": "100", "supplier_lot_number": "LOT-W32B-01", "lab_id": "26284-1",
    })
    s.link("w32b-rl-rcp-lead", "ReceiptLine.line_of", rl_fm, rcp_fm, "lead")
    s.link("w32b-rl-item-lead", "ReceiptLine.for_item", rl_fm, prod_sage, "lead")
    s.link("w32b-rl-pol", "ReceiptLine.receives_line", rl_fm, pol_main, "verified")

    # Finance-marked EMPTY Receipt (no cells!) linked to an unmarked ReceiptLine (P0-2 test)
    rcp_empty_fin = "Receipt:portal.fm_receipt:w32b-rcp-empty-fin"
    s.obj(rcp_empty_fin, "api:portal.fm_receipt", "api://portal.fm_receipt/w32b-rcp-empty-fin@1",
          "fm_bronze", markings='["finance"]')
    rl_empty_fin = obj(s, "ReceiptLine", "portal.fm_receipt_raw", "w32b-rl-empty-fin", {
        "received_quantity": "5", "lab_id": "26284-FIN",
    })
    s.link("w32b-rl-rcp-efin", "ReceiptLine.line_of", rl_empty_fin, rcp_empty_fin, "verified")

    # 4. Lot linked to rl_fm -> gets receipt_line_handle + transitive po_handle
    lot_main = obj(s, "Lot", "portal.fm_raw_lot", "w32b-lot1", {
        "lot_number": "LOT-W32B-01", "qc_status": "Released",
    })
    s.link("w32b-lot-item", "Lot.of_item", lot_main, prod_sage, "verified")
    s.link("w32b-lot-rl", "Lot.qc_decided_receipt_line", lot_main, rl_fm, "verified")

    # Marked intermediate Lot -> unmarked ReceiptLine -> unmarked PO (P0-3 transitive Door-v2 test)
    rl_via_fin_lot = obj(s, "ReceiptLine", "portal.fm_receipt_raw", "w32b-rl-finlot", {
        "received_quantity": "20", "lab_id": "26284-2",
    })
    s.link("w32b-rl-finlot-item", "ReceiptLine.for_item", rl_via_fin_lot, prod_sage, "verified")
    s.link("w32b-rl-finlot-pol", "ReceiptLine.receives_line", rl_via_fin_lot, pol_main, "verified")
    lot_fin = obj(s, "Lot", "portal.fm_raw_lot", "w32b-lot-fin", {
        "lot_number": "LOT-FIN-777", "qc_status": "Released",
    }, markings='["finance"]')
    s.link("w32b-lotfin-rl", "Lot.qc_decided_receipt_line", lot_fin, rl_via_fin_lot, "verified")

    # 2. FreightBills: lead graph links, finance PO graph link (P0-2), token fallback, ambiguity (P1-1), placeholder (P1-2)
    doc(s, "FreightBill", "graph_mail.freight_bills", "w32b-fb-lead",
        "mail:ops", "graph-mail://ops/fb-lead@1", {
            "invoice_number": "FB-W32B-LEAD", "carrier": "Test Carrier",
            "document_date": "2026-10-12", "tier": "lead",
        })
    s.link("w32b-fb-po-lead", "FreightBill.for_purchase_order",
           "FreightBill:graph_mail.freight_bills:w32b-fb-lead", po_main, "lead")
    s.link("w32b-fb-so-lead", "FreightBill.for_sales_order",
           "FreightBill:graph_mail.freight_bills:w32b-fb-lead", so_main, "lead")

    # FreightBill with its own po_reference AND graph link to finance-marked PO (P0-2 masking test)
    fb_fin_po = doc(s, "FreightBill", "graph_mail.freight_bills", "w32b-fb-finpo",
                    "mail:ops", "graph-mail://ops/fb-finpo@1", {
                        "invoice_number": "FB-W32B-FINPO", "carrier": "Test Carrier",
                        "po_reference": "REF-OWN-1", "document_date": "2026-10-12", "tier": "lead",
                    })
    s.link("w32b-fb-pofin-link", "FreightBill.for_purchase_order", fb_fin_po, po_fin, "lead")

    doc(s, "FreightBill", "graph_mail.freight_bills", "w32b-fb-tok-so",
        "mail:ops", "graph-mail://ops/fb-tok-so@1", {
            "invoice_number": "FB-W32B-TOK-SO", "carrier": "Test Carrier",
            "po_reference": "OR9000150869/PET20250825-", "document_date": "2026-10-12", "tier": "lead",
        })
    doc(s, "FreightBill", "graph_mail.freight_bills", "w32b-fb-tok-po",
        "mail:ops", "graph-mail://ops/fb-tok-po@1", {
            "invoice_number": "FB-W32B-TOK-PO", "carrier": "Test Carrier",
            "po_reference": "PO#4686-2", "document_date": "2026-10-12", "tier": "lead",
        })
    # Multi-order / multi-PO ambiguity (P1-1): MUST leave both handles NULL!
    doc(s, "FreightBill", "graph_mail.freight_bills", "w32b-fb-ambig",
        "mail:ops", "graph-mail://ops/fb-ambig@1", {
            "invoice_number": "FB-W32B-AMBIG", "carrier": "Test Carrier",
            "po_reference": "OR9000150975 / OR9000150869 / PO4686 / PO-FIN-9001",
            "document_date": "2026-10-12", "tier": "lead",
        })
    # Placeholders & bare year (P1-2): MUST leave both handles NULL!
    doc(s, "FreightBill", "graph_mail.freight_bills", "w32b-fb-placeholder",
        "mail:ops", "graph-mail://ops/fb-placeholder@1", {
            "invoice_number": "FB-W32B-PLACEHOLDER", "carrier": "Test Carrier",
            "po_reference": "STOCK / NONE / N/A / 2025",
            "document_date": "2026-10-12", "tier": "lead",
        })

    # 3. Batches: twin product_handle + item_code fallback + order_handles (including finance SO Door-v2 test)
    b_graph = obj(s, "Batch", "portal.app_batch_record", "w32b-b1", {
        "batch_code": "BC-W32B-1", "lot_number": "LOT-BATCH-W32B",
        "status": "Realized", "quality_status": "Released",
        "order_list": "OR9000150869",
    })
    b_twin = obj(s, "Batch", "portal.fm_batch", "w32b-b1-fm", {
        "batch_code": "BC-W32B-1", "lot_number": "LOT-BATCH-W32B",
    })
    s.link("w32b-b1-twin", "Batch.same_record_as", b_graph, b_twin, "verified")
    s.link("w32b-b1-prod", "Batch.makes_bulk", b_twin, prod_bulk, "verified")
    alloc = obj(s, "BatchAllocation", "portal.app_batch_allocation", "w32b-alloc1", {
        "allocated_quantity": "25",
    })
    s.link("w32b-alloc-b", "BatchAllocation.allocates", alloc, b_graph, "verified")
    s.link("w32b-alloc-sol", "BatchAllocation.for_order_line", alloc, sol_main, "verified")

    obj(s, "Batch", "portal.app_batch_record", "w32b-b2-code", {
        "batch_code": "BC-W32B-2", "item_code": "RM-CF99", "po_number": "CPO-NORD-881",
    })
    # Batch linked to finance-marked SO (P2 Door-v2 masking test)
    b_fin_so = obj(s, "Batch", "portal.app_batch_record", "w32b-b3-finso", {
        "batch_code": "BC-W32B-3", "item_code": "RM-CF99",
    })
    s.link("w32b-b3-sofin", "Batch.for_sales_order", b_fin_so, so_fin, "verified")

    # 6. SupplierInvoices: RelSageApOpenDocument.purchase_order + exact po_number fallback + finance PO ACL check
    ap_vend = obj(s, "RelSageApVendor", "portal.sage_ap_vendor", "w32b-apv1", {
        "vendname": "Apex Chemical Supplies Inc.", "vendorid": "V-APEX",
    })
    s.link("w32b-apv-sup", "RelSageApVendor.portal_supplier", ap_vend, sup, "verified")
    ap_graph = obj(s, "RelSageApOpenDocument", "portal.sage_ap_open", "w32b-ap1", {
        "idinvc": "AP-W32B-1", "idvend": "V-APEX", "txttrxtype": "1",
        "dateinvc": "2026-10-15", "dateinvcdu": "2026-11-14",
        "amtinvctc": "1200.00", "amtduetc": "0.00", "codecurn": "CAD", "swpaid": "1",
    })
    s.link("w32b-ap1-v", "RelSageApOpenDocument.vendor", ap_graph, ap_vend, "verified")
    s.link("w32b-ap1-po", "RelSageApOpenDocument.purchase_order", ap_graph, po_main, "verified")

    ap_exact = obj(s, "RelSageApOpenDocument", "portal.sage_ap_open", "w32b-ap2", {
        "idinvc": "AP-W32B-2", "idvend": "V-APEX", "txttrxtype": "1",
        "dateinvc": "2026-10-16", "dateinvcdu": "2026-11-15",
        "amtinvctc": "300.00", "amtduetc": "300.00", "codecurn": "CAD", "swpaid": "0",
        "idponbr": "PO-FIN-9001",
    })
    s.link("w32b-ap2-v", "RelSageApOpenDocument.vendor", ap_exact, ap_vend, "verified")

    # Finance-marked AP invoice (for sharepoint_files negative ACL test)
    ap_fin_row = obj(s, "RelSageApOpenDocument", "portal.sage_ap_open", "w32b-ap-finrow", {
        "idinvc": "AP-W32B-FINROW", "idvend": "V-APEX", "txttrxtype": "1",
        "dateinvc": "2026-10-17", "dateinvcdu": "2026-11-16",
        "amtinvctc": "999.00", "amtduetc": "999.00", "codecurn": "CAD", "swpaid": "0",
    }, markings='["finance"]')
    s.link("w32b-apfinrow-v", "RelSageApOpenDocument.vendor", ap_fin_row, ap_vend, "verified")

    # 7. ReceivableDocuments: sales_order, sales_invoice, shipment links
    ar_doc = obj(s, "RelSageArOpenDocument", "portal.sage_ar_open", "w32b-ar1", {
        "idinvc": "AR-W32B-1", "idcust": "C-NORD", "trxtypetxt": "1",
        "dateinvc": "2026-10-10", "datedue": "2026-11-09", "datepaid": "2026-10-25",
        "amtinvctc": "500.00", "amtduetc": "0.00", "codecurn": "CAD", "swpaid": "1",
        "idordernbr": "OR9000150975", "idcustpo": "CPO-NORD-881",
    })
    s.link("w32b-ar1-c", "RelSageArOpenDocument.customer", ar_doc, cust, "verified")
    s.link("w32b-ar1-so", "RelSageArOpenDocument.sales_order", ar_doc, so_main, "verified")
    s.link("w32b-ar1-si", "RelSageArOpenDocument.sales_invoice", ar_doc, si_main, "verified")
    s.link("w32b-ar1-sh", "RelSageArOpenDocument.shipment", ar_doc, ship_main, "verified")

    # 8. ForwarderQuote with lead SO link
    fq_lead = doc(s, "ForwarderQuote", "graph_mail.forwarder_quotes", "w32b-fq-lead",
                  "mail:ops", "graph-mail://ops/fq-lead@1", {
                      "document_number": "FQ-W32B-LEAD", "buyer": "Nordic Care Brands Ltd.",
                      "document_date": "2026-10-08", "amount": ("950.00", "CAD"), "tier": "lead",
                  })
    s.link("w32b-fq-so-lead", "ForwarderQuote.for_sales_order", fq_lead, so_main, "lead")

    # Pillar 2: Certificates of Analysis (normalized lot, receipt_line, transitive product & PO, normalized supplier, batch)
    doc(s, "CertificateOfAnalysis", "graph_mail.coa", "w32b-coa-norm",
        "mail:ops", "graph-mail://ops/msg-coa-1@v1#attachment=att1", {
            "product": "Synthetic Emulsifier 50",
            "lot": "lot w32b 01",  # normalized match to LOT-W32B-01
            "supplier": "Apex Chemical Supplies",  # normalized match to Apex Chemical Supplies Inc.
            "manufacture_date": "2026-09-20",
            "document_date": "2026-10-11",
        })
    doc(s, "CertificateOfAnalysis", "graph_mail.coa", "w32b-coa-batch",
        "mail:ops", "graph-mail://ops/msg-coa-2@v1#attachment=att2", {
            "product_code": "RM-CF99",
            "lot": "LOT-BATCH-W32B",
            "document_date": "2026-10-12",
        })
    # COA whose lot matches finance-marked intermediate Lot -> unmarked RL -> unmarked PO -> unmarked Supplier (P0-3!)
    doc(s, "CertificateOfAnalysis", "graph_mail.coa", "w32b-coa-finlot",
        "mail:ops", "graph-mail://ops/msg-coa-3@v1#attachment=att3", {
            "lot": "LOT-FIN-777",
            "document_date": "2026-10-13",
        })

    s.conn.commit()
    return s


class Wave32BBucketCLinksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import time
        import psycopg
        from operating import ontology_tools as ot
        from operating import ontology_tools_sql as sqlt
        from operating.pg.migrate import MIGRATIONS_DIR
        from operating.tests import pg_store_mode

        cls._sqlt = sqlt
        cls.store = _build_wave32b_store()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for name in ("0038_own_issued_documents.sql",
                         "0040_people_excluded_objects.sql",
                         "0041_business_views.sql"):
                c.execute((MIGRATIONS_DIR / name).read_text())
        cls.views_to_build = (
            "products", "suppliers", "customers", "purchase_orders", "purchase_order_lines",
            "sales_orders", "sales_invoices", "shipments", "receipts", "lots",
            "receipt_lines", "batches", "supplier_invoices", "receivable_documents",
            "freight_bills", "quotes", "certificates_of_analysis",
        )
        schema = ot.SchemaView.from_documents([tbv.DOMAIN])
        bv.build(cls.dsn, list(cls.views_to_build), schema=schema, as_of=AS_OF)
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
        for pool in list(cls._sqlt._POOLS.values()):
            pool.close()
        cls._sqlt._POOLS.clear()

    def setUp(self):
        self._sqlt._DOOR.clear()
        self._sqlt._GRANTS.clear()

    def _sql(self, query: str, actor=FULL) -> dict:
        with mock.patch.object(tab, "POLICY", MAIL_OPS_POLICY):
            base = tbv.BusinessViews.base(self)
        return self._sqlt.SqlTool(base).call("plx.sql", {"sql": query}, actor)

    def _rows(self, res: dict) -> list[dict]:
        cols = res["columns"]
        out = []
        for r in res["rows"]:
            row = {}
            for col, cell in zip(cols, r["cells"]):
                if isinstance(cell, dict) and "untrusted_text" in cell:
                    row[col] = cell["untrusted_text"]
                else:
                    row[col] = cell
            out.append(row)
        return out

    def test_pillar1_receipt_lines_lead_two_hop_po_and_marked_empty_receipt_door_v2(self):
        rows = self._rows(self._sql(
            "SELECT lab_id, receipt_number, receipt_handle, po_number, po_handle, "
            "product, item_code, product_handle FROM receipt_lines WHERE lab_id = '26284-1'", FULL))
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["receipt_number"], "RCP-W32B-1")
        self.assertIsNotNone(r["receipt_handle"])
        self.assertEqual(r["po_number"], "PO4686")
        self.assertIsNotNone(r["po_handle"])
        self.assertEqual(r["product"], "Synthetic Emulsifier 50")
        self.assertEqual(r["item_code"], "RM-EM50")
        self.assertIsNotNone(r["product_handle"])

        # P0-2: empty finance-marked Receipt MUST propagate its version marks so OPS cannot see it!
        full_efin = self._rows(self._sql(
            "SELECT lab_id, receipt_handle FROM receipt_lines WHERE lab_id = '26284-FIN'", FULL))
        self.assertEqual(len(full_efin), 1)
        self.assertIsNotNone(full_efin[0]["receipt_handle"])
        ops_efin = self._rows(self._sql(
            "SELECT lab_id, receipt_handle FROM receipt_lines WHERE lab_id = '26284-FIN'", OPS))
        self.assertEqual(ops_efin, [])

    def test_pillar1_freight_bills_lead_tokens_ambiguity_placeholders_and_door_v2(self):
        rows = {r["bill_number"]: r for r in self._rows(self._sql(
            "SELECT bill_number, po_handle, order_handle FROM freight_bills "
            "WHERE bill_number LIKE 'FB-W32B-%'", FULL))}
        self.assertEqual(set(rows), {
            "FB-W32B-LEAD", "FB-W32B-FINPO", "FB-W32B-TOK-SO",
            "FB-W32B-TOK-PO", "FB-W32B-AMBIG", "FB-W32B-PLACEHOLDER",
        })
        self.assertIsNotNone(rows["FB-W32B-LEAD"]["po_handle"])
        self.assertIsNotNone(rows["FB-W32B-LEAD"]["order_handle"])
        self.assertIsNotNone(rows["FB-W32B-TOK-SO"]["order_handle"])
        self.assertIsNotNone(rows["FB-W32B-TOK-PO"]["po_handle"])
        # P1-1: multi-PO / multi-SO ambiguity MUST resolve to NULL (never break on first match)
        self.assertIsNone(rows["FB-W32B-AMBIG"]["po_handle"])
        self.assertIsNone(rows["FB-W32B-AMBIG"]["order_handle"])
        # P1-2: placeholders (STOCK, NONE, N/A) and bare year (2025) MUST resolve to NULL
        self.assertIsNone(rows["FB-W32B-PLACEHOLDER"]["po_handle"])
        self.assertIsNone(rows["FB-W32B-PLACEHOLDER"]["order_handle"])

        # P0-2: FreightBill graph-linked to finance-marked PO: FULL sees po_handle, MAIL_OPS sees row with po_handle=NULL!
        self.assertIsNotNone(rows["FB-W32B-FINPO"]["po_handle"])
        mops = {r["bill_number"]: r for r in self._rows(self._sql(
            "SELECT bill_number, po_reference, po_handle FROM freight_bills "
            "WHERE bill_number = 'FB-W32B-FINPO'", MAIL_OPS))}
        self.assertIn("FB-W32B-FINPO", mops)
        self.assertEqual(mops["FB-W32B-FINPO"]["po_reference"], "REF-OWN-1")
        self.assertIsNone(mops["FB-W32B-FINPO"]["po_handle"])

    def test_pillar1_batches_product_handle_order_handles_and_door_v2_masking(self):
        rows = {r["batch_code"]: r for r in self._rows(self._sql(
            "SELECT batch_code, product_handle, order_handles FROM batches "
            "WHERE batch_code LIKE 'BC-W32B-%'", FULL))}
        self.assertEqual(set(rows), {"BC-W32B-1", "BC-W32B-2", "BC-W32B-3"})
        self.assertIsNotNone(rows["BC-W32B-1"]["product_handle"])
        self.assertEqual(len(rows["BC-W32B-1"]["order_handles"]), 2)
        self.assertIsNotNone(rows["BC-W32B-2"]["product_handle"])
        self.assertEqual(len(rows["BC-W32B-2"]["order_handles"]), 1)
        self.assertEqual(len(rows["BC-W32B-3"]["order_handles"]), 1)

        # P2: batch linked to finance-marked SO: OPS sees batch row, order_handles masked to NULL!
        ops_b = {r["batch_code"]: r for r in self._rows(self._sql(
            "SELECT batch_code, product_handle, order_handles FROM batches "
            "WHERE batch_code = 'BC-W32B-3'", OPS))}
        self.assertIn("BC-W32B-3", ops_b)
        self.assertIsNotNone(ops_b["BC-W32B-3"]["product_handle"])
        self.assertIsNone(ops_b["BC-W32B-3"]["order_handles"])

    def test_pillar1_lots_receipt_line_and_transitive_po_handle(self):
        rows = self._rows(self._sql(
            "SELECT lot_number, receipt_line_handle, po_handle FROM lots "
            "WHERE lot_number = 'LOT-W32B-01'", FULL))
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["receipt_line_handle"])
        self.assertIsNotNone(rows[0]["po_handle"])

    def test_pillar1_purchase_order_lines_product_handle(self):
        rows = self._rows(self._sql(
            "SELECT po_number, item_code, product_handle FROM purchase_order_lines "
            "WHERE po_number = 'PO4686'", FULL))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["item_code"], "RM-EM50")
        self.assertIsNotNone(rows[0]["product_handle"])

    def test_pillar1_supplier_invoices_po_handle_and_door_v2_column_masking(self):
        full_rows = {r["document_number"]: r for r in self._rows(self._sql(
            "SELECT document_number, po_handle FROM supplier_invoices "
            "WHERE document_number LIKE 'AP-W32B-%'", FULL))}
        self.assertIsNotNone(full_rows["AP-W32B-1"]["po_handle"])
        self.assertIsNotNone(full_rows["AP-W32B-2"]["po_handle"])
        # OPS lacks 'finance' mark: AP-W32B-2 row stays visible, but its finance-marked po_handle is masked NULL!
        ops_rows = {r["document_number"]: r for r in self._rows(self._sql(
            "SELECT document_number, po_handle FROM supplier_invoices "
            "WHERE document_number LIKE 'AP-W32B-%'", OPS))}
        self.assertIsNotNone(ops_rows["AP-W32B-1"]["po_handle"])
        self.assertIn("AP-W32B-2", ops_rows)
        self.assertIsNone(ops_rows["AP-W32B-2"]["po_handle"])

    def test_pillar1_receivable_documents_handles(self):
        rows = self._rows(self._sql(
            "SELECT document_number, order_handle, invoice_handle, shipment_handle "
            "FROM receivable_documents WHERE document_number = 'AR-W32B-1'", FULL))
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["order_handle"])
        self.assertIsNotNone(rows[0]["invoice_handle"])
        self.assertIsNotNone(rows[0]["shipment_handle"])

    def test_pillar1_quotes_forwarder_lead_so_link(self):
        rows = self._rows(self._sql(
            "SELECT quote_number, order_number, order_handle FROM quotes "
            "WHERE quote_number = 'FQ-W32B-LEAD'", FULL))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["order_number"], "OR9000150975")
        self.assertIsNotNone(rows[0]["order_handle"])

    def test_pillar2_coa_handles_and_transitive_intermediate_door_v2_masking(self):
        rows = {r["lot"]: r for r in self._rows(self._sql(
            "SELECT lot, lot_handle, receipt_line_handle, product_handle, supplier_handle, "
            "customer_handle, po_handle, batch_handle FROM certificates_of_analysis "
            "WHERE lot IN ('lot w32b 01', 'LOT-BATCH-W32B', 'LOT-FIN-777')", FULL))}
        c1 = rows["lot w32b 01"]
        self.assertIsNotNone(c1["lot_handle"])
        self.assertIsNotNone(c1["receipt_line_handle"])
        self.assertIsNotNone(c1["product_handle"])
        self.assertIsNotNone(c1["supplier_handle"])
        self.assertIsNotNone(c1["po_handle"])

        c2 = rows["LOT-BATCH-W32B"]
        self.assertIsNotNone(c2["product_handle"])
        self.assertIsNotNone(c2["batch_handle"])

        # P0-3: FULL sees ALL transitive handles through finance-marked intermediate Lot
        c3_full = rows["LOT-FIN-777"]
        self.assertIsNotNone(c3_full["lot_handle"])
        self.assertIsNotNone(c3_full["receipt_line_handle"])
        self.assertIsNotNone(c3_full["product_handle"])
        self.assertIsNotNone(c3_full["po_handle"])
        self.assertIsNotNone(c3_full["supplier_handle"])

        # MAIL_OPS (holds mail:ops, lacks 'finance'): COA row stays visible, EVERY column derived
        # transitively through finance-marked Lot is masked NULL!
        mops_c3 = self._rows(self._sql(
            "SELECT lot, lot_handle, receipt_line_handle, product_handle, po_handle, supplier_handle "
            "FROM certificates_of_analysis WHERE lot = 'LOT-FIN-777'", MAIL_OPS))
        self.assertEqual(len(mops_c3), 1)
        for col in ("lot_handle", "receipt_line_handle", "product_handle", "po_handle", "supplier_handle"):
            self.assertIsNone(mops_c3[0][col], f"expected {col} masked NULL through finance intermediate Lot")

    def test_door_v2_no_class_narrower_than_its_inputs_across_all_wave32b_views(self):
        import psycopg
        helper = tbv.BusinessViews()
        with psycopg.connect(self.dsn) as c:
            for name in self.views_to_build:
                helper.assert_classes_cover_inputs(c, name)

    def test_pillar3_attachments_incremental_compose_and_excluded_safety(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("CREATE TABLE IF NOT EXISTS biz.emails ("
                      "handle text, object_ids text[], customers text[], suppliers text[], "
                      "records text[], rec_marks text[], excluded boolean)")
            c.execute("TRUNCATE biz.emails")
            c.execute(
                "INSERT INTO biz.emails VALUES "
                "('graph-mail://m1/msg1@v1', ARRAY['Email:1'], ARRAY['cust://1'], ARRAY['sup://1'], ARRAY['rec://1'], ARRAY['[]'], false), "
                "('graph-mail://m1/msg2@v1', ARRAY['Email:2'], ARRAY['cust://secret'], ARRAY['sup://secret'], ARRAY['rec://secret'], ARRAY['[]'], true), "
                "('graph-mail://m1/msg3@v1', ARRAY['Email:3'], ARRAY['cust://null'], ARRAY['sup://null'], ARRAY['rec://null'], ARRAY['[]'], NULL)"
            )
            c.execute("CREATE TEMP TABLE att_test (handle text, object_ids text[], "
                      "customers text[], suppliers text[], records text[])")
            c.execute(
                "INSERT INTO att_test VALUES "
                "('graph-mail://m1/msg1@v1#attachment=a1', ARRAY['Att:1'], '{}', '{}', ARRAY['rec://own']), "
                "('graph-mail://m1/msg1@v1#attachment=a1b', ARRAY['Att:1b'], '{}', '{}', '{}'), "
                "('graph-mail://m1/msg2@v1#attachment=a2', ARRAY['Att:2'], '{}', '{}', '{}'), "
                "('graph-mail://m1/msg3@v1#attachment=a3', ARRAY['Att:3'], '{}', '{}', '{}'), "
                "('graph-mail://m1/msg1@v1#other=x', ARRAY['Att:4'], '{}', '{}', '{}')"
            )
            # Incremental where=... updates ONLY Att:1 (leaves Att:1b untouched)
            self.assertEqual(bvl.enrich_attachments_from_emails(
                c, "att_test", where="t.object_ids[1] = 'Att:1'"), 1)
            self.assertEqual(
                c.execute("SELECT customers, suppliers, records FROM att_test WHERE object_ids[1] = 'Att:1'").fetchone(),
                (["cust://1"], ["sup://1"], ["rec://1", "rec://own"]),
            )
            self.assertEqual(
                c.execute("SELECT customers FROM att_test WHERE object_ids[1] = 'Att:1b'").fetchone()[0], [],
            )
            # Re-running on Att:1 is a 0-row no-op (<@ skip!)
            self.assertEqual(bvl.enrich_attachments_from_emails(
                c, "att_test", where="t.object_ids[1] = 'Att:1'"), 0)
            # Full pass updates ONLY Att:1b; excluded=true (Att:2), excluded=NULL (Att:3), and non-#attachment= (Att:4) skipped!
            self.assertEqual(bvl.enrich_attachments_from_emails(c, "att_test"), 1)
            for oid in ("Att:2", "Att:3", "Att:4"):
                self.assertEqual(
                    c.execute("SELECT customers, suppliers, records FROM att_test WHERE object_ids[1] = %s", (oid,)).fetchone(),
                    ([], [], []), f"{oid} must not inherit parent email",
                )
            # Verify _compose helper produces valid SQL joining biz.emails cleanly
            derived: dict[str, str] = {}
            joins: list[str] = []
            bvl.apply_attachments_compose(derived, joins, "biz")
            res = c.execute(
                f"SELECT s.object_ids[1], {derived['customers']}, {derived['suppliers']}, {derived['records']} "
                f"FROM (SELECT 'graph-mail://m1/msg1@v1#attachment=c1'::text AS handle, "
                "ARRAY['Att:c1']::text[] AS object_ids, '{}'::text[] AS customers, "
                "'{}'::text[] AS suppliers, ARRAY['rec://own']::text[] AS records) s "
                + " ".join(joins)
            ).fetchone()
            self.assertEqual(res, ("Att:c1", ["cust://1"], ["sup://1"], ["rec://1", "rec://own"]))
            c.execute("DROP TABLE biz.emails")

    def test_pillar3_sharepoint_files_fail_closed_acl_and_incremental_fast_path(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            so_h, so_cust_h = c.execute(
                "SELECT handle, customer_handle FROM biz.sales_orders WHERE order_number = 'OR9000150975'"
            ).fetchone()
            po_h, po_sup_h = c.execute(
                "SELECT handle, supplier_handle FROM biz.purchase_orders WHERE po_number = 'PO4686'"
            ).fetchone()
            # 1. Finance-marked supplier_invoices row (real built row!) -> MUST NOT leak!
            ap_fin_h = c.execute(
                "SELECT handle FROM biz.supplier_invoices WHERE document_number = 'AP-W32B-FINROW'"
            ).fetchone()[0]

            def _add_ac(keys, rmarks=None, dmarks=None, blocked=False):
                return c.execute(
                    "INSERT INTO biz.access_classes (id, audience_keys, rec_marks, doc_marks, blocked) "
                    "VALUES ((SELECT coalesce(max(id), 0) + 1 FROM biz.access_classes), %s, %s, %s, %s) RETURNING id",
                    (keys, rmarks or ["[]"], dmarks or [], blocked),
                ).fetchone()[0]

            # 2. plx:owner (excluded) sales_orders row -> MUST NOT leak!
            owner_ac = _add_ac([ac.OWNER_KEY])
            c.execute(
                "INSERT INTO biz.sales_orders (order_number, customer_handle, handle, access_class, col_class) "
                "VALUES ('OR-OWNER-ONLY', 'cust://owner-only', 'api://so/owner-only@1', %s, 0)",
                (owner_ac,),
            )
            # 3. plx:full-reader sales_orders row -> MUST NOT leak!
            full_ac = _add_ac([ac.FULL_KEY])
            c.execute(
                "INSERT INTO biz.sales_orders (order_number, customer_handle, handle, access_class, col_class) "
                "VALUES ('OR-FULL-ONLY', 'cust://full-only', 'api://so/full-only@1', %s, 0)",
                (full_ac,),
            )
            # 4. doc_marks (*search-store-unreadable*) quotes row -> MUST NOT leak!
            doc_ac = _add_ac(["api:portal.app_quote"], dmarks=["*search-store-unreadable*"])
            c.execute(
                "INSERT INTO biz.quotes (quote_number, customer_handle, handle, access_class, col_class) "
                "VALUES ('QT-DOC-MASK', 'cust://doc-mark', 'api://q/doc-mark@1', %s, 0)",
                (doc_ac,),
            )
            # 5. col_class-masked customer_handle row -> MUST NOT leak!
            masked_cc = c.execute(
                "INSERT INTO biz.col_classes (id, marks, needs) "
                "VALUES ((SELECT coalesce(max(id), 0) + 1 FROM biz.col_classes), "
                "'{\"customer_handle\": \"[\\\"pii\\\"]\"}'::jsonb, '{}'::jsonb) RETURNING id"
            ).fetchone()[0]
            biz_ac = _add_ac(["api:portal.app_sales_order"])
            c.execute(
                "INSERT INTO biz.sales_orders (order_number, customer_handle, handle, access_class, col_class) "
                "VALUES ('OR-COL-MASK', 'cust://col-mask', 'api://so/col-mask@1', %s, %s)",
                (biz_ac, masked_cc),
            )

            c.execute("CREATE TEMP TABLE sp_test (handle text, object_ids text[], "
                      "customers text[], suppliers text[], records text[])")
            c.execute(
                "INSERT INTO sp_test VALUES "
                "('sharepoint://d/f1@1', ARRAY['SF:1'], '{}', '{}', %s), "
                "('sharepoint://d/f1b@1', ARRAY['SF:1b'], '{}', '{}', %s), "
                "('sharepoint://d/f-fin@1', ARRAY['SF:fin'], '{}', '{}', ARRAY[%s]), "
                "('sharepoint://d/f-owner@1', ARRAY['SF:owner'], '{}', '{}', ARRAY['api://so/owner-only@1']), "
                "('sharepoint://d/f-full@1', ARRAY['SF:full'], '{}', '{}', ARRAY['api://so/full-only@1']), "
                "('sharepoint://d/f-doc@1', ARRAY['SF:doc'], '{}', '{}', ARRAY['api://q/doc-mark@1']), "
                "('sharepoint://d/f-cc@1', ARRAY['SF:cc'], '{}', '{}', ARRAY['api://so/col-mask@1'])",
                ([so_h, po_h], [so_h], ap_fin_h),
            )
            # P1-3: 0-changed-rows fast path returns 0 immediately
            self.assertEqual(bvl.enrich_sharepoint_files_parties(c, "sp_test", where="false"), 0)
            # Incremental where=... updates ONLY SF:1
            self.assertEqual(bvl.enrich_sharepoint_files_parties(
                c, "sp_test", where="t.object_ids[1] = 'SF:1'"), 1)
            self.assertEqual(
                c.execute("SELECT customers, suppliers FROM sp_test WHERE object_ids[1] = 'SF:1'").fetchone(),
                ([so_cust_h], [po_sup_h]),
            )
            # Re-run on SF:1 is a 0-row no-op (<@ skip!)
            self.assertEqual(bvl.enrich_sharepoint_files_parties(
                c, "sp_test", where="t.object_ids[1] = 'SF:1'"), 0)
            # Full pass updates ONLY SF:1b; ALL 5 restricted/marked/col-masked rows stay empty!
            self.assertEqual(bvl.enrich_sharepoint_files_parties(c, "sp_test"), 1)
            for oid in ("SF:fin", "SF:owner", "SF:full", "SF:doc", "SF:cc"):
                self.assertEqual(
                    c.execute("SELECT customers, suppliers FROM sp_test WHERE object_ids[1] = %s", (oid,)).fetchone(),
                    ([], []), f"{oid} leaked restricted party!",
                )


class Wave32BCoaMailPartyInheritanceTests(unittest.TestCase):
    """Verify Pillar 2 COA parent-email party inheritance propagates parent email object_id
    AND parent email rec_marks into Door-v2 col_reads / col_link_marks."""

    def test_coa_inherits_parent_email_supplier_and_customer_with_email_lineage_and_marks(self):
        from operating.pg import business_views_chain_extra as bvce

        coa = bv.Rec("CertificateOfAnalysis:m1", "CertificateOfAnalysis", "graph_mail.coa", "mail:qa")
        coa.handles["graph-mail://qa/msg99@v1#attachment=att9"] = "[]"
        coa.cells["product"] = [bv.Cell("Test Oil", None, None, "product", 1, "[]",
                                        "graph-mail://qa/msg99@v1#attachment=att9")]

        sup = bv.Rec("Supplier:m1", "Supplier", "portal.app_supplier", "biz:all")
        sup.handles["api://sup/m1@1"] = "[]"
        sup.cells["name"] = [bv.Cell("Mail Supplier Co", None, None, "name", 1, "[]", "api://sup/m1@1")]

        cust = bv.Rec("Customer:m1", "Customer", "portal.app_customer", "biz:all")
        cust.handles["api://cust/m1@1"] = "[]"
        cust.cells["name"] = [bv.Cell("Mail Customer Co", None, None, "name", 1, "[]", "api://cust/m1@1")]

        class _StubRd:
            def records(self, _t, _props, **_kw):
                return {}

            def linked(self, _lt, _a, _b, *_args, **_kw):
                return {}

        with mock.patch.object(bvce, "_doc_records", return_value={"CertificateOfAnalysis:m1": coa}), \
                mock.patch.object(bvce, "_doc_clusters", return_value=[bv.Thing([coa])]), \
                mock.patch.object(bvce, "supplier_things", return_value=({"Supplier:m1": sup}, {"Supplier:m1": bv.Thing([sup])})), \
                mock.patch.object(bvce, "customer_things", return_value=({"Customer:m1": cust}, {"Customer:m1": bv.Thing([cust])})), \
                mock.patch.object(bvce, "coa_mail_parties", return_value={
                    "graph-mail://qa/msg99@v1": (
                        "Email:mail:99", ["api://sup/m1@1"], ["api://cust/m1@1"], ['["confidential"]'],
                    ),
                }):
            (row,) = list(bvce._certificates_of_analysis(_StubRd(), AS_OF))

        self.assertEqual(row.values["supplier_handle"], "api://sup/m1@1")
        self.assertEqual(row.values["customer_handle"], "api://cust/m1@1")
        # Both parent email_oid, party object_id, AND parent email rec_marks propagated!
        self.assertIn("Email:mail:99", row.col_reads["supplier_handle"])
        self.assertIn("Supplier:m1", row.col_reads["supplier_handle"])
        self.assertIn('["confidential"]', row.col_link_marks["supplier_handle"])
        self.assertIn("Email:mail:99", row.col_reads["customer_handle"])
        self.assertIn("Customer:m1", row.col_reads["customer_handle"])
        self.assertIn('["confidential"]', row.col_link_marks["customer_handle"])


if __name__ == "__main__":
    unittest.main()
