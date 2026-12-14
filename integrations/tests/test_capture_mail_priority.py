"""Tests for cold-folder cadence, staggered rotation, and skip-read-back on priority mail passes."""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
from typing import Mapping
import unittest
from unittest import mock

from integrations import capture_mail, capture_mail_priority, capture_mail_scope, graph_read
from integrations.capture_mail_scope import CaptureError, CaptureScope
from integrations.live_source_guard import Actor, LiveSourceAudience
from operating.case_mail_scope import MailScope
from integrations.tests.test_capture_mail import (
    BOX_A, ENV, FakeGraph, SYNTHETIC, UPN_A,
)


class ColdFolderCadenceTests(unittest.TestCase):

    def _clock(self, start: datetime):
        box = [start]
        return (lambda: box[0]), (lambda delta: box.__setitem__(0, box[0] + delta))

    def _seed_store(self, tmp: str, now: datetime):
        clock, advance = self._clock(now)
        store = capture_mail.MailCaptureStore(Path(tmp) / "state", clock=clock)
        store.db.execute(
            "INSERT INTO mailboxes VALUES (?,?,?,?,?,?,?)",
            (BOX_A, UPN_A, "[]", "[]", "{}", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
        )
        store.db.commit()
        return store, advance

    def _seed_folder(self, store: capture_mail.MailCaptureStore, folder_key: str,
                     *, last_run_at: str, newest_msg: str | None = None,
                     status: str = "complete", delta_url: str | None = "https://d"):
        fid = f"fid-{folder_key}"
        store.save_folder(BOX_A, folder_key, folder_id=fid, delta_url=delta_url,
                          status=status, last_run_at=last_run_at,
                          last_complete_at=last_run_at if status == "complete" else None)
        if newest_msg is not None:
            handle = f"graph-mail://{BOX_A}/M-{folder_key}@CK1"
            store.add_version(
                {"mailbox": BOX_A, "id": f"M-{folder_key}", "citation": handle,
                 "change_key": "CK1", "content_sha256": "abc", "received_at": newest_msg,
                 "from": "alice@petrasoap.com"},
                folder_id=fid, body_status="captured", attachments=[],
            )

    def test_hot_incomplete_and_well_known_stay_active_while_fresh_cold_defers(self):
        now = datetime(2026, 12, 3, 5, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store, _ = self._seed_store(tmp, now)
            try:
                recent_run = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
                stale_run = (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
                hot_msg = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
                cold_msg = (now - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")

                self._seed_folder(store, "inbox", last_run_at=recent_run, newest_msg=cold_msg)
                self._seed_folder(store, "f-hot", last_run_at=recent_run, newest_msg=hot_msg)
                self._seed_folder(store, "f-incomplete", last_run_at=recent_run,
                                  newest_msg=cold_msg, status="incomplete")
                self._seed_folder(store, "f-cold-fresh", last_run_at=recent_run,
                                  newest_msg=cold_msg)
                self._seed_folder(store, "f-cold-due", last_run_at=stale_run,
                                  newest_msg=cold_msg)

                units = [(BOX_A, k) for k in (
                    "inbox", "f-hot", "f-incomplete", "f-cold-fresh", "f-cold-due", "f-new")]
                active, deferred = capture_mail_priority.partition_cold_folders(
                    store, units, cold_interval_seconds=900, hot_days=7)

                self.assertEqual([u[1] for u in active],
                                 ["inbox", "f-hot", "f-incomplete", "f-new", "f-cold-due"])
                self.assertEqual([u[1] for u in deferred], ["f-cold-fresh"])
            finally:
                store.close()

    def test_due_cold_folders_rotate_oldest_first_up_to_cap(self):
        now = datetime(2026, 12, 3, 5, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store, _ = self._seed_store(tmp, now)
            try:
                cold_msg = (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
                for idx, mins_ago in enumerate((25, 40, 20, 35)):
                    stamp = (now - timedelta(minutes=mins_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    self._seed_folder(store, f"archive-{idx}", last_run_at=stamp,
                                      newest_msg=cold_msg)

                units = [(BOX_A, f"archive-{i}") for i in range(4)]
                active, deferred = capture_mail_priority.partition_cold_folders(
                    store, units, cold_interval_seconds=900, cold_per_mailbox=2)
                self.assertEqual([u[1] for u in active], ["archive-1", "archive-3"])
                self.assertEqual([u[1] for u in deferred], ["archive-0", "archive-2"])
            finally:
                store.close()

    def test_validation_rejects_bad_cold_folder_args(self):
        for bad in (
            (0, None, 7),
            (-10, None, 7),
            (True, None, 7),
            (float("inf"), None, 7),
            (900, 0, 7),
            (900, True, 7),
            (900, 5, 0),
            (900, 5, False),
        ):
            with self.assertRaises(CaptureError, msg=bad):
                capture_mail_priority.validate_cold_folder_args(*bad)

    def test_mail_capture_defers_fresh_cold_folder_and_stays_complete(self):
        now = datetime(2026, 12, 3, 5, 0, 0, tzinfo=timezone.utc)
        clock, advance = self._clock(now)
        graph = FakeGraph()
        graph.folders[BOX_A]["archive2023"] = "F-ARCHIVE2023"
        graph.folders[BOX_A]["f-archive2023"] = "F-ARCHIVE2023"
        graph.put(BOX_A, "M-INBOX", "CK-1", received="2026-12-03T04:00:00Z")
        graph.put(BOX_A, "M-OLD", "CK-2", received="2025-01-10T00:00:00Z")
        graph.messages[BOX_A]["M-OLD"]["parentFolderId"] = "F-ARCHIVE2023"
        with tempfile.TemporaryDirectory() as tmp:
            audience_path = Path(tmp) / "audience.json"
            audience_path.write_text(json.dumps({
                "schema": "plx-live-source-audience/v1", "tenant": "plx",
                "audiences": {f"mail:{UPN_A}": ["svc:mail-capture"]},
                "classifications": {"mail:*": "restricted"}}))
            audience = LiveSourceAudience.from_file(audience_path)
            scope = CaptureScope([{"address": UPN_A, "folders": ["inbox", "archive2023"]}],
                                 allowlist=SYNTHETIC)
            store = capture_mail.MailCaptureStore(Path(tmp) / "st", clock=clock)
            try:
                api, transport = graph_read.build_graph(ENV, sender=graph, capture=True)
                reader = graph_read.GraphMailReader(api, audience)
                actor = Actor(audience.tenant, frozenset({"svc:mail-capture"}), "restricted")
                cap = capture_mail.MailCapture(
                    store, reader, actor, cold_folder_interval=900,
                    cold_folders_per_mailbox=10, hot_folder_days=7)
                r1 = cap.run(scope)
                self.assertTrue(r1["complete"])
                req_after_r1 = transport.requests_sent

                # Two minutes later: inbox polls, cold archive2023 is deferred (no Graph delta)
                advance(timedelta(minutes=2))
                r2 = cap.run(scope)
                self.assertTrue(r2["complete"])
                by_folder = {f["folder"]: f for f in r2["mailboxes"][0]["folders"]}
                self.assertFalse(by_folder["inbox"].get("cold_deferred"))
                self.assertTrue(by_folder["configured_id"].get("cold_deferred"))
                self.assertTrue(by_folder["configured_id"]["complete"])
                req_r2 = transport.requests_sent - req_after_r1

                # 20 minutes later: archive2023 is due again and gets polled
                advance(timedelta(minutes=20))
                req_before_r3 = transport.requests_sent
                r3 = cap.run(scope)
                self.assertTrue(r3["complete"])
                by_folder3 = {f["folder"]: f for f in r3["mailboxes"][0]["folders"]}
                self.assertFalse(by_folder3["configured_id"].get("cold_deferred"))
                self.assertGreater(transport.requests_sent - req_before_r3, req_r2)
            finally:
                store.close()

    def test_skip_read_back_skips_store_scan_and_returns_ok(self):
        graph = FakeGraph()
        graph.put(BOX_A, "MSG-1", "CK-1-1")
        with tempfile.TemporaryDirectory() as tmp:
            audience = Path(tmp) / "audience.json"
            audience.write_text(json.dumps({
                "schema": "plx-live-source-audience/v1", "tenant": "plx",
                "audiences": {f"mail:{UPN_A}": ["svc:mail-capture"]},
                "classifications": {"mail:*": "restricted"}}))
            scope = Path(tmp) / "scope.json"
            scope.write_text(json.dumps({"schema": capture_mail_scope.SCOPE_SCHEMA,
                                         "mailboxes": [{"address": UPN_A}]}))
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    mock.patch.object(MailScope, "builtin", lambda: SYNTHETIC), \
                    mock.patch.object(capture_mail.MailCaptureStore, "messages",
                                      side_effect=AssertionError("read_back should be skipped")):
                code = graph_read.main([
                    "mail-capture", "--state-dir", str(Path(tmp) / "st"),
                    "--scope", str(scope), "--live-audience", str(audience),
                    "--runs", "1", "--runs-only", "--skip-read-back",
                    "--cold-folder-interval-seconds", "900",
                    "--cold-folders-per-mailbox", "25",
                ], environ=ENV, sender=graph)
            self.assertEqual(code, 0, out.getvalue())
            report = json.loads(out.getvalue())
            self.assertTrue(report["ok"])
            self.assertEqual(report["read_back"], "skipped")
            self.assertFalse(report["drained"])
            self.assertEqual(report["summary"]["mailboxes_complete"], 1)
            self.assertIsNone(report["summary"]["store_bytes"])
            self.assertFalse(report["summary"]["store_full"])

    def test_skip_read_back_skips_store_bytes_and_coverage_queries(self):
        graph = FakeGraph()
        graph.put(BOX_A, "MSG-1", "CK-1-1")
        with tempfile.TemporaryDirectory() as tmp:
            audience = Path(tmp) / "audience.json"
            audience.write_text(json.dumps({
                "schema": "plx-live-source-audience/v1", "tenant": "plx",
                "audiences": {f"mail:{UPN_A}": ["svc:mail-capture"]},
                "classifications": {"mail:*": "restricted"}}))
            scope = Path(tmp) / "scope.json"
            scope.write_text(json.dumps({"schema": capture_mail_scope.SCOPE_SCHEMA,
                                         "mailboxes": [{"address": UPN_A}]}))
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    mock.patch.object(MailScope, "builtin", lambda: SYNTHETIC), \
                    mock.patch.object(capture_mail.MailCaptureStore, "store_bytes",
                                      side_effect=AssertionError("store_bytes must be skipped")), \
                    mock.patch.object(capture_mail.MailCaptureStore, "_measure_keys_bytes",
                                      side_effect=AssertionError("unexpected dbstat scan")), \
                    mock.patch.object(capture_mail.MailCapture, "_coverage",
                                      side_effect=AssertionError("_coverage must be skipped")):
                code = graph_read.main([
                    "mail-capture", "--state-dir", str(Path(tmp) / "st"),
                    "--scope", str(scope), "--live-audience", str(audience),
                    "--runs", "1", "--runs-only", "--skip-read-back",
                ], environ=ENV, sender=graph)
            self.assertEqual(code, 0, out.getvalue())
            report = json.loads(out.getvalue())
            self.assertTrue(report["ok"])
            self.assertIsNone(report["summary"]["store_bytes"])


class PeoplePrepCacheTests(unittest.TestCase):
    """Read-through TTL cache for ``prepare_people()`` Graph directory/group calls."""

    def _run_prep(self, tmp: Path, graph: FakeGraph, *, env: Mapping[str, str] = ENV,
                  now: float = 1_700_000_000.0, ttl: float = 900.0):
        api, transport = graph_read.build_graph(env, sender=graph, capture=True)
        audience_path = tmp / "audience.json"
        if not audience_path.exists():
            audience_path.write_text(json.dumps({
                "schema": "plx-live-source-audience/v1", "tenant": "plx",
                "audiences": {f"mail:{UPN_A}": ["svc:mail-capture"]},
                "classifications": {"mail:*": "restricted"}}))
        audience = LiveSourceAudience.from_file(audience_path)
        reader = graph_read.GraphMailReader(api, audience)
        store_root = tmp / "st" / "mail-capture"
        store_root.mkdir(parents=True, exist_ok=True)
        with capture_mail_priority.people_prep_cache_context(
            reader, store_root, ttl_seconds=ttl, environ=env, wall_clock=lambda: now,
        ):
            reader.prepare_people()
        return reader, transport, store_root / capture_mail_priority.PEOPLE_PREP_CACHE_FILE

    def test_warm_pass_reuses_cached_directory_and_groups_with_zero_graph_calls(self):
        graph = FakeGraph()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reader1, t1, cache_file = self._run_prep(root, graph, now=1_700_000_000.0)
            self.assertGreater(t1.requests_sent, 0)
            self.assertTrue(cache_file.exists())
            self.assertTrue(reader1.people.bound)
            self.assertTrue(reader1.people.groups_listed)

            # Second fresh process within 15-min TTL: 0 Graph requests, same bound exclusion state
            reader2, t2, _ = self._run_prep(root, graph, now=1_700_000_300.0)
            self.assertEqual(t2.requests_sent, 0)
            self.assertTrue(reader2.people.bound)
            self.assertTrue(reader2.people.groups_listed)
            self.assertEqual(reader1.people._addresses, reader2.people._addresses)
            self.assertEqual(reader1.people._groups, reader2.people._groups)

    def test_expired_cache_refetches_from_live_graph(self):
        graph = FakeGraph()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, t1, _ = self._run_prep(root, graph, now=1_700_000_000.0, ttl=900.0)
            self.assertGreater(t1.requests_sent, 0)

            # At TTL boundary (+901s): must miss and re-fetch live
            _, t2, _ = self._run_prep(root, graph, now=1_700_000_901.0, ttl=900.0)
            self.assertEqual(t2.requests_sent, t1.requests_sent)

    def test_config_digest_change_invalidates_cache(self):
        graph = FakeGraph()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, t1, _ = self._run_prep(root, graph, env=ENV, now=1_700_000_000.0)
            self.assertGreater(t1.requests_sent, 0)

            alt_env = dict(ENV)
            alt_env["PLX_EXCLUDED_PEOPLE_OIDS"] = (
                ENV["PLX_EXCLUDED_PEOPLE_OIDS"] + ",bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            )
            reader2, t2, _ = self._run_prep(root, graph, env=alt_env, now=1_700_000_100.0)
            self.assertEqual(t2.requests_sent, t1.requests_sent)
            self.assertTrue(reader2.people.bound)

    def test_corrupt_or_incomplete_cache_falls_back_fail_closed_to_live_graph(self):
        graph = FakeGraph()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, t1, cache_file = self._run_prep(root, graph, now=1_700_000_000.0)
            self.assertGreater(t1.requests_sent, 0)

            # Corrupt JSON -> falls back to live Graph cleanly
            cache_file.write_text("{not valid json", encoding="utf-8")
            reader_corrupt, t_corrupt, _ = self._run_prep(root, graph, now=1_700_000_050.0)
            self.assertEqual(t_corrupt.requests_sent, t1.requests_sent)
            self.assertTrue(reader_corrupt.people.bound)

            # Tampered incomplete entry -> rejected fail-closed and re-fetched live
            doc = json.loads(cache_file.read_text(encoding="utf-8"))
            first_key = next(iter(doc["pages"]))
            doc["pages"][first_key]["completeness"]["complete"] = False
            cache_file.write_text(json.dumps(doc), encoding="utf-8")
            reader_inc, t_inc, _ = self._run_prep(root, graph, now=1_700_000_060.0)
            self.assertEqual(t_inc.requests_sent, t1.requests_sent)
            self.assertTrue(reader_inc.people.bound)


class FastPassMaintenanceTests(unittest.TestCase):
    def test_fast_repair_due_cadence_and_locked_store(self):
        from integrations.capture_mail_extract import _LockedStore

        clock = [datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)]
        with tempfile.TemporaryDirectory() as tmp:
            store = capture_mail.MailCaptureStore(Path(tmp), clock=lambda: clock[0])
            locked = _LockedStore(store)
            try:
                self.assertTrue(capture_mail_priority.fast_repair_due(locked, "mb-1", "fld-1"))
                capture_mail_priority.mark_fast_repair(locked, "mb-1", "fld-1")
                self.assertFalse(capture_mail_priority.fast_repair_due(locked, "mb-1", "fld-1"))
                self.assertTrue(capture_mail_priority.fast_repair_due(locked, "mb-1", "fld-2"))
                clock[0] += timedelta(seconds=capture_mail_priority.FAST_REPAIR_INTERVAL_SECONDS + 1)
                self.assertTrue(capture_mail_priority.fast_repair_due(locked, "mb-1", "fld-1"))
            finally:
                store.close()

    def test_skip_coverage_fast_pass_defers_repeated_degraded_scans_and_skips_reextract(self):
        clock = [datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)]
        graph = FakeGraph()
        graph.put(BOX_A, "M-FAST-1", "CK-1", received="2026-12-03T09:55:00Z")
        with tempfile.TemporaryDirectory() as tmp:
            audience_path = Path(tmp) / "audience.json"
            audience_path.write_text(json.dumps({
                "schema": "plx-live-source-audience/v1", "tenant": "plx",
                "audiences": {f"mail:{UPN_A}": ["svc:mail-capture"]},
                "classifications": {"mail:*": "restricted"}}))
            audience = LiveSourceAudience.from_file(audience_path)
            scope = CaptureScope([{"address": UPN_A, "folders": ["inbox"]}],
                                 allowlist=SYNTHETIC)
            store = capture_mail.MailCaptureStore(Path(tmp) / "st", clock=lambda: clock[0])
            try:
                api, _ = graph_read.build_graph(ENV, sender=graph, capture=True)
                reader = graph_read.GraphMailReader(api, audience)
                actor = Actor(audience.tenant, frozenset({"svc:mail-capture"}), "restricted")
                cap1 = capture_mail.MailCapture(store, reader, actor, skip_coverage=True)
                with (mock.patch.object(cap1, "_repair_degraded") as r1,
                      mock.patch.object(cap1, "_reextract") as e1,
                      mock.patch.object(cap1, "_retry_undecided") as u1):
                    out1 = cap1.run(scope)
                self.assertTrue(out1["complete"])
                self.assertEqual(r1.call_count, 1)
                self.assertEqual(e1.call_count, 0)
                self.assertEqual(u1.call_count, 1)

                # Immediate second fast pass (60 s later) skips _repair_degraded and _reextract
                clock[0] += timedelta(seconds=60)
                cap2 = capture_mail.MailCapture(store, reader, actor, skip_coverage=True)
                with (mock.patch.object(cap2, "_repair_degraded") as r2,
                      mock.patch.object(cap2, "_reextract") as e2,
                      mock.patch.object(cap2, "_retry_undecided") as u2):
                    out2 = cap2.run(scope)
                self.assertTrue(out2["complete"])
                self.assertEqual(r2.call_count, 0)
                self.assertEqual(e2.call_count, 0)
                self.assertEqual(u2.call_count, 1)

                # After FAST_REPAIR_INTERVAL_SECONDS, periodic degraded scan runs again
                clock[0] += timedelta(seconds=capture_mail_priority.FAST_REPAIR_INTERVAL_SECONDS + 1)
                cap3 = capture_mail.MailCapture(store, reader, actor, skip_coverage=True)
                with mock.patch.object(cap3, "_repair_degraded") as r3:
                    out3 = cap3.run(scope)
                self.assertTrue(out3["complete"])
                self.assertEqual(r3.call_count, 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
