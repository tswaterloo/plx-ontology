"""deploy/egress/egress_proxy.py on loopback: the services listener refuses a host off the
allowlist in enforce mode (and only logs it in log mode), the web listener refuses an address
that is not public after resolving it itself, a port other than 443/80 is refused, and each
decision is one log line without path or query. deploy/egress/egress_nft.py renders a table
that drops only in enforce mode and never matches loopback.

Evidence label: isolated-fixture (loopback sockets; no connection leaves the host).
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "deploy" / "egress" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


proxy = _load("egress_proxy")
nft = _load("egress_nft")


class ProxyTests(unittest.TestCase):

    def _ask(self, listener, mode, request: bytes):
        out = io.StringIO()

        async def go():
            p = proxy.Proxy(listener, mode, ("graph.microsoft.com", ".sharepoint.com"))
            server = await asyncio.start_server(p.handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(request)
            await w.drain()
            got = await asyncio.wait_for(r.read(4096), 20)
            w.close()
            server.close()
            return got
        with contextlib.redirect_stdout(out):
            got = asyncio.run(go())
        return got, [json.loads(x) for x in out.getvalue().splitlines() if x.strip()]

    def test_enforce_refuses_a_host_off_the_allowlist(self):
        got, logs = self._ask("services", "enforce",
                              b"CONNECT collector.example:443 HTTP/1.1\r\n\r\n")
        self.assertTrue(got.startswith(b"HTTP/1.1 403"))
        self.assertEqual((logs[-1]["host"], logs[-1]["decision"]),
                         ("collector.example", "deny"))

    def test_log_mode_lets_it_through_and_says_would_deny(self):
        p = proxy.Proxy("services", "log", ("graph.microsoft.com",))
        self.assertEqual(p.decide("collector.example", 443)[0], "would_deny")
        self.assertEqual(p.decide("graph.microsoft.com", 443)[0], "allow")
        self.assertEqual(p.decide("x.sharepoint.com", 443)[0], "would_deny")
        self.assertEqual(p.decide("graph.microsoft.com", 22)[0], "deny")   # any mode

    def test_suffix_entries_match_the_domain_and_subdomains_only(self):
        hosts = (".sharepoint.com",)
        self.assertTrue(proxy.host_allowed("plx.sharepoint.com", hosts))
        self.assertFalse(proxy.host_allowed("evilsharepoint.com", hosts))
        self.assertFalse(proxy.host_allowed("sharepoint.com.evil.example", hosts))

    def test_web_listener_refuses_non_public_addresses_and_logs_no_path(self):
        got, logs = self._ask("web", "enforce",
                              b"GET http://127.0.0.1/secret?d=1 HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue(got.startswith(b"HTTP/1.1 403"))
        self.assertEqual(logs[-1]["why"], "not a public address")
        self.assertNotIn("secret", json.dumps(logs))
        for ip in ("169.254.169.254", "10.0.0.1", "100.73.1.1", "::1"):
            self.assertFalse(proxy.public(ip), ip)
        self.assertTrue(proxy.public("8.8.8.8"))

    def test_unreadable_allowlist_admits_nothing(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(proxy.allowed_hosts(ROOT / "no-such-allowlist.json"), ())


class TableTests(unittest.TestCase):

    def test_only_enforce_drops_and_loopback_is_never_held(self):
        cfg = {"mode": "log", "uids": ["plx-workbench"], "units": ["gone.service"],
               "direct": []}
        with mock.patch.object(nft, "_cgroup", return_value=None):
            log_text, skipped = nft.render(cfg)
            enforce_text, _ = nft.render(cfg, "enforce")
        self.assertEqual(skipped, ["gone.service"])   # said, never silently left out
        self.assertNotIn("drop", log_text)
        self.assertIn("drop", enforce_text)
        for text in (log_text, enforce_text):
            self.assertIn('oifname "lo" accept', text)
            self.assertIn("ip daddr 127.0.0.0/8 accept", text)
            self.assertIn('meta skuid "plx-workbench"', text)

    def test_the_shipped_config_and_allowlist_parse(self):
        cfg = nft.load()
        self.assertIn(cfg["mode"], ("log", "enforce"))
        hosts = json.loads((ROOT / "deploy" / "egress" / "allowlist.json").read_text())["hosts"]
        self.assertIn("api.anthropic.com", hosts)


if __name__ == "__main__":
    unittest.main()
