"""Targeted regression tests for Wave 1 audit fixes:
1. Deep Research (deep=True) runs redo & ask_cover repair (send=True) on a multi-turn session.
2. Planner task_update resolves authoritative planId from prior / planner:* without trusting target.plan_id.
3. Assist job pieces expose plx.make_document and screen excluded content.
4. MeasureInfo exposes governed SQL from operating.measures.statement().
"""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

from integrations.people_exclusion import PeopleExclusion
from operating import autopilot_write as aw
from operating import autopilot_write_adapters as wa
from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operating.tests.test_autopilot_write import Transport
from operator_api import insights, simple_ask
from operator_api.auth import Reader
from operator_api.mock import MockBackend

OWNER = ("ana@plx.example", "33333333-3333-4333-8333-333333333333")
STAFF = ("sam@plx.example", "55555555-5555-4555-8555-555555555555")
HIDDEN = ("hidden@plx.example", "99999999-9999-4999-8999-999999999999")


def _session(who: tuple[str, str]):
    return fixture_session("plx", ["staff:demo"], channel=CHANNEL_CONSOLE,
                           subject_email=who[0], subject_oid=who[1])


@dataclass
class _FakeRan:
    final_text: str
    events: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)


class Wave1FixesTest(unittest.TestCase):
    def test_deep_research_runs_redo_and_cover_repair(self) -> None:
        turns: list[str] = []
        closed = {"session": False, "host": False}

        class FakeSession:
            alive = True

            def turn(self, prompt: str, on_line: Any, cancel: Any, **kw: Any) -> _FakeRan:
                turns.append(prompt)
                if len(turns) == 1:
                    return _FakeRan("Initial deep answer with $999,999 untraced.", [
                        {"type": "tool_call", "name": "plx.sql", "is_error": False,
                         "result": '{"result": "r1", "columns": ["x"], "rows": [{"cells": [10]}]}'},
                    ])
                return _FakeRan("Repaired deep answer with 10.")

            def close(self) -> None:
                closed["session"] = True

        class FakeAgent:
            def open_session(self, host: Any) -> FakeSession:
                return FakeSession()

        class FakeHost:
            def close(self) -> None:
                closed["host"] = True

        check_calls: list[bool] = []

        def fake_check(self_chk: Any, ran: Any, host: Any = None, send: bool = True):
            check_calls.append(send)
            return ("Cover repair prompt", lambda first, again: _FakeRan(
                again.final_text, [*first.events, *again.events], first.usage))

        with mock.patch.object(simple_ask, "host_for", return_value=FakeHost()), \
                mock.patch.object(simple_ask, "agent_for", return_value=FakeAgent()), \
                mock.patch.object(simple_ask.Checking, "hook", fake_check):
            out = simple_ask.run(
                asker=object(),
                session=_session(OWNER),
                question="Deep analysis of late POs",
                deep=True,
            )
        # Wave 30D: deterministic numeric grounding gate sends 1 bounded corrective turn
        # when an untraced substantive dollar figure ($999,999 vs 10) appears, while
        # Checking.hook stays passive/read-only (send=False, no post-hoc prose mutation).
        self.assertEqual(len(turns), 2)
        self.assertEqual(check_calls, [False])  # passive read-only check (send=False)
        self.assertTrue(closed["session"] and closed["host"])
        self.assertIn("Repaired deep answer with 10", out.text)
        self.assertNotIn("999,999", out.text)

    def test_planner_task_update_checks_authoritative_plan_not_untrusted_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grants = root / "grants.json"
            grants.write_text('{"schema": "plx-write-grants/v1", "grants": {"sam@plx.example": ["planner:plan-1"]}}')
            env = {aw.APPROVED_ENV: "planner_write", "PLX_WRITE_GRANTS_FILE": str(grants)}
            b = MockBackend()
            b.writes_environ = env
            b.autopilot_write_state = root / "ap"
            b.autopilot_owner = lambda r: r.session.subject_oid == OWNER[1]
            b.autopilot_adapters = {"planner_write": wa.PlannerAdapter(Transport(), environ=env)}
            reader = Reader(session=_session(STAFF), mode="mock", display_name="Sam", email=STAFF[0])
            may = b._pw_may(reader)
            person = b._pw_person(reader)

            # Untrusted target.plan_id MUST NOT grant access
            untrusted = {"kind": "planner_write", "operation": "task_update",
                         "target": {"task_id": "t1", "plan_id": "plan-1"}, "payload": {"title": "New"}}
            self.assertIsNotNone(may(person, untrusted))

            # Authoritative server-read prior.planId DOES grant access
            authoritative = {"kind": "planner_write", "operation": "task_update",
                             "target": {"task_id": "t1"}, "payload": {"title": "New"},
                             "prior": {"planId": "plan-1"}}
            self.assertIsNone(may(person, authoritative))

            # Wrong authoritative planId is refused
            wrong_plan = {"kind": "planner_write", "operation": "task_update",
                          "target": {"task_id": "t1"}, "payload": {"title": "New"},
                          "prior": {"planId": "plan-other"}}
            self.assertIsNotNone(may(person, wrong_plan))

            # Wildcard planner:* grant allows task_update
            grants.write_text('{"schema": "plx-write-grants/v1", "grants": {"sam@plx.example": ["planner:*"]}}')
            may_wild = b._pw_may(reader)
            self.assertIsNone(may_wild(person, {"kind": "planner_write", "operation": "task_update",
                                                "target": {"task_id": "t1"}, "payload": {"title": "New"}}))

    def test_assist_job_make_document_tool_creates_file_and_screens_content(self) -> None:
        from operating.assist_job import Sessions
        with tempfile.TemporaryDirectory() as tmp:
            sess = Sessions.__new__(Sessions)
            sess.person = OWNER[0]
            sess.state = Path(tmp)
            guard = PeopleExclusion([HIDDEN[1]])
            guard.attach_directory([(OWNER[1], OWNER[0], []), (HIDDEN[1], HIDDEN[0], [])])
            sess.people = guard
            docs: list[dict[str, Any]] = []
            tool = sess._make_document_tool(docs)

            # Screened content is refused
            refused = tool.call({"name": "Leak", "kind": "docx", "content": f"Note for {HIDDEN[0]}"})
            self.assertIn("refused", refused)
            self.assertEqual(docs, [])

            # Clean content creates a real .docx in UploadDesk
            ok = tool.call({"name": "PO Summary", "kind": "docx", "content": "# Late POs\n\nPO 106001 is 4 days late."})
            self.assertTrue(str(ok["file_id"]).startswith("f_"))
            self.assertEqual(ok["name"], "PO Summary.docx")
            self.assertGreater(ok["size"], 0)
            self.assertEqual(len(docs), 1)

    def test_measure_list_populates_governed_sql(self) -> None:
        listed = insights.measure_list()
        self.assertGreater(len(listed), 0)
        with_sql = [m for m in listed if m.sql and "SELECT" in m.sql.upper()]
        self.assertGreater(len(with_sql), 0)
        for m in with_sql:
            self.assertNotIn("FROM biz.", m.sql)


if __name__ == "__main__":
    unittest.main()
