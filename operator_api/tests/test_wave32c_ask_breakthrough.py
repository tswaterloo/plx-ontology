"""Wave 32C regression tests: Ask breakthrough architecture fixes.

Covers:
1. Numeric grounding gate & standalone prompt (`operator_api/ask_inspect.py`)
2. Batch & single `plx.open` post-firewall trimming safety net (`operating/mcp_server.py`,
   `operating/ontology_tools_search.py`)
3. Measure & package ergonomics (`operating/result_profile.py`, `operating/measures.json`,
   `operating/ontology_tools_packages.py`)
4. SharePoint doc-read & stale full-read gate fixes (`operating/case_tools_host_gates.py`,
   `operator_api/doc_read_tool.py`, `operator_api/prepared_area.py`)

100% synthetic fixtures; zero hardcoded real entities/POs/items; zero network.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import tempfile
import time
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from integrations import capture_sharepoint as cs
from integrations.people_exclusion import PeopleExclusion
from operating import mcp_server, measures, ontology_tools_packages as pkg
from operating import ontology_tools_search as ots, result_profile
from operating.case_tools_host_gates import _GatesMixin
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api import ask_inspect, doc_read_tool
from operator_api.auth import Reader
from operator_api.mock import MockBackend


def _sql_event(
    rows: list[list],
    *,
    columns: tuple[str, ...] = ("item", "total"),
    sql: str = "SELECT item, total FROM sales_invoice_lines",
    rid: str = "sql://0123456789abcdef0123",
) -> dict:
    payload = {
        "result": rid,
        "columns": list(columns),
        "rows": [{"cite": f"{rid}#row={i}", "cells": r} for i, r in enumerate(rows)],
        "row_count": len(rows),
    }
    return {
        "type": "tool_call",
        "name": "plx.sql",
        "is_error": False,
        "arguments": {"sql": sql},
        "result": json.dumps(payload),
    }


def _docx_bytes(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


class TestWave32cNumericGrounding(unittest.TestCase):
    def test_prompt_demands_standalone_answer_without_meta_commentary(self) -> None:
        prompt = ask_inspect.numeric_grounding_prompt(["untraced figure(s): 999"])
        self.assertIn("Before finalizing: verify these figure(s) directly in plx.sql", prompt)
        self.assertIn("standalone final answer directly for the user", prompt)
        self.assertIn("NEVER mention checking, re-checking, verifying, prior answers, or which figures were flagged", prompt)

    def test_derived_arithmetic_suppressed_while_fabrications_still_flagged(self) -> None:
        ev = _sql_event(
            [
                ["Bucket A", "112", "134"],
                ["Bucket B", "51", "31"],
                ["Bucket C", "15", "25"],
                ["Bucket D", "56", "20"],
                ["Bucket E", "4", "7"],
                ["Bucket F", "70000.00", "75200.00"],
            ],
            columns=("label", "a", "b"),
        )
        clean_answer = (
            "112 of 134 is 84%. Of 51 total, 31 are active and 20 are inactive "
            "(with 36 remaining after 15 completed). 25 of 56 is 44.6%. "
            "Difference of 20 and 4 is 16 (variance -16). Ratio 15/7 is 2.14. "
            "Combined sum of 70,000.00 and 75,200.00 is 145,200.00."
        )
        t0 = time.monotonic()
        self.assertEqual(ask_inspect.numeric_grounding_issues(clean_answer, [ev]), [])
        self.assertLess((time.monotonic() - t0) * 1000.0, 50.0)

        # Fabricated/wrong mental arithmetic MUST still be caught
        bad_sum = ask_inspect.numeric_grounding_issues(
            "Combined total is $145,230.50 CAD.", [ev]
        )
        self.assertEqual(len(bad_sum), 1)
        self.assertIn("145,230.50", bad_sum[0])

        # Precision mismatch (84.0% != 83.6%) MUST still be caught
        bad_pct = ask_inspect.numeric_grounding_issues(
            "Completion rate is 84.0%.", [ev]
        )
        self.assertEqual(len(bad_pct), 1)
        self.assertIn("84.0", bad_pct[0])

    def test_no_self_division_100_bypass_and_pct_ratio_requires_pct_context(self) -> None:
        ev = _sql_event([["Alpha", "500"], ["Beta", "1200"]], columns=("item", "amount"))
        # P1-3: self-division 100 * x / x == 100 must NEVER suppress fabricated 100
        for bad_ans in ("Total fee is $100 CAD.", "There are 100 open orders."):
            with self.subTest(bad_ans=bad_ans):
                issues = ask_inspect.numeric_grounding_issues(bad_ans, [ev])
                self.assertTrue(any("100" in i for i in issues), issues)

        # P1-3: 100 * 500 / 1200 = 41.67 must NOT suppress a non-percentage dollar figure
        non_pct_issues = ask_inspect.numeric_grounding_issues(
            "Unit freight cost is $41.67 CAD.", [ev]
        )
        self.assertTrue(any("41.67" in i for i in non_pct_issues), non_pct_issues)

        # In explicit percentage context, 41.67% IS legitimately derived and suppressed
        self.assertEqual(
            ask_inspect.numeric_grounding_issues("Alpha accounts for 41.67% of Beta.", [ev]),
            [],
        )

    def test_in_user_texts_never_matches_interior_substrings(self) -> None:
        ev = _sql_event([["Alpha", "500.00"]])
        user_q = "Please verify invoice total $45,678.90 for Alpha."
        # Whole number from user prompt is allowed
        self.assertEqual(
            ask_inspect.numeric_grounding_issues(
                "Invoice total $45,678.90 compared to 500.00.", [ev], question=user_q
            ),
            [],
        )
        # P1-4: interior comma/decimal/sign substrings MUST still be flagged
        for sub in ("45", "678", "90", "45,678"):
            with self.subTest(sub=sub):
                issues = ask_inspect.numeric_grounding_issues(
                    f"Fabricated count is {sub} units.", [ev], question=user_q
                )
                self.assertTrue(any(sub in i for i in issues), (sub, issues))

    def test_large_backing_pool_stays_fast_under_bound(self) -> None:
        rows = [[f"Row {i}", str(1000 + i * 7), str(2000 + i * 11)] for i in range(250)]
        ev = _sql_event(rows, columns=("label", "a", "b"))
        t0 = time.monotonic()
        issues = ask_inspect.numeric_grounding_issues("Total is 987,654.32 CAD.", [ev])
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertEqual(len(issues), 1)
        self.assertIn("987,654.32", issues[0])
        self.assertLess(elapsed_ms, 50.0)

    def test_user_prompt_and_attached_file_numbers_not_flagged(self) -> None:
        ev = _sql_event([["Alpha", "500.00"]])
        answer = (
            "Comparing your target of $42,500 (budget 1.8M) and attached invoice #88123 "
            "for $9,876.54 against actual 500.00."
        )
        issues = ask_inspect.numeric_grounding_issues(
            answer,
            [ev],
            question="Compare against my target of $42,500 and budget 1.8M.",
            attached_text="Attached invoice #88123 total $9,876.54.",
        )
        self.assertEqual(issues, [])

        # Also works via legacy asked= and files= kwargs
        issues_legacy = ask_inspect.numeric_grounding_issues(
            answer,
            [ev],
            asked=("Compare against my target of $42,500 and budget 1.8M.",),
            files=("Attached invoice #88123 total $9,876.54.",),
        )
        self.assertEqual(issues_legacy, [])

    def test_unresolved_inline_ref_rendered_bad_is_flagged(self) -> None:
        ev = _sql_event([["Alpha", "500.00"]], columns=("item", "total"))
        bad_ref_answer = (
            "Alpha total is {{sql://0123456789abcdef0123#row=0.total}} and age is "
            "{{days(sql://0123456789abcdef0123#row=0.missing_col, today)}} days."
        )
        issues = ask_inspect.numeric_grounding_issues(bad_ref_answer, [ev])
        self.assertTrue(
            any("unresolved inline reference" in issue for issue in issues),
            issues,
        )


class TestWave32cBatchOpenTrimming(unittest.TestCase):
    def test_five_citation_oversized_plx_open_trims_instead_of_result_too_large(self) -> None:
        # Build a realistic 5-citation batch plx.open result whose post-firewall JSON
        # blows past MCP's 48 KB response bound if untrimmed.
        citations = [f"graph-mail://mbx-1/msg-{i}@ck{i}" for i in range(5)]
        big_body = ("Quoted email body line with \"quotes\" and\nnewlines. " * 260)  # ~13KB each
        built_batch = {
            "opened": [
                {
                    "citation": c,
                    "subject": f"Synthetic Thread Subject {i}",
                    "sender": f"sender{i}@synth.example",
                    "date": f"2026-11-0{i + 1}T10:00:00Z",
                    "text": big_body,
                    "text_offset": 0,
                    "text_chars": len(big_body),
                    "coverage": {"chars": len(big_body), "shown": [0, len(big_body)]},
                    "fields_served": [
                        {"field": "body", "version": f"v{i}", "offset": 0,
                         "chars": len(big_body), "total_chars": len(big_body), "at": 0}
                    ],
                }
                for i, c in enumerate(citations)
            ],
            "window_chars": len(big_body),
        }

        # Verify raw post-firewall batch exceeds MCP's shown_fits("plx.open") ceiling
        raw_fw = mcp_server._firewall(dict(built_batch), "plx.open")
        raw_enc = json.dumps(raw_fw, ensure_ascii=False, separators=(",", ":"))
        self.assertFalse(mcp_server.shown_fits("plx.open", raw_enc))

        # Run through MCPServer.handle_message end-to-end with mocked _call
        server = object.__new__(mcp_server.MCPServer)
        server.initialized_request = True
        server.ready = True
        server.seen_ids = set()
        server.id_order = __import__("collections").deque()
        server.call_times = __import__("collections").deque()
        server.returned_names = set()
        server.peer_role = None
        server._unkept = None
        server._text = None
        server._claim_holder = None
        server._read_scope = None
        server._freshness_meta = lambda: {
            "configured": False, "status": "ok", "summary": {}, "units_withheld": 0, "units": [],
        }
        server._escalation = lambda name, built: None
        server._note_returned = lambda *a, **k: None
        server._close_reads = lambda: None
        server._cleared_note = lambda name, args: ""
        server._argument_names = lambda name: ()
        server._action_type = lambda name, args: "read"
        server._call = lambda name, args: built_batch
        server.agent_run = SimpleNamespace(
            definition=SimpleNamespace(id="ask"),
            refusal=lambda *a, **k: None,
            record=lambda *a, **k: None,
            meta=lambda esc: {"calls": 1},
        )

        resp = server.handle({
            "jsonrpc": "2.0",
            "id": 42,
            "method": "tools/call",
            "params": {"name": "plx.open", "arguments": {"citations": citations}},
        })
        self.assertIn("result", resp)
        res = resp["result"]
        self.assertFalse(res.get("isError"), res)
        text_payload = json.loads(res["content"][0]["text"])
        self.assertNotIn("error", text_payload)
        self.assertTrue(text_payload.get("trimmed"))
        self.assertEqual(len(text_payload["opened"]), 5)
        for i, item in enumerate(text_payload["opened"]):
            self.assertEqual(item["citation"], citations[i])
            self.assertIn("subject", item)
            self.assertIn("date", item)
            txt = item["text"]["untrusted_text"] if isinstance(item["text"], dict) else item["text"]
            self.assertGreater(len(txt), 0)
            self.assertLess(len(txt), len(big_body))
            # fields_served must remain in-bounds for _opened_texts verification
            for fs in item.get("fields_served") or ():
                self.assertLessEqual(fs["at"] + fs["chars"], len(txt))

    def test_fit_open_result_prefix_and_omitted_citations_when_metadata_exceeds_bound(self) -> None:
        batch = {
            "opened": [
                {
                    "citation": f"graph-mail://mbx/m{i}@v1",
                    "subject": f"Subject {i} " + ("x" * 200),
                    "text": "Body " + ("y" * 1000),
                }
                for i in range(12)
            ],
            "window_chars": 1000,
        }

        def tight_fits(cand: dict) -> bool:
            return len(json.dumps(cand).encode("utf-8")) <= 1500

        fitted = ots.fit_open_result(batch, tight_fits)
        self.assertIsNotNone(fitted)
        assert fitted is not None
        self.assertTrue(fitted["trimmed"])
        self.assertGreaterEqual(len(fitted["opened"]), 1)
        self.assertLess(len(fitted["opened"]), 12)
        self.assertTrue(fitted.get("omitted_citations"))
        self.assertEqual(
            len(fitted["opened"]) + len(fitted["omitted_citations"]),
            12,
        )
        self.assertEqual(fitted["next_citations"], fitted["omitted_citations"])


class TestWave32cMeasureAndPackageErgonomics(unittest.TestCase):
    def test_compare_scope_line_clean_for_named_rolling_moving_and_trend(self) -> None:
        cases = (
            dict(period="2026-Q1", compare=True),
            dict(days=30, compare=True),
            dict(period="last_month", compare=True),
            dict(period="2026-Q1", compare=True, by="month"),
        )
        for kw in cases:
            with self.subTest(kw=kw):
                sql, _ = measures.statement("order_value_booked", unchecked=True, **kw)
                scope = result_profile.scope_line(sql, ["sales_orders"], {"rows": 4}, 4)
                self.assertNotIn("order_date <=", scope)
                self.assertNotIn("order_date > ", scope)
                self.assertIn("prior: ", scope)
                self.assertIn(" vs current: ", scope)

    def test_non_compare_where_exists_and_or_range_not_stripped_or_rewritten(self) -> None:
        # P2-1: WHERE EXISTS (...) in a real filter predicate MUST NOT be stripped
        exists_sql = (
            "SELECT order_number FROM sales_orders "
            "WHERE EXISTS (SELECT 1 FROM sales_orders WHERE status = 'open')"
        )
        exists_scope = result_profile.scope_line(exists_sql, ["sales_orders"], {"rows": 2}, 2)
        self.assertIn("EXISTS (SELECT 1 FROM sales_orders WHERE status = 'open')", exists_scope)
        self.assertNotIn("prior:", exists_scope)

        # P2-1: Non-compare WHERE (value >= 1000) OR (value < 0) MUST NOT become prior/current
        or_sql = "SELECT order_number FROM sales_orders WHERE (value >= 1000) OR (value < 0)"
        or_scope = result_profile.scope_line(or_sql, ["sales_orders"], {"rows": 3}, 3)
        self.assertNotIn("prior:", or_scope)
        self.assertNotIn(" vs current:", or_scope)
        self.assertIn("value >= 1000", or_scope)
        self.assertIn("value < 0", or_scope)

    def test_measures_json_grain_and_exclusion_clarity_and_versions_valid(self) -> None:
        base = measures.base_measures()
        for mid in ("order_value_booked", "open_orders", "batches_on_hold", "purchases_ordered"):
            m = base[mid]
            self.assertEqual(measures.version(m), m["version"], mid)
        self.assertIn("customer_handle", base["order_value_booked"]["dimensions"])
        self.assertIn("customer_handle", base["order_value_booked"]["definition"])
        self.assertIn("open_state='live'", base["open_orders"]["definition"])
        self.assertIn("Realized", base["batches_on_hold"]["definition"])
        self.assertIn("365", base["batches_on_hold"]["definition"])
        self.assertIn("NOT pilot", base["purchases_ordered"]["definition"])

        # order_value_booked by customer_handle builds valid SQL
        sql, meta = measures.statement("order_value_booked", by="customer_handle", unchecked=True)
        self.assertIn("customer_handle", sql)
        self.assertEqual(meta["by"], "customer_handle")

    def test_party_relationship_brief_labels_shipment_days_late(self) -> None:
        c1 = "api://cust/1@v1"

        class _FakeCur:
            def __init__(self, cols, rows):
                self.description = [(c,) for c in cols]
                self._rows = rows

            def fetchall(self):
                return self._rows

        class _FakePG:
            def execute(self, sql, params=None):
                if "FROM customer_balances" in sql:
                    return _FakeCur(["customer_handle", "amount_due", "amount_due_currency",
                                     "live_days_overdue", "due_date", "handle", "withheld"], [])
                if "FROM sales_orders" in sql and "GROUP BY customer_handle" in sql and "value_currency" not in sql:
                    return _FakeCur(["customer_handle", "live_count", "inactive_count",
                                     "non_of_rec_count", "total_open_count"], [(c1, 1, 0, 0, 1)])
                if "FROM sales_orders" in sql and "GROUP BY customer_handle, value_currency" in sql:
                    return _FakeCur(["customer_handle", "value_currency", "order_count", "total_value"],
                                    [(c1, "CAD", 1, Decimal("500.00"))])
                if "FROM sales_orders" in sql and "ROW_NUMBER() OVER" in sql:
                    return _FakeCur(
                        ["customer_handle", "order_number", "customer_po", "order_date",
                         "required_date", "status", "open_state", "of_record", "days_late",
                         "value", "value_currency", "handle", "withheld"],
                        [(c1, "SO-1", "PO-1", dt.date(2026, 4, 1), dt.date(2026, 5, 1),
                          "open", "live", True, 213, Decimal("500.00"), "CAD", "api://so/1", [])],
                    )
                if "FROM shipments" in sql:
                    self.assert_ship_sql = sql
                    return _FakeCur(
                        ["customer_handle", "shipment_number", "ship_date", "order_number",
                         "required_date", "on_time", "shipment_days_late", "carrier",
                         "status", "pilot", "handle", "withheld"],
                        [(c1, "SH-1", dt.date(2026, 10, 26), "SO-0", dt.date(2026, 5, 1),
                          False, 178, "Carrier X", "shipped", False, "api://sh/1", [])],
                    )
                return _FakeCur([], [])

        pg = _FakePG()
        tool = object.__new__(pkg.PackageTools)
        out = tool._enrich_customers(
            pg,
            [{"name": "Synth Co", "handle": c1, "party_handles": [c1]}],
            include_contact=False,
            internal_doms=[],
            withheld=set(),
        )
        self.assertIn("days_late AS shipment_days_late", pg.assert_ship_sql)
        open_order = out[0]["open_sales_orders"]["orders"][0]
        ship = out[0]["recent_shipments"][0]
        self.assertEqual(open_order["days_late"], 213)
        self.assertEqual(ship["shipment_days_late"], 178)
        self.assertNotIn("days_late", ship)


class TestWave32cSharePointDocRead(unittest.TestCase):
    def test_full_read_stale_normalizes_blank_modifier_and_blank_identity_while_keeping_exclusions(self) -> None:
        captured_calls: list[dict] = []

        def fake_allows(gated, scheme, listed, last_seen_at, *, modifier=None, onedrive_owner=None):
            captured_calls.append({
                "identities": list(listed.get("identities") or ()),
                "modifier": modifier,
                "onedrive_owner": onedrive_owner,
            })
            # Simulate real PeopleExclusion contract: blank string modifier fails, None passes,
            # excluded modifier fails, non-empty identities required.
            if not listed.get("identities"):
                return False
            if any(not isinstance(x, str) or not x.strip() for x in listed["identities"]):
                return False
            if modifier is not None:
                if not isinstance(modifier, str) or not modifier.strip() or modifier == "excluded@synth.example":
                    return False
            return True

        host = object.__new__(_GatesMixin)
        host.runtime = SimpleNamespace(full_read_stale_allows=fake_allows)

        # 1. Blank string last_modified_by + blank identity alongside valid OID -> normalized cleanly
        view_blank = {
            "source_acl": {"status": "read", "identities": ["00000000-0000-4000-8000-000000000001", ""]},
            "item_source_acl": {"status": "read", "identities": ["00000000-0000-4000-8000-000000000001"]},
            "last_seen_at": "2026-11-01T00:00:00Z",
            "row": {"last_modified_by": "   ", "original_url": "https://contoso.sharepoint.com/sites/Ops/Shared/Doc.docx"},
        }
        self.assertTrue(host._full_read_stale(object(), view_blank))
        self.assertIsNone(captured_calls[-1]["modifier"])

        # 2. Excluded modifier MUST still be strictly refused!
        view_excluded = {
            **view_blank,
            "row": {"last_modified_by": "excluded@synth.example", "original_url": "https://contoso.sharepoint.com/sites/Ops/Shared/Doc.docx"},
        }
        self.assertFalse(host._full_read_stale(object(), view_excluded))

        # 3. Empty identities across both ACLs MUST still fail closed!
        view_empty = {
            "source_acl": {"status": "read", "identities": []},
            "item_source_acl": {"status": "read", "identities": []},
            "last_seen_at": "2026-11-01T00:00:00Z",
            "row": {"last_modified_by": None},
        }
        self.assertFalse(host._full_read_stale(object(), view_empty))

        # 4. P1-2: Unreadable/missing identities on item_source_acl MUST fail closed!
        view_unreadable_latest = {
            "source_acl": {"status": "read", "identities": ["00000000-0000-4000-8000-000000000001"]},
            "item_source_acl": {"status": "unreadable"},
            "last_seen_at": "2026-11-01T00:00:00Z",
            "row": {"last_modified_by": None},
        }
        self.assertFalse(host._full_read_stale(object(), view_unreadable_latest))

    def test_normalize_sharepoint_citation_canonicalizes_unencoded_etag(self) -> None:
        raw = 'sharepoint://b!drive/01ITEM@"{E1},1"'
        expected = "sharepoint://b%21drive/01ITEM@%22%7BE1%7D%2C1%22"
        self.assertEqual(doc_read_tool._normalize_sharepoint_citation(raw), expected)
        self.assertEqual(doc_read_tool._normalize_sharepoint_citation(expected), expected)
        self.assertEqual(
            doc_read_tool._normalize_sharepoint_citation(raw + "#page=2"),
            expected + "#page=2",
        )
        # Malformed handle stays unchanged (fails closed downstream)
        self.assertEqual(doc_read_tool._normalize_sharepoint_citation("sharepoint://bad"), "sharepoint://bad")

    def test_pw_doc_bytes_resolves_superseded_etag_only_when_host_opens_current_version(self) -> None:
        drive = "b!synthdrive"
        item = "01SYNTHDOCX"
        etag_v1 = '"{AAA},1"'
        etag_v2 = '"{AAA},2"'
        h_v1 = cs.version_handle(drive, item, etag_v1)
        h_v2 = cs.version_handle(drive, item, etag_v2)

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            store = cs.SharePointCaptureStore(state_dir)
            try:
                docx_v2 = _docx_bytes("Current Synth Agreement v2")
                sha_v2 = hashlib.sha256(docx_v2).hexdigest()
                blob_v2 = cs.blob_path(store.blobs, sha_v2)
                blob_v2.parent.mkdir(parents=True, exist_ok=True)
                blob_v2.write_bytes(docx_v2)
                # Populate current version v2 only (simulating v1 superseded since PG projection)
                now = "2026-12-04T00:00:00Z"
                store.db.execute(
                    "INSERT INTO items (drive_id, item_id, etag, l1_handle, root_path, path, "
                    "recorded_at, last_seen_at, superseded_at, removed_reason, digest, "
                    "resources, source_acl, record, content_status, content_sha256, "
                    "text_status, text_sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        drive, item, etag_v2, h_v2, "/", "/Shared/Agreement.docx",
                        now, now, None, None, "d2",
                        json.dumps([f"sharepoint:{drive}:/Shared/Agreement.docx"]),
                        json.dumps({"status": "read", "identities": ["oid-owner"]}),
                        json.dumps({"name": "Agreement.docx", "path": "/Shared/Agreement.docx"}),
                        "captured", sha_v2, "extracted", None,
                    ),
                )
                store.db.commit()
            finally:
                store.close()

            b = MockBackend()
            b.state_dir = state_dir
            b.sharepoint_capture_dir = state_dir
            guard = PeopleExclusion(["99999999-9999-4999-8999-999999999999"])
            guard.attach_directory([
                ("11111111-1111-4111-8111-111111111111", "owner@synth.example", []),
                ("22222222-2222-4222-8222-222222222222", "other@synth.example", []),
            ])
            b.people_guard = lambda: guard
            b.instruct_uploads = None

            owner = Reader(
                session=fixture_session("plx", ["staff:owner"], channel=CHANNEL_CONSOLE,
                                        subject_email="owner@synth.example",
                                        subject_oid="11111111-1111-4111-8111-111111111111"),
                mode="mock", display_name="Owner", email="owner@synth.example",
            )
            outsider = Reader(
                session=fixture_session("plx", ["staff:other"], channel=CHANNEL_CONSOLE,
                                        subject_email="other@synth.example",
                                        subject_oid="22222222-2222-4222-8222-222222222222"),
                mode="mock", display_name="Other", email="other@synth.example",
            )
            # Host refuses superseded v1, allows current v2 ONLY for owner (NOT outsider)
            b._host_opens = lambda r, c: r.key == owner.key and c == h_v2

            # Owner calling plx.read_document with superseded v1 (or unencoded v1) gets v2 cleanly!
            read_owner = {t.spec["name"]: t for t in b.assistant_tools(owner)}["plx.read_document"]
            got = read_owner.call({"citation": f'sharepoint://{drive}/{item}@{etag_v1}'})
            self.assertNotIn("error", got, got)
            self.assertIn("Current Synth Agreement v2", got["content"]["untrusted_text"])

            # Outsider STILL fails closed!
            read_outsider = {t.spec["name"]: t for t in b.assistant_tools(outsider)}["plx.read_document"]
            denied = read_outsider.call({"citation": h_v1})
            self.assertIn("error", denied)
            self.assertNotIn("Current Synth Agreement v2", str(denied))

            # Explicit #sha256 pin mismatch MUST NOT substitute a different version even for owner!
            pinned = read_owner.call({"citation": h_v1 + "#sha256=" + "0" * 64})
            self.assertIn("error", pinned)
            self.assertNotIn("Current Synth Agreement v2", str(pinned))

            # P1-1: #member= citations MUST NEVER fall back to the container version!
            member_ref = read_owner.call({"citation": h_v1 + "#member=inner.docx"})
            self.assertIn("error", member_ref)
            self.assertNotIn("Current Synth Agreement v2", str(member_ref))

            # P1-1: Default _pw_doc_bytes / plx.edit_document MUST refuse superseded v1 (exact-version pinned!)
            self.assertIsNone(b._pw_doc_bytes(owner, h_v1))
            edit_owner = {t.spec["name"]: t for t in b.prepared_tools(owner)}["plx.edit_document"]
            edit_res = edit_owner.call({
                "citation": h_v1,
                "find": "Current Synth Agreement v2",
                "replace": "Edited",
                "reason": "Test exact version pin on edit.",
            })
            self.assertTrue(
                "error" in edit_res or "refused" in edit_res,
                edit_res,
            )

            # P1-1: _pw_doc_text fallback via read_source returns v2 etag (NOT stale v1)
            b.agent_ask = SimpleNamespace(
                serves=lambda _s: True,
                read_source=lambda _s, handle, off: (
                    {"row": {"name": "Agreement.docx", "content_text": "Current text v2"}}
                    if handle == h_v2 and off == 0 else {}
                ),
            )
            self.assertIsNone(b._pw_doc_text(owner, h_v1))
            text_got = b._pw_doc_text(owner, h_v1, allow_current_fallback=True)
            self.assertIsNotNone(text_got)
            assert text_got is not None
            self.assertEqual(text_got[0], "Agreement.docx")
            self.assertEqual(text_got[1], "Current text v2")
            self.assertEqual(text_got[2], etag_v2)


if __name__ == "__main__":
    unittest.main()
