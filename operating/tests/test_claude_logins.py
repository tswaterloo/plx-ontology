"""The model logins' alarms (operating.claude_logins): an expired or rejected login reaches
the alarm pass as a named breach, with no token or reply text in it."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from operating import chat_ask_model as cam
from operating import claude_logins as cl

NOW = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)


def put_login(home: Path, minutes_left: float, refresh: bool = False) -> None:
    (home / ".claude").mkdir(parents=True)
    oauth = {"accessToken": "SECRET-ACCESS", "expiresAt": int(
        (NOW + timedelta(minutes=minutes_left)).timestamp() * 1000)}
    if refresh:
        oauth["refreshToken"] = "SECRET-REFRESH"
    (home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth}))


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = {cl.HOME_ENV: str(self.root / "product"), cl.SOURCE_ENV: str(self.root / "src")}
        self.state = self.root / "state"
        self.state.mkdir()

    def by_name(self, checks):
        return {c["name"]: c for c in checks}


class TokenExpiry(Fixture):
    def test_an_expired_product_token_is_a_critical_breach_that_names_no_secret(self):
        put_login(self.root / "product", -90)
        put_login(self.root / "src", 300, refresh=True)
        got = self.by_name(cl.token_checks(NOW, self.env))
        self.assertEqual(got["claude_login:product"]["state"], "breach")
        self.assertEqual(got["claude_login:product"]["level"], "critical")
        self.assertEqual(got["claude_login:source"]["state"], "ok")
        self.assertNotIn("SECRET", json.dumps(got))

    def test_a_token_inside_its_grace_and_a_valid_one_are_ok(self):
        put_login(self.root / "product", -5)
        put_login(self.root / "src", 300)
        got = self.by_name(cl.token_checks(NOW, self.env))
        self.assertEqual({c["state"] for c in got.values()}, {"ok"})

    def test_a_missing_or_unreadable_login_file_is_a_breach_not_silence(self):
        put_login(self.root / "src", 300)   # the product home has no file at all
        got = self.by_name(cl.token_checks(NOW, self.env))
        self.assertEqual(got["claude_login:product"]["state"], "breach")
        (self.root / "src" / ".claude" / ".credentials.json").write_text("{not json")
        got = self.by_name(cl.token_checks(NOW, self.env))
        self.assertEqual(got["claude_login:source"]["state"], "breach")


class ProbeVerdicts(Fixture):
    def write(self, *oks, age_min=10):
        for i, ok in enumerate(reversed(oks)):
            cl.write_status(self.state, {"ok": ok, "verdict": "ok" if ok else "login_rejected",
                                         "seconds": 3.0},
                            NOW - timedelta(minutes=age_min + 60 * (len(oks) - 1 - i)))

    def check(self):
        return cl.probe_checks(self.state, NOW)[0]

    def test_no_probe_ever_is_a_breach(self):
        self.assertEqual(self.check()["state"], "breach")

    def test_two_failed_probes_in_a_row_are_critical_one_is_not_yet(self):
        self.write(False, True)
        self.assertEqual(self.check()["state"], "ok")
        self.write(False, False)
        got = self.check()
        self.assertEqual((got["state"], got["level"]), ("breach", "critical"))

    def test_a_probe_that_stopped_running_is_a_breach(self):
        self.write(True, age_min=cl.PROBE_STALE_MINUTES + 30)
        got = self.check()
        self.assertEqual(got["state"], "breach")
        self.assertIn("last ran", got["detail"])

    def test_a_healthy_recent_probe_is_ok(self):
        self.write(True, True)
        self.assertEqual(self.check()["state"], "ok")


class ProbeCall(Fixture):
    def run_probe(self, stdout, returncode=0, stderr="", raises=None):
        (self.root / "product").mkdir(exist_ok=True)
        seen = {}

        def fake(argv, **kw):
            seen.update(argv=argv, env=kw["env"])
            if raises:
                raise raises
            return subprocess.CompletedProcess(argv, returncode, stdout, stderr)
        env = {**self.env, "PATH": "/usr/bin"}
        env[cam.BINARY_ENV] = "/usr/bin/true"
        return cl.probe(env, run=fake), seen

    def test_a_good_reply_is_ok_and_runs_on_the_product_home_with_haiku(self):
        got, seen = self.run_probe(json.dumps({"result": "ok", "is_error": False}))
        self.assertTrue(got["ok"])
        self.assertEqual(seen["env"]["CLAUDE_CONFIG_DIR"], str(self.root / "product" / ".claude"))
        self.assertIn("haiku", seen["argv"])

    def test_a_rejected_login_is_named_and_no_reply_text_is_kept(self):
        got, _ = self.run_probe(json.dumps({"is_error": True, "result":
                                            "Invalid API key - Please run /login (401)"}))
        self.assertEqual((got["ok"], got["verdict"]), (False, "login_rejected"))
        self.assertNotIn("Invalid", json.dumps(got))

    def test_only_provider_diagnostics_determine_the_failure(self):
        for error, verdict in [
            ({"error": "rate_limit", "duration_ms": 401}, "rate_limited"),
            ({"error": {"type": "rate_limit_error"}, "result": "Please run /login"},
             "rate_limited"),
            ({"api_error_status": 429, "session_id": "abc401"}, "rate_limited"),
            ({"api_error": {"type": "rate_limit_error"}}, "rate_limited"),
            ({"errors": ["API Error: 401"]}, "login_rejected"),
            ({"status_code": "401", "result": "Rate limit exceeded"}, "login_rejected"),
            ({"error": {"type": "authentication_error"}}, "login_rejected"),
            ({"error": {"message": "OAuth token revoked"}}, "login_rejected"),
            ({"result": "You've hit your weekly limit", "duration_ms": 401}, "rate_limited"),
            ({"result": 'API Error: 429 {"request_id":"id-401"}'}, "rate_limited"),
            ({"result": "Unknown error", "session_id": "401-429",
              "usage": {"input_tokens": 401, "output_tokens": 429}}, "model_error"),
            ({"result": "Request ID: 401-429", "duration_ms": 429}, "model_error"),
        ]:
            with self.subTest(error=error):
                got, _ = self.run_probe(json.dumps({"is_error": True, **error}))
                self.assertEqual((got["ok"], got["verdict"]), (False, verdict))

    def test_a_success_is_not_scanned_and_an_explicit_error_is_not_a_success(self):
        ok, _ = self.run_probe(json.dumps({"result": "Usage limit", "is_error": False}),
                               stderr="HTTP 401")
        self.assertTrue(ok["ok"])
        failed, _ = self.run_probe(json.dumps({"error": "rate_limit", "result": "failed"}))
        self.assertEqual((failed["ok"], failed["verdict"]), (False, "rate_limited"))

    def test_stderr_is_a_fallback_and_never_echoed(self):
        for stderr, verdict in [
            ("HTTP 429", "rate_limited"), ("HTTP 401", "login_rejected"),
            ('{"error":{"type":"rate_limit_error"},"id":"401"}', "rate_limited"),
            ("request_id: 401-429", "model_error"),
        ]:
            with self.subTest(stderr=stderr):
                got, _ = self.run_probe("", returncode=1, stderr=stderr)
                self.assertEqual((got["ok"], got["verdict"]), (False, verdict))
                self.assertNotIn(stderr, json.dumps(got))

    def test_unparseable_output_a_timeout_and_a_missing_binary_all_fail_closed(self):
        self.assertFalse(self.run_probe("garbage")[0]["ok"])
        self.assertEqual(self.run_probe("", raises=subprocess.TimeoutExpired("x", 1))[0]["verdict"],
                         "timeout")
        self.assertFalse(self.run_probe("", raises=FileNotFoundError("claude"))[0]["ok"])


class ReachesTheAlarmPass(Fixture):
    """An expired login opens an incident through the whole pass, and stays out of a pass
    whose probes are not main's (tests read no host login)."""

    def run_pass(self, logins):
        from operating import ops_alarms
        from operating.tests.test_ops_alarms import Fake, make_state
        root = make_state(self.root, delta_built="2030-01-02T13:00:00Z",
                          capture="2030-01-02T11:58:00Z")
        probes = Fake().probes()
        probes.logins = logins
        return ops_alarms.run_pass(root, now=NOW, environ=self.env, probes=probes, dsn=None)

    def test_an_expired_login_opens_critical_incidents_in_the_pass(self):
        put_login(self.root / "product", -400)
        put_login(self.root / "src", 300)
        status = self.run_pass(True)
        opened = {i["key"]: i for i in status["open"]}
        self.assertIn("claude_login:product", opened)
        self.assertIn("claude_login_probe", opened)
        self.assertEqual(opened["claude_login:product"]["level"], "critical")
        self.assertNotIn("claude_login:source", opened)

    def test_a_pass_without_the_login_probe_reads_no_host_login(self):
        put_login(self.root / "product", -400)
        status = self.run_pass(False)
        self.assertFalse([i for i in status["open"] if i["key"].startswith("claude_login")])


if __name__ == "__main__":
    unittest.main()
