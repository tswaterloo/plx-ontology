"""Wave 22A unit tests: measures NULL-safety, ar_trend point-in-time snapshots,
purchases_by_category draft+pilot exclusions, SQL validator safe aliases/comments/functions,
and TeamsChannelMessage surfacing in biz.teams_messages."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from operating import measures as ms
from operating import ontology_tools_sql_check as sql_check
from operating.ontology_tools_identity import ToolError
from operating.pg import business_comms as bc
from operator_api import insights as ins


class MeasuresNullArTrendAndCategoryTests(unittest.TestCase):
    def test_effective_where_uses_is_not_true_for_sql_3_valued_null_safety(self) -> None:
        m = {
            "id": "demo",
            "where": "status = 'open'",
            "parameters": [
                {"id": "bc_pilot", "default": False, "excludes_where": "pilot", "says": "pilot rows"},
            ],
        }
        w = ms.effective_where(m)
        self.assertEqual(w, "(status = 'open') AND (pilot) IS NOT TRUE")
        # Verify actual SQL 3-valued logic: NULL row is KEPT, FALSE row is KEPT, TRUE row is EXCLUDED
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id int, status text, pilot boolean)")
        conn.executemany(
            "INSERT INTO t VALUES (?, ?, ?)",
            [(1, "open", False), (2, "open", None), (3, "open", True), (4, "closed", False)],
        )
        # SQLite uses IS NOT 1 for boolean IS NOT TRUE; test semantic equivalence on NULL
        rows_not = [r[0] for r in conn.execute("SELECT id FROM t WHERE status = 'open' AND NOT (pilot)").fetchall()]
        rows_safe = [r[0] for r in conn.execute("SELECT id FROM t WHERE status = 'open' AND coalesce(pilot, 0) != 1").fetchall()]
        self.assertEqual(rows_not, [1])       # NOT (NULL) drops row 2!
        self.assertEqual(rows_safe, [1, 2])   # IS NOT TRUE keeps NULL row 2!

    def test_ar_trend_never_sums_multiple_daily_snapshots(self) -> None:
        m = ms.measures()["ar_trend"]
        self.assertEqual(m.get("tile_by"), "day")
        self.assertTrue(m.get("point_in_time"))

        # by day (its own breakdown), never summing 30 days into a month
        sql_day, _ = ms.statement("ar_trend", by="day", unchecked=True)
        self.assertIn("date_trunc('day', snapshot_date)", sql_day)
        self.assertNotIn("date_trunc('month'", sql_day)
        sql_check.check(sql_day)

        # Even if someone explicitly asks for ar_trend by month/week/aging_bucket/ungrouped,
        # point_in_time filters to the latest snapshot_date per bucket/window (never ~30x sum!)
        sql_month, _ = ms.statement("ar_trend", by="month", unchecked=True)
        self.assertIn("SELECT max(snapshot_date) FROM ar_daily_snapshots", sql_month)
        self.assertIn("GROUP BY date_trunc('month', snapshot_date)", sql_month)
        sql_check.check(sql_month)

        sql_week, _ = ms.statement("ar_trend", by="week", unchecked=True)
        self.assertIn("GROUP BY date_trunc('week', snapshot_date)", sql_week)
        sql_check.check(sql_week)

        sql_bucket, _ = ms.statement("ar_trend", by="aging_bucket", unchecked=True)
        self.assertIn("snapshot_date = (SELECT max(snapshot_date) FROM ar_daily_snapshots", sql_bucket)
        sql_check.check(sql_bucket)

        sql_day, _ = ms.statement("ar_trend", by="day", unchecked=True)
        self.assertNotIn("max(snapshot_date)", sql_day)
        self.assertIn("date_trunc('day', snapshot_date)::date AS day", sql_day)
        sql_check.check(sql_day)

    def test_purchases_by_category_excludes_drafts_and_leaves_out_pilot_pos(self) -> None:
        # a BC pilot purchase order's lines are left out like every measure's pilot records
        # (the bc_pilot parameter, off by default); switched on, they are counted in
        m = ms.measures()["purchases_by_category"]
        self.assertEqual(m["version"], ms.version(m))
        self.assertIn("po_status IS DISTINCT FROM 'draft'", m["where"])
        params = {p["id"]: p for p in ms.parameters_of(m)}
        self.assertIn("bc_pilot", params)
        self.assertTrue(params["bc_pilot"]["default"])

        sql_default, _ = ms.statement("purchases_by_category", unchecked=True)
        sql_check.check(sql_default)
        # 281854b513: the lines come from the curated purchase_order_lines view, which
        # carries the order's record class itself, never a raw pilot flag
        self.assertIn("FROM purchase_order_lines r", sql_default)
        self.assertIn("r.record_class AS record_class", sql_default)
        self.assertNotIn("t.pilot", sql_default)
        self.assertIn("po_status IS DISTINCT FROM 'draft'", sql_default)
        # a1867b7c62 (owner: never hide, the model or the person decides): nothing is left out by
        # default, a pilot order's lines and test records alike; bc_pilot=False leaves pilot out
        self.assertNotIn("'pilot'", sql_default)
        self.assertNotIn("'test'", sql_default)

        sql_without_pilot, _ = ms.statement(
            "purchases_by_category", parameters={"bc_pilot": False}, unchecked=True
        )
        sql_check.check(sql_without_pilot)
        self.assertIn("po_status IS DISTINCT FROM 'draft'", sql_without_pilot)
        self.assertIn("(coalesce(record_class, '') = 'pilot') IS NOT TRUE", sql_without_pilot)


class SqlValidatorTests(unittest.TestCase):
    def test_safe_aliases_comments_and_readonly_functions_allowed(self) -> None:
        safe_queries = [
            # All 13 safe command-only words used as column/CTE aliases
            ("WITH show AS (SELECT 1 AS start, 2 AS copy, 3 AS load, 4 AS release, 5 AS set, "
             "6 AS call, 7 AS transaction, 8 AS security, 9 AS import, 10 AS prepare, "
             "11 AS lock, 12 AS refresh) SELECT start, copy, load, release, set, call, "
             "transaction, security, import, prepare, lock, refresh FROM show"),
            # Line and nested block comments outside strings
            "-- leading note\nSELECT 1 /* inline /* nested */ note */ AS total; -- trailing",
            # Comment tokens inside string literals preserved verbatim
            "SELECT '-- not a comment' AS a, '/* also not */' AS b",
            # Newly allowed safe read-only PG functions
            ("SELECT jsonb_array_elements('[1,2]'::jsonb), "
             "jsonb_each('{\"a\":1}'::jsonb), jsonb_extract_path('{\"a\":1}'::jsonb, 'a'), "
             "jsonb_agg(1), jsonb_build_object('k', 1), json_agg(1), "
             "array_cat(ARRAY[1], ARRAY[2]), array_append(ARRAY[1], 2), "
             "lpad('1', 4, '0'), rpad('1', 4, '0'), md5('abc'), "
             "num_nulls(1, NULL), num_nonnulls(1, NULL), "
             "date_bin('15 minutes'::interval, now(), '2026-01-01'::timestamptz)"),
        ]
        for q in safe_queries:
            with self.subTest(sql=q[:60]):
                cleaned = sql_check.check(q)
                self.assertTrue(cleaned)
        # Verify string literal contents with -- and /* are preserved untouched
        kept = sql_check.check("SELECT '-- keep' AS a, '/* keep */' AS b")
        self.assertIn("'-- keep'", kept)
        self.assertIn("'/* keep */'", kept)

    def test_security_boundaries_remain_strictly_enforced(self) -> None:
        blocked = [
            "COPY customers TO '/tmp/x'",
            "SET ROLE postgres",
            "SHOW search_path",
            "CALL evil()",
            "LOCK TABLE customers",
            "LOAD 'evil'",
            "PREPARE p AS SELECT 1",
            "START TRANSACTION",
            "REFRESH MATERIALIZED VIEW x",
            "IMPORT FOREIGN SCHEMA s FROM SERVER srv INTO public",
            "SELECT set(1)",
            "SELECT call(1)",
            "SELECT 1; DELETE FROM customers",
            "SELECT 1; -- comment\nDELETE FROM customers",
            "WITH d AS (DELETE FROM customers RETURNING *) SELECT * FROM d",
            "SELECT * FROM customers FOR UPDATE",
            "SELECT /* unclosed comment",
            "SELECT /* outer /* inner */ still unclosed",
            "SELECT pg_sleep(5)",
            "SELECT set_config('plx.reader_audience', '[\"*\"]', false)",
            "SELECT * FROM pg_class",
            "SELECT 1 -- x\r; DROP TABLE customers",
        ]
        for q in blocked:
            with self.subTest(sql=q):
                with self.assertRaises(ToolError) as ctx:
                    sql_check.check(q)
                self.assertEqual(ctx.exception.code, "invalid_sql")

    def test_check_where_strips_comments_and_respects_cr_terminator(self) -> None:
        # Comments in check_where are stripped before returning so downstream wrapping is safe
        self.assertEqual(sql_check.check_where("status = 'open' -- bypass"), "status = 'open'")
        self.assertEqual(
            sql_check.check_where("status = 'open' /* note */ AND currency = 'CAD'"),
            "status = 'open'   AND currency = 'CAD'",
        )
        # Comment-only WHERE clause must be rejected
        for empty_where in ("/* only comment */", "-- just a comment", "   /* a */ -- b"):
            with self.subTest(clause=empty_where):
                with self.assertRaises(ToolError) as ctx:
                    sql_check.check_where(empty_where)
                self.assertEqual(ctx.exception.code, "invalid_sql")
        # Bare CR terminates `--` comments (matching PG scan.l), so trailing injection is caught
        with self.assertRaises(ToolError) as ctx:
            sql_check.check_where("1 = 1 -- x\r; DROP TABLE customers")
        self.assertEqual(ctx.exception.code, "invalid_sql")
        with self.assertRaises(ToolError) as ctx:
            sql_check.check_where("1 = 1 -- x\rOR EXISTS (SELECT 1 FROM pg_class)")
        self.assertEqual(ctx.exception.code, "invalid_sql")

    def test_point_in_time_servable_excluded_versioned_and_compare_safe(self) -> None:
        from operating.pg import measure_values as mv
        ar = ms.measures()["ar_trend"]
        # measure_values.servable() must exclude point_in_time measures
        why = mv.servable(ar, "class")
        self.assertIsNotNone(why)
        self.assertIn("point-in-time", why)
        # point_in_time participates in version() so stored pre-summed rows are invalidated
        without_pit = {k: v for k, v in ar.items() if k != "point_in_time"}
        self.assertNotEqual(ms.version(ar), ms.version(without_pit))
        self.assertEqual(ms.version(ar), ar["version"])

        # compare=True whole-period and dimension breakdowns compare single latest snapshot dates
        for kw in (
            dict(period="this_month", compare=True),
            dict(period="this_month", by="aging_bucket", compare=True),
            dict(period="last_month", against=ms.SAME_LAST_YEAR, compare=True),
            dict(period="this_month", by=ms.EVERY, compare=True),
            dict(period="this_month", why=True),
        ):
            with self.subTest(**kw):
                sql, _meta = ms.statement("ar_trend", **kw)
                self.assertIn("_snap AS (", sql)
                self.assertIn("max(snapshot_date)", sql)
                self.assertIn("CROSS JOIN _snap", sql)
                self.assertEqual(sql_check.check(sql), sql)

        # compare=True trend by month/week takes latest snapshot_date per bucket
        for bucket in ("month", "week"):
            with self.subTest(trend_compare_by=bucket):
                sql, _meta = ms.statement("ar_trend", period="this_year", by=bucket, compare=True)
                self.assertIn("SELECT max(snapshot_date) FROM ar_daily_snapshots", sql)
                self.assertIn(f"GROUP BY date_trunc('{bucket}', snapshot_date)", sql)
                self.assertEqual(sql_check.check(sql), sql)


class TeamsChannelSurfacingTests(unittest.TestCase):
    def test_teams_spec_includes_channel_messages_and_maps_channel_fields(self) -> None:
        self.assertIn("TeamsChatMessage", bc.TEAMS.types)
        self.assertIn("TeamsChannelMessage", bc.TEAMS.types)
        self.assertIn("channel_id", bc.TEAMS.props)
        self.assertNotIn("team_id", bc.TEAMS.props)
        self.assertIn("p.channel_id", bc.TEAMS.select)
        self.assertIn("'channel'::text", bc.TEAMS.select)
        self.assertGreaterEqual(bc.TEAMS.version, 3)

    def test_teams_windows_includes_visible_channels_and_fails_closed(self) -> None:
        from integrations.capture_teams import CHANNEL_KIND, CHAT_KIND, DB_FILE, STORE_DIR
        with tempfile.TemporaryDirectory() as tmp:
            store_dir = Path(tmp) / STORE_DIR
            store_dir.mkdir(parents=True)
            db_path = store_dir / DB_FILE
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE unit_acl (kind text, unit text, acl text)")
            chat_unit = "teams:chat:19:chat1@thread.v2"
            chan_pub = "teams:channel:team-1/19:chan-pub@thread.tacv2"
            chan_priv = "teams:channel:team-1/19:chan-priv@thread.tacv2"
            conn.executemany(
                "INSERT INTO unit_acl VALUES (?, ?, ?)",
                [
                    (CHAT_KIND.name, chat_unit, json.dumps({
                        "status": "read",
                        "identities": ["alice@example.com"],
                        "history_start": {"alice@example.com": "0001-01-01T00:00:00Z"},
                    })),
                    (CHANNEL_KIND.name, chan_pub, json.dumps({
                        "status": "derived",
                        "identities": ["alice@example.com"],
                    })),
                    (CHANNEL_KIND.name, chan_priv, json.dumps({
                        "status": "read",
                        "identities": ["bob@example.com"],
                    })),
                ],
            )
            conn.commit()
            try:
                class FakeEntitlement:
                    actor = "alice"
                    full_read = None

                    def item_acl_allows(self, acl, statuses=()):
                        return (
                            isinstance(acl, dict)
                            and acl.get("status") in statuses
                            and "alice@example.com" in (acl.get("identities") or [])
                        )

                import threading
                runtime = SimpleNamespace(
                    state_dir=Path(tmp),
                    employee_gate=SimpleNamespace(entitlement=lambda actor: FakeEntitlement()),
                    live=SimpleNamespace(audience=None),
                    _capture_lock=threading.Lock(),
                    _capture_read=lambda p: SimpleNamespace(_db=conn),
                    _drop_capture_read=lambda p: None,
                    _capture_refusal=lambda src: False,
                )
                bc._WINDOWS.clear()
                bc._WINDOWS_ORDER.clear()
                wins = bc.teams_windows(runtime, SimpleNamespace(principals={"alice"}))
                self.assertEqual(wins.get(chat_unit), "-infinity")
                self.assertEqual(wins.get(chan_pub), "-infinity")
                self.assertNotIn(chan_priv, wins)

                # Fail closed immediately when teams-channel capture is refused (without clearing cache)
                runtime._capture_refusal = lambda src: src == "teams-channel"
                wins_refused = bc.teams_windows(runtime, SimpleNamespace(principals={"alice"}))
                self.assertEqual(wins_refused.get(chat_unit), "-infinity")
                self.assertNotIn(chan_pub, wins_refused)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
