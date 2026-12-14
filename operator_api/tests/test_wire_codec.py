"""Tests for X-PLX-Wire: 1 compact wire codec, Brotli transport, pre-compressed hot cache,
coalesced GET /api/batch, and fast ask_optionality loading."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from fastapi import Request
from fastapi.testclient import TestClient

from operator_api import ask_optionality as ao
from operator_api.app import _HotReadCache, _warm_first_use, create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend
from operator_api.wire_codec import (
    decode_wire_obj,
    encode_wire_bytes,
    encode_wire_obj,
    validate_batch_subpath,
)


class StartupSerializationTests(unittest.TestCase):
    def test_warmup_compacts_one_document_and_serializes_reads_without_brotli(self) -> None:
        from operator_api import models as m

        serialized = set()
        dump = m._Model.model_dump_json

        def record(model, **kwargs):
            result = dump(model, **kwargs)
            serialized.add(type(model))
            return result

        with patch("operator_api.app._brotli", None), \
                patch("operator_api.app.encode_wire_bytes", wraps=encode_wire_bytes) as encode, \
                patch.object(m._Model, "model_dump_json", record):
            _warm_first_use(MockBackend())
        encode.assert_called_once()
        raw = encode.call_args.args[0]
        encoded = encode_wire_bytes(raw)
        self.assertIsNotNone(encoded)
        self.assertEqual(decode_wire_obj(json.loads(encoded)), json.loads(raw))
        expected = {m.Home, m.HomeNeeds, m.Sidebar, m.Briefing, m.Suggestions,
                    m.AutopilotArea, m.TemplateList, m.RecordList}
        self.assertEqual(expected - serialized, set())


class WireCodecRoundTripTests(unittest.TestCase):
    def test_lossless_roundtrip_edge_cases_and_null_preservation(self) -> None:
        sample = {
            "records": [
                {"id": "1", "title": "Alpha", "age_days": None, "tags": ["~", "x"], "meta": {"a": 1, "b": None}},
                {"id": "2", "title": "Beta", "age_days": 0, "tags": ["~r", "y"], "meta": {"a": 2, "b": False}},
                {"id": "3", "title": "Gamma", "age_days": 5, "tags": ["~~", "z"], "meta": {"a": 3, "b": True}},
            ],
            "literal_tilde": ["~", 0, "not-a-shape"],
            "literal_rows": ["~r", 0, ["x"]],
            "literal_str_ref": ["~s", 0],
            "literal_escape": ["~~", "already-escaped"],
            "repeated_list": [
                "https://contoso.sharepoint.com/sites/operations/shared",
                "https://contoso.sharepoint.com/sites/operations/shared",
                "https://contoso.sharepoint.com/sites/operations/shared",
                "https://contoso.sharepoint.com/sites/operations/shared",
            ],
            "dollar_obj": {"$w": 1, "$k": [["a"]], "$d": "keep-me"},
            "empty_list": [],
            "empty_dict": {},
            "unicode": "4 POs late — €12,500",
        }
        env = encode_wire_obj(sample)
        self.assertIsNotNone(env)
        assert env is not None
        self.assertEqual(env["$w"], 1)
        self.assertIsInstance(env["$k"], list)
        self.assertIn("$s", env)
        self.assertIn("https://contoso.sharepoint.com/sites/operations/shared", env["$s"])
        decoded = decode_wire_obj(env)
        self.assertEqual(decoded, sample)
        self.assertEqual(decoded["literal_str_ref"], ["~s", 0])
        # Strict null-vs-absent preservation
        self.assertIn("age_days", decoded["records"][0])
        self.assertIsNone(decoded["records"][0]["age_days"])
        self.assertIn("b", decoded["records"][0]["meta"])
        self.assertIsNone(decoded["records"][0]["meta"]["b"])
        # Exact bool vs int preservation
        self.assertIs(decoded["records"][1]["meta"]["b"], False)
        self.assertIs(decoded["records"][2]["meta"]["b"], True)
        self.assertEqual(decoded["records"][1]["age_days"], 0)
        self.assertIsNot(decoded["records"][1]["age_days"], False)

    def test_small_payload_returns_none_no_bloat(self) -> None:
        self.assertIsNone(encode_wire_bytes(b'{"ok":true}'))

    def test_string_interning_compacts_repeated_strings_and_escapes_tag(self) -> None:
        long_url = "https://operations.example.com/records/purchase-orders/status/late"
        payload = {
            "urls": [long_url] * 12,
            "nested": [["~s", 0], [long_url, "~s"], ["~~", "~s", 1]],
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        encoded_bytes = encode_wire_bytes(raw)
        self.assertIsNotNone(encoded_bytes)
        assert encoded_bytes is not None
        self.assertLess(len(encoded_bytes), len(raw) // 2)
        env = json.loads(encoded_bytes)
        self.assertEqual(env["$k"], [])
        self.assertEqual(env["$s"], [long_url])
        self.assertEqual(decode_wire_obj(env), payload)

    def test_validate_batch_subpath_rejects_unsafe_and_streaming_paths(self) -> None:
        self.assertEqual(validate_batch_subpath("/api/me"), ("/api/me", ""))
        self.assertEqual(
            validate_batch_subpath("/api/late?offset=0&limit=25"),
            ("/api/late", "offset=0&limit=25"),
        )
        for bad in (
            "",
            "/api/batch",
            "/api/batch?p=/api/me",
            "/api/events",
            "/api/insights/all/stream",
            "/api/ask/runs/abc/stream",
            "/api/files/original?id=1",
            "/api/data-health/export",
            "/api/../etc/passwd",
            "/api/%2e%2e/other",
            "/api/%62atch",
            "/api/ask/runs/x%2fstream",
            "/api/%00",
            "/api/%ff",
            "https://evil.example/api/me",
            "/not-api/me",
            "/api/me\r\nX-Inject: 1",
        ):
            self.assertIsNone(validate_batch_subpath(bad), bad)


class WireHttpProtocolAndBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.identity = fixture_identity("plx", ["staff:demo"])
        self.backend = MockBackend(step_delay=0.0)
        self.app = create_app(
            self.backend,
            DevAuth(self.identity, mode="mock"),
            secure_cookie=False,
            response_cache=True,
        )
        self.client = TestClient(self.app, base_url="http://testserver")
        self.assertEqual(self.client.post("/api/auth/dev-login", json={}).status_code, 200)

    def test_batch_matches_direct_path_query_and_prefetch_intent(self) -> None:
        @self.app.get("/api/wire-test/{ref:path}")
        def echo(request: Request, ref: str, q: str):
            return {"ref": ref, "q": q, "ahead": request.headers.get("x-plx-ahead")}

        path = "/api/wire-test/%C3%A9%20a%3Ab%2Fc?q=a%2Bb"
        headers = {"X-PLX-Ahead": "1"}
        direct = self.client.get(path, headers=headers)
        self.assertEqual(direct.json(), {"ref": "é a:b/c", "q": "a+b", "ahead": "1"})
        item = self.client.get("/api/batch", params={"p": path}, headers=headers).json()["items"][0]
        self.assertEqual((item["path"], item["status"], item["body"]), (path, 200, direct.json()))

    def test_late_compression_respects_budget_and_replacement(self) -> None:
        cache = _HotReadCache(max_total_bytes=10)
        def put(path):
            return cache.put(("reader", "scope", "inputs", path, ""), raw=b"1234", gz=None,
                             etag=b"tag", content_type=b"application/json", door="", ttl=30)
        old = put("/api/home")
        current = put("/api/home")
        cache.store_variant(old, br=b"123")
        self.assertEqual(cache._total_bytes, 4)
        other = put("/api/sidebar")
        cache.store_variant(other, gz=b"123")
        self.assertEqual(cache._total_bytes, 7)
        self.assertNotIn(current, cache._entries.values())
        cache.invalidate_all()
        cache.store_variant(other, br=b"123")
        self.assertEqual(cache._total_bytes, 0)

    def test_full_calendar_preserves_nullable_fields_and_meeting_context(self) -> None:
        from operator_api import models as m

        meeting = m.UpcomingMeeting(
            object=m.ObjectRef(type="CalendarEvent", object_id="m", label="Planning", open_url="/calendar/m"),
            agenda="Review orders", open_items=[m.MeetingOpenItem(label="Confirm date")],
            brief_url="/meetings/brief/CalendarEvent/m",
        )
        full = m.UpcomingMeetings(meetings=[meeting] * 7)
        self.backend.upcoming_meetings = lambda who: full
        path = "/api/brief/meetings"
        self.assertEqual(self.client.get(path).json(), full.model_dump(mode="json"))
        wire = self.client.get(path, headers={"X-PLX-Wire": "1"})
        self.assertEqual(decode_wire_obj(wire.json()), full.model_dump(mode="json"))

    def test_direct_brotli_preferred_over_gzip_and_cached_zero_recompress(self) -> None:
        r1 = self.client.get(
            "/api/home/bundle",
            headers={"Accept-Encoding": "zstd, br, gzip"},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.headers.get("content-encoding"), "br")
        self.assertIn("server-timing", r1.headers)
        etag = r1.headers.get("etag")
        self.assertTrue(etag and etag.startswith('W/"'))

        # Second request hits pre-compressed br cache entry directly
        r2 = self.client.get(
            "/api/home/bundle",
            headers={"Accept-Encoding": "zstd, br, gzip"},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.headers.get("content-encoding"), "br")
        self.assertEqual(r2.json(), r1.json())

        # Gzip-only client shares same cache entry and gets gzip
        r3 = self.client.get(
            "/api/home/bundle",
            headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.headers.get("content-encoding"), "gzip")
        self.assertEqual(r3.json(), r1.json())

        # br;q=0 falls back to gzip
        r4 = self.client.get(
            "/api/home/bundle",
            headers={"Accept-Encoding": "br;q=0, gzip"},
        )
        self.assertEqual(r4.status_code, 200)
        self.assertEqual(r4.headers.get("content-encoding"), "gzip")

        # 304 strips Server-Timing and returns empty body
        r5 = self.client.get(
            "/api/home/bundle",
            headers={"Accept-Encoding": "zstd, br, gzip", "If-None-Match": etag},
        )
        self.assertEqual(r5.status_code, 304)
        self.assertEqual(r5.content, b"")
        self.assertNotIn("server-timing", r5.headers)

    def test_wire_protocol_negotiation_lossless_and_isolated_from_standard_json(self) -> None:
        for path in (
            "/api/home/bundle",
            "/api/ask/optionality",
            "/api/briefing?since_visit=false",
            "/api/records/list?view=purchase_orders&limit=25",
        ):
            std = self.client.get(path, headers={"Accept-Encoding": "identity"})
            self.assertEqual(std.status_code, 200, path)
            self.assertIsNone(std.headers.get("x-plx-wire"), path)

            wire = self.client.get(
                path,
                headers={"Accept-Encoding": "identity", "X-PLX-Wire": "1"},
            )
            self.assertEqual(wire.status_code, 200, path)
            self.assertEqual(wire.headers.get("x-plx-wire"), "1", path)
            self.assertIn("X-PLX-Wire", wire.headers.get("vary", ""), path)
            self.assertLess(len(wire.content), len(std.content), path)
            self.assertNotEqual(wire.headers.get("etag"), std.headers.get("etag"), path)
            self.assertTrue((wire.headers.get("etag") or "").startswith('W/"w1-'), path)

            decoded = decode_wire_obj(wire.json())
            self.assertEqual(decoded, std.json(), path)

            # 304 with wire ETag works cleanly
            wire_304 = self.client.get(
                path,
                headers={
                    "Accept-Encoding": "br",
                    "X-PLX-Wire": "1",
                    "If-None-Match": wire.headers["etag"],
                },
            )
            self.assertEqual(wire_304.status_code, 304, path)
            self.assertEqual(wire_304.headers.get("x-plx-wire"), "1", path)
            self.assertEqual(wire_304.content, b"")

            # Standard caller immediately after still gets plain JSON (no wire leakage)
            std2 = self.client.get(path, headers={"Accept-Encoding": "identity"})
            self.assertEqual(std2.status_code, 200, path)
            self.assertIsNone(std2.headers.get("x-plx-wire"), path)
            self.assertEqual(std2.json(), std.json(), path)

    def test_batch_endpoint_coalesces_respects_auth_permissions_and_per_path_304(self) -> None:
        # Signed out -> 401
        anon = TestClient(self.app, base_url="http://testserver")
        self.assertEqual(anon.get("/api/batch?p=/api/me").status_code, 401)

        # Empty or > 12 -> 422
        self.assertEqual(self.client.get("/api/batch").status_code, 422)
        too_many = "&".join(["p=/api/me"] * 13)
        self.assertEqual(self.client.get(f"/api/batch?{too_many}").status_code, 422)

        # Normal coalesced batch including a 403 route (/api/team) and an invalid sub-path
        resp = self.client.get(
            "/api/batch",
            params={
                "p": [
                    "/api/auth/config",
                    "/api/me",
                    "/api/sidebar",
                    "/api/home/needs",
                    "/api/team",
                    "/api/batch",
                ]
            },
            headers={"Accept-Encoding": "br"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("content-encoding"), "br")
        items = resp.json()["items"]
        self.assertEqual(len(items), 6)

        by_path = {it["path"]: it for it in items}
        for ok_path in ("/api/auth/config", "/api/me", "/api/sidebar", "/api/home/needs"):
            self.assertEqual(by_path[ok_path]["status"], 200, ok_path)
            self.assertTrue(by_path[ok_path].get("etag"), ok_path)
            own = self.client.get(ok_path).json()
            self.assertEqual(by_path[ok_path]["body"], own, ok_path)

        # Permissions enforced per sub-route
        self.assertEqual(by_path["/api/team"]["status"], 403)
        # Recursion refused cleanly
        self.assertEqual(by_path["/api/batch"]["status"], 400)

        # Per-path If-None-Match via query param `e` -> 304 with zero body field
        me_etag = by_path["/api/me"]["etag"]
        sb_etag = by_path["/api/sidebar"]["etag"]
        resp_304 = self.client.get(
            "/api/batch",
            params={
                "p": ["/api/me", "/api/sidebar", "/api/home/needs"],
                "e": [me_etag, sb_etag, ""],
            },
        )
        self.assertEqual(resp_304.status_code, 200)
        items2 = {it["path"]: it for it in resp_304.json()["items"]}
        self.assertEqual(items2["/api/me"]["status"], 304)
        self.assertNotIn("body", items2["/api/me"])
        self.assertEqual(items2["/api/sidebar"]["status"], 304)
        self.assertNotIn("body", items2["/api/sidebar"])
        self.assertEqual(items2["/api/home/needs"]["status"], 200)
        self.assertIn("body", items2["/api/home/needs"])

        # Per-path If-None-Match via X-PLX-Batch-ETags header + X-PLX-Wire: 1
        resp_hdr = self.client.get(
            "/api/batch",
            params={"p": ["/api/me", "/api/home/bundle"]},
            headers={
                "X-PLX-Batch-ETags": json.dumps({"/api/me": me_etag}),
                "X-PLX-Wire": "1",
                "Accept-Encoding": "br",
            },
        )
        self.assertEqual(resp_hdr.status_code, 200)
        self.assertEqual(resp_hdr.headers.get("x-plx-wire"), "1")
        decoded = decode_wire_obj(resp_hdr.json())
        items3 = {it["path"]: it for it in decoded["items"]}
        self.assertEqual(items3["/api/me"]["status"], 304)
        self.assertNotIn("body", items3["/api/me"])
        self.assertEqual(items3["/api/home/bundle"]["status"], 200)

        # Cross-ETag 304: wire ETag from direct GET matches inside GET /api/batch, and batch std ETag matches direct X-PLX-Wire: 1
        direct_wire = self.client.get("/api/home/bundle", headers={"X-PLX-Wire": "1"})
        self.assertEqual(direct_wire.status_code, 200)
        wire_etag = direct_wire.headers["etag"]
        self.assertTrue(wire_etag.startswith('W/"w1-'))
        batch_cross = self.client.get(
            "/api/batch",
            params={"p": ["/api/home/bundle"]},
            headers={"X-PLX-Batch-ETags": json.dumps({"/api/home/bundle": wire_etag})},
        )
        self.assertEqual(batch_cross.status_code, 200)
        self.assertEqual(batch_cross.json()["items"][0]["status"], 304)
        self.assertNotIn("body", batch_cross.json()["items"][0])

        std_etag = items3["/api/home/bundle"]["etag"]
        direct_cross = self.client.get(
            "/api/home/bundle",
            headers={"X-PLX-Wire": "1", "If-None-Match": std_etag},
        )
        self.assertEqual(direct_cross.status_code, 304)
        self.assertEqual(direct_cross.headers.get("x-plx-wire"), "1")

    def test_fast_case_playbooks_matches_registry(self) -> None:
        from operating.playbooks import PlaybookRegistry

        expected_ids = sorted(
            f"case:{entry['id']}"
            for entry in PlaybookRegistry().load_directory().listing()
            if not entry.get("retired")
        )
        got_ids = sorted(item["id"] for item in ao._dynamic_case_playbooks())
        self.assertEqual(got_ids, expected_ids)


class _PerReaderRows(MockBackend):
    """Rows depend on who reads: each reader sees only their own."""

    def records_list(self, reader, view, *args, **kwargs):
        page = super().records_list(reader, view, *args, **kwargs)
        own = sum(ord(c) for c in reader.key) % 97 + 3
        return page.model_copy(update={"title": f"rows of {reader.key}", "total": own})

    def me(self, reader):
        return super().me(reader).model_copy(update={"display_name": f"name of {reader.key}"})


class CrossReaderIsolationTests(unittest.TestCase):
    """Two readers with different access, one API process: no cache entry, 304, wire variant
    or batch sub-request ever serves one reader's rows to the other."""

    PATHS = ("/api/records/list?view=purchase_orders&limit=25", "/api/me")

    def setUp(self) -> None:
        from operator_api.server import mock_ticket
        tickets = {
            "alice-ticket-0123456789": mock_ticket(
                "alice-ticket-0123456789", fixture_identity("plx", ["staff:alice"])),
            "bob-ticket-0123456789": mock_ticket(
                "bob-ticket-0123456789",
                fixture_identity("plx", ["staff:bob"], clearance="restricted")),
        }

        def identity(ticket):
            check = tickets.get(ticket)
            if check is None:
                from operating.session_identity import SessionIdentityRefused
                raise SessionIdentityRefused("session_ticket_invalid")
            return check(ticket)

        self.backend = _PerReaderRows(step_delay=0.0)
        self.app = create_app(self.backend, DevAuth(ticket_identity=identity, mode="mock"),
                              secure_cookie=False, response_cache=True)
        self.alice = self._signed_in("alice-ticket-0123456789")
        self.bob = self._signed_in("bob-ticket-0123456789")

    def _signed_in(self, ticket: str) -> TestClient:
        client = TestClient(self.app, base_url="http://testserver")
        ok = client.post("/api/auth/dev-login", json={"ticket": ticket})
        self.assertEqual(ok.status_code, 200, ok.text)
        return client

    def test_no_cache_304_wire_or_batch_path_crosses_readers(self) -> None:
        for path in self.PATHS:
            a1 = self.alice.get(path)
            a2 = self.alice.get(path)          # served from the hot cache
            self.assertEqual(a1.json(), a2.json(), path)
            self.assertIn("staff:alice", json.dumps(a1.json()), path)
            a_wire = self.alice.get(path, headers={"X-PLX-Wire": "1"})
            alice_etags = [a1.headers["etag"], a_wire.headers["etag"]]

            b1 = self.bob.get(path)
            self.assertEqual(b1.status_code, 200, path)
            self.assertNotIn("staff:alice", json.dumps(b1.json()), path)
            self.assertIn("staff:bob", json.dumps(b1.json()), path)
            self.assertNotEqual(b1.headers["etag"], a1.headers["etag"], path)

            for etag in alice_etags:
                # Alice's validators never earn Bob a 304: his own rows come back
                direct = self.bob.get(path, headers={"If-None-Match": etag})
                self.assertEqual(direct.status_code, 200, (path, etag))
                self.assertEqual(direct.json(), b1.json(), path)
                wired = self.bob.get(path, headers={"If-None-Match": etag, "X-PLX-Wire": "1"})
                self.assertEqual(wired.status_code, 200, (path, etag))
                self.assertEqual(decode_wire_obj(wired.json()), b1.json(), path)
                for params, headers in (
                    ({"p": [path], "e": [etag]}, {}),
                    ({"p": [path]}, {"X-PLX-Batch-ETags": json.dumps({path: etag})}),
                    ({"p": [path], "e": [etag]}, {"X-PLX-Wire": "1"}),
                ):
                    got = self.bob.get("/api/batch", params=params, headers=headers)
                    self.assertEqual(got.status_code, 200, path)
                    item = decode_wire_obj(got.json())["items"][0]
                    self.assertEqual(item["status"], 200, (path, etag, headers))
                    self.assertEqual(item["body"], b1.json(), path)

            # batch answers each reader as their own direct read, in either order
            for client, own in ((self.alice, a1.json()), (self.bob, b1.json())):
                item = client.get("/api/batch", params={"p": [path]}).json()["items"][0]
                self.assertEqual((item["status"], item["body"]), (200, own), path)
            # and a signed-out caller gets nothing through the batch
            anon = TestClient(self.app, base_url="http://testserver")
            self.assertEqual(anon.get("/api/batch", params={"p": [path]}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
