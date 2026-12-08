"""Wave 25 regression tests: typed-figure tracing
false-positive elimination (without weakening fabrication, performance, or currency guards),
default pilot-row inclusion policy (scoped strictly to pilot), and concise cross-source /
grounding / deliverable prompt rules (100% synthetic fixtures)."""
from __future__ import annotations

import unittest
from decimal import Decimal
from unittest import mock

from operating import ontology_tools_sql as sqlt
from operating import ontology_tools_sql_governed as sql_gov
from operator_api import ask_refs, simple_ask as sa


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
    def test_p0_2_governed_note_says_each_exclusion_in_the_measures_own_plain_condition(self) -> None:
        from operating import measures
        tool = sqlt.SqlTool(None)
        tool._told.clear()
        actor = type("Actor", (), {"key": "wave25_test_actor_p02"})()
        pilot_cond = measures.readable_condition(
            measures.bc_pilot_sql("sales_invoice_lines"), "sales_invoice_lines")

        # 1. the pilot exclusion is said as the measures leave it out (one default for every
        # measure), in the plain condition, never a whole-row read
        pilot_notes = sql_gov.governed(
            tool,
            "SELECT currency, SUM(revenue) FROM sales_invoice_lines GROUP BY 1",
            ["sales_invoice_lines"],
            actor,
        )
        pilot = next(n for n in pilot_notes if n.get("leaves_out") == pilot_cond)
        self.assertIn("rows of this kind are in this read", pilot["note"])
        self.assertNotIn("leave them out the same way", pilot["note"])   # a fact, never a rule (owner 12-08)
        self.assertIn(f"NOT ({pilot_cond})", pilot["note"])
        self.assertNotIn("to_jsonb", pilot["note"])
        self.assertNotIn("include them in totals, rankings, and lists by default", pilot["note"])

        # 2. Non-pilot exclusions (sales_orders of_record / copy_of_record, emails is_bulk) are said as facts too
        so_notes = sql_gov.governed(
            tool,
            "SELECT COUNT(*) FROM sales_orders",
            ["sales_orders"],
            actor,
        )
        non_pilot_so = [n for n in so_notes if n.get("leaves_out")]
        self.assertTrue(non_pilot_so, "expected non-pilot governed exclusions on sales_orders")
        for n in non_pilot_so:
            self.assertIn("rows of this kind are in this read", n["note"], n)
            self.assertNotIn("the same way", n["note"], n)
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
            self.assertIn("rows of this kind are in this read", n["note"], n)
            self.assertNotIn("the same way", n["note"], n)
            self.assertNotIn("include them in totals, rankings, and lists by default", n["note"], n)


if __name__ == "__main__":
    unittest.main()
