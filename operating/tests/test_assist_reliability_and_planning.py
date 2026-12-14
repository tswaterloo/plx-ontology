"""Regression tests for Assist & Autopilot reliability/planning fixes:
1. SQLite WAL leak fix: CaptureTexts & MCQuestions close RO connections per query (zero pinned
   FDs, never blocking WAL checkpoint truncation) and autopilot_fast.serve closes stale idle ctx.
2. Incremental assist.actions comms sync from biz.emails & biz.teams_messages through readings door.
3. Assist planning eligibility and priority for due/overdue promise and overdue (>2 biz days) wait matters.
4. Assist UI surfacing of prepared write_intents and canonicalized multi-step system_write todos,
   plus WriteGrants v1 scope verification.
Evidence label: isolated-fixture.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from operating import assist_actions as aa
from operating import assist_matters as am
from operating import assist_plan as plan
from operating import autopilot as ap
from operating import autopilot_fast as af
from operating import autopilot_work as aw
from operating import write_intents as wi
from operating.tests import test_assist_matters as base

NOW = dt.datetime(2026, 11, 30, 15, 0, tzinfo=dt.timezone.utc)  # Monday
ANN, BOB, OUT = base.ANN, base.BOB, base.OUT


def _open_fds_pointing_to(target: Path) -> list[str]:
    resolved = str(target.resolve())
    found: list[str] = []
    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():
        return found
    for entry in fd_dir.iterdir():
        try:
            dest = os.readlink(entry)
        except OSError:
            continue
        if dest == resolved:
            found.append(entry.name)
    return found


class SQLiteWALLeakFixTests(unittest.TestCase):
    def test_capture_texts_releases_fd_and_never_blocks_wal_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            mail_dir = state / "mail-capture"
            mail_dir.mkdir(parents=True)
            db = mail_dir / "capture.db"
            writer = sqlite3.connect(db)
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE attachments (l1_handle TEXT, metadata TEXT, text_sha256 TEXT)")
            writer.execute("CREATE TABLE mailboxes (mailbox_id TEXT)")
            writer.execute("CREATE TABLE messages (mailbox_id TEXT, last_seen_at TEXT)")
            writer.execute("INSERT INTO attachments VALUES ('h1', '{\"name\":\"po.pdf\"}', NULL)")
            writer.execute("INSERT INTO mailboxes VALUES ('ann@ours.example')")
            writer.execute("INSERT INTO messages VALUES ('ann@ours.example', '2026-11-30T10:00:00Z')")
            writer.commit()
            writer.close()

            # Separate from the writer connection (as in production processes):
            # CaptureTexts must hold ZERO open FDs after init and after every query.
            reader = aw.CaptureTexts(state)
            self.assertEqual(_open_fds_pointing_to(db), [])
            self.assertEqual(reader.text("h1"), ("po.pdf", None))
            self.assertEqual(_open_fds_pointing_to(db), [])
            seen = reader.mailbox_seen_to("ann@ours.example")
            self.assertIsNotNone(seen)
            self.assertEqual(_open_fds_pointing_to(db), [])

            # Write more WAL frames and verify TRUNCATE checkpoint completes with 0 busy frames
            writer = sqlite3.connect(db)
            writer.execute("INSERT INTO attachments VALUES ('h2', '{\"name\":\"so.pdf\"}', NULL)")
            writer.commit()
            busy, log_frames, checkpointed = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            self.assertEqual(busy, 0)
            self.assertEqual(log_frames, checkpointed)
            writer.close()

    def test_mc_questions_releases_fd_and_never_blocks_wal_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            mc_dir = state / "mc-capture"
            mc_dir.mkdir(parents=True)
            db = mc_dir / "capture.sqlite"
            writer = sqlite3.connect(db)
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE versions (kind TEXT, path TEXT, payload TEXT, superseded_at TEXT, recorded_at TEXT)")
            writer.execute("CREATE TABLE runs (kind TEXT, unit TEXT, started_at TEXT, updated_at TEXT)")
            writer.execute(
                "INSERT INTO versions VALUES ('mission_control', 'plx/task_events/e1', ?, NULL, '2026-11-30T10:00:00Z')",
                (json.dumps({"row": {"kind": "question.asked", "actor": "vince@ours.example",
                                     "payload": {"questionId": "q1", "addressee": "ann@ours.example"}}}),),
            )
            writer.execute("INSERT INTO runs VALUES ('mission_control', 'plx/approvals', '2026-11-01T00:00:00Z', '2026-11-30T10:00:00Z')")
            writer.execute("INSERT INTO runs VALUES ('mission_control', 'plx/task_events', '2026-11-01T00:00:00Z', '2026-11-30T10:00:00Z')")
            writer.commit()
            writer.close()

            mc = aw.MCQuestions(state)
            self.assertEqual(_open_fds_pointing_to(db), [])
            self.assertEqual(mc.home_domains(), frozenset({"ours.example"}))
            self.assertEqual(mc.question_events(["q1"]), {"q1": ("plx", "e1")})
            self.assertIsNotNone(mc.known_to())
            self.assertEqual(_open_fds_pointing_to(db), [])

            writer = sqlite3.connect(db)
            writer.execute("INSERT INTO runs VALUES ('mission_control', 'plx/approvals', '2026-11-01T00:00:00Z', '2026-11-30T11:00:00Z')")
            writer.commit()
            busy, log_frames, checkpointed = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            self.assertEqual(busy, 0)
            self.assertEqual(log_frames, checkpointed)
            writer.close()

    def test_serve_closes_stale_ctx_while_idle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            queue = ap.Queue(state / "autopilot" / "autopilot.sqlite")
            self.addCleanup(queue.close)

            closed: list[int] = []
            loads: list[int] = []

            class FakeCtx:
                def stale(self) -> bool:
                    return False

                def run(self, clock) -> dict:
                    return {"status": "complete"}

                def close(self) -> None:
                    closed.append(1)

            def load() -> FakeCtx:
                loads.append(1)
                return FakeCtx()

            # Simulate: 1st tick not idle -> loads ctx; 2nd tick idle after reload_s -> closes ctx
            times = iter([0.0, 0.0, 0.0, 0.0, 700.0, 700.0, 700.0])
            idle_vals = iter([None, "idle"])
            stops = iter([False, False, True])

            orig_idle = af.idle
            try:
                af.idle = lambda *a, **k: next(idle_vals)
                ran = af.serve(
                    state, queue, load, environ={}, clock=lambda: NOW,
                    out=lambda s: None, stop=lambda: next(stops),
                    sleep=lambda s: None, monotonic=lambda: next(times, 700.0),
                    backstop_s=60.0, reload_s=600.0,
                )
            finally:
                af.idle = orig_idle

            self.assertEqual(ran, 1)
            self.assertEqual(len(loads), 1)
            self.assertEqual(len(closed), 1)


class AssistActionsIncrementalSyncTests(unittest.TestCase):
    setUpClass = classmethod(base.Matters.setUpClass.__func__)
    setUp = base.Matters.setUp
    biz_tables = base.Matters.biz_tables
    mail = base.Matters.mail

    def setUp(self) -> None:
        base.Matters.setUp(self)
        for t in ("emails", "teams_messages"):
            self.pg.execute(
                f"ALTER TABLE biz.{t} ADD COLUMN IF NOT EXISTS ai_ok boolean DEFAULT true, "
                "ADD COLUMN IF NOT EXISTS excluded boolean DEFAULT false, "
                "ADD COLUMN IF NOT EXISTS ver integer DEFAULT 0"
            )
        self.pg.execute("ALTER TABLE biz.emails ADD COLUMN IF NOT EXISTS mailbox_shared boolean DEFAULT false, "
                        "ADD COLUMN IF NOT EXISTS is_bulk boolean DEFAULT false")
        self.pg.execute("ALTER TABLE biz.teams_messages ADD COLUMN IF NOT EXISTS author_kind text DEFAULT 'user', "
                        "ADD COLUMN IF NOT EXISTS message_type text DEFAULT 'message'")
        self.pg.execute("CREATE TABLE IF NOT EXISTS ontology.people_excluded_objects (object_id text)")

    def test_sync_comms_ingests_cleared_mail_and_teams_idempotently(self) -> None:
        # 1. Staff-sent cleared email (should be synced)
        self.mail("t-sent", "ann@ours.example", ["buyer@x.example"], box=ANN, at=NOW - dt.timedelta(hours=2))
        # 2. Inbound email from outside (should NOT be synced as mail_sent)
        self.mail("t-in", "buyer@x.example", ["ann@ours.example"], box=ANN, at=NOW - dt.timedelta(hours=1))
        # 3. Excluded staff-sent email (must NOT be synced)
        h_ex = self.mail("t-ex", "ann@ours.example", ["buyer@x.example"], box=ANN, at=NOW - dt.timedelta(hours=1))
        self.pg.execute("UPDATE biz.emails SET excluded = true WHERE handle = %s", (h_ex,))
        # 4. Staff-sent Teams user message (should be synced)
        self.pg.execute(
            "INSERT INTO biz.teams_messages (handle, chat, sender, created_at, subject, object_ids, ai_ok, excluded, ver, author_kind, message_type) "
            "VALUES ('teams://c1/1', 'chat-1', %s, %s, '', ARRAY['TeamsChatMessage:1'], true, false, 0, 'user', 'message')",
            (json.dumps({"id": ANN, "display_name": "Ann", "kind": "user"}), NOW - dt.timedelta(hours=1)),
        )
        # 5. Bot/Workflows Teams message (must NOT be synced)
        self.pg.execute(
            "INSERT INTO biz.teams_messages (handle, chat, sender, created_at, subject, object_ids, ai_ok, excluded, ver, author_kind, message_type) "
            "VALUES ('teams://c1/2', 'chat-1', %s, %s, '', ARRAY['TeamsChatMessage:2'], true, false, 0, 'application', 'message')",
            (json.dumps({"id": ANN, "display_name": "Workflows", "kind": "application"}), NOW - dt.timedelta(hours=1)),
        )

        # Undecided covered -> fail closed
        blocked = aa.sync_comms(self.pg, covered=None)
        self.assertEqual((blocked["status"], blocked["added"]), ("blocked", 0))

        # Cleared covered -> syncs exactly 1 mail_sent + 1 teams_sent
        got = aa.sync_comms(self.pg, covered=0, since=NOW - dt.timedelta(days=1))
        self.assertEqual((got["status"], got["added_mail"], got["added_teams"], got["added"]), ("ok", 1, 1, 2))

        # Idempotent repeat adds 0
        again = aa.sync_comms(self.pg, covered=0, since=NOW - dt.timedelta(days=1))
        self.assertEqual(again["added"], 0)


class PromiseAndWaitPlanningTests(unittest.TestCase):
    setUpClass = classmethod(base.Matters.setUpClass.__func__)
    setUp = base.Matters.setUp
    biz_tables = base.Matters.biz_tables
    mail = base.Matters.mail
    read = base.Matters.read

    def _insert_matter(self, mid: str, kind: str, *, owner: str = ANN,
                       basis_at: dt.datetime, due_at: dt.datetime | None,
                       touched_at: dt.datetime | None = None,
                       title: str = "Matter", detail: str = "Follow up",
                       counterpart: str = "Vendor") -> None:
        self.pg.execute(
            "INSERT INTO assist.matters (matter_id, owner_person, kind, subject_key, state, title, detail, "
            "counterpart, basis_at, due_at, touched_at, plan_status, sources) "
            "VALUES (%s, %s, %s, %s, 'open', %s, %s, %s, %s, %s, %s, 'none', '{}'::jsonb)",
            (mid, owner, kind, f"subj:{mid}", title, detail, counterpart, basis_at, due_at, touched_at or basis_at),
        )

    def test_subtract_business_days_skips_weekends(self) -> None:
        # Monday 2026-11-30 15:00Z minus 2 business days -> Thursday 2026-11-26 15:00Z
        mon = dt.datetime(2026, 11, 30, 15, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(plan.subtract_business_days(mon, 2),
                         dt.datetime(2026, 11, 26, 15, 0, tzinfo=dt.timezone.utc))
        # Wednesday 2026-11-25 10:00Z minus 2 business days -> Monday 2026-11-23 10:00Z
        wed = dt.datetime(2026, 11, 25, 10, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(plan.subtract_business_days(wed, 2),
                         dt.datetime(2026, 11, 23, 10, 0, tzinfo=dt.timezone.utc))

    def test_due_promises_and_overdue_waits_are_planned_behind_fresh_conversations(self) -> None:
        # Fresh urgent conversation (1 hour ago) -> MUST be planned #1
        self._insert_matter("m-conv-fresh", "conversation",
                            basis_at=NOW - dt.timedelta(hours=1), due_at=None,
                            title="Urgent customer PO")
        # Due/overdue promise (due 1 hour ago) -> eligible, planned after fresh conv
        self._insert_matter("m-promise-due", "promise",
                            basis_at=NOW - dt.timedelta(days=2), due_at=NOW - dt.timedelta(hours=1),
                            title="You said: send COA to customer")
        # Future promise (due tomorrow) -> NOT eligible yet
        self._insert_matter("m-promise-future", "promise",
                            basis_at=NOW - dt.timedelta(hours=4), due_at=NOW + dt.timedelta(days=1),
                            title="You said: send quote tomorrow")
        # Overdue wait (>2 business days past due: due Wed Nov 25 when NOW is Mon Nov 30) -> eligible
        self._insert_matter("m-wait-overdue", "wait",
                            basis_at=NOW - dt.timedelta(days=7),
                            due_at=dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.timezone.utc),
                            title="Waiting for PO 5444 ETA from Brenntag")
        # Recent wait (due Friday Nov 27 = only 1 business day ago on Mon Nov 30) -> NOT eligible yet
        self._insert_matter("m-wait-fresh", "wait",
                            basis_at=NOW - dt.timedelta(days=4),
                            due_at=dt.datetime(2026, 11, 27, 12, 0, tzinfo=dt.timezone.utc),
                            title="Waiting for sample confirmation")
        # Stale >60d past-due Planner task -> outside 30d/14d recency cutoff (skipped to save quota)
        self._insert_matter("m-task-stale", "task",
                            basis_at=NOW - dt.timedelta(days=90),
                            due_at=NOW - dt.timedelta(days=80),
                            title="Thermometer calibration - 07-2026")
        # Active Planner task within 30d window -> eligible, planned after fresh conversation
        self._insert_matter("m-task-active", "task",
                            basis_at=NOW - dt.timedelta(days=5),
                            due_at=NOW + dt.timedelta(days=3),
                            title="Calibration review - active")

        seen_order: list[str] = []
        answer = json.dumps({"acts": [{"act": "new_message", "to": ["vendor@x.example"],
                                       "about": "Follow up on status"}], "why": "overdue follow-up"})

        def mtext(m):
            seen_order.append(m["matter_id"])
            return f"{m['kind']} | {m['title']}"

        out = plan.run_plans(
            self.pg, lambda p: answer, mtext,
            lambda ms: {m["matter_id"]: ([], 0) for m in ms},
            model="stand-in", now=NOW,
        )
        self.assertEqual(out["planned"], 4)
        self.assertEqual(seen_order[0], "m-conv-fresh")
        self.assertEqual(seen_order[1], "m-task-active")
        self.assertEqual(set(seen_order[2:4]), {"m-promise-due", "m-wait-overdue"})
        self.assertNotIn("m-task-stale", seen_order)
        self.assertNotIn("m-promise-future", seen_order)
        self.assertNotIn("m-wait-fresh", seen_order)

        # Verify matter_inputs formats promise & wait with kind and due date
        inputs = plan.matter_inputs(self.pg, [{"matter_id": "m-promise-due"}, {"matter_id": "m-wait-overdue"}])
        self.assertIn("kind: promise", inputs["m-promise-due"]["text"])
        self.assertIn("due: 2026-11-30", inputs["m-promise-due"]["text"])
        self.assertIn("kind: wait", inputs["m-wait-overdue"]["text"])
        self.assertIn("due: 2026-11-25", inputs["m-wait-overdue"]["text"])


class AssistWriteSurfacingAndGrantsTests(unittest.TestCase):
    def _row(self, **overrides):
        base_row = {
            "matter_id": "m-1", "owner_person": ANN, "kind": "conversation", "state": "open",
            "title": "Update PO 5444 ETA", "detail": "Supplier gave new ETA Dec 10",
            "counterpart": "Brenntag", "sender": "supplier@brenntag.example", "source": "emails", "subject": "PO 5444",
            "quote": "ETA is now Dec 10", "next_act": "system_write",
            "basis_at": NOW, "due_at": None, "touched_at": NOW,
            "verified_at": NOW, "plan_at": NOW, "requested_at": None,
            "plan_status": "drafted", "plan_reason": "", "legacy_item_id": None,
            "sources": {}, "audiences": [], "markings": [], "handles": [],
            "plan": {},
        }
        base_row.update(overrides)
        return base_row

    def test_item_of_surfaces_prepared_write_intents_even_without_reply_body(self) -> None:
        row = self._row(
            plan_status="drafted",
            plan={
                "drafted_by": "model",
                "prepared": {
                    "write_intents": [{
                        "intent_id": "awi_1",
                        "system": "bc",
                        "action": "purchase_order_update",
                        "record_name": "PO-5444",
                        "reason": "Update requested receipt date to 2026-12-10",
                        "safety_class": "class_b",
                        "confirm_only": True,
                    }],
                },
            },
        )
        item = am.item_of(row, now=NOW)
        self.assertEqual(len(item["todos"]), 1)
        self.assertEqual(item["todos"][0]["system"], "bc")
        self.assertEqual(item["todos"][0]["record"], "PO-5444")
        self.assertIn("confirm required", item["todos"][0]["what"])

    def test_item_of_keeps_planned_system_writes_alongside_reply_draft_and_canonicalizes_system(self) -> None:
        row = self._row(
            plan_status="planned",
            plan={
                "acts": [
                    {"act": "reply", "to": ["vendor@x.example"], "about": "Thank supplier"},
                    {"act": "system_write", "about": "Update PO 5444 receipt date",
                     "system": {"system": "Microsoft Business Central", "operation": "update PO", "record": "PO-5444"}},
                ],
                "prepared": {"draft": {"body": "Thanks for the ETA update.", "to": ["vendor@x.example"]}},
            },
        )
        item = am.item_of(row, now=NOW)
        self.assertEqual(item["body"], "Thanks for the ETA update.")
        self.assertEqual(len(item["todos"]), 1)
        self.assertEqual(item["todos"][0]["system"], "bc")
        self.assertEqual(item["todos"][0]["record"], "PO-5444")

    def test_write_grants_v1_schema_matches_staff_role_scopes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gfile = Path(td) / "write-grants.json"
            gfile.write_text(json.dumps({
                "schema": "plx-write-grants/v1",
                "grants": {
                    "diane@petrasoap.com": ["bc:purchaseOrders", "bc:purchaseOrderLines", "portal:purchase-order.update"],
                    "ali@petrasoap.com": ["planner:6XfKUiS320yWMgoy-hhHfGQAGF3L", "portal:activity.note"],
                },
            }), encoding="utf-8")
            grants = wi.WriteGrants.from_env({wi.GRANTS_FILE_ENV: str(gfile)})
            self.assertTrue(grants.holds(["diane@petrasoap.com"], "bc", "purchaseOrders"))
            self.assertFalse(grants.holds(["diane@petrasoap.com"], "bc", "salesOrders"))
            self.assertTrue(grants.holds(["ali@petrasoap.com"], "planner", "6XfKUiS320yWMgoy-hhHfGQAGF3L"))
            self.assertFalse(grants.holds(["ali@petrasoap.com"], "bc", "purchaseOrders"))


# downstream of the decision: cycles here are decided by the old rules, scripted
# (``autopilot_rules_model``); who decides is tested in ``test_autopilot_propose``
from operating.tests.autopilot_rules_model import rules_decide  # noqa: E402
setUpModule, tearDownModule = rules_decide()


if __name__ == "__main__":
    unittest.main()
