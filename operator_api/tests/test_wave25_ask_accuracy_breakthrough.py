"""Wave 25 regression tests: cover-repair anti-sabotage & precision, sentence-patch
false-positive elimination (without weakening fabrication, performance, or currency guards),
default pilot-row inclusion policy (scoped strictly to pilot), and concise cross-source /
grounding / deliverable prompt rules (100% synthetic fixtures)."""
from __future__ import annotations

import datetime as dt
import json
import time
import unittest
from dataclasses import dataclass, field
from decimal import Decimal
from unittest import mock

from operating import ontology_tools_sql as sqlt
from operating import ontology_tools_sql_governed as sql_gov
from operator_api import ask_cover, ask_inspect, ask_refs, ask_round, simple_ask as sa

RID_A = "sql://11111111111111111111"
RID_B = "sql://22222222222222222222"


def _sql_event(
    rid: str,
    columns: list[str],
    rows: list[list],
    profile: dict | None = None,
    sql: str = "SELECT 1",
) -> dict:
    return {
        "type": "tool_call",
        "name": "plx.sql",
        "arguments": {"sql": sql},
        "result": json.dumps({
            "result": rid,
            "columns": columns,
            "rows": [{"cite": f"{rid}#row={i}", "cells": r} for i, r in enumerate(rows)],
            "row_count": len(rows),
            "profile": profile if profile is not None else {"rows": len(rows), "limit_hit": False, "columns": []},
        }),
    }


def _search_event(
    docs: list[dict],
    *,
    query: str = "acme",
    sources: list[str] | None = None,
    since: str | None = None,
    timed_out_sources: list[str] | None = None,
    gaps: list[dict] | None = None,
    complete: bool = True,
) -> dict:
    args: dict = {"query": query}
    if sources:
        args["sources"] = sources
    if since:
        args["since"] = since
    payload: dict = {
        "documents": docs,
        "searched": {"sources": sources or ["graph_mail", "teams", "sharepoint"]},
        "completeness": {"complete": complete, "truncated": False, "returned": len(docs)},
    }
    if timed_out_sources:
        payload["timed_out_sources"] = timed_out_sources
    if gaps:
        payload["gaps"] = gaps
    return {"type": "tool_call", "name": "plx.search", "arguments": args, "result": json.dumps(payload)}


class CoverRepairAntiSabotageTests(unittest.TestCase):
    def test_no_hardcoded_supplier_or_angry_in_absence_regex(self) -> None:
        pat = ask_cover._NATURAL_ABSENCE_SENT_RX.pattern.lower()
        self.assertNotIn("croda", pat)
        self.assertNotIn("angry", pat)

    def test_actionable_flags_drops_disclosed_scope_caveat_spam_and_natural_absence(self) -> None:
        clean_sql = _sql_event(
            RID_A,
            ["currency", "total"],
            [["CAD", "500000.00"], ["USD", "250000.00"]],
            sql="SELECT currency, SUM(total) AS total FROM sales_invoices GROUP BY 1",
        )
        clean_search = _search_event([{"citation": "graph-mail://m/1", "snippet": "Order confirmed"}])
        events = [clean_sql, clean_search]
        answer_text = (
            "- **CAD sales:** 500,000.00 CAD across 12 customers.\n"
            "- **USD sales:** 250,000.00 USD across 5 customers.\n"
            "Note: Business Central invoices are broken out below.\n"
            "No email gives a reason.\n"
            "Nobody has confirmed the posting.\n"
            "Its only invoice is INV-7001."
        )
        noisy_flags = [
            {
                "kind": "C",
                "sentence": "- **CAD sales:** 500,000.00 CAD across 12 customers.",
                "why": "excludes Business Central-only invoices without stating it in this bullet",
                "would_settle": "add excluding Business Central",
            },
            {
                "kind": "A",
                "sentence": "No email gives a reason.",
                "why": "search only checked captured mailboxes and did not read attachments",
                "would_settle": "search attachments",
            },
            {
                "kind": "A",
                "sentence": "Nobody has confirmed the posting.",
                "why": "only searched recent messages",
                "would_settle": "hedge sentence",
            },
            {
                "kind": "A",
                "sentence": "Its only invoice is INV-7001.",
                "why": "read returned 1 invoice row",
                "would_settle": "rephrase",
            },
        ]
        kept = ask_cover.actionable_flags(noisy_flags, events, untraced=[], answer_text=answer_text)
        self.assertEqual(kept, [])

    def test_actionable_flags_keeps_timed_out_search_truncated_pkg_undisclosed_filters_and_narrow_search(self) -> None:
        # P0-3: Timed-out search MUST keep Kind A absence flags!
        timed_search = _search_event([], timed_out_sources=["graph_mail"], complete=False)
        flag_abs = [{"kind": "A", "sentence": "No email mentions a delay.", "why": "mail search timed out"}]
        self.assertEqual(len(ask_cover.actionable_flags(flag_abs, [timed_search])), 1)

        # P0-3: Timeout gap alone or complete=False alone keeps flags!
        gap_search = _search_event([], gaps=[{"reason": "timeout", "subject": "mail"}])
        self.assertEqual(len(ask_cover.actionable_flags(flag_abs, [gap_search])), 1)
        incomplete_search = _search_event([], complete=False)
        self.assertEqual(len(ask_cover.actionable_flags(flag_abs, [incomplete_search])), 1)

        # P0-3: Package with truncated_sections or pilot_truncated keeps flags!
        trunc_pkg = {
            "type": "tool_call",
            "name": "plx.purchase_order_package",
            "arguments": {"po": "9001"},
            "result": json.dumps({"ok": True, "purchase_orders": [{"po_number": "PO9001"}], "truncated_sections": ["emails"]}),
        }
        self.assertTrue(ask_cover._has_incomplete_or_error_read([trunc_pkg]))
        pilot_trunc_pkg = {
            "type": "tool_call",
            "name": "plx.purchase_order_package",
            "arguments": {"po": "9001"},
            "result": json.dumps({"ok": True, "purchase_orders": [{"po_number": "PO9001"}], "pilot_truncated": True}),
        }
        self.assertTrue(ask_cover._has_incomplete_or_error_read([pilot_trunc_pkg]))

        # P1-5: Kind A absence over narrow sources (teams-only) or date-bounded search MUST be kept!
        teams_only = _search_event([], sources=["teams"])
        mail_claim = [{"kind": "A", "sentence": "No emails mention a delay.", "why": "mail was not searched"}]
        self.assertEqual(len(ask_cover.actionable_flags(mail_claim, [teams_only])), 1)

        dated_search = _search_event([], since="2026-11-01")
        undated_claim = [{"kind": "A", "sentence": "No emails mention a delay.", "why": "search started Nov 1"}]
        self.assertEqual(len(ask_cover.actionable_flags(undated_claim, [dated_search])), 1)

        # P1-5: Kind C undisclosed status/category/date filters on bullet labels MUST NOT be dropped!
        cat_sql = _sql_event(
            RID_A, ["total"], [["1000"]],
            sql="SELECT SUM(total) AS total FROM sales_invoices WHERE category = 'PACK' AND invoice_date >= '2026-11-01'",
        )
        cat_flags = [
            {
                "kind": "C",
                "sentence": "- **CAD sales:** 1,000.00 CAD.",
                "why": "query filtered WHERE category = 'PACK' and invoice_date >= 2026-11-01",
            },
        ]
        # Even if "Sage" appears elsewhere in answer_text, undisclosed category/date filter stays!
        kept_c = ask_cover.actionable_flags(
            cat_flags, [cat_sql], answer_text="- **CAD sales:** 1,000.00 CAD.\nSource: Sage."
        )
        self.assertEqual(len(kept_c), 1)

        # P1-5: _SQL_NARROWING_FILTER_RX catches category=, status=, ~*, lower(name) LIKE, item_description ILIKE, date bounds
        for q in (
            "SELECT * FROM products WHERE category = 'RAW'",
            "SELECT * FROM purchase_orders WHERE status = 'open'",
            "SELECT * FROM products WHERE description ~* 'lotion'",
            "SELECT * FROM products WHERE lower(name) LIKE '%soap%'",
            "SELECT * FROM sales_order_lines WHERE item_description ILIKE '%cap%'",
            "SELECT * FROM sales_invoices WHERE invoice_date >= '2026-10-01'",
        ):
            self.assertIsNotNone(ask_cover._SQL_NARROWING_FILTER_RX.search(q), q)

    def test_actionable_flags_keeps_hard_contradictions_party_errors_and_filtered_exclusivity(self) -> None:
        filtered_sql = _sql_event(
            RID_A,
            ["item_code", "name"],
            [["SKU-A", "Bulk Shampoo 20L"], ["SKU-B", "Bulk Conditioner 20L"]],
            sql="SELECT item_code, name FROM products WHERE name ILIKE '%shampoo%' OR name ILIKE '%conditioner%'",
        )
        flags = [
            {
                "kind": "A",
                "sentence": "SKU-A and SKU-B are the only 20 L items for Northstar.",
                "why": "query filtered with name ILIKE '%shampoo%' and missed other 20 L products",
                "would_settle": "query without ILIKE",
            },
            {
                "kind": "B",
                "sentence": "Order ORD-99 belongs to Acme Corp.",
                "why": "read selected by number only without party column",
                "would_settle": "select customer",
            },
            {
                "kind": "C",
                "sentence": "Total open POs: 12.",
                "why": "another read over the same set returned a different count of 15",
                "would_settle": "reconcile",
            },
            {
                "kind": "D",
                "sentence": "Only 1 order is late.",
                "why": "the table below lists 4 late orders",
                "would_settle": "",
            },
        ]
        kept = ask_cover.actionable_flags(flags, [filtered_sql], untraced=[])
        self.assertEqual([f["kind"] for f in kept], ["A", "B", "C", "D"])


class SentencePatchFalsePositiveEliminationTests(unittest.TestCase):
    def test_attached_ccy_hash_ids_hyphen_id_lists_and_evidence_dates_trace_cleanly(self) -> None:
        back = ask_refs.Backing()
        back.read(
            'Forwarder notice: Amount: USD12345.67, expected to deliver on 12/7, '
            'ETD: 26/12/09. Confirm payment for "invoice #100001-100002-100003-100004" '
            'and #100009. File spec_20260818.pdf and 19-Aug-2026. Quoted for 1/2 a pallet.'
        )
        clean_prose = (
            "The air freight bill is USD 12,345.67; delivery is due 7 Dec and vessel sails 9 Dec 2026. "
            "Invoices 100001, 100002, 100003, 100004 and 100009 were queried. "
            "Specs are dated 18–19 Aug 2026."
        )
        self.assertEqual(ask_refs.typed(clean_prose, back), [])
        # Nit-1: 26/12/09 MUST NOT inject bogus year 2009, and "for 1/2 a pallet" MUST NOT back 2 Jan!
        self.assertNotIn(Decimal(2009), back.numbers)
        self.assertFalse(back.holds_date(1, 2, None))
        # Fabricated amounts, IDs, and dates MUST still be flagged!
        bad_prose = "Bill is USD 99,888.77 on invoice 999111 due 25 Feb 2026."
        self.assertEqual(ask_refs.typed(bad_prose, back), ["25 Feb 2026", "99,888.77", "999111"])


class PilotPolicyAndPromptDisciplineTests(unittest.TestCase):
    def test_system_prompt_includes_pilot_by_default_and_wave25_rules_within_23800(self) -> None:
        sp = sa.system_prompt()
        self.assertLessEqual(len(sp), 23_800)
        with mock.patch.object(sqlt, "served_views", return_value=None):
            sp_all = sa.system_prompt()
        self.assertLessEqual(len(sp_all), 23_800)

        # Sabotage #2: default include pilot = true and pilot = false
        self.assertIn("Include all served rows (pilot = true and pilot = false) by default", sp)
        self.assertIn("never filter WHERE pilot IS NOT TRUE unless asked", sp)
        self.assertNotIn("The measures' exclusions (a result's governed) hold in every read", sp)

        # Sabotage #4: cross-source lookup, filtered-query negative-claim guardrail, task completeness
        self.assertIn("ALWAYS run plx.search across mail, Teams, SharePoint, and attachments in parallel", sp)
        self.assertIn('NEVER claim "only X" or "none exist" from a filtered SQL query', sp)
        self.assertIn("Quote exact DB item names, exact folder paths", sp)
        self.assertIn("produce the complete ready-to-use artifact directly", sp)

    def test_p0_2_governed_note_default_include_applies_only_to_pilot_not_of_record_or_is_bulk(self) -> None:
        tool = sqlt.SqlTool(None)
        tool._told.clear()
        actor = type("Actor", (), {"key": "wave25_test_actor_p02"})()

        # 1. pilot exclusion gets default-include guidance
        pilot_notes = sql_gov.governed(
            tool,
            "SELECT currency, SUM(revenue) FROM sales_invoice_lines GROUP BY 1",
            ["sales_invoice_lines"],
            actor,
        )
        pilot = next(n for n in pilot_notes if n.get("leaves_out") == "pilot")
        self.assertIn("include them in totals, rankings, and lists by default", pilot["note"])
        self.assertIn("never filter NOT (pilot) unless", pilot["note"])
        self.assertNotIn("leave them out the same way", pilot["note"])

        # 2. Non-pilot exclusions (sales_orders of_record / copy_of_record, emails is_bulk) MUST keep exclusion guidance!
        so_notes = sql_gov.governed(
            tool,
            "SELECT COUNT(*) FROM sales_orders",
            ["sales_orders"],
            actor,
        )
        non_pilot_so = [n for n in so_notes if n.get("leaves_out") != "pilot"]
        self.assertTrue(non_pilot_so, "expected non-pilot governed exclusions on sales_orders")
        for n in non_pilot_so:
            self.assertIn("leave them out the same way", n["note"], n)
            self.assertNotIn("include them in totals, rankings, and lists by default", n["note"], n)

        mail_notes = sql_gov.governed(
            tool,
            "SELECT COUNT(*) FROM emails",
            ["emails"],
            actor,
        )
        bulk_notes = [n for n in mail_notes if "is_bulk" in str(n.get("leaves_out") or "")]
        self.assertTrue(bulk_notes, "expected is_bulk governed exclusion on emails")
        for n in bulk_notes:
            self.assertIn("leave them out the same way", n["note"], n)
            self.assertNotIn("include them in totals, rankings, and lists by default", n["note"], n)


if __name__ == "__main__":
    unittest.main()
