"""The triage reading's format (``chat_ask_model``). The per-message triage that gated reply
items and the registry's ``triage_none`` were removed 12-09: the per-person model pass
decides (``test_autopilot_propose``). Evidence: isolated-fixture."""
from __future__ import annotations

import unittest


class Reading(unittest.TestCase):
    def test_a_triage_reading_names_its_kind_and_work_and_an_unknown_kind_is_not_known(self):
        from operating import chat_ask_model as cam
        reply = ('[{"n": 1, "kind": "automated", "work": ""}, '
                 '{"n": 2, "kind": "fyi", "work": "send the sample to the new address"}, '
                 '{"n": 3, "kind": "Reply"}, {"n": 4, "kind": "urgent"}, '
                 '{"n": 5, "kind": "notice", "work": "' + "x" * 400 + '"}]')
        got = cam.parse(reply, 5)
        self.assertEqual(got[:3], [(False, "automated", ""),
                                   (False, "fyi", "send the sample to the new address"),
                                   (True, "reply", "")])
        self.assertIsNone(got[3])                       # not a kind: kept, never a no
        self.assertEqual(len(got[4][2]), cam.WORK_CHARS)
        self.assertEqual(cam.triage_of("fyi:send it"), ("fyi", "send it"))
        self.assertEqual(cam.triage_of("request"), ("", ""))   # an older yes/no reason


def load_tests(loader, _tests, _pattern):
    """Only this module's tests."""
    suite = unittest.TestSuite()
    for case in (Reading,):
        suite.addTests(case(name) for name in vars(case) if name.startswith("test_"))
    return suite


if __name__ == "__main__":
    unittest.main()
