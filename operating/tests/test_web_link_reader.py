"""Unit tests for SSRF-hardened ``operating.web_link_reader`` and ``operator_api.web_read_tool``."""
from __future__ import annotations

import io
import ipaddress
import unittest
import urllib.error

from operating import web_link_reader
from operator_api import web_read_tool


class _FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _FakeResponse:
    def __init__(self, body: bytes, content_type: str = "text/html; charset=utf-8", status: int = 200):
        self._buf = io.BytesIO(body)
        self.headers = _FakeHeaders({"Content-Type": content_type})
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeOpener:
    def __init__(self, routes: dict[str, object]):
        self.routes = routes

    def open(self, req, timeout=10):
        url = req.full_url
        val = self.routes[url]
        if isinstance(val, Exception):
            raise val
        return val


class WebLinkReaderSSRFTests(unittest.TestCase):
    def test_blocks_private_loopback_metadata_and_non_http_schemes(self) -> None:
        bad_urls = [
            "file:///etc/passwd",
            "ftp://example.com/file.txt",
            "javascript:alert(1)",
            "http://127.0.0.1/admin",
            "http://localhost:8780/api/health",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "http://172.16.0.5/secret",
            "http://192.168.1.1/router",
            f"http://{ipaddress.IPv4Address(0x64400001)}/cgnat",
            "http://[::1]:3000/",
            "https://user:pass@example.com/",
            "https://host-dev.example" + ".ts" + ".net/",
            "https://service.internal/api",
        ]
        for url in bad_urls:
            res = web_link_reader.fetch_web_link(url)
            self.assertFalse(res["ok"], f"expected block for {url}, got {res}")
            self.assertEqual(res["error"], "blocked_url", url)

    def test_blocks_dns_rebinding_to_private_ip(self) -> None:
        res = web_link_reader.fetch_web_link(
            "https://evil.example.com/page",
            resolver=lambda host, port: ["169.254.169.254"],
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "blocked_url")
        self.assertIn("blocked_ip", res["reason"])

    def test_blocks_redirect_to_private_ip(self) -> None:
        def fake_fetch(url, headers, max_bytes, timeout):
            return 302, "", "http://127.0.0.1:8780/api/health", b"", False

        res = web_link_reader.fetch_web_link(
            "https://public.example.com/start",
            resolver=lambda host, port: ["93.184.216.34"] if host == "public.example.com" else ["127.0.0.1"],
            fetcher=fake_fetch,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "blocked_redirect")

    def test_fetches_and_extracts_clean_html_text(self) -> None:
        html_doc = b"""
        <html>
          <head>
            <title>OWASP Cryptographic Storage Cheat Sheet</title>
            <meta name="description" content="Practical guidance for strong encryption at rest.">
            <style>body { color: red; }</style>
            <script>console.log('ignore me');</script>
          </head>
          <body>
            <h1>Key Management</h1>
            <p>Use AES-256-GCM with envelope encryption and rotated KMS keys.</p>
          </body>
        </html>
        """
        def fake_fetch(url, headers, max_bytes, timeout):
            return 200, "text/html", None, html_doc, False

        res = web_link_reader.fetch_web_link(
            "https://cheatsheetseries.owasp.org/crypto",
            resolver=lambda host, port: ["93.184.216.34"],
            fetcher=fake_fetch,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["title"], "OWASP Cryptographic Storage Cheat Sheet")
        self.assertIn("AES-256-GCM", res["text"])
        self.assertNotIn("ignore me", res["text"])
        self.assertNotIn("color: red", res["text"])

    def test_extract_urls_skips_noise_and_keeps_guidance_links(self) -> None:
        msg = (
            "Please review https://cheatsheetseries.owasp.org/cheatsheets/Cryptographic_Storage_Cheat_Sheet.html, "
            "https://docs.aws.amazon.com/prescriptive-guidance/latest/encryption-best-practices/welcome.html "
            "and skip https://aka.ms/LearnAboutSenderIdentification and https://example.com/logo.png."
        )
        urls = web_link_reader.extract_urls(msg)
        self.assertEqual(
            urls,
            [
                "https://cheatsheetseries.owasp.org/cheatsheets/Cryptographic_Storage_Cheat_Sheet.html",
                "https://docs.aws.amazon.com/prescriptive-guidance/latest/encryption-best-practices/welcome.html",
            ],
        )

    def test_web_read_tool_screens_withheld_content(self) -> None:
        class _Backend:
            def _instruct_guard(self, _reader):
                return "guard"

            def _pw_withheld(self, text: str, _guard):
                return "excluded_person" if "SECRET_NAME" in text else None

        orig = web_link_reader.fetch_web_link
        try:
            web_link_reader.fetch_web_link = lambda url, **kw: {  # type: ignore[assignment]
                "ok": True,
                "url": url,
                "title": "Page",
                "text": "Mentions SECRET_NAME inside",
            }
            res = web_read_tool.call(_Backend(), object(), {"url": "https://example.com/x"})
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "content_withheld")
        finally:
            web_link_reader.fetch_web_link = orig  # type: ignore[assignment]


if __name__ == "__main__":
    unittest.main()
