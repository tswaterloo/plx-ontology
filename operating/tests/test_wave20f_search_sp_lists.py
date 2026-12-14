"""Wave 20F tests: SharePoint list discovery in ``plx.sql`` (ACL-filtered through the
reader's ``records`` door), ``comms_search`` direct SharePoint header GIN plan, and
``plx.search`` / ``plx.read`` contract schema additions."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest import mock

from ontology.json_contract import validate
from operating import ontology_tools_search as ots
from operating import ontology_tools_sql as sqlt
from operating.pg import comms_search as cs



def _describe_lists_view(tool):
    """``plx.sql describe sharepoint_list_items`` with its one Postgres read (sample rows,
    commonest values, count) answered empty: the SharePoint lists block is what is tested
    (since the door cutover c9965fef9e the lists hang off this view, not raw ``records``)."""
    from operating import ontology_tools_sql as sqlt_
    with mock.patch.object(tool, "_reader", return_value=(None, None)), \
            mock.patch.object(tool, "_full", return_value=True), \
            mock.patch.object(sqlt_, "reader_grant", return_value=None), \
            mock.patch.object(tool, "_scoped", return_value=([], {}, 0, {"columns": []})):
        return tool._describe("sharepoint_list_items", actor=None)

class _FakeTx:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakePg:
    """Minimal fake PG connection simulating a reader's guarded ``records`` view."""

    def __init__(self, grouped_rows, sample_rows):
        self.grouped_rows = list(grouped_rows)
        self.sample_rows = list(sample_rows)
        self.queries: list[str] = []

    def transaction(self):
        return _FakeTx()

    def execute(self, sql, params=None):
        self.queries.append(sql)
        if "to_regclass" in sql:
            return _FakeCursor([("records",)])
        if "GROUP BY 1, 2, 3" in sql:
            return _FakeCursor(self.grouped_rows)
        if "handle = ANY(%s)" in sql:
            return _FakeCursor(self.sample_rows)
        return _FakeCursor([])


class SharePointListDiscoveryTests(unittest.TestCase):
    def test_sharepoint_lists_in_reads_only_guarded_records_and_decodes_titles_and_cols(self):
        pg = _FakePg(
            grouped_rows=[
                ("list-guid-1", "Daily%20Checklist", "OpsSite", 120, "sp-list://s/1@v1"),
                ("list-guid-2", "Equipment%20Tracker", "LabSite", 45, "sp-list://s/2@v1"),
            ],
            sample_rows=[
                ("sp-list://s/1@v1", {
                    "sharepoint_ids_list_id": "list-guid-1",
                    "fields": json.dumps({
                        "Title": "Morning check",
                        "AssignedTo": "Alex",
                        "Status": "Open",
                        "_UIVersionString": "1.0",
                        "@odata.etag": "e1",
                        "ContentType": "Item",
                    }),
                }),
                ("sp-list://s/2@v1", {
                    "sharepoint_ids_list_id": "list-guid-2",
                    "SerialNo": "EQ-99",
                    "CalibrationDue": "2026-12-31",
                }),
            ],
        )
        got = sqlt._sharepoint_lists_in(pg, limit=20)
        # Never queries biz.records directly — always the reader's guarded `records` view!
        self.assertTrue(all("biz.records" not in q for q in pg.queries))
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["list_title"], "Daily Checklist")
        self.assertEqual(got[0]["site_name"], "OpsSite")
        self.assertEqual(got[0]["rows"], 120)
        self.assertEqual(got[0]["sample_columns"], ["AssignedTo", "Status", "Title"])
        self.assertIn("list-guid-1", got[0]["filter_hint"])
        # Flat fixture fields (without nested JSON `fields`) also expose custom columns
        self.assertEqual(got[1]["list_title"], "Equipment Tracker")
        self.assertEqual(got[1]["sample_columns"], ["CalibrationDue", "SerialNo"])

        # Keyword filter matches across decoded title, site, and column names
        matched = sqlt._sharepoint_lists_in(pg, query_words=["checklist", "ops"], limit=10)
        self.assertEqual([m["list_id"] for m in matched], ["list-guid-1"])
        by_col = sqlt._sharepoint_lists_in(pg, query_words=["calibrationdue"], limit=10)
        self.assertEqual([m["list_id"] for m in by_col], ["list-guid-2"])
        none_matched = sqlt._sharepoint_lists_in(pg, query_words=["nonexistent_xyz"], limit=10)
        self.assertEqual(none_matched, [])

    def test_empty_acl_reader_sees_zero_sharepoint_lists(self):
        pg = _FakePg(grouped_rows=[], sample_rows=[])
        self.assertEqual(sqlt._sharepoint_lists_in(pg, limit=20), [])

    def test_describe_records_attaches_reader_scoped_sharepoint_lists(self):
        tool = sqlt.SqlTool(None)
        fake_lists = [{
            "list_title": "Shift Log", "site_name": "PlantA", "list_id": "id-1",
            "rows": 33, "sample_columns": ["Date", "Shift", "Status"],
            "filter_hint": "WHERE type = 'SharePointListItem' AND fields->>'sharepoint_ids_list_id' = 'id-1'",
        }]
        with mock.patch.object(tool, "_sharepoint_lists_for_actor", return_value=fake_lists):
            got = _describe_lists_view(tool)
        self.assertIn("sharepoint_list_items", got["views"])
        self.assertEqual(got["sharepoint_lists"], fake_lists)
        self.assertIn("query sharepoint_list_items WHERE list_id", got["sharepoint_lists_note"])

    def test_sharepoint_lists_caps_strings_escapes_list_id_and_fits_response_budget(self):
        long_title = "T" * 300
        long_site = "S" * 150
        quoted_id = "id-'quoted'-" + ("9" * 200)
        long_col = "ColName_" + ("X" * 120)
        pg = _FakePg(
            grouped_rows=[(quoted_id, long_title, long_site, 12, "sp-list://s/1@v1")],
            sample_rows=[("sp-list://s/1@v1", {"fields": json.dumps({long_col: "val"})})],
        )
        got = sqlt._sharepoint_lists_in(pg, limit=20)
        self.assertEqual(len(got), 1)
        self.assertEqual(len(got[0]["list_title"]), 160)
        self.assertEqual(len(got[0]["site_name"]), 80)
        self.assertEqual(len(got[0]["list_id"]), 128)
        self.assertEqual(len(got[0]["sample_columns"][0]), 64)
        self.assertIn("''quoted''", got[0]["filter_hint"])
        self.assertLessEqual(len(got[0]["filter_hint"]), 240)

        # Oversized sharepoint_lists payload trims cleanly to fit CLIENT_SHOWN_CHARS / ASK_RESULT_BYTES.
        huge_lists = [
            {
                "list_title": f"Tracker {i:02d} " + ("L" * 140),
                "site_name": "Site " + ("S" * 70),
                "list_id": f"guid-{i:04d}-" + ("a" * 80),
                "rows": 100 + i,
                "sample_columns": [f"Column_{c:02d}_" + ("C" * 50) for c in range(16)],
                "filter_hint": f"WHERE type = 'SharePointListItem' AND fields->>'sharepoint_ids_list_id' = 'guid-{i:04d}'",
            }
            for i in range(40)
        ]
        tool = sqlt.SqlTool(None)
        # 12-04: the Ask's result window holds all 40 lists (none dropped to fit it)...
        with mock.patch.object(tool, "_sharepoint_lists_for_actor", return_value=huge_lists):
            whole = _describe_lists_view(tool)
        self.assertTrue(sqlt._fits_response(whole))
        self.assertEqual(len(whole["sharepoint_lists"]), len(huge_lists))
        # ...and past the window (a small one) the list is trimmed to fit
        from operating.tests import result_window
        result_window.small(self)
        with mock.patch.object(tool, "_sharepoint_lists_for_actor", return_value=huge_lists):
            described = _describe_lists_view(tool)
        self.assertTrue(sqlt._fits_response(described))
        self.assertIn("sharepoint_lists", described)
        self.assertLess(len(described["sharepoint_lists"]), len(huge_lists))


class SharePointSearchPlanAndContractsTests(unittest.TestCase):
    def test_reads_plan_gates_sharepoint_files_tier1_on_common_messages(self):
        # Selective header token (< COMMON_MESSAGES): direct tier-1 GIN read even when
        # chunk_words is common (walk steps > 1).
        with mock.patch.object(
            cs, "together",
            return_value=[
                ([{"Plan": {"Plan Rows": 250}}],),      # sharepoint_files header EXPLAIN
                ([{"Plan": {"Plan Rows": 500000}}],),   # chunk_words walk EXPLAIN
            ],
        ):
            direct, steps = cs.reads_plan(
                pg=None, q="'invoice'", views=["sharepoint_files"], side={}, biz="biz",
            )
        self.assertGreater(steps, 1)
        self.assertIn(("sharepoint_files", 1), direct)
        self.assertNotIn(("sharepoint_files", 0), direct)

        # Ubiquitous filename token (>= COMMON_MESSAGES, e.g. "pdf" / "2025"): MUST fall
        # back to bounded walk instead of materializing 100k+ handles directly.
        with mock.patch.object(
            cs, "together",
            return_value=[
                ([{"Plan": {"Plan Rows": 97000}}],),    # sharepoint_files header EXPLAIN
                ([{"Plan": {"Plan Rows": 500000}}],),   # chunk_words walk EXPLAIN
            ],
        ):
            direct_common, steps_common = cs.reads_plan(
                pg=None, q="'pdf'", views=["sharepoint_files"], side={}, biz="biz",
            )
        self.assertGreater(steps_common, 1)
        self.assertNotIn(("sharepoint_files", 1), direct_common)
        self.assertNotIn(("sharepoint_files", 0), direct_common)

    def test_search_timeout_result_validates_against_contract(self):
        contracts = json.loads(
            (Path(__file__).resolve().parents[1] / "ontology_tool_contracts.json").read_text("utf-8")
        )
        res = ots._timeout_result(["sharepoint", "original"], 10.0)
        problems = validate(res, contracts["tools"]["plx.search"]["output"], root=contracts)
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
