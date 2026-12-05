"""Wave 25 tests: hard outer wall-clock deadline (OUTER_TIMEOUT_SECONDS = 22.0s via
PLX_SEARCH_OUTER_TIMEOUT_SECONDS, clamped [1.0, 120.0]) across plx.search _joined()
and finally:, preventing sequential fallback stacking and hung-leg cleanup stalls."""
from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from operating import ontology_tools_search as ots


class SearchOuterDeadlineTests(unittest.TestCase):
    def test_outer_timeout_default_and_validation_bounds(self) -> None:
        outer = ots.OUTER_TIMEOUT_DEFAULT_SECONDS
        self.assertEqual(ots.OUTER_TIMEOUT_SECONDS, outer)
        # every leg finishes inside the outer deadline, which stays inside its own maximum
        self.assertLess(ots.MAIL_SOURCE_TIMEOUT_DEFAULT_SECONDS, outer)
        self.assertLess(ots.SOURCE_TIMEOUT_DEFAULT_SECONDS, outer)
        self.assertLessEqual(outer, ots.OUTER_TIMEOUT_MAX_SECONDS)
        for bad in (None, "", "bad", "nan", "NaN", "inf", "-inf", "0", "-3"):
            self.assertEqual(ots.parse_outer_timeout_seconds(bad), outer, repr(bad))
        self.assertEqual(ots.parse_outer_timeout_seconds("0.2"), 1.0)
        self.assertEqual(ots.parse_outer_timeout_seconds("1e9"), ots.OUTER_TIMEOUT_MAX_SECONDS)
        self.assertEqual(ots.parse_outer_timeout_seconds("18.5"), 18.5)

    def test_sequential_fallback_and_finally_cannot_stack_past_outer_deadline(self) -> None:
        """When comms takes most of OUTER_TIMEOUT_SECONDS and falls back (docs != early)
        to a hung active_docs call (plus a hung records leg), total wall time stays tightly
        bounded by OUTER_TIMEOUT_SECONDS and still-running legs detach cleanly without
        blocking finally:."""
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_fallback_comms(arguments):
            srcs = list(arguments.get("sources") or ())
            if srcs == ["sharepoint"]:
                time.sleep(0.05)
                return {"error": {"code": "not_served", "message": "sp fallback"}}
            time.sleep(0.28)
            return {
                "documents": [{"citation": "graph-mail://m/10", "kind": "email", "date": "2026-11-28"}],
                "searched": {"sources": ["graph_mail", "teams"]},
                "completeness": {"complete": True, "truncated": False},
            }

        def hung_docs(arguments):
            release.wait(30)
            return {
                "documents": [],
                "searched": {"sources": list(arguments.get("sources") or ())},
                "completeness": {"complete": True, "truncated": False},
            }

        def hung_records(arguments):
            release.wait(30)
            return {
                "documents": [],
                "searched": {"sources": ["records"]},
                "completeness": {"complete": True, "truncated": False},
            }

        with mock.patch.object(ots, "SOURCE_TIMEOUT_SECONDS", 5.0), \
                mock.patch.object(ots, "MAIL_SOURCE_TIMEOUT_SECONDS", 5.0), \
                mock.patch.object(ots, "OUTER_TIMEOUT_SECONDS", 0.35):
            t0 = time.monotonic()
            got = ots.run(
                hung_docs,
                {"query": "broad supplier", "sources": ["graph_mail", "teams", "sharepoint", "original", "records"]},
                call_comms=slow_fallback_comms,
                call_records=hung_records,
            )
            elapsed = time.monotonic() - t0

        # Without outer deadline, hung_docs (5s) + hung_records (5s) + finally would stack >5s.
        self.assertLess(elapsed, 1.0)
        self.assertEqual([d["citation"] for d in got["documents"]], ["graph-mail://m/10"])
        self.assertIn("sharepoint", got.get("timed_out_sources") or ())
        self.assertIn("original", got.get("timed_out_sources") or ())
        self.assertIn("records", got.get("timed_out_sources") or ())
        self.assertTrue(any(g.get("reason") == "timeout" for g in got.get("gaps") or ()))

    def test_exhausted_outer_deadline_skips_spawning_doomed_fallback_docs_leg(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        docs_calls: list[dict] = []

        def slow_comms(arguments):
            release.wait(30)
            return {"documents": [], "searched": {"sources": ["graph_mail"]},
                    "completeness": {"complete": True, "truncated": False}}

        def track_docs(arguments):
            docs_calls.append(dict(arguments))
            return {"documents": [], "searched": {"sources": list(arguments.get("sources") or ())},
                    "completeness": {"complete": True, "truncated": False}}

        with mock.patch.object(ots, "SOURCE_TIMEOUT_SECONDS", 5.0), \
                mock.patch.object(ots, "MAIL_SOURCE_TIMEOUT_SECONDS", 5.0), \
                mock.patch.object(ots, "OUTER_TIMEOUT_SECONDS", 0.15):
            t0 = time.monotonic()
            got = ots.run(
                track_docs,
                {"query": "slow query", "sources": ["sharepoint", "original"]},
                call_comms=slow_comms,
            )
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 0.8)
        self.assertEqual(docs_calls, [])
        self.assertIn("sharepoint", got.get("timed_out_sources") or ())
        self.assertIn("original", got.get("timed_out_sources") or ())

    def test_first_search_runs_docs_concurrently_with_mail_once_comms_sp_finishes(self) -> None:
        """With comms_files=None (first search of a session), once comms_sp finishes cleanly,
        active_docs starts immediately in parallel with comms_leg instead of stacking sequentially
        after comms_leg."""
        both = threading.Barrier(2, timeout=2.0)

        def comms(arguments):
            srcs = list(arguments.get("sources") or ())
            if srcs == ["sharepoint"]:
                return {
                    "documents": [{"citation": "sharepoint://f/1.pdf", "kind": "sharepoint_file", "date": "2026-11-29"}],
                    "searched": {"sources": ["sharepoint"]},
                    "completeness": {"complete": True, "truncated": False},
                }
            both.wait()  # only unblocks if docs leg runs concurrently with comms_leg!
            return {
                "documents": [{"citation": "graph-mail://m/1", "kind": "email", "date": "2026-11-30"}],
                "searched": {"sources": ["graph_mail", "teams"]},
                "completeness": {"complete": True, "truncated": False},
            }

        def docs(arguments):
            both.wait()
            return {
                "documents": [{"citation": "original://o/1.pdf", "kind": "original", "date": "2026-11-28"}],
                "searched": {"sources": ["original"]},
                "completeness": {"complete": True, "truncated": False},
            }

        got = ots.run(
            docs,
            {"query": "contract"},
            call_comms=comms,
            comms_files=None,
        )
        cites = {d["citation"] for d in got["documents"]}
        self.assertEqual(cites, {"graph-mail://m/1", "sharepoint://f/1.pdf", "original://o/1.pdf"})


if __name__ == "__main__":
    unittest.main()
