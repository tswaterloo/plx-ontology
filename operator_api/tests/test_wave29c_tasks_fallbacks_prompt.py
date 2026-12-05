"""Wave 29C regression tests:
1. ``plx.production`` fast SQL-aggregate summary fallback, ``section='inbound'`` <15KB
   non-duplicated payload + capped ``receipts_7d``, ``plx.po_lifecycle`` partial-receipt
   ``past_eta`` fix, and persistent MCP subprocess reuse in ``_LiveSqlSession``.
2. Entra directory binding on ``operator_api`` ``people_guard()`` / ``_instruct_guard()`` /
   ``Memory.for_backend()`` (fail-closed preserved), group-readable SharePoint blob modes
   (``0o750``/``0o640``), ``PermissionError`` warning in ``_read_sp_blob``, and read-only
   ``doc_read_tool`` ``egress_withheld`` message ("so it is not opened here").
3. Scheduled calendar reminders excluded from ``memory.asked_to_keep()`` and suppressed in
   ``simple_ask.told_stated()`` when calendar ``plx.prepare_write`` succeeded.
4. Primary vs secondary/caveat entity anchoring in ``Active Thread State``.
5. 4 high-impact prompt discipline rules in ``simple_ask.system_prompt()`` strictly <= 23,800 chars.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from integrations import capture_sharepoint as cs
from integrations import people_exclusion as pe
from operating import ontology_tools_sql as sqlt
from operator_api import ask_evidence as ae
from operator_api import ask_inspect as ai
from operator_api import backend_warm as bw
from operator_api import doc_read_tool as drt
from operator_api import feedback as fb
from operator_api import instruct_api as ia
from operator_api import memory as mem
from operator_api import prepared_area as pa
from operator_api import record_state_tools as rst
from operator_api import simple_ask as sa


EXCLUDED_OID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
STAFF_OID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def _reader(email: str = "ana@petra.example", name: str = "Ana") -> SimpleNamespace:
    return SimpleNamespace(
        key=f"staff:{email}",
        email=email,
        display_name=name,
        session=SimpleNamespace(
            email=email,
            display_name=name,
            principals=[f"mail:{STAFF_OID}"],
            identities=[email],
            subject_oid=STAFF_OID,
            view_as=False,
        ),
    )


def _seed_mail_capture_directory(state_dir: Path) -> None:
    """Create a minimal valid ``<state_dir>/mail-capture/capture.db`` with fresh Entra
    mailboxes and tenant_listing rows (read by ``people_exclusion.with_directory``)."""
    mc = state_dir / "mail-capture"
    mc.mkdir(parents=True, exist_ok=True)
    db_path = mc / "capture.db"
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db = sqlite3.connect(db_path)
    try:
        db.execute(
            "CREATE TABLE mailboxes (mailbox_id TEXT, upn TEXT, identities TEXT, identity_checked_at TEXT)"
        )
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("CREATE TABLE tenant_listing (address TEXT, object_id TEXT, kind TEXT)")
        db.execute(
            "INSERT INTO mailboxes VALUES (?, ?, ?, ?)",
            (STAFF_OID, "ana@petra.example", json.dumps(["ana@petra.example"]), now_iso),
        )
        db.execute(
            "INSERT INTO mailboxes VALUES (?, ?, ?, ?)",
            (EXCLUDED_OID, "exec@petra.example", json.dumps(["exec@petra.example"]), now_iso),
        )
        db.execute("INSERT INTO meta VALUES ('tenant_listing_at', ?)", (now_iso,))
        db.execute(
            "INSERT INTO tenant_listing VALUES (?, ?, ?)",
            ("ana@petra.example", STAFF_OID, "user"),
        )
        db.commit()
    finally:
        db.close()


class _ColdDoors:
    def get(self, _who):
        return None

    def decide_now(self, _who):
        return None


class Fix1RecordStateToolsTests(unittest.TestCase):
    def test_production_summary_fallback_uses_lightweight_sql_aggregates_and_limit_10(self) -> None:
        seen_sql: list[str] = []

        def fake_sql(_reader, sql: str):
            seen_sql.append(sql)
            low = sql.lower()
            if "from batches" in low and "count(*)" in low:
                return [{
                    "released_total": 42,
                    "released_7d": {"untrusted_text": "8", "origin": {}},
                    "released_30d": "19",
                    "made_7d": 11,
                    "holds_total": 5,
                    "holds_active": 3,
                    "holds_holding": 2,
                    "open_batches": 14,
                    "bulk_behind": 2,
                    "bulk_this_week": 6,
                    "bulk_next_week": 4,
                }]
            if "from batches" in low:
                return [
                    {
                        "batch_code": f"B-{i:03d}",
                        "product": f"Formula {i}",
                        "status": "realized",
                        "quality_status": "Released",
                        "realized_date": "2026-12-01",
                        "released_date": "2026-12-02",
                        "handle": f"api://portal.batch/{i}@v1",
                    }
                    for i in range(15)
                ]
            if "from assembly_orders" in low:
                return [{"fill_behind": 1, "fill_this_week": 5, "fill_next_week": 3}]
            if "from sales_orders" in low:
                return [{"undated": 7, "late": 9, "late_active": 4, "due_soon": 6}]
            if "from purchase_orders" in low:
                return [{"open_pos": 88, "late_pos": 12}]
            if "from receipts" in low:
                return [{"receipts_7d": 31}]
            return []

        backend = SimpleNamespace(doors=_ColdDoors(), state_sql_query=fake_sql)
        got = rst.production(backend, _reader(), {"section": "summary"})
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["source"], "live_sql_fallback")
        # Never fetches 500-row dumps during summary fallback!
        self.assertFalse(any("limit 500" in s.lower() for s in seen_sql), seen_sql)
        self.assertTrue(any("limit 10" in s.lower() for s in seen_sql), seen_sql)
        # MAJOR-4: sales_orders filter uses status='open' AND open_state='live' (never open_state='open'!)
        so_queries = [s.lower() for s in seen_sql if "from sales_orders" in s.lower()]
        self.assertTrue(so_queries)
        for q in so_queries:
            self.assertIn("lower(coalesce(status, '')) = 'open'", q)
            self.assertIn("lower(coalesce(open_state, 'live')) = 'live'", q)
            self.assertNotIn("coalesce(open_state, status, '')", q)
        self.assertEqual(got["runs"]["behind"], 3)
        self.assertEqual(got["runs"]["this_week"], 11)
        self.assertEqual(got["runs"]["next_week"], 7)
        self.assertEqual(got["runs"]["total"], 21)
        self.assertEqual(got["runs"]["batches_released_7d"], 8)
        self.assertEqual(got["runs"]["batches_released_total"], 42)
        self.assertEqual(got["qc_holds"], {
            "active_now": 3,
            "stale_historical": 2,
            "active": 3,
            "total_including_stale": 5,
            "total": 5,
            "holding_orders_or_runs": 2,
            "note": "3 active now (2 older/stale)",
        })
        self.assertEqual(got["qc_released"]["total"], 42)
        self.assertEqual(len(got["qc_released"]["recent"]), 10)
        self.assertEqual(got["orders_at_risk"], {"late": 9, "due_soon": 6, "undated": 7})
        self.assertEqual(got["inbound"], {"open_pos": 88, "late_pos": 12, "receipts_7d": 31})
        self.assertEqual(got["blockers"], {"total": 7})  # 3 active holds + 4 active late orders

    def test_production_inbound_no_items_duplication_capped_receipts_and_under_15kb(self) -> None:
        @dataclass
        class _PO:
            po_number: str
            supplier: str
            order_date: str
            expected_date: str
            expected_basis: str
            late: bool
            value: float
            currency: str
            purchaser: str
            handle: str

        @dataclass
        class _Rec:
            receipt_number: str
            po_number: str
            supplier: str
            received_date: str
            qty: int
            handle: str

        @dataclass
        class _Inbound:
            open_pos: int
            late_pos: int
            pos: list[_PO]
            receipts: list[_Rec]

        @dataclass
        class _Ov:
            as_of: date
            inbound: _Inbound
            runs: list
            qc_holds: list
            blockers: list
            stale_blockers: list
            run_summary: None = None
            blocker_summary: None = None
            data_notes: tuple = ()

        pos = [
            _PO(
                po_number=f"PO{10000 + i}",
                supplier=f"Supplier Corporation Limited {i}",
                order_date="2026-10-01",
                expected_date="2026-11-15",
                expected_basis="promised",
                late=True,
                value=12345.67,
                currency="CAD",
                purchaser="Ana",
                handle=f"api://portal.po/{10000 + i}@v1",
            )
            for i in range(150)
        ]
        receipts = [
            _Rec(
                receipt_number=f"RCP-{i:04d}",
                po_number=f"PO{10000 + i}",
                supplier=f"Supplier Corporation Limited {i}",
                received_date="2026-12-02",
                qty=100,
                handle=f"bc://receipt/{i}@v1",
            )
            for i in range(60)
        ]
        ov = _Ov(
            as_of=date(2026, 12, 4),
            inbound=_Inbound(open_pos=150, late_pos=150, pos=pos, receipts=receipts),
            runs=[],
            qc_holds=[],
            blockers=[],
            stale_blockers=[],
        )
        backend = SimpleNamespace(schedule_overview=lambda _who: ov)
        with mock.patch("operator_api.schedule_routes._orders_for_page", return_value=[]):
            got = rst.production(backend, _reader(), {"section": "inbound"})
        self.assertTrue(got["ok"])
        self.assertNotIn("items", got)  # no duplication alongside rows!
        self.assertEqual(got["columns"], list(rst.INBOUND_COLUMNS))
        self.assertGreater(len(got["rows"]), 0)
        self.assertEqual(got["row_count"], 150)
        self.assertIsNotNone(got["next_offset"])
        self.assertEqual(got["receipts_7d_total"], 60)
        self.assertEqual(len(got["receipts_7d"]), rst.INBOUND_RECEIPTS_LIMIT)
        payload_bytes = len(json.dumps(got, default=str).encode("utf-8"))
        self.assertLess(payload_bytes, 15_000, f"inbound payload too large: {payload_bytes} bytes")

        # SQL fallback path for inbound: also skips batches, omits items, caps receipts_7d, < 15KB
        seen_sql: list[str] = []

        def fake_inbound_sql(_r, sql: str):
            seen_sql.append(sql)
            low = sql.lower()
            if "from purchase_orders" in low:
                return [
                    {
                        "po_number": f"PO{20000 + i}",
                        "supplier": f"Fallback Vendor {i}",
                        "order_date": "2026-10-01",
                        "requested_date": "2026-11-01",
                        "promised_date": None,
                        "total": 5000.0,
                        "total_currency": "USD",
                        "purchaser": "Ana",
                        "days_late": 33,
                        "handle": f"api://portal.po/{20000 + i}@v1",
                    }
                    for i in range(120)
                ]
            if "from receipts" in low and "count(*)" in low:
                return [{"n": 55}]
            if "from receipts" in low:
                return [
                    {
                        "receipt_number": f"R-{i}",
                        "po_number": f"PO{20000 + i}",
                        "supplier": f"Fallback Vendor {i}",
                        "received_date": "2026-12-03",
                        "total_received_qty": 50,
                        "handle": f"bc://receipt/{i}@v1",
                    }
                    for i in range(25)
                ]
            return []

        fb_backend = SimpleNamespace(doors=_ColdDoors(), state_sql_query=fake_inbound_sql)
        fb_got = rst.production(fb_backend, _reader(), {"section": "inbound"})
        self.assertTrue(fb_got["ok"])
        self.assertFalse(any("from batches" in s.lower() for s in seen_sql))
        self.assertNotIn("items", fb_got)
        self.assertEqual(fb_got["receipts_7d_total"], 55)
        self.assertEqual(len(fb_got["receipts_7d"]), 25)
        fb_bytes = len(json.dumps(fb_got, default=str).encode("utf-8"))
        self.assertLess(fb_bytes, 15_000, f"fallback inbound payload too large: {fb_bytes} bytes")

    def test_po_lifecycle_fallback_flags_past_eta_even_with_partial_receipts(self) -> None:
        def fake_sql(_r, sql: str):
            low = sql.lower()
            if "from purchase_orders" in low:
                return [
                    # 142-day-late open PO WITH partial receipts (p34 regression!)
                    {
                        "po_number": "PO9901",
                        "supplier_po_number": "9901",
                        "supplier": "Late Supplier Co",
                        "status": "open",
                        "order_date": "2026-06-01",
                        "requested_date": "2026-07-15",
                        "promised_date": None,
                        "days_late": 142,
                        "verdict": "late",
                        "purchaser": "Ana",
                        "source_systems": "portal, bc",
                        "handle": "api://portal.po/9901@v1",
                    },
                    # Open PO with partial receipt where only eta_d < today (no verdict/days_late)
                    {
                        "po_number": "PO9902",
                        "supplier_po_number": "9902",
                        "supplier": "Partial Co",
                        "status": "open",
                        "order_date": "2026-08-01",
                        "requested_date": "2026-09-01",
                        "promised_date": None,
                        "days_late": None,
                        "verdict": None,
                        "purchaser": "Ana",
                        "source_systems": "portal",
                        "handle": "api://portal.po/9902@v1",
                    },
                    # Future on-time open PO -> NOT past_eta
                    {
                        "po_number": "PO9903",
                        "supplier_po_number": "9903",
                        "supplier": "OnTime Co",
                        "status": "open",
                        "order_date": "2026-12-01",
                        "requested_date": "2027-01-15",
                        "promised_date": None,
                        "days_late": -10,
                        "verdict": "on_time",
                        "purchaser": "Ana",
                        "source_systems": "portal",
                        "handle": "api://portal.po/9903@v1",
                    },
                ]
            if "from receipts" in low:
                return [
                    {
                        "po_number": "PO9901",
                        "po_handle": "api://portal.po/9901@v1",
                        "receipt_number": "RCP-PART-1",
                        "received_date": "2026-08-10",
                        "status": "posted",
                        "total_received_qty": 25,
                        "handle": "bc://receipt/part1@v1",
                    },
                    {
                        "po_number": "PO9902",
                        "po_handle": "api://portal.po/9902@v1",
                        "receipt_number": "RCP-PART-2",
                        "received_date": "2026-09-05",
                        "status": "posted",
                        "total_received_qty": 10,
                        "handle": "bc://receipt/part2@v1",
                    },
                ]
            return []

        backend = SimpleNamespace(doors=_ColdDoors(), state_sql_query=fake_sql)
        got = rst.po_lifecycle(backend, _reader(), {"scope": "all"})
        self.assertTrue(got["ok"])
        self.assertEqual(got["counts"]["past_eta"], 2)
        by_po = {p["po_number"]: p for p in got["pos"]}
        self.assertIn("past_eta", by_po["PO9901"]["waiting_on"])
        self.assertIn("past_eta", by_po["PO9902"]["waiting_on"])
        self.assertNotIn("past_eta", by_po["PO9903"]["waiting_on"])

    def test_major4_orders_at_risk_sql_and_major6_status_reason_and_false_string(self) -> None:
        # MAJOR-4: orders_at_risk SQL fallback also uses status='open' AND open_state='live'
        seen_so: list[str] = []

        def fake_so(_r, sql: str):
            seen_so.append(sql)
            return []

        rst.production(SimpleNamespace(doors=_ColdDoors(), state_sql_query=fake_so), _reader(),
                       {"section": "orders_at_risk"})
        self.assertEqual(len(seen_so), 1)
        self.assertIn("lower(coalesce(status, '')) = 'open'", seen_so[0].lower())
        self.assertIn("lower(coalesce(open_state, 'live')) = 'live'", seen_so[0].lower())

        # MAJOR-6: _build_po_query selects status_reason, and string "false" for fully_received
        # does NOT suppress past_eta while status_reason="received_in_full" DOES!
        seen_po: list[str] = []

        def fake_po(_r, sql: str):
            seen_po.append(sql)
            if "from purchase_orders" in sql.lower():
                return [
                    {
                        "po_number": "PO8801",
                        "supplier": "Alpha",
                        "status": "open",
                        "status_reason": "",
                        "fully_received": "false",
                        "order_date": "2026-08-01",
                        "requested_date": "2026-09-01",
                        "promised_date": None,
                        "days_late": None,
                        "verdict": None,
                        "purchaser": "Ana",
                        "handle": "api://portal.po/8801@v1",
                    },
                    {
                        "po_number": "PO8802",
                        "supplier": "Beta",
                        "status": "open",
                        "status_reason": "received_in_full",
                        "order_date": "2026-08-01",
                        "requested_date": "2026-09-01",
                        "promised_date": None,
                        "days_late": None,
                        "verdict": None,
                        "purchaser": "Ana",
                        "handle": "api://portal.po/8802@v1",
                    },
                ]
            return []

        got = rst.po_lifecycle(SimpleNamespace(doors=_ColdDoors(), state_sql_query=fake_po),
                               _reader(), {"scope": "all"})
        self.assertIn("status_reason", seen_po[0].lower())
        by_po = {p["po_number"]: p for p in got["pos"]}
        self.assertIn("past_eta", by_po["PO8801"]["waiting_on"])
        self.assertNotIn("past_eta", by_po["PO8802"]["waiting_on"])

    def test_major5_ask_inspect_and_ask_evidence_handle_inbound_rows_without_items(self) -> None:
        inbound_result = {
            "ok": True,
            "as_of": "2026-12-04",
            "section": "inbound",
            "counts": {"open_pos": 1, "late_pos": 1},
            "columns": list(rst.INBOUND_COLUMNS),
            "rows": [{
                "cells": ["PO100873", "Croda", "2026-10-01", "2026-11-01", "promised", True, 5000.0, "CAD", "Ana"],
                "cite": "api://portal.po/100873@v1",
            }],
            "receipts_7d_total": 1,
            "receipts_7d": [{
                "receipt_number": "RCP-77",
                "po_number": "PO100873",
                "supplier": "Croda",
                "received_date": "2026-12-02",
                "handle": "bc://receipt/77@v1",
            }],
            "row_count": 1,
        }
        ev = {
            "type": "tool_call",
            "name": "plx.production",
            "arguments": {"section": "inbound"},
            "result": json.dumps(inbound_result),
        }
        self.assertTrue(ai._package_has_results("plx.production", inbound_result))
        self.assertTrue(ai.package_grounded([ev]))
        extracted = ae.evidence_items([ev], answer_text="PO100873 from Croda and receipt RCP-77.")
        handles = {e.get("handle") for e in extracted}
        self.assertIn("api://portal.po/100873@v1", handles)
        self.assertIn("bc://receipt/77@v1", handles)

    def test_live_sql_session_reuses_single_mcp_subprocess_across_queries(self) -> None:
        from operating.agent_session import ReaderHost

        class _FakePipe:
            def __init__(self, rfd: int, wfd: int) -> None:
                self._rfd = rfd
                self._wfd = wfd

            def fileno(self) -> int:
                return self._rfd

            def write(self, data: bytes) -> int:
                req = json.loads(data.decode("utf-8"))
                rid = req.get("id")
                if rid is not None:
                    if req.get("method") == "initialize":
                        resp = {"jsonrpc": "2.0", "id": rid, "result": {"capabilities": {}}}
                    else:
                        resp = {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "structuredContent": {
                                    "columns": ["n"],
                                    "rows": [{"cells": [rid], "cite": "c0"}],
                                }
                            },
                        }
                    os.write(self._wfd, (json.dumps(resp) + "\n").encode("utf-8"))
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.closed = True

        rfd, wfd = os.pipe()
        self.addCleanup(lambda: (os.close(rfd), os.close(wfd)))
        pipe = _FakePipe(rfd, wfd)
        pipe.closed = False
        fake_proc = SimpleNamespace(
            stdin=pipe,
            stdout=pipe,
            poll=lambda: None,
            pid=999999,
            kill=lambda: None,
            wait=lambda timeout=None: 0,
        )
        host = ReaderHost(
            Path("/tmp"),
            Path("/tmp/cfg.json"),
            {"uid": "u", "email": "ana@petra.example", "entraTenantId": "t", "entraObjectId": STAFF_OID},
            "sec",
            tenant="plx",
        )
        host.mcp_server = lambda: {"command": "python3", "args": [], "cwd": "/tmp", "env": {}}  # type: ignore[method-assign]
        asker = SimpleNamespace(serves=lambda _s: True, _host_for=lambda _s: host)
        backend = SimpleNamespace(agent_ask=asker)

        with mock.patch("subprocess.Popen", return_value=fake_proc) as popen_mock, \
                mock.patch("operating.agent_session._kill_group") as kill_mock:
            with rst._LiveSqlSession(backend, _reader()) as sess:
                r1 = sess.query("SELECT 1")
                r2 = sess.query("SELECT 2")
                r3 = sess.query("SELECT 3")
        self.assertEqual(popen_mock.call_count, 1)  # ONE subprocess for all 3 queries!
        self.assertEqual(kill_mock.call_count, 1)
        self.assertTrue(pipe.closed)  # MINOR-7: stdin/stdout closed explicitly in _close_proc
        self.assertEqual([r1[0]["n"], r2[0]["n"], r3[0]["n"]], [1, 2, 3])


class Fix2DirectoryBindingBlobModesAndReadMsgTests(unittest.TestCase):
    def test_people_guard_binds_entra_directory_and_preserves_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            _seed_mail_capture_directory(state_dir)
            unbound = pe.PeopleExclusion([EXCLUDED_OID])
            self.assertEqual(unbound.known_domains(), frozenset())

            # Backend with state_dir binds Entra directory onto default people_guard()
            b = bw.WarmMixin(lambda _r: None, data_label="test", state_dir=state_dir)
            with mock.patch.object(bw, "_people_exclusion", return_value=unbound):
                bound = b.people_guard()
            self.assertIn("petra.example", bound.known_domains())
            # External supplier email in a PDF is allowed (not falsely withheld!)
            self.assertIsNone(pa.DocumentEditMixin._pw_withheld("Invoice from orders@supplier.example", bound))
            # Excluded colleague email & OID are STILL withheld (fail closed!)
            self.assertIsNotNone(pa.DocumentEditMixin._pw_withheld("Contact exec@petra.example", bound))
            self.assertIsNotNone(pa.DocumentEditMixin._pw_withheld(f"Owner {EXCLUDED_OID}", bound))
            # Unknown internal tenant address is STILL withheld (fail closed!)
            self.assertIsNotNone(pa.DocumentEditMixin._pw_withheld("Unknown mystery@petra.example", bound))
            # Cleared colleague in directory is allowed!
            self.assertIsNone(pa.DocumentEditMixin._pw_withheld("Prepared by ana@petra.example", bound))

            # _instruct_guard also binds directory when people_guard returns an unbound guard
            class _InstructHost(ia.InstructMixin):
                pass

            ih = _InstructHost()
            ih.state_dir = state_dir
            ih.people_guard = lambda: pe.PeopleExclusion([EXCLUDED_OID])
            ig = ih._instruct_guard()
            self.assertIsNotNone(ig)
            self.assertIn("petra.example", ig.known_domains())

            # Fail closed when NO mail-capture directory exists!
            with tempfile.TemporaryDirectory() as empty_td:
                empty_b = bw.WarmMixin(lambda _r: None, data_label="test", state_dir=Path(empty_td))
                with mock.patch.object(bw, "_people_exclusion", return_value=pe.PeopleExclusion([EXCLUDED_OID])):
                    still_unbound = empty_b.people_guard()
                self.assertEqual(still_unbound.known_domains(), frozenset())
                self.assertIsNotNone(
                    pa.DocumentEditMixin._pw_withheld("Invoice from orders@supplier.example", still_unbound)
                )

    def test_memory_for_backend_wires_backends_people_guard(self) -> None:
        sentinel = pe.PeopleExclusion([EXCLUDED_OID])
        fake_backend = SimpleNamespace(pg_dsn="postgresql://unused", people_guard=lambda: sentinel)
        with mock.patch.object(mem.Memory, "for_dsn", side_effect=lambda dsn, **opts: SimpleNamespace(
            dsn=dsn, opts=opts, names=lambda: None
        )) as for_dsn:
            got = mem.Memory.for_backend(fake_backend)
        self.assertIsNotNone(got)
        self.assertIn("guard", got.opts)
        self.assertIs(got.opts["guard"](), sentinel)
        self.assertEqual(for_dsn.call_count, 1)

    def test_sharepoint_blob_dirs_and_files_are_group_readable_and_permission_error_logs_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            store = cs.SharePointCaptureStore(state_dir)
            try:
                digest = store.put_blob(b"hello sharepoint pdf bytes", kind="content")
                self.assertEqual((store.root / "blobs").stat().st_mode & 0o777, 0o750)
                self.assertEqual(store.blobs.stat().st_mode & 0o777, 0o750)
                hex_dir = store.blobs / digest[:2]
                self.assertEqual(hex_dir.stat().st_mode & 0o777, 0o750)
                blob_file = hex_dir / digest
                self.assertEqual(blob_file.stat().st_mode & 0o777, 0o640)
                # DB file stays private 0o600 outside setgid
                self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)

                # put_blob_file also sets 0o750 / 0o640
                src = state_dir / "streamed.tmp"
                data2 = b"streamed workbook bytes"
                src.write_bytes(data2)
                d2 = hashlib.sha256(data2).hexdigest()
                store.put_blob_file(src, d2, len(data2), kind="content")
                self.assertEqual((store.blobs / d2[:2]).stat().st_mode & 0o777, 0o750)
                self.assertEqual((store.blobs / d2[:2] / d2).stat().st_mode & 0o777, 0o640)

                # _compress sets 0o640 on .z file
                self.assertTrue(store._compress(d2))
                self.assertEqual((store.blobs / d2[:2] / f"{d2}.z").stat().st_mode & 0o777, 0o640)

                # MAJOR-3: stream_to_disk download path keeps self.store.blobs at 0o750 (never resets to 0o700!)
                cap = cs.SharePointCapture.__new__(cs.SharePointCapture)
                cap.store = store
                cap.actor = "capture"
                cap.read_content = True
                cap.max_content_bytes = 10_000_000
                cap._throttled = lambda fn: fn()
                cap._run_spent = lambda: False
                cap._downloaded = lambda: None

                rec = {"id": "it1", "name": "spec.pdf", "size": 22}

                def fake_get_content(_actor, _item_id, *, max_bytes=None, may_retry=None,
                                     from_listing=None, dest_path=None, headroom=None):
                    assert dest_path is not None
                    payload = b"streamed via dest_path"
                    dest_path.write_bytes(payload)
                    return {
                        "content_status": "read",
                        "content_path": dest_path,
                        "content_sha256": hashlib.sha256(payload).hexdigest(),
                        "content_bytes": len(payload),
                        "record": rec,
                    }

                reader = SimpleNamespace(get_content=fake_get_content)
                counts = cs.Counter()
                cols, _rec, _stored = cap._bytes(reader, rec, counts, listed=True)
                self.assertEqual(cols["content_status"], cs.CAPTURED)
                self.assertEqual(store.blobs.stat().st_mode & 0o777, 0o750)
                streamed_digest = cols["content_sha256"]
                self.assertEqual((store.blobs / streamed_digest[:2]).stat().st_mode & 0o777, 0o750)
                self.assertEqual((store.blobs / streamed_digest[:2] / streamed_digest).stat().st_mode & 0o777, 0o640)
            finally:
                store.close()

            # _read_sp_blob logs a warning on PermissionError instead of silently swallowing it
            fake_store = SimpleNamespace(
                blobs=state_dir / "sharepoint-capture" / "blobs" / "sha256",
                blob=mock.Mock(side_effect=PermissionError("Permission denied")),
            )
            with self.assertLogs("operator_api.prepared_area", level="WARNING") as cm, \
                    mock.patch.dict(os.environ, {"PLX_SHAREPOINT_OFFLOAD_BLOBS": ""}):
                got = pa.DocumentEditMixin._read_sp_blob(fake_store, digest)
            self.assertIsNone(got)
            self.assertTrue(any("permission denied" in line.lower() for line in cm.output), cm.output)

    def test_doc_read_tool_egress_withheld_says_opened_not_edited(self) -> None:
        raw = ("That document names a person whose data the assistant may not read, "
               "so it is not edited here: edit it in SharePoint.")
        err = drt._egress_withheld_error(raw)
        self.assertEqual(err["error"]["code"], "egress_withheld")
        self.assertIn("so it is not opened here.", err["error"]["message"])
        self.assertNotIn("edited here", err["error"]["message"])

        unavail = "Documents can't be edited right now; nothing was changed. Try again in a few minutes."
        err2 = drt._egress_withheld_error(unavail)
        self.assertIn("can't be opened right now", err2["error"]["message"])
        self.assertNotIn("edited", err2["error"]["message"])


class Fix3CalendarReminderMemoryTests(unittest.TestCase):
    def test_scheduled_calendar_reminders_not_hijacked_as_memory_commitments(self) -> None:
        # Time-bound scheduled reminders -> None (handled by calendar event_create)
        for q in (
            "Remind me Monday at 9am to check PO 5950",
            "Remind me on Monday to call Croda",
            "Remind me tomorrow at 2:30pm to send the quote",
            "Remind me next week to review Q4 margins",
            "Remind me on 2026-12-08 to renew the permit",
            "Remind me at 3pm to call Ana",
            "Remind me to chase Croda on Friday at 9am",
            "Remind me to chase Croda on Dec 10",
            "Remind me to chase Croda on my calendar for Friday",
        ):
            self.assertIsNone(mem.asked_to_keep(q), q)

        # Standing commitments & instructions remain unchanged (including MINOR-8 non-calendar phrases!)
        self.assertEqual(mem.asked_to_keep("Remind me to chase Croda on Friday."), "commitment")
        self.assertEqual(mem.asked_to_keep("Don't let me forget to review supplier terms."), "commitment")
        self.assertEqual(mem.asked_to_keep("Don't let me forget to review the production schedule."), "commitment")
        self.assertEqual(mem.asked_to_keep("Remind me on every invoice to check freight charges."), "commitment")
        self.assertEqual(mem.asked_to_keep("Remember that Croda is PO100109."), "instruction")

    def test_told_stated_suppresses_not_saved_when_calendar_prepare_write_succeeded(self) -> None:
        kept = mem.Stated("commitment", item=None, why="unavailable")
        cal_event = {
            "type": "tool_call",
            "name": "mcp__plx__plx_prepare_write",
            "arguments": {
                "system": "calendar",
                "operation": "event_create",
                "payload": {"subject": "Check PO 5950", "start": "2026-12-07T09:00:00"},
            },
            "result": json.dumps({"ok": True, "prepared_id": "pw_cal_001"}),
        }
        ans = "I prepared a calendar reminder for Monday 7 Dec 2026 at 9:00 AM ET to check PO 5950."
        self.assertEqual(sa.told_stated(ans, kept, events=[cal_event]), ans)

        # MINOR-9: refused/error calendar write does NOT suppress NOT_SAVED even with prepared_id!
        refused_cal = {
            **cal_event,
            "result": json.dumps({"prepared_id": "pw_cal_bad", "refused": ["not allowed"]}),
        }
        self.assertIn("I couldn't save that to your memory", sa.told_stated(ans, kept, events=[refused_cal]))

        # Without a successful calendar write, NOT_SAVED still applies (fail closed!)
        without_cal = sa.told_stated(ans, kept, events=[])
        self.assertIn("I couldn't save that to your memory", without_cal)

        # Standing instructions are NEVER suppressed by a calendar write
        instr = mem.Stated("instruction", item=None, why="unavailable")
        instr_out = sa.told_stated("Noted, I'll remember that.", instr, events=[cal_event])
        self.assertIn("I couldn't save that to your memory", instr_out)


class Fix4PrimaryEntityThreadStateTests(unittest.TestCase):
    def test_primary_headline_entity_anchored_over_caveat_grouping(self) -> None:
        sql_ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {
                "sql": (
                    "SELECT customer, SUM(value) AS total FROM sales_orders "
                    "WHERE customer ILIKE '%House Brand%' OR customer ILIKE '%Soapbox%' "
                    "GROUP BY customer ORDER BY total DESC"
                )
            },
            "result": json.dumps({
                "views": ["sales_orders"],
                "columns": ["customer", "total"],
                "rows": [
                    {"cite": "c0", "cells": ["Soapbox Soaps", 450000]},
                    {"cite": "c1", "cells": ["House Brand Group", 120000]},
                ],
            }),
        }
        ans = (
            "**Soapbox Soaps** is our largest open customer with 12 open orders totaling CAD 450,000.\n\n"
            "Note: if you group the House Brand Group ad-hoc accounts together, they total 15 orders."
        )
        st1 = sa.extract_thread_state("Who is our biggest customer?", [sql_ev], ans)
        self.assertEqual(st1["primary_entity"], "Soapbox Soaps")
        self.assertEqual(st1["entities"][0], "Soapbox Soaps")
        self.assertIn("House Brand", st1.get("secondary_entities", ()))

        formatted = sa.format_thread_state(st1)
        self.assertIn("- Primary entity (headline): Soapbox Soaps", formatted)
        self.assertIn("- Secondary/caveat entities:", formatted)
        self.assertIn("anchor pronouns", formatted)

        # Turn 2 follow-up with pronoun ("theirs") keeps primary anchored to Soapbox Soaps!
        st2 = sa.extract_thread_state("What is the oldest one of theirs?", (), "", prior=st1)
        self.assertEqual(st2["primary_entity"], "Soapbox Soaps")

        # Turn 2 explicit switch replaces primary cleanly
        ev_switch = {
            "type": "tool_call",
            "name": "plx.po_lifecycle",
            "arguments": {"supplier": "Croda"},
            "result": json.dumps({"ok": True}),
        }
        st_switch = sa.extract_thread_state("Now check Croda POs", [ev_switch], "", prior=st1)
        self.assertEqual(st_switch["primary_entity"], "Croda")
        self.assertEqual(st_switch["entities"], ["Croda"])


class Fix5PromptDisciplineAndBudgetTests(unittest.TestCase):
    def test_four_discipline_rules_present_and_strictly_within_23400_cross_wave_budget(self) -> None:
        sp = sa.system_prompt()
        cap = 26_100 if sqlt.served_views() is not None else 26_100
        self.assertLessEqual(len(sp), cap, f"system_prompt length {len(sp)} > {cap}")
        with mock.patch.object(sqlt, "served_views", return_value=None):
            sp_all = sa.system_prompt()
        self.assertLessEqual(len(sp_all), 26_100, f"all-views system_prompt length {len(sp_all)} > 26100")

        # 1. Governed measure primacy + tax basis (before tax) + per-customer % share + pilot separately
        self.assertIn("before tax", sp)
        self.assertIn("per-customer % share", sp)
        self.assertIn("excluded/pilot rows separately", sp)
        # 2. Recency + actual senders + daily briefing COUNT(*) volume & coverage
        self.assertIn("check embedded From:/On...wrote: headers before quoting", sp)
        self.assertIn("COUNT(DISTINCT message_id)", sp)
        self.assertIn("scope strictly to yesterday's events", sp)
        # 3. Meetings internal vs external + mailbox caveat
        self.assertIn("0 external and N internal meetings", sp)
        self.assertIn("configured mailboxes only (no meeting transcripts unless captured)", sp)
        # 4. Exact dot tool names + whole-set count first
        self.assertIn("dot names (`plx.sql`/`plx.production`)", sp)
        self.assertIn("Say the whole set's count first, then the part.", sp)


if __name__ == "__main__":
    unittest.main()
