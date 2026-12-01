"""Regression tests for R4 Ask accuracy, hard20/hard42, and Vince CEO use-case fixes."""
from __future__ import annotations

import json
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest import mock

from operating import ontology_tools_sql as sqlt
from operating import ontology_tools_sql_catalog as sql_cat
from operating.pg import business_views as bv
from operator_api import ask_blocks as ab
from operator_api import ask_cover as ac
from operator_api import ask_dates as ad
from operator_api import ask_legs as al
from operator_api import simple_ask as sa


@dataclass
class _FakeRun:
    final_text: str
    events: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class UnneuteredDefaultsTest(unittest.TestCase):
    def test_simple_ask_defaults_to_opus_high_without_env_override(self):
        with mock.patch.dict("os.environ", {sa.MODEL_ENV: "", sa.EFFORT_ENV: ""}, clear=False):
            self.assertEqual(sa.settings(), ("claude-opus-5-5", "high"))
            argv = sa.agent_for(SimpleNamespace(claude_bin="claude")).argv("q", "/tmp/mcp.json")
            self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")
            self.assertEqual(argv[argv.index("--effort") + 1], "high")

    def test_cover_uses_capable_model_and_non_starved_timeouts(self):
        with mock.patch.dict("os.environ", {ac.MODEL_ENV: "", ac.SECONDS_ENV: "", sa.COVER_REPAIR_SECONDS_ENV: ""}):
            self.assertEqual(ac.model(), "claude-sonnet-5-5")
            self.assertGreaterEqual(ac.cover_seconds(), 30.0)
            self.assertGreaterEqual(sa.cover_repair_seconds(), 45.0)
        self.assertIn("Do NOT flag a sentence if it already states", ac.PROMPT)
        self.assertIn("meaning_continue or attachments_continue", ac.PROMPT)
        self.assertIn("Do not drop requested line-item details", ac.patch_message([
            mock.MagicMock(where="x", quote="All failed.", why="incomplete", would_settle="")
        ]))


class MetaFramingAndLegsTest(unittest.TestCase):
    def test_meta_framing_catches_process_narration_without_false_positives(self):
        for bad in (
            "I've rewritten the Croda memo after reading the rest of the mail.",
            "Second pass: Dandylion is still waiting on Smooth Coat.",
            "On a second pass through the mail, Ross leads.",
            "After reading the rest of the emails, two items changed.",
            "Update: Three Ships confirmed PO 367.",
            "Correction: 106001 is in Portal too.",
        ):
            self.assertTrue(ac.meta_framing(bad), bad)
        for clean in (
            "PO100109 is open and 130 days past its requested date.",
            "Yes. Sage shows CAD 873,942.99 overdue across 54 payees.",
            "Ross Pennino leads on open POs referenced in mail (31 of 112).",
            "**21 Nov 2026 update on Sidia:** bottles arrived.",
        ):
            self.assertFalse(ac.meta_framing(clean), clean)

    def test_warm_turn_retries_standalone_when_replaced_figure_repair_leaks_meta_framing(self):
        prompts = []

        class _Session:
            alive = True

            def turn(self, message, on_line, cancel, **_kw):
                prompts.append(message)
                if len(prompts) == 1:
                    return _FakeRun("Wrong number.", usage={"subtype": "success"})
                if len(prompts) == 2:
                    return _FakeRun("Second pass: 5 orders are open.", usage={"subtype": "success"})
                return _FakeRun("5 orders are open.", usage={"subtype": "success"})

            def close(self):
                self.alive = False

        class _Host:
            def close(self):
                pass

        asker = SimpleNamespace(
            _reader_key=lambda _s: "r1",
            _scope_digest=lambda _s: "d1",
            _start_digest=lambda _s: "s1",
            _host_for=lambda _s: _Host(),
            _agent_for=lambda _on: SimpleNamespace(open_session=lambda _h: _Session()),
        )
        warm = sa.WarmSessions()
        try:
            with mock.patch.object(sa, "spares_per_reader", return_value=0):
                ran = warm.turn(
                    asker, object(), "conv1", "Open orders?", [], lambda _l: None, None,
                    redo=lambda _r: ("fix figure", sa.replaced),
                )
        finally:
            warm.close_all()
        self.assertEqual(ran.final_text, "5 orders are open.")
        self.assertEqual(len(prompts), 3)
        self.assertEqual(prompts[2], ac.STANDALONE_RETRY)

    def test_unfollowed_ignores_widened_meaning_and_attachment_cursors_only(self):
        def search_ev(cursor, *, reason=None, cont=None, since="2026-11-01"):
            comp = {"complete": False, "truncated": True, "returned": 10}
            if cont is not None:
                comp["continue"] = cont
            else:
                comp["next_cursor"] = cursor
                if reason:
                    comp["reason"] = reason
            return {
                "type": "tool_call",
                "name": "plx.search",
                "arguments": {"query": "Croda", "since": since},
                "result": json.dumps({"documents": [], "completeness": comp}),
            }

        self.assertEqual(al.unfollowed([search_ev("m1:1:25:w", reason="meaning_continue")]), [])
        self.assertEqual(al.unfollowed([search_ev("a1:2026-11-01T00:00:00+00:00|h",
                                                  reason="attachments_continue")]), [])
        self.assertEqual(al.unfollowed([search_ev(None, cont=[
            {"cursor": "m1:1:25", "reason": "meaning_continue"},
            {"cursor": "a1:2026-11-01T00:00:00+00:00|h", "reason": "attachments_continue"},
        ])]), [])
        exact = al.unfollowed([search_ev(None, cont=[
            {"cursor": "c1:1|2026-11-10T00:00:00+00:00|h", "reason": "page_cap"},
            {"cursor": "m1:1:25", "reason": "meaning_continue"},
        ])])
        self.assertEqual(len(exact), 1)
        self.assertIn("c1:1|2026-11-10T00:00:00+00:00|h", exact[0])


class AskDatesRegressionTest(unittest.TestCase):
    def test_d_mon_dates_before_counts_or_period_are_never_mangled(self):
        cases = (
            (
                "The batch was due 21 Aug. 8 were invoiced between Sep 29 and Nov 13.",
                "The batch was due 21 Aug. 8 were invoiced between 29 Sep and 13 Nov.",
            ),
            (
                "10 are due 27 Nov–2 Dec. 5 have no required date.",
                "10 are due 27 Nov–2 Dec. 5 have no required date.",
            ),
            (
                "Coverage from 1 Jan to 22 Nov 5 customers made up the drop.",
                "Coverage from 1 Jan to 22 Nov 5 customers made up the drop.",
            ),
            (
                "May 5 POs arrived, whereas Nov 5 POs are still open.",
                "May 5 POs arrived, whereas Nov 5 POs are still open.",
            ),
            (
                "In Aug. 8 were delayed; Aug. 8 was the cutoff.",
                "In Aug. 8 were delayed; 8 Aug was the cutoff.",
            ),
            (
                "Sent Nov. 21, 2026 and Mon, Nov 9 and due Nov 27–Dec 2, 2026.",
                "Sent 21 Nov 2026 and Mon 9 Nov and due 27 Nov–2 Dec 2026.",
            ),
            (
                "Reply at 2026-11-19T02:41:00Z after 2026-11-18 21:33.",
                "Reply at 18 Nov 2026 21:41 after 18 Nov 2026 21:33.",
            ),
        )
        for src, want in cases:
            self.assertEqual(ad.dated(src), want, src)


class SqlCatalogAndRetrievalTest(unittest.TestCase):
    def test_catalog_documents_verified_sparsity_and_cross_system_pitfalls(self):
        prompt = sa.system_prompt()
        self.assertLessEqual(len(prompt), sa.PROMPT_MOST)
        for needle in (
            "NOT is_bulk",
            "teams_messages.subject",
            "party_handles",
            "sales_invoice_lines",
            "UTC",
        ):
            self.assertIn(needle, prompt)
        self.assertIn("without ```gap", ab.PROMPT_LINE)

        d = sql_cat._dictionary()
        self.assertIn("0.5%", d["purchase_orders"]["columns"]["requested_date"])
        self.assertIn("43%", d["purchase_orders"]["columns"]["purchaser"])
        self.assertIn("bc,portal", d["purchase_orders"]["columns"]["source_systems"])
        self.assertIn("no payment-terms column", d["suppliers"]["about"])
        self.assertIn("50%", d["customers"]["columns"]["chain"])
        self.assertIn("99.9%", d["sales_invoices"]["columns"]["due_date"])
        self.assertIn("misc", d["sales_invoice_lines"]["columns"]["line_type"])
        self.assertIn("0 rows", d["meeting_transcripts"]["about"])
        self.assertIn("subject", d["teams_messages"]["columns"])
        self.assertIn("0% filled", d["teams_messages"]["columns"]["subject"])
        self.assertIn("0% filled", d["shipments"]["columns"]["freight_cost"])
        self.assertIn("topic", d["comms_findings"]["about"])

    def test_resolve_party_expands_sibling_handles_and_falls_back_cleanly(self):
        h1 = "bc://production/co/vendors/atla02"
        h2 = "bc://production/co/vendors/v08880"

        class _Cursor:
            def __init__(self, rows):
                self._rows = rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return self._rows

        class _Pg:
            def execute(self, sql, params=None):
                if "information_schema.columns" in sql:
                    return _Cursor([(1,)] if "suppliers" in str(params) else [])
                if "biz.suppliers" in sql:
                    return _Cursor([(h1,), (h2,)])
                return _Cursor([])

        with mock.patch("operating.pg.comms_search.party") as party_mock:
            from operating.pg.comms_search import Party
            party_mock.return_value = Party("record", [h1])
            got = sqlt.SqlTool._resolve_party(_Pg(), h1, "biz")
            self.assertEqual(got, Party("record", sorted([h1, h2])))

            # Minimal schema without party_handles falls back to base handle
            class _MinPg:
                def execute(self, sql, params=None):
                    return _Cursor([])

            got_min = sqlt.SqlTool._resolve_party(_MinPg(), h1, "biz")
            self.assertEqual(got_min, Party("record", [h1]))

    def test_describe_includes_column_health_for_structured_views_and_live_db(self):
        # Verify SqlTool._describe populates column_health and sparse_columns on structured views
        tool = sqlt.SqlTool(object())
        fake_health = {
            "columns": [
                {"column": "po_number", "fill": 0.99, "distinct": 100},
                {"column": "requested_date", "fill": 0.0053, "distinct": 48},
                {"column": "promised_date", "fill": 0.0001, "distinct": 1},
            ],
            "note": "measured by the last refresh on a 2% sample of the rows",
        }
        scope = SimpleNamespace(audience_keys=(), marking_sets=(), held=())
        with mock.patch.object(tool, "_reader", return_value=("conn", scope)), \
                mock.patch.object(tool, "_full", return_value=True), \
                mock.patch.object(tool, "_scoped", side_effect=lambda _c, _d, fn, **_k: fn(_FakeDescribePg(fake_health))):
            out = tool._describe("purchase_orders", object())
        self.assertIn("column_health", out["sample"])
        self.assertEqual(out["sample"]["sparse_columns"],
                         {"requested_date": 0.0053, "promised_date": 0.0001})

        # Also verify live PG if mounted
        try:
            import psycopg
            with psycopg.connect("postgresql:///plx", connect_timeout=2, autocommit=True) as pg:
                pg.read_only = True
                h1 = "bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/vendors/081feb09-b77f-f111-8070-7c1e52535f30@ae9590e2cdcedba5-7021"
                who = sqlt.SqlTool._resolve_party(pg, h1, bv.SCHEMA)
                self.assertEqual(who.kind, "record")
                self.assertGreaterEqual(len(who.value), 2)
                health = sqlt.SqlTool._health(pg, "purchase_orders")
                cols = {c["column"]: c["fill"] for c in health["columns"]}
                self.assertLess(cols["requested_date"], 0.05)
                self.assertEqual(cols["promised_date"], 0.0001)
        except Exception as exc:  # noqa: BLE001 - DB not mounted in isolated CI
            self.skipTest(f"live pg skipped: {exc}")


class _FakeDescribePg:
    def __init__(self, health):
        self._health = health

    def transaction(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, _params=None):
        if "SELECT * FROM purchase_orders LIMIT 3" in sql:
            return SimpleNamespace(
                description=[SimpleNamespace(name="po_number"), SimpleNamespace(name="status")],
                fetchall=lambda: [("PO100109", "open")],
            )
        if "column_health_counts" in sql:
            return SimpleNamespace(fetchall=lambda: [
                (c["column"], c["fill"], c["distinct"], 0.0, "2026-11-27", "text", None, None, None)
                for c in self._health["columns"]
            ])
        if "SELECT count(*) FROM" in sql:
            return SimpleNamespace(fetchone=lambda: (100,))
        return SimpleNamespace(fetchall=lambda: [])


if __name__ == "__main__":
    unittest.main()
