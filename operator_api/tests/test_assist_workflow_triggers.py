"""The workflows page says whether scheduled and event workflows fire by themselves: read from
the trigger timer's own state, never assumed on. 12-02: the timer was installed but disabled
and the page showed 'Next <time>' on routines that never ran. Evidence label: isolated-fixture."""
from __future__ import annotations

import types
import unittest

from operator_api import assist_workflows as aw


class TriggerTimerState(unittest.TestCase):
    def setUp(self) -> None:
        aw._TIMER_SEEN.clear()
        self.t = 0.0

    def clock(self) -> float:
        return self.t

    def test_active_is_on_anything_else_is_off_with_the_state_said(self) -> None:
        on = aw.trigger_timer_state(run=lambda *a, **k: types.SimpleNamespace(stdout="active\n"), now=self.clock)
        self.assertEqual(on, ("on", ""))
        aw._TIMER_SEEN.clear()
        off = aw.trigger_timer_state(run=lambda *a, **k: types.SimpleNamespace(stdout="inactive\n"), now=self.clock)
        self.assertEqual(off, ("off", "plx-assist-workflows.timer is inactive"))

    def test_unreadable_is_unknown_with_the_reason_never_on(self) -> None:
        def boom(*a, **k):
            raise FileNotFoundError("systemctl")
        with self.assertLogs("operator_api.assist_workflows", level="WARNING"):
            state, why = aw.trigger_timer_state(run=boom, now=self.clock)
        self.assertEqual(state, "unknown")
        self.assertIn("FileNotFoundError", why)

    def test_read_at_most_once_a_minute(self) -> None:
        calls = []

        def run(*a, **k):
            calls.append(1)
            return types.SimpleNamespace(stdout="inactive")
        aw.trigger_timer_state(run=run, now=self.clock)
        self.t = 30.0
        aw.trigger_timer_state(run=run, now=self.clock)
        self.assertEqual(len(calls), 1)
        self.t = 61.0
        aw.trigger_timer_state(run=run, now=self.clock)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
