"""Unit tests for purchasing lifecycle tracking, dual-currency audit, and repo-pinned templates.

Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import importlib
import importlib.util
import io
import unittest
from xml.etree import ElementTree as ET
import zipfile

from operating import currency_audit as ca
from operating import doc_read
from operating import purchasing_loop as pl

_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


class _FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakePg:
    """In-memory fake PG connection recording executed SQL against guarded views."""

    def __init__(self, tables: dict[str, list[dict]]):
        self.tables = tables
        self.queries: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params=()):
        self.queries.append((sql, tuple(params) if not isinstance(params, dict) else (params,)))
        low = sql.lower()
        if "to_regclass" in low:
            return _FakeCursor([{"there": "po_events" in self.tables}])
        if ".po_events" in low:
            return _FakeCursor(self.tables.get("po_events", []))
        if "select count(*)" in low and ".purchase_orders" in low:
            return _FakeCursor([{"total": len(self.tables.get("purchase_orders", []))}])
        if "from " in low:
            if ".purchase_orders" in low:
                rows = list(self.tables.get("purchase_orders", []))
                # Honor LIMIT %s OFFSET %s when present
                if len(params) >= 3:
                    limit_p, offset_p = int(params[-2]), int(params[-1])
                    rows = rows[offset_p:offset_p + limit_p]
                return _FakeCursor(rows)
            if ".receipts" in low:
                return _FakeCursor(self.tables.get("receipts", []))
            if ".supplier_invoices" in low:
                return _FakeCursor(self.tables.get("supplier_invoices", []))
            if ".emails" in low:
                return _FakeCursor(self.tables.get("emails", []))
            if ".attachments" in low:
                return _FakeCursor(self.tables.get("attachments", []))
        return _FakeCursor([])


def _ev(po: str, kind: str, said: str, quote: str, handle: str, *, date_: str | None = None,
        n: int = 1, **kw) -> dict:
    """One row of the guarded ``po_events`` view: a step the model read in a message."""
    row = {"message_key": f"mk-{handle}", "n": n, "po_handle": po, "kind": kind,
           "event_date": date_, "quote": quote, "cited_in": "message", "attachment": "",
           "attachment_handle": "", "confidence": "high", "said_at": f"{said}T15:00:00+00:00",
           "handle": handle, "mailbox": "box-ross", "sender": "csr@supplier.example",
           "subject": f"PO {po}", "eta_means": "", "supplier_ref": "", "carrier": "",
           "tracking": "", "bol": "", "invoice_number": "", "amount": None, "currency": ""}
    row.update(kw)
    return row


class PurchasingLoopTests(unittest.TestCase):
    def test_six_stage_lifecycle_and_all_exception_types(self) -> None:
        today = date(2026, 12, 10)
        purchase_orders = [
            # 1. created (draft) -> no exceptions
            {
                "handle": "po:h-draft",
                "po_number": "PO-2026-8801",
                "supplier": "Northern Botanicals Supply",
                "order_date": "2026-12-09",
                "requested_date": "2026-12-20",
                "status": "draft",
            },
            # 2. sent with no ETA past grace days -> missing_eta
            {
                "handle": "po:h-sent",
                "po_number": "PO-2026-8802",
                "supplier": "Northern Botanicals Supply",
                "supplier_email": "orders@northern-botanicals.example",
                "order_date": "2026-12-02",
                "requested_date": "2026-12-15",
                "status": "open",
            },
            # 3. eta_confirmed and overdue -> overdue_eta
            {
                "handle": "po:h-eta-overdue",
                "po_number": "PO-2026-8803",
                "supplier": "Atlas Packaging Co",
                "order_date": "2026-11-20",
                "requested_date": "2026-12-05",
                "status": "open",
            },
            # 4. shipped_bol past ETA without POD -> overdue_eta + shipped_no_pod
            {
                "handle": "po:h-shipped",
                "po_number": "PO-2026-8804",
                "supplier": "Atlas Packaging Co",
                "order_date": "2026-11-25",
                "requested_date": "2026-12-06",
                "promised_date": "2026-12-07",
                "status": "open",
            },
            # 5. pod_received without ERP receipt -> pod_missing_erp_receipt
            {
                "handle": "po:h-pod-no-rec",
                "po_number": "PO-2026-8805",
                "supplier": "Summit Chemical Works",
                "order_date": "2026-11-22",
                "requested_date": "2026-12-04",
                "ordered_qty": "400",
                "status": "open",
            },
            # 6. receipt_posted without invoice past grace -> receipt_missing_invoice
            {
                "handle": "po:h-rec-no-inv",
                "po_number": "PO-2026-8806",
                "supplier": "Summit Chemical Works",
                "order_date": "2026-11-10",
                "requested_date": "2026-11-28",
                "ordered_qty": "250",
                "status": "closed",
            },
            # 7. receipt_posted WITH matched invoice -> clean (zero exceptions)
            {
                "handle": "po:h-clean",
                "po_number": "PO-2026-8807",
                "supplier": "Harbor Essential Oils",
                "order_date": "2026-11-05",
                "requested_date": "2026-11-20",
                "ordered_qty": "100",
                "status": "closed",
            },
        ]

        emails = [
            {
                "handle": "email:e-eta-8803",
                "message_id": "msg-8803",
                "received_date": "2026-11-24",
                "sender": "csr@atlas-packaging.example",
                "subject": "Re: PO-2026-8803 confirmation",
                "said": "Order confirmed. Estimated delivery: Dec 6, 2026 via Estes.",
                "records": ["po:h-eta-overdue"],
            },
            {
                "handle": "email:e-ship-8804",
                "message_id": "msg-8804",
                "received_date": "2026-12-04",
                "sender": "shipping@atlas-packaging.example",
                "subject": "PO-2026-8804 Shipped - BOL #BOL-99421",
                "said": "Dispatched today. Carrier: FedEx, Tracking #: 1Z999AA10123456784.",
                "records": ["po:h-shipped"],
            },
            {
                "handle": "email:e-pod-8805",
                "message_id": "msg-8805",
                "received_date": "2026-12-08",
                "sender": "dispatch@summit-chem.example",
                "subject": "PO-2026-8805 Proof of Delivery attached",
                "said": "Signed delivery receipt attached for all 400 kg.",
                "records": ["po:h-pod-no-rec"],
            },
        ]

        attachments = [
            {
                "handle": "att:bol-8804",
                "name": "BOL-99421_PO-2026-8804.pdf",
                "seen_at": "2026-12-04",
                "message_ref": "msg-8804",
                "records": ["po:h-shipped"],
            },
            {
                "handle": "att:pod-8805",
                "name": "POD_Signed_PO-2026-8805.pdf",
                "seen_at": "2026-12-08",
                "message_ref": "msg-8805",
                "records": ["po:h-pod-no-rec"],
            },
        ]

        receipts = [
            {
                "handle": "rec:r-8806",
                "receipt_number": "RCP-7701",
                "received_date": "2026-12-01",
                "po_number": "PO-2026-8806",
                "po_handle": "po:h-rec-no-inv",
                "supplier": "Summit Chemical Works",
                "total_received_qty": Decimal("250"),
            },
            {
                "handle": "rec:r-8807",
                "receipt_number": "RCP-7702",
                "received_date": "2026-11-19",
                "po_number": "PO-2026-8807",
                "po_handle": "po:h-clean",
                "supplier": "Harbor Essential Oils",
                "total_received_qty": Decimal("100"),
                "pilot": False,
            },
        ]

        supplier_invoices = [
            {
                "handle": "inv:i-8807",
                "supplier": "Harbor Essential Oils",
                "document_number": "INV-55102",
                "document_type": "invoice",
                "document_date": "2026-11-22",
                "original_amount": Decimal("4200.00"),
                "po_number": "PO-2026-8807",
            },
        ]

        # what the model read in those messages (operating.purchasing_events): the steps come
        # from these rows only, never from the words of the mail above
        events = [
            _ev("po:h-eta-overdue", "eta", "2026-11-24", "Estimated delivery: Dec 6, 2026",
                "email:e-eta-8803", date_="2026-12-06", eta_means="arrive"),
            _ev("po:h-shipped", "shipped", "2026-12-04", "Dispatched today.", "email:e-ship-8804",
                date_="2026-12-04", carrier="FedEx", tracking="1Z999AA10123456784"),
            _ev("po:h-shipped", "shipped", "2026-12-04", "BOL-99421", "email:e-ship-8804", n=2,
                cited_in="attachment", attachment="BOL-99421_PO-2026-8804.pdf",
                attachment_handle="att:bol-8804", bol="BOL-99421"),
            _ev("po:h-pod-no-rec", "delivered", "2026-12-08", "Signed delivery receipt attached",
                "email:e-pod-8805", date_="2026-12-08", cited_in="attachment",
                attachment="POD_Signed_PO-2026-8805.pdf", attachment_handle="att:pod-8805"),
        ]
        report = pl.build_purchasing_loop(
            purchase_orders=purchase_orders,
            receipts=receipts,
            emails=emails,
            attachments=attachments,
            supplier_invoices=supplier_invoices,
            events=events,
            as_of=today,
        )
        # the same mail with no reading states no step: no keyword decides what it is
        bare = pl.build_purchasing_loop(purchase_orders=purchase_orders, emails=emails,
                                        attachments=attachments, as_of=today)
        self.assertEqual({i.po_number: i.stage for i in bare.items}["PO-2026-8805"], "sent")
        self.assertEqual({i.po_number: i.stage for i in bare.items}["PO-2026-8803"], "sent")

        by_po = {item.po_number: item for item in report.items}
        self.assertEqual(by_po["PO-2026-8801"].stage, "created")
        self.assertEqual(by_po["PO-2026-8801"].exceptions, ())

        self.assertEqual(by_po["PO-2026-8802"].stage, "sent")
        self.assertEqual([e.exception_kind for e in by_po["PO-2026-8802"].exceptions], ["missing_eta"])
        missing_exc = by_po["PO-2026-8802"].exceptions[0]
        self.assertEqual(missing_exc.recommended_next_step, "follow_up_supplier_for_eta")
        self.assertTrue(missing_exc.draft.requires_confirmation)
        self.assertEqual(missing_exc.draft.template_id, "po_eta_followup")
        self.assertEqual(missing_exc.draft.editable_fields["to"], "orders@northern-botanicals.example")

        self.assertEqual(by_po["PO-2026-8803"].stage, "eta_confirmed")
        self.assertEqual(by_po["PO-2026-8803"].eta_date, date(2026, 12, 6))
        self.assertEqual([e.exception_kind for e in by_po["PO-2026-8803"].exceptions], ["overdue_eta"])
        overdue_handles = {c.handle for c in by_po["PO-2026-8803"].exceptions[0].citations}
        self.assertIn("email:e-eta-8803", overdue_handles)

        shipped = by_po["PO-2026-8804"]
        self.assertEqual(shipped.stage, "shipped_bol")
        self.assertEqual(shipped.carrier, "FedEx")
        self.assertEqual(shipped.tracking_number, "1Z999AA10123456784")
        self.assertEqual(shipped.bol_number, "BOL-99421")
        shipped_kinds = {e.exception_kind for e in shipped.exceptions}
        self.assertIn("shipped_no_pod", shipped_kinds)
        pod_req = next(e for e in shipped.exceptions if e.exception_kind == "shipped_no_pod")
        self.assertEqual(pod_req.recommended_next_step, "request_pod")
        self.assertIn("att:bol-8804", {c.handle for c in pod_req.citations})

        pod_item = by_po["PO-2026-8805"]
        self.assertEqual(pod_item.stage, "pod_received")
        self.assertEqual([e.exception_kind for e in pod_item.exceptions], ["pod_missing_erp_receipt"])
        pod_exc = pod_item.exceptions[0]
        self.assertEqual(pod_exc.recommended_next_step, "post_erp_receipt")
        self.assertEqual(pod_exc.draft.action_kind, "erp_entry_sheet")
        self.assertEqual(pod_exc.draft.editable_fields["received_qty"], "400")
        self.assertIn("att:pod-8805", {c.handle for c in pod_exc.citations})

        rec_no_inv = by_po["PO-2026-8806"]
        self.assertEqual(rec_no_inv.stage, "receipt_posted")
        self.assertEqual([e.exception_kind for e in rec_no_inv.exceptions], ["receipt_missing_invoice"])
        inv_exc = rec_no_inv.exceptions[0]
        self.assertEqual(inv_exc.recommended_next_step, "match_supplier_invoice")
        self.assertEqual(inv_exc.draft.action_kind, "ap_match_sheet")
        self.assertIn("rec:r-8806", {c.handle for c in inv_exc.citations})

        clean = by_po["PO-2026-8807"]
        self.assertEqual(clean.stage, "receipt_posted")
        self.assertEqual(clean.invoice_numbers, ("INV-55102",))
        self.assertEqual(clean.exceptions, ())

        # Report-level counts and serialization
        self.assertEqual(report.stage_counts["created"], 1)
        self.assertEqual(report.stage_counts["sent"], 1)
        self.assertEqual(report.stage_counts["eta_confirmed"], 1)
        self.assertEqual(report.stage_counts["shipped_bol"], 1)
        self.assertEqual(report.stage_counts["pod_received"], 1)
        self.assertEqual(report.stage_counts["receipt_posted"], 2)
        as_dict = report.to_dict()
        self.assertEqual(as_dict["total"], 7)

    def test_partial_receipt_with_pod_flags_receiving_gap_and_supplier_isolation(self) -> None:
        today = date(2026, 12, 10)
        po_a = {
            "handle": "po:h-a",
            "po_number": "PO-9001",
            "supplier": "Supplier Alpha Corp",
            "order_date": "2026-12-01",
            "ordered_qty": Decimal("500"),
            "status": "open",
        }
        receipts = [
            {
                "handle": "rec:a-partial",
                "receipt_number": "RCP-9001-A",
                "received_date": "2026-12-08",
                "po_number": "PO-9001",
                "supplier": "Supplier Alpha Corp",
                "total_received_qty": Decimal("300"),
            },
            # Same PO number under a DIFFERENT supplier must NOT be linked to po_a
            {
                "handle": "rec:b-other",
                "receipt_number": "RCP-9001-B",
                "received_date": "2026-12-08",
                "po_number": "PO-9001",
                "supplier": "Supplier Beta Inc",
                "total_received_qty": Decimal("999"),
            },
        ]
        attachments = [
            {
                "handle": "att:pod-a",
                "name": "Signed_POD_PO-9001.pdf",
                "seen_at": "2026-12-08",
                "records": ["po:h-a"],
            }
        ]
        events = [_ev("po:h-a", "delivered", "2026-12-08", "signed POD", "email:pod-a",
                      date_="2026-12-08", cited_in="attachment", attachment="Signed_POD_PO-9001.pdf",
                      attachment_handle="att:pod-a")]
        item = pl.evaluate_po_lifecycle(po_a, receipts=receipts, attachments=attachments,
                                        events=events, as_of=today)
        self.assertEqual(item.receipt_numbers, ("RCP-9001-A",))
        self.assertEqual(item.received_qty, Decimal("300"))
        self.assertEqual(item.receipt_gap_qty, Decimal("200"))
        kinds = [e.exception_kind for e in item.exceptions]
        self.assertIn("pod_missing_erp_receipt", kinds)
        gap_exc = next(e for e in item.exceptions if e.exception_kind == "pod_missing_erp_receipt")
        self.assertEqual(gap_exc.draft.editable_fields["received_qty"], "200")

    def test_pg_loader_enforces_guarded_schema_and_uses_indexed_views(self) -> None:
        fake_pg = _FakePg(
            {
                "purchase_orders": [
                    {
                        "handle": "po:g-1",
                        "po_number": "PO-2026-9910",
                        "supplier_po_number": "PO-2026-9910",
                        "supplier": "Pacific Ingredients Ltd",
                        "supplier_handle": "sup:1",
                        "order_date": date(2026, 12, 1),
                        "requested_date": date(2026, 12, 8),
                        "promised_date": None,
                        "status": "open",
                    }
                ],
                "receipts": [],
                "supplier_invoices": [],
                "emails": [],
                "attachments": [],
            }
        )

        # Unguarded schemas MUST be refused fail-closed.
        for bad in ("biz", "ontology", "public", "biz_sql; DROP TABLE x"):
            with self.assertRaises(ValueError):
                pl.load_purchasing_loop_from_pg(fake_pg, bad, as_of=date(2026, 12, 10))

        report = pl.load_purchasing_loop_from_pg(fake_pg, "biz_sql", as_of=date(2026, 12, 10), limit=50)
        self.assertEqual(report.total, 1)
        self.assertFalse(report.has_more)
        self.assertEqual(report.items[0].stage, "sent")
        self.assertEqual(report.exceptions[0].exception_kind, "missing_eta")

        # Every executed statement must reference biz_sql and never raw biz./ontology.
        self.assertGreaterEqual(len(fake_pg.queries), 5)
        for sql, _params in fake_pg.queries:
            if "pg_catalog.pg_class" in sql:   # a whole-row read's catalog read (``row_reads``)
                continue
            self.assertIn("biz_sql.", sql)
            self.assertNotIn(" biz.", sql)
            self.assertNotIn("ontology.", sql)

        # no row cap drops the right receipt or invoice; a BC pilot order is a real order,
        # listed and flagged (12-04), never filtered out;
        # mail reaches a card only as the steps its readings state (no subject-number match)
        self.assertEqual([q for q in fake_pg.queries if ".emails" in q[0] or ".attachments" in q[0]], [])
        for sql, _params in fake_pg.queries:
            if ".receipts" in sql or ".supplier_invoices" in sql:
                self.assertNotIn("LIMIT", sql)
            if ".purchase_orders" in sql:
                self.assertNotIn("pilot IS NOT TRUE", sql)
        # the order's pilot flag is its record class (the one definition), never the raw column
        from operating.po_pilot import bc_pilot_po_sql
        self.assertTrue(any(".purchase_orders" in sql and f"{bc_pilot_po_sql()} AS pilot" in sql
                            for sql, _params in fake_pg.queries))
        self.assertFalse(any(".purchase_orders" in sql and "source_systems, pilot" in sql
                             for sql, _params in fake_pg.queries))

    def test_a_card_holds_only_its_own_records_and_each_file_once(self) -> None:
        """Quality watch 12-02: a number shared with a BC sandbox test PO, another supplier's
        order and 2017/2019 files were shown on 2026 orders, and one file twice."""
        po = {"handle": "po:p-1", "po_number": "PO100453", "supplier": "Imcd Canada",
              "order_date": "2026-10-05", "status": "open"}
        receipts = [
            {"handle": "rec:pilot", "receipt_number": "PR-1", "received_date": "2026-11-01",
             "po_number": "PO100453", "supplier": "Imcd Canada", "pilot": True},
            {"handle": "rec:other", "receipt_number": "PR-2", "received_date": "2026-11-01",
             "po_number": "PO100453", "supplier": "Element Ltd"},
            {"handle": "rec:old", "receipt_number": "PR-3", "received_date": "2019-03-01",
             "po_number": "PO100453", "supplier": "Imcd Canada"},
            {"handle": "rec:part", "receipt_number": "PR-4", "received_date": "2026-11-01",
             "po_number": "PO1004531", "supplier": "Imcd Canada"},
            {"handle": "rec:mine", "receipt_number": "PR-5", "received_date": "2026-11-02",
             "po_number": "PO100453", "supplier": "Imcd Canada"},
        ]
        invoices = [{"handle": "inv:2017", "supplier": "Imcd Canada", "document_number": "I-1",
                     "document_type": "invoice", "document_date": "2017-05-01",
                     "po_number": "PO100453"}]
        same = "sha256=" + "ab" * 32
        events = [_ev("po:p-1", "delivered", "2026-11-01", "delivered", "graph-mail://a/m1@x",
                      cited_in="attachment", attachment="POD.pdf",
                      attachment_handle=f"graph-mail://a/m1@x#attachment=1&{same}"),
                  _ev("po:p-1", "delivered", "2026-11-01", "delivered", "graph-mail://b/m2@x",
                      n=2, cited_in="attachment", attachment="POD.pdf",
                      attachment_handle=f"graph-mail://b/m2@x#attachment=1&{same}")]
        item = pl.evaluate_po_lifecycle(po, receipts=receipts, supplier_invoices=invoices,
                                        events=events, as_of=date(2026, 12, 2))
        self.assertEqual(item.receipt_numbers, ("PR-5",))
        self.assertEqual(item.invoice_numbers, ())
        files = [c for c in item.citations if c.kind == "attachment"]
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].label.startswith("POD.pdf"))


class CurrencyAuditTests(unittest.TestCase):
    def test_dual_amount_decimal_accuracy_and_formatting(self) -> None:
        amt = ca.DualAmount.from_input(
            "98.45",
            "USD",
            erp_system="bc",
            fx_rate="1.4325",
            fx_source="BC FX",
            fx_date="2026-12-01",
        )
        self.assertEqual(amt.usd, Decimal("98.45"))
        # 98.45 * 1.4325 = 141.029625 -> 141.03 (exact Decimal ROUND_HALF_UP)
        self.assertEqual(amt.cad, Decimal("141.03"))
        self.assertEqual(amt.functional_currency, "CAD")
        self.assertTrue(amt.fx_attributed)
        self.assertEqual(
            ca.format_dual_money(amt),
            "USD 98.45 (CAD 141.03 @ 1.4325 BC FX 2026-12-01)",
        )
        self.assertEqual(
            ca.format_dual_money(amt, show_erp=True),
            "USD 98.45 (CAD 141.03 @ 1.4325 BC FX 2026-12-01) [BC functional: CAD]",
        )

        # CAD -> USD round-trip without float artifacts
        cad_amt = ca.DualAmount.from_input(
            "141.03",
            "CAD",
            erp_system="sage",
            fx_rate="1.4325",
            fx_source="Sage FX",
            fx_date="2026-12-01",
        )
        self.assertEqual(cad_amt.cad, Decimal("141.03"))
        self.assertEqual(cad_amt.usd, Decimal("98.45"))
        self.assertEqual(cad_amt.erp_label, "Sage")
        self.assertEqual(cad_amt.functional_currency, "CAD")

    def test_audit_quote_margin_dual_currency_case_and_pallet(self) -> None:
        audit = ca.audit_quote_margin(
            unit_cost="18.50",
            unit_cost_currency="CAD",
            unit_cost_erp="bc",
            packaging_cost="4.25",
            packaging_cost_currency="CAD",
            packaging_cost_erp="sage",
            proposed_price="24.00",
            proposed_price_currency="USD",
            proposed_price_erp="bc",
            fx_rate="1.4325",
            fx_source="BC FX",
            fx_date="2026-12-01",
            units_per_case=4,
            cases_per_pallet=36,
        )
        self.assertFalse(audit.refused)
        self.assertTrue(audit.fx_attributed)
        # Cost CAD = 18.50 + 4.25 = 22.75 CAD; Cost USD = 22.75 / 1.4325 = 15.881326... -> 15.88
        self.assertEqual(audit.cost_cad, Decimal("22.75"))
        self.assertEqual(audit.cost_usd, Decimal("15.88"))
        # Price USD = 24.00; Price CAD = 24.00 * 1.4325 = 34.38
        self.assertEqual(audit.price_usd, Decimal("24.00"))
        self.assertEqual(audit.price_cad, Decimal("34.38"))
        # GP/unit CAD = 34.38 - 22.75 = 11.63; GP/unit USD = 24.00 - 15.881326... = 8.12
        self.assertEqual(audit.gross_profit_unit_cad, Decimal("11.63"))
        self.assertEqual(audit.gross_profit_unit_usd, Decimal("8.12"))
        # GP/case CAD = 11.63 * 4 = 46.52; GP/pallet CAD = 11.63 * 144 = 1674.72
        self.assertEqual(audit.gross_profit_case_cad, Decimal("46.52"))
        self.assertEqual(audit.gross_profit_pallet_cad, Decimal("1674.72"))
        # Margin % = (24.00 - 22.75/1.4325) / 24.00 * 100 = 33.83%
        self.assertEqual(audit.gross_margin_pct, Decimal("33.83"))
        # Cross-ERP BC vs Sage explicitly flagged & summarized
        self.assertIn("cross_erp_currency_audit", audit.flags)
        self.assertIn("BC functional: CAD", audit.erp_functional_summary["unit_cost"])
        self.assertIn("Sage functional: CAD", audit.erp_functional_summary["packaging_cost"])
        self.assertNotIn("negative_margin", audit.flags)
        self.assertNotIn("thin_margin", audit.flags)

    def test_missing_or_unattributed_fx_and_thin_or_negative_margin(self) -> None:
        # Cross-currency with missing FX MUST refuse fail-closed (never subtract CAD from USD!)
        refused = ca.audit_quote_margin(
            unit_cost="20.00",
            unit_cost_currency="CAD",
            proposed_price="18.00",
            proposed_price_currency="USD",
            fx_rate=None,
        )
        self.assertTrue(refused.refused)
        self.assertIsNone(refused.gross_margin_pct)
        self.assertIn("missing_fx_rate", refused.flags)
        self.assertIn("missing FX", refused.formatted["proposed_price"])

        # Unattributed FX rate flagged, and refused when require_attributed_fx=True
        unattrib = ca.audit_quote_margin(
            unit_cost="20.00",
            unit_cost_currency="CAD",
            proposed_price="18.00",
            proposed_price_currency="USD",
            fx_rate="1.4000",
            fx_source=None,
            fx_date=None,
            require_attributed_fx=True,
        )
        self.assertTrue(unattrib.refused)
        self.assertFalse(unattrib.fx_attributed)
        self.assertIn("unattributed_fx_rate", unattrib.flags)

        # Negative margin flagged
        neg = ca.audit_quote_margin(
            unit_cost="30.00",
            unit_cost_currency="CAD",
            proposed_price="18.00",
            proposed_price_currency="USD",
            fx_rate="1.4000",
            fx_source="BC FX",
            fx_date="2026-12-01",
        )
        self.assertFalse(neg.refused)
        self.assertIn("negative_margin", neg.flags)
        self.assertLess(neg.gross_margin_pct, Decimal("0"))

        # Thin margin flagged (below 20% floor)
        thin = ca.audit_quote_margin(
            unit_cost="22.00",
            unit_cost_currency="CAD",
            proposed_price="18.00",
            proposed_price_currency="USD",
            fx_rate="1.4000",
            fx_source="BC FX",
            fx_date="2026-12-01",
            thin_margin_floor_pct="20.0",
        )
        self.assertFalse(thin.refused)
        self.assertIn("thin_margin", thin.flags)
        self.assertGreater(thin.gross_margin_pct, Decimal("0"))
        self.assertLess(thin.gross_margin_pct, Decimal("20"))


if __name__ == "__main__":
    unittest.main()
