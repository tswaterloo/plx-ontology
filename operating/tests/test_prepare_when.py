"""Nothing expensive is prepared ahead of an open (``operating.prepare_when``, owner 2026-12-02).

Checked at the boundary: the switch is one explicit yes (unset, empty or any other word is
open-time); the background draft job and the prepared pass say ``prepares_on_open`` and call no
model; a person named on the command line still runs; the live cycle's skip is in
``test_autopilot_drafter.LiveCycle``."""
from __future__ import annotations

import io
import json
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from operating import assist_prepared, prepare_when, reply_drafts


class Switch(unittest.TestCase):
    def test_only_an_explicit_yes_prepares_ahead(self):
        for value in ("1", "true", "YES", " on "):
            self.assertTrue(prepare_when.ahead({prepare_when.AHEAD_ENV: value}), value)
        for value in ("", "0", "off", "no", "ahead please", "2"):
            self.assertFalse(prepare_when.ahead({prepare_when.AHEAD_ENV: value}), value)
        self.assertFalse(prepare_when.ahead({}))


class Background(unittest.TestCase):
    def test_the_open_replies_job_drafts_nothing_and_says_why(self):
        args = types.SimpleNamespace(state_dir="/nonexistent", store="/nonexistent", owner=[])
        out = io.StringIO()
        with mock.patch.dict("os.environ", {}, clear=False), redirect_stdout(out), \
                mock.patch.object(reply_drafts, "Kept", side_effect=AssertionError("drafted")):
            import os
            os.environ.pop(prepare_when.AHEAD_ENV, None)
            self.assertEqual(reply_drafts.cli(args, {}), 0)
        got = json.loads(out.getvalue())
        self.assertEqual((got["status"], got["reason"], got["wanted"]),
                         ("off", prepare_when.SKIPPED, 0))

    def test_the_prepared_pass_serves_nobody_unless_asked_ahead_or_a_person_is_named(self):
        import os
        env = {assist_prepared.ENV: "someone@ours.example"}
        with mock.patch.dict("os.environ", env, clear=False):
            os.environ.pop(prepare_when.AHEAD_ENV, None)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = assist_prepared.main(["run", "--store", "/x", "--state-dir", "/y"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue()),
                             {"status": "off", "reason": prepare_when.SKIPPED})
            os.environ[prepare_when.AHEAD_ENV] = "1"
            self.assertEqual(assist_prepared.prepared_for(os.environ), ["someone@ours.example"])


if __name__ == "__main__":
    unittest.main()
