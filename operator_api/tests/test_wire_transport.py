"""Unit tests for wire-bytes transport, compression, ETag/304, Vary, and Caddyfile rules."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest

from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from operator_api.app import (
    _HotReadCache,
    _StreamingSafeGZipMiddleware,
    _accepts_encoding,
    _compact_json_bytes,
    _ensure_vary,
    create_app,
    sse,
)
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDYFILE = REPO_ROOT / "deploy" / "Caddyfile"


class WireTransportMiddlewareTests(unittest.TestCase):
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

    def test_accepts_encoding_honors_q_zero(self) -> None:
        self.assertTrue(_accepts_encoding(b"gzip, deflate, br, zstd", b"zstd"))
        self.assertTrue(_accepts_encoding(b"gzip, deflate, br, zstd", b"gzip"))
        self.assertFalse(_accepts_encoding(b"gzip;q=0, br", b"gzip"))
        self.assertFalse(_accepts_encoding(b"zstd;q=0, gzip;q=1", b"zstd"))
        self.assertTrue(_accepts_encoding(b"zstd;q=0, gzip;q=1", b"gzip"))
        self.assertFalse(_accepts_encoding(b"", b"gzip"))

    def test_ensure_vary_merges_without_duplicates(self) -> None:
        merged = dict(_ensure_vary([(b"Vary", b"Accept-Encoding, Origin")]))
        self.assertEqual(
            merged[b"vary"],
            b"Accept-Encoding, Origin, Cookie, Authorization",
        )

    def test_vary_includes_cookie_authorization_accept_encoding_on_200_and_304(self) -> None:
        # 1) Direct gzip 200 + 304 (hot-cache hit)
        r1 = self.client.get("/api/me", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r1.status_code, 200)
        # /api/me is ~378 B (> 256 B threshold), so it is now gzip-compressed
        self.assertEqual(r1.headers.get("content-encoding"), "gzip")
        vary1 = r1.headers.get("vary", "")
        for tok in ("Cookie", "Authorization", "Accept-Encoding"):
            self.assertIn(tok, vary1)
        etag = r1.headers.get("etag")
        self.assertTrue(etag and etag.startswith('W/"'))

        r2 = self.client.get(
            "/api/me",
            headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
        )
        self.assertEqual(r2.status_code, 304)
        self.assertEqual(r2.content, b"")
        vary2 = r2.headers.get("vary", "")
        for tok in ("Cookie", "Authorization", "Accept-Encoding"):
            self.assertIn(tok, vary2)

        # 2) Proxied zstd 200 (Python skips gzip so Caddy compresses, still emits Vary + ETag)
        r3 = self.client.get(
            "/api/sidebar",
            headers={"Accept-Encoding": "gzip, deflate, br, zstd", "X-Forwarded-For": "198.51.100.1"},
        )
        self.assertEqual(r3.status_code, 200)
        self.assertIsNone(r3.headers.get("content-encoding"))
        vary3 = r3.headers.get("vary", "")
        for tok in ("Cookie", "Authorization", "Accept-Encoding"):
            self.assertIn(tok, vary3)

    def test_gzip_q_zero_refusal_serves_uncompressed(self) -> None:
        r = self.client.get("/api/home", headers={"Accept-Encoding": "gzip;q=0"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.headers.get("content-encoding"))
        self.assertTrue(r.headers.get("etag", "").startswith('W/"'))

    def test_non_json_compressible_types_and_preset_etag_support_304(self) -> None:
        mini = FastAPI()
        mini.add_middleware(_StreamingSafeGZipMiddleware, minimum_size=256, compresslevel=6)

        @mini.api_route("/csv", methods=["GET", "HEAD"])
        def csv_route() -> Response:
            body = "po,supplier,status\n" + "\n".join(f"PO{i},Acme,open" for i in range(40))
            return Response(body, media_type="text/csv; charset=utf-8")

        @mini.get("/svg")
        def svg_route() -> Response:
            body = "<svg xmlns='http://www.w3.org/2000/svg'>" + ("<rect width='10' height='10'/>" * 30) + "</svg>"
            return Response(body, media_type="image/svg+xml")

        @mini.get("/preset")
        def preset_route() -> Response:
            return Response('{"ok":true,"pad":"' + "a" * 300 + '"}',
                            media_type="application/json",
                            headers={"ETag": 'W/"custom-v1"'})

        tc = TestClient(mini)

        for path in ("/csv", "/svg"):
            r1 = tc.get(path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.headers.get("content-encoding"), "gzip", path)
            etag = r1.headers.get("etag")
            self.assertTrue(etag and etag.startswith('W/"'), path)
            r2 = tc.get(path, headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
            self.assertEqual(r2.status_code, 304, path)
            self.assertEqual(r2.content, b"")

        p1 = tc.get("/preset", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(p1.headers.get("etag"), 'W/"custom-v1"')
        p2 = tc.get("/preset", headers={"Accept-Encoding": "gzip", "If-None-Match": 'W/"custom-v1"'})
        self.assertEqual(p2.status_code, 304)
        self.assertEqual(p2.content, b"")

        # HEAD gets ETag and 304 with empty body
        h1 = tc.head("/csv", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(h1.status_code, 200)
        self.assertEqual(h1.content, b"")
        h_etag = h1.headers.get("etag")
        self.assertTrue(h_etag)
        h2 = tc.head("/csv", headers={"Accept-Encoding": "gzip", "If-None-Match": h_etag})
        self.assertEqual(h2.status_code, 304)
        self.assertEqual(h2.content, b"")

    def test_sse_and_compact_json_emit_no_superfluous_whitespace_and_keep_utf8(self) -> None:
        payload = {"text": "4 POs late — $12,000", "items": [1, 2, 3], "nested": {"a": "b"}}
        frame = sse("status", payload)
        self.assertTrue(frame.startswith("event: status\ndata: "))
        self.assertTrue(frame.endswith("\n\n"))
        json_part = frame.split("data: ", 1)[1].strip()
        self.assertNotIn(": ", json_part)
        self.assertNotIn(", ", json_part)
        self.assertIn("—", json_part)
        self.assertEqual(json.loads(json_part), payload)

        compact = _compact_json_bytes(payload)
        self.assertIn("—".encode("utf-8"), compact)
        self.assertNotIn(b"\\u2014", compact)

    def test_expanded_hot_read_cache_covers_additional_read_endpoints(self) -> None:
        for path in (
            "/api/me",
            "/api/briefing",
            "/api/briefing/items",
            "/api/briefing/pages",
            "/api/replies",
            "/api/my-work",
            "/api/prepared",
            "/api/writes",
            "/api/alert-kinds",
            "/api/autopilot/catalog",
            "/api/autopilot/schedules",
            "/api/templates/learned",
            "/api/templates/answer-bank",
            "/api/memory/people",
            "/api/schedule/overview",
            "/api/work-log/threads/abc",
            "/api/autopilot/workflows/wf1",
            "/api/record-pack/PurchaseOrder/100501",
            "/api/object-impact/late/PurchaseOrder/100501",
            "/api/history/PurchaseOrder/100501",
        ):
            self.assertGreater(_HotReadCache.ttl_for(path), 0.0, path)


class CaddyfileTransportConfigTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("caddy"), "caddy binary not installed")
    def test_caddyfile_validates_and_configures_compression_safely(self) -> None:
        res = subprocess.run(
            ["caddy", "adapt", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        adapted = json.loads(res.stdout)

        # Walk all handlers in the adapted config and inspect encode + file_server blocks
        encodes: list[dict] = []
        file_servers: list[dict] = []

        def walk(node: object) -> None:
            if isinstance(node, dict):
                h = node.get("handler")
                if h == "encode":
                    encodes.append(node)
                elif h == "file_server":
                    file_servers.append(node)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(adapted)
        self.assertGreaterEqual(len(encodes), 3)

        # Find the /api/* encode block (the one with a Content-Type response matcher)
        api_encodes = [e for e in encodes if "match" in e]
        self.assertEqual(len(api_encodes), 1)
        api_enc = api_encodes[0]
        self.assertEqual(api_enc["encodings"]["zstd"]["level"], "better")
        self.assertEqual(api_enc["encodings"]["gzip"]["level"], 6)
        self.assertEqual(api_enc["minimum_length"], 256)
        cts = api_enc["match"]["headers"]["Content-Type"]
        self.assertIn("application/json*", cts)
        self.assertIn("text/csv*", cts)
        self.assertIn("image/svg+xml*", cts)
        # Streaming types must NEVER be matched by Caddy's compressor
        for ct in cts:
            self.assertNotIn("event-stream", ct)
            self.assertNotIn("ndjson", ct)

        # Static file_server supports precompressed zstd/br/gzip sidecars
        precomp_servers = [fs for fs in file_servers if "precompressed" in fs]
        self.assertGreaterEqual(len(precomp_servers), 1)
        self.assertEqual(precomp_servers[0]["precompressed_order"], ["zstd", "br", "gzip"])


if __name__ == "__main__":
    unittest.main()
