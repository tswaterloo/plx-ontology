"""Wave 6C unit tests: Assist plan recipient hygiene, self-email guard, unparsable plan
recovery, stale >30d promise/wait aging, within-14d deduplication, and supplier_issues
Teams comm_text fast path.

Uses synthetic people and companies only (no real employee names).
Evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
import unittest

from operating import assist_matters as am
from operating import assist_plan as plan
from operating import assist_plan_hygiene as aph
from operating import assist_waits as aw
from operating import business_documents as bd
from operating.tests import test_assist_matters as base

NOW, ANN, BOB, OUT = base.NOW, base.ANN, base.BOB, base.OUT


class RecipientHygieneTests(unittest.TestCase):
    def setUp(self):
        self.names = {
            "p-alice": "Alice Mercer",
            "alice@ours.example": "Alice Mercer",
            "p-bob": "Bob Sterling",
            "bob@ours.example": "Bob Sterling",
            "p-alex1": "Alex Carter",
            "alex.c@ours.example": "Alex Carter",
            "p-alex2": "Alex Nguyen",
            "alex.n@ours.example": "Alex Nguyen",
        }
        self.addresses = {
            "alice@ours.example": frozenset({"p-alice"}),
            "bob@ours.example": frozenset({"p-bob"}),
            "alex.c@ours.example": frozenset({"p-alex1"}),
            "alex.n@ours.example": frozenset({"p-alex2"}),
        }
        self.directory = aph.build_recipient_directory(
            self.names, self.addresses, extra_emails=["clara.jensen@vendor.example"],
        )

    def test_resolves_unambiguous_names_and_strips_prose_non_emails(self):
        clean, unresolved, stripped_self = aph.normalize_recipients(
            [
                "Alice Mercer",
                "Bob (internal; email address not in record)",
                "clara.jensen",
                "WarehouseDesk",
                "Devon (current thread, address not in record)",
                "Alex",  # ambiguous: two Alexes
                "External Contact <contact@supplier.example>",
            ],
            owner_emails={"owner@ours.example"},
            directory=self.directory,
        )
        self.assertEqual(
            clean,
            [
                "alice@ours.example",
                "bob@ours.example",
                "clara.jensen@vendor.example",
                "contact@supplier.example",
            ],
        )
        self.assertFalse(stripped_self)
        self.assertTrue(all("@" in addr for addr in clean))
        self.assertIn("WarehouseDesk", unresolved)
        self.assertIn("Alex", unresolved)

    def test_self_email_guard_strips_owner_and_drops_self_only_email_act(self):
        acts = [
            {"act": "new_message", "to": ["ALICE@ours.example"], "about": "remind myself"},
            {"act": "reply", "to": ["alice@ours.example", "Bob Sterling"], "about": "update"},
            {"act": "system_write", "to": ["alice@ours.example"], "about": "log receipt"},
        ]
        sanitized = aph.sanitize_plan_acts(
            acts,
            owner_emails={"alice@ours.example"},
            directory=self.directory,
        )
        self.assertEqual([a["act"] for a in sanitized], ["reply", "system_write"])
        self.assertEqual(sanitized[0]["to"], ["bob@ours.example"])
        self.assertEqual(sanitized[1]["to"], [])

    def test_item_of_cleans_already_stored_plans_and_drafts_at_read_time(self):
        row = {
            "matter_id": "m-read-hygiene",
            "owner_person": "p-alice",
            "kind": "wait",
            "source": "emails",
            "subject": "Order status",
            "title": "Waiting for ETA from Bob",
            "detail": "Waiting for ETA",
            "quote": "Can you share the ETA?",
            "sender": "vendor@supplier.example",
            "tsender": "",
            "counterpart": "Bob Sterling",
            "next_act": "reply",
            "state": "open",
            "verified_at": NOW,
            "verify_note": "",
            "plan_status": "planned",
            "plan_reason": "",
            "plan_at": NOW,
            "requested_at": None,
            "basis_at": NOW,
            "due_at": None,
            "touched_at": NOW,
            "legacy_item_id": None,
            "sources": {},
            "audiences": [],
            "markings": [],
            "handles": [],
            "plan": {
                "ver": 1,
                "why": "Follow up on the shipment.",
                "acts": [
                    {"act": "new_message", "to": ["alice@ours.example"], "about": "self note"},
                    {
                        "act": "reply",
                        "to": [
                            "alice@ours.example",
                            "Bob Sterling",
                            "Pat (address not in record)",
                            "WarehouseDesk",
                        ],
                        "about": "ask for ETA",
                    },
                ],
            },
        }
        item = am.item_of(row, names=self.names, addresses=self.addresses, now=NOW)
        self.assertEqual(item["to"], ["bob@ours.example"])
        self.assertTrue(all("alice@ours.example" not in f.lower() for f in item["facts"]))
        self.assertTrue(all("address not in record" not in f.lower() for f in item["facts"]))

        # Drafted reply with self-email + bare prose is also sanitized at read time
        row["plan_status"] = "drafted"
        row["plan"] = {
            "prepared": {
                "draft": {
                    "to": ["alice@ours.example", "WarehouseDesk", "vendor@supplier.example"],
                    "body": "Checking in on the ETA.",
                }
            }
        }
        drafted = am.item_of(row, names=self.names, addresses=self.addresses, now=NOW)
        self.assertEqual(drafted["to"], ["vendor@supplier.example"])


class PlanParserHardeningTests(unittest.TestCase):
    def test_recovers_wrapped_fenced_trailing_comma_and_newline_json(self):
        wrapped = 'Here is the plan:\n```json\n{"plan": {"acts": [{"act": "nudge", "to": "bob@ours.example", "about": "Line 1\nLine 2",}], "why": "Waiting\nfor reply",}}\n```'
        got = plan.parse(wrapped)
        self.assertEqual(got["status"], "planned")
        self.assertEqual(got["plan"]["acts"][0]["act"], "new_message")
        self.assertEqual(got["plan"]["acts"][0]["to"], ["bob@ours.example"])
        self.assertIn("Line 1", got["plan"]["acts"][0]["about"])

    def test_recovers_single_act_object_actions_key_and_synonyms(self):
        single = json.dumps({"act": "follow-up", "to": "clara@vendor.example", "why": "Overdue wait"})
        got_single = plan.parse(single)
        self.assertEqual(got_single["status"], "planned")
        self.assertEqual(got_single["plan"]["acts"][0]["act"], "new_message")
        self.assertEqual(got_single["plan"]["acts"][0]["to"], ["clara@vendor.example"])

        actions_shape = json.dumps({
            "actions": [{"action": "no_action_needed"}],
            "summary": "Already handled in a later message.",
        })
        got_actions = plan.parse(actions_shape)
        self.assertEqual(got_actions["status"], "planned")
        self.assertEqual(got_actions["plan"]["acts"][0]["act"], "nothing")

        bare_str_act = json.dumps({"steps": ["nothing"], "why": "Thread is closed."})
        got_bare = plan.parse(bare_str_act)
        self.assertEqual(got_bare["status"], "planned")
        self.assertEqual(got_bare["plan"]["acts"][0]["act"], "nothing")

    def test_self_email_only_plan_falls_back_to_nothing_when_sanitized(self):
        raw = json.dumps({
            "acts": [{"act": "new_message", "to": ["alice@ours.example"], "about": "ping self"}],
            "why": "Check status",
        })
        got = plan.parse(raw, owner_emails=["alice@ours.example"], sanitize_recipients=True)
        self.assertEqual(got["status"], "planned")
        self.assertEqual(got["plan"]["acts"][0]["act"], "nothing")
        self.assertEqual(got["plan"]["acts"][0]["to"], [])

    def test_strict_failures_remain_unparsable(self):
        for bad in (
            '{"acts": [], "why": "x"}',
            '{"acts": [{"act": "unknown_magic"}], "why": "x"}',
            '{"acts": [{"act": "reply"}]}',
            "plain text without json",
        ):
            self.assertEqual(plan.parse(bad), {"status": "failed", "reason": "unparsable"}, bad)
        self.assertEqual(plan.parse(None), {"status": "failed", "reason": "no_answer"})


class PlanRecoveryAndWaitsHygienePgTests(unittest.TestCase):
    setUpClass = classmethod(base.Matters.setUpClass.__func__)
    setUp = base.Matters.setUp
    biz_tables = base.Matters.biz_tables
    mail = base.Matters.mail
    read = base.Matters.read
    cycle = base.Matters.cycle

    def test_run_plans_retries_old_plan_ver_unparsable_once_and_sanitizes_recipients(self):
        t0 = NOW - dt.timedelta(hours=3)
        h = self.mail("t-retry", OUT, ["ann@ours.example"], at=t0, box=ANN)
        self.read(h, thread="t-retry", actor=ANN, at=t0)
        self.cycle()
        # Simulate an old plan_ver=1 unparsable failure stuck in Postgres
        self.pg.execute(
            "UPDATE assist.matters SET plan_status = 'failed', plan_reason = 'unparsable', plan_ver = 1"
        )
        answer = json.dumps({
            "plan": {
                "acts": [
                    {"act": "new_message", "to": ["ann@ours.example"], "about": "self"},
                    {"act": "reply", "to": ["ann@ours.example", "p-bob", "UnknownDesk"], "about": "reply"},
                ],
                "why": "Forward to Bob",
            }
        })
        out = plan.run_plans(
            self.pg,
            lambda _prompt: answer,
            lambda m: m["title"],
            lambda ms: {m["matter_id"]: ([], 0) for m in ms},
            model="stand-in",
            now=NOW,
        )
        self.assertEqual((out["matters"], out["planned"]), (1, 1))
        status, ver, stored = self.pg.execute(
            "SELECT plan_status, plan_ver, plan FROM assist.matters"
        ).fetchone()
        self.assertEqual((status, ver), ("planned", plan.PLAN_VER))
        self.assertEqual([a["act"] for a in stored["acts"]], ["reply"])
        self.assertEqual(stored["acts"][0]["to"], ["bob@ours.example"])

        # A matter that fails at current PLAN_VER must NOT infinite-loop on subsequent runs
        self.pg.execute(
            "UPDATE assist.matters SET plan_status = 'failed', plan_reason = 'unparsable', plan_ver = %s",
            (plan.PLAN_VER,),
        )
        again = plan.run_plans(
            self.pg,
            lambda _prompt: "still not json",
            lambda m: m["title"],
            lambda ms: {m["matter_id"]: ([], 0) for m in ms},
            model="stand-in",
            now=NOW,
        )
        self.assertEqual(again["matters"], 0)

    def test_stale_wait_promise_aging_and_within_14d_dedup(self):
        # 1) Stale >30d promise and wait -> aged out
        old = NOW - dt.timedelta(days=45)
        recent = NOW - dt.timedelta(days=5)
        for mid, kind, subj, basis, due, title, cp in [
            ("stale-p", "promise", "s-p1", old, None, "You said: bring printed batch shortly", "Vendor A"),
            ("stale-w", "wait", "s-w1", old, old + dt.timedelta(days=2), "Waiting for freight quote from Apex", "Apex"),
            ("future-due-p", "promise", "s-p2", old, NOW + dt.timedelta(days=5), "You said: send Q1 forecast", "Vendor B"),
            ("req-stale-p", "promise", "s-p3", old, None, "You said: review compliance file", "Vendor C"),
            ("fresh-w1", "wait", "f-w1", recent - dt.timedelta(days=3), None, "Waiting for freight quote from Apex", "Apex"),
            ("fresh-w2", "wait", "f-w2", recent, None, "Waiting for the freight quote from Apex", "Apex"),
            ("po-w1", "wait", "po-1", recent - dt.timedelta(days=2), None, "Waiting for confirmation on PO1001", "Apex"),
            ("po-w2", "wait", "po-2", recent, None, "Waiting for confirmation on PO1002", "Apex"),
            ("old-conv", "conversation", "c-old", old, None, "Old customer question", "Vendor D"),
        ]:
            self.pg.execute(
                "INSERT INTO assist.matters (matter_id, owner_person, kind, subject_key, sources, "
                "basis_at, due_at, title, detail, next_act, state, counterpart) VALUES "
                "(%s, %s, %s, %s, '{\"readings\":[]}'::jsonb, %s, %s, %s, %s, 'ask_person', 'open', %s)",
                (mid, ANN, kind, subj, basis, due, title, title, cp),
            )
        # Recent user draft request protects req-stale-p from stale aging
        self.pg.execute(
            "INSERT INTO assist.matter_log (matter_id, at, what, detail) VALUES (%s, %s, 'requested', '{}'::jsonb)",
            ("req-stale-p", recent),
        )
        res = aw.reverify(self.pg, now=NOW)
        self.assertEqual(res["stale_aged_out"], 2)
        self.assertEqual(res["duplicates_closed"], 1)

        states = dict(
            self.pg.execute("SELECT matter_id, (state, done_reason) FROM assist.matters").fetchall()
        )
        self.assertEqual(states["stale-p"], ("done", "stale_aged_out"))
        self.assertEqual(states["stale-w"], ("done", "stale_aged_out"))
        self.assertEqual(states["future-due-p"], ("open", None))
        self.assertEqual(states["req-stale-p"], ("open", None))
        self.assertEqual(states["old-conv"], ("open", None))        # conversations never auto-aged
        self.assertEqual(states["fresh-w1"], ("done", "duplicate_superseded"))
        self.assertEqual(states["fresh-w2"], ("open", None))        # newest kept
        self.assertEqual(states["po-w1"], ("open", None))           # distinct PO codes never merged
        self.assertEqual(states["po-w2"], ("open", None))

    def test_read_time_dedupe_list_items_keeps_drafted_and_distinct_codes(self):
        t_new = NOW - dt.timedelta(days=1)
        t_old = NOW - dt.timedelta(days=6)
        items = [
            {"item_id": "1", "owner": ANN, "kind_of_matter": "wait", "sender": "Apex",
             "summary": "Waiting for freight quote from Apex", "subject": "", "note": "", "basis_at": t_new, "body": ""},
            {"item_id": "2", "owner": ANN, "kind_of_matter": "wait", "sender": "Apex",
             "summary": "Waiting for the freight quote from Apex", "subject": "", "note": "", "basis_at": t_old, "body": "Drafted nudge"},
            {"item_id": "3", "owner": ANN, "kind_of_matter": "wait", "sender": "Apex",
             "summary": "Waiting for quote on PO4401", "subject": "", "note": "", "basis_at": t_new, "body": ""},
            {"item_id": "4", "owner": ANN, "kind_of_matter": "wait", "sender": "Apex",
             "summary": "Waiting for quote on PO4402", "subject": "", "note": "", "basis_at": t_old, "body": ""},
        ]
        deduped = aph.dedupe_list_items(items)
        self.assertEqual([i["item_id"] for i in deduped], ["2", "3", "4"])


class SupplierIssuesTeamsFastPathTests(unittest.TestCase):
    def _fake_pg_conn(self, responses: dict[str, list[tuple]], *, words=("value_text", "chunk_text")):
        executed: list[str] = []

        class _Cursor:
            def __init__(self, rows):
                self._rows = rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        class _Inner:
            def execute(self, sql, params=None):
                executed.append(sql)
                if "to_regclass('biz.comm_text_state')" in sql:
                    return _Cursor(responses["regclass"])
                if "FROM biz.comm_text_state" in sql:
                    return _Cursor(responses["state"])
                if "FROM biz.comm_text" in sql:
                    return _Cursor(responses["main"])
                if "WHERE field_id > %(built)s" in sql:
                    return _Cursor(responses["tail_fids"])
                if "WHERE f.field_id = ANY(%(fids)s::bigint[])" in sql:
                    return _Cursor(responses["tail_rows"])
                return _Cursor(responses["fallback"])

        class _Conn:
            postgres = True
            _lock = threading.Lock()
            _pg = _Inner()

            def __init__(self, w):
                self.words = w

        return _Conn(words), executed

    def test_uses_comm_text_plus_tail_and_deduplicates_chunks(self):
        conn, executed = self._fake_pg_conn({
            "regclass": [("biz.comm_text_state",)],
            "state": [(1000, {"build_days": None})],
            "main": [
                (10, "TeamsChatMessage:m1", b"rejected lot 5511"),
                (20, "TeamsChannelMessage:c1", b"NCR opened on lot 5512"),
            ],
            "tail_fids": [(1005,)],
            "tail_rows": [
                (10, "TeamsChatMessage:m1", b"rejected lot 5511"),  # duplicate chunk_id
                (30, "TeamsChatMessage:m2", b"quarantined drum 8801"),
            ],
            "fallback": [],
        })
        rows = bd._pg_issue_teams(conn, bd.dt.fts_query(bd.ISSUE_WORDS))
        self.assertEqual(
            rows,
            [
                ("TeamsChatMessage:m1", b"rejected lot 5511"),
                ("TeamsChannelMessage:c1", b"NCR opened on lot 5512"),
                ("TeamsChatMessage:m2", b"quarantined drum 8801"),
            ],
        )
        self.assertTrue(any("FROM biz.comm_text" in s for s in executed))
        self.assertTrue(any("WHERE field_id > %(built)s" in s for s in executed))

    def test_falls_back_to_range_scan_without_comm_text_and_fails_closed_without_words(self):
        conn, executed = self._fake_pg_conn({
            "regclass": [(None,)],
            "state": [],
            "main": [],
            "tail_fids": [],
            "tail_rows": [],
            "fallback": [("TeamsChatMessage:f1", b"deviation noted")],
        })
        rows = bd._pg_issue_teams(conn, bd.dt.fts_query(bd.ISSUE_WORDS))
        self.assertEqual(rows, [("TeamsChatMessage:f1", b"deviation noted")])
        self.assertFalse(any("FROM biz.comm_text" in s for s in executed))
        self.assertTrue(any("TeamsChatMessage:" in s and "TeamsChannelMessage:" in s for s in executed))

        no_words, _ = self._fake_pg_conn({"regclass": [(None,)]}, words=())
        with self.assertRaises(sqlite3.OperationalError):
            bd._pg_issue_teams(no_words, bd.dt.fts_query(bd.ISSUE_WORDS))


class TodoSqlParamParityTests(unittest.TestCase):
    def test_every_todo_sql_call_passes_all_placeholders(self):
        import ast, inspect, re
        needed = set(re.findall(r"%\(([a-zA-Z0-9_]+)\)s", plan._todo_sql()))
        self.assertIn("plan_ver", needed)
        tree = ast.parse(inspect.getsource(plan))
        checked = 0
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and len(node.args) >= 2
                and any(
                    isinstance(sub, ast.Name) and sub.id in ("_todo_sql", "_todo_shown_sql")
                    for sub in ast.walk(node.args[0])
                )
            ):
                params = node.args[1]
                self.assertIsInstance(params, ast.Dict, "todo SQL params must be a dict literal")
                keys = {k.value for k in params.keys if isinstance(k, ast.Constant)}
                missing = needed - keys
                self.assertEqual(missing, set(), f"Missing SQL params at line {node.lineno}: {missing}")
                checked += 1
        self.assertGreaterEqual(checked, 2)


if __name__ == "__main__":
    unittest.main()
