"""Wave 25 regression tests: typed-figure tracing
false-positive elimination without weakening fabrication, performance, or currency guards
(100% synthetic fixtures). The governed-exclusion notes it also tested left plx.sql on 12-09
with the measures catalogue (``operating.tests.test_ontology_tools_sql``)."""
from __future__ import annotations

import unittest
from decimal import Decimal

from operator_api import ask_refs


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


if __name__ == "__main__":
    unittest.main()
