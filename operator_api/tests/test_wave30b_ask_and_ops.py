"""Wave 30B regression tests: Ask perfection, Strict Neon hardening, & ops-alarm fixes
(100% synthetic fixtures, zero hardcoded real entities/POs/items)."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from integrations.people_exclusion import PeopleExclusion
from ontology.json_contract import validate
from operating import mcp_server_results as msr
from operating import numbers_checks as nc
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
        self.assertIn("captured calendars only", res_m["coverage_note"])
        self.assertIn("mail_coverage", res_m["coverage_note"])
        self.assertIn("does not prove no meetings", res_m["coverage_note"])
        # meetings is one row per meeting: the note no longer asks the reader to deduplicate
        self.assertNotIn("deduplicate", res_m["coverage_note"])
        self.assertEqual(
            CONTRACT["tools"]["plx.sql"]["output"]["properties"]["coverage_note"]["enum"],
            [sqlt.MEETINGS_COVERAGE_NOTE])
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

    def test_customer_code_is_the_linked_customers_own_never_the_orders_erp_number(self) -> None:
        # The order's erp_code / fm_erp_code is its ERP order number (schema: so_number),
        # whatever its shape: no shape test decides it is a customer code (12-09).
        for erp in ("OR100099999", "WEST07", "03-04-2026"):
            rec = self._rec(f"order-{erp}", "filemaker.sales_order",
                            {"erp_code": erp, "fm_erp_code": erp})
            ord_thing = bv.Thing(members=[rec])
            row = bv.Row(ord_thing)
            bv._fill_order_customer_code(row, None)
            self.assertIsNone(row.values.get("customer_code"), erp)
            linked = bv.Row(ord_thing)
            cust = bv.Thing(members=[self._rec("cust-1", "sage.ar_customer",
                                               {"erp_code": "ACME01"})])
            bv._fill_order_customer_code(linked, cust)
            self.assertEqual(linked.values.get("customer_code"), "ACME01", erp)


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
