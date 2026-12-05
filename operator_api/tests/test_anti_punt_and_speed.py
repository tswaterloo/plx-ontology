"""Hot-path retrieval speed tests."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from operating import assist_readings as ar
from operating.search import document_marks as dm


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
