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
from operating import repo_templates as rt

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


class RepoTemplatesTests(unittest.TestCase):
    def test_list_get_and_render_markdown_template(self) -> None:
        all_tpls = rt.list_repo_templates()
        ids = [t["template_id"] for t in all_tpls]
        self.assertEqual(ids, ["formula_cost_sheet", "gallon_quote_tiers", "po_eta_followup"])

        quotes = rt.list_repo_templates(doc_type="quote")
        self.assertEqual([t["template_id"] for t in quotes], ["gallon_quote_tiers"])

        found = rt.list_repo_templates(query="bom margin")
        self.assertEqual([t["template_id"] for t in found], ["formula_cost_sheet"])

        tpl = rt.get_repo_template("gallon_quote_tiers")
        self.assertEqual(tpl["version"], "1.0.0")
        self.assertEqual(len(tpl["sha256"]), 64)

        with self.assertRaises(rt.TemplateNotFoundError):
            rt.get_repo_template("does_not_exist")

        rendered_md = rt.render_markdown_template(
            "po_eta_followup",
            {
                "po_number": "PO-2026-8802",
                "supplier_name": "Northern Botanicals Supply",
                "supplier_contact": "orders@northern-botanicals.example",
                "followup_reason": "Missing ETA",
                "order_date": "2026-12-02",
                "requested_date": "2026-12-15",
                "current_stage": "sent",
                "requested_action": "Please confirm ship date and ETA.",
                "sender_signature": "Purchasing Operations",
            },
        )
        self.assertIn("PO-2026-8802", rendered_md)
        self.assertIn("Northern Botanicals Supply", rendered_md)
        self.assertIn("[TBD - confirm eta_date]", rendered_md)

    def test_render_quote_workbook_has_four_tabs_live_formulas_and_dual_fx(self) -> None:
        quote_data = {
            "quote_number": "QT-2026-4401",
            "quote_date": "2026-12-01",
            "customer_name": "Cascade Care Brands",
            "item_code": "SKU-GAL-100",
            "item_name": "Botanical Hand Wash 1 Gallon",
            "erp_system": "bc",
            "fx_rate": "1.4325",
            "fx_source": "BC FX",
            "fx_date": "2026-12-01",
            "units_per_case": 4,
            "cases_per_pallet": 36,
            "formula_components": [
                {
                    "code": "RM-SURF-01",
                    "name": "Mild Surfactant Base",
                    "category": "Raw Material",
                    "qty_per_unit": "1.20",
                    "unit_rate_cad": "5.50",
                    "erp_source": "BC (CAD)",
                },
                {
                    "code": "RM-FRAG-02",
                    "name": "Citrus Botanical Blend",
                    "category": "Raw Material",
                    "qty_per_unit": "0.10",
                    "cost_usd": "1.50",
                    "erp_source": "Sage (USD)",
                },
                {
                    "code": "PKG-GAL-01",
                    "name": "HDPE Gallon Jug + Cap + Label",
                    "category": "Packaging",
                    "qty_per_unit": "1.00",
                    "unit_rate_cad": "3.15",
                    "erp_source": "BC (CAD)",
                },
            ],
            "tiers": [
                {"min_qty": 250, "price_usd": "14.50"},
                {"min_qty": 1000, "price_usd": "13.25"},
                {"min_qty": 2500, "price_usd": "12.40"},
            ],
            "batches": [
                {
                    "batch_number": "LOT-2611-A",
                    "item_code": "SKU-GAL-100",
                    "qc_status": "Released",
                    "qty_on_hand": 640,
                    "uom": "GAL",
                    "location": "WH-MAIN-01",
                    "release_date": "2026-11-28",
                },
                {
                    "batch_number": "LOT-2611-B",
                    "item_code": "SKU-GAL-100",
                    "qc_status": "Released",
                    "qty_on_hand": 360,
                    "uom": "GAL",
                    "location": "WH-MAIN-02",
                    "release_date": "2026-11-30",
                },
            ],
        }

        xlsx_bytes = rt.render_quote_workbook_bytes("gallon_quote_tiers", quote_data)
        self.assertGreater(len(xlsx_bytes), 1000)

        # Deterministic output
        self.assertEqual(xlsx_bytes, rt.render_quote_workbook_bytes("gallon_quote_tiers", quote_data))

        # 1. Verify via operating.doc_read._xlsx (internal repo reader)
        reading = doc_read._xlsx(xlsx_bytes)
        self.assertEqual(reading.kind, "spreadsheet")
        self.assertEqual(reading.parts, 4)
        self.assertEqual(reading.unread, [])
        self.assertIn("[sheet Summary:", reading.text)
        self.assertIn("[sheet Tier Pricing:", reading.text)
        self.assertIn("[sheet Formula Costing:", reading.text)
        self.assertIn("[sheet Batch & Stock:", reading.text)

        # 2. Inspect OOXML zip structure directly for exact tabs, formulas, FX refs, and frozen panes
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
            wb_xml = ET.fromstring(zf.read("xl/workbook.xml"))
            sheet_names = [el.attrib["name"] for el in wb_xml.findall(".//s:sheet", _NS)]
            self.assertEqual(sheet_names, ["Summary", "Tier Pricing", "Formula Costing", "Batch & Stock"])

            # Check Summary FX cell B10 and live KPI formulas
            s1 = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
            s1_cells = {c.attrib["r"]: c for c in s1.findall(".//s:c", _NS)}
            self.assertEqual(s1_cells["B10"].findtext("s:v", default="", namespaces=_NS), "1.4325")
            self.assertEqual(s1_cells["B15"].findtext("s:f", default="", namespaces=_NS), "'Formula Costing'!E8")
            self.assertEqual(s1_cells["B16"].findtext("s:f", default="", namespaces=_NS), "B15/$B$10")
            self.assertEqual(s1_cells["B19"].findtext("s:f", default="", namespaces=_NS), "(B17-B16)/B17")
            self.assertEqual(s1_cells["B20"].findtext("s:f", default="", namespaces=_NS), "'Batch & Stock'!D7")

            # Check Tier Pricing frozen pane, FX cell references, margin formula, and SUM/AVERAGE totals
            s2 = ET.fromstring(zf.read("xl/worksheets/sheet2.xml"))
            pane2 = s2.find(".//s:pane", _NS)
            self.assertIsNotNone(pane2)
            self.assertEqual(pane2.attrib.get("state"), "frozen")
            s2_cells = {c.attrib["r"]: c for c in s2.findall(".//s:c", _NS)}
            self.assertEqual(s2_cells["C5"].findtext("s:f", default="", namespaces=_NS), "'Formula Costing'!$E$8")
            self.assertEqual(s2_cells["D5"].findtext("s:f", default="", namespaces=_NS), "C5/Summary!$B$10")
            self.assertEqual(s2_cells["F5"].findtext("s:f", default="", namespaces=_NS), "E5*Summary!$B$10")
            self.assertEqual(s2_cells["I5"].findtext("s:f", default="", namespaces=_NS), "(E5-D5)/E5")
            self.assertEqual(s2_cells["I8"].findtext("s:f", default="", namespaces=_NS), "AVERAGE(I5:I7)")
            self.assertEqual(s2_cells["L8"].findtext("s:f", default="", namespaces=_NS), "SUM(L5:L7)")
            self.assertEqual(s2_cells["M8"].findtext("s:f", default="", namespaces=_NS), "SUM(M5:M7)")

            # Check Formula Costing SUM formulas
            s3 = ET.fromstring(zf.read("xl/worksheets/sheet3.xml"))
            s3_cells = {c.attrib["r"]: c for c in s3.findall(".//s:c", _NS)}
            self.assertEqual(s3_cells["E5"].findtext("s:f", default="", namespaces=_NS), "D5*F5")
            self.assertEqual(s3_cells["E6"].findtext("s:f", default="", namespaces=_NS), "G6*Summary!$B$10")
            self.assertEqual(s3_cells["E8"].findtext("s:f", default="", namespaces=_NS), "SUM(E5:E7)")
            self.assertEqual(s3_cells["G8"].findtext("s:f", default="", namespaces=_NS), "SUM(G5:G7)")

            # Check Batch & Stock SUM formula and cached total 1000
            s4 = ET.fromstring(zf.read("xl/worksheets/sheet4.xml"))
            s4_cells = {c.attrib["r"]: c for c in s4.findall(".//s:c", _NS)}
            self.assertEqual(s4_cells["D7"].findtext("s:f", default="", namespaces=_NS), "SUM(D5:D6)")
            self.assertEqual(s4_cells["D7"].findtext("s:v", default="", namespaces=_NS), "1000")

        # 3. If openpyxl is installed in the test runtime, verify load_workbook reads it cleanly too
        if importlib.util.find_spec("openpyxl") is not None:
            openpyxl_mod = importlib.import_module("openpyxl")
            wb = openpyxl_mod.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
            self.assertEqual(wb.sheetnames, ["Summary", "Tier Pricing", "Formula Costing", "Batch & Stock"])
            self.assertEqual(wb["Tier Pricing"]["I5"].value, "=(E5-D5)/E5")
            self.assertEqual(wb["Formula Costing"]["E8"].value, "=SUM(E5:E7)")

        # 4. Also verify formula_cost_sheet template derives default margin tiers cleanly
        cost_sheet_bytes = rt.render_quote_workbook_bytes(
            "formula_cost_sheet",
            {
                "quote_number": "CS-2026-1102",
                "item_code": "SKU-BULK-500",
                "item_name": "Unscented Lotion Base",
                "fx_rate": "1.4200",
                "fx_source": "Bank of Canada",
                "fx_date": "2026-12-01",
                "formula_components": [
                    {"code": "RM-01", "name": "Emollient Blend", "qty_per_unit": "1", "unit_rate_cad": "8.40"}
                ],
            },
        )
        cs_reading = doc_read._xlsx(cost_sheet_bytes)
        self.assertEqual(cs_reading.parts, 4)

        # 5. Missing FX attribution MUST be refused fail-closed
        with self.assertRaises(ValueError):
            rt.render_quote_workbook_bytes(
                "gallon_quote_tiers",
                {"quote_number": "QT-BAD", "fx_rate": "1.4325"},
            )


if __name__ == "__main__":
    unittest.main()
