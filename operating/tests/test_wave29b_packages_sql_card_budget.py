"""Wave 29B tests:
1. plx.purchase_order_package: exact unfiltered summary counts & full draft_purchase_orders,
   _fit_budget secondary-noise-first trimming, and supplier-scoped PO joins (no cross-supplier
   PO-number collisions).
2. plx.party_relationship_brief: explicit open_sales_orders basis and breakdown
   (open_orders' count, and counted_as: each bucket it leaves out with its count).
3. plx.shipment_cost_package: order/po/shipment-only mention_queries + sales_orders resolution
   + Wave 27C sales_invoices lookup by order_handle/shipment_handle (with 42703 fallback).
4. plx.sql post-firewall row trimming (fit_sql_rows + MCPServer.handle) preventing
   result_too_large on wide compare:true measures while preserving RESULTS pagination.
5. plx.sql({"record": ...}) card reading deduplication and progressive _fits_response
   bounding (SHOWN 10 -> 5 -> 3 -> 1 -> 0 + thread_state + hop-1 chain rows).
6. SQL validator ROLLUP/CUBE allowance, _comms_widened bot/bulk noise gating, and
   source_systems / customer_balances catalog annotations.
"""
from __future__ import annotations

import ast
import dataclasses
import datetime as dt
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

import psycopg

from operating import (
    mcp_server,
    mcp_server_evidence as mse,
    mcp_server_results as msr,
    ontology_tools_card as card_mod,
    ontology_tools_packages as pkg,
    ontology_tools_sql as sqlt,
    ontology_tools_sql_catalog as sql_cat,
    ontology_tools_sql_check as sql_check,
    ontology_tools_sql_rows as sql_rows,
)
from operating.ontology_tools_identity import ToolError
from operating.pg import business_views as bv
from operating.pg import comms_identity
from operating.pg import comms_search as cs
from operating.pg import door
from operating.tests import pg_testdb

ROOT = Path(__file__).resolve().parents[2]


def _setup_guarded_views(
    conn: psycopg.Connection,
    view_names: tuple[str, ...],
    *,
    drop_cols: dict[str, set[str]] | None = None,
) -> None:
    drop_cols = drop_cols or {}
    conn.execute(Path(bv.MIGRATION).read_text(encoding="utf-8"))
    conn.execute("CREATE SCHEMA IF NOT EXISTS biz_sql")
    for name in view_names:
        v = bv.VIEWS[name]
        dropped = drop_cols.get(name, set())
        if dropped:
            v = dataclasses.replace(v, cols=[c for c in v.cols if c.name not in dropped])
        cols_ddl = ", ".join(f'"{n}" {k}' for n, k in bv.columns(v))
        conn.execute(f"DROP VIEW IF EXISTS biz_sql.{name} CASCADE")
        conn.execute(f"DROP TABLE IF EXISTS biz.{name} CASCADE")
        conn.execute(f"CREATE TABLE biz.{name} ({cols_ddl})")
        pg_testdb.class_rows_from_pilot(conn, name, {c.name for c in v.cols})
        ddl = door.view_ddl(conn, v, "biz", "biz_sql")
        if name not in comms_identity.COPIES:
            conn.execute(ddl)
            continue
        # the Ask's names: the per-copy door view and the identity view made over it
        copies = comms_identity.COPIES[name]
        conn.execute(f"DROP VIEW IF EXISTS biz_sql.{copies} CASCADE")
        conn.execute(ddl.replace(f"CREATE VIEW biz_sql.{name} ", f"CREATE VIEW biz_sql.{copies} ",
                                 1))
        conn.execute(comms_identity.view_ddl(name, "biz_sql", [c.name for c in v.cols],
                                             tail=("withheld",)))


def _set_door_classes(conn: psycopg.Connection, classes: set[int]) -> None:
    arr = "{" + ",".join(str(b) for b in sorted(classes)) + "}"
    conn.execute("SELECT set_config('plx.classes', %s, true)", (arr,))
    conn.execute("SELECT set_config('plx.dclasses', '{}', true)")
    conn.execute("SELECT set_config('plx.d_hidden', '{}', true)")


def _scoped_package_tool(dsn: str, classes: set[int] = frozenset({0})) -> pkg.PackageTools:
    tool = pkg.PackageTools(base=SimpleNamespace())

    def _run_scoped(_actor, work):
        with psycopg.connect(dsn) as conn:
            with conn.transaction():
                conn.execute("SET LOCAL search_path = biz_sql, pg_catalog")
                _set_door_classes(conn, set(classes))
                return work(conn)

    tool._run_scoped = _run_scoped
    return tool


def _card_msg_row(idx: int, src: str, handle: str, at: str, title: str, who: str) -> dict:
    return {
        "cite": f"sql://bbbbbbbbbbbbbbbbbbbb#row={idx}",
        "cells": [src, handle, at, {"untrusted_text": title}, {"untrusted_text": who}],
    }


class Wave29BUnitTests(unittest.TestCase):
    def test_fit_budget_drains_secondary_noise_before_trimming_pos_or_lines(self):
        pos = [
            {
                "po_number": f"PO{1000 + i}",
                "supplier": "Northwind Chem",
                "order_date": "2026-11-01",
                "status": "open" if i < 4 else "draft",
                "total": "1250.00",
                "total_currency": "CAD",
                "pilot": False,
                "handle": f"api://po/{i}",
            }
            for i in range(12)
        ]
        lines = [
            {
                "po_number": f"PO{1000 + (i % 12)}",
                "item_code": f"RM-{i:03d}",
                "description": f"Raw Material {i}",
                "ordered_quantity": "100",
                "uom": "KG",
                "line_total": "500.00",
                "line_total_currency": "CAD",
                "handle": f"api://pol/{i}",
            }
            for i in range(18)
        ]
        # Massive secondary noise arrays (~55 KB raw) that must drain to 0 FIRST
        noisy_emails = [
            {
                "received_date": "2026-11-15",
                "sender": f"ops{i}@northwind.example",
                "subject": f"Order update {i} " + ("status details " * 8),
                "snippet": "Long email body text " + ("tracking update " * 14),
                "handle": f"graph-mail://box-1/{'E' * 45}{i:02d}@ck",
            }
            for i in range(30)
        ]
        noisy_events = [
            {
                "po_handle": f"api://po/{i % 12}",
                "kind": "eta",
                "event_date": "2026-11-20",
                "quote": "We will ship this order on schedule " + ("extra note " * 10),
                "subject": f"Re: PO{1000 + (i % 12)} update",
                "handle": f"graph-mail://box-1/{'V' * 45}{i:02d}@ck",
            }
            for i in range(30)
        ]
        noisy_chain = [
            {
                "type": "Shipment",
                "link_type": "Shipment.for_po",
                "tier": "verified",
                "handle": f"api://shipment/{'S' * 40}{i:02d}",
            }
            for i in range(40)
        ]
        noisy_atts = [
            {
                "name": f"261115-packing-list-{i}.pdf",
                "extension": "pdf",
                "size": 50000,
                "email_subject": f"Packing list {i} " + ("attachment note " * 6),
                "handle": f"graph-mail://box-1/{'A' * 45}{i:02d}@ck#attachment=a{i}",
            }
            for i in range(30)
        ]
        noisy_rl = [
            {
                "receipt_number": f"RC-{i}",
                "po_number": f"PO{1000 + (i % 12)}",
                "product": f"Raw Material {i} " + ("batch lot " * 6),
                "lot_number": f"LOT-{i:04d}",
                "handle": f"api://rl/{i}",
            }
            for i in range(35)
        ]
        payload = {
            "ok": True,
            "summary": {
                "po_count": 12,
                "non_pilot_po_count": 12,
                "pilot_po_count": 0,
                "status_counts": {"open": 4, "draft": 8, "closed": 0, "unknown": 0, "pilot": 0, "non_pilot_total": 12, "total": 12},
                "draft_purchase_orders": [{"po_number": p["po_number"], "handle": p["handle"]} for p in pos[4:]],
            },
            "purchase_orders": pos,
            "lines": lines,
            "receipts": [],
            "receipt_lines": noisy_rl,
            "supplier_invoices": [],
            "freight_and_customs": {
                "freight_bills": [],
                "carrier_broker_ap_invoices": [],
                "linked_chain_records": noisy_chain,
            },
            "po_events": noisy_events,
            "emails": noisy_emails,
            "teams_messages": [],
            "attachments": noisy_atts,
            "withheld_columns": [],
            "partial": False,
        }
        # 12-04: the Ask's result window holds this package whole (nothing drained to fit)
        import copy
        whole = pkg._finalize_package(copy.deepcopy(payload), pkg.PO_PACKAGE)
        self.assertFalse(whole.get("truncated"))
        self.assertEqual(len(whole["emails"]), len(noisy_emails))
        # past its budget (the small window), noise goes first and the cut is said
        from operating.tests import result_window
        final = result_window.finalize_small(payload, pkg.PO_PACKAGE)
        fw = msr._firewall(final, pkg.PO_PACKAGE)
        encoded = json.dumps(fw, ensure_ascii=False, separators=(",", ":"))
        self.assertLess(len(encoded), result_window.SMALL_CHARS, f"len={len(encoded)}")
        self.assertTrue(final.get("truncated"))
        # Primary purchase_orders and lines MUST remain completely intact!
        self.assertEqual(len(final["purchase_orders"]), 12)
        self.assertEqual(len(final["lines"]), 18)
        self.assertEqual(len(final["summary"]["draft_purchase_orders"]), 8)
        # Secondary noise alone was cut, to one row ceiling, each section named with its counts
        noise = {"linked_chain_records": final["freight_and_customs"]["linked_chain_records"],
                 "po_events": final["po_events"], "emails": final["emails"],
                 "attachments": final["attachments"], "receipt_lines": final["receipt_lines"]}
        totals = {"linked_chain_records": 40, "po_events": 30, "emails": 30, "attachments": 30,
                  "receipt_lines": 35}
        self.assertEqual(len({len(rows) for rows in noise.values()}), 1)
        for name, rows in noise.items():
            self.assertLess(len(rows), totals[name], name)
            self.assertIn(name, final["truncated_sections"])
            self.assertEqual(final["truncation_counts"][name], {"shown": len(rows), "total": totals[name]})
        self.assertNotIn("lines", final["truncation_counts"])
        self.assertNotIn("purchase_orders", final["truncation_counts"])

    def test_fit_sql_rows_and_mcp_server_post_firewall_prevent_result_too_large(self):
        from operating.tests import result_window
        result_window.small(self)
        rid = "11112222333344445555"
        result_id = f"sql://{rid}"
        raw_rows = [(f"Customer {i:03d} International Packaging Corp", Decimal(1000 + i), Decimal(900 + i), f"CAD") for i in range(220)]
        sql_rows.RESULTS.put(rid, {
            "actor": "test-actor",
            "sql": "SELECT customer, revenue, prior_revenue, currency FROM sales",
            "columns": ["customer", "revenue", "prior_revenue", "currency"],
            "rows": raw_rows,
            "complete": True,
            "views": ["sales_invoice_lines"],
            "built": None,
            "sources": [],
            "profile": {"rows": 220, "exact": True, "shown": 220},
        })
        shown_rows = [
            {
                "cite": f"{result_id}#row={i}",
                "cells": [
                    {"untrusted_text": f"Customer {i:03d} International Packaging Corp — North America Division"},
                    str(1000 + i),
                    str(900 + i),
                    "CAD",
                    {"untrusted_text": f"Long comparative variance commentary for customer {i:03d} period over period delta"},
                ],
            }
            for i in range(220)
        ]
        # Simulate a wide compare:true measure payload whose post-firewall JSON blows the small window (CLIENT_SHOWN_CHARS)
        oversized = {
            "result": result_id,
            "scope": "sales_invoice_lines: 220 rows shown",
            "columns": ["customer", "revenue", "prior_revenue", "currency", "comment"],
            "rows": shown_rows,
            "row_count": 220,
            "profile": {"rows": 220, "exact": True, "shown": 220},
            "truncated": False,
            "views": ["sales_invoice_lines"],
            "measure": {
                "id": "sales_revenue",
                "name": "Sales revenue",
                "compare": True,
                "description": "Wide comparative sales revenue breakdown " * 20,
            },
            "default_filters": ["is_test = false", "pilot = false"],
            "excluded": [{"parameter": "pilot", "says": "BC pilot rows", "n": 14, "value": "12345.00"}],
        }
        pre_fw = json.dumps(msr._firewall(oversized, "plx.sql"), ensure_ascii=False, separators=(",", ":"))
        self.assertGreater(len(pre_fw), mse.CLIENT_SHOWN_CHARS)

        # 1) Direct fit_sql_rows test
        def _fits_fw(cand):
            enc = json.dumps(msr._firewall(dict(cand), "plx.sql"), ensure_ascii=False, separators=(",", ":"))
            return mcp_server.shown_fits("plx.sql", enc)

        fitted = sql_rows.fit_sql_rows(oversized, _fits_fw)
        self.assertIsNotNone(fitted)
        assert fitted is not None
        self.assertTrue(fitted["truncated"])
        k = fitted["shown_rows"]
        self.assertGreater(k, 0)
        self.assertLess(k, 220)
        self.assertEqual(fitted["row_count"], k)
        self.assertEqual(len(fitted["rows"]), k)
        self.assertEqual(fitted["total_rows"], 220)
        self.assertEqual(fitted["rows_found"], 220)
        self.assertEqual(fitted["continue"]["next"], {"page": result_id, "offset": k})
        self.assertEqual(len(sql_rows.RESULTS.get(rid)["rows"]), 220)
        self.assertFalse(sql_rows.RESULTS.get(rid)["complete"])

        # 2) End-to-end MCPServer.handle test (must NEVER return result_too_large!)
        from collections import deque

        srv = mcp_server.MCPServer.__new__(mcp_server.MCPServer)
        srv.seen_ids = set()
        srv.id_order = deque()
        srv.ready = True
        srv.call_times = deque()
        srv._claim_holder = None
        srv._text = None
        srv._unkept = None
        srv._read_scope = None
        srv.peer_role = None
        srv.returned_names = set()
        srv.agent_run = SimpleNamespace(
            refusal=lambda *a, **kw: None,
            record=lambda *a, **kw: None,
            meta=lambda *a, **kw: {"calls": 1},
        )
        srv._action_type = lambda *a, **kw: "read"
        srv._call = lambda name, arguments: dict(oversized)
        srv._escalation = lambda name, built: None
        srv._freshness_meta = lambda: {"status": "fresh", "as_of": "2026-12-03"}
        srv._note_returned = lambda *a, **kw: None
        srv._close_reads = lambda: None
        srv._cleared_note = lambda *a, **kw: ""
        srv._argument_names = lambda *a, **kw: ()

        resp = srv.handle({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "plx.sql", "arguments": {"measure": "sales_revenue", "compare": True}},
        })
        res = resp["result"]
        self.assertFalse(res["isError"], res)
        text = res["content"][0]["text"]
        self.assertLessEqual(len(text), mse.CLIENT_SHOWN_CHARS)
        parsed = json.loads(text)
        self.assertTrue(parsed["truncated"])
        self.assertGreater(parsed["shown_rows"], 0)
        self.assertLess(parsed["shown_rows"], 220)
        self.assertEqual(parsed["row_count"], parsed["shown_rows"])
        self.assertEqual(parsed["continue"]["next"]["offset"], parsed["shown_rows"])
        next_page = parsed["continue"]["next"]["page"]
        if isinstance(next_page, dict):
            next_page = next_page.get("untrusted_text")
        self.assertEqual(next_page, result_id)

    def test_card_deduplicates_readings_and_bounds_oversized_card_with_read_on(self):
        from operating.tests import result_window
        result_window.small(self)
        # 1) Build an oversized chain + 10 verbose messages that together exceed CLIENT_SHOWN_CHARS
        rid = "aaaaaaaaaaaaaaaaaaaa"
        chain_rows = [
            {"cite": f"sql://{rid}#row=0", "cells": ["0", "start", "PurchaseOrder", "api://po/1", "PO-100", {"untrusted_text": "Start record"}]}
        ] + [
            {
                "cite": f"sql://{rid}#row={i}",
                "cells": [
                    "1", "out", "PurchaseOrderLine", f"api://pol/{i}",
                    f"LINE-{i}", {"untrusted_text": f"Linked hop-1 line detail {i} " + ("item spec " * 25)},
                ],
            }
            for i in range(1, 140)
        ]
        sql_rows.RESULTS.put(rid, {
            "actor": "a",
            "sql": "chain PO-100",
            "columns": ["hop", "direction", "type", "handle", "label", "facts"],
            "rows": [
                (0, "start", "PurchaseOrder", "api://po/1", "PO-100", "Start record"),
                *[(1, "out", "PurchaseOrderLine", f"api://pol/{i}", f"LINE-{i}", "spec") for i in range(1, 140)],
            ],
            "complete": True,
            "views": ["records"],
            "built": None,
            "sources": [],
            "profile": {"rows": 140, "exact": True, "shown": 140},
        })
        chain_out = {
            "result": f"sql://{rid}",
            "scope": "chain PO-100",
            "columns": ["hop", "direction", "type", "handle", "label", "facts"],
            "rows": chain_rows,
            "row_count": len(chain_rows),
            "profile": {"rows": 140, "exact": True, "shown": 140},
            "truncated": False,
            "views": ["records"],
            "chain": {"start": "PO-100", "hops": 1, "records": 139, "ambiguous": False},
        }
        visible_msgs = [
            _card_msg_row(
                i, "mail", f"graph-mail://box/m-{i}", f"2026-11-{20 - i:02d}T10:00:00+00:00",
                f"Re: PO-100 shipment update {i} " + ("extra subject text " * 25),
                f"vendor{i}@acme.example",
            )
            for i in range(12)
        ]
        fake_tool = SimpleNamespace(
            _call=lambda args, actor: {
                "result": "sql://bbbbbbbbbbbbbbbbbbbb",
                "columns": ["source", "handle", "at", "title", "who"],
                "rows": visible_msgs,
                "profile": {"rows": 12},
                "views": ["emails"],
            }
        )
        fake_enriched = [
            {
                **r,
                "reading": {
                    "thread_key": f"t-{i}",
                    "who_owes_whom": "we_owe_them",
                    "needs_act": True,
                    "needs_reply": True,
                    "replied": False,
                    "summary": f"Long reading summary {i} " + ("action detail " * 25),
                },
            }
            for i, r in enumerate(visible_msgs[:10])
        ]
        fake_ts = {
            "source": card_mod.READINGS_SOURCE_NAME,
            "messages_checked": 10,
            "readings_found": 10,
            "threads": [
                {
                    "source": "mail",
                    "latest_handle": f"graph-mail://box/m-{i}",
                    "latest_at": f"2026-11-{20 - i:02d}T10:00:00+00:00",
                    "visible_messages": 1,
                    "thread_key": f"t-{i}",
                    "who_owes_whom": "we_owe_them",
                    "needs_reply": True,
                    "replied": False,
                }
                for i in range(10)
            ],
        }
        with mock.patch.object(card_mod.chain, "walk", return_value=chain_out), \
                mock.patch.object(card_mod, "_enrich_with_readings", return_value=(fake_enriched, fake_ts, None)):
            out = card_mod.card(fake_tool, None, None, None, {"record": "PO-100"})

        self.assertTrue(card_mod._fits_card_response(out))
        fw_text = json.dumps(msr._firewall(out, "plx.sql"), ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(len(fw_text), mse.CLIENT_SHOWN_CHARS)
        self.assertIn("card", out)
        # Card trimmed newest and preserved exact read_on cursor for paging remaining messages
        kept_newest = len(out["card"]["newest"])
        self.assertLess(kept_newest, 10)
        self.assertEqual(
            out["card"]["read_on"],
            f'{{"page": "sql://bbbbbbbbbbbbbbbbbbbb", "offset": {kept_newest}}}',
        )
        # Hop-0 start record is preserved, and hop-1 chain rows paginate via continue.next
        self.assertGreaterEqual(len(out["rows"]), 1)
        self.assertEqual(out["rows"][0]["cells"][0], "0")
        if out.get("truncated"):
            self.assertEqual(out["continue"]["next"]["offset"], len(out["rows"]))

    def test_card_enrich_with_readings_deduplicates_prose_fields_from_thread_state(self):
        visible = [
            _card_msg_row(0, "mail", "graph-mail://box/m-1", "2026-11-20T10:00:00+00:00",
                          "Re: PO-100", "vendor@acme.example"),
        ]
        reading_row = {
            "source": "emails",
            "message_key": "m-1",
            "handles": ["graph-mail://box/m-1"],
            "thread_key": "t-100",
            "said_at": dt.datetime(2026, 11, 20, 10, 0, tzinfo=dt.timezone.utc),
            "from_side": "outside",
            "needs_act": True,
            "actor": "buyer@plx.example",
            "actor_person": "Person:staff-1",
            "actor_basis": "staff",
            "sender_person": None,
            "act": "Confirm updated delivery schedule",
            "act_class": "reply",
            "due": dt.date(2026, 11, 24),
            "promise": "Will confirm by Tuesday",
            "waiting_on": "",
            "counterpart": "Acme Vendor",
            "summary": "Vendor asked for confirmation of delivery schedule for PO-100.",
            "read_ver": 1,
            "read_at": dt.datetime(2026, 11, 20, 11, 0, tzinfo=dt.timezone.utc),
        }
        scope = SimpleNamespace(is_owner=True, held_markings=frozenset())
        tool = SimpleNamespace(base=SimpleNamespace())
        with mock.patch.object(card_mod, "_fetch_readings", return_value=([reading_row], None)), \
                mock.patch.object(card_mod, "_is_owner", return_value=True), \
                mock.patch.object(card_mod, "_people_guard", return_value=None):
            enriched, ts, err = card_mod._enrich_with_readings(
                tool, None, scope, None, ["source", "handle", "at", "title", "who"], visible
            )
        self.assertIsNone(err)
        self.assertIsNotNone(ts)
        # Full reading prose lives ONCE on card.newest[0]["reading"]
        self.assertIn("summary", enriched[0]["reading"])
        self.assertEqual(enriched[0]["reading"]["due"], "2026-11-24")
        # thread_state keeps compact state (due, who_owes_whom, needs_reply, replied)
        # and does NOT duplicate verbose prose fields
        t0 = ts["threads"][0]
        self.assertEqual(t0["thread_key"], "t-100")
        self.assertEqual(t0["due"], "2026-11-24")
        self.assertEqual(t0["who_owes_whom"], "we_owe_them")
        self.assertTrue(t0["needs_reply"])
        for prose_key in ("summary", "act", "waiting_on", "promise", "actor", "counterpart"):
            self.assertNotIn(prose_key, t0)

    def test_sql_check_allows_rollup_and_cube_in_group_by_and_blocks_bare_calls(self):
        good_sqls = [
            "SELECT customer, status, count(*) FROM sales_orders GROUP BY ROLLUP (customer, status)",
            "SELECT customer, status, sum(value) FROM sales_orders GROUP BY customer, ROLLUP (status)",
            "SELECT customer, status, count(*) FROM sales_orders GROUP BY CUBE (customer, status)",
            "SELECT grouping(customer), customer, count(*) FROM sales_orders GROUP BY DISTINCT ROLLUP (customer)",
            "SELECT customer, status, count(*) FROM sales_orders GROUP BY GROUPING SETS (ROLLUP (customer, status), CUBE (status))",
        ]
        for sql in good_sqls:
            self.assertEqual(sql_check.check(sql), sql)

        for bad_sql in (
            "SELECT cube(1)",
            "SELECT rollup(1)",
            "SELECT 1, rollup(1)",
            "SELECT (rollup(1))",
            "SELECT DISTINCT rollup(1)",
            "SELECT 1 FROM t ORDER BY rollup(1)",
            "SELECT 1 FROM t WHERE (cube(1))",
            "SELECT coalesce(1, cube(1))",
            "SELECT a FROM t GROUP BY a HAVING rollup(1) > 0",
            "SELECT a FROM t GROUP BY a ORDER BY cube(1)",
            "SELECT a FROM t GROUP BY ROLLUP(cube(1))",
            "SELECT a FROM t GROUP BY a UNION SELECT rollup(1)",
            "SELECT 1 FROM (SELECT a FROM t GROUP BY ROLLUP(a)) s ORDER BY rollup(1)",
        ):
            with self.assertRaises(ToolError, msg=bad_sql) as ctx:
                sql_check.check(bad_sql)
            self.assertEqual(ctx.exception.code, "invalid_sql", bad_sql)

    def test_fit_sql_rows_k_zero_omits_continue_and_gives_cell_read_hint(self):
        rid = "cccccccccccccccccccc"
        result_id = f"sql://{rid}"
        sql_rows.RESULTS.put(rid, {
            "actor": "a",
            "sql": "SELECT x FROM t",
            "columns": ["x"],
            "rows": [("huge",)],
            "complete": True,
            "views": ["t"],
            "built": None,
            "sources": [],
            "profile": {"rows": 1, "exact": True, "shown": 1},
        })
        out = {
            "result": result_id,
            "scope": "t: 1 row",
            "columns": ["x"],
            "rows": [{"cite": f"{result_id}#row=0", "cells": ["huge"]}],
            "row_count": 1,
            "profile": {"rows": 1, "exact": True, "shown": 1},
            "truncated": False,
            "views": ["t"],
            "continue": {"shown": 1, "from": 0, "rows_found": 1, "next": {"page": result_id, "offset": 1}},
        }
        # Force fits() to accept ONLY 0 rows (e.g., metadata alone leaves no room for row 0)
        fitted = sql_rows.fit_sql_rows(out, lambda cand: len(cand.get("rows") or []) == 0)
        self.assertIsNotNone(fitted)
        assert fitted is not None
        self.assertEqual(fitted["rows"], [])
        self.assertEqual(fitted["shown_rows"], 0)
        self.assertEqual(fitted["row_count"], 0)
        self.assertTrue(fitted["truncated"])
        self.assertNotIn("continue", fitted)
        self.assertIn('"column": 0', fitted["profile"]["page"])
        self.assertIn('"from": 0', fitted["profile"]["page"])
        self.assertNotIn(f'"offset": 0}}', fitted["profile"]["page"])
        self.assertFalse(sql_rows.RESULTS.get(rid)["complete"])

    def test_fit_sql_rows_drop_meanings_keeps_all_rows_without_false_truncation(self):
        rid = "dddddddddddddddddddd"
        result_id = f"sql://{rid}"
        sql_rows.RESULTS.put(rid, {
            "actor": "a",
            "sql": "SELECT x FROM t",
            "columns": ["x"],
            "rows": [("ok",)],
            "complete": True,
            "views": ["t"],
            "built": None,
            "sources": [],
            "profile": {"rows": 1, "exact": True, "shown": 1},
        })
        out = {
            "result": result_id,
            "scope": "t: 1 row",
            "columns": ["x"],
            "rows": [{"cite": f"{result_id}#row=0", "cells": ["ok"]}],
            "row_count": 1,
            "profile": {"rows": 1, "exact": True, "shown": 1},
            "truncated": False,
            "views": ["t"],
            "meanings": {"x": "M" * 50000},
        }
        # Fits cleanly once meanings is dropped (all 1 of 1 rows remain!)
        fitted = sql_rows.fit_sql_rows(out, lambda cand: len(json.dumps(cand)) <= 2000)
        self.assertIsNotNone(fitted)
        assert fitted is not None
        self.assertNotIn("meanings", fitted)
        self.assertEqual(len(fitted["rows"]), 1)
        self.assertFalse(fitted["truncated"])
        self.assertNotIn("note", fitted)
        self.assertTrue(sql_rows.RESULTS.get(rid)["complete"])

    def test_shipment_cost_package_reraises_unexpected_db_errors(self):
        class _BoomPG:
            def execute(self, sql, params=None):
                raise RuntimeError("boom_unexpected_db_error")

        tool = pkg.PackageTools(base=SimpleNamespace())
        tool._run_scoped = lambda actor, work: work(_BoomPG())
        with self.assertRaises(RuntimeError):
            tool.call(pkg.SHIPMENT_COST, {"order": "SO-999"}, actor=None)

    def test_fit_budget_refreshes_truncated_sections_after_post_metadata_retry(self):
        # Craft a payload where Pass 2 trims emails so raw fits, then adding truncation_note
        # nudges over the tight max_chars budget, triggering post-metadata retry trim on lines.
        payload = {
            "ok": True,
            "summary": {"po_count": 1},
            "purchase_orders": [{"po_number": "PO1", "handle": "api://po/1"}],
            "lines": [{"item_code": f"I{i}", "description": "x" * 120} for i in range(6)],
            "emails": [{"subject": "e" * 80}],
            "withheld_columns": [],
            "partial": False,
        }
        # Measure exact size with emails=[] and no truncation metadata, then set max_chars
        # slightly above that so Pass 2 stops after draining emails, and adding truncation_note
        # forces post-metadata retry to trim lines too!
        base_no_emails = dict(payload, emails=[])
        no_emails_len = pkg._firewalled_len(base_no_emails, pkg.PO_PACKAGE)
        tight = no_emails_len + 40
        fitted = pkg._fit_budget(payload, pkg.PO_PACKAGE, max_chars=tight, max_envelope_bytes=None)
        self.assertLessEqual(pkg._firewalled_len(fitted, pkg.PO_PACKAGE), tight)
        self.assertEqual(fitted["emails"], [])
        self.assertLess(len(fitted["lines"]), 6)
        self.assertIn("emails", fitted["truncated_sections"])
        self.assertIn("lines", fitted["truncated_sections"])

    def test_comms_widened_bot_noise_filter(self):
        # Row shape: (view, handle, title, sender, at, sender_domain, addresses, body, start, sclass)
        bot_rows = [
            ("emails", "graph-mail://b/1", "Daily briefing", "no-reply@outlook.mail.microsoft",
             dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc), "outlook.mail.microsoft", [], "digest", 0, "external"),
            ("emails", "graph-mail://b/2", "[org/repo] Issue #1", "notifications@github.com",
             dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc), "github.com", [], "ci update", 0, "external"),
            ("emails", "graph-mail://b/3", "Viva Digest", "viva-noreply@microsoft.com",
             dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc), "microsoft.com", [], "summary", 0, "external"),
        ]
        human_row = (
            "emails", "graph-mail://b/4", "PO-100 update", "ops@northwind.example",
            dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc), "northwind.example", [], "shipped", 0, "external",
        )
        teams_row = (
            "teams_messages", "teams-chat://c/1", None, "notifications@github.com",
            dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc), None, [], "msg", 0, "internal",
        )
        for br in bot_rows:
            self.assertTrue(sqlt._is_widened_bot_noise(br, words=("shipment", "delay")), br[3])
        self.assertFalse(sqlt._is_widened_bot_noise(human_row, words=("shipment", "delay")))
        self.assertFalse(sqlt._is_widened_bot_noise(teams_row, words=("shipment", "delay")))
        # Explicitly searching for github or filtering by participant preserves the sender
        self.assertFalse(sqlt._is_widened_bot_noise(bot_rows[1], words=("github", "issue")))
        self.assertFalse(
            sqlt._is_widened_bot_noise(bot_rows[1], words=("issue",), who=cs.Party("address", "notifications@github.com"))
        )

    def test_sql_catalog_annotations_for_source_systems_and_customer_balances(self):
        self.assertIn("NOT text[]", sql_cat.RULES)
        self.assertIn("source_systems", sql_cat.RULES)
        d = sql_cat._dictionary()
        cb_about = d["customer_balances"]["about"]
        self.assertIn("open-AR-only", cb_about)
        self.assertIn("no status column", cb_about)
        self.assertIn("receivable_documents", cb_about)
        # Every view exposing source_systems explicitly annotates comma-separated text, NOT text[]
        checked = 0
        for vname, vdoc in d.items():
            cols = vdoc.get("columns") or {}
            if "source_systems" in cols:
                checked += 1
                self.assertIn("NOT text[]", cols["source_systems"], f"{vname}.source_systems")
                self.assertIn("LIKE '%bc%'", cols["source_systems"], f"{vname}.source_systems")
        self.assertGreaterEqual(checked, 10)
        # Ensure zero duplicate keys in DOC_UNTIL_TRAIN
        src = (ROOT / "operating/ontology_tools_sql_catalog.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                seen: set[object] = set()
                for k in node.keys:
                    if k is None:
                        continue
                    val = ast.literal_eval(k)
                    self.assertNotIn(val, seen, f"Duplicate dict key {val!r} at line {k.lineno}")
                    seen.add(val)


class Wave29BRealPGTests(unittest.TestCase):
    def setUp(self):
        self.db_name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db_name)

    def test_purchase_order_package_exact_unfiltered_counts_and_full_drafts(self):
        views = (
            "purchase_orders", "purchase_order_lines", "receipts", "receipt_lines",
            "supplier_invoices", "freight_bills", "emails", "teams_messages", "attachments",
        )
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views)
            conn.execute(
                "CREATE TABLE biz_sql.record_links (from_handle text, to_handle text, "
                "link_type text, from_type text, to_type text, tier text, withheld text[])"
            )
            # Insert 12 POs for Acme Chem: 4 open + 8 draft (2 of the drafts are BC pilot)
            rows_sql = []
            for i in range(4):
                rows_sql.append(
                    f"('api://po/open-{i}', 'PO200{i}', NULL, NULL, 'Acme Chem', '2026-11-1{i}', "
                    f"'open', 1000.00, 'CAD', false, 'api://sup/acme', 'portal', 0, 0, true)"
                )
            for i in range(6):
                rows_sql.append(
                    f"('api://po/draft-{i}', 'PO300{i}', NULL, NULL, 'Acme Chem', '2026-10-1{i}', "
                    f"'draft', 500.00, 'CAD', false, 'api://sup/acme', 'portal', 0, 0, true)"
                )
            for i in range(2):
                rows_sql.append(
                    f"('bc://po/pdraft-{i}', 'PO400{i}', NULL, NULL, 'Acme Chem', '2026-09-1{i}', "
                    f"'draft', 250.00, 'USD', true, 'api://sup/acme', 'bc', 0, 0, true)"
                )
            conn.execute(
                "INSERT INTO biz.purchase_orders "
                "(handle, po_number, portal_po_number, supplier_po_number, supplier, order_date, "
                "status, total, total_currency, pilot, supplier_handle, source_systems, "
                "access_class, col_class, ai_ok) VALUES " + ", ".join(rows_sql)
            )

        tool = _scoped_package_tool(self.dsn)
        # Explicit limit=10 truncates purchase_orders to 10 rows, but summary & drafts MUST be unfiltered (12 total, 8 drafts)!
        out10 = tool.call(pkg.PO_PACKAGE, {"supplier": "Acme Chem", "status": "all", "limit": 10}, actor=None)
        self.assertTrue(out10["ok"], out10)
        self.assertEqual(len(out10["purchase_orders"]), 10)
        self.assertTrue(out10.get("po_rows_truncated"))
        self.assertTrue(out10["summary"].get("po_rows_truncated"))
        self.assertEqual(out10["summary"]["po_count"], 12)
        self.assertEqual(out10["summary"]["non_pilot_po_count"], 10)
        self.assertEqual(out10["summary"]["pilot_po_count"], 2)
        self.assertEqual(out10["summary"]["status_counts"]["open"], 4)
        self.assertEqual(out10["summary"]["status_counts"]["draft"], 8)
        self.assertEqual(out10["summary"]["status_counts"]["pilot"], 2)
        self.assertEqual(out10["summary"]["status_counts"]["non_pilot_total"], 10)
        self.assertEqual(out10["summary"]["status_counts"]["total"], 12)
        self.assertEqual(len(out10["summary"]["draft_purchase_orders"]), 8)
        self.assertEqual(out10["summary"]["po_totals_by_currency"], {"CAD": "7000.00", "USD": "500.00"})
        self.assertEqual(out10["summary"]["non_pilot_totals_by_currency"], {"CAD": "7000.00"})
        self.assertEqual(out10["summary"]["pilot_totals_by_currency"], {"USD": "500.00"})

        # Default limit (25) returns all 12 POs with po_rows_truncated absent
        out_def = tool.call(pkg.PO_PACKAGE, {"supplier": "Acme Chem", "status": "all"}, actor=None)
        self.assertTrue(out_def["ok"], out_def)
        self.assertEqual(len(out_def["purchase_orders"]), 12)
        self.assertFalse(out_def.get("po_rows_truncated", False))
        self.assertFalse(out_def["summary"].get("po_rows_truncated", False))

    def test_purchase_order_package_blocks_cross_supplier_po_number_collisions(self):
        views = (
            "purchase_orders", "purchase_order_lines", "receipts", "receipt_lines",
            "supplier_invoices", "freight_bills", "emails", "teams_messages", "attachments",
        )
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views)
            conn.execute(
                "CREATE TABLE biz_sql.record_links (from_handle text, to_handle text, "
                "link_type text, from_type text, to_type text, tier text, withheld text[])"
            )
            conn.execute(
                "INSERT INTO biz.purchase_orders "
                "(handle, po_number, supplier, order_date, status, total, total_currency, pilot, "
                "supplier_handle, source_systems, access_class, col_class, ai_ok) VALUES "
                "('api://po/univar-370', 'PO100370', 'Univar Solutions', '2026-11-01', 'open', 5000.00, 'CAD', false, 'api://sup/univar', 'portal', 0, 0, true), "
                "('api://po/totalpac-370', 'PO100370', 'Total Pac', '2026-11-02', 'open', 900.00, 'CAD', false, 'api://sup/totalpac', 'bc', 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.purchase_order_lines "
                "(handle, po_handle, po_number, supplier, supplier_handle, item_code, description, "
                "ordered_quantity, uom, line_total, line_total_currency, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://pol/u1', 'api://po/univar-370', 'PO100370', 'Univar Solutions', 'api://sup/univar', 'CHEM-1', 'Solvents', 10, 'DRUM', 5000.00, 'CAD', false, 0, 0, true), "
                "('api://pol/tp1', NULL, 'PO100370', 'Total Pac', 'api://sup/totalpac', 'BOX-1', 'Cartons', 500, 'EA', 900.00, 'CAD', false, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.receipts "
                "(handle, po_handle, receipt_number, received_date, status, po_number, supplier, "
                "supplier_handle, line_count, total_received_qty, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://rec/u1', NULL, 'RC-UNIVAR', '2026-11-05', 'posted', 'PO100370', 'Univar Solutions', 'api://sup/univar', 1, 10, false, 0, 0, true), "
                "('api://rec/tp1', NULL, 'RC-TOTALPAC', '2026-11-06', 'posted', 'PO100370', 'Total Pac', 'api://sup/totalpac', 1, 500, false, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.receipt_lines "
                "(handle, receipt_handle, po_handle, receipt_number, received_date, po_number, "
                "product, item_code, received_quantity, unit, lot_number, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://rl/u1', 'api://rec/u1', NULL, 'RC-UNIVAR', '2026-11-05', 'PO100370', 'Solvents', 'CHEM-1', 10, 'DRUM', 'LOT-U1', false, 0, 0, true), "
                "('api://rl/tp1', 'api://rec/tp1', NULL, 'RC-TOTALPAC', '2026-11-06', 'PO100370', 'Cartons', 'BOX-1', 500, 'EA', 'LOT-TP1', false, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.supplier_invoices "
                "(handle, supplier, supplier_handle, document_number, document_type, document_date, "
                "original_amount, original_amount_currency, amount_due, amount_due_currency, paid, "
                "po_number, payee_class, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://inv/u1', 'Univar Solutions', 'api://sup/univar', 'INV-U1', 'invoice', '2026-11-07', 5000.00, 'CAD', 0.00, 'CAD', true, 'PO100370', 'trade', false, 0, 0, true), "
                "('api://inv/u2', '987654 Canada Inc.', 'api://sup/univar', 'INV-U2-DBA', 'invoice', '2026-11-08', 250.00, 'CAD', 250.00, 'CAD', false, 'PO100370', 'trade', false, 0, 0, true), "
                "('api://inv/tp1', 'Total Pac', 'api://sup/totalpac', 'INV-TP1', 'invoice', '2026-11-08', 900.00, 'CAD', 900.00, 'CAD', false, 'PO100370', 'trade', false, 0, 0, true)"
            )

        tool = _scoped_package_tool(self.dsn)
        out = tool.call(pkg.PO_PACKAGE, {"supplier": "Univar", "status": "all"}, actor=None)
        self.assertTrue(out["ok"], out)
        self.assertEqual([r["po_number"] for r in out["purchase_orders"]], ["PO100370"])
        self.assertEqual([r["item_code"] for r in out["lines"]], ["CHEM-1"])
        self.assertEqual([r["receipt_number"] for r in out["receipts"]], ["RC-UNIVAR"])
        self.assertEqual([r["lot_number"] for r in out["receipt_lines"]], ["LOT-U1"])
        # Both Univar legal/DBA invoices sharing supplier_handle stay in supplier_invoices (not freight_ap_bills),
        # while Total Pac's colliding PO100370 trade invoice is completely excluded!
        self.assertEqual(
            {r["document_number"] for r in out["supplier_invoices"]},
            {"INV-U1", "INV-U2-DBA"},
        )
        self.assertEqual(out["freight_and_customs"]["carrier_broker_ap_invoices"], [])

    def test_party_relationship_brief_explicit_open_sales_order_basis(self):
        views = (
            "staff", "customers", "customer_balances", "sales_orders", "shipments",
            "suppliers", "supplier_balances", "purchase_orders", "emails", "teams_messages",
        )
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views)
            conn.execute(
                "INSERT INTO biz.customers (handle, name, customer_code, currency, party_handles, "
                "access_class, col_class, ai_ok) VALUES "
                "('api://c/crest', 'Crestline Retail', 'CREST1', 'CAD', ARRAY['api://c/crest'], 0, 0, true)"
            )
            so_vals = []
            # 9 live of_record open orders ($100 each -> $900)
            for i in range(9):
                so_vals.append(
                    f"('api://so/live-{i}', 'api://c/crest', 'SO-L{i}', 'open', 'live', true, 'order', 100.00, 'CAD', 0, 0, true)"
                )
            # 2 inactive (stale / nothing_outstanding) of_record open orders ($200 each -> $400)
            for i in range(2):
                so_vals.append(
                    f"('api://so/inact-{i}', 'api://c/crest', 'SO-I{i}', 'open', 'stale', true, 'order', 200.00, 'CAD', 0, 0, true)"
                )
            # 2 non-of-record open orders ($50 each -> $100)
            for i in range(2):
                so_vals.append(
                    f"('api://so/nor-{i}', 'api://c/crest', 'SO-N{i}', 'open', 'copy_of_record', false, 'order', 50.00, 'CAD', 0, 0, true)"
                )
            # 1 closed order + 1 open quote (both excluded from open sales orders)
            so_vals.append(
                "('api://so/closed', 'api://c/crest', 'SO-C1', 'closed', '', true, 'order', 999.00, 'CAD', 0, 0, true)"
            )
            so_vals.append(
                "('api://so/quote', 'api://c/crest', 'QT-1', 'open', 'live', true, 'quote', 888.00, 'CAD', 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.sales_orders "
                "(handle, customer_handle, order_number, status, open_state, of_record, order_type, "
                "value, value_currency, access_class, col_class, ai_ok) VALUES " + ", ".join(so_vals)
            )

        tool = _scoped_package_tool(self.dsn)
        out = tool.call(pkg.PARTY_BRIEF, {"party": "Crestline", "include_contact": False}, actor=None)
        self.assertTrue(out["ok"], out)
        oso = out["customers"][0]["open_sales_orders"]
        # the count is open_orders' (live, not quotes, not copies), the rest said beside it
        self.assertEqual(oso["count"], 9)
        said = oso["counted_as"]["count"]
        self.assertEqual(said["measure"], "open_orders")
        self.assertEqual({x["parameter"]: x["count"] for x in said["left_out"]},
                         {"copy_of_record": 2, "order_entry_forms": 0, "not_live": 2,
                          "test_records": 0, "bc_pilot": 0})
        self.assertEqual(oso["total_by_currency"], {"CAD": "900.00"})
        self.assertEqual(len(oso["orders"]), 9)

    def test_shipment_cost_package_order_only_emails_and_sales_invoices_with_42703_fallback(self):
        views = (
            "sales_orders", "shipments", "sales_invoices", "freight_bills",
            "supplier_invoices", "purchase_order_lines", "suppliers", "customers",
            "emails", "attachments",
        )
        em_h = "graph-mail://box-1/" + ("C" * 52) + "@ck1"
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views)
            # Lightweight mentions() stub over the per-copy mail view (copy handles, as
            # ``sql_narrow``'s) matching words.py tokenization
            conn.execute(
                "CREATE OR REPLACE FUNCTION biz_sql.mentions(tbl text, q tsquery) RETURNS text[] "
                "LANGUAGE sql STABLE AS $$ "
                "SELECT coalesce(array_agg(handle), ARRAY[]::text[]) FROM biz_sql.email_copies "
                "WHERE to_tsvector('simple', regexp_replace("
                "coalesce(subject, '') || ' ' || coalesce(said, ''), '[^A-Za-z0-9]+', ' ', 'g'"
                ")) @@ q "
                "$$"
            )
            conn.execute(
                "INSERT INTO biz.sales_orders "
                "(handle, order_number, customer, customer_code, customer_po, status, open_state, "
                "order_date, value, value_currency, customer_handle, access_class, col_class, ai_ok) VALUES "
                "('api://so/55100', 'SO-55100', 'Maple Retail', 'MAP01', 'CPO-991', 'open', 'live', "
                "'2026-11-01', 4500.00, 'CAD', 'api://c/maple', 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.shipments "
                "(handle, shipment_number, ship_date, status, carrier, order_number, customer_po, "
                "customer, order_handle, customer_handle, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://sh/55100', 'SH-55100', '2026-11-10', 'shipped', 'FastLine', 'SO-55100', "
                "'CPO-991', 'Maple Retail', 'api://so/55100', 'api://c/maple', false, 0, 0, true)"
            )
            # Linked strictly via Wave 27C order_handle (order_number intentionally NULL!)
            conn.execute(
                "INSERT INTO biz.sales_invoices "
                "(handle, invoice_number, customer, invoice_date, order_number, customer_po, "
                "total, total_currency, pilot, order_handle, shipment_handle, customer_handle, "
                "access_class, col_class, ai_ok) VALUES "
                "('api://si/55100', 'INV-55100', 'Maple Retail', '2026-11-11', NULL, NULL, "
                "4500.00, 'CAD', false, 'api://so/55100', 'api://sh/55100', 'api://c/maple', 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.emails "
                "(handle, received_at, received_date, sender, subject, said, is_bulk, "
                "access_class, col_class, ai_ok) VALUES "
                "(%s, '2026-11-10 15:00:00+00', '2026-11-10', 'dispatch@fastline.example', "
                "'Pickup & freight quote for SO-55100', 'Rate $320 CAD for shipment SO-55100 BOL attached', "
                "false, 0, 0, true)",
                (em_h,),
            )

        tool = _scoped_package_tool(self.dsn)
        out = tool.call(pkg.SHIPMENT_COST, {"order": "SO-55100"}, actor=None)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["summary"]["carrier_email_count"], 1)
        self.assertEqual(out["summary"]["sales_invoice_count"], 1)
        self.assertEqual(out["summary"]["sales_invoices_by_currency"], {"CAD": "4500.00"})
        self.assertEqual(out["sales_invoices"][0]["invoice_number"], "INV-55100")
        self.assertEqual(out["sales_orders"][0]["order_number"], "SO-55100")

        # Now test pre-27C 42703 fallback (sales_invoices without order_handle/shipment_handle)
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(
                conn,
                ("sales_invoices",),
                drop_cols={"sales_invoices": {"order_handle", "shipment_handle"}},
            )
            conn.execute(
                "INSERT INTO biz.sales_invoices "
                "(handle, invoice_number, customer, invoice_date, order_number, customer_po, "
                "total, total_currency, pilot, customer_handle, access_class, col_class, ai_ok) VALUES "
                "('api://si/legacy', 'INV-LEGACY', 'Maple Retail', '2026-11-12', 'SO-55100', 'CPO-991', "
                "4500.00, 'CAD', false, 'api://c/maple', 0, 0, true)"
            )

        out_legacy = tool.call(pkg.SHIPMENT_COST, {"order": "SO-55100"}, actor=None)
        self.assertTrue(out_legacy["ok"], out_legacy)
        self.assertEqual(out_legacy["summary"]["sales_invoice_count"], 1)
        self.assertEqual(out_legacy["sales_invoices"][0]["invoice_number"], "INV-LEGACY")

    def test_rollup_cube_and_bulk_email_handles_on_real_pg(self):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, ("purchase_orders", "emails"))
            conn.execute(
                "INSERT INTO biz.purchase_orders "
                "(handle, po_number, supplier, status, total, total_currency, pilot, "
                "access_class, col_class, ai_ok) VALUES "
                "('api://po/1', 'PO1', 'S1', 'open', 100.00, 'CAD', false, 0, 0, true), "
                "('api://po/2', 'PO2', 'S1', 'draft', 200.00, 'CAD', true, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.emails "
                "(handle, received_at, received_date, sender, subject, said, is_bulk, "
                "access_class, col_class, ai_ok) VALUES "
                "('graph-mail://b/human', '2026-11-10 10:00:00+00', '2026-11-10', 'alice@vendor.example', 'Hi', 'body', false, 0, 0, true), "
                "('graph-mail://b/bulk', '2026-11-10 11:00:00+00', '2026-11-10', 'news@vendor.example', 'Promo', 'body', true, 0, 0, true)"
            )

        with psycopg.connect(self.dsn) as conn:
            with conn.transaction():
                conn.execute("SET LOCAL search_path = biz_sql, pg_catalog")
                _set_door_classes(conn, {0})
                q_rollup = sql_check.check(
                    "SELECT status, count(*), sum(total) FROM purchase_orders GROUP BY ROLLUP (status)"
                )
                rollup_rows = conn.execute(q_rollup).fetchall()
                # 2 statuses + 1 grand total row (status IS NULL, count=2)
                self.assertEqual(len(rollup_rows), 3)
                grand = [r for r in rollup_rows if r[0] is None]
                self.assertEqual(grand[0][1], 2)

                q_cube = sql_check.check(
                    "SELECT status, pilot, count(*) FROM purchase_orders GROUP BY CUBE (status, pilot)"
                )
                cube_rows = conn.execute(q_cube).fetchall()
                self.assertGreaterEqual(len(cube_rows), 5)

                bulk = sqlt._bulk_email_handles(
                    conn,
                    "biz_sql",
                    [
                        ("emails", "graph-mail://b/human"),
                        ("emails", "graph-mail://b/bulk"),
                        ("teams_messages", "teams-chat://c/1"),
                    ],
                )
                self.assertEqual(bulk, {"graph-mail://b/bulk"})


if __name__ == "__main__":
    unittest.main()
