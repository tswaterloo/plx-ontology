"""Regression tests for Wave 17B general Ask speed, search, SQL narrowing, link truth,
speculative check timing, cold /api/source door path, and urgent Insights execution.
All test data is strictly synthetic (zero customer/vendor/PO/item hardcoding)."""
from __future__ import annotations

import contextlib
import json
import threading
import time
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest import mock

from operating import ontology_tools_evidence as ote
from operating import ontology_tools_packages as otp
from operating import ontology_tools_sql as ots
from operating import ontology_tools_sql_narrow as sn
from operating.pg import comms_search as cs
from operator_api import (
    ask_evidence as ae,
    ask_legs,
    doors as doors_mod,
    insights_cache as ic,
    simple_ask as sa,
)


class SearchAndNarrowTests(unittest.TestCase):
    def test_value_word_expr_narrows_hyphenated_and_punctuated_codes(self) -> None:
        # Single word (no digit -> prefix, with digit -> exact)
        self.assertEqual(ote.EvidenceTools._value_word_expr("widget"), '"widget"*')
        self.assertEqual(ote.EvidenceTools._value_word_expr("90012"), '"90012"')
        # Hyphenated / punctuated multi-part codes must produce an FTS5 narrowing expression
        # instead of None (which previously fell through to a full-table LIKE scan).
        self.assertEqual(ote.EvidenceTools._value_word_expr("AB-90012X"), '"90012x"*')
        self.assertEqual(ote.EvidenceTools._value_word_expr("DOC-44-REV2"), '"44" AND "rev2"*')
        self.assertEqual(ote.EvidenceTools._value_word_expr("LOT_10_20"), '"10" AND "20"*')

    def test_comms_search_attach_common_chunks_and_rare_sharepoint_direct(self) -> None:
        self.assertLessEqual(cs.ATTACH_COMMON_CHUNKS, 10000)

        class _FakeCur:
            def __init__(self, val):
                self._val = val

            def fetchone(self):
                return (self._val,)

        class _FakePg:
            def execute(self, sql, params=()):
                # Return low estimate (10 rows) for every EXPLAIN / estimate call
                return _FakeCur([{"Plan": {"Plan Rows": 10}}])

        direct, steps = cs.reads_plan(
            _FakePg(), "'raretoken'", ["emails", "sharepoint_files"], {},
            biz="biz", walk=True,
        )
        self.assertEqual(steps, 1)
        self.assertIn(("sharepoint_files", 1), direct)
        self.assertIn(("sharepoint_files", 0), direct)

    def test_comms_search_timeout_bounds_are_positive_and_ordered(self) -> None:
        from operating import ontology_tools_search as search
        # the meaning ranking (median 5.0 s, p90 5.6 s measured) is waited for past its p90
        # outside a leg, and inside one up to the leg's own deadline less its reserves,
        # which leave the files leg room to wait past that p90 too
        self.assertGreater(ots.MEANING_WAIT_SECONDS, 5.6)
        self.assertLess(ots.MEANING_WAIT_SECONDS, search.MAIL_SOURCE_TIMEOUT_DEFAULT_SECONDS)
        self.assertGreater(search.SOURCE_TIMEOUT_DEFAULT_SECONDS - ots.LEG_RESERVE_SECONDS
                           - ots.ANY_WORD_RESERVE_SECONDS, 5.6)
        # the files' text pass fits its measured warm cost (1.8 s) inside the files leg
        self.assertGreater(ots.SP_TEXT_MAX_MS, 1800)
        self.assertLess(ots.SP_TEXT_MAX_MS, search.SOURCE_TIMEOUT_DEFAULT_SECONDS * 1000)
        # the attachment wait is shorter with a full page of hits than with few, and both
        # leave the files leg room for its own text pass
        # owner 12-08: every wait is the one safety ceiling; both fit the files leg
        self.assertLessEqual(ots.ATTACH_WAIT_FULL_SECONDS, ots.ATTACH_WAIT_FEW_SECONDS)
        # (the one ceiling, so the sum is at most the leg's own ceiling, not under it)
        self.assertLessEqual(ots.ATTACH_WAIT_FEW_SECONDS + ots.SP_TEXT_MAX_MS / 1000,
                             search.SOURCE_TIMEOUT_DEFAULT_SECONDS)

    def test_sql_narrow_or_with_mentions_handle_array_narrows_both_branches(self) -> None:
        ix = sn.Indexed(
            text=frozenset({("attachments", "name"), ("emails", "subject")}),
            array=frozenset({("emails", "suppliers")}),
            narrow=True,
            mentions=True,
            pushed=True,
        )
        q_or = (
            "SELECT name, handle FROM attachments "
            "WHERE name ILIKE '%9001%' OR handle = ANY('{h1,h2}'::text[])"
        )
        rw = sn.rewrite(q_or, ix, "biz_sql")
        self.assertIn("attachments.handle = ANY(", rw)
        self.assertIn("biz_sql.narrow('attachments', 'name', '~~*', '%9001%'::text", rw)
        self.assertIn("'{h1,h2}'::text[]", rw)

        # Standalone handle = ANY(...) is already index-pushed and must not be duplicated
        q_only = "SELECT name, handle FROM attachments WHERE handle = ANY('{h1,h2}'::text[])"
        self.assertEqual(sn.rewrite(q_only, ix, "biz_sql"), q_only)

    def test_has_nested_seq_scan_catches_parallel_seq_scan_under_gather(self) -> None:
        plan = {
            "Node Type": "Nested Loop",
            "Plans": [
                {"Node Type": "Index Scan", "Total Cost": 10.0},
                {
                    "Node Type": "Gather",
                    "Total Cost": 5000.0,
                    "Plans": [
                        {"Node Type": "Parallel Seq Scan", "Total Cost": 4500.0},
                    ],
                },
            ],
        }
        self.assertTrue(sn.has_nested_seq_scan(plan))


class LinkTruthAndLatencyTests(unittest.TestCase):
    def test_paired_handle_resolves_customer_balances_and_code_columns(self) -> None:
        cols = ["customer", "customer_code", "amount_due", "customer_handle", "handle"]
        self.assertEqual(ae.paired_handle("customer_code", cols), "customer_handle")
        self.assertEqual(
            ae.paired_handle("supplier_code", ["supplier_code", "supplier_handle"]),
            "supplier_handle",
        )
        self.assertEqual(
            ae.paired_handle("vendor_code", ["vendor_code", "supplier_handle"]),
            "supplier_handle",
        )
        self.assertEqual(
            ae.paired_handle("item_code", ["item_code", "product_handle"]),
            "product_handle",
        )

        def _fake_find(view: str, col: str, number: str) -> list[str]:
            if view == "customer_balances" and col == "customer_code" and number == "SYNTH01":
                return ["bc://production/co/customers/uuid-synth01@v1"]
            return []

        items = [
            {
                "handle": "record://customer_balances/SYNTH01",
                "open_url": None,
                "_view": "customer_balances",
                "_views": ["customer_balances"],
                "_num_col": "customer_code",
                "_number": "SYNTH01",
            }
        ]
        self.assertEqual(ae.resolve_rows(items, _fake_find), 1)
        self.assertEqual(items[0]["handle"], "bc://production/co/customers/uuid-synth01@v1")
        self.assertTrue(str(items[0]["open_url"]).startswith("/source?handle="))
        self.assertEqual(
            ae.row_record(_fake_find, "record://customer_balances/SYNTH01"),
            "bc://production/co/customers/uuid-synth01@v1",
        )

    def test_doors_record_door_now_uses_fast_records_grant_and_isolates_readers(self) -> None:
        calls: list[tuple[str, str]] = []

        class _Worker:
            def run(self, reader, fn):
                calls.append((reader.session.principals, fn.__name__))
                return (SimpleNamespace(grant=f"grant-{sorted(reader.session.principals)[0]}"),
                        "postgresql:///standby", 42, None)

        d = doors_mod.Doors(SimpleNamespace(access_worker=_Worker()))
        r1 = SimpleNamespace(
            session=SimpleNamespace(tenant="t", principals=frozenset({"p1"}), clearance=None,
                                    access=None, service=None, view_as=True),
            mode="entra",
        )
        r2 = SimpleNamespace(
            session=SimpleNamespace(tenant="t", principals=frozenset({"p2"}), clearance=None,
                                    access=None, service=None, view_as=True),
            mode="entra",
        )
        got1 = d.record_door_now(r1)
        got2 = d.record_door_now(r2)
        self.assertIsNotNone(got1)
        self.assertIsNotNone(got2)
        self.assertEqual(got1[0].grant, "grant-p1")
        self.assertEqual(got2[0].grant, "grant-p2")
        self.assertEqual([fn for _, fn in calls], ["grant_records_ahead", "grant_records_ahead"])
        # Second call for r1 hits _record_doors cache without re-running worker
        got1_cached = d.record_door_now(r1)
        self.assertEqual(got1_cached[0].grant, "grant-p1")
        self.assertEqual(len(calls), 2)

    def test_insights_keeper_urgent_bypasses_and_reclaims_from_blocked_bg_workers(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        started = threading.Event()
        bg_count = 0
        bg_lock = threading.Lock()

        def _read(reader, sql):
            nonlocal bg_count
            if sql.startswith("slow:"):
                with bg_lock:
                    bg_count += 1
                    if bg_count >= ic.WORKERS:
                        started.set()
                release.wait(timeout=5.0)
                return {"got": {"columns": ["v"], "rows": [{"cells": ["slow"]}]}}
            return {"got": {"columns": ["v"], "rows": [{"cells": ["fast"]}]}}

        kept = ic.Kept(lambda: 1)
        keeper = ic.Keeper(kept, _read)
        self.addCleanup(lambda: (
            keeper._pool.shutdown(wait=False) if keeper._pool else None,
            keeper._urgent_pool.shutdown(wait=False) if keeper._urgent_pool else None,
        ))
        reader = SimpleNamespace(
            session=SimpleNamespace(principals=frozenset({"u1"}), clearance=None,
                                    access=None, view_as=False, canary=False)
        )
        key = ic.reader_key(reader)
        # Occupy all background workers with slow tiles AND queue our target tile behind them
        keeper.ahead(reader, [f"slow:{i}" for i in range(ic.WORKERS)] + ["builtin:fast_tile"])
        self.assertTrue(started.wait(timeout=2.0))
        # Now an urgent GET arrives for builtin:fast_tile: it must reclaim from the blocked
        # background queue and complete on the dedicated urgent pool while all background
        # workers remain blocked on `release`.
        keeper.ahead(reader, ["builtin:fast_tile"], urgent=True)
        done = keeper.wait_pending(key, "builtin:fast_tile", timeout=1.5)
        self.assertTrue(done, "urgent tile should finish without waiting on blocked bg workers")
        self.assertFalse(release.is_set(), "bg workers must still be blocked when urgent completes")
        self.assertTrue(kept.servable((key, "builtin:fast_tile")))
        self.assertFalse(any(kept.servable((key, f"slow:{i}")) for i in range(ic.WORKERS)))

    def test_shipment_cost_package_multi_party_and_email_billing_classification(self) -> None:
        class _FakeCur:
            def __init__(self, cols, rows):
                self.description = [(c,) for c in cols]
                self._rows = rows

            def fetchall(self):
                return self._rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _FakeTx:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _FakePg:
            def transaction(self):
                return _FakeTx()

            def execute(self, sql, params=None):
                s = " ".join(sql.split())
                if "SELECT mentions(" in s:
                    return _FakeCur(["mentions"], [([
                        "graph-mail://box/msg1@v1",
                        "graph-mail://box/msg2@v1",
                    ],)])
                if "SELECT narrow(" in s:
                    return _FakeCur(["narrow"], [(["graph-mail://box/msg1@v1"],)])
                if "FROM purchase_order_lines" in s:
                    return _FakeCur(
                        ["po_number", "supplier", "item_code", "description", "ordered_quantity",
                         "received_quantity", "uom", "po_status", "expected_date", "source_systems",
                         "po_handle", "handle", "withheld"],
                        [("SYN-PO-101", "Origin Vendor", "ITM-9", "Sample Oil", 10, 10, "KG",
                          "closed", "2026-11-01", "portal", "api://po/1", "api://pol/1", [])],
                    )
                if "FROM email_copies WHERE handle = ANY" in s:   # by a copy's handle
                    return _FakeCur(
                        ["handle", "subject", "sender", "to_addresses", "cc_addresses",
                         "received_at", "attachments", "preview", "withheld"],
                        [
                            ("graph-mail://box/msg1@v1",
                             "Freight Invoice $650.00 - Origin Vendor pickup to North Plant",
                             "billing@fastcarrier.example",
                             ["alex@company.example"],
                             [],
                             "2026-12-01T10:00:00Z", 1,
                             "Invoice total $650.00 USD for pickup at Origin Vendor.", []),
                            ("graph-mail://box/msg2@v1",
                             "BOL & Pickup for Origin Vendor to North Plant",
                             "dispatch@fastcarrier.example",
                             ["ops@company.example"],
                             ["alex@company.example"],
                             "2026-11-28T09:00:00Z", 1,
                             "Bill of lading attached for pickup.", []),
                        ],
                    )
                if "FROM attachments" in s:
                    return _FakeCur(["name", "extension", "size", "handle", "withheld"], [])
                return _FakeCur(["handle", "withheld"], [])

        fake_sql = SimpleNamespace(
            _reader=lambda actor: (None, None),
            _full=lambda actor: True,
            _comms_settings=lambda scope, actor: {},
            _scoped=lambda conn, door, work, extra=None, **kw: work(_FakePg()),
        )
        pkg = otp.PackageTools(SimpleNamespace(), sql_tool=fake_sql)
        with mock.patch.object(ots, "reader_grant", lambda scope, full=True: "g"), \
                mock.patch.object(ots, "Door", lambda g: SimpleNamespace(grant=g)):
            out = pkg.call(
                otp.SHIPMENT_COST,
                {
                    "shipper": "Origin Vendor",
                    "carrier": "FastCarrier",
                    "customer": "EndClient",
                    "person": "Alex",
                    "destination": "North Plant",
                },
                actor="u",
            )
        self.assertTrue(out["ok"])
        self.assertEqual(out["summary"]["ap_invoice_count"], 0)
        self.assertEqual(out["summary"]["related_po_count"], 1)
        self.assertEqual(out["summary"]["carrier_email_count"], 2)
        self.assertEqual(out["summary"]["invoice_or_quote_email_count"], 1)
        self.assertIn("billing_note", out["summary"])
        def _txt(val):
            return val["untrusted_text"] if isinstance(val, dict) else val

        roles = {_txt(e["subject"]): _txt(e["person_role"]) for e in out["carrier_emails"]}
        self.assertEqual(roles["Freight Invoice $650.00 - Origin Vendor pickup to North Plant"], "to")
        self.assertEqual(roles["BOL & Pickup for Origin Vendor to North Plant"], "cc")

    def test_doors_record_door_now_timeout_stale_stamp_and_no_inline_double_count(self) -> None:
        class _Worker:
            def run(self, reader, fn):
                return (SimpleNamespace(grant="fresh"), "postgresql:///standby", 10, None)

        d = doors_mod.Doors(SimpleNamespace(access_worker=_Worker()))
        reader = SimpleNamespace(
            session=SimpleNamespace(tenant="t", principals=frozenset({"p1"}), clearance=None,
                                    access=None, service=None, view_as=True),
            mode="entra",
        )
        key = doors_mod.reader_key(reader)
        # Cold miss must NOT increment inline counter (which is for full get() misses)
        got = d.record_door_now(reader)
        self.assertIsNotNone(got)
        self.assertEqual(d._counts["inline"], 0)

        # Waiter timeout must return None even if a stale/older record exists
        stale = doors_mod.Held(SimpleNamespace(grant="old"), "postgresql:///standby", 9, reader, None)
        d._record_doors[key] = stale
        d._stamp = 10  # newer stamp makes `stale` invalid
        ev = threading.Event()  # never set -> timeout

        class _TimeoutEv:
            def wait(self, timeout=None):
                return False

        d._record_inflight[key] = _TimeoutEv()
        self.assertIsNone(d.record_door_now(reader))

        # Waiter woken up, but stored record has stale stamp -> must return None
        ev.set()
        d._record_inflight[key] = ev
        self.assertIsNone(d.record_door_now(reader))

    def test_insights_reclaim_when_closed_and_thread_safe_lazy_pool_init(self) -> None:
        pool = ic._PriorityPool(max_workers=1, thread_name_prefix="test-close")
        fut = pool.submit(lambda: 1, priority=1)
        pool.shutdown(wait=True)
        self.assertIsNone(pool.reclaim(fut))

        # Concurrent lazy init of _pool and _urgent_pool must yield identical singletons
        kept = ic.Kept(lambda: 1)
        keeper = ic.Keeper(kept, lambda r, s: {"got": {}})
        self.addCleanup(lambda: (
            keeper._pool.shutdown(wait=False) if keeper._pool else None,
            keeper._urgent_pool.shutdown(wait=False) if keeper._urgent_pool else None,
        ))
        barrier = threading.Barrier(6)
        pools: list[int] = []
        urgents: list[int] = []
        lock = threading.Lock()

        def _grab():
            barrier.wait()
            p = keeper.pool()
            u = keeper._urgent()
            with lock:
                pools.append(id(p))
                urgents.append(id(u))

        threads = [threading.Thread(target=_grab) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(pools)), 1)
        self.assertEqual(len(set(urgents)), 1)

    def test_shipment_cost_package_person_only_and_inclusive_until_date(self) -> None:
        seen_sql: list[tuple[str, dict]] = []

        class _FakeCur:
            def __init__(self, cols, rows):
                self.description = [(c,) for c in cols]
                self._rows = rows

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _FakePg:
            @contextlib.contextmanager
            def transaction(self):
                yield

            def execute(self, sql, params=None):
                s = " ".join(str(sql).split())
                seen_sql.append((s, dict(params or {})))
                if "SELECT mentions(" in s:
                    return _FakeCur(["mentions"], [(["graph-mail://box/m-person@v1"],)])
                if "SELECT narrow(" in s:
                    return _FakeCur(["narrow"], [([],)])
                if "FROM email_copies WHERE handle = ANY" in s:   # by a copy's handle
                    return _FakeCur(
                        ["handle", "subject", "sender", "to_addresses", "cc_addresses",
                         "received_at", "attachments", "preview", "withheld"],
                        [("graph-mail://box/m-person@v1", "Pickup coordinated", "alex@company.example",
                          ["ops@company.example"], [], "2026-11-30T14:00:00Z", 0, "Pickup ready", [])],
                    )
                return _FakeCur(["handle", "withheld"], [])

        fake_sql = SimpleNamespace(
            _reader=lambda actor: (None, None),
            _full=lambda actor: True,
            _comms_settings=lambda scope, actor: {},
            _scoped=lambda conn, door, work, extra=None, **kw: work(_FakePg()),
        )
        pkg = otp.PackageTools(SimpleNamespace(), sql_tool=fake_sql)
        with mock.patch.object(ots, "reader_grant", lambda scope, full=True: "g"), \
                mock.patch.object(ots, "Door", lambda g: SimpleNamespace(grant=g)):
            out_person = pkg.call(otp.SHIPMENT_COST, {"person": "Alex"}, actor="u")
            out_until = pkg.call(
                otp.SHIPMENT_COST, {"carrier": "FastCarrier", "until": "2026-11-30"}, actor="u",
            )
        self.assertTrue(out_person["ok"])
        self.assertEqual(out_person["summary"]["carrier_email_count"], 1)
        self.assertTrue(out_until["ok"])
        narrow_calls = [s for s, _ in seen_sql if "SELECT narrow(" in s]
        self.assertTrue(narrow_calls)
        self.assertIn("(%(until)s::date + 1)::timestamptz", narrow_calls[0])


if __name__ == "__main__":
    unittest.main()
