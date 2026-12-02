"""Systemic anti-punt cover gate and hot-path retrieval speed tests."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from operating import assist_readings as ar
from operating.search import document_marks as dm
from operator_api import ask_cover as ac


class AntiPuntCoverTests(unittest.TestCase):
    def test_punt_flags_catches_skipped_attachments_and_workbook_requests(self):
        drafts = [
            "The customs detail is likely in the attached PDFs, which I didn't open.",
            "Her reply was an attachment I didn't open during this pass.",
            "Alternatively, I can open the invoice PDFs and pull the brokerage line.",
            "I could not verify the tier table. Please send me that workbook so I can finish.",
            "I haven't opened the attached BOLs yet.",
        ]
        for text in drafts:
            flags = ac.punt_flags(text)
            self.assertEqual(len(flags), 1, text)
            self.assertEqual(flags[0]["kind"], "A")
            self.assertIn("plx.open", flags[0]["would_settle"])
            needs, reason = ac.needs_sync_check(text, [])
            self.assertTrue(needs, text)
            self.assertEqual(reason, "unopened_files_punt")

    def test_punt_flags_does_not_false_positive_on_opened_answers(self):
        clean = (
            "Opened the two broker invoice PDFs attached to the May 5 email. "
            "Brokerage totaled 412.50 CAD across shipment SH-1002 and SH-1004."
        )
        self.assertEqual(ac.punt_flags(clean), [])
        needs, reason = ac.needs_sync_check(clean, [])
        self.assertFalse(needs)
        self.assertEqual(reason, "no_reads")

    def test_check_merges_punt_flags_even_when_cover_returns_empty_or_fails(self):
        draft = "Four shipments matched. The fee breakdown is in the attached PDFs, which I didn't open."
        # Even when the cover model returns no flags, deterministic punt flags force repair.
        got = ac.check(object(), "q?", draft, [], call=lambda _p: '{"flags": []}')
        self.assertEqual(got.status, "checked")
        self.assertEqual(len(got.flags), 1)
        self.assertIn("which I didn't open", got.flags[0]["sentence"])

        # Even when the cover model times out / returns None, punt flags still trigger repair.
        got_fail = ac.check(object(), "q?", draft, [], call=lambda _p: None)
        self.assertEqual(got_fail.status, "checked")
        self.assertEqual(len(got_fail.flags), 1)


class DocumentMarksCacheTests(unittest.TestCase):
    def test_marked_sql_deduplicates_chunk_rows(self):
        self.assertIn("SELECT DISTINCT", dm.MARKED_SQL)

    def test_disk_cache_round_trip_and_forget(self):
        with tempfile.TemporaryDirectory() as tmp:
            dsn = "postgresql://test-unit-host/testdb"
            with mock.patch.dict(os.environ, {"PLX_DOC_MARKS_CACHE": "1", "PLX_DOC_MARKS_CACHE_DIR": tmp}):
                sample = (
                    {"SharePointFile:abc": frozenset({"restricted"})},
                    {"sharepoint://item/abc": frozenset({"restricted"}), "mail_att://xyz": frozenset({"hr"})},
                )
                dm._write_disk_cache(dsn, sample)
                cache_file = dm._cache_file(dsn)
                self.assertIsNotNone(cache_file)
                assert cache_file is not None
                self.assertTrue(cache_file.exists())
                loaded = dm._read_disk_cache(dsn)
                self.assertEqual(loaded, sample)

                dm._drop_disk_cache(dsn)
                self.assertFalse(cache_file.exists())


class AssistReadingsPruneSqlTests(unittest.TestCase):
    def test_prune_uses_lateral_unnest_join_instead_of_any_handles(self):
        executed: list[str] = []

        class FakeCursor:
            rowcount = 0

            def fetchone(self):
                return ("biz.emails",)

        class FakePg:
            def execute(self, sql, params=None):
                executed.append(sql)
                return FakeCursor()

        ar.prune(FakePg(), "biz", 1)
        deletes = [s for s in executed if s.startswith("DELETE FROM")]
        self.assertEqual(len(deletes), len(ar.SOURCES))
        for sql in deletes:
            self.assertIn("CROSS JOIN LATERAL unnest(r.handles)", sql)
            self.assertNotIn("= ANY(f.handles)", sql)


if __name__ == "__main__":
    unittest.main()
