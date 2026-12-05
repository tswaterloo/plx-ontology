"""Wave 22B tests: ask_answer_cache watermarks for all 6 derived/generic/snapshot views
(including dedicated watermarks for assist.findings_feed, assist.po_events,
biz.daily_changes_mark, and biz.ar_daily_snapshots) and <= 38,000 UTF-8 byte guard on
single-citation plx.read_document across table, where/sum, find, plain window, and zip
archive modes with 100% lossless pagination and adversarial metadata bounds.

Purely synthetic fixtures; no hardcoded business names.
"""
from __future__ import annotations

import io
import json
import unittest
import zipfile
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from operator_api import ask_answer_cache as aac
from operator_api import doc_read_tool as drt
from operator_api.tests.test_doc_read_tool import Base as DocReadBase


def _encoded_bytes(obj: dict) -> int:
    return len(
        json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    )


class FakeWatermarkPG:
    """Minimal PG stub simulating biz.view_state, biz.state, assist.card_readings,
    assist.findings_feed, assist.po_events, biz.daily_changes_mark, biz.ar_daily_snapshots,
    and ontology.load_state for testing derived/snapshot watermark resolution."""

    def __init__(
        self,
        *,
        vs=None,
        st=None,
        readings=("2026-12-03T10:00:00Z", 42),
        findings=("2026-12-03T10:01:00Z", 100),
        po_events=("2026-12-03T10:02:00Z", 55),
        daily_changes_mark=(7, "2026-12-03T10:03:00Z"),
        ar_snapshots=("2026-12-03", 570),
        load=(("change_seq", "100"), ("loaded_at", "2026-12-03T10:00:00Z")),
        denied_rels=(),
    ):
        self.vs = dict(vs or {})
        self.st = dict(st or {})
        self.readings = readings
        self.findings = findings
        self.po_events = po_events
        self.daily_changes_mark = daily_changes_mark
        self.ar_snapshots = ar_snapshots
        self.load = list(load) if load is not None else None
        self.denied_rels = set(denied_rels)

    def execute(self, sql, params=None):
        if "to_regclass" in sql:
            rel = params[0] if params else sql
            if "view_state" in rel:
                return SimpleNamespace(fetchone=lambda: ("biz.view_state",))
            if ".state" in rel:
                return SimpleNamespace(fetchone=lambda: ("biz.state",))
            if "assist.card_readings" in rel:
                return SimpleNamespace(fetchone=lambda: ("assist.card_readings" if self.readings is not None else None,))
            if "assist.findings_feed" in rel:
                return SimpleNamespace(fetchone=lambda: ("assist.findings_feed" if self.findings is not None else None,))
            if "assist.po_events" in rel:
                return SimpleNamespace(fetchone=lambda: ("assist.po_events" if self.po_events is not None else None,))
            if "daily_changes_mark" in rel:
                return SimpleNamespace(fetchone=lambda: ("biz.daily_changes_mark" if self.daily_changes_mark is not None else None,))
            if "ar_daily_snapshots" in rel:
                return SimpleNamespace(fetchone=lambda: ("biz.ar_daily_snapshots" if self.ar_snapshots is not None else None,))
            if "ontology.load_state" in rel:
                return SimpleNamespace(fetchone=lambda: ("ontology.load_state" if self.load is not None else None,))
            return SimpleNamespace(fetchone=lambda: (None,))
        if "has_table_privilege" in sql:
            rel = params[0] if params else ""
            return SimpleNamespace(fetchone=lambda: (rel not in self.denied_rels,))
        if "SELECT view FROM biz.view_state" in sql:
            return SimpleNamespace(fetchall=lambda: [(v,) for v in self.vs])
        if "SELECT view FROM biz.state" in sql:
            return SimpleNamespace(fetchall=lambda: [(v,) for v in self.st])
        if "FROM biz.view_state WHERE view = ANY" in sql:
            wanted = set(params[0])
            rows = [(v, *vals) for v, vals in self.vs.items() if v in wanted]
            return SimpleNamespace(fetchall=lambda: rows)
        if "FROM biz.state WHERE view = ANY" in sql:
            wanted = set(params[0])
            rows = [(v, *vals) for v, vals in self.st.items() if v in wanted]
            return SimpleNamespace(fetchall=lambda: rows)
        if "FROM assist.card_readings" in sql:
            return SimpleNamespace(fetchone=lambda: self.readings)
        if "FROM assist.findings_feed" in sql:
            return SimpleNamespace(fetchone=lambda: self.findings)
        if "FROM assist.po_events" in sql:
            return SimpleNamespace(fetchone=lambda: self.po_events)
        if "FROM biz.daily_changes_mark" in sql:
            return SimpleNamespace(fetchone=lambda: self.daily_changes_mark)
        if "FROM biz.ar_daily_snapshots" in sql:
            return SimpleNamespace(fetchone=lambda: self.ar_snapshots)
        if "max(watermark), max(last_ok_at) FROM biz.view_state" in sql:
            if not self.vs:
                return SimpleNamespace(fetchone=lambda: (None, None))
            wm = max(v[0] for v in self.vs.values())
            ok = max(v[2] for v in self.vs.values())
            return SimpleNamespace(fetchone=lambda: (wm, ok))
        if "max(built_at) FROM biz.state" in sql:
            if not self.st:
                return SimpleNamespace(fetchone=lambda: (None,))
            return SimpleNamespace(fetchone=lambda: (max(v[0] for v in self.st.values()),))
        if "FROM ontology.load_state" in sql:
            return SimpleNamespace(fetchall=lambda: list(self.load or ()))
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: (None,))


class CacheDerivedViewWatermarksTests(unittest.TestCase):
    def _run_with_sql_views(self, views: list[str]) -> SimpleNamespace:
        return SimpleNamespace(
            text="Answer text",
            stopped=False,
            failure=None,
            unverified=None,
            clarify=None,
            gaps=[],
            check={"status": "checked"},
            events=[{
                "type": "tool_call",
                "name": "plx.sql",
                "is_error": False,
                "arguments": {"sql": f"SELECT * FROM {views[0]}"},
                "result": json.dumps({"views": views, "rows": []}),
            }],
        )

    def test_extract_sources_maps_all_six_views_to_dedicated_watermarks(self):
        expected = {
            "record_links": frozenset({"view:records"}),
            "comms_findings": frozenset({"view:emails", "view:teams_messages", aac.FINDINGS_SOURCE}),
            "po_events": frozenset({"view:emails", aac.PO_EVENTS_SOURCE}),
            "teams_message_files": frozenset({
                "view:teams_file_links",
                "view:teams_messages",
                "view:sharepoint_files",
            }),
            "ar_daily_snapshots": frozenset({"view:customer_balances", aac.AR_SNAPSHOTS_SOURCE}),
            "daily_changes": frozenset({aac.DAILY_CHANGES_SOURCE}),
        }
        for view, want in expected.items():
            with self.subTest(view=view):
                got, reason = aac.extract_sources(self._run_with_sql_views([view]))
                self.assertEqual((got, reason), (want, ""))

    def test_comms_derived_views_require_comms_scope(self):
        for view in ("comms_findings", "po_events", "teams_message_files"):
            self.assertTrue(aac.needs_comms_scope([f"view:{view}"]))
        for src in (aac.FINDINGS_SOURCE, aac.PO_EVENTS_SOURCE, aac.DAILY_CHANGES_SOURCE, aac.STORE_SOURCE):
            self.assertTrue(aac.needs_comms_scope([src]))

    def test_read_pg_watermarks_resolves_and_invalidates_each_dedicated_table(self):
        base_vs = {
            "records": (10, "2026-12-03T09:00:00Z", "2026-12-03T09:05:00Z", 1),
            "emails": (20, "2026-12-03T09:10:00Z", "2026-12-03T09:15:00Z", 1),
            "teams_messages": (30, "2026-12-03T09:20:00Z", "2026-12-03T09:25:00Z", 1),
            "sharepoint_files": (40, "2026-12-03T09:30:00Z", "2026-12-03T09:35:00Z", 1),
            "customer_balances": (50, "2026-12-03T09:40:00Z", "2026-12-03T09:45:00Z", 1),
        }
        base_st = {
            "teams_file_links": ("2026-12-03T09:50:00Z", "digest-tfl-1"),
        }
        pg = FakeWatermarkPG(vs=base_vs, st=base_st)
        six = [
            "record_links",
            "comms_findings",
            "po_events",
            "teams_message_files",
            "ar_daily_snapshots",
            "daily_changes",
        ]
        marks1 = aac._read_pg_watermarks(pg, six, need_matters=False, need_store=False)
        self.assertIsNotNone(marks1)
        for v in six:
            self.assertIn(f"view:{v}", marks1)
            self.assertTrue(marks1[f"view:{v}"])

        # 1. Updating assist.findings_feed invalidates comms_findings EVEN when card_readings
        #    and po_events do not move!
        pg.findings = ("2026-12-03T11:01:00Z", 101)
        marks2 = aac._read_pg_watermarks(pg, six, need_matters=False, need_store=False)
        self.assertNotEqual(marks1["view:comms_findings"], marks2["view:comms_findings"])
        self.assertEqual(marks1["view:po_events"], marks2["view:po_events"])
        self.assertEqual(marks1["view:daily_changes"], marks2["view:daily_changes"])

        # 2. Updating assist.po_events invalidates po_events independently!
        pg.po_events = ("2026-12-03T11:02:00Z", 56)
        marks3 = aac._read_pg_watermarks(pg, six, need_matters=False, need_store=False)
        self.assertNotEqual(marks2["view:po_events"], marks3["view:po_events"])
        self.assertEqual(marks2["view:comms_findings"], marks3["view:comms_findings"])

        # 3. Updating biz.daily_changes_mark invalidates daily_changes independently!
        pg.daily_changes_mark = (8, "2026-12-03T11:03:00Z")
        marks4 = aac._read_pg_watermarks(pg, six, need_matters=False, need_store=False)
        self.assertNotEqual(marks3["view:daily_changes"], marks4["view:daily_changes"])
        self.assertEqual(marks3["view:ar_daily_snapshots"], marks4["view:ar_daily_snapshots"])

        # 4. Updating biz.ar_daily_snapshots invalidates ar_daily_snapshots EVEN when
        #    biz.view_state('customer_balances') has not moved!
        pg.ar_snapshots = ("2026-12-04", 571)
        marks5 = aac._read_pg_watermarks(pg, six, need_matters=False, need_store=False)
        self.assertNotEqual(marks4["view:ar_daily_snapshots"], marks5["view:ar_daily_snapshots"])
        self.assertEqual(marks4["view:record_links"], marks5["view:record_links"])

        # 5. Missing required backing watermark fails closed (returns None).
        pg_missing = FakeWatermarkPG(vs=base_vs, st={})  # teams_file_links missing
        self.assertIsNone(
            aac._read_pg_watermarks(pg_missing, ["teams_message_files"],
                                    need_matters=False, need_store=False)
        )

    def test_snapshot_all_watermarks_includes_all_four_dedicated_sources_and_graceful_fallback(self):
        base_vs = {
            "records": (10, "2026-12-03T09:00:00Z", "2026-12-03T09:05:00Z", 1),
            "emails": (20, "2026-12-03T09:10:00Z", "2026-12-03T09:15:00Z", 1),
            "customer_balances": (50, "2026-12-03T09:40:00Z", "2026-12-03T09:45:00Z", 1),
        }
        pg_full = FakeWatermarkPG(vs=base_vs, st={})

        @contextmanager
        def _fake_conn(_backend):
            yield pg_full

        with patch.object(aac, "_pg_connection", _fake_conn):
            snap = aac.snapshot_all_watermarks(backend=SimpleNamespace())
        self.assertIsNotNone(snap)
        for key in (
            aac.FINDINGS_SOURCE,
            aac.PO_EVENTS_SOURCE,
            aac.DAILY_CHANGES_SOURCE,
            aac.AR_SNAPSHOTS_SOURCE,
            aac.READINGS_SOURCE,
            aac.STORE_SOURCE,
        ):
            self.assertIn(key, snap, f"missing {key} in snapshot_all_watermarks()")
        self.assertIn("findings_feed", snap[aac.FINDINGS_SOURCE])
        self.assertIn("po_events", snap[aac.PO_EVENTS_SOURCE])
        self.assertIn("daily_changes_mark", snap[aac.DAILY_CHANGES_SOURCE])
        self.assertIn("ar_daily_snapshots", snap[aac.AR_SNAPSHOTS_SOURCE])

        # Minimal test DB / restricted role where dedicated tables are absent or denied:
        # snapshot_all_watermarks() still succeeds gracefully without crashing.
        pg_minimal = FakeWatermarkPG(
            vs=base_vs,
            st={},
            findings=None,
            po_events=None,
            daily_changes_mark=None,
            ar_snapshots=None,
        )

        @contextmanager
        def _fake_min_conn(_backend):
            yield pg_minimal

        with patch.object(aac, "_pg_connection", _fake_min_conn):
            snap_min = aac.snapshot_all_watermarks(backend=SimpleNamespace())
        self.assertIsNotNone(snap_min)
        self.assertIn(aac.STORE_SOURCE, snap_min)
        self.assertIn(aac.DAILY_CHANGES_SOURCE, snap_min)
        self.assertIn(aac.AR_SNAPSHOTS_SOURCE, snap_min)


class WholeWindow(DocReadBase):
    def test_a_long_file_is_read_whole_in_one_call(self):
        """12-04: one read held 38,000 bytes, so a 100,000-character file came back as its
        first third. It now comes back whole (no offset to read on from)."""
        tool = self.tools(self.ana)["plx.read_document"]
        text = "\n".join(f"line {i:05d} " + "x" * 60 for i in range(1500))
        cite = self.own_file(self.ana, text.encode("utf-8"), name="long.txt")
        res = tool.call({"citation": cite})
        self.assertNotIn("error", res, res)
        got = res["content"]["untrusted_text"]
        self.assertIn("line 00000", got)
        self.assertIn("line 01499", got)
        self.assertGreater(len(got), 100_000)


class SingleCitationDocReadByteGuardTests(DocReadBase):
    """What happens to one read past its byte budget: cut, said, and read on losslessly.
    The fixtures are a few hundred rows; the budget (360,000 bytes since 12-04) holds them
    whole, so these run at the 38,000 it was. The mechanics are the same at any size."""

    def setUp(self):
        super().setUp()
        from unittest import mock
        small = mock.patch.object(drt, "SINGLE_MAX_BYTES", 38_000)
        small.start()
        self.addCleanup(small.stop)

    def _wide_csv(self, n: int, *, payload_width: int = 180) -> bytes:
        # Multi-byte UTF-8 + wide columns so 500 rows would blow past 100 KB without the cap.
        pad = "αβγ" * (payload_width // 3)
        lines = ["Code,Amount,Description,Notes"]
        for i in range(n):
            lines.append(f"IT-{i:05d},CAD {i + 1}.00,{pad}-{i:05d},MATCH_ROW_{i:05d}")
        return ("\n".join(lines) + "\n").encode("utf-8")

    def test_single_table_capped_at_38kb_with_lossless_pagination(self):
        tool = self.tools(self.ana)["plx.read_document"]
        n = 260
        cite = self.own_file(self.ana, self._wide_csv(n))
        seen_cites: list[str] = []
        skip = 0
        pages = 0
        while True:
            pages += 1
            self.assertLess(pages, 40)
            args = {"citation": cite, "table": True}
            if skip:
                args["skip"] = skip
            res = tool.call(args)
            self.assertNotIn("error", res, res)
            self.assertLessEqual(_encoded_bytes(res), drt.SINGLE_MAX_BYTES)
            self.assertEqual(res["row_count"], n)
            self.assertEqual(res["profile"]["rows"], n)
            self.assertGreater(len(res["rows"]), 0)
            self.assertIsInstance(res.get("more"), bool)
            seen_cites.extend(r["cite"] for r in res["rows"])
            if "next_skip" not in res:
                self.assertFalse(res.get("more"))
                break
            self.assertTrue(res["more"])
            self.assertEqual(res["next_skip"], skip + len(res["rows"]))
            skip = res["next_skip"]
        self.assertGreater(pages, 1)
        self.assertEqual(len(seen_cites), n)
        self.assertEqual(len(set(seen_cites)), n)

    def test_single_where_sum_capped_at_38kb_with_lossless_pagination(self):
        tool = self.tools(self.ana)["plx.read_document"]
        n = 260
        cite = self.own_file(self.ana, self._wide_csv(n))
        collected_lines: list[str] = []
        skip = 0
        pages = 0
        expected_sum = sum(i + 1 for i in range(n))
        while True:
            pages += 1
            self.assertLess(pages, 40)
            args = {
                "citation": cite,
                "where": [{"column": "Notes", "op": "contains", "value": "MATCH_ROW_"}],
                "sum": ["Amount"],
            }
            if skip:
                args["skip"] = skip
            res = tool.call(args)
            self.assertNotIn("error", res, res)
            self.assertLessEqual(_encoded_bytes(res), drt.SINGLE_MAX_BYTES)
            self.assertEqual(res["matched"], n)
            self.assertEqual(res["sums"]["Amount"], expected_sum)
            self.assertIsInstance(res.get("more"), bool)
            lines = [ln for ln in res["content"]["untrusted_text"].splitlines() if ln.strip()]
            self.assertEqual(len(lines), res["returned"])
            self.assertGreater(len(lines), 0)
            collected_lines.extend(lines)
            if "next_skip" not in res:
                self.assertFalse(res.get("more"))
                break
            self.assertTrue(res["more"])
            self.assertEqual(res["next_skip"], skip + len(lines))
            skip = res["next_skip"]
        self.assertGreater(pages, 1)
        self.assertEqual(len(collected_lines), n)
        self.assertEqual(len(set(collected_lines)), n)

    def test_single_find_capped_at_38kb_with_lossless_pagination(self):
        tool = self.tools(self.ana)["plx.read_document"]
        n = 75
        pad = "δϵζ" * 160
        text = "\n".join(f"LINE_{i:04d} TARGET_TOKEN {pad}" for i in range(n))
        cite = self.own_file(self.ana, text.encode("utf-8"), name="notes.txt")
        seen_offsets: list[int] = []
        skip = 0
        pages = 0
        while True:
            pages += 1
            self.assertLess(pages, 30)
            args = {"citation": cite, "find": "TARGET_TOKEN"}
            if skip:
                args["skip"] = skip
            res = tool.call(args)
            self.assertNotIn("error", res, res)
            self.assertLessEqual(_encoded_bytes(res), drt.SINGLE_MAX_BYTES)
            self.assertEqual(res["matched_total"], n)
            self.assertEqual(res["returned"], len(res["matches"]))
            self.assertIsInstance(res.get("more"), bool)
            self.assertEqual(
                res["content"]["untrusted_text"],
                drt._format_find_matches(res["matches"]),
            )
            seen_offsets.extend(m["offset"] for m in res["matches"])
            if "next_skip" not in res:
                self.assertFalse(res.get("more"))
                break
            self.assertTrue(res["more"])
            self.assertEqual(res["next_skip"], skip + len(res["matches"]))
            skip = res["next_skip"]
        self.assertGreater(pages, 1)
        self.assertEqual(len(seen_offsets), n)
        self.assertEqual(len(set(seen_offsets)), n)

    def test_single_window_multibyte_utf8_capped_at_38kb(self):
        tool = self.tools(self.ana)["plx.read_document"]
        # 24,000 CJK chars = 72,000 UTF-8 bytes without byte guard.
        text = ("測試文字" * 6000) + "\n"
        cite = self.own_file(self.ana, text.encode("utf-8"), name="utf8.txt")
        res = tool.call({"citation": cite, "chars": 24000})
        self.assertNotIn("error", res, res)
        self.assertLessEqual(_encoded_bytes(res), drt.SINGLE_MAX_BYTES)
        self.assertTrue(res["truncated"])
        self.assertIsNotNone(res["next_offset"])
        self.assertEqual(res["next_offset"], res["offset"] + res["returned"])

    def test_single_ultra_wide_table_row_still_fits_and_advances(self):
        tool = self.tools(self.ana)["plx.read_document"]
        giant = "X" * 45_000
        csv_data = f"ColA,ColB\n{giant},row1\nshort,row2\nmore,row3\n".encode("utf-8")
        cite = self.own_file(self.ana, csv_data, name="wide.csv")
        seen: list[str] = []
        saw_giant_truncated = False
        skip = 0
        pages = 0
        while True:
            pages += 1
            self.assertLess(pages, 10)
            args = {"citation": cite, "table": True}
            if skip:
                args["skip"] = skip
            page = tool.call(args)
            self.assertNotIn("error", page, page)
            self.assertLessEqual(_encoded_bytes(page), drt.SINGLE_MAX_BYTES)
            self.assertGreater(len(page["rows"]), 0)
            for row in page["rows"]:
                seen.append(row["cite"])
                if row.get("truncated"):
                    saw_giant_truncated = True
            if "next_skip" not in page:
                self.assertFalse(page.get("more"))
                break
            self.assertTrue(page["more"])
            self.assertEqual(page["next_skip"], skip + len(page["rows"]))
            skip = page["next_skip"]
        self.assertTrue(saw_giant_truncated)
        self.assertEqual(len(seen), 4)
        self.assertEqual(len(set(seen)), 4)

    def test_adversarial_900_entry_outline_window_trims_outline_first_and_advances(self):
        # 900-entry outline (~55 KB alone) + 30 KB body: trimming outline FIRST guarantees
        # returned > 0 and next_offset > 0 instead of returned=0, next_offset=0!
        outline = [
            {"label": f"Sheet_{i:04d}_Quarterly_Ledger_Summary_Section", "offset": i * 35}
            for i in range(900)
        ]
        body = "\n".join(f"Row {i:04d}: sample operational text line for window paging." for i in range(600))
        raw = {
            "citation": "file:huge-outline.xlsx",
            "name": "huge-outline.xlsx",
            "kind": "xlsx",
            "offset": 0,
            "returned": len(body),
            "total_chars": len(body) + 10_000,
            "next_offset": len(body),
            "truncated": True,
            "complete": False,
            "outline": outline,
            "content": {"untrusted_text": body},
        }
        fitted = drt._fit_window_bytes(raw)
        self.assertLessEqual(_encoded_bytes(fitted), drt.SINGLE_MAX_BYTES)
        self.assertTrue(fitted.get("outline_truncated"))
        self.assertGreater(fitted["returned"], 0)
        self.assertIsNotNone(fitted["next_offset"])
        self.assertGreater(fitted["next_offset"], 0)
        self.assertEqual(fitted["next_offset"], fitted["offset"] + fitted["returned"])

    def test_adversarial_250_col_profile_table_fits_under_38kb(self):
        tool = self.tools(self.ana)["plx.read_document"]
        ncols = 250
        header = ",".join(f"MetricColumnName_{c:03d}_Quarterly" for c in range(ncols))
        rows = [
            ",".join(f"Val_{r:02d}_{c:03d}" for c in range(ncols))
            for r in range(6)
        ]
        csv_bytes = ("\n".join([header, *rows]) + "\n").encode("utf-8")
        cite = self.own_file(self.ana, csv_bytes, name="wide_250_cols.csv")
        res = tool.call({"citation": cite, "table": True})
        self.assertNotIn("error", res, res)
        self.assertLessEqual(_encoded_bytes(res), drt.SINGLE_MAX_BYTES)
        self.assertIsInstance(res.get("more"), bool)
        self.assertGreaterEqual(len(res["rows"]), 1)
        if "next_skip" in res:
            self.assertGreater(res["next_skip"], 0)

    def test_adversarial_800_col_header_and_sums_where_sum_fits_under_38kb(self):
        tool = self.tools(self.ana)["plx.read_document"]
        ncols = 800
        col_names = [f"NumCol_{c:03d}_Extended_Header_Label" for c in range(ncols)]
        header = "Tag," + ",".join(col_names)
        rows = [
            "KEEP," + ",".join(str((r + 1) * (c + 1)) for c in range(ncols))
            for r in range(4)
        ]
        csv_bytes = ("\n".join([header, *rows]) + "\n").encode("utf-8")
        cite = self.own_file(self.ana, csv_bytes, name="wide_800_cols.csv")
        res = tool.call({
            "citation": cite,
            "where": [{"column": "Tag", "op": "=", "value": "KEEP"}],
            "sum": col_names[:500],
        })
        self.assertNotIn("error", res, res)
        self.assertLessEqual(_encoded_bytes(res), drt.SINGLE_MAX_BYTES)
        self.assertIsInstance(res.get("more"), bool)
        if "next_skip" in res:
            self.assertGreater(res["next_skip"], 0)

    def test_adversarial_1_row_1500_cell_wide_table_never_loops(self):
        # 1,500 columns x 2 data rows: a single row alone exceeds 38 KB in JSON.
        # Must stay strictly <= 38,000 bytes, fit row 0 by slicing cells, and strictly
        # advance next_skip (NEVER emit next_skip == skip!).
        ncols = 1500
        cols = [f"C{i:04d}" for i in range(ncols)]
        rows = [
            {"row": 2, "cite": "row 2", "cells": [f"CellValue_R2_{i:04d}_PaddingText" for i in range(ncols)]},
            {"row": 3, "cite": "row 3", "cells": [f"CellValue_R3_{i:04d}_PaddingText" for i in range(ncols)]},
        ]
        seen_skips: set[int] = set()
        skip = 0
        pages = 0
        while True:
            pages += 1
            self.assertLess(pages, 10)
            self.assertNotIn(skip, seen_skips, f"infinite pagination loop at skip={skip}")
            seen_skips.add(skip)
            raw = {
                "citation": "file:huge1500.csv",
                "name": "huge1500.csv",
                "sheet": "sheet1",
                "header": cols,
                "columns": cols,
                "row_count": len(rows),
                "rows": rows[skip:],
                "skip": skip,
                "more": False,
            }
            page = drt._fit_table_bytes(raw, skip=skip, total_rows=len(rows))
            self.assertLessEqual(_encoded_bytes(page), drt.SINGLE_MAX_BYTES)
            self.assertIsInstance(page["more"], bool)
            self.assertEqual(len(page["rows"]), 1)
            self.assertTrue(page["rows"][0].get("truncated"))
            self.assertTrue(page["rows"][0].get("cells_truncated"))
            if "next_skip" not in page:
                self.assertFalse(page["more"])
                break
            self.assertTrue(page["more"])
            self.assertGreater(page["next_skip"], skip)
            self.assertEqual(page["next_skip"], skip + 1)
            skip = page["next_skip"]
        self.assertEqual(pages, 2)

    def test_adversarial_huge_archive_zip_listing_fits_under_38kb(self):
        tool = self.tools(self.ana)["plx.read_document"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            for i in range(600):
                zf.writestr(
                    f"archive_root/division_{i // 50:02d}/batch_{i:04d}_quarterly_export_statement.csv",
                    b"a,b\n1,2\n",
                )
        cite = self.own_file(self.ana, buf.getvalue(), name="huge_bundle.zip")
        res = tool.call({"citation": cite})
        self.assertNotIn("error", res, res)
        self.assertEqual(res["kind"], "zip")
        self.assertEqual(res["member_count"], 600)
        self.assertLessEqual(_encoded_bytes(res), drt.SINGLE_MAX_BYTES)
        self.assertTrue(res["truncated"])
        self.assertIs(res["more"], True)
        self.assertGreater(res["returned"], 0)
        self.assertEqual(res["returned"], len(res["members"]))
        self.assertLess(res["returned"], 600)


if __name__ == "__main__":
    unittest.main()
