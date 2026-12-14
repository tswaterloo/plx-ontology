"""The comm_text backfill range (compute --view --since --until): fails closed on a partial
argument set, and a range section is read by the apply's stream with its marker."""
import contextlib
import gzip
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from operating.pg import comm_text


class BackfillRange(unittest.TestCase):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = comm_text.main(["--dsn", "postgresql:///none", *argv])
        return rc, out.getvalue()

    def test_a_partial_range_is_refused_before_any_connection(self):
        for argv in (["compute", "--file", "x", "--since", "2026-01-01"],
                     ["compute", "--file", "x", "--view", "emails", "--since", "2026-01-01"],
                     ["compute", "--file", "x", "--view", "emails", "--view", "teams_messages",
                      "--since", "2026-01-01", "--until", "2026-02-01"]):
            rc, text = self.run_cli(*argv)
            self.assertEqual(rc, 1, argv)
            self.assertIn("needs one --view, --since and --until", text)

    def test_a_backward_range_is_refused(self):
        import datetime as dt
        utc = dt.timezone.utc
        with self.assertRaises(comm_text.CommTextError):
            comm_text.compute_range("postgresql:///none", os.devnull, view="emails",
                                    since=dt.datetime(2026, 2, 1, tzinfo=utc),
                                    until=dt.datetime(2026, 1, 1, tzinfo=utc))

    def test_the_apply_stream_keeps_the_range_marker(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "r.gz")
            with gzip.open(path, "wt") as fh:
                fh.write(json.dumps({"header": True, "view": "emails", "range": True,
                                     "top": 5}) + "\n")
                fh.write(json.dumps(["h1", "2026-01-01T00:00:00+00:00", 1, 0, True, "'a':1"])
                         + "\n")
            with gzip.open(path, "rt") as fh:
                got = [(h, list(rows)) for h, rows in comm_text._sections(fh)]
        self.assertTrue(got[0][0]["range"])
        self.assertEqual(len(got[0][1]), 1)


class RefreshCompletion(unittest.TestCase):
    """Run a private copy of the wrapper with both endpoints replaced by local stubs."""

    def run_refresh(self, *, direct=True, **env):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "comm_text.sh"
            source = Path(__file__).resolve().parents[2] / "deploy/spark/comm_text.sh"
            script.write_text(source.read_text().replace("/data/venv/bin/python3",
                                                        '"$here/stub_python"'))
            spark = root / "spark_run.sh"
            spark.write_text("""#!/bin/bash
echo compute >> "$trace"
if [ "${SHIP:-1}" = 1 ]; then printf rows > "$out/back/rows.jsonl.gz"; fi
exit "${COMPUTE_RC:-0}"
""")
            spark.chmod(0o700)
            stub = root / "stub_python"
            stub.write_text("""#!/bin/bash
if [ "$2 $3" = "operating.pg.comm_text apply" ]; then
  echo apply >> "$trace"
  exit "${APPLY_RC:-0}"
fi
echo "$*" >> "$trace"
exit "${TELEMETRY_RC:-0}"
""")
            stub.chmod(0o700)
            trace = root / "events"
            out = root / "out"
            cmd = ('export SYSTEMD_EXEC_PID=$$; ' if direct else '') + 'exec bash "$1" "$2"'
            run = subprocess.run(["bash", "-c", cmd, "_", str(script), str(out)],
                                 env={"PATH": os.defpath, "CT_SHA": "fixture",
                                      "INVOCATION_ID": "test", "PLX_STATE_DIR": str(root),
                                      "trace": str(trace), "out": str(out), **env},
                                 capture_output=True, text=True)
            events = trace.read_text().replace(str(root), "<state>").splitlines()
            return run.returncode, events

    def test_committed_refresh_records_once_even_if_reporting_fails(self):
        expected = ["compute", "apply", "-m operating.ops_alarms_timers record-ok "
                    "--state-dir <state> --unit plx-comm-text.service"]
        for status in ("0", "1"):
            self.assertEqual(self.run_refresh(TELEMETRY_RC=status), (0, expected))

    def test_skips_rehearsals_and_failed_applies_never_record_success(self):
        self.assertEqual(self.run_refresh(COMPUTE_RC="75"), (75, ["compute"]))
        self.assertEqual(self.run_refresh(COMPUTE_RC="1"), (1, ["compute"]))
        self.assertEqual(self.run_refresh(SHIP="0"), (1, ["compute"]))
        self.assertEqual(self.run_refresh(CT_APPLY="0"), (0, ["compute"]))
        self.assertEqual(self.run_refresh(APPLY_RC="1"), (1, ["compute", "apply"]))
        self.assertEqual(self.run_refresh(direct=False), (0, ["compute", "apply"]))
        self.assertEqual(self.run_refresh(INVOCATION_ID=""), (0, ["compute", "apply"]))


if __name__ == "__main__":
    unittest.main()
