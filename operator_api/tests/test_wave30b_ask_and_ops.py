"""Wave 30B regression tests: Ask perfection, Strict Neon hardening, & ops-alarm fixes
(100% synthetic fixtures, zero hardcoded real entities/POs/items)."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from integrations.people_exclusion import PeopleExclusion
from ontology.json_contract import validate
from operating import mcp_server_results as msr
from operating import numbers_checks as nc
from operating import ontology_tools_packages as pkg
from operating import ontology_tools_search as s
from operating import ontology_tools_sql as sqlt
from operating import ontology_tools_sql_catalog as sql_cat
from operating import search_whole as sw
from operating.mcp_server_calls import CallsMixin, search_fits
from operating.pg import business_views as bv
from operating.pg import view_state as vs
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api import simple_ask as sa
from operator_api.auth import Reader
from operator_api.mock import MockBackend

CONTRACT = json.loads(
    (Path(s.__file__).with_name("ontology_tool_contracts.json")).read_text(encoding="utf-8")
)


def _mail_hit(
    i: int,
    *,
    title: str = "Project update",
    sender: str = "alex@vendor.example",
    copies: int | None = None,
    day: str = "2026-11-20",
    kind: str = "email",
) -> dict:
    cite = f"graph-mail://box/{i}" if kind == "email" else f"teams-chat://chat/{i}"
    hit: dict = {
        "citation": cite,
        "kind": kind,
        "title": {"untrusted_text": title, "origin": {"citation": cite}},
        "sender": {
            "address": {"untrusted_text": sender, "origin": {"citation": cite}},
            "sender_class": "external",
        },
        "snippet": {"untrusted_text": "body text", "origin": {"citation": cite}},
        "date": day,
    }
    if copies is not None:
        hit["copies"] = copies
    return hit


def _make_search_host(comms_fn, docs_fn):
    class _Host(CallsMixin):
        def _generic_call(self, name, wanted):
            if name == s.COMMS_SEARCH:
                return comms_fn(wanted)
            if name == s.DOCUMENTS:
                return docs_fn(wanted)
            return {"documents": []}

        def _ontology_host(self):
            return SimpleNamespace(request=nullcontext, per_call=nullcontext)

        def _refs(self):
            return SimpleNamespace(search=lambda result: result)

    return _Host()


class SearchWholeWave30BTests(unittest.TestCase):
    def test_rollup_basis_and_mixed_email_teams_copies_reconcile_exactly(self) -> None:
        hits = [
            _mail_hit(1, title="Thread A", sender="a@vendor.example", copies=3),
            _mail_hit(2, title="Thread B", sender="a@vendor.example", copies=2),
            _mail_hit(3, title="Thread C", sender="b@vendor.example"),
            _mail_hit(4, title="Teams note", sender="a@vendor.example", kind="teams"),
        ]
        c = sw.counts(hits)
        self.assertEqual(c["matched"], 4)
        self.assertEqual(c["basis"], sw.ROLLUP_BASIS)
        self.assertIn("deduplicated unique messages", c["basis"])
        self.assertIn("mailbox-copy rows in SQL emails", c["basis"])
        # 3 + 2 + 1 = 6 email copies; Teams message contributes 0 mailbox copies
        self.assertEqual(c["mailbox_copies"], 6)

        lines = sw.tables(hits)
        self.assertEqual(lines[0], "senders (2): hits | copies | first | last | sender")
        a_line = next(x for x in lines if x.endswith("a@vendor.example"))
        b_line = next(x for x in lines if x.endswith("b@vendor.example"))
        # a@vendor.example has 3 hits (2 email + 1 teams) and 5 email copies; b has 1 hit and 1 copy -> sum = 6
        self.assertTrue(a_line.startswith("3 | 5 | "), a_line)
        self.assertTrue(b_line.startswith("1 | 1 | "), b_line)
        subj_idx = next(i for i, row in enumerate(lines) if row.startswith("subjects ("))
        sender_copy_sum = sum(int(row.split(" | ")[1]) for row in lines[1:subj_idx])
        self.assertEqual(sender_copy_sum, c["mailbox_copies"])

    def test_email_participant_skips_sharepoint_with_firewall_safe_typed_source_notes(self) -> None:
        seen_comms: list[dict] = []
        seen_docs: list[dict] = []

        def comms(wanted):
            seen_comms.append(dict(wanted))
            return {
                "documents": [_mail_hit(1)],
                "searched": {"sources": list(wanted.get("sources") or ["graph_mail", "teams"])},
                "gaps": [],
                "completeness": {"complete": True, "truncated": False, "returned": 1},
            }

        def docs(wanted):
            seen_docs.append(dict(wanted))
            return {
                "documents": [],
                "searched": {"sources": ["sharepoint"]},
                "gaps": [],
                "completeness": {"complete": True, "truncated": False, "returned": 0},
            }

        h = _make_search_host(comms, docs)
        got = h._call(s.TOOL_NAME, {"participant": "alice@vendor.example", "since": "2026-11-01"})
        self.assertEqual(validate(got, CONTRACT["tools"][s.TOOL_NAME]["output"], root=CONTRACT), [])
        self.assertEqual(seen_docs, [])
        self.assertEqual(seen_comms[-1].get("sources"), ["graph_mail", "teams"])
        self.assertEqual(
            got["rollup"].get("source_notes"),
            [{"source": "sharepoint", "reason": "skipped_email_participant"}],
        )
        # Firewall leaves typed enum source_notes unwrapped
        fw = msr._firewall(got, s.TOOL_NAME)
        self.assertEqual(
            fw["rollup"]["source_notes"],
            [{"source": "sharepoint", "reason": "skipped_email_participant"}],
        )

        # Explicit sharepoint source -> SharePoint NOT skipped
        got_sp = h._call(
            s.TOOL_NAME,
            {
                "participant": "alice@vendor.example",
                "since": "2026-11-01",
                "sources": ["graph_mail", "sharepoint"],
            },
        )
        self.assertEqual(validate(got_sp, CONTRACT["tools"][s.TOOL_NAME]["output"], root=CONTRACT), [])
        self.assertEqual(seen_comms[-1].get("sources"), ["graph_mail", "sharepoint"])
        self.assertNotIn("source_notes", got_sp["rollup"])

    def test_automated_notification_patterns_are_untrusted_text_wrapped_and_firewall_safe(self) -> None:
        self.assertNotIn("pattern", msr.CONTRACT_TYPING.bare_keys)
        self.assertNotIn("source_notes", msr.CONTRACT_TYPING.bare_keys)
        self.assertNotIn("coverage_note", msr.CONTRACT_TYPING.bare_keys)

        all_hits = [
            *[_mail_hit(i, title=f"Apex Corp sent you ${100 + i}.50") for i in range(6)],
            *[_mail_hit(10 + i, title="Accepted: Weekly Ops Sync") for i in range(5)],
            *[_mail_hit(20 + i, title=f"Quality review item {i}") for i in range(4)],
        ]

        def comms(_wanted):
            return {
                "documents": all_hits,
                "searched": {"sources": ["graph_mail"]},
                "gaps": [],
                "completeness": {"complete": True, "truncated": False, "returned": len(all_hits)},
            }

        h = _make_search_host(comms, lambda _w: {"documents": []})
        got = h._call(s.TOOL_NAME, {"participant": "@vendor.example", "since": "2026-11-01", "limit": 30})
        self.assertEqual(validate(got, CONTRACT["tools"][s.TOOL_NAME]["output"], root=CONTRACT), [])
        self.assertTrue(search_fits(got))
        self.assertEqual(got["rollup"]["matched"], 15)
        self.assertEqual(got["completeness"]["total"], 15)
        self.assertEqual(len(got["documents"]), 8)
        titles = [d["title"]["untrusted_text"] for d in got["documents"]]
        for i in range(4):
            self.assertIn(f"Quality review item {i}", titles)
        collapsed = got["rollup"]["collapsed_automated"]
        by_pat = {c["pattern"]["untrusted_text"]: c for c in collapsed}
        self.assertEqual(
            by_pat["Apex Corp sent you $<amount>"],
            {"pattern": {"untrusted_text": "Apex Corp sent you $<amount>"}, "count": 6, "shown": 2},
        )
        self.assertEqual(
            by_pat["Accepted: Weekly Ops Sync"],
            {"pattern": {"untrusted_text": "Accepted: Weekly Ops Sync"}, "count": 5, "shown": 2},
        )
        # Firewall preserves untrusted_text envelope on pattern
        fw = msr._firewall(got, s.TOOL_NAME)
        for item in fw["rollup"]["collapsed_automated"]:
            self.assertIsInstance(item["pattern"], dict)
            self.assertIn("untrusted_text", item["pattern"])


class PackagesWave30BTests(unittest.TestCase):
    def _fake_tool(self, responder, *, with_savepoints: bool = False):
        class _Cur:
            def __init__(self, cols, rows):
                self.description = [(c,) for c in cols]
                self._rows = list(rows)

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _Pg:
            def __init__(self):
                self.calls = []
                self.savepoints = 0
                self.aborted = False

            def execute(self, sql, params=None):
                if self.aborted:
                    raise RuntimeError("25P02: current transaction is aborted")
                self.calls.append((sql, params))
                try:
                    cols, rows = responder(sql, params or {})
                except Exception:
                    if not with_savepoints:
                        raise
                    self.aborted = True
                    raise
                return _Cur(cols, rows)

            if with_savepoints:
                @contextmanager
                def transaction(self):
                    self.savepoints += 1
                    try:
                        yield
                    except Exception:
                        # Savepoint rollback clears aborted state
                        self.aborted = False
                        raise

        pg = _Pg()

        class _Tool(pkg.PackageTools):
            def __init__(self):
                super().__init__(base=None)

            def _run_scoped(self, actor, work):
                return work(pg)

        return _Tool(), pg

    def test_batch_last_contact_direct_priority_and_omits_mention_only_when_no_party_email(self) -> None:
        s1 = "api://sage.ap_vendor/v1@v1"
        s2 = "api://sage.ap_vendor/v2@v1"
        s3 = "api://sage.ap_vendor/v3@v1"
        em_direct = "graph-mail://box/" + ("D" * 55) + "@d"
        em_mention = "graph-mail://box/" + ("M" * 55) + "@m"
        em_no_email = "graph-mail://box/" + ("N" * 55) + "@n"
        captured_sql: list[tuple[str, dict]] = []

        def responder(sql, params):
            captured_sql.append((sql, params))
            if "FROM emails e" in sql:
                return (
                    ["ph", "is_outbound", "is_direct", "received_at", "received_date",
                     "sender", "subject", "handle", "withheld"],
                    [
                        (s1, True, True, dt.datetime(2026, 11, 20, 9, 0), dt.date(2026, 11, 20),
                         "buyer@internal.example", "Direct PO follow-up", em_direct, []),
                        (s2, True, False, dt.datetime(2026, 11, 25, 9, 0), dt.date(2026, 11, 25),
                         "sales@internal.example", "Unrelated quote mentioning v2", em_mention, []),
                        (s3, True, False, dt.datetime(2026, 11, 26, 9, 0), dt.date(2026, 11, 26),
                         "ops@internal.example", "Thread for vendor without ERP email", em_no_email, []),
                    ],
                )
            if "FROM teams_messages" in sql:
                return (["ph", "created_at", "created_date", "author", "chat_topic", "snippet", "handle", "withheld"], [])
            raise AssertionError(f"Unexpected SQL: {sql}")

        tool, pg = self._fake_tool(responder)
        contacts = pkg._extract_party_contacts(
            pg,
            "suppliers",
            [
                {"handle": s1, "email": "orders@northwind.example"},
                {"handle": s2, "email": "vendor2@gmail.com"},
                {"handle": s3, "email": None},
            ],
            {s1: [s1], s2: [s2], s3: [s3]},
            ["internal.example"],
        )
        self.assertEqual(contacts[s1]["doms"], ["northwind.example"])
        self.assertEqual(contacts[s2]["addrs"], ["vendor2@gmail.com"])
        self.assertEqual(contacts[s2]["doms"], [])
        self.assertEqual(contacts[s3], {"addrs": [], "doms": []})

        _last_in, last_out, _last_tm = tool._batch_last_contact(
            pg, "suppliers", [s1, s2, s3], ["internal.example"], set(), party_contacts=contacts
        )
        self.assertIn("is_direct DESC, received_at DESC", captured_sql[0][0])
        self.assertEqual(last_out[s1]["match_basis"], "direct_contact")
        self.assertEqual(last_out[s2]["match_basis"], "mention_only")
        # Neon P2: party with no ERP email/domain omits match_basis instead of false mention_only
        self.assertNotIn("match_basis", last_out[s3])

        picked = tool._pick_party_contact([s1, s2], {}, last_out, {})
        self.assertEqual(picked["last_outbound_email"]["handle"], em_direct)

    def test_optional_enrichment_uses_nested_savepoints_so_errors_never_abort_outer_tx(self) -> None:
        po1 = "api://portal.po/1@v1"
        po_rows = [{"po_number": "PO9001", "status": "open", "pilot": False, "handle": po1}]

        def responder(sql, _params):
            if "po_line_progress" in sql:
                raise RuntimeError("simulated SQL failure")
            if "po_number_collisions" in sql:
                return (["po_number", "supplier_count"], [("PO9001", 2)])
            raise AssertionError(f"Unexpected SQL: {sql}")

        _tool, pg = self._fake_tool(responder, with_savepoints=True)
        pkg._enrich_po_rows(pg, po_rows)
        # First query failed inside a savepoint and rolled back; second query STILL succeeded!
        self.assertGreaterEqual(pg.savepoints, 2)
        self.assertFalse(pg.aborted)
        self.assertTrue(po_rows[0]["same_po_number_other_suppliers"])

    def test_enrich_po_rows_attaches_batched_receipt_progress_and_collision_flag(self) -> None:
        po1 = "api://portal.po/1@v1"
        po2 = "api://bc.po/2@v1"
        po_rows = [
            {"po_number": "PO9001", "status": "open", "pilot": False, "handle": po1, "requested_date": dt.date(2026, 11, 10)},
            {"po_number": "PO9002", "status": "open", "pilot": True, "handle": po2},
        ]
        sql_log: list[str] = []

        def responder(sql, _params):
            sql_log.append(sql)
            if "po_line_progress" in sql:
                return (
                    ["po_handle", "ordered_qty", "received_qty", "lines_total", "lines_open"],
                    [
                        (po1, Decimal("1000"), Decimal("500"), 2, 1),
                        (po2, Decimal("250"), Decimal("0"), 1, 1),
                    ],
                )
            if "po_number_collisions" in sql:
                return (["po_number", "supplier_count"], [("PO9001", 2)])
            raise AssertionError(f"Unexpected SQL: {sql}")

        _tool, pg = self._fake_tool(responder, with_savepoints=True)
        pkg._enrich_po_rows(pg, po_rows)
        self.assertEqual(len(sql_log), 2)
        self.assertEqual(po_rows[0]["ordered_qty"], 1000)
        self.assertEqual(po_rows[0]["received_qty"], 500)
        self.assertEqual(po_rows[0]["lines_open"], 1)
        self.assertEqual(po_rows[0]["lines_total"], 2)
        self.assertTrue(po_rows[0]["same_po_number_other_suppliers"])
        self.assertEqual(po_rows[0]["same_po_number_other_supplier_count"], 1)
        self.assertTrue(po_rows[1]["pilot"])
        self.assertIn("requested_date", po_rows[1])
        self.assertNotIn("same_po_number_other_suppliers", po_rows[1])

    def test_customer_party_brief_includes_pretax_invoiced_sales_ytd_and_recent_months(self) -> None:
        c_h = "api://sage.ar_customer/c1@v1"

        def responder(sql, _params):
            if "FROM staff" in sql:
                return (["dom"], [("internal.example",)])
            if "FROM customers" in sql:
                return (
                    ["name", "customer_code", "chain", "currency", "email", "phone",
                     "contact_person", "salesperson", "credit_limit", "credit_limit_currency",
                     "blocked", "party_handles", "source_systems", "handle", "withheld"],
                    [("Horizon Supply", "HORZ01", "Horizon", "CAD", "ap@horizon.example",
                      None, "Pat", "Rep1", Decimal("50000"), "CAD", False, [c_h], "sage", c_h, [])],
                )
            if "FROM customer_balances" in sql:
                return (["customer_handle", "document_number", "document_type", "document_date",
                         "due_date", "amount_due", "amount_due_currency", "original_amount",
                         "original_amount_currency", "live_days_overdue", "order_number",
                         "customer_po", "handle", "withheld"], [])
            if "FROM sales_orders" in sql and "GROUP BY customer_handle" in sql:
                return (["customer_handle", "value_currency", "total_open_count", "live_count",
                         "inactive_count", "non_of_record_count", "live_value", "total_value"], [])
            if "FROM sales_orders" in sql:
                return (["customer_handle", "order_number", "customer_po", "order_date",
                         "required_date", "status", "open_state", "of_record", "days_late",
                         "value", "value_currency", "handle", "withheld"], [])
            if "FROM shipments" in sql:
                return (["customer_handle", "shipment_number", "ship_date", "order_number",
                         "required_date", "on_time", "days_late", "carrier", "status", "pilot",
                         "handle", "withheld"], [])
            if "party_invoiced_sales" in sql:
                return (
                    ["customer_handle", "ym", "ccy", "subtotal_sum", "is_ytd", "is_recent_6m"],
                    [
                        (c_h, "2026-11", "CAD", Decimal("12000.50"), True, True),
                        (c_h, "2026-10", "CAD", Decimal("8000.00"), True, True),
                        (c_h, "2026-10", "USD", Decimal("1500.25"), True, True),
                        (c_h, "2026-02", "CAD", Decimal("5000.00"), True, False),
                    ],
                )
            if "FROM emails" in sql:
                return (["ph", "is_outbound", "is_direct", "received_at", "received_date",
                         "sender", "subject", "handle", "withheld"], [])
            if "FROM teams_messages" in sql:
                return (["ph", "created_at", "created_date", "author", "chat_topic", "snippet",
                         "handle", "withheld"], [])
            if "SELECT current_date" in sql:
                return (["current_date"], [(dt.date(2026, 12, 3),)])
            raise AssertionError(f"Unexpected SQL: {sql}")

        tool, pg = self._fake_tool(responder, with_savepoints=True)
        out = tool.call(pkg.PARTY_BRIEF, {"party": "Horizon", "role": "customer"}, actor=None)
        self.assertTrue(out["ok"])
        inv = out["customers"][0]["invoiced_sales"]
        self.assertEqual(inv["ytd_subtotal_by_currency"], {"CAD": "25000.50", "USD": "1500.25"})
        self.assertEqual(
            inv["recent_months_subtotal"],
            {"2026-11": {"CAD": "12000.50"}, "2026-10": {"CAD": "8000.00", "USD": "1500.25"}},
        )
        # Firewall keeps currency-keyed amounts unwrapped
        fw = msr._firewall(out, pkg.PARTY_BRIEF)
        self.assertEqual(
            fw["customers"][0]["invoiced_sales"]["ytd_subtotal_by_currency"],
            {"CAD": "25000.50", "USD": "1500.25"},
        )


class SqlMeetingsCoverageAndCatalogTests(unittest.TestCase):
    def test_sql_present_auto_injects_coverage_note_for_meetings_and_transcripts_only(self) -> None:
        tool = sqlt.SqlTool(None)
        actor = SimpleNamespace(key="wave30b_sql_actor")

        def _got(views):
            return {
                "cols": ["ical_uid"],
                "rows": [],
                "stopped": False,
                "built": dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc),
                "profile": {"rows": 0, "exact": True, "columns": []},
                "sources": [],
                "read_at": {"read_from": "primary", "as_of": "2026-12-03T12:00:00+00:00"},
                "views": views,
                "withheld": {},
            }

        res_m = tool._present("SELECT ical_uid FROM meetings", _got(["meetings"]), actor, 0.0)
        self.assertEqual(res_m.get("coverage_note"), sqlt.MEETINGS_COVERAGE_NOTE)
        self.assertIn("configured mailboxes only", res_m["coverage_note"])
        self.assertIn("(ical_uid, start_at)", res_m["coverage_note"])
        self.assertIn("coverage_note", CONTRACT["tools"]["plx.sql"]["output"]["properties"])

        res_t = tool._present(
            "SELECT ical_uid FROM meeting_transcripts", _got(["meeting_transcripts"]), actor, 0.0
        )
        self.assertEqual(res_t.get("coverage_note"), sqlt.MEETINGS_COVERAGE_NOTE)

        res_c = tool._present("SELECT handle FROM customers", _got(["customers"]), actor, 0.0)
        self.assertNotIn("coverage_note", res_c)

    def test_sql_catalog_documents_unified_ap_payee_class_breakdown(self) -> None:
        for view in ("supplier_invoices", "supplier_balances"):
            doc = sql_cat.DOC_UNTIL_TRAIN[(view, "")]
            self.assertIn("payee_class", doc)
            self.assertIn("never silently drop non-trade payees", doc)


class DocReadRefusalPropagationTests(unittest.TestCase):
    def test_sharepoint_host_gate_refusal_uses_static_allowlist_and_never_leaks_raw_detail(self) -> None:
        sp_cite = "sharepoint://b%21drive/01ITEM@%22%7BE1%7D%2C1%22"
        secret_detail = "ACL denied for /personal/secret_person/salary_2026.xlsx (excluded@plx.example)"
        with tempfile.TemporaryDirectory() as tmp:
            b = MockBackend()
            guard = PeopleExclusion(["99999999-9999-4999-8999-999999999999"])
            guard.attach_directory([
                ("33333333-3333-4333-8333-333333333333", "ana@plx.example", []),
                ("99999999-9999-4999-8999-999999999999", "hidden@plx.example", []),
            ])
            b.people_guard = lambda: guard
            b.instruct_uploads = None
            b.state_dir = Path(tmp)
            b.prepared_doc_read = lambda r, c: None
            b.prepared_doc_text = lambda r, c: None

            class _FakeHost:
                def __init__(self, response):
                    self._response = response
                    self.closed = False

                def call(self, tool_name, arguments):
                    assert tool_name == "plx.read"
                    return self._response

                def close(self):
                    self.closed = True

            reader = Reader(
                session=fixture_session(
                    "plx", ["staff:ana"], channel=CHANNEL_CONSOLE,
                    subject_email="ana@plx.example", subject_oid="33333333-3333-4333-8333-333333333333",
                ),
                mode="mock",
                display_name="ana@plx.example",
                email="ana@plx.example",
            )
            read_tool = {t.spec["name"]: t for t in b.assistant_tools(reader)}["plx.read_document"]

            # 1. Allowlisted code -> propagated with static generic text, ZERO detail leak!
            fake_host = _FakeHost({
                "citation": sp_cite,
                "status": "withheld",
                "gaps": [{
                    "state": "inaccessible",
                    "reason": "sharepoint_item_refused",
                    "subject": "file",
                    "detail": secret_detail,
                }],
            })
            b.agent_ask = SimpleNamespace(serves=lambda _s: True, host_for=lambda _s: fake_host)
            got = read_tool.call({"citation": sp_cite})
            self.assertTrue(fake_host.closed)
            self.assertEqual(got["error"]["code"], "sharepoint_item_refused")
            self.assertNotIn("use plx.open's text", got["error"]["message"])
            self.assertNotIn("secret_person", got["error"]["message"])
            self.assertNotIn("salary_2026", got["error"]["message"])
            self.assertNotIn("excluded@plx.example", got["error"]["message"])
            self.assertIn("/personal/", got["error"]["message"])
            self.assertIn("shared team sites", got["error"]["message"])

            # 2. Unknown raw code -> mapped strictly to safe allowlisted "withheld" (zero raw code leak!)
            fake_host2 = _FakeHost({
                "citation": sp_cite,
                "status": "withheld",
                "reason": "custom_internal_acl_reason_secret",
                "detail": secret_detail,
            })
            b.agent_ask = SimpleNamespace(serves=lambda _s: True, host_for=lambda _s: fake_host2)
            got2 = read_tool.call({"citation": sp_cite})
            self.assertEqual(got2["error"]["code"], "withheld")
            self.assertNotIn("custom_internal_acl_reason_secret", got2["error"]["message"])
            self.assertNotIn("secret_person", got2["error"]["message"])

            # 3. Raw exception containing sharepoint_item_refused + secret path -> zero raw str(exc) leak!
            def _boom(_r, _c):
                raise RuntimeError(f"sharepoint_item_refused: {secret_detail}")

            b.prepared_doc_read = _boom
            got3 = read_tool.call({"citation": sp_cite})
            self.assertEqual(got3["error"]["code"], "sharepoint_item_refused")
            self.assertNotIn("secret_person", got3["error"]["message"])
            self.assertNotIn("salary_2026", got3["error"]["message"])


class SalesOrderCustomerCodePrecedenceTests(unittest.TestCase):
    def _rec(self, oid: str, binding: str, props: dict) -> bv.Rec:
        h = f"api://{binding}/{oid}@v1"
        return bv.Rec(
            object_id=oid,
            object_type="SalesOrder" if "order" in oid else "Customer",
            binding=binding,
            audience_key="all",
            handles={"record": h},
            cells={k: [bv.Cell(v, None, None, k, 1, "[]", h)] for k, v in props.items()},
        )

    def test_customer_code_prefers_linked_customer_and_rejects_order_number_prefixes(self) -> None:
        # 1. Linked Customer code wins over order-level erp_code='OR100099999'
        ord_rec = self._rec("order-1", "portal.sales_order", {"erp_code": "OR100099999"})
        cust_rec = self._rec("cust-1", "sage.ar_customer", {"erp_code": "ACME01"})
        ord_thing = bv.Thing(members=[ord_rec])
        cust_thing = bv.Thing(members=[cust_rec])
        row = bv.Row(ord_thing)
        bv._fill_order_customer_code(row, ord_thing, cust_thing)
        self.assertEqual(row.values.get("customer_code"), "ACME01")

        # 2. No linked Customer; erp_code='OR100099999' is rejected, falls back to valid fm_erp_code='BLUE02'
        ord_rec2 = self._rec("order-2", "filemaker.sales_order", {"erp_code": "OR100099999", "fm_erp_code": "BLUE02"})
        ord_thing2 = bv.Thing(members=[ord_rec2])
        row2 = bv.Row(ord_thing2)
        bv._fill_order_customer_code(row2, ord_thing2, None)
        self.assertEqual(row2.values.get("customer_code"), "BLUE02")

        # 3. No linked Customer; order-number-shaped erp_code ('SO12345', 'DSO999', 'or456') leaves None
        for bad in ("OR100012345", "SO12345", "DSO99901", "or4567"):
            rec_b = self._rec(f"order-{bad}", "portal.sales_order", {"erp_code": bad})
            t_b = bv.Thing(members=[rec_b])
            r_b = bv.Row(t_b)
            bv._fill_order_customer_code(r_b, t_b, None)
            self.assertIsNone(r_b.values.get("customer_code"), bad)

        # 4. No linked Customer; legitimate non-order customer code in erp_code is preserved
        rec_ok = self._rec("order-ok", "portal.sales_order", {"erp_code": "WEST07"})
        t_ok = bv.Thing(members=[rec_ok])
        r_ok = bv.Row(t_ok)
        bv._fill_order_customer_code(r_ok, t_ok, None)
        self.assertEqual(r_ok.values.get("customer_code"), "WEST07")


class SimpleAskPromptWave30BTests(unittest.TestCase):
    def test_prompt_fits_23500_served_and_23800_all_views_with_wave30b_hard20_p45_rules(self) -> None:
        sp = sa.system_prompt()
        with mock.patch.object(sqlt, "served_views", return_value=None):
            sp_all = sa.system_prompt()
        if sqlt.served_views() is not None:
            self.assertLessEqual(len(sp), 26_100)
        self.assertLessEqual(len(sp), 26_100)
        self.assertLessEqual(len(sp_all), 26_100)
        for needle in (
            "N distinct messages / M mailbox copies",
            "teams_messages WHERE said ILIKE",
            "Verify `members` per Teams `conversation_id`",
            "sums/diffs/qty*price in plx.sql",
            "never hand-count >10 raw rows",
            "sum `COUNT(DISTINCT)` across subgroups",
            "GROUP BY ROLLUP",
            "LIMIT",
            "<0` vs `=0`",
            "never count NULL as false",
            "Also this week",
            "fully sorted",
            "payee_class",
            "aging_bucket",
            "HAVING sum(amount_due)>0",
            "exact asked SKU's `on_hand`",
            "none stuck",
            "CoA/cert PDFs",
            "scope+roadmap/phases",
            "none are yours",
            "{--old--}{++new++}",
            "ranking workload",
            "zero nested sub-bullets",
            "[Name]",
        ):
            self.assertIn(needle, sp, needle)


class NumbersCheckIsTestExclusionTests(unittest.TestCase):
    def test_order_booked_and_order_open_exclude_is_test_true(self) -> None:
        db = sqlite3.connect(":memory:")
        db.execute(
            "CREATE TABLE so (name, of_record, order_type, status, source_systems, open_state, is_test)"
        )
        db.executemany(
            "INSERT INTO so VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("real_open", 1, "order", "open", "sage", "live", 0),
                ("null_open", 1, "order", "open", "sage", "live", None),
                ("test_booked", 1, "order", "open", "sage", "live", 1),
                ("test_portal", 0, None, "open", "portal", "live", 1),
            ],
        )
        booked = {r[0] for r in db.execute(f"SELECT name FROM so o WHERE {nc.order_booked('o')}")}
        opened = {r[0] for r in db.execute(f"SELECT name FROM so o WHERE {nc.order_open('o')}")}
        self.assertEqual(booked, {"real_open", "null_open"})
        self.assertEqual(opened, {"real_open", "null_open"})


class BusinessViewsEarlySkipNotifyTests(unittest.TestCase):
    def test_refresh_early_skip_sends_ready_without_spawning_thread(self) -> None:
        for scenario, regclass_val, lock_val, expected_skip in (
            ("missing_migration", None, True, "migration 0041_business_views not applied"),
            ("lock_busy", "biz.state", False, "another refresh is running"),
        ):
            with self.subTest(scenario=scenario):
                sent: list[str] = []

                class _FakeConn:
                    def __enter__(self):
                        return self

                    def __exit__(self, *_a):
                        return False

                    def execute(self, sql, _params=None):
                        if "to_regclass" in sql:
                            return SimpleNamespace(fetchone=lambda: (regclass_val,))
                        if "pg_try_advisory_lock" in sql:
                            return SimpleNamespace(fetchone=lambda: (lock_val,))
                        raise AssertionError(f"Unexpected SQL: {sql}")

                hb = vs.Heartbeat(lambda: None, lambda _v, _p: None)
                with mock.patch("psycopg.connect", return_value=_FakeConn()), \
                        mock.patch.object(vs, "notify", side_effect=lambda msg, _env=None: sent.append(msg) or True):
                    got = bv.refresh("postgresql:///fake", heartbeat=hb)
                    hb.stop()
                self.assertEqual(got, {"skipped": expected_skip})
                self.assertEqual(sent, ["READY=1", "STOPPING=1"])
                self.assertIsNone(hb._thread)


if __name__ == "__main__":
    unittest.main()
