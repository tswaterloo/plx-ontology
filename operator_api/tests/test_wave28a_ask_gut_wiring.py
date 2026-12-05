"""Wave 28A regression tests: deep Ask gutting, prompt wiring, zero-blocking post-turn
hooks, plx.legs removal, and task/formatting bug fixes (strictly synthetic fixtures)."""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operator_api import (
    ask_answer_cache,
    ask_check,
    ask_cover,
    ask_dates,
    ask_inspect,
    ask_legs,
    ask_refs,
    ask_round,
    assistant_tools,
    autopilot_context,
    models as m,
    record_state_tools,
    simple_ask as sa,
)
from operator_api.tests.test_ask_inspect import NOV, NOV_ROWS, Reader, _event as _measure_event


@dataclass
class _Run:
    final_text: str
    events: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class PromptWiringAndTaskRuleTests(unittest.TestCase):
    def test_wave26b_and_27c_views_and_joins_wired_in_system_prompt(self) -> None:
        from operating import ontology_tools_sql as sqlt
        sp = sa.system_prompt()
        self.assertLessEqual(len(sp), 26_100)
        with mock.patch.object(sqlt, "served_views", return_value=None):
            sp_all = sa.system_prompt()
        self.assertLessEqual(len(sp_all), 26_100)
        # Wave 26B views wired in METHOD, GENERIC_POINTER, and TARGET_RULE
        self.assertIn("mission_control_items", sp)
        self.assertIn("sharepoint_list_items", sp)
        self.assertNotIn("MCApproval, MCTask, MCTaskEvent", sp)
        self.assertIn("sharepoint_list_items FIRST", sa.GENERIC_POINTER)
        self.assertIn("mission_control_items FIRST", sa.GENERIC_POINTER)
        self.assertIn("sharepoint_list_items FIRST", sa.TARGET_RULE)
        self.assertIn("mission_control_items FIRST", sa.TARGET_RULE)
        self.assertNotIn("records type PlannerTask", sa.TARGET_RULE)

        # Wave 27C columns & joins wired in METHOD Views
        self.assertIn("LEFT JOIN stock ON stock.product_handle = sales_order_lines.product_handle", sp)
        self.assertIn("stock_source", sp)
        self.assertIn("source_item_code", sp)
        self.assertIn("sales_invoices.order_handle = sales_orders.handle", sp)
        self.assertIn("sales_invoices.shipment_handle = shipments.handle", sp)
        self.assertIn("fm_po_number", sp)
        self.assertNotIn("PO5148", sp)
        self.assertIn("portal_po_number", sp)

    def test_draft_reply_hijack_removed_and_set_reminder_hint_added(self) -> None:
        sp = sa.system_prompt()
        self.assertNotIn("Replies/forwards/drafts: plx.hand_off", sa.WRITE_RULE)
        self.assertNotIn("Replies/forwards/drafts: plx.hand_off", sp)
        self.assertIn("ready-to-use email replies/forwards/drafts directly", sa.WRITE_RULE)
        self.assertIn("mail send_email", sa.WRITE_RULE)
        self.assertIn("calendar event_create", sa.WRITE_RULE)
        self.assertIn("reminderMinutesBeforeStart", sa.WRITE_RULE)
        self.assertIn("isReminderOn", sa.WRITE_RULE)

    def test_macros_relaxed_to_optional_while_passive_render_and_days_work(self) -> None:
        self.assertIn("optional macros", sa.METHOD)
        rid = "sql://" + "a" * 20
        ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"sql": "SELECT due_date FROM purchase_orders"},
            "result": json.dumps({
                "result": rid,
                "columns": ["due_date"],
                "rows": [{"cite": f"{rid}#row=0", "cells": ["2026-11-20"]}],
                "row_count": 1,
            }),
        }
        rendered = ask_refs.render(
            f"PO is {{{{days({rid}#row=0.due_date, today)}}}} days late.",
            [ev],
            today=dt.date(2026, 12, 4),
        )
        self.assertEqual(rendered.bad, [])
        self.assertEqual(rendered.text, "PO is 14 days late.")


class LegsRemovalTests(unittest.TestCase):
    def test_plx_legs_removed_from_tools_and_prompts(self) -> None:
        self.assertFalse(hasattr(sa, "legs_tool"))
        self.assertNotIn("plx.legs", sa.system_prompt())
        self.assertNotIn("plx.legs", sa.format_thread_state({"entities": ["PO-1"]}))
        tools = sa.write_tools(SimpleNamespace(), SimpleNamespace(key="r"))
        self.assertNotIn("plx.legs", [t.spec["name"] for t in tools])
        ap_tools = autopilot_context.session_tools([])
        self.assertEqual(ap_tools, [])

    def test_ask_answer_cache_opened_sources_works_without_ask_legs_import(self) -> None:
        self.assertFalse(hasattr(ask_answer_cache, "ask_legs"))
        got = ask_answer_cache._opened_sources({
            "citation": "graph-mail://m/1",
            "nested": [{"handle": "sharepoint://drive/item1"}],
        })
        self.assertEqual(got, {"graph_mail", "sharepoint"})

    def test_coverage_ledger_populates_from_reads_without_plx_legs_call(self) -> None:
        ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "is_error": False,
            "arguments": {"sql": "SELECT * FROM purchase_orders"},
            "result": json.dumps({"views": ["purchase_orders"], "row_count": 3}),
        }
        payload = ask_legs.ledger([ev]).payload()
        self.assertTrue(len(payload) >= 1)
        self.assertEqual(payload[0]["reads"], 1)


class ZeroBlockingAndDeadSlopDeletionTests(unittest.TestCase):
    def test_dead_modules_and_symbols_are_deleted(self) -> None:
        pkg_dir = Path(ask_round.__file__).resolve().parent
        for mod in ("ask_check_parallel.py", "ask_patch.py"):
            self.assertFalse((pkg_dir / mod).exists(), f"{mod} should be deleted")
        for dead in ("Patching", "replaced", "patched_answer", "covered", "covered_retry",
                     "patched_cover", "rechecked", "COVER_REPAIR_SECONDS", "_left",
                     "_patched", "_checked", "placed_again"):
            self.assertFalse(hasattr(ask_round, dead), f"ask_round.{dead} should be deleted")
        for dead in ("sentences", "patches", "patch_message", "STANDS", "STANDALONE_RETRY",
                     "meta_framing", "is_truncated_fragment", "message"):
            self.assertFalse(hasattr(ask_cover, dead), f"ask_cover.{dead} should be deleted")
        for dead in ("resolve_derived", "_matches_signed_k_sum", "_PoolIndex", "_EvidencePools"):
            self.assertFalse(hasattr(ask_inspect, dead), f"ask_inspect.{dead} should be deleted")
        # filter_untraced is an O(1) pass-through
        sentinel = SimpleNamespace(text="hello", untraced=["42"], bad=[], working=[])
        self.assertIs(ask_inspect.filter_untraced(sentinel, []), sentinel)

    def test_checking_hook_never_blocks_under_cover_on_or_unset_and_shadows_async(self) -> None:
        rid = "sql://" + "b" * 20
        sql_ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"sql": "SELECT total FROM sales_orders"},
            "result": json.dumps({
                "result": rid,
                "columns": ["total"],
                "rows": [{"cite": f"{rid}#row=0", "cells": [100.0]}],
                "row_count": 1,
            }),
        }
        ran = _Run(final_text="Total is 999 CAD.", events=[sql_ev], usage={"subtype": "success"})
        released = []
        cover_called = []
        inspect_called = []
        asker = SimpleNamespace(
            _cover_call=lambda _p: (time.sleep(2.0), cover_called.append(1), '{"flags": []}')[2],
            _check_call=lambda _p, seconds=None: '{"claims": []}',
        )

        # Under cover, on, or unset: zero blocking, zero sync cover/inspect calls
        for mode in ("cover", "on", ""):
            released.clear()
            chk = sa.Checking(asker, "Sales?", lambda _k, _d: None)
            chk.release = lambda text, events, upto=None: released.append(text)
            with (
                mock.patch.dict(os.environ, {ask_check.ENABLE_ENV: mode}),
                mock.patch.object(ask_inspect, "inspect", side_effect=lambda *a, **k: inspect_called.append(1)),
                mock.patch.object(ask_cover, "check", side_effect=lambda *a, **k: cover_called.append(1)),
            ):
                t0 = time.monotonic()
                got = chk.hook(ran, host=SimpleNamespace(call=lambda *a: {}))
                elapsed_ms = (time.monotonic() - t0) * 1000.0
            self.assertIsNone(got)
            self.assertLess(elapsed_ms, 50.0, f"hook blocked for {elapsed_ms:.1f}ms in mode={mode!r}")
            self.assertEqual(released, ["Total is 999 CAD."])
            self.assertIsNone(chk.shadow)
        self.assertEqual(cover_called, [])
        self.assertEqual(inspect_called, [])

        # Under PLX_ASK_CHECK=shadow: spawns non-blocking daemon thread immediately
        shadow_started = threading.Event()
        shadow_gate = threading.Event()

        def slow_shadow(_p, seconds=None):
            shadow_started.set()
            shadow_gate.wait(timeout=2.0)
            return '{"claims": []}'

        chk_shadow = sa.Checking(SimpleNamespace(_check_call=slow_shadow), "Sales?", lambda _k, _d: None)
        with mock.patch.dict(os.environ, {ask_check.ENABLE_ENV: "shadow"}):
            t0 = time.monotonic()
            got = chk_shadow.hook(ran)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertIsNone(got)
        self.assertLess(elapsed_ms, 50.0)
        self.assertIsNotNone(chk_shadow.shadow)
        self.assertTrue(shadow_started.wait(timeout=2.0))
        shadow_gate.set()
        chk_shadow.shadow.join(timeout=2.0)

    def test_ask_inspect_reconciles_multiple_measures_in_parallel(self) -> None:
        ev1 = _measure_event(NOV, *NOV_ROWS)
        ev2 = _measure_event({**NOV, "period": "2026-10"}, *NOV_ROWS)
        barrier = threading.Barrier(2, timeout=2.0)

        joined_rows = [
            ["CAD", "821661.03", "821661.03", "1202", "278", "0", "0", "1"],
            ["USD", "490964.95", "490964.95", "121", "48", "0", "0", "1"],
        ]

        def concurrent_sql(sql: str):
            barrier.wait()
            return Reader(joined_rows)(sql)

        got = ask_inspect.inspect([ev1, ev2], "Totals kept apart.", concurrent_sql)
        self.assertEqual(got.status, "agrees")


class TaskAndFormattingBugFixTests(unittest.TestCase):
    def test_ask_dates_skips_fenced_code_blocks_and_inline_code_spans(self) -> None:
        sample = (
            "Order placed on 2026-11-21 (period 2026-11, Nov 21, 2026).\n\n"
            "Inline ISO `2026-11-21` and month `2026-11` and ``Nov 21, 2026`` stay exact.\n\n"
            "```json\n"
            '{"order_date": "2026-11-21", "period": "2026-11", "label": "Nov 21, 2026"}\n'
            "```\n\n"
            "```csv\n"
            "id,date,month\n"
            "1,2026-11-21,2026-11\n"
            "```\n\n"
            "Follow-up due 2026-12-05."
        )
        out = ask_dates.dated(sample)
        # Prose formatted cleanly
        self.assertIn("Order placed on 21 Nov 2026 (period Nov 2026, 21 Nov 2026).", out)
        self.assertIn("Follow-up due 5 Dec 2026.", out)
        # Inline code untouched
        self.assertIn("Inline ISO `2026-11-21` and month `2026-11` and ``Nov 21, 2026`` stay exact.", out)
        # Fenced JSON & CSV untouched
        self.assertIn('{"order_date": "2026-11-21", "period": "2026-11", "label": "Nov 21, 2026"}', out)
        self.assertIn("1,2026-11-21,2026-11", out)

    def test_ask_dates_skips_tilde_fences_and_four_backtick_outer_fences(self) -> None:
        tilde_only = (
            "Before 2026-11-21.\n\n"
            "~~~json\n"
            '{"ship_date": "2026-11-21", "month": "2026-11"}\n'
            "~~~\n\n"
            "After 2026-12-05."
        )
        out_tilde = ask_dates.dated(tilde_only)
        self.assertIn("Before 21 Nov 2026.", out_tilde)
        self.assertIn('{"ship_date": "2026-11-21", "month": "2026-11"}', out_tilde)
        self.assertIn("After 5 Dec 2026.", out_tilde)

        four_tick = (
            "Outside 2026-11-21.\n\n"
            "````markdown\n"
            "```json\n"
            '{"inner": "2026-11-21"}\n'
            "```\n"
            "Still inside 4-backtick fence: 2026-11-22 and Nov 23, 2026.\n"
            "````\n\n"
            "End 2026-12-06."
        )
        out_four = ask_dates.dated(four_tick)
        self.assertIn("Outside 21 Nov 2026.", out_four)
        self.assertIn('{"inner": "2026-11-21"}', out_four)
        self.assertIn("Still inside 4-backtick fence: 2026-11-22 and Nov 23, 2026.", out_four)
        self.assertIn("End 6 Dec 2026.", out_four)

    def test_pw_edited_copy_supports_txt_csv_and_md_attachments(self) -> None:
        from operating import instruct_files
        from operator_api.prepared_area import DocumentEditMixin

        with tempfile.TemporaryDirectory() as td:
            desk_files = instruct_files.UploadDesk(Path(td))

            class _Host(DocumentEditMixin):
                def _uploads(self):
                    return desk_files

                def _pw_file(self, reader, file_id):
                    return self._files.get(file_id)

                def _pw_withheld(self, text, guard):
                    return None

            host = _Host()
            reader = SimpleNamespace(key="reader:ana")
            desk = SimpleNamespace(executor=lambda: SimpleNamespace(guard=None))
            cases = [
                ("notes.txt", "txt", b"Ship to Unit 4\n", "Unit 4", "Dock 9"),
                ("items.csv", "csv", b"sku,qty\nSKU-1,10\n", "SKU-1,10", "SKU-1,25"),
                ("memo.md", "md", b"# Summary\nStatus: Draft\n", "Draft", "Final"),
            ]
            host._files = {}
            for fname, expected_kind, raw_bytes, find_s, repl_s in cases:
                fid = f"f_{expected_kind}1234567890"
                host._files[fid] = {
                    "name": fname,
                    "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                }
                res = host._pw_own_file_edit(
                    reader, desk, f"file:{fid}",
                    {"citation": f"file:{fid}", "find": find_s, "replace": repl_s},
                )
                self.assertNotIn("refused", res, f"{fname} unexpectedly refused: {res}")
                copy = res["edited_copy"]
                self.assertEqual(copy["kind"], expected_kind)
                self.assertEqual(copy["name"], f"{fname.rsplit('.', 1)[0]} (edited).{expected_kind}")
                # AskDocument pydantic model and assistant_tools.documents both accept it
                listed = assistant_tools.documents([{
                    "type": "tool_call",
                    "name": "plx.edit_document",
                    "result": json.dumps(res),
                }])
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["kind"], expected_kind)
                doc_model = m.AskDocument(**listed[0])
                self.assertEqual(doc_model.kind, expected_kind)

    def test_record_state_tools_portal_po_number_and_projects_mc_fallback(self) -> None:
        from operator_api.errors import UserFacing

        self.assertIn(record_state_tools.PROJECTS, record_state_tools.NAMES)

        # 1. PO lifecycle SQL fallback matches portal_po_number and returns it
        queries: list[str] = []

        class _FakePoSess:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def available(self):
                return True

            def query(self, sql: str):
                queries.append(sql)
                if "FROM purchase_orders" in sql:
                    return [{
                        "po_number": "PO5148",
                        "supplier_po_number": "SUP-99",
                        "portal_po_number": "PORTAL-7788",
                        "supplier": "Acme",
                        "status": "open",
                        "order_date": "2026-11-01",
                        "requested_date": "2026-11-15",
                        "promised_date": None,
                        "days_late": 10,
                        "verdict": "late",
                        "purchaser": "alice@example.com",
                        "source_systems": ["filemaker", "portal"],
                        "handle": "portal://po/7788",
                    }]
                return []

        reader = SimpleNamespace(email="alice@example.com", display_name="Alice", session=SimpleNamespace())
        with (
            mock.patch("operator_api.purchasing_routes.lifecycle_report",
                       side_effect=UserFacing("not_ready", "warming", 503)),
            mock.patch.object(record_state_tools, "_LiveSqlSession", return_value=_FakePoSess()),
        ):
            out = record_state_tools.po_lifecycle(SimpleNamespace(), reader, {"po": "PORTAL-7788"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["events_status"], "live_sql_fallback")
        self.assertEqual(out["pos"][0]["portal_po_number"], "PORTAL-7788")
        self.assertTrue(any("portal_po_number" in q for q in queries))

        # _po_entry forwards portal_po_number when present on view
        fake_view = SimpleNamespace(
            po_number="PO5148", supplier_po_number="SUP-99", portal_po_number="PORTAL-7788",
            supplier="Acme", status="open", stage="ordered", order_date="2026-11-01",
            eta_date=None, mine=True, po_handle="portal://po/7788", open_url="/po/7788",
            steps=[], updates=[],
        )
        self.assertEqual(record_state_tools._po_entry(fake_view, [])["portal_po_number"], "PORTAL-7788")

        # 1b. Older purchase_orders schema lacking portal_po_number retries cleanly without it
        retry_queries: list[str] = []

        class _LegacyPoSess:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def available(self):
                return True

            def query(self, sql: str):
                retry_queries.append(sql)
                if "portal_po_number" in sql:
                    return None
                if "FROM purchase_orders" in sql:
                    return [{
                        "po_number": "PO5148",
                        "supplier_po_number": "SUP-99",
                        "supplier": "Acme",
                        "status": "open",
                        "order_date": "2026-11-01",
                        "requested_date": "2026-11-15",
                        "promised_date": None,
                        "days_late": 10,
                        "verdict": "late",
                        "purchaser": "alice@example.com",
                        "source_systems": ["filemaker"],
                        "handle": "fm://po/5148",
                    }]
                return []

        with (
            mock.patch("operator_api.purchasing_routes.lifecycle_report",
                       side_effect=UserFacing("not_ready", "warming", 503)),
            mock.patch.object(record_state_tools, "_LiveSqlSession", return_value=_LegacyPoSess()),
        ):
            legacy_out = record_state_tools.po_lifecycle(SimpleNamespace(), reader, {"po": "PO5148"})
        self.assertTrue(legacy_out["ok"])
        self.assertEqual(legacy_out["events_status"], "live_sql_fallback")
        self.assertEqual(legacy_out["pos"][0]["po_number"], "PO5148")
        self.assertIsNone(legacy_out["pos"][0]["portal_po_number"])
        self.assertTrue(any("portal_po_number" in q for q in retry_queries))
        self.assertTrue(any("FROM purchase_orders" in q and "portal_po_number" not in q for q in retry_queries))

        # 2. plx.projects falls back to mission_control_items when store raises not_ready
        mc_queries: list[str] = []

        class _FakeMcSess:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def available(self):
                return True

            def query(self, sql: str):
                mc_queries.append(sql)
                return [
                    {
                        "item_id": "TASK-101",
                        "item_kind": "task",
                        "project": "Q4 Packaging Launch",
                        "bucket": "Artwork",
                        "title": "Approve dielines",
                        "status": "in_progress",
                        "priority": "high",
                        "owner": "Alice",
                        "assigned_to": "Bob",
                        "due_date": "2026-12-10",
                        "completed_at": None,
                        "updated_at": "2026-12-03T15:00:00Z",
                        "source_system": "mission_control",
                        "handle": "mission-control://task/101",
                    },
                    {
                        "item_id": "TASK-102",
                        "item_kind": "task",
                        "project": "Q4 Packaging Launch",
                        "bucket": "Artwork",
                        "title": "Finalize copy",
                        "status": "done",
                        "priority": "medium",
                        "owner": "Alice",
                        "assigned_to": "Alice",
                        "due_date": "2026-12-01",
                        "completed_at": "2026-12-02T10:00:00Z",
                        "updated_at": "2026-12-02T10:00:00Z",
                        "source_system": "mission_control",
                        "handle": "mission-control://task/102",
                    },
                ]

        class _NotReadyStore:
            def list_projects(self, *_a, **_k):
                raise UserFacing("not_ready", "roadmap warming", 503)

            def detail(self, *_a, **_k):
                raise UserFacing("not_ready", "roadmap warming", 503)

        with (
            mock.patch("operator_api.projects_routes._store_for", return_value=_NotReadyStore()),
            mock.patch.object(record_state_tools, "_LiveSqlSession", return_value=_FakeMcSess()),
        ):
            listed = record_state_tools.projects(SimpleNamespace(), reader, {})
            detail = record_state_tools.projects(
                SimpleNamespace(), reader, {"project_id": "Q4 Packaging Launch"}
            )
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["events_status"], "live_sql_fallback")
        self.assertEqual(listed["row_count"], 1)
        self.assertEqual(listed["items"][0]["title"], "Q4 Packaging Launch")
        self.assertEqual(listed["items"][0]["progress_pct"], 50)
        self.assertTrue(detail["ok"])
        self.assertEqual(detail["events_status"], "live_sql_fallback")
        self.assertEqual(len(detail["open_tasks"]), 1)
        self.assertEqual(len(detail["done_7d"]), 1)
        self.assertTrue(any("FROM mission_control_items" in q for q in mc_queries))


if __name__ == "__main__":
    unittest.main()
