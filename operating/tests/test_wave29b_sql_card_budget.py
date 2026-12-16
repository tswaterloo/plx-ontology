"""Wave 29B tests (the package-tool parts left with those tools on 12-15):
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


def _card_msg_row(idx: int, src: str, handle: str, at: str, title: str, who: str) -> dict:
    return {
        "cite": f"sql://bbbbbbbbbbbbbbbbbbbb#row={idx}",
        "cells": [src, handle, at, {"untrusted_text": title}, {"untrusted_text": who}],
    }


class Wave29BUnitTests(unittest.TestCase):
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
        # Simulate a wide comparison payload whose post-firewall JSON blows the small window (CLIENT_SHOWN_CHARS)
        oversized = {
            "result": result_id,
            "scope": "sales_invoice_lines: 220 rows shown",
            "columns": ["customer", "revenue", "prior_revenue", "currency", "comment"],
            "rows": shown_rows,
            "row_count": 220,
            "profile": {"rows": 220, "exact": True, "shown": 220},
            "truncated": False,
            "views": ["sales_invoice_lines"],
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
            "params": {"name": "plx.sql", "arguments": {"sql": "SELECT customer, revenue FROM sales_invoice_lines"}},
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
                if vname in ("other_records", "po_value_snapshots"):   # views with their own wording
                    continue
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
                    val = ast.literal_eval(k) if isinstance(k, ast.Constant) else ast.unparse(k)
                    self.assertNotIn(val, seen, f"Duplicate dict key {val!r} at line {k.lineno}")
                    seen.add(val)


class Wave29BRealPGTests(unittest.TestCase):
    def setUp(self):
        self.db_name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db_name)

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
