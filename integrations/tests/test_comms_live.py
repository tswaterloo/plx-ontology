"""Mail and Teams text read live from Microsoft 365 (``integrations.comms_live``, security
plan part A): through the one GET-only client, each item once, at most 4 in flight per
mailbox, every failure a typed status, the text the capture hashed (so its sha256 is the
stored digest), nothing written, the person mode failing closed.

Evidence label: injected-transport (``FakeSender`` behind the real ``GuardedTransport``).
No network, no credential."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from urllib.parse import unquote, urlsplit

from integrations import comms_live as cl
from integrations.capture_teams import Conversation, message_row
from integrations.graph_read import build_graph
from integrations.live_source_guard import BoundedBackoff
from integrations.tests.test_live_source_adapters import ENV, FakeSender, j

BOX = "99999999-8888-7777-6666-555555555555"
BOX2 = "12345678-1234-4123-8123-123456789abc"
CHAT = "19:abcdef0123@thread.v2"
TEAM = "0e9a97d2-ef10-46ad-ba83-c05d287d14b2"
CHANNEL = "19:chan0123@thread.tacv2"


def mail(i: int, box: str = BOX) -> str:
    return f"graph-mail://{box}/AAMkMSG{i}=@ck{i}"


def body(i: int) -> str:
    return f"Hello PO5598 line {i}\r\nthe second line"


class Fake(FakeSender):
    """Answers a message read with its text body; records the peak requests in flight per
    mailbox."""

    def __init__(self) -> None:
        super().__init__({})
        self.flight: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.lock = threading.Lock()
        self.override: dict[str, object] = {}
        self.delay = 0.0

    def __call__(self, method, url, headers, body_, timeout, max_bytes):
        parts = urlsplit(url)
        path = unquote(parts.path)
        if parts.hostname != "graph.microsoft.com":
            return super().__call__(method, url, headers, body_, timeout, max_bytes)
        self.calls.append((method, url, dict(headers), body_))
        box = path.split("/")[3]
        with self.lock:
            self.flight[box] = self.flight.get(box, 0) + 1
            self.peak[box] = max(self.peak.get(box, 0), self.flight[box])
        try:
            if self.delay:
                time.sleep(self.delay)
            if path in self.override:
                got = self.override[path]
                return got(url) if callable(got) else got
            msg = path.rsplit("/", 1)[1]
            if "/messages/AAMkMSG" in path:
                i = int(msg[len("AAMkMSG"):-1])
                return j(200, {"id": msg, "changeKey": f"ck{i}", "bodyPreview": f"preview {i}",
                               "body": {"contentType": "text", "content": body(i)}})
            if path.startswith("/v1.0/chats/") or "/channels/" in path:
                return j(200, {"id": msg, "messageType": "message",
                               "body": {"contentType": "html",
                                        "content": f"<p>Teams <b>note</b> {msg}</p>"}})
            return j(404, {"error": {"code": "itemNotFound"}})
        finally:
            with self.lock:
                self.flight[box] -= 1


def reader(fake: Fake, environ: dict | None = None) -> cl.LiveText:
    def api():
        return build_graph(ENV, sender=fake, retry=BoundedBackoff(sleep=lambda s: None))[0]
    live = cl.LiveText(api, environ=environ if environ is not None else ENV)
    return live


class Switch(unittest.TestCase):
    def test_unset_is_stored_and_an_unknown_value_fails_closed(self):
        self.assertEqual(cl.mode({}), "stored")
        self.assertEqual(cl.mode({cl.SWITCH: " LIVE "}), "live")
        for bad in ("on", "true", "1", "live,stored"):
            with self.assertRaises(cl.SwitchInvalid):
                cl.mode({cl.SWITCH: bad})
        with self.assertRaises(cl.SwitchInvalid):
            cl.reader_kind({cl.READ_AS: "service"})
        self.assertIn("application credential", cl.note({}))


class Reads(unittest.TestCase):
    def test_mail_text_is_the_captured_text_so_its_digest_is_the_stored_one(self):
        fake = Fake()
        got = reader(fake).read([mail(1)])[mail(1)]
        self.assertEqual(got.status, cl.OK)
        self.assertEqual(got.text, body(1))     # whole, untouched (CRLF kept)
        self.assertEqual(got.preview, "preview 1")
        stored = hashlib.sha256(body(1).encode()).hexdigest()   # the capture's body_sha256
        self.assertTrue(got.matches(stored))
        self.assertFalse(got.matches("0" * 64))
        self.assertIsNone(got.matches(None))
        (method, url, headers, sent), = [c for c in fake.calls if "graph.microsoft" in c[1]]
        self.assertEqual(method, "GET")
        self.assertIsNone(sent)
        self.assertIn('outlook.body-content-type="text"', headers["Prefer"])
        self.assertIn(f"/users/{BOX}/messages/AAMkMSG1=", unquote(url))

    def test_teams_text_is_the_captures_own_body_text(self):
        fake = Fake()
        chat = f"teams-chat://{CHAT.replace(':', '%3A').replace('@', '%40')}/1797@v1"
        reply = f"teams-channel://{TEAM}/{CHANNEL.replace(':', '%3A').replace('@', '%40')}/1800@v2"
        got = reader(fake).read([chat, reply], reply_to={reply: "1799"})
        raw = {"id": "1797", "messageType": "message",
               "body": {"contentType": "html", "content": "<p>Teams <b>note</b> 1797</p>"}}
        self.assertEqual(got[chat].text, message_row(Conversation("chat", CHAT), raw)["body_text"])
        self.assertEqual(got[chat].status, cl.OK)
        self.assertEqual(got[reply].status, cl.OK)
        paths = [unquote(urlsplit(c[1]).path) for c in fake.calls if "graph.microsoft" in c[1]]
        self.assertIn(f"/v1.0/chats/{CHAT}/messages/1797", paths)
        self.assertIn(f"/v1.0/teams/{TEAM}/channels/{CHANNEL}/messages/1799/replies/1800", paths)

    def test_every_failure_is_a_typed_status_and_never_shows_another_item(self):
        fake = Fake()
        fake.override = {
            f"/v1.0/users/{BOX}/messages/AAMkMSG2=": j(404, {"error": {"code": "x"}}),
            f"/v1.0/users/{BOX}/messages/AAMkMSG3=": (429, {"Retry-After": "0"}, b"{}"),
            f"/v1.0/users/{BOX}/messages/AAMkMSG4=": j(500, {"error": {"code": "x"}}),
            f"/v1.0/users/{BOX}/messages/AAMkMSG5=": j(200, {"id": "AAMkOTHER=",
                                                            "body": {"content": "x"}}),
        }
        with self.assertLogs("integrations.comms_live", logging.INFO) as logs:
            got = reader(fake).read([mail(i) for i in range(1, 6)]
                                    + ["graph-mail://" + BOX + "/AAMkMSG1=@ck1#attachment=a",
                                       "sharepoint://x/y@1", None])
        self.assertEqual({h: g.status for h, g in got.items()}, {
            mail(1): cl.OK, mail(2): cl.NOT_FOUND, mail(3): cl.THROTTLED, mail(4): cl.FAILED,
            mail(5): cl.FAILED, "graph-mail://" + BOX + "/AAMkMSG1=@ck1#attachment=a":
            cl.NOT_COMMS, "sharepoint://x/y@1": cl.NOT_COMMS, None: cl.NOT_COMMS})
        self.assertEqual(got[mail(5)].detail, "other_identity")
        self.assertTrue(all(g.text is None for h, g in got.items() if h != mail(1)))
        # the 429 was retried (Retry-After honoured) before it was said
        self.assertEqual(sum(1 for c in fake.calls if "AAMkMSG3" in c[1]), 3)
        # the logs carry counts and status codes, never text, ids or the credential
        joined = "\n".join(logs.output)
        for secret in ("Hello", "PO5598", "AAMkMSG", BOX, ENV["MICROSOFT_GRAPH_CLIENT_SECRET"]):
            self.assertNotIn(secret, joined)

    def test_person_mode_fails_closed_without_any_request(self):
        fake = Fake()
        got = reader(fake, {**ENV, cl.READ_AS: "person"}).read([mail(1)])
        self.assertEqual(got[mail(1)].status, cl.PERSON_NOT_CONFIGURED)
        self.assertEqual(fake.calls, [])

    def test_no_credential_is_not_configured(self):
        env = {k: v for k, v in ENV.items() if not k.startswith("MICROSOFT_GRAPH")}
        got = cl.LiveText(environ=env).read([mail(1)])
        self.assertEqual(got[mail(1)].status, cl.NOT_CONFIGURED)

    def test_cardinality_each_item_once_none_lost_four_per_mailbox(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                fake = Fake()
                fake.delay = 0.005
                handles = [mail(i, BOX if i % 2 else BOX2) for i in range(n)]
                started = time.monotonic()
                got = reader(fake).read(handles + handles[: n // 2])   # repeats read once
                took = time.monotonic() - started
                self.assertEqual(sorted(got), sorted(handles))
                self.assertTrue(all(g.status == cl.OK for g in got.values()))
                self.assertEqual({g.text for g in got.values()},
                                 {body(int(h.split("AAMkMSG")[1].split("=")[0]))
                                  for h in handles})
                reads = [c for c in fake.calls if "/messages/" in c[1]]
                self.assertEqual(len(reads), n)
                self.assertLessEqual(max(fake.peak.values()), cl.PER_MAILBOX)
                if n == 60:   # read in parallel, up to the limit in each mailbox
                    self.assertEqual(set(fake.peak.values()), {cl.PER_MAILBOX})
                self.assertLess(took, 5.0)

    def test_nothing_read_is_written_to_disk(self):
        # the process's temporary directory and working directory are private here (a
        # shared /tmp has other test workers' files), and stay empty
        fake = Fake()
        with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryDirectory() as tmp:
            old_cwd, old_tmp = os.getcwd(), tempfile.tempdir
            os.chdir(cwd)
            tempfile.tempdir = tmp
            try:
                got = reader(fake).read([mail(i) for i in range(5)])
            finally:
                os.chdir(old_cwd)
                tempfile.tempdir = old_tmp
            self.assertEqual(len(got), 5)
            self.assertEqual((os.listdir(cwd), os.listdir(tmp)), ([], []))


class Grammar(unittest.TestCase):
    def test_teams_message_reads_are_get_only_grammar_operations(self):
        from integrations import live_source_grammar as g
        self.assertEqual(g.match("graph.microsoft.com", f"/v1.0/chats/{CHAT}/messages/1797"),
                         "graph.chat_message")
        with self.assertRaises(ValueError):
            g.url("graph.chat_message", None, chat="not-a-thread", message="1")
        self.assertIsNone(cl.target(f"teams-chat://{CHAT}/1797"))   # no version: refused


if __name__ == "__main__":
    unittest.main()
