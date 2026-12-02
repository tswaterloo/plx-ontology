"""Wave 18 regression tests: fail-closed permission door-mark verification for saved Ask
chats citing ephemeral sql:// query-result handles."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from operator_api.backend_ask import AskMixin


class _FakeAskBackend(AskMixin):
    def __init__(self, current_door: str | None, decided: dict | None = None) -> None:
        self._current_door = current_door
        self._decided = decided or {}
        self.grant_calls: list[list[str]] = []

    def _ask_door_mark(self, reader):
        return self._current_door

    def feedback_grant(self, reader, handles):
        self.grant_calls.append(list(handles))
        return frozenset(), {h: self._decided.get(h, {"reason": "not_found"}) for h in handles}


class TestSavedAskSqlDoorMark(unittest.TestCase):
    def setUp(self) -> None:
        self.reader = SimpleNamespace(key="staff:alex", session=SimpleNamespace())

    def test_sql_only_turn_allowed_when_door_mark_matches(self) -> None:
        b = _FakeAskBackend(current_door="door-v1")
        got = b.ask_withheld(
            self.reader,
            ["sql://24c61a07df9e1b55c651", "sql://c0ecc7e5ae45809a141d"],
            sql_door_mark="door-v1",
        )
        self.assertIsNone(got)
        # Ephemeral sql:// handles never hit ontology feedback_grant
        self.assertEqual(b.grant_calls, [])

    def test_sql_turn_fails_closed_when_door_mark_missing_changed_or_unreadable(self) -> None:
        handles = ["sql://24c61a07df9e1b55c651"]
        # Missing saved mark -> withheld
        self.assertEqual(_FakeAskBackend("door-v1").ask_withheld(self.reader, handles), "withheld")
        # Permissions moved -> withheld
        self.assertEqual(
            _FakeAskBackend("door-v2").ask_withheld(self.reader, handles, sql_door_mark="door-v1"),
            "withheld",
        )
        # Live door unreadable -> withheld
        self.assertEqual(
            _FakeAskBackend(None).ask_withheld(self.reader, handles, sql_door_mark="door-v1"),
            "withheld",
        )

    def test_mixed_sql_and_record_handles_still_checks_every_record_handle(self) -> None:
        rec = "api://sage.oe_order_header/1@1"
        ok = _FakeAskBackend("door-v1", decided={rec: None})
        self.assertIsNone(
            ok.ask_withheld(self.reader, ["sql://24c61a07df9e1b55c651", rec], sql_door_mark="door-v1")
        )
        self.assertEqual(ok.grant_calls, [[rec]])

        refused = _FakeAskBackend("door-v1", decided={rec: {"reason": "denied"}})
        self.assertEqual(
            refused.ask_withheld(self.reader, ["sql://24c61a07df9e1b55c651", rec], sql_door_mark="door-v1"),
            "withheld",
        )


if __name__ == "__main__":
    unittest.main()
