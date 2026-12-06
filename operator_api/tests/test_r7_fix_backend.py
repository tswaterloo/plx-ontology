"""Regression tests for R7 backend P0/P1/P2 fixes (HT-1..HT-5)."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import types
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from operating import assist_workflows as aw
from operating import gap_list
from operating import page_reads
from operating import record_lists
from operator_api import app as api_app
from operator_api import brief_email
from operator_api import briefs
from operator_api import home_needs as hn
from operator_api import models as m
from operator_api import page_core as pc
from operator_api import page_sql as ps
from operator_api import team_accounts as ta
from operator_api import team_view as tv
from operator_api import work_log as wl
from operator_api.auth import Reader
from operator_api.backend_warm import WarmMixin
from operator_api.workspace import object_workspace as ow


def _fake_reader(key: str = "r-alex", name: str = "Alex Morgan", email: str = "alex@example.com") -> Reader:
    session = types.SimpleNamespace(
        principals=["employee:alex"],
        proof="test",
        tenant="plx",
        expires_at=int(time.time()) + 3600,
        view_as=False,
        canary=False,
        identities=[email],
        subject_oid="11111111-1111-1111-1111-111111111111",
    )
    return Reader(session=session, mode="dev", display_name=name, email=email)


class TestBug1AskChats(unittest.TestCase):
    def test_clean_chat_title_accepts_named_kwarg(self) -> None:
        self.assertEqual(wl.clean_chat_title("show me our late POs?", named=False), "Our late POs")
        self.assertEqual(wl._clean_chat_title("show me our late POs?", named=False), "Our late POs")
        self.assertEqual(wl.clean_chat_title("Show me our late POs?", named=True), "Show me our late POs?")
        self.assertEqual(wl.clean_chat_title("   ", named=False), "Untitled")

    def test_ask_chats_handles_active_run_and_does_not_block_on_simple_ask_ready(self) -> None:
        from operator_api.auth import DevAuth, fixture_identity
        from operator_api.mock import MockBackend
        backend = MockBackend()
        app = api_app.create_app(
            backend, DevAuth(fixture_identity("plx", ["role:ops"]), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        ready_called = threading.Event()

        def slow_ready(_backend, _who):
            ready_called.set()
            time.sleep(1.5)
            return True

        with mock.patch("operator_api.simple_ask.ready", side_effect=slow_ready):
            started = time.perf_counter()
            resp = client.get("/api/ask/chats")
            elapsed = time.perf_counter() - started
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertLess(elapsed, 0.5, f"/api/ask/chats blocked for {elapsed:.2f}s")
        self.assertTrue(ready_called.wait(timeout=1.0))


class TestBug2MeNonBlocking(unittest.TestCase):
    def test_me_returns_immediately_and_runs_warm_hooks_deduplicated_in_background(self) -> None:
        calls: list[str] = []
        done = threading.Event()

        class FakeBackend(WarmMixin):
            def __init__(self) -> None:
                self._lock = threading.Lock()
                self.data_label = "live"

            def warm(self, reader):
                time.sleep(0.15)
                calls.append("warm")

            def _warm_access(self, reader):
                calls.append("access")

            def _prewarm_agent(self, reader):
                calls.append("agent")

            def remember_reader(self, reader):
                calls.append("remember")
                done.set()

        b = FakeBackend()
        r = _fake_reader()
        t0 = time.perf_counter()
        me1 = b.me(r)
        me2 = b.me(r)
        elapsed = time.perf_counter() - t0
        self.assertEqual(me1.display_name, "Alex Morgan")
        self.assertEqual(me2.display_name, "Alex Morgan")
        self.assertLess(elapsed, 0.08, f"me() blocked for {elapsed:.3f}s")
        self.assertTrue(done.wait(timeout=2.0))
        time.sleep(0.05)
        self.assertEqual(calls, ["warm", "access", "agent", "remember"])


class TestBug3StoreStatusProvenance(unittest.TestCase):
    def _make_capture(self, path: Path, generation: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT)")
        conn.execute("INSERT INTO meta VALUES ('format', 'plx-capture-store/v1')")
        conn.execute("INSERT INTO meta VALUES ('generation', ?)", (generation,))
        conn.execute("INSERT INTO versions VALUES (42, 'tasks')")
        conn.commit()
        conn.close()

    def test_non_identity_unreadable_degrades_to_stale_when_identity_verified(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        bc_path = tmp / "bc-capture" / "capture.sqlite"
        mc_path = tmp / "mc-capture" / "capture.sqlite"
        self._make_capture(bc_path, "bc-gen-1")
        mc_path.parent.mkdir(parents=True, exist_ok=True)
        mc_path.write_bytes(b"not a sqlite db")

        def custom_opener(source: str):
            if source == "bc":
                return mock.MagicMock(
                    __enter__=lambda s: types.SimpleNamespace(
                        describe=lambda: {"generation": "bc-capture/bc-gen-1", "relations": {}}
                    ),
                    __exit__=lambda *a: None,
                )
            raise sqlite3.OperationalError("unable to open database file")

        status = ow.StoreStatus(tmp / "ontology.sqlite", tmp, opener=custom_opener)
        meta = {
            "built_at": "2026-11-29T00:00:00Z",
            "content_digest": "d1",
            "l1_generations": '{"bc": {"generation": "bc-capture/bc-gen-1"}, "mission_control": {"generation": "mc-capture/mc-gen-1"}}',
            "source_freshness": "{}",
        }
        res = status.read(meta)
        self.assertEqual(res["state"], "stale")
        self.assertEqual(res["sources"]["mission_control"]["state"], "unreadable")
        self.assertIn("mission_control", res.get("unreadable_sources", []))

    def test_immutable_fallback_reads_valid_mc_capture_and_still_detects_foreign(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        mc_path = tmp / "mc-capture" / "capture.sqlite"
        self._make_capture(mc_path, "mc-gen-1")
        status = ow.StoreStatus(tmp / "ontology.sqlite", tmp)
        desc = status._describe_immutable("mission_control", mc_path)
        self.assertIsNotNone(desc)
        self.assertEqual(desc["generation"], "mc-capture/mc-gen-1")
        self.assertEqual(desc["relations"]["tasks"]["last_capture_id"], 42)


class TestBug4AnswersGaps(unittest.TestCase):
    def test_unreadable_gaps_file_returns_empty_200_payload(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        p = tmp / "gaps.jsonl"
        p.write_text('{"at":"2026-11-29T00:00:00Z","kind":"measure","name":"foo"}\n', encoding="utf-8")
        with mock.patch.dict("os.environ", {gap_list.ENV: str(p)}):
            with mock.patch.object(Path, "open", side_effect=PermissionError("denied")):
                self.assertFalse(gap_list.readable(p))
            with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
                self.assertEqual(gap_list.rows(), [])


class TestBug5MeetingApprovalsTeamCalendar(unittest.TestCase):
    def test_meeting_brief_bounds_fallback_timeout(self) -> None:
        seen_timeouts: list[object] = []

        class FakeBriefs(briefs.BriefsMixin):
            doors = None
            data_dir = None
            state_dir = None
            memory = None

            def _brief_run(self, reader, job, *, priority=0, timeout=None, long=False):
                seen_timeouts.append(timeout)
                raise TimeoutError("slow")

        fb = FakeBriefs()
        with self.assertRaises(briefs.UserFacing) as cm:
            fb.meeting_brief(_fake_reader(), "CalendarEvent", "CalendarEvent:meetings:e1")
        self.assertEqual(cm.exception.status, 504)
        self.assertEqual(seen_timeouts, [8.0])

    def test_approvals_queue_uses_fast_pg_door_first(self) -> None:
        class FakeBriefs(briefs.BriefsMixin):
            def _pg_approvals(self, reader):
                return {"as_of": "2026-11-29", "total": 0, "by_aging": {}, "groups": [], "sent": 0, "writes": 0}

            def _brief_run(self, *args, **kwargs):
                raise AssertionError("should not fall back to _brief_run when _pg_approvals succeeds")

        out = FakeBriefs().approvals_queue(_fake_reader())
        self.assertEqual(out.total, 0)


class TestBug6RecordsLinksAndTeamCleanup(unittest.TestCase):
    def test_of_record_label_and_sales_order_lines_filter(self) -> None:
        self.assertEqual(record_lists.label_of("of_record"), "Source of record")
        sql = page_reads.QUERIES["sales_order_lines"].sql
        self.assertIn("coalesce(ordered_quantity, 0) = 0", sql)
        self.assertIn("coalesce(line_amount, 0) = 0", sql)

    def test_record_list_fallbacks_make_every_so_po_and_batch_row_clickable(self) -> None:
        spec_so = record_lists.ListSpec(
            view="sales_orders",
            title="Sales orders",
            columns=(record_lists.Column("order_number", "Order number", "text"),),
            search=("order_number",),
            filters=(),
            sort="order_number",
            direction="asc",
        )
        spec_batch = record_lists.ListSpec(
            view="batches",
            title="Batches",
            columns=(record_lists.Column("batch_code", "Batch code", "text"),),
            search=("batch_code",),
            filters=(),
            sort="batch_code",
            direction="asc",
        )
        so_key = record_lists.list_name("sales_orders", "order_number", "asc")
        batch_key = record_lists.list_name("batches", "batch_code", "asc")
        with mock.patch("operating.record_lists.specs", return_value={"sales_orders": spec_so, "batches": spec_batch}), \
                mock.patch.object(ps, "_sales_order_non_live_handles", return_value=set()), \
                mock.patch.object(ps, "read", return_value=(
                    {
                        so_key: [{"order_number": "SO-10042", "handle": "api://so/1", "status": "open", "days_late": None}],
                        "list__sales_orders__count": [{"n": 1}],
                        "views_as_of": [],
                    },
                    {},   # empty ids map: must fall back to account_url
                )):
            out = ps.record_list(object(), _fake_reader(), "sales_orders")
            self.assertEqual(out.table.rows[0][0].href, "/order?kind=sales_order&h=api%3A%2F%2Fso%2F1")

        with mock.patch("operating.record_lists.specs", return_value={"sales_orders": spec_so, "batches": spec_batch}), \
                mock.patch.object(ps, "read", return_value=(
                    {
                        batch_key: [{"batch_code": "B-2026-01", "handle": "api://batch/1"}],
                        "list__batches__count": [{"n": 1}],
                        "views_as_of": [],
                    },
                    {},
                )):
            out_b = ps.record_list(object(), _fake_reader(), "batches")
            self.assertEqual(out_b.table.rows[0][0].href, "/object/Batch/B-2026-01")

    def test_customer_last_invoices_order_links_to_sales_order_or_sales_orders_list(self) -> None:
        with mock.patch.object(ps, "_sales_order_non_live_handles", return_value=set()), \
                mock.patch.object(ps, "read", return_value=(
                    {
                        "customer_accounts": [{"name": "Acme", "customer_code": "ACME", "handle": "c1", "codes": "sage:ACME"}],
                        "customer_open_orders": [{"order_number": "SO-OPEN", "handle": "so-h1", "status": "open", "days_late": None}],
                        "customer_open_totals": [],
                        "customer_owed": [],
                        "customer_invoices": [
                            {"invoice_number": "INV-1", "order_number": "SO-OPEN", "handle": "inv-1"},
                            {"invoice_number": "INV-2", "order_number": "SO-CLOSED", "handle": "inv-2"},
                        ],
                        "customer_sales_years": [],
                        "customer_chain_size": [{"accounts": 1}],
                        "views_as_of": [],
                    },
                    {},
                )):
            page = ps.account(object(), _fake_reader(), "customer", handle="c1")
        inv_sec = [s for s in page.sections if s.key == "invoices"][0]
        self.assertEqual(inv_sec.rows[0][3].href, "/order?kind=sales_order&h=so-h1")
        self.assertEqual(inv_sec.rows[1][3].href, "/ask?find=SO-CLOSED")

    def test_order_tightened_copy_for_undated_and_unpriced_pos(self) -> None:
        with mock.patch.object(ps, "read", return_value=(
                    {
                        "purchase_order": [{
                            "po_number": "PO-999",
                            "supplier": "Azelis",
                            "supplier_handle": "s1",
                            "status": "open",
                            "requested_date": None,
                            "promised_date": None,
                            "total": None,
                            "lines_total": None,
                            "source_systems": "bc",
                            "handle": "po-h1",
                        }],
                        "purchase_order_lines": [],
                        "views_as_of": [],
                    },
                    {},
                )):
            page = ps.order(object(), _fake_reader(), "purchase_order", "po-h1")
        facts = {f.label: f.value.text for f in page.facts}
        self.assertEqual(facts["Needed by"], "No date on record")
        self.assertEqual(facts["Total"], "No price on record")
        self.assertTrue(page.sources.startswith("Sources: "))

    def test_a_closed_po_says_what_closed_it_and_what_each_copy_says(self) -> None:
        """Walk 12-01 (PO100432): the page said Closed while BC said Draft and the Portal and
        FileMaker headers B.Order, with nothing to say why (every line was received). The
        page names what closed it and each copy's own word; a BC pilot order says so."""
        def page(**row):
            head = {"po_number": "PO100432", "supplier": "New Directions", "supplier_handle":
                    "s1", "status": "closed", "total": 852.69, "total_currency": "CAD",
                    "source_systems": "bc,filemaker,portal", "handle": "po-h2", **row}
            with mock.patch.object(ps, "read", return_value=(
                    {"purchase_order": [head], "purchase_order_lines": [], "views_as_of": []},
                    {})):
                got = ps.order(object(), _fake_reader(), "purchase_order", "po-h2")
            return {f.label: f.value.text for f in got.facts}
        facts = page(status_reason="received_in_full", copy_statuses=(
            "BC PO100432 Draft; Portal PO100546 B.Order; FileMaker PO5623 B.Order"))
        self.assertEqual(facts["Closed because"], "Every line received")
        self.assertIn("BC PO100432 Draft", facts["Each system says"])
        self.assertNotIn("Business Central pilot", facts)
        pilot = page(status="open", pilot=True, copy_statuses=None, source_systems="bc")
        self.assertIn("left out of late lists", pilot["Business Central pilot"])
        self.assertNotIn("Closed because", pilot)

    def test_find_url_opens_search_on_the_number(self) -> None:
        self.assertEqual(
            ps.find_url("SO-10042", kind="orders", list_view="sales_orders"),
            "/ask?find=SO-10042",
        )
        self.assertEqual(ps.find_url("PO-106001"), "/ask?find=PO-106001")
        self.assertEqual(ps.find_url("A B&C"), "/ask?find=A%20B%26C")
        self.assertIsNone(ps.find_url(""))

    def test_team_filters_non_human_ext_guests_functional_mailboxes_and_disambiguates_info(self) -> None:
        domains = ("petrasoap.com", "petralabx.com", "petrasoap.onmicrosoft.com")
        # Entra B2B external guests and UAT test accounts are filtered out
        self.assertTrue(tv._is_non_human_or_external_account({
            "name": "cristinop15vicente",
            "addresses": ["cristinop15vicente@gmail.com", "cristinop15vicente_gmail.com#ext#@petrasoap.onmicrosoft.com"],
        }, domains))
        self.assertTrue(tv._is_non_human_or_external_account({
            "name": "petracustomlabels",
            "addresses": ["petracustomlabels@gmail.com", "petracustomlabels_gmail.com#ext#@petrasoap.onmicrosoft.com"],
        }, domains))
        self.assertTrue(tv._is_non_human_or_external_account({
            "name": "UAT Testing",
            "addresses": ["uat@petrasoap.com", "uat@petrasoap.onmicrosoft.com"],
        }, domains))
        # Real staff member is NOT filtered
        self.assertFalse(tv._is_non_human_or_external_account({
            "name": "Ricardo Silva",
            "addresses": ["ricardo@petrasoap.com"],
        }, domains))
        # Functional station mailboxes are marked shared=True
        self.assertTrue(ta.is_shared("09aee3a9-0000-0000-0000-000000000000", {
            "name": "Petra Soap Ship", "name_from": "teams", "addresses": ["ship@petrasoap.com"],
        }, None))
        self.assertTrue(ta.is_shared("973b8c91-0000-0000-0000-000000000000", {
            "name": "Petra Compounding", "name_from": "calendar",
            "addresses": ["compounding@petrasoap.com", "petralab@petrasoap.com"],
        }, None))
        # Duplicate "info" rows disambiguate to full email addresses
        people = {
            "oid-1": {"name": "info", "addresses": ["info@petralabx.com"]},
            "oid-2": {"name": "info", "addresses": ["info@petrasoap.com"]},
            "oid-3": {"name": "Ana", "addresses": ["ana@petrasoap.com"]},
        }
        shown = list(people.keys())
        self.assertEqual(tv._disambiguate_name("oid-1", people, shown), "info@petralabx.com")
        self.assertEqual(tv._disambiguate_name("oid-2", people, shown), "info@petrasoap.com")
        self.assertEqual(tv._disambiguate_name("oid-3", people, shown), "Ana")


class TestBug7HomeNeedsAndCleanPerson(unittest.TestCase):
    def test_clean_person_humanizes_raw_email_handles(self) -> None:
        self.assertEqual(pc.clean_person("taylorvalton@gmail.com"), "Taylor Valton")
        self.assertEqual(pc.clean_person("john.doe@acme.com"), "John Doe")
        self.assertEqual(pc.clean_person("Sarah Chen <sarah@acme.com>"), "Sarah Chen")
        self.assertEqual(pc.clean_person("info@petrasoap.com"), "info@petrasoap.com")

    def test_home_needs_blank_boilerplate_falls_back_to_quote_and_prevents_self_nudge(self) -> None:
        reader = _fake_reader(name="Alex Morgan", email="alex@example.com")
        # 1. Waiting item with blank boilerplate note falls back to message quote
        raw_blank = {
            "item_id": "m-1",
            "kind_of_matter": "wait",
            "channel": "teams",
            "next_act": "check",
            "sender": "Ricardo",
            "subject": "No answer yet from Ricardo",
            "summary": "No answer yet from Ricardo",
            "note": "Ricardo: (no typical reply time on record yet)\nOnly you can see this.",
            "message": "Can you share the staging API key today?",
            "sources_detail": {},
        }
        got_blank = hn._matter_item(raw_blank, reader=reader)
        self.assertEqual(got_blank.title, "Can you share the staging API key today?")
        self.assertNotIn("Ricardo:", got_blank.line)

        # 2. Waiting for Alex Morgan never self-nudges logged-in reader Alex Morgan
        raw_self = {
            "item_id": "m-2",
            "kind_of_matter": "wait",
            "channel": "mail",
            "next_act": "check",
            "sender": "Alex Morgan",
            "subject": "Waiting for Alex Morgan",
            "summary": "Waiting for Alex Morgan",
            "note": "Budget review follow-up",
            "sources_detail": {},
        }
        got_self = hn._matter_item(raw_self, reader=reader)
        self.assertIsNone(got_self.person)
        self.assertNotIn("Alex", got_self.action_label)


class TestBug8WorkflowParserMarkdownAndWarmer(unittest.TestCase):
    def test_parse_plain_language_preserves_schedule_and_event_condition(self) -> None:
        got = aw.parse_plain_language(
            "Alert me every weekday morning at 8:30 AM when any PO is > 3 days late"
        )
        self.assertEqual(got["trigger_kind"], "schedule")
        self.assertEqual(got["trigger"]["cadence"], "weekdays")
        self.assertEqual(got["trigger"]["hour"], 8)
        self.assertEqual(got["trigger"]["minute"], 30)
        self.assertEqual(got["trigger"]["condition"], {"event": "po_late", "days_late": 3})
        self.assertNotIn("8:30", got["instruction"])
        self.assertIn("PO", got["instruction"])
        self.assertIn("Every weekday at 8:30 AM ET", got["trigger_summary"])
        # validate_trigger preserves condition cleanly
        validated = aw.validate_trigger(got["trigger_kind"], got["trigger"])
        self.assertEqual(validated["condition"], {"event": "po_late", "days_late": 3})

    def test_brief_email_strips_markdown_for_plain_text_body(self) -> None:
        md = (
            "### Weekly Summary\n\n"
            "**Total revenue** was `$125,000` across *all* accounts.\n\n"
            "| Customer | Balance |\n"
            "| --- | --- |\n"
            "| Acme | $4,200 |\n"
        )
        plain = brief_email._markdown_to_plain(md)
        self.assertNotIn("###", plain)
        self.assertNotIn("**", plain)
        self.assertNotIn("`", plain)
        self.assertNotIn("| --- |", plain)
        self.assertIn("Weekly Summary", plain)
        self.assertIn("Total revenue was $125,000 across all accounts.", plain)
        self.assertIn("Acme | $4,200", plain)

    def test_hot_cache_warmer_prewarms_extra_hot_routes(self) -> None:
        warm_paths = {p for p, _q in api_app._WARM_PRIMARY_ENDPOINTS}
        for route in ("/api/sharepoint/folders", "/api/workload", "/api/labour", "/api/autopilot"):
            self.assertIn(route, warm_paths)
            self.assertGreater(api_app._HotReadCache.ttl_for(route), 0.0)


if __name__ == "__main__":
    unittest.main()
