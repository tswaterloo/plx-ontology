"""Wave 18 regression tests, re-cut 12-03 (ask-reopen-1203): a saved Ask chat citing sql://
query results opens as it is under the door mark it was read with; under any other mark
(missing, moved, unreadable) its statements are read again as the reader now and it is
withheld only when that re-check fails (``operator_api.ask_reopen``). Record handles beside
them are still decided by the read policy, every one."""
from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest import mock

from operator_api import ask_reopen
from operator_api.backend_ask import AskMixin

RID = "sql://24c61a07df9e1b55c651"
ANSWER = {"answer_id": "a1", "_door_mark": "door-v1", "cited": [
    {"result": RID, "query": "SELECT n FROM sales_invoices", "columns": ["n"], "rows": [["3"]]}]}


class _FakeAskBackend(AskMixin):
    def __init__(self, current_door: str | None, decided: dict | None = None,
                 now: dict | None = None) -> None:
        self._current_door = current_door
        self._decided = decided or {}
        self.grant_calls: list[list[str]] = []
        self.sql_calls: list[str] = []
        now = now if now is not None else {"columns": ["n"], "rows": [{"cells": ["3"]}]}

        def call(_tool, args):
            self.sql_calls.append(args["sql"])
            return now
        self.reads = SimpleNamespace(run=lambda reader, fn, **kw: fn(SimpleNamespace(_call=call)))

    def _ask_door_mark(self, reader):
        return self._current_door

    def feedback_grant(self, reader, handles):
        self.grant_calls.append(list(handles))
        return frozenset(), {h: self._decided.get(h, {"reason": "not_found"}) for h in handles}


class TestSavedAskSqlDoorMark(unittest.TestCase):
    def setUp(self) -> None:
        self.reader = SimpleNamespace(key="staff:alex", session=SimpleNamespace())
        ask_reopen._DECIDED.clear()
        self.addCleanup(ask_reopen._DECIDED.clear)
        patcher = mock.patch.object(ask_reopen, "keeps_out", lambda *a: True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sql_only_turn_opens_unread_when_door_mark_matches(self) -> None:
        b = _FakeAskBackend(current_door="door-v1")
        self.assertIsNone(b.ask_withheld(self.reader, [RID], answer=ANSWER))
        # Ephemeral sql:// handles never hit ontology feedback_grant, nor are read again
        self.assertEqual((b.grant_calls, b.sql_calls), ([], []))

    def test_missing_moved_or_unreadable_mark_is_rechecked_not_withheld_outright(self):
        for door, answer in (("door-v1", {**ANSWER, "_door_mark": None}),
                             ("door-v2", ANSWER), (None, ANSWER)):
            b = _FakeAskBackend(door)
            again: list[str] = []
            self.assertIsNone(b.ask_withheld(self.reader, [RID], answer=answer,
                                             rechecked=again))
            self.assertEqual((again, b.sql_calls), ([RID], [ANSWER["cited"][0]["query"]]))
        # the re-check fails: withheld, with its reason (a new decision: what one door
        # decided is remembered for that door)
        ask_reopen._DECIDED.clear()
        gone = _FakeAskBackend("door-v2", now={"columns": ["n"], "rows": []})
        self.assertEqual(gone.ask_withheld(self.reader, [RID], answer=ANSWER), ask_reopen.MOVED)
        ask_reopen._DECIDED.clear()
        refused = _FakeAskBackend("door-v2", now={"error": {"code": "not_permitted"}})
        self.assertEqual(refused.ask_withheld(self.reader, [RID], answer=ANSWER),
                         ask_reopen.REFUSED)

    def test_mixed_sql_and_record_handles_still_checks_every_record_handle(self) -> None:
        rec = "api://sage.oe_order_header/1@1"
        ok = _FakeAskBackend("door-v1", decided={rec: None})
        self.assertIsNone(ok.ask_withheld(self.reader, [RID, rec], answer=ANSWER))
        self.assertEqual(ok.grant_calls, [[rec]])

        refused = _FakeAskBackend("door-v1", decided={rec: {"reason": "denied"}})
        self.assertEqual(refused.ask_withheld(self.reader, [RID, rec], answer=ANSWER),
                         ask_reopen.SOURCE_CLOSED)


if __name__ == "__main__":
    unittest.main()
