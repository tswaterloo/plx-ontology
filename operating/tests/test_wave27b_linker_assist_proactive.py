"""Wave 27B-1 unit & integration tests (non-gated fixes for Release #6):
1. SourceMirror._sync_lineage lineage_reclassification capture & delta.py portal_changes propagation
2. Assist matters 30d staleness auto-retire, single-owner task anti-fanout, finance CC routing,
   assist_plan call/delegate/escalate acts & existing-Planner-task create_task guard,
   assist_workflows empty-active short-circuit & statement_timeout/lock_timeout
3. assist_readings candidates_sql materialized CTE + LATERAL index-only lookup
4. proactive_incremental & deploy/spark/proactive_inc.sh stale capture copy watermark guard
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from integrations.source_mirror import AudienceMap, SourceMirror, main as mirror_main
from integrations.workbench_read_api import WorkbenchReadApiClient
from integrations.tests.test_source_mirror import ALL, BASE, KEY, OPS
from integrations.tests.test_source_mirror_sync import ScriptedFake
from ontology import delta as onto_delta
from ontology.project import MirrorCaptures
from operating import assist_matters as am
from operating import assist_plan as ap
from operating import assist_readings as ar
from operating import assist_workflows as aw
from operating import proactive_incremental as pi
from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = dt.datetime(2026, 12, 4, 15, 0, tzinfo=dt.timezone.utc)


class SourceMirrorLineagePropagationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db_path = self.dir / "source-mirror.sqlite"
        self.now = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone.utc)
        self.fake = ScriptedFake()
        self.fake.catalog = {
            "public.app_sales_order": {
                "columns": ["id", "order_number", "po_reference", "custom_fields", "updated_at"],
                "key": ["id"],
                "domain": "orders",
                "since": {"column": "updated_at", "mode": "timestamp-utc"},
            }
        }
        self.fake.tables = {
            "public.app_sales_order": [
                {
                    "id": "fm-so-57",
                    "order_number": "SO-FM-57",
                    "po_reference": "PO 242",
                    "custom_fields": {},
                    "updated_at": "2026-12-01T10:00:00",
                },
                {
                    "id": "cuid-100",
                    "order_number": "SO-100",
                    "po_reference": "PO 999",
                    "custom_fields": {},
                    "updated_at": "2026-12-01T10:00:00",
                },
            ]
        }

    def _open_mirror(self, rules, *, client=True):
        cli = WorkbenchReadApiClient(BASE, KEY, fetch=self.fake) if client else None
        return SourceMirror(
            self.db_path, cli, ALL, lineage_rules=rules, clock=lambda: self.now, retry_delay_seconds=0
        )

    def _relation_change_n(self, rel: str) -> int:
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            row = conn.execute(
                "SELECT n FROM relation_change WHERE relation = ?", (rel,)
            ).fetchone()
            return int(row[0]) if row else 0

    def test_sync_lineage_emits_relation_change_and_moves_relation_marks(self):
        old_rules = [
            {
                "id": "gold_no_origin_marker",
                "relations": ["public.app_*"],
                "lineage": "gold_native_staging",
            }
        ]
        m1 = self._open_mirror(old_rules)
        m1.sync(OPS)
        rows_before = m1.rows(OPS, "public.app_sales_order", max_staleness=3600)["rows"]
        self.assertEqual(
            {r["row"]["id"]: r["lineage"] for r in rows_before},
            {"fm-so-57": "gold_native_staging", "cuid-100": "gold_native_staging"},
        )
        m1.close()

        rc_before = self._relation_change_n("public.app_sales_order")
        with contextlib.closing(MirrorCaptures(self.db_path)) as cap:
            list(cap.records(["public.app_sales_order"])["public.app_sales_order"])
            marks_before = cap.relation_marks(["public.app_sales_order"])
            fp_before = cap.fingerprint(["public.app_sales_order"])

        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cap_before = conn.execute(
                "SELECT MAX(capture_id) FROM row_current WHERE relation = 'public.app_sales_order'"
            ).fetchone()[0]

        new_rules = [
            {
                "id": "sales_order_legacy_fm_id",
                "relations": ["public.app_sales_order"],
                "when": [["id", "prefix", "fm-so-"]],
                "lineage": "gold_etl_from_fm",
            },
            {
                "id": "gold_no_origin_marker",
                "relations": ["public.app_*"],
                "lineage": "gold_native_staging",
            },
        ]
        m2 = self._open_mirror(new_rules, client=False)
        report = m2.reclassify_lineage(["public.app_sales_order"], include_keys=True)
        m2.close()

        rel_rep = report["relations"]["public.app_sales_order"]
        self.assertEqual(rel_rep["rows_changed"], 1)
        self.assertEqual(rel_rep["current_keys_changed"], 1)
        self.assertEqual(rel_rep["current_keys"], ['{"id":"fm-so-57"}'])
        self.assertIsNotNone(rel_rep["capture_id"])
        self.assertGreater(rel_rep["capture_id"], cap_before)
        rc_after = self._relation_change_n("public.app_sales_order")
        self.assertGreater(rc_after, rc_before)

        with contextlib.closing(MirrorCaptures(self.db_path)) as cap:
            list(cap.records(["public.app_sales_order"])["public.app_sales_order"])
            marks_after = cap.relation_marks(["public.app_sales_order"])
            fp_after = cap.fingerprint(["public.app_sales_order"])
        self.assertNotEqual(marks_before, marks_after)
        self.assertNotEqual(fp_before, fp_after)

        # Verify ontology/delta.py:portal_changes() discovers the reclassified row
        # and does NOT suppress it as a Portal ETL restamp!
        class _FakeBase:
            built_at = "2026-12-04T12:00:00Z"
            freshness = {"portal_api": {"public.app_sales_order": {"last_refresh_at": "2026-12-04T12:00:00Z"}}}
            def mark(self, source, relation):
                return cap_before if (source == "portal_api" and relation == "public.app_sales_order") else None

        class _FakePlan:
            by_relation = {("portal_api", "public.app_sales_order"): ("portal.app_sales_order",)}
            def relations(self, source):
                return {"public.app_sales_order"} if source == "portal_api" else set()
            def read_paths(self, bid):
                return {"id", "order_number", "po_reference", "custom_fields.source"}

        state = onto_delta.State(self.dir / "delta-state.sqlite")
        self.addCleanup(state.close)
        added = onto_delta.portal_changes(self.db_path, _FakeBase(), state, _FakePlan())
        self.assertEqual(added, 1)
        changed_rows = [
            (s, json.loads(k))
            for s, k in state.conn.execute("SELECT source, key FROM changed ORDER BY source, key").fetchall()
        ]
        self.assertEqual(
            changed_rows,
            [("portal_api", ["public.app_sales_order", '{"id":"fm-so-57"}'])],
        )

        # Re-running with identical rules is a no-op and does not bump relation_change again.
        m3 = self._open_mirror(new_rules, client=False)
        again = m3.reclassify_lineage(["public.app_sales_order"])
        m3.close()
        self.assertEqual(again["total_rows_changed"], 0)
        self.assertEqual(self._relation_change_n("public.app_sales_order"), rc_after)

    def test_sync_lineage_cli_runs_offline_and_fails_fast_on_missing_db(self):
        missing_db = self.dir / "does-not-exist.sqlite"
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc_missing = mirror_main(["sync-lineage", "--db", str(missing_db)])
        self.assertEqual(rc_missing, 2)
        self.assertFalse(missing_db.exists())

        old_rules = [
            {"id": "gold_no_origin_marker", "relations": ["public.app_*"], "lineage": "gold_native_staging"}
        ]
        m = self._open_mirror(old_rules)
        m.sync(OPS)
        m.close()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mirror_main([
                "sync-lineage", "--db", str(self.db_path),
                "--relation", "public.app_sales_order", "--include-keys",
            ])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["total_rows_changed"], 1)
        self.assertEqual(
            payload["relations"]["public.app_sales_order"]["current_keys"],
            ['{"id":"fm-so-57"}'],
        )
        self.assertIsNotNone(payload["relations"]["public.app_sales_order"]["capture_id"])


class AssistPlanWave27BTests(unittest.TestCase):
    def test_call_delegate_escalate_acts_are_first_class_and_db_safe(self):
        for act in ("call", "delegate", "escalate"):
            self.assertIn(act, ap.ACTS)
            self.assertIn(ap._db_next_act(act), ap._DB_NEXT_ACTS)
        raw = json.dumps({
            "acts": [{"act": "phone_call", "about": "Call vendor on WhatsApp about PO ETA"}],
            "why": "The vendor explicitly asked for a quick phone call.",
        })
        got = ap.parse(raw)
        self.assertEqual(got["status"], "planned")
        self.assertEqual(got["plan"]["acts"][0]["act"], "call")
        self.assertEqual(ap._db_next_act(got["plan"]["acts"][0]["act"]), "new_message")

    def test_existing_planner_task_never_proposes_create_task(self):
        matter = {
            "matter_id": "m-pt-1",
            "kind": "task",
            "subject_key": "PlannerTask:meetings.planner:task-42",
            "detail": "Planner task in Production Plan",
            "sources": {"records": ["PlannerTask:meetings.planner:task-42"]},
        }
        raw = json.dumps({
            "acts": [
                {
                    "act": "system_write",
                    "about": "Create task in Planner for batch check",
                    "system": {
                        "system": "planner",
                        "operation": "create_task",
                        "plan_name": "Production Plan",
                        "record": "task-42",
                    },
                }
            ],
            "why": "Track progress in Planner.",
        })
        got = ap.parse(raw, matter=matter)
        self.assertEqual(got["status"], "planned")
        acts = got["plan"]["acts"]
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0]["system"]["system"], "planner")
        self.assertEqual(acts[0]["system"]["operation"], "update_task")
        self.assertEqual(acts[0]["system"]["canonical_key"], "planner::update_task")
        self.assertEqual(acts[0]["system"]["adapter_operation"], "task_update")
        self.assertEqual(acts[0]["system"].get("plan_name"), "Production")
        self.assertIn("NEVER propose", ap.PROMPT)
        self.assertIn("NEVER propose", ap.HEAD)
        # Non-list sources.records must not crash or false-match
        self.assertFalse(ap.is_existing_planner_task({
            "kind": "task",
            "subject_key": "Task:other",
            "detail": "MC task",
            "sources": {"records": "PlannerTask:string-not-list"},
        }))


class AssistWorkflowsWave27BTests(unittest.TestCase):
    def test_tick_short_circuits_immediately_when_zero_active_workflows(self):
        class FakeCursor:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

        class FakePG:
            def __init__(self):
                self.queries: list[str] = []

            def execute(self, sql, params=None):
                self.queries.append(str(sql))
                return FakeCursor([])

        pg = FakePG()
        with mock.patch.object(aw, "_job_states") as mock_jobs, \
                mock.patch.object(aw, "_load_teams_chat_acls") as mock_teams:
            counts = aw.tick(pg, now=NOW, state_dir="/tmp/nonexistent")
        self.assertEqual(counts["checked"], 0)
        self.assertEqual(counts["fired"], 0)
        self.assertEqual(len(pg.queries), 1)
        mock_jobs.assert_not_called()
        mock_teams.assert_not_called()

    def test_main_sets_explicit_statement_and_lock_timeouts(self):
        executed: list[str] = []

        class FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                executed.append(str(sql))
                return mock.MagicMock(fetchall=lambda: [])

        fake_psycopg = mock.MagicMock()
        fake_psycopg.connect.return_value = FakeConn()
        with mock.patch.dict("sys.modules", {"psycopg": fake_psycopg}), \
                mock.patch("operating.pg.config.dsn", return_value="postgresql:///test"), \
                mock.patch.object(aw, "tick", return_value={"checked": 0, "fired": 0}), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = aw.main(["tick"])
        self.assertEqual(rc, 0)
        self.assertTrue(any(f"statement_timeout = {aw.MAIN_STATEMENT_TIMEOUT_MS}" in q for q in executed))
        self.assertTrue(any(f"lock_timeout = {aw.MAIN_LOCK_TIMEOUT_MS}" in q for q in executed))


class AssistReadingsSqlTests(unittest.TestCase):
    def test_candidates_sql_uses_materialized_cte_and_lateral_limit_1(self):
        sql = ar.candidates_sql("biz", "emails")
        self.assertIn("WITH p AS MATERIALIZED", sql)
        self.assertIn("LEFT JOIN LATERAL", sql)
        self.assertIn("ORDER BY ov.recorded_at ASC LIMIT 1", sql)
        self.assertNotIn("SELECT min(v.recorded_at)", sql)


@unittest.skipIf(psycopg is None, "psycopg is not installed")
class AssistMattersAndReadingsPgWave27BTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)

    def setUp(self):
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        from operating.pg.migrate import MIGRATIONS_DIR
        p = self.pg
        p.execute(
            "DROP SCHEMA IF EXISTS assist CASCADE; DROP SCHEMA IF EXISTS biz CASCADE; "
            "DROP SCHEMA IF EXISTS ontology CASCADE; CREATE SCHEMA biz; CREATE SCHEMA ontology"
        )
        for stmt in ar.ddl() + ar.several():
            p.execute(stmt)
        p.execute((MIGRATIONS_DIR / "0063_assist_work.sql").read_text(encoding="utf-8"))
        p.execute("""
            CREATE TABLE biz.staff (
                person_id text, name text, email text, department text, title text
            );
            CREATE TABLE biz.mailbox_owners (mailbox text, addrs text[]);
            CREATE TABLE biz.emails (
                handle text, message_id text, thread text, mailbox text, sender text,
                sender_domain text, to_addresses text[], cc_addresses text[],
                subject text, received_at timestamptz, owner_role text,
                customers text[], is_bulk boolean, bulk_sender boolean,
                audience_keys text[], rec_marks text[], object_ids text[],
                ai_ok boolean DEFAULT true, excluded boolean DEFAULT false, ver bigint DEFAULT 1
            );
            CREATE TABLE biz.teams_messages (
                handle text, chat text, sender text, created_at timestamptz,
                subject text, customers text[], audience_keys text[],
                rec_marks text[], object_ids text[],
                ai_ok boolean DEFAULT true, excluded boolean DEFAULT false, ver bigint DEFAULT 1
            );
            CREATE TABLE ontology.people_excluded_objects (object_id text PRIMARY KEY);
            CREATE TABLE biz.alerts (
                rule text, handle text, topic text, concerns text, mailbox text,
                why text, since timestamptz, state text, kind text
            );
            CREATE TABLE ontology.objects (
                object_id text, object_type text, binding_id text,
                audience_key text, first_recorded_at text,
                missing_from_source_since text, native_key text
            );
            CREATE TABLE ontology.object_values (
                object_id text, property text, value text, markings text, superseded_at text
            );
            CREATE TABLE ontology.object_versions (
                ver bigint PRIMARY KEY, object_id text NOT NULL, l1_handle text NOT NULL,
                digest text NOT NULL, lineage text NOT NULL, markings text NOT NULL,
                recorded_at text NOT NULL, superseded_at text
            );
            CREATE INDEX object_versions_by_object ON ontology.object_versions (object_id, recorded_at);
        """)
        for name in (
            "0065_assist_api.sql",
            "0073_assist_items_view_columns.sql",
            "0076_assist_activity.sql",
            "0098_assist_mail_handle_groups.sql",
            "0104_assist_work_types.sql",
        ):
            mig = MIGRATIONS_DIR / name
            if mig.exists():
                p.execute(mig.read_text(encoding="utf-8"))
        am._PG_STAFF_CACHE.clear()

    def test_single_owner_task_anti_fanout_and_30d_task_aging(self):
        for pid, name, email in (
            ("p-1", "Alice", "alice@ours.example"),
            ("p-2", "Bob", "bob@ours.example"),
            ("p-3", "Carol", "carol@ours.example"),
            ("p-4", "Dave", "dave@ours.example"),
            ("p-5", "Eve", "eve@ours.example"),
        ):
            self.pg.execute(
                "INSERT INTO biz.staff VALUES (%s, %s, %s, 'Operations', 'Coordinator')",
                (pid, name, email),
            )
        # Task 1: 5 assignees, recent -> only 1 matter on p-1 (4 suppressed!)
        self.pg.execute(
            "INSERT INTO ontology.objects (object_id, object_type, binding_id, audience_key, first_recorded_at) "
            "VALUES ('PlannerTask:p:t1', 'PlannerTask', 'meetings.planner', 'meetings:p', %s)",
            ((NOW - dt.timedelta(days=2)).isoformat(),),
        )
        for prop, val in (
            ("title", "Prepare batch release"),
            ("plan_title", "Ops Plan"),
            ("assignees", json.dumps(["p-1", "p-2", "p-3", "p-4", "p-5"])),
            ("created_at", (NOW - dt.timedelta(days=2)).isoformat()),
        ):
            self.pg.execute(
                "INSERT INTO ontology.object_values (object_id, property, value, markings) VALUES (%s, %s, %s, '[]')",
                ("PlannerTask:p:t1", prop, val),
            )
        # Task 2: >30d old with no future due_at -> aged out, NOT opened!
        self.pg.execute(
            "INSERT INTO ontology.objects (object_id, object_type, binding_id, audience_key, first_recorded_at) "
            "VALUES ('PlannerTask:p:t-old', 'PlannerTask', 'meetings.planner', 'meetings:p', %s)",
            ((NOW - dt.timedelta(days=45)).isoformat(),),
        )
        for prop, val in (
            ("title", "Old September task"),
            ("assignees", json.dumps(["p-2"])),
            ("created_at", (NOW - dt.timedelta(days=45)).isoformat()),
        ):
            self.pg.execute(
                "INSERT INTO ontology.object_values (object_id, property, value, markings) VALUES (%s, %s, %s, '[]')",
                ("PlannerTask:p:t-old", prop, val),
            )
        out = am.cycle(self.pg, now=NOW, environ={})
        self.assertEqual(out["tasks"]["task_fanout_suppressed"], 4)
        self.assertEqual(out["tasks"]["aged_out_tasks"], 1)
        rows = self.pg.execute(
            "SELECT owner_person, subject_key, state, sources FROM assist.matters WHERE kind = 'task'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1], rows[0][2]), ("p-1", "PlannerTask:p:t1", "open"))
        self.assertEqual(rows[0][3]["also_assignees"], ["p-2", "p-3", "p-4", "p-5"])

    def test_finance_ar_ap_chase_skips_it_cc_when_finance_owner_on_thread(self):
        self.pg.execute(
            "INSERT INTO biz.staff VALUES "
            "('p-ar', 'Mia AR', 'ar@ours.example', 'Finance', 'Accounts Receivable Specialist'),"
            "('p-it', 'Sam IT', 'it@ours.example', 'IT', 'Software Engineer')"
        )
        self.pg.execute(
            "INSERT INTO biz.mailbox_owners VALUES ('p-ar', ARRAY['ar@ours.example']), ('p-it', ARRAY['it@ours.example'])"
        )
        at = NOW - dt.timedelta(hours=2)
        self.pg.execute(
            "INSERT INTO biz.emails VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'to', '{}', false, false, "
            "ARRAY['mail:p-ar'], ARRAY['[]'], ARRAY['Email:1'])",
            (
                "graph-mail://p-ar/m1@v1", "m1", "th-ar-1", "p-ar", "ap@customer.example",
                "customer.example", ["ar@ours.example"], ["it@ours.example"],
                "Overdue invoice #4401 payment status", at,
            ),
        )
        self.pg.execute(
            "INSERT INTO assist.readings (source, message_key, handles, thread_key, said_at, read_ver, "
            "needs_act, act, act_class, summary, quote, status, actor_person, also_persons, actor_basis) "
            "VALUES ('emails', 'm1', ARRAY['graph-mail://p-ar/m1@v1'], 'th-ar-1', %s, %s, true, "
            "'Follow up on overdue invoice payment', 'reply', 'Overdue invoice payment chase', "
            "'When will invoice #4401 payment be wired?', 'ok', 'p-ar', ARRAY['p-it'], 'address')",
            (at, ar.READ_VER),
        )
        out = am.cycle(self.pg, now=NOW, environ={})
        self.assertEqual(out["readings"]["finance_role_skipped"], 1)
        owners = [
            r[0]
            for r in self.pg.execute(
                "SELECT owner_person FROM assist.matters WHERE kind = 'conversation' AND state = 'open'"
            ).fetchall()
        ]
        self.assertEqual(owners, ["p-ar"])

    def test_finance_chase_inverted_staff_addrs_cc_only_and_primary_in_also_persons(self):
        self.pg.execute(
            "INSERT INTO biz.staff VALUES "
            "('p-ar', 'Mia AR', 'ar@ours.example', 'Finance', 'Accounts Receivable Specialist'),"
            "('p-ops', 'Alex Ops', 'ops@ours.example', 'Operations', 'Operations Coordinator'),"
            "('p-lead', 'Pat Lead', 'lead@ours.example', 'Operations', 'Operations Manager')"
        )
        self.pg.execute(
            "INSERT INTO biz.mailbox_owners VALUES "
            "('p-ar', ARRAY['ar@ours.example']), "
            "('p-ops', ARRAY['ops@ours.example']), "
            "('p-lead', ARRAY['lead@ours.example'])"
        )
        at = NOW - dt.timedelta(hours=2)
        # Case A: Finance is ONLY on To: (NOT actor_person or also_persons), and an operational
        # non-finance staffer (NOT in non_op_ids, NOT in also_persons — they are actor_person!)
        # is ONLY on CC:. Inverted _staff_addresses would fail both finance_emails and owner_emails!
        self.pg.execute(
            "INSERT INTO biz.emails VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'cc', '{}', false, false, "
            "ARRAY['mail:p-ops'], ARRAY['[]'], ARRAY['Email:cc1'])",
            (
                "graph-mail://p-ops/m-cc@v1", "m-cc", "th-ar-cc", "p-ops", "ap@customer.example",
                "customer.example", ["ar@ours.example"], ["ops@ours.example"],
                "Overdue invoice #5501 wire status", at,
            ),
        )
        self.pg.execute(
            "INSERT INTO assist.readings (source, message_key, handles, thread_key, said_at, read_ver, "
            "needs_act, act, act_class, summary, quote, status, actor_person, also_persons, actor_basis) "
            "VALUES ('emails', 'm-cc', ARRAY['graph-mail://p-ops/m-cc@v1'], 'th-ar-cc', %s, %s, true, "
            "'Chase overdue invoice payment', 'reply', 'Overdue invoice #5501 payment follow-up', "
            "'Please confirm wire date for overdue invoice #5501', 'ok', 'p-ops', '{}', 'address')",
            (at, ar.READ_VER),
        )
        # Case B: Primary operational non-finance actor_person is directly on To: AND duplicated
        # into also_persons while finance is on CC: -> MUST NOT be wrongly suppressed!
        self.pg.execute(
            "INSERT INTO biz.emails VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'to', '{}', false, false, "
            "ARRAY['mail:p-lead'], ARRAY['[]'], ARRAY['Email:to1'])",
            (
                "graph-mail://p-lead/m-to@v1", "m-to", "th-ar-to", "p-lead", "ap@customer.example",
                "customer.example", ["lead@ours.example"], ["ar@ours.example"],
                "Overdue invoice #5502 shipping hold", at,
            ),
        )
        self.pg.execute(
            "INSERT INTO assist.readings (source, message_key, handles, thread_key, said_at, read_ver, "
            "needs_act, act, act_class, summary, quote, status, actor_person, also_persons, actor_basis) "
            "VALUES ('emails', 'm-to', ARRAY['graph-mail://p-lead/m-to@v1'], 'th-ar-to', %s, %s, true, "
            "'Confirm overdue invoice hold release', 'reply', 'Overdue invoice #5502 payment hold', "
            "'Pat, can we release shipment while AR checks invoice #5502?', 'ok', "
            "'p-lead', ARRAY['p-lead'], 'address')",
            (at, ar.READ_VER),
        )
        skip = am._finance_skip_owner_keys(self.pg)
        self.assertIn("emails|m-cc|p-ops", skip)
        self.assertNotIn("emails|m-to|p-lead", skip)

        # Also test retire_misrouted_finance_matters closes pre-existing CC-only matter
        self.pg.execute(
            "INSERT INTO assist.matters (matter_id, owner_person, kind, subject_key, title, detail, "
            "state, basis_at, touched_at, sources) VALUES "
            "('m-pre-cc', 'p-ops', 'conversation', 'th-ar-cc', 'Overdue invoice #5501', "
            "'Chase overdue invoice payment', 'open', %s, %s, %s::jsonb)",
            (at, at, json.dumps({"readings": [["emails", "m-cc"]]})),
        )
        retired = am.retire_misrouted_finance_matters(self.pg)
        self.assertEqual(retired["retired"], 1)
        st, reason = self.pg.execute(
            "SELECT state, done_reason FROM assist.matters WHERE matter_id = 'm-pre-cc'"
        ).fetchone()
        self.assertEqual((st, reason), ("done", "misrouted_role"))

        # Test retire_aged_out_matters uses greatest(coalesce(touched_at, basis_at), basis_at):
        # a matter with recent basis_at (5d) but older touched_at (45d) must stay open,
        # while one with both >30d closes as aged_out.
        self.pg.execute(
            "INSERT INTO assist.matters (matter_id, owner_person, kind, subject_key, title, detail, "
            "state, basis_at, touched_at, sources) VALUES "
            "('m-recent-basis', 'p-lead', 'conversation', 'th-recent', 'Recent basis', 'd', "
            "'open', %s, %s, '{}'::jsonb),"
            "('m-truly-old', 'p-lead', 'conversation', 'th-old', 'Old', 'd', "
            "'open', %s, %s, '{}'::jsonb)",
            (
                NOW - dt.timedelta(days=5), NOW - dt.timedelta(days=45),
                NOW - dt.timedelta(days=45), NOW - dt.timedelta(days=40),
            ),
        )
        aged = am.retire_aged_out_matters(self.pg, now=NOW)
        self.assertEqual(aged["retired"], 1)
        states = dict(self.pg.execute(
            "SELECT matter_id, state FROM assist.matters WHERE matter_id IN ('m-recent-basis', 'm-truly-old')"
        ).fetchall())
        self.assertEqual(states, {"m-recent-basis": "open", "m-truly-old": "done"})

    def test_candidates_sql_lateral_matches_min_recorded_at(self):
        t0 = NOW - dt.timedelta(hours=2)
        self.pg.execute(
            "INSERT INTO ontology.object_versions (ver, object_id, l1_handle, digest, lineage, markings, recorded_at) VALUES "
            "(1, 'Email:1', 'graph-mail://m1@v1', 'd1', 'mail', '[]', '2026-12-04T10:00:00Z'),"
            "(2, 'Email:1', 'graph-mail://m1@v2', 'd2', 'mail', '[]', '2026-12-04T12:00:00Z')"
        )
        self.pg.execute(
            "INSERT INTO biz.emails VALUES "
            "('graph-mail://m1@v2', 'k1', 'th1', 'p-ann', 'x@ext.example', 'ext.example', "
            "ARRAY['ann@ours.example'], '{}', 'Subj 1', %s, 'to', '{}', false, false, ARRAY['mail:p-ann'], ARRAY['[]'], ARRAY['Email:1']),"
            "('graph-mail://m2@v1', 'k2', 'th2', 'p-ann', 'x@ext.example', 'ext.example', "
            "ARRAY['ann@ours.example'], '{}', 'Subj 2', %s, 'to', '{}', false, false, ARRAY['mail:p-ann'], ARRAY['[]'], ARRAY['Email:missing'])",
            (t0, t0 - dt.timedelta(minutes=5)),
        )
        sql = ar.candidates_sql("biz", "emails", stored=False)
        rows = self.pg.execute(
            sql,
            {
                "since": NOW - dt.timedelta(days=1),
                "until": NOW + dt.timedelta(days=1),
                "retry": NOW,
                "seen": [],
                "page": 10,
                "ours": ["ours.example"],
                "pids": [],
                "covered": 999,
            },
        ).fetchall()
        by_k = {r[0]: r[14] for r in rows}
        self.assertEqual(by_k["k1"], "2026-12-04T10:00:00Z")
        self.assertIsNone(by_k["k2"])


class ProactiveIncStaleCopyGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_capture_copy_freshness_detects_9_hour_stale_copy(self):
        box_state = self.dir / "box"
        spark_state = self.dir / "spark"
        for root in (box_state, spark_state):
            (root / "mail-capture").mkdir(parents=True)
            (root / "mail-capture" / "capture.db").write_bytes(b"db")
        now_ts = time.time()
        os.utime(box_state / "mail-capture" / "capture.db", (now_ts, now_ts))
        os.utime(spark_state / "mail-capture" / "capture.db", (now_ts - 9 * 3600, now_ts - 9 * 3600))

        box_mtimes = pi.capture_file_mtimes(box_state)
        res = pi.capture_copy_freshness(spark_state, box_mtimes=box_mtimes, max_lag_seconds=3600)
        self.assertFalse(res["fresh"])
        self.assertIn("mail-capture/capture.db", res["stale_stores"])
        self.assertGreaterEqual(res["stale_stores"]["mail-capture/capture.db"], 8 * 3600)

        # Fresh copy passes
        os.utime(spark_state / "mail-capture" / "capture.db", (now_ts - 60, now_ts - 60))
        res_ok = pi.capture_copy_freshness(spark_state, box_mtimes=box_mtimes, max_lag_seconds=3600)
        self.assertTrue(res_ok["fresh"])
        self.assertEqual(res_ok["stale_stores"], {})

    def test_capture_file_mtimes_tracks_nonempty_wal_and_inbox_triage_is_guarded(self):
        self.assertIn("inbox_triage", pi.CAPTURE_DEPENDENT_DETECTORS)
        root = self.dir / "wal_box"
        (root / "mail-capture").mkdir(parents=True)
        db = root / "mail-capture" / "capture.db"
        wal = root / "mail-capture" / "capture.db-wal"
        db.write_bytes(b"db")
        now_ts = time.time()
        os.utime(db, (now_ts - 7200, now_ts - 7200))
        # Empty 0-byte WAL must NOT override db mtime
        wal.write_bytes(b"")
        os.utime(wal, (now_ts, now_ts))
        m_empty = pi.capture_file_mtimes(root)
        self.assertAlmostEqual(m_empty["mail-capture/capture.db"], now_ts - 7200, delta=2.0)
        # Non-empty WAL with newer mtime MUST win via max(db_mtime, wal_mtime)
        wal.write_bytes(b"wal-frames")
        os.utime(wal, (now_ts, now_ts))
        m_wal = pi.capture_file_mtimes(root)
        self.assertAlmostEqual(m_wal["mail-capture/capture.db"], now_ts, delta=2.0)

    def test_apply_fold_payloads_refuses_to_advance_watermarks_when_watermark_held(self):
        from operating import proactive_engine as pe
        store = self.dir / "state" / "projection" / "ontology.sqlite"
        store.parent.mkdir(parents=True)
        store.write_bytes(b"")
        inbox = pe.inbox_path(store)
        with contextlib.closing(pe._open_inbox(inbox)) as conn:
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('digest', 'gen-1')")
            conn.execute(
                "INSERT INTO runs (run_at, as_of, store_digest, summary) VALUES "
                "('2026-12-04T00:00:00Z', '2026-12-03', 'gen-1', '{}')"
            )
            conn.commit()
        export = self.dir / "back"
        export.mkdir()
        inc_payload = {
            "inc_transport": 1,
            "generation": "gen-1",
            "stamp": "gen-1",
            "reader": "postgres",
            "print_format": pi.PRINT_FORMAT,
            "as_of": "2026-12-04",
            "moment": "2026-12-04T12:00:00+00:00",
            "prints": {"Email:new1": ["fp-1", []]},
            "taken": ["layer-1.sqlite"],
            "waiting_for_postgres": False,
            "watch_moved": [],
            "audience_keys_held": None,
            "day_completed": False,
            "failed_detectors": [],
            "capture_copy_stale": True,
            "watermark_held": True,
            "skipped_stale_capture_detectors": ["commitments", "needs_reply"],
            "feed": {
                "consumer": pi.FEED_CONSUMER,
                "state": "ok",
                "start": 100,
                "end": 120,
                "head": 120,
                "overflow": False,
                "summary": {"state": "ok", "start": 100, "end": 120},
            },
            "inbox_epoch": pe.inbox_epoch(inbox),
            "fold_files": [],
            "summary": {"state": "ran", "capture_copy_stale": True, "watermark_held": True},
        }
        (export / "inc-1.json").write_text(json.dumps(inc_payload), encoding="utf-8")

        with mock.patch.object(pe, "served_generation", return_value="gen-1"), \
                mock.patch("operating.pg.change_feed.commit_to") as mock_commit:
            applied = pi.apply_fold_payloads(store, export)
        self.assertEqual(applied["applied"], 1)
        self.assertEqual(applied["watermark_held"], 1)
        mock_commit.assert_not_called()
        with contextlib.closing(pi._open_ro(pi.changes_path(inbox))) as ch:
            self.assertIsNotNone(ch)
            assert ch is not None
            self.assertEqual(ch.execute("SELECT count(*) FROM prints").fetchone()[0], 0)
            self.assertEqual(ch.execute("SELECT count(*) FROM layers").fetchone()[0], 0)

    def test_proactive_inc_sh_passes_freshness_guard_env(self):
        script = (REPO_ROOT / "deploy" / "spark" / "proactive_inc.sh").read_text(encoding="utf-8")
        self.assertIn("PLX_PROACTIVE_INC_MAX_CAPTURE_LAG_S", script)
        self.assertIn("INC_MAX_CAPTURE_LAG_S", script)


if __name__ == "__main__":
    unittest.main()
