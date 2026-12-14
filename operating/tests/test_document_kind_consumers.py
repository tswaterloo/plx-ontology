"""Every reader of ``sales_invoices`` / ``sales_invoice_lines`` has a declared meaning for the
two document kinds those views hold (an invoice, a Sage credit note: ``document_kind``).

A credit note is a negative sale: sums of revenue, subtotal and total net it; a COUNT of
invoices or of customers invoiced, the dates that say when an order was invoiced and the rates
an invoice states are over invoices only. A new reader of either view fails here until it is
listed with the decision made for it, so the two kinds are never mixed by accident."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VIEWS = re.compile(r"\bsales_invoices\b|\bsales_invoice_lines\b")

INVOICES_ONLY = "invoices only: reads document_kind = 'invoice'"
NETS = "nets credits: a sum over both kinds (revenue, subtotal, total)"
BY_MEASURE = "takes its rows from a measure's where (governed_truth / measures)"
RECORD = "a record, list or link of the document itself: both kinds are documents"
NAME_ONLY = "names the view (a label, a join map, a doc, a mapping): reads no figure of it"

CONSUMERS: dict[str, tuple[str, bool]] = {
    # (decision, the file's text must name document_kind)
    "operating/currency_audit.py": (INVOICES_ONLY + " (invoice counts); revenue and margin sums by measure", True),
    "operating/numbers_checks.py": (INVOICES_ONLY + " for counts and subjects; sums net credits", True),
    "operating/ontology_tools_business.py": (INVOICES_ONLY + " (invoiced, latest invoice)", True),
    "operating/ontology_tools_packages.py": (INVOICES_ONLY + " (invoice count, listed with its kind); sales net", True),
    "operating/ontology_tools_sql_catalog.py": ("tells the Ask the view holds both kinds and names the field", True),
    "operating/quote_evidence.py": (INVOICES_ONLY + " for the rate an invoice states", True),
    "operating/schedule_productivity.py": (INVOICES_ONLY + " for the latest stated rate", True),
    "operating/pg/business_views.py": ("defines document_kind on both views", True),
    "operating/pg/business_views_credits.py": ("builds the credit-note rows", True),
    "operating/governed_truth.py": (BY_MEASURE + "; qualifies document_kind by alias", True),
    "operating/measures.json": ("invoices_issued and customers_invoiced count invoices only (checked below)", True),
    "operating/fx_rate.py": (NAME_ONLY, False),
    "operating/page_reads.py": (BY_MEASURE + " (sales years net credits: exclusions_sql; counts: invoices_issued)", False),
    "operating/ops_alarms_invoices.py": ("per row: a credit note's line must equal its own subtotal", False),
    "operating/read_ceiling.py": (NAME_ONLY, False),
    "operating/humanize.py": (NAME_ONLY, False),
    "operating/assist_prepared.py": (NAME_ONLY, False),
    "operating/alert_kinds.json": (NAME_ONLY, False),
    "operating/crypto/coverage.json": (NAME_ONLY, False),
    "operating/ontology_tool_contracts.json": (NAME_ONLY, False),
    "operating/record_identity.py": (RECORD, False),
    "operating/typed_graph/models.py": (NAME_ONLY, False),
    "operating/pg/business_comms.py": (RECORD, False),
    "operating/pg/business_views_ar.py": (NAME_ONLY, False),
    "operating/pg/business_views_links.py": (RECORD, False),
    "operating/pg/business_views_parallel.py": (NAME_ONLY, False),
    "operating/pg/comm_links.py": (RECORD, False),
    "operating/pg/door.py": (NETS + " (a customer's total)", False),
    "operating/pg/message_parties.py": (RECORD, False),
    "operating/pg/parties.py": (RECORD, False),
    "operating/pg/party_adjudication.py": ("a customer's activity day: a credit note is activity of that customer too", False),
    "operating/pg/teams_links.py": (RECORD, False),
    "operator_api/ask_evidence.py": (RECORD, False),
    "operator_api/backend.py": (RECORD, False),
    "operator_api/page_parts.py": (NAME_ONLY, False),
    "operator_api/page_sql.py": (RECORD, False),
    "operator_api/record_summary.py": (RECORD, False),
    "operator_api/source_links.py": (NAME_ONLY, False),
    # readers added since: each decision read from the file (12-09 red-on-main triage)
    "operating/numbers_invariants.py": ("per row checks of remaining; the sums over invoices read document_kind = 'invoice'", True),
    "operating/pg/cash_reads.py": ("carries document_kind into each row's kind (invoice, debit, credit): never mixed", True),
    "operating/pg/receivable_reads.py": ("selects document_kind with each row", True),
    "operating/pg/business_views_contract.py": (NAME_ONLY, False),
    "operating/pg/business_views_twins.py": (NAME_ONLY, False),
    "operating/pg/business_views_zeros.py": (NAME_ONLY, False),
    "operating/proactive_cash.py": (NAME_ONLY + " (reads through cash_reads)", False),
}


def _scan() -> set[str]:
    found: set[str] = set()
    for top in ("operating", "operator_api"):
        for path in (ROOT / top).rglob("*"):
            rel = path.relative_to(ROOT).as_posix()
            if path.suffix not in (".py", ".json") or "/tests/" in rel or path.name.startswith("test_"):
                continue
            if VIEWS.search(path.read_text(encoding="utf-8", errors="ignore")):
                found.add(rel)
    return found


class DocumentKindConsumers(unittest.TestCase):
    def test_every_reader_of_the_invoice_views_has_a_declared_decision(self):
        found = _scan()
        self.assertEqual(sorted(found - set(CONSUMERS)), [],
                         "a new reader of sales_invoices / sales_invoice_lines: decide how it treats "
                         "document_kind (invoice, credit_note) and list it in CONSUMERS")
        self.assertEqual(sorted(set(CONSUMERS) - found), [], "listed but no longer reads the views")

    def test_a_reader_that_counts_invoices_names_the_kind(self):
        for rel, (decision, names_kind) in CONSUMERS.items():
            if names_kind:
                text = (ROOT / rel).read_text(encoding="utf-8")
                self.assertIn("document_kind", text, f"{rel}: {decision}")

    def test_counts_of_invoices_and_customers_invoiced_are_invoices_only(self):
        by_id = {m["id"]: m for m in json.loads((ROOT / "operating/measures.json").read_text())["measures"]}
        for mid in ("invoices_issued", "customers_invoiced"):
            self.assertIn("document_kind = 'invoice'", by_id[mid]["where"], mid)
        self.assertIn("document_kind = 'invoice'", by_id["invoices_issued"]["reconcile"]["where"])
        for mid in ("revenue", "gross_margin", "revenue_without_cost"):
            self.assertNotIn("document_kind", by_id[mid]["where"], f"{mid} nets the credits")

    def test_a_sum_that_nets_credits_takes_the_exclusions_without_the_kind(self):
        from operating import measures
        self.assertIn("document_kind", measures.where_sql("invoices_issued"))
        self.assertNotIn("document_kind", measures.exclusions_sql("invoices_issued"))
        self.assertIn("record_class", measures.exclusions_sql("invoices_issued"))

    def test_the_views_declare_the_field_for_the_ask(self):
        from operating.pg import business_views as bv
        for name in ("sales_invoices", "sales_invoice_lines"):
            col = bv.VIEWS[name].col("document_kind")
            self.assertIsNotNone(col, name)
            self.assertIn("credit_note", col.doc)


if __name__ == "__main__":
    unittest.main()
