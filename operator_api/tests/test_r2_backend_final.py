"""Targeted regression tests for Round 2 final backend fixes:
- SO/PO prefix stripping in resolve_object ("SO OR1000154542" -> "OR1000154542")
- Cmd+K suggest Person ranking, non-person mailbox filtering, same-person dedupe,
  and PO100090 Open-BC vs Closed-Portal disambiguation
- Live PO days-late reconciliation across Home/late/records/alerts
- Raw type singularization ("Portal order entrie" -> "Portal order entry"),
  "(the FileMaker import seeds 0)" stripping, and clean po_status.describe truncation
- Negative-margin suggestion card extraction (SO number, customer, dollar loss)
- vendor_watch.apply_fold_payloads quarantining non-WHOLE_PASS & stale fold files
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from operating import po_status
from operating import proactive_suggestions as ps
from operating import vendor_watch as vw
from operator_api import page_parts, page_sql, presentation, suggest


class _FakeAccess:
    def __init__(self, table: dict[tuple[str, str], list[str]]) -> None:
        self._table = table

    def identifier_records(self, code: str, object_type: str) -> list[str]:
        return list(self._table.get((object_type, code), ()))


class _FakeView:
    def __init__(self, table: dict[tuple[str, str], list[str]]) -> None:
        self.access = _FakeAccess(table)

    def _call(self, name: str, args: dict) -> dict:
        return {"candidates": []}


class TestR2BackendFinal(unittest.TestCase):
    def test_resolve_object_strips_redundant_so_prefix(self) -> None:
        oid = 'SalesOrder:sage.oe_order_header:{"ordnumber":"OR1000154542"}'
        view = _FakeView({("SalesOrder", "OR1000154542"): [oid]})
        self.assertEqual(suggest.resolve_object(view, "SalesOrder", "SO OR1000154542"), oid)
        self.assertEqual(suggest.resolve_object(view, "SalesOrder", "OR1000154542"), oid)

    def test_suggest_person_ranking_noise_filter_and_dedupe(self) -> None:
        fake_rows = {
            "find": [
                {"kind": "staff", "handle": "p:lubed", "title": "Lube'd",
                 "code": "vince@lube-d.com", "context": "", "status": "p1",
                 "members": None, "rank": 2},
                {"kind": "staff", "handle": "p:vince", "title": "Vince Alton",
                 "code": "vince@petrasoap.com", "context": "IT", "status": "p2",
                 "members": None, "rank": 2},
                {"kind": "staff", "handle": "p:vince1hr", "title": "Vince Alton [1HR]",
                 "code": "vince@1hourafter.com", "context": "", "status": "p3",
                 "members": None, "rank": 2},
                {"kind": "staff", "handle": "p:inv", "title": "Invoice PS/PS-1",
                 "code": "invoice@petrasoap.com", "context": "", "status": "p4",
                 "members": None, "rank": 2},
            ]
        }
        with patch.object(page_sql, "read", return_value=(fake_rows, {})):
            got = page_sql.search(object(), object(), "Vince", 8)
        labels = [x.label for x in got]
        self.assertEqual(labels[0], "Vince Alton")
        self.assertNotIn("Vince Alton [1HR]", labels)
        self.assertNotIn("Invoice PS/PS-1", labels)
        self.assertGreater(got[0].score, got[-1].score)

    def test_suggest_po100090_prefers_open_bc_and_tags_systems(self) -> None:
        fake_rows = {
            "find": [
                {"kind": "purchase_order",
                 "handle": "api://public.app_purchase_order/portal-1@v1",
                 "title": "PO100090", "code": "", "context": "Multi-Mold Plastics INC",
                 "status": "closed", "members": None, "rank": 0},
                {"kind": "purchase_order",
                 "handle": "bc://production/co/purchaseOrders/bc-1@v1",
                 "title": "PO100090", "code": "V07830",
                 "context": "Ningbo Passen Packaging Products Co. Ltd",
                 "status": "open", "members": None, "rank": 0},
            ]
        }
        with patch.object(page_sql, "read", return_value=(fake_rows, {})):
            got = page_sql.search(object(), object(), "PO100090", 8)
        self.assertEqual(len(got), 2)
        self.assertIn("Ningbo Passen", got[0].sublabel or "")
        self.assertIn("BC", got[0].sublabel or "")
        self.assertIn("Open", got[0].sublabel or "")
        self.assertIn("Portal", got[1].sublabel or "")
        self.assertIn("Closed", got[1].sublabel or "")

    def test_po_live_days_late_reconciles_to_business_today(self) -> None:
        with patch("operating.pg.business_views.today", return_value=dt.date(2026, 11, 30)):
            row = {
                "status": "open", "verdict": "late", "source_systems": "bc,portal",
                "handle": "bc://co/purchaseOrders/1", "days_late": 157,
                "requested_date": dt.date(2026, 6, 24),
            }
            self.assertEqual(page_sql._purchase_order_live_days_late(row), 159)
            row_no_req = {k: v for k, v in row.items() if k != "requested_date"}
            self.assertEqual(
                page_sql._purchase_order_live_days_late(row_no_req, as_of_day=dt.date(2026, 11, 28)),
                159,
            )
            summary, days = page_sql._reconcile_po_late_summary(
                "po_late",
                "PO 106001 from DSM is 157 days past its requested date of Jun 24, 2026.",
            )
            self.assertEqual(days, 159)
            self.assertIn("159 days past its requested date of Jun 24, 2026.", summary)

    def test_text_hygiene_entrie_and_filemaker_jargon(self) -> None:
        self.assertEqual(
            presentation.shown_words(
                "lines received 0 of 100 (the FileMaker import seeds 0); Portal order entrie"
            ),
            "lines received 0 of 100; Portal order entry",
        )
        with patch("ontology.raw_business.label_of", return_value="Portal order entrie"):
            self.assertEqual(page_parts.raw_type_label("RelPortalOrderEntries"), "Portal order entry")
        from types import SimpleNamespace
        po = SimpleNamespace(
            notes=[
                ({"portal_status": ["Complete"]}, [(10, 10, "EA")], None),
                ({"fm_status": ["Open"]}, [(10, 0, "EA")], [(10, None, "EA")]),
            ]
        )
        desc = po_status.describe(po, limit=60)
        self.assertFalse(desc.endswith("; FileMaker…"))
        self.assertLessEqual(len(desc), 60)

    def test_margin_review_suggestion_populates_order_customer_and_loss(self) -> None:
        member = {
            "id": "alert:negative_margin:1",
            "event_type": "negative_margin",
            "object_id": "api://sage.oe_order_header/abc",
            "object_type": "SalesOrder",
            "rank": 1,
            "summary": (
                "Order OR1000154211 for REMCODA LLC lost 738.21 USD on item cost: "
                "its priced invoice lines cost more than they billed."
            ),
            "citations": ["api://sage.oe_order_header/abc"],
            "facts": {},
            "next_action": {"text": "Review pricing.", "rule": "negative_margin"},
        }
        card = ps.compose([member], label="Record")
        self.assertEqual(card["subject"]["label"], "OR1000154211")
        self.assertEqual(card["headline"], "Order OR1000154211 lost money on item cost")
        self.assertEqual(card["impact"]["amount"]["value"], "738.21")
        self.assertEqual(card["impact"]["amount"]["currency"], "USD")
        self.assertIn("OR1000154211", card["draft"]["subject"])
        self.assertIn("REMCODA LLC", card["draft"]["subject"])
        self.assertIn("OR1000154211", card["draft"]["body"])
        self.assertIn("REMCODA LLC", card["draft"]["body"])
        self.assertIn("738.21 USD", card["draft"]["body"])

    def test_vendor_watch_quarantines_non_whole_pass_and_stale_folds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folds = root / "folds"
            folds.mkdir()
            for i in range(7):
                (folds / f"fold-1000{i}-1-1.json").write_text(
                    json.dumps({
                        "fold_transport": 1,
                        "results": {"negative_margin": []},
                        "checkpoint_record": {"generation": "gen-old"},
                    }),
                    encoding="utf-8",
                )
            from contextlib import contextmanager

            @contextmanager
            def _fake_lock(_path):
                yield True

            with patch("operating.proactive_engine.pass_lock", _fake_lock), \
                    patch("operating.proactive_engine.served_generation", return_value="gen-now"), \
                    patch("operating.host.projection_path", return_value=root / "ontology.sqlite"):
                res = vw.apply_fold_payloads(root, folds)
            self.assertEqual(res["files"], 7)
            self.assertEqual(res["bad"], 7)
            self.assertEqual(res["quarantined"], 7)
            self.assertEqual(res["left"], 0)
            self.assertEqual(len(list(folds.glob("fold-*.json"))), 0)
            self.assertLessEqual(len(list((folds / "quarantine").glob("*.json"))), vw.QUARANTINE_KEEP)


if __name__ == "__main__":
    unittest.main()
