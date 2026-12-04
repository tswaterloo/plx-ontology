"""Wave 21D SharePoint capture tests:
- Degraded repair prioritizes transient failures (http_429, http_5xx, unclassified, item_changed)
  ahead of persistent content_mismatch so content_mismatch never head-of-line starves them.
- Per-root repair cursor rotates across persistent content_mismatch files across runs while
  still preempting for newly arriving transient failures.
- Selective document byte cap lifts production caps (>= 10 MB) up to 100 MB for extractable
  business documents (.pdf, .xlsx, .xls, .docx, .pptx) while keeping binary media (.mp4, .mov,
  .psd, .bmp) at the 20 MB base cap and preserving small test caps verbatim.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from integrations import capture_sharepoint as cs
from integrations.tests import test_capture_sharepoint as tsp


class SharePointRepairFairnessAndCapTests(tsp.CaptureCase):
    def _seed_degraded_row(self, item_id: str, name: str, status: str, *,
                           size: int = 100) -> str:
        rec = {
            "id": item_id,
            "name": name,
            "path": f"/{tsp.QUALITY_FOLDER}/{name}",
            "kind": "file",
            "drive_id": tsp.DRIVE,
            "etag": f"etag-{item_id}",
            "size": size,
            "mime_type": "application/octet-stream",
            "modified_at": "2026-11-20T10:00:00Z",
        }
        self.store.add_version(
            rec, f"/{tsp.QUALITY_FOLDER}",
            [f"sharepoint:{tsp.DRIVE}:/{tsp.QUALITY_FOLDER}/{name}"],
            {"status": "read", "grants": []},
            {"content_status": status, "text_status": "not_read"},
        )
        return self.store.current(tsp.DRIVE, item_id)["l1_handle"]

    def test_degraded_prioritizes_transient_failures_ahead_of_content_mismatch(self) -> None:
        # Insert 12 persistent content_mismatch rows FIRST (lowest version_ids)
        for i in range(12):
            self._seed_degraded_row(f"01CM{i:02d}", f"cm_{i:02d}.pdf",
                                    "unavailable:content_mismatch")
        # Insert transient rows AFTER them (higher version_ids)
        transient = [
            ("01T429", "t429.pdf", "unavailable:http_429"),
            ("01T503", "t503.pdf", "unavailable:http_503"),
            ("01TUNC", "tunc.pdf", "unavailable:unclassified"),
            ("01TCHG", "tchg.pdf", "unavailable:item_changed"),
        ]
        for iid, name, st in transient:
            self._seed_degraded_row(iid, name, st)

        rows = self.store.degraded(tsp.DRIVE, f"/{tsp.QUALITY_FOLDER}", 6)
        got_ids = [r["item_id"] for r in rows]
        self.assertEqual(got_ids[:4], ["01T429", "01T503", "01TUNC", "01TCHG"])
        self.assertEqual(got_ids[4:], ["01CM00", "01CM01"])

    def test_repair_cursor_rotates_past_persistent_content_mismatch_and_preempts_transient(self) -> None:
        # 10 persistent content_mismatch files + REPAIRS_PER_ROOT=4
        for i in range(10):
            self._seed_degraded_row(f"01CM{i:02d}", f"cm_{i:02d}.pdf",
                                    "unavailable:content_mismatch")
        attempted: list[str] = []

        def fake_retry(self_cap, reader, row, record, counts):
            attempted.append(row["item_id"])
            if row["content_status"] == "unavailable:http_429":
                self_cap.store.fill_content(
                    row["l1_handle"],
                    {"content_status": cs.CAPTURED, "text_status": "extracted"},
                )
                counts["contents_recovered"] += 1

        cap = self.capture()
        counts = cs._new_counts()
        with mock.patch.object(cs, "REPAIRS_PER_ROOT", 4), \
             mock.patch.object(cs.SharePointCapture, "_retry_bytes", fake_retry):
            # Pass 1: attempts CM00..CM03
            cap._repair(None, tsp.DRIVE, f"/{tsp.QUALITY_FOLDER}", counts)
            self.assertEqual(attempted, ["01CM00", "01CM01", "01CM02", "01CM03"])

            # A new transient http_429 arrives while cursor is at CM03
            self._seed_degraded_row("01NEW429", "new_429.pdf", "unavailable:http_429")

            # Pass 2: resets per-run tracking (new run), preempts with 01NEW429 FIRST,
            # then advances to CM04..CM06 (never re-hammering CM00..CM03!)
            cap2 = self.capture()
            attempted.clear()
            cap2._repair(None, tsp.DRIVE, f"/{tsp.QUALITY_FOLDER}", counts)
            self.assertEqual(attempted, ["01NEW429", "01CM04", "01CM05", "01CM06"])
            self.assertEqual(self.store.current(tsp.DRIVE, "01NEW429")["content_status"],
                             cs.CAPTURED)

            # Pass 3: advances to CM07..CM09 (and wraps around)
            cap3 = self.capture()
            attempted.clear()
            cap3._repair(None, tsp.DRIVE, f"/{tsp.QUALITY_FOLDER}", counts)
            self.assertEqual(attempted[:3], ["01CM07", "01CM08", "01CM09"])

    def test_selective_document_byte_cap_lifts_office_and_pdf_while_capping_media(self) -> None:
        cap_20m = self.capture(max_content_bytes=20_000_000)
        for name in ("spec.pdf", "SPEC.PDF", "ledger.xlsx", "old.xls", "sop.docx", "deck.pptx"):
            self.assertEqual(
                cap_20m._effective_max_bytes({"name": name}),
                cs.EXTRACTABLE_DOC_MAX_CONTENT_BYTES,
                name,
            )
        for name in ("clip.mp4", "video.mov", "art.psd", "scan.bmp", "archive.zip", "notes.txt"):
            self.assertEqual(
                cap_20m._effective_max_bytes({"name": name}),
                20_000_000,
                name,
            )

        # Explicit tiny cap (< 10 MB, e.g. unit tests) is respected verbatim even for PDFs
        cap_small = self.capture(max_content_bytes=20)
        self.assertEqual(cap_small._effective_max_bytes({"name": "spec.pdf"}), 20)

        # Uncapped mode stays None
        cap_none = self.capture(max_content_bytes=None)
        self.assertIsNone(cap_none._effective_max_bytes({"name": "clip.mp4"}))

        # Verify _bytes pre-download size check allows a 35 MB PDF under 20 MB base cap
        # while capping a 35 MB MP4 as exceeds_cap without downloading it.
        counts = cs._new_counts()
        mp4_rec = {"id": "01MP4", "name": "promo.mp4", "path": "/promo.mp4",
                   "size": 35_000_000, "etag": "e1"}
        cols, _src, content = cap_20m._bytes(None, mp4_rec, counts)
        self.assertEqual(cols["content_status"], cs.EXCEEDS_CAP)
        self.assertIsNone(content)
        self.assertEqual(counts["contents_exceeds_cap"], 1)

        seen_max_bytes: list[int | None] = []

        class _FakeReader:
            def get_content(self, actor, item_id, *, max_bytes=None, may_retry=None,
                            from_listing=False):
                seen_max_bytes.append(max_bytes)
                return {
                    "content_status": "read",
                    "content": b"%PDF-1.4 hello",
                    "record": {"id": item_id, "name": "manual.pdf", "etag": "e2"},
                }

        pdf_rec = {"id": "01PDF", "name": "manual.pdf", "path": "/manual.pdf",
                   "size": 35_000_000, "etag": "e2"}
        cols2, _src2, content2 = cap_20m._bytes(_FakeReader(), pdf_rec, counts)
        self.assertEqual(cols2["content_status"], cs.CAPTURED)
        self.assertEqual(content2, b"%PDF-1.4 hello")
        self.assertEqual(seen_max_bytes, [cs.EXTRACTABLE_DOC_MAX_CONTENT_BYTES])

    def test_degraded_excludes_permanently_over_100mb_docs_so_recoverable_docs_are_not_starved(self) -> None:
        # 5 permanently > 100 MB PDFs at lowest version_ids
        for i in range(5):
            self._seed_degraded_row(f"01HUGE{i}", f"huge_{i}.pdf", cs.EXCEEDS_CAP,
                                    size=150_000_000)
        # 2 recoverable 35 MB PDFs + 1 non-document 35 MB MP4 at higher version_ids
        self._seed_degraded_row("01REC1", "recoverable_1.pdf", cs.EXCEEDS_CAP, size=35_000_000)
        self._seed_degraded_row("01REC2", "recoverable_2.xlsx", cs.EXCEEDS_CAP, size=45_000_000)
        self._seed_degraded_row("01VID1", "clip.mp4", cs.EXCEEDS_CAP, size=35_000_000)

        rows = self.store.degraded(
            tsp.DRIVE, f"/{tsp.QUALITY_FOLDER}", 3,
            include_exceeds_cap_suffixes=tuple(sorted(cs.EXTRACTABLE_DOC_SUFFIXES)),
            max_exceeds_cap_bytes=cs.EXTRACTABLE_DOC_MAX_CONTENT_BYTES,
        )
        self.assertEqual([r["item_id"] for r in rows], ["01REC1", "01REC2"])


if __name__ == "__main__":
    unittest.main()
