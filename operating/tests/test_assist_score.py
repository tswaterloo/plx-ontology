"""Tests for operating.assist_score (Fable ASSIST-SPECS §8.5 F10)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import stat
import tempfile
import unittest

from operating import assist_score as sc


def _ts(hours: int = 0) -> datetime:
    return datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc) + timedelta(hours=hours)


class AssistScoreTests(unittest.TestCase):
    def test_per_kind_and_per_person_scoring(self):
        matters = [
            {
                "matter_id": "m1",
                "owner_person": "alice@example.com",
                "kind": "conversation",
                "subject_key": "t1",
                "sources": {"records": []},
                "basis_at": _ts(0),
                "next_act": "reply",
                "counterpart": "cust1@ext.com",
                "plan": {"first_act": "reply", "recipients": ["cust1@ext.com"]},
            },
            {
                "matter_id": "m2",
                "owner_person": "alice@example.com",
                "kind": "conversation",
                "subject_key": "t2",
                "sources": {"records": []},
                "basis_at": _ts(0),
                "next_act": "forward",
                "counterpart": "ops@example.com",
                "plan": {"first_act": "forward", "recipients": ["ops@example.com"]},
            },
            {
                "matter_id": "m3",
                "owner_person": "bob@example.com",
                "kind": "record",
                "subject_key": "rec:100",
                "sources": {"records": ["rec:100"]},
                "basis_at": _ts(0),
                "next_act": "system_write",
                "plan": {"first_act": "system_write"},
            },
            {
                "matter_id": "m4",
                "owner_person": "bob@example.com",
                "kind": "task",
                "subject_key": "task:200",
                "sources": {"records": ["task:200"]},
                "basis_at": _ts(0),
                "next_act": "task",
                "plan": {"first_act": "task"},
            },
            {
                "matter_id": "m5",
                "owner_person": "carol@example.com",
                "kind": "approval",
                "subject_key": "app:300",
                "sources": {"records": ["app:300"]},
                "basis_at": _ts(0),
                "next_act": "decide",
                "plan": {"first_act": "decide"},
            },
        ]
        actions = [
            {
                "action_key": "a1",
                "person": "alice@example.com",
                "at": _ts(1),
                "system": "mail",
                "kind": "mail_sent",
                "thread_key": "t1",
                "recipients": ["cust1@ext.com"],
                "not_human": "",
            },
            {
                "action_key": "a2",
                "person": "alice@example.com",
                "at": _ts(2),
                "system": "mail",
                "kind": "mail_sent",  # maps to reply, not forward
                "thread_key": "t2",
                "recipients": ["someone_else@example.com"],
                "not_human": "",
            },
            {
                "action_key": "a3",
                "person": "bob@example.com",
                "at": _ts(1),
                "system": "sage",
                "kind": "sage_ar_invoice",
                "target_handle": "rec:100",
                "recipients": [],
                "not_human": "",
            },
            {
                "action_key": "a4",
                "person": "bob@example.com",
                "at": _ts(2),
                "system": "planner",
                "kind": "planner_created",
                "target_handle": "task:200",
                "recipients": [],
                "not_human": "",
            },
            {
                "action_key": "a5",
                "person": "carol@example.com",
                "at": _ts(1),
                "system": "mission_control",
                "kind": "approval",
                "target_handle": "app:300",
                "recipients": [],
                "not_human": "",
            },
            {
                "action_key": "a_extra",
                "person": "carol@example.com",
                "at": _ts(3),
                "system": "mail",
                "kind": "mail_sent",
                "thread_key": "t_unrelated",
                "recipients": ["other@ext.com"],
                "not_human": "",
            },
        ]

        res = sc.score_matters(matters, actions, window_days=7, as_of=_ts(5))
        self.assertEqual(res["totals"]["kind_score"], "4 of 5")
        self.assertEqual(res["totals"]["recipient_score"], "1 of 2")
        self.assertEqual(res["by_kind"]["reply"]["kind_score"], "1 of 1")
        self.assertEqual(res["by_kind"]["forward"]["kind_score"], "0 of 1")
        self.assertEqual(res["by_kind"]["system_write"]["kind_score"], "1 of 1")
        self.assertEqual(res["by_kind"]["task"]["kind_score"], "1 of 1")
        self.assertEqual(res["by_kind"]["decide"]["kind_score"], "1 of 1")
        self.assertEqual(res["by_person"]["alice@example.com"]["kind_score"], "1 of 2")
        self.assertEqual(res["by_person"]["bob@example.com"]["kind_score"], "2 of 2")
        self.assertEqual(res["unmatched_real_acts"], 1)
        self.assertEqual(res["no_real_act_yet"], 0)

    def test_no_real_act_yet_and_excluded_person_omission(self):
        matters = [
            {
                "matter_id": "m_wait",
                "owner_person": "alice@example.com",
                "kind": "conversation",
                "subject_key": "t_wait",
                "sources": {"records": []},
                "basis_at": _ts(0),
                "next_act": "reply",
            },
            {
                "matter_id": "m_excl",
                "owner_person": "secret@example.com",
                "kind": "conversation",
                "subject_key": "t_excl",
                "sources": {"records": []},
                "basis_at": _ts(0),
                "next_act": "reply",
            },
        ]
        res = sc.score_matters(matters, [], excluded_people={"secret@example.com"})
        self.assertEqual(res["totals"]["kind_score"], "0 of 0")
        self.assertEqual(res["no_real_act_yet"], 1)
        self.assertNotIn("secret@example.com", res["by_person"])
        self.assertIn("excluded_people_omitted:1", res["not_measured"])

    def test_empty_db_and_atomic_0600_snapshot(self):
        res = sc.score_matters([], [], window_days=7)
        self.assertEqual(res["totals"]["kind_score"], "0 of 0")
        self.assertEqual(res["by_kind"], {})
        self.assertEqual(res["by_person"], {})

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "assist" / "nightly-score.json"
            sc.write_snapshot(out, res)
            self.assertTrue(out.exists())
            self.assertEqual(stat.S_IMODE(out.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
            loaded = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(loaded["schema"], "assist.nightly_score.v1")

    def test_exclusion_guard_fails_closed_when_unavailable_or_undecidable(self):
        from integrations.people_exclusion import PeopleExclusion

        matters = [{
            "matter_id": "m1",
            "owner_person": "alice@example.com",
            "kind": "conversation",
            "subject_key": "t1",
            "sources": {"records": []},
            "basis_at": _ts(0),
            "next_act": "reply",
        }]
        unavail = PeopleExclusion(unavailable="excluded_people_file_unreadable")
        res_u = sc.score_matters(matters, [], exclusion_guard=unavail)
        self.assertEqual(res_u["by_person"], {})
        self.assertTrue(any("people_exclusion_unavailable" in r for r in res_u["not_measured"]))

        # Unbound guard cannot decide email addresses -> must fail closed and omit
        unbound = PeopleExclusion(["11111111-1111-1111-1111-111111111111"])
        res_b = sc.score_matters(matters, [], exclusion_guard=unbound)
        self.assertEqual(res_b["by_person"], {})
        self.assertIn("excluded_people_omitted:1", res_b["not_measured"])

    def test_reads_production_plan_acts_and_formatted_recipients(self):
        matters = [{
            "matter_id": "m-acts",
            "owner_person": "alice@example.com",
            "kind": "conversation",
            "subject_key": "thread-acts",
            "sources": {"records": []},
            "basis_at": _ts(0),
            "next_act": "reply",
            "counterpart": "Vendor Display Name",
            "plan": {
                "ver": 1,
                "why": "reply to vendor",
                "acts": [{
                    "act": "reply",
                    "to": "Bob Smith <Bob@Vendor.com>, ops@vendor.com",
                    "system": "mail",
                    "about": "Confirm date",
                }],
            },
        }]
        actions = [{
            "action_key": "a-acts",
            "person": "alice@example.com",
            "at": _ts(10),
            "system": "mail",
            "kind": "mail_sent",
            "thread_key": "thread-acts",
            "recipients": ["bob@vendor.com"],
            "not_human": "",
        }]
        res = sc.score_matters(matters, actions)
        self.assertEqual(res["totals"]["kind_score"], "1 of 1")
        self.assertEqual(res["totals"]["recipient_score"], "1 of 1")

    def test_offline_mail_capture_listing_decides_owners_without_exclusion_unavailable(self):
        import os
        import sqlite3
        from unittest import mock

        cleared_oid = "22222222-2222-2222-2222-222222222222"
        excluded_oid = "11111111-1111-1111-1111-111111111111"
        with tempfile.TemporaryDirectory() as tmp:
            cap_dir = Path(tmp) / "mail-capture"
            cap_dir.mkdir(parents=True)
            db_path = cap_dir / "capture.db"
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("CREATE TABLE tenant_listing (address TEXT, object_id TEXT, kind TEXT)")
            conn.execute("INSERT INTO meta VALUES ('tenant_listing_at', ?)", (now_iso,))
            conn.execute(
                "INSERT INTO tenant_listing VALUES ('alice@example.com', ?, 'user')",
                (cleared_oid,),
            )
            conn.commit()
            conn.close()

            with mock.patch.dict(
                os.environ,
                {"PLX_EXCLUDED_PEOPLE_OIDS": excluded_oid},
                clear=False,
            ):
                guard, reason = sc._load_excluded_guard(state_dir=tmp)
            self.assertIsNone(reason)
            self.assertIsNotNone(guard)
            self.assertTrue(guard.directory_loaded)

            matters = [
                {
                    "matter_id": "m_ok",
                    "owner_person": "alice@example.com",
                    "kind": "conversation",
                    "subject_key": "t1",
                    "sources": {"records": []},
                    "basis_at": _ts(0),
                    "ready_at": _ts(0),
                    "next_act": "reply",
                },
                {
                    "matter_id": "m_excluded_oid",
                    "owner_person": excluded_oid,
                    "kind": "conversation",
                    "subject_key": "t2",
                    "sources": {"records": []},
                    "basis_at": _ts(0),
                    "next_act": "reply",
                },
                {
                    "matter_id": "m_non_email_undecidable",
                    "owner_person": "pool:operations",
                    "kind": "conversation",
                    "subject_key": "t3",
                    "sources": {"records": []},
                    "basis_at": _ts(0),
                    "next_act": "reply",
                },
            ]
            actions = [
                {
                    "action_key": "a1",
                    "person": "alice@example.com",
                    "at": _ts(1),
                    "system": "mail",
                    "kind": "mail_sent",
                    "thread_key": "t1",
                    "recipients": ["buyer@supplier.example"],
                    "not_human": "",
                }
            ]
            res = sc.score_matters(matters, actions, exclusion_guard=guard)
            self.assertIn("alice@example.com", res["by_person"])
            self.assertNotIn(excluded_oid, res["by_person"])
            self.assertNotIn("pool:operations", res["by_person"])
            self.assertEqual(res["by_person"]["alice@example.com"]["kind_score"], "1 of 1")
            self.assertEqual(res["by_person"]["alice@example.com"]["anticipation_score"], "1 of 1")
            self.assertEqual(res["by_person"]["alice@example.com"]["anticipation_rate"], 1.0)
            self.assertIn("excluded_people_omitted:2", res["not_measured"])

    def test_anticipation_rate_and_accept_edit_reject_promotion_gate(self):
        matters = [
            {
                "matter_id": "m1",
                "owner_person": "alice@example.com",
                "kind": "conversation",
                "subject_key": "t1",
                "sources": {"records": []},
                "basis_at": _ts(0),
                "ready_at": _ts(1),
                "next_act": "reply",
            },
            {
                "matter_id": "m2_late_prep",
                "owner_person": "alice@example.com",
                "kind": "conversation",
                "subject_key": "t2",
                "sources": {"records": []},
                "basis_at": _ts(0),
                "ready_at": _ts(5),  # prepared AFTER alice already acted at _ts(2)
                "next_act": "reply",
            },
        ]
        actions = [
            {
                "action_key": "a1",
                "person": "alice@example.com",
                "at": _ts(2),
                "system": "mail",
                "kind": "mail_sent",
                "thread_key": "t1",
                "not_human": "",
            },
            {
                "action_key": "a2",
                "person": "alice@example.com",
                "at": _ts(2),
                "system": "mail",
                "kind": "mail_sent",
                "thread_key": "t2",
                "not_human": "",
            },
            {
                "action_key": "a3_unanticipated",
                "person": "alice@example.com",
                "at": _ts(3),
                "system": "mail",
                "kind": "mail_sent",
                "thread_key": "t3",
                "not_human": "",
            },
        ]
        # 14 accepted_unchanged + 1 edited = 15 judged, 14/15 = 93.33% >= 90% -> eligible
        decisions = [
            {"person": "alice@example.com", "kind": "reply", "outcome": "accepted_unchanged"}
            for _ in range(14)
        ] + [
            {"person": "alice@example.com", "kind": "reply", "outcome": "edited"},
            {"person": "bob@example.com", "kind": "reply", "event": "confirmed"},
            {"person": "bob@example.com", "kind": "reply", "event": "dismissed"},
        ]
        res = sc.score_matters(matters, actions, decisions=decisions)
        alice = res["by_person"]["alice@example.com"]
        self.assertEqual(alice["real_acts"], 3)
        self.assertEqual(alice["anticipated_acts"], 1)
        self.assertEqual(alice["anticipation_score"], "1 of 3")
        self.assertAlmostEqual(alice["anticipation_rate"], round(1 / 3, 4))
        self.assertEqual(alice["accepted_unchanged"], 14)
        self.assertEqual(alice["edited"], 1)
        self.assertEqual(alice["rejected"], 0)
        self.assertEqual(alice["judged_total"], 15)
        self.assertTrue(alice["promotion_eligible"])

        bob = res["by_person"]["bob@example.com"]
        self.assertEqual(bob["accepted_unchanged"], 1)
        self.assertEqual(bob["rejected"], 1)
        self.assertEqual(bob["judged_total"], 2)
        self.assertFalse(bob["promotion_eligible"])



class DecisionsFromTheDeskJournal(unittest.TestCase):
    """The accept/reject decisions come from the prepared-writes desk's own journal (the one
    journal; assist.write_journal was never written and is dropped, migration 0145)."""

    def journal(self, n: int, *, now: datetime) -> Path:
        from operating.card_actions import Journal
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        path = sc.journal_path(tmp)
        path.parent.mkdir(parents=True)
        with Journal(path).locked() as j:
            self.fill(j, n, now)
        return path

    @staticmethod
    def fill(j, n: int, now: datetime) -> None:
        for i in range(n):
            j.append({"event": "prepared", "id": f"w{i}", "owner": f"p{i % 3}@example.com",
                      "at": now.isoformat(), "request": {"system": "planner",
                                                         "operation": "task_create"}})
            j.append({"event": "confirmed" if i % 2 == 0 else "dismissed", "id": f"w{i}",
                      "by": f"p{i % 3}@example.com", "at": now.isoformat()})
        j.append({"event": "outcome", "id": "w0", "at": now.isoformat(), "results": []})
        # a decision older than the window is left out
        j.append({"event": "prepared", "id": "old", "owner": "p0@example.com",
                  "at": (now - timedelta(days=30)).isoformat(), "request": {}})
        j.append({"event": "dismissed", "id": "old", "at": (now - timedelta(days=30)).isoformat()})

    def test_every_decision_of_the_window_once_with_its_items_person_at_1_10_60(self):
        now = _ts(0)
        for n in (1, 10, 60):
            with self.subTest(n=n):
                got, why = sc.fetch_decisions_from_journal(self.journal(n, now=now), days=7,
                                                           now=now)
                self.assertIsNone(why)
                self.assertEqual(len(got), n)
                self.assertEqual(sum(d["event"] == "confirmed" for d in got), (n + 1) // 2)
                self.assertEqual({d["system"] for d in got}, {"planner"})
                res = sc.score_matters([], [], decisions=got)
                self.assertEqual(res["totals"]["accepted_unchanged"] + res["totals"]["rejected"], n)

    def test_no_journal_or_a_broken_chain_is_said_never_an_empty_silence(self):
        tmp = Path(tempfile.mkdtemp())
        self.assertEqual(sc.fetch_decisions_from_journal(sc.journal_path(tmp)),
                         ([], "write_journal_absent"))
        path = self.journal(2, now=_ts(0))
        path.write_text(path.read_text().replace('"confirmed"', '"dismissed"', 1))
        self.assertEqual(sc.fetch_decisions_from_journal(path), ([], "write_journal_unreadable"))

if __name__ == "__main__":
    unittest.main()
