"""The comm_text backfill range (compute --view --since --until): fails closed on a partial
argument set, and a range section is read by the apply's stream with its marker."""
import contextlib
import gzip
import io
import json
import os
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


if __name__ == "__main__":
    unittest.main()
