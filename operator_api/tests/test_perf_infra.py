"""Unit tests for operator_api performance infrastructure:
- Streaming-safe GZip middleware (compresses JSON >= 512 B, never buffers SSE/NDJSON)
- SharePoint folders TTL cache in InstructMixin
- Parallel & canonical-slice late_list in ScreensMixin
- Non-blocking cached sidebar counts (home_decisions, assist_ready)
"""
from __future__ import annotations

import gzip
from types import SimpleNamespace
import unittest

from fastapi.testclient import TestClient

from operator_api.app import _fast_core_from_held, create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.backend_screens import ScreensMixin
from operator_api.instruct_api import InstructMixin
from operator_api.mock import MockBackend
from operator_api import models as m


class StreamingSafeGZipTests(unittest.TestCase):
    def setUp(self) -> None:
        identity = fixture_identity("plx", ["staff:demo"])
        self.app = create_app(MockBackend(step_delay=0.0), DevAuth(identity, mode="mock"),
                              secure_cookie=False)
        self.client = TestClient(self.app)
        res = self.client.post("/api/auth/dev-login", json={})
        self.assertEqual(res.status_code, 200)

    def test_large_json_is_gzip_compressed(self) -> None:
        res = self.client.get("/api/home", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("content-encoding"), "gzip")
        self.assertIn("Accept-Encoding", res.headers.get("vary", ""))
        self.assertIsInstance(res.json(), dict)

    def test_sse_events_never_buffered_or_double_encoded(self) -> None:
        res = self.client.post(
            "/api/ask",
            json={"question": "Which purchase orders are late?"},
            headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.headers.get("content-type", "").startswith("text/event-stream"))
        # /api/ask handles its own stream encoding; middleware passes SSE through without buffering
        self.assertIn("event: answer", res.text)

    def test_small_json_below_threshold_not_gzipped(self) -> None:
        res = self.client.get("/api/auth/config", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.headers.get("content-encoding"))


class SharePointFoldersCacheTests(unittest.TestCase):
    def test_sharepoint_folders_cached_within_ttl(self) -> None:
        calls = {"count": 0}

        class _FakePg:
            def execute(self, *_a, **_kw):
                calls["count"] += 1
                return SimpleNamespace(fetchall=lambda: [
                    ("Shared Documents/Operations", 12, "sharepoint://drive1/file.xlsx"),
                    ("Shared Documents/Finance", 5, "sharepoint://drive1/fin.xlsx"),
                ])

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        class _FakeBackend(InstructMixin):
            def __init__(self) -> None:
                self.pool = SimpleNamespace(connection=lambda: _FakePg())
                self.sharepoint_capture_dir = None

            def _sharepoint_scope_drives(self):
                return [{"drive_id": "drive1"}]

        backend = _FakeBackend()
        reader = SimpleNamespace(key="r1", mode="dev")
        first = backend.sharepoint_folders(reader, limit=10)
        second = backend.sharepoint_folders(reader, limit=2)
        self.assertEqual(calls["count"], 1)
        self.assertGreaterEqual(len(first), 2)
        self.assertEqual(len(second), 2)
        self.assertEqual(second[0]["path"], "Shared Documents/Operations")


class SidebarCachedCountsTests(unittest.TestCase):
    def test_cached_sidebar_counts_reads_only_warm_memory(self) -> None:
        needs = SimpleNamespace(items=[
            SimpleNamespace(kind="reply", object_type=None),
            SimpleNamespace(kind="task", object_type=None),
            SimpleNamespace(kind="alert", object_type="Batch"),
            SimpleNamespace(kind="alert", object_type="Customer", alert_kind="price_below_typical"),
            SimpleNamespace(kind="waiting", object_type="PurchaseOrder"),
        ])
        drafts = SimpleNamespace(items=[
            SimpleNamespace(kind="reply"),
            SimpleNamespace(kind="your_call"),
            SimpleNamespace(kind="todo"),
        ])

        class _FakeScreens(ScreensMixin):
            def _held_good(self, key: tuple):
                if key[2] == ("home_needs",):
                    return ("ts", needs)
                if key[2] == ("assist_drafts", False):
                    return ("ts", drafts)
                return None

            def assist_jobs(self, _reader):
                return {
                    "jobs": [
                        {"pieces": [{"status": "prepared", "decision": None}]},
                        {"pieces": [{"status": "prepared", "decision": "approved"}]},
                    ]
                }

        reader = SimpleNamespace(key="r1", mode="dev")
        home_dec, assist_rdy = _FakeScreens()._cached_sidebar_counts(reader)
        # one rule with the app (isDecision): replies and tasks; holds and pricing alerts are their own sections
        self.assertEqual(home_dec, 2)
        # 1 prepared undecided job + the reply and your-call items in the inbox (the app's Assist badge)
        self.assertEqual(assist_rdy, 3)

    def test_assist_count_unknown_until_the_inbox_is_warm(self) -> None:
        class _ColdInbox(ScreensMixin):
            def _held_good(self, key: tuple):
                return None if (key[2] and key[2][0] == "assist_drafts") else ("ts", SimpleNamespace(items=[]))

            def assist_jobs(self, _reader):
                return {"jobs": [{"pieces": [{"status": "prepared", "decision": None}]}]}

        _home, assist_rdy = _ColdInbox()._cached_sidebar_counts(SimpleNamespace(key="r1", mode="dev"))
        self.assertIsNone(assist_rdy)


class ETagAndHotReadCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.identity = fixture_identity("plx", ["staff:demo"])
        self.backend = MockBackend(step_delay=0.0)
        self.app = create_app(
            self.backend,
            DevAuth(self.identity, mode="mock"),
            secure_cookie=False,
            response_cache=True,
        )
        self.client = TestClient(self.app)
        res = self.client.post("/api/auth/dev-login", json={})
        self.assertEqual(res.status_code, 200)

    def test_etag_and_304_not_modified(self) -> None:
        first = self.client.get("/api/records/views", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(first.status_code, 200)
        etag = first.headers.get("etag")
        self.assertIsNotNone(etag)
        self.assertTrue(etag.startswith('W/"'))
        second = self.client.get(
            "/api/records/views",
            headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
        )
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second.headers.get("etag"), etag)
        self.assertEqual(second.content, b"")

    def test_hot_read_cache_dedupes_and_invalidates_on_write(self) -> None:
        calls = {"n": 0}
        orig = self.backend.suggest

        def counted(*args, **kwargs):
            calls["n"] += 1
            return orig(*args, **kwargs)

        self.backend.suggest = counted  # type: ignore[method-assign]
        r1 = self.client.get("/api/suggest?q=PO&limit=5", headers={"Accept-Encoding": "gzip"})
        r2 = self.client.get("/api/suggest?q=PO&limit=5", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(r1.json(), r2.json())

        # Any write invalidates the reader's hot read cache automatically
        w = self.client.post("/api/watch/alerts/read", json={"alert_ids": []})
        self.assertEqual(w.status_code, 200)
        r3 = self.client.get("/api/suggest?q=PO&limit=5", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(calls["n"], 2)

    def test_hot_read_cache_covers_nav_endpoints_and_bypasses_live_insight_refresh(self) -> None:
        from operator_api.app import _HotReadCache
        for ep in (
            "/api/home/bundle",
            "/api/home/needs",
            "/api/sidebar",
            "/api/assist/jobs",
            "/api/assist/workflows",
            "/api/autopilot/drafts",
            "/api/insights",
            "/api/insights/measure_revenue",
            "/api/records/views",
            "/api/records/list",
            "/api/brief/meetings",
            "/api/sharepoint/folders",
            "/api/ask/chats",
            "/api/team",
            "/api/data-health",
            "/api/ops/status",
            "/api/object/PurchaseOrder/106001",
        ):
            self.assertGreater(_HotReadCache.ttl_for(ep), 0.0, ep)

        # Bounded total byte LRU eviction keeps cache memory strictly capped
        cache = _HotReadCache(max_entries=10, max_bytes=100, max_total_bytes=120)
        cache.put(("r", "d", None, "/a", ""), raw=b"x" * 70, gz=None, etag=b'W/"1"', content_type=b"application/json", door="d", ttl=60.0)
        cache.put(("r", "d", None, "/b", ""), raw=b"y" * 70, gz=None, etag=b'W/"2"', content_type=b"application/json", door="d", ttl=60.0)
        self.assertIsNone(cache.get(("r", "d", None, "/a", "")))
        self.assertIsNotNone(cache.get(("r", "d", None, "/b", "")))

        # POST /api/ask invalidates cached /api/ask/chats so new conversations appear immediately
        calls = {"n": 0}
        orig_chats = self.app.state.work_log.chats

        def counted_chats(*args, **kwargs):
            calls["n"] += 1
            return orig_chats(*args, **kwargs)

        self.app.state.work_log.chats = counted_chats  # type: ignore[method-assign]
        c1 = self.client.get("/api/ask/chats", headers={"Accept-Encoding": "gzip"})
        c2 = self.client.get("/api/ask/chats", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(c1.status_code, 200)
        self.assertEqual(c2.status_code, 200)
        self.assertEqual(calls["n"], 1)

        ask_res = self.client.post("/api/ask", json={"question": "Which purchase orders are late?"})
        self.assertEqual(ask_res.status_code, 200)
        c3 = self.client.get("/api/ask/chats", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(c3.status_code, 200)
        self.assertEqual(calls["n"], 2)


class FastCoreFromHeldTests(unittest.TestCase):
    def test_serves_when_access_matches_and_skips_when_changed(self) -> None:
        page = m.ObjectPage(
            object_id="PurchaseOrder:1",
            type="PurchaseOrder",
            label="PO 106001",
            summary="Purchase order",
            status=m.ObjectStatus(state="open", text="Open"),
            complete=True,
            freshness=m.Freshness(),
        )
        access_state = {"cur": ("fp1", True)}

        class _FakeBackend:
            def _held_good(self, key: tuple):
                return (1.0, page, ("fp1", True))

            def _access_now(self, _who):
                return access_state["cur"]

            def _labelled(self, _who, p, _route):
                return p

        who = SimpleNamespace(key="r1", mode="dev", session=SimpleNamespace(view_as=False, canary=False))
        got = _fast_core_from_held(_FakeBackend(), who, "PurchaseOrder", "106001")
        self.assertIs(got, page)

        # Policy state changed: must fail closed and return None
        access_state["cur"] = ("fp2", True)
        self.assertIsNone(_fast_core_from_held(_FakeBackend(), who, "PurchaseOrder", "106001"))

        # View-as session: must fail closed and return None
        access_state["cur"] = ("fp1", True)
        va_who = SimpleNamespace(key="r1", mode="dev", session=SimpleNamespace(view_as=True, canary=False))
        self.assertIsNone(_fast_core_from_held(_FakeBackend(), va_who, "PurchaseOrder", "106001"))


class ColdSpeedSwrAndInvalidationTests(unittest.TestCase):
    def test_swr_serves_stale_for_same_reader_scope_and_isolates_across_scopes(self) -> None:
        from operator_api.app import _HotReadCache
        cache = _HotReadCache(max_entries=16, max_bytes=1024, max_total_bytes=4096, swr_window=60.0)
        key_v1 = ("readerA", "door1", "inputs_v1", "/api/home/needs", "")
        key_v2 = ("readerA", "door1", "inputs_v2", "/api/home/needs", "")
        other_door = ("readerA", "door2", "inputs_v1", "/api/home/needs", "")
        other_reader = ("readerB", "door1", "inputs_v1", "/api/home/needs", "")

        cache.put(key_v1, raw=b'{"total":3}', gz=None, etag=b'W/"1"',
                  content_type=b"application/json", door="door1", ttl=0.01)

        # Fresh hit on exact key
        hit, stale = cache.get_swr(key_v1)
        self.assertIsNotNone(hit)
        self.assertFalse(stale)

        # Inputs moved (delta publish): SWR still serves instantaneously with needs_refresh=True
        hit2, stale2 = cache.get_swr(key_v2)
        self.assertIsNotNone(hit2)
        self.assertTrue(stale2)
        self.assertIsNone(cache.get(key_v2))

        # Different door or different reader MUST NEVER see cached entry
        self.assertEqual(cache.get_swr(other_door), (None, False))
        self.assertEqual(cache.get_swr(other_reader), (None, False))

        # Scoped path invalidation removes only matching paths
        cache.put(("readerA", "door1", "inputs_v1", "/api/briefing", ""), raw=b'{"ok":1}', gz=None,
                  etag=b'W/"2"', content_type=b"application/json", door="door1", ttl=60.0)
        cache.invalidate_reader_paths("readerA", ("/api/briefing", "/api/home"))
        self.assertEqual(cache.get_swr(("readerA", "door1", "inputs_v1", "/api/briefing", "")), (None, False))
        # /api/home/needs must NOT be evicted by /api/home
        hit3, _ = cache.get_swr(key_v2)
        self.assertIsNotNone(hit3)

    def test_read_only_posts_and_scoped_writes_preserve_unrelated_caches(self) -> None:
        from operator_api.app import _is_read_post, _write_screens_for, _hot_paths_for_screens
        for p in (
            "/api/assist/workflows/parse",
            "/api/assist/workflows/dry-run",
            "/api/assist/workflows/wf-123/dry-run",
            "/api/insights/revenue/filtered",
            "/api/statement/read",
            "/api/charts/file",
            "/api/export/xlsx",
            "/api/actions/preview",
            "/api/view-as/start",
            "/api/view-as/end",
        ):
            self.assertTrue(_is_read_post(p), p)
        self.assertFalse(_is_read_post("/api/assist/workflows"))
        self.assertFalse(_is_read_post("/api/home/item-state"))
        self.assertEqual(
            _write_screens_for("/api/assist/workflows/wf-1/pause"),
            frozenset({"assist_drafts", "autopilot", "autopilot_drafts", "home_needs"}),
        )
        briefing_paths = _hot_paths_for_screens(_write_screens_for("/api/briefing/seen"))
        self.assertIn("/api/briefing", briefing_paths)
        self.assertNotIn("/api/home/needs", briefing_paths)
        self.assertNotIn("/api/autopilot/drafts", briefing_paths)

    def test_proxied_zstd_bypasses_python_gzip_and_keeps_etag_304(self) -> None:
        from operator_api.app import _HotReadCache
        self.assertGreater(_HotReadCache.ttl_for("/api/ask/optionality"), 0.0)
        self.assertGreater(_HotReadCache.ttl_for("/api/brief/Customer/C-100"), 0.0)

        identity = fixture_identity("plx", ["staff:demo"])
        app = create_app(MockBackend(step_delay=0.0), DevAuth(identity, mode="mock"),
                         secure_cookie=False)
        client = TestClient(app)
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
        # Proxied browser advertising zstd: Python skips gzip so Caddy compresses to zstd
        r1 = client.get(
            "/api/home",
            headers={"Accept-Encoding": "gzip, deflate, br, zstd", "X-Forwarded-For": "198.51.100.1"},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertIsNone(r1.headers.get("content-encoding"))
        etag = r1.headers.get("etag")
        self.assertTrue(etag and etag.startswith('W/"'))

        # Conditional GET still returns 304 Not Modified with empty body
        r2 = client.get(
            "/api/home",
            headers={
                "Accept-Encoding": "gzip, deflate, br, zstd",
                "X-Forwarded-For": "198.51.100.1",
                "If-None-Match": etag,
            },
        )
        self.assertEqual(r2.status_code, 304)
        self.assertEqual(r2.content, b"")

    def test_worker_workspace_lru_and_trim_allocator(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from operator_api import serving

        closed: list[str] = []

        class _FakeView:
            def __init__(self, key: str) -> None:
                self.key = key
                self.bound = 0

            def bind(self, _session) -> None:
                self.bound += 1

            def close(self) -> None:
                closed.append(self.key)

        worker = serving.Worker(lambda s: _FakeView(",".join(sorted(s.principals))))
        s1 = SimpleNamespace(principals=("a",))
        s2 = SimpleNamespace(principals=("b",))
        s3 = SimpleNamespace(principals=("c",))
        with mock.patch.object(serving, "MAX_WORKSPACES", 2):
            worker._workspace(s1)
            worker._workspace(s2)
            # Touch s1 so s2 becomes least-recently-used
            worker._workspace(s1)
            worker._workspace(s3)
        self.assertEqual(closed, ["b"])
        self.assertEqual(list(worker.cache.keys()), ["a", "c"])
        # Smoke test allocator trim helper
        serving.trim_allocator()

    def test_periodic_trim_never_forces_a_full_collection(self) -> None:
        """The API main process's minute pass froze every request thread ~1.1-1.7 s with a
        full gc.collect() (12-01); it returns arena pages only, and only past its floor."""
        from unittest import mock
        from operator_api import serving

        trims: list[int] = []
        with mock.patch.object(serving.gc, "collect", side_effect=AssertionError("full collect")), \
                mock.patch.object(serving, "_LIBC_TRIM", lambda pad: trims.append(pad) or 1):
            self.assertFalse(serving.periodic_trim(lambda: serving.TRIM_FLOOR_MB - 1))
            self.assertFalse(serving.periodic_trim(lambda: None))
            self.assertEqual(trims, [])
            self.assertTrue(serving.periodic_trim(lambda: serving.TRIM_FLOOR_MB))
        self.assertEqual(trims, [0])

    def test_ask_warm_is_non_blocking_when_session_prepare_is_slow(self) -> None:
        import threading
        import time
        from unittest import mock
        from operator_api import simple_ask

        gate = threading.Event()
        called = threading.Event()

        class _SlowAsker:
            def serves(self, _s) -> bool:
                return True

            def _reader_key(self, _s) -> str:
                return "slow-reader"

            def _start_digest(self, _s) -> str:
                return "d1"

        backend = MockBackend(step_delay=0.0)
        backend.agent_ask = _SlowAsker()
        identity = fixture_identity("plx", ["staff:demo"])
        app = create_app(backend, DevAuth(identity, mode="mock"), secure_cookie=False)
        client = TestClient(app)
        self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)

        def _slow_ready(_b, _w) -> bool:
            called.set()
            gate.wait(timeout=2.0)
            return True

        with mock.patch.object(simple_ask, "ready", side_effect=_slow_ready):
            t0 = time.monotonic()
            res = client.post("/api/ask/warm")
            elapsed = time.monotonic() - t0
            gate.set()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ready": False, "warming": True})
        self.assertLess(elapsed, 0.5)
        self.assertTrue(called.wait(timeout=1.0))


if __name__ == "__main__":
    unittest.main()
