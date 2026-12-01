"""Query values out of the PostgreSQL log: the privacy settings win over the stats file
(conf.d is read in name order) and the scrubber removes statement text, parameters and
DETAIL/STATEMENT lines from existing logs while keeping every other line."""
from __future__ import annotations

import gzip
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
CONF_D = ROOT / "deploy" / "ops" / "host" / "postgres"
_spec = importlib.util.spec_from_file_location("pg_log_scrub", ROOT / "tools" / "pg_log_scrub.py")
scrub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scrub)

LOG = (
    "2026-11-30 10:00:00.1 EST [11] dbuser@plx LOG:  checkpoint starting: time\n"
    "2026-11-30 10:00:01.2 EST [12] plx_api@plx LOG:  duration: 2345.100 ms  statement: SELECT * FROM biz.emails\n"
    "\tWHERE sender = 'alice@example.com'\n"
    "2026-11-30 10:00:01.3 EST [12] plx_api@plx LOG:  duration: 2100.000 ms  execute <unnamed>: SELECT $1\n"
    "2026-11-30 10:00:01.3 EST [12] plx_api@plx DETAIL:  Parameters: $1 = 'bob@example.com'\n"
    "2026-11-30 10:00:02.0 EST [13] plx_api@plx ERROR:  duplicate key value violates unique constraint \"x\"\n"
    "2026-11-30 10:00:02.0 EST [13] plx_api@plx DETAIL:  Key (email)=(carol@example.com) already exists.\n"
    "2026-11-30 10:00:02.0 EST [13] plx_api@plx STATEMENT:  INSERT INTO t VALUES ('carol@example.com',\n"
    "\t'Carol Example')\n"
    "2026-11-30 10:00:03.0 EST [14] dbuser@plx LOG:  temporary file: path \"base/pgsql_tmp/x\", size 1024\n"
    "\tcontinuation of a kept line\n"
)


class LogPrivacyTest(unittest.TestCase):
    def test_privacy_settings_load_last_and_hold_no_values(self):
        names = sorted(p.name for p in CONF_D.glob("*.conf"))
        self.assertEqual(names[-1], "zzz-plx-log-privacy.conf")
        conf = dict(line.split("=", 1) for line in (CONF_D / "zzz-plx-log-privacy.conf").read_text().splitlines()
                    if "=" in line and not line.startswith("#"))
        conf = {k.strip(): v.strip() for k, v in conf.items()}
        self.assertEqual((conf["log_parameter_max_length"], conf["log_parameter_max_length_on_error"],
                          conf["log_min_error_statement"], conf["log_error_verbosity"],
                          conf["log_min_duration_statement"]), ("0", "0", "panic", "terse", "-1"))

    def test_scrub_removes_text_and_values_keeps_the_rest(self):
        kept, stats = scrub.scrub_lines(LOG.splitlines(keepends=True))
        text = "".join(kept)
        for secret in ("alice@", "bob@", "carol@", "Carol Example", "SELECT", "INSERT"):
            self.assertNotIn(secret, text)
        self.assertIn("duration: 2345.100 ms  [statement removed]", text)
        self.assertIn("checkpoint starting", text)
        self.assertIn("duplicate key value violates", text)
        self.assertIn("continuation of a kept line", text)
        self.assertEqual((stats["duration_text_cut"], stats["lines_dropped"]), (2, 5))

    def test_apply_rewrites_plain_and_gz_in_place_and_dry_run_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain, packed = Path(tmp) / "main.log", Path(tmp) / "main.log.1.gz"
            plain.write_text(LOG)
            plain.chmod(0o640)
            with gzip.open(packed, "wt") as handle:
                handle.write(LOG)
            dry = scrub.scrub_file(plain, apply=False)
            self.assertNotIn("rewritten", dry)
            self.assertIn("alice@", plain.read_text())
            for path in (plain, packed):
                scrub.scrub_file(path, apply=True)
            self.assertNotIn("alice@", plain.read_text())
            with gzip.open(packed, "rt") as handle:
                self.assertNotIn("bob@", handle.read())
            self.assertEqual(plain.stat().st_mode & 0o777, 0o640)
            self.assertEqual(sorted(os.listdir(tmp)), ["main.log", "main.log.1.gz"])


if __name__ == "__main__":
    unittest.main()
