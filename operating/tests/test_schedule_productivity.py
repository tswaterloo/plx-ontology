"""Unit tests for operating.schedule_productivity (100% measured, pilot-free, door-guarded)."""
from __future__ import annotations

from datetime import date
import unittest

from operating.schedule_productivity import (
    MC_GOALS_URL,
    PAST_DATE_NOT_LATE_SAYS,
    build_inbound,
    build_progress,
    build_runs,
    build_schedule_productivity_overview,
    learn_production_departments,
    load_biz_schedule_inputs_from_pg,
    validate_guarded_schema,
)


class TestGuardedSchemaValidation(unittest.TestCase):
    def test_accepts_guarded_schemas_and_rejects_raw(self) -> None:
        self.assertEqual(validate_guarded_schema("biz_sql"), "biz_sql")
        self.assertEqual(validate_guarded_schema("biz_page"), "biz_page")
        self.assertEqual(validate_guarded_schema("scratch_biz_sql"), "scratch_biz_sql")
        for bad in ("", "biz", "public", "ontology", "assist", "biz_sql; DROP TABLE x", "BIZ_SQL"):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                validate_guarded_schema(bad)


class TestScheduleProductivityBuilder(unittest.TestCase):
    def test_a_rate_is_applied_only_when_usable_and_attributed(self) -> None:
        """The backlog converts what the currency audit converts (``fx_rate``): a usable rate
        that states no source (or only blanks) is never applied, and nor is a zero rate."""
        for source in (None, "", "   "):
            ov = build_schedule_productivity_overview(
                as_of=date(2026, 12, 2),
                fx_rates=[{"currency": "USD", "exchange_rate": "1.25", "invoice_date": "2026-12-01",
                           "source_systems": source}])
            self.assertIsNone(ov.open_backlog.applied_usd_to_cad_rate, source)
            self.assertEqual(ov.open_backlog.fx_rate_source, "not measured", source)
        ov = build_schedule_productivity_overview(
            as_of=date(2026, 12, 2),
            fx_rates=[{"currency": "USD", "exchange_rate": "1.25", "invoice_date": "2026-12-01",
                       "source_systems": " sage "}])
        self.assertEqual(ov.open_backlog.applied_usd_to_cad_rate, "1.250000")
        self.assertEqual(ov.open_backlog.fx_rate_as_of, "2026-12-01")

    def test_reads_pilot_pos_and_pilot_fx_rates_like_any_other(self) -> None:
        as_of = date(2026, 12, 2)
        ov = build_schedule_productivity_overview(
            as_of=as_of,
            fx_rates=[
                {"currency": "USD", "exchange_rate": "9.990000", "invoice_date": "2026-12-02",
                 "source_systems": "sage", "pilot": True},
                {"currency": "USD", "exchange_rate": "1.250000", "invoice_date": "2026-12-01",
                 "source_systems": "sage", "pilot": False},
            ],
            purchase_orders=[
                {
                    "po_number": "PO-901",
                    "supplier": "Pilot Sandbox Supplier",
                    "order_date": "2026-10-01",
                    "requested_date": "2026-10-15",
                    "status": "open",
                    "verdict": "late",
                    "days_late": 48,
                    "total": "664210.00",
                    "total_currency": "CAD",
                    "pilot": True,
                },
                {
                    "po_number": "PO-902",
                    "supplier": "Harbor Botanicals Supply",
                    "order_date": "2026-11-01",
                    "requested_date": "2026-11-20",
                    "promised_date": "2026-11-20",
                    "status": "open",
                    "verdict": "late",
                    "days_late": 12,
                    "total": "14200.00",
                    "total_currency": "USD",
                    "pilot": False,
                },
            ],
            sales_orders=[
                {
                    "order_number": "SO-1001",
                    "customer": "Summit Retail Group",
                    "order_date": "2026-11-28",
                    "required_date": "2026-12-10",
                    "status": "open",
                    "open_state": "live",
                    "value": "1000.00",
                    "value_currency": "USD",
                    "of_record": True,
                },
            ],
        )
        po_ids = [b.blocker_id for b in ov.blockers if b.category == "material_po"]
        self.assertEqual(po_ids, ["po:PO-902", "po:PO-901"])   # a pilot PO is read like any other
        # the newest stated rate applies, a pilot row's included (nothing is excluded by class)
        self.assertEqual(ov.open_backlog.applied_usd_to_cad_rate, "9.990000")
        self.assertEqual(ov.open_backlog.functional_cad_amount, "9990.00")
        self.assertFalse(any("pilot" in n.lower() for n in ov.data_notes))   # nothing is excluded

    def test_currency_order_and_honest_missing_fx_rate(self) -> None:
        as_of = date(2026, 12, 2)
        orders = [
            {
                "order_number": "SO-201",
                "customer": "Northwind Stores",
                "order_date": "2026-11-15",
                "required_date": "2026-11-25",
                "status": "open",
                "open_state": "live",
                "value": "2000.00",
                "value_currency": "USD",
                "of_record": True,
            },
            {
                "order_number": "SO-202",
                "customer": "Cascade Bath",
                "order_date": "2026-11-20",
                "required_date": None,
                "status": "open",
                "open_state": "live",
                "value": "5000.00",
                "value_currency": "CAD",
                "of_record": True,
            },
            {
                "order_number": "SO-203",
                "customer": "Riverfront Goods",
                "order_date": "2026-11-21",
                "required_date": None,
                "status": "open",
                "open_state": "live",
                "value": None,
                "value_currency": None,
                "of_record": True,
            },
        ]

        # Without a real Sage FX rate: NEVER guess functional CAD!
        ov_no_fx = build_schedule_productivity_overview(
            as_of=as_of,
            sales_orders=orders,
            fx_rates=[],
        )
        self.assertEqual(ov_no_fx.open_backlog.usd_amount, "2000.00")
        self.assertEqual(ov_no_fx.open_backlog.cad_amount, "5000.00")
        self.assertIsNone(ov_no_fx.open_backlog.functional_cad_amount)
        self.assertIsNone(ov_no_fx.open_backlog.applied_usd_to_cad_rate)
        self.assertEqual(ov_no_fx.open_backlog.fx_rate_source, "not measured")
        self.assertEqual(ov_no_fx.open_backlog.missing_fx_rate_order_count, 1)
        self.assertEqual(ov_no_fx.open_backlog.missing_required_date_count, 2)
        self.assertEqual(ov_no_fx.open_backlog.past_required_date_count, 1)
        self.assertEqual(ov_no_fx.open_backlog.missing_value_or_currency_count, 1)

        # With a real Sage USD->CAD rate: 5000 + 2000 * 1.25 = 7500.00
        ov_with_fx = build_schedule_productivity_overview(
            as_of=as_of,
            sales_orders=orders,
            fx_rates=[{"currency": "USD", "exchange_rate": "1.25", "invoice_date": "2026-12-01",
                       "source_systems": "sage"}],
        )
        self.assertEqual(ov_with_fx.open_backlog.functional_cad_amount, "7500.00")
        self.assertEqual(ov_with_fx.open_backlog.applied_usd_to_cad_rate, "1.250000")
        self.assertEqual(ov_with_fx.open_backlog.fx_rate_as_of, "2026-12-01")
        self.assertEqual(ov_with_fx.open_backlog.missing_fx_rate_order_count, 0)

    def test_throughput_7d_vs_prior_7d_and_batch_holds_exclude_cancelled(self) -> None:
        as_of = date(2026, 12, 2)
        ov = build_schedule_productivity_overview(
            as_of=as_of,
            sales_orders=[
                # Opened in current 7d [2026-11-26..2026-12-02]
                {"order_number": "SO-1", "order_date": "2026-11-27", "status": "open", "open_state": "live"},
                # Opened in prior 7d [2026-11-19..2026-11-25], closed in current 7d
                {"order_number": "SO-2", "order_date": "2026-11-20", "status": "closed", "last_activity": "2026-11-30"},
                # Closed in prior 7d
                {"order_number": "SO-3", "order_date": "2026-11-10", "status": "closed", "last_activity": "2026-11-21"},
            ],
            batches=[
                # The Portal states On-Hold on every batch until QC releases it: an unmade
                # batch saying On-Hold is open plan, never a QC hold.
                {"batch_code": "B1", "status": "Allocated", "on_hold": True, "scheduled_date": "2026-12-04"},
                {"batch_code": "B2", "status": "Committed", "on_hold": False, "scheduled_date": "2026-12-03"},
                {"batch_code": "B3", "status": "Realized", "on_hold": True, "realized_date": "2026-11-28"},
                {"batch_code": "B4", "status": "Cancelled", "on_hold": True},  # MUST NOT count!
                {"batch_code": "B5", "status": "Realized", "on_hold": False},
                # Made two years ago and never released: an older hold, not an active one.
                {"batch_code": "B6", "status": "Realized", "on_hold": True, "realized_date": "2024-12-20"},
                # Planned months ago and never made: a stale plan row, not open work.
                {"batch_code": "B7", "status": "Allocated", "on_hold": True, "scheduled_date": "2026-08-01"},
                # One copy says On-Hold, another records the QC release: released, not held.
                {"batch_code": "B8", "status": "Generated", "on_hold": True, "realized_date": "2026-11-17",
                 "released_date": "2026-11-17"},
            ],
            mc_projects=[{"record_id": "PRJ-1", "fields": {"project_id": "PRJ-1", "name": "Floor Operations"}}],
            mc_buckets=[{"record_id": "BKT-1", "fields": {"bucket_id": "BKT-1", "project": "PRJ-1", "name": "Line 1"}}],
            tasks=[
                {
                    "type": "MCTask",
                    "record_id": "TASK-101",
                    "record_date": "2026-11-28",
                    "fields": {"task_id": "TASK-101", "title": "Close run sheet", "stage": "merged", "bucket": "BKT-1", "completed_at": "2026-12-01"},
                },
                {
                    "type": "MCTask",
                    "record_id": "TASK-102",
                    "record_date": "2026-11-15",
                    "fields": {"task_id": "TASK-102", "title": "Calibrate mixer", "stage": "progress", "bucket": "BKT-1", "due_date": "2026-11-22"},
                },
                {
                    "type": "PlannerTask",
                    "record_id": "p-1",
                    "fields": {"id": "p-1", "title": "Batch release check", "plan_id": "plan-qa", "plan_title": "QA Board", "percent_complete": 100, "created_at": "2026-11-20", "completed_at": "2026-11-24"},
                },
                {
                    "type": "PlannerTask",
                    "record_id": "p-2",
                    "fields": {"id": "p-2", "title": "Micro swab review", "plan_id": "plan-qa", "plan_title": "QA Board", "percent_complete": 0, "created_at": "2026-11-29", "due_at": "2026-11-30"},
                },
            ],
        )
        self.assertEqual(ov.mc_goals_url, MC_GOALS_URL)
        self.assertEqual(ov.throughput.sales_orders.opened_7d, 1)
        self.assertEqual(ov.throughput.sales_orders.opened_prior_7d, 1)
        self.assertEqual(ov.throughput.sales_orders.closed_7d, 1)
        self.assertEqual(ov.throughput.sales_orders.closed_prior_7d, 1)
        self.assertEqual(ov.throughput.production.open_batches, 2)  # B1 + B2
        self.assertEqual(ov.throughput.production.active_holds, 1)  # B3 only: made and not released
        self.assertEqual(ov.throughput.production.older_holds, 1)  # B6
        self.assertEqual(ov.throughput.production.stale_unmade_batches, 1)  # B7
        self.assertEqual(ov.throughput.tasks.closed_7d, 1)
        self.assertEqual(ov.throughput.tasks.closed_prior_7d, 1)
        self.assertEqual(ov.throughput.tasks.opened_7d, 2)  # TASK-101 + p-2
        self.assertEqual(ov.throughput.tasks.opened_prior_7d, 1)  # p-1

    def test_missing_sources_report_null_and_not_measured(self) -> None:
        ov = build_schedule_productivity_overview(
            as_of=date(2026, 12, 2),
            matters_measured=False,
        )
        self.assertIsNone(ov.throughput.tasks.closed_7d)
        self.assertEqual(ov.throughput.tasks.note, "not measured")
        self.assertIsNone(ov.throughput.sales_orders.closed_7d)
        self.assertEqual(ov.throughput.sales_orders.note, "not measured")
        self.assertIsNone(ov.throughput.production.open_batches)
        self.assertEqual(ov.throughput.production.note, "not measured")
        self.assertFalse(ov.blocker_summary.matters_measured)
        self.assertEqual(ov.blocker_summary.matters_note, "not measured")

    def test_matters_exclude_mc_approvals_rank_oldest_first_and_group_departments(self) -> None:
        as_of = date(2026, 12, 2)
        ov = build_schedule_productivity_overview(
            as_of=as_of,
            staff=[
                {"name": "Alex Chen", "department": "Purchasing", "email": "achen@example.com", "person_id": "p-1"},
                {"name": "Morgan Lee", "department": "Quality Assurance", "email": "mlee@example.com", "person_id": "p-2"},
            ],
            matters=[
                {
                    "matter_id": "m-app-1",
                    "owner_person": "p-1",
                    "kind": "approval",  # MUST be excluded (business rule D2)
                    "state": "open",
                    "title": "PR merge approval",
                    "basis_at": "2026-10-01T10:00:00Z",
                },
                {
                    "matter_id": "m-wait-old",
                    "owner_person": "p-1",
                    "kind": "wait",
                    "state": "open",
                    "subject_key": "thread-1",
                    "title": "Waiting on COA from supplier",
                    "counterpart": "Harbor Botanicals Supply",
                    "basis_at": "2026-10-20T10:00:00Z",
                    "opened_at": "2026-10-20T10:00:00Z",
                    "handles": ["graph-mail://demo/msg-1"],
                    "source": "emails",
                },
                {
                    "matter_id": "m-task-mc",
                    "owner_person": "p-2",
                    "kind": "task",
                    "state": "open",
                    "subject_key": "TASK-7711",
                    "title": "Finish stability review",
                    "basis_at": "2026-11-25T10:00:00Z",
                    "opened_at": "2026-11-25T10:00:00Z",
                    "handles": ["mc://demo/tasks/TASK-7711"],
                },
                {
                    "matter_id": "m-done-1",
                    "owner_person": "p-1",
                    "kind": "wait",
                    "state": "done",
                    "basis_at": "2026-11-20T10:00:00Z",
                    "opened_at": "2026-11-20T10:00:00Z",
                    "done_at": "2026-12-01T10:00:00Z",
                },
            ],
        )
        # Approval excluded; within one impact class the most recent activity ranks first
        # (age alone pushed long-dead items to the top), so the 7d task precedes the 43d wait.
        self.assertEqual([b.blocker_id for b in ov.blockers], ["matter:m-task-mc", "matter:m-wait-old"])
        wait = ov.blockers[1]
        self.assertEqual(wait.age_days, 43)
        self.assertEqual(wait.severity, "critical")
        self.assertEqual(wait.owner_name, "Alex Chen")
        self.assertEqual(wait.owner_department, "Purchasing")
        self.assertIn("/source?handle=", wait.open_url)
        self.assertEqual(ov.blockers[0].external_url, "https://mc.plxcustomer.io/tasks/TASK-7711")
        self.assertEqual(ov.blockers[0].external_label, "Open in Mission Control")

        dept_map = {a.area_name: a for a in ov.areas if a.area_kind == "department"}
        self.assertIn("Purchasing", dept_map)
        self.assertEqual(dept_map["Purchasing"].open_blockers, 1)
        self.assertEqual(dept_map["Purchasing"].closed_7d, 1)
        self.assertEqual(dept_map["Purchasing"].oldest_blocker_days, 43)

    def test_nothing_outstanding_legacy_orders_excluded_from_late_blockers(self) -> None:
        as_of = date(2026, 12, 2)
        ov = build_schedule_productivity_overview(
            as_of=as_of,
            sales_orders=[
                {
                    "order_number": "SO-OLD-2018",
                    "customer": "Legacy Client",
                    "order_date": "2018-03-01",
                    "required_date": "2018-03-25",
                    "status": "open",
                    "open_state": "nothing_outstanding",
                    "value": "0.00",
                    "value_currency": "CAD",
                    "of_record": True,
                },
                {
                    "order_number": "SO-STALE-2022",
                    "customer": "Dormant Client",
                    "order_date": "2022-07-01",
                    "required_date": "2022-07-25",
                    "status": "open",
                    "open_state": "stale",
                    "value": "900.00",
                    "value_currency": "CAD",
                    "of_record": True,
                },
                {
                    "order_number": "SO-LIVE-2026",
                    "customer": "Active Client",
                    "order_date": "2026-11-10",
                    "required_date": "2026-11-25",
                    "status": "open",
                    "open_state": "live",
                    "value": "4500.00",
                    "value_currency": "CAD",
                    "of_record": True,
                },
            ],
        )
        self.assertEqual(ov.open_backlog.nothing_outstanding_count, 1)
        self.assertEqual(ov.open_backlog.stale_orders_count, 0)   # 12-08: no stale verdict
        self.assertEqual(ov.open_backlog.past_required_date_count, 2)
        late_ids = [b.blocker_id for b in ov.blockers if b.category == "late_order"]
        stale_ids = [b.blocker_id for b in ov.stale_blockers if b.category == "late_order"]
        # Live 2026 orders are active; the stale 2022 row moves to the stale group (kept,
        # never ranked with live work); nothing_outstanding is excluded from both.
        self.assertEqual(late_ids, ["so:SO-LIVE-2026"])
        self.assertEqual(stale_ids, ["so:SO-STALE-2022"])

    def test_planner_complete_bucket_tasks_excluded_from_overdue_blockers(self) -> None:
        as_of = date(2026, 12, 2)
        ov = build_schedule_productivity_overview(
            as_of=as_of,
            tasks=[
                {
                    "type": "PlannerTask",
                    "record_id": "p-done-bucket",
                    "fields": {
                        "id": "p-done-bucket",
                        "title": "Legacy 2021 SOW task",
                        "plan_id": "plan-fa",
                        "plan_title": "F/A",
                        "bucket_name": "COMPLETE",
                        "percent_complete": 0,
                        "due_at": "2021-05-17",
                    },
                },
                {
                    "type": "PlannerTask",
                    "record_id": "p-active",
                    "fields": {
                        "id": "p-active",
                        "title": "Active line change",
                        "plan_id": "plan-ops",
                        "plan_title": "Ops Board",
                        "bucket_name": "In Progress",
                        "percent_complete": 50,
                        "due_at": "2026-11-28",
                    },
                },
            ],
        )
        task_ids = [b.blocker_id for b in ov.blockers if b.category == "overdue_task"]
        self.assertEqual(task_ids, ["planner:p-active"])


class ScheduleJesseViewTest(unittest.TestCase):
    """The production manager's view: impact ranking, stale group, QC holds, runs,
    orders at risk and inbound supply."""

    AS_OF = date(2026, 12, 2)  # a Wednesday: this week is 11-30..12-06, next ends 12-13
    STAFF = [
        {"name": "Jesse Vieira", "department": "Production", "email": "jesse@example.com", "person_id": "p-j"},
        {"name": "Pooja Kelkar", "department": "Production", "email": "pooja@example.com", "person_id": "p-p"},
        {"name": "Nichole Brillantes", "department": "QA/QC", "email": "nichole@example.com", "person_id": "p-n"},
        {"name": "Stefan Andre", "department": "QA/QC", "email": "stefan@example.com", "person_id": "p-s"},
        {"name": "Dana Market", "department": "Marketing", "email": "dana@example.com", "person_id": "p-m"},
        {"name": "Luis Ortega", "department": "QA/QC", "email": "luis.o@example.com", "person_id": "p-l1"},
        {"name": "Luis Moreno", "department": "Production", "email": "luis.m@example.com", "person_id": "p-l2"},
        {"name": "Ross Buyer", "department": "Customer Service", "email": "ross@example.com", "person_id": "p-r"},
        {"name": "Cara Service", "department": "Customer Service", "email": "cara@example.com", "person_id": "p-c"},
    ]
    PEOPLE = [{"who": "jesse", "n": 50}, {"who": "pooja", "n": 20}, {"who": "nichole", "n": 30},
              {"who": "stefan", "n": 10}]

    def test_production_departments_are_learned_and_ambiguous_names_fail_closed(self) -> None:
        depts, weights, ids = learn_production_departments(
            [
                *self.PEOPLE,
                {"who": "ross", "n": 25},  # the one buyer in Customer Service counts alone
                {"who": "luis", "n": 500},  # two staff named Luis: never guessed
                {"who": "dana", "n": 1},  # 1 of 136 resolved mentions: under the 2% share
                {"who": "someone-unknown", "n": 40},
            ],
            self.STAFF,
        )
        self.assertEqual(depts, ["Production", "QA/QC"])
        self.assertEqual(weights, {"Production": 70, "QA/QC": 40})
        # Every Production and QA/QC person, plus Ross alone; never Cara or Dana.
        self.assertEqual(ids, frozenset({"p-j", "p-p", "p-l2", "p-n", "p-s", "p-l1", "p-r"}))

    def test_stale_items_leave_the_ranking_and_production_work_ranks_first(self) -> None:
        ov = build_schedule_productivity_overview(
            as_of=self.AS_OF,
            staff=self.STAFF,
            production_people=[{"who": "jesse", "n": 10}, {"who": "pooja", "n": 5}],
            tasks=[
                {"type": "PlannerTask", "record_id": "seo", "fields": {
                    "id": "seo", "title": "On Page SEO Improvements", "plan_id": "mk", "plan_title": "Marketing",
                    "percent_complete": 0, "created_at": "2021-04-01", "due_at": "2021-05-01",
                    "assignees": "dana@example.com"}},
            ],
            matters=[
                {"matter_id": "m-mkt", "owner_person": "p-m", "kind": "wait", "state": "open",
                 "title": "Waiting on ad proofs", "basis_at": "2026-12-01T10:00:00Z"},
                {"matter_id": "m-prod", "owner_person": "p-j", "kind": "promise", "state": "open",
                 "title": "Send Three Ships ETA", "basis_at": "2026-11-20T10:00:00Z"},
                # The same team task held by two people counts once.
                {"matter_id": "m-team-1", "owner_person": "p-j", "kind": "task", "state": "open",
                 "subject_key": "viscosity-std", "title": "Replace viscosity standard", "basis_at": "2026-11-25T10:00:00Z"},
                {"matter_id": "m-team-2", "owner_person": "p-n", "kind": "task", "state": "open",
                 "subject_key": "viscosity-std", "title": "Replace viscosity standard", "basis_at": "2026-11-25T10:00:00Z"},
                # An open thread with no ask in it is not a blocker.
                {"matter_id": "m-conv", "owner_person": "p-j", "kind": "conversation", "state": "open",
                 "title": "Hello", "basis_at": "2026-12-01T10:00:00Z"},
            ],
            matters_total=4,
            matters_stale=7,
        )
        active = [b.blocker_id for b in ov.blockers]
        self.assertEqual(active, ["matter:m-team-1", "matter:m-prod", "matter:m-mkt"])
        self.assertEqual([b.blocker_id for b in ov.stale_blockers], ["planner:seo"])
        bs = ov.blocker_summary
        self.assertEqual(bs.total_blockers, 3)
        self.assertEqual(bs.stale_blockers, 8)  # the SEO task + 7 stale matters counted, not read
        self.assertEqual(bs.stale_by_category["overdue_task"], 1)
        self.assertEqual(bs.oldest_blocker_days, 12)  # the 2021 task never sets the oldest
        self.assertEqual(bs.production_departments, ["Production"])
        self.assertTrue(ov.blockers[0].production)
        self.assertFalse(ov.blockers[2].production)
        self.assertTrue(any("counted once" in n for n in ov.data_notes))

    def test_qc_hold_is_a_made_batch_not_released_and_names_the_order_it_blocks(self) -> None:
        ov = build_schedule_productivity_overview(
            as_of=self.AS_OF,
            sales_orders=[
                {"order_number": "OR-152905", "customer": "Three Ships", "order_date": "2026-10-01",
                 "status": "open", "open_state": "live", "last_activity": "2026-11-30", "of_record": True},
                {"order_number": "OR-OLD", "customer": "Done Co", "order_date": "2026-10-01",
                 "status": "open", "open_state": "nothing_outstanding", "of_record": True},
            ],
            qc_hold_rows=[
                {"batch_code": "BC-1", "product": "Night Cream", "realized_date": "2026-11-27",
                 "order_list": "Night cream Nov", "handle": "api://b/1", "waiting_runs": []},
                {"batch_code": "BC-2", "product": "Jelly Drops", "realized_date": "2026-10-21",
                 "order_list": "OR-152905\rOR-OLD", "handle": "api://b/2", "waiting_runs": None},
                {"batch_code": "BC-3", "product": "Old Shampoo", "realized_date": "2024-12-20",
                 "order_list": "", "handle": "api://b/3", "waiting_runs": []},
            ],
        )
        self.assertEqual([h.batch_code for h in ov.qc_holds], ["BC-2", "BC-1", "BC-3"])
        held = ov.qc_holds[0]
        self.assertEqual(held.blocked_orders, ["OR-152905 Three Ships"])  # nothing_outstanding excluded
        self.assertEqual(held.days_waiting, 42)
        self.assertTrue(ov.qc_holds[2].stale)
        top = ov.blockers[0]
        self.assertEqual((top.blocker_id, top.category, top.severity), ("qc:BC-2", "qc_hold", "critical"))
        self.assertEqual(top.impact, "Blocks a customer shipment")
        self.assertIn("/source?handle=", top.open_url)
        self.assertEqual([b.blocker_id for b in ov.stale_blockers], ["qc:BC-3"])

    def _run(self, code: str, sched: str, **kw: object) -> dict:
        row = {"order_number": code, "status": "Allocated", "product": f"Product {code}", "item_code": f"I-{code}",
               "scheduled_date": sched, "realized_date": None, "batch_code": None, "batch_handle": None,
               "handle": f"api://ao/{code}", "comps": 0, "comps_ready": 0, "has_later": False}
        row.update(kw)
        return row

    def test_runs_this_week_and_next_with_readiness(self) -> None:
        runs, summary = build_runs(
            [
                # bulk made and released, 3 of 3 lines lotted: ready
                self._run("AO-1", "2026-12-03", batch_code="BC-1", batch_handle="h1", b_status="Realized",
                          b_quality="Released", b_made="2026-12-01", comps=3, comps_ready=3),
                # same run held twice (app + FileMaker copy): counted once, the richer copy wins
                self._run("AO-2", "2026-12-04"),
                self._run("AO-2", "2026-12-04", batch_code="BC-2", batch_handle="h2", b_status="Realized",
                          b_quality="On-Hold", b_made="2026-11-30", comps=2, comps_ready=1),
                # bulk scheduled after the run: blocked
                self._run("AO-3", "2026-12-08", batch_code="BC-3", batch_handle="h3", b_status="Allocated",
                          b_quality="On-Hold", b_sched="2026-12-10"),
                # last week, not made: behind; one with a later run of its item is counted apart
                self._run("AO-4", "2026-11-26"),
                self._run("AO-5", "2026-11-25", has_later=True),
                # five weeks ago, not made: older plan row, counted
                self._run("AO-6", "2026-10-28"),
                self._run("AO-7", "2026-12-01", status="Cancelled"),
                self._run("AO-8", "2026-12-01", status="Realized", realized_date="2026-12-01"),
            ],
            [
                {"batch_code": "BC-3", "status": "Allocated", "quality_status": "On-Hold",
                 "scheduled_date": "2026-12-10", "handle": "h3", "order_list": "OR-9"},
            ],
            self.AS_OF,
        )
        by = {r.code: r for r in runs}
        self.assertEqual(sorted(by), ["AO-1", "AO-2", "AO-3", "AO-4", "AO-8", "BC-3"])
        self.assertEqual((by["AO-1"].week, by["AO-1"].verdict), ("this", "ready"))
        self.assertEqual(by["AO-2"].verdict, "blocked")
        self.assertIn("QC has not released", by["AO-2"].verdict_label)
        self.assertEqual([c.label for c in by["AO-2"].checks if c.key == "materials"],
                         ["1 of 2 material lines have a lot assigned"])
        self.assertEqual((by["AO-3"].week, by["AO-3"].verdict), ("next", "blocked"))
        self.assertEqual((by["AO-4"].week, by["AO-4"].days_behind, by["AO-4"].verdict), ("behind", 6, "unchecked"))
        self.assertEqual(by["AO-8"].verdict, "done")
        self.assertEqual(by["BC-3"].waiting_runs, ["AO-3"])
        self.assertEqual(by["BC-3"].order_ref, "OR-9")
        self.assertEqual((summary.this_week, summary.this_week_ready, summary.this_week_blocked,
                          summary.this_week_done, summary.next_week, summary.behind),
                         (3, 1, 1, 1, 2, 1))
        self.assertEqual((summary.replanned, summary.older_unmade), (1, 1))
        self.assertEqual((summary.materials_recorded, summary.materials_runs), (2, 4))

    def test_run_cardinality_no_row_lost_or_duplicated(self) -> None:
        for n in (1, 10, 60):
            rows = [self._run(f"AO-{i}", "2026-12-03") for i in range(n)]
            rows += [self._run(f"AO-{i}", "2026-12-03", batch_code=f"BC-{i}", batch_handle=f"h{i}") for i in range(n)]
            runs, summary = build_runs(rows, [], self.AS_OF)
            self.assertEqual(len(runs), n)
            self.assertEqual(len({r.code for r in runs}), n)
            self.assertEqual(summary.this_week, n)
            self.assertTrue(all(r.batch_code for r in runs))

    def test_a_run_whose_copies_disagree_is_kept_and_said(self) -> None:
        """Review 12-09: an assembly order whose Portal and FileMaker copies state two codes
        or statuses has neither (none chosen); it stays a run, said as its copies state it,
        and a realized-by-one-copy run is said beside runs done, never counted under it."""
        for n in (1, 10, 60):
            # a view built before 12-09 left the code and status empty; one built since
            # shows every copy's text joined (owner 12-09): "Cancelled / Released" is no
            # one status, never read as cancelled
            rows = [self._run(None if i % 2 else f"M{i} / MO-{i}", "2026-12-03",
                              handle=f"api://ao/x{i}",
                              status=None if i % 2 else "Cancelled / Released",
                              batch_handle=f"h{i}",
                              code_disagree=f"systems disagree: filemaker MO-{i} vs portal M{i}",
                              status_disagree="systems disagree: filemaker Realized vs "
                                              "portal Released") for i in range(n)]
            rows.append(self._run(None, "2026-12-03", handle="api://ao/none"))  # no code at all
            runs, summary = build_runs(rows, [], self.AS_OF)
            self.assertEqual(len(runs), n)
            self.assertEqual({r.code for r in runs},
                             {f"systems disagree: filemaker MO-{i} vs portal M{i}"
                              for i in range(n)})
            self.assertTrue(all(r.status.startswith("systems disagree: filemaker Realized")
                                for r in runs))
            self.assertEqual(summary.this_week, n)
        progress = build_progress({"runs_done_7d": 4, "runs_disputed_7d": 3})
        self.assertEqual(progress.runs_done_7d, 4)
        self.assertIn("3 more runs", progress.note)
        self.assertIn("systems disagree", progress.note)
        self.assertIsNone(build_progress({"runs_done_7d": 4, "runs_disputed_7d": 0}).note)

    def test_an_open_order_past_its_date_the_late_measure_does_not_count_is_said(self) -> None:
        """Marked rows: an order open_orders counts, past its required date, that late_orders
        does not count is listed nowhere as late, so its number is said beside the late figure
        (``late_left_out``), never dropped silently; a row a stated exclusion leaves out is
        said in that exclusion's count, not again here."""
        base = {"customer": "Club", "order_date": "2026-11-01", "status": "open",
                "open_state": "live", "of_record": True}
        ov = build_schedule_productivity_overview(
            as_of=self.AS_OF,
            sales_orders=[
                {**base, "order_number": "M-1", "required_date": "2026-11-20",
                 "counted_open": True, "counted_late": True},
                {**base, "order_number": "M-2", "required_date": "2026-11-25",
                 "counted_open": True, "counted_late": False},
                {**base, "order_number": "M-3", "required_date": "2026-11-25", "open_state": "stale",
                 "counted_open": False, "counted_late": False},
            ],
            late_orders={"count": 1, "definition": "late", "left_out": [
                {"parameter": "not_live", "says": "open but not live", "n": 1}]},
        )
        ob = ov.open_backlog
        self.assertEqual(ob.late_left_out, (
            {"parameter": "not_live", "says": "open but not live", "n": 1},
            {"parameter": "past_date_not_late", "says": PAST_DATE_NOT_LATE_SAYS, "n": 1}))
        self.assertEqual([(o.order_number, o.risk) for o in ov.orders], [("M-1", "late")])

    def test_orders_late_due_soon_and_undated_with_the_source_reason(self) -> None:
        ov = build_schedule_productivity_overview(
            as_of=self.AS_OF,
            sales_orders=[
                {"order_number": "W-1", "customer": "Club A", "order_date": "2026-11-19", "required_date": "2026-11-20",
                 "last_activity": "2026-11-19", "status": "open", "open_state": "live", "of_record": True},
                {"order_number": "W-2", "customer": "Club B", "order_date": "2026-11-28", "required_date": "2026-12-09",
                 "status": "open", "open_state": "live", "of_record": True},
                {"order_number": "W-3", "customer": "Club C", "order_date": "2026-11-15",
                 "required_date_note": "required_date_own_day", "last_activity": "2026-11-15",
                 "status": "open", "open_state": "live", "of_record": True},
                {"order_number": "W-4", "customer": "Club D", "order_date": "2019-02-28",
                 "required_date_note": "some_new_code", "last_activity": "2019-03-01",
                 "status": "open", "open_state": "live", "of_record": True},
                {"order_number": "W-5", "customer": "Club E", "order_date": "2026-11-15",
                 "status": "open", "open_state": "nothing_outstanding", "of_record": True},
            ],
            late_orders={"count": 1, "definition": "Open sales orders past their required date now.",
                         "left_out": [{"parameter": "not_live", "says": "open but not live", "n": 7}]},
        )
        ob = ov.open_backlog
        self.assertEqual((ob.open_orders_count, ob.to_ship_count, ob.active_count), (5, 4, 3))
        # the late headline is the late_orders measure's count, never a count of this page's own
        self.assertEqual((ob.late_active_count, ob.due_soon_count, ob.undated_active_count), (1, 1, 1))
        self.assertEqual(ob.late_left_out, ({"parameter": "not_live", "says": "open but not live", "n": 7},))
        # An unknown reason code is said as its own words, never guessed into a known one.
        self.assertEqual(
            ob.undated_reason,
            "1 have a required date equal to the order day in the source, an entry default, so it is not "
            "used as a ship date; 1 some new code.",
        )
        self.assertEqual([(o.order_number, o.risk, o.stale) for o in ov.orders],
                         [("W-1", "late", False), ("W-2", "due_soon", False), ("W-3", "undated", False),
                          ("W-4", "undated", True)])
        self.assertEqual(ov.orders[0].days, 12)
        self.assertEqual(ov.orders[0].open_url, "/order/W-1")

    def test_an_orders_staleness_is_the_views_open_state_on_either_layout(self) -> None:
        """12-08: the order view calls nothing stale; a row of the rebuilt view (it carries
        ``undated``) is never folded away for its open_state (a stored "stale" is still owed);
        a row of a table built before the rebuild (no ``undated``) keeps the page's old age
        cut."""
        old = {"status": "open", "of_record": True, "order_date": "2026-06-01",
               "required_date_note": "no_required_date", "last_activity": "2026-07-01"}
        ov = build_schedule_productivity_overview(as_of=self.AS_OF, sales_orders=[
            dict(old, order_number="L-1", open_state="live", undated="true"),
            dict(old, order_number="S-1", open_state="stale", undated="true"),
            dict(old, order_number="O-1", open_state="live")])
        self.assertEqual(sorted((o.order_number, o.risk, o.stale) for o in ov.orders),
                         [("L-1", "undated", False), ("O-1", "undated", True),
                          ("S-1", "undated", False)])
        self.assertEqual((ov.open_backlog.active_count, ov.open_backlog.undated_active_count),
                         (2, 2))

    def test_late_orders_follow_the_measure_not_a_page_rule(self) -> None:
        """One definition (12-02: Home said 35, the Schedule 29; 12-04: plx.production listed
        orders past their date the measure does not count as late): the headline is the
        measure's count as read, a row past its date the measure does not count
        (``counted_late`` false) is not listed as late whatever its activity date (its count
        is the measure's left-out bucket), and one it counts is listed, never folded, even with
        old activity; an unread measure is said as None, never 0."""
        late = {"status": "open", "open_state": "live", "of_record": True, "order_date": "2026-09-01",
                "required_date": "2026-10-01"}
        rows = [dict(late, order_number="C-1", last_activity="2026-09-01", counted_late=True),
                dict(late, order_number="C-2", last_activity="2026-12-01", counted_late=False)]
        ov = build_schedule_productivity_overview(as_of=self.AS_OF, sales_orders=rows,
                                                  late_orders={"count": 34, "left_out": []})
        self.assertEqual(ov.open_backlog.late_active_count, 34)
        self.assertEqual([(o.order_number, o.risk, o.stale) for o in ov.orders],
                         [("C-1", "late", False)])
        self.assertEqual([b.record_label for b in ov.blockers + ov.stale_blockers
                          if b.category == "late_order"], ["C-1"])
        unread = build_schedule_productivity_overview(as_of=self.AS_OF, sales_orders=rows)
        self.assertIsNone(unread.open_backlog.late_active_count)

    def test_open_orders_count_is_the_measures_rows(self) -> None:
        """12-04: the schedule said 577 open orders, open_orders 402. The loader marks each row
        with the measure's own condition (``counted_open``); the count is those rows, a
        Portal-held order (not of record in Sage) included, a not-live one left out."""
        base = {"status": "open", "order_date": "2026-11-01", "required_date": "2026-12-20"}
        rows = [dict(base, order_number="O-1", open_state="live", of_record=True, counted_open=True),
                dict(base, order_number="O-2", open_state="live", of_record=False, counted_open=True),
                dict(base, order_number="O-3", open_state="nothing_outstanding", of_record=True,
                     counted_open=False),
                dict(base, order_number="O-4", open_state="stale", of_record=True, counted_open=False)]
        ob = build_schedule_productivity_overview(as_of=self.AS_OF, sales_orders=rows).open_backlog
        self.assertEqual(ob.open_orders_count, 2)
        # 12-08: nothing is counted stale any more; nothing owed is the stated fact
        self.assertEqual((ob.stale_orders_count, ob.nothing_outstanding_count), (0, 1))

    def test_loader_marks_rows_with_the_measures(self) -> None:
        from operating import measures as ms
        from operating.schedule_productivity import inbound_pos_sql, open_orders_sql, po_blockers_sql
        so = open_orders_sql("biz_sql")
        self.assertIn(f"coalesce({ms.where_sql('open_orders')}, false) AS counted_open", so)
        self.assertIn(f"coalesce({ms.where_sql('late_orders')}, false) AS counted_late", so)
        self.assertIn(ms.base_where_sql("open_orders"), so)
        self.assertNotIn("coalesce(of_record, true)", so)
        self.assertIn(f"coalesce({ms.where_sql('late_purchase_orders')}, false) AS counted_late",
                      inbound_pos_sql("biz_sql"))
        po = po_blockers_sql("biz_sql")
        self.assertIn(f"WHERE {ms.where_sql('late_purchase_orders')}", po)

    def test_late_orders_read_failure_is_said_not_zero(self) -> None:
        from contextlib import nullcontext
        from operating.schedule_productivity import read_late_orders

        class Broken:
            def transaction(self):
                return nullcontext()

            def execute(self, *_a, **_k):
                raise RuntimeError("view gone")
        with self.assertLogs("operating.schedule_productivity", "WARNING"):
            got = read_late_orders(Broken())
        self.assertEqual((got["count"], got["left_out"], got["error"]), (None, [], "not counted"))

    def test_inbound_late_is_the_late_measures_mark(self) -> None:
        """A PO past its supplier's date that late_purchase_orders does not count (its mail says
        it arrived, or no date it is judged by has passed) is not said late."""
        inbound = build_inbound(
            [{"po_number": "PO-A", "order_date": "2026-10-01", "promised_date": "2026-11-20",
              "status": "open", "verdict": "late", "counted_late": True},
             {"po_number": "PO-B", "order_date": "2026-10-01", "promised_date": "2026-11-20",
              "status": "open", "verdict": "unknown", "counted_late": False}],
            [], self.AS_OF)
        self.assertEqual([(p.po_number, p.late) for p in inbound.pos], [("PO-A", True), ("PO-B", False)])
        self.assertEqual((inbound.open_pos, inbound.late), (2, 1))

    def test_inbound_lists_every_open_po_late_first_and_excludes_test_rows(self) -> None:
        inbound = build_inbound(
            [
                {"po_number": "PO-NODATE", "supplier": "S1", "order_date": "2026-11-27", "status": "open"},
                {"po_number": "PO-SOON", "supplier": "S2", "order_date": "2026-11-20", "requested_date": "2026-12-08",
                 "status": "open"},
                {"po_number": "PO-LATE", "supplier": "S3", "order_date": "2026-10-01", "promised_date": "2026-11-20",
                 "status": "open", "verdict": "late"},
                {"po_number": "PO-TEST", "supplier": "Sandbox", "order_date": "2026-11-30", "status": "open", "pilot": True},
                {"po_number": "PO-DONE", "supplier": "S4", "order_date": "2026-11-30", "status": "closed"},
            ],
            [{"receipt_number": "RC-1", "received_date": "2026-12-01", "supplier": "S9", "source_systems": "filemaker",
              "handle": "api://r/1"},
             {"receipt_number": "RC-T", "received_date": "2026-12-01", "pilot": True}],
            self.AS_OF,
        )
        # a pilot PO is read like any other (its class says so); only a test one is left out
        self.assertEqual([p.po_number for p in inbound.pos],
                         ["PO-LATE", "PO-SOON", "PO-TEST", "PO-NODATE"])
        self.assertEqual((inbound.open_pos, inbound.late, inbound.due_in_window, inbound.no_date), (4, 1, 1, 2))
        self.assertEqual(inbound.pos[1].expected_basis, "requested")
        self.assertEqual(inbound.pos[1].days_to_expected, 6)
        self.assertEqual([r.receipt_number for r in inbound.receipts], ["RC-T", "RC-1"])
        self.assertEqual(inbound.receipts[1].system, "FileMaker")


class GuardedColumnsTest(unittest.TestCase):
    """Every query the loader sends reads only columns the guarded schema shows (12-02: the
    run query joined records/record_links on the store's row ids, which ``biz_sql`` never
    exposes, so the live page failed with a 500 for every reader)."""

    def test_loader_reads_only_guarded_columns(self) -> None:
        import re
        from operating.pg import business_views as bv
        from operating.pg import generic_records as gr
        import operating.pg.business_views_chain  # noqa: F401 - registers the views
        import operating.pg.business_views_supply  # noqa: F401
        import operating.pg.business_views_shipments  # noqa: F401

        common = {"handle", "withheld"}
        shown = {"records": set(gr.RECORD_COLS) | common, "record_links": set(gr.LINK_COLS) | common}
        for name, view in bv.VIEWS.items():
            shown.setdefault(name, {c.name for c in view.cols} | common)

        sent: list[str] = []

        class _Cur:
            description = ()

            def fetchall(self):
                return []

        class _Pg:
            def execute(self, sql, params=()):
                if "pg_catalog.pg_class" in sql:   # the catalog of a whole-row read: none held
                    return _Cur()
                sent.append(sql)
                return _Cur()

        load_biz_schedule_inputs_from_pg(_Pg(), guarded_schema="biz_sql", as_of=date(2026, 12, 2))
        self.assertTrue(sent)
        bad: list[str] = []
        for sql in sent:
            aliases = {a: t for t, a in re.findall(r"biz_sql\.(\w+)\s+(?:AS\s+)?(\w+)", sql)
                       if a.upper() not in {"WHERE", "ON", "JOIN", "LEFT", "GROUP", "ORDER", "UNION", "LIMIT"}}
            for t in re.findall(r"biz_sql\.(\w+)", sql):
                if t not in shown:
                    bad.append(f"no guarded view {t}")
            for alias, col in re.findall(r"\b([a-z]\w*)\.(\w+)\b", sql):
                table = aliases.get(alias)
                if table and table in shown and col not in shown[table]:
                    bad.append(f"{table}.{col}")
        self.assertEqual(sorted(set(bad)), [])


if __name__ == "__main__":
    unittest.main()
