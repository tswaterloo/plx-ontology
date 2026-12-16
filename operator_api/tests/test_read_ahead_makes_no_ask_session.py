"""A read-ahead never makes an Ask session ready: pages only.

12-15: the deploy's standby, while it warmed, started 7 Claude Code processes (idle Ask
sessions made ready for readers, each with its tool host) from its own read-ahead of the
sidebar, and peaked at 9.9 GB with 3.6 GB swapped. An Ask session is made ready only by the
API that serves readers, on a reader's own request: never by the API's own warm-up request,
never in the warm-up process and never on the deploy's standby (``simple_ask._READY_OFF``).
"""
from __future__ import annotations

import asyncio
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from operating.session_identity import CHANNEL_CONSOLE, fixture_session
from operator_api import agent_ask
from operator_api import simple_ask as sa
from operator_api.app import create_app
from operator_api.auth import DevAuth, Reader
from operator_api.backend_screens import ScreensMixin
from operator_api.mock import MockBackend

DANA = ("dana@plx.example", "00000000-0000-0000-0000-00000000da7a")


class Recording(MockBackend):
    def __init__(self) -> None:
        super().__init__()
        self.aheads: list[bool] = []

    def sidebar(self, reader, *, ahead: bool = False):
        self.aheads.append(ahead)
        return super().sidebar(reader, ahead=ahead)


def _session():
    return fixture_session("plx", ["staff:demo"], channel=CHANNEL_CONSOLE,
                           subject_email=DANA[0], subject_oid=DANA[1])


def _app(backend):
    session = _session()
    return create_app(backend, DevAuth(lambda: session, mode="mock"), secure_cookie=False,
                      response_cache=True), session


class TheApiSOwnReadAheadIsMarked(unittest.TestCase):
    def test_a_reader_s_request_is_theirs(self):
        backend = Recording()
        app, _ = _app(backend)
        with TestClient(app, base_url="http://testserver") as client:
            self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)
            self.assertEqual(client.get("/api/sidebar").status_code, 200)
        self.assertEqual(backend.aheads, [False])

    def test_the_hot_cache_warm_up_s_request_is_a_read_ahead(self):
        backend = Recording()
        app, session = _app(backend)
        with TestClient(app, base_url="http://testserver"):
            who = Reader(session=session, mode="mock", display_name="Dana")
            status = asyncio.run(app.state.hot_warmer._dispatch_one(who, "/api/sidebar", ""))
        self.assertEqual(status, 200)
        self.assertEqual(backend.aheads, [True])


class _Screens:
    """The sidebar's background warm (``ScreensMixin._dispatch_sidebar_warm``) on a stand-in
    backend whose page reads do nothing and whose Ask serves every reader."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.agent_ask = SimpleNamespace(serves=lambda session: True)

    def warm(self, reader):
        return True

    def run(self, reader, ahead: bool) -> None:
        ScreensMixin._dispatch_sidebar_warm(self, reader, ahead=ahead)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with self._lock:
                if not self.__dict__.get("_sidebar_warm_inflight"):
                    return
            time.sleep(0.01)
        raise AssertionError("the sidebar's background warm never ended")


class TheSidebarSWarm(unittest.TestCase):
    def _prepared(self, *aheads: bool) -> list:
        made = []
        screens = _Screens()
        reader = SimpleNamespace(key="dana", mode="mock", session=SimpleNamespace())
        with mock.patch.object(sa.WARM, "prepare",
                               lambda asker, session, **kw: made.append(session) or True), \
                mock.patch.object(sa, "ask_tools", lambda backend, reader: ()):
            for ahead in aheads:
                screens.run(reader, ahead)
        return made

    def test_a_read_ahead_reads_the_pages_and_makes_no_ask_session(self):
        self.assertEqual(self._prepared(True), [])

    def test_the_reader_s_own_page_makes_one_even_right_after_a_read_ahead(self):
        # the read-ahead's 15 s de-duplication is its own: it never holds back the reader's
        self.assertEqual(len(self._prepared(True, False)), 1)


class _Run:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class AProcessThatOnlyReadsAhead(unittest.TestCase):
    """The warm-up process and the deploy's standby (``ready_sessions_off``)."""

    def setUp(self) -> None:
        self.addCleanup(setattr, sa, "_READY_OFF", sa._READY_OFF)
        self.opened: list = []
        self.asker = SimpleNamespace(
            _reader_key=lambda s: "r1", _scope_digest=lambda s: "d1",
            _start_digest=lambda s: "s1", _host_for=lambda s: SimpleNamespace(close=lambda: None),
            _agent_for=lambda on: SimpleNamespace(
                open_session=lambda h, prestart=False: self.opened.append(h) or _Run()))

    def test_makes_no_ask_session_ready(self):
        warm = sa.WarmSessions()
        self.addCleanup(warm.close_all)
        with mock.patch.object(sa, "spares_per_reader", return_value=1):
            self.assertTrue(warm.prepare(self.asker, object(), wait=True))   # serving API
            self.assertEqual(len(self.opened), 1)
            warm.close_all()
            with self.assertLogs("operator_api.ask", "INFO") as logs:
                sa.ready_sessions_off("the read-ahead process")
            self.assertIn("the read-ahead process", "".join(logs.output))
            self.assertFalse(warm.prepare(self.asker, object(), wait=True))
            self.assertEqual(warm.keep_ready(), 0)
        self.assertEqual(len(self.opened), 1)    # no Claude Code process started after
        self.assertEqual(warm.ready_count("r1"), 0)

    def test_starts_no_spare_agent_host(self):
        sa.ready_sessions_off("the deploy's standby (--unix-socket)")
        claims = mock.Mock(side_effect=AssertionError("a spare was started"))
        fake = SimpleNamespace(_host_for=None, _agent_for=None)
        with mock.patch.object(agent_ask, "_simple_ask_active", return_value=False), \
                mock.patch.object(agent_ask, "ticket_claims", claims):
            self.assertFalse(agent_ask.AgentAsk.prewarm(fake, object()))
        claims.assert_not_called()


if __name__ == "__main__":
    unittest.main()
