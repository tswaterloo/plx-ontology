"""Timer state transitions with synthetic coverage and no database."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from operating.pg import source_coverage as cov


class CoverageBaseline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.home = self.state / cov.STATUS_DIR
        self.base = self.home / "baseline.json"
        self.status = self.home / "status.json"
        patch = mock.patch.object(cov, "check")
        self.check = patch.start()
        self.addCleanup(patch.stop)

    def timer(self, reachable=100):
        self.check.return_value = {"schema": cov.STATUS_SCHEMA, "findings": [],
                                   "types": [{"type": "sample", "served": 100,
                                              "reachable": reachable, "systems": []}]}
        return cov.run("unused", self.state)

    def test_retry_first_check_and_initial_baseline_write(self):
        self.check.side_effect = RuntimeError("fixture")
        for _ in range(2):
            self.assertTrue(self.timer()["baseline_pending"])
        self.check.side_effect = None
        write = cov._write

        def fail_first_save(path, doc):
            if path == self.base:
                raise OSError("fixture")
            write(path, doc)

        with mock.patch.object(cov, "_write", side_effect=fail_first_save):
            self.assertFalse(self.timer()["ok"])
        self.assertFalse(self.base.exists())
        self.assertEqual(self.timer(0)["alarms"], [])
        self.assertEqual(self.timer(0)["alarms"], [])
        self.assertEqual(json.loads(self.base.read_text())["known_unreachable"], ["sample"])

    def test_invalid_state_never_reseeds_or_echoes_contents(self):
        self.home.mkdir()
        for raw in ("{", "null", "{}", '{"shares":{}}', '{"known_unreachable":[]}',
                    '{"known_unreachable":"private","shares":{}}',
                    *('{"known_unreachable":[],"shares":{"private":' + v + '}}'
                      for v in ("true", "NaN", "-1", "2", "null", '1,"private":0'))):
            with self.subTest(raw=raw):
                self.base.write_text(raw)
                self.assertFalse(self.timer()["ok"])
                self.assertNotIn("private", self.status.read_text())
                self.assertEqual(self.base.read_text(), raw)
        self.check.assert_not_called()

    def test_loss_after_success_or_error_stays_failed_until_restored(self):
        for failed in (False, True):
            self.assertTrue(self.timer()["ok"])
            original = self.base.read_bytes()
            if failed:
                self.check.side_effect = RuntimeError("fixture")
                self.assertFalse(self.timer()["ok"])
                self.check.side_effect = None
            self.base.unlink()
            for _ in range(2):
                self.assertFalse(self.timer(50)["ok"])
                self.assertFalse(self.base.exists())
            self.base.write_bytes(original)
            with mock.patch.object(Path, "read_text", side_effect=PermissionError):
                self.assertFalse(self.timer(50)["ok"])
            self.assertEqual(self.base.read_bytes(), original)
            for _ in range(2):
                self.assertEqual(self.timer(50)["alarms"][0]["kind"], "dropped")

    def test_ambiguous_first_run_is_held(self):
        self.home.mkdir()
        for prior in ("null", "{", json.dumps({"schema": cov.STATUS_SCHEMA, "ok": False})):
            self.status.write_text(prior)
            self.assertFalse(self.timer()["ok"])
            self.assertFalse(self.base.exists())
        self.check.assert_not_called()

    def test_old_shares_allow_zero_rounding_and_historical_overlap(self):
        self.home.mkdir()
        valid = {"known_unreachable": ["sample"], "shares": {"sample": 1, "small": 0.0}}
        self.base.write_text(json.dumps(valid))
        out = self.timer(50)
        self.assertTrue(out["ok"])
        self.assertEqual([a["kind"] for a in out["alarms"]], ["dropped"])
        new = json.loads(self.base.read_bytes())
        self.assertEqual(new, {"known_unreachable": [], "shares": valid["shares"]})

    def test_symlink_and_dangling_link_do_not_establish_coverage(self):
        self.home.mkdir()
        target = self.home / "old.json"
        self.base.symlink_to(target)
        self.assertFalse(self.timer()["ok"])
        target.write_text('{"known_unreachable":[],"shares":{}}')
        self.assertFalse(self.timer()["ok"])
        self.assertTrue(self.base.is_symlink())
        self.check.assert_not_called()

    def test_interrupted_initial_status_preserves_baseline(self):
        write = cov._write

        def fail_status(path, doc):
            if path == self.status:
                raise OSError("fixture")
            write(path, doc)

        with mock.patch.object(cov, "_write", side_effect=fail_status):
            with self.assertRaises(OSError):
                self.timer()
        self.assertFalse(self.status.exists())
        self.assertEqual(self.timer(50)["alarms"][0]["kind"], "dropped")

    def test_failed_subsequent_save_marks_status_failed_and_keeps_alarm(self):
        self.assertTrue(self.timer()["ok"])
        before = self.base.read_bytes()
        write = cov._write

        def fail_update(path, doc):
            if path == self.base:
                raise OSError("private")
            write(path, doc)

        with mock.patch.object(cov, "_write", side_effect=fail_update):
            result = self.timer(50)
        self.assertFalse(result["ok"])
        self.assertEqual(result["alarms"][0]["kind"], "dropped")
        self.assertEqual(result, json.loads(self.status.read_bytes()))
        self.assertNotIn("private", self.status.read_text())
        self.assertEqual(before, self.base.read_bytes())
        self.assertEqual(self.timer(50)["alarms"][0]["kind"], "dropped")
