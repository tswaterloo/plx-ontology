"""The app's model account: UAT first, COS while UAT is over its limit, back to UAT after;
every switch logged, a person alarmed when no account is usable or a login is refused, and
no token ever in the state, the log or a check (owner 12-10 and 12-13)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from operating import agent_environment as ae
from operating import model_account as ma
from operating import model_ledger

UAT, COS = "sk-ant-uat-test-0000", "sk-ant-cos-test-1111"
T0 = datetime(2026, 12, 13, 21, 0, tzinfo=timezone.utc)


class ModelAccountTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {ma.STATE_ENV: str(self.dir), "CLAUDE_CODE_OAUTH_TOKEN": UAT,
                    "PLX_AI_FALLBACK_OAUTH_TOKEN": COS, "PATH": "/usr/bin"}

    def test_uat_first_cos_while_uat_is_limited_and_uat_again_after(self):
        self.assertEqual(ma.choose(self.env, now=T0), ("uat", UAT))
        switch = ma.mark("uat", "rate_limit", environ=self.env, now=T0, source="doc:s7d3d")
        self.assertEqual((switch["from"], switch["to"]), ("uat", "cos"))
        self.assertIn("uat rate_limit (doc:s7d3d)", switch["why"])
        self.assertEqual(ma.choose(self.env, now=T0 + timedelta(minutes=5)), ("cos", COS))
        # its limit over: UAT again with no write; a probe reading it ok logs the switch back
        later = T0 + timedelta(minutes=ma.RETRY_MINUTES + 1)
        self.assertEqual(ma.choose(self.env, now=later)[0], "uat")
        back = ma.mark("uat", "ok", environ=self.env, now=T0 + timedelta(minutes=30),
                       source="login_probe")
        self.assertEqual((back["from"], back["to"]), ("cos", "uat"))
        log = [json.loads(x) for x in (self.dir / "switches.jsonl").read_text().splitlines()]
        self.assertEqual([(x["from"], x["to"]) for x in log], [("uat", "cos"), ("cos", "uat")])
        self.assertTrue(all(x["at"] for x in log))

    def test_no_token_in_the_state_the_log_or_a_check_and_files_are_group_only(self):
        ma.mark("uat", "authentication", environ=self.env, now=T0)
        ma.mark("cos", "rate_limit", environ=self.env, now=T0)
        texts = [p.read_text() for p in self.dir.iterdir() if p.is_file()]
        texts.append(json.dumps(ma.checks(T0, self.env)))
        self.assertFalse(any(UAT in t or COS in t for t in texts))
        for name in ("state.json", "switches.jsonl", "state.lock"):
            mode = stat.S_IMODE((self.dir / name).stat().st_mode)
            self.assertEqual((mode & 0o007, mode & 0o060), (0, 0o060), name)

    def test_a_person_is_alarmed_when_no_account_is_usable_or_a_login_is_refused(self):
        quiet = {c["name"]: c["state"] for c in ma.checks(T0, self.env)}
        self.assertEqual(set(quiet.values()), {"ok"})
        ma.mark("uat", "rate_limit", environ=self.env, now=T0)
        one = {c["name"]: c for c in ma.checks(T0, self.env)}
        self.assertEqual(one["model_account:all_limited"]["state"], "ok")   # COS carries it
        ma.mark("cos", "authentication", environ=self.env, now=T0)
        both = {c["name"]: c for c in ma.checks(T0 + timedelta(minutes=1), self.env)}
        self.assertEqual((both["model_account:all_limited"]["state"],
                          both["model_account:all_limited"]["level"]), ("breach", "critical"))
        self.assertEqual(both["model_account:cos:login"]["state"], "breach")
        self.assertIn("renew it", both["model_account:cos:login"]["detail"])
        # none usable: UAT is tried (and fails loudly), never a person's login
        self.assertEqual(ma.choose(self.env, now=T0 + timedelta(minutes=1)), ("uat", UAT))

    def test_agent_environment_carries_only_the_chosen_token(self):
        with mock.patch.dict(os.environ, {ma.STATE_ENV: str(self.dir)}):
            env = ae.agent_environment(self.env)
            self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], UAT)
            self.assertNotIn("PLX_AI_FALLBACK_OAUTH_TOKEN", env)
            ma.mark("uat", "rate_limit", environ=self.env)
            self.assertEqual(ae.agent_environment(self.env)["CLAUDE_CODE_OAUTH_TOKEN"], COS)
            # pinned (the login probe reads each account): that account's token
            pinned = ae.agent_environment({**self.env, ma.PIN_ENV: "uat"})
            self.assertEqual(pinned["CLAUDE_CODE_OAUTH_TOKEN"], UAT)
        # a job given no app token (a Spark run is given one; a hand run none) keeps its own
        bare = {k: v for k, v in self.env.items() if "TOKEN" not in k}
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", ae.agent_environment(bare))

    def test_a_failed_call_moves_the_choice_and_other_reasons_move_nothing(self):
        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(model_ledger, "path", return_value=None):
            model_ledger.record("x", seconds=1.0, ok=False, reason="timeout")
            model_ledger.record("x", seconds=1.0, ok=False, reason="no_answer")
            self.assertEqual(ma.choose(self.env)[0], "uat")
            model_ledger.record("x", seconds=1.0, ok=False, reason="rate_limited")
            self.assertEqual(ma.choose(self.env)[0], "cos")
        self.assertIsNone(ma.mark("uat", "weird", environ=self.env))
        self.assertIsNone(ma.mark("personal", "ok", environ=self.env))

    def test_a_failed_probe_of_the_limited_account_never_marks_the_one_in_use(self):
        """UAT limited, COS in use; the hourly probe of UAT (pinned)
        fails rate_limited. Only UAT is marked: COS stays in use (not both down)."""
        from operating import claude_logins
        ma.mark("uat", "rate_limit", environ=self.env)
        self.assertEqual(ma.choose(self.env)[0], "cos")
        done = mock.Mock(returncode=1, stderr="", stdout=json.dumps(
            {"is_error": True, "result": "API Error: 429 rate limit"}))
        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(model_ledger, "path", return_value=None), \
                mock.patch("operating.chat_ask_model.credential_path_safe", return_value=True):
            got = claude_logins.probe({**self.env, ma.PIN_ENV: "uat"},
                                      run=lambda *a, **k: done)
        self.assertEqual(got["verdict"], "rate_limited")
        held = ma.read(self.env)["accounts"]
        self.assertNotIn("cos", held)
        self.assertEqual(ma.choose(self.env), ("cos", COS))

    def test_an_app_job_without_a_token_makes_no_call_and_is_alarmed(self):
        bare = {k: v for k, v in self.env.items() if "TOKEN" not in k}
        app = dict(bare, **{ma.REQUIRED_ENV: "1"})
        with self.assertRaises(ma.ModelAccountMissing):
            ae.agent_environment(app)
        missing = {c["name"]: c for c in ma.checks(T0, app)}["model_account:missing"]
        self.assertEqual((missing["state"], missing["level"]), ("breach", "critical"))
        ok = {c["name"]: c for c in ma.checks(T0, dict(self.env, **{ma.REQUIRED_ENV: "1"}))}
        self.assertEqual(ok["model_account:missing"]["state"], "ok")
        self.assertEqual(ae.agent_environment(dict(self.env, **{ma.REQUIRED_ENV: "1",
                                                              ma.STATE_ENV: str(self.dir)}))
                         ["CLAUDE_CODE_OAUTH_TOKEN"], UAT)

    def test_an_unwritable_state_is_logged_and_the_call_stands(self):
        env = dict(self.env, **{ma.STATE_ENV: "/proc/plx-model-account-cannot-be-here"})
        with self.assertLogs(ma.LOG, "WARNING"):
            self.assertIsNone(ma.mark("uat", "rate_limit", environ=env))
        self.assertEqual(ma.choose(env)[0], "uat")


if __name__ == "__main__":
    unittest.main()


class CallSitesFailOneJobTest(unittest.TestCase):
    """An app job with no model account token: each model call site returns its own typed
    failure (reason ModelAccountMissing in the model ledger) and never starts the CLI, so one
    job fails with that reason and no service loop dies (coordinator 12-13)."""

    def setUp(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CODE_OAUTH_TOKEN", "PLX_AI_FALLBACK_OAUTH_TOKEN",
                            "PLX_CLAUDE_CODE_OAUTH_TOKEN")}
        env.update({ma.REQUIRED_ENV: "1", "PLX_CHAT_ASK_CLAUDE": "/usr/bin/true",
                    "PLX_CHAT_ASK_CLAUDE_HOME": "/var/lib/plx-autopilot/claude-home"})
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        self.reasons = []
        self.enterContext(mock.patch.object(
            model_ledger, "record",
            side_effect=lambda feature, **kw: self.reasons.append(kw.get("reason"))))
        self.started = mock.Mock(side_effect=AssertionError("the CLI was started"))
        self.enterContext(mock.patch("operating.chat_ask_model.credential_path_safe",
                                     return_value=True))

    def test_each_site_returns_its_failure(self):
        from operating import assist_readings, document_readings
        self.assertIsNone(assist_readings.claude_call("haiku", "s", "p", call=self.started))
        self.assertIsNone(document_readings.claude_read("haiku", call=self.started)("s", "u"))
        from operating import chat_ask_model
        got = chat_ask_model.claude_classify(binary="/usr/bin/true", call=self.started)(
            [{"text": "x"}])
        self.assertTrue(all(v is None for v in got))
        self.started.assert_not_called()
        self.assertEqual(set(self.reasons), {"ModelAccountMissing"})
        self.assertEqual(len(self.reasons), 3)
